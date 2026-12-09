"""Switch platform for netgear_wax."""
import logging
import time
import aiohttp
from homeassistant.exceptions import HomeAssistantError
from typing import List

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.components.switch import SwitchEntity
from custom_components.netgear_wax import NetgearDataUpdateCoordinator, Ssid

from .const import DOMAIN, CONNECTIVITY_DEVICE_CLASS, WIFI_ICON
from .entity import NetgearBaseEntity
from .wax_metrics import LED_NAMES

_LOGGER: logging.Logger = logging.getLogger(__package__)


LED_LABELS = {"power": "Power", "lan_1": "LAN", "wlan24": "2.4GHz WLAN", "wlan5": "5GHz WLAN"}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_devices):
    """Setup switch platform."""
    coordinator: NetgearDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    switches: List[SwitchEntity] = []
    if coordinator.client.supports_ssid_control:
        added = set()
        for ssid in coordinator.get_ssids():
            if ssid.ssid is not None and ssid.ssid not in added:
                added.add(ssid.ssid)
                switches.append(NetgearSsidBinarySwitch(coordinator, entry, ssid))

    if getattr(coordinator.client, "supports_led_control", False):
        switches.extend(NetgearLedSwitch(coordinator, entry, led) for led in LED_NAMES)

    if switches:
        async_add_devices(switches)


class NetgearLedSwitch(NetgearBaseEntity, SwitchEntity):
    """One status LED of the access point; on means the LED is lit.

    Disabled by default: the LED states are only read from the AP once a switch is enabled.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:led-on"

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, led: str):
        """Create the switch for one named LED of this access point."""
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SwitchEntity.__init__(self)
        self._led = led
        self._attr_name = f"{coordinator.get_device_name()} {LED_LABELS[led]} LED"

    @property
    def unique_id(self):
        """Return a unique ID for this LED of this access point."""
        return f"{self._coordinator.get_mac()}_led_{self._led}"

    @property
    def is_on(self):
        """Return whether the LED is lit, or None until the AP has been read."""
        return (getattr(self._coordinator.client, "leds", None) or {}).get(self._led)

    async def async_added_to_hass(self) -> None:
        """Start reading the LED states while this switch is enabled."""
        await super().async_added_to_hass()
        client = self._coordinator.client
        client.track_leds()
        self.async_on_remove(client.untrack_leds)
        await self._coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs):  # pylint: disable=unused-argument
        """Light the LED."""
        await self._set(True)

    async def async_turn_off(self, **kwargs):  # pylint: disable=unused-argument
        """Turn the LED off."""
        await self._set(False)

    async def _set(self, on: bool):
        """Change the LED, serialized with refreshes; the client confirms it from the AP."""
        try:
            async with self._coordinator._update_lock:
                await self._coordinator.client.async_set_led(self._led, on)
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError("LED change could not be confirmed; check the access point before retrying") from error
        self.async_write_ha_state()


class NetgearSsidBinarySwitch(NetgearBaseEntity, SwitchEntity):
    """netgear_wax SSID switch class. Used to enable or disable Wi-Fi SSIDs"""

    def __init__(self, coordinator: NetgearDataUpdateCoordinator, config_entry, ssid: Ssid):
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SwitchEntity.__init__(self)

        self._coordinator = coordinator
        self._device_class = CONNECTIVITY_DEVICE_CLASS
        self._ssid_id = ssid.ssid_id
        self._name = f"{coordinator.get_device_name()} {ssid.ssid}"
        self._unique_id = f"{coordinator.get_mac()}_{ssid.ssid_index}"
        self._last_flipped_time: int = 0
        self._last_flipped_state: bool = False

    async def async_turn_on(self, **kwargs):  # pylint: disable=unused-argument
        """Turn on the ssid"""
        self._last_flipped_time = time.time()
        self._last_flipped_state = True
        await self.work_on(True)

    async def async_turn_off(self, **kwargs):  # pylint: disable=unused-argument
        """Turn off the ssid"""
        self._last_flipped_time = time.time()
        self._last_flipped_state = False
        await self.work_on(False)

    async def work_on(self, enabled: bool):
        ssids = self._coordinator.get_ssids_by_ssid_id(self._ssid_id)
        try:
            async with self._coordinator._update_lock:
                await self._coordinator.client.async_enable_ssid(ssids, enabled)
            await self._coordinator.async_refresh()
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            self._last_flipped_time = 0
            raise HomeAssistantError("Wireless change could not be confirmed; check the AP before retrying") from error


    @property
    def name(self):
        """Return the name of the switch"""
        return self._name

    @property
    def unique_id(self):
        """
        A unique identifier for this entity. Needs to be unique within a platform (ie light.hue). Should not be
        configurable by the user or be changeable see
        https://developers.home-assistant.io/docs/entity_registry_index/#unique-id-requirements
        """
        return self._unique_id

    @property
    def is_on(self):
        """ Return true if the ssid is enabled """
        ssids = self._coordinator.get_ssids_by_ssid_id(self._ssid_id)

        # The API to enable or disable an ssid is very slow. It can take 20 seconds to complete.
        # During that time the switch in the UI might jump back to the oposite state. So for for the
        # time below, we'll just assume the state we attempted to put it in to avoid a weird UI issue
        if time.time() - self._last_flipped_time <= 30:
            _LOGGER.debug("Returning assumed state %s", self._last_flipped_state)
            return self._last_flipped_state

        if len(ssids) > 0:
            return ssids[0].enabled
        return False

    @property
    def icon(self):
        """Return the icon of this switch."""
        return WIFI_ICON
