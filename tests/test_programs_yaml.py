"""The program YAML (programs_yaml.py): parse, dump and the calendar entry of a timing."""
from __future__ import annotations

from datetime import timedelta

import pytest
import voluptuous as vol

from custom_components.gungors.programs_yaml import (
    dump_program_def, parse_program_def, timing_event,
)

KAAN = """
name: Kaan uyku
class: bedroom
target: {area_id: bebek}
fields: {heat_preset: cozy, coverlight: true}
when:
  - {start: kaan_sleep_time, end: wakeup_time}
  - {start: "13:00", end: "15:00", days: [wed, mon]}
"""


def test_parse_and_round_trip() -> None:
    program = parse_program_def(KAAN)
    assert program.name == "Kaan uyku" and len(program.when) == 2
    assert [w.start for w in program.when[:2]] == ["kaan_sleep_time", "13:00"]
    assert program.when[1].days == ("mon", "wed")  # in week order
    again = parse_program_def(dump_program_def(program))
    assert again.when == program.when and dump_program_def(again) == dump_program_def(program)


def test_when_may_be_empty_and_on_demand_is_dropped() -> None:
    base = "name: x\nclass: bedroom\ntarget: [bebek]\n"
    for text in (base, base + "when: []\n", base + "when: [{on_demand: 3h}]\n"):  # 3h: gone in 4.0
        program = parse_program_def(text)
        assert program.when == ()
        assert "when: []" in dump_program_def(program)
        assert parse_program_def(dump_program_def(program)).when == ()


@pytest.mark.parametrize("text", [
    "name: x\nclass: bedroom\ntarget: [bebek]\nwhen: [{start: '25:00', end: '26:00'}]",
    "name: x\nclass: bedroom\ntarget: [bebek]\nwhen: [{start: '10:00'}]",
    "name: x\nclass: bedroom\ntarget: [bebek]\nwhen: [{on_demand: 3h, start: '10:00'}]",
    "name: x\nclass: bedroom\ntarget: [bebek]\nwhen: [{start: '10:00', end: '11:00', days: [funday]}]",
    "class: bedroom\ntarget: [bebek]",
    "name: x\nclass: bedroom\ntarget: [bebek]\nwhens: []",
])
def test_invalid(text: str) -> None:
    with pytest.raises(vol.Invalid):
        parse_program_def(text)


def test_timing_event() -> None:
    program = parse_program_def(KAAN)
    event = timing_event(program, program.when[1], "u1", "class: bedroom\n")
    assert (event.dtstart.hour, event.dtend.hour) == (13, 15)
    assert event.rrule.as_rrule_str() == "FREQ=WEEKLY;BYDAY=MO,WE"
    other = parse_program_def("name: x\nclass: bedroom\ntarget: [bebek]\nwhen: [{start: '22:00', end: '06:00'}]")
    night = timing_event(other, other.when[0], "u2", "")
    assert night.dtend - night.dtstart == timedelta(hours=8)  # past midnight
    assert night.rrule.as_rrule_str() == "FREQ=DAILY"
