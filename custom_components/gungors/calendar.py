"""Calendar platform for the gungors integration: `calendar.program`.

```yaml
calendar:
  - platform: gungors
    name: program
```

Each entry is a program (its description: see rules.py); a program's `start`
or `end` can be relative to the sun, and the events shown here carry the real
times of each occurrence. The entries live in
the program manager (program.py), which refuses a change that leaves an entry
unreadable or makes two entries conflict; the error shows where the change was
made (the calendar dialog, the program card, a service call). The values the
programs clamp come from the default classes (defaults.py, YAML `gungors: defaults:`); the `defaults` attribute shows its chain as text, and an older
`defaults:` option here is ignored with a warning.
`gungors.pause_program` / `gungors.resume_program` (field `uid`) pause and resume
an entry's running occurrence; the `paused` attribute lists the paused entries.
Timeless programs (no time of their own) are kept by the manager:
`gungors.save_timeless_program` / `delete_timeless_program` change them,
`gungors.start_program` / `stop_program` (`uid` or the name, optional `duration`,
`start` and `no_resume`) run them. `gungors.pin_program` pins an entry or a timeless program. The
websocket command `gungors/programs` lists them all with their state;
websocket command `gungors/baseline` says which devices deviate from a baseline;
`gungors/conflicts` lists what a run would pause (`uid`, optional `start`, `duration`).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from ical.calendar import Calendar
from ical.event import Event
from ical.exceptions import CalendarParseError
from ical.store import EventStore, EventStoreError
from ical.types import Range, Recur
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.calendar import (
    EVENT_END,
    EVENT_RRULE,
    EVENT_START,
    PLATFORM_SCHEMA as CALENDAR_PLATFORM_SCHEMA,
    CalendarEntity,
    CalendarEntityFeature,
    CalendarEvent,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.reload import async_setup_reload_service
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import dt as dt_util

import logging

from . import PLATFORMS
from .const import DOMAIN
from .program import Instance, async_get_manager
from .defaults import async_get_defaults

_LOGGER = logging.getLogger(__name__)

CONF_DEFAULTS = "defaults"
DATA_WS = "program_ws"


PLATFORM_SCHEMA = CALENDAR_PLATFORM_SCHEMA.extend(
    {
        vol.Optional(CONF_NAME, default="program"): cv.string,
        vol.Optional(CONF_DEFAULTS): object,  # gungors before 2.0; ignored
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    await async_setup_reload_service(hass, DOMAIN, PLATFORMS)
    manager = async_get_manager(hass)
    if config.get(CONF_DEFAULTS):
        _LOGGER.warning(
            "calendar.program `defaults:` is ignored since gungors 2.0: the default chain "
            "(gungors: defaults:) holds the values"
        )
    await manager.async_configure()
    async_add_entities([ProgramCalendar(config[CONF_NAME])], True)
    platform = entity_platform.async_get_current_platform()
    uid = {vol.Required("uid"): cv.string}
    for service, schema, method in (
        ("pause_program", uid, "async_pause"),
        ("resume_program", uid, "async_resume"),
        ("sync_program", uid, "async_sync"),
        ("pin_program", {**uid, vol.Optional("pinned", default=True): cv.boolean}, "async_pin"),
        ("start_program", {
            **uid,
            vol.Optional("duration"): cv.positive_time_period,
            vol.Optional("start"): cv.datetime,
            vol.Optional("no_resume"): vol.All(cv.ensure_list, [cv.string]),
        }, "async_start_program"),
        ("stop_program", uid, "async_stop_program"),
        ("save_timeless_program", {
            vol.Optional("uid"): cv.string,
            vol.Required("summary"): cv.string,
            vol.Required("description"): cv.string,
        }, "async_save_timeless"),
        ("delete_timeless_program", uid, "async_delete_timeless"),
        ("delete_program", uid, "async_delete_program"),
    ):
        platform.async_register_entity_service(service, schema, method)
    platform.async_register_entity_service(
        "save_program",
        {vol.Optional("uid"): cv.string, vol.Required("yaml"): cv.string},
        "async_save_program",
        supports_response=SupportsResponse.OPTIONAL,
    )
    if not hass.data.setdefault(DOMAIN, {}).get(DATA_WS):
        websocket_api.async_register_command(hass, ws_programs)
        websocket_api.async_register_command(hass, ws_program_defs)
        websocket_api.async_register_command(hass, ws_program_parse)
        websocket_api.async_register_command(hass, ws_conflicts)
        websocket_api.async_register_command(hass, ws_classes)
        websocket_api.async_register_command(hass, ws_baseline)
        hass.data[DOMAIN][DATA_WS] = True


@websocket_api.websocket_command({vol.Required("type"): "gungors/classes"})
@callback
def ws_classes(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The program classes the card offers, with the fields it asks (defaults.py)."""
    from .defaults import class_forms  # noqa: PLC0415

    connection.send_result(msg["id"], class_forms(async_get_defaults(hass)))


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/baseline",
    vol.Required("mode"): vol.In(("global", "calendar")),
    vol.Optional("entity_ids"): [cv.entity_id],
})
@callback
def ws_baseline(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Where each gungors device should be in the baseline `global` or `calendar` and
    whether it deviates (the Gereksiz menu's card)."""
    connection.send_result(
        msg["id"], {"devices": async_get_manager(hass).baseline(msg["mode"], msg.get("entity_ids"))}
    )


@websocket_api.websocket_command({vol.Required("type"): "gungors/programs"})
@callback
def ws_programs(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Every program entry and timeless program with its state (program card)."""
    connection.send_result(msg["id"], {"programs": async_get_manager(hass).programs()})


@websocket_api.websocket_command({vol.Required("type"): "gungors/program_defs"})
@callback
def ws_program_defs(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The programs as YAML (programs_yaml.py), with their switch state (program card)."""
    connection.send_result(msg["id"], {"programs": async_get_manager(hass).program_defs()})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/program_parse", vol.Required("yaml"): cv.string,
})
@callback
def ws_program_parse(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """A program's YAML as the card's form fields: {name, class, target, fields, when}
    (`when` elements: {start, end, days} or {on_demand: "3h"}). Errors: the YAML's own."""
    from .programs_yaml import parse_program_def  # noqa: PLC0415
    from .rules import duration_text  # noqa: PLC0415

    try:
        program = parse_program_def(msg["yaml"])
    except vol.Invalid as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    when: list[dict[str, Any]] = []
    for item in program.when:
        if item.on_demand is not None:
            when.append({"on_demand": duration_text(item.on_demand)})
        else:
            when.append({"start": item.start, "end": item.end, "days": list(item.days)})
    body = program.body
    connection.send_result(msg["id"], {
        "name": program.name, "class": body.get("class"), "target": body.get("target"),
        "fields": body.get("fields") or {}, "when": when,
        "form": bool(body.get("class")) and set(body) <= {"class", "target", "fields"},
    })


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/conflicts",
    vol.Required("uid"): cv.string,
    vol.Optional("start"): cv.datetime,
    vol.Optional("duration"): cv.positive_time_period,
})
@callback
def ws_conflicts(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The entry occurrences a run of a timeless program would pause (program card)."""
    manager = async_get_manager(hass)
    try:
        uid = manager.timeless_uid(msg["uid"])
        found = manager.conflicts(uid, msg.get("start"), msg.get("duration"))
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "invalid", str(err))
        return
    connection.send_result(msg["id"], {"conflicts": found})


_READ_ONLY = (
    "The calendar is read-only: programs are YAML (gungors.save_program, gungors.delete_program)"
)


def _parse_event(event: dict[str, Any]) -> Event:
    """An ical event from Home Assistant's event fields (as local_calendar does)."""
    event = dict(event)
    if rrule := event.get(EVENT_RRULE):
        event[EVENT_RRULE] = Recur.from_rrule(rrule)
    # Stored as floating local times, so recurrences follow the local timezone.
    for key in (EVENT_START, EVENT_END):
        value = event.get(key)
        if isinstance(value, datetime) and value.tzinfo is not None:
            event[key] = dt_util.as_local(value).replace(tzinfo=None)
    try:
        return Event(**event)
    except CalendarParseError as err:
        raise vol.Invalid(f"Error parsing event input fields: {err}") from err


def _local(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_local(value)


def _calendar_event(instance: Instance) -> CalendarEvent:
    """An occurrence for Home Assistant, with its real (sun-relative) times."""
    event = instance.event
    assert event is not None
    start: datetime | date
    end: datetime | date
    if isinstance(event.start, datetime) or (
        instance.program is not None
        and (instance.program.start is not None or instance.program.end is not None)
    ):
        start, end = _local(instance.start), _local(instance.end)
    else:
        start, end = event.start, event.end
        if end <= start:
            end = start + timedelta(days=1)
    return CalendarEvent(
        summary=event.summary or "",
        start=start,
        end=end,
        description=event.description,
        uid=event.uid,
        rrule=event.rrule.as_rrule_str() if event.rrule else None,
        recurrence_id=event.recurrence_id,
        location=event.location,
    )


def _replace_series(calendar: Calendar, uid: str, new_event: Event) -> bool:
    """Change the repeat of a whole series, which ical refuses to edit in place.

    The series (with its edited occurrences, which may no longer fall on the new
    days) is replaced by the new entry under the same uid.
    """
    master = next(
        (e for e in calendar.events if e.uid == uid and e.recurrence_id is None), None
    )
    if (
        master is None
        or master.rrule is None
        or new_event.rrule is None
        or master.rrule.as_rrule_str() == new_event.rrule.as_rrule_str()
    ):
        return False
    calendar.events = [e for e in calendar.events if e.uid != uid]
    EventStore(calendar).add(
        new_event.model_copy(
            update={
                "uid": uid,
                "created": master.created,
                "sequence": (master.sequence or 0) + 1,
            }
        )
    )
    return True


def _range(recurrence_range: str | None) -> Range:
    return Range.THIS_AND_FUTURE if recurrence_range == Range.THIS_AND_FUTURE else Range.NONE


class ProgramCalendar(CalendarEntity):
    """The program entries; changes go through the manager's checks."""

    _attr_supported_features = (
        CalendarEntityFeature.CREATE_EVENT
        | CalendarEntityFeature.DELETE_EVENT
        | CalendarEntityFeature.UPDATE_EVENT
    )

    def __init__(self, name: str) -> None:
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_program_calendar"
        self._event: CalendarEvent | None = None

    @property
    def _manager(self):
        return async_get_manager(self.hass)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._manager.add_listener(self._entries_changed))
        # the `defaults` attribute follows the classes (`gungors: defaults:`)
        self.async_on_remove(async_get_defaults(self.hass).add_listener(self.async_write_ha_state))

    def _entries_changed(self) -> None:
        self.async_schedule_update_ha_state(True)

    @property
    def event(self) -> CalendarEvent | None:
        return self._event

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "on_hold": self._manager.on_hold,
            "paused": self._manager.paused_now(),
            "preheating": sorted({k.split("|", 1)[0] for k in self._manager.preheating()}),
            "pinned": sorted(self._manager.pinned),
            "timeless": sorted(self._manager.timeless),
            "defaults": async_get_defaults(self.hass).text,
        }

    async def async_pause(self, uid: str) -> None:
        await self._manager.async_pause(uid)

    async def async_resume(self, uid: str) -> None:
        await self._manager.async_resume(uid)

    async def async_sync(self, uid: str) -> None:
        await self._manager.async_sync(uid)

    async def async_pin(self, uid: str, pinned: bool = True) -> None:
        await self._manager.async_pin(uid, pinned)

    async def async_start_program(
        self,
        uid: str,
        duration: timedelta | None = None,
        start: datetime | None = None,
        no_resume: list[str] | None = None,
    ) -> None:
        manager = self._manager
        await manager.async_start(manager.timeless_uid(uid), duration, start, no_resume)

    async def async_stop_program(self, uid: str) -> None:
        manager = self._manager
        await manager.async_stop(manager.timeless_uid(uid))

    async def async_save_timeless(
        self, summary: str, description: str, uid: str | None = None
    ) -> None:
        await self._manager.async_save_timeless(summary, description, uid)

    async def async_delete_timeless(self, uid: str) -> None:
        manager = self._manager
        await manager.async_delete_timeless(manager.timeless_uid(uid))

    async def async_update(self) -> None:
        instance = self._manager.next_instance(dt_util.now())
        self._event = _calendar_event(instance) if instance is not None else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        return [_calendar_event(i) for i in self._manager.instances(start_date, end_date)]

    async def async_create_event(self, **kwargs: Any) -> None:
        raise HomeAssistantError(_READ_ONLY)

    async def async_update_event(
        self,
        uid: str,
        event: dict[str, Any],
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        raise HomeAssistantError(_READ_ONLY)

    async def async_delete_event(
        self,
        uid: str,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        raise HomeAssistantError(_READ_ONLY)

    async def async_save_program(self, yaml: str, uid: str | None = None) -> dict[str, Any]:
        return {"uid": await self._manager.async_save_program(yaml, uid)}

    async def async_delete_program(self, uid: str) -> None:
        await self._manager.async_delete_program(uid)
