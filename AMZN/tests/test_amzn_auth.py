from __future__ import annotations

import json
import time
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import requests
import pytest
from requests.cookies import RequestsCookieJar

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
    service._paired_authentication = False
    service._fallback_cookies = CookieJar()
    return service


def browser_cookies() -> RequestsCookieJar:
    cookies = RequestsCookieJar()
    cookies.set("at-main-av", "browser-cookie", domain=".primevideo.com", path="/")
    cookies.set("foreign", "foreign-cookie", domain=".example.com", path="/")
    return cookies


def http_response(status_code: int, text: str = "") -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = text.encode()
    response.url = "https://www.primevideo.test/"
    return response


def installed_cookie(service: AMZN, name: str) -> str | None:
    return next((cookie.value for cookie in service.session.cookies if cookie.name == name), None)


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
    service._paired_authentication = True
    service._paired_refresh_token = "refresh"
    rejected = SimpleNamespace(
        status_code=200,
        text="signed out",
        url="https://www.primevideo.com/ap/signin",
        raise_for_status=lambda: None,
    )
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
    service._paired_authentication = True
    service._paired_refresh_token = "refresh"
    rejected = SimpleNamespace(
        status_code=200,
        text="signed out",
        url="https://www.primevideo.com/ap/signin",
        raise_for_status=lambda: None,
    )
    service.session.get = lambda *_args, **_kwargs: rejected  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda _token: None  # type: ignore[method-assign]

    with pytest.raises(EnvironmentError, match="rejected the paired web session"):
        service._request_authenticated_home("https://www.primevideo.test/")


def test_authenticate_tries_saved_pairing_before_retained_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.config.update(
        {
            "device_type": "browser-device",
            "endpoints": {
                "home": "https://www.primevideo.test/",
                "details": "https://www.primevideo.test/details",
                "search": "https://www.primevideo.test/search",
                "widgets": "https://www.primevideo.test/widgets",
                "metadata": "https://www.primevideo.test/metadata",
                "configuration": "/configuration",
                "playback": "/playback",
                "widevine_license": "/widevine",
                "playready_license": "/playready",
            },
            "stacks": {"na": "atv-ps-na.primevideo.com"},
        }
    )
    calls: list[str] = []

    def install_pairing() -> None:
        calls.append("pairing")
        service._install_paired_session(AMZN._normalize_paired_session(paired_payload()))

    def get(url: str, **_kwargs: object) -> requests.Response:
        calls.append(f"{url}:{installed_cookie(service, 'at-main-av')}")
        if url == "https://www.primevideo.test/":
            return http_response(
                200,
                '<a data-testid="pv-nav-sign-out">Sign out</a> atv-ps-na.primevideo.com',
            )
        response = http_response(200)
        response._content = b'{"requestContext":{"marketplaceID":"marketplace"}}'
        return response

    service._ensure_fresh_paired_session = install_pairing  # type: ignore[method-assign]
    service.session.get = get  # type: ignore[method-assign]
    monkeypatch.setattr("AMZN.Service.authenticate", lambda *_args, **_kwargs: None)

    service.authenticate(browser_cookies())

    assert calls == [
        "pairing",
        "https://www.primevideo.test/:cookie-value",
        "https://atv-ps-na.primevideo.com/configuration:cookie-value",
    ]
    assert next(iter(service._fallback_cookies)).value == "browser-cookie"
    assert service._paired_authentication is True


def test_paired_request_retries_once_with_service_owned_provider_cookies(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    source = browser_cookies()
    source_cookie = next(cookie for cookie in source if cookie.name == "at-main-av")
    source_cookie.set_nonstandard_attr("SameSite", "Strict")
    service._retain_cookie_fallback(source)
    source_cookie.value = "mutated-after-retention"
    source_cookie.set_nonstandard_attr("SameSite", "Lax")
    service._paired_authentication = True
    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")
    responses = iter([http_response(401), http_response(200)])
    used_cookies: list[str | None] = []

    def get(*_args: object, **_kwargs: object) -> requests.Response:
        used_cookies.append(installed_cookie(service, "at-main-av"))
        return next(responses)

    service.session.get = get  # type: ignore[method-assign]

    response = service._authenticated_request("GET", "https://www.primevideo.test/catalogue")

    assert response.status_code == 200
    assert used_cookies == ["paired-cookie", "browser-cookie"]
    assert service._paired_authentication is False
    assert [cookie.domain for cookie in service._fallback_cookies] == [".primevideo.com"]
    retained = next(iter(service._fallback_cookies))
    assert retained is not source_cookie
    assert retained.get_nonstandard_attr("SameSite") == "Strict"


def test_cookie_fallback_requires_an_authentication_cookie(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    cookies = RequestsCookieJar()
    cookies.set("ubid-main", "browser-cookie", domain=".amazon.com", path="/")
    service._retain_cookie_fallback(cookies)
    service._paired_authentication = True
    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")

    assert service._install_cookie_fallback() is False
    assert installed_cookie(service, "at-main-av") == "paired-cookie"
    assert service._paired_authentication is True


def test_cookie_fallback_rejects_authentication_cookie_near_expiry(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    cookies = RequestsCookieJar()
    cookies.set(
        "at-main-av",
        "browser-cookie",
        domain=".primevideo.com",
        path="/",
        expires=int(time.time()) + 30,
    )
    service._retain_cookie_fallback(cookies)
    service._paired_authentication = True
    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")

    assert service._install_cookie_fallback() is False
    assert installed_cookie(service, "at-main-av") == "paired-cookie"
    assert service._paired_authentication is True


@pytest.mark.parametrize(
    ("status_code", "rejected_url"),
    [
        (401, "https://www.primevideo.test/playback"),
        (200, "https://www.primevideo.com/ap/signin"),
    ],
)
def test_cookie_fallback_retries_the_failed_request_only_once(
    tmp_path: Path,
    status_code: int,
    rejected_url: str,
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    rejected = http_response(status_code)
    rejected.url = rejected_url
    responses = iter([rejected, http_response(401)])
    calls: list[str] = []

    def post(url: str, **_kwargs: object) -> requests.Response:
        calls.append(url)
        return next(responses)

    service.session.post = post  # type: ignore[method-assign]

    response = service._authenticated_request("POST", "https://www.primevideo.test/playback", data="{}")

    assert response.status_code == 401
    assert calls == ["https://www.primevideo.test/playback"] * 2
    assert service._paired_authentication is False


@pytest.mark.parametrize(
    "rejected_url",
    [
        "https://www.primevideo.com/ap/challenge",
        "https://www.primevideo.com/captcha",
    ],
)
def test_account_challenges_do_not_use_cookie_fallback(tmp_path: Path, rejected_url: str) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    response = http_response(200)
    response.url = rejected_url
    service.session.get = lambda *_args, **_kwargs: response  # type: ignore[method-assign]

    assert service._authenticated_request("GET", "https://www.primevideo.com/catalogue") is response
    assert service._paired_authentication is True


@pytest.mark.parametrize("status_code", [403, 409, 429, 500])
def test_unrelated_paired_failure_does_not_use_cookie_fallback(tmp_path: Path, status_code: int) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    response = http_response(status_code)
    calls: list[str] = []

    def get(url: str, **_kwargs: object) -> requests.Response:
        calls.append(url)
        return response

    service.session.get = get  # type: ignore[method-assign]

    assert service._authenticated_request("GET", "https://www.primevideo.test/catalogue") is response
    assert calls == ["https://www.primevideo.test/catalogue"]
    assert service._paired_authentication is True


def test_signed_out_paired_home_retries_once_with_cookies_without_repair(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    session_file.write_text("saved pairing")
    service = make_service(session_file)
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    signed_out = http_response(200, '<a data-testid="pv-nav-sign-in">Sign in</a>')
    signed_out.url = "https://www.primevideo.com/"
    responses = iter([signed_out, http_response(200, '<a data-testid="pv-nav-sign-out">Sign out</a>')])
    used_cookies: list[str | None] = []

    def get(*_args: object, **_kwargs: object) -> requests.Response:
        used_cookies.append(installed_cookie(service, "at-main-av"))
        return next(responses)

    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")
    service.session.get = get  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda *_: pytest.fail("fallback must not create a device")  # type: ignore[method-assign]

    response = service._request_authenticated_home("https://www.primevideo.test/")

    assert response.status_code == 200
    assert used_cookies == ["paired-cookie", "browser-cookie"]
    assert session_file.read_text() == "saved pairing"


def test_signed_out_cookie_home_fails_without_pairing_repair(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._paired_authentication = False
    signed_out = http_response(200, '<a data-testid="pv-nav-sign-in">Sign in</a>')
    signed_out.url = "https://www.primevideo.com/"
    service.session.get = lambda *_args, **_kwargs: signed_out  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda *_: pytest.fail("cookie mode must not create a device")  # type: ignore[method-assign]

    with pytest.raises(EnvironmentError, match="rejected browser cookies"):
        service._request_authenticated_home("https://www.primevideo.com/")

    assert service._paired_authentication is False


def test_paired_home_maintenance_page_does_not_use_cookie_fallback(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    response = http_response(200, "Temporarily unavailable")
    response.url = "https://www.primevideo.test/"
    service.session.get = lambda *_args, **_kwargs: response  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda *_: pytest.fail("maintenance must not re-pair")  # type: ignore[method-assign]

    assert service._request_authenticated_home("https://www.primevideo.test/") is response
    assert service._paired_authentication is True


def test_unclassified_home_forbidden_does_not_use_cookie_fallback(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    response = http_response(403)
    service.session.get = lambda *_args, **_kwargs: response  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda *_: pytest.fail("unclassified failures must not re-pair")  # type: ignore[method-assign]

    with pytest.raises(requests.HTTPError, match="403"):
        service._request_authenticated_home("https://www.primevideo.test/")

    assert service._paired_authentication is True


@pytest.mark.parametrize("status_code", (403, 500))
def test_signed_out_marker_on_home_failure_does_not_use_cookie_fallback(tmp_path: Path, status_code: int) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")
    response = http_response(status_code, '<a data-testid="pv-nav-sign-in">Sign in</a>')
    service.session.get = lambda *_args, **_kwargs: response  # type: ignore[method-assign]

    with pytest.raises(requests.HTTPError):
        service._request_authenticated_home("https://www.primevideo.test/")

    assert service._paired_authentication is True
    assert installed_cookie(service, "at-main-av") == "paired-cookie"


def test_network_failure_does_not_use_cookie_fallback(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")
    service.session.get = lambda *_args, **_kwargs: (_ for _ in ()).throw(  # type: ignore[method-assign]
        requests.ConnectionError("network unavailable")
    )

    with pytest.raises(requests.ConnectionError, match="network unavailable"):
        service._authenticated_request("GET", "https://www.primevideo.test/catalogue")

    assert installed_cookie(service, "at-main-av") == "paired-cookie"
    assert service._paired_authentication is True


def test_playback_rebuilds_account_context_after_paired_rejection(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://atv-ps-na.primevideo.com/playback"}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "device"
    service.config["device_type"] = "browser-device"
    envelopes = iter(["paired-envelope", "cookie-envelope"])
    service._playback_envelope = lambda _title: next(envelopes)  # type: ignore[method-assign]
    service._playback_body = lambda _title, envelope: {"envelope": envelope}  # type: ignore[method-assign]
    configured: list[str] = []

    def configure_account() -> None:
        configured.append("cookies")
        service.marketplace_id = "cookie-marketplace"

    service._configure_account = configure_account  # type: ignore[attr-defined,method-assign]
    responses = iter([http_response(401), http_response(200)])
    requests_seen: list[tuple[str, str]] = []

    def post(_url: str, **kwargs: object) -> requests.Response:
        params = kwargs["params"]
        body = json.loads(str(kwargs["data"]))
        assert isinstance(params, dict)
        requests_seen.append((str(params["marketplaceID"]), str(body["envelope"])))
        return next(responses)

    service.session.post = post  # type: ignore[method-assign]

    response, envelope = service._request_playback(SimpleNamespace(id="title"))  # type: ignore[arg-type]

    assert response.status_code == 200
    assert envelope == "cookie-envelope"
    assert requests_seen == [
        ("paired-marketplace", "paired-envelope"),
        ("cookie-marketplace", "cookie-envelope"),
    ]
    assert configured == ["cookies"]
    assert service._paired_authentication is False


def test_playback_rebuilds_context_when_metadata_switches_to_cookies(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://atv-ps-na.primevideo.com/playback"}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "device"
    service.config["device_type"] = "browser-device"
    envelope_calls: list[str] = []

    def playback_envelope(_title: object) -> str:
        envelope_calls.append("requested")
        if len(envelope_calls) == 1:
            assert service._install_cookie_fallback()
            return "stale-envelope"
        return "cookie-envelope"

    service._playback_envelope = playback_envelope  # type: ignore[method-assign]
    service._playback_body = lambda _title, envelope: {"envelope": envelope}  # type: ignore[method-assign]
    configured: list[str] = []

    def configure_account() -> None:
        configured.append("cookies")
        service.marketplace_id = "cookie-marketplace"

    service._configure_account = configure_account  # type: ignore[attr-defined,method-assign]
    requests_seen: list[tuple[str, str]] = []

    def post(_url: str, **kwargs: object) -> requests.Response:
        params = kwargs["params"]
        body = json.loads(str(kwargs["data"]))
        assert isinstance(params, dict)
        requests_seen.append((str(params["marketplaceID"]), str(body["envelope"])))
        return http_response(200)

    service.session.post = post  # type: ignore[method-assign]

    response, envelope = service._request_playback(SimpleNamespace(id="title"))  # type: ignore[arg-type]

    assert response.status_code == 200
    assert envelope == "cookie-envelope"
    assert requests_seen == [("cookie-marketplace", "cookie-envelope")]
    assert configured == ["cookies"]
    assert envelope_calls == ["requested", "requested"]


def test_playback_rebuilds_context_after_catalogue_switches_to_cookies(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://paired.example/playback"}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "device"
    service.config["device_type"] = "device-type"

    catalogue_responses = iter([http_response(401), http_response(200)])
    service.session.get = lambda *_args, **_kwargs: next(catalogue_responses)  # type: ignore[method-assign]

    assert service._authenticated_request("GET", "https://www.primevideo.test/catalogue").status_code == 200
    assert service._paired_authentication is False

    configured: list[str] = []

    def configure_account() -> None:
        configured.append("cookies")
        service.endpoints["playback"] = "https://cookies.example/playback"
        service.marketplace_id = "cookie-marketplace"

    service._configure_account = configure_account  # type: ignore[attr-defined,method-assign]
    service._playback_envelope = lambda _title: "cookie-envelope"  # type: ignore[method-assign]
    service._playback_body = lambda _title, envelope: {"envelope": envelope}  # type: ignore[method-assign]
    requests_seen: list[tuple[str, str]] = []

    def post(url: str, **kwargs: object) -> requests.Response:
        params = kwargs["params"]
        assert isinstance(params, dict)
        requests_seen.append((url, str(params["marketplaceID"])))
        return http_response(200)

    service.session.post = post  # type: ignore[method-assign]

    response, envelope = service._request_playback(SimpleNamespace(id="title"))  # type: ignore[arg-type]

    assert response.status_code == 200
    assert envelope == "cookie-envelope"
    assert configured == ["cookies"]
    assert requests_seen == [("https://cookies.example/playback", "cookie-marketplace")]


@pytest.mark.parametrize(
    ("old_region_cookie_status", "expected_error"),
    ((200, False), (403, False), (500, True)),
)
def test_configuration_restarts_only_for_expected_old_region_results(
    tmp_path: Path, old_region_cookie_status: int, expected_error: bool
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service._account_configuration_stale = False
    service.config.update(
        {
            "device_type": "device-type",
            "endpoints": {
                "home": "https://www.primevideo.test/",
                "details": "https://www.primevideo.test/details",
                "search": "https://www.primevideo.test/search",
                "widgets": "https://www.primevideo.test/widgets",
                "metadata": "https://www.primevideo.test/metadata",
                "configuration": "/configuration",
                "playback": "/playback",
                "widevine_license": "/widevine",
                "playready_license": "/playready",
            },
            "stacks": {
                "na": "atv-ps-na.primevideo.com",
                "eu": "atv-ps-eu.primevideo.com",
            },
        }
    )
    responses = iter(
        [
            http_response(200, "atv-ps-na.primevideo.com"),
            http_response(401),
            http_response(
                old_region_cookie_status,
                json.dumps({"requestContext": {"marketplaceID": "cookie-marketplace"}}),
            ),
            http_response(200, "atv-ps-eu.primevideo.com"),
            http_response(200, json.dumps({"requestContext": {"marketplaceID": "cookie-marketplace"}})),
        ]
    )
    requests_seen: list[str] = []

    def get(url: str, **_kwargs: object) -> requests.Response:
        requests_seen.append(url)
        return next(responses)

    service.session.get = get  # type: ignore[method-assign]

    if expected_error:
        with pytest.raises(requests.HTTPError):
            service._configure_account()
    else:
        service._configure_account()

    if expected_error:
        assert requests_seen == [
            "https://www.primevideo.test/",
            "https://atv-ps-na.primevideo.com/configuration",
            "https://atv-ps-na.primevideo.com/configuration",
        ]
        assert service._account_configuration_stale is True
        return

    assert requests_seen == [
        "https://www.primevideo.test/",
        "https://atv-ps-na.primevideo.com/configuration",
        "https://atv-ps-na.primevideo.com/configuration",
        "https://www.primevideo.test/",
        "https://atv-ps-eu.primevideo.com/configuration",
    ]
    assert service.endpoints["playback"] == "https://atv-ps-eu.primevideo.com/playback"
    assert service.marketplace_id == "cookie-marketplace"
    assert service._account_configuration_stale is False


def test_licence_rejection_does_not_use_cookie_fallback(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.session.cookies.set("at-main-av", "paired-cookie", domain=".primevideo.com", path="/")
    service.endpoints = {"widevine_license": "https://www.primevideo.test/license"}
    service.config["device_type"] = "browser-device"
    service.device_id = "device"
    service.marketplace_id = "marketplace"
    response = http_response(401)
    calls: list[str] = []

    def post(url: str, **_kwargs: object) -> requests.Response:
        calls.append(url)
        return response

    service.session.post = post  # type: ignore[method-assign]
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234")
    track = SimpleNamespace(data={"amzn": {"playback_envelope": "envelope", "session_handoff_token": "handoff"}})

    with pytest.raises(RuntimeError, match="licence HTTP 401"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert calls == ["https://www.primevideo.test/license"]
    assert installed_cookie(service, "at-main-av") == "paired-cookie"
    assert service._paired_authentication is True
