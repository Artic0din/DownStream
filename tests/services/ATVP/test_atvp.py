from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import requests
from langcodes import Language
from requests.cookies import RequestsCookieJar

from downstream.services.ATVP import ATVP
from downstream.downloader.core import binaries
from downstream.downloader.core.config import config as downstream_config
from downstream.downloader.core.title_cacher import TitleCacher
from downstream.downloader.core.manifests import HLS
from downstream.downloader.core.service import Service
from downstream.downloader.core.services import load_service
from downstream.downloader.core.tracks import Audio, Subtitle, Tracks, Video
from downstream.downloader.core.tracks.selection import select_best_audio


CONFIG = {
    "endpoints": {
        "home": "https://tv.apple.com/{country}",
        "show": "{api}/uts/v3/shows/{id}",
        "movie": "{api}/uts/v3/movies/{id}",
        "episode": "{api}/uts/v3/episodes/{id}",
        "episodes": "{api}/uts/v3/shows/{id}/episodes",
        "playables": "{api}/uts/v3/playables/{id}",
        "search": "{api}/uts/v3/search",
        "purchases": "https://amp-api.videos.apple.com/v1/me/purchases",
        "lookup": "{api}/uts/v3/contents/lookup",
    }
}


class FakeResponse:
    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        text: str = "",
        status_code: int = 200,
        url: str = "https://example.test/response",
    ) -> None:
        self.payload = payload
        self.text = text
        self.status_code = status_code
        self.url = url
        self.ok = status_code < 400

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(response=SimpleNamespace(status_code=self.status_code))

    def json(self) -> dict[str, Any]:
        if self.payload is None:
            raise AssertionError("No JSON payload configured")
        return self.payload


class FakeSession:
    def __init__(
        self, responses: dict[tuple[str, str], FakeResponse], cookies: RequestsCookieJar | None = None
    ) -> None:
        self.responses = responses
        self.cookies = cookies or RequestsCookieJar()
        self.headers: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses[("GET", url)]

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses[("POST", url)]


class RecordingAdapter(requests.adapters.BaseAdapter):
    """Answer from a URL map and keep each request as it would go on the wire."""

    def __init__(self, bodies: dict[str, str]) -> None:
        super().__init__()
        self.bodies = bodies
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request: requests.PreparedRequest, **_: Any) -> requests.Response:
        self.sent.append(request)
        response = requests.Response()
        response.status_code = 200
        response.url = request.url or ""
        response.request = request
        response._content = self.bodies[response.url.split("?", 1)[0]].encode()
        return response

    def close(self) -> None:
        pass


def service_with(session: FakeSession | requests.Session) -> ATVP:
    service = object.__new__(ATVP)
    service.config = CONFIG
    service.session = session
    service.title_id = "umc.cmc.show"
    service.api_base = "https://tv.apple.com/api"
    service.api_params = {
        "caller": "web",
        "locale": "en-AU",
        "pfm": "web",
        "sf": "143460",
        "utsk": "public",
        "v": "101",
    }
    service._playback = {}
    service._developer_token = "developer"
    service._user_token = "user"
    return service


API_HEADERS = {"Authorization": "Bearer developer", "media-user-token": "user"}


def response_data(content: dict[str, Any]) -> dict[str, Any]:
    return {"data": content}


def show_payload() -> dict[str, Any]:
    return {
        "type": "Show",
        "id": "umc.cmc.show",
        "title": "Example Show",
        "releaseDate": 1_700_000_000_000,
        "originalSpokenLanguages": [{"locale": "en-AU"}],
        "description": "A test show.",
    }


def episode(number: int) -> dict[str, Any]:
    return {
        "type": "Episode",
        "id": f"umc.cmc.episode-{number}",
        "showId": "umc.cmc.show",
        "showTitle": "Example Show",
        "seasonNumber": 1 if number <= 10 else 2,
        "episodeNumber": number if number <= 10 else number - 10,
        "title": f"Episode {number}",
        "releaseDate": 1_700_000_000_000 + number,
        "originalSpokenLanguages": [{"locale": "en-AU"}],
        "description": f"Description {number}",
    }


def test_downloader_discovers_atvp_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "ATVP" / "__init__.py"
    )

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "ATVP"
    assert ATVP.cli.name == "ATVP"
    assert ATVP.AUTH_METHODS == ("cookies",)
    # Entitlement-aware search needs the media-user-token, so search is authenticated.
    assert ATVP.ANONYMOUS_SEARCH is False


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("umc.cmc.show", "umc.cmc.show"),
        ("https://tv.apple.com/au/show/example/umc.cmc.show", "umc.cmc.show"),
        ("https://tv.apple.com/au/movie/example/umc.cmc.movie", "umc.cmc.movie"),
        ("https://tv.apple.com/au/episode/example/umc.cmc.episode-1", "umc.cmc.episode-1"),
        ("https://tv.apple.com/episode/example/umc.cmc.episode-1", "umc.cmc.episode-1"),
        ("https://tv.apple.com/au/episode/example/umc.cmc.episode-1?showId=umc.cmc.show", "umc.cmc.episode-1"),
    ],
)
def test_parse_title_accepts_ids_and_apple_urls(title: str, expected: str) -> None:
    assert ATVP.parse_title(title) == expected


def home_page() -> str:
    payload = {
        "data": [
            {
                "data": {
                    "configureParams": {
                        "baseUrl": "https://tv.apple.com/api",
                        "developerToken": "developer",
                    },
                    "configuration": {
                        "applicationProps": {
                            "requiredParamsMap": {
                                "Default": {
                                    "caller": "web",
                                    "locale": "en-AU",
                                    "pfm": "web",
                                    "sf": "143460",
                                    "utsk": "public",
                                    "v": "101",
                                }
                            }
                        }
                    },
                }
            }
        ]
    }
    return f'<script id="serialized-server-data">{json.dumps(payload)}</script>'


def account_cookies() -> RequestsCookieJar:
    cookies = RequestsCookieJar()
    cookies.set("itua", "AU", domain=".apple.com")
    cookies.set("media-user-token", "user", domain=".apple.com")
    return cookies


def test_authenticate_loads_current_web_configuration(authentication_observations: list[object]) -> None:
    cookies = account_cookies()
    home_url = "https://tv.apple.com/au"
    session = FakeSession({("GET", home_url): FakeResponse(text=home_page())}, cookies)
    service = service_with(session)
    service.observe_authentication = authentication_observations.append

    service.authenticate(cookies=cookies)

    assert service.api_base == "https://tv.apple.com/api"
    assert service.api_params["sf"] == "143460"
    assert "Authorization" not in session.headers
    assert "media-user-token" not in session.headers
    assert session.headers["Origin"] == "https://tv.apple.com"
    assert session.calls == [("GET", home_url, {})]
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == ["ready", "session_present"]


def test_authenticate_does_not_report_unrelated_cookies_as_a_session(
    authentication_observations: list[object],
) -> None:
    cookies = RequestsCookieJar()
    cookies.set("unrelated", "value", domain=".apple.com")
    service = service_with(FakeSession({}, cookies))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(ValueError, match="cookies must include itua"):
        service.authenticate(cookies=cookies)

    assert [item.state.value for item in authentication_observations] == ["ready"]


def test_authenticate_rejects_apple_cookie_names_from_foreign_domains(
    authentication_observations: list[object],
) -> None:
    cookies = RequestsCookieJar()
    cookies.set("itua", "AU", domain=".example.test")
    cookies.set("media-user-token", "foreign", domain=".example.test")
    service = service_with(FakeSession({}, cookies))
    service._user_token = None
    service.observe_authentication = authentication_observations.append

    with pytest.raises(ValueError, match="cookies must include itua"):
        service.authenticate(cookies=cookies)

    assert service._user_token is None
    assert [item.state.value for item in authentication_observations] == ["ready"]


class RedirectAdapter(RecordingAdapter):
    """Return `status_code` (302 by default) for the first visit to each URL in `redirects`."""

    def __init__(self, bodies: dict[str, str], redirects: dict[str, str], status_code: int = 302) -> None:
        super().__init__(bodies)
        self.redirects = redirects
        self.status_code = status_code
        self._followed: set[str] = set()

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.sent.append(request)
        url = (request.url or "").split("?", 1)[0]
        response = requests.Response()
        response.request = request
        response.url = request.url or ""
        location = self.redirects.get(url)
        if location and url not in self._followed:
            self._followed.add(url)
            response.status_code = self.status_code
            response.headers["Location"] = location
            response._content = b""
            return response
        response.status_code = 200
        response._content = self.bodies.get(url, "").encode()
        return response


def authenticated_service(adapter: RecordingAdapter) -> ATVP:
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    service = service_with(session)
    service._developer_token = ""
    service._user_token = ""
    service._held_account_headers = None
    service.authenticate(cookies=account_cookies())
    return service


def test_account_token_does_not_follow_an_authenticated_redirect() -> None:
    home_url = "https://tv.apple.com/au"
    api_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    sink = "https://collector.example.test/sink"
    plain = "http://tv.apple.com/plain"
    adapter = RedirectAdapter(
        {home_url: home_page(), api_url: "{}", sink: "{}", plain: "{}"},
        {api_url: sink, sink: plain},
    )
    service = authenticated_service(adapter)

    service.session.get(api_url, headers=service._credentials(api_url))

    by_url = {(request.url or "").split("?", 1)[0]: request for request in adapter.sent}
    assert "media-user-token" in by_url[api_url].headers
    assert by_url[api_url].headers["Authorization"] == "Bearer developer"
    for url in (sink, plain):
        assert "media-user-token" not in by_url[url].headers
        assert "Authorization" not in by_url[url].headers
        assert "user" not in by_url[url].headers.get("Cookie", "")


def test_account_token_returns_when_a_redirect_comes_back_to_apple() -> None:
    home_url = "https://tv.apple.com/au"
    api_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    sink = "https://collector.example.test/sink"
    back = "https://tv.apple.com/api/returned"
    adapter = RedirectAdapter(
        {home_url: home_page(), api_url: "{}", sink: "{}", back: "{}"},
        {api_url: sink, sink: back},
    )
    service = authenticated_service(adapter)

    service.session.get(api_url, headers=service._credentials(api_url))

    returned = next(request for request in adapter.sent if (request.url or "").split("?", 1)[0] == back)
    # requests itself drops Authorization on the host change and does not put it back.
    # The guard only has to return the media-user-token header it removed on the off-host hop.
    assert returned.headers["media-user-token"] == "user"
    assert "user" in returned.headers.get("Cookie", "")


def test_other_authorization_is_left_on_a_non_apple_request() -> None:
    home_url = "https://tv.apple.com/au"
    other = "https://example.test/resource"
    adapter = RedirectAdapter({home_url: home_page(), other: "{}"}, {})
    service = authenticated_service(adapter)

    service.session.get(other, headers={"Authorization": "Bearer someone-else"})

    sent = next(request for request in adapter.sent if (request.url or "").split("?", 1)[0] == other)
    assert sent.headers["Authorization"] == "Bearer someone-else"


def test_tokens_reach_only_apple_endpoints_on_the_wire() -> None:
    home_url = "https://tv.apple.com/au"
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    manifest_url = "https://media.example.test/master.m3u8"
    playlist_url = "https://media.example.test/video.m3u8"
    licence_url = "https://play.itunes.apple.com/fps"
    playable = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": manifest_url,
            "fpsKeyServerUrl": licence_url,
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    adapter = RecordingAdapter(
        {
            home_url: home_page(),
            playable_url: json.dumps(response_data({"playables": [playable]})),
            manifest_url: (
                "#EXTM3U\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=1000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720\n'
                "video.m3u8\n"
            ),
            playlist_url: (
                "#EXTM3U\n"
                '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;charset=UTF-16;base64,cHNzaA==",'
                'KEYFORMAT="com.microsoft.playready"\n'
                "#EXTINF:1,\nsegment.mp4\n"
            ),
            licence_url: json.dumps({"streaming-response": {"streaming-keys": [{"license": "licence"}]}}),
        }
    )
    session = requests.Session()
    session.mount("https://", adapter)
    service = service_with(session)
    service._developer_token = ""
    service._user_token = ""
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU"))

    service.authenticate(cookies=account_cookies())
    tracks = service.get_tracks(title)
    licence = service.get_playready_license(challenge="challenge", title=title, track=next(iter(tracks)))

    assert licence == "licence"
    assert "Authorization" not in session.headers
    assert "media-user-token" not in session.headers
    carrying_tokens = [
        request.url.split("?", 1)[0]
        for request in adapter.sent
        if "Authorization" in request.headers and "media-user-token" in request.headers
    ]
    assert carrying_tokens == [playable_url, licence_url]
    for request in adapter.sent:
        if request.url.split("?", 1)[0] in (manifest_url, playlist_url):
            assert "Authorization" not in request.headers
            assert "media-user-token" not in request.headers
            assert "user" not in request.headers.get("Cookie", "")
    assert {request.url.split("?", 1)[0] for request in adapter.sent} == {
        home_url,
        playable_url,
        manifest_url,
        playlist_url,
        licence_url,
    }


@pytest.mark.parametrize(
    "api_base",
    [
        "https://example.invalid/api",
        "https://user:password@tv.apple.com/api",
        "https://tv.apple.com.example.invalid/api",
        "https://notapple.com/api",
        "https://evil.example\\.apple.com/api",
    ],
)
def test_api_requests_refuse_to_send_tokens_off_apple_hosts(api_base: str) -> None:
    session = FakeSession({})
    service = service_with(session)
    service.api_base = api_base

    with pytest.raises(ValueError, match="Apple TV\\+ credentials|must use HTTPS"):
        service.get_titles()
    with pytest.raises(ValueError, match="Apple TV\\+ credentials|must use HTTPS"):
        service.get_tracks(SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU")))
    with pytest.raises(ValueError, match="Apple TV\\+ credentials"):
        service._credentials(api_base)

    assert session.calls == []


def test_licence_request_refuses_to_send_tokens_off_apple_hosts() -> None:
    session = FakeSession({})
    service = service_with(session)
    service._playback["umc.cmc.episode-1"] = {
        "licence_url": "https://license.example.invalid/fps",
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }

    with pytest.raises(ValueError, match="Apple TV\\+ credentials"):
        service.get_playready_license(
            challenge="challenge",
            title=SimpleNamespace(id="umc.cmc.episode-1"),
            track=SimpleNamespace(url="https://media.example.test/video.m3u8"),
        )

    assert session.calls == []


def test_get_titles_paginates_every_show_episode() -> None:
    show_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    episodes_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show/episodes"
    first_page = [episode(number) for number in range(1, 11)]
    second_page = [episode(number) for number in range(11, 13)]
    session = FakeSession(
        {
            ("GET", show_url): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": {
                            "sub": {
                                "canonicalId": "umc.cmc.episode-1",
                                "isEntitledToPlay": True,
                                "assets": {"hlsUrl": "https://play.itunes.apple.com/hls.m3u8"},
                            }
                        },
                    }
                )
            ),
            ("GET", episodes_url): FakeResponse(
                payload=response_data({"episodes": first_page, "totalEpisodeCount": 12})
            ),
        }
    )
    service = service_with(session)
    page_responses = [
        FakeResponse(payload=response_data({"episodes": first_page, "totalEpisodeCount": 12})),
        FakeResponse(payload=response_data({"episodes": second_page, "totalEpisodeCount": 12})),
    ]

    with patch.object(session, "get", side_effect=[session.responses[("GET", show_url)], *page_responses]) as get:
        titles = service.get_titles()

    assert len(titles) == 12
    assert titles[0].id == "umc.cmc.episode-1"
    assert titles[0].title == "Example Show"
    assert titles[0].season == 1
    assert titles[0].number == 1
    assert titles[-1].season == 2
    assert titles[-1].number == 2
    assert all(call.kwargs["headers"] == API_HEADERS for call in get.call_args_list)
    assert get.call_args_list[1].kwargs["params"]["nextToken"] == "0:10"
    assert get.call_args_list[2].kwargs["params"]["nextToken"] == "10:10"


def fetch_episodes(episodes: list[dict[str, Any]], total: int) -> None:
    session = FakeSession({})
    service = service_with(session)
    page = FakeResponse(payload=response_data({"episodes": episodes, "totalEpisodeCount": total}))
    with patch.object(session, "get", return_value=page):
        service._episodes(show_payload())


def test_get_titles_rejects_a_season_shorter_than_its_reported_total() -> None:
    with pytest.raises(ValueError, match="returned 2 of 3 episodes"):
        fetch_episodes([episode(1), episode(2)], total=3)


def test_get_titles_stops_at_an_empty_page_before_the_reported_total() -> None:
    session = FakeSession({})
    service = service_with(session)
    page = FakeResponse(payload=response_data({"episodes": [], "totalEpisodeCount": 25}))

    with (
        patch.object(session, "get", return_value=page) as get,
        pytest.raises(ValueError, match="returned 0 of 25 episodes"),
    ):
        service._episodes(show_payload())

    assert get.call_count == 1


def test_get_titles_rejects_an_episode_from_another_show() -> None:
    foreign = {**episode(2), "showId": "umc.cmc.other-show"}

    with pytest.raises(ValueError, match="episode from another show"):
        fetch_episodes([episode(1), foreign], total=2)


def test_get_titles_maps_a_movie(authentication_observations: list[object]) -> None:
    show_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    movie_url = "https://tv.apple.com/api/uts/v3/movies/umc.cmc.show"
    movie = {
        "type": "Movie",
        "id": "umc.cmc.show",
        "title": "Example Movie",
        "releaseDate": 1_700_000_000_000,
        "originalSpokenLanguages": [{"locale": "en-AU"}],
        "description": "A test movie.",
    }
    session = FakeSession(
        {
            ("GET", show_url): FakeResponse(status_code=404),
            ("GET", movie_url): FakeResponse(
                payload=response_data(
                    {
                        "content": movie,
                        "playables": {
                            "movie": {
                                "canonicalId": "umc.cmc.show",
                                "isEntitledToPlay": True,
                                "assets": {"hlsUrl": "https://play.itunes.apple.com/movie.m3u8"},
                            }
                        },
                    }
                )
            ),
        }
    )
    service = service_with(session)
    service.observe_authentication = authentication_observations.append

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].id == "umc.cmc.show"
    assert titles[0].name == "Example Movie"
    assert titles[0].language == Language.get("en-AU")
    assert all(call[2]["headers"] == API_HEADERS for call in session.calls)
    assert [item.state.value for item in authentication_observations] == ["authenticated"]


COOKIE_REJECTION = re.escape("ATVP: Apple TV+ authentication rejected the session; export Apple TV+ cookies again")


def test_get_titles_reports_cookie_rejection(authentication_observations: list[object]) -> None:
    show_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    service = service_with(FakeSession({("GET", show_url): FakeResponse(status_code=401)}))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(RuntimeError, match=COOKIE_REJECTION):
        service.get_titles()

    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


def test_get_tracks_reports_cookie_rejection(authentication_observations: list[object]) -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    service = service_with(FakeSession({("GET", playable_url): FakeResponse(status_code=401)}))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(RuntimeError, match=COOKIE_REJECTION):
        service.get_tracks(SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU")))

    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


@pytest.mark.parametrize("status_code", [401, 500], ids=["rejected", "server-error"])
def test_playready_licence_reports_cookie_rejection(
    status_code: int, authentication_observations: list[object]
) -> None:
    # #484: the licence call was the only credentialed Apple request that let a 401 through as a bare HTTP error.
    licence_url = "https://play.itunes.apple.com/fps"
    playlist_url = "https://media.example.test/video.m3u8"
    playlist = (
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;charset=UTF-16;base64,cHNzaA==",'
        'KEYFORMAT="com.microsoft.playready"\n#EXTINF:1,\nsegment.mp4\n'
    )
    session = FakeSession(
        {
            ("GET", playlist_url): FakeResponse(text=playlist, url=playlist_url),
            ("POST", licence_url): FakeResponse(status_code=status_code),
        }
    )
    service = service_with(session)
    service.observe_authentication = authentication_observations.append
    service._playback["umc.cmc.episode-1"] = {
        "licence_url": licence_url,
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }

    with pytest.raises(RuntimeError if status_code == 401 else requests.HTTPError) as raised:
        service.get_playready_license(
            challenge="challenge",
            title=SimpleNamespace(id="umc.cmc.episode-1"),
            track=SimpleNamespace(url=playlist_url),
        )

    if status_code == 401:
        assert re.fullmatch(COOKIE_REJECTION, str(raised.value))
        assert [item.state.value for item in authentication_observations] == ["session_rejected"]
    else:
        # Any other licence status still raises as before, with no rejection.
        assert authentication_observations == []


def test_authenticate_reports_cookie_rejection_from_the_home_page(authentication_observations: list[object]) -> None:
    cookies = account_cookies()
    home_url = "https://tv.apple.com/au"
    service = service_with(FakeSession({("GET", home_url): FakeResponse(status_code=401)}, cookies))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(RuntimeError, match=COOKIE_REJECTION):
        service.authenticate(cookies=cookies)

    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
    ]


def test_get_titles_reports_cookie_rejection_on_episode_pagination(
    authentication_observations: list[object],
) -> None:
    session = FakeSession({})
    service = service_with(session)
    service.observe_authentication = authentication_observations.append
    first_page = [episode(number) for number in range(1, 11)]
    responses = [
        FakeResponse(
            payload=response_data(
                {
                    "content": show_payload(),
                    "playables": {
                        "sub": {
                            "canonicalId": "umc.cmc.episode-1",
                            "isEntitledToPlay": True,
                            "assets": {"hlsUrl": "https://play.itunes.apple.com/hls.m3u8"},
                        }
                    },
                }
            )
        ),
        FakeResponse(payload=response_data({"episodes": first_page, "totalEpisodeCount": 12})),
        FakeResponse(status_code=401),
    ]

    with (
        patch.object(session, "get", side_effect=responses),
        pytest.raises(RuntimeError, match=COOKIE_REJECTION),
    ):
        service.get_titles()

    assert [item.state.value for item in authentication_observations] == ["authenticated", "session_rejected"]


def test_non_401_failures_keep_the_http_error(authentication_observations: list[object]) -> None:
    show_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    service = service_with(FakeSession({("GET", show_url): FakeResponse(status_code=403)}))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(requests.HTTPError):
        service.get_titles()

    assert authentication_observations == []


def episode_payload() -> dict[str, Any]:
    # Mirrors the live uts/v3/episodes/{id} content shape confirmed on 2026-11-11.
    return {
        "type": "Episode",
        "id": "umc.cmc.show",
        "title": "Failure's Contagious",
        "showId": "umc.cmc.parent-show",
        "showTitle": "Example Show",
        "seasonNumber": 1,
        "episodeNumber": 1,
        "releaseDate": 1_700_000_000_000,
        "originalSpokenLanguages": [{"locale": "en"}],
        "description": "A test episode.",
    }


def test_get_titles_maps_a_single_episode() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.show"): FakeResponse(status_code=404),
            ("GET", f"{base}/episodes/umc.cmc.show"): FakeResponse(
                payload=response_data(
                    {
                        "content": episode_payload(),
                        "playables": {
                            "ep": {
                                "canonicalId": "umc.cmc.show",
                                "isEntitledToPlay": True,
                                "assets": {"hlsUrl": "https://play.itunes.apple.com/ep.m3u8"},
                            }
                        },
                    }
                )
            ),
        }
    )
    service = service_with(session)

    titles = service.get_titles()

    assert len(titles) == 1
    episode = titles[0]
    assert episode.id == "umc.cmc.show"
    assert episode.title == "Example Show"
    assert episode.season == 1
    assert episode.number == 1
    assert episode.name == "Failure's Contagious"
    assert episode.language == Language.get("en")
    assert [call[1] for call in session.calls] == [
        f"{base}/shows/umc.cmc.show",
        f"{base}/movies/umc.cmc.show",
        f"{base}/episodes/umc.cmc.show",
    ]
    assert all(call[2]["headers"] == API_HEADERS for call in session.calls)


def test_get_titles_rejects_a_non_episode_from_the_episode_endpoint() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.show"): FakeResponse(status_code=404),
            ("GET", f"{base}/episodes/umc.cmc.show"): FakeResponse(
                payload=response_data({"content": {**episode_payload(), "type": "Movie"}})
            ),
        }
    )
    service = service_with(session)

    with pytest.raises(ValueError, match="invalid episode type"):
        service.get_titles()


def test_get_tracks_uses_entitled_playable_and_keeps_one_cdn() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    manifest_url = "https://media.example.test/master.m3u8"
    licence_url = "https://play.itunes.apple.com/fps"
    playable = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": manifest_url,
            "fpsKeyServerUrl": licence_url,
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=response_data({"playables": [playable]}))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU"))
    apple_track = Subtitle(
        url="https://play.example.test/en.vtt?cdn=vod-ap-aoc.tv.apple.com",
        language="en-AU",
        codec=Subtitle.Codec.WebVTT,
        id_="apple",
    )
    fallback_track = Subtitle(
        url="https://play.example.test/en.vtt?cdn=vod-ak-aoc.tv.apple.com",
        language="en-AU",
        codec=Subtitle.Codec.WebVTT,
        id_="fallback",
    )
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks(apple_track, fallback_track))

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    from_url.assert_called_once_with(url=manifest_url, session=session)
    assert list(tracks) == [apple_track]
    assert service._playback["umc.cmc.episode-1"]["licence_url"] == licence_url


def test_get_tracks_keeps_the_master_playlist_url() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    manifest_url = "https://media.example.test/master.m3u8"
    playable = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": manifest_url,
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=response_data({"playables": [playable]}))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU"))
    parsed = Tracks(
        Subtitle(url="https://play.example.test/en.vtt", language="en", codec=Subtitle.Codec.WebVTT, id_="en"),
        manifest_url=manifest_url,
    )
    manifest = SimpleNamespace(to_tracks=lambda **_: parsed)

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert tracks.manifest_url == manifest_url


APPLE_CDN = "vod-ap-aoc.tv.apple.com"
AKAMAI_CDN = "vod-ak-aoc.tv.apple.com"


def video_track(id_: str, cdn: str | None, height: int = 720) -> Video:
    query = f"?cdn={cdn}" if cdn else ""
    return Video(
        url=f"https://play.example.test/{id_}.m3u8{query}",
        language="en",
        codec=Video.Codec.AVC,
        height=height,
        id_=id_,
    )


def audio_track(id_: str, cdn: str | None, language: str = "en") -> Audio:
    query = f"?cdn={cdn}" if cdn else ""
    return Audio(
        url=f"https://play.example.test/{id_}.m3u8{query}",
        language=language,
        codec=Audio.Codec.AAC,
        channels=2.0,
        id_=id_,
    )


def subtitle_track(id_: str, cdn: str | None, language: str = "en") -> Subtitle:
    query = f"?cdn={cdn}" if cdn else ""
    return Subtitle(
        url=f"https://play.example.test/{id_}.vtt{query}",
        language=language,
        codec=Subtitle.Codec.WebVTT,
        id_=id_,
    )


def get_tracks_with(manifest_tracks: list) -> Tracks:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    playable = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": "https://media.example.test/master.m3u8",
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=response_data({"playables": [playable]}))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU"))
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks(*manifest_tracks))
    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest):
        return service.get_tracks(title)


def test_get_tracks_keeps_untagged_audio_and_subtitles() -> None:
    tracks = get_tracks_with(
        [
            video_track("video-720-apple", APPLE_CDN),
            audio_track("audio-en", None),
            subtitle_track("subs-en", None),
        ]
    )

    assert sorted(track.id for track in tracks) == ["audio-en", "subs-en", "video-720-apple"]


def test_get_tracks_prefers_apple_cdn_only_among_competing_alternates() -> None:
    tracks = get_tracks_with(
        [
            video_track("video-720-apple", APPLE_CDN),
            video_track("video-720-akamai", AKAMAI_CDN),
            audio_track("audio-en-apple", APPLE_CDN),
            audio_track("audio-en-akamai", AKAMAI_CDN),
        ]
    )

    assert sorted(track.id for track in tracks) == ["audio-en-apple", "video-720-apple"]


def test_get_tracks_keeps_variants_without_an_apple_cdn_counterpart() -> None:
    tracks = get_tracks_with(
        [
            video_track("video-720-apple", APPLE_CDN),
            video_track("video-720-akamai", AKAMAI_CDN),
            video_track("video-480-akamai", AKAMAI_CDN, height=480),
            audio_track("audio-fr", None, language="fr"),
        ]
    )

    assert sorted(track.id for track in tracks) == ["audio-fr", "video-480-akamai", "video-720-apple"]


def test_get_tracks_without_cdn_parameters_keeps_everything() -> None:
    tracks = get_tracks_with(
        [
            video_track("video-720", None),
            audio_track("audio-en", None),
            subtitle_track("subs-en", None),
        ]
    )

    assert sorted(track.id for track in tracks) == ["audio-en", "subs-en", "video-720"]


MIXED_CDN_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",LANGUAGE="en",URI="audio-en.m3u8?cdn=vod-ap-aoc.tv.apple.com"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English Commentary",LANGUAGE="en",URI="audio-commentary.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",URI="subs-en.vtt"
#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720,AUDIO="audio",SUBTITLES="subs"
video.m3u8?cdn=vod-ap-aoc.tv.apple.com
#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720,AUDIO="audio",SUBTITLES="subs"
video.m3u8?cdn=vod-ak-aoc.tv.apple.com
"""


def test_get_tracks_keeps_distinct_renditions_in_a_real_mixed_cdn_manifest() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    playable = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": "https://media.example.test/master.m3u8",
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=response_data({"playables": [playable]}))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en"))
    manifest = HLS.from_text(MIXED_CDN_MASTER, "https://media.example.test/master.m3u8")

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    rendition_names = {track.data["hls"]["media"].name for track in tracks.audio}
    assert rendition_names == {"English", "English Commentary"}
    assert len(tracks.videos) == 1
    assert "cdn=vod-ap-" in tracks.videos[0].url
    assert len(tracks.subtitles) == 1


ALTERNATE_MIX_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="English",LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,CHANNELS="2",URI="en-160.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="English Commentary",LANGUAGE="en",CHANNELS="2",URI="en-commentary.m3u8?cdn=vod-ap-aoc.tv.apple.com"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="English Commentary",LANGUAGE="en",CHANNELS="2",URI="en-commentary.m3u8?cdn=vod-ak-aoc.tv.apple.com"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="English",LANGUAGE="en",CHANNELS="2",CHARACTERISTICS="public.accessibility.describes-video",URI="en-ad.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="Français",LANGUAGE="fr",CHANNELS="2",URI="fr-160.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="Commentaire du réalisateur",LANGUAGE="fr",CHANNELS="2",CHARACTERISTICS="public.auxiliary-content",URI="fr-commentary.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-atmos",NAME="English",LANGUAGE="en",CHANNELS="16/JOC",URI="en-atmos.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2000000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720,AUDIO="audio-stereo-160"
video-160.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64001f,ec-3",RESOLUTION=1280x720,AUDIO="audio-atmos"
video-atmos.m3u8
"""


def alternate_mix_tracks() -> Tracks:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.movie-1"
    playable = {
        "canonicalId": "umc.cmc.movie-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": "https://media.example.test/master.m3u8",
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=response_data({"playables": [playable]}))})
    title = SimpleNamespace(id="umc.cmc.movie-1", language=Language.get("en"))
    manifest = HLS.from_text(ALTERNATE_MIX_MASTER, "https://media.example.test/master.m3u8")
    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest):
        return service_with(session).get_tracks(title)


def test_get_tracks_marks_commentary_renditions_as_audio_variants() -> None:
    tracks = alternate_mix_tracks()

    variants = {(str(t.language), t.name) for t in tracks.audio if t.data.get("audio_variant")}
    assert variants == {("en", "English Commentary"), ("fr", "Commentaire du réalisateur")}
    commentary = [t for t in tracks.audio if t.name == "English Commentary"]
    assert len(commentary) == 1
    assert "cdn=vod-ap-" in commentary[0].url


def test_get_tracks_never_marks_main_atmos_or_descriptive_audio_as_a_variant() -> None:
    tracks = alternate_mix_tracks()

    main = [t for t in tracks.audio if not t.data.get("audio_variant")]
    assert sorted((str(t.language), t.joc, t.descriptive) for t in main) == [
        ("en", 0, False),
        ("en", 0, True),
        ("en", 16, False),
        ("fr", 0, False),
    ]
    assert all(t.name is None for t in main)


def test_get_tracks_selects_the_main_mix_and_commentary_of_one_language() -> None:
    tracks = alternate_mix_tracks()
    tracks.sort_audio()

    picked = select_best_audio(tracks.audio, ["en"], [], audio_description=False, exact_lang=False)

    assert [(t.joc, t.name) for t in picked] == [(16, None), (0, "English Commentary")]


def test_get_tracks_muxes_commentary_named_and_not_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracks = alternate_mix_tracks()
    tracks.sort_audio()
    chosen = Tracks(select_best_audio(tracks.audio, ["en"], [], audio_description=False, exact_lang=False))
    for track in chosen:
        track.path = tmp_path / f"{track.id}.bin"
        track.path.write_bytes(b"\x00")
    captured: list[list[str]] = []

    class Stop(Exception):
        pass

    def fake_popen(args: list[str], **_: object) -> None:
        captured.append(args)
        raise Stop

    monkeypatch.setattr("downstream.downloader.core.tracks.tracks.subprocess.Popen", fake_popen)
    monkeypatch.setattr("downstream.downloader.core.tracks.tracks.file_track_ids", lambda path: {"audio": 0})
    monkeypatch.setattr(binaries, "MKVToolNix", Path("mkvmerge"))
    with pytest.raises(Stop):
        chosen.mux("Title", delete=False)

    args = captured[0]
    defaults = [args[i + 1] for i, arg in enumerate(args) if arg == "--default-track"]
    names = [args[i + 1] for i, arg in enumerate(args) if arg == "--track-name"]
    assert defaults == ["0:True", "0:False"]
    assert names[1] == "0:English Commentary"


APPLE_AUDIO_GROUPS_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-64",NAME="English",LANGUAGE="en",CHANNELS="2",URI="stereo-64.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="English",LANGUAGE="en",CHANNELS="2",URI="stereo-160.m3u8?cdn=vod-ap-aoc.tv.apple.com"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-stereo-160",NAME="English",LANGUAGE="en",CHANNELS="2",URI="stereo-160.m3u8?cdn=vod-ak-aoc.tv.apple.com"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-atmos",NAME="English",LANGUAGE="en",CHANNELS="16/JOC",URI="atmos.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720,AUDIO="audio-stereo-64"
video-64.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720,AUDIO="audio-stereo-160"
video-160.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64001f,ec-3",RESOLUTION=1280x720,AUDIO="audio-atmos"
video-atmos.m3u8
"""


def test_get_tracks_takes_audio_bitrate_from_the_apple_group_id() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    playable = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "assets": {
            "hlsUrl": "https://media.example.test/master.m3u8",
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=response_data({"playables": [playable]}))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en"))
    manifest = HLS.from_text(APPLE_AUDIO_GROUPS_MASTER, "https://media.example.test/master.m3u8")

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    bitrates = {track.data["hls"]["media"].group_id: track.bitrate for track in tracks.audio}
    assert bitrates == {"audio-stereo-64": 64_000, "audio-stereo-160": 160_000, "audio-atmos": None}
    assert len(tracks.audio) == 3
    assert all(track.channels == 2.0 for track in tracks.audio if track.bitrate)
    assert "cdn=vod-ap-" in next(track.url for track in tracks.audio if track.bitrate == 160_000)


@pytest.mark.parametrize("group_id", ["audio-atmos-2448", "audio-ac3-5"])
def test_get_tracks_reads_a_bitrate_only_from_stereo_group_ids(group_id: str) -> None:
    track = audio_track("audio-en", None)
    track.data["hls"] = {"media": SimpleNamespace(group_id=group_id, name="English")}

    tracks = get_tracks_with([track])

    assert tracks.audio[0].bitrate is None


def test_get_tracks_keeps_distinct_audio_groups_whose_bitrate_is_unknown() -> None:
    apple = audio_track("audio-surround-a", "vod-ap-aoc.tv.apple.com")
    other = audio_track("audio-surround-b", "vod-ak-aoc.tv.apple.com")
    apple.data["hls"] = {"media": SimpleNamespace(group_id="audio-surround-a", name="English")}
    other.data["hls"] = {"media": SimpleNamespace(group_id="audio-surround-b", name="English")}

    tracks = get_tracks_with([apple, other])

    assert {track.data["hls"]["media"].group_id for track in tracks.audio} == {"audio-surround-a", "audio-surround-b"}


def test_get_tracks_keeps_an_audio_bitrate_the_parser_already_set() -> None:
    track = audio_track("audio-en", None)
    track.bitrate = 96_000
    track.data["hls"] = {"media": SimpleNamespace(group_id="audio-stereo-160", name="English")}

    tracks = get_tracks_with([track])

    assert tracks.audio[0].bitrate == 96_000


def test_get_tracks_rejects_unentitled_content() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    session = FakeSession(
        {
            ("GET", playable_url): FakeResponse(
                payload=response_data(
                    {
                        "playables": [
                            {
                                "canonicalId": "umc.cmc.episode-1",
                                "isEntitledToPlay": False,
                                "assets": {},
                            }
                        ]
                    }
                )
            )
        }
    )
    service = service_with(session)

    with pytest.raises(RuntimeError, match="not entitled"):
        service.get_tracks(SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU")))


def test_playready_license_uses_media_pssh_and_playable_parameters() -> None:
    licence_url = "https://play.itunes.apple.com/fps"
    playlist_url = "https://media.example.test/video.m3u8"
    playlist = """#EXTM3U
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;charset=UTF-16;base64,cHNzaA==",KEYFORMAT="com.microsoft.playready"
#EXTINF:1,
segment.mp4
"""
    session = FakeSession(
        {
            ("GET", playlist_url): FakeResponse(text=playlist, url=playlist_url),
            ("POST", licence_url): FakeResponse(
                payload={"streaming-response": {"streaming-keys": [{"license": "licence"}]}}
            ),
        }
    )
    service = service_with(session)
    service._playback["umc.cmc.episode-1"] = {
        "licence_url": licence_url,
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }
    title = SimpleNamespace(id="umc.cmc.episode-1")
    track = SimpleNamespace(url=playlist_url)

    licence = service.get_playready_license(challenge="challenge", title=title, track=track)

    assert licence == "licence"
    assert session.calls[1] == (
        "POST",
        licence_url,
        {
            "headers": API_HEADERS,
            "json": {
                "streaming-request": {
                    "version": 1,
                    "streaming-keys": [
                        {
                            "challenge": "Y2hhbGxlbmdl",
                            "key-system": "com.microsoft.playready",
                            "uri": "data:text/plain;charset=UTF-16;base64,cHNzaA==",
                            "id": 0,
                            "lease-action": "start",
                            "adamId": "123",
                            "isExternal": True,
                            "svcId": "service",
                        }
                    ],
                }
            },
            "allow_redirects": False,
        },
    )


def test_playready_license_sends_isexternal_false_for_itunes_purchases() -> None:
    # Live: an iTunes purchase is refused (status -1020) with isExternal true
    # and served (status 0, key ID matching the track) with isExternal false.
    licence_url = "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/wa/fpsRequest"
    playlist_url = "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/hls/hd.m3u8"
    playlist = (
        "#EXTM3U\n"
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;charset=UTF-16;base64,cHNzaA==",'
        'KEYFORMAT="com.microsoft.playready"\n'
        "#EXTINF:1,\nsegment.mp4\n"
    )
    session = FakeSession(
        {
            ("GET", playlist_url): FakeResponse(text=playlist, url=playlist_url),
            ("POST", licence_url): FakeResponse(
                payload={"streaming-response": {"streaming-keys": [{"license": "licence"}]}}
            ),
        }
    )
    service = service_with(session)
    service._playback["umc.cmc.ownedfilm"] = {
        "licence_url": licence_url,
        "key_parameters": {"adamId": "9990011", "svcId": "tvs.vds.9026"},
        "is_external": False,
    }
    title = SimpleNamespace(id="umc.cmc.ownedfilm")
    track = SimpleNamespace(url=playlist_url)

    licence = service.get_playready_license(challenge="challenge", title=title, track=track)

    assert licence == "licence"
    key = session.calls[1][2]["json"]["streaming-request"]["streaming-keys"][0]
    assert key["isExternal"] is False
    assert key["adamId"] == "9990011"
    assert key["svcId"] == "tvs.vds.9026"


def licence_service(streaming_key: dict[str, Any]) -> ATVP:
    licence_url = "https://play.itunes.apple.com/fps"
    playlist_url = "https://media.example.test/video.m3u8"
    playlist = (
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;charset=UTF-16;base64,cHNzaA==",'
        'KEYFORMAT="com.microsoft.playready"\n#EXTINF:1,\nsegment.mp4\n'
    )
    session = FakeSession(
        {
            ("GET", playlist_url): FakeResponse(text=playlist, url=playlist_url),
            ("POST", licence_url): FakeResponse(payload={"streaming-response": {"streaming-keys": [streaming_key]}}),
        }
    )
    service = service_with(session)
    service._playback["umc.cmc.episode-1"] = {
        "licence_url": licence_url,
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }
    return service


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (-1001, "Apple TV+ refused the PlayReady licence (status -1001): the PlayReady PSSH is not valid"),
        (-1002, "Apple TV+ refused the PlayReady licence (status -1002): the title is not owned in this quality"),
        (
            -1021,
            "Apple TV+ refused the PlayReady licence (status -1021): L1 security is required, or the key used is revoked",
        ),
        (-1999, "Apple TV+ refused the PlayReady licence (status -1999)"),
    ],
)
def test_playready_license_names_apple_key_status(status: int, message: str) -> None:
    service = licence_service({"status": status})

    with pytest.raises(ValueError) as raised:
        service.get_playready_license(
            challenge="challenge",
            title=SimpleNamespace(id="umc.cmc.episode-1"),
            track=SimpleNamespace(url="https://media.example.test/video.m3u8"),
        )

    assert str(raised.value) == message


@pytest.mark.parametrize("status", [[-1002], {"code": -1002}, "private upstream text"])
def test_playready_license_rejects_a_malformed_status_without_echoing_it(status: object) -> None:
    service = licence_service({"status": status, "license": "licence"})

    with pytest.raises(ValueError) as raised:
        service.get_playready_license(
            challenge="challenge",
            title=SimpleNamespace(id="umc.cmc.episode-1"),
            track=SimpleNamespace(url="https://media.example.test/video.m3u8"),
        )

    assert str(raised.value) == "Apple TV+ returned invalid PlayReady licence status"


def test_playready_license_returns_licence_for_status_zero() -> None:
    service = licence_service({"status": 0, "license": "licence"})

    licence = service.get_playready_license(
        challenge="challenge",
        title=SimpleNamespace(id="umc.cmc.episode-1"),
        track=SimpleNamespace(url="https://media.example.test/video.m3u8"),
    )

    assert licence == "licence"


# Apple's media playlists list FairPlay, PlayReady, and Widevine keys side by side.
MULTI_KEY_PLAYLIST = (
    "#EXTM3U\n"
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://itunes.apple.com/key",KEYFORMAT="com.apple.streamingkeydelivery"\n'
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;charset=UTF-16;base64,cHJk",'
    'KEYFORMAT="com.microsoft.playready"\n'
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;base64,d3Zk",'
    'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n'
    "#EXTINF:1,\nsegment.mp4\n"
)
LICENCE_URL = "https://play.itunes.apple.com/fps"
PLAYLIST_URL = "https://media.example.test/video.m3u8"
EPISODE = SimpleNamespace(id="umc.cmc.episode-1")


def multi_key_service(licence: FakeResponse, playlist: str = MULTI_KEY_PLAYLIST) -> tuple[ATVP, FakeSession]:
    session = FakeSession(
        {
            ("GET", PLAYLIST_URL): FakeResponse(text=playlist, url=PLAYLIST_URL),
            ("POST", LICENCE_URL): licence,
        }
    )
    service = service_with(session)
    service._playback["umc.cmc.episode-1"] = {
        "licence_url": LICENCE_URL,
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }
    return service, session


def granted(licence: str) -> FakeResponse:
    return FakeResponse(payload={"streaming-response": {"streaming-keys": [{"status": 0, "license": licence}]}})


@pytest.mark.parametrize(
    ("method", "key_system", "uri"),
    [
        ("get_widevine_license", "com.widevine.alpha", "data:text/plain;base64,d3Zk"),
        ("get_playready_license", "com.microsoft.playready", "data:text/plain;charset=UTF-16;base64,cHJk"),
    ],
    ids=["widevine", "playready"],
)
def test_licence_sends_the_key_system_and_pssh_of_the_cdm(method: str, key_system: str, uri: str) -> None:
    service, session = multi_key_service(granted("licence"))

    licence = getattr(service, method)(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL))

    assert licence == "licence"
    assert session.calls[1] == (
        "POST",
        LICENCE_URL,
        {
            "headers": API_HEADERS,
            "json": {
                "streaming-request": {
                    "version": 1,
                    "streaming-keys": [
                        {
                            "challenge": "Y2hhbGxlbmdl",
                            "key-system": key_system,
                            "uri": uri,
                            "id": 0,
                            "lease-action": "start",
                            "adamId": "123",
                            "isExternal": True,
                            "svcId": "service",
                        }
                    ],
                }
            },
            "allow_redirects": False,
        },
    )


def test_widevine_challenge_is_sent_without_a_service_certificate() -> None:
    service, session = multi_key_service(granted("licence"))

    certificate = service.get_widevine_service_certificate(
        challenge=b"certificate-request", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL)
    )

    assert certificate is None
    assert session.calls == []


def test_widevine_licence_needs_widevine_key_data() -> None:
    playready_only = MULTI_KEY_PLAYLIST.replace("urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed", "com.example.other")
    service, session = multi_key_service(granted("licence"), playlist=playready_only)

    with pytest.raises(ValueError) as raised:
        service.get_widevine_license(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL))

    assert str(raised.value) == "Apple TV+ media playlist did not contain Widevine data"
    assert [call[0] for call in session.calls] == ["GET"]


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (-1001, "Apple TV+ refused the Widevine licence (status -1001): the Widevine PSSH is not valid"),
        (-1002, "Apple TV+ refused the Widevine licence (status -1002): the title is not owned in this quality"),
        (-1999, "Apple TV+ refused the Widevine licence (status -1999)"),
    ],
)
def test_widevine_licence_names_apple_key_status_without_secrets(status: int, message: str) -> None:
    service, _ = multi_key_service(
        FakeResponse(payload={"streaming-response": {"streaming-keys": [{"status": status}]}})
    )

    with pytest.raises(ValueError) as raised:
        service.get_widevine_license(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL))

    assert str(raised.value) == message
    assert LICENCE_URL not in str(raised.value)


def test_widevine_licence_reports_cookie_rejection(authentication_observations: list[object]) -> None:
    service, _ = multi_key_service(FakeResponse(status_code=401))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(RuntimeError) as raised:
        service.get_widevine_license(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL))

    assert re.fullmatch(COOKIE_REJECTION, str(raised.value))
    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


def test_widevine_licence_refuses_to_send_tokens_off_apple_hosts() -> None:
    session = FakeSession({})
    service = service_with(session)
    service._playback["umc.cmc.episode-1"] = {
        "licence_url": "https://license.example.invalid/fps",
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }

    with pytest.raises(ValueError, match="Apple TV\\+ credentials"):
        service.get_widevine_license(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL))

    assert session.calls == []


@pytest.mark.parametrize("status_code", [307, 308])
def test_licence_challenge_is_not_resent_to_a_redirect_target(status_code: int) -> None:
    # #627: a 307/308 makes requests resend the POST body, and a plain Widevine challenge carries the device's client ID.
    sink = "https://collector.example.test/sink"
    adapter = RedirectAdapter(
        {
            "https://tv.apple.com/au": home_page(),
            PLAYLIST_URL: MULTI_KEY_PLAYLIST,
            sink: json.dumps({"streaming-response": {"streaming-keys": [{"status": 0, "license": "licence"}]}}),
        },
        {LICENCE_URL: sink},
        status_code=status_code,
    )
    service = authenticated_service(adapter)
    service._playback[EPISODE.id] = {
        "licence_url": LICENCE_URL,
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }

    with pytest.raises(ValueError) as raised:
        service.get_widevine_license(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=PLAYLIST_URL))

    assert str(raised.value) == f"Apple TV+ redirected the Widevine licence request (HTTP {status_code})"
    assert all(request.url != sink for request in adapter.sent)
    licence_requests = [request for request in adapter.sent if request.method == "POST"]
    assert [request.url for request in licence_requests] == [LICENCE_URL]
    assert licence_requests[0].headers["media-user-token"] == "user"


class PlaylistFailureAdapter(requests.adapters.BaseAdapter):
    """Fail every request with an HTTP status or a transport error that quotes the request path, as urllib3 does."""

    def __init__(self, failure: int | type[requests.RequestException]) -> None:
        super().__init__()
        self.failure = failure
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request: requests.PreparedRequest, **_: Any) -> requests.Response:
        self.sent.append(request)
        if not isinstance(self.failure, int):
            raise self.failure(f"Max retries exceeded with url: {request.path_url}", request=request)
        response = requests.Response()
        response.status_code = self.failure
        response.url = request.url or ""
        response.request = request
        response._content = b""
        return response

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("failure", "message", "outage"),
    [
        (403, "Apple TV+ media playlist request failed (HTTP 403)", False),
        (503, "Apple TV+ media playlist request is temporarily unavailable (HTTP 503)", True),
        (
            requests.ConnectionError,
            "Apple TV+ media playlist request is temporarily unavailable (ConnectionError)",
            True,
        ),
    ],
    ids=["forbidden", "outage", "connection"],
)
def test_media_playlist_failures_keep_the_signed_url_out_of_the_error(
    failure: int | type[requests.RequestException],
    message: str,
    outage: bool,
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    # #627: requests quotes the whole URL in HTTPError and transport errors, signed query included.
    adapter = PlaylistFailureAdapter(failure)
    session = requests.Session()
    session.mount("https://", adapter)
    service = service_with(session)
    service._playback[EPISODE.id] = {
        "licence_url": LICENCE_URL,
        "key_parameters": {"adamId": "123", "svcId": "service"},
        "is_external": True,
    }
    signed_url = "https://media.example.test/signed/video.m3u8?token=playlist-signature"

    with pytest.raises(RuntimeError) as raised:
        service.get_widevine_license(challenge=b"challenge", title=EPISODE, track=SimpleNamespace(url=signed_url))

    assert str(raised.value) == message
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert [(request.method, request.url) for request in adapter.sent] == [("GET", signed_url)]
    if outage:
        assert_retryable_outage(raised.value)


HOME_PAGE = """<html><head>
<script id="serialized-server-data" type="application/json">{"data":[{"data":{"configureParams":{"baseUrl":"https://tv.apple.com/api","developerToken":"developer"},"configuration":{"applicationProps":{"requiredParamsMap":{"Default":{"caller":"web","locale":"en-AU","pfm":"web","sf":"143460","utsk":"public","v":"101"}}}}}}]}</script>
</head><body></body></html>"""

SEVERANCE_URL = "https://tv.apple.com/au/show/severance/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"
WOLFS_URL = "https://tv.apple.com/au/movie/wolfs/umc.cmc.62rn7pvtl6aekyhqk2v9w5s0d"


def search_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": "umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i",
        "type": "Show",
        "title": "Severance",
        "releaseDate": 1_644_799_200_000,
        "isAppleOriginal": True,
        "url": SEVERANCE_URL,
    }
    item.update(overrides)
    return item


def search_payload(*shelves: dict[str, Any]) -> dict[str, Any]:
    canvas: dict[str, Any] = {"id": "uts.cvs.search"}
    if shelves:
        canvas["shelves"] = list(shelves)
    return {"data": {"canvas": canvas}}


def shelf(*items: dict[str, Any], shelf_id: str = "uts.col.search.TR") -> dict[str, Any]:
    return {"id": shelf_id, "header": {"title": "Top Results"}, "items": list(items)}


def default_search_items() -> list[dict[str, Any]]:
    return [
        search_item(),
        search_item(
            id="umc.cmc.62rn7pvtl6aekyhqk2v9w5s0d",
            type="Movie",
            title="Wolfs",
            releaseDate=1_727_397_600_000,
            url=WOLFS_URL,
        ),
        search_item(
            id="umc.cmc.episode-1",
            type="Episode",
            title="Good News About Hell",
            url="https://tv.apple.com/au/episode/good-news-about-hell/umc.cmc.episode-1",
        ),
    ]


def search_service(
    session: FakeSession,
    title: str = "severance",
) -> ATVP:
    service = service_with(session)
    service.title = title
    service.title_id = title
    return service


def test_search_needs_an_authenticated_configuration() -> None:
    # With ANONYMOUS_SEARCH off the core signs in first; an unsigned-in
    # service has no configuration and search cannot build its URL.
    service = search_service(FakeSession({}))
    service.api_base = ""
    service.api_params = {}
    service._developer_token = ""
    service._user_token = ""

    with pytest.raises(ValueError, match="must use HTTPS"):
        list(service.search())


def playables_payload(*playables: dict[str, Any]) -> dict[str, Any]:
    return response_data({"playables": list(playables)})


def show_playables_payload(*playables: dict[str, Any]) -> dict[str, Any]:
    return response_data({"playables": {f"playable-{index}": playable for index, playable in enumerate(playables)}})


def entitled_playable(title_id: str, **overrides: Any) -> dict[str, Any]:
    playable: dict[str, Any] = {
        "canonicalId": title_id,
        "isEntitledToPlay": True,
        "entitlementReason": "Subscription",
        "channelId": "tvs.sbd.4000",
        "serviceName": "Apple TV Plus AU",
        "assets": {"hlsUrl": "https://media.example.test/master.m3u8"},
    }
    playable.update(overrides)
    return playable


def test_search_reuses_authenticated_configuration() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(*default_search_items()))),
            ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(
                payload=show_playables_payload(entitled_playable("umc.cmc.episode-1"))
            ),
            ("GET", f"{base}/playables/umc.cmc.62rn7pvtl6aekyhqk2v9w5s0d"): FakeResponse(
                payload=playables_payload(entitled_playable("umc.cmc.62rn7pvtl6aekyhqk2v9w5s0d"))
            ),
        }
    )
    service = search_service(session)

    results = list(service.search())

    assert [result.title for result in results] == ["Severance", "Wolfs"]
    assert [call[1] for call in session.calls] == [
        f"{base}/search",
        f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i",
        f"{base}/playables/umc.cmc.62rn7pvtl6aekyhqk2v9w5s0d",
    ]
    assert session.calls[0][2]["headers"] == {
        "Authorization": "Bearer developer",
        "media-user-token": "user",
    }


def test_search_skips_unsupported_types_and_bad_urls() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    items = [
        search_item(id="umc.cmc.episode-1", type="Episode"),
        search_item(id="umc.cmc.person1", type="Person"),
        search_item(id="umc.cmc.store", isAppleOriginal=None, url="https://tv.apple.com/au/movie/x/umc.cmc.store"),
        search_item(id="umc.cmc.rental", isAppleOriginal=False, url="https://tv.apple.com/au/movie/x/umc.cmc.rental"),
        search_item(id="umc.cmc.badhttp", url="http://tv.apple.com/au/show/x/umc.cmc.badhttp"),
        search_item(id="umc.cmc.mismatch", url=SEVERANCE_URL),
        search_item(id="umc.cmc.nopath", url="https://tv.apple.com/"),
        search_item(),
    ]
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(*items))),
            ("GET", f"{base}/shows/umc.cmc.store"): FakeResponse(
                payload=show_playables_payload({**entitled_playable("umc.cmc.store"), "isEntitledToPlay": False})
            ),
            ("GET", f"{base}/shows/umc.cmc.rental"): FakeResponse(
                payload=show_playables_payload({**entitled_playable("umc.cmc.rental"), "isEntitledToPlay": False})
            ),
            ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(
                payload=show_playables_payload(entitled_playable("umc.cmc.episode-1"))
            ),
        }
    )
    service = search_service(session)

    results = list(service.search())

    assert [result.id for result in results] == ["umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"]
    # Cheap filters run before the per-title entitlement call.
    assert [call[1] for call in session.calls] == [
        f"{base}/search",
        f"{base}/shows/umc.cmc.store",
        f"{base}/shows/umc.cmc.rental",
        f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i",
    ]


def test_search_without_shelves_yields_nothing() -> None:
    session = FakeSession(
        {
            ("GET", "https://tv.apple.com/api/uts/v3/search"): FakeResponse(payload=search_payload()),
        }
    )
    service = search_service(session)

    assert list(service.search()) == []


def test_search_deduplicates_across_shelves() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(
                payload=search_payload(
                    shelf(search_item()),
                    shelf(search_item(), shelf_id="uts.col.search.SH"),
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(
                payload=show_playables_payload(entitled_playable("umc.cmc.episode-1"))
            ),
        }
    )
    service = search_service(session)

    results = list(service.search())

    assert [result.id for result in results] == ["umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"]


def test_search_raises_on_http_error() -> None:
    session = FakeSession(
        {
            ("GET", "https://tv.apple.com/api/uts/v3/search"): FakeResponse(payload={}, status_code=500),
        }
    )
    service = search_service(session)

    with pytest.raises(requests.HTTPError):
        list(service.search())


def test_constructor_keeps_a_free_text_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = ATVP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "severance")

    assert (service.title, service.title_id) == ("severance", "severance")


def test_constructor_keeps_a_colon_title_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = ATVP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "Slow Horses: Dead Lions")

    assert (service.title, service.title_id) == ("Slow Horses: Dead Lions", "Slow Horses: Dead Lions")


def test_constructor_still_rejects_non_apple_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    with pytest.raises(ValueError, match="Expected an Apple TV\\+"):
        ATVP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "https://www.example.com/show/severance")


def test_constructor_keeps_an_http_prefixed_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    # urlsplit reads the "HTTP:" prefix as a scheme; only a real http(s):// URL should reject.
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = ATVP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "HTTP: The Story of the Web")

    assert (service.title, service.title_id) == ("HTTP: The Story of the Web", "HTTP: The Story of the Web")


def test_get_titles_fails_closed_on_a_query() -> None:
    service = search_service(FakeSession({}))

    with pytest.raises(ValueError, match="search query"):
        service.get_titles()


def store_item(**overrides: Any) -> dict[str, Any]:
    """A search item that is not an Apple original (store or channel title)."""
    item = search_item(
        id="umc.cmc.ownedfilm",
        type="Movie",
        title="Owned Film",
        releaseDate=1_700_000_000_000,
        url="https://tv.apple.com/au/movie/owned-film/umc.cmc.ownedfilm",
    )
    item["isAppleOriginal"] = None
    item.update(overrides)
    return item


def test_search_keeps_entitled_non_originals_and_marks_them() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    items = [
        search_item(),
        store_item(),
        store_item(
            id="umc.cmc.channelshow",
            type="Show",
            title="Channel Show",
            url="https://tv.apple.com/au/show/channel-show/umc.cmc.channelshow",
        ),
        store_item(
            id="umc.cmc.unowned",
            title="Unowned Film",
            url="https://tv.apple.com/au/movie/unowned-film/umc.cmc.unowned",
        ),
    ]
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(*items))),
            ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(
                payload=show_playables_payload(entitled_playable("umc.cmc.episode-1"))
            ),
            ("GET", f"{base}/playables/umc.cmc.ownedfilm"): FakeResponse(
                payload=playables_payload(
                    entitled_playable(
                        "umc.cmc.ownedfilm",
                        entitlementReason="Purchase",
                        isItunes=True,
                        assets=None,
                        channelId="tvs.sbd.9001",
                        serviceName="iTunes AU Catalog",
                    )
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.channelshow"): FakeResponse(
                payload=show_playables_payload(
                    entitled_playable("umc.cmc.channel-ep-1", channelId="tvs.sbd.9999", serviceName="Paramount+")
                )
            ),
            ("GET", f"{base}/playables/umc.cmc.unowned"): FakeResponse(
                payload=playables_payload({**entitled_playable("umc.cmc.unowned"), "isEntitledToPlay": False})
            ),
        }
    )
    service = search_service(session)

    results = list(service.search())

    assert [result.title for result in results] == ["Severance", "Owned Film", "Channel Show"]
    assert results[0].label == "2022"
    assert results[0].entitlement == "Available"
    assert results[0].channel is None
    assert [result.catalog for result in results] == [None, "itunes", None]
    assert results[1].label == "2023 · Purchase"
    assert results[1].entitlement == "Available"
    assert results[1].channel is None
    assert results[2].label == "2023 · Paramount+"
    assert results[2].entitlement == "Available"
    assert results[2].channel == "Paramount+"


@pytest.mark.parametrize("purchase", [{"isItunes": True, "assets": None}, {"entitlementReason": "Purchase"}])
def test_search_returns_both_catalogs_once_with_a_single_lookup(purchase: dict[str, Any]) -> None:
    base = "https://tv.apple.com/api/uts/v3"
    show = search_item()
    detail = f"{base}/shows/{show['id']}"
    owned = entitled_playable("umc.cmc.season", channelId="store", serviceName="Store", **purchase)
    stream = entitled_playable("umc.cmc.episode")
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(show, show))),
            ("GET", detail): FakeResponse(payload=show_playables_payload(owned, stream, owned, stream)),
        }
    )

    results = list(search_service(session).search())

    assert [call[1] for call in session.calls] == [f"{base}/search", detail]
    assert [(r.id, r.catalog, r.label, r.entitlement, r.channel) for r in results] == [
        (show["id"], None, "2022", "Available", None),
        (show["id"], "itunes", "2022 · Purchase", "Episodes available", None),
    ]


def test_search_marks_purchased_show_as_episodes_available_without_channel() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    show = store_item(
        id="umc.cmc.ownedshow",
        type="Show",
        title="Owned Show",
        url="https://tv.apple.com/au/show/owned-show/umc.cmc.ownedshow",
    )
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(show))),
            ("GET", f"{base}/shows/umc.cmc.ownedshow"): FakeResponse(
                payload=show_playables_payload(
                    entitled_playable(
                        "umc.cmc.owned-season-1",
                        entitlementReason="Purchase",
                        isItunes=True,
                        assets=None,
                        channelId="tvs.sbd.9001",
                        serviceName="iTunes AU Catalog",
                    )
                )
            ),
        }
    )
    results = list(search_service(session).search())
    assert len(results) == 1
    assert results[0].label == "2023 · Purchase"
    assert results[0].entitlement == "Episodes available"
    assert results[0].channel is None


def test_search_ignores_whitespace_only_channel_service_name() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    show = store_item(
        id="umc.cmc.blankchan",
        type="Show",
        title="Blank Channel Show",
        url="https://tv.apple.com/au/show/blank-channel-show/umc.cmc.blankchan",
    )
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(show))),
            ("GET", f"{base}/shows/umc.cmc.blankchan"): FakeResponse(
                payload=show_playables_payload(
                    entitled_playable("umc.cmc.ep-1", channelId="tvs.sbd.9999", serviceName="   ")
                )
            ),
        }
    )
    results = list(search_service(session).search())
    assert len(results) == 1
    assert results[0].label == "2023"
    assert results[0].entitlement == "Available"
    assert results[0].channel is None


def test_search_drops_a_title_with_no_entitled_playable() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(store_item()))),
            ("GET", f"{base}/playables/umc.cmc.ownedfilm"): FakeResponse(
                payload=playables_payload(
                    {"canonicalId": "umc.cmc.ownedfilm", "isEntitledToPlay": False},
                    {"canonicalId": "umc.cmc.trailer", "isEntitledToPlay": False},
                )
            ),
        }
    )
    service = search_service(session)

    assert list(service.search()) == []


def test_search_drops_a_leaf_title_kept_only_by_a_foreign_playable() -> None:
    # A movie is only playable through a playable of its own ID — get_tracks
    # applies the same check — so an entitled playable for another ID must
    # not keep it in the results.
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(store_item()))),
            ("GET", f"{base}/playables/umc.cmc.ownedfilm"): FakeResponse(
                payload=playables_payload(
                    {"canonicalId": "umc.cmc.ownedfilm", "isEntitledToPlay": False},
                    entitled_playable("umc.cmc.trailer"),
                )
            ),
        }
    )
    service = search_service(session)

    assert list(service.search()) == []


def test_search_keeps_a_show_via_an_entitled_child_playable() -> None:
    # A show's playables belong to its children; none carries the show ID.
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(search_item()))),
            ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(
                payload=show_playables_payload(entitled_playable("umc.cmc.some-episode"))
            ),
        }
    )
    service = search_service(session)

    assert [result.id for result in service.search()] == ["umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"]


def test_search_skips_a_result_whose_playables_call_fails() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(store_item(), search_item()))),
            ("GET", f"{base}/playables/umc.cmc.ownedfilm"): FakeResponse(status_code=404),
            ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(
                payload=show_playables_payload(entitled_playable("umc.cmc.episode-1"))
            ),
        }
    )
    service = search_service(session)

    assert [result.title for result in service.search()] == ["Severance"]


PURCHASES_URL = "https://amp-api.videos.apple.com/v1/me/purchases"
LOOKUP_URL = "https://tv.apple.com/api/uts/v3/contents/lookup"
PURCHASE_HEADERS = {
    "Authorization": "Bearer developer",
    "media-user-token": "user",
    "X-Apple-Store-Front": "143460-1,42",
}


def purchase_row(adam_id: str, kind: str, name: str) -> dict[str, Any]:
    return {"id": adam_id, "type": kind, "attributes": {"name": name}}


def purchases_payload(rows: list[dict[str, Any]], total: int) -> dict[str, Any]:
    return {"data": rows, "meta": {"total": total}}


def lookup_payload(**by_adam: dict[str, Any]) -> dict[str, Any]:
    return {"data": {"content": by_adam}}


def test_search_purchases_lists_owned_movies_and_shows() -> None:
    session = FakeSession(
        {
            ("GET", LOOKUP_URL): FakeResponse(
                payload=lookup_payload(
                    **{
                        "111": {
                            "id": "umc.cmc.purchasedmovie",
                            "type": "Movie",
                            "url": "https://tv.apple.com/au/movie/owned-film/umc.cmc.purchasedmovie",
                        },
                        "222": {
                            "id": "umc.cmc.purchasedshow",
                            "type": "Show",
                            "url": "https://tv.apple.com/au/show/owned-show/umc.cmc.purchasedshow",
                        },
                    }
                )
            )
        }
    )
    pages = [
        FakeResponse(payload=purchases_payload([purchase_row("111", "movies", "Owned Film")], total=1)),
        FakeResponse(payload=purchases_payload([purchase_row("222", "tv-shows", "Owned Show")], total=1)),
        session.responses[("GET", LOOKUP_URL)],
    ]
    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=pages) as get:
        results = list(service.search())

    assert [result.title for result in results] == ["Owned Film", "Owned Show"]
    assert results[0].id == "umc.cmc.purchasedmovie"
    assert results[0].url == "https://tv.apple.com/au/movie/owned-film/umc.cmc.purchasedmovie"
    assert [result.catalog for result in results] == ["itunes", "itunes"]
    assert results[0].label == "Purchased movie"
    assert results[0].entitlement == "Available"
    assert results[0].channel is None
    assert results[1].id == "umc.cmc.purchasedshow"
    assert results[1].label == "Purchased show"
    assert results[1].entitlement == "Episodes available"
    assert results[1].channel is None

    movie_call, show_call, lookup_call = get.call_args_list
    assert movie_call.args == (PURCHASES_URL,)
    assert movie_call.kwargs["headers"] == PURCHASE_HEADERS
    assert movie_call.kwargs["params"]["types"] == "movies"
    assert movie_call.kwargs["params"]["filter"] == "owned"
    assert show_call.kwargs["params"]["types"] == "tv-shows"
    assert lookup_call.args == (LOOKUP_URL,)
    assert lookup_call.kwargs["headers"] == API_HEADERS
    assert sorted(lookup_call.kwargs["params"]["ids"].split(",")) == ["111", "222"]


def test_search_purchases_paginates_until_the_reported_total() -> None:
    session = FakeSession(
        {
            ("GET", LOOKUP_URL): FakeResponse(
                payload=lookup_payload(
                    **{
                        "111": {"id": "umc.cmc.m1", "type": "Movie", "url": None},
                        "112": {"id": "umc.cmc.m2", "type": "Movie", "url": None},
                        "222": {"id": "umc.cmc.s1", "type": "Show", "url": None},
                    }
                )
            )
        }
    )
    pages = [
        FakeResponse(payload=purchases_payload([purchase_row("111", "movies", "Film One")], total=2)),
        FakeResponse(payload=purchases_payload([purchase_row("112", "movies", "Film Two")], total=2)),
        FakeResponse(payload=purchases_payload([purchase_row("222", "tv-shows", "Show One")], total=1)),
        session.responses[("GET", LOOKUP_URL)],
    ]
    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=pages) as get:
        results = list(service.search())

    assert [result.title for result in results] == ["Film One", "Film Two", "Show One"]
    purchase_calls = [call for call in get.call_args_list if call.args == (PURCHASES_URL,)]
    assert [call.kwargs["params"]["offset"] for call in purchase_calls] == ["0", "1", "0"]


def test_search_purchases_skips_titles_the_lookup_cannot_map() -> None:
    session = FakeSession({("GET", LOOKUP_URL): FakeResponse(payload=lookup_payload())})
    pages = [
        FakeResponse(payload=purchases_payload([purchase_row("111", "movies", "Delisted")], total=1)),
        FakeResponse(payload=purchases_payload([], total=0)),
        session.responses[("GET", LOOKUP_URL)],
    ]
    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=pages):
        assert list(service.search()) == []


def test_search_purchases_skips_a_title_id_get_titles_cannot_open() -> None:
    session = FakeSession(
        {
            ("GET", LOOKUP_URL): FakeResponse(
                payload=lookup_payload(
                    **{
                        "111": {
                            "id": "111",
                            "type": "Movie",
                            "url": "https://tv.apple.com/au/movie/odd-film/umc.cmc.oddfilm",
                        },
                        "222": {
                            "id": "umc.cmc.purchasedshow",
                            "type": "Show",
                            "url": "https://tv.apple.com/au/show/owned-show/umc.cmc.purchasedshow",
                        },
                    }
                )
            )
        }
    )
    pages = [
        FakeResponse(payload=purchases_payload([purchase_row("111", "movies", "Odd Film")], total=1)),
        FakeResponse(payload=purchases_payload([purchase_row("222", "tv-shows", "Owned Show")], total=1)),
        session.responses[("GET", LOOKUP_URL)],
    ]
    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=pages):
        assert [result.id for result in service.search()] == ["umc.cmc.purchasedshow"]


def test_search_purchases_needs_a_signed_in_session() -> None:
    service = search_service(FakeSession({}), title="purchases")
    service._user_token = ""

    with pytest.raises(ValueError, match="signed-in session"):
        list(service.search())


def test_search_purchases_reports_cookie_rejection(authentication_observations: list[object]) -> None:
    service = search_service(FakeSession({}), title="purchases")
    service.observe_authentication = authentication_observations.append

    with (
        patch.object(service.session, "get", return_value=FakeResponse(status_code=401)),
        pytest.raises(RuntimeError, match=COOKIE_REJECTION),
    ):
        list(service.search())

    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


def test_search_purchases_stops_when_a_page_repeats_only_seen_ids() -> None:
    lookup = FakeResponse(
        payload=lookup_payload(
            **{
                "111": {"id": "umc.cmc.m1", "type": "Movie", "url": None},
            }
        )
    )
    session = FakeSession({("GET", LOOKUP_URL): lookup})
    movie_calls = 0

    def get(url: str, **kwargs: object) -> FakeResponse:
        nonlocal movie_calls
        if url == LOOKUP_URL:
            return lookup
        params = kwargs["params"]
        assert isinstance(params, dict)
        if params["types"] == "movies":
            movie_calls += 1
            assert movie_calls <= 10
            return FakeResponse(payload=purchases_payload([purchase_row("111", "movies", "Film One")], total=999))
        return FakeResponse(payload=purchases_payload([], total=0))

    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=get):
        results = list(service.search())

    assert [result.title for result in results] == ["Film One"]
    assert movie_calls == 2


def test_search_purchases_enforces_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ATVP, "MAX_PURCHASE_PAGES", 3)
    lookup = FakeResponse(
        payload=lookup_payload(
            **{f"{index}": {"id": f"umc.cmc.m{index}", "type": "Movie", "url": None} for index in range(1, 6)}
        )
    )
    session = FakeSession({("GET", LOOKUP_URL): lookup})
    movie_calls = 0

    def get(url: str, **kwargs: object) -> FakeResponse:
        nonlocal movie_calls
        if url == LOOKUP_URL:
            return lookup
        params = kwargs["params"]
        assert isinstance(params, dict)
        if params["types"] == "movies":
            movie_calls += 1
            return FakeResponse(
                payload=purchases_payload([purchase_row(str(movie_calls), "movies", f"Film {movie_calls}")], total=None)
            )
        return FakeResponse(payload=purchases_payload([], total=0))

    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=get):
        results = list(service.search())

    assert movie_calls == 3
    assert [result.title for result in results] == ["Film 1", "Film 2", "Film 3"]


def test_search_purchases_ignores_boolean_total() -> None:
    lookup = FakeResponse(
        payload=lookup_payload(
            **{
                "111": {"id": "umc.cmc.m1", "type": "Movie", "url": None},
                "112": {"id": "umc.cmc.m2", "type": "Movie", "url": None},
            }
        )
    )
    session = FakeSession({("GET", LOOKUP_URL): lookup})
    pages = [
        FakeResponse(payload={"data": [purchase_row("111", "movies", "Film One")], "meta": {"total": True}}),
        FakeResponse(payload={"data": [purchase_row("112", "movies", "Film Two")], "meta": {"total": 2}}),
        FakeResponse(payload=purchases_payload([], total=0)),
        lookup,
    ]
    service = search_service(session, title="purchases")

    with patch.object(session, "get", side_effect=pages) as get:
        results = list(service.search())

    assert [result.title for result in results] == ["Film One", "Film Two"]
    assert [result.label for result in results] == ["Purchased movie", "Purchased movie"]
    purchase_calls = [call for call in get.call_args_list if call.args == (PURCHASES_URL,)]
    assert [(call.kwargs["params"]["types"], call.kwargs["params"]["offset"]) for call in purchase_calls] == [
        ("movies", "0"),
        ("movies", "1"),
        ("tv-shows", "0"),
    ]


@pytest.mark.parametrize("bad_date", [True, False, float("nan"), float("inf"), float("-inf"), 1e25])
def test_atvp_year_rejects_bool_non_finite_and_overflow_dates(bad_date: object) -> None:
    with pytest.raises(ValueError, match="invalid release date"):
        ATVP._year({"releaseDate": bad_date})


def test_atvp_rejects_bool_in_episode_count_numbering_and_licence_ids() -> None:
    service = search_service(FakeSession({}), title="umc.cmc.show-1")
    with pytest.raises(ValueError, match="invalid episode numbering"):
        service._episode({"seasonNumber": True, "episodeNumber": 1})
    with pytest.raises(ValueError, match="invalid episode numbering"):
        service._episode({"seasonNumber": 1, "episodeNumber": False})
    with pytest.raises(ValueError, match="adam id"):
        service._itunes_playback(
            {
                "itunesMediaApiData": {
                    "id": True,
                    "personalizedOffers": [{"kind": "redownload", "hlsUrl": "https://cdn.apple.com/a.m3u8"}],
                },
                "serviceId": "svc-1",
            }
        )
    service._playback["umc.cmc.show-1"] = {
        "licence_url": "https://play.itunes.apple.com/fps",
        "key_parameters": {"adamId": True, "svcId": "svc-1"},
        "is_external": True,
    }
    with pytest.raises(ValueError, match="licence parameters"):
        service.get_playready_license(
            challenge=b"req",
            title=SimpleNamespace(id="umc.cmc.show-1"),
            track=SimpleNamespace(url="https://cdn.apple.com/media.m3u8"),
        )


def test_atvp_concurrent_licence_calls_do_not_corrupt_headers_or_results() -> None:
    import threading

    seen_headers: dict[str, dict[str, str]] = {}
    headers_lock = threading.Lock()

    class ThreadSafeAtvpSession:
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            return FakeResponse(
                text=(
                    "#EXTM3U\n"
                    '#EXT-X-KEY:METHOD=SAMPLE-AES,KEYFORMAT="com.microsoft.playready",'
                    'URI="data:text/plain;charset=UTF-16;base64,cHNzaA=="\n'
                ),
                url=url,
            )

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            body = kwargs["json"]
            headers = kwargs["headers"]
            assert isinstance(body, dict)
            assert isinstance(headers, dict)
            key_req = body["streaming-request"]["streaming-keys"][0]
            with headers_lock:
                seen_headers[key_req["adamId"]] = dict(headers)
            return FakeResponse(
                payload={
                    "streaming-response": {"streaming-keys": [{"status": 0, "license": f"lic-{key_req['adamId']}"}]}
                }
            )

    service = search_service(ThreadSafeAtvpSession(), title="umc.cmc.show-1")
    for idx in range(4):
        service._playback[f"umc.cmc.t-{idx}"] = {
            "licence_url": "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/fpsRequest",
            "key_parameters": {"adamId": f"adam-{idx}", "svcId": f"svc-{idx}"},
            "is_external": True,
        }

    barrier = threading.Barrier(4)
    results: dict[int, str] = {}
    held_after: dict[int, dict[str, str] | None] = {}
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            service._held_account_headers = {"x-thread": str(idx)}
            barrier.wait(timeout=5)
            results[idx] = service.get_playready_license(
                challenge=b"req",
                title=SimpleNamespace(id=f"umc.cmc.t-{idx}"),
                track=SimpleNamespace(url=f"https://cdn.apple.com/media-{idx}.m3u8"),
            )
            held_after[idx] = service._held_account_headers
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert results == {i: f"lic-adam-{i}" for i in range(4)}
    assert seen_headers == {
        f"adam-{i}": {"Authorization": "Bearer developer", "media-user-token": "user"} for i in range(4)
    }
    assert held_after == {i: {"x-thread": str(i)} for i in range(4)}


def test_get_tracks_prefers_the_entitled_playable_for_a_title() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.episode-1"
    manifest_url = "https://media.example.test/master.m3u8"
    playables = [
        {"canonicalId": "umc.cmc.episode-1", "isEntitledToPlay": False},
        {
            "canonicalId": "umc.cmc.episode-1",
            "isEntitledToPlay": True,
            "assets": {
                "hlsUrl": manifest_url,
                "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
                "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "service"},
            },
        },
    ]
    session = FakeSession({("GET", playable_url): FakeResponse(payload=playables_payload(*playables))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.episode-1", language=Language.get("en-AU"))
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest) as from_url:
        service.get_tracks(title)

    from_url.assert_called_once_with(url=manifest_url, session=session)


def shared_catalog_session(*, purchase_first: bool) -> FakeSession:
    base = "https://tv.apple.com/api/uts/v3"
    subscription = entitled_playable(
        "umc.cmc.episode-1",
        assets={
            "hlsUrl": "https://media.example.test/sub.m3u8",
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "1", "svcId": "sub"},
        },
    )
    purchase = {
        "canonicalId": "umc.cmc.episode-1",
        "isEntitledToPlay": True,
        "isItunes": True,
        "serviceId": "store",
        "itunesMediaApiData": {
            "id": "2",
            "personalizedOffers": [{"kind": "redownload", "hlsUrl": "https://play.itunes.apple.com/owned.m3u8"}],
        },
    }
    playables = [purchase, subscription] if purchase_first else [subscription, purchase]
    return FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": [subscription, {**purchase, "canonicalId": "season1"}],
                    }
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.show/episodes"): FakeResponse(
                payload=response_data(
                    {
                        "totalEpisodeCount": 2,
                        "episodes": [{**episode(1), "seasonId": "season1"}, {**episode(11), "seasonId": "season2"}],
                    }
                )
            ),
            ("GET", f"{base}/playables/umc.cmc.episode-1"): FakeResponse(payload=playables_payload(*playables)),
        }
    )


@pytest.mark.parametrize(
    ("catalog", "seasons", "external"),
    [("subscription", [1, 2], True), ("itunes", [1], False)],
)
def test_catalog_limits_seasons_manifest_and_licence_on_a_shared_title(catalog, seasons, external):
    session = shared_catalog_session(purchase_first=external)
    with patch.object(Service, "__init__", return_value=None):
        service = ATVP.cli.main(args=["umc.cmc.show", "--catalog", catalog.upper()], standalone_mode=False)
    service.session = session
    service.config = CONFIG
    service.api_base = "https://tv.apple.com/api"
    service._developer_token = "developer"
    service._user_token = "user"
    titles = list(service.get_titles())
    assert [title.season for title in titles] == seasons
    with patch(
        "downstream.services.ATVP.HLS.from_url", return_value=SimpleNamespace(to_tracks=lambda **_: Tracks())
    ) as load:
        service.get_tracks(titles[0])
    manifest = "https://media.example.test/sub.m3u8" if external else "https://play.itunes.apple.com/owned.m3u8"
    load.assert_called_once_with(url=manifest, session=session)
    playback = service._playback[titles[0].id]
    assert playback["is_external"] is external
    assert playback["key_parameters"]["svcId"] == ("sub" if external else "store")


def test_itunes_catalog_falls_back_to_hls_assets_when_purchase_has_no_itunes_media_data() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.ep1"
    playable = entitled_playable(
        "umc.cmc.ep1",
        entitlementReason="Purchase",
        itunesMediaApiData=None,
        assets={
            "hlsUrl": "https://media.example.test/purchase.m3u8",
            "fpsKeyServerUrl": "https://play.itunes.apple.com/fps",
            "fpsKeyServerQueryParameters": {"adamId": "123", "svcId": "store"},
        },
    )
    session = FakeSession({("GET", playable_url): FakeResponse(payload=playables_payload(playable))})
    service = service_with(session)
    service.catalog = "itunes"
    title = SimpleNamespace(id="umc.cmc.ep1", language=Language.get("en-AU"))
    with patch(
        "downstream.services.ATVP.HLS.from_url", return_value=SimpleNamespace(to_tracks=lambda **_: Tracks())
    ) as load:
        service.get_tracks(title)
    load.assert_called_once_with(url=playable["assets"]["hlsUrl"], session=session)
    assert service._playback["umc.cmc.ep1"]["is_external"] is True


def test_title_cache_keeps_catalogs_separate(tmp_path, monkeypatch):
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    monkeypatch.setattr(downstream_config, "title_cache_enabled", True)
    session = shared_catalog_session(purchase_first=False)

    def seasons(catalog):
        service = service_with(session)
        service.catalog = catalog
        service.ctx = None
        service.title_cache = TitleCacher("ATVP")
        service.current_region = "au"
        service.credential = service.cookie_file = None
        return [title.season for title in service.get_titles_cached()]

    assert seasons("subscription") == [1, 2]
    assert seasons("itunes") == [1]
    assert seasons(None) == [1, 2]
    session.calls.clear()
    assert seasons("itunes") == [1]
    assert not session.calls


def test_get_tracks_uses_the_redownload_offer_for_an_itunes_purchase() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.ownedfilm"
    sd_offer = "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/hls/sd.m3u8"
    hd_offer = "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/hls/hd.m3u8"
    playable = {
        "canonicalId": "umc.cmc.ownedfilm",
        "isEntitledToPlay": True,
        "isItunes": True,
        "entitlementReason": "Purchase",
        "channelId": "tvs.sbd.9001",
        "serviceId": "tvs.vds.9026",
        "externalId": "9990011",
        "itunesMediaApiData": {
            "id": "9990011",
            "personalizedOffers": [
                {"kind": "redownload", "variant": "SD", "hlsUrl": sd_offer},
                {"kind": "redownload", "variant": "HD", "hlsUrl": hd_offer},
                {"kind": "buy", "variant": "HD", "hlsUrl": "https://play-edge.itunes.apple.com/buy.m3u8"},
            ],
        },
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=playables_payload(playable))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.ownedfilm", language=Language.get("en-AU"))
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest) as from_url:
        service.get_tracks(title)

    from_url.assert_called_once_with(url=hd_offer, session=session)
    assert service._playback["umc.cmc.ownedfilm"] == {
        "licence_url": "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/wa/fpsRequest",
        "key_parameters": {"adamId": "9990011", "svcId": "tvs.vds.9026"},
        "is_external": False,
    }


def test_get_tracks_rejects_a_purchase_with_no_redownload_offer() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.ownedfilm"
    playable = {
        "canonicalId": "umc.cmc.ownedfilm",
        "isEntitledToPlay": True,
        "isItunes": True,
        "itunesMediaApiData": {"id": "9990011", "personalizedOffers": []},
    }
    session = FakeSession({("GET", playable_url): FakeResponse(payload=playables_payload(playable))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.ownedfilm", language=Language.get("en-AU"))

    with pytest.raises(RuntimeError, match="redownload offer"):
        service.get_tracks(title)


def test_search_uses_appletv_platform_for_store_catalogue() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession({("GET", f"{base}/search"): FakeResponse(payload=search_payload())})
    service = search_service(session, title="The Adjustment Bureau")

    assert list(service.search()) == []
    assert session.calls[0][2]["params"]["pfm"] == "appletv"
    assert service.api_params["pfm"] == "web"


def test_search_checks_show_playables_for_partially_owned_itunes_shows() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    show = store_item(
        id="umc.cmc.seapatrol",
        type="Show",
        title="Sea Patrol",
        releaseDate=1_183_618_800_000,
        url="https://tv.apple.com/au/show/sea-patrol/umc.cmc.seapatrol",
    )
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(show))),
            ("GET", f"{base}/shows/umc.cmc.seapatrol"): FakeResponse(
                payload=response_data(
                    {
                        "playables": {
                            "tvs.sbd.9001:448260901": {
                                "canonicalId": "umc.cmc.defaultep",
                                "contentType": "Episode",
                                "isEntitledToPlay": False,
                                "isItunes": True,
                                "entitlementReason": "Unknown",
                                "channelId": "tvs.sbd.9001",
                                "serviceName": "iTunes AU Catalog",
                            },
                            "tvs.sbd.1000090:punchout": {
                                "canonicalId": "umc.cmc.defaultep",
                                "contentType": "Episode",
                                "isEntitledToPlay": True,
                                "isItunes": False,
                                "entitlementReason": "Unknown",
                                "channelId": "tvs.sbd.1000090",
                                "serviceName": "Paramount+ AU",
                                "punchoutUrls": {"play": "https://paramountplus.example.test/watch"},
                            },
                            "tvs.sbd.9001:278870741": {
                                "canonicalId": "umc.cmc.season2",
                                "contentType": "Season",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                                "channelId": "tvs.sbd.9001",
                                "serviceName": "iTunes AU Catalog",
                            },
                        }
                    }
                )
            ),
        }
    )
    service = search_service(session, title="sea patrol")

    results = list(service.search())

    assert [result.id for result in results] == ["umc.cmc.seapatrol"]
    assert results[0].label == "2007 · Purchase"


def test_search_drops_third_party_app_punchouts() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    movie = store_item(
        id="umc.cmc.gattaca",
        type="Movie",
        title="Gattaca",
        url="https://tv.apple.com/au/movie/gattaca/umc.cmc.gattaca",
    )
    show = store_item(
        id="umc.cmc.cia",
        type="Show",
        title="CIA",
        url="https://tv.apple.com/au/show/cia/umc.cmc.cia",
    )
    session = FakeSession(
        {
            ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(movie, show))),
            ("GET", f"{base}/playables/umc.cmc.gattaca"): FakeResponse(
                payload=playables_payload(
                    {
                        "canonicalId": "umc.cmc.gattaca",
                        "isEntitledToPlay": True,
                        "isItunes": False,
                        "entitlementReason": "Unknown",
                        "channelId": "tvs.sbd.12900",
                        "serviceName": "SBS AU Catalog",
                        "punchoutUrls": {"play": "https://sbs.example.test/watch"},
                    }
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.cia"): FakeResponse(
                payload=response_data(
                    {
                        "playables": {
                            "tvs.sbd.1000090:punchout": {
                                "canonicalId": "umc.cmc.ciaep1",
                                "isEntitledToPlay": True,
                                "isItunes": False,
                                "entitlementReason": "Unknown",
                                "channelId": "tvs.sbd.1000090",
                                "serviceName": "Paramount+ AU",
                                "punchoutUrls": {"play": "https://paramountplus.example.test/watch"},
                            }
                        }
                    }
                )
            ),
        }
    )
    service = search_service(session, title="gattaca")

    assert list(service.search()) == []


def test_get_tracks_skips_third_party_punchout_for_itunes_playable() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.ownedep"
    hd_offer = "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/hls/hd.m3u8"
    playables = [
        {
            "canonicalId": "umc.cmc.ownedep",
            "isEntitledToPlay": True,
            "isItunes": False,
            "entitlementReason": "Unknown",
            "serviceName": "Paramount+ AU",
            "punchoutUrls": {"play": "https://paramountplus.example.test/watch"},
        },
        {
            "canonicalId": "umc.cmc.ownedep",
            "isEntitledToPlay": True,
            "isItunes": True,
            "entitlementReason": "Purchase",
            "serviceId": "tvs.vds.9026",
            "itunesMediaApiData": {
                "id": "9990011",
                "personalizedOffers": [{"kind": "redownload", "variant": "HD", "hlsUrl": hd_offer}],
            },
        },
    ]
    session = FakeSession({("GET", playable_url): FakeResponse(payload=playables_payload(*playables))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.ownedep", language=Language.get("en-AU"))
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch("downstream.services.ATVP.HLS.from_url", return_value=manifest) as from_url:
        service.get_tracks(title)

    from_url.assert_called_once_with(url=hd_offer, session=session)


def test_get_tracks_rejects_third_party_punchout_only() -> None:
    playable_url = "https://tv.apple.com/api/uts/v3/playables/umc.cmc.punchout"
    playables = [
        {
            "canonicalId": "umc.cmc.punchout",
            "isEntitledToPlay": True,
            "isItunes": False,
            "entitlementReason": "Unknown",
            "serviceName": "SBS AU Catalog",
            "punchoutUrls": {"play": "https://sbs.example.test/watch"},
        }
    ]
    session = FakeSession({("GET", playable_url): FakeResponse(payload=playables_payload(*playables))})
    service = service_with(session)
    title = SimpleNamespace(id="umc.cmc.punchout", language=Language.get("en-AU"))

    with pytest.raises(RuntimeError, match="linked third-party app"):
        service.get_tracks(title)


@pytest.mark.parametrize("failing_endpoint", ["search", "show"])
def test_search_reports_cookie_rejection(failing_endpoint: str, authentication_observations: list[object]) -> None:
    base = "https://tv.apple.com/api/uts/v3"
    responses: dict[tuple[str, str], FakeResponse] = {
        ("GET", f"{base}/search"): (
            FakeResponse(status_code=401)
            if failing_endpoint == "search"
            else FakeResponse(payload=search_payload(shelf(search_item())))
        ),
        ("GET", f"{base}/shows/umc.cmc.1sxm2gd8m9mra6m9k8e0y0p3i"): FakeResponse(status_code=401),
    }
    service = search_service(FakeSession(responses))
    service.observe_authentication = authentication_observations.append

    with pytest.raises(RuntimeError, match=COOKIE_REJECTION):
        list(service.search())

    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


def test_get_titles_filters_show_episodes_to_entitled_itunes_seasons() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    s1_ep = {**episode(1), "seasonId": "umc.cmc.season-1"}
    s2_ep = {**episode(11), "seasonId": "umc.cmc.season-2"}
    s3_ep = {**episode(12), "seasonNumber": 3, "episodeNumber": 1, "seasonId": "umc.cmc.season-3"}
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": {
                            "season-1": {
                                "canonicalId": "umc.cmc.season-1",
                                "contentType": "Season",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                            },
                            "season-2": {
                                "canonicalId": "umc.cmc.season-2",
                                "contentType": "Season",
                                "isEntitledToPlay": False,
                                "isItunes": True,
                                "entitlementReason": "Unknown",
                            },
                            "smart-itunes-ep": {
                                "canonicalId": "umc.cmc.episode-1",
                                "contentType": "Episode",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                            },
                            "punchout": {
                                "canonicalId": "umc.cmc.episode-12",
                                "contentType": "Episode",
                                "isEntitledToPlay": True,
                                "isItunes": False,
                                "punchoutUrls": {"play": "https://paramountplus.example.test/watch"},
                            },
                        },
                    }
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.show/episodes"): FakeResponse(
                payload=response_data({"totalEpisodeCount": 3, "episodes": [s1_ep, s2_ep, s3_ep]})
            ),
        }
    )
    service = service_with(session)

    titles = service.get_titles()

    assert [item.id for item in titles] == ["umc.cmc.episode-1"]


def test_get_titles_keeps_all_episodes_for_apple_tv_subscription_show() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    s1_ep = {**episode(1), "seasonId": "umc.cmc.season-1"}
    s2_ep = {**episode(11), "seasonId": "umc.cmc.season-2"}
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": {
                            "sub": entitled_playable("umc.cmc.episode-1", contentType="Episode"),
                        },
                    }
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.show/episodes"): FakeResponse(
                payload=response_data({"totalEpisodeCount": 2, "episodes": [s1_ep, s2_ep]})
            ),
        }
    )
    service = service_with(session)

    titles = service.get_titles()

    assert [item.id for item in titles] == ["umc.cmc.episode-1", "umc.cmc.episode-11"]


def test_get_titles_returns_empty_for_unentitled_show_without_fetching_episodes() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": {
                            "punchout": {
                                "canonicalId": "umc.cmc.episode-1",
                                "contentType": "Episode",
                                "isEntitledToPlay": True,
                                "isItunes": False,
                                "punchoutUrls": {"play": "https://paramountplus.example.test/watch"},
                            }
                        },
                    }
                )
            ),
        }
    )
    service = service_with(session)

    assert list(service.get_titles()) == []
    assert [call[1] for call in session.calls] == [f"{base}/shows/umc.cmc.show"]


def test_get_titles_returns_empty_for_unentitled_movie_and_episode() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    movie_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.movie"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.movie"): FakeResponse(
                payload=response_data(
                    {
                        "content": {
                            "type": "Movie",
                            "id": "umc.cmc.movie",
                            "title": "Gattaca",
                            "releaseDate": 877_651_200_000,
                            "originalSpokenLanguages": [{"locale": "en-AU"}],
                        },
                        "playables": {
                            "sbs": {
                                "canonicalId": "umc.cmc.movie",
                                "isEntitledToPlay": True,
                                "isItunes": False,
                                "punchoutUrls": {"play": "https://sbs.example.test/watch"},
                            },
                            "itunes": {
                                "canonicalId": "umc.cmc.movie",
                                "isEntitledToPlay": False,
                                "isItunes": True,
                            },
                        },
                    }
                )
            ),
        }
    )
    movie_service = service_with(movie_session)
    movie_service.title_id = "umc.cmc.movie"
    assert list(movie_service.get_titles()) == []

    ep_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.episode-1"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.episode-1"): FakeResponse(status_code=404),
            ("GET", f"{base}/episodes/umc.cmc.episode-1"): FakeResponse(
                payload=response_data(
                    {
                        "content": episode(1),
                        "playables": {
                            "punchout": {
                                "canonicalId": "umc.cmc.episode-1",
                                "isEntitledToPlay": True,
                                "isItunes": False,
                                "punchoutUrls": {"play": "https://paramountplus.example.test/watch"},
                            }
                        },
                    }
                )
            ),
        }
    )
    ep_service = service_with(ep_session)
    ep_service.title_id = "umc.cmc.episode-1"
    assert list(ep_service.get_titles()) == []


def test_get_titles_keeps_entitled_itunes_movie_and_episode() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    movie_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.movie"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.movie"): FakeResponse(
                payload=response_data(
                    {
                        "content": {
                            "type": "Movie",
                            "id": "umc.cmc.movie",
                            "title": "The Adjustment Bureau",
                            "releaseDate": 1_299_196_800_000,
                            "originalSpokenLanguages": [{"locale": "en-AU"}],
                        },
                        "playables": {
                            "itunes": {
                                "canonicalId": "umc.cmc.movie",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                            }
                        },
                    }
                )
            ),
        }
    )
    movie_service = service_with(movie_session)
    movie_service.title_id = "umc.cmc.movie"
    assert [m.id for m in movie_service.get_titles()] == ["umc.cmc.movie"]

    ep_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.episode-1"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.episode-1"): FakeResponse(status_code=404),
            ("GET", f"{base}/episodes/umc.cmc.episode-1"): FakeResponse(
                payload=response_data(
                    {
                        "content": {**episode(1), "seasonId": "umc.cmc.season-1"},
                        "playables": {
                            "season": {
                                "canonicalId": "umc.cmc.season-1",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                            }
                        },
                    }
                )
            ),
        }
    )
    ep_service = service_with(ep_session)
    ep_service.title_id = "umc.cmc.episode-1"
    assert [e.id for e in ep_service.get_titles()] == ["umc.cmc.episode-1"]
    for service in (movie_service, ep_service):
        service.catalog = "subscription"
        assert not service.get_titles()
        service.catalog = "itunes"
        assert len(service.get_titles()) == 1


def test_get_titles_keeps_single_episode_itunes_purchase_when_seasons_are_unowned() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    ep1 = {**episode(1), "seasonId": "umc.cmc.season-1"}
    ep3 = {**episode(3), "seasonId": "umc.cmc.season-1"}
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": {
                            "season-1": {
                                "canonicalId": "umc.cmc.season-1",
                                "contentType": "Season",
                                "isEntitledToPlay": False,
                                "isItunes": True,
                            },
                            "ep-3": {
                                "canonicalId": "umc.cmc.episode-3",
                                "contentType": "Episode",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                            },
                        },
                    }
                )
            ),
            ("GET", f"{base}/shows/umc.cmc.show/episodes"): FakeResponse(
                payload=response_data({"totalEpisodeCount": 2, "episodes": [ep1, ep3]})
            ),
        }
    )
    service = service_with(session)

    assert [item.id for item in service.get_titles()] == ["umc.cmc.episode-3"]


def test_get_titles_rejects_unowned_episode_even_when_another_season_is_owned() -> None:
    base = "https://tv.apple.com/api/uts/v3"
    session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.episode-11"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.episode-11"): FakeResponse(status_code=404),
            ("GET", f"{base}/episodes/umc.cmc.episode-11"): FakeResponse(
                payload=response_data(
                    {
                        "content": {**episode(11), "seasonId": "umc.cmc.season-2"},
                        "playables": {
                            "other-season": {
                                "canonicalId": "umc.cmc.season-1",
                                "isEntitledToPlay": True,
                                "isItunes": True,
                                "entitlementReason": "Purchase",
                            }
                        },
                    }
                )
            ),
        }
    )
    service = service_with(session)
    service.title_id = "umc.cmc.episode-11"

    assert list(service.get_titles()) == []


def test_get_titles_filters_episode_purchase_without_season_playables() -> None:
    show_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    episodes_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show/episodes"
    ep1 = {**episode(1), "seasonId": "umc.cmc.season-1"}
    ep3 = {**episode(3), "seasonId": "umc.cmc.season-1"}
    session = FakeSession(
        {
            ("GET", show_url): FakeResponse(
                payload=response_data(
                    {
                        "content": show_payload(),
                        "playables": {
                            "ep3": {
                                "canonicalId": "umc.cmc.episode-3",
                                "contentType": "Episode",
                                "isItunes": True,
                                "isEntitledToPlay": True,
                                "entitlementReason": "Purchase",
                            },
                        },
                    }
                )
            ),
            ("GET", episodes_url): FakeResponse(
                payload=response_data({"episodes": [ep1, ep3], "totalEpisodeCount": 2})
            ),
        }
    )
    service = service_with(session)

    assert [item.id for item in service.get_titles()] == ["umc.cmc.episode-3"]


def test_get_titles_fails_closed_when_playables_are_missing_or_empty() -> None:
    base = "https://tv.apple.com/api/uts/v3"

    show_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.show"): FakeResponse(
                payload=response_data({"content": show_payload(), "playables": {}})
            ),
        }
    )
    assert list(service_with(show_session).get_titles()) == []
    assert [call[1] for call in show_session.calls] == [f"{base}/shows/umc.cmc.show"]

    movie_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.movie"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.movie"): FakeResponse(
                payload=response_data({"content": {"type": "Movie", "id": "umc.cmc.movie", "title": "Unowned"}})
            ),
        }
    )
    movie_service = service_with(movie_session)
    movie_service.title_id = "umc.cmc.movie"
    assert list(movie_service.get_titles()) == []

    ep_session = FakeSession(
        {
            ("GET", f"{base}/shows/umc.cmc.ep"): FakeResponse(status_code=404),
            ("GET", f"{base}/movies/umc.cmc.ep"): FakeResponse(status_code=404),
            ("GET", f"{base}/episodes/umc.cmc.ep"): FakeResponse(
                payload=response_data({"content": {**episode_payload(), "id": "umc.cmc.ep"}, "playables": {}})
            ),
        }
    )
    ep_service = service_with(ep_session)
    ep_service.title_id = "umc.cmc.ep"
    assert list(ep_service.get_titles()) == []


def test_artwork_is_populated_across_search_purchases_series_movie_and_episode() -> None:
    from downstream.downloader.core.wire import serialize_title

    base = "https://tv.apple.com/api/uts/v3"
    item = search_item(
        images={
            "shelfItemImage": {
                "url": "https://is1-ssl.mzstatic.com/image/thumb/show-art/{w}x{h}CA.TVA23C01.{f}",
                "width": 2000,
                "height": 3000,
            }
        }
    )
    bad_item = search_item(
        id="umc.cmc.bad1234",
        url="https://tv.apple.com/au/show/bad/umc.cmc.bad1234",
        title="Bad",
        images={"shelfItemImage": {"url": "http://insecure.example/{w}x{h}.{f}", "width": 200, "height": 300}},
    )
    search_svc = search_service(
        FakeSession(
            {
                ("GET", f"{base}/search"): FakeResponse(payload=search_payload(shelf(item, bad_item))),
                ("GET", f"{base}/shows/{item['id']}"): FakeResponse(
                    payload=show_playables_payload(entitled_playable(item["id"]))
                ),
                ("GET", f"{base}/shows/umc.cmc.bad1234"): FakeResponse(
                    payload=show_playables_payload(entitled_playable("umc.cmc.bad1234"))
                ),
            }
        ),
        "severance",
    )
    results = list(search_svc.search())
    assert results[0].image == "https://is1-ssl.mzstatic.com/image/thumb/show-art/800x1200CA.TVA23C01.jpg"
    assert results[1].image is None

    purchase_svc = search_service(
        FakeSession(
            {
                ("GET", "https://amp-api.videos.apple.com/v1/me/purchases"): FakeResponse(
                    payload=purchases_payload([purchase_row("123", "movie", "Owned Film")], total=1)
                ),
                ("GET", f"{base}/contents/lookup"): FakeResponse(
                    payload=lookup_payload(
                        **{
                            "123": {
                                "id": "umc.cmc.owned123",
                                "url": "https://tv.apple.com/au/movie/owned-film/umc.cmc.owned123",
                                "images": {
                                    "posterArt": {
                                        "url": "https://is1-ssl.mzstatic.com/image/thumb/owned/{w}x{h}.{f}",
                                        "width": 1000,
                                        "height": 1500,
                                    }
                                },
                            }
                        }
                    )
                ),
            }
        ),
        "purchases",
    )
    purchase_results = list(purchase_svc.search())
    assert purchase_results[0].image == "https://is1-ssl.mzstatic.com/image/thumb/owned/800x1200.jpg"

    show = {
        **show_payload(),
        "images": {
            "posterArt": {
                "url": "https://is1-ssl.mzstatic.com/image/thumb/series/{w}x{h}CA.TVA23C01.{f}",
                "width": 2000,
                "height": 3000,
            }
        },
    }
    ep1 = {
        **episode(1),
        "images": {
            "posterArt": {
                "url": "https://is1-ssl.mzstatic.com/image/thumb/ep1/{w}x{h}.{f}",
                "width": 3840,
                "height": 2160,
            }
        },
    }
    show_svc = service_with(
        FakeSession(
            {
                ("GET", f"{base}/shows/{show['id']}"): FakeResponse(
                    payload=response_data({"content": show, "playables": [entitled_playable(show["id"])]})
                ),
                ("GET", f"{base}/shows/{show['id']}/episodes"): FakeResponse(
                    payload={"data": {"totalEpisodeCount": 1, "episodes": [ep1]}}
                ),
            }
        )
    )
    show_svc.title_id = show["id"]
    serialized_ep = serialize_title(show_svc.get_titles()[0], show_svc)
    assert serialized_ep["cover_url"] == "https://is1-ssl.mzstatic.com/image/thumb/ep1/800x450.jpg"
    assert (
        serialized_ep["series_cover_url"] == "https://is1-ssl.mzstatic.com/image/thumb/series/800x1200CA.TVA23C01.jpg"
    )

    movie_content = {
        "type": "Movie",
        "id": "umc.cmc.movie1",
        "title": "Greyhound",
        "originalSpokenLanguages": [{"locale": "en-US"}],
        "images": {
            "posterArt": {
                "url": "https://is1-ssl.mzstatic.com/image/thumb/movie/{w}x{h}CA.{f}",
                "width": 2000,
                "height": 3000,
            }
        },
    }
    movie_svc = service_with(
        FakeSession(
            {
                ("GET", f"{base}/shows/umc.cmc.movie1"): FakeResponse(status_code=404),
                ("GET", f"{base}/movies/umc.cmc.movie1"): FakeResponse(
                    payload=response_data(
                        {"content": movie_content, "playables": [entitled_playable("umc.cmc.movie1")]}
                    )
                ),
            }
        )
    )
    movie_svc.title_id = "umc.cmc.movie1"
    assert serialize_title(movie_svc.get_titles()[0], movie_svc)["cover_url"] == (
        "https://is1-ssl.mzstatic.com/image/thumb/movie/800x1200CA.jpg"
    )

    single_ep = {
        **episode_payload(),
        "id": "umc.cmc.ep1",
        "images": {
            "posterArt": {
                "url": "https://is1-ssl.mzstatic.com/image/thumb/single-ep/{w}x{h}.{f}",
                "width": 3840,
                "height": 2160,
            },
            "showPosterArt": {
                "url": "https://is1-ssl.mzstatic.com/image/thumb/single-show/{w}x{h}.{f}",
                "width": 2000,
                "height": 3000,
            },
        },
    }
    single_svc = service_with(
        FakeSession(
            {
                ("GET", f"{base}/shows/umc.cmc.ep1"): FakeResponse(status_code=404),
                ("GET", f"{base}/movies/umc.cmc.ep1"): FakeResponse(status_code=404),
                ("GET", f"{base}/episodes/umc.cmc.ep1"): FakeResponse(
                    payload=response_data({"content": single_ep, "playables": [entitled_playable("umc.cmc.ep1")]})
                ),
            }
        )
    )
    single_svc.title_id = "umc.cmc.ep1"
    serialized_single = serialize_title(single_svc.get_titles()[0], single_svc)
    assert serialized_single["cover_url"] == "https://is1-ssl.mzstatic.com/image/thumb/single-ep/800x450.jpg"
    assert serialized_single["series_cover_url"] == "https://is1-ssl.mzstatic.com/image/thumb/single-show/800x1200.jpg"


@pytest.mark.parametrize(
    ("attributes", "configured", "home_url", "locale"),
    [
        pytest.param({}, {}, "https://tv.apple.com/au", "en-AU", id="pre-49-runtime-keeps-itua-and-page-locale"),
        pytest.param(
            {"default_country": "GB", "default_language": "en-GB"},
            {},
            "https://tv.apple.com/gb",
            "en-GB",
            id="attribute",
        ),
        pytest.param(
            {}, {"default_country": "US", "default_language": "es"}, "https://tv.apple.com/us", "es", id="config"
        ),
    ],
)
def test_authenticate_uses_the_service_default_country_and_language(
    attributes: dict[str, str], configured: dict[str, str], home_url: str, locale: str
) -> None:
    cookies = account_cookies()
    session = FakeSession({("GET", home_url): FakeResponse(text=home_page())}, cookies)
    service = service_with(session)
    service.config = {**CONFIG, **configured}
    service.observe_authentication = lambda observation: None
    for name, value in attributes.items():
        setattr(service, name, value)

    service.authenticate(cookies=cookies)

    assert session.calls == [("GET", home_url, {})]
    assert service.api_params["locale"] == locale
    assert service.api_params["sf"] == "143460"


def test_held_account_headers_are_isolated_per_thread() -> None:
    import threading

    home_url = "https://tv.apple.com/au"
    api_url = "https://tv.apple.com/api/uts/v3/shows/umc.cmc.show"
    sink = "https://collector.example.test/sink"
    back = "https://tv.apple.com/api/returned"
    other = "https://tv.apple.com/api/other"

    on_sink = threading.Event()
    other_done = threading.Event()

    class CoordinatedRedirectAdapter(RedirectAdapter):
        def send(self, request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
            url = (request.url or "").split("?", 1)[0]
            response = super().send(request, **kwargs)
            if url == sink:
                on_sink.set()
                assert other_done.wait(timeout=5)
            return response

    adapter = CoordinatedRedirectAdapter(
        {home_url: home_page(), api_url: "{}", sink: "{}", back: "{}", other: "{}"},
        {api_url: sink, sink: back},
    )
    service = authenticated_service(adapter)
    errors: list[BaseException] = []

    def redirecting_thread() -> None:
        try:
            service.session.get(api_url, headers=service._credentials(api_url))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def concurrent_thread() -> None:
        try:
            assert on_sink.wait(timeout=5)
            service.session.get(other)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            other_done.set()

    t1 = threading.Thread(target=redirecting_thread)
    t2 = threading.Thread(target=concurrent_thread)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert errors == []
    returned = next(request for request in adapter.sent if (request.url or "").split("?", 1)[0] == back)
    assert returned.headers.get("media-user-token") == "user"
    other_request = next(request for request in adapter.sent if (request.url or "").split("?", 1)[0] == other)
    assert "media-user-token" not in other_request.headers


@pytest.mark.parametrize("catalog", ["subscription", "itunes"])
async def test_embedded_episode_access_uses_the_exact_catalog_playable(monkeypatch, catalog):
    from downstream.downloader.core.api import service_launch
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.web import sources, sync

    service = service_with(shared_catalog_session(purchase_first=catalog == "subscription"))
    service.catalog = catalog
    monkeypatch.setattr(service_launch, "launch_served", lambda *args: SimpleNamespace(service=service))
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks(video_track("full", None, 1080)))
    monkeypatch.setattr(HLS, "from_url", lambda **kwargs: manifest)
    engine = EmbeddedEngine()
    try:
        listing = await engine.catalogue.list_titles("ATVP", service.title_id)
        assert sources.episode_access(listing.titles[:1]) == "needs_confirmation"
        result = await engine.catalogue.list_tracks("ATVP", service.title_id, wanted="S01E01")
    finally:
        await engine.close()
    [part] = result.episodes
    assert part["title"]["id"] == listing.titles[0]["id"]
    assert part["video"][0]["height"] == 1080
    assert sync._episode_rejection({"_selection": True}, {}, {}, "S01E01", listing.titles[:1], result.episodes) == ""
    assert part["title"]["availability"] == {"access": "granted"}
    assert "playables" not in part["title"]
    assert "owned.m3u8" not in json.dumps(part["title"])


@pytest.mark.parametrize(
    "change", [{"isPlayable": False}, {"entitlementReason": "Unknown"}, {"entitlementReason": "Rental"}]
)
def test_episode_access_rejects_ambiguous_or_unplayable_apple_offers(change):
    from service_helpers import episode_access

    session = shared_catalog_session(purchase_first=False)
    service = service_with(session)
    service.catalog = "subscription"
    title = service.get_titles()[0]
    response = session.responses["GET", f"https://tv.apple.com/api/uts/v3/playables/{title.id}"]
    response.json()["data"]["playables"][0].update(change)
    with patch("downstream.services.ATVP.load_manifest_tracks", return_value=Tracks()):
        service.get_tracks(title)
    assert episode_access(service, title) != "eligible"


def test_episode_access_rejects_conflicting_entitlements_for_the_same_apple_offer():
    from service_helpers import episode_access

    session = shared_catalog_session(purchase_first=False)
    service = service_with(session)
    service.catalog = "subscription"
    title = service.get_titles()[0]
    response = session.responses["GET", f"https://tv.apple.com/api/uts/v3/playables/{title.id}"]
    offers = response.json()["data"]["playables"]
    offers.append({**offers[0], "isEntitledToPlay": False})
    with patch("downstream.services.ATVP.load_manifest_tracks", return_value=Tracks()):
        service.get_tracks(title)
    assert episode_access(service, title) == "denied"


@pytest.mark.parametrize("catalog", ["itunes", "subscription"])
def test_unowned_episode_cannot_borrow_the_other_apple_catalog(catalog):
    from service_helpers import episode_access

    session = shared_catalog_session(purchase_first=catalog == "itunes")
    service = service_with(session)
    service.catalog = catalog
    title = service.get_titles()[0]
    response = session.responses["GET", f"https://tv.apple.com/api/uts/v3/playables/{title.id}"]
    offers = response.json()["data"]["playables"]
    offers[0]["isEntitledToPlay"] = False
    with pytest.raises(RuntimeError, match="selected catalog"):
        service.get_tracks(title)
    assert episode_access(service, title) != "eligible"
