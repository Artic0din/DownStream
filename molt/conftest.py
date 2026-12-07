"""Pin Unshackle's service directory to this checkout.

Importing `unshackle.core.services` loads every service from the user's configured
`directories.services` into `sys.modules` under its tag, so tests would otherwise
import another checkout's copy of the service they claim to test.
"""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import urllib3.util.connection
from molt_helpers import SCHEDULER_SIGN_IN_WORDS, RecordedRequest, StubHTTPAdapter, make_response
from requests import PreparedRequest
from requests.adapters import HTTPAdapter

from unshackle.core.authentication import AuthenticationObservation
from unshackle.core.config import config
from unshackle.core.service import Service

# Isolate user-local service repos before any test module imports unshackle.core.services
# when running standalone from molt/ (workspace runs already isolate in root conftest.py).
if config.directories.services != [config.directories.namespace_dir / "services"]:
    config.directories.services = [str(Path(__file__).parent)]

__all__ = [
    "SCHEDULER_SIGN_IN_WORDS",
    "RecordedRequest",
    "StubHTTPAdapter",
    "make_response",
]


@pytest.fixture(autouse=True)
def _molt_service_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scope Molt's service directory and Service._input_bridge default to Molt tests only."""
    from unshackle.core import services

    molt_dir = Path(__file__).parent
    monkeypatch.setattr(config.directories, "services", [str(molt_dir)])
    discovered, shadowed = services.discover_services()
    monkeypatch.setattr(services, "SERVICES", discovered)
    monkeypatch.setattr(services, "SHADOWED", shadowed)
    # Unit fixtures construct services with __new__; production Service.__init__ supplies this bridge.
    monkeypatch.setattr(Service, "_input_bridge", None, raising=False)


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


@pytest.fixture
def assert_retryable_outage() -> Callable[[BaseException], None]:
    """Check that an outage error is retried: the API and the scheduler both sort errors by their words (#471)."""
    from unshackle.core.api.errors import APIErrorCode, categorize_exception

    def check(error: BaseException) -> None:
        classified = categorize_exception(error)
        assert classified.error_code != APIErrorCode.AUTH_FAILED
        assert classified.retryable
        assert not SCHEDULER_SIGN_IN_WORDS.search(str(error))

    return check


@pytest.fixture
def assert_not_login_failure() -> Callable[[BaseException], None]:
    from unshackle.core.api.errors import APIErrorCode, categorize_exception

    def check(error: BaseException) -> None:
        assert categorize_exception(error).error_code != APIErrorCode.AUTH_FAILED
        assert not SCHEDULER_SIGN_IN_WORDS.search(str(error))

    return check


@pytest.fixture
def assert_scheduler_login_failure() -> Callable[[BaseException], None]:
    def check(error: BaseException) -> None:
        assert SCHEDULER_SIGN_IN_WORDS.search(str(error))

    return check


@pytest.fixture
def pairing_clock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> datetime:
    requested_at = datetime(2030, 4, 5, 6, 7, 8, 123456, tzinfo=UTC)
    monkeypatch.setattr(import_module(request.param), "datetime", Mock(now=Mock(return_value=requested_at)))
    return requested_at
