import json
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
import requests
from requests import ConnectionError as RequestsConnectionError
from requests import ConnectTimeout, ReadTimeout
from requests.cookies import RequestsCookieJar
from requests.exceptions import ProxyError, SSLError
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge

from downstream.services._common.provider_http import ProviderTransportError
from downstream.services.SBS import SBS, TransientSessionError
from downstream.services.SBS.pairing import DevicePairing, PairedSession
from downstream.services._common.session_files import SessionStore

PENDING_BODY = {"message": "authorization pending", "detail": "authorization_pending", "code": "400"}


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: object,
        *,
        refresh_cookie: str | None = None,
        refresh_cookie_domain: str = ".sbs.com.au",
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.refresh_cookie = refresh_cookie
        self.refresh_cookie_domain = refresh_cookie_domain

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.cookies = RequestsCookieJar()
        self.proxies: dict[str, str] = {}
        self.trust_env = False

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        response = self.responses.pop(0)
        if response.refresh_cookie is not None:
            self.cookies.set(
                "auth.refresh-token",
                response.refresh_cookie,
                domain=response.refresh_cookie_domain,
                path="/",
                secure=True,
            )
        return response


def paired_payload() -> dict[str, object]:
    return {
        "accessToken": "paired-access",
        "expiresIn": 3600,
    }


def service_with_session(session_file: Path, *responses: FakeResponse) -> SBS:
    service = object.__new__(SBS)
    service.config = {
        "auth_api_key": "tv-api-key",
        "session_file": str(session_file),
    }
    service.session = FakeSession(*responses)
    service.ctx = SimpleNamespace()
    service._access_token_expires_at = 0
    service.access_token = None
    return service


def write_session(
    path: Path,
    *,
    expires_at: int,
    access_token: str = "saved-access",
    refresh_cookie_domain: str = ".sbs.com.au",
) -> None:
    path.write_text(
        json.dumps(
            {
                "access_token": access_token,
                "cookies": [
                    {
                        "domain": refresh_cookie_domain,
                        "domain_specified": True,
                        "expires": None,
                        "name": "auth.refresh-token",
                        "path": "/",
                        "secure": True,
                        "value": "saved-refresh",
                    }
                ],
                "expires_at": expires_at,
                "id_token": "saved-id",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )
    path.chmod(0o600)


def saved_cookie(*, domain: str = ".sbs.com.au", name: str = "auth.refresh-token") -> dict[str, object]:
    return {
        "domain": domain,
        "domain_specified": True,
        "expires": None,
        "name": name,
        "path": "/",
        "secure": True,
        "value": "saved-refresh",
    }


def test_device_pairing_starts_the_current_tv_link_flow() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {
                "deviceCode": "device-code",
                "expiresIn": 1800,
                "interval": 5,
                "qrCodeURI": "https://myaccount.sbs.com.au/connect?code=ABCDE",
                "userCode": "ABCDE",
                "verifyURI": "sbs.com.au/connect",
            },
        )
    )
    pairing = DevicePairing(
        session,
        api_key="tv-api-key",
        device_name="DownStream",
    )

    pairing.start()

    assert pairing.code == "ABCDE"
    assert pairing.approval_url == "https://sbs.com.au/connect"
    assert pairing.interval == 5
    assert pairing.expires_in == 1800
    assert session.calls == [
        (
            "POST",
            "https://auth.sbs.com.au/device/link",
            {
                "headers": {
                    "accept-language": "en",
                    "Content-Type": "application/json",
                    "x-api-key": "tv-api-key",
                },
                "json": {"deviceName": "DownStream"},
                "timeout": 10,
            },
        )
    ]


def test_device_pairing_treats_an_unapproved_code_as_pending() -> None:
    pairing = DevicePairing(
        FakeSession(FakeResponse(400, PENDING_BODY)),
        api_key="tv-api-key",
        device_name="DownStream",
    )
    pairing.device_code = "device-code"

    assert pairing.poll() is None


@pytest.mark.parametrize("refresh_cookie_domain", ["auth.sbs.com.au", ".sbs.com.au"])
def test_device_pairing_adopts_tokens_and_the_domain_refresh_cookie(refresh_cookie_domain: str) -> None:
    session = FakeSession(
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="paired-refresh",
            refresh_cookie_domain=refresh_cookie_domain,
        )
    )
    pairing = DevicePairing(
        session,
        api_key="tv-api-key",
        device_name="DownStream",
    )
    pairing.device_code = "device-code"

    paired = pairing.poll()

    assert paired == PairedSession(
        access_token="paired-access",
        expires_in=3600,
        cookies=[
            {
                "domain": refresh_cookie_domain,
                "domain_specified": True,
                "expires": None,
                "name": "auth.refresh-token",
                "path": "/",
                "secure": True,
                "value": "paired-refresh",
            }
        ],
    )


def test_sbs_declares_pairing_and_requires_authentication() -> None:
    assert SBS.AUTH_METHODS == ("pairing",)
    assert SBS.ANONYMOUS_SEARCH is False


@pytest.mark.parametrize("refresh_cookie_domain", ["auth.sbs.com.au", ".sbs.com.au"])
def test_authenticate_reuses_an_unexpired_private_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh_cookie_domain: str,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(
        session_file,
        expires_at=2_000_000_000,
        refresh_cookie_domain=refresh_cookie_domain,
    )
    service = service_with_session(session_file)
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)

    service.authenticate()

    assert service.access_token == "saved-access"
    assert service.session.calls == []


def test_session_lock_waits_for_the_active_pairing_owner(tmp_path: Path) -> None:
    session_file = tmp_path / "sbs-session.json"
    store = SessionStore.for_path(session_file, provider="SBS")
    started = Event()
    acquired = Event()
    errors: list[BaseException] = []

    def wait_for_lock() -> None:
        started.set()
        try:
            with store.lock():
                acquired.set()
        except BaseException as error:
            errors.append(error)

    with store.lock():
        waiter = Thread(target=wait_for_lock)
        waiter.start()
        assert started.wait(timeout=1)
        assert not acquired.wait(timeout=0.1)
        assert waiter.is_alive()

    waiter.join(timeout=1)
    assert acquired.is_set()
    assert errors == []


def test_authenticate_refreshes_and_persists_an_expired_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(
        session_file,
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="rotated-refresh",
            refresh_cookie_domain="auth.sbs.com.au",
        ),
    )
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)

    service.authenticate()

    state = json.loads(session_file.read_text())
    assert service.access_token == "paired-access"
    assert state["access_token"] == "paired-access"
    assert state["expires_at"] == 1_900_003_600
    assert state["cookies"][0]["value"] == "rotated-refresh"
    assert [(cookie.domain, cookie.value) for cookie in service.session.cookies] == [
        ("auth.sbs.com.au", "rotated-refresh")
    ]
    assert service.session.calls[0][1] == "https://auth.sbs.com.au/refresh"
    assert service.session.calls[0][2]["json"] == {
        "deviceName": "DownStream",
        "refreshTokenInBody": False,
    }


def test_long_job_refreshes_a_saved_token_before_the_next_playback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1_061)
    service = service_with_session(
        session_file,
        FakeResponse(200, paired_payload(), refresh_cookie="rotated-refresh"),
    )
    now = [1_000]
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: now[0])
    service.authenticate()
    now[0] = 1_002

    assert service._ensure_fresh_access_token() is True

    assert service.access_token == "paired-access"
    assert json.loads(session_file.read_text())["expires_at"] == 4_602


def test_forced_repair_adopts_a_fresh_token_saved_by_another_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=5_000, access_token="other-job-access")
    service = service_with_session(session_file)
    service.access_token = "rejected-access"
    service._access_token_expires_at = 5_000
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_000)

    service._ensure_fresh_access_token(force=True)

    assert service.access_token == "other-job-access"
    assert service.session.calls == []


def test_refresh_rejects_a_non_positive_expiry(tmp_path: Path) -> None:
    payload = paired_payload()
    payload["expiresIn"] = 0
    service = service_with_session(
        tmp_path / "sbs-session.json",
        FakeResponse(200, payload, refresh_cookie="rotated-refresh"),
    )
    service.session.cookies.set(
        "auth.refresh-token",
        "saved-refresh",
        domain=".sbs.com.au",
        path="/",
        secure=True,
    )

    with pytest.raises(ValueError, match="invalid access token expiry"):
        service._refresh_paired_session()


@pytest.mark.parametrize("pairing_clock", ["downstream.services.SBS.pairing"], indirect=True)
@pytest.mark.parametrize("duration", [1800, 10**30], ids=["valid", "overflow"])
def test_authenticate_repairs_a_revoked_session_with_pairing(
    pairing_clock: datetime,
    duration: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(
        session_file,
        FakeResponse(400, {"message": "Invalid refresh token"}),
        FakeResponse(
            200,
            {
                "deviceCode": "device-code",
                "expiresIn": duration,
                "interval": 5,
                "qrCodeURI": "https://myaccount.sbs.com.au/connect?code=ABCDE",
                "userCode": "ABCDE",
                "verifyURI": "sbs.com.au/connect",
            },
        ),
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="replacement-refresh",
            refresh_cookie_domain="auth.sbs.com.au",
        ),
    )
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)
    service.observe_authentication = authentication_observations.append

    def approve(message, check, *, timeout, interval, url=None, code=None, expires_at=None):
        assert (url, code) == ("https://sbs.com.au/connect", "ABCDE")
        assert expires_at == pairing_clock + timedelta(seconds=duration)
        assert "device-code" not in message
        return check()

    monkeypatch.setattr(service, "wait_for_approval", approve)

    if duration != 1800:
        with pytest.raises(ValueError, match=r"SBS returned invalid pairing expiry"):
            service.authenticate()
        return
    service.authenticate()
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "renewing",
        "session_rejected",
        "repairing",
        "authenticated",
    ]

    state = json.loads(session_file.read_text())
    assert service.access_token == "paired-access"
    assert state["cookies"][0]["value"] == "replacement-refresh"


def test_authenticate_keeps_a_still_valid_token_during_a_refresh_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1_900_000_030)
    service = service_with_session(session_file, FakeResponse(503, {"message": "Unavailable"}))
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))

    service.authenticate()

    assert service.access_token == "saved-access"


def test_authenticate_does_not_pair_during_an_outage_after_the_token_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(session_file, FakeResponse(503, {"message": "Unavailable"}))
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))

    with pytest.raises(TransientSessionError, match=r"temporarily unavailable \(HTTP 503\)"):
        service.authenticate()


def test_authenticate_rejects_an_insecure_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=2_000_000_000)
    session_file.chmod(0o644)
    service = service_with_session(session_file)

    with pytest.raises(ValueError, match="regular owner-only file"):
        service.authenticate()


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = service_with_session(tmp_path / "sbs.json")
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []


def pairing_with(session: FakeSession) -> DevicePairing:
    pairing = DevicePairing(
        session,
        api_key="tv-api-key",
        device_name="DownStream",
    )
    pairing.device_code = "device-code"
    return pairing


def link_payload(verify_uri: str) -> dict[str, object]:
    return {
        "deviceCode": "device-code",
        "expiresIn": 1800,
        "interval": 5,
        "userCode": "ABCDE",
        "verifyURI": verify_uri,
    }


@pytest.mark.parametrize(
    "verify_uri",
    [
        "https://evil.example/connect",
        "https://sbs.com.au.evil.example/connect",
        "http://sbs.com.au/connect",
        "https://user:secret@sbs.com.au/connect",
    ],
)
def test_pairing_refuses_an_approval_url_outside_the_sbs_hosts(verify_uri: str) -> None:
    pairing = pairing_with(FakeSession(FakeResponse(200, link_payload(verify_uri))))

    with pytest.raises(ValueError, match="SBS approval URL is invalid") as raised:
        pairing.start()

    assert "evil" not in str(raised.value)
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize(
    ("verify_uri", "approval_url"),
    [
        ("myaccount.sbs.com.au/connect", "https://myaccount.sbs.com.au/connect"),
        ("https://www.sbs.com.au/connect", "https://www.sbs.com.au/connect"),
    ],
)
def test_pairing_accepts_the_sbs_approval_hosts(verify_uri: str, approval_url: str) -> None:
    pairing = pairing_with(FakeSession(FakeResponse(200, link_payload(verify_uri))))

    pairing.start()

    assert pairing.approval_url == approval_url


@pytest.mark.parametrize("cookie_count", [0, 2])
def test_pairing_needs_exactly_one_refresh_cookie(cookie_count: int) -> None:
    session = FakeSession(FakeResponse(200, paired_payload()))
    for domain in ("auth.sbs.com.au", ".sbs.com.au")[:cookie_count]:
        session.cookies.set("auth.refresh-token", f"refresh-{domain}", domain=domain, path="/", secure=True)

    with pytest.raises(ValueError, match="without one domain-scoped refresh cookie"):
        pairing_with(session).poll()


def test_pairing_ignores_a_refresh_cookie_from_another_domain() -> None:
    session = FakeSession(FakeResponse(200, paired_payload()))
    session.cookies.set("auth.refresh-token", "foreign", domain="evil.example", path="/", secure=True)

    with pytest.raises(ValueError, match="without one domain-scoped refresh cookie"):
        pairing_with(session).poll()


@pytest.mark.parametrize("status", [401, 403, 404, 409, 428, 408, 425, 429, 500, 502, 503])
def test_pairing_keeps_polling_on_a_pending_or_transient_status(status: int) -> None:
    assert pairing_with(FakeSession(FakeResponse(status, {"message": "try later"}))).poll() is None


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, {"message": "invalid input", "detail": "invalid_input", "code": "400"}),
        (400, {"message": "missing device code", "detail": "missing_device_code"}),
        (400, {"message": "authorization pending"}),
    ],
)
def test_pairing_stops_on_a_rejected_400(status: int, body: object) -> None:
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        pairing_with(FakeSession(FakeResponse(status, body))).poll()


def test_pairing_stops_on_a_400_without_a_json_body() -> None:
    class NotJson(FakeResponse):
        def json(self) -> object:
            raise ValueError("not json")

    with pytest.raises(ValueError, match="HTTP 400"):
        pairing_with(FakeSession(NotJson(400, None))).poll()


class RaisingSession(FakeSession):
    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self.failure = failure

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        raise self.failure


@pytest.mark.parametrize(
    "failure",
    [ReadTimeout("timed out"), ConnectTimeout("timed out"), RequestsConnectionError("connection dropped")],
)
def test_pairing_keeps_polling_through_a_dropped_connection(failure: Exception) -> None:
    assert pairing_with(RaisingSession(failure)).poll() is None


@pytest.mark.parametrize("cookie_domain", ["evil.example", "sbs.com.au.evil.example"])
def test_saved_session_cookie_must_belong_to_the_sbs_domain(tmp_path: Path, cookie_domain: str) -> None:
    service = service_with_session(tmp_path / "sbs-session.json")

    with pytest.raises(ValueError, match="invalid domain"):
        service._install_cookies([saved_cookie(domain=cookie_domain)])

    assert list(service.session.cookies) == []


def test_saved_session_may_hold_only_the_refresh_cookie(tmp_path: Path) -> None:
    service = service_with_session(tmp_path / "sbs-session.json")

    with pytest.raises(ValueError, match="unexpected cookie"):
        service._install_cookies([saved_cookie(name="tracking")])

    assert list(service.session.cookies) == []


def test_pairing_without_an_api_key_names_the_setting(tmp_path: Path) -> None:
    service = service_with_session(tmp_path / "sbs-session.json")
    del service.config["auth_api_key"]

    with pytest.raises(ValueError, match=r"services\.SBS\.auth_api_key"):
        service._pair_interactively()


def test_refresh_without_an_api_key_names_the_setting(tmp_path: Path) -> None:
    service = service_with_session(tmp_path / "sbs-session.json")
    del service.config["auth_api_key"]
    service.session.cookies.set("auth.refresh-token", "saved-refresh", domain=".sbs.com.au", path="/", secure=True)

    with pytest.raises(ValueError, match=r"services\.SBS\.auth_api_key"):
        service._refresh_paired_session()


def test_refresh_does_not_store_an_id_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(
        session_file,
        FakeResponse(200, paired_payload(), refresh_cookie="rotated-refresh", refresh_cookie_domain="auth.sbs.com.au"),
    )
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)

    service.authenticate()

    state = json.loads(session_file.read_text())
    assert service.access_token == "paired-access"
    assert state["cookies"][0]["value"] == "rotated-refresh"
    assert "id_token" not in state


@pytest.mark.parametrize(
    "failure",
    [
        SSLError("certificate verify failed for https://auth.sbs.com.au/device/poll"),
        ProxyError("proxy refused https://auth.sbs.com.au/device/poll"),
    ],
)
def test_pairing_poll_surfaces_permanent_transport_failures(failure: Exception) -> None:
    with pytest.raises(ProviderTransportError, match="SBS pairing request failed") as raised:
        pairing_with(RaisingSession(failure)).poll()

    assert "auth.sbs.com.au" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_refresh_goes_to_the_sbs_auth_host_without_any_endpoint_setting(tmp_path: Path) -> None:
    service = service_with_session(tmp_path / "sbs-session.json", FakeResponse(400, {"message": "rejected"}))
    service.session.cookies.set("auth.refresh-token", "saved-refresh", domain=".sbs.com.au", path="/", secure=True)

    assert service._refresh_paired_session() is None

    assert service.session.calls[0][1] == "https://auth.sbs.com.au/refresh"


@pytest.mark.parametrize(
    "failure",
    [
        SSLError("certificate verify failed for https://auth.sbs.com.au/refresh"),
        ProxyError("proxy refused https://auth.sbs.com.au/refresh"),
    ],
    ids=["tls", "proxy"],
)
def test_refresh_surfaces_permanent_transport_failures_instead_of_a_temporary_outage(
    tmp_path: Path, failure: Exception
) -> None:
    service = service_with_session(tmp_path / "sbs-session.json")
    service.session = RaisingSession(failure)
    service.session.cookies.set("auth.refresh-token", "saved-refresh", domain=".sbs.com.au", path="/", secure=True)

    with pytest.raises(ProviderTransportError, match="SBS account renewal failed") as raised:
        service._refresh_paired_session()

    assert not isinstance(raised.value, TransientSessionError)
    assert "auth.sbs.com.au" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_refresh_still_treats_a_dropped_connection_as_temporary(tmp_path: Path) -> None:
    service = service_with_session(tmp_path / "sbs-session.json")
    service.session = RaisingSession(RequestsConnectionError("connection dropped"))
    service.session.cookies.set("auth.refresh-token", "saved-refresh", domain=".sbs.com.au", path="/", secure=True)

    with pytest.raises(TransientSessionError):
        service._refresh_paired_session()


def test_authenticate_fails_on_a_tls_error_even_with_an_unexpired_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A TLS or proxy fault is not a temporary outage, so the saved-token fallback does not apply.
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1_900_000_030)
    service = service_with_session(session_file)
    service.session = RaisingSession(SSLError("certificate verify failed for https://auth.sbs.com.au/refresh"))
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))

    with pytest.raises(ProviderTransportError, match="SBS account renewal failed") as raised:
        service.authenticate()

    assert not isinstance(raised.value, TransientSessionError)
    assert service.access_token is None


def test_authenticate_reports_a_tls_error_once_the_token_has_expired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(session_file)
    service.session = RaisingSession(SSLError("certificate verify failed for https://auth.sbs.com.au/refresh"))
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))

    with pytest.raises(ProviderTransportError, match="SBS account renewal failed") as raised:
        service.authenticate()

    assert not isinstance(raised.value, TransientSessionError)


def test_a_failed_session_store_warns_and_the_refreshed_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the refreshed token is already in memory; a disk error must not kill the run.
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    before = session_file.read_text()
    service = service_with_session(
        session_file,
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="rotated-refresh",
            refresh_cookie_domain="auth.sbs.com.au",
        ),
    )
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: 1_900_000_000)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="SBS")

    service.authenticate()

    assert service.access_token == "paired-access"
    warnings = [record.getMessage() for record in caplog.records if record.name == "SBS"]
    assert warnings == [
        "SBS session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert session_file.read_text() == before


def _fail_session_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)


def _record_refresh_cookies(service: SBS) -> list[set[str]]:
    seen: list[set[str]] = []
    post = service.session.post

    def spy(url: str, **kwargs: object) -> FakeResponse:
        seen.append({cookie.value for cookie in service.session.cookies})
        return post(url, **kwargs)

    service.session.post = spy
    return seen


def test_a_rotated_refresh_cookie_that_failed_to_save_is_used_for_the_next_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #369: the file still holds the spent cookie; the next renewal must not reinstall it over the rotated one.
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    payload = {"accessToken": "first-access", "expiresIn": 100}
    service = service_with_session(
        session_file,
        FakeResponse(200, payload, refresh_cookie="rotated-refresh", refresh_cookie_domain="auth.sbs.com.au"),
        FakeResponse(200, paired_payload(), refresh_cookie="third-refresh", refresh_cookie_domain="auth.sbs.com.au"),
    )
    seen = _record_refresh_cookies(service)
    now = [1_000]
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: now[0])
    _fail_session_writes(monkeypatch)

    service.authenticate()
    now[0] = 1_200
    service._ensure_fresh_access_token()

    assert seen == [{"saved-refresh"}, {"rotated-refresh"}]
    assert service.access_token == "paired-access"


def test_a_pairing_that_failed_to_save_is_renewed_from_the_run_cookie(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    service = service_with_session(session_file, FakeResponse(200, paired_payload(), refresh_cookie="renewed-refresh"))
    seen = _record_refresh_cookies(service)
    paired = PairedSession(
        access_token="first-access",
        expires_in=100,
        cookies=[{**saved_cookie(), "value": "paired-refresh"}],
    )
    now = [1_000]
    monkeypatch.setattr("downstream.services.SBS.time.time", lambda: now[0])
    monkeypatch.setattr(service, "_pair_interactively", lambda: paired)
    _fail_session_writes(monkeypatch)

    service.authenticate()
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))
    now[0] = 1_200
    service._ensure_fresh_access_token()

    assert seen == [{"paired-refresh"}]
    assert service.access_token == "paired-access"
