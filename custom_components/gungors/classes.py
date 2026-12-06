"""Default classes: what a device does by default, and what it may do.

The developer writes classes in YAML; the user makes instances of them (fixed
ones in Configure, program ones in the program menu / calendar)::

    fields:                      # house-wide fields (times), no class
      wakeup_time: {default: "07:00", selector: {time: {}}}
    classes:
      global:
        ui: fixed                # one built-in instance, target all
        fields:
          heat: {default: cozy, selector: {select: {options: ['off', warm, cozy, rest, frost]}}}
        defaults:                # presets: static values per domain
          climate: {cozy: {temperature: 21}}
        events:
          on_entry: {climate: "{{ fields.heat }}"}
      bedroom:
        ui: program              # offered in the program menu
        base: "{{ ['global'] + (['nightlight'] if fields.nightlight else []) }}"
        fields:
          heat: {default: inherit, selector: {select: {options: ['off', warm, cozy, rest, frost]}}}
          nightlight: {default: false, selector: {boolean: {}}}
        limits:
          light: {brightness_pct: {max: dim}, rgb_color: [night]}
      nightlight:
        mixin: bedroom           # never offered; added by a class's base
        events: {on_entry: {light: nightlamp}}

Rules:

- `base` is a class name, a list, or a template building the list from the
  class's fields. A mixin comes after the class that adds it (it refines it);
  any other base before it. Each class appears once (the first place wins).
- Fields: `default: inherit` takes the value of the same field in a base; a
  plain value in a subclass fixes the field (it is not asked). Templates see
  `fields` (all field values, house-wide ones too). A default may be a template: it sees
  `global` (the global class's field values) and `fields` (the ones before it), so a program
  class's field starts at the house value (`default: "{{ global.heat_preset }}"`).
- A preset name in an event may combine presets: `full+color` (left to right; the right one
  wins on one axis). Aliases are worked out when used, so a template may read `program`
  (`elapsed_hours`, `remaining_hours` of the program on top).
- `defaults` has two parts per domain, `constants` and `variables`. A name is a preset (a
  mapping of attributes) or an alias (a preset name, or a template that gives one:
  `'on': "{{ fields.heat_preset }}"`). A constant is never overridden: a later class giving
  the same constant name is ignored, with a warning. A variable is overridden by the most
  derived class (a mixin counts as more derived than the class it refines). When a constant
  and a variable of one domain have the same name, the variable wins. `on` and `off` are
  built in for every domain; a class may only give them as aliases.
- Limits: per axis, the most derived class wins; `min`/`max` and colour lists
  may name presets (`max: dim`).
- Events: merged per domain, the most derived class wins; `null` disables an
  event (all its domains) or one domain of it. A value is a preset name, a list
  (cycle through it) or a template; `on_after_start`/`on_before_end` also take
  `hours`.

Attributes are kept with the short internal keys of rules.py (`brightness`,
`color`, `color_temp`, `temperature`, `position`). Equivalent Home Assistant
names are one axis: brightness/brightness_pct, rgb/hs/xy/color_temp_kelvin.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import logging
import re
from typing import Any

import voluptuous as vol
import yaml

from homeassistant.helpers.selector import SELECTORS as HA_SELECTORS
from homeassistant.util import color as color_util

from .rules import _color, is_template

_LOGGER = logging.getLogger(__name__)

DOMAINS = ("light", "climate", "cover")
# Domains that only an event names, with only the built-in on/off (no presets, limits or
# fields): `camera: 'on'` in on_sync turns the house's cameras on (program.py).
EVENT_DOMAINS = ("camera",)
UI = ("fixed", "program")
BUILTIN_PRESETS = ("on", "off")
EVENTS = (
    "on_entry", "on_single", "on_double", "on_hold", "on_emergency",
    "on_morning", "on_evening", "on_after_start", "on_before_end", "on_preheat", "on_sync",
)
TIMED_EVENTS = ("on_after_start", "on_before_end")
# on_preheat: the climate preset of the program's on_entry (or `climate: <preset>`) is reached
# by its start; `rate` in degrees per hour (needed), `hours` the longest lead (default 3).
PREHEAT_EVENT = "on_preheat"
# Events the user's gestures raise (the button feature); the others come from the engine.
GESTURES = ("on_single", "on_double", "on_hold", "on_emergency")
INHERIT = "inherit"
# Fields renamed in 3.10: values the user saved under the old name still count.
RENAMES = {"heat_preset": "heat", "color_preset": "light"}
_MISSING = object()


class _House(dict):
    """The global class's field values as `global` in a default template; before the chain
    reaches global (a class seen alone) every name is empty, which gives `inherit`."""

    def __missing__(self, key: str) -> str:
        return ""
CLASS_KEYS = {"ui", "mixin", "base", "fields", "defaults", "limits", "events", "away"}
AWAY = ("skip", "run")

# Home Assistant attribute names -> (internal axis, converter to the internal value).
_AXES: dict[str, dict[str, str]] = {
    "light": {
        "brightness_pct": "brightness", "brightness": "brightness",
        "rgb_color": "color", "hs_color": "color", "xy_color": "color",
        "color_temp_kelvin": "color_temp",
    },
    "climate": {"temperature": "temperature"},
    "cover": {"current_position": "position", "position": "position"},
}
# Axes that are one dimension (a limit on one is checked against the other).
SAME_AXIS = {"color": "colour", "color_temp": "colour"}


def _name(value: Any) -> str:
    # YAML 1.1 reads bare on/off as booleans.
    if value is True:
        return "on"
    if value is False:
        return "off"
    return str(value)


def convert(domain: str, key: str, value: Any) -> tuple[str, Any]:
    """An HA attribute and value -> internal axis and value (templates stay text)."""
    key = _name(key)
    axis = _AXES.get(domain, {}).get(key)
    if axis is None:
        raise vol.Invalid(
            f"{domain}: unknown attribute '{key}' (known: {', '.join(_AXES.get(domain, {}))})"
        )
    if is_template(value):
        return axis, value
    if key == "brightness":
        return axis, round(float(value) * 100 / 255, 1)
    if key == "rgb_color":
        return axis, _color(value)
    if key == "hs_color":
        return axis, tuple(color_util.color_hs_to_RGB(float(value[0]), float(value[1])))
    if key == "xy_color":
        return axis, tuple(color_util.color_xy_to_RGB(float(value[0]), float(value[1])))
    try:
        return axis, float(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid(f"{domain} {key}: a number, not {value!r}") from err


@dataclass
class Field:
    """A class field in Home Assistant's own field schema (as in a script's `fields:`):
    name, description, required, advanced, example, default and a selector. A plain value
    instead of a mapping fixes the field (selector None: it is not asked)."""

    default: Any = None
    selector: dict[str, Any] | None = None  # None: fixed by a plain value
    name: str | None = None
    description: str | None = None
    required: bool = False
    advanced: bool = False
    example: Any = None
    # shown only while the other fields have these values: {field: value | [values]}
    visibility: dict[str, Any] | None = None

    @property
    def asked(self) -> bool:
        return self.selector is not None


@dataclass
class Klass:
    name: str
    ui: str | None = None
    mixin: tuple[str, ...] | None = None  # the classes it refines (the program classes that offer it)
    base: Any = None  # str, list or template text
    fields: dict[str, Field] = field(default_factory=dict)
    constants: dict[str, dict[str, Any]] = field(default_factory=dict)  # domain > name > attrs | alias
    variables: dict[str, dict[str, Any]] = field(default_factory=dict)  # domain > name > attrs | alias
    limits: dict[str, dict[str, Any]] = field(default_factory=dict)  # domain > HA key > limit
    events: dict[str, Any] = field(default_factory=dict)  # event > None | {domain: value | None, hours}
    away: str = "skip"  # Away mode: `skip` programs are switched off, `run` ones keep running


@dataclass
class Config:
    fields: dict[str, Field] = field(default_factory=dict)  # house-wide
    classes: dict[str, Klass] = field(default_factory=dict)

    def offered(self, ui: str) -> list[str]:
        return [name for name, cls in self.classes.items() if cls.ui == ui]


@dataclass
class Instance:
    name: str
    klass: str
    target: tuple[str, ...] = ()  # area ids/names and entity ids; () = all
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class Limit:
    min: float | None = None
    max: float | None = None
    options: tuple[Any, ...] | None = None  # colours (rgb) or kelvins

    def holds(self, value: Any) -> bool:
        if self.options is not None:
            return value in self.options
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        return (self.min is None or number >= self.min - 0.25) and (
            self.max is None or number <= self.max + 0.25
        )

    def clamp(self, value: float) -> float:
        if self.min is not None:
            value = max(value, self.min)
        if self.max is not None:
            value = min(value, self.max)
        return value


@dataclass
class Resolved:
    """An instance's class, worked out: what the top of a stack gives an entity."""

    instance: Instance
    chain: list[str]
    fields: dict[str, Any]
    asked: list[str]
    presets: dict[str, dict[str, dict[str, Any]]]  # domain > preset > HA key > value (templates as text)
    limits: dict[str, dict[str, Limit]]  # domain > axis > limit
    events: dict[str, dict[str, Any]]  # event > domain > value (+ "hours")
    warnings: list[str] = field(default_factory=list)
    aliases: dict[str, dict[str, str]] = field(default_factory=dict)  # domain > name > preset name | template
    combos: dict[str, list[str]] = field(default_factory=dict)  # domain > `a+b` names the events use

    def preset_names(self, domain: str) -> list[str]:
        names = [*BUILTIN_PRESETS, *self.presets.get(domain, {}), *self.aliases.get(domain, {}),
                 *self.combos.get(domain, [])]
        return list(dict.fromkeys(names))

    def event(self, name: str, domain: str) -> Any:
        """The event's value for a domain, None when not defined."""
        return (self.events.get(name) or {}).get(domain)


# --- parsing -------------------------------------------------------------------


SELECTORS = set(HA_SELECTORS)
FIELD_KEYS = {"name", "description", "required", "advanced", "example", "default", "selector", "visibility"}


def _allowed(spec: Field, value: Any) -> bool:
    """A value a user saved earlier may no longer be an option of its select (a list that
    was narrowed): it is ignored and the default applies."""
    select = (spec.selector or {}).get("select")
    options = select.get("options") if isinstance(select, dict) else None
    if not options or select.get("multiple"):
        return True
    return value in [o.get("value") if isinstance(o, dict) else o for o in options]


def _fields(owner: str, data: Any) -> dict[str, Field]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise vol.Invalid(f"{owner}: fields is a mapping of name: {{default, selector, ...}}")
    result: dict[str, Field] = {}
    for name, spec in data.items():
        name = str(name)
        if isinstance(spec, dict) and ("selector" in spec or "default" in spec):
            unknown = set(map(str, spec)) - FIELD_KEYS
            if unknown:
                raise vol.Invalid(
                    f"{owner}: field {name}: unknown keys {', '.join(sorted(unknown))}"
                    f" (Home Assistant's: {', '.join(sorted(FIELD_KEYS))})"
                )
            selector = spec.get("selector")
            if isinstance(selector, str):
                # `selector: boolean` is `{boolean: {}}`: Home Assistant drops empty mappings
                # from package YAML (`{boolean: {}}` would arrive as `{}`)
                selector = {selector: {}}
            if selector is not None:
                if not isinstance(selector, dict) or len(selector) != 1:
                    raise vol.Invalid(
                        f"{owner}: field {name}: selector is one Home Assistant selector (a mapping or its name;"
                        " an empty `{boolean: {}}` is dropped by package YAML: write `selector: boolean`)"
                    )
                kind = next(iter(selector))
                if kind not in SELECTORS:
                    raise vol.Invalid(f"{owner}: field {name}: unknown selector '{kind}'")
                selector = {kind: selector[kind] if selector[kind] is not None else {}}
            visibility = spec.get("visibility")
            if visibility is not None and (
                not isinstance(visibility, dict) or not all(isinstance(k, str) for k in visibility)
            ):
                raise vol.Invalid(f"{owner}: field {name}: visibility is a mapping of field: value (or list of values)")
            result[name] = Field(
                spec.get("default"), selector, spec.get("name"), spec.get("description"),
                bool(spec.get("required", False)), bool(spec.get("advanced", False)),
                spec.get("example"), dict(visibility) if visibility else None,
            )
        else:
            result[name] = Field(spec, None)  # a plain value fixes the field
    return result


def _table(name: str, data: Any) -> dict[str, dict[str, Any]]:
    """`domain: {name: attributes | alias}` of constants or variables."""
    result: dict[str, dict[str, Any]] = {}
    for domain, presets in (data or {}).items():
        if domain not in DOMAINS:
            raise vol.Invalid(f"class {name}: defaults: unknown domain '{domain}'")
        if not isinstance(presets, dict):
            raise vol.Invalid(f"class {name}: defaults {domain}: a mapping of preset: values")
        for preset, values in presets.items():
            preset = _name(preset)
            if "+" in preset:
                raise vol.Invalid(f"class {name}: {domain} {preset}: a name has no +")
            if isinstance(values, str):
                # an alias: a preset name, or a template that gives one (worked out when used);
                # `off: frost` is what the built-in name means for this domain
                result.setdefault(domain, {})[preset] = values
                continue
            if preset in BUILTIN_PRESETS:
                raise vol.Invalid(
                    f"class {name}: {domain} {preset} is built in, not defined (it can be"
                    f" an alias of a preset: `{preset}: <preset>`)"
                )
            if not isinstance(values, dict) or not values:
                raise vol.Invalid(f"class {name}: {domain} {preset}: a mapping of attribute: value")
            parsed: dict[str, Any] = {}
            for key, value in values.items():
                try:
                    axis, _ = convert(domain, key, value)
                except vol.Invalid as err:
                    raise vol.Invalid(f"class {name}: {domain} {preset}: {err.msg}") from err
                if SAME_AXIS.get(axis) and any(SAME_AXIS.get(a) == SAME_AXIS[axis] for a, _ in
                                               [convert(domain, k, v) for k, v in parsed.items()]):
                    raise vol.Invalid(f"class {name}: {domain} {preset}: one colour attribute")
                parsed[_name(key)] = value
            result.setdefault(domain, {})[preset] = parsed
    return result


def _class(name: str, data: Any) -> Klass:
    if not isinstance(data, dict):
        raise vol.Invalid(f"class {name}: a mapping")
    unknown = set(map(str, data)) - CLASS_KEYS
    if unknown:
        raise vol.Invalid(
            f"class {name}: unknown keys {', '.join(sorted(unknown))}"
            f" (known: {', '.join(sorted(CLASS_KEYS))})"
        )
    ui = data.get("ui")
    if ui is not None and ui not in UI:
        raise vol.Invalid(f"class {name}: ui is fixed or program")
    mixin = data.get("mixin")
    if isinstance(mixin, (str, list, tuple)):
        mixin = (mixin,) if isinstance(mixin, str) else tuple(mixin)
        mixin = tuple(map(str, mixin)) or None
    elif mixin is not None:
        raise vol.Invalid(f"class {name}: mixin is a class name or a list of them")
    if mixin is not None and ui is not None:
        raise vol.Invalid(f"class {name}: a mixin has no ui")
    away = data.get("away", "skip")
    if away not in AWAY:
        raise vol.Invalid(f"class {name}: away is skip or run")
    base = data.get("base")
    if base is not None and not isinstance(base, (str, list)):
        raise vol.Invalid(f"class {name}: base is a class, a list or a template")
    raw = data.get("defaults") or {}
    if not isinstance(raw, dict):
        raise vol.Invalid(f"class {name}: defaults is a mapping of constants and variables")
    if {"constants", "variables"} & set(map(str, raw)):
        extra = set(map(str, raw)) - {"constants", "variables"}
        if extra:
            raise vol.Invalid(f"class {name}: defaults: unknown keys {', '.join(sorted(extra))} (constants, variables)")
        constants = _table(name, raw.get("constants"))
        variables = _table(name, raw.get("variables"))
    else:  # the older form, domain > preset: all constants, an alias of a built-in name a variable
        constants, variables = {}, {}
        for domain, items in _table(name, raw).items():
            for preset, value in items.items():
                (variables if isinstance(value, str) else constants).setdefault(domain, {})[preset] = value
    limits: dict[str, dict[str, Any]] = {}
    for domain, axes in (data.get("limits") or {}).items():
        if domain not in DOMAINS or not isinstance(axes, dict):
            raise vol.Invalid(f"class {name}: limits: a mapping of domain: {{attribute: limit}}")
        for key in axes:
            if _name(key) not in _AXES[domain]:
                raise vol.Invalid(f"class {name}: limits {domain}: unknown attribute '{key}'")
        limits[domain] = {_name(k): v for k, v in axes.items()}
    events: dict[str, Any] = {}
    for event, value in (data.get("events") or {}).items():
        if event not in EVENTS:
            raise vol.Invalid(f"class {name}: unknown event '{event}' (known: {', '.join(EVENTS)})")
        if value is None:
            events[event] = None
            continue
        if not isinstance(value, dict):
            raise vol.Invalid(f"class {name}: {event}: a mapping of domain: preset (or null)")
        for key in value:
            extra = ("hours",) if event in TIMED_EVENTS else ("hours", "rate") if event == PREHEAT_EVENT else ()
            if key not in DOMAINS and key not in EVENT_DOMAINS and key not in extra:
                raise vol.Invalid(f"class {name}: {event}: unknown key '{key}'")
            if key in EVENT_DOMAINS and value[key] not in (None, True, False, "on", "off"):
                raise vol.Invalid(f"class {name}: {event}: {key} is 'on' or 'off'")
        if event in TIMED_EVENTS and "hours" not in value:
            raise vol.Invalid(f"class {name}: {event}: needs hours")
        if event == PREHEAT_EVENT and "rate" not in value:
            raise vol.Invalid(f"class {name}: {event}: needs rate")
        events[event] = {k: (list(map(_name, v)) if isinstance(v, list) else
                             _name(v) if isinstance(v, bool) else v) for k, v in value.items()}
    return Klass(
        name, ui, mixin, base,
        _fields(f"class {name}", data.get("fields")), constants, variables, limits, events,
        away,
    )


def parse_config(text: str | dict[str, Any] | None) -> Config:
    """The classes YAML -> Config; raises vol.Invalid."""
    if isinstance(text, dict):
        data = text
    else:
        try:
            data = yaml.safe_load(text or "") or {}
        except yaml.YAMLError as err:
            raise vol.Invalid(f"not valid YAML: {err}") from err
    if not isinstance(data, dict):
        raise vol.Invalid("a mapping with fields and classes")
    unknown = set(map(str, data)) - {"fields", "classes"}
    if unknown:
        raise vol.Invalid(f"unknown keys {', '.join(sorted(unknown))} (known: fields, classes)")
    classes_data = data.get("classes") or {}
    if not isinstance(classes_data, dict):
        raise vol.Invalid("classes is a mapping of name: class")
    config = Config(_fields("fields", data.get("fields")))
    for name, value in classes_data.items():
        config.classes[str(name)] = _class(str(name), value)
    for cls in config.classes.values():
        for owner in cls.mixin or ():
            if owner not in config.classes:
                raise vol.Invalid(f"class {cls.name}: mixin of unknown class '{owner}'")
        if isinstance(cls.base, (str, list)) and not is_template(cls.base):
            for base in [cls.base] if isinstance(cls.base, str) else cls.base:
                if base not in config.classes:
                    raise vol.Invalid(f"class {cls.name}: unknown base '{base}'")
    return config


# --- resolution ----------------------------------------------------------------


def _render(render: Callable[[str, dict[str, Any]], Any], value: Any, variables: dict[str, Any]) -> Any:
    if is_template(value):
        return render(value, variables)
    if isinstance(value, list):
        return [_render(render, v, variables) for v in value]
    return value


class Resolver:
    """Works out instances of a Config."""

    def __init__(self, config: Config, render: Callable[[str, dict[str, Any]], Any]) -> None:
        self.config = config
        self.render = render

    def _bases(self, cls: Klass, values: dict[str, Any]) -> list[str]:
        base = cls.base
        if base is None:
            return []
        # fields of classes not in the chain (yet) have their defaults, so a base template of a
        # class further down (global's, seen from a program class) renders without warnings
        known = {k: (None if f.default == INHERIT or is_template(f.default) else f.default)
                 for c in self.config.classes.values() for k, f in c.fields.items() if f.asked}
        base = _render(self.render, base, {"fields": {**known, **values}})
        if isinstance(base, str):
            base = [b.strip() for b in base.split(",")] if "," in base else [base]
        if not isinstance(base, (list, tuple)):
            raise vol.Invalid(f"class {cls.name}: base gave {base!r}, not a list")
        for name in base:
            if name not in self.config.classes:
                raise vol.Invalid(f"class {cls.name}: unknown base '{name}'")
        return [str(b) for b in base]

    def _linearize(self, name: str, values: dict[str, Any], seen: tuple[str, ...] = ()) -> list[str]:
        if name in seen:
            raise vol.Invalid(f"class {name}: its bases loop ({' > '.join([*seen, name])})")
        cls = self.config.classes[name]
        before: list[str] = []
        after: list[str] = []
        for base in self._bases(cls, values):
            part = self._linearize(base, values, (*seen, name))
            (after if self.config.classes[base].mixin is not None else before).extend(part)
        order: list[str] = []
        for item in [*before, name, *after]:
            if item not in order:
                order.append(item)
        return order

    def _is_fixed_mixin(self, cls: Klass) -> bool:
        """A mixin of a fixed class: its fields are set in Configure, not asked by programs."""
        return any(self.config.classes[o].ui == "fixed" for o in cls.mixin or ())

    def _user_values(self, cls: Klass, fixed: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """What the user set for a class: a fixed class's own, and a mixin's through the
        fixed class it refines (the old group of a class that became a mixin still counts)."""
        if cls.ui == "fixed":
            return fixed.get(cls.name, {})
        if cls.mixin is None:
            return {}
        # house-wide values saved before the times became a mixin (group "") count too
        user = {k: v for k, v in fixed.get("", {}).items() if k in cls.fields}
        for owner in cls.mixin:
            if self.config.classes[owner].ui == "fixed":
                user.update({k: v for k, v in fixed.get(owner, {}).items() if k in cls.fields})
        user.update(fixed.get(cls.name, {}))  # its own group (Configure's section) wins
        return user

    def field_values(
        self, chain: list[str], given: dict[str, Any], fixed: dict[str, dict[str, Any]]
    ) -> tuple[dict[str, Any], list[str]]:
        """Field values along a chain (base first) and the fields the instance is asked."""
        values: dict[str, Any] = {name: f.default for name, f in self.config.fields.items()}
        values.update(fixed.get("", {}))  # house-wide values the user set
        asked: list[str] = []
        house: dict[str, Any] = _House()  # the global class's values, for the defaults of the classes above it
        for name in chain:
            cls = self.config.classes[name]
            user = self._user_values(cls, fixed)
            for key, spec in cls.fields.items():
                if spec.asked:
                    default = spec.default
                    if is_template(default):
                        try:
                            default = self.render(default, {"fields": dict(values), "global": house})
                            if default in (None, ""):
                                default = INHERIT
                        except Exception as err:  # noqa: BLE001  (a template error: no default)
                            _LOGGER.warning("gungors defaults: field %s default: %s", key, err)
                            default = INHERIT
                    if default != INHERIT or key not in values:
                        values[key] = default if default != INHERIT else None
                    saved = user.get(key, user.get(RENAMES[key], _MISSING) if key in RENAMES else _MISSING)
                    if saved is not _MISSING and _allowed(spec, saved):
                        values[key] = saved
                    if cls.ui != "fixed" and not self._is_fixed_mixin(cls) and key not in asked:
                        asked.append(key)
                else:
                    values[key] = spec.default
                    if key in asked:
                        asked.remove(key)
            if name == "global":
                house = _House(values)
        for key in asked:
            if key in given:
                values[key] = given[key]
            elif key in RENAMES and RENAMES[key] in given:
                values[key] = given[RENAMES[key]]
        return values, asked

    def resolve(self, instance: Instance, fixed: dict[str, dict[str, Any]] | None = None) -> Resolved:
        """An instance -> its presets, limits and events. `fixed` holds the field values
        the user set for fixed classes ({class: {field: value}}, "" for house-wide)."""
        fixed = fixed or {}
        if instance.klass not in self.config.classes:
            raise vol.Invalid(f"{instance.name}: unknown class '{instance.klass}'")
        # The class's own fields decide its bases; then the whole chain gives the values.
        values, _ = self.field_values([instance.klass], instance.fields, fixed)
        chain = self._linearize(instance.klass, values)
        for _ in range(3):  # bases may depend on inherited field values
            values, asked = self.field_values(chain, instance.fields, fixed)
            again = self._linearize(instance.klass, values)
            if again == chain:
                break
            chain = again
        warnings: list[str] = []
        variables = {"fields": values}
        presets: dict[str, dict[str, dict[str, Any]]] = {}
        aliases: dict[str, dict[str, str]] = {}
        owner: dict[tuple[str, str], str] = {}
        # constants: the first definition stays; variables: the most derived class wins, and a
        # variable beats a constant of the same name (same domain)
        merged_vars: dict[tuple[str, str], Any] = {}
        for name in chain:
            cls = self.config.classes[name]
            for domain, items in cls.constants.items():
                for preset, value in items.items():
                    if (domain, preset) in owner:
                        warnings.append(
                            f"{name}: {domain} constant '{preset}' is already defined by"
                            f" '{owner[domain, preset]}'; constants are not overridden"
                        )
                        continue
                    owner[domain, preset] = name
                    merged_vars.setdefault((domain, preset), value)
            for domain, items in cls.variables.items():
                for preset, value in items.items():
                    merged_vars[domain, preset] = value
        # (HA key, value): templates are rendered when the preset is used
        for (domain, preset), value in merged_vars.items():
            if isinstance(value, str):
                aliases.setdefault(domain, {})[preset] = value
            else:
                presets.setdefault(domain, {})[preset] = dict(value)
        limits: dict[str, dict[str, Limit]] = {}
        for name in chain:
            for domain, axes in self.config.classes[name].limits.items():
                for key, spec in axes.items():
                    axis, limit = self._limit(name, domain, key, spec, presets.get(domain, {}), variables, aliases.get(domain, {}))
                    same = SAME_AXIS.get(axis)
                    target = limits.setdefault(domain, {})
                    if same:
                        for other in [a for a in target if SAME_AXIS.get(a) == same]:
                            target.pop(other)
                    target[axis] = limit
        events: dict[str, dict[str, Any]] = {}
        for name in chain:
            for event, value in self.config.classes[name].events.items():
                if value is None:
                    events.pop(event, None)
                    continue
                merged = events.setdefault(event, {})
                for domain, item in value.items():
                    if item is None:
                        merged.pop(domain, None)
                    else:
                        merged[domain] = item
                if not any(k in DOMAINS or k in EVENT_DOMAINS for k in merged) and not (event == PREHEAT_EVENT and "rate" in merged):
                    events.pop(event, None)
        combos: dict[str, list[str]] = {}

        def known(domain: str, preset: Any) -> bool:
            names = (*BUILTIN_PRESETS, *presets.get(domain, {}), *aliases.get(domain, {}))
            parts = [p.strip() for p in str(preset).split("+")]
            return bool(parts) and all(p in names for p in parts)

        for event, domains in events.items():
            for domain, item in list(domains.items()):
                if domain in ("hours", "rate"):
                    domains[domain] = float(_render(self.render, item, variables))
                    continue
                item = _render(self.render, item, variables)
                for preset in item if isinstance(item, list) else [item]:
                    if isinstance(preset, str) and "+" in preset and preset not in combos.setdefault(domain, []):
                        combos[domain].append(preset)
                    if not known(domain, preset):
                        warnings.append(f"{instance.name}: {event} {domain}: unknown preset '{preset}'")
                domains[domain] = item
        for domain, items in aliases.items():
            for name, target in items.items():
                if not is_template(target) and not known(domain, target):
                    warnings.append(f"{instance.name}: {domain} {name}: unknown preset '{target}'")
        for text in warnings:
            _LOGGER.warning("gungors defaults: %s", text)
        return Resolved(instance, chain, values, asked, presets, limits, events, warnings, aliases, combos)

    def values(self, domain: str, attrs: dict[str, Any], variables: dict[str, Any]) -> dict[str, Any]:
        """A preset's attributes rendered and converted: {axis: value}."""
        result: dict[str, Any] = {}
        for key, value in attrs.items():
            axis, converted = convert(domain, key, _render(self.render, value, variables))
            result[axis] = converted
        return result

    def _limit(
        self, owner: str, domain: str, key: str, spec: Any,
        presets: dict[str, dict[str, Any]], variables: dict[str, Any],
        aliases: dict[str, str] | None = None,
    ) -> tuple[str, Limit]:
        axis = _AXES[domain][key]
        aliases = aliases or {}

        def value_of(item: Any) -> Any:
            item = _render(self.render, item, variables)
            for _ in range(6):  # a name may be an alias of another
                if isinstance(item, str) and item in aliases and item not in presets:
                    item = _render(self.render, aliases[item], variables)
                else:
                    break
            if isinstance(item, str) and item in presets:
                found = self.values(domain, presets[item], variables)
                for candidate, value in found.items():
                    if candidate == axis or (SAME_AXIS.get(axis) and SAME_AXIS.get(candidate) == SAME_AXIS[axis]):
                        return value
                raise vol.Invalid(f"class {owner}: limits {domain} {key}: preset '{item}' has no {key}")
            return convert(domain, key, item)[1]

        if isinstance(spec, dict):
            unknown = set(spec) - {"min", "max"}
            if unknown or not spec:
                raise vol.Invalid(f"class {owner}: limits {domain} {key}: min and/or max")
            low = value_of(spec["min"]) if "min" in spec else None
            high = value_of(spec["max"]) if "max" in spec else None
            return axis, Limit(min=low, max=high)
        items = spec if isinstance(spec, list) and not (
            len(spec) == 3 and all(isinstance(v, (int, float)) for v in spec)) else [spec]
        if SAME_AXIS.get(axis) != "colour":
            raise vol.Invalid(f"class {owner}: limits {domain} {key}: min and/or max")
        options = tuple(dict.fromkeys(value_of(item) for item in items))
        return "color", Limit(options=tuple(_as_rgb(o) for o in options))


def _as_rgb(value: Any) -> tuple[int, int, int]:
    """A colour (rgb) or a kelvin -> rgb, so one colour list covers both."""
    if isinstance(value, (int, float)):
        return tuple(int(v) for v in color_util.color_temperature_to_rgb(float(value)))  # type: ignore[return-value]
    return tuple(value)  # type: ignore[return-value]


# --- stacks --------------------------------------------------------------------


def matches(target: Iterable[str], entity_id: str, area: str | None, area_names: dict[str, str]) -> bool:
    """Whether an instance target covers an entity (area_names: id/name -> area id)."""
    target = tuple(target)
    if not target:
        return True
    for item in target:
        if item == entity_id:
            return True
        if "." not in item and area is not None and area_names.get(item, item) == area:
            return True
    return False


@dataclass
class Layer:
    """One instance in an entity's stack (memory lives with the entity, by key)."""

    key: str
    resolved: Resolved


def stack(fixed: list[Resolved], active: list[Resolved]) -> list[Layer]:
    """An entity's stack, bottom first: the fixed instances (class order), then the
    active program instances (by start; the caller passes them sorted)."""
    return [Layer(f"fixed:{r.instance.klass}", r) for r in fixed] + [
        Layer(f"program:{r.instance.name}", r) for r in active
    ]


_DURATION = re.compile(r"^\s*([+-])\s*(?:(\d+(?:\.\d+)?)\s*h)?\s*(?:(\d+)\s*m)?\s*$")


def parse_time_expr(text: Any, house: dict[str, Any]) -> tuple[int, int]:
    """`07:00`, a house field (`kaan_sleep_time`) or one with an offset
    (`kaan_sleep_time - 30m`, `wakeup_time + 1h`) -> (hour, minute)."""
    text = str(text).strip()
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(.*)$", text)
    offset = 0
    if match:
        name, rest = match.groups()
        if name not in house:
            raise vol.Invalid(f"unknown time field '{name}'")
        base = str(house[name])
        if rest:
            off = _DURATION.match(rest)
            if off is None or not (off.group(2) or off.group(3)):
                raise vol.Invalid(f"'{text}': an offset like + 1h or - 30m")
            minutes = float(off.group(2) or 0) * 60 + int(off.group(3) or 0)
            offset = int(-minutes if off.group(1) == "-" else minutes)
        text = base
    parts = text.split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError as err:
        raise vol.Invalid(f"'{text}': a time HH:MM") from err
    total = (hour * 60 + minute + offset) % (24 * 60)
    return divmod(total, 60)
