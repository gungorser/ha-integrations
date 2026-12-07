"""The device's one memory: only the user teaches it, events replace the axes they set, a sync
clears it, a changed value is applied by no one but an event (gungors 3.22)."""
from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory

from homeassistant.core import HomeAssistant

from custom_components.gungors.const import DOMAIN
from custom_components.gungors.core import ENTITIES

from .test_program import (
    LAMP,
    LIGHT,
    RED,
    WHITE,
    add_entry,
    lamp,
    setup_all,
    tick,
)


def entity(hass: HomeAssistant):
    return hass.data[DOMAIN][ENTITIES][LIGHT]


async def test_user_colour_is_memory_and_survives_a_program(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await tick(hass, freezer, timedelta(seconds=16))  # past the echo of the start's own requests
    lamp(hass, True, 200, rgb=RED)  # the user's own change
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=11))
    assert tuple(entity(hass)._prog_memory["color"]) == RED
    calls.clear()
    # A program without any light rule or event: the colour is the user's, it is not touched.
    await add_entry(hass, "kaan", {"target": LIGHT, "climate": {"temperature": {"min": 19}}},
                    timedelta(seconds=-1), timedelta(hours=1))
    await tick(hass, freezer, timedelta(minutes=1))
    assert tuple(entity(hass)._prog_memory["color"]) == RED
    assert not calls.of("light", "turn_on", LAMP)
    await tick(hass, freezer, timedelta(hours=1))
    assert tuple(entity(hass)._prog_memory["color"]) == RED
    assert not calls.of("light", "turn_on", LAMP)


async def test_power_on_colour_of_a_bulb_is_not_a_choice(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await tick(hass, freezer, timedelta(seconds=16))
    lamp(hass, True, 200, rgb=RED)
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=11))
    assert tuple(entity(hass)._prog_memory["color"]) == RED
    # The bulb loses its link, comes back lit in its own white: not the user's choice.
    hass.states.async_set(LAMP, "unavailable")
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=11))
    lamp(hass, True, 254, rgb=WHITE)
    await hass.async_block_till_done()
    await tick(hass, freezer, timedelta(seconds=11))
    assert tuple(entity(hass)._prog_memory["color"]) == RED


async def test_turn_on_without_a_colour_gets_the_memory_or_the_default(
    hass: HomeAssistant, calls
) -> None:
    await setup_all(hass)
    lamp(hass, False)
    await hass.async_block_till_done()
    ent = entity(hass)
    from custom_components.gungors.core import Request  # noqa: PLC0415

    # No choice yet: the layer's default colour (warm, 2200 K), sent to the bulb.
    ent._prog_memory = {}
    await ent.gw_request(Request({"on": True, "brightness": 128}, tags={"occupancy"}))
    await hass.async_block_till_done()
    data = calls.of("light", "turn_on", LAMP)[-1]
    assert data["brightness"] == 128 and data["color_temp_kelvin"] == 2200
    # The bulb's own report of that (an echo) is not a choice either.
    lamp(hass, True, 128)
    await hass.async_block_till_done()
    assert ent._prog_memory == {}
    # A user's colour wins over the default.
    lamp(hass, False)
    ent._prog_memory = {"color": RED}
    await hass.async_block_till_done()
    await ent.gw_request(Request({"on": True, "brightness": 128}, tags={"occupancy"}))
    await hass.async_block_till_done()
    assert tuple(calls.of("light", "turn_on", LAMP)[-1]["rgb_color"]) == RED


async def test_event_replaces_only_its_axes(hass: HomeAssistant) -> None:
    await setup_all(hass)
    ent = entity(hass)
    ent._prog_memory = {"brightness": 80.0, "color": RED}
    ent._prog_remember({"color_temp": 2200.0})  # a colour replaces a colour (of any kind)
    assert ent._prog_memory == {"brightness": 80.0, "color_temp": 2200.0}
    ent._prog_remember({"brightness": 10.0})
    assert ent._prog_memory == {"brightness": 10.0, "color_temp": 2200.0}


async def test_sync_clears_the_users_choice(hass: HomeAssistant, calls) -> None:
    await setup_all(hass)
    lamp(hass, True, 200, rgb=RED)
    await hass.async_block_till_done()
    assert await entity(hass).gw_sync()
    await hass.async_block_till_done()
    assert entity(hass)._prog_memory == {}  # `on_sync` is off: the choice is gone
    assert hass.states.get(LIGHT).state == "off"


async def test_restart_keeps_the_one_memory(hass: HomeAssistant) -> None:
    from pytest_homeassistant_custom_component.common import (  # noqa: PLC0415
        mock_restore_cache_with_extra_data,
    )
    from homeassistant.core import State  # noqa: PLC0415

    mock_restore_cache_with_extra_data(
        hass, [(State(LIGHT, "on"), {"program": {"memory": {"color": [255, 0, 0], "brightness": 40}}})]
    )
    await setup_all(hass)
    assert entity(hass)._prog_memory == {"color": RED, "brightness": 40}


async def test_an_older_memory_per_layer_is_read(hass: HomeAssistant) -> None:
    from pytest_homeassistant_custom_component.common import (  # noqa: PLC0415
        mock_restore_cache_with_extra_data,
    )
    from homeassistant.core import State  # noqa: PLC0415

    mock_restore_cache_with_extra_data(
        hass, [(State(LIGHT, "on"), {"program": {"memories": {
            "fixed:global": {"color": [255, 255, 255]}, "program:x": {"color": [255, 0, 0]}}}})]
    )
    await setup_all(hass)
    assert entity(hass)._prog_memory["color"] == RED


async def test_motion_sensor_lights_with_the_default_colour(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    """koridor2: the bulb is white after a power cut; the sensor still lights it warm."""
    from .conftest import setup_platform  # noqa: PLC0415

    lamp_id, sensor = "light.koridor2_lamp", "binary_sensor.koridor2_sensor_occupancy"
    attrs = {"supported_color_modes": ["color_temp", "xy"], "supported_features": 0}
    hass.states.async_set(lamp_id, "off", attrs)
    hass.states.async_set(sensor, "off")
    hass.states.async_set("sun.sun", "below_horizon")
    await setup_platform(hass, "light", {
        "name": "koridor2_light",
        "features": ["program", {"occupancy": sensor}, {"link": lamp_id}],
    })
    await tick(hass, freezer, timedelta(seconds=16))
    hass.states.async_set(sensor, "on")
    await hass.async_block_till_done()
    data = calls.of("light", "turn_on", lamp_id)[-1]
    assert data["brightness"] == 128 and data["color_temp_kelvin"] == 2200
