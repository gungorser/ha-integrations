"""The default classes in use: presets, limits and events per entity.

The classes YAML (classes.py) is `gungors: defaults:` in the YAML config (ha-configs
gungors.yaml); without it the built-in `defaults.yaml`. The user's values for the fields of the fixed
classes (and the house-wide fields) are the entry option `fields`:
`{"": {wakeup_time: "07:00"}, "global": {heat: cozy}}`.

An entity's stack, bottom first: one instance of each `ui: fixed` class (target
all), then the active program instances that target it (calendar.program, by
start). The top of the stack gives the entity its presets, limits and events
(features/program.py).

The manager tells its listeners when the result may have changed (`None`: the
classes, the fields, a minute passed for templates on states) and when the sun
rises or sets (`on_morning`, `on_evening`).
"""
from __future__ import annotations

from collections.abc import Callable
import datetime
import inspect
import json
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.template import Template

from .classes import SAME_AXIS, Config, Instance, Resolved, Resolver, matches, parse_config
from .const import DOMAIN
from .rules import is_template

_LOGGER = logging.getLogger(__name__)

DATA_DEFAULTS = "defaults"
SUN = "sun.sun"
# What a template reads as `program` without one (a fixed layer): far from both edges.
NO_PROGRAM = {"elapsed_hours": 1.0e9, "remaining_hours": 1.0e9}
MAX_HOPS = 8
# Templates on states (a cover by the sun and the season) are checked this often.
CHECK_EVERY = datetime.timedelta(minutes=1)
BUILTIN_TEXT = (Path(__file__).parent / "defaults.yaml").read_text(encoding="utf-8")
# Internal axis -> Home Assistant name (attributes, the card).
_SHOWN = {
    "on": "state", "hvac_mode": "state", "brightness": "brightness_pct", "color": "rgb_color",
    "color_temp": "color_temp_kelvin", "temperature": "temperature", "position": "current_position",
}


def is_classes(text: str | None) -> bool:
    """Whether a defaults text is classes YAML (gungors 3), not the older chain (a list)."""
    if not text or not str(text).strip():
        return False
    try:
        return bool(parse_config(text).classes)
    except vol.Invalid as err:
        _LOGGER.error("gungors defaults are not valid classes, the built-in ones apply: %s", err)
        return False


@callback
def async_get_defaults(hass: HomeAssistant) -> DefaultsManager:
    data = hass.data.setdefault(DOMAIN, {})
    if DATA_DEFAULTS not in data:
        data[DATA_DEFAULTS] = DefaultsManager(hass)
    return data[DATA_DEFAULTS]


async def async_validate(hass: HomeAssistant, text: str | None) -> Config:
    """Parse the classes and work out one instance of each class; raise vol.Invalid."""
    config = parse_config(text if text and str(text).strip() else BUILTIN_TEXT)
    resolver = Resolver(config, _renderer(hass))
    for name, cls in config.classes.items():
        if cls.mixin is not None:
            continue
        try:
            resolver.resolve(Instance(name, name))
        except (vol.Invalid, TemplateError) as err:
            raise vol.Invalid(f"class {name}: {err}") from err
    return config


def _renderer(hass: HomeAssistant) -> Callable[[str, dict[str, Any]], Any]:
    def render(text: str, variables: dict[str, Any]) -> Any:
        return Template(text, hass).async_render(variables, parse_result=True)

    return render


class DefaultsManager:
    """The classes, the fixed instances, and the stack of each entity."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.config: Config = parse_config(BUILTIN_TEXT)
        self.resolver = Resolver(self.config, _renderer(hass))
        self.fields: dict[str, dict[str, Any]] = {}
        self.ready = False
        self.text: str = BUILTIN_TEXT
        self.source: str | None = None
        self._cache: dict[str, Resolved] = {}
        self._listeners: list[tuple[Callable[..., None], bool]] = []
        self._unsubs: list[CALLBACK_TYPE] = []

    # --- listeners -----------------------------------------------------------

    @callback
    def add_listener(self, listener: Callable[..., None]) -> CALLBACK_TYPE:
        """`listener(event)`: None when the result may have changed, else a sun event
        (`on_morning`, `on_evening`). A listener without an argument gets only changes."""
        try:
            takes = bool(inspect.signature(listener).parameters)
        except (TypeError, ValueError):
            takes = False
        item = (listener, takes)
        self._listeners.append(item)

        def remove() -> None:
            if item in self._listeners:
                self._listeners.remove(item)

        return remove

    def _notify(self, event: str | None = None) -> None:
        for listener, takes in list(self._listeners):
            try:
                if takes:
                    listener(event)
                elif event is None:
                    listener()
            except Exception:  # noqa: BLE001  (one entity must not stop the others)
                _LOGGER.exception("defaults listener failed")

    # --- setup ---------------------------------------------------------------

    async def async_set(self, text: str | None, fields: dict[str, Any] | None = None) -> None:
        """Take (new) classes and field values; invalid classes keep the built-in ones."""
        source = text
        try:
            config = await async_validate(self.hass, text)
        except vol.Invalid as err:
            _LOGGER.error("gungors defaults are invalid, the built-in ones apply: %s", err)
            text = None
            config = await async_validate(self.hass, None)
        self._stop()
        self.config = config
        self.resolver = Resolver(config, _renderer(self.hass))
        self.fields = {str(k): dict(v) for k, v in (fields or {}).items() if isinstance(v, dict)}
        self._cache.clear()
        self.text = text if text and text.strip() else BUILTIN_TEXT
        self.source = source
        self._unsubs.append(async_track_state_change_event(self.hass, [SUN], self._sun_changed))
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, CHECK_EVERY))
        self.ready = True
        self._notify()

    @callback
    def async_stop(self) -> None:
        self._stop()

    def _stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _sun_changed(self, event: Event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is None or new is None or old.state == new.state:
            return
        self._notify()
        if new.state == "above_horizon" and old.state == "below_horizon":
            self._notify("on_morning")
        elif new.state == "below_horizon" and old.state == "above_horizon":
            self._notify("on_evening")

    @callback
    def _tick(self, _now: Any) -> None:
        self._notify()

    # --- resolution ----------------------------------------------------------

    def resolve(self, instance: Instance) -> Resolved:
        key = json.dumps(
            [instance.name, instance.klass, instance.fields], sort_keys=True, default=str
        )
        found = self._cache.get(key)
        if found is None:
            found = self.resolver.resolve(instance, self.fields)
            self._cache[key] = found
        return found

    def fixed(self) -> list[Resolved]:
        """One instance of each fixed class, in class order (the bottom of every stack)."""
        return [self.resolve(Instance(name, name)) for name in self.config.offered("fixed")]

    def house_fields(self) -> dict[str, Any]:
        """The house's time fields ({name: "HH:MM"}): the time fields of the fixed classes
        (the `home_times` mixin of global) and the old house-wide `fields:`."""
        values = {name: f.default for name, f in self.config.fields.items()}
        values.update(self.fields.get("", {}))
        for name in self.config.offered("fixed"):
            resolved = self.resolve(Instance(name, name))
            for cls in resolved.chain:
                for key, spec in self.config.classes[cls].fields.items():
                    if spec.asked and "time" in (spec.selector or {}) and key in resolved.fields:
                        values[key] = resolved.fields[key]
        return values

    def name(
        self, resolved: Resolved, domain: str, preset: str, program: dict[str, Any] | None = None,
    ) -> str | None:
        """The preset an alias stands for in this class (`on` -> `warm`), following aliases
        and templates; a preset or a combination is itself. None when it can't be worked out.
        Another layer may give the same alias another meaning, so a name chosen in one class
        and applied while another is on top must be resolved first."""
        name = str(preset).strip()
        for _ in range(MAX_HOPS):
            if "+" in name:
                return name
            alias = resolved.aliases.get(domain, {}).get(name)
            if alias is None:
                return name
            if is_template(alias):
                try:
                    alias = str(self.resolver.render(
                        alias, {"fields": resolved.fields, "program": program or NO_PROGRAM}
                    )).strip()
                except (TemplateError, TypeError, ValueError) as err:
                    _LOGGER.warning("%s preset %s can't be worked out: %s", domain, name, err)
                    return None
            if alias == name:
                return name
            name = alias
        _LOGGER.warning("%s preset %s: its aliases loop", domain, preset)
        return None

    def values(
        self, resolved: Resolved, domain: str, preset: str,
        program: dict[str, Any] | None = None, _hops: int = 0,
    ) -> dict[str, Any] | None:
        """A preset's values now, internal names; None when it can't be worked out.

        Built-in: light on {on: True}, off {on: False}; climate on {hvac_mode: heat},
        off {hvac_mode: off}; cover on {position: 100}, off {position: 0}. A name may be an
        alias (a preset name or a template that gives one, read with `fields` and `program`:
        `elapsed_hours`, `remaining_hours`) or a combination `a+b` (left to right).
        """
        preset = str(preset).strip()
        if _hops > MAX_HOPS:
            _LOGGER.warning("%s preset %s: its aliases loop", domain, preset)
            return None
        if "+" in preset:
            return self._combined(resolved, domain, preset, program, _hops)
        if domain == "light":
            base: dict[str, Any] = {"on": preset != "off"}
        elif domain == "climate":
            base = {"hvac_mode": "off" if preset == "off" else "heat"}
        else:
            base = {}
        alias = resolved.aliases.get(domain, {}).get(preset)
        if alias is not None:
            if is_template(alias):
                try:
                    alias = str(self.resolver.render(
                        alias, {"fields": resolved.fields, "program": program or NO_PROGRAM}
                    )).strip()
                except (TemplateError, TypeError, ValueError) as err:
                    _LOGGER.warning("%s preset %s can't be worked out: %s", domain, preset, err)
                    return None
            if alias != preset:
                return self.values(resolved, domain, alias, program, _hops + 1)  # e.g. climate off = frost
        if preset in ("on", "off"):
            if domain == "cover":
                base = {"position": 100.0 if preset == "on" else 0.0}
            return base
        attrs = resolved.presets.get(domain, {}).get(preset)
        if attrs is None:
            return None
        try:
            values = self.resolver.values(domain, attrs, {"fields": resolved.fields, "program": program or NO_PROGRAM})
        except (vol.Invalid, TemplateError, TypeError, ValueError) as err:
            _LOGGER.warning("%s preset %s can't be worked out: %s", domain, preset, err)
            return None
        return {**base, **values}

    def _combined(
        self, resolved: Resolved, domain: str, name: str, program: dict[str, Any] | None, hops: int
    ) -> dict[str, Any] | None:
        """`full+color`: each part worked out first, then merged left to right; a later colour
        (rgb, kelvin) replaces an earlier one. A part that is `off` makes the whole `off`."""
        parts = [p.strip() for p in name.split("+")]
        found = [self.values(resolved, domain, part, program, hops + 1) for part in parts]
        if any(v is None for v in found):
            return None
        if "off" in parts:
            return self.values(resolved, domain, "off", program, hops + 1)
        merged: dict[str, Any] = {}
        for values in found:
            for key, value in (values or {}).items():
                same = SAME_AXIS.get(key)
                if same:
                    for other in [k for k in merged if SAME_AXIS.get(k) == same]:
                        merged.pop(other)
                merged[key] = value
        return merged

    def applies(self, target: tuple[str, ...], entity_id: str) -> bool:
        areas = ar.async_get(self.hass)
        names: dict[str, str] = {}
        for item in target:
            if "." in item:
                continue
            found = areas.async_get_area(item) or areas.async_get_area_by_name(item)
            if found is not None:
                names[item] = found.id
        return matches(target, entity_id, _area_of(self.hass, entity_id), names)


def _area_of(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    if entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        return device.area_id if device is not None else None
    return None


def presets_shown(domain: str, presets: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Preset values with Home Assistant's names (attributes, the card)."""
    result: dict[str, dict[str, Any]] = {}
    for preset, values in presets.items():
        shown: dict[str, Any] = {}
        for attr, value in values.items():
            if attr == "on":
                value = "on" if value else "off"
            elif isinstance(value, tuple):
                value = list(value)
            shown[_SHOWN.get(attr, attr)] = value
        result[preset] = shown
    return result


def field_form(name: str, spec: Any, default: Any) -> dict[str, Any]:
    """One field for a form, in Home Assistant's field schema: the selector goes to the
    frontend as it is (an empty config stays `{boolean: {}}`)."""
    item: dict[str, Any] = {"name": name, "default": default, "selector": dict(spec.selector or {})}
    for key in ("description", "required", "advanced", "example"):
        value = getattr(spec, key)
        if value:
            item[key] = value
    if spec.name:
        item["label"] = spec.name
    if spec.visibility:
        item["visibility"] = dict(spec.visibility)
    return item


def mixin_fields(config: Config, klass: str) -> dict[str, Any]:
    """The asked fields of the mixins of a class ({name: Field})."""
    result: dict[str, Any] = {}
    for cls in config.classes.values():
        if klass in (cls.mixin or ()):
            result.update({k: v for k, v in cls.fields.items() if v.asked})
    return result


def class_forms(manager: DefaultsManager) -> dict[str, Any]:
    """What a UI asks: the house-wide fields, each fixed class's own fields (Configure)
    and each program class's asked fields (the program card), with defaults."""
    config = manager.config
    times = manager.house_fields()
    house = [
        field_form(name, f, times.get(name))
        for name, f in config.fields.items() if f.asked
    ]
    fixed: dict[str, list[dict[str, Any]]] = {}
    for name in config.offered("fixed"):
        resolved = manager.resolve(Instance(name, name))
        fixed[name] = [
            field_form(key, spec, resolved.fields.get(key))
            for key, spec in config.classes[name].fields.items() if spec.asked
        ]
    # each mixin of a fixed class is its own group in Configure (home times, cover insulation, ...)
    mixins: dict[str, dict[str, Any]] = {}
    for cls in config.classes.values():
        if any(config.classes[o].ui == "fixed" for o in cls.mixin or ()):
            owner = next(o for o in cls.mixin if config.classes[o].ui == "fixed")
            values = manager.resolve(Instance(owner, owner)).fields
            items = [
                field_form(key, spec, values[key] if key in values else spec.default)
                for key, spec in cls.fields.items() if spec.asked
            ]
            if items:
                mixins[cls.name] = {"owner": owner, "fields": items}
    # the times of the fixed classes (the home_times mixin) are house fields too: the program
    # card offers them as start/end
    for items in [*fixed.values(), *(m["fields"] for m in mixins.values())]:
        house += [i for i in items if "time" in i["selector"] and all(h["name"] != i["name"] for h in house)]
    programs: dict[str, list[dict[str, Any]]] = {}
    for name in config.offered("program"):
        resolved = manager.resolve(Instance(name, name))
        specs: dict[str, Any] = {}
        for cls in resolved.chain:
            specs.update({k: v for k, v in config.classes[cls].fields.items() if v.asked})
        programs[name] = [
            field_form(key, specs[key], resolved.fields.get(key))
            for key in resolved.asked if key in specs
        ]
        # fields of the class's mixins that are off now (asked once a checkbox adds them)
        for mixin in mixin_fields(config, name).items():
            key, spec = mixin
            if key not in specs:
                programs[name].append(field_form(key, spec, spec.default))
    return {"house": house, "fixed": fixed, "mixins": mixins, "programs": programs}
