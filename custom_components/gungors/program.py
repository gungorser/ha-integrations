"""The program manager: entries of `calendar.program` -> rules on gungors entities.

One manager per Home Assistant instance (``hass.data[DOMAIN]["program"]``). It owns
the calendar (an iCalendar kept in ``.storage/gungors.program``), validates every
change to it, and hands each entity with the `program` feature the programs that
are active for it now (features/program.py enforces them).

- An entry's description is its program (rules.py). A change that leaves an
  entry unreadable, names an unknown target, or makes two entries conflict on an
  entity while they overlap in time is refused with an error; only conflicts
  that involve the changed entry are checked, up to a year ahead.
- Targets are resolved again at every refresh (each start and end of an entry),
  so an entity added to an area later is covered too. A conflict that only shows
  up then (an area changed after the entries were saved) keeps the program that
  started first; the later one is skipped for that entity and a notification
  says so.
- An entry's `start`/`end` can be relative to the sun (`sunset-30m`): every
  occurrence gets its real times from its own day's sun (occurrence_times), and
  everything here (conflicts, starts and ends, the calendar) uses those.
- A running occurrence can be paused (`gungors.pause_program`): until it is
  resumed or ends it counts as not active (its limits lift as at an end), and
  resuming applies it again as at a start.
- A timeless program (`timeless` in the store, no time of its own) is started
  and stopped on demand (`gungors.start_program` / `stop_program`): a start adds
  a one-off entry from now (or a later `start`) for `duration` (24 h when not
  given) whose description names the program (`timeless: <uid>`); a stop, its
  end or the program's deletion removes that entry again, so the calendar holds
  at most one entry per timeless program, while it runs or waits to start. While a
  run is active it pauses every running entry it conflicts with (on a shared
  entity, an attribute both can't hold) and resumes them when it ends or is
  paused itself; an entry the user pauses or resumes meanwhile is left as they
  put it. Entries named in the start's `no_resume` are not resumed when the run
  ends: their occurrence stays paused until its own end (ended early for that
  day). `conflicts()` lists what a run would pause, before it starts. Runs skip
  the conflict check on saving.
- Preheat: thermostats also get the programs starting within PREHEAT_HORIZON
  whose climate temperature `min` they should reach by the start (entries
  with `climate: preheat: false` and timeless runs excluded); features/program.py
  opens the window. An occurrence being preheated can be paused like a running
  one; its pause lasts until its end.
- Any entry or timeless program can be pinned (`gungors.pin_program`); the
  program card lists the pinned ones first.
- The values programs clamp come from the default chain (defaults.py); the
  calendar's older `defaults:` are ignored.
- Entries of an older format are written again in the current one once; the
  store as it was before is kept in `.storage/gungors.program.format<N>` (a
  rollback to an older gungors copies it back).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
import datetime
import logging
import unicodedata
import uuid
from typing import TYPE_CHECKING, Any

from astral import Observer
from astral import sun as astral_sun
from ical.calendar import Calendar
from ical.calendar_stream import IcsCalendarStream
from ical.event import Event
import voluptuous as vol
import yaml

from homeassistant.components import persistent_notification
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .classes import RENAMES
from .classes import Instance as ClassInstance
from .programs_yaml import (
    ProgramDef,
    When,
    def_to_events,
    dump_program_def,
    events_to_defs,
    parse_program_def,
)
from .rules import (
    DOMAINS,
    Program,
    SunTime,
    dump_program,
    parse_program,
    rules_conflict,
)

if TYPE_CHECKING:
    from .features.program import Program as ProgramFeature

_LOGGER = logging.getLogger(__name__)

DATA_MANAGER = "program"
CAMERA_ON_OFF = 1  # CameraEntityFeature.ON_OFF (importing camera needs turbojpeg)
STORAGE_KEY = f"{DOMAIN}.program"
STORAGE_VERSION = 1
# Entry format: 2 = rules carry the set/let flag; 3 = Home Assistant's attribute names;
# 4 = `set` written as `on_start` (rules may carry `allow`); 5 = limits only (min/max,
# colour lists, enforced_presets), grouped by domain.
FORMAT = 5
CHECK_HORIZON = datetime.timedelta(days=366)
# Refresh at least this often (an entry far in the future, a missed timer).
MAX_SLEEP = datetime.timedelta(hours=1)
# How far an occurrence's sun-relative time may lie from the entry's own time
# (the time an entry is stored with is only a guess for sun-relative entries).
SUN_MARGIN = datetime.timedelta(days=1)
# A timeless program runs this long unless a duration is given.
DEFAULT_RUN = datetime.timedelta(hours=24)
# Thermostats hear of programs this far ahead, to preheat for them (features/program.py).
PREHEAT_HORIZON = datetime.timedelta(hours=36)  # plans for the card; a window opens at most `max`/`hours` (3 h) ahead

@dataclass(frozen=True)
class Instance:
    """One occurrence of an entry."""

    uid: str
    recurrence_id: str | None
    summary: str
    start: datetime.datetime
    end: datetime.datetime
    program: Program | None
    error: str | None = None
    event: Event | None = field(default=None, compare=False, repr=False)

    def overlaps(self, other: Instance) -> bool:
        return self.start < other.end and other.start < self.end


def name_key(name: str) -> str:
    """A program name for matching: case and Turkish/other accents ignored."""
    folded = unicodedata.normalize("NFKD", name.strip().casefold().replace("ı", "i"))
    return "".join(c for c in folded if not unicodedata.combining(c))


def instance_key(summary: str) -> str:
    """The instance a class entry is a timing of: its name before " · " (the program card
    writes "Salon · mamadag"), matched like name_key."""
    return name_key(str(summary).split(" · ", 1)[0])


def _as_datetime(value: datetime.date | datetime.datetime) -> datetime.datetime:
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt_util.get_default_time_zone())
        return value
    return datetime.datetime.combine(value, datetime.time(), dt_util.get_default_time_zone())


def sun_moment(hass: HomeAssistant, moment: SunTime, day: datetime.date) -> datetime.datetime | None:
    """`moment` on `day` (house time), None if the sun doesn't rise or set that day.
    A house-wide time field (defaults.py) is its time on that day."""
    if moment.event not in ("sunrise", "sunset"):
        from .defaults import async_get_defaults  # noqa: PLC0415

        value = async_get_defaults(hass).house_fields().get(moment.event)
        try:
            hour, minute = (int(p) for p in str(value).split(":")[:2])
        except (TypeError, ValueError):
            return None
        at = datetime.datetime.combine(
            day, datetime.time(hour, minute), dt_util.get_default_time_zone()
        )
        return at + moment.offset
    # astral.sun with HA's loaded time zone: no zoneinfo file read in the event loop.
    observer = Observer(hass.config.latitude, hass.config.longitude, hass.config.elevation)
    try:
        at = getattr(astral_sun, moment.event)(
            observer, day, tzinfo=dt_util.get_default_time_zone()
        )
    except ValueError:  # polar day or night
        return None
    return dt_util.as_local(at) + moment.offset


def occurrence_times(
    hass: HomeAssistant, program: Program | None, start: datetime.datetime, end: datetime.datetime
) -> tuple[datetime.datetime, datetime.datetime] | None:
    """An occurrence's real start and end: its own times, or relative to the sun.

    A sun-relative start is taken on the occurrence's start day; a sun-relative
    end on its end day, or the first day after the start where it falls after
    it (`sunset` -> `sunrise` runs through the night). None when that day's
    start does not come before the end: that occurrence is left out.
    """
    if program is None or (program.start is None and program.end is None):
        return start, end
    day = dt_util.as_local(start).date()
    if program.start is not None:
        sun_start = sun_moment(hass, program.start, day)
        if sun_start is None:
            return None
        start = sun_start
    if program.end is not None:
        end_day = max(dt_util.as_local(end).date(), day)
        for days in range(3):
            sun_end = sun_moment(hass, program.end, end_day + datetime.timedelta(days=days))
            if sun_end is not None and sun_end > start:
                return start, sun_end
        return None
    return (start, end) if end > start else None


def parse_instance(event: Event) -> tuple[Program | None, str | None]:
    try:
        return parse_program(event.description), None
    except vol.Invalid as err:
        return None, str(err)


def instance_of(event: Event, hass: HomeAssistant | None = None) -> Instance | None:
    """One occurrence with its real times (None: it doesn't happen, see occurrence_times)."""
    start = _as_datetime(event.start)
    end = _as_datetime(event.end)
    if end <= start:
        end = start + datetime.timedelta(minutes=30)
    program, error = parse_instance(event)
    if hass is not None:
        times = occurrence_times(hass, program, start, end)
        if times is None:
            return None
        start, end = times
    return Instance(
        uid=event.uid,
        recurrence_id=event.recurrence_id,
        summary=event.summary or "",
        start=start,
        end=end,
        program=program,
        error=error,
        event=event,
    )


def _run_of_event(event: Event) -> str | None:
    """The timeless program an entry is a run of, else None."""
    if not event.description or "timeless" not in event.description:
        return None
    program, _ = parse_instance(event)
    return program.timeless if program is not None else None


def yaml_text(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data)


def copy_calendar(calendar: Calendar) -> Calendar:
    return IcsCalendarStream.calendar_from_ics(IcsCalendarStream.calendar_to_ics(calendar))


@callback
def async_get_manager(hass: HomeAssistant) -> ProgramManager:
    data = hass.data.setdefault(DOMAIN, {})
    if DATA_MANAGER not in data:
        data[DATA_MANAGER] = ProgramManager(hass)
    return data[DATA_MANAGER]


class ProgramManager:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calendar = Calendar()
        self.configured = False
        self.entities: dict[str, ProgramFeature] = {}
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._assigned: dict[str, list[tuple[str, str, str]]] = {}
        self._skipped: set[tuple[str, str | None, str]] = set()
        self._timer: CALLBACK_TYPE | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []
        self._loaded = False
        # Paused occurrences: "<uid>|<start isoformat>".
        self.paused: set[str] = set()
        # Paused by a timeless run: paused key -> the run's key.
        self.paused_by: dict[str, str] = {}
        # Resumed by the user while a run conflicts: not paused again by runs.
        self.kept: set[str] = set()
        self.pinned: set[str] = set()
        # Away mode (the Home/Away switch): the `skip` programs are switched off meanwhile.
        self.on_hold = False
        # Switched-off timed programs (their group keys, see group_of): the calendar does not
        # start them. A program's switch off = here.
        self.disabled: set[str] = set()
        # Timed programs on `manual` (their on-demand run is going): off meanwhile, back on
        # (`auto`) when the run ends. Group keys.
        self.rearm: set[str] = set()
        # Entries a run does not resume at its end: run entry uid -> entry uids.
        self.no_resume: dict[str, list[str]] = {}
        # Programs as YAML (programs_yaml.py): uid -> {"yaml", "uids" (their timing entries),
        # "od" (the on-demand entry)}. The calendar's entries for them are made from this
        # (`generated`); the store's own entries (runs, entries without a YAML form) stay.
        self.defs: dict[str, dict[str, Any]] = {}
        self.generated: set[str] = set()
        # On-demand programs (the on-demand element of a program's `when`: an entry that never
        # happens by itself, see _marker): uid -> {"summary", "description"}. Rebuilt from the
        # calendar, which keeps them next to the timings.
        self.timeless: dict[str, dict[str, str]] = {}
        # What each thermostat preheats for: entity id -> its gw_preheat_info().
        self.preheat: dict[str, dict[str, Any]] = {}
        # Preheats that opened: occurrence key -> when (the card draws them after the start too).
        self.preheated: dict[str, str] = {}

    # --- setup ---------------------------------------------------------------

    async def async_configure(self) -> None:
        """Called by the calendar platform: load the entries and start."""
        if not self._loaded:
            data = await self._store.async_load()
            legacy: dict[str, Any] = {}
            if data and data.get("ics"):
                self.calendar = IcsCalendarStream.calendar_from_ics(data["ics"])
            if data:
                self.paused = set(data.get("paused", []))
                self.paused_by = dict(data.get("paused_by", {}))
                self.kept = set(data.get("kept", []))
                self.pinned = set(data.get("pinned", []))
                self.on_hold = bool(data.get("on_hold", False))
                self.disabled = set(data.get("disabled", []))
                self.rearm = set(data.get("rearm", []))
                legacy = dict(data.get("timeless", {}))
                self.no_resume = {k: list(v) for k, v in data.get("no_resume", {}).items()}
                self.preheated = dict(data.get("preheated", {}))
            self._loaded = True
            if data and legacy:
                await self._async_legacy_timeless(data, legacy)
            self._rebuild_timeless()
            if data and data.get("format", 1) < FORMAT:
                old = data.get("format", 1)
                backup: Store[dict[str, Any]] = Store(
                    self.hass, STORAGE_VERSION, f"{STORAGE_KEY}.format{old}"
                )
                if await backup.async_load() is None:
                    await backup.async_save(data)
                self._migrate(old)
                await self._async_save()
            if data and "programs" in data:
                self.defs = {k: dict(v) for k, v in data["programs"].items()}
                self._regenerate()
            elif data:
                await self._async_programs_from_entries(data)
            self._rebuild_timeless()
        self.configured = True
        await self.async_refresh(force=True)

    @callback
    def async_unload(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_timer()
        self.configured = False

    @callback
    def register(self, entity: ProgramFeature) -> CALLBACK_TYPE:
        self.entities[entity.entity_id] = entity
        self._assigned.pop(entity.entity_id, None)
        if self.configured:
            self.hass.async_create_task(self.async_refresh())

        @callback
        def unregister() -> None:
            if self.entities.get(entity.entity_id) is entity:
                del self.entities[entity.entity_id]
                self._assigned.pop(entity.entity_id, None)

        return unregister

    @callback
    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Called after every change of the entries (the calendar entity)."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    # --- entries -------------------------------------------------------------

    def instances(
        self,
        start: datetime.datetime,
        end: datetime.datetime,
        calendar: Calendar | None = None,
    ) -> list[Instance]:
        """The occurrences overlapping [start, end), with their real (sun-relative) times."""
        timeline = (calendar or self.calendar).timeline_tz(dt_util.get_default_time_zone())
        result = []
        for event in timeline.overlapping(start - SUN_MARGIN, end + SUN_MARGIN):
            instance = instance_of(event, self.hass)
            if (
                instance is not None and instance.start < end and start < instance.end
                and self.group_of(instance) not in self.disabled
            ):
                result.append(instance)
        return result

    @staticmethod
    def group_of(instance: Instance | Event) -> str:
        """The switch a timed entry belongs to: the instance name of a class program (its
        timings are one program), else the entry's uid. A timeless run: its program's uid."""
        if isinstance(instance, Event):
            program, _ = parse_instance(instance)
            summary, uid = instance.summary or "", instance.uid
        else:
            program, summary, uid = instance.program, instance.summary, instance.uid
        if program is not None and program.timeless:
            return program.timeless
        if program is not None and program.klass:
            return f"class:{instance_key(summary)}"
        return uid

    def away_of(self, program: Program | None) -> str:
        """`skip` or `run`: what Away mode does to a program (its class's `away`)."""
        if program is None or not program.klass:
            return "skip"
        from .defaults import async_get_defaults  # noqa: PLC0415

        cls = async_get_defaults(self.hass).config.classes.get(program.klass)
        return cls.away if cls is not None else "skip"

    def timed_groups(self) -> dict[str, dict[str, Any]]:
        """The timed programs by group key: {"summary", "away", "uids"}."""
        groups: dict[str, dict[str, Any]] = {}
        for event in self.calendar.events:
            if event.recurrence_id is not None:
                continue
            program, _ = parse_instance(event)
            if program is not None and (program.timeless or program.on_demand is not None):
                continue  # a run, or the on-demand element (see timeless)
            key = self.group_of(event)
            item = groups.setdefault(key, {
                "summary": str(event.summary or "").split(" · ", 1)[0] if program is not None
                and program.klass else (event.summary or ""),
                "away": self.away_of(program), "uids": [],
            })
            item["uids"].append(event.uid)
        return groups

    async def async_arm(self, group: str, armed: bool) -> None:
        """Switch a timed program on (the calendar starts it) or off (it ends now)."""
        if group not in self.timed_groups():
            raise HomeAssistantError(f"No timed program '{group}'")
        if armed == (group not in self.disabled):
            return
        if armed:
            self.disabled.discard(group)
        else:
            self.disabled.add(group)
        await self._async_save()
        self._changed()
        await self.async_refresh()

    def marker_of(self, group: str | None) -> str | None:
        """The on-demand entry (uid) of the timed program `group`, else None."""
        item = self.timed_groups().get(group) if group else None
        if item is None:
            return None
        try:
            return self.timeless_uid(item["summary"])
        except HomeAssistantError:
            return None

    def marker_group(self, uid: str) -> str | None:
        """The timed program group an on-demand entry belongs to, else None."""
        item = self.timeless.get(uid)
        return self.timed_group(item["summary"]) if item else None

    def mode_of(self, group: str | None, uid: str | None) -> str:
        """The mode of a program: `manual` (its on-demand run is going), `off`, or `auto`
        (the calendar starts it)."""
        if uid is not None and self.is_running(uid):
            return "manual"
        if group is None or group in self.disabled:
            return "off"
        return "auto"

    def modes_of(self, group: str | None, uid: str | None) -> list[str]:
        """The modes a program offers: `auto` needs timings, `manual` needs an on-demand."""
        modes = ["off"]
        if group is not None:
            modes.append("auto")
        if uid is not None:
            modes.append("manual")
        return modes

    async def async_set_mode(self, group: str | None, uid: str | None, mode: str) -> None:
        """Set a program's mode. `manual` starts its on-demand run (the calendar stays on:
        its entry ends the run when it starts, and no run starts while it runs; a program
        that is off stays off until the run ends, then it is auto); `auto` ends a run and
        lets the calendar start it, `off` and `auto` each in one step; `off` ends a run and keeps the calendar from starting it."""
        if mode not in self.modes_of(group, uid):
            raise HomeAssistantError(f"The program has no mode '{mode}'")
        if mode == "manual":
            assert uid is not None
            if group is not None:
                self._check_calendar_free(group)
                was = group in self.rearm
                self._hold_for_run(group)
                try:
                    await self.async_start(uid)
                except HomeAssistantError:
                    if not was:
                        self.rearm.discard(group)
                    raise
            else:
                await self.async_start(uid)
            return
        if group is None:
            if uid is not None:
                await self.async_stop(uid)
            return
        if group not in self.timed_groups():
            raise HomeAssistantError(f"No timed program '{group}'")
        # The mode changes in one step: the group is set to its new mode before the run
        # ends, so the select never passes through the other one (no `off` on the way
        # from manual to auto).
        self.rearm.discard(group)
        armed = mode == "auto"
        changed = armed == (group in self.disabled)
        if armed:
            self.disabled.discard(group)
        else:
            self.disabled.add(group)
        if uid is not None and any(_run_of_event(e) == uid for e in self.calendar.events):
            await self.async_stop(uid)
        elif changed:
            await self._async_save()
            self._changed()
            await self.async_refresh()

    def _calendar_runs(self, group: str) -> bool:
        """Whether an occurrence of the timed program `group` runs now (and is not paused)."""
        now = dt_util.now()
        return any(
            self.group_of(i) == group and self._key(i) not in self.paused
            for i in self.instances(now, now + datetime.timedelta(microseconds=1))
        )

    def _check_calendar_free(self, group: str) -> None:
        """A run never starts over its own program: the calendar wins."""
        if self._calendar_runs(group):
            item = self.timed_groups().get(group)
            name = item["summary"] if item else group
            raise HomeAssistantError(f"'{name}' cannot start: its calendar entry runs now (auto wins)")

    def _hold_for_run(self, group: str) -> None:
        """A run of a program that is off (or held away) keeps the calendar off and puts the
        program back to auto when it ends; the calendar of an auto program is not touched."""
        if group in self.disabled:
            self.rearm.add(group)

    def next_instance(self, now: datetime.datetime) -> Instance | None:
        """The running occurrence, or else the next one (the calendar entity's state)."""
        best: Instance | None = None
        timeline = self.calendar.timeline_tz(dt_util.get_default_time_zone())
        for event in timeline.active_after(now - SUN_MARGIN):
            if best is not None and _as_datetime(event.start) > best.start + 2 * SUN_MARGIN:
                break
            instance = instance_of(event, self.hass)
            if instance is None or instance.end <= now:
                continue
            if best is None or (instance.start, instance.end) < (best.start, best.end):
                best = instance
        return best

    async def async_change(
        self,
        change: Callable[[Calendar], Event | str | list[str] | None],
        commit: Callable[[], None] | None = None,
    ) -> None:
        """Apply a change to a copy of the calendar, check it, then keep it.

        `change` edits the copy and returns the uid of the entry it touched.
        """
        candidate = copy_calendar(self.calendar)
        try:
            touched = change(candidate)
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001  (ical raises its own errors)
            raise HomeAssistantError(f"Program entry not saved: {err}") from err
        uids = touched if isinstance(touched, list) else [touched.uid if isinstance(touched, Event) else touched]
        for uid in uids:
            if uid is not None:
                self._sync_instance(candidate, uid)
                self.check(candidate, uid)
        self.calendar = candidate
        if commit is not None:
            commit()
        self.pinned &= {e.uid for e in candidate.events}
        await self._async_save()
        self._changed()
        await self.async_refresh()

    @staticmethod
    def _sync_instance(calendar: Calendar, uid: str) -> None:
        """Entries of a class program with the same name are one instance with several
        timings: an edit of one gives the others its class, target and fields (each
        keeps its own times and sun-relative start / end)."""
        event = next((e for e in calendar.events if e.uid == uid), None)
        if event is None:
            return
        program, _ = parse_instance(event)
        if program is None or program.klass is None or program.timeless is not None:
            return
        key = instance_key(event.summary or "")
        for other in calendar.events:
            if other.uid == uid or instance_key(other.summary or "") != key:
                continue
            theirs, _ = parse_instance(other)
            if theirs is None or theirs.klass is None or theirs.timeless is not None:
                continue
            synced = replace(theirs, klass=program.klass, target=program.target, fields=program.fields)
            if synced != theirs:
                other.description = dump_program(synced)

    def _own_calendar(self) -> Calendar:
        """The calendar without the entries made from the programs."""
        own = copy_calendar(self.calendar)
        own.events = [e for e in own.events if e.uid not in self.generated]
        return own

    async def _async_save(self) -> None:
        data: dict[str, Any] = {
            "ics": IcsCalendarStream.calendar_to_ics(self._own_calendar()),
            "programs": {k: dict(v) for k, v in self.defs.items()},
            "paused": sorted(self.paused),
            "paused_by": dict(sorted(self.paused_by.items())),
            "kept": sorted(self.kept),
            "pinned": sorted(self.pinned),
            "on_hold": self.on_hold,
            "disabled": sorted(self.disabled),
            "rearm": sorted(self.rearm),
            "no_resume": dict(sorted(self.no_resume.items())),
            "preheated": dict(sorted(self.preheated.items())),
            "format": FORMAT,
        }
        await self._store.async_save(data)

    def _migrate(self, old: int) -> None:
        """Rewrite the entries and timeless programs in the current format (rules.py
        reads every older one); what an entry loses is logged."""
        for event in self.calendar.events:
            try:
                program = parse_program(event.description)
            except vol.Invalid as err:
                _LOGGER.warning("program '%s' can't be read, left as it is: %s", event.summary, err)
                continue
            if program.dropped:
                _LOGGER.warning(
                    "program '%s': dropped %s", event.summary, ", ".join(program.dropped)
                )
            event.description = dump_program(program)
        _LOGGER.info("program entries migrated from format %s to %s", old, FORMAT)

    def _regenerate(self) -> None:
        """The calendar's entries of the programs, made again from their YAML."""
        events = [e for e in self.calendar.events if e.uid not in self.generated]
        new: list[Event] = []
        for puid, rec in list(self.defs.items()):
            try:
                defn = parse_program_def(rec["yaml"])
            except vol.Invalid as err:
                _LOGGER.warning("program %s can't be read, skipped: %s", puid, err)
                continue
            made, rec["uids"], rec["od"] = def_to_events(puid, defn, rec.get("uids", []), rec.get("od"))
            new += made
        self.calendar.events = events + new
        self.generated = {e.uid for e in new}

    async def _async_programs_from_entries(self, data: dict[str, Any]) -> None:
        """Gungors before 3.19 kept the programs as calendar entries: they become YAML programs
        (the entries keep their uids, so pauses and pins stay); an entry without a YAML form
        (one-off, odd repeat) stays an entry. The old store is kept as `gungors.program.entries`."""
        backup: Store[dict[str, Any]] = Store(self.hass, STORAGE_VERSION, f"{STORAGE_KEY}.entries")
        if await backup.async_load() is None:
            await backup.async_save(data)
        found, keep = events_to_defs(list(self.calendar.events))
        self.defs = {
            puid: {"yaml": dump_program_def(item["def"]), "uids": item["uids"], "od": item["od"]}
            for puid, item in found.items()
        }
        converted = {u for item in found.values() for u in [*item["uids"], item["od"]] if u}
        self.generated = converted
        self.calendar.events = [e for e in self.calendar.events if e.uid not in converted]
        for event in keep:
            _LOGGER.warning("entry '%s' has no YAML form, kept as an entry", event.summary)
        self._regenerate()
        _LOGGER.info("%s programs made from the calendar entries", len(self.defs))
        await self._async_save()

    def _rebuild_timeless(self) -> None:
        """The on-demand programs: the marker entries of the calendar."""
        found: dict[str, dict[str, str]] = {}
        for event in self.calendar.events:
            program, _ = parse_instance(event)
            if program is not None and program.on_demand is not None and program.timeless is None:
                found[event.uid] = {
                    "summary": event.summary or "", "description": event.description or "",
                }
        self.timeless = found

    @staticmethod
    def _marker(uid: str, summary: str, program: Program) -> Event:
        """The on-demand element of a program's `when`: an entry in the distant past, which
        never happens; its description holds the program and `on_demand: <duration>`."""
        return Event(
            uid=uid,
            summary=summary,
            dtstart=datetime.datetime(2000, 1, 1),
            dtend=datetime.datetime(2000, 1, 1, 0, 1),
            description=dump_program(program),
        )

    async def _async_legacy_timeless(self, data: dict[str, Any], legacy: dict[str, Any]) -> None:
        """Gungors before 3.18 kept timeless programs in the store: they become marker entries
        (same uid, so pins and runs stay), run for the old default 24 h."""
        backup: Store[dict[str, Any]] = Store(self.hass, STORAGE_VERSION, f"{STORAGE_KEY}.timeless")
        if await backup.async_load() is None:
            await backup.async_save(data)
        have = {e.uid for e in self.calendar.events}
        for uid, item in legacy.items():
            if uid in have:
                continue
            try:
                program = parse_program(item["description"])
            except vol.Invalid as err:
                _LOGGER.warning("timeless program '%s' can't be read, dropped: %s", item["summary"], err)
                continue
            self.calendar.events.append(
                self._marker(uid, item["summary"], replace(program, on_demand=DEFAULT_RUN))
            )
        self._rebuild_timeless()
        await self._async_save()

    def _changed(self) -> None:
        self._rebuild_timeless()
        for listener in list(self._listeners):
            listener()

    # --- timeless programs -----------------------------------------------------

    def timeless_uid(self, ref: str) -> str:
        """The uid of a timeless program given by uid or name."""
        if ref in self.timeless:
            return ref
        name = name_key(ref)
        for uid, item in self.timeless.items():
            if name_key(item["summary"]) == name:
                return uid
        raise HomeAssistantError(f"No timeless program '{ref}'")

    def timed_group(self, ref: str) -> str | None:
        """The group key of a timed program given by its name (or key), else None."""
        groups = self.timed_groups()
        if ref in groups:
            return ref
        name = name_key(ref)
        for key, item in groups.items():
            if name_key(item["summary"]) == name:
                return key
        return None

    async def async_press(
        self, refs: list[str], duration: datetime.timedelta | None = None
    ) -> str:
        """A pushbutton's program press on the programs of a room (timed names and/or timeless
        ones, see `program` in features/button.py). Inside a timed program's window the press
        is the timed program's: this occurrence is paused ("stopped"), or resumed ("started").
        Outside every timed window a timeless program is started or stopped. Timed and
        timeless exclude each other (one program per room).
        Raises HomeAssistantError for a name that matches nothing, "nothing" for no effect."""
        timeless: list[str] = []
        timed: list[str] = []
        for ref in refs:
            found = False
            try:
                timeless.append(self.timeless_uid(ref))
                found = True
            except HomeAssistantError:
                pass
            key = self.timed_group(ref)
            if key is not None:
                timed.append(key)
                found = True
            if not found:
                raise HomeAssistantError(f"No program '{ref}'")
        groups = self.timed_groups()
        uids = [
            u for key in timed if key not in self.disabled for u in groups[key]["uids"]
        ]
        now = dt_util.now()
        # Inside a timed program's window the press is the timed program's: pause this
        # occurrence, or resume it.
        inside = [
            i for i in self.instances(now, now + datetime.timedelta(microseconds=1))
            if i.uid in uids
        ]
        if inside:
            if any(self._key(i) not in self.paused for i in inside):
                for uid in {i.uid for i in inside if self._key(i) not in self.paused}:
                    await self.async_pause(uid)
                return "stopped"
            for uid in {i.uid for i in inside}:
                await self.async_resume(uid)
            return "started"
        if timeless:
            uid = timeless[0]
            if self.is_running(uid):
                await self.async_stop(uid)
                return "stopped"
            group = self.marker_group(uid)
            if group is not None and duration is None:
                await self.async_set_mode(group, uid, "manual")
            else:
                if group is not None:
                    self._check_calendar_free(group)
                    self._hold_for_run(group)
                await self.async_start(uid, duration)
            return "started"
        return "nothing"

    def _parse_timeless(self, summary: str, description: str) -> Program:
        if not summary.strip():
            raise HomeAssistantError("A timeless program needs a name")
        try:
            program = parse_program(description)
        except vol.Invalid as err:
            raise HomeAssistantError(f"'{summary}': {err}") from err
        if program.start is not None or program.end is not None or program.timeless:
            raise HomeAssistantError(f"'{summary}': a timeless program has no start or end")
        self._check_targets(summary, program)
        return program

    def program_defs(self) -> list[dict[str, Any]]:
        """The programs as YAML with their name, switch state and next occurrence state."""
        listing = {p["uid"]: p for p in self.programs()}
        result = []
        for puid, rec in self.defs.items():
            try:
                name = parse_program_def(rec["yaml"]).name
            except vol.Invalid:
                continue
            group = next((k for k, g in self.timed_groups().items() if set(rec["uids"]) & set(g["uids"])), None)
            states = [listing[u]["state"] for u in rec["uids"] if u in listing]
            result.append({
                "uid": puid, "name": name, "yaml": rec["yaml"],
                "on_demand": rec.get("od"),
                "enabled": group is None or group not in self.disabled,
                "mode": self.mode_of(group, rec.get("od")),
                "state": next((s for s in ("running", "paused", "preheating", "scheduled", "off") if s in states), states[0] if states else "idle"),
                "pinned": puid in self.pinned,
            })
        return result

    def program_of(self, ref: str) -> str | None:
        """The uid of the program `ref` names: its uid, its on-demand entry's uid or its name."""
        if ref in self.defs:
            return ref
        for puid, rec in self.defs.items():
            if rec.get("od") == ref:
                return puid
        key = name_key(ref)
        for puid, rec in self.defs.items():
            try:
                if name_key(parse_program_def(rec["yaml"]).name) == key:
                    return puid
            except vol.Invalid:
                continue
        return None

    async def async_save_program(self, text: str, uid: str | None = None) -> str:
        """Add (no uid) or change a program given as YAML (programs_yaml.py): its calendar
        entries are made again, a running on-demand run follows the change. Returns the uid."""
        try:
            defn = parse_program_def(text)
        except vol.Invalid as err:
            raise HomeAssistantError(f"Program not saved: {err}") from err
        if uid is not None and uid not in self.defs:
            raise HomeAssistantError(f"No program '{uid}'")
        puid = uid or uuid.uuid4().hex
        other = self.program_of(defn.name)
        if other is not None and other != puid:
            raise HomeAssistantError(f"A program named '{defn.name}' exists already")
        old = self.defs.get(puid, {})
        body = parse_program(yaml_text(defn.body))
        events, uids, od = def_to_events(puid, defn, list(old.get("uids", [])), old.get("od"))
        gone = {*old.get("uids", []), old.get("od")} - {None}
        run = self._run_of(old["od"]) if old.get("od") else None
        run_text = dump_program(replace(body, timeless=od, on_demand=None)) if od else None

        def edit(calendar: Calendar) -> list[str]:
            kept = []
            for e in calendar.events:
                if e.uid in gone:
                    continue
                if run is not None and e.uid == run.uid:
                    if run_text is None:
                        continue  # the on-demand element went: its run ends
                    e = e.model_copy(update={"summary": defn.name, "description": run_text})
                kept.append(e)
            calendar.events = kept + events
            return [e.uid for e in events]

        def commit() -> None:
            self.defs[puid] = {"yaml": dump_program_def(defn), "uids": uids, "od": od}
            self.generated = (self.generated - gone) | {e.uid for e in events}

        await self.async_change(edit, commit)
        if uid is not None:
            # An edit applies at once: a running timing syncs its devices (on_sync), also
            # those whose selected preset is not the one the new fields name.
            for timing in uids:
                try:
                    await self.async_sync(timing)
                except HomeAssistantError:
                    continue  # not running now
        return puid

    async def async_delete_program(self, uid: str) -> None:
        puid = self.program_of(uid)
        if puid is None:
            raise HomeAssistantError(f"No program '{uid}'")
        rec = self.defs[puid]
        if rec.get("od"):
            await self.async_stop(rec["od"])
        gone = {*rec.get("uids", []), rec.get("od")} - {None}

        def remove(calendar: Calendar) -> None:
            calendar.events = [e for e in calendar.events if e.uid not in gone]

        def commit() -> None:
            del self.defs[puid]
            self.generated -= gone
            self.pinned -= gone | {puid}

        await self.async_change(remove, commit)

    async def async_save_timeless(
        self, summary: str, description: str, uid: str | None = None
    ) -> str:
        """The on-demand element of a program (the card's "zamansiz" editor and older callers):
        the program named `summary` gets its body from `description` and `on_demand` (24 h when
        none); its timings stay. A new name makes a program with only that element."""
        program = self._parse_timeless(summary, description)
        puid = self.program_of(uid) if uid else self.program_of(summary)
        if uid and puid is None:
            raise HomeAssistantError(f"No timeless program '{uid}'")
        if not uid and puid is not None and self.defs[puid].get("od"):
            raise HomeAssistantError(f"A timeless program named '{summary}' exists already")
        body = yaml.safe_load(dump_program(replace(program, on_demand=None)))
        timings: tuple[When, ...] = ()
        if puid is not None:
            old = parse_program_def(self.defs[puid]["yaml"])
            timings = tuple(w for w in old.when if w.on_demand is None)
        defn = ProgramDef(summary.strip(), body, (*timings, When(on_demand=program.on_demand or DEFAULT_RUN)))
        puid = await self.async_save_program(dump_program_def(defn), puid)
        return self.defs[puid]["od"] or puid

    async def async_delete_timeless(self, uid: str) -> None:
        """Remove the on-demand element of a program; a program with no timings goes."""
        puid = self.program_of(uid)
        if puid is None or not self.defs[puid].get("od"):
            raise HomeAssistantError(f"No timeless program '{uid}'")
        old = parse_program_def(self.defs[puid]["yaml"])
        timings = tuple(w for w in old.when if w.on_demand is None)
        if not timings:
            await self.async_delete_program(puid)
            return
        await self.async_save_program(dump_program_def(ProgramDef(old.name, old.body, timings)), puid)

    def is_running(self, uid: str) -> bool:
        """Whether a timeless program has a run now (also a paused one)."""
        return self._run_of(uid) is not None

    def _run_of(self, uid: str) -> Instance | None:
        """The running (maybe paused) run of a timeless program."""
        now = dt_util.now()
        for instance in self.instances(now, now + datetime.timedelta(microseconds=1)):
            if instance.program is not None and instance.program.timeless == uid:
                return instance
        return None

    def _run_window(
        self, start: datetime.datetime | None, duration: datetime.timedelta | None
    ) -> tuple[datetime.datetime, datetime.datetime]:
        """A run's start (now, or a later time) and end."""
        now = dt_util.now().replace(microsecond=0)
        start = now if start is None else max(dt_util.as_local(start).replace(microsecond=0), now)
        duration = duration or DEFAULT_RUN
        if duration < datetime.timedelta(minutes=1):
            raise HomeAssistantError("The duration must be at least a minute")
        return start, start + duration

    async def async_start(
        self,
        uid: str,
        duration: datetime.timedelta | None = None,
        start: datetime.datetime | None = None,
        no_resume: list[str] | None = None,
    ) -> None:
        """Run a timeless program from now or `start`; a running one is left as it is.

        A run waiting to start is replaced. `no_resume`: entries the run pauses that
        stay paused when it ends.
        """
        if uid not in self.timeless:
            raise HomeAssistantError(f"No timeless program '{uid}'")
        if self._run_of(uid) is not None:
            return
        item = self.timeless[uid]
        program = self._parse_timeless(item["summary"], item["description"])
        start, end = self._run_window(start, duration or program.on_demand)
        if program.klass:
            now = dt_util.now()
            devices = self.resolve(program)
            for other in self.instances(now, now + datetime.timedelta(microseconds=1)):
                if (
                    other.program is not None and other.program.klass
                    and other.program.timeless is None and self._key(other) not in self.paused
                    and start <= now and devices & self.resolve(other.program)
                ):
                    raise HomeAssistantError(
                        f"'{item['summary']}' cannot start: the timed program '{other.summary}' "
                        "runs in the same room and wins"
                    )
        event = Event(
            summary=item["summary"],
            dtstart=start.replace(tzinfo=None),
            dtend=end.replace(tzinfo=None),
            description=dump_program(replace(program, timeless=uid, on_demand=None)),
        )

        def add(calendar: Calendar) -> Event:
            # One entry per timeless program: any leftover of an earlier run goes.
            calendar.events = [e for e in calendar.events if _run_of_event(e) != uid]
            calendar.events.append(event)
            return event

        if no_resume:
            self.no_resume[event.uid] = sorted(set(no_resume))
        await self.async_change(add)

    def conflicts(
        self,
        uid: str,
        start: datetime.datetime | None = None,
        duration: datetime.timedelta | None = None,
    ) -> list[dict[str, Any]]:
        """The entry occurrences a run of timeless program `uid` would pause."""
        if uid not in self.timeless:
            raise HomeAssistantError(f"No timeless program '{uid}'")
        item = self.timeless[uid]
        program = self._parse_timeless(item["summary"], item["description"])
        start, end = self._run_window(start, duration or program.on_demand)
        run = Instance("", None, item["summary"], start, end, replace(program, timeless=uid))
        return [
            {
                "uid": other.uid,
                "summary": other.summary,
                "start": other.start.isoformat(),
                "end": other.end.isoformat(),
                "paused": self._key(other) in self.paused,
            }
            for other in sorted(self.instances(start, end), key=lambda i: (i.start, i.uid))
            if other.program is not None and other.program.timeless is None
            and self._instances_conflict(run, other)
        ]

    async def async_stop(self, uid: str) -> None:
        """End the run of a timeless program now: its entry leaves the calendar."""
        if not any(_run_of_event(e) == uid for e in self.calendar.events):
            return

        def remove(calendar: Calendar) -> None:
            calendar.events = [e for e in calendar.events if _run_of_event(e) != uid]

        await self.async_change(remove)

    def _override_runs(self, running: list[Instance]) -> set[str]:
        """One program per room, the timed one first: a running timed class program that
        shares a device with a timeless run ends the run the moment they meet (its entry
        leaves the calendar), whichever started first. The uids of the ended runs."""
        timed = [
            i for i in running
            if i.program is not None and i.program.klass and i.program.timeless is None
            and self._key(i) not in self.paused
        ]
        own = {
            self.group_of(i) for i in running
            if i.program is not None and i.program.timeless is None and self._key(i) not in self.paused
        }
        ended: set[str] = set()
        for run in running:
            if run.program is None or run.program.timeless is None:
                continue
            group = self.marker_group(run.program.timeless)
            if group is not None and group in own:
                ended.add(run.uid)
                _LOGGER.info("Run '%s' ended by its own program (auto wins)", run.summary)
                continue
            devices = self.resolve(run.program)
            for other in timed:
                assert other.program is not None
                if devices & self.resolve(other.program):
                    ended.add(run.uid)
                    _LOGGER.info("Run '%s' ended by '%s' (same room)", run.summary, other.summary)
                    break
        if ended:
            self.calendar.events = [e for e in self.calendar.events if e.uid not in ended]
        return ended

    def _drop_ended_runs(self, now: datetime.datetime) -> bool:
        """Remove the entries of runs that ended (by their duration). True if any."""
        ended = {
            e.uid for e in self.calendar.events
            if _run_of_event(e) is not None and e.rrule is None and _as_datetime(e.end) <= now
        }
        if ended:
            self.calendar.events = [e for e in self.calendar.events if e.uid not in ended]
        return bool(ended)

    # --- pins and the list -------------------------------------------------------

    async def async_pin(self, uid: str, pinned: bool = True) -> None:
        if uid not in self.timeless and not any(e.uid == uid for e in self.calendar.events):
            raise HomeAssistantError(f"No program '{uid}'")
        if pinned:
            self.pinned.add(uid)
        else:
            self.pinned.discard(uid)
        await self._async_save()
        self._changed()

    def programs(self) -> list[dict[str, Any]]:
        """Every entry and timeless program with its state (the program card's list).

        state: running, paused, scheduled (its next occurrence follows), preheating
        (a thermostat heats for its next occurrence already), done (no more
        occurrences within a year), idle (a timeless program not running) or
        invalid (an unreadable entry). Runs of timeless programs are not listed
        on their own; their program carries them. `preheat`: the earliest planned or
        started preheat for the next occurrence (`start`, `active`), else None.
        """
        now = dt_util.now()
        tz = dt_util.get_default_time_zone()
        horizon = now + CHECK_HORIZON
        masters: dict[str, Event] = {}
        for event in self.calendar.events:
            if event.recurrence_id is None or event.uid not in masters:
                masters[event.uid] = event
        found: dict[str, Instance] = {}
        runs: dict[str, Instance] = {}
        wanted = {
            uid for uid, e in masters.items()
            if e.rrule is not None or _as_datetime(e.end) + SUN_MARGIN > now
        }
        timeline = self.calendar.timeline_tz(tz)
        for event in timeline.active_after(now - SUN_MARGIN):
            if _as_datetime(event.start) > horizon or not (wanted - set(found)):
                break
            if event.uid in found:
                continue
            instance = instance_of(event, self.hass)
            if instance is None or instance.end <= now:
                continue
            found[event.uid] = instance
        for instance in found.values():
            if instance.program is not None and instance.program.timeless:
                runs[instance.program.timeless] = instance  # running, or waiting to start

        preheating = self.preheating()

        def state(instance: Instance | None) -> str:
            if instance is None:
                return "done"
            key = self._key(instance)
            if instance.start > now:
                if key in self.paused:
                    return "paused"
                return "preheating" if key in preheating else "scheduled"
            return "paused" if key in self.paused else "running"

        def times(instance: Instance | None) -> dict[str, Any]:
            if instance is None:
                return {"start": None, "end": None}
            return {"start": instance.start.isoformat(), "end": instance.end.isoformat()}

        def paused_by(instance: Instance | None) -> str | None:
            by = self.paused_by.get(self._key(instance)) if instance is not None else None
            return by.split("|", 1)[0] if by else None

        result: list[dict[str, Any]] = []
        for uid, event in masters.items():
            program, error = parse_instance(event)
            if program is not None and (program.timeless or program.on_demand is not None):
                continue
            instance = found.get(uid)
            if instance is None and event.rrule is None:
                instance_done = instance_of(event, self.hass)
                when = times(instance_done)
            else:
                when = times(instance)
            result.append({
                "uid": uid,
                "summary": event.summary or "",
                "description": event.description or "",
                "rrule": event.rrule.as_rrule_str() if event.rrule else None,
                "recurrence_id": instance.recurrence_id if instance is not None else None,
                "timeless": False,
                "all_day": not isinstance(event.dtstart, datetime.datetime),
                "pinned": uid in self.pinned,
                "enabled": self.group_of(event) not in self.disabled,
                "state": (
                    "invalid" if program is None
                    else "off" if self.group_of(event) in self.disabled else state(instance)
                ),
                "paused_by": paused_by(instance),
                "preheat": self._preheat_of(self._key(instance)) if instance is not None else None,
                "error": error,
                **when,
            })
        for uid, item in self.timeless.items():
            run = runs.get(uid)
            result.append({
                "uid": uid,
                "summary": item["summary"],
                "description": item["description"],
                "rrule": None,
                "recurrence_id": None,
                "timeless": True,
                "all_day": False,
                "pinned": uid in self.pinned,
                "state": state(run) if run is not None else "idle",
                "paused_by": paused_by(run),
                "run": run.uid if run is not None else None,
                "error": None,
                **times(run),
            })
        # paused_by names a run (its uid); show the timeless program's uid instead.
        run_owner = {r.uid: uid for uid, r in runs.items()}
        for item in result:
            if item["paused_by"] is not None:
                item["paused_by"] = run_owner.get(item["paused_by"], item["paused_by"])
        return result

    # --- pause ---------------------------------------------------------------

    @staticmethod
    def _key(instance: Instance) -> str:
        return f"{instance.uid}|{instance.start.isoformat()}"

    def _running(self, uid: str) -> list[Instance]:
        now = dt_util.now()
        return [i for i in self.instances(now, now + datetime.timedelta(microseconds=1))
                if i.uid == uid]

    def paused_now(self) -> list[str]:
        """The uids of the running (or preheating) occurrences that are paused."""
        now = dt_util.now()
        running = {
            i.uid for i in self.instances(now, now + datetime.timedelta(microseconds=1))
            if self._key(i) in self.paused
        }
        ahead = {
            k.split("|", 1)[0] for k in self.paused
            if datetime.datetime.fromisoformat(k.split("|", 1)[1]) > now
        }
        return sorted(running | ahead)

    # --- preheat -------------------------------------------------------------

    def preheating(self) -> set[str]:
        """The keys of the occurrences a thermostat preheats for now."""
        return {i["key"] for i in self.preheat.values() if i.get("active")}

    @callback
    def preheat_changed(self, entity_id: str, info: dict[str, Any] | None) -> None:
        """A thermostat's preheat plan changed; a window opening or closing is told."""
        before = self.preheating()
        shown = self._preheat_shown()
        if info is None:
            self.preheat.pop(entity_id, None)
        else:
            self.preheat[entity_id] = info
            if info.get("active") and (info["key"] not in self.preheated
                                       or info["start"] < self.preheated[info["key"]]):
                self.preheated[info["key"]] = info["start"]
                horizon = (dt_util.now() - datetime.timedelta(days=2)).isoformat()
                self.preheated = {k: v for k, v in self.preheated.items()
                                  if k.split("|", 1)[1] >= horizon}
                self.hass.async_create_task(self._async_save())
        if self.preheating() != before or self._preheat_shown() != shown:
            self._changed()

    def _preheat_shown(self) -> dict[str, tuple[str, str, bool]]:
        """What the program card draws of the plans: key -> (start to 10 minutes, active)."""
        shown: dict[str, tuple[str, str, bool]] = {}
        for info in self.preheat.values():
            start = dt_util.parse_datetime(info["start"])
            rounded = start.replace(minute=start.minute // 10 * 10, second=0, microsecond=0).isoformat() if start else ""
            old = shown.get(info["key"])
            candidate = (info["key"], rounded, bool(info.get("active")))
            if old is None or candidate[1] < old[1]:
                shown[info["key"]] = candidate
        return shown

    def _preheat_of(self, key: str) -> dict[str, Any] | None:
        """The earliest preheat (planned or started) for an occurrence, of any thermostat."""
        infos = [i for i in self.preheat.values() if i.get("key") == key]
        if not infos:
            done = self.preheated.get(key)  # opened before: the occurrence runs or ran with it
            return {"start": done, "active": True} if done else None
        return {
            "start": min(i["start"] for i in infos),
            "active": any(i.get("active") for i in infos),
        }

    async def async_set_hold(self, hold: bool) -> None:
        """Away mode without the house sync (the calendar itself never stops): going away
        switches off every program whose class says `away: skip` (the default; timed ones
        end at once, timeless runs stop); `away: run` programs are left alone. Coming home
        switches every timed program on again, also one that was off before, so an
        occurrence whose start was missed starts now; timeless programs stay off until
        started. A program switched on while away stays on."""
        if hold:
            for key, item in self.timed_groups().items():
                if item["away"] == "skip":
                    self.disabled.add(key)
                    self.rearm.discard(key)
            for uid, item in self.timeless.items():
                program = self._parse_timeless(item["summary"], item["description"])
                if self.away_of(program) == "skip":
                    await self.async_stop(uid)
        else:
            # a program on manual (started while away) stays as it is
            self.disabled &= self.rearm
        self.on_hold = hold
        await self._async_save()
        self._changed()
        await self.async_refresh()

    async def async_set_away(self, away: bool) -> None:
        """Home/Away: the programs are switched (async_set_hold), then the house is synced
        (every device to `on_sync` of the layer on its top)."""
        await self.async_set_hold(away)
        await self.async_sync_all()

    async def async_pause(self, uid: str) -> None:
        """Pause the running occurrence of entry `uid` until resumed or its end."""
        keys = {self._key(i) for i in self._running(uid)}
        keys |= {k for k in self.preheating() if k.split("|", 1)[0] == uid}
        if not keys:
            raise HomeAssistantError(f"Program {uid} is not running now")
        self.paused |= keys
        for key in keys:  # the user's pause now: a run's end leaves it paused
            self.paused_by.pop(key, None)
            self.kept.discard(key)
        await self._async_save()
        self._changed()
        await self.async_refresh()

    async def async_sync(self, uid: str) -> None:
        """Bring every device of the running class program `uid` to its `on_sync` defaults
        (the sync mixin's event), whatever the user did meanwhile."""
        running = [i for i in self._running(uid) if i.program is not None and i.program.klass]
        if not running:
            raise HomeAssistantError(f"Program {uid} is not a running class program")
        instance = running[0]
        assert instance.program is not None
        layer = f"program:{instance_key(instance.summary)}"
        done = 0
        for entity_id in self.resolve(instance.program):
            entity = self.entities.get(entity_id)
            if entity is not None and await entity.gw_sync(layer):
                done += 1
        _LOGGER.info("sync '%s': %d devices", instance.summary, done)

    def baseline(self, mode: str, entity_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """Each gungors device with where it should be in `mode` (`global`: the fixed classes,
        `calendar`: the open programs on top) and whether it deviates (the Gereksiz menu).
        Entities that are not gungors devices (a TV, a fan, a plug) are not here: their
        baseline is off."""
        wanted = set(entity_ids) if entity_ids is not None else None
        return [
            entity.gw_baseline(mode)
            for entity_id, entity in sorted(self.entities.items())
            if wanted is None or entity_id in wanted
            if entity._prog_ready
        ]

    async def async_sync_all(self) -> int:
        """The whole-house sync (the integration's sync button, `gungors.sync`): every device
        runs `on_sync` of the layer on its top (a program, else the fixed classes)."""
        done = 0
        for entity in list(self.entities.values()):
            if await entity.gw_sync():
                done += 1
        done += await self._async_sync_cameras()
        _LOGGER.info("sync house: %d devices", done)
        return done

    async def _async_sync_cameras(self) -> int:
        """`camera: 'on'|'off'` in the fixed classes' on_sync: every camera to that state, also
        one switched off by hand. A camera without on/off (Eufy) is switched by the
        `..._camera_enabled` switch of its device."""
        from .defaults import async_get_defaults  # noqa: PLC0415

        defaults = async_get_defaults(self.hass)
        fixed = defaults.fixed() if defaults.ready else []
        wanted = fixed[-1].event("on_sync", "camera") if fixed else None
        if wanted not in ("on", "off"):
            return 0
        registry = er.async_get(self.hass)
        done = 0
        for state in self.hass.states.async_all("camera"):
            entity_id = state.entity_id
            if int(state.attributes.get("supported_features") or 0) & CAMERA_ON_OFF:
                await self.hass.services.async_call(
                    "camera", f"turn_{wanted}", {"entity_id": entity_id}, blocking=True)
                done += 1
                continue
            entry = registry.async_get(entity_id)
            if entry is None or entry.device_id is None:
                continue
            for switch in er.async_entries_for_device(registry, entry.device_id):
                if (switch.domain == "switch" and switch.entity_id.endswith("_camera_enabled")
                        and not switch.disabled):
                    current = self.hass.states.get(switch.entity_id)
                    if current is None or current.state != wanted:
                        await self.hass.services.async_call(
                            "switch", f"turn_{wanted}", {"entity_id": switch.entity_id}, blocking=True)
                    done += 1
        return done

    async def async_resume(self, uid: str) -> None:
        """Apply the paused running occurrence of entry `uid` again."""
        keys = {k for k in self.paused if k.split("|", 1)[0] == uid}
        if not keys:
            return
        self.paused -= keys
        for key in keys:  # a run had paused it: the user wants it back anyway
            if self.paused_by.pop(key, None) is not None:
                self.kept.add(key)
        await self._async_save()
        self._changed()
        await self.async_refresh()

    def check(self, calendar: Calendar, uid: str) -> None:
        """Raise HomeAssistantError if the entry `uid` is invalid or conflicts."""
        now = dt_util.now()
        changed_any = [e for e in calendar.events if e.uid == uid]
        if not changed_any:
            return  # deleted
        # The entry's own content (also when it lies in the past).
        for event in changed_any:
            program, error = parse_instance(event)
            if program is None:
                raise HomeAssistantError(f"'{event.summary or ''}': {error}")
            self._check_targets(event.summary or "", program)
        if any(p.timeless for e in changed_any if (p := parse_instance(e)[0]) is not None):
            return  # a run: conflicts pause the other entry instead (async_refresh)
        instances = self.instances(now, now + CHECK_HORIZON, calendar)
        mine = [i for i in instances if i.uid == uid]
        others = [
            i for i in instances
            if i.uid != uid and i.program is not None and i.program.timeless is None
        ]
        for instance in mine:
            assert instance.program is not None
            entities = self.resolve(instance.program)
            for other in others:
                if not instance.overlaps(other):
                    continue
                assert other.program is not None
                shared = entities & self.resolve(other.program)
                for entity_id in sorted(shared):
                    domain = entity_id.split(".", 1)[0]
                    attr = rules_conflict(instance.program.rules, other.program.rules, domain)
                    if attr is not None:
                        when = dt_util.as_local(max(instance.start, other.start))
                        raise HomeAssistantError(
                            f"'{instance.summary}' conflicts with '{other.summary}' on "
                            f"{entity_id} ({attr}) at {when:%Y-%m-%d %H:%M}"
                        )

    def _check_targets(self, summary: str, program: Program) -> None:
        if program.klass is not None:
            self._check_class(summary, program)
        from .defaults import async_get_defaults  # noqa: PLC0415

        house = async_get_defaults(self.hass).house_fields()
        for key in ("start", "end"):
            moment = getattr(program, key)
            if moment is not None and moment.event not in ("sunrise", "sunset") and moment.event not in house:
                raise HomeAssistantError(
                    f"'{summary}': {key}: unknown time field '{moment.event}'"
                    f" (sunrise, sunset, {', '.join(house)})"
                )
        areas = ar.async_get(self.hass)
        for target in program.target:
            if "." in target:
                if target not in self.entities:
                    raise HomeAssistantError(
                        f"'{summary}': {target} is not a gungors entity with `program`"
                    )
            elif self._area_id(areas, target) is None:
                raise HomeAssistantError(f"'{summary}': unknown area '{target}'")

    def _check_class(self, summary: str, program: Program) -> None:
        """A class program: a `ui: program` class, its asked fields, known time fields."""
        from .defaults import async_get_defaults  # noqa: PLC0415

        manager = async_get_defaults(self.hass)
        cls = manager.config.classes.get(program.klass or "")
        if cls is None or cls.ui != "program":
            offered = ", ".join(manager.config.offered("program")) or "none"
            raise HomeAssistantError(
                f"'{summary}': '{program.klass}' is not a program class (offered: {offered})"
            )
        try:
            resolved = manager.resolve(
                ClassInstance(summary, program.klass, program.target, dict(program.fields))
            )
        except vol.Invalid as err:
            raise HomeAssistantError(f"'{summary}': {err}") from err
        from .defaults import mixin_fields  # noqa: PLC0415

        optional = mixin_fields(manager.config, program.klass or "")
        # fields renamed in 3.10 (heat -> heat_preset, ...) stay readable in saved programs
        old = {RENAMES[k] for k in [*resolved.asked, *optional] if k in RENAMES}
        unknown = [k for k, _ in program.fields if k not in resolved.asked and k not in optional and k not in old]
        if unknown:
            raise HomeAssistantError(
                f"'{summary}': unknown fields {', '.join(unknown)}"
                f" (asked: {', '.join(resolved.asked)})"
            )

    # --- targets -------------------------------------------------------------

    @staticmethod
    def _area_id(areas: ar.AreaRegistry, name: str) -> str | None:
        area = areas.async_get_area(name) or areas.async_get_area_by_name(name)
        return area.id if area is not None else None

    def resolve(self, program: Program) -> set[str]:
        """Program entities the program targets, limited to its rules' domains."""
        areas = ar.async_get(self.hass)
        entities = er.async_get(self.hass)
        devices = dr.async_get(self.hass)
        domains = program.domains()
        wanted_areas = {a for t in program.target if "." not in t
                        if (a := self._area_id(areas, t)) is not None}
        result: set[str] = set()
        for entity_id in self.entities:
            if entity_id.split(".", 1)[0] not in domains:
                continue
            if entity_id in program.target:
                result.add(entity_id)
                continue
            if not wanted_areas:
                continue
            entry = entities.async_get(entity_id)
            area_id = entry.area_id if entry is not None else None
            if area_id is None and entry is not None and entry.device_id:
                device = devices.async_get(entry.device_id)
                area_id = device.area_id if device is not None else None
            if area_id in wanted_areas:
                result.add(entity_id)
        return result

    # --- runtime -------------------------------------------------------------

    async def async_refresh(self, force: bool = False) -> None:
        """Hand every entity its active programs; plan the next refresh."""
        if not self.configured:
            return
        self._cancel_timer()
        now = dt_util.now()
        back = {
            g for g in self.rearm
            if (u := self.marker_of(g)) is None or not self.is_running(u)
        }
        if back:  # a manual run ended: the program is auto again
            self.rearm -= back
            self.disabled -= back
            await self._async_save()
            self._changed()
        running = self.instances(now, now + datetime.timedelta(microseconds=1))
        coming = [
            i for i in self.instances(now, now + PREHEAT_HORIZON)
            if i.start > now and i.program is not None and i.program.preheat
            and i.program.timeless is None
        ]
        dropped = self._drop_ended_runs(now)
        overridden = self._override_runs(running)
        if overridden:
            dropped = True
            running = [i for i in running if i.uid not in overridden]
        if self._update_run_pauses(running, coming) or dropped:
            await self._async_save()
            self._changed()
        active = sorted(
            (
                i for i in running
                if i.program is not None and self._key(i) not in self.paused
            ),
            key=lambda i: (i.start, i.uid),
        )
        per_entity: dict[str, list[tuple[Instance, dict]]] = {e: [] for e in self.entities}
        for instance in active:
            assert instance.program is not None
            for entity_id in self.resolve(instance.program):
                domain = entity_id.split(".", 1)[0]
                rules = {a: c for a, c in instance.program.rules.items() if DOMAINS[a] == domain}
                accepted = per_entity[entity_id]
                clash = next(
                    (p for p, r in accepted if rules_conflict(rules, r, domain) is not None), None
                )
                if clash is not None:
                    self._notify_skip(instance, clash, entity_id)
                    continue
                accepted.append((instance, rules))
        # Programs a thermostat may preheat for: their climate temperature `min`.
        upcoming: dict[str, list[tuple[Instance, dict]]] = {e: [] for e in self.entities}
        for instance in sorted(coming, key=lambda i: (i.start, i.uid)):
            assert instance.program is not None
            if self._key(instance) in self.paused:
                continue
            rules = {a: c for a, c in instance.program.rules.items() if a == "temperature"}
            if instance.program.klass:
                rules = {}  # a class program says itself how it is preheated for (on_preheat)
            elif "temperature" not in rules or rules["temperature"].min is None:
                continue
            for entity_id in self.resolve(instance.program):
                if entity_id.startswith("climate.") and entity_id in upcoming:
                    upcoming[entity_id].append((instance, rules))

        def listed(pairs: list[tuple[Instance, dict]]) -> list[dict[str, Any]]:
            return [
                {
                    "uid": i.uid,
                    "summary": i.summary,
                    "start": i.start.isoformat(),
                    "end": i.end.isoformat(),
                    "rules": rules,
                    # one layer per instance: same-name entries of a class are its timings
                    **({"layer": f"program:{instance_key(i.summary)}"}
                       if i.program is not None and i.program.klass else {}),
                    **({"instance": ClassInstance(
                        i.summary, i.program.klass, i.program.target, dict(i.program.fields)
                    )} if i.program is not None and i.program.klass else {}),
                }
                for i, rules in pairs
            ]

        for entity_id, entity in list(self.entities.items()):
            assigned = per_entity.get(entity_id, [])
            coming_here = upcoming.get(entity_id, [])
            # The rules too: an edit of a running entry applies at once.
            # (a class program's class and fields are part of what an edit changes)
            def body(i: Instance) -> str:
                p = i.program
                return repr((p.klass, p.target, p.fields)) if p is not None and p.klass else ""

            key = [(i.uid, i.start.isoformat(), repr(r), body(i)) for i, r in assigned]
            key += [("next", i.uid, i.start.isoformat(), repr(r), body(i)) for i, r in coming_here]
            if not force and self._assigned.get(entity_id) == key:
                continue
            self._assigned[entity_id] = key
            try:
                await entity.gw_program_set(listed(assigned), listed(coming_here))
            except Exception:  # noqa: BLE001  (one entity must not stop the others)
                _LOGGER.exception("%s: applying programs failed", entity_id)

        self._schedule(now)

    def _update_run_pauses(self, running: list[Instance], coming: list[Instance] = ()) -> bool:
        """Pause what the active timeless runs conflict with, resume what they no longer do.

        Also ends the pauses of occurrences that ended. True when anything changed.
        """
        keys = {self._key(i) for i in running}
        before = (set(self.paused), dict(self.paused_by), set(self.kept), dict(self.no_resume))
        # A pause ends with its occurrence (one paused while preheating lasts until its end).
        self.paused &= keys | {self._key(i) for i in coming}
        self.kept &= keys
        self.paused_by = {k: v for k, v in self.paused_by.items() if k in keys}
        by_key = {self._key(i): i for i in running if i.program is not None}

        def pausing(key: str) -> bool:
            run = by_key.get(key)
            return run is not None and run.program.timeless is not None and key not in self.paused

        # A run paused in a pass releases what it paused in the next one.
        for _ in range(5):
            if not self._run_pause_pass(by_key, pausing):
                break
        runs = {e.uid for e in self.calendar.events}
        self.no_resume = {k: v for k, v in self.no_resume.items() if k in runs}
        return before != (self.paused, self.paused_by, self.kept, self.no_resume)

    def _run_pause_pass(
        self, by_key: dict[str, Instance], pausing: Callable[[str], bool]
    ) -> bool:
        changed_any = False
        # Release: the run that paused it ended or is paused itself. Repeat, as a
        # released run may in turn have paused others.
        changed = True
        while changed:
            changed = False
            for key, by in list(self.paused_by.items()):
                if not pausing(by):
                    del self.paused_by[key]
                    changed = changed_any = True
                    run_uid = by.split("|", 1)[0]
                    if by not in by_key and key.split("|", 1)[0] in self.no_resume.get(run_uid, ()):
                        # The run ended and the user chose not to get this one back:
                        # it stays paused, as if paused by them, until its own end.
                        continue
                    self.paused.discard(key)
        # Pause: the newest run wins over every other occurrence it conflicts with.
        runs = sorted(
            (i for k, i in by_key.items() if pausing(k)), key=lambda i: i.start, reverse=True
        )
        for run in runs:
            run_key = self._key(run)
            if run_key in self.paused:
                continue  # paused by a newer run in this pass
            for other in sorted(by_key.values(), key=lambda i: i.start):
                key = self._key(other)
                if key == run_key or key in self.paused or key in self.kept:
                    continue
                if other.program.timeless is not None and other.start > run.start:
                    continue  # a newer run wins
                if self._instances_conflict(run, other):
                    self.paused.add(key)
                    self.paused_by[key] = run_key
                    changed_any = True
                    _LOGGER.info("Program '%s' paused by '%s'", other.summary, run.summary)
        return changed_any

    def _instances_conflict(self, a: Instance, b: Instance) -> bool:
        assert a.program is not None and b.program is not None
        for entity_id in self.resolve(a.program) & self.resolve(b.program):
            domain = entity_id.split(".", 1)[0]
            if rules_conflict(a.program.rules, b.program.rules, domain) is not None:
                return True
        return False

    def _schedule(self, now: datetime.datetime) -> None:
        next_at = now + MAX_SLEEP
        for instance in self.instances(now, next_at + PREHEAT_HORIZON):
            for moment in (instance.start, instance.end, instance.start - PREHEAT_HORIZON):
                if now < moment < next_at:
                    next_at = moment
        self._timer = async_track_point_in_utc_time(
            self.hass, self._timer_fired, dt_util.as_utc(next_at) + datetime.timedelta(seconds=1)
        )

    @callback
    def _timer_fired(self, _now: datetime.datetime) -> None:
        self._timer = None
        self.hass.async_create_task(self.async_refresh())

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

    def _notify_skip(self, instance: Instance, winner: Instance, entity_id: str) -> None:
        key = (instance.uid, instance.recurrence_id, entity_id)
        if key in self._skipped:
            return
        self._skipped.add(key)
        _LOGGER.warning(
            "Program '%s' skipped for %s: conflicts with '%s'",
            instance.summary, entity_id, winner.summary,
        )
        persistent_notification.async_create(
            self.hass,
            f"'{instance.summary}' is not applied to {entity_id}: it conflicts with "
            f"'{winner.summary}', which started first.",
            title="Program conflict",
            notification_id=f"{DOMAIN}_program_{instance.uid}_{entity_id}",
        )
