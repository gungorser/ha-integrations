"""Programs: calendar.program entries, the default chain and the `program` feature."""
from __future__ import annotations

from datetime import timedelta
import json

from ical.store import EventStore
from freezegun.api import FrozenDateTimeFactory
import pytest
import voluptuous as vol

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import color as color_util, dt as dt_util

from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.gungors.const import DOMAIN
from custom_components.gungors.core import ENTITIES, Request
from custom_components.gungors.defaults import async_get_defaults
from custom_components.gungors.rules import (
    Constraint,
    dump_program,
    parse_program,
    rules_conflict,
)

from .conftest import setup_platform

LAMP = "light.salon_lamp"
LIGHT = "light.salon_light"
TRV = "climate.salon_climate"
THERMOSTAT = "climate.salon_thermostat"
BLIND = "cover.salon_blind"
COVER = "cover.salon_cover"
CALENDAR = "calendar.program"
RED = (255, 0, 0)
WHITE = (255, 255, 255)
KAAN = {
    "target": LIGHT,
    "light": {"brightness_pct": {"max": 30}, "rgb_color": ["red"]},
}


# --- rules ---------------------------------------------------------------------


def test_parse_program() -> None:
    program = parse_program(
        "target: {area_id: bebek}\nlight:\n  brightness_pct: {max: 30}\n  rgb_color: [red]\n"
        "climate:\n  temperature: {min: 23}\ncover:\n  current_position: {max: 15}\n"
    )
    assert program.target == ("bebek",)
    assert program.rules == {
        "brightness": Constraint(max=30),
        "color": Constraint(options=(RED,)),
        "temperature": Constraint(min=23),
        "position": Constraint(max=15),
    }
    assert dump_program(program) == (
        "target: [bebek]\nlight:\n  brightness_pct: {max: 30}\n  rgb_color: [red]\n"
        "climate:\n  temperature: {min: 23}\ncover:\n  current_position: {max: 15}\n"
    )
    assert parse_program(dump_program(program)) == program
    many = parse_program("target: x\nlight: {rgb_color: [orange, red, [1, 2, 3]], enforced_presets: [dim]}")
    assert many.rules["color"].options == ((255, 165, 0), RED, (1, 2, 3))
    assert many.rules["light_presets"] == Constraint(options=("dim",))
    assert "rgb_color: [orange, red, [1, 2, 3]]" in dump_program(many)
    assert parse_program(dump_program(many)) == many


def test_older_programs_are_read() -> None:
    """eq -> min = max, an exact colour -> a list, state -> enforced presets, flags dropped."""
    program = parse_program(
        "target: bebek\nlight:\n  state: \"on\"\n  brightness_pct: {max: 30, on_start: true}\n"
        "  rgb_color: {eq: [255, 0, 0], on_start: true}\n"
        "climate:\n  temperature: {min: 23, on_start: true, allow: 5}\n"
        "cover: {current_position: {max: 15, on_start: true}}\n"
    )
    assert program.rules == {
        "brightness": Constraint(max=30),
        "color": Constraint(options=(RED,)),
        "temperature": Constraint(min=23),
        "position": Constraint(max=15),
    }
    assert "light state: on" in program.dropped
    off = parse_program("target: x\nrules: {on: false, temperature: 21, hvac_mode: heat}")
    # The temperature floor keeps the heating on already: `state: heat` is dropped.
    assert off.rules == {
        "light_presets": Constraint(options=("off",)),
        "temperature": Constraint(min=21, max=21),
    }
    assert parse_program("target: x\nclimate: {state: heat}").rules == {
        "climate_presets": Constraint(options=("heat",)),
    }
    assert 'enforced_presets: ["off"]' in dump_program(off)
    # Only a dropped rule left: valid, it does nothing.
    assert parse_program("target: x\nlight: {state: 'on'}").rules == {}


@pytest.mark.parametrize(
    "description",
    [
        "",
        "not a mapping",
        "light: {brightness_pct: {max: 3}}",
        "target: salon",
        "target: salon\nlight: {volume: 3}",
        "target: salon\nlight: {brightness_pct: 140}",
        "target: salon\nlight: {brightness_pct: {min: 60, max: 40}}",
        "target: salon\nlight: {rgb_color: nocolour}",
        "target: salon\nlight: {rgb_color: [red], color_temp_kelvin: {min: 3000}}",
        "target: salon\nlight: {enforced_presets: [savecost]}",
        "target: salon\nlight: {enforced_presets: [on, dim]}",
        "target: salon\nlight: {temperature: {min: 21}}",
        "target: salon\nclimate: {}",
        "target: salon\nheating: {temperature: 21}",
    ],
)
def test_parse_program_invalid(description: str) -> None:
    with pytest.raises(vol.Invalid):
        parse_program(description)


def test_conflicts() -> None:
    def rules(text: str) -> dict:
        return parse_program(f"target: x\nlight: {text}").rules

    a = rules("{brightness_pct: {max: 40}, rgb_color: [red, orange]}")
    assert rules_conflict(a, rules("{brightness_pct: {min: 60}}"), "light") == "brightness_pct"
    assert rules_conflict(a, rules("{brightness_pct: {min: 30}}"), "light") is None
    assert rules_conflict(a, rules("{rgb_color: [blue]}"), "light") == "rgb_color"
    assert rules_conflict(a, rules("{rgb_color: [orange, blue]}"), "light") is None
    assert rules_conflict(a, rules("{color_temp_kelvin: {min: 3000}}"), "light") == (
        "rgb_color/color_temp_kelvin"
    )
    off = rules("{enforced_presets: [off]}")
    assert rules_conflict(off, rules("{brightness_pct: {min: 20}}"), "light") is not None
    assert rules_conflict(off, rules("{brightness_pct: {max: 20}}"), "light") is None
    assert rules_conflict(off, rules("{enforced_presets: [dim]}"), "light") == "enforced_presets"
    assert rules_conflict(a, parse_program("target: x\nclimate: {temperature: 21}").rules,
                          "light") is None


# --- the default chain -----------------------------------------------------------


def lamp(hass: HomeAssistant, on: bool, brightness: int | None = 120,
         rgb: tuple[int, int, int] | None = None) -> None:
    attrs = {"supported_color_modes": ["hs", "color_temp"], "supported_features": 0}
    if on:
        attrs["brightness"] = brightness
        if rgb is not None:
            attrs["color_mode"] = "hs"
            attrs["hs_color"] = color_util.color_RGB_to_hs(*rgb)
            attrs["rgb_color"] = rgb
        else:
            attrs["color_mode"] = "color_temp"
            attrs["color_temp_kelvin"] = 3000
            attrs["hs_color"] = (27.0, 44.0)
    hass.states.async_set(LAMP, "on" if on else "off", attrs)


def echo(hass: HomeAssistant) -> None:
    """The lamp, thermostat and blind report what they are told."""

    @callback
    def handle(event) -> None:
        domain, service = event.data["domain"], event.data["service"]
        data = event.data["service_data"]
        ids = data.get("entity_id")
        ids = [ids] if isinstance(ids, str) else list(ids or [])
        if LAMP in ids:
            if service == "turn_off":
                lamp(hass, False)
                return
            current = hass.states.get(LAMP)
            brightness = data.get("brightness", current.attributes.get("brightness") or 255)
            rgb = data.get("rgb_color") or current.attributes.get("rgb_color")
            lamp(hass, True, brightness, tuple(rgb) if rgb else None)
        elif TRV in ids and domain == "climate":
            state = hass.states.get(TRV)
            mode, attrs = state.state, dict(state.attributes)
            mode = data.get("hvac_mode", mode)
            if "temperature" in data:
                attrs["temperature"] = data["temperature"]
            hass.states.async_set(TRV, mode, attrs)
        elif BLIND in ids and domain == "cover":
            position = data.get("position")
            if position is not None:
                blind(hass, position)

    hass.bus.async_listen(EVENT_CALL_SERVICE, handle)


def trv(hass: HomeAssistant, mode: str = "off", temperature: float = 18) -> None:
    hass.states.async_set(
        TRV, mode, {"hvac_modes": ["heat", "off"], "temperature": temperature, "min_temp": 5}
    )


def blind(hass: HomeAssistant, position: int) -> None:
    hass.states.async_set(
        BLIND, "closed" if position == 0 else "open",
        {"current_position": position, "supported_features": 15},
    )


async def save_body(
    hass: HomeAssistant, summary: str, description: str, uid: str | None = None
) -> str:
    """Save a program with no timings (it only runs when started) from its body as JSON."""
    data = {"name": summary, **json.loads(description), "when": []}
    result = await hass.services.async_call(
        "gungors", "save_program",
        {"entity_id": "calendar.program", "yaml": json.dumps(data), **({"uid": uid} if uid else {})},
        blocking=True, return_response=True)
    await hass.async_block_till_done()
    return result["calendar.program"]["uid"]


async def setup_all(hass: HomeAssistant, calendar: dict | None = None) -> None:
    lamp(hass, True, 200)
    trv(hass)
    blind(hass, 100)
    hass.states.async_set("sun.sun", "above_horizon")
    echo(hass)
    await setup_platform(hass, "light",
                         {"name": "salon_light", "features": ["program", {"link": LAMP}]})
    await setup_platform(hass, "climate",
                         {"name": "salon_thermostat", "features": ["program", {"link": TRV}]})
    await setup_platform(hass, "cover",
                         {"name": "salon_cover", "features": ["program", {"link": BLIND}]})
    assert await async_setup_component(
        hass, "calendar", {"calendar": [{"platform": "gungors", **(calendar or {})}]}
    )
    await hass.async_block_till_done()


async def add_entry(
    hass: HomeAssistant, summary: str, program: dict, start: timedelta, end: timedelta,
    **extra,
) -> None:
    """A calendar entry of its own (one-off or repeating), not a YAML program: the calendar
    is read-only for users, the engine still runs such entries (kept in the store)."""
    from ical.event import Event  # noqa: PLC0415

    from custom_components.gungors.calendar import _parse_event  # noqa: PLC0415
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    now = dt_util.now()
    event = _parse_event({
        "summary": summary,
        "dtstart": now + start,
        "dtend": now + end,
        "description": json.dumps(program),
        **extra,
    })

    def add(calendar):
        return EventStore(calendar).add(event)

    await async_get_manager(hass).async_change(add)
    await hass.async_block_till_done()


async def create_entry(
    hass: HomeAssistant, summary: str, program: dict, start, end, rrule: str | None = None
) -> None:
    """An entry of its own at absolute times (see add_entry)."""
    from custom_components.gungors.calendar import _parse_event  # noqa: PLC0415
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    fields = {"summary": summary, "dtstart": start, "dtend": end, "description": json.dumps(program)}
    if rrule:
        fields["rrule"] = rrule
    event = _parse_event(fields)
    await async_get_manager(hass).async_change(lambda calendar: EventStore(calendar).add(event))
    await hass.async_block_till_done()


async def delete_entry(hass: HomeAssistant, uid: str) -> None:
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await async_get_manager(hass).async_change(lambda calendar: EventStore(calendar).delete(uid))
    await hass.async_block_till_done()


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def brightness(hass: HomeAssistant) -> int | None:
    return hass.states.get(LIGHT).attributes.get("brightness")


# --- calendar --------------------------------------------------------------------


async def test_entries_are_validated(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    with pytest.raises(HomeAssistantError, match="target"):
        await add_entry(hass, "empty", {}, timedelta(hours=1), timedelta(hours=2))
    with pytest.raises(HomeAssistantError, match="unknown area"):
        await add_entry(hass, "x", {"target": "nowhere", "rules": {"on": True}},
                        timedelta(hours=1), timedelta(hours=2))
    with pytest.raises(HomeAssistantError, match="not a gungors entity"):
        await add_entry(hass, "x", {"target": "light.other", "rules": {"on": True}},
                        timedelta(hours=1), timedelta(hours=2))

    await add_entry(hass, "melike_uyku", {"target": LIGHT, "rules": {"brightness": {"max": 40}}},
                    timedelta(hours=1), timedelta(hours=3))
    # Another attribute on the same light: no conflict.
    await add_entry(hass, "sercan_uyku", {"target": LIGHT, "rules": {"color": "red"}},
                    timedelta(hours=2), timedelta(hours=4))
    # Same attribute, can't hold together while they overlap: refused.
    with pytest.raises(HomeAssistantError, match="conflicts with 'melike_uyku'"):
        await add_entry(hass, "parlak", {"target": LIGHT, "rules": {"brightness": {"min": 60}}},
                        timedelta(hours=2), timedelta(hours=5))
    # The same rule after the first one ended is fine.
    await add_entry(hass, "parlak", {"target": LIGHT, "rules": {"brightness": {"min": 60}}},
                    timedelta(hours=3), timedelta(hours=5))

    state = hass.states.get(CALENDAR)
    assert state.attributes["message"] == "melike_uyku"


async def test_recurring_conflict(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    now = dt_util.now()
    await create_entry(hass, "gece", {"target": LIGHT, "rules": {"on": False}},
                       now + timedelta(hours=1), now + timedelta(hours=2), "FREQ=DAILY")
    # Three days later, inside the fourth occurrence.
    with pytest.raises(HomeAssistantError, match="conflicts with 'gece'"):
        await add_entry(hass, "parti", {"target": LIGHT, "light": {"brightness_pct": {"min": 50}}},
                        timedelta(days=3, hours=1, minutes=30), timedelta(days=3, hours=3))


async def test_area_target(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    area = ar.async_get(hass).async_create("Salon")
    er.async_get(hass).async_update_entity(LIGHT, area_id=area.id)
    await add_entry(hass, "loş", {"target": "Salon", "rules": {"brightness": {"max": 40}}},
                    timedelta(seconds=-1), timedelta(hours=1))
    assert calls.of("light", "turn_on", LAMP)[-1]["brightness"] == 102
    assert brightness(hass) == 102



# --- light -----------------------------------------------------------------------


async def test_light_limits_and_presets(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    lamp(hass, True, 255, rgb=WHITE)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).attributes["preset"] == "on"
    await add_entry(hass, "kaan", KAAN, timedelta(minutes=1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    # The program clamps `on`: the light, at `on`, runs it again (red 30 %).
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert data["brightness"] == 76 and tuple(data["rgb_color"]) == RED
    attrs = hass.states.get(LIGHT).attributes
    assert attrs["program"][0]["rules"] == {"brightness_pct": {"max": 30}, "rgb_color": ["red"]}
    assert attrs["presets"]["on"] == {"state": "on"}  # on: the remembered state
    # Requests are clamped; turning off is free.
    await hass.services.async_call("light", "turn_on",
                                   {"entity_id": LIGHT, "brightness": 255, "rgb_color": [0, 0, 255]},
                                   blocking=True)
    await hass.async_block_till_done()
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert data["brightness"] == 76 and tuple(data["rgb_color"]) == RED
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "off"
    assert hass.states.get(LIGHT).attributes["preset"] == "off"
    # Turned on at the wall at full brightness: brought back.
    await tick(hass, freezer, timedelta(seconds=15))
    lamp(hass, True, 255, rgb=WHITE)
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=11))
    assert brightness(hass) == 76
    # Off at the end: `off` did not change, nothing is sent.
    lamp(hass, False)
    await hass.async_block_till_done()
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()
    calls.clear()
    await tick(hass, freezer, timedelta(hours=1))
    assert hass.states.get(LIGHT).attributes["program"] == []
    assert not calls.of("light", "turn_on", LAMP)


async def test_on_light_goes_back_at_the_end(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await add_entry(hass, "kaan", KAAN, timedelta(minutes=1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    await tick(hass, freezer, timedelta(hours=1))
    # Its layer's memory goes with it: back to the state before it (200).
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert data["brightness"] == 200 and "rgb_color" not in data


async def test_brightness_floor_keeps_the_light_on(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    await add_entry(hass, "okuma", {"target": LIGHT, "light": {"brightness_pct": {"min": 50}}},
                    timedelta(seconds=-1), timedelta(hours=1))
    await hass.async_block_till_done()
    # `off` is on at 50 % now, and the light (at `off`) runs it.
    assert hass.states.get(LIGHT).state == "on"
    assert brightness(hass) == 128
    await tick(hass, freezer, timedelta(seconds=11))
    await hass.services.async_call("light", "turn_off", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "on"
    # Its end: `off` is off again.
    await tick(hass, freezer, timedelta(hours=1))
    assert hass.states.get(LIGHT).state == "off"


async def test_enforced_presets(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await add_entry(hass, "film", {"target": LIGHT, "light": {
        "enforced_presets": ["dim"], "rgb_color": ["orange", "red"]}},
        timedelta(seconds=-1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(seconds=11))
    assert brightness(hass) == 128  # dim, 50 %
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT, "brightness": 255},
                                   blocking=True)
    await hass.async_block_till_done()
    assert brightness(hass) == 128
    await add_entry(hass, "uyku", {"target": LIGHT, "light": {"enforced_presets": ["off"]}},
                    timedelta(hours=2), timedelta(hours=3))
    await tick(hass, freezer, timedelta(hours=2))
    assert hass.states.get(LIGHT).state == "off"
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "off"


async def test_user_request_popup_and_allow(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory, hass_admin_user
) -> None:
    await setup_all(hass)
    popups = []
    hass.services.async_register("browser_mod", "popup", lambda call: popups.append(call.data))
    hass.states.async_set("person.sercan", "home", {"user_id": hass_admin_user.id})
    await add_entry(hass, "kaan", KAAN, timedelta(seconds=-1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(seconds=11))
    calls.clear()
    context = Context(user_id=hass_admin_user.id)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LIGHT, "brightness_pct": 100, "rgb_color": [255, 255, 255]},
        blocking=True, context=context,
    )
    await hass.async_block_till_done()
    assert brightness(hass) == 76
    assert len(popups) == 1 and popups[0]["user_id"] == ["person.sercan"]
    assert "istek kurala göre ayarlandı" in popups[0]["content"]
    assert popups[0]["right_button"] == "Yine de uygula"
    # Allowed values pass without a popup.
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LIGHT, "brightness_pct": 20}, blocking=True,
        context=context,
    )
    await hass.async_block_till_done()
    assert len(popups) == 1
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": LIGHT, "brightness_pct": 100}, blocking=True,
        context=context,
    )
    await hass.async_block_till_done()
    assert len(popups) == 2
    # "Yine de uygula": the request as given, the programs lifted for a minute.
    await hass.services.async_call("gungors", "program_allow", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()
    assert brightness(hass) == 255
    assert "program_suspended" in hass.states.get(LIGHT).attributes
    await tick(hass, freezer, timedelta(seconds=61))
    assert "program_suspended" not in hass.states.get(LIGHT).attributes
    # The light is at `on`: it runs it again with the program's values.
    assert brightness(hass) == 76
    assert hass.states.get(LAMP).attributes["rgb_color"] == RED
    # Too late for the button.
    await hass.services.async_call("gungors", "program_allow", {"entity_id": LIGHT}, blocking=True)
    await hass.async_block_till_done()
    assert brightness(hass) == 76


async def button_request(hass: HomeAssistant, on: bool, preset: str) -> None:
    entity = hass.data[DOMAIN][ENTITIES][LIGHT]
    data = entity.gw_preset_data(preset)
    await entity.gw_request(Request(data, tags={"button"}, preset=preset))
    await hass.async_block_till_done()


async def test_sudo(hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory) -> None:
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    await add_entry(hass, "kaan", KAAN, timedelta(seconds=-1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(seconds=11))
    for on, preset in ((True, "on"), (False, "off"), (True, "on"), (False, "off")):
        await button_request(hass, on, preset)
        freezer.tick(timedelta(seconds=2))
        assert brightness(hass) in (None, 76)
    await button_request(hass, True, "on")
    # The third turn-on: the programs are lifted for this light, it lights at the chain's on.
    assert brightness(hass) == 255
    assert tuple(calls.of("light", "turn_on", LAMP)[-1]["rgb_color"]) == WHITE
    await tick(hass, freezer, timedelta(seconds=61))
    assert brightness(hass) == 76
    # Too slow: no sudo.
    for on, preset in ((False, "off"), (True, "on"), (False, "off"), (True, "on")):
        await button_request(hass, on, preset)
        freezer.tick(timedelta(seconds=4))
    assert brightness(hass) == 76


async def test_selected_preset_survives_a_restart(hass: HomeAssistant, calls) -> None:
    mock_restore_cache_with_extra_data(
        hass, [(State(LIGHT, "on"), {"program": {"selected": "dim", "memory": {"color": [255, 0, 0]}}})]
    )
    await setup_all(hass)
    # gungors starts: the selection is kept, nothing is applied (a start is not an event).
    assert hass.states.get(LIGHT).attributes["preset"] == "dim"
    assert not calls.of("light", "turn_on", LAMP)


async def test_first_start_takes_the_state(hass: HomeAssistant, calls) -> None:
    """gungors 1.x saved no selection: it is taken from the state, nothing is sent."""
    mock_restore_cache_with_extra_data(hass, [(State(LIGHT, "on"), {"program": {"set": ["on"]}})])
    await setup_all(hass)
    assert hass.states.get(LIGHT).attributes["preset"] == "on"
    assert not calls.of("light", "turn_on", LAMP)
    assert not calls.of("light", "turn_off", LAMP)


# --- climate ----------------------------------------------------------------------


async def test_climate_floor_and_end(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await add_entry(hass, "kaan", {"target": THERMOSTAT, "climate": {"temperature": {"min": 23}}},
                    timedelta(minutes=1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    # Off (selected) is heating at 23 now.
    state = hass.states.get(TRV)
    assert (state.state, state.attributes["temperature"]) == ("heat", 23)
    await hass.services.async_call("climate", "set_temperature",
                                   {"entity_id": THERMOSTAT, "temperature": 19}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(TRV).attributes["temperature"] == 23
    await hass.services.async_call("climate", "set_hvac_mode",
                                   {"entity_id": THERMOSTAT, "hvac_mode": "off"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(TRV).state == "heat"
    await tick(hass, freezer, timedelta(hours=1))
    assert hass.states.get(TRV).state == "off"


async def test_climate_heat_is_clamped(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await hass.services.async_call("climate", "set_temperature", {
        "entity_id": THERMOSTAT, "hvac_mode": "heat", "temperature": 21}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(THERMOSTAT).attributes["preset"] == "on"
    await add_entry(hass, "tasarruf", {"target": THERMOSTAT, "climate": {"temperature": {"max": 18}}},
                    timedelta(seconds=-1), timedelta(hours=1))
    await hass.async_block_till_done()
    assert hass.states.get(TRV).attributes["temperature"] == 18
    # Its end: back to the temperature remembered before it.
    await tick(hass, freezer, timedelta(hours=1, seconds=2))
    assert hass.states.get(TRV).attributes["temperature"] == 21


# --- cover ------------------------------------------------------------------------


async def test_cover_savecost_and_limit(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)  # cover_insulation's season: winter
    assert hass.states.get(COVER).attributes["preset"] is None
    # The sun sets in winter: cover_insulation's on_evening closes them (keepoptimal).
    hass.states.async_set("sun.sun", "below_horizon")
    await hass.async_block_till_done()
    assert hass.states.get(BLIND).attributes["current_position"] == 0
    # Opened by hand at night: free, until the next change.
    await hass.services.async_call("cover", "set_cover_position",
                                   {"entity_id": COVER, "position": 60}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(BLIND).attributes["current_position"] == 60
    hass.states.async_set("sun.sun", "above_horizon")
    await hass.async_block_till_done()
    assert hass.states.get(BLIND).attributes["current_position"] == 100
    await add_entry(hass, "kaan", {"target": COVER, "cover": {"current_position": {"max": 15}}},
                    timedelta(seconds=-1), timedelta(hours=1))
    await hass.async_block_till_done()
    assert hass.states.get(BLIND).attributes["current_position"] == 15
    await tick(hass, freezer, timedelta(hours=1, seconds=2))
    assert hass.states.get(BLIND).attributes["current_position"] == 100


async def test_sunset_does_not_stop_its_own_move(hass: HomeAssistant, mqtt_mock, calls) -> None:
    """A sun change re-runs `keepoptimal` twice (the on_evening event and the refresh of the
    preset's changed values): the second ask for the move already under way must not stop it."""
    from unittest.mock import patch  # noqa: PLC0415

    hass.states.async_set(BLIND, "open", {"current_position": 100, "supported_features": 15})
    hass.states.async_set("sun.sun", "above_horizon")
    with patch(
        "custom_components.gungors.features.travel_time.TravelTime._tt_friendly_name",
        return_value="salon_blind",
    ):
        await setup_platform(hass, "cover", {
            "name": "salon_cover",
            "features": ["program", "travel_time", {"link": BLIND}],
        })
        assert await async_setup_component(
            hass, "calendar", {"calendar": [{"platform": "gungors"}]}
        )
        await hass.async_block_till_done()
        # Daytime: `keepoptimal` is the selected preset (as after the morning's on_morning).
        await hass.services.async_call("gungors", "sync", {}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get(COVER).attributes["preset"] == "keepoptimal"
        calls.clear()
        hass.states.async_set("sun.sun", "below_horizon")
        await hass.async_block_till_done()
    assert not calls.of("cover", "stop_cover", BLIND)
    assert calls.of("cover", "close_cover", BLIND)
    assert hass.states.get(COVER).state == "closing"


async def test_pause_and_resume(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    await add_entry(hass, "kaan", KAAN, timedelta(minutes=1), timedelta(hours=1))
    uid = async_get_manager(hass).calendar.events[0].uid
    with pytest.raises(HomeAssistantError):  # not running yet
        await hass.services.async_call(
            "gungors", "pause_program", {"entity_id": CALENDAR, "uid": uid}, blocking=True
        )
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    assert brightness(hass) == 76
    await hass.services.async_call(
        "gungors", "pause_program", {"entity_id": CALENDAR, "uid": uid}, blocking=True
    )
    await hass.async_block_till_done()
    assert brightness(hass) == 200  # the state before the program
    assert hass.states.get(LIGHT).attributes["program"] == []
    assert hass.states.get(CALENDAR).attributes["paused"] == [uid]
    await hass.services.async_call(
        "gungors", "resume_program", {"entity_id": CALENDAR, "uid": uid}, blocking=True
    )
    await hass.async_block_till_done()
    assert brightness(hass) == 76
    await hass.services.async_call(
        "gungors", "pause_program", {"entity_id": CALENDAR, "uid": uid}, blocking=True
    )
    await tick(hass, freezer, timedelta(hours=1))
    assert async_get_manager(hass).paused == set()


async def test_old_entries_are_migrated(hass: HomeAssistant, calls, hass_storage) -> None:
    from ical.calendar import Calendar  # noqa: PLC0415
    from ical.calendar_stream import IcsCalendarStream  # noqa: PLC0415
    from ical.event import Event  # noqa: PLC0415

    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    calendar = Calendar()
    now = dt_util.now()
    calendar.events.append(Event(
        summary="Kaan uyku", start=now + timedelta(hours=1), end=now + timedelta(hours=2),
        description=(
            "target: [bebek]\nlight:\n  brightness_pct: {max: 30, on_start: true}\n"
            "  rgb_color: {eq: [255, 0, 0], on_start: true}\n"
            "climate:\n  temperature: {min: 23, on_start: true}\n"
            "cover:\n  current_position: {max: 15, on_start: true}\n"
        ),
    ))
    old = {
        "ics": IcsCalendarStream.calendar_to_ics(calendar), "paused": [], "format": 4,
    }
    hass_storage["gungors.program"] = {"version": 1, "key": "gungors.program", "data": old}
    ar.async_get(hass).async_create("bebek")
    await setup_all(hass)
    manager = async_get_manager(hass)
    assert manager.calendar.events[0].description == (
        "target: [bebek]\nlight:\n  brightness_pct: {max: 30}\n  rgb_color: [red]\n"
        "climate:\n  temperature: {min: 23}\ncover:\n  current_position: {max: 15}\n"
    )
    await hass.async_block_till_done()
    assert hass_storage["gungors.program"]["data"]["format"] == 5
    # The store as it was, for a rollback.
    assert hass_storage["gungors.program.format4"]["data"] == old


def test_home_assistant_names() -> None:
    program = parse_program(
        "target: x\nlight: {brightness_pct: {max: 40}, rgb_color: [255, 0, 0]}\n"
        "climate: {temperature: {min: 21}}\ncover: {current_position: {max: 30}}"
    )
    assert set(program.rules) == {"brightness", "color", "temperature", "position"}


async def test_warm_preset(hass: HomeAssistant, calls) -> None:
    """`warm` carries only a colour temperature; the classes may be replaced."""
    await setup_all(hass)
    defaults = async_get_defaults(hass)
    entity = hass.data["light"].get_entity(LIGHT)
    assert entity.gw_presets()["warm"] == {"on": True, "color_temp": 2200.0}
    await defaults.async_set(
        "classes:\n  global:\n    ui: fixed\n    defaults:\n"
        "      light: {warm: {color_temp_kelvin: 2700}}\n"
    )
    await hass.async_block_till_done()
    # the calendar shows the new classes at once
    assert "2700" in hass.states.get(CALENDAR).attributes["defaults"]
    lamp(hass, True, 200, rgb=WHITE)
    await hass.async_block_till_done()
    data = entity.gw_preset_data("warm")
    # the remembered brightness stays, the colour temperature replaces the colour
    assert data["color_temp_kelvin"] == 2700 and "rgb_color" not in data
    assert data["brightness"] == 200
    assert hass.states.get(LIGHT).attributes["presets"]["warm"] == {
        "state": "on", "color_temp_kelvin": 2700}
    program = parse_program("target: x\nlight: {enforced_presets: [warm]}")
    assert program.rules["light_presets"].options == ("warm",)
    with pytest.raises(vol.Invalid, match="dim, night or warm"):
        parse_program("target: x\nlight: {enforced_presets: [on, warm]}")
