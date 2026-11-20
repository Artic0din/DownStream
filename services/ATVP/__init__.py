"""Apple TV+ (ATVP) adapter: cookie-backed PlayReady discovery."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class ATVP:
    """DownStream adapter for Apple TV+."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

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
            [{"id": "v0", "kind": "video", "url": str(data["stream_url"]), "drm": "PlayReady"}]
            if data.get("stream_url")
            else []
        )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
