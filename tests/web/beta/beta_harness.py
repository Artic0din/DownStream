"""The beta UI's browser tests: a made-up Sonarr and Downloader (only what the core paths of #447 need), their data, two helpers.

Sonarr is faked at the HTTP layer (requests.Session.request), so sonarr_status's requests.get and the ManualImport
post reach it too. Other network requests fail as offline.
Downloader is faked at Downloader.call.
"""

import functools
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

import requests
import downstream.web
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import (
    Locator,
    Page,
    Route,
    expect,
)

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.authentication import AuthenticationObservation
from downstream.downloader.core.remote_protocol import APIErrorCode, AuthStatus
from downstream.downloader.core.engine import (
    AuthSessionCreated,
    CancelOutcome,
    CdmReprovisionResult,
    CdmTestResult,
    DependencyCheck,
    EngineConfig,
    EnginePaths,
    FakeEngine,
    HealthInfo,
    JobStarted,
    LogPage,
    MaintenanceCleared,
    PromptState,
    RefreshResult,
    RelayLogin,
    RelayServices,
    ReloadResult,
    SearchResult,
    ServiceCatalogue,
    TitlesResult,
    TrackList,
)

SONARR_URL = "http://sonarr.test:8989"


def vite_manifest() -> dict[str, dict]:
    manifest_path = Path(downstream.web.__file__).parent / "dist" / "manifest.json"
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def vite_asset(name: str) -> str:
    """Resolve the built /assets/<hashed> URL for 'app.js', 'app.css', or any screen JS/CSS asset."""
    manifest = vite_manifest()
    if name in ("index.html", "app.js"):
        return "/" + manifest["index.html"]["file"]
    if name == "app.css":
        return "/" + manifest["index.html"]["css"][0]
    for key, entry in manifest.items():
        if key == name or key.endswith(f"/{name}") or str(entry.get("src", "")).endswith(f"/{name}"):
            return "/" + entry["file"]
        if name.endswith(".js") and entry.get("name") == name.removesuffix(".js") and entry["file"].endswith(".js"):
            return "/" + entry["file"]
    raise KeyError(f"Asset {name!r} not found in downstream/web/dist/manifest.json")


DOWNSTREAM_DL_URL = "http://downloader.test:8786"
SONARR_KEY = "sonarr-key-for-the-beta-tests-0001"
RADARR_URL = "http://radarr.test:7878"
RADARR_KEY = "radarr-key-for-the-beta-tests-0001"
DOWNLOADER_KEY = "downloader-key-for-the-beta-tests-0001"
PASSWORD = "beta-password"
SETUP_CODE = "beta-setup-code"
SONARR_DOWNLOADS = "/downloads"  # the downloads folder as Sonarr sees it
PASTED_TITLE = "harbor-lights"  # what a series save changes Harbor Lights' page to: the service's own id for it
MOVED_DOWNLOADS = "/library/downloads"  # what a Settings save changes it to: Save may be off until something changed
HEADERS = {"X-DownStream": "1"}  # what every write from the page sends
API_KEY = re.compile(r"^[A-Za-z0-9_-]{43}$")  # a new API key: secrets.token_urlsafe(32)
JOB_PROMPT = "Enter the 6-digit code sent to your phone"
SIGN_IN_PROMPT = "Enter the one-time code sent to your email"
NOW = datetime.now(timezone.utc).replace(microsecond=0)

# (Sonarr id, TVDB id, title, the service's page, the service's number for Sonarr's season 1): Harbor Lights is
# managed, The Long Field is not, and the service numbers its first season 2 (the probe suggests a season map)
SERIES = [
    (1, 900001, "Harbor Lights", "https://tv.apple.com/show/harbor-lights", 1),
    (2, 900002, "The Long Field", "https://tv.apple.com/show/the-long-field", 2),
]
AIRED_DAYS_AGO = [
    40,
    30,
    20,
    3,
    -7,
]  # E01 to E05; E03 and E04 aired but missing, E05 not out yet
# a file's picture as Sonarr reads it: 720p H.264, below the 1080p ladder's first step, which the service has (Upgrades)
FILE_MEDIA = {
    "resolution": "1280x720",
    "videoCodec": "x264",
    "videoDynamicRangeType": "",
}
SERVICE_VIDEO = [{"codec": "AVC", "range": "SDR", "width": 1920, "height": 1080}]
# Audio (#459): the languages a file must have one of and the one preferred; the tracks of the episodes' files by
# episode id (Sonarr 5's mediaInfo): E01 has none accepted, E02 lacks the preferred one, the others have both
AUDIO = {"audio_accept": "en, fr", "audio_prefer": "fr"}
TRACKS = {1001: (["jpn"], []), 1002: (["eng"], ["fre"])}
# downstream.yaml with serve.dashboard.key: what the Downloader screen's log and the drain before a restart need
DASHBOARD_KEY = "dashboard-key-for-the-beta-tests"
DOWNLOADER_YAML = f"serve:\n  api_secret: x\n  dashboard:\n    key: {DASHBOARD_KEY}\n"
LOG_LINE = "downloader.serve: GET /api/download/jobs 200"  # the fake log's one record, as the server words it
FREED = 340_000_000  # what the fake serve's maintenance frees
# the offsite target: a WebDAV folder, its user and password
DAV_URL, DAV_USER, DAV_PASSWORD = (
    "https://dav.example.com/backups",
    "beta",
    "dav-secret",
)
# Decryption devices (#462): a Widevine file and a PlayReady one in downloader/WVDs and downloader/PRDs, the Widevine one
# the default; serve describes both, and tests a device by its name: REVOKED fails as revoked, any other passes with KEYS
WIDEVINE, PLAYREADY, REVOKED, KEYS = "beta_l3", "beta_sl2000", "beta_revoked_l3", 4
DEVICES_YAML = f"serve:\n  api_secret: x\ncdm:\n  default: {WIDEVINE}\n"
SERVICES = [
    {
        "tag": "ATVP",
        "url": "https://tv.apple.com",
        "help": "Apple TV+",
        "auth_methods": ["cookies", "credentials"],
        "cli_params": [],
    },
    {
        "tag": "DSNP",
        "url": "https://disneyplus.com",
        "help": "Disney+",
        "auth_methods": ["credentials"],
        "cli_params": [],
    },
]


def episodes(sid: int) -> list[dict]:
    out = []
    for n, days in enumerate(AIRED_DAYS_AGO, 1):
        aired = NOW - timedelta(days=days)
        has_file = n < 3
        out.append(
            {
                "id": sid * 1000 + n,
                "seriesId": sid,
                "seasonNumber": 1,
                "episodeNumber": n,
                "title": f"Episode {n}",
                "airDateUtc": aired.isoformat().replace("+00:00", "Z"),
                "airDate": aired.date().isoformat(),
                "hasFile": has_file,
                "monitored": True,
                "episodeFileId": sid * 1000 + n + 500 if has_file else 0,
            }
        )
    return out


def series(sid: int, eps: list[dict] | None = None) -> dict:
    _, tvdb, title, *_ = SERIES[sid - 1]
    eps = eps or episodes(sid)
    aired = [e for e in eps if e["airDateUtc"] <= NOW.isoformat()]
    return {
        "id": sid,
        "tvdbId": tvdb,
        "tmdbId": tvdb + 90000,
        "title": title,
        "titleSlug": title.lower().replace(" ", "-"),
        "year": NOW.year,
        "monitored": True,
        "status": "continuing",
        "path": f"/tv/{title}",
        "images": [],
        "qualityProfileId": 1,
        "statistics": {
            "episodeCount": len(aired),
            "episodeFileCount": sum(e["hasFile"] for e in eps),
        },
    }


def response(url: str, body, status: int = 200) -> requests.Response:
    r = requests.Response()
    r.status_code, r.url, r._content = status, url, json.dumps(body).encode()
    r.headers["Content-Type"] = "application/json"
    return r


class FakeSonarr:
    def __init__(self, downloads: Path):
        self.downloads = downloads  # the app's downloads folder, which Sonarr sees as SONARR_DOWNLOADS
        self.imports: list[dict] = []
        self.stored: dict[str, bytes] = {}  # what reached the offsite WebDAV folder, by file name
        self.monitored: dict[int, bool] = {}
        self.series_edits: list[dict] = []
        self.files: dict[int, int] = {}  # episode id -> the file an import gave it
        self.added: list[dict] = []  # episodes a test adds to the series' own, as airing_this_week does
        self.changed: dict[int, dict] = {}  # series id -> fields a test sets on it (seasonType, monitored: Sonarr 5's)
        self.radarr: list[dict] = []  # Radarr's movies (#132), as /api/v3/movie lists them
        self.radarr_import_error: str = ""  # when set, Radarr refuses DownloadedMoviesScan with this message
        self.radarr_manual_imports: list[dict] = []  # ManualImport items accepted by fake Radarr

    def episodes(self, sid: int) -> list[dict]:
        return [
            {
                **e,
                **({"hasFile": True, "episodeFileId": self.files[e["id"]]} if e["id"] in self.files else {}),
                **({"monitored": self.monitored[e["id"]]} if e["id"] in self.monitored else {}),
            }
            for e in episodes(sid) + [e for e in self.added if e["seriesId"] == sid]
        ]

    def series(self, sid: int) -> dict:
        return {
            **series(sid, self.episodes(sid)),
            **self.changed.get(sid, {}),
        }  # its file count follows what was imported

    @staticmethod
    def file(e: dict) -> dict:
        """An episode's file, its audio tracks and forced subtitles as TRACKS has them, else English and French."""
        audio, forced = TRACKS.get(e["id"], (["eng", "fre"], []))
        name = f"{SERIES[e['seriesId'] - 1][2]} - S01E{e['episodeNumber']:02}.mkv"
        return {
            "id": e["episodeFileId"],
            "seriesId": e["seriesId"],
            "path": f"/tv/{SERIES[e['seriesId'] - 1][2]}/Season 01/{name}",
            "relativePath": f"Season 01/{name}",
            "mediaInfo": {
                "audioStreams": [{"language": a} for a in audio],
                "subtitleStreams": [{"language": f, "forced": True} for f in forced],
            },
        }

    def seen(self, path: str) -> Path:
        return self.downloads / path.removeprefix(f"{SONARR_DOWNLOADS}/")

    def request(
        self,
        method: str,
        url: str,
        params=None,
        json=None,
        headers=None,
        data=None,
        auth=None,
        **_,
    ):
        """requests.Session.request, as requests.get and requests.post call it (method and url by keyword); the
        offsite WebDAV folder answers on the same network."""
        if url.startswith(f"{DAV_URL}/") and method.upper() == "PUT":
            if auth != (DAV_USER, DAV_PASSWORD):
                return response(url, {}, 401)
            self.stored[url.rsplit("/", 1)[1]] = data
            return response(url, {}, 201)
        if url.startswith(f"{RADARR_URL}/api/v3/"):  # Radarr answers only its status, and only to its own key
            if (headers or {}).get("X-Api-Key") != RADARR_KEY:
                return response(url, {"message": "Unauthorized"}, 401)
            if url == f"{RADARR_URL}/api/v3/system/status":
                return response(url, {"version": "5.14.0.9383"})
            if url == f"{RADARR_URL}/api/v3/movie":
                tmdb = (params or {}).get("tmdbId")
                return response(url, [m for m in self.radarr if not tmdb or m["tmdbId"] == int(tmdb)])
            if url == f"{RADARR_URL}/api/v3/movie/editor" and method.upper() == "PUT":
                assert set(json) == {"movieIds", "monitored"}
                rows = [m for m in self.radarr if m["id"] in json["movieIds"]]
                for movie in rows:
                    movie["monitored"] = json["monitored"]
                return response(url, rows)
            if m := re.fullmatch(rf"{re.escape(RADARR_URL)}/api/v3/movie/(\d+)", url):
                found = next((x for x in self.radarr if x.get("id") == int(m[1])), None)
                if found and method.upper() == "PUT":
                    found.update(json)
                return response(url, found, 200) if found else response(url, {"message": "NotFound"}, 404)
            if url == f"{RADARR_URL}/api/v3/manualimport":
                folder = str((params or {}).get("folder") or "").rstrip("/")
                local = self.downloads / folder.removeprefix("/radarr-dl").lstrip("/")
                items = (
                    [
                        {
                            "path": f"{folder}/{p.relative_to(local).as_posix()}",
                            "folderName": local.name,
                            "quality": {"quality": {"id": 19, "name": "WEBDL-1080p"}},
                            "languages": [{"id": 1, "name": "English"}],
                        }
                        for p in sorted(local.rglob("*"))
                        if p.is_file()
                    ]
                    if local.is_dir()
                    else []
                )
                return response(url, items)
            if url == f"{RADARR_URL}/api/v3/command" and method.upper() == "POST":
                if self.radarr_import_error:
                    return response(url, {"message": self.radarr_import_error}, 400)
                body = json or {}
                if body.get("name") == "ManualImport":
                    items = body.get("files") or []
                    if not items:
                        return response(url, {"message": "No files specified for ManualImport"}, 400)
                    for item in items:
                        raw_path = str(item.get("path") or "")
                        local = (
                            self.downloads / raw_path.removeprefix("/radarr-dl/").lstrip("/")
                            if raw_path.startswith("/radarr-dl/")
                            else None
                        )
                        if local is None or not local.is_file():
                            return response(url, {"message": f"File not found: {raw_path}"}, 400)
                        movie = next((x for x in self.radarr if x.get("id") == item.get("movieId")), None)
                        if movie is None or f"radarr-{movie['tmdbId']}/" not in raw_path:
                            return response(url, {"message": f"Wrong movie path: {raw_path}"}, 400)
                        old_id = int((movie.get("movieFile") or {}).get("id") or 900)
                        movie["hasFile"] = True
                        movie["movieFile"] = {"id": old_id + 1}
                        self.radarr_manual_imports.append(item)
                    return response(url, {"id": 77, "status": "completed"})
                for movie in self.radarr:
                    if not movie.get("hasFile") and f"radarr-{movie['tmdbId']}" in str(body.get("path") or ""):
                        movie["hasFile"] = True
                        movie["movieFile"] = {"id": 900 + int(movie["id"])}
                return response(url, {"id": 77, "status": "completed"})
            if url == f"{RADARR_URL}/api/v3/command/77":
                return response(url, {"id": 77, "status": "completed"})
            return response(url, {"message": "NotFound"}, 404)
        if not url.startswith(f"{SONARR_URL}/api/v5/"):
            raise requests.ConnectionError(f"offline: no {url} in the beta tests")
        if (headers or {}).get(
            "X-Api-Key"
        ) != SONARR_KEY:  # a masked key sent back by the page is refused, as Sonarr does
            return response(url, {"message": "Unauthorized"}, 401)
        parts = urlsplit(url)
        path = parts.path.removeprefix("/api/v5/")
        params = {
            **{k: v[0] for k, v in parse_qs(parts.query).items()},
            **(params or {}),
        }
        body = self.answer(method.upper(), path, params, json)  # requests.post asks for "post"
        return response(url, *body) if isinstance(body, tuple) else response(url, body)

    def answer(self, method: str, path: str, params: dict, body):
        everything = [e for sid, *_ in SERIES for e in self.episodes(sid)]
        if path == "system/status":
            return {"version": "5.0.0.2997"}
        if path == "series":
            found = [self.series(sid) for sid, *_ in SERIES]
            return [s for s in found if s["tvdbId"] == int(params["tvdbId"])] if "tvdbId" in params else found
        if path == "series/editor" and method == "PUT":
            self.series_edits.append(body)
            for sid in body["seriesIds"]:
                self.changed.setdefault(sid, {})["monitored"] = body["monitored"]
            return [self.series(sid) for sid in body["seriesIds"]]
        if path.startswith("series/"):
            sid = int(path.split("/")[1])
            if method == "PUT":
                self.changed.setdefault(sid, {})["monitored"] = body["monitored"]
            return self.series(sid)
        if path == "episode/monitor" and method == "PUT":
            self.monitored.update(dict.fromkeys(body["episodeIds"], body["monitored"]))
            return [{**e, "monitored": body["monitored"]} for e in everything if e["id"] in body["episodeIds"]]
        if path == "episode" and "seriesId" in params:
            found = self.episodes(int(params["seriesId"]))
            if params.get("includeSubresources") == "episodeFile":  # each file with its picture: what Upgrades reads
                return [
                    {
                        **e,
                        "episodeFile": {
                            "id": e["episodeFileId"],
                            "mediaInfo": FILE_MEDIA,
                            "dateAdded": NOW.isoformat(),
                            "releaseGroup": "",
                        },
                    }
                    if e["hasFile"]
                    else e
                    for e in found
                ]
            return found
        if path == "episode":
            ids = {int(i) for i in params.get("episodeIds") or []}
            return [{**e, "series": self.series(e["seriesId"])} for e in everything if e["id"] in ids]
        if path.startswith("episode/"):
            e = next(e for e in everything if e["id"] == int(path.split("/")[1]))
            return {**e, "series": self.series(e["seriesId"])}
        if path == "calendar":  # what aired from start to end: the sync's list of new episodes
            start, end = (datetime.fromisoformat(params[k]) for k in ("start", "end"))
            return [
                {**e, "series": self.series(e["seriesId"])}
                for e in everything
                if start <= datetime.fromisoformat(e["airDateUtc"]) <= end
            ]
        if path == "manualimport":  # the videos in the folder asked for
            folder = params.get("folder") or ""
            return [
                {
                    "path": f"{folder}/{f.name}",
                    "quality": {"quality": {"name": "WEBDL-1080p"}},
                    "languages": [{"id": 1, "name": "English"}],
                    "rejections": [],
                }
                for f in sorted(self.seen(folder).glob("*.mkv"))
            ]
        if path == "episodefile" and "seriesId" in params:
            return [self.file(e) for e in self.episodes(int(params["seriesId"])) if e["hasFile"]]
        if path in ("episodefile", "language"):
            return []
        if path == "rootfolder":
            return [{"path": "/tv"}]
        if path == "command" and method == "POST":
            self.imports.append(body)
            for file in body.get("files") or []:  # ManualImport, importMode move: the video leaves for the library
                self.seen(file["path"]).unlink()
                self.files.update(dict.fromkeys(file["episodeIds"], 9000 + len(self.imports)))
            return {"id": len(self.imports), "status": "completed"}
        if path.startswith("command/"):
            return {"id": int(path.split("/")[1]), "status": "completed"}
        return {"message": "NotFound"}, 404


# (series, episode, days from now, TVDB's finaleType): the Schedule's week, across several days
THIS_WEEK = [(1, 6, 1, None), (2, 6, 2, None), (1, 7, 3, "season")]


def airing_this_week(sonarr: FakeSonarr) -> None:
    """Episodes to come in the next days: Harbor Lights' next two (its second a season finale) and one of The Long Field,
    which is not managed. Harbor Lights' S01E04 aired three days ago and is missing: the late episode the sync tries again."""
    for row in THIS_WEEK:
        airing(sonarr, *row)


def airing(sonarr: FakeSonarr, sid: int, n: int, days: int, finale: str | None = None) -> None:
    """One more episode of a series' first season, airing that many days from now."""
    aired = NOW + timedelta(days=days)
    sonarr.added.append(
        {
            "id": sid * 1000 + n,
            "seriesId": sid,
            "seasonNumber": 1,
            "episodeNumber": n,
            "title": f"Episode {n}",
            "airDateUtc": aired.isoformat().replace("+00:00", "Z"),
            "airDate": aired.date().isoformat(),
            "hasFile": False,
            "monitored": True,
            "episodeFileId": 0,
            **({"finaleType": finale} if finale else {}),
        }
    )


class FakeDownloader:
    """FakeEngine-backed test Engine: downloads wait on JOB_PROMPT until answered and run until stopped; sign-ins wait on SIGN_IN_PROMPT."""

    def __init__(self, data_dir: Path | None = None):
        self.job_options: dict[str, dict] = {}
        self.jobs: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.answers: list[str] = []
        self.maintenance: list[str] = []  # the maintenance actions asked for, in order
        self.draining: dict[str, int] = {}  # what a drain before a restart finds running: {"downloading": 1}
        self.unsearchable: set[str] = set()  # services whose search finds nothing
        self.services: list[dict] = list(SERVICES)
        self.search_results: dict[str, list[dict]] = {}
        self.titles_by_source: dict[tuple[str, str], list[dict]] = {}
        self.tracks_by_source: dict[tuple[str, str], list[dict]] = {}
        self.tracks_payload_by_source: dict[tuple, dict] = {}
        self.films: dict[str, list[dict]] = {  # The Long Harbor's video tracks, per service that has it (#273)
            "ATVP": [{"codec": "HEVC", "range": "DV", "width": 3840, "height": 2160, "bitrate": 15200}],
            "DSNP": [{"codec": "AVC", "range": "SDR", "width": 1920, "height": 1080, "bitrate": 6400}],
        }
        self.described: list[dict] | None = []  # the devices serve describes (GET /api/cdm/devices)
        self.tested: list[str] = []  # the devices serve was asked to test, then to reprovision, in order
        self.remotes: list[str] = []  # its remote_services: a listing through one may wait on a login
        self.logins: list[dict] = []  # remote logins waiting on the person
        self.session_answer_override: dict | None = None
        self._startup_restart_keys: dict[str, object] | None = None

        paths = (
            EnginePaths(
                config=data_dir / "downloader" / "downstream.yaml",
                cookies=data_dir / "cookies",
                cache=data_dir / "cache",
                wvds=data_dir / "downloader" / "WVDs",
                prds=data_dir / "downloader" / "PRDs",
                downloads=data_dir / "downloads",
                temp=data_dir / "temp",
            )
            if data_dir is not None
            else None
        )
        self.engine = FakeEngine(
            paths=paths,
            log_lines=[f"{NOW:%H:%M:%S} INFO downloader.serve: GET /api/download/jobs 200"],
        )
        self._wire_engine()

    @property
    def proxy_refused(self) -> str:
        return self.engine._system._proxy_refused

    @proxy_refused.setter
    def proxy_refused(self, value: str) -> None:
        self.engine._system._proxy_refused = value

    def _wire_engine(self) -> None:
        eng = self.engine
        eng.on_call(
            "system.health",
            lambda *, policy=None: HealthInfo(status="ok", version="6.1.0", update_check={"update_available": False}),
        )
        eng.on_call(
            "catalogue.list_services",
            lambda *, remote=None, policy=None: ServiceCatalogue(services=list(self.services), load_errors=[]),
        )
        eng.on_call(
            "catalogue.list_relay_services",
            lambda *, force_refresh=False, policy=None: [
                RelayServices(name=r, services=list(self.services)) for r in self.remotes
            ],
        )
        eng.on_call(
            "system.config",
            lambda *, policy=None: EngineConfig(dl={}, cdm={}, remote_services=list(self.remotes)),
        )
        eng.on_call(
            "system.env_check",
            lambda *, policy=None: [
                DependencyCheck(name="ffmpeg", installed=True, version=None, required=True),
                DependencyCheck(name="dovi_tool", installed=False, version=None, required=False),
            ],
        )
        eng.on_call("system.status", lambda *, policy=None: {"errors": {"DSNP": {"401": 3}}})
        eng.on_call("system.sessions", lambda *, policy=None: [])
        eng.on_call(
            "system.logs",
            lambda *, since=0, level=None, logger=None, policy=None: LogPage(
                seq=1,
                records=[
                    {
                        "ts": NOW.timestamp(),
                        "level": "INFO",
                        "logger": "downloader.serve",
                        "msg": "GET /api/download/jobs 200",
                    }
                ],
            ),
        )
        eng.on_call("system.reload", self._reload)
        eng.on_call("system.clear_cache", self._clear_cache)
        eng.on_call("system.clear_temp", self._clear_temp)
        eng.on_call("catalogue.refresh_services", self._refresh_services)
        eng.on_call("jobs.clear_finished", self._clear_finished)
        eng.on_call("auth.list_relay_logins", self._list_relay_logins)
        eng.on_call("auth.submit_relay_login_input", self._submit_relay_login_input)
        eng.on_call("cdm.list_devices", self._list_cdm_devices)
        eng.on_call("cdm.inventory", self._inventory_cdm_devices)
        eng.on_call("cdm.test_device", self._test_cdm_device)
        eng.on_call("cdm.reprovision_playready", self._reprovision_cdm)
        eng.on_call("catalogue.search", self._search)
        eng.on_call("catalogue.list_titles", self._list_titles)
        eng.on_call("catalogue.list_tracks", self._list_tracks)
        eng.on_call("jobs.start", self._start_job)
        eng.on_call("jobs.list", lambda **kw: list(self.jobs.values()))
        eng.on_call("jobs.get", self._get_job)
        eng.on_call("jobs.cancel", self._cancel_job)
        eng.on_call("jobs.submit_input", self._submit_job_input)
        eng.on_call("auth.create_session", self._create_session)
        eng.on_call("auth.get_prompt", self._get_prompt)
        eng.on_call("auth.submit_prompt", self._submit_prompt)
        eng.on_call("auth.close_session", self._close_session)

    def _reload(
        self,
        *,
        config_path=None,
        reload_services: bool = True,
        drain: bool = True,
        policy=None,
    ) -> ReloadResult:
        if drain and any(self.draining.values()):
            raise EngineError(
                APIErrorCode.CONFLICT,
                "Downloader is still downloading: restart it once it is done",
            )
        if not drain and not reload_services and config_path is not None:
            from pathlib import Path

            import yaml

            from downstream.downloader.core.api.download_manager import configured_max_concurrent_downloads
            from downstream.downloader.core.server_runtime import RESTART_KEYS, parse_refresh_interval

            path = Path(config_path)
            if path.is_file():
                try:
                    raw = yaml.safe_load(path.read_text(encoding="utf8")) or {}
                except yaml.YAMLError as exc:
                    return ReloadResult(applied=False, error=str(exc))
                serve = raw.get("serve") if isinstance(raw, dict) and isinstance(raw.get("serve"), dict) else {}
                current = {
                    "remote_only": bool(serve.get("remote_only", False)),
                    "services_refresh_interval": parse_refresh_interval(serve),
                    "max_concurrent_downloads": configured_max_concurrent_downloads(serve),
                }
                baseline = (
                    self._startup_restart_keys
                    if self._startup_restart_keys is not None
                    else {
                        "remote_only": False,
                        "services_refresh_interval": 0,
                        "max_concurrent_downloads": 2,
                    }
                )
                changed = tuple(f"serve.{k}" for k in RESTART_KEYS if current[k] != baseline[k])
                if changed:
                    return ReloadResult(applied=False, restart_required=changed)
        return ReloadResult(applied=True, reloaded_at=NOW)

    def _clear_cache(self, *, policy=None) -> MaintenanceCleared:
        self.maintenance.append("clear-cache")
        return MaintenanceCleared(cleared=True, freed_bytes=0)

    def _clear_temp(self, *, policy=None) -> MaintenanceCleared:
        self.maintenance.append("clear-temp")
        return MaintenanceCleared(cleared=True, freed_bytes=FREED)

    def _refresh_services(self, *, policy=None) -> RefreshResult:
        self.maintenance.append("refresh-services")
        return RefreshResult(refreshed=True, repos=[])

    def _clear_finished(self, *, policy=None) -> int:
        self.maintenance.append("clear-finished")
        return 0

    def _list_relay_logins(self, *, policy=None) -> list[RelayLogin]:
        out: list[RelayLogin] = []
        for lg in self.logins:
            raw_obs = lg.get("authentication")
            obs = None
            if isinstance(raw_obs, dict):
                try:
                    obs = AuthenticationObservation.from_dict(raw_obs)
                except ValueError:
                    obs = None
            approval = lg.get("approval")
            out.append(
                RelayLogin(
                    id=str(lg.get("id") or ""),
                    service=str(lg.get("service") or ""),
                    remote=str(lg.get("remote") or ""),
                    prompt=lg.get("prompt"),
                    approval=dict(approval) if isinstance(approval, dict) else None,
                    authentication=obs,
                )
            )
        return out

    def _submit_relay_login_input(self, login_id: str, response: str, *, policy=None) -> None:
        login = next((lg for lg in self.logins if lg["id"] == login_id), None)
        if login is None:
            raise self.error(404, "no such login")
        self.answers.append(response)
        login["prompt"] = None

    def _list_cdm_devices(self, *, policy=None) -> list[dict]:
        if self.described is None:
            raise self.error(404, "no GET /api/cdm/devices in the fake Downloader")
        return list(self.described)

    def _inventory_cdm_devices(self, *, wvds=None, prds=None, policy=None) -> list[dict]:
        if self.described is None:
            raise self.error(503, "CDM device inspection is unavailable")
        from downstream.downloader.core.cdm.inventory import scan_local_devices

        found = scan_local_devices(wvds, prds) if wvds is not None and prds is not None else []
        by_key = {(str(d["kind"]).lower(), d["name"]): dict(d) for d in self.described}
        enriched: list[dict] = []
        for item in found:
            extra = by_key.get((item["kind"].lower(), item["name"]))
            if extra is not None:
                item = {
                    **item,
                    "level": str(extra.get("level") or item.get("level") or ""),
                    "type": str(extra.get("type") or item.get("type") or ""),
                    "info": extra,
                }
            enriched.append(item)
        return enriched

    def _test_cdm_device(self, kind: str, name: str, *, wvds=None, prds=None, policy=None) -> CdmTestResult:
        self.tested.append(name)
        if name == REVOKED:
            return CdmTestResult(
                ok=False,
                revoked=True,
                error="The device is revoked: the licence server refused it",
                keys=0,
            )
        return CdmTestResult(ok=True, revoked=False, error=None, keys=KEYS)

    def _reprovision_cdm(self, name: str, *, wvds=None, prds=None, policy=None) -> CdmReprovisionResult:
        self.tested.append(f"reprovision {name}")
        return CdmReprovisionResult(backup=f"{name}.prd.bak", device={"name": name})

    def _search(self, service: str, query: str, *, options=None, remote=None, policy=None) -> SearchResult:
        if service in self.unsearchable:
            return SearchResult(results=[], count=0)
        if service in self.search_results:
            hits = [r for r in self.search_results[service] if query.lower() in str(r.get("title", "")).lower()]
            return SearchResult(results=hits, count=len(hits))
        hits = [
            {
                "id": url.rsplit("/", 1)[1],
                "title": title,
                "url": url,
                "type": "series",
            }
            for _, _, title, url, _ in SERIES
            if query.lower() in title.lower()
        ]
        if service in self.films and query == FILM["title"]:
            hits.append({"id": FILM_PAGES[service], "title": query, "type": "movie"})
        return SearchResult(results=hits, count=len(hits))

    async def _list_titles(
        self, service: str, title_id: str, *, options=None, remote=None, policy=None
    ) -> TitlesResult:
        import asyncio

        end = time.monotonic() + 10
        while any(lg.get("prompt") for lg in self.logins) and time.monotonic() < end:
            await asyncio.sleep(0.05)
        if (service, title_id) in self.titles_by_source:
            return TitlesResult(titles=list(self.titles_by_source[(service, title_id)]))
        title, season = next(
            ((t, s) for _, _, t, url, s in SERIES if title_id in (url, url.rsplit("/", 1)[1])),
            (None, None),
        )
        if service in self.films and title_id == FILM_PAGES[service]:  # one movie, the year Radarr gives (#132)
            return TitlesResult(titles=[{"type": "movie", "name": FILM["title"], "year": FILM["year"]}])
        if title is None:
            raise self.error(404, "no such title")
        return TitlesResult(
            titles=[
                {
                    "type": "episode",
                    "season": season,
                    "number": n,
                    "name": f"Episode {n}",
                    "series_title": title,
                    "availability": {"access": "granted"},
                }
                for n, days in enumerate(AIRED_DAYS_AGO, 1)
                if days > 0
            ],
        )

    def _list_tracks(
        self, service: str, title_id: str, *, wanted=None, options=None, remote=None, policy=None
    ) -> TrackList:
        if service in self.films and title_id == FILM_PAGES[service]:
            languages = [{"language": "en"}, {"language": "fr"}]
            return TrackList(
                raw={
                    "video": self.films[service],
                    "audio": languages,
                    "subtitles": languages[:1],
                    **self.tracks_payload_by_source.get((service, title_id), {}),
                }
            )
        keys = [wanted] if isinstance(wanted, str) else list(wanted or [])
        video = self.tracks_by_source.get((service, title_id), SERVICE_VIDEO)
        episodes_out = []
        for key in keys:
            payload = (
                self.tracks_payload_by_source.get((service, title_id, key))
                or self.tracks_payload_by_source.get((service, title_id))
                or {}
            )
            if payload.get("error"):
                raise self.error(502, str(payload["error"]))
            episodes_out.append(
                {
                    "title": {"season": int(key[1:3]), "number": int(key[4:6])},
                    "video": payload.get("video", video),
                    "audio": payload.get("audio", [{"language": "en"}]),
                    "subtitles": payload.get("subtitles", [{"language": "en"}]),
                    **({"chapters": payload["chapters"]} if "chapters" in payload else {}),
                }
            )
        return TrackList(raw={"episodes": episodes_out})

    def _start_job(self, service: str, title_id: str, *, options=None, remote=None, policy=None) -> JobStarted:
        body = options or {}
        job_id = uuid.uuid4().hex
        self.job_options[job_id] = dict(body)
        self.jobs[job_id] = {
            "job_id": job_id,
            "status": "downloading",
            "progress": 10.0,
            "service": service,
            "current_title": "Harbor Lights",
            "input_prompt": JOB_PROMPT,
            "wanted": body.get("wanted"),
        }
        return JobStarted(job_id=job_id, status="downloading", created_time=NOW.isoformat())

    def _get_job(self, job_id: str, *, policy=None) -> dict:
        job = self.jobs.get(job_id)
        if job is None:
            raise self.error(404, "no such job")
        return job

    def _cancel_job(self, job_id: str, *, policy=None) -> CancelOutcome:
        job = self.jobs.get(job_id)
        if job is None:
            raise self.error(404, "no such job")
        job["status"] = "cancelled"
        return CancelOutcome(job_id=job_id, action="cancelled")

    def _submit_job_input(self, job_id: str, response: str, *, policy=None) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            raise self.error(404, "no such job")
        self.answers.append(response)
        job["input_prompt"] = None

    def _create_session(
        self, service: str, *, title_id=None, auth_only=False, options=None, policy=None
    ) -> AuthSessionCreated:
        session_id = uuid.uuid4().hex
        self.sessions[session_id] = {
            "prompt": SIGN_IN_PROMPT,
            "authentication": {"state": "waiting", "method": "credentials"},
        }
        return AuthSessionCreated(
            session_id=session_id,
            service=service,
            status=AuthStatus.PENDING_INPUT,
        )

    def _get_prompt(self, session_id: str, *, policy=None) -> PromptState:
        raw = self.sessions.get(session_id)
        if raw is None:
            raise self.error(404, "no such session")
        raw_obs = raw.get("authentication")
        obs = None
        if isinstance(raw_obs, dict):
            try:
                obs = AuthenticationObservation.from_dict(raw_obs)
            except ValueError:
                obs = None
        approval = raw.get("approval")
        state_val = (raw.get("authentication") or {}).get("state")
        auth_status = (
            AuthStatus.PENDING_INPUT
            if raw.get("prompt") or state_val == "waiting"
            else AuthStatus.AUTHENTICATED
            if state_val == "authenticated"
            else AuthStatus.FAILED
            if state_val == "error"
            else AuthStatus.AUTHENTICATING
        )
        return PromptState(
            status=auth_status,
            prompt=raw.get("prompt"),
            ask_id=raw.get("ask_id"),
            approval=dict(approval) if isinstance(approval, dict) else None,
            authentication=obs,
        )

    def _submit_prompt(self, session_id: str, response: str, *, ask_id=None, policy=None) -> None:
        if session_id not in self.sessions:
            raise self.error(404, "no such session")
        self.answers.append(response)
        if self.session_answer_override is not None:
            self.sessions[session_id] = dict(self.session_answer_override)
        else:
            self.sessions[session_id] = {"authentication": {"state": "authenticated", "method": "credentials"}}

    def _close_session(self, session_id: str, *, policy=None) -> dict[str, str]:
        if session_id not in self.sessions:
            raise self.error(404, "no such session")
        del self.sessions[session_id]
        return {"status": "closed"}

    @staticmethod
    def error(status: int, message: str) -> EngineError:
        code = APIErrorCode.NOT_FOUND if status == 404 else APIErrorCode.SERVICE_ERROR
        return EngineError(code, f"Downloader: HTTP {status}: {message}", http_status=status)


CONNECTIONS = {
    "sonarr_url": SONARR_URL,
    "sonarr_api_key": SONARR_KEY,
    "sonarr_downloads": SONARR_DOWNLOADS,
}


def connections(server) -> dict:
    """What config.yaml holds of CONNECTIONS: a setup or a restore must save all of it."""
    settings = server.config()["settings"]
    return {key: settings.get(key) for key in CONNECTIONS}


def jobs_for(server, episode: str) -> list[dict]:
    return [job for job in server.downloader.jobs.values() if job["wanted"] == [episode]]


def searchable_services(server) -> None:
    """Advertise the fake search API for series discovery in listing correction tests."""
    server.downloader.services = [{**service, "has_search": True} for service in server.downloader.services]


def edit_listing(page: Page, service: str = "Apple TV+"):
    region = page.get_by_role("region", name="Available Services")
    row = region.get_by_role("region", name=service, exact=True)
    row.get_by_role("button", name=re.compile("Edit match and numbering|Confirm or correct match")).click()
    panel = page.locator("dialog.match-panel[open]")
    expect(panel).to_be_visible()
    return panel


def configured(data: Path) -> dict:
    """An install set up with the fakes: Harbor Lights managed on ATVP since 60 days."""
    return {
        "settings": {
            "sonarr_url": SONARR_URL,
            "sonarr_api_key": SONARR_KEY,
            "sonarr_downloads": SONARR_DOWNLOADS,
            "downloads": str(data / "downloads"),
            "cookies_dir": str(data / "cookies"),
            "downloader_config_dir": str(data / "downloader"),
            "timezone": "UTC",
            "country": "US",
        },
        "series": {
            900001: {
                "service": "ATVP",
                "title": SERIES[0][3],
                "file_name": "Harbor Lights",
                "since": (NOW - timedelta(days=60)).isoformat(),
            }
        },
    }


FILM_PAGES = {"ATVP": "umc.cmc.longharbor", "DSNP": "the-long-harbor"}  # the film's id on each service
FILM = {"id": 1, "tmdbId": 700001, "title": "The Long Harbor", "year": 2021, "monitored": True, "hasFile": False}


def with_radarr(data: Path) -> dict:
    """configured, with Radarr set up, The Long Harbor's options in YAML, and a series on Disney+ too: a movie is
    searched on both services (#273)."""
    config = configured(data)
    config["settings"].update(
        {"radarr_url": RADARR_URL, "radarr_api_key": RADARR_KEY, "radarr_downloads": "/radarr-dl"}
    )
    config["series"][900002] = {"service": "DSNP", "title": SERIES[1][3], "file_name": SERIES[1][2]}
    config["movies"] = {FILM["tmdbId"]: {"options": {"--proxy": "http://user:hunter2@proxy:3128"}}}
    return config


def upgradable(data: Path) -> dict:
    """Harbor Lights on the built-in 1080p ladder: its two files, 720p (FILE_MEDIA), are below what the service has."""
    config = configured(data)
    config["settings"]["quality_ladder"] = "1080p"
    return config


def upgrades(server, page: Page) -> dict:
    return page.request.get(f"{server.url}/api/upgrades").json()


def with_files(route: Route) -> None:
    """GET /api/upgrades with each find's file id, which the page sends back with Replace (#535). main's server records it
    (#533), this branch's may not yet: the fake Sonarr's file of an episode is its id plus 500 (episodes), so the same either way,
    and never the episode's own id, so a page that sent episode ids for file ids fails."""
    answer = route.fetch()
    found = answer.json()
    route.fulfill(
        response=answer,
        json={
            **found,
            "items": [{"episodeFileId": i["episodeId"] + 500, **i} for i in found["items"]],
        },
    )


def checked(server, page: Page) -> dict:
    """A check started, waited on to its end: UPGRADE_PAUSE, two seconds between two asks of a service, is none here."""
    server.web.UPGRADE_PAUSE = 0
    r = page.request.post(f"{server.url}/api/upgrades/check", headers=HEADERS)
    assert r.ok, r.text()
    wait_until(
        lambda: upgrades(server, page)["checked"] and not upgrades(server, page)["scan"]["running"],
        15,
    )
    return upgrades(server, page)


def tooled(server) -> None:
    """The Downloader screen's install: serve.dashboard.key in downstream.yaml (its log, its errors), its Cache folder seen,
    and a job downloading on Apple TV+."""
    (server.data / "downloader" / "downstream.yaml").write_text(DOWNLOADER_YAML)
    (server.data / "cache" / "ATVP").mkdir(parents=True, exist_ok=True)
    server.web.sonarr_sync.SETTINGS["cache_dir"] = str(server.data / "cache")
    server.downloader.jobs["0f1e2d3c4b5a"] = {
        "job_id": "0f1e2d3c4b5a",
        "status": "downloading",
        "progress": 64.0,
        "service": "ATVP",
        "current_title": "Harbor Lights S01E03",
        "wanted": ["S01E03"],
    }


@functools.lru_cache(maxsize=8)
def device_file(kind: str, level: int = 3) -> bytes:
    """Build a minimal valid Widevine (.wvd) or PlayReady (.prd) device file for real certificate inspection."""
    if kind == "Widevine":
        from Cryptodome.PublicKey import RSA
        from pywidevine.device import Device as WidevineDevice
        from pywidevine.device import DeviceTypes
        from pywidevine.license_protocol_pb2 import ClientIdentification, DrmCertificate, SignedDrmCertificate

        key = RSA.generate(1024)
        cert = DrmCertificate(system_id=22590)
        signed = SignedDrmCertificate(drm_certificate=cert.SerializeToString())
        cid = ClientIdentification(token=signed.SerializeToString())
        return WidevineDevice(
            type_=DeviceTypes.ANDROID,
            security_level=level,
            flags=None,
            private_key=key.export_key("DER"),
            client_id=cid.SerializeToString(),
        ).dumps()
    from construct import Container, ListContainer
    from pyplayready.crypto.ecc_key import ECCKey
    from pyplayready.device import Device as PlayReadyDevice
    from pyplayready.system.bcert import (
        BCertCertType,
        BCertFlag,
        BCertObjFlag,
        BCertObjType,
        CertificateChain,
        _BCertStructs,
    )

    sl = 2000 if level == 3 else level
    group_key, enc_key, sign_key = ECCKey.generate(), ECCKey.generate(), ECCKey.generate()
    basic = Container(
        cert_id=b"\x01" * 16,
        security_level=sl,
        flags=BCertFlag.EMPTY,
        cert_type=BCertCertType.DEVICE,
        public_key_digest=sign_key.public_sha256_digest(),
        expiration_date=0xFFFFFFFF,
        client_id=b"\x02" * 16,
    )
    basic_attr = Container(
        flags=BCertObjFlag.MUST_UNDERSTAND,
        tag=BCertObjType.BASIC,
        length=len(_BCertStructs.BasicInfo.build(basic)) + 8,
        attribute=basic,
    )
    mfr_name = b"Hisense\x00"
    mfr = Container(
        flags=BCertFlag.EMPTY,
        manufacturer_name_length=len(mfr_name),
        manufacturer_name=mfr_name,
        model_name_length=0,
        model_name=b"",
        model_number_length=0,
        model_number=b"",
    )
    mfr_attr = Container(
        flags=BCertFlag.EMPTY,
        tag=BCertObjType.MANUFACTURER,
        length=len(_BCertStructs.ManufacturerInfo.build(mfr)) + 8,
        attribute=mfr,
    )
    cert_c = Container(
        signature=b"CERT",
        version=1,
        total_length=0,
        certificate_length=0,
        attributes=ListContainer([basic_attr, mfr_attr]),
    )
    built = _BCertStructs.BCert.build(cert_c)
    cert_c.certificate_length = len(built)
    cert_c.total_length = len(built)
    chain_c = Container(
        signature=b"CHAI",
        version=1,
        total_length=0,
        flags=0,
        certificate_count=1,
        certificates=ListContainer([cert_c]),
    )
    chain_c.total_length = len(_BCertStructs.BCertChain.build(chain_c))
    return PlayReadyDevice(
        group_key=group_key.dumps(),
        encryption_key=enc_key.dumps(),
        signing_key=sign_key.dumps(),
        group_certificate=CertificateChain(chain_c).dumps(),
    ).dumps(version=3)


def devised(server) -> None:
    """The Devices screen's install: downstream.yaml's cdm: section, a .wvd and a .prd, each described by serve."""
    folder = server.data / "downloader"
    (folder / "downstream.yaml").write_text(DEVICES_YAML)
    for sub, name, kind, suffix in (
        ("WVDs", WIDEVINE, "Widevine", ".wvd"),
        ("PRDs", PLAYREADY, "PlayReady", ".prd"),
    ):
        (folder / sub).mkdir(parents=True, exist_ok=True)
        (folder / sub / f"{name}{suffix}").write_bytes(device_file(kind))
    server.downloader.described = [
        {
            "kind": "widevine",
            "name": WIDEVINE,
            "company": "Google",
            "model": "Pixel 6",
            "system_id": 22590,
            "level": "L3",
        },
        {
            "kind": "playready",
            "name": PLAYREADY,
            "company": "Hisense",
            "model": "Smart TV",
            "level": "SL2000",
            "expires": (NOW + timedelta(days=90)).isoformat(),
            "reprovisionable": True,
        },
    ]


def offsite(page, server, **settings):
    """POST /api/backup/offsite as the Backups screen sends it: the fake WebDAV folder, with the password."""
    where = {
        "backup_remote": "webdav",
        "backup_remote_url": DAV_URL,
        "backup_remote_user": DAV_USER,
        "backup_remote_secret": DAV_PASSWORD,
        "backup_passphrase": "a long beta passphrase",
        **settings,
    }
    return page.request.post(
        f"{server.url}/api/backup/offsite",
        data={"password": PASSWORD, "settings": where},
        headers=HEADERS,
    )


DROPPED_BY_THE_SERVER = {("settings", "downloader_temp_dir")}  # check_settings drops it on every save (web.py)


def rich(data: Path) -> dict:
    """A config.yaml with a key in every unit the UI saves, the secrets the browser never gets among them."""
    config = configured(data)
    config["settings"].update(
        {
            "sonarr_public_url": "https://sonarr.example.com",
            "tmdb_api_key": "tmdb-secret",
            "sync_every_hours": 3,
            "auto_days": 21,
            "leftovers_days": 7,
            "history_keep": 200,
            "backup_every_days": 1,
            "backup_keep": 9,
            "backup_remote": "webdav",
            "backup_remote_url": "https://dav.example.com/backups",
            "backup_remote_user": "beta",
            "backup_remote_secret": "dav-secret",
            "backup_passphrase": "backup-secret",
            "audio_accept": "en, fr",
            "download_from": "01:00",
            "download_to": "07:00",
            "spoiler_free": True,
            "downloader_temp_dir": "/tmp/downloader",
        }
    )
    # release_day: -14 (two weeks before airing) to 1 (the day after), as PUT /api/config checks it; the proxy's password
    # reaches the browser masked
    config["series"][900001].update(
        {
            "season_offset": 1,
            "season_offset_from": 2,
            "release_day": -2,
            "release_time": "21:00",
            "parts": 2,
            "options": {
                "--quality": "2160",
                "--proxy": "http://user:secret@proxy.example.com:8080",
            },
            "spoiler_free": False,
            "fallback": {
                "service": "DSNP",
                "title": "https://disneyplus.com/series/harbor-lights",
            },
            "season_pages": {2: {"url": "https://tv.apple.com/show/harbor-lights-season-2"}},
            "audio_accept": "en, fr",
            "ladder": "1080p",
        }
    )
    config.update(
        {
            "defaults": {"--quality": "1080", "--sub-format": "srt"},
            "service_defaults": {"ATVP": {"service_options": {"--region": "us"}}},
            "notifications": {
                "targets": [{"url": "ntfys://ntfy.sh/beta-topic", "levels": ["error"]}],
                "quiet": {"from": "23:00", "to": "07:30"},
            },
            "tmdb_countries": ["US", "FR"],
            "hidden_series": [900002],
        }
    )
    return config


def saved_listing_leaves(config: dict) -> dict:
    """Check every original rich fixture key after its two legacy links move into sources."""
    show = config["series"][900001]
    first, second = show["sources"]
    assert not show.get("fallback")
    assert (first["service"], first["title"]) == (show["service"], show["title"])
    show.update(first, fallback=second)
    return leaves(config)


def leaves(value, path=()) -> dict:
    """Every leaf of a config, by its path of keys."""
    if isinstance(value, dict):
        return {p: v for k, child in value.items() for p, v in leaves(child, (*path, k)).items()}
    return {path: value}


SEEDED = NOW - timedelta(hours=2)  # the seeded runs are of today: a run that ends clears away those over 60 days old
FAILED_RUN = f"{SEEDED:%Y%m%d-%H%M%S}-000000-900001-S01E03"  # the sync leaves S01E03: it aired over auto_days (14) ago
OVERWRITTEN, OVERWRITING = (
    "Video  40%",
    "Video 100%",
)  # a progress line written over itself after a bare \r
FAILED_LOG = (
    f"{OVERWRITTEN}\r{OVERWRITING}\r\n\x1b[31m  ERROR : session expired\x1b[0m\r\n"
    "\x1b[31m\u2717 Download failed: session expired\x1b[0m\r\n"
)
WAITING_TO_IMPORT = "downloader-900001-S01E02"
WAITING_TO_DELETE = "downloader-900001-S01E01"


def _seed_run_cards(data: Path, items: list[tuple[str, dict]]) -> None:
    from downstream.web.state_db import StateDB

    db = StateDB.for_path(data / "state.db")
    db.upsert_runs(items)


def seed_downloads(data: Path) -> None:
    """A failed download in the history (with its log) and two episodes waiting in the downloads folder, each with
    the run that left it there: what waits is named by its last run's series."""
    runs = data / "runs"
    runs.mkdir(exist_ok=True)
    started = SEEDED
    cards: list[tuple[str, dict]] = [
        (
            FAILED_RUN,
            {
                "id": FAILED_RUN,
                "series": "Harbor Lights",
                "tvdbId": 900001,
                "sxxeyy": "S01E03",
                "service": "ATVP",
                "kind": "auto",
                "started": started.isoformat(),
                "ended": (started + timedelta(minutes=1)).isoformat(),
                "outcome": "failed",
                "episodeId": 1003,
                "step": "done",
                "tracks": [],
                "cause": "session expired",
                "detail": "",
                "attempts": 1,
            },
        )
    ]
    (runs / f"{FAILED_RUN}.log").write_text(FAILED_LOG)
    for n, folder in enumerate((WAITING_TO_IMPORT, WAITING_TO_DELETE), 1):
        kept = f"{started:%Y%m%d-%H%M%S}-00000{n}-900001-{folder[-6:]}"
        cards.append(
            (
                kept,
                {
                    "id": kept,
                    "series": "Harbor Lights",
                    "tvdbId": 900001,
                    "sxxeyy": folder[-6:],
                    "service": "ATVP",
                    "kind": "auto",
                    "started": started.isoformat(),
                    "ended": (started + timedelta(minutes=n)).isoformat(),
                    "outcome": "kept",
                    "step": "done",
                    "tracks": [],
                    "cause": "Download only: not imported",
                    "detail": "",
                    "attempts": 1,
                },
            )
        )
        waiting = data / "downloads" / folder
        waiting.mkdir(parents=True)
        (waiting / f"Harbor.Lights.{folder[-6:]}.1080p.WEB-DL.mkv").write_bytes(bytes(4096))
    _seed_run_cards(data, cards)


HISTORY = [
    ("S01E01", "ATVP", 0, 4, "downloaded"),
    ("S01E02", "ATVP", 1, 6, "downloaded"),
    ("S01E03", "DSNP", 1, 2, "failed"),
    ("S01E04", "ATVP", 20, 10, "downloaded"),
    ("S01E05", "ATVP", 50, 3, "downloaded"),
]  # (episode, service, days ago, minutes, outcome)


def seed_history(data: Path) -> None:
    """Downloads that ended over the last eight weeks and before, for Stats: four of the last 30 days, one of 50 days ago."""
    cards: list[tuple[str, dict]] = []
    for n, (episode, service, days, minutes, outcome) in enumerate(HISTORY):
        started = SEEDED - timedelta(days=days)
        run = f"{started:%Y%m%d-%H%M%S}-00010{n}-900001-{episode}"
        cards.append(
            (
                run,
                {
                    "id": run,
                    "series": "Harbor Lights",
                    "tvdbId": 900001,
                    "sxxeyy": episode,
                    "service": service,
                    "kind": "manual",
                    "started": started.isoformat(),
                    "ended": (started + timedelta(minutes=minutes)).isoformat(),
                    "outcome": outcome,
                    "step": "done",
                    "tracks": [],
                    "cause": "" if outcome == "downloaded" else "session expired",
                    "detail": "",
                    "attempts": 1,
                },
            )
        )
    _seed_run_cards(data, cards)


def ask_audio(episode: int = 1003, *, watched: bool = False) -> str:
    """An audio question waiting in the inbox, as sync.py asks it of a file from another source; the answer's key.
    watched: the episode is watched for French, as when the hourly check asks, so the server takes an answer to it."""
    import downstream.web.sync  # as the test's server loaded it again

    ep = {
        "id": episode,
        "series": {"title": "Harbor Lights", "tvdbId": 900001},
        "seasonNumber": 1,
        "episodeNumber": episode % 1000,
    }
    if watched:
        downstream.web.sync.note_upgrade(ep, {"service": "ATVP"}, f"S01E{episode % 1000:02}", "fr")
    downstream.web.sync.ask_audio(
        ep,
        {"service": "ATVP"},
        "fr",
        {"path": f"/tv/Harbor Lights/S01E0{episode % 1000}.mkv"},
    )
    return f"audio:{episode}"


def save_config(page: Page, url: str, units: dict):
    """PUT /api/config as the page saves: the config as /api/state gave it, the units named here replaced (a series
    unit "series:<tvdb>" set to None stops managing it), and only those named as changed."""
    config = page.request.get(f"{url}/api/state").json()["config"]
    base = config.pop("versions")
    body = {**config, "changed": list(units), "base": base}
    for unit, value in units.items():
        section, _, key = unit.partition(":")
        if not key:
            body[section] = value
        elif value is None:
            body["series"].pop(key, None)
        else:
            body["series"][key] = value
    return page.request.put(f"{url}/api/ui/config", data=body, headers=HEADERS)


SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"


def is_webkit(page: Page) -> bool:
    return page.context.browser.browser_type.name == "webkit"


def activate(control: Locator) -> None:
    """Click a control whose focus the test checks next. Safari on a Mac doesn't focus a clicked button, so WebKit
    focuses it and presses Enter."""
    if is_webkit(control.page):
        control.press("Enter")
    else:
        control.click()


def tab_key(page: Page) -> str:
    """The key that reaches links and buttons: Safari on a Mac skips them with Tab alone."""
    return "Alt+Tab" if is_webkit(page) else "Tab"


def assert_accessible(page: Page) -> None:
    page.wait_for_function(SETTLED)  # text still fading in has too little contrast
    results = Axe().run(page)
    assert results.violations_count == 0, results.generate_report()


def on_screen(where: Page | Locator, text: str | re.Pattern, *, exact: bool = False) -> Locator:
    """Text a person sees: in the open sheet, else in main (or in where, a part of the page), never #live, the screen reader's
    copy, which page.get_by_text also finds and an open sheet holds. Assert an announcement on page.locator("#live")."""
    page, scope = (
        (where, where.locator("body:not(:has(dialog[open])) main, dialog[open]"))
        if isinstance(where, Page)
        else (where.page, where)
    )
    return scope.get_by_text(text, exact=exact).and_(page.locator(":not(#live)"))


def wait_until(check: Callable[[], object], timeout: float = 5.0) -> None:
    """For what the server or a fake does after a click, which the page alone cannot show."""
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise AssertionError(f"still not true after {timeout} s")
        time.sleep(0.05)


def _until_route(page: Page, check: Callable[[], bool], timeout_ms: int = 5_000) -> None:
    """Pump Playwright's event loop while waiting on an intercepted route."""
    remaining_ms = timeout_ms
    while not check():
        if remaining_ms <= 0:
            raise AssertionError(f"route condition still not true after {timeout_ms} ms")
        step_ms = min(50, remaining_ms)
        page.wait_for_timeout(step_ms)
        remaining_ms -= step_ms
