"""Rebuild the EAX15 guest-network save exactly as the stock page does.

The stock page saves the whole guest configuration (2.4 GHz and two 5 GHz slots) in one form post. It fills
the visible fields from values embedded in the page, then regenerates the hidden fields from them just
before posting. This module mirrors that for the one case that is safe to mirror: a WPA2/WPA3 guest
network (or a switched-off one) whose text needs no escaping. Everything else is refused rather than
re-sent in a form the extender might misread.
"""

import re
from html import unescape

# Security codes the stock page both reads and writes unchanged.
_SECURITY_TEXT = {"1": "None", "6": "WPA2-PSK", "7": "WPA/WPA2", "10": "WPA3"}
_SECURE = {"6", "7", "10"}
# The stock save would turn these into "0" or a WEP form, so a re-save would change the configuration.
_UNSUPPORTED_NOTE = {"2": "WEP", "5": "WPA-PSK", "11": "WPA2/WPA3"}
_FORBIDDEN = re.compile(r"[\\`\"]")
# A new name or passphrase: printable ASCII only. The stock page's escaping of these is not reproduced, and
# angle brackets are refused because the page echoes values into HTML, which was not verified for them.
_NEW_NAME = re.compile(r"[\x20-\x7e]{1,32}")
_NEW_PASSPHRASE = re.compile(r"[\x20-\x7e]{8,63}")
_NOT_ALLOWED = re.compile(r"[\\`\"<>]")
# Page variables holding the main network's names; a guest name must differ from all of them.
_MAIN_NAME_VARS = ("SSID_wifi", "SSID5g_wifi", "SSID5g2_wifi")

# One entry per slot: the page variables, then the hidden and visible field names, in the stock page's order.
SLOTS = {
    "24": {
        "vars": dict(
            ap="APEnable",
            bc="broadcast",
            allow="allowGuest",
            sec="security",
            ssid="SSID",
            password="password",
            keynum="keyNum",
            keys=("key1", "key2", "key3", "key4"),
        ),
        "hidden": dict(
            ssid="wifi2GHzSSID",
            mode="wifiAPMode",
            bc="wifiSSIDBroadcast",
            allow="wifiAllowGuest",
            pwd5g=None,
            sec="wifiSecOptions",
            wepauth="wifiWEPAuthType",
            wepenc="wifiWEPEncrStr",
            keynum="wifi2GHzKeyNum",
            keys=("wifiWEPKey1", "wifiWEPKey2", "wifiWEPKey3", "wifiWEPKey4"),
            password="wifi2GHzPassword",
        ),
        "visible": dict(
            enable="enable_ap",
            ssid="ssid",
            bc="ssid_bc",
            allow="access_my_local_guest",
            sec="sec_type",
            wepauth="wep_auth",
            wepenc="wep_enc",
            keyno="wep_key_no",
            keys=("key1", "key2", "key3", "key4"),
            password="passphrase",
            verify="verify_pwd",
        ),
    },
    "5g": {
        "vars": dict(
            ap="APEnable5g",
            bc="broadcast5g",
            allow="allowGuest5g",
            sec="security5g",
            ssid="SSID5g",
            password="password5g",
            keynum="keyNum5g",
            keys=("key5g1", "key5g2", "key5g3", "key5g4"),
        ),
        "hidden": dict(
            ssid="wifi5GHzSSID",
            mode="wifiAPMode5g",
            bc="wifiSSIDBroadcast5g",
            allow="wifiAllowGuest5g",
            pwd5g="wifiPwd5g",
            sec="wifiSecOptions5g",
            wepauth="wifiWEPAuthType5g",
            wepenc="wifiWEPEncrStr5g",
            keynum="wifi5GHzKeyNum",
            keys=("wifiWEPKey5g1", "wifiWEPKey5g2", "wifiWEPKey5g3", "wifiWEPKey5g4"),
            password="wifi5GHzPassword",
        ),
        "visible": dict(
            enable="enable_ap_5g",
            ssid="ssid_5g",
            bc="ssid_bc_5g",
            allow="access_my_local_5g_guest",
            sec="sec_type_5g",
            wepauth="wep_auth_5g",
            wepenc="wep_enc_5g",
            keyno="wep_key_no_5g",
            keys=("key5g1", "key5g2", "key5g3", "key5g4"),
            password="passphrase_5g",
            verify="verify_pwd_5g",
        ),
    },
    "5g2": {
        "vars": dict(
            ap="APEnable5g2",
            bc="broadcast5g2",
            allow="allowGuest5g2",
            sec="security5g2",
            ssid="SSID5g2",
            password="password5g2",
            keynum="keyNum5g2",
            keys=("key5g12", "key5g22", "key5g32", "key5g42"),
        ),
        "hidden": dict(
            ssid="wifi5GHzSSID2",
            mode="wifiAPMode5g2",
            bc="wifiSSIDBroadcast5g2",
            allow="wifiAllowGuest5g2",
            pwd5g="wifiPwd5g2",
            sec="wifiSecOptions5g2",
            wepauth="wifiWEPAuthType5g2",
            wepenc="wifiWEPEncrStr5g2",
            keynum="wifi5GHzKeyNum2",
            keys=(
                "wifiWEPKey5g12",
                "wifiWEPKey5g22",
                "wifiWEPKey5g32",
                "wifiWEPKey5g42",
            ),
            password="wifi5GHzPassword2",
        ),
        "visible": dict(
            enable="enable_ap_5g2",
            ssid="ssid_5g2",
            bc="ssid_bc_5g2",
            allow="access_my_local_5g2_guest",
            sec="sec_type_5g2",
            wepauth="wep_auth_5g2",
            wepenc="wep_enc_5g2",
            keyno="wep_key_no_5g2",
            keys=("key5g12", "key5g22", "key5g32", "key5g42"),
            password="passphrase_5g2",
            verify="verify_pwd_5g2",
        ),
    },
}
# Which slot each band's guest switch drives; the extender has one 5 GHz radio.
BAND_SLOTS = {"2.4GHz": "24", "5GHz": "5g"}
# One request that changes both bands' guest networks together (a single apply for the extender).
BOTH_BANDS = "both"


class GuestFormError(ValueError):
    """The page is not in a state this module can safely re-save."""


def slots_for(band):
    """The form slots a change of ``band`` (one band, or both) applies to."""
    if band == BOTH_BANDS:
        return list(BAND_SLOTS.values())
    if band in BAND_SLOTS:
        return [BAND_SLOTS[band]]
    raise GuestFormError("Unknown EAX15 band")


def parse_page(document):
    """Return the form action and the page's embedded values (first definition wins)."""
    form = re.search(
        r"<form\b[^>]*\bid=[\"']guestNetworkForm[\"'][^>]*>", document, re.I
    )
    action = (
        re.search(r"\baction=[\"']([^\"'<>]+)[\"']", form[0], re.I) if form else None
    )
    if not action:
        raise GuestFormError("EAX15 guest page is missing its form")
    values = {}
    for name, value in re.findall(
        r"\b(\w+)\s*=\s*(?:\$\.xss_replace\()?\"((?:[^\"\\]|\\.)*)\"", document
    ):
        values.setdefault(name, unescape(value))
    # A value that is absent would be re-saved as empty, so every value of the two real slots must be present.
    for slot in ("24", "5g"):
        names = SLOTS[slot]["vars"]
        needed = [
            names[key] for key in ("ap", "bc", "allow", "sec", "ssid", "password")
        ]
        if any(name not in values for name in needed):
            raise GuestFormError("EAX15 guest page is missing values it should contain")
    return unescape(action[1]).strip().replace(" ", "%20"), values


def _slot_state(values, slot):
    names = SLOTS[slot]["vars"]
    state = {key: values.get(name, "") for key, name in names.items() if key != "keys"}
    state["keys"] = tuple(values.get(name, "") for name in names["keys"])
    return state


def guest_enabled(values):
    """Current enable flag per band, as the page shows it."""
    return {
        band: values.get(SLOTS[slot]["vars"]["ap"], "") == "1"
        for band, slot in BAND_SLOTS.items()
    }


def _check_new_text(ssid, password):
    for text, pattern, what in (
        (ssid, _NEW_NAME, "name (1 to 32 printable characters)"),
        (password, _NEW_PASSPHRASE, "passphrase (8 to 63 printable characters)"),
    ):
        if text is None:
            continue
        if (
            not isinstance(text, str)
            or not pattern.fullmatch(text)
            or _NOT_ALLOWED.search(text)
            or text != text.strip()
        ):
            raise GuestFormError(
                f"The new guest {what} is not accepted: no backslash, quote, backtick, angle "
                "bracket, non-ASCII character, or space at either end"
            )


def build_post(values, band, enable=None, ssid=None, password=None, reserved=()):
    """The (name, value) pairs the stock page would post after changing one band's guest network (or both).

    ``band`` is "2.4GHz", "5GHz" or "both". ``enable`` switches it on or off (None keeps it), ``ssid`` and
    ``password`` replace its name and passphrase. ``reserved`` lists extra main-network names the new guest name
    must differ from.
    """
    changed_slots = slots_for(band)
    _check_new_text(ssid, password)
    state = {slot: _slot_state(values, slot) for slot in SLOTS}
    if ssid is not None:
        taken = {values.get(name) for name in _MAIN_NAME_VARS} | set(reserved)
        if ssid in taken:
            raise GuestFormError(
                "The guest name must differ from the main network names"
            )
        for changed in changed_slots:
            state[changed]["ssid"] = ssid
    if password is not None:
        for changed in changed_slots:
            state[changed]["password"] = password
    confmode, sta_5g = values.get("confMode", ""), values.get("sta_5g", "")
    # In this layout the second 5 GHz slot's name replaces the first's just before saving, so a change to the
    # first slot would be lost or only half made. Which slot the radio then uses has not been seen on hardware.
    if (
        sta_5g == "1"
        and confmode == "2"
        and BAND_SLOTS["5GHz"] in changed_slots
        and (enable is not None or ssid is not None or password is not None)
    ):
        raise GuestFormError(
            "The 5 GHz guest network cannot be changed safely in this extender's current Wi-Fi "
            "layout; use the extender's web page"
        )
    # The stock page mirrors the SSID between its two 5 GHz slots before saving.
    if sta_5g == "2" and confmode == "2":
        state["5g2"]["ssid"] = state["5g"]["ssid"]
    elif sta_5g == "1" and confmode == "2":
        state["5g"]["ssid"] = state["5g2"]["ssid"]
    if enable is not None:
        for changed in changed_slots:
            state[changed]["ap"] = "1" if enable else "0"

    for slot, current in state.items():
        used = current["sec"] != "" or current["ap"] == "1" or slot != "5g2"
        code = current["sec"]
        if code in _UNSUPPORTED_NOTE:
            raise GuestFormError(
                f"The {_UNSUPPORTED_NOTE[code]} guest security of this extender cannot be re-saved safely"
            )
        if code not in _SECURITY_TEXT and not (code == "" and slot == "5g2"):
            raise GuestFormError("Unknown guest security type")
        if used and any(
            _FORBIDDEN.search(current[key] or "") for key in ("ssid", "password")
        ):
            raise GuestFormError(
                "Guest name or passphrase contains a character that is not re-saved safely"
            )
    if enable or ssid is not None or password is not None:
        for changed in changed_slots:
            if state[changed]["sec"] not in _SECURE:
                raise GuestFormError(
                    "Refusing to change or switch on a guest network without WPA2/WPA3 security"
                )
            if not state[changed]["password"]:
                raise GuestFormError(
                    "Refusing to change or switch on a guest network without a passphrase"
                )

    pairs = [("submit_flag", "guest_network")]
    visible = []
    for slot in ("24", "5g", "5g2"):
        current, names = state[slot], SLOTS[slot]
        hidden, show = names["hidden"], names["visible"]
        code = current["sec"] if current["sec"] else "1"
        text = _SECURITY_TEXT[code]
        keynum = current["keynum"] if current["keynum"] in ("1", "2", "3", "4") else "1"
        pairs.append((hidden["ssid"], current["ssid"]))
        pairs.append((hidden["mode"], "1" if current["ap"] == "1" else "0"))
        pairs.append((hidden["bc"], "1" if current["bc"] == "1" else "0"))
        pairs.append((hidden["allow"], "1" if current["allow"] == "1" else "0"))
        if hidden["pwd5g"]:
            pairs.append((hidden["pwd5g"], ""))
        pairs.append((hidden["sec"], code))
        pairs.append((hidden["wepauth"], "2"))
        pairs.append((hidden["wepenc"], "5"))
        pairs.append((hidden["keynum"], keynum))
        pairs.extend(zip(hidden["keys"], current["keys"]))
        pairs.append((hidden["password"], current["password"]))
        if current["ap"] == "1":
            visible.append((show["enable"], "1"))
        visible.append((show["ssid"], current["ssid"]))
        if current["bc"] == "1":
            visible.append((show["bc"], "1"))
        if current["allow"] == "1":
            visible.append((show["allow"], "1"))
        visible.append((show["sec"], text))
        visible.append((show["wepauth"], "Shared Key"))
        visible.append((show["wepenc"], "64"))
        visible.append((show["keyno"], keynum))
        visible.extend(zip(show["keys"], current["keys"]))
        visible.append((show["password"], current["password"]))
        if current["sec"] in _SECURE:
            visible.append((show["verify"], current["password"]))
    return pairs + visible
