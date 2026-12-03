"""Sercan's own classes (ha-configs gungors.yaml, 2026-12-03): combined presets (`full+warm`),
HA field schema (empty selectors kept), and mixin fields offered by the program card."""
from pathlib import Path

from homeassistant.core import HomeAssistant

from custom_components.gungors.classes import Instance
from custom_components.gungors.defaults import async_get_defaults, class_forms

LIVE = (Path(__file__).parent / "data" / "live_classes.yaml").read_text(encoding="utf-8")


async def test_live_classes(hass: HomeAssistant, caplog) -> None:
    manager = async_get_defaults(hass)
    await manager.async_set(LIVE, {})
    assert "unknown preset" not in caplog.text
    top = manager.fixed()[-1]
    # on_single: full+warm, then off; full+warm = 100 % at 2200 K
    assert top.event("on_single", "light") == ["full+warm", "off"]
    assert manager.values(top, "light", "full+warm") == {"on": True, "brightness": 100.0, "color_temp": 2200.0}
    # white chosen as the house light: the later colour replaces the earlier one
    await manager.async_set(LIVE, {"global": {"light": "white"}})
    top = manager.fixed()[-1]
    assert top.event("on_single", "light") == ["full+white", "off"]
    values = manager.values(top, "light", "full+white")
    assert values["brightness"] == 100.0 and values["color"] == (255, 255, 255) and "color_temp" not in values
    forms = class_forms(manager)
    light = next(f for f in forms["fixed"]["global"] if f["name"] == "light")
    assert [o["value"] for o in light["selector"]["select"]["options"]] == ["warm", "white"]
    boolean = next(f for f in forms["programs"]["bedroom"] if f["name"] == "nightlight")
    assert boolean["selector"] == {"boolean": {}}
    assert next(f for f in forms["house"] if f["name"] == "wakeup_time")["selector"] == {"time": {}}
    names = [f["name"] for f in forms["programs"]["bedroom"]]
    assert {"deepsleep_heat", "deepsleep_hours", "deepsleep_preset"} <= set(names)
    # an edge field kept while deepsleep_heat is off is no error
    manager.resolve(Instance("x", "bedroom", ("yatak",), {"deepsleep_hours": 2}))


async def test_combined_preset_needs_its_parts(hass: HomeAssistant, caplog) -> None:
    manager = async_get_defaults(hass)
    await manager.async_set(LIVE.replace("''full+'' ~ fields.light", "''full+pink''"), {})
    assert "unknown preset 'full+pink'" in caplog.text


async def test_single_press_full_warm(hass: HomeAssistant, calls) -> None:
    """A single press on an off light: full+warm (100 %, 2200 K); again: off."""
    from .test_program import LAMP, LIGHT, lamp, setup_all  # noqa: PLC0415

    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {})
    lamp(hass, False)
    await hass.async_block_till_done()
    entity = hass.data["light"].get_entity(LIGHT)
    assert "full+warm" in entity.gw_presets()
    assert await entity.gw_event("on_single")
    await hass.async_block_till_done()
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert data["brightness"] == 255 and data["color_temp_kelvin"] == 2200


def test_field_schema_is_home_assistants() -> None:
    import pytest  # noqa: PLC0415
    import voluptuous as vol  # noqa: PLC0415
    from custom_components.gungors.classes import parse_config  # noqa: PLC0415

    config = parse_config({"classes": {"a": {"fields": {"x": {
        "name": "X", "description": "d", "required": True, "default": 1, "selector": {"number": {}}}}}}})
    field = config.classes["a"].fields["x"]
    assert (field.name, field.description, field.required) == ("X", "d", True)
    for bad in ({"default": 1, "selector": {"preset": {"domain": "climate"}}},
                {"default": 1, "selector": {"option": ["a"]}},
                {"default": 1, "visible": "x"}):
        with pytest.raises(vol.Invalid):
            parse_config({"classes": {"a": {"fields": {"x": bad}}}})


async def test_off_means_frost_with_the_mixin(hass: HomeAssistant) -> None:
    """Classes above global just say `off`; the frost_protection mixin (global's field) makes
    it frost protection, else it is a real off."""
    manager = async_get_defaults(hass)
    await manager.async_set(LIVE, {})
    top = manager.fixed()[-1]
    assert manager.values(top, "climate", "off") == {"hvac_mode": "off"}
    assert "frost" not in top.presets.get("climate", {})
    await manager.async_set(LIVE, {"global": {"frost_protection": True, "frost_temperature": 6}})
    top = manager.fixed()[-1]
    assert "frost_protection" in top.chain
    assert manager.values(top, "climate", "off") == {"hvac_mode": "heat", "temperature": 6.0}
    # the programs see it too: a bedroom just says off
    bedroom = manager.resolve(Instance("Yatak", "bedroom", ("yatak",), {}))
    assert manager.values(bedroom, "climate", "off")["hvac_mode"] == "heat"


def test_package_merge_keeps_the_classes() -> None:
    """Home Assistant drops empty mappings from package YAML (`{boolean: {}}` arrived as `{}`
    and the whole classes file was refused): the live file must survive its merge."""
    import json  # noqa: PLC0415

    import yaml  # noqa: PLC0415
    from homeassistant.config import _recursive_merge  # noqa: PLC0415

    from custom_components.gungors.classes import parse_config  # noqa: PLC0415

    live = yaml.safe_load(LIVE)
    merged: dict = {}
    _recursive_merge(merged, {"gungors": {"defaults": json.loads(json.dumps(live))}})
    config = parse_config(merged["gungors"]["defaults"])
    assert config.classes["home_times"].fields["wakeup_time"].selector == {"time": {}}
    assert config.classes["bedroom"].fields["nightlight"].selector == {"boolean": {}}


async def test_saved_value_outside_the_options_is_ignored(hass: HomeAssistant) -> None:
    """The heat list was narrowed to warm/cozy/rest: a saved `off` falls back to the default."""
    manager = async_get_defaults(hass)
    await manager.async_set(LIVE, {"global": {"heat": "off"}})
    assert manager.fixed()[-1].fields["heat"] == "cozy"
