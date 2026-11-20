"""Shared lightweight HTTP helper for external DownStream service adapters."""

from __future__ import annotations

import json
import urllib.request
from typing import Any

import retry_log_filter  # noqa: F401


class DefaultHttpClient:
    """Minimal JSON/text HTTP transport using stdlib `urllib.request`."""

    def __init__(self, *, timeout: float = 20.0, user_agent: str | None = None) -> None:
        self._timeout = timeout
        self._ua = user_agent or "DownStream/0.1"

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        req_headers = {"User-Agent": self._ua, "Accept": "application/json", **(headers or {})}
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            loaded = json.loads(resp.read().decode("utf-8"))
            return loaded if isinstance(loaded, dict) else {"items": loaded}

    def request_text(self, url: str, *, headers: dict[str, str] | None = None) -> str:
        req_headers = {"User-Agent": self._ua, **(headers or {})}
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return str(resp.read().decode("utf-8"))
