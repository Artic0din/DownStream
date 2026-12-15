from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import requests
from requests.cookies import RequestsCookieJar
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from downstream.downloader.core.session import TimeoutHTTPAdapter
from downstream.downloader.core.titles import Title_T

from downstream.downloader.core.cdm.choice import reported_client
from downstream.services.AMZN import AMZN, TVAuthenticationRejected, TV_REQUEST_TIMEOUT_SECONDS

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
                "device_name": "DownStream test",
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
                "device_type": "android-tv-type",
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


def test_normalize_paired_session_preserves_tv_playback_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("downstream.services.AMZN.time.time", lambda: 1_000)

    state = AMZN._normalize_paired_session(paired_payload())

    assert set(state) == {
        "accessToken",
        "cookies",
        "deviceSerialNumber",
        "deviceType",
        "expiresAt",
        "refreshToken",
    }
    assert state["accessToken"] == "access"
    assert state["refreshToken"] == "refresh"
    assert state["expiresAt"] == 4_600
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


def test_approved_pairing_requires_the_registered_tv_identity() -> None:
    payload = paired_payload()
    del payload["extensions"]

    with pytest.raises(ValueError, match="paired device information"):
        AMZN._normalize_paired_session(payload)


def test_valid_saved_pairing_is_installed_without_network(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    session_file.write_text(json.dumps(state))
    session_file.chmod(0o600)
    service = make_service(session_file)

    service._ensure_fresh_paired_session()

    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"


def test_saved_pairing_with_an_expired_bearer_is_installed_without_renewal(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    state = {**AMZN._normalize_paired_session(paired_payload()), "accessToken": "stale", "expiresAt": 0}
    write_saved_session(session_file, state)
    service = make_service(session_file)
    service.session.post = lambda *_args, **_kwargs: pytest.fail("the bearer must not be renewed")  # type: ignore[method-assign]
    service._pair_interactively = lambda: pytest.fail("fresh cookies must not trigger pairing")  # type: ignore[method-assign]

    service._ensure_fresh_paired_session()

    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"
    assert json.loads(session_file.read_text()) == state


def test_legacy_saved_pairing_without_tv_identity_uses_browser_cookie_fallback(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    paired = AMZN._normalize_paired_session(paired_payload())
    legacy = {"refreshToken": paired["refreshToken"], "cookies": paired["cookies"]}
    write_saved_session(session_file, legacy)
    service = make_service(session_file)
    service._input_bridge = NoUserBridge()
    service._retain_cookie_fallback(browser_cookies())

    service._ensure_fresh_paired_session()

    assert service._paired_authentication is False
    assert service._tv_session is None
    assert installed_cookie(service, "at-main-av") == "browser-cookie"


def test_expired_website_cookies_trigger_pairing(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    state["cookies"][0]["expires"] = 0
    session_file.write_text(json.dumps(state))
    session_file.chmod(0o600)
    service = make_service(session_file)
    service._pair_interactively = lambda: paired_payload(refresh="repaired-refresh")  # type: ignore[method-assign]

    service._ensure_fresh_paired_session()

    saved = json.loads(session_file.read_text())
    assert saved["refreshToken"] == "repaired-refresh"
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

    with pytest.raises(ValueError, match="regular owner-only file"):
        service._ensure_fresh_paired_session()


def write_saved_session(path: Path, state: dict[str, object]) -> None:
    path.write_text(json.dumps(state))
    path.chmod(0o600)


def test_repair_adopts_a_newer_saved_session_without_pairing_again(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    newer = AMZN._normalize_paired_session(paired_payload(refresh="newer-refresh"))
    write_saved_session(session_file, newer)
    service = make_service(session_file)
    service._pair_interactively = lambda: pytest.fail("a newer saved session must be adopted")  # type: ignore[method-assign]

    service._repair_rejected_paired_session("rejected-refresh")

    assert service._paired_authentication is True
    assert service._paired_refresh_token == "newer-refresh"
    assert json.loads(session_file.read_text()) == newer


def test_repair_pairs_again_and_saves_when_the_saved_session_is_the_rejected_one(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    write_saved_session(session_file, AMZN._normalize_paired_session(paired_payload(refresh="rejected-refresh")))
    service = make_service(session_file)
    service._pair_interactively = lambda: paired_payload(refresh="repaired-refresh")  # type: ignore[method-assign]

    service._repair_rejected_paired_session("rejected-refresh")

    assert service._paired_refresh_token == "repaired-refresh"
    assert json.loads(session_file.read_text())["refreshToken"] == "repaired-refresh"


@pytest.mark.parametrize("pairing_clock", ["downstream.services.AMZN.pairing"], indirect=True)
@pytest.mark.parametrize("duration", [600, 10**30], ids=["valid", "overflow"])
def test_pairing_waits_with_the_provider_timeout_and_interval(
    pairing_clock: datetime,
    duration: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = make_service(tmp_path / "amazon.json")
    code_response = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "public_code": "ABCDE",
            "private_code": "private-code",
            "expires_in": duration,
            "polling_interval_in_seconds": 3,
        },
    )
    registered_serials: list[str] = []

    def post(*_args: object, **kwargs: object) -> object:
        request = kwargs["json"]
        assert isinstance(request, dict)
        code_data = request["code_data"]
        assert isinstance(code_data, dict)
        registered_serials.append(str(code_data["device_serial"]))
        return code_response

    monkeypatch.setattr(service.session, "post", post)
    calls: list[tuple[str, object, float, float]] = []

    def wait_for_approval(
        message: str,
        poll: object,
        *,
        timeout: float,
        interval: float,
        url: str | None = None,
        code: str | None = None,
        expires_at: object = None,
    ) -> dict[str, object]:
        assert (url, code) == ("https://www.amazon.com/code", "ABCDE")
        assert expires_at == pairing_clock + timedelta(seconds=duration)
        assert "private-code" not in message
        calls.append((message, poll, timeout, interval))
        payload = paired_payload()
        del payload["extensions"]
        return payload

    service.wait_for_approval = wait_for_approval  # type: ignore[method-assign]

    if duration != 600:
        with pytest.raises(ValueError, match=r"Amazon returned invalid pairing expiry"):
            service._pair_interactively()
        return
    paired = service._pair_interactively()
    extensions = paired["extensions"]
    assert isinstance(extensions, dict)
    device_info = extensions["device_info"]
    assert isinstance(device_info, dict)
    assert device_info["device_type"] == "android-tv-type"
    device_serial_number = device_info["device_serial_number"]
    assert isinstance(device_serial_number, str)
    assert device_serial_number == registered_serials[0]
    message, poll, timeout, interval = calls[0]
    assert "ABCDE" in message
    assert (timeout, interval) == (600, 3)
    assert getattr(poll, "__name__", "") == "poll"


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
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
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
            "stacks": {"fe": "atv-ps-fe.primevideo.com"},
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
                '<a data-testid="pv-nav-sign-out">Sign out</a> atv-ps-fe.primevideo.com',
            )
        response = http_response(200)
        response._content = b'{"requestContext":{"marketplaceID":"marketplace"}}'
        return response

    service._ensure_fresh_paired_session = install_pairing  # type: ignore[method-assign]
    service.session.get = get  # type: ignore[method-assign]
    monkeypatch.setattr("downstream.services.AMZN.Service.authenticate", lambda *_args, **_kwargs: None)

    service.authenticate(browser_cookies())

    assert calls == [
        "pairing",
        "https://www.primevideo.test/:cookie-value",
        "https://atv-ps-fe.primevideo.com/configuration:cookie-value",
    ]
    assert next(iter(service._fallback_cookies)).value == "browser-cookie"
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == ["ready", "authenticated"]
    assert service._paired_authentication is True


def test_authenticate_rejects_a_malformed_profile_preference_before_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service.config["preferences"] = {"profile": "Kids"}
    service._ensure_fresh_paired_session = lambda: pytest.fail("pairing must not start")  # type: ignore[method-assign]
    monkeypatch.setattr("downstream.services.AMZN.Service.authenticate", lambda *_args, **_kwargs: None)

    with pytest.raises(ValueError, match="profile preference must be a non-negative integer"):
        service.authenticate(browser_cookies())


def test_cookie_authentication_ignores_a_malformed_profile_preference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    del service.config["session_file"]
    service.observe_authentication = authentication_observations.append
    service.config["preferences"] = {"profile": "Kids"}
    service._configure_account = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr("downstream.services.AMZN.Service.authenticate", lambda *_args, **_kwargs: None)

    service.authenticate(browser_cookies())

    assert service._paired_authentication is False


@pytest.mark.parametrize("host", ["atv-ps.primevideo.com", "atv-ps-na.primevideo.com", "atv-ps-eu.primevideo.com"])
def test_configuration_refuses_a_non_australian_playback_stack(tmp_path: Path, host: str) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.config.update(
        {
            "endpoints": {"home": "https://www.primevideo.test/"},
            "stacks": {"fe": "atv-ps-fe.primevideo.com"},
        }
    )
    service.session.get = lambda *_args, **_kwargs: http_response(200, host)  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="not on the Australian"):
        service._configure_account()


def test_configuration_refuses_an_untrusted_playback_stack(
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
            "stacks": {"fe": "untrusted.example"},
        }
    )
    monkeypatch.setattr(
        service.session,
        "get",
        lambda *_args, **_kwargs: http_response(
            200,
            '<a data-testid="pv-nav-sign-out">Sign out</a> atv-ps-fe.primevideo.com',
        ),
    )

    with pytest.raises(ValueError, match="invalid playback URL"):
        service._configure_account()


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
    ("url", "expected"),
    [
        ("https://www.primevideo.com/ap/signin", True),
        ("https://www.amazon.com.au/ap/signin", True),
        ("https://www.amazon.com/ap/signin", True),
        ("https://www.amazon.com/ap/signin/ref=atv", True),
        ("https://evil.example/ap/signin", False),
        ("https://www.amazon.com.au/gp/video/mystuff", False),
    ],
)
def test_authentication_rejected_checks_signin_hosts_independently_of_cookie_domains(
    url: str,
    expected: bool,
) -> None:
    response = http_response(200)
    response.url = url
    assert AMZN._authentication_rejected(response) is expected
    assert AMZN._provider_cookie_domain("amazon.com") is False
    assert AMZN._provider_cookie_domain(".amazon.com") is False


@pytest.mark.parametrize(
    ("status_code", "rejected_url"),
    [
        (401, "https://www.primevideo.test/playback"),
        (200, "https://www.primevideo.com/ap/signin"),
    ],
)
@pytest.mark.parametrize("retry_status", [401, 500])
def test_cookie_fallback_retries_the_failed_request_only_once(
    tmp_path: Path,
    status_code: int,
    rejected_url: str,
    retry_status: int,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    rejected = http_response(status_code)
    rejected.url = rejected_url
    responses = iter([rejected, http_response(retry_status)])
    calls: list[str] = []

    def post(url: str, **_kwargs: object) -> requests.Response:
        calls.append(url)
        return next(responses)

    service.session.post = post  # type: ignore[method-assign]

    response = service._authenticated_request("POST", "https://www.primevideo.test/playback", data="{}")

    assert response.status_code == retry_status
    assert calls == ["https://www.primevideo.test/playback"] * 2
    assert service._paired_authentication is False
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]


def test_cookie_fallback_keeps_recovery_pending_until_a_later_authenticated_success(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    responses = iter([http_response(401), http_response(503), http_response(200)])
    service.session.post = lambda *_args, **_kwargs: next(responses)  # type: ignore[method-assign]

    assert service._authenticated_request("POST", "https://www.primevideo.test/playback").status_code == 503
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert service._authenticated_request("POST", "https://www.primevideo.test/playback").status_code == 200
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "cookies"


def test_cookie_fallback_transport_failure_completes_only_on_the_original_request(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    post_responses: list[requests.Response | requests.RequestException] = [
        http_response(401),
        requests.ConnectionError("provider unavailable"),
        http_response(200),
    ]

    def post(*_args: object, **_kwargs: object) -> requests.Response:
        response = post_responses.pop(0)
        if isinstance(response, requests.RequestException):
            raise response
        return response

    service.session.post = post  # type: ignore[method-assign]
    service.session.get = lambda *_args, **_kwargs: http_response(200)  # type: ignore[method-assign]

    with pytest.raises(requests.ConnectionError, match="provider unavailable"):
        service._authenticated_request("POST", "https://www.primevideo.test/playback")
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert service._authenticated_request("GET", "https://www.primevideo.test/catalogue").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert service._authenticated_request("POST", "https://www.primevideo.test/playback").status_code == 200
    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == "cookies"


def test_cookie_fallback_sign_in_retry_is_not_authenticated(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    rejected = http_response(401)
    signed_out = http_response(200)
    signed_out.url = "https://www.primevideo.com/ap/signin"
    responses = iter([rejected, signed_out])
    service.session.post = lambda *_args, **_kwargs: next(responses)  # type: ignore[method-assign]

    response = service._authenticated_request("POST", "https://www.primevideo.test/playback", data="{}")

    assert response is signed_out
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]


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


def test_unclassified_home_forbidden_does_not_use_cookie_fallback(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    response = http_response(403)
    service.session.get = lambda *_args, **_kwargs: response  # type: ignore[method-assign]
    service._repair_rejected_paired_session = lambda *_: pytest.fail("unclassified failures must not re-pair")  # type: ignore[method-assign]

    with pytest.raises(requests.HTTPError, match="403"):
        service._request_authenticated_home("https://www.primevideo.test/")

    assert service._paired_authentication is True
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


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


def test_network_failure_does_not_use_cookie_fallback(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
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
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_playback_rebuilds_account_context_after_paired_rejection(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://atv-ps-fe.primevideo.com/playback"}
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
        service._account_configuration_stale = False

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


def test_registered_tv_playback_rejection_uses_browser_cookie_fallback(
    tmp_path: Path,
    authentication_observations: list[object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    write_saved_session(session_file, state)
    service = make_service(session_file)
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._install_paired_session(state)
    service.endpoints = {"playback": "https://atv-ps-fe.primevideo.com/playback"}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "browser-device-id"
    service.config["device_type"] = "browser-device-type"

    def reject_tv_playback(_title: Title_T) -> tuple[requests.Response, str]:
        raise TVAuthenticationRejected("rejected")

    monkeypatch.setattr(
        service,
        "_request_living_room_playback",
        reject_tv_playback,
    )
    monkeypatch.setattr(service, "_playback_envelope", lambda _title: "browser-envelope")
    monkeypatch.setattr(service, "_playback_body", lambda _title, envelope: {"envelope": envelope})
    configured: list[str] = []

    def configure_account() -> None:
        configured.append("cookies")
        service.marketplace_id = "cookie-marketplace"
        service._account_configuration_stale = False

    monkeypatch.setattr(service, "_configure_account", configure_account)
    requests_seen: list[tuple[str, str]] = []

    def post(_url: str, **kwargs: object) -> requests.Response:
        params = kwargs["params"]
        body = json.loads(str(kwargs["data"]))
        assert isinstance(params, dict)
        requests_seen.append((str(params["marketplaceID"]), str(body["envelope"])))
        return http_response(200)

    monkeypatch.setattr(service.session, "post", post)

    title = cast(Title_T, SimpleNamespace(id="title"))
    response, envelope = service._request_playback(title)

    assert response.status_code == 200
    assert envelope == "browser-envelope"
    assert configured == ["cookies"]
    assert requests_seen == [("cookie-marketplace", "browser-envelope")]
    assert service._paired_authentication is False
    assert service._tv_session is None
    assert [(item.state.value, item.method, item.next_method) for item in authentication_observations] == [
        ("session_rejected", "pairing", None),
        ("fallback", "pairing", "cookies"),
    ]


def test_registered_tv_rejection_repairs_immediately_without_browser_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload(refresh="rejected-refresh"))
    write_saved_session(session_file, state)
    service = make_service(session_file)
    service._install_paired_session(state)
    monkeypatch.setattr(service, "_pair_interactively", lambda: paired_payload(refresh="repaired-refresh"))
    responses = iter(
        [
            TVAuthenticationRejected("rejected"),
            (http_response(200), "repaired-envelope"),
        ]
    )

    refresh_tokens_seen: list[str | None] = []

    def request_living_room(_title: Title_T) -> tuple[requests.Response, str]:
        refresh_tokens_seen.append(service._tv_session.refresh_token if service._tv_session else None)
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(service, "_request_living_room_playback", request_living_room)

    response, envelope = service._request_playback(cast(Title_T, SimpleNamespace(id="title")))

    assert response.status_code == 200
    assert envelope == "repaired-envelope"
    assert refresh_tokens_seen == ["rejected-refresh", "repaired-refresh"]
    assert service._tv_session is not None
    assert service._tv_session.refresh_token == "repaired-refresh"
    assert json.loads(session_file.read_text())["refreshToken"] == "repaired-refresh"


@pytest.mark.parametrize("status_code", [400, 403])
@pytest.mark.parametrize(
    ("operation", "path", "actor_token"),
    [
        ("profile request", "profiles/profileSelection", None),
        ("living-room details request", "detailsPage/detailsPageATF", "actor"),
    ],
    ids=("profile", "details"),
)
def test_living_room_request_errors_keep_the_registered_tv_session(
    tmp_path: Path,
    authentication_observations: list[object],
    monkeypatch: pytest.MonkeyPatch,
    assert_not_login_failure: Callable[[BaseException], None],
    operation: str,
    path: str,
    actor_token: str | None,
    status_code: int,
) -> None:
    session_file = tmp_path / "amazon.json"
    state = AMZN._normalize_paired_session(paired_payload())
    write_saved_session(session_file, state)
    service = make_service(session_file)
    service.observe_authentication = authentication_observations.append
    service._install_paired_session(state)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("a request error must not pair again"))
    service.endpoints = {"playback": "https://atv-ps-fe.primevideo.com/playback"}
    tv_session = service._tv_session
    assert tv_session is not None
    tv_session.actor_token, tv_session.actor_expires_at = actor_token, 2_000_000_000
    tv_requests: list[str] = []

    def reject(url: str, **_kwargs: object) -> requests.Response:
        tv_requests.append(url)
        return http_response(status_code)

    monkeypatch.setattr(service._tv_http, "get", reject)
    monkeypatch.setattr(service._tv_http, "post", reject)

    with pytest.raises(RuntimeError) as raised:
        service._request_playback(cast(Title_T, SimpleNamespace(id="title")))

    expected_message = (
        f"Amazon {operation} was refused" if status_code == 403 else f"Amazon {operation} failed (HTTP {status_code})"
    )
    assert str(raised.value) == expected_message
    assert_not_login_failure(raised.value)
    assert tv_requests == [f"https://atv-ps-fe.primevideo.com/lrcedge/getDataByJavaTransform/v1/lr/{path}"]
    assert service._tv_session is tv_session
    assert (tv_session.access_token, tv_session.actor_token) == ("access", actor_token)
    assert service._paired_authentication is True
    assert authentication_observations == []
    assert json.loads(session_file.read_text()) == state


def test_registered_tv_http_session_uses_tv_headers_without_browser_cookies(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.session.cookies.set("browser-only", "secret", domain=".amazon.com", path="/")

    service._install_paired_session(AMZN._normalize_paired_session(paired_payload()))

    assert service._tv_http is not service.session
    assert service._tv_http.headers["User-Agent"] == "Android TV"
    assert list(service._tv_http.cookies) == []
    adapter = service._tv_http.get_adapter("https://")
    assert isinstance(adapter, TimeoutHTTPAdapter)
    assert adapter.default_timeout == TV_REQUEST_TIMEOUT_SECONDS
    assert adapter.max_retries == service.session.get_adapter("https://").max_retries


@pytest.mark.parametrize(
    "retry_failure",
    [http_response(503), requests.ConnectionError("provider unavailable")],
    ids=("http-503", "transport"),
)
def test_playback_cookie_fallback_stays_pending_until_payload_validation(
    tmp_path: Path,
    authentication_observations: list[object],
    retry_failure: requests.Response | requests.ConnectionError,
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    playback_url = "https://atv-ps-fe.primevideo.com/playback"
    service.endpoints = {"playback": playback_url}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "device"
    service.config["device_type"] = "browser-device"
    service._playback_envelope = lambda _title: "envelope"  # type: ignore[method-assign]
    service._playback_body = lambda _title, envelope: {"envelope": envelope}  # type: ignore[method-assign]

    def configure_account() -> None:
        service._account_configuration_stale = False

    service._configure_account = configure_account  # type: ignore[attr-defined,method-assign]
    responses = iter([http_response(401), retry_failure, http_response(200), http_response(200)])

    def post(*_args: object, **_kwargs: object) -> requests.Response:
        response = next(responses)
        if isinstance(response, requests.RequestException):
            raise response
        return response

    service.session.post = post  # type: ignore[method-assign]
    title = SimpleNamespace(id="title")

    if isinstance(retry_failure, requests.RequestException):
        with pytest.raises(requests.ConnectionError, match="provider unavailable"):
            service._request_playback(title)  # type: ignore[arg-type]
    else:
        assert service._request_playback(title)[0].status_code == 503  # type: ignore[arg-type]
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]
    assert authentication_observations[-1].next_method == "cookies"
    assert authentication_observations[-1].failure.value == "authentication_rejected"
    assert service._auth_lifecycle.pending_recovery_key == ("POST", "playback")

    assert service._request_playback(title)[0].status_code == 200  # type: ignore[arg-type]
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]
    assert service._auth_lifecycle.pending_recovery_key == ("POST", "playback")

    assert service._request_playback(title)[0].status_code == 200  # type: ignore[arg-type]
    assert all(item.state.value != "authenticated" for item in authentication_observations)


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        ({"globalError": "account unavailable"}, "^Amazon playback failed$"),
        (
            {"errorsByResource": {"vodPlaybackUrls": {"errorCode": "PRS.Dependency.Denied"}}},
            "^Amazon playback failed$",
        ),
        (None, None),
    ],
    ids=("global-error", "resource-error", "invalid-json"),
)
def test_playback_errors_do_not_complete_cookie_recovery(
    tmp_path: Path,
    authentication_observations: list[object],
    payload: dict[str, object] | None,
    expected_error: str | None,
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://atv-ps-fe.primevideo.com/playback"}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "device"
    service.config["device_type"] = "browser-device"
    service._playback_envelope = lambda _title: "envelope"  # type: ignore[method-assign]
    service._playback_body = lambda _title, envelope: {"envelope": envelope}  # type: ignore[method-assign]

    def configure_account() -> None:
        service._account_configuration_stale = False

    service._configure_account = configure_account  # type: ignore[attr-defined,method-assign]
    retry = http_response(200, json.dumps(payload) if payload is not None else "not-json")
    responses = iter([http_response(401), retry])
    service.session.post = lambda *_args, **_kwargs: next(responses)  # type: ignore[method-assign]
    title = SimpleNamespace(id="title", language=None, data={})

    if expected_error is None:
        with pytest.raises(ValueError):
            service.get_tracks(title)  # type: ignore[arg-type]
    else:
        with pytest.raises(RuntimeError, match=expected_error):
            service.get_tracks(title)  # type: ignore[arg-type]

    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]
    assert service._auth_lifecycle.pending_recovery_key == ("POST", "playback")


@pytest.mark.parametrize("failure", [http_response(403), requests.ConnectionError("network unavailable")])
def test_playback_does_not_fallback_for_unrelated_failures(
    tmp_path: Path,
    authentication_observations: list[object],
    failure: requests.Response | requests.ConnectionError,
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://atv-ps-fe.primevideo.com/playback"}
    service.marketplace_id = "paired-marketplace"
    service.device_id = "device"
    service.config["device_type"] = "browser-device"
    service._playback_envelope = lambda _title: "envelope"  # type: ignore[method-assign]
    service._playback_body = lambda _title, envelope: {"envelope": envelope}  # type: ignore[method-assign]

    def post(*_args: object, **_kwargs: object) -> requests.Response:
        if isinstance(failure, requests.RequestException):
            raise failure
        return failure

    service.session.post = post  # type: ignore[method-assign]
    title = SimpleNamespace(id="title")

    if isinstance(failure, requests.RequestException):
        with pytest.raises(requests.ConnectionError, match="network unavailable"):
            service._request_playback(title)  # type: ignore[arg-type]
    else:
        assert service._request_playback(title)[0].status_code == 403  # type: ignore[arg-type]

    assert service._paired_authentication is True
    assert authentication_observations == []


def test_playback_rebuilds_context_when_metadata_switches_to_cookies(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._retain_cookie_fallback(browser_cookies())
    service._paired_authentication = True
    service.endpoints = {"playback": "https://atv-ps-fe.primevideo.com/playback"}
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
            "stacks": {"fe": "atv-ps-fe.primevideo.com"},
        }
    )
    responses = iter(
        [
            http_response(200, "atv-ps-fe.primevideo.com"),
            http_response(401),
            http_response(
                old_region_cookie_status,
                json.dumps({"requestContext": {"marketplaceID": "cookie-marketplace"}}),
            ),
            http_response(200, "atv-ps-fe.primevideo.com"),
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
            "https://atv-ps-fe.primevideo.com/configuration",
            "https://atv-ps-fe.primevideo.com/configuration",
        ]
        assert service._account_configuration_stale is True
        return

    assert requests_seen == [
        "https://www.primevideo.test/",
        "https://atv-ps-fe.primevideo.com/configuration",
        "https://atv-ps-fe.primevideo.com/configuration",
        "https://www.primevideo.test/",
        "https://atv-ps-fe.primevideo.com/configuration",
    ]
    assert service.endpoints["playback"] == "https://atv-ps-fe.primevideo.com/playback"
    assert service.marketplace_id == "cookie-marketplace"
    assert service._account_configuration_stale is False


def test_licence_rejection_does_not_use_cookie_fallback(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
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
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_a_first_run_without_a_user_uses_unexpired_browser_cookies(
    tmp_path: Path, provider_requests: list[str], authentication_observations: list[object]
) -> None:
    # #481: a search or list job cannot approve a pairing, and the cookies it was given were never tried.
    session_file = tmp_path / "amazon.json"
    service = make_service(session_file)
    service._input_bridge = NoUserBridge()
    service.observe_authentication = authentication_observations.append
    service._retain_cookie_fallback(browser_cookies())

    service._ensure_fresh_paired_session()

    assert installed_cookie(service, "at-main-av") == "browser-cookie"
    assert service._paired_authentication is False
    assert not session_file.exists()
    assert provider_requests == []
    assert [(item.state.value, item.method, item.next_method) for item in authentication_observations] == [
        ("fallback", "pairing", "cookies")
    ]


def test_a_first_run_without_a_user_or_browser_cookies_still_reports_no_user(
    tmp_path: Path, provider_requests: list[str]
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._ensure_fresh_paired_session()

    assert provider_requests == []


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []


def test_a_failed_session_store_warns_and_the_pairing_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the paired session is already in memory; a disk error must not kill the run.
    session_file = tmp_path / "amazon.json"
    service = make_service(session_file)
    service._pair_interactively = lambda: paired_payload()  # type: ignore[method-assign]

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="AMZN")

    service._ensure_fresh_paired_session()

    assert service.session.cookies.get("at-main-av", domain=".primevideo.com") == "cookie-value"
    warnings = [record.getMessage() for record in caplog.records if record.name == "AMZN"]
    assert warnings == [
        "AMZN session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert not session_file.exists()


def test_saved_pairing_reports_the_tv_cdm_client(tmp_path: Path) -> None:
    session_file = tmp_path / "amazon.json"
    write_saved_session(session_file, AMZN._normalize_paired_session(paired_payload()))
    service = make_service(session_file)
    service.cdm_clients = ("tv", "web")

    service._ensure_fresh_paired_session()

    assert service.cdm_client == "tv"
    assert reported_client(service) == "tv"


def test_cookie_fallback_reports_the_web_cdm_client(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.cdm_clients = ("tv", "web")
    service.cdm_client = "tv"
    service._retain_cookie_fallback(browser_cookies())

    assert service._install_cookie_fallback() is True

    assert reported_client(service) == "web"


def test_tv_fallback_retries_playback_on_the_web_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authentication_observations: list[object]
) -> None:
    # #191 review: the retried browser request asked for the TV device's Widevine while the web device is PlayReady.
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
    service.cdm_clients = ("tv", "web")
    service.cdm_client = "tv"
    service._retain_cookie_fallback(browser_cookies())
    devices = {"tv": SimpleNamespace(is_playready=False), "web": SimpleNamespace(is_playready=True)}

    def follow(served: AMZN) -> None:
        served.ctx.obj.cdm = devices[cast(str, reported_client(served))]

    service.ctx = SimpleNamespace(obj=SimpleNamespace(cdm=devices["tv"], follow_client=follow))
    asked: list[str] = []
    monkeypatch.setattr(service, "_configure_account", lambda: None)
    monkeypatch.setattr(service, "_request_playback", lambda title: (asked.append(service.drm_type), "envelope"))

    service._fallback_from_tv_authentication(cast(Title_T, SimpleNamespace(id="title")))

    assert asked == ["PlayReady"]
    assert service.ctx.obj.cdm is devices["web"]


def test_authenticate_emits_cookies_once_when_paired_home_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(tmp_path / "amazon.json")
    service.observe_authentication = authentication_observations.append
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
            "stacks": {"fe": "atv-ps-fe.primevideo.com"},
        }
    )

    def install_pairing() -> None:
        service._install_paired_session(AMZN._normalize_paired_session(paired_payload()))

    signed_out = http_response(200, '<a data-testid="pv-nav-sign-in">Sign in</a>')
    signed_out.url = "https://www.primevideo.com/"
    signed_in = http_response(200, '<a data-testid="pv-nav-sign-out">Sign out</a> atv-ps-fe.primevideo.com')
    config_response = http_response(200)
    config_response._content = b'{"requestContext":{"marketplaceID":"marketplace"}}'
    home_responses = iter([signed_out, signed_in])

    def get(url: str, **_kwargs: object) -> requests.Response:
        if url == "https://www.primevideo.test/":
            return next(home_responses)
        return config_response

    service._ensure_fresh_paired_session = install_pairing  # type: ignore[method-assign]
    service.session.get = get  # type: ignore[method-assign]
    monkeypatch.setattr("downstream.services.AMZN.Service.authenticate", lambda *_args, **_kwargs: None)

    service.authenticate(browser_cookies())

    authenticated = [
        (item.state.value, item.method) for item in authentication_observations if item.state.value == "authenticated"
    ]
    assert authenticated == [("authenticated", "cookies")]


def test_amzn_closes_tv_http_on_fallback_reinstall_and_close(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    closed: list[str] = []

    class TrackedHttp:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    service._tv_http = TrackedHttp("first")
    service._install_paired_session(AMZN._normalize_paired_session(paired_payload()))
    assert closed == ["first"]
    assert isinstance(service._tv_http, requests.Session)

    second = TrackedHttp("second")
    service._tv_http.close()
    service._tv_http = second
    service._retain_cookie_fallback(browser_cookies())
    assert service._install_cookie_fallback() is True
    assert closed == ["first", "second"]
    assert service._tv_http is None

    service._tv_http = TrackedHttp("third")
    service.close()
    service.close()
    assert closed == ["first", "second", "third"]
    assert service._tv_http is None


def test_install_paired_session_leaves_active_credentials_unchanged_on_invalid_cookies(tmp_path: Path) -> None:
    service = make_service(tmp_path / "amazon.json")
    service._install_paired_session(AMZN._normalize_paired_session(paired_payload(refresh="original-refresh")))
    original_tv_session = service._tv_session
    original_tv_http = service._tv_http

    bad_state = AMZN._normalize_paired_session(paired_payload(refresh="bad-refresh"))
    bad_state["cookies"] = [
        {"name": "at-main-av", "value": "x", "domain": ".primevideo.com", "path": "/", "expires": 0}
    ]

    with pytest.raises(ValueError, match="saved cookie expiry"):
        service._install_paired_session(bad_state)

    assert service._paired_refresh_token == "original-refresh"
    assert service._tv_session is original_tv_session
    assert service._tv_http is original_tv_http
    service.close()
