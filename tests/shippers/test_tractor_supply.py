"""Tests for the Tractor Supply shipper."""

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

ORDER = "1190000001"
ORDER_2 = "1190000002"
TODAY = "2025-08-14"
OUT_FOR_DELIVERY = "tractor_supply_out_for_delivery.eml"
DELIVERED = "tractor_supply_delivered.eml"

# Subjects of the other order mail Tractor Supply sends.
OTHER_SUBJECTS = [
    "Thank you for ordering from Tractor Supply Co.!",
    "Your order has shipped!",
    "Your Tractor Supply Company order has been returned",
    "Your recent order...",
    "Your Same-Day Delivery Reward is Waiting!",
]


def _load(name: str) -> bytes:
    """Read a Tractor Supply email fixture."""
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


def test_tractor_supply_registration():
    """Tractor Supply sensors and shipper are registered."""
    sensor_keys = {
        "tractor_supply_delivered",
        "tractor_supply_delivering",
        "tractor_supply_packages",
    }

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "tractor_supply" in SHIPPERS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "sensor_type"),
    [
        (OUT_FOR_DELIVERY, "tractor_supply_delivering"),
        (DELIVERED, "tractor_supply_delivered"),
    ],
)
async def test_tractor_supply_counts(hass, fixture, sensor_type):
    """Each notice counts once, under its order number."""
    result = await _process(hass, {b"1": _load(fixture)}, sensor_type)

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [ORDER]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "sensor_type"),
    [
        (DELIVERED, "tractor_supply_delivering"),
        (OUT_FOR_DELIVERY, "tractor_supply_delivered"),
    ],
)
@pytest.mark.parametrize("subject", [*OTHER_SUBJECTS, None])
async def test_tractor_supply_other_mail_not_counted(
    hass, fixture, sensor_type, subject
):
    """Other Tractor Supply mail, and the opposite notice, does not count."""
    result = await _process(hass, {b"1": _load(fixture)}, sensor_type, subject)

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_tractor_supply_emails_count_per_order(hass):
    """Two emails for one order count once; a second order counts separately."""
    raw = _load(OUT_FOR_DELIVERY)
    other = raw.replace(ORDER.encode(), ORDER_2.encode())
    result = await _process(
        hass, {b"1": raw, b"2": raw, b"3": other}, "tractor_supply_delivering"
    )

    assert result[ATTR_COUNT] == 2
    assert result[ATTR_TRACKING] == [ORDER, ORDER_2]


@pytest.mark.asyncio
async def test_tractor_supply_delivered_clears_delivering(hass):
    """The delivered email clears the package its earlier notice added."""
    delivering = await _process(
        hass, {b"1": _load(OUT_FOR_DELIVERY)}, "tractor_supply_delivering"
    )
    delivered = await _process(
        hass, {b"1": _load(DELIVERED)}, "tractor_supply_delivered"
    )
    in_transit = {}

    data = {
        "tractor_supply_delivering": 1,
        "tractor_supply_delivered": 0,
        "tractor_supply_packages": 1,
    }
    details = {"tractor_supply_delivering": delivering[ATTR_TRACKING]}
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["tractor_supply_delivering"] == 1

    data = {
        "tractor_supply_delivering": 1,
        "tractor_supply_delivered": 1,
        "tractor_supply_packages": 1,
    }
    details = {
        "tractor_supply_delivering": delivering[ATTR_TRACKING],
        "tractor_supply_delivered": delivered[ATTR_TRACKING],
    }
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["tractor_supply_delivering"] == 0
    assert data["tractor_supply_delivered"] == 1
    assert data["tractor_supply_packages"] == 1
