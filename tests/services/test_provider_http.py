from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from downstream.downloader.core.manifests import MissingLanguageError
from downstream.downloader.core.session import MaxRetriesError

from downstream.services._common.provider_http import (
    ProviderRequestError,
    ProviderTransportError,
    ProviderUnavailableError,
    clone_session,
    load_manifest,
    load_manifest_tracks,
    manifest_tracks,
    poll_request,
    raise_if_outage,
    request,
)


SECRET_URL = "https://auth.example.test/api/secret?token=super-secret-token"


class StubResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code


class RequestOnlySession:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def request(self, method: str, url: str, **kwargs: object) -> Any:
        self.calls.append((method, url, dict(kwargs)))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class VerbSession:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> Any:
        self.calls.append(("POST", url, dict(kwargs)))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_exception_hierarchy_is_separate_from_value_error() -> None:
    unavailable = ProviderUnavailableError("Demo catalogue is temporarily unavailable (Timeout)")
    transport = ProviderTransportError("Demo catalogue failed (ProxyError)")

    assert isinstance(unavailable, ProviderRequestError)
    assert isinstance(unavailable, RuntimeError)
    assert not isinstance(unavailable, ValueError)
    assert not isinstance(unavailable, ProviderTransportError)
    assert unavailable.retryable is True
    assert unavailable.api_error_code == "SERVICE_UNAVAILABLE"

    assert isinstance(transport, ProviderRequestError)
    assert isinstance(transport, RuntimeError)
    assert not isinstance(transport, ValueError)
    assert not isinstance(transport, ProviderUnavailableError)
    assert transport.retryable is False


def test_request_dispatches_verb_methods_and_falls_back_to_request() -> None:
    verb_session = VerbSession(StubResponse(200))
    resp1 = request(verb_session, "POST", "https://example.test/a", service="Demo", operation="listing", timeout=10)
    assert resp1.status_code == 200
    assert verb_session.calls == [("POST", "https://example.test/a", {"timeout": 10})]

    req_session = RequestOnlySession(StubResponse(201))
    resp2 = request(req_session, "POST", "https://example.test/b", service="Demo", operation="listing", timeout=5)
    assert resp2.status_code == 201
    assert req_session.calls == [("POST", "https://example.test/b", {"timeout": 5})]


@pytest.mark.parametrize(
    "error",
    [
        requests.Timeout(f"Read timed out for {SECRET_URL}"),
        requests.ConnectionError(f"Failed connecting to {SECRET_URL}"),
        requests.exceptions.RetryError(f"max retries exceeded for {SECRET_URL}"),
        requests.exceptions.ChunkedEncodingError(f"Connection broken for {SECRET_URL}"),
        requests.RequestException(f"Request error for {SECRET_URL}"),
    ],
    ids=["timeout", "connection", "retry", "chunked", "generic"],
)
def test_request_maps_transient_transport_errors_to_retryable_redacted_outage(
    error: requests.RequestException,
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    session = RequestOnlySession(error)

    with pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as raised:
        request(session, "GET", SECRET_URL, service="Demo", operation="account renewal")

    message = str(raised.value)
    assert "super-secret-token" not in message
    assert "auth.example.test" not in message
    assert type(error).__name__ in message
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_request_maps_proxy_error_to_transport_error_preserving_proxy_marker() -> None:
    session = RequestOnlySession(requests.exceptions.ProxyError(f"Cannot connect to proxy for {SECRET_URL}"))

    with pytest.raises(ProviderTransportError, match=r"ProxyError") as raised:
        request(session, "GET", SECRET_URL, service="Demo", operation="account renewal")

    message = str(raised.value)
    assert "temporarily unavailable" not in message.lower()
    assert "super-secret-token" not in message
    assert "auth.example.test" not in message
    assert raised.value.api_error_code == "INVALID_PROXY"


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.SSLError(f"cert verify failed for {SECRET_URL}"),
        requests.exceptions.InvalidURL(f"bad url {SECRET_URL}"),
        requests.exceptions.InvalidSchema(f"bad schema {SECRET_URL}"),
        requests.exceptions.MissingSchema(f"missing schema {SECRET_URL}"),
        requests.exceptions.URLRequired(f"missing url {SECRET_URL}"),
        requests.exceptions.TooManyRedirects(f"too many redirects for {SECRET_URL}"),
    ],
    ids=["ssl", "invalid-url", "invalid-schema", "missing-schema", "url-required", "redirects"],
)
def test_request_maps_permanent_transport_errors_to_non_retryable_redacted_error(
    error: requests.RequestException,
) -> None:
    session = RequestOnlySession(error)

    with pytest.raises(ProviderTransportError) as raised:
        request(session, "GET", SECRET_URL, service="Demo", operation="account renewal")

    message = str(raised.value)
    assert type(error).__name__ in message
    assert "temporarily unavailable" not in message.lower()
    assert "super-secret-token" not in message
    assert "auth.example.test" not in message


def test_request_maps_rnet_max_retries_proxy_tunnel_and_outage_separately(
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    # A proxy/tunnel mention after '", source: ' is a proxy failure and must expose ProxyError.
    tunnel_cause = RuntimeError(
        f'is_connect error: wreq::Error {{ kind: Request, url: "{SECRET_URL}", '
        'source: crate::util::client::Error(Connect, "unsuccessful tunnel") }'
    )
    tunnel_error = MaxRetriesError("Max retries exceeded", cause=tunnel_cause)
    with pytest.raises(ProviderTransportError, match="ProxyError") as raised_proxy:
        request(RequestOnlySession(tunnel_error), "POST", SECRET_URL, service="Binge", operation="request")
    assert "super-secret-token" not in str(raised_proxy.value)
    assert "temporarily unavailable" not in str(raised_proxy.value).lower()
    assert raised_proxy.value.api_error_code == "INVALID_PROXY"

    # Mentioning "proxy" or "tls" in the URL itself (before '", source: ') must NOT be misclassified.
    proxy_url = "https://proxy-tls-edge.example.test/v5/Playback?token=secret"
    outage_cause = RuntimeError(
        f'is_connect error: wreq::Error {{ kind: Request, url: "{proxy_url}", '
        'source: crate::util::client::Error(Connect, ConnectError("tcp connect error", Os { code: 61 })) }'
    )
    outage_error = MaxRetriesError("Max retries exceeded", cause=outage_cause)
    with pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as raised_outage:
        request(RequestOnlySession(outage_error), "POST", proxy_url, service="Binge", operation="request")
    assert "proxy-tls-edge.example.test" not in str(raised_outage.value)
    assert "secret" not in str(raised_outage.value)
    assert_retryable_outage(raised_outage.value)

    # A TLS/certificate failure after '", source: ' is permanent and must fail fast as ProviderTransportError.
    tls_cause = RuntimeError(
        f'is_connect error: wreq::Error {{ kind: Request, url: "{SECRET_URL}", '
        "source: crate::util::client::Error(Connect, Custom { kind: Other, error: Error { cause: Some(Ssl("
        'ErrorStack([Error { library: "SSL routines", reason: "CERTIFICATE_VERIFY_FAILED" }]))) } }) }'
    )
    tls_error = MaxRetriesError("Max retries exceeded", cause=tls_cause)
    with pytest.raises(ProviderTransportError, match="SSLError") as raised_tls:
        request(RequestOnlySession(tls_error), "POST", SECRET_URL, service="Binge", operation="request")
    assert "super-secret-token" not in str(raised_tls.value)
    assert "auth.example.test" not in str(raised_tls.value)
    assert "temporarily unavailable" not in str(raised_tls.value).lower()

    # A socket reset during TLS handshake is transient and must remain a retryable ProviderUnavailableError.
    reset_cause = RuntimeError(
        f'is_connect error: wreq::Error {{ kind: Request, url: "{SECRET_URL}", '
        "source: crate::util::client::Error(Connect, Custom { kind: ConnectionReset, "
        'error: "tls handshake eof: connection reset by peer" }) }'
    )
    reset_error = MaxRetriesError("Max retries exceeded", cause=reset_cause)
    with pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as raised_reset:
        request(RequestOnlySession(reset_error), "POST", SECRET_URL, service="Binge", operation="request")
    assert "super-secret-token" not in str(raised_reset.value)
    assert "auth.example.test" not in str(raised_reset.value)
    assert_retryable_outage(raised_reset.value)


def test_request_raise_on_outage_and_raise_if_outage(
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    assert (
        request(
            RequestOnlySession(StubResponse(503)), "GET", SECRET_URL, service="Demo", operation="catalogue"
        ).status_code
        == 503
    )

    for status_code in (429, 503):
        with pytest.raises(ProviderUnavailableError, match=f"HTTP {status_code}") as raised:
            request(
                RequestOnlySession(StubResponse(status_code)),
                "GET",
                SECRET_URL,
                service="Demo",
                operation="catalogue",
                raise_on_outage=True,
            )
        assert_retryable_outage(raised.value)

    # Non-outage 4xx is left to the caller even when raise_on_outage=True.
    assert (
        request(
            RequestOnlySession(StubResponse(401)),
            "GET",
            SECRET_URL,
            service="Demo",
            operation="catalogue",
            raise_on_outage=True,
        ).status_code
        == 401
    )

    raise_if_outage(StubResponse(404), service="Demo", operation="catalogue")
    for status_code in (429, 502):
        with pytest.raises(ProviderUnavailableError, match=f"HTTP {status_code}") as raised_outage:
            raise_if_outage(StubResponse(status_code), service="Demo", operation="catalogue")
        assert_retryable_outage(raised_outage.value)


@pytest.mark.parametrize(
    "outcome",
    [
        requests.Timeout("timed out"),
        requests.ConnectionError("reset"),
        requests.exceptions.RetryError("retries"),
        requests.exceptions.ChunkedEncodingError("chunked"),
        StubResponse(408),
        StubResponse(425),
        StubResponse(429),
        StubResponse(500),
        StubResponse(503),
    ],
)
def test_poll_request_returns_none_on_transient_errors_and_statuses(outcome: Any) -> None:
    assert (
        poll_request(RequestOnlySession(outcome), "GET", SECRET_URL, service="Demo", operation="pairing poll") is None
    )


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.SSLError("cert failed"),
        requests.exceptions.ProxyError("proxy failed"),
        requests.exceptions.InvalidURL("bad url"),
        requests.exceptions.TooManyRedirects("loop"),
    ],
)
def test_poll_request_fails_fast_on_permanent_transport_errors(error: requests.RequestException) -> None:
    with pytest.raises(ProviderTransportError):
        poll_request(RequestOnlySession(error), "GET", SECRET_URL, service="Demo", operation="pairing poll")


@pytest.mark.parametrize("status_code", [200, 202, 204, 400, 401, 403, 404])
def test_poll_request_returns_non_transient_responses_for_provider_handling(status_code: int) -> None:
    response = poll_request(
        RequestOnlySession(StubResponse(status_code)),
        "GET",
        SECRET_URL,
        service="Demo",
        operation="pairing poll",
    )
    assert response is not None
    assert response.status_code == status_code


def test_clone_session_copies_proxies_trust_env_verify_and_optional_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    source = requests.Session()
    source.proxies = {"https": "http://proxy.internal:8080"}
    source.trust_env = False
    source.verify = "/etc/ssl/custom-ca.pem"
    source.headers["X-Source"] = "original"

    cloned = clone_session(source, headers={"User-Agent": "Demo/1.0"})

    assert cloned is not source
    assert cloned.proxies == {"https": "http://proxy.internal:8080"}
    assert cloned.trust_env is False
    assert cloned.verify == "/etc/ssl/custom-ca.pem"
    assert cloned.headers["User-Agent"] == "Demo/1.0"
    assert "X-Source" not in cloned.headers
    # Detached copy: mutating cloned proxies does not leak back to source.
    cloned.proxies["http"] = "http://other:3128"
    assert "http" not in source.proxies

    # Non-requests sessions (e.g. RnetSession or minimal stubs) default trust_env to False
    # and preserve env CA bundles just like downstream.downloader.core.utils.run_proxy.pin().
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/env-ca.pem")
    rnet_like = SimpleNamespace(proxies={"https": "socks5h://127.0.0.1:1080"})
    cloned_rnet = clone_session(rnet_like)
    assert cloned_rnet.proxies == {"https": "socks5h://127.0.0.1:1080"}
    assert cloned_rnet.trust_env is False
    assert cloned_rnet.verify == "/etc/ssl/env-ca.pem"

    # Disabled TLS verification on the source session must never be silently inherited.
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    insecure_source = requests.Session()
    insecure_source.verify = False
    assert clone_session(insecure_source).verify is True


def test_clone_session_mounts_default_timeout_adapters() -> None:
    from downstream.downloader.core.session import TimeoutHTTPAdapter

    cloned = clone_session(requests.Session())

    assert isinstance(cloned.get_adapter("https://example.test"), TimeoutHTTPAdapter)
    assert isinstance(cloned.get_adapter("http://example.test"), TimeoutHTTPAdapter)


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_request_extracts_status_from_urllib3_retry_error_without_leaking_url(
    status_code: int,
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    error = requests.exceptions.RetryError(
        "HTTPSConnectionPool(host='provider.example.test', port=443): Max retries exceeded with url: "
        f"/auth/token?sig=private-marker (Caused by ResponseError('too many {status_code} error responses'))"
    )
    with pytest.raises(ProviderUnavailableError, match=f"HTTP {status_code}") as raised:
        request(
            RequestOnlySession(error),
            "GET",
            SECRET_URL,
            service="Demo",
            operation="account check",
        )

    assert "private-marker" not in str(raised.value)
    assert "provider.example.test" not in str(raised.value)
    assert_retryable_outage(raised.value)


@pytest.mark.parametrize("status_code", [408, 425, 429])
def test_classify_error_treats_transient_http_errors_as_retryable_outage(
    status_code: int,
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    from downstream.services._common.provider_http import classify_error

    error = requests.HTTPError(f"{status_code} Error for https://provider.example.test/api?token=private-marker")
    error.response = StubResponse(status_code)

    classified = classify_error(error, service="Demo", operation="show catalogue")

    assert isinstance(classified, ProviderUnavailableError)
    assert str(classified) == f"Demo show catalogue is temporarily unavailable (HTTP {status_code})"
    assert_retryable_outage(classified)
    assert poll_request(RequestOnlySession(error), "GET", SECRET_URL, service="Demo", operation="pairing poll") is None


@pytest.mark.parametrize("stage", ["from_url", "to_tracks"])
@pytest.mark.parametrize("parser_error", [ValueError, SyntaxError])
def test_load_manifest_tracks_redacts_parser_errors_without_chaining(
    parser_error: type[Exception],
    stage: str,
) -> None:
    class FakeManifest:
        def to_tracks(self, *, language: object) -> object:
            raise parser_error(f"cannot parse {SECRET_URL} for {language}")

    class DASH:
        @staticmethod
        def from_url(*, url: str, session: object) -> FakeManifest:
            if stage == "from_url":
                raise parser_error(f"cannot parse {url}")
            return FakeManifest()

    with pytest.raises(
        ValueError, match=rf"^Demo returned an invalid DASH manifest \({parser_error.__name__}\)$"
    ) as raised:
        load_manifest_tracks(DASH, SECRET_URL, session=object(), service="Demo", language="en")

    assert "super-secret-token" not in str(raised.value)
    assert "auth.example.test" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_load_manifest_classifies_transport_errors_without_leaking_url(
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    class HLS:
        @staticmethod
        def from_url(*, url: str, session: object) -> object:
            raise requests.ConnectionError(f"GET {url} failed")

    with pytest.raises(ProviderUnavailableError, match="Demo HLS manifest request") as raised:
        load_manifest(HLS, SECRET_URL, session=object(), service="Demo")

    assert "super-secret-token" not in str(raised.value)
    assert "auth.example.test" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_manifest_tracks_preserves_missing_language_error() -> None:
    class FakeManifest:
        def to_tracks(self, *, language: object) -> object:
            raise MissingLanguageError("fallback language required")

    with pytest.raises(MissingLanguageError, match="fallback language required"):
        manifest_tracks(FakeManifest(), service="Demo", language=None, kind="DASH")


def test_load_manifest_classifies_attached_http_status_on_connection_error(
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    class DASH:
        @staticmethod
        def from_url(*, url: str, session: object) -> object:
            raise requests.ConnectionError(f"GET {url} failed", response=StubResponse(404))

    with pytest.raises(ProviderTransportError, match=r"^Demo DASH manifest request failed \(HTTP 404\)$") as refused:
        load_manifest(DASH, SECRET_URL, session=object(), service="Demo")

    assert "super-secret-token" not in str(refused.value)
    assert refused.value.retryable is False

    class DASHOutage:
        @staticmethod
        def from_url(*, url: str, session: object) -> object:
            raise requests.ConnectionError(f"GET {url} failed", response=StubResponse(503))

    with pytest.raises(
        ProviderUnavailableError, match=r"^Demo DASH manifest request is temporarily unavailable \(HTTP 503\)$"
    ) as outage:
        load_manifest(DASHOutage, SECRET_URL, session=object(), service="Demo", kind="DASH")

    assert "super-secret-token" not in str(outage.value)
    assert_retryable_outage(outage.value)
