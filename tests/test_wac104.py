"""Synthetic responses matching WAC104 V1.0.4.21 firmware page structure.

Fixtures are authored here, not copied firmware pages or captures from hardware.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest

from custom_components.netgear_wax.client import NetgearAuthenticationError
from custom_components.netgear_wax.client_wac104 import NetgearWac104Client
from custom_components.netgear_wax.const import DOMAIN

pytestmark = pytest.mark.asyncio

STATUS = """<table id="RouterInfo">
<tr><td><b languageCode="4509">Localized AP name</b></td><td>Office &amp; Lab</td></tr>
<tr><td><b languageCode="4510">Localized MAC</b></td><td>00:11:22:33:44:55</td></tr>
<tr><td><b languageCode="537">Localized firmware</b></td><td>V1.0.4.21</td></tr>
<tr><td><b languageCode="3221">Localized serial</b></td><td>TEST123</td></tr>
</table>"""
HEADER = """<table id="WirelessDevice"><tr>
<td><span languageCode="643">Status</span></td>
<td><span languageCode="192">Name</span></td>
<td><span languageCode="4519">BSSID</span></td>
<td><span languageCode="3261">SSID</span></td>
<td><span languageCode="730">Type</span></td>
<td><span languageCode="4520">Radio</span></td>
<td><span languageCode="83">MAC</span></td>
<td><span languageCode="597">Connection type</span></td></tr>"""
ROW = """<tr><td>Allowed</td><td>Phone &amp; tablet</td><td>00:11:22:33:44:66</td>
<td>Home</td><td>Normal</td><td>5G</td><td>AA-BB-CC-DD-EE-FF</td><td>Wireless</td></tr>"""


def make_client(pages, status=200):
    session = Mock()
    responses = []
    for page in pages:
        response = Mock(status=status, headers={})
        response.content.read = AsyncMock(side_effect=[page.encode(), b""])
        if status >= 400:
            response.raise_for_status.side_effect = aiohttp.ClientResponseError(
                Mock(), (), status=status
            )
        context = AsyncMock()
        context.__aenter__.return_value = response
        responses.append(context)
    session.get.side_effect = responses
    return NetgearWac104Client("admin", "private-password", "192.0.2.10", 80, session)


async def test_login_status_and_wireless_clients():
    client = make_client(
        ["Model=WAC104\n", STATUS, HEADER + ROW + ROW + "</table>", STATUS]
    )
    await client.async_login()
    assert client._state.model == "WAC104"
    assert client._state.device_name == "Office & Lab"
    assert client._state.serial_number == "TEST123"
    assert client._state.firmware_version == "V1.0.4.21"
    assert client._state.total_number_of_devices is None
    clients = await client.async_get_wireless_clients(["wlan0", "wlan1"])
    assert len(clients) == 1
    assert clients[0].mac_address == "aa:bb:cc:dd:ee:ff"
    assert clients[0].hostname == "Phone & tablet"
    assert clients[0].ssid == "Home"
    assert clients[0].radio == "5G"
    assert clients[0].ip_address == ""  # This firmware table omits IP addresses.
    assert (await client.async_get_state()).total_number_of_devices == 1
    for call in client._session.get.call_args_list:
        assert str(call.args[0]).startswith("http://192.0.2.10:80/") or str(
            call.args[0]
        ).startswith("http://192.0.2.10/")
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["auth"].login == "admin"
        assert call.kwargs["timeout"].total == 10
    assert client._session.get.call_args_list[1].kwargs["params"] == {
        "next_file": "RST_status.htm",
        "todo": "cfg_init",
    }


@pytest.mark.parametrize(
    "status,expected",
    [
        (401, NetgearAuthenticationError),
        (403, NetgearAuthenticationError),
        (500, aiohttp.ClientResponseError),
        (302, ValueError),
    ],
)
async def test_http_failures(status, expected):
    client = make_client(["Login"], status)
    with pytest.raises(expected):
        await client.async_login()
    assert client._session.get.call_count == 1


@pytest.mark.parametrize(
    "page", ["Model=WAC120\n", "<html>Login</html>", "Model=@model_name#"]
)
async def test_non_wac104_is_rejected(page):
    with pytest.raises(ValueError, match="not a WAC104"):
        await make_client([page]).async_login()


@pytest.mark.parametrize(
    "page",
    [
        "<html>Login</html>",
        STATUS.replace("00:11:22:33:44:55", "@lan_mac#"),
        STATUS.replace("V1.0.4.21", ""),
    ],
)
async def test_bad_status_never_creates_an_identity(page):
    with pytest.raises(ValueError, match="missing device identity"):
        await make_client(["Model=WAC104\n", page]).async_login()


async def test_empty_list_is_distinct_from_missing_or_partial_table():
    client = make_client(
        [
            HEADER + "</table>",
            "<html>Login</html>",
            HEADER + "<tr><td>partial</td></tr></table>",
        ]
    )
    assert await client.async_get_wireless_clients([]) == []
    with pytest.raises(ValueError, match="table is missing"):
        await client.async_get_wireless_clients([])
    with pytest.raises(ValueError, match="incomplete"):
        await client.async_get_wireless_clients([])


async def test_pages_are_read_until_eof_and_size_is_bounded():
    client = make_client([""])
    response = client._session.get.side_effect.__next__().__aenter__.return_value
    response.content.read.side_effect = [b"Model=", b"WAC104\n", b""]
    context = AsyncMock()
    context.__aenter__.return_value = response
    client._session.get.side_effect = None
    client._session.get.return_value = context
    assert await client._get("/currentsetting.htm") == "Model=WAC104\n"
    response.content.read.side_effect = [b"x" * 8192] * 65
    with pytest.raises(ValueError, match="size limit"):
        await client._get("/currentsetting.htm")


async def test_control_platforms_are_created():
    from custom_components.netgear_wax.button import async_setup_entry as buttons
    from custom_components.netgear_wax.update import async_setup_entry as updates

    client = make_client([])
    coordinator = SimpleNamespace(client=client, get_device_name=lambda: "AP")
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    for setup in (buttons, updates):
        add = Mock()
        await setup(hass, SimpleNamespace(entry_id="entry"), add)
        assert len(add.call_args.args[0]) == 1


@pytest.mark.parametrize("page", [HEADER + ROW, HEADER + "<tr><td>partial</table>"])
async def test_truncated_client_table_does_not_look_empty(page):
    client = make_client([page])
    with pytest.raises(ValueError, match="missing or incomplete"):
        await client.async_get_wireless_clients([])
