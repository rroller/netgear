"""Synthetic WAX220 responses based on stock V1.0.3.6 templates, not hardware."""

import json
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.netgear_wax.client import NetgearAuthenticationError
from custom_components.netgear_wax.client_wax220 import NetgearWax220Client

pytestmark = pytest.mark.asyncio
LOGIN_JS = "var ts = '123'; data: {anticsrf: 'login-token', submitType: 'sso_login'};"
STATE_HTML = '<td myid="Device_Serial_Number_text">TEST123</td><td myid="lan_mac_text">00:11:22:33:44:55</td>'
STATE_JS = "var devicename = 'Office AP'; var firmwareversion = 'V1.0.3.6'; var model_name = 'WAX220'.slice(-2);"
CLIENT_JS = "dataStr = {anticsrf: 'clients-token', submitType: 'get_lan_dev'}; url: '/apply.cgi?wireless_connections.htm timestamp=123';"
CLIENTS = {
    "wifinets": [
        {
            "device": "wifi0",
            "opmode": "ap",
            "networks": [
                {
                    "ssid": "Office",
                    "up": "true",
                    "bssid": "00:11:22:33:44:66",
                    "networkname": "wifi0_ssid_1",
                    "assoclist": {
                        "aa:bb:cc:dd:ee:ff": {
                            "mac": "aa:bb:cc:dd:ee:ff",
                            "hostname": "Phone",
                            "ipaddr": "192.0.2.20",
                        }
                    },
                }
            ],
        }
    ]
}


def make_client(get_pages=(), post_pages=()):
    session = Mock()

    def response(value):
        if isinstance(value, tuple):
            status, body = value
        else:
            status, body = 200, value
        if isinstance(body, dict):
            body = json.dumps(body)
        result = Mock(status=status, headers={})
        result.cookies = SimpleCookie("sysauth=private-cookie")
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
    return NetgearWax220Client("admin", "private-password", "192.0.2.10", 443, session)


async def test_login_status_and_clients():
    client = make_client(
        ["login", LOGIN_JS, STATE_HTML, STATE_JS, CLIENT_JS], [{"status": 0}, CLIENTS]
    )
    state = await client.async_get_state()
    assert state.model == "WAX220"
    assert state.mac_address == "00:11:22:33:44:55"
    assert state.device_name == "Office AP"
    assert state.firmware_version == "V1.0.3.6"
    assert state.serial_number == "TEST123"
    assert state.total_number_of_devices is None
    clients = await client.async_get_wireless_clients([])
    assert clients[0].hostname == "Phone"
    assert clients[0].ssid == "Office"
    assert clients[0].ip_address == "192.0.2.20"
    assert state.total_number_of_devices == 1
    calls = client._session.post.call_args_list
    assert calls[0].kwargs["data"] == {
        "anticsrf": "login-token",
        "submitType": "sso_login",
        "username": "admin",
        "password": "private-password",
    }
    assert calls[1].kwargs["data"] == {
        "anticsrf": "clients-token",
        "submitType": "get_lan_dev",
    }
    assert calls[1].args[0].path == "/apply.cgi"
    assert calls[1].kwargs["headers"]["Cookie"] == "sysauth=private-cookie"
    assert all(
        call.kwargs["allow_redirects"] is False
        for call in client._session.get.call_args_list + calls
    )


@pytest.mark.parametrize("status", [2, 3])
async def test_login_rejections_are_auth_failures(status):
    client = make_client(["login", LOGIN_JS], [{"status": status}])
    with pytest.raises(NetgearAuthenticationError):
        await client.async_login()
    client._session.post.assert_called_once()
    assert not client._logged_in


async def test_multilogin_does_not_force_session_takeover():
    client = make_client(["login", LOGIN_JS], [{"status": 1}])
    with pytest.raises(ValueError, match="administrator session"):
        await client.async_login()
    client._session.post.assert_called_once()


@pytest.mark.parametrize(
    "script",
    [
        "var ts = '123';",
        "var ts = '123'; anticsrf: '<% generateToken(1) %>'",
        "unexpected",
    ],
)
async def test_invalid_login_page_never_sends_password(script):
    client = make_client(["login", script])
    with pytest.raises(ValueError):
        await client.async_login()
    client._session.post.assert_not_called()


async def test_session_expiry_reauthenticates_once():
    client = make_client(
        [(401, "expired"), "login", LOGIN_JS, STATE_HTML, STATE_JS], [{"status": 0}]
    )
    client._logged_in = True
    assert (await client.async_get_state()).model == "WAX220"
    assert client._session.post.call_count == 1


async def test_repeated_session_expiry_is_bounded():
    client = make_client(
        [(401, "expired"), "login", LOGIN_JS, (401, "expired")], [{"status": 0}]
    )
    client._logged_in = True
    with pytest.raises(ValueError, match="session could not be established"):
        await client.async_get_state()
    assert client._session.post.call_count == 1


@pytest.mark.parametrize(
    "script",
    [
        STATE_JS.replace("WAX220", "WAX610"),
        STATE_JS.replace("firmwareversion", "unknown"),
    ],
)
async def test_status_rejects_wrong_model_or_missing_firmware(script):
    client = make_client([STATE_HTML, script])
    client._logged_in = True
    with pytest.raises(ValueError):
        await client.async_get_state()


@pytest.mark.parametrize(
    "result",
    [{}, {"wifinets": "bad"}, {"wifinets": [{}]}, {"wifinets": [{"networks": [{}]}]}],
)
async def test_missing_client_data_is_not_an_empty_list(result):
    client = make_client([CLIENT_JS], [result])
    client._logged_in = True
    with pytest.raises(ValueError):
        await client.async_get_wireless_clients([])
    assert client._client_count is None


async def test_valid_empty_list():
    client = make_client([CLIENT_JS], [{"wifinets": []}])
    client._logged_in = True
    assert await client.async_get_wireless_clients([]) == []
    assert client._client_count == 0


async def test_foreign_request_url_cannot_receive_cookies_or_token():
    client = make_client(
        [CLIENT_JS.replace("/apply.cgi?", "https://other.example/apply.cgi?")]
    )
    client._logged_in = True
    with pytest.raises(ValueError, match="outside the selected device"):
        await client.async_get_wireless_clients([])
    client._session.post.assert_not_called()


async def test_logout_releases_only_this_session():
    client = make_client(["Goodbye"])
    client._logged_in = True
    client._cookies = {"sysauth": "cookie"}
    await client.async_logout()
    assert client._session.get.call_args.args[0].path == "/LGO_logout.htm"
    assert client._cookies == {}
    assert not client._logged_in


@pytest.mark.parametrize(
    "status,expected",
    [(403, NetgearAuthenticationError), (500, aiohttp.ClientResponseError)],
)
async def test_login_http_failures_remain_distinct(status, expected):
    client = make_client([(status, "failure")])
    with pytest.raises(expected):
        await client.async_login()


async def test_html_session_redirect_renews_without_following_it():
    redirect = '<html><script>// redirect_flag\nvar page="sysauth.htm";</script></html>'
    client = make_client(
        [redirect, "login", LOGIN_JS, STATE_HTML, STATE_JS], [{"status": 0}]
    )
    client._logged_in = True
    assert (await client.async_get_state()).model == "WAX220"
    assert client._session.post.call_count == 1


async def test_response_size_is_bounded():
    client = make_client([""])
    context = next(client._session.get.side_effect)
    context.__aenter__.return_value.content.read.side_effect = [b"x" * 8192] * 129
    client._session.get.side_effect = None
    client._session.get.return_value = context
    with pytest.raises(ValueError, match="size limit"):
        await client._request("/device_status.htm")


async def test_partial_association_record_is_not_accepted_as_empty():
    clients = json.loads(json.dumps(CLIENTS))
    clients["wifinets"][0]["networks"][0]["assoclist"] = {"key": {"hostname": "Phone"}}
    client = make_client([CLIENT_JS], [clients])
    client._logged_in = True
    with pytest.raises(ValueError, match="MAC is invalid"):
        await client.async_get_wireless_clients([])
    assert client._client_count is None


async def test_unsupported_actions_are_not_exposed():
    from types import SimpleNamespace
    from custom_components.netgear_wax.const import DOMAIN
    from custom_components.netgear_wax.button import async_setup_entry as buttons
    from custom_components.netgear_wax.update import async_setup_entry as updates
    from custom_components.netgear_wax.switch import async_setup_entry as switches

    coordinator = SimpleNamespace(client=make_client())
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    for setup in (buttons, updates, switches):
        add = Mock()
        await setup(hass, SimpleNamespace(entry_id="entry"), add)
        add.assert_not_called()


async def test_absent_radios_match_stock_ui_filtering():
    result = json.loads(json.dumps(CLIENTS))
    result["wifinets"].extend([None, {"device": ""}])
    client = make_client([CLIENT_JS], [result])
    client._logged_in = True
    assert len(await client.async_get_wireless_clients([])) == 1
