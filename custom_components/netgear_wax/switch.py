"""Switch platform for netgear_wax."""

import logging
import time
import aiohttp
from homeassistant.exceptions import HomeAssistantError
from typing import List

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.components.switch import SwitchEntity
from custom_components.netgear_wax import NetgearDataUpdateCoordinator, Ssid

from .const import DOMAIN, CONNECTIVITY_DEVICE_CLASS, WIFI_ICON
from .entity import NetgearBaseEntity
from .wax_metrics import LED_NAMES

_LOGGER: logging.Logger = logging.getLogger(__package__)


LED_LABELS = {
    "power": "Power",
    "lan_1": "LAN",
    "wlan24": "2.4GHz WLAN",
    "wlan5": "5GHz WLAN",
}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_devices):
    """Setup switch platform."""
    coordinator: NetgearDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    switches: List[SwitchEntity] = []
    if coordinator.client.supports_ssid_control:
        added = set()
        slots = set()

        def new_switches():
            for ssid in coordinator.get_ssids():
                if ssid.ssid is None or ssid.ssid in added:
                    continue
                if ssid.ssid_index in slots:
                    continue
                added.add(ssid.ssid)
                slots.add(ssid.ssid_index)
                yield NetgearSsidBinarySwitch(coordinator, entry, ssid)

        switches.extend(new_switches())
        if getattr(coordinator, "disabled_profiles", None) is not None:
            # WBE710 firmware bug: scheduled-off SSIDs can be absent at
            # startup. Discover them when the AP lists them again, without
            # sending an enable command or creating a switch per radio.
            @callback
            def discover_returning_ssids():
                if coordinator.last_update_success and (
                    pending := list(new_switches())
                ):
                    async_add_devices(pending)

            entry.async_on_unload(
                coordinator.async_add_listener(discover_returning_ssids)
            )

    if getattr(coordinator.client, "supports_led_control", False):
        switches.extend(
            NetgearLedSwitch(coordinator, entry, led)
            for led in getattr(coordinator.client, "led_names", LED_NAMES)
        )

    if getattr(coordinator.client, "supports_guest_control", False):
        switches.extend(
            NetgearGuestSwitch(coordinator, entry, band)
            for band in coordinator.client.guest_bands
        )

    if getattr(coordinator.client, "supports_client_access", False):
        switches.extend(
            NetgearAccessControlSwitch(coordinator, entry, network)
            for network in ("main", "guest")
        )

    if switches:
        async_add_devices(switches)


class NetgearLedSwitch(NetgearBaseEntity, SwitchEntity):
    """One status LED of the access point; on means the LED is lit.

    Disabled by default: the LED states are only read from the AP once a switch is enabled.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:led-on"

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, led: str
    ):
        """Create the switch for one named LED of this access point."""
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SwitchEntity.__init__(self)
        self._led = led
        self._attr_name = (
            f"{coordinator.get_device_name()} {LED_LABELS.get(led) or led.title()} LED"
        )

    @property
    def unique_id(self):
        """Return a unique ID for this LED of this access point."""
        return f"{self._coordinator.get_mac()}_led_{self._led}"

    @property
    def assumed_state(self):
        """Some devices cannot report their LED; the last command is then all that is known."""
        return getattr(self._coordinator.client, "leds_assumed", False)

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
            raise HomeAssistantError(
                "LED change could not be confirmed; check the access point before retrying"
            ) from error
        self.async_write_ha_state()


class NetgearGuestSwitch(NetgearBaseEntity, SwitchEntity):
    """The guest Wi-Fi of one band of an extender. Changing it re-saves the guest settings and takes a moment.

    Disabled by default. It refuses to switch on a guest network that has no WPA2/WPA3 security.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:wifi-star"

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, band: str
    ):
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SwitchEntity.__init__(self)
        self._band = band
        self._attr_name = f"{coordinator.get_device_name()} {band} guest Wi-Fi"

    @property
    def unique_id(self):
        return f"{self._coordinator.get_mac()}_guest_wifi_{self._band}"

    @property
    def is_on(self):
        metrics = getattr(self._coordinator.client, "metrics", None) or {}
        value = ((metrics.get("radios") or {}).get(self._band) or {}).get(
            "guest_enabled"
        )
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs):  # pylint: disable=unused-argument
        await self._set(True)

    async def async_turn_off(self, **kwargs):  # pylint: disable=unused-argument
        await self._set(False)

    async def _set(self, on: bool):
        try:
            async with self._coordinator._update_lock:
                await self._coordinator.client.async_set_guest(self._band, on)
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError(f"Guest network change failed: {error}") from error
        self.async_write_ha_state()
        # Let the guest binary sensors catch up now instead of at the next regular refresh.
        await self._coordinator.async_request_refresh()


class NetgearAccessControlSwitch(NetgearBaseEntity, SwitchEntity):
    """The extender's access control (block list) of the main or the guest network.

    The extender keeps a deny list: switching access control on blocks nobody by itself, only the clients put
    on the list (see the set_client_access service). Disabled by default. The list is re-sent unchanged.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:shield-account"

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, network: str
    ):
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SwitchEntity.__init__(self)
        self._network = network
        label = "access control" if network == "main" else "guest access control"
        self._attr_name = f"{coordinator.get_device_name()} {label}"

    @property
    def unique_id(self):
        return f"{self._coordinator.get_mac()}_access_control_{self._network}"

    @property
    def is_on(self):
        metrics = getattr(self._coordinator.client, "metrics", None) or {}
        value = (metrics.get("access_control") or {}).get(self._network)
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs):  # pylint: disable=unused-argument
        await self._set(True)

    async def async_turn_off(self, **kwargs):  # pylint: disable=unused-argument
        await self._set(False)

    async def _set(self, on: bool):
        try:
            async with self._coordinator._update_lock:
                await self._coordinator.client.async_set_access_control(
                    self._network, on
                )
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError(
                f"Access control change failed: {error}"
            ) from error
        self.async_write_ha_state()
        await self._coordinator.async_request_refresh()


class NetgearSsidBinarySwitch(NetgearBaseEntity, SwitchEntity):
    """netgear_wax SSID switch class. Used to enable or disable Wi-Fi SSIDs"""

    def __init__(
        self, coordinator: NetgearDataUpdateCoordinator, config_entry, ssid: Ssid
    ):
        NetgearBaseEntity.__init__(self, coordinator, config_entry)
        SwitchEntity.__init__(self)

        self._coordinator = coordinator
        self._device_class = CONNECTIVITY_DEVICE_CLASS
        self._ssid_id = ssid.ssid_id
        self._ssid_name = ssid.ssid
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
                profiles = getattr(self._coordinator, "disabled_profiles", None)
                if profiles is not None:
                    # The WBE710 firmware hides disabled SSIDs. Use the saved
                    # identity and do not leave an optimistic state after verification.
                    await profiles.change(
                        self._coordinator.client,
                        self._ssid_id,
                        self._ssid_name,
                        enabled,
                    )
                    self._last_flipped_time = 0
                else:
                    await self._coordinator.client.async_enable_ssid(ssids, enabled)
            await self._coordinator.async_refresh()
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            self._last_flipped_time = 0
            raise HomeAssistantError(
                "Wireless change could not be confirmed; check the AP before retrying"
            ) from error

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
        """Return true if the ssid is enabled"""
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
