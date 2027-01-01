"""Options flow steps mixin for Mail and Packages."""

from __future__ import annotations

import re
import sys
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_RESOURCES
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from custom_components.mail_and_packages.const import (
    ATTR_BODY,
    ATTR_EMAIL,
    ATTR_SUBJECT,
    CONF_ALLOW_FORWARDED_EMAILS,
    CONF_AMAZON_CUSTOM_IMG,
    CONF_AMAZON_CUSTOM_IMG_FILE,
    CONF_AMAZON_DAYS,
    CONF_AMAZON_DOMAIN,
    CONF_AMAZON_FWDS,
    CONF_CUSTOM_IMG,
    CONF_CUSTOM_IMG_FILE,
    CONF_CUSTOM_SEARCH_RULES,
    CONF_FEDEX_CUSTOM_IMG,
    CONF_FEDEX_CUSTOM_IMG_FILE,
    CONF_FOLDER,
    CONF_FORWARDED_EMAILS,
    CONF_FORWARDING_HEADER,
    CONF_GENERIC_CUSTOM_IMG,
    CONF_GENERIC_CUSTOM_IMG_FILE,
    CONF_POST_DE_CUSTOM_IMG,
    CONF_POST_DE_CUSTOM_IMG_FILE,
    CONF_REGISTRY,
    CONF_REGISTRY_INBOUND,
    CONF_SCAN_INTERVAL,
    CONF_STORAGE,
    CONF_UPS_CUSTOM_IMG,
    CONF_UPS_CUSTOM_IMG_FILE,
    CONF_WALMART_CUSTOM_IMG,
    CONF_WALMART_CUSTOM_IMG_FILE,
    CUSTOM_SEARCH_RULES_WIKI_URL,
    SENSOR_DATA,
    SENSOR_TYPES,
)
from custom_components.mail_and_packages.utils.image import (
    _check_ffmpeg as default_check_ffmpeg,
)

from .schemas import (
    _get_schema_step_2,
    _get_schema_step_3,
    _get_schema_step_amazon,
    _get_schema_step_forwarded_emails,
    _get_schema_step_storage,
)
from .steps import AMAZON_SENSORS
from .validation import _validate_user_input

OPTIONS_KEYS = {
    CONF_REGISTRY,
    CONF_REGISTRY_INBOUND,
    CONF_FOLDER,
    CONF_SCAN_INTERVAL,
    CONF_RESOURCES,
    CONF_CUSTOM_IMG,
    CONF_AMAZON_CUSTOM_IMG,
    CONF_UPS_CUSTOM_IMG,
    CONF_WALMART_CUSTOM_IMG,
    CONF_FEDEX_CUSTOM_IMG,
    CONF_GENERIC_CUSTOM_IMG,
    CONF_POST_DE_CUSTOM_IMG,
    CONF_CUSTOM_IMG_FILE,
    CONF_CUSTOM_SEARCH_RULES,
    CONF_AMAZON_CUSTOM_IMG_FILE,
    CONF_UPS_CUSTOM_IMG_FILE,
    CONF_WALMART_CUSTOM_IMG_FILE,
    CONF_FEDEX_CUSTOM_IMG_FILE,
    CONF_GENERIC_CUSTOM_IMG_FILE,
    CONF_POST_DE_CUSTOM_IMG_FILE,
    CONF_ALLOW_FORWARDED_EMAILS,
    CONF_FORWARDED_EMAILS,
    CONF_FORWARDING_HEADER,
    CONF_AMAZON_FWDS,
    CONF_AMAZON_DOMAIN,
    CONF_AMAZON_DAYS,
    CONF_STORAGE,
    "generate_mp4",
    "generate_grid",
    "gif_duration",
    "custom_days",
    "allow_external",
    "image_security",
    "imap_timeout",
    "image_name",
    "image_path",
    "usps_placeholder",
}


def _get_target(symbol_name: str, fallback_callable: Any) -> Any:
    """Dynamically get symbol from config_flow module if imported/patched there."""
    cf = sys.modules.get("custom_components.mail_and_packages.config_flow")
    if cf and hasattr(cf, symbol_name):
        return getattr(cf, symbol_name)
    return fallback_callable


def _get_customizable_sensors() -> list[str]:
    """Return sorted SENSOR_DATA keys eligible for custom search rules."""
    return sorted(
        key
        for key, cfg in SENSOR_DATA.items()
        if not key.endswith("_tracking")
        and (cfg.get(ATTR_EMAIL) or cfg.get(ATTR_SUBJECT))
    )


def _validate_body_patterns(patterns: list[str]) -> bool:
    """Return True if all body regex patterns compile cleanly."""
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error:
            return False
    return True


def _build_custom_rules_placeholders(sensor_key: str) -> dict[str, str]:
    """Build description placeholders for custom_search_rules_edit."""
    base_config = SENSOR_DATA[sensor_key]
    base_emails = base_config.get(ATTR_EMAIL, [])
    base_subjects = base_config.get(ATTR_SUBJECT, [])
    base_body_raw = base_config.get(ATTR_BODY)
    if isinstance(base_body_raw, str):
        base_body = [base_body_raw] if base_body_raw else []
    elif isinstance(base_body_raw, list):
        base_body = base_body_raw
    else:
        base_body = []

    desc = SENSOR_TYPES.get(sensor_key)
    sensor_name = str(desc.name) if desc and desc.name else sensor_key
    return {
        "sensor_name": sensor_name,
        "default_emails": ", ".join(base_emails) if base_emails else "(none)",
        "default_subjects": (", ".join(base_subjects) if base_subjects else "(none)"),
        "default_body": ", ".join(base_body) if base_body else "(none)",
        "wiki_url": CUSTOM_SEARCH_RULES_WIKI_URL,
    }


def _clean_rule_list(values: Any) -> list[str]:
    """Strip whitespace and newlines, drop empties, and deduplicate."""
    if not isinstance(values, list):
        return []
    cleaned = [
        str(v).replace("\r", "").replace("\n", "").strip()
        for v in values
        if isinstance(v, str)
    ]
    return list(dict.fromkeys(v for v in cleaned if v))


class OptionsFlowStepsMixin:
    """Mixin providing steps for the options flow."""

    _entry: config_entries.ConfigEntry
    _data: dict[str, Any]
    _errors: dict[str, Any]
    _selected_sensor: str | None = None
    hass: Any
    async_show_form: Any
    async_show_menu: Any
    async_create_entry: Any

    def _async_save_options(self) -> Any:
        """Save cleaned options."""
        for key in list(self._data.keys()):
            if key not in OPTIONS_KEYS:
                self._data.pop(key, None)

        if not self._data.get(CONF_REGISTRY, False) and not self._entry.data.get(
            CONF_REGISTRY, False
        ):
            self._data.pop(CONF_REGISTRY, None)
        if not self._data.get(
            CONF_REGISTRY_INBOUND, False
        ) and not self._entry.data.get(CONF_REGISTRY_INBOUND, False):
            self._data.pop(CONF_REGISTRY_INBOUND, None)
        return self.async_create_entry(title="", data=self._data)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show the options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["general_settings", "custom_search_rules"],
        )

    async def async_step_general_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Manage general options."""
        self._errors = {}
        if user_input is not None:
            self._data.update(user_input)
            if self._data.get("generate_mp4", False):
                check_ffmpeg = _get_target("_check_ffmpeg", default_check_ffmpeg)
                if not await check_ffmpeg():
                    self._errors["generate_mp4"] = "ffmpeg_not_found"
            if len(self._errors) == 0:
                if self._data.get(CONF_ALLOW_FORWARDED_EMAILS, False):
                    return await self.async_step_options_forwarded_emails()
                if any(
                    sensor in self._data[CONF_RESOURCES] for sensor in AMAZON_SENSORS
                ):
                    return await self.async_step_options_amazon()
                if self._data.get(CONF_CUSTOM_IMG, False):
                    return await self.async_step_options_3()
                return self._async_save_options()

            return await self._show_options_2(user_input)

        return await self._show_options_2(user_input)

    async def _show_options_2(self, user_input: dict[str, Any] | None) -> Any:
        """Step 2 of options."""
        if self._data.get(CONF_AMAZON_FWDS) == []:
            self._data[CONF_AMAZON_FWDS] = "(none)"

        return self.async_show_form(
            step_id="general_settings",
            data_schema=await _get_schema_step_2(
                self._data, user_input, self._data, self.hass, self._entry
            ),
            errors=self._errors,
        )

    async def async_step_custom_search_rules(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Select a sensor to customize search rules."""
        self._errors = {}
        if user_input is not None:
            self._selected_sensor = user_input["sensor"]
            return await self.async_step_custom_search_rules_edit()

        existing_rules = self._data.get(CONF_CUSTOM_SEARCH_RULES, {})
        if not isinstance(existing_rules, dict):
            existing_rules = {}

        options: list[SelectOptionDict] = []
        for sensor_key in _get_customizable_sensors():
            desc = SENSOR_TYPES.get(sensor_key)
            label = str(desc.name) if desc and desc.name else sensor_key
            if sensor_key in existing_rules:
                label = f"{label} (customized)"
            options.append(SelectOptionDict(value=sensor_key, label=label))

        schema = vol.Schema(
            {
                vol.Required("sensor"): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="custom_search_rules",
            data_schema=schema,
            errors=self._errors,
        )

    async def async_step_custom_search_rules_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Edit custom email, subject, and body rules for the selected sensor."""
        if not self._selected_sensor or self._selected_sensor not in SENSOR_DATA:
            return await self.async_step_custom_search_rules()

        sensor_key = self._selected_sensor
        self._errors = {}

        existing_all = self._data.get(CONF_CUSTOM_SEARCH_RULES)
        existing_all = existing_all if isinstance(existing_all, dict) else {}
        existing_sensor = existing_all.get(sensor_key)
        existing_sensor = existing_sensor if isinstance(existing_sensor, dict) else {}

        if user_input is not None:
            current_emails = _clean_rule_list(user_input.get(ATTR_EMAIL))
            current_subjects = _clean_rule_list(user_input.get(ATTR_SUBJECT))
            current_body = _clean_rule_list(user_input.get(ATTR_BODY))

            if not _validate_body_patterns(current_body):
                self._errors[ATTR_BODY] = "invalid_regex"
            else:
                updated_all = dict(existing_all)
                sensor_rules = {
                    k: v
                    for k, v in (
                        (ATTR_EMAIL, current_emails),
                        (ATTR_SUBJECT, current_subjects),
                        (ATTR_BODY, current_body),
                    )
                    if v
                }
                if sensor_rules:
                    updated_all[sensor_key] = sensor_rules
                else:
                    updated_all.pop(sensor_key, None)
                self._data[CONF_CUSTOM_SEARCH_RULES] = updated_all
                return self._async_save_options()
        else:
            current_emails = _clean_rule_list(existing_sensor.get(ATTR_EMAIL))
            current_subjects = _clean_rule_list(existing_sensor.get(ATTR_SUBJECT))
            current_body = _clean_rule_list(existing_sensor.get(ATTR_BODY))

        schema = vol.Schema(
            {
                vol.Optional(ATTR_EMAIL, default=current_emails): SelectSelector(
                    SelectSelectorConfig(
                        options=current_emails,
                        multiple=True,
                        custom_value=True,
                    )
                ),
                vol.Optional(ATTR_SUBJECT, default=current_subjects): SelectSelector(
                    SelectSelectorConfig(
                        options=current_subjects,
                        multiple=True,
                        custom_value=True,
                    )
                ),
                vol.Optional(ATTR_BODY, default=current_body): SelectSelector(
                    SelectSelectorConfig(
                        options=current_body,
                        multiple=True,
                        custom_value=True,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="custom_search_rules_edit",
            data_schema=schema,
            errors=self._errors,
            description_placeholders=_build_custom_rules_placeholders(sensor_key),
        )

    async def async_step_options_forwarded_emails(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Configure forwarded emails."""
        self._errors = {}
        if user_input is not None:
            if user_input.get(CONF_FORWARDED_EMAILS) == "(none)":
                user_input[CONF_FORWARDED_EMAILS] = []
            self._data.update(user_input)
            if len(self._errors) == 0:
                if any(
                    sensor in self._data[CONF_RESOURCES] for sensor in AMAZON_SENSORS
                ):
                    return await self.async_step_options_amazon()
                if self._data.get(CONF_CUSTOM_IMG, False):
                    return await self.async_step_options_3()
                return self._async_save_options()
        return await self._show_options_forwarded_emails(user_input)

    async def _show_options_forwarded_emails(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Step forwarded emails."""
        if self._data.get(CONF_FORWARDED_EMAILS, []) == []:
            self._data[CONF_FORWARDED_EMAILS] = "(none)"

        return self.async_show_form(
            step_id="options_forwarded_emails",
            data_schema=_get_schema_step_forwarded_emails(user_input, self._data),
            errors=self._errors,
        )

    async def async_step_options_amazon(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Configure amazon options."""
        self._errors = {}
        if user_input is not None:
            if user_input.get(CONF_AMAZON_FWDS) == "(none)":
                user_input[CONF_AMAZON_FWDS] = []
            self._data.update(user_input)
            self._errors, user_input = await _validate_user_input(self._data, self.hass)
            if len(self._errors) == 0:
                if self._data.get(CONF_CUSTOM_IMG, False):
                    return await self.async_step_options_3()
                return self._async_save_options()
            return await self._show_options_amazon(user_input)
        return await self._show_options_amazon(user_input)

    async def _show_options_amazon(self, user_input: dict[str, Any] | None) -> Any:
        """Step Amazon setup."""
        if self._data.get(CONF_AMAZON_FWDS) == []:
            self._data[CONF_AMAZON_FWDS] = "(none)"

        return self.async_show_form(
            step_id="options_amazon",
            data_schema=_get_schema_step_amazon(
                user_input,
                self._data,
                forwarding_header=self._data.get(CONF_FORWARDING_HEADER, ""),
            ),
            errors=self._errors,
        )

    async def async_step_options_3(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Configure custom image files."""
        self._errors = {}
        if user_input is not None:
            self._data.update(user_input)
            self._errors, user_input = await _validate_user_input(self._data, self.hass)
            if len(self._errors) == 0:
                return self._async_save_options()
            return await self._show_options_3(user_input)
        return await self._show_options_3(user_input)

    async def _show_options_3(self, user_input: dict[str, Any] | None) -> Any:
        """Step 3 setup."""
        return self.async_show_form(
            step_id="options_3",
            data_schema=_get_schema_step_3(self._data, self._data),
            errors=self._errors,
        )

    async def async_step_options_storage(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Configure storage options (retained for backward compatibility)."""
        self._errors = {}
        if user_input is not None:
            self._data.update(user_input)
            self._errors, user_input = await _validate_user_input(self._data, self.hass)
            if len(self._errors) == 0:
                return self._async_save_options()

            return await self._show_options_storage(user_input)

        return await self._show_options_storage(user_input)

    async def _show_options_storage(self, user_input: dict[str, Any] | None) -> Any:
        """Step storage setup."""
        return self.async_show_form(
            step_id="options_storage",
            data_schema=_get_schema_step_storage(user_input, self._data),
            errors=self._errors,
        )
