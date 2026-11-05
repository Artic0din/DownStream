from __future__ import annotations

from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from requests import HTTPError

from unshackle.core.credential import Credential
from unshackle.core.service import Service
from unshackle.core.services import load_service
from unshackle.core.tracks import Tracks, Video

import TEN as ten_module
from TEN import TEN

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CONFIG_URL = "https://10.com.au/api/v1/config"
AUTH_URL = "https://10.com.au/api/user/auth"
REFRESH_URL = "https://api.example.invalid/refresh"
CODE_URL = "https://api.example.invalid/code"
ACTIVATE_URL = "https://api.example.invalid/activate"
STATUS_URL = "https://api.example.invalid/status"
SHOWS_URL = "https://api.example.invalid/shows"
VIDEOS_URL = "https://api.example.invalid/videos"

ENDPOINTS = {
    "activateApiEndpoint": ACTIVATE_URL,
    "authConfig": {
        "generateCode": CODE_URL,
        "refreshToken": REFRESH_URL,
        "validateCode": STATUS_URL,
    },
    "showsApiEndpoint": SHOWS_URL,
    "videosApiEndpoint": VIDEOS_URL,
}


class FakeResponse:
    def __init__(
        self,
        payload: object = None,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    def json(self) -> object:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.responses: dict[tuple[str, str], deque[FakeResponse]] = defaultdict(deque)

    def add(self, method: str, url: str, response: FakeResponse) -> None:
        self.responses[(method, url)].append(response)

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        method = method.upper()
        self.calls.append((method, url, kwargs))
        return self.responses[(method, url)].popleft()

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("GET", url, **kwargs)


class FakeCacheEntry:
    def __init__(self, data: object = None, *, expired: bool = False) -> None:
        self.data = data or {}
        self.expired = expired
        self.saved: tuple[object, object] | None = None

    def __bool__(self) -> bool:
        return bool(self.data)

    def set(self, data: object, expiration: object = None) -> object:
        self.data = data
        self.saved = (data, expiration)
        return data


class FakeCache:
    def __init__(self, entry: FakeCacheEntry) -> None:
        self.entry = entry
        self.keys: list[str] = []

    def get(self, key: str) -> FakeCacheEntry:
        self.keys.append(key)
        return self.entry


def make_service(
    *,
    title: str = "https://10.com.au/example-show",
    session: FakeSession | None = None,
    cache: FakeCacheEntry | None = None,
) -> TEN:
    service = TEN.__new__(TEN)
    service.title = title
    service.config = {
        "api_key": "unit-test-signing-value",
        "endpoints": {"auth": AUTH_URL, "config": CONFIG_URL},
        "headers": {"User-Agent": "unit-test-agent"},
    }
    service.session = session or FakeSession()
    service.cache = FakeCache(cache if cache is not None else FakeCacheEntry())
    service.endpoints = ENDPOINTS
    return service


def add_config_response(session: FakeSession) -> None:
    session.add("GET", CONFIG_URL, FakeResponse(ENDPOINTS))


def test_ten_is_discovered_with_the_v6_service_contract() -> None:
    service = load_service(REPOSITORY_ROOT / "TEN/__init__.py")
    assert service.__name__ == "TEN"
    assert service.cli.name == "TEN"
    assert service.AUTH_METHODS == ("credentials",)
    assert service.GEOFENCE == ("au",)


def test_public_config_excludes_private_signing_value() -> None:
    public_config = (REPOSITORY_ROOT / "TEN/config.yaml").read_text()
    assert "api_key" not in public_config
    assert CONFIG_URL in public_config
    assert AUTH_URL in public_config


def test_constructor_applies_public_request_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession()

    def initialize_base(service: TEN, _ctx: object) -> None:
        service.config = {"headers": {"User-Agent": "unit-test-agent"}}
        service.session = session

    monkeypatch.setattr(Service, "__init__", initialize_base)

    TEN(SimpleNamespace(), "https://10.com.au/example-show")

    assert session.headers == {"User-Agent": "unit-test-agent"}


def test_authenticate_uses_account_keyed_cached_tokens() -> None:
    session = FakeSession()
    add_config_response(session)
    entry = FakeCacheEntry({"accessToken": "cached-access"})
    service = make_service(session=session, cache=entry)
    credential = Credential("person@example.invalid", "unit-test-password")

    service.authenticate(credential=credential)

    assert service.cache.keys == [f"tokens_{credential.sha1}"]
    assert service.access_token == "cached-access"
    assert "Authorization" not in session.headers
    assert [call[:2] for call in session.calls] == [("GET", CONFIG_URL)]


def test_authenticate_refreshes_expired_tokens() -> None:
    session = FakeSession()
    add_config_response(session)
    add_config_response(session)
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "refreshed-access", "expiresIn": 3600}),
    )
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "refreshed-again", "expiresIn": 3600}),
    )
    entry = FakeCacheEntry(
        {"alternativeToken": "test-alternative", "refreshToken": "test-refresh"},
        expired=True,
    )
    original_refresh = entry.data.copy()
    service = make_service(session=session, cache=entry)

    service.authenticate(credential=Credential("person@example.invalid", "unit-test-password"))

    refresh_call = session.calls[1]
    assert refresh_call[:2] == ("POST", REFRESH_URL)
    assert refresh_call[2]["json"] == {
        "alternativeToken": "test-alternative",
        "refreshToken": "test-refresh",
    }
    assert entry.saved == (
        {
            **original_refresh,
            "accessToken": "refreshed-access",
            "expiresIn": 3600,
        },
        3600,
    )
    assert service.access_token == "refreshed-access"
    assert "Authorization" not in session.headers

    entry.expired = True
    service.authenticate(credential=Credential("user@example.com", "password"))

    second_refresh = session.calls[3]
    assert second_refresh[:2] == ("POST", REFRESH_URL)
    assert second_refresh[2]["json"] == {
        "alternativeToken": original_refresh["alternativeToken"],
        "refreshToken": original_refresh["refreshToken"],
    }
    assert service.access_token == "refreshed-again"


def test_authenticate_logs_in_and_activates_a_device() -> None:
    session = FakeSession()
    add_config_response(session)
    session.add("POST", AUTH_URL, FakeResponse({"jwt": {"accessToken": "login-access"}}))
    session.add("POST", CODE_URL, FakeResponse({"code": "test-code", "expiry": 1234}))
    session.add("POST", ACTIVATE_URL, FakeResponse(True))
    final_tokens = {
        "accessToken": "device-access",
        "alternativeToken": "device-alternative",
        "refreshToken": "device-refresh",
        "expiresIn": 3600,
    }
    session.add("POST", STATUS_URL, FakeResponse({"jwt": final_tokens.copy()}))
    entry = FakeCacheEntry()
    service = make_service(session=session, cache=entry)

    service.authenticate(credential=Credential("person@example.invalid", "unit-test-password"))

    assert [call[:2] for call in session.calls] == [
        ("GET", CONFIG_URL),
        ("POST", AUTH_URL),
        ("POST", CODE_URL),
        ("POST", ACTIVATE_URL),
        ("POST", STATUS_URL),
    ]
    login = session.calls[1][2]
    assert login["headers"]["Origin"] == "https://10.com.au"
    assert login["headers"]["Referer"] == "https://10.com.au/"
    assert login["headers"]["User-Agent"] == "unit-test-agent"
    activation = session.calls[3][2]
    assert activation["headers"]["Authorization"] == "Bearer login-access"
    assert activation["headers"]["Referer"] == "https://10.com.au/activate"
    assert entry.saved is not None
    assert entry.saved[0]["identifier"]
    assert service.access_token == "device-access"
    assert "Authorization" not in session.headers


def test_request_error_reports_status_without_response_body() -> None:
    session = FakeSession()
    session.add(
        "GET",
        "https://api.example.invalid/failure",
        FakeResponse(status_code=503, text="private-response-body"),
    )
    service = make_service(session=session)

    with pytest.raises(HTTPError, match="HTTP 503") as error:
        service._request("GET", "https://api.example.invalid/failure")

    assert "private-response-body" not in str(error.value)


def test_request_accepts_the_configured_empty_client_signing_value() -> None:
    url = "https://api.example.invalid/config"
    session = FakeSession()
    session.add("GET", url, FakeResponse({"ok": True}))
    service = make_service(session=session)
    service.config["api_key"] = ""

    assert service._request("GET", url) == {"ok": True}
    assert session.calls[0][2]["headers"]["X-N10-SIG"]


def test_authenticated_get_adds_network_auth_without_mutating_the_session() -> None:
    url = "https://api.example.invalid/catalogue"
    session = FakeSession()
    session.add("GET", url, FakeResponse({"ok": True}))
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    service._request("GET", url)

    headers = session.calls[0][2]["headers"]
    assert headers["X-N10-SIG"]
    assert headers["X-Network-Ten-Auth"]
    assert headers["Authorization"] == "Bearer unit-test-access"
    assert session.headers == {}


def test_external_request_excludes_ten_credentials() -> None:
    session = FakeSession()
    external_url = "https://dai.google.com/ondemand/stream"
    session.add("POST", external_url, FakeResponse({"ok": True}))
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    service._request("POST", external_url, include_credentials=False)

    headers = session.calls[0][2]["headers"]
    assert "Authorization" not in headers
    assert "X-Network-Ten-Auth" not in headers
    assert "X-N10-SIG" not in headers
    assert session.headers == {}


def test_show_catalogue_maps_episodes_and_ignores_extras() -> None:
    title_url = "https://10.com.au/example-show"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=('const showPageData = {"show":{"slug":"example-show"},"seasonList":[{"slug":"season-1"}]};')
        ),
    )
    session.add(
        "GET",
        "https://10.com.au/api/shows/example-show/episodes/season-1",
        FakeResponse(
            {
                "content": [
                    {
                        "components": [
                            {
                                "title": "Episodes",
                                "slides": [
                                    {
                                        "contentType": "video",
                                        "urlCode": "episode-2",
                                    }
                                ],
                            },
                            {
                                "title": "Web Extras",
                                "slides": [
                                    {
                                        "contentType": "video",
                                        "urlCode": "extra-1",
                                    }
                                ],
                            },
                        ]
                    }
                ]
            }
        ),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/episode-2",
        FakeResponse(
            {
                "episode": "2",
                "id": "episode-2",
                "season": "1",
                "tvShow": "Example Show",
                "vodTitle": "Example Show - Second Episode",
            }
        ),
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert len(episodes) == 1
    assert (
        episodes[0].title,
        episodes[0].season,
        episodes[0].number,
        episodes[0].name,
    ) == (
        "Example Show",
        1,
        2,
        "Second Episode",
    )
    assert all(url != f"{VIDEOS_URL}/extra-1" for _, url, _ in session.calls)


def test_movie_catalogue_maps_one_movie() -> None:
    title_url = "https://10.com.au/example-movie"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(text='const showPageData = {"video":{"showUrlCode":"movie"}};'),
    )
    session.add(
        "GET",
        f"{SHOWS_URL}/movie",
        FakeResponse(
            [
                {
                    "subtitle": "Movie",
                    "seasons": [{"menuItems": [{"apiEndpoint": "https://api.example.invalid/movie"}]}],
                }
            ]
        ),
    )
    session.add(
        "GET",
        "https://api.example.invalid/movie",
        FakeResponse([{"id": "movie-1", "title": "Example Movie", "season": 2025}]),
    )
    service = make_service(title=title_url, session=session)

    movies = list(service.get_titles())

    assert len(movies) == 1
    assert (movies[0].name, movies[0].year) == ("Example Movie", 2025)


def test_direct_episode_url_maps_one_episode_without_show_lookup() -> None:
    title_url = "https://10.com.au/example/episodes/season-1/episode-3/tpv123"
    session = FakeSession()
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv123",
        FakeResponse(
            {
                "episode": "3",
                "id": "episode-3",
                "season": "1",
                "tvShow": "Example Show",
                "vodTitle": "Example Show - Third Episode",
            }
        ),
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert len(episodes) == 1
    assert episodes[0].id == "episode-3"
    assert [call[:2] for call in session.calls] == [("GET", f"{VIDEOS_URL}/tpv123")]


@pytest.mark.parametrize("dai_auth", [None, "test-dai-auth"])
def test_tracks_use_optional_dai_auth_embedded_english_and_ad_filter(
    monkeypatch: pytest.MonkeyPatch,
    dai_auth: str | None,
) -> None:
    playback_url = "https://api.example.invalid/playback"
    stream_url = "https://dai.google.com/ondemand/v1/hls/content/source/vid/video/stream"
    manifest_url = "https://cdn.example.invalid/master.m3u8"
    chapters_url = "https://api.example.invalid/events"
    session = FakeSession()
    headers = {"X-DAI-AUTH": dai_auth} if dai_auth else {}
    session.add(
        "GET",
        playback_url,
        FakeResponse({"dai": {"contentSourceId": "source", "videoId": "video"}}, headers=headers),
    )
    session.add(
        "POST",
        stream_url,
        FakeResponse({"stream_manifest": manifest_url, "time_events_url": chapters_url}),
    )
    video = Video(
        url="https://cdn.example.invalid/video.m3u8",
        language="en",
        width=1920,
        height=1080,
    )
    expected_tracks = Tracks()
    expected_tracks.add(video)

    class FakeHLS:
        @classmethod
        def from_url(cls, url: str, used_session: FakeSession) -> FakeHLS:
            assert (url, used_session) == (manifest_url, session)
            return cls()

        def to_tracks(self, language: str) -> Tracks:
            assert language == "en"
            return expected_tracks

    monkeypatch.setattr(ten_module, "HLS", FakeHLS)
    service = make_service(session=session)
    service.access_token = "unit-test-access"
    title = SimpleNamespace(data={"playbackApiEndpoint": playback_url})

    tracks = service.get_tracks(title)

    assert tracks is expected_tracks
    assert session.calls[0][2]["headers"] == {"Authorization": "Bearer unit-test-access"}
    assert "Authorization" not in session.calls[1][2]["headers"]
    assert "X-Network-Ten-Auth" not in session.calls[1][2]["headers"]
    assert session.calls[1][2]["data"] == ({"auth-token": dai_auth} if dai_auth else {})
    assert "Authorization" not in session.headers
    assert "chapters" not in title.data
    assert video.data["audio_language"] == "en"
    assert video.OnSegmentFilter(SimpleNamespace(uri="https://redirector.googlevideo.com/ad.ts"))
    assert not video.OnSegmentFilter(SimpleNamespace(uri="https://cdn.example.invalid/content.ts"))


def test_chapters_omit_unverified_ad_timeline() -> None:
    chapters_url = "https://api.example.invalid/events"
    session = FakeSession()
    session.add(
        "GET",
        chapters_url,
        FakeResponse({"cuepoints": [{"start_float": 12.5, "end_float": 42.75}]}),
    )
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    chapters = list(service.get_chapters(SimpleNamespace(data={"chapters": chapters_url})))

    assert chapters == []
    assert session.calls == []
