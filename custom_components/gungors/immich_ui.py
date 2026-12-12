"""The Immich photo browser (Foto dashboard, `gungors-immich-card`): read-only.

A rule has lists of photos and videos the card steps through (prev/next) and action buttons
that differ per rule. The card is the same for every rule. This stage only reads: the buttons
do nothing yet. Rules are defined in YAML (`gungors/immich_rules.yaml` in the HA config folder, from
ha-configs): per rule its name, which photos it lists (an Immich `tag`, an `album`, or `trips`: one
list per trip album) and its buttons.

Websocket: `gungors/immich_rules` (rules, their lists and buttons), `gungors/immich_count` (`rule`: photos listed), `gungors/immich_items`
(`rule`, `list`: asset ids, newest first), `gungors/immich_asset` (`id`: type, date, name, link).
Media: `/api/gungors/immich/<id>/thumbnail|video`, fetched with the card's signed path.
"""
from __future__ import annotations

from collections.abc import Iterable
import os
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.util.yaml import load_yaml

from .const import DOMAIN
from .immich import ImmichError, ImmichManager, async_get_manager

MAX_ITEMS = 2000
DATA_UI = "immich_ui"
RULES_FILE = "gungors/immich_rules.yaml"  # in the HA config folder (ha-configs gungors/immich_rules.yaml)

ACTION_SCHEMA = vol.Schema({
    vol.Required("id"): cv.slug,
    vol.Required("name"): cv.string,
    vol.Optional("icon", default="mdi:gesture-tap"): cv.icon,
    vol.Optional("style", default="plain"): vol.In(("primary", "success", "danger", "plain")),
})
RULES_SCHEMA = vol.Schema({
    vol.Required("rules"): {
        cv.slug: vol.Schema({
            vol.Required("name"): cv.string,
            vol.Optional("description"): cv.string,  # shown under the name on the rule's tile
            vol.Optional("icon", default="mdi:image-multiple"): cv.icon,
            # which photos the rule lists: those with an Immich tag, those of an album, or one list
            # per gungors trip album
            vol.Required("photos"): vol.All(
                vol.Schema({
                    vol.Exclusive("tag", "src"): cv.string,
                    vol.Exclusive("album", "src"): cv.string,
                    vol.Exclusive("trips", "src"): True,
                }),
                vol.Length(min=1),
            ),
            vol.Required("actions"): [ACTION_SCHEMA],
        })
    }
})


def load_rules(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """The rules of `gungors/immich_rules.yaml` (blocking: run in the executor)."""
    path = hass.config.path(RULES_FILE)
    if not os.path.exists(path):
        raise ValueError(f"{RULES_FILE} yok")
    try:
        return RULES_SCHEMA(load_yaml(path) or {})["rules"]
    except (vol.Invalid, HomeAssistantError) as err:
        raise ValueError(f"{RULES_FILE}: {err}") from err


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


async def list_items(
    manager: ImmichManager, rule: dict[str, Any], rule_id: str, list_id: str
) -> list[str]:
    """Asset ids of a list, newest first."""
    if list_id not in {item["id"] for item in rule_lists(manager, rule, rule_id)}:
        raise ValueError(f"unknown list {list_id} of rule {rule_id}")
    photos = rule["photos"]
    if "tag" in photos:  # every user's photos with the tag
        assets: list[dict[str, Any]] = []
        for api in manager._apis.values():
            tags = [t["id"] for t in await api.request("GET", "/tags")
                    if photos["tag"] in (t.get("value"), t.get("name"))]
            if tags:
                assets += await api.search({"tagIds": tags})
        return _newest(assets)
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
        return {
            "id": asset_id,
            "type": "video" if info.get("type") == "VIDEO" else "image",
            "date": info.get("localDateTime") or info.get("fileCreatedAt"),
            "name": info.get("originalFileName"),
            "user": user,
            "link": f"{manager.config['url'].rstrip('/')}/photos/{asset_id}",
        }
    raise ImmichError(str(last))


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
        {"id": rid, "name": r["name"], "description": r.get("description", ""), "icon": r["icon"], "actions": r["actions"],
         "lists": rule_lists(manager, r, rid)}
        for rid, r in rules.items()
    ]})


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
        items = await list_items(manager, rules[msg["rule"]], msg["rule"], msg["list"])
    except (ValueError, ImmichError) as err:
        connection.send_error(msg["id"], "failed", str(err))
        return
    connection.send_result(msg["id"], {"items": items})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_count", vol.Required("rule"): str,
})
@websocket_api.async_response
async def ws_count(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """How many photos and videos a rule lists (all its lists together)."""
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        rules = await hass.async_add_executor_job(load_rules, hass)
        if msg["rule"] not in rules:
            raise ValueError(f"unknown rule {msg['rule']}")
        rule = rules[msg["rule"]]
        total = 0
        for item in rule_lists(manager, rule, msg["rule"]):
            total += len(await list_items(manager, rule, msg["rule"], item["id"]))
    except (ValueError, ImmichError) as err:
        connection.send_error(msg["id"], "failed", str(err))
        return
    connection.send_result(msg["id"], {"count": total})


@websocket_api.websocket_command({
    vol.Required("type"): "gungors/immich_asset", vol.Required("id"): str,
})
@websocket_api.async_response
async def ws_asset(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    if (manager := _manager(hass, connection, msg)) is None:
        return
    try:
        connection.send_result(msg["id"], await asset_info(manager, msg["id"]))
    except ImmichError as err:
        connection.send_error(msg["id"], "failed", str(err))


class ImmichMediaView(HomeAssistantView):
    """Immich thumbnails and video streams through HA (the Immich keys stay in gungors)."""

    url = "/api/gungors/immich/{asset_id}/{kind}"
    name = "api:gungors:immich"
    requires_auth = True

    async def get(self, request: web.Request, asset_id: str, kind: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        manager = async_get_manager(hass)
        if manager is None or kind not in ("thumbnail", "video"):
            return web.Response(status=404)
        if not asset_id.replace("-", "").isalnum():
            return web.Response(status=400)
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
    for command in (ws_rules, ws_items, ws_count, ws_asset):
        websocket_api.async_register_command(hass, command)
    hass.http.register_view(ImmichMediaView())
