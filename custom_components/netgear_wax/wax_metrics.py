"""Read-only extra metrics for the original WAX214 (pure parsing, no HA imports)."""

import re

_AP_MODES = ("ap", "wds_ap", "sta_ap")
_ZERO_BSSID = "00:00:00:00:00:00"


def _to_int(value):
    """Return an int for numeric values or numeric strings, otherwise None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(-?\d+)(?:\.\d+)?\s*", value)
        if match:
            return int(match[1])
    return None


def parse_memory(result):
    """Parse overview?status=2 into kB values and a used percentage."""
    if not isinstance(result, dict):
        return None
    total = _to_int(result.get("memtotal"))
    free = _to_int(result.get("memfree"))
    if not total or total <= 0 or free is None:
        return None
    cached = _to_int(result.get("memcached")) or 0
    buffers = _to_int(result.get("membuffers")) or 0
    available = min(total, free + cached + buffers)
    return {
        "total_kb": total,
        "free_kb": free,
        "available_kb": available,
        "used_percent": round((total - available) * 100 / total, 1),
    }


def parse_cpu(rows):
    """Parse realtime/load_status rows [timestamp, cpu, cpu, cpu] into the latest CPU %."""
    if not isinstance(rows, list):
        return None
    for row in reversed(rows):
        if isinstance(row, list) and len(row) >= 2:
            value = _to_int(row[1])
            if value is not None and 0 <= value <= 100:
                return value
    return None


def _rate_mbit(value):
    """Convert RXRATE strings such as '39M' to an int Mbit/s."""
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([MG]?)\s*", value)
        if match:
            number = float(match[1]) * (1000 if match[2] == "G" else 1)
            return int(round(number))
    return _to_int(value)


def parse_radios_and_clients(result):
    """Parse overview?status=1 into per-band radio info and per-client link metrics.

    Returns (radios, clients). radios is keyed by '2.4GHz'/'5GHz'; clients is keyed
    by lower-case MAC. Never raises on unexpected shapes: unknown data is skipped.
    """
    radios = {}
    clients = {}
    wifinets = result.get("wifinets") if isinstance(result, dict) else None
    if not isinstance(wifinets, list):
        return radios, clients
    for radio in wifinets:
        if not isinstance(radio, dict) or radio.get("opmode") not in _AP_MODES or not radio.get("device"):
            continue
        band = radio.get("band") if isinstance(radio.get("band"), dict) else {}
        if band.get("a"):
            label = "5GHz"
        elif band.get("g") or band.get("b"):
            label = "2.4GHz"
        else:
            continue
        info = radios.setdefault(label, {"device": radio.get("device"), "channel": _to_int(radio.get("channel")),
                                          "noise": None, "tx_power": None, "clients": 0})
        for network in radio.get("networks") or []:
            if (not isinstance(network, dict) or str(network.get("up")).lower() != "true"
                    or network.get("bssid") == _ZERO_BSSID or not network.get("ssid")
                    or str(network.get("nawds")) == "1"):
                continue
            noise = _to_int(network.get("noise"))
            if info["noise"] is None and noise not in (None, 0):
                info["noise"] = noise
            power = _to_int(network.get("txpower"))
            if info["tx_power"] is None and power not in (None, 0):
                info["tx_power"] = power
            associations = network.get("assoclist")
            if not isinstance(associations, dict):
                continue
            for mac, station in associations.items():
                if not isinstance(station, dict) or not isinstance(mac, str):
                    continue
                info["clients"] += 1
                clients[mac.lower()] = {
                    "band": label,
                    "ssid": network.get("ssid"),
                    "rssi": _to_int(station.get("rssi")),
                    "rx_rate_mbit": _rate_mbit(station.get("RXRATE")),
                    "idle_s": _to_int(station.get("idle")),
                    "mode": station.get("MODE") or "",
                    "rx": station.get("rx_bytes") or "",
                    "tx": station.get("tx_bytes") or "",
                }
    return radios, clients
