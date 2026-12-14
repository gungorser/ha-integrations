"""Tests for the Immich album rules (immich.py)."""
from __future__ import annotations

import asyncio

import datetime
from typing import Any

import pytest
import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.gungors.immich import (
    IMMICH_SCHEMA,
    MODE_ALBUM,
    MODE_DRY,
    MODE_TRASH,
    ImmichError,
    ImmichManager,
    Point,
    find_trips,
    place_of,
    slug,
    trip_base_name,
    unique_name,
)

HOME = (51.44, 5.47)  # Eindhoven
ANTALYA = (36.88, 30.70)
VALENCIA = (39.47, -0.38)
UTC = datetime.timezone.utc


def t(day: int, month: int = 7, year: int = 2025, hour: int = 12) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, tzinfo=UTC)


def p(pid: str, when: datetime.datetime, where=None, user="sercan", country=None,
      state=None, city=None, camera=True) -> Point:
    lat, lon = where if where else (None, None)
    return Point(pid, user, when, when.year, lat, lon, country, state, city, camera)


DETAIL = {"turkey": "state", "netherlands": "city"}


# --- pure logic ----------------------------------------------------------------------------------


def test_slug() -> None:
    assert slug("Türkiye") == "turkiye"
    assert slug("İzmir") == "izmir"
    assert slug("Den Haag") == "den_haag"
    assert slug("Muğla") == "mugla"


def test_place_of() -> None:
    assert place_of(p("a", t(1), ANTALYA, country="Turkey", state="Antalya", city="Kemer"),
                    DETAIL, {}) == "antalya"
    assert place_of(p("a", t(1), (52.37, 4.9), country="Netherlands", state="North Holland",
                      city="Amsterdam"), DETAIL, {}) == "amsterdam"
    assert place_of(p("a", t(1), VALENCIA, country="Spain", city="Valencia"), DETAIL, {}) == "ispanya"
    assert place_of(p("a", t(1), VALENCIA, country="Spain"), DETAIL, {"spain": "espana"}) == "espana"
    assert place_of(p("a", t(1), VALENCIA, country="Narnia"), DETAIL, {}) == "narnia"


def test_trip_spans_days_without_photos_and_ends_at_home() -> None:
    points = [
        p("h0", t(30, 6), HOME),
        p("a1", t(1), ANTALYA, country="Turkey", state="Antalya"),
        p("n1", t(5)),  # camera photo without GPS during the trip
        p("s1", t(6), camera=False),  # screenshot without GPS
        p("a2", t(10), ANTALYA, country="Turkey", state="Antalya"),
        p("h1", t(21), HOME),
        p("n2", t(22)),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {})
    assert len(trips) == 1
    trip = trips[0]
    assert trip.closed
    assert trip.assets == {"sercan": {"a1", "n1", "a2"}}
    assert (trip.start, trip.end) == (t(1), t(10))
    assert trip_base_name(trip) == "antalya_2025"


def test_open_trip_and_near_home_is_not_away() -> None:
    near = (51.69, 5.30)  # 's-Hertogenbosch, ~30 km
    trips = find_trips(
        [p("x", t(1), near), p("a", t(2), VALENCIA, country="Spain")], HOME, 50, DETAIL, {}
    )
    assert len(trips) == 1 and not trips[0].closed
    assert trips[0].all_assets() == {"a"}
    assert trip_base_name(trips[0]) == "ispanya_2025"


def test_trips_of_two_users_merge_and_one_staying_home_does_not_end_it() -> None:
    points = [
        p("s1", t(1), ANTALYA, country="Turkey", state="Antalya"),
        p("s2", t(8), ANTALYA, country="Turkey", state="Antalya"),
        p("m0", t(3), HOME, user="melike"),
        p("m1", t(4), ANTALYA, user="melike", country="Turkey", state="Antalya"),
        p("m2", t(9), ANTALYA, user="melike", country="Turkey", state="Antalya"),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {})
    assert len(trips) == 1
    assert trips[0].assets == {"sercan": {"s1", "s2"}, "melike": {"m1", "m2"}}
    assert trips[0].end == t(9)


def test_unique_name() -> None:
    assert unique_name("antalya_2025", set()) == "antalya_2025"
    assert unique_name("antalya_2025", {"antalya_2025"}) == "antalya_2025_2"
    assert unique_name("antalya_2025", {"antalya_2025", "antalya_2025_2"}) == "antalya_2025_3"


# --- manager with a fake Immich ------------------------------------------------------------------


class FakeImmich:
    """In-memory Immich shared by the per-user fake APIs."""

    def __init__(self) -> None:
        self.assets: dict[str, dict[str, Any]] = {}
        self.people: dict[str, list[dict[str, Any]]] = {"sercan": [], "melike": []}
        self.faces: dict[str, int] = {}
        self.albums: dict[str, dict[str, Any]] = {}
        self.trashed: list[str] = []
        self.deleted: list[str] = []
        self.busy = False
        self.queue_states: list[bool | None] = []
        self.workflows: dict[str, dict[str, dict[str, Any]]] = {}
        self.workflow_error: str | None = None
        self.partners = False  # searches also return the other user's assets
        self.writes = 0
        self.tags: dict[str, set[str]] = {}

    def asset(self, aid: str, user: str, taken: datetime.datetime, where=None, *,
              uploaded: datetime.datetime | None = None, kind="IMAGE", faces=1,
              people=(), country=None, state=None, city=None, **extra: Any) -> None:
        exif: dict[str, Any] = {"make": "Apple", "country": country, "state": state, "city": city}
        if where:
            exif["latitude"], exif["longitude"] = where
        self.assets[aid] = {
            "id": aid, "ownerId": f"id-{user}", "type": kind, "isTrashed": False, "isFavorite": False,
            "isArchived": False, "visibility": "timeline",
            "fileCreatedAt": taken.isoformat(), "localDateTime": taken.isoformat(),
            "createdAt": (uploaded or taken).isoformat(), "updatedAt": dt_util.utcnow().isoformat(),
            "exifInfo": exif, "_people": set(people), **extra,
        }
        self.faces[aid] = faces


class FakeApi:
    def __init__(self, server: FakeImmich, user: str) -> None:
        self.s, self.user = server, user

    async def me(self):
        return {"id": f"id-{self.user}"}

    async def search(self, body):
        out = []
        for a in self.s.assets.values():
            if (a["ownerId"] != f"id-{self.user}" and not self.s.partners) or a["isTrashed"]:
                continue
            if "personIds" in body and not set(body["personIds"]) & a["_people"]:
                continue
            if "tagIds" in body and not any(a["id"] in self.s.tags.get(t[2:], ()) for t in body["tagIds"]):
                continue
            if body.get("type") and a["type"] != body["type"]:
                continue
            if body.get("createdAfter") and a["createdAt"] <= body["createdAfter"]:
                continue
            if body.get("updatedAfter") and a["updatedAt"] <= body["updatedAfter"]:
                continue
            out.append(a)
        return out

    async def asset_info(self, asset_id):
        a = self.s.assets.get(asset_id)
        if a is None:
            raise ImmichError("GET /assets: 404")
        names = {p["id"]: p.get("name") for p in self.s.people[self.user]}
        return {**a, "people": [{"id": pid, "name": names.get(pid)} for pid in sorted(a["_people"])],
                "tags": [{"value": t} for t, ids in self.s.tags.items() if asset_id in ids]}

    async def tag_ids(self, names):
        return {n: f"t:{n}" for n in names}

    async def tag_assets(self, tag_id, ids):
        self.s.writes += 1
        self.s.tags.setdefault(tag_id[2:], set()).update(ids)

    async def people(self):
        return self.s.people[self.user]

    async def albums(self, name=None, assetId=None):
        out = []
        for alb in self.s.albums.values():
            if f"id-{self.user}" not in alb["_users"]:
                continue
            if name is not None and alb["albumName"] != name:
                continue
            if assetId is not None and assetId not in alb["_assets"]:
                continue
            alb["albumUsers"] = [{"user": {"id": uid}} for uid in alb["_users"]]
            out.append(alb)
        return out

    async def album(self, album_id):
        alb = self.s.albums.get(album_id)
        if alb is not None:
            alb["albumUsers"] = [{"user": {"id": uid}} for uid in alb["_users"]]
        return alb

    async def create_album(self, name, user_ids):
        self.s.writes += 1
        self.s.album_seq = getattr(self.s, "album_seq", 0) + 1
        aid = f"album{self.s.album_seq}"
        self.s.albums[aid] = {
            "id": aid, "albumName": name, "_assets": set(),
            "_users": [f"id-{self.user}", *user_ids],
        }
        return self.s.albums[aid]

    async def share_album(self, album_id, user_ids):
        self.s.writes += 1
        self.s.albums[album_id]["_users"].extend(user_ids)

    async def rename_album(self, album_id, name):
        self.s.writes += 1
        self.s.albums[album_id]["albumName"] = name

    async def add_to_album(self, album_id, ids):
        self.s.writes += 1
        new = set(ids) - self.s.albums[album_id]["_assets"]
        self.s.albums[album_id]["_assets"].update(ids)
        return set(ids), len(new)

    async def faces(self, asset_id):
        return [{}] * self.s.faces.get(asset_id, 0)

    async def trash(self, ids, force=False):
        self.s.writes += 1
        for i in ids:
            self.s.assets[i]["isTrashed"] = True
        (self.s.deleted if force else self.s.trashed).extend(ids)

    async def face_queue_busy(self):
        return self.s.busy

    async def request(self, method, path, **kwargs):  # the Sync button starts Immich's detection
        self.s.jobs = [*getattr(self.s, "jobs", []), (method, path, kwargs.get("json"))]

    async def queue_counts(self):
        return {"faceDetection": 4, "thumbnailGeneration": 1, "smartSearch": 9}

    async def queues_busy(self, names):
        return self.s.queue_states.pop(0) if self.s.queue_states else self.s.busy

    async def workflows(self):
        if self.s.workflow_error:
            raise ImmichError(self.s.workflow_error)
        return list(self.s.workflows.get(self.user, {}).values())

    async def save_workflow(self, workflow_id, body):
        own = self.s.workflows.setdefault(self.user, {})
        if workflow_id:
            own[workflow_id].update(body)
        else:
            workflow_id = f"wf-{self.user}-{len(own)}"
            own[workflow_id] = {"id": workflow_id, **body}
        return own[workflow_id]


@pytest.fixture
async def setup(hass: HomeAssistant):
    hass.config.latitude, hass.config.longitude = HOME
    server = FakeImmich()
    config = IMMICH_SCHEMA(
        {"url": "http://immich", "users": {"sercan": "k1", "melike": "k2"},
         "owner": "sercan", "people": {"Kaan": "Kaan"}, "trips": {"min_assets": 1}}
    )
    manager = ImmichManager(hass, config)
    await manager.async_start()
    manager.async_stop()
    manager._apis = {u: FakeApi(server, u) for u in ("sercan", "melike")}
    return manager, server


def album_named(server: FakeImmich, name: str) -> dict[str, Any] | None:
    return next((a for a in server.albums.values() if a["albumName"] == name), None)


async def test_dry_run_writes_nothing(setup) -> None:
    manager, server = setup
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("k1", "sercan", t(1, 1), HOME, people={"pk"})
    server.asset("a1", "sercan", t(1), ANTALYA, country="Turkey", state="Antalya")
    manager.mode = MODE_DRY
    await manager.async_run()
    assert server.writes == 0
    assert manager.status == "tamam"
    assert manager.summary["people"] == {"Kaan": 1}
    assert manager.summary["trips"][0].startswith("antalya_2025: 2025-07-01..2025-07-01, 1 foto")


async def test_albums_written_once(setup) -> None:
    manager, server = setup
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.people["melike"] = [{"id": "mk", "name": "kaan "}]
    server.asset("k1", "sercan", t(1, 1), HOME, people={"pk"})
    server.asset("k2", "melike", t(2, 1), HOME, people={"mk"})
    server.asset("a1", "sercan", t(1), ANTALYA, country="Turkey", state="Antalya")
    server.asset("a2", "melike", t(2), ANTALYA, country="Turkey", state="Antalya")
    server.asset("h1", "sercan", t(20), HOME)
    manager.mode = MODE_ALBUM
    await manager.async_run()
    assert manager.summary["people_users"] == {
        "Kaan": {"sercan": "1 kişi, 1 foto", "melike": "1 kişi, 1 foto"}
    }

    kaan = album_named(server, "Kaan")
    assert kaan["_assets"] == {"k1", "k2"}
    assert kaan["_users"] == ["id-sercan", "id-melike"]
    assert album_named(server, "antalya_2025")["_assets"] == {"a1", "a2"}
    assert server.tags["rule/trip/by_name/antalya_2025"] == {"a1", "a2"}
    assert server.tags["rule/trip/by_date/2025"] == {"a1", "a2"}
    assert server.tags["rule/trip/by_loc/antalya"] == {"a1", "a2"}  # the name antalya_2025 split in two

    kaan["_assets"].discard("k1")  # removed by hand: not added again
    writes = server.writes
    await manager.async_run()
    assert "k1" not in kaan["_assets"]
    assert server.writes == writes


async def test_trip_album_renamed_when_closed(setup) -> None:
    manager, server = setup
    server.asset("a1", "sercan", t(1), ANTALYA, country="Turkey", state="Antalya")
    manager.mode = MODE_ALBUM
    await manager.async_run()
    assert album_named(server, "antalya_2025")
    for day in range(2, 6):
        server.asset(f"v{day}", "sercan", t(day), VALENCIA, country="Spain")
    server.asset("h", "sercan", t(7), HOME)
    await manager.async_run()
    assert album_named(server, "antalya_2025") is None
    assert album_named(server, "ispanya_2025")["_assets"] == {"a1", "v2", "v3", "v4", "v5"}


async def test_hidden_video_half_of_a_motion_photo_stays_out_of_the_trip_album(setup) -> None:
    manager, server = setup
    for day in range(1, 5):
        server.asset(f"a{day}", "sercan", t(day), ANTALYA, country="Turkey", state="Antalya")
    server.asset("half", "sercan", t(2), ANTALYA, kind="VIDEO", country="Turkey", state="Antalya", visibility="hidden")
    server.asset("h", "sercan", t(6), HOME)
    manager.mode = MODE_ALBUM
    await manager.async_run()
    assert album_named(server, "antalya_2025")["_assets"] == {"a1", "a2", "a3", "a4"}


async def test_hidden_assets_are_dropped_from_every_search_result(setup) -> None:
    manager, server = setup
    server.asset("a", "sercan", t(1), ANTALYA)
    server.asset("half", "sercan", t(1), ANTALYA, kind="VIDEO", visibility="hidden")
    server.asset("lock", "sercan", t(1), ANTALYA, visibility="locked")
    await manager._ensure_users()
    found = manager._own("sercan", list(server.assets.values()))
    assert [a["id"] for a in found] == ["a"]


async def test_a_changed_share_list_reaches_the_trip_album_at_once(setup, monkeypatch) -> None:
    manager, server = setup
    ids = ["id-melike"]

    async def share(self, rule_id, person=None, names=None):
        return list(ids)

    monkeypatch.setattr(immich_module.ImmichManager, "album_share", share)
    for day in range(1, 5):
        server.asset(f"a{day}", "sercan", t(day), ANTALYA, country="Turkey", state="Antalya")
    server.asset("h", "sercan", t(6), HOME)
    manager.mode = MODE_ALBUM
    await manager.async_run()
    assert "id-halil" not in album_named(server, "antalya_2025")["_users"]
    ids.append("id-halil")  # Settings: a name was added to the share list
    await manager.async_run()  # same HA run, existing album
    assert "id-halil" in album_named(server, "antalya_2025")["_users"]


async def test_deleted_trip_album_is_made_again_by_a_full_run(setup) -> None:
    manager, server = setup
    for day in range(1, 5):
        server.asset(f"a{day}", "sercan", t(day), ANTALYA, country="Turkey", state="Antalya")
    server.asset("h", "sercan", t(6), HOME)
    manager.mode = MODE_ALBUM
    await manager.async_run()
    album = album_named(server, "antalya_2025")
    assert album["_assets"] == {"a1", "a2", "a3", "a4"}
    del server.albums[album["id"]]  # the user deleted the album
    assert album_named(server, "antalya_2025") is None
    await manager.async_run()
    again = album_named(server, "antalya_2025")
    assert again is not None
    assert again["_assets"] == {"a1", "a2", "a3", "a4"}


async def test_setup_from_yaml(hass: HomeAssistant, monkeypatch) -> None:
    from homeassistant.setup import async_setup_component  # noqa: PLC0415

    server = FakeImmich()
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    monkeypatch.setattr(
        "custom_components.gungors.immich.ImmichApi",
        lambda _session, _url, key, _user="": FakeApi(server, {"k1": "sercan", "k2": "melike"}[key]),
    )
    config = {"gungors": {"immich": {"url": "http://immich",
                                     "users": {"sercan": "k1", "melike": "k2"}}}}
    assert await async_setup_component(hass, "gungors", config)
    await hass.async_block_till_done()
    await immich_module.async_get_manager(hass)._sync_task  # the Sync at the start of HA
    await hass.async_block_till_done()
    assert hass.states.get("select.immich") is None  # no mode switch any more
    assert hass.states.get("sensor.immich_processing").state == "tamam"
    assert hass.states.get("sensor.immich_processing").name == "Immich işleme"
    photos = hass.states.get("sensor.immich_photo_queue")
    assert photos.state == "5" and photos.attributes["faceDetection"] == 4
    assert hass.services.has_service("gungors", "immich_run")

    assert hass.states.get("sensor.immich_processing").attributes["mode"] == MODE_ALBUM  # always writes

    before = hass.states.get("sensor.immich_processing").attributes["last_run"]
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.immich_sync"}, blocking=True
    )
    await immich_module.async_get_manager(hass)._sync_task  # wait for the Immich queues, then the run
    assert not hasattr(server, "jobs")  # the Sync button no longer starts Immich's Missing jobs
    await hass.async_block_till_done()
    assert hass.states.get("sensor.immich_processing").attributes["last_run"] != before


async def test_no_timer_without_a_source(hass: HomeAssistant) -> None:
    base = {"url": "http://immich", "users": {"sercan": "k1"}}
    # obsolete keys are accepted and ignored (4.31.0)
    manager = ImmichManager(hass, IMMICH_SCHEMA({**base, "scan_interval": 600, "on_upload": False, "share_albums": True}))
    manager._apply_config()
    assert manager._unsub is None
    manager.async_stop()


async def test_partner_assets_are_not_counted_twice(setup) -> None:
    manager, server = setup
    server.partners = True
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("k1", "sercan", t(1, 1), HOME, people={"pk"})
    server.asset("k2", "melike", t(2, 1), HOME, people={"pk"})
    server.asset("a1", "sercan", t(1), ANTALYA, country="Turkey", state="Antalya")
    server.asset("a2", "melike", t(2), ANTALYA, country="Turkey", state="Antalya")
    manager.mode = MODE_DRY
    await manager.async_run()
    assert manager.summary["people"] == {"Kaan": 1}
    assert manager.summary["trips"][0].endswith("2 foto/video (melike 1, sercan 1), +2, sürüyor")
    assert manager.summary["users"] == {"sercan": {"hesap": None, "foto": 2}, "melike": {"hesap": None, "foto": 2}}


def test_min_days_drops_day_trips_in_the_home_country() -> None:
    utrecht, rotterdam = (52.09, 5.12), (51.92, 4.48)
    points = [
        p("u1", t(1), utrecht, country="Netherlands", city="Utrecht"),
        p("h1", t(1, hour=20), HOME),
        p("r1", t(5), rotterdam, country="Netherlands", city="Rotterdam"),
        p("r2", t(6), rotterdam, country="Netherlands", city="Rotterdam"),
        p("h2", t(7), HOME),
        p("b1", t(9), (50.85, 4.35), country="Belgium"),
        p("h3", t(9, hour=20), HOME),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {}, {"netherlands": 2})
    assert [trip_base_name(x) for x in trips] == ["rotterdam_2025", "belcika_2025"]


def test_country_key() -> None:
    from custom_components.gungors.immich import country_key  # noqa: PLC0415

    assert country_key("The Netherlands") == "netherlands"
    assert country_key("Türkiye") == "turkey"
    assert place_of(p("a", t(1), ANTALYA, country="Türkiye", state="Antalya"), DETAIL, {}) == "antalya"


def test_min_days_with_the_netherlands_name() -> None:
    points = [
        p("r1", t(5), (51.92, 4.48), country="The Netherlands", city="Rotterdam"),
        p("h", t(5, hour=20), HOME),
    ]
    assert find_trips(points, HOME, 50, DETAIL, {}, {"netherlands": 2}) == []


def test_long_gap_starts_a_new_trip_and_countries_join() -> None:
    croatia, belgium, slovenia = (45.81, 15.98), (50.85, 4.35), (46.05, 14.51)
    points = [
        p("c1", t(22, 6), croatia, country="Croatia"),
        p("c2", t(1, 7), croatia, country="Croatia"),  # 9 days later: same trip
        p("b1", t(13, 7), belgium, country="Belgium"),  # 12 days later: new trip
        p("b2", t(14, 7), belgium, country="Belgium"),
        p("c3", t(20, 7), croatia, country="Croatia"),  # other country, 6 days: same trip
        p("s1", t(21, 7), slovenia, country="Slovenia"),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {})
    assert [sorted(x.all_assets()) for x in trips] == [["c1", "c2"], ["b1", "b2", "c3", "s1"]]
    assert [x.closed for x in trips] == [True, False]
    assert trip_base_name(trips[1]) == "belcika_hirvatistan_slovenya_2025"


def test_trips_days_apart_merge_with_every_city_and_the_start_year() -> None:
    ankara, samsun = (39.93, 32.85), (41.29, 36.33)
    points = [
        p("a1", t(27, 12, 2024), ankara, country="Türkiye", state="Ankara"),
        p("s1", t(31, 12, 2024), samsun, user="melike", country="Türkiye", state="Samsun"),
        p("a2", t(9, 1, 2025), ankara, user="melike", country="Türkiye", state="Ankara"),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {})
    assert len(trips) == 1
    assert trip_base_name(trips[0]) == "ankara_samsun_2024"
    # A single-photo city stays in the name; only stopover countries go.
    assert trip_base_name(trips[0], {}, "netherlands", 0.1, 2) == "ankara_samsun_2024"


def test_coming_home_ends_the_trip_of_that_user() -> None:
    ankara = (39.93, 32.85)
    points = [
        p("a1", t(1), ankara, country="Turkey", state="Ankara"),
        p("h1", t(3), HOME),
        p("a2", t(6), ankara, country="Turkey", state="Ankara"),
    ]
    assert len(find_trips(points, HOME, 50, DETAIL, {})) == 2


def test_multi_country_name_skips_the_home_country() -> None:
    utrecht, paris, berlin = (52.09, 5.12), (48.86, 2.35), (52.52, 13.40)
    points = [
        p("u1", t(26), utrecht, country="Netherlands", city="Utrecht"),
        p("v1", t(27), VALENCIA, country="Spain"),
        p("f1", t(3, 8), paris, country="France"),
        p("v2", t(5, 8), VALENCIA, country="Spain"),
        p("g1", t(10, 8), berlin, country="Germany"),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {})
    assert trip_base_name(trips[0], {}, "netherlands") == "ispanya_fransa_almanya_2025"
    # One foreign country: its places only, without the home country's.
    one = find_trips(points[:2], HOME, 50, DETAIL, {})
    assert trip_base_name(one[0], {}, "netherlands") == "ispanya_2025"


def test_min_assets() -> None:
    points = [p("v1", t(1), VALENCIA, country="Spain"), p("v2", t(2), VALENCIA, country="Spain")]
    assert find_trips(points, HOME, 50, DETAIL, {}, min_assets=3) == []
    assert len(find_trips(points, HOME, 50, DETAIL, {}, min_assets=2)) == 1


def test_gap_counts_calendar_days() -> None:
    ankara = (39.93, 32.85)
    points = [
        p("a1", t(31, 12, 2024, hour=9), ankara, country="Turkey", state="Ankara"),
        p("a2", t(10, 1, 2025, hour=20), ankara, country="Turkey", state="Ankara"),
        p("a3", t(22, 1, 2025), ankara, country="Turkey", state="Ankara"),
    ]
    trips = find_trips(points, HOME, 50, DETAIL, {})
    assert [sorted(x.all_assets()) for x in trips] == [["a1", "a2"], ["a3"]]


def test_stopovers_are_left_out_of_the_name() -> None:
    frankfurt, samsun, istanbul = (50.11, 8.68), (41.29, 36.33), (41.01, 28.98)
    points = [p("f1", t(4, 10), frankfurt, country="Germany")]
    points += [p("i1", t(4, 10, hour=18), istanbul, country="Turkey", state="Istanbul")]
    points += [
        p(f"s{n}", t(5 + n, 10), samsun, country="Turkey", state="Samsun") for n in range(18)
    ]
    trip = find_trips(points, HOME, 50, DETAIL, {})[0]
    assert trip_base_name(trip, {}, "netherlands", 0.1) == "samsun_2025"
    assert trip_base_name(trip, {}, "netherlands") == "almanya_turkiye_2025"


def test_single_photo_places_are_left_out_of_the_name() -> None:
    frankfurt, ankara = (50.11, 8.68), (39.93, 32.85)
    points = [
        p("f1", t(30, 10), frankfurt, country="Germany"),
        p("a1", t(31, 10), ankara, country="Turkey", state="Ankara"),
        p("a2", t(1, 11), ankara, country="Turkey", state="Ankara"),
    ]
    trip = find_trips(points, HOME, 50, DETAIL, {})[0]
    assert trip_base_name(trip, {}, "netherlands", 0.1) == "almanya_turkiye_2025"
    assert trip_base_name(trip, {}, "netherlands", 0.1, 2) == "ankara_2025"
    # Only single-photo places: the first most common one still names it.
    lone = find_trips(points[:1], HOME, 50, DETAIL, {})[0]
    assert trip_base_name(lone, {}, "netherlands", 0.1, 2) == "almanya_2025"


async def test_old_trash_mode_restores_as_album(setup) -> None:
    manager, _server = setup
    await manager.async_set_mode(MODE_TRASH, run=False)
    assert manager.mode == MODE_ALBUM


# --- faces in videos -----------------------------------------------------------------------------

from custom_components.gungors import immich as immich_module  # noqa: E402
from custom_components.gungors.video_faces import (  # noqa: E402
    best_score,
    frame_times,
    parse_duration,
    pick_face,
)


def test_frame_times_and_duration() -> None:
    assert parse_duration("0:00:25.500000") == 25.5
    assert parse_duration("1:02:03") == 3723
    assert parse_duration(None) == 0
    assert parse_duration(41299) == 41.299  # Immich 3: milliseconds
    assert parse_duration("41299") == 41.299
    assert frame_times(0, 3, 10) == [0.0]
    assert len(frame_times(25.5, 3, 10)) == 9
    times = frame_times(120, 3, 10)
    assert len(times) == 10 and times[0] == 6.0 and times[-1] == 114.0


def test_best_score_uses_references_close_in_time() -> None:
    old = (t(1, 1, 2024), [1.0, 0.0])
    new = (t(1, 7, 2025), [0.0, 1.0])
    face = [[0.0, 1.0]]
    assert best_score(face, [old, new], t(10, 7, 2025), 120) == 1.0
    assert best_score(face, [old, new], t(10, 1, 2024), 120) == 0.0
    assert best_score(face, [old], t(10, 7, 2025), 120) == 0.0  # none close: all count
    assert best_score([], [old], None, 120) is None


def test_pick_face_by_overlap() -> None:
    faces = [{"box": (0.0, 0.0, 0.2, 0.2), "embedding": [1.0]},
             {"box": (0.5, 0.5, 0.9, 0.9), "embedding": [2.0]}]
    assert pick_face(faces, (0.55, 0.5, 0.9, 0.95)) == [2.0]
    assert pick_face(faces, (0.3, 0.3, 0.4, 0.4)) is None


class FakeMl:
    """Image bytes -> faces: `thumb-<asset>` and `frame-<asset>` from the test's tables."""

    faces_by_image: dict[bytes, list[dict[str, Any]]] = {}
    calls = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def faces(self, image: bytes):
        FakeMl.calls += 1
        return FakeMl.faces_by_image.get(image, [])


@pytest.fixture
async def video_setup(setup, monkeypatch, tmp_path):
    manager, server = setup
    manager.config = IMMICH_SCHEMA(
        {"url": "http://immich", "users": {"sercan": "k1", "melike": "k2"},
         "owner": "sercan", "people": {"Kaan": "Kaan"}, "trips": {"min_assets": 1},
         "videos": {"ml_url": "http://ml", "maybe": 0.3}}
    )
    monkeypatch.setattr(immich_module, "VIDEO_BATCH", 2)
    FakeMl.faces_by_image = {}
    FakeMl.calls = 0
    monkeypatch.setattr(immich_module, "MlApi", FakeMl)
    monkeypatch.setattr(immich_module, "ML_PAUSE", 0)
    monkeypatch.setattr(immich_module, "ffmpeg_command", lambda: ["ffmpeg"])

    async def extract_frame(command, path, at):
        with open(path, "rb") as handle:
            return b"frame-" + handle.read()

    monkeypatch.setattr(immich_module, "extract_frame", extract_frame)
    box = {"boundingBoxX1": 10, "boundingBoxY1": 10, "boundingBoxX2": 50, "boundingBoxY2": 50,
           "imageWidth": 100, "imageHeight": 100}

    async def faces(self, asset_id):
        if asset_id in self.s.assets and "pk" in self.s.assets[asset_id]["_people"]:
            return [{"person": {"id": "pk", "name": "Kaan"}, **box}]
        return [{}] * self.s.faces.get(asset_id, 0)

    async def thumbnail(self, asset_id):
        return b"thumb-" + asset_id.encode()

    async def download(self, asset_id, path, max_bytes, hass):
        with open(path, "wb") as handle:
            handle.write(asset_id.encode())
        return True

    monkeypatch.setattr(FakeApi, "faces", faces, raising=False)
    monkeypatch.setattr(FakeApi, "thumbnail", thumbnail, raising=False)
    monkeypatch.setattr(FakeApi, "download", download, raising=False)
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("k1", "sercan", t(1, 1), HOME, people={"pk"})
    FakeMl.faces_by_image[b"thumb-k1"] = [{"box": (0.1, 0.1, 0.5, 0.5), "embedding": [1.0, 0.0]}]
    return manager, server


async def run(manager) -> None:
    """An album run and the background video scan it starts."""
    await manager.async_run()
    if manager._video_task is not None:
        await manager._video_task


def kaan_face(x: float) -> list[dict[str, Any]]:
    import math
    return [{"box": (0, 0, 1, 1), "embedding": [x, math.sqrt(1 - x * x)]}]


async def test_video_faces_dry_run_then_album(video_setup) -> None:
    manager, server = video_setup
    server.asset("v1", "sercan", t(2, 1), kind="VIDEO", duration="0:00:09.000")
    server.asset("v2", "melike", t(3, 1), kind="VIDEO", duration="0:00:09.000")
    server.asset("v3", "sercan", t(4, 1), kind="VIDEO", duration="0:00:09.000")
    server.asset("hidden", "sercan", t(5, 1), kind="VIDEO", visibility="hidden")
    server.asset("known", "sercan", t(6, 1), kind="VIDEO", people={"pk"})
    FakeMl.faces_by_image[b"frame-v1"] = kaan_face(0.9)
    FakeMl.faces_by_image[b"frame-v2"] = kaan_face(0.4)
    FakeMl.faces_by_image[b"frame-v3"] = kaan_face(0.1)

    manager.mode = MODE_DRY
    await run(manager)  # batches of 2: no per-run limit, the scan goes on until the queue is empty
    videos = manager.summary["videos"]
    assert server.writes == 0
    assert videos["referans"] == {"Kaan": 1}
    assert videos["taranan"] == 3 and videos["bekleyen"] == 0  # hidden and known left out
    assert manager._state["videos"]["v3"]["Kaan"] == 0.1
    assert videos["eşleşen"] == {"Kaan": 1}
    assert videos["aday"] == {"Kaan": 1}
    assert videos["skorlar"]["Kaan"] == {"0.1": 1, "0.4": 1, "0.9": 1}

    manager.mode = MODE_ALBUM
    calls = FakeMl.calls
    await run(manager)
    assert FakeMl.calls == calls  # nothing scanned twice
    assert album_named(server, "Kaan")["_assets"] == {"k1", "known", "v1"}
    assert not any(a["albumName"] == "Kaan_aday" for a in server.albums.values())  # tagged instead


async def test_video_faces_wait_for_references(video_setup, monkeypatch) -> None:
    manager, server = video_setup
    monkeypatch.setattr(immich_module, "REFS_PER_RUN", 0)
    server.asset("v1", "sercan", t(2, 1), kind="VIDEO")
    manager.mode = MODE_DRY
    await run(manager)
    assert manager.summary["videos"]["durum"] == "referans yüzler hazırlanıyor"
    assert manager.summary["videos"]["taranan"] == 0


async def test_on_upload_sets_up_one_workflow_per_user(setup, monkeypatch) -> None:
    manager, server = setup
    monkeypatch.setattr(
        "custom_components.gungors.immich.webhook.async_generate_url",
        lambda hass, wid, **kw: f"http://192.168.0.221:8123/api/webhook/{wid}",
    )
    await manager._async_setup_upload()
    webhook_id = manager._state["webhook_id"]
    assert webhook_id in manager.hass.data["webhook"]
    for user in ("sercan", "melike"):
        by_name = {w["name"]: w for w in server.workflows[user].values()}
        assert set(by_name) == {"gungors", "gungors-tagged"} and all(w["enabled"] for w in by_name.values())
        assert by_name["gungors"]["trigger"] == "AssetMetadataExtraction"
        assert by_name["gungors-tagged"]["trigger"] == "AssetTagged"
        for workflow in by_name.values():
            assert workflow["steps"] == [{
                "method": "immich-plugin-core#webhook",
                "config": {"url": f"http://192.168.0.221:8123/api/webhook/{webhook_id}", "method": "POST"},
            }]
    assert manager.summary["upload"]["workflow"] == {"sercan": "kuruldu", "melike": "kuruldu"}
    assert manager.summary["upload"]["adres"] == "http://192.168.0.221:8123"

    # again: the same workflow is updated, the webhook id stays
    await manager._async_setup_upload()
    assert len(server.workflows["sercan"]) == 2
    assert manager._state["webhook_id"] == webhook_id
    assert manager.summary["upload"]["workflow"]["sercan"] == "güncellendi"


async def test_on_upload_without_workflow_permission(setup, monkeypatch) -> None:
    manager, server = setup
    monkeypatch.setattr(
        "custom_components.gungors.immich.webhook.async_generate_url",
        lambda hass, wid, **kw: f"http://ha/api/webhook/{wid}",
    )
    server.workflow_error = "GET /workflows: 403 Missing required permission"
    await manager._async_setup_upload()
    assert "workflow izni yok" in manager.summary["upload"]["workflow"]["sercan"]
    manager._stop_upload()


async def test_upload_runs_as_soon_as_the_queues_are_empty_twice(setup, monkeypatch) -> None:
    manager, server = setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    runs: list[int] = []

    async def fake_run(force: bool = False, scan_videos: bool = True, only_new: bool = False) -> None:
        runs.append(len(server.queue_states))
        manager._uploads = 0

    monkeypatch.setattr(manager, "async_run", fake_run)
    monkeypatch.setattr("custom_components.gungors.immich.NEW_MAX", -1)  # always a full run
    server.queue_states = [True, False, True, False, False, False]
    await manager._async_webhook(manager.hass, "id", None)
    await manager._async_webhook(manager.hass, "id", None)  # a second upload while waiting: one wait
    assert manager._uploads == 2
    await manager._waiter
    # busy, idle, busy, idle, idle -> run at once (one state left), no fixed delay
    assert runs == [1]
    assert manager._upload["kuyruk"] == "boş" and manager.summary["upload"]["kuyruk"] == "boş"
    assert "son_boşalma" not in manager._upload and "son_kontrol" not in manager._upload
    manager._stop_upload()


async def test_upload_during_the_run_starts_another_round(setup, monkeypatch) -> None:
    manager, server = setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    runs: list[int] = []

    async def fake_run(force: bool = False, scan_videos: bool = True, only_new: bool = False) -> None:
        runs.append(1)
        manager._uploads = 1 if len(runs) == 1 else 0  # an upload arrives during the first run

    monkeypatch.setattr(manager, "async_run", fake_run)
    monkeypatch.setattr("custom_components.gungors.immich.NEW_MAX", -1)  # always a full run
    server.queue_states = [False] * 20
    await manager._async_webhook(manager.hass, "id", None)
    await manager._waiter
    assert runs == [1, 1]
    manager._stop_upload()


async def test_upload_run_when_queues_unreadable(setup, monkeypatch) -> None:
    manager, server = setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_UNREADABLE_WAIT", 0)
    runs: list[bool] = []

    async def fake_run(force: bool = False, scan_videos: bool = True, only_new: bool = False) -> None:
        runs.append(True)

    monkeypatch.setattr(manager, "async_run", fake_run)
    monkeypatch.setattr("custom_components.gungors.immich.NEW_MAX", -1)  # always a full run
    server.queue_states = [None]
    await manager._async_wait_and_run()
    assert runs == [True]


async def test_video_without_frames_is_retried_and_old_empty_scans_rescanned(
    video_setup, monkeypatch
) -> None:
    manager, server = video_setup
    server.asset("v1", "sercan", t(2, 1), kind="VIDEO", duration=9000)
    server.asset("v2", "sercan", t(3, 1), kind="VIDEO", duration=9000)
    FakeMl.faces_by_image[b"frame-v1"] = kaan_face(0.9)
    # 1.30.0 stored an empty scan (durations in ms read as seconds)
    manager._state["videos"]["v1"] = {"u": "sercan", "faces": 0, "Kaan": None}

    async def no_frame(command, path, at):
        return None

    real = immich_module.extract_frame
    monkeypatch.setattr(immich_module, "extract_frame", no_frame)
    manager.mode = MODE_DRY
    await run(manager)
    videos = manager.summary["videos"]
    assert videos["taranan"] == 0 and videos["hatalı"] == 2
    assert manager._state["videos"]["v2"]["tries"] == 1

    monkeypatch.setattr(immich_module, "extract_frame", real)
    await run(manager)
    videos = manager.summary["videos"]
    assert videos["taranan"] == 2 and videos["eşleşen"] == {"Kaan": 1}


async def test_shared_album_made_by_hand_gets_the_other_users(video_setup) -> None:
    manager, server = video_setup
    server.albums["hand"] = {"id": "hand", "albumName": "Kaan", "_assets": set(),
                             "_users": ["id-sercan"]}
    server.asset("v2", "melike", t(3, 1), kind="VIDEO", duration=9000)
    FakeMl.faces_by_image[b"frame-v2"] = kaan_face(0.9)
    manager.mode = MODE_ALBUM
    await run(manager)
    assert manager.status == "tamam"
    assert server.albums["hand"]["_users"] == ["id-sercan", "id-melike"]
    assert "v2" in server.albums["hand"]["_assets"]


async def test_api_errors_name_the_user() -> None:
    from custom_components.gungors.immich import ImmichApi, ImmichError

    class Resp:
        status = 401

        async def text(self):
            return "Invalid API key"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class Session:
        def request(self, *args, **kwargs):
            return Resp()

    with pytest.raises(ImmichError, match="^melike: GET /users/me: 401"):
        await ImmichApi(Session(), "http://immich", "k", "melike").me()


async def test_video_queue_counts_down(video_setup) -> None:
    manager, server = video_setup
    for day in (2, 3, 4):
        server.asset(f"v{day}", "sercan", t(day, 1), kind="VIDEO", duration=9000)
    manager.mode = MODE_DRY
    await run(manager)
    assert manager.video_queue["bekleyen"] == 0
    assert manager.video_queue["taranan"] == 3
    assert manager.video_queue["taranıyor"] is False


async def test_start_drains_the_queue(video_setup, hass) -> None:
    """The mode restored at start runs once; the scan then empties the queue on its own."""
    manager, server = video_setup
    for day in (2, 3, 4, 5, 6):
        server.asset(f"v{day}", "sercan", t(day, 1), kind="VIDEO", duration=9000)
    await manager.async_set_mode(MODE_DRY)  # what select.immich does when HA starts
    await hass.async_block_till_done()
    for _ in range(300):  # the start run is a background task: wait until it has scanned
        if manager._video_task is not None:
            await manager._video_task
        if manager.video_queue.get("bekleyen") == 0:
            break
        await asyncio.sleep(0.02)
    assert manager.video_queue["bekleyen"] == 0
    assert manager.video_queue["taranan"] == 5


# --- rules and the photo browser (immich_ui.py) --------------------------------------------------

RULES_YAML = """
defaults:
  dashboard:
    title: "{name}"
    photos: {tag: "rule/{rule}/manual"}
    progress: {of: ["rule/{rule}/ok", "rule/{rule}/manual"]}
    buttons:
      - {id: keep, text: Sakla, style: success, action: {remove_tag: "rule/{rule}/manual", add_tag: "rule/{rule}/ok"}}
      - {id: delete, text: Sil, style: danger, confirm: Emin misin?, action: {trash: true}}
      - {id: later, text: Sonra}
rules:
  face:
    name: Yüz
    dashboard: {title: Yüz bulunmayanlar, explanation: Yüz yok.}
    run: {check: face, found: rule/face/ok, missing: rule/face/manual, videos: true}
  kaan:
    name: Kaan
    dashboard: {photos: {album: Kaan_aday}, progress: null, buttons: []}
  trip:
    name: Gezi
    dashboard: {photos: {trips: true}, progress: null, buttons: []}
  hidden:
    name: Gizli
    dashboard: null
"""


class TagApi(FakeApi):
    """FakeApi with Immich tags, asset reads, album reads and trash."""

    tags: dict[str, set[str]] = {}  # tag value -> asset ids (shared by both users: ids are unique)
    trashed: list[str] = []
    forced: list[str] = []

    async def asset_info(self, asset_id):
        info = await super().asset_info(asset_id)
        return {**info, "tags": [{"value": t} for t, ids in self.tags.items() if asset_id in ids]}

    async def request(self, method, path, **kwargs):
        if path == "/tags" and method == "GET":
            return [{"id": f"t:{v}", "value": v} for v in self.tags]
        if path == "/tags" and method == "PUT":
            for v in kwargs["json"]["tags"]:
                self.tags.setdefault(v, set())
            return [{"id": f"t:{v}", "value": v} for v in kwargs["json"]["tags"]]
        if path == "/tags/assets":
            for tid in kwargs["json"]["tagIds"]:
                self.tags[tid[2:]] |= set(kwargs["json"]["assetIds"])
            return None
        if path.startswith("/tags/") and method == "DELETE" and not path.endswith("/assets"):
            self.tags.pop(path[len("/tags/t:"):], None)
            return None
        if path.startswith("/tags/") and method == "DELETE":
            self.tags[path[len("/tags/t:"):-len("/assets")]] -= set(kwargs["json"]["ids"])
            return None
        if path.startswith("/albums/"):
            alb = self.s.albums[path.rsplit("/", 1)[1]]
            return {**alb, "assets": [self.s.assets[i] for i in alb["_assets"]]}
        info = self.s.assets.get(path.rsplit("/", 1)[1])
        if info is None or info["ownerId"] != f"id-{self.user}":
            raise ImmichError("404")
        return {**info, "tags": [{"value": v} for v, ids in self.tags.items() if info["id"] in ids]}

    async def search(self, body):
        mine = [a for a in self.s.assets.values() if a["ownerId"] == f"id-{self.user}"]
        if "tagIds" in body:
            return [a for a in mine if any(a["id"] in self.tags.get(t[2:], ()) for t in body["tagIds"])]
        if "personIds" in body:
            return [a for a in mine if set(body["personIds"]) & a.get("_people", set())]
        return [a for a in mine if a["type"] == body.get("type", a["type"])]

    async def trash(self, ids, force=False):
        (self.forced if force else self.trashed).extend(ids)

    async def face_queue_busy(self):
        return False

    async def faces(self, asset_id):
        return [1] if self.s.faces.get(asset_id) else []

    async def tag_ids(self, names):
        return {v: f"t:{v}" for v in await self.request("PUT", "/tags", json={"tags": names}) and names}

    async def tag_assets(self, tag_id, ids):
        await self.request("PUT", "/tags/assets", json={"tagIds": [tag_id], "assetIds": ids})

    async def untag_assets(self, tag_id, ids):
        await self.request("DELETE", f"/tags/{tag_id}/assets", json={"ids": ids})


@pytest.fixture
async def rules_setup(setup, hass, tmp_path):
    manager, server = setup
    TagApi.tags, TagApi.trashed, TagApi.forced = {}, [], []
    manager._apis = {u: TagApi(server, u) for u in ("sercan", "melike")}
    manager.mode = MODE_ALBUM
    (tmp_path / "gungors").mkdir()
    (tmp_path / "gungors" / "immich_rules.yaml").write_text(RULES_YAML)
    hass.config.config_dir = str(tmp_path)
    return manager, server


async def test_rule_run_tags_new_images_once(rules_setup) -> None:
    from custom_components.gungors.immich_ui import run_rules

    manager, server = rules_setup
    server.asset("a1", "sercan", t(1), HOME, faces=1)
    server.asset("a2", "sercan", t(2), HOME, faces=0)
    server.asset("a3", "melike", t(3), HOME, faces=0)
    server.asset("v1", "sercan", t(4), HOME, kind="VIDEO", faces=0)  # no scan record: left alone
    await manager._ensure_users()
    assert await run_rules(manager) == {"face": {"rule/face/ok": 1, "rule/face/manual": 2}}
    assert TagApi.tags == {"rule/face/ok": {"a1"}, "rule/face/manual": {"a2", "a3"}}
    # tagged ones are skipped; the `manual` ones are looked at again (still no face)
    assert await run_rules(manager) == {"face": {"hala yok": 2}}
    # Immich knows a face of a `manual` image by now (also only on the asset): it moves to `ok`
    server.faces["a2"] = 1
    server.assets["a3"]["unassignedFaces"] = [{"id": "f"}]
    assert await run_rules(manager) == {"face": {"yeniden bulundu": 2}}
    assert TagApi.tags == {"rule/face/ok": {"a1", "a2", "a3"}, "rule/face/manual": set()}


async def test_rule_run_decides_scanned_videos(rules_setup) -> None:
    from custom_components.gungors.immich_ui import run_rules

    manager, server = rules_setup
    server.asset("v1", "sercan", t(1), HOME, kind="VIDEO")
    server.asset("v2", "sercan", t(2), HOME, kind="VIDEO")
    server.asset("v3", "sercan", t(3), HOME, kind="VIDEO")
    manager._state["videos"] = {"v1": {"faces": 3}, "v2": {"faces": 0}, "v3": {"hata": "x"}}
    await run_rules(manager)
    assert TagApi.tags == {"rule/face/ok": {"v1"}, "rule/face/manual": {"v2"}}  # v3 failed: left alone
    # a later scan finds a face in the video that had none: manual -> ok
    manager._state["videos"]["v2"] = {"faces": 1}
    assert (await run_rules(manager))["face"]["yeniden bulundu"] == 1
    assert TagApi.tags["rule/face/ok"] == {"v1", "v2"}


async def test_rule_run_waits_for_the_face_queue(rules_setup, monkeypatch) -> None:
    from custom_components.gungors.immich_ui import run_rules

    manager, server = rules_setup
    server.asset("a1", "sercan", t(1), HOME, faces=0)

    async def busy(self):
        return True

    monkeypatch.setattr(TagApi, "face_queue_busy", busy)
    assert "kuyruğu" in (await run_rules(manager))["face"]
    assert TagApi.tags == {}


async def test_rule_buttons_swap_tags_and_trash(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import apply_action, load_rules

    manager, server = rules_setup
    server.asset("a1", "melike", t(1), HOME, faces=0)
    TagApi.tags = {"rule/face/manual": {"a1"}}
    buttons = {b["id"]: b for b in load_rules(hass)["face"]["buttons"]}
    await apply_action(manager, buttons["keep"]["action"], "a1")
    assert TagApi.tags == {"rule/face/manual": set(), "rule/face/ok": {"a1"}}
    await apply_action(manager, buttons["delete"]["action"], "a1")
    assert TagApi.trashed == ["a1"]
    assert "action" not in buttons["later"]  # a button without action does nothing yet


async def test_detect_faces_starts_the_job(rules_setup, monkeypatch) -> None:
    manager, _server = rules_setup
    calls = []

    async def request(self, method, path, **kwargs):
        calls.append((method, path, kwargs.get("json")))
        if self.user == "sercan":
            raise ImmichError("sercan: PUT /jobs/faceDetection: 403")
        return {}

    monkeypatch.setattr(TagApi, "request", request, raising=False)
    result = await manager.async_detect_faces()
    assert list(result.values())[-1] == "started"
    assert calls[-2:] == [
        ("PUT", "/jobs/faceDetection", {"command": "start", "force": False}),
        ("PUT", "/jobs/facialRecognition", {"command": "start", "force": False}),  # then the matching
    ]


async def test_rule_delete_mode_setting(rules_setup, monkeypatch) -> None:
    from types import SimpleNamespace

    from custom_components.gungors.immich_ui import apply_action

    manager, server = rules_setup
    server.asset("a1", "melike", t(1), HOME, faces=0)
    rule = {"settings": {"delete_mode": {"default": "trash"}}}
    await apply_action(manager, {"trash": "delete_mode"}, "a1", rule, "face")
    assert TagApi.trashed == ["a1"] and TagApi.forced == []  # default: the Immich trash
    entry = SimpleNamespace(options={"immich_rules": {"face": {"delete_mode": "delete"}}})
    with monkeypatch.context() as m:
        m.setattr(manager.hass.config_entries, "async_entries",
                  lambda domain=None: [entry] if domain else [])
        await apply_action(manager, {"trash": "delete_mode"}, "a1", rule, "face")
    assert TagApi.forced == ["a1"]  # the setting: deleted for good


async def test_rule_lists_counts_and_assets(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import asset_info, list_items, load_rules, rule_lists, tagged

    manager, server = rules_setup
    server.asset("a1", "sercan", t(1), HOME)
    server.asset("a2", "melike", t(5), HOME)
    server.asset("a3", "sercan", t(3), HOME)
    server.albums["alb"] = {"id": "alb", "albumName": "Kaan_aday", "_assets": {"a1", "a3"},
                            "_users": ["id-sercan"]}
    TagApi.tags = {"rule/face/manual": {"a1", "a2"}, "rule/face/ok": {"a3"}}
    manager._state["trips"] = [
        {"name": "old_2024", "album": "alb", "start": "2024-01-01T00:00:00+00:00"},
        {"name": "new_2025", "album": "alb", "start": "2025-01-01T00:00:00+00:00"},
        {"name": "open_2025", "album": None, "start": "2025-02-01T00:00:00+00:00"},
    ]
    rules = load_rules(hass)
    assert rules["face"]["description"] == ""
    assert [x["name"][:8] for x in rule_lists(manager, rules["trip"], "trip")] == ["new_2025", "old_2024"]
    assert await list_items(manager, rules["face"], "face", "face") == ["a2", "a1"]  # newest first
    assert len(await tagged(manager, "rule/face/ok")) == 1
    assert await list_items(manager, rules["kaan"], "kaan", "kaan") == ["a3", "a1"]
    assert await list_items(manager, rules["trip"], "trip", "alb") == ["a3", "a1"]
    with pytest.raises(ValueError):
        await list_items(manager, rules["trip"], "trip", "other")
    info = await asset_info(manager, "a2")
    assert info["user"] == "melike" and info["owner"] == "id-melike"


def test_photo_rules_file_errors(hass, tmp_path) -> None:
    from custom_components.gungors.immich_ui import load_rules

    hass.config.config_dir = str(tmp_path)
    with pytest.raises(ValueError, match="yok"):
        load_rules(hass)
    (tmp_path / "gungors").mkdir()
    (tmp_path / "gungors" / "immich_rules.yaml").write_text(
        "rules: {x: {name: X, dashboard: {photos: {tag: a, album: b}}}}")
    with pytest.raises(ValueError):
        load_rules(hass)


async def test_photo_browser_websocket_and_media_view(rules_setup, hass, hass_ws_client, hass_client) -> None:
    from custom_components.gungors.const import DOMAIN
    from custom_components.gungors.immich import DATA_IMMICH
    from custom_components.gungors.immich_ui import async_setup_ui
    from homeassistant.setup import async_setup_component

    manager, server = rules_setup
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "websocket_api", {})
    hass.data.setdefault(DOMAIN, {})[DATA_IMMICH] = manager
    async_setup_ui(hass)
    async_setup_ui(hass)  # twice is fine
    server.asset("a1", "sercan", t(1), HOME, faces=0)
    server.asset("a2", "sercan", t(2), HOME, faces=0)
    TagApi.tags = {"rule/face/manual": {"a1"}, "rule/face/ok": {"a2"}}

    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "gungors/immich_rules"})
    rules = {r["id"]: r for r in (await client.receive_json())["result"]["rules"]}
    face = rules["face"]
    assert face["title"] == "Yüz bulunmayanlar" and face["explanation"] == "Yüz yok."
    assert [(b["id"], b["text"], b["style"], b["ready"]) for b in face["buttons"]] == [
        ("keep", "Sakla", "success", True), ("delete", "Sil", "danger", True), ("later", "Sonra", "plain", False)]
    assert "action" not in face["buttons"][0]
    await client.send_json({"id": 2, "type": "gungors/immich_count", "rule": "face"})
    assert (await client.receive_json())["result"] == {"count": 1, "total": 2, "computing": False}  # (1/2)
    await client.send_json({"id": 3, "type": "gungors/immich_items", "rule": "nope", "list": "x"})
    assert not (await client.receive_json())["success"]
    await client.send_json({"id": 4, "type": "gungors/immich_asset", "asset": "a1"})
    assert (await client.receive_json())["result"]["type"] == "image"
    await client.send_json({"id": 5, "type": "gungors/immich_action", "rule": "face", "button": "later", "asset": "a1"})
    assert not (await client.receive_json())["success"]
    await client.send_json({"id": 6, "type": "gungors/immich_action", "rule": "face", "button": "keep", "asset": "a1"})
    assert (await client.receive_json())["success"]
    assert TagApi.tags["rule/face/ok"] == {"a1", "a2"} and TagApi.tags["rule/face/manual"] == set()

    class Resp:
        status = 200
        headers = {"Content-Type": "image/jpeg", "Content-Length": "3"}

        class content:  # noqa: N801
            @staticmethod
            async def iter_chunked(_n):
                yield b"abc"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Missing(Resp):
        status = 404

    seen = []

    def fake_get(user, resp):
        def get(path, params=None, headers=None):
            seen.append((user, path, params))
            return resp()
        return get

    manager._apis["sercan"].get = fake_get("sercan", Missing)
    manager._apis["melike"].get = fake_get("melike", Resp)
    http = await hass_client()
    resp = await http.get("/api/gungors/immich/abc-123/thumbnail")
    assert resp.status == 200 and await resp.read() == b"abc"
    assert seen == [("sercan", "/assets/abc-123/thumbnail", {"size": "preview"}),
                    ("melike", "/assets/abc-123/thumbnail", {"size": "preview"})]
    assert (await http.get("/api/gungors/immich/abc/other")).status == 404
    assert (await http.get("/api/gungors/immich/a..b/video")).status == 400


RECOGNIZE_YAML = """
rules:
  face:
    name: Yüz
    dashboard: {photos: {tag: rule/face/manual}}
    run: {check: face, found: rule/face/ok, missing: rule/face/manual, videos: true}
  recognize:
    name: Tanıma
    run: {recognize: {person_tag: rule/recognize/, committed: rule/recognize/committed}}
    dashboard:
      photos: {queue: true}
      people: true
      progress: null
"""


async def test_recognition_page_names_at_once_and_save_commits(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import commit_session, load_rules, run_rules, set_person

    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(RECOGNIZE_YAML)
    manager.config["videos"]["scores"] = {"Kaan": {"min": 0.4, "max": 0.5}}
    server.asset("p1", "sercan", t(1), HOME, faces=0)                    # no face, not seen yet: manual
    server.asset("p2", "sercan", t(5), HOME, faces=0)                    # no face, not seen yet: manual
    TagApi.tags = {}
    server.asset("v1", "sercan", t(2), HOME, kind="VIDEO", faces=1)
    server.asset("v2", "sercan", t(3), HOME, kind="VIDEO", faces=1)
    server.asset("v3", "melike", t(4), HOME, kind="VIDEO", faces=1)
    manager._state["videos"] = {
        "v1": {"faces": 1, "u": "sercan", "Kaan": 0.45},   # in the band
        "v2": {"faces": 1, "u": "sercan", "Kaan": 0.9},    # sure: tag and album by the scan, not the page
        "v3": {"faces": 1, "u": "melike", "Kaan": 0.2},    # under min: not Kaan
    }
    await manager._ensure_users()
    summary = await run_rules(manager)
    assert summary["recognize"]["aday"] == 1  # v1 (band)
    assert set(manager._queues["recognize"]) == {"v1"}
    rule = load_rules(hass)["recognize"]
    run = rule["run"]["recognize"]
    assert rule["people"] is True
    # a name button writes the tag at once; the photo stays on the page (only Save takes it off)
    await set_person(manager, run, "recognize", "v1", "Kaan", True)
    assert TagApi.tags["rule/recognize/kaan"] >= {"v1"}
    assert set(manager._queues["recognize"]) == {"v1"}
    assert (await run_rules(manager))["recognize"]["aday"] == 1  # a name tag does not answer
    # pressing again takes this photo's tag off; the tag itself stays
    await set_person(manager, run, "recognize", "v1", "Kaan", False)
    assert "v1" not in TagApi.tags["rule/recognize/kaan"] and "rule/recognize/kaan" in TagApi.tags
    await set_person(manager, run, "recognize", "v1", "Kaan", True)
    # Save: albums and the committed tag for the photos looked at
    assert manager._state["face_sessions"]["recognize"]["visited"] == ["v1"]
    assert await commit_session(manager, run, "recognize") == {"written": 1, "failed": 0, "total": 1}
    assert TagApi.tags["rule/recognize/committed"] == {"v1"}
    assert "v1" in album_named(server, "Kaan")["_assets"]
    assert set(manager._queues["recognize"]) == set()
    assert manager._state["face_sessions"]["recognize"]["visited"] == []
    assert TagApi.tags["rule/face/manual"] == {"p1", "p2"}   # photos without a face: not on the recognition page
    assert "aday" not in (await run_rules(manager))["recognize"]  # committed ones never come back
    with pytest.raises(ValueError):
        await set_person(manager, run, "recognize", "p1", "Nobody", True)


async def test_video_strip_is_made_once_and_kept(rules_setup, hass, monkeypatch) -> None:
    from custom_components.gungors import immich_ui

    manager, server = rules_setup
    server.asset("v1", "sercan", t(1), HOME, kind="VIDEO", duration=8000)
    await manager._ensure_users()
    calls = {"download": 0, "frames": 0}

    async def download(self, asset_id, path, max_bytes, hass_):
        calls["download"] += 1
        return True

    async def frame(command, path, at):
        calls["frames"] += 1
        return b"jpeg-%d" % calls["frames"]

    monkeypatch.setattr(TagApi, "download", download, raising=False)
    monkeypatch.setattr(immich_ui, "extract_frame", frame)
    monkeypatch.setattr(immich_ui, "ffmpeg_command", lambda: ["ffmpeg"])
    times = await immich_ui.build_strip(manager, "v1")
    assert len(times) == 8 and times == sorted(times) and times[-1] < 8
    assert calls == {"download": 1, "frames": 8}
    assert await immich_ui.build_strip(manager, "v1") == times  # from disk
    assert calls == {"download": 1, "frames": 8}
    assert open(hass.config.path(".storage/gungors_strips/v1-3.jpg"), "rb").read() == b"jpeg-4"
    # a photo has no strip
    server.asset("p1", "sercan", t(2), HOME, faces=1)
    assert await immich_ui.build_strip(manager, "p1") == []


ANSWERED_YAML = """
defaults:
  dashboard:
    delete: {confirm: Silinsin mi?}
rules:
  face:
    name: Yüz bulma
    run: {check: face, missing: rule/face/manual, answered: [rule/face/ok, rule/face/nok], videos: true}
    dashboard:
      photos: {tag: rule/face/manual}
      progress: {of: [rule/face/ok, rule/face/nok, rule/face/manual]}
      buttons:
        - {id: has_face, text: Evet, action: {remove_tag: rule/face/manual, add_tag: rule/face/ok}}
        - {id: no_face, text: Hayır, action: {remove_tag: rule/face/manual, add_tag: rule/face/nok}}
  face_recognition:
    name: Yüz tanıma
    run:
      recognize:
        faceless: true
        person_tag: rule/face_recognition/
        committed: rule/face_recognition/committed
    dashboard:
      photos: {queue: true}
      progress: null
      people: true
"""


async def test_face_tags_manual_ok_nok_and_person_tags(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import apply_action, list_items, load_rules, run_rules, set_person

    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(ANSWERED_YAML)
    manager.config["videos"]["scores"] = {"Kaan": {"min": 0.4, "max": 0.5}}
    server.asset("a1", "sercan", t(1), HOME, faces=1)
    server.asset("a2", "sercan", t(2), HOME, faces=0)
    server.asset("a3", "melike", t(3), HOME, faces=0)
    server.asset("v1", "sercan", t(4), HOME, kind="VIDEO", faces=1)
    manager._state["videos"] = {"v1": {"faces": 1, "u": "sercan", "Kaan": 0.9}}  # the scan is sure
    await manager._ensure_users()
    summary = await run_rules(manager)
    assert summary["face"] == {"manual": 2}
    assert TagApi.tags["rule/face/manual"] == {"a2", "a3"}  # a face found by Immich: no tag at all
    assert TagApi.tags["rule/face_recognition/kaan"] == {"v1"}  # a video the scan is sure about
    rules = load_rules(hass)
    assert rules["face"]["delete"] == {"confirm": "Silinsin mi?"}
    assert sorted(await list_items(manager, rules["face"], "face", "face")) == ["a2", "a3"]
    # Evet = there is a face (ok): to the recognition page; Hayır = none (nok): final
    await apply_action(manager, rules["face"]["buttons"][0]["action"], "a2", rules["face"], "face")
    await apply_action(manager, rules["face"]["buttons"][1]["action"], "a3", rules["face"], "face")
    assert TagApi.tags["rule/face/manual"] == set()
    assert TagApi.tags["rule/face/ok"] == {"a2"} and TagApi.tags["rule/face/nok"] == {"a3"}
    summary = await run_rules(manager)  # answered ones stay answered
    assert summary["face"] == {} and summary["face_recognition"]["aday"] == 2
    assert set(manager._queues["face_recognition"]) == {"a2", "a3"}  # faceless photos wait for names
    run = rules["face_recognition"]["run"]["recognize"]
    await set_person(manager, run, "face_recognition", "a2", "Kaan", True)
    assert TagApi.tags["rule/face_recognition/kaan"] == {"v1", "a2"}
    assert set(manager._queues["face_recognition"]) == {"a2", "a3"}  # named but not saved: still asked
    assert "recognized" not in manager._state  # the tags carry the result
    # Immich finds a face of a `manual` image later: it loses the tag
    server.assets["a2"]["unassignedFaces"] = []
    server.asset("a4", "sercan", t(5), HOME, faces=0)
    await run_rules(manager)
    server.faces["a4"] = 1
    assert (await run_rules(manager))["face"]["yeniden bulundu"] == 1
    assert "a4" not in TagApi.tags["rule/face/manual"]
    # the delete icon: trash by default
    await apply_action(manager, {"trash": "delete_mode"}, "a1", rules["face"], "face")
    assert TagApi.trashed == ["a1"]


async def test_sources_are_listed_from_the_rules_file(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import load_sources

    manager, _ = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(
        ANSWERED_YAML + """
sources:
  partou:
    name: Partou
    settings:
      username: {name: E-posta, selector: {text: {}}}
""")
    sources = await hass.async_add_executor_job(load_sources, hass)
    assert sources["partou"]["name"] == "Partou" and sources["partou"]["icon"] == "mdi:cloud-download"
    assert list(sources["partou"]["settings"]) == ["username"]


MERGED_YAML = """
rules:
  face:
    name: Yüz tanıma
    run:
      recognize:
        none: rule/face_recognition/none
        faceless: true
        person_tag: rule/face_recognition/
        committed: rule/face_recognition/committed
        exclude: {sources: [partou]}
    dashboard:
      photos: {queue: true}
      progress: null
      people: true
"""


async def test_one_queue_is_data_not_tags_and_only_save_answers(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import commit_session, load_rules, run_rules, set_person

    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(MERGED_YAML)
    server.asset("a1", "sercan", t(1), HOME, faces=1)  # Immich found a face: not in the queue
    server.asset("a2", "sercan", t(2), HOME, faces=0)  # no face found: waits
    server.asset("a3", "sercan", t(3), HOME, faces=0)  # committed: final
    server.asset("a4", "sercan", t(4), HOME, faces=0)  # no face found: waits for names
    server.asset("v1", "sercan", t(5), HOME, kind="VIDEO", faces=1)  # scanned, no face
    manager._state["videos"] = {"v1": {"faces": 0, "u": "sercan"}}
    server.asset("a6", "sercan", t(8), HOME, faces=0)  # a Partou photo: never in the queue
    server.asset("a7", "sercan", t(9), HOME, faces=0)  # an old name tag, not committed: asked again
    TagApi.tags = {"rule/face_recognition/committed": {"a3"}, "source/partou": {"a6"},
                   "rule/face_recognition/kaan": {"a7"}}
    await manager._ensure_users()
    await run_rules(manager)
    assert set(manager._queues["face"]) == {"a2", "a4", "v1", "a7"}  # a3 committed, a6 (Partou) out
    run = load_rules(hass)["face"]["run"]["recognize"]
    # looking at a photo and passing on: Save commits it with no name (no face)
    await set_person(manager, run, "face", "a4", "Kaan", True)
    manager._state["face_sessions"]["face"]["visited"].append("a2")
    assert await commit_session(manager, run, "face") == {"written": 2, "failed": 0, "total": 2}
    assert TagApi.tags["rule/face_recognition/committed"] == {"a3", "a2", "a4"}
    assert TagApi.tags["rule/face_recognition/kaan"] == {"a7", "a4"}
    await run_rules(manager)
    assert set(manager._queues["face"]) == {"v1", "a7"}  # the committed ones do not come back
    # Sync never removes a tag: an old `none` on a photo stays
    server.asset("a5", "sercan", t(6), HOME, faces=1)
    TagApi.tags["rule/face_recognition/none"] = {"a5"}
    before = {k: set(v) for k, v in TagApi.tags.items()}
    await run_rules(manager)
    assert {k: set(v) for k, v in TagApi.tags.items()} == before


async def test_commit_reports_partial_failure_and_keeps_failed(rules_setup, hass) -> None:
    from custom_components.gungors.immich_ui import commit_session, load_rules

    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(MERGED_YAML)
    server.asset("a2", "sercan", t(2), HOME, faces=0)
    await manager._ensure_users()
    run = load_rules(hass)["face"]["run"]["recognize"]
    manager._state["face_sessions"] = {"face": {"position": "a2", "visited": ["a2", "gone"]}}
    assert await commit_session(manager, run, "face") == {"written": 1, "failed": 1, "total": 2}
    assert manager._state["face_sessions"]["face"]["visited"] == ["gone"]  # retried at the next Save


async def test_upload_scans_videos_before_the_rules_once(video_setup, monkeypatch) -> None:
    manager, server = video_setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    order: list[str] = []

    async def fake_videos(self_=None):
        order.append("scan")
        return {"bekleyen": 0}

    async def fake_run(force: bool = False, scan_videos: bool = True, only_new: bool = False) -> None:
        order.append(f"run scan_videos={scan_videos}")
        manager._uploads = 0

    async def fake_scan(*a, **k):
        order.append("scan")
        manager._video_summary = {}

    monkeypatch.setattr(manager, "_scan_videos_first", fake_scan)
    monkeypatch.setattr(manager, "async_run", fake_run)
    monkeypatch.setattr("custom_components.gungors.immich.NEW_MAX", -1)  # always a full run
    server.queue_states = [False] * 10
    await manager._async_webhook(manager.hass, "id", None)
    await manager._waiter
    assert order == ["scan", "run scan_videos=False"]  # the ML results first, rules once, no second scan
    assert manager._upload["kuyruk"] == "boş"
    manager._stop_upload()


async def test_scan_before_the_rules_does_not_run_the_rules_itself(video_setup, monkeypatch) -> None:
    manager, server = video_setup
    tagged: list[bool] = []

    async def no_videos():
        return {"bekleyen": 0}

    async def fake_tag():
        tagged.append(True)

    monkeypatch.setattr(manager, "_run_videos", no_videos)
    monkeypatch.setattr(manager, "_tag_scanned_videos", fake_tag)
    await manager._scan_videos_first()
    assert tagged == []  # the run after the scan runs the rules once
    await manager._video_worker()  # the plain background scan still re-runs them
    assert tagged == [True]


async def test_tagged_webhook_takes_a_committed_photo_off_the_queue_without_a_run(rules_setup, hass) -> None:
    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(MERGED_YAML)
    manager._queues["face"] = {"a1": "x", "a2": "y"}
    manager._state["face_sessions"] = {"face": {"position": "a1", "visited": ["a1", "a2"]}}
    runs: list[int] = []

    async def fake_run(force: bool = False, scan_videos: bool = True, only_new: bool = False) -> None:
        runs.append(1)

    manager.async_run = fake_run

    class Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body

    tagged = {"trigger": "AssetTagged", "type": "AssetV1",
              "data": {"asset": {"id": "a1", "tags": [{"id": "t", "value": "rule/face_recognition/committed"}]}}}
    await manager._async_webhook(hass, "id", Req(tagged))
    assert set(manager._queues["face"]) == {"a2"} and manager._state["face_sessions"]["face"]["visited"] == ["a2"]
    # a photo tagged with something else stays; no run is started either way
    other = {"trigger": "AssetTagged", "data": {"asset": {"id": "a2", "tags": [{"value": "holiday"}]}}}
    await manager._async_webhook(hass, "id", Req(other))
    assert set(manager._queues["face"]) == {"a2"}
    assert runs == [] and manager._uploads == 0 and manager._waiter is None


async def test_album_class_shares_with_named_immich_users_and_no_album_without_it(
    rules_setup, hass, monkeypatch
) -> None:
    from tests.conftest import ORIG_ALBUM_SHARE

    manager, _ = rules_setup
    monkeypatch.setattr(ImmichManager, "album_share", ORIG_ALBUM_SHARE)
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write("""
rules:
  face:
    name: Yüz
    album: {share: [Melike, halil, nobody]}
  trip:
    name: Gezi
""")
    manager._user_ids = {manager.owner: "u-sercan"}
    me = "u-sercan"

    async def users():
        return [{"id": me, "name": "Sercan G", "email": "s@x"},
                {"id": "u-melike", "name": "Melike Gungor", "email": "m@x"},
                {"id": "u-halil", "name": "H", "email": "halil@x"}]

    monkeypatch.setattr(manager._apis[manager.owner], "request",
                        lambda method, path, **kw: users(), raising=False)
    manager._immich_users = None
    assert await manager.album_share("face") == ["u-melike", "u-halil"]
    assert await manager.album_share("trip") is None


async def test_saved_share_lists_win_over_the_yaml_default(rules_setup, hass, monkeypatch) -> None:
    from tests.conftest import ORIG_ALBUM_SHARE

    manager, _ = rules_setup
    monkeypatch.setattr(ImmichManager, "album_share", ORIG_ALBUM_SHARE)
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write("""
rules:
  face:
    name: Yüz
    album: {share: [melike]}
  daily:
    name: Günlük
    album: {share: [melike]}
""")
    manager._user_ids = {manager.owner: "u-sercan"}
    manager._immich_users = [{"id": "u-sercan", "name": "Sercan"}, {"id": "u-melike", "name": "Melike"},
                             {"id": "u-halil", "name": "halil"}]
    saved = {"daily": {"share": ["halil"]},
             "face": {"people": [{"name": "kaan", "share": ["halil", "melike"]}, {"name": "x"}]}}
    monkeypatch.setattr(manager, "saved_settings", lambda rid: saved.get(rid, {}))
    assert await manager.album_share("daily") == ["u-halil"]
    assert await manager.album_share("face", "Kaan") == ["u-halil", "u-melike"]
    assert await manager.album_share("face", "x") == ["u-melike"]  # no list saved: the YAML default


def test_daily_items_saved_list_wins_and_old_settings_become_the_partou_item() -> None:
    from custom_components.gungors.immich import daily_items

    default = {"source": "partou", "prefix": "kaan"}
    off = {"overrides_album": False}
    assert daily_items({}, default) == [{"source": "partou", "prefix": "kaan", **off}]
    assert daily_items({"prefix": "baby", "share": ["x"]}, default) == [
        {"source": "partou", "prefix": "baby", "share": ["x"], **off}]
    items = [{"source": "partou", "prefix": "a"}, {"source": "other", "prefix": "b", "share": []}]
    assert daily_items({"items": items, "prefix": "old"}, default) == [{**i, **off} for i in items]


def test_daily_items_overrides_album_is_per_item_and_the_default_covers_its_own_source() -> None:
    from custom_components.gungors.immich import daily_items

    default = {"source": "partou", "prefix": "kaan", "overrides_album": True}
    assert daily_items({}, default)[0]["overrides_album"] is True
    items = [{"source": "partou", "prefix": "a"}, {"source": "partou", "prefix": "b", "overrides_album": False},
             {"source": "other", "prefix": "c"}]
    assert [i["overrides_album"] for i in daily_items({"items": items}, default)] == [True, False, False]


NEW_ROUND_YAML = """
rules:
  face:
    name: Yüz
    album: {share: []}
    dashboard: null
    run:
      recognize:
        faceless: true
        person_tag: rule/face/by_person/
        committed: rule/face/committed
        exclude: {sources: [partou]}
"""


class _Request:
    def __init__(self, data: dict) -> None:
        self.data = data

    async def json(self) -> dict:
        return self.data


def _upload(asset_id: str) -> _Request:
    return _Request({"type": "AssetMetadataExtraction", "trigger": "AssetMetadataExtraction",
                     "data": {"id": asset_id, "tags": []}})


async def _round(manager, *asset_ids: str) -> None:
    for aid in asset_ids:
        await manager._async_webhook(manager.hass, "id", _upload(aid))
    await manager._waiter


async def test_full_run_puts_the_photos_named_by_hand_into_the_person_album(rules_setup, hass) -> None:
    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("seen", "sercan", t(1), HOME, people={"pk"}, faces=1)  # Immich knows Kaan here
    server.asset("named", "sercan", t(2), HOME, faces=0)                # named by hand on the page
    server.asset("other", "sercan", t(3), HOME, faces=0)
    TagApi.tags["rule/face/by_person/kaan"] = {"named"}
    await manager.async_run(force=True)
    assert album_named(server, "Kaan")["_assets"] == {"seen", "named"}
    for album in list(server.albums):  # the albums are deleted and made again by the next Sync
        del server.albums[album]
    manager._state["added"].clear()
    await manager.async_run(force=True)
    assert album_named(server, "Kaan")["_assets"] == {"seen", "named"}


async def test_faces_only_run_makes_only_the_face_queue_again(rules_setup, hass, monkeypatch) -> None:
    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("old", "sercan", t(1), HOME, faces=0)
    await manager.async_run(force=True)
    assert set(manager._queues["face"]) == {"old"}
    people_before = manager.summary["people"]
    server.asset("late", "sercan", t(2), HOME, faces=0)  # appeared without a webhook
    called: list[str] = []
    monkeypatch.setattr(type(manager), "_run_trips", lambda self: called.append("trips"))
    monkeypatch.setattr(type(manager), "_run_people", lambda self, scope=None: called.append("people"))
    await manager.async_run(faces_only=True)
    assert set(manager._queues["face"]) == {"old", "late"} and called == []
    assert manager.summary["people"] == people_before and manager.summary["yüz_yenileme"]["süre"] >= 0
    assert manager._running is False and manager.status == "tamam"


async def test_upload_round_processes_only_the_new_assets(rules_setup, hass, monkeypatch) -> None:
    manager, server = rules_setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("old", "sercan", t(1), HOME, faces=0)
    await manager.async_run(force=True)  # full: the face queue is built
    assert set(manager._queues["face"]) == {"old"}
    bodies: list[dict] = []
    orig = TagApi.search

    async def spy(self, body):
        bodies.append(body)
        return await orig(self, body)

    monkeypatch.setattr(TagApi, "search", spy)
    server.asset("n1", "sercan", t(2), HOME, people={"pk"}, faces=1)  # Kaan's face
    server.asset("n2", "sercan", t(3), HOME, faces=0)                 # no face
    server.asset("n3", "sercan", t(4), HOME, faces=0)
    TagApi.tags["rule/face/committed"] = {"n3"}                        # already answered
    await _round(manager, "n1", "n2", "n3")
    assert set(manager._queues["face"]) == {"old", "n2"}               # added, not rebuilt
    kaan = album_named(server, "Kaan")["_assets"]  # (this fake search ignores personIds: `old` is in too)
    assert "n1" in kaan and not kaan & {"n2", "n3"}
    assert manager.summary["mod"] == "yeni" and manager.summary["yeni"] == 3
    assert manager.summary["rules"]["face"] == {"yeni": 1, "aday": 2}
    assert "toplam" in manager.summary["süre"] and "kurallar" in manager.summary["süre"]
    # no library search, no search per person: only the asset reads (and the tag lists)
    assert not any(b in ({}, {"withPeople": True}) or "personIds" in b for b in bodies)
    assert manager.status == "tamam"
    manager._stop_upload()


async def test_round_judges_an_asset_again_and_repairs_a_deleted_trip_album(rules_setup, hass, monkeypatch) -> None:
    manager, server = rules_setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    server.people["sercan"] = [{"id": "pk", "name": "Kaan"}]
    server.asset("old", "sercan", t(1), HOME, faces=0)
    for day in range(1, 5):
        server.asset(f"a{day}", "sercan", t(day), ANTALYA, country="Turkey", state="Antalya")
    server.asset("h", "sercan", t(6), HOME)
    await manager.async_run(force=True)
    assert "old" in manager._queues["face"]
    album = album_named(server, "antalya_2025")
    del server.albums[album["id"]]
    server.assets["old"]["_people"] = {"pk"}  # Immich recognised Kaan on it later
    await _round(manager, "old")
    assert manager.summary["mod"] == "yeni"
    assert "old" not in manager._queues["face"]  # judged again: it left the queue
    assert album_named(server, "antalya_2025")["_assets"] == {"a1", "a2", "a3", "a4"}  # the album is back
    manager._stop_upload()


async def test_full_run_forgets_the_scan_of_a_gone_or_hidden_video(rules_setup, hass, monkeypatch) -> None:
    manager, server = rules_setup
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    server.asset("v", "sercan", t(1), HOME, kind="VIDEO")
    server.asset("hid", "sercan", t(2), HOME, kind="VIDEO", visibility="hidden")
    manager._state["videos"].update({
        "v": {"u": "sercan", "faces": 1}, "hid": {"u": "sercan", "faces": 1}, "gone": {"u": "sercan", "faces": 1},
    })
    await manager.async_run(force=True)
    assert set(manager._state["videos"]) == {"v"}
    assert manager.summary["rules"]["face"]["video kaydı silindi"] == 2


async def test_upload_round_is_the_full_run_on_fewer_assets(rules_setup, hass, monkeypatch) -> None:
    manager, server = rules_setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    modes: list[str] = []
    orig = manager.async_run

    async def run(force=False, scan_videos=True, only_new=False):
        await orig(force=force, scan_videos=scan_videos, only_new=only_new)
        modes.append(manager.summary["mod"])

    monkeypatch.setattr(manager, "async_run", run)
    # 1) no full run has been made yet (HA just started): the round is a full run
    server.asset("a", "sercan", t(1), HOME, faces=0)
    await _round(manager, "a")
    assert modes == ["tam"] and set(manager._queues["face"]) == {"a"}
    # 2) a video is just another new asset
    server.asset("v", "sercan", t(2), HOME, kind="VIDEO", faces=1)
    await _round(manager, "v")
    assert modes == ["tam", "yeni"]
    # 3) an image: only it is judged, the queue keeps the other entries
    server.asset("b", "sercan", t(3), HOME, faces=0)
    await _round(manager, "b")
    assert modes == ["tam", "yeni", "yeni"] and set(manager._queues["face"]) == {"a", "b"}
    # 3b) the hidden video half of a motion photo: nothing to do
    server.asset("half", "sercan", t(3), HOME, kind="VIDEO", visibility="hidden")
    await _round(manager, "half")
    assert modes[-1] == "yeni" and manager.summary["yeni"] == 0
    # 4) too many: a full run
    monkeypatch.setattr("custom_components.gungors.immich.NEW_MAX", 1)
    server.asset("c", "sercan", t(4), HOME, faces=0)
    server.asset("d", "sercan", t(5), HOME, faces=0)
    await _round(manager, "c", "d")
    assert modes[-1] == "tam"
    manager._stop_upload()


async def test_upload_without_an_asset_id_looks_at_what_changed(rules_setup, hass, monkeypatch) -> None:
    manager, server = rules_setup
    monkeypatch.setattr("custom_components.gungors.immich.QUEUE_POLL", 0)
    open(hass.config.path("gungors/immich_rules.yaml"), "w").write(NEW_ROUND_YAML)
    await manager.async_run(force=True)
    server.asset("n", "sercan", t(2), HOME, faces=0)
    await manager._async_webhook(manager.hass, "id", _Request({"trigger": "AssetMetadataExtraction", "data": {}}))
    await manager._waiter
    assert manager.summary["mod"] == "yeni" and set(manager._queues["face"]) == {"n"}
    manager._stop_upload()
