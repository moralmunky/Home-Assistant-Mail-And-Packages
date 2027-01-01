"""Keep new Polish carriers within the same-day delivery taxonomy."""

import datetime as dt
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time

from custom_components.mail_and_packages.const import (
    SENSOR_DATA,
    SENSOR_TYPES,
    SHIPPERS,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.shippers.generic.helpers import (
    _process_emails_by_type,
)


def message(text):
    """Create a synthetic decoded MIME payload."""
    msg = EmailMessage()
    msg.set_content(text)
    return msg.as_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("Przewidywana dostawa 03 gru Allegro A123ABC456", 1),
        ("Przewidywana dostawa 04 gru Allegro A123ABC456", 0),
        ("Przewidywana dostawa 02 gru Allegro A123ABC456", 0),
        ("Przewidywana dostawa 03 gru InPost 123456789012345678901234", 0),
        ("Przesyłka w drodze Allegro A123ABC456", 0),
    ],
)
async def test_allegro_only_explicit_delivery_today(text, count):
    """Do not count undated dispatches, other days or another carrier."""
    with (
        freeze_time("2026-12-03 12:00:00", real_asyncio=True),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_today",
            return_value=dt.date(2026, 12, 3),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [message(text)]),
        ),
    ):
        result, ids = await _process_emails_by_type(
            None, SENSOR_DATA["allegro_one_delivering"], [b"1"], 0
        )
    assert result == count
    assert ids == ([b"1"] if count else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["allegro_one_delivered", "orlen_paczka_delivered"])
async def test_regex_body_not_sent_as_imap_literal(hass, key):
    """Sender/subject restrictions remain while waybill regexes run locally."""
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
    assert search.call_args.kwargs["body"] == ""
    assert search.call_args.kwargs["subject"] == config["subject"]
    assert search.call_args.kwargs["address"] == config["email"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "text", "expected"),
    [
        ("allegro_one_delivered", "Allegro A123ABC456", 1),
        ("allegro_one_delivered", "InPost 123456789012345678901234", 0),
        ("orlen_paczka_delivered", "ORLEN 1234567890123", 1),
        ("orlen_paczka_delivered", "InPost 123456789012345678901234", 0),
    ],
)
async def test_carrier_waybill_required(key, text, expected):
    """Forwarded notifications for another carrier do not count as completion."""
    with patch(
        "custom_components.mail_and_packages.utils.email.email_fetch",
        new_callable=AsyncMock,
        return_value=("OK", [message(text)]),
    ):
        count, _ = await _process_emails_by_type(None, SENSOR_DATA[key], [b"1"], 0)
    assert count == expected


def test_existing_taxonomy_and_registration():
    """Expose supported stages without invented courier notices or a today tier."""
    assert {"allegro_one", "orlen_paczka"} <= set(SHIPPERS)
    assert SENSOR_DATA["allegro_one_packages"] == {}
    assert SENSOR_DATA["orlen_paczka_packages"] == {}
    assert "allegro_one_delivering" in SENSOR_TYPES
    assert "orlen_paczka_delivering" not in SENSOR_DATA
    assert "packeta_delivering" not in SENSOR_DATA
    assert not any(key.endswith("_today") for key in SENSOR_TYPES)
