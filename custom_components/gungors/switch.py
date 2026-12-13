"""Switch platform for the gungors integration.

- `switch.gungor_customizations_tatil_modu`: Home/Away. On = away: the calendar starts no
  program whose class says `away: skip` (the default; running ones end at once, runs stop),
  `away: run` ones keep running, then the house is synced. Off = home: an occurrence whose
  start was missed starts now, then the house is synced again.
- `switch.gungor_customizations_<program>`: one per program. On = the program runs (its
  calendar timing, or a run started by hand). Turning it on starts the program (a paused
  timing of its own goes on, else a run of 3 h), turning it off ends it (a run stops, a
  running timing is paused until its own end). The calendar starts it at its `when` times.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.util import slugify

from .const import DOMAIN
from .program import async_get_manager


def _device(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Gungor Customizations",
        entry_type=DeviceEntryType.SERVICE,
    )


def _programs_device(entry: ConfigEntry) -> DeviceInfo:
    """The room programs grouped on a device of their own under the integration's."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_programs")},
        name="Programlar",
        entry_type=DeviceEntryType.SERVICE,
        via_device=(DOMAIN, entry.entry_id),
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager = async_get_manager(hass)
    registry = er.async_get(hass)
    # gungors before 4.0 had a select per program (before 3.20 a switch): they are gone
    for reg in list(registry.entities.values()):
        if (
            reg.platform == DOMAIN and reg.domain == "select" and reg.config_entry_id == entry.entry_id
            and reg.unique_id.startswith(("timed_", "timeless_"))
        ):
            registry.async_remove(reg.entity_id)
    known: dict[str, ProgramSwitch] = {}

    @callback
    def sync_switches() -> None:
        """Follow the programs: add a switch for a new one, drop a deleted one."""
        wanted = {f"program_{uid}": uid for uid in manager.runnable}
        for unique_id in [u for u in known if u not in wanted]:
            hass.async_create_task(known.pop(unique_id).async_remove_entity())
        new = []
        for unique_id, uid in wanted.items():
            if unique_id not in known:
                known[unique_id] = switch = ProgramSwitch(entry, unique_id, uid, manager.runnable[uid]["summary"])
                new.append(switch)
        if new:
            async_add_entities(new)

    entry.async_on_unload(manager.add_listener(sync_switches))
    sync_switches()
    async_add_entities([AwaySwitch(entry)])


class AwaySwitch(SwitchEntity):
    """Home/Away: the calendar on hold and the house in holiday mode."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Tatil modu"
    _attr_icon = "mdi:airplane"

    def __init__(self, entry: ConfigEntry) -> None:
        self._attr_unique_id = "away_mode"
        self._attr_device_info = _device(entry)

    @property
    def is_on(self) -> bool:
        return async_get_manager(self.hass).on_hold

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_get_manager(self.hass).add_listener(self.async_write_ha_state))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_set_away(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_set_away(False)


class ProgramSwitch(SwitchEntity):
    """A program: on while it runs."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:calendar-check"

    def __init__(self, entry: ConfigEntry, unique_id: str, uid: str, summary: str) -> None:
        self._attr_unique_id = unique_id
        self._uid = uid
        self._attr_device_info = _programs_device(entry)
        # the id of a new program keeps the old `switch.gungor_customizations_<name>` form
        self.entity_id = f"switch.gungor_customizations_{slugify(summary)}"

    @property
    def name(self) -> str:
        item = async_get_manager(self.hass).runnable.get(self._uid)
        return item["summary"] if item else self._uid

    @property
    def is_on(self) -> bool:
        return async_get_manager(self.hass).is_on(self._uid)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        manager = async_get_manager(self.hass)
        rec = manager.defs.get(self._uid, {})
        uids = list(rec.get("uids", ()))
        items = [p for p in manager.programs_cached() if p["uid"] in (*uids, self._uid)]
        # a run by hand is what the program does now: it comes first
        states = [p["run_state"] for p in items if p.get("run_state")] + [p["state"] for p in items]
        order = ("running", "paused", "preheating", "scheduled")
        state = next((s for s in order if s in states), states[0] if states else None)
        item = manager.runnable.get(self._uid)
        away = None
        if item is not None:
            from .rules import parse_program  # noqa: PLC0415

            away = manager.away_of(parse_program(item["description"]))
        return {"program_uids": uids, "program_state": state, "away": away}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_get_manager(self.hass).add_listener(self.async_write_ha_state))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_turn_on(self._uid)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_turn_off(self._uid)

    async def async_remove_entity(self) -> None:
        registry = er.async_get(self.hass)
        if self.entity_id and registry.async_get(self.entity_id):
            registry.async_remove(self.entity_id)  # removes the entity too
        else:
            await self.async_remove()
