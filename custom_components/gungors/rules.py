"""Program rules: the content of a `calendar.program` entry.

An entry's description holds the program as YAML, grouped by domain, each
domain by axis::

    target: [Salon, light.melike]   # area ids/names and entity ids
    light:
      brightness_pct: {max: 30}     # limits: min and/or max
      rgb_color: [red, orange]      # colours: a choice of colours
      enforced_presets: [dim]       # keep the domain at these presets
    climate:
      temperature: {min: 19, max: 22}
    cover:
      current_position: {max: 15}

`start` and `end` (optional) move the entry's start or end to a time relative
to the sun, worked out for every occurrence on its own day: `sunrise` or
`sunset` with an optional offset (`sunset-30m`, `sunrise+2h`, `sunrise+1h30m`).

Axes (Home Assistant's names): light `brightness_pct`, `rgb_color`,
`color_temp_kelvin`; climate `temperature`; cover `current_position`. A numeric
axis takes `min` and/or `max` (a fixed value: min = max); `rgb_color` takes a
colour or a list of colours (names or [r, g, b]). `enforced_presets` names
presets of the domain (defaults.py: light off/on/dim/night/warm, climate off/heat,
cover savecost) the device is kept at.

A program is a link of the default chain (defaults.py): its limits clamp the
presets it inherits (`min` lifts `off`, `max` lowers `on`) and every request.

Older entries are still read and written again in this form once: an exact
value (`eq`, a plain number) becomes min = max, an exact colour a list of one,
`state` becomes `enforced_presets` (`off`, climate `heat`; a light `on` is
dropped), and `on_start`, `set` and `allow` are dropped. Inside the
integration the attributes keep short keys (`brightness`, `color`, ...).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import re
from typing import Any

import voluptuous as vol
import yaml

from homeassistant.util import color as color_util

# attribute -> domain
DOMAINS: dict[str, str] = {
    "on": "light",
    "brightness": "light",
    "color": "light",
    "color_temp": "light",
    "hvac_mode": "climate",
    "temperature": "climate",
    "position": "cover",
    # enforced_presets, one per domain (a Constraint with `options` = preset names)
    "light_presets": "light",
    "climate_presets": "climate",
    "cover_presets": "cover",
}
PRESET_ATTRS = {"light": "light_presets", "climate": "climate_presets", "cover": "cover_presets"}
# The presets of each domain (defaults.py holds their values).
PRESETS: dict[str, tuple[str, ...]] = {
    "light": ("off", "on", "dim", "night", "warm"),
    "climate": ("off", "heat"),
    "cover": ("savecost",),
}
NUMERIC: dict[str, tuple[float, float]] = {
    "brightness": (0, 100),
    "color_temp": (1000, 10000),
    "temperature": (5, 35),
    "position": (0, 100),
}
# Attributes that only take an exact value.
EQ_ONLY = {"on", "hvac_mode", "color", "color_temp"}
CHOICES: dict[str, tuple[Any, ...]] = {
    "on": (True, False),
    "hvac_mode": ("heat", "off"),
}
# The name of each attribute in descriptions, defaults and attributes (Home Assistant's).
NAMES: dict[str, str] = {
    "on": "state",
    "brightness": "brightness_pct",
    "color": "rgb_color",
    "color_temp": "color_temp_kelvin",
    "hvac_mode": "state",
    "temperature": "temperature",
    "position": "current_position",
    "light_presets": "enforced_presets",
    "climate_presets": "enforced_presets",
    "cover_presets": "enforced_presets",
}
# A default may be a template, rendered when it is applied; e.g. covers by the sun:
SUN_TEMPLATE = "{{ 100 if is_state('sun.sun', 'above_horizon') else 0 }}"


def attr_of(domain: str, key: Any) -> str | None:
    """The attribute a name stands for in a domain (Home Assistant's name or the older key)."""
    if key is True:
        key = "on"  # YAML 1.1 reads a bare `on:` key as True
    for attr, name in NAMES.items():
        if DOMAINS[attr] == domain and key == name:
            return attr
    return key if DOMAINS.get(key) == domain else None


def is_template(value: Any) -> bool:
    return isinstance(value, str) and ("{{" in value or "{%" in value)


def external(attr: str, value: Any) -> Any:
    """A value as written in descriptions and defaults (light state "on"/"off", lists)."""
    if attr == "on" and isinstance(value, bool):
        return "on" if value else "off"
    return list(value) if isinstance(value, tuple) else value


# The main colours a colour rule picks from (Home Assistant colour names).
MAIN_COLORS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "white")
# Attributes that are one dimension for conflicts.
SAME_DIMENSION = {"color": "color", "color_temp": "color"}
# Half a step of a brightness byte in % (100 / 255 / 2): a clamped 50 % sent as 128 holds.
TOLERANCE = 0.25


@dataclass(frozen=True)
class Constraint:
    """A range [min, max] (either end open), a choice (`options`: colours or
    preset names), or an exact value (`eq`: the states enforced presets imply)."""

    eq: Any = None
    min: float | None = None
    max: float | None = None
    options: tuple[Any, ...] | None = None

    def bounds(self) -> tuple[float, float]:
        if self.eq is not None and isinstance(self.eq, (int, float)) and not isinstance(self.eq, bool):
            return float(self.eq), float(self.eq)
        low = self.min if self.min is not None else float("-inf")
        high = self.max if self.max is not None else float("inf")
        return low, high

    def clamp(self, value: float) -> float:
        low, high = self.bounds()
        return min(max(value, low), high)

    def holds(self, value: Any) -> bool:
        if self.options is not None:
            return value in self.options
        if self.eq is not None and (isinstance(self.eq, bool) or not isinstance(self.eq, (int, float))):
            return value == self.eq
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        low, high = self.bounds()
        return low - TOLERANCE <= number <= high + TOLERANCE

    def as_dict(self) -> Any:
        """As written in a description: {min, max}, or a list (colours, presets)."""
        if self.options is not None:
            return [list(o) if isinstance(o, tuple) else o for o in self.options]
        if self.eq is not None:
            return {"eq": list(self.eq) if isinstance(self.eq, tuple) else self.eq}
        return {k: v for k, v in (("min", self.min), ("max", self.max)) if v is not None}


SUN_EVENTS = ("sunrise", "sunset")
_SUN_TIME = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?:([+-])\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?)?$"
)


@dataclass(frozen=True)
class SunTime:
    """A moment relative to the sun (`sunset-30m`, `sunrise+2h`, `sunrise+1h30m`) or to a
    house-wide time field of the default classes (`kaan_sleep_time-30m`, defaults.py)."""

    event: str
    offset: timedelta = timedelta()

    def __str__(self) -> str:
        if not self.offset:
            return self.event
        minutes = int(abs(self.offset).total_seconds() // 60)
        hours, minutes = divmod(minutes, 60)
        text = (f"{hours}h" if hours else "") + (f"{minutes}m" if minutes else "")
        return f"{self.event}{'-' if self.offset < timedelta() else '+'}{text}"


def parse_sun_time(key: str, value: Any) -> SunTime:
    match = _SUN_TIME.match(str(value).strip()) if isinstance(value, str) else None
    if match is None or (match.group(2) and not (match.group(3) or match.group(4))):
        raise vol.Invalid(
            f"{key}: sunrise, sunset or a time field, with an optional offset"
            " (sunset-30m, sunrise+2h, kaan_sleep_time-30m)"
        )
    event, sign, hours, minutes = match.groups()
    offset = timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
    if event.lower() in SUN_EVENTS:
        event = event.lower()
    return SunTime(event, -offset if sign == "-" else offset)


_DURATION = re.compile(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*$", re.I)


def parse_duration(key: str, value: Any) -> timedelta:
    """`3h`, `1h30m`, `45m`, `03:00:00` or minutes as a number -> a duration (at least a minute)."""
    result: timedelta | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = timedelta(minutes=value)
    elif isinstance(value, str):
        match = _DURATION.match(value)
        if match and (match.group(1) or match.group(2)):
            result = timedelta(hours=int(match.group(1) or 0), minutes=int(match.group(2) or 0))
        elif value.count(":") in (1, 2) and all(p.strip().isdigit() for p in value.split(":")):
            parts = [int(p) for p in value.split(":")] + [0]
            result = timedelta(hours=parts[0], minutes=parts[1], seconds=parts[2])
    if result is None or result < timedelta(minutes=1):
        raise vol.Invalid(f"{key}: a duration of at least a minute (3h, 1h30m, 45m)")
    return result


def duration_text(value: timedelta) -> str:
    minutes = int(value.total_seconds() // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h" * bool(hours) + f"{minutes}m" * bool(minutes)


@dataclass(frozen=True)
class Program:
    target: tuple[str, ...]
    rules: dict[str, Constraint] = field(default_factory=dict)
    # Sun-relative start and end; None: the entry's own time.
    start: SunTime | None = None
    end: SunTime | None = None
    # A run of a timeless program (program.py): that program's uid.
    timeless: str | None = None
    # The program can be started on demand and runs this long: the entry that says so is
    # the on-demand element of its `when` list (it never happens by itself).
    on_demand: timedelta | None = None
    # Climate set temperature rules are reached by the start (`climate: preheat: false`: not).
    preheat: bool = True
    # Older rules dropped when it was read (for the log of a migration).
    dropped: tuple[str, ...] = field(default=(), compare=False)
    # An instance of a default class (classes.py): its class and field values (as pairs).
    klass: str | None = None
    fields: tuple[tuple[str, Any], ...] = ()

    def domains(self) -> set[str]:
        if self.klass is not None:
            return set(PRESETS)
        return {DOMAINS[attr] for attr in self.rules}


def _color(value: Any) -> tuple[int, int, int]:
    if isinstance(value, str):
        try:
            return tuple(color_util.color_name_to_rgb(value))  # type: ignore[return-value]
        except ValueError as err:
            raise vol.Invalid(f"unknown colour '{value}'") from err
    if isinstance(value, (list, tuple)) and len(value) == 3:
        rgb = tuple(int(v) for v in value)
        if all(0 <= v <= 255 for v in rgb):
            return rgb  # type: ignore[return-value]
    raise vol.Invalid(f"invalid colour {value!r}: a name or [r, g, b]")


def _constraint(attr: str, value: Any, dropped: list[str] | None = None) -> Constraint:
    try:
        return _constraint_of(attr, value, dropped if dropped is not None else [])
    except vol.Invalid as err:
        raise vol.Invalid(str(err.msg).replace(f"{attr}:", f"{NAMES[attr]}:", 1)) from err


_OLD_FLAGS = ("set", "on_start", "allow")


def _colors(value: Any) -> tuple[tuple[int, int, int], ...]:
    """A colour or a list of colours -> rgb tuples (a list of 3 numbers is one colour)."""
    if isinstance(value, (list, tuple)) and not (
        len(value) == 3 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
    ):
        if not value:
            raise vol.Invalid("color: at least one colour")
        result = tuple(dict.fromkeys(_color(v) for v in value))
        return result
    return (_color(value),)


def _constraint_of(attr: str, value: Any, dropped: list[str]) -> Constraint:
    if isinstance(value, dict) and set(_OLD_FLAGS) & set(value):
        value = {k: v for k, v in value.items() if k not in _OLD_FLAGS}
        dropped.append(f"{NAMES[attr]}: on_start/allow")
        if not value:
            raise vol.Invalid(f"{attr}: a limit (min or max)")
    if attr in PRESET_ATTRS.values():
        domain = DOMAINS[attr]
        names = [value] if isinstance(value, (str, bool)) else value
        if isinstance(names, (list, tuple)):
            # YAML 1.1 reads a bare off / on as a boolean.
            names = ["off" if n is False else "on" if n is True else n for n in names]
        if not isinstance(names, (list, tuple)) or not names:
            raise vol.Invalid(f"{attr}: a list of presets ({', '.join(PRESETS[domain])})")
        unknown = [n for n in names if n not in PRESETS[domain]]
        if unknown:
            raise vol.Invalid(
                f"{attr}: unknown preset '{unknown[0]}' (known: {', '.join(PRESETS[domain])})"
            )
        return Constraint(options=tuple(dict.fromkeys(names)))
    if attr == "color":
        if isinstance(value, dict):
            if set(value) != {"eq"}:
                raise vol.Invalid("color: a colour or a list of colours")
            value = value["eq"]
        return Constraint(options=_colors(value))
    if attr in CHOICES:
        if isinstance(value, dict):
            if set(value) != {"eq"}:
                raise vol.Invalid(f"{attr}: only an exact value (eq)")
            value = value["eq"]
        if attr == "hvac_mode":
            # YAML 1.1 reads a bare `off` as False.
            value = "off" if value is False else str(value).lower()
        elif attr == "on" and isinstance(value, str) and value.lower() in ("on", "off"):
            value = value.lower() == "on"
        if value not in CHOICES[attr]:
            shown = ("on", "off") if attr == "on" else CHOICES[attr]
            raise vol.Invalid(f"{attr}: one of {', '.join(map(str, shown))}")
        return Constraint(eq=value)
    low, high = NUMERIC[attr]

    def number(v: Any) -> float:
        try:
            result = float(v)
        except (TypeError, ValueError) as err:
            raise vol.Invalid(f"{attr}: {v!r} is not a number") from err
        if isinstance(v, bool) or not low <= result <= high:
            raise vol.Invalid(f"{attr}: {v!r} is outside {low:g}-{high:g}")
        return result

    if not isinstance(value, dict):
        fixed = number(value)
        return Constraint(min=fixed, max=fixed)
    unknown = set(value) - {"eq", "min", "max"}
    if unknown or not value:
        raise vol.Invalid(f"{attr}: use min and/or max")
    if "eq" in value:
        if len(value) > 1:
            raise vol.Invalid(f"{attr}: eq can't be combined with min/max")
        fixed = number(value["eq"])
        return Constraint(min=fixed, max=fixed)
    result = Constraint(
        min=number(value["min"]) if "min" in value else None,
        max=number(value["max"]) if "max" in value else None,
    )
    if result.min is not None and result.max is not None and result.min > result.max:
        raise vol.Invalid(f"{attr}: min is above max")
    return result


def _legacy_state(domain: str, constraint: Constraint) -> tuple[str, ...] | None:
    """An older `state` rule as enforced presets (None: dropped)."""
    if domain == "light":
        return ("off",) if constraint.eq is False else None
    return ("heat",) if constraint.eq == "heat" else ("off",)


def parse_program(description: str | None) -> Program:
    """Parse an entry description; raise vol.Invalid with a readable message."""
    if not description or not description.strip():
        raise vol.Invalid("the description must hold the program (target and rules)")
    try:
        data = yaml.safe_load(description)
    except yaml.YAMLError as err:
        raise vol.Invalid(f"the description is not valid YAML: {err}") from err
    if not isinstance(data, dict):
        raise vol.Invalid("the description must be a mapping with target and rules")
    domains = list(PRESETS)
    if "class" in data:
        return _parse_class_program(data)
    unknown = set(data) - {"target", "start", "end", "timeless", "on_demand", "rules", *domains}
    if unknown:
        raise vol.Invalid(
            f"unknown keys: {', '.join(sorted(map(str, unknown)))}"
            f" (known: target, start, end, timeless, on_demand, {', '.join(domains)})"
        )
    timeless = data.get("timeless")
    if timeless is not None and (not isinstance(timeless, str) or not timeless.strip()):
        raise vol.Invalid("timeless: the uid of a timeless program")
    sun = {k: parse_sun_time(k, data[k]) for k in ("start", "end") if data.get(k) is not None}
    target = data.get("target")
    if isinstance(target, str):
        target = [target]
    elif isinstance(target, dict) and target and set(target) <= {"area_id", "entity_id"}:
        items: list[Any] = []
        for key in ("area_id", "entity_id"):
            part = target.get(key) or []
            items += [part] if isinstance(part, str) else list(part)
        target = items
    if not isinstance(target, list) or not target or not all(
        isinstance(t, str) and t.strip() for t in target
    ):
        raise vol.Invalid("target: an area, an entity id or a list of them")
    pairs: list[tuple[Any, Any]] = []
    preheat = True
    if "rules" in data:
        if not isinstance(data["rules"], dict):
            raise vol.Invalid("rules: a mapping of attribute: value")
        for key, value in data["rules"].items():
            key = "on" if key is True else key
            attr = next((a for d in domains if (a := attr_of(d, key)) is not None), key)
            pairs.append((attr, value))
    for domain in domains:
        if domain not in data:
            continue
        values = data[domain]
        if not isinstance(values, dict) or not values:
            raise vol.Invalid(f"{domain}: a mapping of axis: limit")
        values = dict(values)
        if domain == "climate" and "preheat" in values:
            flag = values.pop("preheat")
            if not isinstance(flag, bool):
                raise vol.Invalid("climate: preheat is true or false")
            preheat = flag
        if "enforced_presets" in values:
            pairs.append((PRESET_ATTRS[domain], values.pop("enforced_presets")))
        for key, value in values.items():
            attr = attr_of(domain, key)
            if attr is None or attr in PRESET_ATTRS.values():
                known = ", ".join(
                    NAMES[a] for a, d in DOMAINS.items()
                    if d == domain and a not in CHOICES and a not in PRESET_ATTRS.values()
                )
                raise vol.Invalid(
                    f"{domain}: unknown axis '{key}' (known: {known}, enforced_presets)"
                )
            if attr in (p[0] for p in pairs):
                raise vol.Invalid(f"{domain}: '{NAMES[attr]}' is given twice")
            pairs.append((attr, value))
    if not pairs:
        raise vol.Invalid(f"at least one rule under {', '.join(domains)}")
    parsed: dict[str, Constraint] = {}
    dropped: list[str] = []
    for attr, value in pairs:
        if attr not in DOMAINS:
            raise vol.Invalid(f"unknown rule '{attr}' (known: {', '.join(dict.fromkeys(NAMES.values()))})")
        if attr in parsed:
            raise vol.Invalid(f"'{NAMES[attr]}' is given twice")
        parsed[attr] = _constraint(attr, value, dropped)
    # The older `state` rules: enforced presets now.
    for attr in [a for a in parsed if a in CHOICES]:
        domain = DOMAINS[attr]
        presets = _legacy_state(domain, parsed.pop(attr))
        key = PRESET_ATTRS[domain]
        floor = parsed.get("temperature")
        if presets == ("heat",) and floor is not None and floor.min is not None:
            # A temperature floor keeps the heating on already; enforcing `heat` would fix it.
            dropped.append("climate state: heat (the temperature min keeps it on)")
        elif presets is None:
            dropped.append(f"{domain} state: on")
        elif key not in parsed:
            parsed[key] = Constraint(options=presets)
    if "color" in parsed and "color_temp" in parsed:
        raise vol.Invalid("rgb_color and color_temp_kelvin can't be in the same program")
    enforced = parsed.get("light_presets")
    if enforced is not None and "on" in enforced.options and {"dim", "night", "warm"} & set(enforced.options):
        raise vol.Invalid(
            "light: enforced_presets: 'on' sets brightness and colour; it can't go with dim, night or warm"
        )
    if not parsed and not dropped:
        raise vol.Invalid(f"at least one rule under {', '.join(domains)}")
    return Program(
        target=tuple(t.strip() for t in target), rules=parsed,
        timeless=timeless.strip() if timeless else None, preheat=preheat,
        on_demand=_on_demand(data), dropped=tuple(dropped), **sun,
    )


def _target_list(target: Any) -> tuple[str, ...]:
    if isinstance(target, str):
        target = [target]
    elif isinstance(target, dict) and target and set(target) <= {"area_id", "entity_id"}:
        items: list[Any] = []
        for key in ("area_id", "entity_id"):
            part = target.get(key) or []
            items += [part] if isinstance(part, str) else list(part)
        target = items
    if not isinstance(target, list) or not target or not all(
        isinstance(t, str) and t.strip() for t in target
    ):
        raise vol.Invalid("target: an area, an entity id or a list of them")
    return tuple(t.strip() for t in target)


def _on_demand(data: dict[str, Any]) -> timedelta | None:
    value = data.get("on_demand")
    return None if value is None else parse_duration("on_demand", value)


def _parse_class_program(data: dict[str, Any]) -> Program:
    """`class: bedroom`, `target`, `fields`, optional `start`/`end` (the class and its
    fields are checked against the default classes by the program manager)."""
    unknown = set(map(str, data)) - {"class", "target", "fields", "start", "end", "timeless", "on_demand"}
    if unknown:
        raise vol.Invalid(
            f"unknown keys: {', '.join(sorted(unknown))} "
            "(known: class, target, fields, start, end, timeless, on_demand)"
        )
    timeless = data.get("timeless")
    if timeless is not None and (not isinstance(timeless, str) or not timeless.strip()):
        raise vol.Invalid("timeless: the uid of a timeless program")
    klass = data.get("class")
    if not isinstance(klass, str) or not klass.strip():
        raise vol.Invalid("class: the name of a program class")
    fields = data.get("fields") or {}
    if not isinstance(fields, dict):
        raise vol.Invalid("fields: a mapping of field: value")
    sun = {k: parse_sun_time(k, data[k]) for k in ("start", "end") if data.get(k) is not None}
    return Program(
        target=_target_list(data.get("target")), klass=klass.strip(),
        timeless=timeless.strip() if timeless else None, on_demand=_on_demand(data),
        fields=tuple(sorted((LEGACY_FIELDS.get(str(k), str(k)), _plain(v)) for k, v in fields.items())),
        **sun,
    )


# Class fields renamed in gungors 3.3 (entries written before still read).
LEGACY_FIELDS = {"edgeheat": "deepsleep_heat", "edge_hours": "deepsleep_hours", "edge_heat": "deepsleep_preset"}


def _plain(value: Any) -> Any:
    """A field value that keeps the Program hashable (lists as tuples)."""
    if isinstance(value, list):
        return tuple(_plain(v) for v in value)
    if isinstance(value, dict):
        raise vol.Invalid("a field value is a scalar or a list")
    return value


_PLAIN = re.compile(r"^[^\s\-?:,\[\]{}#&*!|>'\"%@`][^:#,\[\]{}]*$")
_RESERVED = re.compile(
    r"^(y|n|yes|no|true|false|on|off|null|~|[-+.]?\d.*|\.(inf|nan))$", re.IGNORECASE
)


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_scalar(v) for v in value) + "]"
    text = str(value)
    if _PLAIN.match(text) and not _RESERVED.match(text) and text == text.strip():
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _color_text(rgb: tuple[int, int, int]) -> Any:
    """A colour as written: its name when it is a main colour, else [r, g, b]."""
    for name in MAIN_COLORS:
        if tuple(color_util.color_name_to_rgb(name)) == tuple(rgb):
            return name
    return list(rgb)


def dump_program(program: Program) -> str:
    """The description text of a program (YAML, grouped by domain and axis)."""
    lines = [f"target: {_scalar(list(program.target))}"]
    if program.klass is not None:
        lines.insert(0, f"class: {_scalar(program.klass)}")
        if program.fields:
            lines.append("fields: {" + ", ".join(
                f"{_scalar(k)}: {_scalar(list(v) if isinstance(v, tuple) else v)}"
                for k, v in program.fields
            ) + "}")
    for key in ("start", "end"):
        if (moment := getattr(program, key)) is not None:
            lines.append(f"{key}: {moment}")
    if program.timeless is not None:
        lines.append(f"timeless: {_scalar(program.timeless)}")
    if program.on_demand is not None:
        lines.append(f"on_demand: {duration_text(program.on_demand)}")
    for domain in PRESETS:
        rules = {a: c for a, c in program.rules.items() if DOMAINS[a] == domain}
        if not rules and not (domain == "climate" and not program.preheat):
            continue
        lines.append(f"{domain}:")
        for attr, constraint in rules.items():
            if attr == "color":
                value = _scalar([_color_text(o) for o in constraint.options or ()])
            elif attr in PRESET_ATTRS.values():
                value = _scalar(list(constraint.options or ()))
            else:
                value = "{" + ", ".join(
                    f"{k}: {_scalar(v)}" for k, v in constraint.as_dict().items()
                ) + "}"
            lines.append(f"  {NAMES[attr]}: {value}")
        if domain == "climate" and not program.preheat:
            lines.append("  preheat: false")
    return "\n".join(lines) + "\n"


def constraints_conflict(attr: str, a: Constraint, b: Constraint) -> bool:
    """Whether two constraints on one attribute can't hold together."""
    if a.options is not None or b.options is not None:
        if attr in PRESET_ATTRS.values():
            return a.options != b.options
        return not set(a.options or ()) & set(b.options or ())
    if attr in CHOICES:
        return a.eq != b.eq
    low_a, high_a = a.bounds()
    low_b, high_b = b.bounds()
    return max(low_a, low_b) > min(high_a, high_b) + TOLERANCE


def rules_conflict(
    a: dict[str, Constraint], b: dict[str, Constraint], domain: str
) -> str | None:
    """The first attribute on which two rule sets conflict for a domain (its name), or None."""
    a = {k: v for k, v in a.items() if DOMAINS[k] == domain}
    b = {k: v for k, v in b.items() if DOMAINS[k] == domain}
    for attr, constraint in a.items():
        if attr in b and constraints_conflict(attr, constraint, b[attr]):
            return NAMES[attr]
        other = next(
            (o for o in b if o != attr and SAME_DIMENSION.get(o, o) == SAME_DIMENSION.get(attr)),
            None,
        )
        if other is not None:
            return f"{NAMES[attr]}/{NAMES[other]}"
    # Kept off by one, kept on (a floor above 0) by the other.
    floor = {"light": "brightness", "climate": "temperature"}.get(domain)
    if floor is not None:
        for one, two in ((a, b), (b, a)):
            presets = one.get(PRESET_ATTRS[domain])
            limit = two.get(floor)
            if (
                presets is not None and tuple(presets.options or ()) == ("off",)
                and limit is not None and limit.min is not None and limit.min > TOLERANCE
            ):
                return f"enforced_presets/{NAMES[floor]}"
    return None


def _check_template(name: str, text: str) -> None:
    import jinja2  # noqa: PLC0415  (Home Assistant's own dependency)

    try:
        jinja2.Environment().parse(text)
    except jinja2.TemplateSyntaxError as err:
        raise vol.Invalid(f"{name}: template error: {err}") from err


def parse_defaults(domain: str, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the default values of a domain: {name: value} -> {attr: value}.

    A value may be a template (rendered with default_value when applied);
    the older cover `position: sun` reads as SUN_TEMPLATE.
    """
    if not isinstance(data, dict):
        raise vol.Invalid(f"{domain} defaults: a mapping of attribute: value")
    result: dict[str, Any] = {}
    for key, value in data.items():
        attr = attr_of(domain, key)
        if attr is None:
            raise vol.Invalid(f"{domain} defaults: unknown attribute '{key}'")
        if attr == "position" and value == "sun":
            value = SUN_TEMPLATE
        if is_template(value):
            _check_template(f"{domain} defaults: {NAMES[attr]}", value)
            result[attr] = value
            continue
        try:
            result[attr] = default_value(attr, value)
        except vol.Invalid as err:
            raise vol.Invalid(f"{domain} defaults: {err.msg}") from err
    return result


def default_value(attr: str, value: Any) -> Any:
    """One default value (a rendered template too), checked: the attribute's exact value."""
    if attr == "on" and isinstance(value, str) and value.lower() in ("true", "false"):
        value = value.lower() == "true"
    if attr in NUMERIC and isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            pass
    if attr == "color":
        return _color(value)
    constraint = _constraint(attr, value)
    if constraint.eq is not None:
        return constraint.eq
    if constraint.min is None or constraint.min != constraint.max:
        raise vol.Invalid(f"{NAMES[attr]} needs a single value")
    return constraint.min


def defaults_json(defaults: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Defaults as written (Home Assistant's names, plain JSON)."""
    return {
        domain: {NAMES[a]: external(a, v) for a, v in values.items()}
        for domain, values in defaults.items()
    }
