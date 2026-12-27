"""Media player wrapper: one TV over the Philips, Android TV and Cast originals."""
from __future__ import annotations

import pytest

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

from custom_components.gungors.features import link_media_player

from .conftest import setup_platform

TV = "media_player.phys_salon_philips"
REMOTE = "media_player.phys_salon_remote"
ADB = "media_player.phys_salon_adb"
CAST = "media_player.phys_salon_spotify"
WRAPPER = "media_player.salon_tv"
MAC = "AA:BB:CC:DD:EE:FF"

LINK = {"tv": TV, "remote": REMOTE, "adb": ADB, "cast": CAST, "wake": MAC, "apps": ["Netflix", "YouTube"],
        "wake_timeout": 1}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch) -> None:
    monkeypatch.setattr(link_media_player, "WAKE_POLL", 0.02)
    monkeypatch.setattr(link_media_player, "WAKE_RESEND", (0.0, 0.05, 0.1))


@pytest.fixture(autouse=True)
def services(hass: HomeAssistant, calls) -> None:
    async def noop(call: ServiceCall) -> None:
        return None

    for service in ("turn_on", "turn_off", "volume_up", "volume_down", "volume_mute", "volume_set",
                    "select_source", "media_play", "media_pause", "media_stop", "media_next_track",
                    "media_previous_track", "play_media"):
        if not hass.services.has_service("media_player", service):
            hass.services.async_register("media_player", service, noop)
    hass.services.async_register("wake_on_lan", "send_magic_packet", noop)


def originals(hass: HomeAssistant, tv="off", remote="unavailable", adb="unavailable", cast="unavailable",
              attrs: dict | None = None) -> None:
    attrs = attrs or {}
    hass.states.async_set(TV, tv, {"source_list": ["Watch TV", "HDMI 1", "HDMI 2"], "source": "HDMI 1",
                                   **attrs.get("tv", {})})
    hass.states.async_set(REMOTE, remote, attrs.get("remote", {}))
    hass.states.async_set(ADB, adb, attrs.get("adb", {}))
    hass.states.async_set(CAST, cast, attrs.get("cast", {}))


async def setup(hass: HomeAssistant, **link) -> None:
    await setup_platform(hass, "media_player", {"name": "salon_tv", "features": [{"link": {**LINK, **link}}]})


async def call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call("media_player", service, {"entity_id": WRAPPER, **data}, blocking=True)
    await hass.async_block_till_done()


async def test_off_when_android_entities_unavailable(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")
    await setup(hass)
    state = hass.states.get(WRAPPER)
    assert state.state == "off"
    assert state.attributes["source_list"] == ["Watch TV", "HDMI 1", "HDMI 2", "Netflix", "YouTube"]
    # features follow the roles even while the originals are unavailable
    features = state.attributes["supported_features"]
    for name in ("TURN_ON", "TURN_OFF", "SELECT_SOURCE", "VOLUME_SET", "PLAY_MEDIA", "VOLUME_MUTE"):
        assert features & link_media_player.F[name], name


async def test_mirror_on_playing_and_source(hass: HomeAssistant, calls) -> None:
    originals(
        hass, tv="on", adb="idle", cast="playing",
        attrs={"cast": {"media_title": "Song", "media_artist": "Artist", "volume_level": 0.3},
               "adb": {"source": "Netflix"}},
    )
    await setup(hass)
    state = hass.states.get(WRAPPER)
    assert state.state == "playing"
    assert state.attributes["media_title"] == "Song"
    assert state.attributes["volume_level"] == 0.3
    assert state.attributes["source"] == "HDMI 1"
    assert state.attributes["app"] == "Netflix"

    hass.states.async_set(CAST, "unavailable")
    hass.states.async_set(TV, "off")
    hass.states.async_set(ADB, "unavailable")
    await hass.async_block_till_done()
    state = hass.states.get(WRAPPER)
    assert state.state == "off"
    assert state.attributes.get("source") is None


async def test_commands_route_to_roles(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on", remote="on", adb="on", cast="playing")
    await setup(hass)

    await call(hass, "volume_up")
    assert calls.of("media_player", "volume_up", TV)
    await call(hass, "select_source", source="HDMI 2")
    assert calls.of("media_player", "select_source", TV)[-1]["source"] == "HDMI 2"
    await call(hass, "select_source", source="Netflix")
    assert calls.of("media_player", "select_source", ADB)[-1]["source"] == "Netflix"
    await call(hass, "volume_mute", is_volume_muted=True)
    assert calls.of("media_player", "volume_mute", REMOTE)
    await call(hass, "volume_set", volume_level=0.4)
    assert calls.of("media_player", "volume_set", CAST)[-1]["volume_level"] == 0.4
    await call(hass, "turn_off")
    assert calls.of("media_player", "turn_off", TV)
    # Spotify plays: pause goes to the Cast entity, not a key to the TV
    await call(hass, "media_pause")
    assert calls.of("media_player", "media_pause", CAST)
    assert not calls.of("media_player", "media_pause", REMOTE)
    # nothing playing on Cast: the remote's key
    hass.states.async_set(CAST, "idle")
    await hass.async_block_till_done()
    await call(hass, "media_pause")
    assert calls.of("media_player", "media_pause", REMOTE)
    await call(hass, "play_media", media_content_type="music", media_content_id="spotify:track:1")
    assert calls.of("media_player", "play_media", CAST)
    await call(hass, "select_source", source="HDMI 2")
    with pytest.raises(HomeAssistantError):
        await call(hass, "select_source", source="Nothing")


async def test_turn_on_sends_wake_on_lan_and_waits(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")
    await setup(hass)

    async def tv_comes_on() -> None:
        import asyncio  # noqa: PLC0415

        await asyncio.sleep(0.2)
        hass.states.async_set(TV, "on", {"source_list": ["Watch TV"], "source": "Watch TV"})

    task = hass.async_create_task(tv_comes_on())
    await call(hass, "turn_on")
    await task
    assert calls.of("wake_on_lan", "send_magic_packet")[0]["mac"] == MAC
    assert hass.states.get(WRAPPER).state == "on"
    assert not any(calls.of("media_player", "turn_on", e) for e in (TV, REMOTE, ADB))


async def test_turn_on_falls_back_and_fails_clearly(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="on")
    hass.states.async_set(REMOTE, "unavailable")
    await setup(hass, wake_timeout=1)
    # No answer to Wake-on-LAN and no Android entity to try: a clear error.
    with pytest.raises(HomeAssistantError, match="did not turn on"):
        await call(hass, "turn_on")
    assert calls.of("wake_on_lan", "send_magic_packet")



async def test_turn_on_without_mac_uses_the_remote(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="off")
    await setup_platform(
        hass, "media_player",
        {"name": "salon_tv", "features": [{"link": {"tv": TV, "remote": REMOTE}}]},
    )
    with pytest.raises(HomeAssistantError):  # the remote stays off in this test
        await call(hass, "turn_on")
    assert calls.of("media_player", "turn_on", REMOTE)
    assert not calls.of("wake_on_lan", "send_magic_packet")


async def test_turn_on_when_already_on_does_nothing(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on")
    await setup(hass)
    await call(hass, "turn_on")
    assert not calls.of("wake_on_lan", "send_magic_packet")
    assert not any(calls.of("media_player", "turn_on", e) for e in (TV, REMOTE, ADB))
