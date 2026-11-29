"""The presets of gungors before 2.0 (`gungors: presets:`, Configure > Presetler).

```yaml
gungors:
  presets:
    light:
      default: {state: "off", rgb_color: [255, 255, 255], brightness_pct: 100}
      dim: {brightness_pct: 10}
      night: {rgb_color: red}
    climate:
      default: {state: "off"}
    cover:
      default: {current_position: "{{ 100 if is_state('sun.sun', 'above_horizon') else 0 }}"}
```

Only read now: defaults.links_from_presets turns them into the default chain once
(defaults.py). The entry keeps them, so a rollback to an older gungors finds them.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from .rules import SUN_TEMPLATE, parse_defaults

CONF_PRESETS = "presets"
PRESET_DOMAINS = ("light", "climate", "cover")

BUILTIN: dict[str, dict[str, dict[str, Any]]] = {
    "light": {
        "default": {"on": False, "color": (255, 255, 255), "brightness": 100.0},
        "dim": {"brightness": 10.0},
        "night": {"color": (255, 0, 0)},
    },
    "climate": {"default": {"hvac_mode": "off"}},
    "cover": {"default": {"position": SUN_TEMPLATE}},
}


def presets_schema(value: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """`presets:` -> {domain: {name: {attr: value}}} (internal attribute names)."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise vol.Invalid("presets: a mapping of domain: {name: {attribute: value}}")
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for domain, presets in value.items():
        if domain not in PRESET_DOMAINS:
            raise vol.Invalid(f"presets: unknown domain '{domain}'")
        if not isinstance(presets, dict):
            raise vol.Invalid(f"presets: {domain}: a mapping of name: {{attribute: value}}")
        result[domain] = {}
        for name, values in presets.items():
            try:
                result[domain][str(name)] = parse_defaults(domain, values or {})
            except vol.Invalid as err:
                raise vol.Invalid(f"presets: {domain} {name}: {err.msg}") from err
    return result
