"""Netgear API Client."""

import json
import asyncio
import logging
import time
from copy import deepcopy
from http.cookies import SimpleCookie

import aiohttp
from aiohttp import hdrs
from aiohttp.client_reqrep import ClientResponse
from typing import List, Optional

from custom_components.netgear_wax.client import (
    DeviceState,
    NetgearClient,
    NetgearAuthenticationError,
    Ssid,
    Stat,
    WirelessClient,
)
from custom_components.netgear_wax.uptime import parse_uptime
from custom_components.netgear_wax.const import STATE_REQUEST_DATA
from custom_components.netgear_wax.utils import parse_human_string, safe_cast

_LOGGER: logging.Logger = logging.getLogger(__package__)
FIRMWARE_INSTALL_TIMEOUT = 900
FIRMWARE_PROGRESS_INTERVAL = 5


class NetgearWaxClient(NetgearClient):
    """NetgearWaxClient is the client for accessing Netgear WAX access points"""

    def __init__(
        self,
        username: str,
        password: str,
        address: str,
        port: int,
        session: aiohttp.ClientSession,
    ) -> None:
        super().__init__()
        self._username = username
        self._password = password
        self._address = address
        self._session = session
        self._base_url = "https://{0}:{1}".format(address, port)
        self._lhttpdsid = ""
        self._security_token = ""
        self._internet_connectivity_check: Optional[float] = None
        self._firmware_update_available: bool | None = None
        self._firmware_latest_version: str | None = None
        self._firmware_installing = False

        _LOGGER.debug("Creating client with username %s", username)

    async def async_login(self):
        """async_login sets the lhttpdsid and security token which are needed to issues requests"""
        _LOGGER.debug("Logging in with username %s", self._username)

        # Older firmware supplies the session cookie before authentication.
        response: ClientResponse = await self._session.get(self._base_url)
        response.raise_for_status()
        lhttpdsid = self.find_lhttpdsid(response)
        if lhttpdsid is None:
            _LOGGER.debug(
                "No lhttpdsid on GET / (status %s, cookie names %s)",
                response.status,
                self.cookie_names(response),
            )

        # Login step 2 - Get security token
        data = json.dumps(
            {
                "system": {
                    "basicSettings": {
                        "adminName": self._username,
                        "adminPasswd": self._password,
                    }
                }
            }
        )
        response = await self._session.post(
            url=self._base_url + "/socketCommunication",
            data=data,
            cookies={"lhttpdsid": lhttpdsid} if lhttpdsid else None,
        )
        if response.status in (401, 403):
            raise NetgearAuthenticationError("Access point rejected login")
        response.raise_for_status()
        if not response.headers.get("security"):
            result = json.loads(await response.text())
            if isinstance(result, dict) and str(
                result.get("data", {}).get("err_code")
            ) in ("26", "27"):
                raise NetgearAuthenticationError("Access point rejected login")

        # New firmware may issue or rotate the cookie only after login.
        lhttpdsid = self.find_lhttpdsid(response) or lhttpdsid
        if lhttpdsid is None:
            _LOGGER.debug(
                "No lhttpdsid on login POST (status %s, cookie names %s)",
                response.status,
                self.cookie_names(response),
            )
            raise ValueError("Login response did not include an lhttpdsid cookie")

        # Older firmwares use a response header
        security_token = response.headers.get("security")

        # Newer firmewares return a security token in the response
        text = ""
        if security_token is None:
            text = await response.text()
            result = json.loads(text)
            if "system" in result and "security_token" in result["system"]:
                security_token = result["system"]["security_token"]

        if security_token is None:
            raise ValueError("Login response did not include a security token")

        # TODO: is python thread safe? I have no idea. If not, we should guard when settings these two values
        self._lhttpdsid = lhttpdsid
        self._security_token = security_token

    async def async_reboot(self):
        """Use the same reboot command as the firmware web interface."""
        if self.firmware_install_in_progress:
            raise ValueError("Cannot reboot during firmware installation")
        async with asyncio.timeout(15):
            await self.async_post(json.dumps({"reboot": 1}), path="/reboot")
        # Reboot invalidates the session. Authenticate again on the next poll.
        self._lhttpdsid = ""
        self._security_token = ""

    async def async_logout(self):
        """async_logout issues a log out action for the currently auth session"""
        _LOGGER.debug("Logging out with username %s", self._username)
        data = json.dumps({self._username: self._username})
        response = await self._session.post(
            url=self._base_url + "/logout",
            data=data,
            cookies=self.get_auth_cookie(),
            headers=self.get_auth_header(),
        )
        response.raise_for_status()

    async def async_get_state(
        self, check_firmware: Optional[bool] = False
    ) -> DeviceState:
        """async_get_state gets the current state from the access point (mac address, name, firmware, etc)"""
        data = deepcopy(STATE_REQUEST_DATA)

        check_connectivity = (
            self._internet_connectivity_check is None
            or time.monotonic() - self._internet_connectivity_check >= 3600
        )
        if check_connectivity:
            system_data = data["system"]
            monitor_data = system_data["monitor"]
            monitor_data["internetConnectivityStatus"] = ""

        if check_firmware:
            system_data = data["system"]
            system_data["FwUpdate"] = {"ImageAvailable": "", "ImageVersion": ""}

        request_data = json.dumps(data)

        result = await self.async_post(request_data)
        system = result["system"]
        monitor = system["monitor"]
        if check_connectivity:
            self._internet_connectivity_check = time.monotonic()

        state = DeviceState()
        info = monitor.get("DeviceInfo")
        state.uptime_seconds = (
            parse_uptime(info.get("UpTime")) if isinstance(info, dict) else None
        )
        state.firmware_version = monitor["sysVersion"]
        state.device_name = result["system"]["basicSettings"]["apName"]
        state.model = monitor["productId"]
        state.mac_address = monitor["ethernetMacAddress"]
        state.serial_number = monitor["sysSerialNumber"]
        state.total_number_of_devices = monitor["totalNumberOfDevices"]
        firmware = system.get("FwUpdate")
        if isinstance(firmware, dict):
            available = firmware.get("ImageAvailable")
            if str(available) in ("0", "1"):
                self._firmware_update_available = str(available) == "1"
                if not self._firmware_update_available:
                    self._firmware_latest_version = None
            version = firmware.get("ImageVersion")
            if self._firmware_update_available and isinstance(version, str):
                version = version.strip()
                if version not in ("", "0", "-"):
                    self._firmware_latest_version = version
        state.firmware_update_available = self._firmware_update_available
        state.firmware_latest_version = self._firmware_latest_version
        state.stats = {}

        if "stats" in monitor:
            stats = monitor["stats"]
            for lan in ["lan", "wlan0", "wlan1", "wlan2"]:
                if lan in stats:
                    state.stats[lan] = Stat(
                        (
                            safe_cast(stats[lan]["channelUtil"], int, 0)
                            if "channelUtil" in stats[lan]
                            else 0
                        ),
                        parse_human_string(stats[lan]["traffic"]),
                    )

        return state

    # {"system":{"wlanSettings":{"wlanSettingTable":{"ssidSetDetails":
    # {"SSID3":{"wlan0":{"vap1":{"vapProfileStatus":"1", "ssid":"AT&T"}},
    #           "wlan1":{"vap1":{"vapProfileStatus":"1", "ssid":"AT&T"}}}}}}}}
    async def async_get_ssids(self) -> List[Ssid]:
        """async_get_ssids gets the SSIDs from the access point. Returns a list of ssid"""
        data = json.dumps(
            {"system": {"wlanSettings": {"wlanSettingTable": {"ssidGetDetails": ""}}}}
        )
        result = await self.async_post(data)
        details = result["system"]["wlanSettings"]["wlanSettingTable"]["ssidGetDetails"]

        ssids = []
        for ssid_index, ssid_value in details.items():
            for i in range(4):
                wlan_id = "wlan" + str(i)
                if wlan_id in ssid_value:
                    ssids.extend(
                        self.load_wlan(ssid_index, wlan_id, ssid_value[wlan_id])
                    )

        return ssids

    async def async_get_wireless_clients(
        self, radios: List[str]
    ) -> List[WirelessClient]:
        """Return clients currently associated with each supplied wireless radio.

        ``optCliList`` is the endpoint used by the access point's Connected
        Clients page.  The numeric key is part of the device API, not a client
        MAC address or a pagination value.
        """
        clients = []
        for radio in radios:
            data = json.dumps(
                {"system": {"monitor": {"optCliList": {radio: {3146087: ""}}}}}
            )
            result = await self.async_post(data)
            client_list = (
                result.get("system", {})
                .get("monitor", {})
                .get("optCliList", {})
                .get(radio, {})
                .get("3146087", [])
            )

            if not isinstance(client_list, list):
                _LOGGER.warning("Unexpected connected client response for %s", radio)
                continue

            for client in client_list:
                if not isinstance(client, dict):
                    continue
                clients.append(
                    WirelessClient(
                        mac_address=str(client.get("mac", "")),
                        ip_address=str(client.get("ip", "")),
                        hostname=str(client.get("hname", "")),
                        ssid=str(client.get("ssid", "")),
                        radio=radio,
                        operating_system=str(client.get("dOs", "")),
                        mode=str(client.get("mode", "")),
                        vlan_id=str(client.get("vlanID", "")),
                        username=str(client.get("Username", "")),
                    )
                )

        return clients

    async def async_enable_ssid(self, ssids: List[Ssid], enable: bool):
        """async_enable_ssid will turn an ssid on or off. All supplied ssids but be the same ssid, but there
        can be more than one, for example 2.5 GHz and 5.0 GHz"""
        if len(ssids) == 0:
            _LOGGER.warning("No ssids supplied")
            return

        ssid_id = ssids[0].ssid_id
        status = "1" if enable else "0"
        details = {}

        for ssid in ssids:
            details[ssid.wlan_id] = {
                ssid.vap: {"vapProfileStatus": status, "ssid": ssid.ssid}
            }

        data = json.dumps(
            {
                "system": {
                    "wlanSettings": {
                        "wlanSettingTable": {"ssidSetDetails": {ssid_id: details}}
                    }
                }
            }
        )

        _LOGGER.debug("Setting SSID '%s' enabled state to %s", ssids[0].ssid, enable)
        result = await self.async_post(data)
        _LOGGER.debug("result=%s", result)

    async def check_for_firmware_updates(self):
        """check_for_firmware_updates tells the device to check for firmware updates"""
        _LOGGER.debug("Checking for firmware updates")
        data = json.dumps({"method": 5, "upgradeCheck": 0})
        await self.async_post(data, path="/LogFile")

    @property
    def firmware_install_in_progress(self) -> bool:
        """Prevent duplicate commands while monitoring the same access point."""
        return self._firmware_installing

    async def async_install_firmware(self, expected_version: str):
        """Start the web UI's online upgrade and verify the installed version."""
        if self._firmware_installing:
            raise ValueError("A firmware installation is already in progress")
        self._firmware_installing = True
        try:
            async with asyncio.timeout(FIRMWARE_INSTALL_TIMEOUT):
                state = await self.async_get_state(check_firmware=True)
                target = (state.firmware_latest_version or "").strip().lstrip("Vv")
                if not state.firmware_update_available or not target:
                    raise ValueError(
                        "The access point does not report an available firmware version"
                    )
                if target != expected_version.strip().lstrip("Vv"):
                    raise ValueError(
                        "The available firmware version changed; refresh before installing"
                    )
                # Method 5 only checks. Method 7 downloads, flashes and reboots.
                # Never retry this command on a connection error or timeout.
                await self.async_post(
                    json.dumps({"method": 7, "fwUpgrade": 0}), path="/LogFile"
                )
                await self._async_wait_for_firmware(target)
        except TimeoutError as error:
            raise ValueError(
                "Timed out waiting for firmware installation. The AP may still be upgrading; "
                "check its web interface before retrying"
            ) from error
        finally:
            self._firmware_installing = False

    async def _async_wait_for_firmware(self, target: str):
        """Poll download/flash status and tolerate the AP rebooting."""
        phase = 0  # fwPercent 0 is download, 1 is flash
        errors = {
            110: "Firmware upgrade failed",
            111: "Unable to reach the firmware metadata server",
            112: "Firmware download or upgrade is already in progress",
            113: "Firmware download failed due to a network error",
            114: "Firmware upgrade failed",
            115: "Unable to download firmware from the server",
        }
        while True:
            await asyncio.sleep(FIRMWARE_PROGRESS_INTERVAL)
            disconnected = False
            if phase < 2:
                try:
                    result = await self.async_post(
                        json.dumps({"method": 6, "fwPercent": phase}), path="/LogFile"
                    )
                except (aiohttp.ClientError, TimeoutError):
                    # Reboot may begin before the final progress response arrives.
                    disconnected = True
                else:
                    raw = result.get("percent")
                    if isinstance(raw, bool) or not str(raw).isdigit():
                        raise ValueError("Invalid firmware progress response")
                    percent = int(raw)
                    if percent in errors:
                        raise ValueError(errors[percent])
                    if not 0 <= percent <= 100:
                        raise ValueError(
                            f"Unexpected firmware progress status {percent}"
                        )
                    if percent == 100:
                        phase += 1
            if phase >= 1 or disconnected:
                try:
                    state = await self.async_get_state(check_firmware=True)
                except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
                    continue
                if state.firmware_version.strip().lstrip("Vv") == target:
                    return

    @staticmethod
    def load_wlan(ssid_index: str, wlan_id: str, vaps) -> List[Ssid]:
        """
        Returns a dictionary of ssid unique IDs to the Ssid

        ssid_index: example: SSID1, SSID2, etc
        wlan_id: example: wlan0, wlan1 where wlan0=2.5 GHz, wlan1=5.0 GHz
        vaps: "vap1": { "vapProfileStatus": 0, "ssid": "My_Network_Name", "hideNetworkName": 0, ...
        """
        ssids = []
        for vid, vap in vaps.items():
            ssid = Ssid()

            ssid.ssid_id = ssid_index
            ssid.ssid = vap["ssid"]
            ssid.vap = vid
            ssid.wlan_id = wlan_id
            ssid.enabled = "vapProfileStatus" in vap and vap["vapProfileStatus"] == 1
            ssid.ssid_index = ssid_index
            ssid.unique_id = f"{ssid_index}_{wlan_id}_{vid}_{ssid.ssid}"
            if ssid is not None:
                ssids.append(ssid)

        return ssids

    async def async_post(self, data: str, path: str = "/socketCommunication"):
        """Send an authenticated request and validate HTTP and device status."""
        if not self._lhttpdsid or not self._security_token:
            await self.async_login()

        for attempt in range(2):
            response = await self._session.post(
                url=self._base_url + path,
                data=data,
                cookies=self.get_auth_cookie(),
                headers=self.get_auth_header(),
            )
            if response.status == 401 and attempt == 0:
                response.release()
                await self.async_login()
                continue
            if response.status == 401:
                raise NetgearAuthenticationError("Access point rejected authentication")
            response.raise_for_status()
            result = json.loads(await response.text())
            status = str(result.get("status")) if isinstance(result, dict) else None
            if status == "100" and attempt == 0:
                await self.async_login()
                continue
            if status == "100":
                raise NetgearAuthenticationError(
                    f"Netgear request to {path} failed with status {status}"
                )
            if status != "0":
                raise ValueError(
                    f"Netgear request to {path} failed with status {status}"
                )
            return result

    def get_auth_cookie(self) -> dict:
        return {"lhttpdsid": self._lhttpdsid}

    def get_auth_header(self) -> dict:
        return {"security": self._security_token}

    @classmethod
    def find_lhttpdsid(cls, response: ClientResponse) -> Optional[str]:
        """Find the newest nonempty session cookie, including redirects."""
        for item in reversed((*response.history, response)):
            if value := cls.get_cookies(item).get("lhttpdsid"):
                return value
        return None

    @classmethod
    def cookie_names(cls, response: ClientResponse) -> List[str]:
        """Return cookie names from the response chain without their values."""
        return sorted(
            {
                name
                for item in (*response.history, response)
                for name in cls.get_cookies(item)
            }
        )

    @staticmethod
    def get_cookies(response: ClientResponse) -> dict:
        """Read actual cookies without treating Set-Cookie attributes as names."""
        cookies = {name: morsel.value for name, morsel in response.cookies.items()}
        for cookie_headers in response.headers.getall(hdrs.SET_COOKIE, ()):
            parsed = SimpleCookie()
            parsed.load(cookie_headers)
            cookies.update({name: morsel.value for name, morsel in parsed.items()})
        return cookies
