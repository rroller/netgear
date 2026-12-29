"""Binary sensor platform for netgear_wax."""

import logging
from typing import List

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant

from . import NetgearDataUpdateCoordinator
from .const import (
    DOMAIN,
)
from .entity import NetgearBaseEntity

_LOGGER: logging.Logger = logging.getLogger(__package__)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_devices):
    """Setup binary_sensor platform."""
    coordinator: NetgearDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    sensors: List[BinarySensorEntity] = []

    if getattr(coordinator.client, "supports_extender_metrics", False):
        radio = lambda band, key: (
            lambda m: (m.get("radios", {}).get(band) or {}).get(key)
        )
        for band in ("2.4GHz", "5GHz"):
            sensors.extend(
                [
                    NetgearExtenderBinarySensor(
                        coordinator,
                        entry,
                        f"{band} uplink",
                        radio(band, "uplink_connected"),
                        BinarySensorDeviceClass.CONNECTIVITY,
                    ),
                    NetgearExtenderBinarySensor(
                        coordinator,
                        entry,
                        f"{band} wifi",
                        radio(band, "broadcasting"),
                        None,
                    ),
                    NetgearExtenderBinarySensor(
                        coordinator,
                        entry,
                        f"{band} guest network",
                        radio(band, "guest_enabled"),
                        None,
                    ),
                ]
            )
        access = lambda who: (lambda m: (m.get("access_control") or {}).get(who))
        sensors.extend(
            [
                NetgearExtenderBinarySensor(
                    coordinator, entry, "Access control", access("main"), None
                ),
                NetgearExtenderBinarySensor(
                    coordinator, entry, "Guest access control", access("guest"), None
                ),
            ]
        )

    async_add_devices(sensors)


class NetgearBinarySensor(NetgearBaseEntity, BinarySensorEntity):
    """netgear_wax binary_sensor"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str
    ):
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        BinarySensorEntity.__init__(self)
        self._coordinator = coordinator
        self._device_class = None
        self._name = f"{coordinator.get_device_name()} {sensor_type}"
        self._unique_id = f"{coordinator.get_mac()}_{sensor_type}"

    @property
    def unique_id(self):
        """Return the entity unique ID."""
        return self._unique_id

    @property
    def name(self):
        """Return the name of the binary_sensor"""
        return self._name

    @property
    def device_class(self):
        """Return the class of this binary_sensor, Example: motion"""
        return self._device_class

    @property
    def is_on(self):
        return False


class NetgearExtenderBinarySensor(NetgearBinarySensor):
    """A yes/no reading from the extender's cached status; like every new entity it starts disabled."""

    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, config_entry, sensor_type, getter, device_class):
        super().__init__(coordinator, config_entry, sensor_type)
        self._getter = getter
        self._device_class = device_class

    @property
    def is_on(self):
        metrics = getattr(self._coordinator.client, "metrics", None) or {}
        try:
            value = self._getter(metrics)
        except (KeyError, TypeError, AttributeError):
            return None
        return value if isinstance(value, bool) else None
