"""Services of the Netgear WAX integration: Wi-Fi changes of an original WAX214, applied in one restart."""

import aiohttp
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN

SERVICE_SET_WIFI = "set_wifi"
SERVICE_DISCARD_PENDING = "discard_pending_changes"
SERVICE_ACTIVATE_SAVED = "activate_saved_changes"

POWER_CHOICES = {"full": "0", "half": "1", "quarter": "2"}
_DEVICE = {vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string])}
SET_WIFI_SCHEMA = vol.All(
    vol.Schema({
        **_DEVICE,
        vol.Optional("profile"): vol.All(vol.Coerce(int), vol.Range(min=1, max=8)),
        vol.Optional("name"): cv.string,
        vol.Optional("password"): cv.string,
        vol.Optional("hidden"): cv.boolean,
        vol.Optional("enable_2_4ghz"): cv.boolean,
        vol.Optional("enable_5ghz"): cv.boolean,
        vol.Optional("power_2_4ghz"): vol.In(list(POWER_CHOICES)),
        vol.Optional("power_5ghz"): vol.In(list(POWER_CHOICES)),
    }),
    cv.has_at_least_one_key("name", "password", "hidden", "enable_2_4ghz", "enable_5ghz", "power_2_4ghz", "power_5ghz"),
)
DEVICE_SCHEMA = vol.Schema(_DEVICE)


def _coordinators(hass: HomeAssistant, device_ids, capability):
    registry = dr.async_get(hass)
    coordinators = []
    for device_id in device_ids:
        device = registry.async_get(device_id)
        found = None
        for entry_id in (device.config_entries if device else ()):
            candidate = hass.data.get(DOMAIN, {}).get(entry_id)
            if getattr(getattr(candidate, "client", None), capability, False) is True:
                found = candidate
        if found is None:
            raise ServiceValidationError("This device does not support this service")
        coordinators.append(found)
    return coordinators


async def _run(coordinator, action, what):
    """Run a client call under the coordinator's lock; the client's message is shown, never a secret."""
    try:
        async with coordinator._update_lock:
            result = await action(coordinator.client)
    except (aiohttp.ClientError, ValueError, TimeoutError) as error:
        raise HomeAssistantError(f"{what}: {error}") from error
    await coordinator.async_request_refresh()
    return result


async def async_set_wifi(hass: HomeAssistant, call: ServiceCall) -> None:
    """Change one SSID profile and/or the transmit power; everything is applied with a single Wi-Fi restart."""
    data = call.data
    wanted = {"0": data.get("enable_2_4ghz"), "1": data.get("enable_5ghz")}
    enabled = {band: value for band, value in wanted.items() if value is not None}
    scale = {radio: POWER_CHOICES[data[key]] for radio, key in (("wifi0", "power_2_4ghz"), ("wifi1", "power_5ghz")) if key in data}
    profile = data.get("profile")
    if profile is None and any(key in data for key in ("name", "password", "hidden", "enable_2_4ghz", "enable_5ghz")):
        raise ServiceValidationError("Give the SSID profile number that the name, password, hidden or enable settings are for")
    for coordinator in _coordinators(hass, data["device_id"], "supports_wifi_changes"):
        await _run(coordinator, lambda client: client.async_change_wifi(
            profile, data.get("name"), data.get("password"), data.get("hidden"), enabled, scale), "The Wi-Fi change failed")


async def async_discard_pending(hass: HomeAssistant, call: ServiceCall) -> None:
    """Throw away everything that is staged on the access point and not applied."""
    for coordinator in _coordinators(hass, call.data["device_id"], "supports_wifi_changes"):
        await _run(coordinator, lambda client: client.async_discard_changes(), "The pending changes could not be discarded")


async def async_activate_saved(hass: HomeAssistant, call: ServiceCall) -> None:
    """Restart Wi-Fi to start changes that were saved but did not start (after an apply that did not finish)."""
    for coordinator in _coordinators(hass, call.data["device_id"], "supports_wifi_changes"):
        await _run(coordinator, lambda client: client.async_activate_commit(), "The saved changes could not be started")


def async_register_services(hass: HomeAssistant) -> None:
    async def set_wifi(call: ServiceCall) -> None:
        await async_set_wifi(hass, call)

    async def discard(call: ServiceCall) -> None:
        await async_discard_pending(hass, call)

    async def activate(call: ServiceCall) -> None:
        await async_activate_saved(hass, call)

    async_register_admin_service(hass, DOMAIN, SERVICE_SET_WIFI, set_wifi, schema=SET_WIFI_SCHEMA)
    async_register_admin_service(hass, DOMAIN, SERVICE_DISCARD_PENDING, discard, schema=DEVICE_SCHEMA)
    async_register_admin_service(hass, DOMAIN, SERVICE_ACTIVATE_SAVED, activate, schema=DEVICE_SCHEMA)
