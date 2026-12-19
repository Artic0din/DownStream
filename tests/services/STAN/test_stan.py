from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import tempfile
import threading
import time
import weakref
from collections.abc import Callable
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import requests
import pytest
from downstream.services._common import session_files
from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError
from downstream.services._common.retry_log_filter import FILTER_NAME
from downstream.services._common.session_files import SessionStore, UnsafeSessionFileError
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from lxml.etree import Element, SubElement
from pywidevine.pssh import PSSH
from downstream.downloader.core.cdm.detect import cdm_type_stub
from downstream.downloader.core.service import FiltersRejected, Service, TrackRequest
from downstream.downloader.core.services import load_service
from downstream.downloader.core.titles import Movie, Movies, Series
from downstream.downloader.core.drm import Widevine
from downstream.downloader.core.tracks import Audio, Subtitle, Tracks, Video

import downstream.services.STAN as stan_module
import downstream.services.STAN.auth as auth_module
from downstream.services.STAN import STAN
from downstream.services.STAN.auth import SessionSnapshot, _jwt_expiry
from downstream.services.STAN.pairing import DevicePairing, JsonObject, SessionDeniedError, renew_paired_token
from downstream.services.STAN.session import REQUEST_TIMEOUT_SECONDS, RenewalDeferred


class StubResponse:
    def __init__(
        self,
        payload: object,
        *,
        status_code: int = 200,
        content: bytes | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.content = content if content is not None else json.dumps(payload).encode()
        self.headers = {"Content-Type": content_type}
        if headers:
            self.headers.update(headers)

    def json(self) -> object:
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


class NonJsonStubResponse(StubResponse):
    def json(self) -> object:
        raise json.JSONDecodeError("not JSON", "", 0)


class StubSession:
    def __init__(self, responses: list[StubResponse]) -> None:
        self.responses = iter(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.trust_env = True
        self.cookies = requests.cookies.RequestsCookieJar()

    def request(self, method: str, url: str, **kwargs: Any) -> StubResponse:
        self.calls.append((method, url, kwargs))
        return next(self.responses)

    def post(self, url: str, **kwargs: Any) -> StubResponse:
        return self.request("POST", url, **kwargs)


def encoded_session(expiry: int) -> str:
    def encode(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode({'exp': expiry})}.signature"


DEVICE_ID = "synthetic-device-id"
PROFILE_ID = "synthetic-profile-id"
USER_ID = "synthetic-user-id"


def stan_cookie(name: str, value: str) -> Cookie:
    return Cookie(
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


def cookie_jar(session_value: str) -> CookieJar:
    jar = CookieJar()
    jar.set_cookie(stan_cookie("streamco_token", session_value))
    jar.set_cookie(stan_cookie("streamco_device_id", DEVICE_ID))
    jar.set_cookie(stan_cookie("streamco_profileid", PROFILE_ID))
    return jar


def profiles_response() -> list[dict[str, object]]:
    return [{"id": PROFILE_ID, "userId": USER_ID, "isPrimary": True}]


def service(title: str, responses: list[StubResponse]) -> STAN:
    instance = object.__new__(STAN)
    instance.title = title
    instance.config = {"endpoints": {"config": "https://api.stan.com.au/config/web/app.json"}}
    instance.session = StubSession(responses)
    instance.track_request = TrackRequest()
    instance._endpoints = {
        "cat": {"v12": "https://api.stan.com.au/programs/v1/legacy"},
        "search": {"v12": "https://api.stan.com.au/search/v12"},
        "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"},
        "accounts": {"v1": "https://api.stan.com.au/accounts/v1"},
    }
    instance._stream_leases = []
    instance._stream_cleanups = []
    instance._auth = instance._build_auth(
        SessionSnapshot(
            session_value="synthetic-cookie-token",
            cookie_token="synthetic-cookie-token",
            user_id=USER_ID,
            profile_id=PROFILE_ID,
            playback_token="synthetic-playback-token",
            playback_token_expiry=time.time() + 3600,
        )
    )
    instance.drm_system = "widevine"
    return instance


def test_service_discovery_loads_tag_named_class() -> None:
    discovered = load_service(Path(__file__).resolve().parents[3] / "downstream" / "services" / "STAN" / "__init__.py")

    assert discovered.__name__ == "STAN"
    assert discovered.cli.name == "STAN"
    assert discovered.AUTH_METHODS == ("pairing", "cookies")
    assert discovered.GEOFENCE == ("AU",)


def login_endpoints() -> dict[str, object]:
    return {
        "cat": {"v12": "https://api.stan.com.au/programs/v1/legacy"},
        "login": {"v1": "https://api.stan.com.au/login/v1"},
        "accounts": {"v1": "https://api.stan.com.au/accounts/v1"},
    }


def test_authentication_accepts_current_cookie_and_loads_live_endpoints() -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    playback_value = encoded_session(int(time.time()) + 3600)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": playback_value}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)

    instance.authenticate(cookie_jar(cookie_value), None)

    # The cookie is exchanged while fresh, so a cookie expiring during browsing
    # cannot strand playback later.
    assert instance._auth.snapshot.playback_token == playback_value
    assert instance._auth.snapshot.session_value == playback_value
    # Config fetch + profile lookup + eager exchange, and the web session
    # cookies ride on the HTTP session like a browser.
    assert len(instance.session.calls) == 3
    assert any(cookie.name == "streamco_token" for cookie in instance.session.cookies)
    method, url, kwargs = instance.session.calls[2]
    assert method == "POST"
    assert url == "https://api.stan.com.au/login/v1/sessions/web/app"
    # The exchange mirrors the web client's device-bound mint: a bare
    # jwToken mints a token the concurrency service cannot resolve.
    assert kwargs["data"]["jwToken"] == cookie_value
    assert kwargs["data"]["userId"] == USER_ID
    assert kwargs["data"]["profileId"] == PROFILE_ID
    assert kwargs["data"]["clientId"] == DEVICE_ID
    assert kwargs["data"]["source"] == "play"
    assert kwargs["data"]["appName"] == "Stan-Web"
    assert kwargs["data"]["type"] == "web"
    assert instance._endpoints["cat"]["v12"].endswith("/programs/v1/legacy")
    assert instance.session.headers["Origin"] == "https://app.stan.com.au"


def test_authentication_defers_the_exchange_when_the_login_service_is_down() -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    program = {"id": "51543", "title": "Yellowstone", "programType": "movie", "audioTracks": []}
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAVAILABLE"}]}, status_code=500),
            StubResponse(program),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)

    # A login-service outage must not block catalogue operations.
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._auth.snapshot.playback_token == ""
    titles = instance.get_titles()
    assert isinstance(titles, Movies)
    assert instance.session.calls[-1][1].endswith("/programs/51543.json")


def test_authentication_rejects_expired_cookie() -> None:
    instance = service("51543", [])

    with pytest.raises(ValueError, match="expired"):
        instance.authenticate(cookie_jar(encoded_session(int(time.time()) - 1)), None)


def test_playback_session_is_cached_until_expiry() -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    playback_value = encoded_session(int(time.time()) + 3600)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": playback_value, "userId": "user-id"}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)
    instance.authenticate(cookie_jar(cookie_value), None)

    token = instance._playback_session()

    assert token == playback_value
    # Cached while valid: further requests perform no further exchange.
    assert instance._playback_session() == playback_value
    assert len(instance.session.calls) == 3


def test_playback_session_is_re_exchanged_when_the_cached_token_expires() -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    first_value = encoded_session(int(time.time()) + 3600)
    second_value = encoded_session(int(time.time()) + 3600)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": first_value}),
            StubResponse({"jwToken": second_value}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._playback_session() == first_value
    # The first token is inside the refresh margin almost immediately.
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    assert instance._playback_session() == second_value
    assert len(instance.session.calls) == 4
    assert instance.session.calls[3][2]["data"]["jwToken"] == cookie_value


def test_playback_profile_prefers_the_exported_profile_cookie() -> None:
    instance = service(
        "51543",
        [
            StubResponse(
                [
                    {"id": "primary-profile", "userId": "primary-user", "isPrimary": True},
                    {"id": "secondary-profile", "userId": "secondary-user", "isPrimary": False},
                ]
            )
        ],
    )
    # A new export may carry the account's non-primary profile selection.
    instance._auth.replace_snapshot(cookie_profile_id="secondary-profile")
    instance._auth.replace_snapshot(user_id="")
    instance._auth.replace_snapshot(profile_id="")

    assert instance._auth.playback_profile() == ("secondary-user", "secondary-profile")


def test_playback_profile_discards_a_lookup_that_crosses_reauthentication() -> None:
    instance = service("51543", [StubResponse(profiles_response())])
    instance._auth.replace_snapshot(cookie_token="first-cookie-token")
    instance._auth.replace_snapshot(user_id="")
    instance._auth.replace_snapshot(profile_id="")
    original_request = instance.session.request

    def request_then_reauthenticate(method: str, url: str, **kwargs: Any) -> StubResponse:
        response = original_request(method, url, **kwargs)
        # The account changes while the profile lookup is in flight.
        with instance._auth.lock:
            instance._auth.replace_snapshot(cookie_token="different-cookie-token")
            instance._auth.replace_snapshot(user_id="fresh-user-id")
            instance._auth.replace_snapshot(profile_id="fresh-profile-id")
        return response

    instance.session.request = request_then_reauthenticate

    with pytest.raises(ValueError, match="session changed"):
        instance._auth.playback_profile()

    # The previous account's identifiers must not be cached for the new one.
    assert instance._auth.snapshot.user_id == "fresh-user-id"
    assert instance._auth.snapshot.profile_id == "fresh-profile-id"


def test_reauthentication_without_a_device_cookie_keeps_the_fallback_id_for_leases() -> None:
    future = int(time.time()) + 3600
    same_cookie = encoded_session(future)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(future)}),
        ],
    )
    instance._auth.replace_snapshot(cookie_token=same_cookie)
    # A cookie export without the device cookie left a pinned fallback id.
    instance._auth.replace_snapshot(cookie_device_id="")
    instance._auth.replace_snapshot(cookie_profile_id=PROFILE_ID)
    instance._auth.replace_snapshot(device_id="pinned-fallback-id")
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    jar = CookieJar()
    jar.set_cookie(stan_cookie("streamco_token", same_cookie))
    jar.set_cookie(stan_cookie("streamco_profileid", PROFILE_ID))
    instance.authenticate(jar, None)

    # The re-export keeps the session and its identity, so retained leases
    # survive and the exchanges refreshing their tokens mint for the same
    # fallback id their locks were granted under.
    assert closed == []
    assert len(instance._stream_leases) == 1
    assert instance._auth.playback_device_id() == "pinned-fallback-id"


def test_playback_session_denial_surfaces_at_playback_not_at_login() -> None:
    denied = StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            denied,
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
        ],
    )

    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)
    with pytest.raises(ValueError, match="cookies"):
        instance._playback_session()


def test_playback_session_requires_the_exchanged_token_field() -> None:
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"userId": "user-id"}),
            StubResponse({"userId": "user-id"}),
        ],
    )

    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)
    with pytest.raises(ValueError, match="session"):
        instance._playback_session()


def test_authentication_discards_the_previous_accounts_playback_token() -> None:
    first_cookie = encoded_session(int(time.time()) + 3600)
    second_cookie = encoded_session(int(time.time()) + 3600)
    first_value = encoded_session(int(time.time()) + 3600)
    second_value = encoded_session(int(time.time()) + 3600)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": first_value}),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": second_value}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)

    instance.authenticate(cookie_jar(first_cookie), None)
    assert instance._auth.snapshot.playback_token == first_value

    instance.authenticate(cookie_jar(second_cookie), None)

    # The new cookie must be exchanged for its own playback token; the previous
    # account's cached token (still valid) must not be served for it.
    assert instance._auth.snapshot.playback_token == second_value
    exchanges = [call for call in instance.session.calls if call[1].endswith("/sessions/web/app")]
    assert [call[2]["data"]["jwToken"] for call in exchanges] == [first_cookie, second_cookie]


def test_authentication_closes_stream_leases_from_the_previous_session() -> None:
    future = int(time.time()) + 3600
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(future)}),
        ],
    )
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    instance.authenticate(cookie_jar(encoded_session(future)), None)

    # Locks allocated under the old session cannot be maintained with the new
    # session's playback tokens, so re-authentication releases them first.
    assert closed == ["closed"]
    assert instance._stream_leases == []


def test_authentication_with_the_same_cookie_keeps_stream_leases() -> None:
    future = int(time.time()) + 3600
    same_cookie = encoded_session(future)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(future)}),
        ],
    )
    instance._auth.replace_snapshot(cookie_token=same_cookie)
    instance._auth.replace_snapshot(cookie_device_id=DEVICE_ID)
    instance._auth.replace_snapshot(cookie_profile_id=PROFILE_ID)
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    instance.authenticate(cookie_jar(same_cookie), None)

    # Re-authenticating the current session and its playback identity must
    # not interrupt its streams.
    assert closed == []
    assert len(instance._stream_leases) == 1


def test_authentication_releases_leases_when_the_playback_identity_changes() -> None:
    future = int(time.time()) + 3600
    same_cookie = encoded_session(future)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(future)}),
        ],
    )
    instance._auth.replace_snapshot(cookie_token=same_cookie)
    # A re-export kept the session cookie but carried a different device.
    instance._auth.replace_snapshot(cookie_device_id="previous-device-id")
    instance._auth.replace_snapshot(cookie_profile_id=PROFILE_ID)
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    instance.authenticate(cookie_jar(same_cookie), None)

    # Retained leases heartbeat under the old identity; a changed device or
    # profile severs them exactly like a changed session.
    assert closed == ["closed"]
    assert instance._stream_leases == []


def test_failed_reauthentication_leaves_the_installed_session_untouched() -> None:
    future = int(time.time()) + 3600
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(future)}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)

    instance.authenticate(cookie_jar(encoded_session(future)), None)
    installed = {cookie.value for cookie in instance.session.cookies if cookie.name == "streamco_token"}

    with pytest.raises(ValueError, match="expired"):
        instance.authenticate(cookie_jar(encoded_session(int(time.time()) - 1)), None)

    # The rejected cookie is validated before installation, so the HTTP
    # session keeps the cookie jar the previous token was minted against.
    assert {cookie.value for cookie in instance.session.cookies if cookie.name == "streamco_token"} == installed
    assert instance._auth.snapshot.cookie_token == encoded_session(future)


def test_playback_session_discards_an_exchange_that_crosses_reauthentication() -> None:
    instance = service(
        "51543",
        [StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)})],
    )
    instance._endpoints["login"] = {"v1": "https://api.stan.com.au/login/v1"}
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)
    original_post = instance.session.post

    def post_then_reauthenticate(url: str, **kwargs: Any) -> StubResponse:
        response = original_post(url, **kwargs)
        # The account changes while the exchange is in flight.
        with instance._auth.lock:
            instance._auth.replace_snapshot(cookie_token="different-cookie-token")
            instance._auth.replace_snapshot(playback_token="fresh-account-token")
            instance._auth.replace_snapshot(playback_token_expiry=time.time() + 3600)
        return response

    instance.session.post = post_then_reauthenticate

    with pytest.raises(ValueError, match="session changed"):
        instance._playback_session()

    # The stale exchange result must not overwrite the new session's token.
    assert instance._auth.snapshot.playback_token == "fresh-account-token"


def test_playback_session_applies_the_fallback_ttl_only_when_exp_is_missing() -> None:
    no_exp = f"{base64.urlsafe_b64encode(json.dumps({'alg': 'none'}).encode()).decode().rstrip('=')}"
    no_exp = f"{no_exp}.{base64.urlsafe_b64encode(json.dumps({'sub': '1'}).encode()).decode().rstrip('=')}.sig"
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": no_exp}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    # No exp claim: the conservative 30-minute fallback applies.
    assert instance._auth.snapshot.playback_token == no_exp
    assert 0 < instance._auth.snapshot.playback_token_expiry - time.time() <= 30 * 60


def test_playback_session_treats_a_zero_expiry_as_expired() -> None:
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(0)}),
            StubResponse({"jwToken": encoded_session(0)}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    # The dead token is not cached: playback cannot reuse it for 30 minutes.
    assert instance._auth.snapshot.playback_token == ""
    # ...and the rejection surfaces when playback retries the exchange.
    with pytest.raises(ValueError, match="expired"):
        instance._playback_session()


def test_playback_session_rejects_a_near_expiry_exchanged_token() -> None:
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 10)}),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 10)}),
        ],
    )
    instance._auth.replace_snapshot(playback_token="")
    instance._auth.replace_snapshot(playback_token_expiry=0.0)

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._auth.snapshot.playback_token == ""
    with pytest.raises(ValueError, match="expired"):
        instance._playback_session()


def test_jwt_expiry_tolerates_malformed_payloads() -> None:
    def token_with(payload: bytes) -> str:
        segment = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        return f"header.{segment}.signature"

    # Non-UTF-8 payloads and out-of-range or non-finite exp values fall back
    # instead of aborting playback.
    assert _jwt_expiry(token_with(b"\xff\xfe\xfd")) is None
    assert _jwt_expiry(token_with(json.dumps({"exp": 10**400}).encode())) is None
    assert _jwt_expiry(token_with(b'{"exp": NaN}')) is None
    assert _jwt_expiry(token_with(b'{"exp": Infinity}')) is None
    assert _jwt_expiry(token_with(json.dumps({"exp": "soon"}).encode())) is None
    assert _jwt_expiry(token_with(json.dumps({"exp": 123}).encode())) == 123.0


def test_episode_input_resolves_parent_series_catalogue() -> None:
    episode = {
        "id": "2373668",
        "title": "Daybreak",
        "programType": "episode",
        "seriesId": "51543",
        "seriesTitle": "Yellowstone",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 1,
    }
    series = {
        "id": "51543",
        "title": "Yellowstone",
        "programType": "series",
        "seasons": [{"seasonNumber": 1, "url": "https://api.stan.com.au/programs/v1/legacy/seasons/1"}],
    }
    instance = service(
        "2373668",
        [
            StubResponse(episode),
            StubResponse(series),
            StubResponse(
                {
                    "entries": [
                        {**episode, "audioTracks": []},
                        {
                            **episode,
                            "id": "2373669",
                            "title": "Kill the Messenger",
                            "tvSeasonEpisodeNumber": 2,
                            "audioTracks": [],
                        },
                    ]
                }
            ),
        ],
    )

    titles = instance.get_titles()

    assert isinstance(titles, Series)
    assert [title.id for title in titles] == [2373668, 2373669]
    assert instance.session.calls[1][1].endswith("/programs/51543.json")
    assert instance.session.calls[1][2]["timeout"] == REQUEST_TIMEOUT_SECONDS


def test_episode_input_rejects_missing_parent_series_id() -> None:
    instance = service(
        "2373668",
        [StubResponse({"id": "2373668", "title": "Daybreak", "programType": "episode"})],
    )

    with pytest.raises(ValueError, match="episode series ID"):
        instance.get_titles()


def test_movie_input_remains_a_direct_catalogue() -> None:
    instance = service(
        "7777",
        [
            StubResponse(
                {
                    "id": "7777",
                    "title": "Example",
                    "programType": "movie",
                    "releaseYear": 2025,
                    "audioTracks": [],
                }
            )
        ],
    )

    titles = instance.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].id == 7777


def test_series_catalogue_skips_bonus_season_and_maps_episodes() -> None:
    root = {
        "id": "51543",
        "title": "Yellowstone",
        "programType": "series",
        "seasons": [
            {"seasonNumber": 1, "url": "https://api.stan.com.au/programs/v1/legacy/seasons/1"},
            {"seasonNumber": 99, "bonusFeature": True, "url": "https://api.stan.com.au/programs/v1/legacy/bonus"},
        ],
    }
    episode = {
        "id": "2373668",
        "title": "Daybreak",
        "programType": "episode",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 1,
        "releaseYear": 0,
        "description": "Episode description",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    second_episode = {**episode, "id": "2373669", "title": "Kill the Messenger", "tvSeasonEpisodeNumber": 2}
    instance = service(
        "https://app.stan.com.au/programs/51543",
        [
            StubResponse(root),
            StubResponse(
                {
                    "entries": [episode],
                    "next": "https://api.stan.com.au/programs/v1/legacy/seasons/1?page=2",
                }
            ),
            StubResponse({"entries": [second_episode]}),
        ],
    )

    titles = instance.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 2
    assert titles[0].id == 2373668
    assert titles[0].title == "Yellowstone"
    assert titles[0].season == 1
    assert titles[0].number == 1
    assert titles[0].year is None
    assert titles[1].number == 2
    assert len(instance.session.calls) == 3


def test_catalogue_rejects_provider_supplied_off_host_pagination() -> None:
    root = {
        "id": "51543",
        "title": "Yellowstone",
        "programType": "series",
        "seasons": [{"seasonNumber": 1, "url": "https://example.test/private"}],
    }
    instance = service("51543", [StubResponse(root)])

    with pytest.raises(ValueError, match="provider URL"):
        instance.get_titles()

    assert len(instance.session.calls) == 1


def test_tracks_honour_avc_and_attach_playback(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {
            "videoUrl": "https://stream.stan.video/example/manifest.mpd",
            "format": "dash",
            "drm": {"licenseServerUrl": "https://license.example.test", "customData": "synthetic"},
        },
    }
    instance = service("7777", [StubResponse(program), StubResponse(playback)])
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("7777", STAN, "Example", data={})
    lease_args: list[tuple[object, ...]] = []
    lease_kwargs: list[dict[str, object]] = []

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            lease_args.append(args)
            lease_kwargs.append(kwargs)

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())

    instance.get_tracks(title)

    stream_call = instance.session.calls[1]
    assert stream_call[0] == "POST"
    assert stream_call[2]["params"]["videoCodec"] == "h264"
    # The stream and its lease must use the exchanged playback token, never the
    # cookie/catalogue token (the fields hold distinct values on purpose).
    assert stream_call[2]["params"]["jwToken"] == "synthetic-playback-token"
    assert title.data["playback"]["format"] == "dash"
    (lease_call,) = lease_args
    (lease_kw,) = lease_kwargs
    token_provider = lease_call[1]
    # The provider reaches the session lazily through a weak reference, and
    # the lease seeds with the very token that allocated the stream.
    assert token_provider() == "synthetic-playback-token"
    assert lease_kw["initial_token"] == "synthetic-playback-token"


def test_tracks_fetch_each_requested_codec_and_keep_variant_drm(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    avc_media = {
        "videoUrl": "https://stream.stan.video/example/avc.mpd",
        "format": "dash",
        "drm": {"licenseServerUrl": "https://license.example.test/avc", "customData": "avc"},
    }
    hevc_media = {
        "videoUrl": "https://stream.stan.video/example/hevc.mpd",
        "format": "dash",
        "drm": {"licenseServerUrl": "https://license.example.test/hevc", "customData": "hevc"},
    }
    instance = service(
        "7777",
        [
            StubResponse(program),
            StubResponse(
                {
                    "concurrency": {"lockID": "avc", "lockSequenceToken": 1, "updateInterval": 30},
                    "media": avc_media,
                }
            ),
            StubResponse(
                {
                    "concurrency": {"lockID": "hevc", "lockSequenceToken": 1, "updateInterval": 30},
                    "media": hevc_media,
                }
            ),
        ],
    )
    instance.track_request.codecs = [Video.Codec.AVC, Video.Codec.HEVC]
    title = Movie("7777", STAN, "Example", data={})
    leases: list[object] = []

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            leases.append(args)

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def __init__(self, url: str) -> None:
            self.url = url

        def to_tracks(self, language: object) -> Tracks:
            codec = Video.Codec.AVC if "avc" in self.url else Video.Codec.HEVC
            return Tracks(Video(url=self.url, language="en", codec=codec))

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda url, **kwargs: DummyManifest(url))

    tracks = instance.get_tracks(title)

    stream_calls = [call for call in instance.session.calls if call[1].endswith("/streams")]
    assert [call[2]["params"]["videoCodec"] for call in stream_calls] == ["h264", "h265"]
    assert {track.codec for track in tracks.videos} == {Video.Codec.AVC, Video.Codec.HEVC}
    assert [track.data["stan_playback"]["drm"]["customData"] for track in tracks.videos] == ["avc", "hevc"]
    assert len(leases) == 2


def test_json_license_is_decoded_and_uses_provider_header() -> None:
    signed_message = b"synthetic-signed-message"
    response = StubResponse({"license": base64.b64encode(signed_message).decode()})
    instance = service("7777", [response])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={
            "playback": {
                "drm": {
                    "licenseServerUrl": "https://lic.drmtoday.com/widevine",
                    "customData": "synthetic-custom-data",
                }
            }
        },
    )

    track = Video(url="https://stream.example.test/video", language="en")
    result = instance.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert result == signed_message
    assert instance.session.calls[0][2]["headers"] == {"dt-custom-data": "synthetic-custom-data"}


def test_license_uses_the_selected_track_variant() -> None:
    response = StubResponse({"license": base64.b64encode(b"signed-message").decode()})
    instance = service("7777", [response])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={"playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com/hevc", "customData": "hevc"}}},
    )
    track = Video(
        url="https://stream.example.test/avc",
        language="en",
        data={"stan_playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com/avc", "customData": "avc"}}},
    )

    instance.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert instance.session.calls[0][1] == "https://lic.drmtoday.com/avc"
    assert instance.session.calls[0][2]["headers"] == {"dt-custom-data": "avc"}


def test_nested_widevine_metadata_is_unwrapped() -> None:
    key_id = UUID("12345678-1234-5678-1234-567812345678")
    inner = PSSH.new(PSSH.SystemId.Widevine, key_ids=[key_id])
    outer = PSSH.new(PSSH.SystemId.Widevine, init_data=inner.dump())
    manifest = Element("MPD")
    protection = SubElement(manifest, "ContentProtection")
    pssh = SubElement(protection, "{urn:mpeg:cenc:2013}pssh")
    pssh.text = outer.dumps()

    STAN._unwrap_nested_widevine_pssh(manifest)

    assert PSSH(pssh.text).key_ids == [key_id]


def paired_service(tmp_path: Path, responses: list[StubResponse]) -> STAN:
    instance = service("6306086", responses)
    instance.config = {
        "endpoints": {"config": "https://api.stan.com.au/config/web/app.json"},
        "session_file": str(tmp_path / "stan-session.json"),
    }
    return instance


def write_paired_state(path: Path, token: str) -> None:
    path.write_text(
        json.dumps(
            {
                "jwToken": token,
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)


def test_paired_session_restores_without_cookies(tmp_path: Path) -> None:
    token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])

    instance.authenticate(None, None)

    # The stored TV session is adopted directly: no cookie validation, no
    # exchange, and no pairing round trip.
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == token
    assert instance._playback_session() == token
    assert instance._auth.playback_device_id() == "paired-client"
    assert instance._auth.snapshot.paired_profile_id == "paired-profile"
    assert len(instance.session.calls) == 1  # only the endpoint configuration


def test_paired_session_state_file_rejects_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    write_paired_state(target, encoded_session(int(time.time()) + 3600))
    session_file = tmp_path / "stan-session.json"
    session_file.symlink_to(target)
    instance = paired_service(tmp_path, [])

    with pytest.raises(UnsafeSessionFileError):
        instance._auth.read_session_state()


def test_expired_paired_session_renews_through_the_login_service(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    expired = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
            StubResponse(login_endpoints()),
        ],
    )
    instance.observe_authentication = authentication_observations.append

    instance.authenticate(None, None)

    # The expired token is renewed before adoption, and the renewed token is
    # persisted for the next run.
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == renewed
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == renewed
    renew_call = instance.session.calls[1]
    assert renew_call[1].endswith("/sessions/app")
    assert renew_call[2]["data"]["jwToken"] == expired
    assert renew_call[2]["data"]["profileId"] == "paired-profile"
    assert renew_call[2]["data"]["appName"] == "Stan-AndroidTV"
    assert authentication_observations[0].available_methods == instance.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "renewing",
        "authenticated",
    ]


def recording_session_lock(events: list[str], on_acquire: Callable[[], None] = lambda: None) -> Any:
    @contextlib.contextmanager
    def lock(*_args: Any, **_kwargs: Any) -> Any:
        on_acquire()
        events.append("lock acquired")
        try:
            yield
        finally:
            events.append("lock released")

    return lock


def test_renewal_fetches_the_endpoint_configuration_before_taking_the_session_lock(
    tmp_path: Path, monkeypatch: Any
) -> None:
    expired = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 3600)
    write_paired_state(tmp_path / "stan-session.json", expired)
    instance = paired_service(
        tmp_path,
        [StubResponse(login_endpoints()), StubResponse({"jwToken": renewed})],
    )
    events: list[str] = []
    monkeypatch.setattr(session_files, "_exclusive_session_lock", recording_session_lock(events))
    request = instance.session.request
    instance.session.request = lambda method, url, **kwargs: (
        events.append(f"request {url}"),
        request(method, url, **kwargs),
    )[1]

    instance.authenticate(None, None)

    assert events == [
        "lock acquired",
        "lock released",
        "request https://api.stan.com.au/config/web/app.json",
        "lock acquired",
        f"request {instance._endpoint('login', 'v1')}/sessions/app",
        "lock acquired",
        "lock released",
        "lock released",
    ]
    assert instance._auth.snapshot.playback_token == renewed


def test_a_healthy_stored_session_fetches_the_endpoint_configuration_before_taking_the_session_lock(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # #479: the usual start kept the lock across the configuration request, which can take a minute with retries.
    healthy = encoded_session(int(time.time()) + 3600)
    write_paired_state(tmp_path / "stan-session.json", healthy)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    events: list[str] = []
    monkeypatch.setattr(session_files, "_exclusive_session_lock", recording_session_lock(events))
    request = instance.session.request
    instance.session.request = lambda method, url, **kwargs: (
        events.append(f"request {url}"),
        request(method, url, **kwargs),
    )[1]

    instance.authenticate(None, None)

    assert events == [
        "lock acquired",
        "lock released",
        "request https://api.stan.com.au/config/web/app.json",
        "lock acquired",
        "lock released",
    ]
    assert instance._auth.snapshot.playback_token == healthy


def test_a_token_that_becomes_due_while_waiting_for_the_session_lock_fetches_endpoints_outside_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    now = time.time()
    clock = [now]
    stale = encoded_session(int(now) + 61)
    renewed = encoded_session(int(now) + 3600)
    write_paired_state(tmp_path / "stan-session.json", stale)
    # A spare configuration reply lets a regressing second fetch fail the
    # lock-order assertion instead of exhausting the stub.
    instance = paired_service(
        tmp_path,
        [StubResponse(login_endpoints()), StubResponse({"jwToken": renewed}), StubResponse(login_endpoints())],
    )
    events: list[str] = []
    request = instance.session.request
    instance.session.request = lambda method, url, **kwargs: (
        events.append(f"request {url}"),
        request(method, url, **kwargs),
    )[1]
    # Acquiring the lock takes two seconds: the token crosses the 60-second
    # refresh margin after any check made before the lock was held.
    monkeypatch.setattr(auth_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        session_files,
        "_exclusive_session_lock",
        recording_session_lock(events, on_acquire=lambda: clock.__setitem__(0, clock[0] + 2)),
    )

    instance.authenticate(None, None)

    config_request = "request https://api.stan.com.au/config/web/app.json"
    assert events.count(config_request) == 1
    lock_depth = 0
    for event in events:
        if event == "lock acquired":
            lock_depth += 1
        elif event == "lock released":
            lock_depth -= 1
        elif event == config_request:
            assert lock_depth == 0
    assert instance._auth.snapshot.playback_token == renewed


def test_a_token_that_crosses_the_margin_after_the_locked_read_is_not_renewed_under_the_lock(
    tmp_path: Path, monkeypatch: Any
) -> None:
    clock = [float(int(time.time()))]
    # One second past the 60-second refresh margin when the state is read.
    healthy = encoded_session(int(clock[0]) + 61)
    renewed = encoded_session(int(clock[0]) + 3600)
    write_paired_state(tmp_path / "stan-session.json", healthy)
    # A regressing renewal fails the lock-order assertion instead of exhausting the stub.
    instance = paired_service(
        tmp_path,
        [StubResponse(login_endpoints()), StubResponse({"jwToken": renewed}), StubResponse(login_endpoints())],
    )
    events: list[str] = []
    request = instance.session.request
    instance.session.request = lambda method, url, **kwargs: (
        events.append(f"request {url}"),
        request(method, url, **kwargs),
    )[1]
    monkeypatch.setattr(auth_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(session_files, "_exclusive_session_lock", recording_session_lock(events))
    observe = instance.observe_authentication

    def advance_clock_after_the_locked_read(observation: Any) -> None:
        # The clock moves past the margin between the locked read and adoption.
        if observation.state.value == "session_present" and observation.method == "pairing":
            clock[0] += 2
        observe(observation)

    instance.observe_authentication = advance_clock_after_the_locked_read

    instance.authenticate(None, None)

    # One renewal decision per locked read: the token was healthy when read, so
    # it is adopted as is. Re-deciding at adoption would renew it under the
    # lock, fetching the configuration there a second time.
    config_request = "request https://api.stan.com.au/config/web/app.json"
    assert events.count(config_request) == 1
    assert not any(event.endswith("/sessions/app") for event in events)
    assert instance._auth.snapshot.playback_token == healthy


def test_a_renewal_completed_by_another_run_during_the_unlocked_fetch_is_adopted_not_renewed_again(
    tmp_path: Path,
) -> None:
    expired = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    request = instance.session.request

    def fetch_while_another_run_renews(method: str, url: str, **kwargs: Any) -> StubResponse:
        write_paired_state(session_file, renewed)
        return request(method, url, **kwargs)

    instance.session.request = fetch_while_another_run_renews

    instance.authenticate(None, None)

    assert [call[0] for call in instance.session.calls] == ["GET"]
    assert instance._auth.snapshot.playback_token == renewed


def test_provider_denial_for_unexpired_paired_session_renews_and_retries(tmp_path: Path) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            NonJsonStubResponse(None, status_code=401, content=b""),
            StubResponse({"jwToken": renewed}),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert [call[1] for call in instance.session.calls[1:]] == [
        "https://api.stan.com.au/cat/v12/programs/6306086.json",
        "https://api.stan.com.au/login/v1/sessions/app",
        "https://api.stan.com.au/cat/v12/programs/6306086.json",
    ]
    catalogue_calls = [call for call in instance.session.calls if call[1].endswith("/programs/6306086.json")]
    assert [call[2]["params"]["jwToken"] for call in catalogue_calls] == [rejected, renewed]
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == renewed


def test_provider_denial_does_not_adopt_the_stale_persistence_baseline(tmp_path: Path) -> None:
    stored = encoded_session(int(time.time()) + 7200)
    rejected = encoded_session(int(time.time()) + 3600)
    renewed = encoded_session(int(time.time()) + 10_800)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=401),
            StubResponse({"jwToken": renewed}),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(session_value=rejected)
    instance._auth.replace_snapshot(cookie_token=rejected)
    instance._auth.replace_snapshot(playback_token=rejected)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    renewal_call = instance.session.calls[2]
    assert renewal_call[2]["data"]["jwToken"] == rejected
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == renewed


def test_provider_denial_retries_a_concurrent_in_memory_rotation_without_renewing(
    tmp_path: Path,
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    rejected = encoded_session(int(time.time()) + 3600)
    rotated = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [StubResponse(login_endpoints()), StubResponse({"errors": []}, status_code=401), StubResponse(program)],
    )
    instance.authenticate(None, None)
    instance.observe_authentication = authentication_observations.append
    original_request = instance.session.request
    catalogue_calls = 0

    def rotate_while_catalogue_request_is_in_flight(method: str, url: str, **kwargs: Any) -> StubResponse:
        nonlocal catalogue_calls
        response = original_request(method, url, **kwargs)
        if url.endswith("/programs/6306086.json") and catalogue_calls == 0:
            catalogue_calls += 1
            with instance._auth.lock:
                instance._auth.replace_snapshot(session_value=rotated)
                instance._auth.replace_snapshot(cookie_token=rotated)
                instance._auth.replace_snapshot(playback_token=rotated)
        return response

    monkeypatch.setattr(instance.session, "request", rotate_while_catalogue_request_is_in_flight)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    requests_to_program = [call for call in instance.session.calls if call[1].endswith("/programs/6306086.json")]
    assert [call[2]["params"]["jwToken"] for call in requests_to_program] == [rejected, rotated]
    assert not any(call[1].endswith("/sessions/app") for call in instance.session.calls)
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "authenticated"]
    assert authentication_observations[-1].method == "pairing"


@pytest.mark.parametrize(
    ("retry_failure", "failure_message"),
    [
        (StubResponse({"errors": []}, status_code=503), "Stan rejected the request"),
        (requests.ConnectionError("catalogue unavailable"), "Stan network request failed"),
    ],
)
def test_catalogue_repair_completes_after_a_later_authenticated_success(
    monkeypatch: Any,
    authentication_observations: list[object],
    retry_failure: StubResponse | requests.ConnectionError,
    failure_message: str,
) -> None:
    rejected = encoded_session(int(time.time()) + 3600)
    replacement = encoded_session(int(time.time()) + 7200)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = service("6306086", [])
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(session_value=rejected)
    instance.observe_authentication = authentication_observations.append
    outcomes = iter((StubResponse({"errors": []}, status_code=401), retry_failure, StubResponse(program)))

    def request(method: str, url: str, **kwargs: Any) -> StubResponse:
        instance.session.calls.append((method, url, kwargs))
        outcome = next(outcomes)
        if isinstance(outcome, requests.RequestException):
            raise outcome
        return outcome

    repairs: list[str] = []

    def repair(rejected_token: str) -> None:
        repairs.append(rejected_token)
        instance._auth.replace_snapshot(session_value=replacement)

    monkeypatch.setattr(instance.session, "request", request)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", repair)
    url = "https://api.stan.com.au/cat/v12/programs/6306086.json"

    with pytest.raises(ValueError, match=failure_message):
        instance._request_json("GET", url)

    assert repairs == [rejected]
    assert all(item.state.value != "authenticated" for item in authentication_observations)

    assert instance._request_json("GET", url) == program
    assert [item.state.value for item in authentication_observations].count("authenticated") == 1
    assert authentication_observations[-1].method == "pairing"
    assert instance._auth.recovery_pending is None


@pytest.mark.parametrize(
    ("paired", "response", "status"),
    [
        (True, StubResponse({"errors": []}, status_code=403), 403),
        (False, StubResponse({"errors": []}, status_code=503), 503),
        (False, StubResponse({"errors": [{"code": "Streamco.Synthetic"}]}), 200),
    ],
)
def test_stream_request_rejection_names_the_http_status_without_url_or_token(
    paired: bool, response: StubResponse, status: int
) -> None:
    instance = service("6306086", [response])
    instance._auth.replace_snapshot(paired=paired)
    url = "https://api.stan.com.au/concurrency/v1/streams"
    token = "synthetic-stream-token"

    with pytest.raises(ValueError, match="check account access and title availability") as raised:
        instance._request_json("POST", url, data={"jwToken": token})

    message = str(raised.value)
    assert f"HTTP {status}" in message
    assert "https://" not in message
    assert token not in message
    assert instance._auth.snapshot.session_value not in message


def test_stale_in_flight_request_cannot_complete_newer_catalogue_recovery(
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    rejected = encoded_session(int(time.time()) + 3600)
    replacement = encoded_session(int(time.time()) + 7200)
    old_started = threading.Event()
    release_old = threading.Event()
    instance = service("6306086", [])
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(session_value=rejected)
    instance.observe_authentication = authentication_observations.append
    old_calls = 0
    replacement_calls = 0

    def request(method: str, url: str, **kwargs: Any) -> StubResponse:
        nonlocal old_calls, replacement_calls
        instance.session.calls.append((method, url, kwargs))
        request_token = kwargs["params"]["jwToken"]
        if request_token == rejected:
            old_calls += 1
            if old_calls == 1:
                old_started.set()
                assert release_old.wait(timeout=2)
                return StubResponse({"id": "old-response"})
            return StubResponse({"errors": []}, status_code=401)
        assert request_token == replacement
        replacement_calls += 1
        if replacement_calls == 1:
            return StubResponse({"errors": []}, status_code=503)
        return StubResponse({"id": "replacement-response"})

    def repair(rejected_token: str) -> None:
        assert rejected_token == rejected
        with instance._auth.lock:
            instance._auth.replace_snapshot(session_value=replacement)
            instance._auth._generation += 1

    monkeypatch.setattr(instance.session, "request", request)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", repair)
    url = "https://api.stan.com.au/cat/v12/programs/6306086.json"
    old_results: list[dict[str, object]] = []

    old_request = threading.Thread(target=lambda: old_results.append(instance._request_json("GET", url)))
    old_request.start()
    assert old_started.wait(timeout=2)

    with pytest.raises(ValueError, match="Stan rejected the request"):
        instance._request_json("GET", url)

    assert all(item.state.value != "authenticated" for item in authentication_observations)
    release_old.set()
    old_request.join(timeout=2)
    assert not old_request.is_alive()
    assert old_results == [{"id": "old-response"}]
    assert all(item.state.value != "authenticated" for item in authentication_observations)

    assert instance._request_json("GET", url) == {"id": "replacement-response"}
    assert [item.state.value for item in authentication_observations].count("authenticated") == 1
    assert authentication_observations[-1].method == "pairing"
    assert instance._auth.recovery_pending is None


def test_recovery_completion_publication_precedes_a_newer_session_lifecycle(
    authentication_observations: list[object],
) -> None:
    current = encoded_session(int(time.time()) + 3600)
    replacement = encoded_session(int(time.time()) + 7200)
    instance = service("6306086", [])
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(session_value=current)
    instance._auth._authentication_recovery_pending = ("request", instance._auth.generation)
    completion_entered = threading.Event()
    release_completion = threading.Event()
    transition_started = threading.Event()
    transition_finished = threading.Event()
    reentrant_generations: list[int] = []

    def observe(observation: object) -> None:
        if observation.state.value == "authenticated" and observation.method == "pairing":
            with instance._auth.lock:
                reentrant_generations.append(instance._auth.generation)
            completion_entered.set()
            assert release_completion.wait(timeout=2)
        authentication_observations.append(observation)

    instance.observe_authentication = observe

    completion = threading.Thread(
        target=lambda: instance._auth.complete_authentication_recovery(
            "request",
            method="pairing",
            generation=instance._auth.generation,
            session_value=current,
        )
    )
    completion.start()
    assert completion_entered.wait(timeout=2)

    def replace_session() -> None:
        transition_started.set()
        with instance._auth.lock:
            instance._auth.replace_snapshot(session_value=replacement)
            instance._auth._generation += 1
            instance._auth._authentication_recovery_pending = None
            instance.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
            )
            instance.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.FALLBACK,
                    method="pairing",
                    next_method="cookies",
                    failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                )
            )
            instance.observe_authentication(
                AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies")
            )
        transition_finished.set()

    transition = threading.Thread(target=replace_session)
    transition.start()
    assert transition_started.wait(timeout=2)
    transition_finished.wait(timeout=0.1)
    release_completion.set()
    completion.join(timeout=2)
    transition.join(timeout=2)

    assert not completion.is_alive()
    assert not transition.is_alive()
    assert reentrant_generations == [0]
    assert [(item.state.value, item.method) for item in authentication_observations] == [
        ("authenticated", "pairing"),
        ("session_rejected", "pairing"),
        ("fallback", "pairing"),
        ("authenticated", "cookies"),
    ]


def test_provider_denial_propagates_a_transient_peer_rotation_failure(tmp_path: Path, monkeypatch: Any) -> None:
    rejected = encoded_session(int(time.time()) + 3600)
    peer_token = encoded_session(int(time.time()) + 30)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=401),
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=503),
        ],
    )
    instance.authenticate(None, None)
    write_paired_state(session_file, peer_token)
    pairing_calls = 0

    def fake_pair() -> None:
        nonlocal pairing_calls
        pairing_calls += 1

    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)

    with pytest.raises(ProviderUnavailableError, match="HTTP 503"):
        instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert pairing_calls == 0
    renewal_calls = [call for call in instance.session.calls if call[1].endswith("/sessions/app")]
    assert len(renewal_calls) == 1
    assert renewal_calls[0][2]["data"]["jwToken"] == peer_token


def test_provider_denial_repairs_with_pairing_when_forced_renewal_is_denied(tmp_path: Path, monkeypatch: Any) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    replacement = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    pairing_calls = 0

    def fake_pair() -> None:
        nonlocal pairing_calls
        pairing_calls += 1
        state = {
            "jwToken": replacement,
            "profileId": "paired-profile",
            "clientId": "paired-client",
            "deviceID": "paired-device",
        }
        instance._auth.adopt_paired_session(state)
        instance._auth.store_session_state_locked(state, replace_rejected=True)

    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert pairing_calls == 1
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == replacement


def test_provider_denial_does_not_pair_during_a_transient_renewal_failure(tmp_path: Path, monkeypatch: Any) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=401),
            StubResponse({"errors": []}, status_code=503),
        ],
    )
    instance.authenticate(None, None)
    pairing_calls = 0

    def fake_pair() -> None:
        nonlocal pairing_calls
        pairing_calls += 1

    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)

    with pytest.raises(ProviderUnavailableError, match="HTTP 503"):
        instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert pairing_calls == 0
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == rejected


def test_provider_denial_does_not_pair_after_concurrent_cookie_reauthentication(
    tmp_path: Path,
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    rejected = encoded_session(int(time.time()) + 3600)
    replacement = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=401),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    instance.observe_authentication = authentication_observations.append

    def reauthenticate_then_deny(*args: Any, **kwargs: Any) -> str:
        with instance._auth.lock:
            instance._auth.replace_snapshot(session_value=replacement)
            instance._auth.replace_snapshot(cookie_token=replacement)
            instance._auth.replace_snapshot(paired=False)
            instance._auth._generation += 1
        raise SessionDeniedError("renewal denied")

    pairing_calls = 0

    def fake_pair() -> None:
        nonlocal pairing_calls
        pairing_calls += 1

    monkeypatch.setattr(instance._auth, "renew_playback_session", reauthenticate_then_deny)
    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert pairing_calls == 0
    assert instance._auth.snapshot.session_value == replacement
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "repairing",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "cookies"
    assert instance._auth.snapshot.paired is False


def test_provider_denial_keeps_paired_identity_when_repair_pairing_fails(tmp_path: Path, monkeypatch: Any) -> None:
    rejected = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=401),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
        ],
    )
    instance.authenticate(None, None)
    original_identity = (
        instance._auth.snapshot.paired_profile_id,
        instance._auth.snapshot.paired_device_id,
        instance._auth.snapshot.device_id,
    )
    monkeypatch.setattr(
        instance._auth,
        "pair_interactively",
        lambda: (_ for _ in ()).throw(ValueError("pairing failed")),
    )

    with pytest.raises(ValueError, match="pairing failed"):
        instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == rejected
    assert (
        instance._auth.snapshot.paired_profile_id,
        instance._auth.snapshot.paired_device_id,
        instance._auth.snapshot.device_id,
    ) == original_identity


def test_provider_denial_retries_only_once_after_repair(tmp_path: Path) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": []}, status_code=401),
            StubResponse({"jwToken": renewed}),
            StubResponse({"errors": []}, status_code=403),
        ],
    )
    instance.authenticate(None, None)

    with pytest.raises(ValueError, match="request was denied"):
        instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert sum(call[1].endswith("/sessions/app") for call in instance.session.calls) == 1


def test_endpoint_configuration_denial_does_not_reenter_session_repair(monkeypatch: Any) -> None:
    instance = service(
        "6306086",
        [StubResponse({"errors": []}, status_code=401), StubResponse({"errors": []}, status_code=401)],
    )
    instance._auth.replace_snapshot(paired=True)
    repair_calls: list[str] = []
    monkeypatch.setattr(
        instance._auth,
        "repair_rejected_paired_session",
        lambda rejected_token: repair_calls.append(rejected_token),
    )

    with pytest.raises(ValueError, match="session expired or access was denied"):
        instance._load_endpoints()

    assert repair_calls == []
    assert len(instance.session.calls) == 1


def test_dead_paired_session_falls_back_to_cookies(tmp_path: Path) -> None:
    expired = encoded_session(int(time.time()) - 10)
    exchanged = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    instance._auth.replace_snapshot(cookie_token="previous-web-token")
    # A previously paired instance must fully return to the web identity.
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(paired_profile_id="paired-profile")
    instance._auth.replace_snapshot(paired_device_id="paired-device")

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    # A renewal the login service refuses is a dead session: the cookie path
    # takes over instead of stranding the account, and the TV identity is
    # cleared so renewals and streams speak web again.
    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.paired_profile_id == ""
    assert instance._auth.snapshot.paired_device_id == ""
    assert instance._auth.snapshot.playback_token == exchanged


def test_dead_paired_session_repairs_with_pairing_without_cookies(
    tmp_path: Path,
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    expired = encoded_session(int(time.time()) - 10)
    write_paired_state(tmp_path / "stan-session.json", expired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
        ],
    )
    instance.observe_authentication = authentication_observations.append
    pairings: list[str] = []
    monkeypatch.setattr(instance._auth, "pair_interactively", lambda: pairings.append("started"))

    instance.authenticate(None, None)

    assert pairings == ["started"]
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "renewing",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_pairing_bootstraps_without_any_stored_credentials(tmp_path: Path) -> None:
    paired_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse({}, status_code=204),
            StubResponse(login_endpoints()),
        ],
    )
    notices: list[str] = []

    def fake_wait(message: str, check: Any, timeout: float, interval: float = 3.0, **kwargs: object) -> Any:
        notices.append(message)
        assert (kwargs.get("url"), kwargs.get("code"), kwargs.get("expires_at")) == (
            "https://stan.com.au/activate",
            "1356989",
            None,
        )
        # One poll while pending proves the activation URL drives the wait.
        assert check() is None
        return {"jwToken": paired_token, "profileId": "approved-profile"}

    instance.wait_for_approval = fake_wait  # type: ignore[method-assign]

    instance.authenticate(None, None)

    # The user is told exactly where to approve and which code to enter.
    assert "https://stan.com.au/activate" in notices[0]
    assert "1356989" in notices[0]
    # The approved session is stored with safe permissions and adopted.
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == paired_token
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired_token
    assert stored["profileId"] == "approved-profile"
    assert session_file.stat().st_mode & 0o777 == 0o600
    # The guest session and activation code mirror the TV client's mint.
    guest_call, activation_call = (
        instance.session.calls[1],
        instance.session.calls[2],
    )
    assert guest_call[1].endswith("/sessions/guest")
    assert guest_call[2]["data"]["appName"] == "Stan-AndroidTV"
    assert guest_call[2]["data"]["clientId"] == stored["clientId"]
    assert activation_call[1].endswith("/activation-codes/")
    assert activation_call[2]["data"] == {"generate": "true", "jwToken": "guest-token", "appName": "Stan-AndroidTV"}
    assert not any(call[1].endswith("/sessions/app") for call in instance.session.calls)


def test_pairing_selects_primary_profile_when_approval_omits_it(tmp_path: Path) -> None:
    activation_token = encoded_session(int(time.time()) + 3600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)}),
            StubResponse(
                {
                    "code": "1356989",
                    "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x",
                }
            ),
            StubResponse(
                [
                    {"id": "secondary-profile", "userId": "secondary-user", "isPrimary": False},
                    {"id": "primary-profile", "userId": "primary-user", "isPrimary": True},
                ]
            ),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = lambda *_args, **_kwargs: {
        "jwToken": activation_token,
        "profileId": "",
    }

    instance.authenticate(None, None)

    stored = json.loads((tmp_path / "stan-session.json").read_text(encoding="utf-8"))
    assert stored["jwToken"] == activation_token
    assert stored["profileId"] == "primary-profile"
    profile_call = instance.session.calls[3]
    assert profile_call[0] == "GET"
    assert profile_call[1].endswith("/accounts/profiles")
    assert profile_call[2]["params"] == {"jwToken": activation_token}
    assert not any(call[1].endswith("/sessions/app") for call in instance.session.calls)


def test_pairing_stops_before_adoption_when_profile_lookup_is_denied(tmp_path: Path) -> None:
    activation_token = encoded_session(int(time.time()) + 3600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)}),
            StubResponse(
                {
                    "code": "1356989",
                    "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x",
                }
            ),
            StubResponse({}, status_code=401),
        ],
    )
    instance.wait_for_approval = lambda *_args, **_kwargs: {
        "jwToken": activation_token,
        "profileId": "",
    }

    with pytest.raises(ValueError, match="denied its account profiles"):
        instance.authenticate(None, None)

    assert len(instance.session.calls) == 4
    assert instance._auth.snapshot.paired is False
    stored = json.loads((tmp_path / "stan-session.json").read_text(encoding="utf-8"))
    assert stored["jwToken"] == activation_token
    assert stored["profileId"] == ""


def test_pairing_resumes_profile_resolution_from_the_persisted_approval(tmp_path: Path) -> None:
    activation_token = encoded_session(int(time.time()) + 3600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse(
                {
                    "code": "1356989",
                    "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x",
                }
            ),
            StubResponse({}, status_code=500),
        ],
    )
    instance.wait_for_approval = lambda *_args, **_kwargs: {
        "jwToken": activation_token,
        "profileId": "",
    }

    with pytest.raises(ProviderUnavailableError, match="HTTP 500"):
        instance.authenticate(None, None)

    restored = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
        ],
    )
    restored.authenticate(None, None)

    assert restored._auth.snapshot.paired is True
    assert restored._auth.snapshot.playback_token == activation_token
    assert restored._auth.snapshot.paired_profile_id == PROFILE_ID
    # #479: the configuration is fetched once, before the session lock, and reused for the adoption.
    assert [call[1] for call in restored.session.calls] == [
        "https://api.stan.com.au/config/web/app.json",
        "https://api.stan.com.au/accounts/v1/accounts/profiles",
    ]
    stored = json.loads((tmp_path / "stan-session.json").read_text(encoding="utf-8"))
    assert stored["jwToken"] == activation_token
    assert stored["profileId"] == PROFILE_ID


def test_expired_pairing_renews_before_resolving_an_empty_profile(tmp_path: Path) -> None:
    expired_token = encoded_session(int(time.time()) - 10)
    renewed_token = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": expired_token,
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed_token}),
            StubResponse(profiles_response()),
            StubResponse(login_endpoints()),
        ],
    )

    instance.authenticate(None, None)

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == renewed_token
    profile_call = instance.session.calls[2]
    assert profile_call[1].endswith("/accounts/profiles")
    assert profile_call[2]["params"] == {"jwToken": renewed_token}
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == renewed_token
    assert stored["profileId"] == PROFILE_ID


def test_renewing_an_empty_profile_session_continues_when_the_store_fails(
    monkeypatch: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The renewed token is already in memory, so a disk error must not abort the run.
    expired_token = encoded_session(int(time.time()) - 10)
    renewed_token = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    saved = json.dumps(
        {"jwToken": expired_token, "profileId": "", "clientId": "paired-client", "deviceID": "paired-device"}
    )
    session_file.write_text(saved, encoding="utf-8")
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed_token}),
            StubResponse(profiles_response()),
            StubResponse(login_endpoints()),
        ],
    )

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="STAN")

    instance.authenticate(None, None)

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == renewed_token
    assert instance._auth.snapshot.paired_profile_id == PROFILE_ID
    assert "disk full" in caplog.text
    assert session_file.read_text(encoding="utf-8") == saved


def test_renewing_an_empty_profile_session_rejects_a_token_without_a_readable_expiry(tmp_path: Path) -> None:
    # Persistence is best-effort; the renewed token is still validated before it is adopted or written.
    expired_token = encoded_session(int(time.time()) - 10)
    session_file = tmp_path / "stan-session.json"
    saved = json.dumps(
        {"jwToken": expired_token, "profileId": "", "clientId": "paired-client", "deviceID": "paired-device"}
    )
    session_file.write_text(saved, encoding="utf-8")
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [StubResponse(login_endpoints()), StubResponse({"jwToken": "not-a-jwt"})],
    )

    with pytest.raises(ValueError, match="invalid or already expired paired session token"):
        instance.authenticate(None, None)

    assert session_file.read_text(encoding="utf-8") == saved
    assert instance._auth.snapshot.paired is False


def test_profile_resolution_does_not_replace_an_unverifiable_peer_file(monkeypatch: Any, tmp_path: Path) -> None:
    activation_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": activation_token,
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse(login_endpoints()),
        ],
    )
    original_resolve = instance._auth._resolve_paired_profile
    foreign_text = json.dumps({"jwToken": "other-pairing", "profileId": "p", "clientId": "c", "deviceID": "d"})

    def resolve_then_publish_unverifiable_peer(state: JsonObject) -> None:
        original_resolve(state)
        session_file.write_text(foreign_text, encoding="utf-8")
        session_file.chmod(0o644)

    monkeypatch.setattr(instance._auth, "_resolve_paired_profile", resolve_then_publish_unverifiable_peer)

    with pytest.raises(UnsafeSessionFileError):
        instance.authenticate(None, None)

    assert session_file.read_text(encoding="utf-8") == foreign_text
    assert session_file.stat().st_mode & 0o777 == 0o644
    assert instance._auth.snapshot.paired is False


@pytest.mark.parametrize(
    "invalid_token",
    ["malformed-token", encoded_session(int(time.time()) + 10)],
    ids=["malformed", "already-expired"],
)
def test_pairing_rejects_an_invalid_or_expired_token_before_replacing_stored_state(
    tmp_path: Path, invalid_token: str
) -> None:
    session_file = tmp_path / "stan-session.json"
    session_file.write_text("{not json", encoding="utf-8")
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse(
                {
                    "code": "1356989",
                    "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x",
                }
            ),
        ],
    )
    instance.wait_for_approval = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "jwToken": invalid_token,
        "profileId": "",
    }

    with pytest.raises(ValueError, match="invalid or already expired paired session token"):
        instance.authenticate(None, None)

    assert session_file.read_text(encoding="utf-8") == "{not json"
    assert instance._auth.snapshot.paired is False


def test_rejected_stored_empty_profile_recovers_without_a_json_body(tmp_path: Path) -> None:
    exchanged = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 3600),
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            NonJsonStubResponse({}, status_code=401),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token == exchanged


def test_forbidden_stored_empty_profile_does_not_repair_the_session(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 3600),
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({}, status_code=403),
        ],
    )

    with pytest.raises(ValueError, match="check account access"):
        instance.authenticate(None, None)

    assert len(instance.session.calls) == 2
    assert instance._auth.snapshot.paired is False


def test_denied_stored_empty_profile_falls_back_to_cookies(
    tmp_path: Path,
    authentication_observations: list[Any],
) -> None:
    exchanged = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 3600),
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({}, status_code=401),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    instance.observe_authentication = authentication_observations.append  # type: ignore[method-assign]

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token == exchanged
    states = [item.state.value for item in authentication_observations]
    assert "session_rejected" in states
    assert "fallback" in states


def test_denied_stored_empty_profile_repairs_with_fresh_pairing(tmp_path: Path) -> None:
    replacement_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 3600),
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({}, status_code=401),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse(
                {
                    "code": "1356989",
                    "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x",
                }
            ),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "jwToken": replacement_token,
        "profileId": "paired-profile",
    }

    instance.authenticate(None, None)

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == replacement_token
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == replacement_token


def test_paired_tracks_request_the_android_tv_stream_body(monkeypatch: Any, tmp_path: Path) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {
            "videoUrl": "https://stream.stan.video/example/manifest.mpd",
            "format": "dash",
            "drm": {"licenseServerUrl": "https://license.example.test", "customData": "synthetic"},
        },
    }
    instance = service("7777", [StubResponse(program), StubResponse(playback)])
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(paired_profile_id="paired-profile")
    instance._auth.replace_snapshot(paired_device_id="paired-device")
    instance._auth.replace_snapshot(device_id="paired-client")
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("7777", STAN, "Example", data={})

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())

    instance.get_tracks(title)

    stream_call = instance.session.calls[1]
    assert stream_call[2]["params"] is None
    data = stream_call[2]["data"]
    assert data["appName"] == "Stan-AndroidTV"
    assert data["programId"] == "7777"
    assert data["capabilities.videoCodec"] == "h264"
    assert data["mediapackagev2"] == "true"
    assert data["clientId"] == "paired-client"
    assert data["jwToken"] == "synthetic-playback-token"
    # The form body must override the session-level JSON content type.
    assert stream_call[2]["headers"] == {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}


@pytest.mark.parametrize("paired", [True, False])
@pytest.mark.parametrize("drm_system", ["widevine", "playready"])
def test_stream_request_names_the_drm_system_of_the_configured_cdm(
    monkeypatch: Any, drm_system: str, paired: bool
) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {
            "videoUrl": "https://stream.stan.video/example/manifest.mpd",
            "format": "dash",
            "drm": {"licenseServerUrl": "https://license.example.test", "customData": "synthetic"},
        },
    }
    instance = service("7777", [StubResponse(program), StubResponse(playback)])
    instance._auth.replace_snapshot(paired=paired)
    instance._auth.replace_snapshot(paired_profile_id="paired-profile")
    instance._auth.replace_snapshot(paired_device_id="paired-device")
    instance._auth.replace_snapshot(device_id="paired-client")
    instance.drm_system = drm_system
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("7777", STAN, "Example", data={})

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())

    instance.get_tracks(title)

    stream_call = instance.session.calls[1]
    body = stream_call[2]["data"] if paired else stream_call[2]["params"]
    assert body["capabilities.drm"] == drm_system


@pytest.mark.parametrize(
    ("cdm_type", "expected"),
    [("playready", "playready"), ("widevine", "widevine"), (None, "widevine")],
)
def test_the_drm_system_follows_the_cdm_the_run_loaded(monkeypatch: Any, cdm_type: str | None, expected: str) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    cdm = cdm_type_stub(cdm_type) if cdm_type else None
    ctx = SimpleNamespace(obj=SimpleNamespace(cdm=cdm))

    assert STAN(ctx, "7777").drm_system == expected


def test_playready_licence_posts_the_soap_challenge_with_the_provider_header() -> None:
    licence_xml = b"<soap:Envelope>synthetic-licence</soap:Envelope>"
    instance = service("7777", [StubResponse(None, content=licence_xml, content_type="text/xml; charset=utf-8")])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={"playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com/rights", "customData": "pr"}}},
    )
    track = Video(url="https://stream.example.test/video", language="en")

    result = instance.get_playready_license(
        challenge=b"<soap:Envelope>challenge</soap:Envelope>", title=title, track=track
    )

    assert result == licence_xml
    call = instance.session.calls[0]
    assert call[1] == "https://lic.drmtoday.com/rights"
    assert call[2]["data"] == b"<soap:Envelope>challenge</soap:Envelope>"
    assert call[2]["headers"] == {
        "Content-Type": "text/xml; charset=UTF-8",
        "SOAPAction": "http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense",
        "dt-custom-data": "pr",
    }


@pytest.mark.parametrize("method", ["get_widevine_license", "get_playready_license"])
def test_a_refused_licence_names_the_http_status(method: str) -> None:
    instance = service("7777", [StubResponse({"error": "synthetic-secret-detail"}, status_code=400)])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={"playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com/x", "customData": "secret-data"}}},
    )
    track = Video(url="https://stream.example.test/video", language="en")

    with pytest.raises(ValueError, match=r"Stan license request failed \(HTTP 400\)") as raised:
        getattr(instance, method)(challenge=b"challenge", title=title, track=track)

    assert "secret" not in str(raised.value)


def test_paired_stream_denial_rebuilds_its_form_after_repair(monkeypatch: Any, tmp_path: Path) -> None:
    program = {
        "id": "6306086",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"language": "en", "channelSet": {"type": "stereo"}}],
    }
    instance = service(
        "6306086",
        [StubResponse(program), StubResponse({"errors": []}, status_code=401), StubResponse({}, status_code=401)],
    )
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(paired_profile_id="paired-profile")
    instance._auth.replace_snapshot(paired_device_id="paired-device")
    instance._auth.replace_snapshot(device_id="paired-client")
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("6306086", STAN, "Example", data={})
    repair_calls: list[str] = []

    def repair(rejected_token: str) -> None:
        repair_calls.append(rejected_token)
        instance._auth.replace_snapshot(playback_token="repaired-playback")

    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", repair)

    with pytest.raises(ValueError, match="session expired or access was denied"):
        instance.get_tracks(title)

    assert repair_calls == ["synthetic-playback-token"]
    assert len(instance.session.calls) == 3
    assert instance.session.calls[1][2]["data"]["jwToken"] == "synthetic-playback-token"
    assert instance.session.calls[2][2]["data"]["jwToken"] == "repaired-playback"


@pytest.mark.parametrize(
    ("status", "rejection_code"),
    [
        (401, "Streamco.Login.UNAUTHORIZED"),
        (403, "Streamco.Login.UNAUTHORIZED"),
        (403, "Streamco.Concurrency.InvalidMPXToken"),
    ],
    ids=["http-401", "explicit-login-rejection", "invalid-paired-stream-token"],
)
@pytest.mark.parametrize("retry_denied", [False, True])
def test_paired_stream_rejection_falls_back_to_cookies_once(
    monkeypatch: Any, tmp_path: Path, status: int, rejection_code: str, retry_denied: bool
) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    exchanged = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)
    endpoints = {**login_endpoints(), "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"}}
    retry = (
        StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=401)
        if retry_denied
        else StubResponse({"concurrency": {}, "media": {}})
    )
    instance = paired_service(
        tmp_path,
        [
            StubResponse(endpoints),
            StubResponse({"errors": [{"code": rejection_code}]}, status_code=status),
            StubResponse(endpoints),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
            retry,
        ],
    )
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)
    assert instance._auth.snapshot.paired is True
    assert list(instance.session.cookies) == []

    class NewLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def close(self) -> None:
            pass

        def request_close(self) -> None:
            pass

    monkeypatch.setattr(
        instance._auth, "pair_interactively", lambda: pytest.fail("cookie fallback must not create a device")
    )
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    monkeypatch.setattr(stan_module, "StreamLease", NewLease)
    tracks = Tracks()
    monkeypatch.setattr(instance, "_load_tracks", lambda *_args: tracks)
    title = Movie("7777", STAN, "Example", data={})

    if retry_denied:
        with pytest.raises(ValueError, match="session expired or access was denied"):
            instance.get_tracks(title)
    else:
        assert isinstance(instance.get_tracks(title), Tracks)

    stream_calls = [call for call in instance.session.calls if call[1].endswith("/streams")]
    assert len(stream_calls) == 2
    assert stream_calls[0][2]["data"]["appName"] == "Stan-AndroidTV"
    assert stream_calls[1][2]["data"] is None
    assert stream_calls[1][2]["params"]["appName"] == "Stan-Web"
    assert stream_calls[1][2]["params"]["jwToken"] == exchanged
    assert instance._auth.snapshot.paired is False
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == paired
    instance.close()


def test_paired_catalogue_rejection_retries_through_cookies(
    tmp_path: Path,
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)
    program = {"id": "7777", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(None, status_code=401),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)}),
            StubResponse(program),
        ],
    )
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)
    instance.observe_authentication = authentication_observations.append
    instance._auth._authentication_recovery_pending = ("tracks", instance._auth.generation)

    assert instance._program("7777") == program
    catalogue_calls = [call for call in instance.session.calls if call[1].endswith("/programs/7777.json")]
    assert len(catalogue_calls) == 2
    assert catalogue_calls[0][2]["params"] == {"jwToken": paired}
    assert catalogue_calls[1][2]["params"] is None
    assert instance._auth.snapshot.paired is False
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == paired
    assert [item.method for item in authentication_observations if item.state.value == "authenticated"] == ["cookies"]
    assert instance._auth.recovery_pending is None

    monkeypatch.setattr(instance, "_program", lambda _identifier: program)
    monkeypatch.setattr(
        instance,
        "get_tracks_for_variants",
        lambda _title, _callback: Tracks(Video(url="https://example.test/video.mpd", language="en")),
    )

    assert instance.get_tracks(Movie("7777", STAN, "Example", data={}))
    assert [item.method for item in authentication_observations if item.state.value == "authenticated"] == ["cookies"]


def test_successful_catalogue_authentication_rejection_retries_through_cookies(tmp_path: Path) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)
    program = {"id": "7777", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)}),
            StubResponse(program),
        ],
    )
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._program("7777") == program
    catalogue_calls = [call for call in instance.session.calls if call[1].endswith("/programs/7777.json")]
    assert len(catalogue_calls) == 2
    assert catalogue_calls[0][2]["params"] == {"jwToken": paired}
    assert catalogue_calls[1][2]["params"] is None
    assert instance._auth.snapshot.paired is False


@pytest.mark.parametrize(
    ("codec", "range_", "reason"),
    [(None, Video.Range.HDR10, "SDR video only"), (Video.Codec.AV1, Video.Range.SDR, "AVC or HEVC")],
)
def test_an_unsupported_codec_or_range_is_refused_before_any_request(
    codec: Video.Codec | None, range_: Video.Range, reason: str
) -> None:
    instance = service("7777", [])
    with pytest.raises(FiltersRejected, match=reason):
        instance._get_tracks_variant(Movie("7777", STAN, "Example", data={}), codec, range_)
    assert instance.session.calls == []


def test_cookie_fallback_restarts_every_requested_variant(monkeypatch: Any) -> None:
    instance = service("7777", [])
    instance.log = logging.getLogger("STAN-test")
    instance.track_request.codecs = [Video.Codec.AVC, Video.Codec.HEVC]
    instance.track_request.ranges = [Video.Range.SDR]
    instance.track_request.best_available = True
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    monkeypatch.setattr(instance._auth, "fallback_to_cookies", lambda _rejected: True)
    calls: list[Video.Codec | None] = []

    def fetch_once(_title: Any, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        assert range_ == Video.Range.SDR
        calls.append(codec)
        if len(calls) == 2:
            raise stan_module._PairedStreamRejected("rejected-paired-session")
        return Tracks()

    monkeypatch.setattr(instance, "_get_tracks_variant", fetch_once)

    instance.get_tracks(Movie("7777", STAN, "Example", data={}))

    assert calls == [Video.Codec.AVC, Video.Codec.HEVC, Video.Codec.AVC, Video.Codec.HEVC]


def test_paired_repair_releases_discarded_variant_leases_before_restart(
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    instance = service("7777", [])
    instance.log = logging.getLogger("STAN-test")
    instance.observe_authentication = authentication_observations.append
    instance.track_request.codecs = [Video.Codec.AVC, Video.Codec.HEVC]
    instance.track_request.ranges = [Video.Range.SDR]
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    monkeypatch.setattr(instance._auth, "fallback_to_cookies", lambda _rejected: False)
    released: list[bool] = []
    calls = 0

    class DiscardedLease:
        def close(self) -> None:
            released.append(True)

    def fetch_once(_title: Any, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        nonlocal calls
        calls += 1
        if calls == 1:
            instance._stream_leases.append(DiscardedLease())
        if calls == 2:
            raise stan_module._PairedStreamRejected("rejected-paired-session")
        return Tracks(Video(url="https://stream.example.test/video", language="en"))

    def repair(_rejected: str) -> None:
        assert released == [True]

    monkeypatch.setattr(instance, "_get_tracks_variant", fetch_once)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", repair)

    instance.get_tracks(Movie("7777", STAN, "Example", data={}))

    assert calls == 4
    assert released == [True]
    assert [item.state.value for item in authentication_observations] == ["authenticated"]
    assert authentication_observations[0].method == "pairing"


def test_paired_repair_does_not_report_completion_when_best_available_retry_fails(
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    instance = service("7777", [])
    instance.log = logging.getLogger("STAN-test")
    instance.observe_authentication = authentication_observations.append
    instance.track_request.codecs = [Video.Codec.AVC]
    instance.track_request.ranges = [Video.Range.SDR]
    instance.track_request.best_available = True
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    monkeypatch.setattr(instance._auth, "fallback_to_cookies", lambda _rejected: False)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", lambda _rejected: None)
    calls = 0

    def fetch_once(_title: Any, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise stan_module._PairedStreamRejected("rejected-paired-session")
        raise ValueError("retry failed")

    monkeypatch.setattr(instance, "_get_tracks_variant", fetch_once)

    assert not instance.get_tracks(Movie("7777", STAN, "Example", data={}))

    assert calls == 2
    assert authentication_observations == []


def test_stream_repair_waits_for_nonempty_tracks_after_an_authenticated_retry(
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    instance = service("7777", [StubResponse({"id": "7777"})])
    instance.log = logging.getLogger("STAN-test")
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(session_value=encoded_session(int(time.time()) + 3600))
    instance.observe_authentication = authentication_observations.append
    instance.track_request.codecs = [Video.Codec.AVC]
    instance.track_request.ranges = [Video.Range.SDR]
    instance.track_request.best_available = True
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    monkeypatch.setattr(instance._auth, "fallback_to_cookies", lambda _rejected: False)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", lambda _rejected: None)
    calls = 0

    def fetch_once(_title: Any, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise stan_module._PairedStreamRejected("paired session rejected")
        if calls == 2:
            assert instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/7777.json") == {"id": "7777"}
            return Tracks()
        return Tracks(Video(url="https://example.test/video.mpd", language="en"))

    monkeypatch.setattr(instance, "_get_tracks_variant", fetch_once)
    title = Movie("7777", STAN, "Example", data={})

    assert not instance.get_tracks(title)
    assert authentication_observations == []
    assert instance._auth.recovery_pending == ("tracks", instance._auth.generation)

    assert instance.get_tracks(title)
    assert [item.state.value for item in authentication_observations] == ["authenticated"]
    assert authentication_observations[0].method == "pairing"
    assert instance._auth.recovery_pending is None


def test_paired_repair_completes_after_a_later_nonempty_track_collection(
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    instance = service("7777", [])
    instance.log = logging.getLogger("STAN-test")
    instance.observe_authentication = authentication_observations.append
    instance.track_request.codecs = [Video.Codec.AVC]
    instance.track_request.ranges = [Video.Range.SDR]
    instance.track_request.best_available = True
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    monkeypatch.setattr(instance._auth, "fallback_to_cookies", lambda _rejected: False)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", lambda _rejected: None)
    calls = 0

    def fetch_once(_title: Any, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise stan_module._PairedStreamRejected("paired token rejected")
        if calls == 2:
            raise ValueError("retry failed")
        return Tracks(Video(url="https://example.test/video.mpd", language="en"))

    monkeypatch.setattr(instance, "_get_tracks_variant", fetch_once)
    title = Movie("7777", STAN, "Example", data={})

    assert not instance.get_tracks(title)
    assert authentication_observations == []

    assert instance.get_tracks(title)
    assert [item.state.value for item in authentication_observations] == ["authenticated"]
    assert authentication_observations[0].method == "pairing"

    assert instance.get_tracks(title)
    assert calls == 4
    assert [item.state.value for item in authentication_observations] == ["authenticated"]


def test_cookie_fallback_replaces_pending_pairing_completion(
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    instance = service("7777", [])
    instance.log = logging.getLogger("STAN-test")
    instance.observe_authentication = authentication_observations.append
    instance.track_request.codecs = [Video.Codec.AVC]
    instance.track_request.ranges = [Video.Range.SDR]
    instance.track_request.best_available = True
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})
    fallbacks = iter((False, True))

    def fallback(_rejected: str) -> bool:
        used_cookies = next(fallbacks)
        if used_cookies:
            instance.observe_authentication(
                AuthenticationObservation(
                    AuthenticationState.AUTHENTICATED,
                    method="cookies",
                )
            )
        return used_cookies

    monkeypatch.setattr(instance._auth, "fallback_to_cookies", fallback)
    monkeypatch.setattr(instance._auth, "repair_rejected_paired_session", lambda _rejected: None)
    calls = 0

    def fetch_once(_title: Any, codec: Video.Codec | None, range_: Video.Range) -> Tracks:
        nonlocal calls
        calls += 1
        if calls in {1, 3}:
            raise stan_module._PairedStreamRejected("paired token rejected")
        if calls == 2:
            raise ValueError("retry failed")
        return Tracks(Video(url="https://example.test/video.mpd", language="en"))

    monkeypatch.setattr(instance, "_get_tracks_variant", fetch_once)
    title = Movie("7777", STAN, "Example", data={})

    assert not instance.get_tracks(title)
    assert instance.get_tracks(title)

    assert [item.state.value for item in authentication_observations] == ["authenticated"]
    assert authentication_observations[0].method == "cookies"


def test_pairing_only_non_authentication_403_does_not_repair(
    tmp_path: Path,
    monkeypatch: Any,
    authentication_observations: list[object],
) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    write_paired_state(tmp_path / "stan-session.json", paired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Entitlement.DENIED"}]}, status_code=403),
        ],
    )
    instance.authenticate(None, None)
    instance.observe_authentication = authentication_observations.append
    monkeypatch.setattr(
        instance._auth,
        "repair_rejected_paired_session",
        lambda _rejected: pytest.fail("entitlement denial must not repair authentication"),
    )

    with pytest.raises(ValueError, match="denied"):
        instance._program("7777")

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == paired
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_retained_fallback_cookies_are_provider_scoped_copies(tmp_path: Path) -> None:
    write_paired_state(tmp_path / "stan-session.json", encoded_session(int(time.time()) + 7200))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    cookie_value = encoded_session(int(time.time()) + 3600)
    cookies = cookie_jar(cookie_value)
    cookies.set_cookie(stan_cookie("unrelated", "unrelated-value"))
    foreign = stan_cookie("streamco_profileid", "foreign-profile")
    foreign.domain = ".example.test"
    cookies.set_cookie(foreign)

    instance.authenticate(cookies, None)
    for cookie in cookies:
        cookie.value = "changed-by-caller"

    retained = list(instance._auth.fallback_cookies or [])
    assert len(retained) == 3
    assert {cookie.domain for cookie in retained} == {".stan.com.au"}
    assert {cookie.name for cookie in retained} == {"streamco_token", "streamco_device_id", "streamco_profileid"}
    assert next(cookie.value for cookie in retained if cookie.name == "streamco_token") == cookie_value
    assert list(instance.session.cookies) == []


def test_cookie_fallback_validates_once_across_the_expiry_boundary(tmp_path: Path, monkeypatch: Any) -> None:
    expiry = int(time.time()) + 3600
    paired = encoded_session(expiry + 3600)
    cookie_value = encoded_session(expiry)
    exchanged = encoded_session(expiry + 7200)
    write_paired_state(tmp_path / "stan-session.json", paired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    instance.authenticate(cookie_jar(cookie_value), None)
    clock = iter([expiry - 1, expiry + 1])
    monkeypatch.setattr(auth_module.time, "time", lambda: next(clock, expiry + 1))

    assert instance._auth.fallback_to_cookies(paired) is True
    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.cookie_token == cookie_value
    assert instance._auth.snapshot.session_value == exchanged
    assert instance._auth.snapshot.playback_token == exchanged
    assert instance._auth.fallback_cookies is None


def test_successful_catalogue_authentication_rejection_repairs_pairing_without_cookies(tmp_path: Path) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    renewed = encoded_session(int(time.time()) + 10800)
    write_paired_state(tmp_path / "stan-session.json", paired)
    program = {"id": "7777", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}),
            StubResponse({"jwToken": renewed}),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)

    assert instance._program("7777") == program
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == renewed


@pytest.mark.parametrize("stream", [False, True], ids=["catalogue", "stream"])
def test_old_rejection_keeps_a_concurrently_rotated_paired_session(
    tmp_path: Path, monkeypatch: Any, stream: bool
) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    rotated = encoded_session(int(time.time()) + 10800)
    write_paired_state(tmp_path / "stan-session.json", paired)
    endpoints = {**login_endpoints(), "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"}}
    program = {"id": "7777", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path, [StubResponse(endpoints), StubResponse(None, status_code=401), StubResponse(program)]
    )
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)
    original_request = instance.session.request

    def rotate(method: str, url: str, **kwargs: Any) -> StubResponse:
        response = original_request(method, url, **kwargs)
        if response.status_code == 401:
            with instance._auth.lock:
                instance._auth.replace_snapshot(session_value=rotated, playback_token=rotated)
                instance._auth._generation += 1
        return response

    monkeypatch.setattr(instance.session, "request", rotate)
    if stream:
        original_allocate = instance._get_tracks_variant
        tracks = Tracks()
        attempts: list[str] = []
        instance.track_request.codecs = [Video.Codec.AVC]
        instance.track_request.ranges = [Video.Range.SDR]
        monkeypatch.setattr(instance, "_program", lambda _identifier: {})

        def allocate(title: Any, codec: Any, range_: Any) -> Tracks:
            attempts.append(instance._auth.snapshot.session_value)
            return original_allocate(title, codec, range_) if len(attempts) == 1 else tracks

        monkeypatch.setattr(instance, "_get_tracks_variant", allocate)
        assert isinstance(instance.get_tracks(Movie("7777", STAN, "Example")), Tracks)
        assert attempts == [paired, rotated]
    else:
        assert instance._program("7777") == program
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == rotated
    assert list(instance.session.cookies) == []


def test_cookie_validation_keeps_a_concurrently_rotated_paired_session(tmp_path: Path, monkeypatch: Any) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    rotated = encoded_session(int(time.time()) + 10800)
    write_paired_state(tmp_path / "stan-session.json", paired)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)
    validate = instance._auth.cookie_session_value

    def validate_after_rotation(cookies: CookieJar | None) -> str:
        value = validate(cookies)
        with instance._auth.lock:
            instance._auth.replace_snapshot(session_value=rotated)
            instance._auth.replace_snapshot(playback_token=rotated)
            instance._auth.replace_snapshot(cookie_token=rotated)
            instance._auth._generation += 1
        return value

    monkeypatch.setattr(instance._auth, "cookie_session_value", validate_after_rotation)

    assert instance._auth.fallback_to_cookies(paired) is False
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == rotated
    assert instance._auth.fallback_cookies is not None
    assert list(instance.session.cookies) == []


def test_cookie_transition_blocks_an_inflight_paired_renewal(tmp_path: Path, monkeypatch: Any) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    renewed = encoded_session(int(time.time()) + 10800)
    write_paired_state(tmp_path / "stan-session.json", paired)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)

    def renew_during_transition(*_args: object, **_kwargs: object) -> str:
        with instance._auth.lock:
            instance._auth._transitioning = True
            instance._auth._generation += 1
        return renewed

    monkeypatch.setattr(auth_module, "renew_paired_token", renew_during_transition)

    with pytest.raises(ValueError, match="session changed during renewal"):
        instance._auth.renew_playback_session()

    assert instance._auth.snapshot.session_value == paired
    assert instance._auth.snapshot.playback_token == paired


def test_unusable_cookies_preserve_paired_stream_repair(tmp_path: Path, monkeypatch: Any) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    renewed = encoded_session(int(time.time()) + 3600)
    write_paired_state(tmp_path / "stan-session.json", paired)
    endpoints = {**login_endpoints(), "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"}}
    instance = paired_service(
        tmp_path,
        [StubResponse(endpoints), StubResponse(None, status_code=401), StubResponse({"jwToken": renewed})],
    )
    instance.authenticate(cookie_jar(encoded_session(1)), None)
    attempts: list[str] = []
    original = instance._get_tracks_variant
    tracks = Tracks()

    def allocate(title: Any, codec: Any, range_: Any) -> Tracks:
        attempts.append(instance._auth.snapshot.session_value)
        if len(attempts) == 1:
            return original(title, codec, range_)
        return tracks

    monkeypatch.setattr(instance, "_get_tracks_variant", allocate)
    instance.track_request.codecs = [Video.Codec.AVC]
    instance.track_request.ranges = [Video.Range.SDR]
    monkeypatch.setattr(instance, "_program", lambda _identifier: {})

    assert isinstance(instance.get_tracks(Movie("7777", STAN, "Example")), Tracks)
    assert attempts == [paired, renewed]
    assert instance._auth.snapshot.paired is True
    assert list(instance.session.cookies) == []


@pytest.mark.parametrize("failure", [SessionDeniedError("renewal denied"), RenewalDeferred("renewal deferred")])
def test_renewal_failure_cannot_trigger_cookie_fallback(tmp_path: Path, monkeypatch: Any, failure: ValueError) -> None:
    write_paired_state(tmp_path / "stan-session.json", encoded_session(int(time.time()) + 7200))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    def renew(*_args: object, **_kwargs: object) -> str:
        raise failure

    monkeypatch.setattr(instance._auth, "playback_session", renew)
    with pytest.raises(type(failure), match=str(failure)):
        instance._get_tracks_variant(Movie("7777", STAN, "Example"), Video.Codec.AVC, Video.Range.SDR)
    assert instance._auth.snapshot.paired is True
    assert list(instance.session.cookies) == []
    assert len(instance.session.calls) == 1


@pytest.mark.parametrize("cookie_value", [encoded_session(1), "malformed", ""], ids=["expired", "malformed", "empty"])
@pytest.mark.parametrize(
    "rejection",
    [
        StubResponse(None, status_code=401),
        StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}),
    ],
    ids=["http-401", "successful-auth-error"],
)
def test_unusable_cookies_do_not_block_paired_catalogue_repair(
    tmp_path: Path, cookie_value: str, rejection: StubResponse
) -> None:
    paired = encoded_session(int(time.time()) + 7200)
    renewed = encoded_session(int(time.time()) + 3600)
    write_paired_state(tmp_path / "stan-session.json", paired)
    program = {"id": "7777", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            rejection,
            StubResponse({"jwToken": renewed}),
            StubResponse(program),
        ],
    )
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._program("7777") == program
    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == renewed
    assert list(instance.session.cookies) == []


@pytest.mark.parametrize(
    "response",
    [
        StubResponse({"errors": [{"code": "Streamco.Concurrency.LIMIT"}]}, status_code=403),
        StubResponse({"errors": [{"code": "Streamco.Concurrency.InvalidMPXToken"}]}, status_code=403),
        StubResponse({"errors": [{"code": "Streamco.Entitlement.DENIED"}]}, status_code=403),
        StubResponse({"errors": [{"code": "Streamco.Region.DENIED"}]}, status_code=403),
        StubResponse({"errors": [{"code": "Streamco.Catalogue.BAD_REQUEST"}]}, status_code=400),
        StubResponse({"errors": [{"code": "Streamco.Catalogue.BAD_REQUEST"}]}, status_code=200),
        NonJsonStubResponse(None, status_code=403),
        StubResponse(None, status_code=503),
    ],
)
def test_paired_non_authentication_denial_does_not_use_cookies(tmp_path: Path, response: StubResponse) -> None:
    write_paired_state(tmp_path / "stan-session.json", encoded_session(int(time.time()) + 7200))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints()), response])
    cookies = cookie_jar(encoded_session(int(time.time()) + 3600))
    instance.authenticate(cookies, None)

    with pytest.raises(ValueError):
        instance._program("7777")

    assert instance._auth.snapshot.paired is True
    assert instance._auth.fallback_cookies is not cookies
    assert len(list(instance._auth.fallback_cookies or [])) == 3
    assert len(instance.session.calls) == 2
    assert list(instance.session.cookies) == []


def test_paired_playback_session_renews_near_expiry_and_persists(tmp_path: Path) -> None:
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": renewed})])

    token = instance._playback_session()

    assert token == renewed
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == renewed
    assert stored["clientId"] == "paired-client"


def test_pairing_rejects_an_activation_response_without_a_code() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._session = StubSession(
        [
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
        ]
    )
    with pytest.raises(ValueError, match="activation code"):
        pairing.start()


def test_pairing_rejects_a_failed_activation_poll() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._poll_url = "https://api.stan.com.au/login/v1/activation-codes/?code=x"
    pairing._session = StubSession(
        [
            StubResponse({"errors": []}, status_code=500),
            StubResponse({"errors": []}, status_code=400),
        ]
    )
    assert pairing.poll() is None
    with pytest.raises(ValueError, match="activation request failed"):
        pairing.poll()


def test_paired_renewal_rejects_a_denied_session() -> None:
    # The denial must be the distinct SessionDeniedError (a ValueError) so
    # the stream lease can tell a permanent 401/403 apart from transient
    # renewal failures (Kody review on #219).
    session = StubSession(
        [
            StubResponse(
                {
                    "errors": [
                        {
                            "code": "Streamco.Login.AccountDetailsChanged",
                            "message": "private provider detail",
                        }
                    ]
                },
                status_code=403,
            )
        ]
    )
    with pytest.raises(SessionDeniedError, match=r"HTTP 403, Streamco\.Login\.AccountDetailsChanged") as error:
        renew_paired_token(
            session,
            "https://api.stan.com.au/login/v1",
            {"appName": "Stan-AndroidTV", "timezone": "Australia/Melbourne"},
            "token",
            "profile",
        )
    assert "private provider detail" not in str(error.value)


@pytest.mark.parametrize("unsafe_code", ["abc.def.ghi", "Streamco.Login.private detail"])
@pytest.mark.parametrize(
    ("status_code", "expected_error", "pattern"),
    [
        (401, SessionDeniedError, r"denied \(HTTP 401\); re-pair"),
        (403, ValueError, r"renewal failed \(HTTP 403\)"),
    ],
)
def test_paired_renewal_omits_unsafe_provider_error_codes(
    unsafe_code: str,
    status_code: int,
    expected_error: type[Exception],
    pattern: str,
) -> None:
    session = StubSession([StubResponse({"errors": [{"code": unsafe_code}]}, status_code=status_code)])

    with pytest.raises(expected_error, match=pattern) as error:
        renew_paired_token(
            session,
            "https://api.stan.com.au/login/v1",
            {"appName": "Stan-AndroidTV", "timezone": "Australia/Melbourne"},
            "token",
            "profile",
        )

    assert unsafe_code not in str(error.value)
    if expected_error is ValueError:
        assert not isinstance(error.value, SessionDeniedError)


def test_paired_renewal_uses_the_tv_timezone_field() -> None:
    session = StubSession([StubResponse({"jwToken": "renewed-token"})])

    assert (
        renew_paired_token(
            session,
            "https://api.stan.com.au/login/v1",
            {"appName": "Stan-AndroidTV", "timezone": "Australia/Melbourne"},
            "paired-token",
            "profile",
        )
        == "renewed-token"
    )
    fields = session.calls[0][2]["data"]
    assert fields["tz"] == "Australia/Melbourne"
    assert fields["profileId"] == "profile"
    assert "timezone" not in fields


def test_paired_renewal_preserves_an_empty_profile_id() -> None:
    session = StubSession([StubResponse({"jwToken": "renewed-token"})])

    renew_paired_token(
        session,
        "https://api.stan.com.au/login/v1",
        {"appName": "Stan-AndroidTV", "timezone": "Australia/Melbourne"},
        "paired-token",
        "",
    )

    assert session.calls[0][2]["data"]["profileId"] == ""


def test_pairing_poll_treats_transient_denials_as_pending() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._poll_url = "https://api.stan.com.au/login/v1/activation-codes/?code=x"
    # 403 and 404 appear in pending phases of the TV client's retry loop;
    # only the approval (or a real failure) ends the wait.
    pairing._session = StubSession([StubResponse({}, status_code=403), StubResponse({}, status_code=404)])
    assert pairing.poll() is None
    assert pairing.poll() is None


def test_pairing_poll_accepts_the_approved_token_without_a_profile() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._poll_url = "https://api.stan.com.au/login/v1/activation-codes/?code=x"
    pairing._session = StubSession(
        [
            StubResponse({"jwToken": "bootstrap-token", "profileId": ""}),
            StubResponse({"jwToken": "paired-token", "profileId": "profile"}),
        ]
    )

    assert pairing.poll()["profileId"] == ""
    assert pairing.poll() == {"jwToken": "paired-token", "profileId": "profile"}


def test_pairing_rejects_an_off_host_activation_url() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._session = StubSession(
        [
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://attacker.test/poll?code=x"}),
        ]
    )
    with pytest.raises(ValueError, match="activation URL"):
        pairing.start()


def test_stored_session_with_an_invalid_profile_falls_back_to_cookies(tmp_path: Path) -> None:
    exchanged = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    # A state file without a usable profile cannot be adopted, and the
    # rejection must not abort authentication.
    session_file.write_text(
        json.dumps(
            {"jwToken": encoded_session(int(time.time()) + 3600), "profileId": 7, "clientId": "c", "deviceID": "d"}
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token == exchanged


def test_adopting_a_different_paired_identity_releases_leases(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    # The running instance is paired as another identity with a live stream.
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(cookie_token="previous-paired-token")
    instance._auth.replace_snapshot(device_id="previous-client-id")
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    instance.authenticate(None, None)

    # Locks granted to the previous paired identity cannot be heartbeated
    # with the new identity's token and device.
    assert closed == ["closed"]
    assert instance._stream_leases == []


def test_renewal_survives_a_session_store_failure(monkeypatch: Any, tmp_path: Path) -> None:
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": renewed})])

    def failing_store(path: Path, state: JsonObject) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files, "_write_private_json", failing_store)

    # A heartbeat must not die on persistence: the renewed token is still
    # served, and the next run restores (and renews) the previous state.
    assert instance._playback_session() == renewed


def test_stream_request_follows_the_post_mint_identity_snapshot(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {
            "videoUrl": "https://stream.stan.video/example/manifest.mpd",
            "format": "dash",
            "drm": {"licenseServerUrl": "https://license.example.test", "customData": "synthetic"},
        },
    }
    instance = service("7777", [StubResponse(program), StubResponse(playback)])
    # A paired instance whose token mint crosses a cookie re-authentication.
    instance._auth.replace_snapshot(paired=True)
    mints: list[str] = []

    def minting_then_reauthenticated(**_: object) -> str:
        mints.append("mint")
        if len(mints) == 1:
            with instance._auth.lock:
                instance._auth.replace_snapshot(paired=False)
                instance._auth.replace_snapshot(cookie_device_id="")
                instance._auth.replace_snapshot(device_id="")
                instance._auth.replace_snapshot(playback_token="web-exchanged-token")
                instance._auth._generation += 1
        return "web-exchanged-token"

    instance._auth.playback_session = minting_then_reauthenticated  # type: ignore[method-assign]
    # The lease's weak provider cannot wrap a plain function; this test
    # exercises the identity snapshot, not weak-reference mechanics.
    monkeypatch.setattr(stan_module, "_weak_token_provider", lambda method: lambda: method())

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())
    title = Movie("7777", STAN, "Example", data={})

    instance.get_tracks(title)

    # The snapshot after the mint wins: the web token is requested with the
    # web body shape, never the TV form body with a web token. The flip during
    # the first mint made the identities disagree, so the allocation retried
    # against the new identity before sending one coherent request.
    stream_call = instance.session.calls[1]
    assert stream_call[2]["params"]["jwToken"] == "web-exchanged-token"
    assert stream_call[2]["params"]["appName"] == "Stan-Web"
    assert stream_call[2]["data"] is None
    assert len(mints) == 2


def test_a_persistent_identity_change_fails_the_allocation_loudly(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    instance = service("7777", [StubResponse(program)])
    instance._auth.replace_snapshot(paired=True)

    def always_reauthenticating(**_: object) -> str:
        with instance._auth.lock:
            instance._auth.replace_snapshot(paired=False)
            instance._auth.replace_snapshot(cookie_device_id="")
            instance._auth.replace_snapshot(device_id="")
            instance._auth.replace_snapshot(playback_token="web-exchanged-token")
            instance._auth._generation += 1
        return "web-exchanged-token"

    instance._auth.playback_session = always_reauthenticating  # type: ignore[method-assign]
    title = Movie("7777", STAN, "Example", data={})

    # An identity that never settles must not send a mixed request.
    with pytest.raises(ValueError, match="identity kept changing"):
        instance.get_tracks(title)
    # No /streams request left the adapter: only the programme read happened.
    assert all("/streams" not in call[1] for call in instance.session.calls)


def test_pairing_poll_does_not_follow_redirects() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._poll_url = "https://api.stan.com.au/login/v1/activation-codes/?code=x"
    session = StubSession([StubResponse({}, status_code=204)])
    pairing._session = session

    assert pairing.poll() is None
    # A provider redirect must not be followed to an off-host target.
    assert session.calls[0][2]["allow_redirects"] is False


def test_a_renewal_does_not_overwrite_a_newer_pairing(monkeypatch: Any, tmp_path: Path) -> None:
    original_token = encoded_session(int(time.time()) + 3600)
    newer_pairing_token = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": "renewed-token"})])
    original_renew = auth_module.renew_paired_token

    def renew_then_concurrent_pairing(session: Any, url: str, device: Any, jw_token: str, profile_id: str) -> str:
        result = original_renew(session, url, device, jw_token, profile_id)
        # A fresh pairing is stored while the renewal is in flight.
        write_paired_state(session_file, newer_pairing_token)
        return result

    monkeypatch.setattr(auth_module, "renew_paired_token", renew_then_concurrent_pairing)

    # The in-memory renewal is served, but the file keeps the newer pairing.
    assert instance._playback_session() == "renewed-token"
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == newer_pairing_token


def test_a_renewed_token_for_the_same_identity_keeps_active_leases(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    stored_token = encoded_session(int(time.time()) + 3600)
    write_paired_state(session_file, stored_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    # The running instance is the same paired identity with a live stream,
    # holding an older rotation of the same session's token.
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(cookie_token="older-rotation-of-the-same-session")
    instance._auth.replace_snapshot(playback_token="older-rotation-of-the-same-session")
    instance._auth.replace_snapshot(device_id="paired-client")
    instance._auth.replace_snapshot(paired_profile_id="paired-profile")
    instance._auth.replace_snapshot(paired_device_id="paired-device")
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    instance.authenticate(None, None)

    # Restoring a renewed rotation of the same paired identity must not
    # interrupt its active streams.
    assert closed == []
    assert len(instance._stream_leases) == 1


def test_a_changed_paired_device_releases_leases(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    # The same client id and profile, but a different login device id.
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(cookie_token="same-rotation-token")
    instance._auth.replace_snapshot(device_id="paired-client")
    instance._auth.replace_snapshot(paired_profile_id="paired-profile")
    instance._auth.replace_snapshot(paired_device_id="previous-login-device")
    closed: list[str] = []

    class FakeLease:
        def close(self) -> None:
            closed.append("closed")

    instance._stream_leases.append(FakeLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))

    instance.authenticate(None, None)

    # The login device id is part of the paired identity: a change severs the
    # locks granted to the previous device.
    assert closed == ["closed"]


def test_a_session_switch_during_lease_registration_releases_the_new_lease(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {"videoUrl": "https://stream.stan.video/example/manifest.mpd", "format": "dash"},
    }
    instance = service("7777", [StubResponse(program), StubResponse(playback)])
    closed: list[str] = []

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            # A re-authentication lands while the lease is being registered.
            with instance._auth.lock:
                instance._auth._generation += 1

        def close(self) -> None:
            closed.append("closed")

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())
    title = Movie("7777", STAN, "Example", data={})

    # The lock belongs to the identity that was just switched away from, so it
    # is released immediately instead of outliving the switch.
    with pytest.raises(ValueError, match="session changed during the stream allocation"):
        instance.get_tracks(title)
    assert closed == ["closed"]
    assert instance._stream_leases == []


def test_a_renewal_whose_identity_switches_is_not_persisted(monkeypatch: Any, tmp_path: Path) -> None:
    original_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": "renewed-token"})])
    original_renew = auth_module.renew_paired_token

    def renew_then_reauthentication(session: Any, url: str, device: Any, jw_token: str, profile_id: str) -> str:
        result = original_renew(session, url, device, jw_token, profile_id)
        # A cookie re-authentication switches the in-memory identity while
        # the renewal response is in flight.
        with instance._auth.lock:
            instance._auth.replace_snapshot(paired=False)
            instance._auth.replace_snapshot(paired_profile_id="")
            instance._auth.replace_snapshot(paired_device_id="")
            instance._auth._generation += 1
        return result

    monkeypatch.setattr(auth_module, "renew_paired_token", renew_then_reauthentication)

    # The renewal is discarded rather than grafted onto the new session.
    with pytest.raises(ValueError, match="session changed during renewal"):
        instance._playback_session()
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == original_token


def test_a_renewal_discards_a_client_id_change(monkeypatch: Any, tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": "renewed-token"})])
    original_renew = auth_module.renew_paired_token

    def renew_then_client_change(session: Any, url: str, device: Any, jw_token: str, profile_id: str) -> str:
        result = original_renew(session, url, device, jw_token, profile_id)
        # Only the playback device id changes, as a re-pair could.
        with instance._auth.lock:
            instance._auth.replace_snapshot(device_id="different-client-id")
        return result

    monkeypatch.setattr(auth_module, "renew_paired_token", renew_then_client_change)

    with pytest.raises(ValueError, match="session changed during renewal"):
        instance._playback_session()
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] != "renewed-token"


def test_a_reauthentication_before_persistence_keeps_the_file(monkeypatch: Any, tmp_path: Path) -> None:
    original_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": "renewed-token"})])
    original_read = instance._auth.read_session_state

    def read_then_reauthenticate() -> JsonObject | None:
        state = original_read()
        # A concurrent authentication restores the same stored session in the
        # gap between the token install and the persistence write.
        with instance._auth.lock:
            instance._auth.replace_snapshot(playback_token=original_token)
        return state

    instance._auth.read_session_state = read_then_reauthenticate  # type: ignore[method-assign]

    # The renewal is served to its caller, but the interposed re-authentication
    # holds the restored token in memory, so the renewal is not this session's
    # to persist: the file keeps the stored session.
    assert instance._playback_session() == "renewed-token"
    assert instance._auth.snapshot.playback_token == original_token
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == original_token


def test_persistence_recovers_after_a_transient_write_failure(monkeypatch: Any, tmp_path: Path) -> None:
    stored_token = encoded_session(int(time.time()) + 1800)
    first_renewed = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    original_store = session_files._write_private_json
    stores: list[JsonObject] = []

    def store_failing_once_then_recovering(path: Path, state: JsonObject) -> None:
        stores.append(dict(state))
        if len(stores) == 1:
            raise OSError("disk full")
        original_store(path, state)

    monkeypatch.setattr(session_files, "_write_private_json", store_failing_once_then_recovering)

    # First renewal: the write fails transiently; the file keeps the old token.
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": first_renewed})])
    assert instance._playback_session() == first_renewed
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] != first_renewed

    # Second renewal: the comparison is against the last successfully
    # persisted state, so the write resumes once the filesystem recovers.
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": second_renewed})])
    assert instance._playback_session() == second_renewed
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == second_renewed


def test_the_heartbeat_renewal_defers_promptly_when_the_file_lock_is_held(tmp_path: Path) -> None:
    renewed = encoded_session(int(time.time()) + 3600)
    original_token = encoded_session(int(time.time()) + 1800)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": renewed})])
    store = SessionStore.for_path(session_file, provider="STAN")
    # Contention is cross-thread in production (an authentication thread
    # holds the lock while a heartbeat thread renews), so hold it in a
    # background thread: the re-entrant lock permits same-thread re-entry.
    release = threading.Event()
    holder_started = threading.Event()

    def hold_until_released() -> None:
        with store.lock():
            holder_started.set()
            release.wait(10)

    holding = threading.Thread(target=hold_until_released, daemon=True)
    holding.start()
    holder_started.wait(5)
    started = time.monotonic()
    try:
        # Authentication (pairing or adoption) may hold the file lock for a
        # long time; a heartbeat renewal must defer promptly so the lease
        # cleanup join never reaches its timeout. Deferral raises rather
        # than returning the current token: the holder may be rotating the
        # session, and nothing guarantees the pre-rotation token stays valid
        # (Kody review on #219). The queued renewal is never consumed, and
        # memory and the file stay on the original token.
        with pytest.raises(RenewalDeferred):
            instance._playback_session()
        assert time.monotonic() - started < 30
        assert instance._auth.snapshot.playback_token == original_token
        assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == original_token
    finally:
        release.set()
        holding.join(10)

    # Once the lock frees, the next renewal persists again.
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": encoded_session(int(time.time()) + 7200)})])
    instance._playback_session()
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] != original_token


def test_the_heartbeat_renewal_raises_when_the_deferred_token_has_expired(tmp_path: Path) -> None:
    # Kody review on #219: returning an expired token would send a
    # known-invalid credential to /streams and /update; the deferral must
    # raise so the lease skips the beat and foreground playback fails fast
    # with a retryable error instead of a server rejection.
    original_token = encoded_session(int(time.time()) + 1800)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    expired = encoded_session(int(time.time()) - 60)
    instance._auth.replace_snapshot(playback_token=expired)
    instance._auth.replace_snapshot(cookie_token=expired)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    store = SessionStore.for_path(session_file, provider="STAN")
    # Hold the lock from a background thread: the re-entrant lock permits
    # same-thread re-entry, which would not defer at all.
    release = threading.Event()
    holder_started = threading.Event()

    def hold_until_released() -> None:
        with store.lock():
            holder_started.set()
            release.wait(10)

    holding = threading.Thread(target=hold_until_released, daemon=True)
    holding.start()
    holder_started.wait(5)
    try:
        with pytest.raises(RenewalDeferred):
            instance._playback_session()
    finally:
        release.set()
        holding.join(10)


def test_foreground_renewal_waits_past_the_heartbeat_lock_wait(tmp_path: Path) -> None:
    # Codex review on #219: the heartbeat's short deferral must not abort
    # foreground playback on transient contention — allocation waits out the
    # lock instead of failing (or beating on a dead token).
    original_token = encoded_session(int(time.time()) + 1800)
    renewed = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": renewed})])
    store = SessionStore.for_path(session_file, provider="STAN")
    holder_started = threading.Event()

    def hold_briefly() -> None:
        with store.lock():
            holder_started.set()
            time.sleep(2)

    holding = threading.Thread(target=hold_briefly, daemon=True)
    holding.start()
    holder_started.wait(5)
    try:
        # The default heartbeat wait defers by raising — the live token is
        # not trusted either, since the holder may be rotating the session
        # (Kody review on #219); the renewal response stays queued.
        with pytest.raises(RenewalDeferred):
            instance._playback_session()
        instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
        # The foreground wait outlasts the holder and renews.
        assert instance._playback_session(lock_wait=10) == renewed
    finally:
        holding.join(10)


def test_the_renewal_adopts_the_peers_stored_rotation(tmp_path: Path) -> None:
    # Kody review on #219: a peer that rotated the shared session while this
    # call waited (or during an earlier deferral) leaves memory renewing a
    # token the rotation invalidated. Under the lock, the renewal adopts the
    # peer's fresh stored session instead of renewing the dead token.
    original_token = encoded_session(int(time.time()) + 120)
    peer_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    # The peer rotates the stored session before the renewal runs; no renewal
    # response is queued, so any renewal request fails the test.
    write_paired_state(session_file, peer_token)

    token = instance._playback_session()

    assert token == peer_token
    assert instance._auth.snapshot.playback_token == peer_token
    assert instance._auth.snapshot.cookie_token == peer_token
    # The file keeps the peer's session: adoption performs no store-back.
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == peer_token


def test_the_adoption_revalidates_the_identity_under_the_token_lock(tmp_path: Path, monkeypatch: Any) -> None:
    # Kody review on #219: a re-authentication landing between the stored
    # identity comparisons and the token install lets the peer's old paired
    # token overwrite the new session's credentials. The adoption must
    # revalidate the paired identity under _token_lock before installing.
    original_token = encoded_session(int(time.time()) + 120)
    peer_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    write_paired_state(session_file, peer_token)
    # No renewal response is queued: on the identity mismatch the adoption
    # must abort before any renewal request — renewing the pre-change token
    # under the new identity would rotate the peer's credential and discard
    # the result (Kody review on #219) — so a request attempt fails here.
    instance.session.responses = iter([])

    real_jwt_expiry = auth_module._jwt_expiry
    reauthenticated = False

    def reauthenticating_expiry(token: str) -> float | None:
        nonlocal reauthenticated
        if not reauthenticated:
            reauthenticated = True
            # A re-authentication lands mid-adoption: the in-memory identity
            # moves to a new session before the token install.
            with instance._auth.lock:
                instance._auth.replace_snapshot(paired_profile_id="new-profile")
                instance._auth.replace_snapshot(cookie_token="new-cookie-token")
                instance._auth.replace_snapshot(playback_token="new-cookie-token")
                instance._auth._generation += 1
        return real_jwt_expiry(token)

    monkeypatch.setattr(auth_module, "_jwt_expiry", reauthenticating_expiry)

    with pytest.raises(ValueError, match="session changed during renewal"):
        instance._playback_session()

    # The peer's old-identity token never overwrites the new session.
    assert instance._auth.snapshot.playback_token == "new-cookie-token"


def test_the_adoption_revalidates_the_generation_under_the_token_lock(tmp_path: Path, monkeypatch: Any) -> None:
    # Kody review on #219: a re-authentication with the SAME paired identity
    # (a cookie refresh) passes the identity recheck but still installs new
    # credentials and bumps the session generation; the adoption must not
    # overwrite those fresh credentials with the peer's stored token.
    original_token = encoded_session(int(time.time()) + 120)
    peer_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    write_paired_state(session_file, peer_token)
    # No renewal response is queued: the adoption must abort before any
    # renewal request, so a request attempt fails the test.
    instance.session.responses = iter([])

    real_jwt_expiry = auth_module._jwt_expiry
    reauthenticated = False

    def reauthenticating_expiry(token: str) -> float | None:
        nonlocal reauthenticated
        if not reauthenticated:
            reauthenticated = True
            # A same-identity re-authentication lands mid-adoption: fresh
            # credentials and a generation bump, identity fields unchanged.
            with instance._auth.lock:
                instance._auth.replace_snapshot(cookie_token="refreshed-token")
                instance._auth.replace_snapshot(playback_token="refreshed-token")
                instance._auth._generation += 1
        return real_jwt_expiry(token)

    monkeypatch.setattr(auth_module, "_jwt_expiry", reauthenticating_expiry)

    with pytest.raises(ValueError, match="session changed during renewal"):
        instance._playback_session()

    # The peer's token never overwrites the refreshed credentials.
    assert instance._auth.snapshot.playback_token == "refreshed-token"


def test_the_renewal_snapshots_the_token_and_generation_under_the_token_lock(tmp_path: Path, monkeypatch: Any) -> None:
    # Kody review on #219: the renewal's entry snapshot read the token and
    # the generation without _token_lock, so a same-identity
    # re-authentication landing between the reads paired a stale token with
    # the fresh generation — the adoption and renewal guards then accepted
    # the pre-re-auth credential. The snapshot must hold the lock.
    original_token = encoded_session(int(time.time()) + 120)
    refreshed_token = encoded_session(int(time.time()) + 3600)
    renewed_token = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, original_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)

    requested: list[str] = []

    def capturing_renew(session: Any, url: str, device: Any, token: str, profile_id: str) -> str:
        requested.append(token)
        return renewed_token

    monkeypatch.setattr(auth_module, "renew_paired_token", capturing_renew)
    # Synology fsync takes 130-710 ms even idle; this test is about lock
    # ordering, not durability, so keep disk latency out of the join.
    monkeypatch.setattr(os, "fsync", lambda fd: None)

    state_read = threading.Event()
    original_read = instance._auth.read_session_state

    def observing_read():
        state_read.set()
        return original_read()

    instance._auth.read_session_state = observing_read  # type: ignore[method-assign]

    worker_started = threading.Event()
    outcome: list[object] = []

    def renew() -> None:
        worker_started.set()
        try:
            outcome.append(instance._auth.renew_playback_session())
        except Exception as exc:  # the assertion below decides
            outcome.append(exc)

    instance._auth.lock.acquire()
    worker = threading.Thread(target=renew)
    worker.start()
    try:
        assert worker_started.wait(timeout=5)
        # While the token lock is held the renewal must not reach the
        # session-state read: its snapshot must hold the lock first.
        assert not state_read.wait(timeout=0.5)
        # A same-identity re-authentication completes before the snapshot:
        # fresh credentials and a generation bump under the lock.
        instance._auth.replace_snapshot(playback_token=refreshed_token)
        instance._auth.replace_snapshot(cookie_token=refreshed_token)
        instance._auth._generation += 1
    finally:
        instance._auth.lock.release()
    worker.join(timeout=30)

    assert not worker.is_alive()
    assert outcome == [renewed_token]
    # The renewal is made for the post-re-authentication session.
    assert requested == [refreshed_token]


def test_same_identity_peer_rotation_preserves_the_stream_generation(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(
        tmp_path,
        [StubResponse(login_endpoints()), StubResponse(login_endpoints())],
    )
    instance.authenticate(None, None)
    peer_state = instance._auth.read_session_state()
    assert peer_state is not None
    peer_state["jwToken"] = encoded_session(int(time.time()) + 7200)
    before = instance._auth.generation

    instance._auth.adopt_paired_session(peer_state)

    assert instance._auth.generation == before


def test_the_identity_transition_is_marked_before_releasing_leases(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, encoded_session(int(time.time()) + 3600))
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    # The running instance is a different paired identity with a live stream.
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(cookie_token="previous-paired-token")
    instance._auth.replace_snapshot(device_id="previous-client-id")
    instance._auth.replace_snapshot(paired_profile_id="previous-profile")
    instance._auth.replace_snapshot(paired_device_id="previous-login-device")
    generations_at_close: list[int] = []

    class ObservingLease:
        def close(self) -> None:
            generations_at_close.append(instance._auth.generation)

    instance._stream_leases.append(ObservingLease())
    instance._stream_cleanups.append(weakref.finalize(instance, lambda: None))
    before = instance._auth.generation

    instance.authenticate(None, None)

    # The generation bumps before the registry snapshot releases the outgoing
    # lease, so an allocation registering during the cleanup is refused, and
    # the install bumps once more for the adopted session.
    assert generations_at_close == [before + 1]
    assert instance._auth.generation == before + 2


def test_persistence_recovers_after_a_peer_instance_renews_the_same_session(tmp_path: Path) -> None:
    stored_token = encoded_session(int(time.time()) + 1800)
    own_first_rotation = encoded_session(int(time.time()) + 3600)
    peer_rotation = encoded_session(int(time.time()) + 5400)
    own_second_rotation = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)

    def renew_to(token: str) -> None:
        instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
        instance.session.responses = iter([StubResponse({"jwToken": token})])
        instance._playback_session()

    # This instance's first renewal persists its rotation.
    renew_to(own_first_rotation)
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == own_first_rotation

    # A peer instance of the same pairing renews and stores first; this
    # instance's next renewal is skipped, and the peer's token stays on disk.
    peer_state = json.loads(session_file.read_text(encoding="utf-8"))
    peer_state["jwToken"] = peer_rotation
    session_file.write_text(json.dumps(peer_state), encoding="utf-8")
    renew_to(own_second_rotation)
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == peer_rotation

    # The baseline is re-based to the peer's rotation. A renewal expiring
    # sooner than the peer's token must not overwrite it — the shorter
    # credential would burn the peer's remaining validity.
    renew_to(own_first_rotation)
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == peer_rotation

    # A renewal that outlives the peer's rotation persists again.
    renew_to(own_second_rotation)
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == own_second_rotation


def test_the_licence_request_carries_a_timeout() -> None:
    # #170: every other Stan call has one; a licence host that hangs would
    # stall an unattended batch forever without it.
    response = StubResponse({"license": base64.b64encode(b"signed").decode()})
    instance = service("7777", [response])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={"playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com", "customData": "x"}}},
    )
    track = Video(url="https://stream.example.test/video", language="en")

    instance.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert instance.session.calls[0][2]["timeout"] == REQUEST_TIMEOUT_SECONDS


def test_the_tv_stream_lease_receives_the_captured_common_access_token(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {"videoUrl": "https://stream.stan.video/example/manifest.mpd", "format": "dash"},
    }
    instance = service(
        "7777",
        [
            StubResponse(program),
            StubResponse(playback, headers={"common-access-token": "captured-cat"}),
        ],
    )
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(device_id="paired-client")
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("7777", STAN, "Example", data={})
    lease_kwargs: list[dict[str, object]] = []

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            lease_kwargs.append(dict(kwargs))

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())

    instance.get_tracks(title)

    (kwargs,) = lease_kwargs
    assert kwargs["app_name"] == "Stan-AndroidTV"
    assert kwargs["common_access_token"] == "captured-cat"


def test_the_common_access_token_lookup_survives_mixed_case_header_names(monkeypatch: Any) -> None:
    # A non-requests transport can spell the header "Common-Access-Token";
    # the capture normalizes names so the lookup does not depend on the
    # transport's casing.
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {"videoUrl": "https://stream.stan.video/example/manifest.mpd", "format": "dash"},
    }
    instance = service(
        "7777",
        [
            StubResponse(program),
            StubResponse(playback, headers={"Common-Access-Token": "mixed-case-cat"}),
        ],
    )
    instance._auth.replace_snapshot(paired=True)
    instance._auth.replace_snapshot(device_id="paired-client")
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("7777", STAN, "Example", data={})
    lease_kwargs: list[dict[str, object]] = []

    class DummyLease:
        def __init__(self, *args: object, **kwargs: object) -> None:
            lease_kwargs.append(dict(kwargs))

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())

    instance.get_tracks(title)

    (kwargs,) = lease_kwargs
    assert kwargs["common_access_token"] == "mixed-case-cat"


def test_a_failed_pairing_store_rejects_adoption(monkeypatch: Any, tmp_path: Path) -> None:
    paired_token = encoded_session(int(time.time()) + 3600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    def failing_mkstemp(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("tempfile.mkstemp", failing_mkstemp)

    with pytest.raises(OSError, match="could not persist the approved session"):
        instance.authenticate(None, None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token != paired_token


def test_a_failed_renewal_store_does_not_strand_the_renewed_token(monkeypatch: Any, tmp_path: Path) -> None:
    # #169: the expired-restore path renews before adopting; a store error
    # after the renewal must not strand the just-renewed token either.
    expired = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
            StubResponse(login_endpoints()),
        ],
    )

    def failing_store(path: Path, state: JsonObject) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files, "_write_private_json", failing_store)

    instance.authenticate(None, None)

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == renewed


def test_a_failed_endpoint_load_still_persists_the_paired_session(monkeypatch: Any, tmp_path: Path) -> None:
    # A configuration outage during adoption must not leave the approved
    # session unpersisted.
    paired_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )
    loads: list[int] = []
    real_load = instance._load_endpoints

    def load_endpoints() -> None:
        if loads:
            raise ValueError("configuration outage")
        loads.append(1)
        real_load()

    monkeypatch.setattr(instance, "_load_endpoints", load_endpoints)

    with pytest.raises(ValueError, match="configuration outage"):
        instance.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired_token
    assert stored["profileId"] == "approved-profile"


def test_a_failed_endpoint_load_during_restore_still_persists_the_renewed_token(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # A caller that has not preloaded the endpoint groups (the rejected-session
    # repair) renews, then adopts, then persists. An endpoint outage at
    # adoption must not lose the just-renewed token: the login service already
    # accepted the renewal.
    expired = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
        ],
    )
    loads: list[int] = []
    real_load = instance._load_endpoints

    def load_endpoints() -> None:
        if loads:
            raise ValueError("configuration outage")
        loads.append(1)
        real_load()

    monkeypatch.setattr(instance, "_load_endpoints", load_endpoints)

    state = instance._auth.read_session_state()
    assert state is not None
    instance._auth.persisted_state = dict(state)
    with pytest.raises(ValueError, match="configuration outage"):
        instance._auth.adopt_or_renew_paired_session(state)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == renewed


def test_renewal_persistence_recovers_without_a_baseline(tmp_path: Path) -> None:
    paired_token = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": second_renewed}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )
    instance.authenticate(None, None)
    session_file.unlink()
    instance._auth.persisted_state = None

    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    assert instance._playback_session() == second_renewed
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == second_renewed


def test_a_missing_session_file_after_a_baseline_skips_persistence_without_crashing(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # The file can vanish between authentication and a heartbeat renewal;
    # persistence must skip, never abort the renewal with an AttributeError.
    stored = encoded_session(int(time.time()) + 3600)
    renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    session_file.unlink()
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": renewed})])

    # Before the fix this raised AttributeError from current.get on None.
    assert instance._playback_session() == renewed


def test_recovery_never_overwrites_an_unverifiable_existing_file(tmp_path: Path) -> None:
    # A file the reader rejects (unsafe permissions here) may belong to
    # another pairing; without a baseline, recovery must not replace it.
    paired_token = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": second_renewed}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )
    instance.authenticate(None, None)
    instance._auth.persisted_state = None
    session_file.write_text(
        json.dumps({"jwToken": "other-pairing", "profileId": "p", "clientId": "c", "deviceID": "d"})
    )
    session_file.chmod(0o644)

    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    with pytest.raises(UnsafeSessionFileError):
        instance._playback_session()
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == "other-pairing"


def test_recovery_honours_the_in_memory_identity_guard(monkeypatch: Any, tmp_path: Path) -> None:
    # A cookie re-authentication that lands during a recovery renewal must
    # leave the outgoing paired session unwritten.
    paired_token = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": second_renewed}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    instance.authenticate(None, None)
    session_file.unlink()
    instance._auth.persisted_state = None
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    original_renew = auth_module.renew_paired_token

    def renew_then_reauthenticate(session: Any, url: str, device: Any, jw_token: str, profile_id: str) -> str:
        result = original_renew(session, url, device, jw_token, profile_id)
        with instance._auth.lock:
            instance._auth.replace_snapshot(paired=False)
            instance._auth.replace_snapshot(playback_token="web-exchanged-token")
        return result

    monkeypatch.setattr(auth_module, "renew_paired_token", renew_then_reauthenticate)
    # The identity switch aborts the stale renewal before any store; the
    # recovery write is never reached either.
    with pytest.raises(ValueError, match="session changed during renewal"):
        instance._playback_session()
    assert not session_file.exists()


def test_recovery_defers_when_session_coordination_storage_is_unavailable(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    # Rotating again without the process lock can invalidate the session a
    # concurrent run is using, so a failed lock open must defer the renewal.
    paired_token = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 10800)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": second_renewed}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    def failing_store(path: Path, state: JsonObject) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files, "_write_private_json", failing_store)
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)

    def failing_open(*args: object, **kwargs: object) -> int:
        raise OSError("still full")

    monkeypatch.setattr(session_files.os, "open", failing_open)

    with pytest.raises(RenewalDeferred, match="coordination is unavailable"):
        instance._playback_session()


def test_a_crashed_recovery_write_leaves_no_truncated_file(monkeypatch: Any, tmp_path: Path) -> None:
    # A write that dies mid-serialization must not leave a partial file at
    # the final path: an existing path would block every later recovery.
    paired_token = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": second_renewed}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    instance.authenticate(None, None)
    session_file.unlink()
    instance._auth.persisted_state = None
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)

    def exploding_dumps(*args: object, **kwargs: object) -> None:
        raise OSError("device out of space")

    monkeypatch.setattr("downstream.services._common.session_files.json.dumps", exploding_dumps)
    assert instance._playback_session() == second_renewed
    # No truncated file may remain at the final path: the temporary is
    # unlinked and the final path is only ever linked from a complete write.
    assert not session_file.exists()


def test_a_renewal_does_not_clobber_a_newer_pairing_written_mid_flight(monkeypatch: Any, tmp_path: Path) -> None:
    # Another process can land a different pairing between our read and our
    # write; a renewal during the expired-restore may not overwrite it.
    stored = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
            StubResponse(login_endpoints()),
        ],
    )
    original_renew = auth_module.renew_paired_token

    def renew_then_foreign_pairing(session: Any, url: str, device: Any, jw_token: str, profile_id: str) -> str:
        result = original_renew(session, url, device, jw_token, profile_id)
        write_paired_state(session_file, encoded_session(int(time.time()) + 10800))
        state_text = session_file.read_text(encoding="utf-8").replace('"paired-client"', '"foreign-client"')
        session_file.write_text(state_text, encoding="utf-8")
        return result

    monkeypatch.setattr(auth_module, "renew_paired_token", renew_then_foreign_pairing)

    # The foreign pairing written mid-renewal stays on disk.
    instance.authenticate(None, None)
    assert instance._auth.snapshot.paired is True
    assert json.loads(session_file.read_text(encoding="utf-8"))["clientId"] == "foreign-client"


def test_a_failed_session_store_does_not_leak_the_descriptor(monkeypatch: Any, tmp_path: Path) -> None:
    # A failed fchmod in the raw store must close the mkstemp descriptor;
    # repeated failures must not exhaust file descriptors.
    stored = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
            StubResponse(login_endpoints()),
        ],
    )
    captured_fds: list[int] = []
    real_mkstemp = tempfile.mkstemp

    def capturing_mkstemp(*args: object, **kwargs: object) -> tuple[int, object]:
        fd, path = real_mkstemp(*args, **kwargs)  # type: ignore[arg-types]
        captured_fds.append(fd)
        return fd, path

    def failing_fchmod(*_args: object, **_kwargs: object) -> None:
        raise OSError("fchmod denied")

    monkeypatch.setattr(tempfile, "mkstemp", capturing_mkstemp)
    monkeypatch.setattr(auth_module.os, "fchmod", failing_fchmod)

    instance.authenticate(None, None)

    import os as os_module

    assert captured_fds, "mkstemp must have run"
    for fd in captured_fds:
        with pytest.raises(OSError):
            os_module.fstat(fd)


def test_the_store_warning_names_the_recovery_path_for_a_first_pairing(
    monkeypatch: Any, tmp_path: Path, caplog: Any
) -> None:
    # When no previous session file exists, "the next run restores the
    # previous state" is false: the run must re-pair. The warning says so.
    paired_token = encoded_session(int(time.time()) + 3600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    def failing_mkstemp(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("tempfile.mkstemp", failing_mkstemp)

    import logging as logging_module

    with caplog.at_level(logging_module.WARNING, logger="STAN"):
        with pytest.raises(OSError, match="could not persist the approved session"):
            instance.authenticate(None, None)

    assert "re-pair" in caplog.text or "re-pairs" in caplog.text
    assert instance._auth.snapshot.paired is False


def test_a_fresh_pairing_replaces_a_rejected_session_file(monkeypatch: Any, tmp_path: Path) -> None:
    # A malformed session file is why the pairing ran at all;
    # the fresh pairing must replace it instead of being blocked forever.
    paired_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text("{not json", encoding="utf-8")
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    instance.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired_token
    assert session_file.stat().st_mode & 0o777 == 0o600


def test_a_fresh_pairing_does_not_clobber_a_valid_file_appearing_mid_flight(tmp_path: Path) -> None:
    # The rejected file may be replaced by a concurrent process's VALID
    # pairing before our write lands; that file wins.
    paired_token = encoded_session(int(time.time()) + 3600)
    foreign_token = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text("{not json", encoding="utf-8")
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )

    def approve_after_foreign_pairing(*_args: object, **_kwargs: object) -> JsonObject:
        # A concurrent process installs a valid pairing over the rejected file.
        write_paired_state(session_file, foreign_token)
        return {"jwToken": paired_token, "profileId": "approved-profile"}

    instance.wait_for_approval = approve_after_foreign_pairing  # type: ignore[method-assign]

    with pytest.raises(OSError, match="could not persist the approved session"):
        instance.authenticate(None, None)

    foreign = json.loads(session_file.read_text(encoding="utf-8"))
    assert foreign["clientId"] == "paired-client"
    assert foreign["jwToken"] == foreign_token
    assert instance._auth.snapshot.paired is False


def test_the_first_pairing_persists_without_hard_link_support(monkeypatch: Any, tmp_path: Path) -> None:
    # FAT-style filesystems reject hard links even when creation and rename
    # work; the first pairing must still persist through the fallback.
    paired_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    def unsupported_link(*args: object, **kwargs: object) -> None:
        raise OSError("Operation not supported")

    monkeypatch.setattr(auth_module.os, "link", unsupported_link)

    instance.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired_token


def test_a_foreign_pairing_that_wins_the_link_is_preserved(monkeypatch: Any, tmp_path: Path) -> None:
    paired_token = encoded_session(int(time.time()) + 3600)
    foreign_token = encoded_session(int(time.time()) + 1800)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    def link_publishes_foreign_first(source: object, destination: object) -> None:
        foreign = {
            "jwToken": foreign_token,
            "profileId": "foreign-profile",
            "clientId": "foreign-client",
            "deviceID": "foreign-device",
        }
        session_file.write_text(json.dumps(foreign), encoding="utf-8")
        session_file.chmod(0o600)
        raise FileExistsError("concurrent publish")

    monkeypatch.setattr(auth_module.os, "link", link_publishes_foreign_first)

    with pytest.raises(OSError, match="could not persist the approved session"):
        instance.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["clientId"] == "foreign-client"
    assert stored["jwToken"] == foreign_token
    assert instance._auth.snapshot.paired is False


def test_recovery_skips_persistence_without_hard_link_support(monkeypatch: Any, tmp_path: Path) -> None:
    # Baseline-free recovery is best-effort: on a filesystem that rejects
    # hard links it must skip rather than replace an unverified target —
    # os.replace is not no-clobber, and the in-process lock cannot see
    # another process publishing in the gap.
    paired_token = encoded_session(int(time.time()) + 3600)
    second_renewed = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": second_renewed}),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )

    def unsupported_link(*args: object, **kwargs: object) -> None:
        raise OSError("Operation not supported")

    monkeypatch.setattr(auth_module.os, "link", unsupported_link)

    instance.authenticate(None, None)
    session_file.unlink()
    instance._auth.persisted_state = None
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)

    # The renewal plays on the in-memory token; persistence skips because
    # no no-clobber publication exists on this filesystem.
    assert instance._playback_session() == second_renewed
    assert not session_file.exists()


def test_a_repair_pairing_persists_over_a_rejected_file_with_a_retained_baseline(
    monkeypatch: Any, tmp_path: Path
) -> None:
    # After a successful authentication, the file corrupts; the next
    # authenticate pairs afresh, and that pairing must persist even though
    # this instance still holds the earlier baseline.
    first_token = encoded_session(int(time.time()) + 3600)
    paired_token = encoded_session(int(time.time()) + 5400)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, first_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    assert instance._auth.snapshot.playback_token == first_token
    # The session file corrupts between runs.
    session_file.write_text("{not json", encoding="utf-8")

    repair = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    repair.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "approved-profile",
        }
    )
    repair._auth.persisted_state = dict(instance._auth.persisted_state or {"baseline": "retained"})

    repair.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired_token
    assert stored["profileId"] == "approved-profile"


def test_a_pairing_after_a_refused_renewal_replaces_the_dead_session_file(monkeypatch: Any, tmp_path: Path) -> None:
    # The stored session is structurally valid but the login service refuses
    # its renewal: authenticate pairs afresh, and that pairing must replace
    # the dead token on disk instead of being blocked by its readability.
    dead_token = encoded_session(int(time.time()) - 10)
    paired_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, dead_token)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "paired-profile",
        }
    )

    # The refused renewal falls back to pairing; the pairing must persist.
    instance.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired_token


def test_a_pairing_does_not_replace_a_peers_rotation_of_the_refused_session(monkeypatch: Any, tmp_path: Path) -> None:
    # A peer may install a renewed rotation of the refused session in the
    # gap between the store's entry check and the link: the re-verify must
    # refuse to replace it with the fresh pairing.
    dead_token = encoded_session(int(time.time()) - 10)
    peer_rotation = encoded_session(int(time.time()) + 10800)
    paired_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, dead_token)
    # The file goes unreadable before the store's entry check, so the
    # pairing reaches publication; the rotation lands during it.
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    instance.wait_for_approval = (  # type: ignore[method-assign]
        lambda message, check, timeout, interval=3.0, **_kwargs: {
            "jwToken": paired_token,
            "profileId": "paired-profile",
        }
    )

    def link_installs_peer_rotation_first(source: object, destination: object) -> None:
        session_file.write_text(
            json.dumps(
                {
                    "jwToken": peer_rotation,
                    "profileId": "paired-profile",
                    "clientId": "paired-client",
                    "deviceID": "paired-device",
                }
            ),
            encoding="utf-8",
        )
        session_file.chmod(0o600)
        raise FileExistsError("concurrent rotation")

    monkeypatch.setattr(auth_module.os, "link", link_installs_peer_rotation_first)
    # The first two reads (authenticate, before and after the endpoint fetch
    # that releases the lock) see the dead session so the renewal is refused;
    # the third marks the dead session rejected on disk; the fourth (the
    # store's entry check) sees corruption so the pairing reaches publication;
    # the fifth (the re-verify) sees the peer rotation.
    original_read = instance._auth.read_session_state
    reads: list[int] = []

    def staged_read() -> JsonObject | None:
        reads.append(1)
        if len(reads) == 4:
            session_file.write_text("{not json", encoding="utf-8")
            return None
        return original_read()

    instance._auth.read_session_state = staged_read  # type: ignore[method-assign]

    with pytest.raises(OSError, match="could not persist the approved session"):
        instance.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == peer_rotation
    assert instance._auth.snapshot.paired is False


def test_retry_logs_do_not_carry_the_session_token(retry_log_messages) -> None:
    messages = retry_log_messages(
        FILTER_NAME, "GET", "https://api.example.test/streams?jwToken=fake-stan-token&programId=1234"
    )

    assert any("/streams" in message for message in messages)
    assert not any("fake-stan-token" in message for message in messages)


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    instance = service("https://www.stan.com.au/watch/example", [])
    instance.session = requests.Session()
    instance._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        instance._auth.pair_interactively()

    assert provider_requests == []


def test_an_expired_cookie_export_pairs_when_a_session_file_is_configured(tmp_path: Path, monkeypatch: Any) -> None:
    instance = paired_service(tmp_path, [])
    pairings: list[str] = []
    monkeypatch.setattr(instance._auth, "pair_interactively", lambda: pairings.append("started"))

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) - 1)), None)

    assert pairings == ["started"]
    assert instance.session.calls == []


def test_pairing_without_a_session_file_stops_before_any_request(monkeypatch: Any) -> None:
    instance = service("51543", [])
    pairings: list[str] = []
    monkeypatch.setattr(instance._auth, "pair_interactively", lambda: pairings.append("started"))

    with pytest.raises(ValueError, match=r"services\.STAN\.session_file"):
        instance.authenticate(None, None)

    assert pairings == []
    assert instance.session.calls == []


class RetryExhaustedSession(StubSession):
    def __init__(self) -> None:
        super().__init__([])

    def request(self, method: str, url: str, **kwargs: Any) -> StubResponse:
        self.calls.append((method, url, kwargs))
        raise requests.exceptions.RetryError("too many 503 error responses")


def test_paired_renewal_reports_exhausted_retries_as_a_transient_failure() -> None:
    with pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as error:
        renew_paired_token(
            RetryExhaustedSession(),
            "https://api.stan.com.au/login/v1",
            {"appName": "Stan-AndroidTV", "timezone": "Australia/Melbourne"},
            "token",
            "profile",
        )
    assert not isinstance(error.value, SessionDeniedError)


def test_pairing_start_reports_exhausted_retries_as_a_value_error() -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._session = RetryExhaustedSession()
    with pytest.raises(ProviderUnavailableError, match="temporarily unavailable"):
        pairing.start()


def test_a_rejected_session_file_is_named_in_one_warning(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(json.dumps({"jwToken": "incomplete"}), encoding="utf-8")
    session_file.chmod(0o600)
    instance = paired_service(tmp_path, [])
    monkeypatch.setattr(instance._auth, "pair_interactively", lambda: None)

    with caplog.at_level(logging.WARNING, logger="STAN"):
        instance.authenticate(None, None)

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(session_file) in warnings[0]


def test_a_missing_session_file_logs_no_warning(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    instance = paired_service(tmp_path, [])
    monkeypatch.setattr(instance._auth, "pair_interactively", lambda: None)

    with caplog.at_level(logging.WARNING, logger="STAN"):
        instance.authenticate(None, None)

    assert not [record for record in caplog.records if record.levelno == logging.WARNING]


def test_a_first_pairing_is_flushed_to_disk_before_it_is_linked_into_place(monkeypatch: Any, tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(tmp_path, [])
    events: list[tuple[str, int]] = []
    real_fsync, real_link = auth_module.os.fsync, auth_module.os.link

    def recording_fsync(descriptor: int) -> None:
        events.append(("fsync", auth_module.os.fstat(descriptor).st_size))
        real_fsync(descriptor)

    def recording_link(source: str, destination: object) -> None:
        events.append(("link", Path(source).stat().st_size))
        real_link(source, destination)

    monkeypatch.setattr(auth_module.os, "fsync", recording_fsync)
    monkeypatch.setattr(auth_module.os, "link", recording_link)
    state: JsonObject = {
        "jwToken": encoded_session(int(time.time()) + 3600),
        "profileId": "approved-profile",
        "clientId": "paired-client",
        "deviceID": "paired-device",
    }

    instance._auth.store_session_state_locked(state, replace_rejected=True)

    written = session_file.stat().st_size
    assert events[:2] == [("fsync", written), ("link", written)]


@pytest.mark.parametrize(
    "url",
    ["http://license.example.test/widevine", "https://user:secret@license.example.test/widevine", "https:///path"],
)
def test_secure_url_rejects_plain_http_credentialed_and_hostless_urls(url: str) -> None:
    with pytest.raises(ValueError, match="invalid license URL"):
        STAN._secure_url(url, "license")


def test_secure_url_accepts_an_https_url() -> None:
    assert STAN._secure_url("https://license.example.test/widevine", "license") == (
        "https://license.example.test/widevine"
    )


def test_search_yields_programme_results() -> None:
    instance = service(
        "yellowstone",
        [
            StubResponse(
                {
                    "entries": [
                        {"id": "51543", "title": "Yellowstone", "description": "Ranch drama", "programType": "series"},
                        {"id": "7777", "title": "Example", "description": None},
                    ]
                }
            )
        ],
    )

    results = list(instance.search())

    assert [(result.id, result.title, result.description, result.label) for result in results] == [
        ("51543", "Yellowstone", "Ranch drama", "series"),
        ("7777", "Example", None, None),
    ]
    assert results[0].url == "https://app.stan.com.au/programs/51543"
    assert instance.session.calls[0][1] == "https://api.stan.com.au/search/v12/search"
    assert instance.session.calls[0][2]["params"] == {"q": "yellowstone"}


def test_search_emits_only_ids_that_open_their_programme() -> None:
    instance = service(
        "example",
        [StubResponse({"entries": [{"id": "program-7777", "title": "Example"}, {"id": "7777", "title": "Example"}]})],
    )

    results = list(instance.search())

    assert [result.id for result in results] == ["7777"]
    for result in results:
        movie = {"id": "7777", "title": "Example", "programType": "movie", "releaseYear": 2025, "audioTracks": []}
        assert isinstance(service(str(result.id), [StubResponse(movie)]).get_titles(), Movies)


def test_search_emits_the_bare_programme_id_for_a_url_shaped_id() -> None:
    instance = service(
        "example",
        [StubResponse({"entries": [{"id": "https://play.stan.com.au/programs/7777/play", "title": "Example"}]})],
    )

    [result] = instance.search()

    assert (result.id, result.url) == ("7777", "https://app.stan.com.au/programs/7777")


def test_audio_language_uses_the_main_track_only() -> None:
    data: JsonObject = {
        "audioTracks": [
            {"type": "description", "language": {"iso": "en"}},
            {"type": "main", "language": {"iso": "fr"}},
        ]
    }

    assert STAN._audio_language(data) == "fr"
    assert STAN._audio_language({"audioTracks": [{"type": "description", "language": {"iso": "en"}}]}) is None
    assert STAN._audio_language({}) is None


def manifest_with(track: Video) -> object:
    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks(track)

    return DummyManifest()


def stan_media() -> JsonObject:
    return {"format": "dash", "videoUrl": "https://stream.stan.video/example/manifest.mpd"}


def test_tracks_take_the_title_language_from_the_main_audio_track(monkeypatch: Any) -> None:
    video = Video(url="https://stream.stan.video/example/video.mp4", language="fr", is_original_lang=True)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: manifest_with(video))
    instance = service("7777", [])
    title = Movie("7777", STAN, "Example", data={"audioTracks": [{"type": "main", "language": {"iso": "fr"}}]})

    tracks = instance._load_tracks(title, stan_media())

    assert str(title.language) == "fr"
    assert list(tracks) == [video]
    assert video.is_original_lang is True
    assert video.data["stan_playback"]["format"] == "dash"


class NotWidevine:
    """The PlayReady protection the manifest names: any DRM that a Widevine CDM cannot license."""


def tracks_manifest(*tracks: Any) -> object:
    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks(*tracks)

    return DummyManifest()


def test_a_widevine_stream_the_manifest_calls_playready_is_licensed_by_the_reply_key_id(monkeypatch: Any) -> None:
    # Live, 2026-11-19: the reply names the Widevine licence proxy and a key ID, while the manifest lists
    # generic CENC and PlayReady protection only. The parsed tracks carry no protection; the downloader then finds
    # PlayReady alone.
    key_id = UUID("12345678-1234-5678-1234-567812345678")
    video = Video(url="https://stream.stan.video/example/video.mp4", language="en")
    audio = Audio(url="https://stream.stan.video/example/audio.mp4", language="en")
    other = Video(url="https://stream.stan.video/example/other.mp4", language="en", drm=[NotWidevine()])
    subtitle = Subtitle(url="https://stream.stan.video/example/en.vtt", language="en", codec=Subtitle.Codec.WebVTT)
    monkeypatch.setattr(
        stan_module.DASH, "from_url", lambda *args, **kwargs: tracks_manifest(video, audio, other, subtitle)
    )
    instance = service("7777", [])
    media = {**stan_media(), "drm": {"licenseServerUrl": "https://lic.example.test/widevine", "keyId": key_id.hex}}

    instance._load_tracks(Movie("7777", STAN, "Example", data={}), media)

    for track in (video, audio, other):
        assert [type(drm) for drm in track.drm] == [Widevine]
        assert track.drm[0].kid == key_id
        assert track.drm[0].pssh.system_id == PSSH.SystemId.Widevine and track.drm[0].pssh.key_ids == [key_id]
    assert not subtitle.drm  # only video and audio are protected


def test_a_reply_without_a_key_id_leaves_the_tracks_as_the_manifest_gave_them(monkeypatch: Any) -> None:
    video = Video(url="https://stream.stan.video/example/video.mp4", language="en")
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: tracks_manifest(video))
    instance = service("7777", [])

    instance._load_tracks(Movie("7777", STAN, "Example", data={}), stan_media())
    instance._load_tracks(Movie("7777", STAN, "Example", data={}), {**stan_media(), "drm": {"customData": "x"}})

    assert not video.drm


def test_protection_the_manifest_names_for_the_loaded_cdm_is_kept(monkeypatch: Any) -> None:
    key_id = UUID("12345678-1234-5678-1234-567812345678")
    named = Widevine(pssh=PSSH.new(PSSH.SystemId.Widevine, key_ids=[key_id]), kid=key_id)
    widevine = Video(url="https://stream.stan.video/example/video.mp4", language="en", drm=[named])
    playready = Video(url="https://stream.stan.video/example/other.mp4", language="en", drm=[other := NotWidevine()])
    media = {**stan_media(), "drm": {"keyId": "ffffffffffffffffffffffffffffffff"}}
    instance = service("7777", [])

    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: tracks_manifest(widevine))
    instance._load_tracks(Movie("7777", STAN, "Example", data={}), media)
    assert widevine.drm == [named]  # the manifest's own Widevine protection stands
    # and a key ID that is not usable is not read when no track needs it
    instance._load_tracks(Movie("7777", STAN, "Example", data={}), {**stan_media(), "drm": {"keyId": None}})
    assert widevine.drm == [named]

    instance.drm_system = "playready"  # a PlayReady CDM: the manifest's protection is the one to license
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: tracks_manifest(playready))
    instance._load_tracks(Movie("7777", STAN, "Example", data={}), media)
    assert playready.drm == [other]


@pytest.mark.parametrize("drm", [{"keyId": ""}, {"keyId": "not-a-key-id"}, {"keyId": 7}, {"keyId": None}])
def test_a_widevine_stream_whose_key_id_is_unusable_is_refused(monkeypatch: Any, drm: JsonObject) -> None:
    video = Video(url="https://stream.stan.video/example/video.mp4", language="en")
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: tracks_manifest(video))

    with pytest.raises(ValueError, match="DRM key ID"):
        service("7777", [])._load_tracks(Movie("7777", STAN, "Example", data={}), {**stan_media(), "drm": drm})


def test_tracks_without_a_known_language_are_not_marked_original(monkeypatch: Any) -> None:
    video = Video(url="https://stream.stan.video/example/video.mp4", language="en", is_original_lang=True)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: manifest_with(video))
    instance = service("7777", [])
    title = Movie("7777", STAN, "Example", data={})

    instance._load_tracks(title, stan_media())

    assert title.language is None
    assert video.is_original_lang is False


def test_a_raw_licence_response_is_returned_unchanged() -> None:
    instance = service(
        "7777",
        [StubResponse(None, content=b"raw-licence-bytes", content_type="application/octet-stream")],
    )
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={"playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com/widevine", "customData": "x"}}},
    )
    track = Video(url="https://stream.example.test/video", language="en")

    assert instance.get_widevine_license(challenge=b"challenge", title=title, track=track) == b"raw-licence-bytes"


@pytest.mark.parametrize(
    ("method", "drm_system", "content", "content_type"),
    [
        ("get_widevine_license", "Widevine", b"", "application/octet-stream"),
        ("get_playready_license", "PlayReady", b"", "text/xml; charset=utf-8"),
        ("get_playready_license", "PlayReady", b" \r\n\t", "text/xml; charset=utf-8"),
    ],
)
def test_an_empty_licence_response_names_the_drm_system(
    method: str, drm_system: str, content: bytes, content_type: str
) -> None:
    instance = service("7777", [StubResponse(None, content=content, content_type=content_type)])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={"playback": {"drm": {"licenseServerUrl": "https://lic.drmtoday.com/x", "customData": "x"}}},
    )
    track = Video(url="https://stream.example.test/video", language="en")

    with pytest.raises(ValueError, match=rf"Stan {drm_system} license request failed: empty licence response"):
        getattr(instance, method)(challenge=b"challenge", title=title, track=track)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@api.stan.com.au/programs/1.json",
        "https://user@api.stan.com.au/programs/1.json",
        "http://api.stan.com.au/programs/1.json",
        "https://api.stan.com.au.example.test/programs/1.json",
    ],
)
def test_provider_urls_reject_credentials_plain_http_and_other_hosts(url: str) -> None:
    instance = service("1", [])

    with pytest.raises(ValueError, match="invalid provider URL"):
        instance._request_json("GET", url)
    with pytest.raises(ValueError, match="invalid login endpoint"):
        DevicePairing(StubSession([]), url, {"appName": "Stan-AndroidTV"})
    assert instance.session.calls == []


def test_pairing_rejects_a_credentialed_activation_url() -> None:
    pairing = DevicePairing(StubSession([]), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._session = StubSession(
        [
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://user:secret@api.stan.com.au/login/v1/activation-codes/"}),
        ]
    )

    with pytest.raises(ValueError, match="invalid activation URL"):
        pairing.start()


def series_root(seasons: list[dict[str, object]]) -> dict[str, object]:
    return {"id": "51543", "title": "Yellowstone", "programType": "series", "seasons": seasons}


SEASON_URL = "https://api.stan.com.au/programs/v1/legacy/seasons/1"


def test_catalogue_rejects_repeated_season_pagination() -> None:
    instance = service(
        "51543",
        [
            StubResponse(series_root([{"seasonNumber": 1, "url": SEASON_URL}])),
            StubResponse({"entries": [], "next": SEASON_URL}),
        ],
    )

    with pytest.raises(ValueError, match="repeated season pagination"):
        instance.get_titles()
    assert len(instance.session.calls) == 2


def test_catalogue_skips_non_episode_entries_and_rejects_an_empty_series() -> None:
    instance = service(
        "51543",
        [
            StubResponse(series_root([{"seasonNumber": 1, "url": SEASON_URL}])),
            StubResponse({"entries": [{"id": "1", "title": "Trailer", "programType": "clip"}]}),
        ],
    )

    with pytest.raises(ValueError, match="no available episodes"):
        instance.get_titles()


def test_catalogue_rejects_an_unsupported_programme_type() -> None:
    instance = service("51543", [StubResponse({"id": "51543", "programType": "event"})])

    with pytest.raises(ValueError, match="unsupported programme type event"):
        instance.get_titles()


@pytest.mark.parametrize(
    "title",
    [
        "51543",
        "https://play.stan.com.au/programs/51543",
        "https://app.stan.com.au/programs/51543/play",
        "https://app.stan.com.au/programs/51543/play/?resume=1",
        "HTTPS://APP.STAN.COM.AU/programs/51543/",
    ],
)
def test_title_input_accepts_programme_and_play_url_shapes(title: str) -> None:
    match = STAN.TITLE_RE.fullmatch(title)

    assert match is not None
    assert match.group("id") == "51543"


@pytest.mark.parametrize(
    "title",
    ["https://www.stan.com.au/programs/51543", "https://app.stan.com.au/watch/51543", "51543/episodes", "yellowstone"],
)
def test_title_input_rejects_other_url_shapes(title: str) -> None:
    instance = service(title, [])

    with pytest.raises(ValueError, match="numeric Stan program ID"):
        instance.get_titles()
    assert instance.session.calls == []


def test_profile_selection_falls_back_to_the_first_profile_without_a_primary() -> None:
    profiles = [
        {"id": "first-profile", "userId": "first-user", "isPrimary": False},
        {"id": "second-profile", "userId": "second-user"},
    ]

    assert auth_module._select_account_profile(profiles) == ("first-user", "first-profile")
    assert auth_module._select_account_profile(profiles, "second-profile") == ("second-user", "second-profile")
    with pytest.raises(ValueError, match="no account profiles"):
        auth_module._select_account_profile([])


def test_paired_renewal_rejects_an_already_expired_renewed_token(tmp_path: Path) -> None:
    stored = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, stored)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    instance._auth.replace_snapshot(playback_token_expiry=time.time() - 1)
    instance.session.responses = iter([StubResponse({"jwToken": encoded_session(int(time.time()) + 30)})])

    with pytest.raises(ValueError, match="renewal returned an already expired token"):
        instance._playback_session()

    assert instance._auth.snapshot.playback_token == stored
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == stored


def test_tracks_reject_a_non_dash_manifest() -> None:
    instance = service("7777", [])
    title = Movie("7777", STAN, "Example", data={})

    with pytest.raises(ValueError, match="unsupported manifest format"):
        instance._load_tracks(title, {"format": "hls", "videoUrl": "https://stream.stan.video/example.m3u8"})


def test_tracks_reject_a_non_sdr_range_before_any_request() -> None:
    instance = service("7777", [])

    with pytest.raises(ValueError, match="SDR video only"):
        instance._get_tracks_variant(Movie("7777", STAN, "Example"), Video.Codec.AVC, Video.Range.HDR10)
    assert instance.session.calls == []


def test_nested_widevine_metadata_without_key_ids_is_rejected() -> None:
    inner = PSSH.new(PSSH.SystemId.Widevine, init_data=b"\x22\x04test")
    outer = PSSH.new(PSSH.SystemId.Widevine, init_data=inner.dump())
    manifest = Element("MPD")
    pssh = SubElement(SubElement(manifest, "ContentProtection"), "{urn:mpeg:cenc:2013}pssh")
    pssh.text = outer.dumps()

    with pytest.raises(ValueError, match="invalid nested DRM metadata"):
        STAN._unwrap_nested_widevine_pssh(manifest)


class FailingSession(StubSession):
    def __init__(self, error: Exception) -> None:
        super().__init__([])
        self.error = error

    def request(self, method: str, url: str, **kwargs: Any) -> StubResponse:
        self.calls.append((method, url, kwargs))
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.RetryError("too many 503 error responses"),
        requests.exceptions.ReadTimeout("read timed out"),
        requests.exceptions.ConnectionError("connection reset"),
    ],
)
def test_pairing_poll_keeps_waiting_through_a_transient_network_failure(error: Exception) -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._session = FailingSession(error)
    pairing._poll_url = "https://api.stan.com.au/login/v1/activation-codes/?code=x"

    assert pairing.poll() is None


@pytest.mark.parametrize("error_type", [requests.exceptions.SSLError, requests.exceptions.ProxyError])
def test_pairing_poll_stops_on_a_tls_or_proxy_failure_without_the_url(error_type: type[Exception]) -> None:
    pairing = DevicePairing(requests.Session(), "https://api.stan.com.au/login/v1", {"appName": "Stan-AndroidTV"})
    pairing._session = FailingSession(error_type("failed for /activation-codes/?code=fake-code"))
    pairing._poll_url = "https://api.stan.com.au/login/v1/activation-codes/?code=fake-code"

    with pytest.raises(ProviderTransportError, match="Stan network request failed") as raised:
        pairing.poll()

    assert "fake-code" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_a_first_pairing_syncs_its_directory_after_it_is_linked(monkeypatch: Any, tmp_path: Path) -> None:
    import stat

    instance = paired_service(tmp_path, [])
    events: list[str] = []
    real_fsync, real_link = auth_module.os.fsync, auth_module.os.link

    def recording_fsync(descriptor: int) -> None:
        events.append("directory" if stat.S_ISDIR(auth_module.os.fstat(descriptor).st_mode) else "file")
        real_fsync(descriptor)

    def recording_link(source: str, destination: object) -> None:
        events.append("link")
        real_link(source, destination)

    monkeypatch.setattr(auth_module.os, "fsync", recording_fsync)
    monkeypatch.setattr(auth_module.os, "link", recording_link)
    state: JsonObject = {
        "jwToken": encoded_session(int(time.time()) + 3600),
        "profileId": "approved-profile",
        "clientId": "paired-client",
        "deviceID": "paired-device",
    }

    instance._auth.store_session_state_locked(state, replace_rejected=True)

    assert events == ["file", "link", "directory"]


def test_a_first_pairing_stays_the_baseline_when_its_directory_cannot_be_synced(
    monkeypatch: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import stat

    session_file = tmp_path / "stan-session.json"
    instance = paired_service(tmp_path, [])
    real_fsync = auth_module.os.fsync

    def failing_directory_fsync(descriptor: int) -> None:
        if stat.S_ISDIR(auth_module.os.fstat(descriptor).st_mode):
            raise OSError(22, "Invalid argument")
        real_fsync(descriptor)

    monkeypatch.setattr(auth_module.os, "fsync", failing_directory_fsync)
    state: JsonObject = {
        "jwToken": encoded_session(int(time.time()) + 3600),
        "profileId": "approved-profile",
        "clientId": "paired-client",
        "deviceID": "paired-device",
    }

    with caplog.at_level(logging.WARNING, logger="STAN"):
        instance._auth.store_session_state_locked(state, replace_rejected=True)

    assert json.loads(session_file.read_text()) == state
    assert instance._auth.persisted_state == state
    assert any("could not be synced" in record.getMessage() for record in caplog.records)


def test_existing_session_replacement_stays_the_baseline_when_directory_cannot_be_synced(
    monkeypatch: Any, tmp_path: Path
) -> None:
    import stat

    old_token = encoded_session(int(time.time()) + 3600)
    rotated_token = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, old_token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)

    real_fsync = auth_module.os.fsync

    def failing_directory_fsync(descriptor: int) -> None:
        if stat.S_ISDIR(auth_module.os.fstat(descriptor).st_mode):
            raise OSError(22, "Invalid argument")
        real_fsync(descriptor)

    monkeypatch.setattr(auth_module.os, "fsync", failing_directory_fsync)
    updated_state = dict(instance._auth.persisted_state or {})
    updated_state["jwToken"] = rotated_token

    instance._auth.store_session_state_locked(updated_state, replace_rejected=False)

    assert json.loads(session_file.read_text(encoding="utf-8")) == updated_state
    assert instance._auth.persisted_state == updated_state


def test_refused_unexpired_paired_session_pairs_on_next_sign_in(
    tmp_path: Path,
    authentication_observations: list[Any],
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    replacement = encoded_session(int(time.time()) + 10_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)

    # First run (no user attached, such as the daily check or a track probe):
    # the unexpired session is rejected at playback and its renewal is denied.
    probe = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    probe._input_bridge = NoUserBridge()
    probe.authenticate(None, None)

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        probe._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert json.loads(session_file.read_text(encoding="utf-8")).get("rejected") is True

    # Next run (interactive sign-in): authenticate() must not trust the dead
    # file; it prompts for a fresh activation code and replaces the session.
    sign_in = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(login_endpoints()),
        ],
    )
    sign_in.observe_authentication = authentication_observations.append  # type: ignore[method-assign]
    approval_messages: list[str] = []

    def approve(message: str, check: Any, timeout: float, interval: float = 3.0, **kwargs: object) -> JsonObject:
        approval_messages.append(message)
        return {"jwToken": replacement, "profileId": "approved-profile"}

    sign_in.wait_for_approval = approve  # type: ignore[method-assign]

    sign_in.authenticate(None, None)

    assert len(approval_messages) == 1
    assert "1356989" in approval_messages[0]
    assert sign_in._auth.snapshot.paired is True
    assert sign_in._auth.snapshot.playback_token == replacement
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == replacement
    assert stored["profileId"] == "approved-profile"
    assert "rejected" not in stored
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_marked_rejected_session_stops_no_user_request_before_contacting_provider(
    tmp_path: Path,
    provider_requests: list[str],
) -> None:
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 10_000_000),
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": True,
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(tmp_path, [])
    instance.session = requests.Session()
    instance._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        instance.authenticate(None, None)

    assert provider_requests == []


def test_marked_rejected_session_falls_back_to_cookies(
    tmp_path: Path,
    authentication_observations: list[Any],
) -> None:
    exchanged = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 10_000_000),
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": True,
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    instance.observe_authentication = authentication_observations.append  # type: ignore[method-assign]

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token == exchanged
    assert not any(call[1].endswith("/sessions/app") for call in instance.session.calls)
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_present",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


def test_refused_renewal_does_not_mark_a_peers_newer_session_rejected(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    peer_token = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
        ],
    )
    instance._input_bridge = NoUserBridge()
    instance.authenticate(None, None)

    def peer_replaces_then_denies(*args: Any, **kwargs: Any) -> str:
        session_file.write_text(
            json.dumps(
                {
                    "jwToken": peer_token,
                    "profileId": "peer-profile",
                    "clientId": "peer-client",
                    "deviceID": "peer-device",
                }
            ),
            encoding="utf-8",
        )
        session_file.chmod(0o600)
        raise SessionDeniedError("Stan paired session was denied (HTTP 403, Streamco.Login.InvalidLogin)")

    monkeypatch.setattr(auth_module, "renew_paired_token", peer_replaces_then_denies)

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == peer_token
    assert "rejected" not in stored


def test_renewal_does_not_adopt_a_peers_rejected_session(tmp_path: Path) -> None:
    first = encoded_session(int(time.time()) + 3600)
    peer_rejected = encoded_session(int(time.time()) + 7200)
    renewed = encoded_session(int(time.time()) + 10800)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, first)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
        ],
    )
    instance.authenticate(None, None)
    session_file.write_text(
        json.dumps(
            {
                "jwToken": peer_rejected,
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": True,
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)

    result = instance._auth.renew_playback_session()

    assert result == renewed
    assert any(call[1].endswith("/sessions/app") for call in instance.session.calls)
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == renewed
    assert "rejected" not in stored


def test_repair_skips_renewal_when_stored_session_is_already_marked_rejected(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    replacement = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    session_file.write_text(
        json.dumps(
            {
                "jwToken": rejected,
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": True,
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)

    def fake_pair() -> None:
        state: JsonObject = {
            "jwToken": replacement,
            "profileId": "paired-profile",
            "clientId": "paired-client",
            "deviceID": "paired-device",
        }
        instance._auth.adopt_paired_session(state)
        instance._auth.store_session_state_locked(state, replace_rejected=True)

    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert not any(call[1].endswith("/sessions/app") for call in instance.session.calls)
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == replacement
    assert "rejected" not in stored


def test_session_state_rejects_non_boolean_rejected_flag(tmp_path: Path) -> None:
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 3600),
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": "yes",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(tmp_path, [])

    assert instance._auth.read_session_state() is None


def test_refused_expired_session_is_marked_rejected_for_later_runs(
    tmp_path: Path,
    provider_requests: list[str],
) -> None:
    expired = encoded_session(int(time.time()) - 10)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    first = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    first._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        first.authenticate(None, None)

    assert json.loads(session_file.read_text(encoding="utf-8")).get("rejected") is True

    second = paired_service(tmp_path, [])
    second.session = requests.Session()
    second._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        second.authenticate(None, None)

    assert provider_requests == []


def test_failed_rejection_write_warns_and_still_attempts_pairing(
    tmp_path: Path,
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    instance._input_bridge = NoUserBridge()
    instance.authenticate(None, None)
    monkeypatch.setattr(
        session_files,
        "_write_private_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("read-only filesystem")),
    )

    with caplog.at_level(logging.WARNING, logger="STAN"):
        with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
            instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert any("could not record the rejected session" in record.getMessage() for record in caplog.records)


def test_repair_with_peers_already_rejected_session_does_not_duplicate_rejected_observation(
    tmp_path: Path,
    monkeypatch: Any,
    authentication_observations: list[Any],
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    peer_rejected = encoded_session(int(time.time()) + 11_000_000)
    replacement = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    instance.observe_authentication = authentication_observations.append  # type: ignore[method-assign]
    session_file.write_text(
        json.dumps(
            {
                "jwToken": peer_rejected,
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": True,
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)

    def fake_pair() -> None:
        state: JsonObject = {
            "jwToken": replacement,
            "profileId": "paired-profile",
            "clientId": "paired-client",
            "deviceID": "paired-device",
        }
        instance._auth.adopt_paired_session(state)
        instance._auth.store_session_state_locked(state, replace_rejected=True)

    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_explicit_false_rejected_flag_is_treated_as_live_and_clears_on_renewal(tmp_path: Path) -> None:
    expired = encoded_session(int(time.time()) - 10)
    renewed = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": expired,
                "profileId": "paired-profile",
                "clientId": "paired-client",
                "deviceID": "paired-device",
                "rejected": False,
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
        ],
    )

    instance.authenticate(None, None)

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.playback_token == renewed
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == renewed
    assert "rejected" not in stored


def test_denied_empty_profile_is_marked_rejected_for_later_runs(
    tmp_path: Path,
    provider_requests: list[str],
) -> None:
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": encoded_session(int(time.time()) + 3600),
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    first = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({}, status_code=401),
        ],
    )
    first._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        first.authenticate(None, None)

    assert json.loads(session_file.read_text(encoding="utf-8")).get("rejected") is True

    second = paired_service(tmp_path, [])
    second.session = requests.Session()
    second._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        second.authenticate(None, None)

    assert provider_requests == []


def test_marking_rejected_does_not_recreate_a_deleted_session_file(tmp_path: Path) -> None:
    token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, token)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    instance.authenticate(None, None)
    session_file.unlink()

    with pytest.raises(SessionDeniedError):
        instance._auth.renew_playback_session()

    assert not session_file.exists()


def test_direct_renewal_denial_marks_the_stored_session_rejected(tmp_path: Path) -> None:
    token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, token)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    instance.authenticate(None, None)

    with pytest.raises(SessionDeniedError):
        instance._auth.renew_playback_session()

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == token
    assert stored["rejected"] is True


@pytest.mark.parametrize(
    "response",
    [
        StubResponse({}, status_code=403),
        StubResponse({"errors": [{"code": "Streamco.Region.DENIED"}]}, status_code=403),
    ],
)
def test_transient_or_non_login_403_renewal_does_not_mark_session_rejected(
    tmp_path: Path,
    response: StubResponse,
) -> None:
    token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, token)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            response,
        ],
    )
    instance.authenticate(None, None)

    with pytest.raises(ValueError, match="renewal failed") as error:
        instance._auth.renew_playback_session()

    assert not isinstance(error.value, SessionDeniedError)
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == token
    assert "rejected" not in stored


def test_transient_403_on_expired_session_renewal_does_not_mark_session_rejected(tmp_path: Path) -> None:
    expired = encoded_session(int(time.time()) - 10)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, expired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({}, status_code=403),
        ],
    )
    instance._input_bridge = NoUserBridge()

    with pytest.raises(ValueError, match="renewal failed") as error:
        instance.authenticate(None, None)

    assert not isinstance(error.value, SessionDeniedError)
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == expired
    assert "rejected" not in stored


def test_http_401_renewal_denial_marks_session_rejected(tmp_path: Path) -> None:
    token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, token)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({}, status_code=401),
        ],
    )
    instance.authenticate(None, None)

    with pytest.raises(SessionDeniedError):
        instance._auth.renew_playback_session()

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == token
    assert stored["rejected"] is True


def test_denied_profile_after_empty_profile_renewal_marks_rotated_token_rejected(
    tmp_path: Path,
    provider_requests: list[str],
) -> None:
    expired = encoded_session(int(time.time()) - 10)
    rotated = encoded_session(int(time.time()) + 7200)
    session_file = tmp_path / "stan-session.json"
    session_file.write_text(
        json.dumps(
            {
                "jwToken": expired,
                "profileId": "",
                "clientId": "paired-client",
                "deviceID": "paired-device",
            }
        ),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    first = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": rotated}),
            StubResponse({}, status_code=401),
        ],
    )
    first._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        first.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == rotated
    assert stored["profileId"] == ""
    assert stored["rejected"] is True

    second = paired_service(tmp_path, [])
    second.session = requests.Session()
    second._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        second.authenticate(None, None)

    assert provider_requests == []


@pytest.mark.parametrize(
    ("field", "peer_value"),
    [
        ("profileId", "other-profile"),
        ("clientId", "other-client"),
        ("deviceID", "other-device"),
    ],
)
def test_mark_rejected_checks_each_identity_field_even_with_matching_token(
    tmp_path: Path,
    field: str,
    peer_value: str,
) -> None:
    token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, token)
    instance = paired_service(tmp_path, [StubResponse(login_endpoints())])
    instance.authenticate(None, None)
    peer_state: JsonObject = {
        "jwToken": token,
        "profileId": "paired-profile",
        "clientId": "paired-client",
        "deviceID": "paired-device",
        field: peer_value,
    }
    session_file.write_text(json.dumps(peer_state), encoding="utf-8")
    session_file.chmod(0o600)

    instance._auth.mark_stored_session_rejected(
        token=token,
        profile_id="paired-profile",
        client_id="paired-client",
        device_id="paired-device",
    )

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored == peer_state
    assert "rejected" not in stored


def test_fresh_pairing_denied_at_profile_lookup_is_marked_rejected(
    tmp_path: Path,
    provider_requests: list[str],
) -> None:
    activation_token = encoded_session(int(time.time()) + 3600)
    session_file = tmp_path / "stan-session.json"
    first = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)}),
            StubResponse(
                {
                    "code": "1356989",
                    "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x",
                }
            ),
            StubResponse({}, status_code=401),
        ],
    )
    first.wait_for_approval = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "jwToken": activation_token,
        "profileId": "",
    }

    with pytest.raises(SessionDeniedError, match="denied its account profiles"):
        first.authenticate(None, None)

    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == activation_token
    assert stored["profileId"] == ""
    assert stored["rejected"] is True

    second = paired_service(tmp_path, [])
    second.session = requests.Session()
    second._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        second.authenticate(None, None)

    assert provider_requests == []


def test_repair_pairing_does_not_overwrite_concurrent_cookie_reauthentication_during_approval(
    tmp_path: Path,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    cookie_token = encoded_session(int(time.time()) + 7200)
    approved_token = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)

    def approve_after_cookie_switch(*_args: object, **_kwargs: object) -> JsonObject:
        with instance._auth.lock:
            instance._auth.replace_snapshot(session_value=cookie_token)
            instance._auth.replace_snapshot(cookie_token=cookie_token)
            instance._auth.replace_snapshot(playback_token=cookie_token)
            instance._auth.replace_snapshot(paired=False)
            instance._auth.replace_snapshot(paired_profile_id="")
            instance._auth.replace_snapshot(paired_device_id="")
            instance._auth._generation += 1
        return {"jwToken": approved_token, "profileId": "approved-profile"}

    instance.wait_for_approval = approve_after_cookie_switch  # type: ignore[method-assign]

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.session_value == cookie_token
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == rejected
    assert stored["rejected"] is True


def test_repair_pairing_does_not_overwrite_concurrent_cookie_reauthentication_during_profile_lookup(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    cookie_token = encoded_session(int(time.time()) + 7200)
    approved_token = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    instance.wait_for_approval = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "jwToken": approved_token,
        "profileId": "",
    }

    def resolve_after_cookie_switch(state: JsonObject) -> None:
        state["profileId"] = "resolved-profile"
        with instance._auth.lock:
            instance._auth.replace_snapshot(session_value=cookie_token)
            instance._auth.replace_snapshot(cookie_token=cookie_token)
            instance._auth.replace_snapshot(playback_token=cookie_token)
            instance._auth.replace_snapshot(paired=False)
            instance._auth.replace_snapshot(paired_profile_id="")
            instance._auth.replace_snapshot(paired_device_id="")
            instance._auth._generation += 1

    monkeypatch.setattr(instance._auth, "_resolve_paired_profile", resolve_after_cookie_switch)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.session_value == cookie_token
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["profileId"] == ""


def test_repair_pairing_checks_generation_atomically_inside_store(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    cookie_token = encoded_session(int(time.time()) + 7200)
    approved_token = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    instance.wait_for_approval = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "jwToken": approved_token,
        "profileId": "approved-profile",
    }

    # Simulate a cookie re-authentication landing after wait_for_approval and
    # after the outer generation check, right before store publication.
    real_read = instance._auth.read_session_state
    switched = False

    def switch_before_publish() -> JsonObject | None:
        nonlocal switched
        result = real_read()
        if not switched and result is not None and result.get("rejected") is True:
            switched = True
            with instance._auth.lock:
                instance._auth.replace_snapshot(session_value=cookie_token)
                instance._auth.replace_snapshot(cookie_token=cookie_token)
                instance._auth.replace_snapshot(playback_token=cookie_token)
                instance._auth.replace_snapshot(paired=False)
                instance._auth.replace_snapshot(paired_profile_id="")
                instance._auth.replace_snapshot(paired_device_id="")
                instance._auth._generation += 1
        return result

    monkeypatch.setattr(instance._auth, "read_session_state", switch_before_publish)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.session_value == cookie_token
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == rejected
    assert stored["rejected"] is True


def test_repair_pairing_holds_token_lock_across_both_store_publications(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    rejected = encoded_session(int(time.time()) + 10_000_000)
    approved_token = encoded_session(int(time.time()) + 12_000_000)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, rejected)
    program = {"id": "6306086", "title": "Example", "programType": "movie"}
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": "guest-token"}),
            StubResponse({"code": "1356989", "url": "https://api.stan.com.au/login/v1/activation-codes/?code=x"}),
            StubResponse(profiles_response()),
            StubResponse(login_endpoints()),
            StubResponse(program),
        ],
    )
    instance.authenticate(None, None)
    recording = False

    def approve_and_record(*_args: object, **_kwargs: object) -> JsonObject:
        nonlocal recording
        recording = True
        return {"jwToken": approved_token, "profileId": ""}

    instance.wait_for_approval = approve_and_record  # type: ignore[method-assign]

    def another_thread_can_acquire_token_lock() -> bool:
        acquired = False

        def probe() -> None:
            nonlocal acquired
            acquired = instance._auth.lock.acquire(blocking=False)
            if acquired:
                instance._auth.lock.release()

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        return acquired

    published: list[tuple[str, bool]] = []
    real_link = auth_module.os.link
    real_replace = auth_module.os.replace

    def observing_link(source: object, destination: object) -> None:
        entry = (
            (
                json.loads(Path(str(source)).read_text(encoding="utf-8"))["profileId"],
                another_thread_can_acquire_token_lock(),
            )
            if recording and Path(str(destination)) == session_file
            else None
        )
        real_link(source, destination)
        if entry is not None:
            published.append(entry)

    def observing_replace(source: object, destination: object) -> None:
        if recording and Path(str(destination)) == session_file:
            state = json.loads(Path(str(source)).read_text(encoding="utf-8"))
            published.append((state["profileId"], another_thread_can_acquire_token_lock()))
        real_replace(source, destination)

    monkeypatch.setattr(auth_module.os, "link", observing_link)
    monkeypatch.setattr(auth_module.os, "replace", observing_replace)

    result = instance._request_json("GET", "https://api.stan.com.au/cat/v12/programs/6306086.json")

    assert result == program
    assert published == [("", False), ("synthetic-profile-id", False)]
    assert another_thread_can_acquire_token_lock() is True
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == approved_token
    assert stored["profileId"] == "synthetic-profile-id"


def test_artwork_is_populated_across_search_series_and_movie() -> None:
    from downstream.downloader.core.wire import serialize_title

    search_svc = service(
        "bump",
        [
            StubResponse(
                {
                    "entries": [
                        {
                            "id": "51543",
                            "title": "Bump",
                            "programType": "series",
                            "images": {
                                "Poster Art": {"url": "https://streamcoimg-a.akamaihd.net/51543-PosterArt.jpg"},
                                "Banner-L2": {"url": "https://streamcoimg-a.akamaihd.net/51543-Banner.jpg"},
                            },
                        },
                        {
                            "id": "99999",
                            "title": "Broken",
                            "programType": "movie",
                            "images": {"Poster Art": {"url": "http://insecure.example/bad.jpg"}},
                        },
                    ]
                }
            )
        ],
    )
    results = list(search_svc.search())
    assert results[0].image == "https://streamcoimg-a.akamaihd.net/51543-PosterArt.jpg"
    assert results[1].image is None

    movie_svc = service(
        "5453775",
        [
            StubResponse(
                {
                    "id": "5453775",
                    "title": "Example Film",
                    "programType": "movie",
                    "releaseYear": 2024,
                    "images": {"Poster Art": {"url": "https://streamcoimg-a.akamaihd.net/movie-poster.jpg"}},
                }
            )
        ],
    )
    assert serialize_title(movie_svc.get_titles()[0], movie_svc)["cover_url"] == (
        "https://streamcoimg-a.akamaihd.net/movie-poster.jpg"
    )

    series_svc = service(
        "51543",
        [
            StubResponse(
                {
                    "id": "51543",
                    "title": "Bump",
                    "programType": "series",
                    "images": {"Poster Art": {"url": "https://streamcoimg-a.akamaihd.net/series-poster.jpg"}},
                    "seasons": [{"seasonNumber": 1, "url": "https://api.stan.com.au/seasons/1.json"}],
                }
            ),
            StubResponse(
                {
                    "entries": [
                        {
                            "id": "2373668",
                            "title": "Pilot",
                            "programType": "episode",
                            "tvSeasonNumber": 1,
                            "tvSeasonEpisodeNumber": 1,
                            "images": {
                                "Scene Still": {"url": "https://streamcoimg-a.akamaihd.net/ep1-still.jpg"},
                                "Cast in Character": {"url": "https://streamcoimg-a.akamaihd.net/ep1-cast.jpg"},
                            },
                        }
                    ]
                }
            ),
        ],
    )
    serialized_ep = serialize_title(series_svc.get_titles()[0], series_svc)
    assert serialized_ep["cover_url"] == "https://streamcoimg-a.akamaihd.net/ep1-still.jpg"
    assert serialized_ep["series_cover_url"] == "https://streamcoimg-a.akamaihd.net/series-poster.jpg"


def test_store_session_state_locked_works_without_posix_fchmod_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(tmp_path, [])
    state: JsonObject = {
        "jwToken": encoded_session(int(time.time()) + 3600),
        "profileId": "approved-profile",
        "clientId": "paired-client",
        "deviceID": "paired-device",
    }
    monkeypatch.delattr(auth_module.os, "fchmod", raising=False)
    monkeypatch.delattr(auth_module.os, "O_DIRECTORY", raising=False)

    instance._auth.store_session_state_locked(state, replace_rejected=True)

    assert json.loads(session_file.read_text(encoding="utf-8")) == state
    assert instance._auth.persisted_state == state


def test_store_session_state_locked_rejects_symlink_target_on_replace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "outside.json"
    target.write_text('{"keep":true}', encoding="utf-8")
    session_file = tmp_path / "stan-session.json"
    instance = paired_service(tmp_path, [])
    state: JsonObject = {
        "jwToken": encoded_session(int(time.time()) + 3600),
        "profileId": "approved-profile",
        "clientId": "paired-client",
        "deviceID": "paired-device",
    }

    def link_sees_symlink(source: object, destination: object) -> None:
        del source, destination
        session_file.symlink_to(target)
        raise FileExistsError("symlink appeared")

    monkeypatch.setattr(auth_module.os, "link", link_sees_symlink)
    monkeypatch.setattr(instance._auth, "_session_replacement_allowed", lambda: True)

    with pytest.raises(UnsafeSessionFileError):
        instance._auth.store_session_state_locked(state, replace_rejected=True)

    assert session_file.is_symlink()
    assert target.read_text(encoding="utf-8") == '{"keep":true}'


def test_get_tracks_cleanup_synchronizes_with_concurrent_close() -> None:
    stream_payload = {
        "concurrency": {"lockID": "lock-1", "lockSequenceToken": "seq-1", "updateInterval": 60},
        "media": {"drm": {}, "videoUrl": "https://media.example.test/manifest.mpd"},
    }
    # Part 1: verify _auth.lock is held while removing lease/cleanup on error.
    lock_held_on_remove: list[bool] = []
    guarded = service(
        "51543",
        [
            StubResponse(stream_payload),
            StubResponse({}, status_code=200),
        ],
    )
    guarded._endpoints = {"concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"}}
    guarded._auth.replace_snapshot(
        playback_token=encoded_session(int(time.time()) + 3600),
        playback_token_expiry=time.time() + 3600,
        device_id="device-1",
        paired=False,
    )

    class ObservingList(list[Any]):
        def remove(self, item: object) -> None:
            holder_blocked = [False]

            def probe() -> None:
                got = guarded._auth.lock.acquire(blocking=False)
                if got:
                    guarded._auth.lock.release()
                else:
                    holder_blocked[0] = True

            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=2)
            lock_held_on_remove.append(holder_blocked[0])
            super().remove(item)

    guarded._stream_cleanups = ObservingList()

    def failing_load(title: Any, media: Any) -> Any:
        del title, media
        raise RuntimeError("manifest parse boom")

    guarded._load_tracks = failing_load  # type: ignore[method-assign]
    title = Movie("51543", STAN, "Example", data={})
    with pytest.raises(RuntimeError, match="manifest parse boom"):
        guarded._get_tracks_variant(title, Video.Codec.AVC, Video.Range.SDR)
    assert lock_held_on_remove == [True]

    # Part 2: concurrent close() on another thread before cleanup runs does not raise ValueError.
    instance = service(
        "51543",
        [
            StubResponse(stream_payload),
            StubResponse({}, status_code=200),
            StubResponse({}, status_code=200),
        ],
    )
    instance._endpoints = {"concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"}}
    instance._auth.replace_snapshot(
        playback_token=encoded_session(int(time.time()) + 3600),
        playback_token_expiry=time.time() + 3600,
        device_id="device-1",
        paired=False,
    )
    close_done = threading.Event()

    def load_tracks_with_concurrent_close(t: Any, media: Any) -> Any:
        del t, media
        closer = threading.Thread(target=lambda: (instance.close(), close_done.set()))
        closer.start()
        assert close_done.wait(timeout=5)
        closer.join(timeout=5)
        raise RuntimeError("manifest parse boom")

    instance._load_tracks = load_tracks_with_concurrent_close  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="manifest parse boom"):
        instance._get_tracks_variant(title, Video.Codec.AVC, Video.Range.SDR)


def test_streamco_cookies_are_filtered_by_domain_and_expiry() -> None:
    valid_token = encoded_session(int(time.time()) + 3600)
    jar = CookieJar()
    jar.set_cookie(
        Cookie(
            version=0,
            name="streamco_token",
            value=valid_token,
            port=None,
            port_specified=False,
            domain=".evil.example",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=int(time.time()) + 3600,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
        )
    )
    jar.set_cookie(
        Cookie(
            version=0,
            name="streamco_token",
            value=valid_token,
            port=None,
            port_specified=False,
            domain=".stan.com.au",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=1,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
        )
    )

    with pytest.raises(ValueError, match="STAN.txt"):
        auth_module.StanSession.cookie_session_value(jar)

    jar.set_cookie(stan_cookie("streamco_token", valid_token))
    jar.set_cookie(
        Cookie(
            version=0,
            name="streamco_device_id",
            value="evil-device",
            port=None,
            port_specified=False,
            domain=".evil.example",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=int(time.time()) + 3600,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
        )
    )
    jar.set_cookie(stan_cookie("streamco_device_id", "good-device"))
    jar.set_cookie(stan_cookie("streamco_profileid", "good-profile"))

    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": valid_token}),
        ],
    )
    instance._auth.authenticate_cookies(jar, valid_token)
    assert instance._auth.snapshot.cookie_device_id == "good-device"
    assert instance._auth.snapshot.cookie_profile_id == "good-profile"


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example/widevine",
        "https://drmtoday.com.evil.example/widevine",
    ],
)
def test_license_rejects_untrusted_host(bad_url: str) -> None:
    instance = service("51543", [])
    title = SimpleNamespace(data={"playback": {"drm": {"licenseServerUrl": bad_url, "customData": "custom"}}})
    track = SimpleNamespace(data={})

    with pytest.raises(ValueError, match="license URL"):
        instance.get_widevine_license(challenge=b"req", title=title, track=track)

    assert instance.session.calls == []


def test_license_disables_redirects_and_rejects_redirect_response() -> None:
    license_url = "https://lic.drmtoday.com/license-proxy-widevine/cenc"
    instance = service("51543", [StubResponse({}, status_code=302, headers={"Location": "https://evil.example/steal"})])
    title = SimpleNamespace(data={"playback": {"drm": {"licenseServerUrl": license_url, "customData": "custom"}}})
    track = SimpleNamespace(data={})

    with pytest.raises(ValueError, match="redirect|302"):
        instance.get_widevine_license(challenge=b"req", title=title, track=track)

    assert len(instance.session.calls) == 1
    assert instance.session.calls[0][2].get("allow_redirects") is False


@pytest.mark.parametrize("bad_start", [float("nan"), float("inf"), float("-inf"), -1, True, False, 1e30])
def test_stan_get_chapters_rejects_non_finite_negative_and_bool_starts(bad_start: object) -> None:
    instance = service("51543", [])
    title = SimpleNamespace(data={"chapters": [{"start": bad_start, "name": "Intro"}]})

    with pytest.raises(ValueError, match="invalid chapter start"):
        instance.get_chapters(title)


def test_stan_close_signals_all_leases_and_shares_one_cleanup_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.services.STAN.session import StreamLease

    instance = service("51543", [])
    events: list[str] = []
    timeouts: list[float | None] = []

    class RecordingLease(StreamLease):
        def __init__(self, name: str) -> None:
            self.name = name

        def request_close(self) -> None:
            events.append(f"signal:{self.name}")

        def close(self, *, timeout: float | None = None) -> None:
            events.append(f"join:{self.name}")
            timeouts.append(timeout)

    instance._stream_leases = [RecordingLease("a"), RecordingLease("b"), RecordingLease("c")]
    clock = iter([100.0, 100.0, 125.0, 170.0])
    monkeypatch.setattr("downstream.services.STAN.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("downstream.services.STAN.CLEANUP_TIMEOUT_SECONDS", 60.0)

    instance.close()

    assert events == ["signal:a", "signal:b", "signal:c", "join:a", "join:b", "join:c"]
    assert timeouts == [60.0, 35.0, 0.0]


@pytest.mark.parametrize(
    ("program_id", "access", "expected"),
    [("7777", "unknown", "eligible"), ("8888", "unknown", "needs_confirmation"), ("7777", "denied", "denied")],
)
def test_episode_access_uses_the_matching_stream_allocation(monkeypatch, program_id, access, expected):
    from service_helpers import episode_access

    episode = {
        "id": "7777",
        "title": "Pilot",
        "programType": "episode",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 1,
    }
    payload = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": stan_media(),
    }
    instance = service("7777", [StubResponse({**episode, "id": program_id}), StubResponse(payload)])
    title = instance._episode({**episode, "availability": {"access": access}}, "Example")
    assert episode_access(instance, title) == ("denied" if access == "denied" else "needs_confirmation")
    video = Video(url="https://stream.stan.video/example/video.mp4", language="en")
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: manifest_with(video))
    monkeypatch.setattr(stan_module, "StreamLease", lambda *a, **kw: SimpleNamespace(request_close=lambda: None))
    instance.get_tracks(title)
    assert instance.session.calls[1][2]["params"]["programId"] == "7777"
    assert episode_access(instance, title) == expected


def _make_auth_only_service(
    tmp_path: Path,
    responses: list[StubResponse],
    *,
    with_session_file: bool = True,
    interactive: bool = True,
) -> STAN:
    import click

    from downstream.downloader.core.api.input_bridge import InputBridge, NoUserBridge

    instance = paired_service(tmp_path, responses)
    if not with_session_file:
        instance.config.pop("session_file", None)
    parent = click.Context(click.Command("dl"))
    parent.params["auth_only"] = True
    instance.ctx = click.Context(STAN.cli, parent=parent)
    instance._input_bridge = InputBridge() if interactive else NoUserBridge()
    return instance


def test_cookie_fallback_marks_rejected_paired_session_on_disk(tmp_path: Path) -> None:
    expiry = int(time.time()) + 3600
    paired = encoded_session(expiry + 7200)
    cookie_value = encoded_session(expiry)
    exchanged = encoded_session(expiry + 10800)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._auth.fallback_to_cookies(paired) is True
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["jwToken"] == paired
    assert stored["rejected"] is True


def test_auth_only_sign_in_validates_unexpired_paired_session_and_pairs_on_denial_despite_cookies(
    tmp_path: Path, monkeypatch: Any
) -> None:
    expiry = int(time.time()) + 3600
    paired = encoded_session(expiry + 86400 * 90)
    cookie_value = encoded_session(expiry)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)
    instance = _make_auth_only_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    paired_calls: list[bool] = []

    def fake_pair() -> None:
        stored_before_pair = json.loads(session_file.read_text(encoding="utf-8"))
        assert stored_before_pair["rejected"] is True
        paired_calls.append(True)

    monkeypatch.setattr(instance._auth, "pair_interactively", fake_pair)
    instance.authenticate(cookie_jar(cookie_value), None)

    assert paired_calls == [True]


def test_auth_only_sign_in_renews_healthy_paired_session_without_re_pairing(tmp_path: Path, monkeypatch: Any) -> None:
    expiry = int(time.time()) + 3600
    paired = encoded_session(expiry + 86400 * 90)
    renewed = encoded_session(expiry + 86400 * 120)
    cookie_value = encoded_session(expiry)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)
    instance = _make_auth_only_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": renewed}),
        ],
    )
    monkeypatch.setattr(
        instance._auth,
        "pair_interactively",
        lambda: pytest.fail("healthy paired session should not re-pair"),
    )
    observed: list[Any] = []
    monkeypatch.setattr(instance, "observe_authentication", observed.append)

    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._auth.snapshot.paired is True
    assert instance._auth.snapshot.session_value == renewed
    assert json.loads(session_file.read_text(encoding="utf-8"))["jwToken"] == renewed
    assert all(event.state.value != "session_expired" for event in observed)


def test_auth_only_sign_in_starts_pairing_when_only_cookies_exist_and_session_file_configured(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    instance = _make_auth_only_service(tmp_path, [])
    paired_calls: list[bool] = []
    monkeypatch.setattr(instance._auth, "pair_interactively", lambda: paired_calls.append(True))

    instance.authenticate(cookie_jar(cookie_value), None)

    assert paired_calls == [True]


@pytest.mark.parametrize(
    ("with_session_file", "interactive"),
    [(True, False), (False, True)],
    ids=["non-interactive", "no-session-file"],
)
def test_auth_only_sign_in_falls_back_to_cookies_when_pairing_unavailable(
    tmp_path: Path, monkeypatch: Any, with_session_file: bool, interactive: bool
) -> None:
    expiry = int(time.time()) + 3600
    cookie_value = encoded_session(expiry)
    exchanged = encoded_session(expiry + 7200)
    instance = _make_auth_only_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
        with_session_file=with_session_file,
        interactive=interactive,
    )
    monkeypatch.setattr(
        instance._auth,
        "pair_interactively",
        lambda: pytest.fail("cookie fallback should run when interactive pairing is unavailable"),
    )

    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token == exchanged


def test_non_auth_only_falls_back_to_cookies_with_interactive_bridge(tmp_path: Path, monkeypatch: Any) -> None:
    import click

    from downstream.downloader.core.api.input_bridge import InputBridge

    expiry = int(time.time()) + 3600
    cookie_value = encoded_session(expiry)
    exchanged = encoded_session(expiry + 7200)
    instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    parent = click.Context(click.Command("dl"))
    parent.params["auth_only"] = False
    instance.ctx = click.Context(STAN.cli, parent=parent)
    instance._input_bridge = InputBridge()
    monkeypatch.setattr(
        instance._auth,
        "pair_interactively",
        lambda: pytest.fail("non-auth-only run must defer to cookies"),
    )

    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._auth.snapshot.paired is False
    assert instance._auth.snapshot.playback_token == exchanged


def test_cookie_fallback_leaves_stored_session_unmarked_when_denied_and_survives_unsafe_file(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from downstream.services._common.session_files import UnsafeSessionFileError

    expiry = int(time.time()) + 3600
    paired = encoded_session(expiry + 7200)
    cookie_value = encoded_session(expiry)
    exchanged = encoded_session(expiry + 10800)
    session_file = tmp_path / "stan-session.json"
    write_paired_state(session_file, paired)

    denied_instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"errors": [{"code": "Streamco.Login.InvalidLogin"}]}, status_code=403),
        ],
    )
    denied_instance.authenticate(cookie_jar(cookie_value), None)
    assert denied_instance._auth.fallback_to_cookies(paired) is False
    assert "rejected" not in json.loads(session_file.read_text(encoding="utf-8"))

    unsafe_instance = paired_service(
        tmp_path,
        [
            StubResponse(login_endpoints()),
            StubResponse(login_endpoints()),
            StubResponse(profiles_response()),
            StubResponse({"jwToken": exchanged}),
        ],
    )
    unsafe_instance.authenticate(cookie_jar(cookie_value), None)
    observed: list[Any] = []
    monkeypatch.setattr(unsafe_instance, "observe_authentication", observed.append)
    monkeypatch.setattr(
        unsafe_instance._auth,
        "mark_stored_session_rejected",
        lambda **_kwargs: (_ for _ in ()).throw(UnsafeSessionFileError("unsafe session file")),
    )

    assert unsafe_instance._auth.fallback_to_cookies(paired) is True
    assert unsafe_instance._auth.snapshot.paired is False
    assert unsafe_instance._auth.snapshot.playback_token == exchanged
    assert [event.state.value for event in observed[-2:]] == ["fallback", "authenticated"]
