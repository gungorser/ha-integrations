"""Switch platform for the gungors integration.

`switch.gungor_customizations_tatil_modu` (config entry, on the integration's service device):
Home/Away. On = away: every program whose class says `away: skip` (the default) is switched
off (timed ones end at once, timeless runs stop), `away: run` ones keep running, then the house
is synced. The calendar itself never stops. Off = home: every timed program is switched on
again (one whose start was missed starts now), timeless ones stay off, then synced again.

One switch per timeless program (`switch.gungor_customizations_<name>`): on = a run exists
(running, paused or waiting to start), turning on starts it, off ends it.

One switch per timed program (an instance of a program class, or a rules entry): on = the
calendar starts it at its times, off = it does not (a running one ends). Away switches them.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
    async_add_entities([AwaySwitch(entry)])
    manager = async_get_manager(hass)
    known: dict[str, TimelessSwitch] = {}
    timed: dict[str, TimedSwitch] = {}

    @callback
    def sync_switches() -> None:
        """Follow the timeless programs: add a switch for a new one, drop a deleted one."""
        # one switch per program: a program with timings has the timed one
        wanted = {
            uid: item for uid, item in manager.timeless.items()
            if manager.timed_group(item["summary"]) is None
        }
        for uid in [u for u in known if u not in wanted]:
            hass.async_create_task(known.pop(uid).async_remove_entity())
        new = [TimelessSwitch(entry, uid) for uid in wanted if uid not in known]
        for switch in new:
            known[switch.uid] = switch
        if new:
            async_add_entities(new)
        groups = manager.timed_groups()
        for key in [k for k in timed if k not in groups]:
            hass.async_create_task(timed.pop(key).async_remove_entity())
        fresh = [TimedSwitch(entry, key) for key in groups if key not in timed]
        for switch in fresh:
            timed[switch.key] = switch
        if fresh:
            async_add_entities(fresh)

    entry.async_on_unload(manager.add_listener(sync_switches))
    sync_switches()


class AwaySwitch(SwitchEntity):
    """Home/Away: the calendar on hold and the house in holiday mode."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Tatil modu"
    _attr_icon = "mdi:airplane"

    def __init__(self, entry: ConfigEntry) -> None:
        self._attr_unique_id = "away_mode"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Gungor Customizations",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def is_on(self) -> bool:
        return async_get_manager(self.hass).on_hold

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_get_manager(self.hass).add_listener(self.async_write_ha_state))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_set_away(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_set_away(False)


class TimelessSwitch(SwitchEntity):
    """A timeless program: on while it has a run, turning it on starts it, off ends it."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, entry: ConfigEntry, uid: str) -> None:
        self.uid = uid
        self._attr_unique_id = f"timeless_{uid}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Gungor Customizations",
            entry_type=DeviceEntryType.SERVICE,
        )

    def _item(self) -> dict[str, Any] | None:
        return next(
            (p for p in async_get_manager(self.hass).programs() if p["uid"] == self.uid), None
        )

    @property
    def name(self) -> str:
        item = async_get_manager(self.hass).timeless.get(self.uid)
        return item["summary"] if item else self.uid

    @property
    def is_on(self) -> bool:
        item = self._item()
        return item is not None and item["state"] != "idle"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        item = self._item()
        return {"program_uid": self.uid, "program_state": item["state"] if item else None}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_get_manager(self.hass).add_listener(self.async_write_ha_state))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_start(self.uid)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_stop(self.uid)

    async def async_remove_entity(self) -> None:
        registry = er.async_get(self.hass)
        if self.entity_id and registry.async_get(self.entity_id):
            registry.async_remove(self.entity_id)  # removes the entity too
        else:
            await self.async_remove()


class TimedSwitch(TimelessSwitch):
    """A timed program: on = the calendar starts it, off = it stays off (a running one ends)."""

    _attr_icon = "mdi:calendar-check"

    def __init__(self, entry: ConfigEntry, key: str) -> None:
        super().__init__(entry, key)
        self.key = key
        slug = key.removeprefix("class:")
        self._attr_unique_id = f"timed_{slug}"

    def _group(self) -> dict[str, Any] | None:
        return async_get_manager(self.hass).timed_groups().get(self.key)

    @property
    def name(self) -> str:
        group = self._group()
        return group["summary"] if group else self.key

    @property
    def is_on(self) -> bool:
        return self.key not in async_get_manager(self.hass).disabled

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        manager = async_get_manager(self.hass)
        group = self._group()
        states = [
            p["state"] for p in manager.programs()
            if group is not None and p["uid"] in group["uids"]
        ]
        order = ("running", "paused", "preheating", "scheduled")
        state = next((s for s in order if s in states), states[0] if states else None)
        return {
            "program_uids": group["uids"] if group else [],
            "program_state": state,
            "away": group["away"] if group else None,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_arm(self.key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await async_get_manager(self.hass).async_arm(self.key, False)
