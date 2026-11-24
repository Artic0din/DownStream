"""Shared URL-redacting HTTP transport, outage classification, and session cloning.

Every provider in Molt shares the same Unshackle API and Unshacklarr error-sorting
invariants: request URLs (which carry signed tokens or pairing codes) must never
leak into exception text, dead proxies must keep ``ProxyError`` visible so the
scheduler rotates them, TLS/URL faults must fail fast, and transient network or
5xx outages must read as retryable without tripping sign-in detection.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

import requests
from unshackle.core.session import MaxRetriesError, failure_reason


__all__ = [
    "ProviderRequestError",
    "ProviderTransportError",
    "ProviderUnavailableError",
    "classify_error",
    "clone_session",
    "poll_request",
    "raise_if_outage",
    "request",
]

_TRANSIENT_POLL_STATUSES = frozenset({408, 425, 429})
_VERB_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"})
_RETRY_STATUS_RE = re.compile(r"too many (\d{3}) error responses")
_PERMANENT_REQUEST_ERRORS = (
    requests.exceptions.SSLError,
    requests.exceptions.InvalidURL,
    requests.exceptions.InvalidSchema,
    requests.exceptions.MissingSchema,
    requests.exceptions.URLRequired,
    requests.exceptions.TooManyRedirects,
)


class ProviderRequestError(RuntimeError):
    """Base class for redacted transport and outage failures from provider HTTP calls.

    Unshackle currently classifies errors by exception text; ``retryable`` and
    ``api_error_code`` are declarative metadata kept ready for a future core hook.
    """

    retryable: bool = False
    api_error_code: str = "SERVICE_ERROR"

    def __init__(self, message: str, *, api_error_code: str | None = None) -> None:
        super().__init__(message)
        if api_error_code is not None:
            self.api_error_code = api_error_code


class ProviderUnavailableError(ProviderRequestError):
    """A transient network or 5xx upstream failure that callers should retry."""

    retryable = True
    api_error_code = "SERVICE_UNAVAILABLE"


class ProviderTransportError(ProviderRequestError):
    """A non-retryable proxy, TLS, or malformed-URL transport fault."""

    retryable = False
    api_error_code = "SERVICE_ERROR"


def _rnet_source_diagnosis(error: BaseException) -> str:
    # rnet reports proxy and TLS causes only after '", source: ' (never inspect the URL before that marker).
    return str(error.__cause__ or error).partition('", source: ')[2].lower()


def _is_rnet_proxy_failure(error: BaseException) -> bool:
    diagnosis = _rnet_source_diagnosis(error)
    return "tunnel" in diagnosis or "proxy" in diagnosis


_PERMANENT_RNET_TLS_MARKERS = (
    "certificate verify failed",
    "certificate verification failed",
    "invalid peer certificate",
    "self signed certificate",
    "self-signed certificate",
    "certificate has expired",
    "certificate expired",
    "certificate is not yet valid",
    "unable to get local issuer certificate",
    "hostname mismatch",
    "wrong version number",
    "unsupported protocol",
    "alert protocol version",
    "no shared cipher",
)


def _is_rnet_tls_failure(error: BaseException) -> bool:
    diagnosis = _rnet_source_diagnosis(error).replace("_", " ")
    # A TLS handshake can fail because the peer reset the socket, not because TLS is misconfigured.
    return any(marker in diagnosis for marker in _PERMANENT_RNET_TLS_MARKERS)


def classify_error(error: BaseException, *, service: str, operation: str) -> ProviderRequestError:
    """Classify a requests or rnet transport exception without leaking its URL."""
    if isinstance(error, requests.exceptions.ProxyError) or (
        isinstance(error, MaxRetriesError) and _is_rnet_proxy_failure(error)
    ):
        return ProviderTransportError(
            f"{service} {operation} failed (ProxyError)",
            api_error_code="INVALID_PROXY",
        )
    if isinstance(error, _PERMANENT_REQUEST_ERRORS):
        return ProviderTransportError(f"{service} {operation} failed ({type(error).__name__})")
    if isinstance(error, MaxRetriesError) and _is_rnet_tls_failure(error):
        return ProviderTransportError(f"{service} {operation} failed (SSLError)")
    if isinstance(error, requests.HTTPError):
        response = getattr(error, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            if status_code in _TRANSIENT_POLL_STATUSES or status_code >= 500:
                return ProviderUnavailableError(
                    f"{service} {operation} is temporarily unavailable (HTTP {status_code})"
                )
            return ProviderTransportError(f"{service} {operation} failed (HTTP {status_code})")
    if isinstance(error, requests.exceptions.RetryError):
        match = _RETRY_STATUS_RE.search(str(error))
        if match is not None:
            return ProviderUnavailableError(f"{service} {operation} is temporarily unavailable (HTTP {match.group(1)})")
    if isinstance(error, MaxRetriesError):
        return ProviderUnavailableError(f"{service} {operation} is temporarily unavailable ({failure_reason(error)})")
    return ProviderUnavailableError(f"{service} {operation} is temporarily unavailable ({type(error).__name__})")


def _send(session: Any, method: str, url: str, kwargs: dict[str, object]) -> Any:
    upper = method.upper()
    if upper in _VERB_METHODS:
        verb = getattr(session, upper.lower(), None)
        if callable(verb):
            return verb(url, **kwargs)
    return session.request(upper, url, **kwargs)


def raise_if_outage(response: Any, *, service: str, operation: str) -> None:
    """Raise a redacted retryable outage error when an upstream response is 429 or 5xx."""
    status_code = response.status_code
    if status_code == 429 or status_code >= 500:
        raise ProviderUnavailableError(f"{service} {operation} is temporarily unavailable (HTTP {status_code})")


def request(
    session: Any,
    method: str,
    url: str,
    *,
    service: str,
    operation: str,
    raise_on_outage: bool = False,
    **kwargs: object,
) -> Any:
    """Send one HTTP request with URL-redacted proxy, TLS, and outage errors."""
    classified: ProviderRequestError | None = None
    try:
        response = _send(session, method, url, kwargs)
    except (requests.RequestException, MaxRetriesError) as error:
        classified = classify_error(error, service=service, operation=operation)
    if classified is not None:
        # Raise outside the except block so neither __cause__ nor __context__ retains the raw URL.
        raise classified
    if raise_on_outage:
        raise_if_outage(response, service=service, operation=operation)
    return response


def poll_request(
    session: Any,
    method: str,
    url: str,
    *,
    service: str,
    operation: str,
    **kwargs: object,
) -> Any | None:
    """Send one pairing-poll request: return None on transient faults, fail fast on TLS/proxy."""
    try:
        response = request(session, method, url, service=service, operation=operation, **kwargs)
    except ProviderUnavailableError:
        return None
    if response.status_code in _TRANSIENT_POLL_STATUSES or response.status_code >= 500:
        return None
    return response


def clone_session(source: Any, *, headers: Mapping[str, str] | None = None) -> requests.Session:
    """Return a fresh requests.Session inheriting proxy, trust_env, and CA verify settings."""
    cloned = requests.Session()
    proxies = getattr(source, "proxies", None)
    if isinstance(proxies, Mapping):
        cloned.proxies.update(proxies)
    cloned.trust_env = bool(getattr(source, "trust_env", False))
    verify = getattr(source, "verify", None)
    if verify:
        cloned.verify = verify
    if cloned.trust_env is False and getattr(cloned, "verify", None) is True:
        cloned.verify = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True
    if headers:
        cloned.headers.update(headers)
    return cloned
