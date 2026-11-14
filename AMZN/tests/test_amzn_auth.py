from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import requests
import pytest

from AMZN import AMZN


COOKIE = {
    "Name": "at-main",
    "Value": "cookie-value",
    "Domain": ".amazon.com",
    "Path": "/",
    "Secure": "true",
    "HttpOnly": "true",
    "Expires": "13 Nov 2027 08:15:41 GMT",
}


def paired_payload(*, access: str = "access", refresh: str = "refresh") -> dict[str, object]:
    return {
        "tokens": {
            "bearer": {"access_token": access, "refresh_token": refresh, "expires_in": "3600"},
            "website_cookies": [COOKIE],
        },
        "extensions": {
            "device_info": {
                "device_name": "Unshackle test",
                "device_serial_number": "device-serial",
                "device_type": "android-tv-type",
            }
        },
    }


def make_service(session_file: Path) -> AMZN:
    service = object.__new__(AMZN)
    service.session = requests.Session()
    service.config = {
        "session_file": str(session_file),
        "pairing": {
            "device": {
                "app_name": "AIV",
                "app_version": "3.19.5",
                "user_agent": "Android TV",
            }
        },
    }
    return service


def test_normalize_paired_session_maps_amazon_cookies_to_prime_video(monkeypatch: Any) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_700_000_000)

    state = AMZN._normalize_paired_session(paired_payload())

    assert state["accessToken"] == "access"
    assert state["refreshToken"] == "refresh"
    assert state["expiresAt"] == 1_700_003_600
    assert state["deviceType"] == "android-tv-type"
    assert state["deviceSerialNumber"] == "device-serial"
    assert state["cookies"] == [
        {
            "domain": ".primevideo.com",
            "expires": 1_826_093_741,
            "name": "at-main-av",
            "path": "/",
            "secure": True,
            "value": "cookie-value",
        }
    ]


def test_valid_saved_pairing_is_installed_without_network(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    session_file.write_text(json.dumps(state))
    session_file.chmod(0o600)
    service = make_service(session_file)

    service._ensure_fresh_paired_session()

    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"


def test_expired_saved_pairing_is_refreshed_and_persisted(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    state["expiresAt"] = 0
    session_file.write_text(json.dumps(state))
    session_file.chmod(0o600)
    service = make_service(session_file)
    renewed = {**state, "accessToken": "renewed", "expiresAt": int(time.time()) + 3600}
    service._refresh_paired_session = lambda _state: renewed  # type: ignore[method-assign]

    service._ensure_fresh_paired_session()

    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"
    assert json.loads(session_file.read_text()) == renewed


@pytest.mark.parametrize("access_expires_at", [0, int(time.time()) + 3600])
def test_expired_website_cookies_trigger_pairing(tmp_path: Path, access_expires_at: int) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    state["expiresAt"] = access_expires_at
    state["cookies"][0]["expires"] = 0
    session_file.write_text(json.dumps(state))
    session_file.chmod(0o600)
    service = make_service(session_file)
    service._refresh_paired_session = lambda _state: pytest.fail("expired cookies must not be renewed")  # type: ignore[method-assign]
    service._pair_interactively = lambda: paired_payload(access="repaired")  # type: ignore[method-assign]

    service._ensure_fresh_paired_session()

    saved = json.loads(session_file.read_text())
    assert saved["accessToken"] == "repaired"
    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"


def test_missing_saved_pairing_pairs_and_persists(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    service = make_service(session_file)
    service._pair_interactively = lambda: paired_payload()  # type: ignore[method-assign]

    service._ensure_fresh_paired_session()

    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert json.loads(session_file.read_text())["refreshToken"] == "refresh"


def test_saved_pairing_must_be_owner_only(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    session_file.write_text(json.dumps(AMZN._normalize_paired_session(paired_payload())))
    session_file.chmod(0o644)
    service = make_service(session_file)

    with pytest.raises(ValueError, match="private 0600"):
        service._ensure_fresh_paired_session()


def test_saved_pairing_rejects_a_session_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "amazon.json"
    session_file.write_text(json.dumps(AMZN._normalize_paired_session(paired_payload())))
    session_file.chmod(0o600)
    monkeypatch.setattr("session_files.os.geteuid", lambda: session_file.stat().st_uid + 1)

    with pytest.raises(ValueError, match="private 0600"):
        AMZN._read_paired_session(session_file)


def test_refresh_preserves_refresh_token_and_website_cookies(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    service = make_service(session_file)
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"access_token":"renewed","expires_in":3600,"token_type":"bearer"}'
    response.headers["Content-Type"] = "application/json"
    calls: list[dict[str, Any]] = []

    def post(url: str, **kwargs: Any) -> requests.Response:
        calls.append({"url": url, **kwargs})
        return response

    service.session.post = post  # type: ignore[method-assign]
    state = AMZN._normalize_paired_session(paired_payload())

    refreshed = service._refresh_paired_session(state)

    assert refreshed is not None
    assert refreshed["accessToken"] == "renewed"
    assert refreshed["refreshToken"] == "refresh"
    assert refreshed["cookies"] == state["cookies"]
    assert calls[0]["url"] == "https://api.amazon.com/auth/token"
    assert calls[0]["json"]["source_token"] == "refresh"


def test_refresh_denial_requires_pairing_again(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    response = SimpleNamespace(status_code=401)
    service.session.post = lambda *_args, **_kwargs: response  # type: ignore[method-assign]

    assert service._refresh_paired_session(AMZN._normalize_paired_session(paired_payload())) is None


def test_rejected_paired_home_repairs_and_retries_once(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._paired_refresh_token = "refresh"
    rejected = SimpleNamespace(status_code=200, text="signed out", raise_for_status=lambda: None)
    accepted = SimpleNamespace(
        status_code=200,
        text='<a data-testid="pv-nav-sign-out">Sign out</a>',
        raise_for_status=lambda: None,
    )
    responses = iter([rejected, accepted])
    service.session.get = lambda *_args, **_kwargs: next(responses)  # type: ignore[method-assign]
    repairs: list[str] = []
    service._repair_rejected_paired_session = repairs.append  # type: ignore[method-assign]

    assert service._request_authenticated_home("https://www.primevideo.test/") is accepted
    assert repairs == ["refresh"]


def test_rejected_paired_home_fails_after_one_repair(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._paired_refresh_token = "refresh"
    rejected = SimpleNamespace(status_code=200, text="signed out", raise_for_status=lambda: None)
    service.session.get = lambda *_args, **_kwargs: rejected  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda _token: None  # type: ignore[method-assign]

    with pytest.raises(EnvironmentError, match="rejected the paired web session"):
        service._request_authenticated_home("https://www.primevideo.test/")
