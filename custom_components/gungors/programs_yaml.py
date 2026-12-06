"""A program as one YAML text: its body (class, target, fields or rules) and its `when` list.

```yaml
name: Kaan uyku
class: bedroom
target: {area_id: bebek}
fields: {heat_preset: cozy, coverlight: true}
when:
  - {start: kaan_sleep_time, end: wakeup_time}            # every day
  - {start: "13:00", end: "15:00", days: [mon, tue, wed]}  # on these weekdays
  - on_demand: 3h                                          # started on demand, runs 3 h
```

`start` / `end`: a clock time (`"13:00"`), `sunrise` / `sunset` or a house time field, with an optional
offset (`sunset-30m`); `days`: weekdays (`mon`..`sun`), every day when missing. `on_demand` stands
alone in its element. The calendar entries of the program (program.py) are made from this text.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import re
import unicodedata
import uuid
from typing import Any

from ical.event import Event
from ical.types import Frequency, Recur
import voluptuous as vol
import yaml

from .rules import (
    Program, dump_program, duration_text, parse_duration, parse_program, parse_sun_time,
)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_BYDAY = dict(zip(DAYS, ("MO", "TU", "WE", "TH", "FR", "SA", "SU"), strict=True))
_CLOCK = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
# Entries of a recurring program start on this Monday; the recurrence carries them forward.
ANCHOR = datetime(2020, 1, 6)
BODY_KEYS = {"class", "target", "fields", "light", "climate", "cover", "camera", "preheat"}


@dataclass(frozen=True)
class When:
    start: str | None = None
    end: str | None = None
    days: tuple[str, ...] = ()
    on_demand: timedelta | None = None


@dataclass(frozen=True)
class ProgramDef:
    name: str
    body: dict[str, Any]
    when: tuple[When, ...] = field(default=())

    @property
    def on_demand(self) -> timedelta | None:
        return next((w.on_demand for w in self.when if w.on_demand is not None), None)


def _time(key: str, value: Any) -> str:
    text = str(value).strip()
    if _CLOCK.match(text):
        hour, minute = text.split(":")
        return f"{int(hour):02d}:{minute}"
    parse_sun_time(key, text)  # raises vol.Invalid
    return text


def _when(item: Any) -> When:
    if not isinstance(item, dict) or not item:
        raise vol.Invalid(f"when: an element is a mapping, got {item!r}")
    unknown = set(item) - {"start", "end", "days", "on_demand"}
    if unknown:
        raise vol.Invalid(f"when: unknown keys {', '.join(sorted(map(str, unknown)))}")
    if "on_demand" in item:
        if set(item) != {"on_demand"}:
            raise vol.Invalid("when: on_demand stands alone in its element")
        return When(on_demand=parse_duration("on_demand", item["on_demand"]))
    if "start" not in item or "end" not in item:
        raise vol.Invalid("when: a timing needs start and end")
    days = item.get("days") or []
    days = [days] if isinstance(days, str) else list(days)
    bad = [d for d in days if str(d).lower() not in DAYS]
    if bad:
        raise vol.Invalid(f"when: days are {', '.join(DAYS)}, got {', '.join(map(str, bad))}")
    return When(
        start=_time("start", item["start"]), end=_time("end", item["end"]),
        days=tuple(sorted({str(d).lower() for d in days}, key=DAYS.index)),
    )


def parse_program_def(source: str | dict[str, Any]) -> ProgramDef:
    """The program YAML -> ProgramDef; raises vol.Invalid."""
    if isinstance(source, str):
        try:
            data = yaml.safe_load(source)
        except yaml.YAMLError as err:
            raise vol.Invalid(f"not valid YAML: {err}") from err
    else:
        data = source
    if not isinstance(data, dict):
        raise vol.Invalid("a program is a mapping")
    name = str(data.get("name") or "").strip()
    if not name:
        raise vol.Invalid("a program needs a name")
    unknown = set(data) - BODY_KEYS - {"name", "when"}
    if unknown:
        raise vol.Invalid(f"unknown keys: {', '.join(sorted(map(str, unknown)))}")
    whens = data.get("when") or []
    if not isinstance(whens, list):
        raise vol.Invalid("when: a list")
    parsed = tuple(_when(w) for w in whens)
    if sum(w.on_demand is not None for w in parsed) > 1:
        raise vol.Invalid("when: one on_demand element at most")
    body = {k: v for k, v in data.items() if k in BODY_KEYS}
    fields = body.get("fields")
    if isinstance(fields, dict):
        # fields renamed in 3.10 (`heat` -> `heat_preset`, ...): the new name is kept
        from .classes import RENAMES  # noqa: PLC0415

        renamed = dict(fields)
        for new, old in RENAMES.items():
            if old in renamed:
                value = renamed.pop(old)
                renamed.setdefault(new, value)
        body["fields"] = renamed
    parse_program(yaml.safe_dump(body))  # the body must be a valid program body
    return ProgramDef(name, body, parsed)


def dump_program_def(program: ProgramDef) -> str:
    """The YAML text of a program (key order: name, body, when)."""
    lines = [f"name: {yaml.safe_dump(program.name, width=1000).splitlines()[0]}"]
    body = parse_program(yaml.safe_dump(program.body))
    lines += dump_program(body).splitlines()
    lines.append("when:")
    for w in program.when:
        if w.on_demand is not None:
            lines.append(f"  - on_demand: {duration_text(w.on_demand)}")
            continue
        days = f", days: [{', '.join(w.days)}]" if w.days else ""
        lines.append(f'  - {{start: "{w.start}", end: "{w.end}"{days}}}')
    return "\n".join(lines) + "\n"


def timing_event(program: ProgramDef, when: When, uid: str, rule_text: str) -> Event:
    """The calendar entry of one timing. A clock time becomes the entry's own time; a sun or
    house-time term goes in the description (`start:` / `end:`), the entry's time is then a
    stand-in the occurrence logic replaces (program.occurrence_times)."""
    assert when.start is not None and when.end is not None
    start_clock = _CLOCK.match(when.start)
    end_clock = _CLOCK.match(when.end)
    start = datetime.combine(ANCHOR.date(), datetime.min.time())
    if start_clock:
        start = start.replace(hour=int(start_clock.group(1)), minute=int(start_clock.group(2)))
    else:
        start = start.replace(hour=12)
    end = datetime.combine(ANCHOR.date(), datetime.min.time())
    if end_clock:
        end = end.replace(hour=int(end_clock.group(1)), minute=int(end_clock.group(2)))
    else:
        end = start + timedelta(minutes=30)
    if end <= start:
        end += timedelta(days=1)
    freq = f"FREQ=WEEKLY;BYDAY={','.join(_BYDAY[d] for d in when.days)}" if when.days else "FREQ=DAILY"
    return Event(
        uid=uid, summary=program.name, dtstart=start, dtend=end,
        rrule=Recur.from_rrule(freq), description=rule_text,
    )


# --- program <-> calendar entries -----------------------------------------------------


def name_key(name: str) -> str:
    """A program name for matching: case and accents ignored."""
    folded = unicodedata.normalize("NFKD", name.strip().casefold().replace("\u0131", "i"))
    return "".join(c for c in folded if not unicodedata.combining(c))


def body_program(defn: ProgramDef) -> Program:
    return parse_program(yaml.safe_dump(defn.body))


def def_to_events(
    puid: str, defn: ProgramDef, uids: list[str], od_uid: str | None
) -> tuple[list[Event], list[str], str | None]:
    """The calendar entries of a program: one per timing (uids kept by position, new ones made
    when the list grew) and, for its `on_demand`, an entry that never happens (an old one in the
    distant past: its description carries `on_demand`). Returns them with the uids used."""
    body = body_program(defn)
    events: list[Event] = []
    used: list[str] = []
    timings = [w for w in defn.when if w.on_demand is None]
    for index, when in enumerate(timings):
        uid = uids[index] if index < len(uids) else uuid.uuid1().hex
        used.append(uid)
        sun: dict[str, Any] = {}
        for key in ("start", "end"):
            value = getattr(when, key)
            if value is not None and not _CLOCK.match(value):
                sun[key] = parse_sun_time(key, value)
        events.append(timing_event(defn, when, uid, dump_program(replace(body, **sun))))
    od = defn.on_demand
    od_used = None
    if od is not None:
        od_used = od_uid or puid
        events.append(Event(
            uid=od_used, summary=defn.name, dtstart=datetime(2000, 1, 1),
            dtend=datetime(2000, 1, 1, 0, 1), description=dump_program(replace(body, on_demand=od)),
        ))
    return events, used, od_used


def _clock_text(value: datetime) -> str:
    return f"{value.hour:02d}:{value.minute:02d}" + (f":{value.second:02d}" if value.second else "")


def _event_when(event: Event, program: Program) -> When | None:
    """The timing of a calendar entry, or None when it has no YAML form."""
    start, end = event.dtstart, event.dtend
    if not isinstance(start, datetime) or not isinstance(end, datetime) or event.recurrence_id:
        return None
    if event.exdate or event.rdate:
        return None
    rule = event.rrule
    days: tuple[str, ...] = ()
    if rule is None:
        return None
    if rule.interval != 1 or rule.until or rule.count or rule.by_month_day or rule.by_month \
            or rule.by_setpos or rule.by_hour or rule.by_minute or rule.by_second \
            or rule.by_year_day or rule.by_week_no:
        return None
    if rule.freq == Frequency.WEEKLY:
        if not rule.by_weekday or any(d.occurrence for d in rule.by_weekday):
            return None
        names = {v: k for k, v in _BYDAY.items()}
        days = tuple(sorted({names[d.weekday.value] for d in rule.by_weekday}, key=DAYS.index))
        if len(days) == 7:
            days = ()
    elif rule.freq != Frequency.DAILY or rule.by_weekday:
        return None
    return When(
        start=str(program.start) if program.start is not None else _clock_text(start),
        end=str(program.end) if program.end is not None else _clock_text(end),
        days=days,
    )


def events_to_defs(
    events: list[Event],
) -> tuple[dict[str, dict[str, Any]], list[Event]]:
    """Calendar entries -> programs (the migration): entries of a class program with the same
    name (the part before ` \u00b7 `) are one program, the on-demand entries join the program of
    their name. Returns {puid: {"def", "uids", "od"}} and the entries without a YAML form
    (one-off, odd repeats, unreadable), which stay as they are."""
    groups: dict[str, dict[str, Any]] = {}
    keep: list[Event] = []
    for event in events:
        try:
            program = parse_program(event.description)
        except vol.Invalid:
            keep.append(event)
            continue
        if program.timeless:
            keep.append(event)  # a run
            continue
        summary = str(event.summary or "")
        name = summary.split(" \u00b7 ", 1)[0].strip() if program.klass else summary.strip()
        key = name_key(name) if program.klass else event.uid
        body = yaml.safe_load(dump_program(replace(program, start=None, end=None, on_demand=None)))
        group = groups.setdefault(key, {"name": name, "body": body, "when": [], "uids": [], "od": None, "puid": event.uid, "events": []})
        if program.on_demand is not None:
            group["od"] = event.uid
            group["when"].append(When(on_demand=program.on_demand))
            group["events"].append(event)
            continue
        when = _event_when(event, program)
        if when is None:
            keep.append(event)
            continue
        group["when"].append(when)
        group["uids"].append(event.uid)
        group["events"].append(event)
    result: dict[str, dict[str, Any]] = {}
    for group in groups.values():
        timings = [w for w in group["when"] if w.on_demand is None]
        if not timings and group["od"] is None:
            continue
        ordered = timings + [w for w in group["when"] if w.on_demand is not None]
        if group["od"] is not None and group["uids"]:
            group["puid"] = group["uids"][0]
        elif group["od"] is not None:
            group["puid"] = group["od"]
        result[group["puid"]] = {
            "def": ProgramDef(group["name"], group["body"], tuple(ordered)),
            "uids": group["uids"], "od": group["od"],
        }
    return result, keep
