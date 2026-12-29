"""Experimental read-only WAX220 V1.0.3.6 management adapter."""

import ast
import json
import logging
import re
from html import unescape
from html.parser import HTMLParser

import aiohttp
from yarl import URL

from .client import (
    DeviceState,
    NetgearAuthenticationError,
    NetgearClient,
    WirelessClient,
)
from .client_names import normalize_mac
from .uptime import parse_uptime

_LOGGER = logging.getLogger(__name__)


class NetgearSessionBusyError(ValueError):
    """Another administrator owns the AP session; credentials are still valid."""


class _SessionExpired(Exception):
    """The current session must be renewed before another read."""


def _js_string(document, name):
    """Read a string literal without evaluating firmware JavaScript."""
    match = re.search(
        r"\b" + re.escape(name) + r"""\s*=\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""",
        document,
    )
    if not match or "<%" in match[1]:
        raise ValueError("Management page is missing an expected field")
    try:
        value = ast.literal_eval(match[1].replace(r"\/", "/"))
    except (ValueError, SyntaxError) as error:
        raise ValueError("Invalid WAX220 string field") from error
    return value


def _token(document):
    match = re.search(r"""\banticsrf\s*:\s*['"]([^'"<>\s]+)['"]""", document)
    if not match:
        raise ValueError("Management page is missing an anti-CSRF token")
    return match[1]


class _Identity(HTMLParser):
    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.fields = {}
        self._field = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "td":
            field = attrs.get("myid")
            self._field = (
                field
                if field
                in {"lan1_mac_text", "lan_mac_text", "Device_Serial_Number_text"}
                else None
            )
            if self._field:
                self.fields[self._field] = ""

    def handle_data(self, data):
        if self._field:
            self.fields[self._field] += data

    def handle_endtag(self, tag):
        if tag == "td":
            self._field = None


class NetgearWax220Client(NetgearClient):
    """Read the stock HTTPS UI; do not expose unverified write operations."""

    model_name = "WAX220"
    login_paths = ("/", "/sysauth.htm")
    login_redirect_prefix = None

    supports_firmware = False
    supports_reboot = False
    supports_ssid_control = False

    def __init__(self, username, password, address, port, session):
        self._username = username
        self._password = password
        self._base_url = URL.build(scheme="https", host=address, port=int(port))
        self._session = session
        self._cookies = {}
        self._logged_in = False
        self._login_page_model = ""
        self._state = None
        self._client_count = None
        self._last_response_headers = {}

    async def _request(self, path, data=None, login=False, allowed_redirect=None):
        url = self._base_url.join(URL(unescape(path)))
        if url.origin() != self._base_url.origin() or url.user is not None:
            raise ValueError(
                f"{self.model_name} request points outside the selected device"
            )
        method = self._session.get if data is None else self._session.post
        kwargs = {"allow_redirects": False, "timeout": aiohttp.ClientTimeout(total=10)}
        if self._cookies:
            # These APs reject aiohttp's quoted serialization of base64 cookies.
            # Accept only HTTP token names and unquoted cookie-octet values.
            if any(
                not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                or not re.fullmatch(
                    r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*", value
                )
                for name, value in self._cookies.items()
            ):
                raise ValueError("Invalid management session cookie")
            kwargs["headers"] = {
                "Cookie": "; ".join(
                    f"{name}={value}" for name, value in self._cookies.items()
                )
            }
        if data is not None:
            kwargs["data"] = data
        async with method(url, **kwargs) as response:
            self._last_response_headers = response.headers
            self._cookies.update(
                {name: morsel.value for name, morsel in response.cookies.items()}
            )
            if response.status in (401, 403):
                if self._logged_in:
                    raise _SessionExpired
                raise NetgearAuthenticationError(
                    f"{self.model_name} rejected authentication"
                )
            if response.status in (301, 302, 303, 307, 308):
                location = url.join(URL(response.headers.get("Location", "/")))
                if (
                    login
                    and self.login_redirect_prefix
                    and location.origin() == self._base_url.origin()
                    and location.path.startswith(self.login_redirect_prefix)
                ):
                    return ""
                if (
                    location.origin() == self._base_url.origin()
                    and location.path in self.login_paths
                ):
                    raise _SessionExpired
                if (
                    allowed_redirect
                    and location.origin() == self._base_url.origin()
                    and location.path == allowed_redirect
                ):
                    return ""
                raise ValueError("Unexpected WAX220 redirect")
            response.raise_for_status()
            if response.status != 200:
                raise ValueError("Unexpected WAX220 response")
            body = bytearray()
            while len(body) <= 1048576:
                chunk = await response.content.read(min(8192, 1048577 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            if len(body) > 1048576:
                raise ValueError(f"{self.model_name} response exceeded size limit")
            document = body.decode("utf-8-sig", errors="replace")
            if not login and "redirect_flag" in document:
                if _js_string(document, "page").lstrip("/") == "sysauth.htm":
                    raise _SessionExpired
                raise ValueError("Unexpected WAX220 page redirect")
            if not login and (
                "password_plain_text" in document or 'src="script/login.js"' in document
            ):
                raise _SessionExpired
            return document

    async def async_login(self):
        self._logged_in = False
        self._cookies.clear()
        try:
            login_page = await self._request("/sysauth.htm", login=True)
            title = re.search(
                r"<title>\s*NETGEAR\s+([A-Za-z0-9]+)\s*</title>", login_page, re.I
            )
            self._login_page_model = title[1] if title else ""
            script = await self._request("/script/login.js", login=True)
            ts = _js_string(script, "ts")
            path = URL("/sso_login.cgi").with_query("sysauth.htm timestamp=" + ts)
            result = json.loads(
                await self._request(
                    str(path),
                    data={
                        "anticsrf": _token(script),
                        "submitType": "sso_login",
                        "username": self._username,
                        "password": self._password,
                    },
                    login=True,
                )
            )
            status = str(result.get("status")) if isinstance(result, dict) else None
            if status in ("2", "3"):
                raise NetgearAuthenticationError(
                    f"{self.model_name} rejected credentials or temporarily locked login"
                )
            if status == "1":
                raise NetgearSessionBusyError(
                    f"{self.model_name} already has an administrator session; log out of its web UI"
                )
            if status != "0":
                raise ValueError("Unexpected WAX220 login response")
            self._logged_in = True
        except _SessionExpired as error:
            raise ValueError(
                f"{self.model_name} login flow returned an unexpected redirect"
            ) from error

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
                raise ValueError(
                    f"{self.model_name} session could not be established"
                ) from error

    async def async_logout(self):
        if not self._logged_in:
            return
        try:
            await self._request("/LGO_logout.htm", login=True)
        except _SessionExpired:
            pass
        finally:
            self._logged_in = False
            self._cookies.clear()

    async def async_get_state(self, check_firmware=False):
        return await self._authenticated_read(self._read_state)

    async def _read_state(self):
        document = await self._request("/device_status.htm")
        script = await self._request("/script/device_status.js")
        model = _js_string(script, "model_name") or self._login_page_model
        if model != self.model_name:
            raise ValueError(f"The selected device is not a {self.model_name}")
        fields = _Identity(document).fields
        mac = normalize_mac(
            fields.get("lan_mac_text", "") or fields.get("lan1_mac_text", "")
        )
        firmware = _js_string(script, "firmwareversion").strip()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac) or not firmware:
            raise ValueError(f"{self.model_name} status is missing device identity")
        self._state = DeviceState(
            uptime_seconds=await self._optional_uptime(script),
            model=model,
            device_name=_js_string(script, "devicename") or model,
            serial_number=fields.get("Device_Serial_Number_text", "").strip(),
            mac_address=mac,
            firmware_version=firmware,
            total_number_of_devices=self._client_count,
            stats={},
        )
        return self._state

    async def _optional_uptime(self, script=None):
        try:
            return await self._read_uptime(script)
        except NetgearAuthenticationError:
            raise
        except (aiohttp.ClientError, ValueError, TimeoutError):
            _LOGGER.debug("Optional AP uptime could not be read")
            return None

    async def _read_uptime(self, script):
        # Bind URL and token to the sync_deviceinfo function, not another form.
        match = re.search(
            r"function\s+sync_deviceinfo\s*\([^)]*\)\s*\{(.*?)(?=\bfunction\s|\Z)",
            script,
            re.S,
        )
        if not match:
            return None
        section = match[1]
        url = re.search(r"\burl\s*:\s*['\"]([^'\"<>]+)['\"]", section)
        if not url:
            return None
        path = unescape(url[1])
        if self._base_url.join(URL(path)).path != "/apply.cgi":
            raise ValueError("Unsupported uptime request URL")
        result = json.loads(
            await self._request(
                path,
                data={
                    "anticsrf": _token(section),
                    "submitType": "sync_deviceinfo",
                    "time": 1,
                    "mem": 1,
                },
            )
        )
        return parse_uptime(result.get("uptime")) if isinstance(result, dict) else None

    async def async_get_ssids(self):
        return []

    async def async_get_wireless_clients(self, radios):
        return await self._authenticated_read(self._read_clients)

    async def _read_clients(self):
        script = await self._request("/script/wireless_connections.js")
        match = re.search(r"""\burl\s*:\s*['"]([^'"<>]+)['"]""", script)
        if not match:
            raise ValueError(f"{self.model_name} client request URL is missing")
        path = unescape(match[1])
        if self._base_url.join(URL(path)).path != "/apply.cgi":
            raise ValueError(f"{self.model_name} client request URL is unsupported")
        result = json.loads(
            await self._request(
                path, data={"anticsrf": _token(script), "submitType": "get_lan_dev"}
            )
        )
        return self._parse_clients(result)

    def _parse_clients(self, result):
        """Parse the common network/association shape after protocol-specific reads."""
        if not isinstance(result, dict) or not isinstance(result.get("wifinets"), list):
            raise ValueError(
                f"{self.model_name} client response is missing wireless networks"
            )
        clients = {}
        for radio in result["wifinets"]:
            # The stock UI skips absent radios and records with no device.
            if radio is None or isinstance(radio, dict) and radio.get("device") == "":
                continue
            if not isinstance(radio, dict) or not isinstance(
                radio.get("networks"), list
            ):
                raise ValueError(
                    f"{self.model_name} wireless network data is incomplete"
                )
            if radio.get("opmode") in ("sta", "wds_sta", "wds_bridge", "mon"):
                continue
            if radio.get("opmode") not in ("ap", "wds_ap", "sta_ap"):
                raise ValueError(
                    f"{self.model_name} wireless operating mode is unsupported"
                )
            for network in radio["networks"]:
                if not isinstance(network, dict) or "up" not in network:
                    raise ValueError(
                        f"{self.model_name} wireless network state is incomplete"
                    )
                if (
                    str(network["up"]).lower() != "true"
                    or network.get("bssid") == "00:00:00:00:00:00"
                    or not network.get("ssid")
                    or str(network.get("nawds")) == "1"
                    or "sta_ap_2" in network.get("networkname", "")
                ):
                    continue
                associations = network.get("assoclist")
                if isinstance(associations, dict):
                    associations = associations.values()
                elif not isinstance(associations, list):
                    raise ValueError(
                        f"{self.model_name} association list is incomplete"
                    )
                for station in associations:
                    if not station:
                        continue
                    if not isinstance(station, dict):
                        raise ValueError(f"{self.model_name} client record is invalid")
                    mac = normalize_mac(station.get("mac", ""))
                    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
                        raise ValueError(f"{self.model_name} client MAC is invalid")
                    ip_address = station.get("ipaddr") or ""
                    if ip_address in ("0.0.0.0", "::"):
                        ip_address = ""
                    clients[mac] = WirelessClient(
                        mac_address=mac,
                        ip_address=ip_address,
                        hostname=station.get("hostname") or "",
                        ssid=network["ssid"],
                        radio=radio.get("device", ""),
                        operating_system=station.get("operating_system") or "",
                        mode=station.get("MODE") or radio.get("opmode", ""),
                    )
        self._client_count = len(clients)
        if self._state is not None:
            self._state.total_number_of_devices = self._client_count
        return list(clients.values())

    async def async_enable_ssid(self, ssids, enable):
        raise NotImplementedError(f"{self.model_name} SSID controls are not verified")

    async def check_for_firmware_updates(self):
        """Firmware checks are not supported by this adapter."""
