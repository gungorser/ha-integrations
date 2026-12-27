"""Media player wrapper: one TV over the Android TV Remote, adb, Philips and Cast originals."""
from __future__ import annotations

import asyncio

import pytest

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from custom_components.gungors.features import link_media_player

from .conftest import setup_platform

TV = "media_player.phys_salon_philips"
REMOTE = "media_player.phys_salon_remote"
KEYS = "remote.phys_salon_remote"
ADB = "media_player.phys_salon_adb"
CAST = "media_player.phys_salon_spotify"
WRAPPER = "media_player.salon_tv"
MAC = "AA:BB:CC:DD:EE:FF"

LINK = {"remote": REMOTE, "adb": ADB, "tv": TV, "cast": CAST, "wake": MAC, "wake_address": "192.168.0.93",
        "apps": {"Netflix": "com.netflix.ninja", "YouTube": "com.google.android.youtube.tv"}, "wake_timeout": 1}


@pytest.fixture(autouse=True)
def fast(monkeypatch) -> None:
    monkeypatch.setattr(link_media_player, "WAKE_POLL", 0.02)
    monkeypatch.setattr(link_media_player, "WAKE_RESEND", 0.05)
    monkeypatch.setattr(link_media_player, "KEY_RETRY", 0.2)
    monkeypatch.setattr(link_media_player, "READY_WAIT", 0.5)


@pytest.fixture(autouse=True)
def network(hass: HomeAssistant, monkeypatch) -> None:
    """The TV's remote/adb port answers while one of them is not unavailable (tests have no TV to connect to)."""

    async def tcp_open(host, port, timeout=1.2) -> bool:
        return any(
            (hass.states.get(e) is not None and hass.states.get(e).state != "unavailable") for e in (REMOTE, ADB)
        )

    monkeypatch.setattr(link_media_player, "_tcp_open", tcp_open)
    monkeypatch.setattr(link_media_player, "DOWN_GRACE", 0.3)


@pytest.fixture(autouse=True)
def services(hass: HomeAssistant, calls) -> None:
    async def noop(call: ServiceCall) -> None:
        return None

    async def adb_noop(call: ServiceCall):
        return {call.data["entity_id"]: {"adb_response": ""}}

    for service in ("turn_on", "turn_off", "volume_up", "volume_down", "volume_mute", "volume_set",
                    "select_source", "media_play", "media_pause", "media_stop", "media_next_track",
                    "media_previous_track", "play_media"):
        if not hass.services.has_service("media_player", service):
            hass.services.async_register("media_player", service, noop)
    hass.services.async_register("wake_on_lan", "send_magic_packet", noop)
    hass.services.async_register("persistent_notification", "create", noop)
    hass.services.async_register("remote", "send_command", noop)
    hass.services.async_register("androidtv", "adb_command", adb_noop, supports_response=SupportsResponse.OPTIONAL)


def originals(hass: HomeAssistant, tv="off", remote="unavailable", adb="unavailable", cast="unavailable",
              attrs: dict | None = None) -> None:
    attrs = attrs or {}
    hass.states.async_set(TV, tv, {"source_list": ["Watch TV", "HDMI 1", "HDMI 2"], "source": "HDMI 1",
                                   **attrs.get("tv", {})})
    hass.states.async_set(REMOTE, remote, attrs.get("remote", {}))
    hass.states.async_set(ADB, adb, attrs.get("adb", {}))
    hass.states.async_set(CAST, cast, attrs.get("cast", {}))
    hass.states.async_set(KEYS, remote if remote != "unavailable" else "off")


async def setup(hass: HomeAssistant, **link) -> None:
    await setup_platform(hass, "media_player", {"name": "salon_tv", "features": [{"link": {**LINK, **link}}]})


def entity(hass: HomeAssistant):
    return hass.data["entity_components"]["media_player"].get_entity(WRAPPER)


async def settle(hass: HomeAssistant) -> None:
    """Wait for the wrapper's background work (turning on, choosing a source after it)."""
    while entity(hass)._link_bg_tasks:
        await asyncio.wait(set(entity(hass)._link_bg_tasks), timeout=5)
    await hass.async_block_till_done()


async def call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call("media_player", service, {"entity_id": WRAPPER, **data}, blocking=True)
    await hass.async_block_till_done()
    await settle(hass)


def on_when_the_power_key_is_pressed(hass: HomeAssistant, philips_lag: bool = False) -> None:
    """The remote's turn_on brings the TV up: the remote says on, adb answers; the Philips entity later."""

    def listener(event) -> None:
        data = event.data
        if data["domain"] == "media_player" and data["service"] == "turn_on" and (
            data["service_data"].get("entity_id") == REMOTE
        ):
            hass.states.async_set(REMOTE, "on")
            hass.states.async_set(ADB, "idle")
            if not philips_lag:
                hass.states.async_set(TV, "on", {"source_list": ["Watch TV", "HDMI 1"], "source": "Watch TV"})

    hass.bus.async_listen(EVENT_CALL_SERVICE, listener)


def sent(calls, entity_id: str, domain="media_player", service="turn_on") -> list:
    return calls.of(domain, service, entity_id)


# --- state -------------------------------------------------------------------------------------


async def test_state_is_the_remotes_not_the_philips_entitys(hass: HomeAssistant) -> None:
    originals(hass, tv="off", remote="on", adb="idle")  # the Philips entity is 25 s late
    await setup(hass)
    assert hass.states.get(WRAPPER).state == "idle"
    hass.states.async_set(REMOTE, "off")  # screen off, Philips still says on
    hass.states.async_set(TV, "on")
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).state == "off"
    for role in (REMOTE, ADB):
        hass.states.async_set(role, "unavailable")  # off the network: off
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).state == "off"


async def test_the_remote_dropping_for_a_moment_is_not_off(hass: HomeAssistant) -> None:
    originals(hass, tv="on", remote="on", adb="idle")
    await setup(hass)
    hass.states.async_set(REMOTE, "unavailable")  # the connection drops for a second while the TV is on
    hass.states.async_set(ADB, "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).state != "off"
    hass.states.async_set(REMOTE, "on")
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).state != "off"
    hass.states.async_set(REMOTE, "unavailable")  # gone for good: off after the grace time
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).state == "off"


async def test_features_follow_the_roles_and_sources_are_known_while_off(hass: HomeAssistant) -> None:
    originals(hass, tv="on", remote="on")
    await setup(hass)
    state = hass.states.get(WRAPPER)
    assert state.attributes["source_list"] == ["Watch TV", "HDMI 1", "HDMI 2", "Netflix", "YouTube"]
    features = state.attributes["supported_features"]
    for name in ("TURN_ON", "TURN_OFF", "SELECT_SOURCE", "VOLUME_SET", "PLAY_MEDIA", "VOLUME_MUTE", "VOLUME_STEP"):
        assert features & link_media_player.F[name], name
    hass.states.async_set(TV, "off")  # the Philips entity lists no sources while off
    hass.states.async_set(REMOTE, "off")
    await hass.async_block_till_done()
    assert "HDMI 2" in hass.states.get(WRAPPER).attributes["source_list"]


async def test_mirror_playing_and_source(hass: HomeAssistant) -> None:
    originals(
        hass, tv="on", remote="on", adb="idle", cast="playing",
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


async def test_the_app_in_front_comes_from_the_foreground_sensor(hass: HomeAssistant) -> None:
    originals(hass, tv="on", remote="on", adb="idle", attrs={"adb": {"source": "Android TV Launcher"}})
    hass.states.async_set("sensor.tv_foreground_app", "com.netflix.ninja")
    await setup(hass, foreground="sensor.tv_foreground_app")
    state = hass.states.get(WRAPPER)
    assert state.attributes["app"] == "Netflix" and state.attributes["source"] == "Netflix"
    hass.states.async_set("sensor.tv_foreground_app", "com.google.android.tvlauncher")
    await hass.async_block_till_done()
    state = hass.states.get(WRAPPER)
    assert state.attributes["app"] == "Ana ekran" and state.attributes["source"] == "HDMI 1"
    hass.states.async_set("sensor.tv_foreground_app", "unknown")  # its adb read timed out: keep the last app
    await hass.async_block_till_done()
    state = hass.states.get(WRAPPER)
    assert state.attributes["app"] == "Ana ekran" and state.attributes["source"] == "HDMI 1"
    hass.states.async_set("sensor.tv_foreground_app", "com.netflix.ninja")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.tv_foreground_app", "unknown")
    await hass.async_block_till_done()
    state = hass.states.get(WRAPPER)
    assert state.attributes["app"] == "Netflix" and state.attributes["source"] == "Netflix"  # not "Android TV Launcher"
    hass.states.async_set("sensor.tv_foreground_app", "org.droidtv.playtv")
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).attributes["app"] == "Watch TV"
    hass.states.async_set("sensor.tv_foreground_app", "com.example.other")
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPER).attributes["app"] == "com.example.other"


# --- commands ----------------------------------------------------------------------------------


async def test_commands_go_to_the_best_original(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on", remote="on", adb="idle", cast="idle")
    await setup(hass)
    await call(hass, "volume_up")
    assert sent(calls, REMOTE, service="volume_up") and not sent(calls, TV, service="volume_up")
    await call(hass, "volume_mute", is_volume_muted=True)
    assert sent(calls, REMOTE, service="volume_mute")
    await call(hass, "volume_set", volume_level=0.4)
    assert sent(calls, CAST, service="volume_set")[-1]["volume_level"] == 0.4
    await call(hass, "select_source", source="HDMI 2")  # an input: only the Philips entity has them
    assert sent(calls, TV, service="select_source")[-1]["source"] == "HDMI 2"
    await call(hass, "select_source", source="Netflix")  # an app: adb, with the package
    assert sent(calls, ADB, service="select_source")[-1]["source"] == "com.netflix.ninja"
    await call(hass, "media_pause")
    assert sent(calls, REMOTE, service="media_pause")
    await call(hass, "play_media", media_content_type="music", media_content_id="spotify:track:1")
    assert sent(calls, CAST, service="play_media")
    hass.states.async_set(CAST, "playing")  # Spotify plays: pause is Spotify's
    await hass.async_block_till_done()
    await call(hass, "media_pause")
    assert sent(calls, CAST, service="media_pause")
    with pytest.raises(HomeAssistantError):
        await call(hass, "select_source", source="Nothing")


# --- turn off ----------------------------------------------------------------------------------


async def test_turn_off_uses_the_remote_and_shows_off_at_once(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on", remote="on", adb="idle")
    await setup(hass)
    await hass.services.async_call("media_player", "turn_off", {"entity_id": WRAPPER}, blocking=True)
    await hass.async_block_till_done()
    assert sent(calls, REMOTE, service="turn_off")
    assert not sent(calls, TV, service="turn_off")  # the Philips standby key is a toggle: never used
    assert hass.states.get(WRAPPER).state == "off"  # before the remote said so


async def test_a_second_turn_off_is_not_sent(hass: HomeAssistant, calls) -> None:
    """The remote's key is a toggle and its state is late: a second off would wake the TV it put to sleep."""
    originals(hass, tv="on", remote="on", adb="idle")
    await setup(hass)
    for _ in range(3):
        await hass.services.async_call("media_player", "turn_off", {"entity_id": WRAPPER}, blocking=True)
        await hass.async_block_till_done()
    assert len(sent(calls, REMOTE, service="turn_off")) == 1


async def test_turn_on_right_after_turn_off_is_not_lost(hass: HomeAssistant, calls) -> None:
    """The remote still says on for a few seconds after the TV went to sleep: an on pressed then waits for
    the off to show, then presses the key."""
    originals(hass, tv="on", remote="on", adb="idle")
    await setup(hass)
    on_when_the_power_key_is_pressed(hass)
    await hass.services.async_call("media_player", "turn_off", {"entity_id": WRAPPER}, blocking=True)
    await hass.services.async_call("media_player", "turn_on", {"entity_id": WRAPPER}, blocking=True)
    await asyncio.sleep(0.15)
    assert not sent(calls, REMOTE)  # the remote still says on: nothing pressed yet
    hass.states.async_set(REMOTE, "off")  # now the TV is really off
    await settle(hass)
    assert sent(calls, REMOTE)  # and the key came
    assert hass.states.get(WRAPPER).state in ("on", "idle")


async def test_turn_off_without_the_remote_uses_the_adb_sleep_key(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on", remote="unavailable", adb="idle")
    await setup(hass)
    await call(hass, "turn_off")
    assert calls.of("androidtv", "adb_command", ADB)[-1]["command"] == "input keyevent KEYCODE_SLEEP"


async def test_turn_off_of_a_tv_that_is_off_sends_nothing(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="off", adb="off")
    await setup(hass)
    await call(hass, "turn_off")
    assert not sent(calls, REMOTE, service="turn_off") and not calls.of("androidtv", "adb_command")
    assert hass.states.get(WRAPPER).state == "off"


# --- turn on -----------------------------------------------------------------------------------


async def test_turn_on_in_standby_is_the_remotes_key(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="off", adb="off")  # still on the network
    await setup(hass)
    on_when_the_power_key_is_pressed(hass, philips_lag=True)
    await hass.services.async_call("media_player", "turn_on", {"entity_id": WRAPPER}, blocking=True)
    assert hass.states.get(WRAPPER).state == "on"  # shown at once
    await settle(hass)
    assert sent(calls, REMOTE) and not calls.of("wake_on_lan", "send_magic_packet")
    assert hass.states.get(WRAPPER).state in ("on", "idle")  # the Philips entity is still "off": not used


async def test_turn_on_off_the_network_wakes_it_first(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")  # remote and adb unavailable: asleep, off the network

    await setup(hass)

    async def network_comes_back() -> None:
        await asyncio.sleep(0.15)
        hass.states.async_set(REMOTE, "off")
        hass.states.async_set(ADB, "off")

    task = hass.async_create_task(network_comes_back())
    on_when_the_power_key_is_pressed(hass)
    await call(hass, "turn_on")
    await task
    magic = calls.of("wake_on_lan", "send_magic_packet")
    assert {"mac": MAC, "broadcast_address": "192.168.0.93"} in magic and {"mac": MAC} in magic
    assert sent(calls, REMOTE)  # the packet only wakes the network: then the key
    assert hass.states.get(WRAPPER).state in ("on", "idle")


async def test_turn_on_falls_back_to_the_adb_wake_key(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="unavailable", adb="off")
    await setup(hass)
    await hass.services.async_call("media_player", "turn_on", {"entity_id": WRAPPER}, blocking=True)
    await asyncio.sleep(0.1)
    assert calls.of("androidtv", "adb_command", ADB)[0]["command"] == "input keyevent KEYCODE_WAKEUP"
    entity(hass)._link_cancel_bg()
    await settle(hass)


async def test_turn_on_that_fails_is_shown_and_reported(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")
    await setup(hass, wake_timeout=1)
    await call(hass, "turn_on")  # nothing answers: the packets go out, in the end it gives up
    assert calls.of("wake_on_lan", "send_magic_packet")
    note = calls.of("persistent_notification", "create")
    assert note and "did not turn on" in note[0]["message"]
    assert hass.states.get(WRAPPER).state == "off"  # the asked "on" is not kept


async def test_turn_off_cancels_a_turn_on_that_is_running(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off")  # asleep: the turn on is waiting for the network
    await setup(hass, wake_timeout=30)
    await hass.services.async_call("media_player", "turn_on", {"entity_id": WRAPPER}, blocking=True)
    await asyncio.sleep(0.1)
    sent_before = len(calls.of("wake_on_lan", "send_magic_packet"))
    await hass.services.async_call("media_player", "turn_off", {"entity_id": WRAPPER}, blocking=True)
    await settle(hass)
    assert hass.states.get(WRAPPER).state == "off"
    await asyncio.sleep(0.2)  # the turn on is over: no more packets
    assert len(calls.of("wake_on_lan", "send_magic_packet")) == sent_before
    assert not sent(calls, REMOTE, service="turn_off")


async def test_turn_on_when_already_on_does_nothing(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="on", remote="on")
    await setup(hass)
    await call(hass, "turn_on")
    assert not calls.of("wake_on_lan", "send_magic_packet") and not sent(calls, REMOTE)


# --- sources while the TV is off or just came on -----------------------------------------------


async def test_an_app_while_off_turns_the_tv_on_then_starts_it(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="off", adb="off")
    await setup(hass)
    on_when_the_power_key_is_pressed(hass)
    await call(hass, "select_source", source="Netflix")
    assert sent(calls, REMOTE)
    assert sent(calls, ADB, service="select_source")[-1]["source"] == "com.netflix.ninja"


async def test_an_input_waits_for_the_philips_entity(hass: HomeAssistant, calls) -> None:
    originals(hass, tv="off", remote="on", adb="idle")  # on for 2 s: the Philips entity is not yet
    await setup(hass)
    await hass.services.async_call(
        "media_player", "select_source", {"entity_id": WRAPPER, "source": "HDMI 1"}, blocking=True
    )
    assert not sent(calls, TV, service="select_source")  # not ready: nothing sent yet, the call returned
    hass.states.async_set(TV, "on", {"source_list": ["Watch TV", "HDMI 1"], "source": "Watch TV"})
    await settle(hass)
    assert sent(calls, TV, service="select_source")[-1]["source"] == "HDMI 1"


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
    originals(hass, tv="on", remote="on", adb="idle")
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
        {"name": "tv", "unique_id": "tv_media_player", "features": [{"link": {"remote": REMOTE}}]},
    )
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get(registry.async_get("media_player.tv").device_id)
    assert device is not None and device.name == "TV"
    assert entry.entry_id in device.config_entries


async def test_youtube_profile_keys_through_the_remote_entity(hass: HomeAssistant, calls, adb: Adb) -> None:
    await youtube_setup(hass, {"1": "person.melike", "2": "person.sercan"}, default=1)
    hass.states.async_set(KEYS, "on")
    # a wrapper whose link has `keys`: the D-pad goes through the remote entity, not adb
    entity(hass)._gw_conf["link"] = {**entity(hass)._gw_conf["link"], "keys": KEYS}
    adb.screens = [CHOOSER]
    await pick(hass, USERS["sercan"])
    await hass.async_block_till_done()
    commands = [c["command"] for c in calls.of("remote", "send_command", KEYS)]
    assert sorted(commands) == ["DPAD_CENTER", "DPAD_RIGHT"] and adb.keys == []  # (the recorder is not ordered)
