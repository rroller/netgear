"""Netgear API Client."""

import abc
from dataclasses import dataclass, field
from typing import List, Dict, Optional


@dataclass(unsafe_hash=True)
class Ssid:
    ssid_id = ""
    ssid: str = ""
    vap: str = ""
    wlan_id: str = ""
    enabled: bool = False
    ssid_index: int = 0


@dataclass(unsafe_hash=True)
class Stat:
    utilization: int
    bytes_transferred: int


@dataclass(frozen=True)
class WirelessClient:
    """A wireless client associated with an access point."""

    mac_address: str
    ip_address: str
    hostname: str
    ssid: str
    radio: str
    operating_system: str
    mode: str
    vlan_id: str = ""
    username: str = ""


@dataclass(frozen=True)
class InterfaceStatistics:
    """Packet counters and instantaneous byte rates, not cumulative byte totals."""

    tx_packets: int
    rx_packets: int
    tx_rate: float
    rx_rate: float


@dataclass(unsafe_hash=True)
class DeviceState:
    ssid: str = ""
    serial_number: str = ""
    mac_address: str = ""
    firmware_version: str = ""
    firmware_update_available: bool | None = None
    firmware_latest_version: str | None = None
    device_name: str = ""
    model: str = ""
    total_number_of_devices: int = 0
    # Key is: wlan0, wlan1, etc
    stats: Dict[str, Stat] = None
    uptime_seconds: float | None = None
    interface_stats: dict[str, InterfaceStatistics] = field(default_factory=dict)


class NetgearAuthenticationError(ValueError):
    """The AP explicitly rejected authentication, not a connectivity failure."""


class NetgearClient(abc.ABC):
    """NetgearWaxClient is the client for accessing Netgear WAX access points"""

    interface_statistic_interfaces = ()
    supports_firmware = True
    supports_reboot = True
    supports_ssid_control = True

    def __init__(self) -> None:
        pass

    @abc.abstractmethod
    async def async_login(self):
        pass

    @abc.abstractmethod
    async def async_logout(self):
        pass

    @abc.abstractmethod
    async def async_get_state(
        self, check_firmware: Optional[bool] = False
    ) -> DeviceState:
        pass

    @abc.abstractmethod
    async def async_get_ssids(self) -> List[Ssid]:
        pass

    @abc.abstractmethod
    async def async_get_wireless_clients(
        self, radios: List[str]
    ) -> List[WirelessClient]:
        """Return the clients associated with the supplied wireless radios."""
        pass

    @abc.abstractmethod
    async def async_enable_ssid(self, ssids: List[Ssid], enable: bool):
        """async_enable_ssid will turn an ssid on or off"""
        pass

    @abc.abstractmethod
    async def check_for_firmware_updates(self):
        """check_for_firmware_updates tells the device to check for firmware updates"""
        pass

    @property
    def firmware_install_in_progress(self) -> bool:
        """Return whether a firmware install is being monitored."""
        return False

    async def async_reboot(self):
        """Request a reboot without waiting for the AP to return."""
        raise NotImplementedError

    async def async_install_firmware(self, expected_version: str):
        """Install the device-advertised firmware and wait for its return."""
        raise NotImplementedError
