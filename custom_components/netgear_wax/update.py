"""Report access point firmware through Home Assistant's update platform."""

import asyncio

import aiohttp
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .entity import NetgearBaseEntity


async def async_setup_entry(hass, entry, async_add_entities):
    """Add the firmware update entity using the existing coordinator."""
    if not hass.data[DOMAIN][entry.entry_id].client.supports_firmware:
        return
    async_add_entities(
        [NetgearFirmwareUpdate(hass.data[DOMAIN][entry.entry_id], entry)]
    )


class NetgearFirmwareUpdate(NetgearBaseEntity, UpdateEntity):
    """Expose and install the firmware advertised by the access point."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.INSTALL
    _attr_release_summary = (
        "Installs the latest firmware advertised by the access point. "
        "The AP will restart and connected clients will temporarily disconnect."
    )

    def __init__(self, coordinator, entry):
        """Initialize firmware metadata and a stable entity identity."""
        super().__init__(coordinator, entry)
        self._attr_name = f"{coordinator.get_device_name()} Firmware"
        self._install_task = None

    async def async_added_to_hass(self):
        """Cancel local monitoring if the entity is unloaded during an upgrade."""
        await super().async_added_to_hass()
        self.async_on_remove(self._async_cancel_install)

    @callback
    def _async_cancel_install(self):
        """Stop monitoring; the access point's upgrade itself cannot be undone."""
        if self._install_task is not None:
            self._install_task.cancel()

    async def async_install(self, version, backup, **kwargs):
        """Install the AP's latest advertised firmware through its local API."""
        if version is not None or backup:
            raise HomeAssistantError(
                "Specific firmware versions and backups are not supported"
            )
        if self._install_task is not None:
            raise HomeAssistantError("A firmware installation is already in progress")
        if (
            not self._coordinator.is_firmware_update_available()
            or not self.latest_version
        ):
            raise HomeAssistantError(
                "No available firmware version is known; refresh first"
            )
        self._install_task = asyncio.current_task()
        try:
            await self._coordinator.client.async_install_firmware(self.latest_version)
            await self._coordinator.async_refresh()
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError(
                f"Firmware installation could not be confirmed: {error}. "
                "Check the AP web interface before retrying"
            ) from error
        finally:
            self._install_task = None

    @property
    def unique_id(self):
        """Return a stable identity distinct from the legacy update sensor."""
        return f"{self._coordinator.get_mac()}_firmware"

    @property
    def installed_version(self):
        """Return the installed version in the same format as the latest one."""
        version = self._coordinator.get_firmware_version()
        return version.strip().lstrip("Vv") or None

    @property
    def latest_version(self):
        """Report the AP's advertised version, or installed when up to date."""
        available = self._coordinator.is_firmware_update_available()
        if available is False:
            return self.installed_version
        if available is True:
            version = self._coordinator.get_latest_firmware_version()
            if version:
                return version.strip().lstrip("Vv")
        return None

    @property
    def release_url(self):
        """Link to the device web interface for firmware installation."""
        return f"https://{self._coordinator.get_ip_address()}"
