"""Direct unit tests for STAN.auth (StanSession) and STAN.session (StreamLease)."""

from __future__ import annotations

import base64
import gc
import json
import threading
import time
import weakref
from collections.abc import Callable
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any

import pytest
import requests
from service_helpers import StubHTTPAdapter, make_response
from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError
from downstream.services._common.session_files import SessionStore
from downstream.downloader.core.api.errors import APIErrorCode, categorize_exception
from downstream.downloader.core.authentication import AuthenticationObservation, AuthenticationState

from downstream.services.STAN import STAN, _weak_token_provider
from downstream.services.STAN.auth import SessionSnapshot, StanSession, StreamAllocation
from downstream.services.STAN.pairing import REQUEST_TIMEOUT_SECONDS, SessionDeniedError
from downstream.services.STAN.session import CLEANUP_TIMEOUT_SECONDS, RenewalDeferred, StreamLease


class FakeResponse:
    def __init__(self, payload: object, *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers = {"Content-Type": "application/json"}

    def json(self) -> object:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


class FakeTransport:
    def __init__(self, responses: list[FakeResponse] | None = None) -> None:
        self._responses = iter(responses or [])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.trust_env = False
        self.cookies = requests.cookies.RequestsCookieJar()
        self.closed = False

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        recorded = {k: (dict(v) if isinstance(v, dict) else v) for k, v in kwargs.items()}
        self.calls.append((method, url, recorded))
        return next(self._responses)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("DELETE", url, **kwargs)

    def close(self) -> None:
        self.closed = True


def _jwt(expiry: int) -> str:
    def encode(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode("utf-8")).decode("ascii").rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode({'exp': expiry})}.signature"


def _cookie_jar(token: str, *, device_id: str = "web-device", profile_id: str = "web-profile") -> CookieJar:
    jar = CookieJar()
    for name, value in (
        ("streamco_token", token),
        ("streamco_device_id", device_id),
        ("streamco_profileid", profile_id),
    ):
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=".stan.com.au",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=False,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    return jar


def _write_paired_file(path: Path, state: dict[str, object]) -> None:
    path.write_text(json.dumps(state), encoding="utf-8")
    path.chmod(0o600)


def _make_stan_session(
    tmp_path: Path,
    transport: FakeTransport | requests.Session,
    *,
    session_file: Path | None = None,
    initial_state: SessionSnapshot | None = None,
    has_active_leases: bool = False,
) -> tuple[StanSession, dict[str, Any]]:
    events: dict[str, Any] = {
        "observations": [],
        "endpoints_loaded": 0,
        "identity_changes": 0,
        "cookies_applied": [],
        "approvals": [],
        "has_leases": has_active_leases,
    }
    endpoints = {
        "login": {"v1": "https://api.stan.com.au/login/v1"},
        "accounts": {"v1": "https://api.stan.com.au/accounts/v1"},
        "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"},
    }
    store = SessionStore.for_path(session_file, provider="STAN", recover_corrupt=True) if session_file else None
    if store is None:
        # Unconfigured SessionStore stub with no session_file
        holder = type("_Holder", (), {"config": {}, "_input_bridge": None})()
        store = SessionStore.from_config("STAN", required=False, recover_corrupt=True).__get__(holder, type(holder))

    def load_endpoints() -> None:
        events["endpoints_loaded"] += 1

    def get_endpoint(group: str, version: str) -> str:
        return endpoints[group][version]

    def wait_for_approval(message: str, poll: Any, **kwargs: Any) -> dict[str, object]:
        assert kwargs.get("url") == "https://stan.com.au/activate"
        assert kwargs.get("code") and kwargs["code"] in message
        assert kwargs.get("expires_at") is None
        events["approvals"].append(message)
        result = poll()
        assert result is not None
        return result

    def apply_cookies(cookies: CookieJar | None, credential: Any) -> None:
        events["cookies_applied"].append((cookies, credential))
        if cookies is not None:
            for cookie in cookies:
                transport.cookies.set_cookie(cookie)

    auth = StanSession(
        store=store,
        http=transport,
        endpoint=get_endpoint,
        load_endpoints=load_endpoints,
        observe=events["observations"].append,
        wait_for_approval=wait_for_approval,
        apply_cookies=apply_cookies,
        on_identity_change=lambda: events.__setitem__("identity_changes", events["identity_changes"] + 1),
        has_active_leases=lambda: bool(events["has_leases"]),
        initial_state=initial_state,
    )
    return auth, events


class TestStreamLeaseSeam:
    def test_injected_transport_with_autostart_false_runs_synchronously_without_threads(self) -> None:
        transport = FakeTransport(
            [
                FakeResponse({"updateResponse": {"lockSequenceToken": "seq-2"}}),
                FakeResponse({}, status_code=200),
            ]
        )
        tokens = iter(["refreshed-token"])
        lease = StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: next(tokens),
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
            initial_token="initial-token",
            app_name="Stan-AndroidTV",
            common_access_token="cat-header",
            transport=transport,  # type: ignore[arg-type]
            autostart=False,
        )

        assert lease._thread is None
        status = lease._heartbeat_once()
        assert status == 200
        assert transport.calls[0][0] == "PUT"
        assert transport.calls[0][2]["params"]["jwToken"] == "refreshed-token"
        assert transport.calls[0][2]["params"]["_sequenceToken"] == "seq-1"
        assert transport.calls[0][2]["headers"] == {"common-access-token": "cat-header"}

        lease.close()
        assert transport.calls[1][0] == "DELETE"
        assert transport.calls[1][2]["params"]["_sequenceToken"] == "seq-2"
        assert transport.closed is True

        # Calling close() a second time is idempotent and does not send another DELETE.
        lease.close()
        assert len(transport.calls) == 2

    def test_deferred_renewal_denials_stop_lease_synchronously(self) -> None:
        transport = FakeTransport([FakeResponse({}, status_code=200)])
        calls = 0

        def provider() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RenewalDeferred("busy")
            raise SessionDeniedError("denied")

        lease = StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            provider,
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 0.01},
            initial_token="initial-token",
            transport=transport,  # type: ignore[arg-type]
            autostart=False,
        )
        # Speed up deferral sleep for synchronous test
        lease._interval = 0.002

        assert lease._heartbeat_once() is None
        assert calls == 4  # 1 deferral + 3 permanent denials
        assert transport.calls == []
        lease.close()
        assert len(transport.calls) == 1
        assert transport.calls[0][0] == "DELETE"

    def test_autostart_background_thread_releases_once_on_double_close(self) -> None:
        transport = FakeTransport([FakeResponse({}, status_code=200)])
        lease = StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: "token",
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
            initial_token="initial-token",
            transport=transport,  # type: ignore[arg-type]
            autostart=True,
        )

        assert lease._thread is not None
        assert lease._thread.is_alive()

        lease.close()
        lease.close()

        assert not lease._thread.is_alive()
        assert [call[0] for call in transport.calls] == ["DELETE"]
        assert transport.closed is True

    def test_stream_lease_requires_session_or_transport(self) -> None:
        with pytest.raises(ValueError, match="requires a session or transport"):
            StreamLease(
                "https://api.stan.com.au/concurrency/v1",
                lambda: "token",
                "client-1",
                {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
                initial_token="initial-token",
                autostart=False,
            )

    def test_start_is_idempotent_for_autostart_false_lease(self) -> None:
        transport = FakeTransport([FakeResponse({}, status_code=200)])
        lease = StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: "token",
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
            initial_token="initial-token",
            transport=transport,  # type: ignore[arg-type]
            autostart=False,
        )

        lease.start()
        first_thread = lease._thread
        assert first_thread is not None
        assert first_thread.is_alive()

        lease.start()
        assert lease._thread is first_thread

        lease.close()
        assert not first_thread.is_alive()
        assert [call[0] for call in transport.calls] == ["DELETE"]
        assert transport.closed is True

    def test_concurrent_close_during_start_cannot_join_unstarted_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = FakeTransport([FakeResponse({}, status_code=200)])
        lease = StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: "token",
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
            initial_token="initial-token",
            transport=transport,  # type: ignore[arg-type]
            autostart=False,
        )
        start_entered = threading.Event()
        close_entered = threading.Event()
        allow_start = threading.Event()
        start_errors: list[str] = []
        real_start = threading.Thread.start
        original_request_close = lease.request_close

        def paused_start(thread_self: threading.Thread) -> None:
            if thread_self.name == "stan-stream-lease":
                start_entered.set()
                if not allow_start.wait(timeout=2):
                    start_errors.append("timed out waiting for close")
            real_start(thread_self)

        def signalling_request_close() -> None:
            original_request_close()
            close_entered.set()

        monkeypatch.setattr(threading.Thread, "start", paused_start)
        monkeypatch.setattr(lease, "request_close", signalling_request_close)
        starter = threading.Thread(target=lease.start)
        close_errors: list[Exception] = []

        def run_close() -> None:
            try:
                lease.close()
            except Exception as exc:
                close_errors.append(exc)

        starter.start()
        assert start_entered.wait(timeout=2)
        closer = threading.Thread(target=run_close)
        closer.start()
        assert close_entered.wait(timeout=2)
        time.sleep(0.02)
        allow_start.set()
        starter.join(timeout=2)
        closer.join(timeout=2)

        assert not starter.is_alive()
        assert not closer.is_alive()
        assert start_errors == []
        assert close_errors == []
        assert [call[0] for call in transport.calls] == ["DELETE"]
        assert transport.closed is True

    def test_start_after_close_does_not_spawn_thread(self) -> None:
        transport = FakeTransport([FakeResponse({}, status_code=200)])
        lease = StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: "token",
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
            initial_token="initial-token",
            transport=transport,  # type: ignore[arg-type]
            autostart=False,
        )

        lease.close()
        lease.start()

        assert lease._thread is None
        assert [call[0] for call in transport.calls] == ["DELETE"]


class TestStanSessionDirect:
    def test_snapshot_is_immutable_and_derives_client_id_and_auth_method(self) -> None:
        snap = SessionSnapshot(paired=True, device_id="paired-client", cookie_device_id="")
        assert snap.client_id == "paired-client"
        assert snap.auth_method == "pairing"

        web = SessionSnapshot(paired=False, device_id="fallback-id", cookie_device_id="cookie-id")
        assert web.client_id == "cookie-id"
        assert web.auth_method == "cookies"

        with pytest.raises(AttributeError):
            snap.paired = False  # type: ignore[misc]

    def test_authenticate_adopts_fresh_paired_session_without_re_pairing(self, tmp_path: Path) -> None:
        session_file = tmp_path / "stan-session.json"
        token = _jwt(int(time.time()) + 3600)
        _write_paired_file(
            session_file,
            {
                "jwToken": token,
                "profileId": "prof-1",
                "clientId": "client-1",
                "deviceID": "device-1",
            },
        )
        transport = FakeTransport()
        auth, events = _make_stan_session(tmp_path, transport, session_file=session_file)

        auth.authenticate()

        assert auth.snapshot.paired is True
        assert auth.snapshot.playback_token == token
        assert auth.snapshot.client_id == "client-1"
        assert auth.snapshot.paired_profile_id == "prof-1"
        assert auth.generation == 1
        assert events["endpoints_loaded"] == 1
        assert events["identity_changes"] == 0
        states = [obs.state for obs in events["observations"] if isinstance(obs, AuthenticationObservation)]
        assert AuthenticationState.AUTHENTICATED in states

    def test_switching_paired_identity_invokes_on_identity_change_before_install(self, tmp_path: Path) -> None:
        token_a = _jwt(int(time.time()) + 3600)
        token_b = _jwt(int(time.time()) + 7200)
        initial = SessionSnapshot(
            paired=True,
            session_value=token_a,
            cookie_token=token_a,
            device_id="client-a",
            profile_id="prof-a",
            playback_token=token_a,
            playback_token_expiry=time.time() + 3600,
            paired_profile_id="prof-a",
            paired_device_id="dev-a",
        )
        transport = FakeTransport()
        auth, events = _make_stan_session(tmp_path, transport, initial_state=initial, has_active_leases=True)
        seen_client_ids: list[str] = []
        original_on_identity_change = auth._on_identity_change

        def record_before_install() -> None:
            seen_client_ids.append(auth.snapshot.client_id)
            original_on_identity_change()

        auth._on_identity_change = record_before_install

        # Same identity token refresh must NOT release leases
        auth.adopt_paired_session(
            {"jwToken": token_b, "profileId": "prof-a", "clientId": "client-a", "deviceID": "dev-a"},
            load_endpoints=False,
        )
        assert events["identity_changes"] == 0
        assert seen_client_ids == []
        assert auth.generation == 0

        # Switching to a different paired client MUST release leases before installing
        # the new identity and advance the generation across transition + install.
        auth.adopt_paired_session(
            {"jwToken": token_b, "profileId": "prof-b", "clientId": "client-b", "deviceID": "dev-b"},
            load_endpoints=False,
        )
        assert events["identity_changes"] == 1
        assert seen_client_ids == ["client-a"]
        assert auth.generation == 2
        assert auth.snapshot.client_id == "client-b"

    def test_stan_and_stan_session_have_no_reference_cycle(self) -> None:
        instance = object.__new__(STAN)
        instance._endpoints = {}
        instance._stream_leases = []
        instance._stream_cleanups = []
        instance._auth = instance._build_auth()
        ref = weakref.ref(instance)

        was_enabled = gc.isenabled()
        gc.disable()
        try:
            del instance
            assert ref() is None
        finally:
            if was_enabled:
                gc.enable()

    def test_prepare_stream_allocation_retries_when_identity_changes_mid_mint(self, tmp_path: Path) -> None:
        fresh_token = _jwt(int(time.time()) + 3600)
        initial = SessionSnapshot(
            paired=True,
            session_value="old-token",
            cookie_token="old-token",
            device_id="client-1",
            profile_id="prof-1",
            playback_token="old-token",
            playback_token_expiry=0.0,
            paired_profile_id="prof-1",
            paired_device_id="dev-1",
        )
        transport = FakeTransport()
        auth, _ = _make_stan_session(tmp_path, transport, initial_state=initial)

        calls = 0
        lock_waits: list[float | None] = []

        def flip_once(*, lock_wait: float | None = 1.0) -> str:
            nonlocal calls
            calls += 1
            lock_waits.append(lock_wait)
            if calls == 1:
                auth.begin_session_transition()
                return "stale-token"
            return fresh_token

        auth.playback_session = flip_once  # type: ignore[method-assign]
        allocation = auth.prepare_stream_allocation()

        assert isinstance(allocation, StreamAllocation)
        assert calls == 2
        assert lock_waits == [None, None]
        assert allocation.token == fresh_token
        assert allocation.generation == auth.generation
        assert allocation.paired is True
        assert allocation.client_id == "client-1"

    def test_playback_profile_discards_stale_lookup_when_cookie_profile_changes_with_same_token(
        self, tmp_path: Path
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        initial = SessionSnapshot(
            paired=False,
            session_value=cookie_token,
            cookie_token=cookie_token,
            cookie_device_id="web-device",
            cookie_profile_id="profile-old",
        )
        transport = FakeTransport(
            [
                FakeResponse(
                    [
                        {"id": "profile-old", "userId": "user-1", "isPrimary": True},
                        {"id": "profile-new", "userId": "user-1", "isPrimary": False},
                    ]
                )
            ]
        )
        auth, _ = _make_stan_session(tmp_path, transport, initial_state=initial)
        original_request = transport.request

        def request_then_reexport(method: str, url: str, **kwargs: Any) -> FakeResponse:
            transport.request = original_request  # type: ignore[method-assign]
            response = original_request(method, url, **kwargs)
            # Same streamco_token, new streamco_profileid re-export mid-lookup
            # (with the eager web exchange deferred as during a login-service blip).
            original_playback = auth.playback_session
            auth.playback_session = lambda **_kw: (_ for _ in ()).throw(ValueError("deferred"))  # type: ignore[method-assign]
            try:
                auth.authenticate_cookies(
                    _cookie_jar(cookie_token, device_id="web-device", profile_id="profile-new"),
                    cookie_token,
                )
            finally:
                auth.playback_session = original_playback  # type: ignore[method-assign]
            return response

        transport.request = request_then_reexport  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="session changed during profile lookup"):
            auth.playback_profile()
        assert auth.snapshot.cookie_profile_id == "profile-new"
        assert auth.snapshot.profile_id == ""

    def test_playback_session_discards_stale_exchange_when_cookie_profile_changes_with_same_token(
        self, tmp_path: Path
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        old_profile_token = _jwt(int(time.time()) + 7200)
        initial = SessionSnapshot(
            paired=False,
            session_value=cookie_token,
            cookie_token=cookie_token,
            cookie_device_id="web-device",
            cookie_profile_id="profile-old",
            user_id="user-1",
            profile_id="profile-old",
        )
        transport = FakeTransport([FakeResponse({"jwToken": old_profile_token})])
        auth, _ = _make_stan_session(tmp_path, transport, initial_state=initial)
        original_post = transport.post

        def post_then_reexport(url: str, **kwargs: Any) -> FakeResponse:
            transport.post = original_post  # type: ignore[method-assign]
            response = original_post(url, **kwargs)
            original_playback = auth.playback_session
            auth.playback_session = lambda **_kw: (_ for _ in ()).throw(ValueError("deferred"))  # type: ignore[method-assign]
            try:
                auth.authenticate_cookies(
                    _cookie_jar(cookie_token, device_id="web-device", profile_id="profile-new"),
                    cookie_token,
                )
            finally:
                auth.playback_session = original_playback  # type: ignore[method-assign]
            return response

        transport.post = post_then_reexport  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="session changed during token exchange"):
            auth.playback_session()
        assert auth.snapshot.cookie_profile_id == "profile-new"
        assert auth.snapshot.playback_token == ""

    def test_fallback_to_cookies_switches_from_paired_to_cookie_identity(self, tmp_path: Path) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        exchanged_token = _jwt(int(time.time()) + 7200)
        transport = FakeTransport(
            [
                FakeResponse([{"id": "web-profile", "userId": "web-user", "isPrimary": True}]),
                FakeResponse({"jwToken": exchanged_token}),
            ]
        )
        initial = SessionSnapshot(
            paired=True,
            session_value="dead-paired-token",
            cookie_token="dead-paired-token",
            device_id="tv-client",
            profile_id="tv-profile",
            playback_token="dead-paired-token",
            playback_token_expiry=time.time() + 3600,
            paired_profile_id="tv-profile",
            paired_device_id="tv-device",
        )
        auth, events = _make_stan_session(tmp_path, transport, initial_state=initial, has_active_leases=True)
        auth.set_fallback_cookies(_cookie_jar(cookie_token))

        assert auth.fallback_to_cookies("dead-paired-token") is True
        assert auth.snapshot.paired is False
        assert auth.snapshot.playback_token == exchanged_token
        assert auth.snapshot.client_id == "web-device"
        assert events["identity_changes"] == 1
        assert auth.fallback_cookies is None

    @staticmethod
    def _run_sign_in_request(
        tmp_path: Path,
        path: str,
        outcome: object,
        secret_token: str,
    ) -> None:
        adapter = StubHTTPAdapter()
        if path in {"pairing-profile", "cookie-profile"}:
            adapter.add(
                "GET",
                f"https://api.stan.com.au/accounts/v1/accounts/profiles?jwToken={secret_token}",
                outcome,
            )
        else:
            adapter.add("POST", "https://api.stan.com.au/login/v1/sessions/web/app", outcome)
        initial = SessionSnapshot(
            paired=False,
            session_value=secret_token,
            cookie_token=secret_token,
            cookie_device_id="web-device",
            cookie_profile_id="web-profile",
            user_id="user-1" if path == "cookie-exchange" else "",
            profile_id="web-profile" if path == "cookie-exchange" else "",
        )
        auth, _ = _make_stan_session(tmp_path, adapter.session(), initial_state=initial)
        if path == "pairing-profile":
            auth._resolve_paired_profile(
                {
                    "jwToken": secret_token,
                    "profileId": "",
                    "clientId": "paired-client",
                    "deviceID": "paired-device",
                }
            )
        elif path == "cookie-profile":
            auth.playback_profile()
        else:
            auth.playback_session()

    @pytest.mark.parametrize("path", ["pairing-profile", "cookie-profile", "cookie-exchange"])
    @pytest.mark.parametrize(
        ("outcome_factory", "expected_cause"),
        [
            (
                lambda secret: requests.ConnectionError(
                    f"Connection reset on https://api.stan.com.au/accounts/v1/accounts/profiles?jwToken={secret}"
                ),
                "ConnectionError",
            ),
            (
                lambda secret: requests.ReadTimeout(
                    f"Timed out reading https://api.stan.com.au/login/v1/sessions/web/app?jwToken={secret}"
                ),
                "ReadTimeout",
            ),
            (
                lambda secret: requests.exceptions.RetryError(
                    f"Max retries exceeded with url: /accounts/v1/accounts/profiles?jwToken={secret} "
                    "(Caused by ResponseError('too many 429 error responses'))"
                ),
                "HTTP 429",
            ),
            (
                lambda secret: requests.exceptions.RetryError(
                    f"Max retries exceeded with url: /login/v1/sessions/web/app?jwToken={secret} "
                    "(Caused by ResponseError('too many 503 error responses'))"
                ),
                "HTTP 503",
            ),
            (lambda _secret: make_response(b"rate limited", status_code=429), "HTTP 429"),
            (lambda _secret: make_response(b"upstream outage", status_code=503), "HTTP 503"),
        ],
        ids=["connection", "timeout", "retry-429", "retry-503", "http-429", "http-503"],
    )
    def test_sign_in_transport_outages_are_retryable_and_redacted(
        self,
        tmp_path: Path,
        path: str,
        outcome_factory: Callable[[str], object],
        expected_cause: str,
        assert_retryable_outage: Callable[[BaseException], None],
    ) -> None:
        secret_token = "SECRET-STAN-JWTOKEN-VALUE"
        with pytest.raises(ProviderUnavailableError) as raised:
            self._run_sign_in_request(tmp_path, path, outcome_factory(secret_token), secret_token)

        message = str(raised.value)
        assert "temporarily unavailable" in message
        assert expected_cause in message
        assert "api.stan.com.au" not in message
        assert "/accounts/profiles" not in message
        assert "/sessions/web/app" not in message
        assert secret_token not in message
        for forbidden in ("auth", "login", "token", "session"):
            assert forbidden not in message.lower()
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None
        assert_retryable_outage(raised.value)

    @pytest.mark.parametrize("path", ["pairing-profile", "cookie-profile", "cookie-exchange"])
    @pytest.mark.parametrize(
        ("error_type", "expected_code"),
        [
            (requests.exceptions.ProxyError, APIErrorCode.INVALID_PROXY),
            (requests.exceptions.SSLError, APIErrorCode.INTERNAL_ERROR),
        ],
        ids=["proxy", "ssl"],
    )
    def test_sign_in_permanent_transport_faults_fail_fast_without_url(
        self,
        tmp_path: Path,
        path: str,
        error_type: type[requests.RequestException],
        expected_code: APIErrorCode,
    ) -> None:
        secret_token = "SECRET-STAN-JWTOKEN-VALUE"
        error = error_type(f"Failed for https://api.stan.com.au/login/v1/sessions/web/app?jwToken={secret_token}")
        with pytest.raises(ProviderTransportError) as raised:
            self._run_sign_in_request(tmp_path, path, error, secret_token)

        message = str(raised.value)
        assert error_type.__name__ in message
        assert "api.stan.com.au" not in message
        assert secret_token not in message
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None
        classified = categorize_exception(raised.value)
        assert not classified.retryable
        assert classified.error_code == expected_code

    @pytest.mark.parametrize(
        ("path", "expected_message"),
        [
            ("pairing-profile", "Stan pairing profile request returned invalid JSON"),
            ("cookie-profile", "Stan profile request returned invalid JSON"),
            ("cookie-exchange", "Stan session exchange returned invalid JSON"),
        ],
    )
    def test_sign_in_invalid_json_keeps_non_retryable_invalid_reply_error(
        self,
        tmp_path: Path,
        path: str,
        expected_message: str,
    ) -> None:
        secret_token = "SECRET-STAN-JWTOKEN-VALUE"
        with pytest.raises(ValueError, match=expected_message) as raised:
            self._run_sign_in_request(
                tmp_path, path, make_response(b"<html>not json</html>", status_code=200), secret_token
            )

        message = str(raised.value)
        assert "api.stan.com.au" not in message
        assert secret_token not in message
        classified = categorize_exception(raised.value)
        assert not classified.retryable
        assert classified.error_code == APIErrorCode.INVALID_INPUT

    @pytest.mark.parametrize(
        "outcome",
        [
            requests.ConnectionError("accounts unreachable"),
            make_response(b"unavailable", status_code=503),
        ],
        ids=["connection", "http-503"],
    )
    def test_authenticate_cookies_defers_eager_exchange_on_provider_outage(
        self,
        tmp_path: Path,
        outcome: object,
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        adapter = StubHTTPAdapter()
        adapter.add(
            "GET",
            f"https://api.stan.com.au/accounts/v1/accounts/profiles?jwToken={cookie_token}",
            outcome,
        )
        auth, _ = _make_stan_session(tmp_path, adapter.session())

        auth.authenticate_cookies(_cookie_jar(cookie_token), cookie_token)

        assert auth.snapshot.cookie_token == cookie_token
        assert auth.snapshot.playback_token == ""

    @pytest.mark.parametrize(
        ("status_code", "body"),
        [
            (400, b'{"errors":[{"code":"Streamco.Login.AccountDetailsChanged"}]}'),
            (401, b'{"errors":[{"code":"Streamco.Login.UNAUTHORIZED"}]}'),
            (403, b'{"errors":[{"code":"Streamco.Login.FORBIDDEN"}]}'),
        ],
        ids=["http-400-account-changed", "http-401", "http-403"],
    )
    def test_cookie_exchange_refusal_classifies_as_auth_failed(
        self,
        tmp_path: Path,
        status_code: int,
        body: bytes,
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        with pytest.raises(SessionDeniedError) as raised:
            self._run_sign_in_request(
                tmp_path,
                "cookie-exchange",
                make_response(body, status_code=status_code, headers={"Content-Type": "application/json"}),
                cookie_token,
            )

        classified = categorize_exception(raised.value)
        assert classified.error_code == APIErrorCode.AUTH_FAILED
        assert classified.http_status == 401

    def test_fallback_to_cookies_rejects_refused_cookie_and_preserves_paired_state(self, tmp_path: Path) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        transport = FakeTransport(
            [
                FakeResponse([{"id": "web-profile", "userId": "web-user", "isPrimary": True}]),
                FakeResponse({"errors": [{"code": "Streamco.Login.AccountDetailsChanged"}]}, status_code=400),
            ]
        )
        initial = SessionSnapshot(
            paired=True,
            session_value="dead-paired-token",
            cookie_token="dead-paired-token",
            device_id="tv-client",
            profile_id="tv-profile",
            playback_token="dead-paired-token",
            playback_token_expiry=time.time() + 3600,
            paired_profile_id="tv-profile",
            paired_device_id="tv-device",
        )
        observations: list[object] = []
        auth, _ = _make_stan_session(tmp_path, transport, initial_state=initial)
        auth._observe = observations.append
        auth.set_fallback_cookies(_cookie_jar(cookie_token))

        assert auth.fallback_to_cookies("dead-paired-token") is False
        assert auth.snapshot.paired is True
        assert auth.snapshot.session_value == "dead-paired-token"
        assert list(transport.cookies) == []
        assert not any(
            getattr(obs, "state", None) is not None and obs.state.value in {"fallback", "authenticated"}
            for obs in observations
        )

    def test_authenticate_pairs_when_stored_pairing_and_cookie_exchange_are_both_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        paired_token = _jwt(int(time.time()) + 7200)
        session_file = tmp_path / "stan-session.json"
        session_file.write_text(
            json.dumps(
                {
                    "jwToken": paired_token,
                    "profileId": "tv-profile",
                    "clientId": "tv-client",
                    "deviceID": "tv-device",
                    "rejected": True,
                }
            )
        )
        session_file.chmod(0o600)
        transport = FakeTransport(
            [
                FakeResponse([{"id": "web-profile", "userId": "web-user", "isPrimary": True}]),
                FakeResponse({"errors": [{"code": "Streamco.Login.AccountDetailsChanged"}]}, status_code=400),
            ]
        )
        auth, _ = _make_stan_session(tmp_path, transport, session_file=session_file)
        paired_calls: list[bool] = []
        monkeypatch.setattr(auth, "pair_interactively", lambda: paired_calls.append(True))

        auth.authenticate(_cookie_jar(cookie_token), None)

        assert paired_calls == [True]
        assert list(transport.cookies) == []
        assert auth.fallback_cookies is None

    @pytest.mark.parametrize(
        ("status_code", "body"),
        [
            (403, {"errors": [{"code": "Streamco.Region.DENIED"}]}),
            (403, {}),
            (404, {}),
            (503, {}),
        ],
        ids=["region-403", "bare-403", "http-404", "outage-503"],
    )
    def test_non_login_errors_do_not_trigger_re_pairing_during_strict_cookie_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        body: dict[str, object],
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        paired_token = _jwt(int(time.time()) + 7200)
        session_file = tmp_path / "stan-session.json"
        session_file.write_text(
            json.dumps(
                {
                    "jwToken": paired_token,
                    "profileId": "tv-profile",
                    "clientId": "tv-client",
                    "deviceID": "tv-device",
                    "rejected": True,
                }
            )
        )
        session_file.chmod(0o600)
        transport = FakeTransport(
            [
                FakeResponse([{"id": "web-profile", "userId": "web-user", "isPrimary": True}]),
                FakeResponse(body, status_code=status_code),
            ]
        )
        auth, _ = _make_stan_session(tmp_path, transport, session_file=session_file)
        paired_calls: list[bool] = []
        monkeypatch.setattr(auth, "pair_interactively", lambda: paired_calls.append(True))

        auth.authenticate(_cookie_jar(cookie_token), None)

        assert paired_calls == []
        assert auth.snapshot.paired is False
        assert auth.snapshot.cookie_token == cookie_token
        assert auth.snapshot.playback_token == ""

    def test_mid_run_refused_cookie_fallback_proceeds_to_paired_session_repair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        paired_token = _jwt(int(time.time()) + 7200)
        session_file = tmp_path / "stan-session.json"
        stored_state = {
            "jwToken": paired_token,
            "profileId": "tv-profile",
            "clientId": "tv-client",
            "deviceID": "tv-device",
        }
        session_file.write_text(json.dumps(stored_state))
        session_file.chmod(0o600)
        transport = FakeTransport(
            [
                FakeResponse([{"id": "web-profile", "userId": "web-user", "isPrimary": True}]),
                FakeResponse({"errors": [{"code": "Streamco.Login.AccountDetailsChanged"}]}, status_code=400),
                FakeResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=401),
            ]
        )
        initial = SessionSnapshot(
            paired=True,
            session_value=paired_token,
            cookie_token=paired_token,
            device_id="tv-client",
            profile_id="tv-profile",
            playback_token=paired_token,
            playback_token_expiry=time.time() + 3600,
            paired_profile_id="tv-profile",
            paired_device_id="tv-device",
        )
        auth, _ = _make_stan_session(tmp_path, transport, session_file=session_file, initial_state=initial)
        auth._persisted_state = dict(stored_state)
        auth.set_fallback_cookies(_cookie_jar(cookie_token))
        repaired_calls: list[bool] = []
        monkeypatch.setattr(auth, "pair_interactively", lambda: repaired_calls.append(True))

        assert auth.fallback_to_cookies(paired_token) is False
        assert list(transport.cookies) == []
        auth.repair_rejected_paired_session(paired_token)
        assert repaired_calls == [True]

    def test_refused_cookie_fallback_does_not_clobber_newer_concurrent_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cookie_token = _jwt(int(time.time()) + 3600)
        newer_paired_token = _jwt(int(time.time()) + 10800)
        transport = FakeTransport([])
        initial = SessionSnapshot(
            paired=True,
            session_value="dead-paired-token",
            cookie_token="dead-paired-token",
            device_id="tv-client",
            profile_id="tv-profile",
            playback_token="dead-paired-token",
            playback_token_expiry=time.time() + 3600,
            paired_profile_id="tv-profile",
            paired_device_id="tv-device",
        )
        auth, _ = _make_stan_session(tmp_path, transport, initial_state=initial)
        auth.set_fallback_cookies(_cookie_jar(cookie_token))

        def concurrent_switch_then_deny() -> str:
            # Simulate a newer session being installed while cookie exchange was in flight.
            with auth.lock:
                auth.replace_snapshot(
                    paired=True,
                    session_value=newer_paired_token,
                    cookie_token=newer_paired_token,
                    playback_token=newer_paired_token,
                )
                auth._generation += 1
            transport.cookies.set("newer_cookie", "keep-me", domain=".stan.com.au")
            raise SessionDeniedError("Stan authentication session exchange was denied")

        monkeypatch.setattr(auth, "playback_session", concurrent_switch_then_deny)

        assert auth.fallback_to_cookies("dead-paired-token") is False
        assert auth.snapshot.paired is True
        assert auth.snapshot.session_value == newer_paired_token
        assert any(cookie.name == "newer_cookie" for cookie in transport.cookies)


def _make_lease(
    transport: Any,
    *,
    token_provider: Any = None,
    initial_token: str = "token-beat-one",
    interval: float = 30.0,
    app_name: str | None = None,
    common_access_token: str | None = None,
) -> StreamLease:
    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        token_provider or (lambda: "fresh-token"),
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": max(1.0, interval)},
        initial_token=initial_token,
        app_name=app_name,
        common_access_token=common_access_token,
        transport=transport,
        autostart=False,
    )
    if interval < 1.0:
        lease._interval = interval
    return lease


def test_stream_lease_updates_sequence_then_releases() -> None:
    transport = FakeTransport(
        [
            FakeResponse({"updateResponse": {"lockSequenceToken": 2}}),
            FakeResponse({}),
        ]
    )
    lease = _make_lease(transport, initial_token="stale-token")

    assert lease._heartbeat_once() == 200
    lease._release()

    assert lease._params["_sequenceToken"] == "2"
    assert [call[0] for call in transport.calls] == ["PUT", "DELETE"]
    assert transport.calls[0][2]["params"]["jwToken"] == "fresh-token"
    assert transport.closed is True


def test_stream_lease_heartbeats_use_the_refreshed_playback_token() -> None:
    transport = FakeTransport(
        [
            FakeResponse({"updateResponse": {"lockSequenceToken": 2}}),
            FakeResponse({"updateResponse": {"lockSequenceToken": 3}}),
        ]
    )
    tokens = iter(["token-second-beat", "token-third-beat"])
    lease = _make_lease(transport, token_provider=lambda: next(tokens), initial_token="token-first-beat")

    lease._heartbeat_once()
    lease._heartbeat_once()

    # A download outliving its initial token keeps the provider lock because
    # every heartbeat carries the current playback token, not the captured one.
    assert [call[2]["params"]["jwToken"] for call in transport.calls] == ["token-second-beat", "token-third-beat"]


def test_stream_lease_close_allows_heartbeat_and_release_timeouts() -> None:
    class StopEvent:
        stopped = False

        def set(self) -> None:
            self.stopped = True

    class PendingThread:
        joined_for = 0.0

        def join(self, timeout: float) -> None:
            self.joined_for = timeout

        def is_alive(self) -> bool:
            return self.joined_for < 20

    lease = _make_lease(FakeTransport())
    lease._stopped = StopEvent()  # type: ignore[assignment]
    lease._thread = PendingThread()  # type: ignore[assignment]

    lease.close()

    assert lease._stopped.stopped is True
    assert lease._thread.joined_for >= 20


def test_stream_lease_seeds_with_the_allocating_token() -> None:
    provider_calls: list[str] = []

    def provider() -> str:
        provider_calls.append("called")
        return "refreshed-token"

    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        provider,
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": 30},
        requests.Session(),
        initial_token="allocating-token",
        autostart=False,
    )
    lease.request_close()

    # No second exchange at construction: a refresh failing right after
    # /streams would otherwise strand the provider's brand-new lock.
    assert provider_calls == []
    assert lease._params["jwToken"] == "allocating-token"


def test_stream_lease_token_provider_does_not_retain_its_owner() -> None:
    class Provider:
        def token(self) -> str:
            return "token"

    provider = Provider()
    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        _weak_token_provider(provider.token),
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": 30},
        requests.Session(),
        initial_token="allocating-token",
        autostart=False,
    )
    reference = weakref.ref(provider)

    del provider

    assert reference() is None
    assert lease._token_provider() is None
    lease.request_close()


def test_stream_lease_keeps_the_last_token_when_a_refresh_fails() -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}}) for _ in range(4)])
    outcomes: list[str | ValueError | None] = ["token-beat-two", ValueError("exchange down"), None, "token-beat-five"]

    def provider() -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, ValueError):
            raise outcome
        return outcome

    lease = _make_lease(transport, token_provider=provider)

    lease._heartbeat_once()
    lease._heartbeat_once()  # refresh raises: beat with the last token
    lease._heartbeat_once()  # provider gone (None): beat with the last token
    lease._heartbeat_once()

    assert [call[2]["params"]["jwToken"] for call in transport.calls] == [
        "token-beat-two",
        "token-beat-two",
        "token-beat-two",
        "token-beat-five",
    ]


def test_stream_lease_retries_a_deferred_renewal_within_the_beat() -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}})])
    outcomes: list[str | ValueError | None] = [
        RenewalDeferred("deferred"),
        RenewalDeferred("deferred"),
        "token-beat-three",
    ]

    def provider() -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, ValueError):
            raise outcome
        return outcome

    lease = _make_lease(transport, token_provider=provider, interval=0.02)

    lease._heartbeat_once()  # two deferrals, then the renewal lands

    assert [call[2]["params"]["jwToken"] for call in transport.calls] == ["token-beat-three"]


def test_stream_lease_stays_deferred_through_a_transient_renewal_error() -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}})])
    outcomes: list[str | ValueError | None] = [
        RenewalDeferred("deferred"),
        ValueError("exchange down"),
        "token-beat-three",
    ]

    def provider() -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, ValueError):
            raise outcome
        return outcome

    lease = _make_lease(transport, token_provider=provider, interval=0.02)

    lease._heartbeat_once()  # deferral, transient error, then the renewal lands

    assert [call[2]["params"]["jwToken"] for call in transport.calls] == ["token-beat-three"]


def test_a_permanently_failing_renewal_ends_the_lease_after_a_deferral() -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}})])
    outcomes: list[str | Exception | None] = [
        RenewalDeferred("deferred"),
        SessionDeniedError("renewal denied"),
        SessionDeniedError("renewal denied"),
        SessionDeniedError("renewal denied"),
        SessionDeniedError("renewal denied"),  # a fourth retry must never happen
    ]

    def provider() -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    lease = _make_lease(transport, token_provider=provider, interval=0.02)

    assert lease._heartbeat_once() is None
    assert lease._stopped.is_set()
    assert transport.calls == []
    assert len(outcomes) == 1


def test_transient_renewal_errors_do_not_stop_the_lease_after_a_deferral() -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}})])
    outcomes: list[str | Exception | None] = [
        RenewalDeferred("deferred"),
        requests.ConnectionError("login service unreachable"),
        ProviderUnavailableError("Stan session renewal is temporarily unavailable (HTTP 503)"),
        ValueError("Stan session renewal failed; check account access"),  # a 5xx
        requests.ConnectionError("login service unreachable"),
        "token-recovered",
    ]

    def provider() -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    lease = _make_lease(transport, token_provider=provider, interval=0.02)

    lease._heartbeat_once()

    assert not lease._stopped.is_set()
    assert [call[2]["params"]["jwToken"] for call in transport.calls] == ["token-recovered"]


def test_stream_lease_stops_a_deferred_retry_promptly_on_close() -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}})])

    def provider() -> str | None:
        raise RenewalDeferred("deferred")

    lease = _make_lease(transport, token_provider=provider, interval=0.02)

    threading.Timer(0.1, lease._stopped.set).start()
    assert lease._heartbeat_once() is None
    assert transport.calls == []


def test_a_deferred_retry_releases_the_service_reference() -> None:
    class Owner:
        def provider(self) -> str:
            raise RenewalDeferred("deferred")

    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": 2}})])
    owner = Owner()
    reference = weakref.ref(owner)
    finalized = threading.Event()
    weakref.finalize(owner, finalized.set)

    lease = _make_lease(transport, token_provider=_weak_token_provider(owner.provider), interval=0.02)

    thread = threading.Thread(target=lease._heartbeat_once, daemon=True)
    thread.start()
    time.sleep(0.1)  # let the first deferral land inside the retry loop
    del owner
    for _ in range(100):
        gc.collect()
        if finalized.is_set():
            break
        time.sleep(0.02)
    try:
        assert finalized.is_set()
        assert reference() is None
        thread.join(5)
        assert not thread.is_alive()
        assert [call[2]["params"]["jwToken"] for call in transport.calls] == ["token-beat-one"]
    finally:
        lease._stopped.set()
        thread.join(5)


def test_deferred_beats_preserve_the_heartbeat_failure_count() -> None:
    class FailingTransport:
        def __init__(self) -> None:
            self.puts = 0

        def put(self, url: str, **kwargs: Any) -> FakeResponse:
            self.puts += 1
            raise requests.ConnectionError("concurrency service down")

    transport = FailingTransport()
    beats = 0

    def provider() -> str | None:
        nonlocal beats
        beats += 1
        if beats % 2 == 0:
            raise RenewalDeferred("deferred")
        return f"token-{beats}"

    lease = _make_lease(transport, token_provider=provider, initial_token="token-zero", interval=0.01)
    lease._release = lambda: None  # type: ignore[method-assign]

    thread = threading.Thread(target=lease._run, daemon=True)
    thread.start()
    thread.join(5)
    try:
        assert not thread.is_alive()
        assert transport.puts == 3
    finally:
        lease._stopped.set()
        thread.join(5)


def test_stream_lease_cleanup_budget_is_bounded() -> None:
    assert REQUEST_TIMEOUT_SECONDS * 2 <= CLEANUP_TIMEOUT_SECONDS <= 60.0


@pytest.mark.parametrize("bad_interval", [float("inf"), float("-inf"), float("nan"), 1e100, True, False, 0, -5])
def test_stream_lease_rejects_non_finite_and_invalid_update_intervals(bad_interval: object) -> None:
    with pytest.raises(ValueError, match="invalid stream update interval"):
        StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: "token",
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": bad_interval},
            initial_token="initial-token",
            transport=FakeTransport(),  # type: ignore[arg-type]
            autostart=False,
        )


def test_stream_lease_stops_promptly_on_session_denied_during_normal_beat() -> None:
    transport = FakeTransport([FakeResponse({}, status_code=200)])
    calls = 0

    def provider() -> str:
        nonlocal calls
        calls += 1
        raise SessionDeniedError("Stan session denied")

    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        provider,
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 0.01},
        initial_token="initial-token",
        transport=transport,  # type: ignore[arg-type]
        autostart=False,
    )
    lease._interval = 0.002

    lease._run()

    assert calls == 1
    assert [method for method, _url, _kwargs in transport.calls] == ["DELETE"]
    assert transport.closed is True


def test_stream_lease_timed_out_close_unregisters_from_atexit_and_exit_shares_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from downstream.services.STAN import session as stan_session

    release = threading.Event()
    entered = threading.Event()

    class BlockingTransport(FakeTransport):
        def delete(self, url: str, **kwargs: Any) -> FakeResponse:
            entered.set()
            release.wait(timeout=5)
            return FakeResponse({}, status_code=200)

    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        lambda: "token",
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 30},
        initial_token="initial-token",
        transport=BlockingTransport(),  # type: ignore[arg-type]
        autostart=True,
    )
    try:
        assert lease in stan_session._ATEXIT_LEASES
        with pytest.raises(ValueError, match="still running"):
            lease.close(timeout=0.01)
        assert lease not in stan_session._ATEXIT_LEASES
    finally:
        release.set()
        if lease._thread is not None:
            lease._thread.join(timeout=5)

    events: list[str] = []
    timeouts: list[float | None] = []

    class FakeExitLease:
        def __init__(self, name: str) -> None:
            self.name = name

        def request_close(self) -> None:
            events.append(f"signal:{self.name}")

        def close(self, *, timeout: float | None = None) -> None:
            events.append(f"join:{self.name}")
            timeouts.append(timeout)

    fake_a, fake_b = FakeExitLease("a"), FakeExitLease("b")
    with stan_session._ATEXIT_LOCK:
        saved = set(stan_session._ATEXIT_LEASES)
        stan_session._ATEXIT_LEASES.clear()
        stan_session._ATEXIT_LEASES.update({fake_a, fake_b})  # type: ignore[arg-type]
    clock = iter([10.0, 10.0, 35.0])
    try:
        monkeypatch.setattr(stan_session.time, "monotonic", lambda: next(clock))
        stan_session._close_leases_at_exit()
    finally:
        with stan_session._ATEXIT_LOCK:
            stan_session._ATEXIT_LEASES.clear()
            stan_session._ATEXIT_LEASES.update(saved)

    assert len([e for e in events[:2] if e.startswith("signal:")]) == 2
    assert len([e for e in events[2:] if e.startswith("join:")]) == 2
    assert timeouts == [60.0, 35.0]


def test_the_tv_lease_carries_the_app_name_and_common_access_token() -> None:
    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        lambda: "token",
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": 30},
        requests.Session(),
        initial_token="allocating-token",
        app_name="Stan-AndroidTV",
        common_access_token="cat-token",
        autostart=False,
    )
    lease.request_close()

    assert lease._params["appName"] == "Stan-AndroidTV"
    assert lease._headers == {"common-access-token": "cat-token"}


def test_the_lease_without_a_tv_profile_sends_no_app_name_or_header() -> None:
    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        lambda: "token",
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": 30},
        requests.Session(),
        initial_token="allocating-token",
        autostart=False,
    )
    lease.request_close()

    assert "appName" not in lease._params
    assert lease._headers == {}


def test_the_lease_transport_copies_the_service_proxies_and_headers() -> None:
    source = requests.Session()
    source.proxies = {"https": "http://proxy.example.test:3128"}
    source.headers["User-Agent"] = "synthetic-agent"
    source.trust_env = False

    lease = StreamLease(
        "https://api.stan.com.au/concurrency/v1",
        lambda: None,
        "client-1",
        {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": 30},
        source,
        initial_token="allocating-token",
        autostart=False,
    )
    lease.request_close()

    assert lease._transport is not source
    assert lease._transport.proxies == {"https": "http://proxy.example.test:3128"}
    assert lease._transport.headers["User-Agent"] == "synthetic-agent"
    assert lease._transport.trust_env is False


@pytest.mark.parametrize("interval", [0, -5, True, "30", None])
def test_stream_lease_rejects_an_invalid_update_interval(interval: object) -> None:
    with pytest.raises(ValueError, match="invalid stream update interval"):
        StreamLease(
            "https://api.stan.com.au/concurrency/v1",
            lambda: None,
            "client-1",
            {"lockID": "lock-1", "lockSequenceToken": 1, "updateInterval": interval},
            requests.Session(),
            initial_token="allocating-token",
            autostart=False,
        )


@pytest.mark.parametrize("sequence", ["", True, None, 1.5])
def test_stream_heartbeat_rejects_an_invalid_sequence(sequence: object) -> None:
    transport = FakeTransport([FakeResponse({"updateResponse": {"lockSequenceToken": sequence}})])
    lease = _make_lease(transport, token_provider=lambda: "token", initial_token="token")

    with pytest.raises(ValueError, match="invalid stream heartbeat sequence"):
        lease._heartbeat_once()
    assert lease._params["_sequenceToken"] == "1"
