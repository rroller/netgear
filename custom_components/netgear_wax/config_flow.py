"""Adds config flow (UI flow) for Netgear WAX access points"""

import logging
import asyncio
import ipaddress
import re
from typing import TYPE_CHECKING

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

if TYPE_CHECKING:
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .client import NetgearAuthenticationError
from .client_eax15 import NetgearEax15Client
from .client_wac104 import NetgearWac104Client
from .client_wax220 import NetgearWax220Client, NetgearSessionBusyError
from .client_wax214 import NetgearWax214Client, NetgearWax214V2Client
from .client_wax import NetgearWaxClient
from .client_names import normalize_mac
from .const import (
    CONF_FIRMWARE_NOTIFICATIONS,
    CONF_STATUS_INTERVAL,
    CONF_CLIENTS_INTERVAL,
    CONF_FIRMWARE_INTERVAL,
    DEFAULT_STATUS_INTERVAL,
    DEFAULT_CLIENTS_INTERVAL,
    DEFAULT_FIRMWARE_INTERVAL,
    CONF_TRACKED_CLIENTS,
    CONF_DISCONNECT_GRACE,
    DEFAULT_DISCONNECT_GRACE,
    DEVICE_TRACKER,
    BINARY_SENSOR,
    BUTTON,
    SWITCH,
    UPDATE,
    CONF_DEVICE_TYPE,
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
        self._device_type = "wax"
        self._errors = {}
        self._discovered_address = None
        self._discovered_mac = None
        self._discovered_port = 443
        self._discovered_family = "wax"
        self._scan_protocol = "https"
        self._scan_subnet = ""
        self._scan_task = None
        self._scan_results = {}
        self._scan_models = {}
        self._scan_failed = False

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
        try:
            if discovery_info.hostname.lower().startswith("wac104"):
                model = await self._async_probe_access_point(address, 80, "http")
                self._discovered_port = 80
                self._discovered_family = "wac104"
            else:
                model = await self._async_probe_access_point(address, 443)
        except (aiohttp.ClientError, TimeoutError):
            return self.async_abort(reason="cannot_connect")
        if model is None:
            return self.async_abort(reason="not_supported")
        self._discovered_family = self._family_for_model(model)
        self._discovered_address = address
        self._discovered_mac = mac
        self.context["title_placeholders"] = {
            "name": discovery_info.hostname or address
        }
        return await self.async_step_user()

    async def _async_probe_access_point(self, address, port, protocol="https"):
        """Identify an AP without credentials or following redirects."""
        session = async_get_clientsession(self.hass, verify_ssl=False)
        content = await self._async_read_probe_page(
            session,
            protocol,
            address,
            port,
            "/currentsetting.htm" if protocol == "http" else "",
        )
        if content is None:
            return None
        if protocol == "http":
            return (
                "WAC104"
                if re.search(
                    r"^Model\s*=\s*WAC104\s*$",
                    content.decode("utf-8", errors="replace"),
                    re.M | re.I,
                )
                else None
            )
        model = self._match_probe_title(content)
        if model is None and b"sysauth.htm" in content.lower():
            # Fetch only the known local login page; never follow a supplied URL.
            content = await self._async_read_probe_page(
                session, protocol, address, port, "/sysauth.htm"
            )
            model = self._match_probe_title(content) if content is not None else None
        return model

    @staticmethod
    async def _async_read_probe_page(session, protocol, address, port, path):
        async with session.get(
            URL.build(scheme=protocol, host=address, port=port, path=path),
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=3),
        ) as response:
            response.raise_for_status()
            if response.status != 200:
                return None
            content = bytearray()
            while len(content) < 32768:
                chunk = await response.content.read(min(4096, 32768 - len(content)))
                if not chunk:
                    break
                content.extend(chunk)
                if b"</title>" in content.lower():
                    break
            return bytes(content)

    @staticmethod
    def _match_probe_title(content):
        match = re.search(
            r"<title>\s*NETGEAR\s+((?:WAX6|WAC5|WBE7)(?:\d{2}|xx)[a-z]*|WAX214(?:v2)?|WAX220)\s*</title>",
            content.decode("utf-8", errors="replace"),
            re.I,
        )
        return match[1] if match else None

    @staticmethod
    def _family_for_model(model):
        return {
            "WAC104": "wac104",
            "WAX214V2": "wax214v2",
            "WAX214": "wax214",
            "WAX220": "wax220",
        }.get(model.upper(), "wax")

    async def async_step_manual(self, user_input=None):
        """Enter an AP address and credentials manually."""
        return await self._show_config_form(user_input)

    def _scan_schema(self, user_input=None):
        """Preserve the selected network and port on scan form errors."""
        values = user_input or {}
        return vol.Schema(
            {
                vol.Required(
                    "subnet", default=values.get("subnet", self._scan_subnet)
                ): str,
                vol.Required(
                    "protocol", default=values.get("protocol", self._scan_protocol)
                ): vol.In({"https": "HTTPS (WAX/WAC5xx/WBE)", "http": "HTTP (WAC104)"}),
                vol.Required(
                    CONF_PORT, default=values.get(CONF_PORT, self._discovered_port)
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            }
        )

    async def async_step_scan(self, user_input=None):
        """Ask the user which private IPv4 subnet and HTTPS port to scan."""
        errors = {}
        if user_input is not None:
            try:
                network = ipaddress.ip_network(user_input["subnet"], strict=False)
                if (
                    network.version != 4
                    or network.num_addresses > 256
                    or not network.is_private
                ):
                    raise ValueError
            except ValueError:
                errors["subnet"] = "invalid_subnet"
            else:
                self._scan_protocol = user_input.get("protocol", "https")
                self._scan_subnet = str(network)
                self._discovered_port = int(user_input[CONF_PORT])
                self._scan_results = {}
                self._scan_task = None
                self._scan_failed = False
                return await self.async_step_scan_progress()
        return self.async_show_form(
            step_id="scan", data_schema=self._scan_schema(user_input), errors=errors
        )

    async def _async_scan(self):
        """Probe at most 16 hosts at a time and cancel all probes on flow abort."""
        semaphore = asyncio.Semaphore(16)
        known = {
            entry.data.get(CONF_ADDRESS) for entry in self._async_current_entries()
        }

        async def probe(address):
            async with semaphore:
                try:
                    if self._scan_protocol == "http":
                        model = await self._async_probe_access_point(
                            address, self._discovered_port, "http"
                        )
                    else:
                        model = await self._async_probe_access_point(
                            address, self._discovered_port
                        )
                except (aiohttp.ClientError, TimeoutError):
                    return None
                return (address, model) if model else None

        tasks = [
            asyncio.create_task(probe(str(host)))
            for host in ipaddress.ip_network(self._scan_subnet).hosts()
            if str(host) not in known
        ]
        try:
            found = await asyncio.gather(*tasks)
            results = {}
            self._scan_models = {}
            for item in found:
                if item is not None:
                    address, model = item
                    results[address] = f"{model} — {address}"
                    self._scan_models[address] = model
            return results
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def async_step_scan_progress(self, user_input=None):
        """Keep the configuration UI responsive while the user-requested scan runs."""
        if self._scan_task is None:
            self._scan_task = self.hass.async_create_background_task(
                self._async_scan(), "netgear_wax find access points"
            )
        if not self._scan_task.done():
            return self.async_show_progress(
                step_id="scan_progress",
                progress_action="scan",
                description_placeholders={"subnet": self._scan_subnet},
                progress_task=self._scan_task,
            )
        try:
            self._scan_results = self._scan_task.result()
        except asyncio.CancelledError:
            return self.async_abort(reason="scan_cancelled")
        except Exception:
            _LOGGER.debug("Access point scan failed", exc_info=True)
            self._scan_failed = True
        return self.async_show_progress_done(next_step_id="scan_select")

    async def async_step_scan_select(self, user_input=None):
        """Select one discovered AP, then ask for its administrator credentials."""
        if self._scan_failed or not self._scan_results:
            return self.async_show_form(
                step_id="scan",
                data_schema=self._scan_schema(),
                errors={"base": "scan_failed" if self._scan_failed else "no_devices"},
            )
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            if address not in self._scan_results:
                return self.async_abort(reason="not_supported")
            self._discovered_address = address
            self._discovered_family = self._family_for_model(
                self._scan_models.get(
                    address, "WAC104" if self._scan_protocol == "http" else ""
                )
            )
            return await self._show_config_form(None)
        return self.async_show_form(
            step_id="scan_select",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(self._scan_results)}
            ),
        )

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

        if user_input is not None:
            self._device_type = user_input.get(CONF_DEVICE_TYPE, "wax")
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

        if self._discovered_address:
            return await self._show_config_form(None)
        return self.async_show_menu(step_id="user", menu_options=["scan", "manual"])

    async def async_step_reconfigure(self, user_input=None):
        """Change the connection while preserving the device and entities."""
        return await self._async_edit_connection("reconfigure", user_input)

    async def async_step_reauth(self, entry_data):
        """Recover from rejected credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        return await self._async_edit_connection("reauth_confirm", user_input)

    async def _async_edit_connection(self, step, user_input):
        reauth = step == "reauth_confirm"
        entry = self._get_reauth_entry() if reauth else self._get_reconfigure_entry()
        self._errors = {}
        self._device_type = entry.data.get(CONF_DEVICE_TYPE, "wax")
        values = {**entry.data, **(user_input or {})}
        if user_input is not None:
            values[CONF_PASSWORD] = (
                user_input.get(CONF_PASSWORD) or entry.data[CONF_PASSWORD]
            )
            result = await self._test_credentials(
                values[CONF_USERNAME],
                values[CONF_PASSWORD],
                values[CONF_ADDRESS],
                values[CONF_PORT],
            )
            if result is not None:
                mac = normalize_mac(result["mac"])
                if mac != normalize_mac(
                    entry.data.get(CONF_MAC) or entry.unique_id or ""
                ):
                    self._errors["base"] = "wrong_device"
                else:
                    listeners = bool(entry.update_listeners)
                    changed = self.hass.config_entries.async_update_entry(
                        entry, data={**values, CONF_MAC: result["mac"]}, unique_id=mac
                    )
                    if not listeners or not changed:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
                    return self.async_abort(
                        reason=(
                            "reauth_successful" if reauth else "reconfigure_successful"
                        )
                    )
        schema = {
            vol.Required(CONF_USERNAME, default=values[CONF_USERNAME]): str,
            (
                vol.Required(CONF_PASSWORD) if reauth else vol.Optional(CONF_PASSWORD)
            ): str,
        }
        if not reauth:
            schema.update(
                {
                    vol.Required(CONF_ADDRESS, default=values[CONF_ADDRESS]): str,
                    vol.Required(CONF_PORT, default=int(values[CONF_PORT])): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            )
        return self.async_show_form(
            step_id=step, data_schema=vol.Schema(schema), errors=self._errors
        )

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
                    vol.Required(
                        CONF_DEVICE_TYPE,
                        default=(user_input or {}).get(
                            CONF_DEVICE_TYPE, self._discovered_family
                        ),
                    ): vol.In(
                        {
                            "wax": "WAX / WAC5xx / WBE",
                            "wac104": "WAC104 (HTTP)",
                            "wax220": "WAX220 (experimental, HTTPS, read-only)",
                            "wax214": "WAX214 original (experimental, HTTPS)",
                            "wax214v2": "WAX214v2 (experimental, HTTPS, read-only)",
                            "eax15": "EAX15 extender (experimental, HTTP port 80 or HTTPS port 443)",
                        }
                    ),
                    vol.Required(CONF_USERNAME, default="admin"): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Required(
                        CONF_ADDRESS,
                        default=(user_input or {}).get(
                            CONF_ADDRESS, self._discovered_address or ""
                        ),
                    ): str,
                    vol.Required(
                        CONF_PORT,
                        default=str(
                            (user_input or {}).get(CONF_PORT, self._discovered_port)
                        ),
                    ): str,
                }
            ),
            errors=self._errors,
        )

    async def _test_credentials(self, username, password, address, port):
        """Return true if credentials is valid."""
        # Reject full URLs before constructing a client; URL.build needs a host.
        try:
            host = URL.build(scheme="https", host=address, port=int(port)).host
            if (
                not host
                or any(char in address for char in "/?#@")
                or not 1 <= int(port) <= 65535
            ):
                raise ValueError
        except (ValueError, TypeError):
            self._errors["base"] = "invalid_address"
            return None
        session_kwargs = (
            {"cookie_jar": aiohttp.DummyCookieJar()}
            if self._device_type in ("wax220", "wax214", "wax214v2", "eax15")
            else {}
        )
        session = async_create_clientsession(
            self.hass, verify_ssl=False, **session_kwargs
        )
        client_class = {
            "wac104": NetgearWac104Client,
            "wax220": NetgearWax220Client,
            "wax214": NetgearWax214Client,
            "wax214v2": NetgearWax214V2Client,
            "eax15": NetgearEax15Client,
        }.get(self._device_type, NetgearWaxClient)
        client = client_class(username, password, address, port, session)
        stage = "login"
        try:
            await client.async_login()
            stage = "reading device state"
            state = await client.async_get_state()
            if state is None or not state.mac_address:
                raise ValueError("Device state did not include a MAC address")
            return {"mac": state.mac_address, "name": state.device_name}
        except NetgearSessionBusyError:
            self._errors["base"] = "session_busy"
        except NetgearAuthenticationError:
            self._errors["base"] = "auth"
        except aiohttp.ClientResponseError as exception:
            self._errors["base"] = (
                "auth"
                if stage == "login" and exception.status in (401, 403)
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
        errors = {}
        values = {**self.options, **(user_input or {})}
        client_class = {
            "wac104": NetgearWac104Client,
            "wax220": NetgearWax220Client,
            "wax214": NetgearWax214Client,
            "wax214v2": NetgearWax214V2Client,
            "eax15": NetgearEax15Client,
        }.get(self.config_entry.data.get(CONF_DEVICE_TYPE, "wax"), NetgearWaxClient)
        unsupported = set()
        platform_capabilities = (
            (BINARY_SENSOR, ("supports_extender_metrics",)),
            (BUTTON, ("supports_reboot",)),
            (SWITCH, ("supports_ssid_control", "supports_led_control")),
            (UPDATE, ("supports_firmware",)),
        )
        for platform, capabilities in platform_capabilities:
            if not any(
                getattr(client_class, capability, False) for capability in capabilities
            ):
                unsupported.add(platform)
        if not (
            client_class.supports_ssid_control
            or getattr(client_class, "supports_led_control", False)
        ):
            unsupported.add(SWITCH)
        intervals = {
            CONF_STATUS_INTERVAL: (DEFAULT_STATUS_INTERVAL, 10, 3600),
            CONF_CLIENTS_INTERVAL: (DEFAULT_CLIENTS_INTERVAL, 30, 86400),
            CONF_FIRMWARE_INTERVAL: (DEFAULT_FIRMWARE_INTERVAL, 300, 604800),
        }
        if not client_class.supports_firmware:
            intervals.pop(CONF_FIRMWARE_INTERVAL)
        if user_input is not None:
            selected = [
                normalize_mac(mac) for mac in values.get(CONF_TRACKED_CLIENTS, [])
            ]
            if any(
                not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac)
                for mac in selected
            ):
                errors[CONF_TRACKED_CLIENTS] = "invalid_mac"
            if values.get(DEVICE_TRACKER, False):
                if not selected:
                    errors[CONF_TRACKED_CLIENTS] = "no_clients_selected"
                entries = getattr(
                    self.hass.config_entries, "async_entries", lambda domain: []
                )(DOMAIN)
                for entry in entries:
                    if (
                        entry.entry_id == self.config_entry.entry_id
                        or not entry.options.get(DEVICE_TRACKER, False)
                    ):
                        continue
                    if set(selected) & {
                        normalize_mac(mac)
                        for mac in entry.options.get(CONF_TRACKED_CLIENTS, [])
                    }:
                        errors[CONF_TRACKED_CLIENTS] = "already_tracked"
            if CONF_TRACKED_CLIENTS in user_input:
                user_input = {
                    **user_input,
                    CONF_TRACKED_CLIENTS: list(dict.fromkeys(selected)),
                }
            status = values.get(CONF_STATUS_INTERVAL, DEFAULT_STATUS_INTERVAL)
            for key in intervals.keys() - {CONF_STATUS_INTERVAL}:
                if values.get(key, intervals[key][0]) < status:
                    errors[key] = "interval_too_short"
            if not errors:
                self.options.update(user_input)
                return await self._update_options()
        schema = {
            vol.Required(x, default=values.get(x, x != DEVICE_TRACKER)): bool
            for x in sorted(set(PLATFORMS) - unsupported)
        }
        known = {}
        for coordinator in self.hass.data.get(DOMAIN, {}).values():
            if getattr(coordinator, "_presence_source", False) is not True:
                continue
            for client in coordinator.get_wireless_clients():
                mac = normalize_mac(client.mac_address)
                known[mac] = f"{client.hostname or mac} — {mac}"
        for mac in values.get(CONF_TRACKED_CLIENTS, []):
            known.setdefault(mac, mac)
        schema[
            vol.Optional(
                CONF_TRACKED_CLIENTS, default=values.get(CONF_TRACKED_CLIENTS, [])
            )
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    {"value": mac, "label": label}
                    for mac, label in sorted(known.items())
                ],
                multiple=True,
                custom_value=True,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
        schema[
            vol.Required(
                CONF_DISCONNECT_GRACE,
                default=values.get(CONF_DISCONNECT_GRACE, DEFAULT_DISCONNECT_GRACE),
            )
        ] = vol.All(vol.Coerce(int), vol.Range(min=0, max=3600))
        if client_class.supports_firmware:
            schema[
                vol.Required(
                    CONF_FIRMWARE_NOTIFICATIONS,
                    default=values.get(CONF_FIRMWARE_NOTIFICATIONS, True),
                )
            ] = bool
        schema.update(
            {
                vol.Required(key, default=values.get(key, default)): vol.All(
                    vol.Coerce(int), vol.Range(min=minimum, max=maximum)
                )
                for key, (default, minimum, maximum) in intervals.items()
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=vol.Schema(schema), errors=errors
        )

    async def _update_options(self):
        """Update config entry options."""
        return self.async_create_entry(
            title=self.config_entry.data.get(CONF_USERNAME), data=self.options
        )
