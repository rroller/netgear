"""Repairs flow: take over the web session of an EAX15 on request.

The EAX15 allows one administrator session at a time. While another one is open Home Assistant
cannot log in, so a Repairs issue asks whether to end that session. Nothing is ever ended without
a deliberate confirmation.
"""

import asyncio

import aiohttp
import voluptuous as vol
from aiohttp import DummyCookieJar
from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .client import NetgearAuthenticationError
from .client_eax15 import NetgearEax15Client
from .const import (
    CONF_ADDRESS,
    CONF_DEVICE_TYPE,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    DOMAIN,
)

# RuntimeError: a connection whose network session was closed under it ("Session is closed").
READ_ERRORS = (aiohttp.ClientError, ValueError, TimeoutError, RuntimeError)


def session_issue_id(entry_id):
    """The id of the Repairs issue that stands for another administrator blocking one access point."""
    return f"session_busy_{entry_id}"


async def async_create_fix_flow(hass, issue_id, data):
    """Create the fix flow of a session-busy issue."""
    return SessionBusyRepairFlow((data or {}).get("entry_id", ""))


class SessionBusyRepairFlow(RepairsFlow):
    """Another administrator is logged in to the access point's web page, so Home Assistant cannot log in.

    Taking the session over ends theirs at once, so it is only ever done after a deliberate confirmation.
    Closing the dialog changes nothing, and the issue goes away by itself once the other session is gone.
    """

    def __init__(self, entry_id):
        self._entry_id = entry_id

    def _coordinator(self):
        """The connection of an entry that is set up. An entry that waits to be set up again has none that can be trusted:
        whatever a failed attempt left behind may be closed, so such an entry is handled with a one-off connection.
        """
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return None
        return self.hass.data.get(DOMAIN, {}).get(self._entry_id)

    def _name(self):
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        return getattr(entry, "title", None) or "the access point"

    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm()

    def _entry(self):
        """The config entry, when it is an EAX15 (the only family with a session to take over)."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.data.get(CONF_DEVICE_TYPE) != "eax15":
            return None
        return entry

    async def async_step_confirm(self, user_input=None):
        coordinator = self._coordinator()
        if coordinator is None:
            # The entry waits for its next set-up attempt, so no connection exists: use the saved settings.
            if self._entry() is None:
                return self.async_abort(reason="not_available")
        elif not getattr(coordinator.client, "supports_session_takeover", False):
            return self.async_abort(reason="not_available")
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={"name": self._name()},
            )
        if coordinator is None:
            return await self._take_over_waiting_entry(self._entry())
        try:
            async with coordinator._update_lock:
                await coordinator.client.async_take_over()
        except READ_ERRORS as error:
            return self.async_abort(
                reason="takeover_failed",
                description_placeholders={"error": str(error) or "no answer"},
            )
        await coordinator.async_refresh()  # clears the issue by itself when it works
        if not coordinator.last_update_success:
            return self.async_abort(
                reason="takeover_failed",
                description_placeholders={
                    "error": "the access point did not answer after the take-over"
                },
            )
        return self.async_create_entry(data={})

    async def _take_over_waiting_entry(self, entry):
        """Take the session over for an entry that is not set up: end the other session, release ours, set the entry up.

        The extender has one administrator session, so the session taken here is given up at once; the entry then
        logs in by itself like any other start.
        """
        session = async_create_clientsession(
            self.hass, verify_ssl=False, auto_cleanup=False, cookie_jar=DummyCookieJar()
        )
        client = NetgearEax15Client(
            entry.data.get(CONF_USERNAME),
            entry.data.get(CONF_PASSWORD),
            entry.data.get(CONF_ADDRESS),
            int(entry.data.get(CONF_PORT)),
            session,
        )
        try:
            async with asyncio.timeout(60):
                await client.async_take_over()
                await client.async_logout()
        except (*READ_ERRORS, NetgearAuthenticationError) as error:
            return self.async_abort(
                reason="takeover_failed",
                description_placeholders={"error": str(error) or "no answer"},
            )
        finally:
            session.detach()
        self.hass.config_entries.async_schedule_reload(self._entry_id)
        return self.async_create_entry(data={})
