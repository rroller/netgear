"""Opt-in client presence, shared across all configured access points."""

from homeassistant.components.device_tracker.config_entry import ScannerEntity
from homeassistant.const import STATE_HOME
from homeassistant.helpers.restore_state import RestoreEntity

from .client_names import normalize_mac, useful_name
from .const import CONF_TRACKED_CLIENTS, CONF_DISCONNECT_GRACE, DEFAULT_DISCONNECT_GRACE
from .presence import async_get_presence


async def async_setup_entry(hass, entry, async_add_entities):
    macs = {normalize_mac(mac) for mac in entry.options.get(CONF_TRACKED_CLIENTS, [])}
    if not macs:
        return
    manager = async_get_presence(hass)
    entities = []
    for mac in sorted(macs):
        if manager.claim(
            mac,
            entry.entry_id,
            entry.options.get(CONF_DISCONNECT_GRACE, DEFAULT_DISCONNECT_GRACE),
        ):
            entities.append(NetgearClientTracker(manager, mac, entry.entry_id))
            entry.async_on_unload(lambda mac=mac: manager.release(mac, entry.entry_id))
    async_add_entities(entities)


class NetgearClientTracker(ScannerEntity, RestoreEntity):
    """A client has one MAC identity regardless of the AP it roams to."""

    _attr_should_poll = False
    _attr_entity_category = None

    def __init__(self, manager, mac, owner):
        self._manager = manager
        self._presence = manager.clients[mac]
        self._owner = owner
        self._attr_mac_address = mac

    @property
    def unique_id(self):
        return f"netgear_client_{self.mac_address}"

    @property
    def name(self):
        client = self._presence.client
        return (
            useful_name(client.hostname, self.mac_address) if client else ""
        ) or self.mac_address

    @property
    def entity_registry_enabled_default(self):
        # Selection is explicit; HA's usual automatically-discovered tracker
        # disabling rule would otherwise hide selected clients without devices.
        return True

    @property
    def available(self):
        return self._presence.available

    @property
    def is_connected(self):
        return self._presence.connected

    @property
    def hostname(self):
        return self._presence.client.hostname if self._presence.client else None

    @property
    def ip_address(self):
        return self._presence.client.ip_address if self._presence.client else None

    @property
    def extra_state_attributes(self):
        client = self._presence.client
        return {
            "access_point": self._presence.ap_name,
            "access_point_mac": self._presence.ap_mac,
            "ssid": client.ssid if client else None,
            "radio": client.radio if client else None,
            "last_seen": self._presence.last_seen,
            "last_known_connected": self._presence.connected,
            "pending_disconnect": self._presence.missing_since is not None,
        }

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        restored = await self.async_get_last_state()
        if (
            restored
            and (
                restored.state == STATE_HOME
                or restored.attributes.get("last_known_connected") is True
            )
            and not self._presence.connected
        ):
            self._presence.connected = True
            self._presence.last_seen = (
                self._presence.last_seen or restored.attributes.get("last_seen")
            )
            self._manager.refresh()
        self._presence.callbacks.add(self.async_write_ha_state)
        self.async_on_remove(
            lambda: self._presence.callbacks.discard(self.async_write_ha_state)
        )
