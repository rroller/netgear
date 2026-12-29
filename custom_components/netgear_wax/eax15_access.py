"""Block or allow one client on an EAX15, the way the stock Connected Devices page saves its access control.

The extender keeps a deny list. The page lists every client it knows (connected ones, and blocked ones that
are offline), shows a "deny" box per client only while access control is on, and saves the WHOLE list in one
post. A careless post would therefore drop other entries, so this module re-sends every entry unchanged and
flips only the one flag. It never turns access control on or off.
"""

from .client_names import normalize_mac


class AccessFormError(ValueError):
    """The request cannot be made safely."""


NETWORKS = {"main": ("wifi", "acl_on"), "guest": ("wifi_guest", "acl_on_guest")}


def _post_name(name):
    """What the stock page re-posts for a name: '+' and spaces become &nbsp;. Percent-encoded names are not reproduced."""
    if "%" in name:
        raise AccessFormError(
            "A client on the extender has a name that cannot be re-saved safely"
        )
    return name.replace("+", " ").replace("&nbsp;", " ").replace(" ", "&nbsp;")


def _snapshot(devices):
    """The complete, explicit state the extender reported, or an error.

    Every write re-sends BOTH networks' access-control flags and EVERY client with its block flag. A missing or
    unrecognised value must never be turned into "off" or "allowed": that could switch the other network's access
    control off or clear another client's block. So an incomplete snapshot stops the whole write.
    """
    if not isinstance(devices, dict):
        raise AccessFormError("The extender's client list is incomplete")
    flags = {}
    for name, (_, key) in NETWORKS.items():
        value = str(devices.get(key))
        if value not in ("0", "1"):
            raise AccessFormError(
                f"The extender did not say whether access control is on for the {name} network"
            )
        flags[name] = value == "1"
    lists = {}
    for name, (list_key, _) in NETWORKS.items():
        entries = devices.get(list_key)
        if not isinstance(entries, list):
            raise AccessFormError("The extender's client list is incomplete")
        for entry in entries:
            if not isinstance(entry, dict) or not normalize_mac(entry.get("mac", "")):
                raise AccessFormError("A client on the extender has no address")
            if str(entry.get("block")) not in ("0", "1"):
                raise AccessFormError(
                    "A client on the extender has an unknown block state"
                )
        lists[name] = entries
    return flags, lists


def build_post(devices, mac, blocked, network="main"):
    """Return (pairs, change) for the save, or (None, None) when the client already is as requested.

    ``devices`` is the extender's refresh_dev.aspx answer.
    """
    if network not in NETWORKS:
        raise AccessFormError("Unknown network")
    target = normalize_mac(mac)
    flags, lists = _snapshot(devices)
    if not flags[network]:
        raise AccessFormError(
            f"Access control is off for the {network} network on the extender, so blocking has no effect"
        )
    found = [
        entry
        for entry in lists[network]
        if normalize_mac(entry.get("mac", "")) == target
    ]
    if not found:
        if not blocked:
            return None, None  # not in the list: nothing is blocked
        raise AccessFormError(
            "The client must be connected to the extender to be added to its block list"
        )
    if (str(found[0].get("block")) == "1") == blocked:
        return None, None

    pairs = _form(flags, lists, "wifi_devices", {}, (target, blocked, network))
    return pairs, (target, blocked, network)


def _form(flags, lists, flag, toggles, change=None):
    """The whole Connected Devices form; ``toggles`` overrides the on/off state of a network, ``change`` flips one client."""
    on = {name: toggles.get(name, flags[name]) for name in NETWORKS}
    pairs = [
        ("submit_flag", flag),
        ("devTotalNum", str(len(lists["main"]))),
        ("devTotalNumGuest", str(len(lists["guest"]))),
        ("accessCtrlToggle", "1" if on["main"] else "0"),
        ("accessCtrlToggleGuest", "1" if on["guest"] else "0"),
    ]
    target, blocked, network = change or (None, False, None)
    if on["main"]:
        pairs.append(("access_control", "1"))
    for index, entry in enumerate(lists["main"]):
        pairs.append(
            (f"wifiNewItem{index}", _item(entry, target, blocked, network == "main"))
        )
    if on["guest"]:
        pairs.append(("access_control_guest", "1"))
    for index, entry in enumerate(lists["guest"]):
        pairs.append(
            (
                f"wifiNewItemGuest{index}",
                _item(entry, target, blocked, network == "guest"),
            )
        )
    return pairs


def build_toggle_post(devices, network, on):
    """The save that switches access control of one network on or off, or None when it already is.

    The list is re-sent exactly as the extender reports it, so no client is added or removed. The flag name
    follows the stock page's own toggle handler; switching it on and off worked on a real EAX15 (V1.0.3.36).
    """
    if network not in NETWORKS:
        raise AccessFormError("Unknown network")
    flags, lists = _snapshot(devices)
    if flags[network] == on:
        return None
    return _form(
        flags,
        lists,
        "wlacl_ctl" if network == "main" else "wlacl_ctl_guest",
        {network: on},
    )


def _item(entry, target, blocked, in_target_list):
    mac = normalize_mac(entry.get("mac", ""))
    if not mac:
        raise AccessFormError("A client on the extender has no address")
    flag = (
        blocked if in_target_list and mac == target else str(entry.get("block")) == "1"
    )
    return f"{1 if flag else 0} {mac.upper()} {_post_name(str(entry.get('name', '')))}"


def is_blocked(devices, mac, network="main"):
    """True or False when the extender's own list says so; None when the list or the entry cannot be trusted.

    A client that is not in a complete list is not blocked. A missing list is "unknown", never "nobody is blocked".
    """
    entries = devices.get(NETWORKS[network][0]) if isinstance(devices, dict) else None
    if not isinstance(entries, list):
        return None
    target = normalize_mac(mac)
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        if normalize_mac(entry.get("mac", "")) == target:
            value = str(entry.get("block"))
            return {"1": True, "0": False}.get(value)
    return False
