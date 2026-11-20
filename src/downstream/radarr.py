"""Verified Radarr v3 API client, missing-movie scheduler, and completed-file import verification."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal

from downstream.config_store import RadarrConfig
from downstream.queue import EnqueueResult, JobQueue, MediaIdentity
from downstream.scheduler import compute_release_utc
from downstream.sonarr import map_path_for_sonarr

RadarrErrorCode = Literal[
    "not_configured",
    "auth_failed",
    "http_error",
    "wrong_import_owner",
    "import_failed",
]


class RadarrError(RuntimeError):
    """Classified Radarr client/import failure (never includes API key material)."""

    def __init__(self, code: RadarrErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: RadarrErrorCode = code


@dataclass(frozen=True, slots=True)
class RadarrImportResult:
    job_id: str
    movie_id: int
    mapped_path: str
    before_file_id: int
    after_file_id: int


@dataclass(frozen=True, slots=True)
class MovieScheduleRule:
    tmdb_id: int
    service: str
    provider_title_id: str
    since: str | None = None
    release_time: str = "06:00"
    timezone: str = "Australia/Melbourne"
    release_delay_minutes: int = 0
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class MissingMovie:
    movie_id: int
    title: str
    year: int | None
    tmdb_id: int
    release_date: str | None


def is_movie_eligible(movie: MissingMovie, rule: MovieScheduleRule, *, now: datetime) -> bool:
    """Return True iff the missing movie has a valid `since` enrollment and reached release time."""
    if not rule.enabled or not rule.since or not movie.release_date:
        return False
    since_date = date.fromisoformat(rule.since[:10])
    rel_date = date.fromisoformat(movie.release_date[:10])
    if rel_date < since_date:
        return False
    release_utc = compute_release_utc(
        movie.release_date,
        rule.release_time,
        rule.timezone,
        delay_minutes=rule.release_delay_minutes,
    )
    now_utc = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    return now_utc >= release_utc


def schedule_missing_movies(
    missing: Sequence[MissingMovie],
    rules_by_tmdb: Mapping[int, MovieScheduleRule],
    queue: JobQueue,
    *,
    now: datetime,
) -> list[EnqueueResult]:
    """Evaluate missing movies against release-time rules and enqueue eligible ones once."""
    results: list[EnqueueResult] = []
    for movie in missing:
        rule = rules_by_tmdb.get(movie.tmdb_id)
        if rule is None or not is_movie_eligible(movie, rule, now=now):
            continue
        identity = MediaIdentity.for_movie(title=movie.title, year=movie.year, tmdb_id=movie.tmdb_id)
        results.append(
            queue.enqueue(
                identity=identity,
                service=rule.service,
                provider_title_id=rule.provider_title_id,
                request_origin="scheduler",
            )
        )
    return results


class RadarrClient:
    """Radarr HTTP client targeting verified `/api/v3` (`7.0.3.10918`)."""

    def __init__(self, config: RadarrConfig, *, api_key: str) -> None:
        if not config.url:
            raise RadarrError("not_configured", "Radarr URL is not configured")
        self._config = config
        self._base_url = config.url.rstrip("/")
        self._api_key = api_key
        self._prefix = f"/api/{config.api_version}"

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        url = f"{self._base_url}{path}"
        headers = {"X-Api-Key": self._api_key, "Accept": "application/json"}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RadarrError("auth_failed", f"Radarr rejected credentials (HTTP {exc.code})") from None
            raise RadarrError("http_error", f"Radarr {method} {path} failed with HTTP {exc.code}") from None
        except Exception as exc:
            raise RadarrError("http_error", f"Radarr {method} {path} failed: {type(exc).__name__}") from None

    def probe_api_version(self) -> str:
        data = self._request("GET", "/api")
        return str(data.get("current", ""))

    def list_movies(self) -> list[dict[str, Any]]:
        data = self._request("GET", f"{self._prefix}/movie")
        return list(data) if isinstance(data, list) else []

    def get_movie(self, movie_id: int) -> dict[str, Any]:
        data = self._request("GET", f"{self._prefix}/movie/{movie_id}")
        return dict(data) if isinstance(data, dict) else {}

    def get_wanted_missing(self, *, page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
        data = self._request("GET", f"{self._prefix}/wanted/missing?page={page}&pageSize={page_size}")
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return list(data["records"])
        return []

    def trigger_downloaded_movies_scan(
        self,
        local_path: str,
        *,
        import_mode: Literal["Move", "Copy"] = "Move",
    ) -> tuple[str, dict[str, Any]]:
        mapped = map_path_for_sonarr(
            local_path,
            self._config.local_downloads_root,
            self._config.remote_downloads_root,
        )
        resp = self._request(
            "POST",
            f"{self._prefix}/command",
            body={"name": "DownloadedMoviesScan", "path": mapped, "importMode": import_mode},
        )
        return mapped, dict(resp) if isinstance(resp, dict) else {}

    def import_completed_job(
        self,
        queue: JobQueue,
        job_id: str,
        *,
        movie_id: int,
        local_path: str,
        import_mode: Literal["Move", "Copy"] = "Move",
    ) -> RadarrImportResult:
        """Hand a downstream-owned completed movie to Radarr and verify `movieFileId` changes."""
        job = queue.get(job_id)
        if job is None:
            raise RadarrError("import_failed", f"Job not found: {job_id}")
        if job.import_owner != "downstream":
            raise RadarrError(
                "wrong_import_owner",
                f"Job {job_id} is owned by {job.import_owner!r}; direct Radarr import refused",
            )

        before_movie = self.get_movie(movie_id)
        before_file_id = int(before_movie.get("movieFileId") or 0)
        mapped, _ = self.trigger_downloaded_movies_scan(local_path, import_mode=import_mode)
        after_movie = self.get_movie(movie_id)
        after_file_id = int(after_movie.get("movieFileId") or 0)

        if after_file_id == 0 or after_file_id == before_file_id:
            raise RadarrError(
                "import_failed",
                f"Radarr movieFileId for movie {movie_id} unchanged after scan ({after_file_id})",
            )
        queue.claim_import(job_id)
        return RadarrImportResult(
            job_id=job_id,
            movie_id=movie_id,
            mapped_path=mapped,
            before_file_id=before_file_id,
            after_file_id=after_file_id,
        )
