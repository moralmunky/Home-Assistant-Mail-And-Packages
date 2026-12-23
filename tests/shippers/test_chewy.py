"""Tests for the Chewy shipper."""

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
from custom_components.mail_and_packages.coordinator.tracking import (
    apply_tracking_state,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper

ORDER = "5200000001"
ORDER_2 = "5200000002"
TODAY = "2026-09-30"

DELIVERING_SUBJECTS = [
    "Your Autoship order arrives today!",
    "Your package arrives today!",
    "Your Autoship package will arrive today between 10 am and 2 pm",
    "Your package will arrive today between 8 am and 12 pm",
]
DELIVERED_SUBJECTS = [
    "Your Autoship order was delivered",
    "Your package has arrived!",
]
# Subjects of the other mail sent from the same address.
OTHER_SUBJECTS = [
    "Thanks for your Chewy order!",
    "We're getting your Autoship order ready",
    "Your Autoship order is getting packed up.",
    "Your package is on the way!",
    "Your order is on the way!",
    "Your Autoship order is on the way!",
    "Your package will arrive by Wed, Nov 29.",
    "Here’s an update on your recent order.",
    "Time to review your Autoship order",
    "Your Autoship order was canceled.",
    "Autoship #1 has been canceled.",
    "What do you think about your recent order?",
]


def _load(name: str) -> bytes:
    """Read a Chewy email fixture."""
    return Path(f"tests/test_emails/{name}").read_bytes()


async def _process(
    hass, raws: dict[bytes, bytes], sensor_type: str, subject: str | None = None
) -> dict:
    """Run GenericShipper against the given emails, keyed by message id.

    The mocked search returns every email whatever the search terms were, so a
    rejected subject is rejected by the local subject check.
    """

    async def fetch(_account, eid, _parts="(RFC822)"):
        key = eid if isinstance(eid, bytes) else str(eid).encode()
        return ("OK", [raws[key]])

    async def headers(_account, eids, *_args, **_kwargs):
        key = eids if isinstance(eids, bytes) else str(eids).encode()
        text = subject or email.message_from_bytes(raws[key])["Subject"]
        return ("OK", [f"Subject: {text}\r\n".encode()])

    base = "custom_components.mail_and_packages"
    with (
        patch(
            f"{base}.shippers.generic.search.email_search",
            return_value=("OK", [b" ".join(raws)]),
        ),
        patch(f"{base}.shippers.generic.helpers.email_fetch", side_effect=fetch),
        patch(f"{base}.utils.email.email_fetch", side_effect=fetch),
        patch(f"{base}.utils.shipper.email_fetch", side_effect=fetch),
        patch(
            f"{base}.shippers.generic.helpers.email_fetch_headers",
            side_effect=headers,
        ),
    ):
        return await GenericShipper(hass, {}).process(
            account=AsyncMock(), date="18-Dec-2026", sensor_type=sensor_type
        )


def test_chewy_registration():
    """Chewy sensors and shipper are registered."""
    sensor_keys = {"chewy_delivered", "chewy_delivering", "chewy_packages"}

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "chewy" in SHIPPERS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "sensor_type", "subject"),
    [
        *(
            ("chewy_out_for_delivery.eml", "chewy_delivering", subject)
            for subject in DELIVERING_SUBJECTS
        ),
        *(
            ("chewy_delivered.eml", "chewy_delivered", subject)
            for subject in DELIVERED_SUBJECTS
        ),
    ],
)
async def test_chewy_counts(hass, fixture, sensor_type, subject):
    """Each notice counts once, under its order number."""
    result = await _process(hass, {b"1": _load(fixture)}, sensor_type, subject)

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [ORDER]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "markup",
    ["Order #5200000001", "Order #\u200c5200000001\u200c", "your order #5200000001."],
)
async def test_chewy_order_number_markup(hass, markup):
    """The order number is read with or without zero-width characters."""
    raw = _load("chewy_delivered.eml").replace(
        b"Order #&zwnj;5200000001&zwnj;", markup.encode()
    )
    result = await _process(hass, {b"1": raw}, "chewy_delivered")

    assert result[ATTR_TRACKING] == [ORDER]


@pytest.mark.asyncio
@pytest.mark.parametrize("sensor_type", ["chewy_delivering", "chewy_delivered"])
@pytest.mark.parametrize("subject", [*OTHER_SUBJECTS, None])
async def test_chewy_other_mail_not_counted(hass, sensor_type, subject):
    """Other Chewy mail, and the opposite notice, does not count."""
    opposite = {
        "chewy_delivering": "chewy_delivered.eml",
        "chewy_delivered": "chewy_out_for_delivery.eml",
    }
    raw = _load(opposite[sensor_type])
    result = await _process(hass, {b"1": raw}, sensor_type, subject)

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_chewy_emails_count_per_order(hass):
    """Two emails for one order count once; a second order counts separately."""
    raw = _load("chewy_out_for_delivery.eml")
    other = raw.replace(ORDER.encode(), ORDER_2.encode())
    result = await _process(
        hass, {b"1": raw, b"2": raw, b"3": other}, "chewy_delivering"
    )

    assert result[ATTR_COUNT] == 2
    assert result[ATTR_TRACKING] == [ORDER, ORDER_2]


@pytest.mark.asyncio
async def test_chewy_delivered_clears_delivering(hass):
    """The delivered email clears the package its earlier notice added."""
    delivering = await _process(
        hass, {b"1": _load("chewy_out_for_delivery.eml")}, "chewy_delivering"
    )
    delivered = await _process(
        hass, {b"1": _load("chewy_delivered.eml")}, "chewy_delivered"
    )
    in_transit = {}

    data = {"chewy_delivering": 1, "chewy_delivered": 0, "chewy_packages": 1}
    details = {"chewy_delivering": delivering[ATTR_TRACKING], "chewy_delivered": []}
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["chewy_delivering"] == 1
    assert data["chewy_packages"] == 1

    data = {"chewy_delivering": 1, "chewy_delivered": 1, "chewy_packages": 1}
    details = {
        "chewy_delivering": delivering[ATTR_TRACKING],
        "chewy_delivered": delivered[ATTR_TRACKING],
    }
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["chewy_delivering"] == 0
    assert data["chewy_delivered"] == 1
    assert data["chewy_packages"] == 1
