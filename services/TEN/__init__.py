"""10 Play (TEN) AU FTA adapter: TV device pairing, Google DAI HLS ad filtering, clear media."""

from __future__ import annotations

import urllib.parse
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient

_AD_HOST_TOKENS = ("doubleclick.net", "googlesyndication.com", "/gampad/", "/ad/")


class TEN:
    """DownStream adapter for 10 Play (Australia)."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        ua = str(config.get("headers", {}).get("User-Agent", "DownStream/0.1"))
        self.http = http or DefaultHttpClient(user_agent=ua)

    def _endpoint(self, key: str) -> str:
        return str(self.config.get("endpoints", {}).get(key, ""))

    def start_pairing(self) -> dict[str, Any]:
        return dict(
            self.http.request_json(
                "POST",
                self._endpoint("pair"),
                json_body={"app_version": self.config.get("pairing", {}).get("app_version", "7.7.3")},
            )
        )

    def poll_pairing(self, device_code: str) -> dict[str, Any]:
        return dict(
            self.http.request_json(
                "POST",
                self._endpoint("pair_status"),
                json_body={"device_code": device_code},
            )
        )

    def search(self, query: str) -> list[dict[str, Any]]:
        url = f"{self._endpoint('videos')}?q={urllib.parse.quote_plus(query)}"
        data = self.http.request_json("GET", url)
        return list(data.get("items", []))

    def strip_dai_ads(self, playlist_text: str) -> str:
        """Remove Google DAI interstitial ad segments from an HLS media playlist."""
        lines = playlist_text.splitlines()
        cleaned: list[str] = []
        skip_next_uri = False
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if skip_next_uri:
                skip_next_uri = False
                continue
            if stripped.startswith("#EXTINF:") and idx + 1 < len(lines):
                next_uri = lines[idx + 1].strip()
                if any(tok in next_uri for tok in _AD_HOST_TOKENS):
                    skip_next_uri = True
                    continue
            if any(tok in stripped for tok in _AD_HOST_TOKENS):
                continue
            cleaned.append(line)
        return "\n".join(cleaned) + "\n"

    def discover(self, query: str) -> dict[str, Any]:
        items = self.search(query)
        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        for item in items:
            titles.append(
                {
                    "id": str(item.get("id", "")),
                    "name": str(item.get("series") or item.get("name") or ""),
                    "kind": "episode" if item.get("season") is not None else "movie",
                    "season": item.get("season"),
                    "episode": item.get("episode"),
                    "episode_name": item.get("name"),
                }
            )
            stream_url = item.get("stream_url")
            if stream_url:
                videos.append(
                    {
                        "id": str(item.get("id", "v0")),
                        "kind": "video",
                        "url": str(stream_url),
                        "drm": None,
                    }
                )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
