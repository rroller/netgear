"""The real EAX15 client against a simulated extender: login rules, timeouts, writes, apply delay, restart."""

from unittest.mock import patch

import aiohttp
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestServer

from custom_components.netgear_wax.client import NetgearAuthenticationError
from custom_components.netgear_wax.client_eax15 import NetgearEax15Client
from custom_components.netgear_wax.client_wax220 import NetgearSessionBusyError
from tests.fake_eax15 import FakeEax15

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def sim():
    fake = FakeEax15()
    server = TestServer(fake.app)
    await server.start_server()
    fake.server = server
    fake.sessions = []
    yield fake
    for session in fake.sessions:
        await session.close()
    await server.close()


def client_for(sim, password=None):
    session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    sim.sessions.append(session)
    return NetgearEax15Client(
        "admin", password or sim.password, "127.0.0.1", sim.server.port, session
    )


def sleep_advancing(sim):
    async def sleep(seconds):
        sim.now += seconds

    return patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", sleep)


async def test_state_and_clients_from_a_logged_in_session(sim):
    client = client_for(sim)
    state = await client.async_get_state()
    assert (state.model, state.firmware_version, state.mac_address) == (
        "EAX15",
        "V1.0.3.36",
        "00:11:22:33:44:04",
    )
    clients = {c.mac_address: c for c in await client.async_get_wireless_clients([])}
    assert (
        clients["aa:bb:cc:00:00:01"].ssid == "Office-home"
        and clients["aa:bb:cc:00:00:02"].radio == "wifi1"
    )
    assert client.metrics["radios"]["5GHz"]["uplink_rate"] == 204.2
    assert sim.logins == 1


async def test_wrong_password_is_an_authentication_error(sim):
    with pytest.raises(NetgearAuthenticationError):
        await client_for(sim, "wrong").async_get_state()


async def test_a_second_administrator_is_reported_not_evicted(sim):
    first = client_for(sim)
    await first.async_login()
    with pytest.raises(NetgearSessionBusyError):
        await client_for(sim).async_login()
    assert sim.session is not None and sim.logins == 1  # the first session survived


async def test_an_idle_timeout_is_recovered_with_one_new_login(sim):
    client = client_for(sim)
    await client.async_get_state()
    sim.now += sim.idle_timeout + 1
    await client.async_get_wireless_clients([])
    assert sim.logins == 2


async def test_logout_frees_the_single_session(sim):
    first = client_for(sim)
    await first.async_login()
    await first.async_logout()
    await client_for(sim).async_login()
    assert sim.logins == 2


@pytest.mark.parametrize("on", [False, True])
async def test_led_command_reaches_the_extender_and_stays_assumed(sim, on):
    client = client_for(sim)
    await client.async_set_led("status", on)
    assert sim.led_on is on and sim.leds_posted[-1]["hid_led_on"] == (
        "1" if on else "0"
    )
    assert client.leds == {"status": on} and client.leds_assumed is True


async def test_a_reported_led_state_is_used_when_the_extender_has_one(sim):
    sim.reports_led = True
    client = client_for(sim)
    await client.async_set_led("status", False)
    assert client.leds == {"status": False} and client.leds_assumed is False


async def test_guest_network_on_then_off_through_the_real_form(sim):
    client = client_for(sim)
    with sleep_advancing(sim):
        await client.async_set_guest("2.4GHz", True)
        assert sim.guest["24"]["ap"] is True and sim.guest["5g"]["ap"] is False
        assert client.metrics["radios"]["2.4GHz"]["guest_enabled"] is True
        await client.async_set_guest("5GHz", True)
        assert (
            sim.guest["24"]["ap"] is True and sim.guest["5g"]["ap"] is True
        )  # the other band is kept
        await client.async_set_guest("2.4GHz", False)
    assert sim.guest["24"]["ap"] is False and sim.guest["5g"]["ap"] is True
    # Names and passphrases are re-sent unchanged.
    assert (
        sim.guest["24"]["ssid"] == "Guest_EXT"
        and sim.guest["24"]["password"] == "guest-pass-24"
    )
    assert len(sim.guest_posts) == 3 and all(
        len(post) in (77, 78) for post in sim.guest_posts
    )


async def test_guest_change_waits_for_the_extender_to_apply_it(sim):
    sim.apply_wait = 20
    client = client_for(sim)
    waited = []

    async def sleep(seconds):
        waited.append(seconds)
        sim.now += seconds

    with patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", sleep):
        await client.async_set_guest("5GHz", True)
    assert waited[0] == 20 and sim.guest["5g"]["ap"] is True


async def test_an_open_guest_network_is_never_switched_on(sim):
    sim.guest["24"]["sec"] = "1"
    with sleep_advancing(sim), pytest.raises(ValueError, match="without WPA2/WPA3"):
        await client_for(sim).async_set_guest("2.4GHz", True)
    assert sim.guest_posts == []


async def test_guest_already_in_the_requested_state_writes_nothing(sim):
    with sleep_advancing(sim):
        await client_for(sim).async_set_guest("2.4GHz", False)
    assert sim.guest_posts == []


async def test_reboot_drops_the_session_and_the_client_recovers_afterwards(sim):
    client = client_for(sim)
    await client.async_get_state()
    await client.async_reboot()
    assert sim.reboots == 1 and not client._logged_in
    with pytest.raises((aiohttp.ClientError, ValueError)):
        await client.async_get_state()  # still restarting
    sim.now += sim.reboot_seconds + 1
    assert (await client.async_get_state()).firmware_version == "V1.0.3.36"
    assert sim.reboots == 1  # never replayed


async def test_the_simulator_refuses_a_malformed_guest_form(sim):
    """The simulator is only useful if it is strict: an incomplete save is rejected like the real page's would be."""
    client = client_for(sim)
    await client.async_login()
    request = await client._session.post(
        client._base_url.join(
            client._base_url.__class__("/wifi.cgi?/guestNetwork.htm")
        ),
        data={"submit_flag": "guest_network", "wifiAPMode": "1"},
        headers={"Cookie": "; ".join(f"{k}={v}" for k, v in client._cookies.items())},
    )
    assert "incomplete form" in await request.text()


async def test_a_guest_switch_asks_for_a_refresh_after_a_change(sim):
    """Through the real switch entity: the change is made, then the coordinator is asked to refresh."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from custom_components.netgear_wax import switch as switch_platform
    from custom_components.netgear_wax.const import DOMAIN
    import asyncio

    client = client_for(sim)
    await client.async_get_state()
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
    guest = next(
        entity for entity in added if entity.unique_id.endswith("guest_wifi_5GHz")
    )
    guest.async_write_ha_state = Mock()
    with sleep_advancing(sim):
        await guest.async_turn_on()
    assert sim.guest["5g"]["ap"] is True
    coordinator.async_request_refresh.assert_awaited_once()
    guest.async_write_ha_state.assert_called_once()


async def test_guest_name_and_passphrase_change_through_the_real_form(sim):
    client = client_for(sim)
    with sleep_advancing(sim):
        await client.async_get_state()
        await client.async_set_guest_wifi("2.4GHz", "Visitors", "brand-new-pass")
        assert (
            sim.guest["24"]["ssid"] == "Visitors"
            and sim.guest["24"]["password"] == "brand-new-pass"
        )
        assert (
            sim.guest["5g"]["ssid"] == "Guest_5GEXT" and sim.guest["24"]["ap"] is False
        )  # nothing else moved
        before = len(sim.guest_posts)
        await client.async_set_guest_wifi("2.4GHz", "Visitors", "brand-new-pass")
    assert len(sim.guest_posts) == before  # already as requested: no write


async def test_guest_change_needs_something_to_change_and_refuses_main_names(sim):
    client = client_for(sim)
    with sleep_advancing(sim):
        await client.async_get_state()
        with pytest.raises(ValueError, match="Give a new"):
            await client.async_set_guest_wifi("2.4GHz")
        with pytest.raises(ValueError, match="differ"):
            await client.async_set_guest_wifi(
                "2.4GHz", "Office"
            )  # a main network name in the simulator
    assert sim.guest_posts == []


# --- review: a restart is never replayed, and a missing status never confirms "off" -----------------------------------


async def test_a_login_page_in_answer_to_the_restart_post_is_reported_and_the_post_is_not_repeated(
    sim,
):
    client = client_for(sim)
    await client.async_login()
    sim.reboot_login_page = True
    with pytest.raises(ValueError, match="not known whether it restarted"):
        await client.async_reboot()
    assert (
        sim.reboot_posts == 1 and sim.reboots == 0
    )  # one attempt, never replayed after a new login
    assert not client._logged_in


async def test_a_session_that_lapsed_before_the_restart_form_was_read_is_renewed_and_the_restart_posted_once(
    sim,
):
    client = client_for(sim)
    client._logged_in = (
        True  # the client believes it is logged in, the extender does not know it
    )
    await client.async_reboot()
    assert sim.reboot_posts == 1 and sim.reboots == 1 and sim.logins == 1


async def test_a_guest_switch_off_is_not_confirmed_by_a_status_without_radio_information(
    sim,
):
    sim.guest["24"]["ap"] = True
    client = client_for(sim)
    await client.async_get_state()
    sim.status_without_radios = True
    with (
        sleep_advancing(sim),
        pytest.raises(ValueError, match="could not be confirmed"),
    ):
        await client.async_set_guest("2.4GHz", False)
    assert (
        client.metrics["radios"]["2.4GHz"]["guest_enabled"] is None
    )  # unknown, never "off"


async def test_missing_status_fields_are_unknown_not_off(sim):
    client = client_for(sim)
    await client.async_get_state()
    sim.status_without_radios = True
    await client._authenticated_read(client._read_status)
    radio = client.metrics["radios"]["5GHz"]
    assert (
        radio["guest_enabled"] is None
        and radio["broadcasting"] is None
        and radio["uplink_connected"] is None
    )


async def test_both_guest_bands_change_in_one_post_and_one_apply(sim):
    client = client_for(sim)
    with sleep_advancing(sim):
        await client.async_get_state()
        await client.async_set_guest_wifi("both", "OneGuest", "shared-pass-123")
        assert len(sim.guest_posts) == 1  # one request, so the extender applies once
        assert sim.guest["24"]["ssid"] == sim.guest["5g"]["ssid"] == "OneGuest"
        assert (
            sim.guest["24"]["password"]
            == sim.guest["5g"]["password"]
            == "shared-pass-123"
        )
        assert (
            sim.guest["24"]["ap"] is False and sim.guest["5g"]["ap"] is False
        )  # on/off untouched
        await client.async_set_guest_wifi("both", "OneGuest", "shared-pass-123")
    assert len(sim.guest_posts) == 1  # already as requested: nothing written


async def test_both_bands_change_only_what_differs_and_confirm_both(sim):
    sim.guest["5g"]["ssid"] = "OneGuest"  # the 5 GHz band already has the new name
    client = client_for(sim)
    with sleep_advancing(sim):
        await client.async_get_state()
        await client.async_set_guest_wifi("both", "OneGuest")
    assert len(sim.guest_posts) == 1 and sim.guest["24"]["ssid"] == "OneGuest"


async def test_both_bands_are_refused_without_writing_when_one_band_is_open(sim):
    sim.guest["5g"]["sec"] = "1"
    client = client_for(sim)
    with sleep_advancing(sim):
        await client.async_get_state()
        with pytest.raises(ValueError, match="WPA2/WPA3"):
            await client.async_set_guest_wifi("both", "OneGuest", "shared-pass-123")
    assert sim.guest_posts == []
