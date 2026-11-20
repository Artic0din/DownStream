"""Hayu (HAYU) AU SVOD adapter: pairing/cookies, Widevine DRM, and 720p fallback on keyed 1080p."""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Sequence
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class HAYU:
    """DownStream adapter for Hayu (Australia)."""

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

    def search(self, query: str) -> list[dict[str, Any]]:
        url = self._endpoint("search").format(query=urllib.parse.quote_plus(query))
        data = self.http.request_json("GET", url)
        return list(data.get("items", []))

    def select_playable_track(
        self,
        tracks: Sequence[dict[str, Any]],
        *,
        licence_probe: Callable[[dict[str, Any]], dict[str, str]],
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Try highest-height track first and fall back to <=720p when per-quality 1080p key is denied."""
        ordered = sorted(tracks, key=lambda t: int(t.get("height") or 0), reverse=True)
        last_exc: Exception | None = None
        for track in ordered:
            try:
                keys = licence_probe(track)
                return track, keys
            except PermissionError as exc:
                last_exc = exc
                continue
        raise last_exc or RuntimeError("No playable Hayu video tracks available")

    def discover(self, query: str) -> dict[str, Any]:
        show = self.http.request_json(
            "GET", self._endpoint("show").format(show_id=urllib.parse.quote(query, safe=""))
        )
        show_name = str(show.get("name") or query)
        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        for ep in show.get("episodes", []):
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
                ep_data = self.http.request_json("GET", self._endpoint("episode").format(episode_id=ep_id))
                for idx, tr in enumerate(ep_data.get("tracks", [])):
                    videos.append(
                        {
                            "id": str(tr.get("id", f"v{idx}")),
                            "kind": "video",
                            "url": str(tr.get("url", "")),
                            "height": tr.get("height"),
                            "drm": tr.get("drm", "Widevine"),
                        }
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
