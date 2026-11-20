"""SBS On Demand (SBS) AU FTA adapter: TV pairing, KeyOS Widevine/PlayReady DRM, and DAI ad stripping."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient

_AD_TOKENS = ("doubleclick.net", "dai.google.com/ad/", "/gampad/")


class SBS:
    """DownStream adapter for SBS On Demand (Australia)."""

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
        return dict(self.http.request_json("POST", self._endpoint("pair"), json_body={}))

    def search(self, query: str) -> list[dict[str, Any]]:
        url = f"{self._endpoint('search')}?q={urllib.parse.quote_plus(query)}"
        data = self.http.request_json("GET", url)
        return list(data.get("items", []))

    def strip_dai_ads(self, playlist_text: str) -> str:
        """Filter Google DAI ad segment URIs out of SBS HLS playlists."""
        return (
            "\n".join(
                line for line in playlist_text.splitlines() if not any(tok in line for tok in _AD_TOKENS)
            )
            + "\n"
        )

    def discover(self, query: str) -> dict[str, Any]:
        cat_url = self._endpoint("catalogue").format(slug=urllib.parse.quote(query, safe=""))
        cat = self.http.request_json("GET", cat_url)
        show_name = str(cat.get("name") or query)
        episodes = list(cat.get("episodes", []))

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
                pb = self.http.request_json("GET", self._endpoint("playback").format(id=ep_id))
                drm_info = pb.get("drm") or {}
                drm_tags = []
                if "keyos_widevine" in drm_info:
                    drm_tags.append("KeyOS:Widevine")
                if "keyos_playready" in drm_info:
                    drm_tags.append("KeyOS:PlayReady")
                if pb.get("stream_url"):
                    videos.append(
                        {
                            "id": "v0",
                            "kind": "video",
                            "url": str(pb["stream_url"]),
                            "drm": ",".join(drm_tags) if drm_tags else None,
                        }
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
