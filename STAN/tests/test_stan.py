from __future__ import annotations

import base64
import json
import logging
import threading
import time
import weakref
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any
from uuid import UUID

import requests
import pytest
from lxml.etree import Element, SubElement
from pywidevine.pssh import PSSH
from unshackle.core.service import TrackRequest
from unshackle.core.services import load_service
from unshackle.core.titles import Movie, Movies, Series
from unshackle.core.tracks import Tracks, Video

import STAN as stan_module
from STAN import STAN, _jwt_expiry, _weak_token_provider
from STAN.session import CLEANUP_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS, QueryTokenFilter, StreamLease


class StubResponse:
    def __init__(
        self,
        payload: object,
        *,
        status_code: int = 200,
        content: bytes | None = None,
        content_type: str = "application/json",
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.content = content if content is not None else json.dumps(payload).encode()
        self.headers = {"Content-Type": content_type}

    def json(self) -> object:
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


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
    instance._session_value = "synthetic-cookie-token"
    instance._cookie_token = "synthetic-cookie-token"
    instance._cookie_device_id = ""
    instance._cookie_profile_id = ""
    instance._device_id = ""
    instance._user_id = USER_ID
    instance._profile_id = PROFILE_ID
    instance._playback_token = "synthetic-playback-token"
    instance._playback_token_expiry = time.time() + 3600
    instance._endpoints = {
        "cat": {"v12": "https://api.stan.com.au/programs/v1/legacy"},
        "search": {"v12": "https://api.stan.com.au/search/v12"},
        "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"},
        "accounts": {"v1": "https://api.stan.com.au/accounts/v1"},
    }
    instance._token_lock = threading.Lock()
    instance._stream_leases = []
    instance._stream_cleanups = []
    return instance


def test_service_discovery_loads_tag_named_class() -> None:
    discovered = load_service(Path("STAN/__init__.py"))

    assert discovered.__name__ == "STAN"
    assert discovered.cli.name == "STAN"
    assert discovered.AUTH_METHODS == ("cookies",)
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0

    instance.authenticate(cookie_jar(cookie_value), None)

    # The cookie is exchanged while fresh, so a cookie expiring during browsing
    # cannot strand playback later.
    assert instance._playback_token == playback_value
    assert instance._session_value == playback_value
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0

    # A login-service outage must not block catalogue operations.
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._playback_token == ""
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._playback_session() == first_value
    # The first token is inside the refresh margin almost immediately.
    instance._playback_token_expiry = time.time() - 1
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
    instance._cookie_profile_id = "secondary-profile"
    instance._user_id = ""
    instance._profile_id = ""

    assert instance._playback_profile() == ("secondary-user", "secondary-profile")


def test_playback_profile_discards_a_lookup_that_crosses_reauthentication() -> None:
    instance = service("51543", [StubResponse(profiles_response())])
    instance._cookie_token = "first-cookie-token"
    instance._user_id = ""
    instance._profile_id = ""
    original_request = instance.session.request

    def request_then_reauthenticate(method: str, url: str, **kwargs: Any) -> StubResponse:
        response = original_request(method, url, **kwargs)
        # The account changes while the profile lookup is in flight.
        with instance._token_lock:
            instance._cookie_token = "different-cookie-token"
            instance._user_id = "fresh-user-id"
            instance._profile_id = "fresh-profile-id"
        return response

    instance.session.request = request_then_reauthenticate

    with pytest.raises(ValueError, match="session changed"):
        instance._playback_profile()

    # The previous account's identifiers must not be cached for the new one.
    assert instance._user_id == "fresh-user-id"
    assert instance._profile_id == "fresh-profile-id"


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
    instance._cookie_token = same_cookie
    # A cookie export without the device cookie left a pinned fallback id.
    instance._cookie_device_id = ""
    instance._cookie_profile_id = PROFILE_ID
    instance._device_id = "pinned-fallback-id"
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
    assert instance._playback_device_id() == "pinned-fallback-id"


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

    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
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

    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0

    instance.authenticate(cookie_jar(first_cookie), None)
    assert instance._playback_token == first_value

    instance.authenticate(cookie_jar(second_cookie), None)

    # The new cookie must be exchanged for its own playback token; the previous
    # account's cached token (still valid) must not be served for it.
    assert instance._playback_token == second_value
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
    instance._cookie_token = same_cookie
    instance._cookie_device_id = DEVICE_ID
    instance._cookie_profile_id = PROFILE_ID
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
    instance._cookie_token = same_cookie
    # A re-export kept the session cookie but carried a different device.
    instance._cookie_device_id = "previous-device-id"
    instance._cookie_profile_id = PROFILE_ID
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0

    instance.authenticate(cookie_jar(encoded_session(future)), None)
    installed = {cookie.value for cookie in instance.session.cookies if cookie.name == "streamco_token"}

    with pytest.raises(ValueError, match="expired"):
        instance.authenticate(cookie_jar(encoded_session(int(time.time()) - 1)), None)

    # The rejected cookie is validated before installation, so the HTTP
    # session keeps the cookie jar the previous token was minted against.
    assert {cookie.value for cookie in instance.session.cookies if cookie.name == "streamco_token"} == installed
    assert instance._cookie_token == encoded_session(future)


def test_playback_session_discards_an_exchange_that_crosses_reauthentication() -> None:
    instance = service(
        "51543",
        [StubResponse({"jwToken": encoded_session(int(time.time()) + 3600)})],
    )
    instance._endpoints["login"] = {"v1": "https://api.stan.com.au/login/v1"}
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    original_post = instance.session.post

    def post_then_reauthenticate(url: str, **kwargs: Any) -> StubResponse:
        response = original_post(url, **kwargs)
        # The account changes while the exchange is in flight.
        with instance._token_lock:
            instance._cookie_token = "different-cookie-token"
            instance._playback_token = "fresh-account-token"
            instance._playback_token_expiry = time.time() + 3600
        return response

    instance.session.post = post_then_reauthenticate

    with pytest.raises(ValueError, match="session changed"):
        instance._playback_session()

    # The stale exchange result must not overwrite the new session's token.
    assert instance._playback_token == "fresh-account-token"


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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    # No exp claim: the conservative 30-minute fallback applies.
    assert instance._playback_token == no_exp
    assert 0 < instance._playback_token_expiry - time.time() <= 30 * 60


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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    # The dead token is not cached: playback cannot reuse it for 30 minutes.
    assert instance._playback_token == ""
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
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0

    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 3600)), None)

    assert instance._playback_token == ""
    with pytest.raises(ValueError, match="expired"):
        instance._playback_session()


def test_jwt_expiry_tolerates_malformed_payloads() -> None:
    def token_with(payload: bytes) -> str:
        segment = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        return f"header.{segment}.signature"

    # Non-UTF-8 payloads and out-of-range exp values fall back instead of
    # aborting playback.
    assert _jwt_expiry(token_with(b"\xff\xfe\xfd")) is None
    assert _jwt_expiry(token_with(json.dumps({"exp": 10**400}).encode())) is None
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
                    "licenseServerUrl": "https://license.example.test/widevine",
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
        data={"playback": {"drm": {"licenseServerUrl": "https://license.example.test/hevc", "customData": "hevc"}}},
    )
    track = Video(
        url="https://stream.example.test/avc",
        language="en",
        data={"stan_playback": {"drm": {"licenseServerUrl": "https://license.example.test/avc", "customData": "avc"}}},
    )

    instance.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert instance.session.calls[0][1] == "https://license.example.test/avc"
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


def test_stream_lease_updates_sequence_then_releases() -> None:
    class LeaseTransport:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.closed = False

        def put(self, url: str, **kwargs: Any) -> StubResponse:
            self.calls.append(("PUT", url, kwargs))
            return StubResponse({"updateResponse": {"lockSequenceToken": 2}})

        def delete(self, url: str, **kwargs: Any) -> StubResponse:
            self.calls.append(("DELETE", url, kwargs))
            return StubResponse({})

        def close(self) -> None:
            self.closed = True

    transport = LeaseTransport()
    lease = object.__new__(StreamLease)
    lease._base_url = "https://api.stan.com.au/concurrency/v1"
    lease._params = {"_sequenceToken": "1", "jwToken": "stale-token"}
    lease._token_provider = lambda: "fresh-token"
    lease._transport = transport

    assert lease._heartbeat_once() == 200
    lease._release()

    assert lease._params["_sequenceToken"] == "2"
    assert [call[0] for call in transport.calls] == ["PUT", "DELETE"]
    assert transport.calls[0][2]["params"]["jwToken"] == "fresh-token"
    assert transport.closed is True


def test_stream_lease_heartbeats_use_the_refreshed_playback_token() -> None:
    class LeaseTransport:
        def __init__(self) -> None:
            self.tokens: list[str] = []

        def put(self, url: str, **kwargs: Any) -> StubResponse:
            self.tokens.append(kwargs["params"]["jwToken"])
            return StubResponse({"updateResponse": {"lockSequenceToken": 2}})

    transport = LeaseTransport()
    tokens = iter(["token-second-beat", "token-third-beat"])
    lease = object.__new__(StreamLease)
    lease._base_url = "https://api.stan.com.au/concurrency/v1"
    lease._params = {"_sequenceToken": "1", "jwToken": "token-first-beat"}
    lease._token_provider = lambda: next(tokens)
    lease._transport = transport

    lease._heartbeat_once()
    lease._heartbeat_once()

    # A download outliving its initial token keeps the provider lock because
    # every heartbeat carries the current playback token, not the captured one.
    assert transport.tokens == ["token-second-beat", "token-third-beat"]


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

    lease = object.__new__(StreamLease)
    lease._stopped = StopEvent()
    lease._thread = PendingThread()

    lease.close()

    assert lease._stopped.stopped is True
    assert lease._thread.joined_for >= 20


def test_stream_lease_seeds_with_the_allocating_token(monkeypatch: Any) -> None:
    monkeypatch.setattr(StreamLease, "_run", lambda self: None)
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
    )
    lease.request_close()

    # No second exchange at construction: a refresh failing right after
    # /streams would otherwise strand the provider's brand-new lock.
    assert provider_calls == []
    assert lease._params["jwToken"] == "allocating-token"


def test_stream_lease_token_provider_does_not_retain_its_owner(monkeypatch: Any) -> None:
    monkeypatch.setattr(StreamLease, "_run", lambda self: None)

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
    )
    reference = weakref.ref(provider)

    del provider

    assert reference() is None
    assert lease._token_provider() is None
    lease.request_close()


def test_stream_lease_keeps_the_last_token_when_a_refresh_fails() -> None:
    class LeaseTransport:
        def __init__(self) -> None:
            self.tokens: list[str] = []

        def put(self, url: str, **kwargs: Any) -> StubResponse:
            self.tokens.append(kwargs["params"]["jwToken"])
            return StubResponse({"updateResponse": {"lockSequenceToken": 2}})

    transport = LeaseTransport()
    outcomes: list[str | ValueError | None] = ["token-beat-two", ValueError("exchange down"), None, "token-beat-five"]

    def provider() -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, ValueError):
            raise outcome
        return outcome

    lease = object.__new__(StreamLease)
    lease._base_url = "https://api.stan.com.au/concurrency/v1"
    lease._params = {"_sequenceToken": "1", "jwToken": "token-beat-one"}
    lease._token_provider = provider
    lease._transport = transport

    lease._heartbeat_once()
    lease._heartbeat_once()  # refresh raises: beat with the last token
    lease._heartbeat_once()  # provider gone (None): beat with the last token
    lease._heartbeat_once()

    assert transport.tokens == ["token-beat-two", "token-beat-two", "token-beat-two", "token-beat-five"]


def test_stream_lease_cleanup_budget_covers_exchange_update_and_unlock() -> None:
    assert CLEANUP_TIMEOUT_SECONDS >= REQUEST_TIMEOUT_SECONDS * 3


def test_transport_logging_redacts_session_query_value() -> None:
    record = logging.LogRecord(
        name="urllib3.connectionpool",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg="POST /streams?jwToken=private-value&programId=1234",
        args=(),
        exc_info=None,
    )

    QueryTokenFilter().filter(record)

    assert record.getMessage() == "POST /streams?jwToken=[REDACTED]&programId=1234"
