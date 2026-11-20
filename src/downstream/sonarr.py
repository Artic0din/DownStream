"""Verified Sonarr v5/v3 API client, mount-path mapping, and completed-file import verification."""

from __future__ import annotations

import json
import posixpath
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal

from downstream.config_store import SonarrConfig
from downstream.queue import JobQueue

SonarrErrorCode = Literal[
    "not_configured",
    "auth_failed",
    "http_error",
    "wrong_import_owner",
    "import_failed",
]


class SonarrError(RuntimeError):
    """Classified Sonarr client/import failure (never includes API key material)."""

    def __init__(self, code: SonarrErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: SonarrErrorCode = code


@dataclass(frozen=True, slots=True)
class SonarrImportResult:
    job_id: str
    episode_id: int
    mapped_path: str
    before_file_id: int
    after_file_id: int


def map_path_for_sonarr(local_path: str, local_root: str, remote_root: str) -> str:
    """Translate a DownStream container file path to the matching path inside Sonarr."""
    norm_local = posixpath.normpath(local_path)
    norm_lroot = posixpath.normpath(local_root)
    norm_rroot = posixpath.normpath(remote_root)
    if norm_local == norm_lroot:
        return norm_rroot
    prefix = norm_lroot.rstrip("/") + "/"
    if norm_local.startswith(prefix):
        rel = norm_local[len(prefix) :]
        return posixpath.join(norm_rroot, rel)
    return norm_local


class SonarrClient:
    """Sonarr HTTP client targeting verified `/api/v5` (with v5 `/settings/*` routes and >=60s timeout)."""

    def __init__(self, config: SonarrConfig, *, api_key: str) -> None:
        if not config.url:
            raise SonarrError("not_configured", "Sonarr URL is not configured")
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
                raise SonarrError("auth_failed", f"Sonarr rejected credentials (HTTP {exc.code})") from None
            raise SonarrError("http_error", f"Sonarr {method} {path} failed with HTTP {exc.code}") from None
        except Exception as exc:
            raise SonarrError("http_error", f"Sonarr {method} {path} failed: {type(exc).__name__}") from None

    def probe_api_version(self) -> str:
        data = self._request("GET", "/api")
        return str(data.get("current", ""))

    def list_series(self) -> list[dict[str, Any]]:
        data = self._request("GET", f"{self._prefix}/series")
        return list(data) if isinstance(data, list) else []

    def get_settings_naming(self) -> dict[str, Any]:
        # Sonarr v5 renamed `/config/*` to `/settings/*` (verified against 5.0.0.2997).
        segment = "settings/naming" if self._config.api_version == "v5" else "config/naming"
        data = self._request("GET", f"{self._prefix}/{segment}")
        return dict(data) if isinstance(data, dict) else {}

    def get_episode(self, episode_id: int) -> dict[str, Any]:
        data = self._request("GET", f"{self._prefix}/episode/{episode_id}")
        return dict(data) if isinstance(data, dict) else {}

    def get_wanted_missing(self, *, page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            f"{self._prefix}/wanted/missing?page={page}&pageSize={page_size}&sortKey=airDateUtc",
        )
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            return list(data["records"])
        return []

    def trigger_downloaded_episodes_scan(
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
            body={"name": "DownloadedEpisodesScan", "path": mapped, "importMode": import_mode},
        )
        return mapped, dict(resp) if isinstance(resp, dict) else {}

    def import_completed_job(
        self,
        queue: JobQueue,
        job_id: str,
        *,
        episode_id: int,
        local_path: str,
        import_mode: Literal["Move", "Copy"] = "Move",
    ) -> SonarrImportResult:
        """Hand a downstream-owned completed episode to Sonarr and verify `episodeFileId` changes."""
        job = queue.get(job_id)
        if job is None:
            raise SonarrError("import_failed", f"Job not found: {job_id}")
        if job.import_owner != "downstream":
            raise SonarrError(
                "wrong_import_owner",
                f"Job {job_id} is owned by {job.import_owner!r}; direct Sonarr import refused",
            )

        before_ep = self.get_episode(episode_id)
        before_file_id = int(before_ep.get("episodeFileId") or 0)
        mapped, _ = self.trigger_downloaded_episodes_scan(local_path, import_mode=import_mode)
        after_ep = self.get_episode(episode_id)
        after_file_id = int(after_ep.get("episodeFileId") or 0)

        if after_file_id == 0 or after_file_id == before_file_id:
            raise SonarrError(
                "import_failed",
                f"Sonarr episodeFileId for episode {episode_id} unchanged after scan ({after_file_id})",
            )
        queue.claim_import(job_id)
        return SonarrImportResult(
            job_id=job_id,
            episode_id=episode_id,
            mapped_path=mapped,
            before_file_id=before_file_id,
            after_file_id=after_file_id,
        )
