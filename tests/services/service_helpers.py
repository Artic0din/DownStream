"""Shared offline HTTP and error-classification helpers for DownStream adapter tests."""

from __future__ import annotations

import io
import json
import re
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

import pytest
import requests
from requests import PreparedRequest
from requests.adapters import BaseAdapter, HTTPAdapter
from requests.structures import CaseInsensitiveDict

# DownStream's sign-in matcher (LOGIN in downstream/sync.py): an error with one of these words asks for a new sign-in.
SCHEDULER_SIGN_IN_WORDS = re.compile(
    r"\b40[13]\b|unauthori[sz]ed|forbidden|not logged|\blog ?in(?![a-z])|\bsign ?in(?![a-z])|cookie|expired|session|"
    r"invalid token|access token|credential|authenticat",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """Captured request details recorded by ``StubHTTPAdapter.send``."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | str | None
    timeout: object
    stream: bool


def make_response(
    payload: object = b"",
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
    url: str = "",
    request: PreparedRequest | None = None,
) -> requests.Response:
    """Build a real ``requests.Response`` backed by an in-memory ``BytesIO`` stream."""
    response = requests.Response()
    response.status_code = status_code
    response.url = url
    response.request = request
    response_headers: CaseInsensitiveDict[str] = CaseInsensitiveDict(headers or {})
    if not isinstance(payload, bytes):
        response_headers.setdefault("Content-Type", "application/json")
    response.headers = response_headers
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    if isinstance(payload, bytes):
        raw_bytes = payload
    else:
        raw_bytes = json.dumps(payload).encode(response.encoding or "utf-8")
    response.raw = io.BytesIO(raw_bytes)
    return response


class StubHTTPAdapter(BaseAdapter):
    """In-memory ``requests`` transport adapter for offline tests using real ``requests.Session``."""

    def __init__(self, responses: Mapping[tuple[str, str], object] | None = None) -> None:
        super().__init__()
        self._queues: dict[tuple[str, str], deque[object]] = {}
        self.calls: list[RecordedRequest] = []
        if responses:
            for (method, url), outcome in responses.items():
                self.add(method, url, outcome)

    def add(self, method: str, url: str, *outcomes: object) -> None:
        self._queues.setdefault((method.upper(), url), deque()).extend(outcomes)

    def send(
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: object = None,
        verify: object = True,
        cert: object = None,
        proxies: Mapping[str, str] | None = None,
    ) -> requests.Response:
        del verify, cert, proxies
        method = (request.method or "").upper()
        url = request.url or ""
        self.calls.append(
            RecordedRequest(
                method=method,
                url=url,
                headers=dict(request.headers),
                body=request.body,
                timeout=timeout,
                stream=stream,
            )
        )
        queue = self._queues.get((method, url))
        if not queue:
            raise AssertionError(f"Unexpected {method} {url}")
        outcome = queue.popleft()
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, requests.Response):
            outcome.request = request
            if not outcome.url:
                outcome.url = url
            return outcome
        return make_response(outcome, url=url, request=request)

    def close(self) -> None:
        pass

    def session(self) -> requests.Session:
        """Return a real ``requests.Session`` mounted exclusively on this adapter."""
        session = requests.Session()
        session.trust_env = False
        session.mount("https://", self)
        session.mount("http://", self)
        return session

    def patch_http_adapter(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Route freshly constructed ``HTTPAdapter`` sends (for example child sessions) through this adapter."""
        monkeypatch.setattr(
            HTTPAdapter,
            "send",
            lambda _adapter, request, **kwargs: self.send(request, **kwargs),
        )


def episode_access(service, title):
    """Read the evidence the automatic selector can actually see."""
    from downstream.downloader.core.wire import serialize_title
    from downstream.web import sources

    return sources.checked_episode_access([], [{"title": serialize_title(title, service)}])
