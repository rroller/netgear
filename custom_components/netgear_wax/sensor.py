"""Sensor platform for netgear_wax."""

import logging
from typing import List

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfTime,
    EntityCategory,
)
from custom_components.netgear_wax import NetgearDataUpdateCoordinator

from .const import (
    DOMAIN,
    DEVICES_ICON,
    UPDATE_ICON,
    CHART_DONUT_ICON,
    ROUTER_NETWORK_ICON,
    LAN_ICON,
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
    ]
    # Devices that cannot report uptime would only get a permanently unknown sensor.
    if getattr(coordinator.client, "supports_uptime", True):
        sensors.append(NetgearUptimeSensor(coordinator, entry, "Uptime"))

    if coordinator.client.supports_firmware:
        sensors.insert(0, NetgearUpdateSensor(coordinator, entry, "Update"))

    if getattr(coordinator.client, "supports_metrics", False):
        sensors.extend(_metric_sensors(coordinator, entry))

    if getattr(coordinator.client, "supports_extender_metrics", False):
        sensors.extend(_extender_sensors(coordinator, entry))

    stats = coordinator.get_stats()
    if stats is not None:
        for lan in ["wlan0", "wlan1", "wlan2"]:
            if lan in stats:
                sensors.append(
                    NetgearWlanUtilizationSensor(coordinator, entry, f"{lan} util", lan)
                )
        for lan in ["lan", "wlan0", "wlan1", "wlan2"]:
            if lan in stats:
                sensors.append(
                    NetgearInterfaceTrafficSensor(
                        coordinator, entry, f"{lan} traffic", lan
                    )
                )

    for interface in coordinator.client.interface_statistic_interfaces:
        for metric in ("tx_packets", "rx_packets", "tx_rate", "rx_rate"):
            sensors.append(
                NetgearInterfaceStatisticSensor(coordinator, entry, interface, metric)
            )

    async_add_devices(sensors)


def _metric_sensors(coordinator, entry) -> List[SensorEntity]:
    """Diagnostic sensors fed by the client's cached read-only metrics."""
    memory = lambda key: (lambda m: (m.get("memory") or {}).get(key))
    radio = lambda band, key: (lambda m: (m.get("radios", {}).get(band) or {}).get(key))
    sensors: List[SensorEntity] = [
        NetgearMetricSensor(
            coordinator,
            entry,
            "Memory free",
            memory("free_kb"),
            unit=UnitOfInformation.KILOBYTES,
            device_class=SensorDeviceClass.DATA_SIZE,
            icon="mdi:memory",
            precision=0,
            suggested_unit=UnitOfInformation.MEGABYTES,
        ),
        NetgearMetricSensor(
            coordinator,
            entry,
            "Memory used",
            memory("used_percent"),
            unit=PERCENTAGE,
            icon="mdi:memory",
            precision=1,
        ),
        NetgearMetricSensor(
            coordinator,
            entry,
            "CPU load",
            lambda m: m.get("cpu"),
            unit=PERCENTAGE,
            icon="mdi:cpu-64-bit",
            precision=0,
        ),
        NetgearClientSignalSensor(coordinator, entry, "Client signal"),
    ]
    for band in ("2.4GHz", "5GHz"):
        sensors.extend(
            [
                NetgearMetricSensor(
                    coordinator,
                    entry,
                    f"{band} channel",
                    radio(band, "channel"),
                    state_class=None,
                    icon="mdi:wifi-cog",
                ),
                NetgearMetricSensor(
                    coordinator,
                    entry,
                    f"{band} noise",
                    radio(band, "noise"),
                    unit="dBm",
                    device_class=SensorDeviceClass.SIGNAL_STRENGTH,
                    icon="mdi:waveform",
                    precision=0,
                ),
                NetgearMetricSensor(
                    coordinator,
                    entry,
                    f"{band} tx power",
                    radio(band, "tx_power"),
                    unit="dBm",
                    icon="mdi:signal-variant",
                    precision=0,
                ),
                NetgearMetricSensor(
                    coordinator,
                    entry,
                    f"{band} clients",
                    radio(band, "clients"),
                    icon="mdi:devices",
                ),
                NetgearMetricSensor(
                    coordinator,
                    entry,
                    f"{band} bandwidth",
                    radio(band, "bandwidth_mhz"),
                    unit="MHz",
                    state_class=None,
                    icon="mdi:arrow-expand-horizontal",
                ),
                NetgearMetricSensor(
                    coordinator,
                    entry,
                    f"{band} wifi mode",
                    radio(band, "wifi_mode"),
                    state_class=None,
                    icon="mdi:wifi-star",
                ),
            ]
        )
    sensors.extend(_traffic_sensors(coordinator, entry))
    sensors.extend(_network_sensors(coordinator, entry))
    return sensors


def _extender_sensors(coordinator, entry) -> List[SensorEntity]:
    """Per-band uplink and client readings of a range extender."""
    radio = lambda band, key: (lambda m: (m.get("radios", {}).get(band) or {}).get(key))
    sensors: List[SensorEntity] = []
    for band in ("2.4GHz", "5GHz"):
        sensors.extend(
            [
                NetgearExtenderSensor(
                    coordinator,
                    entry,
                    f"{band} uplink rate",
                    radio(band, "uplink_rate"),
                    unit=UnitOfDataRate.MEGABITS_PER_SECOND,
                    device_class=SensorDeviceClass.DATA_RATE,
                    icon="mdi:speedometer",
                    precision=0,
                ),
                NetgearExtenderSensor(
                    coordinator,
                    entry,
                    f"{band} uplink channel",
                    radio(band, "uplink_channel"),
                    state_class=None,
                    icon="mdi:wifi-cog",
                ),
                NetgearExtenderSensor(
                    coordinator,
                    entry,
                    f"{band} clients",
                    radio(band, "clients"),
                    icon="mdi:devices",
                ),
                NetgearExtenderSensor(
                    coordinator,
                    entry,
                    f"{band} network name",
                    radio(band, "ssid"),
                    state_class=None,
                    icon="mdi:wifi",
                ),
                NetgearExtenderSensor(
                    coordinator,
                    entry,
                    f"{band} guest network name",
                    radio(band, "guest_ssid"),
                    state_class=None,
                    icon="mdi:wifi-star",
                ),
                NetgearExtenderSensor(
                    coordinator,
                    entry,
                    f"{band} security",
                    radio(band, "security"),
                    state_class=None,
                    icon="mdi:wifi-lock",
                ),
            ]
        )
    sensors.append(
        NetgearExtenderClientSignalSensor(coordinator, entry, "Client signal")
    )
    return sensors


def _traffic_sensor(coordinator, entry, name, getter, direction, suffix=None):
    """Build a running byte total sensor (the client unwraps the AP's 32-bit counters)."""
    return NetgearMetricSensor(
        coordinator,
        entry,
        name,
        getter,
        unit=UnitOfInformation.BYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:download-network" if direction == "rx" else "mdi:upload-network",
        precision=2,
        suggested_unit=UnitOfInformation.GIGABYTES,
        unique_suffix=suffix,
    )


def _traffic_sensors(coordinator, entry) -> list[SensorEntity]:
    wired = lambda direction: (
        lambda m: ((m.get("traffic") or {}).get("eth0") or {}).get(direction)
    )
    return [
        _traffic_sensor(coordinator, entry, "LAN received", wired("rx"), "rx"),
        _traffic_sensor(coordinator, entry, "LAN sent", wired("tx"), "tx"),
    ]


def _network_sensors(coordinator, entry) -> list[SensorEntity]:
    """Per-SSID sensors for the networks that are active when the entry is set up."""
    networks = (getattr(coordinator.client, "metrics", None) or {}).get(
        "networks"
    ) or {}
    field = lambda slot, key: (
        lambda m: ((m.get("networks") or {}).get(slot) or {}).get(key)
    )

    def traffic(slot, direction):
        def getter(m):
            ifname = ((m.get("networks") or {}).get(slot) or {}).get("ifname")
            return ((m.get("traffic") or {}).get(ifname) or {}).get(direction)

        return getter

    sensors: list[SensorEntity] = []
    for slot, network in sorted(networks.items()):
        label = f"{network['ssid']} {network['band']}"
        sensors.append(
            NetgearMetricSensor(
                coordinator,
                entry,
                f"{label} clients",
                field(slot, "clients"),
                icon="mdi:devices",
                unique_suffix=f"{slot}_clients",
            )
        )
        sensors.append(
            _traffic_sensor(
                coordinator,
                entry,
                f"{label} received",
                traffic(slot, "rx"),
                "rx",
                f"{slot}_rx",
            )
        )
        sensors.append(
            _traffic_sensor(
                coordinator,
                entry,
                f"{label} sent",
                traffic(slot, "tx"),
                "tx",
                f"{slot}_tx",
            )
        )
    return sensors


class NetgearSensor(NetgearBaseEntity, SensorEntity):
    """netgear_wax sensor"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str
    ):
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
    """Sensor to report when there's a firmware update available"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str
    ):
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
    """Sensor to report how many devices are connected"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str
    ):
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
            ],
        }

    @property
    def icon(self) -> str:
        return DEVICES_ICON


class NetgearWlanUtilizationSensor(NetgearSensor):
    """Report WLAN utilization as a continuous percentage measurement."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"

    def __init__(
        self,
        coordinator: NetgearDataUpdateCoordinator,
        config_entry,
        sensor_type: str,
        lan: str,
    ):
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

    def __init__(
        self,
        coordinator: NetgearDataUpdateCoordinator,
        config_entry,
        sensor_type: str,
        lan: str,
    ):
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
    """Sensor to show the IP address of the device"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str
    ):
        NetgearSensor.__init__(self, coordinator, config_entry, sensor_type)

    @property
    def state(self):
        return self._coordinator.get_ip_address()

    @property
    def icon(self) -> str:
        return LAN_ICON


class NetgearMacSensor(NetgearSensor):
    """Sensor to show the IP address of the device"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, sensor_type: str
    ):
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
        self._attr_state_class = (
            SensorStateClass.MEASUREMENT if rate else SensorStateClass.TOTAL_INCREASING
        )

    @property
    def native_value(self):
        stats = self._coordinator._state.interface_stats.get(self._interface)
        return getattr(stats, self._metric) if stats is not None else None


class NetgearMetricSensor(NetgearSensor):
    """Generic diagnostic sensor reading one value from the client's cached metrics."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator,
        entry,
        sensor_type,
        getter,
        unit=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        icon=None,
        precision=None,
        suggested_unit=None,
        unique_suffix=None,
    ):
        super().__init__(coordinator, entry, sensor_type)
        if unique_suffix:
            # Stable across SSID renames, unlike an ID built from the display name.
            self._unique_id = f"{coordinator.get_mac()}_{unique_suffix}"
        self._getter = getter
        self._device_class = device_class
        self._attr_native_unit_of_measurement = unit
        self._attr_state_class = state_class
        if icon:
            self._attr_icon = icon
        if precision is not None:
            self._attr_suggested_display_precision = precision
        if suggested_unit:
            self._attr_suggested_unit_of_measurement = suggested_unit

    @property
    def native_value(self):
        metrics = getattr(self._coordinator.client, "metrics", None) or {}
        try:
            return self._getter(metrics)
        except (KeyError, TypeError, AttributeError):
            return None


class NetgearExtenderSensor(NetgearMetricSensor):
    """Extra extender readings; like every new entity they are off until the user enables them."""

    _attr_entity_registry_enabled_default = False


class NetgearClientSignalSensor(NetgearSensor):
    """Average client RSSI; per-client link details are live-only attributes.

    The attribute changes every poll, so it is excluded from the recorder to keep
    the database small.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "dBm"
    _attr_icon = "mdi:wifi-strength-3"
    _unrecorded_attributes = frozenset({"clients"})

    def __init__(self, coordinator, entry, sensor_type):
        super().__init__(coordinator, entry, sensor_type)
        self._device_class = SensorDeviceClass.SIGNAL_STRENGTH

    def _clients(self):
        metrics = getattr(self._coordinator.client, "metrics", None) or {}
        return metrics.get("clients") or {}

    @property
    def native_value(self):
        values = [
            c["rssi"] for c in self._clients().values() if c.get("rssi") is not None
        ]
        return round(sum(values) / len(values)) if values else None

    @property
    def extra_state_attributes(self):
        clients = self._clients()
        names = {
            c.mac_address.lower(): c.hostname
            for c in self._coordinator.get_wireless_clients()
        }
        values = {
            mac: c["rssi"] for mac, c in clients.items() if c.get("rssi") is not None
        }
        weakest = min(values, key=values.get) if values else None
        return {
            "weakest_dbm": values.get(weakest) if weakest else None,
            "weakest_client": (names.get(weakest) or weakest) if weakest else None,
            "clients": {
                mac: {**c, "hostname": names.get(mac, "")} for mac, c in clients.items()
            },
        }


class NetgearExtenderClientSignalSensor(NetgearClientSignalSensor):
    """The same client signal reading for a range extender, off until enabled like its other extra readings."""

    _attr_entity_registry_enabled_default = False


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
