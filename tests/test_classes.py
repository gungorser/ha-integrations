"""Default classes (classes.py): parsing, chains, fields, presets, limits, events."""
import pytest
import voluptuous as vol

from homeassistant.helpers.template import Template

from custom_components.gungors.classes import (
    Instance, Resolver, matches, parse_config, parse_time_expr,
)

from custom_components.gungors.defaults import BUILTIN_TEXT as TEXT


@pytest.fixture
def resolver(hass):
    def render(text, variables):
        return Template(text, hass).async_render(variables, parse_result=True)

    return Resolver(parse_config(TEXT), render)


def test_offered():
    config = parse_config(TEXT)
    assert config.offered("program") == ["bedroom", "livingroom"]
    assert config.offered("fixed") == ["global"]


async def test_bedroom_chain_by_fields(resolver):
    plain = resolver.resolve(Instance("Yatak", "bedroom", ("yatak",), {"heat_preset": "cozy"}))
    assert plain.chain == ["global", "cover_insulation", "home_times", "bedroom", "preheat"]  # preheat is on by default
    baby = resolver.resolve(Instance("Bebek", "bedroom", ("bebek",), {"coverlight": True, "heat_preset": "warm"}))
    assert baby.chain == ["global", "cover_insulation", "home_times", "bedroom", "coverlight", "preheat"]
    assert baby.asked == ["heat_preset", "nightlight", "coverlight", "deepsleep_heat", "preheat", "open_position", "preheat_rate"]


async def test_fields_default_from_global(resolver):
    r = resolver.resolve(Instance("Yatak", "bedroom", (), {}))
    assert r.fields["heat_preset"] == "cozy"  # the default is global's value
    r = resolver.resolve(Instance("Yatak", "bedroom", (), {}), {"global": {"heat_preset": "rest", "cozy_temperature": 20}})
    assert r.fields["heat_preset"] == "rest"  # follows global until the program sets its own
    own = resolver.resolve(Instance("Yatak", "bedroom", (), {"heat_preset": "warm"}), {"global": {"heat_preset": "rest"}})
    assert own.fields["heat_preset"] == "warm"
    assert resolver.values("climate", r.presets["climate"]["cozy"], {"fields": r.fields}) == {"temperature": 20}
    # the user's saved values of the old field names still count
    old = resolver.resolve(Instance("Y", "livingroom", (), {}), {"global": {"heat": "warm", "light": "white"}})
    assert old.fields["heat_preset"] == "warm" and old.fields["color_preset"] == "white"
    given = resolver.resolve(Instance("Y", "livingroom", (), {"heat": "rest"}))
    assert given.fields["heat_preset"] == "rest"


async def test_variables_override_constants(resolver):
    r = resolver.resolve(Instance("Yatak", "bedroom", (), {}))
    assert r.aliases["light"]["color"] == "night"  # the bedroom's variable beats global's constant of the same name
    assert r.aliases["climate"]["on"] == "{{ fields.heat_preset }}"
    assert "off" not in r.aliases["climate"]  # no frost protection: a real off
    assert r.presets["cover"]["open"] == {"current_position": 100}
    baby = resolver.resolve(Instance("Bebek", "bedroom", (), {"coverlight": True}))
    assert baby.presets["cover"]["open"] == {"current_position": "{{ fields.open_position }}"}
    assert resolver.values("cover", baby.presets["cover"]["open"], {"fields": baby.fields}) == {"position": 15}
    frost = resolver.resolve(Instance("Salon", "livingroom", (), {}), {"global": {"frost_protection": True}})
    assert frost.aliases["climate"]["off"] == "frost"
    assert not frost.warnings


async def test_events_merge_and_disable(resolver):
    r = resolver.resolve(Instance("Yatak", "bedroom", (), {"heat_preset": "cozy"}))
    assert r.events["on_entry"] == {"climate": "on", "cover": "closed"}  # never the light
    assert r.events["on_sync"] == {"light": "off", "climate": "on", "cover": "closed", "camera": "on"}
    assert "on_morning" not in r.events and "on_hold" not in r.events
    assert r.event("on_single", "light") == ["full+color", "off"]  # the bedroom's red comes from `color`
    assert r.event("on_single", "cover") == "open"
    assert r.event("on_double", "cover") == "closed"
    assert r.event("on_emergency", "light") == "emergency"
    assert r.combos["light"] == ["full+color"]
    assert "full+color" in r.preset_names("light")
    assert not r.warnings
    lamp = resolver.resolve(Instance("Yatak", "bedroom", (), {"nightlight": True}))
    assert lamp.event("on_sync", "light") == "nightlamp"
    assert lamp.event("on_entry", "light") == "nightlamp"
    assert lamp.events["on_morning"] == {"light": "off"}  # a mixin overrides its class: only the light, the cover stays


async def test_insulation_beats_global_but_not_the_bedroom(resolver):
    salon = resolver.resolve(Instance("Salon", "livingroom", (), {}))
    assert salon.event("on_sync", "cover") == "keepoptimal"  # the mixin overrides global's closed
    assert salon.event("on_entry", "cover") == "keepoptimal"
    bed = resolver.resolve(Instance("Yatak", "bedroom", (), {}))
    assert bed.event("on_sync", "cover") == "closed"  # the bedroom overrides the insulation
    baby = resolver.resolve(Instance("Bebek", "bedroom", (), {"coverlight": True}))
    assert baby.event("on_sync", "cover") == "shade"  # the bedroom's mixin overrides the bedroom
    assert baby.event("on_entry", "cover") == "shade" and baby.event("on_morning", "cover") == "shade"
    assert baby.event("on_evening", "cover") == "shade"
    assert bed.event("on_morning", "cover") is None  # without the mixin the bedroom ignores the sun
    plain = resolver.resolve(Instance("Salon", "livingroom", (), {}), {"global": {"insulation": False}})
    assert plain.event("on_sync", "cover") == "closed"


async def test_deepsleep_on_is_a_variable(resolver):
    r = resolver.resolve(Instance("Yatak", "bedroom", (), {"deepsleep_heat": True, "heat_preset": "rest", "deepsleep_preset": "warm", "deepsleep_hours": 1.5}))
    assert "deepsleep_heat" in r.chain
    assert r.event("on_entry", "climate") == "on"  # entry and sync say `on`
    assert r.events["on_after_start"] == {"hours": 1.5, "climate": "on"}  # the edges of the window
    assert r.events["on_before_end"] == {"hours": 1.5, "climate": "on"}
    on = r.aliases["climate"]["on"]
    assert "program.elapsed_hours" in on


async def test_limits_by_preset(resolver):
    r = resolver.resolve(Instance("Bebek", "bedroom", (), {"coverlight": True}))
    assert r.limits["light"]["brightness"].max == 50
    assert r.limits["light"]["color"].options == ((255, 0, 0),)
    assert r.limits["cover"]["position"].max == 15  # `max: open`: open is coverlight's variable
    assert r.limits["cover"]["position"].holds(15) and not r.limits["cover"]["position"].holds(40)


async def test_constants_not_overridden(resolver):
    config = parse_config(TEXT)
    config.classes["bedroom"].constants["light"]["dim"] = {"brightness_pct": 20}
    r = Resolver(config, resolver.render).resolve(Instance("Y", "bedroom", (), {}))
    assert r.presets["light"]["dim"] == {"brightness_pct": 50}
    assert any("already defined" in w for w in r.warnings)


async def test_preset_template_renders(hass, resolver):
    hass.states.async_set("sun.sun", "above_horizon")
    r = resolver.resolve(Instance("Salon", "livingroom", ("salon",), {"color_preset": "white"}))
    assert r.event("on_sync", "light") == "off"
    assert r.preset_names("cover") == ["on", "off", "open", "closed", "keepoptimal"]
    assert resolver.values("cover", r.presets["cover"]["keepoptimal"], {"fields": r.fields}) == {"position": 100}
    summer = resolver.resolve(Instance("Salon", "livingroom", (), {}), {"cover_insulation": {"season": "summer"}})
    assert resolver.values("cover", summer.presets["cover"]["keepoptimal"], {"fields": summer.fields}) == {"position": 0}


def test_invalid():
    with pytest.raises(vol.Invalid, match="built in"):
        parse_config({"classes": {"a": {"defaults": {"light": {"on": {"brightness_pct": 3}}}}}})
    with pytest.raises(vol.Invalid, match="no +"):
        parse_config({"classes": {"a": {"defaults": {"constants": {"light": {"a+b": {"brightness_pct": 3}}}}}}})
    with pytest.raises(vol.Invalid, match="unknown keys"):
        parse_config({"classes": {"a": {"defaults": {"constants": {}, "other": {}}}}})
    with pytest.raises(vol.Invalid, match="unknown base"):
        parse_config({"classes": {"a": {"base": "b"}}})
    with pytest.raises(vol.Invalid, match="unknown event"):
        parse_config({"classes": {"a": {"events": {"on_exit": {"light": "off"}}}}})
    with pytest.raises(vol.Invalid, match="needs hours"):
        parse_config({"classes": {"a": {"events": {"on_after_start": {"light": "off"}}}}})


def test_kelvin_and_brightness_names():
    from custom_components.gungors.classes import convert

    assert convert("light", "brightness", 255) == ("brightness", 100.0)
    assert convert("light", "color_temp_kelvin", 2200) == ("color_temp", 2200.0)
    assert convert("light", "rgb_color", "red") == ("color", (255, 0, 0))


def test_matches_and_stack():
    assert matches((), "light.x", None, {})
    assert matches(("Yatak",), "light.x", "yatak", {"Yatak": "yatak"})
    assert not matches(("salon",), "light.x", "yatak", {})
    assert matches(("light.x",), "light.x", None, {})


def test_time_expr():
    house = {"kaan_sleep_time": "19:30", "wakeup_time": "07:00"}
    assert parse_time_expr("kaan_sleep_time - 30m", house) == (19, 0)
    assert parse_time_expr("wakeup_time + 2h", house) == (9, 0)
    assert parse_time_expr("23:45", house) == (23, 45)
    with pytest.raises(vol.Invalid):
        parse_time_expr("nope + 1h", house)


def test_visibility_field():
    config = parse_config(TEXT)
    fields = {k: v for cls in config.classes.values() for k, v in cls.fields.items()}
    assert fields["deepsleep_hours"].visibility == {"deepsleep_heat": True}
    assert config.classes["preheat"].fields["preheat_rate"].visibility == {"preheat": True}
    with pytest.raises(vol.Invalid, match="visibility"):
        parse_config({"classes": {"a": {"fields": {"x": {"default": 1, "visibility": ["y"]}}}}})
