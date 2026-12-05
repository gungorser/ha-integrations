"""The Gereksiz menu's baseline: where a device should be (`on_sync`) and whether it deviates."""
from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory

from homeassistant.core import HomeAssistant

from .test_class_programs import bedroom
from .test_program import BLIND, COVER, LIGHT, THERMOSTAT, add_entry, lamp, setup_all, tick


async def baseline(hass_ws_client, hass: HomeAssistant, mode: str) -> dict[str, dict]:
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "gungors/baseline", "mode": mode})
    result = await client.receive_json()
    assert result["success"], result
    return {d["entity_id"]: d for d in result["result"]["devices"]}


async def test_global_light_deviates_when_on(hass: HomeAssistant, calls, hass_ws_client) -> None:
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    devices = await baseline(hass_ws_client, hass, "global")
    assert devices[LIGHT]["expected"] == {"state": "off"} and not devices[LIGHT]["deviates"]
    lamp(hass, True)
    await hass.async_block_till_done()
    devices = await baseline(hass_ws_client, hass, "global")
    assert devices[LIGHT]["deviates"]
    assert devices[COVER]["expected"]["state"] == "position"


async def test_calendar_baseline_follows_the_open_program(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory, hass_ws_client
) -> None:
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    before = await baseline(hass_ws_client, hass, "calendar")
    await add_entry(hass, "Yatak", bedroom(heat_preset="cozy"), timedelta(minutes=1), timedelta(hours=8))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    calendar = await baseline(hass_ws_client, hass, "calendar")
    glob = await baseline(hass_ws_client, hass, "global")
    # the bedroom's on_sync heats; the global one does not: the same thermostat, two answers
    assert calendar[THERMOSTAT]["expected"]["state"] == "heat"
    assert glob[THERMOSTAT]["expected"]["state"] == "off"
    assert not calendar[THERMOSTAT]["deviates"]  # the program entry heated it already
    assert glob[THERMOSTAT]["deviates"]
    assert before[THERMOSTAT]["expected"]["state"] == "off"
    # a cover left open while the baseline closes it
    assert calendar[COVER]["expected"]["position"] == 0


async def test_apply_baseline(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    lamp(hass, True)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "gungors", "apply_baseline", {"entity_id": LIGHT, "mode": "global"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "off"
