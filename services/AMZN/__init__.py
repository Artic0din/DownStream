"""Amazon Prime Video (AMZN) adapter: AU Far East stack enforced, Widevine/PlayReady DRM."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class AMZN:
    """DownStream adapter for Amazon Prime Video (AU Far East stack)."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

    def endpoint(self, key: str) -> str:
        url = str(self.config.get("endpoints", {}).get(key, ""))
        if "atv-ps-fe.amazon.com" not in url:
            raise ValueError("AMZN adapter requires AU Far East endpoint (atv-ps-fe.amazon.com)")
        return url

    def discover(self, query: str) -> dict[str, Any]:
        cat = self.http.request_json(
            "GET", f"{self.endpoint('catalog')}?asin={urllib.parse.quote(query, safe='')}"
        )
        show_name = str(cat.get("name") or query)
        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        for ep in cat.get("episodes", []):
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
                pb = self.http.request_json("GET", f"{self.endpoint('playback')}?asin={ep_id}")
                if pb.get("manifest_url"):
                    videos.append(
                        {
                            "id": "v0",
                            "kind": "video",
                            "url": str(pb["manifest_url"]),
                            "drm": str(pb.get("drm", "Widevine,PlayReady")),
                        }
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
