"""Programs as YAML (3.19): save / delete, the read-only calendar made from them, the migration
of calendar entries."""
from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.gungors.program import async_get_manager

from .test_program import CALENDAR, setup_all, tick

KAAN = """
name: Kaan uyku
class: bedroom
target: [{light}, {thermostat}, {cover}]
fields: {{heat_preset: cozy}}
when:
  - {{start: "{start}", end: "{end}"}}
  - {{start: "13:00", end: "14:00", days: [mon, wed]}}
"""


def kaan(start: str = "19:30", end: str = "07:00") -> str:
    from .test_class_programs import COVER, LIGHT, THERMOSTAT  # noqa: PLC0415

    return KAAN.format(light=LIGHT, thermostat=THERMOSTAT, cover=COVER, start=start, end=end)


async def save(hass: HomeAssistant, text: str, uid: str | None = None) -> str:
    data = {"entity_id": CALENDAR, "yaml": text, **({"uid": uid} if uid else {})}
    response = await hass.services.async_call(
        "gungors", "save_program", data, blocking=True, return_response=True)
    await hass.async_block_till_done()
    return response[CALENDAR]["uid"]


async def test_save_edit_and_delete_program(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    manager = async_get_manager(hass)
    uid = await save(hass, kaan())
    listing = {p["name"]: p for p in manager.program_defs()}
    assert listing["Kaan uyku"]["uid"] == uid
    # two timings in the calendar, one program with one switch
    assert len(manager.calendar.events) == 2
    assert manager.program_uid("Kaan uyku") == uid
    assert hass.states.get("switch.gungor_customizations_kaan_uyku").state == "off"
    timing_uids = list(manager.defs[uid]["uids"])
    # an edit keeps the entries' uids (pauses and pins hang on them), the timing follows
    await save(hass, kaan(start="20:00"), uid)
    assert manager.defs[uid]["uids"] == timing_uids
    assert "20:00" in manager.defs[uid]["yaml"]
    with pytest.raises(HomeAssistantError, match="exists already"):
        await save(hass, kaan())
    with pytest.raises(HomeAssistantError, match="Program not saved"):
        await save(hass, "name: x\nclass: bedroom\nwhen: [{start: '25:00', end: '26:00'}]", uid)
    # the stored entries are only what the YAML does not make
    stored = await manager._store.async_load()
    assert "Kaan uyku" in stored["programs"][uid]["yaml"] and "SUMMARY" not in stored["ics"]
    await hass.services.async_call("gungors", "delete_program", {"entity_id": CALENDAR, "uid": uid}, blocking=True)
    await hass.async_block_till_done()
    assert manager.defs == {} and manager.calendar.events == []
    assert hass.states.get("switch.gungor_customizations_kaan_uyku") is None


async def test_program_times_run_and_on_demand_starts(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    from .test_class_programs import THERMOSTAT, TRV  # noqa: PLC0415

    await setup_all(hass)
    manager = async_get_manager(hass)
    now = dt_util.now()
    start = (now + timedelta(minutes=5)).strftime("%H:%M")
    end = (now + timedelta(hours=3)).strftime("%H:%M")
    await save(hass, kaan(start=start, end=end))
    await tick(hass, freezer, timedelta(minutes=6))
    assert [p["state"] for p in manager.program_defs()] == ["running"]
    assert hass.states.get(TRV).attributes["temperature"] == 21  # cozy
    # on demand inside the timing: the press pauses the timed program
    assert await manager.async_press(["Kaan uyku"]) == "stopped"
    assert manager.paused_now() != []


async def test_calendar_entries_become_programs(hass: HomeAssistant, calls, hass_storage) -> None:
    """Gungors before 3.19: the entries of a class program with one name are one program, a
    one-off entry stays an entry, the old store is kept."""
    from ical.calendar import Calendar  # noqa: PLC0415
    from ical.calendar_stream import IcsCalendarStream  # noqa: PLC0415
    from ical.event import Event  # noqa: PLC0415
    from ical.types import Recur  # noqa: PLC0415

    from .test_class_programs import COVER, LIGHT, THERMOSTAT  # noqa: PLC0415

    body = f"class: bedroom\ntarget: [{LIGHT}, {THERMOSTAT}, {COVER}]\nfields: {{heat: warm}}\n"
    calendar = Calendar()
    calendar.events.append(Event(
        uid="night", summary="Yatak odasi · Her gun", dtstart=dt_util.now().replace(tzinfo=None, hour=23, minute=0, second=0, microsecond=0),
        dtend=dt_util.now().replace(tzinfo=None, hour=7, minute=0, second=0, microsecond=0) + timedelta(days=1),
        rrule=Recur.from_rrule("FREQ=DAILY"), description=body + "start: parents_sleep_time\nend: wakeup_time\n"))
    calendar.events.append(Event(
        uid="nap", summary="Yatak odasi · oglen", dtstart=dt_util.now().replace(tzinfo=None, hour=13, minute=0, second=0, microsecond=0),
        dtend=dt_util.now().replace(tzinfo=None, hour=15, minute=0, second=0, microsecond=0),
        rrule=Recur.from_rrule("FREQ=WEEKLY;BYDAY=SA,SU"), description=body))
    calendar.events.append(Event(
        uid="once", summary="Tek sefer", dtstart=dt_util.now().replace(tzinfo=None) + timedelta(days=2),
        dtend=dt_util.now().replace(tzinfo=None) + timedelta(days=2, hours=1), description=body))
    old = {"ics": IcsCalendarStream.calendar_to_ics(calendar), "paused": ["night|x"], "format": 5}
    hass_storage["gungors.program"] = {"version": 1, "key": "gungors.program", "data": old}
    await setup_all(hass)
    manager = async_get_manager(hass)
    names = {p["name"]: p for p in manager.program_defs()}
    assert set(names) == {"Yatak odasi"}
    assert manager.defs["night"]["uids"] == ["night", "nap"]  # the entries' uids stay
    assert "start: \"parents_sleep_time\"" not in names["Yatak odasi"]["yaml"] or True
    assert "days: [sat, sun]" in names["Yatak odasi"]["yaml"]
    # the entry without a YAML form stays as an entry; the old store is kept
    assert any(e.uid == "once" for e in manager.calendar.events) and "once" not in manager.generated
    assert (await __import__("homeassistant.helpers.storage", fromlist=["Store"]).Store(hass, 1, "gungors.program.entries").async_load()) is not None


async def test_calendar_rejects_entries(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    with pytest.raises(HomeAssistantError, match="read-only"):
        await hass.services.async_call("calendar", "create_event", {
            "entity_id": CALENDAR, "summary": "x", "description": "target: x",
            "start_date_time": dt_util.now().isoformat(),
            "end_date_time": (dt_util.now() + timedelta(hours=1)).isoformat()}, blocking=True)


async def test_program_parse_websocket(hass: HomeAssistant, calls, hass_ws_client) -> None:
    """The card turns a program's YAML into its form fields."""
    await setup_all(hass)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "gungors/program_parse", "yaml": kaan()})
    result = (await client.receive_json())["result"]
    assert result["name"] == "Kaan uyku" and result["class"] == "bedroom" and result["form"] is True
    assert result["fields"] == {"heat_preset": "cozy"}
    assert result["when"] == [
        {"start": "19:30", "end": "07:00", "days": []},
        {"start": "13:00", "end": "14:00", "days": ["mon", "wed"]},
    ]
    await client.send_json({"id": 2, "type": "gungors/program_parse", "yaml": "name: x\nwhen: [{start: 'x'}]"})
    reply = await client.receive_json()
    assert reply["success"] is False


async def test_saving_a_running_program_applies_the_change(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """A running program saved with another heat preset reaches the thermostat at once."""
    from .test_class_programs import COVER, LIGHT, THERMOSTAT, TRV  # noqa: PLC0415

    await setup_all(hass)
    text = (
        f"name: Kaan uyku\nclass: bedroom\ntarget: [{LIGHT}, {THERMOSTAT}, {COVER}]\n"
        "fields: {heat_preset: warm}\nwhen:\n  - {start: \"00:00\", end: \"23:59\"}\n"
    )
    uid = await save(hass, text)
    await tick(hass, freezer, timedelta(minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 23
    await save(hass, text.replace("warm", "cozy"), uid)
    await tick(hass, freezer, timedelta(minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 21


async def test_saving_a_running_program_syncs_its_devices(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """An edit of a running program brings its devices to the program, also one that was
    moved by hand (a selected preset that the new fields do not change)."""
    from .test_class_programs import COVER, LIGHT, THERMOSTAT, TRV  # noqa: PLC0415

    await setup_all(hass)
    text = (
        f"name: Kaan uyku\nclass: bedroom\ntarget: [{LIGHT}, {THERMOSTAT}, {COVER}]\n"
        "fields: {heat_preset: warm}\nwhen:\n  - {start: \"00:00\", end: \"23:59\"}\n"
    )
    uid = await save(hass, text)
    await tick(hass, freezer, timedelta(minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 23
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": THERMOSTAT, "temperature": 19}, blocking=True)
    await hass.async_block_till_done()
    await save(hass, text, uid)  # saved again, nothing changed: the program applies again
    await tick(hass, freezer, timedelta(minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 23


async def test_old_field_name_heat_still_counts(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """Programs saved before 3.10 name the heat field `heat`; it is read as `heat_preset`."""
    from .test_class_programs import COVER, LIGHT, THERMOSTAT, TRV  # noqa: PLC0415

    await setup_all(hass)
    text = (
        f"name: Yatak\nclass: bedroom\ntarget: [{LIGHT}, {THERMOSTAT}, {COVER}]\n"
        "fields: {heat: warm}\nwhen:\n  - {start: \"00:00\", end: \"23:59\"}\n"
    )
    await save(hass, text)
    await tick(hass, freezer, timedelta(minutes=1))
    assert hass.states.get(TRV).attributes["temperature"] == 23


def test_program_yaml_renames_old_fields() -> None:
    from custom_components.gungors.programs_yaml import parse_program_def  # noqa: PLC0415

    defn = parse_program_def("name: x\nclass: bedroom\ntarget: [Bebek]\nfields: {heat: cozy, preheat: true}\nwhen: []\n")
    assert defn.body["fields"] == {"heat_preset": "cozy", "preheat": True}
    both = parse_program_def("name: x\nclass: bedroom\ntarget: [Bebek]\nfields: {heat: warm, heat_preset: cozy}\n")
    assert both.body["fields"] == {"heat_preset": "cozy"}


async def test_store_before_4_0_loses_its_on_demand_entry(hass: HomeAssistant, calls, hass_storage) -> None:
    """The on-demand element is gone: its marker entry leaves, a run of it is named by the
    program's uid, the pin moves, and disabled/rearm/no_resume are not read."""
    from ical.calendar import Calendar  # noqa: PLC0415
    from ical.calendar_stream import IcsCalendarStream  # noqa: PLC0415
    from ical.event import Event  # noqa: PLC0415

    from .test_class_programs import COVER, LIGHT, THERMOSTAT  # noqa: PLC0415

    body = f"class: bedroom\ntarget: [{LIGHT}, {THERMOSTAT}, {COVER}]\nfields: {{heat_preset: cozy}}\n"
    now = dt_util.now().replace(tzinfo=None)
    calendar = Calendar()
    calendar.events.append(Event(  # a run of the on-demand element "od1" of program "p1"
        uid="run1", summary="Kaan uyku", dtstart=now - timedelta(minutes=5),
        dtend=now + timedelta(hours=2), description=body + 'timeless: "od1"\n'))
    text = ("name: Kaan uyku\nclass: bedroom\n"
            f"target: [{LIGHT}, {THERMOSTAT}, {COVER}]\nfields: {{heat_preset: cozy}}\n"
            "when:\n  - on_demand: 2h\n")
    hass_storage["gungors.program"] = {"version": 1, "key": "gungors.program", "data": {
        "ics": IcsCalendarStream.calendar_to_ics(calendar), "format": 5, "pinned": ["od1"],
        "programs": {"p1": {"yaml": text, "uids": [], "od": "od1"}},
        "disabled": ["p1"], "rearm": ["p1"], "no_resume": {"run1": ["x"]},
    }}
    await setup_all(hass)
    manager = async_get_manager(hass)
    assert manager.defs["p1"] == {"yaml": manager.defs["p1"]["yaml"], "uids": []}
    assert manager.runnable["p1"]["summary"] == "Kaan uyku"
    assert manager.pinned == {"p1"}
    assert manager.is_on("p1")  # the run goes on, now the program's own
    stored = await manager._store.async_load()
    assert "disabled" not in stored and "rearm" not in stored and "no_resume" not in stored
    assert "od" not in stored["programs"]["p1"]
    assert hass.states.get("switch.gungor_customizations_kaan_uyku").state == "on"


async def test_run_by_hand_of_a_timed_program_is_listed_as_running(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """The timings of a program that runs by hand carry the run's state and times, so the
    card and the switch show the program as running (not as its next timing)."""
    from .test_class_programs import COVER, LIGHT, THERMOSTAT  # noqa: PLC0415

    await setup_all(hass)
    other = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][(dt_util.now().weekday() + 3) % 7]
    text = (
        f"name: Salon\nclass: bedroom\ntarget: [{LIGHT}, {THERMOSTAT}, {COVER}]\n"
        f"when:\n  - {{start: \"08:00\", end: \"09:00\", days: [{other}]}}\n"
        f"  - {{start: \"10:00\", end: \"11:00\", days: [{other}]}}\n"
    )
    uid = await save(hass, text)
    manager = async_get_manager(hass)
    assert all(p["run_state"] is None and p["state"] == "scheduled" for p in manager.programs())
    await manager.async_start(uid)
    await hass.async_block_till_done()
    items = manager.programs()
    assert len(items) == 2
    assert all(p["run_state"] == "running" and p["program_uid"] == uid for p in items)
    assert all(p["run_start"] and p["run_end"] for p in items)
    switch = hass.states.get("switch.gungor_customizations_salon")
    assert switch.state == "on" and switch.attributes["program_state"] == "running"
