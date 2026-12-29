"""Device uptime parsing, optional API reads and Home Assistant sensor metadata."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfTime

from custom_components.netgear_wax.client import DeviceState
from custom_components.netgear_wax.client_wax220 import _SessionExpired
from custom_components.netgear_wax.client_wax214 import (
    NetgearWax214Client,
    NetgearWax214V2Client,
)
from custom_components.netgear_wax.sensor import NetgearUptimeSensor
from custom_components.netgear_wax.uptime import parse_uptime

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, 0),
        (123.5, 123.5),
        ("120", 120),
        ("00 Days 02 Hrs 03 Mins", 7380),
        ("2 days, 03:04:05", 183845),
        ("27:04:05", 97445),
        ("2d 3h 4m 5s", 183845),
        ("4 hours 2 minutes", 14520),
        ("10 seconds", 10),
    ],
)
async def test_reported_formats(value, expected):
    assert parse_uptime(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "unknown",
        "@up_time#",
        -1,
        "-1",
        True,
        False,
        float("inf"),
        float("nan"),
        {},
        [],
        "1:60:00",
        "1:00:60",
        "2 days 25:00:00",
        "1 day unexpected",
        10**400,
    ],
)
async def test_missing_and_invalid_are_unknown(value):
    assert parse_uptime(value) is None


async def test_wax_requests_device_uptime_and_does_not_retain_old_value():
    from tests.test_api import state_response, response
    from custom_components.netgear_wax.client_wax import NetgearWaxClient
    from unittest.mock import Mock
    import json

    client = NetgearWaxClient("admin", "secret", "ap.example", 443, Mock())
    client._lhttpdsid, client._security_token = "session", "token"
    data = state_response()
    data["system"]["monitor"]["DeviceInfo"] = {"UpTime": "02 Days 03 Hrs 04 Mins"}
    client._session.post = AsyncMock(return_value=response(data))
    assert (await client.async_get_state()).uptime_seconds == 183840
    request = json.loads(client._session.post.call_args.kwargs["data"])
    assert request["system"]["monitor"]["DeviceInfo"] == {"UpTime": ""}
    data["system"]["monitor"]["DeviceInfo"] = {"UpTime": 5}
    client._session.post.return_value = response(data)
    assert (await client.async_get_state()).uptime_seconds == 5
    data["system"]["monitor"].pop("DeviceInfo")
    client._session.post.return_value = response(data)
    assert (await client.async_get_state()).uptime_seconds is None


async def test_wac104_uses_system_not_radio_uptime():
    from tests.test_wac104 import make_client, STATUS

    document = STATUS.replace(
        "</table>",
        '<tr><td><b languageCode="649">Localized uptime</b></td><td>2 days, 03:04:05</td></tr></table>',
    )
    client = make_client(["Model=WAC104\n", document])
    assert (await client.async_get_state()).uptime_seconds == 183845


SYNC_JS = """function other_status() { data={anticsrf:'wrong-token'}; }
function sync_deviceinfo() {
 data1 = {anticsrf: 'uptime-token', submitType:'sync_deviceinfo', time:1, mem:1};
 ajax_normal({type:'POST', url:'/apply.cgi?device_status.htm timestamp=123', data:data1});
}
function next_function() { }
"""


@pytest.mark.parametrize("cls", [NetgearWax214V2Client, None])
async def test_cgi_uptime_uses_verified_read_action(cls):
    from tests.test_wax214 import make_client, response
    from custom_components.netgear_wax.client_wax220 import NetgearWax220Client

    client = make_client(
        posts=[response({"uptime": 987.5})], cls=cls or NetgearWax220Client
    )
    client._logged_in = True
    assert await client._optional_uptime(SYNC_JS) == 987.5
    post = client._session.post.call_args
    assert post.args[0].path == "/apply.cgi"
    assert post.kwargs["data"] == {
        "anticsrf": "uptime-token",
        "submitType": "sync_deviceinfo",
        "time": 1,
        "mem": 1,
    }


@pytest.mark.parametrize(
    "failure", [ValueError(), TimeoutError(), aiohttp.ClientConnectionError()]
)
async def test_optional_uptime_failure_leaves_identity_available(failure):
    from tests.test_wax214 import make_client, response
    from tests.test_wax220 import STATE_HTML, STATE_JS

    client = make_client(
        [
            response(STATE_HTML),
            response(STATE_JS.replace("WAX220", "WAX214v2") + SYNC_JS),
        ],
        cls=NetgearWax214V2Client,
    )
    client._logged_in = True
    client._session.post.side_effect = failure
    state = await client.async_get_state()
    assert state.uptime_seconds is None
    assert state.mac_address == "00:11:22:33:44:55"


async def test_luci_uptime_queries_status_two():
    from tests.test_wax214 import make_client, response, STOK

    client = make_client([response({"uptime": 100})])
    client._logged_in, client._stok = True, STOK
    assert await client._optional_uptime() == 100
    request = client._session.get.call_args
    assert request.args[0].query["status"] == "2"
    assert request.args[0].path.endswith("/status/overview")


async def test_expired_optional_read_still_renews_session():
    from tests.test_wax214 import make_client

    client = make_client(cls=NetgearWax214V2Client)
    client._logged_in = True
    client._read_state = AsyncMock(
        side_effect=[_SessionExpired(), DeviceState(uptime_seconds=10)]
    )
    client.async_login = AsyncMock()
    assert (await client.async_get_state()).uptime_seconds == 10
    client.async_login.assert_awaited_once()


@pytest.mark.parametrize(
    "script",
    [
        "unsupported",
        SYNC_JS.replace("/apply.cgi", "https://foreign.example/apply.cgi"),
        SYNC_JS.replace("/apply.cgi", "/reboot.cgi"),
        SYNC_JS.replace("uptime-token", "<% token %>"),
    ],
)
async def test_invalid_uptime_read_never_sends_a_command(script):
    from tests.test_wax214 import make_client

    client = make_client(cls=NetgearWax214V2Client)
    assert await client._optional_uptime(script) is None
    client._session.post.assert_not_called()


async def test_sensor_reports_duration_and_reboot_without_counting_ha_runtime():
    from unittest.mock import Mock

    coordinator = Mock(_state=DeviceState(uptime_seconds=120))
    coordinator.get_mac.return_value = "00:11:22:33:44:55"
    coordinator.get_device_name.return_value = "Office"
    sensor = NetgearUptimeSensor(coordinator, SimpleNamespace(entry_id="ap"), "Uptime")
    assert sensor.device_class == SensorDeviceClass.DURATION
    assert sensor.native_unit_of_measurement == UnitOfTime.SECONDS
    assert sensor.state_class == SensorStateClass.MEASUREMENT
    assert sensor.entity_category == EntityCategory.DIAGNOSTIC
    assert sensor.native_value == 120
    coordinator._state.uptime_seconds = 0
    assert sensor.native_value == 0
    coordinator._state.uptime_seconds = None
    assert sensor.native_value is None


async def test_optional_read_does_not_swallow_session_expiry():
    from tests.test_wax214 import make_client

    client = make_client(cls=NetgearWax214V2Client)
    client._read_uptime = AsyncMock(side_effect=_SessionExpired())
    with pytest.raises(_SessionExpired):
        await client._optional_uptime(SYNC_JS)
