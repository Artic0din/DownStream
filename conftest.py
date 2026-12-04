"""Pin Unshackle's service directory to this checkout.

Importing `unshackle.core.services` loads every service from the user's configured
`directories.services` into `sys.modules` under its tag, so tests would otherwise
import another checkout's copy of the service they claim to test.
"""

import io
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import urllib3.util.connection
from requests import PreparedRequest
from requests.adapters import BaseAdapter, HTTPAdapter
from requests.structures import CaseInsensitiveDict

from unshackle.core.api.errors import APIErrorCode, categorize_exception
from unshackle.core.config import config
from unshackle.core.authentication import AuthenticationObservation
from unshackle.core.service import Service

config.directories.services = [str(Path(__file__).parent)]

# Unit fixtures construct services with __new__; production Service.__init__ supplies this bridge.
Service._input_bridge = None


@pytest.fixture
def authentication_observations() -> list[AuthenticationObservation]:
    return []


@pytest.fixture
def retry_log_messages(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Callable[..., list[str]]:
    """Send one request through the core session with every connection refused.

    Returns each message urllib3 logged for the retries, so a test can assert
    which secrets reached the log. Only the named filter stays installed:
    every service's filter sits on the same process-wide loggers, so another
    service's filter would otherwise hide a missing install.
    """

    def run(filter_name: str, method: str, url: str, **kwargs: object) -> list[str]:
        for name in ("urllib3.connectionpool", "urllib3.util.retry"):
            logger = logging.getLogger(name)
            monkeypatch.setattr(logger, "filters", [item for item in logger.filters if item.name == filter_name])

        def refuse(*args: object, **options: object) -> None:
            raise OSError("connection refused")

        monkeypatch.setattr(urllib3.util.connection, "create_connection", refuse)
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        caplog.set_level(logging.DEBUG)
        with pytest.raises(requests.ConnectionError):
            Service.get_session().request(method, url, **kwargs)
        return [record.getMessage() for record in caplog.records if record.name.startswith("urllib3.")]

    return run


@pytest.fixture
def provider_requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record and refuse every real HTTP request, so a test can prove a code path stays offline."""
    attempted: list[str] = []

    def refuse(_adapter: HTTPAdapter, request: PreparedRequest, **_kwargs: object) -> None:
        # Method only: a pairing URL can carry an approval code, and this text reaches test output.
        attempted.append(str(request.method))
        raise AssertionError(f"provider request: {request.method}")

    monkeypatch.setattr(HTTPAdapter, "send", refuse)
    return attempted


# Unshacklarr's sign-in matcher (LOGIN in unshacklarr/sync.py): an error with one of these words asks for a new sign-in.
_SCHEDULER_SIGN_IN_WORDS = re.compile(
    r"\b40[13]\b|unauthori[sz]ed|forbidden|not logged|\blog ?in(?![a-z])|\bsign ?in(?![a-z])|cookie|expired|session|"
    r"invalid token|access token|credential|authenticat",
    re.IGNORECASE,
)


@pytest.fixture
def assert_retryable_outage() -> Callable[[BaseException], None]:
    """Check that an outage error is retried: the API and the scheduler both sort errors by their words (#471)."""

    def check(error: BaseException) -> None:
        classified = categorize_exception(error)
        assert classified.error_code != APIErrorCode.AUTH_FAILED
        assert classified.retryable
        assert not _SCHEDULER_SIGN_IN_WORDS.search(str(error))

    return check


@pytest.fixture
def assert_not_login_failure() -> Callable[[BaseException], None]:
    def check(error: BaseException) -> None:
        assert categorize_exception(error).error_code != APIErrorCode.AUTH_FAILED
        assert not _SCHEDULER_SIGN_IN_WORDS.search(str(error))

    return check


@pytest.fixture
def assert_scheduler_login_failure() -> Callable[[BaseException], None]:
    def check(error: BaseException) -> None:
        assert _SCHEDULER_SIGN_IN_WORDS.search(str(error))

    return check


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


@pytest.fixture
def pairing_clock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> datetime:
    requested_at = datetime(2030, 4, 5, 6, 7, 8, 123456, tzinfo=UTC)
    monkeypatch.setattr(import_module(request.param), "datetime", Mock(now=Mock(return_value=requested_at)))
    return requested_at
