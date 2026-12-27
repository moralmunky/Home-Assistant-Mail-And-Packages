"""Tests for MailDataUpdateCoordinator sensor processing."""

import asyncio
import datetime as dt
from http import HTTPStatus
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientResponseError
from aioimaplib import AioImapException
from freezegun import freeze_time
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mail_and_packages.const import CONF_FOLDER, DOMAIN
from custom_components.mail_and_packages.coordinator import MailDataUpdateCoordinator
from custom_components.mail_and_packages.coordinator.helpers import (
    setup_image_config,
    sum_delivered_counts,
    sum_delivering_counts,
    sum_transit_counts,
    update_shippers,
)
from custom_components.mail_and_packages.coordinator.tracking import (
    MailDeliveredLatchState,
    apply_tracking_state,
    latch_mail_delivered,
)
from custom_components.mail_and_packages.utils.cache import EmailCache
from custom_components.mail_and_packages.utils.imap import InvalidAuth
from tests.const import FAKE_CONFIG_DATA, FAKE_CONFIG_DATA_USPS_DELIVERED


@pytest.mark.asyncio
async def test_process_emails_batch_success(hass):
    """Test process_emails processes sensors in batch successfully."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    mock_shipper = AsyncMock()
    mock_shipper.name = "test_shipper"
    mock_shipper.process_batch.return_value = {
        "test_sensor": 5,
        "test_attribute": "value",
    }

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        data = await coordinator.process_emails(hass, FAKE_CONFIG_DATA)

    assert data["test_sensor"] == 5
    assert data["test_attribute"] == "value"


@pytest.mark.asyncio
async def test_process_emails_batch_exception(hass, caplog):
    """Test process_emails handles exception during batch processing."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    mock_shipper = AsyncMock()
    mock_shipper.name = "test_shipper"
    mock_shipper.process_batch.side_effect = AioImapException("Test error")

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        await coordinator.process_emails(hass, FAKE_CONFIG_DATA)

    assert "Error processing shipper test_shipper: Test error" in caplog.text


@pytest.mark.asyncio
async def test_process_emails_invalid_return(hass):
    """Test process_emails gracefully handles non-dict return."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    mock_shipper = AsyncMock()
    mock_shipper.name = "test_shipper"
    mock_shipper.process_batch.return_value = "invalid data"

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        data = await coordinator.process_emails(hass, FAKE_CONFIG_DATA)

    # Should just not crash, missing data ok
    assert "test_sensor" not in data


@pytest.mark.asyncio
async def test_mail_delivered_latches_on_across_polls(hass):
    """usps_mail_delivered should stay on for the rest of the day once seen.

    The underlying IMAP search is re-run and re-verified on every poll, so a
    transient miss must not flip a real delivery back to off — that would
    make an off->on state-trigger automation re-fire on every scan cycle.
    """
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA_USPS_DELIVERED)

    mock_shipper = AsyncMock()
    mock_shipper.name = "usps"
    mock_shipper.process_batch.side_effect = [
        {"usps_mail_delivered": 1},
        {"usps_mail_delivered": 0},
        {"usps_mail_delivered": 0},
    ]

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
        freeze_time("2026-08-05 14:17:32"),
    ):
        first = await coordinator.process_emails(hass, FAKE_CONFIG_DATA_USPS_DELIVERED)
        assert first["usps_mail_delivered"] == 1

        # Two subsequent polls where the live search comes back empty (the
        # flaky re-evaluation this bug is about) must not clear the flag.
        second = await coordinator.process_emails(hass, FAKE_CONFIG_DATA_USPS_DELIVERED)
        assert second["usps_mail_delivered"] == 1

        third = await coordinator.process_emails(hass, FAKE_CONFIG_DATA_USPS_DELIVERED)
        assert third["usps_mail_delivered"] == 1


@pytest.mark.asyncio
async def test_mail_delivered_latch_resets_on_new_day(hass):
    """usps_mail_delivered latch must reset once the day rolls over."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA_USPS_DELIVERED)

    mock_shipper = AsyncMock()
    mock_shipper.name = "usps"

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        mock_shipper.process_batch.return_value = {"usps_mail_delivered": 1}
        with freeze_time("2026-08-05 14:17:32"):
            day_one = await coordinator.process_emails(
                hass, FAKE_CONFIG_DATA_USPS_DELIVERED
            )
        assert day_one["usps_mail_delivered"] == 1

        # New day, no mail delivered yet — the latch from yesterday must not
        # leak through even though it's the same coordinator instance.
        mock_shipper.process_batch.return_value = {"usps_mail_delivered": 0}
        with freeze_time("2026-08-06 08:00:00"):
            day_two = await coordinator.process_emails(
                hass, FAKE_CONFIG_DATA_USPS_DELIVERED
            )
        assert day_two["usps_mail_delivered"] == 0


def test_latch_mail_delivered_noop_when_sensor_not_present(hass):
    """_latch_mail_delivered must not add the key when the sensor isn't in use."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {"some_other_sensor": 1}
    coordinator._latch_mail_delivered(data, "2026-08-05")

    assert "usps_mail_delivered" not in data
    assert coordinator._mail_delivered_latch_state == MailDeliveredLatchState()
    assert coordinator._mail_delivered_latch_date is None
    assert coordinator._mail_delivered_latched is False


def test_mail_delivered_latch_state_properties_and_direct():
    """Test MailDeliveredLatchState dataclass and latch_mail_delivered function directly."""
    initial_state = MailDeliveredLatchState()
    assert initial_state.date is None
    assert initial_state.latched is False

    # Sensor not present
    data = {"usps_mail": 2}
    result = latch_mail_delivered(initial_state, data, "2026-08-05")
    assert result == initial_state
    assert "usps_mail_delivered" not in data

    # Sensor not present with dict input
    dict_state = {"date": "2026-08-04", "latched": True}
    result_from_dict = latch_mail_delivered(dict_state, data, "2026-08-05")
    assert result_from_dict == MailDeliveredLatchState(date="2026-08-04", latched=True)

    # Sensor present, seen for the first time
    data = {"usps_mail_delivered": 1}
    state = latch_mail_delivered(initial_state, data, "2026-08-05")
    assert state.date == "2026-08-05"
    assert state.latched is True
    assert data["usps_mail_delivered"] == 1

    # Next poll on same day, sensor drops to 0, latch stays on
    data = {"usps_mail_delivered": 0}
    state = latch_mail_delivered(state, data, "2026-08-05")
    assert state.date == "2026-08-05"
    assert state.latched is True
    assert data["usps_mail_delivered"] == 1

    # Next day, latch resets
    data = {"usps_mail_delivered": 0}
    state = latch_mail_delivered(state, data, "2026-08-06")
    assert state.date == "2026-08-06"
    assert state.latched is False
    assert data["usps_mail_delivered"] == 0

    # Test backward-compatible dict input with sensor present
    dict_state_active = {"date": "2026-08-05", "latched": True}
    data = {"usps_mail_delivered": 0}
    state = latch_mail_delivered(dict_state_active, data, "2026-08-05")
    assert state == MailDeliveredLatchState(date="2026-08-05", latched=True)
    assert data["usps_mail_delivered"] == 1


def test_coordinator_mail_delivered_latch_property_setters(hass):
    """Test backward-compatible property setters on MailDataUpdateCoordinator."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._mail_delivered_latch_date = "2026-08-05"
    assert coordinator._mail_delivered_latch_state.date == "2026-08-05"
    assert coordinator._mail_delivered_latch_date == "2026-08-05"

    coordinator._mail_delivered_latched = True
    assert coordinator._mail_delivered_latch_state.latched is True
    assert coordinator._mail_delivered_latched is True


@pytest.mark.asyncio
async def test_async_update_data_timeout_logs_and_returns_cached_data(hass, caplog):
    """When the scan exceeds its time budget, log an error and return cached data if available."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator.timeout = 0.01

    async def _slow_process(*args, **kwargs):
        await asyncio.sleep(1)
        return {}

    # Initial scan without prior data raises UpdateFailed
    with (
        patch.object(coordinator, "process_emails", side_effect=_slow_process),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    assert "scan exceeded its" in caplog.text
    assert "time budget" in caplog.text

    # Scan with prior cached data returns cached data instead of raising
    coordinator._data = {"mail_updated": "test_time", "usps_mail": 2}
    with patch.object(coordinator, "process_emails", side_effect=_slow_process):
        res = await coordinator._async_update_data()
        assert res == {"mail_updated": "test_time", "usps_mail": 2}


@pytest.mark.asyncio
async def test_get_imap_connection_invalid_auth(hass):
    """Test _get_imap_connection handles InvalidAuth."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            side_effect=InvalidAuth("Invalid credentials"),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._get_imap_connection(FAKE_CONFIG_DATA)


@pytest.mark.asyncio
async def test_get_imap_connection_exception(hass):
    """Test _get_imap_connection handles generic Exception."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)
    issue_registry = ir.async_get(hass)

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            side_effect=Exception("Connection refused"),
        ),
        pytest.raises(UpdateFailed, match="Login failed"),
    ):
        await coordinator._get_imap_connection(FAKE_CONFIG_DATA)

    assert (DOMAIN, "auth_failed") not in issue_registry.issues

    # Transient Exchange XOAUTH2 backend error raises UpdateFailed without creating auth_failed repair
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            side_effect=AioImapException("User is authenticated but not connected."),
        ),
        pytest.raises(
            UpdateFailed,
            match="Login failed: User is authenticated but not connected",
        ),
    ):
        await coordinator._get_imap_connection(FAKE_CONFIG_DATA)

    assert (DOMAIN, "auth_failed") not in issue_registry.issues


@pytest.mark.asyncio
async def test_process_emails_no_shipper(hass):
    """Test process_emails skips if no shipper is found."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=None,
        ),
    ):
        data = await coordinator.process_emails(hass, FAKE_CONFIG_DATA)

    # Dictionary returned with nothing added since no shipper available
    assert "test_sensor" not in data


@pytest.mark.asyncio
async def test_aggregate_package_counts(hass):
    """Test that package counts are correctly aggregated."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Mock data to be aggregated
    test_data = {
        "zpackages_transit": 0,
        "zpackages_delivering": 0,
        "zpackages_delivered": 0,
        "usps_delivering": 1,
        "usps_delivered": 1,
        "ups_delivering": 2,
        "ups_delivered": 0,
        "fedex_delivering": 1,
        "fedex_packages": 3,
        "fedex_delivered": 2,
        "amazon_packages": 5,
        "amazon_delivering": 2,
        "amazon_delivered": 1,
        "amazon_exception": 1,
        "dhl_exception": 1,
        "unknown_sensor": 99,
        "amazon_delivered_by_others": 10,  # Should be excluded from zpackages_delivered
        "usps_mail_delivered": 3,  # Should be excluded — these are mail pieces, not packages
    }

    coordinator._aggregate_package_counts(test_data)

    # Expected Transit:
    # usps_delivering (1) + ups_delivering (2) + fedex_delivering (1)
    # + amazon_packages (5) + amazon_exception (1) + dhl_exception (1)
    # = 1 + 2 + 1 + 5 + 1 + 1 = 11
    # fedex_packages (3) is a _delivering + _delivered rollup, so it is not
    # counted: its 2 delivered packages are not in transit.
    assert test_data["zpackages_transit"] == 11

    # Expected Delivering:
    # usps_delivering (1) + ups_delivering (2) + amazon_delivering (2)
    # + fedex_delivering (1) = 6
    assert test_data["zpackages_delivering"] == 6

    # Expected Delivered:
    # usps_delivered (1) + fedex_delivered (2) + amazon_delivered (1)
    # ups_delivered (0) is ignored as it is <= 0
    # amazon_delivered_by_others (10) and usps_mail_delivered (3) are excluded
    # = 1 + 2 + 1 = 4
    assert test_data["zpackages_delivered"] == 4


@pytest.mark.asyncio
async def test_aggregate_package_counts_no_resource(hass):
    """Test that aggregation doesn't add sensors not in initialize_data."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    test_data = {
        "usps_delivering": 1,
    }

    coordinator._aggregate_package_counts(test_data)

    assert "zpackages_transit" not in test_data
    assert "zpackages_delivered" not in test_data


@pytest.mark.asyncio
async def test_aggregate_transit_excludes_delivered_packages(hass):
    """A delivered package must not stay in the in-transit rollup.

    Regression test: *_packages is a rollup of *_delivering + *_delivered, so
    once the only package of the day is delivered *_delivering drops to 0
    while *_packages stays at 1. Counting *_packages as transit reported that
    single package as both "1 in transit" and "1 delivered" for the rest of
    the day, until the counts reset at midnight.
    """
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Out for delivery: one package, in transit.
    out_for_delivery = {
        "zpackages_transit": 0,
        "zpackages_delivered": 0,
        "fedex_delivering": 1,
        "fedex_delivered": 0,
        "fedex_packages": 1,
    }
    coordinator._aggregate_package_counts(out_for_delivery)
    assert out_for_delivery["zpackages_transit"] == 1
    assert out_for_delivery["zpackages_delivered"] == 0

    # Delivered: the same package, no longer in transit.
    delivered = {
        "zpackages_transit": 0,
        "zpackages_delivered": 0,
        "fedex_delivering": 0,
        "fedex_delivered": 1,
        "fedex_packages": 1,
    }
    coordinator._aggregate_package_counts(delivered)
    assert delivered["zpackages_transit"] == 0
    assert delivered["zpackages_delivered"] == 1


@pytest.mark.asyncio
async def test_get_imap_connection_selectfolder_exception(hass):
    """Test _get_imap_connection handles exception from selectfolder."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=mock_account,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            side_effect=Exception("Folder error"),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.logout",
        ) as mock_logout,
        pytest.raises(UpdateFailed, match="Folder selection failed"),
    ):
        await coordinator._get_imap_connection(FAKE_CONFIG_DATA)

    mock_logout.assert_called_once_with(mock_account)


# ---------------------------------------------------------------------------
# Tracking persistence tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_tracking_adds_new_delivering(hass):
    """New delivering tracking numbers are added with today's date."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    today = "2026-04-22"
    coordinator._update_tracking_for_prefix("ups", ["1Z123", "1Z456"], [], today, 14)

    assert coordinator._in_transit_tracking["ups"] == {
        "1Z123": today,
        "1Z456": today,
    }


@pytest.mark.asyncio
async def test_update_tracking_removes_delivered(hass):
    """Delivering tracking numbers that appear in delivered are removed."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["ups"] = {
        "1Z123": "2026-04-20",
        "1Z456": "2026-04-21",
    }
    coordinator._update_tracking_for_prefix("ups", [], ["1Z123"], "2026-04-22", 14)

    assert "1Z123" not in coordinator._in_transit_tracking["ups"]
    assert "1Z456" in coordinator._in_transit_tracking["ups"]


@pytest.mark.asyncio
async def test_update_tracking_expires_old_entries(hass):
    """Tracking numbers older than TTL are expired."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["ups"] = {
        "1ZOLD": "2026-04-01",  # 21 days old — beyond 14-day TTL
        "1ZNEW": "2026-04-20",  # 2 days old — within TTL
    }
    coordinator._update_tracking_for_prefix("ups", [], [], "2026-04-22", 14)

    assert "1ZOLD" not in coordinator._in_transit_tracking["ups"]
    assert "1ZNEW" in coordinator._in_transit_tracking["ups"]


@pytest.mark.asyncio
async def test_update_tracking_updates_seen_date_on_new_match(hass):
    """Delivering matching on a new day updates the last-seen date."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    original_date = "2026-04-20"
    coordinator._in_transit_tracking["ups"] = {"1Z123": original_date}
    coordinator._update_tracking_for_prefix("ups", ["1Z123"], [], "2026-04-22", 14)

    assert coordinator._in_transit_tracking["ups"]["1Z123"] == "2026-04-22"


@pytest.mark.asyncio
async def test_apply_tracking_state_overrides_delivering(hass):
    """_apply_tracking_state sets delivering to today-only count and packages to in-transit total."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Pre-populate two tracking numbers in transit from prior days
    coordinator._in_transit_tracking["ups"] = {
        "1Z111": "2026-04-20",
        "1Z222": "2026-04-21",
    }

    data = {"ups_delivering": 1, "ups_delivered": 0, "ups_packages": 1}
    tracking_details = {
        "ups_delivering": ["1Z333"],  # new one found today
        "ups_delivered": [],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    # Only 1Z333 matched today = 1 delivering
    assert data["ups_delivering"] == 1
    # 1Z111, 1Z222 carried over + 1Z333 newly added = 3 packages in transit
    assert data["ups_packages"] == 3  # 3 in transit + 0 delivered
    assert set(data["ups_tracking"]) == {"1Z111", "1Z222", "1Z333"}


@pytest.mark.asyncio
async def test_apply_tracking_state_midnight_expiration_zeroes_delivering(hass):
    """Delivering resets to 0 at midnight when no delivering email arrives today."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Pre-populate tracking number from yesterday with no delivered email
    coordinator._in_transit_tracking["fedex"] = {
        "9261290": "2026-04-21",
    }

    data = {"fedex_delivering": 0, "fedex_delivered": 0, "fedex_packages": 0}
    tracking_details = {
        "fedex_delivering": [],
        "fedex_delivered": [],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    # Delivering count resets to 0 because 9261290 was not matched today
    assert data["fedex_delivering"] == 0
    # Package is still in transit across midnight
    assert data["fedex_packages"] == 1
    assert data["fedex_tracking"] == ["9261290"]


@pytest.mark.asyncio
async def test_apply_tracking_state_removes_delivered(hass):
    """Packages marked delivered are removed from in-transit tracking."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["fedex"] = {
        "9261290": "2026-04-20",
        "9261999": "2026-04-22",
    }

    data = {"fedex_delivering": 2, "fedex_delivered": 1, "fedex_packages": 3}
    tracking_details = {
        "fedex_delivering": ["9261999"],
        "fedex_delivered": ["9261290"],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert "9261290" not in coordinator._in_transit_tracking["fedex"]
    assert data["fedex_delivering"] == 1
    assert data["fedex_packages"] == 2  # 1 in transit + 1 delivered


@pytest.mark.asyncio
async def test_apply_tracking_state_all_delivered_zeroes_count(hass):
    """Delivering count is zeroed when every in-transit package is delivered.

    Regression test: the override must fire even when the in-transit map
    becomes EMPTY, otherwise the raw IMAP count (which cannot dedup
    prior-day deliveries) leaks through as the sensor value.
    """
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["fedex"] = {
        "9261290": "2026-04-20",
        "9261999": "2026-04-21",
    }

    # Raw IMAP counts still see both delivering emails in the window;
    # delivered notifications exist for BOTH packages (on prior days, so
    # the fedex_delivered today-count is 0).
    data = {"fedex_delivering": 2, "fedex_delivered": 0, "fedex_packages": 2}
    tracking_details = {
        "fedex_delivering": ["9261290", "9261999"],
        "fedex_delivered": ["9261290", "9261999"],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert coordinator._in_transit_tracking["fedex"] == {}
    assert data["fedex_delivering"] == 0
    assert data["fedex_tracking"] == []
    # _packages is NOT recomputed when the map is empty: the batch-level
    # dedup (which subtracts the extended-window delivered set) already
    # made it the shipped-but-not-yet-out count, and len(in_transit) +
    # delivered_today would wrongly zero genuinely shipped packages.
    assert data["fedex_packages"] == 2


@pytest.mark.asyncio
async def test_apply_tracking_state_delivered_only_details_keeps_count(hass):
    """Delivered-only tracking details must NOT zero the delivering count.

    Regression test: a carrier whose delivering emails yield no extractable
    tracking numbers (no delivering entry in tracking_details) still has a
    legitimate email-based count. A delivered notification for an unrelated
    package must not force-override that count to len(in_transit) == 0.
    """
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Two delivering emails matched but tracking extraction found nothing;
    # an unrelated package delivered earlier in the window has a number.
    data = {"fedex_delivering": 2, "fedex_delivered": 0}
    tracking_details = {"fedex_delivered": ["9260000"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert data["fedex_delivering"] == 2
    assert "fedex_tracking" not in data


@pytest.mark.asyncio
async def test_apply_tracking_state_no_details_keeps_email_count(hass):
    """Carriers with no tracking details keep their email-based counts."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # walmart has no tracking-number extraction this scan; its email-based
    # count must not be clobbered by an override to zero.
    data = {"walmart_delivering": 3, "ups_delivering": 1}
    tracking_details = {"ups_delivering": ["1Z111"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert data["walmart_delivering"] == 3
    assert "walmart_tracking" not in data
    assert data["ups_delivering"] == 1


@pytest.mark.asyncio
async def test_apply_tracking_state_exception_does_not_affect_delivering(hass):
    """Exception tracking numbers must not set or override delivering counts."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {
        "ups_delivering": 0,
        "ups_exception": 1,
        "ups_delivered": 0,
        "ups_packages": 0,
    }
    tracking_details = {
        "ups_exception": ["1Z999EXCEPTION"],
        "ups_delivered": [],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    # Delivering sensor and in-transit tracking should remain empty
    assert data["ups_delivering"] == 0
    assert "ups_tracking" not in data
    assert coordinator._in_transit_tracking.get("ups", {}) == {}


@pytest.mark.asyncio
async def test_apply_tracking_state_mixed_delivering_and_exception(hass):
    """Exception tracking numbers are ignored in delivering tracking and count."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {
        "ups_delivering": 1,
        "ups_exception": 1,
        "ups_delivered": 0,
        "ups_packages": 1,
    }
    tracking_details = {
        "ups_delivering": ["1Z111DELIVERING"],
        "ups_exception": ["1Z222EXCEPTION"],
        "ups_delivered": [],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert data["ups_delivering"] == 1
    assert data["ups_tracking"] == ["1Z111DELIVERING"]
    assert coordinator._in_transit_tracking["ups"] == {"1Z111DELIVERING": "2026-04-22"}


@pytest.mark.asyncio
async def test_apply_tracking_state_derives_packages_total(hass):
    """*_packages sensors are derived from in_transit tracking + delivered count."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["dhl"] = {"OFD1": "2026-04-20"}
    data = {
        "dhl_delivering": 1,
        "dhl_delivered": 2,
        "dhl_packages": 0,
    }
    tracking_details = {
        "dhl_delivering": ["OFD1"],
        "dhl_delivered": [],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert data["dhl_delivering"] == 1
    assert data["dhl_packages"] == 3  # 1 in transit + 2 delivered
    assert data["dhl_tracking"] == ["OFD1"]


@pytest.mark.asyncio
async def test_apply_tracking_state_overwrites_empty_config_packages(hass):
    """Empty-config *_packages are still derived from OFD transit + delivered."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["hermes"] = {
        "H1": "2026-04-20",
        "H2": "2026-04-21",
    }
    data = {
        "hermes_delivering": 1,
        "hermes_delivered": 1,
        "hermes_packages": 0,
    }
    tracking_details = {
        "hermes_delivering": ["H3"],
        "hermes_delivered": [],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    # Only H3 is seen today, so hermes_delivering == 1
    assert data["hermes_delivering"] == 1
    assert data["hermes_packages"] == 4  # 3 in transit + 1 delivered
    assert set(data["hermes_tracking"]) == {"H1", "H2", "H3"}


@pytest.mark.asyncio
async def test_apply_tracking_state_exception_refreshes_tracked_package(hass):
    """An exception sighting refreshes an already-tracked package's last-seen date."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["ups"] = {"1Z111": "2026-04-20"}

    data = {"ups_delivering": 0, "ups_exception": 1, "ups_delivered": 0}
    tracking_details = {"ups_exception": ["1Z111"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    # Last-seen refreshed to today, so the package stays in today's
    # delivering view instead of dropping out at midnight.
    assert coordinator._in_transit_tracking["ups"] == {"1Z111": "2026-04-22"}
    assert data["ups_delivering"] == 1
    assert data["ups_tracking"] == ["1Z111"]


@pytest.mark.asyncio
async def test_apply_tracking_state_exception_refresh_saves_from_ttl_expiry(hass):
    """An exception sighting keeps a tracked package alive past the TTL."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Last seen 21 days ago — beyond the 14-day TTL without a refresh.
    coordinator._in_transit_tracking["ups"] = {"1ZOLD": "2026-04-01"}

    data = {"ups_delivering": 0, "ups_exception": 1, "ups_delivered": 0}
    tracking_details = {"ups_exception": ["1ZOLD"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert coordinator._in_transit_tracking["ups"] == {"1ZOLD": "2026-04-22"}


@pytest.mark.asyncio
async def test_apply_tracking_state_exception_untracked_creates_no_entry(hass):
    """An exception sighting for an untracked number creates no in-transit entry."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {"ups_delivering": 0, "ups_exception": 1, "ups_delivered": 0}
    tracking_details = {"ups_exception": ["1Z999"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert coordinator._in_transit_tracking.get("ups", {}) == {}
    assert data["ups_delivering"] == 0
    assert "ups_tracking" not in data
    # The sighting is remembered as an open exception only.
    assert coordinator._open_exception_tracking["ups"] == {"1Z999": "2026-04-22"}
    # An exception alone never marks anything delivered.
    assert coordinator._delivered_tracking.get("ups", {}) == {}
    assert data["ups_delivered"] == 0


@pytest.mark.asyncio
async def test_apply_tracking_state_delivered_closes_open_exception(
    hass,
):
    """Delivering a package closes its open exception so it resets at midnight."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._in_transit_tracking["ups"] = {"1Z111": "2026-04-21"}

    # Day 1: an exception and the delivery land for the same package.
    data = {"ups_delivering": 0, "ups_exception": 1, "ups_delivered": 1}
    tracking_details = {
        "ups_exception": ["1Z111"],
        "ups_delivered": ["1Z111"],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert data["ups_delivered"] == 1
    assert "1Z111" not in coordinator._in_transit_tracking["ups"]
    assert coordinator._delivered_tracking["ups"] == {"1Z111": "2026-04-22"}
    assert coordinator._open_exception_tracking["ups"] == {}

    # Day 2: no new email at all. Because the exception was closed on delivery,
    # the delivered count resets to 0 at midnight.
    data = {"ups_delivering": 0, "ups_exception": 0, "ups_delivered": 0}
    coordinator._apply_tracking_state(data, {}, "2026-04-23")

    assert data["ups_delivered"] == 0
    assert coordinator._delivered_tracking["ups"] == {}
    assert coordinator._open_exception_tracking["ups"] == {}


@pytest.mark.asyncio
async def test_apply_tracking_state_delivered_without_exception_clears_next_day(
    hass,
):
    """A delivered record with no open exception does not survive midnight."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {"ups_delivering": 0, "ups_delivered": 1}
    tracking_details = {"ups_delivered": ["1Z111"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert data["ups_delivered"] == 1
    assert coordinator._delivered_tracking["ups"] == {"1Z111": "2026-04-22"}

    # Next day nothing references the delivery, so the record clears
    # and the sensor falls back to the fresh scan count.
    data = {"ups_delivering": 0, "ups_delivered": 0}
    coordinator._apply_tracking_state(data, {}, "2026-04-23")

    assert data["ups_delivered"] == 0
    assert coordinator._delivered_tracking["ups"] == {}


@pytest.mark.asyncio
async def test_apply_tracking_state_delivered_record_cleared_on_new_cycle(hass):
    """A delivered record clears when the number is seen delivering again."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {"ups_delivering": 0, "ups_exception": 1, "ups_delivered": 1}
    tracking_details = {
        "ups_exception": ["1Z111"],
        "ups_delivered": ["1Z111"],
    }
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")
    assert coordinator._delivered_tracking["ups"] == {"1Z111": "2026-04-22"}

    # Next day the same number is out for delivery again (carrier reuse
    # or a re-shipment): the old confirmation must not stick.
    data = {"ups_delivering": 1, "ups_exception": 0, "ups_delivered": 0}
    tracking_details = {"ups_delivering": ["1Z111"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-23")

    assert coordinator._delivered_tracking["ups"] == {}
    assert data["ups_delivered"] == 0
    assert data["ups_delivering"] == 1
    assert coordinator._in_transit_tracking["ups"] == {"1Z111": "2026-04-23"}


@pytest.mark.asyncio
async def test_apply_tracking_state_amazon_attempted_persists_until_delivered(hass):
    """An Amazon attempted order stays open across midnight until delivered."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    order = "111-2222222-3333333"

    # Day 1: the delivery was attempted.
    data = {
        "amazon_attempted": 1,
        "amazon_attempted_count": 1,
        "amazon_attempted_order": [order],
        "amazon_delivered_order": [],
    }
    coordinator._apply_tracking_state(data, {}, "2026-04-22")

    assert data["amazon_attempted_order"] == [order]
    assert data["amazon_attempted"] == 1

    # Day 2: the attempted search only sees today's emails, so it finds
    # nothing — but the attempt is still open and must persist.
    data = {
        "amazon_attempted": 0,
        "amazon_attempted_count": 0,
        "amazon_attempted_order": [],
        "amazon_delivered_order": [],
    }
    coordinator._apply_tracking_state(data, {}, "2026-04-23")

    assert data["amazon_attempted_order"] == [order]
    assert data["amazon_attempted"] == 1
    assert data["amazon_attempted_count"] == 1

    # Day 3: the order is delivered, which closes the open attempt.
    data = {
        "amazon_attempted": 0,
        "amazon_attempted_count": 0,
        "amazon_attempted_order": [],
        "amazon_delivered_order": [order],
    }
    coordinator._apply_tracking_state(data, {}, "2026-04-24")

    assert data["amazon_attempted_order"] == []
    assert data["amazon_attempted"] == 0
    assert coordinator._amazon_open_attempted == {}


@pytest.mark.asyncio
async def test_apply_tracking_state_amazon_attempted_expires_on_ttl(hass):
    """An open Amazon attempt expires on the tracking TTL if never delivered."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    order = "111-2222222-3333333"
    data = {
        "amazon_attempted": 1,
        "amazon_attempted_count": 1,
        "amazon_attempted_order": [order],
        "amazon_delivered_order": [],
    }
    coordinator._apply_tracking_state(data, {}, "2026-04-22")
    assert coordinator._amazon_open_attempted == {order: "2026-04-22"}

    # 15 days later with no delivery and no new attempt, the open
    # record is older than the 14-day TTL and is dropped.
    data = {
        "amazon_attempted": 0,
        "amazon_attempted_count": 0,
        "amazon_attempted_order": [],
        "amazon_delivered_order": [],
    }
    coordinator._apply_tracking_state(data, {}, "2026-05-07")

    assert data["amazon_attempted_order"] == []
    assert data["amazon_attempted"] == 0
    assert coordinator._amazon_open_attempted == {}


@pytest.mark.asyncio
async def test_apply_tracking_state_amazon_untouched_without_order_keys(hass):
    """Data without Amazon order keys gains no attempted state."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {"ups_delivering": 1}
    tracking_details = {"ups_delivering": ["1Z111"]}
    coordinator._apply_tracking_state(data, tracking_details, "2026-04-22")

    assert "amazon_attempted_order" not in data
    assert coordinator._amazon_open_attempted == {}


async def test_apply_tracking_state_without_persistent_state_args(hass):
    """apply_tracking_state works when the persistent state dicts are omitted."""
    in_transit_tracking: dict[str, dict[str, str]] = {"ups": {"1Z111": "2026-04-20"}}
    data = {"ups_delivering": 0, "ups_exception": 1, "ups_delivered": 0}
    tracking_details = {"ups_exception": ["", "1Z111"]}

    apply_tracking_state(in_transit_tracking, data, tracking_details, "2026-04-22", 14)

    # Blank tracking numbers are skipped; the tracked one is refreshed.
    assert in_transit_tracking["ups"] == {"1Z111": "2026-04-22"}
    assert data["ups_delivering"] == 1


@pytest.mark.asyncio
async def test_sum_transit_counts_prefers_delivering_over_packages(hass):
    """Transit total counts delivering if present, ignoring packages rollup."""
    data = {
        "dhl_delivering": 1,
        "dhl_packages": 2,
        "hermes_delivering": 1,
        "hermes_packages": 9,  # ignored once delivering counted
    }
    assert sum_transit_counts(data) == 2  # dhl 1 + hermes 1


@pytest.mark.asyncio
async def test_sum_transit_counts_ignores_packages_rollup(hass):
    """*_packages rollups never contribute to the in-transit total."""
    data = {
        "hermes_packages": 2,  # rollup of the delivering + delivered below
        "hermes_delivering": 1,
        "hermes_delivered": 1,
        "dhl_delivering": 1,
    }
    assert sum_transit_counts(data) == 2  # hermes 1 + dhl 1


@pytest.mark.asyncio
async def test_sum_transit_counts_distinguishes_dpd_regions(hass):
    """DPD region prefixes contribute independently to the transit total."""
    data = {
        "dpd_delivering": 1,
        "dpd_com_pl_delivering": 2,
        "dpd_nl_delivering": 3,
        "dpd_uk_delivering": 4,
    }

    assert sum_transit_counts(data) == 10


@pytest.mark.asyncio
async def test_apply_tracking_state_no_tracking_details(hass):
    """With empty tracking_details, data is unchanged."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {"ups_delivering": 2, "ups_delivered": 1}
    coordinator._apply_tracking_state(data, {}, "2026-04-22")

    assert data["ups_delivering"] == 2
    assert data["ups_delivered"] == 1


@pytest.mark.asyncio
async def test_process_emails_passes_since_date(hass):
    """process_emails passes since_date to shippers based on CONF_CUSTOM_DAYS."""
    config = {**FAKE_CONFIG_DATA, "custom_days": 3}
    coordinator = MailDataUpdateCoordinator(hass, config)

    mock_shipper = AsyncMock()
    mock_shipper.name = "test_shipper"
    mock_shipper.process_batch.return_value = {}

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
        patch("custom_components.mail_and_packages.coordinator.dt") as mock_dt,
    ):
        fixed_now = dt.datetime(2026, 4, 22, 12, 0, 0)
        mock_dt.datetime.now.return_value = fixed_now
        mock_dt.timedelta = dt.timedelta
        mock_dt.date = dt.date
        mock_dt.UTC = dt.UTC
        await coordinator.process_emails(hass, config)

    call_kwargs = mock_shipper.process_batch.call_args
    since_date_passed = call_kwargs.kwargs.get("since_date")
    assert since_date_passed == "19-Apr-2026"


@pytest.mark.asyncio
async def test_process_emails_strips_tracking_details_from_output(hass):
    """_tracking_details key is consumed and not exposed in coordinator data."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    mock_shipper = AsyncMock()
    mock_shipper.name = "test_shipper"
    mock_shipper.process_batch.return_value = {
        "ups_delivering": 1,
        "_tracking_details": {"ups_delivering": ["1Z999"]},
    }

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        data = await coordinator.process_emails(hass, FAKE_CONFIG_DATA)

    assert "_tracking_details" not in data


@pytest.mark.asyncio
async def test_get_imap_connection_folders_normalization(hass):
    """Test folder configuration normalization in _get_imap_connection."""
    # Case 1: folders is None / not present
    config_none = {**FAKE_CONFIG_DATA}
    config_none.pop(CONF_FOLDER, None)

    coordinator = MailDataUpdateCoordinator(hass, config_none)
    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=mock_account,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
    ):
        await coordinator._get_imap_connection(config_none)
        assert mock_account._folders == ["INBOX"]

    # Case 2: folders is a list/tuple/set of strings
    config_list = {**FAKE_CONFIG_DATA, CONF_FOLDER: ["Junk", "INBOX"]}
    coordinator = MailDataUpdateCoordinator(hass, config_list)
    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=mock_account,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
    ):
        await coordinator._get_imap_connection(config_list)
        assert mock_account._folders == ["Junk", "INBOX"]

    # Case 3: folders is a list of invalid types which filters to empty
    config_empty = {**FAKE_CONFIG_DATA, CONF_FOLDER: [123]}
    coordinator = MailDataUpdateCoordinator(hass, config_empty)
    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=mock_account,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
    ):
        await coordinator._get_imap_connection(config_empty)
        assert mock_account._folders == ["INBOX"]

    # Case 4: folders is an invalid type (e.g. integer)
    config_invalid = {**FAKE_CONFIG_DATA, CONF_FOLDER: 123}
    coordinator = MailDataUpdateCoordinator(hass, config_invalid)
    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=mock_account,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
    ):
        await coordinator._get_imap_connection(config_invalid)
        assert mock_account._folders == ["INBOX"]


@pytest.mark.asyncio
async def test_coordinator_post_de_binary_sensor_update(hass):
    """Test coordinator _binary_sensor_update correctly sets none_image for post_de."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Populate data with post_de_image attribute
    coordinator._data = {
        "post_de_image": "post_de_deliveries.gif",
    }

    # Mock the calls inside _binary_sensor_update
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.default_image_path",
            return_value="/fake_tmp",
        ),
        patch("anyio.Path.exists", return_value=True),
        patch.object(
            coordinator,
            "_get_file_hash_if_changed",
            side_effect=["hash1", "hash1"],
        ),
    ):
        await coordinator._binary_sensor_update()

    assert coordinator._data["post_de_update"] is False


@pytest.mark.asyncio
async def test_apply_tracking_state_persists_across_empty_runs(hass):
    """Verify that tracking numbers persist in data even when tracking_details is empty."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Pre-populate tracking numbers in transit
    coordinator._in_transit_tracking["ups"] = {
        "1Z111": "2026-04-22",
        "1Z222": "2026-04-22",
    }

    data = {}
    coordinator._apply_tracking_state(data, {}, "2026-04-22")

    assert data["ups_delivering"] == 2
    assert set(data["ups_tracking"]) == {"1Z111", "1Z222"}


@pytest.mark.asyncio
async def test_process_emails_merges_tracking_details_from_multiple_shippers(hass):
    """Test process_emails merges _tracking_details from multiple shippers instead of overwriting."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    mock_shipper1 = AsyncMock()
    mock_shipper1.name = "fedex"
    mock_shipper1.process_batch.return_value = {
        "_tracking_details": {"fedex_delivering": ["FEDEX123"]},
        "fedex_delivering": 1,
    }

    mock_shipper2 = AsyncMock()
    mock_shipper2.name = "ups"
    mock_shipper2.process_batch.return_value = {
        "_tracking_details": {"ups_delivering": ["UPS123"]},
        "ups_delivering": 1,
    }

    def side_effect(hass, config, sensor):
        if "fedex" in sensor:
            return mock_shipper1
        if "ups" in sensor:
            return mock_shipper2
        return None

    config = {
        **FAKE_CONFIG_DATA,
        "resources": ["fedex_delivering", "ups_delivering"],
    }

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            side_effect=side_effect,
        ),
    ):
        data = await coordinator.process_emails(hass, config)

    assert data["fedex_delivering"] == 1
    assert data["ups_delivering"] == 1
    assert set(data["fedex_tracking"]) == {"FEDEX123"}
    assert set(data["ups_tracking"]) == {"UPS123"}


@pytest.mark.asyncio
async def test_process_emails_delivered_tracking(hass):
    """Test process_emails populates and isolates delivered tracking from in-transit."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Mock a shipper that returns both delivering and delivered details
    mock_shipper = AsyncMock()
    mock_shipper.name = "ups"
    mock_shipper.process_batch.return_value = {
        "_tracking_details": {
            "ups_delivering": ["UPS_IN_TRANSIT"],
            "ups_delivered": ["UPS_DELIVERED_TODAY", "UPS_DELIVERED_OLD"],
        },
        "ups_delivering": 1,
        "ups_delivered": 1,
        "ups_delivered_tracking": ["UPS_DELIVERED_TODAY"],
        "ups_delivering_tracking": ["UPS_IN_TRANSIT"],
    }

    config = {
        **FAKE_CONFIG_DATA,
        "resources": ["ups_delivering", "ups_delivered"],
    }

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        data = await coordinator.process_emails(hass, config)

    # In-transit tracking should exclude the delivered ones
    assert set(data["ups_tracking"]) == {"UPS_IN_TRANSIT"}
    # Delivered tracking should show today's delivered packages
    assert set(data["ups_delivered_tracking"]) == {"UPS_DELIVERED_TODAY"}


@pytest.mark.asyncio
async def test_process_emails_delivered_tracking_reversed_order(hass):
    """Test process_emails isolates delivered tracking even with reversed insertion order."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Mock a shipper that returns delivered details before delivering details in the dict
    mock_shipper = AsyncMock()
    mock_shipper.name = "ups"
    mock_shipper.process_batch.return_value = {
        "_tracking_details": {
            "ups_delivered": ["UPS_DELIVERED_TODAY", "UPS_DELIVERED_OLD"],
            "ups_delivering": ["UPS_IN_TRANSIT"],
        },
        "ups_delivering": 1,
        "ups_delivered": 1,
        "ups_delivered_tracking": ["UPS_DELIVERED_TODAY"],
        "ups_delivering_tracking": ["UPS_IN_TRANSIT"],
    }

    config = {
        **FAKE_CONFIG_DATA,
        "resources": ["ups_delivering", "ups_delivered"],
    }

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=mock_shipper,
        ),
    ):
        data = await coordinator.process_emails(hass, config)

    # In-transit tracking should still correctly exclude the delivered ones
    assert set(data["ups_tracking"]) == {"UPS_IN_TRANSIT"}
    assert set(data["ups_delivered_tracking"]) == {"UPS_DELIVERED_TODAY"}


@pytest.mark.asyncio
async def test_coordinator_get_file_hash_if_changed(hass):
    """Test _get_file_hash_if_changed caching and error paths."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    with (
        patch("os.path.getmtime", return_value=12345),
        patch(
            "custom_components.mail_and_packages.coordinator.hash_file",
            return_value="hash_abc",
        ),
    ):
        hash1 = await coordinator._get_file_hash_if_changed("test_file.gif")
        assert hash1 == "hash_abc"

        # Repeated call returns cached hash directly without re-hashing
        hash2 = await coordinator._get_file_hash_if_changed("test_file.gif")
        assert hash2 == "hash_abc"

    # OSError returns None
    with patch("os.path.getmtime", side_effect=OSError("File missing")):
        assert (await coordinator._get_file_hash_if_changed("missing.gif")) is None


@pytest.mark.asyncio
async def test_coordinator_oauth_token_refresh(hass):
    """Test _async_update_data OAuth2 token refresh success and failure paths."""
    config = {**FAKE_CONFIG_DATA, "auth_type": "oauth2_google"}
    entry = MockConfigEntry(domain="mail_and_packages", data=config)
    entry.add_to_hass(hass)

    coordinator = MailDataUpdateCoordinator(hass, config)
    coordinator.config_entry = entry

    mock_session = AsyncMock()
    mock_session.token = {"access_token": "refreshed_oauth_token"}

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.OAuth2Session",
            return_value=mock_session,
        ),
        patch.object(
            coordinator, "process_emails", AsyncMock(return_value={"test": 1})
        ),
        patch.object(coordinator, "_binary_sensor_update", AsyncMock()),
    ):
        res = await coordinator._async_update_data()
        assert res == {"test": 1}

    # Error during OAuth refresh raises UpdateFailed when no cached _data exists
    coordinator._data = {}
    mock_session_fail = AsyncMock()
    mock_session_fail.async_ensure_token_valid.side_effect = Exception(
        "OAuth refresh error"
    )

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.OAuth2Session",
            return_value=mock_session_fail,
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


def _oauth_error(status: int) -> ClientResponseError:
    """Build a token endpoint error response."""
    return ClientResponseError(
        request_info=AsyncMock(),
        history=(),
        status=status,
        message="invalid_grant",
    )


@pytest.mark.asyncio
async def test_coordinator_oauth_token_revoked_triggers_reauth(hass, caplog):
    """A rejected refresh token must raise ConfigEntryAuthFailed, not UpdateFailed.

    Google answers a revoked or expired refresh token with 400 invalid_grant.
    Retrying can never recover from that, so the integration has to ask the user
    to re-consent instead of logging the same failure forever.
    """
    config = {**FAKE_CONFIG_DATA, "auth_type": "oauth2_google"}
    entry = MockConfigEntry(domain="mail_and_packages", data=config)
    entry.add_to_hass(hass)

    coordinator = MailDataUpdateCoordinator(hass, config)
    coordinator.config_entry = entry

    mock_session = AsyncMock()
    mock_session.async_ensure_token_valid.side_effect = _oauth_error(
        HTTPStatus.BAD_REQUEST
    )

    # Cached data must not mask the auth failure.
    coordinator._data = {"cached": True}

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.OAuth2Session",
            return_value=mock_session,
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()

    # The underlying reason must be visible without enabling debug logging.
    assert "invalid_grant" in caplog.text
    assert "Reauthentication is required" in caplog.text


@pytest.mark.asyncio
async def test_coordinator_oauth_token_server_error_is_retryable(hass):
    """A 5xx from the token endpoint is transient and must stay UpdateFailed."""
    config = {**FAKE_CONFIG_DATA, "auth_type": "oauth2_google"}
    entry = MockConfigEntry(domain="mail_and_packages", data=config)
    entry.add_to_hass(hass)

    coordinator = MailDataUpdateCoordinator(hass, config)
    coordinator.config_entry = entry

    mock_session = AsyncMock()
    mock_session.async_ensure_token_valid.side_effect = _oauth_error(
        HTTPStatus.INTERNAL_SERVER_ERROR
    )

    coordinator._data = {}

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.OAuth2Session",
            return_value=mock_session,
        ),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_process_emails_copy_external_images_error(hass, caplog):
    """Test process_emails handles copy_images OSError/ValueError gracefully."""
    config = {**FAKE_CONFIG_DATA, "allow_external": True}
    coordinator = MailDataUpdateCoordinator(hass, config)

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.copy_images",
            side_effect=OSError("Copy error"),
        ),
    ):
        await coordinator.process_emails(hass, config)

    assert "Problem creating: Copy error" in caplog.text


@pytest.mark.asyncio
async def test_coordinator_get_imap_connection_folder_failures(hass):
    """Test _get_imap_connection folder selection exception and invalid folder return."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # 1. Folder selection exception
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            side_effect=Exception("IMAP select error"),
        ),
        pytest.raises(UpdateFailed, match="Folder selection failed: IMAP select error"),
    ):
        await coordinator._get_imap_connection(
            {**FAKE_CONFIG_DATA, CONF_FOLDER: "INBOX"}
        )

    # 2. Folder selection returns False
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=False,
        ),
        pytest.raises(UpdateFailed, match="Folder selection failed: INBOX"),
    ):
        await coordinator._get_imap_connection(
            {**FAKE_CONFIG_DATA, CONF_FOLDER: "INBOX"}
        )


@pytest.mark.asyncio
async def test_coordinator_get_imap_connection_deletes_auth_failed_issue(hass):
    """Test _get_imap_connection deletes auth_failed issue if present."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # Pre-register issue in registry
    issue_registry = ir.async_get(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        "auth_failed",
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="auth_failed",
    )
    assert (DOMAIN, "auth_failed") in issue_registry.issues

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
    ):
        await coordinator._get_imap_connection(
            {**FAKE_CONFIG_DATA, CONF_FOLDER: "INBOX"}
        )

    assert (DOMAIN, "auth_failed") not in issue_registry.issues


@pytest.mark.asyncio
async def test_coordinator_async_update_data_error_with_cached_data_and_auth_failed(
    hass,
):
    """Test _async_update_data re-raises ConfigEntryAuthFailed and returns cached data on generic error."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    # 1. ConfigEntryAuthFailed is re-raised
    with (
        patch.object(
            coordinator,
            "process_emails",
            AsyncMock(side_effect=ConfigEntryAuthFailed("Auth failed")),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await coordinator._async_update_data()

    # 2. Generic Exception with pre-existing cached _data returns cached _data
    coordinator._data = {"cached": "value"}
    with patch.object(
        coordinator,
        "process_emails",
        AsyncMock(side_effect=Exception("Generic update error")),
    ):
        res = await coordinator._async_update_data()
        assert res == {"cached": "value"}


@pytest.mark.asyncio
async def test_coordinator_binary_sensor_update_different_hash_and_post_de(hass):
    """Test _binary_sensor_update when image hash differs from none hash for USPS and post_de."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._data = {
        "usps_image": "mail_123.jpg",
        "post_de_image": "post_de_123.jpg",
    }

    # Mock image exists check and hash_file
    with (
        patch("anyio.Path.exists", return_value=True),
        patch(
            "custom_components.mail_and_packages.coordinator.hash_file",
            side_effect=["hash_a", "hash_b", "hash_c", "hash_d"],
        ),
    ):
        await coordinator._binary_sensor_update()

    assert coordinator._data.get("usps_update") is True
    assert coordinator._data.get("post_de_update") is True


@pytest.mark.asyncio
async def test_coordinator_binary_sensor_update_same_hash_and_custom_img(hass):
    """Test _binary_sensor_update false branches for image hashes equal and custom image settings."""
    config = {
        **FAKE_CONFIG_DATA,
        "amazon_custom_img": True,
        "amazon_custom_img_file": "custom_amazon.jpg",
    }
    coordinator = MailDataUpdateCoordinator(hass, config)

    coordinator._data = {
        "usps_image": "mail_123.jpg",
        "amazon_image": "amazon_123.jpg",
    }

    with (
        patch("anyio.Path.exists", return_value=True),
        patch.object(
            coordinator,
            "_get_file_hash_if_changed",
            AsyncMock(return_value="same_hash"),
        ),
    ):
        await coordinator._binary_sensor_update()

    assert coordinator._data.get("usps_update") is False
    assert coordinator._data.get("amazon_update") is False


@pytest.mark.asyncio
async def test_coordinator_oauth_token_refresh_client_response_error_non_400_401(
    hass,
):
    """Test client response error with non-400/401 status raises UpdateFailed (line 155)."""
    config = {**FAKE_CONFIG_DATA, "auth_type": "oauth2_google"}
    entry = MockConfigEntry(domain="mail_and_packages", data=config)
    entry.add_to_hass(hass)

    coordinator = MailDataUpdateCoordinator(hass, config)
    coordinator.config_entry = entry

    mock_session = AsyncMock()
    mock_session.async_ensure_token_valid.side_effect = _oauth_error(
        HTTPStatus.BAD_GATEWAY
    )

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.config_entry_oauth2_flow.OAuth2Session",
            return_value=mock_session,
        ),
        pytest.raises(UpdateFailed, match="OAuth token refresh failed"),
    ):
        await coordinator._async_oauth_access_token("oauth2_google")


@pytest.mark.asyncio
async def test_coordinator_binary_sensor_update_missing_image_attr_and_default_none_image(
    hass,
):
    """Test _binary_sensor_update when image attribute isn't in const (line 668) and standard default none image (line 704)."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._data = {
        "ups_image": "ups_123.jpg",
    }

    with (
        patch(
            "custom_components.mail_and_packages.const.CAMERA_DATA",
            {"fake_camera": {}, "ups_camera": {}},
        ),
        patch("anyio.Path.exists", return_value=True),
        patch.object(
            coordinator,
            "_get_file_hash_if_changed",
            AsyncMock(side_effect=["hash_ups", "hash_none"]),
        ),
    ):
        await coordinator._binary_sensor_update()

    assert coordinator._data.get("ups_update") is True


@pytest.mark.asyncio
async def test_coordinator_async_binary_sensor_update_with_data(hass):
    """Test async_binary_sensor_update and async_check_camera_update with explicit data parameter."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {
        "usps_image": "mail_123.jpg",
        "ups_image": "ups_123.jpg",
    }

    with (
        patch("anyio.Path.exists", return_value=True),
        patch.object(
            coordinator,
            "async_get_file_hash_if_changed",
            AsyncMock(side_effect=["hash_img", "hash_none", "hash_img", "hash_none"]),
        ),
    ):
        await coordinator.async_binary_sensor_update(data)

    assert data.get("usps_update") is True
    assert data.get("ups_update") is True


@pytest.mark.asyncio
async def test_coordinator_check_camera_update_fallback_data_none(hass):
    """Test _check_camera_update and check_camera_update fallback when data is None."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    coordinator._data = {
        "ups_image": "ups_123.jpg",
    }

    with (
        patch("anyio.Path.exists", return_value=True),
        patch.object(
            coordinator,
            "async_get_file_hash_if_changed",
            AsyncMock(side_effect=["hash_img", "hash_none"]),
        ),
    ):
        await coordinator._check_camera_update("ups")

    assert coordinator._data.get("ups_update") is True


def test_dedupe_marketplace_duplicates_etsy():
    """Marketplace packages already counted by a carrier shipper are dropped (Etsy)."""
    data = {
        "etsy_delivering": 2,
        "etsy_delivered": 0,
        "etsy_packages": 2,
        "capost_delivering": 1,
        "etsy_carrier_tracking": {
            "3869977574": "1234567890123456",
            "4106538106": "9999999999999999",
        },
    }
    tracking_details = {
        "etsy_delivering": ["3869977574", "4106538106"],
        "capost_delivering": ["1234567890123456"],
    }

    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    # 3869977574's carrier number is counted by Canada Post -> dropped
    assert data["etsy_delivering"] == 1
    assert tracking_details["etsy_delivering"] == ["4106538106"]
    # computed etsy_packages follows
    assert data["etsy_packages"] == 1
    # carrier side untouched; mapping consumed
    assert data["capost_delivering"] == 1
    assert "etsy_carrier_tracking" not in data


def test_dedupe_marketplace_duplicates_shopify():
    """Marketplace packages already counted by a carrier shipper are dropped (Shopify)."""
    data = {
        "shopify_delivering": 2,
        "shopify_delivered": 0,
        "shopify_carrier_tracking": {
            "MC1605": "9443743716845537",
            "PP3024": "YT2434221266046281",
        },
    }
    tracking_details = {
        "shopify_delivering": ["MC1605", "PP3024"],
        "capost_delivering": ["9443743716845537"],
    }

    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    # MC1605's carrier number is counted by Canada Post -> dropped
    assert data["shopify_delivering"] == 1
    assert tracking_details["shopify_delivering"] == ["PP3024"]
    # carrier side untouched; mapping consumed
    assert tracking_details["capost_delivering"] == ["9443743716845537"]
    assert "shopify_carrier_tracking" not in data


def test_dedupe_marketplace_no_carriers_is_noop():
    """Without carrier-side tracking the marketplace counts are untouched."""
    data = {
        "etsy_delivering": 1,
        "etsy_carrier_tracking": {"3869977574": "1234567890123456"},
    }
    tracking_details = {"etsy_delivering": ["3869977574"]}

    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    assert data["etsy_delivering"] == 1
    assert tracking_details["etsy_delivering"] == ["3869977574"]
    assert "etsy_carrier_tracking" not in data


def test_dedupe_marketplace_empty_marketplace_carrier_tracking():
    """Empty MARKETPLACE_CARRIER_TRACKING returns early with no changes."""
    data = {"etsy_delivering": 1, "etsy_carrier_tracking": {"123": "456"}}
    tracking_details = {"etsy_delivering": ["123"]}

    with patch(
        "custom_components.mail_and_packages.coordinator.const.MARKETPLACE_CARRIER_TRACKING",
        {},
    ):
        MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    assert data["etsy_delivering"] == 1
    assert data["etsy_carrier_tracking"] == {"123": "456"}


def test_remove_marketplace_package_wrapper():
    """Test MailDataUpdateCoordinator._remove_marketplace_package wrapper."""
    data = {"etsy_delivering": 2}
    tracking_details = {"etsy_delivering": ["123", "456"]}
    MailDataUpdateCoordinator._remove_marketplace_package(
        data, tracking_details, "etsy", "123", "999"
    )
    assert data["etsy_delivering"] == 1
    assert tracking_details["etsy_delivering"] == ["456"]


@pytest.mark.asyncio
async def test_sum_delivered_and_delivering_counts_helpers(hass):
    """Test sum_delivered_counts and sum_delivering_counts helper functions."""
    data = {
        "ups_delivered": 2,
        "fedex_delivered": 3,
        "ups_delivering": 1,
        "fedex_delivering": 4,
    }
    assert sum_delivered_counts(data) == 5
    assert sum_delivering_counts(data) == 5


@pytest.mark.asyncio
async def test_coordinator_usps_no_mail_binary_sensor_update(hass):
    """Test that when USPS finds no mail, usps_image matches placeholder and usps_update is False."""
    coordinator = MailDataUpdateCoordinator(hass, FAKE_CONFIG_DATA)

    data = {
        "usps_mail": 0,
        "usps_image": "usps_deliveries.gif",
        "image_path": "custom_components/mail_and_packages/images/",
    }

    with (
        patch("anyio.Path.exists", return_value=True),
        patch.object(
            coordinator,
            "_get_file_hash_if_changed",
            AsyncMock(return_value="placeholder_hash"),
        ),
    ):
        await coordinator.async_binary_sensor_update(data)

    assert data.get("usps_update") is False


@pytest.mark.asyncio
async def test_coordinator_deprecated_allow_external_issue(hass):
    """Test that coordinator creates a repairs issue when allow_external is enabled and deletes it when disabled."""
    issue_registry = ir.async_get(hass)

    config_with_external = {**FAKE_CONFIG_DATA, "allow_external": True}
    coordinator = MailDataUpdateCoordinator(hass, config_with_external)

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=AsyncMock(),
        ),
        patch("custom_components.mail_and_packages.coordinator.copy_images"),
    ):
        await coordinator.process_emails(hass, config_with_external)

    assert (DOMAIN, "deprecated_allow_external") in issue_registry.issues
    issue = issue_registry.async_get_issue(DOMAIN, "deprecated_allow_external")
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is True

    # Now run coordinator with allow_external disabled
    config_without_external = {**FAKE_CONFIG_DATA, "allow_external": False}
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=AsyncMock(),
        ),
    ):
        await coordinator.process_emails(hass, config_without_external)

    assert (DOMAIN, "deprecated_allow_external") not in issue_registry.issues


@pytest.mark.asyncio
async def test_deprecated_storage_repair_issue(hass):
    """Test deprecated_storage repair issue creation and clearing."""
    issue_registry = ir.async_get(hass)

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={**FAKE_CONFIG_DATA, "storage": "/custom/path"},
        entry_id="test_deprecated_storage_entry",
    )
    config_entry.add_to_hass(hass)

    coordinator = MailDataUpdateCoordinator(hass, dict(config_entry.data), config_entry)

    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=AsyncMock(),
        ),
        patch("custom_components.mail_and_packages.coordinator.copy_images"),
    ):
        await coordinator.process_emails(hass, dict(config_entry.data))

    assert (DOMAIN, "deprecated_storage") in issue_registry.issues
    issue = issue_registry.async_get_issue(DOMAIN, "deprecated_storage")
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is True
    assert coordinator._warned_deprecated_storage is True

    # Second run with storage should not re-warn
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=AsyncMock(),
        ),
        patch("custom_components.mail_and_packages.coordinator.copy_images"),
    ):
        await coordinator.process_emails(hass, dict(config_entry.data))
    assert (DOMAIN, "deprecated_storage") in issue_registry.issues

    # Now update config_entry data without storage configured
    clean_data = {k: v for k, v in config_entry.data.items() if k != "storage"}
    hass.config_entries.async_update_entry(config_entry, data=clean_data)
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login",
            return_value=AsyncMock(),
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.coordinator.get_shipper_for_sensor",
            return_value=AsyncMock(),
        ),
    ):
        await coordinator.process_emails(hass, clean_data)

    assert (DOMAIN, "deprecated_storage") not in issue_registry.issues


@pytest.mark.asyncio
async def test_coordinator_sync_cache_uidvalidity():
    """Test MailDataUpdateCoordinator._sync_cache_uidvalidity synchronizes folder UIDVALIDITY."""
    mock_account = AsyncMock()
    mock_account._folder_uidvalidity = {"INBOX": "12345", "Spam": "67890"}

    mock_cache = AsyncMock()
    await MailDataUpdateCoordinator._sync_cache_uidvalidity(mock_account, mock_cache)

    assert mock_cache.async_check_uidvalidity.call_count == 2
    mock_cache.async_check_uidvalidity.assert_any_call("INBOX", "12345")
    mock_cache.async_check_uidvalidity.assert_any_call("Spam", "67890")

    # When account has no valid dict for _folder_uidvalidity
    mock_account_no_dict = AsyncMock()
    mock_account_no_dict._folder_uidvalidity = None
    mock_cache.reset_mock()
    await MailDataUpdateCoordinator._sync_cache_uidvalidity(
        mock_account_no_dict, mock_cache
    )
    mock_cache.async_check_uidvalidity.assert_not_called()


def test_coordinator_email_cache_store_key_scoped_to_entry(hass):
    """Test MailDataUpdateCoordinator scopes EmailCache store_key to config_entry.entry_id."""
    entry_a = MockConfigEntry(
        domain=DOMAIN,
        data=dict(FAKE_CONFIG_DATA),
        entry_id="mailbox_entry_a",
    )
    entry_b = MockConfigEntry(
        domain=DOMAIN,
        data=dict(FAKE_CONFIG_DATA),
        entry_id="mailbox_entry_b",
    )

    coord_a = MailDataUpdateCoordinator(hass, dict(FAKE_CONFIG_DATA), entry_a)
    coord_b = MailDataUpdateCoordinator(hass, dict(FAKE_CONFIG_DATA), entry_b)
    coord_from_config = MailDataUpdateCoordinator(
        hass, {**FAKE_CONFIG_DATA, "entry_id": "from_config_id"}
    )
    coord_unscoped = MailDataUpdateCoordinator(hass, dict(FAKE_CONFIG_DATA))

    assert (
        coord_a.email_cache._store.key
        == "mail_and_packages.email_cache.mailbox_entry_a"
    )
    assert (
        coord_b.email_cache._store.key
        == "mail_and_packages.email_cache.mailbox_entry_b"
    )
    assert (
        coord_from_config.email_cache._store.key
        == "mail_and_packages.email_cache.from_config_id"
    )
    assert coord_unscoped.email_cache._store.key == "mail_and_packages.email_cache"


DHL_ECOMMERCE_NUMBER_31 = "420" + "2" * 28
DHL_ECOMMERCE_NUMBER_29 = "420" + "1" * 26


def test_attribute_dhl_marketplace_delivering():
    """A marketplace delivering package with a DHL eCommerce number moves to DHL."""
    data = {
        "ebay_delivering": 1,
        "ebay_packages": 1,
        "dhl_delivering": 0,
        "dhl_delivered": 0,
        "dhl_packages": 0,
        "ebay_carrier_tracking": {DHL_ECOMMERCE_NUMBER_31: DHL_ECOMMERCE_NUMBER_31},
    }
    tracking_details = {
        "ebay_delivering": [DHL_ECOMMERCE_NUMBER_31],
        "dhl_delivering": [],
        "dhl_delivered": [],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["ebay_delivering"] == 0
    assert data["ebay_packages"] == 0
    assert data["dhl_delivering"] == 1
    assert data["dhl_packages"] == 1
    assert tracking_details["dhl_delivering"] == [DHL_ECOMMERCE_NUMBER_31]


def test_attribute_dhl_marketplace_delivered():
    """A marketplace delivered package with a DHL eCommerce number moves to DHL."""
    data = {
        "shopify_delivered": 1,
        "shopify_packages": 1,
        "dhl_delivered": 0,
        "dhl_packages": 0,
        "shopify_carrier_tracking": {"12345": DHL_ECOMMERCE_NUMBER_29},
    }
    tracking_details = {"shopify_delivered": ["12345"]}

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["shopify_delivered"] == 0
    assert data["shopify_packages"] == 0
    assert data["dhl_delivered"] == 1
    assert data["dhl_packages"] == 1
    assert tracking_details["dhl_delivered"] == [DHL_ECOMMERCE_NUMBER_29]


def test_attribute_dhl_marketplace_carrier_record_wins():
    """When a carrier already holds the number, attribution leaves it alone."""
    data = {
        "ebay_delivering": 1,
        "ebay_packages": 1,
        "dhl_delivering": 1,
        "dhl_packages": 1,
        "ebay_carrier_tracking": {DHL_ECOMMERCE_NUMBER_31: DHL_ECOMMERCE_NUMBER_31},
    }
    tracking_details = {
        "ebay_delivering": [DHL_ECOMMERCE_NUMBER_31],
        "dhl_delivering": [DHL_ECOMMERCE_NUMBER_31],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["ebay_delivering"] == 1
    assert data["dhl_delivering"] == 1
    assert data["dhl_packages"] == 1
    assert tracking_details["dhl_delivering"] == [DHL_ECOMMERCE_NUMBER_31]


def test_attribute_then_dedupe_carrier_wins():
    """Pipeline order: attribution defers to the carrier record, dedup drops the copy."""
    data = {
        "ebay_delivering": 1,
        "ebay_packages": 1,
        "dhl_delivering": 1,
        "dhl_packages": 1,
        "ebay_carrier_tracking": {DHL_ECOMMERCE_NUMBER_31: DHL_ECOMMERCE_NUMBER_31},
    }
    tracking_details = {
        "ebay_delivering": [DHL_ECOMMERCE_NUMBER_31],
        "dhl_delivering": [DHL_ECOMMERCE_NUMBER_31],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )
    assert data["ebay_delivering"] == 1

    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)
    assert data["ebay_delivering"] == 0
    assert data["dhl_delivering"] == 1
    assert data["dhl_packages"] == 1
    assert tracking_details["dhl_delivering"] == [DHL_ECOMMERCE_NUMBER_31]


def test_attribute_dhl_marketplace_longer_token_does_not_attribute():
    """A 420 number embedded in a longer digit string must not attribute."""
    longer = DHL_ECOMMERCE_NUMBER_31 + "7"
    data = {
        "ebay_delivering": 1,
        "ebay_carrier_tracking": {"ITEM1": longer},
    }
    tracking_details = {"ebay_delivering": ["ITEM1"], "dhl_delivering": []}

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["ebay_delivering"] == 1
    assert tracking_details["dhl_delivering"] == []


def test_attribute_dhl_marketplace_other_carrier_does_not_attribute():
    """A non-DHL carrier number stays with the marketplace."""
    data = {
        "temu_delivering": 1,
        "temu_carrier_tracking": {"GFUS000000000001": "GFUS000000000001"},
    }
    tracking_details = {
        "temu_delivering": ["GFUS000000000001"],
        "dhl_delivering": [],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["temu_delivering"] == 1
    assert tracking_details["dhl_delivering"] == []


def test_attribute_dhl_marketplace_no_mapping_is_noop():
    """Without usable carrier mappings nothing moves."""
    data = {
        "ebay_delivering": 1,
        "shopify_delivered": 1,
        "shopify_carrier_tracking": ["not-a-dict"],
        "temu_delivering": 1,
        "temu_carrier_tracking": {"ITEM2": 12345},
    }
    tracking_details = {
        "ebay_delivering": ["ITEM1"],
        "shopify_delivered": ["12345"],
        "temu_delivering": ["ITEM2"],
        "dhl_delivering": [],
        "dhl_delivered": [],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["ebay_delivering"] == 1
    assert data["shopify_delivered"] == 1
    assert data["temu_delivering"] == 1
    assert tracking_details["dhl_delivering"] == []
    assert tracking_details["dhl_delivered"] == []


def test_attribute_dhl_marketplace_unlisted_state_does_not_move():
    """A mapped number whose package is not in the state lists does not move."""
    data = {
        "shopify_delivered": 1,
        "shopify_packages": 1,
        "dhl_delivered": 0,
        "dhl_packages": 0,
        "shopify_carrier_tracking": {"12345": DHL_ECOMMERCE_NUMBER_29},
    }
    tracking_details = {"shopify_delivered": [], "dhl_delivered": []}

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["shopify_delivered"] == 1
    assert data["shopify_packages"] == 1
    assert data["dhl_delivered"] == 0
    assert data["dhl_packages"] == 0
    assert tracking_details["dhl_delivered"] == []


def test_attribute_dhl_marketplace_without_count_keys():
    """Attribution still records DHL tracking when count keys are absent."""
    data = {
        "dhl_delivering": 0,
        "ebay_carrier_tracking": {DHL_ECOMMERCE_NUMBER_31: DHL_ECOMMERCE_NUMBER_31},
    }
    tracking_details = {"ebay_delivering": [DHL_ECOMMERCE_NUMBER_31]}

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    assert data["dhl_delivering"] == 1
    assert "ebay_delivering" not in data
    assert "ebay_packages" not in data
    assert "dhl_packages" not in data
    assert tracking_details["dhl_delivering"] == [DHL_ECOMMERCE_NUMBER_31]


def test_attribute_dhl_marketplace_totals_stay_consistent():
    """Moved packages keep the per-prefix totals aggregation consumes."""
    data = {
        "ebay_delivering": 1,
        "ebay_packages": 1,
        "shopify_delivered": 1,
        "shopify_packages": 1,
        "dhl_delivering": 0,
        "dhl_delivered": 0,
        "dhl_packages": 0,
        "ebay_carrier_tracking": {DHL_ECOMMERCE_NUMBER_31: DHL_ECOMMERCE_NUMBER_31},
        "shopify_carrier_tracking": {"12345": DHL_ECOMMERCE_NUMBER_29},
    }
    tracking_details = {
        "ebay_delivering": [DHL_ECOMMERCE_NUMBER_31],
        "shopify_delivered": ["12345"],
        "dhl_delivering": [],
        "dhl_delivered": [],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )

    # Nothing is created or lost: the totals zpackages sums are unchanged.
    assert data["ebay_delivering"] + data["dhl_delivering"] == 1
    assert data["shopify_delivered"] + data["dhl_delivered"] == 1
    assert data["dhl_packages"] == data["dhl_delivering"] + data["dhl_delivered"]


def test_apply_tracking_state_delivered_window_does_not_reincrement_after_midnight():
    """Multi-day delivered window clears in-transit without re-stamping delivered."""
    transit: dict[str, dict[str, str]] = {"ups": {"PKG1": "2026-11-16"}}
    delivered: dict[str, dict[str, str]] = {}
    exceptions: dict[str, dict[str, str]] = {}

    # Day 1: PKG1 delivered today
    data1 = {"ups_delivered": 1}
    apply_tracking_state(
        transit,
        data1,
        {"ups_delivered": ["PKG1"], "ups_delivered_window": ["PKG1"]},
        "2026-11-17",
        14,
        delivered,
        exceptions,
        {},
    )
    assert data1["ups_delivered"] == 1
    assert transit["ups"] == {}

    # Day 2 (first scan after midnight): today-filtered list is empty,
    # multi-day window still contains PKG1.
    data2 = {"ups_delivered": 0}
    apply_tracking_state(
        transit,
        data2,
        {"ups_delivered_window": ["PKG1"]},
        "2026-11-18",
        14,
        delivered,
        exceptions,
        {},
    )
    assert data2["ups_delivered"] == 0

    # Day 2 (second scan): must remain 0, not re-increment to 1.
    data3 = {"ups_delivered": 0}
    apply_tracking_state(
        transit,
        data3,
        {"ups_delivered_window": ["PKG1"]},
        "2026-11-18",
        14,
        delivered,
        exceptions,
        {},
    )
    assert data3["ups_delivered"] == 0


def test_apply_tracking_state_delivery_closes_open_exception():
    """Delivering a package closes its open exception so it does not linger."""
    transit: dict[str, dict[str, str]] = {}
    delivered: dict[str, dict[str, str]] = {}
    exceptions: dict[str, dict[str, str]] = {}

    # Day 1: exception recorded
    apply_tracking_state(
        transit,
        {"ups_delivered": 0},
        {"ups_exception": ["PKG_EXC"], "ups_delivering": ["PKG_EXC"]},
        "2026-11-16",
        14,
        delivered,
        exceptions,
        {},
    )
    assert "PKG_EXC" in exceptions["ups"]

    # Day 2: package delivered
    data2 = {"ups_delivered": 1}
    apply_tracking_state(
        transit,
        data2,
        {"ups_delivered": ["PKG_EXC"], "ups_delivered_window": ["PKG_EXC"]},
        "2026-11-17",
        14,
        delivered,
        exceptions,
        {},
    )
    assert data2["ups_delivered"] == 1
    assert "PKG_EXC" not in exceptions["ups"]

    # Day 3: after midnight, delivered count must drop to 0
    data3 = {"ups_delivered": 0}
    apply_tracking_state(
        transit,
        data3,
        {"ups_delivered_window": ["PKG_EXC"]},
        "2026-11-18",
        14,
        delivered,
        exceptions,
        {},
    )
    assert data3["ups_delivered"] == 0


@pytest.mark.asyncio
async def test_setup_image_config_resolves_relative_path(hass):
    """Test setup_image_config resolves relative image_path against hass.config.path (#1614)."""
    config = {"entry_id": "test_entry"}
    with patch(
        "custom_components.mail_and_packages.coordinator.helpers.image_file_name",
        return_value="test.jpg",
    ):
        result = await setup_image_config(hass, config)

    expected = hass.config.path("mail_and_packages/test_entry/")
    assert result["image_path"] == expected

    # Absolute custom storage paths are preserved untouched
    abs_config = {"storage": "/custom/storage"}
    with patch(
        "custom_components.mail_and_packages.coordinator.helpers.image_file_name",
        return_value="test.jpg",
    ):
        abs_result = await setup_image_config(hass, abs_config)

    assert abs_result["image_path"] == "/custom/storage/"


@pytest.mark.asyncio
async def test_coordinator_uidnext_unchanged_and_sync(hass):
    """Test _all_folders_unchanged and _sync_cache_uidvalidity UIDNEXT handling."""

    cache = EmailCache(hass=hass, store_key="test_coord_uidnext")
    account = AsyncMock()
    account._current_folder = "INBOX"
    account._folder_uidvalidity = {"INBOX": "10"}
    account._folder_uidnext = {"INBOX": "20"}

    await MailDataUpdateCoordinator._sync_cache_uidvalidity(account, cache)
    assert cache.is_folder_unchanged("INBOX", "10", "20") is True

    # Already selected and unchanged
    assert (
        await MailDataUpdateCoordinator._all_folders_unchanged(
            account, cache, ["INBOX"]
        )
        is True
    )

    # Empty folder list returns False
    assert (
        await MailDataUpdateCoordinator._all_folders_unchanged(account, cache, [])
        is False
    )

    # Changed UIDNEXT returns False
    account._folder_uidnext = {"INBOX": "21"}
    assert (
        await MailDataUpdateCoordinator._all_folders_unchanged(
            account, cache, ["INBOX"]
        )
        is False
    )

    # Unselected folder failing selectfolder returns False
    with patch(
        "custom_components.mail_and_packages.coordinator.selectfolder",
        new_callable=AsyncMock,
        return_value=False,
    ):
        assert (
            await MailDataUpdateCoordinator._all_folders_unchanged(
                account, cache, ["Archive"]
            )
            is False
        )


@pytest.mark.asyncio
async def test_async_update_data_preserves_partial_results_on_timeout(hass):
    """Test completed shipper updates are preserved when a scan times out."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={"host": "imap.example.com", "scan_interval": 20}
    )
    entry.add_to_hass(hass)
    coordinator = MailDataUpdateCoordinator(hass, dict(entry.data), entry)
    coordinator._data = {
        "ups_delivered": 1,
        "fedex_delivered": 2,
        "zpackages_delivered": 3,
    }

    async def _slow_process(_hass, _config):
        coordinator._partial_scan_data["ups_delivered"] = 4
        coordinator._partial_scan_data["_tracking_details"] = {"ups": ["1Z999"]}
        raise TimeoutError

    with patch.object(coordinator, "process_emails", side_effect=_slow_process):
        result = await coordinator._async_update_data()

    assert result["ups_delivered"] == 4
    assert result["fedex_delivered"] == 2
    assert result["zpackages_delivered"] == 6
    assert "_tracking_details" not in result


@pytest.mark.asyncio
async def test_update_shippers_populates_partial_results_with_tracking(hass):
    """Test update_shippers mirrors results and _tracking_details into partial_results."""

    shipper = AsyncMock()
    shipper.name = "ups"
    shipper.process_batch.return_value = {
        "ups_delivered": 2,
        "_tracking_details": {"ups": ["1Z123"]},
    }
    partial: dict = {}

    result = await update_shippers(
        hass,
        AsyncMock(),
        {"resources": ["ups_delivered"]},
        "26-Dec-2026",
        "23-Dec-2026",
        AsyncMock(),
        shipper_fn=lambda _h, _c, _s: shipper,
        partial_results=partial,
    )
    assert result["ups_delivered"] == 2
    assert partial["ups_delivered"] == 2
    assert partial["_tracking_details"] == {"ups": ["1Z123"]}
