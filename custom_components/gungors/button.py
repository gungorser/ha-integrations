"""Button platform for the gungors integration.

- `button.evi_senkronla` (config entry, on the integration's service device): the whole-house
  sync, every device to the `on_sync` of the layer on its top (`gungors.sync`).
- `button.immich_sync`: an Immich run now. Loaded only when Immich is configured (immich.py);
  does what `gungors.immich_run` does, in the current `select.immich` mode.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .immich import async_get_manager


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """The whole-house sync button, on the integration's page (its service device)."""
    async_add_entities([HouseSyncButton(entry)])


class HouseSyncButton(ButtonEntity):
    """Sync the house: every device to the `on_sync` of its top layer."""

    _attr_has_entity_name = True
    _attr_name = "Evi senkronla"
    _attr_icon = "mdi:home-sync"

    def __init__(self, entry: ConfigEntry) -> None:
        self._attr_unique_id = "house_sync"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Gungor Customizations",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_press(self) -> None:
        from .program import async_get_manager as program_manager  # noqa: PLC0415

        await program_manager(self.hass).async_sync_all()


async def async_setup_platform(
    hass: HomeAssistant,
    config: dict[str, Any],
    async_add_entities: AddEntitiesCallback,
    discovery_info: dict[str, Any] | None = None,
) -> None:
    if discovery_info is None or async_get_manager(hass) is None:
        return
    async_add_entities([ImmichSyncButton()])


class ImmichSyncButton(ButtonEntity):
    """Sync the Immich albums now."""

    _attr_name = "immich sync"
    _attr_unique_id = "immich_sync"
    _attr_icon = "mdi:sync"

    async def async_press(self) -> None:
        manager = async_get_manager(self.hass)
        if manager is not None:
            await manager.async_run(force=True)
