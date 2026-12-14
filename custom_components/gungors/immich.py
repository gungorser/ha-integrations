"""Immich albums: person albums, trip albums, Partou uploads and video faces (`gungors: immich:`).

```yaml
gungors:
  immich:
    url: https://foto.example.org
    users:                      # one Immich API key per user (faces are per user)
      sercan: !secret immich_api_sercan
      melike: !secret immich_api_melike
    owner: sercan               # owns the shared albums; the others are editors
    people: {Kaan: Kaan}        # person name in Immich -> album name
    trips:
      distance_km: 50           # farther from home (zone.home) = away
      detail: {turkey: state, turkiye: state, netherlands: city}
      names: {spain: ispanya}   # country -> name (over the built-in Turkish names)
      min_days: {netherlands: 2}  # shorter trips mostly in that country are no trips
    videos:                     # faces on several video frames (video_faces.py)
      ml_url: http://immich-machine-learning:3003
      match: 0.5                # similarity -> person album (default; `scores` per person wins)
      maybe: 0                  # lower end of the unsure band (0: none)
      scores: {Kaan: {min: 0.4, max: 0.5}}  # >= max: person album; min..max: recognition page
    partou:                     # daycare photos -> Immich (partou.py)
      username: !secret partou_email
      password: !secret partou_password
      albums: {Kaan: kaan_partou}  # Partou first name -> album prefix (default: <name>_partou)
      after: "18:00"            # once a day from this local time (and on gungors.immich_run)
```

Partou: new items of each child's Partou album are uploaded to the owner's library, once,
into monthly albums `kaan_partou_mart_2026` (capture month). This writes in every mode but
`Kapalı` (also in `Deneme`); the uploads stay out of the person and trip rules.

There is no mode switch any more (`select.immich` went away in 3.13.0): the rules always write;
run them with `button.immich_sync` or `gungors.immich_run`. The rules of `immich_rules.yaml`
(immich_ui.py) run after these; the old faceless rule is gone (4.5.0).
A run every `scan_interval` seconds (600; 0 = no timer) and on `button.immich_sync`
or `gungors.immich_run`:

- People: every asset with the named person (in each user's own library) goes to
  the person's album.
- Trips: per user, a trip starts at the first photo farther than `distance_km`
  from home and ends at the next photo taken at home; days without photos in
  between do not matter, up to `max_gap_days` (10) without photos. Photos without
  GPS between its first and last away photo (with a camera make: no screenshots)
  belong to it too. Trips (of any user) less than `max_gap_days` apart are one trip.
  A trip with fewer than `min_assets` (3) photos is no trip. Album name: every
  place in visit order + start year, ascii lowercase (`ankara_samsun_2024`,
  `ispanya_fransa_2023`; `_2` on a clash). The place is the `detail` field (state
  or city) for the countries listed there, else the country's Turkish name; a trip
  in more than one country (`home_country` not counted) is named by its countries.
  A place or country with less than `name_min_share` (10 %) of the photos or
  a country with fewer than `name_min_photos` (2) photos (a stopover) is left out of the name.
  An open trip's album is renamed once it closes if the
  name changed and nobody renamed it meanwhile.
- `share_albums: true`: every album a user owns (also ones made by hand or by the
  phone app) is shared with the other users as editors; the old faceless albums stay
  private.
- Videos (`videos: ml_url:`): faces on several frames of each video, scored against reference
  faces of each person through Immich's machine-learning server (`video_faces.py`); a few
  videos per run.
- An asset is added to an album once: one removed by hand is not added again.
- `on_upload: true`: an Immich workflow `gungors` per user (trigger AssetMetadataExtraction,
  step webhook) posts to an HA webhook; gungors runs as soon as the Immich
  queues up to face recognition are empty (workflows fire before faces are known).
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
import datetime
import time
import logging
import asyncio
import math
import os
import re
import shutil
import tempfile
import unicodedata
from typing import Any

import aiohttp
import voluptuous as vol

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .partou import DEFAULT_URL as PARTOU_URL, PartouApi, PartouError, exif_time, file_name, item_day
from .video_faces import MlApi, MlError, best_score, extract_frame, face_box, ffmpeg_command, frame_times, parse_duration, pick_face

_LOGGER = logging.getLogger(__name__)

CONF_IMMICH = "immich"
DATA_IMMICH = "immich"
SIGNAL_UPDATE = f"{DOMAIN}_immich_update"

MODE_OFF = "Kapalı"
MODE_DRY = "Deneme"
MODE_ALBUM = "Albüm"
MODE_TRASH = "Albüm + çöp"  # before 1.21.0; restored as MODE_ALBUM (faceless actions decide now)
MODES = [MODE_OFF, MODE_DRY, MODE_ALBUM]
OLD_FACELESS_ALBUM = "check_before_delete"  # the faceless album before 1.25.0 (stays private)
# Run on upload (`on_upload`): an Immich workflow per user posts to an HA webhook.
WORKFLOW_NAME = "gungors"
WORKFLOW_TRIGGER = "AssetMetadataExtraction"  # after EXIF (GPS for trips), before faces
WORKFLOW_STEP = "immich-plugin-core#webhook"
WORKFLOW_TAGGED_NAME = "gungors-tagged"  # second workflow per user: a tag was added in Immich
WORKFLOW_TAGGED_TRIGGER = "AssetTagged"
PARTOU_CHECK = 600  # seconds between looks at whether a source is due
PARTOU_ROWS = 25  # lines of the Partou comparison in the summary
NEW_MAX = 500  # more new assets than this in one round: a full run
QUEUE_POLL = 5  # s between queue checks while waiting for the queues of an upload
QUEUE_WAIT_MAX = datetime.timedelta(minutes=30)  # then run anyway; the timer catches the rest
QUEUE_UNREADABLE_WAIT = 600  # s to wait instead when the queues are not readable
# Upload -> EXIF -> thumbnails -> face detection -> face recognition: all empty = faces known.
PIPELINE_QUEUES = ("metadataExtraction", "thumbnailGeneration", "faceDetection", "facialRecognition")
MONTHS = ["ocak", "subat", "mart", "nisan", "mayis", "haziran", "temmuz", "agustos", "eylul",
          "ekim", "kasim", "aralik"]

PAGE_SIZE = 1000
VIDEO_MATCH = 0.5        # cosine similarity a video face needs to count as the person
REFS_PER_RUN = 12        # reference faces made per run (one model call each)
VIDEO_BATCH = 10         # videos between album updates of the background scan
VIDEO_TRIES = 3          # a video that fails this often is left out
VIDEO_SCAN_VERSION = 2   # 1.30.0 read Immich 3 durations (ms) as seconds: no frames, rescan
ML_PAUSE = 1.0           # seconds between model calls: the ML server shares one CPU
ADD_CHUNK = 500
FULL_SCAN_EVERY = datetime.timedelta(hours=24)
INCREMENTAL_MARGIN = datetime.timedelta(hours=1)

# English country name (slug) -> Turkish album name.
COUNTRY_NAMES = {
    "albania": "arnavutluk", "austria": "avusturya", "belgium": "belcika",
    "bosnia_and_herzegovina": "bosna_hersek", "bulgaria": "bulgaristan",
    "croatia": "hirvatistan", "cyprus": "kibris", "czechia": "cekya", "denmark": "danimarka", "egypt": "misir",
    "finland": "finlandiya", "france": "fransa", "georgia": "gurcistan",
    "germany": "almanya", "greece": "yunanistan", "hungary": "macaristan",
    "iceland": "izlanda", "ireland": "irlanda", "italy": "italya", "japan": "japonya",
    "luxembourg": "luksemburg", "malta": "malta", "montenegro": "karadag",
    "morocco": "fas", "netherlands": "hollanda",
    "norway": "norvec", "poland": "polonya", "portugal": "portekiz",
    "romania": "romanya", "serbia": "sirbistan", "slovenia": "slovenya",
    "slovakia": "slovakya", "spain": "ispanya", "sweden": "isvec",
    "switzerland": "isvicre", "thailand": "tayland", "turkey": "turkiye", "united_arab_emirates": "bae", "united_kingdom": "ingiltere",
    "united_states": "abd",
}
DEFAULT_DETAIL = {"turkey": "state", "netherlands": "city"}

TURKISH = str.maketrans({"ı": "i", "İ": "i", "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g",
                         "ç": "c", "Ç": "c", "ö": "o", "Ö": "o", "ü": "u", "Ü": "u"})


def slug(text: str) -> str:
    """Ascii lowercase with `_`: `Türkiye` -> `turkiye`, `Den Haag` -> `den_haag`."""
    text = unicodedata.normalize("NFKD", text.translate(TURKISH))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


COUNTRY_ALIASES = {"turkiye": "turkey", "republic_of_turkiye": "turkey",
                   "czech_republic": "czechia", "united_states_of_america": "united_states"}


def country_key(name: str) -> str:
    """One key per country: `The Netherlands` -> `netherlands`, `Türkiye` -> `turkey`."""
    key = slug(name).removeprefix("the_")
    return COUNTRY_ALIASES.get(key, key)


def _slug_keys(value: Any) -> dict[str, str]:
    return {country_key(str(k)): str(v) for k, v in (value or {}).items()}


IMMICH_SCHEMA = vol.Schema(
    {
        vol.Required("url"): cv.url,
        vol.Required("users"): vol.All({cv.string: cv.string}, vol.Length(min=1)),
        vol.Optional("owner"): cv.string,
        vol.Optional("scan_interval"): vol.Coerce(int),  # obsolete (4.31.0): ignored
        vol.Optional("people", default={}): {cv.string: cv.string},
        vol.Optional("share_albums"): cv.boolean,  # obsolete (4.31.0): a rule's `album: share` decides
        vol.Optional("on_upload"): cv.boolean,  # obsolete (4.31.0): the webhook is always on
        vol.Optional("trips", default={}): vol.Schema(
            {
                vol.Optional("distance_km", default=50): vol.Coerce(float),
                vol.Optional("max_gap_days", default=10): vol.Coerce(float),
                vol.Optional("name_min_share", default=0.1): vol.All(
                    vol.Coerce(float), vol.Range(min=0, max=1)
                ),
                vol.Optional("name_min_photos", default=2): vol.All(
                    vol.Coerce(int), vol.Range(min=1)
                ),
                vol.Optional("min_assets", default=3): vol.All(vol.Coerce(int), vol.Range(min=1)),
                vol.Optional("home_country", default="netherlands"): vol.All(cv.string, country_key),
                vol.Optional("detail", default={}): vol.All(
                    {cv.string: vol.In(["city", "state"])}, _slug_keys
                ),
                vol.Optional("names", default={}): vol.All({cv.string: cv.string}, _slug_keys),
                vol.Optional("min_days", default={}): vol.All(
                    {cv.string: vol.All(vol.Coerce(int), vol.Range(min=1))},
                    lambda v: {country_key(str(k)): n for k, n in v.items()},
                ),
            }
        ),
        vol.Optional("partou"): vol.Schema(
            {
                vol.Optional("url", default=PARTOU_URL): cv.url,
                vol.Required("username"): cv.string,
                vol.Required("password"): cv.string,
                vol.Optional("albums", default={}): {cv.string: cv.string},
                vol.Optional("after"): object,  # obsolete (4.31.0), see `every`
                # how often the portal is pulled (seconds); the timer only pulls sources
                vol.Optional("every", default=86400): vol.All(vol.Coerce(int), vol.Range(min=300)),
                # the portal is the truth: a fetch repairs what is missing in Immich (absent: the YAML default)
                vol.Optional("overrides_source"): cv.boolean,
            }
        ),
        vol.Optional("videos", default={}): vol.Schema(
            {
                vol.Optional("ml_url"): cv.url,  # empty: no video face scan
                vol.Optional("per_run"): vol.Coerce(int),  # before 1.33.0; unused
                vol.Optional("frames", default=10): vol.All(vol.Coerce(int), vol.Range(min=1)),
                vol.Optional("every", default=3.0): vol.All(vol.Coerce(float), vol.Range(min=0.5)),
                vol.Optional("match", default=VIDEO_MATCH): vol.All(
                    vol.Coerce(float), vol.Range(min=0, max=1)
                ),
                vol.Optional("maybe", default=0.0): vol.All(
                    vol.Coerce(float), vol.Range(min=0, max=1)
                ),
                # per person: `max` and over = the person (album), `min` up to `max` = unsure (the
                # recognition rule's page asks); under `min` = not the person
                vol.Optional("scores", default={}): {
                    cv.string: vol.Schema({
                        vol.Optional("min", default=0.3): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
                        vol.Optional("max", default=0.5): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
                    })
                },
                vol.Optional("ref_per_month", default=3): vol.All(
                    vol.Coerce(int), vol.Range(min=1)
                ),
                vol.Optional("ref_days", default=120): vol.Coerce(float),
                vol.Optional("max_mb", default=500): vol.Coerce(float),
            }
        ),
        # the old faceless rule is gone (4.5.0, replaced by the `face` rule of immich_rules.yaml);
        # a stored `faceless:` is still accepted and ignored
        vol.Optional("faceless"): dict,
    }
)


# --- pure logic ----------------------------------------------------------------------------------


def person_band(videos: dict[str, Any], person: str) -> tuple[float, float]:
    """(min, max) video score band of a person: its `scores` entry, else the old `maybe`/`match`
    (`maybe` 0: no band)."""
    entry = (videos.get("scores") or {}).get(person)
    if entry is not None:
        return entry["min"], entry["max"]
    match = videos.get("match", VIDEO_MATCH)
    return (videos.get("maybe") or match), match


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, a)))


@dataclass(frozen=True)
class Point:
    """One asset as the trip logic needs it."""

    id: str
    user: str
    time: datetime.datetime  # UTC capture time
    year: int  # local capture year
    lat: float | None = None
    lon: float | None = None
    country: str | None = None
    state: str | None = None
    city: str | None = None
    camera: bool = False  # has a camera make (screenshots have none)
    uploaded: datetime.datetime | None = None  # upload time (faceless rule)
    image: bool = True


@dataclass
class Trip:
    """A trip: from the first away photo to the last one before coming home."""

    start: datetime.datetime
    end: datetime.datetime  # last away photo
    closed: bool
    year: int
    assets: dict[str, set[str]] = field(default_factory=dict)  # user -> asset ids
    stops: list[tuple[datetime.datetime, str, str | None]] = field(default_factory=list)
    countries: Counter = field(default_factory=Counter)
    home: set[str] = field(default_factory=set)  # users whose part ended at home

    @property
    def days(self) -> int:
        """Calendar days from the first to the last away photo."""
        return (self.end.date() - self.start.date()).days + 1

    def all_assets(self) -> set[str]:
        return set().union(*self.assets.values()) if self.assets else set()


def place_of(point: Point, detail: dict[str, str], names: dict[str, str]) -> str | None:
    """`state`/`city` for the countries in `detail`, else the country's (Turkish) name."""
    if not point.country:
        return None
    country = country_key(point.country)
    field_name = detail.get(country)
    if field_name:
        value = getattr(point, field_name) or point.city or point.state
        if value:
            return slug(value)
    return slug(names.get(country) or COUNTRY_NAMES.get(country) or country)


def find_trips(
    points: Iterable[Point],
    home: tuple[float, float],
    away_km: float,
    detail: dict[str, str],
    names: dict[str, str],
    min_days: dict[str, int] | None = None,
    max_gap_days: float = 10,
    min_assets: int = 1,
) -> list[Trip]:
    """Trips per user, then trips less than `max_gap_days` apart merged.

    A user's trip also ends (before a photo at home) when the next away photo comes
    more than `max_gap_days` later: few photos at home carry GPS, so two trips
    months apart would join otherwise.

    `min_days` {country slug: days}: a trip mostly in that country that is shorter
    is not a trip (day trips inside the home country). A trip with fewer than
    `min_assets` assets is not a trip either.
    """

    def apart(a: datetime.datetime, b: datetime.datetime) -> bool:
        """More than `max_gap_days` calendar days from `a` to `b`."""
        return (b.date() - a.date()).days > max_gap_days
    by_user: dict[str, list[Point]] = {}
    for point in points:
        by_user.setdefault(point.user, []).append(point)

    trips: list[Trip] = []
    for user, user_points in by_user.items():
        user_points.sort(key=lambda p: p.time)
        user_trips: list[Trip] = []
        current: Trip | None = None
        for point in user_points:
            if point.lat is None or point.lon is None:
                continue
            away = distance_km(home[0], home[1], point.lat, point.lon) > away_km
            if away and current is not None:
                if apart(current.end, point.time):
                    current.closed = True
                    current = None
            if away:
                if current is None:
                    current = Trip(point.time, point.time, False, point.year)
                    user_trips.append(current)
                current.end = point.time
                current.assets.setdefault(user, set()).add(point.id)
                country = country_key(point.country) if point.country else None
                place = place_of(point, detail, names)
                if place:
                    current.stops.append((point.time, place, country))
                if country:
                    current.countries[country] += 1
            elif current is not None:
                current.closed = True
                current.home.add(user)
                current = None
        # Photos without GPS taken during a trip (camera photos only).
        for point in user_points:
            if point.lat is not None or not point.camera:
                continue
            for trip in user_trips:
                if trip.start <= point.time <= trip.end:
                    trip.assets[user].add(point.id)
                    break
        trips.extend(user_trips)

    trips.sort(key=lambda t: t.start)
    merged: list[Trip] = []
    for trip in trips:
        last = merged[-1] if merged else None
        # Less than `max_gap_days` apart: the same trip, unless a user of this trip
        # came home in between (a day apart at most always merges).
        if last is not None and (
            trip.start <= last.end + datetime.timedelta(days=1)
            or (not apart(last.end, trip.start) and not last.home & set(trip.assets))
        ):
            last.end = max(last.end, trip.end)
            last.closed = last.closed and trip.closed
            for user, ids in trip.assets.items():
                last.assets.setdefault(user, set()).update(ids)
            last.home |= trip.home
            last.stops = sorted(last.stops + trip.stops, key=lambda s: s[0])
            last.countries.update(trip.countries)
        else:
            merged.append(trip)
    min_days = min_days or {}
    return [
        trip
        for trip in merged
        if len(trip.all_assets()) >= min_assets
        and (
            not trip.countries
            or trip.days >= min_days.get(trip.countries.most_common(1)[0][0], 1)
        )
    ]


def trip_base_name(
    trip: Trip,
    names: dict[str, str] | None = None,
    home_country: str | None = None,
    min_share: float = 0.0,
    min_photos: int = 1,
) -> str:
    """Every place in visit order + start year (`ankara_samsun_2024`).

    A trip in more than one country (the home country not counted) is named by
    its countries instead (`ispanya_fransa_almanya_2023`); `gezi` when no place
    is known. A place or country with less than `min_share` of the trip's photos
    (a stopover) is left out of the name, and so is a country with fewer than
    `min_photos` photos; every city of the trip's one country stays.
    """
    names = names or {}

    def kept(keys: list[str], least: int = 1) -> list[str]:
        counts = Counter(keys)
        order = list(dict.fromkeys(keys))
        big = [k for k in order if counts[k] >= max(least, min_share * len(keys))]
        return big or [counts.most_common(1)[0][0]] if order else []

    countries = kept([c for _, _, c in trip.stops if c and c != home_country], min_photos)
    if len(countries) > 1:
        parts = [slug(names.get(c) or COUNTRY_NAMES.get(c) or c) for c in countries]
    else:
        parts = kept(
            [p for _, p, c in trip.stops if not countries or c is None or c == countries[0]]
        )
    return f"{'_'.join(parts) or 'gezi'}_{trip.year}"


def unique_name(base: str, taken: set[str]) -> str:
    """`base`, or `base_2`, `base_3`, ... when taken."""
    if base not in taken:
        return base
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    return f"{base}_{n}"


def _parse_time(value: str | None) -> datetime.datetime | None:
    return dt_util.parse_datetime(value) if value else None


def point_from_asset(user: str, asset: dict[str, Any]) -> Point | None:
    """Asset JSON (with exifInfo) -> Point; None without a capture time, and for a hidden or locked
    asset (the video half of an Android motion photo lives inside its still: it is no photo of its own)."""
    if asset.get("visibility", "timeline") in ("hidden", "locked"):
        return None
    time = _parse_time(asset.get("fileCreatedAt"))
    if time is None:
        return None
    local = _parse_time(asset.get("localDateTime")) or time
    exif = asset.get("exifInfo") or {}
    lat, lon = exif.get("latitude"), exif.get("longitude")
    if lat is None or lon is None or (lat == 0 and lon == 0):
        lat = lon = None
    return Point(
        id=asset["id"],
        user=user,
        time=dt_util.as_utc(time),
        year=local.year,
        lat=lat,
        lon=lon,
        country=exif.get("country"),
        state=exif.get("state"),
        city=exif.get("city"),
        camera=bool(exif.get("make")),
        uploaded=_parse_time(asset.get("createdAt")),
        image=asset.get("type", "IMAGE") == "IMAGE",
    )


# --- Immich API ----------------------------------------------------------------------------------


class ImmichError(Exception):
    """An Immich API call failed."""


class ImmichApi:
    """Minimal async Immich client for one user's API key."""

    def __init__(
        self, session: aiohttp.ClientSession, url: str, key: str, user: str = ""
    ) -> None:
        self._session = session
        self._user = f"{user}: " if user else ""  # errors name whose key failed
        self._base = url.rstrip("/") + "/api"
        self._headers = {"x-api-key": key, "Accept": "application/json"}

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with self._session.request(
                method,
                self._base + path,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=120),
                **kwargs,
            ) as resp:
                if resp.status >= 400:
                    text = (await resp.text())[:200]
                    raise ImmichError(f"{self._user}{method} {path}: {resp.status} {text}")
                if resp.status == 204:
                    return None
                return await resp.json()
        except aiohttp.ClientError as err:
            raise ImmichError(f"{self._user}{method} {path}: {err}") from err

    def get(self, path: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        """A streaming GET (context manager) for the media proxy (immich_ui.py)."""
        return self._session.get(
            self._base + path, params=params, headers={**self._headers, **(headers or {})},
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=60),
        )

    async def me(self) -> dict[str, Any]:
        return await self.request("GET", "/users/me")

    async def search(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        """All pages of a metadata search."""
        items: list[dict[str, Any]] = []
        body = {"size": PAGE_SIZE, **body}
        while True:
            result = (await self.request("POST", "/search/metadata", json=body))["assets"]
            items.extend(result.get("items") or [])
            if result.get("nextCursor"):
                body = {**body, "cursor": result["nextCursor"]}
                body.pop("page", None)
            elif result.get("nextPage"):
                body = {**body, "page": int(result["nextPage"])}
            else:
                return items

    async def people(self) -> list[dict[str, Any]]:
        people: list[dict[str, Any]] = []
        page = 1
        while True:
            result = await self.request(
                "GET", "/people", params={"withHidden": "true", "size": 1000, "page": page}
            )
            people.extend(result.get("people") or [])
            if not result.get("hasNextPage"):
                return people
            page += 1

    async def albums(self, **params: Any) -> list[dict[str, Any]]:
        return await self.request(
            "GET", "/albums", params={k: str(v).lower() if isinstance(v, bool) else v
                                      for k, v in params.items()}
        )

    async def album(self, album_id: str) -> dict[str, Any] | None:
        try:
            return await self.request(
                "GET", f"/albums/{album_id}", params={"withoutAssets": "true"}
            )
        except ImmichError as err:
            if ": 404" in str(err) or ": 400" in str(err):
                return None
            raise

    async def create_album(self, name: str, user_ids: list[str]) -> dict[str, Any]:
        body: dict[str, Any] = {"albumName": name}
        if user_ids:
            body["albumUsers"] = [{"userId": uid, "role": "editor"} for uid in user_ids]
        return await self.request("POST", "/albums", json=body)

    async def share_album(self, album_id: str, user_ids: list[str]) -> None:
        await self.request(
            "PUT",
            f"/albums/{album_id}/users",
            json={"albumUsers": [{"userId": uid, "role": "editor"} for uid in user_ids]},
        )

    async def rename_album(self, album_id: str, name: str) -> None:
        await self.request("PATCH", f"/albums/{album_id}", json={"albumName": name})

    async def add_to_album(self, album_id: str, ids: list[str]) -> tuple[set[str], int]:
        """Add assets; returns the ids now in the album (added or already there) and how many were really added."""
        done: set[str] = set()
        added = 0
        for i in range(0, len(ids), ADD_CHUNK):
            result = await self.request(
                "PUT", f"/albums/{album_id}/assets", json={"ids": ids[i : i + ADD_CHUNK]}
            )
            for row in result or []:
                if row.get("success") or row.get("error") == "duplicate":
                    done.add(row["id"])
                    added += bool(row.get("success"))
        return done, added

    async def upload(self, data: bytes, name: str, taken: datetime.datetime) -> str:
        """Upload one file (Immich 3 API); returns the asset id, also for a duplicate."""
        form = aiohttp.FormData()
        form.add_field("fileCreatedAt", taken.isoformat())
        form.add_field("fileModifiedAt", taken.isoformat())
        form.add_field("filename", name)
        form.add_field("assetData", data, filename=name,
                       content_type="application/octet-stream")
        result = await self.request("POST", "/assets", data=form)
        return result["id"]

    async def tag_ids(self, names: list[str]) -> dict[str, str]:
        """Tag name (full path, `rule/face/ok`) -> id; missing tags are created."""
        tags = await self.request("PUT", "/tags", json={"tags": names})
        return {t["value"]: t["id"] for t in tags}

    async def tag_assets(self, tag_id: str, ids: list[str]) -> None:
        for start in range(0, len(ids), 500):
            await self.request(
                "PUT", "/tags/assets", json={"assetIds": ids[start:start + 500], "tagIds": [tag_id]}
            )

    async def untag_assets(self, tag_id: str, ids: list[str]) -> None:
        for start in range(0, len(ids), 500):
            await self.request("DELETE", f"/tags/{tag_id}/assets", json={"ids": ids[start:start + 500]})

    async def faces(self, asset_id: str) -> list[dict[str, Any]]:
        return await self.request("GET", "/faces", params={"id": asset_id})

    async def asset_info(self, asset_id: str) -> dict[str, Any]:
        """One asset with its EXIF, people and tags."""
        return await self.request("GET", f"/assets/{asset_id}")

    async def thumbnail(self, asset_id: str) -> bytes:
        """The preview image (JPEG) of an asset."""
        try:
            async with self._session.get(
                f"{self._base}/assets/{asset_id}/thumbnail",
                params={"size": "preview"},
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                if resp.status >= 400:
                    raise ImmichError(f"thumbnail {asset_id}: {resp.status}")
                return await resp.read()
        except aiohttp.ClientError as err:
            raise ImmichError(f"thumbnail {asset_id}: {err}") from err

    async def download(self, asset_id: str, path: str, max_bytes: int, hass: HomeAssistant) -> bool:
        """The original file to `path`; False when it is larger than `max_bytes`."""
        try:
            async with self._session.get(
                f"{self._base}/assets/{asset_id}/original",
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=900),
            ) as resp:
                if resp.status >= 400:
                    raise ImmichError(f"original {asset_id}: {resp.status}")
                if (resp.content_length or 0) > max_bytes:
                    return False
                handle = await hass.async_add_executor_job(open, path, "wb")
                size = 0
                try:
                    async for chunk in resp.content.iter_chunked(1 << 20):
                        size += len(chunk)
                        if size > max_bytes:
                            return False
                        await hass.async_add_executor_job(handle.write, chunk)
                finally:
                    await hass.async_add_executor_job(handle.close)
                return True
        except aiohttp.ClientError as err:
            raise ImmichError(f"original {asset_id}: {err}") from err

    async def trash(self, ids: list[str], force: bool = False) -> None:
        """To the trash; `force` deletes for good."""
        await self.request("DELETE", "/assets", json={"ids": ids, "force": force})

    async def face_queue_busy(self) -> bool | None:
        """True while face detection or recognition (clustering) has jobs; None when not readable."""
        return await self.queues_busy(("faceDetection", "facialRecognition"))

    async def queues_busy(self, names: Iterable[str]) -> bool | None:
        """True while any of these queues has jobs; None when none of them is readable."""
        try:
            queues = await self.request("GET", "/queues")
        except ImmichError:
            return None
        wanted = set(names)
        found = False
        for queue in queues or []:
            if queue.get("name") in wanted:
                found = True
                stats = queue.get("statistics") or {}
                if any(stats.get(k) for k in ("active", "waiting", "delayed", "paused")):
                    return True
        return False if found else None

    async def queue_counts(self) -> dict[str, int] | None:
        """Jobs per Immich queue (active + waiting + delayed); None when not readable."""
        try:
            queues = await self.request("GET", "/queues")
        except ImmichError:
            return None
        counts: dict[str, int] = {}
        for queue in queues or []:
            stats = queue.get("statistics") or {}
            counts[queue.get("name", "?")] = sum(
                int(stats.get(k) or 0) for k in ("active", "waiting", "delayed")
            )
        return counts

    async def workflows(self) -> list[dict[str, Any]]:
        return await self.request("GET", "/workflows") or []

    async def save_workflow(self, workflow_id: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Create the workflow, or update it when `workflow_id` is given."""
        if workflow_id:
            return await self.request("PUT", f"/workflows/{workflow_id}", json=body)
        return await self.request("POST", "/workflows", json=body)


# --- manager -------------------------------------------------------------------------------------


@callback
def async_get_manager(hass: HomeAssistant) -> ImmichManager | None:
    return hass.data.get(DOMAIN, {}).get(DATA_IMMICH)


PARTOU_TAG = "source/partou"  # on every photo and video the Partou source uploaded


OVERRIDES = ("overrides_album",)


def daily_items(saved: dict[str, Any], default: dict[str, Any]) -> list[dict[str, Any]]:
    """The items of the `daily` rule: {source, prefix, share, overrides_album}. Saved `items` win; settings
    saved before 4.32.0 (`prefix`, `source`, `share` of the rule) are the Partou item as they were; else the
    YAML default. `overrides_album` (the item's monthly albums take back what was removed by hand): an item without the flag
    takes the default's when it is the default's source, else off."""
    if isinstance(saved.get("items"), list):
        items = [dict(i) for i in saved["items"] if isinstance(i, dict) and i.get("source")]
    else:
        legacy = {k: saved[k] for k in ("prefix", "source", "share") if saved.get(k) is not None}
        items = [{"source": default["source"], "prefix": default["prefix"], **legacy}]
    for item in items:
        for flag in OVERRIDES:
            if flag not in item:
                item[flag] = item["source"] == default["source"] and bool(default.get(flag))
            item[flag] = bool(item[flag])
    return items


class ImmichManager:
    """Runs the album rules; state in `.storage/gungors.immich`."""

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        self.hass = hass
        self.config = config
        self.mode = MODE_ALBUM  # the album rules always write; Kapalı only after `immich:` is removed
        self.status: str = "başlamadı"
        self.summary: dict[str, Any] = {}
        self._store: Store = Store(hass, 1, f"{DOMAIN}.immich")
        self._state: dict[str, Any] = {}
        self.face_timing: dict[str, Any] = {}  # sub-steps of the last face rule run (seconds, counts)
        self._queues: dict[str, dict[str, str]] = {}  # rule id -> {asset id: capture time}, computed by the rule run
        self._apis: dict[str, ImmichApi] = {}
        self._user_ids: dict[str, str] = {}
        self._accounts: dict[str, str | None] = {}
        self._index: dict[str, dict[str, Point]] = {}
        self._last_full: datetime.datetime | None = None
        self._last_scan: datetime.datetime | None = None
        self._unsub = None
        self._running = False
        self._partou_writing = False  # Partou writes in every mode but `Kapalı`
        self._immich_users: list[dict[str, Any]] | None = None
        self._new_ids: set[str] = set()  # assets of the upload webhooks not processed yet
        self._unknown_uploads = False  # a webhook without an asset id
        self._last_new: datetime.datetime | None = None  # last round of new assets
        # live video scan queue (sensor.immich_video_queue), updated after each video
        self.video_queue: dict[str, Any] = {}
        self._video_summary: dict[str, Any] = {}
        self._video_task: asyncio.Task | None = None
        self._sync_task: asyncio.Task | None = None
        self._failed_this_scan: set[str] = set()  # failed videos wait for the next scan
        # run on upload: webhook -> wait for the Immich queues to empty -> run
        self._webhook_id: str | None = None
        self._waiter: asyncio.Task | None = None
        self._fetching = False  # a source fetch is running
        self._faces_at = -1e9  # monotonic time of the last face queue refresh (`faces_only`)
        self._uploads = 0  # webhook calls since the last run
        self._upload: dict[str, Any] = {}  # on `sensor.immich_processing` as `upload`
        # person -> user -> (Immich person ids, assets with that person); from the people run
        self._people_found: dict[str, dict[str, tuple[list[str], list[dict[str, Any]]]]] = {}

    # lifecycle

    async def async_start(self) -> None:
        self._state = await self._store.async_load() or {}
        for key in ("albums", "added", "partou", "video_refs", "videos"):
            self._state.setdefault(key, {})
        self._state.setdefault("trips", [])
        self._apply_config()
        if isinstance(self._state["partou"].get("_summary"), dict):
            self.summary = {**self.summary, "partou": self._state["partou"]["_summary"]}
        # what came in while HA was down (webhooks are lost then): one Sync when HA is up
        async_at_started(self.hass, self._at_started)

    @callback
    def _at_started(self, _hass: HomeAssistant) -> None:
        self.async_sync(force=False)

    def _apply_config(self) -> None:
        session = async_get_clientsession(self.hass)
        self._stop_upload()
        self._apis = {
            user: ImmichApi(session, self.config["url"], key, user)
            for user, key in self.config["users"].items()
        }
        self._user_ids = {}
        self._accounts = {}
        self._index = {}
        self._last_full = None
        if self._unsub:
            self._unsub()
            self._unsub = None
        self._upload = {}
        self.hass.async_create_background_task(
            self._async_setup_upload(), "gungors immich workflows"
        )
        if not self.config.get("partou"):
            return
        self._unsub = async_track_time_interval(
            self.hass,
            self._async_tick,
            datetime.timedelta(seconds=PARTOU_CHECK),
            name="gungors immich",
        )

    async def async_reconfigure(self, config: dict[str, Any]) -> None:
        self.config = config
        self.mode = MODE_ALBUM  # `immich:` came back after being removed (mode was Kapalı)
        self._apply_config()

    @callback
    def async_stop(self) -> None:
        if self._video_task and not self._video_task.done():
            self._video_task.cancel()
        if self._unsub:
            self._unsub()
            self._unsub = None
        self._stop_upload()

    # run on upload

    @callback
    def _stop_upload(self) -> None:
        if self._webhook_id:
            webhook.async_unregister(self.hass, self._webhook_id)
            self._webhook_id = None
        if self._waiter and not self._waiter.done():
            self._waiter.cancel()
        self._waiter = None

    async def _async_setup_upload(self) -> None:
        """Webhook + one `gungors` workflow per user (on), or the workflows disabled (off)."""
        on = True  # the webhook and the workflows are always on (4.31.0)
        url: str | None = None
        if on:
            webhook_id = self._state.get("webhook_id")
            if not webhook_id:
                webhook_id = self._state["webhook_id"] = webhook.async_generate_id()
                await self._store.async_save(self._state)
            if self._webhook_id != webhook_id:
                webhook.async_register(
                    self.hass, DOMAIN, "gungors immich", webhook_id, self._async_webhook,
                    local_only=True, allowed_methods=["POST", "PUT"],
                )
                self._webhook_id = webhook_id
            try:
                url = webhook.async_generate_url(
                    self.hass, webhook_id, allow_external=False, prefer_external=False
                )
            except NoURLAvailableError:
                self._upload = {"durum": "hata", "hata": "HA'nın iç adresi bulunamadı"}
                self.summary = {**self.summary, "upload": dict(self._upload)}
                self._notify()
                return
        result: dict[str, str] = {}
        workflows: dict[str, str] = self._state.setdefault("workflows", {})
        for user, api in self._apis.items():
            try:
                done = [
                    await self._save_workflow(api, on, url, WORKFLOW_NAME, WORKFLOW_TRIGGER),
                    await self._save_workflow(api, on, url, WORKFLOW_TAGGED_NAME, WORKFLOW_TAGGED_TRIGGER),
                ]
                result[user] = done[0] if done[0] == done[1] else " / ".join(done)
                if on:
                    workflows[user] = result[user]
            except ImmichError as err:
                text = str(err)
                if " 403 " in text:
                    text = "API anahtarında workflow izni yok (workflow.read/create/update)"
                result[user] = f"hata: {text}"
                _LOGGER.warning("Immich workflow for %s: %s", user, err)
        if not on:
            self._state.pop("workflows", None)
        await self._store.async_save(self._state)
        self._upload = {
            "durum": "açık" if on else "kapalı",
            "workflow": result,
            **({"adres": url.split("/api/webhook/")[0]} if url else {}),
        }
        self.summary = {**self.summary, "upload": dict(self._upload)}
        self._notify()

    @staticmethod
    async def _save_workflow(api: ImmichApi, on: bool, url: str | None, name: str, trigger: str) -> str:
        existing = next((w for w in await api.workflows() if w.get("name") == name), None)
        if not on:
            if existing and existing.get("enabled"):
                await api.save_workflow(existing["id"], {"enabled": False})
                return "kapatıldı"
            return "yok" if existing is None else "kapalı"
        body = {
            "trigger": trigger,
            "name": name,
            "description": "Home Assistant gungors: "
            + ("yeni fotoğraflarda albümleri güncelle" if trigger == WORKFLOW_TRIGGER else "elle eklenen etiketleri izle"),
            "enabled": True,
            "steps": [{"method": WORKFLOW_STEP, "config": {"url": url, "method": "POST"}}],
        }
        await api.save_workflow(existing["id"] if existing else None, body)
        return "güncellendi" if existing else "kuruldu"

    async def _async_webhook(
        self, hass: HomeAssistant, webhook_id: str, request: web.Request
    ) -> None:
        """An upload: wait for the Immich queues of the pipeline to empty, then run. A tag added in
        Immich (`AssetTagged`): only the face page's queue is refreshed, nothing is run."""
        payload: dict[str, Any] = {}
        if request is not None:
            try:
                payload = await request.json()
            except ValueError:
                payload = {}
        if payload.get("trigger") == WORKFLOW_TAGGED_TRIGGER:
            await self._on_tagged(payload.get("data") or {})
            return
        self._uploads += 1
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        asset = data.get("asset") if isinstance(data.get("asset"), dict) else data
        if isinstance(asset.get("id"), str):
            self._new_ids.add(asset["id"])
        else:
            self._unknown_uploads = True
        self._upload["son_yükleme"] = dt_util.utcnow().isoformat()
        if self._waiter and not self._waiter.done():
            return  # already waiting; it runs for these uploads too
        self._waiter = hass.async_create_background_task(
            self._async_wait_and_run(), "gungors immich upload run"
        )

    async def _on_tagged(self, data: dict[str, Any]) -> None:
        """A photo got a tag in Immich (by us or by hand): with a `committed` tag it leaves the face
        page's queue (the webhook carries the photo's tags, so no request to Immich)."""
        from .immich_ui import load_rules  # noqa: PLC0415  (immich_ui imports this module)

        asset = data.get("asset") if isinstance(data.get("asset"), dict) else data
        asset_id = asset.get("id")
        values = {t.get("value") for t in asset.get("tags") or [] if isinstance(t, dict)}
        if not asset_id or not values:
            return
        try:
            rules = await self.hass.async_add_executor_job(load_rules, self.hass)
        except ValueError:
            return
        for rule_id, rule in rules.items():
            recognize = (rule.get("run") or {}).get("recognize")
            if not recognize or recognize.get("committed") not in values:
                continue
            queue = self._queues.get(rule_id, {})
            if queue.pop(asset_id, None) is not None:
                self._upload["etiket"] = self._upload.get("etiket", 0) + 1
            session = (self._state.get("face_sessions") or {}).get(rule_id) or {}
            if asset_id in session.get("visited", []):
                session["visited"].remove(asset_id)
        self._notify()

    def _queue_note(self, state: str) -> None:
        """Show on `sensor.immich_processing` (`upload`): what the wait for the queues is doing."""
        self._upload["kuyruk"] = state
        self.summary = {**self.summary, "upload": dict(self._upload)}
        self._notify()

    async def _async_wait_and_run(self, force: bool = False, full: bool = False) -> None:
        """Wait until the Immich queues are empty twice in a row (faces known), then run. Uploads
        that arrive meanwhile keep the queues busy (the wait goes on) or, during the run, start
        another round."""
        api = self._apis.get(self.owner)
        while True:
            start = dt_util.utcnow()
            idle = 0
            self._queue_note("bekleniyor")
            while api is not None and dt_util.utcnow() - start < QUEUE_WAIT_MAX:
                busy = await api.queues_busy(PIPELINE_QUEUES)
                if busy is None:
                    self._queue_note("okunamadı")
                    await asyncio.sleep(QUEUE_UNREADABLE_WAIT)
                    break
                idle = 0 if busy else idle + 1
                self._queue_note("dolu" if busy else "bekleniyor")
                if idle >= 2:
                    self._queue_note("boş")
                    break
                await asyncio.sleep(QUEUE_POLL)
            if self.config["videos"].get("ml_url"):
                self._queue_note("video taranıyor")
                await self._scan_videos_first()  # the ML results are part of what the rules decide on
                self._queue_note("boş")
            while self._running:
                await asyncio.sleep(QUEUE_POLL)
            await self.async_run(force=force, scan_videos=False, only_new=not (full or force))
            if not self._uploads:  # nothing arrived during the run
                return

    async def _async_tick(self, _now: datetime.datetime) -> None:
        """The timer fetches the sources (each at its own `every`)."""
        await self._fetch(force=False)

    @callback
    def async_fetch(self, source: str = "partou") -> None:
        """The source's Fetch button: pull its content now (what it uploads comes back as upload webhooks
        and runs the rules)."""
        if source != "partou" or not self.config.get("partou"):
            return
        self.hass.async_create_background_task(self._fetch(force=True), f"gungors immich fetch {source}")

    async def _fetch(self, force: bool) -> None:
        """One fetch of the Partou source, the same for the timer and the button. Not while a run, a Sync or
        another fetch is going on. What it only repaired (a tag added) gets no webhook: the monthly albums are
        run here; what it uploaded comes back as webhooks."""
        if (
            not self.config.get("partou") or self.mode == MODE_OFF or self._running
            or self._fetching or (self._sync_task and not self._sync_task.done())
        ):
            return
        self._fetching = True
        self.status = "çalışıyor"
        self._notify()
        try:
            await self._ensure_users()
            partou = await self._run_partou(dt_util.utcnow(), force)
            self.summary = {**self.summary, "partou": partou}
            if any(isinstance(v, dict) and (v.get("yeni") or v.get("etiket eklendi")) for v in partou.values()):
                from .immich_ui import run_rules  # noqa: PLC0415  (immich_ui imports this module)

                self.summary = {**self.summary, "daily": await run_rules(self, only="monthly")}
            await self._store.async_save(self._state)
        except ImmichError as err:
            _LOGGER.warning("Immich fetch failed: %s", err)
            self.summary = {**self.summary, "partou": {**(self.summary.get("partou") or {}), "hata": str(err)}}
        finally:
            self._fetching = False
            self.status = "tamam"
            self._notify()

    async def async_set_mode(self, mode: str, run: bool = True) -> None:
        self.mode = MODE_ALBUM if mode == MODE_TRASH else mode
        self._notify()
        if run:
            # background: a run can take minutes and must not hold up HA startup
            self.hass.async_create_background_task(self.async_run(), "gungors immich run")

    @property
    def owner(self) -> str:
        return self.config.get("owner") or next(iter(self.config["users"]))

    @property
    def writing(self) -> bool:
        return self._partou_writing or self.mode == MODE_ALBUM

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # one run

    async def async_detect_faces(self) -> dict[str, str]:
        """Queue Immich's face detection and then face recognition for every asset not done yet (admin keys only; the queues are server-wide, so every user's library);
        per user: `started` or the refusal."""
        await self._ensure_users()
        result: dict[str, str] = {}
        for user, api in self._apis.items():
            try:
                await api.request("PUT", "/jobs/faceDetection", json={"command": "start", "force": False})
                # recognition (matching faces to people) of every face detected so far and not yet matched
                await api.request("PUT", "/jobs/facialRecognition", json={"command": "start", "force": False})
                result[user] = "started"
                break  # the queue is server-wide: one admin key is enough
            except ImmichError as err:
                result[user] = str(err)
        return result

    @callback
    def async_sync(self, force: bool = True) -> None:
        """The Sync button (`force` is kept for the callers) and the start of HA: the
        same the same wait as after an upload (Immich queues, video scan), then the rules."""
        if (
            self.mode == MODE_OFF or self._running
            or (self._sync_task and not self._sync_task.done())
            or (self._waiter and not self._waiter.done())
        ):
            return
        self._sync_task = self.hass.async_create_background_task(self._sync(force), "gungors immich sync")

    def _stage(self, stage: str) -> None:
        self.status = "çalışıyor"
        self.summary = {**self.summary, "sync": {**(self.summary.get("sync") or {}), "aşama": stage}}
        self._notify()

    async def _sync(self, force: bool = True) -> None:
        self._stage("Immich ve video işlemleri bekleniyor")
        await self._async_wait_and_run(force=force, full=True)

    async def async_run(
        self, force: bool = False, scan_videos: bool = True, only_new: bool = False, faces_only: bool = False
    ) -> None:
        """One run; `force` (gungors.immich_run) also checks Partou outside its daily time.
        `scan_videos` False: the video scan has been done before (run after an upload).
        `only_new`: the round after an upload webhook. The steps are the same as in a full run (Sync, HA
        start); the only difference is their input, the new assets (`scope`) instead of the whole library.
        A full run is made instead when no full run has been made yet, or there are too many new assets."""
        if self.mode == MODE_OFF or self._running:
            return
        self._running = True
        self.status = "çalışıyor"
        self._notify()
        if faces_only:  # the recognition page is opened: only its queue is made again
            await self._run_faces_only()
            return
        now = dt_util.utcnow()
        summary: dict[str, Any] = {"mode": self.mode}
        uploads, self._uploads = self._uploads, 0
        steps: dict[str, float] = {}
        scope: dict[str, tuple[str, dict[str, Any]]] | None = None
        ids: set[str] = set()
        try:
            await self._ensure_users()
            if only_new and self._last_full is not None:
                ids = set(self._new_ids)
                if self._unknown_uploads:
                    ids |= await self._timed(steps, "değişenler", self._changed_ids())
                if len(ids) <= NEW_MAX:
                    scope = await self._timed(steps, "foto bilgisi", self._asset_infos(ids)) if ids else {}
                    # the hidden video half of a motion photo is no asset of its own
                    scope = {i: v for i, v in scope.items()
                             if v[1].get("visibility", "timeline") not in ("hidden", "locked")}
            if scope is None:
                await self._timed(steps, "dizin", self._refresh_index(now))
            else:
                self._index_scope(scope)
            # Which Immich account each key is, and how many of its own assets it sees.
            summary["users"] = {
                user: {"hesap": self._accounts.get(user), "foto": len(self._index.get(user, {}))}
                for user in self._apis
            }
            self._immich_users = None  # users and sharing names are read again each run
            from .immich_ui import run_rules  # noqa: PLC0415  (immich_ui imports this module)

            # People, trips and the rules do not use each other's results: they run side by side.
            (summary["people"], people_users), (trips, summary["trips"]), summary["rules"] = await asyncio.gather(
                self._timed(steps, "kişiler", self._run_people(scope)),
                self._timed(steps, "geziler", self._run_trips()),
                self._timed(steps, "kurallar", run_rules(self, scope=scope)),
            )
            if scope is None:
                summary["people_users"] = people_users
            summary["süre_yüz"] = dict(self.face_timing)
            if scope is None:
                if scan_videos and self.config["videos"].get("ml_url"):
                    self._start_video_scan()
                self._new_ids.clear()
            else:
                self._new_ids -= ids
                self._last_new = now
                summary["yeni"] = len(scope)
            self._unknown_uploads = False
            if self.writing:
                await self._store.async_save(self._state)
            self.status = "tamam"
        except ImmichError as err:
            _LOGGER.warning("Immich run failed: %s", err)
            self.status = "hata"
            summary["error"] = str(err)
        finally:
            self._running = False
        if self._video_summary:
            summary["videos"] = self._video_summary
        summary["last_run"] = now.isoformat()
        summary["süre"] = {**steps, "toplam": round((dt_util.utcnow() - now).total_seconds(), 1)}
        summary["mod"] = "tam" if scope is None else "yeni"
        if self._upload:
            summary["upload"] = {**self._upload, "yeni": uploads}
        if "partou" in self.summary:  # the fetch's own report stays through every run
            summary["partou"] = self.summary["partou"]
        self.summary = summary if scope is None else {**self.summary, **summary}
        self._notify()

    async def _run_faces_only(self) -> None:
        """`async_run(faces_only=True)`: the recognition rules over the whole library (their queues), no
        people, trips, other rules or sources. The caller has set `_running`."""
        from .immich_ui import run_rules  # noqa: PLC0415  (immich_ui imports this module)

        started = dt_util.utcnow()
        try:
            await self._ensure_users()
            rules = await run_rules(self, only="recognize")
            self.summary = {**self.summary, "rules": {**(self.summary.get("rules") or {}), **rules},
                            "yüz_yenileme": {"süre": round((dt_util.utcnow() - started).total_seconds(), 1),
                                             "son": started.isoformat()}}
            self.status = "tamam"
            self._faces_at = time.monotonic()
        except ImmichError as err:
            _LOGGER.warning("Immich recognition refresh failed: %s", err)
            self.status = "hata"
        finally:
            self._running = False
            self._notify()

    def _index_scope(self, scope: dict[str, tuple[str, dict[str, Any]]]) -> None:
        """The new assets into the position index (what a full run does with a search of the library)."""
        partou = self._partou_ids()
        for user, info in scope.values():
            point = None if info.get("isTrashed") else point_from_asset(user, info)
            if point is not None and point.id not in partou:
                self._index.setdefault(user, {})[point.id] = point

    @staticmethod
    async def _timed(steps: dict[str, float], name: str, coro: Any) -> Any:
        """Await a step and record its seconds (`summary.süre`)."""
        started = time.monotonic()
        try:
            return await coro
        finally:
            steps[name] = round(time.monotonic() - started, 1)

    async def _asset_infos(self, ids: set[str]) -> dict[str, tuple[str, dict[str, Any]]]:
        """Asset id -> (user, info) of the assets that still exist, from their owner's account."""
        sem = asyncio.Semaphore(8)
        users = sorted(self._apis, key=lambda u: u != self.owner)

        async def one(aid: str) -> tuple[str, str, dict[str, Any]] | None:
            async with sem:
                for user in users:
                    try:
                        info = await self._apis[user].asset_info(aid)
                    except ImmichError:
                        continue
                    if info and info.get("ownerId") in (None, self._user_ids[user]):
                        return aid, user, info
            return None

        found = await asyncio.gather(*(one(a) for a in sorted(ids)))
        return {aid: (user, info) for aid, user, info in (f for f in found if f)}

    async def _changed_ids(self) -> set[str]:
        """Assets changed since the last round (an upload webhook without an asset id)."""
        since = self._last_new or self._last_scan
        body: dict[str, Any] = {"updatedAfter": (since - INCREMENTAL_MARGIN).isoformat()} if since else {}
        ids: set[str] = set()
        for user, api in self._apis.items():
            ids |= {a["id"] for a in self._own(user, await api.search(body))}
        return ids

    async def _ensure_users(self) -> None:
        for user, api in self._apis.items():
            if user not in self._user_ids:
                me = await api.me()
                self._user_ids[user] = me["id"]
                self._accounts[user] = me.get("email") or me.get("name")

    async def _refresh_index(self, now: datetime.datetime) -> None:
        """All assets with EXIF per user: full daily, else changed since the last scan."""
        full = self._last_full is None or now - self._last_full > FULL_SCAN_EVERY
        # Daycare photos carry the daycare's GPS: they would end a trip of a parent away.
        partou = self._partou_ids()
        for user, api in self._apis.items():
            body: dict[str, Any] = {"withExif": True}
            if not full and self._last_scan is not None:
                body["updatedAfter"] = (self._last_scan - INCREMENTAL_MARGIN).isoformat()
            assets = self._own(user, await api.search(body))
            index = {} if full else self._index.setdefault(user, {})
            for asset in assets:
                point = None if asset.get("isTrashed") else point_from_asset(user, asset)
                if point is None:
                    index.pop(asset["id"], None)  # trashed, hidden (a motion photo's video half) or no time
                elif point.id not in partou:
                    index[point.id] = point
            self._index[user] = index
        if full:
            self._last_full = now
        self._last_scan = now

    def _own(self, user: str, assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Only the user's own, visible assets: a search also returns a partner's shared ones and the
        hidden video half of an Android motion photo (it lives inside its still and must never be put
        into an album of its own). Every search result of every rule passes here."""
        me = self._user_ids[user]
        return [
            a for a in assets
            if a.get("ownerId") in (None, me) and a.get("visibility", "timeline") not in ("hidden", "locked")
        ]

    # albums

    def _added(self, album_id: str) -> set[str]:
        return set(self._state["added"].get(album_id, []))

    async def _album(self, key: str, name: str, user: str, share: list[str]) -> str | None:
        """The managed album for `key` (created in write mode), shared with the Immich user ids in
        `share` (the rule's `album: {share: [...]}`); None in dry run."""
        api = self._apis[user]
        album_id = self._state["albums"].get(key)
        if album_id and (album := await api.album(album_id)) is not None:
            await self._ensure_shared(user, album, share)
            return album_id
        if album_id:  # the stored album is gone from Immich: what was added to it is forgotten too
            self._state["added"].pop(album_id, None)
        album_id = None
        for album in await api.albums(name=name):
            if album.get("albumName") == name and (
                (album.get("albumUsers") or [{}])[0].get("user", {}).get("id")
                in (None, self._user_ids[user])
            ):
                album_id = album["id"]
                break
        if album_id is None:
            if not self.writing:
                return None
            album_id = (await api.create_album(name, share))["id"]
        self._state["albums"][key] = album_id
        if (album := await api.album(album_id)) is not None:
            await self._ensure_shared(user, album, share)
        return album_id

    def saved_settings(self, rule_id: str) -> dict[str, Any]:
        """What the user saved for a rule in Configure > Immich (the entry's `immich_rules`)."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            return (entry.options.get("immich_rules") or {}).get(rule_id) or {}
        return {}

    async def album_share(
        self, rule_id: str, person: str | None = None, names: list[str] | None = None
    ) -> list[str] | None:
        """The Immich user ids a rule's albums are shared with. A rule makes albums only with an
        `album:` in immich_rules.yaml (None: no album). The names come from what was saved in
        Configure (the `share` setting of the rule, or of the person's row for `face`), else from the
        default `album: {share: [..]}` of the YAML. A name is matched to an Immich user by name, first
        name or e-mail name (case ignored); unknown names are logged."""
        from .immich_ui import load_rules  # noqa: PLC0415  (immich_ui imports this module)

        try:
            rules = await self.hass.async_add_executor_job(load_rules, self.hass)
        except ValueError:
            return None
        album = (rules.get(rule_id) or {}).get("album")
        if album is None:
            return None
        saved = self.saved_settings(rule_id)
        if names is None:  # an item of the rule (daily) brings its own list
            names = saved["share"] if saved.get("share") is not None else album["share"]
            if person is not None:
                row = next((r for r in saved.get("people") or []
                            if str((r or {}).get("name") or "").strip().lower() == person.strip().lower()), None)
                names = row["share"] if row is not None and row.get("share") is not None else album["share"]
        if self._immich_users is None:
            self._immich_users = await self._apis[self.owner].request("GET", "/users") or []
        mine = self._user_ids[self.owner]
        ids: list[str] = []
        for name in names:
            key = str(name).strip().lower()
            for user in self._immich_users:
                full = str(user.get("name") or "").strip().lower()
                mail = str(user.get("email") or "").split("@")[0].lower()
                if key in (full, full.split(" ")[0] if full else "", mail):
                    if user["id"] != mine and user["id"] not in ids:
                        ids.append(user["id"])
                    break
            else:
                _LOGGER.warning("Immich share name %s matches no Immich user", name)
        return ids

    async def _ensure_shared(self, user: str, album: dict[str, Any], share: list[str]) -> None:
        """The users in `share` join the album as editors (they add their own assets to it).

        Also for an album found by name (made by hand) or created without its users. Add only:
        nobody is ever removed from an album. Asked from Immich every time (the album was just read
        from it): a changed share list takes effect at the next run, in every kind of album.
        """
        if not self.writing:
            return
        members = {u.get("user", {}).get("id") for u in album.get("albumUsers") or []}
        members.add((album.get("owner") or {}).get("id") or album.get("ownerId"))
        missing = [uid for uid in share if uid not in members]
        if missing:
            await self._apis[user].share_album(album["id"], missing)

    async def _add(self, album_id: str | None, user: str, ids: set[str], override: bool = False) -> int:
        """Add the not yet added `ids` (owned by `user`); returns how many Immich really added (already there: not counted). `override`: what was
        added before is not remembered, every id is added (Immich says `duplicate` for those already in the
        album): a photo removed from the album by hand comes back."""
        new = sorted(ids - (set() if override else self._added(album_id))) if album_id else sorted(ids)
        if not new or not self.writing or album_id is None:
            return len(new)
        done, added = await self._apis[user].add_to_album(album_id, new)
        self._state["added"][album_id] = sorted(self._added(album_id) | done)
        return added

    async def _run_people(
        self, scope: dict[str, tuple[str, dict[str, Any]]] | None = None
    ) -> tuple[dict[str, int], dict[str, dict[str, str]]]:
        """New assets per person album, and per user what was found (for the sensor). `scope`: only
        these assets (id -> (user, info)) are looked at, by the people Immich recognised on them. A full run
        also takes the photos tagged with the person's tag by hand (`rule/face/by_person/<name>`)."""
        result: dict[str, int] = {}
        found_by: dict[str, dict[str, str]] = {}
        prefix = await self._person_tag_prefix() if scope is None else None
        tags: dict[str, dict[str, str]] = {}  # user -> tag name -> id, read once per run
        for person, album_name in self.config["people"].items():
            key = person.strip().casefold()
            found: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
            for user, api in self._apis.items():
                if scope is None:
                    # People are per Immich account; names match without case or outer spaces.
                    ids = [
                        p["id"]
                        for p in await api.people()
                        if (p.get("name") or "").strip().casefold() == key
                    ]
                    assets: list[dict[str, Any]] = []
                    seen: set[str] = set()
                    for person_id in ids:
                        for a in self._own(user, await api.search({"personIds": [person_id]})):
                            if a["id"] not in seen:
                                seen.add(a["id"])
                                assets.append(a)
                    if prefix:  # the people named by hand on the recognition page carry the person tag
                        if user not in tags:
                            tags[user] = {t["value"]: t["id"] for t in await api.request("GET", "/tags") or []}
                        from .immich_ui import person_tag  # noqa: PLC0415  (immich_ui imports this module)

                        if (tag_id := tags[user].get(person_tag(prefix, person))):
                            for a in self._own(user, await api.search({"tagIds": [tag_id]})):
                                if a["id"] not in seen:
                                    seen.add(a["id"])
                                    assets.append(a)
                else:
                    ids = []
                    assets = self._own(user, [
                        info for owner, info in scope.values() if owner == user and any(
                            (p.get("name") or "").strip().casefold() == key for p in info.get("people") or [])
                    ])
                found[user] = (ids, assets)
            if scope is not None and not any(assets for _ids, assets in found.values()):
                continue  # nothing new for this person: no album work
            share = await self.album_share("face", person)
            override = await self.album_overrides("face")
            # no `album` in the rule: no album (the people are still found and counted)
            album_id = None if share is None else await self._album(
                f"person:{person}", album_name, self.owner, share)
            new = 0
            found_by[album_name] = {}
            if scope is None:
                self._people_found[person] = {}
            for user, (ids, assets) in found.items():
                if scope is None:
                    self._people_found[person][user] = (ids, assets)
                own = {a["id"] for a in assets} - self._partou_ids()
                new += await self._add(album_id, user, own, override=override)
                found_by[album_name][user] = f"{len(ids)} kişi, {len(own)} foto" if ids else "kişi yok"
            result[album_name] = new
        return result, found_by

    async def _person_tag_prefix(self) -> str | None:
        """The face rule's `recognize.person_tag` (the tags of the people named on the recognition page)."""
        from .immich_ui import load_rules  # noqa: PLC0415  (immich_ui imports this module)

        try:
            rules = await self.hass.async_add_executor_job(load_rules, self.hass)
        except ValueError:
            return None
        return (((rules.get("face") or {}).get("run") or {}).get("recognize") or {}).get("person_tag")

    async def _run_trips(self) -> tuple[list[Trip], list[str]]:
        """The trips and their albums; an album that is gone is made again by name and gets the trip's
        photos again (add only)."""
        conf = self.config["trips"]
        detail = {**DEFAULT_DETAIL, **conf["detail"]}
        points = [p for index in self._index.values() for p in index.values()]
        trips = find_trips(
            points,
            (self.hass.config.latitude, self.hass.config.longitude),
            conf["distance_km"],
            detail,
            conf["names"],
            conf["min_days"],
            conf["max_gap_days"],
            conf["min_assets"],
        )
        stored: list[dict[str, Any]] = self._state["trips"]
        taken = {t["name"] for t in stored}
        lines: list[str] = []
        for trip in trips:
            record = next(
                (
                    t
                    for t in stored
                    if _parse_time(t["start"]) <= trip.end and trip.start <= _parse_time(t["end"])
                ),
                None,
            )
            base = trip_base_name(
                trip,
                conf["names"],
                conf["home_country"],
                conf["name_min_share"],
                conf["name_min_photos"],
            )
            if record is None:
                name = unique_name(base, taken)
                taken.add(name)
                record = {"name": name, "base": base, "album": None}
                if self.writing:
                    stored.append(record)
            elif trip.closed and not record.get("closed") and record.get("base") != base:
                await self._rename_trip(record, unique_name(base, taken - {record["name"]}), base)
            record["start"] = min(trip.start, _parse_time(record.get("start")) or trip.start).isoformat()
            record["end"] = max(trip.end, _parse_time(record.get("end")) or trip.end).isoformat()
            record["closed"] = trip.closed
            key = f"trip:{record['name']}"
            if (hint := record.pop("album", None)) and key not in self._state["albums"]:
                self._state["albums"][key] = hint  # records of older versions kept the album id themselves
            share = await self.album_share("trip")
            override = await self.album_overrides("trip")
            album_id = None
            if self.writing and share is not None:  # asked from Immich every run: made again when gone
                album_id = await self._album(key, record["name"], self.owner, share)
            new = 0
            for user, ids in trip.assets.items():
                new += await self._add(album_id, user, ids, override=override)
                await self._tag_trip(user, record, trip, ids)
            lines.append(
                f"{record['name']}: {trip.start.date()}..{trip.end.date()}, "
                f"{len(trip.all_assets())} foto/video ("
                + ", ".join(f"{u} {len(ids)}" for u, ids in sorted(trip.assets.items()))
                + f"), +{new}"
                + ("" if trip.closed else ", sürüyor")
            )
        return trips, lines

    async def _tag_trip(self, user: str, record: dict[str, Any], trip: Trip, ids: set[str]) -> None:
        """Tags of a trip's photos: `rule/trip/by_name/<name>` and the name split in two:
        `rule/trip/by_date/<year>` and `rule/trip/by_loc/<place part of the name>` (the tags are the
        folders of the future)."""
        if not self.writing or not ids:
            return
        base = record.get("base") or record["name"]
        loc = base[: -len(f"_{trip.year}")] if base.endswith(f"_{trip.year}") else base
        names = [f"rule/trip/by_name/{record['name']}", f"rule/trip/by_date/{trip.year}", f"rule/trip/by_loc/{loc}"]
        api = self._apis[user]
        tags = await api.tag_ids(names)
        for tag_name in names:
            have = {a["id"] for a in self._own(user, await api.search({"tagIds": [tags[tag_name]]}))}
            if missing := sorted(ids - have):
                await api.tag_assets(tags[tag_name], missing)

    async def _rename_trip(self, record: dict[str, Any], name: str, base: str) -> None:
        """Rename a trip album that nobody renamed by hand."""
        old_key = f"trip:{record['name']}"
        album_id = self._state["albums"].get(old_key)
        if album_id and self.writing:
            album = await self._apis[self.owner].album(album_id)
            if album is None or album.get("albumName") != record["name"]:
                record["base"] = base  # renamed by hand (or gone): keep it
                return
            await self._apis[self.owner].rename_album(album_id, name)
            self._state["albums"][f"trip:{name}"] = self._state["albums"].pop(old_key)
        record["name"], record["base"] = name, base

    # partou

    def _partou_ids(self) -> set[str]:
        return set(self._state["partou"].get("assets", {}).values())

    async def album_overrides(self, rule_id: str) -> bool:
        """The rule's `album.overrides_album`: what gungors added before is not remembered, so a photo removed
        from the rule's albums by hand is added again. Off when not set or the rules file is not readable."""
        from .immich_ui import load_rules  # noqa: PLC0415  (immich_ui imports this module)

        try:
            rule = (await self.hass.async_add_executor_job(load_rules, self.hass)).get(rule_id) or {}
        except ValueError:
            return False
        return bool((rule.get("album") or {}).get("overrides_album"))

    async def _source_overrides(self, source: str) -> bool:
        """The source's `overrides_source`: the portal is the truth, a fetch repairs what Immich lost (uploads
        again what is gone for good, tags what lost its tag). The source's own setting, else the default of
        `sources:` in immich_rules.yaml; off when neither says."""
        saved = (self.config.get(source) or {}).get("overrides_source")
        if saved is not None:
            return bool(saved)
        from .immich_ui import load_sources  # noqa: PLC0415  (immich_ui imports this module)

        try:
            found = await self.hass.async_add_executor_job(load_sources, self.hass)
        except ValueError:
            return False
        return bool(((found.get(source) or {}).get("settings") or {}).get("overrides_source", {}).get("default"))

    async def _partou_state(self, immich: ImmichApi, asset_id: str) -> str:
        """What Immich has of an uploaded Partou item that is not among the tagged ones: `etiketsiz` (there,
        no source/partou tag), `çöpte`, or `yok` (deleted for good)."""
        try:
            info = await immich.asset_info(asset_id)
        except ImmichError as err:
            if ": 404" in str(err) or ": 400" in str(err):  # Immich answers 400 for an asset that is gone
                return "yok"
            raise
        if not info:
            return "yok"
        return "çöpte" if info.get("isTrashed") else "etiketsiz"

    async def _run_partou(self, now: datetime.datetime, force: bool) -> dict[str, Any]:
        """Copy new Partou album items to the owner's library (tag `source/partou`; the monthly
        albums are the `monthly` rule, immich_ui.run_monthly).

        Every `every` seconds (a day by default), or when forced. Writes in every mode but
        `Kapalı`. Each Partou id is uploaded once (`.storage`: Partou id -> Immich id).
        """
        conf = self.config["partou"]
        last = _parse_time(self._state["partou"].get("_last"))
        if not force and last and (now - last).total_seconds() < conf["every"]:
            return self.summary.get("partou") or {"durum": "bekliyor"}
        result: dict[str, Any] = {}
        tz = dt_util.get_default_time_zone()
        uploaded: dict[str, str] = self._state["partou"].setdefault("assets", {})
        api = PartouApi(async_get_clientsession(self.hass), conf["url"],
                        conf["username"], conf["password"])
        immich = self._apis[self.owner]
        self._partou_writing = True
        try:
            await api.login()
            tag = (await immich.tag_ids([PARTOU_TAG]))[PARTOU_TAG]
            if not self._state["partou"].get("_tagged"):  # once: the photos uploaded before the tag existed
                if uploaded:
                    await immich.tag_assets(tag, sorted(uploaded.values()))
                self._state["partou"]["_tagged"] = True
            await self._ensure_users()
            override = await self._source_overrides("partou")
            present = {a["id"] for a in self._own(self.owner, await immich.search({"tagIds": [tag]}))}
            for child in await api.children():
                first = child.get("firstName") or child["id"]
                items = await api.album(child["id"])
                # The portal is the truth: every item is compared with what Immich has (add only).
                groups: Counter = Counter()
                rows: list[str] = []
                tag_more: list[str] = []
                todo: list[dict[str, Any]] = []
                for i in items:
                    asset_id = uploaded.get(i["id"])
                    if asset_id is None:
                        if i.get("fullSizeUrl"):
                            todo.append(i)
                            continue
                        group = "adres yok"
                    elif asset_id in present or not present or not override:
                        continue
                    else:
                        group = await self._partou_state(immich, asset_id)
                        if group == "etiketsiz":
                            tag_more.append(asset_id)
                            group = "etiket eklendi"
                        elif group == "yok" and i.get("fullSizeUrl"):
                            todo.append(i)
                            group = "yeniden yüklendi"
                    groups[group] += 1
                    if len(rows) < PARTOU_ROWS:
                        rows.append(f"{item_day(i, tz).date()} {file_name(i)} {group}")
                if tag_more:
                    await immich.tag_assets(tag, sorted(tag_more))
                new = [i for i in todo if i["id"] not in uploaded]
                for item in reversed(todo):  # oldest first
                    data = await api.download(item["fullSizeUrl"])
                    taken = None
                    if item.get("mediaType") != "video":
                        taken = await self.hass.async_add_executor_job(exif_time, data, tz)
                    taken = taken or item_day(item, tz)
                    asset_id = await immich.upload(data, file_name(item), taken)
                    uploaded[item["id"]] = asset_id
                    await immich.tag_assets(tag, [asset_id])
                    if len(uploaded) % 25 == 0:
                        await self._store.async_save(self._state)
                counts = {"toplam": len(items), "yeni": len(new), **{k: v for k, v in groups.items() if v}}
                if rows:
                    counts["liste"] = rows
                result[first] = counts
            self._state["partou"]["_last"] = now.isoformat()
            result["son"] = now.isoformat()
            self._state["partou"]["_summary"] = result  # shown again after a restart
        except PartouError as err:
            _LOGGER.warning("Partou failed: %s", err)
            result["hata"] = str(err)
        finally:
            self._partou_writing = False
            await self._store.async_save(self._state)
        return result

    # videos (faces on more than Immich's one preview frame; video_faces.py)

    @callback
    def _start_video_scan(self) -> None:
        """The video scan runs in the background until the queue is empty (no per-run limit).

        Album runs go on meanwhile; a new album run does not start a second scan.
        """
        if self._video_task and not self._video_task.done():
            return
        self._video_task = self.hass.async_create_background_task(
            self._video_worker(), "gungors immich video scan"
        )

    async def _scan_videos_first(self) -> None:
        """The video scan to its end (waiting for one that is already running), before the rules."""
        if self.mode == MODE_OFF or not self.config["videos"].get("ml_url"):
            return
        if not (self._video_task and not self._video_task.done()):
            self._video_task = self.hass.async_create_background_task(
                self._video_worker(tag=False), "gungors immich video scan"
            )
        try:
            await self._video_task
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the rules still run on what is scanned
            _LOGGER.exception("Video scan before the rules failed")

    async def _video_worker(self, tag: bool = True) -> None:
        self._failed_this_scan = set()
        while self.mode != MODE_OFF and self.config["videos"].get("ml_url"):
            try:
                result = await self._run_videos()
            except ImmichError as err:
                _LOGGER.warning("Video face scan failed: %s", err)
                result = {**self._video_summary, "hata": str(err)}
                result.pop("_more", None)
            more = result.pop("_more", False)
            self._video_summary = result
            self.summary = {**self.summary, "videos": result}
            self._notify()
            if not more:
                if tag:  # the rules run once more for the newly scanned videos
                    await self._tag_scanned_videos()
                return

    async def _tag_scanned_videos(self) -> None:
        """The scan is done: the rules tag the newly scanned videos (not waiting for the next run)."""
        from .immich_ui import run_rules  # noqa: PLC0415  (immich_ui imports this module)

        try:
            rules = await run_rules(self)
        except ImmichError as err:
            _LOGGER.warning("Rules after the video scan failed: %s", err)
            return
        self.summary = {**self.summary, "rules": rules}
        self._notify()

    async def _run_videos(self) -> dict[str, Any]:
        """Reference faces first, then a batch of new videos; matches into person albums.

        `_more` in the result: call again (references or videos left).
        """
        conf = self.config["videos"]
        ml = MlApi(async_get_clientsession(self.hass), conf["ml_url"])
        result: dict[str, Any] = {}
        tried = sum(len(r.get("tried", [])) for r in self._state["video_refs"].values())
        try:
            refs_done = await self._video_refs(ml)
            refs_moved = tried < sum(
                len(r.get("tried", [])) for r in self._state["video_refs"].values()
            )
            result["referans"] = {
                p: len(self._state["video_refs"].get(p, {}).get("refs", []))
                for p in self.config["people"]
            }
            pending = await self._pending_videos()
            result["bekleyen"] = len(pending)
            self._set_queue(len(pending), scanning=bool(refs_done and pending))
            batch = pending[:VIDEO_BATCH] if refs_done else []
            if refs_done and pending:
                command = ffmpeg_command()
                for done, (user, asset) in enumerate(batch, 1):
                    await self._scan_video(ml, command, user, asset)
                    await self._store.async_save(self._state)
                    self._set_queue(len(pending) - done, scanning=True)
            elif not refs_done:
                result["durum"] = "referans yüzler hazırlanıyor"
            result["bekleyen"] = len(pending) - len(batch)
            # again while references are being made or videos are left
            result["_more"] = refs_moved if not refs_done else len(pending) > len(batch)
        except MlError as err:
            _LOGGER.warning("Video face scan failed: %s", err)
            result["hata"] = str(err)
            result["_more"] = False
        await self._store.async_save(self._state)
        scanned = {
            k: v for k, v in self._state["videos"].items()
            if "faces" in v and (v["faces"] or v.get("v") == VIDEO_SCAN_VERSION)
        }
        result["hatalı"] = sum(1 for v in self._state["videos"].values() if "hata" in v)
        result["taranan"] = len(scanned)
        result["yüzsüz"] = sum(1 for v in scanned.values() if not v["faces"])
        try:
            result["eşleşen"], result["aday"], result["skorlar"] = await self._video_albums(scanned)
        except ImmichError as err:
            _LOGGER.warning("Video albums failed: %s", err)
            result["hata"] = str(err)
        self._set_queue(
            self.video_queue.get("bekleyen", 0), scanning=False,
            taranan=result["taranan"], eşleşen=result.get("eşleşen"), aday=result.get("aday"),
        )
        return result

    def _set_queue(self, pending: int, scanning: bool, **extra: Any) -> None:
        """Live queue for sensor.immich_video_queue (written after each video)."""
        scanned = sum(
            1 for v in self._state["videos"].values()
            if "faces" in v and (v["faces"] or v.get("v") == VIDEO_SCAN_VERSION)
        )
        self.video_queue = {
            **self.video_queue, "bekleyen": pending, "taranan": scanned,
            "taranıyor": scanning, **extra,
        }
        self._notify()

    async def _video_refs(self, ml: MlApi) -> bool:
        """Up to `ref_per_month` reference faces per person and month; True when complete."""
        conf = self.config["videos"]
        budget = REFS_PER_RUN
        for person in self.config["people"]:
            record = self._state["video_refs"].setdefault(person, {"refs": [], "tried": []})
            tried = set(record["tried"])
            have = Counter(r["t"][:7] for r in record["refs"])
            for user, (ids, assets) in self._people_found.get(person, {}).items():
                months: dict[str, list[dict[str, Any]]] = {}
                for asset in sorted(assets, key=lambda a: a.get("fileCreatedAt") or ""):
                    if asset.get("type") == "IMAGE" and asset.get("fileCreatedAt"):
                        months.setdefault(asset["fileCreatedAt"][:7], []).append(asset)
                for month, items in months.items():
                    # spread over the month: every n-th photo first
                    step = max(1, len(items) // conf["ref_per_month"])
                    order = items[::step] + [a for i, a in enumerate(items) if i % step]
                    for asset in order:
                        if have[month] >= conf["ref_per_month"]:
                            break
                        if asset["id"] in tried:
                            continue
                        if budget <= 0:
                            return False
                        budget -= 1
                        tried.add(asset["id"])
                        record["tried"].append(asset["id"])
                        embedding = await self._ref_face(user, asset["id"], set(ids), ml)
                        if embedding is not None:
                            record["refs"].append({
                                "a": asset["id"], "t": asset["fileCreatedAt"],
                                "e": [round(v, 5) for v in embedding],
                            })
                            have[month] += 1
        return True

    async def _ref_face(
        self, user: str, asset_id: str, person_ids: set[str], ml: MlApi
    ) -> list[float] | None:
        api = self._apis[user]
        target = None
        for face in await api.faces(asset_id):
            if (face.get("person") or {}).get("id") in person_ids:
                target = face_box(face, face.get("imageWidth"), face.get("imageHeight"))
                break
        if target is None:
            return None
        faces = await ml.faces(await api.thumbnail(asset_id))
        await asyncio.sleep(ML_PAUSE)
        return pick_face(faces, target)

    async def _pending_videos(self) -> list[tuple[str, dict[str, Any]]]:
        """Videos not scanned yet and not already found by Immich for every person, newest first."""
        partou = self._partou_ids()
        assigned = [
            {a["id"] for _ids, assets in by_user.values() for a in assets}
            for by_user in self._people_found.values()
        ]
        pending: list[tuple[str, dict[str, Any]]] = []
        for user, api in self._apis.items():
            for asset in self._own(user, await api.search({"type": "VIDEO"})):
                aid = asset["id"]
                record = self._state["videos"].get(aid) or {}
                if (
                    asset.get("isTrashed")
                    or asset.get("visibility", "timeline") in ("hidden", "locked")
                    or aid in partou
                    or ("faces" in record and (record["faces"] or record.get("v") == VIDEO_SCAN_VERSION))
                    or "skip" in record
                    or record.get("tries", 0) >= VIDEO_TRIES
                    or aid in self._failed_this_scan
                    or (assigned and all(aid in found for found in assigned))
                ):
                    continue
                pending.append((user, asset))
        pending.sort(key=lambda ua: ua[1].get("fileCreatedAt") or "", reverse=True)
        return pending

    async def _scan_video(
        self, ml: MlApi, command: list[str], user: str, asset: dict[str, Any]
    ) -> None:
        conf = self.config["videos"]
        aid = asset["id"]
        record: dict[str, Any] = {"u": user, "t": asset.get("fileCreatedAt")}
        folder = await self.hass.async_add_executor_job(tempfile.mkdtemp, None, "gungors-video-")
        try:
            path = os.path.join(folder, "video")
            if not await self._apis[user].download(
                aid, path, int(conf["max_mb"] * 1024 * 1024), self.hass
            ):
                record["skip"] = "büyük"
                self._state["videos"][aid] = record
                return
            faces: list[list[float]] = []
            frames = 0
            duration = parse_duration(asset.get("duration"))
            for at in frame_times(duration, conf["every"], conf["frames"]):
                frame = await extract_frame(command, path, at)
                if frame:
                    frames += 1
                    faces.extend(f["embedding"] for f in await ml.faces(frame))
                    await asyncio.sleep(ML_PAUSE)
            if not frames:
                raise ImmichError(f"no frames (duration {asset.get('duration')})")
        except (ImmichError, MlError) as err:
            old = self._state["videos"].get(aid) or {}
            self._failed_this_scan.add(aid)
            self._state["videos"][aid] = {**record, "tries": old.get("tries", 0) + 1,
                                          "hata": str(err)[:200]}
            if isinstance(err, MlError):
                raise
            _LOGGER.warning("Video %s: %s", aid, err)
            return
        finally:
            await self.hass.async_add_executor_job(shutil.rmtree, folder, True)
        when = _parse_time(asset.get("fileCreatedAt"))
        record["faces"] = len(faces)
        record["v"] = VIDEO_SCAN_VERSION
        for person in self.config["people"]:
            refs = [
                (t, r["e"])
                for r in self._state["video_refs"].get(person, {}).get("refs", [])
                if (t := _parse_time(r["t"])) is not None
            ]
            score = best_score(faces, refs, when, conf["ref_days"])
            record[person] = None if score is None else round(score, 3)
        self._state["videos"][aid] = record

    async def _video_albums(
        self, scanned: dict[str, dict[str, Any]]
    ) -> tuple[dict[str, int], dict[str, int], dict[str, dict[str, int]]]:
        """Scanned videos at or over the person's max score into its album; the band below is counted."""
        conf = self.config["videos"]
        matched: dict[str, int] = {}
        maybe: dict[str, int] = {}
        buckets: dict[str, dict[str, int]] = {}
        for person, album_name in self.config["people"].items():
            assigned = {
                a["id"]
                for _ids, assets in self._people_found.get(person, {}).values()
                for a in assets
            }
            low, high = person_band(conf, person)
            sure: dict[str, set[str]] = {}
            unsure: dict[str, set[str]] = {}
            hist: Counter = Counter()
            for aid, record in scanned.items():
                score = record.get(person)
                if score is None or aid in assigned or record.get("u") not in self._apis:
                    continue
                hist[f"{math.floor(score * 10) / 10:.1f}"] += 1
                if score >= high:
                    sure.setdefault(record["u"], set()).add(aid)
                elif score >= low:
                    unsure.setdefault(record["u"], set()).add(aid)
            buckets[person] = dict(sorted(hist.items()))
            # totals (the album gets each video once; one removed by hand stays out); the unsure
            # ones are tagged for the recognition rule's page (immich_ui.run_recognition)
            matched[album_name] = sum(len(ids) for ids in sure.values())
            if sure and (share := await self.album_share("face", person)) is not None:
                album_id = await self._album(f"person:{person}", album_name, self.owner, share)
                override = await self.album_overrides("face")
                for user, ids in sure.items():
                    await self._add(album_id, user, ids, override=override)
            if unsure:
                maybe[album_name] = sum(len(ids) for ids in unsure.values())
        return matched, maybe, buckets
