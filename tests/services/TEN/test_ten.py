from __future__ import annotations

import json
import logging
import stat
from collections import defaultdict, deque
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
import requests
from requests import HTTPError, RequestException

from downstream.downloader.core.service import Service
from downstream.downloader.core.services import load_service
from downstream.downloader.core.tracks import Tracks, Video

import downstream.services.TEN as ten_module
from downstream.services.TEN import TEN
from downstream.services._common.provider_http import ProviderUnavailableError

REPOSITORY_ROOT = Path(__file__).resolve().parents[3] / "downstream" / "services"
AUTH_URL = "https://10.com.au/api/user/auth"
REFRESH_URL = "https://10.com.au/api/token/refresh"
PAIR_URL = "https://10.com.au/api/device/code"
PAIR_STATUS_URL = "https://10.com.au/api/device/status"
SHOWS_URL = "https://10.com.au/api/v3/web/show"
MOVIES_URL = "https://10.com.au/api/v3/web/movie"
VIDEOS_URL = "https://10.com.au/api/v1/videos"
SEARCH_URL = "https://10.com.au/api/v3/web/search"


class FakeResponse:
    def __init__(
        self,
        payload: object = None,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        text: str = "",
        url: str | None = None,
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self.url = url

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

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("POST", url, **kwargs)


def make_service(
    *,
    title: str = "https://10.com.au/example-show",
    session: FakeSession | None = None,
    session_file: Path | None = None,
) -> TEN:
    service = TEN.__new__(TEN)
    service.title = title
    service.log = logging.getLogger("TEN")
    service.access_token = None
    service._access_token_expires_at = 0
    service.config = {
        "endpoints": {
            "pair": PAIR_URL,
            "pair_status": PAIR_STATUS_URL,
            "refresh": REFRESH_URL,
            "videos": VIDEOS_URL,
        },
        "headers": {"User-Agent": "unit-test-agent"},
        "pairing": {"app_version": "7.7.3"},
        "session_file": str(session_file) if session_file else None,
    }
    service.session = session or FakeSession()
    return service


def search_payload(
    items: list[dict[str, object]],
    *,
    title: str = "Recommended For You",
    page: int = 1,
    total_pages: int | None = None,
    has_more: bool = False,
) -> dict[str, object]:
    resolved_total_pages = total_pages if total_pages is not None else (1 if items else 0)
    return {
        "title": title,
        "items": items,
        "pagination": {
            "pageNumber": page,
            "pageSize": 24,
            "hasMore": has_more,
            "totalResults": len(items),
            "pageItemCount": len(items),
            "totalPages": resolved_total_pages,
        },
    }


def next_flight_html(payload: str) -> str:
    return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"


def test_search_maps_v3_show_and_movie_results_to_canonical_urls() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh190320osw",
                        "title": "NCIS",
                        "contentType": "shows",
                        "synopsis": "Naval crime drama",
                        "link": {"href": "/show/ncis/sh190320osw", "type": "Internal"},
                        "image": [
                            {"src": "https://10.com.au/ip/s3/ncis-hero.jpg", "type": "HeroLarge"},
                            {"src": "https://10.com.au/ip/s3/ncis-vertical.jpg", "type": "Vertical"},
                        ],
                    },
                    {
                        "urlCode": "mv260825lqioh",
                        "title": "Big Fish",
                        "contentType": "movie",
                        "synopsis": "Tall tales of a father's life",
                        "link": {"href": "/movie/big-fish/mv260825lqioh", "type": "Internal"},
                        "image": [{"src": "https://10.com.au/ip/s3/big-fish.jpg", "type": "Vertical"}],
                    },
                    {
                        "urlCode": "sh000bad",
                        "title": "External URL",
                        "contentType": "shows",
                        "link": {"href": "https://example.invalid/show/bad/sh000bad", "type": "External"},
                    },
                ]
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
        results[0].image,
    ) == (
        "NCIS",
        "Naval crime drama",
        "shows",
        "https://10.com.au/show/ncis/sh190320osw",
        "https://10.com.au/ip/s3/ncis-vertical.jpg",
    )
    assert (
        results[1].title,
        results[1].description,
        results[1].label,
        results[1].url,
        results[1].image,
    ) == (
        "Big Fish",
        "Tall tales of a father's life",
        "movie",
        "https://10.com.au/movie/big-fish/mv260825lqioh",
        "https://10.com.au/ip/s3/big-fish.jpg",
    )
    assert [result.id for result in results] == [result.url for result in results]
    assert session.calls == [
        (
            "GET",
            SEARCH_URL,
            {"params": {"term": "ncis", "page": 1}, "headers": {"Accept": "application/json"}, "timeout": 30},
        )
    ]


def test_search_deduplicates_canonical_urls_and_rejects_unsupported_routes() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh190320osw",
                        "contentType": "shows",
                        "title": "NCIS",
                        "link": {"href": "/show/ncis/sh190320osw/", "type": "Internal"},
                    },
                    {
                        "urlCode": "sh190320osw",
                        "contentType": "shows",
                        "title": "NCIS",
                        "link": {"href": "/show/ncis/sh190320osw", "type": "Internal"},
                    },
                    {
                        "urlCode": "sh231127lqxhy",
                        "contentType": "shows",
                        "title": "NCIS: Sydney",
                        "link": {"href": "/show/ncis-sydney/sh231127lqxhy", "type": "Internal"},
                    },
                    {
                        "urlCode": "ch240924bwejq",
                        "contentType": "channel",
                        "title": "World Of Survivor",
                        "link": {"href": "/live/world-of-survivor", "type": "Internal"},
                    },
                    {
                        "urlCode": "nws261207aengz",
                        "contentType": "news",
                        "title": "10 News",
                        "link": {"href": "/news/10-news/nws261207aengz", "type": "Internal"},
                    },
                    {
                        "urlCode": "spt260825lkspd",
                        "contentType": "sport",
                        "title": "Australia Cup",
                        "link": {"href": "/sport/australia-cup/spt260825lkspd", "type": "Internal"},
                    },
                    {
                        "urlCode": "tpv123",
                        "contentType": "clips",
                        "title": "NCIS Extra",
                        "link": {"href": "/ncis/extras/clip", "type": "Internal"},
                    },
                    {
                        "urlCode": "tpvclip1",
                        "contentType": "clips",
                        "title": "NCIS Flat Video Clip",
                        "link": {"href": "/ncis/sh190320osw/video/tpvclip1", "type": "Internal"},
                    },
                    {
                        "urlCode": "tpvvid1",
                        "contentType": "shows",
                        "title": "Direct Video Route",
                        "link": {"href": "/ncis/sh190320osw/video/tpvvid1", "type": "Internal"},
                    },
                    {
                        "urlCode": "sh999clip",
                        "contentType": "clips",
                        "title": "Clip With Show Route",
                        "link": {"href": "/show/clip-show/sh999clip", "type": "Internal"},
                    },
                    {
                        "urlCode": "sh999none",
                        "title": "Missing Content Type",
                        "link": {"href": "/show/missing-type/sh999none", "type": "Internal"},
                    },
                ]
            )
        ),
    )
    service = make_service(title="NCIS", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [
        ("NCIS", "https://10.com.au/show/ncis/sh190320osw"),
        ("NCIS: Sydney", "https://10.com.au/show/ncis-sydney/sh231127lqxhy"),
    ]


def test_search_paginates_past_filtered_pages_and_never_sends_bearer_auth() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "ch1",
                        "contentType": "channel",
                        "title": "MasterChef Channel",
                        "link": {"href": "/live/MasterChef", "type": "Internal"},
                    }
                ],
                page=1,
                total_pages=2,
                has_more=True,
            )
        ),
    )
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh180829bgu",
                        "contentType": "shows",
                        "title": "MasterChef",
                        "link": {"href": "/show/masterchef/sh180829bgu", "type": "Internal"},
                    }
                ],
                page=2,
                total_pages=2,
                has_more=False,
            )
        ),
    )
    service = make_service(title="MasterChef", session=session)
    service.access_token = "secret-access-token"

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [
        ("MasterChef", "https://10.com.au/show/masterchef/sh180829bgu")
    ]
    assert [call[2]["params"] for call in session.calls] == [
        {"term": "masterchef", "page": 1},
        {"term": "masterchef", "page": 2},
    ]
    for _, _, kwargs in session.calls:
        assert "Authorization" not in kwargs.get("headers", {})
    assert session.headers == {}


def test_search_preserves_earlier_page_results_when_a_later_page_fails(caplog: pytest.LogCaptureFixture) -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh190320osw",
                        "contentType": "shows",
                        "title": "NCIS",
                        "link": {"href": "/show/ncis/sh190320osw", "type": "Internal"},
                    }
                ],
                page=1,
                total_pages=2,
                has_more=True,
            )
        ),
    )
    session.add("GET", SEARCH_URL, FakeResponse(status_code=503))
    service = make_service(title="NCIS", session=session)
    caplog.set_level("WARNING", logger="TEN")

    results = list(service.search())

    assert [call[2]["params"] for call in session.calls] == [
        {"term": "ncis", "page": 1},
        {"term": "ncis", "page": 2},
    ]
    assert [(result.title, result.url) for result in results] == [("NCIS", "https://10.com.au/show/ncis/sh190320osw")]
    assert [record.getMessage() for record in caplog.records if record.name == "TEN"] == [
        "TEN search stopped after page 1 (HTTPError); returning partial results"
    ]


def test_search_normalizes_query_punctuation() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh231127lqxhy",
                        "contentType": "shows",
                        "title": "NCIS: Sydney",
                        "link": {"href": "/show/ncis-sydney/sh231127lqxhy", "type": "Internal"},
                    }
                ]
            )
        ),
    )
    service = make_service(title="NCIS: Sydney!", session=session)

    results = list(service.search())

    assert [(result.title, result.url) for result in results] == [
        ("NCIS: Sydney", "https://10.com.au/show/ncis-sydney/sh231127lqxhy")
    ]
    assert session.calls == [
        (
            "GET",
            SEARCH_URL,
            {"params": {"term": "ncis sydney", "page": 1}, "headers": {"Accept": "application/json"}, "timeout": 30},
        )
    ]


def test_search_raises_on_http_failure_and_malformed_json() -> None:
    http_session = FakeSession()
    http_session.add("GET", SEARCH_URL, FakeResponse(status_code=503))
    with pytest.raises(HTTPError, match="HTTP 503"):
        list(make_service(title="NCIS", session=http_session).search())

    bad_json_session = FakeSession()
    bad_json_session.add("GET", SEARCH_URL, FakeResponse(ValueError("not json")))
    with pytest.raises(ValueError, match="not valid JSON"):
        list(make_service(title="NCIS", session=bad_json_session).search())

    missing_items_session = FakeSession()
    missing_items_session.add("GET", SEARCH_URL, FakeResponse({"title": "Recommended For You"}))
    with pytest.raises(ValueError, match="did not include items"):
        list(make_service(title="NCIS", session=missing_items_session).search())


@pytest.mark.parametrize(
    "items",
    [
        [],
        [{"urlCode": "ch1", "contentType": "channel", "title": "Live Channel", "link": {"href": "/live/ch1"}}],
    ],
)
def test_search_returns_nothing_without_usable_results(items: list[dict[str, object]]) -> None:
    session = FakeSession()
    session.add("GET", SEARCH_URL, FakeResponse(search_payload(items)))
    service = make_service(title="Missing", session=session)

    assert list(service.search()) == []


@pytest.mark.parametrize("query", ["!!!", "a", "x!"])
def test_search_returns_nothing_for_short_or_punctuation_queries_without_calling_endpoint(query: str) -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(status_code=400, text="blank query rejected"),
    )
    service = make_service(title=query, session=session)

    assert list(service.search()) == []
    assert session.calls == []


def test_ten_is_discovered_with_the_v6_service_contract() -> None:
    service = load_service(REPOSITORY_ROOT / "TEN/__init__.py")
    assert service.__name__ == "TEN"
    assert service.cli.name == "TEN"
    assert service.AUTH_METHODS == ("pairing",)
    assert service.GEOFENCE == ("au",)


def test_search_does_not_require_a_sign_in() -> None:
    assert TEN.ANONYMOUS_SEARCH is True


def test_public_config_uses_current_tv_pairing_endpoints_without_private_signing() -> None:
    public_config = (REPOSITORY_ROOT / "TEN/config.yaml").read_text()
    assert "api_key" not in public_config
    assert "/api/v1/config" not in public_config
    assert PAIR_URL in public_config
    assert PAIR_STATUS_URL in public_config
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


def write_session(path: Path, state: dict[str, object]) -> None:
    path.write_text(json.dumps(state))
    path.chmod(0o600)


def test_authenticate_reuses_a_fresh_private_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "cached-access",
            "refreshToken": "cached-refresh",
            "expiresAt": 2_000,
        },
    )
    service = make_service(session_file=session_path)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)

    service.authenticate()

    assert service.access_token == "cached-access"
    assert service.session.calls == []


def test_normalize_session_accepts_integral_json_number_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)

    normalized = TEN._normalize_session(
        {
            "accessToken": "access",
            "refreshToken": "refresh",
            "expiresIn": 3_600.0,
        }
    )

    assert normalized == {
        "accessToken": "access",
        "refreshToken": "refresh",
        "expiresIn": 3_600,
        "expiresAt": 4_600,
    }
    assert isinstance(normalized["expiresIn"], int)


def test_authenticate_refreshes_and_persists_a_near_expiry_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "expiresAt": 1_030,
        },
    )
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "new-access", "expiresIn": 3_600}),
    )
    service = make_service(session=session, session_file=session_path)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")

    service.authenticate()

    assert session.calls == [
        (
            "POST",
            REFRESH_URL,
            {
                "headers": {"X-Network-Ten-Auth": "signed-at-request-time"},
                "json": {
                    "accessToken": "old-access",
                    "refreshToken": "old-refresh",
                },
                "timeout": 10,
            },
        )
    ]
    assert json.loads(session_path.read_text()) == {
        "accessToken": "new-access",
        "refreshToken": "old-refresh",
        "expiresIn": 3_600,
        "expiresAt": 4_600,
    }
    assert stat.S_IMODE(session_path.stat().st_mode) == 0o600
    assert service.access_token == "new-access"
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "renewing",
        "authenticated",
    ]


def test_authenticate_rejects_a_refresh_response_without_a_new_access_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    saved = {
        "accessToken": "old-access",
        "refreshToken": "refresh",
        "expiresIn": 3_600,
        "expiresAt": 1_030,
    }
    write_session(session_path, saved)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({}))
    service = make_service(session=session, session_file=session_path)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")

    with pytest.raises(ValueError, match="invalid session refresh"):
        service.authenticate()

    assert json.loads(session_path.read_text()) == saved


def test_authenticate_pairs_when_saved_refresh_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "revoked-access",
            "refreshToken": "revoked-refresh",
            "expiresAt": 900,
        },
    )
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse(status_code=401))
    service = make_service(session=session, session_file=session_path)
    paired = {
        "accessToken": "paired-access",
        "refreshToken": "paired-refresh",
        "expiresIn": 3_600,
    }
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")
    monkeypatch.setattr(service, "_pair_interactively", lambda: paired)

    service.authenticate()

    assert json.loads(session_path.read_text()) == {
        **paired,
        "expiresAt": 4_600,
    }
    assert service.access_token == "paired-access"


@pytest.mark.parametrize("status_code", [400, 401, 403])
def test_a_refused_refresh_logs_its_http_status_without_secrets_and_repairs(
    status_code: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "revoked-access", "refreshToken": "revoked-refresh", "expiresAt": 900},
    )
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse(status_code=status_code, text="refused revoked-refresh"))
    service = make_service(session=session, session_file=session_path)
    paired = {"accessToken": "paired-access", "refreshToken": "paired-refresh", "expiresIn": 3_600}
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")
    monkeypatch.setattr(service, "_pair_interactively", lambda: paired)
    caplog.set_level("WARNING", logger="TEN")

    service.authenticate()

    assert service.access_token == "paired-access"
    warnings = [record.getMessage() for record in caplog.records if record.name == "TEN"]
    assert warnings == [f"TEN refused the saved session renewal (HTTP {status_code}); pairing a new device"]
    logged = " ".join(warnings)
    for secret in ("revoked-access", "revoked-refresh", REFRESH_URL):
        assert secret not in logged


def test_authenticate_rejects_a_saved_session_without_a_refresh_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(session_path, {"accessToken": "access", "expiresAt": 2_000})
    service = make_service(session_file=session_path)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)

    with pytest.raises(ValueError, match="saved session is invalid"):
        service.authenticate()

    assert service.session.calls == []


def test_authenticate_rejects_a_session_file_with_broad_permissions(
    tmp_path: Path,
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "access", "refreshToken": "refresh", "expiresAt": 2_000},
    )
    session_path.chmod(0o644)
    service = make_service(session_file=session_path)

    with pytest.raises(ValueError, match="owner-only"):
        service.authenticate()

    assert service.session.calls == []


def test_authenticate_keeps_an_unexpired_session_during_a_refresh_outage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "access", "refreshToken": "refresh", "expiresAt": 1_030},
    )
    session = FakeSession()
    session.add("POST", REFRESH_URL, RequestException("temporary outage"))
    service = make_service(session=session, session_file=session_path)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")

    service.authenticate()

    assert service.access_token == "access"
    assert [call[:2] for call in session.calls] == [("POST", REFRESH_URL)]


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503])
def test_authenticate_keeps_an_unexpired_session_on_a_transient_refresh_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status_code: int
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "access", "refreshToken": "refresh", "expiresAt": 1_030},
    )
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse(status_code=status_code))
    service = make_service(session=session, session_file=session_path)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("a transient status must not pair"))

    service.authenticate()

    assert service.access_token == "access"


def test_forced_refresh_adopts_a_token_another_run_already_refreshed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "newer-access", "refreshToken": "newer-refresh", "expiresAt": 5_000},
    )
    service = make_service(session_file=session_path)
    service.access_token = "rejected-access"
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)

    service._ensure_fresh_access_token(force=True)

    assert service.access_token == "newer-access"
    assert service.session.calls == []


@pytest.mark.parametrize(
    "outage",
    [requests.ConnectionError, requests.exceptions.RetryError, 520],
    ids=["connection", "retries-exhausted", "server-error"],
)
def test_authenticate_does_not_keep_an_expired_session_during_a_refresh_outage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outage: type[RequestException] | int,
    assert_retryable_outage: Callable[..., None],
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "access", "refreshToken": "refresh", "expiresAt": 900},
    )
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse(status_code=outage)
        if isinstance(outage, int)
        else outage(
            "HTTPSConnectionPool(host='10.com.au', port=443): Max retries exceeded with url: /api/token/refresh "
            "(Caused by ResponseError('too many 503 error responses'))"
        ),
    )
    service = make_service(session=session, session_file=session_path)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")
    monkeypatch.setattr(
        service,
        "_pair_interactively",
        lambda: pytest.fail("an outage must not start pairing"),
    )

    with pytest.raises(ProviderUnavailableError) as raised:
        service.authenticate()

    assert "/api/token/refresh" not in str(raised.value)
    assert_retryable_outage(raised.value)


@pytest.mark.parametrize(
    "refresh_url",
    ["http://10.com.au/api/token/refresh", "https://example.invalid/api/token/refresh"],
)
def test_authenticate_rejects_an_unsafe_refresh_url_before_sending_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, refresh_url: str
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {"accessToken": "access", "refreshToken": "refresh", "expiresAt": 900},
    )
    service = make_service(session_file=session_path)
    service.config["endpoints"]["refresh"] = refresh_url
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)

    with pytest.raises(ValueError, match="refresh URL must use HTTPS on 10.com.au") as error:
        service.authenticate()

    assert refresh_url not in str(error.value)
    assert service.session.calls == []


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


def test_authenticated_get_repairs_a_rejected_session_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "rejected-access",
            "refreshToken": "saved-refresh",
            "expiresIn": 3_600,
            "expiresAt": 2_000,
        },
    )
    url = "https://10.com.au/api/catalogue"
    session = FakeSession()
    session.add("GET", url, FakeResponse(status_code=401))
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "repaired-access", "expiresIn": 3_600}),
    )
    session.add("GET", url, FakeResponse({"ok": True}))
    service = make_service(session=session, session_file=session_path)
    service.observe_authentication = authentication_observations.append
    service.access_token = "rejected-access"
    service._access_token_expires_at = 2_000
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")

    assert service._request("GET", url) == {"ok": True}

    assert [call[:2] for call in session.calls] == [
        ("GET", url),
        ("POST", REFRESH_URL),
        ("GET", url),
    ]
    assert session.calls[0][2]["headers"] == {"Authorization": "Bearer rejected-access"}
    assert session.calls[2][2]["headers"] == {"Authorization": "Bearer repaired-access"}
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "session_present",
        "session_rejected",
        "renewing",
        "authenticated",
    ]


def test_authenticated_get_keeps_recovery_pending_until_a_later_request_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "expiresIn": 3_600,
            "expiresAt": 2_000,
        },
    )
    url = "https://10.com.au/api/catalogue"
    session = FakeSession()
    session.add("GET", url, FakeResponse(status_code=401))
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "new-access", "expiresIn": 3_600}),
    )
    session.add("GET", url, FakeResponse(status_code=503))
    session.add("GET", url, FakeResponse({"ok": True}))
    service = make_service(session=session, session_file=session_path)
    service.observe_authentication = authentication_observations.append
    service.access_token = "old-access"
    service._access_token_expires_at = 2_000
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")

    assert service._authenticated_get(url).status_code == 503
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "session_present",
        "session_rejected",
        "renewing",
    ]

    assert service._authenticated_get(url).status_code == 200
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "session_present",
        "session_rejected",
        "renewing",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "pairing"


def test_authenticated_get_does_not_repair_an_entitlement_denial(
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    url = "https://10.com.au/api/catalogue"
    session = FakeSession()
    session.add("GET", url, FakeResponse(status_code=403))
    service = make_service(session=session)
    service.observe_authentication = authentication_observations.append
    service.access_token = "access-token"
    monkeypatch.setattr(
        service,
        "_ensure_fresh_access_token",
        lambda *, force=False: pytest.fail("entitlement denial must not renew authentication"),
    )

    with pytest.raises(HTTPError, match="HTTP 403"):
        service._request("GET", url)

    assert authentication_observations == []


def test_authenticated_get_stops_after_one_repair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "rejected-access",
            "refreshToken": "refresh",
            "expiresAt": 2_000,
        },
    )
    url = "https://10.com.au/api/catalogue"
    session = FakeSession()
    session.add("GET", url, FakeResponse(status_code=401))
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "repaired-access", "expiresIn": 3_600}),
    )
    session.add("GET", url, FakeResponse(status_code=403))
    service = make_service(session=session, session_file=session_path)
    service.access_token = "rejected-access"
    service._access_token_expires_at = 2_000
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")

    with pytest.raises(HTTPError, match="HTTP 403"):
        service._request("GET", url)

    assert [call[:2] for call in session.calls] == [
        ("GET", url),
        ("POST", REFRESH_URL),
        ("GET", url),
    ]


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


CAPTURED_CATALOGUES: dict[str, dict[str, object]] = json.loads(
    (Path(__file__).parent / "fixtures" / "season_catalogues.json").read_text()
)


def v3_season_page(
    items: list[dict[str, object]],
    *,
    page: int = 1,
    total_pages: int = 1,
    has_more: bool = False,
) -> FakeResponse:
    return FakeResponse(
        {
            "items": items,
            "pagination": {
                "pageNumber": page,
                "pageSize": 100,
                "hasMore": has_more,
                "totalResults": len(items),
                "pageItemCount": len(items),
                "totalPages": total_pages,
            },
        }
    )


def v3_episode_item(
    url_code: str,
    title: str,
    *,
    show_slug: str = "example-show",
    show_code: str = "sh100000exa",
    image: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    item: dict[str, object] = {
        "urlCode": url_code,
        "title": title,
        "contentType": "video",
        "link": {"href": f"/{show_slug}/{show_code}/video/{url_code}", "type": "Internal"},
    }
    if image is not None:
        item["image"] = image
    return item


def serve_v3_show(
    session: FakeSession,
    show_code: str,
    *seasons: tuple[str, str, list[FakeResponse]],
    title: str = "Example Show",
    image: list[dict[str, str]] | None = None,
) -> None:
    seasons_url = f"{SHOWS_URL}/{show_code}/seasons/episodes"
    show_payload: dict[str, object] = {
        "urlCode": show_code,
        "title": title,
        "contentType": "shows",
        "subNavs": [
            {"title": "Episodes", "type": "Episodes", "apiEndpoint": seasons_url},
            {"title": "Extras", "type": "Extras", "apiEndpoint": f"{SHOWS_URL}/{show_code}/seasons/extras"},
        ],
    }
    if image is not None:
        show_payload["image"] = image
    session.add("GET", f"{SHOWS_URL}/{show_code}", FakeResponse(show_payload))
    season_list = []
    for season_code, season_title, pages in seasons:
        endpoint = f"{SHOWS_URL}/{show_code}/season/{season_code}/episodes"
        season_list.append({"urlCode": season_code, "title": season_title, "apiEndpoint": endpoint})
        for page_response in pages:
            session.add("GET", endpoint, page_response)
    session.add("GET", seasons_url, FakeResponse(season_list))


def test_show_catalogue_replays_captured_v3_catalogues_without_per_episode_requests() -> None:
    title_url = "https://10.com.au/show/australian-survivor/sh180829hdu"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh180829hdu",
        ("ss260209cnfmz", "Season 12: Redemption", [FakeResponse(CAPTURED_CATALOGUES["survivor_12"])]),
        title="Australian Survivor",
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert [(e.id, e.title, e.season, e.number, e.name) for e in episodes] == [
        ("tpv260409disko", "Australian Survivor", 12, 23, "Ep.23"),
        ("tpv260414sahym", "Australian Survivor", 12, 24, "Ep.24"),
    ]
    assert episodes[1].data["playbackApiEndpoint"] == f"{VIDEOS_URL}/playback/tpv260414sahym"
    assert [url for _, url, _ in session.calls if url.startswith(VIDEOS_URL)] == []
    assert len(session.calls) == 3


def test_show_catalogue_skips_non_video_tiles_and_parses_ep_numbers() -> None:
    title_url = "https://10.com.au/show/big-brother/sh251001ntbfa"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh251001ntbfa",
        ("ss261006jfxzk", "Season 2026", [FakeResponse(CAPTURED_CATALOGUES["big_brother"])]),
        title="Big Brother",
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert [(e.id, e.season, e.number, e.name) for e in episodes] == [
        ("tpv261116xoaeh", 2026, 19, "Ep.19"),
        ("tpv261118kiszh", 2026, 21, "Ep.21"),
    ]


def test_show_catalogue_paginates_large_seasons() -> None:
    title_url = "https://10.com.au/show/neighbours/sh190320tgy"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh190320tgy",
        (
            "ss240821sxnjw",
            "Season 42",
            [
                FakeResponse(CAPTURED_CATALOGUES["neighbours_42_p1"]),
                FakeResponse(CAPTURED_CATALOGUES["neighbours_42_p2"]),
            ],
        ),
        title="Neighbours",
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert [(e.id, e.season, e.number, e.name) for e in episodes] == [
        ("tpv251127zgvmd", 42, 9362, "Ep.9362"),
        ("tpv251127osyqp", 42, 9363, "Ep.9363"),
    ]
    season_calls = [call for call in session.calls if call[1].endswith("/episodes") and "/season/" in call[1]]
    assert [call[2]["params"] for call in season_calls] == [
        {"page": 1, "pageSize": 100},
        {"page": 2, "pageSize": 100},
    ]


def test_show_catalogue_resolves_named_episodes_via_video_api() -> None:
    title_url = "https://10.com.au/show/ncis/sh190320osw"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh190320osw",
        ("ss190401yfl", "Season 13", [FakeResponse(CAPTURED_CATALOGUES["ncis_13"])]),
        title="NCIS",
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv250605bfrec",
        FakeResponse(
            {
                "id": "tpv250605bfrec",
                "tvShow": "NCIS",
                "season": "13",
                "episode": "14",
                "vodTitle": "S13 Ep. 14 - Decompressed",
                "playbackApiEndpoint": f"{VIDEOS_URL}/playback/tpv250605bfrec",
            }
        ),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv250609mosrh",
        FakeResponse(
            {
                "id": "tpv250609mosrh",
                "tvShow": "NCIS",
                "season": "13",
                "episode": "15",
                "vodTitle": "S13 Ep. 15 - React",
                "playbackApiEndpoint": f"{VIDEOS_URL}/playback/tpv250609mosrh",
            }
        ),
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert [(e.id, e.title, e.season, e.number, e.name) for e in episodes] == [
        ("tpv250605bfrec", "NCIS", 13, 14, "Decompressed"),
        ("tpv250609mosrh", "NCIS", 13, 15, "React"),
    ]


def test_show_catalogue_skips_unnumbered_season_teasers_and_keeps_real_seasons() -> None:
    title_url = "https://10.com.au/show/australian-survivor/sh180829hdu"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh180829hdu",
        ("ss261120nhoqb", "Season 13: Rivals", [FakeResponse(CAPTURED_CATALOGUES["survivor_13_promo"])]),
        ("ss260209cnfmz", "Season 12: Redemption", [FakeResponse(CAPTURED_CATALOGUES["survivor_12"])]),
        title="Australian Survivor",
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv261120oznqt",
        FakeResponse(
            {
                "id": "tpv261120oznqt",
                "tvShow": "Australian Survivor",
                "season": "13",
                "vodTitle": "S13 Ep. -1",
            }
        ),
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv260409disko", "tpv260414sahym"]


def test_show_catalogue_continues_pagination_past_duplicate_middle_page() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh100000exa",
        (
            "ss100000s1",
            "Season 1",
            [
                v3_season_page([v3_episode_item("tpv001", "Ep.1")], page=1, total_pages=3, has_more=True),
                v3_season_page([v3_episode_item("tpv001", "Ep.1")], page=2, total_pages=3, has_more=True),
                v3_season_page([v3_episode_item("tpv002", "Ep.2")], page=3, total_pages=3, has_more=False),
            ],
        ),
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv001", "tpv002"]


def test_show_catalogue_continues_pagination_past_non_video_page_without_total_pages() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh100000exa",
        (
            "ss100000s1",
            "Season 1",
            [
                FakeResponse(
                    {
                        "items": [v3_episode_item("tpv001", "Ep.1")],
                        "pagination": {"pageNumber": 1, "hasMore": True},
                    }
                ),
                FakeResponse(
                    {
                        "items": [{"contentType": "custom_tile", "title": "Vote Now", "urlCode": None}],
                        "pagination": {"pageNumber": 2, "hasMore": True},
                    }
                ),
                FakeResponse(
                    {
                        "items": [v3_episode_item("tpv002", "Ep.2")],
                        "pagination": {"pageNumber": 3, "hasMore": False},
                    }
                ),
            ],
        ),
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv001", "tpv002"]


def test_show_catalogue_pagination_stops_on_mismatched_page_number_and_duplicate_signature() -> None:
    mismatch_session = FakeSession()
    serve_v3_show(
        mismatch_session,
        "sh100000exa",
        (
            "ss100000s1",
            "Season 1",
            [
                v3_season_page([v3_episode_item("tpv001", "Ep.1")], page=1, total_pages=3, has_more=True),
                v3_season_page([v3_episode_item("tpv002", "Ep.2")], page=1, total_pages=3, has_more=True),
            ],
        ),
    )
    mismatch_service = make_service(title="https://10.com.au/show/example-show/sh100000exa", session=mismatch_session)
    assert [e.id for e in mismatch_service.get_titles()] == ["tpv001", "tpv002"]
    assert len([c for c in mismatch_session.calls if "/season/" in c[1]]) == 2

    sig_session = FakeSession()
    serve_v3_show(
        sig_session,
        "sh100000exa",
        (
            "ss100000s1",
            "Season 1",
            [
                FakeResponse({"items": [v3_episode_item("tpv001", "Ep.1")], "pagination": {"hasMore": True}}),
                FakeResponse({"items": [v3_episode_item("tpv002", "Ep.2")], "pagination": {"hasMore": True}}),
                FakeResponse({"items": [v3_episode_item("tpv002", "Ep.2")], "pagination": {"hasMore": True}}),
            ],
        ),
    )
    sig_service = make_service(title="https://10.com.au/show/example-show/sh100000exa", session=sig_session)
    assert [e.id for e in sig_service.get_titles()] == ["tpv001", "tpv002"]
    assert len([c for c in sig_session.calls if "/season/" in c[1]]) == 3


def test_show_catalogue_matches_episodes_nav_by_title_and_rejects_missing_nav() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    seasons_url = f"{SHOWS_URL}/sh100000exa/seasons/episodes"
    season_ep_url = f"{SHOWS_URL}/sh100000exa/season/ss100000s1/episodes"

    title_fallback_session = FakeSession()
    title_fallback_session.add(
        "GET",
        f"{SHOWS_URL}/sh100000exa",
        FakeResponse(
            {
                "urlCode": "sh100000exa",
                "title": "Example Show",
                "subNavs": [
                    {"title": "Extras", "apiEndpoint": f"{SHOWS_URL}/sh100000exa/seasons/extras"},
                    {"title": "Episodes", "apiEndpoint": seasons_url},
                ],
            }
        ),
    )
    title_fallback_session.add(
        "GET",
        seasons_url,
        FakeResponse([{"urlCode": "ss100000s1", "title": "Season 1", "apiEndpoint": season_ep_url}]),
    )
    title_fallback_session.add("GET", season_ep_url, v3_season_page([v3_episode_item("tpv001", "Ep.1")]))
    assert [e.id for e in make_service(title=title_url, session=title_fallback_session).get_titles()] == ["tpv001"]

    missing_nav_session = FakeSession()
    missing_nav_session.add(
        "GET",
        f"{SHOWS_URL}/sh100000exa",
        FakeResponse(
            {
                "urlCode": "sh100000exa",
                "title": "Example Show",
                "subNavs": [{"title": "About", "type": "About", "apiEndpoint": f"{SHOWS_URL}/sh100000exa/about"}],
            }
        ),
    )
    with pytest.raises(ValueError, match="TEN show did not include an episodes endpoint"):
        make_service(title=title_url, session=missing_nav_session).get_titles()


def test_show_catalogue_promo_does_not_suppress_later_numbered_episode_with_same_id() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh100000exa",
        ("ss100000s2", "Season 2", [v3_season_page([v3_episode_item("tpvshared", "Season Teaser")])]),
        ("ss100000s1", "Season 1", [v3_season_page([v3_episode_item("tpvshared", "Ep.1")])]),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpvshared",
        FakeResponse({"id": "tpvshared", "tvShow": "Example Show", "season": "2", "vodTitle": "S2 Ep. -1"}),
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert [(e.id, e.season, e.number) for e in episodes] == [("tpvshared", 1, 1)]


def test_show_catalogue_strips_the_show_prefix_from_item_titles() -> None:
    title_url = "https://10.com.au/show/the-simple-life/sh200703zrjwi"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh200703zrjwi",
        (
            "ss200703aiqbp",
            "Season 1",
            [
                v3_season_page(
                    [
                        v3_episode_item(
                            "tpv200703nidzu",
                            "The Simple Life - S1 Ep. 1",
                            show_slug="the-simple-life",
                            show_code="sh200703zrjwi",
                        )
                    ]
                )
            ],
        ),
        title="The Simple Life",
    )
    service = make_service(title=title_url, session=session)

    episodes = list(service.get_titles())

    assert [(e.season, e.number, e.name) for e in episodes] == [(1, 1, "S1 Ep. 1")]


def test_show_catalogue_fails_when_video_lookup_returns_malformed_episode_number() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh100000exa",
        ("ss100000s1", "Season 1", [v3_season_page([v3_episode_item("tpv000000000d1", "Thu 11 Dec")])]),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv000000000d1",
        FakeResponse({"id": "tpv000000000d1", "season": "1", "episode": "not-a-number"}),
    )
    service = make_service(title=title_url, session=session)

    with pytest.raises(ValueError, match="TEN returned invalid episode number"):
        service.get_titles()


def test_show_catalogue_rejects_off_host_subnav_endpoint() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    session = FakeSession()
    session.add(
        "GET",
        f"{SHOWS_URL}/sh100000exa",
        FakeResponse(
            {
                "urlCode": "sh100000exa",
                "title": "Example Show",
                "subNavs": [{"type": "Episodes", "apiEndpoint": "https://example.invalid/seasons"}],
            }
        ),
    )
    service = make_service(title=title_url, session=session)

    with pytest.raises(ValueError, match="TEN provider request URL must use HTTPS on 10.com.au"):
        service.get_titles()


def test_legacy_show_url_resolves_nextjs_flight_metadata() -> None:
    title_url = "https://10.com.au/australian-survivor"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=next_flight_html(
                '{"basePath":"/show/other-show/sh000000oth"},'
                '{"pageType":"shows","basePath":"/show/australian-survivor/sh180829hdu","displayPath":"/show/australian-survivor"}'
            ),
            url="https://10.com.au/show/australian-survivor",
        ),
    )
    serve_v3_show(
        session,
        "sh180829hdu",
        ("ss260209cnfmz", "Season 12: Redemption", [FakeResponse(CAPTURED_CATALOGUES["survivor_12"])]),
        title="Australian Survivor",
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv260409disko", "tpv260414sahym"]


def test_explicit_show_url_does_not_resolve_to_same_slug_movie_in_flight() -> None:
    title_url = "https://10.com.au/show/example-show"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=next_flight_html(
                '{"basePath":"/movie/example-show/mv260825exa"},'
                '{"hero":{"heroUrlCode":"sh100000exa","heroTitle":"Example Show"}}'
            ),
            url="https://10.com.au/show/example-show",
        ),
    )
    serve_v3_show(
        session,
        "sh100000exa",
        ("ss100000s1", "Season 1", [v3_season_page([v3_episode_item("tpv001", "Ep.1")])]),
        title="Example Show",
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv001"]


def test_legacy_url_keeps_requested_slug_when_final_url_is_unrecognized() -> None:
    title_url = "https://10.com.au/australian-survivor"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=next_flight_html(
                '{"basePath":"/show/other-show/sh000000oth"},{"basePath":"/show/australian-survivor/sh180829hdu"}'
            ),
            url="https://10.com.au/home/featured",
        ),
    )
    serve_v3_show(
        session,
        "sh180829hdu",
        ("ss260209cnfmz", "Season 12: Redemption", [FakeResponse(CAPTURED_CATALOGUES["survivor_12"])]),
        title="Australian Survivor",
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv260409disko", "tpv260414sahym"]


def test_flight_resolution_prefers_hero_over_unrelated_base_path() -> None:
    title_url = "https://10.com.au/show/example-show"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=next_flight_html(
                '{"basePath":"/show/related-show/sh100000rel"},'
                '{"hero":{"heroUrlCode":"sh100000exa","heroTitle":"Example Show"}}'
            ),
            url="https://10.com.au/show/example-show",
        ),
    )
    serve_v3_show(
        session,
        "sh100000exa",
        ("ss100000s1", "Season 1", [v3_season_page([v3_episode_item("tpv001", "Ep.1")])]),
        title="Example Show",
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv001"]


def test_explicit_show_url_preserves_kind_when_redirected_to_bare_slug() -> None:
    title_url = "https://10.com.au/show/example-show"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=next_flight_html(
                '{"basePath":"/movie/example-show/mv260825exa"},'
                '{"hero":{"heroUrlCode":"sh100000exa","heroTitle":"Example Show"}}'
            ),
            url="https://10.com.au/example-show",
        ),
    )
    serve_v3_show(
        session,
        "sh100000exa",
        ("ss100000s1", "Season 1", [v3_season_page([v3_episode_item("tpv001", "Ep.1")])]),
        title="Example Show",
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv001"]


def test_title_page_without_flight_metadata_reports_missing_catalogue_metadata() -> None:
    title_url = "https://10.com.au/example-show"
    session = FakeSession()
    session.add("GET", title_url, FakeResponse(text="<html><body>No metadata</body></html>"))
    service = make_service(title=title_url, session=session)

    with pytest.raises(ValueError, match="TEN title page did not include catalogue metadata"):
        service.get_titles()


def test_movie_catalogue_maps_one_movie() -> None:
    title_url = "https://10.com.au/movie/big-fish/mv260825lqioh"
    session = FakeSession()
    session.add(
        "GET",
        f"{MOVIES_URL}/mv260825lqioh",
        FakeResponse(
            {
                "urlCode": "mv260825lqioh",
                "title": "Big Fish",
                "marqueeButtons": [
                    {
                        "title": "Play Now",
                        "type": "VideoPost",
                        "link": {"href": "/big-fish/mv260825lqioh/video/tpv260301hbrlg", "type": "Internal"},
                    }
                ],
                "image": [{"src": "https://10.com.au/ip/s3/big-fish-hero.jpg", "type": "HeroLarge"}],
            }
        ),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv260301hbrlg",
        FakeResponse(
            {
                "id": "tpv260301hbrlg",
                "title": "Big Fish",
                "season": "2003",
                "playbackApiEndpoint": f"{VIDEOS_URL}/playback/tpv260301hbrlg",
                "posterImageUrl": "https://10.com.au/ip/s3/big-fish-poster.jpg",
            }
        ),
    )
    service = make_service(title=title_url, session=session)

    movies = list(service.get_titles())

    assert len(movies) == 1
    assert (movies[0].id, movies[0].name, movies[0].year) == ("tpv260301hbrlg", "Big Fish", 2003)
    assert movies[0].data["playbackApiEndpoint"] == f"{VIDEOS_URL}/playback/tpv260301hbrlg"
    assert movies[0].data["cover_url"] == "https://10.com.au/ip/s3/big-fish-poster.jpg"


@pytest.mark.parametrize("raw_season", ["1", "²", True])
def test_movie_ignores_non_year_season_numbers(raw_season: object) -> None:
    title_url = "https://10.com.au/movie/expedition-australia/mv260825wkzbx"
    session = FakeSession()
    session.add(
        "GET",
        f"{MOVIES_URL}/mv260825wkzbx",
        FakeResponse(
            {
                "urlCode": "mv260825wkzbx",
                "title": "Expedition Australia",
                "marqueeButtons": [
                    {
                        "title": "Play Now",
                        "type": "VideoPost",
                        "link": {"href": "/expedition-australia/mv260825wkzbx/video/tpv250501myebq"},
                    }
                ],
            }
        ),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv250501myebq",
        FakeResponse({"id": "tpv250501myebq", "title": "Expedition: Spice Islands", "season": raw_season}),
    )
    service = make_service(title=title_url, session=session)

    movies = list(service.get_titles())

    assert len(movies) == 1
    assert (movies[0].name, movies[0].year) == ("Expedition Australia", None)


@pytest.mark.parametrize(
    "title_url",
    [
        "https://10.com.au/example/episodes/season-1/episode-3/tpv123",
        "https://10.com.au/show/example/season-1/episodes/video/tpv123",
        "https://10.com.au/example/sh100000exa/video/tpv123",
    ],
)
def test_direct_episode_url_maps_one_episode_without_show_lookup(title_url: str) -> None:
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


@pytest.mark.parametrize(
    "title_url",
    [
        "https://10.com.au/movie/big-fish/video/tpv260301hbrlg",
        "https://10.com.au/big-fish/mv260825lqioh/video/tpv260301hbrlg",
    ],
)
def test_direct_movie_video_url_maps_one_movie(title_url: str) -> None:
    session = FakeSession()
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv260301hbrlg",
        FakeResponse({"id": "tpv260301hbrlg", "title": "Big Fish", "season": "2003"}),
    )
    service = make_service(title=title_url, session=session)

    movies = list(service.get_titles())

    assert len(movies) == 1
    assert (movies[0].id, movies[0].name, movies[0].year) == ("tpv260301hbrlg", "Big Fish", 2003)
    assert [call[:2] for call in session.calls] == [("GET", f"{VIDEOS_URL}/tpv260301hbrlg")]
    assert session.calls[0][2]["timeout"] == 30


def test_movie_url_on_the_www_host_is_accepted() -> None:
    # www.10.com.au 301-redirects to the apex host; a pasted www URL must not
    # be rejected before any request.
    title_url = "https://www.10.com.au/example-movie"
    session = FakeSession()
    session.add(
        "GET",
        title_url,
        FakeResponse(
            text=next_flight_html('{"hero":{"heroUrlCode":"mv260825exa","heroTitle":"Example Movie"}}'),
            url="https://10.com.au/movie/example-movie",
        ),
    )
    session.add(
        "GET",
        f"{MOVIES_URL}/mv260825exa",
        FakeResponse(
            {
                "urlCode": "mv260825exa",
                "title": "Example Movie",
                "marqueeButtons": [
                    {
                        "type": "VideoPost",
                        "link": {"href": "/example-movie/mv260825exa/video/tpv250001mov"},
                    }
                ],
            }
        ),
    )
    session.add(
        "GET",
        f"{VIDEOS_URL}/tpv250001mov",
        FakeResponse({"id": "movie-1", "title": "Example Movie", "season": 2025}),
    )
    service = make_service(title=title_url, session=session)

    movies = list(service.get_titles())

    assert len(movies) == 1
    assert (movies[0].name, movies[0].year) == ("Example Movie", 2025)


@pytest.mark.parametrize(
    "invalid_url",
    [
        "https://10.com.au/",
        "https://10.com.au/show",
        "https://10.com.au/show/",
        "https://10.com.au/movie",
        "https://10.com.au/live/moviesphere",
        "https://10.com.au/news/10-news/nws123",
        "https://10.com.au/sport/australia-cup/spt123",
        "https://10.com.au/show/bad/mv260825lqioh",
        "https://10.com.au/movie/bad/sh180829hdu",
        "https://10.com.au/live/sh100000exa/video/tpv123",
    ],
)
def test_title_regex_rejects_non_vod_and_bare_section_routes(invalid_url: str) -> None:
    service = make_service(title=invalid_url)

    with pytest.raises(ValueError, match="10.com.au show, movie, or episode URL"):
        service.get_titles()


@pytest.mark.parametrize(
    ("vod_title", "expected"),
    [
        (None, None),
        ("", None),
        ("Example Show - Part 1 - The Start", "Part 1 - The Start"),
        ("Example Show - First Episode", "First Episode"),
        ("First Episode", "First Episode"),
    ],
)
def test_episode_name_strips_only_the_show_prefix(vod_title: str | None, expected: str | None) -> None:
    service = make_service()

    episode = service._episode_from_data(
        {"id": "episode-1", "tvShow": "Example Show", "season": "1", "episode": "1", "vodTitle": vod_title}
    )

    assert episode.name == expected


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

    expected_session = session

    class FakeHLS:
        @classmethod
        def from_url(cls, url: str, session: FakeSession) -> FakeHLS:
            assert (url, session) == (manifest_url, expected_session)
            return cls()

        def to_tracks(self, language: str) -> Tracks:
            assert language == "en"
            return expected_tracks

    monkeypatch.setattr(ten_module, "HLS", FakeHLS)
    service = make_service(session=session)
    service.access_token = "unit-test-access"
    from service_helpers import episode_access

    title = service._episode_from_data(
        {"id": "episode-1", "tvShow": "Example", "episode": 1, "season": 1, "playbackApiEndpoint": playback_url}
    )
    assert episode_access(service, title) == "needs_confirmation"
    tracks = service.get_tracks(title)

    assert episode_access(service, title) == ("eligible" if dai_auth else "needs_confirmation")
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


def test_tracks_repairs_a_rejected_playback_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(
        session_path,
        {
            "accessToken": "rejected-access",
            "refreshToken": "refresh",
            "expiresAt": 2_000,
        },
    )
    playback_url = "https://10.com.au/api/playback"
    stream_url = "https://dai.google.com/ondemand/v1/hls/content/source/vid/video/stream"
    session = FakeSession()
    session.add("GET", playback_url, FakeResponse(status_code=401))
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "repaired-access", "expiresIn": 3_600}),
    )
    session.add(
        "GET",
        playback_url,
        FakeResponse({"dai": {"contentSourceId": "source", "videoId": "video"}}),
    )
    session.add("POST", stream_url, FakeResponse({"stream_manifest": "https://cdn.test/master.m3u8"}))
    expected_tracks = Tracks()

    class FakeHLS:
        @classmethod
        def from_url(cls, url: str, session: FakeSession) -> FakeHLS:
            del url, session
            return cls()

        def to_tracks(self, language: str) -> Tracks:
            assert language == "en"
            return expected_tracks

    monkeypatch.setattr(ten_module, "HLS", FakeHLS)
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")
    service = make_service(session=session, session_file=session_path)
    service.access_token = "rejected-access"
    service._access_token_expires_at = 2_000

    assert service.get_tracks(SimpleNamespace(data={"playbackApiEndpoint": playback_url})) is expected_tracks
    assert [call[:2] for call in session.calls] == [
        ("GET", playback_url),
        ("POST", REFRESH_URL),
        ("GET", playback_url),
        ("POST", stream_url),
    ]
    assert session.calls[0][2]["headers"] == {"Authorization": "Bearer rejected-access"}
    assert session.calls[2][2]["headers"] == {"Authorization": "Bearer repaired-access"}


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


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = make_service(session=requests.Session(), session_file=tmp_path / "ten.json")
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
    session_path = tmp_path / "downstream.services.TEN.json"
    saved = {"accessToken": "revoked-access", "refreshToken": "revoked-refresh", "expiresAt": 900}
    write_session(session_path, saved)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse(status_code=401))
    service = make_service(session=session, session_file=session_path)
    paired = {"accessToken": "paired-access", "refreshToken": "paired-refresh", "expiresIn": 3_600}
    monkeypatch.setattr(ten_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed-at-request-time")
    monkeypatch.setattr(service, "_pair_interactively", lambda: paired)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="TEN")

    service.authenticate()

    assert service.access_token == "paired-access"
    warnings = [record.getMessage() for record in caplog.records if record.name == "TEN"]
    assert warnings == [
        "TEN refused the saved session renewal (HTTP 401); pairing a new device",
        "TEN session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full",
    ]
    assert json.loads(session_path.read_text()) == saved


def _fail_session_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)


def test_a_rotated_refresh_token_that_failed_to_save_is_used_for_the_next_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #369: the file still holds the spent refresh token; a later renewal in the same run must not submit it.
    session_path = tmp_path / "downstream.services.TEN.json"
    write_session(session_path, {"accessToken": "old-access", "refreshToken": "old-refresh", "expiresAt": 1_030})
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"accessToken": "second-access", "refreshToken": "rotated-refresh", "expiresIn": 100}),
    )
    session.add("POST", REFRESH_URL, FakeResponse({"accessToken": "third-access", "expiresIn": 3_600}))
    service = make_service(session=session, session_file=session_path)
    now = [1_000]
    monkeypatch.setattr(ten_module.time, "time", lambda: now[0])
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed")
    _fail_session_writes(monkeypatch)

    service.authenticate()
    now[0] = 1_200
    service._ensure_fresh_access_token()

    assert session.calls[-1][2]["json"] == {"accessToken": "second-access", "refreshToken": "rotated-refresh"}
    assert service.access_token == "third-access"


def test_a_pairing_that_failed_to_save_is_renewed_from_the_run_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_path = tmp_path / "downstream.services.TEN.json"
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"accessToken": "renewed-access", "expiresIn": 3_600}))
    service = make_service(session=session, session_file=session_path)
    paired = {"accessToken": "paired-access", "refreshToken": "paired-refresh", "expiresIn": 100}
    now = [1_000]
    monkeypatch.setattr(ten_module.time, "time", lambda: now[0])
    monkeypatch.setattr(ten_module, "auth_header", lambda: "signed")
    monkeypatch.setattr(service, "_pair_interactively", lambda: dict(paired))
    _fail_session_writes(monkeypatch)

    service.authenticate()
    now[0] = 1_200
    service._ensure_fresh_access_token()

    assert session.calls[-1][2]["json"] == {"accessToken": "paired-access", "refreshToken": "paired-refresh"}
    assert service.access_token == "renewed-access"


def test_artwork_is_populated_across_search_series_and_single_episode() -> None:
    from downstream.downloader.core.wire import serialize_title

    search_session = FakeSession()
    search_session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh180829hdu",
                        "title": "Australian Survivor",
                        "link": {"href": "/show/australian-survivor/sh180829hdu", "type": "Internal"},
                        "contentType": "shows",
                        "image": [
                            {
                                "src": "https://10.com.au/ip/s3/poster.jpg?image-profile=image_poster&io=portrait",
                                "type": "Vertical",
                            }
                        ],
                    },
                    {
                        "urlCode": "sh200107vjklu",
                        "title": "Survivor Special",
                        "link": {"href": "/show/survivor-special/sh200107vjklu", "type": "Internal"},
                        "contentType": "shows",
                        "image": [
                            {
                                "src": "https://10.com.au/ip/s3/search-thumb.jpg?image-profile=index_thumb",
                                "type": "HeroLarge",
                            }
                        ],
                    },
                    {
                        "urlCode": "sh999999bad",
                        "title": "Broken",
                        "link": {"href": "/show/broken-show/sh999999bad", "type": "Internal"},
                        "contentType": "shows",
                        "image": [{"src": "http://insecure.example/bad.jpg", "type": "Vertical"}],
                    },
                ]
            )
        ),
    )
    results = list(make_service(title="Australian Survivor", session=search_session).search())
    assert results[0].image == "https://10.com.au/ip/s3/poster.jpg?image-profile=image_poster&io=portrait"
    assert results[1].image == "https://10.com.au/ip/s3/search-thumb.jpg?image-profile=index_thumb"
    assert results[2].image is None

    series_session = FakeSession()
    serve_v3_show(
        series_session,
        "sh180829hdu",
        (
            "ss190329sun",
            "Season 1",
            [
                v3_season_page(
                    [
                        v3_episode_item(
                            "tpv12345",
                            "Australian Survivor - Ep. 1",
                            show_slug="australian-survivor",
                            show_code="sh180829hdu",
                            image=[
                                {
                                    "src": "https://10play.com.au/ip/vs/ep1-still.jpg?image-profile=image_small",
                                    "type": "Landscape",
                                }
                            ],
                        )
                    ]
                )
            ],
        ),
        title="Australian Survivor",
        image=[
            {"src": "https://10.com.au/ip/s3/logo.png", "type": "Logo"},
            {
                "src": "https://10.com.au/ip/s3/poster.jpg?image-profile=image_poster&io=portrait",
                "type": "HeroLarge",
            },
        ],
    )
    series_svc = make_service(title="https://10.com.au/show/australian-survivor/sh180829hdu", session=series_session)
    serialized_ep = serialize_title(series_svc.get_titles()[0], series_svc)
    assert serialized_ep["cover_url"] == "https://10play.com.au/ip/vs/ep1-still.jpg?image-profile=image_small"
    assert serialized_ep["series_cover_url"] == (
        "https://10.com.au/ip/s3/poster.jpg?image-profile=image_poster&io=portrait"
    )

    ep_session = FakeSession()
    ep_session.add(
        "GET",
        f"{VIDEOS_URL}/tpv12345",
        FakeResponse(
            {
                "id": "tpv12345",
                "tvShow": "Australian Survivor",
                "season": "1",
                "episode": "1",
                "vodTitle": "Australian Survivor - Opening Night",
                "imageUrl": "https://10play.com.au/ip/vs/ep1-direct.jpg",
                "posterImageUrl": "https://10.com.au/ip/s3/show-poster.jpg",
            }
        ),
    )
    single_svc = make_service(
        title="https://10.com.au/australian-survivor/episodes/season-1/episode-1/tpv12345",
        session=ep_session,
    )
    serialized_single = serialize_title(single_svc.get_titles()[0], single_svc)
    assert serialized_single["cover_url"] == "https://10play.com.au/ip/vs/ep1-direct.jpg"
    assert serialized_single["series_cover_url"] == "https://10.com.au/ip/s3/show-poster.jpg"


def test_search_result_ids_open_their_titles() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                [
                    {
                        "urlCode": "sh190320osw",
                        "contentType": "shows",
                        "title": "NCIS",
                        "link": {"href": "/show/ncis/sh190320osw", "type": "Internal"},
                    },
                    {
                        "urlCode": "mv260825lqioh",
                        "contentType": "movie",
                        "title": "Big Fish",
                        "link": {"href": "/movie/big-fish/mv260825lqioh", "type": "Internal"},
                    },
                ]
            )
        ),
    )
    results = list(make_service(title="NCIS", session=session).search())
    assert [result.url for result in results] == [
        "https://10.com.au/show/ncis/sh190320osw",
        "https://10.com.au/movie/big-fish/mv260825lqioh",
    ]

    show_session = FakeSession()
    serve_v3_show(
        show_session,
        "sh190320osw",
        (
            "ss190401yfl",
            "Season 13",
            [v3_season_page([v3_episode_item("tpv000000first", "Ep.1", show_slug="ncis", show_code="sh190320osw")])],
        ),
        title="NCIS",
    )
    assert len(make_service(title=results[0].id, session=show_session).get_titles()) == 1

    movie_session = FakeSession()
    movie_session.add(
        "GET",
        f"{MOVIES_URL}/mv260825lqioh",
        FakeResponse(
            {
                "urlCode": "mv260825lqioh",
                "title": "Big Fish",
                "marqueeButtons": [
                    {"type": "VideoPost", "link": {"href": "/big-fish/mv260825lqioh/video/tpv260301hbrlg"}}
                ],
            }
        ),
    )
    movie_session.add(
        "GET",
        f"{VIDEOS_URL}/tpv260301hbrlg",
        FakeResponse({"id": "tpv260301hbrlg", "title": "Big Fish", "season": "2003"}),
    )
    assert len(make_service(title=results[1].id, session=movie_session).get_titles()) == 1


@pytest.mark.parametrize(
    ("source_id", "video_id"),
    [
        ("../evil", "video"),
        ("source", "video?x=1"),
        ("source/other", "video"),
    ],
)
def test_get_tracks_rejects_unsafe_dai_identifiers(source_id: str, video_id: str) -> None:
    playback_url = "https://10.com.au/api/v2/playback/123"
    session = FakeSession()
    session.add("GET", playback_url, FakeResponse({"dai": {"contentSourceId": source_id, "videoId": video_id}}))
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    with pytest.raises(ValueError, match="DAI"):
        service.get_tracks(SimpleNamespace(data={"playbackApiEndpoint": playback_url}))

    assert len(session.calls) == 1


def test_get_tracks_rejects_non_https_dai_manifest_url() -> None:
    playback_url = "https://10.com.au/api/v2/playback/123"
    stream_url = "https://dai.google.com/ondemand/v1/hls/content/source/vid/video/stream"
    session = FakeSession()
    session.add("GET", playback_url, FakeResponse({"dai": {"contentSourceId": "source", "videoId": "video"}}))
    session.add("POST", stream_url, FakeResponse({"stream_manifest": "http://insecure.example/master.m3u8"}))
    service = make_service(session=session)
    service.access_token = "unit-test-access"

    with pytest.raises(ValueError, match="HTTPS|manifest"):
        service.get_tracks(SimpleNamespace(data={"playbackApiEndpoint": playback_url}))


def test_video_rejects_traversal_url_code() -> None:
    session = FakeSession()
    service = make_service(session=session)
    with pytest.raises(ValueError, match="video ID"):
        service._video("../admin")
    assert session.calls == []


def test_show_catalogue_continues_pagination_past_page_with_only_rejected_url_codes() -> None:
    title_url = "https://10.com.au/show/example-show/sh100000exa"
    session = FakeSession()
    serve_v3_show(
        session,
        "sh100000exa",
        (
            "ss100000s1",
            "Season 1",
            [
                FakeResponse(
                    {
                        "items": [v3_episode_item("../bad-ep", "Ep.1")],
                        "pagination": {"hasMore": True},
                    }
                ),
                FakeResponse(
                    {
                        "items": [v3_episode_item("tpv002", "Ep.2")],
                        "pagination": {"hasMore": False},
                    }
                ),
            ],
        ),
    )
    service = make_service(title=title_url, session=session)

    assert [e.id for e in service.get_titles()] == ["tpv002"]
