"""Keep Sonarr and Radarr connections warm without sharing cookies or mutable sessions between threads."""

import threading
from collections.abc import Callable
from typing import Any

import requests

_local = threading.local()
_REQUEST_IMPL = requests.request


def request(method: str, url: str, **kwargs) -> requests.Response:
    if requests.request is not _REQUEST_IMPL:
        return requests.request(method, url, **kwargs)
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    session = _local.session
    try:
        return session.request(method, url, **kwargs)
    finally:
        session.cookies.clear()


def confirmed_monitoring(
    rows: Any, identity: int, monitored: bool, read_back: Callable[[], dict[str, Any]]
) -> dict[str, Any] | None:
    """Verify an ambiguous editor response once, without repeating the write."""

    def matches(row: Any) -> bool:
        return isinstance(row, dict) and row.get("id") == identity and row.get("monitored") is monitored

    if isinstance(rows, list) and len(rows) == 1 and matches(rows[0]):
        return rows[0]
    current = read_back()
    return current if matches(current) else None
