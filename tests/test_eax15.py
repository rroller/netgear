"""EAX15 adapter tests; responses mirror the stock V1.0.3.36 UI, with sanitized values."""

import json
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.netgear_wax.client import NetgearAuthenticationError
from custom_components.netgear_wax.client_eax15 import NetgearEax15Client, _dbm
from custom_components.netgear_wax.client_wax220 import NetgearSessionBusyError

pytestmark = pytest.mark.asyncio
LOGIN_PAGE = (
    '<form id="loginForm" method="post" action="http://192.0.2.20/admin.cgi?/start.htm timestamp=123456">'
    '<input type="hidden" name="submit_flag"></form>'
)
EXPIRED = '<HTML><HEAD>\n<script>\nlocation.href="login.html";\n</script>\n</HEAD>\n<BODY></body>\n</html>\n'
STATUS = {
    "version": {"firmware_version": "V1.0.3.36", "hardware_version": "EAX15"},
    "wifi0": {
        "ap_info": {"ssid": "Office&#45;home"},
        "guest_info": {"ssid": "GUEST&#95;EXT"},
    },
    "wifi1": {"ap_info": {"ssid": "Office"}, "guest_info": {"ssid": "GUEST&#95;5GEXT"}},
    "wifi2": {"ap_info": {"ssid": "Office"}, "guest_info": {"ssid": "GUEST&#95;5GEXT"}},
}
DEVICES = {
    "acl_on": "0",
    "acl_on_guest": "0",
    "extender": [
        {
            "ip": "192.0.2.20",
            "mac": "00:11:22:33:44:04",
            "name": "Office&#45;home",
            "vmac": "",
        },
        {"ip": "192.0.2.20", "mac": "00:11:22:33:44:05", "name": "Office", "vmac": ""},
    ],
    "extender_guest": [],
    "wired": [],
    "wifi": [
        {
            "channel": "11",
            "ifname": "wl0.1",
            "ip": "192.0.2.31",
            "mac": "AA:BB:CC:00:00:01",
            "name": "Phone&#45;1",
            "rate": "72Mbps",
            "signal": "-47dbm",
            "deviceModel": "unknown",
        },
        {
            "channel": "128",
            "ifname": "wl1.1",
            "ip": "unknown",
            "mac": "AA:BB:CC:00:00:02",
            "name": "unknown",
            "rate": "324Mbps",
            "signal": "-76dbm",
            "deviceModel": "Laptop",
        },
    ],
    "wifi_guest": [
        {
            "channel": "11",
            "ifname": "wl0.2",
            "ip": "0.0.0.0",
            "mac": "AA:BB:CC:00:00:03",
            "name": "unknown",
        },
    ],
}
UPDATE_OK = {"status": "1"}


def make_client(get_pages=(), post_pages=()):
    session = Mock()

    def response(value):
        status, body = value if isinstance(value, tuple) else (200, value)
        if isinstance(body, dict):
            body = json.dumps(body)
        result = Mock(status=status, headers={})
        result.cookies = SimpleCookie("SESSIONID=private-cookie")
        result.content.read = AsyncMock(side_effect=[body.encode(), b""])
        if status >= 400:
            result.raise_for_status.side_effect = aiohttp.ClientResponseError(
                Mock(), (), status=status
            )
        context = AsyncMock()
        context.__aenter__.return_value = result
        return context

    session.get.side_effect = [response(page) for page in get_pages]
    session.post.side_effect = [response(page) for page in post_pages]
    return NetgearEax15Client("admin", "private-password", "192.0.2.20", 80, session)


async def test_login_state_and_clients():
    client = make_client(
        [LOGIN_PAGE, STATUS, UPDATE_OK, DEVICES, UPDATE_OK, DEVICES],
        [{"status": "1", "url": "status.htm"}],
    )
    state = await client.async_get_state()
    assert state.model == "EAX15"
    assert state.mac_address == "00:11:22:33:44:04"
    assert state.firmware_version == "V1.0.3.36"
    assert state.total_number_of_devices is None
    clients = {c.mac_address: c for c in await client.async_get_wireless_clients([])}
    assert state.total_number_of_devices == 3
    phone = clients["aa:bb:cc:00:00:01"]
    assert (phone.hostname, phone.ip_address, phone.ssid, phone.radio) == (
        "Phone-1",
        "192.0.2.31",
        "Office-home",
        "wifi0",
    )
    laptop = clients["aa:bb:cc:00:00:02"]
    assert (laptop.hostname, laptop.ip_address, laptop.ssid, laptop.radio) == (
        "",
        "",
        "Office",
        "wifi1",
    )
    assert laptop.operating_system == "Laptop"
    guest = clients["aa:bb:cc:00:00:03"]
    assert (guest.ssid, guest.mode, guest.ip_address) == ("GUEST_EXT", "guest", "")


async def test_login_posts_base64_credentials_without_taking_over_a_session():
    client = make_client([LOGIN_PAGE], [{"status": "1"}])
    await client.async_login()
    (call,) = client._session.post.call_args_list
    assert (
        str(call.args[0]) == "http://192.0.2.20/admin.cgi?/start.htm%20timestamp=123456"
    )
    body = call.kwargs["data"]
    assert "submit_flag=login" in body and "multiLogin" not in body
    assert "hid_remember_me=off" in body  # the stock page never sends it empty
    assert "email=YWRtaW4%3D" in body  # base64("admin")
    assert "private-password" not in body
    assert call.kwargs["allow_redirects"] is False


async def test_second_login_is_reported_not_forced():
    client = make_client(
        [LOGIN_PAGE], [{"status": "0", "confirm": "Another user is logged in"}]
    )
    with pytest.raises(NetgearSessionBusyError):
        await client.async_login()
    client._session.post.assert_called_once()
    assert not client._logged_in


async def test_wrong_password_is_an_auth_failure():
    client = make_client([LOGIN_PAGE], [{"status": "0", "msg": "Wrong password"}])
    with pytest.raises(NetgearAuthenticationError):
        await client.async_login()
    assert not client._logged_in


async def test_login_page_without_form_never_sends_password():
    client = make_client(["<html>nothing</html>"])
    with pytest.raises(ValueError, match="login page"):
        await client.async_login()
    client._session.post.assert_not_called()


async def test_login_form_naming_another_host_still_posts_to_the_selected_device():
    page = '<form id="loginForm" action="http://203.0.113.9/admin.cgi?/start.htm timestamp=1"></form>'
    client = make_client([page], [{"status": "1"}])
    await client.async_login()
    (call,) = client._session.post.call_args_list
    assert str(call.args[0]) == "http://192.0.2.20/admin.cgi?/start.htm%20timestamp=1"


async def test_wrong_model_is_rejected():
    other = {
        **STATUS,
        "version": {"firmware_version": "V1", "hardware_version": "EAX20"},
    }
    client = make_client([LOGIN_PAGE, other], [{"status": "1"}])
    with pytest.raises(ValueError, match="not an EAX15"):
        await client.async_get_state()


async def test_session_cookie_is_sent_and_expiry_triggers_one_relogin():
    client = make_client(
        [LOGIN_PAGE, EXPIRED, LOGIN_PAGE, STATUS, UPDATE_OK, DEVICES],
        [{"status": "1"}, {"status": "1"}],
    )
    state = await client.async_get_state()
    assert state.mac_address == "00:11:22:33:44:04"
    assert client._session.post.call_count == 2
    first_read = client._session.get.call_args_list[1]
    assert first_read.kwargs["headers"]["Cookie"] == "SESSIONID=private-cookie"


async def test_second_expiry_gives_up_without_looping():
    client = make_client(
        [LOGIN_PAGE, EXPIRED, LOGIN_PAGE, EXPIRED], [{"status": "1"}, {"status": "1"}]
    )
    with pytest.raises(ValueError, match="session could not be established"):
        await client.async_get_state()
    assert client._session.post.call_count == 2
    assert not client._logged_in


async def test_refused_device_list_refresh_is_an_error():
    client = make_client([LOGIN_PAGE, STATUS, {"status": "0"}], [{"status": "1"}])
    with pytest.raises(ValueError, match="refresh its device list"):
        await client.async_get_state()


@pytest.mark.parametrize(
    "devices",
    [
        {**DEVICES, "wifi": None},
        {**DEVICES, "wifi_guest": "x"},
        {**DEVICES, "wifi": [{"channel": "11", "mac": "bad"}]},
    ],
)
async def test_incomplete_client_data_is_rejected(devices):
    client = make_client([LOGIN_PAGE, STATUS, UPDATE_OK, devices], [{"status": "1"}])
    with pytest.raises(ValueError):
        await client.async_get_wireless_clients([])


async def test_non_json_data_is_rejected():
    client = make_client([LOGIN_PAGE, "<html>oops</html>"], [{"status": "1"}])
    with pytest.raises(ValueError, match="not JSON"):
        await client.async_get_state()


async def test_logout_posts_the_page_timestamp_and_clears_the_session():
    client = make_client(
        [LOGIN_PAGE, '<script>$.TS = "987654321";</script>'],
        [{"status": "1"}, {"status": "1"}],
    )
    await client.async_login()
    await client.async_logout()
    logout = client._session.post.call_args_list[1]
    assert (
        str(logout.args[0])
        == "http://192.0.2.20/admin.cgi?/logout.html%20timestamp=987654321"
    )
    assert "submit_flag=logout" in logout.kwargs["data"]
    assert not client._logged_in and not client._cookies


async def test_ssid_and_firmware_controls_are_not_supported():
    client = make_client()
    assert not (client.supports_ssid_control or client.supports_firmware)
    with pytest.raises(NotImplementedError):
        await client.async_enable_ssid([], True)


async def test_no_uptime_sensor_for_a_device_that_reports_none():
    from types import SimpleNamespace

    from custom_components.netgear_wax import sensor as sensor_platform
    from custom_components.netgear_wax.const import DOMAIN

    async def setup(client):
        coordinator = Mock(client=client)
        coordinator.get_stats.return_value = None
        hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
        added = []
        await sensor_platform.async_setup_entry(
            hass, SimpleNamespace(entry_id="entry"), added.extend
        )
        return {type(entity).__name__ for entity in added}

    assert "NetgearUptimeSensor" not in (names := await setup(make_client()))
    assert "NetgearTotalDevicesSensor" in names
    other = Mock(
        spec_set=["supports_firmware", "interface_statistic_interfaces"],
        supports_firmware=False,
        interface_statistic_interfaces=(),
    )
    assert "NetgearUptimeSensor" in await setup(other)


async def test_uplink_and_client_metrics_per_band():
    status = {
        **STATUS,
        "wifi0": {
            **STATUS["wifi0"],
            "sta_info": {"leaf_rate": "34.4", "leaf_channel": "11"},
        },
        "wifi1": {
            **STATUS["wifi1"],
            "sta_info": {"signal_strength": "204", "leaf_channel": "128"},
        },
    }
    client = make_client(
        [LOGIN_PAGE, status, UPDATE_OK, DEVICES, UPDATE_OK, DEVICES], [{"status": "1"}]
    )
    await client.async_get_state()
    await client.async_get_wireless_clients([])
    wanted = {
        "2.4GHz": {"uplink_rate": 34.4, "uplink_channel": 11, "clients": 2},
        "5GHz": {"uplink_rate": 204, "uplink_channel": 128, "clients": 1},
    }
    for band, values in wanted.items():
        assert values.items() <= client.metrics["radios"][band].items()


async def test_extender_sensors_exist_and_are_off_by_default():
    from types import SimpleNamespace

    from custom_components.netgear_wax import sensor as sensor_platform
    from custom_components.netgear_wax.const import DOMAIN

    client = make_client()
    client.metrics["radios"]["5GHz"] = {
        "uplink_rate": 204,
        "uplink_channel": 128,
        "clients": 1,
    }
    coordinator = Mock(client=client)
    coordinator.get_stats.return_value = None
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    added = []
    await sensor_platform.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry"), added.extend
    )
    extra = [
        entity
        for entity in added
        if isinstance(entity, sensor_platform.NetgearExtenderSensor)
    ]
    assert len(extra) == 12
    assert not any(entity.entity_registry_enabled_default for entity in extra)
    value = lambda suffix: next(
        entity.native_value for entity in extra if entity._name.endswith(suffix)
    )
    assert (
        value(" 5GHz uplink rate") == 204
        and value(" 5GHz clients") == 1
        and value(" 2.4GHz uplink rate") is None
    )


async def test_client_signal_sensor_reports_each_clients_signal():
    from types import SimpleNamespace

    from custom_components.netgear_wax import sensor as sensor_platform
    from custom_components.netgear_wax.const import DOMAIN

    devices = {
        **DEVICES,
        "wifi": [
            {**DEVICES["wifi"][0], "signal": "-47dbm"},
            {**DEVICES["wifi"][1], "signal": ""},
        ],
    }
    client = make_client(
        [LOGIN_PAGE, STATUS, UPDATE_OK, devices, UPDATE_OK, devices], [{"status": "1"}]
    )
    await client.async_get_state()
    clients = await client.async_get_wireless_clients([])
    coordinator = Mock(client=client)
    coordinator.get_stats.return_value = None
    coordinator.get_wireless_clients.return_value = clients
    added = []
    await sensor_platform.async_setup_entry(
        SimpleNamespace(data={DOMAIN: {"entry": coordinator}}),
        SimpleNamespace(entry_id="entry"),
        added.extend,
    )
    (sensor,) = [
        e for e in added if isinstance(e, sensor_platform.NetgearClientSignalSensor)
    ]

    assert not sensor.entity_registry_enabled_default
    attributes = sensor.extra_state_attributes["clients"]
    assert attributes["aa:bb:cc:00:00:01"] == {
        "band": "2.4GHz",
        "ssid": "Office-home",
        "rssi": -47,
        "hostname": "Phone-1",
    }
    assert attributes["aa:bb:cc:00:00:02"]["rssi"] is None  # no reading is not zero
    values = [c["rssi"] for c in attributes.values() if c["rssi"] is not None]
    assert sensor.native_value == round(sum(values) / len(values))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-47dbm", -47),
        ("-60 dBm", -60),
        ("-51", -51),
        ("0dbm", None),
        ("", None),
        (None, None),
        ("unknown", None),
    ],
)
def test_signal_text_parsing(text, expected):
    assert _dbm(text) == expected


LED_PAGE = (
    '<form id="langForm" action="/admin.cgi?/ca_welcome.htm timestamp=1"><input type="hidden" name="submit_flag" value="select_language"></form>'
    '<form id="ledForm" method="post" action="/admin.cgi?/led.htm timestamp=2062389322">'
    '<input type="hidden" name="submit_flag" value="led"><input type="hidden" name="hid_led_on" value="">'
    '<input type="hidden" name="hid_led_light" value=""><input type="hidden" name="hid_led_schedule" value="">'
    '<input type="radio" name="onoff" value="1" checked><input type="radio" name="onoff" value="0">'
    '<select name="led_light"><option value="100">100%</option><option value="75">75%</option></select>'
    '<input type="checkbox" name="led_schedule_lighting" value="1">'
    '<select name="scheduled_days"><option value="0" selected>All</option><option value="1">Mon</option></select>'
    '<input type="radio" name="syncOnoff" value="1"><input type="radio" name="syncOnoff" value="0">'
    '<input class="btn" type="button" name="save_bt" id="saveBt" value="SAVE"></form>'
)
OTHER_PAGE = (
    '<form id="resetForm" action="/admin.cgi?/login.html timestamp=9"><input type="hidden" name="submit_flag" value="factory"></form>'
    '<form id="restartForm" action="/admin.cgi?/status.htm timestamp=9"><input type="hidden" name="submit_flag" value="reboot"></form>'
)


@pytest.mark.parametrize("on, flag", [(True, "1"), (False, "0")])
async def test_led_posts_the_stock_form_with_only_the_choice_changed(on, flag):
    client = make_client(
        [LOGIN_PAGE, LED_PAGE, LED_EMPTY], [{"status": "1"}, {"status": "1"}]
    )
    await client.async_set_led("status", on)
    assert client.leds == {"status": on}
    post = client._session.post.call_args_list[1]
    assert (
        str(post.args[0])
        == "http://192.0.2.20/admin.cgi?/led.htm%20timestamp=2062389322"
    )
    from urllib.parse import parse_qs

    sent = parse_qs(post.kwargs["data"], keep_blank_values=True)
    assert sent == {
        "submit_flag": ["led"],
        "hid_led_on": [flag],
        "hid_led_light": [""],
        "hid_led_schedule": [""],
        "onoff": [flag],
        "led_light": ["100"],
        "scheduled_days": ["0"],
    }


async def test_led_refused_or_unknown_is_an_error_and_keeps_the_old_state():
    client = make_client([LOGIN_PAGE, LED_PAGE], [{"status": "1"}, {"status": "0"}])
    with pytest.raises(ValueError, match="did not accept"):
        await client.async_set_led("status", False)
    assert client.leds == {}
    with pytest.raises(ValueError, match="Unknown"):
        await make_client().async_set_led("power", True)


async def test_led_page_without_its_form_sends_nothing():
    client = make_client([LOGIN_PAGE, "<html></html>"], [{"status": "1"}])
    with pytest.raises(ValueError):
        await client.async_set_led("status", True)
    assert client._session.post.call_count == 1  # the login only


async def test_reboot_posts_only_the_restart_form_once_and_drops_the_session():
    client = make_client([LOGIN_PAGE, OTHER_PAGE], [{"status": "1"}, {"status": "1"}])
    await client.async_reboot()
    post = client._session.post.call_args_list[1]
    assert str(post.args[0]) == "http://192.0.2.20/admin.cgi?/status.htm%20timestamp=9"
    assert post.kwargs["data"] == "submit_flag=reboot"
    assert not client._logged_in and not client._cookies
    assert client._session.post.call_count == 2


async def test_reboot_is_not_replayed_when_the_extender_stops_answering():
    client = make_client([LOGIN_PAGE, OTHER_PAGE], [{"status": "1"}])
    login = next(client._session.post.side_effect)
    client._session.post.side_effect = [login, aiohttp.ClientConnectionError()]
    with pytest.raises(aiohttp.ClientError):
        await client.async_reboot()
    assert client._session.post.call_count == 2
    assert not client._logged_in


async def test_reboot_without_its_form_sends_nothing_and_never_touches_factory_reset():
    page = '<form id="resetForm" action="/admin.cgi?/login.html timestamp=9"><input type="hidden" name="submit_flag" value="factory"></form>'
    client = make_client([LOGIN_PAGE, page], [{"status": "1"}])
    with pytest.raises(ValueError):
        await client.async_reboot()
    assert client._session.post.call_count == 1


async def test_read_entities_report_uplink_broadcast_guest_and_access_control():
    from types import SimpleNamespace

    from custom_components.netgear_wax import binary_sensor as binary_platform
    from custom_components.netgear_wax.const import DOMAIN

    status = {
        **STATUS,
        "wifi0": {
            "ap_info": {
                "ssid": "Office&#45;home",
                "security_type": "WPA2-PSK[AES]",
                "wireless_ap": "on",
            },
            "guest_info": {"ssid": "G", "wireless_ap": "off"},
            "sta_info": {"connection_status": "1"},
        },
        "wifi1": {
            "ap_info": {
                "ssid": "Office",
                "security_type": "WPA3",
                "wireless_ap": "off",
            },
            "guest_info": {"ssid": "G", "wireless_ap": "on"},
            "sta_info": {"connection_status": "0"},
        },
    }
    devices = {**DEVICES, "acl_on": "1", "acl_on_guest": "0"}
    client = make_client(
        [LOGIN_PAGE, status, UPDATE_OK, devices, UPDATE_OK, devices], [{"status": "1"}]
    )
    await client.async_get_state()
    await client.async_get_wireless_clients([])
    coordinator = Mock(client=client)
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    added = []
    await binary_platform.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry"), added.extend
    )
    assert len(added) == 8 and not any(
        entity.entity_registry_enabled_default for entity in added
    )
    on = lambda suffix: next(
        entity.is_on for entity in added if entity._name.endswith(suffix)
    )
    assert on("2.4GHz uplink") is True and on("5GHz uplink") is False
    assert on("2.4GHz wifi") is True and on("5GHz wifi") is False
    assert on("2.4GHz guest network") is False and on("5GHz guest network") is True
    assert on(" Access control") is True and on("Guest access control") is False
    assert client.metrics["radios"]["5GHz"]["security"] == "WPA3"
    assert client.metrics["radios"]["2.4GHz"]["ssid"] == "Office-home"


async def test_led_switch_uses_the_clients_own_led_and_shows_an_assumed_state():
    from types import SimpleNamespace

    from custom_components.netgear_wax import switch as switch_platform
    from custom_components.netgear_wax.const import DOMAIN

    client = make_client()
    coordinator = Mock(client=client)
    coordinator.get_device_name.return_value = "EAX15"
    coordinator.get_mac.return_value = "00:11:22:33:44:04"
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    added = []
    await switch_platform.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry"), added.extend
    )
    (led,) = [entity for entity in added if entity.unique_id.endswith("_led_status")]
    assert (
        led._attr_name == "EAX15 Status LED"
        and led.unique_id == "00:11:22:33:44:04_led_status"
    )
    assert (
        led.assumed_state is True
        and led.is_on is None
        and not led.entity_registry_enabled_default
    )


LED_EMPTY = {
    "led_state": "",
    "led_btn_state": "",
    "led_on": "",
    "led_light": "",
    "led_light3": "",
}


@pytest.mark.parametrize(
    "raw, expected",
    [("255", True), ("191", True), ("127", True), ("63", True), ("0", False)],
)
async def test_a_reported_led_state_replaces_the_commanded_one(raw, expected):
    client = make_client(
        [LOGIN_PAGE, LED_PAGE, {**LED_EMPTY, "led_state": raw}],
        [{"status": "1"}, {"status": "1"}],
    )
    assert client.leds_assumed is True
    await client.async_set_led("status", not expected)
    assert client.leds == {"status": expected}
    assert client.leds_assumed is False


async def test_the_led_is_never_polled_by_a_refresh():
    client = make_client([LOGIN_PAGE, STATUS, UPDATE_OK, DEVICES], [{"status": "1"}])
    client.track_leds()  # a further GET would exhaust the fake session
    await client.async_get_state()
    assert client.leds == {}


async def test_a_failing_led_readback_does_not_undo_a_successful_command():
    client = make_client(
        [LOGIN_PAGE, LED_PAGE, "<html>not json</html>"],
        [{"status": "1"}, {"status": "1"}],
    )
    await client.async_set_led("status", True)
    assert client.leds == {"status": True} and client.leds_assumed is True


async def test_setting_the_led_reads_back_what_the_extender_reports():
    client = make_client(
        [LOGIN_PAGE, LED_PAGE, {**LED_EMPTY, "led_state": "0"}],
        [{"status": "1"}, {"status": "1"}],
    )
    await client.async_set_led(
        "status", True
    )  # commanded on, but the extender says it is off
    assert client.leds == {"status": False} and client.leds_assumed is False


async def test_setting_the_led_with_no_readback_shows_the_command():
    client = make_client(
        [LOGIN_PAGE, LED_PAGE, LED_EMPTY], [{"status": "1"}, {"status": "1"}]
    )
    await client.async_set_led("status", False)
    assert client.leds == {"status": False} and client.leds_assumed is True


# --- HTTP on port 80, HTTPS on port 443 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "port,scheme",
    [(80, "http"), ("80", "http"), (443, "https"), ("443", "https"), (8080, "http")],
)
def test_port_443_means_https_and_every_other_port_http(port, scheme):
    client = NetgearEax15Client(
        "admin", "not-a-real-password", "192.0.2.20", port, Mock()
    )
    assert client._base_url.scheme == scheme and client._base_url.port == int(port)


async def test_requests_go_to_the_https_origin_when_the_port_is_443():
    session = Mock()
    context = AsyncMock()
    result = Mock(status=200, headers={})
    result.cookies = SimpleCookie()
    result.content.read = AsyncMock(side_effect=[b'{"x": 1}', b""])
    context.__aenter__.return_value = result
    session.get = Mock(return_value=context)
    client = NetgearEax15Client(
        "admin", "not-a-real-password", "192.0.2.20", 443, session
    )
    await client._request("/refresh_status.aspx", login=True)
    url = session.get.call_args.args[0]
    assert str(url) == "https://192.0.2.20/refresh_status.aspx"
    assert (
        session.get.call_args.kwargs["headers"]["Referer"]
        == "https://192.0.2.20/login.html"
    )
