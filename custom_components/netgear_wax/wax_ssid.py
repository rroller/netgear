"""SSID configuration of the original WAX214: reading it and building the request that changes it.

The AP's Wireless page carries the configured values as ready-made script statements, and its Save
needs a complete set of per-SSID flags (a missing flag is read as "disabled"). Everything here was
checked against a real AP by staging the result and reading back exactly the wanted changes.
Pure parsing and form building: no HA imports, and no secret is ever read.
"""

import re
from html import unescape
from html.parser import HTMLParser
from typing import NamedTuple

SLOTS = (1, 2, 3, 4)  # the page offers an Enabled box for these four SSIDs
ALL_SLOTS = range(1, 9)  # but it submits a flag for eight slots and both bands
BANDS = ("0", "1")  # wifi0 = 2.4 GHz, wifi1 = 5 GHz

_NAME = re.compile(
    r'"cbid\.wireless\.wifix_ssid_(\d)\.ssid"\s*;\s*var\s+ssid\s*=\s*repSpecHTML\(\s*"((?:[^"\\]|\\.)*)"\s*,\s*1\s*\)'
)
_GUEST = re.compile(r"var\s+gn_value\s*=\s*'([^']*)'\s*\|\|")
_BAND = re.compile(
    r'"wireless\.wifi([01])_ssid_(\d)\.disabled"\s*;\s*var\s+is_check\s*=\s*\'([01])\'\s*==\s*"0"'
)

# Besides the SSID's own flag, a save may also move these (the AP derives them itself).
_ALLOWED_EXTRAS = re.compile(r"wireless\.wifi[01]\.ath_count|dhcp\.guest\.ignore")


class Slot(NamedTuple):
    """One SSID profile as configured (not as running)."""

    number: int
    name: str
    guest: bool
    bands: dict  # {"0": enabled, "1": enabled}

    @property
    def enabled(self):
        return any(self.bands.values())


def parse_ssid_config(document):
    """Parse the configured SSID profiles from the Wireless page, or None if not understood.

    Returns ``{number: Slot}`` for the profiles the page offers. Fails closed: a profile whose
    name, guest flag or both band flags cannot be read makes the whole page unsupported.
    """
    if not isinstance(document, str):
        return None
    starts = {int(match[1]): match.start() for match in _NAME.finditer(document)}
    slots = {}
    for number in SLOTS:
        if number not in starts:
            return None
        end = min(
            [start for other, start in starts.items() if start > starts[number]]
            or [starts[number] + 12000]
        )
        segment = document[starts[number] : end]
        name = _NAME.match(segment)
        guest = _GUEST.search(segment)
        bands = {}
        for band, slot, value in _BAND.findall(segment):
            if int(slot) == number:
                bands[band] = value == "0"
        if not name or not guest or set(bands) != set(BANDS):
            return None
        slots[number] = Slot(number, unescape(name[2]), guest[1] != "Disable", bands)
    return slots


def flag_form(slots, number, band, enabled):
    """The complete request body that switches one SSID on one band on or off.

    Every other SSID keeps its configured state; only the target flag changes. The AP derives
    the radio's active-SSID count and the guest addressing flag from what is sent.
    """
    if number not in slots or band not in BANDS:
        raise ValueError("Unknown SSID profile or band")
    changed = {
        n: Slot(
            n,
            slot.name,
            slot.guest,
            {**slot.bands, band: bool(enabled)} if n == number else dict(slot.bands),
        )
        for n, slot in slots.items()
    }
    form = {}
    for n in ALL_SLOTS:
        for b in BANDS:
            on = n in changed and changed[n].bands[b]
            form[f"cbid.wireless.wifi{b}_ssid_{n}.disabled"] = "0" if on else "1"
    for n in SLOTS:
        form[f"cbid.wireless.wifix_ssid_{n}.disabled"] = (
            "0" if n in changed and changed[n].enabled else "1"
        )
    for n, slot in changed.items():
        if not slot.enabled:
            continue
        for b in BANDS:
            form[f"wireless.wifi{b}_ssid_{n}.disabled"] = "0" if slot.bands[b] else "1"
        form[f"cbid.wireless.wifix_ssid_{n}.guest_network"] = "1" if slot.guest else "0"
    for b in BANDS:
        form[f"cbid.wireless.wifi{b}.ath_count"] = str(
            sum(1 for slot in changed.values() if slot.enabled and slot.bands[b])
        )
    form["cbid.dhcp.guest.ignore"] = (
        "0" if any(slot.enabled and slot.guest for slot in changed.values()) else "1"
    )
    form["submitType"] = "0"
    return form


def _delta_ok(before, after, replaceable, check, allow=None):
    """The shared shape of every "exactly this change and nothing else" test on the AP's pending list.

    ``before`` and ``after`` are lists of Change. Everything staged before must be unchanged, except the
    ``replaceable`` options (an earlier staged value of the same setting may be replaced); ``check(new, old)``
    must accept the options that are the point of the change; and the only options that may be new are
    the replaceable ones and those ``allow`` names (what the AP adds by itself).
    """
    old = {change.path: change.value for change in before}
    new = {change.path: change.value for change in after}
    if any(
        new.get(path) != value for path, value in old.items() if path not in replaceable
    ):
        return False
    if not check(new, old):
        return False
    return all(
        path in old or path in replaceable or (allow is not None and allow(path))
        for path in new
    )


def staged_delta_ok(before, after, number, band, enabled):
    """Whether staging changed exactly the SSID's own flag to the wanted value.

    Nothing that was staged before may disappear or change, and the only other options that may be new
    are the radio's active-SSID count and the guest addressing flag.
    """
    own = f"wireless.wifi{band}_ssid_{number}.disabled"
    return _delta_ok(
        before,
        after,
        frozenset(),
        lambda new, old: new.get(own) == ("0" if enabled else "1"),
        allow=lambda path: path == own or bool(_ALLOWED_EXTRAS.fullmatch(path)),
    )


def validate_ssid_name(name):
    """A network name the AP accepts: 1 to 32 bytes, no control characters, no edge spaces."""
    if not isinstance(name, str) or not name or name != name.strip():
        raise ValueError(
            "An SSID name must be 1 to 32 characters without leading or trailing spaces"
        )
    if len(name.encode("utf-8")) > 32 or any(
        ord(char) < 32 or ord(char) == 127 for char in name
    ):
        raise ValueError(
            "An SSID name must be at most 32 bytes and contain no control characters"
        )
    return name


def rename_form(slots, number, name):
    """The request body that renames one profile: its current state, unchanged, plus the new name.

    The name is a single field that the AP applies to both bands of the profile.
    """
    name = validate_ssid_name(name)
    if number not in slots:
        raise ValueError("Unknown SSID profile")
    slot = slots[number]
    form = flag_form(
        slots, number, "0", slot.bands["0"]
    )  # a no-op for the on/off flags
    form[f"cbid.wireless.wifix_ssid_{number}.ssid"] = name
    return form


def rename_delta_ok(before, after, number, name):
    """Whether staging changed exactly the profile's name on both bands and nothing else.

    The AP's change list shows values in lowercase, so the name is compared ignoring case.
    A name staged earlier for the same profile may be replaced.
    """
    own = {f"wireless.wifi{band}_ssid_{number}.ssid" for band in BANDS}
    return _delta_ok(
        before,
        after,
        own,
        lambda new, old: all(new.get(path, "").lower() == name.lower() for path in own),
    )


# -- the Edit dialog: hide the name and change the password -------------------------------------
#
# These settings live in the dialog of each profile (`network/wifi_Encryption_Combined`), whose own
# script produces the request. The AP accepts a short body (markers plus what changes); anything
# missing is left as it is. Verified on a real AP: hide on WPA2, WPA3-transition and guest profiles,
# and a password body on a WPA2 guest profile (sending the current key back changed nothing).

_PSK_MODE = "psk2"  # the only security mode the password body has been verified for


class _DialogFields(HTMLParser):
    """The fields of the Edit dialog's form: name -> list of {type, value, checked}."""

    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.fields = {}
        self._select = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        name = attributes.get("name")
        if tag == "input" and name:
            self.fields.setdefault(name, []).append(
                {
                    "type": (attributes.get("type") or "text").lower(),
                    "value": attributes.get("value") or "",
                    "checked": "checked" in attributes,
                }
            )
        elif tag == "select" and name:
            self._select = {
                "type": "select",
                "value": None,
                "first": None,
                "checked": False,
            }
            self.fields.setdefault(name, []).append(self._select)
        elif tag == "option" and self._select is not None:
            if self._select["first"] is None:
                self._select["first"] = attributes.get("value") or ""
            if "selected" in attributes:
                self._select["value"] = attributes.get("value") or ""

    def handle_endtag(self, tag):
        if tag == "select" and self._select is not None:
            if self._select["value"] is None:
                self._select["value"] = self._select["first"] or ""
            self._select = None


def _field(document, number, option):
    if not isinstance(document, str):
        return None
    return _DialogFields(document).fields.get(
        f"cbid.wireless.wifi0_ssid_{number}.{option}"
    )


def parse_hidden(document, number):
    """Whether the profile's network name is hidden, from its Edit dialog page; None if not understood."""
    radios = [
        entry
        for entry in (_field(document, number, "hidden") or [])
        if entry["type"] == "radio" and entry["checked"]
    ]
    return (
        radios[0]["value"] == "1"
        if len(radios) == 1 and radios[0]["value"] in ("0", "1")
        else None
    )


def parse_security_mode(document, number):
    """The profile's security mode (for example ``psk2``) from its Edit dialog page; None if absent.

    The password itself is never read.
    """
    fields = _field(document, number, "encryption")
    return (fields[0]["value"] or None) if fields else None


def _dialog_markers(slots, number):
    """The markers every dialog request carries, with the profile's bands exactly as configured."""
    if number not in slots:
        raise ValueError("Unknown SSID profile")
    on = slots[number].bands
    form = {
        "fromEncr": f"wifi0.network{number}",
        "opmode": "ap",
        "device": "",
        "wifi0Disabled_tmp": "0" if on["0"] else "1",
        "wifi1Disabled_tmp": "0" if on["1"] else "1",
    }
    for band in BANDS:
        form[f"cbid.wireless.wifi{band}_ssid_{number}.disabled"] = (
            "0" if on[band] else "1"
        )
    return form


def hide_form(slots, number, hidden):
    """The request body that hides or shows one profile's network name (both bands)."""
    form = _dialog_markers(slots, number)
    form[f"cbid.wireless.wifi0_ssid_{number}.hidden"] = "1" if hidden else "0"
    return form


def hidden_delta_ok(before, after, number, hidden):
    """Whether staging changed exactly the profile's hidden flag on both bands and nothing else."""
    own = {f"wireless.wifi{band}_ssid_{number}.hidden" for band in BANDS}
    return _delta_ok(
        before,
        after,
        own,
        lambda new, old: all(new.get(path) == ("1" if hidden else "0") for path in own),
    )


def validate_wifi_password(password):
    """A WPA2 passphrase: 8 to 63 printable ASCII characters, or exactly 64 hexadecimal digits."""
    if not isinstance(password, str):
        raise ValueError("The Wi-Fi password must be text")
    if re.fullmatch(r"[0-9A-Fa-f]{64}", password):
        return password
    if not 8 <= len(password) <= 63 or any(
        not 32 <= ord(char) <= 126 for char in password
    ):
        raise ValueError(
            "A Wi-Fi password must be 8 to 63 printable ASCII characters (or 64 hex digits)"
        )
    return password


def password_form(slots, number, mode, password):
    """The request body that changes one profile's password (both bands).

    Only the WPA2 mode is supported: its encryption is sent in the normalised form the dialog's own
    script produces (``psk2+ccmp``); any other mode is refused rather than guessed.
    """
    if mode != _PSK_MODE:
        raise ValueError(
            "Only WPA2 (psk2) networks can have their password changed so far"
        )
    form = _dialog_markers(slots, number)
    form[f"cbid.wireless.wifi0_ssid_{number}.encryption"] = f"{mode}+ccmp"
    form[f"cbid.wireless.wifi0_ssid_{number}.key"] = validate_wifi_password(password)
    return form


def password_delta_ok(before, after, number):
    """Whether staging changed the profile's password on both bands and nothing else.

    The AP keeps the passphrase in two options per band (``key`` and ``sae_password``); their values
    are secrets, so only their presence can be checked.
    """
    own = {
        f"wireless.wifi{band}_ssid_{number}.{option}"
        for band in BANDS
        for option in ("key", "sae_password")
    }
    return _delta_ok(
        before,
        after,
        own,
        lambda new, old: all(
            f"wireless.wifi{band}_ssid_{number}.key" in new for band in BANDS
        ),
    )


# -- the radios' transmit power scale ----------------------------------------------------------------

RADIOS = {"wifi0": "2.4 GHz", "wifi1": "5 GHz"}
POWER_SCALES = {"0": "Full", "1": "Half", "2": "Quarter"}


def parse_power_scale(document, device):
    """The radio's transmit power scale ("0" full, "1" half, "2" quarter) from its device page; None if not understood.

    The page is network/wifi_device?device=wifi0 (or wifi1). Staged values are included.
    """
    if device not in RADIOS or not isinstance(document, str):
        return None
    fields = _DialogFields(document).fields.get(f"cbid.wireless.{device}.tpscale")
    if not fields or len(fields) != 1 or fields[0]["type"] != "select":
        return None
    return fields[0]["value"] if fields[0]["value"] in POWER_SCALES else None


def scale_form(slots, device, scale):
    """The request body that sets one radio's transmit power scale: the full flag set, unchanged, plus the scale."""
    if device not in RADIOS or scale not in POWER_SCALES:
        raise ValueError("Unknown radio or transmit power scale")
    if not slots:
        raise ValueError("Unknown SSID profile")
    number = min(slots)
    form = flag_form(
        slots, number, "0", slots[number].bands["0"]
    )  # a no-op for the on/off flags
    form[f"cbid.wireless.{device}.tpscale"] = scale
    return form


def scale_delta_ok(before, after, device, scale):
    """Whether staging changed exactly this radio's scale and nothing else.

    Setting the scale back to what is saved removes the staged option, which is accepted only when an
    earlier staged value was being replaced.
    """
    own = f"wireless.{device}.tpscale"
    return _delta_ok(
        before,
        after,
        {own},
        lambda new, old: new[own] == scale if own in new else own in old,
    )
