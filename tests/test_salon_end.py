"""A program ending must not switch the light (2026-12-03: salon went off at 19:00)."""
from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory

from homeassistant.core import HomeAssistant

from custom_components.gungors.const import DOMAIN
from custom_components.gungors.core import ENTITIES
from custom_components.gungors.defaults import async_get_defaults

from .test_live_classes import LIVE
from .test_program import COVER, LAMP, LIGHT, THERMOSTAT, add_entry, lamp, setup_all, tick


async def test_program_end_leaves_the_light(
    hass: HomeAssistant, calls, freezer: FrozenDateTimeFactory
) -> None:
    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {})
    lamp(hass, False)
    await hass.async_block_till_done()
    await add_entry(hass, "Salon", {"class": "livingroom", "target": [LIGHT, THERMOSTAT, COVER],
                                    "fields": {"light": "warm"}},
                    timedelta(minutes=1), timedelta(hours=2))
    await tick(hass, freezer, timedelta(minutes=1, seconds=2))
    entity = hass.data[DOMAIN][ENTITIES][LIGHT]
    assert entity.gw_event_choice("on_hold") is not None
    await entity.gw_event("on_hold", preset="warm")
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "on"
    print("during", dict(hass.states.get(LIGHT).attributes))
    offs = len(calls.of("light", "turn_off", LAMP))
    await tick(hass, freezer, timedelta(hours=1, minutes=58))
    await tick(hass, freezer, timedelta(minutes=2))
    attrs = hass.states.get(LIGHT).attributes
    print("after", dict(attrs))
    assert not attrs["layer"].startswith("program:")
    assert hass.states.get(LIGHT).state == "on"
    assert len(calls.of("light", "turn_off", LAMP)) == offs


async def test_frost_shows_off_and_heat_returns(hass: HomeAssistant, calls) -> None:
    """Climate off = frost: Home Assistant sees `off` (the thermostat keeps 5 °C), `heat`
    brings the remembered (not the frost) temperature, warm/cozy/rest are presets."""
    from .test_program import TRV, trv  # noqa: PLC0415

    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {"global": {"frost_protection": True}})
    trv(hass, "heat", 21)
    await hass.async_block_till_done()
    entity = hass.data[DOMAIN][ENTITIES][THERMOSTAT]
    await entity.gw_event("on_entry", preset="off")
    await hass.async_block_till_done()
    state = hass.states.get(THERMOSTAT)
    assert (state.state, state.attributes["temperature"], state.attributes["hvac_action"]) == ("off", 5, "off")
    assert state.attributes["is_off"] is True and state.attributes["preset"] == "off"
    assert hass.states.get(TRV).state == "heat" and hass.states.get(TRV).attributes["temperature"] == 5
    assert state.attributes["preset_modes"] == ["warm", "cozy", "rest"]
    await hass.services.async_call("climate", "set_hvac_mode",
                                   {"entity_id": THERMOSTAT, "hvac_mode": "heat"}, blocking=True)
    await hass.async_block_till_done()
    state = hass.states.get(THERMOSTAT)
    assert state.state == "heat" and state.attributes["temperature"] == 21 and state.attributes["is_off"] is False
    await hass.services.async_call("climate", "set_preset_mode",
                                   {"entity_id": THERMOSTAT, "preset_mode": "warm"}, blocking=True)
    await hass.async_block_till_done()
    state = hass.states.get(THERMOSTAT)
    assert (state.state, state.attributes["temperature"], state.attributes["preset_mode"]) == ("heat", 23, "warm")
    await hass.services.async_call("climate", "turn_off", {"entity_id": THERMOSTAT}, blocking=True)
    await hass.async_block_till_done()
    state = hass.states.get(THERMOSTAT)
    assert (state.state, state.attributes["temperature"], state.attributes["is_off"]) == ("off", 5, True)
    assert hass.states.get(TRV).state == "heat"


async def test_without_frost_protection_off_is_real_off(hass: HomeAssistant, calls) -> None:
    from .test_program import TRV, trv  # noqa: PLC0415

    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {"global": {"frost_protection": False}})
    trv(hass, "heat", 5)  # a room left at 5 °C by an earlier frost alias is plain heat now
    await hass.async_block_till_done()
    entity = hass.data[DOMAIN][ENTITIES][THERMOSTAT]
    assert hass.states.get(THERMOSTAT).attributes["is_off"] is False
    await entity.gw_event("on_entry", preset="off")
    await hass.async_block_till_done()
    assert hass.states.get(THERMOSTAT).state == "off" and hass.states.get(TRV).state == "off"


async def test_house_sync(hass: HomeAssistant, calls) -> None:
    """`gungors.sync` and the integration's button: every device to its top layer's on_sync."""
    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {"global": {"insulation": False}})
    await hass.async_block_till_done()
    assert hass.states.get(LIGHT).state == "on"
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await hass.async_block_till_done()
    # global's on_sync (no insulation mixin to say keepoptimal): light off, climate off, cover closed
    assert hass.states.get(LIGHT).state == "off"
    assert hass.states.get(LIGHT).attributes["is_off"] is True
    assert hass.states.get(COVER).attributes["current_position"] == 0


async def test_house_sync_turns_cameras_on(hass: HomeAssistant, calls) -> None:
    """`camera: 'on'` in global's on_sync: a camera without on/off is switched by its
    device's `_camera_enabled` switch, also when switched off by hand."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er  # noqa: PLC0415
    from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: PLC0415

    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {})
    entry = MockConfigEntry(domain="eufy_security")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("eufy", "d1")})
    registry = er.async_get(hass)
    registry.async_get_or_create("camera", "eufy", "cam", suggested_object_id="doorbell", device_id=device.id)
    registry.async_get_or_create("switch", "eufy", "sw", suggested_object_id="doorbell_camera_enabled", device_id=device.id)
    hass.states.async_set("camera.doorbell", "idle", {"supported_features": 2})
    hass.states.async_set("switch.doorbell_camera_enabled", "off")
    switched = []
    hass.services.async_register("switch", "turn_on", lambda call: switched.append(call.data["entity_id"]))
    await hass.services.async_call(DOMAIN, "sync", {}, blocking=True)
    await hass.async_block_till_done()
    assert switched and "switch.doorbell_camera_enabled" in str(switched)


async def test_camera_only_on_off(hass: HomeAssistant) -> None:
    import pytest  # noqa: PLC0415
    import voluptuous as vol  # noqa: PLC0415

    from custom_components.gungors.classes import parse_config  # noqa: PLC0415

    with pytest.raises(vol.Invalid, match="camera is 'on' or 'off'"):
        parse_config({"classes": {"x": {"ui": "fixed", "events": {"on_sync": {"camera": "dim"}}}}})


async def test_frost_off_survives_the_device_coming_back(hass: HomeAssistant, calls) -> None:
    """Live 2026-12-04: after a restart the thermostat told `heat 5` (frost, the `off`
    alias); that is not a turn-on: the selection stays `off`, a rerun keeps 5 °C
    (it had become `on`, and with 3.10.0 `on` heated every room at 18 °C)."""
    from .test_program import TRV, trv  # noqa: PLC0415

    await setup_all(hass)
    await async_get_defaults(hass).async_set(LIVE, {"global": {"frost_protection": True, "heat_preset": "rest"}})
    trv(hass, "heat", 21)
    await hass.async_block_till_done()
    entity = hass.data[DOMAIN][ENTITIES][THERMOSTAT]
    await entity.gw_event("on_entry", preset="off")
    await hass.async_block_till_done()
    assert hass.states.get(THERMOSTAT).attributes["preset"] == "off"
    entity._link_sent_at = 0  # long after our own command: the device speaks for itself
    hass.states.async_set(TRV, "unknown", {})
    await hass.async_block_till_done()
    entity._gw_hvac_mode = entity._gw_target_temp = None  # a restart: nothing known of the device yet
    trv(hass, "heat", 5)
    await hass.async_block_till_done()
    assert hass.states.get(THERMOSTAT).attributes["preset"] == "off"
    entity._prog_started = False  # a restart's first refresh reruns the selection
    await entity._prog_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(THERMOSTAT)
    assert (state.state, state.attributes["temperature"], state.attributes["preset"]) == ("off", 5, "off")
    assert hass.states.get(TRV).attributes["temperature"] == 5
