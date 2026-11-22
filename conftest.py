"""Pin Unshackle's service directory to this checkout.

Importing `unshackle.core.services` loads every service from the user's configured
`directories.services` into `sys.modules` under its tag, so tests would otherwise
import another checkout's copy of the service they claim to test.
"""

import logging
import re
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import requests
import urllib3.util.connection
from requests import PreparedRequest
from requests.adapters import HTTPAdapter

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
