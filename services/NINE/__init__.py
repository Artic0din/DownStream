"""9Now (NINE) AU FTA adapter: TV pairing, Brightcove DRM discovery, and Melbourne air dates."""

from __future__ import annotations

import urllib.parse
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient

_MELBOURNE = ZoneInfo("Australia/Melbourne")


class NINE:
    """DownStream adapter for 9Now (Australia)."""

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
        return dict(
            self.http.request_json(
                "POST",
                self._endpoint("pair"),
                json_body={"client_id": self.config.get("client_id", "9nowdevice")},
            )
        )

    def normalize_melbourne_air_date(self, utc_iso: str) -> str:
        """Convert an ISO-8601 UTC timestamp to `YYYY-MM-DD` in `Australia/Melbourne`."""
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        return dt.astimezone(_MELBOURNE).date().isoformat()

    def search(self, query: str) -> list[dict[str, Any]]:
        base = self._endpoint("search")
        sep = "&" if "?" in base else "?"
        data = self.http.request_json("GET", f"{base}{sep}q={urllib.parse.quote_plus(query)}")
        return list(data.get("items", []))

    def discover(self, query: str) -> dict[str, Any]:
        show_url = self._endpoint("show").format(show=urllib.parse.quote(query, safe=""))
        show = self.http.request_json("GET", show_url)
        show_name = str(show.get("name") or query)
        episodes = list(show.get("episodes", []))

        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        account_id = str(self.config.get("brightcove", {}).get("account_id", "4460760524001"))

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
                pb_url = self._endpoint("playback").format(account_id=account_id, video_id=ep_id)
                pb = self.http.request_json("GET", pb_url)
                for idx, src in enumerate(pb.get("sources", [])):
                    ks = src.get("key_systems") or {}
                    drm_tags = []
                    if "com.widevine.alpha" in ks:
                        drm_tags.append("Widevine")
                    if "com.microsoft.playready" in ks:
                        drm_tags.append("PlayReady")
                    videos.append(
                        {
                            "id": f"v{idx}",
                            "kind": "video",
                            "url": str(src.get("src", "")),
                            "drm": ",".join(drm_tags) if drm_tags else None,
                        }
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
