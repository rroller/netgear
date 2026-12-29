"""Independent synthetic LuCI and WAX214v2 CGI fixtures from firmware inspection."""

import hashlib
import json
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from multidict import CIMultiDict

from custom_components.netgear_wax.client import NetgearAuthenticationError
from custom_components.netgear_wax.client_wax214 import (
    NetgearWax214Client,
    NetgearWax214V2Client,
)
from tests.test_wax220 import LOGIN_JS, STATE_HTML, STATE_JS, CLIENT_JS, CLIENTS

pytestmark = pytest.mark.asyncio
STOK = "0123456789abcdef0123456789abcdef"
COOKIE = "abcdef0123456789abcdef0123456789"
STATUS = (
    STATE_HTML
    + """<script>var model_name = 'WAX214'.slice(-2);
var firmwareVersion = '2.1.1.3'; var SystemName = repSpecHTML("Office &amp; Lab");</script>"""
)
OVERVIEW = {
    "wifinets": [
        {
            "device": "wifi0",
            "opmode": "ap",
            "networks": [
                {
                    "ssid": "Home",
                    "up": True,
                    "bssid": "00:11:22:33:44:66",
                    "networkname": "wifi0_ssid_1",
                    "assoclist": {"aa:bb:cc:dd:ee:ff": {"MODE": "11ax", "rssi": -40}},
                }
            ],
        }
    ]
}


def response(body="", status=200, headers=None):
    result = Mock(status=status, headers=CIMultiDict(headers or {}))
    result.cookies = SimpleCookie()
    for cookie in result.headers.getall("Set-Cookie", []):
        result.cookies.load(cookie)
    result.content.read = AsyncMock(
        side_effect=[
            (json.dumps(body) if isinstance(body, dict) else body).encode(),
            b"",
        ]
    )
    if status >= 400:
        result.raise_for_status.side_effect = aiohttp.ClientResponseError(
            Mock(real_url=f"https://ap/cgi-bin/luci/;stok={STOK}/admin/status"),
            (),
            status=status,
        )
    context = AsyncMock()
    context.__aenter__.return_value = result
    return context


def login_response(location=True):
    return response(
        status=302 if location else 200,
        headers={
            "Set-Cookie": f"sysauth={COOKIE}; Path=/cgi-bin/luci/;stok={STOK}",
            **(
                {"Location": f"/cgi-bin/luci/;stok={STOK}/admin/status/overview"}
                if location
                else {}
            ),
        },
    )


def make_client(gets=(), posts=(), cls=NetgearWax214Client):
    session = Mock()
    session.get.side_effect = list(gets)
    session.post.side_effect = list(posts)
    return cls("admin", "pässword", "192.0.2.10", 443, session)


@pytest.mark.parametrize("redirect", [False, True])
async def test_original_login_and_status(redirect):
    client = make_client(
        [
            response(STATUS),
            response("[[1, 3, 3, 3]]"),
            response("[]"),
            response({"uptime": 123}),
        ],
        [login_response(redirect)],
    )
    state = await client.async_get_state()
    post = client._session.post.call_args
    assert post.args[0].path == "/cgi-bin/luci"
    assert post.kwargs["data"] == {
        "username": "admin",
        "password": hashlib.md5(
            "pässword\n".encode(), usedforsecurity=False
        ).hexdigest(),
        "agree": "1",
        "agree_info": "on",
    }
    assert post.kwargs["headers"]["Cookie"] == "is_login=1"
    get = client._session.get.call_args
    assert get.args[0].path == f"/cgi-bin/luci/;stok={STOK}/admin/status/overview"
    assert (
        get.kwargs["headers"]["Cookie"] == f"is_login=1; sysauth={COOKIE}; stok={STOK}"
    )
    assert not get.kwargs["allow_redirects"]
    assert state.model == "WAX214"
    assert state.device_name == "Office & Lab"
    assert state.firmware_version == "2.1.1.3"
    assert state.mac_address == "00:11:22:33:44:55"
    assert state.serial_number == "TEST123"


async def test_original_associations_enriched_by_fingerprint_metadata():
    client = make_client(
        [
            response(OVERVIEW),
            response({"info": ["aa:bb:cc:dd:ee:ff|192.0.2.20|Android|Phone"]}),
        ]
    )
    client._logged_in = True
    client._stok = STOK
    clients = await client.async_get_wireless_clients([])
    assert len(clients) == 1
    assert clients[0].mac_address == "aa:bb:cc:dd:ee:ff"
    assert clients[0].hostname == "Phone"
    assert clients[0].operating_system == "Android"
    assert clients[0].mode == "11ax"
    assert clients[0].ssid == "Home"
    assert clients[0].ip_address == "192.0.2.20"
    assert client._session.get.call_args_list[0].args[0].query["status"] == "1"


async def test_optional_fingerprints_do_not_break_association_list():
    client = make_client([response(OVERVIEW), response("Not found", status=404)])
    client._logged_in = True
    client._stok = STOK
    clients = await client.async_get_wireless_clients([])
    assert len(clients) == 1
    assert clients[0].hostname == clients[0].ip_address == ""


@pytest.mark.parametrize("body", ["Invalid password!", "Invalid username or password!"])
async def test_rejected_credentials_are_auth_failure(body):
    with pytest.raises(NetgearAuthenticationError):
        await make_client(posts=[response(body)]).async_login()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Set-Cookie": f"sysauth={COOKIE}"},
        {"Location": f"/cgi-bin/luci/;stok={STOK}/admin/status"},
    ],
)
async def test_login_requires_cookie_and_token(headers):
    client = make_client(posts=[response(headers=headers)])
    with pytest.raises(ValueError, match="sysauth cookie and session token"):
        await client.async_login()
    assert not client._logged_in


async def test_foreign_login_redirect_is_not_followed():
    client = make_client(
        posts=[
            response(
                status=302,
                headers={
                    "Location": f"https://foreign.example/cgi-bin/luci/;stok={STOK}/admin/status"
                },
            )
        ]
    )
    with pytest.raises(ValueError, match="redirect"):
        await client.async_login()
    client._session.get.assert_not_called()


async def test_expired_luci_session_is_renewed_once():
    client = make_client(
        [
            response(status=302, headers={"Location": "/cgi-bin/luci"}),
            response(STATUS),
            response("[[1, 3, 3, 3]]"),
            response("[]"),
            response({"uptime": 123}),
        ],
        [login_response()],
    )
    client._logged_in = True
    client._stok = "a" * 32
    assert (await client.async_get_state()).model == "WAX214"
    client._session.post.assert_called_once()
    assert client._stok == STOK


async def test_http_errors_do_not_expose_stok_in_tracebacks():
    import traceback

    client = make_client([response(status=500)])
    client._logged_in = True
    client._stok = STOK
    with pytest.raises(aiohttp.ClientError) as error:
        await client.async_get_state()
    assert STOK not in "".join(traceback.format_exception(error.value))


async def test_luci_logout_uses_token_and_clears_session():
    client = make_client([response(status=302, headers={"Location": "/cgi-bin/luci"})])
    client._logged_in = True
    client._stok = STOK
    client._cookies = {"sysauth": COOKIE}
    await client.async_logout()
    assert client._session.get.call_args.args[0].path.endswith("/admin/logout")
    assert not client._logged_in
    assert client._cookies == {}
    assert client._stok == ""


async def test_v2_uses_cgi_instead_of_original_luci_protocol():
    client = make_client(
        [
            response("login"),
            response(LOGIN_JS),
            response(STATE_HTML),
            response(STATE_JS.replace("WAX220", "WAX214v2")),
            response(CLIENT_JS),
        ],
        [response({"status": 0}), response(CLIENTS)],
        cls=NetgearWax214V2Client,
    )
    assert (await client.async_get_state()).model == "WAX214v2"
    assert len(await client.async_get_wireless_clients([])) == 1
    assert client._session.post.call_args_list[0].args[0].path == "/sso_login.cgi"
    assert client._session.post.call_args_list[1].args[0].path == "/apply.cgi"


@pytest.mark.parametrize(
    "cls,document,script",
    [
        (NetgearWax214Client, STATUS.replace("WAX214", "WAX218"), None),
        (NetgearWax214V2Client, STATE_HTML, STATE_JS),
    ],
)
async def test_wrong_family_is_rejected(cls, document, script):
    pages = [response(document)] + ([response(script)] if script else [])
    client = make_client(pages, cls=cls)
    client._logged_in = True
    if cls is NetgearWax214Client:
        client._stok = STOK
    with pytest.raises(ValueError, match="selected device"):
        await client.async_get_state()


async def test_multiple_cookie_headers_are_accepted():
    headers = CIMultiDict()
    headers.add("Set-Cookie", "unrelated=value; Path=/")
    headers.add("Set-Cookie", f"sysauth={COOKIE}; Path=/cgi-bin/luci/;stok={STOK}")
    client = make_client(posts=[response(headers=headers)])
    await client.async_login()
    assert client._logged_in
    assert client._cookies["sysauth"] == COOKIE
    assert client._stok == STOK


async def test_invalid_token_never_reaches_an_authenticated_request():
    client = make_client(
        posts=[
            response(
                headers={
                    "Set-Cookie": f"sysauth={COOKIE}; Path=/cgi-bin/luci/;stok=not-a-token"
                }
            )
        ]
    )
    with pytest.raises(ValueError, match="session token"):
        await client.async_get_state()
    client._session.get.assert_not_called()


async def test_original_missing_associations_do_not_report_zero_clients():
    client = make_client(
        [
            response(
                {
                    "wifinets": [
                        {
                            "device": "wifi0",
                            "opmode": "ap",
                            "networks": [{"up": True, "ssid": "Home"}],
                        }
                    ]
                }
            ),
            response({"info": []}),
        ]
    )
    client._logged_in = True
    client._stok = STOK
    with pytest.raises(ValueError, match="association list"):
        await client.async_get_wireless_clients([])
    assert client._client_count is None


async def test_unsupported_controls_are_hidden_for_both_revisions():
    from types import SimpleNamespace
    from custom_components.netgear_wax.const import DOMAIN
    from custom_components.netgear_wax.button import async_setup_entry as buttons
    from custom_components.netgear_wax.update import async_setup_entry as updates
    from custom_components.netgear_wax.switch import async_setup_entry as switches
    from custom_components.netgear_wax.wax_metrics import LED_NAMES

    for cls in (NetgearWax214Client, NetgearWax214V2Client):
        coordinator = SimpleNamespace(
            client=make_client(cls=cls),
            get_device_name=lambda: "AP",
            get_mac=lambda: "00:11:22:33:44:55",
        )
        hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
        for setup in (buttons, updates, switches):
            add = Mock()
            await setup(hass, SimpleNamespace(entry_id="entry"), add)
            if setup is switches and cls is NetgearWax214Client:
                # Only the verified LED switches, disabled by default; no SSID or firmware controls.
                [entities] = add.call_args.args
                assert [entity.unique_id for entity in entities] == [
                    f"00:11:22:33:44:55_led_{led}" for led in LED_NAMES
                ]
                assert not any(
                    entity.entity_registry_enabled_default for entity in entities
                )
            elif setup is buttons and cls is NetgearWax214Client:
                # Only the restart button, disabled by default; the page's factory-reset button is never exposed.
                [entities] = add.call_args.args
                assert [entity.unique_id for entity in entities] == [
                    "00:11:22:33:44:55_reboot"
                ]
                assert not entities[0].entity_registry_enabled_default
            else:
                add.assert_not_called()


async def test_v2_hardware_empty_model_and_array_associations():
    """Reproduce the V1.0.2.5 status and two-radio client shapes from #14."""
    script = STATE_JS.replace("'WAX220'", "''").replace("V1.0.3.6", "V1.0.2.5")
    data = {"wifinets": []}
    for radio in range(2):
        stations = [None, False, "", 0]
        stations.extend(
            {
                "mac": f"aa:bb:cc:dd:{radio:02x}:{index:02x}",
                "hostname": f"client-{radio}-{index}",
                "ipaddr": f"192.0.2.{20 + radio * 17 + index}",
                "MODE": "11ax",
            }
            for index in range(17)
        )
        data["wifinets"].append(
            {
                "device": f"wifi{radio}",
                "opmode": "ap",
                "networks": [
                    {"ssid": f"ssid-{radio}", "up": True, "assoclist": stations}
                ],
            }
        )
    login = response(
        {"status": 0}, headers={"Set-Cookie": "jwt_local=abc+/def==; HttpOnly; Path=/"}
    )
    client = make_client(
        [
            response("<title>NETGEAR WAX214v2 </title>"),
            response(LOGIN_JS),
            response(STATE_HTML),
            response(script),
            response(CLIENT_JS),
        ],
        [login, response(data)],
        cls=NetgearWax214V2Client,
    )
    state = await client.async_get_state()
    clients = await client.async_get_wireless_clients([])
    assert state.model == "WAX214v2"
    assert state.firmware_version == "V1.0.2.5"
    assert state.serial_number == "TEST123"
    assert len(clients) == state.total_number_of_devices == 34
    assert {item.radio for item in clients} == {"wifi0", "wifi1"}
    assert {item.ssid for item in clients} == {"ssid-0", "ssid-1"}
    request = client._session.get.call_args_list[2]
    assert request.kwargs["headers"]["Cookie"] == "jwt_local=abc+/def=="
    assert "cookies" not in request.kwargs
    # Exercise aiohttp's actual request header construction without the network.
    wire = aiohttp.ClientRequest(
        "GET", request.args[0], headers=request.kwargs["headers"]
    )
    assert wire.headers["Cookie"] == "jwt_local=abc+/def=="


@pytest.mark.parametrize("title", ["WAX220", "Unknown", ""])
async def test_empty_model_fallback_still_rejects_wrong_device(title):
    client = make_client(
        [
            response(f"<title>NETGEAR {title}</title>"),
            response(LOGIN_JS),
            response(STATE_HTML),
            response(STATE_JS.replace("'WAX220'", "''")),
        ],
        [response({"status": 0})],
        cls=NetgearWax214V2Client,
    )
    with pytest.raises(ValueError, match="selected device"):
        await client.async_get_state()


@pytest.mark.parametrize(
    "value", ["invalid;cookie", "invalid\r\nInjected: value", '"quoted"']
)
async def test_unsafe_cookie_is_rejected_without_sending_request(value):
    client = make_client(cls=NetgearWax214V2Client)
    client._cookies = {"jwt_local": value}
    with pytest.raises(ValueError, match="Invalid management session cookie"):
        await client._request("/device_status.htm")
    client._session.get.assert_not_called()


@pytest.mark.parametrize(
    "associations", [[], {}, [None, False, "", 0], {"missing": None}]
)
async def test_empty_association_shapes_are_valid(associations):
    import copy

    client = make_client(cls=NetgearWax214V2Client)
    data = copy.deepcopy(CLIENTS)
    data["wifinets"][0]["networks"][0]["assoclist"] = associations
    assert client._parse_clients(data) == []


@pytest.mark.parametrize("associations", [None, "bad", 1, ["bad"], [True]])
async def test_malformed_associations_still_raise(associations):
    import copy

    client = make_client(cls=NetgearWax214V2Client)
    data = copy.deepcopy(CLIENTS)
    data["wifinets"][0]["networks"][0]["assoclist"] = associations
    with pytest.raises(ValueError):
        client._parse_clients(data)
    assert client._client_count is None


async def test_original_hardware_monitor_radio_does_not_break_client_refresh():
    """Model the reported 9+1 clients alongside an inactive scanning radio."""
    radios = []
    for band, count in enumerate((9, 1)):
        stations = {
            f"02:00:00:00:{band:02x}:{i:02x}": {
                "MODE": "11NG" if band == 0 else "11AXA",
                "rssi": -50,
            }
            for i in range(count)
        }
        radios.append(
            {
                "device": f"wifi{band}",
                "opmode": "ap",
                "band": {"g": band == 0, "a": band == 1},
                "networks": [
                    {
                        "up": False,
                        "ssid": "Disabled",
                        "bssid": "00:00:00:00:00:00",
                        "assoclist": {},
                    },
                    {
                        "up": True,
                        "ssid": f"Home-{band}",
                        "bssid": f"02:00:00:01:00:{band:02x}",
                        "networkname": f"wifi{band}_ssid_1",
                        "ifname": f"ath{band}",
                        "assoclist": stations,
                    },
                ],
            }
        )
    radios.append(
        {
            "device": "wifi2",
            "opmode": "mon",
            "up": False,
            "band": {"g": True},
            "networks": [
                {
                    "ifname": "scan_2",
                    "networkname": "wifi2_scan",
                    "up": False,
                    "ssid": "scan_2",
                    "assoclist": {},
                }
            ],
        }
    )
    client = make_client([response({"wifinets": radios}), response({"info": []})])
    client._logged_in, client._stok = True, STOK
    clients = await client.async_get_wireless_clients([])
    assert len(clients) == client._client_count == 10
    assert sum(c.radio == "wifi0" for c in clients) == 9
    assert sum(c.radio == "wifi1" for c in clients) == 1
    assert client.metrics["radios"]["2.4GHz"]["clients"] == 9
    assert client.metrics["radios"]["5GHz"]["clients"] == 1
    assert not any(c.radio == "wifi2" for c in clients)


@pytest.mark.parametrize(
    "ip,expected",
    [
        ("0.0.0.0", ""),
        ("::", ""),
        ("", ""),
        ("192.0.2.20", "192.0.2.20"),
        ("2001:db8::20", "2001:db8::20"),
    ],
)
async def test_original_fingerprint_unspecified_ip_is_not_a_client_address(
    ip, expected
):
    client = make_client(
        [
            response(OVERVIEW),
            response({"info": [f"aa:bb:cc:dd:ee:ff|{ip}|LINUX|Office Phone"]}),
        ]
    )
    client._logged_in, client._stok = True, STOK
    clients = await client.async_get_wireless_clients([])
    assert len(clients) == 1
    assert clients[0].ip_address == expected
    assert clients[0].hostname == "Office Phone"
    assert clients[0].operating_system == "LINUX"


async def test_unknown_radio_mode_still_rejects_unreliable_client_data():
    client = make_client(
        [
            response(
                {
                    "wifinets": [
                        {"device": "wifi0", "opmode": "future_unknown", "networks": []}
                    ]
                }
            ),
            response({"info": []}),
        ]
    )
    client._logged_in, client._stok = True, STOK
    with pytest.raises(ValueError, match="operating mode is unsupported"):
        await client.async_get_wireless_clients([])
    assert client._client_count is None


async def test_monitor_only_hardware_response_is_a_successful_empty_list():
    client = make_client(
        [
            response(
                {"wifinets": [{"device": "wifi2", "opmode": "mon", "networks": []}]}
            ),
            response({"info": []}),
        ]
    )
    client._logged_in, client._stok = True, STOK
    assert await client.async_get_wireless_clients([]) == []
    assert client._client_count == 0
