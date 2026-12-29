"""Services of the Netgear WAX integration: EAX15 extender controls and original WAX214 Wi-Fi changes."""

import re

import aiohttp
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .client_names import normalize_mac
from .const import DOMAIN

SERVICE_SET_CLIENT_ACCESS = "set_client_access"
SET_CLIENT_ACCESS_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
        vol.Required("mac_address"): cv.string,
        vol.Required("blocked"): cv.boolean,
        vol.Optional("network", default="main"): vol.In(["main", "guest"]),
    }
)

SERVICE_SET_GUEST_WIFI = "set_guest_wifi"
SET_GUEST_WIFI_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("band"): vol.In(["2.4GHz", "5GHz", "both"]),
            vol.Optional("name"): cv.string,
            vol.Optional("password"): cv.string,
        }
    ),
    cv.has_at_least_one_key("name", "password"),
)

SERVICE_SET_WIFI = "set_wifi"
SERVICE_DISCARD_PENDING = "discard_pending_changes"
SERVICE_ACTIVATE_SAVED = "activate_saved_changes"

POWER_CHOICES = {"full": "0", "half": "1", "quarter": "2"}
_DEVICE = {vol.Required("device_id"): vol.All(cv.ensure_list, [cv.string])}
SET_WIFI_SCHEMA = vol.All(
    vol.Schema(
        {
            **_DEVICE,
            vol.Optional("profile"): vol.All(vol.Coerce(int), vol.Range(min=1, max=8)),
            vol.Optional("name"): cv.string,
            vol.Optional("password"): cv.string,
            vol.Optional("hidden"): cv.boolean,
            vol.Optional("enable_2_4ghz"): cv.boolean,
            vol.Optional("enable_5ghz"): cv.boolean,
            vol.Optional("power_2_4ghz"): vol.In(list(POWER_CHOICES)),
            vol.Optional("power_5ghz"): vol.In(list(POWER_CHOICES)),
        }
    ),
    cv.has_at_least_one_key(
        "name",
        "password",
        "hidden",
        "enable_2_4ghz",
        "enable_5ghz",
        "power_2_4ghz",
        "power_5ghz",
    ),
)
DEVICE_SCHEMA = vol.Schema(_DEVICE)


def _device_entry_ids(hass, registry, device):
    """Ids of this integration's config entries the device belongs to.

    Asks the registry which devices each entry owns instead of reading the deprecated
    ``DeviceEntry.config_entries``; a device shared with another integration still counts.
    """
    if device is None:
        return ()
    return tuple(
        entry_id
        for entry_id in hass.data.get(DOMAIN, {})
        if any(
            owned.id == device.id
            for owned in dr.async_entries_for_config_entry(registry, entry_id)
        )
    )


def _coordinators(
    hass, device_ids, attribute, message="This device does not support this service"
):
    registry = dr.async_get(hass)
    coordinators = []
    for device_id in device_ids:
        device = registry.async_get(device_id)
        found = None
        for entry_id in _device_entry_ids(hass, registry, device):
            candidate = hass.data.get(DOMAIN, {}).get(entry_id)
            if getattr(getattr(candidate, "client", None), attribute, False) is True:
                found = candidate
        if found is None:
            raise ServiceValidationError(message)
        coordinators.append(found)
    return coordinators


async def async_set_guest_wifi(hass: HomeAssistant, call: ServiceCall) -> None:
    """Change the guest network name and/or passphrase of one band. Neither value is ever logged."""
    coordinators = _coordinators(
        hass,
        call.data["device_id"],
        "supports_guest_control",
        "This device cannot change guest Wi-Fi",
    )
    for coordinator in coordinators:
        try:
            async with coordinator._update_lock:
                await coordinator.client.async_set_guest_wifi(
                    call.data["band"], call.data.get("name"), call.data.get("password")
                )
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError(
                f"The guest Wi-Fi could not be changed: {error}"
            ) from error
        await coordinator.async_request_refresh()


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
    scale = {
        radio: POWER_CHOICES[data[key]]
        for radio, key in (("wifi0", "power_2_4ghz"), ("wifi1", "power_5ghz"))
        if key in data
    }
    profile = data.get("profile")
    if profile is None and any(
        key in data
        for key in ("name", "password", "hidden", "enable_2_4ghz", "enable_5ghz")
    ):
        raise ServiceValidationError(
            "Give the SSID profile number that the name, password, hidden or enable settings are for"
        )
    for coordinator in _coordinators(hass, data["device_id"], "supports_wifi_changes"):
        await _run(
            coordinator,
            lambda client: client.async_change_wifi(
                profile,
                data.get("name"),
                data.get("password"),
                data.get("hidden"),
                enabled,
                scale,
            ),
            "The Wi-Fi change failed",
        )


async def async_discard_pending(hass: HomeAssistant, call: ServiceCall) -> None:
    """Throw away everything that is staged on the access point and not applied."""
    for coordinator in _coordinators(
        hass, call.data["device_id"], "supports_wifi_changes"
    ):
        await _run(
            coordinator,
            lambda client: client.async_discard_changes(),
            "The pending changes could not be discarded",
        )


async def async_activate_saved(hass: HomeAssistant, call: ServiceCall) -> None:
    """Restart Wi-Fi to start changes that were saved but did not start (after an apply that did not finish)."""
    for coordinator in _coordinators(
        hass, call.data["device_id"], "supports_wifi_changes"
    ):
        await _run(
            coordinator,
            lambda client: client.async_activate_commit(),
            "The saved changes could not be started",
        )


async def async_set_client_access(hass: HomeAssistant, call: ServiceCall) -> None:
    """Block or allow one client on the selected extenders."""
    mac = normalize_mac(call.data["mac_address"])
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise ServiceValidationError("That is not a valid MAC address")
    registry = dr.async_get(hass)
    coordinators = []
    for device_id in call.data["device_id"]:
        device = registry.async_get(device_id)
        found = None
        for entry_id in _device_entry_ids(hass, registry, device):
            candidate = hass.data.get(DOMAIN, {}).get(entry_id)
            if (
                getattr(
                    getattr(candidate, "client", None), "supports_client_access", False
                )
                is True
            ):
                found = candidate
        if found is None:
            raise ServiceValidationError("This device cannot block clients")
        coordinators.append(found)
    for coordinator in coordinators:
        try:
            async with coordinator._update_lock:
                await coordinator.client.async_set_client_blocked(
                    mac, call.data["blocked"], call.data["network"]
                )
        except (aiohttp.ClientError, ValueError, TimeoutError) as error:
            raise HomeAssistantError(
                f"The client could not be {'blocked' if call.data['blocked'] else 'allowed'}: {error}"
            ) from error
        await coordinator.async_request_refresh()


def async_register_services(hass: HomeAssistant) -> None:
    """Register every service as an administrator service: each one changes the network."""

    async def block_or_allow(call: ServiceCall) -> None:
        await async_set_client_access(hass, call)

    async def guest_wifi(call: ServiceCall) -> None:
        await async_set_guest_wifi(hass, call)

    async def set_wifi(call: ServiceCall) -> None:
        await async_set_wifi(hass, call)

    async def discard(call: ServiceCall) -> None:
        await async_discard_pending(hass, call)

    async def activate(call: ServiceCall) -> None:
        await async_activate_saved(hass, call)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_CLIENT_ACCESS,
        block_or_allow,
        schema=SET_CLIENT_ACCESS_SCHEMA,
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_SET_GUEST_WIFI, guest_wifi, schema=SET_GUEST_WIFI_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_SET_WIFI, set_wifi, schema=SET_WIFI_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_DISCARD_PENDING, discard, schema=DEVICE_SCHEMA
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_ACTIVATE_SAVED, activate, schema=DEVICE_SCHEMA
    )
