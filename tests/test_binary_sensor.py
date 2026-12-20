"""Test Mail and Packages binary sensors."""

import asyncio
import logging
from unittest.mock import patch

import pytest
from freezegun import freeze_time
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mail_and_packages.const import DOMAIN
from tests.conftest import resolve_entity_id
from tests.const import FAKE_CONFIG_DATA, FAKE_CONFIG_DATA_USPS_DELIVERED


@pytest.mark.asyncio
async def test_binary_sensor_no_updates(
    hass,
    mock_imap_no_email,
    entity_registry: er.EntityRegistry,
):
    """Test binary sensor no updates."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="imap.test.email",
        data=FAKE_CONFIG_DATA,
    )

    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert "mail_and_packages" in hass.config.components

    usps_updated_id = resolve_entity_id(
        entity_registry, entry.entry_id, "binary_sensor", "usps_update"
    )
    amazon_updated_id = resolve_entity_id(
        entity_registry, entry.entry_id, "binary_sensor", "amazon_update"
    )
    usps_delivered_id = resolve_entity_id(
        entity_registry, entry.entry_id, "binary_sensor", "usps_mail_delivered"
    )

    entity_entry = entity_registry.async_get(usps_updated_id)

    assert entity_entry
    assert entity_entry.disabled
    assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    updated_entry = entity_registry.async_update_entity(
        entity_entry.entity_id,
        disabled_by=None,
    )
    assert updated_entry != entity_entry
    assert updated_entry.disabled is False

    await hass.config_entries.async_forward_entry_unload(entry, "binary_sensor")
    await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(usps_updated_id)
    assert state
    assert state.state == "off"

    entity_entry = entity_registry.async_get(amazon_updated_id)

    assert entity_entry
    assert entity_entry.disabled
    assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    updated_entry = entity_registry.async_update_entity(
        entity_entry.entity_id,
        disabled_by=None,
    )
    assert updated_entry != entity_entry
    assert updated_entry.disabled is False

    await hass.config_entries.async_forward_entry_unload(entry, "binary_sensor")
    await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
    await hass.async_block_till_done()

    state = hass.states.get(amazon_updated_id)
    assert state
    assert state.state == "off"

    entity_entry = entity_registry.async_get(usps_delivered_id)

    assert entity_entry
    assert entity_entry.disabled
    assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    updated_entry = entity_registry.async_update_entity(
        entity_entry.entity_id,
        disabled_by=None,
    )
    assert updated_entry != entity_entry
    assert updated_entry.disabled is False

    # reload the integration
    await hass.config_entries.async_forward_entry_unload(entry, "binary_sensor")
    await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
    await hass.async_block_till_done()

    state = hass.states.get(usps_delivered_id)
    assert state
    assert state.state == "off"


@pytest.mark.asyncio
async def test_binary_sensor_mail_delivered(
    hass,
    mock_imap_usps_mail_delivered,
    entity_registry: er.EntityRegistry,
    caplog,
):
    """Test binary_sensor mail delivered."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="imap.test.email",
        data=FAKE_CONFIG_DATA_USPS_DELIVERED,
        version=9,
    )

    with caplog.at_level(logging.DEBUG), freeze_time("2024-07-24 19:01:54"):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert "mail_and_packages" in hass.config.components

        usps_updated_id = resolve_entity_id(
            entity_registry, entry.entry_id, "binary_sensor", "usps_update"
        )
        amazon_updated_id = resolve_entity_id(
            entity_registry, entry.entry_id, "binary_sensor", "amazon_update"
        )
        usps_delivered_id = resolve_entity_id(
            entity_registry, entry.entry_id, "binary_sensor", "usps_mail_delivered"
        )

        entity_entry = entity_registry.async_get(usps_updated_id)

        assert entity_entry
        assert entity_entry.disabled
        assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

        updated_entry = entity_registry.async_update_entity(
            entity_entry.entity_id,
            disabled_by=None,
        )
        assert updated_entry != entity_entry
        assert updated_entry.disabled is False

        await hass.config_entries.async_forward_entry_unload(entry, "binary_sensor")
        await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
        await hass.async_block_till_done()

        state = hass.states.get(usps_updated_id)
        assert state
        assert state.state == "off"

        entity_entry = entity_registry.async_get(amazon_updated_id)

        assert entity_entry
        assert entity_entry.disabled
        assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

        updated_entry = entity_registry.async_update_entity(
            entity_entry.entity_id,
            disabled_by=None,
        )
        assert updated_entry != entity_entry
        assert updated_entry.disabled is False

        await hass.config_entries.async_forward_entry_unload(entry, "binary_sensor")
        await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
        await hass.async_block_till_done()

        state = hass.states.get(amazon_updated_id)
        assert state
        assert state.state == "off"

        entity_entry = entity_registry.async_get(usps_delivered_id)

        assert entity_entry
        assert entity_entry.disabled
        assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

        updated_entry = entity_registry.async_update_entity(
            entity_entry.entity_id,
            disabled_by=None,
        )
        assert updated_entry != entity_entry
        assert updated_entry.disabled is False

        # reload the integration
        await hass.config_entries.async_forward_entry_unload(entry, "binary_sensor")
        await hass.config_entries.async_forward_entry_setups(entry, ["binary_sensor"])
        await hass.async_block_till_done()

        state = hass.states.get(usps_delivered_id)
        assert state
        assert state.state == "on"
        assert "binary_sensor: usps_mail_delivered value: 1" in caplog.text


@pytest.mark.asyncio
def hash_side_effect(value):
    """Side effect value."""
    if "mail_none.gif" in value:
        return "633d7356947eec543c50b76a1852f92427f4dca9"
    if "no_deliveries.jpg" in value:
        return "633d7356947ffc643c50b76a1852f92427f4dca9"
    return "133d7356947fec542c50b76b1856f92427f5dca9"


@pytest.mark.asyncio
async def test_binary_sensor_unavailable_until_first_refresh(
    hass,
    entity_registry: er.EntityRegistry,
):
    """Test binary sensors do not report off before the first refresh completes."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="imap.test.email",
        data=FAKE_CONFIG_DATA_USPS_DELIVERED,
        version=9,
    )
    release = asyncio.Event()

    async def slow_update(_self):
        await release.wait()
        return {"usps_mail_delivered": 1}

    with patch(
        "custom_components.mail_and_packages.coordinator."
        "MailDataUpdateCoordinator._async_update_data",
        slow_update,
    ):
        entity_registry.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            f"binary_sensor_{entry.data['host']}_usps_mail_delivered_{entry.entry_id}",
            suggested_object_id="usps_mail_delivered",
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = resolve_entity_id(
            entity_registry, entry.entry_id, "binary_sensor", "usps_mail_delivered"
        )
        assert hass.states.get(entity_id).state == "unavailable"

        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert hass.states.get(entity_id).state == "on"
