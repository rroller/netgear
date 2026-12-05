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
    response.content.read = AsyncMock(return_value=b"<html><title>NETGEAR WAX6xx</title></html>")
    context = AsyncMock()
    context.__aenter__.return_value = response
    session = Mock()
    session.get.return_value = context
    with (
        patch("homeassistant.config_entries._async_get_flow_handler", new=AsyncMock(return_value=NetgearFlowHandler)),
        patch("homeassistant.loader.async_get_integration", new=AsyncMock(return_value=SimpleNamespace(single_config_entry=False))),
        patch.object(hass.config_entries, "async_setup", new=AsyncMock(return_value=True)),
        patch.object(hass.config_entries, "_async_schedule_save"),
        patch("custom_components.netgear_wax.config_flow.async_get_clientsession", return_value=session),
    ):
        yield hass, session, response
    hass.config_entries.flow.async_shutdown()


def discovery(ip="192.0.2.10", mac="001122334455"):
    """Build HA's normalized DHCP discovery data."""
    return DhcpServiceInfo(ip=ip, hostname="NETGEAR334455", macaddress=mac)


async def test_dhcp_offers_prefilled_form_and_requires_credentials(discovery_env):
    """Discovery must not log in until the user submits administrator credentials."""
    hass, session, response = discovery_env
    with patch.object(NetgearFlowHandler, "_test_credentials", new=AsyncMock(return_value={"mac": MAC, "name": "My AP"})) as login:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
        assert result["type"] == "form"
        login.assert_not_awaited()
        submitted = result["data_schema"]({"password": "test-password"})
        assert submitted["address"] == "192.0.2.10"
        assert submitted["username"] == "admin"
        assert submitted["port"] == "443"
        finished = await hass.config_entries.flow.async_configure(result["flow_id"], submitted)
        assert finished["type"] == "create_entry"
        assert finished["result"].unique_id == MAC
        login.assert_awaited_once_with("admin", "test-password", "192.0.2.10", "443")
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert session.get.call_args.kwargs["timeout"].total == 3
    response.content.read.assert_awaited_once_with(4096)


@pytest.mark.parametrize("title", ["NETGEAR Router", "NETGEAR WAX220", "Other vendor WAX610", "NETGEAR"])
async def test_generic_netgear_devices_are_not_offered(discovery_env, title):
    """Only the verified WAX6xx/WAC5xx login pages should produce discovery cards."""
    hass, _, response = discovery_env
    response.content.read.return_value = f"<title>{title}</title>".encode()
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
    assert result["type"] == "abort"
    assert result["reason"] == "not_supported"


async def test_discovery_preserves_legacy_entry_and_updates_address(discovery_env):
    """Rediscover old manual entries by normalized MAC without duplicating them."""
    hass, session, _ = discovery_env
    kwargs = {"subentries_data": []} if "subentries_data" in inspect.signature(ConfigEntry).parameters else {}
    entry = ConfigEntry(
        data={"mac": "00-11-22-33-44-55", "address": "192.0.2.1", "port": "8443", "password": "existing"},
        discovery_keys=MappingProxyType({}), domain=DOMAIN, minor_version=1, options={},
        source="user", title="Existing AP", unique_id=None, version=1, **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
    assert result["reason"] == "already_configured"
    assert entry.unique_id == MAC
    assert entry.data["address"] == "192.0.2.10"
    assert entry.data["port"] == "8443"
    assert entry.data["password"] == "existing"
    session.get.assert_not_called()


async def test_parallel_discovery_flows_are_deduplicated(discovery_env):
    """Two DHCP observations for one MAC must not generate two setup forms."""
    hass, _, _ = discovery_env
    first = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
    assert first["type"] == "form"
    second = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery("192.0.2.11"))
    assert second["reason"] == "already_in_progress"


async def test_discovery_rejects_changed_device_after_credentials(discovery_env):
    """An IP reassigned before login must not create an entry for another MAC."""
    hass, _, _ = discovery_env
    first = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
    submitted = first["data_schema"]({"password": "pw"})
    with patch.object(NetgearFlowHandler, "_test_credentials", new=AsyncMock(return_value={"mac": "aa:bb:cc:dd:ee:ff", "name": "Other"})):
        result = await hass.config_entries.flow.async_configure(first["flow_id"], submitted)
    assert result["type"] == "form"
    assert result["errors"] == {"base": "wrong_device"}


async def test_unreachable_discovery_does_not_break_manual_setup(discovery_env):
    """Probe timeouts abort discovery while the manual flow remains available."""
    hass, session, _ = discovery_env
    session.get.return_value.__aenter__.side_effect = TimeoutError()
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
    assert result["reason"] == "cannot_connect"
    manual = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert manual["type"] == "form"


async def test_discovery_handles_fragmented_login_title(discovery_env):
    """The title can span several TCP reads without requiring the whole page."""
    hass, _, response = discovery_env
    response.content.read.side_effect = [b"<html><title>NETGEAR WA", b"X610</title>"]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=discovery())
    assert result["type"] == "form"
    assert response.content.read.await_count == 2


async def test_manual_setup_deduplicates_old_entries_by_mac(discovery_env):
    """Manual setup must not duplicate an AP previously added without unique_id."""
    hass, _, _ = discovery_env
    kwargs = {"subentries_data": []} if "subentries_data" in inspect.signature(ConfigEntry).parameters else {}
    entry = ConfigEntry(
        data={"mac": MAC.upper(), "address": "192.0.2.1", "password": "existing"},
        discovery_keys=MappingProxyType({}), domain=DOMAIN, minor_version=1, options={},
        source="user", title="Existing AP", unique_id=None, version=1, **kwargs,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    with patch.object(NetgearFlowHandler, "_test_credentials", new=AsyncMock(return_value={"mac": MAC, "name": "AP"})):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {
            "username": "admin", "password": "new", "address": "192.0.2.20", "port": "443"
        })
    assert result["reason"] == "already_configured"
    assert entry.unique_id == MAC
    assert entry.data["password"] == "existing"
    assert entry.data["address"] == "192.0.2.1"
