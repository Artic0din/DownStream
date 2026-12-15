"""Direct unit tests for BINGE.lease (PlaybackLease)."""

from __future__ import annotations

import logging
import threading
import time
import weakref
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from downstream.services._common.provider_http import ProviderUnavailableError
from requests import HTTPError
from downstream.services._common.session_files import SessionStore
from downstream.downloader.core.session import session as core_session

from downstream.services.BINGE import BINGE, _weak_token_provider
from downstream.services.BINGE.lease import PlaybackLease, RefreshDeferred, SessionDeniedError


CONCURRENCY_URL = "https://concurrency.example.test/v1/locks"


class FakeResponse:
    def __init__(self, payload: object = None, *, status_code: int = 200) -> None:
        self._payload = payload if payload is not None else {}
        self.status_code = status_code
        self.headers = {"Content-Type": "application/json"}

    def json(self) -> object:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(response=self)


class FakeTransport:
    def __init__(self) -> None:
        self.responses: dict[tuple[str, str], deque[FakeResponse | Exception]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.trust_env = False
        self.closed = False

    def add(self, method: str, url: str, *items: FakeResponse | Exception) -> None:
        self.responses.setdefault((method, url), deque()).extend(items)

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        recorded = {k: (dict(v) if isinstance(v, dict) else v) for k, v in kwargs.items()}
        self.calls.append((method, url, recorded))
        queue = self.responses.get((method, url))
        if not queue:
            raise AssertionError(f"Unexpected {method} {url}")
        outcome = queue.popleft()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def put(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("DELETE", url, **kwargs)

    def close(self) -> None:
        self.closed = True


def _make_lease(
    transport: FakeTransport,
    *,
    token_provider: Any = None,
    initial_token: str = "stale-token",
    interval: int = 30,
    autostart: bool = False,
) -> PlaybackLease:
    return PlaybackLease(
        CONCURRENCY_URL,
        token_provider if token_provider is not None else (lambda: None),
        {"LockId": "lock-id", "UpdateLockIntervalSeconds": interval},
        initial_token=initial_token,
        transport=transport,  # type: ignore[arg-type]
        autostart=autostart,
    )


def test_permanent_auth_denials_end_deferred_retry_after_three_attempts() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, False, False, False])
    wait_args: list[float] = []
    lease = _make_lease(transport)
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
        set=lambda: None,
    )  # type: ignore[assignment]
    outcomes: deque[Exception | str] = deque(
        [
            RefreshDeferred("another run holds the session file"),
            SessionDeniedError("Binge session expired or access was denied"),
            SessionDeniedError("Binge session expired or access was denied"),
            SessionDeniedError("Binge session expired or access was denied"),
            SessionDeniedError("a fourth denial must never be attempted"),
        ]
    )

    def provider() -> str:
        outcome = outcomes.popleft()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    lease._token_provider = provider
    lease._run()

    assert wait_args == [30, 1.0, 2.0, 4.0]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert len(outcomes) == 1
    assert transport.closed is True


def test_dead_weak_provider_during_deferral_exits_retry_instead_of_looping_forever() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, True])
    lease = _make_lease(transport, initial_token="last-bearer")
    lease.stopped = SimpleNamespace(
        wait=lambda _interval: waits.popleft(),
        is_set=lambda: False,
        set=lambda: None,
    )  # type: ignore[assignment]

    class Owner:
        def token(self) -> str:
            raise RefreshDeferred("another run holds the session file")

    owner: Owner | None = Owner()
    ref = weakref.ref(owner)
    weak_provider = _weak_token_provider(owner.token)
    calls = 0

    def provider() -> str | None:
        nonlocal calls, owner
        calls += 1
        if calls == 2:
            owner = None
            assert ref() is None
        return weak_provider()

    lease._token_provider = provider
    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer last-bearer"


def test_close_from_own_heartbeat_thread_does_not_raise_cannot_join_current_thread() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    lease = _make_lease(transport)
    lease.thread = threading.current_thread()

    lease.close()

    assert lease.stopped.is_set() is True


def test_autostart_false_and_injected_transport_release_once_on_double_close() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    seen_headers: list[dict[str, str]] = []
    original_request = transport.request

    def spy(method: str, url: str, **kwargs: Any) -> FakeResponse:
        seen_headers.append(dict(transport.headers))
        return original_request(method, url, **kwargs)

    transport.request = spy  # type: ignore[method-assign]
    lease = _make_lease(transport, initial_token="initial-bearer", autostart=False)

    assert lease.thread is None
    lease.close()
    lease.close()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert len(seen_headers) == 1
    assert seen_headers[0]["Authorization"] == "Bearer initial-bearer"
    assert seen_headers[0]["X-BRAND"] == "BINGE"
    assert seen_headers[0]["x-correlation-id"]
    assert transport.closed is True


def test_concurrent_close_on_unstarted_lease_waits_for_in_flight_delete() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    delete_entered = threading.Event()
    allow_delete = threading.Event()
    original_request = transport.request

    def blocking_delete(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if method == "DELETE":
            delete_entered.set()
            assert allow_delete.wait(timeout=2)
        return original_request(method, url, **kwargs)

    transport.request = blocking_delete  # type: ignore[method-assign]
    lease = _make_lease(transport, autostart=False)
    second_done = threading.Event()

    first = threading.Thread(target=lease.close)
    second = threading.Thread(target=lambda: (lease.close(), second_done.set()))

    first.start()
    try:
        assert delete_entered.wait(timeout=2)
        second.start()
        assert not second_done.wait(timeout=0.05)
    finally:
        allow_delete.set()
        first.join(timeout=2)
        if second.ident is not None:
            second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert second_done.is_set()
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert transport.closed is True


def test_reentrant_close_during_delete_on_unstarted_lease_does_not_deadlock() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    original_request = transport.request
    reentered = threading.Event()
    lease: PlaybackLease

    def reentrant_delete(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if method == "DELETE":
            lease.close()
            reentered.set()
        return original_request(method, url, **kwargs)

    transport.request = reentrant_delete  # type: ignore[method-assign]
    lease = _make_lease(transport, autostart=False)

    worker = threading.Thread(target=lease.close, daemon=True)
    worker.start()
    worker.join(timeout=0.5)

    assert not worker.is_alive()
    assert reentered.is_set()
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert transport.closed is True


def test_start_is_idempotent_and_start_after_close_is_a_noop() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    lease = _make_lease(transport, autostart=False)

    lease.start()
    first = lease.thread
    assert first is not None and first.is_alive()
    lease.start()
    assert lease.thread is first

    lease.close()
    assert not first.is_alive()
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]

    transport2 = FakeTransport()
    transport2.add("DELETE", release_url, FakeResponse(status_code=204))
    closed_lease = _make_lease(transport2, autostart=False)
    closed_lease.close()
    closed_lease.start()
    assert closed_lease.thread is None


def test_concurrent_close_during_start_cannot_join_unstarted_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    lease = _make_lease(transport, autostart=False)
    start_entered = threading.Event()
    close_entered = threading.Event()
    allow_start = threading.Event()
    start_errors: list[str] = []
    real_start = threading.Thread.start
    original_request_close = lease.request_close

    def paused_start(thread_self: threading.Thread) -> None:
        if thread_self.name == "binge-playback":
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
    close_done = threading.Event()

    def run_close() -> None:
        try:
            lease.close()
        except Exception as exc:
            close_errors.append(exc)
        finally:
            close_done.set()

    starter.start()
    assert start_entered.wait(timeout=2)
    closer = threading.Thread(target=run_close)
    closer.start()
    assert close_entered.wait(timeout=2)
    assert not close_done.wait(timeout=0.05)
    assert transport.calls == []
    allow_start.set()
    starter.join(timeout=2)
    closer.join(timeout=2)

    assert not starter.is_alive()
    assert not closer.is_alive()
    assert start_errors == []
    assert close_errors == []
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert transport.closed is True


@pytest.mark.parametrize("status_code", [401, 403])
def test_service_refresh_denial_releases_deferred_lease_after_three_attempts(
    status_code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import json

    def jwt_token(exp: int) -> str:
        header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
        body = base64.urlsafe_b64encode(json.dumps({"user": "u1", "exp": exp}).encode()).decode().rstrip("=")
        return f"{header}.{body}.sig"

    expiring_token = jwt_token(int(time.time()) + 10)
    session_file = tmp_path / "binge-session.json"
    SessionStore.for_path(session_file, provider="BINGE").write({"token": expiring_token, "device_id": "dev-1"})

    refresh_calls: list[str] = []

    class DenyingSession:
        headers: dict[str, str] = {}
        proxies: dict[str, str] = {}
        trust_env = False

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            del method, kwargs
            refresh_calls.append(url)
            return FakeResponse(status_code=status_code)

    service = object.__new__(BINGE)
    service.config = {
        "session_file": str(session_file),
        "endpoints": {"refresh": "https://api.example.test/v1/refresh"},
    }
    service.session = DenyingSession()  # type: ignore[assignment]
    service.access_token = expiring_token
    service.device_id = "dev-1"
    service.dazn_id = "dazn-1"
    service._stored_token = expiring_token
    service._token_expiry = time.time() + 10
    service._token_lock = threading.Lock()
    service._input_bridge = None

    # First beat defers on a busy session lock; subsequent retries run real service refreshes.
    lock_attempts = 0
    real_refresh = service._refresh_session_locked

    def defer_once(lock_wait: float | None = None) -> bool:
        nonlocal lock_attempts
        lock_attempts += 1
        if lock_attempts == 1:
            return False
        return real_refresh(lock_wait=lock_wait)

    monkeypatch.setattr(service, "_refresh_session_locked", defer_once)

    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, False, False, False])
    lease = _make_lease(
        transport,
        token_provider=_weak_token_provider(service._session_token),
        initial_token=expiring_token,
        autostart=False,
    )
    lease.stopped = SimpleNamespace(
        wait=lambda _interval: waits.popleft(),
        is_set=lambda: False,
        set=lambda: None,
    )  # type: ignore[assignment]

    lease._run()

    assert len(refresh_calls) == 3
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert transport.closed is True


def test_playback_lease_requires_source_or_transport() -> None:
    with pytest.raises(ValueError, match="requires a session or transport"):
        PlaybackLease(
            CONCURRENCY_URL,
            lambda: None,
            {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
            initial_token="session-token",
            autostart=False,
        )


def _beating_lease(transport: FakeTransport) -> PlaybackLease:
    lease = _make_lease(transport)
    lease.stopped = SimpleNamespace(wait=lambda _interval: False, is_set=lambda: False)  # type: ignore[assignment]
    return lease


def test_playback_lease_refreshes_then_releases_the_lock() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])
    lease = _make_lease(transport)
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)  # type: ignore[assignment]

    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_playback_lease_stops_beating_when_the_lock_is_refused(status_code: int) -> None:
    transport = FakeTransport()
    transport.add("PUT", f"{CONCURRENCY_URL}/refresh/lock-id", FakeResponse(status_code=status_code))
    transport.add("DELETE", f"{CONCURRENCY_URL}/lock-id", FakeResponse(status_code=204))

    _beating_lease(transport)._run()

    assert [method for method, _url, _kwargs in transport.calls] == ["PUT", "DELETE"]


def test_playback_lease_stops_beating_after_three_failed_heartbeats() -> None:
    transport = FakeTransport()
    transport.add("PUT", f"{CONCURRENCY_URL}/refresh/lock-id", *(FakeResponse(status_code=503) for _ in range(3)))
    transport.add("DELETE", f"{CONCURRENCY_URL}/lock-id", FakeResponse(status_code=204))

    _beating_lease(transport)._run()

    assert [method for method, _url, _kwargs in transport.calls] == ["PUT", "PUT", "PUT", "DELETE"]


def test_playback_lease_survives_a_failed_release(caplog: pytest.LogCaptureFixture) -> None:
    transport = FakeTransport()
    transport.add("PUT", f"{CONCURRENCY_URL}/refresh/lock-id", FakeResponse(status_code=404))
    transport.add("DELETE", f"{CONCURRENCY_URL}/lock-id", FakeResponse(status_code=500))

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        _beating_lease(transport)._run()

    assert transport.closed is True
    assert "lease release failed" in caplog.text


def test_playback_lease_heartbeats_use_the_refreshed_access_token() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])
    lease = _make_lease(transport, token_provider=lambda: "fresh-token", initial_token="stale-token")
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)  # type: ignore[assignment]

    sent: list[object] = []
    original_request = transport.request

    def spy(method: str, url: str, **kwargs: Any) -> FakeResponse:
        sent.append(transport.headers.get("Authorization"))
        return original_request(method, url, **kwargs)

    transport.request = spy  # type: ignore[method-assign]

    lease._run()

    assert sent == ["Bearer fresh-token", "Bearer fresh-token"]


def test_playback_lease_keeps_beating_when_refresh_persistence_fails(caplog: pytest.LogCaptureFixture) -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])

    def fail_write() -> str:
        raise OSError("session file write failed")

    lease = _make_lease(transport, token_provider=fail_write, initial_token="stale-token")
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer stale-token"
    assert "token refresh failed" in caplog.text


def test_playback_lease_skips_the_beat_when_the_refresh_is_deferred() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, True])
    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: "current-token",
        ]
    )
    lease = _make_lease(transport, token_provider=lambda: providers.popleft()(), initial_token="current-token")
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)  # type: ignore[assignment]

    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer current-token"


def test_playback_lease_retries_a_deferred_refresh_within_the_beat() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, False, True])
    wait_args: list[float] = []
    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: "fresh-token",
        ]
    )
    lease = _make_lease(transport, token_provider=lambda: providers.popleft()(), initial_token="stale-token")
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
    )  # type: ignore[assignment]

    lease._run()

    assert wait_args == [30, 1.0, 2.0, 30]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer fresh-token"


def test_playback_lease_stays_deferred_through_a_transient_refresh_error() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, False, False, True])
    wait_args: list[float] = []

    def flaky_refresh() -> str:
        raise HTTPError("refresh request failed")

    def outage_refresh() -> str:
        raise ProviderUnavailableError("Binge session refresh is temporarily unavailable (HTTP 503)")

    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            flaky_refresh,
            outage_refresh,
            lambda: "fresh-token",
        ]
    )
    lease = _make_lease(transport, token_provider=lambda: providers.popleft()(), initial_token="stale-token")
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
    )  # type: ignore[assignment]

    lease._run()

    assert wait_args == [30, 1.0, 2.0, 4.0, 30]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer fresh-token"


def test_playback_lease_backs_off_a_persistently_deferred_retry() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, False, False, False, False, False, False, True])
    wait_args: list[float] = []
    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: "fresh-token",
        ]
    )
    lease = _make_lease(transport, token_provider=lambda: providers.popleft()(), initial_token="stale-token")
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
    )  # type: ignore[assignment]

    lease._run()

    assert wait_args == [30, 1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 30]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer fresh-token"


def test_playback_lease_stops_a_deferred_retry_promptly_on_close() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])
    wait_args: list[float] = []
    lease = _make_lease(
        transport,
        token_provider=lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
    )
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: True,
    )  # type: ignore[assignment]

    lease._run()

    assert wait_args == [30, 1.0]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]


def test_close_join_deadline_covers_a_slow_refresh_beat(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport()
    lease = _make_lease(transport)
    lease.thread = threading.Thread(target=lambda: None)
    joins: list[float | None] = []
    monkeypatch.setattr(lease.thread, "join", lambda timeout=None: joins.append(timeout))

    lease.close()

    assert joins[0] is not None and joins[0] >= 30 + 10 + 10


def test_playback_lease_skips_the_put_when_close_lands_mid_refresh() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    stopped = threading.Event()

    def close_during_refresh() -> str:
        stopped.set()
        return "fresh-token"

    lease = _make_lease(transport, token_provider=close_during_refresh)
    lease.stopped = SimpleNamespace(wait=lambda _interval: stopped.is_set(), is_set=stopped.is_set)  # type: ignore[assignment]

    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]


def test_playback_lease_accepts_fingerprinted_source_without_trust_env() -> None:
    source = core_session("Chrome131")
    source.proxies.update({"https": "https://proxy.example.test:443"})

    lease = PlaybackLease(
        CONCURRENCY_URL,
        lambda: None,
        {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
        source,
        initial_token="session-token",
        autostart=False,
    )

    assert lease.session.proxies == {"https": "https://proxy.example.test:443"}
    assert lease.session.trust_env is False
    assert lease.session.headers["Authorization"] == "Bearer session-token"
    lease.session.close()


def test_playback_lease_deferrals_preserve_heartbeat_failure_budget() -> None:
    transport = FakeTransport()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, *(requests.ConnectionError("down") for _ in range(3)))
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    lease = _make_lease(transport)
    lease.stopped = SimpleNamespace(wait=lambda _interval: False, is_set=lambda: False)  # type: ignore[assignment]
    beats = 0

    def provider() -> str:
        nonlocal beats
        beats += 1
        if beats % 2 == 0:
            raise RefreshDeferred("busy")
        return f"token-{beats}"

    lease._token_provider = provider
    lease._run()

    assert [method for method, _url, _kwargs in transport.calls] == ["PUT", "PUT", "PUT", "DELETE"]


def test_session_denied_on_normal_beat_terminates_lease_promptly() -> None:
    transport = FakeTransport()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    lease = _make_lease(transport)
    lease.stopped = SimpleNamespace(wait=lambda _interval: False, is_set=lambda: False, set=lambda: None)  # type: ignore[assignment]
    calls = 0

    def provider() -> str:
        nonlocal calls
        calls += 1
        raise SessionDeniedError("Binge session expired or access was denied")

    lease._token_provider = provider
    lease._run()

    assert calls == 1
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]
    assert transport.closed is True


def test_playback_lease_rejects_oversized_update_interval() -> None:
    with pytest.raises(ValueError, match="invalid playback lock interval"):
        _make_lease(FakeTransport(), interval=10**30)
