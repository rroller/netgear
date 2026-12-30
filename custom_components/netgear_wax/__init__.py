"""
Custom integration to integrate Netgear WAX access points with Home Assistant.
"""

import asyncio
import time
from typing import Any, List, Dict
import logging

from datetime import datetime, timedelta, timezone

from homeassistant.core_config import Config
from homeassistant.components import persistent_notification
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryChange,
    SIGNAL_CONFIG_ENTRY_CHANGED,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, ConfigEntryAuthFailed
from aiohttp import DummyCookieJar
from homeassistant.helpers.aiohttp_client import (
    async_get_clientsession,
    async_create_clientsession,
)
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.const import EVENT_HOMEASSISTANT_STOP

from .client import NetgearClient, NetgearAuthenticationError, Stat, WirelessClient
from .client_names import normalize_mac, useful_name
from .client_eax15 import NetgearEax15Client
from .client_wac104 import NetgearWac104Client
from .client_wax220 import NetgearWax220Client
from .client_wax214 import NetgearWax214Client, NetgearWax214V2Client
from .client_wax import NetgearWaxClient, DeviceState, Ssid
from .wbe710 import DisabledProfiles
from .client_wax220 import NetgearSessionBusyError
from .repairs import session_issue_id
from .services import async_register_services

from .const import (
    CONF_FIRMWARE_NOTIFICATIONS,
    CONF_STATUS_INTERVAL,
    CONF_CLIENTS_INTERVAL,
    CONF_FIRMWARE_INTERVAL,
    DEFAULT_STATUS_INTERVAL,
    DEFAULT_CLIENTS_INTERVAL,
    DEFAULT_FIRMWARE_INTERVAL,
    CONF_DEVICE_TYPE,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    CONF_ADDRESS,
    DOMAIN,
    DATA_LOGBOOK_READY,
    DATA_PENDING_SETUP,
    DATA_PRESENCE,
    DEVICE_TRACKER,
    EVENT_CLIENT_ACTIVITY,
    EVENT_LOGBOOK_READY,
    PLATFORMS,
    STARTUP_MESSAGE,
    CONF_MAC,
)

SCAN_INTERVAL_SECONDS = timedelta(seconds=60)
FIRST_REFRESH_TIMEOUT = 10  # seconds to wait for the first refresh before retrying
CLEANUP_TIMEOUT = 5  # seconds for cancelling refreshes and best-effort logout

_LOGGER: logging.Logger = logging.getLogger(__package__)


async def _async_stop_pending_setup(hass: HomeAssistant, entry_id: str):
    """Release a pending refresh even when HA skips the integration unload hook."""
    cached = hass.data[DOMAIN].get(DATA_PENDING_SETUP, {}).pop(entry_id, None)
    if cached is None:
        return
    coordinator, task, _, unsubscribe = cached
    unsubscribe()
    task.cancel()
    try:
        async with asyncio.timeout(CLEANUP_TIMEOUT):
            await asyncio.gather(task, return_exceptions=True)
            await coordinator.async_stop({})
    except TimeoutError:
        _LOGGER.debug("Timed out cleaning up pending setup for %s", entry_id)


async def async_setup(hass: HomeAssistant, config: Config):
    """
    Set up this integration with the UI. YAML is not supported.
    https://developers.home-assistant.io/docs/asyncio_working_with_async/
    """
    hass.data.setdefault(DOMAIN, {})
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up this integration using UI."""
    if hass.data.get(DOMAIN) is None:
        hass.data.setdefault(DOMAIN, {})
        _LOGGER.info(STARTUP_MESSAGE)

    username = entry.data.get(CONF_USERNAME)
    password = entry.data.get(CONF_PASSWORD)
    address = entry.data.get(CONF_ADDRESS)
    port = int(entry.data.get(CONF_PORT))
    mac = entry.data.get(CONF_MAC)

    # A slow access point must not hold up Home Assistant startup. The first
    # refresh runs as a background task that outlives this attempt; if it is
    # not done within FIRST_REFRESH_TIMEOUT the entry is retried by Home
    # Assistant and reuses the same coordinator and task, so the device sees
    # a single login.
    pending = hass.data[DOMAIN].setdefault(DATA_PENDING_SETUP, {})
    signature = (
        address,
        port,
        username,
        password,
        mac,
        dict(entry.options),
        entry.data.get(CONF_DEVICE_TYPE, "wax"),
    )
    cached = pending.get(entry.entry_id)
    if cached is not None and cached[2] != signature:
        # The entry was reconfigured while its first refresh was pending.
        await _async_stop_pending_setup(hass, entry.entry_id)
        cached = None
    if cached is None:
        coordinator = NetgearDataUpdateCoordinator(
            hass,
            address,
            port,
            username,
            password,
            mac,
            entry.entry_id,
            options=entry.options,
            device_type=entry.data.get(CONF_DEVICE_TYPE, "wax"),
        )
        task = hass.async_create_background_task(
            coordinator.async_refresh(), f"{DOMAIN} first refresh {entry.entry_id}"
        )

        @callback
        def entry_changed(change, changed_entry):
            if changed_entry.entry_id == entry.entry_id and (
                change == ConfigEntryChange.REMOVED or changed_entry.disabled_by
            ):
                hass.async_create_background_task(
                    _async_stop_pending_setup(hass, entry.entry_id),
                    f"{DOMAIN} discard pending setup {entry.entry_id}",
                )

        unsub_entry = async_dispatcher_connect(
            hass, SIGNAL_CONFIG_ENTRY_CHANGED, entry_changed
        )

        async def stop_pending(event):
            await _async_stop_pending_setup(hass, entry.entry_id)

        unsub_stop = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_pending)

        @callback
        def unsubscribe():
            unsub_entry()
            unsub_stop()

        pending[entry.entry_id] = (coordinator, task, signature, unsubscribe)
    else:
        coordinator, task, _, _ = cached

    await asyncio.wait({task}, timeout=FIRST_REFRESH_TIMEOUT)
    if not task.done():
        raise ConfigEntryNotReady(
            "Access point is slow to answer, retrying in the background"
        )

    # A removal/disable signal may have disposed of this refresh while we waited.
    if entry.entry_id not in pending or task.cancelled():
        raise ConfigEntryNotReady("Initial refresh was cancelled")
    if not coordinator.last_update_success or task.exception() is not None:
        exception = getattr(coordinator, "last_exception", None)
        await _async_stop_pending_setup(hass, entry.entry_id)
        if isinstance(exception, ConfigEntryAuthFailed):
            raise exception
        raise ConfigEntryNotReady

    pending.pop(entry.entry_id)[3]()

    # Pending refreshes survive failed setup attempts. Only attach entry-owned
    # shutdown after success, otherwise HA's retry cleanup shuts down the
    # cached coordinator and its debouncer before the next attempt reuses it.
    coordinator.config_entry = entry
    entry.async_on_unload(coordinator.async_shutdown)
    hass.data[DOMAIN][entry.entry_id] = coordinator
    if getattr(coordinator, "_presence_source", False) is True:
        coordinator._async_publish_presence(coordinator._client_source_reliable)

    # https://developers.home-assistant.io/docs/config_entries_index/
    for platform in PLATFORMS:
        if entry.options.get(platform, platform != DEVICE_TRACKER):
            coordinator.platforms.append(platform)
            await hass.config_entries.async_forward_entry_setups(entry, [platform])

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, coordinator.async_stop)
    )

    return True


class NetgearDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the Netgear API."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        port: int,
        username: str,
        password: str,
        mac: str,
        entry_id: str,
        options=None,
        device_type="wax",
    ) -> None:
        """Initialize"""
        # TODO: Support multiple clients here
        self._device_type = device_type
        client_class = {
            "wac104": NetgearWac104Client,
            "wax220": NetgearWax220Client,
            "wax214": NetgearWax214Client,
            "wax214v2": NetgearWax214V2Client,
            "eax15": NetgearEax15Client,
        }.get(device_type, NetgearWaxClient)
        # CGI/LuCI clients manage exact cookie values themselves. A shared jar
        # would quote JWTs again and could mix sessions for APs on one hostname.
        session = (
            async_create_clientsession(
                hass, verify_ssl=False, auto_cleanup=False, cookie_jar=DummyCookieJar()
            )
            if device_type in ("wax220", "wax214", "wax214v2", "eax15")
            else async_get_clientsession(hass, verify_ssl=False)
        )
        self._owned_session = (
            session
            if device_type in ("wax220", "wax214", "wax214v2", "eax15")
            else None
        )
        self.client: NetgearClient = client_class(
            username, password, address, port, session
        )
        options = options or {}
        self._update_lock = asyncio.Lock()
        self._clients_interval = options.get(
            CONF_CLIENTS_INTERVAL, DEFAULT_CLIENTS_INTERVAL
        )
        self._firmware_interval = options.get(
            CONF_FIRMWARE_INTERVAL, DEFAULT_FIRMWARE_INTERVAL
        )
        self._clients_last_attempt = None
        self._clients_last_success = None
        self._presence_source = True
        self._presence_source_active = True
        self._client_source_reliable = False
        self.clients_last_updated = None
        self.clients_update_failed = False
        self.platforms = []
        self._initialized = False
        self._mac = mac
        self._entry_id = entry_id
        self._state: DeviceState
        self._ssids: List[Ssid]
        self.disabled_profiles = None
        self._wireless_clients: List[WirelessClient] = []
        self._device_id: str | None = None
        self._initial_client_activity_logged = False
        self._unsub_logbook_ready = hass.bus.async_listen(
            EVENT_LOGBOOK_READY, self._async_handle_logbook_ready
        )
        self._firmware_last_checked: float | None = None
        self._firmware_notified_version: str | None = None
        self._firmware_notifications_enabled = options.get(
            CONF_FIRMWARE_NOTIFICATIONS, True
        )
        self._notification_store = Store(
            hass, 1, f"{DOMAIN}.{entry_id}.firmware_notifications"
        )
        self._notification_store_loaded = False
        self._dismissed_firmware_versions = set()
        self._notification_store_dirty = False
        self._clearing_notification = False
        self._unsub_notifications = persistent_notification.async_register_callback(
            hass, self._async_notification_updated
        )
        self._address = address
        self._port = port

        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=options.get(CONF_STATUS_INTERVAL, DEFAULT_STATUS_INTERVAL)
            ),
        )

    async def async_shutdown(self):
        """Release callbacks and flush dismissal history on unload or shutdown."""
        self._presence_source_active = False
        self._async_publish_presence(False)
        if self._unsub_notifications is not None:
            self._unsub_notifications()
            self._unsub_notifications = None
        await super().async_shutdown()
        if self._notification_store_dirty:
            await self._notification_store.async_save(self._notification_store_data())
            self._notification_store_dirty = False

    def _notification_store_data(self):
        return {"dismissed_versions": sorted(self._dismissed_firmware_versions)}

    @callback
    def _async_notification_updated(self, update_type, notifications):
        """Persist user dismissals, including dismiss-all, only for this AP."""
        if (
            update_type != persistent_notification.UpdateType.REMOVED
            or f"{DOMAIN}_firmware_{self._entry_id}" not in notifications
            or self._clearing_notification
            or self._firmware_notified_version is None
        ):
            return
        self._dismissed_firmware_versions.add(
            self._firmware_notified_version.lstrip("Vv")
        )
        self._notification_store_dirty = True
        self._notification_store.async_delay_save(self._notification_store_data, 1)

    @callback
    def _async_clear_firmware_notification(self):
        """Automatic removal is not a user dismissal."""
        self._clearing_notification = True
        try:
            persistent_notification.async_dismiss(
                self.hass, f"{DOMAIN}_firmware_{self._entry_id}"
            )
        finally:
            self._clearing_notification = False
        self._firmware_notified_version = None

    async def async_stop(self, event: Any):
        """Stop anything we need to stop"""
        self._unsub_logbook_ready()
        await self.async_shutdown()
        # Log out is important, the device limits concurrent logins
        try:
            async with asyncio.timeout(CLEANUP_TIMEOUT):
                await self.client.async_logout()
        except Exception:
            # A device failure must not prevent local cleanup during unload.
            _LOGGER.debug("Failed to log out", exc_info=True)
        finally:
            if self._owned_session is not None:
                self._owned_session.detach()
                self._owned_session = None

    @callback
    def _async_publish_presence(self, reliable):
        self._client_source_reliable = reliable
        manager = self.hass.data.get(DOMAIN, {}).get(DATA_PRESENCE)
        if manager is not None:
            manager.update_source(self, reliable)

    async def _async_update_data(self) -> DeviceState:
        """Serialize refreshes because the AP has a limited API session."""
        async with self._update_lock:
            try:
                data = await self._async_fetch_data()
            except NetgearAuthenticationError as exception:
                self._async_publish_presence(False)
                raise ConfigEntryAuthFailed(
                    "Access point rejected authentication"
                ) from exception
            except Exception as exception:
                self._async_note_session_busy(exception)
                self._async_publish_presence(False)
                raise
            self._async_note_session_busy(None)
            return data

    @callback
    def _async_note_session_busy(self, exception):
        """Offer to take the session over while another administrator blocks the login; clear it otherwise."""
        busy = False
        while exception is not None and not busy:
            busy = isinstance(exception, NetgearSessionBusyError)
            exception = exception.__cause__ or exception.__context__
        issue = session_issue_id(self._entry_id)
        if not (busy and getattr(self.client, "supports_session_takeover", False)):
            ir.async_delete_issue(self.hass, DOMAIN, issue)
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="session_busy",
            data={"entry_id": self._entry_id, "kind": "session"},
            translation_placeholders={
                "name": getattr(entry, "title", None) or "the access point"
            },
        )

    async def _async_fetch_data(self) -> DeviceState:
        """Refresh status and independently scheduled optional data."""
        # Only check for firmware updates every 6 hours
        try:
            check_firmware = (
                self._firmware_last_checked is None
                or time.monotonic() - self._firmware_last_checked
                >= self._firmware_interval
            )

            if (
                self.client.supports_firmware
                and check_firmware
                and not self.client.firmware_install_in_progress
            ):
                async with asyncio.timeout(
                    getattr(self.client, "firmware_check_timeout", 15)
                ):
                    await self.client.check_for_firmware_updates()
                self._firmware_last_checked = time.monotonic()
        except NetgearAuthenticationError:
            raise
        except Exception as exception:
            # Not vital for this API to run so we'll pass on errors
            _LOGGER.info("Failed to check for firmware updates", exc_info=exception)

        try:
            # Read the AP's cached result on every poll, including results that
            # arrive after the check or an upgrade performed in the device UI.
            async with asyncio.timeout(30):
                self._state = await self.client.async_get_state(check_firmware=True)
                live = await self.client.async_get_ssids()
                if (
                    self._state.model == "WBE710"
                    and self._state.mac_address
                    and self._state.serial_number
                ):
                    if self.disabled_profiles is None:
                        self.disabled_profiles = DisabledProfiles(
                            self.hass, self._entry_id
                        )
                    live = await self.disabled_profiles.merge(self._state, live)
                else:
                    self.disabled_profiles = None
                self._ssids = live
        except NetgearAuthenticationError:
            raise
        except Exception as exception:
            _LOGGER.debug("Failed to read current state", exc_info=exception)
            raise UpdateFailed("Failed to read access point status") from exception

        now = time.monotonic()
        if (
            self._clients_last_attempt is None
            or now - self._clients_last_attempt >= self._clients_interval
        ):
            self._clients_last_attempt = now
            radios = ["wlan0", "wlan1"]
            if "wlan2" in (self._state.stats or {}):
                radios.append("wlan2")
            try:
                async with asyncio.timeout(15):
                    wireless_clients = await self.client.async_get_wireless_clients(
                        radios
                    )
            except NetgearAuthenticationError:
                raise
            except Exception:
                self._async_publish_presence(False)
                self.clients_update_failed = True
                _LOGGER.warning(
                    "Failed to refresh connected clients; retaining the previous list",
                    exc_info=True,
                )
            else:
                if self._initialized:
                    self._async_log_client_activity(
                        self._wireless_clients, wireless_clients
                    )
                self.clients_update_failed = False
                self.clients_last_updated = datetime.now(timezone.utc).isoformat()
                self._wireless_clients = wireless_clients
                self._initialized = True
                self._clients_last_success = time.monotonic()
                self._async_publish_presence(True)
                if self.hass.data.get(DOMAIN, {}).get(DATA_LOGBOOK_READY):
                    self._async_log_initial_client_activity()

        if not self._notification_store_loaded:
            stored = await self._notification_store.async_load()
            self._dismissed_firmware_versions = set(
                (stored or {}).get("dismissed_versions", [])
            )
            self._notification_store_loaded = True
        self._async_sync_device_firmware()
        self._async_notify_firmware_update()
        return self._state

    @callback
    def _async_sync_device_firmware(self) -> None:
        """Keep the device-info firmware version current after an AP upgrade."""
        version = self._state.firmware_version
        if not version or not version.strip():
            return
        registry = dr.async_get(self.hass)
        if hasattr(registry, "async_get_device_by_identifier"):
            device = registry.async_get_device_by_identifier(
                (DOMAIN, self.get_mac()), self._entry_id
            )
        else:
            device = registry.async_get_device(identifiers={(DOMAIN, self.get_mac())})
        # First refresh happens before the platforms register their device.
        if device is not None and device.sw_version != version:
            registry.async_update_device(device.id, sw_version=version)

    @callback
    def _async_notify_firmware_update(self) -> None:
        """Show firmware availability in the notification bell, once per version."""
        notification_id = f"{DOMAIN}_firmware_{self._entry_id}"
        available = self._state.firmware_update_available
        if not self._firmware_notifications_enabled or available is False:
            self._async_clear_firmware_notification()
            return
        if available is not True:
            return
        version = self._state.firmware_latest_version or ""
        if version.lstrip("Vv") in self._dismissed_firmware_versions:
            self._async_clear_firmware_notification()
            return
        if version == self._firmware_notified_version:
            return
        device = self._state.device_name or self._address
        target = f"Firmware **{version}**" if version else "A firmware update"
        persistent_notification.async_create(
            self.hass,
            f"{target} is available for **{device}**. "
            f"Installed version: **{self._state.firmware_version}**. "
            f"[Open the access point web interface]({self.get_configuration_url()}) "
            "or [Home Assistant Updates](/config/updates) to review and install the update.",
            title=f"Netgear firmware update: {device}",
            notification_id=notification_id,
        )
        self._firmware_notified_version = version

    def _async_log_client_activity(
        self,
        previous_clients: List[WirelessClient],
        current_clients: List[WirelessClient],
    ) -> None:
        """Add client connect and disconnect events to this AP's activity feed."""
        previous_by_mac = {
            client.mac_address.lower(): client
            for client in previous_clients
            if client.mac_address
        }
        current_by_mac = {
            client.mac_address.lower(): client
            for client in current_clients
            if client.mac_address
        }

        if self._device_id is None:
            return

        for mac_address in current_by_mac.keys() - previous_by_mac.keys():
            self._async_log_client_event(current_by_mac[mac_address], "connected")
        for mac_address in previous_by_mac.keys() - current_by_mac.keys():
            self._async_log_client_event(previous_by_mac[mac_address], "disconnected")

    def register_device_activity(self) -> None:
        """Associate client activity with this access point's device."""
        device_registry = dr.async_get(self.hass)
        if hasattr(device_registry, "async_get_device_by_identifier"):
            device = device_registry.async_get_device_by_identifier(
                (DOMAIN, self.get_mac()), self._entry_id
            )
        else:
            # Support Home Assistant versions before device identifiers became
            # scoped to a config entry.
            device = device_registry.async_get_device(
                identifiers={(DOMAIN, self.get_mac())}
            )
        if device is None:
            _LOGGER.warning("Unable to find device for connected-client activity")
            return
        self._device_id = device.id

        if self.hass.data[DOMAIN].get(DATA_LOGBOOK_READY):
            self._async_log_initial_client_activity()

    @callback
    def _async_handle_logbook_ready(self, event: Any) -> None:
        """Log current clients once the custom logbook event is registered."""
        self._async_log_initial_client_activity()

    def _async_log_initial_client_activity(self) -> None:
        """Record the clients found during the first coordinator refresh."""
        if (
            self._initial_client_activity_logged
            or self._device_id is None
            or not self._initialized
        ):
            return
        self._initial_client_activity_logged = True

        # The first coordinator refresh runs before entities are created. Record
        # the clients it found now that the logbook event is ready to render.
        for client in self._wireless_clients:
            if client.mac_address:
                self._async_log_client_event(client, "was detected as connected")

    def _async_log_client_event(self, client: WirelessClient, activity: str) -> None:
        """Write a client event associated with this access point."""
        if self._device_id is None:
            return

        label = self._client_activity_name(client)
        if label != client.mac_address:
            label = f"{label} ({client.mac_address})"

        network = ""
        if client.ssid:
            network = f" on {client.ssid}"
        if client.radio:
            network += f" ({client.radio})"

        self.hass.bus.async_fire(
            EVENT_CLIENT_ACTIVITY,
            {
                "device_id": self._device_id,
                "name": self.get_device_name(),
                "message": f"{label} {activity}{network}",
            },
        )

    def _client_activity_name(self, client: WirelessClient) -> str:
        """Prefer the AP hostname, then a locally registered device name."""
        if hostname := useful_name(client.hostname, client.mac_address):
            return hostname

        registry = dr.async_get(self.hass)
        connections = {(dr.CONNECTION_NETWORK_MAC, normalize_mac(client.mac_address))}
        if hasattr(registry, "async_get_devices"):
            devices = registry.async_get_devices(connections=connections)
        else:
            # Compatibility with Home Assistant before the multi-device API.
            device = registry.async_get_device(connections=connections)
            devices = [device] if device else []

        # User-assigned names take precedence across matching integrations.
        for attribute in ("name_by_user", "name"):
            for device in sorted(devices, key=lambda item: item.id):
                if name := useful_name(getattr(device, attribute), client.mac_address):
                    return name

        return useful_name(client.username, client.mac_address) or client.mac_address

    def on_receive(self, data_bytes: bytes):
        data = data_bytes.decode("utf-8", errors="ignore")
        self.hass.bus.fire("netgear_event_received", data)

    def get_mac(self) -> str:
        return self._mac

    def get_configuration_url(self) -> str:
        scheme = "http" if self._device_type == "wac104" else "https"
        return f"{scheme}://{self._address}:{self._port}"

    def get_ip_address(self) -> str:
        """
        Returns the IP address, example: 192.168.1.2
        """
        return self._address

    def get_device_name(self) -> str:
        return self._state.device_name

    def get_model(self) -> str:
        return self._state.model

    def get_serial_number(self):
        return self._state.serial_number

    def get_firmware_version(self) -> str:
        return self._state.firmware_version

    def get_ssids(self) -> List[Ssid]:
        return self._ssids

    def get_ssids_by_ssid_id(self, ssid_id: str) -> List[Ssid]:
        ssids = []
        for ssid in self._ssids:
            if ssid_id == ssid.ssid_id:
                ssids.append(ssid)
        return ssids

    def get_wireless_clients(self) -> List[WirelessClient]:
        """Return the wireless clients associated with this access point."""
        return self._wireless_clients

    def is_firmware_update_available(self) -> bool | None:
        return self._state.firmware_update_available

    def get_latest_firmware_version(self) -> str | None:
        """Return the available firmware version reported by the access point."""
        return self._state.firmware_latest_version

    def total_number_of_devices(self) -> int:
        return self._state.total_number_of_devices

    def get_stats(self) -> Dict[str, Stat]:
        return self._state.stats


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Handle removal of an entry."""
    ir.async_delete_issue(hass, DOMAIN, session_issue_id(entry.entry_id))
    pending = hass.data[DOMAIN].get(DATA_PENDING_SETUP, {}).get(entry.entry_id)
    if pending is not None:
        # Setup never finished: stop the first refresh and release the login.
        await _async_stop_pending_setup(hass, entry.entry_id)
        return True
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_stop({})
    unloaded = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, platform)
                for platform in PLATFORMS
                if platform in coordinator.platforms
            ]
        )
    )
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unloaded


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A removed access point leaves no Repairs issue behind (an entry that never finished setup is not unloaded)."""
    ir.async_delete_issue(hass, DOMAIN, session_issue_id(entry.entry_id))
    await DisabledProfiles(hass, entry.entry_id).store.async_remove()
