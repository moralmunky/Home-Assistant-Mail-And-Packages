"""Recognize Polish notification variants without changing their lifecycle."""

from email.header import Header
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mail_and_packages.const import SENSOR_DATA
from custom_components.mail_and_packages.shippers.generic import GenericShipper


@pytest.mark.parametrize(
    ("sensor", "subject"),
    [
        ("inpost_pl_delivered", "Potwierdzenie odbioru paczki"),
        ("inpost_pl_delivering", "Kurier InPost - Kod do odbioru Twojej paczki"),
        ("inpost_pl_delivered", "InPost - Paczka umieszczona w Paczkomacie"),
    ],
)
def test_inpost_notification_variants(sensor, subject):
    """Keep the old locker classification while adding confirmed variants."""
    assert any(part in subject for part in SENSOR_DATA[sensor]["subject"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["delivering", "delivered"])
async def test_dpd_sender_date_and_body_restrictions(hass, stage):
    """Only the subject comparison moves out of the ASCII IMAP search."""
    key = f"dpd_com_pl_{stage}"
    config = SENSOR_DATA[key]
    ctx = MagicMock(config=config, sensor_type=key, cache=None, forwarding_header="")
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b""]),
    ) as search:
        await GenericShipper(hass, {})._search_for_emails(
            None, config["email"], "03-Dec-2026", config["subject"], ctx
        )
    assert search.call_args.kwargs["address"] == config["email"]
    assert search.call_args.kwargs["date"] == "03-Dec-2026"
    assert search.call_args.kwargs["subject"] == []
    assert search.call_args.kwargs["body"] == config.get("body", "")


@pytest.mark.asyncio
async def test_decoded_subject_filters_unrelated_sender_mail(hass):
    """Decode the actual MIME subject and reject non-delivery messages."""
    headers = {
        b"1": [
            f"Subject: {Header('DPD Polska - doręczone!', 'utf-8').encode()}\r\n\r\n".encode()
        ],
        b"2": [b"Subject: Newsletter\r\n\r\n"],
    }
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers._fetch_header_chunk",
        new_callable=AsyncMock,
        return_value=headers,
    ):
        result = await GenericShipper(hass, {})._verify_matched_subjects(
            None,
            [b"1", b"2"],
            "dpd_com_pl_delivered",
            SENSOR_DATA["dpd_com_pl_delivered"]["subject"],
        )
    assert result == [b"1"]
