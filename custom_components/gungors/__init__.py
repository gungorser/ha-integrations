"""The gungors integration.

Wrapper entities built from features (see core.py): every gungors entity drives a
hidden original entity through its `link` feature, and the other features in its
YAML list add behaviour on top. Platforms are configured in YAML
(`cover: - platform: gungors`, `climate: ...`, `light: ...`).

The `gungors.reload` service reloads the YAML of all platforms and
`gungors: defaults:` (the default classes, defaults.py; without it the built-in
ones) without a restart (Python changes still need a restart). The fields of
the classes are set in Configure > Ev konfigürasyonu. `gungors.blink` flashes gungors lights (feedback, see
features/link_light.py). Feature services (`gungors.set_pid_gain`,
`gungors.pause_program`, ...) are registered here once for all domains and call
the feature's method on each targeted entity.

`gungors: immich:` (immich.py) adds the Immich album rules with `sensor.immich_processing`,
`sensor.immich`, `button.immich_sync` and `gungors.immich_run`; `gungors.reload` applies a change.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import voluptuous as vol
import yaml

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    discovery,
    issue_registry as ir,
)
from homeassistant.helpers.reload import async_integration_yaml_config
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .immich import CONF_IMMICH, DATA_IMMICH, IMMICH_SCHEMA, ImmichManager
from .immich_ui import async_setup_ui
from .defaults import async_get_defaults, is_classes
from .presets import CONF_PRESETS, presets_schema

CONF_DEFAULTS = "defaults"

PLATFORMS = [
    Platform.CALENDAR,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.LIGHT,
]

# The config entry's own entities: the Budget Thuis sensors and the whole-house sync button.
ENTRY_PLATFORMS = [Platform.BUTTON, Platform.SENSOR, Platform.SWITCH]

# The config entry's own entities: the Budget Thuis sensors and the whole-house sync button.
ENTRY_PLATFORMS = [Platform.BUTTON, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN): vol.Schema(
            {
                vol.Optional(CONF_PRESETS, default={}): presets_schema,
                # the default classes: a mapping (ha-configs gungors.yaml) or YAML text
                vol.Optional(CONF_DEFAULTS): vol.Any(cv.string, dict),
                vol.Optional(CONF_IMMICH): IMMICH_SCHEMA,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)

BLINK_SCHEMA = {
    vol.Optional("rgb_color"): vol.All(
        vol.ExactSequence((cv.byte, cv.byte, cv.byte)), vol.Coerce(tuple)
    ),
    vol.Optional("count", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=5)),
}

DATA_HASS_CONFIG = "hass_config"
_LOGGER = logging.getLogger(__name__)

__all__ = ["DOMAIN", "PLATFORMS"]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the feature services (platforms are configured via YAML)."""
    from . import features  # noqa: F401, PLC0415  (registers every feature)
    from .core import ENTITIES, FEATURES  # noqa: PLC0415

    data = hass.data.setdefault(DOMAIN, {})
    data[DATA_HASS_CONFIG] = config
    await _async_register_icons(hass)
    yaml_conf = config.get(DOMAIN) or {}
    if hass.config_entries.async_entries(DOMAIN):
        _warn_yaml(hass, yaml_conf)
    else:
        # No entry yet: run on the YAML as before, and import it into an entry.
        await async_get_defaults(hass).async_set(_yaml_defaults(yaml_conf))
        await _async_setup_immich(hass, yaml_conf.get(CONF_IMMICH))
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data=_import_data(yaml_conf)
            ),
            "gungors import",
        )

    async def presets_reloaded(_event: Event) -> None:
        conf = await async_integration_yaml_config(hass, DOMAIN)
        if conf is None:
            return
        data[DATA_HASS_CONFIG] = {**(data.get(DATA_HASS_CONFIG) or {}), DOMAIN: conf.get(DOMAIN) or {}}
        if entries := hass.config_entries.async_entries(DOMAIN):
            # the classes come from YAML, the fields and Immich from the entry
            await _async_apply_entry(hass, entries[0])
            return
        await async_get_defaults(hass).async_set(_yaml_defaults(conf.get(DOMAIN) or {}))
        await _async_setup_immich(hass, (conf.get(DOMAIN) or {}).get(CONF_IMMICH))

    hass.bus.async_listen(f"event_{DOMAIN}_reloaded", presets_reloaded)

    services: dict[str, tuple[dict, str]] = {"blink": (BLINK_SCHEMA, "gw_blink")}
    for domain_features in FEATURES.values():
        for feature in domain_features.values():
            for service, spec in feature.services.items():
                services.setdefault(service, spec)

    for service, (schema, method) in services.items():

        async def handle(call: ServiceCall, method: str = method) -> None:
            entities: dict[str, Any] = hass.data.get(DOMAIN, {}).get(ENTITIES, {})
            data = {k: v for k, v in call.data.items() if k != ATTR_ENTITY_ID}
            for entity_id in call.data[ATTR_ENTITY_ID]:
                entity = entities.get(entity_id)
                func = getattr(entity, method, None) if entity is not None else None
                if func is None:
                    raise ServiceValidationError(
                        f"{entity_id} is not a gungors entity with a feature for "
                        f"{DOMAIN}.{call.service}"
                    )
                await func(**data)

        hass.services.async_register(
            DOMAIN,
            service,
            handle,
            vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_ids, **schema}),
        )

    async def sync_house(_call: ServiceCall) -> None:
        from .program import async_get_manager  # noqa: PLC0415

        await async_get_manager(hass).async_sync_all()

    hass.services.async_register(DOMAIN, "sync", sync_house)

    async def hold_programs(_call: ServiceCall) -> None:
        from .program import async_get_manager  # noqa: PLC0415

        await async_get_manager(hass).async_set_hold(True)

    async def resume_programs(_call: ServiceCall) -> None:
        from .program import async_get_manager  # noqa: PLC0415

        await async_get_manager(hass).async_set_hold(False)

    hass.services.async_register(DOMAIN, "hold_programs", hold_programs)
    hass.services.async_register(DOMAIN, "resume_programs", resume_programs)

    return True


def _yaml_defaults(yaml_conf: dict[str, Any]) -> str | None:
    """The classes from `gungors: defaults:` (YAML text or a mapping); None: the built-in ones.
    An older chain or presets there count as none."""
    value = yaml_conf.get(CONF_DEFAULTS)
    if isinstance(value, dict):
        # plain types (the YAML loader's str/dict subclasses don't dump)
        value = yaml.safe_dump(json.loads(json.dumps(value)), sort_keys=False, allow_unicode=True)
    return value if value and is_classes(value) else None


def _import_data(yaml_conf: dict[str, Any]) -> dict[str, Any]:
    """The YAML defaults (presets) and immich in the entry's stored shape."""
    from .config_flow import immich_options, presets_options  # noqa: PLC0415

    result: dict[str, Any] = {"presets": presets_options(yaml_conf.get(CONF_PRESETS) or {})}
    if yaml_conf.get(CONF_IMMICH):
        result["immich"] = immich_options(yaml_conf[CONF_IMMICH])
    return result


def _warn_yaml(hass: HomeAssistant, yaml_conf: dict[str, Any]) -> None:
    """YAML presets/immich next to an entry are ignored: say so (Repairs)."""
    keys = [k for k in (CONF_PRESETS, CONF_IMMICH) if yaml_conf.get(k)]
    if not keys:
        ir.async_delete_issue(hass, DOMAIN, "yaml_ignored")
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        "yaml_ignored",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="yaml_ignored",
        translation_placeholders={"keys": ", ".join(f"gungors: {k}:" for k in keys)},
    )


async def _async_register_icons(hass: HomeAssistant) -> None:
    """Serve the gungors icon set (icon: gungors:logo) and load it in every frontend."""
    if "http" not in hass.config.components or "frontend" not in hass.config.components:
        return
    from homeassistant.components.frontend import add_extra_js_url  # noqa: PLC0415
    from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

    url = "/gungors_static/gungors-icons.js"
    path = hass.config.path("custom_components", DOMAIN, "frontend", "gungors-icons.js")
    await hass.http.async_register_static_paths([StaticPathConfig(url, path, False)])
    add_extra_js_url(hass, url)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Presets and Immich from the entry's options (Configure)."""
    await _async_apply_entry(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, ENTRY_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await _async_apply_entry(hass, entry)


async def _async_apply_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    options = entry.options
    if "defaults" in options:
        # Before 3.0.3 the classes were an entry option (before 3.0 the default chain); they
        # come from YAML now. An older chain stays in `defaults_2x` for a rollback.
        options = {k: v for k, v in options.items() if k != "defaults"}
        if not is_classes(entry.options["defaults"]) and entry.options["defaults"]:
            options["defaults_2x"] = entry.options["defaults"]
        hass.config_entries.async_update_entry(entry, options=options)
    yaml_conf = (hass.data.get(DOMAIN, {}).get(DATA_HASS_CONFIG) or {}).get(DOMAIN) or {}
    source = _yaml_defaults(yaml_conf)
    defaults = async_get_defaults(hass)
    fields = options.get("fields") or {}
    if not defaults.ready or defaults.source != source or defaults.fields != fields:
        await defaults.async_set(source, fields)
    immich = options.get("immich")
    await _async_setup_immich(hass, IMMICH_SCHEMA(dict(immich)) if immich else None)
    await _async_setup_budget_thuis(hass, options.get("budget_thuis"))
    _warn_yaml(hass, yaml_conf)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Back to the built-in defaults; Immich stops."""
    await async_get_defaults(hass).async_set(None)
    await _async_setup_immich(hass, None)
    await _async_setup_budget_thuis(hass, None)
    return await hass.config_entries.async_unload_platforms(entry, ENTRY_PLATFORMS)


async def _async_setup_budget_thuis(hass: HomeAssistant, conf: dict[str, Any] | None) -> None:
    """Start, reconfigure or stop the Budget Thuis reads."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send  # noqa: PLC0415

    from .budget_thuis import (  # noqa: PLC0415
        DATA_BUDGET_THUIS,
        SIGNAL_UPDATE as BT_UPDATE,
        BudgetThuisManager,
    )

    data = hass.data.setdefault(DOMAIN, {})
    manager: BudgetThuisManager | None = data.get(DATA_BUDGET_THUIS)
    if not conf:
        if manager is not None:
            manager.async_stop()
            data.pop(DATA_BUDGET_THUIS)
            async_dispatcher_send(hass, BT_UPDATE)  # the sensors go unavailable
        return
    if manager is not None:
        await manager.async_reconfigure(dict(conf))
        return
    manager = data[DATA_BUDGET_THUIS] = BudgetThuisManager(hass, dict(conf))
    await manager.async_start()


async def _async_setup_immich(hass: HomeAssistant, immich: dict[str, Any] | None) -> None:
    """Start the Immich album rules, or apply a changed config (stop when removed)."""
    data = hass.data.setdefault(DOMAIN, {})
    manager: ImmichManager | None = data.get(DATA_IMMICH)
    if immich is None:
        if manager is not None:
            manager.async_stop()
            manager.mode = "Kapalı"
        return
    if manager is not None:
        await manager.async_reconfigure(immich)
        return
    manager = data[DATA_IMMICH] = ImmichManager(hass, immich)
    await manager.async_start()
    async_setup_ui(hass)
    # background: a run can take minutes and must not hold up HA startup
    hass.async_create_background_task(manager.async_run(), "gungors immich run")

    async def run(_call: ServiceCall) -> None:
        await manager.async_run(force=True)

    hass.services.async_register(DOMAIN, "immich_run", run)

    async def detect_faces(_call: ServiceCall) -> dict[str, str]:
        return await manager.async_detect_faces()

    hass.services.async_register(
        DOMAIN, "immich_detect_faces", detect_faces, supports_response=SupportsResponse.OPTIONAL
    )
    for platform in (Platform.BUTTON, Platform.SENSOR):
        hass.async_create_task(
            discovery.async_load_platform(
                hass, platform, DOMAIN, {}, data.get(DATA_HASS_CONFIG) or {}
            ),
            f"gungors immich {platform}",
        )
