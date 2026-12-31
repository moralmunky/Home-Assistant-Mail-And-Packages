"""Based on @skalavala work.

https://blog.kalavala.net/usps/homeassistant/mqtt/2018/01/12/usps.html
Configuration code contribution from @firstof9 https://github.com/firstof9/
"""

import datetime as dt
import logging
from typing import Any

from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_RESOURCES,
    MAX_LENGTH_STATE_STATE,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import MailAndPackagesConfigEntry
from .const import (
    AMAZON_ATTEMPTED,
    AMAZON_ATTEMPTED_ORDER,
    AMAZON_DELIVERED,
    AMAZON_DELIVERED_ORDER,
    AMAZON_DELIVERING,
    AMAZON_EXCEPTION,
    AMAZON_EXCEPTION_ORDER,
    AMAZON_HUB,
    AMAZON_HUB_CODE,
    AMAZON_ORDER,
    AMAZON_ORDER_DETAILS,
    AMAZON_OTP,
    AMAZON_OTP_CODE,
    AMAZON_OTP_DELIVERY_CODE,
    AMAZON_OTP_DELIVERY_DATE,
    AMAZON_OTP_DELIVERY_WINDOW,
    AMAZON_OTP_DELIVERY_WINDOW_END,
    AMAZON_OTP_DELIVERY_WINDOW_START,
    AMAZON_OTP_ORDER,
    AMAZON_OTP_WINDOW_END,
    AMAZON_OTP_WINDOW_START,
    ATTR_CODE,
    ATTR_DELIVERY_DATE,
    ATTR_DELIVERY_WINDOW,
    ATTR_DELIVERY_WINDOW_END,
    ATTR_DELIVERY_WINDOW_START,
    ATTR_GRID_IMAGE_NAME,
    ATTR_HAS_MAIL_IMAGES,
    ATTR_IMAGE,
    ATTR_IMAGE_NAME,
    ATTR_IMAGE_PATH,
    ATTR_ORDER,
    ATTR_ORDER_DETAILS,
    ATTR_SCANNED_IMAGES,
    ATTR_TRACKING_NUM,
    ATTR_UNSCANNED_PIECES,
    ATTR_USPS_IMAGE,
    CONF_ALLOW_EXTERNAL,
    CONF_PATH,
    CONF_REGISTRY,
    DOMAIN,
    IMAGE_SENSORS,
    SENSOR_TYPES,
    SIGNAL_MAILBOX_UPDATED,
    SUMMARY_DEVICE_NAME,
    VERSION,
)
from .entity import mailbox_device_name
from .package_registry import REGISTRY_KEY, REGISTRY_UPDATED
from .summary import combine, is_summary_entry, loaded_mailbox_data, pickup_attributes
from .utils.image import default_image_path

_LOGGER = logging.getLogger(__name__)

DELIVERED_SUFFIXES = {"delivered"}
EXCEPTION_SUFFIXES = {"exception"}
SIGNED_IMAGE_URL_TTL = dt.timedelta(hours=24)


async def async_setup_entry(
    hass,
    entry: MailAndPackagesConfigEntry,
    async_add_entities,
):
    """Set up the sensor entities."""
    if is_summary_entry(entry):
        async_add_entities(
            SummarySensor(entry, SENSOR_TYPES[key])
            for key in sorted(entry.runtime_data.keys)
        )
        return

    coordinator = entry.runtime_data.coordinator
    resources = coordinator.config.get(CONF_RESOURCES, [])

    sensors = [
        PackagesSensor(entry, SENSOR_TYPES[variable], coordinator)
        for variable in resources
        if variable in SENSOR_TYPES
    ]

    sensors.extend(
        ImagePathSensors(hass, entry, value, coordinator)
        for value in IMAGE_SENSORS.values()
    )

    if coordinator.config.get(CONF_REGISTRY, False):
        sensors.append(PackageRegistrySensor(entry, coordinator))

    async_add_entities(sensors, False)


class PackageRegistrySensor(CoordinatorEntity, SensorEntity):
    """One stable mailbox registry; no new entity for each ephemeral parcel."""

    _attr_has_entity_name = True
    _attr_name = "Tracked packages"
    _attr_icon = "mdi:package-variant-closed-check"
    # The private Store is the history; do not duplicate raw package details
    # into Recorder on every refresh.
    _unrecorded_attributes = frozenset({"packages"})

    def __init__(self, entry, coordinator):
        """Create stable unique ID without altering existing sensor IDs."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = (
            f"sensor_{entry.data[CONF_HOST]}_package_registry_{entry.entry_id}"
        )

    @property
    def device_info(self) -> dict:
        """Associate the registry with the existing mailbox device."""
        return {
            "connections": {(DOMAIN, self._entry.entry_id)},
            "name": mailbox_device_name(self._entry.data),
            "manufacturer": "IMAP E-Mail",
            "sw_version": VERSION,
        }

    @property
    def native_value(self):
        """Count active exact tracking identities."""
        data = self.coordinator.data or {}
        if REGISTRY_KEY not in data:
            return None
        # Amazon order-level entries are not individual tracked parcels.
        return sum(
            p.get("kind") == "tracking" and p.get("status") != "delivered"
            for p in data[REGISTRY_KEY]
        )

    @property
    def extra_state_attributes(self) -> dict:
        """Expose stored records and order-level counts to local consumers."""
        data = self.coordinator.data or {}
        packages = data.get(REGISTRY_KEY, [])
        return {
            "packages": packages,
            "active_orders": sum(
                p.get("kind") == "order" and p.get("status") != "delivered"
                for p in packages
            ),
            "recently_delivered": sum(
                p.get("kind") == "tracking" and p.get("status") == "delivered"
                for p in packages
            ),
            "last_updated": data.get(REGISTRY_UPDATED),
            "source": "email_notifications",
        }


class PackagesSensor(CoordinatorEntity, RestoreSensor):
    """Representation of a sensor."""

    def __init__(
        self,
        config: ConfigEntry,
        sensor_description: SensorEntityDescription,
        coordinator: Any,
    ):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = sensor_description
        self.coordinator = coordinator
        self._config = config
        self._name = sensor_description.name
        self.type = sensor_description.key
        self._host = config.data[CONF_HOST]
        self._unique_id = self._config.entry_id
        self.data = self.coordinator.data
        parts = self.type.split("_")
        if len(parts) > 1:
            prefix = "_".join(parts[:-1])
            if parts[-1] == "ready":
                self._tracking_key = f"{prefix}_{parts[-1]}_tracking"
            elif parts[-1] in DELIVERED_SUFFIXES:
                self._tracking_key = f"{prefix}_delivered_tracking"
            elif parts[-1] in EXCEPTION_SUFFIXES:
                self._tracking_key = f"{prefix}_exception_tracking"
            else:
                self._tracking_key = f"{prefix}_tracking"
        else:
            self._tracking_key = f"{self.type}_tracking"

    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added to hass."""
        await super().async_added_to_hass()
        if (sensor_data := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = sensor_data.native_value

    @property
    def device_info(self) -> dict:
        """Return device information about the mailbox."""
        return {
            "connections": {(DOMAIN, self._unique_id)},
            "name": mailbox_device_name(self._config.data),
            "manufacturer": "IMAP E-Mail",
            "sw_version": VERSION,
        }

    @property
    def unique_id(self) -> str:
        """Return a unique, Home Assistant friendly identifier for this entity."""
        return f"sensor_{self._host}_{self.type}_{self._unique_id}"

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        return self._name

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return getattr(self, "_attr_native_value", None)

        if self.type in (AMAZON_OTP_WINDOW_START, AMAZON_OTP_WINDOW_END):
            # Computed from the delivery date and window bounds; assigning
            # even None matters, so a stale restored value from a previous
            # day is never reported once today's data has loaded.
            self._attr_native_value = self._amazon_otp_window_value()
            return self._attr_native_value

        if self.type == AMAZON_OTP_DELIVERY_CODE:
            self._attr_native_value = self._amazon_otp_code_value()
            return self._attr_native_value

        value = self.coordinator.data.get(self.type)

        if self.type == "mail_updated":
            # Safely handle string vs datetime to prevent ValueError
            if isinstance(value, str):
                try:
                    value = dt.datetime.fromisoformat(value)
                except ValueError:
                    value = dt.datetime.now(dt.UTC)
            elif value is None and getattr(self, "_attr_native_value", None) is None:
                value = dt.datetime.now(dt.UTC)

        if value is not None:
            self._attr_native_value = value
        return getattr(self, "_attr_native_value", None)

    @property
    def should_poll(self) -> bool:
        """No need to poll. Coordinator notifies entity of updates."""
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return device specific state attributes."""
        attr = {}
        data = self.coordinator.data
        if data is None:
            return attr

        if any(
            sensor in self.type
            for sensor in [
                "_delivering",
                "_delivered",
                "_packages",
                "_exception",
                "_ready",
            ]
        ):
            if tracking := data.get(self._tracking_key):
                attr[ATTR_TRACKING_NUM] = tracking

        if self.type.endswith("_ready"):
            attr.update(pickup_attributes(self.type, [data]))

        if self.type == "usps_pickup":
            attr.update(data.get("usps_pickup_details") or {})

        if "Amazon" in self._name:
            self._add_amazon_attributes(attr, data)
        elif self._name == "Mail USPS Mail":
            self._add_usps_mail_attributes(attr, data)

        return attr

    def _add_usps_mail_attributes(self, attr: dict, data: dict) -> None:
        """Add USPS Mail specific attributes to the sensor."""
        if image_name := data.get(ATTR_IMAGE_NAME):
            attr[ATTR_IMAGE] = image_name
        for key in (ATTR_SCANNED_IMAGES, ATTR_UNSCANNED_PIECES, ATTR_HAS_MAIL_IMAGES):
            if key in data:
                attr[key] = data[key]

    def _add_amazon_order_attributes(self, attr: dict, data: dict, order: Any) -> None:
        """Attach the order list plus per-order item details when available."""
        attr[ATTR_ORDER] = order
        if details := data.get(AMAZON_ORDER_DETAILS):
            attr[ATTR_ORDER_DETAILS] = details

    def _add_amazon_otp_attributes(self, attr: dict, data: dict) -> None:
        """Add the OTP code, its order, and its delivery details."""
        if code := data.get(AMAZON_OTP_CODE, data.get(ATTR_CODE)):
            attr[ATTR_CODE] = code
        if order := data.get(AMAZON_OTP_ORDER):
            attr[ATTR_ORDER] = order
        self._add_amazon_otp_delivery_attributes(attr, data)

    @staticmethod
    def _add_amazon_otp_delivery_attributes(attr: dict, data: dict) -> None:
        """Expose the first OTP delivery date and window as scalar attributes.

        The code attribute stays a list (several deliveries can need a
        code on the same day), but automations and conditional dashboard
        cards need a single day and window to act on, so the first
        delivery's values are also exposed directly.
        """
        for data_key, attr_key in (
            (AMAZON_OTP_DELIVERY_DATE, ATTR_DELIVERY_DATE),
            (AMAZON_OTP_DELIVERY_WINDOW, ATTR_DELIVERY_WINDOW),
            (AMAZON_OTP_DELIVERY_WINDOW_START, ATTR_DELIVERY_WINDOW_START),
            (AMAZON_OTP_DELIVERY_WINDOW_END, ATTR_DELIVERY_WINDOW_END),
        ):
            values = data.get(data_key)
            if isinstance(values, list) and values:
                attr[attr_key] = values[0]
            elif isinstance(values, str) and values:
                attr[attr_key] = values

    @staticmethod
    def _first_string(value: Any) -> str | None:
        """Return the first non-empty string from a list or scalar value."""
        if isinstance(value, list):
            if value and isinstance(value[0], str) and value[0]:
                return value[0]
            return None
        return value if isinstance(value, str) and value else None

    def _amazon_otp_code_value(self) -> str | None:
        """Return today's first Amazon OTP code, if there is one."""
        data = self.coordinator.data or {}
        return self._first_string(data.get(AMAZON_OTP_CODE, data.get(ATTR_CODE)))

    def _amazon_otp_window_value(self) -> dt.datetime | None:
        """Combine the OTP delivery date and window bound into a timestamp.

        Returns None when there is no code today or when the date or the
        window bound for this sensor is missing or unparsable, so the
        sensor reads unknown instead of raising or reporting a stale day.
        """
        data = self.coordinator.data or {}
        if not self._amazon_otp_code_value():
            return None
        bound_key = (
            AMAZON_OTP_DELIVERY_WINDOW_START
            if self.type == AMAZON_OTP_WINDOW_START
            else AMAZON_OTP_DELIVERY_WINDOW_END
        )
        date_text = self._first_string(data.get(AMAZON_OTP_DELIVERY_DATE))
        time_text = self._first_string(data.get(bound_key))
        if not date_text or not time_text:
            return None
        try:
            day = dt.date.fromisoformat(date_text)
            at = dt.time.fromisoformat(time_text)
        except ValueError:
            return None
        return dt.datetime.combine(day, at, tzinfo=dt_util.get_default_time_zone())

    def _add_amazon_attributes(self, attr: dict, data: dict) -> None:
        """Add Amazon specific attributes to the sensor."""
        if self.type in (
            AMAZON_OTP_DELIVERY_CODE,
            AMAZON_OTP_WINDOW_END,
            AMAZON_OTP_WINDOW_START,
        ):
            # The OTP window and code sensors carry their value as the
            # state; the generic Amazon order attributes do not apply.
            return
        self._add_amazon_typed_attributes(attr, data)

    def _add_amazon_typed_attributes(self, attr: dict, data: dict) -> None:
        """Add the order or code attribute matching the Amazon sensor type."""
        # Sensor type -> (order list data key, fallback data key). The
        # attempted and exception sensors fall back to the generic order
        # key like they always have; delivered falls back to the packages
        # order list, which is what it exposed before it had its own key.
        order_keys = {
            AMAZON_ATTEMPTED: (AMAZON_ATTEMPTED_ORDER, ATTR_ORDER),
            AMAZON_EXCEPTION: (AMAZON_EXCEPTION_ORDER, ATTR_ORDER),
            AMAZON_DELIVERED: (AMAZON_DELIVERED_ORDER, AMAZON_ORDER),
        }
        if self.type in order_keys:
            order_key, fallback_key = order_keys[self.type]
            if order := data.get(order_key, data.get(fallback_key)):
                attr[ATTR_ORDER] = order
        elif self.type == AMAZON_DELIVERING:
            if order := data.get("amazon_delivering_order"):
                attr[ATTR_ORDER] = order
        elif self.type == AMAZON_HUB:
            if code := data.get(AMAZON_HUB_CODE, data.get(ATTR_CODE)):
                attr[ATTR_CODE] = code
        elif self.type == AMAZON_OTP:
            self._add_amazon_otp_attributes(attr, data)
        elif order := data.get(AMAZON_ORDER):
            self._add_amazon_order_attributes(attr, data, order)


class ImagePathSensors(CoordinatorEntity, RestoreSensor):
    """Representation of a sensor."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: ConfigEntry,
        sensor_description: SensorEntityDescription,
        coordinator: Any,
    ):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = sensor_description
        self.hass = hass
        self.coordinator = coordinator
        self._config = config
        self._name = sensor_description.name
        self.type = sensor_description.key
        self._host = config.data[CONF_HOST]
        self._unique_id = self._config.entry_id

    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added to hass."""
        await super().async_added_to_hass()
        if (sensor_data := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = sensor_data.native_value

    @property
    def device_info(self) -> dict:
        """Return device information about the mailbox."""
        return {
            "connections": {(DOMAIN, self._unique_id)},
            "name": mailbox_device_name(self._config.data),
            "manufacturer": "IMAP E-Mail",
            "sw_version": VERSION,
        }

    @property
    def unique_id(self) -> str:
        """Return a unique, Home Assistant friendly identifier for this entity."""
        return f"sensor_{self._host}_{self.type}_{self._unique_id}"

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        return self._name

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return getattr(self, "_attr_native_value", None)

        image = self.coordinator.data.get(ATTR_USPS_IMAGE)

        grid_image = self.coordinator.data.get(ATTR_GRID_IMAGE_NAME)

        path = (
            self.coordinator.data.get(ATTR_IMAGE_PATH)
            or self.coordinator.config.get(CONF_PATH)
            or default_image_path(
                self.hass,
                self.coordinator.config_entry or self.coordinator.config,
            )
        )

        the_path = None

        if self.type == "usps_mail_image_system_path" and image and path:
            _LOGGER.debug("Updating system image path to: %s", path)
            the_path = self.hass.config.path(path, image)
        elif self.type == "usps_mail_grid_image_path" and grid_image:
            _LOGGER.debug("Updating grid image path to: %s", path)
            the_path = self.hass.config.path(path, grid_image)
        elif self.type == "usps_mail_image_url" and image:
            the_path = self._build_image_url(image)

        if the_path is not None:
            self._full_path = the_path
            if len(the_path) > MAX_LENGTH_STATE_STATE:
                self._attr_native_value = image or the_path[:MAX_LENGTH_STATE_STATE]
            else:
                self._attr_native_value = the_path

        return getattr(self, "_attr_native_value", None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return device specific state attributes."""
        attr: dict[str, Any] = {}
        if self.type == "usps_mail_image_url":
            image = (
                self.coordinator.data.get(ATTR_USPS_IMAGE)
                if self.coordinator.data
                else None
            )
            if image and (image_url := self._build_image_url(image)):
                attr["image_url"] = image_url
        elif self.type in (
            "usps_mail_image_system_path",
            "usps_mail_grid_image_path",
        ):
            # Compute path from current coordinator data
            path = None
            if self.coordinator.data:
                path = self.coordinator.data.get(ATTR_IMAGE_PATH)
            if not path:
                path = self.coordinator.config.get(CONF_PATH) or default_image_path(
                    self.hass,
                    self.coordinator.config_entry or self.coordinator.config,
                )
            image_key = (
                ATTR_GRID_IMAGE_NAME
                if self.type == "usps_mail_grid_image_path"
                else ATTR_USPS_IMAGE
            )
            img = (
                self.coordinator.data.get(image_key) if self.coordinator.data else None
            )
            if path and img:
                full_path = self.hass.config.path(path, img)
                self._full_path = full_path
            else:
                full_path = getattr(self, "_full_path", None)

            if full_path:
                attr[ATTR_IMAGE_PATH] = full_path

        return attr

    def _build_image_url(self, image: str) -> str | None:
        """Construct the full image URL (signed or legacy)."""
        url = self._get_base_url()
        if not url:
            return None

        if self.coordinator.config.get(CONF_ALLOW_EXTERNAL):
            return f"{url.rstrip('/')}/local/mail_and_packages/{image}"

        path_to_sign = f"/api/mail_and_packages/image/{self._unique_id}/{image}"
        signed_path = async_sign_path(
            self.hass,
            path_to_sign,
            SIGNED_IMAGE_URL_TTL,
        )
        return f"{url.rstrip('/')}{signed_path}"

    def _get_base_url(self) -> str | None:
        """Return the best available base URL for building image links."""
        try:
            return get_url(self.hass, prefer_external=True)
        except NoURLAvailableError:
            _LOGGER.debug("No URL available for image link.")
            return None

    @property
    def should_poll(self) -> bool:
        """No need to poll. Coordinator notifies entity of updates."""
        return False


class SummarySensor(SensorEntity):
    """A total across every mailbox, counting shared tracking numbers once."""

    _attr_should_poll = False

    def __init__(
        self, config: ConfigEntry, sensor_description: SensorEntityDescription
    ) -> None:
        """Initialize the summary sensor."""
        self.entity_description = sensor_description
        self._config = config
        self.type = sensor_description.key
        self._attr_name = sensor_description.name
        self._attr_unique_id = f"summary_{self.type}_{config.entry_id}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"summary_{config.entry_id}")},
            "name": SUMMARY_DEVICE_NAME,
            "manufacturer": "Mail and Packages",
            "model": "Combined mailboxes",
            "sw_version": VERSION,
        }
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        """Recalculate now and whenever any mailbox refreshes."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_MAILBOX_UPDATED, self._async_recalculate
            )
        )
        self._async_recalculate()

    @callback
    def _async_recalculate(self) -> None:
        """Combine the latest data from all loaded mailboxes."""
        value, attributes = combine(self.type, loaded_mailbox_data(self.hass))
        self._attr_native_value = value
        self._attr_extra_state_attributes = attributes
        self._attr_available = value is not None
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()
