"""Read-only extra metrics for the original WAX214 (pure parsing, no HA imports)."""

import re

_AP_MODES = ("ap", "wds_ap", "sta_ap")
_ZERO_BSSID = "00:00:00:00:00:00"
_COUNTER_MODULUS = 2**32  # the realtime traffic counters are 32-bit and wrap
_INTERFACE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,16}")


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


def parse_bytes(value):
    """Convert strings such as '216671Kb' to bytes (the AP's 'Kb' means kilobytes)."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGkmg]?)[Bb]?\s*", value)
        if match:
            scale = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[match[2].upper()]
            return int(float(match[1]) * scale)
    return None


def valid_interface(name):
    """Interface names come from the AP and are used in a URL path: accept plain names only."""
    return isinstance(name, str) and _INTERFACE_NAME.fullmatch(name) is not None


def parse_bandwidth(rows):
    """Parse realtime/bandwidth_status rows [time, rx_bytes, rx_pkts, tx_bytes, tx_pkts].

    Returns {"rx": raw_rx_bytes, "tx": raw_tx_bytes} from the latest valid row, or None.
    """
    if not isinstance(rows, list):
        return None
    for row in reversed(rows):
        if isinstance(row, list) and len(row) >= 4:
            rx, tx = _to_int(row[1]), _to_int(row[3])
            if rx is not None and tx is not None and rx >= 0 and tx >= 0:
                return {"rx": rx, "tx": tx}
    return None


def parse_bandwidth_samples(rows):
    """Keep timestamped counter samples so wraps between status polls are counted."""
    samples = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list) or len(row) < 5:
                continue
            timestamp = _to_int(row[0])
            counters = parse_bandwidth([row])
            if timestamp is not None and timestamp >= 0 and counters is not None:
                samples[timestamp] = counters
    return sorted(samples.items())


def advance_counter(previous, raw, reset=False):
    """Add the increase of a wrapping 32-bit counter to a running total.

    previous is None or (last_raw, total). reset=True means the AP restarted, so the
    counter started again from zero and the whole raw value is new traffic.
    Returns (raw, total).
    """
    if previous is None:
        return raw, raw
    last_raw, total = previous
    if reset:
        return raw, total + raw
    return raw, total + (raw - last_raw) % _COUNTER_MODULUS


def _bandwidth_mhz(htmode):
    match = re.fullmatch(r"HT(\d+)", htmode) if isinstance(htmode, str) else None
    return int(match[1]) if match else None


def _band_label(radio):
    band = radio.get("band") if isinstance(radio.get("band"), dict) else {}
    if band.get("a"):
        return "5GHz"
    if band.get("g") or band.get("b"):
        return "2.4GHz"
    return None


def parse_networks(result):
    """Active SSID networks keyed by their slot name (for example 'wifi0_ssid_2').

    Each value has the SSID, the band, the interface name and the client count.
    """
    networks = {}
    wifinets = result.get("wifinets") if isinstance(result, dict) else None
    if not isinstance(wifinets, list):
        return networks
    for radio in wifinets:
        if (
            not isinstance(radio, dict)
            or radio.get("opmode") not in _AP_MODES
            or not radio.get("device")
        ):
            continue
        label = _band_label(radio)
        if label is None:
            continue
        for network in radio.get("networks") or []:
            if (
                not isinstance(network, dict)
                or str(network.get("up")).lower() != "true"
                or network.get("bssid") == _ZERO_BSSID
                or not network.get("ssid")
                or str(network.get("nawds")) == "1"
            ):
                continue
            slot, ifname = network.get("networkname"), network.get("ifname")
            if not isinstance(slot, str) or not slot or not valid_interface(ifname):
                continue
            associations = network.get("assoclist")
            networks[slot] = {
                "ssid": network["ssid"],
                "band": label,
                "ifname": ifname,
                "clients": len(associations) if isinstance(associations, dict) else 0,
            }
    return networks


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
        if (
            not isinstance(radio, dict)
            or radio.get("opmode") not in _AP_MODES
            or not radio.get("device")
        ):
            continue
        label = _band_label(radio)
        if label is None:
            continue
        info = radios.setdefault(
            label,
            {
                "device": radio.get("device"),
                "channel": _to_int(radio.get("channel")),
                "noise": None,
                "tx_power": None,
                "clients": 0,
                "bandwidth_mhz": _bandwidth_mhz(radio.get("htmode")),
                "wifi_mode": radio.get("hwmode") or None,
            },
        )
        for network in radio.get("networks") or []:
            if (
                not isinstance(network, dict)
                or str(network.get("up")).lower() != "true"
                or network.get("bssid") == _ZERO_BSSID
                or not network.get("ssid")
                or str(network.get("nawds")) == "1"
            ):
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
                    "rx_bytes": parse_bytes(station.get("rx_bytes")),
                    "tx_bytes": parse_bytes(station.get("tx_bytes")),
                }
    return radios, clients


LED_NAMES = ("power", "lan_1", "wlan24", "wlan5")
_LED_OBJECT = re.compile(r"\bvar\s+led\s*=\s*\{([^{}]*)\}")
_LED_PAIR = re.compile(r"""([A-Za-z_][A-Za-z0-9_]*)\s*:\s*["']([01])["']""")


def parse_leds(document):
    """Parse the page's ``var led = {...}`` into ``{name: is_on}`` for the known LEDs.

    The AP uses 0 for on and 1 for off. Returns None when the object is missing
    or lacks one of the LEDs, so a changed page is never mistaken for a state.
    """
    match = _LED_OBJECT.search(document) if isinstance(document, str) else None
    if not match:
        return None
    pairs = dict(_LED_PAIR.findall(match[1]))
    if any(name not in pairs for name in LED_NAMES):
        return None
    return {name: pairs[name] == "0" for name in LED_NAMES}


def led_form(leds, name, on):
    """Build the diag_led form fields: every LED keeps its state except ``name``.

    ``led_other`` is the page's master switch for the other LEDs; it is always
    sent as 0 so it never changes anything beyond the single requested LED.
    """
    state = {**leds, name: bool(on)}
    value = lambda led: "0" if state[led] else "1"
    return {
        "led_power": value("power"),
        "led_other": "0",
        "led_lan_1": value("lan_1"),
        "led_wlan24": value("wlan24"),
        "led_wlan5": value("wlan5"),
    }
