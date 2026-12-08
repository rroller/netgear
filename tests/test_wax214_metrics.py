"""Read-only WAX214 diagnostics: memory, CPU, per-radio and per-client link metrics."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.sensor import SensorDeviceClass

from custom_components.netgear_wax import client_wax214, sensor as sensor_platform
from custom_components.netgear_wax.client_wax220 import _SessionExpired
from custom_components.netgear_wax.const import DOMAIN
from custom_components.netgear_wax.sensor import NetgearClientSignalSensor, NetgearMetricSensor, _metric_sensors
from custom_components.netgear_wax.wax_metrics import parse_cpu, parse_memory, parse_radios_and_clients
from tests.test_wax214 import STATUS, STOK, login_response, make_client, response

pytestmark = pytest.mark.asyncio

STATION = {"rssi": "-47", "RXRATE": "39M", "idle": "1", "MODE": "11NG", "rx_bytes": "10Kb", "tx_bytes": "5Kb"}


def network(ssid, bssid, up, noise=0, txpower=0, assoc=None, nawds="0"):
    return {"ssid": ssid, "bssid": bssid, "up": up, "noise": noise, "txpower": txpower, "nawds": nawds,
            "networkname": "wifi_ssid", "assoclist": assoc or {}}


OVERVIEW_RADIOS = {"wifinets": [
    {"opmode": "ap", "device": "wifi0", "channel": 6, "band": {"a": False, "b": True, "g": True}, "networks": [
        network("Down", "00:00:00:00:00:00", False),
        network("Home", "80:cc:9c:00:00:01", True, -99, 16, {"AA:BB:CC:DD:EE:01": STATION, "aa:bb:cc:dd:ee:02": {**STATION, "rssi": -64, "RXRATE": "6M"}}),
        network("Config", "00:00:00:00:00:00", True, -99, 16),
    ]},
    {"opmode": "ap", "device": "wifi1", "channel": 44, "band": {"a": True}, "networks": [
        network("Home", "80:cc:9c:00:00:02", True, -94, 16, {"aa:bb:cc:dd:ee:03": {**STATION, "rssi": -62, "RXRATE": "1.2G", "MODE": "11AXA"}}),
    ]},
    {"opmode": "mon", "device": "wifi2", "band": {"g": True, "b": True}, "networks": [network("scan_2", "00:00:00:00:00:00", False)]},
]}


AP_RADIOS_ONLY = {"wifinets": OVERVIEW_RADIOS["wifinets"][:2]}


async def test_memory_is_parsed_into_kilobytes_and_used_percentage():
    result = parse_memory({"memtotal": 1000, "memfree": 400, "memcached": 100, "membuffers": 50, "uptime": 1})
    assert result == {"total_kb": 1000, "free_kb": 400, "available_kb": 550, "used_percent": 45.0}


@pytest.mark.parametrize("value", [None, [], {}, {"memtotal": 0, "memfree": 1}, {"memtotal": "x", "memfree": 1}, {"memtotal": 10}])
async def test_invalid_memory_is_unknown(value):
    assert parse_memory(value) is None


async def test_cpu_uses_the_latest_valid_row():
    assert parse_cpu([[1, 3, 3, 3], [2, 24, 24, 24]]) == 24
    assert parse_cpu([[1, 3, 3, 3], ["bad"], [2, 999, 1, 1]]) == 3
    assert parse_cpu([]) is None
    assert parse_cpu("unexpected") is None


async def test_radios_and_clients_skip_monitor_down_and_zero_bssid_networks():
    radios, clients = parse_radios_and_clients(OVERVIEW_RADIOS)
    assert radios == {
        "2.4GHz": {"device": "wifi0", "channel": 6, "noise": -99, "tx_power": 16, "clients": 2},
        "5GHz": {"device": "wifi1", "channel": 44, "noise": -94, "tx_power": 16, "clients": 1},
    }
    assert set(clients) == {"aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02", "aa:bb:cc:dd:ee:03"}
    assert clients["aa:bb:cc:dd:ee:01"]["rssi"] == -47
    assert clients["aa:bb:cc:dd:ee:02"]["rx_rate_mbit"] == 6
    assert clients["aa:bb:cc:dd:ee:03"]["rx_rate_mbit"] == 1200
    assert clients["aa:bb:cc:dd:ee:03"]["band"] == "5GHz"


@pytest.mark.parametrize("value", [None, {}, {"wifinets": "x"}, {"wifinets": [None, 5, {"opmode": "ap"}]}])
async def test_unexpected_shapes_never_raise(value):
    assert parse_radios_and_clients(value) == ({}, {})


async def test_state_read_collects_memory_and_cpu_before_uptime():
    client = make_client(
        [response(STATUS), response("[[1, 3, 3, 3], [2, 24, 24, 24]]"),
         response({"uptime": 123, "memtotal": 1000, "memfree": 400, "memcached": 100, "membuffers": 50})],
        [login_response()])
    state = await client.async_get_state()
    assert state.uptime_seconds == 123
    assert client.metrics["cpu"] == 24
    assert client.metrics["memory"]["used_percent"] == 45.0
    paths = [call.args[0].path for call in client._session.get.call_args_list]
    assert paths[1].endswith("/status/realtime/load_status")
    assert paths[2].endswith("/status/overview")


async def test_cpu_failure_leaves_state_and_uptime_available():
    client = make_client([response(STATUS), response(status=500), response({"uptime": 123})], [login_response()])
    state = await client.async_get_state()
    assert state.mac_address == "00:11:22:33:44:55"
    assert state.uptime_seconds == 123
    assert client.metrics["cpu"] is None


async def test_cpu_read_does_not_swallow_session_expiry():
    client = make_client([response(status=302, headers={"Location": "/cgi-bin/luci"})])
    client._logged_in, client._stok = True, STOK
    with pytest.raises(_SessionExpired):
        await client._read_cpu()


async def test_client_read_collects_radio_and_client_metrics():
    client = make_client([response(AP_RADIOS_ONLY), response({"info": []})])
    client._logged_in, client._stok = True, STOK
    clients = await client.async_get_wireless_clients([])
    assert len(clients) == 3
    assert client.metrics["radios"]["2.4GHz"]["clients"] == 2
    assert client.metrics["radios"]["5GHz"]["channel"] == 44
    assert client.metrics["clients"]["aa:bb:cc:dd:ee:01"]["rssi"] == -47


async def test_metric_failure_never_breaks_the_client_list(monkeypatch):
    monkeypatch.setattr(client_wax214, "parse_radios_and_clients", Mock(side_effect=RuntimeError("boom")))
    client = make_client([response(AP_RADIOS_ONLY), response({"info": []})])
    client._logged_in, client._stok = True, STOK
    assert len(await client.async_get_wireless_clients([])) == 3
    assert client.metrics["radios"] == {} and client.metrics["clients"] == {}


def coordinator_with(metrics, wireless_clients=()):
    coordinator = Mock(client=SimpleNamespace(metrics=metrics, supports_metrics=True, supports_firmware=False, interface_statistic_interfaces=()))
    coordinator.get_mac.return_value = "00:11:22:33:44:55"
    coordinator.get_device_name.return_value = "Office"
    coordinator.get_wireless_clients.return_value = list(wireless_clients)
    coordinator.get_stats.return_value = None
    return coordinator


def sensors_by_name(coordinator):
    sensors = _metric_sensors(coordinator, SimpleNamespace(entry_id="ap"))
    return {sensor.name.removeprefix("Office "): sensor for sensor in sensors}


async def test_diagnostic_sensors_report_cached_metrics():
    radios, clients = parse_radios_and_clients(OVERVIEW_RADIOS)
    metrics = {"memory": parse_memory({"memtotal": 1000, "memfree": 400, "memcached": 100, "membuffers": 50}),
               "cpu": 24, "radios": radios, "clients": clients}
    sensors = sensors_by_name(coordinator_with(metrics))
    assert len(sensors) == 12
    assert len({sensor.unique_id for sensor in sensors.values()}) == 12
    assert sensors["Memory free"].native_value == 400
    assert sensors["Memory used"].native_value == 45.0
    assert sensors["CPU load"].native_value == 24
    assert sensors["2.4GHz channel"].native_value == 6
    assert sensors["5GHz noise"].native_value == -94
    assert sensors["5GHz noise"].device_class == SensorDeviceClass.SIGNAL_STRENGTH
    assert sensors["2.4GHz clients"].native_value == 2
    assert all(sensor.entity_category == "diagnostic" for sensor in sensors.values())


async def test_diagnostic_sensors_are_unknown_without_data():
    for metrics in ({}, {"memory": None, "cpu": None, "radios": {}, "clients": {}}, None):
        sensors = sensors_by_name(coordinator_with(metrics))
        assert all(sensor.native_value is None for sensor in sensors.values())


async def test_client_signal_sensor_summarises_and_keeps_details_out_of_the_recorder():
    _, clients = parse_radios_and_clients(OVERVIEW_RADIOS)
    names = [SimpleNamespace(mac_address="aa:bb:cc:dd:ee:02", hostname="Phone")]
    sensor = NetgearClientSignalSensor(coordinator_with({"clients": clients}, names), SimpleNamespace(entry_id="ap"), "Client signal")
    assert sensor.native_value == round((-47 - 64 - 62) / 3)
    attributes = sensor.extra_state_attributes
    assert attributes["weakest_dbm"] == -64
    assert attributes["weakest_client"] == "Phone"
    assert attributes["clients"]["aa:bb:cc:dd:ee:02"]["hostname"] == "Phone"
    assert "clients" in NetgearClientSignalSensor._unrecorded_attributes


async def test_metric_sensors_are_created_only_for_clients_that_support_them():
    async def created(supports):
        coordinator = coordinator_with({})
        coordinator.client.supports_metrics = supports
        hass = SimpleNamespace(data={DOMAIN: {"ap": coordinator}})
        added = []
        await sensor_platform.async_setup_entry(hass, SimpleNamespace(entry_id="ap"), added.extend)
        return [item for item in added if isinstance(item, NetgearMetricSensor | NetgearClientSignalSensor)]

    assert len(await created(True)) == 12
    assert await created(False) == []
