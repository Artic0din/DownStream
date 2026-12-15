"""Download Radarr's monitored missing movies with Downloader, then have Radarr import them (#131).

config.yaml maps a movie's TMDB id (shown in Radarr) to where it streams, as `series` maps a series' TVDB id,
without seasons, episodes or `since`:

    movies:
      603:
        service: NF
        title: https://www.netflix.com/title/20557937  # the film's own page; left out, the service is searched
        options: {--quality: 2160}   # over defaults and service_defaults, as a series' own
        service_options: {}
        ladder: 1080p                # its quality ladder (off: none); else its service's, else the settings'
        audio: [en, fr]              # audio languages asked for, in order (Downloader's --a-lang)
        subtitles: [en]              # subtitle languages (--s-lang)
        hold: true                   # not downloaded for now
        skip: true                   # never downloaded

With Radarr set up, each sync takes the movies Radarr monitors and has no file for, that have a service here and
are neither held nor skipped. Each is matched on its service by its TMDB or IMDb id when the service lists one, else
by its title and Radarr's very year, so a remake or another film of the same name is never taken for it (a listing a
year off or undated is left for its URL to be pasted), and downloaded as one direct job: a film, so no `wanted`. It
lands in radarr-<tmdb>/<Title (Year)> of the downloads folder. A video waiting there is the "already downloaded"
marker: it is handed to Radarr (DownloadedMoviesScan, the folder as Radarr sees it), never downloaded again, and
Radarr's import is followed to its end and checked on the Radarr set up now, by the movie's TMDB id: the movie must
have a new file. A scan whose outcome went unread (Radarr out of reach just then) is checked again at the next sync
before anything is downloaded. An import Radarr ended without one, the file gone, stops the movie's automatic
downloads until its service or title changes here, so a file Radarr puts elsewhere is never downloaded again and again.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from downstream.downloader.core.engine import EngineError, SyncEngine
from downstream.web import jobs, options, radarr
from downstream.web import sync as sonarr_sync
from downstream.web.files import no_credentials, read_json, write_atomic

STATE_FILE = "movies.json"  # per TMDB id: its match on the service, a miss, a scan left unchecked, an import gone wrong
YEAR_SLACK = (
    1  # a pasted page listed a year off Radarr's is still it (released one year, out the next); two is another film
)
SEARCH_LOOKS = 3  # search results listed when looking for the film: each is one listing on the service
NOT_FLAGS = {"service", "title_id", "wanted", "service_params", "output_dir"}

sweep_lock = threading.Lock()  # one movie sync at a time
last_failure: dict[str, str] = {}  # why the last sync could not ask Radarr: told once per cause
importing: set[int] = set()  # movies handed to Radarr right now: the sync and a download's follower never both
importing_lock = threading.Lock()
imports_ended = 0  # each import's end, told or not: the live stream carries it, the Movies screens load again (#257)


def radarr_setup(coord=None) -> tuple[str, str]:
    """The coordinator's Radarr URL and API key, from one settings snapshot: a save between two reads would send the
    new key to the old URL. ("", "") when no Radarr is set up."""
    settings = sonarr_sync._coord_settings(coord)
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
            if isinstance(entry, dict) and not isinstance(tmdb, bool) and int(tmdb) > 0:
                entries[int(tmdb)] = entry
    return entries


def wanted(entry: dict) -> bool:
    return bool(entry.get("service")) and not entry.get("hold") and not entry.get("skip")


def setup_key(entry: dict) -> list[str]:
    """What a match and a stop are kept for: a service or title changed since starts afresh."""
    return [str(entry.get("service") or ""), str(entry.get("title") or "")]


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
    return sonarr_sync._coord_data_path(STATE_FILE, sonarr_sync.DATA / STATE_FILE, coord)


def read_state(coord, strict: bool = False) -> dict:
    state = read_json(state_path(coord), {}, strict)
    return state if isinstance(state, dict) else {}


def change_state(coord, tmdb: int, **fields) -> None:
    """Set (or, given None, drop) fields of a movie's state; a file that can't be read now is never written over."""
    with coord.jobs_lock:
        state = read_state(coord, strict=True)
        own = {**(state.get(str(tmdb)) or {}), **fields}
        state[str(tmdb)] = {k: v for k, v in own.items() if v is not None}
        write_atomic(state_path(coord), json.dumps(state))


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
            f"{len(dated)} films on {service} are {describe(movie)}: paste the film's URL on the movie"
        )
    if alike:  # its title, never its year: a remake, or a listing that can't tell
        others = ", ".join(sorted({str(year_of(f) or "an unknown year") for f in alike}))
        raise sonarr_sync.Unmatched(
            f"{service} has {movie.get('title')} from {others}, not {year or 'a year Radarr gives'}: another film of "
            "that title? Paste the film's URL on the movie"
        )
    raise sonarr_sync.Unmatched(f"No film on {service} is {describe(movie)} yet")


def find_film(entry: dict, movie: dict, engine: SyncEngine, params: dict) -> dict:
    """{"title": what Downloader downloads, "name", "year", "how"}: the pasted page's one film, else the service's
    search by the movie's title, each result that bears it listed."""
    service = str(entry["service"])
    if pasted := entry.get("title"):
        titles = engine.catalogue.list_titles(service, str(pasted), options=params).titles
        films = [t for t in titles if t.get("type") == "movie"]
        if len(films) != 1:
            raise sonarr_sync.Unmatched(
                f"The page pasted for {describe(movie)} lists {len(films)} films on {service}: paste the film's own URL"
            )
        film = films[0]
        # the film's own page, yet another film by its ids or by its year: a remake's page pasted by mistake
        listed_year, year = year_of(film), movie.get("year")
        if same_ids(film, movie) is False or (
            same_ids(film, movie) is None and year and listed_year and abs(listed_year - int(year)) > YEAR_SLACK
        ):
            raise sonarr_sync.Unmatched(
                f"The page pasted is {film.get('name')} ({listed_year or '?'}) on {service}, "
                f"not {describe(movie)}: another film of that title?"
            )
        return {"title": str(pasted), "name": film.get("name"), "year": listed_year, "how": "pasted"}
    names = names_of(movie)
    if not names:
        raise sonarr_sync.Unmatched(f"Radarr's movie {movie.get('tmdbId')} has no title to look for on {service}")
    results = engine.catalogue.search(
        service, str(movie.get("title") or movie.get("originalTitle")), options=params
    ).results
    films, unlisted = [], None
    for result in [r for r in results if sonarr_sync.title_key(r.get("title")) in names][:SEARCH_LOOKS]:
        if not (found := result.get("id") or result.get("url")):
            continue
        try:
            listed = [
                t
                for t in engine.catalogue.list_titles(service, str(found), options=params).titles
                if t.get("type") == "movie"
            ]
        except EngineError as e:
            if e.retryable:  # the service failed just now, not the film: kept to raise over a miss
                unlisted = unlisted or e
            continue  # one result the service can't list: the others still count
        if len(listed) == 1:  # a series or a collection is not the film's own page
            films.append({**result, **listed[0], "title": result.get("title"), "page": str(found)})
    try:
        film = pick(films, movie, service)
    except sonarr_sync.Unmatched:
        if unlisted:  # the film may be the result it failed to list: looked for again at the next sync, not tomorrow
            raise unlisted from None
        raise
    how = "id" if same_ids(film, movie) else "title and year"
    return {"title": film["page"], "name": film.get("name") or film.get("title"), "year": year_of(film), "how": how}


def matched(
    entry: dict,
    movie: dict,
    config: dict,
    coord,
    engine: SyncEngine,
    *,
    manual: bool = False,
    record_miss: bool = True,
) -> dict:
    """find_film's match, kept until the movie's service or title changes; a miss is looked for again a day on."""
    tmdb, key = int(movie["tmdbId"]), setup_key(entry)
    own = read_state(coord).get(str(tmdb)) or {}
    if (match := own.get("match")) and match.get("for") == key:
        return match
    missed = own.get("miss") or {}
    if (
        not manual
        and missed.get("for") == key
        and time.time() - float(missed.get("at") or 0) < sonarr_sync.PROGRAMME_RETRY
    ):
        raise sonarr_sync.Unmatched(missed.get("why") or "Not found on the service")
    show = {**entry, "service": str(entry["service"])}
    try:
        found = find_film(entry, movie, engine, sonarr_sync.serve_params(show, config, engine))
    except sonarr_sync.Unmatched as e:
        if record_miss:
            change_state(coord, tmdb, miss={"at": time.time(), "why": str(e), "for": key}, match=None)
        raise
    found = {**found, "for": key}
    if record_miss:
        change_state(coord, tmdb, match=found, miss=None)
    else:
        change_state(coord, tmdb, match=found)
    return found


# ---- The download: one direct job per film ----


def _movie_dl_params(show: dict, config: dict, engine: SyncEngine) -> tuple[dict, dict]:
    service = str(show["service"])
    dl, own = sonarr_sync.stacked(show, config)
    dl_config = options.from_dl_config(engine.system.config().dl, service)  # downstream.yaml's, as for an episode
    dl_config.pop("skip_existing", None)  # the archive would skip a film Radarr has lost since: nothing to import
    for key in ("proxy", "proxy_download"):
        if key in dl_config and sonarr_sync._drop_yaml_proxy(dl_config[key]):
            dl_config.pop(key)  # its login masked (http://***@host) by the engine's config: no proxy to log in to
    for flag, value in dl.items():
        if value is False:  # to_params drops false flags: the movie's own off still beats downstream.yaml's on
            dl_config.pop(options.name_of(flag), None)
    return {**dl_config, **options.to_params(dl, options.dl_specs())}, own


def movie_request(
    entry: dict, movie: dict, match: dict, config: dict, downloads: Path, engine: SyncEngine
) -> jobs.NormalizedJobRequest:
    """The film's direct job: one item with no selector, so Downloader is sent no `wanted`. Its options:
    downstream.yaml's dl:, the defaults, its service's and its own, its audio and subtitles, then its quality ladder
    against its tracks."""
    tmdb, service = int(movie["tmdbId"]), str(entry["service"])
    show = {**entry, "service": service}
    params, own = _movie_dl_params(show, config, engine)
    if audio := entry.get("audio"):
        params["a_lang"] = [str(a) for a in ([audio] if isinstance(audio, str) else audio)]
    if subtitles := entry.get("subtitles"):
        params["s_lang"] = [str(s) for s in ([subtitles] if isinstance(subtitles, str) else subtitles)]
    if ladder := sonarr_sync.ladder_of(show, config):
        asked = {
            **params,
            **sonarr_sync.serve_params(show, config, engine),
            "service": service,
            "title_id": match["title"],
            "wanted": None,
        }
        if tracks := sonarr_sync.list_tracks(show, config, asked, ladder, engine):
            sonarr_sync.apply_ladder_tracks(show, asked, ladder, tracks)
        params = asked
    flags = {options.flag_of(k): v for k, v in params.items() if k not in NOT_FLAGS}
    label = describe(movie)
    direct = jobs.DirectDownloadRequest(
        service,
        str(match["title"]),
        (jobs.DirectItemRequest(f"tmdb-{tmdb}", None, label),),
        options=flags,
        service_options=own,
        output_dir=str(movie_root(tmdb, downloads) / folder_name(movie)),
    ).to_normalized_request(downloads)
    return jobs.NormalizedJobRequest(
        direct.service,
        direct.title_id,
        direct.items,
        {**direct.runtime_options(), "radarr_tmdb": tmdb},
    )


def active_movies(coord) -> set[int]:
    """The TMDB ids a movie job still works on (waiting, running or paused)."""
    busy = set()
    for job in sonarr_sync._coord_job_store(coord).load():
        tmdb = job.request.effective_options.get("radarr_tmdb")
        if job.state in jobs.ACTIVE_JOB_STATES and isinstance(tmdb, int):
            busy.add(tmdb)
    return busy


def failed_downloads(coord) -> dict[int, tuple[float, str]]:
    """Per TMDB id whose newest job failed: when it ended and why, its run's own cause (a failure before any video
    leaves nothing for Radarr, so no import tells it)."""
    newest: dict[int, jobs.DownstreamJob] = {}
    for job in sonarr_sync._coord_job_store(coord).load():
        tmdb = job.request.effective_options.get("radarr_tmdb")
        if isinstance(tmdb, int) and (tmdb not in newest or job.created_at > newest[tmdb].created_at):
            newest[tmdb] = job
    failed = {job.id: tmdb for tmdb, job in newest.items() if job.state == "failed"}
    causes: dict[str, str] = {}
    if failed:
        for path in sorted(sonarr_sync._coord_runs_dir(coord).glob("*.json"), reverse=True):  # newest run first
            card = read_json(path, {})
            batch = card.get("batch") if isinstance(card, dict) else None
            if isinstance(batch, str) and batch in failed and card.get("cause"):  # a card's batch may be anything
                causes.setdefault(batch, str(card["cause"]))
    return {
        tmdb: (newest[tmdb].updated_at.timestamp(), causes.get(job_id) or "The download failed")
        for job_id, tmdb in failed.items()
    }


def dispatch(request: jobs.NormalizedJobRequest, coord) -> threading.Thread | None:
    """Admit the film's job and start it, as a film picked on the page is; None when it is not started now (the same
    film queued already, or no room: the next sync asks again)."""
    result = coord.admit_download(request, jobs.generate_job_id(), store=sonarr_sync._coord_job_store(coord))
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
    movie: dict, entry: dict, downloads: Path, url: str, key: str, coord, old, message: str, *, settled: bool = True
) -> int | None:
    """Radarr checked to have the movie's new file (not `old`): its id, the download's folder cleared. Without one, an
    import Radarr may still be running (not `settled`) is waited for (None); else why is raised, and the movie stopped
    when its file is gone too."""
    tmdb = int(movie["tmdbId"])
    after = this_radarrs(url, key, movie)
    file_id = (after.get("movieFile") or {}).get("id")
    if not (after.get("hasFile") and file_id and file_id != old):
        if not settled:
            return None
        why = f"Radarr finished the import but {describe(movie)} has no new file: {message or 'see Activity in Radarr'}"
        fields: dict = {"pending": None}
        if not waiting(tmdb, downloads):  # the file is gone, yet not to this movie: downloading it again would loop
            fields["stopped"] = {"why": why, "for": setup_key(entry), "at": time.time()}
        change_state(coord, tmdb, **fields)
        raise RuntimeError(why)
    if not waiting(tmdb, downloads):
        shutil.rmtree(movie_root(tmdb, downloads), ignore_errors=True)
    change_state(coord, tmdb, imported={"file": file_id, "at": time.time()}, failed=None, pending=None)
    return int(file_id)


def import_movie(movie: dict, entry: dict, downloads: Path, url: str, key: str, coord) -> int | None:
    """Hand what waits for the movie to Radarr and check Radarr has its new file: the file's id. None when Radarr
    already had one (what waits stays, for a look by hand), or when nothing waits and no scan is left unchecked."""
    tmdb, url = int(movie["tmdbId"]), url.rstrip("/")
    root = movie_root(tmdb, downloads)
    if pending := (read_state(coord).get(str(tmdb)) or {}).get("pending"):
        if pending.get("url") != url:  # handed to a Radarr since replaced: this one never had the scan to check
            change_state(coord, tmdb, pending=None)
        else:
            # a scan whose outcome went unread (its poll cut short, Radarr out of reach): checked, never sent twice
            settled = time.time() - float(pending.get("at") or 0) > sonarr_sync.IMPORT_WAIT
            return verified(movie, entry, downloads, url, key, coord, pending.get("old"), "", settled=settled)
    files = waiting(tmdb, downloads)
    if not files:
        return None
    before = this_radarrs(url, key, movie)
    if before.get("hasFile"):
        print(f"Radarr already has {describe(movie)}: its download waits in {root.name}", flush=True)
        return None
    old = (before.get("movieFile") or {}).get("id")
    top = root / files[0].relative_to(root).parts[0]
    folder = top if top.is_dir() else root
    # kept until Radarr is seen to have the file, on the Radarr sent the scan
    change_state(coord, tmdb, pending={"old": old, "at": time.time(), "url": url})
    try:
        queued = radarr.downloaded_movies_scan(url, key, sonarr_sync.seen_by("radarr_downloads", folder))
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
    return verified(here, entry, downloads, url, key, coord, old, said(command.get("message"), key))


def after_download(thread: threading.Thread, movie: dict, downloads: Path, coord) -> None:
    """Once the film's job is over, its file goes to Radarr at once, not at the next sync."""
    thread.join()
    with sonarr_sync.on_coordinator(coord):
        if int(movie["tmdbId"]) in active_movies(coord):
            return  # paused or waiting again: the next sync imports it once it is done
        url, key = radarr_setup(coord)
        entry = movie_entries(sonarr_sync.read_file(coord)).get(int(movie["tmdbId"]))
        if url and entry:
            import_and_tell(movie, entry, downloads, url, key, coord)


def import_and_tell(movie: dict, entry: dict, downloads: Path, url: str, key: str, coord) -> bool:
    """import_movie, with its outcome told; True when it failed. Once at a time per movie: a second scan of the same
    file would race the first, and could stop the movie while the first still imports it."""
    global imports_ended
    tmdb = int(movie["tmdbId"])
    with importing_lock:
        if tmdb in importing:
            return False  # handed to Radarr already, by the sync or the download's follower
        importing.add(tmdb)
    try:
        return tell_import(movie, entry, downloads, url, key, coord)
    finally:
        with importing_lock:
            importing.discard(tmdb)
            imports_ended += 1


def tell_import(movie: dict, entry: dict, downloads: Path, url: str, key: str, coord) -> bool:
    notifications = (sonarr_sync.read_file(coord).get("notifications")) or {}
    tmdb = int(movie["tmdbId"])
    try:
        if import_movie(movie, entry, downloads, url, key, coord):
            sonarr_sync.notify(notifications, "success", f"{describe(movie)} imported", "Radarr has its new file.")
        return False
    except (requests.RequestException, ValueError, OSError, RuntimeError) as e:
        why = radarr.radarr_failure(e) if isinstance(e, (requests.RequestException, ValueError)) else no_credentials(e)
        own = read_state(coord).get(str(tmdb)) or {}
        if (own.get("failed") or {}).get("why") != why:  # the same cause at the next sync: told already
            sonarr_sync.notify(notifications, "error", f"{describe(movie)} not imported", why)
        change_state(coord, tmdb, failed={"why": why, "at": time.time()})
        print(f"Radarr import of {describe(movie)}: {why}", flush=True)
        return True


# ---- The sync ----


def sync_movies(*, coordinator=None) -> int:
    """One pass over Radarr's monitored missing movies: what waits imported, the rest matched and downloaded.
    0 when all went well (or no Radarr, or no movie is set up), 1 when something failed."""
    url, key = radarr_setup(coordinator)
    if not url:
        return 0
    if not sweep_lock.acquire(blocking=False):
        print("A movie sync is already running, nothing to do.", flush=True)
        return 0
    try:
        with sonarr_sync.on_coordinator(coordinator) as coord:
            config = sonarr_sync.read_file(coord)
            entries = movie_entries(config)
            if not entries or not sonarr_sync.in_download_window():
                return 0
            notifications = config.get("notifications") or {}
            try:
                asked = time.time()  # an import after this is not in Radarr's answer
                missing = radarr.radarr_movies(url, key, monitored=True, missing=True)
                last_failure.pop("radarr", None)
            except (requests.RequestException, ValueError) as e:
                why = radarr.radarr_failure(e)
                if last_failure.get("radarr") != why:
                    sonarr_sync.notify(notifications, "error", "DownStream movie sync stopped", why)
                last_failure["radarr"] = why
                print(f"Movie sync stopped: {why}", flush=True)
                return 1
            return sync_missing(missing, entries, config, url, key, coord, asked)
    finally:
        sweep_lock.release()


def sync_missing(
    missing: list[dict], entries: dict[int, dict], config: dict, url: str, key: str, coord, asked: float
) -> int:
    downloads = sonarr_sync._coord_downloads(coord)
    busy, state, failed = active_movies(coord), read_state(coord), 0
    listed = {str(m.get("tmdbId")) for m in missing}
    for tmdb in [t for t, own in state.items() if t not in listed and isinstance(own, dict) and own.get("pending")]:
        change_state(coord, int(tmdb), pending=None)  # Radarr has it now, or wants it no more: nothing left to check
    for movie in missing:
        tmdb = movie.get("tmdbId")
        entry = entries.get(tmdb) if isinstance(tmdb, int) else None
        if not entry or not wanted(entry) or tmdb in busy or not movie.get("id"):
            continue
        own = read_state(coord).get(str(tmdb)) or {}  # read now: the download's follower writes it mid-sweep
        # downloaded already, or handed to Radarr unchecked: Radarr is asked again, nothing downloaded twice
        if waiting(tmdb, downloads) or own.get("pending"):
            failed |= import_and_tell(movie, entry, downloads, url, key, coord)
            continue
        if (own.get("stopped") or {}).get("for") == setup_key(entry):
            continue  # an import Radarr ended without its file: not downloaded again until its setup changes
        if float((own.get("imported") or {}).get("at") or 0) >= asked:
            continue  # its download's follower imported it after Radarr listed it missing: Radarr has it now
        try:
            _, engine = sonarr_sync.resolve_worker(str(entry["service"]), config, coordinator=coord)
            match = matched(entry, movie, config, coord, engine)
            request = movie_request(entry, movie, match, config, downloads, engine)
            own = read_state(coord).get(str(tmdb)) or {}  # read again: its follower may import it while it is matched
            if own.get("pending") or float((own.get("imported") or {}).get("at") or 0) >= asked:
                continue
            if thread := dispatch(request, coord):
                follower = threading.Thread(target=after_download, args=(thread, movie, downloads, coord), daemon=True)
                follower.start()
                coord.track_sync_thread(follower)
        except sonarr_sync.Unmatched as e:  # not on the service (yet): looked for again tomorrow
            print(f"{describe(movie)}: {e}", flush=True)
        except (sonarr_sync.JobFailed, EngineError, ValueError, OSError, jobs.JobStoreError) as e:
            failed = 1
            print(f"{describe(movie)} not downloaded: {no_credentials(e)}", flush=True)
    return failed


# ---- The page: Radarr's movies with where each stands, and a download asked for by hand (#132) ----

SETUP = ("service", "title", "ladder", "audio", "subtitles", "hold", "skip")  # what the page sets; options stay in YAML


class NotNow(RuntimeError):
    """A download asked for that can't start now: the page shows why."""


def setup_of(entry: dict) -> dict:
    """A movie's setup as the page edits it: never its options, which may hold a proxy's login. A language given
    alone (audio: en) is a list of one, as movie_request takes it."""
    setup = {k: entry[k] for k in SETUP if entry.get(k) not in (None, "", [])}
    return {k: [v] if k in ("audio", "subtitles") and isinstance(v, str) else v for k, v in setup.items()}


def where(
    movie: dict, entry: dict, own: dict, busy: set[int], downloads: Path, job_failed: tuple[float, str] | None = None
) -> tuple[str, str]:
    """(status, why): imported, downloading (or handed to Radarr), held (or skipped), else missing; why, the last
    thing that went wrong, while it still counts: a file an import failed on waits for a Retry, not a download, and
    so does a download that failed before any video (`job_failed`, its newest job's), unless told since."""
    tmdb, key = int(movie["tmdbId"]), setup_key(entry)
    if movie.get("hasFile"):
        return "imported", ""
    told: dict = max(  # the newest told: what the job's failure is newer than, or not
        (
            own[k]
            for k in ("failed", "stopped", "miss")
            if (own.get(k) or {}).get("why") and (k == "failed" or own[k].get("for") == key)
        ),
        key=lambda record: float(record.get("at") or 0),
        default={},
    )
    why = told.get("why") or ""
    if job_failed and not (own.get("pending") or waiting(tmdb, downloads)) and job_failed[0] > (told.get("at") or 0):
        why = job_failed[1]
    # a scan Radarr may still be importing (its poll cut short) is no failure yet: the next sync checks it
    fresh = time.time() - float((own.get("pending") or {}).get("at") or 0) <= sonarr_sync.IMPORT_WAIT
    if tmdb in busy or tmdb in importing or fresh or ((own.get("pending") or waiting(tmdb, downloads)) and not why):
        return "downloading", ""
    if entry.get("hold") or entry.get("skip"):
        return "held", ""
    return "missing", why


_TRACK_PARAM_KEYS = ("profile", "remote", "cdm_type", "server")


def _quality_key(
    entry: dict,
    config: dict,
    coord=None,
    engine: SyncEngine | None = None,
    dl_cache: dict[str, dict | None] | None = None,
) -> str:
    """Digest of movie setup and effective track-affecting options (including worker dl defaults; no secrets stored)."""
    if not entry.get("service"):
        return ""
    service = str(entry["service"])
    show = {**entry, "service": service}
    dl_raw: dict | None = None
    if engine is not None:
        dl_raw = engine.system.config().dl
    elif dl_cache is not None and service in dl_cache:
        dl_raw = dl_cache[service]
    elif coord is not None:
        with contextlib.suppress(EngineError, sonarr_sync.JobFailed, AttributeError):
            _, eng = sonarr_sync.resolve_worker(service, config, coordinator=coord)
            dl_raw = eng.system.config().dl
        if dl_cache is not None:
            dl_cache[service] = dl_raw
    dl, own = sonarr_sync.stacked(show, config)
    if dl_raw is not None:
        dl_config = options.from_dl_config(dl_raw, service)
        dl_config.pop("skip_existing", None)
        for key in ("proxy", "proxy_download"):
            if key in dl_config and sonarr_sync._drop_yaml_proxy(dl_config[key]):
                dl_config.pop(key)
        for flag, value in dl.items():
            if value is False:
                dl_config.pop(options.name_of(flag), None)
        params = {**dl_config, **options.to_params(dl, options.dl_specs())}
    else:
        params = options.to_params(dl, options.dl_specs())
    effective = {k: params[k] for k in _TRACK_PARAM_KEYS if k in params}
    relevant = {"for": setup_key(entry), "dl": effective, "own": own}
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, default=str).encode("utf8")).hexdigest()


def _quality_fresh(quality: dict | None, key: list[str], qkey: str = "") -> bool:
    if not isinstance(quality, dict) or quality.get("for") != key or not quality.get("checked"):
        return False
    if qkey and "qkey" in quality and quality.get("qkey") != qkey:
        return False
    try:
        checked = datetime.fromisoformat(str(quality["checked"]))
    except (TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) - checked < timedelta(days=7)


def _public_quality(
    quality: dict | None,
    entry: dict,
    config: dict,
    coord=None,
    dl_cache: dict[str, dict | None] | None = None,
) -> dict | None:
    if not entry.get("service") or not isinstance(quality, dict) or quality.get("remote"):
        return None
    video, audio = str(quality.get("video") or ""), str(quality.get("audio") or "")
    if not video and not audio:
        return None
    skey = setup_key(entry)
    if not _quality_fresh(quality, skey):
        return None
    if "qkey" in quality and quality.get("qkey") != _quality_key(entry, config, coord=coord, dl_cache=dl_cache):
        return None
    return {"video": video, "audio": audio, "checked": str(quality.get("checked") or "")}


def _save_quality_if_current(
    coord, tmdb: int, skey: list[str], qkey: str, started: int, stored: dict, engine: SyncEngine
) -> None:
    """Persist quality only if the movie's setup hasn't changed and no newer probe won while this one ran."""
    with coord.jobs_lock:
        current_config = sonarr_sync.read_file(coord)
        current_entry = movie_entries(current_config).get(tmdb) or {}
        if setup_key(current_entry) != skey or _quality_key(current_entry, current_config, engine=engine) != qkey:
            return
        state = read_state(coord, strict=True)
        own = dict(state.get(str(tmdb)) or {})
        prev_q = own.get("quality") if isinstance(own.get("quality"), dict) else {}
        prev_started = int(prev_q.get("started") or 0) if isinstance(prev_q.get("started"), int) else 0
        if prev_started and started < prev_started <= time.time_ns():
            return
        own["quality"] = stored
        state[str(tmdb)] = own
        write_atomic(state_path(coord), json.dumps(state))


def _movie_track_request(entry: dict, match: dict, config: dict, engine: SyncEngine) -> dict:
    service = str(entry["service"])
    show = {**entry, "service": service}
    params, _ = _movie_dl_params(show, config, engine)
    return {
        **params,
        **sonarr_sync.serve_params(show, config, engine),
        "service": service,
        "title_id": match["title"],
        "wanted": None,
    }


def probe_quality(tmdb: int, coord, *, refresh: bool = False) -> dict:
    """Best video and audio available on the movie's service, cached 7 days per setup in movies.json."""
    with sonarr_sync.on_coordinator(coord) as coord:
        url, key = radarr_setup(coord)
        if not url:
            raise NotNow("Set up Radarr in Settings › Connections first")
        config = sonarr_sync.read_file(coord)
        entry = movie_entries(config).get(tmdb) or {}
        if not entry.get("service"):
            raise NotNow("Pick a service for this movie first")
        _, engine = sonarr_sync.resolve_worker(str(entry["service"]), config, coordinator=coord)
        skey, qkey = setup_key(entry), _quality_key(entry, config, engine=engine)
        own = read_state(coord).get(str(tmdb)) or {}
        if not refresh and _quality_fresh(own.get("quality"), skey, qkey):
            q = own["quality"]
            return {
                "video": str(q.get("video") or ""),
                "audio": str(q.get("audio") or ""),
                "checked": str(q.get("checked") or ""),
                **({"remote": True} if q.get("remote") else {}),
            }
        started = time.time_ns()
        found = [m for m in radarr.radarr_movies(url, key, tmdb_id=tmdb) if m.get("tmdbId") == tmdb]
        if len(found) != 1:
            raise NotNow(f"Radarr has no movie with TMDB id {tmdb}")
        movie = found[0]
        match = matched(entry, movie, config, coord, engine, manual=True, record_miss=False)
        show = {**entry, "service": str(entry["service"])}
        asked = _movie_track_request(entry, match, config, engine)
        now = datetime.now(timezone.utc).isoformat()
        if asked.get("remote"):
            stored = {
                "video": "",
                "audio": "",
                "remote": True,
                "checked": now,
                "for": skey,
                "qkey": qkey,
                "started": started,
            }
            _save_quality_if_current(coord, tmdb, skey, qkey, started, stored, engine)
            return {"video": "", "audio": "", "remote": True, "checked": now}
        tracks = sonarr_sync.list_tracks(show, config, asked, sonarr_sync.EVERY_TRACK, engine)
        summary = sonarr_sync.summarize_tracks(tracks) or {"video": "", "audio": ""}
        stored = {
            "video": summary["video"],
            "audio": summary["audio"],
            "checked": now,
            "for": skey,
            "qkey": qkey,
            "started": started,
        }
        _save_quality_if_current(coord, tmdb, skey, qkey, started, stored, engine)
        return {"video": summary["video"], "audio": summary["audio"], "checked": now}


def listing(url: str, key: str, coord) -> list[dict]:
    """Every movie Radarr has, with its art, its setup here and where it stands, by title."""
    with sonarr_sync.on_coordinator(coord) as coord:
        config = sonarr_sync.read_file(coord)
        entries = movie_entries(config)
        state, busy, downloads = read_state(coord), active_movies(coord), sonarr_sync._coord_downloads(coord)
        job_failures = failed_downloads(coord)
        dl_cache: dict[str, dict | None] = {}
        out = []
        for m in radarr.radarr_movies(url, key):
            if not isinstance(m.get("tmdbId"), int):
                continue
            art = {i.get("coverType"): i.get("remoteUrl") for i in m.get("images") or [] if isinstance(i, dict)}
            entry = entries.get(m["tmdbId"]) or {}
            own = state.get(str(m["tmdbId"])) or {}
            status, why = where(m, entry, own, busy, downloads, job_failures.get(m["tmdbId"]))
            quality = _public_quality(own.get("quality"), entry, config, coord=coord, dl_cache=dl_cache)
            out.append(
                {
                    "tmdbId": m["tmdbId"],
                    "title": str(m.get("title") or ""),
                    "year": m.get("year") or None,
                    "overview": str(m.get("overview") or ""),
                    "poster": art.get("poster"),
                    "fanart": art.get("fanart"),
                    "monitored": bool(m.get("monitored")),
                    "status": status,
                    "why": said(why, key),
                    "setup": setup_of(entry),
                    **({"quality": quality} if quality else {}),
                }
            )
        return sorted(out, key=lambda m: m["title"].lower())


def download_now(tmdb: int, coord) -> None:
    """The movie downloaded now, as the sync would, a miss or a stop forgotten: asked for by hand. What waits for it
    is handed to Radarr instead."""
    with sonarr_sync.on_coordinator(coord) as coord:
        url, key = radarr_setup(coord)
        if not url:
            raise NotNow("Set up Radarr in Settings › Connections first")
        config = sonarr_sync.read_file(coord)
        entry = movie_entries(config).get(tmdb) or {}
        if not entry.get("service"):
            raise NotNow("Pick a service for this movie first")
        found = [m for m in radarr.radarr_movies(url, key, tmdb_id=tmdb) if m.get("tmdbId") == tmdb]
        if len(found) != 1:
            raise NotNow(f"Radarr has no movie with TMDB id {tmdb}")
        movie, downloads = found[0], sonarr_sync._coord_downloads(coord)
        if movie.get("hasFile"):
            raise NotNow(f"Radarr already has {describe(movie)}")
        if tmdb in active_movies(coord):
            raise NotNow(f"{describe(movie)} is downloading already")
        if waiting(tmdb, downloads) or (read_state(coord).get(str(tmdb)) or {}).get("pending"):
            change_state(coord, tmdb, failed=None, stopped=None, miss=None)  # the import tells its own outcome
            import_and_tell(movie, entry, downloads, url, key, coord)
            return
        _, engine = sonarr_sync.resolve_worker(str(entry["service"]), config, coordinator=coord)
        match = matched(entry, movie, config, coord, engine, manual=True)
        thread = dispatch(movie_request(entry, movie, match, config, downloads, engine), coord)
        if thread is None:
            raise NotNow(f"{describe(movie)} can't start now: it is queued already, or no download has room")
        change_state(coord, tmdb, failed=None, stopped=None, miss=None)  # forgotten once it starts: a refusal keeps it
        follower = threading.Thread(target=after_download, args=(thread, movie, downloads, coord), daemon=True)
        follower.start()
        coord.track_sync_thread(follower)
