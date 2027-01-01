"""Firmware regression tests using real HA classes and mocked device responses."""

from custom_components.netgear_wax.client import NetgearAuthenticationError

import asyncio
from copy import deepcopy
import inspect
from http.cookies import SimpleCookie
from pathlib import Path
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from multidict import CIMultiDict
import pytest
import pytest_asyncio

from custom_components.netgear_wax import (
    NetgearDataUpdateCoordinator,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.netgear_wax.client import DeviceState
from custom_components.netgear_wax.client_wax import NetgearWaxClient
from custom_components.netgear_wax.const import DOMAIN, PLATFORMS, STATE_REQUEST_DATA
from custom_components.netgear_wax.entity import NetgearBaseEntity
from custom_components.netgear_wax.sensor import NetgearUpdateSensor

pytestmark = pytest.mark.asyncio


def response(payload=None, *, status=200, body=None, headers=None):
    """Build a response with realistic HTTP error behavior."""
    result = Mock(spec=aiohttp.ClientResponse)
    result.status = status
    result.headers = CIMultiDict(headers or {})
    result.history = ()
    result.cookies = SimpleCookie()
    for header in result.headers.getall("Set-Cookie", ()):
        result.cookies.load(header)
    result.text = AsyncMock(return_value=json.dumps(payload) if body is None else body)
    if status >= 400:
        result.raise_for_status.side_effect = aiohttp.ClientResponseError(
            Mock(real_url="https://ap.example/LogFile"), (), status=status
        )
    return result


def state_response(firmware=None, version="10.4.1.5"):
    """Return a minimal successful AP state response."""
    system = {
        "monitor": {
            "sysVersion": version,
            "productId": "WAX610",
            "ethernetMacAddress": "00:11:22:33:44:55",
            "sysSerialNumber": "test-serial",
            "totalNumberOfDevices": 2,
        },
        "basicSettings": {"apName": "Test AP"},
    }
    if firmware is not None:
        system["FwUpdate"] = firmware
    return {"status": 0, "system": system}


@pytest.fixture
def client():
    """Create a client with an existing authenticated session."""
    session = Mock(spec=aiohttp.ClientSession)
    session.post = AsyncMock()
    session.get = AsyncMock()
    api = NetgearWaxClient("admin", "test-password", "ap.example", 443, session)
    api._lhttpdsid = "old-cookie"
    api._security_token = "old-token"
    return api


@pytest_asyncio.fixture
async def coordinator(tmp_path, client):
    """Use the real Home Assistant coordinator without starting HA."""
    hass = HomeAssistant(str(tmp_path))
    from homeassistant.helpers import frame

    if hasattr(frame, "async_setup"):
        frame.async_setup(hass)
    from homeassistant.helpers import device_registry as dr

    hass.data[dr.DATA_REGISTRY] = dr.DeviceRegistry(hass)
    with patch.object(
        dr.async_get(hass)._store, "async_load", new=AsyncMock(return_value=None)
    ):
        await dr.async_get(hass).async_load()
    with patch("custom_components.netgear_wax.async_get_clientsession"):
        result = NetgearDataUpdateCoordinator(
            hass, "ap.example", 443, "admin", "test-password", "test-mac", "test-entry"
        )
    result.client = client
    result._notification_store.async_load = AsyncMock(return_value=None)
    result._notification_store.async_save = AsyncMock()
    result._notification_store.async_delay_save = Mock()
    client.async_get_ssids = AsyncMock(return_value=[])
    client.async_get_wireless_clients = AsyncMock(return_value=[])
    yield result
    result._unsub_logbook_ready()
    if result._unsub_notifications is not None:
        result._unsub_notifications()


async def test_entities_use_coordinator_updates_without_individual_polling(coordinator):
    """Coordinator entities must not schedule a second per-entity refresh."""
    entity = NetgearBaseEntity(coordinator, SimpleNamespace())

    assert entity.should_poll is False


@pytest.mark.parametrize("status", [0, "0"])
async def test_check_uses_documented_endpoint_and_validates_success(client, status):
    """The firmware check must use method 5, never the install command 7."""
    client._session.post.return_value = response({"status": status})
    await client.check_for_firmware_updates()
    request = client._session.post.call_args.kwargs
    assert request["url"] == "https://ap.example:443/LogFile"
    assert json.loads(request["data"]) == {"method": 5, "upgradeCheck": 0}
    assert request["cookies"] == {"lhttpdsid": "old-cookie"}
    assert request["headers"] == {"security": "old-token"}


async def test_first_check_authenticates_before_sending_command(client):
    """Startup checks must not send empty session credentials."""
    client._lhttpdsid = client._security_token = ""
    client._session.get.return_value = response(
        {}, headers={"Set-Cookie": "lhttpdsid=new-cookie; Path=/; HttpOnly"}
    )
    client._session.post.side_effect = [
        response({"system": {"security_token": "new-token"}}),
        response({"status": 0}),
    ]
    await client.check_for_firmware_updates()
    login, check = client._session.post.call_args_list
    assert login.kwargs["url"].endswith("/socketCommunication")
    assert check.kwargs["url"].endswith("/LogFile")
    assert check.kwargs["cookies"] == {"lhttpdsid": "new-cookie"}
    assert check.kwargs["headers"] == {"security": "new-token"}


@pytest.mark.parametrize("expired", [100, "100", "http401"])
async def test_check_refreshes_expired_authentication_once(client, expired):
    """Both device status 100 and a non-JSON HTTP 401 require a fresh login."""
    initial = (
        response(status=401, body="Unauthorized")
        if expired == "http401"
        else response({"status": expired})
    )
    client._session.post.side_effect = [initial, response({"status": "0"})]

    async def login():
        client._lhttpdsid = "new-cookie"
        client._security_token = "new-token"

    client.async_login = AsyncMock(side_effect=login)
    await client.check_for_firmware_updates()
    client.async_login.assert_awaited_once()
    assert client._session.post.await_count == 2
    assert client._session.post.call_args.kwargs["headers"] == {"security": "new-token"}


@pytest.mark.parametrize("status", [1, "1", 2, "2", 100, "100", None])
async def test_device_error_is_not_a_successful_check(client, status):
    """An HTTP 200 must not hide offline, server, or authentication errors."""
    client._session.post.return_value = response({"status": status})
    client.async_login = AsyncMock()
    with pytest.raises(ValueError, match="failed with status"):
        await client.check_for_firmware_updates()
    assert client._session.post.await_count <= 2


@pytest.mark.parametrize("status", [401, 500])
async def test_http_errors_propagate_without_parsing_html(client, status):
    """HTTP failures are reported even when the device responds with HTML."""
    client._session.post.return_value = response(
        status=status, body="<html>Error</html>"
    )
    client.async_login = AsyncMock()
    with pytest.raises(
        NetgearAuthenticationError if status == 401 else aiohttp.ClientResponseError
    ):
        await client.check_for_firmware_updates()
    assert client._session.post.await_count <= 2


@pytest.mark.parametrize("body", ["", "<html>Login</html>", "{}", "[]"])
async def test_invalid_response_is_not_a_successful_check(client, body):
    """Malformed or incomplete success responses must be retried later."""
    client._session.post.return_value = response(body=body)
    with pytest.raises(ValueError):
        await client.check_for_firmware_updates()


async def test_requests_are_isolated_and_connectivity_is_throttled(client):
    """Optional request fields must not leak to other polls or APs."""
    original = deepcopy(STATE_REQUEST_DATA)
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "1"})
    )
    with patch(
        "custom_components.netgear_wax.client_wax.time.monotonic", return_value=100
    ):
        await client.async_get_state(check_firmware=True)
        await client.async_get_state()
    first, second = (
        json.loads(c.kwargs["data"])["system"]
        for c in client._session.post.call_args_list
    )
    assert "FwUpdate" in first
    assert "FwUpdate" not in second
    assert "internetConnectivityStatus" in first["monitor"]
    assert "internetConnectivityStatus" not in second["monitor"]
    assert original == STATE_REQUEST_DATA
    other = NetgearWaxClient("admin", "pw", "other.example", 443, Mock())
    other.async_post = AsyncMock(return_value=state_response())
    state = await other.async_get_state()
    assert state.firmware_update_available is None
    assert "FwUpdate" not in json.loads(other.async_post.call_args.args[0])["system"]
    with patch(
        "custom_components.netgear_wax.client_wax.time.monotonic", return_value=3700
    ):
        await client.async_get_state()
    assert (
        "internetConnectivityStatus"
        in json.loads(client._session.post.call_args.kwargs["data"])["system"][
            "monitor"
        ]
    )


@pytest.mark.parametrize(
    "available,expected", [(0, False), ("0", False), (1, True), ("1", True)]
)
async def test_firmware_availability_and_installed_version(client, available, expected):
    """Numeric and string flags from the AP have the same meaning."""
    client._session.post.return_value = response(
        state_response({"ImageAvailable": available})
    )
    state = await client.async_get_state(True)
    assert state.firmware_update_available is expected
    assert state.firmware_version == "10.4.1.5"


@pytest.mark.parametrize(
    "firmware",
    [
        None,
        {},
        {"ImageAvailable": ""},
        {"ImageAvailable": None},
        {"ImageAvailable": "bad"},
        {"ImageAvailable": 2},
    ],
)
async def test_missing_or_invalid_firmware_preserves_last_result(client, firmware):
    """Missing results are unknown initially and cannot clear a known update."""
    client._session.post.return_value = response(state_response(firmware))
    assert (await client.async_get_state(True)).firmware_update_available is None
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "1"})
    )
    assert (await client.async_get_state(True)).firmware_update_available is True
    client._session.post.return_value = response(state_response(firmware))
    assert (await client.async_get_state(True)).firmware_update_available is True
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "0"}, "10.6.1.1")
    )
    updated = await client.async_get_state(True)
    assert updated.firmware_update_available is False
    assert updated.firmware_version == "10.6.1.1"


async def test_check_schedule_and_late_result_reach_sensor(coordinator, client):
    """Check every six hours, but read and display results on every refresh."""
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.side_effect = [
        response(state_response({"ImageAvailable": flag}))
        for flag in ["0", "1", "1", "0"]
    ]
    coordinator._state = DeviceState(device_name="Test AP")
    sensor = NetgearUpdateSensor(coordinator, SimpleNamespace(), "Update")
    with patch("custom_components.netgear_wax.time.monotonic") as now:
        for instant, expected, count in [
            (100, 0, 1),
            (160, 1, 1),
            (21699, 1, 1),
            (21700, 0, 2),
        ]:
            now.return_value = instant
            await coordinator._async_update_data()
            assert sensor.state == expected
            assert client.check_for_firmware_updates.await_count == count
    for call in client._session.post.call_args_list:
        assert "FwUpdate" in json.loads(call.kwargs["data"])["system"]


@pytest.mark.parametrize(
    "failure",
    [ValueError("server unreachable"), TimeoutError(), aiohttp.ClientConnectionError()],
)
async def test_failed_check_retries_next_poll_without_disabling_state(
    coordinator, client, failure
):
    """Failed checks must not postpone retries for six hours or break sensors."""
    client.check_for_firmware_updates = AsyncMock(side_effect=[failure, None])
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "1"})
    )
    assert (await coordinator._async_update_data()).firmware_update_available is True
    assert coordinator._firmware_last_checked is None
    await coordinator._async_update_data()
    assert client.check_for_firmware_updates.await_count == 2
    assert coordinator._firmware_last_checked is not None


async def test_state_error_does_not_mask_check_success(coordinator, client):
    """A failed state read reports UpdateFailed; the successful check is retained."""
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.side_effect = aiohttp.ClientConnectionError()
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator._firmware_last_checked is not None
    client._session.post.side_effect = None
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "1"})
    )
    assert (await coordinator._async_update_data()).firmware_update_available is True
    client.check_for_firmware_updates.assert_awaited_once()


async def test_initial_sensor_unknown_until_valid_result(coordinator):
    """Unknown firmware availability must not be advertised as up to date."""
    coordinator._state = DeviceState()
    sensor = NetgearUpdateSensor(coordinator, SimpleNamespace(), "Update")
    assert sensor.state is None


@pytest.mark.parametrize("failure", [None, "http500", "connection", "timeout"])
@pytest.mark.parametrize("platforms_unloaded", [True, False])
async def test_logout_does_not_block_unload(
    coordinator, client, failure, platforms_unloaded, caplog
):
    """Device logout failures must not skip platform cleanup or alter its result."""
    if failure == "http500":
        client._session.post.return_value = response(status=500)
    elif failure == "connection":
        client._session.post.side_effect = aiohttp.ClientConnectionError("offline")
    elif failure == "timeout":
        client._session.post.side_effect = TimeoutError()
    else:
        client._session.post.return_value = response({})

    hass = coordinator.hass
    entry = SimpleNamespace(entry_id="test-entry")
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    coordinator.platforms = list(PLATFORMS)
    unsubscribe = Mock(wraps=coordinator._unsub_logbook_ready)
    coordinator._unsub_logbook_ready = unsubscribe
    unload = AsyncMock(return_value=platforms_unloaded)
    with (
        caplog.at_level("DEBUG", logger="custom_components.netgear_wax"),
        patch.object(
            hass,
            "config_entries",
            SimpleNamespace(async_forward_entry_unload=unload),
        ),
    ):
        assert await async_unload_entry(hass, entry) is platforms_unloaded

    unsubscribe.assert_called_once_with()
    client._session.post.assert_awaited_once()
    assert client._session.post.call_args.kwargs["url"].endswith("/logout")
    assert unload.await_count == len(PLATFORMS)
    assert {call.args[1] for call in unload.await_args_list} == set(PLATFORMS)
    assert (entry.entry_id not in hass.data[DOMAIN]) is platforms_unloaded
    if failure:
        record = next(r for r in caplog.records if r.message == "Failed to log out")
        assert record.exc_info is not None


async def test_stop_preserves_cancellation(coordinator, client):
    """Best-effort logout must still allow task cancellation to propagate."""
    client._session.post.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await coordinator.async_stop({})


@pytest.mark.parametrize(
    "token_location", ["header", "body", "missing_cookie", "missing_token"]
)
async def test_login_diagnostics_do_not_expose_response_secrets(
    client, caplog, token_location
):
    """Login diagnostics must not include raw HTML, cookies, or security tokens."""
    cookie = "private-session-cookie"
    token = "private-security-token"
    body_secret = "private-response-content"
    client._session.get.return_value = response(
        body=body_secret,
        headers=(
            {}
            if token_location == "missing_cookie"
            else {"Set-Cookie": f"lhttpdsid={cookie}; Path=/; HttpOnly"}
        ),
    )
    client._session.post.return_value = response(
        (
            {"system": {"security_token": token}}
            if token_location == "body"
            else {"message": body_secret}
        ),
        headers={"security": token} if token_location == "header" else {},
    )
    with caplog.at_level("DEBUG", logger="custom_components.netgear_wax"):
        if token_location.startswith("missing"):
            with pytest.raises(ValueError) as error:
                await client.async_login()
            assert body_secret not in str(error.value)
        else:
            await client.async_login()
            assert client._security_token == token
    for secret in (cookie, token, body_secret):
        assert secret not in caplog.text


class FakeCoordinator:
    """Coordinator whose first refresh is released by the test."""

    instances = []

    def __init__(self, *args, **kwargs):
        """Record the instance so tests can reach it."""
        self.release = asyncio.Event()
        self.last_update_success = True
        self.platforms = []
        self.async_stop = AsyncMock()
        self.async_shutdown = AsyncMock()
        type(self).instances.append(self)

    async def async_refresh(self):
        """Wait until the test lets the refresh finish."""
        await self.release.wait()


@pytest_asyncio.fixture
async def setup_env(tmp_path):
    """Provide a bare hass and config entry for async_setup_entry."""
    FakeCoordinator.instances = []
    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {}
    hass.config_entries = SimpleNamespace(
        async_forward_entry_setups=AsyncMock(),
        async_forward_entry_unload=AsyncMock(return_value=True),
    )
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={
            "username": "admin",
            "password": "test-password",
            "address": "ap.example",
            "port": 443,
            "mac": "test-mac",
        },
        options={},
        add_update_listener=Mock(),
        async_on_unload=Mock(),
    )
    with (
        patch(
            "custom_components.netgear_wax.NetgearDataUpdateCoordinator",
            FakeCoordinator,
        ),
        patch("custom_components.netgear_wax.FIRST_REFRESH_TIMEOUT", 0.05),
    ):
        yield hass, entry


async def test_slow_first_refresh_is_retried_without_a_second_login(setup_env):
    """A slow AP must not block setup, and the retry must reuse the same refresh."""
    hass, entry = setup_env

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    assert len(FakeCoordinator.instances) == 1

    FakeCoordinator.instances[0].release.set()
    assert await async_setup_entry(hass, entry) is True

    assert len(FakeCoordinator.instances) == 1
    assert hass.data[DOMAIN][entry.entry_id] is FakeCoordinator.instances[0]
    assert entry.entry_id not in hass.data[DOMAIN]["pending_setup"]


async def test_failed_first_refresh_logs_out_and_clears_pending(setup_env):
    """A refresh that finishes with an error must release the login and retry cleanly."""
    hass, entry = setup_env

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    coordinator = FakeCoordinator.instances[0]
    coordinator.last_update_success = False
    coordinator.release.set()

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)

    coordinator.async_stop.assert_awaited_once()
    assert entry.entry_id not in hass.data[DOMAIN]["pending_setup"]


async def test_unload_while_first_refresh_is_pending_cancels_it(setup_env):
    """Removing an entry that never finished setup must cancel the refresh and log out."""
    hass, entry = setup_env

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    task = hass.data[DOMAIN]["pending_setup"][entry.entry_id][1]

    assert await async_unload_entry(hass, entry) is True
    await asyncio.sleep(0)

    assert task.cancelled()
    FakeCoordinator.instances[0].async_stop.assert_awaited_once()
    assert entry.entry_id not in hass.data[DOMAIN]["pending_setup"]


async def test_reconfigured_entry_does_not_reuse_a_stale_pending_refresh(setup_env):
    """New credentials must replace a pending refresh started with the old ones."""
    hass, entry = setup_env

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    first = FakeCoordinator.instances[0]
    entry.data = {**entry.data, "password": "changed"}

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)

    assert len(FakeCoordinator.instances) == 2
    first.async_stop.assert_awaited_once()


@pytest.mark.parametrize("change", ["removed", "disabled", "shutdown"])
async def test_pending_setup_cleanup_without_integration_unload(setup_env, change):
    """Retry-state entries must clean up even when HA skips integration unload."""
    from types import MappingProxyType
    from homeassistant.config_entries import (
        ConfigEntry,
        ConfigEntryState,
        ConfigEntryChange,
        ConfigEntryDisabler,
        SIGNAL_CONFIG_ENTRY_CHANGED,
    )
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    hass, fake_entry = setup_env
    entry_kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    entry = ConfigEntry(
        data=fake_entry.data,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=fake_entry.entry_id,
        minor_version=1,
        options={},
        source="user",
        title="AP",
        unique_id="test",
        version=1,
        state=ConfigEntryState.SETUP_RETRY,
        **entry_kwargs,
    )
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    task = hass.data[DOMAIN]["pending_setup"][entry.entry_id][1]
    component = SimpleNamespace(async_unload_entry=AsyncMock())
    integration = SimpleNamespace(
        domain=DOMAIN, async_get_component=AsyncMock(return_value=component)
    )
    async with entry.setup_lock:
        assert await entry.async_unload(hass, integration=integration)
    component.async_unload_entry.assert_not_called()

    if change == "shutdown":
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    else:
        if change == "disabled":
            object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
        async_dispatcher_send(
            hass,
            SIGNAL_CONFIG_ENTRY_CHANGED,
            (
                ConfigEntryChange.REMOVED
                if change == "removed"
                else ConfigEntryChange.UPDATED
            ),
            entry,
        )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert task.cancelled()
    assert entry.entry_id not in hass.data[DOMAIN]["pending_setup"]
    FakeCoordinator.instances[0].async_stop.assert_awaited_once()


async def test_failed_refresh_cleanup_has_a_deadline(setup_env):
    """A stalled logout cannot keep a failed setup attempt waiting indefinitely."""
    hass, entry = setup_env
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    coordinator = FakeCoordinator.instances[0]
    coordinator.last_update_success = False
    coordinator.release.set()
    cancelled = asyncio.Event()

    async def stop(event):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    coordinator.async_stop = AsyncMock(side_effect=stop)
    with patch("custom_components.netgear_wax.CLEANUP_TIMEOUT", 0.01):
        with pytest.raises(ConfigEntryNotReady):
            await asyncio.wait_for(async_setup_entry(hass, entry), timeout=0.2)
    assert cancelled.is_set()
    assert entry.entry_id not in hass.data[DOMAIN]["pending_setup"]


async def test_logout_timeout_releases_logbook_listener(coordinator, client):
    """Bounded logout still removes the coordinator's event listener."""
    unsubscribe = Mock(wraps=coordinator._unsub_logbook_ready)
    coordinator._unsub_logbook_ready = unsubscribe
    cancelled = asyncio.Event()

    async def logout():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client.async_logout = AsyncMock(side_effect=logout)
    with patch("custom_components.netgear_wax.CLEANUP_TIMEOUT", 0.01):
        await asyncio.wait_for(coordinator.async_stop({}), timeout=0.2)
    unsubscribe.assert_called_once_with()
    assert cancelled.is_set()


async def test_pending_listeners_are_removed_after_success(setup_env):
    """Signals after successful setup must not dispose of the loaded coordinator."""
    from homeassistant.config_entries import (
        ConfigEntryChange,
        SIGNAL_CONFIG_ENTRY_CHANGED,
    )
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    hass, entry = setup_env
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    coordinator = FakeCoordinator.instances[0]
    coordinator.release.set()
    assert await async_setup_entry(hass, entry)
    async_dispatcher_send(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.REMOVED, entry
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator.async_stop.assert_not_awaited()
    assert hass.data[DOMAIN][entry.entry_id] is coordinator


async def test_force_update_fetches_data_with_automatic_polling_disabled(coordinator):
    """The update_entity service must refresh even with should_poll disabled."""
    from homeassistant.helpers.entity_component import (
        DATA_INSTANCES,
        async_update_entity,
    )

    coordinator.config_entry = SimpleNamespace(pref_disable_polling=True)
    coordinator._async_update_data = AsyncMock(return_value=DeviceState())
    entity = NetgearBaseEntity(coordinator, coordinator.config_entry)
    entity.hass = coordinator.hass
    entity.entity_id = "sensor.manual_refresh"
    entity._async_write_ha_state = Mock()
    coordinator.hass.data[DATA_INSTANCES] = {
        "sensor": SimpleNamespace(get_entity=Mock(return_value=entity))
    }
    unsubscribe = coordinator.async_add_listener(Mock())
    try:
        assert entity.should_poll is False
        await async_update_entity(coordinator.hass, entity.entity_id)
        coordinator._async_update_data.assert_awaited_once()
        entity._async_write_ha_state.assert_called_once()
        assert coordinator._unsub_refresh is None
    finally:
        unsubscribe()
        await coordinator.async_shutdown()


@pytest.mark.parametrize("polling_disabled", [True, False])
async def test_retry_cleanup_does_not_shutdown_cached_coordinator(
    tmp_path, client, polling_disabled
):
    """Use HA's real failed-setup cleanup before reusing a pending coordinator."""
    from types import MappingProxyType
    from homeassistant.config_entries import ConfigEntry, current_entry
    from homeassistant.helpers.entity_component import (
        DATA_INSTANCES,
        async_update_entity,
    )

    hass = HomeAssistant(str(tmp_path))
    from homeassistant.helpers import frame

    if hasattr(frame, "async_setup"):
        frame.async_setup(hass)
    client.async_logout = AsyncMock()
    hass.data[DOMAIN] = {}
    hass.config_entries = SimpleNamespace(async_forward_entry_setups=AsyncMock())
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    entry = ConfigEntry(
        data={
            "username": "admin",
            "password": "pw",
            "address": "ap.example",
            "port": 443,
            "mac": "test-mac",
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        title="AP",
        unique_id="test",
        version=1,
        pref_disable_polling=polling_disabled,
        **kwargs,
    )
    release = asyncio.Event()
    refreshes = []

    async def fetch(coordinator):
        refreshes.append(coordinator)
        await release.wait()
        coordinator._state = DeviceState()
        return coordinator._state

    token = current_entry.set(entry)
    unsubscribe = None
    coordinator = None
    try:
        with (
            patch("custom_components.netgear_wax.async_get_clientsession"),
            patch(
                "custom_components.netgear_wax.NetgearWaxClient", return_value=client
            ),
            patch.object(NetgearDataUpdateCoordinator, "_async_update_data", fetch),
            patch("custom_components.netgear_wax.FIRST_REFRESH_TIMEOUT", 0.01),
        ):
            with pytest.raises(ConfigEntryNotReady):
                await async_setup_entry(hass, entry)
            coordinator = hass.data[DOMAIN]["pending_setup"][entry.entry_id][0]
            # ConfigEntry.async_setup runs this cleanup after ConfigEntryNotReady.
            await entry._async_process_on_unload(hass)
            assert not coordinator._shutdown_requested
            release.set()
            assert await async_setup_entry(hass, entry)
            assert hass.data[DOMAIN][entry.entry_id] is coordinator
            assert coordinator.config_entry is entry
            unsubscribe = coordinator.async_add_listener(Mock())
            assert (coordinator._unsub_refresh is None) is polling_disabled
            entity = NetgearBaseEntity(coordinator, entry)
            entity.hass = hass
            entity.entity_id = "sensor.retry_refresh"
            entity._async_write_ha_state = Mock()
            hass.data[DATA_INSTANCES] = {
                "sensor": SimpleNamespace(get_entity=Mock(return_value=entity))
            }
            await async_update_entity(hass, entity.entity_id)
            assert refreshes == [coordinator, coordinator]
            entity._async_write_ha_state.assert_called_once()
            if not polling_disabled:
                coordinator._async_unsub_refresh()
                await coordinator._handle_refresh_interval(None)
                assert refreshes == [coordinator, coordinator, coordinator]
            await entry._async_process_on_unload(hass)
            assert coordinator._shutdown_requested
            assert coordinator._unsub_refresh is None
            assert not entry.update_listeners
    finally:
        current_entry.reset(token)
        release.set()
        if unsubscribe:
            unsubscribe()
        if coordinator:
            await coordinator.async_stop({})


async def test_reload_uses_home_assistant_entry_lifecycle():
    """Reload must run entry unload callbacks and serialize through HA."""
    from custom_components.netgear_wax import async_reload_entry

    reload_entry = AsyncMock(return_value=True)
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_reload=reload_entry))
    entry = SimpleNamespace(entry_id="test-entry")
    await async_reload_entry(hass, entry)
    reload_entry.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize("token_location", ["header", "body"])
@pytest.mark.parametrize(
    "cookie_location",
    [
        "get",
        "get_redirect",
        "post",
        "post_redirect",
        "rotated_get",
        "rotated_post",
        "parsed_only",
    ],
)
async def test_login_accepts_session_cookies_across_response_chains(
    client, cookie_location, token_location
):
    """Old and new firmware may issue or rotate cookies before or after login."""
    before = response({})
    login = response(
        {"system": {"security_token": "new-token"}} if token_location == "body" else {},
        headers={"security": "new-token"} if token_location == "header" else {},
    )
    issued = response(
        headers={
            "Set-Cookie": "lhttpdsid=new-cookie; Path=/; HttpOnly; SameSite=Strict"
        }
    )
    old = response(headers={"Set-Cookie": "lhttpdsid=prior-cookie; Path=/"})
    if cookie_location == "get":
        before = issued
    elif cookie_location == "get_redirect":
        before.history = (issued,)
    elif cookie_location == "post":
        login.headers.add("Set-Cookie", "lhttpdsid=new-cookie; Path=/")
    elif cookie_location == "post_redirect":
        login.history = (issued,)
    elif cookie_location == "rotated_get":
        before = issued
        before.history = (old,)
    elif cookie_location == "rotated_post":
        before = old
        login.history = (old,)
        login.headers.add("Set-Cookie", "lhttpdsid=new-cookie; Path=/")
    else:
        # Exercise aiohttp's parsed cookies without relying on raw headers.
        login.cookies["lhttpdsid"] = "new-cookie"
    client._session.get.return_value = before
    client._session.post.side_effect = [login, response({"status": 0})]
    await client.async_login()
    assert client.get_auth_cookie() == {"lhttpdsid": "new-cookie"}
    assert client.get_auth_header() == {"security": "new-token"}
    sent = client._session.post.call_args.kwargs["cookies"]
    expected = (
        {"lhttpdsid": "new-cookie"}
        if cookie_location in ("get", "get_redirect", "rotated_get")
        else (
            {"lhttpdsid": "prior-cookie"} if cookie_location == "rotated_post" else None
        )
    )
    assert sent == expected
    await client.check_for_firmware_updates()
    assert client._session.post.call_args.kwargs["cookies"] == {
        "lhttpdsid": "new-cookie"
    }
    assert client._session.post.call_args.kwargs["headers"] == {"security": "new-token"}


@pytest.mark.parametrize(
    "cookie_header", ["other=private-value; Path=/; HttpOnly", "lhttpdsid=; Path=/"]
)
async def test_login_requires_nonempty_cookie_after_post_without_logging_values(
    client, caplog, cookie_header
):
    """Missing cookies fail after POST and diagnostic logs contain names only."""
    client._session.get.return_value = response(headers={"Set-Cookie": cookie_header})
    client._session.post.return_value = response(
        {"system": {"security_token": "private-token"}},
        headers={"Set-Cookie": cookie_header},
    )
    with caplog.at_level("DEBUG", logger="custom_components.netgear_wax"):
        with pytest.raises(ValueError, match="lhttpdsid cookie"):
            await client.async_login()
    client._session.post.assert_awaited_once()
    assert client._session.post.call_args.kwargs["cookies"] is None
    assert "No lhttpdsid on GET /" in caplog.text
    assert "No lhttpdsid on login POST" in caplog.text
    assert "private-value" not in caplog.text
    assert "private-token" not in caplog.text
    assert "Path" not in caplog.text
    assert "HttpOnly" not in caplog.text
    assert client.get_auth_cookie() == {"lhttpdsid": "old-cookie"}


@pytest.mark.parametrize("stage", ["get", "post"])
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_login_http_errors_are_not_masked_by_missing_cookie(
    client, stage, status
):
    """Cookie fallback must not conceal rejected logins or device HTTP errors."""
    client._session.get.return_value = response(
        status=status if stage == "get" else 200
    )
    client._session.post.return_value = response(status=status)
    expected = (
        NetgearAuthenticationError
        if stage == "post" and status in (401, 403)
        else aiohttp.ClientResponseError
    )
    with pytest.raises(expected) as error:
        await client.async_login()
    if expected is aiohttp.ClientResponseError:
        assert error.value.status == status
    assert client._session.post.await_count == (0 if stage == "get" else 1)


async def test_firmware_update_entity_reports_wax610_upgrade(coordinator, client):
    """Advertise the AP's available version through HA's native update domain."""
    from homeassistant.components.update import UpdateDeviceClass, UpdateEntityFeature
    from custom_components.netgear_wax.update import async_setup_entry as setup_update

    coordinator._state = DeviceState(device_name="WAX610", firmware_version="V12.8.0.7")
    entry = SimpleNamespace(entry_id="test-entry")
    coordinator.hass.data[DOMAIN] = {entry.entry_id: coordinator}
    add = Mock()
    await setup_update(coordinator.hass, entry, add)
    entity = add.call_args.args[0][0]
    legacy = NetgearUpdateSensor(coordinator, entry, "Update")
    client._session.post.return_value = response(
        state_response(
            {"ImageAvailable": "1", "ImageVersion": "V15.0.0.18"}, version="V12.8.0.7"
        )
    )
    coordinator._state = await client.async_get_state(check_firmware=True)
    assert entity.state == "on"
    assert entity.installed_version == "12.8.0.7"
    assert entity.latest_version == "15.0.0.18"
    assert entity.device_class == UpdateDeviceClass.FIRMWARE
    assert entity.unique_id == "test-mac_firmware"
    assert entity.should_poll is False
    assert UpdateEntityFeature.INSTALL in entity.supported_features
    assert legacy.state == 1

    # A later incomplete state response must not erase a known update version.
    client._session.post.return_value = response(state_response(version="V12.8.0.7"))
    coordinator._state = await client.async_get_state(True)
    assert entity.latest_version == "15.0.0.18"
    assert entity.state == "on"

    # Installing through the AP clears the update in both old and new entities.
    client._session.post.return_value = response(
        state_response(
            {"ImageAvailable": "0", "ImageVersion": "V15.0.0.18"}, version="V15.0.0.18"
        )
    )
    coordinator._state = await client.async_get_state(True)
    assert entity.state == "off"
    assert entity.latest_version == entity.installed_version == "15.0.0.18"
    assert legacy.state == 0


@pytest.mark.parametrize("version", [None, "", "0", "-"])
async def test_firmware_update_entity_unknown_without_available_version(
    coordinator, client, version
):
    """Do not invent a target version if the device only supplies an update flag."""
    from custom_components.netgear_wax.update import NetgearFirmwareUpdate

    coordinator._state = DeviceState(device_name="WAX610", firmware_version="12.8.0.7")
    entity = NetgearFirmwareUpdate(coordinator, SimpleNamespace())
    assert entity.state is None
    client._session.post.return_value = response(
        state_response(
            {"ImageAvailable": "1", "ImageVersion": version}, version="12.8.0.7"
        )
    )
    coordinator._state = await client.async_get_state(True)
    assert entity.latest_version is None
    assert entity.state is None


async def test_firmware_update_creates_and_clears_bell_notification(
    coordinator, client
):
    """Use HA's real notification store, including dismissal and version changes."""
    from homeassistant.components import persistent_notification

    notifications = persistent_notification._async_get_or_create_notifications(
        coordinator.hass
    )
    notification_id = f"{DOMAIN}_firmware_test-entry"
    persistent_notification.async_create(
        coordinator.hass, "unrelated", notification_id="other"
    )
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.return_value = response(
        state_response(
            {"ImageAvailable": "1", "ImageVersion": "V15.0.0.18"}, version="V12.8.0.7"
        )
    )
    await coordinator._async_update_data()
    notification = notifications[notification_id]
    assert "Test AP" in notification["title"]
    assert "V12.8.0.7" in notification["message"]
    assert "V15.0.0.18" in notification["message"]
    assert "https://ap.example:443" in notification["message"]
    await coordinator._async_update_data()
    assert notifications[notification_id] is notification

    # User dismissal remains respected on subsequent polls of the same version.
    persistent_notification.async_dismiss(coordinator.hass, notification_id)
    await coordinator._async_update_data()
    assert notification_id not in notifications

    client._session.post.return_value = response(
        state_response(
            {"ImageAvailable": "1", "ImageVersion": "V15.0.0.19"}, version="V12.8.0.7"
        )
    )
    await coordinator._async_update_data()
    assert "V15.0.0.19" in notifications[notification_id]["message"]

    # Missing data must not dismiss the notification for an already known update.
    client._session.post.return_value = response(state_response(version="V12.8.0.7"))
    await coordinator._async_update_data()
    assert notification_id in notifications

    client._session.post.return_value = response(
        state_response({"ImageAvailable": "0"}, version="V15.0.0.19")
    )
    await coordinator._async_update_data()
    assert notification_id not in notifications
    assert "other" in notifications


async def test_firmware_bell_notification_without_version_and_unknown_state(
    coordinator, client
):
    """A known update flag can notify without a version; unknown must not notify."""
    from homeassistant.components import persistent_notification

    notifications = persistent_notification._async_get_or_create_notifications(
        coordinator.hass
    )
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.return_value = response(state_response())
    await coordinator._async_update_data()
    assert not notifications
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "1"})
    )
    await coordinator._async_update_data()
    notification_id = f"{DOMAIN}_firmware_test-entry"
    assert "A firmware update" in notifications[notification_id]["message"]


async def test_install_firmware_uses_upgrade_command_and_verifies_reboot(client):
    """Match the AP web UI's download/flash sequence and verify installed firmware."""
    available = state_response(
        {"ImageAvailable": "1", "ImageVersion": "V15.0.0.18"}, version="V12.8.0.7"
    )
    client._session.post.side_effect = [
        response(available),
        response({"status": 0}),
        response({"status": 0, "percent": "20"}),
        response({"status": 0, "percent": "100"}),
        response(available),
        response({"status": 0, "percent": "50"}),
        response(available),
        response({"status": 0, "percent": "100"}),
        aiohttp.ClientConnectionError("rebooting"),
        response(state_response({"ImageAvailable": "0"}, version="V15.0.0.18")),
    ]
    with patch(
        "custom_components.netgear_wax.client_wax.FIRMWARE_PROGRESS_INTERVAL", 0
    ):
        await client.async_install_firmware("15.0.0.18")
    requests = [call.kwargs for call in client._session.post.call_args_list]
    commands = [
        json.loads(call["data"])
        for call in requests
        if call["url"].endswith("/LogFile")
    ]
    assert commands == [
        {"method": 7, "fwUpgrade": 0},
        {"method": 6, "fwPercent": 0},
        {"method": 6, "fwPercent": 0},
        {"method": 6, "fwPercent": 1},
        {"method": 6, "fwPercent": 1},
    ]
    assert all(call["headers"] == {"security": "old-token"} for call in requests)
    assert all(call["cookies"] == {"lhttpdsid": "old-cookie"} for call in requests)
    assert not client.firmware_install_in_progress


@pytest.mark.parametrize(
    "percent", [110, 111, 112, 113, 114, 115, 101, None, "bad", True]
)
async def test_install_firmware_surfaces_progress_errors_without_resending(
    client, percent
):
    """Progress failure codes must never repeat the firmware installation command."""
    client._session.post.side_effect = [
        response(state_response({"ImageAvailable": "1", "ImageVersion": "V15.0.0.18"})),
        response({"status": 0}),
        response({"status": 0, "percent": percent}),
    ]
    with patch(
        "custom_components.netgear_wax.client_wax.FIRMWARE_PROGRESS_INTERVAL", 0
    ):
        with pytest.raises(ValueError):
            await client.async_install_firmware("15.0.0.18")
    assert client._session.post.await_count == 3
    assert not client.firmware_install_in_progress


@pytest.mark.parametrize("status", [3, 4, 5, 112])
async def test_install_firmware_rejected_by_device_is_not_retried(client, status):
    """Download/format/flash/already-running errors from the start command propagate."""
    client._session.post.side_effect = [
        response(state_response({"ImageAvailable": "1", "ImageVersion": "V15.0.0.18"})),
        response({"status": status}),
    ]
    with pytest.raises(ValueError, match=f"status {status}"):
        await client.async_install_firmware("15.0.0.18")
    assert client._session.post.await_count == 2


async def test_install_firmware_rejects_stale_target_before_starting(client):
    """A firmware version different from the one shown in HA must not be installed."""
    client._session.post.return_value = response(
        state_response({"ImageAvailable": "1", "ImageVersion": "V16.0.0.1"})
    )
    with pytest.raises(ValueError, match="version changed"):
        await client.async_install_firmware("15.0.0.18")
    client._session.post.assert_awaited_once()


async def test_install_monitor_has_deadline_and_cancellation_releases_guard(client):
    """A hung upgrade is bounded, and duplicate requests are blocked while waiting."""
    client.async_get_state = AsyncMock(
        return_value=DeviceState(
            firmware_version="12.8.0.7",
            firmware_update_available=True,
            firmware_latest_version="15.0.0.18",
        )
    )
    client.async_post = AsyncMock(return_value={"status": 0, "percent": 0})
    with (
        patch("custom_components.netgear_wax.client_wax.FIRMWARE_PROGRESS_INTERVAL", 0),
        patch(
            "custom_components.netgear_wax.client_wax.FIRMWARE_INSTALL_TIMEOUT", 0.01
        ),
    ):
        with pytest.raises(ValueError, match="may still be upgrading"):
            await client.async_install_firmware("15.0.0.18")
    assert not client.firmware_install_in_progress
    client.async_post.reset_mock()
    task = asyncio.create_task(client.async_install_firmware("15.0.0.18"))
    await asyncio.sleep(0)
    assert client.firmware_install_in_progress
    with pytest.raises(ValueError, match="already in progress"):
        await client.async_install_firmware("15.0.0.18")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client.firmware_install_in_progress
    client.async_post.assert_awaited_once()


async def test_ha_install_action_calls_client_and_refreshes(coordinator):
    """HA's native Install action must use the advertised version and refresh state."""
    from custom_components.netgear_wax.update import NetgearFirmwareUpdate
    from homeassistant.exceptions import HomeAssistantError

    coordinator._state = DeviceState(
        device_name="AP",
        firmware_version="12.8.0.7",
        firmware_update_available=True,
        firmware_latest_version="V15.0.0.18",
    )
    coordinator.client.async_install_firmware = AsyncMock()
    coordinator.async_refresh = AsyncMock()
    entity = NetgearFirmwareUpdate(coordinator, SimpleNamespace())
    await entity.async_install(None, False)
    coordinator.client.async_install_firmware.assert_awaited_once_with("15.0.0.18")
    coordinator.async_refresh.assert_awaited_once()
    coordinator.client.async_install_firmware.side_effect = ValueError(
        "Firmware upgrade failed"
    )
    with pytest.raises(HomeAssistantError, match="Firmware upgrade failed"):
        await entity.async_install(None, False)
    assert entity._install_task is None
    with pytest.raises(HomeAssistantError, match="not supported"):
        await entity.async_install("other-version", False)
    with pytest.raises(HomeAssistantError, match="not supported"):
        await entity.async_install(None, True)


async def test_install_start_connection_failure_never_replays_command(client):
    """A connection loss after submission has an uncertain outcome, not a retry."""
    client._session.post.side_effect = [
        response(state_response({"ImageAvailable": "1", "ImageVersion": "V15.0.0.18"})),
        aiohttp.ClientConnectionError("connection closed"),
    ]
    with pytest.raises(aiohttp.ClientConnectionError):
        await client.async_install_firmware("15.0.0.18")
    assert client._session.post.await_count == 2
    assert not client.firmware_install_in_progress


async def test_background_firmware_check_is_skipped_during_install(coordinator, client):
    """Do not trigger a firmware-server check while the device is installing."""
    client._firmware_installing = True
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.return_value = response(state_response())
    await coordinator._async_update_data()
    client.check_for_firmware_updates.assert_not_awaited()
    assert coordinator._firmware_last_checked is None


async def test_ha_keeps_install_in_progress_and_cancels_monitor_on_unload(coordinator):
    """Use HA's native install wrapper and verify the in-progress state lifecycle."""
    from custom_components.netgear_wax.update import NetgearFirmwareUpdate

    coordinator._state = DeviceState(
        device_name="AP",
        firmware_version="12.8.0.7",
        firmware_update_available=True,
        firmware_latest_version="15.0.0.18",
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def install(version):
        started.set()
        await release.wait()

    coordinator.client.async_install_firmware = AsyncMock(side_effect=install)
    entity = NetgearFirmwareUpdate(coordinator, SimpleNamespace())
    entity.async_write_ha_state = Mock()
    task = asyncio.create_task(entity.async_install_with_progress(None, False))
    await started.wait()
    assert entity.state_attributes["in_progress"] is True
    entity._async_cancel_install()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert entity.state_attributes["in_progress"] is False
    assert entity._install_task is None


async def test_device_info_firmware_updates_after_upgrade(coordinator, client):
    """Refresh the actual HA device registry after HA or web-UI firmware upgrades."""
    from types import MappingProxyType
    from homeassistant.config_entries import ConfigEntries, ConfigEntry
    from homeassistant.helpers import device_registry as dr

    hass = coordinator.hass
    hass.config_entries = ConfigEntries(hass, {})
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    entry = ConfigEntry(
        entry_id="test-entry",
        data={},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        title="AP",
        unique_id="test-mac",
        version=1,
        **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "test-mac")},
        manufacturer="Netgear",
        model="WBE710",
        name="AP",
        sw_version="V12.8.1.2",
    )
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "other-mac")},
        sw_version="V12.8.1.2",
    )
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.return_value = response(state_response(version="V15.0.0.18"))
    with patch.object(
        registry, "async_update_device", wraps=registry.async_update_device
    ) as update:
        await coordinator._async_update_data()
        assert registry.async_get(device.id).sw_version == "V15.0.0.18"
        assert registry.async_get(other.id).sw_version == "V12.8.1.2"
        update.assert_called_once_with(device.id, sw_version="V15.0.0.18")
        update.reset_mock()
        await coordinator._async_update_data()
        update.assert_not_called()
        # Missing/blank versions must never replace the last known registry value.
        client._session.post.return_value = response(state_response(version=""))
        await coordinator._async_update_data()
        assert registry.async_get(device.id).sw_version == "V15.0.0.18"
        update.assert_not_called()


async def test_first_refresh_does_not_create_device_registry_entry(coordinator, client):
    """Initial setup must leave device creation to the entity platform."""
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(coordinator.hass)
    client.check_for_firmware_updates = AsyncMock()
    client._session.post.return_value = response(state_response(version="V15.0.0.18"))
    with patch.object(
        registry, "async_update_device", wraps=registry.async_update_device
    ) as update:
        await coordinator._async_update_data()
    assert not registry.devices
    update.assert_not_called()


async def test_client_poll_cadence_and_failed_list_preservation(coordinator, client):
    """A failed optional list never disconnects clients or fails AP status."""
    client.check_for_firmware_updates = AsyncMock()
    client.async_get_state = AsyncMock(return_value=DeviceState(device_name="AP"))
    previous = [Mock(mac_address="00:11:22:33:44:55")]
    client.async_get_wireless_clients = AsyncMock(
        side_effect=[previous, TimeoutError(), []]
    )
    coordinator._clients_interval = 300
    with patch("custom_components.netgear_wax.time.monotonic", return_value=100):
        await coordinator._async_update_data()
    with patch("custom_components.netgear_wax.time.monotonic", return_value=160):
        await coordinator._async_update_data()
    assert client.async_get_wireless_clients.await_count == 1
    with patch("custom_components.netgear_wax.time.monotonic", return_value=400):
        await coordinator._async_update_data()
    assert coordinator.get_wireless_clients() == previous
    with patch("custom_components.netgear_wax.time.monotonic", return_value=460):
        await coordinator._async_update_data()
    assert client.async_get_wireless_clients.await_count == 2
    with patch("custom_components.netgear_wax.time.monotonic", return_value=700):
        await coordinator._async_update_data()
    assert coordinator.get_wireless_clients() == []


@pytest.mark.parametrize(
    "method",
    ["check_for_firmware_updates", "async_get_state", "async_get_wireless_clients"],
)
async def test_rejected_credentials_trigger_ha_reauth(coordinator, client, method):
    from homeassistant.exceptions import ConfigEntryAuthFailed

    client.check_for_firmware_updates = AsyncMock()
    client.async_get_state = AsyncMock(return_value=DeviceState())
    setattr(
        client, method, AsyncMock(side_effect=NetgearAuthenticationError("Rejected"))
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize("code", [26, 27])
async def test_login_device_rejection_without_cookie_is_auth_failure(client, code):
    client._session.get.return_value = response()
    client._session.post.return_value = response(
        {"status": 1, "data": {"err_code": code}}
    )
    with pytest.raises(NetgearAuthenticationError):
        await client.async_login()


async def test_overlapping_refreshes_are_serialized(coordinator, client):
    """A second refresh cannot interleave requests in the AP session."""
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    maximum = 0

    async def state(**kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        entered.set()
        await release.wait()
        active -= 1
        return DeviceState(stats={})

    client.async_get_state = AsyncMock(side_effect=state)
    client.check_for_firmware_updates = AsyncMock()
    first = asyncio.create_task(coordinator._async_update_data())
    await entered.wait()
    second = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert maximum == 1
    assert client.async_get_state.await_count == 2


async def test_initial_auth_failure_surfaces_after_background_refresh(setup_env):
    """The startup retry cache must preserve HA's reauthentication signal."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    hass, entry = setup_env
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    coordinator = FakeCoordinator.instances[0]
    coordinator.last_update_success = False
    coordinator.last_exception = ConfigEntryAuthFailed("Rejected")
    coordinator.release.set()
    with pytest.raises(ConfigEntryAuthFailed):
        await async_setup_entry(hass, entry)
    coordinator.async_stop.assert_awaited_once()
    assert entry.entry_id not in hass.data[DOMAIN]["pending_setup"]


async def test_reboot_uses_web_ui_command_and_invalidates_session(client):
    client._session.post.return_value = response({"status": "0"})
    await client.async_reboot()
    call = client._session.post.call_args
    assert call.kwargs["url"] == "https://ap.example:443/reboot"
    assert json.loads(call.kwargs["data"]) == {"reboot": 1}
    assert call.kwargs["headers"]["security"]
    assert client._lhttpdsid == client._security_token == ""


@pytest.mark.parametrize("failure", ["rejected", "connection", "timeout"])
async def test_reboot_does_not_retry_uncertain_or_failed_commands(client, failure):
    client._session.post.return_value = response({"status": "1"})
    if failure != "rejected":
        client._session.post.side_effect = (
            TimeoutError() if failure == "timeout" else aiohttp.ClientConnectionError()
        )
    with pytest.raises((ValueError, aiohttp.ClientError, TimeoutError)):
        await client.async_reboot()
    client._session.post.assert_awaited_once()
    assert client._lhttpdsid


async def test_reboot_button_identity_and_firmware_guard(coordinator, client):
    from homeassistant.components.button import ButtonDeviceClass
    from homeassistant.const import EntityCategory
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.netgear_wax.button import (
        NetgearRebootButton,
        async_setup_entry,
    )

    coordinator._state = DeviceState(device_name="AP")
    entry = SimpleNamespace(entry_id="test-entry")
    coordinator.hass.data[DOMAIN] = {entry.entry_id: coordinator}
    add = Mock()
    await async_setup_entry(coordinator.hass, entry, add)
    button = add.call_args.args[0][0]
    assert isinstance(button, NetgearRebootButton)
    assert button.unique_id == "test-mac_reboot"
    assert button.device_class == ButtonDeviceClass.RESTART
    assert button.entity_category == EntityCategory.CONFIG
    assert not button.should_poll
    client.async_reboot = AsyncMock()
    await button.async_press()
    client.async_reboot.assert_awaited_once()
    client._firmware_installing = True
    with pytest.raises(HomeAssistantError, match="firmware installation"):
        await button.async_press()
    assert client.async_reboot.await_count == 1
    client._firmware_installing = False
    client.async_reboot.side_effect = TimeoutError()
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        await button.async_press()
    assert not button._pressing


async def test_firmware_bell_preference_does_not_hide_update_entity(coordinator):
    from homeassistant.components import persistent_notification as pn
    from custom_components.netgear_wax.update import NetgearFirmwareUpdate

    coordinator._state = DeviceState(
        device_name="AP",
        firmware_version="1",
        firmware_update_available=True,
        firmware_latest_version="2",
    )
    coordinator._async_notify_firmware_update()
    notifications = pn._async_get_or_create_notifications(coordinator.hass)
    assert f"{DOMAIN}_firmware_test-entry" in notifications
    coordinator._firmware_notifications_enabled = False
    coordinator._async_notify_firmware_update()
    assert f"{DOMAIN}_firmware_test-entry" not in notifications
    assert coordinator._dismissed_firmware_versions == set()
    assert NetgearFirmwareUpdate(coordinator, SimpleNamespace()).latest_version == "2"
    coordinator._firmware_notifications_enabled = True
    coordinator._async_notify_firmware_update()
    assert f"{DOMAIN}_firmware_test-entry" in notifications


@pytest.mark.parametrize("dismiss_all", [False, True])
async def test_dismissed_versions_survive_new_coordinator_and_remain_per_ap(
    coordinator, dismiss_all
):
    from homeassistant.components import persistent_notification as pn

    coordinator._state = DeviceState(
        device_name="AP", firmware_update_available=True, firmware_latest_version="V2"
    )
    coordinator._async_notify_firmware_update()
    pn.async_create(coordinator.hass, "Unrelated", notification_id="unrelated")
    if dismiss_all:
        pn.async_dismiss_all(coordinator.hass)
    else:
        pn.async_dismiss(coordinator.hass, "unrelated")
        assert not coordinator._dismissed_firmware_versions
        pn.async_dismiss(coordinator.hass, f"{DOMAIN}_firmware_test-entry")
    await coordinator.async_shutdown()
    saved = coordinator._notification_store.async_save.call_args.args[0]
    assert saved == {"dismissed_versions": ["2"]}
    with patch("custom_components.netgear_wax.async_get_clientsession"):
        restarted = NetgearDataUpdateCoordinator(
            coordinator.hass, "ap.example", 443, "admin", "pw", "test-mac", "test-entry"
        )
    restarted._notification_store.async_load = AsyncMock(return_value=saved)
    restarted.client.async_get_state = AsyncMock(return_value=coordinator._state)
    restarted.client.async_get_ssids = AsyncMock(return_value=[])
    restarted.client.async_get_wireless_clients = AsyncMock(return_value=[])
    restarted.client.check_for_firmware_updates = AsyncMock()
    try:
        await restarted._async_update_data()
        notifications = pn._async_get_or_create_notifications(coordinator.hass)
        assert f"{DOMAIN}_firmware_test-entry" not in notifications
        restarted._state = DeviceState(
            device_name="AP",
            firmware_update_available=True,
            firmware_latest_version="3",
        )
        restarted._async_notify_firmware_update()
        assert f"{DOMAIN}_firmware_test-entry" in notifications
    finally:
        restarted._unsub_logbook_ready()
        await restarted.async_shutdown()


async def test_automatic_notification_clear_does_not_persist_dismissal(coordinator):
    from homeassistant.components import persistent_notification as pn

    coordinator._state = DeviceState(
        device_name="AP", firmware_update_available=True, firmware_latest_version="2"
    )
    coordinator._async_notify_firmware_update()
    coordinator._state.firmware_update_available = False
    coordinator._async_notify_firmware_update()
    assert not pn._async_get_or_create_notifications(coordinator.hass)
    assert not coordinator._dismissed_firmware_versions
    coordinator._notification_store.async_delay_save.assert_not_called()


async def test_firmware_dismissal_storage_round_trip(coordinator):
    """Write through HA's real Store and read it back from disk."""
    from homeassistant.components import persistent_notification as pn
    from homeassistant.helpers.storage import Store

    assert asyncio.get_running_loop() is coordinator.hass.loop
    coordinator._notification_store = Store(
        coordinator.hass, 1, "netgear_wax.test-dismissal"
    )
    coordinator._state = DeviceState(
        device_name="AP", firmware_update_available=True, firmware_latest_version="V2"
    )
    coordinator._async_notify_firmware_update()
    pn.async_dismiss(coordinator.hass, f"{DOMAIN}_firmware_test-entry")

    async def execute(target, *args):
        return target(*args)

    # Bare HA tests do not start its executor lifecycle; exercise real Store
    # serialization and disk I/O with an inline executor adapter.
    with patch.object(coordinator.hass, "async_add_executor_job", new=execute):
        await coordinator.async_shutdown()
        saved = await Store(
            coordinator.hass, 1, "netgear_wax.test-dismissal"
        ).async_load()
    assert saved == {"dismissed_versions": ["2"]}
    assert Path(coordinator._notification_store.path).is_file()


async def test_wac104_coordinator_reads_without_firmware_commands(coordinator):
    from custom_components.netgear_wax.client_wac104 import NetgearWac104Client
    from tests.test_wac104 import make_client, STATUS, HEADER

    adapter = make_client(["Model=WAC104\n", STATUS, HEADER + "</table>"])
    assert isinstance(adapter, NetgearWac104Client)
    adapter._radio_form = AsyncMock(
        return_value=(
            "/setup.cgi",
            {"h_enable_ap": "enable", "h_enable_ap_an": "disable"},
        )
    )
    adapter._read_statistics = AsyncMock(return_value={})
    coordinator.client = adapter
    coordinator._device_type = "wac104"
    adapter.check_for_firmware_updates = AsyncMock()
    await coordinator._async_update_data()
    adapter.check_for_firmware_updates.assert_awaited_once()
    assert len(coordinator.get_ssids()) == 2
    assert coordinator.get_model() == "WAC104"
    assert coordinator.total_number_of_devices() == 0
    assert coordinator.get_firmware_version() == "V1.0.4.21"
    assert coordinator.get_configuration_url() == "http://ap.example:443"


async def test_wac104_constructor_selects_its_client(coordinator):
    with (
        patch("custom_components.netgear_wax.async_get_clientsession"),
        patch("custom_components.netgear_wax.async_create_clientsession"),
        patch("custom_components.netgear_wax.NetgearWac104Client") as wac,
        patch("custom_components.netgear_wax.NetgearWaxClient") as wax,
    ):
        entry = NetgearDataUpdateCoordinator(
            coordinator.hass,
            "192.0.2.10",
            80,
            "admin",
            "secret",
            "test-mac",
            "wac-entry",
            device_type="wac104",
        )
    try:
        wac.assert_called_once()
        wax.assert_not_called()
        assert entry.get_configuration_url() == "http://192.0.2.10:80"
    finally:
        entry._unsub_logbook_ready()
        await entry.async_shutdown()


async def test_wax220_coordinator_uses_its_adapter_without_firmware_commands(
    coordinator,
):
    from tests.test_wax220 import make_client, LOGIN_JS, STATE_HTML, STATE_JS, CLIENT_JS

    adapter = make_client(
        ["login", LOGIN_JS, STATE_HTML, STATE_JS, CLIENT_JS],
        [{"status": 0}, {"wifinets": []}],
    )
    coordinator.client = adapter
    coordinator._device_type = "wax220"
    adapter.check_for_firmware_updates = AsyncMock()
    await coordinator._async_update_data()
    adapter.check_for_firmware_updates.assert_not_called()
    assert coordinator.get_model() == "WAX220"
    assert coordinator.total_number_of_devices() == 0
    assert coordinator.get_configuration_url() == "https://ap.example:443"


async def test_wax220_constructor_selects_the_correct_client(coordinator):
    with (
        patch("custom_components.netgear_wax.async_get_clientsession"),
        patch("custom_components.netgear_wax.async_create_clientsession"),
        patch("custom_components.netgear_wax.NetgearWax220Client") as wax220,
        patch("custom_components.netgear_wax.NetgearWaxClient") as wax,
    ):
        entry = NetgearDataUpdateCoordinator(
            coordinator.hass,
            "192.0.2.10",
            443,
            "admin",
            "secret",
            "test-mac",
            "wax220-entry",
            device_type="wax220",
        )
    try:
        wax220.assert_called_once()
        wax.assert_not_called()
    finally:
        entry._unsub_logbook_ready()
        await entry.async_shutdown()


@pytest.mark.parametrize(
    "family,client_name,model",
    [
        ("wax214", "NetgearWax214Client", "WAX214"),
        ("wax214v2", "NetgearWax214V2Client", "WAX214v2"),
    ],
)
async def test_wax214_revisions_select_correct_adapter(
    coordinator, family, client_name, model
):
    with (
        patch("custom_components.netgear_wax.async_get_clientsession"),
        patch("custom_components.netgear_wax.async_create_clientsession"),
        patch(f"custom_components.netgear_wax.{client_name}") as factory,
        patch("custom_components.netgear_wax.NetgearWaxClient") as wax,
    ):
        entry = NetgearDataUpdateCoordinator(
            coordinator.hass,
            "192.0.2.10",
            443,
            "admin",
            "secret",
            "test-mac",
            "wax214-entry",
            device_type=family,
        )
    try:
        factory.assert_called_once()
        wax.assert_not_called()
        assert entry.get_configuration_url() == "https://192.0.2.10:443"
    finally:
        entry._unsub_logbook_ready()
        await entry.async_shutdown()


async def test_original_wax214_coordinator_never_issues_firmware_commands(coordinator):
    from tests.test_wax214 import make_client, response, login_response, STATUS

    adapter = make_client(
        [
            response(STATUS),
            response("[[1, 3, 3, 3]]"),
            response("[]"),
            response({"uptime": 123}),
            response({"wifinets": []}),
            response({"info": []}),
        ],
        [login_response()],
    )
    coordinator.client = adapter
    coordinator._device_type = "wax214"
    adapter.check_for_firmware_updates = AsyncMock()
    await coordinator._async_update_data()
    adapter.check_for_firmware_updates.assert_not_called()
    assert coordinator.get_model() == "WAX214"
    assert coordinator.total_number_of_devices() == 0
    assert coordinator.get_firmware_version() == "2.1.1.3"


async def test_client_presence_platform_is_disabled_by_default(setup_env):
    hass, entry = setup_env
    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(hass, entry)
    FakeCoordinator.instances[0].release.set()
    await async_setup_entry(hass, entry)
    assert "device_tracker" not in FakeCoordinator.instances[0].platforms
    assert all(
        "device_tracker" not in call.args[1]
        for call in hass.config_entries.async_forward_entry_setups.call_args_list
    )


async def test_presence_receives_only_fresh_client_lists_and_explicit_failures(
    coordinator, client
):
    from custom_components.netgear_wax.const import DATA_PRESENCE
    from tests.test_presence import client as wireless_client

    manager = Mock()
    coordinator.hass.data.setdefault(DOMAIN, {})[DATA_PRESENCE] = manager
    client.check_for_firmware_updates = AsyncMock()
    client.async_get_state = AsyncMock(return_value=DeviceState(stats={}))
    client.async_get_wireless_clients = AsyncMock(return_value=[wireless_client()])
    with patch("custom_components.netgear_wax.time.monotonic", return_value=1000):
        await coordinator._async_update_data()
    manager.update_source.assert_called_once_with(coordinator, True)
    assert coordinator._clients_last_success == 1000
    manager.update_source.reset_mock()
    with patch("custom_components.netgear_wax.time.monotonic", return_value=1010):
        await coordinator._async_update_data()
    manager.update_source.assert_not_called()  # A cached client list is not a new sighting.
    client.async_get_wireless_clients.side_effect = TimeoutError()
    with patch("custom_components.netgear_wax.time.monotonic", return_value=1060):
        await coordinator._async_update_data()
    manager.update_source.assert_called_once_with(coordinator, False)
    assert coordinator._clients_last_success == 1000
    assert len(coordinator.get_wireless_clients()) == 1
    manager.update_source.reset_mock()
    client.async_get_state.side_effect = ValueError("Offline")
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    manager.update_source.assert_called_once_with(coordinator, False)
    manager.update_source.reset_mock()
    await coordinator.async_shutdown()
    manager.update_source.assert_called_once_with(coordinator, False)


async def test_wac104_statistic_entities_use_correct_units_and_missing_data(
    coordinator,
):
    from custom_components.netgear_wax.client import InterfaceStatistics
    from custom_components.netgear_wax.sensor import NetgearInterfaceStatisticSensor
    from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

    coordinator._state = DeviceState(
        device_name="WAC104",
        interface_stats={"lan": InterfaceStatistics(100, 200, 10.5, 20)},
    )
    packets = NetgearInterfaceStatisticSensor(
        coordinator, SimpleNamespace(), "lan", "tx_packets"
    )
    rate = NetgearInterfaceStatisticSensor(
        coordinator, SimpleNamespace(), "lan", "rx_rate"
    )
    assert packets.native_value == 100
    assert packets.native_unit_of_measurement == "packets"
    assert packets.state_class == SensorStateClass.TOTAL_INCREASING
    assert rate.native_value == 20
    assert rate.native_unit_of_measurement == "B/s"
    assert rate.device_class == SensorDeviceClass.DATA_RATE
    assert rate.state_class == SensorStateClass.MEASUREMENT
    coordinator._state.interface_stats = {}
    assert rate.native_value is None
    assert packets.native_value is None


async def test_repeated_shutdown_unsubscribes_notifications_once(
    coordinator, client, caplog
):
    unsubscribe = Mock(wraps=coordinator._unsub_notifications)
    coordinator._unsub_notifications = unsubscribe
    await coordinator.async_shutdown()
    await coordinator.async_shutdown()
    unsubscribe.assert_called_once()
    assert "Unable to remove unknown dispatcher" not in caplog.text


async def test_device_info_includes_serial_number(coordinator, client):
    from custom_components.netgear_wax.entity import NetgearBaseEntity

    coordinator._state = DeviceState(serial_number="test-serial")
    entity = NetgearBaseEntity(coordinator, SimpleNamespace(entry_id="entry"))
    assert entity.device_info["serial_number"] == "test-serial"


async def test_read_only_session_survives_shutdown_until_logout(coordinator):
    """Pending setup retries own the session until the coordinator is stopped."""
    session = Mock()
    with patch(
        "custom_components.netgear_wax.async_create_clientsession", return_value=session
    ) as factory:
        entry = NetgearDataUpdateCoordinator(
            coordinator.hass,
            "ap.example",
            443,
            "admin",
            "secret",
            "mac",
            "readonly-session",
            device_type="wax214v2",
        )
    assert factory.call_args.kwargs["auto_cleanup"] is False
    assert isinstance(factory.call_args.kwargs["cookie_jar"], aiohttp.DummyCookieJar)
    entry.client.async_logout = AsyncMock()
    await entry.async_shutdown()
    session.detach.assert_not_called()
    await entry.async_stop({})
    entry.client.async_logout.assert_awaited_once()
    session.detach.assert_called_once()


@pytest.mark.parametrize("bands", [("wlan1",), ("wlan1", "wlan2")])
async def test_wbe710_disabled_profile_survives_restart(coordinator, bands):
    """Exercise the HA switch, disk storage and the real multi-radio request."""
    from custom_components.netgear_wax.switch import NetgearSsidBinarySwitch

    client = coordinator.client
    state = DeviceState(model="WBE710", mac_address="mac", serial_number="serial")
    client.async_get_state = AsyncMock(return_value=state)
    client.check_for_firmware_updates = AsyncMock()
    live = [
        client.load_wlan(
            "SSID4",
            band,
            {
                "vap3": {
                    "ssid": "Test",
                    "vapProfileStatus": 1,
                    "presharedKey": "do-not-store",
                }
            },
        )[0]
        for band in bands
    ]
    client.async_get_ssids.return_value = live

    async def post(data):
        payload = json.loads(data)["system"]["wlanSettings"]["wlanSettingTable"][
            "ssidSetDetails"
        ]["SSID4"]
        assert set(payload) == set(bands)
        client.async_get_ssids.return_value = (
            live if payload["wlan1"]["vap3"]["vapProfileStatus"] == "1" else []
        )
        return {"status": 0}

    client.async_post = AsyncMock(side_effect=post)

    async def execute(target, *args):
        return target(*args)

    with (
        patch.object(coordinator.hass, "async_add_executor_job", new=execute),
        patch("custom_components.netgear_wax.wbe710.asyncio.sleep", new=AsyncMock()),
    ):
        await coordinator._async_fetch_data()
        switch = NetgearSsidBinarySwitch(coordinator, None, live[0])
        await switch.async_turn_off()
        assert not switch.is_on
        saved = Path(coordinator.disabled_profiles.store.path)
        assert "do-not-store" not in saved.read_text()
        coordinator.disabled_profiles = None
        await coordinator._async_fetch_data()
        assert len(coordinator.get_ssids()) == len(bands)
        restored = NetgearSsidBinarySwitch(
            coordinator, None, coordinator.get_ssids()[0]
        )
        assert restored.unique_id == switch.unique_id
        assert not restored.is_on
        await restored.async_turn_on()
        assert restored.is_on
        assert client.async_post.await_count == 2
        assert not coordinator.disabled_profiles.saved


@pytest.mark.parametrize(
    "case", ["renamed", "moved", "radio", "replacement", "failed", "timeout"]
)
async def test_wbe710_rejects_stale_or_unverified_changes(coordinator, case):
    from custom_components.netgear_wax.wbe710 import DisabledProfiles

    profiles = DisabledProfiles(coordinator.hass, "test")
    profiles.store.async_load = AsyncMock(
        return_value={
            "device": ["mac", "serial"],
            "radios": [["SSID4", "Test", "wlan1", "vap3"]],
        }
    )
    profiles.store.async_save = AsyncMock()
    state = DeviceState(model="WBE710", mac_address="mac", serial_number="serial")
    await profiles.merge(state, [])
    client = coordinator.client
    client.async_get_state = AsyncMock(return_value=state)
    client.async_enable_ssid = AsyncMock()
    if case == "replacement":
        state.serial_number = "different"
    if case == "failed":
        client.async_get_ssids.side_effect = TimeoutError
    if case in ("renamed", "moved", "radio"):
        client.async_get_ssids.return_value = client.load_wlan(
            "SSID4" if case == "renamed" else "SSID2",
            "wlan1",
            {
                "vap1" if case == "moved" else "vap3": {
                    "ssid": "Test" if case == "moved" else "Other",
                    "vapProfileStatus": 1,
                }
            },
        )
    with (
        patch("custom_components.netgear_wax.wbe710.asyncio.sleep", new=AsyncMock()),
        pytest.raises((ValueError, TimeoutError)),
    ):
        await profiles.change(client, "SSID4", "Test", True)
    assert client.async_enable_ssid.await_count == int(case == "timeout")


async def test_wbe710_scheduled_ssid_returns_after_startup(coordinator):
    """An overnight restart must not strand a switch after the morning schedule."""
    from custom_components.netgear_wax.switch import async_setup_entry as setup_switches

    entry = Mock(entry_id="scheduled")
    coordinator.hass.data[DOMAIN] = {entry.entry_id: coordinator}
    coordinator._state = DeviceState(
        model="WBE710", mac_address="mac", serial_number="serial"
    )
    coordinator.disabled_profiles = Mock()
    coordinator._ssids = []
    entities = []
    await setup_switches(coordinator.hass, entry, entities.extend)
    unsubscribe = entry.async_on_unload.call_args.args[0]
    initial = len(entities)
    radios = [
        coordinator.client.load_wlan(
            "SSID5", band, {"vap4": {"ssid": "Scheduled", "vapProfileStatus": 1}}
        )[0]
        for band in ("wlan1", "wlan2")
    ]
    coordinator._ssids = radios
    coordinator.last_update_success = False
    coordinator.async_update_listeners()
    assert len(entities) == initial
    coordinator.last_update_success = True
    coordinator.async_update_listeners()
    assert len(entities) == initial + 1
    switch = entities[-1]
    assert switch.unique_id == f"{coordinator.get_mac()}_SSID5"
    assert switch.is_on
    coordinator._ssids = []
    coordinator.async_update_listeners()
    assert not switch.is_on
    coordinator._ssids = radios
    coordinator.async_update_listeners()
    assert switch.is_on
    assert len(entities) == initial + 1
    unsubscribe()
    coordinator._ssids = coordinator.client.load_wlan(
        "SSID6", "wlan1", {"vap5": {"ssid": "Another", "vapProfileStatus": 1}}
    )
    coordinator.async_update_listeners()
    assert len(entities) == initial + 1
