from __future__ import annotations

from collections.abc import Callable
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from unshackle.core.session import RnetCookieAdapter

from PMTP import PMTP
from PMTP.pairing import DevicePairing


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class EmptyBodyResponse(FakeResponse):
    """A reply with no body, like the captured region-block 403: reading JSON fails."""

    def __init__(self, status_code: int) -> None:
        super().__init__(None, status_code)

    def json(self) -> object:
        raise requests.exceptions.JSONDecodeError("Expecting value", "", 0)


class FakeSession:
    def __init__(self, *responses: FakeResponse | requests.RequestException) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.cookie_snapshots: list[dict[str, str]] = []
        self.cookies = requests.cookies.RequestsCookieJar()

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        self.cookie_snapshots.append({cookie.name: cookie.value for cookie in self.cookies})
        response = self.responses.pop(0)
        if isinstance(response, requests.RequestException):
            raise response
        return response


def cookie_state(value: str) -> dict[str, object]:
    return {
        "name": "CBS_COM",
        "value": value,
        "domain": ".paramountplus.com",
        "path": "/",
        "expires": None,
        "secure": True,
        "domain_specified": True,
    }


def browser_cookies(value: str, *, include_unrelated: bool = False) -> requests.cookies.RequestsCookieJar:
    jar = requests.cookies.RequestsCookieJar()
    jar.set("CBS_COM", value, domain=".paramountplus.com", path="/")
    if include_unrelated:
        jar.set("other", "unrelated", domain="example.com", path="/")
    return jar


def saved_pairing_service(
    tmp_path: Path,
    *responses: FakeResponse | requests.RequestException,
) -> tuple[PMTP, Path]:
    session_path = tmp_path / "pmtp-session.json"
    PMTP._write_session_state(session_path, {"cookies": [cookie_state("paired-cookie")]})
    service = object.__new__(PMTP)
    service.session = FakeSession(*responses)
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {
        "login_status": "https://www.paramountplus.com/status",
        "movie": "https://www.paramountplus.com/movies/{title_id}",
    }
    service.region_config = {"endpoints": {"irdeto_session": "https://www.paramountplus.com/media"}}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(
        debug=lambda *_: None, info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None
    )
    service.config = {"session_file": str(session_path), "device": {}}
    service._session_cache = {}
    service._pair_interactively = lambda: pytest.fail("saved pairing fallback must not create a device")
    return service, session_path


def pairing(session: FakeSession) -> DevicePairing:
    return DevicePairing(
        session,
        base_url="https://www.intl.paramountplus.com",
        approval_url="https://www.paramountplus.com/activate/androidtv/",
        device_name="SHIELD Android TV",
        at_token=lambda: "signed-at-token",
        device_id="device-id",
    )


def test_authentication_metadata_requires_pairing_or_paramount_cookies() -> None:
    assert PMTP.AUTH_METHODS == ("pairing", "cookies")
    assert PMTP.ANONYMOUS_SEARCH is False


def test_authenticate_prefers_a_saved_paired_session_over_browser_cookies(tmp_path: Path) -> None:
    service, _ = saved_pairing_service(tmp_path, FakeResponse({"isLoggedIn": True}))

    service.authenticate(browser_cookies("browser-cookie"))

    assert service.session.cookies.get("CBS_COM") == "paired-cookie"
    assert service.client.cookies.get("CBS_COM") == "paired-cookie"


def test_authenticate_uses_cookies_without_pairing_configuration(tmp_path: Path) -> None:
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({"isLoggedIn": True}))
    session_path.unlink()
    service.config = {"device": {}}

    service.authenticate(browser_cookies("browser-cookie"))

    assert service.session.cookies.get("CBS_COM") == "browser-cookie"
    assert not session_path.exists()


def test_rejected_cookies_without_pairing_configuration_are_reported_as_rejected(
    tmp_path: Path, authentication_observations: list[object]
) -> None:
    # #482: the error named session_file, so the job reported a configuration problem instead of rejected cookies.
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({}, 401))
    session_path.unlink()
    service.config = {"device": {}}
    service.observe_authentication = authentication_observations.append

    with pytest.raises(ValueError, match="rejected the login cookies"):
        service.authenticate(browser_cookies("expired-cookie"))

    last = authentication_observations[-1]
    assert (last.state.value, last.method) == ("session_rejected", "cookies")


@pytest.mark.parametrize("cookies", [None, browser_cookies("")], ids=["no-cookies", "empty-login-cookie"])
def test_no_login_cookie_and_no_pairing_configuration_still_asks_for_a_session_file(
    tmp_path: Path, cookies: requests.cookies.RequestsCookieJar | None, authentication_observations: list[object]
) -> None:
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({}, 401))
    session_path.unlink()
    service.config = {"device": {}}
    service.observe_authentication = authentication_observations.append

    with pytest.raises(ValueError, match="Configure services.PMTP.session_file"):
        service.authenticate(cookies)

    # An export with no login value was never offered to Paramount+, so nothing was rejected.
    assert service.session.calls == []
    assert [item.state.value for item in authentication_observations] == ["ready"]


def test_authenticate_rejects_unsafe_session_path_even_with_browser_cookies(tmp_path: Path) -> None:
    service, _ = saved_pairing_service(tmp_path, FakeResponse({"isLoggedIn": True}))
    service.config["session_file"] = str(Path(__file__).parents[2] / "private-session.json")

    with pytest.raises(ValueError, match="outside the service repository"):
        service.authenticate(browser_cookies("browser-cookie"))

    assert service.session.calls == []


def no_user_first_run(tmp_path: Path, login_status: FakeResponse) -> tuple[PMTP, Path]:
    service, session_path = saved_pairing_service(tmp_path, login_status)
    session_path.unlink()
    del service._pair_interactively  # the real pairing step, which stops at once when no user is present
    service._input_bridge = NoUserBridge()
    return service, session_path


def test_a_first_run_without_a_user_uses_valid_browser_cookies(
    tmp_path: Path, authentication_observations: list[object]
) -> None:
    # #481: a search or list job cannot approve a pairing, and the cookies it was given were never tried.
    service, session_path = no_user_first_run(tmp_path, FakeResponse({"isLoggedIn": True}))
    service.observe_authentication = authentication_observations.append

    service.authenticate(browser_cookies("browser-cookie"))

    assert service.session.cookies.get("CBS_COM") == "browser-cookie"
    assert not session_path.exists()
    assert [(item.state.value, item.method) for item in authentication_observations[-2:]] == [
        ("fallback", "pairing"),
        ("authenticated", "cookies"),
    ]


def test_a_first_run_without_a_user_or_valid_cookies_still_reports_no_user(tmp_path: Path) -> None:
    service, _ = no_user_first_run(tmp_path, FakeResponse({}, 401))

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service.authenticate(browser_cookies("expired-cookie"))


def test_configured_first_run_pairs_before_browser_cookie_fallback(tmp_path: Path) -> None:
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({"isLoggedIn": True}))
    session_path.unlink()
    pairings: list[str] = []

    def pair_once() -> SimpleNamespace:
        pairings.append("started")
        return SimpleNamespace(cookies=[cookie_state("paired-cookie")])

    service._pair_interactively = pair_once
    service.authenticate(browser_cookies("browser-cookie"))

    assert pairings == ["started"]
    assert service.session.cookies.get("CBS_COM") == "paired-cookie"
    assert PMTP._read_session_state(session_path) == {"cookies": [cookie_state("paired-cookie")]}


def test_rejected_first_pairing_falls_back_to_browser_cookies(tmp_path: Path) -> None:
    service, session_path = saved_pairing_service(
        tmp_path,
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
    )
    session_path.unlink()
    pairings: list[str] = []

    def pair_once() -> SimpleNamespace:
        pairings.append("started")
        return SimpleNamespace(cookies=[cookie_state("rejected-paired-cookie")])

    service._pair_interactively = pair_once
    service.authenticate(browser_cookies("browser-cookie"))

    assert pairings == ["started"]
    assert service.session.cookies.get("CBS_COM") == "browser-cookie"
    assert not session_path.exists()


def test_rejected_saved_pairing_falls_back_to_cookies_during_bootstrap(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service, session_path = saved_pairing_service(
        tmp_path,
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
    )
    service.observe_authentication = authentication_observations.append

    service.authenticate(browser_cookies("browser-cookie"))

    assert service.session.cookies.get("CBS_COM") == "browser-cookie"
    assert PMTP._read_session_state(session_path) == {"cookies": [cookie_state("paired-cookie")]}
    assert [url for url, _ in service.session.calls] == [
        "https://www.paramountplus.com/status",
        "https://www.paramountplus.com/status",
    ]
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"cookies": []},
        {"cookies": [{**cookie_state("not-provider-auth"), "name": "other"}]},
    ],
)
def test_incomplete_saved_state_uses_retained_cookies_without_provider_rejection(
    tmp_path: Path,
    state: dict[str, object],
    authentication_observations: list[object],
) -> None:
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({"isLoggedIn": True}))
    PMTP._write_session_state(session_path, state)
    service.observe_authentication = authentication_observations.append
    service._pair_interactively = lambda: pytest.fail("retained cookies must avoid creating a device")

    service.authenticate(browser_cookies("browser-cookie"))

    assert [item.state.value for item in authentication_observations] == ["ready", "fallback", "authenticated"]
    assert authentication_observations[1].failure.value == "application"
    assert service.session.cookies.get("CBS_COM") == "browser-cookie"


def test_rejected_saved_pairing_creates_at_most_one_device(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({}, status_code=401),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
    )
    pairings: list[str] = []

    def pair_once() -> SimpleNamespace:
        pairings.append("started")
        return SimpleNamespace(cookies=[cookie_state("new-paired-cookie")])

    service._pair_interactively = pair_once
    service.observe_authentication = authentication_observations.append
    service.authenticate(browser_cookies("expired-browser-cookie"))
    startup_observations = [item.state.value for item in authentication_observations]

    with pytest.raises(EnvironmentError, match="Failed to get irdeto session: 401"):
        service._get_irdeto_session("content-1")

    assert pairings == ["started"]
    assert startup_observations == [
        "ready",
        "session_present",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_rejected_paired_catalogue_request_falls_back_and_retries_once(tmp_path: Path) -> None:
    movie = {
        "success": True,
        "movie": {
            "title": "Example Film",
            "movieContent": {"contentId": "movie-1", "title": "Example Film"},
        },
    }
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse(movie),
    )
    cookies = browser_cookies("browser-cookie", include_unrelated=True)
    service.authenticate(cookies)
    cookies.set("CBS_COM", "changed-after-authenticate", domain=".paramountplus.com", path="/")

    titles = service._get_movie("movie-1")

    assert titles[0].id == "movie-1"
    assert service.session.cookie_snapshots[1]["CBS_COM"] == "paired-cookie"
    assert service.session.cookie_snapshots[2] == {"CBS_COM": "browser-cookie"}
    assert service.session.cookie_snapshots[3] == {"CBS_COM": "browser-cookie"}
    assert service.session.calls[1] == service.session.calls[3]
    assert service.client.cookies.get("other", domain="example.com") is None


def test_optional_menu_outage_keeps_cookie_fallback_available(tmp_path: Path) -> None:
    movie = {
        "success": True,
        "movie": {
            "title": "Example Film",
            "movieContent": {"contentId": "movie-1", "title": "Example Film"},
        },
    }
    service, session_path = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({}, status_code=503),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse(movie),
    )
    service.endpoints["menu"] = "https://www.paramountplus.com/menu/{show_id}"
    service._get_params = lambda extra=None: extra or {}
    service.authenticate(browser_cookies("browser-cookie"))

    assert service._fetch_menu("show-1") is None
    assert service.session.cookies.get("CBS_COM") == "paired-cookie"
    assert service.client.cookies.get("CBS_COM") == "paired-cookie"
    assert service._using_paired_session is True
    assert service._fallback_attempted is False

    titles = service._get_movie("movie-1")

    assert titles[0].id == "movie-1"
    assert len(service.session.calls) == 6
    assert service.session.calls[3] == service.session.calls[5]
    assert service.session.cookies.get("CBS_COM") == "browser-cookie"
    assert service._using_paired_session is False
    assert service._fallback_attempted is True
    assert PMTP._read_session_state(session_path) == {"cookies": [cookie_state("paired-cookie")]}


def test_rejected_paired_media_request_falls_back_and_retries_once(tmp_path: Path) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({"success": True, "ls_session": "media-session"}),
    )
    service.authenticate(browser_cookies("browser-cookie"))

    assert service._get_irdeto_session("content-1") == "media-session"
    assert service.session.calls[1] == service.session.calls[3]
    assert service.session.cookie_snapshots[1]["CBS_COM"] == "paired-cookie"
    assert service.session.cookie_snapshots[3]["CBS_COM"] == "browser-cookie"


def test_cookie_fallback_is_bounded_when_the_retried_request_is_rejected(tmp_path: Path) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
    )
    service.authenticate(browser_cookies("browser-cookie"))

    with pytest.raises(EnvironmentError, match="Failed to get irdeto session: 401"):
        service._get_irdeto_session("content-1")

    assert len(service.session.calls) == 4


def test_failed_cookie_fallback_does_not_report_authenticated(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=500),
        FakeResponse({"success": True, "ls_session": "media-session"}),
    )
    service.observe_authentication = authentication_observations.append
    service.authenticate(browser_cookies("browser-cookie"))
    authentication_observations.clear()

    with pytest.raises(EnvironmentError, match="Failed to get irdeto session: 500"):
        service._get_irdeto_session("content-1")

    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert service._get_irdeto_session("content-1") == "media-session"
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "cookies"


def test_cookie_fallback_transport_failure_completes_on_a_later_authenticated_operation(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    original_url = "https://www.paramountplus.com/media"
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        requests.ConnectionError("provider unavailable"),
        FakeResponse({"ok": True}),
        FakeResponse({"success": True}),
    )
    service.observe_authentication = authentication_observations.append
    service.authenticate(browser_cookies("browser-cookie"))
    authentication_observations.clear()

    with pytest.raises(requests.ConnectionError, match="provider unavailable"):
        service._authenticated_get(original_url, authenticated_operation=True)
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert service._authenticated_get("https://www.paramountplus.com/movies/unrelated").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert (
        service._authenticated_get(
            "https://www.paramountplus.com/shows/different",
            authenticated_operation=True,
        ).status_code
        == 200
    )
    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == "cookies"


def test_cookie_fallback_irdeto_application_failure_remains_pending(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({"success": False, "message": "temporarily unavailable"}),
        FakeResponse({"success": True}),
    )
    service.observe_authentication = authentication_observations.append
    service.authenticate(browser_cookies("browser-cookie"))
    authentication_observations.clear()

    with pytest.raises(EnvironmentError, match="irdeto session error: temporarily unavailable"):
        service._get_irdeto_session("content-1")

    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    assert (
        service._authenticated_get(
            "https://www.paramountplus.com/shows/different",
            authenticated_operation=True,
        ).status_code
        == 200
    )
    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == "cookies"


@pytest.mark.parametrize("status_code", [403, 409, 429, 500])
def test_unclassified_catalogue_failures_do_not_trigger_cookie_fallback(tmp_path: Path, status_code: int) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=status_code),
    )
    service.authenticate(browser_cookies("browser-cookie"))

    with pytest.raises(requests.HTTPError, match=f"HTTP {status_code}"):
        service._get_movie("movie-1")

    assert len(service.session.calls) == 2
    assert service.session.cookies.get("CBS_COM") == "paired-cookie"


def test_network_failure_does_not_trigger_cookie_fallback(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    service, _ = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        requests.ConnectionError("provider unavailable"),
    )
    service.observe_authentication = authentication_observations.append
    service.authenticate(browser_cookies("browser-cookie"))
    authentication_observations.clear()

    with pytest.raises(requests.ConnectionError, match="provider unavailable"):
        service._get_movie("movie-1")

    assert len(service.session.calls) == 2
    assert service.session.cookies.get("CBS_COM") == "paired-cookie"
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_rejected_cookie_fallback_restores_the_paired_session(tmp_path: Path) -> None:
    service, session_path = saved_pairing_service(
        tmp_path,
        FakeResponse({"isLoggedIn": True}),
        FakeResponse({}, status_code=401),
        FakeResponse({}, status_code=401),
    )
    service.authenticate(browser_cookies("expired-browser-cookie"))

    with pytest.raises(requests.HTTPError, match="HTTP 401"):
        service._get_movie("movie-1")

    assert service.session.cookies.get("CBS_COM") == "paired-cookie"
    assert service.client.cookies.get("CBS_COM") == "paired-cookie"
    assert PMTP._read_session_state(session_path) == {"cookies": [cookie_state("paired-cookie")]}


def test_start_requests_android_tv_pairing_code() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        )
    )

    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.code == "ABCDE"
    assert device_pairing.interval == 5
    assert device_pairing.expires_in == 1800
    url, kwargs = session.calls[0]
    assert url.endswith("/apps-api/v3.0/androidtv/ott/auth/code.json")
    assert kwargs["params"] == {
        "deviceId": "device-id",
        "partner": "androidtv",
        "deviceName": "SHIELD Android TV",
        "at": "signed-at-token",
    }


def test_poll_waits_until_paramount_approves_the_device() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": False, "message": "Pending"}),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() is None
    url, kwargs = session.calls[1]
    assert url.endswith("/apps-api/v3.0/androidtv/ott/devices/auth/status.json")
    assert kwargs["params"] == {
        "deviceId": "device-id",
        "partner": "androidtv",
        "deviceToken": "private-device-token",
        "activationCode": "ABCDE",
        "at": "signed-at-token",
    }


def test_poll_retries_a_transient_status_request_failure() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        requests.ConnectionError("temporary outage"),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() is None
    assert len(session.calls) == 2


def test_poll_surfaces_a_permanent_tls_failure() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        requests.exceptions.SSLError("certificate rejected at https://example.test/?at=private-marker"),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="request failed permanently") as exc_info:
        device_pairing.poll()
    assert "private-marker" not in str(exc_info.value)
    assert exc_info.value.__context__ is None


def test_poll_retries_a_truncated_status_response() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        requests.exceptions.ChunkedEncodingError("truncated response"),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() is None


def test_poll_returns_only_paramount_cookies_after_approval() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": True}),
    )
    session.cookies.set("CBS_COM", "paired-cookie", domain=".paramountplus.com", path="/")
    session.cookies.set("unrelated", "private", domain="example.com", path="/")
    device_pairing = pairing(session)
    device_pairing.start()

    paired = device_pairing.poll()

    assert paired is not None
    assert [cookie["name"] for cookie in paired.cookies] == ["CBS_COM"]
    assert paired.cookies[0]["domain"] == ".paramountplus.com"


def test_pairing_preserves_host_only_cookie_scope() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": True}),
    )
    cookie = requests.cookies.create_cookie(
        name="CBS_COM",
        value="paired-cookie",
        domain="www.intl.paramountplus.com",
        path="/",
    )
    cookie.domain_specified = False
    session.cookies.set_cookie(cookie)
    device_pairing = pairing(session)
    device_pairing.start()

    paired = device_pairing.poll()

    assert paired is not None
    assert paired.cookies[0]["domain_specified"] is False


def test_saved_session_restores_host_only_cookie_scope() -> None:
    service = object.__new__(PMTP)
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service._check_login_status = lambda: True

    assert service._install_cookie_state(
        [
            {
                "name": "CBS_COM",
                "value": "paired-cookie",
                "domain": "www.intl.paramountplus.com",
                "path": "/",
                "expires": None,
                "secure": True,
                "domain_specified": False,
            }
        ]
    )
    restored = next(iter(service.session.cookies))
    assert restored.domain_specified is False


def test_poll_rejects_approval_without_a_paramount_session_cookie() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": True}),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="session cookie"):
        device_pairing.poll()


def test_cookie_fallback_accepts_only_a_logged_in_paramount_session() -> None:
    service = object.__new__(PMTP)
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service._check_login_status = lambda: True
    source: CookieJar = requests.cookies.RequestsCookieJar()
    source.set_cookie(
        requests.cookies.create_cookie(
            name="CBS_COM",
            value="browser-cookie",
            domain=".paramountplus.com",
            path="/",
        )
    )

    assert service._install_cookie_fallback(source) is True
    assert service.session.cookies.get("CBS_COM") == "browser-cookie"


def test_cookie_fallback_rejects_a_logged_out_paramount_session() -> None:
    service = object.__new__(PMTP)
    service.session = FakeSession(FakeResponse({"isLoggedIn": False}))
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "browser-cookie", domain=".paramountplus.com", path="/")

    assert service._install_cookie_fallback(source) is False


def test_cookie_fallback_surfaces_a_login_status_outage() -> None:
    service = object.__new__(PMTP)
    service.session = FakeSession(FakeResponse({}, status_code=503))
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "browser-cookie", domain=".paramountplus.com", path="/")

    with pytest.raises(ValueError, match="HTTP 503"):
        service._install_cookie_fallback(source)


@pytest.mark.parametrize(
    "reply",
    [
        FakeResponse({}, status_code=401),
        FakeResponse({"isLoggedIn": False, "success": False, "errors": "User is not logged in please log in."}),
    ],
    ids=["401", "200-not-logged-in"],
)
def test_cookie_fallback_rejects_an_expired_session(reply: FakeResponse) -> None:
    service = object.__new__(PMTP)
    service.session = FakeSession(reply)
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "expired", domain=".paramountplus.com", path="/")

    assert service._install_cookie_fallback(source) is False


def test_region_block_on_login_status_keeps_the_saved_session(tmp_path: Path) -> None:
    # A real region block also answers the browser-cookie check with 403.
    service, session_path = saved_pairing_service(
        tmp_path, EmptyBodyResponse(status_code=403), EmptyBodyResponse(status_code=403)
    )
    before = session_path.read_bytes()

    with pytest.raises(ValueError, match="HTTP 403"):
        service.authenticate(browser_cookies("browser-cookie"))

    assert session_path.read_bytes() == before


def test_region_block_after_repairing_keeps_the_saved_session(tmp_path: Path) -> None:
    not_logged_in = FakeResponse({"isLoggedIn": False, "success": False})
    service, session_path = saved_pairing_service(
        tmp_path, not_logged_in, not_logged_in, EmptyBodyResponse(status_code=403)
    )
    service._pair_interactively = lambda: SimpleNamespace(cookies=[cookie_state("newly-paired-cookie")])
    before = session_path.read_bytes()

    with pytest.raises(ValueError, match="HTTP 403"):
        service.authenticate(browser_cookies("browser-cookie"))

    assert session_path.read_bytes() == before


def test_cookie_fallback_replaces_only_existing_paramount_cookies() -> None:
    service = object.__new__(PMTP)
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.client = SimpleNamespace(cookies=RnetCookieAdapter(None))
    service._check_login_status = lambda: True
    existing = requests.cookies.RequestsCookieJar()
    existing.set("CBS_COM", "stale", domain="www.paramountplus.com", path="/")
    existing.set("other", "keep", domain="example.com", path="/")
    service.client.cookies.update(existing)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "current", domain=".paramountplus.com", path="/")

    assert service._install_cookie_fallback(source) is True
    paramount = [cookie.value for cookie in service.client.cookies.jar if "paramountplus.com" in cookie.domain]
    assert paramount == ["current"]
    assert service.client.cookies.get("other", domain="example.com") == "keep"


def test_saved_session_round_trips_in_an_owner_only_file(tmp_path: Path) -> None:
    path = tmp_path / "pmtp-session.json"
    state = {
        "cookies": [
            {
                "name": "CBS_COM",
                "value": "paired-cookie",
                "domain": ".paramountplus.com",
                "path": "/",
                "expires": None,
                "secure": True,
                "domain_specified": True,
            }
        ]
    }

    PMTP._write_session_state(path, state)

    assert PMTP._read_session_state(path) == state
    assert path.stat().st_mode & 0o777 == 0o600


def test_saved_session_rejects_non_paramount_cookie_domains() -> None:
    service = object.__new__(PMTP)
    with pytest.raises(ValueError, match="saved cookie"):
        service._install_cookie_state(
            [
                {
                    "name": "CBS_COM",
                    "value": "private",
                    "domain": "paramountplus.com.example.test",
                    "path": "/",
                    "expires": None,
                    "secure": True,
                    "domain_specified": True,
                }
            ]
        )


def test_saved_session_rejects_group_readable_files(tmp_path: Path) -> None:
    path = tmp_path / "pmtp-session.json"
    path.write_text('{"cookies": []}\n')
    path.chmod(0o640)

    with pytest.raises(ValueError, match="0600"):
        PMTP._read_session_state(path)


def test_saved_session_rejects_a_file_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "pmtp-session.json"
    path.write_text('{"cookies": []}\n')
    path.chmod(0o600)
    monkeypatch.setattr("session_files.os.geteuid", lambda: path.stat().st_uid + 1)

    with pytest.raises(ValueError, match="private 0600 file"):
        PMTP._read_session_state(path)


def test_session_file_must_be_outside_the_service_repository() -> None:
    service = object.__new__(PMTP)
    service.config = {"session_file": str(Path(__file__).parents[2] / "private-session.json")}

    with pytest.raises(ValueError, match="outside the service repository"):
        service._session_path()


def test_login_status_outage_after_approval_keeps_the_approval(tmp_path: Path) -> None:
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({}, status_code=503))
    session_path.unlink()
    service._pair_interactively = lambda: SimpleNamespace(cookies=[cookie_state("paired-cookie")])

    with pytest.raises(ValueError, match="HTTP 503"):
        service.authenticate(browser_cookies("browser-cookie"))

    assert PMTP._read_session_state(session_path) == {"cookies": [cookie_state("paired-cookie")]}


def test_malformed_paired_cookies_are_never_saved(tmp_path: Path) -> None:
    service, session_path = saved_pairing_service(tmp_path)
    session_path.unlink()
    service._pair_interactively = lambda: SimpleNamespace(cookies=[{"name": "CBS_COM"}])

    with pytest.raises(ValueError, match="saved cookie is invalid"):
        service.authenticate(browser_cookies("browser-cookie"))

    assert not session_path.exists()


def login_status_service(payload: object) -> PMTP:
    service = object.__new__(PMTP)
    service.session = FakeSession(FakeResponse(payload))
    service.client = FakeSession(FakeResponse(payload))
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    return service


# Shapes from the 2026-11-18 live capture; values are synthetic.
@pytest.mark.parametrize(
    "payload",
    [
        {"isLoggedIn": False, "success": False, "errors": "User is not logged in please log in."},
        {"isLoggedIn": False, "success": True},
        {"success": True},
    ],
    ids=["captured-logged-out", "success-without-login", "no-login-flag"],
)
def test_login_status_requires_isloggedin(payload: dict[str, object]) -> None:
    assert login_status_service(payload)._check_login_status() is False


def test_login_status_accepts_a_captured_valid_session() -> None:
    service = login_status_service({"isLoggedIn": True, "success": True, "cbsPackageInfo": [{"planType": "ads"}]})

    assert service._check_login_status() is True


def test_login_status_check_goes_through_the_retrying_session() -> None:
    service = login_status_service({"isLoggedIn": True})

    service._check_login_status()

    assert len(service.session.calls) == 1
    assert service.client.calls == []


def exhausted_retries(status_code: int) -> requests.exceptions.RetryError:
    """What the core retry adapter raises after a persistent 429 or 5xx; the URL carries the `at` token."""
    return requests.exceptions.RetryError(
        "HTTPSConnectionPool(host='www.paramountplus.com', port=443): Max retries exceeded with url: "
        f"/status?at=SECRETTOKEN (Caused by ResponseError('too many {status_code} error responses'))"
    )


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_login_status_keeps_the_status_after_retries_are_exhausted(
    status_code: int, assert_retryable_outage: Callable[..., None]
) -> None:
    service = object.__new__(PMTP)
    service.session = FakeSession(exhausted_retries(status_code))
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra

    with pytest.raises(ValueError, match=f"HTTP {status_code}") as raised:
        service._check_login_status()

    assert "SECRETTOKEN" not in str(raised.value)
    assert_retryable_outage(raised.value)


def test_login_status_server_error_reply_is_a_retryable_outage(assert_retryable_outage: Callable[..., None]) -> None:
    service = object.__new__(PMTP)
    service.session = FakeSession(FakeResponse({}, 520))
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra

    with pytest.raises(ValueError, match="HTTP 520") as raised:
        service._check_login_status()

    assert_retryable_outage(raised.value)


def test_login_status_transport_failure_still_reports_a_failed_request(
    assert_retryable_outage: Callable[..., None],
) -> None:
    service = object.__new__(PMTP)
    service.session = FakeSession(requests.ConnectionError("no route"))
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra

    with pytest.raises(ValueError, match="ConnectionError") as raised:
        service._check_login_status()

    assert_retryable_outage(raised.value)


def test_a_failed_session_store_warns_and_the_pairing_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the paired cookies are already installed; a disk error must not kill the run.
    service, session_path = saved_pairing_service(tmp_path, FakeResponse({"isLoggedIn": True}))
    session_path.unlink()
    service._pair_interactively = lambda: SimpleNamespace(cookies=[cookie_state("paired-cookie")])
    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="PMTP")

    service.authenticate(browser_cookies("browser-cookie"))

    assert service.client.cookies.get("CBS_COM") == "paired-cookie"
    warnings = [record.getMessage() for record in caplog.records if record.name == "PMTP"]
    assert warnings == [
        "PMTP session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert not session_path.exists()
