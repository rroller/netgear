"""WAC104 web UI adapter; additional controls require owner validation."""

import asyncio
import logging
import math
import re
import time
from html.parser import HTMLParser

import aiohttp
from yarl import URL

from .client import (
    DeviceState,
    NetgearAuthenticationError,
    NetgearClient,
    WirelessClient,
    Ssid,
    InterfaceStatistics,
)
from .client_names import normalize_mac
from .wac104_forms import Forms
from .uptime import parse_uptime

_LOGGER = logging.getLogger(__name__)
FIRMWARE_TIMEOUT = 900
FIRMWARE_POLL_INTERVAL = 5
RADIO_TIMEOUT = 120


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

    interface_statistic_interfaces = ("lan", "wlan0", "wlan1")
    supports_firmware = True
    supports_reboot = True
    supports_ssid_control = True
    firmware_check_timeout = 45

    def __init__(self, username, password, address, port, session):
        self._base_url = URL.build(scheme="http", host=address, port=int(port))
        self._auth = aiohttp.BasicAuth(username, password)
        self._session = session
        self._state = None
        self._client_count = None
        self._identified = False
        self._operation_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._firmware_installing = False
        self._pending_install_target = None
        self._pending_install_mac = None
        self._firmware_available = None
        self._firmware_latest = None
        self._radios = []

    async def _get(self, path, params=None):
        return await self._request(path, params=params)

    async def _request(self, path, params=None, data=None, allowed_redirects=()):
        url = self._base_url.join(URL(path))
        if url.origin() != self._base_url.origin() or url.user is not None:
            raise ValueError("WAC104 control URL points outside the selected AP")
        method = self._session.get if data is None else self._session.post
        kwargs = dict(
            auth=self._auth,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=10),
        )
        if params is not None:
            kwargs["params"] = params
        if data is not None:
            kwargs["data"] = data
        async with self._request_lock:
            async with method(url, **kwargs) as response:
                if response.status in (401, 403):
                    raise NetgearAuthenticationError("WAC104 rejected login")
                if response.status in (301, 302, 303, 307, 308):
                    target = url.join(URL(response.headers.get("Location", "")))
                    if (
                        allowed_redirects
                        and target.origin() == self._base_url.origin()
                        and target.path.lstrip("/") in allowed_redirects
                        and not target.query
                    ):
                        return target.path.lstrip("/")
                    raise ValueError("Unexpected WAC104 redirect or response")
                if response.status >= 400 and (
                    data is not None or "SID" in (params or {}) or "SID" in url.query
                ):
                    # The form URL can contain a SID; never put it in an exception.
                    raise ValueError(f"WAC104 command returned HTTP {response.status}")
                response.raise_for_status()
                if response.status != 200:
                    raise ValueError("Unexpected WAC104 redirect or response")
                document = bytearray()
                while len(document) <= 524288:
                    chunk = await response.content.read(
                        min(8192, 524289 - len(document))
                    )
                    if not chunk:
                        break
                    document.extend(chunk)
                if len(document) > 524288:
                    raise ValueError("WAC104 page exceeded size limit")
                return document.decode("utf-8-sig", errors="replace")

    def _form(self, document, required):
        action, fields = Forms(document).select(required | {"SID"})
        target = self._base_url.join(URL(action))
        if (
            target.origin() != self._base_url.origin()
            or target.path != "/setup.cgi"
            or target.user is not None
        ):
            raise ValueError("WAC104 form action is unsupported")
        if not fields["SID"] or any(
            re.search(r"@[A-Za-z0-9_]+#", value) for value in fields.values()
        ):
            raise ValueError("WAC104 form contains unresolved fields")
        return target.path_qs, fields

    @property
    def firmware_install_in_progress(self):
        return self._firmware_installing or self._pending_install_target is not None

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
        document = await self._get(
            "/setup.cgi", {"next_file": "RST_status.htm", "todo": "cfg_init"}
        )
        parsed = _Tables(document)
        if (
            "RouterInfo" not in parsed.closed_tables
            or "RouterInfo" in parsed.invalid_tables
        ):
            raise ValueError("WAC104 status page is missing device identity")
        rows = parsed.tables.get("RouterInfo", [])
        fields = {row[0][1]: row[1][0] for row in rows if len(row) >= 2 and row[0][1]}
        mac = normalize_mac(fields.get("4510", ""))
        firmware = fields.get("537", "")
        if (
            not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac)
            or not firmware
            or "@" in firmware
        ):
            raise ValueError("WAC104 status page is missing device identity")
        if self._firmware_latest and self._firmware_latest.lstrip(
            "Vv"
        ) == firmware.lstrip("Vv"):
            self._firmware_available, self._firmware_latest = False, None
        if (
            self._pending_install_target is not None
            and mac == self._pending_install_mac
            and firmware.lstrip("Vv") == self._pending_install_target
        ):
            self._pending_install_target = None
            self._pending_install_mac = None
        self._state = DeviceState(
            mac_address=mac,
            model="WAC104",
            device_name=fields.get("4509") or "WAC104",
            serial_number=fields.get("3221", ""),
            firmware_version=firmware,
            uptime_seconds=parse_uptime(fields.get("649")),
            total_number_of_devices=self._client_count,
            stats={},
            firmware_update_available=self._firmware_available,
            firmware_latest_version=self._firmware_latest,
        )
        if check_firmware and not self.firmware_install_in_progress:
            try:
                self._state.interface_stats = await self._read_statistics()
            except NetgearAuthenticationError:
                raise
            except (aiohttp.ClientError, ValueError, TimeoutError):
                _LOGGER.debug("WAC104 statistics unavailable")
        return self._state

    async def _radio_form(self):
        document = await self._get(
            "/setup.cgi", {"next_file": "WLG_dualband_adv.htm", "todo": "cfg_init"}
        )
        action, fields = self._form(
            document,
            {"h_enable_ap", "h_enable_ap_an", "this_file", "next_file", "todo"},
        )
        if (
            fields["this_file"] != "WLG_dualband_adv.htm"
            or fields["next_file"] != "WLG_dualband_adv.htm"
        ):
            raise ValueError("WAC104 radio settings form is unsupported")
        if any(
            fields[key] not in ("enable", "disable")
            for key in ("h_enable_ap", "h_enable_ap_an")
        ):
            raise ValueError("WAC104 radio state is unsupported")
        return action, fields

    async def async_get_ssids(self):
        # These switches control complete bands, not individual security profiles.
        if self.firmware_install_in_progress:
            return self._radios
        try:
            _, fields = await self._radio_form()
        except NetgearAuthenticationError:
            raise
        except (aiohttp.ClientError, ValueError, TimeoutError):
            _LOGGER.debug("WAC104 radio settings unavailable")
            for radio in self._radios:
                radio.enabled = None
            return self._radios
        radios = []
        for index, (name, key) in enumerate(
            (("2.4 GHz radio", "h_enable_ap"), ("5 GHz radio", "h_enable_ap_an"))
        ):
            radio = Ssid(
                ssid=name,
                wlan_id=f"wlan{index}",
                enabled=fields[key] == "enable",
                ssid_index=100 + index,
            )
            radio.ssid_id = f"radio:wlan{index}"
            radios.append(radio)
        self._radios = radios
        return radios

    async def async_get_wireless_clients(self, radios):
        document = await self._get(
            "/setup.cgi", {"next_file": "DEV_devices.htm", "todo": "nbtscan_refresh"}
        )
        parsed = _Tables(document)
        if (
            "WirelessDevice" not in parsed.closed_tables
            or "WirelessDevice" in parsed.invalid_tables
        ):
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
                mac_address=mac,
                ip_address=value("71"),
                hostname=value("192"),
                ssid=value("3261"),
                radio=value("4520"),
                operating_system="",
                mode=value("597"),
            )
        self._client_count = len(clients)
        if self._state is not None:
            self._state.total_number_of_devices = self._client_count
        return list(clients.values())

    async def async_enable_ssid(self, ssids, enable):
        changes = {}
        for radio in ssids:
            if (
                radio.wlan_id not in ("wlan0", "wlan1")
                or radio.ssid_id != f"radio:{radio.wlan_id}"
            ):
                raise ValueError("WAC104 only supports whole-radio controls")
            changes["h_enable_ap" if radio.wlan_id == "wlan0" else "h_enable_ap_an"] = (
                "enable" if enable else "disable"
            )
        if not changes:
            raise ValueError("No WAC104 radio was selected")
        async with self._operation_lock:
            if self.firmware_install_in_progress:
                raise ValueError("Cannot change radios during firmware installation")
            await self._verify_control_identity()
            action, fields = await self._radio_form()
            fields.update(changes)
            for key in changes:
                visible = key[2:]
                if enable:
                    fields[visible] = visible
                else:
                    fields.pop(visible, None)
            fields.update(todo="save", save_only="0", Apply="Apply")
            await self._request(
                action,
                data=fields,
                allowed_redirects=("update_setting.htm", "WLG_dualband_adv.htm"),
            )
            # Never resend a potentially accepted mutation. Confirm by reading.
            async with asyncio.timeout(RADIO_TIMEOUT):
                while True:
                    _, current = await self._radio_form()
                    if all(current[key] == value for key, value in changes.items()):
                        return
                    await asyncio.sleep(3)

    async def async_reboot(self):
        async with self._operation_lock:
            if self.firmware_install_in_progress:
                raise ValueError("Cannot reboot during firmware installation")
            await self._verify_control_identity()
            document = await self._get(
                "/setup.cgi", {"next_file": "UPG_upgrade.htm", "todo": "cfg_init"}
            )
            action, fields = self._session_form(document)
            result = await self._request(
                action,
                data={
                    "SID": fields["SID"],
                    "todo": "reboot",
                    "next_file": "reboot_pg.htm",
                },
                allowed_redirects=("reboot_pg.htm",),
            )
            if "reboot_pg.htm" not in result and not re.search(
                r'languagecode\s*=\s*["\']630["\']', result, re.I
            ):
                raise ValueError(
                    "WAC104 reboot was not confirmed; check the AP before retrying"
                )

    def _session_form(self, document):
        candidates = [
            form
            for form in Forms(document).forms
            if form["closed"]
            and set(form["fields"]) == {"SID"}
            and self._base_url.join(URL(form["action"])).path == "/setup.cgi"
        ]
        if len(candidates) != 1:
            raise ValueError("WAC104 session form is missing or ambiguous")
        return self._form_for_sid(candidates[0])

    async def _verify_control_identity(self):
        previous_state = self._state
        previous = previous_state.mac_address if previous_state is not None else None
        current = await self.async_get_state()
        if previous is not None and current.mac_address != previous:
            self._state = previous_state
            raise ValueError("A different device answered before the WAC104 command")

    def _form_for_sid(self, form):
        target = self._base_url.join(URL(form["action"]))
        sid = form["fields"].get("SID", "")
        if (
            target.origin() != self._base_url.origin()
            or target.path != "/setup.cgi"
            or target.user is not None
            or not sid
            or re.search(r"@[A-Za-z0-9_]+#", sid)
        ):
            raise ValueError("WAC104 session form is invalid")
        return target.path_qs, {"SID": sid}

    async def _read_statistics(self):
        parsed = _Tables(
            await self._get(
                "/setup.cgi", {"next_file": "RST_stattbl.htm", "todo": "cfg_init"}
            )
        )
        rows = parsed.tables.get("SystemStatus")
        if (
            not rows
            or "SystemStatus" not in parsed.closed_tables
            or "SystemStatus" in parsed.invalid_tables
        ):
            raise ValueError("WAC104 statistics table is missing")
        columns = {cell[1]: index for index, cell in enumerate(rows[0]) if cell[1]}
        if not {"644", "645", "647", "648"} <= columns.keys():
            raise ValueError("WAC104 statistics columns are unsupported")
        result = {}
        for row in rows[1:]:
            if not row or len(row) < len(rows[0]):
                continue  # Additional LAN port rows share the first row's counters.
            port = row[0][0].strip()
            interface = (
                "lan"
                if port.startswith("LAN")
                else (
                    "wlan0"
                    if port.startswith("2.4G")
                    else "wlan1" if port.startswith("5G") else None
                )
            )
            if interface is None or interface in result:
                continue
            values = [
                row[columns[code]][0].replace(",", "").strip()
                for code in ("644", "645", "647", "648")
            ]
            if not all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) for value in values):
                continue
            if not all(value.isdigit() for value in values[:2]) or not all(
                math.isfinite(float(value)) for value in values[2:]
            ):
                continue
            result[interface] = InterfaceStatistics(
                int(values[0]), int(values[1]), float(values[2]), float(values[3])
            )
        return result

    async def check_for_firmware_updates(self):
        async with self._operation_lock:
            if not self.firmware_install_in_progress:
                await self._check_firmware()

    async def _check_firmware(self):
        document = await self._get(
            "/setup.cgi", {"next_file": "UPG_upgrade.htm", "todo": "cfg_init"}
        )
        action, fields = self._session_form(document)
        result = await self._request(
            action,
            params={"todo": "upg_detfw", "SID": fields["SID"]},
            allowed_redirects=(
                "VER_check.htm",
                "VER_fw_found.htm",
                "VER_fw_not_found.htm",
                "VER_check_error.htm",
            ),
        )
        async with asyncio.timeout(self.firmware_check_timeout):
            while True:
                page = self._firmware_page(result)
                if page == "VER_fw_found.htm":
                    if result.strip() == page:
                        result = await self._get("/" + page)
                    _, fields = self._form(result, {"todo", "this_file"})
                    if fields["todo"] != "upgrade_img" or fields["this_file"] != page:
                        raise ValueError("WAC104 firmware offer is invalid")
                    version = self._new_version(result)
                    self._firmware_available, self._firmware_latest = True, version
                    return
                if page == "VER_fw_not_found.htm":
                    self._firmware_available, self._firmware_latest = False, None
                    return
                if page in (
                    "VER_check_error.htm",
                    "UPG_fw_error.htm",
                    "UPG_wrong_file.htm",
                ):
                    raise ValueError("WAC104 firmware check failed")
                await asyncio.sleep(2)
                result = await self._get("/setup.cgi", {"todo": "get_next_page"})

    @staticmethod
    def _firmware_page(document):
        value = document.strip()
        pages = (
            "VER_check.htm",
            "VER_fw_found.htm",
            "VER_fw_not_found.htm",
            "VER_check_error.htm",
            "CheckNewFW_upgrade_downloading.htm",
            "CheckNewFW_upgrade_writing.htm",
            "UPG_fw_error.htm",
            "UPG_wrong_file.htm",
            "reboot_pg.htm",
        )
        if value in pages:
            return value
        if not value or value in ("1", "2", "3"):
            return None
        if "<" not in value:
            raise ValueError("WAC104 returned an unexpected firmware progress page")
        if re.search(r'languagecode\s*=\s*["\'](?:823|747)["\']', value, re.I):
            return "VER_check_error.htm"
        if (
            re.search(r'name=["\']todo["\']\s+value=["\']upgrade_img["\']', value, re.I)
            and "get_next_page" in value
        ):
            return "CheckNewFW_upgrade_downloading.htm"
        if "pgbarcount" in value and "stop" in value:
            return "CheckNewFW_upgrade_writing.htm"
        for page in pages:
            if re.search(
                r'name=["\']this_file["\']\s+value=["\']' + re.escape(page), value, re.I
            ):
                return page
        if 'languageCode="826"' in value or 'languagecode="826"' in value:
            return "VER_fw_found.htm"
        if 'languageCode="832"' in value or 'languagecode="832"' in value:
            return "VER_fw_not_found.htm"
        raise ValueError("WAC104 firmware progress response is unsupported")

    @staticmethod
    def _new_version(document):
        for rows in _Tables(document).tables.values():
            for row in rows:
                if len(row) >= 2 and row[0][1] == "826":
                    version = row[1][0].strip()
                    if re.fullmatch(
                        r"[Vv]?[0-9]+(?:\.[0-9]+){2,}(?:[-_A-Za-z0-9.]*)?", version
                    ):
                        return version
        raise ValueError("WAC104 advertised firmware version is missing")

    async def async_install_firmware(self, expected_version):
        if self.firmware_install_in_progress:
            raise ValueError("A firmware installation is already in progress")
        self._firmware_installing = True
        try:
            async with self._operation_lock:
                await self._verify_control_identity()
                await self._check_firmware()
                if not self._firmware_available or self._firmware_latest.lstrip(
                    "Vv"
                ) != expected_version.lstrip("Vv"):
                    raise ValueError(
                        "WAC104 advertised firmware changed; refresh before installing"
                    )
                before = await self.async_get_state()
                offer = await self._get("/VER_fw_found.htm")
                action, fields = self._form(offer, {"todo", "this_file"})
                if fields["todo"] != "upgrade_img" or self._new_version(offer).lstrip(
                    "Vv"
                ) != expected_version.lstrip("Vv"):
                    raise ValueError("WAC104 firmware offer changed")
                self._pending_install_target = expected_version.lstrip("Vv")
                self._pending_install_mac = before.mac_address
                try:
                    await self._request(
                        action,
                        data=fields,
                        allowed_redirects=(
                            "CheckNewFW_upgrade_downloading.htm",
                            "CheckNewFW_upgrade_writing.htm",
                        ),
                    )
                except (aiohttp.ClientConnectionError, TimeoutError):
                    pass  # Submission can reboot the AP; never resend it.
            async with asyncio.timeout(FIRMWARE_TIMEOUT):
                while True:
                    await asyncio.sleep(FIRMWARE_POLL_INTERVAL)
                    try:
                        current = await self.async_get_state()
                    except NetgearAuthenticationError:
                        raise
                    except (aiohttp.ClientError, ValueError, TimeoutError):
                        current = None
                    if (
                        current is not None
                        and current.mac_address != before.mac_address
                    ):
                        raise ValueError(
                            "A different device answered during firmware installation"
                        )
                    if current is not None and current.firmware_version.lstrip(
                        "Vv"
                    ) == expected_version.lstrip("Vv"):
                        self._firmware_available, self._firmware_latest = False, None
                        self._pending_install_target = None
                        self._pending_install_mac = None
                        return
                    try:
                        progress = await self._get(
                            "/setup.cgi", {"todo": "get_next_page"}
                        )
                    except (aiohttp.ClientError, TimeoutError):
                        continue
                    page = self._firmware_page(progress)
                    if page in (
                        "UPG_fw_error.htm",
                        "UPG_wrong_file.htm",
                        "VER_check_error.htm",
                    ):
                        raise ValueError("WAC104 firmware installation failed")
                    if page in (
                        "CheckNewFW_upgrade_downloading.htm",
                        "CheckNewFW_upgrade_writing.htm",
                    ):
                        await self._get("/" + page)
        finally:
            self._firmware_installing = False
