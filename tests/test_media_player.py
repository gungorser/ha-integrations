"""Media player wrapper: one TV over the Philips, Android TV and Cast originals."""
from __future__ import annotations

import asyncio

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

LINK = {"tv": TV, "remote": REMOTE, "adb": ADB, "cast": CAST, "wake": MAC, "wake_address": "192.168.0.93",
        "apps": {"Netflix": "com.netflix.ninja", "YouTube": "com.google.android.youtube.tv"}, "wake_timeout": 1}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch) -> None:
    monkeypatch.setattr(link_media_player, "WAKE_POLL", 0.02)
    monkeypatch.setattr(link_media_player, "WAKE_RESEND", 0.05)
    monkeypatch.setattr(link_media_player, "POWER_KEY_WAIT", 0.3)
    monkeypatch.setattr(link_media_player, "UP_WAIT", 0.3)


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
    hass.services.async_register("persistent_notification", "create", noop)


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


def screen_on_with_the_power_key(hass: HomeAssistant) -> None:
    """The power key (turn_on of the remote) turns the TV on: the Philips entity says so afterwards."""
    from homeassistant.const import EVENT_CALL_SERVICE  # noqa: PLC0415

    def listener(event) -> None:
        data = event.data
        if data["domain"] == "media_player" and data["service"] == "turn_on" and (
            data["service_data"].get("entity_id") == REMOTE
        ):
            hass.states.async_set(TV, "on", {"source_list": ["Watch TV", "HDMI 1"], "source": "Watch TV"})
            hass.states.async_set(ADB, "idle")

    hass.bus.async_listen(EVENT_CALL_SERVICE, listener)


async def settle(hass: HomeAssistant) -> None:
    """Wait for the wrapper's background work (turning on, choosing a source after it)."""
    entity = hass.data["entity_components"]["media_player"].get_entity(WRAPPER)
    while entity._link_bg_tasks:
        await asyncio.wait(set(entity._link_bg_tasks), timeout=5)
    await hass.async_block_till_done()


async def call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call("media_player", service, {"entity_id": WRAPPER, **data}, blocking=True)
    await hass.async_block_till_done()
    await settle(hass)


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
    assert calls.of("media_player", "select_source", ADB)[-1]["source"] == "com.netflix.ninja"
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


async def test_turn_on_wakes_the_network_then_presses_power(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")  # remote/adb unavailable: the TV is asleep, off the network
    await setup(hass)

    async def network_comes_back() -> None:
        await asyncio.sleep(0.15)
        hass.states.async_set(REMOTE, "off")
        hass.states.async_set(ADB, "off")

    task = hass.async_create_task(network_comes_back())
    screen_on_with_the_power_key(hass)
    await hass.services.async_call("media_player", "turn_on", {"entity_id": WRAPPER}, blocking=True)
    # the call returns at once and shows the asked state, before anything happened
    assert hass.states.get(WRAPPER).state == "on"
    await settle(hass)
    await task
    magic = calls.of("wake_on_lan", "send_magic_packet")
    assert {"mac": MAC, "broadcast_address": "192.168.0.93"} in magic  # straight to the TV
    assert {"mac": MAC} in magic  # and broadcast
    assert calls.of("media_player", "turn_on", REMOTE)  # the packet only wakes the network: the power key
    assert hass.states.get(WRAPPER).state in ("on", "idle")


async def test_turn_on_uses_remote_at_once_when_it_answers(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="off")  # standby, still on the network
    await setup(hass)

    screen_on_with_the_power_key(hass)
    await call(hass, "turn_on")
    assert not calls.of("wake_on_lan", "send_magic_packet")
    assert calls.of("media_player", "turn_on", REMOTE)
    assert hass.states.get(WRAPPER).state in ("on", "idle")


async def test_turn_on_that_fails_is_shown_and_reported(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")
    await setup(hass, wake_timeout=1)
    await call(hass, "turn_on")  # nothing answers, the packets go out, in the end it gives up
    assert calls.of("wake_on_lan", "send_magic_packet")
    note = calls.of("persistent_notification", "create")
    assert note and "did not turn on" in note[0]["message"]
    assert hass.states.get(WRAPPER).state == "off"  # the asked "on" is not kept


async def test_turn_off_shows_off_at_once(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on", remote="on")
    await setup(hass)
    await hass.services.async_call("media_player", "turn_off", {"entity_id": WRAPPER}, blocking=True)
    await hass.async_block_till_done()
    assert calls.of("media_player", "turn_off", TV)
    assert hass.states.get(WRAPPER).state == "off"  # the Philips entity still says on


async def test_turn_on_when_already_on_does_nothing(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on")
    await setup(hass)
    await call(hass, "turn_on")
    assert not calls.of("wake_on_lan", "send_magic_packet")
    assert not any(calls.of("media_player", "turn_on", e) for e in (TV, REMOTE, ADB))


async def test_choosing_a_source_while_off_turns_the_tv_on_first(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="off", adb="off")
    await setup(hass)

    screen_on_with_the_power_key(hass)
    await call(hass, "select_source", source="YouTube")
    assert calls.of("media_player", "turn_on", REMOTE)
    assert calls.of("media_player", "select_source", ADB)[-1]["source"] == "com.google.android.youtube.tv"


async def test_the_tv_sources_are_known_while_it_is_off(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on")
    await setup(hass)
    assert "HDMI 2" in hass.states.get(WRAPPER).attributes["source_list"]
    hass.states.async_set(TV, "off")  # the Philips entity lists no sources while off
    await hass.async_block_till_done()
    assert "HDMI 2" in hass.states.get(WRAPPER).attributes["source_list"]


# --- YouTube profile ---------------------------------------------------------------------------

YT = "com.google.android.youtube.tv"
USERS: dict[str, str] = {}
CHOOSER = "255 0 0 255\n15 15 15 255\n15 15 15 255\n"
HOME = "15 15 15 255\n2 136 209 255\n255 255 255 255\n"


class Adb:
    """The `androidtv.adb_command` service: screenshots answer from `screens`, keys are recorded."""

    def __init__(self) -> None:
        self.screens: list[str] = []
        self.keys: list[str] = []

    async def __call__(self, call: ServiceCall):
        command = call.data["command"]
        if command.startswith("input keyevent"):
            self.keys.append(command.rsplit(" ", 1)[1])
            return {call.data["entity_id"]: {"adb_response": ""}}
        screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        return {call.data["entity_id"]: {"adb_response": screen}}


@pytest.fixture
def adb(hass: HomeAssistant, monkeypatch) -> Adb:
    from homeassistant.core import SupportsResponse  # noqa: PLC0415

    monkeypatch.setattr(link_media_player, "YOUTUBE_PROFILE_POLL", 0.02)
    monkeypatch.setattr(link_media_player, "YOUTUBE_KEY_GAP", 0.0)
    monkeypatch.setattr(link_media_player, "YOUTUBE_PROFILE_WAIT", 0.5)
    fake = Adb()

    async def handler(call: ServiceCall):
        return await fake(call)

    hass.services.async_register("androidtv", "adb_command", handler, supports_response=SupportsResponse.OPTIONAL)
    return fake


async def youtube_setup(hass: HomeAssistant, profiles: dict, default: int | None = None) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: PLC0415

    rows = [
        {"name": f"profil {n}", "person": profiles.get(str(n)), "default": n == default}
        for n in range(1, max(map(int, profiles), default=0) + 1)
    ]
    MockConfigEntry(domain="gungors", options={"tv": {"youtube": {"profiles": rows}}}).add_to_hass(hass)
    for name in ("melike", "sercan"):
        user = await hass.auth.async_create_user(name, group_ids=["system-admin"])
        USERS[name] = user.id
        hass.states.async_set(f"person.{name}", "home", {"user_id": user.id})
    originals(hass, tv="on", adb="idle")
    await setup(hass, apps={"Netflix": "com.netflix.ninja", "YouTube": YT})


async def pick(hass: HomeAssistant, user_id: str | None) -> None:
    from homeassistant.core import Context  # noqa: PLC0415

    await hass.services.async_call(
        "media_player", "select_source", {"entity_id": WRAPPER, "source": "YouTube"},
        blocking=True, context=Context(user_id=user_id),
    )
    await hass.async_block_till_done()
    # the profile is picked by a background task: let it look at the screen and press the keys
    task = getattr(hass.data["entity_components"]["media_player"].get_entity(WRAPPER), "_link_profile_task", None)
    if task is not None:
        await asyncio.wait({task}, timeout=2)


async def test_youtube_profile_of_the_caller(hass: HomeAssistant, calls, adb: Adb) -> None:
    await youtube_setup(hass, {"1": "person.melike", "2": "person.sercan"}, default=1)
    adb.screens = [HOME, CHOOSER]
    await pick(hass, USERS["sercan"])
    assert calls.of("media_player", "select_source", ADB)[-1]["source"] == YT  # the package, not the name
    assert adb.keys == ["KEYCODE_DPAD_RIGHT", "KEYCODE_ENTER"]  # second profile: right once, enter


async def test_youtube_default_profile_without_a_known_user(hass: HomeAssistant, calls, adb: Adb) -> None:
    await youtube_setup(hass, {"1": "person.melike", "2": "person.sercan"}, default=2)
    adb.screens = [CHOOSER]
    await pick(hass, None)  # an automation or a voice command
    assert adb.keys == ["KEYCODE_DPAD_RIGHT", "KEYCODE_ENTER"]
    adb.keys.clear()
    stranger = await hass.auth.async_create_user("stranger", group_ids=["system-admin"])
    await pick(hass, stranger.id)
    assert adb.keys == ["KEYCODE_DPAD_RIGHT", "KEYCODE_ENTER"]


async def test_youtube_nothing_pressed_when_the_screen_never_shows(hass: HomeAssistant, calls, adb: Adb) -> None:
    await youtube_setup(hass, {"1": "person.melike"}, default=1)
    adb.screens = [HOME]  # YouTube opened straight on a profile
    await pick(hass, USERS["melike"])
    await hass.async_block_till_done()
    assert adb.keys == []


async def test_youtube_no_default_no_keys(hass: HomeAssistant, calls, adb: Adb) -> None:
    await youtube_setup(hass, {"1": "person.melike"})
    adb.screens = [CHOOSER]
    await pick(hass, None)
    assert adb.keys == []
    await pick(hass, USERS["melike"])  # first profile: no right presses, only enter
    assert adb.keys == ["KEYCODE_ENTER"]


async def test_the_tv_is_a_device_of_the_integration(hass: HomeAssistant) -> None:
    from homeassistant.helpers import device_registry as dr, entity_registry as er  # noqa: PLC0415
    from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: PLC0415

    entry = MockConfigEntry(domain="gungors", options={})
    entry.add_to_hass(hass)
    originals(hass, tv="off")
    await setup_platform(
        hass, "media_player",
        {"name": "tv", "unique_id": "tv_media_player", "features": [{"link": {"tv": TV}}]},
    )
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get(registry.async_get("media_player.tv").device_id)
    assert device is not None and device.name == "TV"
    assert entry.entry_id in device.config_entries
