"""Disney+ (DSNP) adapter: proactive 4h token refresh and Widevine/PlayReady discovery."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class DSNP:
    """DownStream adapter for Disney+ (extras/IMAX/remastered AR explicitly dropped per ADPT-19)."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

    def needs_token_refresh(self, *, issued_at: float, now: float) -> bool:
        """Proactively refresh Disney+ access tokens after 4 hours (`14400s`)."""
        threshold = float(self.config.get("token_refresh_seconds", 14_400))
        return (now - issued_at) >= threshold

    def discover(self, query: str) -> dict[str, Any]:
        url = str(self.config.get("endpoints", {}).get("content", "")).format(
            id=urllib.parse.quote(query, safe="")
        )
        data = self.http.request_json("GET", url)
        show_name = str(data.get("name") or query)
        titles = [
            {
                "id": str(ep.get("id", "")),
                "name": show_name,
                "kind": "episode",
                "season": ep.get("season"),
                "episode": ep.get("episode"),
                "episode_name": ep.get("name"),
            }
            for ep in data.get("episodes", [])
        ]
        videos = (
            [{"id": "v0", "kind": "video", "url": str(data["manifest_url"]), "drm": "Widevine,PlayReady"}]
            if data.get("manifest_url")
            else []
        )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
