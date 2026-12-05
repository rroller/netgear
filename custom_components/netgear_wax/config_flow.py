"""Adds config flow (UI flow) for Netgear WAX access points"""
import logging
import ipaddress
import re
from typing import TYPE_CHECKING

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

if TYPE_CHECKING:
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .client_wax import NetgearWaxClient
from .client_names import normalize_mac
from .const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_ADDRESS,
    CONF_PORT,
    DOMAIN,
    PLATFORMS,
    CONF_MAC,
)

# https://developers.home-assistant.io/docs/data_entry_flow_index

_LOGGER: logging.Logger = logging.getLogger(__package__)


class NetgearFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for Netgear API."""

    VERSION = 1

    def __init__(self):
        """Initialize."""
        self._errors = {}
        self._discovered_address = None
        self._discovered_mac = None

    async def async_step_dhcp(self, discovery_info: "DhcpServiceInfo"):
        """Offer supported APs observed by Home Assistant's DHCP discovery."""
        mac = normalize_mac(discovery_info.macaddress)
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
            return self.async_abort(reason="not_supported")
        try:
            ip = ipaddress.ip_address(discovery_info.ip)
            if ip.version != 4:
                return self.async_abort(reason="not_supported")
            address = str(ip)
        except ValueError:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(mac)
        if self._async_existing_mac(mac, address):
            return self.async_abort(reason="already_configured")
        self._abort_if_unique_id_configured(updates={CONF_ADDRESS: address})

        # Generic NETGEAR hostnames also belong to routers and switches. Verify
        # the firmware login page before offering an AP configuration card.
        session = async_get_clientsession(self.hass, verify_ssl=False)
        try:
            async with session.get(
                URL.build(scheme="https", host=address, port=443),
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                response.raise_for_status()
                if response.status != 200:
                    return self.async_abort(reason="not_supported")
                content = bytearray()
                while len(content) < 32768:
                    chunk = await response.content.read(min(4096, 32768 - len(content)))
                    if not chunk:
                        break
                    content.extend(chunk)
                    if b"</title>" in content.lower():
                        break
                page = content.decode("utf-8", errors="replace")
        except (aiohttp.ClientError, TimeoutError):
            return self.async_abort(reason="cannot_connect")
        if not re.search(
            r"<title>\s*NETGEAR\s+(?:WAX6(?:\d{2}|xx)[a-z]*|WAC5(?:\d{2}|xx)[a-z]*)\s*</title>",
            page, re.IGNORECASE,
        ):
            return self.async_abort(reason="not_supported")
        self._discovered_address = address
        self._discovered_mac = mac
        self.context["title_placeholders"] = {"name": discovery_info.hostname or address}
        return await self.async_step_user()

    @callback
    def _async_existing_mac(self, mac, address=None):
        """Recognize old manual entries too, migrating their missing unique ID."""
        for entry in self._async_current_entries():
            if normalize_mac(entry.data.get(CONF_MAC, "")) != mac:
                continue
            updates = {CONF_ADDRESS: address} if address is not None else {}
            self.hass.config_entries.async_update_entry(
                entry, unique_id=mac, data={**entry.data, **updates}
            )
            return True
        return False

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""
        self._errors = {}

        # Uncomment the next 2 lines if only a single instance of the integration is allowed:
        # if self._async_current_entries():
        #     return self.async_abort(reason="single_instance_allowed")

        if user_input is not None:
            data = await self._test_credentials(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                user_input[CONF_ADDRESS],
                user_input[CONF_PORT],
            )
            if data is not None:
                mac = normalize_mac(data["mac"])
                if self._discovered_mac and self._discovered_mac != mac:
                    self._errors["base"] = "wrong_device"
                    return await self._show_config_form(user_input)
                await self.async_set_unique_id(mac)
                if self._async_existing_mac(mac):
                    return self.async_abort(reason="already_configured")
                self._abort_if_unique_id_configured()
                user_input[CONF_MAC] = data.get("mac")
                title = data.get("name")
                return self.async_create_entry(title=title, data=user_input)

            return await self._show_config_form(user_input)

        return await self._show_config_form(user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return NetgearOptionsFlowHandler()

    async def _show_config_form(self, user_input):  # pylint: disable=unused-argument
        """Show the configuration form to edit location data."""
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default="admin"): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Required(CONF_ADDRESS, default=(user_input or {}).get(CONF_ADDRESS, self._discovered_address or "")): str,
                    vol.Required(CONF_PORT, default="443"): str,
                }
            ),
            errors=self._errors,
        )

    async def _test_credentials(self, username, password, address, port):
        """Return true if credentials is valid."""
        session = async_create_clientsession(self.hass, verify_ssl=False)
        client = NetgearWaxClient(username, password, address, port, session)
        stage = "login"
        try:
            await client.async_login()
            stage = "reading device state"
            state = await client.async_get_state()
            if state is None or not state.mac_address:
                raise ValueError("Device state did not include a MAC address")
            return {"mac": state.mac_address, "name": state.device_name}
        except aiohttp.ClientResponseError as exception:
            self._errors["base"] = (
                "auth" if stage == "login" and exception.status in (401, 403)
                else "cannot_connect"
            )
            _LOGGER.debug("Setup failed during %s", stage, exc_info=True)
        except (aiohttp.ClientError, TimeoutError):
            self._errors["base"] = "cannot_connect"
            _LOGGER.debug("Setup failed during %s", stage, exc_info=True)
        except Exception as exception:  # pylint: disable=broad-except
            self._errors["base"] = "invalid_response"
            _LOGGER.debug("Setup failed during %s", stage, exc_info=exception)
        finally:
            # Release device sessions even if reading state failed after login.
            # Logout must not hide the setup result or its original error.
            try:
                await client.async_logout()
            except Exception:
                _LOGGER.debug("Failed to log out after setup", exc_info=True)


class NetgearOptionsFlowHandler(config_entries.OptionsFlow):
    """Netgear config flow options handler."""

    def __init__(self):
        """Initialize HACS options flow."""
        self.options = None

    async def async_step_init(self, user_input=None):  # pylint: disable=unused-argument
        """Manage the options."""
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""
        # Home Assistant attaches the config entry after constructing the flow.
        if self.options is None:
            self.options = dict(self.config_entry.options)
        if user_input is not None:
            self.options.update(user_input)
            return await self._update_options()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(x, default=self.options.get(x, True)): bool
                    for x in sorted(PLATFORMS)
                }
            ),
        )

    async def _update_options(self):
        """Update config entry options."""
        return self.async_create_entry(
            title=self.config_entry.data.get(CONF_USERNAME), data=self.options
        )
