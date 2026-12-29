"""Cross-AP presence behavior with a deterministic clock and real HA entities."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant

from custom_components.netgear_wax.client import WirelessClient
from custom_components.netgear_wax.const import DATA_PRESENCE, DOMAIN
from custom_components.netgear_wax.device_tracker import NetgearClientTracker
from custom_components.netgear_wax.presence import ClientPresence

pytestmark = pytest.mark.asyncio
MAC = "aa:bb:cc:dd:ee:ff"
OTHER = "00:11:22:33:44:55"


def client(mac=MAC, hostname="Phone"):
    return WirelessClient(mac, "192.0.2.20", hostname, "Home WiFi", "wlan1", "", "")


@pytest_asyncio.fixture
async def env(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entries = {
        name: SimpleNamespace(entry_id=name, disabled_by=None, domain=DOMAIN)
        for name in ("a", "b")
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: list(entries.values())
    )
    hass.data[DOMAIN] = {}
    now = [1000.0]
    timers = []

    def schedule(hass, delay, callback):
        cancel = Mock()
        timers.append((delay, callback, cancel))
        return cancel

    with patch(
        "custom_components.netgear_wax.presence.async_call_later", side_effect=schedule
    ):
        manager = ClientPresence(hass, clock=lambda: now[0])
        hass.data[DOMAIN][DATA_PRESENCE] = manager

        def publish(ap, clients, reliable=True):
            coordinator = SimpleNamespace(
                _entry_id=ap,
                _clients_last_success=now[0],
                _clients_interval=60,
                update_interval=timedelta(seconds=60),
                clients_last_updated=f"seen-{now[0]}",
                _initialized=True,
                get_wireless_clients=lambda: clients,
                get_device_name=lambda: f"AP {ap}",
                get_mac=lambda: f"mac-{ap}",
            )
            manager.update_source(coordinator, reliable)
            return coordinator

        yield SimpleNamespace(
            hass=hass,
            manager=manager,
            now=now,
            entries=entries,
            publish=publish,
            timers=timers,
        )
        manager.close()


async def test_roaming_has_one_identity_and_no_away_transition(env):
    manager = env.manager
    env.publish("a", [client()])
    env.publish("b", [])
    assert manager.claim(MAC, "a", 180)
    tracker = NetgearClientTracker(manager, MAC, "a")
    assert tracker.state == "home"
    assert tracker.available
    assert tracker.source_type == "router"
    assert not tracker.should_poll
    assert tracker.entity_registry_enabled_default
    assert tracker.mac_address == MAC
    assert tracker.extra_state_attributes["access_point"] == "AP a"
    identity = tracker.unique_id
    states = []
    manager.clients[MAC].callbacks.add(lambda: states.append(tracker.state))
    env.now[0] += 60
    env.publish("a", [])
    assert tracker.extra_state_attributes["pending_disconnect"]
    assert tracker.state == "home"
    env.now[0] += 60
    env.publish("b", [client()])
    assert tracker.unique_id == identity
    assert tracker.state == "home"
    assert tracker.extra_state_attributes["access_point"] == "AP b"
    assert not tracker.extra_state_attributes["pending_disconnect"]
    assert "not_home" not in states
    assert not manager.claim(MAC, "b", 180)
    assert len(manager.clients) == 1


async def test_confirmed_disconnect_waits_full_grace_and_uses_timer(env):
    env.publish("a", [client()])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    env.now[0] += 10
    env.publish("a", [])
    assert tracker.state == "home"
    assert env.timers[-1][0] == 30
    env.now[0] += 29
    env.manager.refresh()
    assert tracker.state == "home"
    env.now[0] += 1
    env.timers[-1][1](None)
    assert tracker.available
    assert tracker.state == "not_home"
    env.publish("b", [client()])
    assert tracker.state == "home"


async def test_failed_or_stale_ap_cannot_be_used_to_infer_away(env):
    env.publish("a", [client()])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    env.publish("a", [], reliable=False)
    env.now[0] += 40
    env.manager.refresh()
    assert not tracker.available
    assert tracker.is_connected  # Last known home, not a false departure.
    env.publish("b", [client()])
    assert tracker.available
    assert tracker.state == "home"
    # Even a previously positive cached list must expire without successful reads.
    env.now[0] += 211
    env.manager.refresh()
    assert not tracker.available
    assert tracker.is_connected


async def test_missing_startup_ap_blocks_absence_but_not_positive_sighting(env):
    env.publish("a", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    assert not tracker.available  # AP b has not completed a client read yet.
    env.publish("a", [client()])
    assert tracker.available
    assert tracker.state == "home"


async def test_failed_read_during_grace_requires_new_confirmation(env):
    env.publish("a", [client()])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    env.publish("a", [])
    env.now[0] += 20
    env.publish("b", [], reliable=False)
    assert not tracker.available
    env.now[0] += 40
    env.publish("b", [])
    assert tracker.state == "home"
    assert tracker.available
    env.now[0] += 30
    env.manager.refresh()
    assert tracker.state == "not_home"


async def test_disabled_ap_is_excluded_and_unselected_clients_have_no_entities(env):
    env.publish("a", [client(), client(OTHER, "Laptop")])
    env.entries["b"].disabled_by = "user"
    env.manager.claim(MAC, "a", 0)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    assert tracker.state == "home"
    assert OTHER not in env.manager.clients
    env.publish("a", [])
    assert tracker.available
    assert tracker.state == "not_home"


async def test_last_tracker_release_cancels_timer_and_dispatcher(env):
    env.publish("a", [client()])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    cancel = env.timers[-1][2]
    env.manager.release(MAC, "a")
    cancel.assert_called_once()
    assert DATA_PRESENCE not in env.hass.data[DOMAIN]
    assert env.manager._closed
    env.manager.close()  # Repeated cleanup is harmless.


async def test_latest_ap_and_last_seen_are_not_refreshed_by_cached_reads(env):
    env.publish("a", [client()])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    seen = tracker.extra_state_attributes["last_seen"]
    env.now[0] += 5
    env.manager.refresh()
    assert tracker.extra_state_attributes["last_seen"] == seen
    env.publish("b", [client()])
    assert tracker.extra_state_attributes["access_point"] == "AP b"
    assert tracker.extra_state_attributes["last_seen"] != seen
    assert tracker.ip_address == "192.0.2.20"
    assert tracker.name == "Phone"


async def test_platform_adds_only_selected_clients_and_unload_releases_them(env):
    from custom_components.netgear_wax.device_tracker import async_setup_entry

    env.publish("a", [client(), client(OTHER, "Laptop")])
    env.publish("b", [])
    cleanup = []
    entry = SimpleNamespace(
        entry_id="a", options={"tracked_clients": [MAC]}, async_on_unload=cleanup.append
    )
    add = Mock()
    await async_setup_entry(env.hass, entry, add)
    entities = add.call_args.args[0]
    assert len(entities) == 1
    assert entities[0].unique_id == f"netgear_client_{MAC}"
    assert OTHER not in env.manager.clients
    for callback in cleanup:
        callback()
    assert not env.manager.clients
    assert DATA_PRESENCE not in env.hass.data[DOMAIN]


async def test_restore_home_applies_grace_instead_of_an_immediate_away(env):
    from unittest.mock import AsyncMock

    env.publish("a", [])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    tracker.async_get_last_state = AsyncMock(
        return_value=SimpleNamespace(state="home", attributes={"last_seen": "previous"})
    )
    tracker.async_write_ha_state = Mock()
    await tracker.async_added_to_hass()
    assert tracker.state == "home"
    assert tracker.available
    assert tracker.extra_state_attributes["last_seen"] == "previous"
    assert tracker.extra_state_attributes["pending_disconnect"]
    env.now[0] += 30
    env.manager.refresh()
    assert tracker.state == "not_home"
    tracker.async_write_ha_state.assert_called()


async def test_restore_outage_state_retains_last_home_without_assuming_away(env):
    from unittest.mock import AsyncMock

    env.publish("a", [])
    env.manager.claim(MAC, "a", 30)
    tracker = NetgearClientTracker(env.manager, MAC, "a")
    tracker.async_get_last_state = AsyncMock(
        return_value=SimpleNamespace(
            state="unavailable",
            attributes={"last_seen": "before-outage", "last_known_connected": True},
        )
    )
    await tracker.async_added_to_hass()
    assert not tracker.available  # AP b still lacks a successful snapshot.
    assert tracker.is_connected
    assert tracker.extra_state_attributes["last_known_connected"] is True


async def test_new_manager_seeds_already_polled_aps(env):
    source = env.publish("a", [client()])
    source._presence_source = True
    source._client_source_reliable = True
    env.hass.data[DOMAIN]["a"] = source
    env.manager.close()
    manager = ClientPresence(env.hass, clock=lambda: env.now[0])
    try:
        manager.claim(MAC, "a", 30)
        assert manager.clients[MAC].available
        assert manager.clients[MAC].connected
    finally:
        manager.close()


async def test_tracking_keeps_loaded_ap_polling_until_tracking_is_unloaded(env):
    source = env.publish("a", [client()])
    source.config_entry = object()
    source._presence_source_active = True
    unsubscribe = Mock()
    source.async_add_listener = Mock(return_value=unsubscribe)
    env.manager.update_source(source, True)
    env.manager.claim(MAC, "a", 30)
    source.async_add_listener.assert_called_once()
    env.manager.update_source(source, False)
    unsubscribe.assert_not_called()  # A temporary failure must keep normal retry polling.
    env.manager.release(MAC, "a")
    unsubscribe.assert_called_once()


async def test_coordinator_shutdown_releases_presence_polling_listener(env):
    source = env.publish("a", [client()])
    source.config_entry = object()
    source._presence_source_active = True
    unsubscribe = Mock()
    source.async_add_listener = Mock(return_value=unsubscribe)
    env.manager.update_source(source, True)
    source._presence_source_active = False
    env.manager.update_source(source, False)
    unsubscribe.assert_called_once()
    assert not env.manager._polling
    assert not env.manager.sources["a"].reliable


async def test_ha_stop_cancels_presence_resources(env):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    env.publish("a", [client()])
    env.publish("b", [])
    env.manager.claim(MAC, "a", 30)
    cancel = env.timers[-1][2]
    env.hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await env.hass.async_block_till_done()
    assert env.manager._closed
    cancel.assert_called_once()
    assert DATA_PRESENCE not in env.hass.data[DOMAIN]
