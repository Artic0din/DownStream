"""Binge (BINGE) AU SVOD adapter: TV pairing, playback lease heartbeat/cleanup, and Widevine DRM."""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class BINGE:
    """DownStream adapter for Binge (Australia)."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

    def _endpoint(self, key: str) -> str:
        return str(self.config.get("endpoints", {}).get(key, ""))

    def start_pairing(self) -> dict[str, Any]:
        url = str(self.config.get("auth", {}).get("pairing_url", ""))
        return dict(self.http.request_json("POST", url, json_body={}))

    def search(self, query: str) -> list[dict[str, Any]]:
        data = self.http.request_json("GET", f"{self._endpoint('search')}?q={urllib.parse.quote_plus(query)}")
        return list(data.get("items", []))

    @contextmanager
    def playback_lease(self, asset_id: str) -> Iterator[str]:
        """Acquire a Binge concurrency lease and guarantee release even if playback fails."""
        url = self._endpoint("concurrency")
        resp = self.http.request_json("POST", url, json_body={"action": "acquire", "asset_id": asset_id})
        lease_id = str(resp.get("lease_id", ""))
        try:
            yield lease_id
        finally:
            self.http.request_json("DELETE", url, json_body={"action": "release", "lease_id": lease_id})

    def heartbeat_lease(self, lease_id: str) -> dict[str, Any]:
        url = self._endpoint("concurrency")
        return dict(
            self.http.request_json("POST", url, json_body={"action": "heartbeat", "lease_id": lease_id})
        )

    def discover(self, query: str) -> dict[str, Any]:
        ev = self.http.request_json(
            "GET", f"{self._endpoint('event')}?id={urllib.parse.quote(query, safe='')}"
        )
        show_name = str(ev.get("name") or query)
        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        for ep in ev.get("episodes", []):
            ep_id = str(ep.get("id", ""))
            titles.append(
                {
                    "id": ep_id,
                    "name": show_name,
                    "kind": "episode",
                    "season": ep.get("season"),
                    "episode": ep.get("episode"),
                    "episode_name": ep.get("name"),
                }
            )
            if ep_id and not videos:
                pb = self.http.request_json("POST", self._endpoint("playback"), json_body={"asset_id": ep_id})
                if pb.get("manifest_url"):
                    videos.append(
                        {"id": "v0", "kind": "video", "url": str(pb["manifest_url"]), "drm": "Widevine"}
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
