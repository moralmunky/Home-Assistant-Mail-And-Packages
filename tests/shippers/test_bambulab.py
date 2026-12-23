"""Tests for the Bambu Lab shipper."""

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
    dedupe_marketplace_duplicates,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper

ORDER = "us800000000000000001"
ORDER_2 = "us800000000000000002"
USPS_NUMBER = "9200190000000000000000"
TODAY = "2026-12-10"

FIXTURES = {
    "bambulab_delivering": "bambulab_out_for_delivery.eml",
    "bambulab_delivered": "bambulab_delivered.eml",
}
# Subjects of the other mail sent from the same address.
OTHER_SUBJECTS = [
    f"Your order {ORDER} is confirmed",
    f"A shipment from order {ORDER} is on the way",
    "Your Bambu Lab verification code",
    "Your Credits have arrived",
]


def _load(name: str) -> bytes:
    """Read a Bambu Lab email fixture."""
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
            account=AsyncMock(), date="10-Dec-2026", sensor_type=sensor_type
        )


def test_bambulab_registration():
    """Bambu Lab sensors and shipper are registered."""
    sensor_keys = {"bambulab_delivered", "bambulab_delivering", "bambulab_packages"}

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "bambulab" in SHIPPERS


@pytest.mark.asyncio
@pytest.mark.parametrize("sensor_type", FIXTURES)
async def test_bambulab_counts(hass, sensor_type):
    """Each notice counts once, under its order number."""
    result = await _process(hass, {b"1": _load(FIXTURES[sensor_type])}, sensor_type)

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [ORDER]


@pytest.mark.asyncio
@pytest.mark.parametrize("sensor_type", FIXTURES)
@pytest.mark.parametrize("subject", OTHER_SUBJECTS)
async def test_bambulab_other_mail_not_counted(hass, sensor_type, subject):
    """Order, shipped and account mail from the same sender does not count."""
    raw = _load(FIXTURES[sensor_type])
    result = await _process(hass, {b"1": raw}, sensor_type, subject)

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor_type", "opposite"),
    [
        ("bambulab_delivering", "bambulab_delivered"),
        ("bambulab_delivered", "bambulab_delivering"),
    ],
)
async def test_bambulab_opposite_notice_not_counted(hass, sensor_type, opposite):
    """The delivered notice is not out for delivery, and the reverse."""
    result = await _process(hass, {b"1": _load(FIXTURES[opposite])}, sensor_type)

    assert result[ATTR_COUNT] == 0


@pytest.mark.asyncio
async def test_bambulab_emails_count_per_order(hass):
    """Two emails for one order count once; a second order counts separately."""
    raw = _load("bambulab_out_for_delivery.eml")
    other = raw.replace(ORDER.encode(), ORDER_2.encode())
    result = await _process(
        hass, {b"1": raw, b"2": raw, b"3": other}, "bambulab_delivering"
    )

    assert result[ATTR_COUNT] == 2
    assert result[ATTR_TRACKING] == [ORDER, ORDER_2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("carrier", "number"),
    [("USPS", USPS_NUMBER), ("Ontrac", "D10000000000001")],
)
async def test_bambulab_carrier_number(hass, carrier, number):
    """The carrier number is read from inside its link."""
    raw = (
        _load("bambulab_out_for_delivery.eml")
        .replace(b"USPS tracking", f"{carrier} tracking".encode())
        .replace(USPS_NUMBER.encode(), number.encode())
    )
    result = await _process(hass, {b"1": raw}, "bambulab_delivering")

    assert result["bambulab_carrier_tracking"] == {ORDER: number}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("carrier_number", "expected"), [(USPS_NUMBER, 0), ("9200190000000000000001", 1)]
)
async def test_bambulab_deduplicates_with_carrier(hass, carrier_number, expected):
    """A package USPS also reports is counted once, under USPS.

    The delivered email has no carrier number, so it relies on the number from
    the same day's out-for-delivery email.
    """
    delivering = await _process(
        hass, {b"1": _load("bambulab_out_for_delivery.eml")}, "bambulab_delivering"
    )
    delivered = await _process(
        hass, {b"1": _load("bambulab_delivered.eml")}, "bambulab_delivered"
    )
    assert "bambulab_carrier_tracking" not in delivered

    data = {
        "bambulab_delivered": delivered[ATTR_COUNT],
        "bambulab_packages": 1,
        "bambulab_carrier_tracking": delivering["bambulab_carrier_tracking"],
        "usps_delivered": 1,
    }
    details = {
        "bambulab_delivered": list(delivered[ATTR_TRACKING]),
        "usps_delivered": [carrier_number],
    }
    dedupe_marketplace_duplicates(data, details)

    assert data["usps_delivered"] == 1
    assert data["bambulab_delivered"] == expected
    assert data["bambulab_packages"] == expected


@pytest.mark.asyncio
async def test_bambulab_delivered_clears_delivering(hass):
    """The delivered email clears the package its earlier notice added."""
    delivering = await _process(
        hass, {b"1": _load("bambulab_out_for_delivery.eml")}, "bambulab_delivering"
    )
    delivered = await _process(
        hass, {b"1": _load("bambulab_delivered.eml")}, "bambulab_delivered"
    )
    in_transit = {}

    data = {"bambulab_delivering": 1, "bambulab_delivered": 0, "bambulab_packages": 1}
    details = {
        "bambulab_delivering": delivering[ATTR_TRACKING],
        "bambulab_delivered": [],
    }
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["bambulab_delivering"] == 1
    assert data["bambulab_packages"] == 1

    data = {"bambulab_delivering": 1, "bambulab_delivered": 1, "bambulab_packages": 1}
    details = {
        "bambulab_delivering": delivering[ATTR_TRACKING],
        "bambulab_delivered": delivered[ATTR_TRACKING],
    }
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["bambulab_delivering"] == 0
    assert data["bambulab_delivered"] == 1
    assert data["bambulab_packages"] == 1
