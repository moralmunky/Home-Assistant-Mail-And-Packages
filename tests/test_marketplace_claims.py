"""Tests for stored marketplace packages that a carrier claims later."""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.mail_and_packages.const import MARKETPLACE_CARRIER_TRACKING
from custom_components.mail_and_packages.coordinator import MailDataUpdateCoordinator

BASE = "custom_components.mail_and_packages.coordinator"
DAY_1 = "2026-12-18T09:00:00"
DAY_1_LATER = "2026-12-18T15:00:00"
DAY_2 = "2026-12-19T09:00:00"

ORDER = "ORDER1"
ORDER_2 = "ORDER2"
FEDEX = "399999999999"
UPS = "1Z999AA10123456784"
DHL = "420" + "2" * 28


@pytest.fixture
def scan(hass, freezer):
    """Return a function that runs one full scan with the given results."""
    resources = [
        f"{prefix}_{state}"
        for prefix in ("etsy", "ebay", "fedex", "ups", "dhl")
        for state in ("delivering", "delivered", "packages")
    ]
    coordinator = MailDataUpdateCoordinator(
        hass,
        {
            "host": "imap.test.email",
            "scan_interval": 5,
            "imap_timeout": 30,
            "resources": [
                *resources,
                "zpackages_transit",
                "zpackages_delivering",
                "zpackages_delivered",
            ],
        },
    )

    async def _scan(
        when: str,
        details: dict[str, list[str]] | None = None,
        carriers: dict[str, dict[str, str]] | None = None,
    ) -> dict:
        freezer.move_to(when)
        details = {sensor: list(ids) for sensor, ids in (details or {}).items()}
        results = dict.fromkeys(resources, 0)
        for sensor, ids in details.items():
            if sensor in resources:
                results[sensor] = len(ids)
                results[f"{sensor.rsplit('_', 1)[0]}_packages"] += len(ids)
        for prefix, mapping in (carriers or {}).items():
            results[f"{prefix}_carrier_tracking"] = dict(mapping)
        results["_tracking_details"] = details
        coordinator.email_cache = AsyncMock(set_account=Mock())
        with (
            patch.object(coordinator, "_setup_image_config", return_value={}),
            patch.object(coordinator, "_get_imap_connection"),
            patch.object(coordinator, "_sync_cache_uidvalidity"),
            patch.object(coordinator, "_update_shippers", return_value=results),
            patch(f"{BASE}.logout"),
        ):
            return await coordinator.process_emails(hass, {})

    _scan.coordinator = coordinator
    return _scan


def _counts(data: dict, prefix: str) -> tuple[int, int, int]:
    """Return a shipper's delivering, delivered and packages counts."""
    return tuple(
        data[f"{prefix}_{state}"] for state in ("delivering", "delivered", "packages")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [FEDEX, UPS.lower()])
async def test_claimed_later_same_day(scan, number):
    """A carrier notice later that day takes the package over."""
    etsy = {"etsy_delivering": [ORDER]}
    carriers = {"etsy": {ORDER: number}}
    data = await scan(DAY_1, etsy, carriers)
    assert _counts(data, "etsy") == (1, 0, 1)

    carrier = "fedex" if number == FEDEX else "ups"
    claim = {f"{carrier}_delivering": [number.upper()]}
    data = await scan(DAY_1_LATER, {**etsy, **claim}, carriers)
    assert _counts(data, "etsy") == (0, 0, 0)
    assert _counts(data, carrier) == (1, 0, 1)
    assert data["zpackages_delivering"] == 1

    data = await scan(DAY_2)
    assert _counts(data, "etsy") == (0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["delivering", "delivered", "delivered_window"])
async def test_claimed_on_a_later_day(scan, state):
    """The carrier number is remembered after the marketplace email ages out."""
    await scan(DAY_1, {"etsy_delivering": [ORDER]}, {"etsy": {ORDER: FEDEX}})

    data = await scan(DAY_2, {f"fedex_{state}": [FEDEX]})
    assert _counts(data, "etsy") == (0, 0, 0)
    assert scan.coordinator._marketplace_carriers["etsy"] == {}


@pytest.mark.asyncio
async def test_delivered_record_released(scan):
    """A stored marketplace delivery is not counted next to the carrier's."""
    etsy = {"etsy_delivered": [ORDER]}
    carriers = {"etsy": {ORDER: FEDEX}}
    data = await scan(DAY_1, etsy, carriers)
    assert _counts(data, "etsy") == (0, 1, 1)

    data = await scan(DAY_1_LATER, {**etsy, "fedex_delivered": [FEDEX]}, carriers)
    assert _counts(data, "etsy") == (0, 0, 0)
    assert _counts(data, "fedex") == (0, 1, 1)
    assert data["zpackages_delivered"] == 1


@pytest.mark.asyncio
async def test_only_the_claimed_package_is_released(scan):
    """Another package from the same marketplace stays."""
    etsy = {"etsy_delivering": [ORDER, ORDER_2]}
    carriers = {"etsy": {ORDER: FEDEX, ORDER_2: UPS}}
    await scan(DAY_1, etsy, carriers)

    data = await scan(DAY_1_LATER, {**etsy, "fedex_delivering": [FEDEX]}, carriers)
    assert _counts(data, "etsy") == (1, 0, 1)
    assert list(scan.coordinator._in_transit_tracking["etsy"]) == [ORDER_2]


@pytest.mark.asyncio
async def test_unclaimed_package_stays(scan):
    """Without a carrier claim the package is still counted, as before."""
    await scan(DAY_1, {"etsy_delivering": [ORDER]}, {"etsy": {ORDER: FEDEX}})

    data = await scan(DAY_2, {"fedex_delivering": ["388888888888"]})
    assert _counts(data, "etsy") == (0, 0, 1)
    assert scan.coordinator._marketplace_carriers["etsy"] == {ORDER: FEDEX}


@pytest.mark.asyncio
async def test_exception_notice_is_not_a_claim(scan):
    """A carrier exception counts no package, so the marketplace keeps it."""
    await scan(DAY_1, {"etsy_delivering": [ORDER]}, {"etsy": {ORDER: FEDEX}})

    data = await scan(DAY_2, {"fedex_exception": [FEDEX]})
    assert _counts(data, "etsy") == (0, 0, 1)
    assert _counts(data, "fedex") == (0, 0, 0)


@pytest.mark.asyncio
async def test_dhl_attribution_releases_stored_package(scan):
    """A package stored before its DHL number was known moves to DHL."""
    ebay = {"ebay_delivering": [ORDER]}
    await scan(DAY_1, ebay)

    data = await scan(DAY_1_LATER, ebay, {"ebay": {ORDER: DHL}})
    assert _counts(data, "ebay") == (0, 0, 0)
    assert _counts(data, "dhl") == (1, 0, 1)


@pytest.mark.asyncio
async def test_remembered_numbers_are_pruned(scan):
    """A carrier number is forgotten once its package has expired."""
    await scan(DAY_1, {"etsy_delivering": [ORDER]}, {"etsy": {ORDER: FEDEX}})
    await scan("2027-01-05T09:00:00")
    await scan("2027-01-05T10:00:00")

    assert scan.coordinator._marketplace_carriers["etsy"] == {}


@pytest.mark.asyncio
async def test_no_marketplaces_configured(scan):
    """Nothing is released when no marketplace is registered."""
    with patch.dict(MARKETPLACE_CARRIER_TRACKING, clear=True):
        data = await scan(DAY_1, {"fedex_delivering": [FEDEX]})

    assert _counts(data, "fedex") == (1, 0, 1)
    assert scan.coordinator._marketplace_carriers == {}
