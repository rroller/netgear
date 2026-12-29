"""EAX15 (AX1800 WiFi mesh extender) management adapter.

The extender serves a small web UI over HTTP (port 80) and HTTPS (port 443).  Sign-in is a form POST with a
base64-encoded user name and password; data is read from JSON endpoints that
the stock pages use themselves (``refresh_status.aspx``, ``refresh_dev.aspx``).
Settings are changed only by re-posting the stock pages' own forms (LED, guest network, access control,
restart), each from values just read from the extender, and each confirmed afterwards where the extender allows.
"""

import asyncio
import base64
import json
import logging
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlencode

import aiohttp
from yarl import URL

from .client import (
    DeviceState,
    NetgearAuthenticationError,
    NetgearClient,
    WirelessClient,
)
from .client_names import normalize_mac
from .client_wax220 import NetgearSessionBusyError
from .eax15_access import (
    AccessFormError,
    build_post as build_access_post,
    build_toggle_post,
    is_blocked,
)
from .eax15_guest import (
    BAND_SLOTS,
    BOTH_BANDS,
    SLOTS,
    GuestFormError,
    build_post,
    guest_enabled,
    parse_page,
)

_LOGGER = logging.getLogger(__name__)

_MAX_BODY = 1048576
# What the extender serves instead of any page once the session has lapsed.
_LOGIN_REDIRECT = re.compile(r"location\.href\s*=\s*[\"']login\.html[\"']")
# The stock page maps these led_state values to 100, 75, 50 and 25 percent brightness.
_LED_ON_MASKS = {"255", "191", "127", "63"}
_MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
# The stock UI posts url-encoded bodies but labels them as JSON.
_FORM_HEADERS = {"Content-Type": "application/json; charset=UTF-8"}
# Radio keys follow the extender's own status JSON: wifi0 is 2.4 GHz, wifi1 is 5 GHz.
_RADIOS = ("wifi0", "wifi1")
_BANDS = {"wifi0": "2.4GHz", "wifi1": "5GHz"}


class _SessionExpired(Exception):
    """The extender sent the login page instead of data."""


def _text(value):
    """Names and SSIDs arrive HTML-escaped (``&#45;``)."""
    return unescape(value).strip() if isinstance(value, str) else ""


def _dbm(value):
    """Parse the extender's "-47dbm" signal text; None when it is missing or not a real reading."""
    match = re.fullmatch(r"\s*(-\d+)\s*(?:dbm)?\s*", str(value), re.IGNORECASE)
    return int(match.group(1)) if match else None


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _flag(value, true_text, false_text):
    """True or False only for an explicit value; None when the extender did not say (never "off" by default)."""
    text = str(value).strip().lower()
    return True if text == true_text else False if text == false_text else None


def _known(value):
    value = _text(value)
    return "" if value.lower() == "unknown" else value


class _Form(HTMLParser):
    """The values a browser posts for one form: hidden and text inputs, checked radios and boxes, selected options."""

    def __init__(self, document, form_id):
        super().__init__(convert_charrefs=True)
        self._form_id = form_id
        self._inside = False
        self._select = None
        self.action = None
        self.fields = {}
        self.feed(document)
        if self.action is None:
            raise ValueError("EAX15 page is missing its form")

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._inside = attrs.get("id") == self._form_id
            if self._inside:
                self.action = (
                    unescape(attrs.get("action") or "").strip().replace(" ", "%20")
                )
        elif not self._inside:
            return
        elif tag == "select":
            self._select = attrs.get("name")
        elif tag == "option" and self._select:
            # A select posts its selected option, or its first one when none is marked.
            if "selected" in attrs or self._select not in self.fields:
                self.fields[self._select] = attrs.get("value", "")
        elif tag == "input" and attrs.get("name"):
            kind = (attrs.get("type") or "text").lower()
            if kind in ("button", "submit", "image", "file", "reset"):
                return
            if kind in ("radio", "checkbox"):
                if "checked" in attrs:
                    self.fields[attrs["name"]] = attrs.get("value", "on")
            else:
                self.fields[attrs["name"]] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._inside = False
        elif tag == "select":
            self._select = None


class NetgearEax15Client(NetgearClient):
    """Read and change the EAX15 through its stock HTTP UI."""

    model_name = "EAX15"

    supports_firmware = False
    supports_reboot = True
    # A restart disconnects every client of the extender, so the button starts disabled.
    reboot_enabled_by_default = False
    supports_ssid_control = False
    supports_uptime = False
    supports_extender_metrics = True
    supports_led_control = True
    led_names = ("status",)
    supports_guest_control = True
    supports_client_access = True
    # Another administrator can be ended on purpose (the user confirms it in a Repairs issue).
    supports_session_takeover = True
    guest_bands = tuple(BAND_SLOTS)

    def __init__(self, username, password, address, port, session):
        self._username = username
        self._password = password
        # The extender serves the same pages on port 80 (HTTP) and port 443 (HTTPS, self-signed certificate).
        self._base_url = URL.build(
            scheme="https" if int(port) == 443 else "http", host=address, port=int(port)
        )
        self._session = session
        self._cookies = {}
        self._logged_in = False
        self._state = None
        self._mac = ""
        self._ssids = {}
        self._client_count = None
        self.metrics = {
            "radios": {band: {} for band in _BANDS.values()},
            "access_control": {},
        }
        self.leds = {}
        self._led_observed = False

    async def _request(self, path, data=None, login=False):
        url = self._base_url.join(URL(path, encoded=True))
        if url.origin() != self._base_url.origin() or url.user is not None:
            raise ValueError("EAX15 request points outside the selected device")
        kwargs = {"allow_redirects": False, "timeout": aiohttp.ClientTimeout(total=10)}
        headers = {"Referer": str(self._base_url.join(URL("/login.html")))}
        if self._cookies:
            if any(
                not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or not re.fullmatch(
                    r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*", value
                )
                for name, value in self._cookies.items()
            ):
                raise ValueError("Invalid EAX15 session cookie")
            headers["Cookie"] = "; ".join(
                f"{name}={value}" for name, value in self._cookies.items()
            )
        if data is not None:
            headers.update(_FORM_HEADERS)
            kwargs["data"] = urlencode(data)
        kwargs["headers"] = headers
        method = self._session.get if data is None else self._session.post
        async with method(url, **kwargs) as response:
            self._cookies.update(
                {name: morsel.value for name, morsel in response.cookies.items()}
            )
            if response.status in (401, 403):
                if self._logged_in:
                    raise _SessionExpired
                raise NetgearAuthenticationError("EAX15 rejected authentication")
            if response.status in (301, 302, 303, 307, 308):
                if self._logged_in and not login:
                    raise _SessionExpired
                raise ValueError("Unexpected EAX15 redirect")
            response.raise_for_status()
            body = bytearray()
            while len(body) <= _MAX_BODY:
                chunk = await response.content.read(
                    min(8192, _MAX_BODY + 1 - len(body))
                )
                if not chunk:
                    break
                body.extend(chunk)
            if len(body) > _MAX_BODY:
                raise ValueError("EAX15 response exceeded size limit")
            document = body.decode("utf-8-sig", errors="replace")
            if not login and len(document) < 400 and _LOGIN_REDIRECT.search(document):
                raise _SessionExpired
            return document

    async def _json(self, path):
        document = await self._request(path)
        try:
            result = json.loads(document)
        except ValueError as error:
            raise ValueError("EAX15 returned data that is not JSON") from error
        if not isinstance(result, dict):
            raise ValueError("EAX15 returned unexpected data")
        return result

    async def async_take_over(self):
        """Log in even though another administrator is logged in, which ends their session."""
        await self.async_login(take_over=True)

    async def async_login(self, take_over=False):
        self._logged_in = False
        self._cookies.clear()
        page = await self._request("/login.html", login=True)
        form = re.search(r"<form\b[^>]*\bid=[\"']loginForm[\"'][^>]*>", page, re.I)
        action = (
            re.search(r"\baction=[\"']([^\"'<>]+)[\"']", form[0], re.I)
            if form
            else None
        )
        if not action:
            raise ValueError("EAX15 login page is missing its form")
        # The form action carries a space before "timestamp"; browsers encode it.
        # Only its path and query are used: the post always goes to the device that was selected, whatever
        # host (usually the extender's own IP) the page names.
        target = URL(
            unescape(action[1]).strip().replace(" ", "%20"), encoded=True
        ).raw_path_qs
        encode = lambda value: base64.b64encode(value.encode()).decode()
        # Without the multiLogin flag a second administrator is reported, not evicted.
        fields = {
            "submit_flag": "login",
            "email": encode(self._username),
            "password": encode(self._password),
            "hid_remember_me": "off",
        }
        if take_over:
            fields["multiLogin"] = "1"
        result = json.loads(await self._request(target, data=fields, login=True))
        if not isinstance(result, dict):
            raise ValueError("Unexpected EAX15 login response")
        if "confirm" in result:
            raise NetgearSessionBusyError(
                "EAX15 already has an administrator session; log out of its web UI"
            )
        if str(result.get("status")) != "1":
            _LOGGER.debug(
                "EAX15 login refused: status=%s message=%s",
                result.get("status"),
                _text(result.get("msg")),
            )
            raise NetgearAuthenticationError("EAX15 rejected credentials")
        self._logged_in = True

    async def _authenticated_read(self, operation):
        if not self._logged_in:
            await self.async_login()
        try:
            return await operation()
        except _SessionExpired:
            await self.async_login()
            try:
                return await operation()
            except _SessionExpired as error:
                self._logged_in = False
                raise ValueError("EAX15 session could not be established") from error

    async def async_logout(self):
        if not self._logged_in:
            return
        try:
            page = await self._request("/status.htm")
            stamp = re.search(r"\$\.TS\s*=\s*\"(\d+)\"", page)
            if stamp:
                await self._request(
                    f"/admin.cgi?/logout.html%20timestamp={stamp[1]}",
                    data={"submit_flag": "logout"},
                )
        except (_SessionExpired, aiohttp.ClientError, ValueError, TimeoutError):
            pass
        finally:
            self._logged_in = False
            self._cookies.clear()

    async def async_get_state(self, check_firmware=False):
        return await self._authenticated_read(self._read_state)

    async def _read_status(self):
        status = await self._json("/refresh_status.aspx")
        version = status.get("version")
        if not isinstance(version, dict):
            raise ValueError("EAX15 status is missing version information")
        if version.get("hardware_version") != self.model_name:
            raise ValueError(f"The selected device is not an {self.model_name}")
        self._ssids = {}
        for radio in _RADIOS:
            info = status.get(radio)
            info = info if isinstance(info, dict) else {}
            self._ssids[radio] = (
                _text((info.get("ap_info") or {}).get("ssid")),
                _text((info.get("guest_info") or {}).get("ssid")),
            )
            uplink = (
                info.get("sta_info") if isinstance(info.get("sta_info"), dict) else {}
            )
            self.metrics["radios"][_BANDS[radio]].update(
                uplink_rate=_number(
                    uplink.get("leaf_rate", uplink.get("signal_strength"))
                ),
                uplink_channel=_number(uplink.get("leaf_channel")),
                uplink_connected=_flag(uplink.get("connection_status"), "1", "0"),
                ssid=self._ssids[radio][0],
                guest_ssid=self._ssids[radio][1],
                security=_text((info.get("ap_info") or {}).get("security_type")),
                broadcasting=_flag(
                    (info.get("ap_info") or {}).get("wireless_ap"), "on", "off"
                ),
                guest_enabled=_flag(
                    (info.get("guest_info") or {}).get("wireless_ap"), "on", "off"
                ),
            )
        return status

    async def _read_devices(self):
        # The page asks the extender to refresh its table first.
        update = await self._json("/update_dev.aspx")
        if str(update.get("status")) != "1":
            raise ValueError("EAX15 could not refresh its device list")
        return await self._json("/refresh_dev.aspx")

    async def _read_state(self):
        status = await self._read_status()
        if not self._mac:
            extenders = (await self._read_devices()).get("extender")
            macs = (
                [
                    normalize_mac(item.get("mac", ""))
                    for item in extenders
                    if isinstance(item, dict)
                ]
                if isinstance(extenders, list)
                else []
            )
            self._mac = next((mac for mac in macs if _MAC.fullmatch(mac)), "")
        firmware = str(status["version"].get("firmware_version") or "").strip()
        if not self._mac or not firmware:
            raise ValueError("EAX15 status is missing device identity")
        self._state = DeviceState(
            model=self.model_name,
            device_name=self.model_name,
            serial_number="",
            mac_address=self._mac,
            firmware_version=firmware,
            total_number_of_devices=self._client_count,
            stats={},
        )
        return self._state

    async def async_get_ssids(self):
        return []

    async def async_get_wireless_clients(self, radios):
        return await self._authenticated_read(self._read_clients)

    async def _read_clients(self):
        if not self._ssids:
            await self._read_status()
        return self._parse_clients(await self._read_devices())

    def _parse_clients(self, result):
        clients = {}
        signals = {}
        for key, guest in (("wifi", False), ("wifi_guest", True)):
            stations = result.get(key)
            if not isinstance(stations, list):
                raise ValueError("EAX15 device list is incomplete")
            for station in stations:
                if not isinstance(station, dict):
                    raise ValueError("EAX15 client record is invalid")
                mac = normalize_mac(station.get("mac", ""))
                if not _MAC.fullmatch(mac):
                    raise ValueError("EAX15 client MAC is invalid")
                try:
                    five_ghz = int(station.get("channel")) > 14
                except (TypeError, ValueError):
                    if (
                        str(station.get("block")) == "1"
                        and not str(station.get("ifname") or "").strip()
                    ):
                        # A blocked client that is not connected: the extender keeps it in its list.
                        continue
                    five_ghz = str(station.get("ifname", "")).startswith("wl1")
                radio = _RADIOS[1 if five_ghz else 0]
                ssid = self._ssids.get(radio, ("", ""))[1 if guest else 0]
                ip_address = _known(station.get("ip"))
                clients[mac] = WirelessClient(
                    mac_address=mac,
                    ip_address="" if ip_address in ("0.0.0.0", "::") else ip_address,
                    hostname=_known(station.get("name")),
                    ssid=ssid,
                    radio=radio,
                    operating_system=_known(station.get("deviceModel")),
                    mode="guest" if guest else "",
                )
                signals[mac] = {
                    "band": _BANDS[radio],
                    "ssid": ssid,
                    "rssi": _dbm(station.get("signal")),
                }
        self._client_count = len(clients)
        self.metrics["clients"] = signals
        self.metrics["access_control"] = {
            "main": _flag(result.get("acl_on"), "1", "0"),
            "guest": _flag(result.get("acl_on_guest"), "1", "0"),
        }
        for radio, band in _BANDS.items():
            self.metrics["radios"][band]["clients"] = sum(
                1 for client in clients.values() if client.radio == radio
            )
        if self._state is not None:
            self._state.total_number_of_devices = self._client_count
        return list(clients.values())

    async def async_reboot(self):
        """Post the "Other" page's own restart form once; the extender then drops every session.

        The session may be renewed while the form is read. Once the restart has been posted it is never posted
        again: whatever happens next, the outcome is reported, not repeated.
        """
        form = await self._authenticated_read(self._read_restart_form)
        try:
            await self._request(form.action, data=form.fields)
        except _SessionExpired as error:
            raise ValueError(
                "EAX15 sent its login page after the restart request, so it is not known whether it "
                "restarted; check the extender before trying again"
            ) from error
        finally:
            # The session is gone after a restart.
            self._logged_in = False
            self._cookies.clear()

    async def _read_restart_form(self):
        form = _Form(await self._request("/backUpSettings.htm"), "restartForm")
        if form.fields.get("submit_flag") != "reboot":
            raise ValueError("EAX15 restart form is missing")
        return form

    @property
    def leds_assumed(self):
        """True until the extender has reported its LED at least once; then the switch shows real state."""
        return not self._led_observed

    def track_leds(self):
        """No polling: the extender reports no LED state on current firmware; it is only read after a command."""

    def untrack_leds(self):
        """Counterpart of track_leds."""

    async def _optional_led_read(self):
        """Read the LED state after a command; a failure or an empty answer keeps the commanded state."""
        try:
            result = await self._json("/refresh_led_state.aspx")
        except (_SessionExpired, aiohttp.ClientError, ValueError, TimeoutError):
            _LOGGER.debug("Optional EAX15 LED read failed", exc_info=True)
            return
        raw = {
            key: result.get(key)
            for key in (
                "led_state",
                "led_btn_state",
                "led_on",
                "led_light",
                "led_light3",
            )
        }
        _LOGGER.debug("EAX15 LED state read: %s", raw)
        state = str(result.get("led_state") or "").strip()
        if state in _LED_ON_MASKS:
            self.leds["status"] = True
        elif state == "0":
            self.leds["status"] = False
        else:
            return
        self._led_observed = True

    async def async_set_led(self, led, on):
        if led not in self.led_names:
            raise ValueError("Unknown EAX15 LED")
        await self._authenticated_read(lambda: self._write_led(bool(on)))
        self.leds[led] = bool(on)
        await self._optional_led_read()

    async def _write_led(self, on):
        """Post the LED page's own form with only the on/off choice changed."""
        page = await self._request("/led.htm")
        form = _Form(page, "ledForm")
        if "hid_led_on" not in form.fields:
            raise ValueError("EAX15 LED page is missing its form")
        fields = {
            **form.fields,
            "submit_flag": "led",
            "hid_led_on": "1" if on else "0",
            "onoff": "1" if on else "0",
        }
        result = json.loads(await self._request(form.action, data=fields))
        if not isinstance(result, dict) or str(result.get("status")) != "1":
            raise ValueError("EAX15 did not accept the LED change")

    async def async_set_guest(self, band, on):
        """Switch one band's guest network; the stock page's whole guest form is re-saved with only that flag changed."""
        await self._authenticated_read(lambda: self._write_guest(band, bool(on)))

    async def async_set_guest_wifi(self, band, ssid=None, password=None):
        """Change a guest network's name and/or passphrase on one band, or on both ("both") in a single apply.

        Connected guests have to rejoin.
        """
        if ssid is None and password is None:
            raise ValueError("Give a new guest name, a new passphrase, or both")
        await self._authenticated_read(
            lambda: self._write_guest(band, None, ssid, password)
        )

    @staticmethod
    def _bands(band):
        return tuple(BAND_SLOTS) if band == BOTH_BANDS else (band,)

    async def _write_guest(self, band, on, ssid=None, password=None):
        try:
            action, values = parse_page(await self._request("/guestNetwork.htm"))
            bands = self._bands(band)
            if all(b in BAND_SLOTS for b in bands):
                enabled = guest_enabled(values)

                def as_requested(b):
                    names = SLOTS[BAND_SLOTS[b]]["vars"]
                    return (
                        (on is None or enabled[b] == on)
                        and (ssid is None or values.get(names["ssid"]) == ssid)
                        and (
                            password is None
                            or values.get(names["password"]) == password
                        )
                    )

                if all(as_requested(b) for b in bands):
                    return  # already as requested: nothing to write
            pairs = build_post(
                values,
                band,
                on,
                ssid,
                password,
                reserved=[name for name, _ in self._ssids.values() if name],
            )
        except GuestFormError as error:
            raise ValueError(str(error)) from error
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("EAX15 guest form has duplicate field names")
        result = json.loads(await self._request(action, data=fields))
        if not isinstance(result, dict) or str(result.get("status")) != "1":
            raise ValueError("EAX15 did not accept the guest network change")
        # The extender applies the change for a while; confirm what it ended up with.
        await asyncio.sleep(min(_number(result.get("wait")) or 0, 30))
        for attempt in range(10):
            try:
                if await self._guest_confirmed(band, on, ssid, password):
                    return
                await asyncio.sleep(3)  # not applied yet: look again before giving up
            except (aiohttp.ClientError, ValueError, TimeoutError):
                await asyncio.sleep(3)
        raise ValueError(
            "EAX15 guest network change could not be confirmed; check the extender"
        )

    async def _guest_confirmed(self, band, on, ssid, password):
        await self._read_status()
        bands = self._bands(band)
        if on is not None and any(
            self.metrics["radios"][b]["guest_enabled"] != on for b in bands
        ):
            return False
        if ssid is None and password is None:
            return True
        _, values = parse_page(await self._request("/guestNetwork.htm"))
        for b in bands:
            names = SLOTS[BAND_SLOTS[b]]["vars"]
            if (ssid is not None and values.get(names["ssid"]) != ssid) or (
                password is not None and values.get(names["password"]) != password
            ):
                return False
        return True

    async def async_set_client_blocked(self, mac, blocked, network="main"):
        """Put one client on, or take it off, the extender's block list. Access control itself is never changed."""
        await self._authenticated_read(
            lambda: self._write_access(mac, bool(blocked), network)
        )

    async def _write_access(self, mac, blocked, network):
        action = _Form(
            await self._request("/connectDevices.htm"), "connectDevicesForm"
        ).action
        devices = await self._read_devices()
        try:
            pairs, _ = build_access_post(devices, mac, blocked, network)
        except AccessFormError as error:
            raise ValueError(str(error)) from error
        if pairs is None:
            return  # already as requested: nothing to write
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("EAX15 access list has duplicate entries")
        result = json.loads(await self._request(action, data=fields))
        if not isinstance(result, dict) or str(result.get("status")) != "1":
            raise ValueError("EAX15 did not accept the access control change")
        await asyncio.sleep(min(_number(result.get("wait")) or 0, 30))
        for attempt in range(10):
            try:
                if is_blocked(await self._read_devices(), mac, network) == blocked:
                    return
                await asyncio.sleep(3)  # not applied yet: look again before giving up
            except (aiohttp.ClientError, ValueError, TimeoutError):
                await asyncio.sleep(3)
        raise ValueError(
            "EAX15 access control change could not be confirmed; check the extender"
        )

    async def async_set_access_control(self, network, on):
        """Switch the extender's access control of one network on or off. The block list itself is not changed."""
        await self._authenticated_read(
            lambda: self._write_access_control(network, bool(on))
        )

    async def _write_access_control(self, network, on):
        action = _Form(
            await self._request("/connectDevices.htm"), "connectDevicesForm"
        ).action
        devices = await self._read_devices()
        try:
            pairs = build_toggle_post(devices, network, on)
        except AccessFormError as error:
            raise ValueError(str(error)) from error
        if pairs is None:
            return
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("EAX15 access list has duplicate entries")
        result = json.loads(await self._request(action, data=fields))
        if not isinstance(result, dict) or str(result.get("status")) != "1":
            raise ValueError("EAX15 did not accept the access control change")
        await asyncio.sleep(min(_number(result.get("wait")) or 0, 30))
        key = "acl_on" if network == "main" else "acl_on_guest"
        for attempt in range(10):
            try:
                after = await self._read_devices()
                if (
                    _flag(after.get(key), "1", "0") is on
                ):  # an absent or unreadable flag confirms nothing
                    self.metrics["access_control"][network] = on
                    return
                await asyncio.sleep(3)  # not applied yet: look again before giving up
            except (aiohttp.ClientError, ValueError, TimeoutError):
                await asyncio.sleep(3)
        raise ValueError(
            "EAX15 access control change could not be confirmed; check the extender"
        )

    async def async_enable_ssid(self, ssids, enable):
        raise NotImplementedError("EAX15 SSID controls are not supported")

    async def check_for_firmware_updates(self):
        """Firmware checks are not supported by this adapter."""
