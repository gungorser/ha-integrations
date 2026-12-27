"""`link` for media players: one TV wrapper over the TV's real entities.

A TV is reached through several integrations, each good at something else. `link` names
them by role; every role is optional, but at least one of `tv`, `remote`, `adb` is needed::

    link:
      tv: media_player.phys_salon_philips      # state, source (HDMI), volume steps, turn off
      remote: media_player.phys_salon_remote   # power, mute, transport keys, next/previous
      adb: media_player.phys_salon_adb         # apps, power
      cast: media_player.phys_salon_spotify    # Spotify / media URLs, volume level, now playing
      wake: "AA:BB:CC:DD:EE:FF"                # MAC for Wake-on-LAN
      apps:                                    # apps `adb` can start (source list): name -> package
        Netflix: com.netflix.ninja
        YouTube: com.google.android.youtube.tv
      wake_timeout: 60                         # s to wait for the TV after Wake-on-LAN

- The wrapper keeps no state of its own. Its state is the TV's: `off` when the first
  available role of `tv`, `adb`, `remote` says off, or when none of them is available
  (the Android entities are `unavailable` while the TV is off). On, it shows what the
  `cast` entity plays, else what `adb`/`remote` report, else plain `on`.
- Commands go to the first available role that can do them (see ROUTES); the wrapper
  never turns `unavailable`.
- `turn_on`: with `wake` a Wake-on-LAN magic packet is sent (repeated while waiting) and
  the wrapper waits up to `wake_timeout` s for the TV; then `remote`, then `adb`
  `turn_on` as a last try. Without `wake` those two are used directly. A TV that does not
  come on makes the service call fail with the reason.
- YouTube asks "Who's watching?" at every start. When the source is the YouTube app and
  the TV's options (Configure > TV: YouTube profiles) say which profile the caller is, the
  profile is picked with the D-pad once the screen shows: the HA user of the call (a
  dashboard click) is matched to a `person`, which is matched to a profile number; with no
  known user the default profile is used, with none set nothing is pressed. The screen is
  recognised from a screenshot (the red YouTube logo at the top), so nothing is pressed
  when the app opens on a profile already.
- The supported features follow the configured roles, not the originals' state: the
  Android originals report no features while they are `unavailable`.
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
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.core import State
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from ..const import DOMAIN

from ..core import Feature, Request, register

_LOGGER = logging.getLogger(__name__)

KEY = "link"
ROLES = ("tv", "remote", "adb", "cast")
WAKE_POLL = 1.0  # s between checks while waiting for the TV
WAKE_RESEND = 5.0  # s between two bursts of magic packets while waiting for the TV's network
POWER_KEY_WAIT = 20.0  # s to wait for the TV after a power key through remote/adb
UP_WAIT = 25.0  # s to wait for remote/adb to connect after the TV came on (before an app is started)
OFF_HOLD = 30.0  # s the wrapper shows "off" after turn_off while the originals catch up
POWER_ROLES = ("tv", "adb", "remote")  # the roles whose state is the TV's own
CAST_PLAYING = ("playing", "paused", "buffering")

YOUTUBE_PACKAGE = "com.google.android.youtube.tv"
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

_MAC = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_PLAYER = cv.entity_domain("media_player")


def _check_roles(conf: dict[str, Any]) -> dict[str, Any]:
    if not any(conf.get(role) for role in ("tv", "remote", "adb")):
        raise vol.Invalid("link needs at least one of tv, remote, adb")
    return conf


# role order of every command: the first available role that can do it
ROUTES: dict[str, tuple[str, ...]] = {
    "turn_off": ("tv", "remote", "adb"),
    "volume_step": ("tv", "remote", "adb"),
    "mute": ("remote", "cast", "adb"),
    "volume": ("cast",),
    "transport": ("remote", "adb"),  # after `cast`, while that plays
    "next": ("remote", "cast"),
    "play_media": ("cast", "remote"),
}


@register("media_player")
class MediaPlayerLink(Feature):
    feature_name = KEY
    schema = vol.All(
        {
            **{vol.Optional(role): _PLAYER for role in ROLES},
            vol.Optional("wake"): vol.All(cv.string, vol.Match(_MAC)),
            # the TV's IP: the magic packet is sent to it directly (a sleeping Wi-Fi TV does not wake
            # on a broadcast), besides the broadcast one
            vol.Optional("wake_address"): cv.string,
            # a list of names (started by name) or a mapping name -> package
            vol.Optional("apps", default=dict): vol.All(
                vol.Any(
                    vol.All(cv.ensure_list, [cv.string], lambda names: {n: n for n in names}),
                    {cv.string: cv.string},
                ),
            ),
            vol.Optional("wake_timeout", default=60): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=300)
            ),
        },
        _check_roles,
    )
    last = True

    @classmethod
    def gw_claims(cls, conf: Any) -> set[str]:
        return {conf[role] for role in ROLES if conf.get(role)}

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

    def _link_is_on(self) -> bool:
        role = self._link_first(POWER_ROLES)
        return role is not None and self._link_up(role).state not in (STATE_OFF, "standby")

    # --- features ----------------------------------------------------------------

    @property
    def supported_features(self) -> F:
        conf = self.gw_conf(KEY) or {}
        have = {role for role in ROLES if conf.get(role)}
        features = F(0)
        if conf.get("wake") or have & {"remote", "adb"}:
            features |= F.TURN_ON
        if have & {"tv", "remote", "adb"}:
            features |= F.TURN_OFF | F.VOLUME_STEP
        if "tv" in have or (conf.get("apps") and have & {"adb", "remote"}):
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
        entities = [self._link_entity(role) for role in ROLES if self._link_entity(role)]
        self.async_on_remove(async_track_state_change_event(self.hass, entities, self._link_changed))
        self._link_refresh()

    @callback
    def _link_changed(self, event: Event) -> None:
        self._link_refresh()
        self.async_write_ha_state()

    def _link_refresh(self) -> None:
        conf = self.gw_conf(KEY) or {}
        cast = self._link_up("cast")
        cast_state = cast.state if cast is not None and cast.state in CAST_PLAYING else None
        if not self._link_is_on():
            self._attr_state = MediaPlayerState.OFF
        elif cast_state:
            self._attr_state = MediaPlayerState(cast_state)
        else:
            local = next(
                (
                    s.state
                    for s in (self._link_up("adb"), self._link_up("remote"))
                    if s is not None and s.state in ("playing", "paused", "idle", "buffering")
                ),
                None,
            )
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
        # The TV's own source wins; with none the app `adb` sees.
        app = (adb.attributes.get("source") or adb.attributes.get("app_name")) if adb is not None else None
        self._link_app = app if on else None
        tv_source = tv.attributes.get("source") if tv is not None and on else None
        self._attr_source = (tv_source or self._link_app) if on else None

        self._attr_volume_level = None
        self._attr_is_volume_muted = None
        if on:
            for role in ("cast", "tv", "remote", "adb"):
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

    _link_app: str | None = None
    _link_wanted: tuple[bool, float] | None = None
    _link_tv_sources: list[str] = []
    _link_bg_tasks: set | None = None

    def gw_restore(self, last: State | None, extra: dict[str, Any]) -> None:
        super().gw_restore(last, extra)
        if last is not None:
            apps = (self.gw_conf(KEY) or {}).get("apps", {})
            self._link_tv_sources = [s for s in last.attributes.get("source_list") or [] if s not in apps]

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

    async def _link_transport(self, action: str) -> None:
        cast = self._link_up("cast")
        if action in ("next", "previous"):
            await self._link_call(
                "next", "media_player", f"media_{action}_track",
                roles=("cast",) if cast is not None and cast.state in CAST_PLAYING else ROUTES["next"],
            )
            return
        # While Spotify (cast) plays, it is the one to pause: a key to the TV would hit the app on top.
        roles = ("cast", *ROUTES["transport"]) if cast is not None and cast.state in CAST_PLAYING else ROUTES["transport"]
        await self._link_call("transport", "media_player", f"media_{action}", roles=roles)

    async def _link_source(self, source: str, user_id: str | None = None) -> None:
        conf = self.gw_conf(KEY) or {}
        if source not in self._link_tv_sources and source not in conf.get("apps", {}):
            tv = self._link_up("tv")
            if tv is None or source not in (tv.attributes.get(ATTR_INPUT_SOURCE_LIST) or []):
                raise HomeAssistantError(f"{self.gw_wrapper}: unknown source {source!r}")
        if self._link_is_on():
            await self._link_source_now(source, user_id)
            return
        # Off: the TV is turned on first, then the source is chosen; the call returns at once.
        self._link_show_wanted(True, self._link_power_budget())
        self._link_bg(self._link_power_then(source, user_id), "turn on and choose a source")

    async def _link_power_then(self, source: str, user_id: str | None) -> None:
        await self._link_power_flow()
        await self._link_source_now(source, user_id)

    async def _link_source_now(self, source: str, user_id: str | None = None) -> None:
        conf = self.gw_conf(KEY) or {}
        apps: dict[str, str] = conf.get("apps", {})
        if source in apps:
            package = apps[source]
            await self._link_wait_up(("adb", "remote"), UP_WAIT)  # they reconnect a moment after the TV came on
            if self._link_up("adb") is not None:
                await self._link_call("source", "media_player", "select_source", roles=("adb",), source=package)
            else:
                await self._link_call(
                    "source", "media_player", "play_media", roles=("remote",),
                    media_content_type="app", media_content_id=package,
                )
            if package == YOUTUBE_PACKAGE:
                self._link_start_profile(user_id)
        else:
            await self._link_call("source", "media_player", "select_source", roles=("tv",), source=source)

    async def _link_wait_up(self, roles: tuple[str, ...], timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        start = loop.time()
        while loop.time() - start < timeout:
            if self._link_first(roles) is not None:
                return True
            await asyncio.sleep(WAKE_POLL)
        return self._link_first(roles) is not None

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

    async def _link_adb(self, command: str) -> str:
        response = await self.hass.services.async_call(
            "androidtv", "adb_command",
            {"entity_id": self._link_entity("adb"), "command": command},
            blocking=True, return_response=True,
        )
        return str((response or {}).get(self._link_entity("adb"), {}).get("adb_response") or "")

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

    async def _link_pick_profile(self, position: int) -> None:
        """Wait for the profile screen after the app started, then press right (n-1) times and enter."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            while loop.time() - start < YOUTUBE_PROFILE_WAIT:
                await asyncio.sleep(YOUTUBE_PROFILE_POLL)
                if await self._link_on_profile_screen():
                    for _ in range(position - 1):
                        await self._link_adb("input keyevent KEYCODE_DPAD_RIGHT")
                        await asyncio.sleep(YOUTUBE_KEY_GAP)
                    await self._link_adb("input keyevent KEYCODE_ENTER")
                    return
            _LOGGER.debug("%s: no YouTube profile screen after %s s", self.gw_wrapper, YOUTUBE_PROFILE_WAIT)
        except asyncio.CancelledError:
            raise
        except HomeAssistantError as err:
            _LOGGER.warning("%s: YouTube profile not picked: %s", self.gw_wrapper, err)

    # --- power ---------------------------------------------------------------------

    def _link_power_budget(self) -> float:
        return float((self.gw_conf(KEY) or {}).get("wake_timeout", 60)) + POWER_KEY_WAIT + 10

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

    async def _link_power(self, on: bool) -> None:
        if not on:
            self._link_show_wanted(False, OFF_HOLD)
            try:
                await self._link_call("turn_off", "media_player", "turn_off")
            except HomeAssistantError:
                self._link_wanted = None
                self._link_refresh()
                self.async_write_ha_state()
                raise
            return
        if self._link_is_on():
            return
        self._link_show_wanted(True, self._link_power_budget())
        self._link_bg(self._link_power_flow(), "turn on")

    async def _link_power_key(self, wait: float) -> bool:
        """The power key through `remote`, else `adb`, when one answers; True when the TV came on."""
        for role in ("remote", "adb"):
            if self._link_up(role) is None:
                continue
            await self.hass.services.async_call(
                "media_player", "turn_on", {"entity_id": self._link_entity(role)}, blocking=True
            )
            if await self._link_wait_on(wait):
                return True
        return False

    async def _link_power_flow(self) -> None:
        """Turn the TV on: the power key when remote/adb answer (the TV is only in standby), else
        wake its network with magic packets first. A TV off for a minute or two leaves the network."""
        if self._link_is_on():
            return
        conf = self.gw_conf(KEY) or {}
        if await self._link_power_key(POWER_KEY_WAIT):
            return
        mac = conf.get("wake")
        if mac:
            loop = asyncio.get_running_loop()
            start = loop.time()
            last_burst = -WAKE_RESEND
            pressed = -POWER_KEY_WAIT
            while loop.time() - start < float(conf["wake_timeout"]) + POWER_KEY_WAIT:
                now = loop.time() - start
                if self._link_is_on():
                    return
                if self._link_first(("remote", "adb")) is not None:
                    # the network is back: the packet only woke it, the power key turns the screen on
                    if now - pressed >= POWER_KEY_WAIT:
                        pressed = now
                        if await self._link_power_key(POWER_KEY_WAIT):
                            return
                elif now - last_burst >= WAKE_RESEND and now < float(conf["wake_timeout"]):
                    last_burst = now
                    await self._link_magic(mac, conf.get("wake_address"))
                await asyncio.sleep(WAKE_POLL)
            if self._link_is_on():
                return
        raise HomeAssistantError(
            f"{self.gw_wrapper}: the TV did not turn on"
            + (" (Wake-on-LAN sent, no answer)" if mac else " (no available entity can turn it on)")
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

    async def _link_wait_on(self, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        start = loop.time()
        while loop.time() - start < timeout:
            if self._link_is_on():
                return True
            await asyncio.sleep(WAKE_POLL)
        return self._link_is_on()
