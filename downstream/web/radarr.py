"""Radarr, the one instance set in Settings › Radarr: its version, its movies, and a scan of a finished download.

Every call takes the address and API key it uses, so a key only ever goes to the address it was saved with."""

from __future__ import annotations

import json
from typing import Any

import requests

from downstream.downloader.core.utils.redact import no_credentials
from downstream.web import _arr_http

RADARR_API = "api/v3"
STATUS_TIMEOUT = 10
# A Radarr busy importing or moving big files answers its reads late, as Sonarr does.
READ_TIMEOUT = 120


class RadarrProtocolError(ValueError):
    """Radarr answered, but not with the Radarr v3 API payload expected."""


class RadarrKeyError(ValueError):
    """The API key holds characters no request header can carry. Its message never repeats the key."""


def _call(method: str, url: str, key: str, path: str, *, timeout: float = READ_TIMEOUT, **kwargs: Any) -> Any:
    try:
        r = _arr_http.request(
            method,
            f"{url.rstrip('/')}/{RADARR_API}/{path}",
            headers={"X-Api-Key": key},
            timeout=timeout,
            allow_redirects=False,  # a redirect to another host would carry the key there
            **kwargs,
        )
    except (requests.exceptions.InvalidHeader, UnicodeEncodeError):
        # Their messages quote the header's value, which is the key itself
        raise RadarrKeyError(
            "The Radarr API key holds characters a request can't carry. "
            "Copy it again from Radarr's Settings › General, then try again."
        ) from None
    if 300 <= r.status_code < 400:
        raise RadarrProtocolError(
            f"Radarr's address redirects (HTTP {r.status_code}): enter the address it ends at in Settings › Radarr"
        )
    r.raise_for_status()
    if method == "PUT" and not r.content:
        return None
    return r.json()


def radarr_status(url: str, key: str) -> str:
    """Radarr's version, from /api/v3/system/status."""
    try:
        body = _call("GET", url, key, "system/status", timeout=STATUS_TIMEOUT)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            raise RadarrProtocolError(
                f"Radarr has no /{RADARR_API} at this address: check its URL base, or update it to Radarr 3 or later"
            ) from e
        raise
    if not isinstance(body, dict):
        raise RadarrProtocolError("Radarr returned an unexpected JSON reply")
    version = body.get("version")
    if not isinstance(version, str) or not version.strip():
        raise RadarrProtocolError("Radarr's status names no version: is this address Radarr?")
    return version


def radarr_movies(
    url: str, key: str, *, monitored: bool | None = None, missing: bool | None = None, tmdb_id: int | None = None
) -> list[dict]:
    """Radarr's movies, from /api/v3/movie (the one of a TMDB id, given tmdb_id). monitored and missing (no file yet)
    filter when given."""
    movies = _call("GET", url, key, "movie", **({"params": {"tmdbId": int(tmdb_id)}} if tmdb_id else {}))
    if not isinstance(movies, list):
        raise RadarrProtocolError("Radarr returned an unexpected movie list")
    return [
        m
        for m in movies
        if isinstance(m, dict)
        and (monitored is None or bool(m.get("monitored")) == monitored)
        and (missing is None or (not m.get("hasFile")) == missing)
    ]


def radarr_movie(url: str, key: str, movie_id: int) -> dict:
    """One of Radarr's movies, from /api/v3/movie/{id}: whether it has its file now (hasFile, movieFile)."""
    movie = _call("GET", url, key, f"movie/{int(movie_id)}")
    if not isinstance(movie, dict):
        raise RadarrProtocolError("Radarr returned an unexpected movie")
    return movie


def monitor_movie(url: str, key: str, movie: dict, monitored: bool) -> dict:
    rows = _call("PUT", url, key, "movie/editor", json={"movieIds": [movie["id"]], "monitored": monitored})
    row = _arr_http.confirmed_monitoring(rows, movie["id"], monitored, lambda: radarr_movie(url, key, movie["id"]))
    if row is None:
        raise RadarrProtocolError("Radarr did not confirm the movie monitoring change")
    return row


def radarr_command(url: str, key: str, command_id: int) -> dict:
    """A command Radarr queued, from /api/v3/command/{id}: its status, and its message when it ended."""
    command = _call("GET", url, key, f"command/{int(command_id)}")
    if not isinstance(command, dict):
        raise RadarrProtocolError("Radarr returned an unexpected command reply")
    return command


def downloaded_movies_scan(url: str, key: str, path: str, *, import_mode: str = "Move") -> dict:
    """Ask Radarr to import the download in `path` (the folder as Radarr sees it): the command it queued."""
    if import_mode not in ("Move", "Copy"):
        raise ValueError("import_mode is Move or Copy")
    command = _call(
        "POST",
        url,
        key,
        "command",
        json={"name": "DownloadedMoviesScan", "path": path, "importMode": import_mode},
    )
    if not isinstance(command, dict):
        raise RadarrProtocolError("Radarr returned an unexpected command reply")
    return command


def manual_import_candidates(url: str, key: str, folder: str) -> list[dict]:
    """Files Radarr sees in `folder` for a manual import, even when the movie already has a file."""
    items = _call("GET", url, key, "manualimport", params={"folder": folder, "filterExistingFiles": "false"})
    if not isinstance(items, list):
        raise RadarrProtocolError("Radarr returned an unexpected manual import list")
    return [item for item in items if isinstance(item, dict)]


def manual_import(url: str, key: str, files: list[dict], *, import_mode: str = "Move") -> dict:
    """Ask Radarr to import specific files, replacing any existing movie file."""
    if import_mode not in ("Move", "Copy"):
        raise ValueError("import_mode is Move or Copy")
    command = _call(
        "POST",
        url,
        key,
        "command",
        json={"name": "ManualImport", "files": files, "importMode": import_mode},
    )
    if not isinstance(command, dict):
        raise RadarrProtocolError("Radarr returned an unexpected command reply")
    return command


def radarr_answered(error: Exception) -> bool:
    """Whether Radarr, or whatever is at its address, answered: an error status or an unreadable reply.
    Not a connection failure, timeout, bad URL, or invalid header before sending."""
    if isinstance(error, requests.RequestException):
        return error.response is not None or isinstance(
            error,
            (
                requests.JSONDecodeError,
                requests.exceptions.ContentDecodingError,
                requests.exceptions.ChunkedEncodingError,
            ),
        )
    return isinstance(error, (RadarrProtocolError, json.JSONDecodeError))


def radarr_failure(error: Exception) -> str:
    """Why a request to Radarr failed, in words to act on, with no credentials in them."""
    if isinstance(error, RadarrKeyError):
        return str(error)
    detail = no_credentials(error)
    if not radarr_answered(error):
        return (
            "Can't reach Radarr. Check its address in Settings › Radarr and that Radarr is running, "
            f"then try again. ({detail})"
        )
    if (
        isinstance(error, requests.HTTPError)
        and error.response is not None
        and error.response.status_code == 401
        and not error.response.headers.get("WWW-Authenticate", "").strip()
    ):
        return "Radarr refused the API key. Copy it again from Radarr's Settings › General, then try again."
    return f"Radarr answered with an error. Check its address and Radarr's log, then try again. ({detail})"
