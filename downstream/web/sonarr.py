"""Sonarr v5 client, error classification, unified library cache, and in-memory test fake.

Every call takes an explicit ``SonarrTarget`` (address, API key, and optional instance name),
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
    """Explicit Sonarr instance target; empty ``name`` denotes the main Sonarr instance."""

    url: str
    api_key: str = field(repr=False)
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "url", str(self.url or "").strip().rstrip("/"))
        object.__setattr__(self, "api_key", str(self.api_key or ""))
        object.__setattr__(self, "name", str(self.name or ""))

    @property
    def headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key}

    @property
    def connection_key(self) -> tuple[str, str]:
        return (self.url, self.api_key)

    @classmethod
    def from_instance(cls, inst: Mapping[str, Any]) -> SonarrTarget:
        return cls(
            url=str(inst.get("url") or ""),
            api_key=str(inst.get("api_key") or ""),
            name=str(inst.get("name") or ""),
        )

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any], name: str = "") -> SonarrTarget:
        if not name:
            return cls(
                url=str(settings.get("sonarr_url") or ""),
                api_key=str(settings.get("sonarr_api_key") or ""),
                name="",
            )
        for item in settings.get("sonarrs") or ():
            if isinstance(item, Mapping) and str(item.get("name") or "") == name:
                return cls.from_instance(item)
        raise KeyError(f"No Sonarr named {name}")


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


def sonarr_failure(error: Exception, name: str = "") -> str:
    """Why a request to Sonarr, or to the other Sonarr of that name, failed: refused or failed when it answered,
    can't be reached when no answer came."""
    if isinstance(error, SonarrKeyError):
        return str(error)
    who, detail = f"Sonarr {name}" if name else "Sonarr", no_credentials(error)
    if not sonarr_answered(error):
        return (
            f"Sonarr {name} is unreachable: {detail}"
            if name
            else (
                f"Can't reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again. ({detail})"
            )
        )
    if (
        isinstance(error, requests.HTTPError)
        and error.response is not None
        and error.response.status_code == 401
        and not error.response.headers.get("WWW-Authenticate", "").strip()
    ):
        return f"{who} refused the API key. Copy it again from Sonarr's Settings › General, then try again."
    return f"{who} answered with an error. Check its address and Sonarr's log, then try again. ({detail})"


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
        self._entries: dict[str, _SeriesCacheEntry] = {}
        self._clock = clock or time.monotonic

    def _now(self) -> float:
        return self._clock()

    def invalidate(self, name: str | None = None) -> None:
        """Drop cached series for ``name`` (or all instances when ``None``) and bump generation."""
        with self._lock:
            self._generation += 1
            if name is None:
                self._entries.clear()
            else:
                self._entries.pop(name, None)

    def expire_ui(self, name: str | None = None) -> None:
        """Force the next UI series-list read to refetch while preserving connection-matched order lookups."""
        with self._lock:
            self._generation += 1
            if name is None:
                for entry in self._entries.values():
                    entry.ui_expired = True
            elif (found := self._entries.get(name)) is not None:
                found.ui_expired = True

    def reconfigure(
        self,
        apply_fn: Callable[[], T],
        *,
        invalidated_names: Collection[str] = (),
        expire_ui_names: Collection[str] = (),
    ) -> T:
        """Run a settings transition atomically under the cache lock and invalidate affected entries."""
        with self._lock:
            result = apply_fn()
            self._generation += 1
            for name in invalidated_names:
                self._entries.pop(name, None)
            for name in expire_ui_names:
                if (entry := self._entries.get(name)) is not None:
                    entry.ui_expired = True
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
            entry = self._entries.get(target.name)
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
            entry = self._entries.get(target.name)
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
                self._entries[target.name] = _SeriesCacheEntry(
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
                entry = self._entries.get(active.name)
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
                    self._entries[active.name] = _SeriesCacheEntry(
                        connection=active.connection_key,
                        fetched_at=done_at,
                        raw=raw,
                        by_tvdb=by_tvdb,
                        ui_expired=False,
                    )
            return dict(by_tvdb)

    def known_order(self, tvdb_id: int, targets: Sequence[SonarrTarget]) -> str:
        """Return cached episode order (``seasonType``) for ``tvdb_id`` without making any HTTP request.

        Checks each target in order and accepts a cached library only when its stored connection key
        matches ``target.connection_key``.
        """
        with self._lock:
            for target in targets:
                entry = self._entries.get(target.name)
                if entry is None or entry.connection != target.connection_key:
                    continue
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

    def known_order(self, tvdb_id: int, targets: Sequence[SonarrTarget]) -> str: ...

    def invalidate_series_cache(self, name: str | None = None) -> None: ...

    def expire_series_ui_cache(self, name: str | None = None) -> None: ...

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
        invalidated_names: Collection[str] = (),
        expire_ui_names: Collection[str] = (),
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

    def known_order(self, tvdb_id: int, targets: Sequence[SonarrTarget]) -> str:
        return self._cache.known_order(tvdb_id, targets)

    def invalidate_series_cache(self, name: str | None = None) -> None:
        self._cache.invalidate(name)

    def expire_series_ui_cache(self, name: str | None = None) -> None:
        self._cache.expire_ui(name)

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
        invalidated_names: Collection[str] = (),
        expire_ui_names: Collection[str] = (),
    ) -> T:
        return self._cache.reconfigure(
            apply_fn,
            invalidated_names=invalidated_names,
            expire_ui_names=expire_ui_names,
        )


def _normalize_per_instance_list(
    raw: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None,
) -> dict[str, list[dict[str, Any]]]:
    if raw is None:
        return {"": []}
    if isinstance(raw, Mapping):
        return {str(name): [copy.deepcopy(dict(item)) for item in items] for name, items in raw.items()}
    return {"": [copy.deepcopy(dict(item)) for item in raw]}


def _normalize_per_instance_id_map(
    raw: Sequence[Mapping[str, Any]] | Mapping[Any, Any] | None,
) -> dict[str, dict[int, dict[str, Any]]]:
    if raw is None:
        return {"": {}}
    if isinstance(raw, Mapping):
        if (
            raw
            and all(isinstance(k, str) for k in raw)
            and all(isinstance(v, (Mapping, list, tuple)) for v in raw.values())
        ):
            first_val = next(iter(raw.values()))
            if isinstance(first_val, (list, tuple)) or (
                isinstance(first_val, Mapping) and (not first_val or all(isinstance(k, int) for k in first_val))
            ):
                out: dict[str, dict[int, dict[str, Any]]] = {}
                for name, bucket in raw.items():
                    if isinstance(bucket, Mapping):
                        out[str(name)] = {int(k): copy.deepcopy(dict(v)) for k, v in bucket.items()}
                    else:
                        out[str(name)] = {int(item["id"]): copy.deepcopy(dict(item)) for item in bucket}
                return out
        return {"": {int(k): copy.deepcopy(dict(v)) for k, v in raw.items()}}
    return {"": {int(item["id"]): copy.deepcopy(dict(item)) for item in raw}}


class FakeSonarr:
    """In-memory ``SonarrClient`` test adapter scoped by explicit ``SonarrTarget``.

    Supports multi-instance data keyed by instance name (``""`` for the main Sonarr),
    uses the real ``SonarrSeriesCache`` with an optional injectable clock, records every
    call in ``self.calls``, and allows injecting errors or custom handlers via ``set_error``
    and ``on_call``.
    """

    def __init__(
        self,
        *,
        version: str | Mapping[str, str] = "5.0.0",
        series: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        episodes: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        episode_files: Sequence[Mapping[str, Any]] | Mapping[Any, Any] | None = None,
        calendar: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        root_folders: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        quality_profiles: Mapping[Any, Any] | None = None,
        languages: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        filesystem: Mapping[str, Mapping[str, Any]] | None = None,
        manual_import_candidates: Mapping[str, Sequence[Mapping[str, Any]]]
        | Callable[[SonarrTarget, str], list[dict[str, Any]]]
        | None = None,
        connections: Sequence[Mapping[str, Any]] | Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        connection_schema: Sequence[Mapping[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
        auto_complete_imports: bool = True,
    ) -> None:
        self._cache = SonarrSeriesCache(clock=clock)
        self._versions: dict[str, str] = (
            {str(k): str(v) for k, v in version.items()} if isinstance(version, Mapping) else {"": str(version)}
        )
        self._series = _normalize_per_instance_list(series)
        self._episodes = _normalize_per_instance_list(episodes)
        self._episode_files = _normalize_per_instance_id_map(episode_files)
        self._calendar: dict[str, list[dict[str, Any]]] | None = (
            _normalize_per_instance_list(calendar) if calendar is not None else None
        )
        self._root_folders = _normalize_per_instance_list(root_folders)
        self._quality_profiles = _normalize_per_instance_id_map(quality_profiles)
        self._languages = _normalize_per_instance_list(languages)
        self._filesystem: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v)) for k, v in (filesystem or {}).items()
        }
        self._manual_import_candidates = manual_import_candidates
        self._connections = _normalize_per_instance_list(connections)
        self._connection_schema: list[dict[str, Any]] = [
            copy.deepcopy(dict(item)) for item in (connection_schema or DEFAULT_WEBHOOK_SCHEMA)
        ]
        self._commands: dict[str, dict[int, dict[str, Any]]] = {}
        self._next_command_id = 1
        self._next_file_id = 9000
        self._next_connection_id = 1
        self._auto_complete_imports = auto_complete_imports
        self._errors: dict[tuple[str, str | None], Exception] = {}
        self._handlers: dict[str, Callable[..., Any]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.imports: list[tuple[str, list[dict[str, Any]], str]] = []

    def add_series(self, serie: Mapping[str, Any], *, instance: str = "") -> None:
        self._series.setdefault(instance, []).append(copy.deepcopy(dict(serie)))

    def add_episode(self, ep: Mapping[str, Any], *, instance: str = "") -> None:
        self._episodes.setdefault(instance, []).append(copy.deepcopy(dict(ep)))

    def add_episode_file(self, ep_file: Mapping[str, Any], *, instance: str = "") -> None:
        item = copy.deepcopy(dict(ep_file))
        self._episode_files.setdefault(instance, {})[int(item["id"])] = item

    def set_status(self, version: str, *, instance: str = "") -> None:
        self._versions[instance] = version

    def set_error(self, operation: str, error: Exception | None, *, instance: str | None = None) -> None:
        if error is None:
            self._errors.pop((operation, instance), None)
        else:
            self._errors[(operation, instance)] = error

    def on_call(self, operation: str, handler: Callable[..., Any] | None) -> None:
        if handler is None:
            self._handlers.pop(operation, None)
        else:
            self._handlers[operation] = handler

    def _record_and_check(self, operation: str, target: SonarrTarget, **details: Any) -> Any:
        self.calls.append((operation, target.name, details))
        err = self._errors.get((operation, target.name)) or self._errors.get((operation, None))
        if err is not None:
            raise err
        return self._handlers.get(operation)

    def _series_bucket(self, target: SonarrTarget) -> list[dict[str, Any]]:
        return self._series.get(target.name, [])

    def _episodes_bucket(self, target: SonarrTarget) -> list[dict[str, Any]]:
        return self._episodes.get(target.name, [])

    def _files_bucket(self, target: SonarrTarget) -> dict[int, dict[str, Any]]:
        return self._episode_files.get(target.name, {})

    def _attach_subresources(
        self,
        target: SonarrTarget,
        ep: dict[str, Any],
        include_subresources: str | Sequence[str] | None,
    ) -> dict[str, Any]:
        result = copy.deepcopy(ep)
        if not include_subresources:
            return result
        subs = (include_subresources,) if isinstance(include_subresources, str) else tuple(include_subresources)
        if "series" in subs and "series" not in result:
            sid = result.get("seriesId")
            serie = next((s for s in self._series_bucket(target) if s.get("id") == sid), None)
            if serie is not None:
                result["series"] = copy.deepcopy(serie)
        if "episodeFile" in subs and "episodeFile" not in result:
            fid = result.get("episodeFileId")
            if fid and (ef := self._files_bucket(target).get(int(fid))) is not None:
                result["episodeFile"] = copy.deepcopy(ef)
        return result

    def status(self, target: SonarrTarget) -> str:
        handler = self._record_and_check("status", target, url=target.url)
        if handler is not None:
            return str(handler(target))
        if target.name in self._versions:
            return self._versions[target.name]
        return self._versions.get("", "5.0.0")

    def _fetch_all_series(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("series_list", target, url=target.url)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._series_bucket(target)]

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
        for item in self._series_bucket(target):
            if item.get("id") == int(series_id):
                return copy.deepcopy(item)
        return {}

    def series_lookup(self, target: SonarrTarget, *, tvdb_id: int) -> list[dict[str, Any]]:
        handler = self._record_and_check("series_lookup", target, tvdb_id=tvdb_id)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target, tvdb_id=tvdb_id)]
        return [copy.deepcopy(item) for item in self._series_bucket(target) if item.get("tvdbId") == int(tvdb_id)]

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
        bucket = self._series.setdefault(target.name, [])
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
        items = self._episodes_bucket(target)
        if series_id is not None:
            items = [e for e in items if str(e.get("seriesId")) == str(series_id)]
        if episode_ids is not None:
            wanted = set(episode_ids)
            items = [e for e in items if e.get("id") in wanted]
        return [self._attach_subresources(target, e, include_subresources) for e in items]

    def episode(self, target: SonarrTarget, episode_id: int) -> dict[str, Any]:
        handler = self._record_and_check("episode", target, episode_id=episode_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, episode_id)))
        for item in self._episodes_bucket(target):
            if item.get("id") == int(episode_id):
                return copy.deepcopy(item)
        return {}

    def episode_files(self, target: SonarrTarget, series_id: int) -> list[dict[str, Any]]:
        handler = self._record_and_check("episode_files", target, series_id=series_id)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target, series_id)]
        return [
            copy.deepcopy(ef)
            for ef in self._files_bucket(target).values()
            if ef.get("seriesId") is None or ef.get("seriesId") == int(series_id)
        ]

    def episode_file(self, target: SonarrTarget, file_id: int) -> dict[str, Any]:
        handler = self._record_and_check("episode_file", target, file_id=file_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, file_id)))
        ef = self._files_bucket(target).get(int(file_id))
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
        source = self._calendar.get(target.name, []) if self._calendar is not None else self._episodes_bucket(target)
        out = []
        for ep in source:
            if include_unmonitored is False and not ep.get("monitored", True):
                continue
            out.append(self._attach_subresources(target, ep, include_subresources))
        return out

    def root_folders(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("root_folders", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._root_folders.get(target.name, [])]

    def quality_profile(self, target: SonarrTarget, profile_id: int) -> dict[str, Any]:
        handler = self._record_and_check("quality_profile", target, profile_id=profile_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, profile_id)))
        profile = self._quality_profiles.get(target.name, {}).get(int(profile_id))
        return copy.deepcopy(profile) if profile is not None else {"id": int(profile_id), "items": []}

    def languages(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("languages", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._languages.get(target.name, [])]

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
        self.imports.append((target.name, file_list, import_mode))
        if handler is not None:
            return copy.deepcopy(dict(handler(target, file_list, import_mode=import_mode, timeout=timeout)))
        cmd_id = self._next_command_id
        self._next_command_id += 1
        cmd = {"id": cmd_id, "name": "ManualImport", "status": "completed"}
        self._commands.setdefault(target.name, {})[cmd_id] = cmd
        if self._auto_complete_imports:
            for item in file_list:
                file_id = self._next_file_id
                self._next_file_id += 1
                self._episode_files.setdefault(target.name, {})[file_id] = {
                    "id": file_id,
                    "seriesId": item.get("seriesId"),
                    "path": item.get("path", ""),
                    "quality": item.get("quality", {}),
                }
                wanted_ids = set(item.get("episodeIds") or ())
                for ep in self._episodes.get(target.name, []):
                    if ep.get("id") in wanted_ids:
                        ep["hasFile"] = True
                        ep["episodeFileId"] = file_id
        return copy.deepcopy(cmd)

    def command(self, target: SonarrTarget, command_id: int) -> dict[str, Any]:
        handler = self._record_and_check("command", target, command_id=command_id)
        if handler is not None:
            return copy.deepcopy(dict(handler(target, command_id)))
        cmd = self._commands.get(target.name, {}).get(int(command_id))
        return copy.deepcopy(cmd) if cmd is not None else {"id": int(command_id), "status": "completed"}

    def connections(self, target: SonarrTarget) -> list[dict[str, Any]]:
        handler = self._record_and_check("connections", target)
        if handler is not None:
            return [copy.deepcopy(dict(item)) for item in handler(target)]
        return [copy.deepcopy(item) for item in self._connections.get(target.name, [])]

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
        self._connections.setdefault(target.name, []).append(item)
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
        bucket = self._connections.setdefault(target.name, [])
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
        bucket = self._connections.get(target.name, [])
        self._connections[target.name] = [item for item in bucket if item.get("id") != int(connection_id)]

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

    def known_order(self, tvdb_id: int, targets: Sequence[SonarrTarget]) -> str:
        return self._cache.known_order(tvdb_id, targets)

    def invalidate_series_cache(self, name: str | None = None) -> None:
        self._cache.invalidate(name)

    def expire_series_ui_cache(self, name: str | None = None) -> None:
        self._cache.expire_ui(name)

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
        invalidated_names: Collection[str] = (),
        expire_ui_names: Collection[str] = (),
    ) -> T:
        return self._cache.reconfigure(
            apply_fn,
            invalidated_names=invalidated_names,
            expire_ui_names=expire_ui_names,
        )
