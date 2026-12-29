"""A simulated EAX15 (V1.0.3.36) web UI for testing the client without hardware.

It mirrors what was observed on a real unit: base64 form login, one administrator session with a 4 minute
idle timeout, JSON data endpoints, page-embedded values with a fresh ``timestamp`` in every form action, a
full-form guest save that is applied after a delay, an LED form whose state cannot be read back, and a
restart that drops the session and the connection for a while. Time is injected, so tests move it by hand.
All names, addresses and passphrases are invented.
"""

import base64
import json
import re
from urllib.parse import parse_qsl

from aiohttp import web

GUEST_HIDDEN = (
    "wifi2GHzSSID wifiAPMode wifiSSIDBroadcast wifiAllowGuest wifiSecOptions wifiWEPAuthType wifiWEPEncrStr "
    "wifi2GHzKeyNum wifiWEPKey1 wifiWEPKey2 wifiWEPKey3 wifiWEPKey4 wifi2GHzPassword "
    "wifi5GHzSSID wifiAPMode5g wifiSSIDBroadcast5g wifiAllowGuest5g wifiPwd5g wifiSecOptions5g wifiWEPAuthType5g "
    "wifiWEPEncrStr5g wifi5GHzKeyNum wifiWEPKey5g1 wifiWEPKey5g2 wifiWEPKey5g3 wifiWEPKey5g4 wifi5GHzPassword "
    "wifi5GHzSSID2 wifiAPMode5g2 wifiSSIDBroadcast5g2 wifiAllowGuest5g2 wifiPwd5g2 wifiSecOptions5g2 "
    "wifiWEPAuthType5g2 wifiWEPEncrStr5g2 wifi5GHzKeyNum2 wifiWEPKey5g12 wifiWEPKey5g22 wifiWEPKey5g32 "
    "wifiWEPKey5g42 wifi5GHzPassword2"
).split()
LOGIN_REDIRECT = '<HTML><HEAD>\n<script>\nlocation.href="login.html";\n</script>\n</HEAD>\n<BODY bgcolor=#ffffff>\n</body>\n</html>\n'
_ENTITIES = {"_": "&#95;", "-": "&#45;"}


def _encode(text):
    return "".join(_ENTITIES.get(char, char) for char in text)


def _b64(text):
    return base64.b64decode(text).decode()


class FakeEax15:
    def __init__(
        self,
        username="admin",
        password="not-a-real-password",
        idle_timeout=240,
        apply_wait=3,
        reboot_seconds=50,
        reports_led=False,
    ):
        self.username, self.password = username, password
        self.idle_timeout, self.apply_wait, self.reboot_seconds = (
            idle_timeout,
            apply_wait,
            reboot_seconds,
        )
        self.reports_led = reports_led
        self.now = 1000.0
        self.session = None  # (token, last_seen)
        self.down_until = 0.0
        self.led_on = True
        self.leds_posted = []
        self.guest_posts = []
        self.reboots = 0
        self.reboot_posts = (
            0  # every restart POST that reached the admin endpoint, accepted or not
        )
        self.reboot_login_page = (
            False  # answer the restart POST with the login page (session lapsed)
        )
        self.status_without_radios = (
            False  # refresh_status.aspx carries only the version block
        )
        self.devices_missing = set()  # keys left out of refresh_dev.aspx
        self.drop_after_acl_post = (
            set()
        )  # keys that vanish from refresh_dev.aspx once a toggle was posted
        self.drop_after_access_post = set()  # likewise after a block/allow post
        self.block_field_missing = (
            set()
        )  # MACs (upper case) whose entry has no block field
        self.acl = {"main": False, "guest": False}
        self.deny = set()  # blocked MACs (upper case)
        self.offline_blocked = {}  # MAC -> name, blocked clients that are not connected
        self.access_posts = []
        self.logins = 0
        self.guest = {
            "24": dict(
                ap=False,
                bc=True,
                allow=False,
                sec="6",
                ssid="Guest_EXT",
                password="guest-pass-24",
            ),
            "5g": dict(
                ap=False,
                bc=True,
                allow=False,
                sec="6",
                ssid="Guest_5GEXT",
                password="guest-pass-5g",
            ),
        }
        self._pending_guest = None  # (apply_at, slots)
        self.clients = [
            dict(
                channel="11",
                ifname="wl0.1",
                ip="192.0.2.31",
                mac="AA:BB:CC:00:00:01",
                name="Phone",
                rate="72Mbps",
                signal="-47dbm",
            ),
            dict(
                channel="128",
                ifname="wl1.1",
                ip="unknown",
                mac="AA:BB:CC:00:00:02",
                name="unknown",
                rate="324Mbps",
                signal="-76dbm",
            ),
        ]
        self.app = web.Application(middlewares=[self._middleware])
        self.app.router.add_route("*", "/{tail:.*}", self._handle)

    # -- helpers ----------------------------------------------------------------------------------------------
    def _apply_due(self):
        if self._pending_guest and self.now >= self._pending_guest[0]:
            for slot, values in self._pending_guest[1].items():
                self.guest[slot].update(values)
            self._pending_guest = None

    def _authorised(self, request):
        token = request.cookies.get("SESSIONID")
        if (
            self.session
            and token == self.session[0]
            and self.now - self.session[1] <= self.idle_timeout
        ):
            self.session = (token, self.now)
            return True
        return False

    def _session_active(self):
        return bool(self.session) and self.now - self.session[1] <= self.idle_timeout

    @web.middleware
    async def _middleware(self, request, handler):
        if self.now < self.down_until and not request.path.startswith("/_sim/"):
            request.protocol.force_close()
            raise web.HTTPServiceUnavailable()
        self._apply_due()
        return await handler(request)

    def _wifi_list(self):
        online = [
            dict(
                client,
                block="1" if client["mac"].upper() in self.deny else "0",
                action="0",
                vmac="",
                connType="wifi",
                deviceModel="unknown",
            )
            for client in self.clients
        ]
        for entry in online:
            if entry["mac"].upper() in self.block_field_missing:
                del entry["block"]
        offline = [
            dict(
                ip="",
                mac=mac,
                name=name,
                block="1",
                channel="",
                signal="",
                rate="",
                vmac="",
                ifname="",
            )
            for mac, name in self.offline_blocked.items()
        ]
        return online + offline

    # -- pages ------------------------------------------------------------------------------------------------
    def _guest_page(self):
        def slot_vars(slot, suffix, keys):
            values = self.guest.get(slot)
            if values is None:
                ssid, pwd, ap, bc, sec, allow = "", "", "", "", "", ""
            else:
                ssid, pwd, sec = (
                    _encode(values["ssid"]),
                    _encode(values["password"]),
                    values["sec"],
                )
                ap, bc, allow = (
                    ("1" if values["ap"] else "0"),
                    ("1" if values["bc"] else "0"),
                    ("1" if values["allow"] else "0"),
                )
            key_vars = ", ".join(f'{name} = ""' for name in keys)
            return (
                f'var SSID{suffix} = $.xss_replace("{ssid}"); var password{suffix} = $.xss_replace("{pwd}");\n'
                f'var APEnable{suffix} = "{ap}", broadcast{suffix} = "{bc}", security{suffix} = "{sec}", '
                f'keyNum{suffix} = "", {key_vars}, allowGuest{suffix} = "{allow}";\n'
            )

        script = (
            'var csrfToken = "10311733", session_id = "10311733";\nvar confMode = "2", sta_5g = "2", have_wireless_an2 = "0";\n'
            + slot_vars("24", "", ("key1", "key2", "key3", "key4"))
            + slot_vars("5g", "5g", ("key5g1", "key5g2", "key5g3", "key5g4"))
            + slot_vars("5g2", "5g2", ("key5g12", "key5g22", "key5g32", "key5g42"))
        )
        return (
            '<html><form id="guestNetworkForm" method="post" action="/wifi.cgi?/guestNetwork.htm timestamp=774311781">'
            f"</form><script>{script}</script></html>"
        )

    def _page(self, name):
        if name == "led.htm":
            return (
                '<form id="ledForm" method="post" action="/admin.cgi?/led.htm timestamp=2062389322">'
                '<input type="hidden" name="submit_flag" value="led"><input type="hidden" name="hid_led_on" value="">'
                '<input type="hidden" name="hid_led_light" value=""><input type="hidden" name="hid_led_schedule" value="">'
                '<input type="radio" name="onoff" value="1" checked><input type="radio" name="onoff" value="0">'
                '<select name="led_light"><option value="100">100%</option><option value="75">75%</option></select>'
                '<input type="checkbox" name="led_schedule_lighting" value="1">'
                '<input class="btn" type="button" name="save_bt" value="SAVE"></form>'
            )
        if name == "guestNetwork.htm":
            return self._guest_page()
        if name == "backUpSettings.htm":
            return (
                '<form id="resetForm" action="/admin.cgi?/login.html timestamp=9"><input type="hidden" name="submit_flag" value="factory"></form>'
                '<form id="restartForm" action="/admin.cgi?/status.htm timestamp=9"><input type="hidden" name="submit_flag" value="reboot"></form>'
            )
        if name == "connectDevices.htm":
            return (
                '<form id="connectDevicesForm" method="post" action="/admin.cgi?/connectDevices.htm timestamp=1986917747">'
                '<input type="hidden" name="submit_flag" value="wifi_devices"></form>'
            )
        if name == "status.htm":
            return '<script>$.TS = "987654321";</script>'
        return None

    # -- endpoints --------------------------------------------------------------------------------------------
    def _status_json(self):
        if self.status_without_radios:
            return {
                "version": {
                    "firmware_version": "V1.0.3.36",
                    "hardware_version": "EAX15",
                }
            }

        def radio(ssid, uplink, channel, guest):
            return {
                "ap_info": {
                    "ssid": _encode(ssid),
                    "security_type": "WPA2-PSK[AES]",
                    "wireless_ap": "on",
                },
                "guest_info": {
                    "ssid": _encode(guest["ssid"]),
                    "wireless_ap": "on" if guest["ap"] else "off",
                },
                "sta_info": {
                    "connection_status": "1",
                    "leaf_rate": uplink,
                    "leaf_channel": channel,
                },
            }

        return {
            "version": {"firmware_version": "V1.0.3.36", "hardware_version": "EAX15"},
            "wifi0": radio("Office-home", "34.4", "11", self.guest["24"]),
            "wifi1": radio("Office", "204.2", "128", self.guest["5g"]),
            "wifi2": radio("Office", "204.2", "128", self.guest["5g"]),
        }

    async def _handle(self, request):
        path = request.path.lstrip("/")
        if path == "login.html" and request.method == "GET":
            return web.Response(
                text='<form id="loginForm" method="post" action="http://192.0.2.20/admin.cgi?/start.htm timestamp=626439295"></form>',
                content_type="text/html",
            )
        if path == "admin.cgi" and request.method == "POST":
            return await self._admin(request)
        if path == "wifi.cgi" and request.method == "POST":
            return await self._guest_post(request)
        if not self._authorised(request):
            return web.Response(text=LOGIN_REDIRECT, content_type="text/html")
        if request.method != "GET":
            return web.Response(status=404)
        if path == "refresh_status.aspx":
            return self._json(self._status_json())
        if path == "update_dev.aspx":
            return self._json({"status": "1"})
        if path == "refresh_dev.aspx":
            answer = {
                "acl_on": "1" if self.acl["main"] else "0",
                "acl_on_guest": "1" if self.acl["guest"] else "0",
                "extender": [
                    {
                        "ip": "192.0.2.20",
                        "mac": "00:11:22:33:44:04",
                        "name": "Office&#45;home",
                        "vmac": "",
                    }
                ],
                "extender_guest": [],
                "wired": [],
                "wifi": self._wifi_list(),
                "wifi_guest": [],
            }
            return self._json(
                {
                    key: value
                    for key, value in answer.items()
                    if key not in self.devices_missing
                }
            )
        if path == "refresh_led_state.aspx":
            state = (
                "255"
                if (self.reports_led and self.led_on)
                else ("0" if self.reports_led else "")
            )
            return self._json(
                {
                    "led_state": state,
                    "led_btn_state": "",
                    "led_on": "",
                    "led_light": "",
                    "led_light3": "",
                }
            )
        page = self._page(path)
        return (
            web.Response(text=page, content_type="text/html")
            if page is not None
            else web.Response(status=404)
        )

    def _json(self, value):
        return web.Response(text=json.dumps(value), content_type="text/html")

    async def _admin(self, request):
        fields = dict(parse_qsl(await request.text(), keep_blank_values=True))
        flag, query = fields.get("submit_flag"), request.query_string
        if flag == "login":
            if self._session_active() and fields.get("multiLogin") != "1":
                return self._json(
                    {"status": "0", "confirm": "Another administrator is logged in"}
                )
            try:
                good = (
                    _b64(fields.get("email", "")) == self.username
                    and _b64(fields.get("password", "")) == self.password
                )
            except ValueError:
                good = False
            if fields.get("hid_remember_me") not in ("on", "off") or not good:
                return self._json({"status": "0", "msg": "Wrong user name or password"})
            self.logins += 1
            self.session = (f"token{self.logins}", self.now)
            response = self._json({"status": "1", "url": "status.htm"})
            response.set_cookie("SESSIONID", self.session[0])
            return response
        if not self._authorised(request):
            return web.Response(text=LOGIN_REDIRECT, content_type="text/html")
        if flag == "logout":
            self.session = None
            return self._json({"status": "1"})
        if flag == "led":
            self.leds_posted.append(fields)
            self.led_on = fields.get("hid_led_on") == "1"
            return self._json({"status": "1"})
        if flag == "wifi_devices":
            return self._access_post(fields)
        if flag in ("wlacl_ctl", "wlacl_ctl_guest"):
            return self._acl_toggle_post(flag, fields)
        if flag == "reboot":
            self.reboot_posts += 1
            if self.reboot_login_page:
                return web.Response(text=LOGIN_REDIRECT, content_type="text/html")
            self.reboots += 1
            self.session = None
            self.down_until = self.now + self.reboot_seconds
            return self._json({"status": "1"})
        return web.Response(status=400, text=f"unexpected {flag} {query}")

    async def _guest_post(self, request):
        if not self._authorised(request):
            return web.Response(text=LOGIN_REDIRECT, content_type="text/html")
        fields = dict(parse_qsl(await request.text(), keep_blank_values=True))
        self.guest_posts.append(fields)
        missing = [
            name for name in ["submit_flag", *GUEST_HIDDEN] if name not in fields
        ]
        if fields.get("submit_flag") != "guest_network" or missing:
            return self._json({"status": "0", "msg": f"incomplete form: {missing[:3]}"})
        # The visible checkbox must agree with the hidden flag, as the real page generates them together.
        for hidden, visible in (
            ("wifiAPMode", "enable_ap"),
            ("wifiAPMode5g", "enable_ap_5g"),
            ("wifiAPMode5g2", "enable_ap_5g2"),
        ):
            if (fields[hidden] == "1") != (visible in fields):
                return self._json(
                    {"status": "0", "msg": f"{visible} disagrees with {hidden}"}
                )
        updates = {}
        for slot, mode, bc, allow, sec, ssid, pwd in (
            (
                "24",
                "wifiAPMode",
                "wifiSSIDBroadcast",
                "wifiAllowGuest",
                "wifiSecOptions",
                "wifi2GHzSSID",
                "wifi2GHzPassword",
            ),
            (
                "5g",
                "wifiAPMode5g",
                "wifiSSIDBroadcast5g",
                "wifiAllowGuest5g",
                "wifiSecOptions5g",
                "wifi5GHzSSID",
                "wifi5GHzPassword",
            ),
        ):
            if fields[mode] == "1" and fields[sec] not in ("6", "7", "10"):
                return self._json({"status": "0", "msg": "open guest network refused"})
            updates[slot] = dict(
                ap=fields[mode] == "1",
                bc=fields[bc] == "1",
                allow=fields[allow] == "1",
                sec=fields[sec],
                ssid=fields[ssid],
                password=fields[pwd],
            )
        self._pending_guest = (self.now + self.apply_wait, updates)
        return self._json({"status": "1", "wait": str(self.apply_wait)})

    def _acl_toggle_post(self, flag, fields):
        """The stock toggle: flips one network's access control; the list in the post must match what is held."""
        self.access_posts.append(fields)
        expected = self._wifi_list()
        if (
            fields.get("devTotalNum") != str(len(expected))
            or "devTotalNumGuest" not in fields
        ):
            return self._json({"status": "0", "msg": "list size mismatch"})
        for index, entry in enumerate(expected):
            parts = fields.get(f"wifiNewItem{index}", "").split(" ", 2)
            if (
                len(parts) != 3
                or parts[1] != entry["mac"].upper()
                or (parts[0] == "1") != (entry["mac"].upper() in self.deny)
            ):
                return self._json(
                    {"status": "0", "msg": "the list was changed by a toggle"}
                )
        network = "main" if flag == "wlacl_ctl" else "guest"
        field = "accessCtrlToggle" if network == "main" else "accessCtrlToggleGuest"
        if fields.get(field) not in ("0", "1"):
            return self._json({"status": "0", "msg": "toggle missing"})
        self.acl[network] = fields[field] == "1"
        self.devices_missing = set(self.drop_after_acl_post)
        return self._json({"status": "1", "wait": "1"})

    def _access_post(self, fields):
        """Save the deny list like the stock page: the whole list, one 'flag MAC name' entry per known client."""
        self.access_posts.append(fields)
        expected = self._wifi_list()
        if not self.acl["main"]:
            return self._json({"status": "0", "msg": "access control is off"})
        if (
            fields.get("devTotalNum") != str(len(expected))
            or "devTotalNumGuest" not in fields
        ):
            return self._json({"status": "0", "msg": "list size mismatch"})
        if fields.get("accessCtrlToggle") != "1" or fields.get("access_control") != "1":
            return self._json(
                {"status": "0", "msg": "access control flags inconsistent"}
            )
        deny, offline = set(), {}
        for index, entry in enumerate(expected):
            parts = fields.get(f"wifiNewItem{index}", "").split(" ", 2)
            if (
                len(parts) != 3
                or parts[0] not in ("0", "1")
                or parts[1] != entry["mac"].upper()
            ):
                return self._json(
                    {"status": "0", "msg": f"entry {index} does not match the list"}
                )
            if parts[0] == "1":
                deny.add(parts[1])
                if not entry["ip"] or entry["ip"] == "":
                    offline[parts[1]] = parts[2]
        self.deny, self.offline_blocked = deny, offline
        self.devices_missing = set(self.drop_after_access_post)
        return self._json({"status": "1", "wait": "2"})
