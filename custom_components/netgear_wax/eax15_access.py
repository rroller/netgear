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
        raise AccessFormError("A client on the extender has a name that cannot be re-saved safely")
    return name.replace("+", " ").replace("&nbsp;", " ").replace(" ", "&nbsp;")


def build_post(devices, mac, blocked, network="main"):
    """Return (pairs, change) for the save, or (None, None) when the client already is as requested.

    ``devices`` is the extender's refresh_dev.aspx answer.
    """
    if network not in NETWORKS:
        raise AccessFormError("Unknown network")
    target = normalize_mac(mac)
    key, acl_key = NETWORKS[network]
    if str(devices.get(acl_key)) != "1":
        raise AccessFormError(f"Access control is off for the {network} network on the extender, so blocking has no effect")
    lists = {}
    for name, (list_key, _) in NETWORKS.items():
        entries = devices.get(list_key)
        if not isinstance(entries, list):
            raise AccessFormError("The extender's client list is incomplete")
        lists[name] = entries
    found = [entry for entry in lists[network] if normalize_mac(entry.get("mac", "")) == target]
    if not found:
        if not blocked:
            return None, None  # not in the list: nothing is blocked
        raise AccessFormError("The client must be connected to the extender to be added to its block list")
    if (str(found[0].get("block")) == "1") == blocked:
        return None, None

    pairs = _form(devices, lists, "wifi_devices", {}, (target, blocked, network))
    return pairs, (target, blocked, network)


def _form(devices, lists, flag, toggles, change=None):
    """The whole Connected Devices form; ``toggles`` overrides the on/off state of a network, ``change`` flips one client."""
    on = {name: toggles.get(name, str(devices.get(key)) == "1") for name, (_, key) in NETWORKS.items()}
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
        pairs.append((f"wifiNewItem{index}", _item(entry, target, blocked, network == "main")))
    if on["guest"]:
        pairs.append(("access_control_guest", "1"))
    for index, entry in enumerate(lists["guest"]):
        pairs.append((f"wifiNewItemGuest{index}", _item(entry, target, blocked, network == "guest")))
    return pairs


def build_toggle_post(devices, network, on):
    """The save that switches access control of one network on or off, or None when it already is.

    The list is re-sent exactly as the extender reports it, so no client is added or removed. The flag name
    follows the stock page's own toggle handler; it has not been captured from a real switch-over.
    """
    if network not in NETWORKS:
        raise AccessFormError("Unknown network")
    lists = {}
    for name, (list_key, _) in NETWORKS.items():
        entries = devices.get(list_key)
        if not isinstance(entries, list):
            raise AccessFormError("The extender's client list is incomplete")
        lists[name] = entries
    key = NETWORKS[network][1]
    if key not in devices:
        raise AccessFormError("The extender does not report its access control state")
    if (str(devices.get(key)) == "1") == on:
        return None
    return _form(devices, lists, "wlacl_ctl" if network == "main" else "wlacl_ctl_guest", {network: on})


def _item(entry, target, blocked, in_target_list):
    mac = normalize_mac(entry.get("mac", ""))
    if not mac:
        raise AccessFormError("A client on the extender has no address")
    flag = blocked if in_target_list and mac == target else str(entry.get("block")) == "1"
    return f"{1 if flag else 0} {mac.upper()} {_post_name(str(entry.get('name', '')))}"


def is_blocked(devices, mac, network="main"):
    """Whether the client is on the block list (False when it is not listed)."""
    target = normalize_mac(mac)
    for entry in devices.get(NETWORKS[network][0]) or []:
        if normalize_mac(entry.get("mac", "")) == target:
            return str(entry.get("block")) == "1"
    return False
