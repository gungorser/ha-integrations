"""Media player platform for the gungors integration.

`GungorsMediaPlayer` knows only Home Assistant's media_player contract. Every service
becomes a request that travels down the feature chain:

- turn_on / turn_off          -> Request({"power": True / False})
- volume_up / volume_down     -> Request({"volume_step": +1 / -1})
- mute_volume                 -> Request({"mute": bool})
- set_volume_level            -> Request({"volume": float})
- select_source               -> Request({"source": str, "user_id": HA user id or None})
- play / pause / stop         -> Request({"transport": "play" | "pause" | "stop"})
- next / previous track       -> Request({"transport": "next" | "previous"})
- play_media                  -> Request({"play_media": {"type", "id", "extra"}})

The wrapper keeps no state of its own: the `link` feature mirrors the original
entities (see features/link_media_player.py).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.media_player import (
    PLATFORM_SCHEMA as MEDIA_PLAYER_PLATFORM_SCHEMA,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .const import DOMAIN
from .core import GungorsEntity, Request
from .platform import async_setup_features_platform, features_schema

DOMAIN_MEDIA_PLAYER = "media_player"

PLATFORM_SCHEMA = features_schema(DOMAIN_MEDIA_PLAYER, MEDIA_PLAYER_PLATFORM_SCHEMA, {})


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    await async_setup_features_platform(
        hass, config, async_add_entities, DOMAIN_MEDIA_PLAYER, GungorsMediaPlayer, []
    )


class GungorsMediaPlayer(GungorsEntity, MediaPlayerEntity):
    """Feature-agnostic media player: the request chain."""

    _attr_device_class = MediaPlayerDeviceClass.TV
    _attr_state = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._gw_attach_device()

    def _gw_attach_device(self) -> None:
        """The TV is a device of Gungor Customizations, so its settings sit on the device page.

        Entities of a YAML platform have no config entry, so Home Assistant ignores their
        `device_info`: the device is made here, under the integration's entry, and the
        entity is put on it.
        """
        entries = self.hass.config_entries.async_entries(DOMAIN)
        if not entries or self.registry_entry is None:
            return
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=entries[0].entry_id,
            identifiers={(DOMAIN, f"{entries[0].entry_id}_tv_{self.gw_wrapper}")},
            name=" ".join(w.upper() if len(w) <= 2 else w.title() for w in self.gw_wrapper.split("_")),
            entry_type=DeviceEntryType.SERVICE,
            via_device=(DOMAIN, entries[0].entry_id),
        )
        if self.registry_entry.device_id != device.id:
            er.async_get(self.hass).async_update_entity(self.entity_id, device_id=device.id)

    # --- HA media_player API -> requests -------------------------------------

    async def async_turn_on(self) -> None:
        await self.gw_request(Request({"power": True}))

    async def async_turn_off(self) -> None:
        await self.gw_request(Request({"power": False}))

    async def async_volume_up(self) -> None:
        await self.gw_request(Request({"volume_step": 1}))

    async def async_volume_down(self) -> None:
        await self.gw_request(Request({"volume_step": -1}))

    async def async_mute_volume(self, mute: bool) -> None:
        await self.gw_request(Request({"mute": mute}))

    async def async_set_volume_level(self, volume: float) -> None:
        await self.gw_request(Request({"volume": volume}))

    async def async_select_source(self, source: str) -> None:
        # who asked (a dashboard click carries the HA user): the TV picks that user's app profile
        user_id = self._context.user_id if self._context is not None else None
        await self.gw_request(Request({"source": source, "user_id": user_id}))

    async def async_media_play(self) -> None:
        await self.gw_request(Request({"transport": "play"}))

    async def async_media_pause(self) -> None:
        await self.gw_request(Request({"transport": "pause"}))

    async def async_media_stop(self) -> None:
        await self.gw_request(Request({"transport": "stop"}))

    async def async_media_next_track(self) -> None:
        await self.gw_request(Request({"transport": "next"}))

    async def async_media_previous_track(self) -> None:
        await self.gw_request(Request({"transport": "previous"}))

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        await self.gw_request(
            Request({"play_media": {"type": media_type, "id": media_id, "extra": kwargs}})
        )

    # --- chain end ---------------------------------------------------------------

    async def gw_apply(self, request: Request) -> None:
        await super().gw_apply(request)
        self.async_write_ha_state()
