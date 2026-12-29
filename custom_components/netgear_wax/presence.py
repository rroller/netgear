"""Combine fresh wireless-client snapshots across access points."""

from dataclasses import dataclass, field
import time

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.core import callback
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later

from .client_names import normalize_mac
from .const import DATA_PRESENCE, DOMAIN


@dataclass
class Source:
    clients: dict
    updated: float
    expires: float
    last_seen: str | None
    name: str
    mac: str
    reliable: bool


@dataclass
class Presence:
    owner: str
    grace: int
    connected: bool = False
    available: bool = False
    missing_since: float | None = None
    client: object | None = None
    ap_name: str | None = None
    ap_mac: str | None = None
    last_seen: str | None = None
    seen_at: float = -1
    callbacks: set = field(default_factory=set)


class ClientPresence:
    """One shared view and one timer for explicitly selected clients."""

    def __init__(self, hass, clock=None):
        self.hass = hass
        self._clock = clock or time.monotonic
        self.sources = {}
        self.clients = {}
        self._polling = {}
        self._source_owners = {}
        self._cancel_timer = None
        self._closed = False
        self._stop_unsubscribe = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._stopped
        )
        self._unsubscribe = async_dispatcher_connect(
            hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed
        )
        # Seed only real coordinators; pending/unavailable entries are accounted
        # for separately by _expected_sources and cannot imply absence.
        for value in list(hass.data.get(DOMAIN, {}).values()):
            if getattr(value, "_presence_source", False) is True:
                self.update_source(value, value._client_source_reliable)

    @callback
    def _stopped(self, event):
        self.close()

    @callback
    def _entry_changed(self, change, entry):
        if entry.domain == DOMAIN:
            self.refresh()

    def _expected_sources(self):
        entries = getattr(self.hass.config_entries, "async_entries", None)
        if entries is None:
            return set(self.sources)
        return {entry.entry_id for entry in entries(DOMAIN) if not entry.disabled_by}

    @callback
    def update_source(self, coordinator, reliable):
        entry_id = coordinator._entry_id
        active = getattr(coordinator, "_presence_source_active", True)
        if (
            not active
            and self._source_owners.get(entry_id, coordinator) is not coordinator
        ):
            return  # Late cleanup from an older coordinator must not erase a replacement.
        self._source_owners[entry_id] = coordinator
        previous = self._polling.get(entry_id)
        if previous and (previous[0] is not coordinator or not active):
            previous[1]()
            self._polling.pop(entry_id)
        if (
            active
            and getattr(coordinator, "config_entry", None) is not None
            and entry_id not in self._polling
        ):
            # Keep the ordinary coordinator polling even when AP sensor entities
            # are disabled. HA's disable-polling preference remains respected.
            self._polling[entry_id] = (
                coordinator,
                coordinator.async_add_listener(lambda: None),
            )
        now = self._clock()
        updated = coordinator._clients_last_success
        # Two client cycles plus a status cycle/request allowance tolerates
        # scheduling jitter, but cached lists can never stay fresh indefinitely.
        ttl = (
            2 * coordinator._clients_interval
            + coordinator.update_interval.total_seconds()
            + 30
        )
        self.sources[coordinator._entry_id] = Source(
            clients={
                normalize_mac(client.mac_address): client
                for client in coordinator.get_wireless_clients()
            },
            updated=updated if updated is not None else now,
            expires=(updated if updated is not None else now) + ttl,
            last_seen=coordinator.clients_last_updated,
            name=(
                coordinator.get_device_name()
                if coordinator._initialized
                else coordinator._address
            ),
            mac=coordinator.get_mac(),
            reliable=reliable and updated is not None,
        )
        self.refresh()

    @callback
    def claim(self, mac, owner, grace):
        """Avoid duplicate entities if stale/concurrent options select a MAC twice."""
        if mac in self.clients:
            return False
        self.clients[mac] = Presence(owner=owner, grace=grace)
        self.refresh()
        return True

    @callback
    def release(self, mac, owner):
        if (client := self.clients.get(mac)) is not None and client.owner == owner:
            del self.clients[mac]
        if not self.clients:
            self.close()
        else:
            self.refresh()

    @callback
    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None
        self._unsubscribe()
        self._stop_unsubscribe()
        for _, unsubscribe in self._polling.values():
            unsubscribe()
        self._polling.clear()
        if self.hass.data.get(DOMAIN, {}).get(DATA_PRESENCE) is self:
            self.hass.data[DOMAIN].pop(DATA_PRESENCE)

    @callback
    def refresh(self):
        if self._closed:
            return
        now = self._clock()
        expected = self._expected_sources()
        fresh = {
            entry_id: source
            for entry_id, source in self.sources.items()
            if entry_id in expected and source.reliable and now < source.expires
        }
        all_reliable = bool(expected) and len(fresh) == len(expected)
        for mac, presence in self.clients.items():
            sightings = [source for source in fresh.values() if mac in source.clients]
            if sightings:
                # When two APs temporarily report the client, prefer the latest
                # successful snapshot without creating a second tracker.
                source = max(sightings, key=lambda item: (item.updated, item.mac))
                presence.connected = True
                presence.available = True
                presence.missing_since = None
                presence.client = source.clients[mac]
                presence.ap_name, presence.ap_mac = source.name, source.mac
                if source.updated >= presence.seen_at:
                    presence.seen_at = source.updated
                    presence.last_seen = source.last_seen
            elif not all_reliable:
                # A failed or missing AP is not evidence that a client left.
                presence.available = False
                presence.missing_since = None
            else:
                presence.available = True
                if presence.connected:
                    if presence.missing_since is None:
                        presence.missing_since = now
                    if now >= presence.missing_since + presence.grace:
                        presence.connected = False
                        presence.missing_since = None
            for notify in tuple(presence.callbacks):
                notify()
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None
        if self.clients:
            deadlines = [source.expires for source in fresh.values()]
            deadlines.extend(
                presence.missing_since + presence.grace
                for presence in self.clients.values()
                if presence.missing_since is not None
            )
            if deadlines:
                self._cancel_timer = async_call_later(
                    self.hass, max(0.01, min(deadlines) - now), self._timer_fired
                )

    @callback
    def _timer_fired(self, _now):
        self._cancel_timer = None
        self.refresh()


def async_get_presence(hass):
    data = hass.data.setdefault(DOMAIN, {})
    if DATA_PRESENCE not in data:
        data[DATA_PRESENCE] = ClientPresence(hass)
    return data[DATA_PRESENCE]
