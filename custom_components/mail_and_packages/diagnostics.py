"""Provide diagnostics for Mail and Packages."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from . import OAUTH_TOKEN_KEYS, MailAndPackagesConfigEntry
from .const import CONF_AMAZON_FWDS, CONF_FORWARDED_EMAILS
from .summary import is_summary_entry

_LOGGER = logging.getLogger(__name__)
REDACT_KEYS = {
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_AMAZON_FWDS,
    CONF_FORWARDED_EMAILS,
    *OAUTH_TOKEN_KEYS,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    config_entry: MailAndPackagesConfigEntry,  # pylint: disable=unused-argument
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    diag: dict[str, Any] = {}
    diag["config"] = config_entry.as_dict()
    return async_redact_data(diag, REDACT_KEYS)


async def async_get_device_diagnostics(
    hass: HomeAssistant,
    config_entry: MailAndPackagesConfigEntry,
    device: DeviceEntry,  # pylint: disable=unused-argument
) -> dict[str, Any]:
    """Return diagnostics for a device."""
    if is_summary_entry(config_entry):
        return {"summary_sensors": sorted(config_entry.runtime_data.keys)}

    coordinator = config_entry.runtime_data.coordinator

    dynamic_keys = {
        variable
        for variable in coordinator.data
        if "tracking" in variable
        or "order" in variable
        or variable == "package_registry"
    }
    redact_keys = REDACT_KEYS | dynamic_keys

    _LOGGER.debug("Redacted keys: %s", redact_keys)

    return async_redact_data(coordinator.data, redact_keys)
