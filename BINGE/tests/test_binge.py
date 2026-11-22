from __future__ import annotations

import base64
import importlib.util
import json
import logging
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY

import pytest
from unshackle.core.api.errors import APIErrorCode, categorize_exception
from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
import requests
import session_files
from requests import HTTPError
from rnet.exceptions import BodyError, ConnectionError as RnetConnectionError

import BINGE as binge_module
import BINGE.lease as lease_module
from BINGE import BINGE
from BINGE.lease import PlaybackLease, RefreshDeferred
from langcodes import Language
from unshackle.core.manifests import DASH
from unshackle.core.service import Service
from unshackle.core.session import MaxRetriesError, RnetSession, session as core_session
from unshackle.core.services import load_service
from unshackle.core.titles import Movie
from unshackle.core.tracks import Chapters, Tracks
from unshackle.core.utilities import resolve_sort_langs


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
RAIL_URL = "https://ruleset-rail-router.discovery.indazn.com/jp/v1/Rail"
EVENT_URL = "https://event.discovery.indazn.com/jp/v7/Event"
PLAYBACK_URL = "https://api.playback.indazn.com/v5/Playback"
REFRESH_URL = "https://ott-authz-bff-prod.ar.indazn.com/v5/RefreshAccessToken"
CONCURRENCY_URL = "https://concurrency-v2.playback.indazn.com/v3/concurrency/lock"
SEARCH_URL = "https://search-binge.discovery.indazn.com/v1/search"
PAIRING_URL = "https://second-screen.ar.indazn.com/v2/subscribe/qr"
PAIRING_STATUS_URL = "https://second-screen.ar.indazn.com/v1/subscribed/"
APPROVAL_URL = "https://binge.com.au/signin/device/{}"

CONFIG: dict[str, object] = {
    "auth": {
        "pairing_url": PAIRING_URL,
        "pairing_status_url": PAIRING_STATUS_URL,
        "approval_url": APPROVAL_URL,
    },
    "client": {
        "app_version": "0.150.3",
        "player_id": "@dazn/peng-html5-core/web/web",
        "user_agent": "Dalvik/2.1.0 (Linux; U; Android 12; SHIELD Android TV Build/SR1A.211012.001)",
    },
    "endpoints": {
        "rail": RAIL_URL,
        "event": EVENT_URL,
        "playback": PLAYBACK_URL,
        "refresh": REFRESH_URL,
        "concurrency": CONCURRENCY_URL,
        "search": SEARCH_URL,
    },
}


class FakeResponse:
    def __init__(self, payload: object = None, *, status_code: int = 200, content: bytes = b"") -> None:
        self.payload = payload
        self.status_code = status_code
        self.content = content

    def json(self) -> object:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.responses: dict[tuple[str, str], deque[FakeResponse]] = {}
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.closed = False

    def add(self, method: str, url: str, *responses: FakeResponse) -> None:
        self.responses[(method, url)] = deque(responses)

    def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        method = method.upper()
        self.calls.append((method, url, kwargs))
        return self.responses[(method, url)].popleft()

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: object) -> FakeResponse:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: object) -> FakeResponse:
        return self.request("DELETE", url, **kwargs)

    def close(self) -> None:
        self.closed = True


def make_service(title: str, session: FakeSession) -> BINGE:
    service = BINGE.__new__(BINGE)
    service.title = title
    service.config = CONFIG
    service.session = session
    service.access_token = "session-token"
    service.dazn_id = "user-id"
    service.device_id = "device-id"
    service._token_expiry = None
    service._token_lock = threading.Lock()
    service._stored_token = ""
    service._playback_lease = None
    service._playback_finalizer = None
    return service


def make_session_file(tmp_path: Path, service: BINGE, token: str = "session-token") -> Path:
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": token, "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    service.config = {**CONFIG, "session_file": str(session_file)}
    return session_file


def fake_jwt(**claims: object) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{payload}.signature"


def episode(asset_id: str, number: int) -> dict[str, object]:
    return {
        "AssetId": asset_id,
        "Title": f"Episode {number}",
        "Type": "Episode",
        "Description": f"Episode {number} description",
        "Season": {"SeasonNumber": 7},
        "Episode": {"EpisodeNumber": number},
        "Event": {"ShowTitle": "See No Evil", "ReleaseYear": "2022"},
    }


def test_unshackle_discovers_binge_service() -> None:
    service_class = load_service(REPOSITORY_ROOT / "BINGE/__init__.py")

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "BINGE"
    assert BINGE.cli.name == "BINGE"
    assert BINGE.AUTH_METHODS == ("pairing",)
    assert BINGE.GEOFENCE == ("AU",)


def test_binge_uses_core_tls_fingerprinted_session() -> None:
    transport = BINGE.get_session()

    assert isinstance(transport, RnetSession)
    assert transport.impersonate_name == "OkHttp4_12"


def test_public_config_contains_no_private_session_material() -> None:
    public_config = (REPOSITORY_ROOT / "BINGE/config.yaml").read_text()

    assert 'app_version: "0.150.3"' in public_config
    assert "session_file" not in public_config
    assert "device_id" not in public_config
    assert "\n  token:" not in public_config


def test_authenticate_pairs_when_the_private_session_file_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired_token = fake_jwt(user="user-id", exp=4_000_000_100)
    session = FakeSession()
    service = make_service("asset", session)
    session_file = tmp_path / "binge-session.json"
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    class PairingSession:
        def __init__(self) -> None:
            self.closed = False
            self.headers: dict[str, str] = {}
            self.proxies: dict[str, str] = {}

        def close(self) -> None:
            self.closed = True

    pairing_session = PairingSession()
    monkeypatch.setattr(binge_module.requests, "Session", lambda: pairing_session)
    pairing_sessions: list[object] = []

    class FakePairing:
        code = "session-id"
        approval_url = "https://binge.com.au/signin/device/session-id"
        expires_in = 900
        interval = 5

        def __init__(self, session_arg: object, **_kwargs: object) -> None:
            pairing_sessions.append(session_arg)

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return paired_token

    monkeypatch.setattr(binge_module, "DevicePairing", FakePairing)
    prompts: list[str] = []
    service.wait_for_approval = lambda prompt, poll, **_kwargs: prompts.append(prompt) or poll()

    service.authenticate()

    assert prompts == ["Open https://binge.com.au/signin/device/session-id to approve Binge code session-id"]
    assert pairing_sessions == [pairing_session]
    assert pairing_session.closed
    assert service.access_token == paired_token
    assert json.loads(session_file.read_text()) == {
        "token": paired_token,
        "device_id": ANY,
    }
    assert session_file.stat().st_mode & 0o777 == 0o600


def test_authenticate_repairs_a_denied_private_session_by_pairing_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    paired_token = fake_jwt(user="user-id", exp=4_000_000_100)
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse(status_code=401),
    )
    service = make_service("asset", session)
    service.observe_authentication = authentication_observations.append
    session_file = make_session_file(tmp_path, service, token=fake_jwt(user="saved-user-id"))
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    class FakePairing:
        code = "session-id"
        approval_url = "https://binge.com.au/signin/device/session-id"
        expires_in = 900
        interval = 5

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return paired_token

    monkeypatch.setattr(binge_module, "DevicePairing", FakePairing)
    service.wait_for_approval = lambda _prompt, poll, **_kwargs: poll()

    service.authenticate()

    assert service.access_token == paired_token
    stored_session = json.loads(session_file.read_text())
    assert stored_session["token"] == paired_token
    assert "oauth_refresh_token" not in stored_session
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "renewing",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_authenticate_repairs_a_malformed_saved_token_by_pairing_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    paired_token = fake_jwt(user="user-id", exp=4_000_000_100)
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "malformed", "device_id": "device-id"}))
    session_file.chmod(0o600)
    service = make_service("show-id", FakeSession())
    service.config = {**CONFIG, "session_file": str(session_file)}
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    class FakePairing:
        code = "session-id"
        approval_url = "https://binge.com.au/signin/device/session-id"
        expires_in = 600
        interval = 5

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return paired_token

    monkeypatch.setattr(service, "_device_pairing", lambda _session: FakePairing())
    service.wait_for_approval = lambda _prompt, poll, **_kwargs: poll()

    service.authenticate()

    assert service.access_token == paired_token
    assert json.loads(session_file.read_text()) == {
        "token": paired_token,
        "device_id": ANY,
    }
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_authenticate_repairs_an_obsolete_oauth_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    obsolete_token = fake_jwt(sub="auth0|user-id", exp=4_000_000_000)
    paired_token = fake_jwt(user="user-id", exp=4_000_000_100)
    session_file = tmp_path / "session.json"
    session_file.write_text(
        json.dumps(
            {
                "token": obsolete_token,
                "oauth_refresh_token": "saved-refresh-token",
                "device_id": "device-id",
            }
        )
    )
    session_file.chmod(0o600)
    service = make_service("show-id", FakeSession())
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    class FakePairing:
        code = "session-id"
        approval_url = "https://binge.com.au/signin/device/session-id"
        expires_in = 600
        interval = 5

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return paired_token

    monkeypatch.setattr(service, "_device_pairing", lambda _session: FakePairing())
    service.wait_for_approval = lambda _prompt, poll, **_kwargs: poll()

    service.authenticate()

    stored_session = json.loads(session_file.read_text())
    assert service.access_token == paired_token
    assert service.dazn_id == "user-id"
    assert stored_session == {
        "token": paired_token,
        "device_id": ANY,
    }


def test_authenticate_refreshes_the_private_session_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_token = fake_jwt(user="saved-user-id")
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": saved_token, "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"AuthToken": {"Token": refreshed_token}}),
    )
    service = make_service("show-id", session)
    service.dazn_id = ""
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    service.authenticate()

    assert service.access_token == refreshed_token
    assert service.dazn_id == "user-id"
    assert json.loads(session_file.read_text()) == {
        "token": refreshed_token,
        "device_id": "device-id",
        "profile": "adult",
    }
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert session.calls == [
        (
            "POST",
            REFRESH_URL,
            {
                "json": {"DeviceId": "device-id"},
                "headers": {
                    "Authorization": f"Bearer {saved_token}",
                    "X-BRAND": "binge",
                    "X-DAZNID": "saved-user-id",
                    "x-correlation-id": ANY,
                    "x-dazn-device": "device-id",
                },
                "timeout": 30,
                "max_retries": 0,
            },
        )
    ]


def test_authenticate_does_not_treat_lock_failure_as_a_persistence_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_token = fake_jwt(user="saved-user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": saved_token, "device_id": "device-id"}))
    session_file.chmod(0o600)
    service = make_service("show-id", FakeSession())
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)
    real_open = session_files.os.open

    def fail_lock_open(path: str | bytes | Path, flags: int, mode: int = 0o777) -> int:
        if str(path).endswith(".session-lock"):
            raise OSError("lock storage unavailable")
        return real_open(path, flags, mode)

    monkeypatch.setattr(session_files.os, "open", fail_lock_open)

    with pytest.raises(session_files.SessionFileLockError, match="private session lock"):
        service.authenticate()


def test_refresh_session_retries_the_atomic_write_on_transient_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The minted token is already live in memory when the write runs, so a
    # transient filesystem error must not leave it unpersisted for later runs.
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    real_replace = session_files.os.replace
    attempts = 0

    def flaky_replace(source: object, target: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("transient write failure")
        real_replace(source, target)

    monkeypatch.setattr(session_files.os, "replace", flaky_replace)

    service._refresh_session()

    assert attempts == 2
    assert json.loads(session_file.read_text())["token"] == refreshed_token


def test_pairing_adopts_a_session_installed_while_approval_is_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired_token = fake_jwt(sub="paired-user", exp=4_000_000_100)
    installed_token = fake_jwt(sub="installed-user", exp=4_000_000_200)
    session_file = tmp_path / "binge-session.json"
    service = make_service("asset", FakeSession())
    service.config = {**CONFIG, "session_file": str(session_file)}

    class FakePairing:
        code = "session-id"
        approval_url = "https://binge.com.au/signin/device/session-id"
        expires_in = 900
        interval = 5

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return paired_token

    monkeypatch.setattr(service, "_device_pairing", lambda _session: FakePairing())

    def approve(_prompt: str, poll: Callable[[], str], **_kwargs: object) -> str:
        session_file.write_text(
            json.dumps(
                {
                    "token": installed_token,
                    "device_id": "installed-device",
                }
            ),
            encoding="utf-8",
        )
        session_file.chmod(0o600)
        return poll()

    service.wait_for_approval = approve

    service._pair_interactively(session_file)

    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "token": installed_token,
        "device_id": "installed-device",
    }
    assert service.access_token == installed_token
    assert service.device_id == "installed-device"


def test_session_state_read_rejects_a_symlink_without_reading_its_target(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"token": "saved", "device_id": "device"}), encoding="utf-8")
    target.chmod(0o600)
    session_file = tmp_path / "session.json"
    session_file.symlink_to(target)

    with pytest.raises(ValueError, match="private 0600 file"):
        BINGE._read_session_state(session_file)

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "saved", "device_id": "device"}


def test_pairing_transaction_rechecks_saved_state_before_creating_a_device(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_token = fake_jwt(sub="saved-user", exp=4_000_000_200)
    session_file = tmp_path / "session.json"
    session_file.write_text(
        json.dumps(
            {
                "token": saved_token,
                "device_id": "saved-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service("asset", FakeSession())
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(
        service,
        "_device_pairing",
        lambda _session: pytest.fail("a competing run already saved the session"),
    )

    service._pair_interactively(session_file)

    assert service.access_token == saved_token
    assert service.device_id == "saved-device"


def test_device_pairing_uses_the_configured_service_proxy() -> None:
    service = make_service("asset", FakeSession())
    service.session.proxies["https"] = "https://proxy.example.test:443"
    service.session.trust_env = False
    auth_session = binge_module.requests.Session()
    try:
        service._device_pairing(auth_session)
        assert auth_session.proxies["https"] == "https://proxy.example.test:443"
        assert not auth_session.trust_env
    finally:
        auth_session.close()


def test_device_pairing_uses_the_android_tv_identity() -> None:
    service = make_service("asset", FakeSession())
    auth_session = binge_module.requests.Session()
    try:
        service._device_pairing(auth_session)
        assert auth_session.headers["User-Agent"] == CONFIG["client"]["user_agent"]
        assert auth_session.headers["X-BRAND"] == "binge"
    finally:
        auth_session.close()


def test_authenticate_reraises_a_session_file_lock_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    saved_token = fake_jwt(sub="saved-user", exp=time.time() + 3_600)
    session_file = tmp_path / "binge-session.json"
    session_file.write_text(
        json.dumps(
            {
                "token": saved_token,
                "device_id": "saved-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service("asset", FakeSession())
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        service,
        "_refresh_session",
        lambda: (_ for _ in ()).throw(binge_module._SessionFileBusyError("session file busy")),
    )

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        with pytest.raises(binge_module._SessionFileBusyError, match="session file busy"):
            service.authenticate()

    assert "temporarily unavailable" not in caplog.text


def test_device_pairing_accepts_fingerprinted_transport_without_trust_env() -> None:
    service = make_service("asset", FakeSession())
    service.session = core_session("Chrome131")
    service.session.proxies.update({"https": "https://proxy.example.test:443"})
    auth_session = binge_module.requests.Session()
    try:
        service._device_pairing(auth_session)
        assert auth_session.proxies["https"] == "https://proxy.example.test:443"
        assert not auth_session.trust_env
    finally:
        auth_session.close()
        service.session.close()


def test_session_token_returns_the_minted_token_when_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Rotation invalidates the previous bearer server-side, so when a refresh
    # mints but cannot persist, the lease must switch to the minted in-memory
    # token — beating with the previous bearer would 401 and release the lock.
    refreshed_token = fake_jwt(user="user-id", exp=time.time() + 7200)
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.config = {**CONFIG, "session_file": str(session_file)}
    service._token_expiry = time.time() + 30  # inside the refresh margin

    def fail_replace(_source: object, _target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files.os, "replace", fail_replace)

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        assert service._session_token() == refreshed_token
    assert "session file write failed" in caplog.text


def test_refresh_session_closes_the_descriptor_when_fchmod_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed fchmod must close the mkstemp descriptor before the retry;
    # otherwise each attempt leaks one even when a later attempt succeeds.
    # (The fdopen path closes its descriptor in C, invisible to the os.close
    # spy, so exactly one explicit close proves the failed attempt cleaned up.)
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    real_fchmod = session_files.os.fchmod
    real_close = session_files.os.close
    real_mkstemp = session_files.tempfile.mkstemp
    closed: list[int] = []
    temporary_descriptors: list[int] = []
    fchmod_calls = 0

    def spy_mkstemp(**kwargs: object) -> tuple[int, str]:
        if temporary_descriptors:
            assert temporary_descriptors[0] in closed
        descriptor, name = real_mkstemp(**kwargs)
        temporary_descriptors.append(descriptor)
        return descriptor, name

    def flaky_fchmod(fd: int, mode: int) -> None:
        nonlocal fchmod_calls
        fchmod_calls += 1
        if fchmod_calls == 1:
            raise OSError("permission change failed")
        real_fchmod(fd, mode)

    def spy_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(session_files.os, "fchmod", flaky_fchmod)
    monkeypatch.setattr(session_files.os, "close", spy_close)
    monkeypatch.setattr(session_files.tempfile, "mkstemp", spy_mkstemp)

    service._refresh_session()

    assert len(temporary_descriptors) == 2
    assert json.loads(session_file.read_text())["token"] == refreshed_token


def test_refresh_session_keeps_the_previous_token_when_the_minted_one_is_malformed(tmp_path: Path) -> None:
    # A 200 refresh response carrying an unparseable token must leave every
    # session field untouched: retaining the malformed token would make the
    # next authorized call (and the refresh retry itself) send garbage.
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": "not-a-jwt"}}))
    service = make_service("show-id", session)
    service.config = {**CONFIG, "session_file": str(session_file)}
    service.access_token = "old-token"
    service.dazn_id = "user-id"
    service._token_expiry = 123.0

    with pytest.raises(ValueError, match="invalid renewed session token"):
        service._refresh_session()

    assert service.access_token == "old-token"
    assert service.dazn_id == "user-id"
    assert service._token_expiry == 123.0


def test_session_token_skips_the_refresh_when_the_lock_waiter_already_refreshed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A heartbeat that decided to refresh and then waited on the lock must
    # re-check under the lock: a 401 retry may already have minted a token,
    # and rotating it again would kill the bearer that retry is about to use.
    service = make_service("show-id", FakeSession())
    service.access_token = "token-a"
    service._token_expiry = time.time() + 30  # stale when the beat checks it

    real_lock = service._token_lock

    class FlipLock:
        def __enter__(self) -> None:
            real_lock.__enter__()
            # While this thread waited, the 401 path refreshed the session.
            service.access_token = "token-b"
            service._token_expiry = time.time() + 3600

        def __exit__(self, *_args: object) -> None:
            real_lock.__exit__()

    service._token_lock = FlipLock()
    refreshes: list[str] = []
    monkeypatch.setattr(service, "_refresh_session", lambda: refreshes.append("refreshed"))

    assert service._session_token() == "token-b"
    assert refreshes == []


def test_session_token_defers_heartbeat_when_session_lock_storage_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = make_service("show-id", FakeSession())
    service.access_token = "current-token"
    service._token_expiry = time.time() - 1

    def fail_lock(*_args: object, **_kwargs: object) -> bool:
        raise session_files.SessionFileLockError("private session lock failed")

    monkeypatch.setattr(service, "_refresh_session_locked", fail_lock)

    with pytest.raises(RefreshDeferred, match="session file lock failed"):
        service._session_token()


def test_request_json_reports_access_denial_before_parsing_html() -> None:
    session = FakeSession()
    session.add("GET", PLAYBACK_URL, FakeResponse(ValueError("not JSON"), status_code=403))
    service = make_service("movie-id", session)

    with pytest.raises(ValueError, match="session expired or access was denied"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)


def test_request_json_normalizes_a_failed_body_read() -> None:
    # rnet raises its own body errors, not ValueError, while reading the response body.
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse(BodyError("body stream reset")))
    service = make_service("movie-id", session)

    with pytest.raises(ValueError, match="returned invalid JSON"):
        service._request_json("POST", REFRESH_URL)


def exhausted_retries(status_code: int, reason: str) -> MaxRetriesError:
    response = SimpleNamespace(status_code=status_code, reason=reason)
    return MaxRetriesError(
        f"GET api.example.test failed after 6 attempts: {status_code} {reason}",
        cause=HTTPError(f"Received status code: {status_code}", response=response),
    )


def rnet_connect_error(detail: str, path: str = "play") -> MaxRetriesError:
    # The shape rnet gives a failed connection, as captured from the installed transport.
    cause = RnetConnectionError(
        f'is_connect error: wreq::Error {{ kind: Request, url: "https://api.example.test/{path}?token=private-marker", '
        f"source: crate::util::client::Error(Connect, {detail}) }}"
    )
    return MaxRetriesError("GET api.example.test failed: ConnectionError", cause=cause)


# Each failure, the code a proxy failure must get (None means retryable), and the cause the message must keep.
PROXY = APIErrorCode.INVALID_PROXY
TRANSPORT_FAILURES = [
    pytest.param(
        rnet_connect_error('ConnectError("tcp connect error", Os { code: 61 })'),
        None,
        "(ConnectionError)",
        id="rnet-connection",
    ),
    # A licence address can itself say "proxy"; only rnet's own diagnosis after the address counts.
    pytest.param(
        rnet_connect_error('ConnectError("tcp connect error", Os { code: 61 })', "widevine/proxy"),
        None,
        "(ConnectionError)",
        id="rnet-connection-to-a-proxy-named-address",
    ),
    pytest.param(rnet_connect_error('"unsuccessful tunnel"'), PROXY, "proxy tunnel failed", id="rnet-proxy-refused"),
    pytest.param(
        rnet_connect_error('"proxy authentication required"'), PROXY, "proxy tunnel failed", id="rnet-proxy-sign-in"
    ),
    pytest.param(
        rnet_connect_error('"unexpected eof while tunneling"'), PROXY, "proxy tunnel failed", id="rnet-proxy-dropped"
    ),
    pytest.param(
        requests.ConnectionError("failed for https://api.example.test/play?token=private-marker"),
        None,
        "(ConnectionError)",
        id="connection",
    ),
    pytest.param(
        exhausted_retries(503, "Service Unavailable"), None, "(503 Service Unavailable)", id="retries-exhausted-503"
    ),
    pytest.param(
        exhausted_retries(500, "Internal Server Error"),
        None,
        "(500 Internal Server Error)",
        id="retries-exhausted-500",
    ),
    pytest.param(
        requests.exceptions.ProxyError("proxy refused https://api.example.test/play?token=private-marker"),
        PROXY,
        "(ProxyError)",
        id="proxy",
    ),
]


@pytest.mark.parametrize(("failure", "expected_code", "cause"), TRANSPORT_FAILURES)
def test_request_json_normalizes_rnet_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected_code: APIErrorCode | None,
    cause: str,
    assert_retryable_outage: Callable[..., None],
) -> None:
    session = FakeSession()
    service = make_service("movie-id", session)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(session, "request", fail)

    with pytest.raises(ValueError, match="Binge request failed") as raised:
        service._request_json("GET", PLAYBACK_URL, authorized=True)

    # #472: a fixed "request failed" text read as invalid input, so an outage was never retried.
    assert "private-marker" not in str(raised.value)
    assert "api.example.test" not in str(raised.value)
    assert str(raised.value).endswith(cause)
    if expected_code is None:
        assert_retryable_outage(raised.value)
    else:
        assert categorize_exception(raised.value).error_code == expected_code


def test_request_json_refreshes_an_expired_session_once_and_retries(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    refreshed_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    session.add(
        "GET",
        PLAYBACK_URL,
        FakeResponse({}, status_code=401),
        FakeResponse({"ok": True}),
    )
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("movie-id", session)
    service.observe_authentication = authentication_observations.append
    session_file = make_session_file(tmp_path, service)

    result = service._request_json("GET", PLAYBACK_URL, authorized=True)

    assert result == {"ok": True}
    get_calls = [call for call in session.calls if call[0] == "GET"]
    assert [call[2]["headers"]["Authorization"] for call in get_calls] == [
        "Bearer session-token",
        f"Bearer {refreshed_token}",
    ]
    refresh_calls = [call for call in session.calls if call[0] == "POST"]
    assert len(refresh_calls) == 1
    assert service.access_token == refreshed_token
    # The refreshed JWT's exp claim drives the proactive-refresh margin.
    assert service._token_expiry == 4_000_000_000
    # The persisted session keeps its extra fields and private permissions.
    assert json.loads(session_file.read_text()) == {
        "token": refreshed_token,
        "device_id": "device-id",
        "profile": "adult",
    }
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "renewing",
        "authenticated",
    ]


def test_request_json_keeps_recovery_pending_until_a_later_authorized_request_succeeds(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    refreshed_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    session.add(
        "GET",
        PLAYBACK_URL,
        FakeResponse({}, status_code=401),
        FakeResponse({}, status_code=503),
        FakeResponse({"ok": True}),
    )
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("movie-id", session)
    service.observe_authentication = authentication_observations.append
    make_session_file(tmp_path, service)

    with pytest.raises(ValueError, match="HTTP 503"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "renewing"]

    assert service._request_json("GET", PLAYBACK_URL, authorized=True) == {"ok": True}
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "renewing",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "pairing"


def test_request_json_retries_with_the_minted_token_when_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A 401 retry whose refresh mints but cannot persist must still retry
    # with the usable in-memory token — rotation killed the old bearer
    # server-side, so aborting would lose the title to a disk problem the
    # request itself can outlive.
    refreshed_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    session.add(
        "GET",
        PLAYBACK_URL,
        FakeResponse({}, status_code=401),
        FakeResponse({"ok": True}),
    )
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("movie-id", session)
    make_session_file(tmp_path, service)

    def fail_replace(_source: object, _target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files.os, "replace", fail_replace)

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        result = service._request_json("GET", PLAYBACK_URL, authorized=True)

    assert result == {"ok": True}
    get_calls = [call for call in session.calls if call[0] == "GET"]
    assert [call[2]["headers"]["Authorization"] for call in get_calls] == [
        "Bearer session-token",
        f"Bearer {refreshed_token}",
    ]
    assert "session file write failed" in caplog.text


def test_request_json_raises_denial_when_the_retry_is_also_unauthorized(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    refreshed_token = fake_jwt(user="user-id")
    session = FakeSession()
    session.add(
        "GET",
        PLAYBACK_URL,
        FakeResponse({}, status_code=401),
        FakeResponse({}, status_code=401),
    )
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("movie-id", session)
    service.observe_authentication = authentication_observations.append
    make_session_file(tmp_path, service)

    with pytest.raises(ValueError, match="session expired or access was denied"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)

    assert [call[0] for call in session.calls] == ["GET", "POST", "GET"]
    # A JWT without an exp claim disables the proactive-refresh margin.
    assert service._token_expiry is None
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "renewing",
        "session_rejected",
    ]


def test_request_json_reports_denial_when_the_refresh_is_rejected(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session = FakeSession()
    session.add("GET", PLAYBACK_URL, FakeResponse({}, status_code=401))
    session.add("POST", REFRESH_URL, FakeResponse({}, status_code=401))
    service = make_service("movie-id", session)
    service.observe_authentication = authentication_observations.append
    make_session_file(tmp_path, service)

    with pytest.raises(ValueError, match="session expired or access was denied"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)

    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "renewing",
        "session_rejected",
    ]

    assert [call[0] for call in session.calls] == ["GET", "POST"]


def test_request_json_does_not_report_generic_refresh_failure_as_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session = FakeSession()
    session.add("GET", PLAYBACK_URL, FakeResponse({}, status_code=401))
    service = make_service("movie-id", session)
    service.observe_authentication = authentication_observations.append
    make_session_file(tmp_path, service)
    monkeypatch.setattr(
        service,
        "_refresh_session",
        lambda: (_ for _ in ()).throw(ValueError("temporary provider failure")),
    )

    with pytest.raises(ValueError, match="session expired or access was denied"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)

    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "renewing",
    ]


def test_session_token_refreshes_only_inside_the_expiry_margin(tmp_path: Path) -> None:
    refreshed_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("movie-id", session)
    make_session_file(tmp_path, service)

    service._token_expiry = time.time() + 30
    assert service._session_token() == refreshed_token
    assert [call[1] for call in session.calls] == [REFRESH_URL]

    service._token_expiry = 4_000_000_000
    assert service._session_token() == refreshed_token
    assert len(session.calls) == 1


def test_token_refresh_is_sent_once_without_core_retries(tmp_path: Path) -> None:
    # The core retries five times by default; one 30s try must fit lease cleanup's 60s join.
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": fake_jwt(user="user-id")}}))
    service = make_service("movie-id", session)
    make_session_file(tmp_path, service)

    service._refresh_session()

    ((_method, _url, request),) = session.calls
    assert (request["timeout"], request.get("max_retries")) == (30, 0)


def test_weak_token_provider_does_not_retain_the_service() -> None:
    from BINGE import _weak_token_provider

    service = make_service("movie-id", FakeSession())
    provider = _weak_token_provider(service._session_token)

    assert provider() == "session-token"

    del service
    assert provider() is None


def test_get_titles_maps_all_show_seasons_and_episodes() -> None:
    session = FakeSession()
    session.add(
        "GET",
        RAIL_URL,
        FakeResponse({"Tiles": [{"AssetId": "show-id", "Title": "See No Evil", "Type": "Show"}]}),
        FakeResponse(
            {
                "Tiles": [
                    {"AssetId": "season-7", "SeasonNumber": 7},
                    {"AssetId": "season-8", "SeasonNumber": 8},
                ]
            }
        ),
        FakeResponse({"Tiles": [episode("episode-1", 1)]}),
        FakeResponse({"Tiles": [episode("episode-2", 2)]}),
    )
    service = make_service("show-id", session)

    titles = service.get_titles()

    assert len(titles) == 2
    assert titles[0].id == "episode-1"
    assert titles[0].title == "See No Evil"
    assert titles[0].season == 7
    assert titles[0].number == 1
    assert titles[0].year == 2022
    assert titles[0].language is None
    assert titles[1].id == "episode-2"
    assert [call[2]["params"]["id"] for call in session.calls] == ["Hero", "Seasons", "Episodes", "Episodes"]


def show_listing_service(season_tile: dict[str, object], episode_tile: dict[str, object]) -> BINGE:
    session = FakeSession()
    session.add(
        "GET",
        RAIL_URL,
        FakeResponse({"Tiles": [{"AssetId": "show-id", "Title": "See No Evil", "Type": "Show"}]}),
        FakeResponse({"Tiles": [season_tile]}),
        FakeResponse({"Tiles": [episode_tile]}),
    )
    return make_service("show-id", session)


def test_get_titles_lists_a_season_tile_that_has_no_season_number() -> None:
    # #486: the tile's number was required but never used; each episode carries its own season number.
    titles = show_listing_service({"AssetId": "season-7"}, episode("episode-1", 1)).get_titles()

    assert [(title.id, title.season, title.number) for title in titles] == [("episode-1", 7, 1)]


def test_get_titles_still_rejects_an_episode_without_a_season_number() -> None:
    service = show_listing_service({"AssetId": "season-7"}, {**episode("episode-1", 1), "Season": {}})

    with pytest.raises(ValueError, match="invalid episode numbering"):
        service.get_titles()


def test_watch_path_segment_not_slug_decides_episode_routing() -> None:
    # A show whose slug starts with "watch" (Watchmen is on Binge) is still a
    # show page: only a literal /watch/ path segment routes to the episode
    # Event API.
    assert BINGE._parse_title_value("https://www.binge.com.au/en-AU/show-detail/watchmen/ArticleId:show-id") == (
        "show-id",
        False,
    )
    assert BINGE._parse_title_value("https://www.binge.com.au/en-AU/watch/see-no-evil/ArticleId:episode-id") == (
        "episode-id",
        True,
    )


def test_get_titles_rejects_non_binge_urls_without_requesting() -> None:
    session = FakeSession()
    service = make_service("https://example.com/en-AU/show-detail/example/ArticleId:show-id/show-id", session)

    with pytest.raises(ValueError, match="Binge title URL"):
        service.get_titles()

    assert session.calls == []


def test_get_tracks_adds_the_cdn_signature_and_removes_the_manifest_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession()
    playback_response = FakeResponse(
        {
            "PlaybackDetails": [
                {
                    "ManifestUrl": "https://media.example.test/manifest.mpd?aws.manifestfilter=video_height:1-2&existing=yes",
                    "CdnToken": {"Name": "cdn-token", "Value": "signed-value"},
                    "LaUrl": "https://license.drm.indazn.com/widevine",
                }
            ],
            "PlaybackLock": {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
        }
    )
    session.add("GET", PLAYBACK_URL, playback_response)
    session.add("POST", PLAYBACK_URL, playback_response)
    service = make_service("movie-id", session)
    title = Movie("movie-id", BINGE, "Example", language=None, data={})
    tracks = [SimpleNamespace(is_original_lang=True)]
    fallback_languages: list[object] = []

    def to_tracks(*, language: object) -> list[SimpleNamespace]:
        fallback_languages.append(language)
        return tracks

    dash = SimpleNamespace(
        url="",
        manifest=DASH.from_text(language_manifest(("en", True)), "https://media.example.test/manifest.mpd").manifest,
        to_tracks=to_tracks,
    )
    manifest_urls: list[str] = []

    def from_url(url: str, **_kwargs: object) -> SimpleNamespace:
        manifest_urls.append(url)
        dash.url = url
        return dash

    leases: list[FakePlaybackLease] = []

    class FakePlaybackLease:
        def __init__(
            self,
            endpoint: str,
            token_provider: Callable[[], str | None],
            lock: object,
            source: object,
            *,
            initial_token: str,
        ) -> None:
            self.endpoint = endpoint
            self.token_provider = token_provider
            self.lock = lock
            self.source = source
            self.initial_token = initial_token
            self.closed = False
            leases.append(self)

        def request_close(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(binge_module.DASH, "from_url", from_url)
    monkeypatch.setattr(binge_module, "PlaybackLease", FakePlaybackLease)

    returned = service.get_tracks(title)

    assert returned is tracks
    method, url, request = session.calls[0]
    assert method == "POST"
    assert url == PLAYBACK_URL
    assert request["json"] == {}
    assert request["params"]["PlayerId"] == "@dazn/peng-html5-core/web/web"
    assert request["params"]["Platform"] == "androidtv"
    assert request["params"]["Model"] == "SHIELD Android TV"
    assert request["params"]["Manufacturer"] == "NVIDIA"
    assert request["headers"]["X-DAZNID"] == "user-id"
    assert session.headers["User-Agent"] == CONFIG["client"]["user_agent"]
    assert "X-DAZNID" not in session.headers
    assert manifest_urls == [
        "https://media.example.test/manifest.mpd?aws.manifestfilter=video_height%3A1-2&existing=yes&cdn-token=signed-value"
    ]
    assert dash.url == "https://media.example.test/manifest.mpd?existing=yes&cdn-token=signed-value"
    assert fallback_languages == [Language.get("en")]
    assert title.data["playback"]["LaUrl"] == "https://license.drm.indazn.com/widevine"
    assert leases[0].endpoint == CONCURRENCY_URL
    assert leases[0].lock == {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30}
    assert leases[0].source is session
    assert leases[0].initial_token == "session-token"
    # The provider hands the lease the service's current access token.
    assert leases[0].token_provider() == "session-token"
    service.close()
    assert leases[0].closed is True


@pytest.mark.parametrize(
    "playback",
    [
        {"ManifestUrl": "http://media.example.test/manifest.mpd"},
        {"ManifestUrl": "https://media.example.test/manifest.mpd", "CdnToken": {"Name": "cdn-token"}},
    ],
)
def test_get_tracks_releases_the_new_lock_when_playback_details_are_invalid(
    monkeypatch: pytest.MonkeyPatch, playback: dict[str, object]
) -> None:
    session = FakeSession()
    session.add(
        "POST",
        PLAYBACK_URL,
        FakeResponse(
            {
                "PlaybackDetails": [playback],
                "PlaybackLock": {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
            }
        ),
    )
    service = make_service("movie-id", session)
    closed: list[bool] = []

    class FakePlaybackLease:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def request_close(self) -> None:
            return None

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(binge_module, "PlaybackLease", FakePlaybackLease)

    with pytest.raises(ValueError):
        service.get_tracks(Movie("movie-id", BINGE, "Example", language=None, data={}))

    assert closed == [True]


def language_manifest(*audio: tuple[str, bool]) -> str:
    adaptation_sets = "".join(
        f"""
        <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="{language}">
          {'<Role schemeIdUri="urn:mpeg:dash:role:2011" value="main" />' if is_main else ""}
          <SegmentTemplate timescale="1000" duration="4000" initialization="{language}-init.mp4" media="{language}-$Number$.m4s" />
          <Representation id="audio-{language}" codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="48000" />
        </AdaptationSet>
        """
        for language, is_main in audio
    )
    return f"""
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT60S">
          <Period id="content" duration="PT60S">
            <AdaptationSet contentType="video" mimeType="video/mp4" segmentAlignment="true">
              <SegmentTemplate timescale="1000" duration="4000" initialization="v-init.mp4" media="v-$Number$.m4s" />
              <Representation id="video" codecs="avc1.64001f" bandwidth="1000000" width="1280" height="720" />
            </AdaptationSet>
            {adaptation_sets}
          </Period>
        </MPD>
        """


def service_with_manifest(monkeypatch: pytest.MonkeyPatch, manifest: str) -> BINGE:
    session = FakeSession()
    session.add(
        "POST",
        PLAYBACK_URL,
        FakeResponse(
            {
                "PlaybackDetails": [
                    {
                        "ManifestUrl": "https://media.example.test/manifest.mpd",
                        "LaUrl": "https://license.drm.indazn.com/widevine",
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(binge_module.DASH, "from_url", lambda url, **_kwargs: DASH.from_text(manifest, url))
    return make_service("movie-id", session)


@pytest.mark.parametrize(
    ("audio", "original"),
    [
        ((("fr", True), ("en", False)), "fr"),
        ((("en", True),), "en"),
        ((("ko", False),), "ko"),
    ],
)
def test_default_orig_selection_follows_the_manifest_language(
    monkeypatch: pytest.MonkeyPatch,
    audio: tuple[tuple[str, bool], ...],
    original: str,
) -> None:
    title = Movie("movie-id", BINGE, "Example", language=None, data={})

    tracks = service_with_manifest(monkeypatch, language_manifest(*audio)).get_tracks(title)

    assert title.language == Language.get(original)
    resolved = resolve_sort_langs(["orig"], title.language)
    assert Tracks.by_language(tracks.videos, resolved)
    selected_audio = Tracks.by_language(tracks.audio, resolved)
    assert [str(track.language) for track in selected_audio] == [original]
    assert [str(track.language) for track in tracks.audio if track.is_original_lang] == [original]


@pytest.mark.parametrize(
    "audio",
    [
        (("en", False), ("es", False)),
        (("en", True), ("es", True)),
    ],
)
def test_ambiguous_manifest_keeps_explicit_language_selection_working(
    monkeypatch: pytest.MonkeyPatch,
    audio: tuple[tuple[str, bool], ...],
) -> None:
    title = Movie("movie-id", BINGE, "Example", language=None, data={})

    tracks = service_with_manifest(monkeypatch, language_manifest(*audio)).get_tracks(title)

    assert title.language is None
    assert not any(track.is_original_lang for track in (*tracks.videos, *tracks.audio))
    assert Tracks.by_language(tracks.videos, ["en"])
    assert [str(track.language) for track in Tracks.by_language(tracks.audio, ["en"])] == ["en"]


def test_widevine_license_is_limited_to_indazn_https() -> None:
    session = FakeSession()
    license_url = "https://license.drm.indazn.com/widevine"
    session.add("POST", license_url, FakeResponse(content=b"license"))
    service = make_service("movie-id", session)
    title = Movie("movie-id", BINGE, "Example", data={"playback": {"LaUrl": license_url}})

    result = service.get_widevine_license(challenge=b"challenge", title=title, track=SimpleNamespace())

    assert result == b"license"
    assert session.calls == [
        (
            "POST",
            license_url,
            {
                "data": b"challenge",
                "headers": {
                    "X-BRAND": "binge",
                    "X-DAZNID": "user-id",
                },
                "timeout": 30,
            },
        )
    ]

    title.data["playback"]["LaUrl"] = "https://license.drm.indazn.com.example.test/widevine"
    with pytest.raises(ValueError, match="licence endpoint"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=SimpleNamespace())


@pytest.mark.parametrize(("failure", "expected_code", "cause"), TRANSPORT_FAILURES)
def test_widevine_license_normalizes_rnet_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected_code: APIErrorCode | None,
    cause: str,
    assert_retryable_outage: Callable[..., None],
) -> None:
    session = FakeSession()
    service = make_service("movie-id", session)
    title = Movie(
        "movie-id",
        BINGE,
        "Example",
        data={"playback": {"LaUrl": "https://license.drm.indazn.com/widevine"}},
    )

    def fail(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(session, "post", fail)

    with pytest.raises(ValueError, match="licence request failed") as raised:
        service.get_widevine_license(challenge=b"challenge", title=title, track=SimpleNamespace())

    # #472: a fixed "request failed" text read as invalid input, so an outage was never retried.
    assert "private-marker" not in str(raised.value)
    assert "api.example.test" not in str(raised.value)
    assert str(raised.value).endswith(cause)
    if expected_code is None:
        assert_retryable_outage(raised.value)
    else:
        assert categorize_exception(raised.value).error_code == expected_code


def test_playback_lease_refreshes_then_releases_the_lock() -> None:
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)
    lease.session = transport
    lease._token_provider = lambda: None

    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]


def beating_lease(transport: FakeSession) -> PlaybackLease:
    # Never stopped: the lease must end the loop by itself.
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: False, is_set=lambda: False)
    lease.session = transport
    lease._token_provider = lambda: None
    return lease


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_playback_lease_stops_beating_when_the_lock_is_refused(status_code: int) -> None:
    transport = FakeSession()
    transport.add("PUT", f"{CONCURRENCY_URL}/refresh/lock-id", FakeResponse(status_code=status_code))
    transport.add("DELETE", f"{CONCURRENCY_URL}/lock-id", FakeResponse(status_code=204))

    beating_lease(transport)._run()

    assert [method for method, _url, _kwargs in transport.calls] == ["PUT", "DELETE"]


def test_playback_lease_stops_beating_after_three_failed_heartbeats() -> None:
    transport = FakeSession()
    transport.add("PUT", f"{CONCURRENCY_URL}/refresh/lock-id", *(FakeResponse(status_code=503) for _ in range(3)))
    transport.add("DELETE", f"{CONCURRENCY_URL}/lock-id", FakeResponse(status_code=204))

    beating_lease(transport)._run()

    assert [method for method, _url, _kwargs in transport.calls] == ["PUT", "PUT", "PUT", "DELETE"]


def test_playback_lease_survives_a_failed_release(caplog: pytest.LogCaptureFixture) -> None:
    transport = FakeSession()
    transport.add("PUT", f"{CONCURRENCY_URL}/refresh/lock-id", FakeResponse(status_code=404))
    transport.add("DELETE", f"{CONCURRENCY_URL}/lock-id", FakeResponse(status_code=500))

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        beating_lease(transport)._run()

    assert transport.closed is True
    assert "lease release failed" in caplog.text


def test_playback_lease_heartbeats_use_the_refreshed_access_token() -> None:
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    transport.headers["Authorization"] = "Bearer stale-token"
    waits = deque([False, True])
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)
    lease.session = transport
    lease._token_provider = lambda: "fresh-token"

    sent: list[object] = []
    original_request = transport.request

    def spy(method: str, url: str, **kwargs: object) -> FakeResponse:
        sent.append(transport.headers.get("Authorization"))
        return original_request(method, url, **kwargs)

    transport.request = spy

    lease._run()

    # The heartbeat refreshed its bearer before the PUT, and the release
    # inherits the refreshed header.
    assert sent == ["Bearer fresh-token", "Bearer fresh-token"]


def test_playback_lease_keeps_beating_when_refresh_persistence_fails(caplog: pytest.LogCaptureFixture) -> None:
    # _refresh_session writes the session file inside the heartbeat, so a
    # filesystem failure (full disk, read-only directory) surfaces there as
    # OSError. It must be treated like any other refresh failure: keep the
    # last token and retry on the next beat, never kill the heartbeat thread.
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    transport.headers["Authorization"] = "Bearer stale-token"
    waits = deque([False, True])
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)
    lease.session = transport

    def fail_write() -> str:
        raise OSError("session file write failed")

    lease._token_provider = fail_write

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer stale-token"
    # A persistent outage must surface during the run, not fail silently.
    assert "token refresh failed" in caplog.text


def test_playback_lease_skips_the_beat_when_the_refresh_is_deferred() -> None:
    # When another run holds the session file, the provider raises
    # RefreshDeferred; the lease must not PUT with that beat's bearer (it may
    # already be invalidated by the peer's rotation) and instead retries the
    # refresh within the beat, beating once the provider answers (#215).
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    transport.headers["Authorization"] = "Bearer current-token"
    waits = deque([False, False, True])
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft(), is_set=lambda: False)
    lease.session = transport

    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: "current-token",
        ]
    )
    lease._token_provider = lambda: providers.popleft()()

    lease._run()

    # One PUT only: the deferral was retried away inside the beat, no stale
    # bearer was sent, and the release followed.
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer current-token"


def test_playback_lease_retries_a_deferred_refresh_within_the_beat() -> None:
    # Kody review on #219: a deferred refresh used to skip to the next full
    # interval, so a lock released promptly afterwards saw the next PUT two
    # intervals late and could expire. The beat retries the refresh on a
    # short, stop-interruptible schedule instead.
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    transport.headers["Authorization"] = "Bearer stale-token"
    waits = deque([False, False, False, True])
    wait_args: list[float] = []
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
    )
    lease.session = transport
    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            lambda: "fresh-token",
        ]
    )
    lease._token_provider = lambda: providers.popleft()()

    lease._run()

    # The two retries ran on the short schedule inside the same beat — not
    # after another full interval — backing off after the first, and the
    # PUT then carried the fresh bearer before the lease released on the
    # next interval.
    assert wait_args == [30, 1.0, 2.0, 30]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer fresh-token"


def test_playback_lease_stays_deferred_through_a_transient_refresh_error() -> None:
    # Kody review on #219: after a deferral the bearer is specifically
    # untrusted (the peer may be rotating it right now), so a transient
    # refresh error must keep the beat deferred rather than exit the retry
    # loop "successfully" and PUT the stale bearer into a 401.
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    transport.headers["Authorization"] = "Bearer stale-token"
    waits = deque([False, False, False, True])
    wait_args: list[float] = []
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
    )
    lease.session = transport

    def flaky_refresh() -> str:
        raise HTTPError("refresh request failed")

    providers = deque(
        [
            lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file")),
            flaky_refresh,
            lambda: "fresh-token",
        ]
    )
    lease._token_provider = lambda: providers.popleft()()

    lease._run()

    # The transient error kept the beat deferred (a second, backed-off
    # wait), and the only PUT carried the post-deferral token, never the
    # stale one.
    assert wait_args == [30, 1.0, 2.0, 30]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer fresh-token"


def test_playback_lease_backs_off_a_persistently_deferred_retry() -> None:
    # Kody review on #219: a persistent deferral or refresh failure must
    # not poll the provider and log every second — thirty times the
    # heartbeat cadence. The retry backs off exponentially, capped at half
    # the interval so the PUT still lands well inside the lease cutoff.
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    transport.headers["Authorization"] = "Bearer stale-token"
    waits = deque([False, False, False, False, False, False, False, True])
    wait_args: list[float] = []
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: False,
    )
    lease.session = transport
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
    lease._token_provider = lambda: providers.popleft()()

    lease._run()

    # The retry doubled from the one-second base up to the fifteen-second
    # cap (interval / 2), then stayed there — not a flat one-second poll.
    assert wait_args == [30, 1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 30]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]
    assert transport.headers["Authorization"] == "Bearer fresh-token"


def test_playback_lease_stops_a_deferred_retry_promptly_on_close() -> None:
    # A close() landing while a deferred refresh is retried must interrupt
    # the short wait and release the lock without another PUT.
    transport = FakeSession()
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])
    wait_args: list[float] = []
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(
        wait=lambda interval: (wait_args.append(interval), waits.popleft())[1],
        is_set=lambda: True,
    )
    lease.session = transport
    lease._token_provider = lambda: (_ for _ in ()).throw(RefreshDeferred("another run holds the session file"))

    lease._run()

    # The retry wait was the short schedule, and its interruption ended the
    # beat without a PUT: the only call is the release.
    assert wait_args == [30, 1.0]
    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]


def test_close_join_deadline_covers_a_slow_refresh_beat(monkeypatch: pytest.MonkeyPatch) -> None:
    # A beat can hold the thread for a capped token refresh (30s request
    # timeout in BINGE._send) plus the heartbeat PUT (10s), and the release
    # DELETE (10s) follows the loop. close() must wait out that worst case
    # or it fails the next title whenever a slow refresh is mid-flight.
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.stopped = threading.Event()
    lease.thread = threading.Thread(target=lambda: None)
    joins: list[float | None] = []
    monkeypatch.setattr(lease.thread, "join", lambda timeout=None: joins.append(timeout))

    lease.close()

    assert joins[0] is not None and joins[0] >= 30 + 10 + 10


def test_playback_lease_skips_the_put_when_close_lands_mid_refresh() -> None:
    # close() during a slow token refresh must not fire one more heartbeat
    # PUT for a lock that is about to be released.
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    stopped = threading.Event()
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: stopped.is_set(), is_set=stopped.is_set)
    lease.session = transport

    def close_during_refresh() -> str:
        stopped.set()  # request_close() lands while the refresh is in flight
        return "fresh-token"

    lease._token_provider = close_during_refresh

    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [("DELETE", release_url)]


def test_playback_lease_accepts_fingerprinted_source_without_trust_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = core_session("Chrome131")
    source.proxies.update({"https": "https://proxy.example.test:443"})
    monkeypatch.setattr(lease_module.atexit, "register", lambda _callback: None)
    monkeypatch.setattr(lease_module.threading.Thread, "start", lambda _thread: None)

    lease = PlaybackLease(
        CONCURRENCY_URL,
        lambda: None,
        {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
        source,
        initial_token="session-token",
    )

    assert lease.session.proxies == {"https": "https://proxy.example.test:443"}
    assert lease.session.trust_env is False
    assert lease.session.headers["Authorization"] == "Bearer session-token"
    lease.session.close()


def test_close_clears_the_lease_even_when_lease_cleanup_raises() -> None:
    # A lease whose join times out must not poison the rest of a batch: the
    # first close() still reports the failure, but later close() calls (every
    # following get_tracks) must not join the same hung lease again.
    service = make_service("movie-id", FakeSession())

    class HungLease:
        closes = 0

        def close(self) -> None:
            self.closes += 1
            raise ValueError("Binge playback lease cleanup did not finish")

    lease = HungLease()
    service._playback_lease = lease

    with pytest.raises(ValueError, match="cleanup did not finish"):
        service.close()
    assert service._playback_lease is None

    service.close()
    assert lease.closes == 1


def test_get_chapters_returns_an_empty_collection() -> None:
    service = make_service("movie-id", FakeSession())

    assert isinstance(service.get_chapters(SimpleNamespace()), Chapters)


# ---------------------------------------------------------------------------
# search() — the binge-specific discovery index (no login needed)
# ---------------------------------------------------------------------------


def search_item(asset_id: str, item_type: str, title: object, synopsis: object = None) -> dict[str, object]:
    return {
        "Id": asset_id,
        "AssetId": asset_id,
        "Type": item_type,
        "Title": title,
        "Synopsis": synopsis,
        "NavParams": f"PageType:ShowDetail;ContentType:Show;ContentId:{asset_id}",
    }


def search_payload(*items: dict[str, object]) -> dict[str, object]:
    return {
        "categories": {"all": [item["Id"] for item in items], "shows": [], "movies": [], "live": [], "collections": []},
        "metadata": {item["Id"]: item for item in items},
    }


def test_search_is_anonymous_and_yields_shows_and_movies() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                search_item("show-id-1", "Show", "Colin From Accounts", "A comedy."),
                search_item("movie-id-1", "Movie", "Twelve Monkeys"),
                search_item("catchup-id", "CatchUp", "Fiji Day 9"),
            )
        ),
    )
    service = make_service("colin", session)

    results = list(service.search())

    assert BINGE.ANONYMOUS_SEARCH is True
    assert [(r.id, r.title, r.label, r.url, r.description) for r in results] == [
        (
            "show-id-1",
            "Colin From Accounts",
            "TV Show",
            "https://binge.com.au/title/ArticleId:show-id-1",
            "A comedy.",
        ),
        ("movie-id-1", "Twelve Monkeys", "Movie", "https://binge.com.au/title/ArticleId:movie-id-1", None),
    ]
    method, url, kwargs = session.calls[0]
    assert url == SEARCH_URL
    assert kwargs["params"] == {"searchTerm": "colin", "langCode": "en", "country": "au", "brand": "binge"}
    headers = kwargs["headers"]
    assert headers == {"X-BRAND": "binge"}


def test_search_skips_junk_and_duplicate_items() -> None:
    session = FakeSession()
    payload = search_payload(
        search_item("show-id-1", "Show", "The Twelve"),
        search_item("show-id-1", "Show", "The Twelve"),
        search_item("bad-id-1", "Show", ""),
        search_item("bad id 2", "Show", "Broken ID"),
        search_item("mismatch-id", "Show", "Mismatched"),
    )
    payload["metadata"]["mismatch-id"]["Id"] = "other-id"
    payload["metadata"]["orphan"] = search_item("orphan", "Movie", "Not In All")
    session.add("GET", SEARCH_URL, FakeResponse(payload))
    service = make_service("the twelve", session)

    results = list(service.search())

    assert [(r.id, r.title) for r in results] == [("show-id-1", "The Twelve")]


def test_search_empty_when_no_results() -> None:
    session = FakeSession()
    session.add("GET", SEARCH_URL, FakeResponse(search_payload()))
    service = make_service("zzqxv", session)

    assert list(service.search()) == []


@pytest.mark.parametrize(
    "payload",
    [{}, {"categories": {}, "metadata": {}}, {"categories": {"all": []}}],
    ids=["empty-reply", "no-result-list", "no-metadata"],
)
def test_search_rejects_a_reply_without_its_result_keys(payload: dict[str, object]) -> None:
    # #485: empty defaults turned such a reply into "no results", which reads as "not on Binge".
    # A real no-hit reply still carries an empty "all" list and an empty "metadata" object.
    session = FakeSession()
    session.add("GET", SEARCH_URL, FakeResponse(payload))
    service = make_service("zzqxv", session)

    with pytest.raises(ValueError, match="search"):
        list(service.search())


def test_search_result_urls_feed_back_into_title_parsing() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(search_payload(search_item("w2bszq8dmctavdn40tx3ejz825", "Show", "The Twelve"))),
    )
    service = make_service("the twelve", session)

    (result,) = list(service.search())

    assert result.url is not None
    assert BINGE._parse_title_value(result.url) == ("w2bszq8dmctavdn40tx3ejz825", False)
    assert BINGE._parse_title_value(result.id) == ("w2bszq8dmctavdn40tx3ejz825", False)


def test_get_titles_still_fails_closed_on_free_text() -> None:
    service = make_service("game of thrones", FakeSession())

    with pytest.raises(ValueError, match="Binge title URL or asset ID"):
        service.get_titles()


def test_a_failed_session_store_does_not_kill_the_refreshed_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #169: the refreshed token is already in memory when the store runs; a
    # disk error must not kill the run with only the old token on disk.
    saved_token = fake_jwt(user="saved-user-id")
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": saved_token, "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.dazn_id = ""
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files.tempfile, "mkstemp", failing_mkstemp)

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        service.authenticate()

    assert service.access_token == refreshed_token
    assert service.dazn_id == "user-id"
    # #400: the adapter re-pairs on rejection, so the warning must not send the user to re-import.
    warnings = [record.getMessage() for record in caplog.records if record.name == "BINGE"]
    assert warnings == [
        "Binge session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    # The on-disk state keeps the old token; the next login stores again.
    assert json.loads(session_file.read_text())["token"] == saved_token


def pair_with_a_failing_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_session: bool, failure: Exception
) -> tuple[BINGE, FakeSession, Path, str, dict[str, bool]]:
    """A service about to pair while the session store fails; clear `store["fails"]` to let writes through."""
    paired_token = fake_jwt(user="user-id", exp=4_000_000_100)
    session = FakeSession()
    service = make_service("asset", session)
    session_file = tmp_path / "binge-session.json"
    service.config = {**CONFIG, "session_file": str(session_file)}
    if saved_session:
        session.add("POST", REFRESH_URL, FakeResponse(status_code=401))
        session_file = make_session_file(tmp_path, service, token=fake_jwt(user="saved-user-id"))
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    class FakePairing:
        code = "session-id"
        approval_url = "https://binge.com.au/signin/device/session-id"
        expires_in = 900
        interval = 5

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def start(self) -> None:
            pass

        def poll(self) -> str:
            return paired_token

    monkeypatch.setattr(binge_module, "DevicePairing", FakePairing)
    service.wait_for_approval = lambda _prompt, poll, **_kwargs: poll()
    store = {"fails": True}
    write = binge_module.write_private_json

    def failing_write(path: Path, state: dict[str, object]) -> None:
        if store["fails"]:
            raise failure
        write(path, state)

    monkeypatch.setattr(session_files, "write_private_json", failing_write)
    monkeypatch.setattr(binge_module, "write_private_json", failing_write)
    return service, session, session_file, paired_token, store


@pytest.mark.parametrize("saved_session", [False, True], ids=["first-pairing", "re-pairing"])
def test_a_failed_session_store_does_not_discard_an_approved_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    saved_session: bool,
) -> None:
    # #477: the approval is spent once given; a disk error must not fail the run and lose the paired token.
    service, _session, _session_file, paired_token, _store = pair_with_a_failing_store(
        tmp_path, monkeypatch, saved_session, OSError("disk full")
    )

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        service.authenticate()

    assert service.access_token == paired_token
    assert [record.getMessage() for record in caplog.records if record.name == "BINGE"] == [
        "BINGE session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]


def test_a_pairing_written_before_the_store_error_counts_as_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A directory sync can fail after the file was replaced: the pairing is on disk, so nothing is unsaved
    # and a token another run stores later is still adopted.
    service, _session, session_file, paired_token, _store = pair_with_a_failing_store(
        tmp_path, monkeypatch, False, OSError("sync failed")
    )
    write = binge_module.read_private_json.__globals__["write_private_json"]

    def write_then_fail(path: Path, state: dict[str, object]) -> None:
        store_was_failing = _store["fails"]
        _store["fails"] = False
        write(path, state)
        _store["fails"] = store_was_failing
        raise OSError("sync failed")

    monkeypatch.setattr(session_files, "write_private_json", write_then_fail)

    with caplog.at_level(logging.WARNING, logger="BINGE"):
        service.authenticate()

    assert [record for record in caplog.records if record.name == "BINGE"] == []
    assert service._unsaved_session_state is None
    assert service._stored_token == paired_token
    assert json.loads(session_file.read_text())["token"] == paired_token


def test_an_unsafe_session_file_still_stops_a_pairing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only a disk error is downgraded.
    service, *_ = pair_with_a_failing_store(tmp_path, monkeypatch, False, ValueError("unsafe session file"))

    with pytest.raises(ValueError, match="unsafe session file"):
        service.authenticate()


@pytest.mark.parametrize("saved_session", [False, True], ids=["first-pairing", "re-pairing"])
def test_a_refresh_after_an_unsaved_pairing_renews_and_saves_the_paired_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_session: bool
) -> None:
    # #477: the session file is missing or still holds the replaced pairing, so the refresh must use the
    # pairing held in memory, and must save the renewed token with that pairing's device.
    service, session, session_file, paired_token, store = pair_with_a_failing_store(
        tmp_path, monkeypatch, saved_session, OSError("disk full")
    )
    service.authenticate()
    renewed_token = fake_jwt(user="user-id", exp=4_000_000_200)
    session.add("GET", PLAYBACK_URL, FakeResponse({}, status_code=401), FakeResponse({"ok": True}))
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": renewed_token}}))
    store["fails"] = False

    assert service._request_json("GET", PLAYBACK_URL, authorized=True) == {"ok": True}

    get_calls = [call for call in session.calls if call[0] == "GET"]
    assert [call[2]["headers"]["Authorization"] for call in get_calls] == [
        f"Bearer {paired_token}",
        f"Bearer {renewed_token}",
    ]
    assert service.device_id != "device-id"
    # The refresh is made as the approved pairing: its bearer and its device.
    refresh_call = [call for call in session.calls if call[:2] == ("POST", REFRESH_URL)][-1]
    assert refresh_call[2]["headers"]["Authorization"] == f"Bearer {paired_token}"
    assert refresh_call[2]["json"] == {"DeviceId": service.device_id}
    assert json.loads(session_file.read_text()) == {"token": renewed_token, "device_id": service.device_id}
    # Once saved, the file is the source again, so a token another run stores later is adopted.
    assert service._unsaved_session_state is None


def test_a_failed_fchmod_does_not_leak_the_temporary_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The mkstemp descriptor must be closed when fchmod fails before
    # fdopen takes ownership; the run itself continues on the outer warning.
    saved_token = fake_jwt(user="saved-user-id")
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": saved_token, "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.dazn_id = ""
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    captured_fds: list[int] = []
    real_mkstemp = session_files.tempfile.mkstemp

    def capturing_mkstemp(*args: object, **kwargs: object) -> tuple[int, object]:
        fd, path = real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]
        captured_fds.append(fd)
        return fd, path

    def failing_fchmod(*_args: object, **_kwargs: object) -> None:
        raise OSError("fchmod denied")

    monkeypatch.setattr(session_files.tempfile, "mkstemp", capturing_mkstemp)
    monkeypatch.setattr(session_files.os, "fchmod", failing_fchmod)

    service.authenticate()

    assert service.access_token == refreshed_token
    assert captured_fds, "mkstemp must have run"
    import os as os_module

    for fd in captured_fds:
        with pytest.raises(OSError):
            os_module.fstat(fd)


HOLD_SESSION_FILE_LOCK = """
import sys, time
from pathlib import Path
from BINGE import _session_file_lock
_session_file_lock(Path(sys.argv[1])).acquire()
print("held", flush=True)
time.sleep(60)
"""

HOLD_LEGACY_SESSION_FILE_LOCK = """
import fcntl, os, sys, time
from pathlib import Path
lock_path = Path(f"{sys.argv[1]}.session-lock")
descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(descriptor, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(60)
"""


def test_session_file_lock_coordinates_with_the_previous_binge_lock_name(tmp_path: Path) -> None:
    session_file = tmp_path / "session.json"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_LEGACY_SESSION_FILE_LOCK, str(session_file)],
        stdout=subprocess.PIPE,
        text=True,
    )
    lock = binge_module._session_file_lock(session_file)
    acquired = False
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        acquired = lock.acquire(timeout=0.2)
        assert acquired is False
    finally:
        if acquired:
            lock.release()
        holder.kill()
        holder.wait()


def test_session_file_lock_excludes_other_processes_and_drops_on_crash(tmp_path: Path) -> None:
    # #174: overlapping CLI runs share one session file, so a thread lock alone cannot serialise
    # their refreshes. A second process holds the lock; this process must wait for it.
    session_file = tmp_path / "session.json"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_SESSION_FILE_LOCK, str(session_file)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        text=True,
    )
    lock = binge_module._session_file_lock(session_file)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        assert lock.acquire(timeout=0.2) is False
    finally:
        holder.kill()
        holder.wait()
    # The kernel drops the killed holder's lock: a crashed run leaves no stale lock behind.
    assert lock.acquire(timeout=5) is True
    lock.release()


def test_refresh_reuses_a_token_another_run_already_stored(tmp_path: Path) -> None:
    # #174: an overlapping run rotated the shared session while this one held the old token.
    # Refreshing again would send the rotated-out bearer; adopt the stored token instead.
    other_run_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    service = make_service("movie-id", session)
    session_file = make_session_file(tmp_path, service)
    service._stored_token = "session-token"
    session_file.write_text(json.dumps({"token": other_run_token, "device_id": "device-id", "profile": "adult"}))

    service._refresh_session()

    assert session.calls == []
    assert service.access_token == other_run_token
    assert service._token_expiry == 4_000_000_000


def test_refresh_renews_an_adopted_token_that_is_already_expiring(tmp_path: Path) -> None:
    # Review follow-up: the other run's stored token can itself be inside the expiry margin;
    # adopting it as-is would hand the heartbeat an expired bearer. Refresh with it instead.
    other_run_token = fake_jwt(user="user-id", exp=int(time.time()) + 10)
    refreshed_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("movie-id", session)
    session_file = make_session_file(tmp_path, service)
    service._stored_token = "session-token"
    session_file.write_text(json.dumps({"token": other_run_token, "device_id": "device-id", "profile": "adult"}))

    service._refresh_session()

    assert [call[2]["headers"]["Authorization"] for call in session.calls] == [f"Bearer {other_run_token}"]
    assert service.access_token == refreshed_token
    assert json.loads(session_file.read_text())["token"] == refreshed_token


def test_session_token_defers_the_refresh_promptly_while_another_run_holds_the_lock(tmp_path: Path) -> None:
    # Review follow-up: the heartbeat asks for a token on every beat, and close() joins it for a
    # bounded time; it must not sit out another run's lock wait plus a refresh request. The
    # deferral raises RefreshDeferred so the lease skips that beat instead of spending it on a
    # bearer the holder's rotation may already have invalidated (#215).
    session = FakeSession()
    service = make_service("movie-id", session)
    session_file = make_session_file(tmp_path, service)
    service._token_expiry = time.time() + 30
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_SESSION_FILE_LOCK, str(session_file)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        with pytest.raises(RefreshDeferred):
            service._session_token()
        assert time.monotonic() - started < 5
    finally:
        holder.kill()
        holder.wait()
    assert session.calls == []


def test_session_file_lock_fails_clearly_when_another_run_keeps_holding_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review follow-up: proceeding unlocked while another run is still signing in would race it
    # again; a blocking wait that runs out must stop with a clear error instead.
    monkeypatch.setattr(binge_module, "_SESSION_FILE_LOCK_WAIT_SECONDS", 0.2)
    session_file = tmp_path / "session.json"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_SESSION_FILE_LOCK, str(session_file)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        with pytest.raises(ValueError, match="Another run is using"):
            with session_files.exclusive_session_lock(
                session_file,
                timeout=0.2,
                lock_suffix=binge_module._SESSION_FILE_LOCK_SUFFIX,
            ):
                pass
    finally:
        holder.kill()
        holder.wait()
    # The failed wait released the in-process lock too.
    lock = binge_module._session_file_lock(session_file)
    assert lock.acquire(timeout=5) is True
    lock.release()


def test_refresh_adopts_the_stored_device_with_another_runs_token(tmp_path: Path) -> None:
    # Review follow-up: a forced re-import can replace the token and its device together; the
    # adopted bearer must travel with the device it was minted for.
    other_run_token = fake_jwt(user="user-id", exp=4_000_000_000)
    service = make_service("movie-id", FakeSession())
    session_file = make_session_file(tmp_path, service)
    service._stored_token = "session-token"
    session_file.write_text(json.dumps({"token": other_run_token, "device_id": "new-device", "profile": "adult"}))

    service._refresh_session()

    assert (service.access_token, service.device_id) == (other_run_token, "new-device")


def test_session_token_adopts_a_token_another_run_stored_before_expiry(tmp_path: Path) -> None:
    # A new run rotates the shared token, which invalidates the running download's bearer
    # long before it reaches its own expiry margin; the next heartbeat must use the stored one.
    other_run_token = fake_jwt(user="user-id", exp=4_000_000_000)
    session = FakeSession()
    service = make_service("movie-id", session)
    session_file = make_session_file(tmp_path, service)
    service._stored_token = "session-token"
    service._token_expiry = 4_000_000_000
    session_file.write_text(json.dumps({"token": other_run_token, "device_id": "device-id", "profile": "adult"}))

    assert service._session_token() == other_run_token
    assert session.calls == []


def test_request_json_reports_lock_contention_instead_of_an_expired_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review follow-up: a 401 retry that cannot take the session lock must say so, not report an
    # expired session and send the user to re-import a valid one.
    monkeypatch.setattr(binge_module, "_SESSION_FILE_LOCK_WAIT_SECONDS", 0.2)
    session = FakeSession()
    session.add("GET", PLAYBACK_URL, FakeResponse({}, status_code=401))
    service = make_service("movie-id", session)
    session_file = make_session_file(tmp_path, service)
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_SESSION_FILE_LOCK, str(session_file)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        with pytest.raises(ValueError, match="Another run is using"):
            service._request_json("GET", PLAYBACK_URL, authorized=True)
    finally:
        holder.kill()
        holder.wait()


def test_session_wait_check_skips_a_request_without_a_user() -> None:
    class NoUserBridge:
        def ensure_active(self) -> None:
            raise RuntimeError("this login needs the user")

    service = object.__new__(BINGE)
    service._input_bridge = NoUserBridge()

    service._check_session_wait_active()


def test_session_wait_check_still_stops_a_cancelled_run() -> None:
    class CancelledBridge:
        def ensure_active(self) -> None:
            raise RuntimeError("Session was cancelled")

    service = object.__new__(BINGE)
    service._input_bridge = CancelledBridge()

    with pytest.raises(RuntimeError, match="cancelled"):
        service._check_session_wait_active()


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = make_service("title", requests.Session())
    service.config = {**CONFIG, "session_file": str(tmp_path / "binge.json")}
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively(tmp_path / "binge.json")

    assert provider_requests == []


def test_device_pairing_is_the_only_session_creation_path() -> None:
    assert importlib.util.find_spec("BINGE.bootstrap") is None
