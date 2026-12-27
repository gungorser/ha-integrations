"""Media player platform for the gungors integration.

`GungorsMediaPlayer` knows only Home Assistant's media_player contract. Every service
becomes a request that travels down the feature chain:

- turn_on / turn_off          -> Request({"power": True / False})
- volume_up / volume_down     -> Request({"volume_step": +1 / -1})
- mute_volume                 -> Request({"mute": bool})
- set_volume_level            -> Request({"volume": float})
- select_source               -> Request({"source": str})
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
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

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
        await self.gw_request(Request({"source": source}))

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
