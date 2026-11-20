"""Paramount+ (PMTP) adapter: INTL platform only, Irdeto session token, Widevine/PlayReady DRM."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class PMTP:
    """DownStream adapter for Paramount+ International (`INTL` only)."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        platform = str(config.get("platform", "INTL")).upper()
        if platform != "INTL":
            raise ValueError(f"PMTP only supports INTL platform, got {platform!r}")
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

    def fetch_irdeto_token(self, asset_id: str) -> str:
        url = str(self.config.get("endpoints", {}).get("irdeto", "")).format(
            id=urllib.parse.quote(asset_id, safe="")
        )
        data = self.http.request_json("GET", url)
        return str(data.get("irdeto_token", ""))

    def discover(self, query: str) -> dict[str, Any]:
        url = str(self.config.get("endpoints", {}).get("shows", "")).format(
            slug=urllib.parse.quote(query, safe="")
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
