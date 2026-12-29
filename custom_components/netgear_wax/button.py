"""Access point maintenance buttons."""

import aiohttp
from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .entity import NetgearBaseEntity


async def async_setup_entry(hass, entry, async_add_entities):
    """Add one restart button per access point."""
    if not hass.data[DOMAIN][entry.entry_id].client.supports_reboot:
        return
    async_add_entities([NetgearRebootButton(hass.data[DOMAIN][entry.entry_id], entry)])


class NetgearRebootButton(NetgearBaseEntity, ButtonEntity):
    """Request a restart of the access point, disconnecting its clients."""

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_name = f"{coordinator.get_device_name()} Reboot"
        self._pressing = False

    @property
    def unique_id(self):
        return f"{self._coordinator.get_mac()}_reboot"

    @property
    def entity_registry_enabled_default(self):
        """Start disabled where the client asks for it, since a restart disconnects every client."""
        return getattr(self._coordinator.client, "reboot_enabled_by_default", True)

    async def async_press(self):
        """Send a single command, serialized with AP refreshes."""
        if self._pressing:
            raise HomeAssistantError("A reboot request is already in progress")
        self._pressing = True
        try:
            async with self._coordinator._update_lock:
                if self._coordinator.client.firmware_install_in_progress:
                    raise HomeAssistantError(
                        "Cannot reboot during firmware installation"
                    )
                await self._coordinator.client.async_reboot()
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError(
                "Reboot could not be confirmed. Check the access point before retrying"
            ) from error
        finally:
            self._pressing = False
