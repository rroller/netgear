"""Synthetic WAC104 forms and responses matching inspected V1.0.4.21 UI."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest

from custom_components.netgear_wax.client import DeviceState
from custom_components.netgear_wax.client_wac104 import NetgearWac104Client
from custom_components.netgear_wax.wac104_forms import Forms

pytestmark = pytest.mark.asyncio
SID = "session-secret"
RADIO = """<form method="POST" action="setup.cgi?sid=session-secret">
<input type="hidden" name="h_enable_ap" value="enable">
<input type="hidden" name="h_enable_ap_an" value="disable">
<input type="checkbox" name="enable_ap" value="enable_ap">
<input type="checkbox" name="enable_ap_an" value="enable_ap_an">
<input type="text" name="frag" value="2346"><input type="text" name="rts" value="2347">
<input type="hidden" name="h_wsc_config" value="enable"><input type="checkbox" name="wsc_config" value="wsc_config">
<input type="hidden" name="h_wifi_power_percent" value="50">
<select name="wifi_power_percent"><option value="100">100%</option><option value="50">50%</option></select>
<input type="hidden" name="this_file" value="WLG_dualband_adv.htm">
<input type="hidden" name="next_file" value="WLG_dualband_adv.htm">
<input type="hidden" name="todo" value="save"><input type="hidden" name="save_only" value="sss">
<input type="hidden" name="SID" value="session-secret"></form>"""
UPGRADE = '<form action="setup.cgi?sid=session-secret"><input type="hidden" name="SID" value="session-secret"></form>'
OFFER = """<form method="POST" action="setup.cgi?sid=session-secret"><table>
<tr><td languageCode="826">New version</td><td>V1.0.4.22</td></tr></table>
<input type="hidden" name="todo" value="upgrade_img"><input type="hidden" name="this_file" value="VER_fw_found.htm">
<input type="hidden" name="SID" value="session-secret"></form>"""
CHECK = '<form><input type="hidden" name="this_file" value="VER_check.htm"></form>'
STATS = """<table id="SystemStatus"><tr><td languageCode="145">Port</td><td languageCode="643">Status</td>
<td languageCode="644">TX packets</td><td languageCode="645">RX packets</td><td languageCode="646">Collisions</td>
<td languageCode="647">TX B/s</td><td languageCode="648">RX B/s</td><td languageCode="649">Uptime</td></tr>
<tr><td>LAN1</td><td>Up</td><td>1,000</td><td>2000</td><td>0</td><td>12.5</td><td>25</td><td>1h</td></tr>
<tr><td>LAN2</td><td>Down</td><td>0</td></tr>
<tr><td>2.4G WLAN b/g/n</td><td>Up</td><td>30</td><td>40</td><td>0</td><td>5</td><td>6</td><td>1h</td></tr>
<tr><td>5G WLAN ac</td><td>Up</td><td>50</td><td>60</td><td>0</td><td>7</td><td>8</td><td>1h</td></tr></table>"""


def make_client():
    client = NetgearWac104Client("admin", "private-password", "192.0.2.10", 80, Mock())
    client._verify_control_identity = (
        AsyncMock()
    )  # Command-format tests isolate the separate identity guard.
    return client


async def test_radio_read_names_and_state():
    client = make_client()
    client._get = AsyncMock(return_value=RADIO)
    radios = await client.async_get_ssids()
    assert [radio.ssid for radio in radios] == ["2.4 GHz radio", "5 GHz radio"]
    assert [radio.enabled for radio in radios] == [True, False]
    assert [radio.ssid_index for radio in radios] == [100, 101]
    assert [radio.ssid_id for radio in radios] == ["radio:wlan0", "radio:wlan1"]


async def test_radio_write_preserves_other_band_and_form_settings():
    client = make_client()
    client._get = AsyncMock(
        side_effect=[
            RADIO,
            RADIO,
            RADIO.replace(
                'name="h_enable_ap" value="enable"',
                'name="h_enable_ap" value="disable"',
            ),
        ]
    )
    client._request = AsyncMock(
        return_value='<script>location.href="update_setting.htm"</script>'
    )
    radio = (await client.async_get_ssids())[0]
    await client.async_enable_ssid([radio], False)
    client._request.assert_awaited_once()
    call = client._request.call_args
    fields = call.kwargs["data"]
    assert call.args[0] == "/setup.cgi?sid=session-secret"
    assert fields["h_enable_ap"] == "disable"
    assert fields["h_enable_ap_an"] == "disable"
    assert "enable_ap" not in fields
    assert fields["frag"] == "2346"
    assert fields["rts"] == "2347"
    assert fields["wifi_power_percent"] == "50"
    assert fields["h_wifi_power_percent"] == "50"
    assert fields["wsc_config"] == "wsc_config"
    assert fields["SID"] == SID
    assert fields["save_only"] == "0"


async def test_radio_change_is_not_resent_on_timeout():
    client = make_client()
    client._get = AsyncMock(return_value=RADIO)
    radio = (await client.async_get_ssids())[0]
    client._request = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await client.async_enable_ssid([radio], False)
    client._request.assert_awaited_once()


@pytest.mark.parametrize(
    "document",
    [
        RADIO.replace(SID, "@SID#"),
        RADIO.replace(
            "setup.cgi?sid=session-secret", "http://foreign.example/setup.cgi"
        ),
        RADIO.replace(
            'name="h_enable_ap" value="enable"', 'name="h_enable_ap" value="unknown"'
        ),
    ],
)
async def test_invalid_radio_forms_cannot_be_posted(document):
    client = make_client()
    client._get = AsyncMock(return_value=document)
    client._request = AsyncMock()
    with pytest.raises(ValueError):
        await client._radio_form()
    client._request.assert_not_called()


async def test_reboot_command_uses_sid_and_is_sent_once():
    client = make_client()
    client._get = AsyncMock(return_value=UPGRADE)
    client._request = AsyncMock(
        return_value='<script>location.href="reboot_pg.htm"</script>'
    )
    await client.async_reboot()
    fields = client._request.call_args.kwargs["data"]
    assert fields == {"SID": SID, "todo": "reboot", "next_file": "reboot_pg.htm"}
    assert "restore_default" not in fields.values()
    client._request.assert_awaited_once()


@pytest.mark.parametrize("operation", ["reboot", "radio"])
async def test_firmware_install_blocks_other_mutations(operation):
    client = make_client()
    client._get = AsyncMock(return_value=RADIO)
    radio = (await client.async_get_ssids())[0]
    client._firmware_installing = True
    client._request = AsyncMock()
    with pytest.raises(ValueError, match="firmware installation"):
        if operation == "reboot":
            await client.async_reboot()
        else:
            await client.async_enable_ssid([radio], False)
    client._request.assert_not_called()


async def test_firmware_check_reads_offer_and_does_not_install():
    client = make_client()
    client._get = AsyncMock(side_effect=[UPGRADE, "VER_fw_found.htm", OFFER])
    client._request = AsyncMock(return_value=CHECK)
    with patch(
        "custom_components.netgear_wax.client_wac104.asyncio.sleep", new=AsyncMock()
    ):
        await client.check_for_firmware_updates()
    assert client._firmware_available is True
    assert client._firmware_latest == "V1.0.4.22"
    assert client._request.call_args.kwargs.get("data") is None
    assert client._request.call_args.kwargs["params"]["todo"] == "upg_detfw"


async def test_no_update_and_check_errors_are_distinct():
    client = make_client()
    client._get = AsyncMock(return_value=UPGRADE)
    client._request = AsyncMock(return_value="VER_fw_not_found.htm")
    await client.check_for_firmware_updates()
    assert client._firmware_available is False
    client._firmware_available, client._firmware_latest = True, "V1.0.4.22"
    client._request.return_value = "VER_check_error.htm"
    with pytest.raises(ValueError, match="check failed"):
        await client.check_for_firmware_updates()
    assert client._firmware_available is True
    assert client._firmware_latest == "V1.0.4.22"


@pytest.mark.parametrize("status_unavailable", [False, True])
async def test_install_posts_advertised_offer_once_and_verifies_same_device_version(
    status_unavailable,
):
    client = make_client()
    client._get = AsyncMock(
        side_effect=[
            UPGRADE,
            OFFER,
            OFFER,
            "CheckNewFW_upgrade_writing.htm",
            "writing progress",
        ]
    )
    client._request = AsyncMock(side_effect=["VER_fw_found.htm", "downloading"])
    old = DeviceState(mac_address="00:11:22:33:44:55", firmware_version="V1.0.4.21")
    new = DeviceState(mac_address=old.mac_address, firmware_version="V1.0.4.22")
    client.async_get_state = AsyncMock(
        side_effect=[
            old,
            (
                ValueError("AP status is temporarily unavailable")
                if status_unavailable
                else old
            ),
            new,
        ]
    )
    with patch(
        "custom_components.netgear_wax.client_wac104.asyncio.sleep", new=AsyncMock()
    ):
        await client.async_install_firmware("1.0.4.22")
    writes = [call for call in client._request.call_args_list if "data" in call.kwargs]
    assert len(writes) == 1
    assert writes[0].kwargs["data"]["todo"] == "upgrade_img"
    assert writes[0].kwargs["data"]["SID"] == SID
    assert any(
        call.args[0] == "/CheckNewFW_upgrade_writing.htm"
        for call in client._get.call_args_list
    )
    assert client._firmware_available is False
    assert not client.firmware_install_in_progress


async def test_changed_firmware_offer_is_not_installed():
    client = make_client()
    client._get = AsyncMock(return_value=UPGRADE)
    client._request = AsyncMock(return_value=OFFER)
    with pytest.raises(ValueError, match="advertised firmware changed"):
        await client.async_install_firmware("1.0.4.99")
    assert all("data" not in call.kwargs for call in client._request.call_args_list)
    assert not client.firmware_install_in_progress


@pytest.mark.parametrize(
    "page",
    [
        "http://foreign.example/firmware",
        "/setup.cgi?todo=restore_default",
        "unexpected",
    ],
)
async def test_progress_pages_are_allowlisted(page):
    with pytest.raises(ValueError, match="unexpected"):
        NetgearWac104Client._firmware_page(page)


async def test_statistics_are_packets_and_rates_not_byte_totals():
    client = make_client()
    client._get = AsyncMock(return_value=STATS)
    stats = await client._read_statistics()
    assert set(stats) == {"lan", "wlan0", "wlan1"}
    assert stats["lan"].tx_packets == 1000
    assert stats["lan"].rx_packets == 2000
    assert stats["lan"].tx_rate == 12.5
    assert stats["wlan1"].rx_rate == 8
    assert not hasattr(stats["lan"], "bytes_transferred")


async def test_upload_form_is_not_mistaken_for_session_command_form():
    client = make_client()
    document = (
        UPGRADE
        + '<form action="upgrade_flash.cgi"><input type="file" name="mtenFWUpload"><input type="hidden" name="SID" value="upload-token"></form>'
    )
    action, fields = client._session_form(document)
    assert action == "/setup.cgi?sid=session-secret"
    assert fields == {"SID": SID}


async def test_unavailable_new_radio_page_does_not_break_basic_monitoring():
    client = make_client()
    client._get = AsyncMock(return_value="<html>Unsupported advanced page</html>")
    assert await client.async_get_ssids() == []


async def test_control_identity_guard_rejects_changed_device():
    client = make_client()
    client._state = DeviceState(mac_address="00:11:22:33:44:55")
    client.async_get_state = AsyncMock(
        return_value=DeviceState(mac_address="11:22:33:44:55:66")
    )
    with pytest.raises(ValueError, match="different device"):
        await NetgearWac104Client._verify_control_identity(client)


async def test_form_fields_do_not_merge_across_different_forms():
    with pytest.raises(ValueError, match="missing or ambiguous"):
        Forms(
            '<form action="setup.cgi"><input name="SID" value="one"></form><form action="setup.cgi"><input name="todo" value="reboot"></form>'
        ).select({"SID", "todo"})


async def test_cancelled_upgrade_keeps_write_guard_until_confirmation():
    client = make_client()
    client._get = AsyncMock(side_effect=[UPGRADE, OFFER, OFFER])
    client._request = AsyncMock(side_effect=["VER_fw_found.htm", "downloading"])
    client.async_get_state = AsyncMock(
        return_value=DeviceState(
            mac_address="00:11:22:33:44:55", firmware_version="V1.0.4.21"
        )
    )
    with patch(
        "custom_components.netgear_wax.client_wac104.asyncio.sleep",
        new=AsyncMock(side_effect=asyncio.CancelledError),
    ):
        with pytest.raises(asyncio.CancelledError):
            await client.async_install_firmware("1.0.4.22")
    assert client.firmware_install_in_progress
    with pytest.raises(ValueError, match="firmware installation"):
        await client.async_reboot()
    writes = [call for call in client._request.call_args_list if "data" in call.kwargs]
    assert len(writes) == 1
