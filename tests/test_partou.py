"""Tests for the Partou step of the Immich run (partou.py, immich.py `_run_partou`)."""
from __future__ import annotations

import asyncio
import datetime
import io
from typing import Any

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.gungors import immich as immich_module
from custom_components.gungors.immich import IMMICH_SCHEMA, MODE_ALBUM, MODE_DRY, ImmichManager
from custom_components.gungors.partou import PartouError, exif_time, file_name, item_day

from .test_immich import HOME, ANTALYA, FakeApi, FakeImmich, album_named, t

KAAN = "child-kaan"


def item(pid: str, day: datetime.date, kind: str = "photo") -> dict[str, Any]:
    midnight = datetime.datetime.combine(day, datetime.time(), dt_util.get_default_time_zone())
    ext = "mp4" if kind == "video" else "jpeg"
    return {
        "id": pid,
        "date": int(midnight.timestamp() * 1000),
        "mediaType": kind,
        "fullSizeUrl": f"https://resource.example/photo/IMG-{pid}.{ext}?Expires=1&Signature=x",
    }


class FakePartou:
    """The portal: one child album, newest first."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.logins = 0
        self.fail: str | None = None
        self.files: dict[str, bytes] = {}

    def api(self, _session, url, username, password):
        assert (url, username, password) == ("https://partou.ouderportaal.nl", "u", "p")
        portal = self

        class Api:
            async def login(self):
                portal.logins += 1
                if portal.fail:
                    raise PartouError(portal.fail)

            async def children(self):
                return [{"id": KAAN, "firstName": "Kaan"}]

            async def album(self, child_id):
                assert child_id == KAAN
                return list(portal.items)

            async def download(self, url):
                return portal.files.get(url, b"not a jpeg")

        return Api()


class UploadApi(FakeApi):
    tagged: dict[str, set[str]] = {}

    async def tag_ids(self, names):
        return {n: n for n in names}

    async def tag_assets(self, tag_id, ids):
        UploadApi.tagged.setdefault(tag_id, set()).update(ids)

    async def search(self, body):
        if "tagIds" in body:
            ids = set().union(*(UploadApi.tagged.get(t, set()) for t in body["tagIds"]))
            return [a for a in self.s.assets.values()
                    if a["id"] in ids and a["ownerId"] == f"id-{self.user}" and not a["isTrashed"]]
        return await super().search(body)

    async def upload(self, data, name, taken):
        self.s.writes += 1
        aid = "im-partou-" + name.removeprefix("IMG-").rsplit(".", 1)[0]
        self.s.asset(aid, self.user, taken, None, uploaded=dt_util.utcnow(), faces=0,
                     _name=name)
        return aid


@pytest.fixture
async def setup(hass: HomeAssistant, monkeypatch):
    hass.config.latitude, hass.config.longitude = HOME
    server, portal = FakeImmich(), FakePartou()
    monkeypatch.setattr(immich_module, "PartouApi", portal.api)
    config = IMMICH_SCHEMA(
        {"url": "http://immich", "users": {"sercan": "k1", "melike": "k2"},
         "owner": "sercan", "people": {"Kaan": "Kaan"}, "trips": {"min_assets": 1},
         "partou": {"username": "u", "password": "p"}}
    )
    manager = ImmichManager(hass, config)
    await manager.async_start()
    manager.async_stop()
    if manager._sync_task:  # the start-up Sync of HA is not part of these tests
        manager._sync_task.cancel()
        await asyncio.gather(manager._sync_task, return_exceptions=True)
    manager._apis = {u: UploadApi(server, u) for u in ("sercan", "melike")}
    return manager, server, portal


async def _pull(manager) -> None:
    """A fetch of the source, then a full run (what the upload webhooks would start)."""
    await manager._fetch(True)
    await manager.async_run(force=True)


async def test_uploads_once_into_monthly_albums_also_in_dry_run(setup) -> None:
    manager, server, portal = setup
    portal.items = [item("b", datetime.date(2026, 11, 19), "video"),
                    item("a", datetime.date(2026, 3, 26))]
    manager.mode = MODE_DRY  # Partou writes in every mode but Kapalı
    await _pull(manager)
    assert manager.summary["partou"].pop("son") and manager.summary["partou"] == {"Kaan": {"toplam": 2, "yeni": 2}}
    assert server.assets["im-partou-b"]["_name"] == "IMG-b.mp4"
    # No EXIF: the portal's day at noon, local time.
    taken = dt_util.parse_datetime(server.assets["im-partou-a"]["fileCreatedAt"])
    assert dt_util.as_local(taken).replace(tzinfo=None) == datetime.datetime(2026, 3, 26, 12)

    portal.items.insert(0, item("c", datetime.date(2026, 11, 20)))
    await _pull(manager)
    assert manager.summary["partou"]["Kaan"]["yeni"] == 1
    assert len([a for a in server.assets if a.startswith("im-")]) == 3
    assert manager.writing is False
    assert UploadApi.tagged["source/partou"] == {"im-partou-a", "im-partou-b", "im-partou-c"}


async def test_monthly_rule_splits_tagged_photos_by_capture_month(setup, monkeypatch) -> None:
    from custom_components.gungors.immich_ui import run_monthly

    manager, server, portal = setup
    portal.items = [item("b", datetime.date(2026, 11, 19), "video"),
                    item("a", datetime.date(2026, 3, 26))]
    manager.mode = MODE_DRY
    await _pull(manager)
    assert not any(a.get("albumName", "").startswith("kaan_partou") for a in server.albums.values())
    monkeypatch.setattr(UploadApi, "search", lambda self, q: _by_tag(server, q), raising=False)
    manager.mode = "Albüm"
    result = await run_monthly(manager, {"prefix": "kaan", "source": "partou"})
    assert result == {"partou": {"albümler": 2, "yeni": 2}}
    assert album_named(server, "kaan_partou_mart_2026")["_assets"] == {"im-partou-a"}
    assert album_named(server, "kaan_partou_kasim_2026")["_assets"] == {"im-partou-b"}
    assert (await run_monthly(manager, {"prefix": "kaan", "source": "partou"}))["partou"]["yeni"] == 0


async def test_monthly_album_takes_back_a_photo_removed_in_immich_only_when_the_item_overrides(setup, monkeypatch) -> None:
    from custom_components.gungors.immich_ui import run_monthly

    manager, server, portal = setup
    portal.items = [item("a", datetime.date(2026, 3, 26))]
    manager.mode = MODE_DRY
    await _pull(manager)
    monkeypatch.setattr(UploadApi, "search", lambda self, q: _by_tag(server, q), raising=False)
    manager.mode = "Albüm"
    await run_monthly(manager, {"prefix": "kaan", "source": "partou"})
    album = album_named(server, "kaan_partou_mart_2026")
    album["_assets"].clear()  # removed by hand in Immich
    await run_monthly(manager, {"prefix": "kaan", "source": "partou"})
    assert album["_assets"] == set()  # remembered: not added again
    await run_monthly(manager, {"prefix": "kaan", "source": "partou", "overrides_album": True})
    assert album["_assets"] == {"im-partou-a"}


def _by_tag(server, query):
    async def go():
        return [a for a in server.assets.values() if a["id"] in UploadApi.tagged.get(query["tagIds"][0], set())]
    return go()


async def test_off_mode_does_nothing(setup) -> None:
    manager, server, portal = setup
    portal.items = [item("a", datetime.date(2026, 3, 26))]
    manager.mode = "Kapalı"
    await _pull(manager)
    assert portal.logins == 0 and server.writes == 0


async def test_uploads_skip_the_person_faceless_and_trip_rules(setup) -> None:
    manager, server, portal = setup
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    manager.mode = MODE_ALBUM
    await _pull(manager)  # first run: faceless looks from now on
    manager._state["since"] = (dt_util.utcnow() - datetime.timedelta(days=2)).isoformat()
    server.asset("a1", "sercan", t(1), ANTALYA, country="Turkey", state="Antalya")
    portal.items = [item("p", datetime.date(2025, 7, 2))]
    await _pull(manager)
    pid = "im-partou-p"
    server.assets[pid]["createdAt"] = (dt_util.utcnow() - datetime.timedelta(days=1, hours=1)).isoformat()
    server.assets[pid]["exifInfo"].update(latitude=HOME[0], longitude=HOME[1])  # daycare GPS
    server.assets[pid]["_people"] = {"pk"}  # Immich found Kaan's face
    server.asset("a2", "sercan", t(5), ANTALYA, country="Turkey", state="Antalya")
    await _pull(manager)
    assert album_named(server, "check_before_delete") is None
    assert pid not in (album_named(server, "Kaan") or {"_assets": set()})["_assets"]
    # The daycare photo (at home, 2 July) does not split the Antalya trip.
    assert album_named(server, "antalya_2025")["_assets"] == {"a1", "a2"}


async def test_pulled_every_interval(setup, freezer) -> None:
    manager, server, portal = setup
    manager.config["partou"]["every"] = 3600
    manager.mode = MODE_DRY
    tz = dt_util.get_default_time_zone()
    freezer.move_to(datetime.datetime(2026, 11, 19, 17, 0, tzinfo=tz))
    await manager._fetch(False)
    assert portal.logins == 1
    freezer.move_to(datetime.datetime(2026, 11, 19, 17, 30, tzinfo=tz))
    await manager._fetch(False)
    assert portal.logins == 1
    await manager._fetch(True)  # gungors.immich_run
    assert portal.logins == 2
    freezer.move_to(datetime.datetime(2026, 11, 19, 18, 45, tzinfo=tz))
    await manager._fetch(False)
    assert portal.logins == 3


async def test_portal_error_does_not_stop_the_run(setup) -> None:
    manager, server, portal = setup
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("k1", "sercan", t(1, 1), HOME, people={"pk"})
    portal.fail = "login: 401"
    manager.mode = MODE_DRY
    await _pull(manager)
    assert manager.status == "tamam"
    assert manager.summary["partou"] == {"hata": "login: 401"}
    assert manager.summary["people"] == {"Kaan": 1}


def test_helpers() -> None:
    tz = dt_util.get_default_time_zone()
    it = item("x", datetime.date(2026, 3, 26))
    assert file_name(it) == "IMG-x.jpeg"
    assert item_day(it, tz) == datetime.datetime(2026, 3, 26, 12, tzinfo=tz)
    assert exif_time(b"no image", tz) is None

    from PIL import Image  # noqa: PLC0415

    buf = io.BytesIO()
    exif = Image.Exif()
    exif[306] = "2026:11:19 11:36:08"
    Image.new("RGB", (4, 4)).save(buf, "JPEG", exif=exif)
    assert exif_time(buf.getvalue(), tz) == datetime.datetime(2026, 11, 19, 11, 36, 8, tzinfo=tz)


async def test_timer_pulls_partou_and_runs_the_daily_rule_only_for_new_items(setup, monkeypatch) -> None:
    manager, server, portal = setup
    calls: list[str | None] = []

    async def fake_rules(mgr, only=None):
        calls.append(only)
        return {"daily": "ok"}

    monkeypatch.setattr("custom_components.gungors.immich_ui.run_rules", fake_rules)
    manager.mode = MODE_ALBUM
    portal.items = [item("a", datetime.date(2026, 3, 26))]
    manager._state["partou"]["_last"] = None
    await manager._async_tick(dt_util.utcnow())
    assert calls == ["monthly"] and manager.summary["daily"] == {"daily": "ok"}
    calls.clear()
    manager._state["partou"]["_last"] = None
    await manager._async_tick(dt_util.utcnow())  # nothing new from the portal: no rules
    assert calls == []


async def test_sync_compares_the_portal_with_immich_and_repairs_the_difference(setup) -> None:
    manager, server, portal = setup
    manager.config["partou"]["overrides_source"] = True
    portal.items = [item("a", datetime.date(2026, 3, 26)), item("b", datetime.date(2026, 3, 27)),
                    item("c", datetime.date(2026, 3, 28)), item("d", datetime.date(2026, 3, 29)),
                    {**item("e", datetime.date(2026, 3, 30)), "fullSizeUrl": None}]
    manager.mode = MODE_DRY
    UploadApi.tagged.clear()
    await _pull(manager)
    first = manager.summary["partou"]["Kaan"]
    assert {k: v for k, v in first.items() if k != "liste"} == {"toplam": 5, "yeni": 4, "adres yok": 1}
    assert len(manager.summary["partou"]["Kaan"]["liste"]) == 1
    uploaded = manager._state["partou"]["assets"]
    # b: deleted for good; c: in the trash; d: its tag is gone (the asset is still there)
    del server.assets[uploaded["b"]]
    server.assets[uploaded["c"]]["isTrashed"] = True
    UploadApi.tagged["source/partou"].discard(uploaded["d"])
    UploadApi.tagged["source/partou"].discard(uploaded["c"])
    old_b = uploaded["b"]
    await _pull(manager)
    kaan = manager.summary["partou"]["Kaan"]
    assert kaan["toplam"] == 5 and kaan["yeni"] == 0
    assert kaan["yeniden yüklendi"] == 1 and kaan["çöpte"] == 1 and kaan["etiket eklendi"] == 1
    assert kaan["adres yok"] == 1
    assert uploaded["b"] in server.assets and uploaded["b"] in UploadApi.tagged["source/partou"]
    assert uploaded["d"] in UploadApi.tagged["source/partou"]
    assert uploaded["c"] not in UploadApi.tagged["source/partou"] and server.assets[uploaded["c"]]["isTrashed"]
    assert len(kaan["liste"]) == 4 and kaan["liste"][0].startswith("2026-03-27 IMG-b.jpeg")
    await _pull(manager)  # nothing left to repair, only what has no address
    assert manager.summary["partou"]["Kaan"].get("yeniden yüklendi") is None
    assert manager.summary["partou"]["Kaan"]["çöpte"] == 1


async def test_pull_repairs_nothing_when_the_daily_item_does_not_override_immich(setup) -> None:
    manager, server, portal = setup
    manager.config["partou"]["overrides_source"] = False
    portal.items = [item("a", datetime.date(2026, 3, 26)), item("b", datetime.date(2026, 3, 27))]
    manager.mode = MODE_DRY
    UploadApi.tagged.clear()
    await _pull(manager)
    uploaded = manager._state["partou"]["assets"]
    del server.assets[uploaded["b"]]
    UploadApi.tagged["source/partou"].discard(uploaded["a"])
    await _pull(manager)
    assert manager.summary["partou"]["Kaan"] == {"toplam": 2, "yeni": 0} and manager.summary["partou"]["son"]
    assert uploaded["b"] not in server.assets and uploaded["a"] not in UploadApi.tagged["source/partou"]


async def test_sync_does_not_fetch_and_the_fetch_report_survives_later_rounds(setup) -> None:
    manager, server, portal = setup
    portal.items = [item("a", datetime.date(2026, 3, 26))]
    manager.mode = MODE_DRY
    await manager.async_run(force=True)  # a full run: no source is fetched
    assert portal.logins == 0
    await manager._fetch(True)
    assert portal.logins == 1 and manager.summary["partou"]["Kaan"]["yeni"] == 1
    saved = manager._state["partou"]["_summary"]
    await manager.async_run(force=True)  # the next full run and a round after an upload keep the report
    await manager.async_run(only_new=True)
    assert manager.summary["partou"] == saved


async def test_fetch_is_refused_while_a_run_or_a_fetch_is_going_on(setup) -> None:
    manager, server, portal = setup
    manager.mode = MODE_DRY
    manager._fetching = True
    await manager._fetch(True)
    manager._fetching = False
    manager._running = True
    await manager._fetch(True)
    manager._running = False
    assert portal.logins == 0
    await manager._fetch(True)
    assert portal.logins == 1
