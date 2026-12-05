"""Report access point firmware through Home Assistant's update platform."""

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature

from .const import DOMAIN
from .entity import NetgearBaseEntity


async def async_setup_entry(hass, entry, async_add_entities):
    """Add the firmware update entity using the existing coordinator."""
    async_add_entities([NetgearFirmwareUpdate(hass.data[DOMAIN][entry.entry_id], entry)])


class NetgearFirmwareUpdate(NetgearBaseEntity, UpdateEntity):
    """Expose firmware availability without installing firmware from HA."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature(0)

    def __init__(self, coordinator, entry):
        """Initialize firmware metadata and a stable entity identity."""
        super().__init__(coordinator, entry)
        self._attr_name = f"{coordinator.get_device_name()} Firmware"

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
