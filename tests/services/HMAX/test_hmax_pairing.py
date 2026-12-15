from __future__ import annotations

import base64
import json
import time
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, call, patch

import pytest
import requests
from requests import ConnectionError as RequestsConnectionError
from requests import ConnectTimeout, HTTPError, ReadTimeout, RequestException
from requests.cookies import RequestsCookieJar
from requests.exceptions import ProxyError, SSLError
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from downstream.downloader.core.service import Service

from downstream.services.HMAX import HMAX
from downstream.services.HMAX.pairing import DevicePairing
from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError


def jwt(expires_at: int, marker: str = "paired") -> str:
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": expires_at, "marker": marker}, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )
    return f"header.{payload}.signature"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        content: bytes = b"",
    ) -> None:
        self.status_code = status_code
        self.reason = HTTPStatus(status_code).phrase
        self._payload = payload or {}
        self.headers = headers or {}
        self.content = content

    def json(self) -> dict[str, object]:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}
        self.cookies = RequestsCookieJar()

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((method.upper(), url, kwargs))
        return self.responses.pop(0)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("POST", url, **kwargs)


def pairing_bootstrap() -> dict[str, object]:
    return {
        "routing": {},
        "apiGroups": {"auth": {"baseUrl": "https://default.any-apac.prd.api.discomax.com"}},
        "endpoints": [
            {"apiGroup": "auth", "path": "/authentication/linkDevice/initiate"},
            {"apiGroup": "auth", "path": "/authentication/linkDevice/login"},
        ],
    }


def paired_payload(token: str) -> dict[str, object]:
    return {"data": {"attributes": {"token": token}}}


def service_with(session_file: Path, session: FakeSession) -> HMAX:
    service = object.__new__(HMAX)
    service.config = {
        "session_file": str(session_file),
        "endpoints": {"bootstrap": "https://default.prd.api.hbomax.com/bootstrap"},
        "headers": {"Accept": "application/json"},
        "device": {"headers": {"x-device-info": "hmax/test ({device_id})"}},
        "pairing": {
            "base_url": "https://default.any-any.prd.api.discomax.com",
            "realm": "bolt",
            "headers": {
                "x-disco-client": "ANDROIDTV:9:beam:5.12.0.71",
                "x-disco-params": "realm=bolt,bid=beam,features=ar",
                "x-device-info": "beam/5.12.0.71 (test/{device_id})",
            },
        },
        "ace_region": "AU-VIC",
        "ace_tier": "SL",
        "ace_flags": "1---",
        "time_zone": "Australia/Melbourne",
    }
    service.session = session
    service.device_id = "device-id"
    service._api_headers = {}
    service._paired = False
    service._paired_token = None
    service._paired_expires_at = 0
    service._rejected_paired_tokens = set()
    service._input_bridge = None
    return service


def test_device_pairing_uses_the_live_initiate_and_poll_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession(
        [
            FakeResponse(payload={"data": {"attributes": {"token": "anonymous"}}}),
            FakeResponse(payload=pairing_bootstrap()),
            FakeResponse(
                payload={
                    "data": {
                        "attributes": {
                            "linkingCode": "123456",
                            "targetQRUrl": "https://www.hbomax.com/signin?code=123456",
                            "targetUrl": "https://www.hbomax.com/signin",
                        }
                    }
                }
            ),
            FakeResponse(status_code=204),
            FakeResponse(payload=paired_payload(token)),
        ]
    )
    pairing = DevicePairing(
        session,
        base_url="https://default.any-any.prd.api.discomax.com",
        realm="bolt",
        headers={"x-disco-client": "ANDROIDTV:9:beam:5.12.0.71"},
    )

    service = service_with(tmp_path / "session.json", session)
    monkeypatch.setitem(HMAX._pair_interactively.__globals__, "DevicePairing", lambda *args, **kwargs: pairing)
    notice = Mock()
    monkeypatch.setattr(service, "wait_for_approval", notice)
    service._pair_interactively()
    prompt = notice.call_args
    assert prompt.kwargs.get("url") == "https://www.hbomax.com/signin"
    assert prompt.kwargs.get("code") == "123456"
    assert prompt.kwargs.get("expires_at") is None

    assert pairing.code == "123456"
    assert pairing.approval_url == "https://www.hbomax.com/signin"
    assert pairing.expires_in == 600
    assert pairing.poll() is None
    assert pairing.poll() == paired_payload(token)
    assert [call[:2] for call in session.calls] == [
        ("GET", "https://default.any-any.prd.api.discomax.com/token"),
        ("POST", "https://default.any-any.prd.api.discomax.com/session-context/headwaiter/v1/bootstrap"),
        ("POST", "https://default.any-apac.prd.api.discomax.com/authentication/linkDevice/initiate"),
        ("POST", "https://default.any-apac.prd.api.discomax.com/authentication/linkDevice/login"),
        ("POST", "https://default.any-apac.prd.api.discomax.com/authentication/linkDevice/login"),
    ]


class RaisingSession(FakeSession):
    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        outcome = self.responses[0]
        if isinstance(outcome, Exception):
            self.responses.pop(0)
            raise outcome
        return super().request(method, url, **kwargs)


def started_pairing(poll_outcome: Exception) -> DevicePairing:
    session = RaisingSession(
        [
            FakeResponse(payload={"data": {"attributes": {"token": "anonymous"}}}),
            FakeResponse(payload=pairing_bootstrap()),
            FakeResponse(
                payload={
                    "data": {"attributes": {"linkingCode": "123456", "targetUrl": "https://www.hbomax.com/signin"}}
                }
            ),
            poll_outcome,  # type: ignore[list-item]
        ]
    )
    pairing = DevicePairing(
        session,
        base_url="https://default.any-any.prd.api.discomax.com",
        realm="bolt",
        headers={"x-disco-client": "ANDROIDTV:9:beam:5.12.0.71"},
    )
    pairing.start()
    return pairing


@pytest.mark.parametrize(
    "failure",
    [
        SSLError("certificate verify failed for https://default.any-apac.prd.api.discomax.com/login"),
        ProxyError("proxy refused https://default.any-apac.prd.api.discomax.com/login"),
    ],
)
def test_pairing_poll_surfaces_permanent_transport_failures(failure: Exception) -> None:
    pairing = started_pairing(failure)

    with pytest.raises(ProviderTransportError, match="HBO Max pairing request failed") as raised:
        pairing.poll()

    assert "discomax" not in str(raised.value)
    assert raised.value.__cause__ is None


@pytest.mark.parametrize(
    "failure",
    [ReadTimeout("timed out"), ConnectTimeout("timed out"), RequestsConnectionError("connection dropped")],
)
def test_pairing_poll_keeps_waiting_through_transient_transport_failures(failure: Exception) -> None:
    assert started_pairing(failure).poll() is None


def test_authenticate_reuses_a_private_unexpired_paired_session(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    expires_at = int(time.time()) + 3600
    token = jwt(expires_at)
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "saved-device", "expires_at": expires_at, "token": token}))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append

    with (
        patch.object(Service, "authenticate") as parent_authenticate,
        patch.object(service, "_pair_interactively") as pair,
    ):
        service.authenticate()

    parent_authenticate.assert_called_once_with(None, None)
    pair.assert_not_called()
    assert service._paired is True
    assert service.device_id == "saved-device"
    assert session.calls[0][2]["headers"]["Authorization"] == f"Bearer {token}"
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == ["ready", "session_present", "authenticated"]


def test_authenticate_tries_saved_pairing_before_retained_cookies(tmp_path: Path) -> None:
    expires_at = int(time.time()) + 3600
    token = jwt(expires_at)
    session_file = tmp_path / "hmax.json"
    saved = json.dumps({"device_id": "saved-device", "expires_at": expires_at, "token": token})
    session_file.write_text(saved)
    session_file.chmod(0o600)
    session = FakeSession(
        [FakeResponse(status_code=401), FakeResponse(headers={"x-wbd-session-state": "cookie-state"})]
    )
    cookies = RequestsCookieJar()
    cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(session_file, session)

    with (
        patch.object(Service, "authenticate", side_effect=lambda *_: session.cookies.update(cookies)),
        patch.object(service, "_pair_interactively") as pair,
    ):
        service.authenticate(cookies)

    pair.assert_not_called()
    assert [request[2]["headers"]["Authorization"] for request in session.calls] == [
        f"Bearer {token}",
        "Bearer browser-session",
    ]
    assert service._paired is False
    assert session_file.read_text() == saved


def test_authenticate_pairs_and_persists_when_saved_session_expired(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    now = int(time.time())
    expired = jwt(now - 60, "expired")
    renewed = jwt(now + 3600, "renewed")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "old-device", "expires_at": now - 60, "token": expired}))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append

    with (
        patch.object(Service, "authenticate"),
        patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)),
    ):
        service.authenticate()

    saved = json.loads(session_file.read_text())
    assert saved["token"] == renewed
    assert saved["device_id"] == "device-id"
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "repairing",
        "authenticated",
    ]


def test_request_reports_completion_after_proactive_paired_session_repair(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    now = int(time.time())
    expired = jwt(now - 60, "expired")
    renewed = jwt(now + 3600, "renewed")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "old-device", "expires_at": now - 60, "token": expired}))
    session_file.chmod(0o600)
    session = FakeSession(
        [
            FakeResponse(headers={"x-wbd-session-state": "state"}),
            FakeResponse(payload={"ok": True}),
        ]
    )
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = expired
    service._paired_expires_at = now - 60
    service._api_headers = {"Authorization": f"Bearer {expired}"}

    with patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)):
        response = service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content")

    assert response.status_code == 200
    assert [item.state.value for item in authentication_observations] == [
        "session_present",
        "session_expired",
        "repairing",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "pairing"


def test_new_pairing_rejection_uses_cookies_without_saving_rejected_state(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hmax.json"
    session = FakeSession(
        [FakeResponse(status_code=401), FakeResponse(headers={"x-wbd-session-state": "cookie-state"})]
    )
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append

    with patch.object(service, "_pair_interactively", return_value=paired_payload(jwt(int(time.time()) + 3600))):
        service._ensure_fresh_paired_session()

    assert service._paired is False
    assert service._api_headers["Authorization"] == "Bearer browser-session"
    assert not session_file.exists()
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]


def test_rejected_paired_request_repairs_once_and_uses_the_new_token(tmp_path: Path) -> None:
    old_token = jwt(int(time.time()) + 3600, "old")
    new_token = jwt(int(time.time()) + 3600, "new")
    session = FakeSession([FakeResponse(status_code=401), FakeResponse(payload={"ok": True})])
    service = service_with(tmp_path / "hmax.json", session)
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {old_token}"}
    service.device_id = "old-device"

    def repair(*, force: bool = False, **_: object) -> None:
        if force:
            service._paired_token = new_token
            service._api_headers = {"Authorization": f"Bearer {new_token}"}
            service.device_id = "new-device"

    with patch.object(service, "_ensure_fresh_paired_session", side_effect=repair) as ensure:
        response = service._authenticated_request(
            "POST",
            "https://default.prd.api.hbomax.com/playback",
            json_factory=lambda: {"deviceId": service.device_id},
        )

    assert response.status_code == 200
    assert ensure.call_args_list == [call(), call(force=True, rejected_token=old_token)]
    assert session.calls[0][2]["headers"]["Authorization"] == f"Bearer {old_token}"
    assert session.calls[1][2]["headers"]["Authorization"] == f"Bearer {new_token}"
    assert session.calls[0][2]["json"] == {"deviceId": "old-device"}
    assert session.calls[1][2]["json"] == {"deviceId": "new-device"}


@pytest.mark.parametrize(("paired_after_repair", "method"), [(True, "pairing"), (False, "cookies")])
def test_rejected_paired_request_keeps_recovery_pending_until_later_success(
    tmp_path: Path,
    authentication_observations: list[object],
    paired_after_repair: bool,
    method: str,
) -> None:
    old_token = jwt(int(time.time()) + 3600, "old")
    new_token = jwt(int(time.time()) + 3600, "new")
    session = FakeSession(
        [FakeResponse(status_code=401), FakeResponse(status_code=500), FakeResponse(payload={"ok": True})]
    )
    service = service_with(tmp_path / "hmax.json", session)
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {old_token}"}

    def repair(*, force: bool = False, **_: object) -> bool:
        if force:
            service._paired = paired_after_repair
            service._paired_token = new_token if paired_after_repair else None
            service._api_headers = (
                {"Authorization": f"Bearer {new_token}"}
                if paired_after_repair
                else {"x-wbd-session-state": "cookie-state"}
            )
        return False

    with patch.object(service, "_ensure_fresh_paired_session", side_effect=repair):
        assert service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content").status_code == 500
        assert "authenticated" not in [item.state.value for item in authentication_observations]

        assert service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content").status_code == 200

    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == method


def test_rejected_paired_request_keeps_recovery_pending_after_transport_failure(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    old_token = jwt(int(time.time()) + 3600, "old")
    new_token = jwt(int(time.time()) + 3600, "new")
    service = service_with(tmp_path / "hmax.json", FakeSession([]))
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {old_token}"}

    def repair(*, force: bool = False, **_: object) -> bool:
        if force:
            service._paired_token = new_token
            service._api_headers = {"Authorization": f"Bearer {new_token}"}
        return False

    responses = [FakeResponse(status_code=401), RequestException("provider unavailable"), FakeResponse(payload={})]
    with (
        patch.object(service, "_ensure_fresh_paired_session", side_effect=repair),
        patch.object(service.session, "get", side_effect=responses),
    ):
        with pytest.raises(ProviderUnavailableError, match="RequestException"):
            service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content")
        assert "authenticated" not in [item.state.value for item in authentication_observations]

        assert service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content").status_code == 200

    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == "pairing"


def test_transport_error_on_the_re_paired_licence_retry_does_not_leak_the_signed_url(tmp_path: Path) -> None:
    signed_url = "https://default.any-apac.prd.api.discomax.com/widevine?auth=synthetic-licence-token"
    old_token = jwt(int(time.time()) + 3600, "old")
    service = service_with(tmp_path / "hmax.json", FakeSession([]))
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {old_token}"}
    failure = RequestsConnectionError(f"Max retries exceeded with url: {signed_url}")

    with (
        patch.object(service, "_ensure_fresh_paired_session"),
        patch.object(service.session, "post", side_effect=[FakeResponse(status_code=401), failure]) as post,
    ):
        with pytest.raises(ProviderUnavailableError, match="ConnectionError") as raised:
            service.get_widevine_license(
                challenge=b"challenge", title=None, track=SimpleNamespace(data={"hmax_license_url": signed_url})
            )

    assert post.call_count == 2
    assert "default.any-apac.prd.api.discomax.com" not in str(raised.value)
    assert "auth=" not in str(raised.value)
    assert "synthetic-licence-token" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_proactive_cookie_transition_cannot_complete_stale_pairing_recovery(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    old_token = jwt(int(time.time()) + 3600, "old")
    service = service_with(tmp_path / "hmax.json", FakeSession([FakeResponse(payload={})]))
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {old_token}"}
    service._auth_lifecycle.mark_recovery_pending("pairing")

    def repair(*, force: bool = False, **_: object) -> bool:
        assert force is False
        service._paired = False
        service._paired_token = None
        service._api_headers = {"x-wbd-session-state": "cookie-state"}
        return True

    with patch.object(service, "_ensure_fresh_paired_session", side_effect=repair):
        assert service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content").status_code == 200

    authenticated = [item for item in authentication_observations if item.state.value == "authenticated"]
    assert [item.method for item in authenticated] == ["cookies"]


def test_rejected_request_adopts_a_fresh_session_saved_by_another_job(tmp_path: Path) -> None:
    expires_at = int(time.time()) + 3600
    old_token = jwt(expires_at, "old")
    new_token = jwt(expires_at, "new")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "new-device", "expires_at": expires_at, "token": new_token}))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(session_file, session)
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600

    with patch.object(service, "_pair_interactively") as pair:
        service._ensure_fresh_paired_session(force=True, rejected_token=old_token)

    pair.assert_not_called()
    assert service._paired_token == new_token
    assert service.device_id == "new-device"


def test_playback_body_uses_peer_device_adopted_before_first_request(tmp_path: Path) -> None:
    expires_at = int(time.time()) + 3600
    old_token = jwt(expires_at, "old")
    new_token = jwt(expires_at, "new")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "new-device", "expires_at": expires_at, "token": new_token}))
    session_file.chmod(0o600)
    session = FakeSession(
        [
            FakeResponse(headers={"x-wbd-session-state": "state"}),
            FakeResponse(payload={"ok": True}),
        ]
    )
    service = service_with(session_file, session)
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = 0
    service.device_id = "old-device"

    service._authenticated_request(
        "POST",
        "https://default.prd.api.hbomax.com/playback",
        json_factory=lambda: {"deviceId": service.device_id},
    )

    assert session.calls[1][2]["json"] == {"deviceId": "new-device"}


def test_rejected_request_re_pairs_when_saved_session_is_the_rejected_one(tmp_path: Path) -> None:
    expires_at = int(time.time()) + 3600
    old_token = jwt(expires_at, "old")
    new_token = jwt(expires_at, "new")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "old-device", "expires_at": expires_at, "token": old_token}))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(session_file, session)
    service._paired = True
    service._paired_token = old_token
    service._paired_expires_at = int(time.time()) + 3600

    with patch.object(service, "_pair_interactively", return_value=paired_payload(new_token)) as pair:
        service._ensure_fresh_paired_session(force=True, rejected_token=old_token)

    pair.assert_called_once_with()
    assert service._paired_token == new_token
    assert json.loads(session_file.read_text())["token"] == new_token


def test_second_authentication_rejection_is_not_retried(tmp_path: Path) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession([FakeResponse(status_code=401), FakeResponse(status_code=403)])
    service = service_with(tmp_path / "hmax.json", session)
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {token}"}

    with patch.object(service, "_ensure_fresh_paired_session"):
        response = service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content")

    assert response.status_code == 403
    assert len(session.calls) == 2


@pytest.mark.parametrize("status_code", [401, 400, 403])
def test_rejected_paired_playback_retries_once_with_cookies(tmp_path: Path, status_code: int) -> None:
    expires_at = int(time.time()) + 3600
    token = jwt(expires_at)
    session_file = tmp_path / "hmax.json"
    saved = json.dumps({"device_id": "paired-device", "expires_at": expires_at, "token": token})
    session_file.write_text(saved)
    session_file.chmod(0o600)
    session = FakeSession(
        [
            FakeResponse(status_code=status_code, payload={"errors": [{"code": "invalid.token"}]}),
            FakeResponse(headers={"x-wbd-session-state": "cookie-state"}),
            FakeResponse(status_code=401),
        ]
    )
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    session.cookies.set("session", '{"uuid":"browser-device"}', domain=".hbomax.com")
    service = service_with(session_file, session)
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {token}"}
    service.device_id = "paired-device"

    with patch.object(service, "_pair_interactively") as pair:
        response = service._authenticated_request(
            "POST",
            "https://default.prd.api.hbomax.com/playback",
            json_factory=lambda: {"deviceId": service.device_id},
        )

    assert response.status_code == 401
    pair.assert_not_called()
    assert [request[1] for request in session.calls] == [
        "https://default.prd.api.hbomax.com/playback",
        "https://default.prd.api.hbomax.com/bootstrap",
        "https://default.prd.api.hbomax.com/playback",
    ]
    assert session.calls[0][2]["headers"]["Authorization"] == f"Bearer {token}"
    assert session.calls[2][2]["headers"]["Authorization"] == "Bearer browser-session"
    assert session.calls[2][2]["headers"]["x-wbd-session-state"] == "cookie-state"
    assert session.calls[2][2]["json"] == {"deviceId": "browser-device"}
    assert service._paired is False
    assert session_file.read_text() == saved


@pytest.mark.parametrize("code", ["not.entitled", "region.blocked", "concurrency.limit", "drm.failure"])
def test_unrelated_paired_failure_does_not_use_cookies(
    tmp_path: Path,
    code: str,
    authentication_observations: list[object],
) -> None:
    token = jwt(int(time.time()) + 3600)
    rejected = FakeResponse(status_code=403, payload={"errors": [{"code": code}]})
    session = FakeSession([rejected])
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(tmp_path / "hmax.json", session)
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600

    with patch.object(service, "_pair_interactively") as pair:
        assert service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content") is rejected

    pair.assert_not_called()
    assert len(session.calls) == 1
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_rejected_cookie_counts_as_no_cookie_and_re_pairs_instead_of_failing(tmp_path: Path) -> None:
    now = int(time.time())
    revoked = jwt(now + 3600, "revoked")
    renewed = jwt(now + 7200, "renewed")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "saved-device", "expires_at": now + 3600, "token": revoked}))
    session_file.chmod(0o600)
    session = FakeSession(
        [
            FakeResponse(status_code=401),
            FakeResponse(status_code=401),
            FakeResponse(headers={"x-wbd-session-state": "state"}),
        ]
    )
    session.cookies.set("st", "old-browser-session", domain=".hbomax.com")
    service = service_with(session_file, session)

    with patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)) as pair:
        service._ensure_fresh_paired_session()

    pair.assert_called_once()
    assert service._paired is True
    assert json.loads(session_file.read_text())["token"] == renewed


def test_rejected_cookie_fallback_after_rejected_playback_re_pairs(tmp_path: Path) -> None:
    token = jwt(int(time.time()) + 3600)
    renewed = jwt(int(time.time()) + 7200, "renewed")
    session = FakeSession(
        [
            FakeResponse(status_code=401),
            FakeResponse(status_code=401),
            FakeResponse(headers={"x-wbd-session-state": "state"}),
            FakeResponse(status_code=200),
        ]
    )
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(tmp_path / "hmax.json", session)
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600

    with patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)) as pair:
        response = service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content")

    pair.assert_called_once()
    assert response.status_code == 200
    assert service._paired_token == renewed


def test_failed_cookie_fallback_does_not_report_authenticated(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession([FakeResponse(status_code=401), FakeResponse(status_code=500)])
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(tmp_path / "hmax.json", session)
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600

    with (
        patch.object(service, "_pair_interactively") as pair,
        pytest.raises(ProviderUnavailableError, match="HTTP 500"),
    ):
        service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content")

    pair.assert_not_called()
    assert "authenticated" not in [item.state.value for item in authentication_observations]


@pytest.mark.parametrize("status_code", [400, 403])
def test_provider_invalid_token_error_repairs_once(tmp_path: Path, status_code: int) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession(
        [
            FakeResponse(status_code=status_code, payload={"errors": [{"code": "invalid.token"}]}),
            FakeResponse(payload={"ok": True}),
        ]
    )
    service = service_with(tmp_path / "hmax.json", session)
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {token}"}

    with patch.object(service, "_ensure_fresh_paired_session") as ensure:
        response = service._authenticated_request("GET", "https://default.prd.api.hbomax.com/content")

    assert response.status_code == 200
    assert ensure.call_args_list == [call(), call(force=True, rejected_token=token)]


def test_license_401_repairs_once_but_403_does_not_re_pair(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession(
        [
            FakeResponse(status_code=401),
            FakeResponse(content=b"licence"),
            FakeResponse(status_code=403),
        ]
    )
    service = service_with(tmp_path / "hmax.json", session)
    service.observe_authentication = authentication_observations.append
    service._paired = True
    service._paired_token = token
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": f"Bearer {token}"}
    track = SimpleNamespace(data={"hmax_license_url": "https://default.any-apac.prd.api.discomax.com/widevine"})

    with patch.object(service, "_ensure_fresh_paired_session") as ensure:
        assert service._license(b"challenge", track, "application/octet-stream") == b"licence"
        authentication_observations.clear()
        with pytest.raises(HTTPError, match="HTTP 403"):
            service._license(b"challenge", track, "application/octet-stream")

    assert ensure.call_args_list == [call(), call(force=True, rejected_token=token), call()]
    assert len(session.calls) == 3
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(status_code=400, payload={"errors": [{"code": "invalid.token"}]}),
        FakeResponse(status_code=403, payload={"errors": [{"code": "invalid.token"}]}),
    ],
)
def test_bootstrap_authentication_rejection_rejects_saved_session(
    tmp_path: Path,
    response: FakeResponse,
) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession([response])
    service = service_with(tmp_path / "hmax.json", session)

    assert not service._install_authentication(
        token,
        "device-id",
        expires_at=int(time.time()) + 3600,
        paired=True,
    )


def test_authentication_bootstrap_has_a_bounded_timeout(tmp_path: Path) -> None:
    token = jwt(int(time.time()) + 3600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(tmp_path / "hmax.json", session)

    assert service._install_authentication(token, "device-id", expires_at=int(time.time()) + 3600, paired=True)

    assert session.calls[0][2]["timeout"] == 30


def test_unclassified_bootstrap_forbidden_does_not_trigger_authentication_fallback(tmp_path: Path) -> None:
    session = FakeSession([FakeResponse(status_code=403)])
    service = service_with(tmp_path / "hmax.json", session)

    with pytest.raises(HTTPError, match="HTTP 403"):
        service._install_authentication("session-value", "device-id", paired=True)


def test_invalid_utf8_in_paired_token_is_rejected_cleanly() -> None:
    token = f"header.{base64.urlsafe_b64encode(bytes([0xFF])).decode().rstrip('=')}.signature"

    with pytest.raises(ValueError, match="invalid paired session token"):
        HMAX._token_expiry(token)


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = service_with(tmp_path / "hmax.json", FakeSession([]))
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []


def expired_saved_pairing(tmp_path: Path) -> Path:
    expires_at = int(time.time()) - 60
    session_file = tmp_path / "hmax.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "expires_at": expires_at, "token": jwt(expires_at, "expired")})
    )
    session_file.chmod(0o600)
    return session_file


def test_request_without_a_user_uses_valid_cookies_instead_of_pairing(
    tmp_path: Path,
    provider_requests: list[str],
    authentication_observations: list[object],
) -> None:
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "cookie-state"})])
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(expired_saved_pairing(tmp_path), session)
    service._input_bridge = NoUserBridge()
    service.observe_authentication = authentication_observations.append

    with patch.object(service, "_pair_interactively", wraps=service._pair_interactively) as pair:
        service._ensure_fresh_paired_session()

    assert service._paired is False
    assert [request[2]["headers"]["Authorization"] for request in session.calls] == ["Bearer browser-session"]
    assert provider_requests == []
    assert authentication_observations[-1].state.value == "fallback"
    assert authentication_observations[-1].next_method == "cookies"
    assert pair.call_count == 0


def test_request_without_a_user_or_cookies_raises_the_no_user_error(
    tmp_path: Path,
    provider_requests: list[str],
) -> None:
    session = FakeSession([])
    service = service_with(expired_saved_pairing(tmp_path), session)
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._ensure_fresh_paired_session()

    assert session.calls == []
    assert provider_requests == []


def test_request_without_a_user_and_rejected_cookies_raises_the_no_user_error(tmp_path: Path) -> None:
    session = FakeSession([FakeResponse(status_code=401)])
    session.cookies.set("st", "old-browser-session", domain=".hbomax.com")
    service = service_with(expired_saved_pairing(tmp_path), session)
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._ensure_fresh_paired_session()

    assert len(session.calls) == 1


def test_interactive_run_pairs_before_trying_cookies(tmp_path: Path) -> None:
    renewed = jwt(int(time.time()) + 3600, "renewed")
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    session.cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(expired_saved_pairing(tmp_path), session)
    service._input_bridge = SimpleNamespace(
        status=SimpleNamespace(name="WAITING"),
        ensure_active=lambda: None,
        set_authentication_observation=lambda _observation: None,
    )

    with patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)) as pair:
        service._ensure_fresh_paired_session()

    pair.assert_called_once()
    assert service._paired is True
    assert [request[2]["headers"]["Authorization"] for request in session.calls] == [f"Bearer {renewed}"]


def mismatched_saved_pairing(tmp_path: Path) -> tuple[Path, str]:
    now = int(time.time())
    token = jwt(now + 3600, "mismatched")
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "saved-device", "expires_at": now + 7200, "token": token}))
    session_file.chmod(0o600)
    return session_file, session_file.read_text()


def test_authenticate_falls_back_to_cookies_when_saved_expiry_does_not_match_its_token(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file, saved = mismatched_saved_pairing(tmp_path)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "cookie-state"})])
    cookies = RequestsCookieJar()
    cookies.set("st", "browser-session", domain=".hbomax.com")
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append

    with (
        patch.object(Service, "authenticate", side_effect=lambda *_: session.cookies.update(cookies)),
        patch.object(service, "_pair_interactively") as pair,
    ):
        service.authenticate(cookies)

    pair.assert_not_called()
    assert [request[2]["headers"]["Authorization"] for request in session.calls] == ["Bearer browser-session"]
    assert service._paired is False
    assert session_file.read_text() == saved
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


def test_authenticate_re_pairs_once_when_saved_expiry_does_not_match_and_no_cookie_works(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file, _ = mismatched_saved_pairing(tmp_path)
    renewed = jwt(int(time.time()) + 3600, "renewed")
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append

    with (
        patch.object(Service, "authenticate"),
        patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)) as pair,
    ):
        service.authenticate()

    pair.assert_called_once()
    saved = json.loads(session_file.read_text())
    assert saved["token"] == renewed
    assert saved["expires_at"] == HMAX._token_expiry(renewed)
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_authenticate_without_a_user_or_cookie_keeps_the_no_user_error_for_a_mismatched_session(
    tmp_path: Path,
) -> None:
    session_file, saved = mismatched_saved_pairing(tmp_path)
    service = service_with(session_file, FakeSession([]))
    service._input_bridge = NoUserBridge()

    with patch.object(Service, "authenticate"), pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service.authenticate()

    assert session_file.read_text() == saved


def test_a_failed_session_store_warns_and_the_pairing_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the paired session is already in memory; a disk error must not kill the run.
    expired = jwt(int(time.time()) - 60, "expired")
    renewed = jwt(int(time.time()) + 3600, "renewed")
    session_file = tmp_path / "hmax.json"
    saved = {"device_id": "old-device", "expires_at": int(time.time()) - 60, "token": expired}
    session_file.write_text(json.dumps(saved))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"})])
    service = service_with(session_file, session)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="HMAX")

    with (
        patch.object(Service, "authenticate"),
        patch.object(service, "_pair_interactively", return_value=paired_payload(renewed)),
    ):
        service.authenticate()

    warnings = [record.getMessage() for record in caplog.records if record.name == "HMAX"]
    assert warnings == [
        "HMAX session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert json.loads(session_file.read_text()) == saved


def test_a_rejected_token_is_not_reinstalled_as_a_peer_repair_after_a_failed_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #369: B could not be saved, so the file still holds the rejected A; a later rejection of B must re-pair.
    expires_at = int(time.time()) + 3600
    token_a, token_b, token_c = (jwt(expires_at, marker) for marker in ("a", "b", "c"))
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "device-a", "expires_at": expires_at, "token": token_a}))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"}) for _ in range(3)])
    service = service_with(session_file, session)
    service._paired = True
    service._paired_token = token_a
    service._paired_expires_at = expires_at

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)

    with patch.object(
        service, "_pair_interactively", side_effect=[paired_payload(token_b), paired_payload(token_c)]
    ) as pair:
        service._ensure_fresh_paired_session(force=True, rejected_token=token_a)
        assert service._paired_token == token_b
        service._ensure_fresh_paired_session(force=True, rejected_token=token_b)

    assert pair.call_count == 2
    assert service._paired_token == token_c


def test_a_peer_update_is_still_adopted_after_a_failed_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expires_at = int(time.time()) + 3600
    token_a, token_b, token_c = (jwt(expires_at, marker) for marker in ("a", "b", "c"))
    session_file = tmp_path / "hmax.json"
    session_file.write_text(json.dumps({"device_id": "device-a", "expires_at": expires_at, "token": token_a}))
    session_file.chmod(0o600)
    session = FakeSession([FakeResponse(headers={"x-wbd-session-state": "state"}) for _ in range(2)])
    service = service_with(session_file, session)
    service._paired = True
    service._paired_token = token_a
    service._paired_expires_at = expires_at

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)

    with patch.object(service, "_pair_interactively", return_value=paired_payload(token_b)) as pair:
        service._ensure_fresh_paired_session(force=True, rejected_token=token_a)
        session_file.write_text(json.dumps({"device_id": "device-c", "expires_at": expires_at, "token": token_c}))
        service._ensure_fresh_paired_session(force=True, rejected_token=token_b)

    pair.assert_called_once_with()
    assert service._paired_token == token_c
