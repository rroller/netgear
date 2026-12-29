"""Original WAX214: one service call stages every requested Wi-Fi change and applies them with one restart."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.netgear_wax import services
from custom_components.netgear_wax.client_wax214 import NetgearWax214Client
from custom_components.netgear_wax.const import DOMAIN
from custom_components.netgear_wax.wax_pending import Change
from tests.test_wax214 import make_client

pytestmark = pytest.mark.asyncio


def change(option="disabled", value="1", section="wifi1_ssid_2"):
    return Change("wireless", section, option, value)


def client_with(pending_reads):
    """A logged-in client whose AP steps are recorded instead of sent."""
    client = make_client()
    client._logged_in = True
    calls = []
    client._read_pending = AsyncMock(side_effect=list(pending_reads))
    client._discard = AsyncMock(side_effect=lambda: calls.append("discard"))
    client._read_ssid_config = AsyncMock()
    for name in ("name", "password", "hidden", "ssid", "power_scale"):
        setattr(
            client,
            f"_stage_{'ssid_' + name if name in ('name', 'password', 'hidden') else name}",
            AsyncMock(side_effect=lambda *args, _n=name: calls.append((_n, *args))),
        )
    client.async_apply_changes = AsyncMock(return_value={"wifi1_ssid_2"})
    return client, calls


async def test_every_requested_change_is_staged_then_applied_once_with_the_list_that_was_staged():
    staged = [change(), change("ssid", "Guest")]
    client, calls = client_with([[], staged])
    live = await client.async_change_wifi(
        2,
        name="Guest",
        password="a-long-password",
        hidden=True,
        enabled={"0": False, "1": True},
        scale={"wifi0": "1"},
    )
    assert calls == [
        ("name", 2, "Guest"),
        ("password", 2, "a-long-password"),
        ("hidden", 2, True),
        ("ssid", 2, "0", False),
        ("ssid", 2, "1", True),
        ("power_scale", "wifi0", "1"),
    ]
    client.async_apply_changes.assert_awaited_once_with(
        {(item.path, item.value) for item in staged}
    )
    assert live == {"wifi1_ssid_2"}


async def test_nothing_requested_is_an_error_before_any_request():
    client, calls = client_with([])
    with pytest.raises(ValueError, match="nothing to change"):
        await client.async_change_wifi(2)
    client._read_pending.assert_not_awaited()


async def test_new_changes_wait_while_earlier_ones_are_saved_but_not_running():
    client, calls = client_with([[]])
    client.inactive_commit = {
        "services": "dhcp,wireless",
        "expected": {},
        "names": {},
        "hidden": {},
        "scale": {},
    }
    with pytest.raises(ValueError, match="activate_saved_changes"):
        await client.async_change_wifi(2, name="Guest")
    assert calls == [] and client._read_pending.await_count == 0


async def test_changes_the_ap_already_has_apply_nothing():
    client, _ = client_with([[], []])
    assert await client.async_change_wifi(2, name="Same") == set()
    client.async_apply_changes.assert_not_awaited()


async def test_changes_that_home_assistant_did_not_stage_are_never_touched():
    client, calls = client_with([[change()]])
    with pytest.raises(ValueError, match="discard them first"):
        await client.async_change_wifi(2, name="Guest")
    assert calls == [] and client.async_apply_changes.await_count == 0
    client._discard.assert_not_awaited()


async def test_leftovers_of_an_earlier_attempt_of_ours_are_discarded_first():
    leftover = change()
    client, calls = client_with([[leftover], [leftover], [change("ssid", "New")]])
    client._our_changes = {(leftover.path, leftover.value)}
    await client.async_change_wifi(2, name="New")
    assert calls[0] == "discard" and calls[1] == ("name", 2, "New")


async def test_a_refused_change_discards_what_was_staged_and_applies_nothing():
    client, calls = client_with([[], [change()]])
    client._our_changes = {(change().path, change().value)}
    client._stage_ssid_password.side_effect = ValueError(
        "WAX214 did not stage exactly the requested change"
    )
    with pytest.raises(ValueError, match="did not stage"):
        await client.async_change_wifi(2, name="Guest", password="a-long-password")
    assert calls == [("name", 2, "Guest"), "discard"]
    client.async_apply_changes.assert_not_awaited()


async def test_a_failed_discard_does_not_hide_the_original_error():
    client, _ = client_with([[], [change()]])
    client._our_changes = {(change().path, change().value)}
    client._stage_ssid_name.side_effect = ValueError("refused")
    client._discard.side_effect = aiohttp.ClientError("down")
    with pytest.raises(ValueError, match="refused"):
        await client.async_change_wifi(2, name="Guest")


# --- the services ------------------------------------------------------------------------------------------------


def make_hass(client):
    coordinator = SimpleNamespace(
        client=client, _update_lock=asyncio.Lock(), async_request_refresh=AsyncMock()
    )
    hass = SimpleNamespace(data={DOMAIN: {"entry-1": coordinator}})
    registry = Mock()
    device = SimpleNamespace(id="device-1")
    registry.async_get.side_effect = lambda device_id: (
        device if device_id == "device-1" else None
    )
    registry.devices = registry._devices = (
        SimpleNamespace(  # the attribute name differs between HA versions
            get_devices_for_config_entry_id=lambda entry_id: (
                [device] if entry_id == "entry-1" else []
            )
        )
    )
    return hass, coordinator, registry


def call(**data):
    return SimpleNamespace(data={"device_id": ["device-1"], **data})


async def test_set_wifi_maps_the_fields_to_one_client_call_and_refreshes():
    client = SimpleNamespace(supports_wifi_changes=True, async_change_wifi=AsyncMock())
    hass, coordinator, registry = make_hass(client)
    with patch.object(services.dr, "async_get", return_value=registry):
        await services.async_set_wifi(
            hass,
            call(
                profile=3,
                name="Guest",
                password="a-long-password",
                hidden=False,
                enable_2_4ghz=True,
                power_5ghz="half",
            ),
        )
    client.async_change_wifi.assert_awaited_once_with(
        3, "Guest", "a-long-password", False, {"0": True}, {"wifi1": "1"}
    )
    coordinator.async_request_refresh.assert_awaited_once()


async def test_set_wifi_needs_a_profile_for_profile_settings_but_not_for_power():
    client = SimpleNamespace(supports_wifi_changes=True, async_change_wifi=AsyncMock())
    hass, _, registry = make_hass(client)
    with patch.object(services.dr, "async_get", return_value=registry):
        with pytest.raises(ServiceValidationError, match="profile"):
            await services.async_set_wifi(hass, call(name="Guest"))
        await services.async_set_wifi(hass, call(power_2_4ghz="quarter"))
    client.async_change_wifi.assert_awaited_once_with(
        None, None, None, None, {}, {"wifi0": "2"}
    )


async def test_an_error_is_reported_without_the_password():
    client = SimpleNamespace(
        supports_wifi_changes=True,
        async_change_wifi=AsyncMock(side_effect=ValueError("WAX214 refused")),
    )
    hass, _, registry = make_hass(client)
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(HomeAssistantError) as error,
    ):
        await services.async_set_wifi(hass, call(profile=1, password="secret-pass-1"))
    assert "secret-pass-1" not in str(error.value) and "WAX214 refused" in str(
        error.value
    )


async def test_devices_that_cannot_change_wifi_are_refused():
    hass, _, registry = make_hass(SimpleNamespace(supports_wifi_changes=False))
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(ServiceValidationError),
    ):
        await services.async_set_wifi(hass, call(profile=1, name="x"))
    with (
        patch.object(services.dr, "async_get", return_value=registry),
        pytest.raises(ServiceValidationError),
    ):
        await services.async_discard_pending(hass, call())


async def test_discard_and_activate_call_the_client_and_refresh():
    client = SimpleNamespace(
        supports_wifi_changes=True,
        async_discard_changes=AsyncMock(),
        async_activate_commit=AsyncMock(),
    )
    hass, coordinator, registry = make_hass(client)
    with patch.object(services.dr, "async_get", return_value=registry):
        await services.async_discard_pending(hass, call())
        await services.async_activate_saved(hass, call())
    client.async_discard_changes.assert_awaited_once()
    client.async_activate_commit.assert_awaited_once()
    assert coordinator.async_request_refresh.await_count == 2


def test_the_schema_rejects_an_empty_call_and_bad_values():
    import voluptuous as vol

    with pytest.raises(vol.Invalid):
        services.SET_WIFI_SCHEMA({"device_id": "device-1"})
    with pytest.raises(vol.Invalid):
        services.SET_WIFI_SCHEMA({"device_id": "device-1", "power_5ghz": "turbo"})
    with pytest.raises(vol.Invalid):
        services.SET_WIFI_SCHEMA({"device_id": "device-1", "profile": 9, "name": "x"})
    assert (
        services.SET_WIFI_SCHEMA(
            {"device_id": "device-1", "profile": "2", "hidden": "off"}
        )["profile"]
        == 2
    )


def test_the_wax214_advertises_the_capability_and_the_v2_does_not():
    from custom_components.netgear_wax.client_wax214 import NetgearWax214V2Client

    assert NetgearWax214Client.supports_wifi_changes is True
    assert getattr(NetgearWax214V2Client, "supports_wifi_changes", False) is False


def test_every_service_is_registered_and_described_in_yaml_and_translations():
    import json
    import pathlib
    import yaml

    hass = SimpleNamespace(services=SimpleNamespace(async_register=Mock()))
    services.async_register_services(hass)
    registered = {args.args[1] for args in hass.services.async_register.call_args_list}
    base = pathlib.Path(services.__file__).parent
    in_yaml = set(yaml.safe_load((base / "services.yaml").read_text()))
    in_translations = set(
        json.loads((base / "translations/en.json").read_text())["services"]
    )
    assert (
        registered
        == in_yaml
        == in_translations
        == {
            "set_wifi",
            "discard_pending_changes",
            "activate_saved_changes",
            "set_client_access",
            "set_guest_wifi",
        }
    )


async def test_foreign_changes_arriving_during_staging_are_not_discarded():
    client, _ = client_with([[], [change()]])
    client._stage_ssid_name.side_effect = ValueError("foreign pending changes")
    with pytest.raises(ValueError, match="foreign pending"):
        await client.async_change_wifi(2, name="Guest")
    client._discard.assert_not_awaited()
    client.async_apply_changes.assert_not_awaited()


@pytest.mark.parametrize(
    "service_name,data",
    [
        ("set_wifi", {"profile": 1, "name": "Guest"}),
        ("discard_pending_changes", {}),
        ("activate_saved_changes", {}),
        ("set_client_access", {"mac_address": "aa:bb:cc:dd:ee:ff", "blocked": True}),
        ("set_guest_wifi", {"band": "5GHz", "name": "Visitors"}),
    ],
)
@pytest.mark.parametrize("admin", [False, True, None])
async def test_service_registration_enforces_admin_permissions(
    service_name, data, admin
):
    from homeassistant.core import HomeAssistant, Context
    from homeassistant.exceptions import Unauthorized

    client = SimpleNamespace(
        supports_wifi_changes=True,
        supports_client_access=True,
        supports_guest_control=True,
        async_change_wifi=AsyncMock(),
        async_discard_changes=AsyncMock(),
        async_activate_commit=AsyncMock(),
        async_set_client_blocked=AsyncMock(),
        async_set_guest_wifi=AsyncMock(),
    )
    fake, _, registry = make_hass(client)
    hass = HomeAssistant("/tmp")
    hass.data[DOMAIN] = fake.data[DOMAIN]
    hass.auth = SimpleNamespace(
        async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=admin))
    )
    services.async_register_services(hass)
    with patch.object(services.dr, "async_get", return_value=registry):
        if admin is False:
            with pytest.raises(Unauthorized):
                await hass.services.async_call(
                    DOMAIN,
                    service_name,
                    {"device_id": "device-1", **data},
                    blocking=True,
                    context=Context(user_id="restricted"),
                )
        else:
            await hass.services.async_call(
                DOMAIN,
                service_name,
                {"device_id": "device-1", **data},
                blocking=True,
                context=Context(user_id="admin" if admin else None),
            )
    assert sum(
        m.await_count
        for m in (
            client.async_change_wifi,
            client.async_discard_changes,
            client.async_activate_commit,
            client.async_set_client_blocked,
            client.async_set_guest_wifi,
        )
    ) == (0 if admin is False else 1)
