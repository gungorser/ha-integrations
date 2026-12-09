"""Class programs (gungors 3): calendar entries that are instances of a default class."""
from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.exceptions import HomeAssistantError

from custom_components.gungors.const import DOMAIN
from custom_components.gungors.core import ENTITIES, Request
from custom_components.gungors.rules import dump_program, parse_program

from .test_program import (
    BLIND, COVER, LAMP, LIGHT, THERMOSTAT, TRV, add_entry, brightness, lamp, setup_all, tick,
)

TARGET = [LIGHT, THERMOSTAT, COVER]
RED = (255, 0, 0)


def bedroom(**fields) -> dict:
    return {"class": "bedroom", "target": TARGET, "fields": fields}


def test_parse_class_program() -> None:
    program = parse_program(
        "class: bedroom\ntarget: {area_id: yatak}\nfields: {heat: cozy, nightlight: true}\n"
        "start: parents_sleep_time+1h\nend: wakeup_time"
    )
    assert program.klass == "bedroom" and program.target == ("yatak",)
    assert dict(program.fields) == {"heat": "cozy", "nightlight": True}
    assert program.domains() == {"light", "climate", "cover"}
    assert parse_program(dump_program(program)) == program


async def test_validation(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    with pytest.raises(HomeAssistantError, match="not a program class"):
        await add_entry(hass, "x", {"class": "nightlight", "target": TARGET},
                        timedelta(hours=1), timedelta(hours=2))
    with pytest.raises(HomeAssistantError, match="unknown fields"):
        await add_entry(hass, "x", bedroom(warm_temperature=30), timedelta(hours=1), timedelta(hours=2))
    with pytest.raises(HomeAssistantError, match="unknown time field"):
        await add_entry(hass, "x", {**bedroom(), "start": "noon"}, timedelta(hours=1), timedelta(hours=2))


async def test_bedroom_entry_limits_and_exit(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    await add_entry(hass, "Yatak", bedroom(heat="cozy"), timedelta(minutes=1), timedelta(hours=8))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    # on_entry never touches the light: it stays off; heating cozy; covers closed.
    assert hass.states.get(LIGHT).state == "off"
    assert hass.states.get(LIGHT).attributes["layer"].startswith("program:")
    assert not calls.of("light", "turn_on", LAMP)
    state = hass.states.get(TRV)
    assert (state.state, state.attributes["temperature"]) == ("heat", 21)
    assert hass.states.get(BLIND).attributes["current_position"] == 0
    # The sync button (on_sync): the light is off, over what the user did (a bedroom without a night lamp).
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    manager = async_get_manager(hass)
    uid = next(p["uid"] for p in manager.programs() if p["summary"] == "Yatak")
    await manager.async_sync(uid)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).attributes["preset"] == "off"
    assert hass.states.get(LIGHT).state == "off"
    await hass.services.async_call("light", "turn_on", {
        "entity_id": LIGHT, "brightness": 255, "rgb_color": [0, 0, 255]}, blocking=True)
    await hass.async_block_till_done()
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert tuple(data["rgb_color"]) == RED and data["brightness"] == 128
    # The end: the layer below is back (no on_entry of it touches the light).
    await tick(hass, freezer, timedelta(hours=7, minutes=58))
    await tick(hass, freezer, timedelta(minutes=2))
    attrs = hass.states.get(LIGHT).attributes
    assert attrs["layer"] == "fixed:global"


async def test_emergency_lifts_the_limits(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await add_entry(hass, "Yatak", bedroom(), timedelta(seconds=-1), timedelta(hours=8))
    await tick(hass, freezer, timedelta(seconds=11))
    entity = hass.data[DOMAIN][ENTITIES][LIGHT]
    for on in (True, False, True, False, True):
        preset = "night" if on else "off"
        await entity.gw_request(Request(entity.gw_preset_data(preset), tags={"button"}, preset=preset))
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=1))
    # bedroom's on_emergency: emergency (white, 100 %), past its limits.
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert data["brightness"] == 255 and tuple(data["rgb_color"]) == (255, 255, 255)
    assert hass.states.get(LIGHT).attributes["preset"] == "emergency"


async def test_deepsleep_preset_timers(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await add_entry(hass, "Bebek", bedroom(heat="rest", deepsleep_heat=True, deepsleep_preset="warm", deepsleep_hours=1),
                    timedelta(minutes=1), timedelta(hours=8))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    assert hass.states.get(TRV).attributes["temperature"] == 23  # edge: warm
    await tick(hass, freezer, timedelta(hours=1))
    assert hass.states.get(TRV).attributes["temperature"] == 18  # then rest
    await tick(hass, freezer, timedelta(hours=6))
    assert hass.states.get(TRV).attributes["temperature"] == 23  # the last hour: warm


async def test_coverlight_mixin(hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory) -> None:
    await setup_all(hass)
    await add_entry(hass, "Bebek", bedroom(coverlight=True), timedelta(minutes=1), timedelta(hours=8))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    assert hass.states.get("sun.sun").state == "above_horizon"
    assert hass.states.get(BLIND).attributes["current_position"] == 0  # shut by day
    hass.states.async_set("sun.sun", "below_horizon")  # the sun sets: ajar (open_position)
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=2))
    assert hass.states.get(BLIND).attributes["current_position"] == 15
    hass.states.async_set("sun.sun", "above_horizon")  # it rises: shut again
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=2))
    assert hass.states.get(BLIND).attributes["current_position"] == 0
    hass.states.async_set("sun.sun", "below_horizon")
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=2))
    await hass.services.async_call("cover", "set_cover_position",
                                   {"entity_id": COVER, "position": 80}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(BLIND).attributes["current_position"] == 15


async def test_ws_classes(hass: HomeAssistant, calls, hass_ws_client) -> None:
    await setup_all(hass)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "gungors/classes"})
    result = (await client.receive_json())["result"]
    assert set(result["programs"]) == {"bedroom", "livingroom"}
    heat = next(f for f in result["programs"]["bedroom"] if f["name"] == "heat_preset")
    assert heat["default"] == "cozy"
    assert [o["value"] for o in heat["selector"]["select"]["options"]] == ["warm", "cozy", "rest"]
    names = [f["name"] for f in result["fixed"]["global"]]
    assert names[:2] == ["insulation", "frost_protection"] and not {"season", "frost_temperature"} & set(names)
    assert [f["name"] for f in result["mixins"]["cover_insulation"]["fields"]] == ["season"]
    assert result["mixins"]["frost_protection"]["owner"] == "global"
    assert "wakeup_time" in [f["name"] for f in result["mixins"]["home_times"]["fields"]]
    assert "cover_insulation" not in result["fixed"]
    assert {f["name"] for f in result["house"]} >= {"wakeup_time", "kaan_sleep_time"}


async def test_request_to_a_moving_cover_stops_it(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    hass.services.async_register("cover", "stop_cover", lambda call: None)
    hass.states.async_set(BLIND, "closing", hass.states.get(BLIND).attributes)
    await hass.async_block_till_done()
    calls.clear()
    await hass.services.async_call("cover", "set_cover_position",
                                   {"entity_id": COVER, "position": 80}, blocking=True)
    await hass.async_block_till_done()
    assert calls.of("cover", "stop_cover", BLIND)
    assert not calls.of("cover", "set_cover_position", BLIND)


async def test_same_name_entries_are_one_instance(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Class entries with the same name are timings of one instance: an edit of one
    gives the others its fields, and back-to-back timings are one layer (no new entry)."""
    from custom_components.gungors.program import async_get_manager

    await setup_all(hass)
    await add_entry(hass, "Yatak", bedroom(heat="cozy"), timedelta(minutes=1), timedelta(hours=2))
    await add_entry(hass, "yatak · hafta sonu", bedroom(heat="warm"), timedelta(hours=1), timedelta(hours=4))
    descriptions = [parse_program(e.description) for e in async_get_manager(hass).calendar.events]
    assert [dict(p.fields) for p in descriptions] == [{"heat": "warm"}, {"heat": "warm"}]
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    assert hass.states.get(LIGHT).attributes["layer"] == "program:yatak"
    assert hass.states.get(TRV).attributes["temperature"] == 23
    # A hand change stays when the first timing ends and the second goes on.
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": THERMOSTAT, "temperature": 24}, blocking=True
    )
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(hours=2))
    assert hass.states.get(LIGHT).attributes["layer"] == "program:yatak"
    assert hass.states.get(TRV).attributes["temperature"] == 24


async def test_rerun_does_not_turn_on_an_off_light(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """A reload / restart reruns the selected preset: an off light stays off (night only
    remembered), as with on_entry."""
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    await add_entry(hass, "Yatak", bedroom(), timedelta(minutes=1), timedelta(hours=8))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    entity = hass.data["light"].get_entity(LIGHT)
    entity._prog_selected = "night"  # as if chosen with a button while it was off
    before = len(calls.of("light", "turn_on", LAMP))
    entity._prog_started = False  # as after a reload: the first refresh reruns the selection
    await entity._prog_refresh()
    await hass.async_block_till_done()
    assert len(calls.of("light", "turn_on", LAMP)) == before
    assert hass.states.get(LIGHT).state == "off"


async def test_preheat_mixin(hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory) -> None:
    """`preheat` (field) adds on_preheat: the heating preset is applied (target - room) /
    rate before the start, so the room is warm when the program begins."""
    await setup_all(hass)
    thermostat = hass.data["climate"].get_entity(THERMOSTAT)
    thermostat._gw_current_temp = 15  # the room, as a `temperature` sensor would tell
    await add_entry(hass, "Yatak", bedroom(heat="cozy", preheat=True, preheat_rate=6),
                    timedelta(hours=2), timedelta(hours=10))
    plan = thermostat.extra_state_attributes["preheat"]
    assert plan["target"] == 21 and plan["active"] is False  # (21 - 15) / 6 = 1 h before the start
    assert hass.states.get(TRV).state == "off"
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    listed = next(p for p in async_get_manager(hass).programs() if p["summary"] == "Yatak")
    assert listed["preheat"] == {"start": plan["start"], "active": False}  # the card's preheat box
    await tick(hass, freezer, timedelta(hours=1, minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 21
    assert thermostat.extra_state_attributes["preheat"]["active"] is True
    listed = next(p for p in async_get_manager(hass).programs() if p["summary"] == "Yatak")
    assert listed["state"] == "preheating" and listed["preheat"]["active"] is True
    opened = listed["preheat"]["start"]
    # the program started: its preheat box stays for the card (the plan moves to the next day)
    await tick(hass, freezer, timedelta(hours=1))
    listed = next(p for p in async_get_manager(hass).programs() if p["summary"] == "Yatak")
    assert listed["state"] == "running" and listed["preheat"] == {"start": opened, "active": True}
    # without the field there is no plan
    await add_entry(hass, "Misafir", bedroom(heat="warm"), timedelta(hours=5), timedelta(hours=9))


async def test_preheat_applies_the_programs_own_on(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """The preheat preset is the alias `on`: it is worked out in the program's class
    (warm, 23°), not in the layer below that is on top while the window is open (global:
    cozy, 21°)."""
    await setup_all(hass)
    thermostat = hass.data["climate"].get_entity(THERMOSTAT)
    thermostat._gw_current_temp = 17
    await add_entry(hass, "Salon", bedroom(heat_preset="warm", preheat=True, preheat_rate=6),
                    timedelta(hours=2), timedelta(hours=10))
    plan = thermostat.extra_state_attributes["preheat"]
    assert plan["target"] == 23 and plan["active"] is False  # (23 - 17) / 6 = 1 h before the start
    await tick(hass, freezer, timedelta(hours=1, minutes=1))
    assert thermostat.extra_state_attributes["preheat"]["active"] is True
    state = hass.states.get(TRV)
    assert (state.state, state.attributes["temperature"]) == ("heat", 23)
    # a later refresh in the window (a temperature report) keeps the program's value
    thermostat._gw_current_temp = 18
    thermostat.gw_temperature_changed()
    await tick(hass, freezer, timedelta(minutes=10))
    assert hass.states.get(TRV).attributes["temperature"] == 23


def test_legacy_field_names_and_short_selectors() -> None:
    from custom_components.gungors.classes import parse_config  # noqa: PLC0415

    program = parse_program("class: bedroom\ntarget: yatak\nfields:\n  edgeheat: true\n  edge_hours: 2\n")
    assert dict(program.fields) == {"deepsleep_heat": True, "deepsleep_hours": 2}
    # HA drops `{boolean: {}}` from package YAML: `selector: boolean` says the same
    config = parse_config({"classes": {"a": {"fields": {"x": {"default": False, "selector": "boolean"}}}}})
    assert config.classes["a"].fields["x"].selector == {"boolean": {}}


async def test_deepsleep_window_follows_the_program(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """deepsleep makes `on` the edge preset in the first and last hours; a program that is
    already past the first window (a restart, a late start) does not get the edge preset."""
    await setup_all(hass)
    await add_entry(hass, "Bebek", bedroom(heat_preset="rest", deepsleep_heat=True, deepsleep_preset="warm", deepsleep_hours=1),
                    timedelta(hours=-3), timedelta(hours=5))
    await tick(hass, freezer, timedelta(seconds=12))
    assert hass.states.get(TRV).attributes["temperature"] == 18  # the middle: rest
    await tick(hass, freezer, timedelta(hours=4))
    assert hass.states.get(TRV).attributes["temperature"] == 23  # the last hour: warm


async def test_deepsleep_short_program_stays_at_the_edge_preset(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await add_entry(hass, "Bebek", bedroom(heat_preset="rest", deepsleep_heat=True, deepsleep_preset="warm", deepsleep_hours=1),
                    timedelta(minutes=1), timedelta(hours=2))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    assert hass.states.get(TRV).attributes["temperature"] == 23
    await tick(hass, freezer, timedelta(minutes=45))
    assert hass.states.get(TRV).attributes["temperature"] == 23  # both windows overlap: never `rest`


async def test_sync_turns_the_heating_on_at_the_window_value(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """The bedroom's on_sync says `on`; `on` is the heat preset (deepsleep: the window's value)."""
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    await add_entry(hass, "Bebek", bedroom(heat_preset="rest", deepsleep_heat=True, deepsleep_preset="warm", deepsleep_hours=1),
                    timedelta(hours=-3), timedelta(hours=5))
    await tick(hass, freezer, timedelta(seconds=12))
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": THERMOSTAT, "hvac_mode": "off"}, blocking=True)
    await hass.async_block_till_done()
    manager = async_get_manager(hass)
    uid = next(p["uid"] for p in manager.programs() if p["summary"] == "Bebek")
    await manager.async_sync(uid)
    await hass.async_block_till_done()
    state = hass.states.get(TRV)
    assert (state.state, state.attributes["temperature"]) == ("heat", 18)  # in the middle of the night: rest


async def test_preheat_from_a_heating_room_at_rest(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Live 2026-12-04: the room was heating at 18° (global) when the window opened."""
    await setup_all(hass)
    thermostat = hass.data["climate"].get_entity(THERMOSTAT)
    await hass.services.async_call("climate", "set_temperature", {
        "entity_id": THERMOSTAT, "hvac_mode": "heat", "temperature": 18}, blocking=True)
    await hass.async_block_till_done()
    thermostat._gw_current_temp = 17
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm", preheat=True, preheat_rate=6),
                    timedelta(hours=2), timedelta(hours=10))
    await tick(hass, freezer, timedelta(hours=1, minutes=1))
    assert thermostat.extra_state_attributes["preheat"]["active"] is True
    assert hass.states.get(THERMOSTAT).attributes["temperature"] == 23
    assert hass.states.get(TRV).attributes["temperature"] == 23


@pytest.mark.parametrize("away", ["unavailable", "unknown"])
async def test_preheat_window_opened_while_the_device_was_away(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory, away: str
) -> None:
    """Live 2026-12-04 after a restart: the window opened while the device was not there
    yet; it is applied when the device comes back."""
    from .test_program import trv  # noqa: PLC0415

    await setup_all(hass)
    thermostat = hass.data["climate"].get_entity(THERMOSTAT)
    trv(hass, "heat", 18)
    await hass.async_block_till_done()
    thermostat._gw_current_temp = 17
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm", preheat=True, preheat_rate=6),
                    timedelta(hours=2), timedelta(hours=10))
    hass.states.async_set(TRV, away, {})
    await hass.async_block_till_done()
    if away == "unknown":  # a restart: the wrapper has no state of the device yet
        thermostat._gw_hvac_mode = None
    await tick(hass, freezer, timedelta(hours=1, minutes=1))
    trv(hass, "heat", 18)
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(minutes=6))
    assert thermostat.extra_state_attributes["preheat"]["active"] is True
    assert hass.states.get(TRV).attributes["temperature"] == 23


async def test_sync_in_the_preheat_window_applies_the_programs_heating(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Live 2026-12-04: a sync while a window was open ran on_sync of the layer on top
    (global: `off`) and the preheat stopped. Preheat is part of its program for heating."""
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    thermostat = hass.data["climate"].get_entity(THERMOSTAT)
    thermostat._gw_current_temp = 17
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm", preheat=True, preheat_rate=6),
                    timedelta(hours=2), timedelta(hours=10))
    await tick(hass, freezer, timedelta(hours=1, minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 23
    manager = async_get_manager(hass)
    uid = next(p["uid"] for p in manager.programs() if p["summary"] == "Bebek")
    await manager.async_sync_all()  # the whole-house sync button
    await hass.async_block_till_done()
    state = hass.states.get(TRV)
    assert (state.state, state.attributes["temperature"]) == ("heat", 23)
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": THERMOSTAT, "hvac_mode": "off"}, blocking=True)
    await hass.async_block_till_done()
    await manager.async_sync_all()
    await hass.async_block_till_done()
    assert hass.states.get(TRV).attributes["temperature"] == 23
    assert thermostat.extra_state_attributes["preheat"]["active"] is True


async def test_sync_in_the_preheat_window_leaves_the_programs_light_and_cover(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Preheat is the program's part for heating only: a program's own sync in the window
    does not run its light (night lamp) or cover events, and the heating gets the window's value."""
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    thermostat = hass.data["climate"].get_entity(THERMOSTAT)
    thermostat._gw_current_temp = 17
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm", preheat=True, preheat_rate=6, nightlight=True),
                    timedelta(hours=2), timedelta(hours=10))
    await tick(hass, freezer, timedelta(hours=1, minutes=1))
    assert thermostat.extra_state_attributes["preheat"]["active"] is True
    assert hass.states.get(LIGHT).attributes["layer"] == "fixed:global"
    before = (len(calls.of("light", "turn_on", LAMP)), len(calls.of("cover", "set_cover_position", BLIND)))
    manager = async_get_manager(hass)
    from custom_components.gungors.program import instance_key  # noqa: PLC0415

    layer = f"program:{instance_key('Bebek')}"  # as async_sync names the program's layer
    for entity_id in (LIGHT, COVER):
        assert await hass.data[DOMAIN][ENTITIES][entity_id].gw_sync(layer) is False
    assert await hass.data[DOMAIN][ENTITIES][THERMOSTAT].gw_sync(layer) is True
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "off"
    assert (len(calls.of("light", "turn_on", LAMP)), len(calls.of("cover", "set_cover_position", BLIND))) == before
    assert hass.states.get(TRV).attributes["temperature"] == 23


async def test_hold_stops_programs_and_away_switch_follows_it(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Home/Away: away = the whole calendar on hold (a running program lifts, the device
    follows the fixed classes), stored; home = the program applies again."""
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm"), timedelta(hours=-1), timedelta(hours=10))
    await tick(hass, freezer, timedelta(minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 23
    manager = async_get_manager(hass)
    await hass.services.async_call("gungors", "hold_programs", {}, blocking=True)
    await hass.async_block_till_done()
    assert manager.on_hold is True
    assert hass.states.get("calendar.program").attributes["on_hold"] is True
    assert manager.paused_now() == []  # a hold is not a pause of the entries
    # the program's limit (min 23) is lifted: a request below it is no longer brought up
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": THERMOSTAT, "temperature": 20}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(TRV).attributes["temperature"] == 20
    stored = await manager._store.async_load()
    assert stored["on_hold"] is True
    await hass.services.async_call("gungors", "resume_programs", {}, blocking=True)
    await hass.async_block_till_done()
    assert manager.on_hold is False
    assert hass.states.get(TRV).attributes["temperature"] == 23


async def test_timeless_switch_and_one_program_per_room(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """A timeless program has a stateful switch; a timed class program wins in a room: it ends the
    run when it starts, and a run started while it runs ends at once (the switch goes off); Away holds the calendar then syncs."""
    import json  # noqa: PLC0415

    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    manager = async_get_manager(hass)
    await hass.services.async_call(
        "gungors", "save_timeless_program",
        {"entity_id": "calendar.program", "summary": "Kaan uyku",
         "description": json.dumps(bedroom(heat_preset="cozy"))}, blocking=True)
    await hass.async_block_till_done()
    switch = "select.gungor_customizations_kaan_uyku"
    assert hass.states.get(switch).state == "off"
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "manual"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "manual"
    assert hass.states.get(switch).attributes["program_state"] == "running"
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "off"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"
    # a timed program starting later in the room ends the run
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "manual"}, blocking=True)
    await hass.async_block_till_done()
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm"), timedelta(minutes=10), timedelta(hours=5))
    assert hass.states.get(switch).state == "manual"
    await tick(hass, freezer, timedelta(minutes=11))
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"
    assert not manager.is_running(next(iter(manager.timeless)))
    # a run cannot start while the timed program runs: the timed program wins
    from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415

    with pytest.raises(HomeAssistantError, match="cannot start"):
        await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "manual"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"
    assert manager.paused_now() == []
    # Away: hold, then sync
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.gungor_customizations_tatil_modu"}, blocking=True)
    await hass.async_block_till_done()
    assert manager.on_hold is True
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.gungor_customizations_tatil_modu"}, blocking=True)
    await hass.async_block_till_done()
    assert manager.on_hold is False
    # deleting the program removes its switch
    uid = next(iter(manager.timeless))
    await hass.services.async_call("gungors", "delete_timeless_program",
                                   {"entity_id": "calendar.program", "uid": uid}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch) is None


async def test_timed_program_switch_and_away_skip_run(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Every timed program has a switch (on = the calendar starts it); Away switches off the
    `away: skip` programs (the default) and leaves `away: run` ones; coming home switches
    every timed program on again, a missed start included."""
    from custom_components.gungors.defaults import async_get_defaults  # noqa: PLC0415
    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    manager = async_get_manager(hass)
    await add_entry(hass, "Bebek", bedroom(heat_preset="warm"), timedelta(hours=-1), timedelta(hours=10))
    await tick(hass, freezer, timedelta(minutes=1))
    switch = "select.gungor_customizations_bebek"
    assert hass.states.get(switch).state == "auto"
    assert hass.states.get(switch).attributes["program_state"] == "running"
    assert hass.states.get(TRV).attributes["temperature"] == 23
    # off: the program ends now and the calendar does not start it
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "off"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"
    assert [p["state"] for p in manager.programs()] == ["off"]
    assert manager.paused_now() == []
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "auto"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).attributes["program_state"] == "running"
    # Away: skip is the default
    away = "switch.gungor_customizations_tatil_modu"
    await hass.services.async_call("switch", "turn_on", {"entity_id": away}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"
    assert hass.states.get("calendar.program") is not None  # the calendar never stops
    # home: every timed program is on again and the running one applies at once
    await hass.services.async_call("switch", "turn_off", {"entity_id": away}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "auto"
    assert hass.states.get(switch).attributes["program_state"] == "running"
    # away: run keeps the program
    async_get_defaults(hass).config.classes["bedroom"].away = "run"
    await hass.services.async_call("switch", "turn_on", {"entity_id": away}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "auto"
    assert manager.disabled == set()


async def test_away_stops_timeless_runs_and_leaves_them_off(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Away stops a timeless run (`away: skip`); coming home does not restart it, and a run
    started while away stays."""
    import json  # noqa: PLC0415

    await setup_all(hass)
    await hass.services.async_call(
        "gungors", "save_timeless_program",
        {"entity_id": "calendar.program", "summary": "Kaan uyku",
         "description": json.dumps(bedroom(heat_preset="cozy"))}, blocking=True)
    await hass.async_block_till_done()
    switch = "select.gungor_customizations_kaan_uyku"
    away = "switch.gungor_customizations_tatil_modu"
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "manual"}, blocking=True)
    await hass.async_block_till_done()
    await hass.services.async_call("switch", "turn_on", {"entity_id": away}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "off"
    await hass.services.async_call("select", "select_option", {"entity_id": switch, "option": "manual"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "manual"  # on demand, also away
    await hass.services.async_call("switch", "turn_off", {"entity_id": away}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "manual"


async def test_on_demand_is_an_element_of_the_programs_when(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """A program with timings and an on-demand element is one program: one switch; the press
    outside the timings starts the on-demand run (its own duration), inside it pauses the timed one."""
    import json  # noqa: PLC0415

    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    manager = async_get_manager(hass)
    await add_entry(hass, "Kaan uyku", bedroom(heat_preset="cozy"), timedelta(hours=3), timedelta(hours=8))
    await hass.services.async_call(
        "gungors", "save_timeless_program",
        {"entity_id": "calendar.program", "summary": "Kaan uyku",
         "description": json.dumps({**bedroom(heat_preset="cozy"), "on_demand": "2h"})}, blocking=True)
    await hass.async_block_till_done()
    assert [p["timeless"] for p in manager.programs() if p["summary"] == "Kaan uyku"] == [False, True]
    switch = "select.gungor_customizations_kaan_uyku"
    assert hass.states.get(switch).state == "auto"  # the timed switch; no second one for the on-demand element
    assert hass.states.get(switch.replace("uyku", "uyku_2")) is None
    # the on-demand entry never happens by itself
    assert not [i for i in manager.instances(dt_util.now(), dt_util.now() + timedelta(days=1)) if i.uid == manager.timeless_uid("Kaan uyku")]
    assert await manager.async_press(["Kaan uyku"]) == "started"  # outside the timings: the on-demand run
    uid = manager.timeless_uid("Kaan uyku")
    run = manager._run_of(uid)
    assert run is not None and run.end - run.start == timedelta(hours=2)
    assert await manager.async_press(["Kaan uyku"]) == "stopped"
    assert not manager.is_running(uid)
    # saved in the calendar next to the timings, not in the store
    stored = await manager._store.async_load()
    assert "timeless" not in stored


async def test_select_modes_manual_returns_to_auto(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """A program with timings and an on-demand element is a select off / auto / manual: manual
    starts the run (the timed program is off meanwhile), and when the run ends the program is
    auto again. An on-demand-only program offers off / manual."""
    import json  # noqa: PLC0415

    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    manager = async_get_manager(hass)
    await add_entry(hass, "Kaan uyku", bedroom(heat_preset="cozy"), timedelta(hours=3), timedelta(hours=8))
    for name in ("Kaan uyku", "Banyo"):
        await hass.services.async_call(
            "gungors", "save_timeless_program",
            {"entity_id": "calendar.program", "summary": name,
             "description": json.dumps({**bedroom(heat_preset="cozy"), "on_demand": "2h"})}, blocking=True)
    await hass.async_block_till_done()
    kaan = "select.gungor_customizations_kaan_uyku"
    banyo = "select.gungor_customizations_banyo"
    assert hass.states.get(kaan).attributes["options"] == ["off", "auto", "manual"]
    assert hass.states.get(banyo).attributes["options"] == ["off", "manual"]
    assert hass.states.get(kaan).state == "auto"

    async def select(entity: str, option: str) -> None:
        await hass.services.async_call(
            "select", "select_option", {"entity_id": entity, "option": option}, blocking=True)
        await hass.async_block_till_done()

    await select(kaan, "manual")
    assert hass.states.get(kaan).state == "manual"
    await tick(hass, freezer, timedelta(hours=2, minutes=1))
    await hass.async_block_till_done()
    assert hass.states.get(kaan).state == "auto"  # the run ended: auto again
    assert manager.disabled == set() and manager.rearm == set()
    await select(kaan, "manual")
    await select(kaan, "auto")  # auto ends the run
    assert hass.states.get(kaan).state == "auto" and not manager.is_running(manager.timeless_uid("Kaan uyku"))
    await select(kaan, "manual")
    await select(kaan, "off")  # off ends the run and stays off
    assert hass.states.get(kaan).state == "off" and manager.rearm == set()
    await tick(hass, freezer, timedelta(hours=3))
    assert hass.states.get(kaan).state == "off"
    await select(banyo, "manual")
    assert hass.states.get(banyo).state == "manual"
    await tick(hass, freezer, timedelta(hours=2, minutes=1))
    assert hass.states.get(banyo).state == "off"


async def test_select_manual_keeps_calendar_and_auto_wins(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Manual does not switch the calendar off: an auto program stays auto-armed during its
    run, manual -> auto never passes through `off`, a run cannot start while the calendar
    entry runs, and a calendar entry that starts ends the run (auto wins)."""
    import json  # noqa: PLC0415

    from custom_components.gungors.program import async_get_manager  # noqa: PLC0415

    await setup_all(hass)
    manager = async_get_manager(hass)
    await add_entry(hass, "Kaan uyku", bedroom(heat_preset="cozy"), timedelta(hours=3), timedelta(hours=8))
    await hass.services.async_call(
        "gungors", "save_timeless_program",
        {"entity_id": "calendar.program", "summary": "Kaan uyku",
         "description": json.dumps({**bedroom(heat_preset="cozy"), "on_demand": "5h"})}, blocking=True)
    await hass.async_block_till_done()
    kaan = "select.gungor_customizations_kaan_uyku"
    seen: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda e: seen.append(e.data["new_state"].state) if e.data["entity_id"] == kaan else None,
    )

    async def select(option: str) -> None:
        await hass.services.async_call(
            "select", "select_option", {"entity_id": kaan, "option": option}, blocking=True)
        await hass.async_block_till_done()

    await select("manual")
    assert manager.disabled == set() and manager.rearm == set()  # the calendar stays on
    await select("auto")
    assert seen == ["manual", "auto"]  # never off on the way
    await select("off")
    assert hass.states.get(kaan).state == "off"
    await select("auto")
    assert hass.states.get(kaan).state == "auto"
    await select("manual")
    # the entry starts in 3 h while the 5 h run goes: the run ends, auto wins
    await tick(hass, freezer, timedelta(hours=3, minutes=1))
    assert hass.states.get(kaan).state == "auto"
    assert not manager.is_running(manager.timeless_uid("Kaan uyku"))
    # the entry runs now: manual is refused
    with pytest.raises(HomeAssistantError):
        await select("manual")
    assert hass.states.get(kaan).state == "auto"
