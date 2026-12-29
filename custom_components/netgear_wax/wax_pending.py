"""Pending (staged) configuration changes of the original WAX214. Pure parsing, no HA imports.

The AP stages every change and only applies it when asked, so one apply can cover several
changes. This module reads the AP's list of staged options, hides secrets, explains each
change in plain words with warnings, and works out which SSIDs must be live afterwards.
"""

import re
from html import unescape
from typing import NamedTuple

_CHANGE_LIST = re.compile(r'<div class="uci-change-list">(.*?)</div>', re.S)
_ENTRY = re.compile(
    r"<ins>\s*([A-Za-z0-9_.]+)\s*=\s*<strong>([^<]*)</strong>\s*<br\s*/?>\s*</ins>",
    re.S,
)
_SECTION_HEADER = re.compile(r"<var>[A-Za-z0-9_.]*<br\s*/?>")
_OTHER_MARKUP = re.compile(r"</var>|<br\s*/?>")
_PATH = re.compile(r"(wireless|dhcp|network)\.([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)")
_SSID_SLOT = re.compile(r"wifi([01])_ssid_(\d+)")
# Anything that looks like a secret is never kept: only the fact that it changes is reported.
_SECRET_OPTION = re.compile(r"key|pass|psk|secret|pwd", re.I)


class Change(NamedTuple):
    """One staged option. ``value`` is None for secrets."""

    config: str
    section: str
    option: str
    value: "str | None"

    @property
    def path(self):
        return f"{self.config}.{self.section}.{self.option}"

    @property
    def secret(self):
        return self.value is None


def parse_changes(document):
    """Parse the AP's pending-changes page into a list of Change, or None if it is not understood.

    Fails closed: any markup that is not exactly a list of changed options (for example a
    removed option or a section change) makes the whole page unsupported, so the caller never
    shows or applies a list that it does not fully understand.
    """
    if not isinstance(document, str):
        return None
    match = _CHANGE_LIST.search(document)
    if not match:
        return None
    inner = match[1]
    rest = _ENTRY.sub("", inner)
    rest = _SECTION_HEADER.sub("", rest)
    rest = _OTHER_MARKUP.sub("", rest)
    if rest.strip():
        return None
    changes = []
    for path, value in _ENTRY.findall(inner):
        parts = _PATH.fullmatch(path)
        if not parts:
            return None
        config, section, option = parts.groups()
        text = unescape(value).strip()
        changes.append(
            Change(
                config, section, option, None if _SECRET_OPTION.search(option) else text
            )
        )
    return changes


def _plain_options(changes, option):
    """The changes of one wireless option whose value is shown (a secret never is)."""
    return (
        change
        for change in changes
        if change.config == "wireless" and change.option == option and not change.secret
    )


def expected_names(changes):
    """The running name each renamed slot must show once applied: ``{slot: name}``.

    The AP's Changes page shows values in lowercase, so the name is only ever compared case-insensitively.
    """
    return {
        change.section: change.value
        for change in _plain_options(changes, "ssid")
        if change.value and _SSID_SLOT.fullmatch(change.section)
    }


def expected_scale(changes):
    """``{radio: scale}`` ("0" full, "1" half, "2" quarter) for radios whose transmit power scale was changed.

    There is no running value to read back for this, so it is checked against the configuration read back.
    """
    return {
        change.section: change.value
        for change in _plain_options(changes, "tpscale")
        if change.section in ("wifi0", "wifi1") and change.value in ("0", "1", "2")
    }


def expected_hidden(changes):
    """``{profile number as text: hidden}`` for profiles whose hidden flag was changed.

    There is no running state to read for this, so it is checked against the configuration read back.
    """
    return {
        _SSID_SLOT.fullmatch(change.section)[2]: change.value == "1"
        for change in _plain_options(changes, "hidden")
        if change.value in ("0", "1") and _SSID_SLOT.fullmatch(change.section)
    }


def expected_runtime(changes):
    """Which SSID slots must be live (True) or off (False) once the changes are applied."""
    return {
        change.section: change.value != "1"
        for change in _plain_options(changes, "disabled")
        if _SSID_SLOT.fullmatch(change.section)
    }
