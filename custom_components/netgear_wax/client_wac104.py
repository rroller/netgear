"""Experimental, read-only adapter for the WAC104 V1.0.4.21 web UI."""

import re
from html.parser import HTMLParser

import aiohttp
from yarl import URL

from .client import DeviceState, NetgearAuthenticationError, NetgearClient, WirelessClient
from .client_names import normalize_mac


class _Tables(HTMLParser):
    """Read table cells and stable language codes, independent of UI language."""

    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.tables = {}
        self.closed_tables = set()
        self.invalid_tables = set()
        self._stack = []
        self._row = None
        self._cell = None
        self._ignored = 0
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("script", "style"):
            self._ignored += 1
        if tag == "table":
            self._stack.append(attrs.get("id", ""))
            self.tables.setdefault(self._stack[-1], [])
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = ["", ""]
        if self._cell is not None and attrs.get("languagecode"):
            self._cell[1] = attrs["languagecode"]

    def handle_data(self, data):
        if self._cell is not None and not self._ignored:
            self._cell[0] += data

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._ignored = max(0, self._ignored - 1)
        elif tag in ("td", "th") and self._cell is not None:
            if self._row is not None:
                self._row.append((self._cell[0].strip(), self._cell[1]))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._stack:
                self.tables[self._stack[-1]].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            table = self._stack.pop()
            self.closed_tables.add(table)
            if self._row is not None or self._cell is not None:
                self.invalid_tables.add(table)


class NetgearWac104Client(NetgearClient):
    """Use HTTP Basic authentication and read CGI-rendered status tables."""

    supports_firmware = False
    supports_reboot = False
    supports_ssid_control = False

    def __init__(self, username, password, address, port, session):
        self._base_url = URL.build(scheme="http", host=address, port=int(port))
        self._auth = aiohttp.BasicAuth(username, password)
        self._session = session
        self._state = None
        self._client_count = None
        self._identified = False

    async def _get(self, path, params=None):
        # Never send credentials through redirects or probe other protocols.
        async with self._session.get(
            self._base_url.join(URL(path)), params=params, auth=self._auth,
            allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status in (401, 403):
                raise NetgearAuthenticationError("WAC104 rejected login")
            response.raise_for_status()
            if response.status != 200:
                raise ValueError("Unexpected WAC104 redirect or response")
            # Bound page size without trusting Content-Length.
            document = bytearray()
            while len(document) <= 524288:
                chunk = await response.content.read(min(8192, 524289 - len(document)))
                if not chunk:
                    break
                document.extend(chunk)
            if len(document) > 524288:
                raise ValueError("WAC104 page exceeded size limit")
            return document.decode("utf-8-sig", errors="replace")

    async def async_login(self):
        await self.async_get_state()

    async def _identify(self):
        settings = await self._get("/currentsetting.htm")
        if not re.search(r"^Model\s*=\s*WAC104\s*$", settings, re.M | re.I):
            raise ValueError("The selected device is not a WAC104")
        self._identified = True

    async def async_logout(self):
        """Basic authentication has no local session to release."""

    async def async_get_state(self, check_firmware=False):
        if not self._identified:
            await self._identify()
        document = await self._get("/setup.cgi", {"next_file": "RST_status.htm", "todo": "cfg_init"})
        parsed = _Tables(document)
        if "RouterInfo" not in parsed.closed_tables or "RouterInfo" in parsed.invalid_tables:
            raise ValueError("WAC104 status page is missing device identity")
        rows = parsed.tables.get("RouterInfo", [])
        fields = {row[0][1]: row[1][0] for row in rows if len(row) >= 2 and row[0][1]}
        mac = normalize_mac(fields.get("4510", ""))
        firmware = fields.get("537", "")
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac) or not firmware or "@" in firmware:
            raise ValueError("WAC104 status page is missing device identity")
        self._state = DeviceState(
            mac_address=mac, model="WAC104", device_name=fields.get("4509") or "WAC104",
            serial_number=fields.get("3221", ""), firmware_version=firmware,
            total_number_of_devices=self._client_count, stats={},
        )
        return self._state

    async def async_get_ssids(self):
        return []

    async def async_get_wireless_clients(self, radios):
        document = await self._get("/setup.cgi", {"next_file": "DEV_devices.htm", "todo": "nbtscan_refresh"})
        parsed = _Tables(document)
        if "WirelessDevice" not in parsed.closed_tables or "WirelessDevice" in parsed.invalid_tables:
            raise ValueError("WAC104 wireless-client table is missing or incomplete")
        rows = parsed.tables.get("WirelessDevice")
        if not rows:
            raise ValueError("WAC104 wireless-client table is missing")
        columns = {cell[1]: index for index, cell in enumerate(rows[0]) if cell[1]}
        if not {"192", "83", "3261", "4520"}.issubset(columns):
            raise ValueError("WAC104 wireless-client columns are unsupported")
        clients = {}
        for row in rows[1:]:
            if not any(cell[0] for cell in row):
                continue
            if len(row) < len(rows[0]):
                raise ValueError("WAC104 client row is incomplete")
            def value(code):
                return row[columns[code]][0] if code in columns else ""
            mac = normalize_mac(value("83"))
            if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
                raise ValueError("WAC104 client MAC is invalid")
            clients[mac] = WirelessClient(
                mac_address=mac, ip_address=value("71"), hostname=value("192"),
                ssid=value("3261"), radio=value("4520"), operating_system="", mode=value("597"),
            )
        self._client_count = len(clients)
        if self._state is not None:
            self._state.total_number_of_devices = self._client_count
        return list(clients.values())

    async def async_enable_ssid(self, ssids, enable):
        raise NotImplementedError("WAC104 SSID controls are not verified")

    async def check_for_firmware_updates(self):
        """Firmware checks are not supported by this read-only adapter."""
