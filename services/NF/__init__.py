"""Netflix (NF) adapter: Android MSL HMAC signature verification, Widevine DRM, skip-marker chapters."""

from __future__ import annotations

import hashlib
import hmac
import urllib.parse
from collections.abc import Mapping
from typing import Any

import retry_log_filter  # noqa: F401
from _http import DefaultHttpClient


class NF:
    """DownStream adapter for Netflix."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()

    def verify_msl_signature(self, payload: bytes, signature: bytes, hmac_key: bytes) -> bool:
        """Verify an Android MSL HMAC-SHA256 envelope signature in constant time."""
        expected = hmac.new(hmac_key, payload, hashlib.sha256).digest()
        return hmac.compare_digest(expected, signature)

    def extract_skip_chapters(self, metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Convert Netflix skip markers into normalized chapter entries."""
        chapters: list[dict[str, Any]] = []
        for marker in metadata.get("skip_markers", []):
            chapters.append(
                {
                    "title": str(marker.get("label", "Skip")),
                    "start_ms": int(marker.get("start_ms", 0)),
                    "end_ms": int(marker.get("end_ms", 0)),
                }
            )
        return chapters

    def discover(self, query: str) -> dict[str, Any]:
        url = str(self.config.get("endpoints", {}).get("metadata", "")).format(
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
            [{"id": "v0", "kind": "video", "url": str(data["manifest_url"]), "drm": "Widevine"}]
            if data.get("manifest_url")
            else []
        )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
