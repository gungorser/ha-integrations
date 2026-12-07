"""`program`: presets from the default chain, limited by the active programs.

`- program` (first in the feature list); a thermostat may add
`- program: {preheat: {rate: 1.5, max: {hours: 3}}}` (see Preheat).

Presets (defaults.py): light `off`, `on`, `dim`, `night`, `warm`; climate `off`, `heat`;
cover `savecost`. Their values come from the config chain; the programs that are
active for the entity (calendar.program, rules.py) clamp them:

- Every scalar axis of every preset is brought into the programs' [min, max]
  (`min` lifts `off`, `max` lowers `on`); a colour goes to the nearest colour of
  the program's list. A light brightness `min` above 0 or a climate temperature
  `min` makes the device impossible to turn off: `off` is then on at that `min`
  (heating at it).
- `enforced_presets` keeps the domain at those presets (their clamped values).
- The entity keeps its selected preset (also over a restart). A preset request
  (a pushbutton, a rerun) selects it; turning on or off otherwise selects `on`
  (`heat`) or `off`; a UI change keeps the selection. Whenever the selected
  preset's values change (a default link or a program starts, ends, pauses, a
  suspension ends) and when gungors starts, the selected preset runs again once.
  It does not lock: afterwards only the limits hold.
- A light remembers its brightness and colour while off: `dim` changes only the
  brightness, `night` only the colour, of the remembered state.

The limits also judge every other request: a user's request (UI) is clamped and
the user gets a popup with "Yine de uygula" (`gungors.program_allow`), which
suspends the programs for this entity for one minute and applies the request as
given; an automation's request is clamped silently; the device changing by
itself (a wall switch) is brought back. A cover stop is ignored while the cover
is outside its position limits.

Sudo (lights only, from a pushbutton): turning the light on three times, off in
between (on, off, on, off, on), each step within 3 s, suspends the programs for
this light for one minute; it lights with the chain's own `on` preset. When a
suspension ends the selected preset runs again with the programs' values.
Suspensions are forgotten over a restart.

Preheat (climate): with `preheat: {rate: 1.5, max: {hours: 3}}` (°C per hour,
max 3 h when not given) the thermostat reaches the temperature `min` of a coming
program by its start: from (target - room temperature) / rate before the start
(at most `max`) that program's temperature limit applies as if it had started.
The window, once open, stays open until the start (also over a restart); it
closes early when the program is deleted or paused. Programs with
`climate: preheat: false` and timeless runs are not preheated for.

Attributes: `program` the active programs (summary, start, end, rules; a preheat
window shows `preheat: true`); `preset` the selected preset; `presets` their
values now; `program_suspended` the end of a suspension, only while one runs;
`preheat` / `preheat_last` (thermostats with preheat).
"""
from __future__ import annotations

import datetime
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.components.climate import HVACMode
from homeassistant.components.light import ColorMode
from homeassistant.core import Event, State, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import color as color_util, dt as dt_util

from ..const import DOMAIN
from ..core import SOURCE_REMOTE, Feature, Request, register
from ..classes import PREHEAT_EVENT, Instance as ClassInstance, Limit, Resolved
from ..defaults import NO_PROGRAM, async_get_defaults, presets_shown
from ..rules import (
    DOMAINS,
    NAMES,
    PRESET_ATTRS,
    TOLERANCE,
    Constraint,
    _color_text,
)
from .button import TAG as BUTTON_TAG

_LOGGER = logging.getLogger(__name__)

KEY = "program"
TAG = "program"
BASELINE_MODES = ("global", "calendar")
ATTR_PROGRAM = "program"
# Tag of the request the popup's "Yine de uygula" (gungors.program_allow) replays.
CONFIRM_TAG = "program_confirm"
# s after a correction before the same entity is corrected again.
COOLDOWN = 10.0
ECHO_GRACE = 15.0  # s: a device report this soon after our own request is its echo
# The same correction is sent at most this often in a row.
MAX_REPEATS = 3
# s a service call's context counts as the request's origin
CONTEXT_RECENT = 5.0
# s a suspension (sudo, "Yine de uygula") lasts.
SUSPEND = 60.0
# s the popup stays; its button works this long.
POPUP = 15.0
# Sudo: the button turns the light on, off, on, off, on, each step within SUDO_GAP s.
SUDO_PATTERN = (True, False, True, False, True)
SUDO_GAP = 3.0
# Preheat.
PREHEAT_CHECK = datetime.timedelta(minutes=1)
PREHEAT_REACHED = 0.05
PREHEAT_FOLLOW = datetime.timedelta(hours=2)
PREHEAT_SCHEMA = vol.Schema({
    vol.Required("rate"): vol.All(vol.Coerce(float), vol.Range(min=0.1)),
    vol.Optional("max", default=datetime.timedelta(hours=3)): cv.positive_time_period,
})
PREHEAT_ATTRS = ("temperature",)


# The attributes whose change the layer memory records.
_MEMORY_ATTRS = ("brightness", "hs_color", "rgb_color", "color_temp_kelvin", "color_mode",
                 "temperature", "hvac_mode")
_COLOR_MODES = {ColorMode.HS, ColorMode.XY, ColorMode.RGB, ColorMode.RGBW, ColorMode.RGBWW}
_COLOR_KEYS = (
    "hs_color", "xy_color", "rgb_color", "rgbw_color", "rgbww_color",
    "color_temp_kelvin", "color_temp", "color_name", "white", "effect",
)


def _merge(rule_sets: list[dict[str, Constraint]]) -> dict[str, Constraint]:
    """The combined constraint per attribute (the programs were checked not to conflict)."""
    merged: dict[str, Constraint] = {}
    for rules in rule_sets:
        for attr, constraint in rules.items():
            current = merged.get(attr)
            if current is None:
                merged[attr] = constraint
            elif current.options is not None and constraint.options is not None:
                common = tuple(o for o in current.options if o in constraint.options)
                merged[attr] = Constraint(options=common or current.options)
            elif current.eq is None and constraint.eq is None:
                lows = [v for v in (current.min, constraint.min) if v is not None]
                highs = [v for v in (current.max, constraint.max) if v is not None]
                merged[attr] = Constraint(
                    min=max(lows) if lows else None, max=min(highs) if highs else None
                )
    return merged


def _hs_distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    diff = abs(a[0] - b[0]) % 360
    return min(diff, 360 - diff) * min(a[1], b[1]) / 100 + abs(a[1] - b[1])


def _hs_close(wanted: tuple[float, float], current: tuple[float, float]) -> bool:
    hue, sat = wanted
    cur_hue, cur_sat = current
    if sat < 10:
        return cur_sat < 12
    diff = abs(hue - cur_hue) % 360
    return min(diff, 360 - diff) <= 8 and abs(sat - cur_sat) <= 12


def _nearest(options: tuple[Any, ...], hs: tuple[float, float] | None) -> Any:
    """The colour of `options` nearest to `hs` (by hue; white for an unsaturated one)."""
    if hs is None:
        return options[0]

    def score(rgb: tuple[int, int, int]) -> float:
        hue, sat = color_util.color_RGB_to_hs(*rgb)
        if sat < 10:
            return hs[1]  # white: as far as the colour is saturated
        if hs[1] < 12:
            return 180.0 + (100 - sat)  # a white wish: the palest colour
        diff = abs(hue - hs[0]) % 360
        return min(diff, 360 - diff)

    return min(options, key=score)


def _finite(constraint: Constraint, fallback: float | None) -> float | None:
    """A value inside the constraint, near `fallback` when given."""
    low, high = constraint.bounds()
    if fallback is not None:
        return constraint.clamp(fallback)
    if high != float("inf"):
        return high
    if low != float("-inf"):
        return low
    return None


def _floor(constraint: Constraint | None) -> float | None:
    """A limit's `min` when it is above 0 (the device can't be turned off), else None."""
    if constraint is None or constraint.min is None or constraint.min <= TOLERANCE:
        return None
    return float(constraint.min)


def _constraint_fields(constraint: Constraint) -> dict[str, Any]:
    return {
        "eq": constraint.eq, "min": constraint.min, "max": constraint.max,
        "options": [list(o) if isinstance(o, tuple) else o for o in constraint.options]
        if constraint.options is not None else None,
    }


def _restored(fields: dict[str, Any]) -> Constraint:
    options = fields.get("options")
    return Constraint(
        eq=fields.get("eq"), min=fields.get("min"), max=fields.get("max"),
        options=tuple(tuple(o) if isinstance(o, list) else o for o in options)
        if options is not None else None,
    )


_LABELS = {
    "brightness": ("parlaklık", "%"),
    "color_temp": ("renk sıcaklığı", " K"),
    "temperature": ("sıcaklık", "°"),
    "position": ("perde konumu", "%"),
}
_COLOR_NAMES = {
    "red": "kırmızı", "orange": "turuncu", "yellow": "sarı", "green": "yeşil", "cyan": "camgöbeği",
    "blue": "mavi", "purple": "mor", "pink": "pembe", "white": "beyaz",
}


def _describe(attr: str, constraint: Constraint) -> str:
    """A rule in Turkish, for a popup ("parlaklık en fazla %30")."""
    if attr in PRESET_ATTRS.values():
        return f"{', '.join(constraint.options or ())} preset'inde kalmalı"
    if attr == "on":
        return f"ışık {'açık' if constraint.eq else 'kapalı'} kalmalı"
    if attr == "hvac_mode":
        return f"ısıtma {'açık' if constraint.eq == 'heat' else 'kapalı'} kalmalı"
    if attr == "color":
        names = [_color_text(o) for o in constraint.options or ()]
        shown = [_COLOR_NAMES.get(n, str(n)) if isinstance(n, str) else "özel" for n in names]
        return f"ışık rengi {'/'.join(shown)} olmalı"
    label, unit = _LABELS.get(attr, (NAMES.get(attr, attr), ""))

    def num(value: float) -> str:
        text = f"{value:g}"
        return f"%{text}" if unit == "%" else f"{text}{unit}"

    if constraint.min is not None and constraint.min == constraint.max:
        return f"{label} {num(constraint.min)} olmalı"
    if constraint.min is not None and constraint.max is not None:
        return f"{label} {num(constraint.min)} ile {num(constraint.max)} arası olmalı"
    if constraint.min is not None:
        return f"{label} en az {num(constraint.min)}"
    return f"{label} en fazla {num(constraint.max)}"


def _shown(attr: str, constraint: Constraint) -> Any:
    if attr == "color":
        return [_color_text(o) for o in constraint.options or ()]
    return constraint.as_dict()


def _preheat_target(constraint: Constraint | None) -> float | None:
    """The temperature a preheat aims at: the program's temperature `min`."""
    if constraint is None or constraint.min is None:
        return None
    return float(constraint.min)


def _own_conf(value: Any) -> dict[str, Any]:
    """`- program: {preheat: {...}}`; the per-entity defaults of gungors before 2.0 are ignored."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise vol.Invalid("program: a mapping (preheat)")
    value = dict(value)
    result: dict[str, Any] = {}
    preheat = value.pop("preheat", None)
    if preheat is not None:
        try:
            result["preheat"] = PREHEAT_SCHEMA(preheat)
        except vol.Invalid as err:
            raise vol.Invalid(f"program: preheat: {err}") from err
    if value:
        _LOGGER.warning(
            "program: %s ignored: per-entity defaults are links of the default chain now "
            "(gungors Configure > Varsayılanlar)", ", ".join(map(str, value)),
        )
    return result


@register("cover", "climate", "light")
class Program(Feature):
    feature_name = KEY
    schema = _own_conf
    services = {
        "program_allow": ({}, "gw_program_allow"),
        "apply_baseline": ({vol.Required("mode"): vol.In(BASELINE_MODES)}, "gw_apply_baseline"),
    }

    _prog_active: list[dict[str, Any]] = []
    _prog_given: list[dict[str, Any]] = []
    _prog_coming: list[dict[str, Any]] = []
    _prog_ready = False  # the manager handed the programs at least once
    _prog_selected: str | None = None
    # What the user chose (light: brightness and colour; climate: the temperature): one
    # memory for the device's whole life, carried from layer to layer. Only the user's own
    # changes teach it; an event (on_entry) replaces the axes it sets, on_sync clears it.
    _prog_memory_data: dict[str, Any] = {}
    _prog_engine_until = 0.0  # monotonic: device reports before it are echoes of our own request
    _prog_top: str | None = None  # the key of the stack's top layer
    _prog_limit_state: dict[str, Constraint] = {}  # the limits at the last refresh
    _prog_ready_once = False  # a refresh ran (the first one only takes the limits)
    # Light: the state before a preset left `on`; `on` goes back to it.
    _prog_before: dict[str, Any] = {}
    _prog_class_top: str | None = None  # the top layer with a class (its events apply)
    _prog_timers: dict[tuple[str, str], Any] = {}
    _prog_unsupported: set[str] = set()
    _prog_presets: dict[str, dict[str, Any]] = {}  # the presets now (clamped)
    _prog_suspended: dict[str, Any] | None = None  # {until, unsub}
    _prog_presses: list[tuple[float, bool]] = []
    _prog_held: dict[str, Any] | None = None  # a clamped UI request: {original, until}
    _prog_sent_at = -COOLDOWN
    _prog_move_to: Any = None  # a cover's last requested position (the move under way)
    _prog_recheck = None
    _prog_last: dict[str, Any] | None = None
    _prog_repeats = 0
    _prog_window: dict[str, Any] | None = None
    # A class program's preheat (on_preheat): the plan, the open window and its timer.
    _prog_cp_plan: dict[str, Any] | None = None
    _prog_cp_open: dict[str, Any] | None = None
    _prog_cp_unsub: Any = None
    _prog_cp_pending: str | None = None  # a window preset the device was not there for yet
    _prog_cp_hours: float = 3.0  # the longest lead of the planned class preheat
    _prog_preheat_last: dict[str, Any] | None = None
    _prog_follow: dict[str, Any] | None = None
    _prog_plan: dict[str, Any] | None = None

    @property
    def _prog_domain(self) -> str:
        return self.entity_id.split(".", 1)[0]

    # --- manager interface ---------------------------------------------------

    async def gw_program_set(
        self, active: list[dict[str, Any]], coming: list[dict[str, Any]] | None = None,
    ) -> None:
        """The manager's new set of active (and, for preheat, coming) programs."""
        self._prog_given = active
        self._prog_coming = coming or []
        self._prog_ready = True
        self._prog_preheat_eval()
        self._prog_cp_eval()
        await self._prog_apply()

    async def _prog_apply(self) -> None:
        self._prog_active = self._prog_effective()
        self._prog_last, self._prog_repeats = None, 0
        await self._prog_refresh()
        self.async_write_ha_state()
        await self._prog_enforce(force=True)

    async def _prog_refresh(self) -> None:
        """Translate the presets again (their names get the new layer's values; nothing is
        applied to the device), on a new top layer run its `on_entry`, and when the limits
        changed (one was lifted, say) bring the device to the user's selection again."""
        if not self._prog_ready or not async_get_defaults(self.hass).ready:
            return
        layers = self._prog_layers()
        keys = [key for key, _ in layers]
        top = keys[-1] if keys else None
        class_top = next((k for k in reversed(keys) if not k.startswith("rules:")), None)
        entered = class_top != self._prog_class_top and self._prog_class_top is not None
        self._prog_top, self._prog_class_top = top, class_top
        self._prog_presets = self._prog_translate()
        limits = self._prog_limits()
        limits_changed = limits != self._prog_limit_state
        self._prog_limit_state = limits
        self._prog_plan_timers()
        selected = self._prog_selected
        if entered and await self.gw_event("on_entry", engine=True):
            pass
        elif selected is None or selected not in self._prog_presets:
            # No (known) selection: taken from the state, not run.
            self._prog_selected = self._prog_infer()
        elif limits_changed and self._prog_ready_once:
            # A limit is above everything: when it goes (or changes), what is under it shows.
            await self._prog_reapply(selected)
        self._prog_ready_once = True
        self.async_write_ha_state()

    def _prog_infer(self) -> str | None:
        domain = self._prog_domain
        if domain == "light":
            return "on" if self.is_on else "off"
        if domain == "climate":
            return "on" if self.hvac_mode == HVACMode.HEAT else "off"
        return None  # a cover: no preset until an event or a button picks one

    # --- layers and events ---------------------------------------------------

    def _prog_layers(self) -> list[tuple[str, Resolved]]:
        """The stack, bottom first: the fixed instances, then the active programs by
        start. A class program is a layer of its class; a rules program (gungors 2) is a
        layer of the class below it, with its own memory only."""
        manager = async_get_defaults(self.hass)
        layers: list[tuple[str, Resolved]] = [
            (f"fixed:{r.instance.klass}", r) for r in manager.fixed()
        ]
        for program in sorted(self._prog_active, key=lambda p: (p.get("start") or "", p["uid"])):
            instance: ClassInstance | None = program.get("instance")
            if instance is None:
                if layers:
                    layers.append((f"rules:{program['uid']}", layers[-1][1]))
                continue
            key = program.get("layer") or f"program:{program['uid']}"
            if any(k == key for k, _ in layers):
                continue  # another timing of the same instance: one layer
            try:
                layers.append((key, manager.resolve(instance)))
            except vol.Invalid as err:
                _LOGGER.warning("%s: program %s: %s", self.entity_id, program["summary"], err)
        return layers

    def _prog_layer(self) -> Resolved | None:
        layers = self._prog_layers()
        return layers[-1][1] if layers else None

    @property
    def _prog_memory(self) -> dict[str, Any]:
        """What the user chose (the device's one memory)."""
        return self._prog_memory_data

    @_prog_memory.setter
    def _prog_memory(self, value: dict[str, Any]) -> None:
        self._prog_memory_data = dict(value)

    def _prog_memory_free(self) -> dict[str, Any]:
        return self._prog_memory_data

    def _prog_remember(self, own: dict[str, Any]) -> None:
        """An event's own axes replace the user's choice on those axes (a colour replaces a
        colour temperature and the other way round); the other axes stay the user's."""
        if not own:
            return
        memory = dict(self._prog_memory_data)
        if "color" in own or "color_temp" in own:
            memory.pop("color", None)
            memory.pop("color_temp", None)
        memory.update(own)
        self._prog_memory_data = memory

    def _prog_own_axes(self, preset: str) -> dict[str, Any]:
        """The axes a preset sets itself (what an event replaces in the memory)."""
        values = self.gw_presets().get(preset) or {}
        return {
            k: (tuple(v) if k == "color" else v)
            for k, v in values.items()
            if k in ("brightness", "color", "color_temp", "temperature") and v is not None
        }

    def gw_event_choice(self, name: str) -> str | None:
        """The preset an event selects now (a list: the next one), None when undefined."""
        layer = self._prog_layer()
        if layer is None:
            return None
        value = layer.event(name, self._prog_domain)
        if value is None:
            return None
        if not isinstance(value, list):
            return str(value)
        if not value:
            return None
        names = [str(v) for v in value]
        on = self._prog_is_on()
        current = self._prog_selected
        if current not in names or (current == "off") == on:
            current = self._prog_matching(names)
        if current is not None:
            return names[(names.index(current) + 1) % len(names)]
        if not on:
            return next((n for n in names if n != "off"), names[0])
        # Lit, at none of them (lit by a sensor, say): a tap turns it off; other
        # events take the first preset that changes more than on/off.
        if name == "on_single" and "off" in names:
            return "off"
        return next((n for n in names if n not in ("on", "off")), "off" if "off" in names else names[0])

    def _prog_matching(self, names: list[str]) -> str | None:
        """The listed preset the device is at now (off; a cover's position), if any."""
        if not self._prog_is_on():
            return "off" if "off" in names else None
        if self._prog_domain == "cover":
            position = self.current_cover_position
            presets = self.gw_presets()
            for name in names:
                wanted = (presets.get(name) or {}).get("position")
                if wanted is not None and position is not None and abs(float(wanted) - position) <= 2:
                    return name
        return None

    def _prog_is_on(self) -> bool:
        domain = self._prog_domain
        if domain == "light":
            return bool(self.is_on)
        if domain == "climate":
            return self.hvac_mode != HVACMode.OFF
        position = self.current_cover_position
        return position is not None and position > 0

    async def gw_event(self, name: str, engine: bool = False, preset: str | None = None) -> bool:
        """Run an event of the top layer; False when it does not define it for this domain.

        An engine event (on_entry, the sun, timers) sets its own axes: they replace the
        user's choice on those axes, the axes it leaves out stay the user's. A light that is
        off only remembers them (the next turn-on uses them); `off` is applied.
        """
        preset = preset or self.gw_event_choice(name)
        if preset is None or preset not in self.gw_presets():
            return False
        if name == "on_emergency":
            return await self._prog_emergency(preset)
        if engine and self._prog_domain == "light" and not self.is_on and preset != "off":
            self._prog_selected = preset
            self._prog_remember(self._prog_own_axes(preset))
            _LOGGER.debug("%s: %s remembers %s", self.entity_id, name, preset)
            self.async_write_ha_state()
            return True
        data = self.gw_preset_data(preset)
        if not data:
            return False
        _LOGGER.debug("%s: %s -> %s %s", self.entity_id, name, preset, data)
        if engine:
            self._prog_remember(self._prog_own_axes(preset))
        await self.gw_request(Request(data, tags={TAG} if engine else set(), preset=preset))
        return True

    async def gw_sync(self, layer: str | None = None) -> bool:
        """The sync mixin: run `on_sync` of the program `layer` (None: whatever layer is on
        top, the whole-house sync) now, overriding what the user did (a light that is off is
        turned on for it). False when this device is not at that program (another one is on
        top) or it defines nothing for this domain."""
        if not self._prog_ready:
            return False
        window = self._prog_cp_open if self._prog_domain == "climate" else None
        if window is not None and layer in (None, window.get("layer")):
            # Preheat is part of its program (for heating): a sync in the window applies the
            # program's heating, not the layer below that is on top until the program starts.
            data = self.gw_preset_data(window["preset"])
            if not data:
                return False
            _LOGGER.debug("%s: on_sync in the preheat window -> %s %s", self.entity_id, window["preset"], data)
            self._prog_selected = window["preset"]
            self._prog_memory = self._prog_own_axes(window["preset"])
            await self.gw_request(Request(data, tags={TAG}, preset=window["preset"]))
            return True
        if layer is not None and self._prog_class_top != layer:
            return False
        preset = self.gw_event_choice("on_sync")
        if preset is None or preset not in self.gw_presets():
            return False
        data = self.gw_preset_data(preset, fresh=True)
        if not data:
            return False
        _LOGGER.debug("%s: on_sync -> %s %s", self.entity_id, preset, data)
        self._prog_selected = preset
        # A sync is a hard reset: the user's choice goes, the defaults and the preset's own
        # axes stay.
        self._prog_memory = self._prog_own_axes(preset)
        await self.gw_request(Request(data, tags={TAG}, preset=preset))
        return True

    # --- baseline (the Gereksiz menu) ----------------------------------------

    def _prog_baseline(self, mode: str) -> tuple[str, dict[str, Any]]:
        """The preset `on_sync` gives this device in `mode` and its values: `global` reads the
        fixed classes alone, `calendar` the layer on top (the open programs). Nothing defined
        for the domain: `off`."""
        manager = async_get_defaults(self.hass)
        domain = self._prog_domain
        if mode == "global":
            fixed = manager.fixed()
            layer, context, clamp = (fixed[-1] if fixed else None), NO_PROGRAM, False
        else:
            layer, context, clamp = self._prog_layer(), self._prog_context(), True
        name = layer.event("on_sync", domain) if layer is not None else None
        if isinstance(name, list):
            name = name[0] if name else None
        name = str(name) if name is not None else "off"
        values = None
        if layer is not None:
            values = (self.gw_presets().get(name) if clamp else None) or manager.values(
                layer, domain, name, context)
            if values is None and name != "off":
                name, values = "off", manager.values(layer, domain, "off", context)
        if values is None:
            values = {"on": False} if domain == "light" else {"hvac_mode": "off"} if domain == "climate" else {"position": 0}
        return name, values

    def _prog_preheat_hold(self) -> float | None:
        """The temperature this thermostat holds for a program that has not started yet, or
        None. Preheat heats to the target and then keeps it until the program starts (the
        window may be gone by then: a restart, the lead that no longer applies once the room
        is warm), so a setpoint equal to the planned target within the lead is not a deviation."""
        if self._prog_domain != "climate":
            return None
        window = self._prog_window
        if window is not None:
            return float(window["target"])
        opened = self._prog_cp_open
        if opened is not None:
            values = self.gw_presets().get(opened["preset"]) or {}
            return float(values["temperature"]) if values.get("temperature") is not None else None
        now = dt_util.utcnow()
        conf = self._prog_preheat_conf()
        for plan, lead in (
            (self._prog_plan, conf["max"] if conf else None),
            (self._prog_cp_plan, datetime.timedelta(hours=self._prog_cp_hours)),
        ):
            if plan is None or lead is None:
                continue
            at = dt_util.parse_datetime(plan["at"])
            if at is None or not now < at <= now + lead:
                continue
            setpoint = self.target_temperature
            if (not self.gw_at_off() and setpoint is not None
                    and abs(float(setpoint) - float(plan["target"])) < PREHEAT_REACHED):
                return float(plan["target"])
        return None

    def gw_baseline(self, mode: str) -> dict[str, Any]:
        """Where this device should be in `mode` and whether it is somewhere else (exact
        comparison, no tolerance)."""
        domain = self._prog_domain
        name, values = self._prog_baseline(mode)
        deviates = False
        if domain == "light":
            if values.get("on") is False:
                expected: dict[str, Any] = {"state": "off"}
                deviates = bool(self.is_on)
            else:
                own = self._prog_light_values(values)
                expected = {"state": "on", **{k: list(v) if isinstance(v, tuple) else v for k, v in own.items()}}
                deviates = not self.is_on
                if self.is_on:
                    for key, current in (
                        ("brightness", self.brightness),
                        ("rgb_color", self.rgb_color),
                        ("color_temp_kelvin", self.color_temp_kelvin),
                    ):
                        wanted = own.get(key)
                        if wanted is None or current is None:
                            continue
                        if (tuple(wanted) if key == "rgb_color" else wanted) != (
                            tuple(current) if key == "rgb_color" else current
                        ):
                            deviates = True
        elif domain == "climate":
            hold = self._prog_preheat_hold()
            heat = name != "off" and values.get("hvac_mode") == "heat"
            if hold is not None:
                # preheating for (or holding the temperature of) the next program: not unnecessary
                name = "preheat"
                expected = {"state": "heat", "temperature": hold}
                deviates = False
            elif not heat:
                expected = {"state": "off"}
                deviates = not self.gw_at_off()
            else:
                temperature = values.get("temperature")
                expected = {"state": "heat", **({"temperature": float(temperature)} if temperature is not None else {})}
                deviates = self.gw_at_off() or (
                    temperature is not None and self.target_temperature is not None
                    and float(self.target_temperature) != float(temperature))
        else:
            position = int(round(float(values.get("position", 0))))
            expected = {"state": "position", "position": position}
            current = self.current_cover_position
            deviates = current is not None and int(current) != position
        return {"entity_id": self.entity_id, "mode": mode, "preset": name,
                "expected": expected, "deviates": bool(deviates)}

    async def gw_apply_baseline(self, mode: str) -> None:
        """Bring this device to its baseline now (the Gereksiz menu's button)."""
        if mode == "calendar" and await self.gw_sync():
            return
        name, values = self._prog_baseline(mode)
        data = self.gw_preset_data(name, clamp=False, presets={name: values})
        if data:
            await self.gw_request(Request(data, tags={TAG}))

    async def _prog_emergency(self, preset: str) -> bool:
        """on_emergency: the limits are lifted for SUSPEND s and the preset applies."""
        self._prog_suspend()
        data = self.gw_preset_data(preset, clamp=False)
        _LOGGER.info("%s: emergency, limits lifted for %ss: %s", self.entity_id, int(SUSPEND), data)
        self._prog_selected = preset
        self.async_write_ha_state()
        return await super().gw_request(Request(data, preset=preset)) if data else False

    @callback
    def _prog_engine_event(self, event: str | None = None) -> None:
        if event is None:
            self.hass.async_create_task(self._prog_refresh_enforce())
        else:
            self.hass.async_create_task(self.gw_event(event, engine=True))

    def _prog_plan_timers(self) -> None:
        """on_after_start / on_before_end of the top layer, from its occurrence. A timer
        that stays the same is kept (a refresh at its moment must not cancel it)."""
        wanted: dict[tuple[str, str], datetime.datetime] = {}
        layer = self._prog_layer()
        top = self._prog_class_top or ""
        program = None
        if layer is not None and top.startswith("program:"):
            program = next(
                (p for p in self._prog_active
                 if (p.get("layer") or f"program:{p['uid']}") == top), None
            )
        now = dt_util.utcnow()
        for event, edge, sign in (("on_after_start", "start", 1), ("on_before_end", "end", -1)):
            if program is None or layer is None:
                break
            spec = layer.events.get(event)
            if not spec or self._prog_domain not in spec or not program.get(edge):
                continue
            at = dt_util.parse_datetime(program[edge])
            if at is None:
                continue
            at = dt_util.as_utc(at + sign * datetime.timedelta(hours=float(spec.get("hours") or 0)))
            wanted[(event, at.isoformat())] = at
        timers: dict[tuple[str, str], Any] = dict(self._prog_timers or {})
        for key in [k for k in timers if k not in wanted]:
            timers.pop(key)()
        for key, at in wanted.items():
            if key in timers or at <= now:
                continue

            @callback
            def fire(_now: Any, key: tuple[str, str] = key) -> None:
                self._prog_timers.pop(key, None)
                self.hass.async_create_task(self.gw_event(key[0], engine=True))

            timers[key] = async_track_point_in_utc_time(self.hass, fire, at)
        self._prog_timers = timers

    async def _prog_reapply(self, name: str) -> None:
        """Apply the selected preset again after the limits changed. A light that is off is
        not turned on for it: the selection is kept for its next turn-on."""
        if not self.available:
            return
        if self._prog_domain == "light" and not self.is_on and name != "off":
            return
        data = self.gw_preset_data(name)
        if data:
            _LOGGER.debug("%s: limits changed, preset %s again: %s", self.entity_id, name, data)
            await self.gw_request(Request(data, tags={TAG}, preset=name))

    async def _prog_refresh_enforce(self) -> None:
        await self._prog_refresh()
        await self._prog_enforce(force=True)

    # --- presets -------------------------------------------------------------

    def _prog_limits(self) -> dict[str, Constraint]:
        """The active programs' constraints of this domain, unless suspended."""
        if self._prog_suspended is not None:
            return {}
        domain = self._prog_domain
        sets = [p["rules"] for p in self._prog_active]
        layer = self._prog_layer()
        if layer is not None:
            sets.append(self._prog_class_rules(layer.limits.get(domain, {})))
        rules = _merge(sets)
        return {a: c for a, c in rules.items() if DOMAINS[a] == domain}

    def _prog_class_rules(self, limits: dict[str, Limit]) -> dict[str, Constraint]:
        """A class's limits as constraints; a colour list on a light without colours
        becomes the nearest colour temperature when it is white, else an error is logged."""
        rules: dict[str, Constraint] = {}
        for axis, limit in limits.items():
            if limit.options is None:
                rules[axis] = Constraint(min=limit.min, max=limit.max)
                continue
            if self._prog_domain != "light" or self._prog_supports("color"):
                rules["color"] = Constraint(options=tuple(limit.options))
                continue
            kelvins = [k for k in (self._prog_kelvin_of(o) for o in limit.options) if k is not None]
            if kelvins and self._prog_supports("color_temp"):
                rules["color_temp"] = Constraint(min=min(kelvins), max=max(kelvins))
            elif self._prog_supports("color_temp") or self._prog_supports("brightness"):
                self._prog_cannot(f"colours {[_color_text(o) for o in limit.options]}")
        return rules

    def _prog_kelvin_of(self, rgb: Any) -> float | None:
        """The colour temperature nearest a near-white colour, in the light's range."""
        hs = color_util.color_RGB_to_hs(*rgb)
        if hs[1] > 30:
            return None
        low = float(self.min_color_temp_kelvin or 2000)
        high = float(self.max_color_temp_kelvin or 6500)
        best = min(
            range(int(low), int(high) + 1, 50),
            key=lambda k: _hs_distance(color_util.color_temperature_to_hs(k), hs),
        )
        return float(best)

    def _prog_cannot(self, what: str) -> None:
        if what in self._prog_unsupported:
            return
        self._prog_unsupported = {*self._prog_unsupported, what}
        _LOGGER.error("%s can't show %s (its colour modes: %s)", self.entity_id, what,
                      sorted(self.supported_color_modes or ()))

    def _prog_context(self) -> dict[str, Any]:
        """What a template reads as `program`: hours since the start and until the end of the
        program on top (far away when it has no end, or there is none)."""
        top = self._prog_class_top or ""
        program = None
        if top.startswith("program:"):
            program = next(
                (p for p in self._prog_active if (p.get("layer") or f"program:{p['uid']}") == top), None
            )
        if program is None:
            return NO_PROGRAM
        now = dt_util.utcnow()
        start = dt_util.parse_datetime(program["start"]) if program.get("start") else None
        end = dt_util.parse_datetime(program["end"]) if program.get("end") else None
        return {
            "elapsed_hours": (now - start).total_seconds() / 3600 if start else NO_PROGRAM["elapsed_hours"],
            "remaining_hours": (end - now).total_seconds() / 3600 if end else NO_PROGRAM["remaining_hours"],
        }

    def _prog_translate(self, clamp: bool = True) -> dict[str, dict[str, Any]]:
        manager = async_get_defaults(self.hass)
        layer = self._prog_layer()
        domain = self._prog_domain
        base: dict[str, dict[str, Any]] = {}
        if layer is not None:
            context = self._prog_context()
            for name in layer.preset_names(domain):
                values = manager.values(layer, domain, name, context)
                if values is not None:
                    base[name] = values
        rules = self._prog_limits() if clamp else {}
        return {name: self._prog_clamp_preset(name, values, rules) for name, values in base.items()}

    def _prog_clamp_preset(
        self, name: str, values: dict[str, Any], rules: dict[str, Constraint]
    ) -> dict[str, Any]:
        values = dict(values)
        if not rules:
            return values
        domain = self._prog_domain
        if domain == "light":
            brightness = rules.get("brightness")
            if name == "off":
                floor = _floor(brightness)
                return {"on": True, "brightness": floor} if floor is not None else values
            if "brightness" in values and brightness is not None:
                values["brightness"] = brightness.clamp(float(values["brightness"]))
            colour = rules.get("color")
            if colour is not None and colour.options and ("color" in values or "color_temp" in values):
                if "color" in values:
                    hs = color_util.color_RGB_to_hs(*values["color"])
                else:
                    hs = color_util.color_temperature_to_hs(float(values.pop("color_temp")))
                values["color"] = _nearest(colour.options, hs)
            kelvin = rules.get("color_temp")
            if kelvin is not None and "color_temp" in values:
                values["color_temp"] = kelvin.clamp(float(values["color_temp"]))
            return values
        if domain == "climate":
            temperature = rules.get("temperature")
            if temperature is None:
                return values
            if values.get("hvac_mode") != "heat":
                floor = _floor(temperature)
                return {"hvac_mode": "heat", "temperature": floor} if floor is not None else values
            values["temperature"] = temperature.clamp(float(values.get("temperature", 21)))
            return values
        position = rules.get("position")
        if position is not None and "position" in values:
            values["position"] = position.clamp(float(values["position"]))
        return values

    def _prog_memory_now(self) -> dict[str, Any]:
        """The light's brightness and colour as its layer remembers them (the layer
        follows the light's changes), else as it is when lit."""
        memory = self._prog_memory
        if not memory and self._prog_domain == "light" and self.is_on:
            return self._prog_light_state()
        return dict(memory)

    def _prog_light_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        if self.brightness is not None:
            state["brightness"] = self.brightness * 100 / 255
        if self.color_mode == ColorMode.COLOR_TEMP and self.color_temp_kelvin:
            state["color_temp"] = float(self.color_temp_kelvin)
        elif self.color_mode in _COLOR_MODES and self.hs_color is not None:
            state["color"] = tuple(color_util.color_hs_to_RGB(*self.hs_color))
        return state

    def gw_presets(self, clamp: bool = True) -> dict[str, dict[str, Any]]:
        if clamp and self._prog_presets:
            return self._prog_presets
        return self._prog_translate(clamp)

    def _prog_off_temperature(self) -> float | None:
        """The temperature of climate `off` when it is an alias that heats (frost), else None."""
        if self._prog_domain != "climate":
            return None
        try:
            values = self.gw_presets(clamp=False).get("off") or {}  # a program's limits don't make `off` frost
        except Exception:  # noqa: BLE001  (classes not ready)
            return None
        if values.get("hvac_mode") != "heat" or values.get("temperature") is None:
            return None
        return float(values["temperature"])

    def gw_at_off(self) -> bool:
        """The device is at its `off` preset, also when `off` is an alias (climate off =
        frost: heating at the frost temperature). The UI shows it as off (`is_off`)."""
        domain = self._prog_domain
        if domain == "light":
            return not self.is_on
        if domain == "climate":
            if self._gw_hvac_mode == HVACMode.OFF:
                return True
            frost = self._prog_off_temperature()
            return (frost is not None and self.target_temperature is not None
                    and abs(float(self.target_temperature) - frost) < 0.05)
        if domain == "cover":
            position = self.current_cover_position
            return position is not None and position <= 0
        return False

    def _prog_on_temperature(self) -> float | None:
        """Climate `on`: the remembered temperature; never a frost one: the `off` alias's, or
        the lowest the thermostat takes (a room left at it when frost protection was switched
        off; then the layer's own heating preset: on_sync, else on_entry)."""
        frost = self._prog_off_temperature()
        low = getattr(self, "min_temp", None)
        skip = [v for v in (frost, low if frost is None else None) if v is not None]

        def usable(value: Any) -> bool:
            return value is not None and all(abs(float(value) - v) >= 0.05 for v in skip)

        for value in (self._prog_memory.get("temperature"), self.target_temperature):
            if usable(value):
                return float(value)
        if not skip:
            return None
        presets = self.gw_presets()
        for event in ("on_sync", "on_entry"):
            name = self.gw_event_choice(event)
            temperature = (presets.get(name) or {}).get("temperature") if name not in (None, "on", "off") else None
            if usable(temperature):
                return float(temperature)
        return None

    def _prog_default_colour(self, clamp: bool = True) -> dict[str, Any]:
        """The layer's default colour (its `color` preset: the yaml defaults), memory format."""
        values = self.gw_presets(clamp).get("color") or {}
        return {k: values[k] for k in ("color", "color_temp") if values.get(k) is not None}

    def gw_preset_data(
        self, name: str, clamp: bool = True, presets: dict[str, dict[str, Any]] | None = None,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """The request that applies a preset now (a pushbutton, an event); `presets`: the
        values to read the name from (a baseline), else this entity's presets. `fresh`: the
        user's choice does not count (a sync), the defaults fill what the preset leaves out."""
        if presets is None:
            presets = self.gw_presets(clamp)
        values = presets.get(name)
        if values is None:
            return {}
        domain = self._prog_domain
        if domain == "light":
            if values.get("on") is False:
                return {"on": False}
            # The remembered state and this preset's own axes; a colour replaces a
            # colour temperature. `on` is the remembered state alone: the state before a
            # preset left `on` (dim -> on), else the layer's memory.
            state: dict[str, Any] = {}
            remembered = {} if fresh else (
                self._prog_memory_now() if clamp else self._prog_memory_free())
            if name == "on" and self._prog_before and not fresh:
                remembered = dict(self._prog_before)
            if not ({"color", "color_temp"} & set(remembered) or {"color", "color_temp"} & set(values)):
                remembered = {**remembered, **self._prog_default_colour(clamp)}
            for values_ in (self._prog_light_values(remembered),
                            self._prog_light_values(values)):
                if {"rgb_color", "color_temp_kelvin"} & set(values_):
                    state.pop("rgb_color", None)
                    state.pop("color_temp_kelvin", None)
                state.update(values_)
            return {"on": True, **state}
        if domain == "climate":
            if values.get("hvac_mode") == "heat":
                temperature = values.get("temperature")
                if temperature is None:  # `on`: the remembered temperature
                    temperature = self._prog_on_temperature()
                data: dict[str, Any] = {"hvac_mode": HVACMode.HEAT}
                if temperature is not None:
                    data["temperature"] = float(temperature)
                return data
            return {"hvac_mode": HVACMode.OFF}
        if "position" in values:
            return {"position": int(round(float(values["position"])))}
        return {}

    def _prog_light_values(self, values: dict[str, Any]) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if values.get("brightness") is not None and self._prog_supports("brightness"):
            data["brightness"] = max(1, round(float(values["brightness"]) * 255 / 100))
        if values.get("color") is not None and self._prog_supports("color"):
            data["rgb_color"] = tuple(int(v) for v in values["color"])
        elif values.get("color") is not None and self._prog_supports("color_temp"):
            # A light without colours: a near-white colour as its colour temperature.
            kelvin = self._prog_kelvin_of(values["color"])
            if kelvin is not None:
                data["color_temp_kelvin"] = int(kelvin)
            else:
                self._prog_cannot(f"colour {_color_text(tuple(values['color']))}")
        elif values.get("color_temp") is not None and self._prog_supports("color_temp"):
            data["color_temp_kelvin"] = int(values["color_temp"])
        return data

    def _prog_select(self, request: Request) -> None:
        """The selected preset after a request (a UI change keeps it)."""
        if request.preset is not None:
            if request.preset in (self._prog_presets or self.gw_presets()):
                if self._prog_domain == "light":
                    if request.preset == "on":
                        self._prog_before = {}
                    elif (request.preset != "off" and self._prog_selected in (None, "on")
                          and self.is_on):
                        self._prog_before = self._prog_light_state()
                self._prog_selected = request.preset
            return
        if TAG in request.tags:
            return  # a correction
        data = request.data
        domain = self._prog_domain
        current = self._prog_selected
        if domain == "light" and "on" in data:
            if not data["on"]:
                self._prog_selected = "off"
            elif current in (None, "off"):
                self._prog_selected = "on"
        elif domain == "climate" and "hvac_mode" in data:
            frost = self._prog_off_temperature()
            temperature = data.get("temperature", self.target_temperature)
            at_frost = (data["hvac_mode"] == HVACMode.HEAT and frost is not None
                        and temperature is not None and abs(float(temperature) - frost) < 0.05)
            if data["hvac_mode"] == HVACMode.OFF:
                self._prog_selected = "off"
            elif at_frost:
                # heating at the frost temperature is the `off` alias (a device telling its
                # state after a restart), not a turn-on
                if current in (None, "off"):
                    self._prog_selected = "off"
            elif current in (None, "off"):
                self._prog_selected = "on"
        elif domain == "cover" and (data.get("position") is not None or data.get("stop")):
            self._prog_selected = None  # moved by hand: no preset until the next event

    # --- preheat -------------------------------------------------------------

    def _prog_preheat_conf(self) -> dict[str, Any] | None:
        if self._prog_domain != "climate":
            return None
        return (self.gw_conf(KEY) or {}).get("preheat")

    def _prog_effective(self) -> list[dict[str, Any]]:
        """The manager's programs plus the open window, which takes over their temperature."""
        window = self._prog_window
        if window is None:
            return self._prog_given
        others = [
            {**p, "rules": {a: c for a, c in p["rules"].items() if a not in PREHEAT_ATTRS}}
            for p in self._prog_given if p["uid"] != window["uid"]
        ]
        return [*others, {
            "uid": window["uid"], "summary": window["summary"], "start": window["at"],
            "end": window["end"], "rules": window["rules"], "preheat": True,
        }]

    def _prog_lead(self, target: float, conf: dict[str, Any]) -> datetime.timedelta | None:
        current = self.current_temperature
        if current is None or current >= target - PREHEAT_REACHED:
            return None
        hours = (target - current) / conf["rate"]
        return min(datetime.timedelta(hours=hours), conf["max"])

    def _prog_preheat_eval(self) -> bool:
        """Open or close the window for the next coming program. True: it opened or closed."""
        conf = self._prog_preheat_conf()
        now = dt_util.utcnow()
        before = self._prog_window
        window = before
        coming = sorted((p for p in self._prog_coming if not p.get("instance")), key=lambda p: p["start"])
        if window is not None and (conf is None or not any(
            p["uid"] == window["uid"] and p["start"] == window["at"] for p in coming
        )):
            window = None
        plan: dict[str, Any] | None = None
        if conf is not None and coming:
            nxt = next(
                (p for p in coming if window is not None and p["uid"] == window["uid"]
                 and p["start"] == window["at"]),
                coming[0],
            )
            target = _preheat_target(nxt["rules"].get("temperature"))
            at = dt_util.parse_datetime(nxt["start"])
            if target is not None and at is not None:
                plan = {"uid": nxt["uid"], "summary": nxt["summary"], "target": target,
                        "at": nxt["start"], "rate": conf["rate"], "start": None, "active": False}
                if window is not None and window["uid"] == nxt["uid"]:
                    plan.update(start=window["opened"], active=True)
                elif window is None and (lead := self._prog_lead(target, conf)) is not None:
                    opens = at - lead
                    plan["start"] = opens.isoformat()
                    if now >= opens:
                        window = {
                            "uid": nxt["uid"], "summary": nxt["summary"], "at": nxt["start"],
                            "end": nxt["end"],
                            "rules": {a: c for a, c in nxt["rules"].items() if a in PREHEAT_ATTRS},
                            "target": target, "opened": dt_util.as_local(now).isoformat(),
                        }
                        plan.update(start=window["opened"], active=True)
                        self._prog_follow = dict(window)
                        _LOGGER.info(
                            "%s: preheating for '%s' (%.1f° by %s)",
                            self.entity_id, nxt["summary"], target, nxt["start"],
                        )
        self._prog_window = window
        self._prog_plan = plan
        self._prog_follow_check(now)
        from ..program import async_get_manager  # noqa: PLC0415

        info = None
        if plan is not None and plan["start"] is not None:
            info = {"key": f"{plan['uid']}|{plan['at']}", "uid": plan["uid"],
                    "start": plan["start"], "active": plan["active"]}
        async_get_manager(self.hass).preheat_changed(self.entity_id, info)
        return (before is None) != (window is None) or (
            before is not None and window is not None and before["uid"] != window["uid"]
        )

    def _prog_follow_check(self, now: datetime.datetime) -> None:
        follow = self._prog_follow
        if follow is None:
            return
        at = dt_util.parse_datetime(follow["at"])
        current = self.current_temperature
        reached = current is not None and current >= follow["target"] - PREHEAT_REACHED
        if not reached and (at is None or now < at + PREHEAT_FOLLOW):
            return
        self._prog_follow = None
        self._prog_preheat_last = {
            "summary": follow["summary"], "target": follow["target"], "at": follow["at"],
            "opened": follow["opened"],
            "reached": dt_util.as_local(now).isoformat() if reached else None,
            "late_min": round((now - at).total_seconds() / 60) if reached and at else None,
        }

    def _prog_preheat_tick(self) -> None:
        if self._prog_preheat_conf() is None:
            return
        shown = (self._prog_plan, self._prog_preheat_last)
        if self._prog_preheat_eval():
            self.hass.async_create_task(self._prog_apply())
        elif (self._prog_plan, self._prog_preheat_last) != shown:
            self.async_write_ha_state()

    def gw_temperature_changed(self) -> None:
        super().gw_temperature_changed()
        if self._prog_coming or self._prog_window is not None or self._prog_follow is not None:
            self._prog_preheat_tick()
            self._prog_cp_eval()

    # --- class program preheat (on_preheat) ----------------------------------

    def _prog_cp_eval(self) -> None:
        """Open the preheat window for the next coming class program whose class has
        `on_preheat: {climate: preset, rate: °C/h, hours: longest lead}`: (target - room
        temperature) / rate before its start the preset is applied, so the room is at the
        program's temperature by its start. Pausing or deleting the program closes the window
        and the heating returns to what it was."""
        if self._prog_domain != "climate" or not self._prog_ready:
            return
        manager = async_get_defaults(self.hass)
        if not manager.ready:
            return
        now = dt_util.utcnow()
        chosen = None
        for program in sorted((p for p in self._prog_coming if p.get("instance")), key=lambda p: p["start"]):
            try:
                resolved = manager.resolve(program["instance"])
            except vol.Invalid:
                continue
            spec = resolved.events.get(PREHEAT_EVENT) or {}
            preset = spec.get("climate") or resolved.event("on_entry", "climate")
            preset = preset[0] if isinstance(preset, list) and preset else preset
            # a program that has not started: the first window (deepsleep: the edge preset)
            context = {**NO_PROGRAM, "elapsed_hours": 0.0}
            # an alias (`on`) means the program's preset: the layer on top during the window
            # (global) gives it its own value
            preset = manager.name(resolved, "climate", str(preset), context) if preset else None
            values = manager.values(resolved, "climate", preset, context) if preset else None
            target = (values or {}).get("temperature")
            if target is not None and spec.get("rate"):
                chosen = (program, spec, str(preset), float(target))
                break
        plan: dict[str, Any] | None = None
        opened = self._prog_cp_open
        key = None
        if chosen is not None:
            program, spec, preset, target = chosen
            key = f"{program['uid']}|{program['start']}"
            at = dt_util.parse_datetime(program["start"])
            rate = float(spec["rate"])
            plan = {"uid": program["uid"], "summary": program["summary"], "target": target,
                    "at": program["start"], "rate": rate, "start": None, "active": False}
            self._prog_cp_hours = float(spec.get("hours") or 3)
            current = self.current_temperature
            if opened is not None and opened["key"] == key:
                plan.update(start=opened["opened"], active=True)
            elif at is not None and current is not None and current < target - PREHEAT_REACHED:
                lead = min(datetime.timedelta(hours=(target - current) / rate),
                           datetime.timedelta(hours=float(spec.get("hours") or 3)))
                opens = at - lead
                plan["start"] = opens.isoformat()
                if now >= opens:
                    if preset in self.gw_presets():
                        self._prog_cp_open = opened = {
                            "key": key, "at": program["start"], "preset": preset,
                            "layer": program.get("layer") or f"program:{program['uid']}",
                            "opened": dt_util.as_local(now).isoformat(), "before": self._prog_selected,
                        }
                        plan.update(start=opened["opened"], active=True)
                        _LOGGER.info("%s: preheating for '%s' (%.1f° by %s)",
                                     self.entity_id, program["summary"], target, program["start"])
                        self.hass.async_create_task(self._prog_cp_apply(preset))
                    else:
                        _LOGGER.warning("%s: preheat preset %s is not known here", self.entity_id, preset)
        if self._prog_cp_open is not None and self._prog_cp_open["key"] != key:
            closed, self._prog_cp_open = self._prog_cp_open, None
            self._prog_cp_pending = None
            started = dt_util.parse_datetime(closed["at"])
            if started is not None and now < started:  # paused or deleted: the heating returns
                self._prog_selected = closed["before"]
                self._prog_engine_event()
        self._prog_cp_plan = plan
        self._prog_cp_plan_timer(plan, now)
        if self._prog_plan is None:
            from ..program import async_get_manager  # noqa: PLC0415

            info = None
            if plan is not None and plan["start"] is not None:
                info = {"key": f"{plan['uid']}|{plan['at']}", "uid": plan["uid"],
                        "start": plan["start"], "active": plan["active"]}
            async_get_manager(self.hass).preheat_changed(self.entity_id, info)
        self.async_write_ha_state()

    def _prog_cp_plan_timer(self, plan: dict[str, Any] | None, now: datetime.datetime) -> None:
        if self._prog_cp_unsub is not None:
            self._prog_cp_unsub()
            self._prog_cp_unsub = None
        opens = dt_util.parse_datetime(plan["start"]) if plan and plan["start"] else None
        if opens is None or plan is None or plan["active"] or opens <= now:
            return

        @callback
        def fire(_now: Any) -> None:
            self._prog_cp_unsub = None
            self._prog_cp_eval()

        self._prog_cp_unsub = async_track_point_in_utc_time(self.hass, fire, dt_util.as_utc(opens))

    async def _prog_cp_apply(self, preset: str) -> None:
        data = self.gw_preset_data(preset)
        if data:
            self._prog_selected = preset
            if not self.available or self.hvac_mode is None:
                # Not there yet (a restart): its first state would overwrite the window's
                # preset, so it is applied once the device has told its state.
                _LOGGER.debug("%s: preheat preset %s waits for the device", self.entity_id, preset)
                self._prog_cp_pending = preset
                return
            self._prog_cp_pending = None
            await self.gw_request(Request(data, tags={TAG}, preset=preset))

    @callback
    def _prog_cp_retry(self) -> None:
        """The device is there now: the window's preset it missed is applied."""
        preset = self._prog_cp_pending
        if preset is None or not self.available or self.hvac_mode is None:
            return
        self._prog_cp_pending = None
        if self._prog_cp_open is not None and self._prog_cp_open["preset"] == preset:
            _LOGGER.info("%s: preheat preset %s applied now that the device is there",
                         self.entity_id, preset)
            self.hass.async_create_task(self._prog_cp_apply(preset))

    # --- chain ---------------------------------------------------------------

    async def gw_request(self, request: Request) -> bool:
        if (
            self._prog_domain == "cover" and not request.from_device
            and request.data.get("position") is not None and not request.data.get("stop")
        ):
            if (self.is_opening or self.is_closing) and TAG in request.tags:
                # The engine (a sun event and a preset refresh both re-run `keepoptimal`) may
                # ask twice for the move already under way: that second ask must not stop it.
                if request.data["position"] == self._prog_move_to:
                    return True
            elif self.is_opening or self.is_closing:
                # A request to a moving cover stops it (as the wall buttons always did).
                request.data = {"stop": True}
                request.preset = None
            if not request.data.get("stop"):
                self._prog_move_to = request.data["position"]
        if set(request.tags) - {BUTTON_TAG, CONFIRM_TAG}:
            # Our own request (an event, a correction, a sensor): the device's reports of it
            # are not the user's choice.
            self._prog_engine_until = time.monotonic() + ECHO_GRACE
        self._prog_select(request)
        self._prog_fill_turn_on(request)
        if (
            self._prog_domain == "light" and BUTTON_TAG in request.tags
            and "on" in request.data and self._prog_limits()
            and self._prog_sudo_press(bool(request.data["on"]))
        ):
            self._prog_suspend()
            # The class's on_emergency preset (else full white), past the limits.
            preset = self.gw_event_choice("on_emergency")
            data = self.gw_preset_data(preset, clamp=False) if preset else {}
            if not data:
                preset = "on"
                data = {"on": True, **self._prog_light_values({"brightness": 100, "color": (255, 255, 255)})}
            _LOGGER.info("%s: sudo, programs suspended for %ss: %s", self.entity_id, int(SUSPEND), data)
            if "transition" in request.data:
                data["transition"] = request.data["transition"]
            request.data = data
            request.preset = preset
            self._prog_selected = preset
            self.async_write_ha_state()
            return await super().gw_request(request)
        rules = self._prog_rules()
        if not rules:
            return await super().gw_request(request)
        if request.from_device:
            accepted = await super().gw_request(request)
            self.hass.async_create_task(self._prog_enforce())
            return accepted
        user = self._prog_user(request)
        if user is not None and self._prog_domain == "cover" and request.data.get("stop"):
            if self._prog_stop_blocked():
                self.hass.async_create_task(
                    self._prog_inform(user, "perde kurala uyması için ayarlanıyor, durdurma kabul edilmedi")
                )
                return False
            return await super().gw_request(request)
        original = dict(request.data)
        data = self._prog_clamp(dict(original))
        if data is None:
            _LOGGER.info("%s: %s rejected by a program", self.entity_id, request.data)
            request.adjusted = True
            return False
        if data != original:
            request.adjusted = True
            _LOGGER.debug("%s: program clamped %s to %s", self.entity_id, original, data)
            if user is not None:
                self._prog_held = {"original": original, "until": time.monotonic() + POPUP}
                self.hass.async_create_task(self._prog_inform(
                    user, f"{self._prog_explain()}; istek kurala göre ayarlandı", confirm=True,
                ))
        request.data = data
        return await super().gw_request(request)

    def _prog_fill_turn_on(self, request: Request) -> None:
        """A request that turns a light on without a colour (a sensor, `light.turn_on`) gets
        the user's colour, else the layer's default: never the bulb's own power-on colour."""
        data = request.data
        if (self._prog_domain != "light" or request.from_device or not data.get("on")
                or self.is_on or any(k in data for k in _COLOR_KEYS)):
            return
        colour = {k: v for k, v in self._prog_memory.items() if k in ("color", "color_temp")}
        colour = colour or self._prog_default_colour()
        if not colour:
            return
        for key, value in self._prog_light_values(colour).items():
            if key != "brightness":
                data.setdefault(key, value)

    def _prog_sudo_press(self, on: bool) -> bool:
        """A pushbutton turned the light on or off: True when it completes the sudo gesture."""
        now = time.monotonic()
        presses = list(self._prog_presses)
        if presses and now - presses[-1][0] > SUDO_GAP:
            presses = []
        presses.append((now, on))
        presses = presses[-len(SUDO_PATTERN):]
        self._prog_presses = presses
        if tuple(p[1] for p in presses) == SUDO_PATTERN:
            self._prog_presses = []
            return True
        return False

    # --- suspension ----------------------------------------------------------

    def _prog_suspend(self) -> None:
        """Lift the programs for this entity for SUSPEND s."""
        self._prog_suspend_cancel()
        unsub = async_call_later(self.hass, SUSPEND, self._prog_suspend_ended)
        until = dt_util.now() + datetime.timedelta(seconds=SUSPEND)
        self._prog_suspended = {"until": until, "unsub": unsub}
        self._prog_presets = self._prog_translate()

    def _prog_suspend_cancel(self) -> None:
        suspended, self._prog_suspended = self._prog_suspended, None
        if suspended is not None:
            suspended["unsub"]()

    @callback
    def _prog_suspend_ended(self, _now: Any) -> None:
        self._prog_suspended = None
        _LOGGER.info("%s: suspension over, the programs apply again", self.entity_id)
        self._prog_last, self._prog_repeats = None, 0
        self.hass.async_create_task(self._prog_refresh_enforce())

    async def gw_program_allow(self) -> None:
        """`gungors.program_allow`: the popup's "Yine de uygula"."""
        held, self._prog_held = self._prog_held, None
        if held is None or time.monotonic() > held["until"]:
            _LOGGER.info("%s: nothing to allow (the request is too old)", self.entity_id)
            return
        self._prog_suspend()
        _LOGGER.info(
            "%s: %s allowed, programs suspended for %ss", self.entity_id, held["original"],
            int(SUSPEND),
        )
        self.async_write_ha_state()
        await self.gw_request(Request(dict(held["original"]), tags={CONFIRM_TAG}))

    # --- enforcement ---------------------------------------------------------

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self.entity_id], self._prog_state_changed)
        )
        self.async_on_remove(async_get_defaults(self.hass).add_listener(self._prog_engine_event))
        from ..program import async_get_manager  # noqa: PLC0415

        self.async_on_remove(async_get_manager(self.hass).register(self))
        if self._prog_preheat_conf() is not None:

            @callback
            def check(_now) -> None:
                if self._prog_coming or self._prog_window is not None or self._prog_follow:
                    self._prog_preheat_tick()

            self.async_on_remove(async_track_time_interval(self.hass, check, PREHEAT_CHECK))
        if self._prog_domain == "climate":

            @callback
            def check_class(_now) -> None:
                if self._prog_coming or self._prog_cp_open is not None:
                    self._prog_cp_eval()

            self.async_on_remove(async_track_time_interval(self.hass, check_class, PREHEAT_CHECK))

    async def async_will_remove_from_hass(self) -> None:
        for unsub in (self._prog_timers or {}).values():
            unsub()
        self._prog_timers = {}
        if self._prog_cp_unsub is not None:
            self._prog_cp_unsub()
            self._prog_cp_unsub = None
        self._prog_cancel_recheck()
        self._prog_suspend_cancel()
        if self._prog_preheat_conf() is not None:
            from ..program import async_get_manager  # noqa: PLC0415

            async_get_manager(self.hass).preheat_changed(self.entity_id, None)
        await super().async_will_remove_from_hass()

    def _prog_state_memory(self) -> dict[str, Any]:
        """What a layer remembers of the state now (nothing while off)."""
        if self._prog_domain == "light" and self.is_on:
            return self._prog_light_state()
        if (self._prog_domain == "climate" and self.hvac_mode == HVACMode.HEAT
                and self.target_temperature is not None and not self.gw_at_off()):
            return {"temperature": float(self.target_temperature)}
        return {}

    @callback
    def _prog_state_changed(self, event: Event) -> None:
        if getattr(self, "gw_blinking", False):
            return  # a blink is feedback, not a state
        old, new = event.data.get("old_state"), event.data.get("new_state")
        changed = old is None or new is None or old.state != new.state or any(
            old.attributes.get(k) != new.attributes.get(k) for k in _MEMORY_ATTRS
        )
        now = self._prog_state_memory()
        # A first state teaches the memory only while it knows nothing; a device coming back
        # from unavailable reports its own power-on state, not the user's choice.
        coming_back = (old is None and bool(self._prog_memory)) or (
            old is not None and old.state in ("unavailable", "unknown"))
        ours = time.monotonic() < self._prog_engine_until
        if changed and now and now != self._prog_memory and not coming_back and not ours:
            # Only the user's own change of the device's state (not of attributes like
            # `preset`, not the echo of our request, not what a bulb reports on power-on).
            self._prog_memory = now
        if self._prog_rules():
            self.hass.async_create_task(self._prog_enforce())
        if self._prog_cp_pending is not None:
            self._prog_cp_retry()

    async def _prog_enforce(self, force: bool = False) -> None:
        if not self._prog_rules() or not self.available:
            return
        if not force and time.monotonic() - self._prog_sent_at < COOLDOWN:
            self._prog_schedule_recheck()
            return
        data = self._prog_correction()
        if not data:
            self._prog_last, self._prog_repeats = None, 0
            return
        if data == self._prog_last:
            self._prog_repeats += 1
            if self._prog_repeats >= MAX_REPEATS:
                if self._prog_repeats == MAX_REPEATS:
                    _LOGGER.warning(
                        "%s: the device does not follow the program (%s); stopped until the "
                        "programs change or the device complies", self.entity_id, data,
                    )
                return
        else:
            self._prog_last, self._prog_repeats = data, 0
        self._prog_sent_at = time.monotonic()
        _LOGGER.debug("%s: program correction %s", self.entity_id, data)
        await self.gw_request(Request(data, tags={TAG}))
        self._prog_schedule_recheck()

    def _prog_schedule_recheck(self) -> None:
        if self._prog_recheck is not None:
            return

        @callback
        def recheck(_now) -> None:
            self._prog_recheck = None
            self.hass.async_create_task(self._prog_enforce())

        self._prog_recheck = async_call_later(self.hass, COOLDOWN, recheck)

    def _prog_cancel_recheck(self) -> None:
        if self._prog_recheck is not None:
            self._prog_recheck()
            self._prog_recheck = None

    # --- user requests -------------------------------------------------------

    def _prog_user(self, request: Request) -> str | None:
        """The user behind a request from a service call, None for anything else."""
        if request.source != SOURCE_REMOTE or request.tags or request.from_device:
            return None
        context, since = self._context, self._context_set
        if context is None or since is None or time.time() - since > CONTEXT_RECENT:
            return None
        return context.user_id

    def _prog_stop_blocked(self) -> bool:
        rules = self._prog_rules()
        position = self.current_cover_position
        if "position" not in rules or position is None:
            return False
        return not rules["position"].holds(position) and self._prog_repeats < MAX_REPEATS

    def _prog_explain(self) -> str:
        parts = [_describe(a, c) for a, c in self._prog_rules().items() if a != "on"]
        return ", ".join(parts) or "kurala aykırı"

    async def _prog_inform(self, user_id: str, text: str, confirm: bool = False) -> None:
        """A popup on the browsers of the user whose request was adjusted or ignored."""
        person = next(
            (s.entity_id for s in self.hass.states.async_all("person")
             if s.attributes.get("user_id") == user_id),
            None,
        )
        if person is None or not self.hass.services.has_service("browser_mod", "popup"):
            _LOGGER.info("%s: no browser to tell user %s: %s", self.entity_id, user_id, text)
            return
        state = self.hass.states.get(self.entity_id)
        name = (state.attributes.get("friendly_name") if state else None) or self.entity_id
        programs = ", ".join(p["summary"] for p in self._prog_active if p["summary"]) or "program"
        data: dict[str, Any] = {
            "user_id": [person],
            "title": "Program",
            "content": f"{name}: {text} ({programs}).",
            "tag": f"gungors_program_{self.entity_id}",
            "timeout": int(POPUP * 1000),
        }
        if confirm:
            data["content"] += f" Yine de uygularsan {int(SUSPEND // 60)} dk sonra kurala dönecek."
            data["right_button"] = "Yine de uygula"
            data["right_button_action"] = {
                "service": f"{DOMAIN}.program_allow",
                "data": {"entity_id": self.entity_id},
            }
        try:
            await self.hass.services.async_call("browser_mod", "popup", data, blocking=False)
        except Exception as err:  # noqa: BLE001  (a popup must never break a request)
            _LOGGER.warning("%s: program popup failed: %s", self.entity_id, err)

    # --- rules per domain ----------------------------------------------------

    def _prog_rules(self) -> dict[str, Constraint]:
        """The limits plus what the enforced presets imply, of what the entity supports."""
        rules = self._prog_limits()
        if not rules:
            return {}
        domain = self._prog_domain
        enforced = rules.pop(PRESET_ATTRS[domain], None)
        if enforced is not None:
            for attr, constraint in self._prog_enforced(tuple(enforced.options or ())).items():
                rules[attr] = constraint
        return {a: c for a, c in rules.items() if self._prog_supports(a)}

    def _prog_enforced(self, names: tuple[str, ...]) -> dict[str, Constraint]:
        """The constraints that keep the domain at these presets (their values now)."""
        presets = self._prog_presets or self._prog_translate()
        domain = self._prog_domain
        result: dict[str, Constraint] = {}

        def fixed(attr: str, value: Any) -> None:
            if attr == "color":
                result[attr] = Constraint(options=(tuple(value),))
            elif attr in ("on", "hvac_mode"):
                result[attr] = Constraint(eq=value)
            else:
                result[attr] = Constraint(min=float(value), max=float(value))

        if domain == "light":
            if set(names) == {"off"}:
                for attr, value in presets.get("off", {}).items():
                    fixed(attr, value)
                return result
            if "off" not in names:
                fixed("on", True)
            for name in names:
                if name == "off":
                    continue
                for attr, value in presets.get(name, {}).items():
                    if attr != "on":
                        fixed(attr, value)
            return result
        if len(set(names)) != 1:
            return result  # climate off and heat: both allowed
        for attr, value in presets.get(names[0], {}).items():
            fixed(attr, value)
        return result

    def _prog_supports(self, attr: str) -> bool:
        if self._prog_domain != "light" or attr == "on":
            return True
        modes = set(self.supported_color_modes or ())
        if attr == "brightness":
            return bool(modes - {ColorMode.ONOFF})
        if attr == "color":
            return bool(modes & _COLOR_MODES)
        if attr == "color_temp":
            return ColorMode.COLOR_TEMP in modes
        return True

    def _prog_clamp(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """Request data made to follow the rules; None: reject it."""
        rules = self._prog_rules()
        domain = self._prog_domain
        if domain == "light":
            return self._prog_clamp_light(data, rules)
        if domain == "climate":
            return self._prog_clamp_climate(data, rules)
        return self._prog_clamp_cover(data, rules)

    def _prog_correction(self) -> dict[str, Any] | None:
        domain = self._prog_domain
        if domain == "light":
            return self._prog_correct_light()
        if domain == "climate":
            return self._prog_correct_climate()
        return self._prog_correct_cover()

    # light

    def _prog_brightness_pct(self) -> float | None:
        if not self.is_on or self.brightness is None:
            return None
        return self.brightness * 100 / 255

    def _prog_hs(self) -> tuple[float, float] | None:
        """The lit light's colour as hs (a colour temperature too)."""
        if not self.is_on:
            return None
        if self.color_mode == ColorMode.COLOR_TEMP and self.color_temp_kelvin:
            return color_util.color_temperature_to_hs(self.color_temp_kelvin)
        if self.color_mode in _COLOR_MODES and self.hs_color is not None:
            return tuple(self.hs_color)
        return None

    @staticmethod
    def _prog_request_hs(data: dict[str, Any]) -> tuple[float, float] | None:
        """The colour a light request asks for, as hs (None: it asks for none)."""
        try:
            if data.get("hs_color") is not None:
                return tuple(data["hs_color"])
            for key in ("rgb_color", "rgbw_color", "rgbww_color"):
                if data.get(key) is not None:
                    return color_util.color_RGB_to_hs(*list(data[key])[:3])
            if data.get("xy_color") is not None:
                return color_util.color_xy_to_hs(*data["xy_color"])
            if data.get("color_temp_kelvin") is not None:
                return color_util.color_temperature_to_hs(data["color_temp_kelvin"])
            if data.get("color_name") is not None:
                return color_util.color_RGB_to_hs(*color_util.color_name_to_rgb(data["color_name"]))
            if data.get("white") is not None:
                return (0.0, 0.0)
        except (TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _prog_color_ok(options: tuple[Any, ...], hs: tuple[float, float] | None) -> bool:
        return hs is not None and any(
            _hs_close(color_util.color_RGB_to_hs(*o), hs) for o in options
        )

    def _prog_clamp_light(
        self, data: dict[str, Any], rules: dict[str, Constraint]
    ) -> dict[str, Any] | None:
        transition = {"transition": data["transition"]} if "transition" in data else {}
        if "on" in rules:
            data["on"] = rules["on"].eq
        brightness = rules.get("brightness")
        if not data.get("on"):
            if "on" not in data:
                return data
            if _floor(brightness) is None:
                # Off keeps only its transition: the rest has no meaning off.
                return {"on": False, **transition}
            data = {"on": True, **transition}  # it can't be turned off: on at its floor
        if brightness is not None:
            given = data.get("brightness")
            current = given * 100 / 255 if given is not None else self._prog_brightness_pct()
            value = _finite(brightness, current if current is not None else _floor(brightness))
            if value is not None and (given is not None or current is None
                                      or not brightness.holds(current)):
                data["brightness"] = max(1, round(value * 255 / 100))
                data.pop("brightness_step", None)
                data.pop("brightness_step_pct", None)
        colour = rules.get("color")
        if colour is not None and colour.options:
            given_hs = self._prog_request_hs(data)
            if given_hs is not None:
                if not self._prog_color_ok(colour.options, given_hs):
                    for key in _COLOR_KEYS:
                        data.pop(key, None)
                    data["rgb_color"] = tuple(_nearest(colour.options, given_hs))
            elif not self._prog_color_ok(colour.options, self._prog_hs()):
                memory = self._prog_memory_now()
                ref = self._prog_hs()
                if ref is None and memory.get("color") is not None:
                    ref = color_util.color_RGB_to_hs(*memory["color"])
                elif ref is None and memory.get("color_temp") is not None:
                    ref = color_util.color_temperature_to_hs(memory["color_temp"])
                data["rgb_color"] = tuple(_nearest(colour.options, ref))
        elif "color_temp" in rules:
            kelvin = rules["color_temp"]
            for key in _COLOR_KEYS:
                if key != "color_temp_kelvin":
                    data.pop(key, None)
            given = data.get("color_temp_kelvin")
            current = given
            if current is None and self.is_on and self.color_mode == ColorMode.COLOR_TEMP:
                current = self.color_temp_kelvin
            value = _finite(kelvin, current)
            if value is not None and (current is None or not kelvin.holds(current)
                                      or given is not None):
                data["color_temp_kelvin"] = int(round(value))
        return data

    def _prog_correct_light(self) -> dict[str, Any] | None:
        rules = self._prog_rules()
        if "on" in rules and self.is_on != rules["on"].eq:
            return self._prog_clamp_light({"on": rules["on"].eq}, rules)
        if not self.is_on:
            if _floor(rules.get("brightness")) is not None:
                return self._prog_clamp_light({"on": True}, rules)
            return None
        wrong = False
        if "brightness" in rules:
            current = self._prog_brightness_pct()
            wrong |= current is not None and not rules["brightness"].holds(current)
        if "color" in rules and rules["color"].options:
            wrong |= not self._prog_color_ok(rules["color"].options, self._prog_hs())
        elif "color_temp" in rules:
            wrong |= (self.color_mode != ColorMode.COLOR_TEMP
                      or not rules["color_temp"].holds(self.color_temp_kelvin))
        return self._prog_clamp_light({"on": True}, rules) if wrong else None

    # climate

    def _prog_clamp_climate(
        self, data: dict[str, Any], rules: dict[str, Constraint]
    ) -> dict[str, Any] | None:
        if "hvac_mode" in rules and ("hvac_mode" in data or "temperature" in data):
            wanted = HVACMode(rules["hvac_mode"].eq)
            if data.get("hvac_mode", self._gw_hvac_mode) != wanted:
                data["hvac_mode"] = wanted
        temperature = rules.get("temperature")
        mode = data.get("hvac_mode", self._gw_hvac_mode)
        if mode == HVACMode.OFF:
            floor = _floor(temperature)
            if floor is not None and "hvac_mode" in data:
                # It can't be turned off: heating at its floor.
                data["hvac_mode"] = HVACMode.HEAT
                data["temperature"] = floor
                return data
            data.pop("temperature", None)
            return data or None
        if temperature is not None:
            given = data.get("temperature")
            current = given if given is not None else self.target_temperature
            if given is not None or (current is not None and not temperature.holds(current)):
                value = _finite(temperature, current)
                if value is not None:
                    data["temperature"] = value
        return data or None

    def _prog_correct_climate(self) -> dict[str, Any] | None:
        rules = self._prog_rules()
        data: dict[str, Any] = {}
        if "hvac_mode" in rules and self._gw_hvac_mode != rules["hvac_mode"].eq:
            data["hvac_mode"] = HVACMode(rules["hvac_mode"].eq)
        temperature = rules.get("temperature")
        mode = data.get("hvac_mode", self._gw_hvac_mode)
        if mode == HVACMode.OFF and (floor := _floor(temperature)) is not None:
            return {"hvac_mode": HVACMode.HEAT, "temperature": floor}
        if mode == HVACMode.HEAT and temperature is not None:
            current = self.target_temperature
            if current is None or not temperature.holds(current):
                value = _finite(temperature, current)
                if value is not None:
                    data["temperature"] = value
        return data or None

    # cover

    def _prog_clamp_cover(
        self, data: dict[str, Any], rules: dict[str, Constraint]
    ) -> dict[str, Any] | None:
        if "position" not in rules:
            return data
        if data.get("stop"):
            return None  # a stop could leave the allowed range (user stops: see gw_request)
        if data.get("position") is not None:
            data["position"] = int(round(rules["position"].clamp(float(data["position"]))))
        return data

    def _prog_correct_cover(self) -> dict[str, Any] | None:
        rules = self._prog_rules()
        position = self.current_cover_position
        if "position" not in rules or position is None:
            return None
        if self.is_opening or self.is_closing or rules["position"].holds(position):
            return None
        return {"position": int(round(rules["position"].clamp(float(position))))}

    # --- restore / state -----------------------------------------------------

    def gw_restore(self, last: State | None, extra: dict[str, Any]) -> None:
        super().gw_restore(last, extra)
        own = extra.get(KEY)
        self._prog_active = []
        self._prog_window = None
        self._prog_preheat_last = None
        self._prog_selected = None
        self._prog_memory_data = {}
        self._prog_top = self._prog_class_top = None
        if not isinstance(own, dict):
            return
        selected = own.get("selected")
        if isinstance(selected, str):
            # gungors 2 names: climate `heat` is `on`; a cover's `savecost` is gone.
            selected = {"heat": "on", "savecost": None}.get(selected, selected)
            self._prog_selected = selected
        memory = own.get("memory")
        if not isinstance(memory, dict):
            # gungors before 3.22 kept one memory per layer: the top layer's that has one wins
            memories = own.get("memories")
            memory = {}
            if isinstance(memories, dict):
                for saved in memories.values():
                    if isinstance(saved, dict) and saved:
                        memory = saved
        self._prog_memory_data = {
            k: tuple(v) if k == "color" and isinstance(v, list) else v
            for k, v in memory.items()
            if k in ("brightness", "color", "color_temp", "temperature")
        }
        if isinstance(own.get("top"), str):
            self._prog_top = own["top"]
        if isinstance(own.get("class_top"), str):
            self._prog_class_top = own["class_top"]
        window = own.get("window")
        if isinstance(window, dict) and {"uid", "at", "rules", "target"} <= set(window):
            try:
                window["rules"] = {
                    a: _restored(c) for a, c in window["rules"].items() if a in PREHEAT_ATTRS
                }
                self._prog_window = window
            except (TypeError, AttributeError):
                pass
        if isinstance(own.get("preheat_last"), dict):
            self._prog_preheat_last = own["preheat_last"]

    def gw_save(self) -> dict[str, Any]:
        data = super().gw_save()
        own: dict[str, Any] = {
            "selected": self._prog_selected, "top": self._prog_top, "class_top": self._prog_class_top,
        }
        if self._prog_memory_data:
            own["memory"] = {
                k: list(v) if isinstance(v, tuple) else v for k, v in self._prog_memory_data.items()
            }
        if self._prog_window is not None:
            window = dict(self._prog_window)
            window["rules"] = {a: _constraint_fields(c) for a, c in window["rules"].items()}
            own["window"] = window
        if self._prog_preheat_last is not None:
            own["preheat_last"] = self._prog_preheat_last
        data[KEY] = own
        return data

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(super().extra_state_attributes or {})
        attrs[ATTR_PROGRAM] = [
            {
                "uid": p["uid"],
                "summary": p["summary"],
                "start": p["start"],
                "end": p["end"],
                "rules": {NAMES[a]: _shown(a, c) for a, c in p["rules"].items()},
                **({"preheat": True} if p.get("preheat") else {}),
            }
            for p in self._prog_active
        ]
        attrs["preset"] = self._prog_selected
        attrs["layer"] = self._prog_top
        attrs["presets"] = presets_shown(self._prog_domain, self._prog_presets)
        attrs["is_off"] = self.gw_at_off()
        if self._prog_suspended is not None:
            attrs["program_suspended"] = self._prog_suspended["until"].isoformat()
        if self._prog_preheat_conf() is not None:
            attrs["preheat"] = self._prog_plan
            attrs["preheat_last"] = self._prog_preheat_last
        if self._prog_cp_plan is not None and self._prog_plan is None:
            attrs["preheat"] = self._prog_cp_plan
        return attrs
