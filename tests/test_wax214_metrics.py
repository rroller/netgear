"""Read-only WAX214 diagnostics: memory, CPU, traffic, per-SSID, per-radio and per-client metrics."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from custom_components.netgear_wax import client_wax214, sensor as sensor_platform
from custom_components.netgear_wax.client_wax220 import _SessionExpired
from custom_components.netgear_wax.const import DOMAIN
from custom_components.netgear_wax.sensor import (
    NetgearClientSignalSensor,
    NetgearMetricSensor,
    _metric_sensors,
)
from custom_components.netgear_wax.wax_metrics import (
    advance_counter,
    parse_bandwidth,
    parse_bytes,
    parse_cpu,
    parse_memory,
    parse_networks,
    parse_radios_and_clients,
    valid_interface,
)
from tests.test_wax214 import STATUS, STOK, login_response, make_client, response

pytestmark = pytest.mark.asyncio

STATION = {
    "rssi": "-47",
    "RXRATE": "39M",
    "idle": "1",
    "MODE": "11NG",
    "rx_bytes": "10Kb",
    "tx_bytes": "5Kb",
}


def network(
    ssid,
    bssid,
    up,
    noise=0,
    txpower=0,
    assoc=None,
    nawds="0",
    slot="wifi_ssid",
    ifname="ath0",
):
    return {
        "ssid": ssid,
        "bssid": bssid,
        "up": up,
        "noise": noise,
        "txpower": txpower,
        "nawds": nawds,
        "networkname": slot,
        "ifname": ifname,
        "assoclist": assoc or {},
    }


OVERVIEW_RADIOS = {
    "wifinets": [
        {
            "opmode": "ap",
            "device": "wifi0",
            "channel": 6,
            "htmode": "HT20",
            "hwmode": "11ng",
            "band": {"a": False, "b": True, "g": True},
            "networks": [
                network("Down", "00:00:00:00:00:00", False, slot="wifi0_ssid_1"),
                network(
                    "Home",
                    "80:cc:9c:00:00:01",
                    True,
                    -99,
                    16,
                    {
                        "AA:BB:CC:DD:EE:01": STATION,
                        "aa:bb:cc:dd:ee:02": {**STATION, "rssi": -64, "RXRATE": "6M"},
                    },
                    slot="wifi0_ssid_2",
                    ifname="ath01",
                ),
                network(
                    "Config",
                    "00:00:00:00:00:00",
                    True,
                    -99,
                    16,
                    slot="wifi0_mgmt",
                    ifname="mgmt0",
                ),
            ],
        },
        {
            "opmode": "ap",
            "device": "wifi1",
            "channel": 44,
            "htmode": "HT80",
            "hwmode": "11axa",
            "band": {"a": True},
            "networks": [
                network(
                    "Home5",
                    "80:cc:9c:00:00:02",
                    True,
                    -94,
                    16,
                    {
                        "aa:bb:cc:dd:ee:03": {
                            **STATION,
                            "rssi": -62,
                            "RXRATE": "1.2G",
                            "MODE": "11AXA",
                        }
                    },
                    slot="wifi1_ssid_1",
                    ifname="ath1",
                ),
            ],
        },
        {
            "opmode": "mon",
            "device": "wifi2",
            "band": {"g": True, "b": True},
            "networks": [
                network(
                    "scan_2",
                    "00:00:00:00:00:00",
                    False,
                    slot="wifi2_scan",
                    ifname="scan_2",
                )
            ],
        },
    ]
}


AP_RADIOS_ONLY = {"wifinets": OVERVIEW_RADIOS["wifinets"][:2]}
TRAFFIC_ROW = "[[1700000000, 100, 5, 200, 6]]"


async def test_memory_is_parsed_into_kilobytes_and_used_percentage():
    result = parse_memory(
        {
            "memtotal": 1000,
            "memfree": 400,
            "memcached": 100,
            "membuffers": 50,
            "uptime": 1,
        }
    )
    assert result == {
        "total_kb": 1000,
        "free_kb": 400,
        "available_kb": 550,
        "used_percent": 45.0,
    }


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        {"memtotal": 0, "memfree": 1},
        {"memtotal": "x", "memfree": 1},
        {"memtotal": 10},
    ],
)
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
        "2.4GHz": {
            "device": "wifi0",
            "channel": 6,
            "noise": -99,
            "tx_power": 16,
            "clients": 2,
            "bandwidth_mhz": 20,
            "wifi_mode": "11ng",
        },
        "5GHz": {
            "device": "wifi1",
            "channel": 44,
            "noise": -94,
            "tx_power": 16,
            "clients": 1,
            "bandwidth_mhz": 80,
            "wifi_mode": "11axa",
        },
    }
    assert set(clients) == {
        "aa:bb:cc:dd:ee:01",
        "aa:bb:cc:dd:ee:02",
        "aa:bb:cc:dd:ee:03",
    }
    assert clients["aa:bb:cc:dd:ee:01"]["rssi"] == -47
    assert clients["aa:bb:cc:dd:ee:01"]["rx_bytes"] == 10 * 1024
    assert clients["aa:bb:cc:dd:ee:01"]["tx_bytes"] == 5 * 1024
    assert clients["aa:bb:cc:dd:ee:02"]["rx_rate_mbit"] == 6
    assert clients["aa:bb:cc:dd:ee:03"]["rx_rate_mbit"] == 1200
    assert clients["aa:bb:cc:dd:ee:03"]["band"] == "5GHz"


@pytest.mark.parametrize(
    "value", [None, {}, {"wifinets": "x"}, {"wifinets": [None, 5, {"opmode": "ap"}]}]
)
async def test_unexpected_shapes_never_raise(value):
    assert parse_radios_and_clients(value) == ({}, {})
    assert parse_networks(value) == {}


@pytest.mark.parametrize(
    "value,expected",
    [
        ("216671Kb", 216671 * 1024),
        ("10Kb", 10240),
        ("1.5Mb", 1572864),
        ("2Gb", 2 * 1024**3),
        ("12", 12),
        (512, 512),
        ("", None),
        ("x", None),
        (None, None),
        (True, None),
    ],
)
async def test_the_aps_kb_strings_become_bytes(value, expected):
    assert parse_bytes(value) == expected


async def test_32_bit_counters_are_unwrapped_and_restarts_are_not_mistaken_for_wraps():
    assert advance_counter(None, 100) == (100, 100)
    assert advance_counter((100, 100), 250) == (250, 250)
    assert advance_counter((4294967000, 5000), 100) == (100, 5000 + 396)
    assert advance_counter((4294967000, 5000), 100, reset=True) == (100, 5100)


async def test_bandwidth_rows_use_the_latest_valid_row():
    assert parse_bandwidth([[1, 10, 2, 20, 3], [2, 11, 2, 22, 3]]) == {
        "rx": 11,
        "tx": 22,
    }
    assert parse_bandwidth([[1, 10, 2, 20, 3], ["bad"]]) == {"rx": 10, "tx": 20}
    assert parse_bandwidth([[1, -5, 2, 20, 3]]) is None
    assert parse_bandwidth([]) is None
    assert parse_bandwidth("x") is None


@pytest.mark.parametrize(
    "name,ok",
    [
        ("eth0", True),
        ("ath01", True),
        ("br-lan", True),
        ("a/../b", False),
        ("", False),
        ("x" * 17, False),
        (None, False),
        ("ath0?x=1", False),
    ],
)
async def test_interface_names_are_checked_before_use_in_a_url(name, ok):
    assert valid_interface(name) is ok


async def test_networks_list_only_active_ssids_with_a_slot_and_a_safe_interface():
    assert parse_networks(OVERVIEW_RADIOS) == {
        "wifi0_ssid_2": {
            "ssid": "Home",
            "band": "2.4GHz",
            "ifname": "ath01",
            "clients": 2,
        },
        "wifi1_ssid_1": {
            "ssid": "Home5",
            "band": "5GHz",
            "ifname": "ath1",
            "clients": 1,
        },
    }
    unsafe = {
        "wifinets": [
            {
                "opmode": "ap",
                "device": "wifi0",
                "band": {"g": True},
                "networks": [
                    network(
                        "Bad",
                        "80:cc:9c:00:00:09",
                        True,
                        slot="wifi0_ssid_9",
                        ifname="a/../b",
                    )
                ],
            }
        ]
    }
    assert parse_networks(unsafe) == {}


async def test_state_read_collects_memory_cpu_and_traffic_before_uptime():
    client = make_client(
        [
            response(STATUS),
            response("[[1, 3, 3, 3], [2, 24, 24, 24]]"),
            response(TRAFFIC_ROW),
            response(
                {
                    "uptime": 123,
                    "memtotal": 1000,
                    "memfree": 400,
                    "memcached": 100,
                    "membuffers": 50,
                }
            ),
        ],
        [login_response()],
    )
    state = await client.async_get_state()
    assert state.uptime_seconds == 123
    assert client.metrics["cpu"] == 24
    assert client.metrics["memory"]["used_percent"] == 45.0
    assert client.metrics["traffic"] == {"eth0": {"rx": 100, "tx": 200}}
    paths = [call.args[0].path for call in client._session.get.call_args_list]
    assert paths[1].endswith("/status/realtime/load_status")
    assert paths[2].endswith("/status/realtime/bandwidth_status/eth0")
    assert paths[3].endswith("/status/overview")


async def test_cpu_failure_leaves_state_and_uptime_available():
    client = make_client(
        [
            response(STATUS),
            response(status=500),
            response("[]"),
            response({"uptime": 123}),
        ],
        [login_response()],
    )
    state = await client.async_get_state()
    assert state.mac_address == "00:11:22:33:44:55"
    assert state.uptime_seconds == 123
    assert client.metrics["cpu"] is None


async def test_traffic_failure_leaves_state_and_uptime_available():
    client = make_client(
        [
            response(STATUS),
            response("[[1, 3, 3, 3]]"),
            response(status=500),
            response({"uptime": 123}),
        ],
        [login_response()],
    )
    state = await client.async_get_state()
    assert state.uptime_seconds == 123
    assert client.metrics["traffic"] == {}


async def test_cpu_read_does_not_swallow_session_expiry():
    client = make_client([response(status=302, headers={"Location": "/cgi-bin/luci"})])
    client._logged_in, client._stok = True, STOK
    with pytest.raises(_SessionExpired):
        await client._read_cpu()


async def test_traffic_is_read_for_the_wired_port_and_each_active_ssid_interface():
    client = make_client(
        [
            response("[[1, 10, 1, 20, 1]]"),
            response("[[1, 30, 1, 40, 1]]"),
            response("[[1, 50, 1, 60, 1]]"),
        ]
    )
    client._logged_in, client._stok = True, STOK
    client.metrics["networks"] = parse_networks(OVERVIEW_RADIOS)
    await client._read_traffic()
    paths = [
        call.args[0].path.rsplit("/", 1)[1]
        for call in client._session.get.call_args_list
    ]
    assert paths == ["eth0", "ath01", "ath1"]
    assert client._traffic_raw == {
        "eth0": {"rx": 10, "tx": 20},
        "ath01": {"rx": 30, "tx": 40},
        "ath1": {"rx": 50, "tx": 60},
    }


async def test_unsafe_interface_names_are_never_requested():
    client = make_client([response("[[1, 10, 1, 20, 1]]")])
    client._logged_in, client._stok = True, STOK
    client.metrics["networks"] = {
        "slot": {"ssid": "x", "band": "5GHz", "ifname": "bad/name", "clients": 0}
    }
    await client._read_traffic()
    assert client._session.get.call_count == 1
    assert client._traffic_raw == {"eth0": {"rx": 10, "tx": 20}}


async def test_traffic_totals_handle_wraps_and_ap_restarts():
    client = make_client()
    client._traffic_raw = {"eth0": {"rx": 4294967000, "tx": 10}}
    client._apply_traffic(1000)
    assert client.metrics["traffic"]["eth0"] == {"rx": 4294967000, "tx": 10}
    client._traffic_raw = {
        "eth0": {"rx": 100, "tx": 20}
    }  # rx wrapped past 2**32, uptime kept growing
    client._apply_traffic(1060)
    assert client.metrics["traffic"]["eth0"] == {"rx": 4294967000 + 396, "tx": 20}
    client._traffic_raw = {
        "eth0": {"rx": 50, "tx": 5}
    }  # the AP restarted: uptime went backwards
    client._apply_traffic(30)
    assert client.metrics["traffic"]["eth0"] == {"rx": 4294967000 + 396 + 50, "tx": 25}
    client._traffic_raw = {}  # a failed read keeps no stale value
    client._apply_traffic(90)
    assert client.metrics["traffic"] == {}


async def test_client_read_collects_radio_network_and_client_metrics():
    client = make_client([response(OVERVIEW_RADIOS), response({"info": []})])
    client._logged_in, client._stok = True, STOK
    clients = await client.async_get_wireless_clients([])
    assert len(clients) == 3
    assert client.metrics["radios"]["2.4GHz"]["clients"] == 2
    assert client.metrics["radios"]["5GHz"]["channel"] == 44
    assert client.metrics["clients"]["aa:bb:cc:dd:ee:01"]["rssi"] == -47
    assert set(client.metrics["networks"]) == {"wifi0_ssid_2", "wifi1_ssid_1"}


async def test_metric_failure_never_breaks_the_client_list(monkeypatch):
    monkeypatch.setattr(
        client_wax214,
        "parse_radios_and_clients",
        Mock(side_effect=RuntimeError("boom")),
    )
    client = make_client([response(AP_RADIOS_ONLY), response({"info": []})])
    client._logged_in, client._stok = True, STOK
    assert len(await client.async_get_wireless_clients([])) == 3
    assert (
        client.metrics["radios"] == {}
        and client.metrics["clients"] == {}
        and client.metrics["networks"] == {}
    )


def coordinator_with(metrics, wireless_clients=()):
    coordinator = Mock(
        client=SimpleNamespace(
            metrics=metrics,
            supports_metrics=True,
            supports_firmware=False,
            interface_statistic_interfaces=(),
        )
    )
    coordinator.get_mac.return_value = "00:11:22:33:44:55"
    coordinator.get_device_name.return_value = "Office"
    coordinator.get_wireless_clients.return_value = list(wireless_clients)
    coordinator.get_stats.return_value = None
    return coordinator


def sensors_by_name(coordinator):
    sensors = _metric_sensors(coordinator, SimpleNamespace(entry_id="ap"))
    return {sensor.name.removeprefix("Office "): sensor for sensor in sensors}


def full_metrics():
    radios, clients = parse_radios_and_clients(OVERVIEW_RADIOS)
    return {
        "memory": parse_memory(
            {"memtotal": 1000, "memfree": 400, "memcached": 100, "membuffers": 50}
        ),
        "cpu": 24,
        "radios": radios,
        "clients": clients,
        "networks": parse_networks(OVERVIEW_RADIOS),
        "traffic": {
            "eth0": {"rx": 1000, "tx": 2000},
            "ath01": {"rx": 30, "tx": 40},
            "ath1": {"rx": 50, "tx": 60},
        },
    }


async def test_diagnostic_sensors_report_cached_metrics():
    metrics = full_metrics()
    del metrics["networks"]  # per-SSID sensors are covered separately
    sensors = sensors_by_name(coordinator_with(metrics))
    assert len(sensors) == 18
    assert len({sensor.unique_id for sensor in sensors.values()}) == 18
    assert sensors["Memory free"].native_value == 400
    assert sensors["Memory used"].native_value == 45.0
    assert sensors["CPU load"].native_value == 24
    assert sensors["2.4GHz channel"].native_value == 6
    assert sensors["5GHz noise"].native_value == -94
    assert sensors["5GHz noise"].device_class == SensorDeviceClass.SIGNAL_STRENGTH
    assert sensors["2.4GHz clients"].native_value == 2
    assert sensors["2.4GHz bandwidth"].native_value == 20
    assert sensors["5GHz bandwidth"].native_value == 80
    assert sensors["5GHz wifi mode"].native_value == "11axa"
    assert sensors["LAN received"].native_value == 1000
    assert sensors["LAN sent"].native_value == 2000
    assert sensors["LAN received"].device_class == SensorDeviceClass.DATA_SIZE
    assert sensors["LAN received"].state_class == SensorStateClass.TOTAL_INCREASING
    assert all(sensor.entity_category == "diagnostic" for sensor in sensors.values())


async def test_per_ssid_sensors_report_clients_and_traffic_with_stable_ids():
    sensors = sensors_by_name(coordinator_with(full_metrics()))
    assert len(sensors) == 24
    assert sensors["Home 2.4GHz clients"].native_value == 2
    assert sensors["Home 2.4GHz received"].native_value == 30
    assert sensors["Home 2.4GHz sent"].native_value == 40
    assert sensors["Home5 5GHz clients"].native_value == 1
    assert sensors["Home5 5GHz received"].native_value == 50
    ids = {name: sensor.unique_id for name, sensor in sensors.items()}
    assert ids["Home 2.4GHz clients"].endswith("_wifi0_ssid_2_clients")
    renamed = full_metrics()
    renamed["networks"]["wifi0_ssid_2"]["ssid"] = "Renamed"
    after = sensors_by_name(coordinator_with(renamed))
    assert after["Renamed 2.4GHz clients"].unique_id == ids["Home 2.4GHz clients"]


async def test_diagnostic_sensors_are_unknown_without_data():
    for metrics in (
        {},
        {
            "memory": None,
            "cpu": None,
            "radios": {},
            "clients": {},
            "networks": {},
            "traffic": {},
        },
        None,
    ):
        sensors = sensors_by_name(coordinator_with(metrics))
        assert all(sensor.native_value is None for sensor in sensors.values())


async def test_client_signal_sensor_summarises_and_keeps_details_out_of_the_recorder():
    _, clients = parse_radios_and_clients(OVERVIEW_RADIOS)
    names = [SimpleNamespace(mac_address="aa:bb:cc:dd:ee:02", hostname="Phone")]
    sensor = NetgearClientSignalSensor(
        coordinator_with({"clients": clients}, names),
        SimpleNamespace(entry_id="ap"),
        "Client signal",
    )
    assert sensor.native_value == round((-47 - 64 - 62) / 3)
    attributes = sensor.extra_state_attributes
    assert attributes["weakest_dbm"] == -64
    assert attributes["weakest_client"] == "Phone"
    assert attributes["clients"]["aa:bb:cc:dd:ee:02"]["hostname"] == "Phone"
    assert attributes["clients"]["aa:bb:cc:dd:ee:02"]["rx_bytes"] == 10 * 1024
    assert "clients" in NetgearClientSignalSensor._unrecorded_attributes


async def test_metric_sensors_are_created_only_for_clients_that_support_them():
    async def created(supports):
        coordinator = coordinator_with({})
        coordinator.client.supports_metrics = supports
        hass = SimpleNamespace(data={DOMAIN: {"ap": coordinator}})
        added = []
        await sensor_platform.async_setup_entry(
            hass, SimpleNamespace(entry_id="ap"), added.extend
        )
        return [
            item
            for item in added
            if isinstance(item, NetgearMetricSensor | NetgearClientSignalSensor)
        ]

    assert len(await created(True)) == 18
    assert await created(False) == []


async def test_optional_timeouts_do_not_consume_the_status_budget(monkeypatch):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    monkeypatch.setattr(client_wax214, "METRICS_TIMEOUT", 0.04)
    monkeypatch.setattr(client_wax214, "METRIC_REQUEST_TIMEOUT", 0.01)
    client = make_client()
    client._logged_in, client._stok = True, STOK
    client.metrics["networks"] = {f"slot{i}": {"ifname": f"ath{i}"} for i in range(8)}
    calls = []

    async def request(path):
        calls.append(path)
        if "/realtime/" in path:
            await asyncio.sleep(1)
        if "status=2" in path:
            return json.dumps({"uptime": 100})
        return STATUS

    client._request = AsyncMock(side_effect=request)
    async with asyncio.timeout(0.2):
        state = await client.async_get_state()
    assert state.mac_address == "00:11:22:33:44:55"
    assert state.uptime_seconds == 100
    assert client.metrics["cpu"] is None
    assert client.metrics["traffic"] == {}
    assert sum("/realtime/" in path for path in calls) < 9


async def test_reboot_reset_survives_failed_reads_for_individual_interfaces():
    client = make_client()
    client._traffic_raw = {name: {"rx": 5000, "tx": 9000} for name in ("eth0", "ath0")}
    client._apply_traffic(1000)
    client._traffic_raw = {"eth0": {"rx": 50, "tx": 70}}
    client._apply_traffic(10)
    assert client.metrics["traffic"]["eth0"] == {"rx": 5050, "tx": 9070}
    client._traffic_raw = {}
    client._apply_traffic(40)
    client._traffic_raw = {"ath0": {"rx": 100, "tx": 200}}
    client._apply_traffic(70)
    assert client.metrics["traffic"]["ath0"] == {"rx": 5100, "tx": 9200}


async def test_multiple_wraps_are_counted_from_intermediate_samples():
    import json

    modulus = 2**32
    # 800 Mbit/s for 120 seconds: two wraps, each safely observed in history.
    rows = [
        [
            stamp,
            (100 + stamp * 100_000_000) % modulus,
            1,
            (200 + stamp * 80_000_000) % modulus,
            1,
        ]
        for stamp in range(121)
    ]
    client = make_client(
        [response(json.dumps(rows[:61])), response(json.dumps(rows[50:]))]
    )
    client._logged_in, client._stok = True, STOK
    await client._read_traffic()
    client._apply_traffic(1000)
    assert client.metrics["traffic"]["eth0"] == {
        "rx": 6_000_000_100,
        "tx": 4_800_000_200,
    }
    await client._read_traffic()
    client._apply_traffic(1060)
    assert client.metrics["traffic"]["eth0"] == {
        "rx": 12_000_000_100,
        "tx": 9_600_000_200,
    }
    # Repeated history must not count any sample twice or publish stale values.
    client._apply_traffic(1060)
    assert client.metrics["traffic"] == {}


async def test_unrecoverable_history_gap_is_unknown_and_does_not_invent_wraps():
    import json

    client = make_client(
        [
            response("[[1, 1000, 1, 2000, 1]]"),
            response("[[100, 10, 1, 20, 1], [101, 50, 1, 70, 1]]"),
            response("[[101, 50, 1, 70, 1], [102, 80, 1, 90, 1]]"),
        ]
    )
    client._logged_in, client._stok = True, STOK
    await client._read_traffic()
    client._apply_traffic(1000)
    await client._read_traffic()
    client._apply_traffic(1100)
    assert client.metrics["traffic"] == {}
    await client._read_traffic()
    client._apply_traffic(1101)
    assert client.metrics["traffic"]["eth0"] == {"rx": 1070, "tx": 2070}


async def test_reboot_clears_old_timestamps_even_when_first_read_fails():
    client = make_client(
        [
            response("[[1000, 5000, 1, 5000, 1]]"),
            response(status=500),
            response("[[1, 100, 1, 100, 1], [2, 200, 1, 200, 1]]"),
        ]
    )
    client._logged_in, client._stok = True, STOK
    await client._read_traffic()
    client._apply_traffic(1000)
    await client._read_traffic()
    client._apply_traffic(10)
    await client._read_traffic()
    client._apply_traffic(70)
    assert client.metrics["traffic"]["eth0"] == {"rx": 5200, "tx": 5200}
