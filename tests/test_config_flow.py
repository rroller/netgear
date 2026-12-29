"""Regression coverage for setup diagnostics and best-effort logout."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest

from custom_components.netgear_wax.config_flow import NetgearFlowHandler

pytestmark = pytest.mark.asyncio


async def test_config_flow_does_not_use_deprecated_connection_class():
    """The manifest iot_class replaces ConfigFlow.CONNECTION_CLASS."""
    assert "CONNECTION_CLASS" not in NetgearFlowHandler.__dict__


@pytest.mark.parametrize(
    "logout_error", [None, TimeoutError(), aiohttp.ClientConnectionError()]
)
async def test_successful_discovery_survives_logout_failure(logout_error):
    """Logout failures must not reject a successfully discovered access point."""
    client = Mock()
    client.async_login = AsyncMock()
    client.async_get_state = AsyncMock(
        return_value=SimpleNamespace(mac_address="00:11:22:33:44:55", device_name="AP")
    )
    client.async_logout = AsyncMock(side_effect=logout_error)
    flow = NetgearFlowHandler()
    with (
        patch("custom_components.netgear_wax.config_flow.async_create_clientsession"),
        patch(
            "custom_components.netgear_wax.config_flow.NetgearWaxClient",
            return_value=client,
        ),
    ):
        assert await flow._test_credentials("admin", "secret", "ap.example", 443) == {
            "mac": "00:11:22:33:44:55",
            "name": "AP",
        }
    assert flow._errors == {}
    client.async_logout.assert_awaited_once()


@pytest.mark.parametrize(
    "stage,failure,expected",
    [
        ("login", aiohttp.ClientResponseError(Mock(), (), status=401), "auth"),
        ("login", aiohttp.ClientResponseError(Mock(), (), status=403), "auth"),
        (
            "login",
            aiohttp.ClientResponseError(Mock(), (), status=500),
            "cannot_connect",
        ),
        ("login", TimeoutError(), "cannot_connect"),
        ("login", aiohttp.ClientConnectionError(), "cannot_connect"),
        ("login", ValueError("Missing login cookie"), "invalid_response"),
        ("reading device state", KeyError("system"), "invalid_response"),
        (
            "reading device state",
            aiohttp.ClientResponseError(Mock(), (), status=401),
            "cannot_connect",
        ),
    ],
)
async def test_setup_reports_failure_stage_and_preserves_original_error(
    stage, failure, expected, caplog
):
    """Network and protocol failures must not all be described as bad credentials."""
    client = Mock()
    client.async_login = AsyncMock(side_effect=failure if stage == "login" else None)
    client.async_get_state = AsyncMock(side_effect=failure)
    client.async_logout = AsyncMock(side_effect=TimeoutError())
    flow = NetgearFlowHandler()
    with (
        caplog.at_level("DEBUG", logger="custom_components.netgear_wax"),
        patch("custom_components.netgear_wax.config_flow.async_create_clientsession"),
        patch(
            "custom_components.netgear_wax.config_flow.NetgearWaxClient",
            return_value=client,
        ),
    ):
        assert (
            await flow._test_credentials("admin", "secret", "ap.example", 443) is None
        )
    assert flow._errors == {"base": expected}
    record = next(
        r for r in caplog.records if r.message == f"Setup failed during {stage}"
    )
    assert record.exc_info[1] is failure
    client.async_logout.assert_awaited_once()


@pytest.mark.parametrize(
    "existing", [{}, {"sensor": False, "switch": True, "custom": "preserve"}]
)
async def test_options_flow_opens_and_saves_without_assigning_config_entry(
    tmp_path, existing
):
    """Open the form after HA attaches the entry, preserving defaults and options."""
    from homeassistant.core import HomeAssistant
    from custom_components.netgear_wax.const import PLATFORMS

    entry = SimpleNamespace(
        entry_id="options-entry", options=existing.copy(), data={"username": "admin"}
    )
    # Construction must succeed before hass/handler are assigned, including on
    # HA versions where OptionsFlow.config_entry has no setter.
    flow = NetgearFlowHandler.async_get_options_flow(entry)
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = SimpleNamespace(
        async_get_known_entry=Mock(return_value=entry)
    )
    flow.hass = hass
    flow.handler = entry.entry_id

    result = await flow.async_step_init()
    assert result["type"] == "form"
    assert result["step_id"] == "user"
    defaults = result["data_schema"]({})
    assert defaults == {
        **{
            platform: existing.get(platform, platform != "device_tracker")
            for platform in PLATFORMS
            if platform != "binary_sensor"
        },
        "status_interval": 60,
        "clients_interval": 60,
        "firmware_interval": 21600,
        "firmware_notifications": True,
        "tracked_clients": [],
        "disconnect_grace_period": 180,
    }

    submitted = {"sensor": True, "switch": False, "binary_sensor": False}
    saved = await flow.async_step_user(submitted)
    assert saved["type"] == "create_entry"
    assert saved["data"] == {**existing, **submitted}
    assert entry.options == existing


async def test_options_reject_faster_secondary_polling(tmp_path):
    from homeassistant.core import HomeAssistant

    entry = SimpleNamespace(
        entry_id="poll-entry", options={}, data={"username": "admin"}
    )
    flow = NetgearFlowHandler.async_get_options_flow(entry)
    flow.hass = HomeAssistant(str(tmp_path))
    flow.hass.config_entries = SimpleNamespace(
        async_get_known_entry=Mock(return_value=entry)
    )
    flow.handler = entry.entry_id
    result = await flow.async_step_user(
        {"status_interval": 120, "clients_interval": 60}
    )
    assert result["errors"] == {"clients_interval": "interval_too_short"}
    assert entry.options == {}
    assert result["data_schema"]({})["status_interval"] == 120
    with pytest.raises(Exception):
        result["data_schema"]({"status_interval": 0})


@pytest.mark.parametrize(
    "selected,expected",
    [
        ([], "no_clients_selected"),
        (["invalid"], "invalid_mac"),
        (["aa:bb:cc:dd:ee:ff"], None),
    ],
)
async def test_presence_selection_is_explicit_and_validated(
    tmp_path, selected, expected
):
    from homeassistant.core import HomeAssistant

    entry = SimpleNamespace(entry_id="entry", options={}, data={"username": "admin"})
    flow = NetgearFlowHandler.async_get_options_flow(entry)
    flow.hass = HomeAssistant(str(tmp_path))
    flow.hass.config_entries = SimpleNamespace(
        async_get_known_entry=Mock(return_value=entry),
        async_entries=lambda domain: [entry],
    )
    flow.handler = entry.entry_id
    result = await flow.async_step_user(
        {
            "device_tracker": True,
            "tracked_clients": selected,
            "disconnect_grace_period": 180,
        }
    )
    if expected:
        assert result["type"] == "form"
        assert result["errors"]["tracked_clients"] == expected
        assert entry.options == {}
    else:
        assert result["type"] == "create_entry"
        assert result["data"]["tracked_clients"] == selected


async def test_presence_options_normalize_macs_and_prevent_duplicate_owners(tmp_path):
    from homeassistant.core import HomeAssistant

    entry = SimpleNamespace(entry_id="entry", options={}, data={"username": "admin"})
    other = SimpleNamespace(
        entry_id="other",
        options={"device_tracker": True, "tracked_clients": ["aa:bb:cc:dd:ee:ff"]},
    )
    flow = NetgearFlowHandler.async_get_options_flow(entry)
    flow.hass = HomeAssistant(str(tmp_path))
    entries = [entry, other]
    flow.hass.config_entries = SimpleNamespace(
        async_get_known_entry=Mock(return_value=entry),
        async_entries=lambda domain: entries,
    )
    flow.handler = entry.entry_id
    submitted = {
        "device_tracker": True,
        "tracked_clients": ["AA-BB-CC-DD-EE-FF", "aa:bb:cc:dd:ee:ff"],
    }
    result = await flow.async_step_user(submitted)
    assert result["errors"] == {"tracked_clients": "already_tracked"}
    entries.remove(other)
    result = await flow.async_step_user(submitted)
    assert result["data"]["tracked_clients"] == ["aa:bb:cc:dd:ee:ff"]
    assert submitted["tracked_clients"] == ["AA-BB-CC-DD-EE-FF", "aa:bb:cc:dd:ee:ff"]


@pytest.mark.parametrize(
    "address",
    [
        "https://192.168.1.10/",
        "ap.example/status",
        "ap.example:443",
        "user@ap.example",
        "",
        "ap.example?query",
    ],
)
async def test_invalid_address_is_a_form_error_before_client_creation(address):
    flow = NetgearFlowHandler()
    flow._device_type = "wax214v2"
    with patch(
        "custom_components.netgear_wax.config_flow.async_create_clientsession"
    ) as session:
        assert await flow._test_credentials("admin", "secret", address, 443) is None
    assert flow._errors == {"base": "invalid_address"}
    session.assert_not_called()


async def test_busy_administrator_session_has_specific_error_and_cleanup():
    from custom_components.netgear_wax.client_wax220 import NetgearSessionBusyError

    flow = NetgearFlowHandler()
    flow._device_type = "wax214v2"
    client = Mock(
        async_login=AsyncMock(side_effect=NetgearSessionBusyError()),
        async_logout=AsyncMock(),
    )
    with (
        patch(
            "custom_components.netgear_wax.config_flow.async_create_clientsession"
        ) as session,
        patch(
            "custom_components.netgear_wax.config_flow.NetgearWax214V2Client",
            return_value=client,
        ),
    ):
        assert (
            await flow._test_credentials("admin", "secret", "ap.example", 443) is None
        )
    assert flow._errors == {"base": "session_busy"}
    assert isinstance(session.call_args.kwargs["cookie_jar"], aiohttp.DummyCookieJar)
    client.async_logout.assert_awaited_once()


@pytest.mark.parametrize("family", ["wax220", "wax214", "wax214v2"])
async def test_read_only_options_hide_unsupported_controls(tmp_path, family):
    from homeassistant.core import HomeAssistant

    entry = SimpleNamespace(
        entry_id="read-only",
        options={"update": True, "custom": "keep", "firmware_interval": 300},
        data={"username": "admin", "device_type": family},
    )
    flow = NetgearFlowHandler.async_get_options_flow(entry)
    flow.hass = HomeAssistant(str(tmp_path))
    flow.hass.config_entries = SimpleNamespace(
        async_get_known_entry=Mock(return_value=entry)
    )
    flow.handler = entry.entry_id
    result = await flow.async_step_init()
    fields = result["data_schema"]({})
    assert (
        not {"binary_sensor", "update", "firmware_notifications", "firmware_interval"}
        & fields.keys()
    )
    assert ("switch" in fields) is (family == "wax214")
    assert ("button" in fields) is (family == "wax214")
    assert {
        "sensor",
        "device_tracker",
        "clients_interval",
        "status_interval",
    } <= fields.keys()
    saved = await flow.async_step_user(
        {**fields, "status_interval": 600, "clients_interval": 600}
    )
    assert saved["type"] == "create_entry"
    assert saved["data"]["custom"] == "keep"
    assert saved["data"]["update"] is True


async def test_failed_v2_setup_logs_out_the_real_adapter_session():
    from tests.test_wax214 import make_client, response
    from tests.test_wax220 import LOGIN_JS, STATE_HTML, STATE_JS
    from custom_components.netgear_wax.client_wax214 import NetgearWax214V2Client

    client = make_client(
        [
            response("<title>NETGEAR WAX214v2</title>"),
            response(LOGIN_JS),
            response(STATE_HTML),
            response(STATE_JS),
            response("logged out"),
        ],
        [response({"status": 0})],
        cls=NetgearWax214V2Client,
    )
    flow = NetgearFlowHandler()
    flow._device_type = "wax214v2"
    with (
        patch("custom_components.netgear_wax.config_flow.async_create_clientsession"),
        patch(
            "custom_components.netgear_wax.config_flow.NetgearWax214V2Client",
            return_value=client,
        ),
    ):
        assert (
            await flow._test_credentials("admin", "secret", "ap.example", 443) is None
        )
    assert flow._errors == {"base": "invalid_response"}
    assert client._session.get.call_args.args[0].path == "/LGO_logout.htm"
    assert not client._logged_in
    assert client._cookies == {}


@pytest.mark.parametrize("saved_switch", [False, True])
async def test_led_capable_entry_can_reenable_switch_platform(tmp_path, saved_switch):
    from homeassistant.core import HomeAssistant
    from custom_components.netgear_wax.switch import async_setup_entry
    from custom_components.netgear_wax.client_wax214 import NetgearWax214Client
    from custom_components.netgear_wax.const import DOMAIN

    entry = SimpleNamespace(
        entry_id="led-ap",
        options={"switch": saved_switch, "sensor": False},
        data={"username": "admin", "device_type": "wax214"},
    )
    flow = NetgearFlowHandler.async_get_options_flow(entry)
    flow.hass = HomeAssistant(str(tmp_path))
    flow.hass.config_entries = SimpleNamespace(
        async_get_known_entry=Mock(return_value=entry)
    )
    flow.handler = entry.entry_id
    result = await flow.async_step_init()
    assert result["data_schema"]({})["switch"] is saved_switch
    saved = await flow.async_step_user({"switch": True})
    assert saved["type"] == "create_entry"
    assert saved["data"] == {"switch": True, "sensor": False}
    assert entry.options["switch"] is saved_switch
    # With the newly enabled platform the actual setup creates only LED switches.
    client = Mock(spec=NetgearWax214Client)
    client.supports_ssid_control = False
    client.supports_led_control = True
    coordinator = SimpleNamespace(
        client=client,
        get_mac=lambda: "00:11:22:33:44:55",
        get_device_name=lambda: "Office",
    )
    flow.hass.data[DOMAIN] = {entry.entry_id: coordinator}
    add = Mock()
    await async_setup_entry(flow.hass, entry, add)
    entities = add.call_args.args[0]
    assert len(entities) == 4
    assert all(not entity.entity_registry_enabled_default for entity in entities)
