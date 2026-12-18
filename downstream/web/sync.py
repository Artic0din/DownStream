"""Download Sonarr's missing episodes with Downloader, then have Sonarr import them.

config.yaml, written by the web page or by hand, maps a series' TVDB id (shown in
Sonarr) to what Downloader needs. Options are keyed by their long flag, as on Downloader's
command line; a flag set to true is on, false or empty is left out:

    defaults:                    # Downloader options for every series
      --quality: "1080"
    service_defaults:            # then per service, before the series' own
      ATV: {options: {--profile: alt}, service_options: {}, backend: vpn, ladder: 1080p}  # its serve, its ladder
    series:
      123456:
        service: M6
        title: https://www.m6.fr/...
        options: {--a-lang: fr}  # override the defaults for this series
        service_options: {}      # options of the service itself
        season_map: {34: 29}     # Sonarr season -> the service's numbering of it
        episode_offset: -1       # added to Sonarr's episode number on the service
        season_offset: 3         # added to Sonarr's season number on the service,
        season_offset_from: 8    # from this season on (default 1); season_map wins over it
        episode_map:             # exceptions, ahead of both: a part can be picked with .N
          S34E06: S29E05.2
        file_name: Koh-Lanta     # show name in file names and MKV titles; defaults to Sonarr's
        since: 2026-09-24T10:00:00+00:00  # set by the web page when the series gets a service
        release_time: "23:30"    # the service publishes then (local time): the web page tries
        release_zone: Europe/Paris  # read release_time on this zone's clock (a service abroad), else local
        broadcast:               # its own airing dates, in place of Sonarr's (a channel ahead of TVDB):
          from: S01E01           #   the first episode it dates, then every one after it
          start: 2026-09-30      #   that episode's evening,
          time: "20:39"          #   at that time (local),
          every: weekly          #   then weekly on `days` (0 Monday … 6 Sunday), or daily,
          days: [1]
          per_evening: 1         #   so many episodes an evening,
          evenings: {2026-10-07: 2, 2026-10-21: 0}  # but so many on these (0: no broadcast)
          gap: 43                #   the next one of an evening 43 min later (else all at `time`)
        release_gap: 50          # two the same evening: the next one tried 50 min later (its airing)
        release_day: 0           # from then on, every 30 s for 10 min; 1 = the day after airing,
                                 # -3 = three days before it airs (a platform ahead of the channel)
        join_parts: true         # join an episode's parts into one file (default)
        parts: 2                 # each episode comes in 2 parts: wait for all of them (default: any)
        episode_name: joined     # drop it from file names: keep, always, or joined (default)
        ladder: 1080p            # its quality ladder (off: none); else its service's, else the settings'
        download_only: true      # never imported: it waits for an import by hand; else the settings'
    quality_ladders:             # steps tried in order against the episode's tracks (BUILTIN_LADDERS until set)
      - {name: 1080p, steps: [{codec: AVC, range: SDR, min: 1080, max: 1080}]}
    notifications:
      urls: [discord://…, tgram://…]  # Apprise URLs: https://github.com/caronc/apprise#supported-notifications
      success: true              # episode downloaded and handed to Sonarr
      warning: true              # still unavailable a while after airing (once per episode)
      error: true                # Downloader or Sonarr failed

The automatic sync only goes after new episodes: aired since the series was handed to
Downloader (`since`), within AUTO_DAYS of airing. Older ones are downloaded by hand,
from the series' episode list in the web page.

Each episode downloads into its own folder of the downloads folder, named after the
TVDB id and SxxEyy. That folder only survives when a file landed in it, so it doubles as
the "already downloaded" marker: an episode Sonarr has not imported yet is not
downloaded twice, and one the service does not offer yet is retried next run.

Before Sonarr imports it, an episode the service split into parts (Downloader names
them SxxEyy.Part.N) is joined back into one file, and the file and its MKV title get
Sonarr's show name and numbering. The import names the series and episode by id, so
it works whatever the service calls the show.
"""

import bisect
import contextlib
import contextvars
import copy
import errno
import functools
import glob
import hashlib
import inspect
import json
import queue
import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
import uuid
import time
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo as ZoneInfo
from zoneinfo import available_timezones

import apprise
import requests
import yaml

from downstream.downloader.core.authentication import (
    TERMINAL_AUTHENTICATION_STATES as _TERMINAL_AUTH_ENUMS,
    AuthenticationObservation,
)
from downstream.downloader.core.engine import (
    APIErrorCode,
    Engine,
    EngineError,
    PromptState,
    SyncEngine,
    get_default_engine,
    get_default_loop_bridge,
)
from downstream.downloader.core.placement import fit_utf8_name, stage_beside
from downstream.migration import legacy_web_config_path, resolve_env
from downstream.web import i18n, jobs, options, profiles, quality, sources, state_db
from downstream.web.cdm import NO_CDM
from downstream.web.config_store import (
    SETTINGS_DEFAULTS as SETTINGS_DEFAULTS,
)
from downstream.web.config_store import (
    SETTINGS_FROM_ENV as SETTINGS_FROM_ENV,
)
from downstream.web.config_store import (
    ConfigStore,
    SettingsSnapshot,
)
from downstream.web.coordinator import RETRY_FIRST as RETRY_FIRST
from downstream.web.coordinator import JobCoordinator, StartReservation
from downstream.web.files import (
    FSYNC_UNSUPPORTED_ERRNOS,
    fsync_directory,
    fsync_file,
    no_credentials,
    read_json,
    write_atomic,
)
from downstream.web.sonarr import (
    IDS_PER_REQUEST as SONARR_IDS_PER_REQUEST,
)
from downstream.web.sonarr import (
    READ_TIMEOUT as SONARR_READ_TIMEOUT,
)
from downstream.web.sonarr import (
    SONARR_API as SONARR_API,
)
from downstream.web.sonarr import (
    SONARR_ERRORS as SONARR_ERRORS,
)
from downstream.web.sonarr import (
    HttpSonarrClient,
    SonarrClient,
    SonarrTarget,
)

TERMINAL = {"completed", "failed", "cancelled"}
TERMINAL_AUTHENTICATION_STATES = {state.value for state in _TERMINAL_AUTH_ENUMS}
IN_PROCESS_ENGINE_IDENTITY = hashlib.sha256(b'["local",""]').hexdigest()


def authentication_observation(value: object) -> dict | None:
    """Validate and normalize one core AuthenticationObservation (dataclass or mapping)."""
    if isinstance(value, AuthenticationObservation):
        return value.to_dict()
    try:
        return AuthenticationObservation.from_dict(value).to_dict()  # type: ignore[arg-type]
    except ValueError:
        return None


def _is_not_found(error: EngineError) -> bool:
    return (
        error.code
        in (
            APIErrorCode.NOT_FOUND,
            APIErrorCode.JOB_NOT_FOUND,
            APIErrorCode.SESSION_NOT_FOUND,
        )
        or error.status == 404
    )


def default_data_dir() -> Path:
    """DownStream's data folder for this system."""
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "DownStream"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "DownStream"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "downstream"


def env(name: str, default: str = "") -> str:
    """Read DOWNSTREAM_<name> (or allowlisted legacy alias) from the environment, falling back to default."""
    return resolve_env(f"DOWNSTREAM_{name}", default)


# Everything DownStream keeps: config.yaml, the download history, caches.
DATA = Path(env("DATA") or default_data_dir())
CONFIG_FILE = DATA / "config.yaml"
_DEFAULT_CONFIG_FILE = CONFIG_FILE
WARNED_FILE = DATA / "warned.json"
SEEN_FILE = DATA / "availability.json"  # per episode: last try it was not out yet, first try it was
RUNS_DIR = DATA / "runs"
AUTHENTICATION_FILE = DATA / "authentication.json"
AUTHENTICATION_SESSIONS_FILE = DATA / "authentication-sessions.json"
AUTHENTICATION_CLEARS_FILE = DATA / "authentication-cleared.json"  # when Downloader's saved sign-ins were last cleared
ALL_SERVICES = "*"
authentication_lock = threading.Lock()
authentication_sessions_lock = threading.Lock()
authentication_session_locks: dict[str, tuple[threading.Lock, int]] = {}
AUTHENTICATION_SERVICE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
AUTHENTICATION_BACKEND_RE = re.compile(r"[\w][\w .-]{0,39}")
AUTHENTICATION_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
AUTHENTICATION_BACKEND_IDENTITY_RE = re.compile(r"[0-9a-f]{64}")
AUTHENTICATION_CLEANUP_ID_RE = re.compile(r"[0-9a-f]{32}")
AUTHENTICATION_CLEANUPS_KEY = ".cleanup"
AUTHENTICATION_CLEANUP_RETRY_SECONDS = 30
INBOX_FILE = DATA / "inbox.json"  # legacy inbox path (migrated one-time into state.db)
INBOX_KEEP, INBOX_DAYS = 200, 60
SERVICE_CHECKS_FILE = DATA / "service_checks.json"  # the daily check of each service: when it last ran, and its results
SENT_FILE = DATA / "notifications_sent.json"  # the last messages sent out, and whether each address took them
HELD_FILE = DATA / "notifications_held.json"  # what came in the quiet hours, sent together once they end
SENT_KEEP = 20
sent_lock = threading.Lock()

QUEUE_FILE = DATA / "queue.json"
JOBS_FILE = DATA / "jobs.json"
_DEFAULT_JOBS_FILE = JOBS_FILE
UPGRADES_FILE = DATA / "upgrades.json"  # episode id -> the preferred language it waits for, since when
pause_all_active = False


def _set_pause_all_active(flag: bool) -> None:
    global pause_all_active
    pause_all_active = flag


def _set_default_engine(wrapped: SyncEngine) -> None:
    global ENGINE
    ENGINE = wrapped


_sonarr_series_lock = threading.RLock()
_last_disk_settings: dict | None = None


def _on_config_changed(config: dict) -> None:
    loaded = load_settings(config)
    with _sonarr_series_lock:
        prev_main = (SONARR, str(HEADERS.get("X-Api-Key", "")))
        prev_others = {
            name: (str(entry.get("url") or "").rstrip("/"), str(entry.get("api_key") or ""))
            for name, entry in SONARRS.items()
        }
    new_main = (
        str(loaded.get("sonarr_url") or "").rstrip("/"),
        str(loaded.get("sonarr_api_key") or ""),
    )
    raw_sonarrs = loaded.get("sonarrs")
    new_others = {
        item["name"]: (str(item.get("url") or "").rstrip("/"), str(item.get("api_key") or ""))
        for item in (raw_sonarrs if isinstance(raw_sonarrs, (list, tuple)) else ())
        if isinstance(item, Mapping) and isinstance(item.get("name"), str) and item.get("name")
    }
    invalidated = [name for name, conn in prev_others.items() if new_others.get(name) != conn]
    expire_ui: list[str] = []
    if prev_main != new_main:
        invalidated.append("")
    else:
        expire_ui.append("")
    COORDINATOR.sonarr.reconfigure(
        lambda: apply_settings(loaded),
        invalidated_names=invalidated,
        expire_ui_names=expire_ui,
    )


def _on_external_config_reload(config: dict) -> None:
    new_settings = load_settings(config)
    with _sonarr_series_lock:
        unchanged = _last_disk_settings is not None and new_settings == _last_disk_settings
    if unchanged:
        COORDINATOR.sonarr.expire_series_ui_cache()
        return
    _on_config_changed(config)


def _default_settings_snapshot() -> SettingsSnapshot:
    with _sonarr_series_lock:
        if "SETTINGS" not in globals():
            return CONFIG_STORE.settings_snapshot()
        return SettingsSnapshot(
            values=SETTINGS,
            debug=DEBUG,
            sonarr_url=SONARR,
            sonarr_headers=HEADERS,
            downloads=DOWNLOADS,
            timezone=LOCAL,
            late_after=LATE_AFTER,
            auto_days=AUTO_DAYS,
            runs_keep=RUNS_KEEP,
            runs_max_days=RUNS_MAX_DAYS,
            sonarrs=SONARRS,
        )


def resolve_web_config_read_path(canonical: Path | None = None) -> Path:
    """Resolve the read-only web config source, falling back to legacy config.yaml without modifying it."""
    source = (
        (CONFIG_FILE if CONFIG_FILE != _DEFAULT_CONFIG_FILE else DATA / "config.yaml")
        if canonical is None
        else canonical
    )
    if not source.exists() and not env("DATA"):
        if legacy := legacy_web_config_path():
            return legacy
    return source


def _default_job_store() -> jobs.JobStore:
    path = (
        JOBS_FILE
        if JOBS_FILE != _DEFAULT_JOBS_FILE or JOBS_FILE.parent == QUEUE_FILE.parent
        else QUEUE_FILE.with_name("jobs.json")
    )
    return COORDINATOR.job_store_for_path(path)


def job_store() -> jobs.JobStore:
    return _default_job_store()


def _trace_sonarr_response(method: str, path: str, params: Mapping | None, response: requests.Response) -> None:
    if method.upper() == "GET":
        trace(
            f"Sonarr GET {path} {dict(params) if params else ''} → {response.status_code}, {len(response.content)} bytes",
            debug=True,
        )


def _adapt_default_sonarr(client: SonarrClient) -> SonarrClient:
    if isinstance(client, HttpSonarrClient):
        get_patched = sonarr_get is not _DEFAULT_SONARR_GET
        series_patched = sonarr_series is not _DEFAULT_SONARR_SERIES
        if get_patched or series_patched:
            return _LegacySonarrBridge(client, get_patched=get_patched, series_patched=series_patched)
    return client


ENGINE: SyncEngine = SyncEngine(get_default_engine(), bridge=get_default_loop_bridge())
SONARR_CLIENT: SonarrClient = HttpSonarrClient(on_response=_trace_sonarr_response)

CONFIG_STORE = ConfigStore(
    lambda: CONFIG_FILE if CONFIG_FILE != _DEFAULT_CONFIG_FILE else DATA / "config.yaml",
    data_dir=lambda: DATA,
    resolve_read_path=resolve_web_config_read_path,
    on_external_reload=_on_external_config_reload,
    on_write=_on_config_changed,
    ladders_fn=lambda cfg: ladders(cfg),
)


def _set_default_waiting(value: dict) -> None:
    global waiting
    waiting = value


def _set_default_active_runs(value: set[str]) -> None:
    EpisodeRun.active = value


COORDINATOR = JobCoordinator(
    data_dir=lambda: DATA,
    config_store=CONFIG_STORE,
    engine_hook=(lambda: ENGINE, _set_default_engine),
    sonarr=SONARR_CLIENT,
    sonarr_client_adapter=_adapt_default_sonarr,
    settings_provider=_default_settings_snapshot,
    active_runs_provider=lambda: EpisodeRun.active,
    active_runs_setter=_set_default_active_runs,
    waiting_provider=lambda: waiting,
    waiting_setter=_set_default_waiting,
    timezone_provider=lambda: LOCAL,
    runs_dir=lambda: RUNS_DIR,
    jobs_file=lambda: JOBS_FILE,
    queue_file=lambda: QUEUE_FILE,
    upgrades_file=lambda: UPGRADES_FILE,
    job_store_factory=lambda: job_store(),
    pause_all_hook=(lambda: pause_all_active, _set_pause_all_active),
)
PUSH = COORDINATOR.push()  # the web app's own notifications, on the devices that allowed them

_coordinator_ctx: contextvars.ContextVar[JobCoordinator | None] = contextvars.ContextVar(
    "downstream_active_coordinator", default=None
)


def current_coordinator(coordinator: JobCoordinator | None = None) -> JobCoordinator:
    """Return the active JobCoordinator for the current context or the process default."""
    if coordinator is not None:
        return coordinator
    active = _coordinator_ctx.get()
    return active if active is not None else COORDINATOR


@contextlib.contextmanager
def on_coordinator(coordinator: JobCoordinator | None) -> Iterator[JobCoordinator]:
    """Bind ``coordinator`` for the current execution context (no-op when None)."""
    if coordinator is None:
        yield current_coordinator()
        return
    ctx = _coordinator_ctx
    token = ctx.set(coordinator)
    try:
        yield coordinator
    finally:
        ctx.reset(token)


def set_sonarr(client: SonarrClient) -> SonarrClient:
    """Bind the active SonarrClient (live HttpSonarrClient or test FakeSonarr) for scheduler and web callers."""
    global SONARR_CLIENT
    previous = current_coordinator().set_sonarr(client)
    SONARR_CLIENT = COORDINATOR.sonarr
    return previous


def set_engine(engine: Engine | SyncEngine) -> SyncEngine:
    """Bind the active Engine (live EmbeddedEngine or test FakeEngine) for scheduler and web callers."""
    return current_coordinator().set_engine(engine)


def async_engine(coordinator: JobCoordinator | None = None) -> Engine:
    """Return the async Engine seam for aiohttp handlers (zero thread-hop)."""
    return current_coordinator(coordinator).async_engine


def read_file(coordinator: JobCoordinator | None = None) -> dict:
    return current_coordinator(coordinator).config_store.read_copy()


def load_settings(config: dict | None = None, *, coordinator: JobCoordinator | None = None) -> dict:
    coord = current_coordinator(coordinator)
    resolved = read_file() if config is None else config
    return coord.config_store.load_settings(resolved)


def apply_settings(settings: dict) -> None:
    """Set the module's working values; the web page calls it again after a save."""
    global \
        SETTINGS, \
        SONARR, \
        HEADERS, \
        DOWNLOADS, \
        LOCAL, \
        LATE_AFTER, \
        AUTO_DAYS, \
        RUNS_KEEP, \
        RUNS_MAX_DAYS, \
        DEBUG, \
        SONARRS, \
        _last_disk_settings
    with _sonarr_series_lock:
        _last_disk_settings = copy.deepcopy(settings)
        snap = CONFIG_STORE.apply_settings(settings)
        SETTINGS = {
            k: [dict(item) if isinstance(item, Mapping) else item for item in v] if isinstance(v, tuple) else v
            for k, v in snap.values.items()
        }
        DEBUG = snap.debug
        SONARR = snap.sonarr_url
        HEADERS = dict(snap.sonarr_headers)
        DOWNLOADS = snap.downloads
        LOCAL = snap.timezone
        LATE_AFTER = snap.late_after
        AUTO_DAYS = snap.auto_days
        RUNS_KEEP, RUNS_MAX_DAYS = snap.runs_keep, snap.runs_max_days
        SONARRS = {name: dict(entry) for name, entry in snap.sonarrs.items()}


# Other Sonarr instances (a 4K one beside the 1080p one), by name: the series set up here are downloaded for each of
# them too, when it has them, with its own quality ladder and import. Every Sonarr call targets an explicit instance.
SONARRS: dict[str, dict] = {}


def _inst_name(inst: Mapping | SonarrTarget | str | None) -> str:
    if inst is None:
        return ""
    if isinstance(inst, SonarrTarget):
        return inst.name
    if isinstance(inst, str):
        return inst
    return str(inst.get("name") or "")


def sonarr_target(
    inst: Mapping | SonarrTarget | str | None = None,
    *,
    coordinator: JobCoordinator | None = None,
) -> SonarrTarget:
    """Resolve an explicit SonarrTarget for the main or a named/explicit secondary Sonarr instance."""
    if isinstance(inst, SonarrTarget):
        return inst
    if isinstance(inst, Mapping):
        return SonarrTarget.from_instance(inst)
    active = current_coordinator(coordinator)
    if isinstance(inst, str) and inst:
        return active.sonarr_target(inst)
    return active.sonarr_target()


SERVICE_BRANDS = {
    "netflix.com": "Netflix",
    "tv.apple.com": "Apple TV+",
    "primevideo.com": "Prime Video",
    "disneyplus.com": "Disney+",
    "paramountplus.com": "Paramount+",
    "hbomax.com": "HBO Max",
    "max.com": "HBO Max",
    "hayu.com": "hayu",
    "binge.com.au": "Binge",
    "stan.com.au": "Stan",
    "sbs.com.au": "SBS On Demand",
    "7plus.com.au": "7plus",
    "iview.abc.net.au": "ABC iview",
    "9now.com.au": "9Now",
    "10.com.au": "10",
    "10play.com.au": "10",
    "amazon.com": "Prime Video",
    "amazon.fr": "Prime Video",
    "amazon.de": "Prime Video",
}


def service_name(service: dict) -> str:
    """What people call a service: its site's brand ("Apple TV+" for tv.apple.com), else the name in its help
    ("Service code for RMC+ (https://…)"), else its site ("rmcplus.fr"), else its tag."""
    first = (service.get("help") or "").strip().split("\n")[0]
    url = str(service.get("url") or "").split(",")[0].strip() or next(iter(re.findall(r"https?://[^\s,]+", first)), "")
    try:
        site = (urlparse(url.rstrip(").;:")).hostname or "").removeprefix("www.")
    except ValueError:  # a malformed URL ("https://[…]"): named from its help or tag
        site = ""
    m = re.match(r"Service (?:code )?(?:for|pour) (.+?)(?:\s*[(\[—]|\.?$)", first)
    name = (
        re.sub(
            r"(?:'s)? streaming service$|,? streaming service$",
            "",
            m.group(1),
            flags=re.IGNORECASE,
        ).strip()
        if m
        else ""
    )
    if not name or name.startswith("http"):
        name = site
    brand = next(
        (b for domain, b in SERVICE_BRANDS.items() if site == domain or site.endswith("." + domain)),
        "",
    )
    return brand or name or service["tag"]


def all_services() -> list[dict]:
    """Every Service a series can pick from the embedded Engine."""
    return list(current_coordinator().engine.catalogue.list_services().services)


apply_settings(load_settings())


def seen_by(
    setting: str,
    folder: Path,
    settings: Mapping | None = None,
    *,
    inst: Mapping | None = None,
) -> str:
    """A folder of the downloads folder, as Downloader (its settings: another serve's) or Sonarr sees it."""
    active_settings = current_coordinator().settings()
    if setting == "sonarr_downloads" and settings is None and inst:  # another Sonarr: as it sees the folder
        settings = {
            "sonarr_downloads": inst.get("downloads") or active_settings.get("sonarr_downloads")
        }  # empty: as the main one
    configured = str((active_settings if settings is None else settings).get(setting) or "")
    if not configured:
        return str(folder)
    base = configured.rstrip("/\\")
    target, root = folder.resolve(), current_coordinator().downloads_dir().resolve()
    if target == root:
        return base or "/"
    suffix = target.relative_to(root).as_posix() if target.is_relative_to(root) else folder.name
    return f"{base}/{suffix}"


LEVELS = {
    "success": apprise.NotifyType.SUCCESS,
    "warning": apprise.NotifyType.WARNING,
    "error": apprise.NotifyType.FAILURE,
}
# Discord gets a card of its own (colour, poster, fields), not Apprise's plain text under Apprise's logo
DISCORD_WEBHOOK = re.compile(r"^(?:https://(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks/|discord://)(\d+)/([\w-]+)")
COLOURS = {"success": 0x3FB97A, "warning": 0xE6B94A, "error": 0xE2574C}


def discord_payload(level: str, title: str, message: str, details: dict | None = None) -> dict:
    """A notification as a Discord embed: what happened above, the series and episode as its title, the
    message, then the service, size and time side by side, the series' poster by it."""
    kind, sep, what = (
        re.split(r"(: |：)", title, maxsplit=1) if re.search(r": |：", title) else (title, "", "")
    )  # "：" in Chinese and Japanese
    embed = {
        "author": {"name": kind if sep else "DownStream"},
        "title": (what if sep else title)[:256],
        "description": message[:4000],
        "color": COLOURS[level],
        "footer": {"text": "DownStream"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    details = details or {}
    fields = [(name, details.get(key)) for name, key in (("Service", "service"), ("Size", "size"), ("Took", "took"))]
    if any(v for _, v in fields):
        embed["fields"] = [
            {
                "name": i18n.tr(name, SETTINGS.get("language", "en")),
                "value": str(v),
                "inline": True,
            }
            for name, v in fields
            if v
        ]
    if details.get("poster"):
        embed["thumbnail"] = {"url": details["poster"]}
    return {"username": "DownStream", "embeds": [embed]}


def human_time(seconds: float) -> str:
    seconds = round(seconds)
    return (
        f"{seconds} s"
        if seconds < 60
        else f"{seconds // 60} min {seconds % 60:02} s"
        if seconds < 3600
        else f"{seconds // 3600} h {seconds % 3600 // 60:02} min"
    )


def episode_details(ep: dict, show: dict, run: "EpisodeRun | None" = None) -> dict:
    """What a notification card shows beside its text: the service, and for a download its size and time."""
    card = run.card if run else {}
    took = (
        (parse_time(card["ended"]) - parse_time(card["started"])).total_seconds()
        if card.get("ended") and card.get("started")
        else None
    )
    poster = next(
        (i.get("remoteUrl") for i in (ep.get("series") or {}).get("images") or [] if i.get("coverType") == "poster"),
        None,
    )
    return {
        "service": show.get("service"),
        "size": card.get("size") and f"{card['size'] / 2**30:.1f} GB",
        "took": took and human_time(took),
        "poster": poster,
    }


def notification_urls(settings: dict) -> list[str]:
    """Apprise URLs; a Discord webhook saved before them counts as one (Apprise reads it as is)."""
    urls = [u for u in settings.get("urls") or [] if u]
    return urls or ([settings["discord_webhook"]] if settings.get("discord_webhook") else [])


def _inbox_db(coordinator: JobCoordinator | None = None) -> tuple[state_db.StateDB, Path]:
    coord = current_coordinator(coordinator)
    return coord.state_db(), coord.data_path("inbox.json")


def _ensure_inbox_migrated(db: state_db.StateDB, inbox_path: Path) -> None:
    db.ensure_store_migrated(state_db.INBOX_STORE, lambda target: target.migrate_inbox_file(inbox_path))


def _inbox_too_old() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=INBOX_DAYS)).isoformat()


def read_inbox(strict: bool = False) -> dict:
    db, inbox_path = _inbox_db()
    try:
        _ensure_inbox_migrated(db, inbox_path)
        return db.read_inbox(strict=strict)
    except OSError:
        if strict:
            raise
        return {"read_at": None, "items": []}


_READ_INBOX_IMPL = read_inbox


def inbox_counts(coordinator: JobCoordinator | None = None) -> tuple[int, int]:
    """Return ``(pending_audio_questions, unread_count)`` using indexed SQLite queries."""
    db, inbox_path = _inbox_db(coordinator)
    try:
        _ensure_inbox_migrated(db, inbox_path)
        return db.inbox_counts()
    except OSError:
        return (0, 0)


def inbox_audio_question_count(coordinator: JobCoordinator | None = None) -> int:
    db, inbox_path = _inbox_db(coordinator)
    try:
        _ensure_inbox_migrated(db, inbox_path)
        return db.inbox_audio_question_count()
    except OSError:
        return 0


def inbox_unread_count(coordinator: JobCoordinator | None = None) -> int:
    db, inbox_path = _inbox_db(coordinator)
    try:
        _ensure_inbox_migrated(db, inbox_path)
        return db.inbox_unread_count()
    except OSError:
        return 0


def change_inbox(change) -> dict:
    """Read, change and write the inbox inside one SQLite write transaction; return what was written."""
    db, inbox_path = _inbox_db()
    _ensure_inbox_migrated(db, inbox_path)
    with db.write() as conn:
        inbox = db.read_inbox_in(conn, strict=True)
        change(inbox)
        too_old = _inbox_too_old()
        inbox["items"] = [i for i in inbox["items"] if str(i.get("at") or "") >= too_old][:INBOX_KEEP]
        db.replace_inbox_in(conn, inbox.get("read_at"), inbox["items"])
        return inbox


def inbox_add(
    level: str,
    title: str,
    message: str,
    action: dict | None = None,
    batch: str | None = None,
    key: str | None = None,
    service: str | None = None,
) -> None:
    title, message = no_credentials(title), no_credentials(message)
    item = {
        "id": uuid.uuid4().hex[:12],
        "at": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "title": title,
        "message": message[:4000],
    }
    if action:
        item["action"] = action
    if batch:
        item["batch"] = batch  # from a job: the bell groups its lines by job
    if key:
        item["key"] = key  # the same problem told again ("expire in 4 days", then 3): its new line replaces the old one
    if service:
        item["service"] = service  # the page opens that service's row in Services

    db, inbox_path = _inbox_db()
    _ensure_inbox_migrated(db, inbox_path)
    db.inbox_add_item(item, too_old=_inbox_too_old(), keep=INBOX_KEEP)


def inbox_resolve(key: str) -> None:
    """The action with this code (or id) is done: no longer waiting for the person."""
    db, inbox_path = _inbox_db()
    _ensure_inbox_migrated(db, inbox_path)
    db.inbox_resolve_key(key, too_old=_inbox_too_old(), keep=INBOX_KEEP)


def close_question(key: str) -> None:
    """inbox_resolve for a run: the bell lagging behind (full disk) must not stop the run itself."""
    try:
        inbox_resolve(key)
    except OSError as e:
        print(f"Inbox not written: {e}", file=sys.stderr)


ALL_LEVELS = ("success", "warning", "error")
APPS = [
    (r"discord(app)?\.com/api/webhooks|^discord:", "Discord"),
    (r"^tgram:", "Telegram"),
    (r"^ntfys?:", "ntfy"),
    (r"^pover:", "Pushover"),
    (r"^slack:|hooks\.slack\.com", "Slack"),
    (r"^mailtos?:", "E-mail"),
    (r"^gotifys?:", "Gotify"),
    (r"^matrixs?:", "Matrix"),
    (r"^signals?:", "Signal"),
    (r"^whatsapp:", "WhatsApp"),
]


def app_of(url: str) -> str:
    """An address by the app's name only: the address itself holds its secret."""
    return next((name for pattern, name in APPS if re.search(pattern, url)), url.split(":")[0])


def notification_targets(settings: dict) -> list[dict]:
    """Where messages go: [{url, levels}]; addresses saved before levels per address take them all."""
    if settings.get("targets"):
        return [t for t in settings["targets"] if t.get("url")]
    return [{"url": u, "levels": list(ALL_LEVELS)} for u in notification_urls(settings)]


def quiet_time(value) -> str | None:
    """A quiet-hours time as "HH:MM". Typed without quotes in the file, YAML reads 23:00 as the number 1380 (minutes)
    but 08:00 as text: the number is turned back. None for anything else."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return f"{value // 60:02}:{value % 60:02}"
    return value if isinstance(value, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) else None


def in_quiet_hours(settings: dict, now: datetime | None = None) -> bool:
    """Within the quiet hours ("23:00" to "08:00", over midnight or not), in the chosen time zone.
    Times that cannot be read: no quiet hours."""
    quiet = settings.get("quiet") or {}
    start, end = quiet_time(quiet.get("from")), quiet_time(quiet.get("to"))
    if not start or not end or start == end:
        return False
    now = (now or datetime.now(timezone.utc)).astimezone(current_coordinator().local_timezone()).strftime("%H:%M")
    return start <= now < end if start < end else now >= start or now < end


def send_to(url: str, level: str, title: str, message: str, details: dict | None = None) -> str | None:
    """One message to one address; None when it went through, else why not, in a line."""
    try:
        if hook := DISCORD_WEBHOOK.match(url):
            requests.post(
                f"https://discord.com/api/webhooks/{hook[1]}/{hook[2]}",
                json=discord_payload(level, title, message, details),
                timeout=15,
            ).raise_for_status()
            return None
        sender = apprise.Apprise()
        if not sender.add(url):
            return "Not an address Apprise knows"
        with apprise.LogCapture(level=apprise.logging.WARNING) as said:
            if sender.notify(title=title, body=message[:4000], notify_type=LEVELS[level]):
                return None
            lines = [line.strip() for line in said.getvalue().splitlines() if line.strip()]
        return (lines[-1] if lines else "The service refused it")[:200]
    except requests.RequestException as e:
        # the error names the URL, or only its path (/api/webhooks/<id>/<token>): its secret either way
        return re.sub(
            r"/api/webhooks/\S+",
            "/api/webhooks/…",
            re.sub(r"https?://\S+", "the webhook", str(e)),
        )[:200]
    except Exception as e:  # never let a notification stop a download
        print(
            f"Notification delivery failed: {type(e).__name__}: {no_credentials(e)}",
            file=sys.stderr,
        )
        return "DownStream could not send this notification. Check its log."


def note_sent(level: str, title: str, to: list[dict]) -> None:
    sent_path = current_coordinator().data_path(SENT_FILE.name)
    with sent_lock:
        try:
            log = [
                {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "level": level,
                    "title": title,
                    "to": to,
                },
                *read_json(sent_path, [], strict=True),
            ][:SENT_KEEP]
            write_atomic(sent_path, json.dumps(log))
        except OSError as e:
            print(f"Sent notifications not written: {e}", file=sys.stderr)


def deliver(
    settings: dict,
    level: str,
    title: str,
    message: str,
    details: dict | None = None,
    push: bool = True,
    device_failed: list | None = None,
) -> bool:
    """Out to this device (unless it has it already) and to each address that takes this level; what each said is kept.
    device_failed gets an item when the push to this device raised."""
    to = []
    coord = current_coordinator()
    push_client = coord.push()
    try:
        if push and push_client.send(title, message):
            to.append({"app": "This device", "ok": True})
    except Exception as e:
        print(f"Push notification not sent: {e}", file=sys.stderr)
        if device_failed is not None:
            device_failed.append(True)
        to.append({"app": "This device", "ok": False, "error": no_credentials(e)[:200]})
    for target in notification_targets(settings):
        if level not in (
            ALL_LEVELS if target.get("levels") is None else target["levels"]
        ):  # [] is every box unticked: nothing
            continue
        error = send_to(target["url"], level, title, message, details)
        if error:
            print(
                f"A notification could not be sent ({app_of(target['url'])}): {title}: {error}",
                file=sys.stderr,
            )
        to.append(
            {
                "app": app_of(target["url"]),
                "ok": not error,
                **({"error": error} if error else {}),
            }
        )
    if to:
        note_sent(level, title, to)
    return any(t["ok"] for t in to if t["app"] != "This device")


def notify_series(
    show: dict | None,
    settings: dict,
    level: str,
    title: str,
    message: str,
    *args,
    **kwargs,
) -> bool:
    """An episode's notification, as its series asks (notify: all, failures or none): the bell keeps them all, only
    what the series lets through goes out."""
    mode = (show or {}).get("notify") or "all"
    if mode == "none" or (mode == "failures" and level != "error"):
        try:
            inbox_add(level, title, message, kwargs.get("action"), kwargs.get("batch"))
        except OSError as e:
            print(f"Inbox not written: {e}", file=sys.stderr)
        return False
    return notify(settings, level, title, message, *args, **kwargs)


def after_download(
    ep: dict,
    show: dict,
    run,
    files: list[str],
    imported: bool,
    *,
    inst: Mapping | None = None,
) -> None:  # run: an EpisodeRun
    """Settings, Notifications, After download: the episode just downloaded, posted as JSON for a script of yours (it
    moves, uploads or files it). Its file as Sonarr sees it: in the library once imported, else in the downloads."""
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    active_inst = inst if inst is not None else (run.inst if isinstance(run, EpisodeRun) else None)
    url = str(coord.settings().get("after_download_url") or "")
    if not url:
        return
    if imported:  # where Sonarr put it
        try:
            client = _sonarr_client(coord)
            target = sonarr_target(active_inst, coordinator=coord)
            got = client.episode(target, ep["id"])
            files = [client.episode_file(target, got["episodeFileId"])["path"]] if got.get("episodeFileId") else files
        except (requests.RequestException, KeyError, ValueError) as e:
            trace(f"After download: Sonarr's file not read ({type(e).__name__})")
    payload = {
        "event": "downloaded",
        "imported": imported,
        "sonarr": _inst_name(active_inst),
        "series": {
            "tvdbId": ep["series"].get("tvdbId"),
            "title": ep["series"].get("title"),
            "sonarrId": ep["series"].get("id"),
        },
        "episode": {
            "id": ep.get("id"),
            "season": ep.get("seasonNumber"),
            "number": ep.get("episodeNumber"),
            "code": run.card.get("sxxeyy"),
            "title": ep.get("title"),
        },
        "service": show.get("service"),
        "run": run.id,
        "files": [{"path": f, "name": Path(f.replace("\\", "/")).name} for f in files],
    }

    def post() -> None:
        try:
            requests.post(url, json=payload, timeout=30).raise_for_status()
        except requests.RequestException as e:  # never its URL: it may hold a token
            print(
                f"After download: the webhook failed ({type(e).__name__}"
                f"{f' {e.response.status_code}' if getattr(e, 'response', None) is not None else ''})",
                file=sys.stderr,
            )

    threading.Thread(target=post, name="after-download", daemon=True).start()


def notify(
    settings: dict,
    level: str,
    title: str,
    message: str,
    action: dict | None = None,
    batch: str | None = None,
    details: dict | None = None,
    key: str | None = None,
    service: str | None = None,
) -> bool:
    if action and action.get("url"):
        message = "Open the action in DownStream to continue."
    title, message = no_credentials(title), no_credentials(message)
    try:
        inbox_add(
            level, title, message, action, batch, key, service
        )  # the page's bell keeps them all, whatever goes out
    except OSError as e:
        print(f"Inbox not written: {e}", file=sys.stderr)
    if not settings.get(level, True):
        return False
    lang = (
        current_coordinator().settings().get("language", "en")
    )  # the bell above keeps English: the page translates it itself
    title, message = i18n.tr_lines(title, lang), i18n.tr_lines(message, lang)
    if in_quiet_hours(settings):  # kept for the end of the quiet hours; a question waiting for you goes at once
        if not action:
            held_path = current_coordinator().data_path(HELD_FILE.name)
            try:
                with sent_lock:
                    write_atomic(
                        held_path,
                        json.dumps(
                            [
                                *read_json(held_path, [], strict=True),
                                {"level": level, "title": title},
                            ]
                        ),
                    )
                return False
            except OSError as e:  # a full disk: sent now rather than lost, and never the job stopped for it
                print(
                    f"Quiet hours: could not hold a message, sending it now: {no_credentials(e)}",
                    file=sys.stderr,
                )
    return deliver(settings, level, title, message, details)


HELD_TRIES = 60  # tried each minute: an hour, then a summary no address takes is given up


def send_held(settings: dict) -> bool:
    """The quiet hours are over: what came meanwhile, in one message."""
    coord = current_coordinator()
    if in_quiet_hours(settings):
        return False
    held_file = coord.data_path(HELD_FILE.name)
    held = read_json(held_file, [])
    if not held:
        return False
    state_pushed = coord.held_state["pushed"]
    state_failures = coord.held_state["failures"]
    state_tried = coord.held_state["tried"]
    if held != state_tried:
        state_failures, state_tried = 0, held
    worst = (
        "error"
        if any(h["level"] == "error" for h in held)
        else "warning"
        if any(h["level"] == "warning" for h in held)
        else "success"
    )
    lines = [
        f"{'✓' if h['level'] == 'success' else '!' if h['level'] == 'warning' else '✗'} {h['title']}" for h in held[:30]
    ]
    more = f"\n…and {len(held) - 30} more" if len(held) > 30 else ""
    title = f"During the quiet hours: {len(held)} message{'s' if len(held) > 1 else ''}"
    device_failed: list = []
    lang = coord.settings().get("language", "en")
    delivered = deliver(
        settings,
        worst,
        i18n.tr_lines(title, lang),
        "\n".join(lines) + more,
        push=held != state_pushed,
        device_failed=device_failed,
    )
    if not device_failed:  # a push that raised is tried again with the next attempt
        state_pushed = held
    takes = any(
        worst in (ALL_LEVELS if t.get("levels") is None else t["levels"]) for t in notification_targets(settings)
    )
    state_failures = 0 if delivered else state_failures + 1
    given_up = takes and state_failures >= HELD_TRIES
    if given_up:  # an address gone for good (a deleted webhook) must not be asked every minute forever
        print(
            f"Quiet hours: gave up sending the summary of {len(held)} held messages after {HELD_TRIES} tries",
            file=sys.stderr,
        )
    if delivered or not takes or given_up:  # sent, or no address takes it: else kept, tried again next minute
        with sent_lock:
            try:
                current_held = read_json(held_file, [], strict=True)
            except OSError as e:  # unreadable for a moment: kept, and the devices not pushed it again next minute
                print(
                    f"Quiet hours: could not read the held messages back: {no_credentials(e)}",
                    file=sys.stderr,
                )
                coord.held_state.update(pushed=state_pushed, failures=state_failures, tried=state_tried)
                return delivered
            state_pushed, state_failures = None, 0
            rest = (
                current_held[len(held) :] if current_held[: len(held)] == held else current_held
            )  # what came while it was going out stays
            if rest:
                write_atomic(held_file, json.dumps(rest))
            else:
                held_file.unlink(missing_ok=True)
    coord.held_state.update(pushed=state_pushed, failures=state_failures, tried=state_tried)
    return delivered


def missing_episodes(
    now: datetime | None = None,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """Monitored episodes without a file that aired within the automatic sync's reach (AUTO_DAYS): Sonarr's
    calendar for those days, not its whole wanted list, which runs to the library's every gap."""
    coord = current_coordinator(coordinator)
    now = now or datetime.now(timezone.utc)
    target = sonarr_target(inst, coordinator=coord)
    episodes = _sonarr_client(coord).calendar(
        target,
        start=now - timedelta(days=coord.auto_days() + 1),
        end=now,
        include_unmonitored=False,
        include_subresources="series",
    )
    return [
        ep
        for ep in episodes
        if not ep.get("hasFile") and ep.get("monitored", True) and ep["series"].get("monitored", True)
    ]


def chosen_episodes(
    ids: list[int],
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
):
    """Episodes picked by hand in the web page, shaped like /wanted/missing records."""
    coord = current_coordinator(coordinator)
    ids = list(dict.fromkeys(ids))  # one id twice, in two groups, would come back twice
    target = sonarr_target(inst, coordinator=coord)
    episodes = _sonarr_client(coord).episodes(
        target,
        episode_ids=ids,
        include_subresources="series",
    )
    return sorted(episodes, key=lambda e: (e["seriesId"], e["seasonNumber"], e["episodeNumber"]))


current = threading.local()  # the download attempt this thread works on: what trace() writes to
# Thin module-level compatibility aliases backed by COORDINATOR (single source of truth).
waiting: dict[str, dict] = COORDINATOR._waiting
unqueued: set[tuple[str | None, str]] = COORDINATOR.unqueued
running_jobs: dict[str, dict] = COORDINATOR.running_jobs
jobs_lock = COORDINATOR.jobs_lock
capacity_lock = COORDINATOR.capacity_lock
reserved_starts: set[str] = COORDINATOR.reserved_starts
paused_jobs: set[str] = COORDINATOR.paused_jobs
batch_jobs: dict[str, list[dict]] = COORDINATOR.batch_jobs
job_options: dict[str, dict] = COORDINATOR.job_options


def reserve_start(batch: str, limit: int) -> bool:
    return current_coordinator().reserve_start(batch, limit)


def release_reserved_start(batch: str) -> None:
    current_coordinator().release_reserved_start(batch)


def with_job_options(show: dict, batch: str | None, *, coordinator: JobCoordinator | None = None) -> dict:
    """The series as this job downloads it: the options set for the job over the series' own (false turns one off)."""
    return with_options(show, current_coordinator(coordinator).get_job_options(batch))


_show_option_layers = options.item_option_layers


_MANUAL_TRACK_YAML_KEYS: frozenset[str] = frozenset(
    {
        "quality",
        "vcodec",
        "range",
        "vbitrate",
        "vbitrate_range",
        "worst",
        "no_video",
        "video_only",
        "a_lang",
        "lang",
        "v_lang",
        "acodec",
        "abitrate",
        "abitrate_range",
        "channels",
        "no_atmos",
        "no_audio",
        "audio_only",
        "audio_description",
        "audio_description_only",
        "require_audio",
        "require_video",
        "s_lang",
        "no_subs",
        "subs_only",
        "forced_subs",
        "forced_subs_only",
        "forced_s_lang",
        "sdh_mode",
        "require_subs",
        "no_chapters",
        "chapters_only",
    }
)
_MANUAL_TRACK_FLAGS: frozenset[str] = frozenset(options.flag_of(k) for k in _MANUAL_TRACK_YAML_KEYS)
_GENERATE_DV_FLAG: str = options.flag_of("generate_dv")


def _strip_manual_track_flags(
    layer: Mapping[str, object] | None, *, strip_generate_dv: bool = False
) -> dict[str, object] | None:
    if not isinstance(layer, Mapping):
        return None
    drop_flags = _MANUAL_TRACK_FLAGS | ({_GENERATE_DV_FLAG} if strip_generate_dv else frozenset())
    drop_keys = _MANUAL_TRACK_YAML_KEYS | ({"generate_dv"} if strip_generate_dv else frozenset())
    return {k: v for k, v in layer.items() if k not in drop_flags and options.name_of(str(k)) not in drop_keys}


def _manual_requests_hybrid(extra_opts: Mapping[str, object]) -> bool:
    return quality.is_hybrid_range(extra_opts.get("--range"))


def _source_matches_service(src: Mapping[str, object], target_svc: str) -> bool:
    if str(src.get("service") or "").strip() == target_svc:
        return True
    raw_pages = src.get("season_pages")
    if isinstance(raw_pages, Mapping):
        return any(
            isinstance(page, Mapping) and str(page.get("service") or "").strip() == target_svc
            for page in raw_pages.values()
        )
    return False


def with_options(show: dict, extra: dict | None) -> dict:
    """The series with these options over its own: {"options", "service_options"} (false or "" turns one off)."""
    if not extra:
        return show
    bypass_ladder = bool(extra.get("bypass_ladder"))
    target_svc = str(extra.get("service") or "").strip()
    raw_sources = show.get("sources")
    if (
        bypass_ladder
        and target_svc
        and isinstance(raw_sources, (list, tuple))
        and any(isinstance(src, Mapping) and _source_matches_service(src, target_svc) for src in raw_sources)
    ):
        # Apply manual track overrides only to the target service's source(s) so other sources never
        # inherit track constraints probed on target_svc.
        base_show = {
            k: v for k, v in show.items() if k not in ("sources", "options", "_option_layers", "_option_layers_merged")
        }
        top_layers = _show_option_layers(show)
        new_sources = []
        for src in raw_sources:
            if not isinstance(src, Mapping):
                new_sources.append(src)
                continue
            src_dict = dict(src)
            if top_layers:
                src_layers = (*top_layers, *_show_option_layers(src_dict))
                src_merged = options.merge_flag_layers(*src_layers, clear_opposite_proxy=True)
                src_dict = {
                    **src_dict,
                    "options": src_merged,
                    "_option_layers": src_layers,
                    "_option_layers_merged": src_merged,
                }
            if _source_matches_service(src, target_svc):
                new_sources.append(with_options(src_dict, extra))
            else:
                new_sources.append(src_dict)
        return {
            **base_show,
            "_strict_target_service": target_svc,
            "sources": new_sources,
        }
    raw_extra_opts = extra.get("options") if isinstance(extra.get("options"), Mapping) else {}
    strip_gen_dv = bypass_ladder and not _manual_requests_hybrid(raw_extra_opts)
    base_layers = (
        tuple(_strip_manual_track_flags(layer, strip_generate_dv=strip_gen_dv) for layer in _show_option_layers(show))
        if bypass_ladder
        else _show_option_layers(show)
    )
    if extra_opts := extra.get("options"):
        layers = (*base_layers, extra_opts)
        merged_opts = options.merge_flag_layers(*layers, clear_opposite_proxy=True)
        option_fields: dict[str, object] = {
            "options": merged_opts,
            "_option_layers": layers,
            "_option_layers_merged": merged_opts,
        }
    elif bypass_ladder:
        merged_opts = options.merge_flag_layers(*base_layers, clear_opposite_proxy=True)
        option_fields = {
            "options": merged_opts,
            "_option_layers": base_layers,
            "_option_layers_merged": merged_opts,
        }
    else:
        option_fields = {}
    merged = {
        **show,
        **option_fields,
        "service_options": {
            **(show.get("service_options") or {}),
            **(extra.get("service_options") or {}),
        },
    }
    if bypass_ladder:
        merged["_before_manual"] = show.get("_before_manual", show.get("ladder") or "")
        merged["ladder"] = "off"
        merged["_bypass_track_defaults"] = True
        merged["_bypass_generate_dv"] = strip_gen_dv
        merged["_bypass_audio_accept"] = True
        merged["_bypass_subs_accept"] = True
    if isinstance(raw_sources, (list, tuple)):
        merged["sources"] = [
            with_options(
                dict(src),
                extra if not target_svc or src.get("service") == target_svc else {"options": extra.get("options")},
            )
            if isinstance(src, Mapping)
            else src
            for src in raw_sources
        ]
    return merged


def ensure_durable_store_migrated(
    store: jobs.JobStore,
) -> tuple[jobs.DownstreamJob, ...]:
    return current_coordinator().ensure_migrated(store)


def save_queue(last: str | None = None) -> str:
    return current_coordinator().save_queue(last)


def pause_all() -> None:
    current_coordinator().pause_all()


def resume_all() -> None:
    current_coordinator().resume_all()


def durable_child(batch: str | None, episode_id: int | None, sonarr: str | None = None) -> jobs.JobChild | None:
    return current_coordinator().durable_child(batch, episode_id, sonarr)


def stopping_worker(record: dict) -> bool:
    # Live workers are marked cancelled before they exit. Older servers omit the timestamp field.
    return record.get("status") == "cancelled" and "completed_time" in record and not record["completed_time"]


def _extract_job_wanted(record: Mapping[str, object]) -> tuple[str, ...]:
    """Extract normalized ``wanted`` selector strings from a backend job record."""
    params = record.get("parameters")
    wanted = params.get("wanted") if isinstance(params, Mapping) else None
    if isinstance(wanted, (list, tuple)):
        return tuple(w for w in wanted if isinstance(w, str) and w)
    if isinstance(wanted, str) and (stripped := wanted.strip()):
        return (stripped,)
    return ()


def observe_attempt(record: dict, attempt_id: str) -> jobs.AttemptObservation:
    raw_service = record.get("service")
    service = raw_service if isinstance(raw_service, str) and raw_service else None
    wanted = _extract_job_wanted(record)
    if stopping_worker(record):
        return jobs.AttemptObservation("downloading", attempt_id=attempt_id, service=service, wanted=wanted)
    status: object = record.get("status")
    match status:
        case "failed":
            reason = job_cause(
                {
                    **record,
                    "error_message": str(record.get("error_message") or record.get("error") or ""),
                }
            )
            code = "FILES_REFUSED" if FILES_REFUSED.search(reason) else str(record.get("error_code") or "")
            failure = jobs.classify_failure(
                reason,
                error_code=code,
                phase=str(record.get("phase") or ""),
                stage=str(record.get("stage") or ""),
            )
            return jobs.AttemptObservation(status, failure, attempt_id, service=service, wanted=wanted)
        case "queued" | "downloading" | "completed" | "cancelled":
            return jobs.AttemptObservation(status, attempt_id=attempt_id, service=service, wanted=wanted)
        case _:
            return jobs.AttemptObservation("unreachable")


SUBMISSION_CLOCK_SKEW = timedelta(seconds=60)


def recover_submission(
    submission: jobs.Submission,
    child: jobs.JobChild | None = None,
    *,
    store: jobs.JobStore | None = None,
    runs_dir: Path | None = None,
    engine: SyncEngine | None = None,
    coordinator: JobCoordinator | None = None,
) -> jobs.AttemptObservation:
    coord = current_coordinator(coordinator)
    active_store = store or coord.job_store()
    try:
        active_engine = engine or coord.resolve_engine(submission.backend, allow_cached=True)
        records = active_store.load()
        claimed = {identifier for job in records for other in job.children for identifier in other.attempt_history}
        if child:
            claimed.update(child.attempt_history)
            if any(
                other.id == child.id and other.submission != submission for job in records for other in job.children
            ):
                return jobs.AttemptObservation("unreachable")
        siblings = [
            other.submission
            for job in records
            for other in job.children
            if other.submission and child and other.id != child.id and other.state in jobs.ACTIVE_CHILD_STATES
        ]
        db, _ = _runs_db(coord, runs_dir=runs_dir)
        for card in db.list_claimed_run_jobs():
            if not isinstance(card, dict):
                continue
            if isinstance(identifier := card.get("job_id"), str) and identifier:
                claimed.add(identifier)
            unconfirmed = card.get("unconfirmed_job")
            unconfirmed_id = unconfirmed.get("job_id") if isinstance(unconfirmed, dict) else None
            if not isinstance(unconfirmed_id, str) or not unconfirmed_id:
                continue
            owner = card.get("childId") if isinstance(card.get("childId"), str) else ""
            if (
                not owner
                and isinstance(card.get("batch"), str)
                and card.get("batch")
                and type(card.get("episodeId")) is int
            ):
                inst = card.get("instance")
                try:
                    item = jobs.episode_item(
                        inst if isinstance(inst, str) and inst else None,
                        card["episodeId"],
                    )
                    owner = f"{card['batch']}:{item.id}"
                except (TypeError, ValueError, OverflowError):
                    owner = ""
            if not child or owner != child.id:
                claimed.add(unconfirmed_id)
        matches: list[jobs.AttemptObservation] = []
        for record in active_engine.jobs.list():
            if record.get("service") != submission.service or record.get("title_id") != submission.title_id:
                continue
            created = parse_time(record["created_time"])
            if created < submission.started_at - SUBMISSION_CLOCK_SKEW:
                continue
            attempt_id = str(record["job_id"])
            if attempt_id in claimed:
                continue
            detail = active_engine.jobs.get(attempt_id)
            parameters = detail.get("parameters")
            if not isinstance(parameters, dict):
                return jobs.AttemptObservation("unreachable")
            wanted = parameters.get("wanted") or []
            if parameters.get("output_dir") == submission.output_dir and tuple(wanted) == submission.wanted:
                if any(
                    other.backend == submission.backend
                    and other.service == submission.service
                    and other.title_id == submission.title_id
                    and other.output_dir == submission.output_dir
                    and other.wanted == submission.wanted
                    and created >= other.started_at - SUBMISSION_CLOCK_SKEW
                    for other in siblings
                ):
                    return jobs.AttemptObservation("unreachable")
                matches.append(observe_attempt(detail, attempt_id))
    except (OSError, EngineError, KeyError, TypeError, ValueError):
        return jobs.AttemptObservation("unreachable")
    if len(matches) == 1:
        return matches[0]
    return jobs.AttemptObservation("unreachable" if matches else "missing")


def probe_attempt(
    child: jobs.JobChild,
    backend_name: str | None = None,
    *,
    store: jobs.JobStore | None = None,
    runs_dir: Path | None = None,
    engine: SyncEngine | None = None,
    coordinator: JobCoordinator | None = None,
) -> jobs.AttemptObservation:
    effective_backend = (
        str(backend_name or "") or child.attempt_backend or (child.submission.backend if child.submission else "")
    )
    if child.submission is not None:
        return recover_submission(
            child.submission,
            child,
            store=store,
            runs_dir=runs_dir,
            engine=engine,
            coordinator=coordinator,
        )
    if not child.attempt_job_id:
        return jobs.AttemptObservation("missing")
    try:
        coord = current_coordinator(coordinator)
        active_engine = engine or coord.resolve_engine(
            effective_backend,
            job_id=child.attempt_job_id,
            allow_cached=True,
        )
        record = active_engine.jobs.get(child.attempt_job_id)
    except EngineError as error:
        return jobs.AttemptObservation("missing" if _is_not_found(error) else "unreachable")
    return observe_attempt(record, child.attempt_job_id)


def pause_job(batch: str, pause: bool, reason: jobs.FailureClassification | None = None) -> None:
    """Pause a job (its next episode waits) or let it go on; its queued episodes say so in Activity, with why when it
    paused itself (reason, kept in jobs.json until it is resumed)."""
    current_coordinator().pause_job(batch, pause, reason=reason)


def queued_cards() -> list[dict]:
    """The episodes waiting their turn; those of a job that paused itself say why (pause), as jobs.json has it."""
    return current_coordinator().queued_cards()


def job_episodes(
    episodes: list,
    batch: str | None,
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
):
    """The episodes one after the other, ones added meanwhile included; closed under the lock at the end,
    so an episode queued again after that starts on its own instead of being lost."""
    inst_name = _inst_name(inst) or None
    yield from current_coordinator(coordinator).iter_job_episodes(
        episodes,
        batch,
        sonarr_name=lambda: inst_name,
        sleep=lambda seconds: time.sleep(seconds),
    )


def queued_id(sonarr: str | None, episode_id: int) -> str:
    """A queued episode's card id: waiting-<episode> for the main Sonarr; another's name, in hex, before the episode
    (two Sonarrs can use the same episode id, and a name in a URL as it is)."""
    return f"waiting-{sonarr.encode().hex()}-{episode_id}" if sonarr else f"waiting-{episode_id}"


def queued_card(
    ep: dict,
    show: dict,
    kind: str,
    batch: str | None,
    replace: bool = False,
    proxy: str = "",
    video: dict | None = None,
    audio: str = "",
    service: str = "",
    *,
    inst: Mapping | None = None,
) -> dict:
    """An episode waiting its turn, as Activity shows it until its download starts."""
    page = season_page(show, ep["seasonNumber"])
    card_service = (
        service or page.get("service") or (sources.series_sources(show)[0]["service"] if is_multi_source(show) else "")
    )
    inst_name = _inst_name(inst)
    return {
        "id": queued_id(inst_name or None, ep["id"]),
        "series": ep["series"]["title"],
        "tvdbId": ep["series"]["tvdbId"],
        "sxxeyy": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
        "title": ep.get("title"),
        "service": card_service,
        "kind": kind,
        "started": datetime.now(timezone.utc).isoformat(),
        "ended": None,
        "outcome": "running",
        "episodeId": ep["id"],
        "step": "queued",
        "live": {},
        "tracks": [],
        "waiting": True,
        **({"batch": batch} if batch else {}),
        **({"instance": inst_name} if inst_name else {}),
        **({"replace": True} if replace else {}),  # cancelled then queued again, it keeps Replace anyway
        **({"proxy_override": proxy} if proxy else {}),  # and the proxy asked for this download
        **({"video_override": video} if video else {}),  # and its codec and height
        **({"audio_override": audio} if audio else {}),
    }  # and its audio language


def checked_file_id(record: jobs.DownstreamJob, sonarr: str | None, episode_id: int) -> int | None:
    """Replace from upgrade finds: the file this attempt (a retry's own) was checked against, again on import (#570)."""
    options = record.request.options_for_item(jobs.episode_item(sonarr or None, episode_id).id)
    return (options.get("episode_file_ids") or {}).get(str(episode_id))


def add_to_job(
    batch: str,
    ep: dict,
    show: dict,
    replace: bool = False,
    first: bool = False,
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
) -> bool:
    """An episode into a running job's queue (queued again, retried): in its place if it was cancelled
    before its turn, else at the end, one download at a time; first: next, before the episodes still to come (a retry). False when the job took its last episode, or
    replaces files and this one doesn't (or the other way round): then it starts on its own."""
    sonarr = _inst_name(inst)
    card_factory = queued_card if inst is None else functools.partial(queued_card, inst=inst)
    return current_coordinator(coordinator).add_to_running_job(
        batch,
        ep,
        show,
        sonarr=sonarr,
        replace=replace,
        first=first,
        card_factory=card_factory,
        checked_file_id_fn=checked_file_id,
    )


def take_out(card_id: str) -> dict | None:
    """A queued episode out of its job's queue, its card returned (None: it has started). One step under the lock:
    the job loop, taking its turn, sees it still queued or taken out, never the card gone without the mark."""
    return current_coordinator().take_out(card_id)


def _runs_db(
    coordinator: JobCoordinator | None = None,
    *,
    runs_dir: Path | None = None,
) -> tuple[state_db.StateDB, Path]:
    coord = current_coordinator(coordinator)
    db, target_runs = coord.runs_state_db(runs_dir)
    db.ensure_store_migrated(state_db.RUNS_STORE, lambda target: target.migrate_runs_dir(target_runs))
    return db, target_runs


def read_run_card(
    run_id: str,
    *,
    coordinator: JobCoordinator | None = None,
    runs_dir: Path | None = None,
    strict: bool = False,
) -> dict | None:
    try:
        db, _ = _runs_db(coordinator, runs_dir=runs_dir)
        return db.get_run(run_id)
    except OSError:
        if strict:
            raise
        return None


def write_run_card(
    run_id: str,
    card: Mapping,
    *,
    coordinator: JobCoordinator | None = None,
    runs_dir: Path | None = None,
) -> None:
    db, _ = _runs_db(coordinator, runs_dir=runs_dir)
    db.upsert_run(run_id, card)


def run_card_exists(
    run_id: str,
    *,
    coordinator: JobCoordinator | None = None,
    runs_dir: Path | None = None,
) -> bool:
    try:
        db, _ = _runs_db(coordinator, runs_dir=runs_dir)
        return db.run_exists(run_id)
    except OSError:
        return False


def run_card_ended(
    run_id: str,
    *,
    coordinator: JobCoordinator | None = None,
    runs_dir: Path | None = None,
) -> bool:
    try:
        db, _ = _runs_db(coordinator, runs_dir=runs_dir)
        return db.run_is_ended(run_id)
    except OSError:
        return False


def delete_run_cards(
    run_ids: Sequence[str],
    *,
    coordinator: JobCoordinator | None = None,
    runs_dir: Path | None = None,
    remove_sidecars: bool = True,
) -> int:
    ids = list(dict.fromkeys(str(rid) for rid in run_ids if rid))
    if not ids:
        return 0
    db, target_runs = _runs_db(coordinator, runs_dir=runs_dir)
    deleted = db.delete_runs(ids)
    archive_dir = target_runs / ".migrated-json"
    for run_id in ids:
        if remove_sidecars and target_runs.is_dir():
            for path in target_runs.glob(f"{glob.escape(run_id)}.*"):
                path.unlink(missing_ok=True)
        else:
            (target_runs / f"{run_id}.json").unlink(missing_ok=True)
        (archive_dir / f"{run_id}.json").unlink(missing_ok=True)
    return deleted


def list_run_cards(
    *,
    coordinator: JobCoordinator | None = None,
    runs_dir: Path | None = None,
) -> list[dict]:
    db, _ = _runs_db(coordinator, runs_dir=runs_dir)
    return [card for _, card in db.list_all_runs_with_ids()]


def recent_run_cards(
    limit: int,
    *,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    db, _ = _runs_db(coordinator)
    return db.list_recent_runs(limit)


def runs_for_batches(
    batches: Sequence[str],
    *,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    db, _ = _runs_db(coordinator)
    return db.list_runs_by_batches(batches)


def has_unconfirmed_runs(*, coordinator: JobCoordinator | None = None) -> bool:
    db, _ = _runs_db(coordinator)
    return db.has_unconfirmed_runs()


def latest_run_for_episode(
    episode_id: int,
    instance: str = "",
    *,
    coordinator: JobCoordinator | None = None,
) -> dict | None:
    db, _ = _runs_db(coordinator)
    return db.latest_run_for_episode(episode_id, instance)


def latest_runs_for_episodes(
    episode_ids: Sequence[int],
    instance: str = "",
    *,
    coordinator: JobCoordinator | None = None,
) -> dict[int, dict]:
    db, _ = _runs_db(coordinator)
    return db.latest_runs_for_episodes(episode_ids, instance)


def find_run_backend_by_job_id(
    job_id: str,
    *,
    coordinator: JobCoordinator | None = None,
) -> str | None:
    db, _ = _runs_db(coordinator)
    return db.find_run_backend_by_job_id(job_id)


def cancel_queued(card: dict, *, runs_dir: Path | None = None) -> None:
    """A queued episode that won't start: kept in its job and the history as "cancelled", not dropped."""
    now = datetime.now(timezone.utc)
    run_id = f"{now:%Y%m%d-%H%M%S-%f}-{card['tvdbId']}-{card['sxxeyy']}"
    done = {k: v for k, v in card.items() if k != "waiting"}
    write_run_card(
        run_id,
        {**done, "id": run_id, "outcome": "cancelled", "ended": now.isoformat()},
        runs_dir=runs_dir,
    )


def trace(text: str, debug: bool = False) -> None:
    """A line in the current attempt's output (in Activity), in grey; debug ones only in debug mode."""
    run = getattr(current, "run", None)
    if run and (DEBUG or not debug):
        text = no_credentials(text)
        run.raw(
            f"\r\x1b[2K\x1b[90m{'debug · ' if debug else '· '}{text}\x1b[0m\r\n".replace("\n", "\r\n")
            .replace("\r\r", "\r")
            .encode()
        )


FINALES = {
    "season": "season finale",
    "series": "series finale",
    "midseason": "mid-season finale",
}  # Sonarr's finaleType
AUTOMATIC = ("auto", "burst")  # tries nobody asked for by hand


def authentication_failures(card: dict) -> dict[str, str]:
    """Classified login failures by service, including cards written by the first Phase 1 schema."""
    stored = card.get("auth_failures")
    failures = (
        {service: observed for service, observed in stored.items() if service and observed}
        if isinstance(stored, dict)
        else {}
    )
    if card.get("auth_failure"):
        service = card.get("auth_failure_service") or card.get("service")
        observed = card.get("auth_failure_at") or card.get("ended")
        if service and observed:
            failures.setdefault(service, observed)
    return failures


def authentication_failure_backends(card: dict, failures: dict[str, str] | None = None) -> dict[str, str]:
    """The backend that produced each classified authentication failure."""
    stored = card.get("auth_failure_backends")
    backends = {service: str(backend or "") for service, backend in stored.items()} if isinstance(stored, dict) else {}
    for service in failures if failures is not None else authentication_failures(card):
        backends.setdefault(service, str(card.get("backend") or ""))
    return backends


def authentication_validations(
    card: dict,
    failures: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Successful provider operations by service, with legacy completed cards as evidence."""
    stored = card.get("auth_validations")
    validations = (
        {
            service: {
                "backend": str(result.get("backend") or ""),
                "observed_at": result["observed_at"],
            }
            for service, result in stored.items()
            if service and isinstance(result, dict) and isinstance(result.get("observed_at"), str)
        }
        if isinstance(stored, dict)
        else {}
    )
    if (
        not validations
        and not (failures if failures is not None else authentication_failures(card))
        and card.get("outcome") in ("downloaded", "kept", "import")
        and card.get("ended")
        and card.get("service")
    ):
        validations[card["service"]] = {
            "backend": str(card.get("backend") or ""),
            "observed_at": card["ended"],
        }
    return validations


def carry_authentication_failures(target: dict, source: dict) -> None:
    inherited = authentication_failures(source)
    if not inherited:
        return
    failures = target.setdefault("auth_failures", {})
    target_backends = target.setdefault("auth_failure_backends", {})
    source_backends = authentication_failure_backends(source)
    for service, observed in inherited.items():
        if observed >= failures.get(service, ""):
            failures[service] = observed
            target_backends[service] = source_backends.get(service, "")


def read_authentication_observations(
    strict: bool = False,
) -> dict[str, dict[str, dict]]:
    """Latest redacted authentication result by backend and service."""
    stored = read_json(current_coordinator().data_path("authentication.json"), {}, strict)
    if not isinstance(stored, dict):
        return {}
    observations = {}
    for backend, services in stored.items():
        if not isinstance(services, dict):
            continue
        valid = {}
        for service, observation in services.items():
            if not (
                isinstance(service, str)
                and isinstance(observation, dict)
                and observation.get("state") in ("validated", "needs_user_action")
                and isinstance(observation.get("observed_at"), str)
                and (observation.get("validated_at") is None or isinstance(observation.get("validated_at"), str))
            ):
                continue
            safe = {
                "state": observation["state"],
                "observed_at": observation["observed_at"],
                "validated_at": observation.get("validated_at"),
            }
            lifecycle = authentication_observation(observation.get("authentication"))
            fallback = authentication_observation(observation.get("fallback"))
            if lifecycle and lifecycle["state"] in TERMINAL_AUTHENTICATION_STATES:
                safe["authentication"] = lifecycle
            if fallback and fallback["state"] == "fallback":
                safe["fallback"] = fallback
            valid[service] = safe
        if valid:
            observations[str(backend)] = valid
    return observations


def read_authentication_clears() -> dict[str, dict[str, str]]:
    """When each backend's saved sign-ins were cleared: by backend, then by service (ALL_SERVICES for all of them)."""
    clears_path = current_coordinator().data_path(AUTHENTICATION_CLEARS_FILE.name)
    stored = read_json(clears_path, {})
    if not isinstance(stored, dict):
        return {}
    return {
        str(backend): {
            service: at for service, at in services.items() if isinstance(service, str) and isinstance(at, str)
        }
        for backend, services in stored.items()
        if isinstance(services, dict)
    }


def record_authentication_clear(service: str | None = None, backend: str = "") -> None:
    """Downloader's saved sign-ins were cleared, for one service or for all of a backend's: what was confirmed
    before is no longer evidence, and the services read "not checked yet" until a check or download confirms them."""
    clears_path = current_coordinator().data_path(AUTHENTICATION_CLEARS_FILE.name)
    with authentication_lock:
        clears = read_authentication_clears()
        clears.setdefault(backend, {})[service or ALL_SERVICES] = datetime.now(timezone.utc).isoformat()
        write_atomic(clears_path, json.dumps(clears))


def record_authentication_observations(
    observations_to_record: list[tuple[str, str, str, str]],
) -> None:
    """Keep a batch of authentication evidence after Activity history is pruned."""
    if not observations_to_record:
        return
    with authentication_lock:
        observations = read_authentication_observations(strict=True)
        changed = False
        for service, backend, state, observed_at in observations_to_record:
            backend_observations = observations.setdefault(backend, {})
            previous = backend_observations.get(service) or {}
            previous_validation = previous.get("validated_at")
            if previous.get("observed_at", "") > observed_at:
                if state == "validated" and (previous_validation is None or observed_at > previous_validation):
                    previous["validated_at"] = observed_at
                    changed = True
                continue
            backend_observations[service] = {
                "state": state,
                "observed_at": observed_at,
                "validated_at": observed_at if state == "validated" else previous_validation,
            }
            changed = True
        if changed:
            write_atomic(current_coordinator().data_path("authentication.json"), json.dumps(observations))


def record_authentication_observation(
    service: str,
    backend: str,
    state: str,
    observed_at: str,
    *,
    authentication: dict | None = None,
    fallback: dict | None = None,
) -> None:
    """Keep one authentication result outside a batch operation."""
    record_authentication_observations([(service, backend, state, observed_at)])
    lifecycle = authentication_observation(authentication)
    fallback = authentication_observation(fallback)
    if not (
        lifecycle
        and lifecycle["state"] in TERMINAL_AUTHENTICATION_STATES
        or fallback
        and fallback["state"] == "fallback"
    ):
        return
    auth_path = current_coordinator().data_path("authentication.json")
    with authentication_lock:
        observations = read_authentication_observations(strict=True)
        current = (observations.get(backend) or {}).get(service)
        if not current or current.get("observed_at") != observed_at:
            return
        if lifecycle and lifecycle["state"] in TERMINAL_AUTHENTICATION_STATES:
            current["authentication"] = lifecycle
        if fallback and fallback["state"] == "fallback":
            current["fallback"] = fallback
        write_atomic(auth_path, json.dumps(observations))


def _authentication_setup_key(service: str, backend: str) -> str:
    return f"{service}@{backend}" if backend else service


@contextlib.contextmanager
def _authentication_setup_lock(key: str) -> Iterator[None]:
    with authentication_sessions_lock:
        lock, users = authentication_session_locks.get(key, (threading.Lock(), 0))
        authentication_session_locks[key] = (lock, users + 1)
    try:
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
    finally:
        with authentication_sessions_lock:
            current_lock, users = authentication_session_locks[key]
            if users == 1:
                authentication_session_locks.pop(key)
            else:
                authentication_session_locks[key] = (current_lock, users - 1)


def _authentication_engine(name: str) -> SyncEngine:
    coord = current_coordinator()
    if coord.is_builtin_backend(name):
        return coord.engine
    if coord.worker_config(name) is None:
        raise ValueError(f"Worker {name!r} is not configured")
    return coord.resolve_engine(name)


def _authentication_engine_identity() -> str:
    return IN_PROCESS_ENGINE_IDENTITY


def _valid_authentication_session_id(value) -> bool:
    return isinstance(value, str) and AUTHENTICATION_SESSION_ID_RE.fullmatch(value) is not None


def _safe_authentication_record(session, *, active: bool) -> dict | None:
    if not isinstance(session, dict):
        return None
    service = session.get("service")
    backend = session.get("backend")
    session_id = session.get("session_id")
    if not all(isinstance(value, str) for value in (service, backend, session_id)):
        return None
    if not (
        AUTHENTICATION_SERVICE_RE.fullmatch(service)
        and (not backend or AUTHENTICATION_BACKEND_RE.fullmatch(backend))
        and _valid_authentication_session_id(session_id)
    ):
        return None
    safe = {
        "service": service,
        "backend": backend,
        "session_id": session_id,
    }
    backend_identity = session.get("backend_identity")
    if backend_identity is not None:
        if not isinstance(backend_identity, str) or not AUTHENTICATION_BACKEND_IDENTITY_RE.fullmatch(backend_identity):
            return None
        safe["backend_identity"] = backend_identity
    if not active:
        return safe
    fallback = authentication_observation(session.get("fallback"))
    if fallback and fallback["state"] == "fallback":
        safe["fallback"] = fallback
    terminal = authentication_observation(session.get("terminal"))
    terminal_at = session.get("terminal_at")
    if terminal and terminal["state"] in TERMINAL_AUTHENTICATION_STATES and isinstance(terminal_at, str):
        safe["terminal"] = terminal
        safe["terminal_at"] = terminal_at
    if session.get("error") is True:
        safe["error"] = True
    return safe


def _read_authentication_checkpoint(
    strict: bool = False,
) -> tuple[dict[str, dict], dict[str, dict]]:
    sessions_path = current_coordinator().data_path("authentication-sessions.json")
    stored = read_json(sessions_path, {}, strict)
    if not isinstance(stored, dict):
        return {}, {}
    sessions = {}
    for key, session in stored.items():
        if key == AUTHENTICATION_CLEANUPS_KEY or not isinstance(key, str):
            continue
        safe = _safe_authentication_record(session, active=True)
        if safe is None or key != _authentication_setup_key(safe["service"], safe["backend"]):
            continue
        sessions[key] = safe
    cleanups = {}
    stored_cleanups = stored.get(AUTHENTICATION_CLEANUPS_KEY)
    if isinstance(stored_cleanups, dict):
        for cleanup_id, cleanup in stored_cleanups.items():
            if not isinstance(cleanup_id, str) or not AUTHENTICATION_CLEANUP_ID_RE.fullmatch(cleanup_id):
                continue
            safe = _safe_authentication_record(cleanup, active=False)
            if safe is not None:
                cleanups[cleanup_id] = safe
    return sessions, cleanups


def _read_authentication_setups() -> dict[str, dict[str, str | dict | bool]]:
    return _read_authentication_checkpoint()[0]


def _read_authentication_cleanups() -> dict[str, dict[str, str]]:
    return _read_authentication_checkpoint()[1]


def _write_authentication_checkpoint(sessions: dict[str, dict], cleanups: dict[str, dict]) -> None:
    stored = {**sessions}
    if cleanups:
        stored[AUTHENTICATION_CLEANUPS_KEY] = cleanups
    sessions_path = current_coordinator().data_path("authentication-sessions.json")
    write_atomic(sessions_path, json.dumps(stored), mode=0o600)


def _authentication_setup_session(key: str) -> dict | None:
    with authentication_sessions_lock:
        return _read_authentication_setups().get(key)


def _checkpoint_authentication_setup(key: str, session: dict) -> bool:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = sessions.get(key)
        if not current or current["session_id"] != session["session_id"]:
            return False
        if current != session:
            sessions[key] = session
            _write_authentication_checkpoint(sessions, cleanups)
        return True


def _retain_authentication_setup_error(key: str, session: dict) -> None:
    try:
        _checkpoint_authentication_setup(key, {**session, "error": True})
    except OSError:
        pass


def _remove_authentication_setup(key: str, session_id: str) -> None:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = sessions.get(key)
        if current and current["session_id"] == session_id:
            sessions.pop(key)
            _write_authentication_checkpoint(sessions, cleanups)


def _orphan_authentication_setup(key: str, session: dict) -> bool:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = sessions.get(key)
        if not current or current["session_id"] != session["session_id"]:
            return False
        cleanup_id = uuid.uuid4().hex
        while cleanup_id in cleanups:
            cleanup_id = uuid.uuid4().hex
        cleanup = {
            "service": current["service"],
            "backend": current["backend"],
            "session_id": current["session_id"],
        }
        if current.get("backend_identity"):
            cleanup["backend_identity"] = current["backend_identity"]
        cleanups[cleanup_id] = cleanup
        sessions.pop(key)
        _write_authentication_checkpoint(sessions, cleanups)
        return True


def _checkpoint_authentication_cleanup(cleanup_id: str, cleanup: dict) -> bool:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = cleanups.get(cleanup_id)
        if not current or current["session_id"] != cleanup["session_id"]:
            return False
        if current != cleanup:
            cleanups[cleanup_id] = cleanup
            _write_authentication_checkpoint(sessions, cleanups)
        return True


def _remove_authentication_cleanup(cleanup_id: str, session_id: str) -> None:
    with authentication_sessions_lock:
        sessions, cleanups = _read_authentication_checkpoint(strict=True)
        current = cleanups.get(cleanup_id)
        if current and current["session_id"] == session_id:
            cleanups.pop(cleanup_id)
            _write_authentication_checkpoint(sessions, cleanups)


def _authentication_setup_prompt(key: str, session: dict) -> tuple[SyncEngine, PromptState]:
    engine = _authentication_engine(session["backend"])
    previous_identity = session.get("backend_identity")
    try:
        prompt_state = engine.auth.get_prompt(session["session_id"], timeout=4.0)
    except EngineError as error:
        if _is_not_found(error) and previous_identity and previous_identity != _authentication_engine_identity():
            raise ValueError("Authentication session is not on the configured Engine") from error
        raise
    current_identity = _authentication_engine_identity()
    if previous_identity != current_identity:
        bound = {**session, "backend_identity": current_identity}
        if not _checkpoint_authentication_setup(key, bound):
            raise ValueError("Authentication session is no longer available") from None
        session.update(bound)
    return engine, prompt_state


def _authentication_setup_owner(key: str, session: dict) -> SyncEngine:
    engine = _authentication_engine(session["backend"])
    if session.get("backend_identity") == _authentication_engine_identity():
        return engine
    engine, _ = _authentication_setup_prompt(key, session)
    return engine


def _authentication_cleanup_owner(cleanup_id: str, cleanup: dict) -> SyncEngine:
    engine = _authentication_engine(cleanup["backend"])
    current_identity = _authentication_engine_identity()
    if cleanup.get("backend_identity") == current_identity:
        return engine
    try:
        engine.auth.get_prompt(cleanup["session_id"], timeout=4.0)
    except EngineError as error:
        if _is_not_found(error):
            raise ValueError("Authentication session is not on the configured Engine") from error
        raise
    bound = {**cleanup, "backend_identity": current_identity}
    if not _checkpoint_authentication_cleanup(cleanup_id, bound):
        raise ValueError("Authentication cleanup is no longer available")
    cleanup.update(bound)
    return engine


def _retry_authentication_cleanups() -> None:
    coord = current_coordinator()
    now = time.monotonic()
    owners = (_authentication_engine_identity(),)
    with authentication_sessions_lock:
        cleanup_ids = list(_read_authentication_cleanups())
        if not cleanup_ids:
            coord.auth_cleanup_state.update(retry_at=0.0, retry_index=0, retry_owners=())
            return
        retry_at = coord.auth_cleanup_state["retry_at"]
        retry_index = coord.auth_cleanup_state["retry_index"]
        retry_owners = coord.auth_cleanup_state["retry_owners"]
        if owners == retry_owners and now < retry_at:
            return
        cleanup_id = cleanup_ids[retry_index % len(cleanup_ids)]
        next_index = retry_index + 1
        next_at = now + AUTHENTICATION_CLEANUP_RETRY_SECONDS
        coord.auth_cleanup_state.update(retry_index=next_index, retry_at=next_at, retry_owners=owners)
    with _authentication_setup_lock(f"{AUTHENTICATION_CLEANUPS_KEY}:{cleanup_id}"):
        cleanup = _read_authentication_cleanups().get(cleanup_id)
        if not cleanup:
            return
        try:
            owner = _authentication_cleanup_owner(cleanup_id, cleanup)
            owner.auth.close_session(cleanup["session_id"], timeout=4.0)
        except (OSError, ValueError):
            return
        except EngineError as error:
            if not _is_not_found(error) or not cleanup.get("backend_identity"):
                return
        try:
            _remove_authentication_cleanup(cleanup_id, cleanup["session_id"])
        except OSError:
            pass


def _authentication_setup_error(session: dict, error: EngineError | None = None) -> dict:
    is_network = error is not None and (error.code is APIErrorCode.NETWORK_ERROR or not error.status)
    return {
        "service": session["service"],
        "backend": session["backend"],
        "state": "error",
        "failure": "network" if is_network else "application",
    }


def _terminal_authentication_setup(session: dict) -> dict:
    result = {
        "service": session["service"],
        "backend": session["backend"],
        **session["terminal"],
    }
    if session.get("fallback"):
        result["fallback"] = session["fallback"]
    return result


def _pending_authentication_cleanup(session: dict) -> dict:
    return {
        "service": session["service"],
        "backend": session["backend"],
        "state": "cancelled",
        "cleanup_pending": True,
    }


def _record_terminal_authentication_setup(session: dict) -> None:
    terminal = session["terminal"]
    record_authentication_observation(
        session["service"],
        session["backend"],
        "validated" if terminal["state"] == "authenticated" else "needs_user_action",
        session["terminal_at"],
        authentication=terminal,
        fallback=session.get("fallback"),
    )


def _finish_authentication_setup(key: str, session: dict) -> dict:
    try:
        engine = _authentication_setup_owner(key, session)
    except (EngineError, ValueError) as error:
        if session["terminal"]["state"] == "cancelled":
            return _pending_authentication_cleanup(session)
        return _authentication_setup_error(session, error if isinstance(error, EngineError) else None)
    try:
        engine.auth.close_session(session["session_id"], timeout=4.0)
    except EngineError as error:
        if not _is_not_found(error):
            failed = {**session, "error": True}
            _checkpoint_authentication_setup(key, failed)
            return _authentication_setup_error(session, error)
    try:
        _record_terminal_authentication_setup(session)
        _remove_authentication_setup(key, session["session_id"])
    except OSError:
        failed = {**session, "error": True}
        _checkpoint_authentication_setup(key, failed)
        return _authentication_setup_error(session)
    return _terminal_authentication_setup(session)


def configured_controls(config: dict):
    """(TVDB id, the series as one title of one service) for each title the series config names, in order: the
    series' page, its fallback's, each season page's, and each programme a programmes series maps."""
    series = config.get("series") or {}
    for tvdb, show in series.items() if isinstance(series, dict) else []:
        if not isinstance(show, dict):
            continue
        candidates = [show, fallback_show(show)]
        pages = show.get("season_pages")
        if isinstance(pages, dict):
            candidates.extend(season_page(show, season) for season in pages)
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            title = candidate.get("title") or candidate.get("url")
            if isinstance(title, str) and title.strip():
                yield tvdb, {**candidate, "title": title.strip()}
        if show.get("programmes") is True:
            programme_map = show.get("programme_map") or {}
            if isinstance(programme_map, dict):
                for title in programme_map.values():
                    if isinstance(title, str) and title.strip():
                        yield tvdb, {**show, "title": title.strip()}


def _authentication_setup_control(service: str) -> tuple[dict, dict]:
    config = read_file()
    for _, control in configured_controls(config):
        if control.get("service") == service:
            return control, config
    return {"service": service}, config  # no series yet: the service's own and the global defaults sign it in


def start_authentication_setup(service: str, backend: str = "") -> dict:
    """Start or reuse one sign-in-only provider authentication session for a service."""
    if not AUTHENTICATION_SERVICE_RE.fullmatch(service) or (
        backend and not AUTHENTICATION_BACKEND_RE.fullmatch(backend)
    ):
        raise ValueError("Invalid service or backend")
    if backend:
        raise ValueError("Unknown backend")
    key = _authentication_setup_key(service, backend)
    with _authentication_setup_lock(key):
        session = _authentication_setup_session(key)
        if session and session.get("terminal"):
            if session["terminal"]["state"] == "cancelled":
                _orphan_authentication_setup(key, session)
                session = None
            else:
                result = _finish_authentication_setup(key, session)
                if result["state"] != "error" or not _authentication_setup_session(key):
                    return result
                same_owner = session.get("backend_identity") == _authentication_engine_identity()
                if same_owner:
                    try:
                        _record_terminal_authentication_setup(session)
                    except OSError:
                        return result
                if not _orphan_authentication_setup(key, session):
                    return result
                if same_owner and session["terminal"]["state"] == "authenticated":
                    return _terminal_authentication_setup(session)
                session = None
        if session and not session.get("error"):
            return {"service": service, "backend": backend, "state": "authenticating"}
        if session:
            try:
                old_owner = _authentication_setup_owner(key, session)
                old_owner.auth.close_session(session["session_id"], timeout=4.0)
            except ValueError:
                _orphan_authentication_setup(key, session)
            except EngineError as error:
                if _is_not_found(error) and session.get("backend_identity"):
                    _remove_authentication_setup(key, session["session_id"])
                else:
                    _orphan_authentication_setup(key, session)
            else:
                _remove_authentication_setup(key, session["session_id"])
        owner = _authentication_engine(backend)
        control, config = _authentication_setup_control(service)
        created = owner.auth.create_session(
            service,
            auth_only=True,
            options=serve_params(control, config, owner),
        )
        session_id = created.session_id
        if not _valid_authentication_session_id(session_id):
            raise EngineError(APIErrorCode.SERVICE_ERROR, "Engine did not create an authentication session")
        session = {
            "service": service,
            "backend": backend,
            "session_id": session_id,
            "backend_identity": _authentication_engine_identity(),
        }
        try:
            with authentication_sessions_lock:
                sessions, cleanups = _read_authentication_checkpoint(strict=True)
                sessions[key] = session
                _write_authentication_checkpoint(sessions, cleanups)
        except BaseException:
            try:
                owner.auth.close_session(session_id, timeout=4.0)
            except EngineError:
                pass
            raise
    return {"service": service, "backend": backend, "state": "authenticating"}


def _transient_authentication_setup(session: dict, prompt_state: PromptState) -> tuple[dict, dict | None]:
    observation = authentication_observation(prompt_state.authentication)
    result: dict = {"service": session["service"], "backend": session["backend"]}
    if observation:
        result.update(observation)
    else:
        result["state"] = "authenticating"
    message = prompt_state.approval_message
    if isinstance(message, str) and message:
        result["approval"] = {"message": message[:2000]}
    prompt = prompt_state.prompt
    if isinstance(prompt, str) and prompt:
        result["prompt"] = prompt[:500]
    return result, observation


def has_pending_authentication_setups() -> bool:
    """Fast local check for active authentication setups or pending orphan cleanups (zero Engine calls)."""
    with authentication_sessions_lock:
        return bool(_read_authentication_setups() or _read_authentication_cleanups())


def authentication_setups() -> list[dict]:
    """Poll active setups and retry private orphan cleanup while keeping prompts transient."""
    results = []
    with authentication_sessions_lock:
        keys = list(_read_authentication_setups())
    for key in keys:
        with _authentication_setup_lock(key):
            session = _authentication_setup_session(key)
            if not session:
                continue
            if session.get("terminal"):
                if session["terminal"]["state"] == "cancelled":
                    _orphan_authentication_setup(key, session)
                    continue
                results.append(_finish_authentication_setup(key, session))
                continue
            established_owner = bool(session.get("backend_identity"))
            try:
                _, prompt_state = _authentication_setup_prompt(key, session)
            except ValueError:
                _retain_authentication_setup_error(key, session)
                results.append(_authentication_setup_error(session))
                continue
            except EngineError as error:
                result = _authentication_setup_error(session, error)
                if _is_not_found(error) and established_owner:
                    try:
                        observed_at = datetime.now(timezone.utc).isoformat()
                        record_authentication_observation(
                            session["service"],
                            session["backend"],
                            "needs_user_action",
                            observed_at,
                            authentication={"state": "error", "failure": "application"},
                            fallback=session.get("fallback"),
                        )
                        _remove_authentication_setup(key, session["session_id"])
                    except OSError:
                        _retain_authentication_setup_error(key, session)
                else:
                    _retain_authentication_setup_error(key, session)
                results.append(result)
                continue
            result, observation = _transient_authentication_setup(session, prompt_state)
            if observation and observation["state"] == "fallback":
                session = {**session, "fallback": observation}
            session.pop("error", None)
            session_status = (
                prompt_state.status.value if hasattr(prompt_state.status, "value") else str(prompt_state.status)
            )
            still_authenticating = session_status == "authenticating"
            if session_status == "failed" and (
                not observation or observation["state"] not in ("error", "timed_out", "cancelled")
            ):
                observation = {"state": "error", "failure": "application"}
                result = {"service": session["service"], "backend": session["backend"], **observation}
            if observation and observation["state"] in TERMINAL_AUTHENTICATION_STATES and not still_authenticating:
                try:
                    terminal = {
                        **session,
                        "terminal": observation,
                        "terminal_at": datetime.now(timezone.utc).isoformat(),
                    }
                    _checkpoint_authentication_setup(key, terminal)
                except OSError:
                    results.append(_authentication_setup_error(session))
                    continue
                results.append(_finish_authentication_setup(key, terminal))
                continue
            if still_authenticating and result.get("state") in TERMINAL_AUTHENTICATION_STATES:
                result = {"service": session["service"], "backend": session["backend"], "state": "authenticating"}
            _checkpoint_authentication_setup(key, session)
            results.append(result)
    _retry_authentication_cleanups()
    return results


def answer_authentication_setup(service: str, response: str, backend: str = "") -> dict:
    """Send one transient prompt answer to the owning core session."""
    if not isinstance(response, str) or not response.strip() or len(response) > 512:
        raise ValueError("Enter the requested response")
    key = _authentication_setup_key(service, backend)
    with _authentication_setup_lock(key):
        session = _authentication_setup_session(key)
        if not session:
            raise ValueError("No authentication session is waiting")
        _authentication_setup_owner(key, session).auth.submit_prompt(session["session_id"], response)
    return {"status": "accepted"}


def cancel_authentication_setup(service: str, backend: str = "") -> dict:
    """Free one setup slot while retaining any unfinished remote cleanup privately."""
    key = _authentication_setup_key(service, backend)
    with _authentication_setup_lock(key):
        session = _authentication_setup_session(key)
        if session:
            try:
                owner = _authentication_setup_owner(key, session)
            except (EngineError, ValueError):
                _orphan_authentication_setup(key, session)
                return _pending_authentication_cleanup(session)
            try:
                owner.auth.close_session(session["session_id"])
            except EngineError as error:
                if not _is_not_found(error):
                    _orphan_authentication_setup(key, session)
                    return _pending_authentication_cleanup(session)
            _remove_authentication_setup(key, session["session_id"])
    return {"service": service, "backend": backend, "state": "cancelled"}


class EpisodeRun:
    """One download attempt's log and card, for the web page's terminal and its history.

    <id>.log holds what the terminal shows; <id>.json the series, episode, times and
    outcome (downloaded, failed, kept, unavailable). An episode's checks that found nothing
    (a release burst makes one every 30 s) fold into its next attempt: one line in the
    history, their logs one after the other in its terminal.
    """

    active: set[str] = COORDINATOR._active_runs  # ids of the runs going on now; any other without an end was cut off
    _approvals: dict[str, dict[str, str]] = COORDINATOR._approvals
    _approval_lock = COORDINATOR._approval_lock
    _authentications: dict[str, dict] = COORDINATOR._authentications
    _authentication_lock = COORDINATOR._authentication_lock
    coordinator: JobCoordinator = COORDINATOR
    ended_attempt: str | None = None
    failure_stage = ""
    failure_code = ""
    direct_output_dir: Path | None = None
    attempt_generation: int | None = None

    def __init__(
        self,
        ep: dict,
        show: dict,
        kind: str,
        service_sxxeyy: str = "",
        batch: str | None = None,
        *,
        direct_child: jobs.JobChild | None = None,
        inst: Mapping | None = None,
        coordinator: JobCoordinator | None = None,
    ):
        self.coordinator = current_coordinator(coordinator)
        self.inst: dict | None = dict(inst) if inst is not None else None
        inst_name = _inst_name(self.inst)
        runs_dir = self.coordinator.runs_dir()
        active_runs = self.coordinator.active_runs
        runs_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        if direct_child:
            series, tvdb = direct_child.request.label, None
            sxxeyy = direct_child.request.selector or ""
            suffix = f"direct-{uuid.uuid4().hex}"
        else:
            series, tvdb = ep["series"]["title"], ep["series"]["tvdbId"]
            sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
            suffix = f"{tvdb}-{sxxeyy}"
        self.id = f"{now:%Y%m%d-%H%M%S-%f}-{suffix}"
        self.card = {
            "id": self.id,
            "series": series + (f" · {inst_name}" if inst_name else ""),
            "tvdbId": tvdb,
            "sxxeyy": sxxeyy,
            "title": ep.get("title"),  # Sonarr's episode title; none for a direct download
            **({"childId": direct_child.id, "selector": direct_child.request.selector} if direct_child else {}),
            "service": show["service"],
            "kind": kind,
            "started": now.isoformat(),
            "ended": None,
            "outcome": None,
            "episodeId": ep.get("id"),
            "serviceEpisode": service_sxxeyy or sxxeyy,
            # For Activity's detail: where it stands (queued, downloading, finishing, importing),
            # the job's live figures, every track seen so far, and why it ended as it did.
            "step": "queued",
            "live": {},
            "tracks": [],
            "parts": None,
            "cause": "",
            "detail": "",
            **({"batch": batch} if batch else {}),  # picked with others: one job in Activity
            **({"instance": inst_name} if inst_name else {}),  # for another Sonarr: its name
        }
        if kind == "retry" or batch:  # in a job: one card per episode, whatever its tries
            self.take_over_failures(batch)
        elif kind in AUTOMATIC:  # a sync or a release burst trying again: one card for its failures in a row
            self.take_over_failures(automatic=True)
        self.log = (runs_dir / f"{self.id}.log").open("ab")
        self.raw(
            f"\x1b[90m── {now.astimezone(self.coordinator.local_timezone()):%a %d %b %H:%M:%S} · {kind} ──\x1b[0m\r\n".encode()
        )
        active_runs.add(
            self.id
        )  # before its first card is saved: the history never offers a card being born for deletion
        try:
            self.save()
        except BaseException:
            active_runs.discard(self.id)  # no card, no run
            self.coordinator.active_run_cards.pop(self.id, None)
            self.log.close()
            raise
        current.run = self

    def say(self, text: str) -> None:
        text = no_credentials(text)
        print(text, flush=True)
        self.raw(f"{text}\r\n".encode())

    def raw(self, chunk: bytes) -> None:
        self.log.write(chunk)
        self.log.flush()

    def step(self, name: str) -> None:
        self.card["step"] = name
        self.save()

    def set_approval(self, approval: dict | None) -> None:
        """Publish one approval only in memory for this run, or clear it."""
        message = approval.get("message") if isinstance(approval, dict) else None
        with self.coordinator._approval_lock:
            if isinstance(message, str) and message:
                self.coordinator._approvals[self.id] = {
                    "run": self.id,
                    "service": str(self.card.get("service") or ""),
                    "message": message[:2000],
                }
            else:
                self.coordinator._approvals.pop(self.id, None)

    @classmethod
    def approvals(cls, coordinator: JobCoordinator | None = None) -> list[dict[str, str]]:
        return current_coordinator(coordinator).run_approvals()

    def set_authentication(self, value: dict | None) -> None:
        """Publish one redacted lifecycle state for this run; keep only terminal states on disk."""
        observation = authentication_observation(value)
        with self.coordinator._authentication_lock:
            if observation and observation["state"] not in TERMINAL_AUTHENTICATION_STATES:
                self.coordinator._authentications[self.id] = {
                    "run": self.id,
                    "service": str(self.card.get("service") or ""),
                    "observation": observation,
                    **({"backend": self.card["backend"]} if self.card.get("backend") else {}),
                }
                return
            self.coordinator._authentications.pop(self.id, None)
        if observation and observation["state"] in TERMINAL_AUTHENTICATION_STATES:
            if self.card.get("authentication") != observation:
                self.card["authentication"] = observation
                self.save()

    @classmethod
    def authentications(cls, coordinator: JobCoordinator | None = None) -> list[dict]:
        return current_coordinator(coordinator).run_authentications()

    def observe_authentication(self, service: str, backend: str, state: str) -> None:
        """Persist a classified provider result when that provider attempt completes."""
        observed_at = datetime.now(timezone.utc).isoformat()
        failures = authentication_failures(self.card)
        failure_backends = authentication_failure_backends(self.card)
        attempt_failures = self.card.setdefault("auth_attempt_failures", {})
        if state == "validated":
            validations = self.card.setdefault("auth_validations", {})
            previous = validations.get(service) if isinstance(validations.get(service), dict) else {}
            if observed_at >= previous.get("observed_at", ""):
                validations[service] = {"backend": backend, "observed_at": observed_at}
            if failure_backends.get(service, "") == backend and failures.get(service, "") <= observed_at:
                failures.pop(service, None)
                failure_backends.pop(service, None)
                attempt_failures.pop(service, None)
        else:
            failures[service] = observed_at
            failure_backends[service] = backend
            attempt_failures[service] = {"backend": backend, "observed_at": observed_at}
        if failures:
            self.card["auth_failures"] = failures
            self.card["auth_failure_backends"] = failure_backends
        else:
            self.card.pop("auth_failures", None)
            self.card.pop("auth_failure_backends", None)
        self.save()
        try:
            record_authentication_observation(service, backend, state, observed_at)
        except OSError as error:
            print(
                f"Could not persist authentication observation: {no_credentials(error)}",
                flush=True,
            )

    def durable_child(self) -> jobs.JobChild | None:
        if identifier := self.card.get("childId"):
            job = self.coordinator.job_store().get_job(self.card["batch"])
            return next((c for c in job.children if c.id == identifier), None) if job else None
        return self.coordinator.durable_child(
            self.card.get("batch"),
            self.card.get("episodeId"),
            self.card.get("instance"),
        )

    def verify_ownership(self) -> None:
        batch = self.card.get("batch")
        child = self.durable_child()
        if not batch or not child:
            return
        if self.attempt_generation is None and not self.card.get("job_id"):
            return
        self.coordinator.job_store().verify_attempt_ownership(
            batch,
            child.id,
            attempt_id=self.card.get("job_id"),
            backend=str(self.card.get("backend") or ""),
            generation=self.attempt_generation,
        )

    def finish_durable(self, outcome: str, cause: str, auth_failed: bool) -> None:
        batch = self.card.get("batch")
        child = self.durable_child()
        if not batch or not child or child.state not in jobs.ACTIVE_CHILD_STATES:
            return
        coord = self.coordinator
        store = coord.job_store()
        held = batch in coord.paused_jobs or coord.pause_all_active
        ownership = (
            {
                "expected_attempt_id": self.card.get("job_id"),
                "expected_backend": str(self.card.get("backend") or ""),
                "expected_generation": self.attempt_generation,
            }
            if self.attempt_generation is not None
            else {}
        )
        if outcome in ("downloaded", "kept", "import"):
            store.complete_child(batch, child.id, paused=held, **ownership)
        elif outcome == "stopped":
            store.stop_child(batch, child.id, paused=held, **ownership)
        elif outcome == "cancelled":
            store.cancel_child(batch, child.id, paused=held, **ownership)
        elif outcome in ("failed", "unavailable"):
            if self.card.get("unconfirmed_job"):
                if getattr(current, "audio_batch", None) != batch or not (child.attempt_job_id or child.submission):
                    with on_coordinator(coord):
                        pause_job(batch, True)
                return
            failure = jobs.classify_failure(
                cause,
                error_code=self.failure_code,
                phase=(self.card.get("live") or {}).get("phase") or "",
                stage=self.failure_stage,
                auth_failed=auth_failed,
            )
            with coord.jobs_lock:
                job = store.fail_child(batch, child.id, failure, paused=held, **ownership)
                hold_siblings = failure.scope == "shared" and job.state in jobs.ACTIVE_JOB_STATES
                if hold_siblings:
                    coord.paused_jobs.add(batch)
            if hold_siblings:
                with on_coordinator(coord):
                    pause_job(batch, True, failure)

    def finish(
        self,
        outcome: str,
        cause: str = "",
        detail: str = "",
        *,
        auth_failed: bool = False,
    ) -> None:
        with on_coordinator(self.coordinator):
            self._finish_in_context(outcome, cause, detail, auth_failed=auth_failed)

    def _finish_in_context(
        self,
        outcome: str,
        cause: str = "",
        detail: str = "",
        *,
        auth_failed: bool = False,
    ) -> None:
        if asked := self.card.pop("prompt", None):  # failed or stopped mid-question: nobody can answer it now
            close_question(asked["id"])
        self.set_approval(None)
        self.set_authentication(None)
        if finished_job_id := str(self.card.get("job_id") or "").strip():
            self.coordinator.unbind_attempt(finished_job_id)
        if getattr(current, "run", None) is self:
            current.run = None
        stale = outcome == "stale"
        try:
            if not stale:
                self.finish_durable(outcome, cause, auth_failed)
        except jobs.AttemptConflict as conflict:
            stale = True
            cause = cause or str(conflict)
            print(no_credentials(conflict), flush=True)
        except jobs.JobStoreError as error:
            print(no_credentials(error), flush=True)
            if batch := self.card.get("batch"):
                with self.coordinator.jobs_lock:
                    self.coordinator.paused_jobs.add(batch)
        if stale:
            outcome = "stale"
            self.card["stale_result"] = True
        self.card.update(cause=no_credentials(cause), detail=no_credentials(detail))
        if outcome in ("failed", "unavailable"):
            if self.failure_code:
                self.card["failure_code"] = self.failure_code
            if self.failure_stage:
                self.card["failure_stage"] = self.failure_stage
        self.log.close()
        ended = datetime.now(timezone.utc).isoformat()
        self.card.update(ended=ended, outcome=outcome)
        failures = authentication_failures(self.card)
        failure_backends = authentication_failure_backends(self.card)
        validations = authentication_validations(self.card)
        stored_attempt_failures = self.card.get("auth_attempt_failures")
        attempt_failures = (
            {
                failed_service: {
                    "backend": str(result.get("backend") or ""),
                    "observed_at": result["observed_at"],
                }
                for failed_service, result in stored_attempt_failures.items()
                if failed_service and isinstance(result, dict) and isinstance(result.get("observed_at"), str)
            }
            if isinstance(stored_attempt_failures, dict) and not stale
            else {}
        )
        service = self.card.get("service")
        backend = str(self.card.get("backend") or "")
        if stale:
            self.card.pop("unconfirmed_job", None)
        elif outcome in (
            "downloaded",
            "kept",
            "import",
        ):  # a later try of this attempt got through: nothing left unconfirmed (#10)
            self.card.pop("unconfirmed_job", None)
            for validated_service, result in validations.items():
                if (
                    failure_backends.get(validated_service, "") == result["backend"]
                    and failures.get(validated_service, "") <= result["observed_at"]
                ):
                    failures.pop(validated_service, None)
                    failure_backends.pop(validated_service, None)
            self.card["auth_validations"] = validations
        elif auth_failed and not attempt_failures:
            failures[service] = ended
            failure_backends[service] = backend
            attempt_failures[service] = {"backend": backend, "observed_at": ended}
        for key in ("auth_failure", "auth_failure_at", "auth_failure_service"):
            self.card.pop(key, None)
        if failures:
            self.card["auth_failures"] = failures
            self.card["auth_failure_backends"] = failure_backends
        else:
            self.card.pop("auth_failures", None)
            self.card.pop("auth_failure_backends", None)
        self.card.pop("auth_attempt_failures", None)
        if not stale and outcome in (
            "downloaded",
            "import",
            "kept",
        ):  # a new file: the release watch must not see it missing
            self.coordinator.broadcast_episodes_cache.clear()
        if not stale and outcome == "downloaded" and not self.card.get("childId"):
            drop_upgrade_find(
                self.card.get("instance", ""),
                self.card.get("tvdbId"),
                self.card.get("sxxeyy"),
            )
        if not stale:
            self.fold_checks()
        try:
            self.save()
            if not stale:
                try:
                    for validated_service, result in validations.items():
                        record_authentication_observation(
                            validated_service,
                            result["backend"],
                            "validated",
                            result["observed_at"],
                        )
                    for failed_service, result in attempt_failures.items():
                        record_authentication_observation(
                            failed_service,
                            result["backend"],
                            "needs_user_action",
                            result["observed_at"],
                        )
                except OSError as error:
                    print(
                        f"Could not persist authentication observation: {no_credentials(error)}",
                        flush=True,
                    )
        finally:
            # Only once its end is on disk: the page, told a run ended, reads the history at once; read between the two, a
            # card without an end that no run follows was "interrupted", and stayed so on the page (by mj23au, #17).
            # Its end not written (a full disk): no longer running all the same, or it stays so until a restart
            self.coordinator.active_runs.discard(self.id)
            self.coordinator.active_run_cards.pop(self.id, None)
            self.coordinator.clear_stop_waiting(self.id)
        prune_runs()

    def take_over_failures(self, batch: str | None = None, automatic: bool = False) -> None:
        """A retry takes the place of this episode's failed, stopped, cancelled or cut-off attempts (in a job,
        that job's): one line in the history, their logs before its own, and how many attempts it makes in all.
        An automatic try (the sync, a release burst) takes only the automatic tries that failed before it: what
        was stopped or picked by hand keeps its own card. The failure last told carries over: told once."""
        if self.card.get("childId"):
            return
        db, runs_dir = _runs_db(self.coordinator)
        active_runs = self.coordinator.active_runs
        attempts = 1
        consumed_ids: list[str] = []
        for run_id, c in db.list_runs_by_episode_with_ids(
            self.card["tvdbId"],
            self.card["sxxeyy"],
            self.card.get("instance", ""),
            ascending=True,
        ):
            if not isinstance(c, dict) or not isinstance(c.get("id"), str):
                continue
            cut_off = not c.get("ended") and c["id"] not in active_runs
            if c["id"] == self.id or not (cut_off or c.get("outcome") in ("failed", "stopped", "cancelled")):
                continue
            if c.get("instance", "") != self.card.get("instance", ""):
                continue  # the same episode, for another Sonarr
            if batch and c.get("batch") != batch:
                continue  # another job's: its own card there
            if automatic and (c.get("kind") not in AUTOMATIC or c.get("outcome") != "failed"):
                continue
            if c.get("told"):
                self.card["told"] = c["told"]
            carry_authentication_failures(self.card, c)
            pending = c.get("unconfirmed_job") or (
                {"backend": c.get("backend"), "job_id": c.get("job_id")} if cut_off else {}
            )
            if pending.get("job_id") and (child := self.durable_child()) and child.attempt_job_id == pending["job_id"]:
                self.card.setdefault("unconfirmed_job", pending)
            log = runs_dir / f"{c['id']}.log"
            if log.exists():
                with (runs_dir / f"{self.id}.log").open("ab") as mine:
                    mine.write(log.read_bytes())
            attempts += c.get("attempts", 1)
            consumed_ids.append(run_id)
        if consumed_ids:
            delete_run_cards(consumed_ids, coordinator=self.coordinator)
        self.card["attempts"] = attempts

    def fold_checks(self) -> None:
        """This episode's earlier "not out yet" cards, taken into this one: their count, and their logs before its own."""
        if self.card.get("childId"):
            return
        db, runs_dir = _runs_db(self.coordinator)
        earlier: list[tuple[str, dict]] = []
        for run_id, c in db.list_runs_by_episode_with_ids(
            self.card["tvdbId"],
            self.card["sxxeyy"],
            self.card.get("instance", ""),
            ascending=True,
        ):
            if (
                isinstance(c, dict)
                and isinstance(c.get("id"), str)
                and c["id"] != self.id
                and c.get("outcome") == "unavailable"
                and c.get("ended")
                and c.get("instance", "") == self.card.get("instance", "")
            ):
                earlier.append((run_id, c))
        if not earlier:
            self.card.setdefault("checks", 1)
            return
        log = runs_dir / f"{self.id}.log"
        mine = log.read_bytes() if log.exists() else b""
        before = b"".join(
            (runs_dir / f"{c['id']}.log").read_bytes() for _, c in earlier if (runs_dir / f"{c['id']}.log").exists()
        )
        write_atomic(log, before + mine)
        for _, c in earlier:
            carry_authentication_failures(self.card, c)
        self.card["checks"] = sum(c.get("checks", 1) for _, c in earlier) + 1
        self.card["first_check"] = earlier[0][1].get("first_check") or earlier[0][1]["started"]
        delete_run_cards([run_id for run_id, _ in earlier], coordinator=self.coordinator)

    def publish_progress(self) -> None:
        if self.id in self.coordinator.active_runs:
            self.coordinator.active_run_cards[self.id] = copy.deepcopy(self.card)

    def save(self) -> None:
        write_run_card(self.id, self.card, coordinator=self.coordinator)
        self.publish_progress()


def tell_failure(run: EpisodeRun, cause: str, send) -> None:
    """A failure notified once: the same cause again (the next sync, the next try of a burst) says nothing new."""
    if run.card.get("told") != cause:
        send()
        run.card["told"] = cause


def prune_runs(coordinator: JobCoordinator | None = None) -> None:
    active = current_coordinator(coordinator)
    db, runs_dir = _runs_db(active)
    active_runs = active.active_runs
    snap = active.settings_snapshot()
    keep = snap.runs_keep
    max_days = snap.runs_max_days
    files: dict[str, list[str]] = {}
    try:
        with os.scandir(runs_dir) as entries:
            for entry in entries:
                # Run ids contain no dots. Sidecars can have more than one suffix.
                stem, dot, _suffix = entry.name.partition(".")
                if not stem or not dot:
                    continue
                files.setdefault(stem, []).append(entry.name)
    except FileNotFoundError:
        pass
    cards = db.list_run_ids_desc()  # ids start with the time: newest first
    too_old = (datetime.now(timezone.utc) - timedelta(days=max_days)).strftime("%Y%m%d")
    pruned_ids: list[str] = []
    for index, stem in enumerate(cards):
        if (index < keep and stem[:8] >= too_old) or stem in active_runs:
            continue
        pruned_ids.append(stem)
    if pruned_ids:
        delete_run_cards(pruned_ids, coordinator=active, remove_sidecars=False)
        for stem in pruned_ids:
            for name in files.get(stem, ()):
                (runs_dir / name).unlink(missing_ok=True)


class JobFailed(Exception):
    """downloader ran the download and it failed (or was stopped). The message is all it
    said, for the terminal; `cause` the one line that matters, for notifications."""

    def __init__(
        self,
        message: str,
        status: str = "failed",
        cause: str = "",
        error_code: str = "",
    ):
        super().__init__(message)
        self.status = status
        self.cause = cause or message
        self.error_code = error_code


def configured_worker_for_service(
    service: str,
    config: Mapping | None = None,
    *,
    coordinator: JobCoordinator | None = None,
) -> str:
    """Return configured optional worker name for ``service``, else '' for built-in engine."""
    coord = current_coordinator(coordinator)
    with on_coordinator(coord):
        cfg = read_file() if config is None else config
    defaults = cfg.get("service_defaults") if isinstance(cfg, Mapping) else None
    if not isinstance(defaults, Mapping):
        return ""
    entry = defaults.get(service)
    if not isinstance(entry, Mapping):
        wanted = str(service or "").strip().lower()
        entry = next(
            (v for k, v in defaults.items() if isinstance(k, str) and k.strip().lower() == wanted),
            None,
        )
    if not isinstance(entry, Mapping):
        return ""
    return str(entry.get("worker") or "").strip()


def seen_by_worker(
    backend_name: str,
    folder: Path,
    coordinator: JobCoordinator | None = None,
    *,
    allow_cached: bool = False,
    job_id: str | None = None,
) -> str:
    """Map local ``folder`` to the path seen by ``backend_name`` (or built-in downloader)."""
    coord = current_coordinator(coordinator)
    with on_coordinator(coord):
        if coord.is_builtin_backend(backend_name):
            return seen_by("downloader_downloads", folder, coord.settings())
        bound_dl = coord.attempt_downloads(job_id) if job_id else None
        if bound_dl is not None:
            configured = bound_dl
        else:
            cfg = coord.worker_config(backend_name)
            if cfg is None:
                cached_dl = coord.cached_worker_downloads(backend_name) if allow_cached else None
                if cached_dl is None:
                    raise JobFailed(f"Worker {backend_name} is not configured", error_code="WORKER_UNAVAILABLE")
                configured = cached_dl
            else:
                configured = str(cfg.get("downloads") or "").strip()
        root = coord.downloads_dir().resolve()
        target = folder.resolve()
        if not target.is_relative_to(root):
            raise JobFailed(
                f"Output path {folder} is outside the shared downloads folder",
                error_code="INVALID_OUTPUT_PATH",
            )
        if configured:
            base = configured.rstrip("/\\")
            if target == root:
                return base or "/"
            suffix = target.relative_to(root).as_posix()
            return f"{base}/{suffix}"
        return str(folder)


def _local_path_from_worker(
    backend_name: str,
    reported_path: str,
    coordinator: JobCoordinator | None = None,
    *,
    job_id: str | None = None,
) -> Path | None:
    """Translate a worker-reported file or folder path back into local DOWNLOADS space."""
    coord = current_coordinator(coordinator)
    root = coord.downloads_dir().resolve()
    raw = str(reported_path or "").strip().replace("\\", "/")
    if not raw:
        return None
    prefixes: list[str] = []
    if job_id and (bound_dl := coord.attempt_downloads(job_id)):
        if clean_bound := bound_dl.strip().replace("\\", "/").rstrip("/"):
            prefixes.append(clean_bound)
    if backend_name:
        cfg = coord.worker_config(backend_name)
        raw_worker_dl = (
            str(cfg.get("downloads") or "") if cfg is not None else (coord.cached_worker_downloads(backend_name) or "")
        )
        if (worker_dl := raw_worker_dl.strip().replace("\\", "/").rstrip("/")) and worker_dl not in prefixes:
            prefixes.append(worker_dl)
    if coord.is_builtin_backend(backend_name) and (
        dl_root := str(coord.settings().get("downloader_downloads") or "").strip().replace("\\", "/").rstrip("/")
    ):
        prefixes.append(dl_root)
    prefixes.append(str(root).replace("\\", "/").rstrip("/"))
    for prefix in prefixes:
        if raw == prefix:
            return root
        if raw.startswith(prefix + "/"):
            rel = raw.removeprefix(prefix + "/")
            candidate = root / rel
            if ".." in candidate.parts:
                return None
            try:
                resolved = candidate.resolve()
            except (OSError, RuntimeError):
                return None
            if resolved.is_relative_to(root):
                return candidate
    return None


def resolve_worker(
    service: str,
    config: Mapping | None = None,
    *,
    coordinator: JobCoordinator | None = None,
    require_service: bool = True,
) -> tuple[str, SyncEngine]:
    """Return ``(worker_name, engine)`` for ``service``, validating health, drain, and service support."""
    coord = current_coordinator(coordinator)
    worker_name = configured_worker_for_service(service, config, coordinator=coord)
    if not worker_name:
        return "", coord.engine
    cfg = coord.worker_config(worker_name)
    if cfg is None:
        raise JobFailed(f"Worker {worker_name} is not configured", error_code="WORKER_UNAVAILABLE")
    worker_name = str(cfg.get("name") or worker_name)
    if cfg.get("enabled") is False:
        raise JobFailed(f"Worker {worker_name} is disabled", error_code="WORKER_DISABLED")
    eng = coord.resolve_engine(worker_name, worker_cfg=cfg)
    try:
        health = eng.system.health()
    except EngineError as exc:
        raise JobFailed(
            f"Worker {worker_name} is unreachable: {no_credentials(exc)}",
            error_code="WORKER_UNHEALTHY",
        ) from exc
    if health.status != "ok":
        raise JobFailed(
            f"Worker {worker_name} is unhealthy ({health.status})",
            error_code="WORKER_UNHEALTHY",
        )
    if health.draining:
        raise JobFailed(
            f"Worker {worker_name} is draining",
            error_code="WORKER_UNHEALTHY",
        )
    if require_service:
        try:
            catalogue = eng.catalogue.list_services()
        except EngineError as exc:
            raise JobFailed(
                f"Worker {worker_name} service check failed: {no_credentials(exc)}",
                error_code="WORKER_UNHEALTHY",
            ) from exc
        tags = {
            str(item.get("tag") or "").strip().upper()
            for item in (catalogue.services or [])
            if isinstance(item, Mapping)
        }
        if service.strip().upper() not in tags:
            raise JobFailed(
                f"Worker {worker_name} does not expose service {service}",
                error_code="WORKER_CAPABILITY",
            )
    return worker_name, eng


FILE_CODEC = re.compile(r"\.(H\.?264|H\.?265|H\.?266|x264|x265|AVC|HEVC|AV1|VP9)\.", re.IGNORECASE)
CODEC_NAMES = {
    "h264": "H.264",
    "x264": "H.264",
    "avc": "H.264",
    "h265": "H.265",
    "x265": "H.265",
    "hevc": "H.265",
    "h266": "H.266",
    "av1": "AV1",
    "vp9": "VP9",
}


def codec_in(name: str) -> str:
    """The video codec a file name says (Show.S01E01.WEB.H265.DDP5.1-TiNA.mkv: H.265); "" when none."""
    m = FILE_CODEC.search(name)
    return CODEC_NAMES.get(m.group(1).replace(".", "").lower(), "") if m else ""


def with_codec(label: str, codec: str) -> str:
    """A video track's label with its codec (video 1080p SDR H.265); any other track as it is."""
    return f"{label} {codec}" if codec and re.match(r"(Part \d+ · )?video\b", label) else label


def job_cause(job: dict) -> str:
    """Why a job failed, concisely: Downloader's own error (what it printed on stderr),
    else serve's message without its "Worker exited with code 1:" wrapping."""
    stderr = (job.get("worker_stderr") or "")[-20_000:]  # its end: a service may put a whole page in it
    if (m := re.search(r"^Stderr:[ \t]*(.+?)\s*(?:^Worker failed|\Z)", stderr, re.M | re.S)) and m.group(1).strip():
        message = m.group(1).strip()
    else:
        message = job.get("error_message") or job.get("status") or "failed"
    message = re.sub(r"^(?:Worker exited with code \d+:\s*)+", "", message).strip()
    if GENERIC_CAUSE.fullmatch(message):  # says nothing ("Download failed with exit code 1"): the last error it logged
        log = job.get("log")
        text = "\n".join(
            [
                job.get("error_details") or "",
                stderr,
                "\n".join(map(str, log)) if isinstance(log, list) else str(log or ""),
            ]
        )
        if found := ERROR_LINE.findall(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text[-50_000:])):
            message = no_credentials(found[-1].strip())[:500]
    if "Traceback (most recent call last):" in message:
        final_traceback = message.rsplit("Traceback (most recent call last):", 1)[-1]
        final_traceback = re.split(r"^Worker failed with error:", final_traceback, maxsplit=1, flags=re.M)[0]
        match = re.search(r"^[\w.]+:[ \t]*(.*)$", final_traceback, re.M)
        if match:
            reason = "\n".join(filter(None, [match[1].strip(), final_traceback[match.end() :].strip()]))
        else:
            reason = next(
                (line.strip() for line in reversed(final_traceback.splitlines()) if line.strip()),
                "failed",
            )
        message = reason or "failed"
    return no_credentials(message)


GENERIC_CAUSE = re.compile(
    r"(?:Download failed with exit code \d+|failed|error|unknown error)\.?",
    re.IGNORECASE,
)
# a line that names the error: "ProxyError: …", "PermissionError: [Errno 13] Permission denied: '…/titles.json'"
ERROR_LINE = re.compile(r"\b[A-Z]\w*(?:Error|Exception)\b: [^\n]+|Permission denied[^\n]*")


def approval_from_job(job: dict, terminal: bool = False) -> dict | None:
    """The current or legacy core's approval, normalised without logging or retaining it."""
    if terminal:
        return None
    approval = job.get("approval")
    if isinstance(approval, dict) and isinstance(approval.get("message"), str) and approval["message"]:
        return {"message": approval["message"]}
    action = job.get("action_needed")
    if isinstance(action, dict) and action.get("code"):
        lines = [str(action.get("message") or "Approve this device")]
        if action.get("url"):
            lines.append(f"Open: {action['url']}")
        lines.append(f"Code: {action['code']}")
        return {"message": "\n".join(lines)}
    notice = job.get("notice")
    return {"message": str(notice)} if notice else None


def approval_fragments(job: dict, approval: dict | None) -> set[str]:
    """Known secret-bearing approval text to exclude from legacy core output."""
    message = str((approval or {}).get("message") or "")
    fragments = {line.strip() for line in message.splitlines() if len(line.strip()) >= 4}
    fragments.update(re.findall(r"https?://[^\s\"<>]+", message))
    # Only what looks like a code: "enter your code ABCD-1234" must not take "your" with it
    for match in (
        *re.finditer(
            r"\b(?:code(?:\s+is)?|(?:enter|use)(?:\s+the)?(?:\s+code)?)\s*(:?)\s*([A-Za-z0-9-]{4,32})",
            message,
            re.IGNORECASE,
        ),
        *re.finditer(r"\bapprove\s*(:?)\s*([A-Za-z0-9-]{4,32})", message, re.IGNORECASE),
    ):
        labelled, candidate = match.groups()  # "code: abcd" is a code in any case; "code expires" is a sentence
        if labelled or candidate.isupper() or any(character.isdigit() or character == "-" for character in candidate):
            fragments.add(candidate)
    action = job.get("action_needed")
    if isinstance(action, dict):
        fragments.update(str(action[key]) for key in ("message", "url", "code") if action.get(key))
    return fragments


def without_approval(text: str, fragments: set[str]) -> str:
    for fragment in sorted(fragments, key=len, reverse=True):
        text = text.replace(fragment, "[approval removed]")
    return text


LEGACY_OPEN_APPROVAL = re.compile(
    r"\bopen\s+(https?://[^\s\"<>]+)\s+and\s+enter\s+([A-Za-z0-9-]{4,32})",
    re.IGNORECASE,
)
LEGACY_GOTO_APPROVAL = re.compile(
    r"\bgo to:\s*(https?://[^\s\"<>]+)[^\n]*\n[^\n]*(?:enter|use)(?:\s+the)?\s+code\s*:\s*([A-Za-z0-9-]{4,32})",
    re.IGNORECASE,
)
LEGACY_CODE_ONLY_APPROVAL = re.compile(
    r"^\s*(?:enter|use)\s+the\s+code\s+:\s*([A-Za-z0-9-]{4,32})\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def legacy_approval_fragments(text: str) -> set[str]:
    """Codes and URLs from recognizable legacy approval instructions."""
    fragments = set()
    for match in LEGACY_OPEN_APPROVAL.finditer(text):
        fragments.update(match.groups())
    for match in LEGACY_GOTO_APPROVAL.finditer(text):
        fragments.update(match.groups())
    fragments.update(match.group(1) for match in LEGACY_CODE_ONLY_APPROVAL.finditer(text))
    return fragments


def legacy_approval_source_lines(text: str) -> dict[int, set[str]]:
    """Approval values owned by each line of a recognizable instruction."""
    lines: dict[int, set[str]] = {}
    newlines = [index for index, character in enumerate(text) if character == "\n"]
    for pattern in (
        LEGACY_OPEN_APPROVAL,
        LEGACY_GOTO_APPROVAL,
        LEGACY_CODE_ONLY_APPROVAL,
    ):
        for match in pattern.finditer(text):
            first = bisect.bisect_left(newlines, match.start())
            last = bisect.bisect_left(newlines, match.end())
            owned = set(match.groups())
            for line in range(first, last + 1):
                lines.setdefault(line, set()).update(owned)
    return lines


def _redact_approval_lines(path: Path, values: set[str], preserve_sources: bool = False) -> bool:
    """Remove approval lines, optionally keeping recognizable source instructions for a second pass."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return False
    lines = text.splitlines(keepends=True)
    source_lines = legacy_approval_source_lines(text) if preserve_sources else {}
    cleaned = []
    changed = False
    for index, line in enumerate(lines):
        legacy_approval = LEGACY_OPEN_APPROVAL.search(line)
        if owned := source_lines.get(index):
            source_line = line
            placeholders = {}
            for position, fragment in enumerate(sorted(owned, key=len, reverse=True)):
                placeholder = f"\0approval-source-{position}\0"
                source_line = source_line.replace(fragment, placeholder)
                placeholders[placeholder] = fragment
            source_line = without_approval(source_line, values)
            for placeholder, fragment in placeholders.items():
                source_line = source_line.replace(placeholder, fragment)
            changed |= source_line != line
            cleaned.append(source_line)
            continue
        if legacy_approval or any(value in line for value in values):
            if not cleaned or cleaned[-1] != "[approval removed]\n":
                cleaned.append("[approval removed]\n")
            changed = True
        else:
            cleaned.append(line)
    if changed:
        write_atomic(path, "".join(cleaned))
    return changed


def clean_approval_history() -> dict[str, int]:
    """Remove legacy retained approvals while preserving unrelated history."""
    counts = {"cards": 0, "logs": 0, "inbox": 0, "sent": 0}
    known_values: set[str] = set()
    # Read unmigrated/archived inbox JSON directly without creating state.db or triggering migration.
    inbox_files: list[tuple[Path, dict, list[object], int, bool]] = []
    inbox_file_candidates = [
        (INBOX_FILE, True),
        (INBOX_FILE.with_name(f"{INBOX_FILE.name}.migrated"), False),
    ]
    for path, count_removals in inbox_file_candidates:
        if not path.exists():
            continue
        raw_box = read_json(path, {"read_at": None, "items": []})
        if not isinstance(raw_box, dict):
            continue
        kept_items: list[object] = []
        removed = 0
        for item in raw_box.get("items") or []:
            action = item.get("action") if isinstance(item, dict) else None
            if isinstance(action, dict) and action.get("code") and action.get("url") and not action.get("kind"):
                known_values.update(str(action[key]) for key in ("code", "url") if action.get(key))
                removed += 1
            else:
                kept_items.append(item)
        if count_removals:
            counts["inbox"] += removed
        inbox_files.append((path, raw_box, kept_items, removed, False))

    local_log = DATA / "downloader-serve.log"
    log_paths = list(RUNS_DIR.glob("*.log")) if RUNS_DIR.exists() else []
    log_paths.extend((local_log, local_log.with_suffix(".log.1")))
    log_paths = list(dict.fromkeys(log_paths))
    for path in log_paths:
        try:
            known_values.update(legacy_approval_fragments(path.read_text(errors="replace")))
        except OSError:
            continue

    cards = []
    card_paths = list(RUNS_DIR.glob("*.json")) if RUNS_DIR.exists() else []
    migrated_dir = RUNS_DIR / ".migrated-json"
    if migrated_dir.is_dir():
        card_paths.extend(migrated_dir.glob("*.json"))
    for path in card_paths:
        try:
            card = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(card, dict):
            continue
        notice, action = card.get("notice"), card.get("action")
        legacy_job = {"action_needed": action} if isinstance(action, dict) else {}
        legacy_approval = {"message": str(notice)} if notice else approval_from_job(legacy_job)
        values = approval_fragments(legacy_job, legacy_approval)
        known_values.update(values)
        cards.append((path, card, values))

    # Also scrub already-migrated SQLite run cards and inbox items without creating state.db or triggering migration.
    db_cards: list[tuple[str, dict, set[str]]] = []
    db_inbox_kept: list[tuple[int, dict]] = []
    db_inbox_removed_seqs: list[int] = []
    coord = current_coordinator()
    db_root = (
        coord.data_dir()
        if RUNS_DIR.resolve(strict=False) == (coord.data_dir() / "runs").resolve(strict=False)
        else (RUNS_DIR.parent if RUNS_DIR.name == "runs" else RUNS_DIR)
    )
    existing_db_path = db_root / "state.db"
    existing_db: state_db.StateDB | None = None
    if existing_db_path.is_file():
        existing_db = state_db.StateDB.for_path(existing_db_path)
        try:
            with existing_db.read() as conn:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('runs', 'inbox_items')"
                    ).fetchall()
                }
            if "runs" in tables:
                for run_id, card in existing_db.list_all_runs_with_ids():
                    notice, action = card.get("notice"), card.get("action")
                    legacy_job = {"action_needed": action} if isinstance(action, dict) else {}
                    legacy_approval = {"message": str(notice)} if notice else approval_from_job(legacy_job)
                    values = approval_fragments(legacy_job, legacy_approval)
                    known_values.update(values)
                    db_cards.append((run_id, card, values))
            if "inbox_items" in tables:
                _, db_rows = existing_db.list_inbox_rows_with_seq()
                for seq, item in db_rows:
                    action = item.get("action") if isinstance(item, dict) else None
                    if isinstance(action, dict) and action.get("code") and action.get("url") and not action.get("kind"):
                        known_values.update(str(action[key]) for key in ("code", "url") if action.get(key))
                        db_inbox_removed_seqs.append(seq)
                        counts["inbox"] += 1
                    else:
                        db_inbox_kept.append((seq, item))
        except OSError:
            existing_db = None

    updated_inbox_files: list[tuple[Path, dict, list[object], int, bool]] = []
    for path, raw_box, kept_items, removed, _ in inbox_files:
        file_changed = False
        for item in kept_items:
            if not isinstance(item, dict):
                continue
            for key in ("title", "message"):
                if item.get(key):
                    cleaned = without_approval(str(item[key]), known_values)
                    file_changed |= cleaned != item[key]
                    item[key] = cleaned
        updated_inbox_files.append((path, raw_box, kept_items, removed, file_changed))

    db_inbox_dependent_updates: list[tuple[int, dict]] = []
    for seq, item in db_inbox_kept:
        item_changed = False
        for key in ("title", "message"):
            if item.get(key):
                cleaned = without_approval(str(item[key]), known_values)
                item_changed |= cleaned != item[key]
                item[key] = cleaned
        if item_changed:
            db_inbox_dependent_updates.append((seq, item))

    changed_cards: set[str] = set()
    for path, card, own_values in cards:
        retained = "\n".join(str(card.get(key) or "") for key in ("cause", "detail", "told"))
        values = own_values | {value for value in known_values if value in retained}
        if not values:
            continue
        changed = False
        for key in ("cause", "detail", "told"):
            if card.get(key):
                cleaned = without_approval(str(card[key]), values)
                changed |= cleaned != card[key]
                card[key] = cleaned
        if changed:
            write_atomic(path, json.dumps(card))
            changed_cards.add(path.stem)

    if existing_db is not None and db_cards:
        dependent_updates: list[tuple[str, dict]] = []
        for run_id, card, own_values in db_cards:
            retained = "\n".join(str(card.get(key) or "") for key in ("cause", "detail", "told"))
            values = own_values | {value for value in known_values if value in retained}
            if not values:
                continue
            changed = False
            for key in ("cause", "detail", "told"):
                if card.get(key):
                    cleaned = without_approval(str(card[key]), values)
                    changed |= cleaned != card[key]
                    card[key] = cleaned
            if changed:
                dependent_updates.append((run_id, card))
                changed_cards.add(run_id)
        if dependent_updates:
            existing_db.upsert_runs(dependent_updates)

    if SENT_FILE.exists():
        sent = read_json(SENT_FILE, [])

        def retained_approval(item: dict) -> bool:
            title = str(item.get("title") or "")
            legacy_title = re.search(r"\bneeds you:\s*[A-Za-z0-9-]{4,32}\s*$", title, re.IGNORECASE)
            return bool(legacy_title or any(value in title for value in known_values))

        kept = [item for item in sent if not retained_approval(item)]
        counts["sent"] = len(sent) - len(kept)
        if counts["sent"]:
            write_atomic(SENT_FILE, json.dumps(kept))

    for path, raw_box, _kept_items, _removed, file_changed in updated_inbox_files:
        if file_changed:
            write_atomic(path, json.dumps(raw_box))
    if existing_db is not None and db_inbox_dependent_updates:
        existing_db.update_inbox_items_by_seq(db_inbox_dependent_updates)

    changed_logs = set()
    for path in log_paths:
        if _redact_approval_lines(path, known_values, preserve_sources=True):
            changed_logs.add(path)
    for path in log_paths:
        if _redact_approval_lines(path, known_values):
            changed_logs.add(path)
    counts["logs"] = len(changed_logs)
    for path, card, own_values in cards:
        if not own_values or not ("notice" in card or "action" in card):
            continue
        card.pop("notice", None)
        card.pop("action", None)
        write_atomic(path, json.dumps(card))
        changed_cards.add(path.stem)
    if existing_db is not None and db_cards:
        source_updates: list[tuple[str, dict]] = []
        for run_id, card, own_values in db_cards:
            if not own_values or not ("notice" in card or "action" in card):
                continue
            card.pop("notice", None)
            card.pop("action", None)
            source_updates.append((run_id, card))
            changed_cards.add(run_id)
        if source_updates:
            existing_db.upsert_runs(source_updates)
    for path, raw_box, kept_items, removed, _file_changed in updated_inbox_files:
        if removed:
            raw_box["items"] = kept_items
            write_atomic(path, json.dumps(raw_box))
    if existing_db is not None and db_inbox_removed_seqs:
        existing_db.delete_inbox_items_by_seq(db_inbox_removed_seqs)
    counts["cards"] = len(changed_cards)
    return counts


def ask_for_input(run: EpisodeRun, prompt: str | None) -> None:
    """A question the service asks while downloading (an OTP code sent by e-mail, a profile PIN):
    on the run's card and in the bell, with a field to answer; sent once per question."""
    had = run.card.get("prompt")
    if prompt and prompt != (had or {}).get("text"):
        if had:
            close_question(had["id"])  # replaced ("wrong code, try again"): the old question no longer waits
        service = run.card["service"]
        run.card["prompt"] = {
            "id": uuid.uuid4().hex[:12],
            "text": prompt,
            "service": service,
            "run": run.id,
        }
        run.say(f"\r\n\x1b[33m{service} asks: {prompt}\x1b[0m")
        notify(
            (read_file().get("notifications") or {}),
            "warning",
            f"{service} asks you something",
            f"{prompt}\nAnswer in DownStream, for {run.card['series']} {run.card['sxxeyy']}.",
            action={"kind": "input", **run.card["prompt"]},
        )
    elif not prompt and had:
        del run.card["prompt"]
        close_question(had["id"])
        run.say(f"\r\n\x1b[32m{had['service']}: answered, going on\x1b[0m")


slots = COORDINATOR.slots
slot_jobs: dict[str, list[str]] = COORDINATOR.slot_jobs
slot_line: dict[str, list[str]] = COORDINATOR.slot_line
stop_waiting: set[str] = COORDINATOR.stop_waiting
slot_active: dict[str, int] = COORDINATOR.slot_active
lent: dict[str, str] = COORDINATOR.lent
job_order: dict[str, int] = COORDINATOR.job_order


def number_job(job: str, retry: bool = False) -> None:
    """A job's place in the line for download slots, taken when it is picked (sync), not when its first episode is
    ready to download: an episode checks the service first, and a later pick's may be ready sooner (#10). A retry
    goes before the picks waiting."""
    current_coordinator().number_job(job, retry=retry)


def slot_job(run: EpisodeRun | None) -> str:
    """Who holds a download slot: an episode's job (its batch: episodes picked together), else the episode itself."""
    return (run.card.get("batch") if run else None) or (run.id if run else uuid.uuid4().hex)


def stop_waiting_runs(run_ids: list[str]) -> None:
    current_coordinator().stop_waiting_runs(run_ids)


@contextlib.contextmanager
def download_slot(server: str, run: EpisodeRun | None = None, *, coordinator: JobCoordinator | None = None):
    """downloads_at_once: past that many on a server, a download waits for one to end
    (a small NAS kept to one; by mj23au, #10). 0: as many as serve takes, which queues the rest itself.
    A slot is a job's, not an episode's: a job keeps it from one episode to its next until it ends (release_job), so
    picks run whole, in the order they were made: Season 1 picked before Season 2 is done first (#10, by mj23au)."""
    coord = coordinator or (run.coordinator if isinstance(run, EpisodeRun) else current_coordinator())
    job = slot_job(run)
    batch = run.card.get("batch") if run else None

    def _slot_limit() -> int:
        return coord.worker_concurrency_limit(server)

    with coord.download_slot(
        server,
        job=job,
        batch=batch,
        run_id=run.id if run else None,
        kind=run.card.get("kind") if run else None,
        has_job_id=bool(run and run.card.get("job_id")),
        is_episode_run=isinstance(run, EpisodeRun),
        limit_provider=_slot_limit,
        on_wait=(
            (
                lambda limit: run.say(
                    f"\r\n\x1b[90mWaiting: {limit} download{'s' if limit > 1 else ''} at once on this server\x1b[0m"
                )
            )
            if run is not None
            else None
        ),
        cancelled_error=JobFailed,
    ):
        yield


def release_job(job: str | None, keep_place: bool = False) -> None:
    """A job's download slots, back for the next in line: when it ends, or is paused (#10), or lent to a retry."""
    current_coordinator().release_slot(job, keep_place=keep_place)


def run_job(
    payload: dict,
    run: EpisodeRun | None = None,
    poll: float = 0.5,
    job_id: str | None = None,
    *,
    coordinator: JobCoordinator | None = None,
    backend: str | None = None,
) -> list[str]:
    """Hand the download to the embedded Engine (or configured worker) and follow it to the end, drawing its
    progress in the run's log. Returns the files it made. With a job_id: that Job, already on the Engine, followed again."""
    coord = coordinator or (run.coordinator if isinstance(run, EpisodeRun) else current_coordinator())
    backend_name = str(
        backend if backend is not None else ((run.card.get("backend") if isinstance(run, EpisodeRun) else "") or "")
    )
    with on_coordinator(coord), download_slot(backend_name, run):
        try:
            eng = coord.resolve_engine(backend_name, job_id=job_id, allow_cached=bool(job_id))
            if backend_name and not coord.is_builtin_backend(backend_name):
                return follow_job(eng, payload, run, poll, job_id, backend=backend_name)
            return follow_job(eng, payload, run, poll, job_id)
        finally:
            if run:
                run.set_approval(None)
                run.set_authentication(None)


def unconfirmed_still_on(run: EpisodeRun | None) -> str | None:
    """Before a retry: the run's earlier Job that was never confirmed stopped, when it is still queued,
    downloading or completed: followed again rather than a second download into the same folder."""
    pending = (run.card.get("unconfirmed_job") if run else None) or {}
    if not pending.get("job_id"):
        return None
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    backend_name = str(pending.get("backend") or (run.card.get("backend") if run else "") or "")
    try:
        record = coord.resolve_engine(backend_name, job_id=pending["job_id"], allow_cached=True).jobs.get(
            pending["job_id"]
        )
        if stopping_worker(record):
            return pending["job_id"]
        status = record.get("status")
    except EngineError as e:
        if not _is_not_found(e):
            raise
        status = None
    if status in ("queued", "downloading", "completed"):
        return pending["job_id"]
    run.card.pop("unconfirmed_job", None)
    return None


def work_root(coordinator: JobCoordinator | None = None) -> Path | None:
    """Engine's work folder (downstream.yaml's directories: temp) as DownStream sees it."""
    coord = current_coordinator(coordinator)
    settings = coord.settings()
    if settings.get("downloader_temp_dir"):
        return Path(settings["downloader_temp_dir"])
    try:
        return coord.engine.system.paths().temp
    except (EngineError, OSError):
        return None


def task_folders(root: Path | None) -> set[Path]:
    """serve's work folders, one per download running (task_<id>)."""
    try:
        return {p for p in root.iterdir() if p.name.startswith("task_") and p.is_dir()} if root else set()
    except OSError:
        return set()


work_claimed: dict[Path, str] = {}  # a work folder -> the run it is the download of
work_claimed_lock = threading.Lock()


def _release_work_claim(work: Path | None) -> None:
    if work is not None:
        with work_claimed_lock:
            work_claimed.pop(work, None)


def mux_progress(folder: Path) -> dict | None:
    """How far serve's mux is: the .muxed file it writes, against what goes in it, the video (the largest other file:
    a DV one is rebuilt next to its source) with every audio and subtitle track. None before the mux starts."""

    def size(p: Path) -> int:
        try:
            return p.stat().st_size
        except OSError:  # gone meanwhile
            return 0

    try:
        files = [p for p in folder.iterdir() if p.is_file()]
    except OSError:
        return None
    muxed = [p for p in files if ".muxed." in p.name]
    if not muxed:
        return None
    rest = [p for p in files if p not in muxed]
    tracks = [p for p in rest if p.name.startswith(("Audio_", "Subtitle_"))]
    video = max(
        (p for p in rest if p not in tracks and not p.name.startswith("Chapters_")),
        key=size,
        default=None,
    )
    total = sum(map(size, tracks)) + (size(video) if video else 0)
    done = size(max(muxed, key=lambda p: p.name))  # the one being written: the highest number
    return {"done": done, "total": total} if total else None


def check_stop_before_submit(run: EpisodeRun | None) -> None:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    with coord.slots:
        if run and run.id in coord.stop_waiting:
            raise JobFailed("Stopped before it started", "cancelled")


def _clear_ended_attempt(
    run: EpisodeRun | None,
    coordinator: JobCoordinator | None = None,
    *,
    clear_ended: bool = True,
) -> None:
    """Clear a finished or stalled durable attempt in jobs.json and sync run.card before submitting/asking again."""
    if not isinstance(run, EpisodeRun) or not run.ended_attempt:
        return
    coord = current_coordinator(coordinator or run.coordinator)
    batch = run.card.get("batch")
    child = run.durable_child() if batch else None
    ended_id = run.ended_attempt
    if (
        batch
        and child is not None
        and child.attempt_job_id
        and child.attempt_job_id == ended_id
        and (run.attempt_generation is None or child.attempt_generation == run.attempt_generation)
    ):
        coord.job_store().clear_child_attempt(batch, child.id, child.attempt_job_id)
    if run.card.get("job_id") == ended_id:
        run.card.pop("job_id", None)
    coord.unbind_attempt(ended_id)
    if clear_ended:
        run.ended_attempt = None


def submit_job(
    engine: SyncEngine,
    payload: dict,
    run: EpisodeRun | None,
    *,
    backend: str = "",
) -> str:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    backend_name = str(backend or ((run.card.get("backend") if isinstance(run, EpisodeRun) else "") or ""))
    batch = str(run.card.get("batch") or "") if isinstance(run, EpisodeRun) else ""
    child = run.durable_child() if batch and run is not None else None
    store = coord.job_store() if child else None
    if child and child.state in jobs.TERMINAL_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    if isinstance(run, EpisodeRun):
        run.card.pop("job_id", None)
    if isinstance(run, EpisodeRun) and run.direct_output_dir is not None:
        # The slot or a retry may have waited since this folder was first checked.
        run.failure_stage = "output_path"
        jobs.direct_output_path(str(run.direct_output_dir), coord.downloads_dir())
        run.failure_stage = ""
    submission = None
    if store and child and payload.get("output_dir") and payload.get("title_id"):
        submission = jobs.Submission(
            backend_name,
            str(payload["service"]),
            str(payload["title_id"]),
            str(payload["output_dir"]),
            tuple(payload.get("wanted") or ()),
            datetime.now(timezone.utc),
        )
        updated_sub = store.set_child_submission(batch, child.id, submission)
        if isinstance(run, EpisodeRun):
            sub_child = next((c for c in updated_sub.children if c.id == child.id), None)
            if sub_child is not None:
                run.attempt_generation = sub_child.attempt_generation
                run.card["attempt_generation"] = sub_child.attempt_generation
                run.card["backend"] = backend_name
    check_stop_before_submit(run)
    try:
        opts = {k: v for k, v in payload.items() if k not in ("service", "title_id")}
        started = engine.jobs.start(str(payload["service"]), str(payload["title_id"]), options=opts)
        job_id = started.job_id
    except (KeyError, EngineError) as error:
        if (
            store
            and child
            and submission
            and isinstance(error, EngineError)
            and error.code != APIErrorCode.NETWORK_ERROR
            and (error.retry_after or (error.status is not None and 400 <= error.status < 500))
        ):
            store.set_child_submission(batch, child.id, None)
        if isinstance(error, KeyError) and error.args == ("job_id",):
            raise EngineError(APIErrorCode.SERVICE_ERROR, "Engine did not return a download job ID") from error
        raise
    if not isinstance(job_id, str) or not job_id.strip():
        raise EngineError(APIErrorCode.SERVICE_ERROR, "Engine did not return a download job ID")
    job_id = job_id.strip()
    if backend_name and not coord.is_builtin_backend(backend_name):
        worker_cfg = coord.worker_config(backend_name)
        worker_dl = (
            str(worker_cfg.get("downloads") or "").strip()
            if worker_cfg is not None
            else (coord.cached_worker_downloads(backend_name) or "")
        )
        coord.bind_attempt(job_id, backend_name, engine, worker_dl)
    if store and child and run is not None:
        try:
            updated = store.start_child_attempt(batch, child.id, job_id, backend=backend_name)
            updated_child = next((c for c in updated.children if c.id == child.id), None)
            run.attempt_generation = updated_child.attempt_generation if updated_child else child.attempt_generation
            run.card["backend"] = backend_name
            if run.attempt_generation is not None:
                run.card["attempt_generation"] = run.attempt_generation
        except jobs.JobStoreError:
            try:
                engine.jobs.cancel(job_id)
            except EngineError:
                run.card["unconfirmed_job"] = {
                    "backend": backend_name,
                    "job_id": job_id,
                }
                run.save()
            raise
    return job_id


STALL_AFTER = 600
ACTIVE_AUTH_STATES = frozenset({"waiting", "renewing", "repairing", "fallback"})


def download_progress(job: dict) -> tuple:
    """Ignore throughput and ETA changes when no more media has arrived."""
    tracks = tuple((t.get("index"), t.get("label"), t.get("progress")) for t in job.get("track_progress") or [])
    return (
        job.get("current_title"),
        job.get("progress"),
        job.get("completed_tracks"),
        job.get("phase"),
        job.get("segments_done"),
        job.get("bytes_downloaded"),
        tracks,
    )


def waiting_for_download(job: dict) -> bool:
    auth = job.get("authentication")
    return bool(
        job.get("status") != "downloading"
        or str(job.get("phase") or "").lower().startswith(("mux", "decrypt", "merg", "repack"))
        or (job.get("total_tracks") and int(job.get("completed_tracks") or 0) >= int(job["total_tracks"]))
        or (isinstance(auth, dict) and auth.get("state") in ACTIVE_AUTH_STATES)
        or any(job.get(k) for k in ("input_prompt", "notice", "retry_after", "paused"))
    )


def follow_job(
    engine: SyncEngine,
    payload: dict,
    run: EpisodeRun | None,
    poll: float,
    job_id: str | None = None,
    *,
    backend: str = "",
) -> list[str]:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    backend_name = str(backend or ((run.card.get("backend") if isinstance(run, EpisodeRun) else "") or ""))
    is_remote_worker = not coord.is_builtin_backend(backend_name)
    with on_coordinator(coord):
        root = work_root() if (run and not is_remote_worker) else None
    before, work = task_folders(root), None
    asked = payload.get("vcodec") or []  # one codec asked: the video's, until the file says which came
    codec = CODEC_NAMES.get(str(asked[0]).replace(".", "").lower(), str(asked[0])) if len(asked) == 1 else ""
    followed = bool(job_id)  # a job already on serve, followed again: its folder was there before (job_id is set below)
    if job_id:
        trace(f"engine still has job {job_id}: followed again")
        if run:
            run.card.pop("unconfirmed_job", None)  # confirmed: it answers again
            if isinstance(run, EpisodeRun) and run.card.get("batch") and (child := run.durable_child()):
                run.attempt_generation = child.attempt_generation
                if child.attempt_backend and not backend_name:
                    backend_name = child.attempt_backend
                    run.card["backend"] = backend_name
                if run.attempt_generation is not None:
                    run.card["attempt_generation"] = run.attempt_generation
    else:
        check_stop_before_submit(run)
        if backend_name and not coord.is_builtin_backend(backend_name):
            job_id = submit_job(engine, payload, run, backend=backend_name)
        else:
            job_id = submit_job(engine, payload, run)
        trace(f"engine took it as job {job_id}")
    if run:  # what Activity's Stop button cancels; the figures, this job's from now (an ended try's: not cancelled)
        run.card["job_id"], run.card["live"] = job_id, {}
        if not followed:
            run.card.pop("reported_wanted", None)
            run.card.pop("reported_service", None)
        run.save()
    last_status, line = None, ""
    saved_structure = None
    saved_progress = None
    flushed_at = 0.0
    seen: dict[str, float] = {}  # serve lists only the tracks downloading now: keep the others
    timed: dict[str, list] = {}  # each track's [first seen, done]: how long it took
    labels: dict[str, str] = {}  # a track's key (its part and its place, or its label from an older serve): its label
    titles: list[str] = []
    misses, since, hinted, stop_asked, busy_since = (
        0,
        time.monotonic(),
        False,
        False,
        None,
    )
    last_progress, moved_at = None, time.monotonic()
    cancelling_stall = stopping_since = None

    def uncertain_stop(reason="No download progress for ten minutes.") -> None:
        if run:
            run.card["unconfirmed_job"] = {"backend": backend_name, "job_id": job_id}
            run.save()
        _release_work_claim(work)
        raise JobFailed(f"{reason} Could not confirm the worker stopped.", "unconfirmed")

    def finish_stalled() -> None:
        if isinstance(run, EpisodeRun):
            run.ended_attempt = job_id
        _release_work_claim(work)
        raise JobFailed("Download stalled for ten minutes and was stopped", "stalled")

    secret_approval_fragments: set[str] = set()

    def give_up() -> None:
        try:
            engine.jobs.cancel(job_id)  # gone for good: nothing of it may go on behind a retry
        except EngineError as refused:
            if run and not _is_not_found(refused):
                run.card["unconfirmed_job"] = {
                    "backend": backend_name,
                    "job_id": job_id,
                }
                run.save()
        finally:
            _release_work_claim(work)

    while True:
        try:
            job = engine.jobs.get(job_id)
            misses, busy_since = 0, None
        except EngineError as e:
            last_progress = None
            if stopping_since is not None:
                uncertain_stop("Cancellation is pending.")
            if cancelling_stall is not None:
                uncertain_stop()
            if e.retry_after:
                busy_since = time.monotonic() if busy_since is None else busy_since
                if time.monotonic() - busy_since >= BUSY_GIVE_UP:
                    give_up()
                    raise JobFailed(
                        f"engine stayed busy for {BUSY_GIVE_UP // 3600} hours: its limit of "
                        "requests is still reached, the download is given up",
                        cause=f"engine stayed busy for {BUSY_GIVE_UP // 3600} hours: its limit of "
                        "requests is still reached, the download is given up",
                    ) from e
                time.sleep(min(e.retry_after, 120))
                continue
            misses += 1
            if misses >= POLL_MISSES or not (e.retryable or TRANSIENT.search(str(e)) or e.status == 500):
                give_up()
                raise
            time.sleep(max(poll, 5))
            continue
        status = job.get("status")
        if cancelling_stall is None and stopping_worker(job):
            if stopping_since is None:
                stopping_since = time.monotonic()
            if time.monotonic() - stopping_since >= 120:
                uncertain_stop("Cancellation is pending.")
            time.sleep(poll)
            continue
        if run and not stop_asked and status not in TERMINAL and run.id in coord.stop_waiting:
            try:
                engine.jobs.cancel(job_id)
                stop_asked = True
            except EngineError as e:
                trace(f"cancelling job {job_id}: {no_credentials(e)}")
        if run and "authentication" in job:
            run.set_authentication(job.get("authentication"))
        snapshot_approval = approval_from_job(job)
        active_approval = None if status in TERMINAL else snapshot_approval
        secret_approval_fragments.update(approval_fragments(job, snapshot_approval))
        if cancelling_stall is not None:
            # The manager marks cancellation immediately but stamps completed_time only after reaping the worker.
            if status == "cancelled" and job.get("completed_time"):
                if run and run.id in coord.stop_waiting:
                    break
                finish_stalled()
            if status == "cancelled" and "completed_time" not in job:
                uncertain_stop()
            if status not in ("completed", "failed"):
                if time.monotonic() - cancelling_stall >= 120:
                    uncertain_stop()
                time.sleep(poll)
                continue
        held = coord.pause_all_active or (run and run.card.get("batch") in coord.paused_jobs)
        progress_key = download_progress(job)
        if stop_asked or active_approval or held or waiting_for_download(job):
            last_progress = None
        elif last_progress != progress_key:
            last_progress, moved_at = progress_key, time.monotonic()
        elif time.monotonic() - moved_at >= STALL_AFTER:
            try:
                outcome = engine.jobs.cancel(job_id)
            except EngineError as e:
                if _is_not_found(e):
                    if run and run.id in coord.stop_waiting:
                        break
                    finish_stalled()
                uncertain_stop()
            if outcome.action == "removed":
                if run and run.id in coord.stop_waiting:
                    break
                finish_stalled()
            if outcome.action != "cancelled":
                uncertain_stop()
            cancelling_stall = time.monotonic()
            time.sleep(poll)
            continue
        if run and status == "downloading":
            done = job.get("total_tracks") and int(job.get("completed_tracks") or 0) >= int(
                job.get("total_tracks") or 0
            )
            if done and "tracks_in" not in run.card:  # every track in: decrypting, then the mux, from now
                run.card["tracks_in"] = datetime.now(timezone.utc).isoformat()
            if str(job.get("phase") or "").startswith("mux"):
                run.card.setdefault("mux_from", datetime.now(timezone.utc).isoformat())
                if (
                    root and work is None
                ):  # the folder that appeared with this download (or the one muxing, followed again)
                    candidates = task_folders(root) - (set() if followed else before)
                    with work_claimed_lock:
                        new = [f for f in candidates if f not in work_claimed]
                        if followed:
                            new = [f for f in new if mux_progress(f)]
                        if len(new) == 1:
                            work = new[0]
                            work_claimed[work] = run.id
                if work is not None and (now := mux_progress(work)):
                    # at its very end serve deletes the tracks before it moves the file: what goes in never shrinks
                    now["total"] = max(now["total"], (run.card.get("mux") or {}).get("total") or 0)
                    run.card["mux"] = now
        if job.get("track_progress"):  # serve says something: it moves
            since = time.monotonic()
        if run and not hinted and status not in ("queued", *TERMINAL) and time.monotonic() - since > SIGN_IN_HINT:
            # nothing new from serve, no track, for 2 minutes: the service may wait for a sign-in
            hinted = True
            run.say(
                f"\r\n\x1b[33mNothing downloads yet: {run.card.get('service') or 'the service'} may be waiting for you "
                f"to sign in. Look at Downloader's log.\x1b[0m"
            )
        if run:
            title = job.get("current_title") or ""
            if title and title not in titles:
                titles.append(title)
            active = {f"{title}|{t.get('index', t.get('label'))}": t for t in job.get("track_progress") or []}
            labels.update({k: str(t.get("label")) for k, t in active.items()})  # two tracks named alike stay two
            now = {k: float(t.get("progress") or 0) for k, t in active.items()}
            for key in seen:  # started before, not downloading now: done
                if key not in now and seen[key] < 100:
                    seen[key] = 100.0
            seen.update({k: max(v, seen.get(k, 0)) for k, v in now.items()})
            if status in TERMINAL and status == "completed":
                seen.update({k: 100.0 for k in seen})
            for key, value in seen.items():
                clock = timed.setdefault(key, [time.monotonic(), None])
                if value >= 100 and clock[1] is None:
                    clock[1] = time.monotonic()
            part = lambda key: (
                f"Part {titles.index(key.split('|')[0]) + 1} · "
                if len(titles) > 1 and key.split("|")[0] in titles
                else ""
            )
            run.card["tracks"] = [
                {
                    "label": part(k) + with_codec(labels[k], codec),
                    "progress": round(v, 1),
                    **({"took": round(timed[k][1] - timed[k][0])} if timed[k][1] is not None else {}),
                }
                for k, v in seen.items()
            ]
            run.card["live"] = {
                k: job.get(k)
                for k in (
                    "status",
                    "progress",
                    "speed",
                    "completed_tracks",
                    "total_tracks",
                    "phase",
                )
            }
            if status == "downloading" and run.card["step"] == "queued":
                if (
                    (batch := run.card.get("batch"))
                    and isinstance(run, EpisodeRun)
                    and (child := run.durable_child())
                    and child.state != "downloading"
                ):
                    coord.job_store().mark_child_downloading(batch, child.id)
                run.card["step"] = "downloading"
            run.set_approval(active_approval)
            ask_for_input(run, job.get("input_prompt") if status not in TERMINAL else None)
            # Only the two progress fields may lag on disk. Approvals stay memory-only.
            structure = (
                {k: v for k, v in run.card.items() if k not in ("live", "tracks")},
                status,
                job.get("phase"),
                active_approval,
            )
            figures = (run.card["live"], run.card["tracks"])
            if structure != saved_structure or (figures != saved_progress and time.monotonic() - flushed_at >= 5):
                run.save()
                saved_structure = copy.deepcopy(structure)
                saved_progress = figures
                flushed_at = time.monotonic()
            elif isinstance(run, EpisodeRun):
                run.publish_progress()
        if DEBUG and run and status != last_status:
            snapshot = json.dumps(
                {
                    k: v
                    for k, v in job.items()
                    if k
                    not in (
                        "log",
                        "track_progress",
                        "parameters",
                        "approval",
                        "action_needed",
                        "notice",
                        "authentication",
                    )
                }
            )
            trace(
                "job: " + no_credentials(without_approval(snapshot, secret_approval_fragments))[:1500],
                debug=True,
            )
        if status != last_status and run:
            run.raw(
                f"\r\x1b[2K\x1b[36m{status}\x1b[0m {job.get('current_title') or job.get('title') or ''}\r\n".encode()
            )
            last_status = status
        if status in TERMINAL:
            break
        if run and status == "downloading":
            progress = float(job.get("progress") or 0)
            tracks = f"{job.get('completed_tracks', 0)}/{job.get('total_tracks', 0)} tracks"
            new = f"  \x1b[32m{'█' * int(progress / 5):<20}\x1b[0m {progress:5.1f}%  {tracks}  {job.get('speed') or ''}  {job.get('phase') or ''}"
            if new != line:
                run.raw(f"\r\x1b[2K{new[:118]}".encode())  # within the terminal's 110 columns: redrawn, not wrapped
                line = new
        time.sleep(poll)
    _release_work_claim(work)
    if run:
        _record_reported_job(run, job)
    if status != "completed":
        if isinstance(run, EpisodeRun):
            run.ended_attempt = job_id
        safe_job = {
            **job,
            **{
                key: without_approval(str(job.get(key) or ""), secret_approval_fragments)
                for key in ("error_message", "error_details", "worker_stderr")
            },
        }
        detail = safe_job.get("error_details") or ""
        stderr = "\n".join((safe_job.get("worker_stderr") or "").strip().splitlines()[-15:])
        raise JobFailed(
            "\n".join(filter(None, [safe_job.get("error_message") or status, detail, stderr])),
            status,
            job_cause(safe_job),
            str(job.get("error_code") or ""),
        )
    if isinstance(run, EpisodeRun):
        run.ended_attempt = job_id
    files = job.get("output_files") or []
    skipped_files = [str(p) for p in (job.get("skipped_files") or []) if isinstance(p, str) and p]
    already_present = _valid_already_present(job.get("already_present"))
    skipped_titles = [entry for entry in (job.get("skipped_titles") or []) if isinstance(entry, dict) and entry]
    params = job.get("parameters")
    if run:
        if skipped_files:
            run.card["skipped_files"] = skipped_files
        else:
            run.card.pop("skipped_files", None)
        if already_present:
            run.card["already_present"] = already_present
        else:
            run.card.pop("already_present", None)
        if skipped_titles:
            run.card["skipped_titles"] = skipped_titles
        else:
            run.card.pop("skipped_titles", None)
        if isinstance(params, dict) and params.get("no_mux"):
            run.card["effective_no_mux"] = True
        else:
            run.card.pop("effective_no_mux", None)
        if isinstance(params, dict) and isinstance(params.get("output_dir"), str) and params["output_dir"]:
            run.card["reported_output_dir"] = params["output_dir"]
    if run and (made := codec_in(" ".join(Path(f).name for f in files))):  # the codec it came in, over the one asked
        run.card["tracks"] = [
            {
                **t,
                "label": with_codec(re.sub(r" (H\.26[456]|AV1|VP9|VC-1|MPEG-2)$", "", t["label"]), made),
            }
            for t in run.card.get("tracks") or []
        ]
    trace(
        f"Downloader made {len(files)} file{'s' if len(files) != 1 else ''}: " + ", ".join(Path(f).name for f in files)
    )
    if skipped_files:
        trace(
            f"Downloader skipped {len(skipped_files)} existing file{'s' if len(skipped_files) != 1 else ''}: "
            + ", ".join(Path(f).name for f in skipped_files)
        )
    if already_present:
        trace(
            f"Downloader skipped {len(already_present)} title{'s' if len(already_present) != 1 else ''} "
            "already in completion archive"
        )
    return files


# Worth another try in a moment: the network or the service stumbled, nothing is wrong with the request.
TRANSIENT = re.compile(
    r"timed? ?out|timeout|connection (reset|refused|aborted|error)|remote end closed|temporarily|"
    r"NETWORK_ERROR|SERVICE_UNAVAILABLE|SERVER_DRAINING|\b424\b|"
    r"max retries|\b50[234]\b|service unavailable|bad gateway|name resolution|network is unreachable",
    re.IGNORECASE,
)
RETRY_AFTER = (30, 120)  # seconds before each retry
# The proxy refused or unreachable: a provider's region (nordvpn:fr) gives another server at each try
PROXY_DOWN = re.compile(
    r"INVALID_PROXY|proxy check failed|ProxyError|unable to connect to proxy|407 proxy authentication",
    re.IGNORECASE,
)
PROXY_RETRIES = 3  # tries again at once, each on the server the provider gives then; past them, its job pauses
SERVE_RETRY_AFTER = (
    60,
    180,
    600,
)  # serve itself too slow to answer (its disks saturated): longer, once more (#10)
UNREACHABLE = "downloader serve is unreachable"  # Downloader.call's words when it can't reach serve, not an answer
SIGN_IN_HINT = 120  # seconds with no track before a download says the service may wait for a sign-in
POLL_MISSES = 12  # job statuses missed in a row (5 s apart at least) before the job counts as lost
BUSY_GIVE_UP = 2 * 3600  # seconds of nothing but "busy" (429) from serve before a download is given up
# The service turned Downloader away: cookies or credentials out of date, most of the time.
LOGIN = re.compile(
    r"\b40[13]\b|unauthori[sz]ed|forbidden|not logged|\blog ?in(?![a-z])|\bsign ?in(?![a-z])|cookie|expired|session|"
    r"invalid token|access token|credential|authenticat",
    re.IGNORECASE,
)
# the files themselves refused (the login went through): the downloads leave from a country the service blocks
FILES_REFUSED = re.compile(r"download worker failed.*\b40[13]\b", re.IGNORECASE | re.DOTALL)


def login_failure(cause: str) -> bool:
    """A service-login failure, ignoring HTTP context added to an otherwise specific server reason."""
    reason = re.sub(r"^[^:\n]+: HTTP 40[13]:\s*", "", cause, flags=re.IGNORECASE)
    return bool(LOGIN.search(reason))


# Subtitles asked for (--s-lang) that the episode lacks: Downloader stops ("fr not found in tracks", "… in subtitle
# tracks" in some builds, or "There's no ['fr'] Subtitle Track" when it has none at all) unless --best-available, which
# relaxes the quality too. Audio and video say "audio tracks" / "video tracks": never taken for subtitles.
SUBS_MISSING = re.compile(
    r"([\w ,'\[\]-]+?) not found in (?:subtitle )?tracks|There's no .{0,80}? Subtitle Track",
    re.IGNORECASE,
)


def base_lang(code) -> str:
    return str(code).strip(" '[]").lower().split("-")[0]


def subs_dropped(request: dict, missing: set[str] | None) -> dict | None:
    """The request without the subtitle languages the episode lacks (every one when `missing` is None): a file with
    the subtitles it has, or none, rather than no file. None when there is nothing to drop, or subtitles are
    required (--require-subs: the episode waits for them). With none left and forced subtitles asked for
    (--forced-s-lang), --best-available instead: --no-subs would drop those too, Downloader keeps them."""
    asked = [str(x) for x in request.get("s_lang") or []]
    if not asked or request.get("require_subs") or request.get("no_subs"):
        return None
    keep = [] if missing is None else [x for x in asked if x.startswith("-") or base_lang(x) not in missing]
    if keep == asked:
        return None
    out = {k: v for k, v in request.items() if k != "s_lang"}
    if any(not x.startswith("-") for x in keep):
        out["s_lang"] = keep
    elif request.get("forced_s_lang"):
        return {
            **request,
            "best_available": True,
        }  # ponytail: relaxes the quality too, the price of keeping them
    else:
        out["no_subs"] = True
    return out


def subs_what(fixed: dict) -> str:
    """What a download goes on with once subs_dropped changed it, for the log."""
    if fixed.get("no_subs"):
        return "without subtitles"
    if fixed.get("best_available"):
        return "with the forced subtitles only"
    return f"with subtitles in {', '.join(fixed['s_lang'])}"


class PendingSubmissionUnreachable(Exception):
    def __init__(self, batch: str) -> None:
        super().__init__(batch)
        self.batch = batch


class ResubmitAdoptedAttempt(Exception):
    pass


def reconcile_unconfirmed_pause(run: EpisodeRun, batch: str) -> str | None:
    coord = run.coordinator
    store = coord.job_store()
    unconfirmed = run.card.get("unconfirmed_job") or {}
    child = run.durable_child()
    if child is None or child.state not in jobs.ACTIVE_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    attempt_id = str(unconfirmed.get("job_id") or "")
    backend_name = str(unconfirmed.get("backend") or child.attempt_backend or "")
    if attempt_id and child.attempt_job_id is None:
        updated = store.start_child_attempt(batch, child.id, attempt_id, backend=backend_name)
        child = next(item for item in updated.children if item.id == child.id)
        run.attempt_generation = child.attempt_generation
    with on_coordinator(coord):
        pause_job(batch, True)
    run.save()
    if not await_job_resume(run, batch):
        raise JobFailed("Stopped before it started", "cancelled")
    child = run.durable_child()
    if child is None or child.state not in jobs.ACTIVE_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    observed = wait_for_attempt(run, batch, child, backend_name)
    if observed is None:
        raise JobFailed("Stopped before it started", "cancelled")
    updated = store.reconcile_child_attempt(batch, child.id, child.attempt_job_id, observed)
    current_child = next(item for item in updated.children if item.id == child.id)
    run.attempt_generation = current_child.attempt_generation
    run.card.pop("unconfirmed_job", None)
    if not current_child.attempt_job_id:
        run.card.pop("job_id", None)
        run.ended_attempt = None
    run.save()
    if current_child.state == "failed":
        if current_child.failure_scope == "shared" and updated.state in jobs.ACTIVE_JOB_STATES:
            with on_coordinator(coord):
                pause_job(batch, True)
        raise JobFailed(
            "Download interrupted" if current_child.interruption_count else "Download failed",
            error_code="AUTH_FAILED"
            if current_child.failure and current_child.failure.code == "provider_access"
            else "",
        )
    if current_child.state in jobs.TERMINAL_CHILD_STATES:
        raise JobFailed("Stopped before it started", "cancelled")
    return current_child.attempt_job_id


def _record_reported_job(run: object, job: Mapping[str, object]) -> None:
    """Record the downloader job's service and wanted selector on ``run.card``."""
    card = getattr(run, "card", None)
    if not isinstance(card, dict):
        return
    if reported_wanted := list(_extract_job_wanted(job)):
        card["reported_wanted"] = reported_wanted
    else:
        card.pop("reported_wanted", None)
    reported_service = job.get("service")
    if isinstance(reported_service, str) and reported_service:
        card["reported_service"] = reported_service
    else:
        card.pop("reported_service", None)


def _resumed_output_target(show: dict, service_sxxeyy: str, card: Mapping[str, object]) -> tuple[dict, str, str]:
    """Return ``(show, selector, service)`` recorded for a resumed attempt, or fall back to primary."""
    reported_wanted = card.get("reported_wanted")
    resumed_selector = (
        reported_wanted[0]
        if isinstance(reported_wanted, list) and reported_wanted and isinstance(reported_wanted[0], str)
        else service_sxxeyy
    )
    reported_service = card.get("reported_service")
    if (
        isinstance(reported_service, str)
        and reported_service
        and reported_service != show.get("service")
        and (alt := fallback_show(show))
        and alt.get("service") == reported_service
    ):
        resumed_show = alt
    else:
        resumed_show = show
    resumed_service = (
        reported_service if isinstance(reported_service, str) and reported_service else resumed_show["service"]
    )
    return resumed_show, resumed_selector, resumed_service


def run_job_retrying(
    payload: dict,
    run: EpisodeRun | None = None,
    sleep=time.sleep,
    *,
    job_id: str | None = None,
    backend: str | None = None,
) -> list[str]:
    """run_job, tried again after 30 s then 2 min when it failed on the network or a service
    hiccup (a timeout, a 502...), after 1, 3 then 10 min when serve itself did not answer; at once, without them,
    when subtitles asked for are missing. Other failures
    (not found, login, a language missing) end it."""
    # the slot held from try to try: a download serve never confirmed stopped may still run there (#118)
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    while True:
        slot_backend = str(backend if backend is not None else ((run.card.get("backend") if run else "") or ""))
        if isinstance(run, EpisodeRun) and not slot_backend and (child := run.durable_child()):
            slot_backend = child.attempt_backend or (child.submission.backend if child.submission else "")
        try:
            with on_coordinator(coord), download_slot(slot_backend, run) if run else contextlib.nullcontext():
                if slot_backend and not coord.is_builtin_backend(slot_backend):
                    return retrying(payload, run, sleep, job_id=job_id, backend=slot_backend)
                return retrying(payload, run, sleep, job_id=job_id)
        except PendingSubmissionUnreachable as error:
            if run is None:
                raise
            with on_coordinator(coord):
                pause_job(error.batch, True)
            run.save()
            if not await_job_resume(run, error.batch):
                raise JobFailed("Stopped before it started", "cancelled") from None
        except (JobFailed, EngineError) as error:
            batch = str(run.card.get("batch") or "") if isinstance(run, EpisodeRun) else ""
            child = run.durable_child() if batch and isinstance(run, EpisodeRun) else None
            if (
                not isinstance(run, EpisodeRun)
                or not batch
                or getattr(error, "status", "failed") == "cancelled"
                or not run.card.get("unconfirmed_job")
                or child is None
                or child.state not in jobs.ACTIVE_CHILD_STATES
            ):
                raise
            job_id = reconcile_unconfirmed_pause(run, batch)
            if job_id is None and not payload:
                raise ResubmitAdoptedAttempt from None


def retrying(
    payload: dict,
    run: EpisodeRun | None,
    sleep,
    *,
    job_id: str | None = None,
    backend: str | None = None,
) -> list[str]:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    subs_tried, tries, proxy_tries = False, 0, 0
    observing = job_id is not None
    while True:
        try:
            active_backend = str(backend if backend is not None else ((run.card.get("backend") if run else "") or ""))
            job_id = job_id or unconfirmed_still_on(run)
            if job_id and run and isinstance(run.card.get("unconfirmed_job"), dict):
                active_backend = str(run.card["unconfirmed_job"].get("backend") or active_backend)
            if isinstance(run, EpisodeRun) and (batch := run.card.get("batch")) and (child := run.durable_child()):
                if child.attempt_job_id and child.attempt_job_id == run.ended_attempt:
                    _clear_ended_attempt(run, coord)
                elif child.attempt_job_id:
                    job_id = child.attempt_job_id
                    active_backend = child.attempt_backend or active_backend
                elif child.submission:
                    job_id = reconcile_pending_submission(run, batch, child, child.submission)
                    active_backend = child.submission.backend or active_backend
            use_backend_kw = bool(active_backend and not coord.is_builtin_backend(active_backend))
            if job_id:
                return (
                    run_job(payload, run, job_id=job_id, backend=active_backend)
                    if use_backend_kw
                    else run_job(payload, run, job_id=job_id)
                )
            return run_job(payload, run, backend=active_backend) if use_backend_kw else run_job(payload, run)
        except (JobFailed, EngineError) as e:
            cause = getattr(e, "cause", str(e))
            if observing or (
                isinstance(run, EpisodeRun) and (child := run.durable_child()) and child.interruption_count
            ):
                raise
            job_id = None
            if NOT_LISTED.search(
                cause
            ):  # serve after 6.0.0 refuses an episode not out yet: nothing came, not a failure
                if isinstance(run, EpisodeRun) and run.card.get("childId"):
                    raise
                return []
            waits = SERVE_RETRY_AFTER if UNREACHABLE in cause else RETRY_AFTER
            wait = waits[tries] if tries < len(waits) else None
            if not subs_tried and (m := SUBS_MISSING.search(f"{cause}\n{e}"[-4000:])):  # its one line, else all it said
                missing = (
                    {base_lang(x) for x in re.split(r"[,\s]+", m.group(1)) if x.strip(" '[]")} if m.group(1) else None
                )
                if fixed := subs_dropped(payload, missing):
                    subs_tried, payload = True, fixed
                    what = subs_what(fixed)
                    trace(f"subtitles asked for are missing ({cause[:120]}): downloading again {what}")
                    if run:
                        run.say(f"\r\n\x1b[33mSubtitles asked for are missing: downloading again {what}\x1b[0m")
                    continue
            if getattr(e, "status", "failed") != "cancelled" and PROXY_DOWN.search(cause):
                if proxy_tries >= PROXY_RETRIES:
                    e.proxy_down = True  # its job pauses: the next episodes would meet the same proxy
                    raise
                proxy_tries += 1
                if run:
                    run.say(
                        f"\r\n\x1b[33mThe proxy failed ({cause[:120]}): trying again ({proxy_tries}/{PROXY_RETRIES})\x1b[0m"
                    )
                    run.card["attempts"] = run.card.get("attempts", 1) + 1
                sleep(5)
                continue
            transient_engine_error = isinstance(e, EngineError) and (
                e.retryable
                or e.code
                in (
                    APIErrorCode.NETWORK_ERROR,
                    APIErrorCode.SERVICE_UNAVAILABLE,
                    APIErrorCode.SERVER_DRAINING,
                )
                or e.http_status in (424, 502, 503, 504)
            )
            if (
                wait is None
                or getattr(e, "status", "failed") == "cancelled"
                or not (transient_engine_error or getattr(e, "status", "") == "stalled" or TRANSIENT.search(cause))
            ):
                raise
            if run:
                run.say(f"\r\n\x1b[33mTemporary failure ({cause[:120]}): trying again in {wait} s\x1b[0m")
                run.card["attempts"] = run.card.get("attempts", 1) + 1
            tries += 1
            sleep(wait)


PART = re.compile(r"\.Part\.(\d+)", re.IGNORECASE)
VIDEO = (".mkv", ".mp4")
MKV_READ_TIMEOUT = 120  # mkvmerge -J and mkvpropedit read or edit a header only: longer is a stalled share
MKV_WRITE_TIMEOUT = 3600  # a join or an audio merge copies the whole episode


def mkv_run(cmd: list[str], timeout: int, **kwargs) -> subprocess.CompletedProcess:
    """mkvmerge or mkvpropedit with a time limit: one stuck on a stalled share fails its step, instead of holding
    the sync (and every later one, told "already running") for good."""
    try:
        return subprocess.run(cmd, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"{cmd[0]} did not finish within {human_time(timeout)}: is the downloads folder reachable?"
        ) from None


# a file that is gone, or a link where a folder was: nothing to delete, and nothing deleted through it
REFUSED = {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}
# folder handles that refuse a link (not on Windows): no gap between looking at a folder and deleting in it
NO_FOLLOW_FDS = hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and {os.open, os.unlink} <= os.supports_dir_fd


def unlink_inside(folder: Path, files: list[Path]) -> list[Path]:
    """Delete these files under folder, never through a link: another writer of the shared downloads folder may swap
    the folder, or one inside it, for a link at any moment, so each step is opened refusing one (no check, then use).
    A link among the files is removed itself, never what it points to. Returns the files left for another reason
    (no file handle free, no permission), for the caller to say."""
    if not NO_FOLLOW_FDS:
        return unlink_checked(folder, files)
    nofollow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root = os.open(folder, nofollow)
    except OSError as e:
        return [] if e.errno in REFUSED else list(files)
    left = []
    try:
        for f in files:
            try:
                *dirs, name = f.relative_to(folder).parts
            except ValueError:
                continue
            fd = None
            try:
                fd = os.dup(root)
                for part in dirs:
                    inner = os.open(part, nofollow, dir_fd=fd)
                    os.close(fd)
                    fd = inner
                os.unlink(name, dir_fd=fd)
            except OSError as e:
                if e.errno not in REFUSED:
                    left.append(f)
            finally:
                if fd is not None:
                    os.close(fd)
    finally:
        os.close(root)
    return left


def unlink_checked(folder: Path, files: list[Path]) -> list[Path]:
    """unlink_inside where there are no folder handles (Windows): looked at, then deleted. A link there needs an
    administrator or developer mode, so the gap between the two is all that is left."""
    if folder.is_symlink():
        return []
    real, left = folder.resolve(), []
    for f in files:
        try:  # a link itself is removed, never resolved (one to itself raises before Python 3.13)
            if f.is_symlink() or f.resolve().is_relative_to(real):
                f.unlink(missing_ok=True)
        except OSError as e:
            if e.errno not in REFUSED:
                left.append(f)
    return left


def videos_in(folder: Path) -> list[Path]:
    return [f for f in folder.rglob("*") if f.suffix.lower() in VIDEO]


# In a file name, Downloader writes a part .Part.N: a bare number after the episode is its resolution
# (S17E03.1080p) or the start of its title (S02E01.1000.Days), never a part.
SXXEYY = re.compile(r"S\d{2,}E\d{2,}(?:-E\d{2,})*(?:\.Part\.\d+)?", re.IGNORECASE)
# In an MKV title (Show S29E05.1 All Stars), it writes a part .N, and spaces around the rest.
TITLE_SXXEYY = re.compile(r"S\d{2,}E\d{2,}(?:-E\d{2,})*(?:\.\d+)?", re.IGNORECASE)


def parse_time(value: str) -> datetime:
    at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)  # a date written by hand, without a zone: UTC


def wanted_automatically(
    show: dict,
    ep: dict,
    now: datetime,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> bool:
    """New episodes only: aired since the series got its service, not too long ago, and
    past the series' release time when it has one (the service publishes it then, not at airing)."""
    if show.get("managed") is False:
        return False
    since, aired = show.get("since"), ep.get("airDateUtc")
    if not since or not aired:
        return False  # no start date: nothing is safe to take without being asked
    slot_kw: dict = {}
    if inst is not None:
        slot_kw["inst"] = inst
    if coordinator is not None:
        slot_kw["coordinator"] = coordinator
    slot = release_slot(show, ep, **slot_kw)
    if slot and now < slot:
        return False
    aired = parse_time(aired)
    if not slot and aired > now:  # not aired yet, and no release before: Sonarr's wanted list alone kept these out
        return False
    try:
        started = parse_time(str(since))
    except ValueError:  # a start date nobody can read: as none, so one series never stops the others
        return False
    return aired >= started and now - aired <= timedelta(days=current_coordinator(coordinator).auto_days())


BROADCAST_DAYS_MAX = 3 * 366  # how far a series' own schedule is followed: its episodes then go undated


def broadcast_slots(show: dict, episodes: list[dict]) -> dict[int, tuple[date, int, datetime]]:
    """Each scheduled episode's originating broadcast evening, zero-based rank on that evening, and local air time."""
    plan = show.get("broadcast") or {}
    if not plan.get("start") or not plan.get("time"):
        return {}
    first = re.fullmatch(r"S(\d+)E(\d+)", str(plan.get("from") or "S01E01").upper())
    start = tuple(map(int, first.groups())) if first else (1, 1)
    dated = sorted(
        (e for e in episodes if e.get("seasonNumber", 0) > 0 and (e["seasonNumber"], e["episodeNumber"]) >= start),
        key=lambda e: (e["seasonNumber"], e["episodeNumber"]),
    )
    hour, minute = map(int, str(plan["time"]).split(":"))
    evenings, days = (
        {str(k): v for k, v in (plan.get("evenings") or {}).items()},
        set(plan.get("days") or []),
    )  # a date typed unquoted: a date key
    first_day = day = datetime.fromisoformat(str(plan["start"])).date()
    gap = int(plan.get("gap") or 0)
    out: dict[int, tuple[date, int, datetime]] = {}
    local_tz = current_coordinator().local_timezone()
    for _ in range(BROADCAST_DAYS_MAX):
        if not dated:
            break
        regular = (
            plan.get("every") == "daily" or day.weekday() in days or day == first_day
        )  # its first evening, whatever the day
        count = int(evenings.get(day.isoformat(), plan.get("per_evening") or 1 if regular else 0))
        at = datetime.combine(day, datetime.min.time(), local_tz).replace(hour=hour, minute=minute)
        for rank, ep in enumerate(dated[:count]):  # one after the other with a gap, else all at its time
            out[ep["id"]] = (day, rank, at + timedelta(minutes=gap * rank))
        dated = dated[count:]
        day += timedelta(days=1)
    return out


def broadcast_dates(show: dict, episodes: list[dict]) -> dict[int, datetime]:
    """When each episode airs by the series' own schedule (Cat's Eyes: from S01E01 on Tuesday 30 September at
    20:39, weekly, one an evening but two on 7 October): episode id -> local time. The episodes before its
    first one keep Sonarr's dates; the schedule goes on for every one after, whatever Sonarr says."""
    return {eid: at for eid, (_, _, at) in broadcast_slots(show, episodes).items()}


_broadcast_episodes: dict[tuple, tuple[float, list]] = (
    COORDINATOR.broadcast_episodes_cache
)  # (Sonarr, series id): (fetched, its episodes)
BROADCAST_KEEP = 300  # seconds: the release watch asks every 30 s, the Schedule per chunk


def broadcast_plans(
    config: dict,
    fresh: bool = False,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[tuple[dict, list[dict], dict[int, datetime]]]:
    """Each series with its own schedule: Sonarr's series, its episodes, and the dates the schedule gives them.
    The episodes are kept 5 minutes; fresh (the sync, which goes by their files) asks Sonarr again."""
    shows = {tvdb: s for tvdb, s in (config.get("series") or {}).items() if sources.managed(s) and s.get("broadcast")}
    if not shows:
        return []
    with on_coordinator(coordinator) as coord:
        plans = []
        target = sonarr_target(inst, coordinator=coord)
        resolver = (lambda: sonarr_target(coordinator=coord)) if inst is None else None
        se_kw: dict = {"inst": inst} if inst is not None else {}
        for tvdb, serie in _sonarr_client(coord).series_by_tvdb(target, set(shows), target_resolver=resolver).items():
            if tvdb in shows:
                episodes = series_episodes(serie["id"], fresh, **se_kw)
                plans.append((serie, episodes, broadcast_dates(shows[tvdb], episodes)))
        return plans


def series_episodes(
    series_id: int,
    fresh: bool = False,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """A Sonarr series' episodes, kept 5 minutes (fresh: asked again)."""
    coord = current_coordinator(coordinator)
    cache = coord.broadcast_episodes_cache
    key = (_inst_name(inst), series_id)
    fetched, episodes = cache.get(key, (0.0, []))
    if fresh or not fetched or time.monotonic() - fetched > BROADCAST_KEEP:
        target = sonarr_target(inst, coordinator=coord)
        episodes = _sonarr_client(coord).episodes(target, series_id=series_id)
        cache[key] = (time.monotonic(), episodes)
    return episodes


def sonarr_series(
    wanted: set,
    keep: float = 3600,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> dict[int, dict]:
    """Sonarr's series by TVDB id, kept an hour (or `keep` seconds): the whole library is one big answer, asked again
    sooner only for a series it did not have (added since), at most once a minute."""
    coord = current_coordinator(coordinator)
    target = sonarr_target(inst, coordinator=coord)
    resolver = (lambda: sonarr_target(coordinator=coord)) if inst is None else None
    return _sonarr_client(coord).series_by_tvdb(target, wanted, max_age=keep, target_resolver=resolver)


_DEFAULT_SONARR_SERIES = sonarr_series


def broadcast_dated(plans: list) -> set[int]:
    """The episodes a series' own schedule dates: Sonarr's dates for them are set aside. The ones
    before its first episode keep Sonarr's."""
    return {episode_id for _, _, dates in plans for episode_id in dates}


def broadcast_episodes(
    config: dict,
    start: datetime,
    end: datetime,
    plans: list | None = None,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """The episodes a series' own schedule has air between start and end (whatever Sonarr's dates), with
    that date, shaped like Sonarr's calendar records: what the calendar and the sync ask Sonarr for otherwise."""
    out = []
    if plans is None:
        inst_kw = {"inst": inst} if inst is not None else {}
        coord_kw = {"coordinator": coordinator} if coordinator is not None else {}
        plans = broadcast_plans(config, **inst_kw, **coord_kw)
    for serie, episodes, dates in plans:
        for ep in episodes:
            at = dates.get(ep["id"])
            if at and start <= at < end:
                out.append(
                    {
                        **ep,
                        "series": serie,
                        "airDateUtc": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "airDate": at.date().isoformat(),
                    }
                )
    return out


EARLY_DAYS_MAX = 14  # a service may put an episode out up to two weeks before the channel Sonarr follows airs it


def release_day(show: dict) -> int:
    """The day the service publishes, from the day it airs: 0 that day, 1 the day after, -N N days before."""
    return max(-EARLY_DAYS_MAX, min(1, int(show.get("release_day") or 0)))


def release_time(show: dict) -> str:
    """The series' release time: the one set, else its broadcast's time (it airs then: the service has it then)."""
    return str(show.get("release_time") or (show.get("broadcast") or {}).get("time") or "")


@functools.cache
def release_zones() -> frozenset[str]:
    """The zone names a release time can be on: UTC and this Python's Area/Location IANA ones, which every browser
    reads as the page shows the release on that clock too; not Factory (one reads it as UTC, another not at all), a
    host's own `localtime`, `posixrules` or legacy aliases, nor the `posix/` and `right/` copies some hosts list."""
    return frozenset(
        z for z in available_timezones() if z == "UTC" or ("/" in z and not z.startswith(("posix/", "right/")))
    )


def release_zone(show: dict) -> ZoneInfo:
    """The zone the series' release time is on: its own `release_zone` (a service abroad, whose clocks change on
    other dates), else the local one (also for one typed into config.yaml by hand that is not a zone: checked on save)."""
    name = str(show.get("release_zone") or "")
    return ZoneInfo(name) if name in release_zones() else current_coordinator().local_timezone()


def release_slot(
    show: dict,
    ep: dict,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> datetime | None:
    """When the service publishes this episode: the series' release time on the day it airs, in
    local time (a 00:01 release of a Monday 21:00 episode is Monday 00:01), the day after with
    `release_day` 1, or N days before with -N (a platform ahead of the channel Sonarr follows).
    Days before without a release time count from midnight: the regular syncs take it from then."""
    day = release_day(show)
    if not ep.get("airDateUtc") or not (release_time(show) or day < 0):
        return None
    hour, minute = map(int, (release_time(show) or "00:00").split(":"))
    target_kw: dict = {}
    if inst is not None:
        target_kw["inst"] = inst
    if coordinator is not None:
        target_kw["coordinator"] = coordinator
    scheduled = (
        broadcast_slots(show, series_episodes(ep["seriesId"], **target_kw)).get(ep.get("id"))
        if show.get("broadcast") and ep.get("seriesId")
        else None
    )
    local_tz = current_coordinator(coordinator).local_timezone()
    # its own time on its zone's clock, the day it (by its broadcast, if it has one) airs there; without its own time,
    # a broadcast's time and midnight stay local
    zone = release_zone(show) if show.get("release_time") else local_tz
    aired = (
        scheduled[0]  # its broadcast's evening
        if scheduled and zone is local_tz
        else (scheduled[2] if scheduled else parse_time(ep["airDateUtc"])).astimezone(zone).date()
    ) + timedelta(days=day)
    slot = datetime.combine(aired, datetime.min.time(), zone).replace(hour=hour, minute=minute)
    gap = int(show.get("release_gap") or (show.get("broadcast") or {}).get("gap") or 0)  # its own, else its broadcast's
    if gap:  # minutes that pass, also across a clock change: counted in UTC
        rank = evening_rank(show, ep, zone, **target_kw)
        slot = slot.astimezone(timezone.utc) + timedelta(minutes=gap * rank)
    return slot.astimezone(local_tz)


def evening_rank(
    show: dict,
    ep: dict,
    zone: ZoneInfo | None = None,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> int:
    """How many episodes of its series air the same evening before it (by the series' own schedule, else Sonarr's
    dates, on `zone`'s calendar, else the local one): with `release_gap`, a service that puts each one out after its
    airing gets them that far apart. A schedule's evening is local: abroad, its episodes are dated on that calendar too."""
    if not ep.get("seriesId"):
        return 0
    se_kw: dict = {}
    if inst is not None:
        se_kw["inst"] = inst
    if coordinator is not None:
        se_kw["coordinator"] = coordinator
    episodes = series_episodes(ep["seriesId"], **se_kw)
    planned = broadcast_slots(show, episodes)
    local_tz = current_coordinator(coordinator).local_timezone()
    abroad = zone is not None and zone is not local_tz
    if ep.get("id") in planned and not abroad:
        return planned[ep["id"]][1]
    on = zone or local_tz
    evening = lambda e: (
        (planned[e["id"]][2].astimezone(on).date() if abroad else planned[e["id"]][0])
        if e["id"] in planned
        else (e.get("airDateUtc") and parse_time(e["airDateUtc"]).astimezone(on).date())
    )
    mine, number = evening(ep), (ep.get("seasonNumber", 0), ep.get("episodeNumber", 0))
    return sum(
        1
        for e in episodes
        if e.get("seasonNumber", 0) > 0 and (e["seasonNumber"], e["episodeNumber"]) < number and evening(e) == mine
    )


def early_episodes(
    config: dict,
    now: datetime,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """Episodes a service puts out before they air (release_day -N), once their release time has
    come: Sonarr's wanted list only holds aired ones. Shaped like its records."""
    ahead = max(
        (-release_day(s) for s in (config.get("series") or {}).values() if s.get("managed", s.get("service"))),
        default=0,
    )
    if ahead <= 0:
        return []
    with on_coordinator(coordinator) as coord:
        target = sonarr_target(inst, coordinator=coord)
        episodes = _sonarr_client(coord).calendar(
            target,
            start=now - timedelta(days=1),
            end=now + timedelta(days=ahead + 1),
            include_subresources="series",
        )
        early = []
        slot_kw: dict = {"inst": inst} if inst is not None else {}
        for ep in episodes:
            show = (config.get("series") or {}).get(ep["series"]["tvdbId"]) or {}
            slot = (
                show.get("managed", show.get("service")) and release_day(show) < 0 and release_slot(show, ep, **slot_kw)
            )
            if (
                slot
                and slot <= now < parse_time(ep["airDateUtc"])
                and not ep.get("hasFile")
                and ep.get("monitored", True)
            ):
                early.append(ep)
        return early


busy_episodes: set[str] = COORDINATOR.busy_episodes
busy_lock = COORDINATOR.busy_lock


class _EpisodeLock:
    """Context manager reserving one or more episode download folders atomically."""

    def __init__(
        self,
        lock: threading.Condition,
        busy: set[str],
        names: set[str],
        wait_until: Callable[[], bool] | None = None,
        *,
        base_names: frozenset[str] | None = None,
    ) -> None:
        self._lock = lock
        self._busy = busy
        self._base_names = base_names if base_names is not None else frozenset(names)
        self._names: set[str] = set(names)
        self._wait_until = wait_until
        self._mine = False

    @property
    def held(self) -> bool:
        return self._mine

    def __enter__(self) -> bool:
        with self._lock:
            while not self._names.isdisjoint(self._busy) and self._wait_until is not None and self._wait_until():
                self._lock.wait(1)
            self._mine = self._names.isdisjoint(self._busy) and (self._wait_until is None or self._wait_until())
            if self._mine:
                self._busy.update(self._names)
        return self._mine

    def expand(self, extra: tuple[Path, ...], *, wait_until: Callable[[], bool] | None = None) -> bool:
        """Reserve ``extra`` alongside currently held names without hold-and-wait deadlock."""
        extra_names = {path.name for path in extra} - self._names
        if not extra_names:
            return self._mine
        target = self._names | extra_names
        with self._lock:
            if not self._mine:
                return False
            if extra_names.isdisjoint(self._busy):
                self._busy.update(extra_names)
                self._names = target
                return True
            if wait_until is None:
                return False
            self._busy.difference_update(self._names)
            self._names = set()
            self._mine = False
            self._lock.notify_all()
            while not target.isdisjoint(self._busy) and wait_until():
                self._lock.wait(1)
            if target.isdisjoint(self._busy) and wait_until():
                self._busy.update(target)
                self._names = target
                self._mine = True
                return True
            return False

    def shrink_to_base(self) -> None:
        """Release any expanded sibling locks while keeping the base episode lock held."""
        with self._lock:
            if not self._mine:
                return
            extra = self._names - set(self._base_names)
            if extra:
                self._busy.difference_update(extra)
                self._names -= extra
                self._lock.notify_all()

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._mine:
            with self._lock:
                if self._mine:
                    self._busy.difference_update(self._names)
                    self._names = set()
                    self._mine = False
                    self._lock.notify_all()


def episode_lock(out: Path, *, covered: tuple[Path, ...] = (), wait_until: Callable[[], bool] | None = None):
    """One download per episode at a time, whoever starts it: the sync, a burst, a click."""
    coord = current_coordinator()
    lock = coord.busy_lock
    busy = coord.busy_episodes
    names = {out.name, *(path.name for path in covered)}
    return _EpisodeLock(lock, busy, names, wait_until, base_names=frozenset({out.name}))


# The series listed on its service, as the page's own lookup reads it (web.py sets it): {"available": Sonarr episode
# id -> {"service": its number there, "match": "title" or "absolute" when not by its number}, "listed": the numbers
# it lists}. Asked before a download and kept a while: the bursts at a release time try every 30 s, and the other
# episodes of a job ask the same.
find_by_title = None
TITLE_KEEP = 15 * 60  # ponytail: one listing per series every 15 min; a fresher one only from the page
# (checked, listed, listing): checked starts the TITLE_KEEP wait, failed refreshes too; listed is when the kept
# listing's probe started, so only a later-started listing replaces it
title_matches: dict[tuple, tuple[float, float | None, dict | None]] = COORDINATOR.title_matches
title_matches_lock = threading.Lock()


def service_listing(show: dict, ep: dict, run, *, inst: Mapping | None = None) -> dict | None:
    """The series' listing on its service, kept TITLE_KEEP; None when it can't be had (no hook, an error)."""
    # kept for the series as it is set up now: a numbering, a URL or a service changed since is listed afresh
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    active_inst = inst if inst is not None else (run.inst if isinstance(run, EpisodeRun) else None)
    cache = coord.title_matches
    tvdb = (
        _inst_name(active_inst),
        ep["series"]["tvdbId"],
        sources.listing_key(show),  # per Sonarr: its own ids
        json.dumps({k: show.get(k) for k in NUMBERING}, sort_keys=True, default=str),
    )
    with title_matches_lock:
        started = time.monotonic()
        checked, _, found = cache.get(tvdb, (None, None, None))
    if checked is None or started - checked > TITLE_KEEP:
        if find_by_title is None:
            return None
        try:
            with on_coordinator(coord):
                if active_inst is not None and "inst" in inspect.signature(find_by_title).parameters:
                    found = find_by_title(show, ep, inst=active_inst)
                else:
                    found = find_by_title(show, ep)
        except Exception as e:  # a listing that fails keeps the one before; with none, the number is asked as is
            if run is not None:
                run.say(f"Could not list {show['service']}'s episodes: {e}")
            found = None
        # Fetched outside the lock, so another probe may have finished meanwhile: the newest-started listing wins,
        # and a failure only restarts the wait, keeping whichever listing is there.
        with title_matches_lock:
            checked, listed, newer = cache.get(tvdb, (None, None, None))
            checked = started if checked is None else max(checked, started)
            if found is None or (listed is not None and listed >= started):
                cache[tvdb] = (checked, listed, newer)
                return newer
            cache[tvdb] = (checked, started, found)
    return found


def by_title(show: dict, ep: dict, asked: str, run) -> dict | None:
    """Where the service has an episode under another number than asked, found by its title or its absolute
    number: {"service": its number there, "match": "title" or "absolute"}."""
    other = ((service_listing(show, ep, run) or {}).get("available") or {}).get(ep["id"])
    return other if other and other.get("match") in ("title", "absolute") and other["service"] != asked else None


def wrong_number(show: dict, ep: dict, asked: str, run) -> dict | None:
    """Before the download: the number asked is another episode's, by that one's title (a same-named series
    elsewhere, seasons numbered apart). Returns {"service": ...} when this episode's title maps elsewhere,
    {"untrusted": True} when the listing looks like a different programme, {} when the number belongs to another
    episode, or None when nothing says so."""
    found = service_listing(show, ep, run)
    while isinstance(run, EpisodeRun):
        check_stop_before_submit(run)
        batch = run.card.get("batch") or ""
        if not run.coordinator.is_paused(batch):
            break
        # A pause during the lookup also holds a numbering failure and its notification.
        if not run.coordinator.await_job_resume(
            run.id, batch, lambda: (child := run.durable_child()) is None or child.state in jobs.ACTIVE_CHILD_STATES
        ):
            raise JobFailed("Stopped before it started", "cancelled")
        # A long pause can outlive the listing, or another probe may have replaced it; a failed refresh keeps
        # what the listing said before the pause rather than asking the number as if nothing were in the way.
        refreshed = service_listing(show, ep, run)
        if refreshed is not None:
            found = refreshed
    if not found:
        return None
    hit = (found.get("available") or {}).get(ep["id"])
    if asked not in found.get("listed", ()):
        # Not listed under its number: its title may list it under another (a Sonarr special the service numbers
        # in a season of its own, 24 Hours in Police Custody's S00E45 as C4's S04E21); else not out yet or a stale
        # list, and asked as before. By title only when it is the episode's very title once plain ("One Punch",
        # "The Ambush (2)" = "The Ambush - Part 2"), not merely close: a new episode not listed yet on its release
        # day must not be asked as an older one with a like title (by mj23au, #12)
        sure = hit and (hit.get("match") == "absolute" or (hit.get("match") == "title" and hit.get("same")))
        if sure and hit["service"] != asked:
            return {
                "service": hit["service"],
                "match": hit["match"],
                "unlisted": True,
            }
        return {"untrusted": True} if found.get("untrusted") and not sure else None
    if hit and hit.get("match") in ("title", "absolute") and hit["service"] != asked:
        return {
            "service": hit["service"],
            "match": hit["match"],
        }  # its own title puts it elsewhere
    if not hit and found.get("untrusted"):
        return {"untrusted": True}
    if not hit and (asked.split(".")[0] in found.get("titled", ()) or ep["id"] in found.get("number_conflicts", ())):
        return {}  # its number is another episode's, by that one's title
    return None


FALLBACK_NUMBERING = (
    "season_map",
    "season_offset",
    "season_offset_from",
    "episode_offset",
    "episode_map",
)


def fallback_show(show: dict) -> dict | None:
    """The series as its fallback service has it ({service, title, service_options} and its own numbering), the
    rest (file names, parts, languages, ladder) its own; None when it has none."""
    alt = show.get("fallback") or {}
    if not alt.get("service") or not alt.get("title"):
        return None
    own = {
        k: v
        for k, v in show.items()
        if k not in ("service", "title", "service_options", "fallback", *FALLBACK_NUMBERING)
    }
    return {
        **own,
        "service": alt["service"],
        "title": alt["title"],
        "service_options": alt.get("service_options") or {},
        **{k: alt[k] for k in FALLBACK_NUMBERING if alt.get(k)},
    }


def stacked(show: dict, config: dict) -> tuple[dict, dict]:
    """The options for this series: the defaults, then the service's, then the series' own;
    each level overrides the one before for the same flag."""
    service_tag = show.get("service") or ""
    service = ((config.get("service_defaults") or {}).get(service_tag) or {}) if service_tag else {}
    bypass_defaults = bool(show.get("_bypass_track_defaults"))
    strip_gen_dv = bool(show.get("_bypass_generate_dv"))
    defaults_layer = (
        _strip_manual_track_flags(config.get("defaults"), strip_generate_dv=strip_gen_dv)
        if bypass_defaults
        else config.get("defaults")
    )
    service_layer = (
        _strip_manual_track_flags(service.get("options"), strip_generate_dv=strip_gen_dv)
        if bypass_defaults
        else service.get("options")
    )
    dl = options.merge_flag_layers(
        defaults_layer,
        service_layer,
        *_show_option_layers(show),
        clear_opposite_proxy=True,
    )
    own = options.config_service_options(config, service_tag, show)
    return dl, own


def to_args(opts: dict) -> list[str]:
    args = []
    for flag, value in opts.items():
        if value is True:
            args.append(flag)
        elif options.is_explicit_empty(value):
            args += [flag, ""]
        elif value not in (None, False, "") and not (
            flag in options.EXPLICIT_EMPTY_FLAGS and isinstance(value, str) and not value.strip()
        ):
            args += [
                flag,
                options.HIDDEN.sub("//***@", str(value)),
            ]  # shown and copied: no proxy password
    return args


def downloader_command(show: dict, config: dict, service_sxxeyy: str, out: Path) -> list[str]:
    """The `downloader dl` command line the download amounts to, as the Schedule shows it."""
    dl, own = stacked(show, config)
    where = seen_by("downloader_downloads", out, SETTINGS)
    return [
        "downloader",
        "dl",
        "-o",
        where,
        "-w",
        service_sxxeyy,
        *to_args(dl),
        show["service"],
        *to_args(own),
        str(show["title"]),
    ]


def service_entry(tag: str, config: dict | None = None, engine: SyncEngine | None = None) -> dict:
    return next(
        (s for s in (engine or current_coordinator().engine).catalogue.list_services().services if s["tag"] == tag),
        {},
    )


def no_cdm(tag: str, config: dict | None = None, engine: SyncEngine | None = None) -> str:
    """Why a Service cannot be downloaded for want of a CDM: downstream.yaml gives it no device and has no
    default one, so Engine would fail on its first license. Empty when a device decrypts it, when it is
    set to none for the Service (no DRM), or when it can't be told."""
    try:
        mapping = (engine or current_coordinator().engine).system.config().cdm
    except EngineError:
        return ""
    if not mapping:
        return ""

    def lookup(name: str) -> object:
        if name in mapping:
            return mapping[name]
        return next(
            (value for key, value in mapping.items() if isinstance(key, str) and key.lower() == name.lower()),
            None,
        )

    default_entry = lookup("default")
    service_entry = lookup(tag)
    if service_entry == NO_CDM:
        return ""
    entry = service_entry or default_entry

    drm_systems = {"widevine", "playready"}

    def is_quality_key(key: object) -> bool:
        return isinstance(key, str) and bool(re.fullmatch(r"(?:>=|<=|>|<)?\d+", key))

    def resolves_after_quality(candidate: object, *, allow_default: bool = True) -> bool:
        if isinstance(candidate, str):
            return candidate.strip() not in ("", NO_CDM)
        if isinstance(candidate, dict) and candidate:
            slots = {key.lower(): value for key, value in candidate.items() if isinstance(key, str)}
            if drm_systems & slots.keys():
                first = next(key for key in slots if key in drm_systems)
                selected = slots[first] or slots.get("playready")
                return isinstance(selected, str) and selected.strip() not in (
                    "",
                    NO_CDM,
                )
            if any(resolves_after_quality(value, allow_default=False) for value in candidate.values()):
                return True
            return (
                allow_default
                and not candidate.get("default")
                and isinstance(default_entry, str)
                and default_entry.strip() not in ("", NO_CDM)
            )
        return False

    # A matching quality rule can supply a device before Downloader looks at the outer DRM slots.
    if isinstance(entry, dict) and any(
        is_quality_key(key) and value and resolves_after_quality(value) for key, value in entry.items()
    ):
        return ""
    if resolves_after_quality(entry):
        return ""
    return (
        f"No CDM for {tag}: downstream.yaml sets no device for it and no default device. "
        "Pick one in Services › Devices, or No CDM if it has no DRM"
    )


def release_group_defaults() -> Callable[[str], tuple[str, str]]:
    """Resolve downstream.yaml defaults lazily, once per list of series."""
    coord = current_coordinator()

    @functools.cache
    def dl_config():
        try:
            return coord.engine.system.config().dl
        except (EngineError, requests.RequestException, ValueError):
            return None

    @functools.cache
    def file_tag() -> str:
        if folder := str(coord.settings().get("downloader_config_dir") or ""):
            try:
                own = yaml.safe_load((Path(folder) / "downstream.yaml").read_text(encoding="utf8")) or {}
            except (OSError, yaml.YAMLError):
                return ""
            if isinstance(own, dict):
                return str(own.get("tag") or "").strip()
        return ""

    @functools.cache
    def resolve(service: str) -> tuple[str, str]:
        if (dl_cfg := dl_config()) is None:
            return "", ""
        tag = str(options.from_dl_config(dl_cfg, service).get("tag") or "").strip() if service else ""
        if tag:
            return tag, "Downloader's downstream.yaml (dl:)"
        if tag := file_tag():
            return tag, "downstream.yaml (tag:)"
        return "", ""

    return resolve


def release_group_of(
    show: dict, config: dict, *, defaults: Callable[[str], tuple[str, str]] | None = None
) -> tuple[str, str]:
    """The release group the series' downloads carry, and where it is set: the Group Tag of its download options
    (series, then service, then every series), else the tag under dl: in its Downloader's downstream.yaml. ("", "") when
    none is set or its Downloader can't be asked. serve's /api/config does not report downstream.yaml's own tag: (nor its
    tag_rules), so a group set only there is not seen. Set in DownStream, its place is "": the beta has no screen for it."""
    dl = stacked(show, config)[0]
    if tag := str(dl.get("--tag") or dl.get("tag") or "").strip():  # saved by its flag, as the page adds it
        return tag, ""
    try:
        service_tag = show.get("service") or ""
        if not service_tag and is_multi_source(show):
            ordered = sources.ordered_sources(show, config)
            service_tag = ordered[0]["service"] if ordered else ""
        return (defaults or release_group_defaults())(service_tag)
    except (EngineError, requests.RequestException, ValueError):
        return "", ""


# ---- A series of separate programmes (documentaries, specials): each Sonarr episode is its own title on the service ----
PROGRAMMES_FILE = DATA / "programmes.json"  # "<sonarr>:<episode id>" -> the programme matched to it, kept
TITLE_PART = re.compile(r"\bpart\s+(\d+)\b", re.IGNORECASE)
GENERIC_NAME = re.compile(r"(episode|ep\.?|part)\s*\d+", re.IGNORECASE)


class Unmatched(Exception):
    """No programme on the service could be told to be this episode: not downloaded, tried again at each sync."""


def title_key(text: str) -> str:
    """A title as titles are compared: accents, quotes, case, punctuation and a leading "The" set aside."""
    t = re.sub(r"['\u2018\u2019\u02bc`]", "", str(text or ""))  # Britain's and Britain’s alike
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return re.sub(r"^the ", "", t)


def sign_in_params(show: dict, config: dict, engine: SyncEngine | None = None) -> dict:
    """What picks a lookup's login and server: the series' profile, proxy and relay, over the profile and proxy of
    downstream.yaml's dl: (serve does not apply it). Its remote and server are not taken: only the series relays a lookup."""
    try:
        raw_dl = (engine or current_coordinator().engine).system.config().dl
        dl_config = raw_dl if isinstance(raw_dl, dict) else {}
    except EngineError as e:
        if e.retry_after:
            raise
        dl_config = {}
    except (requests.RequestException, ValueError, KeyError):
        dl_config = {}
    return options.resolve_dl_params(
        dl_config,
        show["service"],
        options.config_flag_layers(config, show["service"], show),
        allowed=("profile", "proxy", "no_proxy", "remote", "server"),
        yaml_allowed=("profile", "proxy", "no_proxy"),
        preserve_false_yaml_flags=False,
    )


def serve_params(show: dict, config: dict, engine: SyncEngine | None = None) -> dict:
    """A search's or listing's options: its sign-in options and the series' service options, as a download has them."""
    eng = engine or current_coordinator().engine
    params = sign_in_params(show, config, eng)
    if service := options.to_params(
        stacked(show, config)[1],
        options.service_specs(service_entry(show["service"], config, eng)),
    ):
        params["service_params"] = service
    return params


PROGRAMME_RETRY = 86400  # seconds before the automatic sync looks again for an episode no programme matched


def programme_for(
    show: dict,
    ep: dict,
    config: dict,
    manual: bool = False,
    *,
    inst: Mapping | None = None,
) -> dict:
    """The programme on the series' service that is this episode: {"title": its id or URL, "code": what to ask for,
    "name", "how"}. Its URL pasted on the series (programme_map) first; else a search by the episode's title,
    taken only when one result has that very title, or one has it before a subtitle ("My Mom Jayne: A Film by...")
    and the year agrees. A match is kept; Unmatched when none is sure."""
    coord = current_coordinator()
    programmes_path = coord.data_path("programmes.json")
    sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    key = f"{_inst_name(inst)}:{show['service']}:{ep['id']}"
    pasted = (show.get("programme_map") or {}).get(sxxeyy)
    known = read_json(programmes_path, {})
    if not pasted and (kept := known.get(key)):
        return kept
    missed = known.get(f"miss:{key}") or {}
    if not pasted and not manual and time.time() - float(missed.get("at") or 0) < PROGRAMME_RETRY:
        raise Unmatched(missed.get("why") or "Not found on the service")  # searched less than a day ago: not again yet
    _, active_engine = resolve_worker(show["service"], config, coordinator=coord, require_service=not pasted)
    try:
        return find_programme(
            show,
            ep,
            config,
            key,
            sxxeyy,
            pasted,
            active_engine,
            serve_params(show, config, active_engine),
        )
    except Unmatched as e:
        if not pasted:
            with coord.jobs_lock:
                known = read_json(programmes_path, {})
                # a miss still wanted is looked for again daily, which renews it: one a week old is no longer wanted
                known = {
                    k: v
                    for k, v in known.items()
                    if not k.startswith("miss:") or time.time() - v.get("at", 0) < 7 * 86400
                }
                known[f"miss:{key}"] = {"at": time.time(), "why": str(e)}
                write_atomic(programmes_path, json.dumps(known))
        raise


BRAND_LOOKS = 3  # search results looked inside when none has the episode's title: each is one listing on the service


def episode_in_brands(
    show: dict, want: str, results: list[dict], engine: SyncEngine, params: dict
) -> tuple[dict, dict] | None:
    """(result, title) for the one episode with the very title inside the first results' own listings."""
    hits = []
    for r in results[:BRAND_LOOKS]:
        if not (rid := r.get("id") or r.get("url")):
            continue
        try:
            titles = engine.catalogue.list_titles(show["service"], str(rid), options=params).titles
        except EngineError:
            continue  # one result the service can't list: the others still count
        hits += [(r, t) for t in titles if t.get("type") == "episode" and title_key(t.get("name")) == want]
    if len(hits) > 1:
        raise Unmatched(
            f"{len(hits)} episodes on {show['service']} are titled alike in its series: paste its URL on the series"
        )
    return hits[0] if hits else None


def find_programme(
    show: dict,
    ep: dict,
    config: dict,
    key: str,
    sxxeyy: str,
    pasted: str | None,
    engine: SyncEngine,
    params: dict,
) -> dict:
    """programme_for's search: the pasted URL, else the service's search by the episode's title."""
    # Sonarr's own airDate first; else the UTC instant in local time (just after midnight on 1 January is still the old year in UTC)
    aired_utc = ep.get("airDateUtc")
    year = str(ep.get("airDate") or "")[:4] or (
        str(parse_time(aired_utc).astimezone(current_coordinator().local_timezone()).year) if aired_utc else ""
    )
    want = title_key(ep.get("title"))
    chosen = None  # the episode itself, when it was found inside its series' listing
    if pasted:
        found, how = {"id": pasted, "title": ep.get("title")}, "pasted"
    else:
        if not want:
            raise Unmatched(f"{sxxeyy} has no title in Sonarr to look for on {show['service']}")
        results = engine.catalogue.search(show["service"], ep["title"], options=params).results
        exact = [r for r in results if title_key(r.get("title")) == want]
        longer = [r for r in results if title_key(r.get("title")).startswith(want + " ") and ":" in str(r.get("title"))]
        if len(exact) == 1:
            found, how = exact[0], "title"
        elif not exact and len(longer) == 1:
            found, how = longer[0], "title and subtitle"
        elif not exact and not longer and (inside := episode_in_brands(show, want, results, engine, params)):
            (found, chosen), how = inside, "title, in its series"
        else:
            several = len(exact) or len(longer)
            raise Unmatched(
                f"{several} programmes on {show['service']} are titled {ep['title']!r}: paste its URL on the series"
                if several > 1
                else f"No programme on {show['service']} is titled {ep['title']!r} yet"
            )
    titles = (
        [chosen]
        if chosen
        else engine.catalogue.list_titles(
            show["service"],
            str(found.get("id") or found.get("url")),
            options=params,
        ).titles
    )
    part = TITLE_PART.search(str(ep.get("title") or ""))
    if len(titles) == 1:
        title = titles[0]
    elif part and len(titles) >= int(part.group(1)) >= 1:
        title = titles[int(part.group(1)) - 1]  # a two-part documentary: Part 2 is its second
    else:
        raise Unmatched(
            f"{found.get('title')} on {show['service']} has {len(titles)} titles: which is {sxxeyy}? Paste its URL on the series"
        )
    if how == "title and subtitle" and year and title.get("year") and str(title["year"]) != year:
        raise Unmatched(f"{found.get('title')} on {show['service']} is from {title['year']}, {sxxeyy} aired in {year}")
    # The very title, but another programme by its year (a remake, an older film of the same name): a year apart is
    # still this one (made one year, aired the next); none given, nothing to go by (by mj23au, #17)
    if how == "title" and year and str(title.get("year") or "").isdigit() and abs(int(title["year"]) - int(year)) > 1:
        raise Unmatched(
            f"{found.get('title')} on {show['service']} is from {title['year']}, {sxxeyy} aired in {year}: "
            "another programme of that title? Paste its URL on the series"
        )
    code = (
        f"S{int(title.get('season') or 0):02}E{int(title.get('number') or 0):02}"
        if title.get("type") == "episode"
        else sxxeyy
    )
    name = str(title.get("name") or "")
    if not name or GENERIC_NAME.fullmatch(
        name
    ):  # "Episode 01": the listing's placeholder, the programme's own title says more
        name = str(found.get("title") or name)
    match = {
        "title": str(found.get("id") or found.get("url")),
        "code": code,
        "name": name,
        "how": how,
    }
    if not pasted:
        coord = current_coordinator()
        programmes_path = coord.data_path("programmes.json")
        with coord.jobs_lock:
            kept = read_json(programmes_path, {})
            kept[key] = match
            kept.pop(f"miss:{key}", None)
            write_atomic(programmes_path, json.dumps(kept))
    return match


def download_request(
    show: dict,
    config: dict,
    service_sxxeyy: str,
    out: Path,
    engine: SyncEngine | None = None,
) -> dict:
    """The same download, as Engine.jobs.start takes it."""
    dl, own = stacked(show, config)
    eng = engine or current_coordinator().engine
    # A device named for the run needs no service-to-device mapping.
    if not dl.get("--cdm") and (why := no_cdm(show["service"], config, eng)):
        raise ValueError(why)
    service = options.to_params(own, options.service_specs(service_entry(show["service"], config, eng)))
    service_opts = ((config.get("service_defaults") or {}).get(show["service"]) or {}).get("options") or {}
    raw_dl = eng.system.config().dl
    bypass_defaults = bool(show.get("_bypass_track_defaults"))
    strip_gen_dv = bool(show.get("_bypass_generate_dv"))
    defaults_layer = (
        _strip_manual_track_flags(config.get("defaults"), strip_generate_dv=strip_gen_dv)
        if bypass_defaults
        else config.get("defaults")
    )
    service_layer = (
        _strip_manual_track_flags(service_opts, strip_generate_dv=strip_gen_dv) if bypass_defaults else service_opts
    )
    drop_yaml = (
        ("skip_existing", *_MANUAL_TRACK_YAML_KEYS, *(["generate_dv"] if strip_gen_dv else ()))
        if bypass_defaults
        else ("skip_existing",)
    )
    request = options.resolve_dl_params(
        raw_dl if isinstance(raw_dl, Mapping) else {},
        show["service"],
        (defaults_layer, service_layer, *_show_option_layers(show)),
        drop_yaml_keys=drop_yaml,
    )
    if int(show.get("parts") or 0) > 1:
        request.pop("skip_existing", None)
    if asked := show.get("asked_audio"):  # this download's own language first, the series' own after it as fallbacks
        request["a_lang"] = list(dict.fromkeys([asked, *(request.get("a_lang") or request.get("lang") or [])]))
    return {
        # downstream.yaml's dl: section first, as on the command line: serve does not apply it
        **request,
        # the service's own options apart: flat, NF's --profile PRK_DO would be dl's --profile (an account)
        **({"service_params": service} if service else {}),
        "service": show["service"],
        "title_id": str(show["title"]),
        "wanted": [service_sxxeyy],
        "output_dir": seen_by("downloader_downloads", out, current_coordinator().settings()),
    }


def setup_of(request: dict, engine: SyncEngine | None = None, *, backend: str = "") -> dict:
    """What Activity shows of a download before the Engine says more: where it runs, the proxy asked, command."""
    if request.get("remote"):
        via = f"remote server {request['server']}" if request.get("server") else "remote server"
    elif backend:
        via = f"worker {backend}"
    else:
        via = "this computer"
    proxy = "none" if request.get("no_proxy") else options.HIDDEN.sub("//***@", str(request.get("proxy") or "")) or None
    return {"via": via, "proxy": proxy, "command": options.command_line(request)}


def episode_folder(ep: dict, *, inst: Mapping | None = None) -> Path:
    """Where the episode downloads; its presence means it waits for Sonarr's import. For another Sonarr, its name
    is in it: the same episode for two of them is two downloads."""
    inst_name = _inst_name(inst)
    return (
        current_coordinator().downloads_dir()
        / f"downloader-{inst_name + '-' if inst_name else ''}{ep['series']['tvdbId']}-S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    )


def season_page(show: dict, season: int) -> dict:
    """The series as one Sonarr season downloads: from that season's own page when it has one (`season_pages`: SBS
    lists Has Fallen's S01 as the show "Paris Has Fallen" and S02 as "Apollo Has Fallen"), asked as that page's season
    (1 unless set); else the series as set. The series' own numbering (season and episode offsets) and fallback are the
    main page's and stay with it (by mj23au). A page on another service (its `service`) is asked of that service,
    without the series' own options for its service."""
    overrides = show.get("season_ladders") or {}
    if override := overrides.get(str(season)) or overrides.get(season):
        show = {
            **show,
            "ladder": "off" if "_before_manual" in show else override,
            "_season_override": True,
            **({"_before_manual": override} if "_before_manual" in show else {}),
        }
    pages = show.get("season_pages") or {}
    page = pages.get(season) or pages.get(str(season))
    if not page or not page.get("url"):
        return show
    own = {
        k: v
        for k, v in show.items()
        if k
        not in (
            "season_map",
            "season_offset",
            "season_offset_from",
            "episode_offset",
            "fallback",
        )
    }
    if page.get("service") and page["service"] != show.get("service"):
        own = {k: v for k, v in own.items() if k != "service_options"} | {"service": page["service"]}
    return {
        **own,
        "title": page["url"],
        "season_map": {season: int(page.get("season") or 1)},
        "page_of": season,
    }


def service_episode(show: dict, season: int, number: int) -> str | None:
    """How the service numbers Sonarr's episode, None when the offset leaves no episode."""
    mapped = (show.get("episode_map") or {}).get(f"S{season:02}E{number:02}")
    if mapped:
        return mapped
    number += int(show.get("episode_offset") or 0)
    season_map = show.get("season_map") or {}
    if season in season_map:
        season = season_map[season]
    elif season >= int(show.get("season_offset_from") or 1):  # Futurama on Disney+: Sonarr's S08 on is S11 on
        season += int(show.get("season_offset") or 0)
    return f"S{season:02}E{number:02}" if number >= 1 else None  # E00 would be a special, or nothing


def combined_numbers(show: dict, season: int, number: int) -> list[int]:
    """Only explicit whole-episode mappings and their adjacent natural match share a file."""
    mapping = show.get("episode_map")
    if not mapping or show.get("programmes"):
        return [number]
    target = service_episode(show, season, number)
    if not target or "." in target:
        return [number]
    prefix = f"S{season:02}E"
    numbers = {
        int(k[len(prefix) :])
        for k, v in mapping.items()
        if v == target and k.startswith(prefix) and k[len(prefix) :].isascii() and k[len(prefix) :].isdigit()
    }
    if not numbers:
        return [number]
    natural = int(target.split("E")[1]) - int(show.get("episode_offset") or 0)
    if natural > 0 and any(abs(natural - n) == 1 for n in numbers) and service_episode(show, season, natural) == target:
        numbers.add(natural)
    return sorted(numbers) if number in numbers else [number]


def same_service_episode(
    show: dict,
    ep: dict,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    season = ep["seasonNumber"]
    numbers = combined_numbers(show, season, ep["episodeNumber"])
    if len(numbers) == 1:
        return [ep]
    coord = current_coordinator(coordinator)
    target = sonarr_target(inst, coordinator=coord)
    every = _sonarr_client(coord).episodes(target, series_id=ep["seriesId"])
    members = {e["episodeNumber"]: e for e in every if e["seasonNumber"] == season and e["seriesId"] == ep["seriesId"]}
    if not members.keys() >= set(numbers) or members[ep["episodeNumber"]]["id"] != ep["id"]:
        raise ValueError("Sonarr's combined episode mapping has changed. Check the episode numbers.")
    return [{**members[n], "series": ep["series"]} if n != ep["episodeNumber"] else ep for n in numbers]


def multi_sxxeyy(group: list[dict]) -> str:
    return f"S{group[0]['seasonNumber']:02}" + "-".join(f"E{m['episodeNumber']:02}" for m in group)


def _part_numbers_in(out: Path) -> set[int]:
    return {int(m.group(1)) for f in videos_in(out) if (m := PART.search(f.name))}


def parts_in(out: Path) -> int:
    """How many parts of the episode landed: its Part.N files, or 1 for a whole file."""
    return len(_part_numbers_in(out)) or 1


_AVC_HIGH_PROFILES = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135})


def _avc_sps_non_vui(nalu: bytes) -> tuple[int, int, bytes] | None:
    """Parse an H.264 SPS NALU up to `vui_parameters_present_flag` and return its exact non-VUI bit prefix."""
    if not nalu or (nalu[0] & 0x1F) != 7:
        return None
    rbsp = bytearray()
    i, raw = 0, nalu[1:]
    while i < len(raw):
        if i + 2 < len(raw) and raw[i] == 0 and raw[i + 1] == 0 and raw[i + 2] == 3:
            if i + 3 >= len(raw) or raw[i + 3] > 3:
                return None  # H.264 §7.4.1 forbids 00 00 03 followed by a byte > 0x03 or at EOF
            rbsp.extend((0, 0))
            i += 3
        else:
            rbsp.append(raw[i])
            i += 1
    pos, total = 0, len(rbsp) * 8

    def bit() -> int:
        nonlocal pos
        if pos >= total:
            raise ValueError("EOF")
        value = (rbsp[pos >> 3] >> (7 - (pos & 7))) & 1
        pos += 1
        return value

    def bits(n: int) -> int:
        value = 0
        for _ in range(n):
            value = (value << 1) | bit()
        return value

    def ue() -> int:
        zeros = 0
        while not bit():
            zeros += 1
            if zeros > 31:
                raise ValueError("bad ue")
        return ((1 << zeros) - 1) + (bits(zeros) if zeros else 0)

    def se() -> int:
        value = ue()
        return (value + 1) // 2 if value & 1 else -(value // 2)

    try:
        profile_idc = bits(8)
        bits(16)  # constraint flags + level_idc
        ue()  # seq_parameter_set_id
        if profile_idc in _AVC_HIGH_PROFILES:
            chroma = ue()
            if chroma == 3:
                bit()  # separate_colour_plane_flag
            ue()  # bit_depth_luma_minus8
            ue()  # bit_depth_chroma_minus8
            bit()  # qpprime_y_zero_transform_bypass_flag
            if bit():  # seq_scaling_matrix_present_flag
                for idx in range(8 if chroma != 3 else 12):
                    if bit():
                        last = nxt = 8
                        for _ in range(16 if idx < 6 else 64):
                            if nxt != 0:
                                nxt = (last + se() + 256) % 256
                            last = last if nxt == 0 else nxt
        ue()  # log2_max_frame_num_minus4
        poc = ue()
        if poc == 0:
            ue()  # log2_max_pic_order_cnt_lsb_minus4
        elif poc == 1:
            bit()
            se()
            se()
            for _ in range(ue()):
                se()
        ue()  # max_num_ref_frames
        bit()  # gaps_in_frame_num_value_allowed_flag
        ue()  # pic_width_in_mbs_minus1
        ue()  # pic_height_in_map_units_minus1
        if not bit():  # frame_mbs_only_flag
            bit()  # mb_adaptive_frame_field_flag
        bit()  # direct_8x8_inference_flag
        if bit():  # frame_cropping_flag
            for _ in range(4):
                ue()
        end = pos
        bit()  # vui_parameters_present_flag must exist
    except ValueError:
        return None
    full, rem = divmod(end, 8)
    prefix = bytes(rbsp[:full]) + (bytes([rbsp[full] & ((0xFF << (8 - rem)) & 0xFF)]) if rem else b"")
    return (nalu[0], end, prefix)


def _avcc_non_vui(
    hex_data: str,
) -> tuple[bytes, tuple[int, int, bytes], tuple[bytes, ...], bytes] | None:
    """Parse an AVC decoder configuration record (avcC) and isolate everything outside the SPS VUI parameters."""
    try:
        raw = bytes.fromhex(hex_data)
    except ValueError:
        return None
    if len(raw) < 8 or raw[0] != 1 or (raw[5] & 0x1F) != 1:
        return None
    sps_len = int.from_bytes(raw[6:8], "big")
    pos = 8 + sps_len
    if pos >= len(raw):
        return None
    sps = raw[8:pos]
    n_pps = raw[pos]
    pos += 1
    if not n_pps:
        return None
    pps_list: list[bytes] = []
    for _ in range(n_pps):
        if pos + 2 > len(raw):
            return None
        plen = int.from_bytes(raw[pos : pos + 2], "big")
        pos += 2
        if pos + plen > len(raw):
            return None
        pps_list.append(raw[pos : pos + plen])
        pos += plen
    core = _avc_sps_non_vui(sps)
    return None if core is None else (raw[:6], core, tuple(pps_list), raw[pos:])


def same_video(files: list[Path], warnings: str) -> bool:
    """mkvmerge's only doubt is the codec's private data, and the parts' video is AVC with identical non-VUI SPS,
    PPS, size, and frame rate. Only the SPS's optional VUI part (colour, timing) differs then (Koh-Lanta on TF1+):
    the joined file plays through."""
    doubts = [w for w in warnings.split("Warning:") if "append" in w.lower()]
    if not doubts or not all("codec's private data does not match. Both have the same length" in w for w in doubts):
        return False
    warned_tracks = [int(m.group(1)) for w in doubts if (m := re.search(r"track number (\d+)", w, re.I))]
    if len(warned_tracks) != len(doubts):
        return False

    def video(f: Path) -> tuple | None:
        by_num = {t.get("id", idx): t for idx, t in enumerate(mkv_tracks(f))}
        checked = []
        for n in sorted(set(warned_tracks)):
            track = by_num.get(n) or {}
            if track.get("type") != "video":
                return None
            p = track.get("properties") or {}
            if p.get("codec_id") != "V_MPEG4/ISO/AVC":
                return None
            data = p.get("codec_private_data") or ""
            parsed = _avcc_non_vui(data)
            if parsed is None:
                return None
            checked.append(
                (
                    n,
                    p.get("pixel_dimensions"),
                    p.get("default_duration"),
                    len(data),
                    parsed,
                )
            )
        return tuple(checked)

    first, *rest = map(video, files)
    return first is not None and all(v == first for v in rest)


def finalize(
    out: Path,
    sxxeyy: str,
    name: str,
    join_parts: bool = True,
    episode_name: str = "joined",
    on_step=lambda step, parts: None,
    programme: bool = False,
) -> int:
    """Join split parts into one file, then name it and title it after Sonarr's series.

    `name` replaces whatever the service calls the show ("Koh-Lanta : All stars") and
    `sxxeyy` its numbering, both in the file name and in the MKV's title. `episode_name`
    says when to drop the episode's name: "keep", "always", or once parts were "joined"
    (each part has its own name then, and none names the whole episode). A `programme` (a series of separate
    programmes) may come named as a film, with no episode in its name: the series and `sxxeyy` go in front of it.
    """
    # The downloads folder is shared (Sonarr, a NAS): a link planted there must not make mkvmerge or a
    # rename write through it, outside the folder
    if out.is_symlink() or any(f.is_symlink() for f in out.rglob("*")):
        raise RuntimeError(f"{out.name} contains a symbolic link: nothing was joined or renamed. Check the folder")
    parts = sorted((int(m.group(1)), f) for f in out.rglob("*.mkv") if (m := PART.search(f.name)))
    if len(parts) > 1 and not join_parts:
        raise RuntimeError(
            f"The service split this episode into {len(parts)} parts and joining is off for this series. "
            "Map each part to its episode (e.g. S01E02=S01E01.2) or turn joining on."
        )
    trace(f"{len(parts)} parts to join" if len(parts) > 1 else "one file, nothing to join")
    if len(parts) > 1:
        on_step("joining", len(parts))
        first = parts[0][1]
        joined = first.with_name(PART.sub("", first.name, count=1))
        if joined.exists() or joined.is_symlink():
            raise RuntimeError(f"{joined.name} already exists: the parts are kept and nothing is joined")
        cmd = ["mkvmerge", "-q", "-o", str(joined), str(first)]
        for _, f in parts[1:]:
            cmd += ["+", str(f)]  # "+" appends: part 2 plays after part 1
        try:
            run = mkv_run(
                cmd,
                MKV_WRITE_TIMEOUT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            # 1 means warnings only, but not that one: "can probably not be appended correctly" is a file that may
            # stop playing where the parts meet. The parts are kept for a look, nothing is imported.
            if run.returncode > 1 or (
                run.returncode == 1
                and "append" in run.stdout.lower()
                and not same_video([f for _, f in parts], run.stdout)
            ):
                raise RuntimeError(f"mkvmerge could not join the {len(parts)} parts: {run.stdout.strip()[-500:]}")
        except Exception:
            joined.unlink(missing_ok=True)  # cut short or refused: never offered for import
            raise
        for _, f in parts:
            f.unlink()

    def dots(text: str) -> str:
        return re.sub(r"[^\w-]+", ".", text).strip(".")

    on_step("renaming", max(len(parts), 1))

    for f in out.rglob("*.mkv"):
        match = SXXEYY.search(f.name)
        if not match and not programme:
            continue
        title = mkvmerge_info(f).get("container", {}).get("properties", {}).get("title", "")
        if not match:  # Britains.Forgotten.Girls.2026.1080p...mkv: BBC.Documentaries.S2026E14.Britains.Forgotten...
            trace(f"renamed {f.name} to {dots(name)}.{sxxeyy}.{f.name}")
            f = f.rename(f.with_name(f"{dots(name)}.{sxxeyy}.{f.name}"))
            mkv_run(
                [
                    "mkvpropedit",
                    "-q",
                    str(f),
                    "--edit",
                    "info",
                    "--set",
                    f"title={name} {sxxeyy} {title}".strip(),
                ],
                MKV_READ_TIMEOUT,
                check=True,
            )
            continue
        episode = title[m.end() :].strip() if (m := TITLE_SXXEYY.search(title)) else ""
        rest = f.name[match.end() :]
        if episode_name == "always" or (episode_name == "joined" and len(parts) > 1):
            if episode and rest.lower().startswith(f".{dots(episode)}.".lower()):
                rest = rest[len(dots(episode)) + 1 :]
            episode = ""
        trace(f"renamed {f.name} to {dots(name)}.{sxxeyy}{rest}")
        f = f.rename(f.with_name(f"{dots(name)}.{sxxeyy}{rest}"))
        mkv_run(
            [
                "mkvpropedit",
                "-q",
                str(f),
                "--edit",
                "info",
                "--set",
                f"title={name} {sxxeyy} {episode}".strip(),
            ],
            MKV_READ_TIMEOUT,
            check=True,
        )
    return max(len(parts), 1)


LANGS = quality.LANGS


def wanted_audio(show: dict, config: dict) -> str | None:
    """The language asked for first (--a-lang, else --lang), if a real one: fr in "fr,orig,en"."""
    dl, _ = stacked(show, config)
    for flag in ("--a-lang", "--lang"):
        for code in str(dl.get(flag) or "").split(","):
            code = code.strip().lower()
            if code and code not in ("orig", "all", "best") and not code.startswith("-"):
                return code
    return None


def free_space_problem() -> str:
    """Why nothing may be downloaded now: the downloads folder has less room than the settings keep free. Empty
    when there is room, when it is not checked (0), or when the folder can't be read (its own error tells)."""
    keep = float(current_coordinator().settings().get("min_free_gb") or 0)
    try:
        free = shutil.disk_usage(current_coordinator().downloads_dir()).free / 1e9
    except OSError:
        return ""
    if not keep or free >= keep:
        return ""
    return f"Only {free:.1f} GB free in the downloads folder, less than the {keep:g} GB to keep free: nothing is downloaded until there is room"


_root_folders: dict[str, tuple[float, list]] = (
    COORDINATOR.root_folders_cache
)  # by Sonarr ("" the main one): (fetched, its root folders)


def root_folders(
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """Sonarr's root folders with their free space, kept 10 minutes; none when Sonarr can't be asked."""
    coord = current_coordinator(coordinator)
    cache = coord.root_folders_cache
    key = _inst_name(inst)
    fetched, roots = cache.get(key, (0.0, []))
    if not fetched or time.monotonic() - fetched > 600:
        try:
            target = sonarr_target(inst, coordinator=coord)
            found = _sonarr_client(coord).root_folders(target)
        except (*SONARR_ERRORS, ValueError):
            return roots
        roots = [r for r in found if isinstance(r, dict) and r.get("path")] if isinstance(found, list) else []
        cache[key] = (time.monotonic(), roots)
    return roots


def library_space_problem(
    serie: dict,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> str:
    """Why nothing may be downloaded for this series now: the library folder Sonarr moves it into has less room than
    the settings keep free (Sonarr's own free space for it). Empty when there is room, or it is not checked."""
    keep = float(current_coordinator(coordinator).settings().get("min_free_gb") or 0)
    path = str(serie.get("path") or "").replace("\\", "/")
    rf_kw = {}
    if inst is not None:
        rf_kw["inst"] = inst
    if coordinator is not None:
        rf_kw["coordinator"] = coordinator
    under = [
        r
        for r in root_folders(**rf_kw)
        if r.get("freeSpace") is not None and path.startswith(str(r["path"]).replace("\\", "/").rstrip("/") + "/")
    ]
    if not keep or not under:
        return ""
    root = max(under, key=lambda r: len(r["path"]))
    free = root["freeSpace"] / 1e9
    if free >= keep:
        return ""
    return (
        f"Only {free:.1f} GB free in Sonarr's library folder {str(root['path']).rstrip('/')}, less than the {keep:g} GB to "
        "keep free: nothing is downloaded for its series until there is room"
    )


def fallback_profiles(show: dict, config: dict) -> list[str]:
    """The profiles to log in with when the series' own is refused (its fallback_profiles, in order), never its own."""
    dl, _ = stacked(show, config)
    own = str(dl.get("--profile") or "default")
    return [p for p in re.split(r"[,\s]+", str(show.get("fallback_profiles") or "")) if p and p != own]


# Sonarr's names of a series' original language, as language codes (orig in the accepted audio)
SONARR_LANGUAGES = {
    "english": "en",
    "french": "fr",
    "spanish": "es",
    "german": "de",
    "italian": "it",
    "danish": "da",
    "dutch": "nl",
    "japanese": "ja",
    "icelandic": "is",
    "chinese": "zh",
    "russian": "ru",
    "polish": "pl",
    "vietnamese": "vi",
    "swedish": "sv",
    "norwegian": "no",
    "finnish": "fi",
    "turkish": "tr",
    "portuguese": "pt",
    "flemish": "nl",
    "greek": "el",
    "korean": "ko",
    "hungarian": "hu",
    "hebrew": "he",
    "lithuanian": "lt",
    "czech": "cs",
    "arabic": "ar",
    "hindi": "hi",
    "bulgarian": "bg",
    "malayalam": "ml",
    "ukrainian": "uk",
    "slovak": "sk",
    "thai": "th",
    "portuguese (brazil)": "pt-br",
    "spanish (latino)": "es-419",
    "romanian": "ro",
    "latvian": "lv",
    "persian": "fa",
    "catalan": "ca",
    "croatian": "hr",
    "serbian": "sr",
    "bosnian": "bs",
    "estonian": "et",
    "tamil": "ta",
    "indonesian": "id",
    "macedonian": "mk",
    "slovenian": "sl",
    "telugu": "te",
    "bengali": "bn",
    "kannada": "kn",
    "marathi": "mr",
    "tagalog": "tl",
    "malay": "ms",
    "urdu": "ur",
    "georgian": "ka",
    "mongolian": "mn",
    "azerbaijani": "az",
    "uzbek": "uz",
    "albanian": "sq",
}


def original_language(serie: dict | None) -> str:
    """A series' original language as a code (ja for an anime), from what Sonarr says of it; "" when it doesn't."""
    lang = (serie or {}).get("originalLanguage")
    return SONARR_LANGUAGES.get(
        str((lang or {}).get("name") if isinstance(lang, dict) else lang or "").strip().lower(),
        "",
    )


def accepted_audio(show: dict, config: dict, serie: dict | None = None) -> list[str]:
    """The audio languages a download must have one of (fr, en): the series' own, else the settings'; none
    set, the language asked for first, as before. orig is the series' original language (Sonarr's), left out
    when Sonarr doesn't say it. A download asked in its own language (the API's "audio") accepts that one first."""
    if show.get("_bypass_audio_accept"):
        return []
    raw = show.get("audio_accept") or (config.get("settings") or {}).get("audio_accept") or ""
    accepted = [c.strip().lower() for c in re.split(r"[,\s]+", str(raw)) if c.strip()]
    orig = original_language(serie)
    accepted = list(dict.fromkeys(orig if c == "orig" else c for c in accepted if c != "orig" or orig))
    asked = [show["asked_audio"]] if show.get("asked_audio") else []  # this download's own language, accepted too
    return list(dict.fromkeys(asked + (accepted or [want for want in [wanted_audio(show, config)] if want])))


def preferred_audio(show: dict, config: dict) -> str:
    """The audio language an episode is got again in once it comes (fr): the series' own, else the settings'."""
    return str(show.get("audio_prefer") or (config.get("settings") or {}).get("audio_prefer") or "").strip().lower()


def lacks_preferred(out: Path, show: dict, config: dict) -> str:
    """The preferred audio language when the download lacks it (read before Sonarr moves the file), else ""."""
    prefer = preferred_audio(show, config)
    if not prefer:
        return ""
    langs = set().union(*(audio_languages(f) for f in out.rglob("*.mkv")))
    return prefer if langs and not speaks(langs, [prefer]) else ""


upgrades_lock = COORDINATOR.upgrades_lock


def library_file(
    sonarr_path: str,
    roots: tuple[str, str] | None = None,
    *,
    inst: Mapping | None = None,
) -> Path:
    """A library file, as Sonarr names it, where DownStream reads it (the two roots of Settings, or those given)."""
    active_inst = inst or {}
    own = active_inst.get("library_sonarr_root") and active_inst.get(
        "library_local_root"
    )  # another Sonarr's library, when set
    active_settings = current_coordinator().settings()
    root, local = roots or (
        (active_inst if own else active_settings).get("library_sonarr_root"),
        (active_inst if own else active_settings).get("library_local_root"),
    )
    root, local = str(root or "").rstrip("/\\"), str(local or "").rstrip("/\\")
    if (
        root
        and local
        and (sonarr_path == root or sonarr_path.startswith(root + "/") or sonarr_path.startswith(root + "\\"))
    ):
        return Path(local + sonarr_path[len(root) :].replace("\\", "/"))
    return Path(sonarr_path)


def same_source(file: Mapping, tag: str) -> bool:
    """Whether Sonarr's file came from that service, as Downloader names its downloads (…1080p.ALL4.WEB-DL…): its name
    kept by Sonarr (sceneName) though it renames the file. Only then does an audio track from the service fit its video:
    another source (a broadcast, another service) may start a few seconds apart, the same length or not."""
    pattern = re.compile(rf"\.{re.escape(tag)}\.WEB", re.IGNORECASE if len(tag) > 3 else 0)  # "iP" as written, not "ip"
    return any(
        pattern.search(str(n))
        for n in (
            file.get("sceneName"),
            Path(str(file.get("path") or "")).name,
            file.get("originalFilePath"),
        )
        if n
    )


def file_source_service(file: Mapping | None, candidate_services: Iterable[str]) -> str | None:
    """Identify which streaming service tag a Sonarr episode file came from using same_source."""
    if not isinstance(file, Mapping):
        return None
    tags = sources.normalize_priority_list(candidate_services)
    matches = [tag for tag in tags if same_source(file, tag)]
    return matches[0] if len(matches) == 1 else None


def is_multi_source(show: Mapping | None) -> bool:
    """Use the ranking path for multiple listings or any selection that needs verification."""
    return (
        isinstance(show, Mapping)
        and isinstance(show.get("sources"), (list, tuple))
        and (len(sources.series_sources(show)) > 1 or bool(show.get("_selection") and show["sources"]))
    )


def track_lang(props: dict) -> str:
    code = str(props.get("language_ietf") or props.get("language") or "").split("-")[0].lower()
    return LANGS.get(code, code)


def default_flags(have: list[dict], got: list[dict], want: str) -> tuple[list[str], list[str]]:
    """mkvmerge's --default-track-flag for the joined file: the added audio is the default one, the file's own audio
    no longer; subtitles in that language become its forced ones (if any), never its full ones, and the others none."""
    flag = lambda t, on: ["--default-track-flag", f"{t['id']}:{1 if on else 0}"]
    forced = lambda t: (
        bool((t.get("properties") or {}).get("forced_track"))
        or "forced" in str((t.get("properties") or {}).get("track_name") or "").lower()
    )
    subs = [t for t in have if t.get("type") == "subtitles"]
    pick = next(
        (t for t in subs if forced(t) and track_lang(t.get("properties") or {}) == want),
        None,
    )
    mine = [a for t in have if t.get("type") == "audio" for a in flag(t, False)] + [
        a for t in subs for a in flag(t, t is pick)
    ]
    audio = [t for t in got if t.get("type") == "audio"]
    return mine, [a for t in audio for a in flag(t, t is audio[0])]


def ask_audio(ep: dict, show: dict, want: str, file: dict) -> None:
    """A file that doesn't say it came from the series' service: its audio may be out of step with the one added (another
    source), or not (another team's release of the same stream). The person says, in the bell; asked once, not hourly."""
    label = f"{ep['series']['title']} S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    name = Path(str(file.get("sceneName") or file.get("path") or "")).name
    code = LANGS.get(want.lower(), want.lower())  # French, not fr, from Sonarr's names; a code with none as written
    language = next(
        (n.title() for c in (code, code.split("-")[0]) for n, k in SONARR_LANGUAGES.items() if k == c),
        want,
    )
    coord = current_coordinator()
    upgrades_path = coord.upgrades_file()
    try:  # Apple TV+, not ATVP, from the Engine; the tag when that has no service by it or doesn't answer
        service = next(
            (service_name(s) for s in coord.engine.catalogue.list_services().services if s["tag"] == show["service"]),
            show["service"],
        )
    except EngineError:
        service = show["service"]
    text = (
        f"The {language} audio is on {service}, but the file you have ({name}) doesn't say it comes from {service}. "
        "If its source is another one, the added audio may be a few seconds out of step; another team's release of the same "
        "stream is fine. Add the audio to it, or download the whole episode again?"
    )
    with coord.upgrades_lock:
        if batch := getattr(current, "audio_batch", None):
            with coord.jobs_lock:
                if not coord.job_store().stage_audio_question(batch, ep["id"], want):
                    return
        watched = read_json(upgrades_path, {})
        if str(ep["id"]) in watched:
            watched[str(ep["id"])]["asked"] = datetime.now(timezone.utc).isoformat()
            write_atomic(upgrades_path, json.dumps(watched))
        inbox_add(
            "warning",
            f"Audio to add: {label}",
            text,
            action={
                "kind": "confirm-audio",
                "id": f"audio:{ep['id']}",
                "episode": ep["id"],
                "service": show["service"],
                "label": label,
                "text": text,
            },
        )


def add_track(episode_id: int, want: str, anyway: bool = False) -> bool:
    return add_track_outcome(episode_id, want, anyway) != "fallback"


_durable_add_track = add_track
AudioAddOutcome = Literal["added", "asked", "fallback", "handled"]


def clear_marked_audio_folder(out: Path) -> None:
    mark = out / AUDIO_ADD
    if out.is_symlink() or not out.is_dir() or not mark.is_file():
        return
    stray = [f for f in out.rglob("*") if (f.is_symlink() or not f.is_dir()) and f != mark]
    if not unlink_inside(out, stray) and not unlink_inside(out, [mark]):
        with contextlib.suppress(OSError):
            if not any(out.iterdir()):
                out.rmdir()


def abandon_retained_audio_attempt(
    batch: str | None,
    child: jobs.JobChild | None,
    backend_name: str,
    out: Path | None = None,
) -> bool:
    if not batch or child is None or not (child.attempt_job_id or child.submission):
        return True
    coord = current_coordinator()
    store = coord.job_store()
    runs_dir = coord.runs_dir()
    if child.submission is not None:
        sub_backend = child.submission.backend
        try:
            eng = coord.resolve_engine(sub_backend, allow_cached=True)
        except EngineError:
            return False
        observed = recover_submission(
            child.submission, child, store=store, runs_dir=runs_dir, engine=eng, coordinator=coord
        )
        if observed.status == "unreachable":
            return False
        if observed.attempt_id and observed.status in ("queued", "downloading"):
            try:
                eng.jobs.cancel(observed.attempt_id)
            except EngineError as error:
                if not _is_not_found(error):
                    store.start_child_attempt(
                        batch,
                        child.id,
                        observed.attempt_id,
                        backend=sub_backend,
                    )
                    return False
        store.set_child_submission(batch, child.id, None)
    elif child.attempt_job_id is not None:
        attempt_backend = child.attempt_backend or backend_name
        try:
            eng = coord.resolve_engine(attempt_backend, job_id=child.attempt_job_id, allow_cached=True)
        except EngineError:
            return False
        observed = probe_attempt(child, attempt_backend, store=store, runs_dir=runs_dir, engine=eng, coordinator=coord)
        if observed.status == "unreachable":
            return False
        if observed.status in ("queued", "downloading"):
            try:
                eng.jobs.cancel(child.attempt_job_id)
            except EngineError as error:
                if not _is_not_found(error):
                    return False
        store.clear_child_attempt(batch, child.id, child.attempt_job_id)
    if out is not None:
        with episode_lock(out) as mine:
            if mine:
                clear_marked_audio_folder(out)
    return True


def add_track_outcome(episode_id: int, want: str, anyway: bool = False) -> AudioAddOutcome:
    """Try to add audio to the library file, with confirmation for a file from another source."""
    coord = current_coordinator()
    config = read_file()
    ep = chosen_episodes([episode_id])[0]
    show = (config.get("series") or {}).get(ep["series"]["tvdbId"]) or {}
    batch = getattr(current, "audio_batch", None)
    durable = coord.durable_child(batch, episode_id)
    observing = bool(durable and (durable.attempt_job_id or durable.submission))
    backend_hint = (
        durable.attempt_backend
        if durable and durable.attempt_backend is not None
        else (durable.submission.backend if durable and durable.submission else "")
    )
    out = episode_folder(ep)
    if not ep.get("episodeFileId") or not show.get("service"):
        if observing and not abandon_retained_audio_attempt(batch, durable, backend_hint, out):
            return "handled"
        return "fallback"
    show = season_page(show, ep["seasonNumber"])
    combined = len(combined_numbers(show, ep["seasonNumber"], ep["episodeNumber"])) > 1
    if (
        show.get("programmes") or int(show.get("parts") or 0) > 1 or combined
    ):  # found by title, in parts, or combined: the whole episode again
        if observing and not abandon_retained_audio_attempt(batch, durable, backend_hint, out):
            return "handled"
        reason = (
            "separate programmes"
            if show.get("programmes")
            else ("in parts" if int(show.get("parts") or 0) > 1 else "combined")
        )
        print(
            f"Add the audio: {ep['series']['title']} is {reason}, the episode is downloaded again",
            flush=True,
        )
        return "fallback"
    file = _sonarr_client(coord).episode_file(sonarr_target(coordinator=coord), ep["episodeFileId"])
    if (
        not observing
        and not anyway
        and not same_source(file, show["service"])
        and coord.settings().get("add_track_other_source") != "add"
    ):
        ask_audio(ep, show, want, file)
        return "asked"
    have = library_file(file["path"])
    if not observing and not have.is_file():
        print(
            f"Add the audio: {have} is out of reach here, the episode is downloaded again",
            flush=True,
        )
        return "fallback"
    sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    service_sxxeyy = service_episode(show, ep["seasonNumber"], ep["episodeNumber"]) or sxxeyy
    label = f"{ep['series']['title']} {sxxeyy}"
    with episode_lock(
        out,
        wait_until=(lambda: coord.durable_work_pending(batch, episode_id, None)) if durable else None,
    ) as mine:
        if (
            not mine or out.is_symlink() or (not observing and videos_in(out))
        ):  # a download waits there for Sonarr, or a link: never written through
            return "fallback"
        if not observing:
            shutil.rmtree(
                out, ignore_errors=True
            )  # left without a video (an import done after its poll gave up, a crash): nothing to keep
        run = EpisodeRun(ep, show, "upgrade", service_sxxeyy, batch, coordinator=coord)
        got: list[Path] = []
        try:
            run.say(f"{label}: adding the {want} audio from {show['service']} to the file it has")
            out.mkdir(parents=True, exist_ok=True)
            (
                out / AUDIO_ADD
            ).touch()  # until the joined file is whole: what a stop leaves here is cleared at the next start
            run.card["backend"] = (
                durable.attempt_backend or (durable.submission.backend if durable.submission else "") if durable else ""
            )
            need_submit = True
            if batch and durable and observing:
                resumed = resume_durable_attempt(run, batch, durable, str(run.card["backend"] or ""))
                if resumed == "finished":
                    return "handled"
                if resumed == "downloaded":
                    need_submit = False
            while not have.is_file():
                if not batch or not coord.durable_work_pending(batch, episode_id, None):
                    print(
                        f"Add the audio: {have} is out of reach here, the episode is downloaded again",
                        flush=True,
                    )
                    return "fallback"
                run.say(f"{label}: {have} is out of reach here; paused until the library file is reachable")
                with on_coordinator(coord):
                    pause_job(batch, True)
                run.save()
                if not await_job_resume(run, batch):
                    run.say(f"\r\n{label}: stopped")
                    run.finish("stopped")
                    return "handled"
            if need_submit:
                backend_name, active_engine = resolve_worker(show["service"], config, coordinator=coord)
                run.card["backend"] = backend_name
                shutil.rmtree(out, ignore_errors=True)
                out.mkdir(parents=True, exist_ok=True)
                (out / AUDIO_ADD).touch()
                request = download_request(show, config, service_sxxeyy, out, active_engine)
                if backend_name:
                    request["output_dir"] = seen_by_worker(backend_name, out, coord)
                for k in (
                    "video_only",
                    "subs_only",
                    "no_audio",
                    "lang",
                    "a_lang",
                    "require_audio",
                    "s_lang",
                    "require_subs",
                ):
                    request.pop(k, None)
                request.update(audio_only=True, a_lang=[want])
                if backend_name and not coord.is_builtin_backend(backend_name):
                    run_job_retrying(request, run, backend=backend_name)
                else:
                    run_job_retrying(request, run)
                run.observe_authentication(show["service"], backend_name, "validated")
            else:
                run.observe_authentication(show["service"], str(run.card.get("backend") or ""), "validated")
            got[:] = videos_in(out) + [f for f in out.rglob("*.mka")]
            if not got:
                raise RuntimeError(f"No {want} audio came from {show['service']}")
            if len(got) > 1:
                raise RuntimeError(f"The {want} audio came in {len(got)} parts, so it was not added to the file")
            lengths = [duration_of(have), duration_of(got[0])]
            if all(lengths) and abs(lengths[0] - lengths[1]) > 1:  # the same source: the same length within a second
                raise RuntimeError(
                    f"The {want} audio lasts {lengths[1]:.0f} s and the file {lengths[0]:.0f} s, so the audio was not added"
                )
            joined = out / have.with_suffix(".mkv").name  # mkvmerge always writes Matroska: never under an .mp4 name
            partial = joined.with_name(joined.name + PARTIAL)
            # the downloads folder is shared: a link planted there must not make mkvmerge write through it (as finalize)
            if (
                out.is_symlink()
                or any(f.exists() or f.is_symlink() for f in (joined, partial))
                or any(f.is_symlink() for f in out.rglob("*"))
            ):
                raise RuntimeError(
                    f"The download folder {out.name} holds a link or a file with the same name as the library's file, so the audio was not added"
                )
            run.verify_ownership()
            run.step("joining")
            mine, theirs = default_flags(mkv_tracks(have), mkv_tracks(got[0]), want)
            cmd = [
                "mkvmerge",
                "-q",
                "-o",
                str(partial),
                *mine,
                str(have),
                "--no-video",
                "--no-subtitles",
                "--no-chapters",
                "--no-attachments",
                *theirs,
                str(got[0]),
            ]
            try:
                done = mkv_run(
                    cmd,
                    MKV_WRITE_TIMEOUT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                )
            except RuntimeError:
                partial.unlink(missing_ok=True)
                raise
            if done.returncode not in (
                0,
                1,
            ):  # 1: warnings only; below 0: killed by a signal
                partial.unlink(missing_ok=True)
                raise RuntimeError(f"mkvmerge could not add the audio: {done.stdout.strip()[-300:]}")
            try:
                os.replace(
                    partial, joined
                )  # whole, or not there: a cut-short video would replace the library's on import
            except OSError as e:  # the failure's own clean-up below: an audio-only .mkv must not wait for import
                partial.unlink(missing_ok=True)
                raise RuntimeError(f"The file with the {want} audio could not be renamed: {e}") from None
            for f in got:
                f.unlink(missing_ok=True)
            (out / AUDIO_ADD).unlink(missing_ok=True)  # the joined file is whole: it may wait for import
            run.card["size"] = joined.stat().st_size
            run.step("importing")
            import_episode(ep, out, replace=True)
            note_upgrade(ep, show, service_sxxeyy, "", cleared_audio=want)
            run.say(f"{label}: {want} audio added, the file imported again")
            run.step("done")
            run.finish("downloaded", "", f"{want} audio added to the file")
            notify(
                config.get("notifications") or {},
                "success",
                f"Audio added: {label}",
                f"The {want} audio track was added to the file.",
            )
            return "added"
        except jobs.AttemptConflict as conflict:
            run.finish("stale", no_credentials(conflict))
            return "handled"
        except jobs.JobStoreError:
            raise
        except (
            RuntimeError,
            JobFailed,
            EngineError,
            ValueError,
            OSError,
            subprocess.CalledProcessError,
            requests.RequestException,
        ) as e:
            if isinstance(e, JobFailed) and e.status == "cancelled":
                run.say(f"\r\n{label}: stopped")
                run.finish("stopped")
                return "handled" if batch else "added"
            run.say(f"{label}: {e}")
            if getattr(e, "error_code", "") == "AUTH_FAILED":
                run.observe_authentication(
                    show["service"],
                    str(run.card.get("backend") or ""),
                    "needs_user_action",
                )
            # audio alone, maybe in a video container: Import would put it in place of the library's video
            if left := unlink_inside(out, got):
                run.say(
                    f"{label}: could not delete {', '.join(f.name for f in left)}: audio only, delete it rather than import it"
                )
            run.finish(
                "failed",
                str(e),
                f"The files are in {seen_by('sonarr_downloads', out)}" if videos_in(out) else "",
                auth_failed=getattr(e, "error_code", "") == "AUTH_FAILED",
            )
            return "handled" if batch else "added"
        finally:
            pending = (durable := run.durable_child()) and (durable.attempt_job_id or durable.submission)
            if not videos_in(out) and not run.card.get("unconfirmed_job") and not pending:
                shutil.rmtree(out, ignore_errors=True)


def duration_of(path: Path) -> float:
    """A file's length in seconds, as mkvmerge reads it (0 when it can't tell)."""
    return (mkvmerge_info(path).get("container", {}).get("properties", {}).get("duration") or 0) / 1e9


def note_upgrade(
    ep: dict,
    show: dict,
    service_sxxeyy: str,
    lacking: str,
    *,
    cleared_audio: str | None = None,
) -> None:
    """An episode imported without its preferred language is watched for it; one with it is no longer."""
    coord = current_coordinator()
    upgrades_path = coord.upgrades_file()
    with coord.upgrades_lock:
        watched = read_json(upgrades_path, {})
        key = str(ep["id"])
        if not lacking:
            if cleared_audio is not None and (watched.get(key) or {}).get("want") != cleared_audio:
                return
            if watched.pop(key, None) is None:
                return
        else:
            since = (watched.get(key) or {}).get("since") or datetime.now(
                timezone.utc
            ).isoformat()  # a try again keeps its start
            watched[key] = {
                "tvdb": ep["series"]["tvdbId"],
                "label": f"{ep['series']['title']} S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
                "service": show["service"],
                "serviceEpisode": service_sxxeyy,
                "want": lacking,
                "since": since,
                "season": ep["seasonNumber"],
                "checked": datetime.now(timezone.utc).isoformat(),
            }
        write_atomic(upgrades_path, json.dumps(watched))


def accepted_subs(show: dict, config: dict) -> list[str]:
    """The subtitle languages a download must have one of (fr): the series' own, else the settings'; none: not checked."""
    if show.get("_bypass_subs_accept"):
        return []
    raw = show.get("subs_accept") or (config.get("settings") or {}).get("subs_accept") or ""
    return [c.strip().lower() for c in re.split(r"[,\s]+", str(raw)) if c.strip()]


def speaks(tags, accepted: list[str]) -> bool:
    """Whether a track language among `tags` is one accepted: fr takes fr-FR and fr-CA; fr-CA takes fr-CA, and a
    plain fr too (a file's tag says no region: it may be it), never fr-FR."""
    norm = lambda codes: {
        LANGS.get(head, head) + dash + region for t in codes if t for head, dash, region in [t.lower().partition("-")]
    }
    have, accepted = (
        norm(tags),
        norm(accepted),
    )  # both sides alike: an accepted fre-CA is fr-ca, as a file's
    return any(
        a == h or (a.split("-")[0] == h.split("-")[0] and ("-" not in a or "-" not in h))
        for a in accepted
        for h in have
    )


NOT_LISTED = re.compile(
    r"No (available )?episodes found|No titles found matching", re.IGNORECASE
)  # the episode is not on the service (yet)


_FILTER_REJECTION_CODES = (APIErrorCode.INVALID_PARAMETERS, APIErrorCode.INVALID_INPUT)
_FILTER_REJECTION_CODE_VALUES = frozenset(code.value for code in _FILTER_REJECTION_CODES)


def _is_filter_rejection(error: EngineError) -> bool:
    if error.code in _FILTER_REJECTION_CODES:
        return True
    if error.code is APIErrorCode.SERVICE_ERROR:
        return isinstance(error.details, Mapping) and error.details.get("remote_code") in _FILTER_REJECTION_CODE_VALUES
    return False


def list_tracks(
    show: dict,
    config: dict,
    request: dict,
    ladder: dict | None = None,
    engine: SyncEngine | None = None,
    *,
    deadline: float | None = None,
) -> list[dict]:
    """The episode's tracks on the Service, nothing downloaded: one entry per part ([] when the Service has no such
    episode). For a quality ladder, the ranges and codecs of its steps are asked for: a Service lists only those; if an
    adapter refuses those filters with INVALID_PARAMETERS or INVALID_INPUT, retry once unfiltered."""
    eng = engine or current_coordinator().engine
    keep = {
        "profile",
        "proxy",
        "no_proxy",
        "cdm_type",
        "remote",
        "server",
        "service_params",
    }
    base = {k: v for k, v in request.items() if k in keep}
    asked = dict(base)
    if ladder:
        ranges = {step.get("range") or "" for step in ladder["steps"]}
        codecs = {step.get("codec") or "" for step in ladder["steps"]}
        listed = set(quality.RANGES) - {"HYBRID"} if "" in ranges else ranges
        if "HYBRID" in listed:  # not a track on the service: its DV and HDR10 tracks are
            listed = listed - {"HYBRID"} | {"DV", *quality.HDR_BASES}
        asked.setdefault("service_params", {})
        asked["range_"] = sorted(listed)
        asked["range_fallback"] = True
        if "" not in codecs:
            asked["vcodec"] = sorted(codecs)

    def _fetch(opts: dict, call_engine: SyncEngine) -> list[dict]:
        try:
            found = call_engine.catalogue.list_tracks(
                str(request["service"]),
                str(request["title_id"]),
                wanted=request["wanted"],
                options=opts,
            )
        except EngineError as e:
            if e.code is APIErrorCode.NO_CONTENT or NOT_LISTED.search(str(e)):
                return []
            raise
        return found.episodes

    try:
        return _fetch(asked, eng)
    except EngineError as e:
        if ladder and _is_filter_rejection(e):
            retry_eng = eng
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("No answer within search deadline") from None
                retry_eng = eng.with_timeout(remaining) if hasattr(eng, "with_timeout") else eng
            return _fetch(base, retry_eng)
        raise


def listed_once(
    show: dict,
    config: dict,
    request: dict,
    engine: SyncEngine | None = None,
    cached: list[dict] | None = None,
) -> Callable[[], list[dict]]:
    """The episode's tracks, asked of the Service once for an attempt (with its quality ladder's filters, when it
    has one): its language check and its ladder share them, one sign-in, not two. An error isn't kept: the next
    ask tries again, as a second listing did."""
    got: list[list[dict]] = [cached] if cached is not None else []

    def listing() -> list[dict]:
        if not got:
            got.append(list_tracks(show, config, request, ladder_of(show, config), engine))
        return got[0]

    return listing


def missing_language(tracks: dict[str, set[str]], wanted: dict[str, list[str]]) -> str | None:
    """The first kind (audio, subtitles) the tracks don't offer in an accepted language; None when all are there."""
    return next((kind for kind, accepted in wanted.items() if accepted and not speaks(tracks[kind], accepted)), None)


def tracks_on_service(
    show: dict,
    config: dict,
    request: dict,
    engine: SyncEngine | None = None,
    listing: Callable[[], list[dict]] | None = None,
) -> dict[str, set[str]] | None:
    """The audio and subtitle languages the service offers for the episode, nothing downloaded (forced subtitles,
    a few lines only, left out); None when it can't tell (an error, no answer): the download then goes on, checked
    once it is in. listing: the attempt's one listing (listed_once), shared with its quality ladder."""
    try:
        episodes = listing() if listing else list_tracks(show, config, request, engine=engine)
    except EngineError as e:
        if e.code is APIErrorCode.AUTH_FAILED:
            raise
        trace(f"tracks before the download: not told ({e})")
        return None
    if not episodes:
        return None
    langs = lambda kind: {
        str(t.get("language"))
        for ep in episodes
        for t in ep.get(kind) or []
        if t.get("language") and not t.get("forced")
    }
    return {"audio": langs("audio"), "subtitles": langs("subtitles")}


# Quality ladders: steps tried in order against the episode's video tracks; the first one a track fits is downloaded,
# nothing outside them. A step: a codec and a range (empty: any), a height from min to max (0: no limit), a highest
# bitrate in kbps (max_kbps, none when absent).
def ladders(config: dict) -> list[dict]:
    return config["quality_ladders"] if "quality_ladders" in config else quality.BUILTIN_LADDERS


def ladder_of(show: dict, config: dict) -> dict | None:
    """The series' ladder, else its service's, else the settings' one; "off" at a level: none. A download asked
    with its own codec and height (asked_video): one step of them, in place of the ladder's, its languages kept."""
    if "_before_manual" in show:
        before = {k: v for k, v in show.items() if k != "_before_manual"}
        before["ladder"] = show["_before_manual"]
        prior = ladder_of(before, config)
        if prior and "profile" in prior:
            return prior
    if asked := show.get("asked_video"):
        own = ladder_of({k: v for k, v in show.items() if k != "asked_video"}, config) or {}
        if "profile" in own:
            return own
        step = {
            "codec": asked.get("vcodec") or "",
            "range": "",
            "min": asked.get("quality") or 0,
            "max": asked.get("quality") or 0,
        }
        return {
            **own,
            "name": f"asked for this download ({quality.step_label(step)})",
            "steps": [step],
        }
    service_tag = show.get("service") or ""
    name = (
        show.get("ladder")
        or (((config.get("service_defaults") or {}).get(service_tag) or {}).get("ladder") if service_tag else "")
        or (config.get("settings") or {}).get("quality_ladder")
        or ""
    )
    return (
        profiles.resolve(next((lad for lad in ladders(config) if lad["name"] == name), None), config)
        if name != "off"
        else None
    )


def release_groups_stamp(show: dict, config: dict, season: int | None = None) -> str:
    """Stable stamp of effective release group tag(s) for upgrade caching."""
    if is_multi_source(show):
        pairs = []
        for src in sources.ordered_sources(show, config):
            page = season_page(src, season) if season is not None else src
            tag = release_group_of(page, config)[0]
            pairs.append([src["service"], str(src.get("title") or ""), tag])
        return json.dumps(pairs, sort_keys=True) if any(p[2] for p in pairs) else ""
    page = season_page(show, season) if season is not None else show
    return release_group_of(page, config)[0]


def series_ladder_of(show: dict, config: dict, season: int | None = None) -> dict | None:
    """Resolve the shared ladder using the service that carries each listing's requested season."""
    if season is not None:
        show = season_page(show, season)
    if show.get("asked_video") or show.get("ladder") or not is_multi_source(show):
        return ladder_of(show, config)
    settings_name = (config.get("settings") or {}).get("quality_ladder") or ""
    if settings_name and settings_name != "off":
        return ladder_of({"ladder": settings_name}, config)
    attached = sources.series_sources(show)
    resolved = [ladder_of(season_page(src, season) if season is not None else src, config) for src in attached]
    non_null = [lad for lad in resolved if lad is not None]
    if len(non_null) == len(attached) and non_null and len({lad["name"] for lad in non_null}) == 1:
        return non_null[0]
    return None


def episode_profiles(show: dict, config: dict, season: int | None = None) -> list[dict]:
    if not any("profile" in ladder for ladder in ladders(config)):
        return []
    shared = series_ladder_of(show, config, season)
    if shared and "profile" in shared:
        return [shared]
    current = season_page(show, season) if season is not None else show
    if current.get("ladder") == "off":
        return []
    return [
        ladder
        for source in sources.series_sources(show)
        if (ladder := ladder_of(season_page(source, season) if season is not None else source, config))
        and "profile" in ladder
    ]


def ladder_stamp(ladder: dict | None, show: dict, config: dict, generate_dv: bool | None = None) -> str:
    """What an Upgrades answer was judged by: the episode's ladder, its name and steps, and --generate-dv when a step is
    Hybrid (HDR10+ alone then fills it), and where it was asked: the service, the Downloader Per service picks for it, the
    title page and the series' numbering there. A kept answer is reused only while these are the same (#505, #572).
    generate_dv: the one its request was judged with; None reads the series' own now, to compare a kept answer with."""
    if not ladder:
        return ""
    hybrid = any(step.get("range") == "HYBRID" for step in ladder["steps"])
    if isinstance(show.get("sources"), (list, tuple)) and (ordered := sources.ordered_sources(show, config)):
        source_sig = []
        any_hybrid = hybrid
        for src in ordered:
            src_backend = configured_worker_for_service(src["service"], config) or (
                ((config.get("service_defaults") or {}).get(src["service"]) or {}).get("backend") or ""
            )
            src_numbering = str([src.get(k) for k in sources.SOURCE_NUMBERING_KEYS])
            src_pages = json.dumps(
                {str(k): v for k, v in (src.get("season_pages") or {}).items()},
                sort_keys=True,
                default=str,
            )
            eff_lad = ladder_of(src, config)
            if eff_lad is not None and any(step.get("range") == "HYBRID" for step in eff_lad["steps"]):
                any_hybrid = True
            src_lad_sig: object = (
                [eff_lad["name"], eff_lad if "profile" in eff_lad else eff_lad["steps"]]
                if eff_lad is not None
                else ["off", json.dumps(stacked(src, config)[0], sort_keys=True, default=str)]
            )
            source_sig.append(
                [
                    src["service"],
                    str(src.get("title")),
                    src_backend,
                    src_numbering,
                    src_pages,
                    src_lad_sig,
                ]
            )
        dv = any_hybrid and (
            any(generate_dv_of(src, config) for src in ordered) if generate_dv is None else generate_dv
        )
        judged = [
            ladder["name"],
            ladder if "profile" in ladder else ladder["steps"],
            source_sig,
            sources.effective_service_priority(show, config),
            sources.upgrade_by_service_priority_enabled(show, config),
            "season-tags-v2",
        ] + (["generate_dv"] if dv else [])
        return hashlib.sha1(json.dumps(judged, sort_keys=True).encode(), usedforsecurity=False).hexdigest()[:12]
    dv = hybrid and (generate_dv_of(show, config) if generate_dv is None else generate_dv)
    backend = configured_worker_for_service(show["service"], config) or (
        ((config.get("service_defaults") or {}).get(show["service"]) or {}).get("backend") or ""
    )
    judged = [
        ladder["name"],
        ladder if "profile" in ladder else ladder["steps"],
        show["service"],
        backend,
        str(show.get("title")),
        str([show.get(k) for k in FALLBACK_NUMBERING]),
    ] + (["generate_dv"] if dv else [])  # str: sort_keys refuses {1: 2, "3": 4}
    return hashlib.sha1(json.dumps(judged, sort_keys=True).encode(), usedforsecurity=False).hexdigest()[:12]


def generate_dv_of(show: dict, config: dict, *, engine: SyncEngine | None = None) -> bool:
    """--generate-dv for the series' downloads, as download_request sets it: its download options (series, then
    service, then every series), else the dl: in downstream.yaml. False when that can't be asked."""
    if is_multi_source(show) and not show.get("service"):
        return any(generate_dv_of(src, config) for src in sources.series_sources(show))
    try:
        dl = stacked(show, config)[0]
        for flag, value in dl.items():
            if options.name_of(flag) == "generate_dv" and value not in (None, ""):
                return bool(options.convert(value, "flag"))
        service_tag = show.get("service") or ""
        if not service_tag:
            return False
        if engine is not None:
            eng = engine
        else:
            worker = configured_worker_for_service(service_tag, config)
            eng = current_coordinator().resolve_engine(worker)
        return bool(options.from_dl_config(eng.system.config().dl, service_tag).get("generate_dv"))
    except (EngineError, requests.RequestException, ValueError):
        return False


def profile_page(page: dict, ladder: dict | None, config: dict) -> dict:
    """Score every source on the same scale, retaining that page's own compatibility limits."""
    if not ladder or "profile" not in ladder:
        return page
    if page.get("_season_override"):
        defaults = (config.get("service_defaults") or {}).get(page.get("service")) or {}
        name = page.get("_source_priority") or defaults.get("ladder")
        own = ladder_of({"ladder": name}, config) if name else None
    else:
        own = ladder_of(page, config)
    if own and own["name"] == ladder["name"]:
        return page
    return {
        **page,
        "ladder": ladder["name"],
        "_source_ladder": own,
        **({"_before_manual": ladder["name"]} if "_before_manual" in page else {}),
    }


def profile_source(show: dict, config: dict) -> dict:
    settings = config.get("settings") or {}
    return {
        **show,
        "_manual_profile": "_before_manual" in show,
        "audio_accept": []
        if show.get("_bypass_audio_accept")
        else show.get("audio_accept") or settings.get("audio_accept"),
        "subs_accept": []
        if show.get("_bypass_subs_accept")
        else show.get("subs_accept") or settings.get("subs_accept"),
    }


def apply_ladder(
    show: dict,
    config: dict,
    request: dict,
    engine: SyncEngine | None = None,
    listed_fallback: dict | None = None,
    listing: Callable[[], list[dict]] | None = None,
) -> int | None:
    """The series' quality ladder, resolved against the episode's real tracks: the first step that has one sets
    the quality, codec and range asked for. None does: the episode fails, nothing outside the ladder downloaded.
    The step taken, the service's best now. listing: the attempt's one listing (listed_once), shared."""
    ladder = ladder_of(show, config)
    if not ladder:
        return None
    if asked := show.get("asked_video"):  # asked for this download: Downloader is told even if the tracks can't be read
        request.update(
            **({"quality": [asked["quality"]]} if asked.get("quality") else {}),
            **({"vcodec": [asked["vcodec"]]} if asked.get("vcodec") else {}),
        )
    episodes = listing() if listing else list_tracks(show, config, request, ladder, engine)
    if not episodes and "profile" in ladder:
        raise ValueError("Cannot verify the tracks required by this profile")
    if not episodes:  # ponytail: not on the service (yet): the download finds nothing either, and says so as usual
        return None
    if "profile" in ladder:
        if show.get("_season_override"):
            show = profile_page(show, ladder, config)
        show = profile_source(show, config)
    return apply_ladder_tracks(show, request, ladder, episodes, listed_fallback)


class _WrongNumberError(ValueError):
    """Raised internally when a source's listing rejects an episode number without a replacement."""

    def __init__(self, why: str, notify_hint: str, card_hint: str) -> None:
        super().__init__(why)
        self.notify_hint = notify_hint
        self.card_hint = card_hint


def selection_for_series(show: dict, tvdb: int, coord: JobCoordinator, *, automatic: bool = False) -> dict:
    """Use the discovery cache for identities only. The episode check always reads fresh evidence."""
    if show.get("_selection") or not sources.managed(show):
        return show
    entry = (
        coord.series_availability(str(tvdb))
        if coord.series_availability
        else coord.state_db().get_cache_entry(state_db.AVAILABILITY_STORE, str(tvdb))
    )
    if not entry and not (
        automatic or coord.series_availability or show.get("managed") or show.get("excluded_services")
    ):
        return show
    rows = (entry or {}).get("services") or []
    result = sources.selection_show(show, rows)
    result["_unchecked"] = [
        (row["service"], "Needs Confirmation" if row.get("match") == "needs_confirmation" else "Check incomplete")
        for row in rows
        if row.get("service") not in (show.get("excluded_services") or ())
        and (row.get("status") in ("error", "needs_auth") or row.get("match") == "needs_confirmation")
    ]
    return result


def _listed_episode(page: dict, code: str, config: dict, engine: SyncEngine) -> list[dict]:
    listed = engine.catalogue.list_titles(
        page["service"], str(page["title"]), options=serve_params(page, config, engine)
    ).titles
    base, _, part = code.partition(".")
    return [
        item
        for item in listed
        if item.get("type") == "episode"
        and f"S{int(item.get('season') or 0):02}E{int(item.get('number') or 0):02}" == base
        and (not part or str(item.get("part")) == part)
    ]


def _keep_verified(coord: JobCoordinator, ep: dict, candidates: list[dict], probe_started: int) -> None:
    """Retain only display facts for checked episodes, never track payloads or account details."""
    tvdb = str(ep["series"]["tvdbId"])
    store = state_db.AVAILABILITY_STORE
    by_listing = {sources.listing_key(c["show"]): c for c in candidates}
    db = coord.state_db()
    with db.write() as conn:
        entry = db.get_cache_entry_in(conn, store, tvdb)
        if not entry:
            return
        changed = False
        started = entry.get("service_probe_started") or {}
        now = time.time_ns()
        for row in entry.get("services", ()):
            latest = started.get(row.get("service"), entry.get("probe_started"))
            if isinstance(latest, int) and probe_started < latest <= now:
                continue
            if not (candidate := by_listing.get(sources.listing_key(row))):
                continue
            code = candidate["service_sxxeyy"]
            season = str(int(code[1 : code.index("E")]))
            info = row.setdefault("seasons", {}).setdefault(season, {})
            info.setdefault("verified", {})[code] = quality.track_label(candidate["track"])
            info.setdefault("access", {})[code] = "eligible"
            row["status"] = "found"
            changed = True
        if changed:
            db.upsert_cache_entries_in(conn, store, {tvdb: entry}, updated_at=entry.get("checked"))


def _episode_rejection(page: dict, ep: dict, config: dict, code: str, listed: list, parts: list) -> str:
    for part in parts:
        title = part.get("title")
        if isinstance(title, Mapping) and "season" in title and "number" in title:
            if (
                str(title["season"]).zfill(2) != code[1 : code.index("E")]
                or str(title["number"]).zfill(2) != code.partition("E")[2].partition(".")[0]
            ):
                return "Needs Confirmation · Episode number differs"
    if page.get("_selection") or any(
        isinstance(item, Mapping) and item.get("availability") for part in parts for item in (part, part.get("title"))
    ):
        access = sources.checked_episode_access(listed, parts)
        if access != "eligible":
            return {
                "denied": "Access denied",
                "payment_required": "Payment required",
                "needs_confirmation": "Needs Confirmation · Episode access unknown",
            }[access]
    if not page.get("_selection"):
        return ""
    required = {
        "audio": accepted_audio(page, config, ep.get("series"))
        if page.get("audio_accept") or (config.get("settings") or {}).get("audio_accept")
        else [],
        "subtitles": accepted_subs(page, config),
    }
    for kind, languages in required.items():
        if languages and any(
            not speaks([t.get("language") for t in part.get(kind) or [] if not t.get("forced")], languages)
            for part in parts
        ):
            return f"Required {kind} unavailable"
    return ""


def _probe_and_rank_episode_sources(
    show: dict,
    ep: dict,
    config: dict,
    out: Path,
    *,
    target_service: str = "",
    strict_target: bool = False,
    numbering: Mapping[str, object] | None = None,
    saved_source_fn: Callable[[dict], dict] | None = None,
    run: EpisodeRun | None = None,
    manual: bool = False,
    coordinator: JobCoordinator | None = None,
) -> tuple[list[dict], list[tuple[dict, str, Exception]], list[str], bool]:
    """Probe each attached source for ``ep``.

    Returns ``(ranked_candidates, probe_errors, absent_services, all_probed_cleanly)``.
    """
    coord = current_coordinator(coordinator)
    probe_started = time.time_ns()
    priority_ordered = sources.ordered_sources(show, config)
    target = target_service.strip() if isinstance(target_service, str) else ""
    resolved_pairs = [
        (
            season_page(src, ep["seasonNumber"]),
            _page_with_numbering(src, ep["seasonNumber"], numbering, default_service=target),
        )
        for src in priority_ordered
    ]
    resolved_pairs = [
        (raw, page)
        for raw, page in resolved_pairs
        if page["service"] not in (show.get("excluded_services") or ())
        and (not show.get("_listing_id") or sources.listing_id(page) == show["_listing_id"])
    ]
    fallback_order = [p["service"] for _, p in resolved_pairs]
    if target and strict_target:
        ordered_pairs = [(raw_p, p) for raw_p, p in resolved_pairs if p["service"] == target]
    elif target and any(p["service"] == target for _, p in resolved_pairs):
        ordered_pairs = [(raw_p, p) for raw_p, p in resolved_pairs if p["service"] == target] + [
            (raw_p, p) for raw_p, p in resolved_pairs if p["service"] != target
        ]
    else:
        ordered_pairs = resolved_pairs
    series_ladder = series_ladder_of(show, config, ep["seasonNumber"])
    base_sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
    candidates: list[dict] = []
    probe_errors: list[tuple[dict, str, Exception]] = []
    absent_services: list[str] = []
    transient_probe_error = False
    for service, reason in show.get("_unchecked", ()):
        if (not target or target == service) and service not in fallback_order:
            probe_errors.append(({"service": service}, "", ValueError(reason)))
            transient_probe_error = True

    if strict_target and target and not ordered_pairs:
        probe_errors.append(
            ({"service": target}, "", ValueError("Selected source unavailable. Choose another listing."))
        )
    for raw_page, page in ordered_pairs:
        wrong_match: dict | None = None
        wrong_checked = False
        if page.get("programmes"):
            try:
                prog_inst = run.inst if isinstance(run, EpisodeRun) else None
                prog_match = (
                    programme_for(page, ep, config, manual, inst=prog_inst)
                    if prog_inst is not None
                    else programme_for(page, ep, config, manual)
                )
            except Unmatched:
                absent_services.append(page["service"])
                continue
            except (EngineError, JobFailed, ValueError, requests.RequestException) as err:
                if isinstance(err, JobFailed) and err.status == "cancelled":
                    raise
                transient_probe_error = True
                probe_errors.append((page, "", err))
                continue
            page = {**page, "title": prog_match["title"]}
            ep_code: str | None = prog_match["code"]
        else:
            ep_code = service_episode(page, ep["seasonNumber"], ep["episodeNumber"])
        if not ep_code:
            continue
        orig_ep_code = ep_code
        if (
            not page.get("programmes")
            and len(combined_numbers(page, ep["seasonNumber"], ep["episodeNumber"])) == 1
            and int(page.get("parts") or 0) <= 1
            and base_sxxeyy not in (page.get("episode_map") or {})
        ):
            saved_page = saved_source_fn(page) if saved_source_fn is not None else raw_page
            page_num_override = _numbering_applies_to_source(
                numbering, page, default_service=target
            ) and numbering_overrides(saved_page, numbering, ep, default_service=target)
            if not page_num_override:
                wrong = wrong_number(page, ep, ep_code, run)
                wrong_checked = True
                if wrong is not None:
                    if not wrong.get("service"):
                        if wrong.get("untrusted"):
                            why = f"{page['service']}'s listing does not match this series' titles"
                            notify_hint = "Check this series' page and Numbering, then try again."
                            card_hint = "Check this series' page and Numbering, then try again"
                        else:
                            why = f"{ep_code} on {page['service']} is another episode, by its title"
                            notify_hint = "Check its Numbering, then try again."
                            card_hint = "Check this series' Numbering (its episode table), then try again"
                        probe_errors.append((page, ep_code, _WrongNumberError(why, notify_hint, card_hint)))
                        continue
                    ep_code = wrong["service"]
                    wrong_match = wrong
        page = profile_page(page, series_ladder, config)
        src_ladder = ladder_of(page, config)
        try:
            backend_name, active_engine = resolve_worker(page["service"], config, coordinator=coord)
            req = download_request(page, config, ep_code, out, active_engine)
            if backend_name:
                req["output_dir"] = seen_by_worker(backend_name, out, coord)
        except (EngineError, JobFailed, ValueError, requests.RequestException) as err:
            if isinstance(err, JobFailed) and err.status == "cancelled":
                raise
            transient_probe_error = True
            probe_errors.append((page, ep_code, err))
            continue

        if req.get("remote") and (page.get("_selection") or src_ladder and "profile" in src_ladder):
            probe_errors.append((page, ep_code, ValueError("Cannot verify remote tracks")))
            continue
        if req.get("remote"):
            transient_probe_error = True
            candidates.append(
                {
                    "service": page["service"],
                    "show": page,
                    "service_sxxeyy": ep_code,
                    "orig_sxxeyy": orig_ep_code,
                    **({"wrong_match": wrong_match} if wrong_match is not None else {}),
                    **({"wrong_checked": True} if wrong_checked else {}),
                    "cached_parts": None,
                    "step": None,
                    "ladder_step": None,
                    "track": None,
                    "ladder": src_ladder,
                    "generate_dv": bool(req.get("generate_dv")),
                }
            )
            continue

        listed = []
        try:
            if page.get("_selection") and not page.get("programmes"):
                listed = _listed_episode(page, ep_code, config, active_engine)
                if not listed:
                    absent_services.append(page["service"])
                    continue
                access = sources.episode_access(listed)
                if access in ("denied", "payment_required"):
                    reason = "Access denied" if access == "denied" else "Payment required"
                    probe_errors.append((page, ep_code, ValueError(reason)))
                    continue
            parts = list_tracks(page, config, req, src_ladder, active_engine)
        except (EngineError, JobFailed, TypeError, ValueError, OSError, requests.RequestException) as err:
            if isinstance(err, JobFailed) and err.status == "cancelled":
                raise
            transient_probe_error = True
            probe_errors.append((page, ep_code, err))
            continue

        title_match: dict | None = None
        if (
            not parts
            and not page.get("_selection")
            and find_by_title is not None
            and not page.get("programmes")
            and int(page.get("parts") or 0) <= 1
            and (found_alt := by_title(page, ep, ep_code, run))
        ):
            alt_code = found_alt.get("service")
            if alt_code and alt_code != ep_code:
                try:
                    alt_req = download_request(page, config, alt_code, out, active_engine)
                    if backend_name:
                        alt_req["output_dir"] = seen_by_worker(backend_name, out, coord)
                    parts = list_tracks(page, config, alt_req, src_ladder, active_engine)
                except (EngineError, JobFailed, ValueError, requests.RequestException) as err:
                    if isinstance(err, JobFailed) and err.status == "cancelled":
                        raise
                    transient_probe_error = True
                    probe_errors.append((page, alt_code, err))
                    continue
                if parts:
                    ep_code, req, title_match = alt_code, alt_req, found_alt

        if not parts:
            absent_services.append(page["service"])
            continue

        if reason := _episode_rejection(page, ep, config, ep_code, listed, parts):
            probe_errors.append((page, ep_code, ValueError(reason)))
            continue
        gen_dv = bool(req.get("generate_dv"))
        step: int | None = None
        track: dict | None = None
        decision = None
        if src_ladder and "profile" in src_ladder:
            choice = profiles.select(src_ladder, page["service"], parts, req, profile_source(page, config))
            if choice.reasons:
                probe_errors.append((page, ep_code, ValueError(", ".join(choice.reasons))))
                continue
            step, track, decision = choice.tier, choice.parts[0]["video"], choice.public(page["title"])
        elif src_ladder is not None:
            climbed = quality.climb(src_ladder, parts, gen_dv)
            if climbed is None:
                if page.get("_selection"):
                    have = quality.best_video_track(parts)
                    message = f"{quality.eq_height(have)}p · Below minimum" if have else "Check incomplete"
                    probe_errors.append((page, ep_code, ValueError(message)))
                    continue
                blind = quality.blind_step(src_ladder, parts, None)
                if blind is None:
                    have = sorted({quality.track_label(t) for p in parts for t in (p.get("video") or [])})
                    probe_errors.append(
                        (
                            page,
                            ep_code,
                            ValueError(
                                f"None of the quality ladder {src_ladder['name']}'s steps is on {page['service']} "
                                f"(it has {', '.join(have) or 'no video'})"
                            ),
                        )
                    )
                    continue
                step = blind[0]
                track = None
            else:
                step, track = climbed
                if series_ladder is not None and src_ladder["name"] != series_ladder["name"]:
                    mapped = quality.map_tracks_to_ladder(
                        series_ladder,
                        parts,
                        gen_dv,
                        source_step=src_ladder["steps"][step - 1],
                        selected_track=track,
                        req=req,
                    )
                    if mapped is not None:
                        step, track = mapped
                    else:
                        step = None
        else:
            filtered_parts = quality.filter_parts_for_request(parts, req)
            track = quality.best_video_track(filtered_parts)
            if series_ladder is not None:
                mapped = quality.map_tracks_to_ladder(series_ladder, filtered_parts, gen_dv)
                if mapped is not None:
                    step, track = mapped
                else:
                    step = None

        if page.get("_selection") and (not track or series_ladder and not step):
            probe_errors.append((page, ep_code, ValueError("No acceptable video")))
            continue
        candidates.append(
            {
                "service": page["service"],
                "show": page,
                "service_sxxeyy": ep_code,
                "orig_sxxeyy": orig_ep_code,
                **({"title_match": title_match} if title_match is not None else {}),
                **({"wrong_match": wrong_match} if wrong_match is not None else {}),
                **({"wrong_checked": True} if wrong_checked else {}),
                "cached_parts": parts,
                **({"decision": decision} if decision else {}),
                "step": step,
                "ladder_step": step,
                "track": track,
                "ladder": src_ladder,
                "generate_dv": gen_dv,
            }
        )

    ranked = sources.rank_candidates(
        candidates,
        ladder=series_ladder,
        show=show,
        config=config,
        fallback_order=fallback_order,
    )
    if target and not strict_target:
        preferred = [c for c in ranked if c["service"] == target]
        if preferred:
            ranked = preferred + [c for c in ranked if c["service"] != target]
    if show.get("_selection") and ranked:
        with contextlib.suppress(OSError):
            _keep_verified(coord, ep, ranked, probe_started)
    all_probed_cleanly = (not transient_probe_error) and (len(ordered_pairs) == len(resolved_pairs))
    return ranked, probe_errors, absent_services, all_probed_cleanly


def rank_episode_sources(
    show: dict,
    ep: dict,
    config: dict,
    out: Path,
    *,
    target_service: str = "",
    strict_target: bool = False,
    numbering: Mapping[str, object] | None = None,
    run: EpisodeRun | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """Rank attached streaming sources for ``ep``: quality ladder step first, then service priority."""
    ranked, _, _, _ = _probe_and_rank_episode_sources(
        show,
        ep,
        config,
        out,
        target_service=target_service,
        strict_target=strict_target,
        numbering=numbering,
        run=run,
        coordinator=coordinator,
    )
    return ranked


_DEFAULT_RANK_EPISODE_SOURCES = rank_episode_sources


def missing_video_codec(error: JobFailed | EngineError) -> bool:
    """A single title with a missing codec ends as a download error in the embedded worker."""
    code = getattr(error, "error_code", "")
    return code == "TRACK_NOT_FOUND" or (
        code == "DOWNLOAD_ERROR" and bool(re.search(r"There's no [A-Za-z0-9_., -]+ Video Track[.]{3}", str(error)))
    )


def apply_ladder_tracks(
    show: dict, request: dict, ladder: dict, episodes: list, listed_fallback: dict | None = None
) -> int:
    if "profile" in ladder:
        choice = profiles.select(ladder, show["service"], episodes, request, show)
        if choice.reasons or not choice.tier:
            raise ValueError(", ".join(choice.reasons))
        if (
            show.get("_profile_stamp")
            and choice.public(request.get("title_id") or show.get("title"))["stamp"] != show["_profile_stamp"]
        ):
            raise ValueError("Selected tracks changed. Review this download again.")
        if "_upgrade_file" in show:
            current = profiles.disk(ladder, show["_upgrade_file"])
            if not profiles.compare(ladder, current, choice.public())["upgrade"]:
                raise ValueError("This movie no longer qualifies for an upgrade. Search again.")
        for key in (
            _MANUAL_TRACK_YAML_KEYS
            - {"no_chapters", "require_video", "require_audio", "require_subs", "audio_description_only", "sdh_mode"}
        ) | {"generate_dv", "best_available", "range_fallback", "range_priority", "acodec_priority", "vcodec_priority"}:
            request.pop(key, None)
        request.update(choice.options)
        return choice.tier
    found = quality.climb(ladder, episodes, bool(request.get("generate_dv")))
    blind = quality.blind_step(ladder, episodes, found)
    if blind and found and listed_fallback is not None:
        listed_fallback.update(request)
        apply_ladder_tracks(show, listed_fallback, {**ladder, "blind": False}, episodes)
    if not found and not blind:
        have = sorted({quality.track_label(t) for ep in episodes for t in ep.get("video") or []})
        raise ValueError(
            f"None of the quality ladder {ladder['name']}'s steps is on {show['service']} (it has {', '.join(have) or 'no video'})"
        )
    # the ladder picks the video: a --vbitrate(-range) of the options would only keep its track out; its step's own cap does
    request.pop("vbitrate", None)
    request.pop("vbitrate_range", None)
    if blind:  # only the video is a guess: the languages below are picked from the listing as for any step
        number, step = blind
        request.update(
            vcodec=[step["codec"]],
            **({"quality": [step.get("max") or step["min"]]} if step.get("max") or step.get("min") else {}),
            **({"range": [step["range"]]} if step.get("range") and not request.get("range") else {}),
            **({"vbitrate_range": f"0-{step['max_kbps']}"} if step.get("max_kbps") else {}),
        )
        trace(
            f"quality ladder {ladder['name']}: step {number} ({quality.step_label(step)}) is not listed by {show['service']}: tried anyway"
        )
    else:
        assert found is not None
        number, track = found
        if cap := ladder["steps"][number - 1].get("max_kbps"):
            request["vbitrate_range"] = f"0-{cap}"
        # its own height: Downloader's --quality takes a track by it exactly (its 16:9 class may be no exact match there)
        # a --range the series or its service ask for themselves (HYBRID: DV merged onto HDR10) is kept, not the track's
        request.update(
            quality=[int(track.get("height") or 0) or quality.eq_height(track)],
            vcodec=[track["codec"]],
            **(
                {
                    "range": [
                        ladder["steps"][number - 1]["range"]
                        if ladder["steps"][number - 1].get("range") == "HYBRID"
                        else track["range"]
                    ]
                }
                if track.get("range") and not request.get("range")
                else {}
            ),
        )
        trace(
            f"quality ladder {ladder['name']}: step {number} ({quality.step_label(ladder['steps'][number - 1])}), {quality.track_label(track)}"
        )
    # its language order picks among the episode's tracks, unless the series or its service ask for languages themselves
    for key, kind, asked in (
        ("a_lang", "audio", ("lang", "a_lang", "require_audio")),
        ("s_lang", "subtitles", ("s_lang", "require_subs")),
    ):
        # one every part has: a language one part lacks would stop the download of that part
        common = quality.common_language(ladder.get(kind) or [], [ep.get(kind) or [] for ep in episodes])
        if (
            ladder.get(kind)
            and not any(request.get(k) for k in asked)
            and common
            and (lang := quality.first_language([common], episodes[0].get(kind) or []))
        ):
            request[key] = [lang]
            trace(f"quality ladder {ladder['name']}: {kind} in {lang}")
    # subtitles asked for (s_lang, e.g. from downstream.yaml's dl:) the episode lacks: Downloader would stop the download;
    # it goes on with those it has, or none, unless they are required (by mj23au, #16)
    have = {base_lang(t.get("language") or "") for ep in episodes for t in ep.get("subtitles") or []}
    missing = {
        base_lang(w)
        for w in request.get("s_lang") or []
        if str(w) not in ("all", "orig") and not str(w).startswith("-")
    } - have
    if missing and (fixed := subs_dropped(request, missing)):
        request.clear()
        request.update(fixed)
        trace(f"no {', '.join(sorted(missing))} subtitles on {show['service']}: downloading {subs_what(fixed)}")
    return number


def drop_upgrade_find(name: str, tvdb, sxxeyy) -> None:
    """Take an episode off Activity, Upgrades once a download has replaced its file, for good: not worked out later
    from the history, which forgets it once pruned (by mj23au)."""
    coord = current_coordinator()
    filename = f"upgrades_found-{name}.json" if name else "upgrades_found.json"
    path = coord.data_path(filename)
    with coord.upgrades_lock:
        found = read_json(path, {})
        items = found.get("items") or []
        kept = [i for i in items if not (i.get("tvdbId") == tvdb and i.get("sxxeyy") == sxxeyy)]
        if len(kept) != len(items):
            write_atomic(path, json.dumps({**found, "items": kept}))


def note_download_answer(
    episode_id: int,
    show: dict,
    config: dict,
    generate_dv: bool,
    *,
    target: list | None = None,
    targets: list | None = None,
    season: int | None = None,
    inst: Mapping | None = None,
) -> None:
    """The service's best, just read for this download, kept as the episode's Upgrades answer: the file it brings is
    not asked about again for upgrade_recheck_days. Taken by the first file Sonarr adds after it (by mj23au).
    generate_dv: its request's, the one apply_ladder judged it with."""
    coord = current_coordinator()
    name = _inst_name(inst)
    filename = f"upgrades_seen-{name}.json" if name else "upgrades_seen.json"
    path = coord.data_path(filename)
    ours = release_groups_stamp(show, config, season) if coord.settings().get("upgrade_other_groups") else ""
    ladder = series_ladder_of(show, config) if is_multi_source(show) else ladder_of(show, config)
    norm_targets = sources.canonical_upgrade_targets(targets) if targets is not None else None
    with coord.upgrades_lock:
        seen = read_json(path, {})
        seen[str(episode_id)] = {
            "checked": datetime.now(timezone.utc).isoformat(),
            "file": None,
            "item": None,
            "groups": ours,
            "ladder": ladder_stamp(ladder, show, config, generate_dv),
            "download": True,
            **({"target": target} if target is not None else {}),
            **({"targets": norm_targets} if norm_targets is not None else {}),
        }
        write_atomic(path, json.dumps(seen))


def forget_download_answer(episode_id: int, *, inst: Mapping | None = None) -> None:
    """A download's answer still waiting for its file, dropped: Sonarr's next file is not the one it brings (#570)."""
    coord = current_coordinator()
    name = _inst_name(inst)
    filename = f"upgrades_seen-{name}.json" if name else "upgrades_seen.json"
    path = coord.data_path(filename)
    with coord.upgrades_lock:
        seen = read_json(path, {})
        if (seen.get(str(episode_id)) or {}).get("download"):
            del seen[str(episode_id)]
            write_atomic(path, json.dumps(seen))


def mkvmerge_info(path: Path) -> dict:
    """What `mkvmerge -J` says of a file ({} when it can't tell; a timeout raises, never read as no tracks)."""
    info = mkv_run(
        ["mkvmerge", "-J", str(path)],
        MKV_READ_TIMEOUT,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(info.stdout or "{}")


def mkv_tracks(path: Path) -> list[dict]:
    """A file's tracks, as mkvmerge reads them (their id, type and properties)."""
    return mkvmerge_info(path).get("tracks") or []


def audio_languages(path: Path, kind: str = "audio") -> set[str]:
    """The languages of a file's audio (or subtitles: forced ones left out), as mkvmerge reads them."""
    found = set()
    for t in mkv_tracks(path):
        if t.get("type") == kind and not (t.get("properties") or {}).get("forced_track"):
            props = t.get("properties") or {}
            for code in (props.get("language_ietf"), props.get("language")):
                if code:
                    found.add(code.split("-")[0].lower())
    return found


def check_audio(out: Path, accepted: list[str], proof: bool = False) -> None:
    """Refuse a download with none of the accepted audio languages: a VO-only file in the library is
    worse than no file (best_available lets downloader take what there is). With proof (a file replaced for
    a language asked), a download must show one: untagged or not an MKV, it is refused too."""
    if not accepted:
        trace("audio: no language asked for, not checked")
        return
    for f in videos_in(out) if proof else out.rglob("*.mkv"):
        langs = audio_languages(f) if f.suffix.lower() == ".mkv" else set()
        trace(f"audio of {f.name}: {', '.join(sorted(langs)) or 'no language tag'} (accepted: {', '.join(accepted)})")
        if (langs or proof) and not speaks(langs, accepted):  # a file without language tags says nothing either way
            raise RuntimeError(
                f"No {' or '.join(accepted)} audio in the download (it has {', '.join(sorted(langs)) or 'no language tag'}): not imported"
            )


def check_subs(out: Path, accepted: list[str]) -> None:
    """Refuse a download with none of the accepted subtitle languages (forced ones do not count)."""
    if not accepted:
        return
    for f in out.rglob("*.mkv"):
        langs = audio_languages(f, "subtitles")
        trace(f"subtitles of {f.name}: {', '.join(sorted(langs)) or 'none'} (accepted: {', '.join(accepted)})")
        if not speaks(langs, accepted):
            raise RuntimeError(
                f"No {' or '.join(accepted)} subtitles in the download (it has {', '.join(sorted(langs)) or 'none'}): not imported"
            )


class Missing(Exception):
    """The service has the episode, in none of the audio (or subtitle) languages accepted."""

    def __init__(self, kind: str, accepted: list[str], found: set[str]):
        super().__init__(kind)
        self.kind, self.accepted, self.found = kind, accepted, found


class Kept(Exception):
    """Sonarr keeps the file it has: the download is no better."""


class FileChanged(Kept):
    """Sonarr keeps the file it has: it is not the one the Replace was checked against (#570)."""


def sonarr_get(
    path: str,
    *,
    connection: tuple[str, dict[str, str]] | None = None,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
    **params,
):
    coord = current_coordinator(coordinator)
    if connection is not None:
        url, headers = connection
        target = SonarrTarget(url=url, api_key=str(headers.get("X-Api-Key", "")), name=_inst_name(inst))
    else:
        target = sonarr_target(inst, coordinator=coord)
    return coord.sonarr.get(target, path, **params)


_DEFAULT_SONARR_GET = sonarr_get


class _LegacySonarrBridge:
    """Routes default-coordinator reads through monkeypatched sync.sonarr_get/sonarr_series in unmigrated tests."""

    def __init__(self, inner: HttpSonarrClient, *, get_patched: bool, series_patched: bool) -> None:
        self._inner = inner
        self._get_patched = get_patched
        self._series_patched = series_patched

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def _call_legacy_series(self, wanted: Collection[int], max_age: float) -> dict[int, dict]:
        wanted_set = set(wanted)
        if max_age != 3600:
            try:
                sig = inspect.signature(sonarr_series)
                if "keep" in sig.parameters or len(sig.parameters) >= 2:
                    return sonarr_series(wanted_set, max_age)
            except (TypeError, ValueError):
                pass
        return sonarr_series(wanted_set)

    def series_by_tvdb(
        self,
        target: SonarrTarget,
        wanted: Collection[int] = (),
        *,
        max_age: float = 3600.0,
        miss_retry: float = 60.0,
        target_resolver=None,
    ) -> dict[int, dict]:
        if self._series_patched:
            return self._call_legacy_series(wanted, max_age)
        if self._get_patched:
            return self._inner._cache.series_by_tvdb(
                target,
                lambda _t: sonarr_get("series"),
                wanted=wanted,
                max_age=max_age,
                miss_retry=miss_retry,
                target_resolver=target_resolver,
            )
        return self._inner.series_by_tvdb(
            target, wanted, max_age=max_age, miss_retry=miss_retry, target_resolver=target_resolver
        )

    def series_list(self, target: SonarrTarget, *, max_age: float = 30.0) -> list[dict]:
        if self._get_patched:
            return self._inner._cache.series_list(target, lambda _t: sonarr_get("series"), max_age=max_age)
        return self._inner.series_list(target, max_age=max_age)

    def series(self, target: SonarrTarget, series_id: int) -> dict:
        if self._get_patched:
            return sonarr_get(f"series/{int(series_id)}")
        return self._inner.series(target, series_id)

    def series_lookup(self, target: SonarrTarget, *, tvdb_id: int) -> list[dict]:
        if self._get_patched:
            return sonarr_get("series", tvdbId=int(tvdb_id))
        return self._inner.series_lookup(target, tvdb_id=tvdb_id)

    def episodes(
        self,
        target: SonarrTarget,
        *,
        series_id=None,
        episode_ids=None,
        include_subresources=None,
    ) -> list[dict]:
        if not self._get_patched:
            return self._inner.episodes(
                target,
                series_id=series_id,
                episode_ids=episode_ids,
                include_subresources=include_subresources,
            )
        base: dict = {}
        if series_id is not None:
            base["seriesId"] = series_id
        if include_subresources is not None:
            base["includeSubresources"] = include_subresources
        if episode_ids is not None:
            ids = list(episode_ids)
            if not ids:
                return []
            if len(ids) > SONARR_IDS_PER_REQUEST:
                return [
                    ep
                    for start in range(0, len(ids), SONARR_IDS_PER_REQUEST)
                    for ep in sonarr_get("episode", episodeIds=ids[start : start + SONARR_IDS_PER_REQUEST], **base)
                ]
            base["episodeIds"] = ids
        return sonarr_get("episode", **base)

    def episode(self, target: SonarrTarget, episode_id: int) -> dict:
        if self._get_patched:
            return sonarr_get(f"episode/{int(episode_id)}")
        return self._inner.episode(target, episode_id)

    def episode_files(self, target: SonarrTarget, series_id: int) -> list[dict]:
        if self._get_patched:
            return sonarr_get("episodefile", seriesId=int(series_id))
        return self._inner.episode_files(target, series_id)

    def episode_file(self, target: SonarrTarget, file_id: int) -> dict:
        if self._get_patched:
            return sonarr_get(f"episodefile/{int(file_id)}")
        return self._inner.episode_file(target, file_id)

    def calendar(
        self,
        target: SonarrTarget,
        start,
        end,
        *,
        include_unmonitored=None,
        include_subresources: str = "series",
        timeout: float = SONARR_READ_TIMEOUT,
    ) -> list[dict]:
        if not self._get_patched:
            return self._inner.calendar(
                target,
                start,
                end,
                include_unmonitored=include_unmonitored,
                include_subresources=include_subresources,
                timeout=timeout,
            )
        params: dict = {
            "start": start.isoformat() if isinstance(start, datetime) else start,
            "end": end.isoformat() if isinstance(end, datetime) else end,
            "includeSubresources": include_subresources,
        }
        if include_unmonitored is not None:
            params["includeUnmonitored"] = "true" if include_unmonitored else "false"
        return sonarr_get("calendar", **params)

    def root_folders(self, target: SonarrTarget) -> list[dict]:
        if self._get_patched:
            return sonarr_get("rootfolder")
        return self._inner.root_folders(target)

    def quality_profile(self, target: SonarrTarget, profile_id: int) -> dict:
        if self._get_patched:
            return sonarr_get(f"qualityprofile/{int(profile_id)}")
        return self._inner.quality_profile(target, profile_id)

    def languages(self, target: SonarrTarget) -> list[dict]:
        if self._get_patched:
            return sonarr_get("language")
        return self._inner.languages(target)

    def filesystem(self, target: SonarrTarget, path: str) -> dict:
        if self._get_patched:
            from urllib.parse import urlencode

            return sonarr_get(
                f"filesystem?{urlencode({'path': path})}",
                includeFiles="false",
                allowFoldersWithoutTrailingSlashes="true",
            )
        return self._inner.filesystem(target, path)

    def manual_import_candidates(self, target: SonarrTarget, folder: str) -> list[dict]:
        if self._get_patched:
            return sonarr_get("manualimport", folder=folder, filterExistingFiles="false")
        return self._inner.manual_import_candidates(target, folder)

    def command(self, target: SonarrTarget, command_id: int) -> dict:
        if self._get_patched:
            return sonarr_get(f"command/{int(command_id)}")
        return self._inner.command(target, command_id)

    def get(self, target: SonarrTarget, path: str, *, timeout: float = SONARR_READ_TIMEOUT, **params):
        if self._get_patched:
            return sonarr_get(path, **params)
        return self._inner.get(target, path, timeout=timeout, **params)


def _sonarr_client(coordinator: JobCoordinator | None = None) -> SonarrClient:
    return current_coordinator(coordinator).sonarr_client()


def quality_ranks(profile: dict) -> dict[int, int]:
    """Quality id -> rank in the series' profile, lowest first; a group shares one rank."""
    ranks = {}
    for rank, item in enumerate(profile["items"]):
        for qual in [item.get("quality")] + [sub.get("quality") for sub in item.get("items") or []]:
            if qual:
                ranks[qual["id"]] = rank
    return ranks


def better_than_library(
    ep: dict,
    candidate: dict,
    *,
    fills_gap: bool = False,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> tuple[bool, str]:
    """Whether the download beats the episode's file, as the series' quality profile ranks them."""
    coord = current_coordinator(coordinator)
    client = _sonarr_client(coord)
    target = sonarr_target(inst, coordinator=coord)
    existing = client.episode_file(target, ep["episodeFileId"])
    ranks = quality_ranks(client.quality_profile(target, ep["series"]["qualityProfileId"]))
    new_q, old_q = candidate["quality"]["quality"], existing["quality"]["quality"]
    new_key = (ranks.get(new_q["id"], -1), candidate.get("customFormatScore") or 0)
    old_key = (ranks.get(old_q["id"], -1), existing.get("customFormatScore") or 0)
    why = f"the library has {old_q['name']} (score {old_key[1]}), the download is {new_q['name']} (score {new_key[1]})"
    # A combined file can fill a missing episode at the same known quality without a downgrade.
    equal = new_q["id"] == old_q["id"] and new_key == old_key and new_key[0] >= 0
    return new_key > old_key or (fills_gap and equal), why


def import_episode(
    ep: dict,
    out: Path,
    replace: bool = False,
    *,
    covered: list[dict] | None = None,
    replace_all: bool = False,
    verify_ownership: Callable[[], None] | None = None,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> None:
    """Import by series and episode id: Sonarr need not recognise the file name.

    An episode that already has a file is only replaced by a better one, unless
    `replace` says so. Sonarr's manual import would replace it whatever its quality.
    """
    coord = current_coordinator(coordinator)
    client = _sonarr_client(coord)
    target = sonarr_target(inst, coordinator=coord)
    inst_dict = inst if isinstance(inst, Mapping) else None
    folder = seen_by("sonarr_downloads", out, inst=inst_dict)
    # No seriesId here: with one, Sonarr lists the series' library folder instead of this one.
    inside = folder.replace("\\", "/") + "/"
    candidates = [
        c for c in client.manual_import_candidates(target, folder) if c["path"].replace("\\", "/").startswith(inside)
    ]
    if not candidates:
        raise RuntimeError(f"Sonarr sees no video file in {folder}")
    if len(candidates) > 1:  # one episode is one file: the quality check could not vouch for the others
        raise RuntimeError(f"Sonarr sees {len(candidates)} video files in {folder}, for one episode: nothing imported")
    for c in candidates:
        rejected = "; ".join(r.get("message") or "" for r in c.get("rejections") or [])
        trace(
            f"Sonarr sees {Path(c['path']).name}: {c['quality']['quality']['name']}"
            + (f" (rejections: {rejected})" if rejected else "")
        )
    group = covered or [ep]
    ids = [member["id"] for member in group]
    if (
        ep["id"] not in ids
        or len(set(ids)) != len(ids)
        or any(member["seriesId"] != ep["seriesId"] for member in group)
    ):
        raise ValueError("Invalid combined episode IDs")
    files = [
        {
            "path": c["path"],
            "seriesId": ep["seriesId"],
            "episodeIds": ids,
            "quality": c["quality"],
            "languages": c["languages"],
            "releaseGroup": c.get("releaseGroup"),
        }
        for c in candidates
    ]
    # One import at a time per Sonarr: several big files moved at once make it answer too late (by mj23au, #10);
    # the downloads still run side by side
    with IMPORT_LOCKS.setdefault(target.url, threading.Lock()):
        if verify_ownership is not None:
            verify_ownership()
        elif isinstance(active_run := getattr(current, "run", None), EpisodeRun):
            active_run.verify_ownership()
        # The library may have changed while another import held this instance's lock.
        before = {}
        for member in group:
            now = client.episode(target, member["id"])
            old = now.get("episodeFileId") if now.get("hasFile") else None
            before[member["id"]] = old
            member.update(hasFile=now.get("hasFile"), episodeFileId=now.get("episodeFileId"))
            if replace and (checked := member.get("checkedFileId")) and old and old != checked:
                raise FileChanged("Sonarr imported another file for this episode while the replacement downloaded")
        fills_gap = len(group) > 1 and None in before.values()
        for member in group:
            if before[member["id"]] and (
                not replace or (not replace_all and member["id"] != ep["id"] and not member.get("checkedFileId"))
            ):
                better, why = better_than_library(
                    member, candidates[0], fills_gap=fills_gap, inst=target, coordinator=coord
                )
                trace(f"{'better' if better else 'not better'}: {why}")
                if not better:
                    raise Kept(why)
        old_file = before[ep["id"]]
        for round_ in (
            1,
            2,
        ):  # once more when Sonarr said it imported but moved nothing (by mj23au, #10)
            command_body: dict | None = None
            for attempt in range(1, IMPORT_ASKS + 1):
                if verify_ownership is not None:
                    verify_ownership()
                elif isinstance(active_run := getattr(current, "run", None), EpisodeRun):
                    active_run.verify_ownership()
                try:
                    command_body = client.manual_import(
                        target,
                        files,
                        import_mode="move",
                        timeout=SONARR_READ_TIMEOUT,  # as long as its reads
                    )
                except (requests.Timeout, requests.ConnectionError) as e:
                    # It may have taken it and imported all the same: the episode's file says, before asking again
                    time.sleep(IMPORT_RETRY_WAIT)
                    if imported_file(before, settle_polls=IMPORT_SETTLE_POLLS, inst=target, coordinator=coord):
                        trace(
                            f"Sonarr did not answer the import ({type(e).__name__}), but the episode has its new file: imported"
                        )
                        return
                    if attempt == IMPORT_ASKS:
                        raise RuntimeError(
                            f"Sonarr did not answer the import {IMPORT_ASKS} times ({no_credentials(str(e))})"
                        ) from e
                    trace(
                        f"Sonarr did not answer the import ({type(e).__name__}): asked again ({attempt + 1} of {IMPORT_ASKS})"
                    )
                    continue
                except requests.HTTPError as e:
                    status_code = getattr(e.response, "status_code", None)
                    # Sonarr refused it (500: "database is locked" while it is busy; by mj23au, #10): StartCommand queued
                    # nothing, so asking again cannot import twice
                    if status_code is not None and status_code >= 500 and attempt < IMPORT_ASKS:
                        trace(
                            f"Sonarr refused the import ({status_code}): asked again ({attempt + 1} of {IMPORT_ASKS})"
                        )
                        time.sleep(IMPORT_RETRY_WAIT)
                        continue
                    raise
                break
            command_id = (command_body or {}).get("id")
            trace(
                f"Sonarr's import asked (command {command_id}), moving {len(files)} file{'s' if len(files) != 1 else ''}{', replacing its file' if replace else ''}"
            )
            wait_kw: dict = {"inst": target} if inst is not None else {}
            try:
                with on_coordinator(coord):
                    if len(group) > 1:
                        wait_for_import(
                            ep,
                            command_id,
                            old_file,
                            before=before,
                            settle_polls=IMPORT_SETTLE_POLLS,
                            **wait_kw,
                        )
                    else:
                        wait_for_import(ep, command_id, old_file, **wait_kw)
                return
            except NoNewFile:
                # Its database locked mid-import: the command ends "completed", the file is still here and the
                # episode keeps its old one. Asked again a minute later; it cannot import twice what it never moved
                if round_ == 2 or not videos_in(out):
                    raise
                trace(
                    'Sonarr said the import was done but moved nothing (its log may say "database is locked"): asked again'
                )
                time.sleep(IMPORT_RETRY_WAIT)


IMPORT_WAIT, IMPORT_POLL = 300, 3  # seconds
IMPORT_SETTLE_POLLS = 5  # bounded re-polls on timeout when Sonarr updated only part of a combined group so far
IMPORT_ASKS, IMPORT_RETRY_WAIT = (
    3,
    60,
)  # an import Sonarr does not answer: asked so many times, a minute apart
IMPORT_LOCKS: dict[str, threading.Lock] = {}  # by Sonarr URL


class NoNewFile(RuntimeError):
    """Sonarr's import command ended "completed", yet the episode has no new file."""


def imported_file(
    before: dict[int, int | None],
    *,
    settle_polls: int = 0,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> int | None:
    """Only a single new library file shared by all covered episodes confirms an import."""
    coord = current_coordinator(coordinator)
    client = _sonarr_client(coord)
    target = sonarr_target(inst, coordinator=coord)
    for poll in range(settle_polls + 1):
        new = []
        for episode_id, old in before.items():
            now = client.episode(target, episode_id)
            file_id = now.get("episodeFileId")
            if now.get("hasFile") and file_id and file_id != old:
                new.append(file_id)
        if not new:
            return None
        if len(new) == len(before) and len(set(new)) == 1:
            return new[0]
        if len(set(new)) == 1 and poll < settle_polls:
            time.sleep(IMPORT_POLL)
            continue
        raise RuntimeError(
            "Sonarr did not confirm one new file for all combined episodes. Check Activity before retrying."
        )
    return None


def wait_for_import(
    ep: dict,
    command_id: int | None,
    old_file: int | None,
    *,
    before: dict | None = None,
    settle_polls: int = 0,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> None:
    """Follow Sonarr's import to its end and check the episode got the new file: asking is not
    importing (a full disk, a permission, a path Sonarr cannot reach all fail quietly)."""
    if not command_id:
        raise RuntimeError("Sonarr gave no command to follow: the import is unconfirmed")
    coord = current_coordinator(coordinator)
    client = _sonarr_client(coord)
    target = sonarr_target(inst, coordinator=coord)
    deadline = time.monotonic() + IMPORT_WAIT
    while True:
        command = client.command(target, command_id)
        if command.get("status") in (
            "completed",
            "failed",
            "aborted",
            "cancelled",
            "orphaned",
        ):
            break
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"Sonarr's import is still running after {IMPORT_WAIT // 60} min: check Activity in Sonarr"
            )
        time.sleep(IMPORT_POLL)
    if command.get("status") != "completed":
        why = command.get("exception") or command.get("message") or command.get("status")
        raise RuntimeError(f"Sonarr's import failed: {why}")
    file_id = imported_file(before or {ep["id"]: old_file}, settle_polls=settle_polls, inst=target, coordinator=coord)
    trace(f"Sonarr's import done: {command.get('message') or 'completed'}; episode file {file_id}")
    if not file_id:
        raise NoNewFile(
            f"Sonarr finished the import but the episode has no new file: {command.get('message') or 'see Activity in Sonarr'}"
        )


seen_lock = threading.Lock()


def in_download_window(now: datetime | None = None) -> bool:
    """Within the hours the automatic sync downloads in (download_from to download_to, local time, over midnight or not);
    no window set: always."""
    settings = current_coordinator().settings()
    start, end = (
        str(settings.get("download_from") or ""),
        str(settings.get("download_to") or ""),
    )
    if not start or not end or start == end:
        return True
    at = (now or datetime.now(timezone.utc)).astimezone(current_coordinator().local_timezone()).strftime("%H:%M")
    return start <= at < end if start < end else at >= start or at < end


LEARN_AFTER = 3  # episodes seen coming out at the same time before a release time is set from them
on_release_learned = None  # web.py sets it: writes the series' release time in config.yaml, True if it wrote one


def learn_release(ep: dict, show: dict, settings: dict) -> None:
    """A series with no release time gets one once its episodes are seen coming out at the same time (release_learn):
    the page's suggestion, applied and told once, when it was written. One set by hand is never changed."""
    coord = current_coordinator()
    if not coord.settings().get("release_learn") or show.get("release_time") or on_release_learned is None:
        return
    tvdb = ep["series"]["tvdbId"]
    seen_path = coord.data_path("availability.json")
    found = suggest_release(
        [e for e in read_json(seen_path, {}).values() if e.get("tvdbId") == tvdb], release_zone(show)
    )
    if not found or found["episodes"] < LEARN_AFTER:
        return
    if not on_release_learned(
        tvdb, found["time"], found["day"], str(show.get("release_zone") or "")
    ):  # `show` was read when the run started: a time (or another zone) may be stored since
        return
    when = {0: "the day it airs", 1: "the day after"}.get(found["day"], f"{-found['day']} days before")
    notify_series(
        show,
        settings,
        "success",
        f"Release time set: {ep['series']['title']}",
        f"{found['episodes']} episodes came out on {show['service']} at {found['time']}, {when}. New episodes are now downloaded at that time. "
        "You can change it on the series page.",
    )


def note_availability(ep: dict, out: Path, found: bool, when: datetime) -> None:
    """Remember when an episode was not out yet, and when it first was: over a few episodes,
    that brackets the time the service publishes the series."""
    if not ep.get("airDateUtc"):
        return
    seen_path = current_coordinator().data_path("availability.json")
    with seen_lock:
        seen = read_json(seen_path, {})
        entry = seen.setdefault(out.name, {"tvdbId": ep["series"]["tvdbId"], "aired": ep["airDateUtc"]})
        if found:
            entry.setdefault("available", when.isoformat())
        elif "available" not in entry:
            entry["not_yet"] = when.isoformat()
        write_atomic(seen_path, json.dumps(seen))


def suggest_release(entries: list[dict], zone: ZoneInfo | None = None) -> dict | None:
    """The release time the observations point to (on `zone`'s clock, else local, on 5 min) and its day after
    airing, from the episodes seen out: after the latest "not yet", by the first "out"."""
    found = [e for e in entries if e.get("available")]
    if not found:
        return None
    minutes = lambda t: t.hour * 60 + t.minute
    local_tz = zone or current_coordinator().local_timezone()
    local = lambda iso: parse_time(iso).astimezone(local_tz)
    days = [(local(e["available"]).date() - local(e["aired"]).date()).days for e in found]
    day = max(set(days), key=days.count)
    same = [e for e, d in zip(found, days) if d == day]
    upper = min(minutes(local(e["available"])) for e in same)
    lows = [
        minutes(local(e["not_yet"]))
        for e in same
        if e.get("not_yet") and (local(e["not_yet"]).date() - local(e["aired"]).date()).days == day
    ]
    lower = max(lows) if lows else None
    if lower is not None and lower < upper:
        at = min(-(-(lower + 1) // 5) * 5, upper)  # just after it was last missing
    else:
        at = upper // 5 * 5
    hhmm = lambda m: f"{m // 60 % 24:02}:{m % 60:02}"
    return {
        "time": hhmm(at),
        "day": max(min(day, 1), -EARLY_DAYS_MAX),
        "episodes": len(same),
        "between": [hhmm(lower) if lower is not None else None, hhmm(upper)],
    }


FOLDER = re.compile(r"downloader-(?:([A-Za-z][\w-]*)-)?(\d+)-S(\d+)E(\d+)")  # another Sonarr's name first, when for it


def leftovers() -> list[dict]:
    """What waits in the downloads folder: DownStream's own episode folders still holding a video."""
    coord = current_coordinator()
    downloads = coord.downloads_dir()
    busy = coord.busy_episodes
    found = []
    for d in sorted(downloads.glob("downloader-*")) if downloads.is_dir() else []:
        m = FOLDER.fullmatch(d.name)
        files = videos_in(d) if m and d.is_dir() and not d.is_symlink() else []  # a link named like ours: not ours
        if not files or d.name in busy or (d / AUDIO_ADD).exists():  # an audio add cut short: its audio is no video
            continue
        found.append(
            {
                "folder": d.name,
                "instance": m.group(1) or "",
                "tvdbId": int(m.group(2)),
                "sxxeyy": f"S{int(m.group(3)):02}E{int(m.group(4)):02}",
                "files": [f.name for f in files],
                "size": sum(f.stat().st_size for f in files),
                "since": max(f.stat().st_mtime for f in files),
            }
        )
    return found


PARTIAL = ".part"  # an audio merge is written under this suffix, then renamed: Import never sees one cut short
AUDIO_ADD = ".audio-add"  # in an episode folder while an audio add works there: its audio alone may be an .mkv


def retained_audio_folders() -> tuple[set[str], bool]:
    """Episode folders whose active durable children still retain a remote attempt or submission."""
    try:
        records = job_store().load()
    except jobs.JobStoreError:
        return set(), True
    retained: list[tuple[str, jobs.DownstreamJob, jobs.JobChild]] = []
    for record in records:
        if record.request.direct or record.state not in jobs.ACTIVE_JOB_STATES:
            continue
        for child in record.children:
            if child.state in jobs.ACTIVE_CHILD_STATES and (
                child.attempt_job_id is not None or child.submission is not None
            ):
                retained.append((record.request.sonarr or "", record, child))
    if not retained:
        return set(), False
    folders: set[str] = set()
    unresolved: list[tuple[str, int]] = []
    cards: list[dict] | None = None
    for sonarr_name, record, child in retained:
        if child.submission is not None and child.submission.output_dir:
            folders.add(Path(child.submission.output_dir).name)
            continue
        episode_id = child.request.sonarr_episode_id
        if cards is None:
            try:
                cards = list_run_cards()
            except OSError:
                cards = []
        matched = next(
            (
                card
                for card in cards
                if card.get("tvdbId")
                and card.get("sxxeyy")
                and (
                    (
                        card.get("batch") == record.id
                        and card.get("episodeId") == episode_id
                        and (card.get("instance") or "") == sonarr_name
                    )
                    or (
                        child.attempt_job_id
                        and (
                            card.get("job_id") == child.attempt_job_id
                            or (card.get("unconfirmed_job") or {}).get("job_id") == child.attempt_job_id
                        )
                    )
                )
            ),
            None,
        )
        if matched is not None:
            inst_name = str(matched.get("instance") or sonarr_name or "")
            folders.add(f"downloader-{inst_name + '-' if inst_name else ''}{matched['tvdbId']}-{matched['sxxeyy']}")
        elif episode_id is not None:
            unresolved.append((sonarr_name, episode_id))
        else:
            return folders, True
    if not unresolved:
        return folders, False
    unknown = False
    by_sonarr: dict[str, list[int]] = {}
    for sonarr_name, episode_id in unresolved:
        by_sonarr.setdefault(sonarr_name, []).append(episode_id)
    for sonarr_name, episode_ids in by_sonarr.items():
        if sonarr_name and sonarr_name not in SONARRS:
            unknown = True
            continue
        inst = SONARRS.get(sonarr_name) if sonarr_name else None
        try:
            episodes = chosen_episodes(episode_ids, inst=inst) if inst is not None else chosen_episodes(episode_ids)
            found = {
                ep["id"]: (episode_folder(ep, inst=inst) if inst is not None else episode_folder(ep)).name
                for ep in episodes
            }
        except (
            *SONARR_ERRORS,
            RuntimeError,
            ValueError,
            OSError,
            KeyError,
            TypeError,
        ):
            unknown = True
            continue
        for episode_id in episode_ids:
            if episode_id in found:
                folders.add(found[episode_id])
            else:
                unknown = True
    return folders, unknown


def remove_partial_merges() -> int:
    """At start: the audio merges a crash or a restart cut short, and the folders left empty by them. How many folders."""
    retained, keep_all_audio = retained_audio_folders()
    removed = 0
    for d in sorted(DOWNLOADS.glob("downloader-*")) if DOWNLOADS.is_dir() else []:
        if not FOLDER.fullmatch(d.name) or d.is_symlink() or not d.is_dir() or d.name in busy_episodes:
            continue
        try:
            stray = [f for f in d.glob(f"*{PARTIAL}") if f.is_file() and not f.is_symlink()]
            mark = d / AUDIO_ADD
            clean_audio = mark.is_file() and not keep_all_audio and d.name not in retained
            if clean_audio:  # an audio add stopped midway: its audio alone must not wait for import as a video
                stray = [f for f in d.rglob("*") if (f.is_symlink() or not f.is_dir()) and f != mark]
            left = unlink_inside(d, stray)  # the folder may be swapped for a link after these checks
            if clean_audio and mark.is_file() and not left:  # the mark goes only once nothing it guards is left
                left = unlink_inside(d, [mark])
                stray.append(mark)
            removed += len(left) < len(stray)
            if left:
                print(
                    f"Could not remove a cut-short merge in {d.name}: {', '.join(f.name for f in left)}",
                    file=sys.stderr,
                )
            if stray and not any(d.iterdir()):
                d.rmdir()
        except OSError as e:
            print(f"Could not remove a cut-short merge in {d.name}: {e}", file=sys.stderr)
    return removed


def leftover_path(folder: str) -> Path:
    downloads = current_coordinator().downloads_dir()
    if not FOLDER.fullmatch(folder or "") or (downloads / folder).is_symlink():
        raise RuntimeError("Not one of DownStream's folders")
    return downloads / folder


def import_leftover(folder: str) -> None:
    """Hand a waiting folder to Sonarr for good, replacing its file whatever the quality."""
    out = leftover_path(folder)
    if (out / AUDIO_ADD).exists():
        raise RuntimeError(
            "An audio track add stopped midway in this folder: it holds audio only, not a video to import"
        )
    m = FOLDER.fullmatch(folder)
    sonarrs_map = current_coordinator().sonarrs()
    if m.group(1) and m.group(1) not in sonarrs_map:
        raise RuntimeError(f"The Sonarr named {m.group(1)} is no longer set up")
    inst_dict = sonarrs_map.get(m.group(1) or "")
    import_into_sonarr(out, m.group(1) or "", int(m.group(2)), int(m.group(3)), int(m.group(4)), inst_config=inst_dict)


def import_into_sonarr(
    out: Path,
    inst: str,
    tvdb: int,
    season: int,
    number: int,
    *,
    inst_config: Mapping | None = None,
) -> None:
    coord = current_coordinator()
    active_inst = inst_config if inst_config is not None else (coord.sonarrs().get(inst) if inst else None)
    client = _sonarr_client(coord)
    target = sonarr_target(active_inst, coordinator=coord)
    series = client.series_lookup(target, tvdb_id=tvdb)
    if not series:
        raise RuntimeError(f"Sonarr has no series with TVDB id {tvdb}")
    every = client.episodes(target, series_id=series[0]["id"])
    members = {e["episodeNumber"]: {**e, "series": series[0]} for e in every if e["seasonNumber"] == season}
    if number not in members:
        raise RuntimeError(f"Sonarr has no S{season:02}E{number:02} for this series")
    ep = members[number]
    files = list(videos_in(out))
    combined = (
        re.search(r"(?<![A-Za-z0-9])S(\d+)E(\d+(?:-E\d+)+)(?![A-Za-z0-9])", files[0].name, re.I)
        if len(files) == 1
        else None
    )
    inst_kw = {"inst": active_inst} if active_inst is not None else {}
    if combined:
        numbers = [int(n) for n in combined[2].upper().split("-E")]
        if int(combined[1]) != season or number not in numbers or not members.keys() >= set(numbers):
            raise ValueError("The combined filename does not match this Sonarr season")
        import_episode(ep, out, replace=True, covered=[members[n] for n in numbers], replace_all=True, **inst_kw)
    else:
        import_episode(ep, out, replace=True, **inst_kw)
    db, _ = _runs_db(coord)
    for run_id, c in db.list_runs_by_episode_with_ids(tvdb, f"S{season:02}E{number:02}", inst, ascending=False):
        if not isinstance(c, dict):
            continue
        if c.get("instance", "") != inst:
            continue  # the same episode, for another Sonarr
        if c.get("outcome") in (
            "kept",
            "import",
        ):  # its history line: imported after all
            by_hand = str(c.get("cause") or "").startswith("Download only")
            c.update(
                outcome="downloaded",
                detail="Imported by hand" if by_hand else "Imported anyway: it replaced the library's file",
            )
            db.upsert_run(run_id, c)
        break
    if not videos_in(out):
        shutil.rmtree(out, ignore_errors=True)


def download_only(show: dict, config: dict) -> bool:
    """Downloaded but never imported: the series says so (true or false), else the settings."""
    own = show.get("download_only")
    return bool(own if own is not None else (config.get("settings") or {}).get("download_only"))


def waits_for_hand(tvdb: int, config: dict, inst: str = "") -> bool:
    """A series downloaded only: what waits of it is for an import by hand, never deleted on its own. For another
    Sonarr, its own After the download, when it has one."""
    show = (config.get("series") or {}).get(tvdb)
    sonarrs = current_coordinator().sonarrs()
    if show and sonarrs.get(inst, {}).get("download_only") is not None:
        return bool(sonarrs[inst]["download_only"])
    return bool(show) and download_only(show, config)


def _has_malformed_sonarrs(config: Mapping) -> bool:
    raw_settings = config.get("settings")
    if not isinstance(raw_settings, Mapping):
        return False
    raw_sonarrs = raw_settings.get("sonarrs")
    if raw_sonarrs is None:
        return False
    if not isinstance(raw_sonarrs, list):
        return True
    return any(
        not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str) or not entry["name"].strip()
        for entry in raw_sonarrs
    )


def _leftovers_retention_days(coord: JobCoordinator) -> float | None:
    try:
        return float(coord.settings().get("leftovers_days") or 0)
    except (TypeError, ValueError):
        return None


def clean_leftovers(now: float | None = None) -> list[str]:
    """Delete what has waited longer than leftovers_days: a kept file nobody came back for. A download only
    series' episodes wait for an import by hand: kept."""
    coord = current_coordinator()
    now, config = now or time.time(), read_file(coord)
    store = coord.config_store
    if store.load_error or _has_malformed_sonarrs(config):
        return []
    days = _leftovers_retention_days(coord)
    if days is None or days <= 0:
        return []
    downloads = coord.downloads_dir()
    candidates = [
        item
        for item in leftovers()
        if now - item["since"] > days * 86400 and not waits_for_hand(item["tvdbId"], config, item["instance"])
    ]
    gone: list[str] = []
    for item in candidates:
        folder = item["folder"]
        path = downloads / folder
        with episode_lock(path) as mine:
            if not mine or coord.downloads_dir() != downloads:
                continue
            fresh_config = read_file(coord)
            fresh_days = _leftovers_retention_days(coord)
            if store.load_error or _has_malformed_sonarrs(fresh_config) or fresh_days is None or fresh_days <= 0:
                continue
            if not path.is_dir() or path.is_symlink() or (path / AUDIO_ADD).exists():
                continue
            files = videos_in(path)
            if not files or now - max(f.stat().st_mtime for f in files) <= fresh_days * 86400:
                continue
            if waits_for_hand(item["tvdbId"], fresh_config, item["instance"]):
                continue
            shutil.rmtree(path, ignore_errors=True)
            if not path.exists():
                gone.append(folder)
    return gone


sweep_lock = COORDINATOR.sweep_lock


def automatic_episodes(
    config: dict,
    *,
    inst: Mapping | SonarrTarget | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """What the automatic sync of the target Sonarr looks at: its missing episodes, the ones a service puts out
    before they air, and the ones a series' own schedule has air; Sonarr's own dates are set aside for the last."""
    with on_coordinator(coordinator) as active:
        auto_days = active.auto_days()
        inst_kw = {"inst": inst} if inst is not None else {}
        now = datetime.now(timezone.utc)
        plans = broadcast_plans(config, fresh=True, **inst_kw)
        dated = broadcast_dated(plans)
        own = lambda ep: ep["id"] in dated  # its own schedule dates it
        wanted = [ep for ep in missing_episodes(**inst_kw) if not own(ep)]
        seen = {ep["id"] for ep in wanted}
        wanted += [ep for ep in early_episodes(config, now, **inst_kw) if ep["id"] not in seen and not own(ep)]
        wanted += [
            ep
            for ep in broadcast_episodes(
                config,
                now - timedelta(days=auto_days + 1),
                now + timedelta(days=EARLY_DAYS_MAX + 1),
                plans,
            )
            if not ep.get("hasFile") and ep.get("monitored", True) and ep["series"].get("monitored", True)
        ]
        return wanted


def main(
    episode_ids: list[int] | None = None,
    replace: bool = False,
    kind: str = "manual",
    numbering: dict | None = None,
    batch: str | None = None,
    sonarr: str = "",
    proxy: str = "",
    video: dict | None = None,
    audio: str = "",
    extra: dict | None = None,
    service: str = "",
    *,
    coordinator: JobCoordinator | None = None,
) -> int:
    with on_coordinator(coordinator) as coord:
        config = read_file()
        settings = config.get("notifications") or {}
        sonarrs_map = coord.sonarrs()
        try:
            if episode_ids:  # picked by hand or a release burst: the per-episode lock is enough
                inst = (
                    sonarrs_map.get(sonarr) if sonarr else None
                )  # picked in another Sonarr's episodes: its ids, its ladder
                if sonarr and not inst:
                    raise RuntimeError(f"The Sonarr named {sonarr} is no longer set up")
                if unset_ladder(inst):
                    raise RuntimeError(f"Choose a quality ladder for Sonarr {sonarr} first")
                inst_kw = {"inst": inst} if inst is not None else {}
                episodes = chosen_episodes(episode_ids, **inst_kw)
                store = coord.job_store()
                if batch and (record := store.get_job(batch)):
                    for ep in episodes:
                        ep["checkedFileId"] = checked_file_id(record, sonarr, ep["id"])
                    by_id = {ep["id"]: ep for ep in episodes}
                    episodes = [by_id[episode_id] for episode_id in episode_ids if episode_id in by_id]
                    for episode_id in dict.fromkeys(episode_ids):
                        if episode_id not in by_id and (child := coord.durable_child(batch, episode_id, sonarr)):
                            store.fail_child(
                                batch,
                                child.id,
                                jobs.FailureClassification("child", "title"),
                            )
                return sync(
                    instance_config(inst, config) if inst else config,
                    settings,
                    episodes,
                    manual=True,
                    replace=replace,
                    kind=kind,
                    numbering=numbering,
                    batch=batch,
                    proxy=proxy,
                    video=video,
                    audio=audio,
                    extra=extra,
                    **({"service": service} if service else {}),
                    **inst_kw,
                )
            active_sweep_lock = coord.sweep_lock
            if not active_sweep_lock.acquire(blocking=False):  # one automatic sweep at a time
                print("A sync is already running, nothing to do.")
                return 0
            try:
                if not in_download_window():
                    print("Outside the download window: the sync waits for it.", flush=True)
                    return 0
                failed_map = coord.instance_failed
                try:  # the main Sonarr down: told once per cause, and the other Sonarrs still synced
                    failed = sync(config, settings, automatic_episodes(config), kind="auto")
                    failed_map.pop("", None)
                except Exception as e:
                    why = no_credentials(f"{type(e).__name__}: {e}")
                    if failed_map.get("") != why:  # the same cause at the next sync: told already
                        notify(settings, "error", "DownStream sync stopped", why)
                    failed_map[""] = why
                    print(f"Sync stopped: {why}", flush=True)
                    failed = 1
                for inst in list(sonarrs_map.values()):
                    failed |= sync_instance(dict(inst), config, settings)
                return failed
            finally:
                active_sweep_lock.release()
        except Exception as e:
            notify(
                settings,
                "error",
                "DownStream sync stopped",
                no_credentials(f"{type(e).__name__}: {e}"),
            )
            raise


SAME_AS_SERIES = "series"  # another Sonarr's ladder chosen as each series' own; "" is none chosen yet


def unset_ladder(inst: dict | None) -> bool:
    """Another Sonarr whose ladder was never chosen: paused, so no 1080p copy lands in a 4K library by default."""
    return bool(inst) and not inst.get("quality_ladder")


def instance_config(inst: dict, config: dict) -> dict:
    """The config as another Sonarr downloads by: the same series, with its own ladder and After the download
    when it sets them (over the series' own: a 4K Sonarr wants 4K whatever the series says)."""
    ladder = inst.get("quality_ladder") or ""
    own: dict = {
        **({"ladder": ladder, "season_ladders": {}} if ladder and ladder != SAME_AS_SERIES else {}),
        **({"download_only": bool(inst["download_only"])} if inst.get("download_only") is not None else {}),
    }

    def for_series(
        v: dict,
    ) -> dict:  # options (dl and the service's) the series adds for that Sonarr's copies only
        per = (v.get("sonarrs") or {}).get(inst["name"]) or {}
        per_svc_opts = per.get("service_options") if isinstance(per.get("service_options"), Mapping) else None
        inst_sources = None
        if isinstance(v.get("sources"), (list, tuple)) and ("ladder" in own or per_svc_opts):
            primary_service = str(v.get("service") or "").strip()
            has_primary = bool(primary_service) and any(
                isinstance(s, Mapping) and str(s.get("service") or "").strip() == primary_service for s in v["sources"]
            )
            inst_sources = []
            for idx, src in enumerate(v["sources"]):
                if not isinstance(src, Mapping):
                    inst_sources.append(src)
                    continue
                updated = dict(src)
                if "ladder" in own:
                    updated["ladder"] = own["ladder"]
                if per_svc_opts and (
                    (has_primary and str(updated.get("service") or "").strip() == primary_service)
                    or (not has_primary and idx == 0)
                ):
                    updated["service_options"] = {
                        **(updated.get("service_options") or {}),
                        **per_svc_opts,
                    }
                inst_sources.append(updated)
        extra_layers: dict[str, object] = {}
        if per_opts := per.get("options"):
            layers = (*_show_option_layers(v), per_opts)
            merged_opts = options.merge_flag_layers(*layers, clear_opposite_proxy=True)
            extra_layers["options"] = merged_opts
            extra_layers["_option_layers"] = layers
            extra_layers["_option_layers_merged"] = merged_opts
        if per_svc_opts:
            extra_layers["service_options"] = {**(v.get("service_options") or {}), **per_svc_opts}
        return {
            **v,
            **own,
            **({"sources": inst_sources} if inst_sources is not None else {}),
            **extra_layers,
        }

    return {
        **config,
        "series": {k: for_series(v) for k, v in (config.get("series") or {}).items()},
    }


def off_in(inst: dict | None, show: dict) -> bool:
    """A series switched off for that Sonarr (None: the main one, main_off): its new episodes are not downloaded
    there, neither by the sync nor at its release time; episodes picked by hand still are."""
    if not inst:
        return bool(show.get("main_off"))
    return bool(((show.get("sonarrs") or {}).get(inst["name"]) or {}).get("off"))


instance_failed: dict[str, str] = COORDINATOR.instance_failed  # another Sonarr's last sync failure, told once


def sync_instance(
    inst: dict,
    config: dict,
    settings: dict,
    *,
    coordinator: JobCoordinator | None = None,
) -> int:
    """The automatic sync for another Sonarr: the new episodes it misses of the series set up here (by their TVDB
    id), downloaded and imported into it. Its own failure is told and ends nothing else."""
    with on_coordinator(coordinator) as coord:
        failed_map = coord.instance_failed
        if unset_ladder(inst):  # told once, then nothing downloads for it until a ladder is chosen
            if first_warning(f"sonarr-unset:{inst['name']}"):
                notify(
                    settings,
                    "warning",
                    f"Sonarr {inst['name']} has no quality ladder chosen",
                    "Nothing is downloaded for it until you choose one: a ladder, Off, or Same as each series.",
                )
            return 0
        try:
            series = {k: v for k, v in (config.get("series") or {}).items() if not off_in(inst, v)}
            wanted = [ep for ep in automatic_episodes(config, inst=inst) if ep["series"].get("tvdbId") in series]
            failed = sync(instance_config(inst, config), settings, wanted, kind="auto", inst=inst)
            failed_map.pop(inst["name"], None)
            return failed
        except Exception as e:
            why = no_credentials(f"{type(e).__name__}: {e}")
            if failed_map.get(inst["name"]) != why:  # the same cause at the next sync: told already
                notify(settings, "error", f"Sonarr {inst['name']}: sync stopped", why)
            failed_map[inst["name"]] = why
            return 1


# A series' numbering and file names: what a download's own numbering replaces, whole
NUMBERING = (
    "season_map",
    "season_offset",
    "season_offset_from",
    "episode_offset",
    "episode_map",
    "file_name",
    "join_parts",
    "parts",
    "episode_name",
)


def _numbering_applies_to_source(
    numbering: Mapping[str, object] | None,
    src: Mapping[str, object],
    *,
    default_service: str = "",
) -> bool:
    """Whether ``numbering`` applies to ``src`` (honoring optional ``service``/``title`` scoping)."""
    if numbering is None:
        return False
    scope_svc = str(numbering.get("service") or default_service or "").strip()
    scope_title = str(numbering.get("title") or "").strip()
    if scope_svc and str(src.get("service") or "").strip() != scope_svc:
        return False
    if scope_title and str(src.get("title") or "").strip() != scope_title:
        return False
    return True


def _is_scoped_numbering(numbering: Mapping[str, object] | None, *, default_service: str = "") -> bool:
    if numbering is None:
        return False
    return bool(
        str(numbering.get("service") or "").strip() or str(numbering.get("title") or "").strip() or default_service
    )


def _strip_numbering_scope(numbering: Mapping[str, object]) -> dict[str, object]:
    return {k: v for k, v in numbering.items() if k not in ("service", "title")}


def _page_with_numbering(
    src: dict,
    season: int,
    numbering: Mapping[str, object] | None = None,
    *,
    default_service: str = "",
) -> dict:
    """Resolve ``season_page`` first, then apply scoped retry ``numbering`` when it matches the resolved page."""
    page = src if src.get("page_of") == season else season_page(src, season)
    if numbering is None or not _is_scoped_numbering(numbering, default_service=default_service):
        return page
    if not _numbering_applies_to_source(numbering, page, default_service=default_service):
        return page
    clean = _strip_numbering_scope(numbering)
    src_num = {o: v for o, v in clean.items() if o in sources.SOURCE_NUMBERING_KEYS}
    shared_num = {o: v for o, v in clean.items() if o not in sources.SOURCE_NUMBERING_KEYS}
    if page.get("page_of") == season:
        drop_keys = set(sources.SOURCE_NUMBERING_KEYS) - (
            set() if ("season_map" in src_num or int(src_num.get("season_offset") or 0)) else {"season_map"}
        )
        base = {o: v for o, v in page.items() if o not in drop_keys}
    else:
        base = {o: v for o, v in page.items() if o not in sources.SOURCE_NUMBERING_KEYS}
    if shared_num:
        base = {o: v for o, v in base.items() if o not in (set(NUMBERING) - set(sources.SOURCE_NUMBERING_KEYS))}
        base.update(shared_num)
    return {**base, **src_num}


def numbering_overrides(saved: dict, numbering: dict | None, ep: dict, *, default_service: str = "") -> bool:
    """Whether a download's own numbering, not the series' saved one (as config.yaml keeps it), says how the service
    numbers this episode: the numbering cleared ({}), or what it sets numbering this episode otherwise (its season's
    entry, an offset reaching it, its parts, its own entry set or taken away). What it leaves out, or sets for other
    episodes only, leaves this one checked by its title (#126)."""
    if numbering is None:
        return False
    clean = _strip_numbering_scope(numbering)
    if not clean:  # cleared for this download: the plain numbers, as asked
        return True
    season, number = ep["seasonNumber"], ep["episodeNumber"]
    if saved.get("page_of") == season and _is_scoped_numbering(numbering, default_service=default_service):
        asked_page = _page_with_numbering(saved, season, numbering, default_service=default_service)

        def numbered_page(show: dict) -> tuple:
            season_entry = (show.get("season_map") or {}).get(season)
            return season_entry, service_episode(show, season, number), show.get("parts") or None

        return numbered_page(asked_page) != numbered_page(saved)

    asked = {**saved, **clean}
    if "season_offset" in clean:  # an offset asked starts where it says: the first season unless set
        asked["season_offset_from"] = clean.get("season_offset_from")
        if int(clean["season_offset"] or 0):  # and numbers seasons without the saved map, which sync() drops
            asked["season_map"] = clean.get("season_map")

    def numbered(show: dict) -> tuple:
        show = season_page(show, season)  # a season's own page numbers it alone
        season_entry = (show.get("season_map") or {}).get(season)
        return season_entry, service_episode(show, season, number), show.get("parts") or None

    return numbered(asked) != numbered(saved)


def sync(
    config: dict,
    settings: dict,
    episodes,
    manual: bool = False,
    replace: bool = False,
    kind: str = "auto",
    numbering: dict | None = None,
    batch: str | None = None,
    proxy: str = "",
    video: dict | None = None,
    audio: str = "",
    extra: dict | None = None,
    service: str = "",
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
) -> int:
    with on_coordinator(coordinator) as coord:
        series = saved_series = config.get("series") or {}
        if numbering is not None:  # this download's own, in place of the series': the file keeps its own
            clean_num = _strip_numbering_scope(numbering)
            src_num = {o: v for o, v in clean_num.items() if o in sources.SOURCE_NUMBERING_KEYS}
            scoped_num = _is_scoped_numbering(numbering, default_service=service)
            updated_series: dict = {}
            for k, show in series.items():
                if scoped_num:
                    # Scoped retry numbering (including parts) is matched after season_page resolution per episode.
                    updated_series[k] = show
                elif isinstance(show.get("sources"), (list, tuple)) and show["sources"]:
                    new_sources = [
                        {
                            **{o: v for o, v in src.items() if o not in sources.SOURCE_NUMBERING_KEYS},
                            **src_num,
                        }
                        if isinstance(src, Mapping)
                        else src
                        for src in show["sources"]
                    ]
                    updated_series[k] = {
                        **{o: v for o, v in show.items() if o not in NUMBERING},
                        **clean_num,
                        "sources": new_sources,
                    }
                else:
                    updated_series[k] = {
                        **{o: v for o, v in show.items() if o not in NUMBERING},
                        **clean_num,
                    }
            series = updated_series
            config = {**config, "series": series}
        if (
            proxy
        ):  # this download's own proxy (provider:region), over the series' and its "no proxy"; the setup is untouched
            proxy_opts = {"--proxy": proxy, "--no-proxy": False}
            series = {
                k: {
                    **show,
                    "options": {
                        **(show.get("options") or {}),
                        **proxy_opts,
                    },
                    **(
                        {
                            "sources": [
                                {
                                    **src,
                                    "options": {**(src.get("options") or {}), **proxy_opts},
                                }
                                if isinstance(src, Mapping)
                                else src
                                for src in show["sources"]
                            ]
                        }
                        if isinstance(show.get("sources"), (list, tuple))
                        else {}
                    ),
                }
                for k, show in series.items()
            }
            config = {**config, "series": series}
        if (
            video
        ):  # this download's own codec and height ({vcodec, quality}), over the series' ladder; the setup is untouched
            series = {k: {**show, "asked_video": video} for k, show in series.items()}
            config = {**config, "series": series}
        if audio:  # this download's own audio language, asked first and accepted (download_request, accepted_audio)
            # replacing a file, only that language is accepted: the series' own after it would put its file back
            series = {
                k: {
                    **show,
                    "asked_audio": audio,
                    **({"audio_accept": audio} if replace else {}),
                }
                for k, show in series.items()
            }
            config = {**config, "series": series}
        if extra:  # a Retry's own options, over the series'; the setup is untouched
            series = {k: with_options(show, extra) for k, show in series.items()}
            config = {**config, "series": series}
        episodes = list(episodes)
        if kind in (
            "auto",
            "burst",
        ):  # switched off for this Sonarr: none of its new episodes
            episodes = [ep for ep in episodes if not off_in(inst, series.get(ep["series"]["tvdbId"]) or {})]
        # Episodes picked together are one job in Activity: their cards, and one output for them all
        # (a job's episode queued again once the job was over goes on in that same job)
        batch = batch or (
            f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
            if kind != "auto" and len(episodes) > 1
            else None
        )
        inst_name = _inst_name(inst)
        job = {
            "episodes": episodes,
            "stubs": {},
            "grouped": set(),
            "closed": False,
            "replace": replace,  # the rest: to pick it up after a restart
            "kind": kind,
            "sonarr": inst_name,
            "proxy": proxy,
            "video": video,
            "audio": audio,
            "numbering": numbering,
            "extra": extra,
            **({"service": service} if service else {}),
        }
        inst_kw = {"inst": inst} if inst is not None else {}
        if kind != "auto":  # picked by hand: the ones after the first show as queued in Activity
            for ep in episodes:
                show = series.get(ep["series"]["tvdbId"]) or {}
                if sources.managed(show) and (key := queued_id(job["sonarr"], ep["id"])) not in coord.waiting:
                    card = {
                        **queued_card(ep, show, kind, batch, replace, proxy, video, audio, service=service, **inst_kw),
                        **({"paused": True} if batch in coord.paused_jobs else {}),
                    }  # picked up paused
                    coord.enqueue_waiting(key, card, worker=job)
        if batch:
            coord.register_batch_worker(batch, job, retry=kind == "retry", extra=extra)
        try:
            return run_episodes(
                config,
                settings,
                episodes,
                manual,
                replace,
                kind,
                batch,
                numbering,
                extra=extra,
                saved_series=saved_series,
                **({"target_service": service} if service else {}),
                **inst_kw,
            )
        finally:
            coord.unregister_batch_worker(batch, job)


def durable_work_pending(batch: str | None, episode_id: int, sonarr: str | None) -> bool:
    return current_coordinator().durable_work_pending(batch, episode_id, sonarr)


def await_job_resume(run: EpisodeRun, batch: str, *, coordinator: JobCoordinator | None = None) -> bool:
    coord = coordinator or (run.coordinator if isinstance(run, EpisodeRun) else current_coordinator())
    return coord.await_job_resume(
        run.id,
        batch,
        lambda: bool((child := run.durable_child()) and child.state in jobs.ACTIVE_CHILD_STATES),
    )


def wait_for_attempt(
    run: EpisodeRun, batch: str, child: jobs.JobChild, backend_name: str
) -> jobs.AttemptObservation | None:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    effective_backend = (
        str(backend_name or "") or child.attempt_backend or (child.submission.backend if child.submission else "")
    )
    with on_coordinator(coord):
        while (observed := probe_attempt(child, effective_backend)).status == "unreachable":
            if child.attempt_job_id:
                run.card["unconfirmed_job"] = {
                    "backend": effective_backend,
                    "job_id": child.attempt_job_id,
                }
            pause_job(batch, True)
            run.save()
            if not await_job_resume(run, batch):
                return None
    return observed


def reconcile_pending_submission(
    run: EpisodeRun, batch: str, child: jobs.JobChild, submission: jobs.Submission
) -> str | None:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    with on_coordinator(coord):
        observed = recover_submission(submission, child)
    if observed.status == "unreachable":
        raise PendingSubmissionUnreachable(batch)
    store = coord.job_store()
    if observed.attempt_id:
        updated = store.start_child_attempt(batch, child.id, observed.attempt_id, backend=submission.backend)
        current_child = next((item for item in updated.children if item.id == child.id), None)
        if current_child is not None:
            run.attempt_generation = current_child.attempt_generation
            run.card["attempt_generation"] = current_child.attempt_generation
        run.card["backend"] = submission.backend
    else:
        store.set_child_submission(batch, child.id, None)
    return observed.attempt_id


def resume_durable_attempt(
    run: EpisodeRun, batch: str, child: jobs.JobChild, backend_name: str
) -> Literal["submit", "finished", "downloaded"]:
    coord = run.coordinator if isinstance(run, EpisodeRun) else current_coordinator()
    effective_backend = (
        str(backend_name or "") or child.attempt_backend or (child.submission.backend if child.submission else "")
    )
    observed = wait_for_attempt(run, batch, child, effective_backend)
    if observed is None:
        run.finish("stopped")
        return "finished"
    store = coord.job_store()
    updated = store.reconcile_child_attempt(batch, child.id, child.attempt_job_id, observed)
    if observed.wanted:
        run.card["reported_wanted"] = list(observed.wanted)
    else:
        run.card.pop("reported_wanted", None)
    if observed.service:
        run.card["reported_service"] = observed.service
    else:
        run.card.pop("reported_service", None)
    current_child = next(item for item in updated.children if item.id == child.id)
    run.attempt_generation = current_child.attempt_generation
    if current_child.attempt_generation:
        run.card["attempt_generation"] = current_child.attempt_generation
    effective_backend = (
        current_child.attempt_backend
        or (current_child.submission.backend if current_child.submission else "")
        or effective_backend
    )
    run.card.pop("unconfirmed_job", None)
    if current_child.state == "failed":
        if current_child.failure_scope == "shared" and updated.state in jobs.ACTIVE_JOB_STATES:
            with on_coordinator(coord):
                pause_job(batch, True)
        run.finish(
            "failed",
            "Download interrupted" if current_child.interruption_count else "Download failed",
            auth_failed=bool(current_child.failure and current_child.failure.code == "provider_access"),
        )
        return "finished"
    if current_child.state in jobs.TERMINAL_CHILD_STATES:
        run.finish("stopped")
        return "finished"
    if not current_child.attempt_job_id:
        if await_job_resume(run, batch):
            return "submit"
        run.finish("stopped")
        return "finished"
    run.card.update(backend=effective_backend, job_id=current_child.attempt_job_id)
    try:
        if effective_backend and not coord.is_builtin_backend(effective_backend):
            files = run_job_retrying({}, run, job_id=current_child.attempt_job_id, backend=effective_backend)
        else:
            files = run_job_retrying({}, run, job_id=current_child.attempt_job_id)
        if run.card.get("childId"):
            if files:
                run.card["output_files"] = files
            else:
                run.card.pop("output_files", None)
    except ResubmitAdoptedAttempt:
        if await_job_resume(run, batch):
            return "submit"
        run.finish("stopped")
        return "finished"
    except JobFailed as error:
        if error.status == "cancelled":
            run.finish("stopped")
        elif (
            error.status == "stalled"
            and current_child.attempt_job_id
            and run.ended_attempt == current_child.attempt_job_id
        ):
            _clear_ended_attempt(run, coord, clear_ended=False)
            if await_job_resume(run, batch):
                run.say("\r\n\x1b[33mDownload stalled for ten minutes and was stopped: trying again\x1b[0m")
                run.card["attempts"] = run.card.get("attempts", 1) + 1
                run.save()
                return "submit"
            run.finish("stopped")
        else:
            cause = no_credentials(error.cause)
            run.say(no_credentials(error))
            run.failure_code = "FILES_REFUSED" if FILES_REFUSED.search(cause) else error.error_code
            run.finish(
                "failed",
                cause,
                "See the run log in Activity for details.",
                auth_failed=run.failure_code == "AUTH_FAILED",
            )
        return "finished"
    return "downloaded"


NON_VIDEO_FLAGS = ("--audio-only", "--subs-only", "--chapters-only", "--no-video")
DIRECT_NO_MUX_VIDEO = (
    *VIDEO,
    ".ts",
    ".m4v",
    ".webm",
    ".h264",
    ".h265",
    ".vc1",
    ".vp8",
    ".vp9",
    ".av1",
    ".lcevc",
)
_NO_MUX_AUDIO_TAG_RE = re.compile(
    r"\.(?:aac|ac3|ec3|ac4|opus|ogg|dts|dtsx|dtshd|mpegh|av3a|alac|flac|mp3|pcm|audio)(?:\.\d+| \(\d+\))?$",
    re.IGNORECASE,
)


def _is_direct_video_file(path: Path, *, no_mux: bool = False) -> bool:
    suffix = path.suffix.lower()
    if no_mux:
        return suffix in DIRECT_NO_MUX_VIDEO and not (
            suffix in (".ts", ".mp4") and _NO_MUX_AUDIO_TAG_RE.search(path.stem)
        )
    return suffix in VIDEO


def _archive_entry_label(entry: dict) -> str:
    for key in ("title", "title_id"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if type(value) is int:
            return str(value)
    return ""


def _valid_already_present(entries: object) -> list[dict]:
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("reason") == "already_present" and bool(_archive_entry_label(entry))
    ]


def _archive_titles(entries: list[dict]) -> str:
    return ", ".join(label for entry in entries if (label := _archive_entry_label(entry)))


@dataclass(frozen=True)
class EpisodeOutputState:
    """Completeness state of a downloaded or archive-skipped episode before Sonarr import."""

    status: Literal["complete", "archived", "incomplete", "empty"]
    found_parts: int = 0
    expected_parts: int = 0
    archived: tuple[dict, ...] = ()

    @property
    def missing_suffix(self) -> str:
        if self.status == "incomplete" and self.expected_parts > 1:
            return f" ({self.found_parts} of {self.expected_parts} parts)"
        return ""


def _expected_parts(show: dict, service_sxxeyy: str) -> int:
    expected = int(show.get("parts") or 0)
    return expected if expected > 1 and "." not in service_sxxeyy else 0


def inspect_episode_output(
    show: dict,
    service_sxxeyy: str,
    out: Path,
    already_present: object,
) -> EpisodeOutputState:
    """Classify downloaded files or completion-archive hits against the series' expected part count."""
    expected = _expected_parts(show, service_sxxeyy)
    if videos_in(out):
        if expected:
            found_numbers = _part_numbers_in(out)
            required = set(range(1, expected + 1))
            if not found_numbers:
                return EpisodeOutputState("incomplete", found_parts=1, expected_parts=expected)
            if not required.issubset(found_numbers):
                return EpisodeOutputState(
                    "incomplete",
                    found_parts=len(found_numbers & required),
                    expected_parts=expected,
                )
        return EpisodeOutputState("complete")
    if archived := _valid_already_present(already_present):
        if expected and len(archived) < expected:
            return EpisodeOutputState("incomplete", found_parts=len(archived), expected_parts=expected)
        return EpisodeOutputState("archived", archived=tuple(archived))
    return EpisodeOutputState("empty")


def _sonarr_archive_hit(show: dict, service_sxxeyy: str, entries: object) -> list[dict]:
    archived = _valid_already_present(entries)
    if not archived:
        return []
    if (expected := _expected_parts(show, service_sxxeyy)) and len(archived) < expected:
        return []
    return archived


def _reported_direct_output(
    files: list[str],
    out: Path,
    remote: str,
    *,
    require_video: bool = True,
    no_mux: bool = False,
) -> bool:
    if not files:
        return False
    found_video = False
    for filename in files:
        name = filename.replace("\\", "/")
        prefix = remote.replace("\\", "/").rstrip("/") + "/"
        path = out / (name.removeprefix(prefix) if name.startswith(prefix) else name)
        if ".." in path.parts:
            return False
        try:
            resolved = path.resolve()
            valid = resolved.is_relative_to(out) and path.is_file()
        except (OSError, RuntimeError):
            return False
        if not valid:
            return False
        found_video |= _is_direct_video_file(path, no_mux=no_mux)
    return found_video if require_video else True


def _direct_output_outcome(
    files: list[str],
    skipped_files: list[str],
    already_present: list[dict],
    out: Path,
    remote: str,
    *,
    require_video: bool,
    no_mux: bool = False,
    skipped_titles: list[dict] | None = None,
) -> tuple[Literal["downloaded", "kept"], str, str]:
    if files:
        if _reported_direct_output(files, out, remote, require_video=require_video, no_mux=no_mux):
            return "downloaded", "", ""
        if skipped_files and _reported_direct_output(
            [*files, *skipped_files],
            out,
            remote,
            require_video=require_video,
            no_mux=no_mux,
        ):
            return "downloaded", "", ""
        raise JobFailed("Downloader reported no expected file in the output directory")
    if skipped_files:
        if not _reported_direct_output(skipped_files, out, remote, require_video=require_video, no_mux=no_mux):
            raise JobFailed("Downloader reported no expected file in the output directory")
        names = ", ".join(Path(p).name for p in skipped_files)
        return "kept", "Skipped: output already exists", names
    archived = _valid_already_present(already_present)
    if archived:
        if skipped_titles:
            reasons = "; ".join(
                f"{t.get('title') or 'title'}: {t.get('reason') or 'missing required tracks'}"
                for t in skipped_titles
                if isinstance(t, dict)
            )
            raise JobFailed(f"Skipped missing tracks: {reasons or 'required tracks unavailable'}")
        return "kept", "Skipped: already in completion archive", _archive_titles(archived)
    raise JobFailed("Downloader completed without reported output")


def _prepare_direct_output(run: EpisodeRun, request: jobs.NormalizedJobRequest) -> Path:
    path = request.effective_options["output_dir"]
    run.failure_stage = "output_path"
    if not isinstance(path, str):
        raise jobs.DirectRequestValidationError("Missing output path")
    out = jobs.direct_output_path(path, run.coordinator.downloads_dir())
    run.direct_output_dir = out
    out.mkdir(parents=True, exist_ok=True)
    run.failure_stage = ""
    return out


PUBLISH_LOCKS_GUARD = threading.Lock()
PUBLISH_LOCKS: dict[Path, list[object]] = {}


@contextlib.contextmanager
def _publish_lock(folder: Path):
    """Lock a resolved output folder for publishing, pruning the entry when no waiters remain."""
    resolved = folder.resolve()
    with PUBLISH_LOCKS_GUARD:
        entry = PUBLISH_LOCKS.get(resolved)
        if entry is None:
            entry = [threading.Lock(), 0]
            PUBLISH_LOCKS[resolved] = entry
        entry[1] = int(entry[1]) + 1
        lock = entry[0]
    assert isinstance(lock, threading.Lock)
    try:
        with lock:
            yield
    finally:
        with PUBLISH_LOCKS_GUARD:
            cur = PUBLISH_LOCKS.get(resolved)
            if cur is entry:
                cur[1] = int(cur[1]) - 1
                if int(cur[1]) <= 0:
                    PUBLISH_LOCKS.pop(resolved, None)


def _staging_root(coord: JobCoordinator) -> Path:
    return coord.downloads_dir().resolve() / ".downstream-staging"


def _unpublished_marker(coord: JobCoordinator, child: jobs.JobChild) -> Path:
    """Written before a child downloads and removed once its output is delivered.

    Downloader records its completion receipt before DownStream publishes, so a marker left behind means a receipt
    may exist for output that never arrived. Writing it up front leaves nothing to write when publication fails.
    """
    return _staging_root(coord) / f".unpublished-{hashlib.sha256(child.id.encode()).hexdigest()[:32]}"


def _delivered(coord: JobCoordinator, child: jobs.JobChild) -> None:
    with contextlib.suppress(OSError):  # a marker left behind only makes the next attempt download again
        _unpublished_marker(coord, child).unlink(missing_ok=True)


def _keep_both_stem(dst: Path, tails: list[str], claimed: Container[Path]) -> str:
    """First ``<stem> (n)`` free for ``dst`` and for each companion ``<stem> (n)<tail>``, cut to fit the longest name."""
    ends = [dst.suffix, *tails]
    longest = max(ends, key=lambda end: len(end.encode()))
    n = 1
    while len((tail := f" ({n}){longest}").encode()) < 255:
        fitted = fit_utf8_name(dst.stem, tail)
        stem = fitted[: len(fitted) - len(longest)]
        if not any((p := dst.with_name(stem + end)).exists() or p.is_symlink() or p in claimed for end in ends):
            return stem
        n += 1
    raise JobFailed(f"Destination file already exists: {dst.name}")


def _staging_has_files(staging: Path) -> bool:
    try:
        return staging.is_dir() and any(staging.iterdir())
    except OSError:
        return False


def _validate_staging_dir(staging: Path, coord: JobCoordinator) -> Path:
    """Ensure ``staging`` and its path under ``_staging_root`` contain no symlinks and stay contained."""
    downloads_root = coord.downloads_dir().resolve()
    raw_root = downloads_root / ".downstream-staging"
    if raw_root.is_symlink():
        raise JobFailed("Invalid staging directory")
    try:
        rel_from_root = staging.relative_to(raw_root)
    except ValueError:
        try:
            rel_from_root = staging.relative_to(coord.downloads_dir() / ".downstream-staging")
        except ValueError as exc:
            raise JobFailed("Invalid staging directory") from exc
    if not rel_from_root.parts or ".." in rel_from_root.parts:
        raise JobFailed("Invalid staging directory")
    probe = raw_root
    for part in rel_from_root.parts:
        probe = probe / part
        if probe.is_symlink():
            raise JobFailed("Invalid staging directory")
    try:
        staging_root = raw_root.resolve()
        staging_resolved = staging.resolve()
    except (OSError, RuntimeError) as exc:
        raise JobFailed("Invalid staging directory") from exc
    if (
        not staging_root.is_relative_to(downloads_root)
        or staging_resolved == staging_root
        or not staging_resolved.is_relative_to(staging_root)
        or not staging_resolved.is_relative_to(downloads_root)
        or not staging_resolved.is_dir()
    ):
        raise JobFailed("Invalid staging directory")
    return staging_resolved


def _reported_staging_dir(
    reported_output_dir: object,
    backend_name: str,
    coord: JobCoordinator,
    *,
    job_id: str | None = None,
) -> Path | None:
    if not isinstance(reported_output_dir, str) or not reported_output_dir.strip():
        return None
    local = _local_path_from_worker(backend_name, reported_output_dir, coord, job_id=job_id)
    if local is None:
        return None
    try:
        _validate_staging_dir(local, coord)
    except JobFailed:
        return None
    return local


def _resolve_direct_existing_file_policy(
    dl: Mapping[str, object],
    engine: SyncEngine | None,
    backend_name: str,
    coord: JobCoordinator,
) -> str:
    """Resolve effective direct-download existing-file policy (replace, skip, keep_both, or refuse)."""
    explicit = str(dl.get("--existing-file-policy") or "").strip().lower()
    if explicit in ("replace", "skip", "keep_both"):
        return explicit
    if engine is not None:
        with contextlib.suppress(EngineError, AttributeError, TypeError):
            cfg = engine.system.config()
            if isinstance(cfg.dl, Mapping):
                dl_pol = str(cfg.dl.get("existing_file_policy") or "").strip().lower()
                if dl_pol in ("replace", "skip", "keep_both"):
                    return dl_pol
    if coord.is_builtin_backend(backend_name):
        if folder := str(coord.settings().get("downloader_config_dir") or ""):
            with contextlib.suppress(OSError, yaml.YAMLError, ValueError):
                own = yaml.safe_load((Path(folder) / "downstream.yaml").read_text(encoding="utf8")) or {}
                if isinstance(own, Mapping):
                    top_pol = str(own.get("existing_file_policy") or "").strip().lower()
                    if top_pol in ("replace", "skip", "keep_both"):
                        return top_pol
    return "refuse"


def _has_unconfirmed_attempt(run: EpisodeRun) -> bool:
    """Return True while the run has an unconfirmed job or pending durable submission."""
    if run.card.get("unconfirmed_job"):
        return True
    if run.card.get("batch"):
        with contextlib.suppress(jobs.JobStoreError, OSError):
            durable = run.durable_child()
            if durable is not None and durable.submission is not None:
                return True
    return False


def _move_with_exdev_fallback(src: Path, dst: Path, on_copy: Callable[[os.stat_result], object] | None = None) -> None:
    """Atomically move ``src`` to ``dst``, using copy-beside-then-replace when across filesystems.

    A copy is a different file from ``src``: ``on_copy`` gets its stat before it takes ``dst``'s name.
    """
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    staged = stage_beside(src, dst)
    try:
        if on_copy is not None:
            on_copy(staged.stat())
        os.replace(staged, dst)
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    src.unlink(missing_ok=True)


PUBLISH_MTIME_SLACK = 2.0  # seconds: FAT and some NAS shares keep two-second modification times


def _publish_journal_path(staging: Path, coord: JobCoordinator) -> Path:
    # Kept with the server's run records, not in staging, so a worker that writes staging cannot forge one.
    return coord.runs_dir() / "publish-journals" / f"{staging.name}.json"


def _plain_under(path: Path, root: Path) -> bool:
    """True when ``path`` sits below ``root`` with no ``..`` and no symlinked folder between them."""
    if ".." in path.parts or path == root or not path.is_relative_to(root):
        return False
    probe = root
    for part in path.relative_to(root).parts[:-1]:
        probe /= part
        if probe.is_symlink():
            return False
    return True


# What a share or filesystem that cannot sync answers; EIO and the rest mean the data may not be on disk.
FSYNC_UNSUPPORTED = FSYNC_UNSUPPORTED_ERRNOS | frozenset({errno.EBADF, errno.EROFS})


def _fsync(path: Path, *, folder: bool = False) -> None:
    """Flush a file, or a folder's entries, to disk; excuse a share that cannot sync, never an I/O error."""
    try:
        if folder:
            fsync_directory(path)
        else:
            fsync_file(path, ignore_errnos=FSYNC_UNSUPPORTED)
    except (FileNotFoundError, PermissionError):
        return  # gone, or not this user's to open: nothing here to flush
    except OSError as exc:
        if exc.errno not in FSYNC_UNSUPPORTED:
            raise


def _flush_publish(paths: list[Path]) -> None:
    """Make moved files and their folder entries durable before the journal that can undo them goes."""
    for path in paths:
        if path.is_file() and not path.is_symlink():
            _fsync(path)
    for folder in sorted({path.parent for path in paths}, key=str):
        _fsync(folder, folder=True)


def _write_journal(journal: Path, entries: list[dict]) -> None:
    """Persist a publish journal; a share that cannot sync folders is excused, as in ``_fsync``."""
    write_atomic(journal, json.dumps(entries))
    _fsync(journal.parent, folder=True)


def _drop_journal(journal: Path, entries: list[dict]) -> None:
    """Remove a finished publish's journal before its backups go; on an I/O error put it back and raise."""
    journal.unlink(missing_ok=True)
    try:
        _fsync(journal.parent, folder=True)
    except OSError:
        with contextlib.suppress(OSError):  # best effort: recovery can still find the backups this boot
            _write_journal(journal, entries)
        raise


def _journal_paths(entries: list[dict]) -> list[Path]:
    return [Path(p) for entry in entries for p in (entry["src"], entry["dst"], *entry["backups"])]


def _published_by_journal(entry: dict, dst: Path, backups: list[Path]) -> bool:
    """True when ``dst`` is the very file a journal entry moved there, not an original or another file of its size.

    The inode tells them apart. The device number is left out: a network share gets a new one each time it is
    mounted, and recovery runs after a restart.
    """
    if dst.is_symlink() or not dst.is_file():
        return False
    if entry["had_original"] and not any(p.is_file() for p in backups):
        return False
    st = dst.stat()
    return (
        st.st_ino == entry["ino"]
        and st.st_size == entry["size"]
        and abs(st.st_mtime - entry["mtime"]) <= PUBLISH_MTIME_SLACK
    )


def _settle_publish_journal(staging: Path, coord: JobCoordinator) -> list[str] | None:
    """Finish or undo a publish that a kill left part done, so the destination never keeps a partial set.

    A publish whose every file reached its destination is kept, and its destinations are returned. Any other is
    moved back into staging, the originals it replaced are restored, and ``[]`` is returned. ``None`` means an
    entry could not be restored: keep the journal, staging and the backups.
    """
    staging = staging.resolve()
    journal = _publish_journal_path(staging, coord)
    raw = read_json(journal, [], strict=True, invalid_raises=True)
    if not raw:
        return []
    root = coord.downloads_dir().resolve()
    entries: list[tuple[dict, Path, Path, list[Path]]] = []
    try:
        for item in raw:
            src, dst = Path(item["src"]), Path(item["dst"])
            backups = [Path(p) for p in item["backups"]]
            # Checked now, not when written: a worker can swap a staging folder for a symlink after the kill.
            if not _plain_under(src, staging) or not all(_plain_under(p, root) for p in (dst, *backups)):
                raise ValueError("path outside the downloads folder")
            if type(item["ino"]) is not int or type(item["size"]) is not int or type(item["mtime"]) not in (int, float):
                raise ValueError("bad file stamp")
            entries.append((item, src, dst, backups))
    except (KeyError, TypeError, ValueError) as exc:
        raise OSError(f"Invalid publish journal {journal.name}") from exc
    with contextlib.ExitStack() as stack:
        for lock_dir in sorted({dst.parent.resolve() for _, _, dst, _ in entries}, key=str):
            stack.enter_context(_publish_lock(lock_dir))
        if read_json(journal, [], strict=True, invalid_raises=True) != raw:
            return None  # settled or rewritten while this waited for the locks: act on nothing stale
        if all(not src.exists() and _published_by_journal(item, dst, backups) for item, src, dst, backups in entries):
            _flush_publish(_journal_paths(raw))
            _drop_journal(journal, raw)
            for *_, backups in entries:
                for backup in backups:
                    with contextlib.suppress(OSError):
                        backup.unlink(missing_ok=True)
            return [str(dst) for _, _, dst, _ in entries]
        restored = True
        for item, src, dst, backups in reversed(entries):
            try:
                if _published_by_journal(item, dst, backups):
                    if src.exists():
                        dst.unlink()
                    else:
                        src.parent.mkdir(parents=True, exist_ok=True)
                        _move_with_exdev_fallback(dst, src)
                backup = next((p for p in backups if p.is_file() and not p.is_symlink()), None)
                if backup is not None:
                    if dst.exists() or dst.is_symlink():
                        restored = False  # another file holds the destination now: the backup is the only original
                    else:
                        os.replace(backup, dst)
            except OSError:
                restored = False
        if not restored:
            return None
        _flush_publish(_journal_paths(raw))
        journal.unlink(missing_ok=True)
        return []


def _taken_over(run: EpisodeRun) -> bool:
    """True when another attempt owns the run's child now: its staging and publish journal are no longer this run's."""
    if run.card.get("outcome"):
        return bool(run.card.get("stale_result"))
    try:
        run.verify_ownership()
    except jobs.AttemptConflict:
        with contextlib.suppress(OSError):
            child = run.durable_child()
            return child is not None and child.state not in jobs.TERMINAL_CHILD_STATES  # an ended child is no one's
        return True
    except OSError:  # the job store, unreadable: cannot tell, so leave it to the owner or the startup sweep
        return True
    except ValueError:
        return False  # the job is gone, so no attempt owns its staging
    return False


def _discard_staging(staging: Path, coord: JobCoordinator) -> bool:
    """Delete a run's staging folder, first settling any interrupted publish; keep it, and say so, when that fails."""
    with contextlib.suppress(OSError):
        if _settle_publish_journal(staging, coord) is not None:
            shutil.rmtree(staging, ignore_errors=True)
            return True
    return False


def settle_publish_journals(records: Iterable[jobs.DownstreamJob], coordinator: JobCoordinator | None = None) -> None:
    """At startup, settle each interrupted publish whose attempt will not resume (a worker that forgot it, say).

    A live attempt's resumed run settles its own journal when it publishes again.
    """
    coord = current_coordinator(coordinator)
    live = {
        (job.id, child.id)
        for job in records
        if job.state in jobs.ACTIVE_JOB_STATES
        for child in job.children
        if child.attempt_job_id
    }
    runs_dir = coord.runs_dir()
    journals_dir = runs_dir / "publish-journals"
    if not journals_dir.is_dir():
        return
    for journal in sorted(journals_dir.glob("*.json")):
        try:
            card = read_run_card(journal.stem, coordinator=coord, strict=True)
        except OSError:
            continue
        if card is None:
            if live:
                continue
        elif (card.get("batch"), card.get("childId")) in live:
            continue
        _discard_staging(_staging_root(coord) / journal.stem, coord)


def _publish_staged_direct_outputs(
    run: EpisodeRun,
    staging: Path,
    out: Path,
    files: list[str],
    remote_staging: str,
    *,
    require_video: bool,
    no_mux: bool = False,
    policy: str = "refuse",
    overwrite: bool = False,
) -> tuple[Literal["downloaded", "kept"], list[str]]:
    """Validate staged outputs, enforce attempt ownership and destination locks, and publish atomically."""
    if not files:
        raise JobFailed("Downloader completed without reported output")
    coord = run.coordinator
    staging_resolved = _validate_staging_dir(staging, coord)
    run.verify_ownership()
    try:
        kept = _settle_publish_journal(staging_resolved, coord)
    except OSError as exc:
        raise JobFailed(f"Failed to recover an interrupted publish: {no_credentials(exc)}") from exc
    if kept is None:
        raise JobFailed("Failed to recover an interrupted publish")
    if kept:
        return "downloaded", kept
    effective_policy = "replace" if overwrite else str(policy or "refuse").strip().lower()
    if effective_policy not in ("replace", "skip", "keep_both", "refuse"):
        effective_policy = "refuse"
    prefix = remote_staging.replace("\\", "/").rstrip("/") + "/"
    local_prefix = str(staging).replace("\\", "/").rstrip("/") + "/"
    resolved_prefix = str(staging_resolved).replace("\\", "/").rstrip("/") + "/"
    staged_entries: list[tuple[Path, Path, bool]] = []
    seen_rel: set[Path] = set()
    for raw_name in files:
        norm = str(raw_name).replace("\\", "/")
        rel_text = norm
        for candidate_prefix in (prefix, local_prefix, resolved_prefix):
            if norm.startswith(candidate_prefix):
                rel_text = norm.removeprefix(candidate_prefix)
                break
        if not rel_text or rel_text.startswith("/") or (len(rel_text) >= 2 and rel_text[1] == ":"):
            raise JobFailed("Downloader reported no expected file in the output directory")
        rel_path = Path(rel_text)
        if ".." in rel_path.parts or not rel_path.parts or rel_path.parts[0] == ".backup":
            raise JobFailed("Downloader reported no expected file in the output directory")
        src = staging_resolved / rel_path
        probe = staging_resolved
        for part in rel_path.parts:
            probe = probe / part
            if probe.is_symlink():
                raise JobFailed("Downloader reported no expected file in the output directory")
        try:
            src_resolved = src.resolve()
        except (OSError, RuntimeError) as exc:
            raise JobFailed("Downloader reported no expected file in the output directory") from exc
        if not src_resolved.is_relative_to(staging_resolved) or not src.is_file():
            raise JobFailed("Downloader reported no expected file in the output directory")
        if rel_path in seen_rel:
            continue
        seen_rel.add(rel_path)
        staged_entries.append((rel_path, src, _is_direct_video_file(src, no_mux=no_mux)))
    # Also publish validated auxiliary outputs written into staging (subtitle sidecars, --include-sample).
    for dirpath, dirnames, filenames in os.walk(staging_resolved, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d != ".backup")
        for dname in list(dirnames):
            if (cur / dname).is_symlink():
                raise JobFailed("Downloader reported no expected file in the output directory")
        for fname in sorted(filenames):
            src = cur / fname
            if src.is_symlink():
                raise JobFailed("Downloader reported no expected file in the output directory")
            if not src.is_file():
                continue
            rel_path = src.relative_to(staging_resolved)
            if rel_path in seen_rel:
                continue
            seen_rel.add(rel_path)
            staged_entries.append((rel_path, src, _is_direct_video_file(src, no_mux=no_mux)))
    if require_video and not any(is_video for *_, is_video in staged_entries):
        raise JobFailed("Downloader reported no expected file in the output directory")

    downloads_root = coord.downloads_dir()
    target_dir = jobs.direct_output_path(str(out), downloads_root)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_resolved = target_dir.resolve()

    lock_dirs = sorted(
        {
            target_resolved,
            *((target_resolved / rel_path.parent) for rel_path, *_ in staged_entries),
        },
        key=lambda p: str(p),
    )
    with contextlib.ExitStack() as stack:
        for lock_dir in lock_dirs:
            stack.enter_context(_publish_lock(lock_dir))
        run.verify_ownership()
        target_dir = jobs.direct_output_path(str(out), downloads_root)
        planned: list[tuple[Path, Path, Path]] = []
        # Destination -> the staged file that will be written there.
        claimed_dsts: dict[Path, Path] = {}
        skipped_count = 0
        # A sidecar or standalone track named after a video (movie.en.srt) goes with the number keep_both gives it.
        videos = [rel for rel, _, is_video in staged_entries if is_video]
        owner_of: dict[Path, Path] = {}
        for rel, _, is_video in staged_entries:
            owners = [v for v in videos if v.parent == rel.parent and rel.name.startswith(f"{v.stem}.")]
            if owners and not is_video:
                owner_of[rel] = max(owners, key=lambda v: len(v.stem))
        numbered_stems: dict[Path, str] = {}
        for rel_path, src, _ in sorted(staged_entries, key=lambda entry: not entry[2]):
            dst = target_dir / rel_path
            if (owner := owner_of.get(rel_path)) in numbered_stems:
                dst = dst.with_name(numbered_stems[owner] + rel_path.name[len(owner.stem) :])
            tails = [rel.name[len(rel_path.stem) :] for rel, video in owner_of.items() if video == rel_path]
            parent = target_dir
            for part in rel_path.parts[:-1]:
                parent = parent / part
                if parent.is_symlink():
                    raise JobFailed(f"Destination path uses a symbolic link: {parent.name}")
            if dst.is_symlink() or (dst.parent.exists() and not dst.parent.resolve().is_relative_to(target_resolved)):
                raise JobFailed(f"Destination path is invalid: {dst.name}")
            if dst.is_dir() and not dst.is_symlink():
                raise JobFailed(f"Destination path is a directory: {dst.name}")
            # Under keep_both a video and its companions are numbered together when any of their names is taken.
            group = [dst, *(dst.with_name(dst.stem + t) for t in tails)] if effective_policy == "keep_both" else [dst]
            if any(p.exists() or p.is_symlink() or claimed_dsts.get(p, rel_path) != rel_path for p in group):
                if effective_policy == "skip":
                    skipped_count += 1
                    skipped_list = run.card.get("skipped_files")
                    if not isinstance(skipped_list, list):
                        skipped_list = []
                        run.card["skipped_files"] = skipped_list
                    if str(dst) not in skipped_list:
                        skipped_list.append(str(dst))
                    continue
                if effective_policy == "keep_both":
                    numbered_stems[rel_path] = _keep_both_stem(dst, tails, claimed_dsts)
                    dst = dst.with_name(numbered_stems[rel_path] + dst.suffix)
                elif effective_policy != "replace":
                    raise JobFailed(f"Destination file already exists: {dst.name}")
            claimed_dsts[dst] = rel_path
            if effective_policy == "keep_both":
                # Hold the companions' names now so a later video group cannot take them first.
                for rel, video in owner_of.items():
                    if video == rel_path:
                        claimed_dsts[dst.with_name(dst.stem + rel.name[len(rel_path.stem) :])] = rel
            planned.append((rel_path, src, dst))

        if not planned and skipped_count:
            return "kept", []

        moved: list[tuple[Path, Path]] = []
        backups: list[tuple[Path, Path]] = []
        journal = _publish_journal_path(staging_resolved, coord)
        try:
            # Recorded before the first move, so a kill part way through is settled by the next publish or cleanup.
            entries = []
            for index, (_, src, dst) in enumerate(planned):
                stamp = src.stat()
                entries.append(
                    {
                        "src": str(src),
                        "dst": str(dst),
                        "had_original": effective_policy == "replace" and dst.exists(),
                        # Beside the destination: one filesystem, and out of the staging a worker can write.
                        "backups": [str(dst.parent / f".downstream-backup-{run.id}-{index}.tmp")],
                        "ino": stamp.st_ino,  # a rename keeps it; a copy across filesystems records its own
                        "size": stamp.st_size,
                        "mtime": stamp.st_mtime,
                    }
                )
            _write_journal(journal, entries)

            def note_copy(entry: dict, copy: os.stat_result) -> None:
                entry.update(ino=copy.st_ino, size=copy.st_size, mtime=copy.st_mtime)
                _write_journal(journal, entries)

            for (_, src, dst), entry in zip(planned, entries, strict=True):
                run.verify_ownership()
                dst.parent.mkdir(parents=True, exist_ok=True)
                if effective_policy == "replace" and dst.exists():
                    backup = Path(entry["backups"][0])
                    os.replace(dst, backup)
                    backups.append((dst, backup))
                moved.append((src, dst))  # first: a cross-device copy can land and then fail to remove its source
                _move_with_exdev_fallback(src, dst, lambda copy, entry=entry: note_copy(entry, copy))
            _flush_publish(_journal_paths(entries))
            _drop_journal(journal, entries)
        except (OSError, jobs.AttemptConflict) as exc:
            undone = True
            for src, dst in reversed(moved):
                try:
                    if src.exists():
                        dst.unlink(missing_ok=True)
                    else:
                        _move_with_exdev_fallback(dst, src)
                except OSError:
                    undone = False
            for dst, backup in reversed(backups):
                try:
                    os.replace(backup, dst)
                except OSError:
                    undone = False
            if undone:
                with contextlib.suppress(OSError):
                    _flush_publish(_journal_paths(entries))
                    journal.unlink(missing_ok=True)
            if isinstance(exc, jobs.AttemptConflict):
                raise
            raise JobFailed(f"Failed to publish download atomically: {no_credentials(exc)}") from exc
        for _, backup in backups:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
    return "downloaded", [str(dst) for _, _, dst in planned]


def _submit_direct(
    run: EpisodeRun,
    request: jobs.NormalizedJobRequest,
    child: jobs.JobChild,
    out: Path,
    *,
    require_video: bool,
    no_mux: bool = False,
) -> tuple[Literal["downloaded", "kept"], str, str]:
    if problem := free_space_problem():
        run.failure_stage = "storage"
        raise JobFailed(problem)
    effective = request.runtime_options()
    dl, own = effective["options"], effective["service_options"]
    assert isinstance(dl, dict) and isinstance(own, dict) and request.service
    coord = run.coordinator
    backend_name, active_engine = resolve_worker(request.service, coordinator=coord)
    run.card["backend"] = backend_name
    if "--cdm" not in dl and dl.get("--remote") is not True:
        cdm_problem = no_cdm(request.service, engine=active_engine) if backend_name else no_cdm(request.service)
        if cdm_problem:
            run.failure_stage = "cdm"
            raise JobFailed(cdm_problem)
    existing_policy = _resolve_direct_existing_file_policy(dl, active_engine, backend_name, coord)
    staging_root = _staging_root(coord)
    if staging_root.is_symlink():
        raise JobFailed("Invalid staging directory")
    staging = staging_root / run.id
    staging.mkdir(parents=True, exist_ok=True)
    _validate_staging_dir(staging, coord)
    remote = seen_by_worker(backend_name, staging, coord)
    run.card["staging_dir"] = str(staging)
    payload = {options.name_of(k): v for k, v in dl.items()}
    payload.update(
        service=request.service,
        title_id=request.title_id,
        output_dir=remote,
        service_params={options.name_of(k): v for k, v in own.items()},
    )
    if child.request.selector:
        payload["wanted"] = [child.request.selector]
    marker = _unpublished_marker(coord, child)
    if marker.exists():
        payload["force"] = True  # an undelivered attempt's completion receipt would skip this download
    run.card["command"] = options.command_line(payload)
    run.save()
    try:
        try:
            marker.touch()
        except OSError as exc:
            run.failure_stage = "storage"
            raise JobFailed(f"Could not prepare the download: {no_credentials(exc)}") from exc
        is_remote_worker = not coord.is_builtin_backend(backend_name)
        files = (
            run_job_retrying(payload, run, backend=backend_name) if is_remote_worker else run_job_retrying(payload, run)
        )
        effective_no_mux = no_mux or bool(run.card.get("effective_no_mux"))
        active_job_id = str(run.card.get("job_id") or "")
        if files and (_staging_has_files(staging) or is_remote_worker):
            outcome, _ = _publish_staged_direct_outputs(
                run,
                staging,
                out,
                files,
                remote,
                require_video=require_video,
                no_mux=effective_no_mux,
                policy=existing_policy,
            )
            return outcome, "", ""
        out_remote = (
            seen_by_worker(backend_name, out, coord, allow_cached=True, job_id=active_job_id)
            if (files or (run.card.get("skipped_files") or []))
            else remote
        )
        with _publish_lock(out):
            run.verify_ownership()
            return _direct_output_outcome(
                files,
                run.card.get("skipped_files") or [],
                run.card.get("already_present") or [],
                out,
                out_remote,
                require_video=require_video,
                no_mux=effective_no_mux,
                skipped_titles=run.card.get("skipped_titles") or [],
            )
    finally:
        if not _has_unconfirmed_attempt(run) and not _taken_over(run) and _discard_staging(staging, coord):
            run.card.pop("staging_dir", None)


def run_direct_child(
    job: jobs.DownstreamJob,
    child: jobs.JobChild,
    *,
    coordinator: JobCoordinator | None = None,
) -> None:
    with on_coordinator(coordinator) as coord:
        request, batch = job.request, job.id
        service = request.service
        assert service and request.title_id
        run = EpisodeRun({}, {"service": service}, "direct", batch=batch, direct_child=child, coordinator=coord)
        try:
            dl = request.runtime_options()["options"]
            require_video = not (isinstance(dl, dict) and any(dl.get(flag) for flag in NON_VIDEO_FLAGS))
            no_mux = bool(isinstance(dl, dict) and dl.get("--no-mux"))
            existing_backend = child.attempt_backend or (child.submission.backend if child.submission else "")
            run.card["backend"] = existing_backend
            if child.attempt_job_id or child.submission:
                recovered = resume_durable_attempt(run, batch, child, existing_backend)
                if recovered == "finished":
                    return
                out = _prepare_direct_output(run, request)
                if recovered == "downloaded":
                    active_backend = str(run.card.get("backend") or existing_backend)
                    active_job_id = str(run.card.get("job_id") or child.attempt_job_id or "")
                    output_files = run.card.get("output_files") or []
                    staging: Path | None = None
                    if raw_staging := run.card.get("staging_dir"):
                        candidate = Path(str(raw_staging))
                        with contextlib.suppress(JobFailed):
                            _validate_staging_dir(candidate, coord)
                            staging = candidate
                    if staging is None:
                        staging = _reported_staging_dir(
                            run.card.get("reported_output_dir"),
                            active_backend,
                            coord,
                            job_id=active_job_id,
                        )
                    recovery_engine: SyncEngine | None = None
                    with contextlib.suppress(EngineError, JobFailed):
                        recovery_engine = coord.resolve_engine(
                            active_backend,
                            job_id=active_job_id,
                            allow_cached=True,
                        )
                    existing_policy = _resolve_direct_existing_file_policy(
                        dl if isinstance(dl, Mapping) else {},
                        recovery_engine,
                        active_backend,
                        coord,
                    )
                    try:
                        if (
                            staging is not None
                            and output_files
                            and (
                                _staging_has_files(staging)
                                or _publish_journal_path(staging, coord).exists()
                                or not coord.is_builtin_backend(active_backend)
                            )
                        ):
                            remote_staging = str(
                                run.card.get("reported_output_dir")
                                or seen_by_worker(
                                    active_backend, staging, coord, allow_cached=True, job_id=active_job_id
                                )
                            )
                            outcome, _ = _publish_staged_direct_outputs(
                                run,
                                staging,
                                out,
                                output_files,
                                remote_staging,
                                require_video=require_video,
                                no_mux=no_mux or bool(run.card.get("effective_no_mux")),
                                policy=existing_policy,
                            )
                            _delivered(coord, child)
                            run.finish(outcome, "", "")
                            return
                        skipped_files = run.card.get("skipped_files") or []
                        remote = (
                            seen_by_worker(active_backend, out, coord, allow_cached=True, job_id=active_job_id)
                            if (output_files or skipped_files)
                            else str(out)
                        )
                        with _publish_lock(out):
                            run.verify_ownership()
                            outcome, cause, detail = _direct_output_outcome(
                                output_files,
                                skipped_files,
                                run.card.get("already_present") or [],
                                out,
                                remote,
                                require_video=require_video,
                                no_mux=no_mux or bool(run.card.get("effective_no_mux")),
                                skipped_titles=run.card.get("skipped_titles") or [],
                            )
                        _delivered(coord, child)
                        run.finish(outcome, cause, detail)
                        return
                    finally:
                        if (
                            staging is not None
                            and not _has_unconfirmed_attempt(run)
                            and not _taken_over(run)
                            and _discard_staging(staging, coord)
                        ):
                            run.card.pop("staging_dir", None)
            else:
                out = _prepare_direct_output(run, request)
            outcome, cause, detail = _submit_direct(
                run, request, child, out, require_video=require_video, no_mux=no_mux
            )
            _delivered(coord, child)
            run.finish(outcome, cause, detail)
        except jobs.AttemptConflict as error:
            run.finish("stale", no_credentials(error))
        except (JobFailed, OSError, EngineError, ValueError) as error:
            raw_code = getattr(error, "error_code", "")
            run.failure_code = raw_code.value if hasattr(raw_code, "value") else str(raw_code)
            if getattr(error, "proxy_down", False):
                run.failure_code = "INVALID_PROXY"
            run.finish(
                "stopped" if getattr(error, "status", "") == "cancelled" else "failed",
                getattr(error, "cause", str(error)),
                auth_failed=run.failure_code == "AUTH_FAILED",
            )


def start_direct_worker(
    batch: str,
    *,
    reservation: StartReservation | None = None,
    coordinator: JobCoordinator | None = None,
) -> threading.Thread | None:
    coord = current_coordinator(coordinator)
    store = coord.job_store()
    worker: dict = {"kind": "direct", "episodes": [], "stubs": {}, "closed": False}

    def release() -> None:
        coord.unregister_direct_worker(batch, store=store)

    def work() -> None:
        with on_coordinator(coord):
            try:
                while True:
                    with coord.jobs_lock:
                        job = store.get_job(batch)
                        if not job or job.state not in jobs.ACTIVE_JOB_STATES:
                            release()
                            return
                        held = job.state == "paused" or coord.pause_all_active or batch in coord.paused_jobs
                        child = next(
                            (
                                c
                                for c in job.children
                                if c.state in jobs.ACTIVE_CHILD_STATES
                                and (not held or c.attempt_job_id or c.submission)
                            ),
                            None,
                        )
                        if child is None:
                            release()
                            return
                    run_direct_child(job, child)
            except Exception as error:
                try:
                    pause_job(batch, True)
                finally:
                    with coord.jobs_lock:
                        release()
                print(f"Direct job paused: {no_credentials(error)}", flush=True)

    return coord.start_direct_worker(batch, worker, work, store=store, reservation=reservation)


def run_episodes(
    config: dict,
    settings: dict,
    episodes: list,
    manual: bool,
    replace: bool,
    kind: str,
    batch: str | None = None,
    numbering: dict | None = None,
    extra: dict | None = None,
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
    saved_series: dict | None = None,
    target_service: str = "",
) -> int:
    with on_coordinator(coordinator) as coord:
        return _run_episodes_in_context(
            coord,
            config,
            settings,
            episodes,
            manual,
            replace,
            kind,
            batch,
            numbering,
            extra,
            saved_series,
            inst=inst,
            target_service=target_service,
        )


def _run_episodes_in_context(
    coord: JobCoordinator,
    config: dict,
    settings: dict,
    episodes: list,
    manual: bool,
    replace: bool,
    kind: str,
    batch: str | None = None,
    numbering: dict | None = None,
    extra: dict | None = None,
    saved_series: dict | None = None,
    *,
    inst: Mapping | None = None,
    target_service: str = "",
) -> int:
    inst_name = _inst_name(inst)
    inst_kw = {"inst": inst} if inst is not None else {}
    imported_map = coord.imported_at
    refreshed: set[int] = set()
    series = config.get("series") or {}
    saved_series = series if saved_series is None else saved_series  # the series before this download's numbering
    failures, started = 0, time.monotonic()

    def finish(run: EpisodeRun, ep: dict, show: dict, out: Path, label: str, sxxeyy: str) -> None:
        """What follows a download: parts joined, the file named, its audio checked, Sonarr's import."""
        nonlocal failures
        try:
            run.verify_ownership()
        except jobs.AttemptConflict as conflict:
            run.finish("stale", no_credentials(conflict))
            return
        if kind in ("auto", "burst"):  # a click says nothing of when it came out
            if not inst:  # the release time is learnt once, from the main Sonarr's tries
                note_availability(ep, out, True, parse_time(run.card["started"]))
                learn_release(ep, show, settings)
        try:

            def on_step(step: str, parts: int) -> None:
                run.card["parts"] = parts
                run.step(step)

            finalize(
                out,
                sxxeyy,
                show.get("file_name") or ep["series"]["title"],
                show.get("join_parts", True),
                show.get("episode_name") or "joined",
                on_step,
                bool(show.get("programmes")),
            )
            check_audio(
                out,
                accepted_audio(show, config, ep.get("series")),
                replace and bool(show.get("asked_audio") and ep.get("hasFile")),
            )
            check_subs(out, accepted_subs(show, config))
            lacking = lacks_preferred(out, show, config)  # read now: Sonarr moves the file away
            run.card["size"] = sum(f.stat().st_size for f in videos_in(out))  # for the job's sum
            if download_only(show, config):
                where = seen_by("sonarr_downloads", out, **inst_kw)
                run.say(f"{label}: downloaded but not imported (download only). It waits in {where}")
                run.step("done")
                run.finish(
                    "kept",
                    "Download only: not imported",
                    f"The download waits in {where}",
                )
                after_download(
                    ep,
                    show,
                    run,
                    [f"{where}/{f.relative_to(out).as_posix()}" for f in videos_in(out)],
                    False,
                    **inst_kw,
                )
                notify_series(
                    show,
                    settings,
                    "success",
                    f"Downloaded, not imported: {label}",
                    f"Download only: the file waits in {where}. Import or delete it in Activity, Waiting in downloads.",
                    batch=batch,
                    details=episode_details(ep, show, run),
                )
                return
            run.step("importing")
            if group := ep.get("_covered"):
                import_episode(ep, out, replace, covered=group, **inst_kw)
            else:
                import_episode(ep, out, replace, **inst_kw)
        except jobs.AttemptConflict as conflict:
            run.finish("stale", no_credentials(conflict))
            return
        except Kept as e:
            # Deliberate: the library keeps its better (or equal) file; ours waits in the downloads folder.
            run.say(f"{label}: not imported, the library keeps its file: {e}")
            changed = isinstance(e, FileChanged)  # each reason a whole text, for tools/i18n/extract.py to find
            if changed:  # Upgrades would take this download's answer for the file Sonarr imported meanwhile
                for member in ep.get("_covered") or [ep]:
                    if member.get("id"):
                        forget_download_answer(member["id"], **inst_kw)
            run.finish(
                "kept",
                f"Not replaced: {e}" if changed else f"Not better: {e}",
                f"The download waits in {seen_by('sonarr_downloads', out, **inst_kw)}",
            )
            notify_series(
                show,
                settings,
                "warning",
                f"Kept the existing file: {label}",
                (f"Not replaced: {e}." if changed else f"Not better: {e}.")
                + f"\nThe new download is in {seen_by('sonarr_downloads', out, **inst_kw)}; delete it or import it by hand.",
                batch=batch,
            )
            return
        except (
            RuntimeError,
            subprocess.CalledProcessError,
            *SONARR_ERRORS,
        ) as e:
            # The files stay in the downloads folder: nothing is imported, nothing is downloaded again.
            if (
                run.card.get("step") == "importing"
            ):  # downloaded whole, only Sonarr's import failed: an import is what's left
                run.say(f"{label}: {e}")  # to do, not a download (by mj23au, #10)
                where = seen_by("sonarr_downloads", out, **inst_kw)
                run.finish(
                    "import",
                    str(e),
                    f"Downloaded; Sonarr didn't import it. Import it from Waiting in downloads: {where}",
                )
                notify_series(
                    show,
                    settings,
                    "warning",
                    f"Import needed: {label}",
                    f"Downloaded, but Sonarr didn't import it: {e}\nImport it from Activity, Waiting in downloads ({where}).",
                    batch=batch,
                )
                return
            with counted:
                failures += 1
            run.say(f"{label}: {e}")
            run.finish("failed", str(e), f"The files are in {seen_by('sonarr_downloads', out, **inst_kw)}")
            notify_series(
                show,
                settings,
                "error",
                f"Not imported: {label}",
                f"{e}\nThe files are in {seen_by('sonarr_downloads', out, **inst_kw)}.",
                batch=batch,
            )
            return
        if not videos_in(out):
            shutil.rmtree(out, ignore_errors=True)  # Sonarr moved the file: nothing left to keep
        if not inst:  # the daily check asks the main Sonarr: another one's episodes are not its
            service_ep = run.card.get("serviceEpisode") or sxxeyy
            for member in ep.get("_covered") or [ep]:
                note_upgrade(member, show, service_ep, lacking)
        if lacking:
            run.say(
                f"{label}: no {lacking} audio yet. The service is checked once a day, and the episode is downloaded again when it comes"
            )
        run.say(f"{label}: downloaded and imported by Sonarr")
        run.step("done")
        for member in ep.get("_covered") or [ep]:
            imported_map[(inst_name, member["id"])] = time.monotonic()
        run.finish("downloaded", "", "Imported by Sonarr")
        after_download(ep, show, run, [], True, **inst_kw)
        finale = FINALES.get(str(ep.get("finaleType") or ""), "")  # the end of a season or of the series: said
        notify_series(
            show,
            settings,
            "success",
            f"Downloaded: {label}{f' · {finale}' if finale else ''}",
            "Imported by Sonarr.",
            batch=batch,
            details=episode_details(ep, show, run),
        )

    def finishing_loop() -> None:
        """One episode at a time, in the order they were downloaded, while the next ones download."""
        nonlocal failures
        with on_coordinator(coord):
            while (job := finishing.get()) is not None:
                run, lock = job[0], job[-1]
                current.run = run
                try:
                    finish(*job[:-1])
                except Exception as e:  # never leave the next ones unfinished
                    with counted:
                        failures += 1
                    if not run.card.get("ended"):
                        run.say(f"{job[4]}: {type(e).__name__}: {e}")
                        run.finish("failed", f"{type(e).__name__}: {e}")
                        notify_series(
                            job[2],
                            settings,
                            "error",
                            f"Not imported: {job[4]}",
                            f"{type(e).__name__}: {e}\nThe files are in {seen_by('sonarr_downloads', job[3], **inst_kw)}.",
                            batch=batch,
                        )
                finally:
                    lock.__exit__(None, None, None)

    finishing: queue.Queue = queue.Queue()
    counted = threading.Lock()  # failures, counted by both
    finisher = threading.Thread(target=finishing_loop, daemon=True)
    finisher.start()
    with coord.jobs_lock:
        worker = next(
            (j for j in coord.batch_jobs.get(batch or "", []) if j["episodes"] is episodes),
            None,
        )
        grouped = worker.setdefault("grouped", set()) if worker is not None else set()

    try:
        ep_iter = job_episodes(episodes, batch, **inst_kw)
        for ep in ep_iter:
            key = queued_id(inst_name or None, ep["id"])
            with coord.jobs_lock:  # its turn; add_to_job must not slip in between
                if (coord.waiting.get(key) or {}).get("batch") == batch:  # its own stub, never another job's
                    coord.waiting.pop(key, None)
                taken_out = (batch, key) in coord.unqueued
                coord.unqueued.discard((batch, key))
                already_grouped = ep["id"] in grouped
            if taken_out or already_grouped:
                continue  # removed or already handled by a combined file
            durable = coord.durable_child(batch, ep["id"], inst_name or None)
            if durable and durable.state in jobs.TERMINAL_CHILD_STATES:
                continue
            tvdb = ep["series"]["tvdbId"]
            raw_show = series.get(tvdb)
            if raw_show and not (durable and (durable.attempt_job_id or durable.submission)):
                if not sources.managed(raw_show) or ((not manual or kind == "burst") and ep.get("hasFile")):
                    raw_show = None
                else:
                    if not manual and coord.discover_due and tvdb not in refreshed:
                        if not wanted_automatically(raw_show, ep, datetime.now(timezone.utc), **inst_kw):
                            continue
                        refreshed.add(tvdb)
                        coord.discover_due(ep["series"], raw_show)
                    raw_show = selection_for_series(raw_show, tvdb, coord, automatic=not manual or kind == "burst")
                    if listing_id := (extra or {}).get("listing_id"):
                        raw_show = {**raw_show, "_listing_id": listing_id}
            multi = is_multi_source(raw_show) or bool(
                raw_show
                and raw_show.get("fallback")
                and len(sources.series_sources(raw_show)) > 1
                and episode_profiles(raw_show, config, ep["seasonNumber"])
            )
            if (
                raw_show
                and not multi
                and target_service
                and season_page(sources.materialize_single_source(raw_show), ep["seasonNumber"]).get("service")
                != target_service
            ):
                if batch and durable:
                    coord.job_store().fail_child(batch, durable.id, jobs.FailureClassification("child", "title"))
                failures += 1
                continue
            if raw_show and not multi and isinstance(raw_show.get("sources"), (list, tuple)) and raw_show["sources"]:
                raw_show = sources.materialize_single_source(raw_show)
            if not raw_show or (
                not multi and (not raw_show.get("service") or not (raw_show.get("title") or raw_show.get("programmes")))
            ):
                if batch and durable:
                    coord.job_store().fail_child(batch, durable.id, jobs.FailureClassification("child", "title"))
                continue  # separate programmes need no series URL: each episode finds its own
            show = raw_show
            wanted_kw: dict = {"inst": inst} if inst is not None else {}
            if not manual and not wanted_automatically(show, ep, datetime.now(timezone.utc), **wanted_kw):
                continue
            # its numbering may now name other episodes: held unless picked by hand (a release burst is automatic)
            if (not manual or kind == "burst") and (why := order_changed(show, ep["series"])):
                if kind == "burst":
                    now_s = time.time()
                    with held_lock:  # syncs of other Sonarrs note theirs at the same time
                        for stale in [k for k, at in held_bursts.items() if now_s - at > 86400]:  # a day on: long over
                            del held_bursts[stale]
                        held_bursts[(inst_name, ep["id"])] = now_s
                if first_warning(f"order:{ep['series']['tvdbId']}:{ep['series'].get('seasonType')}"):
                    notify_series(
                        show,
                        settings,
                        "warning",
                        f"Episode order changed: {ep['series']['title']}",
                        f"{why}. New episodes of this series are not downloaded until you check its numbering in DownStream.",
                    )
                continue
            multi_show: dict = raw_show
            sxxeyy = f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
            label = f"{ep['series']['title']} {sxxeyy}" + (f" ({inst_name})" if inst_name else "")
            if multi:
                multi_show = (
                    with_options(raw_show, extra)
                    if extra is not None
                    else with_job_options(raw_show, batch, coordinator=coord)
                )
                ordered_initial = sources.ordered_sources(multi_show, config)
                initial_pages = [
                    _page_with_numbering(s, ep["seasonNumber"], numbering, default_service=target_service)
                    for s in ordered_initial
                ]
                strict_target = bool(target_service)
                scoped_pages = (
                    [p for p in initial_pages if p["service"] == target_service] if strict_target else initial_pages
                )
                show = next(
                    (p for p in scoped_pages if target_service and p["service"] == target_service),
                    scoped_pages[0] if scoped_pages else initial_pages[0],
                )
                persisted_svc = (
                    (durable.submission.service if durable.submission else durable.attempt_service)
                    if durable and (durable.attempt_job_id or durable.submission)
                    else None
                )
                persisted_title = (
                    (durable.submission.title_id if durable.submission else durable.attempt_title)
                    if durable and (durable.attempt_job_id or durable.submission)
                    else None
                )
                if persisted_svc:
                    matched_page = next(
                        (
                            p
                            for p in initial_pages
                            if p["service"] == persisted_svc
                            and (not persisted_title or str(p.get("title") or "") == persisted_title)
                        ),
                        next((p for p in initial_pages if p["service"] == persisted_svc), None),
                    )
                    if matched_page is not None:
                        show = matched_page
                service_sxxeyy = (
                    sxxeyy if show.get("programmes") else service_episode(show, ep["seasonNumber"], ep["episodeNumber"])
                )
                if not service_sxxeyy:
                    for alt_page in scoped_pages:
                        if alt_code := (
                            sxxeyy
                            if alt_page.get("programmes")
                            else service_episode(alt_page, ep["seasonNumber"], ep["episodeNumber"])
                        ):
                            show, service_sxxeyy = alt_page, alt_code
                            break
            else:
                show = _page_with_numbering(
                    raw_show, ep["seasonNumber"], numbering, default_service=target_service
                )  # a season on a page of its own downloads from there
                show = (
                    with_options(show, extra) if extra is not None else with_job_options(show, batch, coordinator=coord)
                )  # retry's own options or job options, over the series' own
                service_sxxeyy = (
                    sxxeyy if show.get("programmes") else service_episode(show, ep["seasonNumber"], ep["episodeNumber"])
                )
            if not service_sxxeyy:
                if batch and durable:
                    coord.job_store().fail_child(batch, durable.id, jobs.FailureClassification("child", "title"))
                if (
                    manual and kind not in AUTOMATIC
                ):  # picked by hand: a card says why, where Catch-Up learns it is over (#509), not a silent skip
                    EpisodeRun(ep, show, kind, sxxeyy, batch, **inst_kw, coordinator=coord).finish(
                        "failed",
                        f"The series' episode offset puts {sxxeyy} before the first episode on {show['service']}",
                        "Check the series' numbering",
                    )
                continue  # the episode offset puts it before the service's first episode
            base_ep, base_sxxeyy, base_label = ep, sxxeyy, label
            # With a single listing, lock the combined file before opening an automatic run.
            combined_known = multi and len(initial_pages) == 1 and not (manual or durable)
            if multi and not combined_known:
                group = [base_ep]
                if durable and durable.covered_items and (durable.attempt_job_id or durable.submission):
                    try:
                        sonarr_name = inst_name or None
                        expected_keys = tuple(sorted(durable.covered_items))
                        matched_group: list[dict] | None = None
                        search_pages = [show, *(p for p in initial_pages if p is not show)]
                        for cand_page in search_pages:
                            cand_group = same_service_episode(cand_page, base_ep, **inst_kw)
                            cand_keys = tuple(sorted({jobs.episode_item(sonarr_name, m["id"]).id for m in cand_group}))
                            if len(cand_group) > 1 and cand_keys == expected_keys:
                                matched_group = cand_group
                                show = cand_page
                                service_sxxeyy = (
                                    base_sxxeyy
                                    if show.get("programmes")
                                    else service_episode(show, base_ep["seasonNumber"], base_ep["episodeNumber"])
                                )
                                break
                        if matched_group is None:
                            raise jobs.AttemptConflict("The combined episode mapping changed")
                        group = matched_group
                    except (requests.RequestException, ValueError, jobs.AttemptConflict) as error:
                        failures += 1
                        EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord).finish(
                            "failed", no_credentials(error)
                        )
                        continue
            else:
                try:
                    group = same_service_episode(show, ep, **inst_kw)
                    if durable and durable.covered_items and len(group) == 1:
                        raise jobs.AttemptConflict("The combined episode mapping changed")
                except (requests.RequestException, ValueError, jobs.AttemptConflict) as error:
                    failures += 1
                    EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord).finish(
                        "failed", no_credentials(error)
                    )
                    continue
            if len(group) > 1:
                selected = {item["id"]: item for item in episodes}
                group = [selected.get(m["id"], m) for m in group]
                sxxeyy = multi_sxxeyy(group)
                ep = {**base_ep, "_covered": group}
                label = f"{base_ep['series']['title']} {sxxeyy}" + (f" ({inst_name})" if inst_name else "")
            out = episode_folder(ep, **inst_kw)
            if (
                out.is_symlink()
            ):  # a link named like ours (another writer of the shared folder): never downloaded through,
                out.unlink(
                    missing_ok=True
                )  # never taken for one that waits; the link alone goes, not its target (#117)
                print(
                    f"{label}: {out.name} in the downloads folder was a link, removed",
                    flush=True,
                )
            if out.exists() and not (out / AUDIO_ADD).is_file() and videos_in(out) and not durable:
                print(f"{label}: already in the downloads folder ({out.name}), waiting for Sonarr to import it")
                with episode_lock(out) as mine:
                    if manual and mine:  # asked for by hand: say why nothing happens, not a silent skip
                        run = EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord)
                        run.say(f"{label}: a download already waits in {seen_by('sonarr_downloads', out, **inst_kw)}")
                        run.finish(
                            "failed",
                            "A download of this episode already waits in the downloads folder",
                            "Import it or delete it in Activity, Waiting in downloads, then try again",
                        )
                continue

            siblings = tuple(episode_folder(m, **inst_kw) for m in group if m["id"] != ep["id"])
            lock = episode_lock(
                out,
                covered=siblings,
                wait_until=(lambda: coord.durable_work_pending(batch, ep["id"], inst_name or None))
                if durable
                else None,
            )
            if not lock.__enter__():
                lock.__exit__(None, None, None)
                print(f"{label}: already being downloaded by another run")
                continue
            handed, run = False, None
            sibling_lock = None
            try:
                if batch and durable and len(group) > 1:
                    try:
                        coord.job_store().claim_episodes(batch, durable.id, [m["id"] for m in group])
                    except jobs.AttemptConflict as error:
                        failures += 1
                        EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord).finish(
                            "failed", no_credentials(error)
                        )
                        continue
                if len(group) > 1:
                    with coord.jobs_lock:
                        grouped.update(m["id"] for m in group)
                if (
                    imported_map.get((inst_name, ep["id"]), 0) > started and not replace
                ):  # a release burst got it since the list was made
                    print(f"{label}: imported meanwhile, nothing to download")
                    if batch and durable:
                        coord.job_store().complete_child(batch, durable.id)
                    continue
                observing = bool(durable and (durable.attempt_job_id or durable.submission))
                if not observing:
                    clear_marked_audio_folder(out)
                # A previous attempt may have started from another member of this same group.
                waiting = (
                    None
                    if observing
                    else next(
                        (
                            folder
                            for folder in (out, *siblings)
                            if not folder.is_symlink()
                            and folder.exists()
                            and not (folder / AUDIO_ADD).is_file()
                            and videos_in(folder)
                        ),
                        None,
                    )
                )
                if waiting:
                    if not (manual or durable):
                        print(
                            f"{label}: already in the downloads folder ({waiting.name}), waiting for Sonarr to import it"
                        )
                        continue
                    run = EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord)
                    run.say(f"{label}: a download already waits in {seen_by('sonarr_downloads', waiting, **inst_kw)}")
                    run.finish(
                        "failed",
                        "A download of this episode already waits in the downloads folder",
                        "Import it or delete it in Activity, Waiting in downloads, then try again",
                    )
                    continue
                if not observing and (full := free_space_problem()):
                    print(f"{label}: {full}", flush=True)
                    if manual:
                        run = EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord)
                        run.failure_stage = "storage"
                        run.finish("failed", full, "Make room in the downloads folder")
                    continue
                if not observing and (full := library_space_problem(ep["series"], **inst_kw)):
                    print(f"{label}: {full}", flush=True)
                    if manual:
                        run = EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord)
                        run.failure_stage = "storage"
                        run.finish("failed", full, "Make room in the library")
                    continue
                run = EpisodeRun(ep, show, kind, service_sxxeyy, batch, **inst_kw, coordinator=coord)
                if numbering is not None and (
                    not _is_scoped_numbering(numbering, default_service=target_service)
                    or _numbering_applies_to_source(numbering, show, default_service=target_service)
                ):  # this download's own numbering: a retry asks the service the same again
                    run.card["numbering"] = numbering
                if replace:  # Replace anyway: a retry, or the episode queued again, replaces too
                    run.card["replace"] = True
                if run.card.get("numbering") is not None or replace:
                    run.save()
                if batch and durable and observing:
                    existing_backend = durable.attempt_backend or (
                        durable.submission.backend if durable.submission else ""
                    )
                    outcome = resume_durable_attempt(run, batch, durable, existing_backend)
                    if outcome == "downloaded":
                        resumed_show, resumed_selector, resumed_service = _resumed_output_target(
                            show, service_sxxeyy, run.card
                        )
                        output_state = inspect_episode_output(
                            resumed_show, resumed_selector, out, run.card.get("already_present")
                        )
                        if output_state.status == "complete":
                            finish(run, ep, show, out, label, sxxeyy)
                        elif output_state.status == "archived":
                            shutil.rmtree(out, ignore_errors=True)
                            run.say(f"{label}: skipped (already in completion archive)")
                            run.finish(
                                "kept",
                                "Skipped: already in completion archive",
                                _archive_titles(list(output_state.archived)),
                            )
                        else:
                            if output_state.status == "incomplete":
                                run.say(
                                    f"{label}: {output_state.found_parts} of {output_state.expected_parts} "
                                    f"parts on {resumed_service}, waiting for the rest"
                                )
                            shutil.rmtree(out, ignore_errors=True)
                            run.say(f"{label}: not on {resumed_service} yet{output_state.missing_suffix}")
                            run.finish("unavailable", f"Not on {resumed_service} yet{output_state.missing_suffix}")
                    elif outcome == "finished" and run.card.get("outcome") == "failed":
                        resumed_show, resumed_selector, _ = _resumed_output_target(show, service_sxxeyy, run.card)
                        if (
                            inspect_episode_output(
                                resumed_show, resumed_selector, out, run.card.get("already_present")
                            ).status
                            == "incomplete"
                        ):
                            shutil.rmtree(out, ignore_errors=True)
                    if outcome != "submit":
                        continue
                    if out.exists() and not videos_in(out):
                        shutil.rmtree(out, ignore_errors=True)
                    if multi:
                        if len(group) > 1:
                            with coord.jobs_lock:
                                grouped.difference_update(m["id"] for m in group if m["id"] != base_ep["id"])
                        coord.job_store().release_episodes(batch, durable.id)
                        if hasattr(lock, "shrink_to_base"):
                            lock.shrink_to_base()
                        ep, group, sxxeyy, label = base_ep, [base_ep], base_sxxeyy, base_label
                elif batch and durable and not await_job_resume(run, batch):
                    run.finish("stopped")
                    continue
                if not multi and show.get(
                    "programmes"
                ):  # each episode its own programme: found by its title, or its pasted URL (#17)
                    run.card["backend"] = ""
                    run.save()
                    try:
                        match = programme_for(show, ep, config, manual, **inst_kw)
                    except Unmatched as e:
                        run.say(f"{label}: {e}, not downloaded")
                        run.card["notOn"] = show["service"]  # aired, just not found there: not "not out yet"
                        run.finish("unavailable", str(e))
                        if first_warning(f"{out.name}:programme"):
                            notify_series(
                                show,
                                settings,
                                "warning",
                                f"No programme found yet: {label}",
                                f"{e}.\nIt is looked for again once a day.",
                                batch=batch,
                            )
                        continue
                    except (EngineError, JobFailed, requests.RequestException) as e:
                        run.say(f"{label}: looking for its programme on {show['service']}: {e}")
                        raw_code = getattr(e, "error_code", "")
                        run.failure_code = raw_code.value if hasattr(raw_code, "value") else str(raw_code)
                        run.finish(
                            "failed",
                            f"Looking for its programme on {show['service']}: {e}",
                            auth_failed=run.failure_code == "AUTH_FAILED",
                        )
                        continue
                    show = {
                        **show,
                        "title": match["title"],
                    }  # this episode's own programme, for this download only
                    service_sxxeyy = match["code"]
                    run.card["serviceEpisode"] = service_sxxeyy
                    run.say(f"{label}: matched to {match['name']} on {show['service']} (by {match['how']})")
                if not multi:
                    on_service = f" as {service_sxxeyy}" if service_sxxeyy != sxxeyy else ""
                    run.say(f"{label}: downloading from {show['service']}{on_service}")
                wanted_langs = {
                    "audio": accepted_audio(show, config, ep.get("series"))
                    if not show.get("_bypass_audio_accept")
                    and (show.get("audio_accept") or (config.get("settings") or {}).get("audio_accept"))
                    else [],
                    "subtitles": [] if show.get("_bypass_subs_accept") else accepted_subs(show, config),
                }

                def no_language(e: "Missing") -> None:
                    """Out, but in none of the languages accepted: not downloaded, tried again like an episode not out yet."""
                    langs, found = (
                        " or ".join(e.accepted),
                        ", ".join(sorted(e.found)) or "none",
                    )
                    if e.kind == "audio":  # whole sentences, each its own: they are translated as they are
                        why, title = (
                            f"No {langs} audio on {show['service']} yet (it has {found})",
                            f"No {langs} audio yet: {label}",
                        )
                    else:
                        why, title = (
                            f"No {langs} subtitles on {show['service']} yet (it has {found})",
                            f"No {langs} subtitles yet: {label}",
                        )
                    run.say(f"{label}: {why}, not downloaded")
                    run.finish("unavailable", why)
                    if first_warning(f"{out.name}:{e.kind}"):
                        notify_series(
                            show,
                            settings,
                            "warning",
                            title,
                            f"{why}. The episode is tried again at each sync, and downloaded when one is there.",
                            batch=batch,
                            details=episode_details(ep, show),
                        )

                def ask(
                    wanted: str,
                    profile: str = "",
                    use: dict | None = None,
                    cached_parts: list[dict] | None = None,
                    allow_note_answer: bool = True,
                    note_targets: list | None = None,
                    note_generate_dv: bool | None = None,
                ) -> None:
                    use = use or show  # the series as it downloads: its own service, or its fallback
                    _clear_ended_attempt(run, coord)
                    run.card["backend"] = ""
                    backend_name = ""
                    noted_ids: list[int] = []
                    try:
                        # saved before anything below can end the attempt: a Retry of it asks the same again
                        if use.get("asked_video"):
                            run.card["video_override"] = use["asked_video"]
                        if use.get("asked_audio"):
                            run.card["audio_override"] = use["asked_audio"]
                        backend_name, active_engine = resolve_worker(use["service"], config, coordinator=coord)
                        run.card["backend"] = backend_name
                        request = download_request(use, config, wanted, out, active_engine)
                        if backend_name:
                            request["output_dir"] = seen_by_worker(backend_name, out, coord)
                        if profile:  # a fallback profile, its login refused with the series' own
                            request["profile"] = profile
                        if stamps := (extra or {}).get("profile_stamps"):
                            reviewed = stamps.get(str(ep["id"]))
                            if isinstance(reviewed, (list, tuple)):
                                reviewed = use.get("_profile_stamp") or reviewed[0]
                            use = {**use, "_profile_stamp": reviewed}
                            if use["_profile_stamp"] and "profile" not in (ladder_of(use, config) or {}):
                                raise ValueError("Profile changed. Review this download again.")
                        listing = listed_once(
                            use,
                            config,
                            request,
                            active_engine,
                            cached=cached_parts if not profile else None,
                        )  # one sign-in for both checks
                        if any(wanted_langs.values()):
                            tracks = tracks_on_service(use, config, request, active_engine, listing=listing)
                            if ladder_of(use, config) and (tracks is None or missing_language(tracks, wanted_langs)):
                                # the ladder's range and codec filters can leave a language out, or fail alone
                                tracks = tracks_on_service(use, config, request, active_engine)
                            if tracks is not None and (kind := missing_language(tracks, wanted_langs)):
                                raise Missing(kind, wanted_langs[kind], tracks[kind])
                        listed_fallback = {}
                        if (
                            apply_ladder(use, config, request, active_engine, listed_fallback, listing=listing)
                            and allow_note_answer
                            and (use is show or multi)
                            and ep.get("id")
                            and not use.get("asked_video")
                        ):
                            eff_dv = bool(request.get("generate_dv")) if note_generate_dv is None else note_generate_dv
                            for member in ep.get("_covered") or [ep]:
                                if member.get("id"):
                                    note_download_answer(
                                        member["id"],
                                        multi_show if multi else show,
                                        config,
                                        eff_dv,
                                        target=(
                                            None if multi else [use["service"], str(use.get("title") or ""), wanted]
                                        ),
                                        targets=note_targets if multi else None,
                                        season=member.get("seasonNumber"),
                                        **inst_kw,
                                    )  # its best now: Upgrades needn't ask again soon
                                    noted_ids.append(member["id"])
                        asked = {
                            k: v
                            for k, v in request.items()
                            if k
                            not in (
                                "service",
                                "title_id",
                                "wanted",
                                "output_dir",
                                "debug",
                            )
                        }
                        trace(
                            f"asking for {request['service']} {request['title_id']} {wanted}, into {request['output_dir']}"
                        )
                        trace(
                            "options: "
                            + (
                                ", ".join(f"{k}={options.HIDDEN.sub('//***@', str(v))}" for k, v in asked.items())
                                or "none"
                            )
                        )  # no proxy password in the log
                        is_remote_worker = bool(backend_name and not coord.is_builtin_backend(backend_name))
                        run.card["setup"] = (
                            setup_of(request, active_engine, backend=backend_name)
                            if is_remote_worker
                            else setup_of(request, active_engine)
                        )
                        run.save()  # serve's run_job hands this to Activity, whose Stop action cancels it
                        try:
                            if is_remote_worker:
                                run_job_retrying(request, run, backend=backend_name)
                            else:
                                run_job_retrying(request, run)
                        except (JobFailed, EngineError) as err:
                            if (
                                not listed_fallback
                                or not missing_video_codec(err)
                                or getattr(err, "status", "") == "cancelled"
                                or run.card.get("unconfirmed_job")
                                or videos_in(out)
                            ):
                                raise
                            run.say(f"{label}: unlisted codec unavailable, trying the listed ladder step")
                            run.card["setup"] = (
                                setup_of(listed_fallback, active_engine, backend=backend_name)
                                if is_remote_worker
                                else setup_of(listed_fallback, active_engine)
                            )
                            run.save()
                            if is_remote_worker:
                                run_job_retrying(listed_fallback, run, backend=backend_name)
                            else:
                                run_job_retrying(listed_fallback, run)
                    except Missing:
                        for mid in noted_ids:
                            forget_download_answer(mid, **inst_kw)
                        run.observe_authentication(use["service"], backend_name, "validated")
                        raise
                    except (JobFailed, EngineError, ValueError) as error:
                        for mid in noted_ids:
                            forget_download_answer(mid, **inst_kw)
                        if getattr(error, "error_code", "") == "AUTH_FAILED":
                            run.observe_authentication(use["service"], backend_name, "needs_user_action")
                        raise
                    if not videos_in(out):
                        for mid in noted_ids:
                            forget_download_answer(mid, **inst_kw)
                    run.observe_authentication(use["service"], backend_name, "validated")

                def _release_sibling_lock() -> None:
                    nonlocal sibling_lock
                    if hasattr(lock, "shrink_to_base"):
                        lock.shrink_to_base()
                    if sibling_lock is not None:
                        try:
                            sibling_lock.__exit__(None, None, None)
                        finally:
                            sibling_lock = None

                def _release_durable_claim() -> None:
                    if batch and durable:
                        coord.job_store().release_episodes(batch, durable.id)

                def _reset_multi_attempt() -> None:
                    nonlocal ep, group, sxxeyy, label
                    # A single automatic listing owns its group for the whole run, across profile retries.
                    if not combined_known:
                        _release_sibling_lock()
                        ep, group, sxxeyy, label = base_ep, [base_ep], base_sxxeyy, base_label
                    if not videos_in(out):
                        _clear_ended_attempt(run, coord)
                        _release_durable_claim()

                handled_meanwhile = False
                lost_lock = False

                def _prepare_combined_for(cand_show: dict) -> str | None:
                    """Resolve combined episodes for ``cand_show``; return an error reason if unavailable."""
                    nonlocal ep, group, sxxeyy, label, sibling_lock, handled_meanwhile, lost_lock
                    if combined_known:
                        return None
                    _reset_multi_attempt()
                    cand_group = same_service_episode(cand_show, base_ep, **inst_kw)
                    if len(cand_group) <= 1:
                        return None
                    selected = {item["id"]: item for item in episodes}
                    cand_group = [selected.get(m["id"], m) for m in cand_group]
                    cand_siblings = tuple(episode_folder(m, **inst_kw) for m in cand_group if m["id"] != base_ep["id"])
                    if cand_siblings:
                        if hasattr(lock, "expand"):
                            acquired = lock.expand(
                                cand_siblings,
                                wait_until=(lambda: coord.durable_work_pending(batch, base_ep["id"], inst_name or None))
                                if durable
                                else None,
                            )
                            if not acquired:
                                if not lock.held:
                                    lost_lock = True
                                    return "stopped"
                                return "combined episode is already being downloaded by another run"
                        else:
                            sib_lock = episode_lock(cand_siblings[0], covered=cand_siblings[1:])
                            if not sib_lock.__enter__():
                                sib_lock.__exit__(None, None, None)
                                return "combined episode is already being downloaded by another run"
                            sibling_lock = sib_lock
                        with coord.jobs_lock:
                            already_grouped_now = base_ep["id"] in grouped
                        if already_grouped_now or (
                            imported_map.get((inst_name, base_ep["id"]), 0) > started and not replace
                        ):
                            _release_sibling_lock()
                            handled_meanwhile = True
                            return "handled"
                        waiting_sib = (
                            None
                            if observing
                            else next(
                                (
                                    folder
                                    for folder in (out, *cand_siblings)
                                    if not folder.is_symlink()
                                    and folder.exists()
                                    and not (folder / AUDIO_ADD).is_file()
                                    and videos_in(folder)
                                ),
                                None,
                            )
                        )
                        if waiting_sib is not None:
                            _release_sibling_lock()
                            return f"a combined download already waits in {seen_by('sonarr_downloads', waiting_sib, **inst_kw)}"
                    group = cand_group
                    sxxeyy = multi_sxxeyy(cand_group)
                    ep = {**base_ep, "_covered": cand_group}
                    label = f"{base_ep['series']['title']} {sxxeyy}" + (f" ({inst_name})" if inst_name else "")
                    return None

                def _persist_multi_attempt(cand_show: dict) -> None:
                    if not (batch and durable):
                        return
                    store = coord.job_store()
                    svc = cand_show["service"]
                    ttl = str(cand_show.get("title") or "")
                    if len(group) > 1:
                        store.claim_episodes(batch, durable.id, [m["id"] for m in group], service=svc, title=ttl)
                    else:
                        store.set_child_source(batch, durable.id, svc, ttl)

                def _claim_winning_combined() -> None:
                    if combined_known or len(group) <= 1:
                        return
                    with coord.jobs_lock:
                        grouped.update(m["id"] for m in group)

                def _saved_source_for(cand_show: dict) -> dict:
                    saved_top = saved_series.get(base_ep["series"]["tvdbId"]) or {}
                    for saved_src in sources.series_sources(saved_top):
                        saved_page = season_page(saved_src, base_ep["seasonNumber"])
                        if sources.listing_key(saved_page) == sources.listing_key(cand_show):
                            return saved_page
                    if cand_show.get("_selection"):
                        return cand_show
                    return season_page(sources.materialize_single_source(saved_top), base_ep["seasonNumber"])

                missed = None  # its own service has it in none of the languages accepted: the fallback's turn
                asked_from = show  # the service last asked, its own or its fallback: a sign-in retry asks it again
                error = cause = None  # this episode's own: the login-fallback check below must never see the last one's
                error_code = ""
                probe_unresolved_programme = False
                if multi:
                    probe_errors: list[tuple[dict, str, Exception]] = []
                    multi_cancelled = False
                    multi_failed_early = False
                    all_probed_cleanly = False
                    try:
                        if rank_episode_sources is _DEFAULT_RANK_EPISODE_SOURCES:
                            ranked_candidates, probe_errors, _, all_probed_cleanly = _probe_and_rank_episode_sources(
                                multi_show,
                                base_ep,
                                config,
                                out,
                                target_service=target_service,
                                strict_target=strict_target,
                                numbering=numbering,
                                saved_source_fn=_saved_source_for,
                                run=run,
                                manual=manual,
                                coordinator=coord,
                            )
                        else:
                            ranked_candidates = rank_episode_sources(
                                multi_show,
                                base_ep,
                                config,
                                out,
                                target_service=target_service,
                                coordinator=coord,
                            )
                            if strict_target:
                                ranked_candidates = [c for c in ranked_candidates if c.get("service") == target_service]
                    except JobFailed as e:
                        if e.status == "cancelled":
                            multi_cancelled = True
                            ranked_candidates = []
                        else:
                            probe_errors.append((show, service_sxxeyy, e))
                            ranked_candidates = []

                    if stamp := ((extra or {}).get("profile_stamps") or {}).get(str(base_ep["id"])):
                        if isinstance(stamp, (list, tuple)):
                            if (
                                ranked_candidates
                                and (ranked_candidates[0].get("decision") or {}).get("stamp") != stamp[0]
                            ):
                                ranked_candidates = []
                            ranked_candidates = [
                                c for c in ranked_candidates if (c.get("decision") or {}).get("stamp") in stamp
                            ]
                            for candidate in ranked_candidates:
                                candidate["show"] = {
                                    **candidate["show"],
                                    "_profile_stamp": candidate["decision"]["stamp"],
                                }
                        else:
                            ranked_candidates = [
                                c for c in ranked_candidates if (c.get("decision") or {}).get("stamp") == stamp
                            ]
                        if not ranked_candidates:
                            probe_errors.append(
                                (
                                    show,
                                    service_sxxeyy,
                                    ValueError("Selected tracks changed. Review this download again."),
                                )
                            )

                    if multi_cancelled:
                        shutil.rmtree(out, ignore_errors=True)
                        run.say(f"\r\n{label}: stopped")
                        run.finish("stopped")
                        continue

                    if not ranked_candidates:
                        if probe_errors:
                            failed_page, failed_sxxeyy, last_exc = probe_errors[-1]
                            show = asked_from = failed_page
                            probe_unresolved_programme = not failed_sxxeyy
                            service_sxxeyy = failed_sxxeyy or base_sxxeyy
                            run.card["service"] = failed_page["service"]
                            run.card["serviceEpisode"] = service_sxxeyy
                            if numbering is None or not _numbering_applies_to_source(
                                numbering, failed_page, default_service=target_service
                            ):
                                run.card.pop("numbering", None)
                            if isinstance(last_exc, _WrongNumberError):
                                why = str(last_exc)
                                run.say(f"{label}: {why}, not downloaded")
                                tell_failure(
                                    run,
                                    why,
                                    lambda: notify_series(
                                        failed_page,
                                        settings,
                                        "error",
                                        f"Failed: {label}",
                                        f"{why}.\n{last_exc.notify_hint}",
                                        batch=batch,
                                    ),
                                )
                                with counted:
                                    failures += 1
                                run.finish("failed", why, last_exc.card_hint)
                                continue
                            elif isinstance(last_exc, JobFailed):
                                error, cause, error_code = (
                                    no_credentials(last_exc),
                                    no_credentials(last_exc.cause),
                                    last_exc.error_code,
                                )
                            else:
                                error = cause = no_credentials(last_exc)
                                raw_code = getattr(last_exc, "error_code", "")
                                error_code = raw_code.value if hasattr(raw_code, "value") else str(raw_code)
                    else:
                        prev_service = ""
                        multi_note_targets = (
                            sources.canonical_upgrade_targets(
                                [
                                    [c["show"]["service"], str(c["show"].get("title") or ""), c["service_sxxeyy"]]
                                    for c in ranked_candidates
                                ]
                            )
                            if all_probed_cleanly
                            else None
                        )
                        multi_any_dv = any(bool(c.get("generate_dv")) for c in ranked_candidates)
                        for cand_idx, cand in enumerate(ranked_candidates):
                            cand_show = cand["show"]
                            cand_sxxeyy = cand["service_sxxeyy"]
                            cand_parts = cand.get("cached_parts")
                            has_next = cand_idx + 1 < len(ranked_candidates)
                            show = asked_from = cand_show
                            service_sxxeyy = cand_sxxeyy
                            run.card.pop("already_present", None)
                            run.card.pop("profile", None)
                            run.card.pop("video_override", None)
                            run.card.pop("audio_override", None)
                            if numbering is not None and _numbering_applies_to_source(
                                numbering, cand_show, default_service=target_service
                            ):
                                run.card["numbering"] = numbering
                            else:
                                run.card.pop("numbering", None)
                            run.card.update(service=cand_show["service"], serviceEpisode=cand_sxxeyy)
                            try:
                                if combined_why := _prepare_combined_for(cand_show):
                                    if handled_meanwhile or lost_lock:
                                        break
                                    raise ValueError(combined_why)
                            except (requests.RequestException, ValueError) as e:
                                _reset_multi_attempt()
                                error = cause = no_credentials(e)
                                error_code = ""
                                missed = None
                                if has_next:
                                    run.say(f"{label}: {cand_show['service']} skipped ({error}), trying next source")
                                    prev_service = cand_show["service"]
                                    continue
                                break
                            if cand_idx == 0:
                                on_service = f" as {cand_sxxeyy}" if cand_sxxeyy != sxxeyy else ""
                                run.say(f"{label}: downloading from {cand_show['service']}{on_service}")
                            else:
                                run.card["fallback"] = prev_service
                                run.say(f"{label}: trying next source {cand_show['service']} as {cand_sxxeyy}")
                            if wrong_hit := cand.get("wrong_match"):
                                how = "its absolute number" if wrong_hit.get("match") == "absolute" else "its title"
                                orig_code = cand.get("orig_sxxeyy") or base_sxxeyy
                                what = (
                                    f"not listed on {cand_show['service']} as {orig_code}"
                                    if wrong_hit.get("unlisted")
                                    else f"{orig_code} on {cand_show['service']} is a different episode"
                                )
                                run.say(f"{label}: {what}; found by {how} as {cand_sxxeyy} instead")
                                own = {k: cand_show[k] for k in NUMBERING if k in cand_show}
                                run.card.update(
                                    serviceEpisode=cand_sxxeyy,
                                    numbering={
                                        **own,
                                        "service": cand_show["service"],
                                        "title": str(cand_show.get("title") or ""),
                                        "episode_map": {
                                            **(own.get("episode_map") or {}),
                                            base_sxxeyy: cand_sxxeyy,
                                        },
                                    },
                                )
                            elif title_hit := cand.get("title_match"):
                                how = "its absolute number" if title_hit.get("match") == "absolute" else "its title"
                                orig_code = cand.get("orig_sxxeyy") or base_sxxeyy
                                run.say(
                                    f"{label}: not on {cand_show['service']} as {orig_code}, found by {how} as {cand_sxxeyy}"
                                )
                                own = {k: cand_show[k] for k in NUMBERING if k in cand_show}
                                run.card.update(
                                    serviceEpisode=cand_sxxeyy,
                                    numbering={
                                        **own,
                                        "service": cand_show["service"],
                                        "title": str(cand_show.get("title") or ""),
                                        "episode_map": {
                                            **(own.get("episode_map") or {}),
                                            base_sxxeyy: cand_sxxeyy,
                                        },
                                    },
                                )
                            wanted_langs = {
                                "audio": accepted_audio(cand_show, config, ep.get("series"))
                                if not cand_show.get("_bypass_audio_accept")
                                and (
                                    cand_show.get("audio_accept") or (config.get("settings") or {}).get("audio_accept")
                                )
                                else [],
                                "subtitles": []
                                if cand_show.get("_bypass_subs_accept")
                                else accepted_subs(cand_show, config),
                            }
                            cand_allow_note = all_probed_cleanly and cand_idx == 0 and not target_service
                            try:
                                cand_num_override = _numbering_applies_to_source(
                                    numbering, cand_show, default_service=target_service
                                ) and numbering_overrides(
                                    _saved_source_for(cand_show), numbering, base_ep, default_service=target_service
                                )
                                if (
                                    not cand.get("wrong_checked")
                                    and not cand_num_override
                                    and len(group) == 1
                                    and not cand_show.get("programmes")
                                    and int(cand_show.get("parts") or 0) <= 1
                                    and base_sxxeyy not in (cand_show.get("episode_map") or {})
                                    and (wrong := wrong_number(cand_show, base_ep, cand_sxxeyy, run)) is not None
                                ):
                                    if not wrong.get("service"):
                                        if wrong.get("untrusted"):
                                            why = f"{cand_show['service']}'s listing does not match this series' titles"
                                            notify_hint = "Check this series' page and Numbering, then try again."
                                            card_hint = "Check this series' page and Numbering, then try again"
                                        else:
                                            why = f"{cand_sxxeyy} on {cand_show['service']} is another episode, by its title"
                                            notify_hint = "Check its Numbering, then try again."
                                            card_hint = (
                                                "Check this series' Numbering (its episode table), then try again"
                                            )
                                        if has_next:
                                            run.say(f"{label}: {why}, trying next source")
                                            prev_service = cand_show["service"]
                                            _reset_multi_attempt()
                                            continue
                                        run.say(f"{label}: {why}, not downloaded")
                                        tell_failure(
                                            run,
                                            why,
                                            lambda: notify_series(
                                                cand_show,
                                                settings,
                                                "error",
                                                f"Failed: {label}",
                                                f"{why}.\n{notify_hint}",
                                                batch=batch,
                                            ),
                                        )
                                        with counted:
                                            failures += 1
                                        run.finish("failed", why, card_hint)
                                        multi_failed_early = True
                                        break
                                    how = "its absolute number" if wrong.get("match") == "absolute" else "its title"
                                    what = (
                                        f"not listed on {cand_show['service']} as {cand_sxxeyy}"
                                        if wrong.get("unlisted")
                                        else f"{cand_sxxeyy} on {cand_show['service']} is a different episode"
                                    )
                                    run.say(f"{label}: {what}; found by {how} as {wrong['service']} instead")
                                    own = {k: cand_show[k] for k in NUMBERING if k in cand_show}
                                    run.card.update(
                                        serviceEpisode=wrong["service"],
                                        numbering={
                                            **own,
                                            "service": cand_show["service"],
                                            "title": str(cand_show.get("title") or ""),
                                            "episode_map": {
                                                **(own.get("episode_map") or {}),
                                                base_sxxeyy: wrong["service"],
                                            },
                                        },
                                    )
                                    cand_sxxeyy = service_sxxeyy = wrong["service"]
                                    cand_parts = None

                                try:
                                    _persist_multi_attempt(cand_show)
                                except jobs.AttemptConflict as conflict:
                                    _reset_multi_attempt()
                                    error = cause = no_credentials(conflict)
                                    error_code = ""
                                    missed = None
                                    break

                                ask(
                                    cand_sxxeyy,
                                    use=cand_show,
                                    cached_parts=cand_parts,
                                    allow_note_answer=cand_allow_note,
                                    note_targets=multi_note_targets,
                                    note_generate_dv=multi_any_dv,
                                )
                                if (
                                    not videos_in(out)
                                    and not _valid_already_present(run.card.get("already_present"))
                                    and int(cand_show.get("parts") or 0) <= 1
                                    and len(group) == 1
                                    and (found := by_title(cand_show, base_ep, cand_sxxeyy, run))
                                ):
                                    other = found["service"]
                                    how = "its absolute number" if found.get("match") == "absolute" else "its title"
                                    run.say(
                                        f"{label}: not on {cand_show['service']} as {cand_sxxeyy}, found by {how} as {other}"
                                    )
                                    cand_sxxeyy = service_sxxeyy = other
                                    own = {k: cand_show[k] for k in NUMBERING if k in cand_show}
                                    run.card.update(
                                        serviceEpisode=other,
                                        numbering={
                                            **own,
                                            "service": cand_show["service"],
                                            "title": str(cand_show.get("title") or ""),
                                            "episode_map": {
                                                **(own.get("episode_map") or {}),
                                                base_sxxeyy: other,
                                            },
                                        },
                                    )
                                    ask(
                                        other,
                                        use=cand_show,
                                        allow_note_answer=cand_allow_note,
                                        note_targets=multi_note_targets,
                                        note_generate_dv=multi_any_dv,
                                    )

                                landed = bool(videos_in(out))
                                archived_hit = not landed and bool(
                                    _sonarr_archive_hit(cand_show, cand_sxxeyy, run.card.get("already_present"))
                                )
                                if landed or archived_hit:
                                    _claim_winning_combined()
                                    if not landed and not combined_known:
                                        _release_sibling_lock()
                                    missed = None
                                    error = cause = None
                                    error_code = ""
                                    break
                                _reset_multi_attempt()
                                if has_next:
                                    run.say(f"{label}: not on {cand_show['service']}, trying next source")
                                    prev_service = cand_show["service"]
                                    continue
                            except Missing as e:
                                _reset_multi_attempt()
                                missed = e
                                error = cause = None
                                error_code = ""
                                if has_next:
                                    run.say(
                                        f"{label}: no accepted {e.kind} on {cand_show['service']}, trying next source"
                                    )
                                    prev_service = cand_show["service"]
                                    continue
                                break
                            except JobFailed as e:
                                if e.status == "cancelled":
                                    _reset_multi_attempt()
                                    multi_cancelled = True
                                    break
                                error, cause, error_code = (
                                    no_credentials(e),
                                    no_credentials(e.cause),
                                    e.error_code,
                                )
                                missed = None
                                if has_next and not videos_in(out):
                                    _reset_multi_attempt()
                                    run.say(f"{label}: {cand_show['service']} failed ({error}), trying next source")
                                    prev_service = cand_show["service"]
                                    continue
                                if not videos_in(out):
                                    _reset_multi_attempt()
                                break
                            except (EngineError, ValueError) as e:
                                error = cause = no_credentials(e)
                                raw_code = getattr(e, "error_code", "")
                                error_code = raw_code.value if hasattr(raw_code, "value") else str(raw_code)
                                missed = None
                                if has_next and not videos_in(out):
                                    _reset_multi_attempt()
                                    run.say(f"{label}: {cand_show['service']} failed ({error}), trying next source")
                                    prev_service = cand_show["service"]
                                    continue
                                if not videos_in(out):
                                    _reset_multi_attempt()
                                break

                        if handled_meanwhile:
                            run.say(f"{label}: imported meanwhile, nothing to download")
                            run.finish("kept", "Imported meanwhile by another download")
                            continue
                        if lost_lock:
                            run.finish("stopped")
                            continue
                        if multi_failed_early:
                            continue
                        if multi_cancelled:
                            shutil.rmtree(out, ignore_errors=True)
                            run.say(f"\r\n{label}: stopped")
                            run.finish("stopped")
                            continue
                        if missed is not None and not error and not videos_in(out):
                            no_language(missed)
                            continue
                else:
                    try:
                        try:
                            # Its number on the service may hold another episode (a same-named series elsewhere, seasons
                            # numbered apart): its title says so before anything is downloaded
                            skip_primary = False
                            single_scoped = _is_scoped_numbering(numbering, default_service=target_service)
                            single_saved = (
                                _saved_source_for(show)
                                if single_scoped
                                else sources.materialize_single_source(saved_series.get(ep["series"]["tvdbId"]) or {})
                            )
                            single_num_override = (
                                not single_scoped
                                or _numbering_applies_to_source(numbering, show, default_service=target_service)
                            ) and numbering_overrides(single_saved, numbering, ep, default_service=target_service)
                            if (
                                not single_num_override
                                and len(group) == 1
                                and not show.get("programmes")
                                and int(show.get("parts") or 0) <= 1
                                and sxxeyy not in (show.get("episode_map") or {})
                                and (wrong := wrong_number(show, ep, service_sxxeyy, run)) is not None
                            ):
                                if not wrong.get("service"):
                                    if (
                                        wrong.get("untrusted")
                                        and (alt := fallback_show(show))
                                        and service_episode(alt, ep["seasonNumber"], ep["episodeNumber"])
                                    ):
                                        run.say(
                                            f"{label}: {show['service']}'s listing does not match this series' titles, skipping primary"
                                        )
                                        skip_primary = True
                                    else:
                                        if wrong.get("untrusted"):
                                            why = f"{show['service']}'s listing does not match this series' titles"
                                            notify_hint = "Check this series' page and Numbering, then try again."
                                            card_hint = "Check this series' page and Numbering, then try again"
                                        else:
                                            why = f"{service_sxxeyy} on {show['service']} is another episode, by its title"
                                            notify_hint = "Check its Numbering, then try again."
                                            card_hint = (
                                                "Check this series' Numbering (its episode table), then try again"
                                            )
                                        run.say(f"{label}: {why}, not downloaded")
                                        tell_failure(
                                            run,
                                            why,
                                            lambda: notify_series(
                                                show,
                                                settings,
                                                "error",
                                                f"Failed: {label}",
                                                f"{why}.\n{notify_hint}",
                                                batch=batch,
                                            ),
                                        )
                                        with counted:
                                            failures += 1
                                        run.finish("failed", why, card_hint)
                                        continue
                                else:
                                    how = "its absolute number" if wrong.get("match") == "absolute" else "its title"
                                    what = (
                                        f"not listed on {show['service']} as {service_sxxeyy}"
                                        if wrong.get("unlisted")
                                        else f"{service_sxxeyy} on {show['service']} is a different episode"
                                    )
                                    run.say(f"{label}: {what}; found by {how} as {wrong['service']} instead")
                                    own = {k: show[k] for k in NUMBERING if k in show}  # a retry asks the same again
                                    run.card.update(
                                        serviceEpisode=wrong["service"],
                                        numbering={
                                            **own,
                                            "episode_map": {
                                                **(own.get("episode_map") or {}),
                                                sxxeyy: wrong["service"],
                                            },
                                        },
                                    )
                                    service_sxxeyy = wrong["service"]
                            if not skip_primary:
                                ask(service_sxxeyy)
                                # Nothing under its number: the service may have it under another, found by its title
                                if (
                                    not videos_in(out)
                                    and not _valid_already_present(run.card.get("already_present"))
                                    and int(show.get("parts") or 0) <= 1
                                    and len(group) == 1
                                    and (found := by_title(show, ep, service_sxxeyy, run))
                                ):
                                    other = found["service"]
                                    how = "its absolute number" if found.get("match") == "absolute" else "its title"
                                    run.say(
                                        f"{label}: not on {show['service']} as {service_sxxeyy}, found by {how} as {other}"
                                    )
                                    service_sxxeyy = other
                                    own = {k: show[k] for k in NUMBERING if k in show}  # a retry asks the same again
                                    run.card.update(
                                        serviceEpisode=other,
                                        numbering={
                                            **own,
                                            "episode_map": {
                                                **(own.get("episode_map") or {}),
                                                sxxeyy: other,
                                            },
                                        },
                                    )
                                    ask(other)
                        except Missing as e:
                            if not fallback_show(show):
                                raise
                            missed = e
                        # Nothing on its own service (or not in a language accepted): its fallback service, when it has one,
                        # with its own URL and numbering
                        if (
                            not videos_in(out)
                            and not _sonarr_archive_hit(show, service_sxxeyy, run.card.get("already_present"))
                            and len(group) == 1
                            and (alt := fallback_show(show))
                            and (alt_sxxeyy := service_episode(alt, ep["seasonNumber"], ep["episodeNumber"]))
                        ):
                            if missed:
                                run.say(
                                    f"{label}: no accepted language on {show['service']}, trying {alt['service']} as {alt_sxxeyy}"
                                )
                            else:
                                run.say(f"{label}: not on {show['service']}, trying {alt['service']} as {alt_sxxeyy}")
                            run.card.update(
                                service=alt["service"],
                                serviceEpisode=alt_sxxeyy,
                                fallback=show["service"],
                            )
                            service_sxxeyy, asked_from = alt_sxxeyy, alt
                            ask(alt_sxxeyy, use=alt)
                            missed = None
                        elif missed:
                            raise missed
                    except Missing as e:
                        no_language(e)
                        continue
                    except JobFailed as e:
                        if e.status == "cancelled":  # stopped from Activity: not a failure, nothing to import
                            shutil.rmtree(out, ignore_errors=True)
                            run.say(f"\r\n{label}: stopped")
                            run.finish("stopped")
                            continue
                        error, cause, error_code = (
                            no_credentials(e),
                            no_credentials(e.cause),
                            e.error_code,
                        )
                    except (EngineError, ValueError) as e:
                        error = cause = no_credentials(e)
                        raw_code = getattr(e, "error_code", "")
                        error_code = raw_code.value if hasattr(raw_code, "value") else str(raw_code)

                if error and batch and PROXY_DOWN.search(cause or "") and batch not in coord.paused_jobs:
                    # the proxy failed on every try: its job waits for it to be fixed instead of failing all the rest
                    with on_coordinator(coord):
                        pause_job(batch, True, jobs.FailureClassification("shared", "proxy"))
                    run.say(
                        f"\r\n\x1b[33m{label}: the proxy failed {PROXY_RETRIES + 1} times: the job is paused. Resume it once the proxy works\x1b[0m"
                    )
                    notify(
                        settings,
                        "warning",
                        f"Job paused: the proxy failed ({ep['series']['title']})",
                        f"{cause[:200]}\nFix the proxy, then resume the job in Activity and retry this episode.",
                    )

                # Its login refused and nothing came: the series' fallback profiles, in their order, until one logs in
                stopped = waits = False
                authentication_failed = error_code == "AUTH_FAILED"
                profiles = (
                    fallback_profiles(asked_from, config)
                    if error
                    and not probe_unresolved_programme
                    and not (durable and durable.interruption_count)
                    and login_failure(cause or "")
                    and not PROXY_DOWN.search(cause or "")
                    and not videos_in(out)
                    else []
                )
                for profile in profiles:
                    run.say(f"{label}: {asked_from['service']} refused the sign-in, trying the profile {profile}")
                    try:
                        if multi:
                            if combined_why := _prepare_combined_for(asked_from):
                                if handled_meanwhile or lost_lock:
                                    break
                                raise ValueError(combined_why)
                            _persist_multi_attempt(asked_from)
                        ask(service_sxxeyy, profile, use=asked_from, allow_note_answer=not multi)
                        if multi and videos_in(out):
                            _claim_winning_combined()
                        elif multi:
                            _reset_multi_attempt()
                        error = cause = None
                        error_code = ""
                        authentication_failed = False
                        run.card["profile"] = profile
                        run.say(f"{label}: signed in with the profile {profile}")
                        break
                    except Missing as e:  # logged in: the episode has none of the languages accepted yet
                        if multi:
                            _reset_multi_attempt()
                        authentication_failed = False
                        no_language(e)
                        waits = True
                        break
                    except JobFailed as e:
                        if multi and not videos_in(out):
                            _reset_multi_attempt()
                        if e.status == "cancelled":
                            stopped = True
                            break
                        error, cause, error_code = (
                            no_credentials(e),
                            no_credentials(e.cause),
                            e.error_code,
                        )
                        authentication_failed = authentication_failed or error_code == "AUTH_FAILED"
                    except (EngineError, ValueError, jobs.AttemptConflict) as e:
                        if multi and not videos_in(out):
                            _reset_multi_attempt()
                        error = cause = no_credentials(e)
                        raw_code = getattr(e, "error_code", "")
                        error_code = raw_code.value if hasattr(raw_code, "value") else str(raw_code)
                        authentication_failed = authentication_failed or error_code == "AUTH_FAILED"
                    if not login_failure(cause or ""):
                        break  # another failure than a login: another profile would not help
                if handled_meanwhile:
                    run.say(f"{label}: imported meanwhile, nothing to download")
                    run.finish("kept", "Imported meanwhile by another download")
                    continue
                if lost_lock:
                    run.finish("stopped")
                    continue
                if error:
                    run.failure_code = "FILES_REFUSED" if FILES_REFUSED.search(cause or "") else error_code
                if waits:
                    continue
                if stopped:
                    shutil.rmtree(out, ignore_errors=True)
                    run.say(f"\r\n{label}: stopped")
                    run.finish("stopped")
                    continue

                # A series whose episodes come in parts: one part out of two is not the episode.
                # Nothing is imported, and it is tried again like an episode not out yet.
                output_state = inspect_episode_output(asked_from, service_sxxeyy, out, run.card.get("already_present"))
                if output_state.status == "incomplete":
                    if not error:
                        run.say(
                            f"{label}: {output_state.found_parts} of {output_state.expected_parts} "
                            f"parts on {asked_from['service']}, waiting for the rest"
                        )
                    shutil.rmtree(out, ignore_errors=True)

                if error and any(PART.search(f.name) for f in videos_in(out)):
                    # some parts came, the rest failed: never imported as the whole episode, kept aside
                    with counted:
                        failures += 1
                    where = seen_by("sonarr_downloads", out, **inst_kw)
                    run.say(
                        f"\r\n\x1b[31m{label}: Downloader FAILED after {parts_in(out)} part(s)\x1b[0m\n{error}".replace(
                            "\n", "\r\n"
                        )
                    )
                    tell_failure(
                        run,
                        cause,
                        lambda: notify_series(
                            show,
                            settings,
                            "error",
                            f"Failed: {label}",
                            f"{cause[:1500]}\nThe parts that came are in {where}.",
                            batch=batch,
                            details=episode_details(ep, show),
                        ),
                    )
                    run.finish(
                        "failed",
                        cause,
                        f"The parts that came are in {where}",
                        auth_failed=authentication_failed,
                    )
                    continue

                if output_state.status != "complete":
                    shutil.rmtree(out, ignore_errors=True)
                    if error:
                        with counted:
                            failures += 1
                        run.say(f"\r\n\x1b[31m{label}: Downloader FAILED\x1b[0m\n{error}".replace("\n", "\r\n"))
                        if FILES_REFUSED.search(cause):
                            hint = f"{show['service']} refused the video files: they must come from its country. Remove --no-proxy-download, or set --proxy-download."
                            tell_failure(
                                run,
                                cause,
                                lambda: notify_series(
                                    show,
                                    settings,
                                    "error",
                                    f"Failed: {label}",
                                    f"{hint}\n{cause[:1200]}",
                                    batch=batch,
                                    details=episode_details(ep, show),
                                ),
                            )
                            run.finish("failed", cause, hint)
                        elif login_failure(cause):
                            hint = f"{asked_from['service']} refused Downloader: its cookies may have expired. Update them in Services."
                            tell_failure(
                                run,
                                cause,
                                lambda: notify_series(
                                    show,
                                    settings,
                                    "error",
                                    f"Sign-in failed on {asked_from['service']}: {label}",
                                    f"{hint}\n{cause[:1200]}",
                                    batch=batch,
                                ),
                            )
                            run.finish("failed", cause, hint, auth_failed=authentication_failed)
                        else:
                            tell_failure(
                                run,
                                cause,
                                lambda: notify_series(
                                    show,
                                    settings,
                                    "error",
                                    f"Failed: {label}",
                                    f"{cause[:1500]}\nThe history in Activity has Downloader's full output.",
                                    batch=batch,
                                    details=episode_details(ep, show),
                                ),
                            )
                            run.finish("failed", cause, auth_failed=authentication_failed)
                    elif output_state.status == "archived":
                        run.say(f"{label}: skipped (already in completion archive)")
                        run.finish(
                            "kept",
                            "Skipped: already in completion archive",
                            _archive_titles(list(output_state.archived)),
                        )
                    else:
                        missing = output_state.missing_suffix
                        target_names = (
                            target_service
                            if multi and strict_target
                            else (
                                ", ".join(s["service"] for s in sources.ordered_sources(multi_show, config))
                                if multi
                                else asked_from["service"]
                            )
                        )
                        run.say(f"{label}: not on {target_names} yet{missing}")
                        run.finish("unavailable", f"Not on {target_names} yet{missing}")
                        if not inst:
                            note_availability(ep, out, False, datetime.now(timezone.utc))
                        aired = ep.get("airDateUtc")
                        late_after = coord.settings_snapshot().late_after
                        if (
                            late_after
                            and aired
                            and datetime.now(timezone.utc) - parse_time(aired) > late_after
                            and first_warning(out.name)
                        ):
                            notify_series(
                                show,
                                settings,
                                "warning",
                                f"Still unavailable: {label}",
                                f"Aired {aired[:10]}, still not on {target_names}{missing}.",
                                batch=batch,
                                details=episode_details(ep, show),
                            )
                    continue

                # Downloaded: the rest (parts, name, audio, Sonarr) goes on aside, the next download starts now
                if durable:
                    finish(run, ep, show, out, label, sxxeyy)
                else:
                    handoff_lock = lock
                    if sibling_lock is not None:
                        _outer_lock, _sib_lock = lock, sibling_lock

                        class _PairLock:
                            def __exit__(self, exc_type, exc, tb) -> None:
                                try:
                                    _sib_lock.__exit__(exc_type, exc, tb)
                                finally:
                                    _outer_lock.__exit__(exc_type, exc, tb)

                        handoff_lock = _PairLock()
                    finishing.put((run, ep, show, out, label, sxxeyy, handoff_lock))
                    handed = True
                    current.run = None
            except Exception as e:  # never a run left "running", nor the rest of the job dropped
                with counted:
                    failures += 1
                print(f"{label}: {type(e).__name__}: {e}", flush=True)
                if run and not run.card.get("ended"):
                    run.failure_code = getattr(e, "error_code", "")
                    run.finish("failed", f"{type(e).__name__}: {e}")
                notify_series(
                    show,
                    settings,
                    "error",
                    f"Failed: {label}",
                    f"{type(e).__name__}: {e}",
                    batch=batch,
                )
            finally:
                if not handed:
                    try:
                        if sibling_lock is not None:
                            sibling_lock.__exit__(None, None, None)
                    finally:
                        lock.__exit__(None, None, None)

    finally:  # what was downloaded is finished, whatever stopped the loop
        finishing.put(None)
        finisher.join()
    return 1 if failures else 0


imported_at: dict[tuple, float] = (
    COORDINATOR.imported_at
)  # (Sonarr's name, episode id) -> when this process had Sonarr import it
warned_lock = threading.Lock()


held_bursts: dict[tuple[str, int], float] = {}  # (Sonarr, episode) -> when a release burst was held for its order
held_lock = threading.Lock()


def order_changed(show: dict, serie: dict) -> str:
    """Why a series' numbering may be wrong now: set for one episode order in Sonarr 5 (aired, DVD, Netflix…), Sonarr
    now numbers it in another. Empty when it has no numbering of its own, or the order is the one it was set for."""
    was = show.get("sonarr_order")
    has_numbering = any(show.get(k) for k in FALLBACK_NUMBERING) or any(
        isinstance(src, Mapping) and any(src.get(k) for k in sources.SOURCE_NUMBERING_KEYS)
        for src in (show.get("sources") or ())
    )
    if not was or not has_numbering:
        return ""
    now = str(serie.get("seasonType") or "official")
    if now == was:
        return ""
    name = lambda t: (
        next(
            (x.get("name") for x in serie.get("seasonTypes") or [] if x.get("type") == t),
            None,
        )
        or ("the aired order" if t == "official" else f"the {t} order")
    )
    return f"Sonarr now numbers {serie.get('title')} in {name(now)}, but its numbering in DownStream was set for {name(was)}"


def first_warning(key: str) -> bool:
    """True the first time an episode is late, and noted at once: runs side by side, or one cut off, never warn twice."""
    warned_path = current_coordinator().data_path("warned.json")
    with warned_lock:
        try:
            warned = set(read_json(warned_path, [], strict=True))
        except OSError as e:  # never known as given: it waits for the next sync rather than the list written over
            print(f"Warnings already given not read: {e}", file=sys.stderr)
            return False
        if key in warned:
            return False
        write_atomic(warned_path, json.dumps(sorted(warned | {key})))
        return True
