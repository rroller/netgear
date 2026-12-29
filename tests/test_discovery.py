"""DHCP discovery using Home Assistant's real config flow manager."""

import inspect
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant

try:
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
except ImportError:
    # HA 2025 keeps this data type in the optional DHCP component. Only the
    # three event fields matter to the flow, so avoid installing a DHCP sniffer.
    DhcpServiceInfo = SimpleNamespace

from custom_components.netgear_wax.config_flow import NetgearFlowHandler
from custom_components.netgear_wax.const import DOMAIN

pytestmark = pytest.mark.asyncio
MAC = "00:11:22:33:44:55"


@pytest_asyncio.fixture
async def discovery_env(tmp_path):
    """Run real flows with only device HTTP, loader and entry setup mocked."""
    hass = HomeAssistant(str(tmp_path))
    from homeassistant.helpers import frame

    if hasattr(frame, "async_setup"):
        frame.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    response = Mock(status=200)
    response.content.read = AsyncMock(
        return_value=b"<html><title>NETGEAR WAX6xx</title></html>"
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    session = Mock()
    session.get.return_value = context
    with (
        patch(
            "homeassistant.config_entries._async_get_flow_handler",
            new=AsyncMock(return_value=NetgearFlowHandler),
        ),
        patch(
            "homeassistant.loader.async_get_integration",
            new=AsyncMock(return_value=SimpleNamespace(single_config_entry=False)),
        ),
        patch.object(
            hass.config_entries, "async_setup", new=AsyncMock(return_value=True)
        ),
        patch.object(hass.config_entries, "_async_schedule_save"),
        patch(
            "custom_components.netgear_wax.config_flow.async_get_clientsession",
            return_value=session,
        ),
    ):
        yield hass, session, response
    hass.config_entries.flow.async_shutdown()


def discovery(ip="192.0.2.10", mac="001122334455"):
    """Build HA's normalized DHCP discovery data."""
    return DhcpServiceInfo(ip=ip, hostname="NETGEAR334455", macaddress=mac)


async def test_dhcp_offers_prefilled_form_and_requires_credentials(discovery_env):
    """Discovery must not log in until the user submits administrator credentials."""
    hass, session, response = discovery_env
    with patch.object(
        NetgearFlowHandler,
        "_test_credentials",
        new=AsyncMock(return_value={"mac": MAC, "name": "My AP"}),
    ) as login:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "dhcp"}, data=discovery()
        )
        assert result["type"] == "form"
        login.assert_not_awaited()
        submitted = result["data_schema"]({"password": "test-password"})
        assert submitted["address"] == "192.0.2.10"
        assert submitted["username"] == "admin"
        assert submitted["port"] == "443"
        finished = await hass.config_entries.flow.async_configure(
            result["flow_id"], submitted
        )
        assert finished["type"] == "create_entry"
        assert finished["result"].unique_id == MAC
        login.assert_awaited_once_with("admin", "test-password", "192.0.2.10", "443")
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert session.get.call_args.kwargs["timeout"].total == 3
    response.content.read.assert_awaited_once_with(4096)


@pytest.mark.parametrize(
    "title", ["NETGEAR Router", "NETGEAR WAX218", "Other vendor WAX610", "NETGEAR"]
)
async def test_generic_netgear_devices_are_not_offered(discovery_env, title):
    """Only the verified WAX6xx/WAC5xx login pages should produce discovery cards."""
    hass, _, response = discovery_env
    response.content.read.return_value = f"<title>{title}</title>".encode()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert result["type"] == "abort"
    assert result["reason"] == "not_supported"


async def test_discovery_preserves_legacy_entry_and_updates_address(discovery_env):
    """Rediscover old manual entries by normalized MAC without duplicating them."""
    hass, session, _ = discovery_env
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    entry = ConfigEntry(
        data={
            "mac": "00-11-22-33-44-55",
            "address": "192.0.2.1",
            "port": "8443",
            "password": "existing",
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        title="Existing AP",
        unique_id=None,
        version=1,
        **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert result["reason"] == "already_configured"
    assert entry.unique_id == MAC
    assert entry.data["address"] == "192.0.2.10"
    assert entry.data["port"] == "8443"
    assert entry.data["password"] == "existing"
    session.get.assert_not_called()


async def test_parallel_discovery_flows_are_deduplicated(discovery_env):
    """Two DHCP observations for one MAC must not generate two setup forms."""
    hass, _, _ = discovery_env
    first = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert first["type"] == "form"
    second = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery("192.0.2.11")
    )
    assert second["reason"] == "already_in_progress"


async def test_discovery_rejects_changed_device_after_credentials(discovery_env):
    """An IP reassigned before login must not create an entry for another MAC."""
    hass, _, _ = discovery_env
    first = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    submitted = first["data_schema"]({"password": "pw"})
    with patch.object(
        NetgearFlowHandler,
        "_test_credentials",
        new=AsyncMock(return_value={"mac": "aa:bb:cc:dd:ee:ff", "name": "Other"}),
    ):
        result = await hass.config_entries.flow.async_configure(
            first["flow_id"], submitted
        )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "wrong_device"}


async def test_unreachable_discovery_does_not_break_manual_setup(discovery_env):
    """Probe timeouts abort discovery while the manual flow remains available."""
    hass, session, _ = discovery_env
    session.get.return_value.__aenter__.side_effect = TimeoutError()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert result["reason"] == "cannot_connect"
    manual = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    manual = await hass.config_entries.flow.async_configure(
        manual["flow_id"], {"next_step_id": "manual"}
    )
    assert manual["type"] == "form"


async def test_discovery_handles_fragmented_login_title(discovery_env):
    """The title can span several TCP reads without requiring the whole page."""
    hass, _, response = discovery_env
    response.content.read.side_effect = [b"<html><title>NETGEAR WA", b"X610</title>"]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert result["type"] == "form"
    assert response.content.read.await_count == 2


async def test_manual_setup_deduplicates_old_entries_by_mac(discovery_env):
    """Manual setup must not duplicate an AP previously added without unique_id."""
    hass, _, _ = discovery_env
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    entry = ConfigEntry(
        data={"mac": MAC.upper(), "address": "192.0.2.1", "password": "existing"},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        title="Existing AP",
        unique_id=None,
        version=1,
        **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    flow = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"next_step_id": "manual"}
    )
    with patch.object(
        NetgearFlowHandler,
        "_test_credentials",
        new=AsyncMock(return_value={"mac": MAC, "name": "AP"}),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {
                "username": "admin",
                "password": "new",
                "address": "192.0.2.20",
                "port": "443",
            },
        )
    assert result["reason"] == "already_configured"
    assert entry.unique_id == MAC
    assert entry.data["password"] == "existing"
    assert entry.data["address"] == "192.0.2.1"


async def start_scan(hass, subnet="192.0.2.0/30", port=8443):
    """Choose scanning from the real setup menu and submit a subnet."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "menu"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "scan"}
    )
    assert result["step_id"] == "scan"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"subnet": subnet, "port": port}
    )


async def test_scan_finds_static_ap_and_prefills_selected_port(discovery_env):
    """Static-IP discovery uses a selected subnet and never logs in during probing."""
    hass, _, _ = discovery_env

    async def probe(address, port):
        assert port == 8443
        return "WBE710" if address == "192.0.2.2" else None

    with (
        patch.object(
            NetgearFlowHandler,
            "_async_probe_access_point",
            new=AsyncMock(side_effect=probe),
        ) as probes,
        patch.object(
            NetgearFlowHandler,
            "_test_credentials",
            new=AsyncMock(return_value={"mac": MAC, "name": "AP"}),
        ) as login,
    ):
        progress = await start_scan(hass)
        assert progress["type"] == "progress"
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(progress["flow_id"])
        assert result["step_id"] == "scan_select"
        result = await hass.config_entries.flow.async_configure(
            progress["flow_id"], {"address": "192.0.2.2"}
        )
        assert result["step_id"] == "user"
        login.assert_not_awaited()
        submitted = result["data_schema"]({"password": "secret"})
        assert submitted["address"] == "192.0.2.2"
        assert submitted["port"] == "8443"
        saved = await hass.config_entries.flow.async_configure(
            progress["flow_id"], submitted
        )
        assert saved["type"] == "create_entry"
        assert saved["result"].unique_id == MAC
        assert saved["data"]["port"] == "8443"
    assert {call.args[0] for call in probes.await_args_list} == {
        "192.0.2.1",
        "192.0.2.2",
    }


@pytest.mark.parametrize(
    "subnet",
    ["192.168.0.0/16", "0.0.0.0/0", "8.8.8.0/24", "2001:db8::/120", "not-a-subnet"],
)
async def test_scan_rejects_invalid_or_excessive_scope(discovery_env, subnet):
    """Never start probes for a large, public or invalid network."""
    hass, session, _ = discovery_env
    result = await start_scan(hass, subnet=subnet)
    assert result["type"] == "form"
    assert result["errors"] == {"subnet": "invalid_subnet"}
    session.get.assert_not_called()


async def test_empty_scan_can_be_retried(discovery_env):
    """No matches returns to the subnet form rather than creating an entry."""
    hass, _, _ = discovery_env
    with patch.object(
        NetgearFlowHandler,
        "_async_probe_access_point",
        new=AsyncMock(return_value=None),
    ):
        progress = await start_scan(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(progress["flow_id"])
        assert result["step_id"] == "scan"
        assert result["errors"] == {"base": "no_devices"}


async def test_scan_concurrency_is_bounded(discovery_env):
    """A scan cannot open more than sixteen concurrent candidate probes."""
    import asyncio

    hass, _, _ = discovery_env
    active = peak = count = 0

    async def probe(address, port):
        nonlocal active, peak, count
        active += 1
        count += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return None

    with patch.object(
        NetgearFlowHandler, "_async_probe_access_point", new=probe_wrapper(probe)
    ):
        await start_scan(hass, subnet="192.0.2.0/27")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert count == 30
    assert 1 < peak <= 16
    assert active == 0


def probe_wrapper(function):
    """Adapt a function to an instance method for scan concurrency testing."""

    async def wrapped(self, address, port):
        return await function(address, port)

    return wrapped


async def test_aborting_scan_cancels_pending_probes(discovery_env):
    """Closing the flow stops in-flight work and queued hosts."""
    import asyncio

    hass, _, _ = discovery_env
    started = asyncio.Event()
    active = 0

    async def probe(address, port):
        nonlocal active
        active += 1
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    with patch.object(
        NetgearFlowHandler, "_async_probe_access_point", new=probe_wrapper(probe)
    ):
        progress = await start_scan(hass, subnet="192.0.2.0/24")
        await started.wait()
        hass.config_entries.flow.async_abort(progress["flow_id"])
        await hass.async_block_till_done(wait_background_tasks=True)
    assert active == 0


@pytest.mark.parametrize("model", ["WBE710", "WBE7xx", "WAX610Y", "WAC510"])
async def test_supported_login_page_families(discovery_env, model):
    """Use the same verified model signatures for DHCP and explicit scanning."""
    hass, _, response = discovery_env
    response.content.read.return_value = f"<title>NETGEAR {model}</title>".encode()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert result["type"] == "form"


async def test_scan_skips_existing_entry_addresses(discovery_env):
    """Already configured APs should not be probed or offered again by address."""
    hass, _, _ = discovery_env
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    entry = ConfigEntry(
        data={"address": "192.0.2.1", "mac": MAC},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        title="AP",
        unique_id=MAC,
        version=1,
        **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    with patch.object(
        NetgearFlowHandler,
        "_async_probe_access_point",
        new=AsyncMock(return_value=None),
    ) as probe:
        await start_scan(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    probe.assert_awaited_once_with("192.0.2.2", 8443)


@pytest.mark.parametrize("source", ["reconfigure", "reauth"])
@pytest.mark.parametrize("matched", [True, False])
async def test_connection_edit_preserves_existing_entry(discovery_env, source, matched):
    hass, _, _ = discovery_env
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    original = {
        "mac": MAC,
        "address": "192.0.2.1",
        "port": "443",
        "username": "admin",
        "password": "old",
    }
    entry = ConfigEntry(
        data=original,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={"sensor": False},
        source="user",
        title="AP",
        unique_id=MAC,
        version=1,
        **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    with (
        patch.object(
            NetgearFlowHandler,
            "_test_credentials",
            new=AsyncMock(
                return_value={
                    "mac": MAC if matched else "11:22:33:44:55:66",
                    "name": "AP",
                }
            ),
        ) as credentials,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": source, "entry_id": entry.entry_id},
            data=original if source == "reauth" else None,
        )
        assert result["type"] == "form"
        submitted = (
            {"username": "admin", "password": "new"}
            if source == "reauth"
            else {"username": "admin", "address": "192.0.2.2", "port": 8443}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], submitted
        )
        if matched:
            assert result["type"] == "abort"
            assert result["reason"] == (
                "reauth_successful" if source == "reauth" else "reconfigure_successful"
            )
            assert entry.data["password"] == ("new" if source == "reauth" else "old")
            assert entry.data["address"] == (
                "192.0.2.1" if source == "reauth" else "192.0.2.2"
            )
            reload.assert_called_once_with(entry.entry_id)
        else:
            assert result["errors"] == {"base": "wrong_device"}
            assert dict(entry.data) == original
            reload.assert_not_called()
        assert entry.options == {"sensor": False}
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize("error", ["auth", "cannot_connect", "invalid_response"])
async def test_failed_reconfiguration_never_saves_credentials(discovery_env, error):
    hass, _, _ = discovery_env
    kwargs = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    original = {
        "mac": MAC,
        "address": "192.0.2.1",
        "port": 443,
        "username": "admin",
        "password": "old",
    }
    entry = ConfigEntry(
        data=original,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={},
        source="user",
        title="AP",
        unique_id=MAC,
        version=1,
        **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry

    async def reject(flow, *args):
        flow._errors["base"] = error
        return None

    with patch.object(NetgearFlowHandler, "_test_credentials", new=reject):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "address": "192.0.2.2",
                "port": 8443,
                "username": "other",
                "password": "rejected",
            },
        )
    assert result["errors"] == {"base": error}
    assert dict(entry.data) == original
    password_field = next(
        key for key in result["data_schema"].schema if key.schema == "password"
    )
    import voluptuous as vol

    assert password_field.default is vol.UNDEFINED


@pytest.mark.parametrize(
    "family,model,client_name,port",
    [
        ("wac104", "WAC104", "NetgearWac104Client", "80"),
        ("wax220", "WAX220", "NetgearWax220Client", "443"),
        ("wax214", "WAX214", "NetgearWax214Client", "443"),
        ("wax214v2", "WAX214v2", "NetgearWax214V2Client", "443"),
    ],
)
async def test_manual_setup_uses_and_saves_selected_family(
    discovery_env, family, model, client_name, port
):
    hass, _, _ = discovery_env
    client = Mock()
    client.async_login = AsyncMock()
    client.async_get_state = AsyncMock(
        return_value=SimpleNamespace(mac_address=MAC, device_name=model)
    )
    client.async_logout = AsyncMock()
    with (
        patch(
            f"custom_components.netgear_wax.config_flow.{client_name}",
            return_value=client,
        ) as factory,
        patch("custom_components.netgear_wax.config_flow.NetgearWaxClient") as wax,
        patch("custom_components.netgear_wax.config_flow.async_create_clientsession"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "manual"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "device_type": family,
                "address": "192.0.2.10",
                "port": port,
                "username": "admin",
                "password": "secret",
            },
        )
    assert result["type"] == "create_entry"
    assert result["data"]["device_type"] == family
    assert result["result"].unique_id == MAC
    assert factory.call_args.args[:4] == ("admin", "secret", "192.0.2.10", port)
    wax.assert_not_called()


async def test_wac104_dhcp_verifies_http_model_and_prefills_family(discovery_env):
    hass, session, response = discovery_env
    response.content.read.side_effect = [b"Model=WAC104\nFirmware=V1.0.4.21\n", b""]
    info = discovery()
    info.hostname = "WAC104-334455"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=info
    )
    assert result["type"] == "form"
    submitted = result["data_schema"]({"password": "secret"})
    assert submitted["device_type"] == "wac104"
    assert submitted["port"] == "80"
    url = session.get.call_args.args[0]
    assert url.scheme == "http"
    assert url.path == "/currentsetting.htm"
    assert "auth" not in session.get.call_args.kwargs
    assert session.get.call_args.kwargs["allow_redirects"] is False


async def test_http_scan_selection_prefills_wac104_and_custom_port(discovery_env):
    hass, _, _ = discovery_env
    with patch.object(
        NetgearFlowHandler,
        "_async_probe_access_point",
        new=AsyncMock(return_value="WAC104"),
    ) as probe:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "scan"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"subnet": "192.0.2.0/30", "port": 8080, "protocol": "http"},
        )
        flow_id = result["flow_id"]
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(flow_id)
        if result["type"] == "show_progress_done":
            result = await hass.config_entries.flow.async_configure(flow_id)
        if result["step_id"] != "scan_select":
            result = await hass.config_entries.flow.async_configure(flow_id)
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"address": "192.0.2.1"}
        )
    submitted = result["data_schema"]({"password": "secret"})
    assert submitted["device_type"] == "wac104"
    assert submitted["port"] == "8080"
    assert all(call.args[2] == "http" for call in probe.call_args_list)


@pytest.mark.parametrize(
    "model,family",
    [("WAX214v2", "wax214v2"), ("WAX214", "wax214"), ("WAX220", "wax220")],
)
async def test_sysauth_discovery_selects_verified_family(discovery_env, model, family):
    hass, session, response = discovery_env
    response.content.read.side_effect = [
        b'<script>// redirect_flag\nvar page="sysauth.htm";</script>',
        b"",
        f"<title>NETGEAR {model} </title>".encode(),
    ]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "dhcp"}, data=discovery()
    )
    assert result["type"] == "form"
    assert result["data_schema"]({"password": "secret"})["device_type"] == family
    assert [call.args[0].path for call in session.get.call_args_list] == [
        "/",
        "/sysauth.htm",
    ]
    for call in session.get.call_args_list:
        assert "auth" not in call.kwargs and "cookies" not in call.kwargs
        assert call.kwargs["timeout"].total == 3
        assert call.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "model,family",
    [
        ("WAX214v2", "wax214v2"),
        ("WAX214", "wax214"),
        ("WAX220", "wax220"),
        ("WAX610", "wax"),
    ],
)
async def test_https_scan_selects_family_for_model(discovery_env, model, family):
    hass, _, _ = discovery_env
    with patch.object(
        NetgearFlowHandler,
        "_async_probe_access_point",
        new=AsyncMock(return_value=model),
    ):
        progress = await start_scan(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(progress["flow_id"])
        assert result["step_id"] == "scan_select"
        result = await hass.config_entries.flow.async_configure(
            progress["flow_id"], {"address": "192.0.2.1"}
        )
    assert result["data_schema"]({"password": "secret"})["device_type"] == family


async def test_sysauth_probe_does_not_follow_foreign_redirect(discovery_env):
    hass, session, response = discovery_env
    response.content.read.side_effect = [
        b'var page="https://foreign.example/sysauth.htm";',
        b"",
    ]
    # Even a supplied foreign URL only triggers the fixed local login endpoint.
    response.status = 302
    flow = NetgearFlowHandler()
    flow.hass = hass
    assert await flow._async_probe_access_point("192.0.2.10", 443) is None
    assert session.get.call_count == 1
