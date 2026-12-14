"""Button platform for the gungors integration.

- `button.evi_senkronla` (config entry, on the integration's service device): the whole-house
  sync, every device to the `on_sync` of the layer on its top (`gungors.sync`).
- `button.immich_fetch_<source>` ("<Source> çek": fetch that source now, see README), `button.immich_sync` ("Immich senkronla", same device, unavailable while Immich is not
  configured): the whole Immich Sync, what `gungors.immich_run` does.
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
    """The sync buttons, on the integration's page (its service device)."""
    from .immich_ui import load_sources  # noqa: PLC0415

    try:
        sources = await hass.async_add_executor_job(load_sources, hass)
    except ValueError:  # no readable rules file: the one source there is
        sources = {"partou": {"name": "Partou"}}
    async_add_entities([
        HouseSyncButton(entry), ImmichSyncButton(entry),
        *(ImmichFetchButton(entry, sid, src.get("name", sid)) for sid, src in sources.items()),
    ])


class HouseSyncButton(ButtonEntity):
    """Sync the house: every device to the `on_sync` of its top layer."""

    _attr_has_entity_name = True
    _attr_name = "Evi senkronla"
    _attr_icon = "mdi:sync"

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


class ImmichSyncButton(ButtonEntity):
    """The whole Immich Sync now (face detection and recognition, video scan, rules, albums)."""

    _attr_name = "Immich senkronla"
    _attr_unique_id = "immich_sync"
    entity_id = "button.immich_sync"
    _attr_icon = "mdi:image-search"

    def __init__(self, entry: ConfigEntry) -> None:
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Gungor Customizations",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        return async_get_manager(self.hass) is not None

    async def async_press(self) -> None:
        manager = async_get_manager(self.hass)
        if manager is not None:
            manager.async_sync()


class ImmichFetchButton(ButtonEntity):
    """Fetch the content of one source now (the source's own Fetch, what its timer does too)."""

    _attr_icon = "mdi:cloud-download"

    def __init__(self, entry: ConfigEntry, source: str, name: str) -> None:
        self._source = source
        self._attr_name = f"{name} çek"
        self._attr_unique_id = f"immich_fetch_{source}"
        self.entity_id = f"button.immich_fetch_{source}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Gungor Customizations",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        return async_get_manager(self.hass) is not None

    async def async_press(self) -> None:
        manager = async_get_manager(self.hass)
        if manager is not None:
            manager.async_fetch(self._source)
