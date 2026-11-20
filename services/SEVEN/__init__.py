"""7plus (SEVEN) AU FTA adapter: TV device pairing + cookie auth and Widevine DRM discovery."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class SEVEN:
    """DownStream adapter for 7plus (Australia)."""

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
        return dict(self.http.request_json("POST", self._endpoint("device_authorize"), json_body={}))

    def search(self, query: str) -> list[dict[str, Any]]:
        url = f"{self._endpoint('search')}?searchTerm={urllib.parse.quote_plus(query)}"
        data = self.http.request_json("GET", url)
        return list(data.get("items", []))

    def discover(self, query: str) -> dict[str, Any]:
        content_url = self._endpoint("content").format(path=urllib.parse.quote(query, safe="/"))
        content = self.http.request_json("GET", content_url)
        show_name = str(content.get("name") or query)
        episodes = list(content.get("episodes", []))

        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        for ep in episodes:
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
                pb = self.http.request_json("GET", f"{self._endpoint('playback')}?videoId={ep_id}")
                for idx, src in enumerate(pb.get("media", {}).get("sources", [])):
                    ks = src.get("key_systems") or {}
                    drm = "Widevine" if "com.widevine.alpha" in ks else None
                    videos.append(
                        {"id": f"v{idx}", "kind": "video", "url": str(src.get("src", "")), "drm": drm}
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
