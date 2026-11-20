"""HBO Max (HMAX) adapter: >100-episode season pagination, `/mini-series/` slugs, Widevine/PlayReady."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class HMAX:
    """DownStream adapter for HBO Max."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

    def normalize_slug(self, raw: str) -> str:
        """Extract slug from `/show/<slug>` or `/mini-series/<slug>` URLs."""
        match = re.search(r"/(?:show|series|mini-series)/([^/?#]+)", raw)
        return match.group(1) if match else raw.strip("/")

    def discover(self, query: str) -> dict[str, Any]:
        slug = self.normalize_slug(query)
        base = str(self.config.get("endpoints", {}).get("content", "")).format(
            slug=urllib.parse.quote(slug, safe="")
        )
        page: int | None = 1
        show_name = slug
        episodes: list[dict[str, Any]] = []
        manifest_url: str | None = None
        while page is not None:
            url = base if page == 1 else f"{base}?page={page}"
            data = self.http.request_json("GET", url)
            show_name = str(data.get("name") or show_name)
            episodes.extend(data.get("episodes", []))
            if not manifest_url and data.get("manifest_url"):
                manifest_url = str(data["manifest_url"])
            nxt = data.get("next_page")
            page = int(nxt) if isinstance(nxt, int) and nxt > page else None

        titles = [
            {
                "id": str(ep.get("id", "")),
                "name": show_name,
                "kind": "episode",
                "season": ep.get("season"),
                "episode": ep.get("episode"),
                "episode_name": ep.get("name"),
            }
            for ep in episodes
        ]
        videos = (
            [{"id": "v0", "kind": "video", "url": manifest_url, "drm": "Widevine,PlayReady"}]
            if manifest_url
            else []
        )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
