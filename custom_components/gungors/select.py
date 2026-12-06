"""Select platform for the gungors integration: one select per program.

`select.gungor_customizations_<program>` (on the integration's service device), options:
- `auto`: the calendar starts the program at its times (only a program with timings).
- `manual`: its on-demand run goes now (only a program with `on_demand`); a timed program is
  off meanwhile and `auto` again when the run ends.
- `off`: nothing starts, a running program or run ends.
Away mode switches the `away: skip` programs to `off`, and the timed ones back to `auto`.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .program import async_get_manager


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager = async_get_manager(hass)
    registry = er.async_get(hass)
    # gungors before 3.20 had a switch per program: they are gone
    for reg in list(registry.entities.values()):
        if (
            reg.platform == DOMAIN and reg.domain == "switch" and reg.config_entry_id == entry.entry_id
            and reg.unique_id.startswith(("timed_", "timeless_"))
        ):
            registry.async_remove(reg.entity_id)
    known: dict[str, ProgramSelect] = {}

    @callback
    def sync_selects() -> None:
        """Follow the programs: add a select for a new one, drop a deleted one."""
        groups = manager.timed_groups()
        wanted: dict[str, tuple[str | None, str | None]] = {}
        for key in groups:
            wanted[f"timed_{key.removeprefix('class:')}"] = (key, None)
        for uid in manager.timeless:
            if manager.marker_group(uid) is None:
                wanted[f"timeless_{uid}"] = (None, uid)
        for uid_ in [u for u in known if u not in wanted]:
            hass.async_create_task(known.pop(uid_).async_remove_entity())
        new = []
        for unique_id, (group, uid) in wanted.items():
            if unique_id not in known:
                known[unique_id] = select = ProgramSelect(entry, unique_id, group, uid)
                new.append(select)
        if new:
            async_add_entities(new)

    entry.async_on_unload(manager.add_listener(sync_selects))
    sync_selects()


class ProgramSelect(SelectEntity):
    """A program: off, auto (the calendar) or manual (its on-demand run)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:calendar-check"

    def __init__(self, entry: ConfigEntry, unique_id: str, group: str | None, uid: str | None) -> None:
        self._attr_unique_id = unique_id
        self._group = group
        self._uid = uid
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Gungor Customizations",
            entry_type=DeviceEntryType.SERVICE,
        )

    def _marker(self) -> str | None:
        """The on-demand entry of this program (it changes when the program is saved)."""
        manager = async_get_manager(self.hass)
        return self._uid if self._group is None else manager.marker_of(self._group)

    @property
    def name(self) -> str:
        manager = async_get_manager(self.hass)
        if self._group is not None:
            group = manager.timed_groups().get(self._group)
            return group["summary"] if group else self._group
        item = manager.timeless.get(self._uid or "")
        return item["summary"] if item else str(self._uid)

    @property
    def options(self) -> list[str]:
        return async_get_manager(self.hass).modes_of(self._group, self._marker())

    @property
    def current_option(self) -> str:
        return async_get_manager(self.hass).mode_of(self._group, self._marker())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        manager = async_get_manager(self.hass)
        programs = manager.programs()
        if self._group is not None:
            group = manager.timed_groups().get(self._group)
            uids = group["uids"] if group else []
            away = group["away"] if group else None
        else:
            uids = [self._uid] if self._uid else []
            away = None
        marker = self._marker()
        if marker is not None:
            uids = [*uids, marker]
        states = [p["state"] for p in programs if p["uid"] in uids]
        order = ("running", "paused", "preheating", "scheduled")
        state = next((s for s in order if s in states), states[0] if states else None)
        return {"program_uids": uids, "program_state": state, "away": away}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_get_manager(self.hass).add_listener(self.async_write_ha_state))

    async def async_select_option(self, option: str) -> None:
        await async_get_manager(self.hass).async_set_mode(self._group, self._marker(), option)

    async def async_remove_entity(self) -> None:
        registry = er.async_get(self.hass)
        if self.entity_id and registry.async_get(self.entity_id):
            registry.async_remove(self.entity_id)  # removes the entity too
        else:
            await self.async_remove()
