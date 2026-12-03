"""Sercan's own classes (ha-configs gungors.yaml, 2026-12-03): combined presets (`full+warm`),
the `option:` selector shorthand, and mixin fields offered by the program card."""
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
    assert light["selector"] == {"select": {"options": ["warm", "white"]}}
    names = [f["name"] for f in forms["programs"]["bedroom"]]
    assert {"edgeheat", "edge_hours", "edge_heat"} <= set(names)
    # an edge field kept while edgeheat is off is no error
    manager.resolve(Instance("x", "bedroom", ("yatak",), {"edge_hours": 2}))


async def test_combined_preset_needs_its_parts(hass: HomeAssistant, caplog) -> None:
    manager = async_get_defaults(hass)
    await manager.async_set(LIVE.replace("'full+' ~ fields.light", "'full+pink'"), {})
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
