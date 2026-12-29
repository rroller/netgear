"""Normalize device-reported system uptime; never infer it from HA runtime."""

import math
import re


def parse_uptime(value):
    """Return seconds, or unknown for missing/ambiguous firmware values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return value if math.isfinite(value) and value >= 0 else None
        except OverflowError:
            return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", value):
        return parse_uptime(float(value))
    clock = re.fullmatch(
        r"(?:(\d+)\s+days?\s*,?\s*)?(\d+):(\d{2}):(\d{2})", value, re.I
    )
    if clock:
        days, hours, minutes, seconds = map(int, (part or 0 for part in clock.groups()))
        if minutes >= 60 or seconds >= 60 or days and hours >= 24:
            return None
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    units = re.fullmatch(
        r"(?:(\d+)\s*d(?:ays?)?\s*,?\s*)?(?:(\d+)\s*h(?:ours?|rs?)?\s*,?\s*)?(?:(\d+)\s*m(?:inutes?|ins?)?\s*,?\s*)?(?:(\d+(?:\.\d+)?)\s*s(?:econds?|ecs?)?\s*)?",
        value,
        re.I,
    )
    if units and any(part is not None for part in units.groups()):
        return parse_uptime(
            sum(
                float(part or 0) * factor
                for part, factor in zip(units.groups(), (86400, 3600, 60, 1))
            )
        )
    return None
