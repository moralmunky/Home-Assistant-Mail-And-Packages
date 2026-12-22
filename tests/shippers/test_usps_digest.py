"""Tests for USPS Daily Digest "Expected Today" packages."""

from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mail_and_packages.const import ATTR_USPS_DIGEST_PACKAGES
from custom_components.mail_and_packages.coordinator import MailDataUpdateCoordinator
from custom_components.mail_and_packages.coordinator.tracking import (
    add_digest_packages,
    unreported_digest_packages,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.shippers.usps import (
    USPSShipper,
    _digest_numbers,
)
from custom_components.mail_and_packages.shippers.usps.digest import (
    expected_today_numbers,
)
from tests.const import FAKE_CONFIG_DATA

RX = "9200190000000000000001"
STORE = "9200190000000000000002"
DIGEST_DAY = date(2026, 12, 21)
USPS = "custom_components.mail_and_packages.shippers.usps"
COORDINATOR = "custom_components.mail_and_packages.coordinator"


def _load(name: str) -> bytes:
    """Read an email fixture."""
    return Path(f"tests/test_emails/{name}").read_bytes()


def test_only_expected_today_is_read():
    """Later, awaited and outbound packages are left out; no number repeats."""
    raw = _load("informed_delivery_packages.eml")
    assert _digest_numbers(raw, DIGEST_DAY) == [RX, STORE]


def test_real_layout_digest():
    """The digest fixture from 2022 has one package today and one later."""
    raw = _load("new_informed_delivery.eml")
    assert _digest_numbers(raw, date(2022, 10, 31)) == ["9214490276543059184146"]


def test_prior_day_digest_ignored():
    """Yesterday's "Expected Today" says nothing about today."""
    raw = _load("informed_delivery_packages.eml")
    assert _digest_numbers(raw, date(2026, 12, 22)) == []


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p>No packages section</p>", []),
        ("<p>today-package-div as text only</p>", []),
        ('<div id="today-package-div"></div>', []),
        (
            f'<div id="m_35today-package-div"><b id="m_35pra-tracking-number-id">{RX}</b></div>',
            [RX],
        ),
        (
            '<div id="today-package-div"><b id="pra-tracking-number-id">None</b></div>',
            [],
        ),
    ],
)
def test_expected_today_numbers(html, expected):
    """Missing, empty, forwarded and unusable blocks are handled."""
    assert expected_today_numbers(html) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("use_cache", [True, False])
async def test_expected_today_packages(hass, use_cache):
    """Packages are read from the digest found by the Informed Delivery search."""
    raw = _load("informed_delivery_packages.eml")
    fetch = AsyncMock(return_value=("OK", [b"1 FETCH", raw]))
    cache = AsyncMock(fetch=fetch) if use_cache else None

    with (
        patch(f"{USPS}.email_search", return_value=("OK", [b"1 2"])),
        patch(f"{USPS}.email_fetch", fetch),
        patch(f"{USPS}.get_today", return_value=DIGEST_DAY),
    ):
        result = await USPSShipper(hass, {}).expected_today_packages(AsyncMock(), cache)

    assert result == [RX, STORE]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [("BAD", [b"1"]), ("OK", [None]), ("OK", [b""])])
async def test_expected_today_packages_no_digest(hass, response):
    """A failed or empty search gives no packages."""
    with patch(f"{USPS}.email_search", return_value=response):
        assert await USPSShipper(hass, {}).expected_today_packages(AsyncMock()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor", "expected"), [("usps_delivering", [RX]), ("usps_delivered", None)]
)
async def test_digest_read_with_usps_delivering(hass, sensor, expected):
    """Only the usps_delivering sensor reads the digest."""
    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [b""]),
        ),
        patch.object(USPSShipper, "expected_today_packages", return_value=[RX]),
    ):
        result = await GenericShipper(hass, {}).process(
            AsyncMock(), "21-Dec-2026", sensor
        )

    assert result.get(ATTR_USPS_DIGEST_PACKAGES) == expected


@pytest.mark.parametrize(
    ("details", "extra", "expected"),
    [
        ({}, {}, [RX]),
        ({"usps_delivering": [RX]}, {}, []),
        ({"usps_delivered_window": [RX]}, {}, []),
        ({"usps_exception": [RX]}, {}, [RX]),
        ({"etsy_delivered": ["1"]}, {"etsy_carrier_tracking": {"1": RX}}, []),
        ({"etsy_delivered": ["1"]}, {"etsy_carrier_tracking": {"1": STORE}}, [RX]),
    ],
)
def test_unreported_digest_packages(details, extra, expected):
    """A package another email accounts for is left to that email."""
    data = {ATTR_USPS_DIGEST_PACKAGES: [RX], **extra}

    assert unreported_digest_packages(data, details) == expected
    assert ATTR_USPS_DIGEST_PACKAGES not in data


def test_unreported_digest_packages_without_digest():
    """Nothing is added when the digest was not read."""
    assert unreported_digest_packages({}, {}) == []


def test_add_digest_packages_already_tracked():
    """A number tracked from an older email is not a second package."""
    data = {"usps_delivering": 0, "usps_packages": 1, "usps_tracking": [RX]}
    add_digest_packages(data, [RX])
    assert data == {"usps_delivering": 1, "usps_packages": 1, "usps_tracking": [RX]}


def test_add_digest_packages_without_packages_sensor():
    """The packages sensor is optional, and no USPS sensor means no change."""
    data = {"usps_delivering": 1, "usps_tracking": [STORE]}
    add_digest_packages(data, [RX])
    assert data == {"usps_delivering": 2, "usps_tracking": [STORE, RX]}

    data = {}
    add_digest_packages(data, [RX])
    assert data == {}


async def _scan(coordinator, hass, shipper_data: dict) -> dict:
    """Run one full scan with the given shipper results."""
    config = {
        **FAKE_CONFIG_DATA,
        "resources": [
            "usps_delivering",
            "usps_delivered",
            "usps_packages",
            "etsy_delivered",
            "zpackages_transit",
        ],
    }
    cache = AsyncMock()
    cache.set_account = lambda account: None
    coordinator.email_cache = cache
    with (
        patch.object(coordinator, "_get_imap_connection", return_value=AsyncMock()),
        patch.object(coordinator, "_update_shippers", return_value=shipper_data),
        patch(f"{COORDINATOR}.logout"),
    ):
        return await coordinator.process_emails(hass, config)


@pytest.mark.asyncio
async def test_digest_package_lifecycle(hass):
    """Digest package counts until its delivery is reported, and never lingers."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)
    empty = {"usps_delivering": 0, "usps_packages": 0}

    data = await _scan(coordinator, hass, {**empty, ATTR_USPS_DIGEST_PACKAGES: [RX]})
    assert data["usps_delivering"] == 1
    assert data["usps_packages"] == 1
    assert data["usps_tracking"] == [RX]
    assert data["zpackages_transit"] == 1

    # The seller reports the delivery: its count stands, USPS drops the package.
    data = await _scan(
        coordinator,
        hass,
        {
            **empty,
            ATTR_USPS_DIGEST_PACKAGES: [RX],
            "etsy_delivered": 1,
            "etsy_carrier_tracking": {"1": RX},
            "_tracking_details": {"etsy_delivered": ["1"]},
        },
    )
    assert data["usps_delivering"] == 0
    assert data["etsy_delivered"] == 1
    assert data["zpackages_transit"] == 0

    # Next day: no digest entry, and nothing was left in the tracking store.
    data = await _scan(coordinator, hass, dict(empty))
    assert data["usps_delivering"] == 0
    assert data["usps_packages"] == 0
