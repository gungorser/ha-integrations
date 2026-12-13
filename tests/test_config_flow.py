"""Config entry and options flow: the default chain and Immich in the UI, imported from YAML."""
from __future__ import annotations

from unittest.mock import patch

import datetime

import pytest
import voluptuous_serialize

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.gungors.const import DOMAIN
from custom_components.gungors.defaults import BUILTIN_TEXT, async_get_defaults

SUN = "{{ 100 if is_state('sun.sun', 'above_horizon') else 0 }}"
IMMICH = {
    "url": "http://immich",
    "users": {"sercan": "k1", "melike": "k2"},
    "owner": "sercan",
    "scan_interval": 0,
    "people": {"Kaan": "Kaan"},
    "trips": {"distance_km": 50, "min_days": {"netherlands": 2}},
    "partou": {"username": "a@b.c", "password": "pw", "after": "18:00"},
}


@pytest.fixture(autouse=True)
def no_immich_network(monkeypatch):
    async def run(self, force: bool = False) -> None:
        return None

    monkeypatch.setattr("custom_components.gungors.immich.ImmichManager.async_run", run)


async def _entry(hass: HomeAssistant, options: dict) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Gungor Customizations", data={}, options=options)
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    return entry


def dim(hass: HomeAssistant) -> float:
    manager = async_get_defaults(hass)
    return manager.values(manager.fixed()[-1], "light", "dim")["brightness"]


async def test_yaml_is_imported_into_an_entry(hass: HomeAssistant) -> None:
    config = {DOMAIN: {
        "presets": {
            "light": {"dim": {"brightness_pct": 20}},
            "cover": {"default": {"current_position": SUN}},
        },
        "immich": IMMICH,
    }}
    assert await async_setup_component(hass, DOMAIN, config)
    await hass.async_block_till_done()
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    options = entries[0].options
    # The older presets are kept (a rollback); the built-in classes apply.
    assert options["presets"]["light"]["dim"] == {"brightness_pct": 20}
    assert "defaults" not in options
    assert dim(hass) == 50.0
    assert options["immich"]["users"] == {"sercan": "k1", "melike": "k2"}
    assert options["immich"]["partou"]["password"] == "pw"
    assert options["immich"]["partou"]["after"] == "18:00"
    assert hass.states.get("button.immich_sync") is not None


async def test_entry_wins_and_yaml_gets_a_repair(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={},
        options={"presets": {"light": {"dim": {"brightness_pct": 30}}}},
    )
    entry.add_to_hass(hass)
    config = {DOMAIN: {"presets": {"light": {"dim": {"brightness_pct": 20}}}}}
    assert await async_setup_component(hass, DOMAIN, config)
    await hass.async_block_till_done()
    # An entry without classes gets the built-in ones.
    assert dim(hass) == 50.0
    assert "defaults" not in entry.options
    assert entry.options["presets"] == {"light": {"dim": {"brightness_pct": 30}}}
    assert ir.async_get(hass).async_get_issue(DOMAIN, "yaml_ignored") is not None
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_user_step_single_instance(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {"presets": {}}
    await hass.async_block_till_done()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT


async def _open(hass: HomeAssistant, entry: MockConfigEntry, *path: str) -> dict:
    """Configure: menu Ev konfigürasyonu / Services, Services: menu Immich / Budget Thuis."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["fields", "services"]
    for step in path:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == path[-1]
    return result


async def test_classes_come_from_yaml(hass: HomeAssistant) -> None:
    """`gungors: defaults:` (a mapping, ha-configs gungors.yaml) gives the classes, also next
    to an entry; an old `defaults` option is dropped; gungors.reload reads it again."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={"presets": {}, "defaults": BUILTIN_TEXT})
    entry.add_to_hass(hass)
    classes = {"classes": {"global": {"ui": "fixed", "defaults": {"light": {"dim": {"brightness_pct": 25}}}}}}
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"defaults": classes}})
    await hass.async_block_till_done()
    assert dim(hass) == 25.0
    assert "defaults" not in entry.options
    assert ir.async_get(hass).async_get_issue(DOMAIN, "yaml_ignored") is None
    classes["classes"]["global"]["defaults"]["light"]["dim"]["brightness_pct"] = 35
    with patch(
        "custom_components.gungors.async_integration_yaml_config",
        return_value={DOMAIN: {"defaults": classes}},
    ):
        hass.bus.async_fire(f"event_{DOMAIN}_reloaded")
        await hass.async_block_till_done()
    assert dim(hass) == 35.0


def _immich_input(without: tuple = (), **changes) -> dict:
    data = {
        "general": {"url": "http://immich", "scan_interval": {"hours": 0, "minutes": 0, "seconds": 0}, "owner": "sercan",
                    "share_albums": True},
        "users": {"users": [{"name": "sercan", "key": ""}, {"name": "melike", "key": ""}]},
        "people": {"people": {"Kaan": "Kaan"}},
        "source_partou": {"username": "a@b.c", "password": "********", "after": "18:00:00"},
    }
    for key, value in changes.items():
        data[key] = {**data.get(key, {}), **value}
    for key in without:
        data.pop(key, None)
    return data


async def test_immich_form_keeps_secrets_and_adds_a_user(hass: HomeAssistant) -> None:
    entry = await _entry(hass, {"presets": {}, "immich": dict(IMMICH)})
    result = await _open(hass, entry, "services", "immich")
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _immich_input(users={"users": [
            {"name": "sercan", "key": ""}, {"name": "melike", "key": "new2"},
            {"name": "kaan", "key": "k3"}]}),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    immich = entry.options["immich"]
    assert immich["users"] == {"sercan": "k1", "melike": "new2", "kaan": "k3"}
    assert immich["partou"]["password"] == "pw"
    assert immich["partou"]["after"] == "18:00"
    assert immich["trips"] == IMMICH["trips"]  # kept: the trip rule sets them
    assert immich["share_albums"] is True


async def test_immich_form_removes_a_user_and_turns_off(hass: HomeAssistant) -> None:
    entry = await _entry(hass, {"presets": {}, "immich": dict(IMMICH)})
    result = await _open(hass, entry, "services", "immich")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _immich_input(users={"users": [{"name": "sercan"}]})
    )
    assert entry.options["immich"]["users"] == {"sercan": "k1"}
    await hass.async_block_till_done()

    result = await _open(hass, entry, "services", "immich")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _immich_input(general={"url": ""})
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "immich" not in entry.options


TRIP_RULES = """
rules:
  trip:
    name: Gezi
    dashboard: null
    settings:
      distance_km: {name: Uzaklık, default: 50, selector: {number: {min: 0, max: 10000}}}
      advanced: {name: Gelişmiş, selector: {object: {}}}
"""


async def test_trip_rule_settings_without_a_page(hass: HomeAssistant, tmp_path) -> None:
    from custom_components.gungors.immich_ui import load_rules

    (tmp_path / "gungors").mkdir()
    (tmp_path / "gungors" / "immich_rules.yaml").write_text(TRIP_RULES)
    hass.config.config_dir = str(tmp_path)
    assert load_rules(hass)["trip"]["ui"] is False  # no photos, no buttons needed
    entry = await _entry(hass, {"presets": {}, "immich": dict(IMMICH)})
    result = await _open(hass, entry, "services", "immich")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _immich_input(rule_trip={"distance_km": 60, "advanced": {"detail": {"turkey": "street"}}}),
    )
    assert result["type"] is FlowResultType.FORM  # an invalid value is refused
    assert result["errors"] == {"base": "invalid"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _immich_input(rule_trip={"distance_km": 60, "advanced": {"min_days": {"netherlands": 3}}}),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["immich"]["trips"] == {"min_days": {"netherlands": 3}, "distance_km": 60.0}


async def test_immich_form_new_user_needs_a_key(hass: HomeAssistant) -> None:
    entry = await _entry(hass, {"presets": {}, "immich": dict(IMMICH)})
    result = await _open(hass, entry, "services", "immich")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _immich_input(users={"users": [{"name": "kaan", "key": ""}]})
    )
    assert result["errors"] == {"base": "invalid"}
    assert "kaan" in result["description_placeholders"]["error"]


async def test_immich_form_holds_secrets_and_durations(hass: HomeAssistant) -> None:
    from custom_components.gungors.config_flow import _immich_form_values

    values = _immich_form_values({**IMMICH, "scan_interval": 600})
    assert values["source_partou"]["password"] == "pw"
    assert values["users"]["users"][0] == {"name": "sercan", "key": "k1"}
    assert values["general"]["scan_interval"] == {"hours": 0, "minutes": 10, "seconds": 0}


async def test_sync_now_checkbox_saves_and_starts_the_run(hass: HomeAssistant, monkeypatch) -> None:
    calls = []

    class Manager:
        def async_sync(self):
            calls.append(True)

    entry = await _entry(hass, {"presets": {}, "immich": dict(IMMICH)})
    monkeypatch.setattr(
        "custom_components.gungors.config_flow.async_get_manager", lambda h: Manager()
    )
    result = await _open(hass, entry, "services", "immich")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**_immich_input(), "sync_now": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "sync_now" not in entry.options["immich"]
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=5))
    await hass.async_block_till_done()
    assert calls == [True]


async def test_video_scan_settings_sit_in_the_face_rule(hass: HomeAssistant, tmp_path) -> None:
    (tmp_path / "gungors").mkdir()
    (tmp_path / "gungors" / "immich_rules.yaml").write_text("""
rules:
  face:
    name: Yüz
    dashboard: {photos: {tag: rule/face/manual}}
    settings:
      video_ml_url: {name: ML, default: "", selector: {text: {}}}
      video_every: {name: Sıklık, default: 3, selector: {number: {min: 0.5, max: 30, step: 0.5}}}
  face_recognition:
    name: Tanıma
    dashboard: {photos: {tag: rule/recognize/candidate}}
    settings:
      people: {name: Kişiler, default: [], selector: {object: {multiple: true, fields: {name: {label: Kişi, selector: {text: {}}}, album: {label: Albüm, selector: {text: {}}}, min: {label: Min, selector: {number: {min: 0, max: 1, step: 0.01}}}, max: {label: Max, selector: {number: {min: 0, max: 1, step: 0.01}}}}}}}
""")
    hass.config.config_dir = str(tmp_path)
    entry = await _entry(hass, {"presets": {}, "immich": {**IMMICH, "videos": {"ml_url": "http://ml", "frames": 6, "every": 4}}})
    result = await _open(hass, entry, "services", "immich")
    schema = result["data_schema"].schema
    assert "rule_face" in schema and "rule_face_recognition" in schema and "videos" not in schema and "people" not in schema
    # the old values show in the face section until saved there
    assert result["data_schema"]({"general": _immich_input()["general"], "users": _immich_input()["users"],
                                  "source_partou": _immich_input()["source_partou"], "rule_face": {}, "rule_face_recognition": {}})["rule_face"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _immich_input(without=("people",), rule_face={"video_ml_url": "http://ml2", "video_every": 2}, rule_face_recognition={"people": [{"name": "Kaan", "album": "Kaan", "min": 0.4, "max": 0.55}, {"name": "Melike", "min": 0.3}]}),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["immich"]["videos"] == {
        "ml_url": "http://ml2", "frames": 6, "every": 2,
        "scores": {"Kaan": {"min": 0.4, "max": 0.55}, "Melike": {"min": 0.3}},
    }
    assert entry.options["immich"]["people"] == {"Kaan": "Kaan", "Melike": "Melike"}
    result = await _open(hass, entry, "services", "immich")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _immich_input(without=("people",), rule_face={"video_ml_url": ""}, rule_face_recognition={})
    )
    assert "videos" not in entry.options["immich"]


async def test_fields_form(hass: HomeAssistant) -> None:
    entry = await _entry(hass, {"presets": {}})
    result = await _open(hass, entry, "fields")
    names = [f["name"] for f in voluptuous_serialize.convert(
        result["data_schema"], custom_serializer=cv.custom_serializer)]
    assert names == ["global", "home_times", "cover_insulation", "frost_protection"]  # a section per mixin
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "global": {"heat_preset": "rest", "cozy_temperature": 20},
        "cover_insulation": {"season": "winter"},
        "home_times": {"wakeup_time": "06:30:00"},
        "frost_protection": {},
    })
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["fields"]["global"]["heat_preset"] == "rest"
    manager = async_get_defaults(hass)
    assert manager.house_fields()["wakeup_time"] == "06:30:00"
    top = manager.fixed()[-1]
    assert manager.values(top, "climate", "on") == {"hvac_mode": "heat", "temperature": 18}  # `on` is the heat_preset
    assert manager.values(top, "climate", "cozy") == {"hvac_mode": "heat", "temperature": 20}


async def test_season_field_moves_the_covers(hass: HomeAssistant) -> None:
    """cover_insulation's season: winter open by day, summer closed by day."""
    from .test_program import BLIND, setup_all  # noqa: PLC0415

    await setup_all(hass)  # sun above the horizon
    entity = hass.data["cover"].get_entity("cover.salon_cover")
    assert entity.gw_presets()["keepoptimal"]["position"] == 100
    manager = async_get_defaults(hass)
    await manager.async_set(manager.source, {"cover_insulation": {"season": "summer"}})
    await hass.async_block_till_done()
    assert entity.gw_presets()["keepoptimal"]["position"] == 0


async def test_old_house_group_still_read(hass: HomeAssistant) -> None:
    """Times saved before they became a mixin (group "") keep their value."""
    entry = await _entry(hass, {"presets": {}, "fields": {"": {"wakeup_time": "06:15:00"}}})
    await hass.async_block_till_done()
    assert async_get_defaults(hass).house_fields()["wakeup_time"] == "06:15:00"


async def test_mixin_value_saved_under_global_still_wins_until_resaved(hass: HomeAssistant) -> None:
    """A mixin value saved under its old owner group is read; its own group wins."""
    entry = await _entry(hass, {"presets": {}, "fields": {
        "global": {"wakeup_time": "06:15:00"}, "home_times": {"wakeup_time": "06:45:00"}}})
    await hass.async_block_till_done()
    assert async_get_defaults(hass).house_fields()["wakeup_time"] == "06:45:00"
    entry2 = hass.config_entries.async_get_entry(entry.entry_id)
    assert entry2 is not None


async def test_rule_settings_sit_in_the_immich_form(hass: HomeAssistant, tmp_path, monkeypatch) -> None:
    (tmp_path / "gungors").mkdir()
    (tmp_path / "gungors" / "immich_rules.yaml").write_text("""
rules:
  face:
    name: Yüz
    description: Yüzü bulunamayanlar
    dashboard: {photos: {tag: rule/face/manual}}
    settings:
      min_score: {name: Minimum skor, description: İkinci bakış eşiği, default: 0.5, selector: {number: {min: 0, max: 1, step: 0.05}}}
      detect: {name: Algıla, on_save: detect_faces, default: false, selector: {boolean: {}}}
  trip:
    name: Gezi
    dashboard: {photos: {trips: true}}
""")
    hass.config.config_dir = str(tmp_path)
    started = []

    async def detect(self):
        started.append(1)
        return {}

    monkeypatch.setattr("custom_components.gungors.immich.ImmichManager.async_detect_faces", detect)
    monkeypatch.setattr("custom_components.gungors.config_flow.async_get_manager",
                        lambda hass: __import__("custom_components.gungors.immich", fromlist=["x"]).ImmichManager.__new__(
                            __import__("custom_components.gungors.immich", fromlist=["x"]).ImmichManager))
    entry = await _entry(hass, {"immich": dict(IMMICH)})
    result = await _open(hass, entry, "services", "immich")
    assert "rule_settings" not in result.get("menu_options", [])
    assert "rule_face" in result["data_schema"].schema
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _immich_input(rule_face={"min_score": 0.4, "detect": True}),
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["immich_rules"] == {"face": {"min_score": 0.4, "detect": False}}
    await hass.async_block_till_done()
    assert started == [1]
    assert entry.options["immich"]["url"] == "http://immich"  # the rest is kept
