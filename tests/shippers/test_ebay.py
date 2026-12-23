"""Tests for eBay delivered notices."""

import email
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    ATTR_COUNT,
    ATTR_TRACKING,
    SENSOR_DATA,
    SENSOR_TYPES,
)
from custom_components.mail_and_packages.coordinator.tracking import (
    apply_tracking_state,
    attribute_dhl_marketplace_packages,
    dedupe_marketplace_duplicates,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper

ORDER = "12-34567-89012"
TRACKING = "420" + "2" * 28
TODAY = "2026-12-18"

# Subjects of the other order mail sent from the same address.
OTHER_SUBJECTS = [
    "Out for delivery: Wireless Noise-Cancelling Earbuds",
    "✅ ORDER CONFIRMED: Example Label Printer...",
    "🚚 ORDER UPDATE: Example Label Printer...",
    "🚚 EARLY DELIVERY UPDATE: Example Label Printer...",
    "🚚 An update on your order",
    "Your package is now with its carrier!",
    "John, your order is confirmed",
    "John, share feedback on your recent purchase",
]


def _load(name: str) -> bytes:
    """Read an eBay email fixture."""
    return Path(f"tests/test_emails/{name}").read_bytes()


def _out_for_delivery_with_order() -> bytes:
    """Return the out-for-delivery fixture with an order number added."""
    return _load("ebay_out_for_delivery.eml").replace(
        b"<p>Carrier:", f"<p>Order number: {ORDER}</p>\n    <p>Carrier:".encode()
    )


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


def test_ebay_delivered_registration():
    """The eBay delivered sensor is registered."""
    assert "ebay_delivered" in SENSOR_DATA
    assert "ebay_delivered" in SENSOR_TYPES


@pytest.mark.asyncio
async def test_ebay_delivered(hass):
    """A delivered email counts once, under its order number."""
    result = await _process(hass, {b"1": _load("ebay_delivered.eml")}, "ebay_delivered")

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [ORDER]
    assert not result.get("ebay_carrier_tracking")


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", OTHER_SUBJECTS)
async def test_ebay_other_mail_not_delivered(hass, subject):
    """Other eBay order mail does not count as delivered."""
    result = await _process(
        hass, {b"1": _load("ebay_delivered.eml")}, "ebay_delivered", subject
    )

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_ebay_delivered_not_delivering(hass):
    """The delivered email does not count as out for delivery."""
    result = await _process(
        hass, {b"1": _load("ebay_delivered.eml")}, "ebay_delivering"
    )

    assert result[ATTR_COUNT] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("order_first", [True, False])
async def test_ebay_prefers_order_number(hass, order_first):
    """With both numbers present the order number is the id, in either order."""
    raw = _out_for_delivery_with_order()
    if order_first:
        order_line = f"<p>Order number: {ORDER}</p>\n    ".encode()
        raw = raw.replace(order_line, b"").replace(
            b"<p>Tracking", order_line + b"<p>Tracking"
        )
    result = await _process(hass, {b"1": raw}, "ebay_delivering")

    assert result[ATTR_TRACKING] == [ORDER]
    # The carrier number is still found, so DHL attribution keeps working.
    assert result["ebay_carrier_tracking"] == {ORDER: TRACKING}


@pytest.mark.asyncio
async def test_ebay_falls_back_to_tracking_number(hass):
    """Without an order number the tracking number is the id, as before."""
    result = await _process(
        hass, {b"1": _load("ebay_out_for_delivery.eml")}, "ebay_delivering"
    )

    assert result[ATTR_TRACKING] == [TRACKING]


@pytest.mark.asyncio
async def test_ebay_delivered_clears_delivering(hass):
    """The delivered email clears the package its earlier notice added."""
    delivering = await _process(
        hass, {b"1": _out_for_delivery_with_order()}, "ebay_delivering"
    )
    delivered = await _process(
        hass, {b"1": _load("ebay_delivered.eml")}, "ebay_delivered"
    )
    in_transit = {}

    data = {"ebay_delivering": 1, "ebay_delivered": 0, "ebay_packages": 1}
    details = {"ebay_delivering": delivering[ATTR_TRACKING], "ebay_delivered": []}
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["ebay_delivering"] == 1

    data = {"ebay_delivering": 1, "ebay_delivered": 1, "ebay_packages": 1}
    details = {
        "ebay_delivering": delivering[ATTR_TRACKING],
        "ebay_delivered": delivered[ATTR_TRACKING],
    }
    apply_tracking_state(in_transit, data, details, TODAY, 14)
    assert data["ebay_delivering"] == 0
    assert data["ebay_delivered"] == 1
    assert data["ebay_packages"] == 1


@pytest.mark.asyncio
async def test_ebay_delivered_follows_package_to_dhl(hass):
    """A package attributed to DHL that day is delivered under DHL."""
    delivering = await _process(
        hass, {b"1": _out_for_delivery_with_order()}, "ebay_delivering"
    )
    delivered = await _process(
        hass, {b"1": _load("ebay_delivered.eml")}, "ebay_delivered"
    )
    data = {
        "ebay_delivering": 1,
        "ebay_delivered": 1,
        "ebay_packages": 2,
        "ebay_carrier_tracking": delivering["ebay_carrier_tracking"],
        "dhl_delivering": 0,
        "dhl_delivered": 0,
        "dhl_packages": 0,
    }
    details = {
        "ebay_delivering": delivering[ATTR_TRACKING],
        "ebay_delivered": delivered[ATTR_TRACKING],
    }

    attribute_dhl_marketplace_packages(data, details)
    dedupe_marketplace_duplicates(data, details)
    apply_tracking_state({"dhl": {TRACKING: TODAY}}, data, details, TODAY, 14)

    assert data["ebay_delivering"] == 0
    assert data["ebay_delivered"] == 0
    assert data["dhl_delivering"] == 0
    assert data["dhl_delivered"] == 1
