"""Regression coverage for Polish carrier notification variants."""

import re
from email.header import Header
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    SENSOR_DATA,
    SENSOR_TYPES,
    SHIPPERS,
)
from custom_components.mail_and_packages.coordinator.helpers import sum_transit_counts
from custom_components.mail_and_packages.shippers.generic import GenericShipper


@pytest.mark.parametrize(
    ("sensor", "subject"),
    [
        ("dpd_com_pl_delivered", "DPD Polska - doręczone! Oceń jakość dostawy!"),
        ("dpd_com_pl_delivering", "Bezpieczne doręczenie Twojej paczki"),
        ("inpost_pl_delivered", "Potwierdzenie odbioru paczki"),
        ("inpost_pl_delivering", "Kurier InPost – Kod do odbioru Twojej paczki"),
        ("allegro_one_delivering", "Przesyłka w drodze!"),
        ("allegro_one_delivering", "Przesyłka czeka na odbiór"),
        ("allegro_one_delivered", "Dyskusja - przesyłka została dostarczona"),
    ],
)
def test_notification_subjects(sensor, subject):
    """Recognize notification variants without publishing real messages."""
    assert any(
        part.lower() in subject.lower() for part in SENSOR_DATA[sensor]["subject"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor", "expected_subject", "expected_body"),
    [
        ("dpd_com_pl_delivered", [], ""),
        (
            "dpd_com_pl_delivering",
            [],
            ["Dziś doręczamy", "Dziś doręczymy", "DPD Polska"],
        ),
        ("allegro_one_delivering", ["w drodze", "czeka na"], ""),
    ],
)
async def test_local_matching_keeps_sender_and_date(
    hass, sensor, expected_subject, expected_body
):
    """Do not send Unicode subject workarounds or regex bodies as IMAP literals."""
    shipper = GenericShipper(hass, {})
    ctx = MagicMock()
    ctx.config = SENSOR_DATA[sensor]
    ctx.forwarding_header = ""
    ctx.sensor_type = sensor
    ctx.cache = None
    subjects = ctx.config["subject"]
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b""]),
    ) as search:
        await shipper._search_for_emails(
            None, ctx.config["email"], "03-Dec-2026", subjects, ctx
        )
    assert search.call_args.kwargs["address"] == ctx.config["email"]
    assert search.call_args.kwargs["date"] == "03-Dec-2026"
    assert search.call_args.kwargs["subject"] == expected_subject
    assert search.call_args.kwargs["body"] == expected_body


def test_allegro_one_registration_and_summary():
    """Expose the carrier sensors and include their count in transit totals."""
    assert "allegro_one" in SHIPPERS
    for suffix in ("delivering", "delivered", "packages"):
        assert f"allegro_one_{suffix}" in SENSOR_TYPES
    assert sum_transit_counts({"allegro_one_delivering": 2}) == 2


@pytest.mark.parametrize(
    "body",
    ["InPost 123456789012345678901234", "DPD 1234567890123U", "Order 1234567890"],
)
def test_allegro_one_excludes_other_carriers(body):
    """Do not count ordinary Allegro orders or other carriers as Allegro One."""
    assert not any(
        re.search(pattern, body)
        for pattern in SENSOR_DATA["allegro_one_delivering"]["body"]
    )


def test_allegro_one_waybill():
    """Extract a synthetic Allegro One waybill from notification text."""
    pattern = SENSOR_DATA["allegro_one_tracking"]["pattern"][0]
    assert re.findall(pattern, "Allegro A123ABC456") == ["A123ABC456"]


@pytest.mark.asyncio
async def test_dpd_local_subject_filter_rejects_non_delivery_mail(hass):
    """Decode MIME subjects and reject sender-matched shipping notifications."""
    shipper = GenericShipper(hass, {})
    subject = Header("DPD Polska - doręczone! Oceń jakość dostawy!", "utf-8").encode()
    headers = {
        b"1": [f"Subject: {subject}\r\n\r\n".encode()],
        b"2": [b"Subject: Twoja przesylka zostala nadana\r\n\r\n"],
    }
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers._fetch_header_chunk",
        new_callable=AsyncMock,
        return_value=headers,
    ):
        matched = await shipper._verify_matched_subjects(
            None,
            [b"1", b"2"],
            "dpd_com_pl_delivered",
            SENSOR_DATA["dpd_com_pl_delivered"]["subject"],
        )
    assert matched == [b"1"]


def test_allegro_one_delivery_removes_active_waybill(hass):
    """Subtract confirmations from active shipments while retaining other parcels."""
    shipper = GenericShipper(hass, {})
    active = {"tracking": ["A123ABC456", "A234BCD567"], "allegro_one_delivering": 2}
    delivered = {"tracking": ["A123ABC456"], "pre_filtered_tracking": ["A123ABC456"]}
    shipper._deduplicate_batch_tracking(
        [("allegro_one_delivering", active), ("allegro_one_delivered", delivered)]
    )
    assert active["tracking"] == ["A234BCD567"]
    assert active["allegro_one_delivering"] == 1
