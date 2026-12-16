"""Keep Sonarr and Radarr connections warm without sharing cookies or mutable sessions between threads."""

import threading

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
