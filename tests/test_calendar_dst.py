"""Root cause check: Home Assistant refuses start/end with different UTC offsets."""
from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from .test_program import CALENDAR, LIGHT, setup_all


async def test_calendar_is_read_only(hass: HomeAssistant, calls, hass_ws_client) -> None:
    """The calendar takes no entries from users: programs are YAML (3.19)."""
    await hass.config.async_update(time_zone="Europe/Amsterdam")
    await setup_all(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "calendar/event/create", "entity_id": CALENDAR,
        "event": {"summary": "gece", "rrule": "FREQ=DAILY",
                  "description": json.dumps({"target": LIGHT, "light": {"brightness_pct": {"max": 30}}}),
                  "dtstart": "2026-10-24T17:00:00Z", "dtend": "2026-10-25T07:00:00Z"}})
    result = await client.receive_json()
    assert not result["success"] and "read-only" in result["error"]["message"]


def test_entry_times_are_house_time() -> None:
    """Both ends in UTC are stored as floating house time (the helper tests use)."""
    from datetime import datetime, timezone  # noqa: PLC0415

    from custom_components.gungors.calendar import _parse_event  # noqa: PLC0415

    event = _parse_event({"summary": "gece", "dtstart": datetime(2026, 10, 24, 17, tzinfo=timezone.utc),
                          "dtend": datetime(2026, 10, 25, 7, tzinfo=timezone.utc)})
    assert event.dtstart.tzinfo is None
