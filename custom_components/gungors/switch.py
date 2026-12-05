"""Switch platform for the gungors integration.

`switch.gungor_customizations_tatil_modu` (config entry, on the integration's service device):
Home/Away. On = away: the whole calendar on hold (`gungors.hold_programs`): no program runs, starts or is
preheated for, timeless runs included; then the house is synced (the fixed classes' `on_sync`).
Off = home: the hold lifted (`gungors.resume_programs`), then synced again. The state is the
calendar's hold (stored, kept over a restart).

One switch per timeless program (`switch.gungor_customizations_<name>`): on = a run exists
(running, paused or waiting to start), turning on starts it, off ends it.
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

    @callback
    def sync_switches() -> None:
        """Follow the timeless programs: add a switch for a new one, drop a deleted one."""
        wanted = dict(manager.timeless)
        for uid in [u for u in known if u not in wanted]:
            hass.async_create_task(known.pop(uid).async_remove_entity())
        new = [TimelessSwitch(entry, uid) for uid in wanted if uid not in known]
        for switch in new:
            known[switch.uid] = switch
        if new:
            async_add_entities(new)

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
