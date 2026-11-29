"""The default chain: the values of each domain's presets, per entity.

A pushbutton has none of the UI's freedom: it acts by named presets (light
`off`, `on`, `dim`, `night`, `warm`; climate `off`, `heat`; cover `savecost`). Their
values come from a chain of links, written as YAML (gungors Configure >
Varsayılanlar)::

    - name: global                 # always the root (built-in values below it)
      light:
        on: {rgb_color: white, brightness_pct: 100}
        dim: {brightness_pct: 10}
        night: {rgb_color: red}
        warm: {color_temp_kelvin: 2700}
      climate:
        heat: {temperature: 21}
      cover:
        savecost: {current_position: 100}
    - name: gece
      when: [{condition: state, entity_id: sun.sun, state: below_horizon}]
      cover:
        savecost: {current_position: 0}
    - name: salon
      target: {area_id: salon}      # area ids/names, entity ids (a list = or)
      light:
        warm: {color_temp_kelvin: 2200}
    - name: winter
      when: [{condition: state, entity_id: input_boolean.winter, state: "on"}]
      climate:
        off: {state: heat, temperature: 5}

- A link changes only the values it sets; the rest comes from its parent. The
  parent is `parent:` (a link name) or else the active link before it; a link
  whose parent is not active sits on that one's parent. `global` is the root.
- `target` limits a link to areas or entities; `when` (Home Assistant
  conditions, all must hold) switches it on and off. Neither changes the order.
- Later links override earlier ones along their chain. Two links on different
  branches (siblings under one parent) that set the same value on one entity
  conflict: a warning, and the earlier one wins.
- The chain is worked out again on every change (a condition, the options), so
  a restart gives the same result.
- Axes: light `brightness_pct`, `rgb_color`, `color_temp_kelvin`; climate
  `state` (heat/off), `temperature`; cover `current_position`. `dim` carries
  only brightness, `night` only colour, `warm` only a colour temperature; `off` turns a light off. A climate `off`
  may heat at a low temperature (`{state: heat, temperature: 5}`); on a scalar
  axis `off` is never above `on`/`heat`.

Programs (rules.py) are links above this chain: they never set values, they clamp
them (features/program.py).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import datetime
import logging
from typing import Any

import voluptuous as vol
import yaml

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConditionError, HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    condition as condition_helper,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)

from .const import DOMAIN
from .rules import PRESETS, _color, _color_text

_LOGGER = logging.getLogger(__name__)

DATA_DEFAULTS = "defaults"
# How often conditions without entities (sun, time) are checked again.
CHECK_EVERY = datetime.timedelta(minutes=1)

# The axes a preset may carry: preset -> {written name: internal attribute}.
_LIGHT_COLOUR = {"rgb_color": "color", "color_temp_kelvin": "color_temp"}
AXES: dict[str, dict[str, dict[str, str]]] = {
    "light": {
        "off": {"state": "on"},
        "on": {"state": "on", "brightness_pct": "brightness", **_LIGHT_COLOUR},
        "dim": {"brightness_pct": "brightness"},
        "night": dict(_LIGHT_COLOUR),
        "warm": {"color_temp_kelvin": "color_temp"},
    },
    "climate": {
        "off": {"state": "hvac_mode", "temperature": "temperature"},
        "heat": {"state": "hvac_mode", "temperature": "temperature"},
    },
    "cover": {"savecost": {"current_position": "position"}},
}
_RANGES = {"brightness": (1, 100), "color_temp": (1000, 10000), "temperature": (5, 35),
           "position": (0, 100)}

# The built-in values (under every `global`).
BUILTIN: dict[str, dict[str, dict[str, Any]]] = {
    "light": {
        "off": {"on": False},
        "on": {"on": True, "brightness": 100.0, "color": (255, 255, 255)},
        "dim": {"brightness": 10.0},
        "night": {"color": (255, 0, 0)},
        "warm": {"color_temp": 2700.0},
    },
    "climate": {
        "off": {"hvac_mode": "off"},
        "heat": {"hvac_mode": "heat", "temperature": 21.0},
    },
    "cover": {"savecost": {"position": 100.0}},
}
# Without any configuration: covers open by day, closed at night.
BUILTIN_TEXT = """\
- name: global
- name: gece
  when: [{condition: state, entity_id: sun.sun, state: below_horizon}]
  cover:
    savecost: {current_position: 0}
"""


@dataclass
class Link:
    name: str
    target: tuple[str, ...] = ()
    when: list[dict[str, Any]] = field(default_factory=list)
    parent: str | None = None
    # domain -> preset -> {attr: value}
    presets: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)


def _value(domain: str, preset: str, name: str, attr: str, value: Any) -> Any:
    where = f"{domain} {preset} {name}"
    if attr == "on":
        if isinstance(value, bool):
            value = "on" if value else "off"
        text = str(value).lower()
        wanted = "off" if preset == "off" else "on"
        if text != wanted:
            raise vol.Invalid(f"{where}: the {preset} preset is always '{wanted}'")
        return text == "on"
    if attr == "hvac_mode":
        text = "off" if value is False else str(value).lower()
        if text not in ("heat", "off"):
            raise vol.Invalid(f"{where}: heat or off")
        if preset == "heat" and text != "heat":
            raise vol.Invalid(f"{where}: the heat preset always heats")
        return text
    if attr == "color":
        try:
            return _color(value)
        except vol.Invalid as err:
            raise vol.Invalid(f"{where}: {err.msg}") from err
    low, high = _RANGES[attr]
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid(f"{where}: {value!r} is not a number") from err
    if isinstance(value, bool) or not low <= number <= high:
        raise vol.Invalid(f"{where}: {value!r} is outside {low:g}-{high:g}")
    return number


def _target(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value.strip(),)
    if isinstance(value, dict):
        unknown = set(value) - {"area_id", "entity_id"}
        if unknown:
            raise vol.Invalid(f"target: area_id and/or entity_id (not {', '.join(map(str, unknown))})")
        items: list[str] = []
        for key in ("area_id", "entity_id"):
            part = value.get(key) or []
            items += [part] if isinstance(part, str) else list(part)
        value = items
    if not isinstance(value, list) or not value or not all(
        isinstance(t, str) and t.strip() for t in value
    ):
        raise vol.Invalid("target: an area, an entity id or a list of them")
    return tuple(t.strip() for t in value)


def target_of(value: Any) -> tuple[str, ...]:
    """A `target:` (a list, a string, or {area_id, entity_id}) -> area/entity names."""
    return _target(value)


def parse_links(text: str | None) -> list[Link]:
    """The chain YAML -> links (conditions are checked later, async_validate)."""
    if text is None or not str(text).strip():
        text = BUILTIN_TEXT
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as err:
        raise vol.Invalid(f"not valid YAML: {err}") from err
    if not isinstance(data, list) or not data:
        raise vol.Invalid("a list of links (name, target, when, parent, light/climate/cover)")
    links: list[Link] = []
    names: set[str] = set()
    for index, item in enumerate(data):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise vol.Invalid(f"link {index + 1}: a mapping with a name")
        name = item["name"].strip()
        if name in names:
            raise vol.Invalid(f"link '{name}' is given twice")
        unknown = set(item) - {"name", "target", "when", "parent", *PRESETS}
        if unknown:
            raise vol.Invalid(
                f"{name}: unknown keys {', '.join(sorted(map(str, unknown)))}"
                " (known: name, target, when, parent, light, climate, cover)"
            )
        if index == 0 and name != "global":
            # The root always comes first, even when not written.
            links.append(Link("global"))
            names.add("global")
        if name == "global" and links:
            raise vol.Invalid("global is the first link")
        if name == "global" and any(k in item for k in ("target", "when", "parent")):
            raise vol.Invalid("global has no target, when or parent")
        when = item.get("when") or []
        if isinstance(when, dict):
            when = [when]
        if not isinstance(when, list) or not all(isinstance(c, dict) for c in when):
            raise vol.Invalid(f"{name}: when is a list of conditions")
        parent = item.get("parent")
        if parent is not None and (not isinstance(parent, str) or parent.strip() not in names):
            raise vol.Invalid(f"{name}: parent '{parent}' is not a link above it")
        try:
            target = _target(item.get("target"))
        except vol.Invalid as err:
            raise vol.Invalid(f"{name}: {err.msg}") from err
        presets: dict[str, dict[str, dict[str, Any]]] = {}
        for domain in PRESETS:
            if domain not in item:
                continue
            values = item[domain]
            if not isinstance(values, dict) or not values:
                raise vol.Invalid(f"{name}: {domain}: a mapping of preset: values")
            for preset, axes in values.items():
                preset = "off" if preset is False else "on" if preset is True else str(preset)
                if preset not in AXES[domain]:
                    raise vol.Invalid(
                        f"{name}: {domain}: unknown preset '{preset}'"
                        f" (known: {', '.join(PRESETS[domain])})"
                    )
                if not isinstance(axes, dict) or not axes:
                    raise vol.Invalid(f"{name}: {domain} {preset}: a mapping of axis: value")
                parsed: dict[str, Any] = {}
                for key, value in axes.items():
                    key = "state" if key is True else key
                    attr = AXES[domain][preset].get(key)
                    if attr is None:
                        raise vol.Invalid(
                            f"{name}: {domain} {preset}: unknown axis '{key}'"
                            f" (known: {', '.join(AXES[domain][preset])})"
                        )
                    parsed[attr] = _value(domain, preset, key, attr, value)
                if "color" in parsed and "color_temp" in parsed:
                    raise vol.Invalid(f"{name}: {domain} {preset}: rgb_color or color_temp_kelvin")
                if domain == "climate" and parsed.get("hvac_mode") == "off" and "temperature" in parsed:
                    raise vol.Invalid(f"{name}: climate off: a temperature needs state heat")
                presets.setdefault(domain, {})[preset] = parsed
        links.append(Link(name, target, when, parent.strip() if parent else None, presets))
        names.add(name)
    return links


def dump_links(links: list[Link]) -> str:
    """Links as the chain YAML."""

    def text(value: Any) -> Any:
        if isinstance(value, tuple):
            return _color_text(value)
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    out: list[dict[str, Any]] = []
    for link in links:
        item: dict[str, Any] = {"name": link.name}
        if link.target:
            item["target"] = list(link.target)
        if link.when:
            item["when"] = link.when
        if link.parent:
            item["parent"] = link.parent
        for domain, presets in link.presets.items():
            item[domain] = {}
            for preset, values in presets.items():
                names = {v: k for k, v in AXES[domain][preset].items()}
                axes: dict[str, Any] = {}
                for attr, value in values.items():
                    if attr == "on":
                        value = "on" if value else "off"
                    axes[names[attr]] = text(value)
                item[domain][preset] = axes
        out.append(item)
    return yaml.safe_dump(out, sort_keys=False, allow_unicode=True, default_flow_style=None)


def links_from_presets(presets: dict[str, dict[str, dict[str, Any]]]) -> list[Link]:
    """The presets of gungors before 2.0 (Configure > Presetler) as a chain.

    Light `default` gives `on` its brightness and colour, `dim` and `night` stay;
    climate `default` is ignored (off stays off); a cover `default` template (the
    sun one) becomes `global` 100 plus `gece` 0, a number `global` only.
    """
    light = presets.get("light") or {}
    global_: dict[str, dict[str, dict[str, Any]]] = {}
    def plain(values: dict[str, Any], allowed: Any) -> dict[str, Any]:
        return {k: v for k, v in values.items() if k in allowed and not isinstance(v, str)}

    on = plain(light.get("default") or {}, ("brightness", "color", "color_temp"))
    if on:
        global_.setdefault("light", {})["on"] = on
    for name in ("dim", "night"):
        allowed = AXES["light"][name].values()
        values = plain(light.get(name) or {}, allowed)
        if values:
            global_.setdefault("light", {})[name] = values
    links = [Link("global", presets=global_)]
    cover = (presets.get("cover") or {}).get("default") or {}
    position = cover.get("position")
    if isinstance(position, (int, float)) and not isinstance(position, bool):
        global_.setdefault("cover", {})["savecost"] = {"position": float(position)}
    else:
        links.append(Link(
            "gece", when=[{"condition": "state", "entity_id": "sun.sun", "state": "below_horizon"}],
            presets={"cover": {"savecost": {"position": 0.0}}},
        ))
    return links


@callback
def async_get_defaults(hass: HomeAssistant) -> DefaultsManager:
    data = hass.data.setdefault(DOMAIN, {})
    if DATA_DEFAULTS not in data:
        data[DATA_DEFAULTS] = DefaultsManager(hass)
    return data[DATA_DEFAULTS]


async def async_validate(hass: HomeAssistant, text: str | None) -> list[Link]:
    """Parse the chain and check its conditions; raise vol.Invalid."""
    links = parse_links(text)
    for link in links:
        if not link.when:
            continue
        try:
            link.when = await condition_helper.async_validate_conditions_config(hass, link.when)
        except (vol.Invalid, HomeAssistantError) as err:
            raise vol.Invalid(f"{link.name}: when: {err}") from err
    return links


class DefaultsManager:
    """The config chain: which links are active, and the presets per entity."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.links: list[Link] = parse_links(None)
        self.ready = False
        self.text: str = BUILTIN_TEXT  # the chain in use, as text
        self.source: str | None = None  # the text it was set from
        self._checks: dict[str, Callable[..., bool]] = {}
        self.active: set[str] = {"global"}
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._warned: set[tuple[str, ...]] = set()

    @callback
    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Called when the chain's result may have changed (a link, a condition)."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001  (one entity must not stop the others)
                _LOGGER.exception("default chain listener failed")

    async def async_set(self, text: str | None) -> None:
        """Take a (new) chain; an invalid one keeps the built-in chain, with an error."""
        source = text
        try:
            links = await async_validate(self.hass, text)
        except vol.Invalid as err:
            _LOGGER.error("gungors defaults are invalid, the built-in ones apply: %s", err)
            text = None
            links = await async_validate(self.hass, None)
        checks: dict[str, Callable[..., bool]] = {}
        for link in links:
            if link.when:
                checks[link.name] = await condition_helper.async_conditions_from_config(
                    self.hass, link.when, _LOGGER, f"gungors default {link.name}"
                )
        self._stop()
        self.links, self._checks = links, checks
        self.text = text if text and text.strip() else BUILTIN_TEXT
        self.source = source
        self._warned.clear()
        entities: set[str] = set()
        for link in links:
            for cond in link.when:
                entities |= condition_helper.async_extract_entities(cond)
        if entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, sorted(entities), self._state_changed)
            )
        if checks:
            self._unsubs.append(async_track_time_interval(self.hass, self._tick, CHECK_EVERY))
        self.active = self._evaluate()
        self.ready = True
        self._notify()

    @callback
    def async_stop(self) -> None:
        self._stop()

    def _stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    def _evaluate(self) -> set[str]:
        active = set()
        for link in self.links:
            check = self._checks.get(link.name)
            try:
                ok = check() if check is not None else True
            except ConditionError as err:
                # e.g. sun.sun not loaded yet at startup: off until its state arrives
                _LOGGER.debug("default %s: condition not met yet: %s", link.name, err)
                ok = False
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("default %s: condition failed: %s", link.name, err)
                ok = False
            if ok:
                active.add(link.name)
        return active

    @callback
    def _state_changed(self, _event: Event) -> None:
        self._recheck()

    @callback
    def _tick(self, _now: Any) -> None:
        self._recheck()

    def _recheck(self) -> None:
        active = self._evaluate()
        if active != self.active:
            _LOGGER.debug("default links active: %s", sorted(active))
            self.active = active
            self._notify()

    # --- resolution -------------------------------------------------------------

    def _applies(self, link: Link, entity_id: str) -> bool:
        if not link.target:
            return True
        if entity_id in link.target:
            return True
        area = _area_of(self.hass, entity_id)
        if area is None:
            return False
        areas = ar.async_get(self.hass)
        for target in link.target:
            if "." in target:
                continue
            found = areas.async_get_area(target) or areas.async_get_area_by_name(target)
            if found is not None and found.id == area:
                return True
        return False

    def chain(self, entity_id: str) -> list[tuple[Link, str | None]]:
        """The active links for an entity in order, each with its parent's name."""
        by_name = {link.name: link for link in self.links}
        result: list[tuple[Link, str | None]] = []
        live: set[str] = set()
        parents: dict[str, str | None] = {}
        for link in self.links:
            parents[link.name] = link.parent
        for link in self.links:
            if link.name not in self.active or not self._applies(link, entity_id):
                continue
            if link.name == "global":
                parent = None
            elif link.parent is not None:
                parent = link.parent
                # A parent that is not active: its own parent (the previous one when none).
                while parent is not None and parent not in live:
                    above = parents.get(parent)
                    if above is None:
                        index = [lk.name for lk in self.links].index(parent)
                        before = [lk.name for lk in self.links[:index] if lk.name in live]
                        above = before[-1] if before else None
                    parent = above
                if parent is None:
                    parent = result[-1][0].name if result else None
            else:
                parent = result[-1][0].name if result else None
            result.append((by_name[link.name], parent))
            live.add(link.name)
        return result

    def resolve(self, entity_id: str) -> dict[str, dict[str, Any]]:
        """The presets of an entity: {preset: {attr: value}} (internal attribute names)."""
        domain = entity_id.split(".", 1)[0]
        result = {name: dict(values) for name, values in BUILTIN.get(domain, {}).items()}
        chain = self.chain(entity_id)
        parent_of = {link.name: parent for link, parent in chain}
        order = {link.name: index for index, (link, _) in enumerate(chain)}

        def ancestors(name: str) -> set[str]:
            seen: set[str] = set()
            current = parent_of.get(name)
            while current is not None and current not in seen:
                seen.add(current)
                current = parent_of.get(current)
            return seen

        winners: dict[tuple[str, str], str] = {}
        for link, _ in chain:
            for preset, values in link.presets.get(domain, {}).items():
                for attr in values:
                    key = (preset, attr if attr not in ("color", "color_temp") else "colour")
                    winner = winners.get(key)
                    if winner is None or winner in ancestors(link.name):
                        winners[key] = link.name
                    elif link.name not in ancestors(winner):
                        self._warn(entity_id, preset, attr, winner, link.name)
        by_name = {link.name: link for link, _ in chain}
        for (preset, axis), name in sorted(winners.items(), key=lambda kv: order[kv[1]]):
            values = by_name[name].presets[domain][preset]
            target = result.setdefault(preset, {})
            if axis == "colour":
                target.pop("color", None)
                target.pop("color_temp", None)
                target.update({k: v for k, v in values.items() if k in ("color", "color_temp")})
            else:
                target[axis] = values[axis]
        if domain == "climate":
            for preset in ("off", "heat"):
                values = result.get(preset, {})
                if values.get("hvac_mode") == "off":
                    values.pop("temperature", None)
        return result

    def _warn(self, entity_id: str, preset: str, attr: str, first: str, second: str) -> None:
        key = (entity_id, preset, attr, first, second)
        if key in self._warned:
            return
        self._warned.add(key)
        _LOGGER.warning(
            "%s: defaults '%s' and '%s' (sibling branches) both set %s %s; '%s' wins",
            entity_id, first, second, preset, attr, first,
        )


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
    """Resolved presets with Home Assistant's names (attributes, the card)."""
    result: dict[str, dict[str, Any]] = {}
    for preset, values in presets.items():
        names = {v: k for k, v in AXES[domain].get(preset, {}).items()}
        names.setdefault("on", "state")
        names.setdefault("hvac_mode", "state")
        names.setdefault("brightness", "brightness_pct")
        names.setdefault("color", "rgb_color")
        names.setdefault("color_temp", "color_temp_kelvin")
        names.setdefault("temperature", "temperature")
        shown: dict[str, Any] = {}
        for attr, value in values.items():
            if attr == "on":
                value = "on" if value else "off"
            elif isinstance(value, tuple):
                value = list(value)
            shown[names.get(attr, attr)] = value
        result[preset] = shown
    return result
