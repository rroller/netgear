"""Original WAX214 status LED switches: parsing, reading, writing with confirmation, and the entity."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from custom_components.netgear_wax import client_wax214
from custom_components.netgear_wax.switch import LED_LABELS, NetgearLedSwitch
from custom_components.netgear_wax.wax_metrics import LED_NAMES, led_form, parse_leds
from tests.test_wax214 import STATUS, STOK, login_response, make_client, response

pytestmark = pytest.mark.asyncio

DIAGNOSTICS = f"/cgi-bin/luci/;stok={STOK}/admin/network/diagnostics"
REDIRECT = {"Location": f"{DIAGNOSTICS}?tab=led"}


def led_page(**off):
    """Build a diagnostics page; LEDs named in ``off`` are 1 (off), the rest 0 (on)."""
    values = {
        name: ("1" if name in off else "0") for name in (*LED_NAMES, "mesh", "wlan5_2")
    }
    body = ",".join(f'{name}:"{value}"' for name, value in values.items())
    return f"<html><script>var led = {{{body}}};</script></html>"


async def test_leds_are_parsed_from_the_page_object_with_zero_meaning_on():
    assert parse_leds(led_page()) == {
        "power": True,
        "lan_1": True,
        "wlan24": True,
        "wlan5": True,
    }
    assert parse_leds(led_page(wlan24=1, power=1)) == {
        "power": False,
        "lan_1": True,
        "wlan24": False,
        "wlan5": True,
    }
    assert parse_leds("var led = {power:'0',lan_1:'1',wlan24:'0',wlan5:'0'}") == {
        "power": True,
        "lan_1": False,
        "wlan24": True,
        "wlan5": True,
    }


@pytest.mark.parametrize(
    "document",
    [
        None,
        5,
        "",
        "<html></html>",
        'var led = {power:"0"}',
        'var led = {power:"0",lan_1:"0",wlan24:"0",wlan5:"2"}',
    ],
)
async def test_a_changed_or_missing_page_is_never_mistaken_for_a_state(document):
    assert parse_leds(document) is None


async def test_the_form_changes_only_the_requested_led_and_never_the_master_switch():
    leds = {"power": True, "lan_1": False, "wlan24": True, "wlan5": True}
    assert led_form(leds, "wlan24", False) == {
        "led_power": "0",
        "led_other": "0",
        "led_lan_1": "1",
        "led_wlan24": "1",
        "led_wlan5": "0",
    }
    assert led_form(leds, "lan_1", True) == {
        "led_power": "0",
        "led_other": "0",
        "led_lan_1": "0",
        "led_wlan24": "0",
        "led_wlan5": "0",
    }
    assert all(
        led_form(leds, name, state)["led_other"] == "0"
        for name in LED_NAMES
        for state in (True, False)
    )
    assert leds == {"power": True, "lan_1": False, "wlan24": True, "wlan5": True}


async def test_leds_are_read_only_when_tracked_and_not_more_often_than_the_interval(
    monkeypatch,
):
    now = [1000.0]
    monkeypatch.setattr(client_wax214.time, "monotonic", lambda: now[0])
    client = make_client([response(led_page(power=1)), response(led_page())])
    client._logged_in, client._stok = True, STOK
    await client._read_leds()
    assert client.leds["power"] is False and client._session.get.call_count == 1
    now[0] += client_wax214.LED_REFRESH_INTERVAL - 1
    await client._read_leds()
    assert client._session.get.call_count == 1
    now[0] += 2
    await client._read_leds()
    assert client._session.get.call_count == 2 and client.leds["power"] is True


async def test_a_failed_led_read_keeps_the_last_known_state():
    client = make_client([response(status=500)])
    client._logged_in, client._stok = True, STOK
    client.leds = {"power": True, "lan_1": True, "wlan24": True, "wlan5": True}
    await client._read_leds()
    assert client.leds["power"] is True and client._leds_read_at is None


async def test_the_state_read_includes_the_leds_only_while_a_switch_is_tracking(
    monkeypatch,
):
    client = make_client(
        [
            response(STATUS),
            response("[[1, 3, 3, 3]]"),
            response("[]"),
            response(led_page(wlan5=1)),
            response({"uptime": 123}),
        ],
        [login_response()],
    )
    client.track_leds()
    state = await client.async_get_state()
    assert state.uptime_seconds == 123 and client.leds["wlan5"] is False
    paths = [call.args[0].path for call in client._session.get.call_args_list]
    assert paths[3].endswith("/network/diagnostics") and paths[4].endswith(
        "/status/overview"
    )
    client.untrack_leds()
    client.untrack_leds()
    assert client._led_trackers == 0


async def test_setting_an_led_follows_the_aps_own_sequence_and_confirms_the_result():
    client = make_client(
        [response(led_page()), response(""), response(led_page(wlan24=1))],
        [response(status=302, headers=REDIRECT)],
    )
    client._logged_in, client._stok = True, STOK
    order = Mock()
    order.attach_mock(client._session.get, "get")
    order.attach_mock(client._session.post, "post")
    await client.async_set_led("wlan24", False)
    methods = [call[0] for call in order.mock_calls]
    paths = [call[1][0].path.rsplit("/", 1)[1] for call in order.mock_calls]
    assert methods == ["get", "get", "post", "get"]
    assert paths == ["diagnostics", "ajax_setCsrf", "diag_led", "diagnostics"]
    assert order.mock_calls[2][2]["data"] == {
        "led_power": "0",
        "led_other": "0",
        "led_lan_1": "0",
        "led_wlan24": "1",
        "led_wlan5": "0",
    }
    assert client.leds == {"power": True, "lan_1": True, "wlan24": False, "wlan5": True}


async def test_an_unconfirmed_change_is_reported_as_a_failure():
    client = make_client(
        [response(led_page()), response(""), response(led_page())],
        [response(status=302, headers=REDIRECT)],
    )
    client._logged_in, client._stok = True, STOK
    with pytest.raises(ValueError, match="did not confirm"):
        await client.async_set_led("wlan24", False)
    assert client.leds == {}


async def test_nothing_is_posted_when_the_current_state_cannot_be_read():
    client = make_client([response("<html>unexpected</html>")])
    client._logged_in, client._stok = True, STOK
    with pytest.raises(ValueError, match="could not be read"):
        await client.async_set_led("wlan24", False)
    client._session.post.assert_not_called()


async def test_an_unknown_led_name_sends_no_request():
    client = make_client()
    client._logged_in, client._stok = True, STOK
    for name in ("other", "mesh", "../x", ""):
        with pytest.raises(ValueError, match="Unknown"):
            await client.async_set_led(name, True)
    client._session.get.assert_not_called()
    client._session.post.assert_not_called()


async def test_only_the_expected_redirect_after_the_post_is_accepted():
    elsewhere = {"Location": f"/cgi-bin/luci/;stok={STOK}/admin/system/other"}
    client = make_client(
        [response(led_page()), response("")], [response(status=302, headers=elsewhere)]
    )
    client._logged_in, client._stok = True, STOK
    with pytest.raises(ValueError, match="redirect"):
        await client.async_set_led("wlan24", False)


def led_switch(leds=None, error=None):
    client = SimpleNamespace(
        leds=leds if leds is not None else {},
        async_set_led=AsyncMock(side_effect=error),
        track_leds=Mock(),
        untrack_leds=Mock(),
    )
    coordinator = SimpleNamespace(
        client=client,
        _update_lock=asyncio.Lock(),
        get_device_name=lambda: "Office",
        get_mac=lambda: "00:11:22:33:44:55",
        async_request_refresh=AsyncMock(),
        async_add_listener=Mock(return_value=Mock()),
    )
    switch = NetgearLedSwitch(coordinator, SimpleNamespace(entry_id="ap"), "wlan24")
    switch.async_write_ha_state = Mock()
    return switch, client, coordinator


async def test_the_switch_is_a_disabled_by_default_config_entity_with_a_stable_identity():
    switch, _, _ = led_switch()
    assert switch.entity_registry_enabled_default is False
    assert switch.entity_category == EntityCategory.CONFIG
    assert switch.unique_id == "00:11:22:33:44:55_led_wlan24"
    assert switch.name == f"Office {LED_LABELS['wlan24']} LED"
    assert set(LED_LABELS) == set(LED_NAMES)


async def test_the_switch_state_is_unknown_until_the_ap_has_been_read():
    switch, client, _ = led_switch()
    assert switch.is_on is None
    client.leds = {"power": True, "lan_1": True, "wlan24": False, "wlan5": True}
    assert switch.is_on is False
    client.leds["wlan24"] = True
    assert switch.is_on is True


async def test_turning_the_switch_on_and_off_calls_the_client_and_updates_the_state():
    switch, client, _ = led_switch()
    await switch.async_turn_off()
    await switch.async_turn_on()
    assert [call.args for call in client.async_set_led.await_args_list] == [
        ("wlan24", False),
        ("wlan24", True),
    ]
    assert switch.async_write_ha_state.call_count == 2


@pytest.mark.parametrize(
    "error", [ValueError("x"), TimeoutError(), aiohttp.ClientConnectionError()]
)
async def test_a_failed_change_is_reported_to_the_user_and_the_lock_is_released(error):
    switch, _, coordinator = led_switch(error=error)
    with pytest.raises(HomeAssistantError, match="could not be confirmed"):
        await switch.async_turn_off()
    assert not coordinator._update_lock.locked()
    switch.async_write_ha_state.assert_not_called()


async def test_enabling_the_switch_starts_reading_and_removing_it_stops():
    switch, client, coordinator = led_switch()
    await switch.async_added_to_hass()
    client.track_leds.assert_called_once()
    coordinator.async_request_refresh.assert_awaited_once()
    assert client.untrack_leds in switch._on_remove
