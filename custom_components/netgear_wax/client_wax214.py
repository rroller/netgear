"""Experimental read-only adapters for original WAX214 and WAX214v2."""

import asyncio
import hashlib
import json
import re
import time
from html import unescape

import aiohttp

from .client import DeviceState, NetgearAuthenticationError
from .client_names import normalize_mac
from .uptime import parse_uptime
from .wax_metrics import (
    LED_NAMES, advance_counter, led_form, parse_leds, parse_bandwidth, parse_bandwidth_samples, parse_cpu, parse_memory, parse_networks,
    parse_radios_and_clients, valid_interface,
)
from .client_wax220 import NetgearWax220Client, NetgearSessionBusyError, _Identity, _SessionExpired, _js_string


METRICS_TIMEOUT = 3
METRIC_REQUEST_TIMEOUT = 1
LED_REFRESH_INTERVAL = 300
LED_REQUEST_TIMEOUT = 3
# The restart form also holds a factory-reset button, so ONLY this one field is ever sent.
REBOOT_FIELDS = {"reboot": "Reboot the device"}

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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stok = ""
        self.metrics = {"memory": None, "cpu": None, "radios": {}, "clients": {}, "networks": {}, "traffic": {}}
        self._traffic_raw = {}
        self._traffic_samples = {}
        self._traffic_timestamps = {}
        self._traffic_reset_pending = set()
        self._traffic_state = {}
        self._last_uptime = None
        self.leds = {}
        self._leds_read_at = None
        self._led_trackers = 0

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
        password = hashlib.md5((self._password + "\n").encode("utf-8"), usedforsecurity=False).hexdigest()
        try:
            document = await self._request("/cgi-bin/luci", data={
                "username": self._username, "password": password,
                "agree": "1", "agree_info": "on",
            }, login=True)
        except _SessionExpired:
            raise ValueError("WAX214 login returned without a session") from None
        headers = self._last_response_headers
        location = headers.get("Location", "")
        if "multi_login" in location or "multi_login" in document:
            raise NetgearSessionBusyError("WAX214 already has an administrator session; log out of its web UI")
        cookie_headers = headers.getall("Set-Cookie", []) if hasattr(headers, "getall") else [headers.get("Set-Cookie", "")]
        matches = re.findall(r"[;/]stok=([a-fA-F0-9]{16,128})(?=[/;\s]|$)", "\n".join([location, *cookie_headers]))
        if not self._cookies.get("sysauth") or not matches:
            if re.search(r"Invalid (?:username or )?password!", document, re.I):
                raise NetgearAuthenticationError("WAX214 rejected credentials")
            raise ValueError("WAX214 login did not return a sysauth cookie and session token")
        self._stok = matches[0]
        self._logged_in = True

    async def _read_state(self):
        document = await self._request(self._path("status/overview"))
        if _js_string(document, "model_name") != self.model_name:
            raise ValueError("The selected device is not an original WAX214")
        fields = _Identity(document).fields
        mac = normalize_mac(fields.get("lan_mac_text", "") or fields.get("lan1_mac_text", ""))
        firmware = _js_string(document, "firmwareVersion").strip()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac) or firmware in ("", "?"):
            raise ValueError("WAX214 status is missing device identity")
        await self._read_metrics()
        if self._led_trackers:
            await self._read_leds()
        # repSpecHTML only decodes the server-escaped string; never execute JS.
        name_document = re.sub(r"\bSystemName\s*=\s*repSpecHTML\(\s*", "SystemName = ", document)
        self._state = DeviceState(
            uptime_seconds=await self._optional_uptime(),
            model=self.model_name, device_name=unescape(_js_string(name_document, "SystemName")) or self.model_name,
            mac_address=mac, serial_number=fields.get("Device_Serial_Number_text", "").strip(),
            firmware_version=firmware, total_number_of_devices=self._client_count, stats={},
        )
        self._apply_traffic(self._state.uptime_seconds)
        return self._state

    async def _read_uptime(self, script=None):
        result = json.loads(await self._request(self._path("status/overview") + "?status=2"))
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
        except (aiohttp.ClientError, ValueError, TypeError, OverflowError, TimeoutError):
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
        if self._leds_read_at is not None and now - self._leds_read_at < LED_REFRESH_INTERVAL:
            return
        try:
            async with asyncio.timeout(LED_REQUEST_TIMEOUT):
                leds = parse_leds(await self._request(self._path("network/diagnostics")))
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
        await self._request(self._path("network/diag_led"), data=led_form(leds, name, on), allowed_redirect=page)
        confirmed = parse_leds(await self._request(page))
        if confirmed is None or confirmed[name] != on:
            raise ValueError("WAX214 did not confirm the LED change")
        self.leds = confirmed
        self._leds_read_at = time.monotonic()

    async def async_reboot(self):
        """Authenticate before submitting once, then require the reboot countdown page."""
        await self._authenticated_read(lambda: self._request(self._path("system/ajax_setCsrf")))
        try:
            try:
                result = await self._request_reboot()
            except _SessionExpired:
                # The command may already have been accepted. Never replay it.
                raise ValueError("WAX214 reboot session expired; check the AP before retrying") from None
            if (not re.search(r"\bid\s*=\s*['\"]countdownString['\"]", result)
                    or not re.search(r"\bsetInterval\s*\(", result)):
                raise ValueError("WAX214 reboot was not acknowledged; check the AP before retrying")
        finally:
            # A lost response can still mean a reboot is in progress.
            self._logged_in = False
            self._stok = ""
            self._cookies.clear()
            self._leds_read_at = None

    async def _request_reboot(self):
        return await self._request(self._path("system/flashops"), data=dict(REBOOT_FIELDS))

    async def _read_cpu(self):
        """Read the optional CPU load; a failure here must never break the status read."""
        try:
            async with asyncio.timeout(METRIC_REQUEST_TIMEOUT):
                rows = json.loads(await self._request(self._path("status/realtime/load_status")))
        except (aiohttp.ClientError, ValueError, TimeoutError):
            self.metrics["cpu"] = None
            return
        self.metrics["cpu"] = parse_cpu(rows)

    async def _read_traffic(self):
        """Read optional raw byte counters for the wired port and the active SSID interfaces.

        A failure on one interface must never break the status read.
        """
        interfaces = ["eth0", *sorted({n["ifname"] for n in self.metrics["networks"].values()} - {"eth0"})]
        self._traffic_raw = {}
        self._traffic_samples = {}
        for ifname in interfaces:
            if not valid_interface(ifname):
                continue
            try:
                async with asyncio.timeout(METRIC_REQUEST_TIMEOUT):
                    rows = json.loads(await self._request(self._path(f"status/realtime/bandwidth_status/{ifname}")))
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
        reset = uptime is not None and self._last_uptime is not None and uptime + 5 < self._last_uptime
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
                fresh = [(stamp, values) for stamp, values in samples if last is None or stamp > last]
                if not fresh:
                    continue
                # A gap outside the AP's retained history cannot be unwrapped.
                # Rebase without inventing wraps, and report this poll unknown.
                complete = last is None or fresh[0][0] - last <= 5
                if not complete:
                    stamp, values = fresh.pop(0)
                    previous = {key: (values[key], previous[key][1]) for key in ("rx", "tx")}
                    self._traffic_timestamps[ifname] = stamp
                for stamp, values in fresh:
                    previous = {key: advance_counter(previous.get(key), values[key], pending) for key in ("rx", "tx")}
                    pending = False
                    self._traffic_timestamps[ifname] = stamp
                state = previous
            else:
                complete = True
                # Preserve callers that supply an already parsed raw reading.
                state = {key: advance_counter(previous.get(key), counters[key], pending) for key in ("rx", "tx")}
            self._traffic_reset_pending.discard(ifname)
            self._traffic_state[ifname] = state
            if complete:
                totals[ifname] = {key: state[key][1] for key in ("rx", "tx")}
        self.metrics["traffic"] = totals
        if uptime is not None:
            self._last_uptime = uptime

    async def _read_clients(self):
        result = json.loads(await self._request(self._path("status/overview") + "?status=1"))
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
            if not isinstance(radio, dict) or not isinstance(radio.get("networks"), list):
                continue  # The common parser below validates the complete shape.
            for network in radio["networks"]:
                if not isinstance(network, dict) or not isinstance(network.get("assoclist"), dict):
                    continue
                for key, station in network["assoclist"].items():
                    if not isinstance(station, dict):
                        continue
                    station["mac"] = key
                    metadata = fingerprints.get(normalize_mac(key))
                    if metadata:
                        station["ipaddr"], station["operating_system"], station["hostname"] = metadata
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
