"""Experimental read-only adapters for original WAX214 and WAX214v2."""

import asyncio
import hashlib
import json
import logging
import re
import time
from html import unescape

import aiohttp

from .client import DeviceState, NetgearAuthenticationError
from .client_names import normalize_mac
from .uptime import parse_uptime
from .wax_metrics import (
    LED_NAMES,
    advance_counter,
    led_form,
    parse_leds,
    parse_bandwidth,
    parse_bandwidth_samples,
    parse_cpu,
    parse_memory,
    parse_networks,
    parse_radios_and_clients,
    valid_interface,
)
from .wax_pending import (
    expected_hidden,
    expected_names,
    expected_runtime,
    expected_scale,
    parse_changes,
)
from .wax_ssid import (
    BANDS,
    RADIOS,
    flag_form,
    hidden_delta_ok,
    hide_form,
    parse_hidden,
    parse_power_scale,
    parse_security_mode,
    parse_ssid_config,
    password_delta_ok,
    password_form,
    rename_delta_ok,
    rename_form,
    scale_delta_ok,
    scale_form,
    staged_delta_ok,
)
from .client_wax220 import (
    NetgearWax220Client,
    NetgearSessionBusyError,
    _Identity,
    _SessionExpired,
    _js_string,
)

_LOGGER = logging.getLogger(__package__)

METRICS_TIMEOUT = 3
METRIC_REQUEST_TIMEOUT = 1
LED_REFRESH_INTERVAL = 300
LED_REQUEST_TIMEOUT = 3
# The restart form also holds a factory-reset button, so ONLY this one field is ever sent.
REBOOT_FIELDS = {"reboot": "Reboot the device"}
# Applying: "saveapply" only commits the configuration. The page it returns then asks the AP to restart
# services (servicectl) and polls until it says "finish". Which services depends on what changed
# (for example only "wireless" for a name or password), so the request is read from the reply. Only these
# service names are ever sent; if the reply names none, the DHCP and Wireless restart that every earlier
# apply used is sent, so that committed changes are never left inactive.
RESTART_PATTERN = re.compile(r"servicectl/restart/([A-Za-z0-9_,]+)")
RESTART_SERVICES = frozenset({"dhcp", "wireless", "network"})
RESTART_DEFAULT = "dhcp,wireless"
APPLY_POLL_INTERVAL = 1
APPLY_FINISH_TIMEOUT = 180
APPLY_CONFIRM_INTERVAL = 2
APPLY_CONFIRM_TIMEOUT = 120
SSID_REQUEST_TIMEOUT = 6  # a read that checks the result of an apply


class NetgearWax214V2Client(NetgearWax220Client):
    """WAX214v2 V1.0.2.5 uses the inspected WAX220 CGI protocol."""

    model_name = "WAX214v2"


class NetgearWax214Client(NetgearWax220Client):
    """Original WAX214 V2.1.1.3 uses LuCI cookies and a stok URL token."""

    model_name = "WAX214"
    login_paths = ("/", "/sysauth.htm", "/cgi-bin/luci", "/cgi-bin/luci/")
    login_redirect_prefix = "/cgi-bin/luci/;stok="

    # Extra read-only diagnostics (memory, CPU, traffic, per-SSID, per-radio and per-client data).
    supports_metrics = True
    # The four status LEDs can be switched; the AP applies a change immediately.
    supports_led_control = True
    # A restart can be requested (it disconnects every client), so the button starts disabled.
    supports_reboot = True
    reboot_enabled_by_default = False
    # One SSID profile and the radios' transmit power can be changed in a single apply (async_change_wifi).
    supports_wifi_changes = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stok = ""
        self.metrics = {
            "memory": None,
            "cpu": None,
            "radios": {},
            "clients": {},
            "networks": {},
            "traffic": {},
        }
        self._traffic_raw = {}
        self._traffic_samples = {}
        self._traffic_timestamps = {}
        self._traffic_reset_pending = set()
        self._traffic_state = {}
        self._last_uptime = None
        self.leds = {}
        self._leds_read_at = None
        self._led_trackers = 0
        # The configured SSID profiles (staged values included), and what this integration staged itself.
        self.ssid_config = None
        self._our_changes = set()
        # Changes that were saved (committed) but whose Wi-Fi restart did not complete: None, or
        # {"services": "dhcp,wireless", "expected": {slot: live}}. Cleared only when the restart has
        # finished and the running state has followed. Kept in memory only: a restart of Home Assistant forgets it.
        self.inactive_commit = None

    async def _request(self, *args, **kwargs):
        # aiohttp exceptions can embed the session-bearing URL. Do not allow
        # that URL to reach coordinator/config-flow debug tracebacks.
        try:
            return await super()._request(*args, **kwargs)
        except aiohttp.ClientError:
            raise aiohttp.ClientError("WAX214 management request failed") from None

    def _path(self, suffix):
        if not self._stok:
            raise ValueError("WAX214 session token is missing")
        return f"/cgi-bin/luci/;stok={self._stok}/admin/{suffix}"

    async def async_login(self):
        self._logged_in = False
        self._stok = ""
        self._cookies = {"is_login": "1"}
        # Stock sysauth.htm hashes the UTF-8 password with a trailing newline.
        password = hashlib.md5(
            (self._password + "\n").encode("utf-8"), usedforsecurity=False
        ).hexdigest()
        try:
            document = await self._request(
                "/cgi-bin/luci",
                data={
                    "username": self._username,
                    "password": password,
                    "agree": "1",
                    "agree_info": "on",
                },
                login=True,
            )
        except _SessionExpired:
            raise ValueError("WAX214 login returned without a session") from None
        headers = self._last_response_headers
        location = headers.get("Location", "")
        if "multi_login" in location or "multi_login" in document:
            raise NetgearSessionBusyError(
                "WAX214 already has an administrator session; log out of its web UI"
            )
        cookie_headers = (
            headers.getall("Set-Cookie", [])
            if hasattr(headers, "getall")
            else [headers.get("Set-Cookie", "")]
        )
        matches = re.findall(
            r"[;/]stok=([a-fA-F0-9]{16,128})(?=[/;\s]|$)",
            "\n".join([location, *cookie_headers]),
        )
        if not self._cookies.get("sysauth") or not matches:
            if re.search(r"Invalid (?:username or )?password!", document, re.I):
                raise NetgearAuthenticationError("WAX214 rejected credentials")
            raise ValueError(
                "WAX214 login did not return a sysauth cookie and session token"
            )
        self._stok = matches[0]
        self._logged_in = True

    async def _read_state(self):
        document = await self._request(self._path("status/overview"))
        if _js_string(document, "model_name") != self.model_name:
            raise ValueError("The selected device is not an original WAX214")
        fields = _Identity(document).fields
        mac = normalize_mac(
            fields.get("lan_mac_text", "") or fields.get("lan1_mac_text", "")
        )
        firmware = _js_string(document, "firmwareVersion").strip()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac) or firmware in (
            "",
            "?",
        ):
            raise ValueError("WAX214 status is missing device identity")
        await self._read_metrics()
        if self._led_trackers:
            await self._read_leds()
        # repSpecHTML only decodes the server-escaped string; never execute JS.
        name_document = re.sub(
            r"\bSystemName\s*=\s*repSpecHTML\(\s*", "SystemName = ", document
        )
        self._state = DeviceState(
            uptime_seconds=await self._optional_uptime(),
            model=self.model_name,
            device_name=unescape(_js_string(name_document, "SystemName"))
            or self.model_name,
            mac_address=mac,
            serial_number=fields.get("Device_Serial_Number_text", "").strip(),
            firmware_version=firmware,
            total_number_of_devices=self._client_count,
            stats={},
        )
        self._apply_traffic(self._state.uptime_seconds)
        return self._state

    async def _read_uptime(self, script=None):
        result = json.loads(
            await self._request(self._path("status/overview") + "?status=2")
        )
        # status=2 also carries memory counters; keep them for the diagnostic sensors.
        self.metrics["memory"] = parse_memory(result)
        return parse_uptime(result.get("uptime")) if isinstance(result, dict) else None

    async def _read_metrics(self):
        """Bound all optional diagnostics together, leaving time for identity/uptime."""
        self.metrics["cpu"] = None
        self._traffic_raw = {}
        self._traffic_samples = {}
        try:
            async with asyncio.timeout(METRICS_TIMEOUT):
                await self._read_cpu()
                await self._read_traffic()
        except (
            aiohttp.ClientError,
            ValueError,
            TypeError,
            OverflowError,
            TimeoutError,
        ):
            pass

    def track_leds(self):
        """Start reading the LED states (an LED switch is enabled)."""
        self._led_trackers += 1

    def untrack_leds(self):
        """Stop reading the LED states when the last LED switch goes away."""
        self._led_trackers = max(0, self._led_trackers - 1)

    async def _read_leds(self):
        """Read the optional LED states every few minutes; the page is large."""
        now = time.monotonic()
        if (
            self._leds_read_at is not None
            and now - self._leds_read_at < LED_REFRESH_INTERVAL
        ):
            return
        try:
            async with asyncio.timeout(LED_REQUEST_TIMEOUT):
                leds = parse_leds(
                    await self._request(self._path("network/diagnostics"))
                )
        except (aiohttp.ClientError, ValueError, TimeoutError):
            return
        if leds is not None:
            self.leds = leds
            self._leds_read_at = now

    async def async_set_led(self, name, on):
        """Switch one status LED. Raises unless the AP confirms the change."""
        if name not in LED_NAMES:
            raise ValueError("Unknown WAX214 LED")
        await self._authenticated_read(lambda: self._write_led(name, bool(on)))

    async def _write_led(self, name, on):
        page = self._path("network/diagnostics")
        # Start from the AP's own current state so the other LEDs are never overwritten.
        leds = parse_leds(await self._request(page))
        if leds is None:
            raise ValueError("WAX214 LED state could not be read")
        # The page's Apply button first asks the AP to accept the next form post.
        await self._request(self._path("system/ajax_setCsrf"))
        await self._request(
            self._path("network/diag_led"),
            data=led_form(leds, name, on),
            allowed_redirect=page,
        )
        confirmed = parse_leds(await self._request(page))
        if confirmed is None or confirmed[name] != on:
            raise ValueError("WAX214 did not confirm the LED change")
        self.leds = confirmed
        self._leds_read_at = time.monotonic()

    async def _read_ssid_config(self):
        slots = parse_ssid_config(
            await self._request(self._path("network/wireless_device"))
        )
        if slots is None:
            raise ValueError("WAX214 SSID configuration could not be read")
        self.ssid_config = slots
        return slots

    def _scale_path(self, device):
        if device not in RADIOS:
            raise ValueError("Unknown radio")
        return self._path(f"network/wifi_device?device={device}")

    async def _read_scale(self, device):
        return parse_power_scale(await self._request(self._scale_path(device)), device)

    async def _stage_power_scale(self, device, scale):
        form = scale_form(
            await self._read_ssid_config(), device, scale
        )  # validates the radio and the value
        await self._stage_setting(
            form,
            self._read_scale,
            device,
            scale,
            lambda before, after: scale_delta_ok(before, after, device, scale),
            "WAX214 transmit power scale could not be read",
        )

    def _dialog_path(self, number):
        return self._path(
            f"network/wifi_Encryption_Combined?netId=wifi0.network{number}"
        )

    async def _read_hidden(self, number):
        return parse_hidden(await self._request(self._dialog_path(number)), number)

    async def _stage_ssid_hidden(self, number, hidden):
        form = hide_form(
            await self._read_ssid_config(), number, hidden
        )  # validates the profile
        await self._stage_setting(
            form,
            self._read_hidden,
            number,
            hidden,
            lambda before, after: hidden_delta_ok(before, after, number, hidden),
            "WAX214 hidden state could not be read",
        )

    async def _stage_setting(
        self, form, read_current, key, wanted, accepted, unreadable
    ):
        """Stage one setting unless the configuration (staged values included) already says so."""
        current = await read_current(key)
        if current is None:
            raise ValueError(unreadable)
        if current != wanted:
            await self._stage(form, accepted)

    async def _stage_ssid_password(self, number, password):
        slots = await self._read_ssid_config()
        mode = parse_security_mode(
            await self._request(self._dialog_path(number)), number
        )
        form = password_form(
            slots, number, mode, password
        )  # refuses other modes, validates the password
        await self._stage(
            form, lambda before, after: password_delta_ok(before, after, number)
        )

    async def _stage_ssid(self, number, band, enabled):
        slots = await self._read_ssid_config()
        if number not in slots or band not in BANDS:
            raise ValueError("Unknown WAX214 SSID profile or band")
        if slots[number].bands[band] == enabled:
            return  # the configuration (staged values included) already says so
        await self._stage(
            flag_form(slots, number, band, enabled),
            lambda before, after: staged_delta_ok(before, after, number, band, enabled),
        )

    async def _stage_ssid_name(self, number, name):
        slots = await self._read_ssid_config()
        form = rename_form(slots, number, name)  # validates the name and the profile
        if slots[number].name == name:
            return  # the configuration (staged values included) already has this name
        await self._stage(
            form, lambda before, after: rename_delta_ok(before, after, number, name)
        )

    async def async_change_wifi(
        self, number, name=None, password=None, hidden=None, enabled=None, scale=None
    ):
        """Change one SSID profile and/or the radios' transmit power in ONE apply, so Wi-Fi restarts once.

        ``enabled`` maps a band ("0" 2.4 GHz, "1" 5 GHz) to on or off, ``scale`` maps a radio ("wifi0",
        "wifi1") to a power scale. Every change is staged and checked against the AP's own pending list
        first; if anything is refused or unexpected what was staged is discarded and nothing is applied.
        Returns the SSID slots that are live afterwards, or an empty set when nothing differed.
        """
        enabled, scale = dict(enabled or {}), dict(scale or {})
        if (
            name is None
            and password is None
            and hidden is None
            and not enabled
            and not scale
        ):
            raise ValueError("There is nothing to change")
        return await self._authenticated_read(
            lambda: self._change_wifi(number, name, password, hidden, enabled, scale)
        )

    async def _change_wifi(self, number, name, password, hidden, enabled, scale):
        if self.inactive_commit:
            raise ValueError(
                "Earlier changes were saved but are not running; start them first "
                "(netgear_wax.activate_saved_changes)"
            )
        waiting = await self._read_pending()
        if any(
            (change.path, change.value) not in self._our_changes for change in waiting
        ):
            raise ValueError(
                "WAX214 has pending changes that Home Assistant did not stage; discard them first "
                "(netgear_wax.discard_pending_changes)"
            )
        if waiting:
            await self._discard_owned_changes()  # left over from an earlier attempt of ours that was cut short
        try:
            if name is not None:
                await self._stage_ssid_name(number, name)
            if password is not None:
                await self._stage_ssid_password(number, password)
            if hidden is not None:
                await self._stage_ssid_hidden(number, bool(hidden))
            for band, wanted in enabled.items():
                await self._stage_ssid(number, band, bool(wanted))
            for device, wanted in scale.items():
                await self._stage_power_scale(device, wanted)
        except BaseException:
            try:
                await self._discard_owned_changes()
            except (aiohttp.ClientError, ValueError, TimeoutError, _SessionExpired):
                _LOGGER.debug(
                    "Could not discard the changes staged by a failed WAX214 change",
                    exc_info=True,
                )
            raise
        staged = await self._read_pending()
        if not staged:
            return set()  # everything already was as requested
        await self._read_ssid_config()  # the apply checks the running state against the profiles as now configured
        return await self.async_apply_changes(
            {(change.path, change.value) for change in staged}
        )

    async def _stage(self, form, accepted):
        """Post a complete request body, then accept the result only if the AP's own pending list is
        exactly what was wanted. Unexpected pending changes require explicit review."""
        before = await self._read_pending()
        if any(
            (change.path, change.value) not in self._our_changes for change in before
        ):
            raise ValueError(
                "WAX214 has pending changes that Home Assistant did not stage; discard them first (netgear_wax.discard_pending_changes)"
            )
        await self._request(self._path("system/ajax_setCsrf"))
        await self._request(self._path("network/wireless_device"), data=form)
        after = await self._read_pending()
        if not accepted(before, after):
            raise ValueError(
                "WAX214 did not stage exactly the requested change; review pending changes before discarding"
            )
        self._our_changes = {(change.path, change.value) for change in after}

    def _base_path(self, suffix):
        """Paths outside /admin (the service control) carry the session token the same way."""
        if not self._stok:
            raise ValueError("WAX214 session token is missing")
        return f"/cgi-bin/luci/;stok={self._stok}/{suffix}"

    async def _read_pending(self):
        text = (await self._request(self._path("uci/changes_amount"))).strip()
        if not re.fullmatch(r"\d{1,3}", text):
            raise ValueError("WAX214 pending-change count could not be read")
        count = int(text)
        if count == 0:
            return []
        changes = parse_changes(await self._request(self._path("uci/changes")))
        # The AP's own count is the integrity check: every staged option must have been understood.
        if changes is None or len(changes) != count:
            raise ValueError("WAX214 pending changes could not be read reliably")
        return changes

    async def async_discard_changes(self):
        """Throw away everything staged. Raises unless the AP then reports nothing pending."""
        await self._authenticated_read(self._discard)

    async def _discard_owned_changes(self):
        """Never automatically revert an unknown or concurrently staged change."""
        pending = await self._read_pending()
        if any(
            (change.path, change.value) not in self._our_changes for change in pending
        ):
            raise ValueError("Pending changes need manual review before discarding")
        if pending:
            await self._discard()

    async def _discard(self):
        await self._request(self._path("system/ajax_setCsrf"))
        await self._request(self._path("uci/revert") + "?redir=")
        if await self._read_pending():
            raise ValueError("WAX214 still has pending changes after discarding them")
        self._our_changes = set()

    async def async_apply_changes(self, expected_changes):
        """Commit and apply the staged changes, then confirm from the running state.

        Returns the set of SSID slots that are live. ``expected_changes`` are the ``(option, value)``
        pairs that were just staged; if the AP's list is anything else (someone changed it meanwhile),
        nothing is applied. The commit and the restart are never retried: a session that ends in the
        middle is reported, not repeated.
        """
        changes = await self._authenticated_read(self._read_pending)
        if not changes:
            raise ValueError("WAX214 has no pending changes to apply")
        if {(change.path, change.value) for change in changes} != set(expected_changes):
            raise ValueError("WAX214 pending changes are not the ones that were staged")
        expected = expected_runtime(changes)
        verify = {
            "names": expected_names(changes),
            "hidden": expected_hidden(changes),
            "scale": expected_scale(changes),
        }
        try:
            await self._run_apply(expected, verify)
            live = await self._confirm_runtime(expected, verify["names"])
            await self._verify_hidden(verify["hidden"])
            await self._verify_power_scale(verify["scale"])
            self._our_changes = set()
            self.inactive_commit = None
            return live
        except _SessionExpired:
            self._logged_in = False
            raise ValueError(
                "WAX214 session ended during the apply; check the access point before retrying"
            ) from None

    async def _run_apply(self, expected, verify):
        await self._request(self._path("system/ajax_setCsrf"))
        try:
            reply = await self._request(self._path("uci/saveapply") + "?redir=")
        except (aiohttp.ClientError, TimeoutError):
            # The commit may have gone through although its reply never reached us. The AP's own list tells.
            if await self._committed_after_lost_reply(expected, verify):
                raise ValueError(
                    "WAX214 may have committed the changes, but its reply was lost; check the access point"
                ) from None
            raise
        # saveapply only commits; the restart that makes it live is what the reply's page asks for.
        match = RESTART_PATTERN.search(reply)
        services = match[1] if match else RESTART_DEFAULT
        allowed = set(services.split(",")) <= RESTART_SERVICES
        # From here on the changes are saved but not running until the restart has finished and the
        # running state has followed. Remember that, whatever goes wrong next.
        self.inactive_commit = self._inactive_record(
            services if allowed else RESTART_DEFAULT, expected, verify
        )
        if not allowed:
            raise ValueError(
                f"WAX214 committed the changes but asked for an unexpected restart ({services}); check the access point"
            )
        await self._restart_and_wait(services)

    @staticmethod
    def _inactive_record(services, expected, verify):
        return {
            "services": services,
            "expected": dict(expected),
            "names": dict(verify["names"]),
            "hidden": dict(verify["hidden"]),
            "scale": dict(verify["scale"]),
        }

    async def _committed_after_lost_reply(self, expected, verify):
        """After a commit whose reply was lost: were the changes committed? The pending list is empty if so.

        If the list cannot be read either, assume they were: a record that can be cleared is safer than
        changes that are saved but forgotten.
        """
        try:
            committed = not await self._read_pending()
        except (aiohttp.ClientError, ValueError, TimeoutError, _SessionExpired):
            committed = True
        if committed:
            self.inactive_commit = self._inactive_record(
                RESTART_DEFAULT, expected, verify
            )
        return committed

    async def _patient_request(self, make_path):
        """A read made while the AP may be restarting: if its session has ended, log in once more and ask again.

        ``make_path`` returns the path, because a new login changes the session token that is part of it.
        """
        try:
            return await self._request(make_path())
        except _SessionExpired:
            await self.async_login()
            return await self._request(make_path())

    async def _restart_and_wait(self, services):
        """Send the service restart once (never resent) and wait until the AP reports it finished."""
        try:
            await self._request(self._base_path(f"servicectl/restart/{services}"))
        except aiohttp.ClientError:
            pass  # Never resend a restart that may have been accepted; the status poll tells.
        try:
            async with asyncio.timeout(APPLY_FINISH_TIMEOUT):
                while True:
                    await asyncio.sleep(APPLY_POLL_INTERVAL)
                    try:
                        status = (
                            await self._patient_request(
                                lambda: self._base_path("servicectl/status")
                            )
                        ).strip()
                    except (aiohttp.ClientError, ValueError):
                        continue  # the AP can be busy while it restarts
                    if status == "finish":
                        return
        except TimeoutError:
            raise ValueError(
                "WAX214 did not finish applying in time; check the access point"
            ) from None

    async def async_activate_commit(self):
        """Start the restart that a failed apply missed, then confirm from the running state.

        Only possible while changes are saved but not running (``inactive_commit``). Returns the live slots.
        """
        state = self.inactive_commit
        if not state:
            raise ValueError("WAX214 has no saved changes waiting to be started")
        await self._authenticated_read(
            self._read_pending
        )  # makes sure there is a session
        try:
            await self._restart_and_wait(state["services"])
            live = await self._confirm_runtime(state["expected"], state.get("names"))
            await self._verify_hidden(state.get("hidden"))
            await self._verify_power_scale(state.get("scale"))
        except _SessionExpired:
            self._logged_in = False
            raise ValueError(
                "WAX214 session ended during the activation; check the access point before retrying"
            ) from None
        self.inactive_commit = None
        return live

    def _should_be_live(self, slot, expected):
        """Whether a profile's network on this band is meant to be running after the apply."""
        if slot in expected:
            return expected[slot]
        match = re.fullmatch(r"wifi([01])_ssid_(\d+)", slot)
        profile = (self.ssid_config or {}).get(int(match[2])) if match else None
        return bool(profile and profile.bands.get(match[1]))

    @staticmethod
    def _validate_runtime(result):
        """Absence proves an SSID is off only in a readable status response."""
        if not isinstance(result, dict) or not isinstance(result.get("wifinets"), list):
            raise ValueError("Unreadable Wi-Fi status")
        for radio in result["wifinets"]:
            if (
                not isinstance(radio, dict)
                or not radio.get("device")
                or radio.get("opmode")
                not in ("ap", "wds_ap", "sta_ap", "sta", "wds_sta")
                or not isinstance(radio.get("networks"), list)
            ):
                raise ValueError("Unreadable radio status")
            for network in radio["networks"]:
                if not isinstance(network, dict) or str(
                    network.get("up")
                ).lower() not in ("true", "false"):
                    raise ValueError("Unreadable network status")
                if str(network["up"]).lower() == "true" and not parse_networks(
                    {"wifinets": [{**radio, "networks": [network]}]}
                ):
                    raise ValueError("Unreadable active network status")

    async def _confirm_runtime(self, expected, names=None):
        """Wait until the SSIDs that were switched on or off really are, and renamed ones show the new name.

        Everything here is read from the running state. A password cannot be read back and is not checked.
        """
        names = names or {}
        live = set()
        try:
            async with asyncio.timeout(APPLY_CONFIRM_TIMEOUT):
                while True:
                    try:
                        result = json.loads(
                            await self._patient_request(
                                lambda: self._path("status/overview") + "?status=1"
                            )
                        )
                        self._validate_runtime(result)
                        networks = parse_networks(result)
                        live = set(networks)
                    except (aiohttp.ClientError, ValueError, TypeError):
                        live = None
                    if (
                        live is not None
                        and all(
                            (slot in live) == wanted
                            for slot, wanted in expected.items()
                        )
                        and all(
                            (
                                networks[slot]["ssid"].casefold()
                                == str(name).casefold()
                                if slot in networks
                                else not self._should_be_live(slot, expected)
                            )
                            for slot, name in names.items()
                        )
                    ):
                        return live
                    await asyncio.sleep(APPLY_CONFIRM_INTERVAL)
        except TimeoutError:
            raise ValueError(
                "WAX214 committed the changes but the running state did not follow; check the access point"
            ) from None

    async def _verify_setting(self, wanted, read_state, what):
        """Check a saved setting of everything that was changed (best effort).

        A page that cannot be read is skipped; only a clear mismatch fails.
        """
        for key, value in wanted.items():
            try:
                try:
                    async with asyncio.timeout(SSID_REQUEST_TIMEOUT):
                        state = await read_state(key)
                except _SessionExpired:
                    await self.async_login()  # the session ended: log in once more and ask again
                    async with asyncio.timeout(SSID_REQUEST_TIMEOUT):
                        state = await read_state(key)
            except (aiohttp.ClientError, ValueError, TimeoutError, _SessionExpired):
                continue
            if state is None:
                continue
            if state != value:
                raise ValueError(
                    f"WAX214 committed the changes but {what} is not as requested; check the access point"
                )

    async def _verify_hidden(self, hidden):
        """Check the saved name visibility of profiles whose hidden flag changed (a profile that is gone is skipped)."""
        wanted = {
            int(number): value
            for number, value in (hidden or {}).items()
            if int(number) in (self.ssid_config or {})
        }
        await self._verify_setting(
            wanted, self._read_hidden, "the network name visibility"
        )

    async def _verify_power_scale(self, scale):
        """Check the saved transmit power scale of radios that were changed."""
        wanted = {
            device: value for device, value in (scale or {}).items() if device in RADIOS
        }
        await self._verify_setting(wanted, self._read_scale, "the transmit power scale")

    async def async_reboot(self):
        """Authenticate before submitting once, then require the reboot countdown page."""
        await self._authenticated_read(
            lambda: self._request(self._path("system/ajax_setCsrf"))
        )
        try:
            try:
                result = await self._request_reboot()
            except _SessionExpired:
                # The command may already have been accepted. Never replay it.
                raise ValueError(
                    "WAX214 reboot session expired; check the AP before retrying"
                ) from None
            if not re.search(
                r"\bid\s*=\s*['\"]countdownString['\"]", result
            ) or not re.search(r"\bsetInterval\s*\(", result):
                raise ValueError(
                    "WAX214 reboot was not acknowledged; check the AP before retrying"
                )
        finally:
            # A lost response can still mean a reboot is in progress.
            self._logged_in = False
            self._stok = ""
            self._cookies.clear()
            self._leds_read_at = None

    async def _request_reboot(self):
        return await self._request(
            self._path("system/flashops"), data=dict(REBOOT_FIELDS)
        )

    async def _read_cpu(self):
        """Read the optional CPU load; a failure here must never break the status read."""
        try:
            async with asyncio.timeout(METRIC_REQUEST_TIMEOUT):
                rows = json.loads(
                    await self._request(self._path("status/realtime/load_status"))
                )
        except (aiohttp.ClientError, ValueError, TimeoutError):
            self.metrics["cpu"] = None
            return
        self.metrics["cpu"] = parse_cpu(rows)

    async def _read_traffic(self):
        """Read optional raw byte counters for the wired port and the active SSID interfaces.

        A failure on one interface must never break the status read.
        """
        interfaces = [
            "eth0",
            *sorted(
                {n["ifname"] for n in self.metrics["networks"].values()} - {"eth0"}
            ),
        ]
        self._traffic_raw = {}
        self._traffic_samples = {}
        for ifname in interfaces:
            if not valid_interface(ifname):
                continue
            try:
                async with asyncio.timeout(METRIC_REQUEST_TIMEOUT):
                    rows = json.loads(
                        await self._request(
                            self._path(f"status/realtime/bandwidth_status/{ifname}")
                        )
                    )
            except (aiohttp.ClientError, ValueError, TimeoutError):
                continue
            counters = parse_bandwidth(rows)
            if counters:
                self._traffic_raw[ifname] = counters
                self._traffic_samples[ifname] = parse_bandwidth_samples(rows)

    def _apply_traffic(self, uptime):
        """Turn the AP's wrapping 32-bit counters into running totals.

        An uptime that went backwards means the AP restarted and its counters started
        again from zero, which would otherwise look like a wrap.
        """
        reset = (
            uptime is not None
            and self._last_uptime is not None
            and uptime + 5 < self._last_uptime
        )
        if reset:
            # A failed interface read must not lose knowledge of this reboot.
            self._traffic_reset_pending.update(self._traffic_state)
            self._traffic_timestamps.clear()
        totals = {}
        for ifname, counters in self._traffic_raw.items():
            previous = self._traffic_state.get(ifname, {})
            pending = ifname in self._traffic_reset_pending
            samples = self._traffic_samples.get(ifname)
            if samples is not None:
                last = self._traffic_timestamps.get(ifname)
                fresh = [
                    (stamp, values)
                    for stamp, values in samples
                    if last is None or stamp > last
                ]
                if not fresh:
                    continue
                # A gap outside the AP's retained history cannot be unwrapped.
                # Rebase without inventing wraps, and report this poll unknown.
                complete = last is None or fresh[0][0] - last <= 5
                if not complete:
                    stamp, values = fresh.pop(0)
                    previous = {
                        key: (values[key], previous[key][1]) for key in ("rx", "tx")
                    }
                    self._traffic_timestamps[ifname] = stamp
                for stamp, values in fresh:
                    previous = {
                        key: advance_counter(previous.get(key), values[key], pending)
                        for key in ("rx", "tx")
                    }
                    pending = False
                    self._traffic_timestamps[ifname] = stamp
                state = previous
            else:
                complete = True
                # Preserve callers that supply an already parsed raw reading.
                state = {
                    key: advance_counter(previous.get(key), counters[key], pending)
                    for key in ("rx", "tx")
                }
            self._traffic_reset_pending.discard(ifname)
            self._traffic_state[ifname] = state
            if complete:
                totals[ifname] = {key: state[key][1] for key in ("rx", "tx")}
        self.metrics["traffic"] = totals
        if uptime is not None:
            self._last_uptime = uptime

    async def _read_clients(self):
        result = json.loads(
            await self._request(self._path("status/overview") + "?status=1")
        )
        if not isinstance(result, dict) or not isinstance(result.get("wifinets"), list):
            raise ValueError("WAX214 client response is missing wireless networks")
        fingerprints = {}
        try:
            metadata = json.loads(await self._request(self._path("status/clientInfo")))
            if isinstance(metadata, dict) and isinstance(metadata.get("info"), list):
                for record in metadata["info"]:
                    if not isinstance(record, str):
                        continue
                    values = record.split("|")
                    if len(values) >= 4:
                        fingerprints[normalize_mac(values[0])] = values[1:4]
        except (aiohttp.ClientError, ValueError, TimeoutError):
            # Fingerprint enrichment is optional; associations are authoritative.
            pass
        for radio in result["wifinets"]:
            if not isinstance(radio, dict) or not isinstance(
                radio.get("networks"), list
            ):
                continue  # The common parser below validates the complete shape.
            for network in radio["networks"]:
                if not isinstance(network, dict) or not isinstance(
                    network.get("assoclist"), dict
                ):
                    continue
                for key, station in network["assoclist"].items():
                    if not isinstance(station, dict):
                        continue
                    station["mac"] = key
                    metadata = fingerprints.get(normalize_mac(key))
                    if metadata:
                        (
                            station["ipaddr"],
                            station["operating_system"],
                            station["hostname"],
                        ) = metadata
                        if station["hostname"] == "Unknown client":
                            station["hostname"] = ""
        clients = self._parse_clients(result)
        try:
            radios, link_metrics = parse_radios_and_clients(result)
            self.metrics["radios"] = radios
            self.metrics["clients"] = link_metrics
            self.metrics["networks"] = parse_networks(result)
        except Exception:  # Diagnostics must never break the client list.
            self.metrics["radios"] = {}
            self.metrics["clients"] = {}
            self.metrics["networks"] = {}
        return clients

    async def async_logout(self):
        if not self._logged_in:
            return
        try:
            await self._request(self._path("logout"), login=True)
        except _SessionExpired:
            pass
        finally:
            self._logged_in = False
            self._stok = ""
            self._cookies.clear()
