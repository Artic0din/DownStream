"""Find Radarr's missing movies on the services set up here, download the one picked, then have Radarr import it (#273).

A movie belongs to no service: a search asks every service set up (configured_services) at once, matches the film by its
TMDB or IMDb id when the service lists one, else by its title and Radarr's very year, so a remake or another film of the
same name is never taken for it, and reads its tracks there. The matches are ranked by the quality ladder's steps, then
by their picture, and kept in SQLite (state.db ``movies_state``) for the page. In config.yaml, languages apply to all movies:

    settings:
      movie_audio: "en, fr"          # Downloader's --a-lang, in order
      movie_subtitles: "en"         # --s-lang
    movies:
      603:
        ladder: 1080p                # its quality ladder (off: none); else the settings'
        options: {--quality: 2160}   # over defaults and service_defaults, as a series' own; only here, never on the page
        service_options: {}

A download starts only when asked for by hand: one direct job, a film, so no `wanted`. It lands in
radarr-<tmdb>/<Title (Year)> of the downloads folder. A video waiting there is the "already downloaded" marker: it is
handed to Radarr (DownloadedMoviesScan, the folder as Radarr sees it), never downloaded again, and Radarr's import is
followed to its end and checked on the Radarr set up now, by the movie's TMDB id: the movie must have a new file. The
sync never downloads: it finishes the imports left over, a scan whose outcome went unread (Radarr out of reach just
then) checked again.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import langcodes
import requests

from downstream.downloader.core.engine import EngineError, SyncEngine
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.utilities import every_subtitle
from downstream.web import eligibility, jobs, options, profiles, quality, radarr, recheck, sources, state_db
from downstream.web import sync as sonarr_sync
from downstream.web.coordinator import JobCoordinator
from downstream.web.files import file_stamp, no_credentials

STATE_FILE = "movies.json"  # legacy path (migrated to state.db movies_state)
YEAR_SLACK = (
    1  # a picked page listed a year off Radarr's is still it (released one year, out the next); two is another film
)
SEARCH_LOOKS = 3  # search results listed when looking for the film: each is one listing on the service
SEARCH_TIMEOUT = 45  # seconds a service has to find the film and list its tracks
SEARCHES_AT_ONCE = 8
ANY_VIDEO = {"name": "", "steps": [{"codec": "", "range": "", "min": 0, "max": 0}]}  # lists HDR and 4K tracks too
CREDENTIAL_URL = re.compile(r"://[^/\s@]+@")
SECRET_QUERY = re.compile(
    r"[?&#](?:token|access_token|api[_-]?key|auth|password|passwd|pwd|secret|key|sig|signature|cookie|session)=",
    re.IGNORECASE,
)
NOT_FLAGS = {"service", "title_id", "wanted", "service_params", "output_dir"}

sweep_lock = threading.Lock()  # one movie sync at a time
last_failure: dict[str, str] = {}  # why the last sync could not ask Radarr: told once per cause
importing: set[int] = set()  # movies handed to Radarr right now: the sync and a download's follower never both
importing_lock = threading.Lock()
starting_lock = threading.Lock()  # one download of a movie admitted at a time: two services picked at once are two jobs
search_slots = threading.Semaphore(SEARCHES_AT_ONCE)  # bounds total in-flight searches across overlapping requests
# Each import's end, told or not: the live stream carries it, the Movies screens load again (#257). It starts at random,
# so a page back after a restart never finds the count it left (#268); below 2**52, a browser's Number() stays exact.
imports_ended = secrets.randbelow(2**52)


def radarr_setup(coord=None) -> tuple[str, str]:
    """The coordinator's Radarr URL and API key, from one settings snapshot: a save between two reads would send the
    new key to the old URL. ("", "") when no Radarr is set up."""
    settings = sonarr_sync.current_coordinator(coord).settings_snapshot().values
    return str(settings.get("radarr_url") or "").rstrip("/"), str(settings.get("radarr_api_key") or "")


def said(text, key: str) -> str:
    """Radarr's own words, never its API key: a command's message can quote a request it logged."""
    text = str(text or "")
    return re.sub(re.escape(key), "•••", text, flags=re.IGNORECASE) if key else text


def movie_entries(config: dict) -> dict[int, dict]:
    """config.yaml's movies, by TMDB id; an entry that is not a mapping under a positive id is left out."""
    entries = {}
    for tmdb, entry in (config.get("movies") or {}).items():
        with contextlib.suppress(TypeError, ValueError):
            if isinstance(entry, Mapping) and not isinstance(tmdb, bool) and int(tmdb) > 0:
                entries[int(tmdb)] = entry
    return entries


def movie_ladder(entry: Mapping, config: Mapping) -> dict | None:
    """The movie's own ladder, else the settings' ("off": none). Never a service's: one ladder ranks them all."""
    name = entry.get("ladder") or (config.get("settings") or {}).get("movie_quality_ladder")
    return sonarr_sync.ladder_of({"service": "", "ladder": name}, dict(config))


def ladder_fingerprint(ladder: dict | None, config: Mapping | None = None) -> str:
    """Digest of a ladder's steps/blind flag and service priority so editing either invalidates cached fits."""
    priority = service_priority_map(config) if config is not None else {}
    if not ladder and not priority:
        return ""
    if ladder and "profile" in ladder:
        settings = (config or {}).get("settings") or {}
        ladder = {**ladder, "movie_languages": [settings.get("movie_audio"), settings.get("movie_subtitles")]}
    raw = json.dumps(
        [
            ladder.get("name") if ladder else "",
            ladder if ladder and "profile" in ladder else ladder.get("steps") if ladder else [],
            bool(ladder.get("blind")) if ladder else False,
            sorted(priority.items(), key=lambda kv: kv[1]),
        ],
        sort_keys=True,
        default=dict,  # frozen mappings in the read-only listing snapshot
    )
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:12]


def safe_locator(value: object) -> str:
    """A catalogue locator safe to store and return: non-empty, no leading '-', no URL or query/fragment secrets."""
    text = str(value or "").strip()
    if not text or text.startswith("-") or CREDENTIAL_URL.search(text) or SECRET_QUERY.search(text):
        return ""
    return text


def movie_root(tmdb: int, downloads: Path) -> Path:
    return downloads / f"radarr-{tmdb}"


def folder_name(movie: dict) -> str:
    """Title (Year), as Radarr reads a release's folder: the film's own name, never a path."""
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", str(movie.get("title") or "")).strip(" .")
    name = re.sub(r"\s+", " ", name)[:200] or f"tmdb-{movie.get('tmdbId')}"
    return f"{name} ({movie['year']})" if movie.get("year") else name


def waiting(tmdb: int, downloads: Path) -> list[Path]:
    """The videos a movie's download left for Radarr."""
    root = movie_root(tmdb, downloads)
    return sonarr_sync.videos_in(root) if root.is_dir() and not root.is_symlink() else []


def state_path(coord) -> Path:
    return coord.data_path(STATE_FILE)


def _ensure_movies_migrated(db: state_db.StateDB) -> None:
    db.ensure_store_migrated(
        state_db.MOVIES_STORE,
        lambda target: target.migrate_movies_file(target.path.parent / STATE_FILE),
    )


def read_movie_state(coord, tmdb: int | str, *, strict: bool = False) -> dict:
    """Single-row lookup for one movie's state in SQLite."""
    db = coord.state_db()
    try:
        _ensure_movies_migrated(db)
        entry = db.get_movie(str(tmdb), strict=strict)
    except OSError:
        if strict:
            raise
        return {}
    return entry if isinstance(entry, dict) else {}


def read_state(coord, strict: bool = False) -> dict:
    """Non-strict readers share a read-only snapshot validated by SQLite revision. Writers read inside db.write()."""
    db = coord.state_db()
    if strict:
        _ensure_movies_migrated(db)
        return db.get_all_movies(strict=True)
    try:
        _ensure_movies_migrated(db)
        cached = coord._movies_cache
        valid_cached = (
            cached
            if isinstance(cached, tuple) and len(cached) == 2 and isinstance(cached[0], state_db.CacheToken)
            else None
        )
        token, state = db.read_movies_cached(valid_cached)
        coord._movies_cache = (token, state)
        return state
    except OSError:
        coord._movies_cache = None
        return {}


def change_state(coord, tmdb: int, **fields) -> None:
    """Set (or, given None, drop) fields of a movie's state inside a single SQLite write transaction."""
    db = coord.state_db()
    _ensure_movies_migrated(db)
    key = str(tmdb)

    def _clear_cache() -> None:
        coord._movies_cache = None

    with db.write(on_commit=_clear_cache) as conn:
        current = db.get_movie_in(conn, key, strict=True) or {}
        own = {**current, **fields}
        cleaned = {k: v for k, v in own.items() if v is not None}
        db.upsert_movies_in(conn, {key: cleaned})


def _latest_search(report: Mapping) -> float:
    return max((report.get("service_searched_at") or {}).values(), default=float(report.get("searched_at") or 0))


def save_search_report(coord, tmdb: int, report: dict) -> None:
    save_search_reports(coord, {str(tmdb): report}, snapshot_at=_latest_search(report))


def save_search_reports(coord, reports: dict[str, dict], *, snapshot_at: float) -> None:
    """Merge a batch into the latest state, preserving any newer interactive searches."""
    if not reports:
        return
    db = coord.state_db()
    _ensure_movies_migrated(db)
    wrote = False

    def _clear_cache() -> None:
        if wrote:
            coord._movies_cache = None

    with db.write(on_commit=_clear_cache) as conn:
        existing = db.get_movies_in(conn, list(reports), strict=True)
        updates: dict[str, dict[str, object]] = {}
        for key, report in reports.items():
            str_key = str(key)
            own = existing.get(str_key) or {}
            if _latest_search(own.get("search") or {}) > snapshot_at:
                continue
            updates[str_key] = {**own, "search": report}
        if updates:
            db.upsert_movies_in(conn, updates)
            wrote = True


# ---- The services searched ----


@dataclass(frozen=True)
class ServiceInputs:
    """One recheck request's service discovery, with the durable login evidence movies use."""

    tv: dict
    validated_services: set[str]
    cookie_folder: str | None


def configured_services(config: Mapping, coord, *, shared: ServiceInputs | None = None) -> list[str]:
    """The services a movie is searched on: those set up here, wherever they play (a VPN or a worker may take them
    there), and those open to anyone in the settings' country. Worker-routed services are checked inside the bounded
    parallel search so an unreachable worker never stalls unrelated services."""
    with sonarr_sync.on_coordinator(coord) as coord:
        engine = coord.engine
        settings = coord.settings()
        country = str(settings.get("country") or "AU").upper()
        if shared is None:
            cookie_files = eligibility.read_cookie_files(engine, settings.get("cookies_dir"))
            auth_profiles = eligibility.read_auth_profiles(engine)
            validated = eligibility.validated_observed_services(
                sonarr_sync.read_authentication_observations(),
                sonarr_sync.read_authentication_clears(),
                all_services_key=sonarr_sync.ALL_SERVICES,
            )
            services = engine.catalogue.list_services().services
            used = None
        else:
            context, validated = shared.tv, shared.validated_services
            services, auth_profiles = context["all_services"], context["auth_profiles"]
            used, cookie_files = context["used_services"], context["cookie_files"]
            if settings.get("downloader_config_dir") and not settings.get("cookies_dir"):
                # The TV cookie path may be overridden by a separate downstream.yaml.
                try:
                    folder = engine.system.paths().cookies
                    if str(folder) != shared.cookie_folder:
                        cookie_files = eligibility.read_cookie_files(engine, folder)
                except (EngineError, OSError):
                    cookie_files = {}
        selected = eligibility.eligible_services(
            services,
            config=config,
            cookie_files=cookie_files,
            auth_profiles=auth_profiles,
            used_services=used,
            validated_services=validated,
            country=country,
            include_worker_routed=True,
            order="tag",
        )
        return [s["tag"] for s in selected]


# ---- Matching: the film on its service ----


def names_of(movie: dict) -> set[str]:
    """The titles a film goes by in Radarr, as titles are compared."""
    names = {movie.get("title"), movie.get("originalTitle")}
    names |= {a.get("title") for a in movie.get("alternateTitles") or [] if isinstance(a, dict)}
    return {sonarr_sync.title_key(n) for n in names if n} - {""}


def same_ids(listed: dict, movie: dict) -> bool | None:
    """Whether a listing is this movie by its own TMDB or IMDb id: True when one of them is its, False when they only
    differ, None when it gives neither."""
    found = None
    for theirs, ours in (("tmdb_id", "tmdbId"), ("imdb_id", "imdbId")):
        if listed.get(theirs) and movie.get(ours):
            if str(listed[theirs]).strip().lower() == str(movie[ours]).strip().lower():
                return True
            found = False
    return found


def year_of(listed: dict) -> int | None:
    year = str(listed.get("year") or "")
    return int(year) if year.isdigit() else None


def describe(movie: dict) -> str:
    return f"{movie.get('title')} ({movie['year']})" if movie.get("year") else str(movie.get("title"))


def pick(films: list[dict], movie: dict, service: str) -> dict:
    """The one film that is this movie: by its TMDB or IMDb id when listed; else by its title and Radarr's very year,
    for a listing a year off or with no year may be a remake. Unmatched when none or several are."""
    by_id = [f for f in films if same_ids(f, movie)]
    if len(by_id) == 1:
        return by_id[0]
    names, year = names_of(movie), movie.get("year")
    alike = [
        f
        for f in (by_id or films)
        if same_ids(f, movie) is not False and sonarr_sync.title_key(f.get("name") or f.get("title")) in names
    ]
    dated = [f for f in alike if year and year_of(f) == int(year)]
    if len(dated) == 1:
        return dated[0]
    if dated:
        raise sonarr_sync.Unmatched(
            f"{len(dated)} films on {service} are {describe(movie)}, with no id to tell them apart"
        )
    if alike:  # its title, never its year: a remake, or a listing that can't tell
        others = ", ".join(sorted({str(year_of(f) or "an unknown year") for f in alike}))
        raise sonarr_sync.Unmatched(
            f"{service} has {movie.get('title')} from {others}, not {year or 'a year Radarr gives'}: another film of "
            "that title?"
        )
    raise sonarr_sync.Unmatched(f"No film on {service} is {describe(movie)} yet")


def find_film(entry: dict, movie: dict, engine: SyncEngine, params: dict) -> dict:
    """{"title": what Downloader downloads, "name", "year", "how"}: the one film of the title picked, else the service's
    search by the movie's title, each result that bears it listed."""
    service = str(entry["service"])
    if picked := entry.get("title"):
        titles = engine.catalogue.list_titles(service, str(picked), options=params).titles
        films = [t for t in titles if t.get("type") == "movie"]
        if len(films) != 1:
            raise sonarr_sync.Unmatched(
                f"The title picked for {describe(movie)} lists {len(films)} films on {service}: search again"
            )
        film = films[0]
        # the film's own page, yet another film by its ids, title or year: a remake or wrong movie picked by mistake
        listed_year, year, names = year_of(film), movie.get("year"), names_of(movie)
        ids = same_ids(film, movie)
        film_name = sonarr_sync.title_key(film.get("name") or film.get("title"))
        wrong_name = ids is None and names and film_name not in names
        wrong_year = ids is None and year and listed_year and abs(listed_year - int(year)) > YEAR_SLACK
        if ids is False or wrong_name or wrong_year:
            raise sonarr_sync.Unmatched(
                f"The title picked is {film.get('name')} ({listed_year or '?'}) on {service}, "
                f"not {describe(movie)}: another film of that title?"
            )
        return {
            "title": str(picked),
            "name": film.get("name"),
            "year": listed_year,
            "how": "picked",
            **({"availability": film["availability"]} if film.get("availability") else {}),
        }
    return _search_films(service, movie, engine, params)[0][1]


def _catalog_params(params: dict, catalog: str) -> dict:
    if not catalog:
        return params
    return {**params, "service_params": {**params.get("service_params", {}), "catalog": catalog}}


def _search_films(
    service: str, movie: dict, engine: SyncEngine, params: dict, *, selected: str | None = None
) -> list[tuple[sources.DisplayService | None, dict]]:
    names = names_of(movie)
    if not names:
        raise sonarr_sync.Unmatched(f"Radarr's movie {movie.get('tmdbId')} has no title to look for on {service}")
    results = engine.catalogue.search(
        service, str(movie.get("title") or movie.get("originalTitle")), options=params
    ).results
    matches = []
    failure = None
    miss = None
    for display, bucket in sources.partition_search_results(service, results):
        catalog = sources.offer_catalog(service, display)
        if selected and selected != catalog:
            continue
        try:
            found = _match_film(service, movie, bucket, engine, _catalog_params(params, catalog))
        except sonarr_sync.Unmatched as exc:
            miss = miss or exc
        except EngineError as exc:
            failure = failure or exc
        else:
            matches.append((display, found))
    if not matches:
        raise failure or miss or sonarr_sync.Unmatched(f"No film on {service} is {describe(movie)} yet")
    return matches


def _match_film(service: str, movie: dict, results: list[dict], engine: SyncEngine, params: dict) -> dict:
    names = names_of(movie)
    # prioritize search hits that already carry a matching TMDB/IMDb id over display-title matches
    by_id = [r for r in results if same_ids(r, movie) is True]
    by_title = [r for r in results if same_ids(r, movie) is not True and sonarr_sync.title_key(r.get("title")) in names]
    candidates = [*by_id, *by_title][:SEARCH_LOOKS]
    films, unlisted = [], None
    seen = set()
    for result in candidates:
        if not (found := safe_locator(result.get("id") or result.get("url"))) or found in seen:
            continue
        seen.add(found)
        try:
            titles = engine.catalogue.list_titles(service, found, options=params).titles
            listed = [t for t in titles if t.get("type") == "movie"]
        except EngineError as e:
            # the service failed, or wants a sign-in: kept to raise over a miss
            if e.retryable or e.code is APIErrorCode.AUTH_FAILED:
                unlisted = unlisted or e
            continue  # one result the service can't list: the others still count
        if len(listed) == 1:  # a series or a collection is not the film's own page
            films.append({**result, **listed[0], "title": result.get("title"), "page": str(found)})
    try:
        film = pick(films, movie, service)
    except sonarr_sync.Unmatched:
        if unlisted:  # the film may be the result it failed to list: a failure told, never a miss
            raise unlisted from None
        raise
    how = "id" if same_ids(film, movie) else "title and year"
    return {
        "title": film["page"],
        "name": film.get("name") or film.get("title"),
        "year": year_of(film),
        "how": how,
        **({"availability": film["availability"]} if film.get("availability") else {}),
    }


# ---- The search: every service at once, the matches ranked ----


@dataclass(frozen=True)
class MovieCandidate:
    """The film as one service has it, with the picture a download of it would take."""

    service: str
    title_id: str  # what Downloader downloads
    name: str
    year: int | None
    how: str  # matched by its "id", or its "title and year"
    ladder_step: int | None = None  # the ladder's step it is taken at, from 1; None without a ladder, or outside it
    ladder_fit: bool = False  # worth a download: on the ladder, or no ladder is set
    height: int = 0  # its class, as a ladder reads it (2160 for a 3840x1600 film)
    raw_height: int = 0
    codec: str = ""
    video_range: str = ""
    bitrate: int = 0  # kbps
    audio: tuple[str, ...] = ()
    subtitles: tuple[str, ...] = ()
    step_label: str = ""
    track_error: str = ""  # why its tracks are unknown, or outside the ladder
    display_service: str = ""
    catalog: str = ""
    probe_failed: bool = False

    decision: dict | None = None

    @property
    def quality_label(self) -> str:
        picture = " ".join(filter(None, (f"{self.height}p" if self.height else "", self.codec, self.video_range)))
        rate = f"{self.bitrate / 1000:.1f} Mbps" if self.bitrate >= 1000 else f"{self.bitrate} kbps"
        return " · ".join(filter(None, (picture, rate if self.bitrate else "")))

    def _rank_track(self) -> dict[str, object] | None:
        if not any((self.height, self.raw_height, self.codec, self.video_range, self.bitrate)):
            return None
        return {
            "height": self.height or self.raw_height,
            "codec": self.codec,
            "range": self.video_range,
            "bitrate": self.bitrate,
        }

    def rank_for(self, priority: dict[str, int], *, has_ladder: bool) -> tuple[int | str, ...]:
        """Best first: ladder step, then settings.service_priority at the same step, then picture."""
        prio = priority.get(self.service, len(priority)) if priority else 0
        return profiles.rank(self.decision) + quality.candidate_rank_key(
            ladder_step=self.ladder_step,
            has_ladder=has_ladder,
            track=self._rank_track(),
            priority=prio,
            has_error=bool(self.track_error),
            tie_breaker=self.display_service or self.service,
            priority_before_bitrate=False,
        )

    def to_public(self) -> dict:
        public = asdict(self)
        if not self.display_service:
            del public["display_service"]
        if not self.catalog:
            del public["catalog"]
        if not self.probe_failed:
            del public["probe_failed"]
        if self.decision is None:
            public.pop("decision")
        return {**public, "title": public.pop("title_id"), "quality": self.quality_label}


@dataclass(frozen=True)
class ServiceSearchFailure:
    service: str
    reason: str  # no credentials in it

    def to_public(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class MovieSearchReport:
    tmdb_id: int
    searched: tuple[str, ...]
    matches: tuple[MovieCandidate, ...]  # best first
    failures: tuple[ServiceSearchFailure, ...]
    ladder_name: str  # the ladder the matches were judged by; "" for none
    searched_at: float
    ladder_stamp: str = ""  # digest of ladder steps and service priority
    movie_title: str = ""  # Radarr title when searched, so metadata edits invalidate stale matches
    movie_year: int | None = None
    movie_file_id: int | None = None  # Radarr's file when searched, the only one a replacement may take the place of

    @property
    def best(self) -> MovieCandidate | None:
        return next((m for m in self.matches if m.ladder_fit), None)

    def to_public(self) -> dict:
        return {
            "tmdb_id": self.tmdb_id,
            "searched": list(self.searched),
            "matches": [m.to_public() for m in self.matches],
            "failures": [f.to_public() for f in self.failures],
            "ladder_name": self.ladder_name,
            "ladder_stamp": self.ladder_stamp,
            "movie_title": self.movie_title,
            "movie_year": self.movie_year,
            "movie_file_id": self.movie_file_id,
            "searched_at": self.searched_at,
        }


def judged(
    film: MovieCandidate, ladder: dict | None, parts: list[dict], generate_dv: bool, request: dict | None = None
) -> MovieCandidate:
    """The film with the picture its ladder would take there, or the service's best when there is none to take."""
    if ladder and "profile" in ladder:
        choice = profiles.select(ladder, film.service, parts, request)
        film = replace(film, decision=choice.public(film.title_id))
        if choice.reasons:
            return replace(film, track_error=", ".join(choice.reasons))
        parts = [
            {"video": [p["video"]], "audio": [p["audio"], *p["other_audio"]], "subtitles": p["subtitles"]}
            for p in choice.parts
        ]
    video = quality.best_video_track(parts)
    if video is None:
        return replace(film, ladder_fit=not ladder, track_error="The service listed no video")
    number, step, label, error = None, {}, "", ""
    if film.decision:
        number = film.decision["tier"]
        label = f"Tier {number}"
    elif ladder:
        climbed = quality.climb(ladder, parts, generate_dv)
        if climbed:
            number, video = climbed
            step = ladder["steps"][number - 1]
            label = quality.step_label(step)
        if blind := quality.blind_step(ladder, parts, climbed):
            number = blind[0]  # its picture is unknown until downloaded: the one shown stays the listed one
            label = f"{quality.step_label(blind[1])}, not listed but tried"
        if number is None:
            error = f"Outside quality ladder {ladder['name']}"
    languages = {
        kind: tuple(
            dict.fromkeys(
                str(t["language"])
                for part in parts
                for t in part.get(kind) or []
                if t.get("language") and not t.get("forced")
            )
        )
        for kind in ("audio", "subtitles")
    }
    return replace(
        film,
        ladder_step=number,
        ladder_fit=not error,
        step_label=label,
        track_error=error,
        height=quality.eq_height(video),
        raw_height=int(video.get("height") or 0),
        codec=str(video.get("codec") or ""),
        video_range="HYBRID" if step.get("range") == "HYBRID" else str(video.get("range") or ""),
        bitrate=int(video.get("bitrate") or 0),
        audio=languages["audio"],
        subtitles=languages["subtitles"],
    )


def _engine_within(engine: SyncEngine, deadline: float | None) -> SyncEngine:
    """Return `engine` bounded by the remaining search budget, raising TimeoutError once the budget is spent."""
    if deadline is None:
        return engine.with_timeout(SEARCH_TIMEOUT) if hasattr(engine, "with_timeout") else engine
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"No answer within {SEARCH_TIMEOUT} s")
    return engine.with_timeout(remaining) if hasattr(engine, "with_timeout") else engine


def search_service(
    service: str, entry: dict, movie: dict, config: dict, ladder: dict | None, coord, *, deadline: float | None = None
) -> list[MovieCandidate]:
    """Search once per adapter and judge one matching film per catalog."""
    with sonarr_sync.on_coordinator(coord):
        show = {**entry, "service": service}
        worker, engine = sonarr_sync.resolve_worker(service, config, coordinator=coord)
        bounded = _engine_within(engine, deadline)
        if worker:
            routed = next((s for s in bounded.catalogue.list_services().services if s.get("tag") == service), None)
            if routed is not None and routed.get("has_search") is False:
                return []
            bounded = _engine_within(engine, deadline)
        params = sonarr_sync.serve_params(show, config, bounded)
        bounded = _engine_within(engine, deadline)
        try:
            matches = _search_films(service, movie, bounded, params)
        except sonarr_sync.Unmatched:
            return []

        base_params = (
            {**movie_params(show, config, _engine_within(engine, deadline)), **params}
            if ladder and "profile" in ladder
            else params
        )

        def judge(display: sources.DisplayService | None, found: dict) -> MovieCandidate:
            film = MovieCandidate(
                service,
                found["title"],
                str(found["name"] or ""),
                found["year"],
                found["how"],
                display_service=display.tag if display else "",
                catalog=sources.offer_catalog(service, display),
            )
            if ladder and "profile" in ladder and (why := profiles.access_error(found)):
                return replace(film, track_error=why)
            request = {
                **_catalog_params(base_params, film.catalog),
                "service": service,
                "title_id": film.title_id,
                "wanted": None,
            }
            try:
                parts = sonarr_sync.list_tracks(
                    show,
                    config,
                    request,
                    ladder or ANY_VIDEO,
                    _engine_within(engine, deadline),
                    deadline=deadline if deadline is not None else time.monotonic() + SEARCH_TIMEOUT,
                )
            except EngineError as e:
                return replace(film, ladder_fit=not ladder, track_error=no_credentials(e), probe_failed=True)
            dv = bool(ladder) and sonarr_sync.generate_dv_of(show, config, engine=_engine_within(engine, deadline))
            result = judged(film, ladder, parts, dv, request)
            if result.decision and ladder and movie.get("hasFile"):
                file = movie.get("movieFile") or {}
                current = profiles.disk(ladder, file)
                result.decision["comparison"] = profiles.compare(ladder, current, result.decision)
                result.decision["movieFileId"] = file.get("id")
            return result

        judged_matches: list[MovieCandidate] = []
        for display, found in matches:
            try:
                judged_matches.append(judge(display, found))
            except TimeoutError as e:
                if not judged_matches:
                    raise
                judged_matches.append(
                    MovieCandidate(
                        service,
                        found["title"],
                        str(found["name"] or ""),
                        found["year"],
                        found["how"],
                        ladder_fit=not ladder,
                        track_error=str(e) or f"No answer within {SEARCH_TIMEOUT} s",
                        display_service=display.tag if display else "",
                        catalog=sources.offer_catalog(service, display),
                        probe_failed=True,
                    )
                )
        return judged_matches


def _bounded_search(
    service: str, entry: dict, movie: dict, config: dict, ladder: dict | None, coord, deadline: float
) -> list[MovieCandidate]:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not search_slots.acquire(timeout=remaining):
        raise TimeoutError(f"No answer within {SEARCH_TIMEOUT} s")
    try:
        return search_service(service, entry, movie, config, ladder, coord, deadline=deadline)
    finally:
        search_slots.release()


def search_services(
    services: list[str], entry: dict, movie: dict, config: dict, ladder: dict | None, coord
) -> tuple[list[MovieCandidate], list[ServiceSearchFailure]]:
    """Each service searched on its own under one overall deadline, at most SEARCHES_AT_ONCE together: one that fails
    or never answers is told, and takes nothing from the others."""
    if not services:
        return [], []
    matches, failures = [], []
    deadline = time.monotonic() + SEARCH_TIMEOUT
    pool = ThreadPoolExecutor(max_workers=min(SEARCHES_AT_ONCE, len(services)), thread_name_prefix="movie-search")
    try:
        asked = {
            pool.submit(_bounded_search, tag, entry, movie, config, ladder, coord, deadline): tag for tag in services
        }
        done, _ = wait(asked, timeout=max(0.0, deadline - time.monotonic()))
    finally:
        pool.shutdown(wait=False)
    for future, tag in asked.items():
        if future not in done:
            failures.append(ServiceSearchFailure(tag, f"No answer within {SEARCH_TIMEOUT} s"))
        elif error := future.exception():
            failures.append(ServiceSearchFailure(tag, no_credentials(error) or type(error).__name__))
        else:
            matches.extend(future.result())
    return matches, failures


def service_priority_map(config: Mapping) -> dict[str, int]:
    """Global service priority positions from settings.service_priority, when configured."""
    raw = (config.get("settings") or {}).get("service_priority") or ()
    order = [str(tag) for tag in raw if isinstance(tag, str) and tag]
    return {tag: i for i, tag in enumerate(dict.fromkeys(order))}


def search_movie(tmdb: int, coord, *, movie: dict | None = None, draft: dict | None = None) -> MovieSearchReport:
    """The movie looked for on every service set up, the matches best first, kept for the page. movie: Radarr's, when
    it was just read."""
    with sonarr_sync.on_coordinator(coord) as coord:
        started = time.time()
        movie = movie or radarrs_movie(*connected_radarr(coord), tmdb)
        config = sonarr_sync.read_file(coord)
        services = configured_services(config, coord)
        entry = movie_entries(config).get(tmdb) or {}
        report = _search_report(movie, coord, config, entry, services, started, draft=draft)
        if draft is not None:
            return report
        saved = report.to_public()
        saved["service_signatures"] = _search_signatures(movie, entry, config, services, coord)
        save_search_report(coord, tmdb, saved)
        return report


def _search_report(
    movie: dict, coord, config: dict, entry: dict, services: list[str], started: float, *, draft: dict | None = None
) -> MovieSearchReport:
    tmdb = movie["tmdbId"]
    ladder = draft or movie_ladder(entry, config)
    priority = service_priority_map(config)
    matches, failures = search_services(services, entry, movie, config, ladder, coord)
    return MovieSearchReport(
        tmdb_id=tmdb,
        searched=tuple(services),
        matches=tuple(sorted(matches, key=lambda m: m.rank_for(priority, has_ladder=bool(ladder)))),
        failures=tuple(failures),
        ladder_name=ladder["name"] if ladder else "",
        ladder_stamp=ladder_fingerprint(ladder, config),
        movie_title=str(movie.get("title") or ""),
        movie_year=movie.get("year") or None,
        movie_file_id=(movie.get("movieFile") or {}).get("id") if movie.get("hasFile") else None,
        searched_at=started,
    )


def _worker_signature(service_default: Mapping, config: dict, coord) -> dict | None:
    worker_name = service_default.get("worker") if isinstance(service_default, Mapping) else None
    if not worker_name:
        return None
    workers = (config.get("settings") or {}).get("workers")
    worker_cfg = coord.worker_config(worker_name, workers=workers)
    if not isinstance(worker_cfg, Mapping):
        return None
    return {k: v for k, v in worker_cfg.items() if k != "api_key"}


def _search_signatures(movie: dict, entry: dict, config: dict, services: list[str], coord) -> dict[str, str]:
    common = [movie.get("imdbId"), sorted(names_of(movie)), entry, config.get("defaults") or {}]
    defaults = config.get("service_defaults") or {}
    return {
        tag: hashlib.sha256(
            json.dumps(
                [*common, defaults.get(tag) or {}, _worker_signature(defaults.get(tag) or {}, config, coord)],
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()
        for tag in services
    }


_COMPLETED_TRACK_ERRORS = (
    "Needs confirmation: access unknown",
    "Payment required",
    "Access denied",
    "The service listed no video",
)


def _failed_match(row: Mapping) -> bool:
    if "probe_failed" in row:
        return bool(row["probe_failed"])
    error = row.get("track_error")
    if not error or row.get("decision") or error in _COMPLETED_TRACK_ERRORS:
        return False
    return not str(error).startswith("Outside quality ladder ")


def search_matches_services(
    report: Mapping, movie: dict, entry: dict, config: dict, services: list[str], coord
) -> bool:
    if set(report.get("searched") or ()) != set(services):
        return False
    saved = report.get("service_signatures")
    if not isinstance(saved, Mapping):
        return not services
    expected = _search_signatures(movie, entry, config, services, coord)
    return all(saved.get(tag) == sig for tag, sig in expected.items())


def search_incomplete(report: Mapping) -> bool:
    return bool(report.get("failures")) or any(_failed_match(row) for row in report.get("matches") or ())


def recheck_movie(
    movie: dict, coord, services: list[str], policy: recheck.Policy, now: float, *, config: dict, entry: dict, own: dict
) -> tuple[dict, bool] | None:
    """Search only due services and retain compatible results at their original ages."""

    previous = last_search(own, entry, config, movie) or {}
    times = previous.get("service_searched_at") or {
        tag: previous.get("searched_at", 0) for tag in previous.get("searched", ())
    }
    failed = {row["service"] for row in previous.get("failures", ())}
    failed.update(row["service"] for row in previous.get("matches", ()) if _failed_match(row))
    selected = [tag for tag in services if not policy.services or tag in policy.services]
    signatures = _search_signatures(movie, entry, config, services, coord)
    old_sigs = previous.get("service_signatures") or {}
    due = [
        tag
        for tag in selected
        if policy.mode == "full"
        or tag not in times
        or tag in failed
        or now - times[tag] >= policy.ttl.total_seconds()
        or old_sigs.get(tag, signatures[tag]) != signatures[tag]
    ]
    if not due:
        return None

    fresh = _search_report(movie, coord, config, entry, due, now)
    report = fresh.to_public()
    failed_now = search_incomplete(report)
    retained = {tag for tag in services if tag not in due and old_sigs.get(tag, signatures[tag]) == signatures[tag]}
    times = {**{tag: stamp for tag, stamp in times.items() if tag in retained}, **dict.fromkeys(due, now)}
    report.update(
        service_searched_at=times,
        service_signatures={
            **{tag: sig for tag, sig in old_sigs.items() if tag in retained},
            **{tag: signatures[tag] for tag in due},
        },
        searched=sorted(times),
        searched_at=min(times.values()),
    )
    priority = service_priority_map(config)
    matches = list(fresh.matches)
    for row in previous.get("matches", ()):
        if row["service"] in retained:
            fields = {key: value for key, value in row.items() if key not in ("title", "title_id", "quality")}
            matches.append(MovieCandidate(title_id=row["title"], **fields))
    matches.sort(key=lambda match: match.rank_for(priority, has_ladder=bool(fresh.ladder_name)))
    report["matches"] = [match.to_public() for match in matches]
    report["failures"].extend(row for row in previous.get("failures", ()) if row["service"] in retained)
    return report, not failed_now


# ---- The download: one direct job per film ----


MOVIE_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


def movie_language(code: str) -> bool:
    """Downloader accepts language tags, orig, all and best. A leading '-' excludes a tag or orig."""
    tag = code.removeprefix("-")
    if tag in ("orig", "all", "best"):
        return tag == code or tag == "orig"
    return bool(MOVIE_LANGUAGE.fullmatch(tag)) and langcodes.tag_is_valid(tag) and not tag.lower().startswith("und")


def movie_languages(settings: dict, kind: str) -> list[str]:
    """Read the same ordered language codes from the Settings form and hand-edited config.yaml."""
    value = settings.get(f"movie_{kind}", "")
    if isinstance(value, str):
        codes = list(dict.fromkeys(c for c in re.split(r"[,\s]+", value) if c))
        if all(movie_language(c) or (kind == "subtitles" and every_subtitle(c)) for c in codes):
            return codes
    raise ValueError(f"Movie {kind.removesuffix('s')} languages must be codes like en, fr (-es leaves one out)")


def movie_params(show: dict, config: dict, engine: SyncEngine) -> dict:
    service = show["service"]
    raw_dl = engine.system.config().dl
    params = options.resolve_dl_params(
        raw_dl if isinstance(raw_dl, Mapping) else {},
        service,
        options.config_flag_layers(config, service, show),
        drop_yaml_keys=("skip_existing",),
    )
    settings = sonarr_sync.load_settings(config)
    for key, kind in (("a_lang", "audio"), ("s_lang", "subtitles")):
        if codes := movie_languages(settings, kind):
            params[key] = codes
    return params


def movie_request(
    entry: dict,
    movie: dict,
    service: str,
    title_id: str,
    config: dict,
    downloads: Path,
    engine: SyncEngine,
    *,
    catalog: str | None = None,
    tracks: dict[str, str] | None = None,
) -> jobs.NormalizedJobRequest:
    """The film's direct job: one item with no selector, so Downloader is sent no `wanted`. Its options:
    downstream.yaml's dl:, the defaults, the service's and its own, the movie language settings, then its quality ladder
    against its tracks."""
    tmdb = int(movie["tmdbId"])
    show = {**entry, "service": service}
    own = options.config_service_options(config, service, show)
    own.update(sources.catalog_service_options(service, catalog))
    show["service_options"] = own
    params = movie_params(show, config, engine)
    if tracks:
        if audio := tracks.get("audio"):
            params.update(a_lang=[audio], no_audio=False)
        if sub := tracks.get("subtitles"):
            params["no_subs"] = sub == "off"
            if sub == "off":
                params.pop("s_lang", None)
            else:
                params["s_lang"] = [sub]
    listed_step: dict = {}
    if ladder := movie_ladder(entry, config):
        asked = {
            **params,
            **sonarr_sync.serve_params(show, config, engine),
            "service": service,
            "title_id": title_id,
            "wanted": None,
        }
        listed = sonarr_sync.list_tracks(show, config, asked, ladder, engine)
        if not listed:
            raise ValueError(f"No tracks listed on {service} to check against quality ladder {ladder['name']}")
        found = quality.climb(ladder, listed, bool(asked.get("generate_dv")))
        sonarr_sync.apply_ladder_tracks(show, asked, ladder, listed, listed_step)
        if found and not _improves_file(movie, ladder, *found):
            listed_step = {}
        params = asked
    elif not any(params.get(k) for k in ("quality", "vcodec", "range")):
        asked = {
            **params,
            **sonarr_sync.serve_params(show, config, engine),
            "service": service,
            "title_id": title_id,
            "wanted": None,
        }
        with contextlib.suppress(EngineError):
            if (listed := sonarr_sync.list_tracks(show, config, asked, ANY_VIDEO, engine)) and (
                chosen := quality.best_video_track(listed)
            ):
                if height := int(chosen.get("height") or 0) or quality.eq_height(chosen):
                    params["quality"] = [height]
                if codec := chosen.get("codec"):
                    params["vcodec"] = [codec]
                if video_range := chosen.get("range"):
                    params["range"] = [video_range]
    flags, listed_flags = (
        {options.flag_of(k): v for k, v in step.items() if k not in NOT_FLAGS} for step in (params, listed_step)
    )
    label = describe(movie)
    direct = jobs.DirectDownloadRequest(
        service,
        title_id,
        (jobs.DirectItemRequest(f"tmdb-{tmdb}", None, label),),
        options=flags,
        service_options=own,
        output_dir=str(movie_root(tmdb, downloads) / folder_name(movie)),
    ).to_normalized_request(downloads)
    return jobs.NormalizedJobRequest(
        direct.service,
        direct.title_id,
        direct.items,
        {
            **direct.runtime_options(),
            "radarr_tmdb": tmdb,
            **({"listed_fallback": listed_flags} if listed_flags else {}),
        },
    )


def _improves_file(movie: Mapping, ladder: Mapping, step: int, track: Mapping) -> bool:
    """Whether a ladder's listed step is better than the file it would replace, if there is one."""
    if not movie.get("hasFile"):
        return True
    file = movie_file_track(movie.get("movieFile") or {})
    had, offered = quality.video_track_rank_key(file)[:2], quality.video_track_rank_key(track)[:2]
    return (
        bool(file["codec"])
        and 0 < had[0]
        and had <= offered
        and quality.should_upgrade_candidate(current_step=quality.step_of(ladder, file), candidate_step=step)[0]
    )


def active_movies(coord) -> set[int]:
    """The TMDB ids a movie job still works on (waiting, running or paused)."""
    busy = set()
    for job in coord.job_store().load():
        tmdb = job.request.effective_options.get("radarr_tmdb")
        if job.state in jobs.ACTIVE_JOB_STATES and isinstance(tmdb, int):
            busy.add(tmdb)
    return busy


def failed_downloads(coord) -> dict[int, tuple[float, str]]:
    """Per TMDB id whose newest job failed: when it ended and why, its run's own cause (a failure before any video
    leaves nothing for Radarr, so no import tells it)."""
    newest: dict[int, jobs.DownstreamJob] = {}
    for job in coord.job_store().load():
        tmdb = job.request.effective_options.get("radarr_tmdb")
        if isinstance(tmdb, int) and (tmdb not in newest or job.created_at > newest[tmdb].created_at):
            newest[tmdb] = job
    failed = {job.id: tmdb for tmdb, job in newest.items() if job.state == "failed"}
    causes: dict[str, str] = {}
    if failed:
        for card in sonarr_sync.runs_for_batches(list(failed), coordinator=coord):  # newest run first
            batch = card.get("batch")
            if isinstance(batch, str) and batch in failed and card.get("cause"):  # a card's batch may be anything
                causes.setdefault(batch, str(card["cause"]))
    return {
        tmdb: (newest[tmdb].updated_at.timestamp(), causes.get(job_id) or "The download failed")
        for job_id, tmdb in failed.items()
    }


def dispatch(request: jobs.NormalizedJobRequest, coord) -> threading.Thread | None:
    """Admit the film's job and start it, as a film picked on the page is; None when it is not started now (the same
    film queued already, or no room)."""
    result = coord.admit_download(request, jobs.generate_job_id(), store=coord.job_store())
    if not isinstance(result, jobs.Added):
        if isinstance(result, jobs.Refused):
            print(f"Movie download refused: {result.message}", flush=True)
        return None
    try:
        thread = sonarr_sync.start_direct_worker(result.job_id, coordinator=coord)
        if thread is not None:
            coord.track_sync_thread(thread)
        return thread
    finally:
        coord.release_reserved_start(result.job_id)


# ---- The import: Radarr takes the file, and is checked to have it ----


def this_radarrs(url: str, key: str, movie: dict) -> dict:
    """The movie as the Radarr at `url` has it, by its TMDB id: Radarr's own id for it, from the list a sync read, is
    another film's on a Radarr set up since."""
    tmdb = int(movie["tmdbId"])
    with contextlib.suppress(requests.HTTPError):  # no such id on this Radarr: looked up by TMDB id below
        own = radarr.radarr_movie(url, key, int(movie["id"]))
        if own.get("tmdbId") == tmdb:
            return own
    found = [m for m in radarr.radarr_movies(url, key, tmdb_id=tmdb) if m.get("tmdbId") == tmdb]
    if len(found) != 1:
        raise RuntimeError(
            f"Radarr has no movie with TMDB id {tmdb} ({describe(movie)}): was another Radarr set up since?"
        )
    return found[0]


class ImportEnded(RuntimeError):
    """Radarr ended the command without importing: its outcome read, nothing left pending."""


def wait_for_radarr(url: str, key: str, command: dict) -> dict:
    """Follow Radarr's command to its end: asking is not importing."""
    if not (command_id := command.get("id")):
        raise RuntimeError("Radarr gave no command to follow: the import is unconfirmed")
    deadline = time.monotonic() + sonarr_sync.IMPORT_WAIT
    while (command := radarr.radarr_command(url, key, int(command_id))).get("status") not in (
        "completed",
        "failed",
        "aborted",
        "cancelled",
        "orphaned",
    ):
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"Radarr's import is still running after {sonarr_sync.IMPORT_WAIT // 60} min: check Activity in Radarr"
            )
        time.sleep(sonarr_sync.IMPORT_POLL)
    if command.get("status") != "completed":
        why = said(command.get("exception") or command.get("message") or command.get("status"), key)
        raise ImportEnded(f"Radarr's import failed: {why}")
    return command


def verified(
    movie: dict, downloads: Path, url: str, key: str, coord, old, message: str, *, settled: bool = True
) -> int | None:
    """Radarr checked to have the movie's new file (not `old`): its id, the download's folder cleared. Without one, an
    import Radarr may still be running (not `settled`) is waited for (None); else why is raised."""
    tmdb = int(movie["tmdbId"])
    after = this_radarrs(url, key, movie)
    file_id = (after.get("movieFile") or {}).get("id")
    if not (after.get("hasFile") and file_id and file_id != old):
        if not settled:
            return None
        why = f"Radarr finished the import but {describe(movie)} has no new file: {message or 'see Activity in Radarr'}"
        change_state(coord, tmdb, pending=None)
        raise RuntimeError(why)
    if not waiting(tmdb, downloads):
        shutil.rmtree(movie_root(tmdb, downloads), ignore_errors=True)
    change_state(coord, tmdb, imported={"file": file_id, "at": time.time()}, failed=None, pending=None, replace=None)
    return int(file_id)


def _active_replace(own: dict, movie: dict, url: str = "") -> dict | None:
    """The active replacement permission when it still matches the current Radarr server and existing movie file."""
    replace = own.get("replace")
    if not isinstance(replace, dict):
        return None
    norm = url.rstrip("/")
    if norm and (replace.get("url") or "").rstrip("/") != norm:
        return None
    if movie.get("hasFile"):
        old = replace.get("old")
        current = (movie.get("movieFile") or {}).get("id")
        if old is None or current is None or current != old:
            return None
    return replace


def _active_pending(own: dict, movie: dict, url: str = "") -> dict | None:
    """The pending Radarr scan when it still belongs to this server and an unfinished import."""
    pending = own.get("pending")
    if not isinstance(pending, dict):
        return None
    norm = url.rstrip("/")
    if norm and (pending.get("url") or "").rstrip("/") != norm:
        return None
    if movie.get("hasFile") and _active_replace(own, movie, norm) is None:
        return None
    return pending


def _file_stamp(root: Path, path: Path) -> dict[str, object]:
    """Stable identity of a waiting replacement file: its relative path plus inode-aware file_stamp."""
    return {"path": path.relative_to(root).as_posix(), "stamp": list(file_stamp(path))}


def _retire_replace_if_empty(coord, tmdb: int, downloads: Path, own: dict) -> None:
    """Retire replace permission once a download ends with no waiting output, keeping any job failure for display."""
    if not isinstance(own.get("replace"), dict) or own.get("pending") or waiting(tmdb, downloads):
        return
    replace = own["replace"]
    failed = None
    job_fail = failed_downloads(coord).get(tmdb)
    if job_fail and job_fail[0] >= float(replace.get("at") or 0):
        failed = {
            "why": job_fail[1],
            "at": job_fail[0],
            "old": replace.get("old"),
            "url": replace.get("url"),
        }
    change_state(coord, tmdb, replace=None, **({"failed": failed} if failed else {}))


def _manual_import_payload(url: str, key: str, seen_folder: str, expected_path: str, movie_id: int) -> list[dict]:
    """The exact waiting video file Radarr sees inside `seen_folder`, shaped for a ManualImport command."""
    expected = expected_path.replace("\\", "/")
    candidates = [
        c
        for c in radarr.manual_import_candidates(url, key, seen_folder)
        if str(c.get("path") or "").replace("\\", "/") == expected
    ]
    if not candidates:
        raise RuntimeError(f"Radarr sees no matching video file at {expected_path}")
    chosen = candidates[0]
    entry: dict[str, object] = {"path": chosen["path"], "movieId": int(movie_id)}
    for field in ("quality", "languages", "releaseGroup", "indexerFlags", "folderName"):
        if chosen.get(field) is not None:
            entry[field] = chosen[field]
    return [entry]


def import_movie(movie: dict, downloads: Path, url: str, key: str, coord) -> int | None:
    """Hand what waits for the movie to Radarr and check Radarr has its new file: the file's id. None when Radarr
    already had one (unless a matching replacement was asked for; what waits stays for a look by hand), or when nothing
    waits and no scan is left unchecked."""
    tmdb, url = int(movie["tmdbId"]), url.rstrip("/")
    root = movie_root(tmdb, downloads)
    own = read_movie_state(coord, tmdb)
    if pending := own.get("pending"):
        if pending.get("url") != url:  # handed to a Radarr since replaced: this one never had the scan to check
            change_state(coord, tmdb, pending=None)
        else:
            # a scan whose outcome went unread (its poll cut short, Radarr out of reach): checked, never sent twice
            settled = time.time() - float(pending.get("at") or 0) > sonarr_sync.IMPORT_WAIT
            return verified(movie, downloads, url, key, coord, pending.get("old"), "", settled=settled)
    files = waiting(tmdb, downloads)
    if not files:
        return None
    raw_replace = own.get("replace") if isinstance(own.get("replace"), dict) else None
    if raw_replace and (raw_replace.get("url") or "").rstrip("/") != url:
        change_state(coord, tmdb, replace=None)
        raw_replace = None
    if raw_replace is not None:
        if len(files) > 1:
            raise RuntimeError(f"Multiple video files wait in {root.name}, for one movie: nothing imported")
        stamp = _file_stamp(root, files[0])
        if expected_file := raw_replace.get("file"):
            if expected_file != stamp:
                change_state(coord, tmdb, replace=None)
                raise RuntimeError(
                    f"Waiting file for {describe(movie)} changed since the replacement download finished"
                )
        else:
            raw_replace = {**raw_replace, "file": stamp}
            change_state(coord, tmdb, replace=raw_replace)
    before = this_radarrs(url, key, movie)
    old = (before.get("movieFile") or {}).get("id")
    if before.get("hasFile"):
        if not raw_replace:
            print(f"Radarr already has {describe(movie)}: its download waits in {root.name}", flush=True)
            return None
        if raw_replace.get("old") is None or old is None or old != raw_replace["old"]:
            change_state(coord, tmdb, replace=None)
            raise RuntimeError(f"Radarr already replaced {describe(movie)} while the download ran")
    top = root / files[0].relative_to(root).parts[0]
    folder = top if top.is_dir() else root
    seen_folder = sonarr_sync.seen_by("radarr_downloads", folder)
    manual_files: list[dict] | None = None
    if before.get("hasFile"):
        expected_path = sonarr_sync.seen_by("radarr_downloads", files[0])
        manual_files = _manual_import_payload(url, key, seen_folder, expected_path, int(before["id"]))
        # Recheck right before posting ManualImport so neither Radarr's file nor the waiting file changed mid-discovery.
        before = this_radarrs(url, key, movie)
        old = (before.get("movieFile") or {}).get("id")
        if before.get("hasFile"):
            if raw_replace is None or raw_replace.get("old") is None or old is None or old != raw_replace["old"]:
                change_state(coord, tmdb, replace=None)
                raise RuntimeError(f"Radarr already replaced {describe(movie)} while the download ran")
            now_files = waiting(tmdb, downloads)
            if len(now_files) != 1 or _file_stamp(root, now_files[0]) != raw_replace.get("file"):
                change_state(coord, tmdb, replace=None)
                raise RuntimeError(
                    f"Waiting file for {describe(movie)} changed since the replacement download finished"
                )
        else:
            manual_files = None
    # kept until Radarr is seen to have the file, on the Radarr sent the scan
    change_state(coord, tmdb, pending={"old": old, "at": time.time(), "url": url})
    try:
        queued = (
            radarr.manual_import(url, key, manual_files)
            if manual_files is not None
            else radarr.downloaded_movies_scan(url, key, seen_folder)
        )
    except (requests.HTTPError, radarr.RadarrKeyError) as e:
        # Radarr refused the scan (4xx), or it was never sent: nothing queued to check. A 5xx may have queued one
        if isinstance(e, radarr.RadarrKeyError) or (e.response is not None and e.response.status_code < 500):
            change_state(coord, tmdb, pending=None)
        raise
    try:
        command = wait_for_radarr(url, key, queued)
    except ImportEnded:
        change_state(coord, tmdb, pending=None)  # the next sync scans what still waits again
        raise
    here = {**movie, "id": before["id"]}  # the movie's id on this Radarr
    return verified(here, downloads, url, key, coord, old, said(command.get("message"), key))


def after_download(thread: threading.Thread, movie: dict, downloads: Path, coord) -> None:
    """Once the film's job is over, its file goes to Radarr at once, not at the next sync."""
    thread.join()
    with sonarr_sync.on_coordinator(coord):
        tmdb = int(movie["tmdbId"])
        if tmdb in active_movies(coord):
            return  # paused or waiting again: the next sync imports it once it is done
        own = read_movie_state(coord, tmdb)
        files = waiting(tmdb, downloads)
        if not files and not own.get("pending"):
            _retire_replace_if_empty(coord, tmdb, downloads, own)
            return
        if len(files) == 1 and isinstance(own.get("replace"), dict) and not own["replace"].get("file"):
            stamped = {**own["replace"], "file": _file_stamp(movie_root(tmdb, downloads), files[0])}
            change_state(coord, tmdb, replace=stamped)
        url, key = radarr_setup(coord)
        if url:
            import_and_tell(movie, downloads, url, key, coord)


def import_and_tell(movie: dict, downloads: Path, url: str, key: str, coord) -> bool:
    """import_movie, with its outcome told; True when it failed. Once at a time per movie: a second scan of the same
    file would race the first, and could tell a failure while the first still imports it."""
    global imports_ended
    tmdb = int(movie["tmdbId"])
    with importing_lock:
        if tmdb in importing:
            return False  # handed to Radarr already, by the sync or the download's follower
        importing.add(tmdb)
    try:
        return tell_import(movie, downloads, url, key, coord)
    finally:
        with importing_lock:
            importing.discard(tmdb)
            imports_ended += 1


def tell_import(movie: dict, downloads: Path, url: str, key: str, coord) -> bool:
    notifications = (sonarr_sync.read_file(coord).get("notifications")) or {}
    tmdb = int(movie["tmdbId"])
    try:
        if import_movie(movie, downloads, url, key, coord):
            sonarr_sync.notify(notifications, "success", f"{describe(movie)} imported", "Radarr has its new file.")
        return False
    except (requests.RequestException, ValueError, OSError, RuntimeError) as e:
        why = radarr.radarr_failure(e) if isinstance(e, (requests.RequestException, ValueError)) else no_credentials(e)
        own = read_movie_state(coord, tmdb)
        if (own.get("failed") or {}).get("why") != why:  # the same cause at the next sync: told already
            sonarr_sync.notify(notifications, "error", f"{describe(movie)} not imported", why)
        change_state(coord, tmdb, failed={"why": why, "at": time.time()})
        print(f"Radarr import of {describe(movie)}: {why}", flush=True)
        return True


# ---- The sync: imports left over, never a download ----


def sync_movies(*, coordinator=None) -> int:
    """One pass over Radarr's missing movies: what waits for one is imported, what was left unchecked is checked. Nothing
    is downloaded: that is asked for by hand. 0 when all went well (or no Radarr is set up), 1 when something failed."""
    url, key = radarr_setup(coordinator)
    if not url:
        return 0
    if not sweep_lock.acquire(blocking=False):
        print("A movie sync is already running, nothing to do.", flush=True)
        return 0
    try:
        with sonarr_sync.on_coordinator(coordinator) as coord:
            try:
                all_movies = radarr.radarr_movies(url, key)
                last_failure.pop("radarr", None)
            except (requests.RequestException, ValueError) as e:
                why = radarr.radarr_failure(e)
                if last_failure.get("radarr") != why:
                    notifications = sonarr_sync.read_file(coord).get("notifications") or {}
                    sonarr_sync.notify(notifications, "error", "DownStream movie sync stopped", why)
                last_failure["radarr"] = why
                print(f"Movie sync stopped: {why}", flush=True)
                return 1
            state = read_state(coord)
            due = [
                m
                for m in all_movies
                if not m.get("hasFile")
                or (
                    isinstance(own := state.get(str(m.get("tmdbId"))), dict)
                    and _active_replace(own, m, url) is not None
                )
            ]
            return finish_imports(due, url, key, coord, snapshot=state)
    finally:
        sweep_lock.release()


def finish_imports(missing: list[dict], url: str, key: str, coord, *, snapshot: dict | None = None) -> int:
    downloads = coord.downloads_dir()
    busy, failed = active_movies(coord), 0
    listed = {str(m.get("tmdbId")) for m in missing}
    source = read_state(coord) if snapshot is None else snapshot
    with starting_lock:
        live_state = read_state(coord)
        live_busy = active_movies(coord)
        for tmdb, snap_own in source.items():
            if not isinstance(snap_own, dict):
                continue
            live_own = live_state.get(tmdb)
            if not isinstance(live_own, dict):
                continue
            if tmdb not in listed:
                updates: dict[str, object] = {}
                if snap_own.get("pending") and live_own.get("pending") == snap_own.get("pending"):
                    updates["pending"] = None
                if (
                    snap_own.get("replace")
                    and live_own.get("replace") == snap_own.get("replace")
                    and int(tmdb) not in live_busy
                ):
                    updates["replace"] = None
                if updates:
                    change_state(coord, int(tmdb), **updates)
            elif (
                int(tmdb) not in live_busy
                and isinstance(snap_own.get("replace"), dict)
                and live_own.get("replace") == snap_own.get("replace")
            ):
                # A paused or restored replacement that later failed with no output retires its overwrite permission here.
                _retire_replace_if_empty(coord, int(tmdb), downloads, live_own)
    for movie in missing:
        tmdb = movie.get("tmdbId")
        if not isinstance(tmdb, int) or tmdb in busy or not movie.get("id"):
            continue
        # Recheck active jobs right before importing: a replacement may have been admitted mid-sweep.
        if tmdb in active_movies(coord):
            continue
        # read now: a download's follower writes it mid-sweep
        if waiting(tmdb, downloads) or read_movie_state(coord, tmdb).get("pending"):
            failed |= import_and_tell(movie, downloads, url, key, coord)
    return failed


# ---- The page: Radarr's movies with where each stands, and a download asked for by hand (#132, #273) ----

SETUP = ("ladder",)


class NotNow(RuntimeError):
    """A search or a download asked for that can't start now: the page shows why."""


def setup_of(entry: dict) -> dict:
    """Only what the page edits, never options that may hold a proxy's login."""
    return {k: entry[k] for k in SETUP if entry.get(k)}


def where(
    movie: dict,
    own: dict,
    busy: set[int],
    downloads: Path,
    job_failed: tuple[float, str] | None = None,
    *,
    url: str = "",
    has_waiting: bool | None = None,
) -> tuple[str, str]:
    """(status, why): imported, downloading (or handed to Radarr), else missing; why, the last thing that went wrong,
    while it still counts: a file an import failed on waits for a Retry, not a download, and so does a download that
    failed before any video (`job_failed`, its newest job's), unless told since."""
    tmdb = int(movie["tmdbId"])
    norm_url = url.rstrip("/")
    has_file = bool(movie.get("hasFile"))
    told = own.get("failed") or own.get("stopped") or {}
    current_file = (movie.get("movieFile") or {}).get("id") if has_file else None
    replace = _active_replace(own, movie, norm_url)
    replace_at = float(replace.get("at") or 0) if replace else 0.0
    imported_at = float((own.get("imported") or {}).get("at") or 0)
    active_pending = _active_pending(own, movie, norm_url)
    if has_waiting is None:
        has_waiting = bool(waiting(tmdb, downloads))
    active_wait = bool(active_pending or (has_waiting and (not has_file or replace is not None)))
    retired_failure = (
        has_file
        and current_file is not None
        and told.get("old") is not None
        and told.get("old") == current_file
        and (not norm_url or (told.get("url") or "").rstrip("/") == norm_url)
    )
    why = (
        told.get("why") or ""
        if (not has_file or (replace is not None and float(told.get("at") or 0) >= replace_at) or retired_failure)
        else ""
    )
    if job_failed and not active_wait:
        since = max(float(told.get("at") or 0), imported_at if has_file else 0.0)
        if job_failed[0] > since and (not has_file or (replace is not None and job_failed[0] >= replace_at)):
            why = job_failed[1]
    # a scan Radarr may still be importing (its poll cut short) is no failure yet: the next sync checks it
    fresh = bool(active_pending and time.time() - float(active_pending.get("at") or 0) <= sonarr_sync.IMPORT_WAIT)
    if tmdb in busy or tmdb in importing or fresh or (active_wait and not why):
        return "downloading", ""
    if has_file:
        return "imported", why
    return "missing", why


def covers_file(report: Mapping, movie: Mapping) -> bool:
    """Whether the search was made for the file Radarr has now, or there is none to replace. A search saved before its
    file was kept covers none."""
    return not movie.get("hasFile") or report.get("movie_file_id") == (movie.get("movieFile") or {}).get("id")


def last_search(
    own: dict, entry: dict, config: dict, movie: dict | None = None, *, any_file: bool = False
) -> dict | None:
    """The movie's last search, while the ladder, service priority, and Radarr identity still match. any_file: one made
    for another file too, to show but never to replace from."""
    report, ladder = own.get("search"), movie_ladder(entry, config)
    if not isinstance(report, dict) or (report.get("ladder_name") or "") != (ladder["name"] if ladder else ""):
        return None
    if any(
        not m.get("catalog") and sources.display_services_for_adapter(m.get("service", ""))
        for m in report.get("matches") or []
    ):
        return None
    if (report.get("ladder_stamp") or "") != ladder_fingerprint(ladder, config):
        return None
    if movie is not None and ladder and "profile" in ladder:
        current = profiles.disk(ladder, movie.get("movieFile") or {})["stamp"] if movie.get("hasFile") else None
        for match in report.get("matches", ()):
            if match.get("ladder_fit"):
                comparison = (match.get("decision") or {}).get("comparison") or {}
                if (comparison.get("current") or {}).get("stamp") != current:
                    return None
    if movie is not None and report.get("movie_title"):
        if report.get("movie_title") != str(movie.get("title") or "") or report.get("movie_year") != (
            movie.get("year") or None
        ):
            return None
    if movie is not None and not any_file and not covers_file(report, movie):
        return None
    return report


def _media_label(value) -> str:
    return value.strip() if isinstance(value, str) and "/" not in value and "\\" not in value else ""


@functools.lru_cache(maxsize=512)
def _media_languages(value: str) -> tuple[str, ...]:
    tags = (_media_label(code).lower() for code in value.replace(",", "/").split("/"))
    return tuple(dict.fromkeys(sonarr_sync.LANGS.get(t, t) for t in tags if t and t != "und"))


def _positive(value) -> int:
    return value if type(value) is int and value > 0 else 0


@functools.lru_cache(maxsize=512)
def _media_height(resolution: str, width: int, height: int) -> int | None:
    if resolution and (match := re.fullmatch(r"(\d{1,5})\s*[xX]\s*(\d{1,5})", resolution)):
        width, height = map(int, match.groups())
    return quality.eq_height({"width": width, "height": height}) or None


def movie_file_track(file: Mapping) -> dict:
    """Radarr's video in the same resolution classes and kbps as a service's tracks."""
    info = file.get("mediaInfo")
    if not isinstance(info, Mapping):
        info = {}
    dynamic = quality.norm_range_name(info.get("videoDynamicRangeType") or info.get("videoDynamicRange"))
    layers = ["DV"] if "DV" in dynamic or "DOLBY VISION" in dynamic else []
    if "HDR10P" in dynamic:
        layers.append("HDR10P")
    elif "HDR" in dynamic or "PQ" in dynamic:
        layers.append("HDR10")
    if "HLG" in dynamic:
        layers.append("HLG")
    rate = str(info.get("videoBitrate") or "")
    return {
        "height": _media_height(
            _media_label(info.get("resolution")), _positive(info.get("width")), _positive(info.get("height"))
        )
        or 0,
        "codec": quality.norm_codec_name(info.get("videoCodec")),
        "range": layers[0] if layers else "SDR",
        "layers": layers or ["SDR"],
        "bitrate": int(rate) // 1000 if rate.isdecimal() else 0,
    }


def _other_group(file: Mapping, service: str, current: str | None, entry: Mapping, config: Mapping) -> str | None:
    if not (config.get("settings") or {}).get("upgrade_other_groups"):
        return None
    group = str(file.get("releaseGroup") or "")

    def tag(source: str) -> str:
        return sonarr_sync.release_group_of({**entry, "service": source}, dict(config))[0]

    target = tag(service)
    if not target or target.casefold() == group.casefold():
        return None
    if current and not sources.upgrade_by_service_priority_enabled(entry, config):
        if (own := tag(current)) and own.casefold() == group.casefold():
            return None
    return group or "no group"


def upgrade_eligible(movie: Mapping, entry: Mapping, config: Mapping, configured: Sequence[str] = ()) -> bool:
    """Skip service searches when no allowed replacement could improve this file."""
    file = movie.get("movieFile")
    if (
        not movie.get("hasFile")
        or not isinstance(file, dict)
        or type(file.get("id")) is not int
        or type(movie.get("tmdbId")) is not int
        or entry.get("skip_upgrades")
    ):
        return False
    ladder = movie_ladder(entry, config)
    if ladder and "profile" in ladder:
        policy = ladder["profile"]
        if not policy.get("upgrades"):
            return False
        target_tier, target_score = policy.get("target_tier"), policy.get("target_score")
        if target_tier or target_score is not None:
            current = profiles.disk(ladder, file)
            score, tier = current.get("score"), current.get("tier")
            missing = current.get("missing_audio") or current.get("missing_subs")
            if (
                score is not None
                and not missing
                and (not target_tier or (tier is not None and tier <= target_tier))
                and (target_score is None or score >= target_score)
            ):
                return False
        return True
    track = movie_file_track(file)
    if not ladder:
        return quality.eq_height(track) > 0
    if quality.step_of(ladder, track) != 1:
        return True
    current = sonarr_sync.file_source_service(file, configured)
    return any(
        sources.should_upgrade_candidate(
            current_step=1, current_service=current, candidate_step=1, candidate_service=tag, show=entry, config=config
        )[0]
        or _other_group(file, tag, current, entry, config)
        for tag in configured
    )


def upgrade_from_report(
    movie: Mapping, report: Mapping, entry: Mapping, config: Mapping, *, checked: str | None = None
) -> dict | None:
    """First verified improvement in a movie search, already ranked across services."""
    file = movie.get("movieFile")
    if (
        not movie.get("hasFile")
        or not isinstance(file, dict)
        or type(file.get("id")) is not int
        or entry.get("skip_upgrades")
    ):
        return None
    ladder = movie_ladder(entry, config)
    profile = ladder.get("profile") if ladder else None
    if profile is not None and not profile.get("upgrades"):
        return None
    track = movie_file_track(file)
    if not ladder and not quality.eq_height(track):
        return None
    current = sonarr_sync.file_source_service(file, report.get("searched") or ())
    step = quality.step_of(ladder, track) if ladder and not profile else None
    for match in report.get("matches") or ():
        if not match.get("ladder_fit") or match.get("track_error"):
            continue
        service = match["service"]
        better = match.get("ladder_step")
        group = decision = None
        if profile:
            decision = match.get("decision") or {}
            comparison = decision.get("comparison") or {}
            if not (reason := comparison.get("upgrade")):
                continue
            step = comparison["current"]["tier"]
            current = comparison["current"]["service"]
            better = decision["tier"]
        else:
            previous, proposed = step, better
            if ladder:
                if better is None:
                    continue
                group = _other_group(file, service, current, entry, config)
            else:
                before = quality.eq_height(track), quality.track_hdr_rank(track)
                after = quality.eq_height(match), quality.track_hdr_rank({"range": match.get("video_range")})
                if after < before:
                    continue
                previous, proposed = (2 if after > before else 1), 1
            upgrade, reason = sources.should_upgrade_candidate(
                current_step=previous,
                current_service=current,
                candidate_step=proposed,
                candidate_service=service,
                show=entry,
                config=config,
            )
            if not upgrade:
                if not group or step != better:
                    continue
                reason = "quality"
        return {
            "kind": "movie",
            "tmdbId": int(movie["tmdbId"]),
            "title": str(movie.get("title") or ""),
            "year": movie.get("year") or None,
            "movieFileId": file.get("id"),
            "ladder": ladder["name"] if ladder else "",
            "file": quality.track_label(track) + (f" from {group}" if group else ""),
            "group": group,
            "fileStep": step,
            "better": match.get("quality") or quality.track_label({**match, "range": match.get("video_range")}),
            "betterStep": better,
            "service": service,
            **{k: match[k] for k in ("display_service", "catalog") if match.get(k)},
            "title_id": match["title"],
            "upgrade_reason": reason,
            **({"current_service": current} if current else {}),
            **({"decision": decision} if decision else {}),
            "profile_stamp": ladder_fingerprint(ladder, config),
            "checked": checked
            or datetime.fromtimestamp(_latest_search(report) or time.time(), timezone.utc).isoformat(),
        }
    return None


def _checked_timestamp(value: object) -> float:
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


def upgrade_listing(coord: JobCoordinator, library: list[dict], stored: list[dict], url: str) -> list[dict]:
    """A newer complete search replaces a stored finding, even when it finds no upgrade."""
    config = sonarr_sync.read_file(coord)
    entries, state = movie_entries(config), read_state(coord)
    saved = {item["tmdbId"]: item for item in stored if item.get("kind") == "movie" and type(item.get("tmdbId")) is int}
    busy, downloads = active_movies(coord), coord.downloads_dir()
    out = []
    for movie in library:
        tmdb, file = movie.get("tmdbId"), movie.get("movieFile")
        if (
            type(tmdb) is not int
            or not movie.get("hasFile")
            or not isinstance(file, dict)
            or type(file.get("id")) is not int
        ):
            continue
        own, entry = state.get(str(tmdb), {}), entries.get(tmdb, {})
        if entry.get("skip_upgrades") or (not own.get("search") and tmdb not in saved):
            continue
        imported = own.get("imported") or {}
        item = saved.get(tmdb)
        if item:
            ladder = movie_ladder(entry, config)
            if (
                type(item.get("movieFileId")) is not int
                or item.get("movieFileId") != file.get("id")
                or not isinstance(item.get("service"), str)
                or not item["service"]
                or not isinstance(item.get("title_id"), str)
                or not item["title_id"]
                or not isinstance(item.get("title"), str)
                or not item["title"]
                or item.get("profile_stamp") != ladder_fingerprint(ladder, config)
                or (ladder and "profile" in ladder and not ladder["profile"].get("upgrades"))
            ):
                item = None
        report = last_search(own, entry, config, movie)
        if report and (
            not item or not item.get("checked") or _latest_search(report) >= _checked_timestamp(item["checked"])
        ):
            try:
                fresh = upgrade_from_report(movie, report, entry, config)
            except (KeyError, TypeError, ValueError):
                fresh = None
            if fresh or not search_incomplete(report):
                item = fresh
        if not item:
            continue
        checked_at = _checked_timestamp(item.get("checked"))
        if (
            imported.get("file") is not None
            and imported["file"] != file.get("id")
            and float(imported.get("at") or 0) >= checked_at
        ):
            continue
        images = {i.get("coverType"): i.get("remoteUrl") for i in movie.get("images") or [] if isinstance(i, dict)}
        out.append(
            {
                **item,
                "poster": images.get("poster"),
                "fanart": images.get("fanart"),
                "running": where(movie, own, busy, downloads, url=url)[0] == "downloading",
            }
        )
    return sorted(out, key=lambda item: (str(item.get("title") or "").casefold(), item["tmdbId"]))


def _file_summary(file: dict) -> dict | None:
    info = file.get("mediaInfo")
    if not isinstance(info, dict):
        info = {}

    def languages(value) -> list[str]:
        return list(_media_languages(value)) if isinstance(value, str) else []

    height = _media_height(
        _media_label(info.get("resolution")), _positive(info.get("width")), _positive(info.get("height"))
    )
    size = _positive(file.get("size"))
    duration = _media_label(info.get("runTime"))
    seconds = 0
    if duration and re.fullmatch(r"(?:\d{1,3}:)?\d{1,2}:\d{2}", duration):
        for part in duration.split(":"):
            seconds = seconds * 60 + int(part)
    channels = info.get("audioChannels")
    dynamic = quality.norm_range_name(_media_label(info.get("videoDynamicRangeType"))).replace("HDR10PLUS", "HDR10P")
    summary = {
        "height": height,
        "video": quality.norm_codec_name(_media_label(info.get("videoCodec"))),
        "videoBitrate": _positive(info.get("videoBitrate")) or None,
        "averageBitrate": round(size * 8 / seconds) if size and seconds else None,
        "audio": _media_label(info.get("audioCodec")),
        "channels": channels if type(channels) in (int, float) and channels > 0 else None,
        "audioLanguages": languages(info.get("audioLanguages")),
        "subtitles": languages(info.get("subtitles")),
        "size": size or None,
        "releaseGroup": _media_label(file.get("releaseGroup")),
    }
    if dynamic and dynamic != "SDR":
        summary["track"] = {"range": "DV" if dynamic.startswith("DV") else dynamic}
    return summary if any(summary.values()) else None


def _release_date(value: object) -> str | None:
    """Radarr's calendar day, even when it supplies a timestamp with an offset."""
    if not isinstance(value, str) or not re.match(r"\d{4}-\d{2}-\d{2}(?:T|$)", value):
        return None
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        return None


def listing(url: str, key: str, coord, *, library: list[dict] | None = None) -> list[dict]:
    """Every movie Radarr has, with its art, its preferences, its last search and where it stands, by title."""
    with sonarr_sync.on_coordinator(coord) as coord:
        config = coord.config_store.read_raw()
        entries = movie_entries(config)
        state, busy, downloads = read_state(coord), active_movies(coord), coord.downloads_dir()
        job_failures = failed_downloads(coord)
        out = []
        if library is None:
            library = radarr.radarr_movies(url, key)
        try:
            with os.scandir(downloads) as scan:
                folders = {e.name for e in scan if e.name.startswith("radarr-")}
        except FileNotFoundError:
            folders = set()
        except OSError:
            folders = None  # A mount can allow access by name without allowing directory listing.
        for m in library:
            if not isinstance(m.get("tmdbId"), int):
                continue
            if m.get("movieFile") and not isinstance(m["movieFile"], dict):
                m = {**m, "movieFile": {}}
            art = {i.get("coverType"): i.get("remoteUrl") for i in m.get("images") or [] if isinstance(i, dict)}
            entry = entries.get(m["tmdbId"]) or {}
            own = state.get(str(m["tmdbId"])) or {}
            tmdb = m["tmdbId"]
            has_waiting = (folders is None or f"radarr-{tmdb}" in folders) and bool(waiting(tmdb, downloads))
            status, why = where(m, own, busy, downloads, job_failures.get(tmdb), url=url, has_waiting=has_waiting)
            search = last_search(own, entry, config, m, any_file=True)
            out.append(
                {
                    "id": m.get("id"),
                    "tmdbId": m["tmdbId"],
                    "movieFileId": (m.get("movieFile") or {}).get("id") if m.get("hasFile") else None,
                    "title": str(m.get("title") or ""),
                    "year": m.get("year") or None,
                    "inCinemas": _release_date(m.get("inCinemas")),
                    "digitalRelease": _release_date(m.get("digitalRelease")),
                    "physicalRelease": _release_date(m.get("physicalRelease")),
                    "overview": str(m.get("overview") or ""),
                    "poster": art.get("poster"),
                    "fanart": art.get("fanart"),
                    "monitored": bool(m.get("monitored")),
                    "status": status,
                    "file": _file_summary(m["movieFile"]) if m.get("hasFile") and m.get("movieFile") else None,
                    "why": said(why, key),
                    "waiting": has_waiting
                    if (not m.get("hasFile") or _active_replace(own, m, url) is not None)
                    else False,
                    "setup": setup_of(entry),
                    "search": {k: v for k, v in search.items() if k != "service_signatures"} if search else None,
                }
            )
        return sorted(out, key=lambda m: m["title"].lower())


def connected_radarr(coord) -> tuple[str, str]:
    url, key = radarr_setup(coord)
    if not url:
        raise NotNow("Set up Radarr in Settings › Connections first")
    return url, key


def radarrs_movie(url: str, key: str, tmdb: int) -> dict:
    found = [m for m in radarr.radarr_movies(url, key, tmdb_id=tmdb) if m.get("tmdbId") == tmdb]
    if len(found) != 1:
        raise NotNow(f"Radarr has no movie with TMDB id {tmdb}")
    return found[0]


def best_match(movie: dict, coord) -> MovieCandidate:
    """Search for the best offer on the movie's ladder or explain why none matched."""
    report = search_movie(int(movie["tmdbId"]), coord, movie=movie)
    if best := report.best:
        return best
    if not report.searched:
        raise sonarr_sync.Unmatched("No configured services to search. Connect a service in Services first.")
    if not report.matches:
        failed = "".join(f". {f.service} could not be searched: {f.reason}" for f in report.failures)
        raise sonarr_sync.Unmatched(f"Not found on any configured service ({', '.join(report.searched)}){failed}")
    has = ", ".join(f"{m.display_service or m.service} has {m.quality_label or m.track_error}" for m in report.matches)
    raise sonarr_sync.Unmatched(f"Nothing fits the quality ladder {report.ladder_name}: {has}")


def picked_title(
    service: str,
    title: str | None,
    entry: dict,
    own: dict,
    movie: dict,
    config: dict,
    coord,
    *,
    catalog: str | None = None,
) -> str:
    """The film's title on the service picked: the one the current search matched as it is, any other checked to be this
    film, and with none given the service searched."""
    if title and title.startswith("-"):
        raise sonarr_sync.Unmatched("A title cannot start with '-'")
    if title and not safe_locator(title):
        raise sonarr_sync.Unmatched("The title picked cannot include credentials")
    cached = last_search(own, entry, config, movie)
    if (
        title
        and cached
        and "profile" not in (movie_ladder(entry, config) or {})
        and any(
            (m.get("service"), m.get("title")) == (service, title) and (not catalog or m.get("catalog") == catalog)
            for m in cached.get("matches") or []
        )
    ):
        return title
    _, engine = sonarr_sync.resolve_worker(service, config, coordinator=coord)
    deadline = time.monotonic() + SEARCH_TIMEOUT
    bounded = _engine_within(engine, deadline)
    params = sonarr_sync.serve_params({**entry, "service": service}, config, bounded)
    bounded = _engine_within(engine, deadline)
    if catalog and not title:
        match = _search_films(service, movie, bounded, params, selected=catalog)[0][1]
    else:
        match = find_film({"service": service, "title": title}, movie, bounded, _catalog_params(params, catalog or ""))
    if "profile" in (movie_ladder(entry, config) or {}) and (why := profiles.access_error(match)):
        raise NotNow(why)
    return match["title"]


def download_now(
    tmdb: int,
    coord,
    *,
    service: str | None = None,
    title: str | None = None,
    catalog: str | None = None,
    replace: bool = False,
    retry: bool = False,
    profile_stamp: str = "",
    reviewed_file: int | None = None,
    profile_upgrade: bool = False,
    tracks: dict[str, str] | None = None,
) -> None:
    """The movie downloaded now, asked for by hand: from the service picked, else from the best match on its ladder.
    What waits for it is handed to Radarr instead. `replace=True` allows redownloading a movie already on disk;
    `retry=True` restricts the call to retrying an existing waiting import."""
    sources.catalog_service_options(service or "", catalog)
    with sonarr_sync.on_coordinator(coord) as coord:
        url, key = connected_radarr(coord)
        norm_url = url.rstrip("/")
        movie, downloads = radarrs_movie(url, key, tmdb), coord.downloads_dir()
        own = read_movie_state(coord, tmdb)
        has_waiting = bool(waiting(tmdb, downloads))
        had_file = bool(movie.get("hasFile"))
        old_file = (movie.get("movieFile") or {}).get("id") if had_file else None
        if had_file and not replace:
            raise NotNow(f"Radarr already has {describe(movie)}")
        if had_file and old_file is None:
            raise NotNow(f"Radarr did not report a file id for {describe(movie)}")
        if replace and (type(reviewed_file) is not int or reviewed_file <= 0 or reviewed_file != old_file):
            raise NotNow("Radarr changed the file on disk. Search again before replacing it.")
        if tmdb in active_movies(coord):
            raise NotNow(f"{describe(movie)} is downloading already")
        replace_rec = _active_replace(own, movie, norm_url)
        pending_rec = _active_pending(own, movie, norm_url)
        retry_waiting = bool(pending_rec is not None or (has_waiting and (not had_file or replace_rec is not None)))
        forgotten = dict.fromkeys(("failed", "stopped", "miss", "match"))  # all but failed: an older DownStream's
        if retry_waiting:
            with importing_lock:
                if tmdb in importing:
                    raise NotNow(f"{describe(movie)} is already being imported by Radarr")
            change_state(coord, tmdb, **forgotten)  # the import tells its own outcome
            if import_and_tell(movie, downloads, url, key, coord):
                why = (read_movie_state(coord, tmdb).get("failed") or {}).get("why")
                raise NotNow(why or f"Radarr did not import {describe(movie)}")
            return
        if retry:
            raise NotNow(f"No download is waiting to import for {describe(movie)}")
        if had_file and has_waiting:
            raise NotNow(
                f"An earlier download for {describe(movie)} is waiting in {movie_root(tmdb, downloads).name}; "
                "clear it before redownloading"
            )
        if had_file and service and not covers_file(own.get("search") or {}, movie):  # none picked: searched for below
            raise NotNow("The last search doesn't cover the file Radarr has now. Search again before replacing it.")
        config = sonarr_sync.read_file(coord)
        entry = movie_entries(config).get(tmdb) or {}
        active = "profile" in (movie_ladder(entry, config) or {})
        if profile_stamp and not active:
            raise NotNow("Profile changed. Search again.")
        if active and service:
            if service not in configured_services(config, coord):
                raise NotNow("This service is no longer available")
            if profile_stamp:
                entry = {**entry, "_profile_stamp": profile_stamp}
                if profile_upgrade:
                    entry["_upgrade_file"] = movie["movieFile"]
        if service:
            title_id = picked_title(service, title, entry, own, movie, config, coord, catalog=catalog)
        else:
            best = best_match(movie, coord)
            service, title_id, catalog = best.service, best.title_id, best.catalog or None
        _, engine = sonarr_sync.resolve_worker(service, config, coordinator=coord)
        request = movie_request(
            entry, movie, service, title_id, config, downloads, engine, catalog=catalog, tracks=tracks
        )
        latest_movie = radarrs_movie(url, key, tmdb)
        if had_file and not latest_movie.get("hasFile"):
            raise NotNow("Radarr removed the file on disk. Search again.")
        if latest_movie.get("hasFile"):
            if not replace or not had_file:
                raise NotNow(f"Radarr already has {describe(movie)}")
            latest_file = (latest_movie.get("movieFile") or {}).get("id")
            if latest_file is None or latest_file != old_file:
                raise NotNow(f"Radarr imported another file for {describe(movie)}")
        started_at = time.time()
        with starting_lock:
            if tmdb in active_movies(coord):
                raise NotNow(f"{describe(movie)} is downloading already")
            latest = read_movie_state(coord, tmdb)
            if waiting(tmdb, downloads) or _active_pending(latest, latest_movie, norm_url) is not None:
                raise NotNow(f"{describe(movie)} is already waiting to import into Radarr")
            prior_replace = latest.get("replace")
            if replace and had_file:
                # Persist replacement intent before starting the worker so an interrupted process can still import it.
                change_state(coord, tmdb, replace={"old": old_file, "at": started_at, "url": norm_url})
            try:
                thread = dispatch(request, coord)
            except BaseException:
                if replace and had_file:
                    change_state(coord, tmdb, replace=prior_replace)
                raise
            if thread is None:
                if replace and had_file:
                    change_state(coord, tmdb, replace=prior_replace)
                raise NotNow(f"{describe(movie)} can't start now: it is queued already, or no download has room")
            change_state(
                coord,
                tmdb,
                **forgotten,
                pending=None,
                replace={"old": old_file, "at": started_at, "url": norm_url} if replace and had_file else None,
            )  # forgotten once it starts: a refusal keeps it
        follower = threading.Thread(target=after_download, args=(thread, movie, downloads, coord), daemon=True)
        follower.start()
        coord.track_sync_thread(follower)
