"""Keep WBE710 SSID switches usable across polls and integration reloads."""

import asyncio
import re

from homeassistant.helpers.storage import Store

from .client import Ssid
from .const import DOMAIN


def _radio(s):
    return s.wlan_id, s.vap


def _restore(row):
    slot, name, wlan, vap = row
    if not (
        re.fullmatch(r"SSID[0-9]+", slot)
        and isinstance(name, str)
        and name
        and re.fullmatch(r"wlan[0-3]", wlan)
        and re.fullmatch(r"vap[0-9]+", vap)
    ):
        raise ValueError("Invalid cached SSID")
    s = Ssid(ssid=name, wlan_id=wlan, vap=vap, enabled=False)
    s.ssid_id = s.ssid_index = slot
    return s


class DisabledProfiles:
    """Remember only profiles HA disabled, scoped to one physical AP."""

    def __init__(self, hass, entry_id):
        self.store = Store(hass, 1, f"{DOMAIN}.{entry_id}.disabled_ssids", private=True)
        self.device = None
        self.saved = {}

    async def _save(self):
        # Never persist the AP response: it also contains wireless credentials.
        await self.store.async_save(
            {
                "device": self.device,
                "radios": [
                    [s.ssid_id, s.ssid, *_radio(s)]
                    for group in self.saved.values()
                    for s in group
                ],
            }
        )

    async def merge(self, state, live):
        # WBE710 firmware bug (15.0.0.18 and 15.1.0.6): ssidGetDetails
        # omits disabled profiles, even though ssidSetDetails can still
        # re-enable them by ID. Never infer a profile from a failed poll.
        device = [state.mac_address, state.serial_number]
        if not all(device):
            raise ValueError("Missing WBE710 identity")
        if device != self.device:
            data = await self.store.async_load()
            self.saved = {}
            if isinstance(data, dict) and data.get("device") == device:
                try:
                    for row in data["radios"]:
                        s = _restore(row)
                        self.saved.setdefault(s.ssid_id, []).append(s)
                except (TypeError, ValueError, KeyError):
                    self.saved.clear()
            self.device = device
            if data and (not isinstance(data, dict) or data.get("device") != device):
                await self._save()
        # Live assignments always win, including a renamed network, a
        # reused radio slot or the same network moved to another slot.
        conflicts = [
            slot
            for slot, group in self.saved.items()
            if any(
                s.ssid_id == slot or s.ssid == old.ssid or _radio(s) == _radio(old)
                for s in live
                for old in group
            )
        ]
        if conflicts:
            for slot in conflicts:
                del self.saved[slot]
            await self._save()
        return live + [s for group in self.saved.values() for s in group]

    async def change(self, client, slot, name, enabled):
        """Run under the coordinator lock. Verify against fresh, uncached data."""
        state = await client.async_get_state(check_firmware=False)
        if state.model != "WBE710" or self.device != [
            state.mac_address,
            state.serial_number,
        ]:
            raise ValueError("Access point changed")
        live = await client.async_get_ssids()
        known = await self.merge(state, live)
        group = [s for s in known if s.ssid_id == slot]
        if (
            not group
            or any(s.ssid != name for s in group)
            or any(s.ssid == name and s.ssid_id != slot for s in live)
        ):
            raise ValueError("SSID changed or missing")
        if slot in self.saved and not enabled:
            return
        await client.async_enable_ssid(group, enabled)
        expected = {_radio(s) for s in group}
        for delay in (1, 2, 4, 6, 8):
            await asyncio.sleep(delay)
            current = await client.async_get_ssids()
            rows = [s for s in current if s.ssid_id == slot]
            if any(s.ssid != name for s in rows):
                raise ValueError("SSID slot reassigned")
            if not enabled and not rows:
                self.saved[slot] = [_restore([slot, name, *_radio(s)]) for s in group]
                await self.merge(state, current)
                if slot not in self.saved:
                    raise ValueError("SSID reassigned")
                await self._save()
                return
            if {_radio(s) for s in rows} == expected and all(
                s.enabled == enabled for s in rows
            ):
                await self.merge(state, current)
                return
        raise ValueError("WBE710 did not confirm the SSID change")
