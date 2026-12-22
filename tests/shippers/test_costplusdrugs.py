"""Tests for the Cost Plus Drugs shipper."""

import email
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    ATTR_COUNT,
    ATTR_TRACKING,
    SENSOR_DATA,
    SENSOR_TYPES,
    SHIPPERS,
)
from custom_components.mail_and_packages.coordinator import MailDataUpdateCoordinator
from custom_components.mail_and_packages.shippers.generic import GenericShipper

ORDER = "12345678"
ORDER_UPS = "23456789"
USPS_NUMBER = "9200190000000000000000"
UPS_NUMBER = "1Z999AA10123456784"

# Subjects of the other mail sent from the same address.
OTHER_SUBJECTS = [
    "Update: Your order #12345678 has shipped",
    "Great news, we received your order - #12345678",
    "Check out now",
    "We've still got your prescription(s)",
    "Refill your prescription(s)",
    "John, time to place another order",
    "John, place your next order now",
    "Reminder: your prescription is out of refills",
    "Auto-Refill Order Reminder",
    "Your medications are unavailable",
]


def _load(name: str) -> bytes:
    """Read a Cost Plus Drugs email fixture."""
    return Path(f"tests/test_emails/{name}").read_bytes()


async def _process(
    hass, raw: bytes, sensor_type: str, subject: str | None = None
) -> dict:
    """Run GenericShipper against a single email.

    The mocked search returns the email whatever the search terms were, so a
    rejected subject is rejected by the local subject check.
    """
    subject = subject or email.message_from_bytes(raw)["Subject"]
    shipper = GenericShipper(hass, {})

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            return_value=("OK", [raw]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.email.email_fetch",
            return_value=("OK", [raw]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.shipper.email_fetch",
            return_value=("OK", [raw]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
            return_value=("OK", [f"Subject: {subject}\r\n".encode()]),
        ),
    ):
        return await shipper.process(
            account=AsyncMock(),
            date="21-Dec-2026",
            sensor_type=sensor_type,
        )


def test_costplusdrugs_registration():
    """Cost Plus Drugs sensors and shipper are registered."""
    sensor_keys = {
        "costplusdrugs_delivered",
        "costplusdrugs_delivering",
        "costplusdrugs_packages",
    }

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "costplusdrugs" in SHIPPERS
    assert SENSOR_DATA["costplusdrugs_packages"] == {}
    # No out-for-delivery email exists, so nothing is searched for delivering.
    assert SENSOR_DATA["costplusdrugs_delivering"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "order", "carrier_number"),
    [
        ("costplusdrugs_delivered.eml", ORDER, USPS_NUMBER),
        ("costplusdrugs_delivered_ups.eml", ORDER_UPS, UPS_NUMBER),
    ],
)
async def test_costplusdrugs_delivered(hass, fixture, order, carrier_number):
    """A delivered email counts once and yields the order and carrier numbers."""
    result = await _process(hass, _load(fixture), "costplusdrugs_delivered")

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [order]
    assert result["costplusdrugs_carrier_tracking"] == {order: carrier_number}


@pytest.mark.asyncio
async def test_costplusdrugs_old_order_number(hass):
    """Orders from before late 2024 have a letter-and-digit number."""
    raw = _load("costplusdrugs_delivered.eml").replace(b"#12345678", b"AB1C2DE")
    result = await _process(hass, raw, "costplusdrugs_delivered")

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["AB1C2DE"]


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", OTHER_SUBJECTS)
async def test_costplusdrugs_other_mail_not_delivered(hass, subject):
    """Shipped, order, checkout and refill mail does not count as delivered."""
    result = await _process(
        hass,
        _load("costplusdrugs_shipped.eml"),
        "costplusdrugs_delivered",
        subject,
    )

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_costplusdrugs_shipped_not_delivering(hass):
    """The multi-day shipped notice is not an out-for-delivery notice."""
    result = await _process(
        hass, _load("costplusdrugs_shipped.eml"), "costplusdrugs_delivering"
    )

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("carrier_ids", "expected"), [([UPS_NUMBER], 0), (["1Z999AA10123456000"], 1)]
)
async def test_costplusdrugs_deduplicates_with_carrier(hass, carrier_ids, expected):
    """A package UPS also reports is counted once, under UPS."""
    result = await _process(
        hass, _load("costplusdrugs_delivered_ups.eml"), "costplusdrugs_delivered"
    )
    data = {
        "costplusdrugs_delivered": result[ATTR_COUNT],
        "costplusdrugs_packages": result[ATTR_COUNT],
        "costplusdrugs_carrier_tracking": result["costplusdrugs_carrier_tracking"],
        "ups_delivered": 1,
    }
    details = {
        "costplusdrugs_delivered": list(result[ATTR_TRACKING]),
        "ups_delivered": list(carrier_ids),
    }

    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, details)

    assert data["ups_delivered"] == 1
    assert data["costplusdrugs_delivered"] == expected
    assert data["costplusdrugs_packages"] == expected
