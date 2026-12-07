"""Sensor platform for netgear_wax."""
import logging
from typing import List

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.const import UnitOfTime, EntityCategory
from custom_components.netgear_wax import NetgearDataUpdateCoordinator

from .const import (
    DOMAIN, DEVICES_ICON, UPDATE_ICON, CHART_DONUT_ICON, ROUTER_NETWORK_ICON, LAN_ICON,
)
from .entity import NetgearBaseEntity

_LOGGER: logging.Logger = logging.getLogger(__package__)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_devices):
    """Setup sensor platform."""
    coordinator: NetgearDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    sensors: List[SensorEntity] = [
        NetgearTotalDevicesSensor(coordinator, entry, "Connected Clients"),
        NetgearAddressSensor(coordinator, entry, "IP"),
        NetgearMacSensor(coordinator, entry, "MAC"),
        NetgearUptimeSensor(coordinator, entry, "Uptime"),
    ]

    if coordinator.client.supports_firmware:
        sensors.insert(0, NetgearUpdateSensor(coordinator, entry, "Update"))

    stats = coordinator.get_stats()
    if stats is not None:
        for lan in ["wlan0", "wlan1", "wlan2"]:
            if lan in stats:
                sensors.append(NetgearWlanUtilizationSensor(coordinator, entry, f"{lan} util", lan))
        for lan in ["lan", "wlan0", "wlan1", "wlan2"]:
            if lan in stats:
                sensors.append(NetgearInterfaceTrafficSensor(coordinator, entry, f"{lan} traffic", lan))

    for interface in coordinator.client.interface_statistic_interfaces:
        for metric in ("tx_packets", "rx_packets", "tx_rate", "rx_rate"):
            sensors.append(NetgearInterfaceStatisticSensor(coordinator, entry, interface, metric))

    async_add_devices(sensors)


class NetgearSensor(NetgearBaseEntity, SensorEntity):
    """ netgear_wax sensor """

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str):
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SensorEntity.__init__(self)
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
        """Return the name of the sensor. Example: Cam14 Motion Alarm"""
        return self._name

    @property
    def device_class(self):
        """Return the class of this sensor"""
        return self._device_class


class NetgearUpdateSensor(NetgearSensor):
    """ Sensor to report when there's a firmware update available """

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)

    @property
    def state(self):
        self._attr_unit_of_measurement = "pending updates"
        available = self._coordinator.is_firmware_update_available()
        return None if available is None else int(available)

    @property
    def icon(self) -> str:
        return UPDATE_ICON


class NetgearTotalDevicesSensor(NetgearSensor):
    """ Sensor to report how many devices are connected """

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)
        self._coordinator = coordinator

    async def async_added_to_hass(self) -> None:
        """Attach initial client activity to this device's sensor entity."""
        await super().async_added_to_hass()
        self._coordinator.register_device_activity()

    @property
    def state(self):
        return self._coordinator.total_number_of_devices()

    @property
    def extra_state_attributes(self):
        """Expose the connected-client list for this access point.

        Each integration entry represents one AP, so this attribute directly
        answers which AP a client is currently associated with.
        """
        return {
            "clients_last_updated": self._coordinator.clients_last_updated,
            "clients_update_failed": self._coordinator.clients_update_failed,
            "connected_clients": [
                {
                    "mac_address": client.mac_address,
                    "ip_address": client.ip_address,
                    "hostname": client.hostname,
                    "ssid": client.ssid,
                    "radio": client.radio,
                    "operating_system": client.operating_system,
                    "mode": client.mode,
                    "vlan_id": client.vlan_id,
                    "username": client.username,
                }
                for client in self._coordinator.get_wireless_clients()
            ]
        }

    @property
    def icon(self) -> str:
        return DEVICES_ICON


class NetgearWlanUtilizationSensor(NetgearSensor):
    """Report WLAN utilization as a continuous percentage measurement."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str, lan: str):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)
        self._coordinator = coordinator
        self._lan = lan

    @property
    def native_value(self):
        stats = self._coordinator.get_stats()
        if self._lan in stats:
            return self._coordinator.get_stats().get(self._lan).utilization
        return 0

    @property
    def icon(self) -> str:
        return CHART_DONUT_ICON


class NetgearInterfaceTrafficSensor(NetgearSensor):
    """Report cumulative traffic without flooding Activity with counter updates."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "B"

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str, lan: str):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)
        self._coordinator = coordinator
        self._lan = lan
        self._device_class = SensorDeviceClass.DATA_SIZE

    @property
    def native_value(self):
        stats = self._coordinator.get_stats()
        if self._lan in stats:
            return self._coordinator.get_stats().get(self._lan).bytes_transferred
        # Missing data is not a counter reset.
        return None

    @property
    def icon(self) -> str:
        return ROUTER_NETWORK_ICON


class NetgearAddressSensor(NetgearSensor):
    """ Sensor to show the IP address of the device """

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)

    @property
    def state(self):
        return self._coordinator.get_ip_address()

    @property
    def icon(self) -> str:
        return LAN_ICON


class NetgearMacSensor(NetgearSensor):
    """ Sensor to show the IP address of the device """

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)

    @property
    def state(self):
        return self._coordinator.get_mac()

    @property
    def icon(self) -> str:
        return LAN_ICON


class NetgearInterfaceStatisticSensor(NetgearSensor):
    """WAC104 reports packet counters and byte rates, not byte totals."""

    def __init__(self, coordinator, entry, interface, metric):
        super().__init__(coordinator, entry, f"{interface} {metric.replace('_', ' ')}")
        self._interface = interface
        self._metric = metric
        rate = metric.endswith("_rate")
        self._device_class = SensorDeviceClass.DATA_RATE if rate else None
        self._attr_native_unit_of_measurement = "B/s" if rate else "packets"
        self._attr_state_class = SensorStateClass.MEASUREMENT if rate else SensorStateClass.TOTAL_INCREASING

    @property
    def native_value(self):
        stats = self._coordinator._state.interface_stats.get(self._interface)
        return getattr(stats, self._metric) if stats is not None else None


class NetgearUptimeSensor(NetgearSensor):
    """Elapsed system uptime from the AP, reset naturally on reboot."""

    _attr_entity_registry_enabled_default = True
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 1
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator, entry, sensor_type):
        super().__init__(coordinator, entry, sensor_type)
        self._device_class = SensorDeviceClass.DURATION

    @property
    def native_value(self):
        return self._coordinator._state.uptime_seconds
