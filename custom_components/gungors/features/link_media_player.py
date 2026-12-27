"""`link` for media players: one TV wrapper over the TV's real entities.

A TV is reached through several integrations, each good at something else. `link` names
them by role; at least one of `remote`, `adb`, `tv` is needed::

    link:
      remote: media_player.phys_salon_remote   # Android TV Remote: state, power, volume, mute, keys
      keys: remote.phys_salon_remote           # its remote entity: D-pad keys (YouTube profile)
      adb: media_player.phys_salon_adb         # apps, screenshot (profile screen), explicit sleep/wake
      tv: media_player.phys_salon_philips      # sources (HDMI, Watch TV)
      cast: media_player.phys_salon_spotify    # Spotify / media URLs, volume level, now playing
      wake: "AA:BB:CC:DD:EE:FF"                # MAC for Wake-on-LAN
      wake_address: 192.168.0.93               # the TV's IP: the magic packet goes straight to it
      apps:                                    # apps `adb` starts (source list): name -> package
        Netflix: com.netflix.ninja
        YouTube: com.google.android.youtube.tv
      foreground: sensor.tv_foreground_app     # package of the app in front (optional)
      wake_timeout: 60                         # s to wait for the TV's network after Wake-on-LAN

Measured on the Philips Android TV (2026-12-27), and why the roles are used this way:

- The Philips entity says "on" about 25 s after the TV is on, the Android TV Remote entity
  in 2 s. So the on/off state is the remote's (`adb` when there is no remote); the Philips
  entity is only used for what only it can do (the HDMI / Watch TV sources).
- Every way to switch off (remote power key, adb sleep key, Philips standby) puts Android to
  sleep in 3 s; about 20 s later the TV leaves the network, then it is in standby.
- From standby the remote's `turn_on` brings the TV up in 2-4 s while it is still on the
  network (the first ~20 s); later only a magic packet sent straight to the TV's address wakes
  its network (10-15 s), and then the power key.

What the wrapper does:

- state: `on`/`off` from the remote (else adb, else the Philips entity when it is the only
  one); `unavailable` originals mean off. While on it shows what `cast` plays, else what adb
  reports, else plain `on`. It is never `unavailable`.
- turn_off: the remote's `turn_off` while it says on (instant), else adb `KEYCODE_SLEEP` (an
  explicit key: never turns a TV on); nothing is sent to a TV that is off, and a turn on that
  is still running is cancelled.
- turn_on: returns at once and shows `on`. In the background: the remote's `turn_on`, else adb
  `KEYCODE_WAKEUP`, whichever answers; with neither on the network, magic packets (to
  `wake_address` and broadcast) until one does. A failure is a persistent notification.
- volume step, mute, play/pause/stop, next/previous: the remote (adb for transport when it is
  not there; `cast` while it plays). Volume level: `cast`.
- source: HDMI / Watch TV go to the Philips entity (ready ~25 s after the TV came on, the
  wrapper waits), apps are started by adb with their package. Choosing a source while the TV
  is off turns it on first.
- YouTube asks "Who's watching?" at every cold start. When the source is the YouTube app and
  the TV's options (Configure > TV) say which profile the caller is, the profile is picked
  with the D-pad once the screen shows (recognised from a screenshot: the red YouTube logo
  at the top, so nothing is pressed when the app opens on a profile already). The keys go
  through `keys` when set, else adb.
- The supported features follow the configured roles, not the originals' state.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import voluptuous as vol

from homeassistant.components.media_player import (
    ATTR_INPUT_SOURCE_LIST,
    MediaPlayerEntityFeature as F,
    MediaPlayerState,
)
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from ..const import DOMAIN
from ..core import Feature, Request, register

_LOGGER = logging.getLogger(__name__)

KEY = "link"
ROLES = ("remote", "adb", "tv", "cast")
WAKE_POLL = 1.0  # s between two looks while waiting for the TV
WAKE_RESEND = 5.0  # s between two bursts of magic packets
KEY_RETRY = 8.0  # s between two power key presses while the TV does not come on
OFF_HOLD = 20.0  # s the wrapper shows "off" after turn_off while the originals catch up
READY_WAIT = 45.0  # s to wait for the Philips entity / adb after the TV came on, before a source is chosen
CAST_PLAYING = ("playing", "paused", "buffering")
DOWN_GRACE = 15.0  # s the remote/adb may be unavailable before the TV counts as off (the remote drops for 1-2 s)
POWER_DEBOUNCE = 10.0  # s after a power command in which the same one is not sent again: the remote's key is a
# toggle and the remote's state is 2-4 s late, so a second "off" would wake the TV it just put to sleep
REMOTE_PORT, ADB_PORT = 6466, 5555

YOUTUBE_PACKAGE = "com.google.android.youtube.tv"
HOME_PACKAGE = "com.google.android.tvlauncher"
HOME_APP = "Ana ekran"
APP_NAMES = {HOME_PACKAGE: HOME_APP, "org.droidtv.playtv": "Watch TV"}
# The "Who's watching?" screen: the red YouTube logo at the top centre on a dark screen. Pixels of
# a 1920x1080 screenshot (raw RGBA after a 16 byte header); `adb_command` runs this on the TV.
YOUTUBE_PROFILE_PROBE = (
    "screencap > /sdcard/gungors.raw; for p in '880 160' '100 100' '1800 100'; do set -- $p; "
    "dd if=/sdcard/gungors.raw bs=4 skip=$((4 + $2*1920 + $1)) count=1 2>/dev/null | od -An -tu1; done; "
    "rm /sdcard/gungors.raw"
)
YOUTUBE_PROFILE_WAIT = 30.0  # s to wait for the screen after the app started
YOUTUBE_PROFILE_POLL = 1.5  # s between two looks
YOUTUBE_KEY_GAP = 0.5  # s between two key presses

async def _tcp_open(host: str, port: int, timeout: float = 1.2) -> bool:
    """The TV's port answers (its state in Home Assistant lags by seconds)."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


_MAC = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_PLAYER = cv.entity_domain("media_player")


def _check_roles(conf: dict[str, Any]) -> dict[str, Any]:
    if not any(conf.get(role) for role in ("remote", "adb", "tv")):
        raise vol.Invalid("link needs at least one of remote, adb, tv")
    return conf


# role order of every command: the first available role that can do it
ROUTES: dict[str, tuple[str, ...]] = {
    "volume_step": ("remote", "tv", "adb"),
    "mute": ("remote", "cast", "adb"),
    "volume": ("cast",),
    "transport": ("remote", "adb"),  # `cast` first while it plays
    "next": ("remote", "cast"),
    "play_media": ("cast", "remote"),
}


@register("media_player")
class MediaPlayerLink(Feature):
    feature_name = KEY
    schema = vol.All(
        {
            **{vol.Optional(role): _PLAYER for role in ROLES},
            vol.Optional("keys"): cv.entity_domain("remote"),
            vol.Optional("wake"): vol.All(cv.string, vol.Match(_MAC)),
            # the TV's IP: a sleeping Wi-Fi TV does not wake on a broadcast packet, one sent to it does
            vol.Optional("wake_address"): cv.string,
            # a list of names (started by name) or a mapping name -> package
            vol.Optional("apps", default=dict): vol.All(
                vol.Any(
                    vol.All(cv.ensure_list, [cv.string], lambda names: {n: n for n in names}),
                    {cv.string: cv.string},
                ),
            ),
            # the package of the app in front; the adb entity reports the launcher whatever runs
            vol.Optional("foreground"): cv.entity_domain("sensor"),
            vol.Optional("wake_timeout", default=60): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=300)
            ),
        },
        _check_roles,
    )
    last = True

    @classmethod
    def gw_claims(cls, conf: Any) -> set[str]:
        return {conf[role] for role in (*ROLES, "keys") if conf.get(role)}

    _link_app: str | None = None
    _link_wanted: tuple[bool, float] | None = None
    _link_tv_sources: list[str] = []
    _link_bg_tasks: set | None = None
    _link_gone_at: float | None = None  # since when remote and adb are both unavailable
    _link_was_on = False
    _link_last_power: dict[bool, float] = {}
    _link_off_sent_at: float | None = None
    _link_seen_app: tuple[str, float] | None = None

    # --- originals -------------------------------------------------------------

    def _link_entity(self, role: str) -> str | None:
        return (self.gw_conf(KEY) or {}).get(role)

    def _link_state(self, role: str):
        entity_id = self._link_entity(role)
        return self.hass.states.get(entity_id) if entity_id else None

    def _link_up(self, role: str):
        """The role's state when it can be commanded, else None."""
        state = self._link_state(role)
        return state if state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN) else None

    def _link_first(self, roles: tuple[str, ...]) -> str | None:
        return next((role for role in roles if self._link_up(role) is not None), None)

    def _link_raw_on(self) -> bool | None:
        """What the originals say now: True/False, None when remote and adb are both unavailable."""
        conf = self.gw_conf(KEY) or {}
        if conf.get("remote") or conf.get("adb"):
            for role in ("remote", "adb"):
                state = self._link_up(role)
                if state is not None:
                    return state.state not in (STATE_OFF, "standby")
            return None
        tv = self._link_up("tv")
        return tv is not None and tv.state == STATE_ON

    def _link_is_on(self) -> bool:
        """The TV is on: the remote says so (2 s after it is), else adb, else the Philips entity. The
        remote drops for a second or two while the TV is on: gone for less than DOWN_GRACE is still on."""
        raw = self._link_raw_on()
        if raw is not None:
            self._link_gone_at = None
            self._link_was_on = raw
            return raw
        if self._link_gone_at is None:
            self._link_gone_at = time.monotonic()
            if self._link_was_on and self.hass is not None:
                self.async_on_remove(async_call_later(self.hass, DOWN_GRACE + 0.1, self._link_wanted_over))
        return self._link_was_on and time.monotonic() - self._link_gone_at < DOWN_GRACE

    async def _link_network(self) -> bool:
        """The TV is on the network: its remote or adb port answers (else, without an address, the states say)."""
        address = (self.gw_conf(KEY) or {}).get("wake_address")
        if address:
            return await _tcp_open(address, REMOTE_PORT) or await _tcp_open(address, ADB_PORT)
        return self._link_first(("remote", "adb")) is not None

    # --- features ----------------------------------------------------------------

    @property
    def supported_features(self) -> F:
        conf = self.gw_conf(KEY) or {}
        have = {role for role in ROLES if conf.get(role)}
        features = F(0)
        if conf.get("wake") or have & {"remote", "adb"}:
            features |= F.TURN_ON
        if have & {"remote", "adb"}:
            features |= F.TURN_OFF
        if have & {"remote", "tv", "adb"}:
            features |= F.VOLUME_STEP
        if "tv" in have or (conf.get("apps") and "adb" in have):
            features |= F.SELECT_SOURCE
        if have & {"remote", "cast"}:
            features |= F.VOLUME_MUTE | F.NEXT_TRACK | F.PREVIOUS_TRACK
        if "adb" in have:
            features |= F.VOLUME_MUTE
        if "cast" in have:
            features |= F.VOLUME_SET
        if have & {"remote", "adb", "cast"}:
            features |= F.PLAY | F.PAUSE | F.STOP
        if have & {"cast", "remote"}:
            features |= F.PLAY_MEDIA
        return features

    # --- mirror ------------------------------------------------------------------

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        conf = self.gw_conf(KEY) or {}
        entities = [conf[role] for role in ROLES if conf.get(role)]
        if conf.get("foreground"):
            entities.append(conf["foreground"])
        self.async_on_remove(async_track_state_change_event(self.hass, entities, self._link_changed))
        self._link_refresh()

    @callback
    def _link_changed(self, event: Event) -> None:
        self._link_refresh()
        self.async_write_ha_state()

    def gw_restore(self, last: State | None, extra: dict[str, Any]) -> None:
        super().gw_restore(last, extra)
        if last is not None:
            apps = (self.gw_conf(KEY) or {}).get("apps", {})
            self._link_tv_sources = [s for s in last.attributes.get("source_list") or [] if s not in apps]

    def _link_refresh(self) -> None:
        conf = self.gw_conf(KEY) or {}
        cast = self._link_up("cast")
        cast_state = cast.state if cast is not None and cast.state in CAST_PLAYING else None
        if not self._link_is_on():
            self._attr_state = MediaPlayerState.OFF
        elif cast_state:
            self._attr_state = MediaPlayerState(cast_state)
        else:
            adb = self._link_up("adb")
            local = adb.state if adb is not None and adb.state in ("playing", "paused", "idle", "buffering") else None
            self._attr_state = MediaPlayerState(local) if local else MediaPlayerState.ON

        # A power command just given: show what was asked until the TV agrees (or the time is up).
        if self._link_wanted is not None:
            want_on, until = self._link_wanted
            if (self._attr_state != MediaPlayerState.OFF) == want_on or time.monotonic() > until:
                self._link_wanted = None
            else:
                self._attr_state = MediaPlayerState.ON if want_on else MediaPlayerState.OFF

        tv = self._link_up("tv")
        adb = self._link_up("adb")
        on = self._attr_state != MediaPlayerState.OFF
        tv_sources = list(tv.attributes.get(ATTR_INPUT_SOURCE_LIST) or []) if tv is not None else []
        if tv_sources:
            self._link_tv_sources = tv_sources  # kept for while the TV is off: the Philips entity lists none then
        tv_sources = tv_sources or self._link_tv_sources
        self._attr_source_list = [*tv_sources, *[a for a in conf.get("apps", []) if a not in tv_sources]] or None

        # The app in front: from the foreground sensor when there is one (the adb entity says "Android TV
        # Launcher" whatever runs), else what the adb entity reports. A named app is the source; with
        # none the TV's own input (HDMI, Watch TV) is.
        app = None
        trusted = False  # the app comes from the foreground sensor
        sensor = self.hass.states.get(conf["foreground"]) if conf.get("foreground") else None
        if sensor is not None and sensor.state not in (STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN, "unknown"):
            names = {package: name for name, package in conf.get("apps", {}).items()}
            app = names.get(sensor.state) or APP_NAMES.get(sensor.state) or sensor.state
            trusted = True
            self._link_seen_app = (app, time.monotonic())
        elif conf.get("foreground") and self._link_seen_app is not None and on:
            # The sensor reads the app over adb and gives "unknown" when that times out: the app is the one seen
            # last (for a minute), not whatever the adb entity reports (the launcher).
            app, seen_at = self._link_seen_app
            trusted = time.monotonic() - seen_at < 60.0
            app = app if trusted else None
        elif adb is not None and not conf.get("foreground"):
            app = adb.attributes.get("source") or adb.attributes.get("app_name")
        self._link_app = app if on else None
        tv_source = tv.attributes.get("source") if tv is not None and on else None
        shown = self._link_app if trusted and app != HOME_APP else None
        self._attr_source = (shown or tv_source or self._link_app) if on else None

        self._attr_volume_level = None
        self._attr_is_volume_muted = None
        if on:
            for role in ("cast", "remote", "tv", "adb"):
                state = self._link_up(role)
                if state is None:
                    continue
                if self._attr_volume_level is None:
                    self._attr_volume_level = state.attributes.get("volume_level")
                if self._attr_is_volume_muted is None:
                    self._attr_is_volume_muted = state.attributes.get("is_volume_muted")
        playing = cast if cast_state else None
        for attr, key in (
            ("_attr_media_title", "media_title"),
            ("_attr_media_artist", "media_artist"),
            ("_attr_media_album_name", "media_album_name"),
            ("_attr_media_content_type", "media_content_type"),
        ):
            setattr(self, attr, playing.attributes.get(key) if playing is not None else None)

    @property
    def available(self) -> bool:
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(super().extra_state_attributes or {})
        if self._link_app:
            attrs["app"] = self._link_app
        return attrs

    # --- commands ----------------------------------------------------------------

    async def gw_apply(self, request: Request) -> None:
        if request.from_device:
            await super().gw_apply(request)
            return
        # Not passed on to the base on purpose: the wrapper changes when the
        # originals report, not when it is commanded.
        data = request.data
        if "power" in data:
            await self._link_power(bool(data["power"]))
        if "volume_step" in data:
            service = "volume_up" if data["volume_step"] > 0 else "volume_down"
            await self._link_call("volume_step", "media_player", service)
        if "mute" in data:
            await self._link_call("mute", "media_player", "volume_mute", is_volume_muted=data["mute"])
        if "volume" in data:
            await self._link_call("volume", "media_player", "volume_set", volume_level=data["volume"])
        if "source" in data:
            await self._link_source(data["source"], data.get("user_id"))
        if "transport" in data:
            await self._link_transport(data["transport"])
        if "play_media" in data:
            media = data["play_media"]
            await self._link_call(
                "play_media", "media_player", "play_media",
                media_content_type=media["type"], media_content_id=media["id"],
                **({"extra": media["extra"]} if media.get("extra") else {}),
            )

    async def _link_call(self, route: str, domain: str, service: str, roles: tuple[str, ...] | None = None,
                         **data: Any) -> None:
        """Send a service to the first available role of the route."""
        role = self._link_first(roles or ROUTES[route])
        if role is None:
            raise HomeAssistantError(f"{self.gw_wrapper}: no available player for {service}")
        await self.hass.services.async_call(
            domain, service, {"entity_id": self._link_entity(role), **data}, blocking=True
        )

    async def _link_adb(self, command: str) -> str:
        response = await self.hass.services.async_call(
            "androidtv", "adb_command",
            {"entity_id": self._link_entity("adb"), "command": command},
            blocking=True, return_response=True,
        )
        return str((response or {}).get(self._link_entity("adb"), {}).get("adb_response") or "")

    async def _link_transport(self, action: str) -> None:
        cast = self._link_up("cast")
        playing = cast is not None and cast.state in CAST_PLAYING
        if action in ("next", "previous"):
            await self._link_call(
                "next", "media_player", f"media_{action}_track",
                roles=("cast",) if playing else ROUTES["next"],
            )
            return
        # While Spotify (cast) plays, it is the one to pause: a key to the TV would hit the app on top.
        roles = ("cast", *ROUTES["transport"]) if playing else ROUTES["transport"]
        await self._link_call("transport", "media_player", f"media_{action}", roles=roles)

    # --- background work ---------------------------------------------------------

    def _link_bg(self, coro, what: str) -> None:
        """Run a slow step in the background: the service call returns at once; a failure is reported."""
        if self._link_bg_tasks is None:
            self._link_bg_tasks = set()

        async def run() -> None:
            try:
                await coro
            except HomeAssistantError as err:
                _LOGGER.warning("%s: %s failed: %s", self.gw_wrapper, what, err)
                await self.hass.services.async_call(
                    "persistent_notification", "create",
                    {"title": f"TV: {what}", "message": str(err), "notification_id": f"gungors_tv_{self.gw_wrapper}"},
                )
            finally:
                self._link_wanted = None
                self._link_refresh()
                self.async_write_ha_state()

        task = self.hass.async_create_background_task(run(), f"gungors tv {what}")
        self._link_bg_tasks.add(task)
        task.add_done_callback(self._link_bg_tasks.discard)

    def _link_cancel_bg(self) -> None:
        for task in list(self._link_bg_tasks or ()):
            task.cancel()

    @callback
    def _link_show_wanted(self, on: bool, seconds: float) -> None:
        """Show the asked state at once; it ends when the TV agrees or the time is up."""
        self._link_wanted = (on, time.monotonic() + seconds)
        self._link_refresh()
        self.async_write_ha_state()
        self.async_on_remove(async_call_later(self.hass, seconds + 1, self._link_wanted_over))

    @callback
    def _link_wanted_over(self, _now: Any = None) -> None:
        if self._link_wanted is not None and time.monotonic() >= self._link_wanted[1]:
            self._link_wanted = None
        self._link_refresh()
        self.async_write_ha_state()

    def _link_budget(self) -> float:
        return float((self.gw_conf(KEY) or {}).get("wake_timeout", 60)) + 3 * KEY_RETRY

    # --- power ---------------------------------------------------------------------

    def _link_debounced(self, on: bool) -> bool:
        """The same power command was sent a moment ago (the originals have not caught up yet)."""
        last = self._link_last_power.get(on)
        return last is not None and time.monotonic() - last < POWER_DEBOUNCE

    async def _link_power(self, on: bool) -> None:
        if self._link_debounced(on):
            return
        self._link_last_power = {**self._link_last_power, on: time.monotonic(), not on: None}
        if not on:
            self._link_cancel_bg()  # a turn on that is still running ends
            remote = self._link_up("remote")
            adb = self._link_up("adb")
            if remote is not None and remote.state == STATE_ON:
                command = ("media_player", "turn_off", {"entity_id": self._link_entity("remote")})
            elif adb is not None and adb.state not in (STATE_OFF, "standby"):
                command = ("androidtv", "adb_command", {"entity_id": self._link_entity("adb"), "command": "input keyevent KEYCODE_SLEEP"})
            else:
                self._link_wanted = None  # off already (or off the network): nothing to send
                self._link_refresh()
                self.async_write_ha_state()
                return
            self._link_show_wanted(False, OFF_HOLD)
            self._link_off_sent_at = time.monotonic()
            try:
                await self.hass.services.async_call(*command, blocking=True)
            except HomeAssistantError:
                self._link_wanted = None
                self._link_refresh()
                self.async_write_ha_state()
                raise
            return
        if self._link_is_on() and not self._link_off_recent():
            return
        self._link_show_wanted(True, self._link_budget())
        self._link_bg(self._link_power_flow(), "turn on")

    def _link_off_recent(self) -> bool:
        """An off was sent a moment ago: the remote may still say on (its state is 2-4 s late)."""
        return self._link_off_sent_at is not None and time.monotonic() - self._link_off_sent_at < 12.0

    async def _link_key_on(self) -> None:
        """One power-on key: the remote's turn_on, else adb's explicit wake-up key."""
        if self._link_up("remote") is not None:
            await self.hass.services.async_call(
                "media_player", "turn_on", {"entity_id": self._link_entity("remote")}, blocking=True
            )
        elif self._link_up("adb") is not None:
            await self._link_adb("input keyevent KEYCODE_WAKEUP")

    async def _link_power_flow(self) -> None:
        """Turn the TV on. On the network (standby, the first ~20 s): the key. Off the network: magic
        packets until it is, then the key; the key is repeated while the TV does not come on."""
        conf = self.gw_conf(KEY) or {}
        mac = conf.get("wake")
        timeout = float(conf["wake_timeout"])
        loop = asyncio.get_running_loop()
        start = loop.time()
        last_key = last_wake = -1e9
        # Asked on right after an off: first let the TV really go off (the remote still says on for a few
        # seconds), else the key would find a TV that is "on" and the press would be lost.
        while self._link_off_recent() and self._link_is_on() and loop.time() - start < 10.0:
            await asyncio.sleep(WAKE_POLL)
        self._link_off_sent_at = None
        start = loop.time()
        while loop.time() - start < timeout + 3 * KEY_RETRY:
            now = loop.time() - start
            if self._link_is_on():
                return
            if await self._link_network():
                if now - last_key >= KEY_RETRY:
                    last_key = now
                    await self._link_key_on()
            elif mac and now < timeout and now - last_wake >= WAKE_RESEND:
                last_wake = now
                await self._link_magic(mac, conf.get("wake_address"))
            await asyncio.sleep(WAKE_POLL)
        if self._link_is_on():
            return
        raise HomeAssistantError(
            f"{self.gw_wrapper}: the TV did not turn on"
            + (" (Wake-on-LAN sent, no answer)" if mac and not await self._link_network() else "")
        )

    async def _link_magic(self, mac: str, address: str | None) -> None:
        """Magic packets: straight to the TV's address (what wakes a Wi-Fi TV), and broadcast."""
        targets = ([{"broadcast_address": address}] if address else []) + [{}]
        for target in targets:
            try:
                await self.hass.services.async_call(
                    "wake_on_lan", "send_magic_packet", {"mac": mac, **target}, blocking=True
                )
            except HomeAssistantError as err:
                _LOGGER.warning("%s: Wake-on-LAN failed: %s", self.gw_wrapper, err)

    # --- sources -----------------------------------------------------------------

    async def _link_wait(self, ready, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        start = loop.time()
        while loop.time() - start < timeout:
            if ready():
                return True
            await asyncio.sleep(WAKE_POLL)
        return bool(ready())

    def _link_tv_ready(self) -> bool:
        tv = self._link_up("tv")
        return tv is not None and tv.state == STATE_ON

    def _link_ready_for(self, source: str) -> bool:
        """The original that takes this source is ready: the TV is on and the Philips entity says so (a
        HDMI / Watch TV input) or adb answers (an app)."""
        if not self._link_is_on():
            return False
        return self._link_tv_ready() if source in self._link_tv_sources else self._link_up("adb") is not None

    async def _link_source(self, source: str, user_id: str | None = None) -> None:
        apps = (self.gw_conf(KEY) or {}).get("apps", {})
        if source not in self._link_tv_sources and source not in apps:
            raise HomeAssistantError(f"{self.gw_wrapper}: unknown source {source!r}")
        if self._link_ready_for(source):
            await self._link_source_now(source, user_id)
            return
        # Not yet: the TV is off, or just came on and the original is not ready. The call returns at once.
        if not self._link_is_on():
            self._link_show_wanted(True, self._link_budget() + READY_WAIT)
        self._link_bg(self._link_source_when_ready(source, user_id), "turn on and choose a source")

    async def _link_source_when_ready(self, source: str, user_id: str | None) -> None:
        if not self._link_is_on():
            await self._link_power_flow()
        if not await self._link_wait(lambda: self._link_ready_for(source), READY_WAIT):
            raise HomeAssistantError(f"{self.gw_wrapper}: {source} is not ready on the TV")
        await self._link_source_now(source, user_id)

    async def _link_source_now(self, source: str, user_id: str | None = None) -> None:
        apps: dict[str, str] = (self.gw_conf(KEY) or {}).get("apps", {})
        if source in apps:
            package = apps[source]
            await self._link_call("source", "media_player", "select_source", roles=("adb",), source=package)
            if package == YOUTUBE_PACKAGE:
                self._link_start_profile(user_id)
        else:
            await self._link_call("source", "media_player", "select_source", roles=("tv",), source=source)

    # --- YouTube profile ("Who's watching?")

    def _link_profile_for(self, user_id: str | None) -> int | None:
        """The profile number (1 = first on the screen) of the caller, else the default, else None.

        The options hold the profiles as a list in the screen's order:
        [{"name", "person" (entity id), "default"}, ...]."""
        entries = self.hass.config_entries.async_entries(DOMAIN)
        youtube = ((entries[0].options.get("tv") or {}).get("youtube") or {}) if entries else {}
        profiles = youtube.get("profiles") or []
        if user_id:
            for number, row in enumerate(profiles, start=1):
                state = self.hass.states.get(row.get("person") or "")
                if state is not None and state.attributes.get("user_id") == user_id:
                    return number
        return next((n for n, row in enumerate(profiles, start=1) if row.get("default")), None)

    def _link_start_profile(self, user_id: str | None) -> None:
        position = self._link_profile_for(user_id)
        if position is None or self._link_up("adb") is None:
            return
        task = getattr(self, "_link_profile_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._link_profile_task = self.hass.async_create_background_task(
            self._link_pick_profile(position), f"gungors youtube profile {self.entity_id}"
        )

    async def _link_on_profile_screen(self) -> bool:
        """True while the screen is "Who's watching?": red logo at the top, dark corners."""
        rows = [
            [int(v) for v in line.split()]
            for line in (await self._link_adb(YOUTUBE_PROFILE_PROBE)).splitlines()
            if line.strip()
        ]
        if len(rows) != 3 or any(len(r) != 4 for r in rows):
            return False
        (r, g, b, _), *corners = rows
        return r > 180 and g < 80 and b < 80 and all(max(c[:3]) < 60 for c in corners)

    async def _link_press(self, key: str) -> None:
        """A D-pad key: through the remote entity when `keys` is set, else adb."""
        keys = self._link_entity("keys") if (self.gw_conf(KEY) or {}).get("keys") else None
        if keys and self.hass.states.get(keys) is not None and self.hass.states.get(keys).state != STATE_UNAVAILABLE:
            command = {"RIGHT": "DPAD_RIGHT", "ENTER": "DPAD_CENTER"}[key]
            await self.hass.services.async_call(
                "remote", "send_command", {"entity_id": keys, "command": command}, blocking=True
            )
        else:
            await self._link_adb(f"input keyevent {'KEYCODE_DPAD_RIGHT' if key == 'RIGHT' else 'KEYCODE_ENTER'}")

    async def _link_pick_profile(self, position: int) -> None:
        """Wait for the profile screen after the app started, then press right (n-1) times and enter."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            while loop.time() - start < YOUTUBE_PROFILE_WAIT:
                await asyncio.sleep(YOUTUBE_PROFILE_POLL)
                if await self._link_on_profile_screen():
                    for _ in range(position - 1):
                        await self._link_press("RIGHT")
                        await asyncio.sleep(YOUTUBE_KEY_GAP)
                    await self._link_press("ENTER")
                    return
            _LOGGER.debug("%s: no YouTube profile screen after %s s", self.gw_wrapper, YOUTUBE_PROFILE_WAIT)
        except asyncio.CancelledError:
            raise
        except HomeAssistantError as err:
            _LOGGER.warning("%s: YouTube profile not picked: %s", self.gw_wrapper, err)
