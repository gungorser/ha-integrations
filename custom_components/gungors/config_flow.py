"""Config and options flow: the fields of the default classes and the services in the UI.

One config entry ("Gungor Customizations"). Its options hold the field values of the
default classes (the classes are YAML, `gungors: defaults:`) and what used to be
`gungors: immich:` in YAML:

    {"fields": {"": {"wakeup_time": "07:00"}, "global": {"heat": "cozy"}},
     "presets": {...},          # gungors before 2.0 (kept for a rollback, not used)
     "immich": {"url": ..., "users": {...}, ...}}          # no "immich": Immich off

Configure opens a menu: Ev konfigürasyonu (the fields, one section per fixed class)
and Services (a menu: Immich, one form in closed sections; Kural ayarları, the settings of each
rule of gungors/immich_rules.yaml; Budget Thuis).
Wrappers, features and the program calendar stay in YAML. The entry is created from
the YAML on the first start (import step), so an existing setup keeps working.
"""
from __future__ import annotations

import copy
import datetime
import logging
import time
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .defaults import async_get_defaults
from .immich import IMMICH_SCHEMA, async_get_manager, daily_items
from .rules import defaults_json

_LOGGER = logging.getLogger(__name__)

TITLE = "Gungor Customizations"
DEFAULT_BT_INTERVAL = 3600  # Budget Thuis: hourly

SECRET_FIELDS = ("password",)


def presets_options(internal: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    """Validated presets (internal attribute names) -> the stored shape."""
    return {domain: defaults_json(presets) for domain, presets in internal.items()}


def immich_options(conf: dict[str, Any]) -> dict[str, Any]:
    """A validated `immich:` -> plain JSON (times as text)."""

    def plain(value: Any) -> Any:
        if isinstance(value, dict):
            return {str(k): plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        if isinstance(value, datetime.time):
            return value.strftime("%H:%M")
        return value

    return plain(conf)


class GungorsConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry; created by hand (built-in presets) or from the YAML."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is None:
            return self.async_show_form(step_id="user")
        return self.async_create_entry(
            title=TITLE, data={}, options={"presets": {}}
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """From `gungors: presets:` / `immich:` in YAML (already in the stored shape)."""
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        # Only what the YAML gives: a preset left out keeps following the built-in one
        # (and a `default` left out the calendar's older `defaults:`).
        options: dict[str, Any] = {"presets": dict(import_data.get("presets") or {})}
        if import_data.get("defaults"):
            options["defaults"] = import_data["defaults"]
        if import_data.get("immich"):
            options["immich"] = import_data["immich"]
        return self.async_create_entry(title=TITLE, data={}, options=options)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return GungorsOptionsFlow()


# --- options ---------------------------------------------------------------------------------------


IMMICH_TRIPS_ADVANCED = (
    "max_gap_days", "name_min_share", "name_min_photos", "min_assets",
    "home_country", "detail", "names", "min_days",
)


MASK = "********"  # an older form showed this for a stored secret: still means "keep it"


def _duration(seconds: float) -> dict[str, int]:
    """Seconds -> the hh:mm:ss dict a DurationSelector holds."""
    total = int(round(seconds))
    return {"hours": total // 3600, "minutes": total % 3600 // 60, "seconds": total % 60}


def _seconds(value: Any, default: float = 0) -> int:
    """A DurationSelector dict (or plain number of seconds) -> seconds."""
    if value is None:
        return int(default)
    if isinstance(value, dict):
        return int(
            value.get("days", 0) * 86400 + value.get("hours", 0) * 3600
            + value.get("minutes", 0) * 60 + value.get("seconds", 0)
        )
    return int(value)


def _duration_selector() -> selector.DurationSelector:
    return selector.DurationSelector(selector.DurationSelectorConfig())


LEGACY_RULE_IDS = {"face": ("recognize", "face_recognition")}  # rule id -> its earlier ids (Yüz tanıma was `recognize`, then `face_recognition`; merged into `face` in 4.20.0)

# Rule settings that drive the multi-frame video scan (video_faces.py): rule -> {setting: `videos:` key}
VIDEO_RULE_SETTINGS = {
    "face": {"video_ml_url": "ml_url", "video_every": "every", "video_frames": "frames"},
}


def _unique_names(people: dict[str, Any]) -> dict[str, Any]:
    """People without a second spelling (Immich matches names without case: `kaan` = `Kaan`)."""
    seen: set[str] = set()
    out: dict[str, Any] = {}
    for name, album in people.items():
        if name.strip().lower() not in seen:
            seen.add(name.strip().lower())
            out[name] = album
    return out


def _video_values_from_conf(
    videos: dict[str, Any], people: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """Stored `videos:` and `people:` -> the rules' settings (until saved there). The recognition
    rule's `people` rows (name, album, min, max); without stored `scores` a person starts from the
    old `maybe`/`match`."""
    out: dict[str, dict[str, Any]] = {
        rule: {name: videos[key] for name, key in names.items() if key in videos}
        for rule, names in VIDEO_RULE_SETTINGS.items()
    }
    match = videos.get("match", 0.5)
    scores = videos.get("scores") or {}
    out["face"] = {**out.get("face", {}), "people": [
        {"name": name, "album": album,
         "min": (scores.get(name) or {}).get("min", videos.get("maybe") or match),
         "max": (scores.get(name) or {}).get("max", match)}
        for name, album in _unique_names(people or {}).items()
    ]}
    return out


def _people_from_rule(saved: dict[str, Any]) -> tuple[dict[str, str], dict[str, dict[str, float]]]:
    """The recognition rule's `people` rows -> (`people:` name -> album, `videos: scores`)."""
    people: dict[str, str] = {}
    scores: dict[str, dict[str, float]] = {}
    for row in saved.get("people") or []:
        name = str((row or {}).get("name") or "").strip()
        if not name:
            continue
        people[name] = str(row.get("album") or "").strip() or name
        scores[name] = {k: float(row[k]) for k in ("min", "max") if row.get(k) is not None}
    return people, scores


def _videos_from_rules(old: dict[str, Any], saved: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The rules' video settings -> `videos:`; None when the ML address is empty (scan off)."""
    ml_url = (saved.get("face", {}).get("video_ml_url") or "").strip()
    if not ml_url:
        return None
    videos = {k: v for k, v in (old.get("videos") or {}).items() if k != "per_run"}
    videos["ml_url"] = ml_url
    if "people" in saved.get("face", {}):
        videos["scores"] = _people_from_rule(saved["face"])[1]
    for rule, names in VIDEO_RULE_SETTINGS.items():
        for name, key in names.items():
            if key != "ml_url" and saved.get(rule, {}).get(name) is not None:
                videos[key] = saved[rule][name]
    return videos


def _trip_values_from_conf(trips: dict[str, Any]) -> dict[str, Any]:
    """Stored `trips:` -> the trip rule's settings (until saved there)."""
    out: dict[str, Any] = {}
    if "distance_km" in trips:
        out["distance_km"] = trips["distance_km"]
    advanced = {k: trips[k] for k in IMMICH_TRIPS_ADVANCED if k in trips}
    if advanced:
        out["advanced"] = advanced
    return out


def _trips_from_rule(old: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    """The trip rule's settings -> `trips:` (keys without a setting are kept)."""
    advanced = saved.get("advanced") or {}
    if not isinstance(advanced, dict):
        raise vol.Invalid("trips")
    keep = {k: v for k, v in (old.get("trips") or {}).items() if k not in IMMICH_TRIPS_ADVANCED}
    return {**keep, **advanced, "distance_km": float(saved.get("distance_km", 50))}


def _rule_inputs(rules: dict[str, dict[str, Any]], user_input: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The rule sections of the form -> {rule: {setting: value}}."""
    out: dict[str, dict[str, Any]] = {}
    for rule_id, rule in rules.items():
        settings = rule.get("settings") or {}
        given = user_input.get(f"rule_{rule_id}")
        if settings and given is not None:
            out[rule_id] = {k: v for k, v in given.items() if k in settings}
    return out


def _rule_sections(rules: dict[str, dict[str, Any]]) -> dict[Any, Any]:
    """One closed section per rule that has `settings` (immich_rules.yaml, file order), under the users."""
    out: dict[Any, Any] = {}
    for rule_id, rule in rules.items():
        inner: dict[Any, Any] = {}
        for key, item in (rule.get("settings") or {}).items():
            default = item.get("default")
            marker = vol.Optional(key, default=default) if default is not None else vol.Optional(key)
            inner[marker] = selector.selector(item["selector"])
        if inner:
            out[vol.Required(f"rule_{rule_id}")] = section(vol.Schema(inner), {"collapsed": True})
    return out


# Partou's form when immich_rules.yaml has no `sources:` (a broken or old file must not hide it).
PARTOU_FALLBACK: dict[str, dict[str, Any]] = {"partou": {"settings": {
    "username": {"selector": {"text": {"type": "email"}}},
    "password": {"selector": {"text": {"type": "password"}}},
    "every": {"default": {"hours": 24, "minutes": 0, "seconds": 0}, "selector": {"duration": {}}},
}}}


def _sources_section(sources: dict[str, dict[str, Any]]) -> dict[Any, Any]:
    """One closed section `sources`: a list, one row per source (Partou is one element). A row has
    `source` and the settings of that source (immich_rules.yaml `sources:`, e.g. login, how often)."""
    fields: dict[str, Any] = {
        "source": {"label": "Kaynak", "required": True,
                   "selector": {"select": {"options": list(sources)}}},
    }
    for source in sources.values():
        for key, item in (source.get("settings") or {}).items():
            fields.setdefault(key, {"label": item.get("name", key), "selector": item["selector"]})
    return {vol.Required("sources"): section(vol.Schema({
        vol.Optional("items"): selector.ObjectSelector(selector.ObjectSelectorConfig(
            fields=fields, multiple=True, label_field="source")),
    }), {"collapsed": True})}


def _immich_schema(
    conf: dict[str, Any], rules: dict[str, dict[str, Any]] | None = None,
    sources: dict[str, dict[str, Any]] | None = None,
) -> vol.Schema:
    users = list((conf.get("users") or {}).keys())
    password = selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
    )
    user_fields: dict[Any, Any] = {
        vol.Optional("users"): selector.ObjectSelector(
            selector.ObjectSelectorConfig(
                fields={
                    "name": {"label": "Ad", "required": True, "selector": {"text": {}}},
                    "key": {"label": "API anahtarı", "selector": {"text": {"type": "password"}}},
                },
                multiple=True,
                label_field="name",
            )
        )
    }
    return vol.Schema(
        {
            vol.Required("general"): section(
                vol.Schema(
                    {
                        vol.Optional("url"): selector.TextSelector(
                            selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                        ),
                        vol.Optional("owner"): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=users, custom_value=True,
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        ),
                    }
                ),
                {"collapsed": True},
            ),
            vol.Required("users"): section(vol.Schema(user_fields), {"collapsed": True}),
            **_rule_sections(rules or {}),
            **_sources_section(sources or {}),
            **({} if "people" in ((rules or {}).get("face", {}).get("settings") or {}) else {
                vol.Required("people"): section(
                    vol.Schema({vol.Optional("people"): selector.ObjectSelector()}),
                    {"collapsed": True},
                )}),
            vol.Optional("sync_now", default=False): selector.BooleanSelector(),
        }
    )


def _immich_form_values(conf: dict[str, Any]) -> dict[str, Any]:
    """Stored immich -> suggested form values (secrets left out: empty keeps them)."""
    return {
        "general": {
            **{k: conf[k] for k in ("url", "owner") if k in conf},
        },
        # the form holds the real secrets (password fields hide them, with a show toggle);
        # only an admin can open it
        "users": {"users": [{"name": u, "key": k} for u, k in (conf.get("users") or {}).items()]},
        "people": {"people": conf.get("people") or {}},
        "sources": {"items": [
            {"source": "partou", "username": (conf.get("partou") or {}).get("username", ""),
             "password": conf["partou"].get("password", ""),
             "every": _duration((conf.get("partou") or {}).get("every", 86400)),
             **({"overrides_source": conf["partou"]["overrides_source"]}
                if conf["partou"].get("overrides_source") is not None else {})}
        ] if conf.get("partou") else []},
    }


def _immich_from_form(
    old: dict[str, Any], user_input: dict[str, Any], rule_values: dict[str, dict[str, Any]] | None = None,
    rules: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Form -> stored immich (validated); None when the address is empty (Immich off)."""
    general = user_input.get("general") or {}
    url = (general.get("url") or "").strip()
    if not url:
        return None
    stored = old.get("users") or {}
    users: dict[str, str] = {}
    for item in (user_input.get("users") or {}).get("users") or []:
        name = str((item or {}).get("name") or "").strip()
        if not name:
            continue
        key = str(item.get("key") or "").strip()
        if not key or key == MASK:
            key = stored.get(name, "")
        if not key:
            raise vol.Invalid(f"{name}: API anahtarı gerekli")
        users[name] = key
    if not users:
        raise vol.Invalid("en az bir kullanıcı gerekli")
    conf: dict[str, Any] = {
        "url": url,
        "users": users,
        "people": (user_input.get("people") or {}).get("people") or {},
    }
    if "people" in ((rules or {}).get("face", {}).get("settings") or {}):
        # the people list is a setting of the recognition rule (rows: name, album, min, max)
        conf["people"] = _people_from_rule((rule_values or {}).get("face") or {})[0]
    owner = general.get("owner")
    if owner and owner in users:
        conf["owner"] = owner
    conf["trips"] = dict(old.get("trips") or {})
    settings_of = lambda rid: (rules or {}).get(rid, {}).get("settings", {})  # noqa: E731
    if "distance_km" in settings_of("trip"):  # the trip rule's settings are `trips:`
        conf["trips"] = _trips_from_rule(old, (rule_values or {}).get("trip") or {})
    if "video_ml_url" in settings_of("face"):  # the recognition settings include `videos:`
        videos = _videos_from_rules(old, rule_values or {})
        if videos is None:
            conf.pop("videos", None)
        else:
            conf["videos"] = videos
    partou_in = next(
        (i for i in ((user_input.get("sources") or {}).get("items") or []) if (i or {}).get("source") == "partou"),
        None,
    )
    if partou_in is None and "sources" not in user_input:  # no sources section (rules file broken): keep it
        if old.get("partou"):
            conf["partou"] = old["partou"]
        IMMICH_SCHEMA(copy.deepcopy(conf))
        return conf
    partou_in = partou_in or {}
    username = (partou_in.get("username") or "").strip()
    if username:
        old_partou = old.get("partou") or {}
        partou = {
            k: v for k, v in old_partou.items() if k not in ("username", "password", "after", "every", "overrides_source")
        }
        partou["username"] = username
        password = partou_in.get("password") or ""
        partou["password"] = (
            old_partou.get("password", "") if password in ("", MASK) else password
        ) or ""
        if not partou["password"]:
            raise vol.Invalid("partou_password")
        partou["every"] = max(300, _seconds(partou_in.get("every"), 86400))
        if partou_in.get("overrides_source") is not None:
            partou["overrides_source"] = bool(partou_in["overrides_source"])
        conf["partou"] = partou
    IMMICH_SCHEMA(copy.deepcopy(conf))  # raises vol.Invalid
    return conf



def _budget_thuis_section() -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional("username"): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
            ),
            vol.Optional("mail_password"): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional("new_login", default=False): selector.BooleanSelector(),
            vol.Optional(
                "scan_interval", default=_duration(DEFAULT_BT_INTERVAL)
            ): _duration_selector(),
        }
    )


def _bt_status(hass) -> str:
    """The Budget Thuis state for the form: tamam / giriş yapılıyor / hata (reason)."""
    from .budget_thuis import async_get_manager  # noqa: PLC0415

    manager = async_get_manager(hass)
    if manager is None:
        return "kapalı"
    return f"{manager.status} ({manager.error})" if manager.error else manager.status


class GungorsOptionsFlow(OptionsFlow):
    """Configure: a menu Ev konfigürasyonu / Services; Services is a menu Immich / Budget Thuis.

    Ev konfigürasyonu holds the fields of the default classes. Immich is one form with a closed section per part. A new
    Budget Thuis login (first time, another e-mail, a new mailbox password or "new login")
    mails a link; with the mailbox password the form saves at once and gungors reads that
    mail and logs in in the background (the sensors' status shows it), otherwise it asks
    for the link on the next page. Each form saves the whole options on submit.
    """

    def _options(self) -> dict[str, Any]:
        return copy.deepcopy(dict(self.config_entry.options))

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["fields", "services", "tv"]
        )

    # --- fields

    async def async_step_fields(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The values of the house-wide fields and of the fixed classes' fields
        (defaults.py, option `fields`): one section each."""
        from .defaults import class_forms  # noqa: PLC0415

        options = self._options()
        forms = class_forms(async_get_defaults(self.hass))
        mixins = {name: m["fields"] for name, m in forms["mixins"].items()}
        shown = {i["name"] for items in [*forms["fixed"].values(), *mixins.values()] for i in items}
        groups = {"": [i for i in forms["house"] if i["name"] not in shown], **forms["fixed"], **mixins}
        if user_input is not None:
            fields: dict[str, dict[str, Any]] = {}
            for group, items in groups.items():
                given = user_input.get(group or "house") or {}
                values = {f["name"]: given[f["name"]] for f in items if f["name"] in given}
                if values:
                    fields[group] = values
            options["fields"] = fields
            return self.async_create_entry(data=options)
        saved = options.get("fields") or {}
        schema: dict[Any, Any] = {}
        for group, items in groups.items():
            if not items:
                continue
            inner: dict[Any, Any] = {}
            for item in items:
                default = (saved.get(group) or {}).get(item["name"], item["default"])
                key = vol.Optional(item["name"], default=default) if default is not None else (
                    vol.Optional(item["name"]))
                inner[key] = selector.selector(item["selector"])
            schema[vol.Required(group or "house")] = section(vol.Schema(inner), {"collapsed": False})
        return self.async_show_form(step_id="fields", data_schema=vol.Schema(schema))

    # --- TV

    async def async_step_tv(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """YouTube profiles of the TV wrapper: a list in the order of YouTube's "Who's watching?"
        screen (first row = the first profile), each with the HA person who is that profile; one
        row can be the default, used when the caller is not known."""
        options = self._options()
        saved = (options.get("tv") or {}).get("youtube") or {}
        if user_input is not None:
            rows = [
                {"name": r["name"], "person": r.get("person") or None, "default": bool(r.get("default"))}
                for r in user_input.get("profiles") or []
                if r.get("name")
            ]
            if sum(1 for r in rows if r["default"]) > 1:
                return self._tv_form(rows, {"base": "one_default"})
            options["tv"] = {**(options.get("tv") or {}), "youtube": {"profiles": rows}}
            return self.async_create_entry(data=options)
        return self._tv_form(saved.get("profiles") or [], {})

    def _tv_form(self, rows: list[dict[str, Any]], errors: dict[str, str]) -> ConfigFlowResult:
        schema = vol.Schema(
            {
                vol.Optional("profiles", description={"suggested_value": rows}): selector.ObjectSelector(
                    selector.ObjectSelectorConfig(
                        multiple=True,
                        label_field="name",
                        description_field="person",
                        fields={
                            "name": selector.ObjectSelectorField(
                                label="Profil adı", required=True, selector={"text": {}}
                            ),
                            "person": selector.ObjectSelectorField(
                                label="HA kişisi", required=False, selector={"entity": {"domain": "person"}}
                            ),
                            "default": selector.ObjectSelectorField(
                                label="Varsayılan", required=False, selector={"boolean": {}}
                            ),
                        },
                    )
                )
            }
        )
        return self.async_show_form(step_id="tv", data_schema=schema, errors=errors)

    async def async_step_services(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="services", menu_options=["immich", "budget_thuis"]
        )

    # --- rule settings (the rules of gungors/immich_rules.yaml, immich_ui.py)

    async def _rules(self) -> dict[str, dict[str, Any]]:
        from .immich_ui import load_rules  # noqa: PLC0415

        return await self.hass.async_add_executor_job(load_rules, self.hass)

    async def _sources(self) -> dict[str, dict[str, Any]]:
        from .immich_ui import load_sources  # noqa: PLC0415

        try:
            found = await self.hass.async_add_executor_job(load_sources, self.hass)
        except ValueError:  # the rules error is already shown
            found = {}
        return found or PARTOU_FALLBACK  # no `sources:` in the file: the form keeps Partou

    # --- services

    def _sync_after_save(self) -> None:
        """Start the Immich run a moment after the save, once the new options are applied."""

        @callback
        def start(_now: Any) -> None:
            manager = async_get_manager(self.hass)
            if manager is not None:
                manager.async_sync()

        async_call_later(self.hass, 3, start)

    def _save_rule_settings(
        self, options: dict[str, Any], rules: dict[str, dict[str, Any]], user_input: dict[str, Any]
    ) -> None:
        """The rule sections of the Immich form -> `immich_rules`; an `on_save` box runs once."""
        for rule_id, values in _rule_inputs(rules, user_input).items():
            for key, item in rules[rule_id]["settings"].items():
                if item.get("on_save") == "detect_faces" and values.get(key):
                    values[key] = False  # a one-time action, not a stored setting
                    self._sync_after_save()  # the whole Sync: Immich detection + recognition + video scan
            options.setdefault("immich_rules", {})[rule_id] = values

    async def async_step_immich(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = self._options()
        immich = options.get("immich") or {}
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        try:
            rules = await self._rules()
        except ValueError as err:  # a broken rules file must not lock the Immich form
            rules = {}
            placeholders["error"] = str(err)
        sources = await self._sources()
        if user_input is not None:
            try:
                conf = _immich_from_form(immich, user_input, _rule_inputs(rules, user_input), rules)
            except vol.Invalid as err:
                errors["base"] = "invalid"
                placeholders["error"] = str(err.msg)
            else:
                if conf is None:
                    options.pop("immich", None)
                else:
                    options["immich"] = conf
                self._save_rule_settings(options, rules, user_input)
                if user_input.get("sync_now") and conf is not None:
                    self._sync_after_save()
                return self.async_create_entry(data=options)
        values = _immich_form_values(immich)
        for row in values["sources"]["items"]:  # a setting not saved yet shows the YAML default
            for key, item in (sources.get(row["source"], {}).get("settings") or {}).items():
                if key not in row and "default" in item:
                    row[key] = item["default"]
        old_videos = _video_values_from_conf(immich.get("videos") or {}, immich.get("people"))
        old_videos["trip"] = _trip_values_from_conf(immich.get("trips") or {})
        for rule_id, rule in rules.items():
            stored = options.get("immich_rules") or {}
            legacy: dict[str, Any] = {}  # a renamed or merged rule keeps the settings saved before
            for old_id in LEGACY_RULE_IDS.get(rule_id, ()):
                legacy.update(stored.get(old_id) or {})
            saved = {**old_videos.get(rule_id, {}), **legacy, **(stored.get(rule_id) or {})}
            found = {k: saved[k] for k in rule.get("settings") or {} if k in saved}
            default_share = (rule.get("album") or {}).get("share")
            if "items" in (rule.get("settings") or {}) and "items" not in found:
                # settings saved before the daily list: they are the Partou item, as they were
                default = (rule.get("run") or {}).get("monthly") or {}
                found["items"] = [
                    {**i, "share": i.get("share", default_share or [])}
                    for i in daily_items(saved, {"source": default.get("source", "partou"),
                                                 "prefix": default.get("prefix", "kaan"),
                                                 "overrides_album": default.get("overrides_album", False)})
                ]
            if default_share is not None and found.get("people"):  # rows without `share` start from the YAML list
                found["people"] = [{**row, "share": row.get("share", default_share)} for row in found["people"]]
            if found:
                values[f"rule_{rule_id}"] = found
        return self.async_show_form(
            step_id="immich",
            data_schema=self.add_suggested_values_to_schema(
                _immich_schema(immich, rules, sources),
                user_input if user_input is not None else values,
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_budget_thuis(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        from .budget_thuis import BudgetThuisApi, BudgetThuisError  # noqa: PLC0415

        options = self._options()
        old_bt = options.get("budget_thuis") or {}
        errors: dict[str, str] = {}
        placeholders = {
            "error": "",
            "budget_thuis": _bt_status(self.hass),
        }
        if user_input is not None:
            email = (user_input.get("username") or "").strip()
            interval = max(300, _seconds(user_input.get("scan_interval"), DEFAULT_BT_INTERVAL))
            typed = (user_input.get("mail_password") or "").strip()
            # the form holds the stored password (hidden): only a different one is new
            new_password = (
                typed if typed not in ("", MASK, old_bt.get("mail_password")) else ""
            )
            if not email:
                options.pop("budget_thuis", None)
                return self.async_create_entry(data=options)
            password = new_password or (
                old_bt.get("mail_password") if email == old_bt.get("username") else ""
            )
            login = {"username": email, "scan_interval": interval}
            if password:
                login["mail_password"] = password
            if not (
                user_input.get("new_login")
                or new_password
                or not old_bt.get("login_at")
                or email != old_bt.get("username")
            ):
                options["budget_thuis"] = {**old_bt, **login}
                return self.async_create_entry(data=options)
            self._pending = options
            self._bt_login = login
            self._bt_state: dict[str, Any] = {}
            if password:  # gungors logs in by mail in the background: the form closes now
                options["budget_thuis"] = {**login, "login_at": time.time()}
                return self.async_create_entry(data=options)
            api = BudgetThuisApi(async_get_clientsession(self.hass))
            try:
                self._bt_state["verifier"] = await api.request_link(email)
            except BudgetThuisError as err:
                _LOGGER.warning("Budget Thuis login: %s", err)
                errors["base"] = "budget_thuis"
                placeholders["error"] = str(err)
            else:
                return await self.async_step_budget_thuis_link()
        suggested = {
            **{k: old_bt[k] for k in ("username", "mail_password") if k in old_bt},
            **(
                {"scan_interval": _duration(old_bt["scan_interval"])}
                if "scan_interval" in old_bt
                else {}
            ),
        }
        if user_input is not None:
            suggested = dict(user_input)
        return self.async_show_form(
            step_id="budget_thuis",
            data_schema=self.add_suggested_values_to_schema(_budget_thuis_section(), suggested),
            errors=errors,
            description_placeholders=placeholders,
        )

    def _bt_save(self, tokens: dict[str, Any]) -> ConfigFlowResult | None:
        if not tokens.get("refresh_token"):
            return None
        options = self._pending
        options["budget_thuis"] = {
            **self._bt_login,
            "refresh_token": tokens["refresh_token"],
            "login_at": time.time(),
        }
        return self.async_create_entry(data=options)

    async def async_step_budget_thuis_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Paste the link from the mail (copied, not clicked)."""
        from .budget_thuis import BudgetThuisApi, BudgetThuisError  # noqa: PLC0415

        errors: dict[str, str] = {}
        placeholders = {"error": "", "email": self._bt_login["username"]}
        if user_input is not None and (user_input.get("link") or "").strip():
            api = BudgetThuisApi(async_get_clientsession(self.hass))
            try:
                tokens = await api.login_with_link(user_input["link"], self._bt_state["verifier"])
            except BudgetThuisError as err:
                _LOGGER.warning("Budget Thuis login: %s", err)
                errors["base"] = "budget_thuis"
                placeholders["error"] = str(err)
            else:
                result = self._bt_save(tokens)
                if result is not None:
                    return result
                errors["base"] = "budget_thuis"
                placeholders["error"] = "no refresh token"
        return self.async_show_form(
            step_id="budget_thuis_link",
            data_schema=vol.Schema({vol.Optional("link"): selector.TextSelector()}),
            errors=errors,
            description_placeholders=placeholders,
        )


__all__ = ["GungorsConfigFlow", "GungorsOptionsFlow"]
