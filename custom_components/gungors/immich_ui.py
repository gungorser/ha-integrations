"""Immich rules: the Foto dashboard (`gungors-immich-card`) and the rules' own checks.

A rule (YAML `gungors/immich_rules.yaml` in the HA config folder, from ha-configs) has the photos it
lists (an Immich `tag`, an `album`, or `trips`: one list per trip album) that the card steps through
(prev/next), an explanation, buttons whose `action` swaps tags or trashes the shown photo, and
optionally a `run`: a check applied to every new image (each gungors Immich run, so after an upload
and on the sync button) that tags it. The card is the same for every rule.

Websocket: `gungors/immich_rules` (rules, their lists and buttons), `gungors/immich_sources` (sources), `gungors/immich_count` (`rule`: photos listed, and out of how many), `gungors/immich_action`
(`rule`, `button`, `asset`: a button pressed on a photo), `gungors/immich_items`
(`rule`, `list`: asset ids, newest first), `gungors/immich_asset` (`asset`: type, date, name, link).
`gungors/immich_strip` (`asset`: seconds of the strip frames of a video, made on first use).
Media: `/api/gungors/immich/<id>/thumbnail|video|frame<i>`, fetched with the card's signed path.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable
import json
import os
import shutil
import tempfile
import time
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml

from .const import DOMAIN
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .immich import MONTHS, ImmichError, ImmichManager, async_get_manager, daily_items, person_band
from .video_faces import MlApi, MlError, extract_frame, ffmpeg_command, frame_times, parse_duration

MAX_ITEMS = 2000
STRIP_FRAMES = 8        # frames of a video's strip (recognition page)
STRIP_KEEP = 300        # strips kept on disk (the oldest go)
STRIP_MAX_MB = 500      # larger videos get no strip
DATA_UI = "immich_ui"
RULES_FILE = "gungors/immich_rules.yaml"  # in the HA config folder (ha-configs gungors/immich_rules.yaml)

TAG = vol.All(cv.string, vol.Match(r"^[^/].*[^/]$"))
BUTTON_SCHEMA = vol.Schema({
    vol.Required("id"): cv.slug,
    vol.Required("text"): cv.string,
    vol.Optional("icon", default="mdi:gesture-tap"): cv.icon,
    vol.Optional("style", default="plain"): vol.In(("primary", "success", "danger", "plain")),
    vol.Optional("confirm"): cv.string,  # asked before the action runs
    vol.Optional("needs_people", default=False): bool,  # disabled until a person is picked
    # what the button does to the shown photo: swap tags and/or move it to the Immich trash
    vol.Optional("action"): vol.All(
        vol.Schema({
            vol.Optional("remove_tag"): vol.Any(TAG, [TAG]),
            vol.Optional("add_tag"): vol.Any(TAG, [TAG]),
            # the people picked on the page: the photo goes into each one's album (config `people`)
            # `{tag_prefix: P}`: each picked person also gets the tag `P<name, lowercase>`
            vol.Optional("assign_people"): vol.Any(True, vol.Schema({
                vol.Required("tag_prefix"): cv.string,
                # obsolete (ignored): nobody picked is no tag at all
                vol.Optional("none"): TAG,
            })),
            # True: the Immich trash; or the slug of a rule setting whose value is `trash` or `delete`
            vol.Optional("trash"): vol.Any(True, cv.slug),
        }),
        vol.Length(min=1),
    ),
})
PHOTOS = vol.All(
    vol.Schema({
        vol.Exclusive("tag", "src"): TAG,
        vol.Exclusive("album", "src"): cv.string,
        vol.Exclusive("trips", "src"): True,
        vol.Exclusive("queue", "src"): True,  # the rule's computed queue (kept in memory, see run_recognition)
    }),
    vol.Length(min=1),
)
# the rule's page on the Foto tab; every key not written falls back to `defaults: dashboard:` of the file
DASHBOARD_SCHEMA = vol.Schema({
    vol.Optional("title"): cv.string,        # heading of the page (default: the rule's name)
    vol.Optional("explanation", default=""): cv.string,  # between the photo and the buttons
    # which photos the page lists: those with an Immich tag, those of an album, or one list per
    # gungors trip album
    vol.Required("photos"): PHOTOS,
    # progress "(listed / of)": `of` = tags whose photos together are the whole (e.g. ok + manual)
    vol.Optional("progress"): vol.Any(None, vol.Schema({vol.Required("of"): [TAG]})),
    # the delete icon at the top right of every page (default of `defaults: dashboard:`); null = none.
    # Where it goes (trash or for good) is the rule's `delete_mode` setting (default trash)
    vol.Optional("delete"): vol.Any(None, vol.Schema({vol.Optional("confirm", default="Silinsin mi?"): cv.string})),
    vol.Optional("buttons", default=list): [BUTTON_SCHEMA],
    # the page asks which of the configured people are in the photo (chips, several allowed); the
    # picked names go with the button press (`assign_people`)
    vol.Optional("people", default=False): bool,
    # video scrubber of the page: `bar` (the player's position bar) or `strip` (a row of frames
    # below the video, tap to jump; the sound controls are left out)
    vol.Optional("scrubber", default="bar"): vol.In(("bar", "strip")),
})
RULE_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Optional("description", default=""): cv.string,  # under the name on the rule's tile
    vol.Optional("icon", default="mdi:image-multiple"): cv.icon,
    # the album class: a rule that writes this makes its albums (the person albums of `face`, a
    # trip album of `trip`, the monthly albums of `monthly`) and shares them with the Immich users
    # in `share` (by name, first name or e-mail name; the owner is always a member; add only).
    # No `album`: the rule makes no album
    vol.Optional("album"): vol.Schema({vol.Optional("share", default=list): [cv.string],
                                         vol.Optional("overrides_album", default=False): cv.boolean}),
    # `dashboard: null`: no page and no tile on the Foto tab (settings and `run` only); left out:
    # the page of `defaults: dashboard:`
    vol.Optional("dashboard"): vol.Any(None, DASHBOARD_SCHEMA),
    # settings of the rule, asked in Configure > Services > Immich (one section per rule; HA field
    # schema like the class fields: name, description, default, selector); saved under the entry's
    # `immich_rules`
    vol.Optional("settings", default={}): {cv.slug: vol.Schema({
        vol.Required("name"): cv.string,
        vol.Optional("description", default=""): cv.string,
        vol.Optional("default"): object,
        vol.Required("selector"): dict,
        # a boolean ticked on save runs this once (and is stored unticked): `detect_faces` starts
        # Immich's face detection for the assets it has not looked at yet
        vol.Optional("on_save"): vol.In(("detect_faces",)),
    })},
    # the rule itself, applied to every new image (Immich workflow) and on the sync button:
    # an image without a tag of `found` or `missing` is checked and gets one of them
    vol.Optional("run"): vol.Any(
        vol.Schema({
            vol.Required("check"): vol.In(("face",)),  # a face was found (Immich's face detection)
            vol.Required("found"): TAG,
            vol.Required("missing"): TAG,
            # `missing` images the user kept (button): never checked again
            vol.Optional("kept"): TAG,
            # also decide videos, from gungors' own multi-frame scan record (video_faces.py; Immich
            # only sees one preview frame): a scanned video with a face -> `found`, none -> `missing`
            vol.Optional("videos", default=False): bool,
        }),
        # the check with no tag for a face Immich found (its own data shows that): an image with none
        # gets `missing` (waits for the user); the user's answers `answered` (a list of tags, e.g. ok
        # and nok) are final and never checked again; a `missing` one Immich knows a face of now loses it
        vol.Schema({
            vol.Required("check"): vol.In(("face",)),
            vol.Required("missing"): TAG,
            vol.Required("answered"): [TAG],
            vol.Optional("videos", default=False): bool,
        }),
        # monthly albums of a source: the photos tagged `source/<source>` go into `<prefix>_<source>_<month>_<year>`
        # by capture time (add only, no tag written)
        vol.Schema({
            vol.Required("monthly"): vol.Schema({
                vol.Optional("prefix", default="kaan"): cv.slug,   # the rule's settings `prefix`/`source` win
                vol.Optional("source", default="partou"): cv.slug,
                vol.Optional("overrides_album", default=False): cv.boolean,   # monthly albums take back removals
            }),
        }),
        # recognition: the page's queue is computed (kept in memory): scanned videos inside a person's
        # score band (min <= score < max) and, with `faceless`, items without a face. An item with a
        # person tag or `none` is answered
        vol.Schema({
            vol.Required("recognize"): vol.Schema({
                # one queue for faceless items too: an image Immich found no face in and a scanned
                # video without one wait on the page; the user picks people (none = no face)
                vol.Optional("faceless", default=False): bool,
                # obsolete answer tag ("no face"): ignored
                vol.Optional("none"): TAG,
                # the page is a session: names are tagged at once, Save adds this tag to the photos
                # looked at; a photo with it never comes back to the page
                vol.Required("committed"): TAG,
                # tag of every person found by the score (scan) or picked on the page: `<prefix><name>`
                vol.Required("person_tag"): cv.string,
                # sources whose photos never join the queue (`source/<id>` tag, e.g. partou)
                vol.Optional("exclude", default=dict): vol.Schema({vol.Optional("sources", default=list): [cv.string]}),
            }),
        }),
    ),
})
SETTING_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Optional("description", default=""): cv.string,
    vol.Optional("default"): object,
    vol.Required("selector"): dict,
})
# A source brings photos and videos INTO Immich from outside (a web service), before the rules run.
# Its settings are asked in Configure > Services > Immich (one section per source) and stored under
# the entry's `immich` option, key = the source id (`partou`).
SOURCE_SCHEMA = vol.Schema({
    vol.Required("name"): cv.string,
    vol.Optional("description", default=""): cv.string,
    vol.Optional("icon", default="mdi:cloud-download"): cv.icon,
    vol.Optional("settings", default={}): {cv.slug: SETTING_SCHEMA},
})
RULES_SCHEMA = vol.Schema({
    vol.Optional("defaults", default=dict): dict,   # the common base every rule derives from
    vol.Required("rules"): {cv.slug: dict},
    vol.Optional("sources", default=dict): {cv.slug: dict},
})


def _fill(value: Any, rule_id: str, name: str) -> Any:
    """`{rule}` and `{name}` in the strings of a default."""
    if isinstance(value, str):
        return value.replace("{rule}", rule_id).replace("{name}", name)
    if isinstance(value, dict):
        return {k: _fill(v, rule_id, name) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, rule_id, name) for v in value]
    return value


def _derive(base: dict[str, Any], rule_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    """A rule on top of the file's `defaults`: its keys win, a dashboard key by key, settings by
    setting; `dashboard: null` keeps no page."""
    name = str(raw.get("name", rule_id))
    rule = {**{k: v for k, v in base.items() if k not in ("dashboard", "settings")}, **raw}
    rule["settings"] = {**(base.get("settings") or {}), **(raw.get("settings") or {})}
    if "dashboard" in raw and raw["dashboard"] is None:
        rule["dashboard"] = None
    else:
        dashboard = {**(base.get("dashboard") or {}), **(raw.get("dashboard") or {})}
        rule["dashboard"] = _fill(dashboard, rule_id, name) if dashboard else None
    return rule


def load_rules(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """The rules of `gungors/immich_rules.yaml` (blocking: run in the executor): every rule derived
    from `defaults:`, validated, and its dashboard keys also flat (`title`, `photos`, `buttons`,
    `explanation`, `progress`; `ui` False without a dashboard)."""
    path = hass.config.path(RULES_FILE)
    if not os.path.exists(path):
        raise ValueError(f"{RULES_FILE} yok")
    try:
        loaded = RULES_SCHEMA(load_yaml(path) or {})
        rules: dict[str, dict[str, Any]] = {}
        for rule_id, raw in loaded["rules"].items():
            rule = RULE_SCHEMA(_derive(loaded["defaults"], rule_id, raw or {}))
            dashboard = rule["dashboard"]
            rule["ui"] = dashboard is not None
            flat = dashboard or {"photos": {}, "buttons": [], "explanation": "", "people": False, "scrubber": "bar"}
            rule.update(
                photos=flat["photos"], buttons=flat["buttons"], explanation=flat["explanation"],
                title=flat.get("title", rule["name"]), people=bool(flat.get("people")), scrubber=flat.get("scrubber", "bar"),
                delete=flat.get("delete"),
            )
            if flat.get("progress"):
                rule["progress"] = flat["progress"]
            rules[rule_id] = rule
        return rules
    except (vol.Invalid, HomeAssistantError) as err:
        raise ValueError(f"{RULES_FILE}: {err}") from err


def load_sources(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """The `sources:` of `gungors/immich_rules.yaml` (blocking: run in the executor)."""
    path = hass.config.path(RULES_FILE)
    if not os.path.exists(path):
        raise ValueError(f"{RULES_FILE} yok")
    try:
        loaded = RULES_SCHEMA(load_yaml(path) or {})
        return {sid: SOURCE_SCHEMA(raw or {}) for sid, raw in loaded["sources"].items()}
    except (vol.Invalid, HomeAssistantError) as err:
        raise ValueError(f"{RULES_FILE}: {err}") from err


REFRESH_WAIT = 10  # seconds the recognition page waits for a refresh of its queue
REFRESH_EVERY = 30  # seconds before the queue is made again


def person_tag(prefix: str, person: str) -> str:
    """`<prefix><name>`: the name in lowercase, spaces as `_`."""
    return prefix + "_".join(person.strip().lower().split())


def _as_list(value: Any) -> list[str]:
    return [] if value is None else [value] if isinstance(value, str) else list(value)


def rule_lists(manager: ImmichManager, rule: dict[str, Any], rule_id: str) -> list[dict[str, str]]:
    """The lists of a rule: one, or with `trips` one per stored trip (newest first)."""
    if "trips" in rule["photos"]:
        trips = [t for t in manager._state.get("trips", []) if t.get("album")]
        trips.sort(key=lambda t: t.get("start") or "", reverse=True)
        return [
            {"id": t["album"], "name": f"{t['name']} · {(t.get('start') or '')[:7]}"} for t in trips
        ]
    return [{"id": rule_id, "name": rule["name"]}]


def _newest(assets: Iterable[dict[str, Any]]) -> list[str]:
    seen: dict[str, str] = {}
    for a in assets:
        seen.setdefault(a["id"], a.get("fileCreatedAt") or "")
    return sorted(seen, key=lambda i: seen[i], reverse=True)[:MAX_ITEMS]


async def tagged(manager: ImmichManager, tag: str) -> list[dict[str, Any]]:
    """Every user's own assets with the tag (none when nobody has made the tag yet)."""
    await manager._ensure_users()
    assets: list[dict[str, Any]] = []
    for user, api in manager._apis.items():
        ids = [t["id"] for t in await api.request("GET", "/tags") if t.get("value") == tag]
        if ids:
            assets += manager._own(user, await api.search({"tagIds": ids}))
    return assets


async def list_items(
    manager: ImmichManager, rule: dict[str, Any], rule_id: str, list_id: str
) -> list[str]:
    """Asset ids of a list, newest first."""
    if list_id not in {item["id"] for item in rule_lists(manager, rule, rule_id)}:
        raise ValueError(f"unknown list {list_id} of rule {rule_id}")
    photos = rule["photos"]
    if "tag" in photos:
        return _newest(await tagged(manager, photos["tag"]))
    if "queue" in photos:
        return _newest({"id": i, "fileCreatedAt": c} for i, c in manager._queues.get(rule_id, {}).items())
    owner = manager._apis[manager.owner]
    album_id = list_id
    if "album" in photos:
        album_id = next(
            (a["id"] for a in await owner.albums(name=photos["album"])
             if a.get("albumName") == photos["album"]), None)
        if album_id is None:
            return []
    album = await owner.request("GET", f"/albums/{album_id}")
    return _newest(album.get("assets") or [])


async def asset_info(manager: ImmichManager, asset_id: str) -> dict[str, Any]:
    """Type, capture time and name of an asset (the owner's key first, then the others')."""
    last: Exception | None = None
    for user, api in sorted(manager._apis.items(), key=lambda kv: kv[0] != manager.owner):
        try:
            info = await api.request("GET", f"/assets/{asset_id}")
        except ImmichError as err:
            last = err
            continue
        await manager._ensure_users()
        owner_name = next((u for u, uid in manager._user_ids.items() if uid == info.get("ownerId")), None)
        source_id = next((v[7:] for t in info.get("tags") or [] if (v := t.get("value") or "").startswith("source/")), None)
        source_name = None
        if source_id:
            try:
                source_name = (await manager.hass.async_add_executor_job(load_sources, manager.hass))[source_id]["name"]
            except (ValueError, KeyError):
                source_name = source_id.replace("_", " ").title()
        return {
            "id": asset_id,
            "owner_name": owner_name,  # the gungors user (Immich account) that owns the asset
            "source": source_name,  # a `source/<id>` tag wins over the owner (the card shows this first)
            "type": "video" if info.get("type") == "VIDEO" else "image",
            "date": info.get("localDateTime") or info.get("fileCreatedAt"),
            "name": info.get("originalFileName"),
            "duration": parse_duration(info.get("duration")),
            "user": user,
            "owner": info.get("ownerId"),
            "tags": [t.get("value") or "" for t in info.get("tags") or []],
            "link": f"{manager.config['url'].rstrip('/')}/photos/{asset_id}",
        }
    raise ImmichError(str(last))


def _strip_dir(hass: HomeAssistant) -> str:
    return hass.config.path(".storage/gungors_strips")


def _strip_times(hass: HomeAssistant, asset_id: str) -> list[float] | None:
    try:
        with open(os.path.join(_strip_dir(hass), f"{asset_id}.json")) as handle:
            return json.load(handle)["times"]
    except (OSError, ValueError, KeyError):
        return None


def _strip_save(hass: HomeAssistant, asset_id: str, times: list[float], frames: list[bytes]) -> None:
    folder = _strip_dir(hass)
    os.makedirs(folder, exist_ok=True)
    for i, data in enumerate(frames):
        with open(os.path.join(folder, f"{asset_id}-{i}.jpg"), "wb") as handle:
            handle.write(data)
    with open(os.path.join(folder, f"{asset_id}.json"), "w") as handle:
        json.dump({"times": times}, handle)
    metas = sorted(
        (f for f in os.listdir(folder) if f.endswith(".json")),
        key=lambda f: os.path.getmtime(os.path.join(folder, f)), reverse=True,
    )
    for old in metas[STRIP_KEEP:]:
        base = old[:-5]
        for f in os.listdir(folder):
            if f == old or (f.startswith(base + "-") and f.endswith(".jpg")):
                os.remove(os.path.join(folder, f))


async def build_strip(manager: ImmichManager, asset_id: str) -> list[float]:
    """Frame times of the video's strip; the frames are made on the first call (ffmpeg on the
    downloaded original) and kept on disk. Frame i: `/api/gungors/immich/<id>/frame<i>`."""
    hass = manager.hass
    if (times := await hass.async_add_executor_job(_strip_times, hass, asset_id)) is not None:
        return times
    locks = hass.data.setdefault(DOMAIN, {}).setdefault("immich_strip_locks", {})
    async with locks.setdefault(asset_id, asyncio.Lock()):
        if (times := await hass.async_add_executor_job(_strip_times, hass, asset_id)) is not None:
            return times
        info = await asset_info(manager, asset_id)
        if info["type"] != "video":
            return []
        times = frame_times(info["duration"], 0.5, STRIP_FRAMES)
        folder = await hass.async_add_executor_job(tempfile.mkdtemp, None, "gungors-strip-")
        try:
            path = os.path.join(folder, "video")
            if not await manager._apis[info["user"]].download(
                asset_id, path, STRIP_MAX_MB * 1024 * 1024, hass
            ):
                return []
            command = ffmpeg_command()
            frames: list[bytes] = []
            kept: list[float] = []
            for at in times:
                frame = await extract_frame(command, path, at)
                if frame:
                    frames.append(frame)
                    kept.append(at)
        except MlError as err:
            raise ImmichError(str(err)) from err
        finally:
            await hass.async_add_executor_job(shutil.rmtree, folder, True)
        if frames:
            await hass.async_add_executor_job(_strip_save, hass, asset_id, kept, frames)
        return kept


def _manager(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> ImmichManager | None:
    manager = async_get_manager(hass)
    if manager is None:
        connection.send_error(msg["id"], "not_configured", "Immich ayarlı değil")
    return manager


@websocket_api.websocket_command({vol.Required("type"): "gungors/immich_rules"})
@websocket_api.async_response
async def ws_rules(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        rules = await hass.async_add_executor_job(load_rules, hass)
    except ValueError as err:
        connection.send_error(msg["id"], "bad_rules", str(err))
        return
    connection.send_result(msg["id"], {"rules": [
        {"id": rid, "name": r["name"], "description": r["description"], "icon": r["icon"],
         "title": r.get("title", r["name"]), "explanation": r["explanation"],
         "buttons": [{**{k: v for k, v in b.items() if k != "action"}, "ready": "action" in b}
                     for b in r["buttons"]],
         "lists": rule_lists(manager, r, rid),
         "people": list(manager.config["people"]) if r.get("people") else [],
         "scrubber": r["scrubber"], "delete": r.get("delete"), "commit": commit_config(r) is not None}
        for rid, r in rules.items() if r["ui"]
    ]})


@websocket_api.websocket_command({vol.Required("type"): "gungors/immich_sources"})
@websocket_api.async_response
async def ws_sources(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """The sources (Partou, ...): name, icon, whether it is set up, and its last run."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        sources = await hass.async_add_executor_job(load_sources, hass)
    except ValueError as err:
        connection.send_error(msg["id"], "bad_rules", str(err))
        return
    connection.send_result(msg["id"], {"sources": [
        {"id": sid, "name": src["name"], "description": src["description"], "icon": src["icon"],
         "enabled": bool(manager.config.get(sid)), "last": manager.summary.get(sid)}
        for sid, src in sources.items()
    ]})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_face_check",
    vol.Optional("count", default=10): vol.All(int, vol.Range(min=1, max=40)),
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("user"): str,  # sample this user's library instead of the page's queue
    vol.Optional("min_score", default=0.7): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=0.99)),
})
@websocket_api.async_response
async def ws_face_check(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """Sanity check of the face page: for some images of its queue, what Immich knows (faces, people,
    unassigned faces, upload time) next to what the machine-learning server finds in the preview.
    Read only; no keys or secrets in the answer."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        rules = await hass.async_add_executor_job(load_rules, hass)
        rule = rules["face"]
        list_id = rule_lists(manager, rule, "face")[0]["id"]
        ids = await list_items(manager, rule, "face", list_id)
        if msg.get("user"):
            ids = sorted(manager._index.get(msg["user"], {}))
        ml_url = (manager.config.get("videos") or {}).get("ml_url")
        ml = MlApi(async_get_clientsession(hass), ml_url, min_score=msg["min_score"]) if ml_url else None
        owner = manager._apis[manager.owner]
        out: list[dict[str, Any]] = []
        for aid in ids[msg["offset"]:]:
            if len(out) >= msg["count"]:
                break
            info = None
            api = owner
            for api in sorted(manager._apis.values(), key=lambda a: a is not owner):
                try:
                    info = await api.request("GET", f"/assets/{aid}")
                    break
                except ImmichError:
                    continue
            if info is None or info.get("type") == "VIDEO":
                continue
            row: dict[str, Any] = {
                "id": aid,
                "uploaded": info.get("createdAt"),
                "taken": info.get("fileCreatedAt"),
                "tags": [t.get("value") for t in info.get("tags") or []],
                "faces": len(await api.faces(aid)),
                "people": len(info.get("people") or []),
                "unassigned": len(info.get("unassignedFaces") or []),
                "size": [info.get("exifInfo", {}).get("exifImageWidth"), info.get("exifInfo", {}).get("exifImageHeight")],
            }
            if ml is not None:
                try:
                    found = await ml.faces(await api.thumbnail(aid))
                    row["ml_faces"] = len(found)
                    row["ml_widest"] = round(max((f["box"][2] - f["box"][0] for f in found), default=0), 2)
                except (MlError, ImmichError) as err:
                    row["ml_error"] = str(err)
            out.append(row)
        queue = None
        try:
            queue = [q for q in await owner.request("GET", "/queues") if q.get("name") == "faceDetection"]
        except ImmichError:
            pass
        connection.send_result(msg["id"], {"queue_total": len(ids), "face_queue": queue, "assets": out})
    except Exception as err:  # noqa: BLE001 - the answer names the reason
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_items",
    vol.Required("rule"): str,
    vol.Required("list"): str,
})
@websocket_api.async_response
async def ws_items(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        rules = await hass.async_add_executor_job(load_rules, hass)
        if msg["rule"] not in rules:
            raise ValueError(f"unknown rule {msg['rule']}")
        if not rules[msg["rule"]]["ui"]:
            raise ValueError(f"rule {msg['rule']} has no page")
        items = await list_items(manager, rules[msg["rule"]], msg["rule"], msg["list"])
    except Exception as err:  # noqa: BLE001 - the card shows the reason instead of "Unknown error"
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    result: dict[str, Any] = {"items": items}
    if commit_config(rules[msg["rule"]]) is not None:  # where the unfinished session stopped
        position = (manager._state.get("face_sessions") or {}).get(msg["rule"], {}).get("position")
        result["position"] = position if position in items else None
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "gungors/immich_refresh"})
@websocket_api.async_response
async def ws_refresh(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """The recognition page was opened: make the face queue again, as the common run does with
    `faces_only` (nothing else). Not within 30 s of the last one; a run going on is waited for (it makes the
    queue too); after REFRESH_WAIT s the page shows the queue it has (`refreshed` false)."""
    if (manager := _manager(hass, connection, msg)) is None:
        return

    async def refresh() -> None:
        while manager._running:
            await asyncio.sleep(0.5)
        if time.monotonic() - manager._faces_at >= REFRESH_EVERY:
            await manager.async_run(faces_only=True)

    task = hass.async_create_background_task(refresh(), "gungors immich face refresh")
    try:
        await asyncio.wait_for(asyncio.shield(task), REFRESH_WAIT)
    except asyncio.TimeoutError:
        connection.send_result(msg["id"], {"refreshed": False})
        return
    connection.send_result(msg["id"], {"refreshed": True})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_count", vol.Required("rule"): str,
})
@websocket_api.async_response
async def ws_count(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """How many photos a rule lists and, when the rule has `progress`, out of how many."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        rules = await hass.async_add_executor_job(load_rules, hass)
        if msg["rule"] not in rules:
            raise ValueError(f"unknown rule {msg['rule']}")
        if not rules[msg["rule"]]["ui"]:
            raise ValueError(f"rule {msg['rule']} has no page")
        rule = rules[msg["rule"]]
        count = 0
        for item in rule_lists(manager, rule, msg["rule"]):
            count += len(await list_items(manager, rule, msg["rule"], item["id"]))
        total = None
        if "progress" in rule:
            total = len({a["id"] for tag in rule["progress"]["of"] for a in await tagged(manager, tag)})
    except Exception as err:  # noqa: BLE001 - the card shows the reason instead of "Unknown error"
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    computing = "queue" in rule["photos"] and msg["rule"] not in manager._queues  # first run not done yet
    connection.send_result(msg["id"], {"count": count, "total": total, "computing": computing})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_action",
    vol.Required("rule"): str,
    vol.Required("button"): str,
    vol.Required("asset"): str,
    vol.Optional("people", default=list): [str],
})
@websocket_api.async_response
async def ws_action(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """A rule button pressed on a photo: its `action` (tags swapped, trash)."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        rules = await hass.async_add_executor_job(load_rules, hass)
        rule = rules.get(msg["rule"])
        if msg["button"] == "_delete" and (rule or {}).get("delete") is not None:
            button = {"id": "_delete", "action": {"trash": "delete_mode"}}
        else:
            button = next((b for b in (rule or {}).get("buttons", []) if b["id"] == msg["button"]), None)
        if button is None or "action" not in button:
            raise ValueError(f"button {msg['button']} of rule {msg['rule']} does nothing yet")
        await apply_action(manager, button["action"], msg["asset"], rule, msg["rule"], msg["people"])
    except Exception as err:  # noqa: BLE001 - the card shows the reason instead of "Unknown error"
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    connection.send_result(msg["id"], {"ok": True})


async def apply_action(
    manager: ImmichManager, action: dict[str, Any], asset_id: str, rule: dict[str, Any] | None = None,
    rule_id: str | None = None, people: list[str] | None = None,
) -> None:
    """Run a button's action with the key of the asset's owner (a partner's key is read-only)."""
    await manager._ensure_users()
    info = await asset_info(manager, asset_id)
    user = next((u for u, uid in manager._user_ids.items() if uid == info["owner"]), None)
    if user is None:
        raise ValueError("the photo's owner has no key in gungors")
    api = manager._apis[user]
    for tag in _as_list(action.get("remove_tag")):
        tag_id = (await api.tag_ids([tag]))[tag]
        await api.untag_assets(tag_id, [asset_id])
    for tag in _as_list(action.get("add_tag")):
        tag_id = (await api.tag_ids([tag]))[tag]
        await api.tag_assets(tag_id, [asset_id])
    if action.get("assign_people"):
        for person in people or []:
            album_name = manager.config["people"].get(person)
            if album_name is None:
                raise ValueError(f"unknown person {person}")
            if isinstance(action["assign_people"], dict):
                tag = person_tag(action["assign_people"]["tag_prefix"], person)
                await api.tag_assets((await api.tag_ids([tag]))[tag], [asset_id])
            if (share := await manager.album_share("face", person)) is None:  # the rule makes no album
                continue
            album_id = await manager._album(f"person:{person}", album_name, manager.owner, share)
            await manager._add(album_id, user, {asset_id}, override=await manager.album_overrides("face"))
    if action.get("trash"):
        mode = "trash"
        if action["trash"] is not True:  # a rule setting decides: trash | delete
            slug = action["trash"]
            saved = {}
            if entries := manager.hass.config_entries.async_entries(DOMAIN):
                saved = ((entries[0].options.get("immich_rules") or {}).get(rule_id) or {})
            default = ((rule or {}).get("settings", {}).get(slug) or {}).get("default", "trash")
            mode = saved.get(slug, default)
        # trash: restorable for 30 days; delete: gone for good
        await api.trash([asset_id], force=mode == "delete")
    for queue in manager._queues.values():  # answered: off the page at once
        queue.pop(asset_id, None)
    if action.get("trash"):
        for session in (manager._state.get("face_sessions") or {}).values():
            if asset_id in session.get("visited", []):
                session["visited"].remove(asset_id)


def commit_config(rule: dict[str, Any]) -> dict[str, Any] | None:
    """The `recognize` config of a rule whose page is a session (names tagged at once, Save commits)."""
    run = rule.get("run") or {}
    recognize = run.get("recognize") if isinstance(run, dict) else None
    return recognize if recognize and recognize.get("committed") else None


def picked_people(manager: ImmichManager, run: dict[str, Any], tags: list[str]) -> list[str]:
    """The configured people whose name tag is on the photo."""
    return [p for p in manager.config["people"] if person_tag(run["person_tag"], p) in tags]


def _session(manager: ImmichManager, rule_id: str) -> dict[str, Any]:
    """The unfinished session of a rule page: where it stopped and the photos looked at since the last Save."""
    return manager._state.setdefault("face_sessions", {}).setdefault(rule_id, {"position": None, "visited": []})


def _save_state(manager: ImmichManager) -> None:
    manager._store.async_delay_save(lambda: manager._state, 2)


async def _owner_api(manager: ImmichManager, asset_id: str) -> tuple[Any, dict[str, Any]]:
    """The API of the photo's owner (a partner's key is read-only) and the photo's info."""
    await manager._ensure_users()
    info = await asset_info(manager, asset_id)
    user = next((u for u, uid in manager._user_ids.items() if uid == info["owner"]), None)
    if user is None:
        raise ValueError("the photo's owner has no key in gungors")
    return manager._apis[user], info


async def set_person(manager: ImmichManager, run: dict[str, Any], rule_id: str, asset_id: str, person: str, on: bool) -> None:
    """The person's tag on one photo (`on`) or off it. Only this photo's link to this tag changes."""
    if person not in manager.config["people"]:
        raise ValueError(f"unknown person {person}")
    api, _ = await _owner_api(manager, asset_id)
    tag = person_tag(run["person_tag"], person)
    tag_id = (await api.tag_ids([tag]))[tag]
    if on:
        await api.tag_assets(tag_id, [asset_id])
    else:
        await api.untag_assets(tag_id, [asset_id])
    if asset_id not in (session := _session(manager, rule_id))["visited"]:
        session["visited"].append(asset_id)
        _save_state(manager)


async def _commit_rule(hass: HomeAssistant, manager: ImmichManager, rule_id: str) -> dict[str, Any]:
    rule = (await hass.async_add_executor_job(load_rules, hass)).get(rule_id)
    if rule is None or (run := commit_config(rule)) is None:
        raise ValueError(f"rule {rule_id} has no session")
    return run


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_person",
    vol.Required("rule"): str,
    vol.Required("asset"): str,
    vol.Required("person"): str,
    vol.Required("on"): bool,
})
@websocket_api.async_response
async def ws_person(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """A name button of the session page: the person's tag goes on the photo (`on`) or off it at once.
    Only this one photo's link to this one tag is touched; no tag is ever deleted."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        await set_person(manager, await _commit_rule(hass, manager, msg["rule"]), msg["rule"], msg["asset"], msg["person"], msg["on"])
    except Exception as err:  # noqa: BLE001 - the card shows the reason instead of "Unknown error"
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_visit", vol.Required("rule"): str, vol.Required("asset"): str,
})
@websocket_api.async_response
async def ws_visit(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """The page shows this photo: it is where the session stands now and part of what Save commits."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        await _commit_rule(hass, manager, msg["rule"])
        session = _session(manager, msg["rule"])
        session["position"] = msg["asset"]
        if msg["asset"] not in session["visited"]:
            session["visited"].append(msg["asset"])
        _save_state(manager)
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    connection.send_result(msg["id"], {"visited": len(session["visited"])})


async def commit_session(manager: ImmichManager, run: dict[str, Any], rule_id: str) -> dict[str, int]:
    """Save: every photo looked at in the session goes into the album of each person tagged on it and
    gets the `committed` tag (added in bulk, last: a photo whose album step failed stays open). A failed
    photo stays in the session; the answer says how many were written."""
    session = _session(manager, rule_id)
    todo = list(session["visited"])
    ready: dict[str, list[str]] = {}   # owner user -> photos whose albums are done
    failed = 0
    for aid in todo:
        try:
            api, info = await _owner_api(manager, aid)
            user = next(u for u, a in manager._apis.items() if a is api)
            for person in picked_people(manager, run, info["tags"]):
                if (share := await manager.album_share("face", person)) is None:  # the rule makes no album
                    break
                album_id = await manager._album(f"person:{person}", manager.config["people"][person], manager.owner, share)
                await manager._add(album_id, user, {aid}, override=await manager.album_overrides("face"))
            ready.setdefault(user, []).append(aid)
        except Exception:  # noqa: BLE001 - counted, the photo stays in the session
            failed += 1
    written: set[str] = set()
    for user, ids in ready.items():
        api = manager._apis[user]
        try:
            await api.tag_assets((await api.tag_ids([run["committed"]]))[run["committed"]], ids)
            written |= set(ids)
        except Exception:  # noqa: BLE001
            failed += len(ids)
    session["visited"] = [a for a in session["visited"] if a not in written]
    for queue in manager._queues.values():
        for aid in written:
            queue.pop(aid, None)
    await manager._store.async_save(manager._state)
    return {"written": len(written), "failed": failed, "total": len(todo)}


@websocket_api.websocket_command({vol.Required("type"): "gungors/immich_commit", vol.Required("rule"): str})
@websocket_api.async_response
async def ws_commit(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        result = await commit_session(manager, await _commit_rule(hass, manager, msg["rule"]), msg["rule"])
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "gungors/immich_cancel", vol.Required("rule"): str})
@websocket_api.async_response
async def ws_cancel(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """Cancel: the session is forgotten (position and looked-at list). Tags stay as they are and
    nothing is committed; the photos are asked again."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        await _commit_rule(hass, manager, msg["rule"])
        manager._state.setdefault("face_sessions", {})[msg["rule"]] = {"position": None, "visited": []}
        await manager._store.async_save(manager._state)
    except Exception as err:  # noqa: BLE001
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    connection.send_result(msg["id"], {"ok": True})


FACE_CHECKS = 8  # simultaneous "has a face" requests to Immich


async def has_face(api: Any, asset_id: str) -> bool:
    """A face in the image by Immich: a detected face, or (when the face list is empty) a person or
    an unassigned face on the asset itself."""
    if await api.faces(asset_id):
        return True
    info = await api.request("GET", f"/assets/{asset_id}")
    return bool(info.get("people") or info.get("unassignedFaces"))


async def run_monthly(manager: ImmichManager, run: dict[str, Any], rule_id: str = "daily") -> dict[str, Any]:
    """The `daily` rule: for every item (source, prefix, share) the photos and videos of the source
    (tag `source/<source>`, the owner's) go into monthly albums `<prefix>_<source>_<month>_<year>` by
    capture time. Add only. Settings: the rule's saved `items`, else the YAML default."""
    result: dict[str, Any] = {}
    for item in daily_items(manager.saved_settings(rule_id), run):
        source = str(item["source"]).strip()
        prefix = str(item.get("prefix") or run["prefix"]).strip()
        share = await manager.album_share(rule_id, names=item.get("share") if item.get("share") is not None else None)
        if share is None:  # no `album` in the rule: no album
            result[source] = {"albümler": 0, "yeni": 0}
            continue
        api = manager._apis[manager.owner]
        tag = (await api.tag_ids([f"source/{source}"]))[f"source/{source}"]
        months: dict[str, set[str]] = {}
        for asset in manager._own(manager.owner, await api.search({"tagIds": [tag]})):
            if asset.get("isTrashed") or not (taken := dt_util.parse_datetime(asset.get("fileCreatedAt") or "")):
                continue
            taken = dt_util.as_local(taken)
            name = f"{prefix}_{source}_{MONTHS[taken.month - 1]}_{taken.year}"
            months.setdefault(name, set()).add(asset["id"])
        added = 0
        for name, ids in sorted(months.items()):
            album_id = await manager._album(f"partou:{name}" if source == "partou" else f"monthly:{name}",
                                            name, manager.owner, share)
            added += await manager._add(album_id, manager.owner, ids, override=item["overrides_album"])
        result[source] = {"albümler": len(months), "yeni": added}
    return result


async def run_rules(
    manager: ImmichManager, only: str | None = None, scope: dict[str, tuple[str, dict[str, Any]]] | None = None
) -> dict[str, Any]:
    """The `run` of every rule over every image that has none of its result tags yet. Called by each
    gungors Immich run: after an upload (Immich workflow: `scope` = the new assets, id -> (user, info))
    and on the sync button (no scope: the whole library). Only the recognize rules take a scope; the
    others wait for the full run."""
    if not manager.writing:
        return {}
    try:
        rules = await manager.hass.async_add_executor_job(load_rules, manager.hass)
    except ValueError as err:
        return {"hata": str(err)}
    summary: dict[str, Any] = {}
    await manager._ensure_users()
    for rule_id, rule in rules.items():
        run = rule.get("run")
        if run is None or (only is not None and only not in run):
            continue
        if "recognize" not in run and scope is not None:
            continue  # no scope for this kind of rule: it waits for the full run (Sync, HA start)
        if "monthly" in run:
            summary[rule_id] = await run_monthly(manager, run["monthly"], rule_id)
            continue
        if "recognize" in run:
            if run["recognize"].get("faceless") and await manager._apis[manager.owner].face_queue_busy():
                summary[rule_id] = "yüz kuyruğu dolu, sonra"
                continue
            # a queue that was never built (the full run was busy) is built from the whole library
            only_scope = scope if rule_id in manager._queues else None
            summary[rule_id] = await run_recognition(manager, run["recognize"], rule_id, only_scope)
            continue
        if "answered" in run:
            if await manager._apis[manager.owner].face_queue_busy():
                summary[rule_id] = "yüz kuyruğu dolu, sonra"
                continue
            summary[rule_id] = await run_face_tags(manager, run)
            continue
        # faces of a new image are only known once Immich's detection queue is empty
        if await manager._apis[manager.owner].face_queue_busy():
            summary[rule_id] = "yüz kuyruğu dolu, sonra"
            continue
        counts: Counter = Counter()
        for user, api in manager._apis.items():
            tags = await api.tag_ids([run["found"], run["missing"], *([run["kept"]] if run.get("kept") else [])])
            done: dict[str, str] = {}
            for name, tag in tags.items():
                for a in manager._own(user, await api.search({"tagIds": [tag]})):
                    done[a["id"]] = name
            found: list[str] = []
            missing: list[str] = []
            # an image tagged `missing` is looked at again: Immich may know its faces by now
            recheck = [aid for aid, name in done.items() if name == run["missing"]]
            for asset in manager._own(user, await api.search({"type": "IMAGE"})):
                if asset.get("isTrashed") or asset.get("visibility", "timeline") != "timeline":
                    continue
                if asset["id"] in done and asset["id"] not in recheck:
                    continue
                (found if await has_face(api, asset["id"]) else missing).append(asset["id"])
            if run["videos"]:
                scans = manager._state.get("videos") or {}
                for asset in manager._own(user, await api.search({"type": "VIDEO"})):
                    if asset.get("isTrashed") or asset.get("visibility", "timeline") != "timeline":
                        continue
                    record = scans.get(asset["id"])
                    if not record or "faces" not in record:
                        continue  # not scanned yet (or too big / failed): left alone
                    if asset["id"] in done and asset["id"] not in recheck:
                        continue
                    (found if record["faces"] else missing).append(asset["id"])
            again = [aid for aid in missing if aid in done]  # still `missing`: nothing to write
            missing = [aid for aid in missing if aid not in done]
            moved = [aid for aid in found if aid in done]    # `missing` before, a face now
            if moved:
                await api.untag_assets(tags[run["missing"]], moved)
                counts["yeniden bulundu"] += len(moved)
            await api.tag_assets(tags[run["found"]], found)
            await api.tag_assets(tags[run["missing"]], missing)
            counts[run["found"]] += len(found) - len(moved)
            counts[run["missing"]] += len(missing)
            counts["hala yok"] += len(again)
        summary[rule_id] = {k: v for k, v in counts.items() if v}
    return summary


async def run_face_tags(manager: ImmichManager, run: dict[str, Any]) -> dict[str, int]:
    """`run: {check: face, missing, answered}`: an image (or scanned video) without a face gets
    `missing`; with one it gets nothing (Immich's own data shows it) and loses `missing`. Answered
    ones (`answered` tags) are left alone."""
    counts: Counter = Counter()
    scans = manager._state.get("videos") or {}
    for user, api in manager._apis.items():
        tags = await api.tag_ids([run["missing"], *run["answered"]])
        missing = {a["id"] for a in manager._own(user, await api.search({"tagIds": [tags[run["missing"]]]}))}
        answered: set[str] = set()
        for tag in run["answered"]:
            answered |= {a["id"] for a in manager._own(user, await api.search({"tagIds": [tags[tag]]}))}
        gain: list[str] = []
        lose: list[str] = []
        for asset in manager._own(user, await api.search({})):
            aid = asset["id"]
            if asset.get("isTrashed") or asset.get("visibility", "timeline") != "timeline" or aid in answered:
                continue
            if asset.get("type") == "VIDEO":
                record = scans.get(aid)
                if not run["videos"] or not record or "faces" not in record:
                    continue  # not scanned yet (or too big / failed): left alone
                found = bool(record["faces"])
            else:
                found = await has_face(api, aid)
            if found and aid in missing:
                lose.append(aid)
            elif not found and aid not in missing:
                gain.append(aid)
        if lose:
            await api.untag_assets(tags[run["missing"]], lose)
        if gain:
            await api.tag_assets(tags[run["missing"]], gain)
        counts["manual"] += len(gain) + len(missing) - len(lose)
        counts["yeniden bulundu"] += len(lose)
    return {k: v for k, v in counts.items() if v}


async def run_recognition(
    manager: ImmichManager, run: dict[str, Any], rule_id: str = "face",
    scope: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> dict[str, int]:
    """The recognition page's queue (kept in `manager._queues[rule_id]`): built from Immich's own face
    data and our video scan, never from name tags: scanned videos inside a person's score band and,
    with `faceless`, also images Immich found no face in and scanned videos without one. Only the
    `committed` tag takes a photo off the queue (the user's Save); name tags (picked on the page, or
    written for a video the scan is sure about) do not. Tags are only ever added here.
    `scope` (id -> (user, info)): only these assets are judged, and the queue keeps its other entries; the
    queue of the whole library (no scope) is the same judgement over every asset."""
    counts: Counter = Counter()
    scans = manager._state.get("videos") or {}
    queue: dict[str, str] = {}
    timing: dict[str, float] = {}
    manager.face_timing = timing

    def in_scope(aid: str) -> bool:
        return scope is None or aid in scope

    for user, api in manager._apis.items():
        people = list(manager.config["people"])
        person_tags = [person_tag(run["person_tag"], p) for p in people]
        tags = await api.tag_ids([run["committed"], *person_tags])

        def found_ids(found: list[dict[str, Any]]) -> set[str]:
            return {a["id"] for a in manager._own(user, found) if not a.get("isTrashed")}

        async def with_tag(name: str) -> list[dict[str, Any]]:
            return manager._own(user, await api.search({"tagIds": [tags[name]]}))

        want: set[str] = set()
        answered = {a["id"] for a in await with_tag(run["committed"])}
        skipped: set[str] = set()
        for source in run["exclude"]["sources"]:  # photos of these sources never join the queue
            existing = {t["value"]: t["id"] for t in await api.request("GET", "/tags")}
            if (tag_id := existing.get(f"source/{source}")):
                skipped |= found_ids(await api.search({"tagIds": [tag_id]}))
        answered |= skipped  # not asked, not scanned for faces, no person tag
        sure: dict[str, set[str]] = {}
        videos = found_ids(await api.search({"type": "VIDEO"}))  # not trashed or deleted since the scan
        if scope is None and videos:  # Immich is the truth: the scan record of a gone or hidden video goes
            gone = [aid for aid, r in scans.items() if r.get("u") == user and aid not in videos]
            for aid in gone:
                del scans[aid]
            if gone:
                counts["video kaydı silindi"] += len(gone)
        for aid, record in scans.items():
            if record.get("u") != user or "faces" not in record or aid not in videos or not in_scope(aid):
                continue
            if run.get("faceless") and not record["faces"]:
                want.add(aid)
            for person in people:
                score = record.get(person)
                low, high = person_band(manager.config["videos"], person)
                if score is not None and low <= score < high:
                    want.add(aid)
                elif score is not None and score >= high:
                    sure.setdefault(person, set()).add(aid)
        started = time.monotonic()
        if scope is None:
            library = manager._own(user, await api.search({"withPeople": True}))
        else:
            library = manager._own(user, [info for owner, info in scope.values() if owner == user])
        timing["kütüphane araması"] = timing.get("kütüphane araması", 0.0) + time.monotonic() - started
        if run.get("faceless"):
            to_check = []
            for asset in library:
                aid = asset["id"]
                if (asset.get("type") == "VIDEO" or asset.get("isTrashed") or asset.get("visibility", "timeline") != "timeline"
                        or aid in answered or aid in want):
                    continue
                if asset.get("people"):  # Immich already assigned a person: there is a face
                    timing["kişisi atanmış"] = timing.get("kişisi atanmış", 0) + 1
                    continue
                to_check.append(aid)
            started = time.monotonic()
            sem = asyncio.Semaphore(FACE_CHECKS)

            async def check(aid: str) -> tuple[str, bool]:
                async with sem:
                    return aid, await has_face(api, aid)

            want |= {aid for aid, found in await asyncio.gather(*(check(a) for a in to_check)) if not found}
            timing["yüz sorgusu"] = timing.get("yüz sorgusu", 0.0) + time.monotonic() - started
            timing["yüz sorgu sayısı"] = timing.get("yüz sorgu sayısı", 0) + len(to_check)
        for person, ids_ in sure.items():  # a video the scan is sure about: the person's tag
            tag = person_tag(run["person_tag"], person)
            if new_ids := ids_ - skipped - {a["id"] for a in await with_tag(tag)}:
                await api.tag_assets(tags[tag], sorted(new_ids))
            answered |= ids_
        want -= answered
        created = {a["id"]: a.get("fileCreatedAt") or "" for a in library}
        queue.update({aid: created.get(aid, "") for aid in want})
    timing = {k: round(v, 1) if isinstance(v, float) else v for k, v in timing.items()}
    manager.face_timing.update(timing)
    before = manager._queues.get(rule_id, {})
    if scope is not None:  # the judged assets get their new answer, the others keep theirs
        queue = {**{aid: t for aid, t in before.items() if aid not in scope}, **queue}
    manager._queues[rule_id] = queue
    counts["aday"] = len(queue)
    counts["yeni"] = len(queue.keys() - before.keys())
    counts["çıktı"] = len(before.keys() - queue.keys())
    return {k: v for k, v in counts.items() if v}


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_strip", vol.Required("asset"): str,
})
@websocket_api.async_response
async def ws_strip(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """Times (seconds) of a video's strip frames; none = no strip (too big, no frames)."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        times = await build_strip(manager, msg["asset"])
    except Exception as err:  # noqa: BLE001 - the card shows the reason instead of "Unknown error"
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    connection.send_result(msg["id"], {"times": times})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_asset", vol.Required("asset"): str, vol.Optional("rule"): str,
})
@websocket_api.async_response
async def ws_asset(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        info = await asset_info(manager, msg["asset"])
        if "rule" in msg:  # the names already on the photo (a commit rule page shows them picked)
            rule = (await hass.async_add_executor_job(load_rules, hass)).get(msg["rule"])
            if (run := commit_config(rule or {})) is not None:
                info["people"] = picked_people(manager, run, info["tags"])
        connection.send_result(msg["id"], info)
    except ImmichError as err:
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")


class ImmichMediaView(HomeAssistantView):
    """Immich thumbnails and video streams through HA (the Immich keys stay in gungors)."""

    url = "/api/gungors/immich/{asset_id}/{kind}"
    name = "api:gungors:immich"
    requires_auth = True

    async def get(self, request: web.Request, asset_id: str, kind: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        manager = async_get_manager(hass)
        if manager is None:
            return web.Response(status=404)
        if not asset_id.replace("-", "").isalnum():
            return web.Response(status=400)
        if kind.startswith("frame") and kind[5:].isdigit():  # a frame of the strip (build_strip)
            path = os.path.join(_strip_dir(hass), f"{asset_id}-{int(kind[5:])}.jpg")
            if not os.path.exists(path):
                return web.Response(status=404)
            return web.FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})
        if kind not in ("thumbnail", "video"):
            return web.Response(status=404)
        path = f"/assets/{asset_id}/" + ("thumbnail" if kind == "thumbnail" else "video/playback")
        params = {"size": "preview"} if kind == "thumbnail" else None
        headers = {"Range": request.headers["Range"]} if "Range" in request.headers else {}
        owner = manager._apis[manager.owner]
        for api in sorted(manager._apis.values(), key=lambda a: a is not owner):
            async with api.get(path, params=params, headers=headers) as resp:
                if resp.status >= 400:
                    continue
                out = web.StreamResponse(status=resp.status)
                for key in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    if key in resp.headers:
                        out.headers[key] = resp.headers[key]
                out.headers["Cache-Control"] = "private, max-age=3600"
                await out.prepare(request)
                async for chunk in resp.content.iter_chunked(65536):
                    await out.write(chunk)
                return out
        return web.Response(status=404)


@callback
def async_setup_ui(hass: HomeAssistant) -> None:
    """Register the websocket commands and the media view once."""
    data = hass.data.setdefault(DOMAIN, {})
    if data.get(DATA_UI):
        return
    data[DATA_UI] = True
    for command in (ws_rules, ws_sources, ws_face_check, ws_items, ws_refresh, ws_count, ws_action, ws_asset, ws_strip,
                    ws_person, ws_visit, ws_commit, ws_cancel):
        websocket_api.async_register_command(hass, command)
    hass.http.register_view(ImmichMediaView())
