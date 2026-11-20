"""Stan (STAN) AU SVOD adapter: CDM-driven Widevine/PlayReady selection and flushed 0600 session locks."""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import retry_log_filter  # noqa: F401
import session_files
from _http import DefaultHttpClient


class STAN:
    """DownStream adapter for Stan (Australia)."""

    def __init__(
        self,
        config: dict[str, Any],
        cookies: str | None = None,
        http: Any | None = None,
        session_path: Path | None = None,
        cdm_format: str = "wvd",
    ) -> None:
        self.config = config
        self.cookies = cookies
        self.http = http or DefaultHttpClient()
        self.session_path = session_path
        self.cdm_format = cdm_format.lower()
        self._app_cfg: dict[str, Any] | None = None

    def _api_endpoints(self) -> dict[str, str]:
        if self._app_cfg is None:
            cfg_url = str(self.config.get("endpoints", {}).get("config", ""))
            self._app_cfg = self.http.request_json("GET", cfg_url)
        raw = self._app_cfg.get("api", {})
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    def save_session(self, payload: Mapping[str, Any]) -> None:
        if self.session_path is not None:
            session_files.write_session_json(self.session_path, payload)

    def load_session(self) -> dict[str, Any]:
        if self.session_path is None:
            return {}
        return session_files.read_session_json(self.session_path)

    def select_licence_url(self, stream_info: Mapping[str, Any]) -> str:
        if self.cdm_format == "prd" and stream_info.get("playready_license"):
            return str(stream_info["playready_license"])
        return str(stream_info.get("widevine_license", ""))

    def search(self, query: str) -> list[dict[str, Any]]:
        url = f"{self._api_endpoints().get('search', '')}?q={urllib.parse.quote_plus(query)}"
        data = self.http.request_json("GET", url)
        return list(data.get("items", []))

    def discover(self, query: str) -> dict[str, Any]:
        apis = self._api_endpoints()
        prog = self.http.request_json("GET", apis["program"].format(id=urllib.parse.quote(query, safe="")))
        show_name = str(prog.get("name") or query)
        drm_label = "PlayReady" if self.cdm_format == "prd" else "Widevine"
        titles: list[dict[str, Any]] = []
        videos: list[dict[str, Any]] = []
        for ep in prog.get("episodes", []):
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
                stream = self.http.request_json("GET", apis["stream"].format(id=ep_id))
                if stream.get("dash_url"):
                    videos.append(
                        {"id": "v0", "kind": "video", "url": str(stream["dash_url"]), "drm": drm_label}
                    )
        return {"titles": titles, "tracks": {"videos": videos, "audio": [], "subtitles": []}}
