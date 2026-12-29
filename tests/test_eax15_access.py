"""Block or allow one EAX15 client: the save the stock page would make, the simulator, and the service."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestServer
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.netgear_wax import services
from custom_components.netgear_wax.client_eax15 import NetgearEax15Client
from custom_components.netgear_wax.const import DOMAIN
from custom_components.netgear_wax.eax15_access import (
    AccessFormError,
    build_post,
    build_toggle_post,
    is_blocked,
)
from tests.fake_eax15 import FakeEax15

pytestmark = pytest.mark.asyncio


def devices(acl="1", acl_guest="0", wifi=None, guest=()):
    return {
        "acl_on": acl,
        "acl_on_guest": acl_guest,
        "wifi": (
            wifi
            if wifi is not None
            else [
                {
                    "mac": "AA:BB:CC:00:00:01",
                    "name": "Phone&#45;1",
                    "ip": "192.0.2.31",
                    "block": "0",
                },
                {
                    "mac": "AA:BB:CC:00:00:02",
                    "name": "unknown",
                    "ip": "unknown",
                    "block": "0",
                },
                {
                    "mac": "AA:BB:CC:00:00:09",
                    "name": "Old&nbsp;tablet",
                    "ip": "",
                    "block": "1",
                },
            ]
        ),
        "wifi_guest": list(guest),
    }


# --- the save ---------------------------------------------------------------------------------------------------


def test_blocking_flips_only_that_entry_and_keeps_the_rest_of_the_list():
    pairs, change = build_post(devices(), "aa:bb:cc:00:00:01", True)
    assert pairs == [
        ("submit_flag", "wifi_devices"),
        ("devTotalNum", "3"),
        ("devTotalNumGuest", "0"),
        ("accessCtrlToggle", "1"),
        ("accessCtrlToggleGuest", "0"),
        ("access_control", "1"),
        ("wifiNewItem0", "1 AA:BB:CC:00:00:01 Phone&#45;1"),
        ("wifiNewItem1", "0 AA:BB:CC:00:00:02 unknown"),
        (
            "wifiNewItem2",
            "1 AA:BB:CC:00:00:09 Old&nbsp;tablet",
        ),  # a blocked offline entry survives
    ]
    assert change == ("aa:bb:cc:00:00:01", True, "main")


def test_allowing_a_blocked_offline_client_clears_only_its_flag():
    pairs, _ = build_post(devices(), "AA:BB:CC:00:00:09", False)
    assert dict(pairs)["wifiNewItem2"] == "0 AA:BB:CC:00:00:09 Old&nbsp;tablet"
    assert dict(pairs)["wifiNewItem0"].startswith("0 ")


def test_a_client_that_already_is_as_requested_needs_no_write():
    assert build_post(devices(), "AA:BB:CC:00:00:09", True) == (None, None)
    assert build_post(devices(), "AA:BB:CC:00:00:01", False) == (None, None)
    assert build_post(devices(), "AA:BB:CC:99:99:99", False) == (
        None,
        None,
    )  # not listed: nothing is blocked


def test_blocking_needs_access_control_to_be_on():
    with pytest.raises(AccessFormError, match="Access control is off"):
        build_post(devices(acl="0"), "AA:BB:CC:00:00:01", True)


def test_an_unknown_client_cannot_be_added_to_the_block_list():
    with pytest.raises(AccessFormError, match="must be connected"):
        build_post(devices(), "AA:BB:CC:99:99:99", True)


@pytest.mark.parametrize("name", ["caf%E9", "x%20y"])
def test_a_name_that_cannot_be_re_saved_safely_stops_the_whole_change(name):
    wifi = devices()["wifi"] + [
        {"mac": "AA:BB:CC:00:00:0A", "name": name, "ip": "192.0.2.50", "block": "0"}
    ]
    with pytest.raises(AccessFormError, match="cannot be re-saved safely"):
        build_post(devices(wifi=wifi), "AA:BB:CC:00:00:01", True)


def test_spaces_and_plus_signs_in_names_are_re_posted_the_way_the_stock_page_does():
    wifi = [
        {
            "mac": "AA:BB:CC:00:00:01",
            "name": "My+phone x",
            "ip": "192.0.2.31",
            "block": "0",
        }
    ]
    pairs, _ = build_post(devices(wifi=wifi), "AA:BB:CC:00:00:01", True)
    assert dict(pairs)["wifiNewItem0"] == "1 AA:BB:CC:00:00:01 My&nbsp;phone&nbsp;x"


def test_the_guest_network_list_is_saved_too_and_the_main_one_is_untouched():
    guest = [
        {
            "mac": "AA:BB:CC:00:00:05",
            "name": "unknown",
            "ip": "192.0.2.60",
            "block": "0",
        }
    ]
    pairs, _ = build_post(
        devices(acl_guest="1", guest=guest), "AA:BB:CC:00:00:05", True, "guest"
    )
    post = dict(pairs)
    assert (
        post["devTotalNumGuest"] == "1"
        and post["accessCtrlToggleGuest"] == "1"
        and post["access_control_guest"] == "1"
    )
    assert post["wifiNewItemGuest0"] == "1 AA:BB:CC:00:00:05 unknown" and post[
        "wifiNewItem0"
    ].startswith("0 ")


def test_access_control_itself_is_never_changed_by_a_block():
    pairs, _ = build_post(devices(acl="1", acl_guest="0"), "AA:BB:CC:00:00:01", True)
    post = dict(pairs)
    assert (
        post["accessCtrlToggle"] == "1"
        and post["accessCtrlToggleGuest"] == "0"
        and "access_control_guest" not in post
    )


# --- through the simulator --------------------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sim():
    fake = FakeEax15()
    fake.acl["main"] = True
    server = TestServer(fake.app)
    await server.start_server()
    fake.server, fake.sessions = server, []
    yield fake
    for session in fake.sessions:
        await session.close()
    await server.close()


def client_for(sim):
    session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    sim.sessions.append(session)
    return NetgearEax15Client(
        "admin", sim.password, "127.0.0.1", sim.server.port, session
    )


def advancing(sim):
    async def sleep(seconds):
        sim.now += seconds

    return patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", sleep)


async def test_block_then_allow_through_the_real_form(sim):
    client = client_for(sim)
    with advancing(sim):
        await client.async_set_client_blocked("aa:bb:cc:00:00:01", True)
        assert sim.deny == {"AA:BB:CC:00:00:01"}
        await client.async_set_client_blocked("AA:BB:CC:00:00:01", False)
    assert sim.deny == set() and len(sim.access_posts) == 2
    assert sim.acl["main"] is True  # access control was left alone


async def test_blocking_keeps_other_blocked_clients_including_offline_ones(sim):
    sim.offline_blocked = {"AA:BB:CC:00:00:09": "Old&nbsp;tablet"}
    sim.deny = {"AA:BB:CC:00:00:09"}
    with advancing(sim):
        await client_for(sim).async_set_client_blocked("AA:BB:CC:00:00:02", True)
    assert sim.deny == {"AA:BB:CC:00:00:02", "AA:BB:CC:00:00:09"}
    assert sim.offline_blocked == {"AA:BB:CC:00:00:09": "Old&nbsp;tablet"}


async def test_allowing_one_client_does_not_unblock_the_others(sim):
    sim.deny = {"AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02"}
    with advancing(sim):
        await client_for(sim).async_set_client_blocked("AA:BB:CC:00:00:01", False)
    assert sim.deny == {"AA:BB:CC:00:00:02"}


async def test_with_access_control_off_nothing_is_written(sim):
    sim.acl["main"] = False
    with advancing(sim), pytest.raises(ValueError, match="Access control is off"):
        await client_for(sim).async_set_client_blocked("AA:BB:CC:00:00:01", True)
    assert sim.access_posts == []


async def test_an_unconfirmed_change_is_reported_not_assumed(sim):
    client = client_for(sim)
    original = sim._access_post
    sim._access_post = lambda fields: sim._json(
        {"status": "1", "wait": "0"}
    )  # accepted but never applied
    with advancing(sim), pytest.raises(ValueError, match="could not be confirmed"):
        await client.async_set_client_blocked("AA:BB:CC:00:00:01", True)
    sim._access_post = original


# --- the access-control switch -----------------------------------------------------------------------------------


def test_the_toggle_post_resends_the_list_unchanged_and_flips_only_one_network():
    pairs = dict(build_toggle_post(devices(acl="0"), "main", True))
    assert (
        pairs["submit_flag"] == "wlacl_ctl"
        and pairs["accessCtrlToggle"] == "1"
        and pairs["accessCtrlToggleGuest"] == "0"
    )
    assert pairs["access_control"] == "1" and "access_control_guest" not in pairs
    assert (
        pairs["wifiNewItem2"] == "1 AA:BB:CC:00:00:09 Old&nbsp;tablet"
    )  # the blocked offline client stays blocked
    assert pairs["wifiNewItem0"].startswith("0 AA:BB:CC:00:00:01 ")


def test_the_guest_toggle_uses_its_own_flag_and_leaves_main_alone():
    pairs = dict(build_toggle_post(devices(acl="1", acl_guest="0"), "guest", True))
    assert (
        pairs["submit_flag"] == "wlacl_ctl_guest"
        and pairs["accessCtrlToggle"] == "1"
        and pairs["accessCtrlToggleGuest"] == "1"
    )


def test_a_toggle_that_changes_nothing_writes_nothing():
    assert build_toggle_post(devices(acl="1"), "main", True) is None


def test_the_toggle_refuses_an_unreadable_state():
    with pytest.raises(AccessFormError):
        build_toggle_post({"wifi": [], "wifi_guest": []}, "main", True)
    with pytest.raises(AccessFormError):
        build_toggle_post(devices(), "other", True)


async def test_access_control_on_then_off_through_the_real_form(sim):
    sim.acl["main"] = False
    sim.deny = {"AA:BB:CC:00:00:01"}
    client = client_for(sim)
    with advancing(sim):
        await client.async_set_access_control("main", True)
        assert sim.acl == {"main": True, "guest": False} and sim.deny == {
            "AA:BB:CC:00:00:01"
        }
        await client.async_set_access_control("guest", True)
        assert sim.acl == {"main": True, "guest": True}
        await client.async_set_access_control("main", False)
    assert sim.acl == {"main": False, "guest": True} and sim.deny == {
        "AA:BB:CC:00:00:01"
    }
    assert len(sim.access_posts) == 3


async def test_an_access_control_change_already_in_place_writes_nothing(sim):
    with advancing(sim):
        await client_for(sim).async_set_access_control("main", True)
    assert sim.access_posts == []


async def test_an_unconfirmed_access_control_change_is_reported(sim):
    sim.acl["main"] = False
    sim._acl_toggle_post = lambda flag, fields: sim._json({"status": "1", "wait": "0"})
    with advancing(sim), pytest.raises(ValueError, match="could not be confirmed"):
        await client_for(sim).async_set_access_control("main", True)


async def test_the_access_control_switch_changes_state_and_refreshes(sim):
    from custom_components.netgear_wax import switch as switch_platform

    sim.acl["main"] = False
    client = client_for(sim)
    await client.async_get_state()
    await client.async_get_wireless_clients(("2.4GHz", "5GHz"))
    coordinator = Mock(
        client=client, _update_lock=asyncio.Lock(), async_request_refresh=AsyncMock()
    )
    coordinator.get_device_name.return_value = "EAX15"
    coordinator.get_mac.return_value = "00:11:22:33:44:04"
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    added = []
    await switch_platform.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry"), added.extend
    )
    main = next(e for e in added if e.unique_id.endswith("access_control_main"))
    guest = next(e for e in added if e.unique_id.endswith("access_control_guest"))
    assert (
        main.name == "EAX15 access control"
        and guest.name == "EAX15 guest access control"
    )
    assert main.entity_registry_enabled_default is False and main.is_on is False
    main.async_write_ha_state = Mock()
    with advancing(sim):
        await main.async_turn_on()
    assert sim.acl["main"] is True and main.is_on is True
    coordinator.async_request_refresh.assert_awaited_once()


# --- the service ------------------------------------------------------------------------------------------------


def make_hass(client, supported=True):
    coordinator = SimpleNamespace(
        client=client, _update_lock=asyncio.Lock(), async_request_refresh=AsyncMock()
    )
    hass = SimpleNamespace(data={DOMAIN: {"entry-1": coordinator}})
    registry = Mock()
    device = SimpleNamespace(id="device-1")
    registry.async_get.side_effect = lambda device_id: (
        device if device_id == "device-1" else None
    )
    registry.devices = registry._devices = (
        SimpleNamespace(  # the attribute name differs between HA versions
            get_devices_for_config_entry_id=lambda entry_id: (
                [device] if entry_id == "entry-1" else []
            )
        )
    )
    return hass, coordinator, registry


def call(**data):
    return SimpleNamespace(
        data={
            "device_id": ["device-1"],
            "mac_address": "AA:BB:CC:00:00:01",
            "blocked": True,
            "network": "main",
            **data,
        }
    )


async def test_the_service_blocks_and_refreshes():
    client = SimpleNamespace(
        supports_client_access=True, async_set_client_blocked=AsyncMock()
    )
    hass, coordinator, registry = make_hass(client)
    with patch.object(services.dr, "async_get", return_value=registry):
        await services.async_set_client_access(hass, call())
    client.async_set_client_blocked.assert_awaited_once_with(
        "aa:bb:cc:00:00:01", True, "main"
    )
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("mac", ["not-a-mac", "AA:BB:CC:00:00", ""])
async def test_the_service_rejects_a_bad_mac_before_touching_anything(mac):
    client = SimpleNamespace(
        supports_client_access=True, async_set_client_blocked=AsyncMock()
    )
    hass, _, registry = make_hass(client)
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(ServiceValidationError),
    ):
        await services.async_set_client_access(hass, call(mac_address=mac))
    client.async_set_client_blocked.assert_not_awaited()


async def test_the_service_refuses_a_device_that_cannot_block_clients():
    client = SimpleNamespace(supports_client_access=False)
    hass, _, registry = make_hass(client)
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(ServiceValidationError, match="cannot block"),
    ):
        await services.async_set_client_access(hass, call())
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(ServiceValidationError),
    ):
        await services.async_set_client_access(hass, call(device_id=["unknown-device"]))


async def test_a_failed_change_becomes_a_clear_error_and_no_refresh():
    client = SimpleNamespace(
        supports_client_access=True,
        async_set_client_blocked=AsyncMock(
            side_effect=ValueError("Access control is off for the main network")
        ),
    )
    hass, coordinator, registry = make_hass(client)
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(HomeAssistantError, match="Access control is off"),
    ):
        await services.async_set_client_access(hass, call())
    coordinator.async_request_refresh.assert_not_awaited()


async def test_the_guest_wifi_service_changes_one_band_and_refreshes():
    client = SimpleNamespace(
        supports_guest_control=True, async_set_guest_wifi=AsyncMock()
    )
    hass, coordinator, registry = make_hass(client)
    with patch.object(services.dr, "async_get", return_value=registry):
        await services.async_set_guest_wifi(
            hass,
            SimpleNamespace(
                data={"device_id": ["device-1"], "band": "5GHz", "name": "Visitors"}
            ),
        )
    client.async_set_guest_wifi.assert_awaited_once_with("5GHz", "Visitors", None)
    coordinator.async_request_refresh.assert_awaited_once()


async def test_the_guest_wifi_service_refuses_other_devices_and_hides_the_passphrase_in_errors():
    other = SimpleNamespace(supports_guest_control=False)
    hass, _, registry = make_hass(other)
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(ServiceValidationError),
    ):
        await services.async_set_guest_wifi(
            hass,
            SimpleNamespace(
                data={
                    "device_id": ["device-1"],
                    "band": "5GHz",
                    "password": "secret-pass-1",
                }
            ),
        )
    client = SimpleNamespace(
        supports_guest_control=True,
        async_set_guest_wifi=AsyncMock(side_effect=ValueError("not accepted")),
    )
    hass, _, registry = make_hass(client)
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(HomeAssistantError) as error,
    ):
        await services.async_set_guest_wifi(
            hass,
            SimpleNamespace(
                data={
                    "device_id": ["device-1"],
                    "band": "5GHz",
                    "password": "secret-pass-1",
                }
            ),
        )
    assert "secret-pass-1" not in str(error.value)


async def test_a_blocked_client_that_is_no_longer_connected_is_not_listed_as_connected(
    sim,
):
    sim.offline_blocked = {"AA:BB:CC:00:00:09": "Old&nbsp;tablet"}
    sim.deny = {"AA:BB:CC:00:00:09"}
    client = client_for(sim)
    await client.async_get_state()
    clients = await client.async_get_wireless_clients(("2.4GHz", "5GHz"))
    assert {entry.mac_address for entry in clients} == {
        "aa:bb:cc:00:00:01",
        "aa:bb:cc:00:00:02",
    }
    assert client._client_count == 2


async def test_a_blocked_client_that_is_still_connected_stays_listed(sim):
    sim.deny = {"AA:BB:CC:00:00:01"}
    client = client_for(sim)
    await client.async_get_state()
    clients = await client.async_get_wireless_clients(("2.4GHz", "5GHz"))
    assert "aa:bb:cc:00:00:01" in {entry.mac_address for entry in clients}


# --- review: an incomplete or odd snapshot never becomes "off" or "allowed" ----------------------------------------------


@pytest.mark.parametrize("missing", ["acl_on", "acl_on_guest"])
def test_a_write_needs_both_access_control_flags_so_the_other_network_is_never_switched_off(
    missing,
):
    snapshot = devices(acl="1", acl_guest="1")
    del snapshot[missing]
    with pytest.raises(
        AccessFormError, match="did not say whether access control is on"
    ):
        build_post(snapshot, "AA:BB:CC:00:00:01", True)
    with pytest.raises(
        AccessFormError, match="did not say whether access control is on"
    ):
        build_toggle_post(snapshot, "main", False)


@pytest.mark.parametrize("bad", [None, "", "2", "yes", True])
def test_an_invalid_access_control_flag_stops_the_write(bad):
    snapshot = devices(acl="1", acl_guest=bad)
    with pytest.raises(AccessFormError):
        build_post(snapshot, "AA:BB:CC:00:00:01", True)
    with pytest.raises(AccessFormError):
        build_toggle_post(snapshot, "main", False)


@pytest.mark.parametrize("bad", ["missing", None, "", "2", "blocked"])
def test_a_client_without_a_valid_block_state_stops_the_whole_write_instead_of_being_unblocked(
    bad,
):
    wifi = [
        {"mac": "AA:BB:CC:00:00:01", "name": "Phone", "ip": "192.0.2.31", "block": "0"},
        {
            "mac": "AA:BB:CC:00:00:07",
            "name": "Tablet",
            "ip": "192.0.2.32",
            "block": bad,
        },
    ]
    if bad == "missing":
        del wifi[1]["block"]
    with pytest.raises(AccessFormError, match="unknown block state"):
        build_post(devices(wifi=wifi), "AA:BB:CC:00:00:01", True)
    with pytest.raises(AccessFormError, match="unknown block state"):
        build_toggle_post(devices(acl="0", wifi=wifi), "main", True)


def test_a_guest_list_entry_without_a_valid_block_state_stops_the_write_too():
    guest = [
        {"mac": "AA:BB:CC:00:00:08", "name": "Visitor", "ip": "192.0.2.40"}
    ]  # no block field
    with pytest.raises(AccessFormError, match="unknown block state"):
        build_post(devices(guest=guest), "AA:BB:CC:00:00:01", True)


def test_a_complete_snapshot_still_builds_and_keeps_every_block_flag():
    pairs = dict(
        build_post(devices(acl="1", acl_guest="1"), "AA:BB:CC:00:00:01", True)[0]
    )
    assert pairs["accessCtrlToggle"] == "1" and pairs["accessCtrlToggleGuest"] == "1"
    assert pairs["wifiNewItem0"].startswith("1 AA:BB:CC:00:00:01 ") and pairs[
        "wifiNewItem2"
    ].startswith("1 AA:BB:CC:00:00:09 ")


def test_is_blocked_is_unknown_when_the_list_or_the_entry_cannot_be_trusted():
    assert is_blocked(devices(), "AA:BB:CC:00:00:09") is True
    assert is_blocked(devices(), "AA:BB:CC:00:00:01") is False
    assert (
        is_blocked(devices(), "AA:BB:CC:99:99:99") is False
    )  # absent from a complete list: not blocked
    assert (
        is_blocked({"acl_on": "1"}, "AA:BB:CC:00:00:09") is None
    )  # a missing list is not "nobody is blocked"
    assert is_blocked({"wifi": "garbage"}, "AA:BB:CC:00:00:09") is None
    broken = devices(wifi=[{"mac": "AA:BB:CC:00:00:09", "name": "x", "block": "2"}])
    assert is_blocked(broken, "AA:BB:CC:00:00:09") is None


async def test_a_block_is_not_confirmed_by_a_reply_without_the_client_list(sim):
    sim.drop_after_access_post = {"wifi"}
    with advancing(sim), pytest.raises(ValueError, match="could not be confirmed"):
        await client_for(sim).async_set_client_blocked("AA:BB:CC:00:00:01", True)


async def test_an_allow_is_not_confirmed_by_a_reply_without_the_client_list(sim):
    sim.deny = {"AA:BB:CC:00:00:01"}
    sim.drop_after_access_post = {"wifi"}
    with advancing(sim), pytest.raises(ValueError, match="could not be confirmed"):
        await client_for(sim).async_set_client_blocked("AA:BB:CC:00:00:01", False)


async def test_an_access_control_switch_off_is_not_confirmed_by_a_reply_without_the_flag(
    sim,
):
    sim.drop_after_acl_post = {"acl_on"}
    with advancing(sim), pytest.raises(ValueError, match="could not be confirmed"):
        await client_for(sim).async_set_access_control("main", False)


async def test_a_snapshot_with_a_client_lacking_its_block_field_sends_nothing(sim):
    sim.block_field_missing = {"AA:BB:CC:00:00:02"}
    with advancing(sim), pytest.raises(ValueError, match="unknown block state"):
        await client_for(sim).async_set_client_blocked("AA:BB:CC:00:00:01", True)
    assert sim.access_posts == []
    assert sim.deny == set()


async def test_the_access_control_metrics_are_unknown_when_the_flags_are_missing(sim):
    sim.devices_missing = {"acl_on_guest"}
    client = client_for(sim)
    await client.async_get_state()
    await client.async_get_wireless_clients(("2.4GHz", "5GHz"))
    assert client.metrics["access_control"] == {"main": True, "guest": None}


async def test_the_guest_wifi_service_accepts_both_bands_and_passes_it_on():
    client = SimpleNamespace(
        supports_guest_control=True, async_set_guest_wifi=AsyncMock()
    )
    hass, coordinator, registry = make_hass(client)
    data = services.SET_GUEST_WIFI_SCHEMA(
        {"device_id": "device-1", "band": "both", "name": "OneGuest"}
    )
    with patch.object(services.dr, "async_get", return_value=registry):
        await services.async_set_guest_wifi(hass, SimpleNamespace(data=data))
    client.async_set_guest_wifi.assert_awaited_once_with("both", "OneGuest", None)


def test_the_band_choices_of_the_guest_service_match_in_schema_and_yaml():
    import pathlib
    import yaml

    base = pathlib.Path(services.__file__).parent
    options = yaml.safe_load((base / "services.yaml").read_text())["set_guest_wifi"][
        "fields"
    ]["band"]["selector"]["select"]["options"]
    assert options == ["2.4GHz", "5GHz", "both"]
    for band in options:
        services.SET_GUEST_WIFI_SCHEMA({"device_id": "d", "band": band, "name": "x"})


def test_a_device_shared_with_another_integration_still_resolves_to_our_entry():
    hass, _, registry = make_hass(SimpleNamespace(supports_client_access=True))
    shared = SimpleNamespace(id="device-1", primary_config_entry="someone-elses-entry")
    registry.devices = registry._devices = SimpleNamespace(
        get_devices_for_config_entry_id=lambda entry_id: (
            [shared] if entry_id == "entry-1" else []
        )
    )
    assert services._device_entry_ids(hass, registry, shared) == ("entry-1",)
    assert (
        services._device_entry_ids(hass, registry, SimpleNamespace(id="other-device"))
        == ()
    )
    assert services._device_entry_ids(hass, registry, None) == ()


def test_the_deprecated_device_field_is_never_read():
    hass, _, registry = make_hass(SimpleNamespace(supports_client_access=True))

    class Device:
        id = "device-1"

        @property
        def config_entries(self):
            raise AssertionError("deprecated DeviceEntry.config_entries was read")

    registry.devices = registry._devices = SimpleNamespace(
        get_devices_for_config_entry_id=lambda entry_id: [Device()]
    )
    assert services._device_entry_ids(hass, registry, Device()) == ("entry-1",)
