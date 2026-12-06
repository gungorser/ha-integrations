"""Switch platform for the gungors integration.

`switch.gungor_customizations_tatil_modu` (config entry, on the integration's service device):
Home/Away. On = away: every program whose class says `away: skip` (the default) is switched
off (timed ones end at once, on-demand runs stop), `away: run` ones keep running, then the house
is synced. The calendar itself never stops. Off = home: every timed program is `auto` again
(one whose start was missed starts now), on-demand ones stay off, then synced again.

The programs themselves are `select` entities (select.py).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .program import async_get_manager


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([AwaySwitch(entry)])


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
