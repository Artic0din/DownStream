"""Sonarr v5 client, error classification, unified library cache, and in-memory test fake.

Every call takes an explicit ``SonarrTarget`` (address and API key),
disables HTTP redirects so an API key never follows a 3xx response to another host, and never
repeats an invalid API key in error messages.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, TypeVar, runtime_checkable

import requests

from downstream.downloader.core.utils.redact import no_credentials
from downstream.web import _arr_http

T = TypeVar("T")

SONARR_API = "api/v5"  # every call: DownStream needs Sonarr 5
STATUS_TIMEOUT = 10
# A Sonarr busy importing or moving big files answers its reads late: 43 s for the series list during a batch import.
READ_TIMEOUT = 120
WRITE_TIMEOUT = 60
CONNECTION_TIMEOUT = 15
IDS_PER_REQUEST = 200  # every id sits in the URL: a few hundred would make one a web server refuses
SERIES_UI_TTL = 30.0
SERIES_LIBRARY_TTL = 3600.0
SERIES_MISS_RETRY_SECONDS = 60.0

DEFAULT_WEBHOOK_SCHEMA: tuple[dict[str, Any], ...] = (
    {
        "name": "Webhook",
        "implementation": "Webhook",
        "implementationName": "Webhook",
        "configContract": "WebhookSettings",
        "fields": [
            {"name": "url", "value": ""},
            {"name": "method", "value": 1},
            {"name": "headers", "value": []},
        ],
    },
)


class SonarrError(ValueError):
    """Base error raised by the Sonarr client for protocol or API-key header failures."""


class SonarrProtocolError(SonarrError):
    """Sonarr answered, but not with the Sonarr 5 API payload expected."""


class SonarrKeyError(SonarrError):
    """The API key holds characters no request header can carry. Its message never repeats the key."""


SONARR_ERRORS = (requests.RequestException, SonarrError)


@dataclass(frozen=True)
class SonarrTarget:
    """A snapshot of the Sonarr connection."""

    url: str
    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "url", str(self.url or "").strip().rstrip("/"))
        object.__setattr__(self, "api_key", str(self.api_key or ""))

    @property
    def headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key}

    @property
    def connection_key(self) -> tuple[str, str]:
        return (self.url, self.api_key)

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> SonarrTarget:
        return cls(
            url=str(settings.get("sonarr_url") or ""),
            api_key=str(settings.get("sonarr_api_key") or ""),
        )


def sonarr_answered(error: Exception) -> bool:
    """Whether Sonarr, or whatever is at its address, answered: an error status, an unreadable or non-JSON HTTP reply,
    or sonarr_status's missing /api/v5. Not a connection failure, timeout, bad URL, or invalid header before sending."""
    if isinstance(error, requests.RequestException):
        return error.response is not None or isinstance(
            error,
            (
                requests.JSONDecodeError,
                requests.exceptions.ContentDecodingError,
                requests.exceptions.ChunkedEncodingError,
            ),
        )
    return isinstance(error, (SonarrProtocolError, json.JSONDecodeError))


def sonarr_failure(error: Exception) -> str:
    """Distinguish a rejected key or failed request from an unreachable Sonarr."""
    if isinstance(error, SonarrKeyError):
        return str(error)
    detail = no_credentials(error)
    if not sonarr_answered(error):
        return f"Can't reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again. ({detail})"
    if (
        isinstance(error, requests.HTTPError)
        and error.response is not None
        and error.response.status_code == 401
        and not error.response.headers.get("WWW-Authenticate", "").strip()
    ):
        return "Sonarr refused the API key. Copy it again from Sonarr's Settings › General, then try again."
    return f"Sonarr answered with an error. Check its address and Sonarr's log, then try again. ({detail})"


def _request_raw(
    method: str,
    target: SonarrTarget,
    path: str,
    *,
    timeout: float = READ_TIMEOUT,
    params: Mapping[str, Any] | None = None,
    json_body: Any = None,
    on_response: Callable[[str, str, Mapping[str, Any] | None, requests.Response], None] | None = None,
) -> requests.Response:
    try:
        response = _arr_http.request(
            method,
            f"{target.url}/{SONARR_API}/{path}",
            headers=target.headers,
            params=params,
            json=json_body,
            timeout=timeout,
            allow_redirects=False,  # a redirect to another host would carry the key there
        )
    except (requests.exceptions.InvalidHeader, UnicodeEncodeError):
        # Their messages quote the header's value, which is the key itself
        raise SonarrKeyError(
            "The Sonarr API key holds characters a request can't carry. "
            "Copy it again from Sonarr's Settings › General, then try again."
        ) from None
    if on_response is not None:
        on_response(method, path, params, response)
    if 300 <= response.status_code < 400:
        raise SonarrProtocolError(
            f"Sonarr's address redirects (HTTP {response.status_code}): enter the address it ends at in Settings › Sonarr"
        )
    return response


def _call(
    method: str,
    target: SonarrTarget,
    path: str,
    *,
    timeout: float = READ_TIMEOUT,
    params: Mapping[str, Any] | None = None,
    json_body: Any = None,
    expect_json: bool = True,
    on_response: Callable[[str, str, Mapping[str, Any] | None, requests.Response], None] | None = None,
) -> Any:
    response = _request_raw(
        method,
        target,
        path,
        timeout=timeout,
        params=params,
        json_body=json_body,
        on_response=on_response,
    )
    response.raise_for_status()
    if not expect_json:
        return None
    if not response.content and method.upper() in ("POST", "PUT", "DELETE"):
        return {}
    return response.json()


def sonarr_status(url: str, key: str) -> str:
    """Sonarr's version, from /api/v5/system/status."""
    target = SonarrTarget(url=url, api_key=key)
    response = _request_raw("GET", target, "system/status", timeout=STATUS_TIMEOUT)
    if response.status_code == 404:
        raise SonarrProtocolError("Sonarr has no /api/v5 at this address: check its URL base, or update it to Sonarr 5")
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise SonarrProtocolError("Sonarr returned an unexpected JSON reply")
    return str(body.get("version", "?"))


@dataclass
class _SeriesCacheEntry:
    connection: tuple[str, str]
    fetched_at: float
    raw: list[dict[str, Any]]
    by_tvdb: dict[int, dict[str, Any]]
    ui_expired: bool = False


class SonarrSeriesCache:
    """Single generation-stamped Sonarr series cache shared by UI and sync callers.

    Protected by one ``RLock`` with a monotonic generation counter so an in-flight fetch started
    before an invalidation or connection change can never repopulate the cache with stale data.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._lock = threading.RLock()
        self._generation = 0
        self._entry: _SeriesCacheEntry | None = None
        self._clock = clock or time.monotonic

    def _now(self) -> float:
        return self._clock()

    def invalidate(self) -> None:
        with self._lock:
            self._generation += 1
            self._entry = None

    def expire_ui(self) -> None:
        """Force a UI refresh while preserving connection-matched order lookups."""
        with self._lock:
            self._generation += 1
            if self._entry is not None:
                self._entry.ui_expired = True

    def reconfigure(self, apply_fn: Callable[[], T], *, connection_changed: bool) -> T:
        """Apply settings and invalidate in-flight fetches under the same lock."""
        with self._lock:
            result = apply_fn()
            if connection_changed:
                self.invalidate()
            else:
                self.expire_ui()
            return result

    def update_series(
        self,
        target: SonarrTarget,
        series_data: Mapping[str, Any],
        *,
        expire_ui: bool = True,
    ) -> None:
        """Update a single series entry in place if present in cache for ``target``."""
        updated = dict(series_data)
        tvdb_id = updated.get("tvdbId")
        series_id = updated.get("id")
        with self._lock:
            if expire_ui:
                self._generation += 1
            entry = self._entry
            if entry is None or entry.connection != target.connection_key:
                return
            if expire_ui:
                entry.ui_expired = True
            if tvdb_id is not None and tvdb_id in entry.by_tvdb:
                entry.by_tvdb[tvdb_id] = updated
            if series_id is not None:
                for idx, existing in enumerate(entry.raw):
                    if existing.get("id") == series_id:
                        entry.raw[idx] = updated
                        break

    def series_list(
        self,
        target: SonarrTarget,
        fetch: Callable[[SonarrTarget], list[dict[str, Any]]],
        *,
        max_age: float = SERIES_UI_TTL,
    ) -> list[dict[str, Any]]:
        """Return cached raw series list when fresh for ``target``; otherwise fetch and store."""
        now = self._now()
        with self._lock:
            generation = self._generation
            entry = self._entry
            if (
                entry is not None
                and not entry.ui_expired
                and entry.connection == target.connection_key
                and max_age > 0
                and now - entry.fetched_at < max_age
            ):
                return list(entry.raw)
        raw = list(fetch(target))
        by_tvdb = {s["tvdbId"]: s for s in raw if s.get("tvdbId")}
        done_at = self._now()
        with self._lock:
            if generation == self._generation:
                self._entry = _SeriesCacheEntry(
                    connection=target.connection_key,
                    fetched_at=done_at,
                    raw=raw,
                    by_tvdb=by_tvdb,
                    ui_expired=False,
                )
        return list(raw)

    def series_by_tvdb(
        self,
        target: SonarrTarget,
        fetch: Callable[[SonarrTarget], list[dict[str, Any]]],
        *,
        wanted: Collection[int] = (),
        max_age: float = SERIES_LIBRARY_TTL,
        miss_retry: float = SERIES_MISS_RETRY_SECONDS,
        target_resolver: Callable[[], SonarrTarget] | None = None,
    ) -> dict[int, dict[str, Any]]:
        """Return cached ``{tvdbId: series}`` mapping, re-fetching if stale, missing wanted IDs, or retargeted."""
        wanted_set = set(wanted)
        while True:
            with self._lock:
                generation = self._generation
                active = target_resolver() if target_resolver is not None else target
                entry = self._entry
                if entry is not None and entry.connection == active.connection_key:
                    age = self._now() - entry.fetched_at
                    if age <= max_age and (age <= miss_retry or wanted_set <= set(entry.by_tvdb)):
                        return dict(entry.by_tvdb)
            raw = list(fetch(active))
            by_tvdb = {s["tvdbId"]: s for s in raw if s.get("tvdbId")}
            done_at = self._now()
            with self._lock:
                if target_resolver is not None and target_resolver().connection_key != active.connection_key:
                    # The connection changed while asking: return the new Sonarr's IDs, never the old one's.
                    continue
                if generation == self._generation:
                    self._entry = _SeriesCacheEntry(
                        connection=active.connection_key,
                        fetched_at=done_at,
                        raw=raw,
                        by_tvdb=by_tvdb,
                        ui_expired=False,
                    )
            return dict(by_tvdb)

    def known_order(self, tvdb_id: int, target: SonarrTarget) -> str:
        """Return the cached episode order only for the current connection."""
        with self._lock:
            entry = self._entry
            if entry is not None and entry.connection == target.connection_key:
                serie = entry.by_tvdb.get(tvdb_id)
                if serie is not None:
                    return str(serie.get("seasonType") or "official")
        return "official"


@runtime_checkable
class SonarrClient(Protocol):
    """Deep client interface for all Sonarr v5 operations scoped to explicit ``SonarrTarget`` instances."""

    def status(self, target: SonarrTarget) -> str: ...

    def series_list(
        self,
        target: SonarrTarget,
        *,
        max_age: float = SERIES_UI_TTL,
    ) -> list[dict[str, Any]]: ...

    def series_by_tvdb(
        self,
        target: SonarrTarget,
        wanted: Collection[int] = (),
        *,
        max_age: float = SERIES_LIBRARY_TTL,
        miss_retry: float = SERIES_MISS_RETRY_SECONDS,
        target_resolver: Callable[[], SonarrTarget] | None = None,
    ) -> dict[int, dict[str, Any]]: ...

    def series(self, target: SonarrTarget, series_id: int) -> dict[str, Any]: ...

    def series_lookup(self, target: SonarrTarget, *, tvdb_id: int) -> list[dict[str, Any]]: ...

    def update_series(
        self,
        target: SonarrTarget,
        series_id: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def episodes(
        self,
        target: SonarrTarget,
        *,
        series_id: int | str | None = None,
        episode_ids: Sequence[int] | None = None,
        include_subresources: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]: ...

    def episode(self, target: SonarrTarget, episode_id: int) -> dict[str, Any]: ...

    def monitor_series(self, target: SonarrTarget, series_id: int, monitored: bool) -> dict[str, Any]: ...

    def monitor_episode(self, target: SonarrTarget, episode_id: int, monitored: bool) -> dict[str, Any]: ...

    def episode_files(self, target: SonarrTarget, series_id: int) -> list[dict[str, Any]]: ...

    def episode_file(self, target: SonarrTarget, file_id: int) -> dict[str, Any]: ...

    def calendar(
        self,
        target: SonarrTarget,
        start: str | datetime,
        end: str | datetime,
        *,
        include_unmonitored: bool | None = None,
        include_subresources: str = "series",
        timeout: float = READ_TIMEOUT,
    ) -> list[dict[str, Any]]: ...

    def root_folders(self, target: SonarrTarget) -> list[dict[str, Any]]: ...

    def quality_profile(self, target: SonarrTarget, profile_id: int) -> dict[str, Any]: ...

    def languages(self, target: SonarrTarget) -> list[dict[str, Any]]: ...

    def filesystem(self, target: SonarrTarget, path: str) -> dict[str, Any]: ...

    def manual_import_candidates(self, target: SonarrTarget, folder: str) -> list[dict[str, Any]]: ...

    def manual_import(
        self,
        target: SonarrTarget,
        files: Sequence[Mapping[str, Any]],
        *,
        import_mode: str = "move",
        timeout: float = READ_TIMEOUT,
    ) -> dict[str, Any]: ...

    def command(self, target: SonarrTarget, command_id: int) -> dict[str, Any]: ...

    def connections(self, target: SonarrTarget) -> list[dict[str, Any]]: ...

    def connection_schema(self, target: SonarrTarget) -> list[dict[str, Any]]: ...

    def create_connection(self, target: SonarrTarget, payload: Mapping[str, Any]) -> dict[str, Any]: ...

    def update_connection(
        self,
        target: SonarrTarget,
        connection_id: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def delete_connection(self, target: SonarrTarget, connection_id: int) -> None: ...

    def get(
        self,
        target: SonarrTarget,
        path: str,
        *,
        timeout: float = READ_TIMEOUT,
        **params: Any,
    ) -> Any: ...

    def known_order(self, tvdb_id: int, target: SonarrTarget) -> str: ...

    def invalidate_series_cache(self) -> None: ...

    def expire_series_ui_cache(self) -> None: ...

    def update_cached_series(
        self,
        target: SonarrTarget,
        series_data: Mapping[str, Any],
        *,
        expire_ui: bool = True,
    ) -> None: ...

    def reconfigure(
        self,
        apply_fn: Callable[[], T],
        *,
        connection_changed: bool,
    ) -> T: ...


class HttpSonarrClient:
    """Production HTTP Sonarr v5 client with redirect/API-key protection and unified series cache."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        on_response: Callable[[str, str, Mapping[str, Any] | None, requests.Response], None] | None = None,
    ) -> None:
        self._cache = SonarrSeriesCache(clock=clock)
        self._on_response = on_response

    def status(self, target: SonarrTarget) -> str:
        response = _request_raw(
            "GET",
            target,
            "system/status",
            timeout=STATUS_TIMEOUT,
            on_response=self._on_response,
        )
        if response.status_code == 404:
            raise SonarrProtocolError(
                "Sonarr has no /api/v5 at this address: check its URL base, or update it to Sonarr 5"
            )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise SonarrProtocolError("Sonarr returned an unexpected JSON reply")
        return str(body.get("version", "?"))

    def _fetch_all_series(self, target: SonarrTarget) -> list[dict[str, Any]]:
        data = _call("GET", target, "series", timeout=READ_TIMEOUT, on_response=self._on_response)
        if not isinstance(data, list):
            raise SonarrProtocolError("Sonarr returned an unexpected series list")
        return [item for item in data if isinstance(item, dict)]

    def series_list(
        self,
        target: SonarrTarget,
        *,
        max_age: float = SERIES_UI_TTL,
    ) -> list[dict[str, Any]]:
        return self._cache.series_list(target, self._fetch_all_series, max_age=max_age)

    def series_by_tvdb(
        self,
        target: SonarrTarget,
        wanted: Collection[int] = (),
        *,
        max_age: float = SERIES_LIBRARY_TTL,
        miss_retry: float = SERIES_MISS_RETRY_SECONDS,
        target_resolver: Callable[[], SonarrTarget] | None = None,
    ) -> dict[int, dict[str, Any]]:
        return self._cache.series_by_tvdb(
            target,
            self._fetch_all_series,
            wanted=wanted,
            max_age=max_age,
            miss_retry=miss_retry,
            target_resolver=target_resolver,
        )

    def series(self, target: SonarrTarget, series_id: int) -> dict[str, Any]:
        return _call("GET", target, f"series/{int(series_id)}", on_response=self._on_response)

    def series_lookup(self, target: SonarrTarget, *, tvdb_id: int) -> list[dict[str, Any]]:
        return _call("GET", target, "series", params={"tvdbId": int(tvdb_id)}, on_response=self._on_response)

    def update_series(
        self,
        target: SonarrTarget,
        series_id: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return _call(
            "PUT",
            target,
            f"series/{int(series_id)}",
            json_body=dict(payload),
            timeout=WRITE_TIMEOUT,
            on_response=self._on_response,
        )

    def episodes(
        self,
        target: SonarrTarget,
        *,
        series_id: int | str | None = None,
        episode_ids: Sequence[int] | None = None,
        include_subresources: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        base_params: dict[str, Any] = {}
        if series_id is not None:
            base_params["seriesId"] = series_id
        if include_subresources is not None:
            base_params["includeSubresources"] = include_subresources
        if episode_ids is not None:
            ids = list(episode_ids)
            if not ids:
                return []
            if len(ids) > IDS_PER_REQUEST:
                out: list[dict[str, Any]] = []
                for start in range(0, len(ids), IDS_PER_REQUEST):
                    chunk = ids[start : start + IDS_PER_REQUEST]
                    out.extend(
                        _call(
                            "GET",
                            target,
                            "episode",
                            params={**base_params, "episodeIds": chunk},
                            on_response=self._on_response,
                        )
                    )
                return out
            base_params["episodeIds"] = ids
        return _call("GET", target, "episode", params=base_params, on_response=self._on_response)

    def episode(self, target: SonarrTarget, episode_id: int) -> dict[str, Any]:
        return _call("GET", target, f"episode/{int(episode_id)}", on_response=self._on_response)

    def monitor_series(self, target: SonarrTarget, series_id: int, monitored: bool) -> dict[str, Any]:
        rows = _call(
            "PUT",
            target,
            "series/editor",
            json_body={"seriesIds": [series_id], "monitored": monitored},
            timeout=WRITE_TIMEOUT,
            on_response=self._on_response,
        )
        return rows[0] if isinstance(rows, list) and len(rows) == 1 else {}

    def monitor_episode(self, target: SonarrTarget, episode_id: int, monitored: bool) -> dict[str, Any]:
        rows = _call(
            "PUT",
            target,
            "episode/monitor",
            json_body={"episodeIds": [episode_id], "monitored": monitored},
            timeout=WRITE_TIMEOUT,
            on_response=self._on_response,
        )
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        if not isinstance(row, dict) or row.get("id") != episode_id or row.get("monitored") is not monitored:
            # A successful PUT can have no representation. Verify once without replaying the write.
            row = self.episode(target, episode_id)
            if not isinstance(row, dict) or row.get("id") != episode_id or row.get("monitored") is not monitored:
                raise SonarrProtocolError("Sonarr did not confirm the episode monitoring change")
        return row

    def episode_files(self, target: SonarrTarget, series_id: int) -> list[dict[str, Any]]:
        return _call("GET", target, "episodefile", params={"seriesId": int(series_id)}, on_response=self._on_response)

    def episode_file(self, target: SonarrTarget, file_id: int) -> dict[str, Any]:
        return _call("GET", target, f"episodefile/{int(file_id)}", on_response=self._on_response)

    def calendar(
        self,
        target: SonarrTarget,
        start: str | datetime,
        end: str | datetime,
        *,
        include_unmonitored: bool | None = None,
        include_subresources: str = "series",
        timeout: float = READ_TIMEOUT,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "start": start.isoformat() if isinstance(start, datetime) else start,
            "end": end.isoformat() if isinstance(end, datetime) else end,
            "includeSubresources": include_subresources,
        }
        if include_unmonitored is not None:
            params["includeUnmonitored"] = "true" if include_unmonitored else "false"
        return _call("GET", target, "calendar", params=params, timeout=timeout, on_response=self._on_response)

    def root_folders(self, target: SonarrTarget) -> list[dict[str, Any]]:
        return _call("GET", target, "rootfolder", on_response=self._on_response)

    def quality_profile(self, target: SonarrTarget, profile_id: int) -> dict[str, Any]:
        return _call("GET", target, f"qualityprofile/{int(profile_id)}", on_response=self._on_response)

    def languages(self, target: SonarrTarget) -> list[dict[str, Any]]:
        return _call("GET", target, "language", on_response=self._on_response)

    def filesystem(self, target: SonarrTarget, path: str) -> dict[str, Any]:
        return _call(
            "GET",
            target,
            "filesystem",
            params={
                "path": path,
                "includeFiles": "false",
                "allowFoldersWithoutTrailingSlashes": "true",
            },
            on_response=self._on_response,
        )

    def manual_import_candidates(self, target: SonarrTarget, folder: str) -> list[dict[str, Any]]:
        return _call(
            "GET",
            target,
            "manualimport",
            params={"folder": folder, "filterExistingFiles": "false"},
            on_response=self._on_response,
        )

    def manual_import(
        self,
        target: SonarrTarget,
        files: Sequence[Mapping[str, Any]],
        *,
        import_mode: str = "move",
        timeout: float = READ_TIMEOUT,
    ) -> dict[str, Any]:
        return _call(
            "POST",
            target,
            "command",
            json_body={
                "name": "ManualImport",
                "files": [dict(item) for item in files],
                "importMode": import_mode,
            },
            timeout=timeout,
            on_response=self._on_response,
        )

    def command(self, target: SonarrTarget, command_id: int) -> dict[str, Any]:
        return _call("GET", target, f"command/{int(command_id)}", on_response=self._on_response)

    def connections(self, target: SonarrTarget) -> list[dict[str, Any]]:
        return _call("GET", target, "connection", timeout=CONNECTION_TIMEOUT, on_response=self._on_response)

    def connection_schema(self, target: SonarrTarget) -> list[dict[str, Any]]:
        return _call("GET", target, "connection/schema", timeout=CONNECTION_TIMEOUT, on_response=self._on_response)

    def create_connection(self, target: SonarrTarget, payload: Mapping[str, Any]) -> dict[str, Any]:
        return _call(
            "POST",
            target,
            "connection",
            json_body=dict(payload),
            timeout=CONNECTION_TIMEOUT,
            on_response=self._on_response,
        )

    def update_connection(
        self,
        target: SonarrTarget,
        connection_id: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return _call(
            "PUT",
            target,
            f"connection/{int(connection_id)}",
            json_body=dict(payload),
            timeout=CONNECTION_TIMEOUT,
            on_response=self._on_response,
        )

    def delete_connection(self, target: SonarrTarget, connection_id: int) -> None:
        _call(
            "DELETE",
            target,
            f"connection/{int(connection_id)}",
            timeout=CONNECTION_TIMEOUT,
            expect_json=False,
            on_response=self._on_response,
        )

    def get(
        self,
        target: SonarrTarget,
        path: str,
        *,
        timeout: float = READ_TIMEOUT,
        **params: Any,
    ) -> Any:
        return _call("GET", target, path, params=params or None, timeout=timeout, on_response=self._on_response)

    def known_order(self, tvdb_id: int, target: SonarrTarget) -> str:
        return self._cache.known_order(tvdb_id, target)

    def invalidate_series_cache(self) -> None:
        self._cache.invalidate()

    def expire_series_ui_cache(self) -> None:
        self._cache.expire_ui()

    def update_cached_series(
        self,
        target: SonarrTarget,
        series_data: Mapping[str, Any],
        *,
        expire_ui: bool = True,
    ) -> None:
        self._cache.update_series(target, series_data, expire_ui=expire_ui)

    def reconfigure(
        self,
        apply_fn: Callable[[], T],
        *,
        connection_changed: bool,
    ) -> T:
        return self._cache.reconfigure(
            apply_fn,
            connection_changed=connection_changed,
        )


def _records(raw: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    return [copy.deepcopy(dict(item)) for item in raw or ()]


def _records_by_id(raw: Sequence[Mapping[str, Any]] | Mapping[Any, Any] | None) -> dict[int, dict[str, Any]]:
    if isinstance(raw, Mapping):
        return {int(k): copy.deepcopy(dict(v)) for k, v in raw.items()}
    return {int(item["id"]): item for item in _records(raw)}


class FakeSonarr:
    """In-memory Sonarr client using the real series cache, with injectable errors and handlers."""

    def __init__(
        self,
        *,
        version: str = "5.0.0",
        series: Sequence[Mapping[str, Any]] | None = None,
        episodes: Sequence[Mapping[str, Any]] | None = None,
        episode_files: Sequence[Mapping[str, Any]] | Mapping[Any, Any] | None = None,
        calendar: Sequence[Mapping[str, Any]] | None = None,
        root_folders: Sequence[Mapping[str, Any]] | None = None,
        quality_profiles: Mapping[Any, Any] | None = None,
        languages: Sequence[Mapping[str, Any]] | None = None,
        filesystem: Mapping[str, Mapping[str, Any]] | None = None,
        manual_import_candidates: Mapping[str, Sequence[Mapping[str, Any]]]
        | Callable[[SonarrTarget, str], list[dict[str, Any]]]
        | None = None,
        connections: Sequence[Mapping[str, Any]] | None = None,
        connection_schema: Sequence[Mapping[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
        auto_complete_imports: bool = True,
    ) -> None:
        self._cache = SonarrSeriesCache(clock=clock)
        self._version = version
        self._series = _records(series)
        self._episodes = _records(episodes)
        self._episode_files = _records_by_id(episode_files)
        self._calendar = _records(calendar) if calendar is not None else None
        self._root_folders = _records(root_folders)
        self._quality_profiles = _records_by_id(quality_profiles)
        self._languages = _records(languages)
        self._filesystem: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (filesystem or {}).items()
        }
        self._manual_import_candidates = manual_import_candidates
        self._connections = _records(connections)
        self._connection_schema: list[dict[str, Any]] = [
            copy.deepcopy(dict(item)) for item in (connection_schema or DEFAULT_WEBHOOK_SCHEMA)
        ]
        self._commands: dict[int, dict[str, Any]] = {}
        self._next_command_id = 1
        self._next_file_id = 9000
        self._next_connection_id = 1
        self._auto_complete_imports = auto_complete_imports
        self._errors: dict[str, Exception] = {}
        self._handlers: dict[str, Callable[..., Any]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.imports: list[tuple[list[dict[str, Any]], str]] = []

    def add_series(self, serie: Mapping[str, Any]) -> None:
        self._series.append(copy.deepcopy(dict(serie)))

    def add_episode(self, ep: Mapping[str, Any]) -> None:
        self._episodes.append(copy.deepcopy(dict(ep)))

    def add_episode_file(self, ep_file: Mapping[str, Any]) -> None:
        item = copy.deepcopy(dict(ep_file))
        self._episode_files[int(item["id"])] = item

    def set_status(self, version: str) -> None:
        self._version = version

    def set_error(self, operation: str, error: Exception | None) -> None:
        if error is None:
            self._errors.pop(operation, None)
        else:
            self._errors[operation] = error

    def on_call(self, operation: str, handler: Callable[..., Any] | None) -> None:
        if handler is None:
            self._handlers.pop(operation, None)
        else:
            self._handlers[operation] = handler

    def _record_and_check(self, operation: str, target: SonarrTarget, **details: Any) -> Any:
        self.calls.append((operation, target.url, details))
        err = self._errors.get(operation)
        if err is not None:
            raise err
        return self._handlers.get(operation)

    def _attach_subresources(
        self,
        ep: dict[str, Any],
        include_subresources: str | Sequence[str] | None,
    ) -> dict[str, Any]:
        result = copy.deepcopy(ep)
        if not include_subresources:
            return result
        subs = (include_subresources,) if isinstance(include_subresources, str) else tuple(include_subresources)
        if "series" in subs and "series" not in result:
            sid = result.get("seriesId")
            serie = next((s for s in self._series if s.get("id") == sid), None)
            if serie is not None:
                result["series"] = copy.deepcopy(serie)
        if "episodeFile" in subs and "episodeFile" not in result:
            fid = result.get("episodeFileId")
            if fid and (ef := self._episode_files.get(int(fid))) is not None:
                result["episodeFile"] = copy.deepcopy(ef)
        return result

    def status(self, target: SonarrTarget) -> str:
        handler = self._record_and_check("status", target, url=target.url)
        if handler is not None:
            return str(handler(target))
        return self._version

    def _fetch_all_series(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("series_list", target, url=target.url)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._series]

    def series_list(
        self,
        target: SonarrTarget,
        *,
        max_age: float = SERIES_UI_TTL,
    ) -> list[dict[str, Any]]:
        return self._cache.series_list(target, self._fetch_all_series, max_age=max_age)

    def series_by_tvdb(
        self,
        target: SonarrTarget,
        wanted: Collection[int] = (),
        *,
        max_age: float = SERIES_LIBRARY_TTL,
        miss_retry: float = SERIES_MISS_RETRY_SECONDS,
        target_resolver: Callable[[], SonarrTarget] | None = None,
    ) -> dict[int, dict[str, Any]]:
        return self._cache.series_by_tvdb(
            target,
            self._fetch_all_series,
            wanted=wanted,
            max_age=max_age,
            miss_retry=miss_retry,
            target_resolver=target_resolver,
        )

    def series(self, target: SonarrTarget, series_id: int) -> dict[str, Any]:
        handler = self._record_and_check("series", target, series_id=series_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, series_id)))
        for item in self._series:
            if item.get("id") == int(series_id):
                return copy.deepcopy(item)
        return {}

    def series_lookup(self, target: SonarrTarget, *, tvdb_id: int) -> list[dict[str, Any]]:
        handler = self._record_and_check("series_lookup", target, tvdb_id=tvdb_id)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target, tvdb_id=tvdb_id)]
        return [copy.deepcopy(item) for item in self._series if item.get("tvdbId") == int(tvdb_id)]

    def update_series(
        self,
        target: SonarrTarget,
        series_id: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        handler = self._record_and_check("update_series", target, series_id=series_id, payload=dict(payload))
        if handler is not None:
            return copy.deepcopy(dict(handler(target, series_id, payload)))
        updated = copy.deepcopy(dict(payload))
        bucket = self._series
        for idx, item in enumerate(bucket):
            if item.get("id") == int(series_id):
                bucket[idx] = updated
                return copy.deepcopy(updated)
        bucket.append(updated)
        return copy.deepcopy(updated)

    def episodes(
        self,
        target: SonarrTarget,
        *,
        series_id: int | str | None = None,
        episode_ids: Sequence[int] | None = None,
        include_subresources: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        handler = self._record_and_check(
            "episodes",
            target,
            series_id=series_id,
            episode_ids=list(episode_ids) if episode_ids is not None else None,
            include_subresources=include_subresources,
        )
        if handler is not None:
            return [
                copy.deepcopy(dict(item))
                for item in handler(
                    target,
                    series_id=series_id,
                    episode_ids=episode_ids,
                    include_subresources=include_subresources,
                )
            ]
        items = self._episodes
        if series_id is not None:
            items = [e for e in items if str(e.get("seriesId")) == str(series_id)]
        if episode_ids is not None:
            wanted = set(episode_ids)
            items = [e for e in items if e.get("id") in wanted]
        return [self._attach_subresources(e, include_subresources) for e in items]

    def episode(self, target: SonarrTarget, episode_id: int) -> dict[str, Any]:
        handler = self._record_and_check("episode", target, episode_id=episode_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, episode_id)))
        for item in self._episodes:
            if item.get("id") == int(episode_id):
                return copy.deepcopy(item)
        return {}

    def monitor_series(self, target: SonarrTarget, series_id: int, monitored: bool) -> dict[str, Any]:
        self._record_and_check("monitor_series", target, series_id=series_id, monitored=monitored)
        for row in self._series:
            if row["id"] == series_id:
                row["monitored"] = monitored
                return copy.deepcopy(row)
        return {}

    def monitor_episode(self, target: SonarrTarget, episode_id: int, monitored: bool) -> dict[str, Any]:
        self._record_and_check("monitor_episode", target, episode_id=episode_id, monitored=monitored)
        for row in self._episodes:
            if row["id"] == episode_id:
                row["monitored"] = monitored
                return copy.deepcopy(row)
        return {}

    def episode_files(self, target: SonarrTarget, series_id: int) -> list[dict[str, Any]]:
        handler = self._record_and_check("episode_files", target, series_id=series_id)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target, series_id)]
        return [
            copy.deepcopy(ef)
            for ef in self._episode_files.values()
            if ef.get("seriesId") is None or ef.get("seriesId") == int(series_id)
        ]

    def episode_file(self, target: SonarrTarget, file_id: int) -> dict[str, Any]:
        handler = self._record_and_check("episode_file", target, file_id=file_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, file_id)))
        ef = self._episode_files.get(int(file_id))
        return copy.deepcopy(ef) if ef is not None else {}

    def calendar(
        self,
        target: SonarrTarget,
        start: str | datetime,
        end: str | datetime,
        *,
        include_unmonitored: bool | None = None,
        include_subresources: str = "series",
        timeout: float = READ_TIMEOUT,
    ) -> list[dict[str, Any]]:
        start_s = start.isoformat() if isinstance(start, datetime) else start
        end_s = end.isoformat() if isinstance(end, datetime) else end
        handler = self._record_and_check(
            "calendar",
            target,
            start=start_s,
            end=end_s,
            include_unmonitored=include_unmonitored,
            include_subresources=include_subresources,
            timeout=timeout,
        )
        if handler is not None:
            return [
                copy.deepcopy(dict(item))
                for item in handler(
                    target,
                    start_s,
                    end_s,
                    include_unmonitored=include_unmonitored,
                    include_subresources=include_subresources,
                    timeout=timeout,
                )
            ]
        source = self._calendar if self._calendar is not None else self._episodes
        out = []
        for ep in source:
            if include_unmonitored is False and not ep.get("monitored", True):
                continue
            out.append(self._attach_subresources(ep, include_subresources))
        return out

    def root_folders(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("root_folders", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._root_folders]

    def quality_profile(self, target: SonarrTarget, profile_id: int) -> dict[str, Any]:
        handler = self._record_and_check("quality_profile", target, profile_id=profile_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, profile_id)))
        profile = self._quality_profiles.get(int(profile_id))
        return copy.deepcopy(profile) if profile is not None else {"id": int(profile_id), "items": []}

    def languages(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("languages", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._languages]

    def filesystem(self, target: SonarrTarget, path: str) -> dict[str, Any]:
        handler = self._record_and_check("filesystem", target, path=path)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, path)))
        return copy.deepcopy(self._filesystem.get(path, {"directories": [], "parent": None}))

    def manual_import_candidates(self, target: SonarrTarget, folder: str) -> list[dict[str, Any]]:
        handler = self._record_and_check("manual_import_candidates", target, folder=folder)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target, folder)]
        if callable(self._manual_import_candidates):
            return [copy.deepcopy(dict(item)) for item in self._manual_import_candidates(target, folder)]
        if isinstance(self._manual_import_candidates, Mapping):
            return [copy.deepcopy(dict(item)) for item in self._manual_import_candidates.get(folder, ())]
        return []

    def manual_import(
        self,
        target: SonarrTarget,
        files: Sequence[Mapping[str, Any]],
        *,
        import_mode: str = "move",
        timeout: float = READ_TIMEOUT,
    ) -> dict[str, Any]:
        file_list = [copy.deepcopy(dict(item)) for item in files]
        handler = self._record_and_check(
            "manual_import",
            target,
            files=file_list,
            import_mode=import_mode,
            timeout=timeout,
        )
        self.imports.append((file_list, import_mode))
        if handler is not None:
            return copy.deepcopy(dict(handler(target, file_list, import_mode=import_mode, timeout=timeout)))
        cmd_id = self._next_command_id
        self._next_command_id += 1
        cmd = {"id": cmd_id, "name": "ManualImport", "status": "completed"}
        self._commands[cmd_id] = cmd
        if self._auto_complete_imports:
            for item in file_list:
                file_id = self._next_file_id
                self._next_file_id += 1
                self._episode_files[file_id] = {
                    "id": file_id,
                    "seriesId": item.get("seriesId"),
                    "path": item.get("path", ""),
                    "quality": item.get("quality", {}),
                }
                wanted_ids = set(item.get("episodeIds") or ())
                for ep in self._episodes:
                    if ep.get("id") in wanted_ids:
                        ep["hasFile"] = True
                        ep["episodeFileId"] = file_id
        return copy.deepcopy(cmd)

    def command(self, target: SonarrTarget, command_id: int) -> dict[str, Any]:
        handler = self._record_and_check("command", target, command_id=command_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, command_id)))
        cmd = self._commands.get(int(command_id))
        return copy.deepcopy(cmd) if cmd is not None else {"id": int(command_id), "status": "completed"}

    def connections(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("connections", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._connections]

    def connection_schema(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("connection_schema", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return copy.deepcopy(self._connection_schema)

    def create_connection(self, target: SonarrTarget, payload: Mapping[str, Any]) -> dict[str, Any]:
        handler = self._record_and_check("create_connection", target, payload=dict(payload))
        if handler is not None:
            return copy.deepcopy(dict(handler(target, payload)))
        item = copy.deepcopy(dict(payload))
        item.setdefault("id", self._next_connection_id)
        self._next_connection_id = max(self._next_connection_id + 1, int(item["id"]) + 1)
        self._connections.append(item)
        return copy.deepcopy(item)

    def update_connection(
        self,
        target: SonarrTarget,
        connection_id: int,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        handler = self._record_and_check(
            "update_connection",
            target,
            connection_id=connection_id,
            payload=dict(payload),
        )
        if handler is not None:
            return copy.deepcopy(dict(handler(target, connection_id, payload)))
        item = copy.deepcopy(dict(payload))
        item["id"] = int(connection_id)
        bucket = self._connections
        for idx, existing in enumerate(bucket):
            if existing.get("id") == int(connection_id):
                bucket[idx] = item
                return copy.deepcopy(item)
        bucket.append(item)
        return copy.deepcopy(item)

    def delete_connection(self, target: SonarrTarget, connection_id: int) -> None:
        handler = self._record_and_check("delete_connection", target, connection_id=connection_id)
        if handler is not None:
            handler(target, connection_id)
            return
        bucket = self._connections
        self._connections = [item for item in bucket if item.get("id") != int(connection_id)]

    def get(
        self,
        target: SonarrTarget,
        path: str,
        *,
        timeout: float = READ_TIMEOUT,
        **params: Any,
    ) -> Any:
        handler = self._record_and_check("get", target, path=path, timeout=timeout, params=params)
        if handler is not None:
            return handler(target, path, timeout=timeout, **params)
        if path == "system/status":
            return {"version": self.status(target)}
        if path == "series":
            if "tvdbId" in params:
                return self.series_lookup(target, tvdb_id=int(params["tvdbId"]))
            return self._fetch_all_series(target)
        if path.startswith("series/"):
            return self.series(target, int(path.split("/", 1)[1]))
        if path == "episode":
            return self.episodes(
                target,
                series_id=params.get("seriesId"),
                episode_ids=params.get("episodeIds"),
                include_subresources=params.get("includeSubresources"),
            )
        if path.startswith("episode/"):
            return self.episode(target, int(path.split("/", 1)[1]))
        if path == "episodefile":
            return self.episode_files(target, int(params["seriesId"]))
        if path.startswith("episodefile/"):
            return self.episode_file(target, int(path.split("/", 1)[1]))
        if path == "calendar":
            unmon = params.get("includeUnmonitored")
            return self.calendar(
                target,
                params.get("start", ""),
                params.get("end", ""),
                include_unmonitored=(None if unmon is None else str(unmon).lower() == "true"),
                include_subresources=params.get("includeSubresources", "series"),
                timeout=timeout,
            )
        if path == "rootfolder":
            return self.root_folders(target)
        if path.startswith("qualityprofile/"):
            return self.quality_profile(target, int(path.split("/", 1)[1]))
        if path == "language":
            return self.languages(target)
        if path == "manualimport":
            return self.manual_import_candidates(target, str(params.get("folder") or ""))
        if path.startswith("command/"):
            return self.command(target, int(path.split("/", 1)[1]))
        if path == "connection":
            return self.connections(target)
        if path == "connection/schema":
            return self.connection_schema(target)
        raise SonarrProtocolError(f"FakeSonarr does not handle GET {path}")

    def known_order(self, tvdb_id: int, target: SonarrTarget) -> str:
        return self._cache.known_order(tvdb_id, target)

    def invalidate_series_cache(self) -> None:
        self._cache.invalidate()

    def expire_series_ui_cache(self) -> None:
        self._cache.expire_ui()

    def update_cached_series(
        self,
        target: SonarrTarget,
        series_data: Mapping[str, Any],
        *,
        expire_ui: bool = True,
    ) -> None:
        self._cache.update_series(target, series_data, expire_ui=expire_ui)

    def reconfigure(
        self,
        apply_fn: Callable[[], T],
        *,
        connection_changed: bool,
    ) -> T:
        return self._cache.reconfigure(
            apply_fn,
            connection_changed=connection_changed,
        )
