from __future__ import annotations

import json
import os
import stat
import tempfile
from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from requests import HTTPError, RequestException

from unshackle.core.cacher import Cacher
from unshackle.core.config import config as unshackle_config
from unshackle.core.credential import Credential
from unshackle.core.service import Service
from unshackle.core.services import load_service
from unshackle.core.tracks import Tracks, Video

import TEN as ten_module
from TEN import TEN

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
AUTH_URL = "https://10.com.au/api/user/auth"
REFRESH_URL = "https://10.com.au/api/token/refresh"
SHOWS_URL = "https://10.com.au/api/shows"
VIDEOS_URL = "https://10.com.au/api/v1/videos"
SEARCH_URL = "https://10.com.au/search"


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
        self.responses: dict[tuple[str, str], deque[FakeResponse | Exception]] = defaultdict(deque)

    def add(self, method: str, url: str, response: FakeResponse | Exception) -> None:
        self.responses[(method, url)].append(response)

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        method = method.upper()
        self.calls.append((method, url, kwargs))
        response = self.responses[(method, url)].popleft()
        if isinstance(response, Exception):
            raise response
        return response

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("GET", url, **kwargs)


class FakeCacheEntry:
    def __init__(self, data: object = None, *, expired: bool = False) -> None:
        self.data = data or {}
        self.expired = expired
        self.saved: tuple[object, object] | None = None
        self.path: Path | None = None

    def __bool__(self) -> bool:
        return bool(self.data)

    def set(self, data: object, expiration: object = None) -> object:
        self.data = data
        self.saved = (data, expiration)
        # The service tightens the written file to 0600, so the fake needs a real file.
        descriptor, path = tempfile.mkstemp()
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(json.dumps(data))
        self.path = Path(path)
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
        "endpoints": {"auth": AUTH_URL, "refresh": REFRESH_URL, "videos": VIDEOS_URL},
        "headers": {"User-Agent": "unit-test-agent"},
    }
    service.session = session or FakeSession()
    service.cache = FakeCache(cache if cache is not None else FakeCacheEntry())
    return service


def test_search_maps_current_site_results_to_canonical_urls() -> None:
    session = FakeSession()
    session.add(
        "GET",
        "https://10.com.au/ncis",
        FakeResponse(text='const showPageData = {"video":{"showUrlCode":"ncis"},"seasonList":[]};'),
    )
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            text=(
                'const searchLandingPageData = {"term":"ncis","results":['
                '{"contentType":"shows","headline":"NCIS: Sydney","link":"/ncis-sydney",'
                '"description":"Australian naval crime drama","episodes":33},'
                '{"contentType":"shows","headline":"Missing URL","link":"https://example.invalid"}'
                "]};"
            )
        ),
    )
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert len(results) == 2
    assert (
        results[0].title,
        results[0].description,
        results[0].label,
        results[0].url,
    ) == (
        "NCIS",
        None,
        "show",
        "https://10.com.au/ncis",
    )
    assert (
        results[1].title,
        results[1].description,
        results[1].label,
        results[1].url,
    ) == (
        "NCIS: Sydney",
        "Australian naval crime drama",
        "shows",
        "https://10.com.au/ncis-sydney",
    )
    assert session.calls == [
        ("GET", "https://10.com.au/ncis", {"timeout": 30}),
        ("GET", SEARCH_URL, {"params": {"query": "ncis"}, "timeout": 30}),
    ]


def test_search_keeps_exact_site_result_when_direct_probe_fails() -> None:
    session = FakeSession()
    session.add("GET", "https://10.com.au/ncis", FakeResponse(status_code=404))
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            text=(
                'const searchLandingPageData = {"term":"ncis","results":['
                '{"contentType":"shows","headline":"NCIS","link":"/ncis"}'
                "]};"
            )
        ),
    )
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [("NCIS", "https://10.com.au/ncis")]


def test_search_keeps_site_result_when_direct_metadata_is_unusable() -> None:
    session = FakeSession()
    session.add(
        "GET",
        "https://10.com.au/ncis",
        FakeResponse(text='const showPageData = {"show":{},"seasonList":[]};'),
    )
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            text=(
                'const searchLandingPageData = {"term":"ncis","results":['
                '{"contentType":"shows","headline":"NCIS","link":"/ncis"}'
                "]};"
            )
        ),
    )
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [("NCIS", "https://10.com.au/ncis")]


def test_search_deduplicates_canonical_urls_and_rejects_unsupported_routes() -> None:
    session = FakeSession()
    session.add(
        "GET",
        "https://10.com.au/ncis",
        FakeResponse(text='const showPageData = {"video":{"showUrlCode":"ncis"}};'),
    )
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            text=(
                'const searchLandingPageData = {"term":"ncis","results":['
                '{"contentType":"shows","headline":"NCIS","link":"/ncis/"},'
                '{"contentType":"shows","headline":"NCIS: Sydney","link":"/ncis-sydney"},'
                '{"contentType":"shows","headline":"NCIS: Sydney","link":"/ncis-sydney/"},'
                '{"contentType":"clips","headline":"NCIS Extra","link":"/ncis/extras/clip"}'
                "]};"
            )
        ),
    )
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [
        ("NCIS", "https://10.com.au/ncis"),
        ("NCIS: Sydney", "https://10.com.au/ncis-sydney"),
    ]


def test_search_falls_back_after_direct_transport_failure_and_normalizes_query() -> None:
    session = FakeSession()
    session.add("GET", "https://10.com.au/ncis-sydney", RequestException("connection failed"))
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            text=(
                'const searchLandingPageData = {"term":"ncis sydney","results":['
                '{"contentType":"shows","headline":"NCIS: Sydney","link":"/ncis-sydney"}'
                "]};"
            )
        ),
    )
    service = make_service(title="NCIS: Sydney!", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [
        ("NCIS: Sydney", "https://10.com.au/ncis-sydney")
    ]
    assert session.calls[-1] == (
        "GET",
        SEARCH_URL,
        {"params": {"query": "ncis sydney"}, "timeout": 30},
    )


def test_search_keeps_valid_direct_result_when_site_search_fails() -> None:
    session = FakeSession()
    session.add(
        "GET",
        "https://10.com.au/ncis",
        FakeResponse(text='const showPageData = {"video":{"showUrlCode":"ncis"}};'),
    )
    session.add("GET", SEARCH_URL, FakeResponse(status_code=503))
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [("NCIS", "https://10.com.au/ncis")]


def test_search_parser_allows_assignment_delimiter_inside_json_string() -> None:
    session = FakeSession()
    session.add("GET", "https://10.com.au/ncis", FakeResponse(status_code=404))
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            text=(
                'const searchLandingPageData = {"term":"ncis","results":['
                '{"contentType":"shows","headline":"NCIS","link":"/ncis",'
                '"description":"Text containing }; safely"}'
                "]};"
            )
        ),
    )
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert [(result.title, result.description) for result in results] == [
        ("NCIS", "Text containing }; safely")
    ]


@pytest.mark.parametrize(
    "results_json",
    [
        "[]",
        '[{"contentType":"clips","headline":"Missing Extra","link":"/missing/extras/clip"}]',
    ],
)
def test_search_rejects_no_usable_results_without_a_direct_match(results_json: str) -> None:
    session = FakeSession()
    session.add("GET", "https://10.com.au/missing", FakeResponse(status_code=404))
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(text=f'const searchLandingPageData = {{"term":"missing","results":{results_json}}};'),
    )
    service = make_service(title="Missing", session=session)

    with pytest.raises(ValueError, match="did not include any usable results"):
        list(service.search())


def test_ten_is_discovered_with_the_v6_service_contract() -> None:
    service = load_service(REPOSITORY_ROOT / "TEN/__init__.py")
    assert service.__name__ == "TEN"
    assert service.cli.name == "TEN"
    assert service.AUTH_METHODS == ("credentials",)
    assert service.GEOFENCE == ("au",)


def test_public_config_uses_current_site_endpoints_without_private_signing() -> None:
    public_config = (REPOSITORY_ROOT / "TEN/config.yaml").read_text()
    assert "api_key" not in public_config
    assert "/api/v1/config" not in public_config
    assert AUTH_URL in public_config
    assert REFRESH_URL in public_config
    assert VIDEOS_URL in public_config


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


def test_authenticate_writes_the_token_cache_with_owner_only_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Cached access/refresh tokens are live session secrets, so the cache file
    # must be 0600 like every other service's secret file.
    monkeypatch.setattr(unshackle_config.directories, "cache", tmp_path)
    session = FakeSession()
    session.add(
        "POST",
        AUTH_URL,
        FakeResponse({"jwt": {"accessToken": "new-access", "refreshToken": "new-refresh", "expiresIn": 3600}}),
    )
    service = make_service(session=session)
    service.cache = Cacher("TEN")
    credential = Credential("person@example.invalid", "unit-test-password")

    service.authenticate(credential=credential)

    cache_file = tmp_path / "TEN" / f"tokens_{credential.sha1}.json"
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600


def test_authenticate_removes_the_token_cache_when_the_permission_tighten_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A failed chmod must not leave live tokens behind at the weaker 0644
    # mode for a later run to pick up.
    monkeypatch.setattr(unshackle_config.directories, "cache", tmp_path)
    session = FakeSession()
    session.add(
        "POST",
        AUTH_URL,
        FakeResponse({"jwt": {"accessToken": "new-access", "refreshToken": "new-refresh", "expiresIn": 3600}}),
    )
    service = make_service(session=session)
    service.cache = Cacher("TEN")
    monkeypatch.setattr(os, "chmod", lambda *_: (_ for _ in ()).throw(OSError("chmod denied")))
    credential = Credential("person@example.invalid", "unit-test-password")

    with pytest.raises(OSError, match="chmod denied"):
        service.authenticate(credential=credential)

    cache_file = tmp_path / "TEN" / f"tokens_{credential.sha1}.json"
    assert not cache_file.exists()


def test_authenticate_uses_account_keyed_cached_tokens() -> None:
    session = FakeSession()
    entry = FakeCacheEntry({"accessToken": "cached-access"})
    service = make_service(session=session, cache=entry)
    credential = Credential("person@example.invalid", "unit-test-password")

    service.authenticate(credential=credential)

    assert service.cache.keys == [f"tokens_{credential.sha1}"]
    assert service.access_token == "cached-access"
    assert "Authorization" not in session.headers
    assert session.calls == []


def test_authenticate_refreshes_expired_tokens() -> None:
    session = FakeSession()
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
        {"accessToken": "test-access", "refreshToken": "test-refresh"},
        expired=True,
    )
    original_refresh = entry.data.copy()
    service = make_service(session=session, cache=entry)

    service.authenticate(credential=Credential("person@example.invalid", "unit-test-password"))

    refresh_call = session.calls[0]
    assert refresh_call[:2] == ("POST", REFRESH_URL)
    assert refresh_call[2]["json"] == {
        "accessToken": "test-access",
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

    second_refresh = session.calls[1]
    assert second_refresh[:2] == ("POST", REFRESH_URL)
    assert second_refresh[2]["json"] == {
        "accessToken": "refreshed-access",
        "refreshToken": original_refresh["refreshToken"],
    }
    assert service.access_token == "refreshed-again"


def test_authenticate_logs_in_when_expired_token_refresh_is_unauthorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse(status_code=401, text="expired refresh token"),
    )
    login_tokens = {
        "accessToken": "new-access",
        "refreshToken": "new-refresh",
        "expiresIn": 3600,
    }
    session.add("POST", AUTH_URL, FakeResponse({"jwt": login_tokens.copy()}))
    entry = FakeCacheEntry(
        {"accessToken": "expired-access", "refreshToken": "expired-refresh"},
        expired=True,
    )
    service = make_service(session=session, cache=entry)
    monkeypatch.setattr(service, "_auth_header", lambda: "auth-header")

    service.authenticate(credential=Credential("user@example.com", "password"))

    assert [call[:2] for call in session.calls] == [
        ("POST", REFRESH_URL),
        ("POST", AUTH_URL),
    ]
    assert entry.saved == (login_tokens, 3600)
    assert service.access_token == "new-access"


@pytest.mark.parametrize(
    ("cached", "refresh_response", "expected_calls"),
    [
        pytest.param(
            {"accessToken": "expired-access", "refreshToken": "expired-refresh"},
            requests.ConnectionError("refresh endpoint unreachable"),
            [("POST", REFRESH_URL), ("POST", AUTH_URL)],
            id="network-failure",
        ),
        pytest.param("not-a-dictionary", None, [("POST", AUTH_URL)], id="string-cache"),
    ],
)
def test_authenticate_logs_in_when_expired_token_cannot_be_refreshed(
    monkeypatch: pytest.MonkeyPatch,
    cached: object,
    refresh_response: Exception | None,
    expected_calls: list[tuple[str, str]],
) -> None:
    session = FakeSession()
    if refresh_response:
        session.add("POST", REFRESH_URL, refresh_response)
    login_tokens = {
        "accessToken": "new-access",
        "refreshToken": "new-refresh",
        "expiresIn": 3600,
    }
    session.add("POST", AUTH_URL, FakeResponse({"jwt": login_tokens.copy()}))
    entry = FakeCacheEntry(cached, expired=True)
    service = make_service(session=session, cache=entry)
    monkeypatch.setattr(service, "_auth_header", lambda: "auth-header")

    service.authenticate(credential=Credential("user@example.com", "password"))

    assert [call[:2] for call in session.calls] == expected_calls
    assert entry.saved == (login_tokens, 3600)
    assert service.access_token == "new-access"


def test_authenticate_surfaces_login_failure_after_failed_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession()
    session.add("POST", REFRESH_URL, requests.ConnectionError("refresh endpoint unreachable"))
    session.add("POST", AUTH_URL, FakeResponse(status_code=401, text="bad credentials"))
    entry = FakeCacheEntry(
        {"accessToken": "expired-access", "refreshToken": "expired-refresh"},
        expired=True,
    )
    service = make_service(session=session, cache=entry)
    monkeypatch.setattr(service, "_auth_header", lambda: "auth-header")

    with pytest.raises(HTTPError):
        service.authenticate(credential=Credential("user@example.com", "password"))

    assert entry.saved is None


def test_authenticate_uses_the_current_web_login_without_device_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession()
    login_tokens = {
        "accessToken": "login-access",
        "refreshToken": "login-refresh",
        "expiresIn": 3600,
    }
    session.add("POST", AUTH_URL, FakeResponse({"jwt": login_tokens.copy()}))
    entry = FakeCacheEntry()
    service = make_service(session=session, cache=entry)
    monkeypatch.setattr(service, "_auth_header", lambda: "current-timestamp")

    service.authenticate(credential=Credential("person@example.invalid", "unit-test-password"))

    assert [call[:2] for call in session.calls] == [("POST", AUTH_URL)]
    login = session.calls[0][2]
    assert login["headers"] == {"X-Network-Ten-Auth": "current-timestamp"}
    assert login["json"] == {
        "email": "person@example.invalid",
        "password": "unit-test-password",
    }
    assert entry.saved == (login_tokens, 3600)
    assert service.access_token == "login-access"
    assert "Authorization" not in session.headers


def test_request_error_reports_status_without_response_body() -> None:
    url = "https://10.com.au/api/failure"
    session = FakeSession()
    session.add(
        "GET",
        url,
        FakeResponse(status_code=503, text="private-response-body"),
    )
    service = make_service(session=session)

    with pytest.raises(HTTPError, match="HTTP 503") as error:
        service._request("GET", url)

    assert "private-response-body" not in str(error.value)


def test_authenticated_get_adds_only_bearer_auth_without_mutating_the_session() -> None:
    url = "https://10.com.au/api/catalogue"
    session = FakeSession()
    session.add("GET", url, FakeResponse({"ok": True}))
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    service._request("GET", url)

    headers = session.calls[0][2]["headers"]
    assert headers == {"Authorization": "Bearer unit-test-access"}
    assert session.headers == {}


@pytest.mark.parametrize(
    "url",
    [
        "http://10.com.au/api/catalogue",
        "https://example.invalid/catalogue",
        "https://user:password@10.com.au/api/catalogue",
    ],
)
def test_authenticated_get_rejects_unsafe_provider_url(url: str) -> None:
    session = FakeSession()
    session.add("GET", url, FakeResponse({"ok": True}))
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    with pytest.raises(ValueError, match="TEN provider request URL must use HTTPS on 10.com.au"):
        service._request("GET", url)

    assert session.calls == []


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


def test_title_with_null_video_reports_missing_catalogue_metadata() -> None:
    title_url = "https://10.com.au/example-show"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(text='const showPageData = {"video":null};'),
    )
    service = make_service(title=title_url, session=session)

    with pytest.raises(ValueError, match="TEN title page did not include catalogue metadata"):
        service.get_titles()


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
                    "seasons": [{"menuItems": [{"apiEndpoint": "https://10.com.au/api/movie"}]}],
                }
            ]
        ),
    )
    session.add(
        "GET",
        "https://10.com.au/api/movie",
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


def test_movie_url_on_the_www_host_is_accepted() -> None:
    # www.10.com.au 301-redirects to the apex host; a pasted www URL must not
    # be rejected before any request.
    title_url = "https://www.10.com.au/example-movie"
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
                    "seasons": [{"menuItems": [{"apiEndpoint": "https://10.com.au/api/movie"}]}],
                }
            ]
        ),
    )
    session.add(
        "GET",
        "https://10.com.au/api/movie",
        FakeResponse([{"id": "movie-1", "title": "Example Movie", "season": 2025}]),
    )
    service = make_service(title=title_url, session=session)

    movies = list(service.get_titles())

    assert len(movies) == 1
    assert (movies[0].name, movies[0].year) == ("Example Movie", 2025)


@pytest.mark.parametrize(
    ("field", "value", "label"),
    [
        ("season", None, "season number"),
        ("season", "one", "season number"),
        # Kody review on #217: negative ints produced invalid identifiers even
        # though the equivalent strings are rejected by isdigit().
        ("season", -1, "season number"),
        ("episode", None, "episode number"),
        ("episode", "x", "episode number"),
        ("episode", -2, "episode number"),
    ],
)
def test_episode_rejects_a_missing_or_non_numeric_season_or_episode_number(
    field: str, value: object, label: str
) -> None:
    # Bad catalogue data must fail loudly here, not silently become S00/E00.
    service = make_service()
    payload: dict[str, object] = {
        "id": "episode-1",
        "tvShow": "Example Show",
        "season": 1,
        "episode": 2,
        "vodTitle": "Example Show - First Episode",
    }
    payload[field] = value

    with pytest.raises(ValueError, match=f"TEN returned invalid {label}"):
        service._episode_from_data(payload)


@pytest.mark.parametrize("dai_auth", [None, "test-dai-auth"])
def test_tracks_use_optional_dai_auth_embedded_english_and_ad_filter(
    monkeypatch: pytest.MonkeyPatch,
    dai_auth: str | None,
) -> None:
    playback_url = "https://10.com.au/api/playback"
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


def test_tracks_reject_off_host_playback_url() -> None:
    playback_url = "https://example.invalid/playback"
    session = FakeSession()
    session.add(
        "GET",
        playback_url,
        FakeResponse({"dai": {"contentSourceId": "source", "videoId": "video"}}),
    )
    service = make_service(session=session)
    service.access_token = "unit-test-access"
    title = SimpleNamespace(data={"playbackApiEndpoint": playback_url})

    with pytest.raises(ValueError, match="TEN playback URL must use HTTPS on 10.com.au"):
        service.get_tracks(title)

    assert session.calls == []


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
