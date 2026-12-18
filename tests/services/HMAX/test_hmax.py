from __future__ import annotations

import json
import traceback
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import requests
from langcodes import Language
from requests import ConnectionError as RequestsConnectionError
from requests.cookies import RequestsCookieJar
from yaml import safe_load

from downstream.services.HMAX import HMAX, playready_max_security_level
from downstream.services._common.provider_http import (
    ProviderRequestError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from downstream.downloader.core.api.errors import APIErrorCode, categorize_exception
from downstream.downloader.core.service import Service
from downstream.downloader.core.services import load_service
from downstream.downloader.core.tracks import Chapters, Tracks, Video


CONFIG = {
    "endpoints": {
        "bootstrap": "https://api.example.test/bootstrap",
        "content": "https://api.example.test/cms/routes/{content_type}/{content_id}?include=default",
        "collection": "https://api.example.test/cms/collections/{collection_id}?include=default&pf[show.id]={content_id}&{parameter}",
        "playback": "https://api.example.test/playback",
        "search_page": "https://api.example.test/cms/routes/search?include=default",
        "search": "https://api.example.test/cms/collections/{collection_id}?include=default",
    },
    "headers": {"Accept": "application/json"},
    "device": {
        "headers": {"x-device-info": "hmax/test ({device_id})"},
        "playback": {
            "app_bundle": "hmax",
            "platform": "WEB",
            "device_type": "web",
            "make": "desktop",
            "model": "desktop",
            "browser": "Firefox",
            "browser_version": "153.0",
            "os_name": "Windows",
            "os_version": "NT 10.0",
            "player_sdk": "Beam Player Desktop",
            "player_version": "7.8.0",
            "media_engine": "GLUON_BROWSER",
            "media_engine_version": "9.0.0",
            "width": 1920,
            "height": 1080,
        },
    },
    "ace_region": "AU-VIC",
    "ace_tier": "SL",
    "ace_flags": "1---",
    "time_zone": "Australia/Melbourne",
}


class FakeResponse:
    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = 200
        self.payload = payload
        self.content = content
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        if self.payload is None:
            raise AssertionError("No JSON payload configured")
        return self.payload


class FakeSession:
    def __init__(self, responses: dict[tuple[str, str], FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.cookies = RequestsCookieJar()
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses[("GET", url)]

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses[("POST", url)]


def service_with(title: str, session: FakeSession) -> HMAX:
    service = object.__new__(HMAX)
    service.content_type, service.content_id = HMAX.parse_title(title)
    service.config = CONFIG
    service.session = session
    service.device_id = "device-id"
    service.drm_system = "widevine"
    service.playready_security_level = "sl2000"
    service._api_headers = {}
    return service


def episode_payload() -> dict[str, Any]:
    return {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "variant-genre-generic-show-blueprint-page", "title": "The Example"},
            },
            {
                "id": "episodes-collection",
                "type": "collection",
                "attributes": {
                    "alias": "generic-show-page-rail-episodes-tabbed-content",
                    "component": {
                        "filters": [
                            {
                                "id": "seasonNumber",
                                "initiallySelectedOptionIds": ["1"],
                                "options": [
                                    {"id": "1", "parameter": "pf[seasonNumber]=1", "value": "1"},
                                    {"id": "2", "parameter": "pf[seasonNumber]=2", "value": "2"},
                                ],
                            }
                        ]
                    },
                },
            },
            {
                "id": "episode-2",
                "type": "video",
                "attributes": {
                    "videoType": "EPISODE",
                    "name": "Second",
                    "seasonNumber": 1,
                    "episodeNumber": 2,
                    "airDate": "2026-11-02T00:01:00Z",
                },
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": "edit-2"}},
                },
            },
            {
                "id": "extra-1",
                "type": "video",
                "attributes": {"videoType": "EXTRA", "name": "Trailer"},
                "relationships": {"show": {"data": {"id": "show-id"}}},
            },
            {
                "id": "episode-1",
                "type": "video",
                "attributes": {
                    "videoType": "EPISODE",
                    "name": "First",
                    "seasonNumber": 1,
                    "episodeNumber": 1,
                    "airDate": "2026-11-01T00:01:00Z",
                },
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": "edit-1"}},
                },
            },
        ]
    }


def test_downloader_discovers_hmax_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "HMAX" / "__init__.py"
    )

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "HMAX"
    assert HMAX.cli.name == "HMAX"
    assert HMAX.AUTH_METHODS == ("pairing", "cookies")


def test_checked_in_accept_header_has_no_literal_quotes() -> None:
    config = safe_load(
        (Path(__file__).resolve().parents[3] / "downstream" / "services" / "HMAX" / "config.yaml").read_text()
    )

    assert config["headers"]["Accept"] == "application/json, text/plain, */*"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("show/93ba22b1-833e-47ba-ae94-8ee7b9eefa9a", ("show", "93ba22b1-833e-47ba-ae94-8ee7b9eefa9a")),
        (
            "https://www.hbomax.com/de/de/movie/80bc4915-c826-499f-9961-b422b17559b6",
            ("movie", "80bc4915-c826-499f-9961-b422b17559b6"),
        ),
        (
            "https://www.hbomax.com/mini-series/396999a6-3fff-4af3-802b-10c46d10deff",
            ("show", "396999a6-3fff-4af3-802b-10c46d10deff"),
        ),
        (
            "https://play.hbomax.com/mini-series/396999a6-3fff-4af3-802b-10c46d10deff",
            ("show", "396999a6-3fff-4af3-802b-10c46d10deff"),
        ),
    ],
)
def test_parse_title_accepts_current_hbo_max_paths(title: str, expected: tuple[str, str]) -> None:
    assert HMAX.parse_title(title) == expected


def test_parse_title_rejects_untrusted_hosts() -> None:
    with pytest.raises(ValueError, match="HBO Max show or movie"):
        HMAX.parse_title("https://example.com/show/93ba22b1-833e-47ba-ae94-8ee7b9eefa9a")


def test_authenticate_uses_st_cookie_and_bootstrap_state() -> None:
    bootstrap_url = CONFIG["endpoints"]["bootstrap"]
    session = FakeSession({("POST", bootstrap_url): FakeResponse(headers={"x-wbd-session-state": "current-state"})})
    cookies = RequestsCookieJar()
    cookies.set("st", "private-session-value", domain=".api.hbomax.com")
    cookies.set("session", '{"uuid":"cookie-device-id"}', domain=".hbomax.com")
    service = service_with("show/show-id", session)

    with patch.object(Service, "authenticate") as parent_authenticate:
        service.authenticate(cookies)

    parent_authenticate.assert_called_once_with(cookies, None)
    assert "Authorization" not in session.headers
    assert session.calls[0][0:2] == ("POST", bootstrap_url)
    request_headers = session.calls[0][2]["headers"]
    assert request_headers["Authorization"] == "Bearer private-session-value"
    assert request_headers["x-device-info"] == "hmax/test (cookie-device-id)"
    assert service._api_headers["x-wbd-session-state"] == "current-state"


def test_authenticate_rejects_cookie_jar_without_st(
    authentication_observations: list[object],
) -> None:
    service = service_with("show/show-id", FakeSession({}))
    service.observe_authentication = authentication_observations.append

    with patch.object(Service, "authenticate"), pytest.raises(ValueError, match="st cookie"):
        service.authenticate(RequestsCookieJar())

    assert [item.state.value for item in authentication_observations] == ["ready"]


def test_get_titles_maps_only_playable_show_episodes() -> None:
    content_url = "https://api.example.test/cms/routes/show/show-id?include=default"
    season_url = (
        "https://api.example.test/cms/collections/episodes-collection"
        "?include=default&pf[show.id]=show-id&pf[seasonNumber]=2"
    )
    season_two = {
        "data": {"meta": {"itemsTotalPages": 1}},
        "included": [
            {
                "id": "episode-3",
                "type": "video",
                "attributes": {
                    "videoType": "EPISODE",
                    "name": "Third",
                    "seasonNumber": 2,
                    "episodeNumber": 1,
                    "airDate": "2026-11-03T00:01:00Z",
                },
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": "edit-3"}},
                },
            }
        ],
    }
    session = FakeSession(
        {
            ("GET", content_url): FakeResponse(payload=episode_payload()),
            ("GET", season_url): FakeResponse(payload=season_two),
        }
    )
    service = service_with("show/show-id", session)

    titles = service.get_titles()

    assert [title.id for title in titles] == ["episode-1", "episode-2", "episode-3"]
    assert titles[0].title == "The Example"
    assert titles[0].season == 1
    assert titles[0].number == 1
    # air_date makes the core name files by date; episodes must stay SxxExx.
    assert titles[0].air_date is None
    assert titles[0].year is None
    assert titles[0].data == {"edit_id": "edit-1"}
    assert session.calls == [
        ("GET", content_url, {"headers": {}}),
        ("GET", season_url, {"headers": {}}),
    ]


def season_page(episode_ids: list[str], total_pages: object) -> dict[str, Any]:
    # Shape of a captured collection page: the paging counters sit in
    # data.meta, and the show-level objects repeat on every page.
    meta = {} if total_pages is None else {"itemsTotalPages": total_pages}
    return {
        "data": {"meta": meta},
        "included": [
            {
                "id": episode_id,
                "type": "video",
                "attributes": {
                    "videoType": "EPISODE",
                    "name": episode_id,
                    "seasonNumber": 2,
                    "episodeNumber": int(episode_id.rsplit("-", 1)[1]),
                },
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": f"edit-{episode_id}"}},
                },
            }
            for episode_id in episode_ids
        ],
    }


def test_get_titles_reads_every_page_of_a_long_season() -> None:
    content_url = "https://api.example.test/cms/routes/show/show-id?include=default"
    season_url = (
        "https://api.example.test/cms/collections/episodes-collection"
        "?include=default&pf[show.id]=show-id&pf[seasonNumber]=2"
    )
    session = FakeSession(
        {
            ("GET", content_url): FakeResponse(payload=episode_payload()),
            ("GET", season_url): FakeResponse(payload=season_page(["episode-3", "episode-4"], 3)),
            ("GET", f"{season_url}&page[items.number]=2"): FakeResponse(
                payload=season_page(["episode-4", "episode-5"], 3)
            ),
            ("GET", f"{season_url}&page[items.number]=3"): FakeResponse(payload=season_page(["episode-6"], 3)),
        }
    )
    service = service_with("show/show-id", session)

    titles = service.get_titles()

    assert [title.id for title in titles] == [
        "episode-1",
        "episode-2",
        "episode-3",
        "episode-4",
        "episode-5",
        "episode-6",
    ]
    assert [call[1] for call in session.calls][-2:] == [
        f"{season_url}&page[items.number]=2",
        f"{season_url}&page[items.number]=3",
    ]


def opening_season_payload(meta: object) -> dict[str, Any]:
    payload = episode_payload()
    collection = next(item for item in payload["included"] if item["type"] == "collection")
    # Season 2 is the only other season; drop it so only the opening season is under test.
    collection["attributes"]["component"]["filters"][0]["options"].pop()
    if meta is not None:
        collection["meta"] = meta
    return payload


OPENING_URL = (
    "https://api.example.test/cms/collections/episodes-collection"
    "?include=default&pf[show.id]=show-id&pf[seasonNumber]=1"
)
CONTENT_URL = "https://api.example.test/cms/routes/show/show-id?include=default"


def opening_page(episode_ids: list[str]) -> dict[str, Any]:
    page = season_page(episode_ids, 1)
    for entry in page["included"]:
        entry["attributes"]["seasonNumber"] = 1
    return page


def test_get_titles_makes_no_extra_request_for_a_one_page_opening_season() -> None:
    session = FakeSession({("GET", CONTENT_URL): FakeResponse(payload=opening_season_payload({"itemsTotalPages": 1}))})

    titles = service_with("show/show-id", session).get_titles()

    assert [title.id for title in titles] == ["episode-1", "episode-2"]
    assert [call[1] for call in session.calls] == [CONTENT_URL]


def test_get_titles_reads_the_remaining_pages_of_a_long_opening_season() -> None:
    session = FakeSession(
        {
            ("GET", CONTENT_URL): FakeResponse(payload=opening_season_payload({"itemsTotalPages": 3})),
            ("GET", f"{OPENING_URL}&page[items.number]=2"): FakeResponse(payload=opening_page(["episode-3"])),
            ("GET", f"{OPENING_URL}&page[items.number]=3"): FakeResponse(payload=opening_page(["episode-4"])),
        }
    )

    titles = service_with("show/show-id", session).get_titles()

    assert [title.id for title in titles] == ["episode-1", "episode-2", "episode-3", "episode-4"]
    assert [call[1] for call in session.calls] == [
        CONTENT_URL,
        f"{OPENING_URL}&page[items.number]=2",
        f"{OPENING_URL}&page[items.number]=3",
    ]


@pytest.mark.parametrize("meta", [{}, {"itemsTotalPages": 0}, {"itemsTotalPages": "2"}, {"itemsTotalPages": True}])
def test_get_titles_rejects_an_opening_season_with_an_invalid_page_count(meta: object) -> None:
    session = FakeSession({("GET", CONTENT_URL): FakeResponse(payload=opening_season_payload(meta))})

    with pytest.raises(ValueError, match="page count"):
        service_with("show/show-id", session).get_titles()


@pytest.mark.parametrize("total_pages", [None, 0, -1, "2", True, 2.0])
def test_get_titles_rejects_a_season_without_a_valid_page_count(total_pages: object) -> None:
    content_url = "https://api.example.test/cms/routes/show/show-id?include=default"
    season_url = (
        "https://api.example.test/cms/collections/episodes-collection"
        "?include=default&pf[show.id]=show-id&pf[seasonNumber]=2"
    )
    session = FakeSession(
        {
            ("GET", content_url): FakeResponse(payload=episode_payload()),
            ("GET", season_url): FakeResponse(payload=season_page(["episode-3"], total_pages)),
        }
    )
    service = service_with("show/show-id", session)

    with pytest.raises(ValueError, match="page count"):
        service.get_titles()


@pytest.mark.parametrize(
    ("attributes", "message"),
    [
        (None, "video attributes"),
        # #476: attributes without a video type were skipped, so the season came back one episode short.
        ({"seasonNumber": 2, "episodeNumber": 4}, "episode-broken with no video type"),
        ({"videoType": "", "seasonNumber": 2, "episodeNumber": 4}, "episode-broken with no video type"),
    ],
    ids=["no-attributes", "no-video-type", "empty-video-type"],
)
def test_get_titles_raises_for_a_playable_episode_that_cannot_be_typed(
    attributes: dict[str, object] | None, message: str
) -> None:
    # Kody review on #217: an attribute-less video in a season-filtered
    # episode-collection fetch is an episode by provenance — extras carry
    # no seasonNumber and never appear there — so broken metadata must
    # abort the listing rather than silently shorten the season.
    content_url = "https://api.example.test/cms/routes/show/show-id?include=default"
    season_url = (
        "https://api.example.test/cms/collections/episodes-collection"
        "?include=default&pf[show.id]=show-id&pf[seasonNumber]=2"
    )
    season_two = {
        "data": {"meta": {"itemsTotalPages": 1}},
        "included": [
            {
                "id": "episode-broken",
                "type": "video",
                **({} if attributes is None else {"attributes": attributes}),
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": "edit-broken"}},
                },
            }
        ],
    }
    session = FakeSession(
        {
            ("GET", content_url): FakeResponse(payload=episode_payload()),
            ("GET", season_url): FakeResponse(payload=season_two),
        }
    )
    service = service_with("show/show-id", session)

    with pytest.raises(ValueError, match=message):
        service.get_titles()


def test_get_titles_skips_an_attributeless_playable_extra() -> None:
    # Kody review on #217: trailers and extras can carry their own
    # playable edits, so an attribute-less video in the default include
    # cannot be confirmed as an episode — aborting the listing over a
    # broken extra would kill an otherwise complete series.
    content_url = "https://api.example.test/cms/routes/show/show-id?include=default"
    season_url = (
        "https://api.example.test/cms/collections/episodes-collection"
        "?include=default&pf[show.id]=show-id&pf[seasonNumber]=2"
    )
    season_two = {
        "data": {"meta": {"itemsTotalPages": 1}},
        "included": [
            {
                "id": "episode-3",
                "type": "video",
                "attributes": {
                    "videoType": "EPISODE",
                    "name": "Third",
                    "seasonNumber": 2,
                    "episodeNumber": 1,
                    "airDate": "2026-11-03T00:01:00Z",
                },
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": "edit-3"}},
                },
            }
        ],
    }
    payload = episode_payload()
    payload["included"].append(
        {
            "id": "extra-broken",
            "type": "video",
            "relationships": {
                "show": {"data": {"id": "show-id"}},
                "edit": {"data": {"id": "edit-broken"}},
            },
        }
    )
    session = FakeSession(
        {
            ("GET", content_url): FakeResponse(payload=payload),
            ("GET", season_url): FakeResponse(payload=season_two),
        }
    )
    service = service_with("show/show-id", session)

    titles = service.get_titles()

    assert [title.id for title in titles] == ["episode-1", "episode-2", "episode-3"]


def test_get_titles_maps_a_playable_movie() -> None:
    content_url = "https://api.example.test/cms/routes/movie/movie-id?include=default"
    payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "generic-movie-blueprint-page", "title": "Example Movie"},
            },
            {
                "id": "feature-id",
                "type": "video",
                "attributes": {"videoType": "FEATURE", "airDate": "2025-05-04T00:01:00Z"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "feature-edit"}},
                },
            },
        ]
    }
    service = service_with("movie/movie-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].id == "movie-id"
    assert titles[0].name == "Example Movie"
    assert titles[0].year == 2025
    assert titles[0].data == {"edit_id": "feature-edit"}


def named_title_payload(
    content_name: str, video_type: str, *, alias_title: str | None, item_name: str | None
) -> dict[str, Any]:
    included: list[dict[str, Any]] = [
        {
            "id": "video-id",
            "type": "video",
            "attributes": {"videoType": video_type, "seasonNumber": 1, "episodeNumber": 1},
            "relationships": {"show": {"data": {"id": "title-id"}}, "edit": {"data": {"id": "edit-id"}}},
        },
        {"id": "title-id", "type": "show", "attributes": {} if item_name is None else {"name": item_name}},
    ]
    if alias_title is not None:
        alias = f"generic-{content_name}-blueprint-page"
        included.insert(0, {"type": "page", "attributes": {"alias": alias, "title": alias_title}})
    return {"included": included}


@pytest.mark.parametrize(
    ("content_name", "video_type", "name_attribute"),
    [("show", "EPISODE", "title"), ("movie", "FEATURE", "name")],
)
@pytest.mark.parametrize(
    ("alias_title", "expected"),
    [(None, "Item Name"), ("Alias Name", "Alias Name")],
)
def test_get_titles_names_the_title_from_the_alias_then_the_item(
    content_name: str, video_type: str, name_attribute: str, alias_title: str | None, expected: str
) -> None:
    content_url = f"https://api.example.test/cms/routes/{content_name}/title-id?include=default"
    payload = named_title_payload(content_name, video_type, alias_title=alias_title, item_name="Item Name")
    service = service_with(
        f"{content_name}/title-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)})
    )

    titles = service.get_titles()

    assert getattr(titles[0], name_attribute) == expected


def test_get_titles_rejects_a_title_with_no_alias_or_item_name() -> None:
    content_url = "https://api.example.test/cms/routes/show/title-id?include=default"
    payload = named_title_payload("show", "EPISODE", alias_title=None, item_name=None)
    service = service_with("show/title-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    with pytest.raises(ValueError, match="^HBO Max returned no title for title-id$"):
        service.get_titles()


def test_get_titles_keeps_the_item_name_when_a_repeated_item_has_none() -> None:
    content_url = "https://api.example.test/cms/routes/show/title-id?include=default"
    payload = named_title_payload("show", "EPISODE", alias_title=None, item_name="Item Name")
    payload["included"].append({"id": "title-id", "type": "show", "attributes": {}})
    service = service_with("show/title-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    assert service.get_titles()[0].title == "Item Name"


@pytest.mark.parametrize(
    "unrelated_relationships",
    [None, {"show": None}, {"show": {"data": None}}],
)
def test_get_titles_skips_videos_with_null_show_relationships(unrelated_relationships: object) -> None:
    content_url = "https://api.example.test/cms/routes/movie/movie-id?include=default"
    payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "generic-movie-blueprint-page", "title": "Example Movie"},
            },
            {"id": "stub-id", "type": "video", "relationships": unrelated_relationships},
            {
                "id": "feature-id",
                "type": "video",
                "attributes": {"videoType": "FEATURE"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "feature-edit"}},
                },
            },
        ]
    }
    service = service_with("movie/movie-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    titles = service.get_titles()

    assert [title.data for title in titles] == [{"edit_id": "feature-edit"}]


def test_edit_id_tolerates_null_relationships() -> None:
    assert HMAX._edit_id({"relationships": None}) is None


def test_get_titles_skips_a_trailer_with_a_null_edit_relation() -> None:
    # JSON:API sends an empty to-one relation as "edit": {"data": null}; a
    # trailer or bonus item like that must not kill the whole movie listing.
    content_url = "https://api.example.test/cms/routes/movie/movie-id?include=default"
    payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "generic-movie-blueprint-page", "title": "Example Movie"},
            },
            {
                "id": "trailer-id",
                "type": "video",
                "attributes": {"videoType": "TRAILER"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": None},
                },
            },
            {
                "id": "feature-id",
                "type": "video",
                "attributes": {"videoType": "FEATURE", "airDate": "2025-05-04T00:01:00Z"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "feature-edit"}},
                },
            },
        ]
    }
    service = service_with("movie/movie-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].data == {"edit_id": "feature-edit"}


def test_get_titles_selects_the_feature_over_a_playable_trailer() -> None:
    # Kody review on #217: once null-edit trailers are skipped, a trailer that
    # DOES have an edit relation would be picked as the playable movie. Only
    # feature-typed items may be selected.
    content_url = "https://api.example.test/cms/routes/movie/movie-id?include=default"
    payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "generic-movie-blueprint-page", "title": "Example Movie"},
            },
            {
                "id": "trailer-id",
                "type": "video",
                "attributes": {"videoType": "TRAILER"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "trailer-edit"}},
                },
            },
            {
                "id": "feature-id",
                "type": "video",
                "attributes": {"videoType": "FEATURE", "airDate": "2025-05-04T00:01:00Z"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "feature-edit"}},
                },
            },
        ]
    }
    service = service_with("movie/movie-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].data == {"edit_id": "feature-edit"}


def test_get_titles_skips_an_unplayable_video_without_attributes() -> None:
    # Kody review on #217: `_video_type` requires `attributes`, so an
    # unplayable item without them raised before `_edit_id` could skip it,
    # aborting the listing even when a playable feature followed. The edit
    # check must run first.
    content_url = "https://api.example.test/cms/routes/movie/movie-id?include=default"
    payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "generic-movie-blueprint-page", "title": "Example Movie"},
            },
            {
                "id": "broken-id",
                "type": "video",
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": None},
                },
            },
            {
                "id": "feature-id",
                "type": "video",
                "attributes": {"videoType": "FEATURE", "airDate": "2025-05-04T00:01:00Z"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "feature-edit"}},
                },
            },
        ]
    }
    service = service_with("movie/movie-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].data == {"edit_id": "feature-edit"}


def test_get_titles_skips_a_trailer_with_a_null_edit() -> None:
    # Kody review on #217: JSON:API can send the whole to-one relation as
    # "edit": null; _edit_id raised on it before the type check could skip
    # the trailer, aborting the listing even when a playable feature
    # followed.
    content_url = "https://api.example.test/cms/routes/movie/movie-id?include=default"
    payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "generic-movie-blueprint-page", "title": "Example Movie"},
            },
            {
                "id": "trailer-id",
                "type": "video",
                "attributes": {"videoType": "TRAILER"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": None,
                },
            },
            {
                "id": "feature-id",
                "type": "video",
                "attributes": {"videoType": "FEATURE", "airDate": "2025-05-04T00:01:00Z"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "feature-edit"}},
                },
            },
        ]
    }
    service = service_with("movie/movie-id", FakeSession({("GET", content_url): FakeResponse(payload=payload)}))

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].data == {"edit_id": "feature-edit"}


@pytest.mark.parametrize(
    ("edits", "expected"),
    [
        ([{}], "eligible"),
        ([{"editId": "edit-1"}], "eligible"),
        ([{"editId": "edit-1"}, {"editId": "edit-1"}], "needs_confirmation"),
        ([{"editId": "edit-2"}], "needs_confirmation"),
    ],
)
def test_get_tracks_uses_main_playback_and_keeps_license_with_track(edits, expected) -> None:
    playback_url = CONFIG["endpoints"]["playback"]
    playback = {
        "videos": [
            {
                "type": "main",
                **edit,
                "defaultAudioSelection": {"language": "en-AU"},
                "annotations": [
                    {"type": "skip", "secondaryType": "intro", "start": 10.0, "end": 20.0},
                    {"type": "end-credits", "start": 50.0, "end": 60.0},
                ],
            }
            for edit in edits
        ],
        "drm": {"schemes": {"widevine": {"licenseUrl": "https://default.any-apac.prd.api.discomax.com/widevine"}}},
        "manifest": {"url": "https://cdn.example.test/primary.mpd"},
        "fallback": {"manifest": {"url": "https://cdn.example.test/manifest.mpd"}},
    }
    session = FakeSession({("POST", playback_url): FakeResponse(payload=playback)})
    service = service_with("show/show-id", session)
    service._api_headers = {
        "Authorization": "Bearer private-session-value",
        "x-wbd-session-state": "current-state",
    }
    from service_helpers import episode_access

    title = service._episode(
        {
            "id": "episode-1",
            "attributes": {"seasonNumber": 1, "episodeNumber": 1},
            "relationships": {"edit": {"data": {"id": "edit-1"}}},
        },
        "Example",
    )
    assert episode_access(service, title) == "needs_confirmation"
    video = Video(url="https://cdn.example.test/video.mp4", language="en", id_="video-1")
    tracks = Tracks(video)
    manifest = SimpleNamespace(to_tracks=lambda **_: tracks)

    with patch("downstream.services.HMAX.DASH.from_url", return_value=manifest) as from_url:
        result = service.get_tracks(title)

    assert result is tracks
    assert title.language == Language.get("en-AU")
    assert episode_access(service, title) == expected
    assert title.data["annotations"] == playback["videos"][0]["annotations"]
    assert video.data["hmax_license_url"] == "https://default.any-apac.prd.api.discomax.com/widevine"
    from_url.assert_called_once_with(url="https://cdn.example.test/primary.mpd", session=session)
    request_body = session.calls[0][2]["json"]
    assert session.calls[0][2]["headers"] == service._api_headers
    assert request_body["editId"] == "edit-1"
    assert request_body["capabilities"]["contentProtection"] == {
        "contentDecryptionModules": [{"drmKeySystem": "widevine"}]
    }


def test_get_tracks_rejects_non_https_provider_urls() -> None:
    playback_url = CONFIG["endpoints"]["playback"]
    playback = {
        "videos": [{"type": "main", "defaultAudioSelection": {"language": "en"}}],
        "drm": {"schemes": {"widevine": {"licenseUrl": "https://default.any-apac.prd.api.discomax.com/widevine"}}},
        "manifest": {"url": "http://cdn.example.test/primary.mpd"},
        "fallback": {"manifest": {"url": "https://cdn.example.test/manifest.mpd"}},
    }
    service = service_with(
        "show/show-id",
        FakeSession({("POST", playback_url): FakeResponse(payload=playback)}),
    )

    with pytest.raises(ValueError, match="manifest URL must use HTTPS"):
        service.get_tracks(SimpleNamespace(data={"edit_id": "edit-1"}, language=Language.get("en")))


def test_manifest_transport_error_does_not_leak_the_signed_query(
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    playback_url = CONFIG["endpoints"]["playback"]
    playback = {
        "videos": [{"type": "main", "defaultAudioSelection": {"language": "en"}}],
        "drm": {"schemes": {"widevine": {"licenseUrl": "https://default.any-apac.prd.api.discomax.com/widevine"}}},
        "manifest": {"url": "https://cdn.example.test/primary.mpd?sig=fake-signature"},
    }
    session = FakeSession({("POST", playback_url): FakeResponse(payload=playback)})
    service = service_with("show/show-id", session)
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    title = SimpleNamespace(data={"edit_id": "edit-1"}, language=Language.get("en"))
    transport_error = RequestsConnectionError("GET https://cdn.example.test/primary.mpd?sig=fake-signature failed")

    with patch("downstream.services.HMAX.DASH.from_url", side_effect=transport_error):
        with pytest.raises(ProviderUnavailableError, match="HBO Max DASH manifest request") as raised:
            service.get_tracks(title)

    assert "fake-signature" not in str(raised.value)
    assert "cdn.example.test" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


@pytest.mark.parametrize("stage", ["from_url", "to_tracks"])
@pytest.mark.parametrize("parser_error", [ValueError, SyntaxError])
def test_manifest_parser_error_does_not_leak_the_signed_url(parser_error: type[Exception], stage: str) -> None:
    playback_url = CONFIG["endpoints"]["playback"]
    signed_url = "https://cdn.example.test/primary.mpd?sig=fake-signature"
    playback = {
        "videos": [{"type": "main", "defaultAudioSelection": {"language": "en"}}],
        "drm": {"schemes": {"widevine": {"licenseUrl": "https://default.any-apac.prd.api.discomax.com/widevine"}}},
        "manifest": {"url": signed_url},
    }
    service = service_with("show/show-id", FakeSession({("POST", playback_url): FakeResponse(payload=playback)}))
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    title = SimpleNamespace(data={"edit_id": "edit-1"}, language=Language.get("en"))

    with patch("downstream.services.HMAX.DASH.from_url") as from_url:
        failing = from_url if stage == "from_url" else from_url.return_value.to_tracks
        failing.side_effect = parser_error(f"cannot parse {signed_url}")
        with pytest.raises(
            ValueError, match=rf"^HBO Max returned an invalid DASH manifest \({parser_error.__name__}\)$"
        ) as raised:
            service.get_tracks(title)

    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    formatted = "".join(traceback.format_exception(raised.value))
    assert "fake-signature" not in formatted
    assert "cdn.example.test" not in formatted


def test_playready_playback_body_requests_sl3000() -> None:
    playback_url = CONFIG["endpoints"]["playback"]
    playback = {
        "videos": [{"type": "main", "defaultAudioSelection": {"language": "en"}}],
        "drm": {"schemes": {"playready": {"licenseUrl": "https://default.any-apac.prd.api.discomax.com/playready"}}},
        "manifest": {"url": "https://cdn.example.test/primary.mpd"},
    }
    session = FakeSession({("POST", playback_url): FakeResponse(payload=playback)})
    service = service_with("show/show-id", session)
    service.drm_system = "playready"
    service.playready_security_level = "sl3000"
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    title = SimpleNamespace(data={"edit_id": "edit-1"}, language=Language.get("en"))
    video = Video(url="https://cdn.example.test/video.mp4", language="en", id_="video-1")
    tracks = Tracks(video)
    manifest = SimpleNamespace(to_tracks=lambda **_: tracks)

    with patch("downstream.services.HMAX.DASH.from_url", return_value=manifest):
        service.get_tracks(title)

    request_body = session.calls[0][2]["json"]
    assert request_body["capabilities"]["contentProtection"] == {
        "contentDecryptionModules": [
            {
                "drmKeySystem": "playready",
                "maxSecurityLevel": "sl3000",
            }
        ]
    }


def test_playready_playback_body_uses_configured_security_level() -> None:
    playback_url = CONFIG["endpoints"]["playback"]
    playback = {
        "videos": [{"type": "main", "defaultAudioSelection": {"language": "en"}}],
        "drm": {"schemes": {"playready": {"licenseUrl": "https://default.any-apac.prd.api.discomax.com/playready"}}},
        "manifest": {"url": "https://cdn.example.test/primary.mpd"},
    }
    session = FakeSession({("POST", playback_url): FakeResponse(payload=playback)})
    service = service_with("show/show-id", session)
    service.drm_system = "playready"
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    title = SimpleNamespace(data={"edit_id": "edit-1"}, language=Language.get("en"))
    video = Video(url="https://cdn.example.test/video.mp4", language="en", id_="video-1")
    tracks = Tracks(video)
    manifest = SimpleNamespace(to_tracks=lambda **_: tracks)

    with patch("downstream.services.HMAX.DASH.from_url", return_value=manifest):
        service.get_tracks(title)

    request_body = session.calls[0][2]["json"]
    assert request_body["capabilities"]["contentProtection"] == {
        "contentDecryptionModules": [
            {
                "drmKeySystem": "playready",
                "maxSecurityLevel": "sl2000",
            }
        ]
    }


@pytest.mark.parametrize(
    ("security_level", "expected"),
    [
        (3000, "sl3000"),
        ("3000", "sl3000"),
        (2000, "sl2000"),
        (150, "sl150"),
        ("150", "sl150"),
        # Intermediate levels advertise the highest tier they support, never
        # one above the reported level.
        (1999, "sl150"),
        (151, "sl150"),
        # Only declared tiers map: anything else stays at the conservative
        # sl2000 rather than advertising a capability the CDM never declared.
        (3001, "sl2000"),
        (2500, "sl2000"),
        (149, "sl2000"),
        # The Widevine-style default of 3 means "undeclared" for a PlayReady
        # device (PlayReady tiers are 150/2000/3000); stay conservative.
        (3, "sl2000"),
        (None, "sl2000"),
        ("invalid", "sl2000"),
    ],
)
def test_playready_max_security_level_matches_cdm(security_level: object, expected: str) -> None:
    cdm = SimpleNamespace(security_level=security_level)

    assert playready_max_security_level(cdm) == expected


def test_playready_max_security_level_handles_missing_attribute() -> None:
    assert playready_max_security_level(SimpleNamespace()) == "sl2000"
    assert playready_max_security_level(None) == "sl2000"


def test_drm_hooks_forward_challenges_unchanged() -> None:
    widevine_url = "https://default.any-apac.prd.api.discomax.com/widevine"
    playready_url = "https://default.any-apac.prd.api.discomax.com/playready"
    session = FakeSession(
        {
            ("POST", widevine_url): FakeResponse(content=b"widevine-response"),
            ("POST", playready_url): FakeResponse(content=b"playready-response"),
        }
    )
    service = service_with("show/show-id", session)
    service._api_headers = {"Authorization": "Bearer private-session-value"}

    widevine = service.get_widevine_license(
        challenge=b"widevine-challenge",
        title=None,
        track=SimpleNamespace(data={"hmax_license_url": widevine_url}),
    )
    playready = service.get_playready_license(
        challenge=b"playready-challenge",
        title=None,
        track=SimpleNamespace(data={"hmax_license_url": playready_url}),
    )

    assert widevine == b"widevine-response"
    assert playready == b"playready-response"
    assert session.calls == [
        (
            "POST",
            widevine_url,
            {
                "data": b"widevine-challenge",
                "allow_redirects": False,
                "headers": {
                    "Authorization": "Bearer private-session-value",
                    "Content-Type": "application/octet-stream",
                },
            },
        ),
        (
            "POST",
            playready_url,
            {
                "data": b"playready-challenge",
                "allow_redirects": False,
                "headers": {
                    "Authorization": "Bearer private-session-value",
                    "Content-Type": "text/xml; charset=utf-8",
                },
            },
        ),
    ]


def test_all_drm_fetches_second_scheme_license_url_once_and_caches() -> None:
    playready_url = "https://default.any-apac.prd.api.discomax.com/playready"
    widevine_url = "https://default.any-apac.prd.api.discomax.com/widevine"
    playback_url = "https://api.example.test/playback"
    playback_calls: list[dict[str, object]] = []

    class RecordingSession:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            self.calls.append((method, url))
            if url == playback_url:
                body = kwargs["json"]
                assert isinstance(body, dict)
                playback_calls.append(body)
                return FakeResponse(payload={"drm": {"schemes": {"widevine": {"licenseUrl": widevine_url}}}})
            if url == playready_url:
                return FakeResponse(content=b"pr-license")
            if url == widevine_url:
                return FakeResponse(content=b"wv-license")
            raise AssertionError(f"Unexpected request: {method} {url}")

    session = RecordingSession()
    service = service_with("show/show-id", session)
    service.drm_system = "playready"
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    license_urls = {"playready": playready_url}
    title = SimpleNamespace(data={"edit_id": "edit-1", "hmax_license_urls": license_urls})
    video_track = SimpleNamespace(
        data={"hmax_license_url": playready_url, "hmax_license_urls": license_urls, "hmax_edit_id": "edit-1"}
    )
    audio_track = SimpleNamespace(
        data={"hmax_license_url": playready_url, "hmax_license_urls": license_urls, "hmax_edit_id": "edit-1"}
    )

    assert service.get_playready_license(challenge=b"pr", title=title, track=video_track) == b"pr-license"
    assert playback_calls == []

    # Widevine licence during --all-drm fetches the Widevine playback URL once, not the PlayReady URL.
    assert service.get_widevine_license(challenge=b"wv1", title=title, track=video_track) == b"wv-license"
    assert service.get_widevine_license(challenge=b"wv2", title=title, track=audio_track) == b"wv-license"
    assert len(playback_calls) == 1
    cdms = playback_calls[0]["capabilities"]["contentProtection"]["contentDecryptionModules"]
    assert cdms == [{"drmKeySystem": "widevine"}]
    assert session.calls == [
        ("POST", playready_url),
        ("POST", playback_url),
        ("POST", widevine_url),
        ("POST", widevine_url),
    ]


def test_all_drm_raises_when_secondary_scheme_is_missing() -> None:
    playback_url = "https://api.example.test/playback"
    session = FakeSession({("POST", playback_url): FakeResponse(payload={"drm": {"schemes": {}}})})
    service = service_with("show/show-id", session)
    service.drm_system = "playready"
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    track = SimpleNamespace(
        data={
            "hmax_license_url": "https://default.any-apac.prd.api.discomax.com/playready",
            "hmax_license_urls": {"playready": "https://default.any-apac.prd.api.discomax.com/playready"},
            "hmax_edit_id": "edit-1",
        }
    )

    with pytest.raises(ValueError, match="widevine DRM scheme"):
        service.get_widevine_license(challenge=b"wv", title=SimpleNamespace(data={}), track=track)


def test_all_drm_widevine_first_uses_selected_playready_cdm_security_level() -> None:
    import threading

    widevine_url = "https://default.any-apac.prd.api.discomax.com/widevine"
    playready_url = "https://default.any-apac.prd.api.discomax.com/playready-sl150"
    playback_url = "https://api.example.test/playback"
    playback_calls: list[dict[str, object]] = []
    entered = threading.Event()
    release = threading.Event()

    class BlockingSession:
        def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            if url == playback_url:
                body = kwargs["json"]
                assert isinstance(body, dict)
                playback_calls.append(body)
                entered.set()
                assert release.wait(timeout=5)
                return FakeResponse(payload={"drm": {"schemes": {"playready": {"licenseUrl": playready_url}}}})
            if url == playready_url:
                return FakeResponse(content=b"pr-sl150")
            raise AssertionError(f"Unexpected request: {method} {url}")

    sl150_cdm = SimpleNamespace(security_level=150)
    service = service_with("show/show-id", BlockingSession())
    service.drm_system = "widevine"
    service.playready_security_level = "sl2000"
    service._cdm_owner = SimpleNamespace(
        cdm=SimpleNamespace(security_level=3),
        cdm_for=lambda system, quality=None: sl150_cdm if system == "playready" else None,
    )
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    license_urls = {"widevine": widevine_url}
    title = SimpleNamespace(data={"edit_id": "edit-1", "hmax_license_urls": license_urls})
    track_a = SimpleNamespace(
        height=1080,
        data={"hmax_license_url": widevine_url, "hmax_license_urls": license_urls, "hmax_edit_id": "edit-1"},
    )
    track_b = SimpleNamespace(
        height=1080,
        data={"hmax_license_url": widevine_url, "hmax_license_urls": license_urls, "hmax_edit_id": "edit-1"},
    )

    results: list[bytes] = []
    t1 = threading.Thread(
        target=lambda: results.append(service.get_playready_license(challenge=b"p1", title=title, track=track_a))
    )
    t2 = threading.Thread(
        target=lambda: results.append(service.get_playready_license(challenge=b"p2", title=title, track=track_b))
    )
    t1.start()
    assert entered.wait(timeout=5)
    t2.start()
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert results == [b"pr-sl150", b"pr-sl150"]
    assert len(playback_calls) == 1
    cdms = playback_calls[0]["capabilities"]["contentProtection"]["contentDecryptionModules"]
    assert cdms == [{"drmKeySystem": "playready", "maxSecurityLevel": "sl150"}]


def test_get_chapters_maps_intro_and_credits_ranges() -> None:
    service = service_with("show/show-id", FakeSession({}))
    title = SimpleNamespace(
        data={
            "annotations": [
                {"type": "end-credits", "start": 50.0, "end": 60.0},
                {"type": "skip", "secondaryType": "intro", "start": 10.0, "end": 20.0},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert isinstance(chapters, Chapters)
    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", None),
        ("00:00:10.000", "Intro"),
        ("00:00:20.000", None),
        ("00:00:50.000", "Credits"),
        ("00:01:00.000", None),
    ]


def test_get_chapters_merges_markers_that_round_to_the_same_millisecond() -> None:
    service = service_with("show/show-id", FakeSession({}))
    title = SimpleNamespace(
        data={
            "annotations": [
                {"type": "skip", "secondaryType": "intro", "start": 10.0, "end": 20.0001},
                {"type": "end-credits", "start": 20.0004, "end": 60.0},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", None),
        ("00:00:10.000", "Intro"),
        ("00:00:20.000", "Credits"),
        ("00:01:00.000", None),
    ]


TLOU_ID = "93ba22b1-833e-47ba-ae94-8ee7b9eefa9a"
PM_ID = "0e03cb4b-546b-4c49-a46a-25458223c859"


def search_page_payload(collection_id: str = "results-collection") -> dict[str, Any]:
    return {
        "data": {"id": "route-id", "type": "route", "attributes": {"url": "/search"}},
        "included": [
            {
                "id": collection_id,
                "type": "collection",
                "attributes": {"alias": "search-page-rail-results", "name": "search-page-rail-results"},
            },
            {
                "id": "warm-start-rail",
                "type": "collection",
                "attributes": {"alias": "home-page-rail-comedy-oceania-apac"},
            },
        ],
    }


def search_show_entries(
    ci: str,
    show_id: str,
    name: str,
    route_url: str | None,
    *,
    show_type: str = "SERIES",
    seasons: int = 0,
    premiere: str | None = None,
    description: str | None = None,
    long_description: str | None = None,
) -> list[dict[str, Any]]:
    attributes: dict[str, Any] = {"name": name, "showType": show_type}
    if premiere is not None:
        attributes["premiereDate"] = premiere
    if description is not None:
        attributes["description"] = description
    if long_description is not None:
        attributes["longDescription"] = long_description
    routes = [{"id": f"{ci}-route", "type": "route"}] if route_url is not None else []
    entries: list[dict[str, Any]] = [
        {"id": ci, "type": "collectionItem", "relationships": {"show": {"data": {"id": show_id, "type": "show"}}}},
        {
            "id": show_id,
            "type": "show",
            "attributes": attributes,
            "relationships": {
                "routes": {"data": routes},
                "seasons": {"data": [{"id": f"{ci}-season-{n}", "type": "season"} for n in range(seasons)]},
            },
        },
    ]
    if route_url is not None:
        entries.append({"id": f"{ci}-route", "type": "route", "attributes": {"url": route_url}})
    return entries


def search_video_entries(ci: str, video_id: str, name: str) -> list[dict[str, Any]]:
    return [
        {"id": ci, "type": "collectionItem", "relationships": {"video": {"data": {"id": video_id, "type": "video"}}}},
        {"id": video_id, "type": "video", "attributes": {"name": name, "videoType": "EPISODE"}},
    ]


def search_results_payload(*entry_groups: list[dict[str, Any]]) -> dict[str, Any]:
    refs = []
    included = []
    for entries in entry_groups:
        refs.append({"id": entries[0]["id"], "type": "collectionItem"})
        included.extend(entries)
    return {
        "data": {
            "id": "results-collection",
            "type": "collection",
            "relationships": {"items": {"data": refs}},
            "meta": {"itemsCurrentPage": 1, "itemsPageSize": 25, "itemsTotalPages": 1, "itemsTotalResults": len(refs)},
        },
        "included": included,
    }


def search_service(session: FakeSession, title: str = "the last of us") -> HMAX:
    service = object.__new__(HMAX)
    service.content_type, service.content_id = "query", title
    service.title = title
    service.config = CONFIG
    service.session = session
    service.device_id = "device-id"
    service.drm_system = "widevine"
    service.playready_security_level = "sl2000"
    service._api_headers = {"Authorization": "Bearer session-token", "x-wbd-session-state": "state"}
    return service


def test_search_yields_constructor_compatible_results() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload()
            ),
            ("GET", "https://api.example.test/cms/collections/results-collection?include=default"): FakeResponse(
                payload=search_results_payload(
                    search_show_entries(
                        "c:0",
                        TLOU_ID,
                        "The Last of Us",
                        f"/show/{TLOU_ID}",
                        seasons=2,
                        premiere="2023-01-15T00:01:00Z",
                        description="Short blurb.",
                        long_description="Twenty years after a fungal outbreak.",
                    ),
                    search_show_entries(
                        "c:1",
                        PM_ID,
                        "Practical Magic",
                        f"/movie/{PM_ID}",
                        show_type="MOVIE",
                        premiere="1998-10-16T00:01:00Z",
                        description="Two sisters stir up trouble.",
                    ),
                    search_video_entries("c:2", "episode-id", "Pilot"),
                )
            ),
        }
    )
    service = search_service(session)

    results = list(service.search())

    assert [result.title for result in results] == ["The Last of Us", "Practical Magic"]
    series, movie = results
    assert series.id == f"https://www.hbomax.com/show/{TLOU_ID}"
    assert series.url == f"https://www.hbomax.com/show/{TLOU_ID}"
    assert series.description == "Twenty years after a fungal outbreak."
    assert series.label == "2 seasons"
    assert movie.id == f"https://www.hbomax.com/movie/{PM_ID}"
    assert movie.description == "Two sisters stir up trouble."
    assert movie.label == "1998"

    page_call = session.calls[0]
    assert page_call[1] == "https://api.example.test/cms/routes/search?include=default"
    assert page_call[2]["headers"] == {"Authorization": "Bearer session-token", "x-wbd-session-state": "state"}
    search_call = session.calls[1]
    assert search_call[1] == "https://api.example.test/cms/collections/results-collection?include=default"
    assert search_call[2]["params"] == {"pf[query]": "the last of us"}
    assert search_call[2]["headers"]["Authorization"] == "Bearer session-token"


def test_search_keeps_mini_series_results_as_shows() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload()
            ),
            ("GET", "https://api.example.test/cms/collections/results-collection?include=default"): FakeResponse(
                payload=search_results_payload(
                    search_show_entries("c:0", TLOU_ID, "Chernobyl", f"/mini-series/{TLOU_ID}", seasons=1)
                )
            ),
        }
    )

    results = list(search_service(session).search())

    assert [result.url for result in results] == [f"https://www.hbomax.com/mini-series/{TLOU_ID}"]
    assert HMAX.parse_title(results[0].url) == ("show", TLOU_ID)


def test_search_reads_a_recorded_reply_with_a_limited_series() -> None:
    # A real reply to a search for "chernobyl" (AU account, 2026-11-19), cut by hand to two results
    payload = json.loads((Path(__file__).parent / "fixtures" / "search_results_chernobyl.json").read_text())
    collection_id = payload["data"]["id"]
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload(collection_id)
            ),
            ("GET", f"https://api.example.test/cms/collections/{collection_id}?include=default"): FakeResponse(
                payload=payload
            ),
        }
    )

    results = list(search_service(session, "chernobyl").search())

    assert [(result.title, result.url, result.label) for result in results] == [
        ("Chernobyl", "https://www.hbomax.com/mini-series/396999a6-3fff-4af3-802b-10c46d10deff", "1 season"),
        ("The Pitt", "https://www.hbomax.com/show/e6e7bad9-d48d-4434-b334-7c651ffc4bdf", "2 seasons"),
    ]


def test_search_resolves_the_results_collection_from_the_page() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload(collection_id="resolved-collection-123")
            ),
            ("GET", "https://api.example.test/cms/collections/resolved-collection-123?include=default"): FakeResponse(
                payload=search_results_payload(
                    search_show_entries("c:0", TLOU_ID, "The Last of Us", f"/show/{TLOU_ID}", seasons=2)
                )
            ),
        }
    )
    service = search_service(session)

    assert [result.title for result in service.search()] == ["The Last of Us"]
    assert session.calls[1][1] == "https://api.example.test/cms/collections/resolved-collection-123?include=default"


def test_search_raises_when_the_page_has_no_results_collection() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload={"data": {"id": "route-id", "type": "route"}, "included": []}
            ),
        }
    )
    service = search_service(session)

    with pytest.raises(ValueError, match="results collection"):
        list(service.search())


def test_search_without_items_yields_nothing() -> None:
    # A no-hit query returns the collection with no relationships key at all (live shape).
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload()
            ),
            ("GET", "https://api.example.test/cms/collections/results-collection?include=default"): FakeResponse(
                payload={
                    "data": {
                        "id": "results-collection",
                        "type": "collection",
                        "meta": {
                            "itemsCurrentPage": 1,
                            "itemsPageSize": 25,
                            "itemsTotalPages": 0,
                            "itemsTotalResults": 0,
                        },
                    },
                    "included": [],
                }
            ),
        }
    )
    service = search_service(session)

    assert list(service.search()) == []


def test_search_skips_items_without_a_constructor_compatible_route() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload()
            ),
            ("GET", "https://api.example.test/cms/collections/results-collection?include=default"): FakeResponse(
                payload=search_results_payload(
                    search_show_entries("c:0", TLOU_ID, "No Route Show", None),
                    search_show_entries("c:1", PM_ID, "Unsupported Path", f"/watch/{PM_ID}"),
                    search_show_entries("c:2", PM_ID, "Mismatched ID", f"/movie/{TLOU_ID}"),
                    search_show_entries("c:3", PM_ID, "Not HTTPS", f"http://www.hbomax.com/movie/{PM_ID}"),
                    search_show_entries("c:4", TLOU_ID, "The Last of Us", f"/show/{TLOU_ID}", seasons=2),
                )
            ),
        }
    )
    service = search_service(session)

    assert [result.title for result in service.search()] == ["The Last of Us"]


def test_search_deduplicates_by_url() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload()
            ),
            ("GET", "https://api.example.test/cms/collections/results-collection?include=default"): FakeResponse(
                payload=search_results_payload(
                    search_show_entries("c:0", TLOU_ID, "The Last of Us", f"/show/{TLOU_ID}", seasons=2),
                    search_show_entries("c:1", TLOU_ID, "The Last of Us", f"/show/{TLOU_ID}", seasons=2),
                )
            ),
        }
    )
    service = search_service(session)

    assert [result.title for result in service.search()] == ["The Last of Us"]


def test_constructor_keeps_a_free_text_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = HMAX(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "the last of us")

    assert (service.content_type, service.content_id, service.title) == ("query", "the last of us", "the last of us")


def test_constructor_keeps_a_colon_title_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = HMAX(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "Making of: The Last of Us")

    assert (service.content_type, service.content_id) == ("query", "Making of: The Last of Us")


def test_constructor_keeps_an_http_prefixed_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = HMAX(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "HTTP: The Story of the Web")

    assert (service.content_type, service.content_id) == ("query", "HTTP: The Story of the Web")


def test_constructor_still_rejects_non_hbo_max_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    with pytest.raises(ValueError, match="Expected an HBO Max"):
        HMAX(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "https://www.example.com/show/some-id")


def test_get_titles_fails_closed_on_a_query() -> None:
    service = search_service(FakeSession({}))

    with pytest.raises(ValueError, match="search query"):
        service.get_titles()


def test_artwork_is_populated_across_search_series_and_movie() -> None:
    from downstream.downloader.core.wire import serialize_title

    entries = search_show_entries("c:0", TLOU_ID, "Chernobyl", f"/show/{TLOU_ID}", seasons=1)
    entries[1]["relationships"]["images"] = {
        "data": [{"id": "img-logo", "type": "image"}, {"id": "img-poster", "type": "image"}]
    }
    entries.extend(
        [
            {
                "id": "img-logo",
                "type": "image",
                "attributes": {"kind": "logo-left", "src": "https://images.cdn.prd.api.discomax.com/logo.png"},
            },
            {
                "id": "img-poster",
                "type": "image",
                "attributes": {
                    "kind": "poster-with-logo",
                    "src": "https://images.cdn.prd.api.discomax.com/poster.jpeg",
                },
            },
        ]
    )
    bad_entries = search_show_entries("c:1", PM_ID, "Broken", f"/movie/{PM_ID}", show_type="MOVIE")
    bad_entries[1]["relationships"]["images"] = {"data": [{"id": "img-bad", "type": "image"}]}
    bad_entries.append(
        {
            "id": "img-bad",
            "type": "image",
            "attributes": {"kind": "poster-with-logo", "src": "http://insecure.example/bad.jpg"},
        }
    )
    search_sess = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/search?include=default"): FakeResponse(
                payload=search_page_payload()
            ),
            ("GET", "https://api.example.test/cms/collections/results-collection?include=default"): FakeResponse(
                payload=search_results_payload(entries, bad_entries)
            ),
        }
    )
    search_results = list(search_service(search_sess).search())
    assert search_results[0].image == "https://images.cdn.prd.api.discomax.com/poster.jpeg"
    assert search_results[1].image is None

    show_payload = {
        "included": [
            {
                "type": "page",
                "attributes": {"alias": "variant-genre-generic-show-blueprint-page", "title": "Chernobyl"},
            },
            {
                "id": "show-id",
                "type": "show",
                "attributes": {"name": "Chernobyl"},
                "relationships": {"images": {"data": [{"id": "img-show", "type": "image"}]}},
            },
            {
                "id": "ep-1",
                "type": "video",
                "attributes": {"videoType": "EPISODE", "name": "1:23:45", "seasonNumber": 1, "episodeNumber": 1},
                "relationships": {
                    "show": {"data": {"id": "show-id"}},
                    "edit": {"data": {"id": "edit-1"}},
                    "images": {"data": [{"id": "img-ep", "type": "image"}]},
                },
            },
            {
                "id": "img-show",
                "type": "image",
                "attributes": {
                    "kind": "poster-with-logo",
                    "src": "https://images.cdn.prd.api.discomax.com/show-poster.jpeg",
                },
            },
            {
                "id": "img-ep",
                "type": "image",
                "attributes": {"kind": "default", "src": "https://images.cdn.prd.api.discomax.com/ep-still.jpeg"},
            },
        ]
    }
    show_svc = service_with(
        "show/show-id",
        FakeSession(
            {
                ("GET", "https://api.example.test/cms/routes/show/show-id?include=default"): FakeResponse(
                    payload=show_payload
                )
            }
        ),
    )
    serialized_ep = serialize_title(show_svc.get_titles()[0], show_svc)
    assert serialized_ep["cover_url"] == "https://images.cdn.prd.api.discomax.com/ep-still.jpeg"
    assert serialized_ep["series_cover_url"] == "https://images.cdn.prd.api.discomax.com/show-poster.jpeg"

    movie_payload = {
        "included": [
            {"type": "page", "attributes": {"alias": "variant-movie-blueprint-page", "title": "Batman"}},
            {
                "id": "movie-id",
                "type": "show",
                "relationships": {"images": {"data": [{"id": "img-movie-poster", "type": "image"}]}},
            },
            {
                "id": "video-1",
                "type": "video",
                "attributes": {"videoType": "STANDALONE", "airDate": "2022-03-04T00:00:00Z"},
                "relationships": {
                    "show": {"data": {"id": "movie-id"}},
                    "edit": {"data": {"id": "edit-m"}},
                    "images": {"data": [{"id": [], "type": "image"}, {"id": "img-movie-still", "type": "image"}]},
                },
            },
            {
                "id": "img-movie-poster",
                "type": "image",
                "attributes": {
                    "kind": "poster-with-logo",
                    "src": "https://images.cdn.prd.api.discomax.com/movie-poster.jpeg",
                },
            },
            {
                "id": "img-movie-still",
                "type": "image",
                "attributes": {"kind": "default", "src": "https://images.cdn.prd.api.discomax.com/movie-still.jpeg"},
            },
        ]
    }
    movie_svc = service_with(
        "movie/movie-id",
        FakeSession(
            {
                ("GET", "https://api.example.test/cms/routes/movie/movie-id?include=default"): FakeResponse(
                    payload=movie_payload
                )
            }
        ),
    )
    serialized_movie = serialize_title(movie_svc.get_titles()[0], movie_svc)
    assert serialized_movie["cover_url"] == "https://images.cdn.prd.api.discomax.com/movie-poster.jpeg"


def test_get_titles_resolves_images_within_each_season_response() -> None:
    # Live season replies restart their image IDs, so i:0 and i:1 name different images in each reply.
    def image(image_id: str, name: str) -> dict[str, Any]:
        return {
            "id": image_id,
            "type": "image",
            "attributes": {"kind": "default", "src": f"https://images.example.test/{name}.jpeg"},
        }

    def episode(episode_id: str, season: int, number: int, image_id: str) -> dict[str, Any]:
        return {
            "id": episode_id,
            "type": "video",
            "attributes": {"videoType": "EPISODE", "seasonNumber": season, "episodeNumber": number},
            "relationships": {
                "show": {"data": {"id": "show-id"}},
                "edit": {"data": {"id": f"edit-{episode_id}"}},
                "images": {"data": [{"id": image_id, "type": "image"}]},
            },
        }

    series = episode_payload()
    series["included"] = [item for item in series["included"] if item.get("type") != "video"] + [
        {
            "id": "show-id",
            "type": "show",
            "relationships": {"images": {"data": [{"id": "i:1", "type": "image"}]}},
        },
        episode("episode-1", 1, 1, "i:0"),
        image("i:0", "season-1-episode-1"),
        image("i:1", "series-poster"),
    ]
    season_two = {
        "data": {"meta": {"itemsTotalPages": 1}},
        "included": [
            episode("episode-3", 2, 1, "i:0"),
            episode("episode-4", 2, 2, "i:1"),
            image("i:0", "season-2-episode-1"),
            image("i:1", "season-2-episode-2"),
        ],
    }
    session = FakeSession(
        {
            ("GET", "https://api.example.test/cms/routes/show/show-id?include=default"): FakeResponse(payload=series),
            (
                "GET",
                "https://api.example.test/cms/collections/episodes-collection"
                "?include=default&pf[show.id]=show-id&pf[seasonNumber]=2",
            ): FakeResponse(payload=season_two),
        }
    )

    titles = service_with("show/show-id", session).get_titles()

    assert {title.id: title.data["cover_url"] for title in titles} == {
        "episode-1": "https://images.example.test/season-1-episode-1.jpeg",
        "episode-3": "https://images.example.test/season-2-episode-1.jpeg",
        "episode-4": "https://images.example.test/season-2-episode-2.jpeg",
    }
    assert {title.data["series_cover_url"] for title in titles} == {"https://images.example.test/series-poster.jpeg"}


@pytest.mark.parametrize(
    ("attributes", "configured", "expected"),
    [
        pytest.param({}, {}, "en-AU,en", id="pre-49-runtime-keeps-configured-header"),
        pytest.param({"default_language": "de"}, {}, "de", id="service-attribute"),
        pytest.param({}, {"default_language": "en-GB"}, "en-GB", id="service-config"),
    ],
)
def test_preferred_language_header_follows_the_service_default_language(
    attributes: dict[str, str], configured: dict[str, str], expected: str
) -> None:
    service = service_with("show/show-id", FakeSession({}))
    service.config = {
        **CONFIG,
        **configured,
        "headers": {**CONFIG["headers"], "x-wbd-preferred-language": "en-AU,en"},
    }
    for name, value in attributes.items():
        setattr(service, name, value)

    headers = service._authentication_headers("token", "device-id")

    assert headers["x-wbd-preferred-language"] == expected
    assert service.config["headers"]["x-wbd-preferred-language"] == "en-AU,en"


SIGNED_URL = "https://default.any-apac.prd.api.discomax.com/play-ready?auth=synthetic-licence-token"
CONTENT_URL = "https://api.example.test/cms/routes/show/show-id?include=default"
SEASON_URL = "https://api.example.test/cms/collections/episodes-collection?include=default&pf[show.id]=show-id&pf[seasonNumber]=2"
SEARCH_PAGE_URL = CONFIG["endpoints"]["search_page"]
CHECKED_REQUESTS: dict[str, tuple[dict[tuple[str, str], FakeResponse], tuple[str, str], Callable[[HMAX], object]]] = {
    "bootstrap": (
        {},
        ("POST", CONFIG["endpoints"]["bootstrap"]),
        lambda service: service._install_authentication("session-value", "device-id"),
    ),
    "search page": ({}, ("GET", SEARCH_PAGE_URL), lambda service: list(service.search())),
    "search": (
        {("GET", SEARCH_PAGE_URL): FakeResponse(payload=search_page_payload())},
        ("GET", "https://api.example.test/cms/collections/results-collection?include=default"),
        lambda service: list(service.search()),
    ),
    "content": ({}, ("GET", CONTENT_URL), lambda service: service.get_titles()),
    "season": (
        {("GET", CONTENT_URL): FakeResponse(payload=episode_payload())},
        ("GET", SEASON_URL),
        lambda service: service.get_titles(),
    ),
    "season page": (
        {
            ("GET", CONTENT_URL): FakeResponse(payload=episode_payload()),
            ("GET", SEASON_URL): FakeResponse(payload=season_page(["episode-3"], 2)),
        },
        ("GET", f"{SEASON_URL}&page[items.number]=2"),
        lambda service: service.get_titles(),
    ),
    "playback": (
        {},
        ("POST", CONFIG["endpoints"]["playback"]),
        lambda service: service.get_tracks(SimpleNamespace(data={"edit_id": "edit-1"}, language=Language.get("en"))),
    ),
    "licence": (
        {},
        ("POST", SIGNED_URL),
        lambda service: service.get_playready_license(
            challenge=b"challenge", title=None, track=SimpleNamespace(data={"hmax_license_url": SIGNED_URL})
        ),
    ),
}


def signed_error_response(status_code: int) -> requests.Response:
    # A real Response: raise_for_status() names its full URL, as the fork's rnet response does.
    response = requests.Response()
    response.status_code = status_code
    response.reason = HTTPStatus(status_code).phrase
    response.url = SIGNED_URL
    response._content = b""
    return response


@pytest.mark.parametrize("status_code", [400, 403, 429, 503])
@pytest.mark.parametrize("site", CHECKED_REQUESTS)
def test_status_errors_keep_the_status_but_not_the_signed_url(
    site: str,
    status_code: int,
    assert_retryable_outage: Callable[[BaseException], None],
    assert_not_login_failure: Callable[[BaseException], None],
) -> None:
    ready, failing, call_site = CHECKED_REQUESTS[site]
    service = service_with("show/show-id", FakeSession({**ready, failing: signed_error_response(status_code)}))
    service.title = "query"

    expected = requests.HTTPError if status_code == 400 else (requests.HTTPError, ProviderRequestError)
    with pytest.raises(expected) as raised:
        call_site(service)

    message = str(raised.value)
    assert "auth=" not in message
    assert "synthetic-licence-token" not in message
    assert f"HTTP {status_code}" in message
    assert raised.value.__context__ is None
    if status_code == 403:
        assert categorize_exception(raised.value).error_code == APIErrorCode.AUTH_FAILED
    if status_code == 400:
        assert_not_login_failure(raised.value)
    if status_code == 429 or status_code >= 500:
        assert_retryable_outage(raised.value)


@pytest.mark.parametrize("status_code", [401, 403])
def test_sign_in_refusals_without_a_reason_phrase_stay_sign_in_failures(status_code: int) -> None:
    # HTTP/2 responses carry no reason phrase; the core reads the phrase to spot a sign-in failure.
    ready, failing, call_site = CHECKED_REQUESTS["licence"]
    response = signed_error_response(status_code)
    response.reason = ""
    service = service_with("show/show-id", FakeSession({**ready, failing: response}))

    with pytest.raises(requests.HTTPError) as raised:
        call_site(service)

    # The signed URL's own "auth=" would also read as a sign-in failure, so rule out a leak first.
    assert "auth=" not in str(raised.value)
    assert "synthetic-licence-token" not in str(raised.value)
    assert categorize_exception(raised.value).error_code == APIErrorCode.AUTH_FAILED


@pytest.mark.parametrize(
    ("transport_error", "expected", "kind"),
    [
        (requests.ConnectionError, ProviderUnavailableError, "ConnectionError"),
        (requests.Timeout, ProviderUnavailableError, "Timeout"),
        (requests.exceptions.ProxyError, ProviderTransportError, "ProxyError"),
        (requests.exceptions.SSLError, ProviderTransportError, "SSLError"),
    ],
)
@pytest.mark.parametrize("hook", ["get_widevine_license", "get_playready_license"])
def test_licence_transport_errors_keep_their_kind_but_not_the_signed_url(
    hook: str,
    transport_error: type[requests.RequestException],
    expected: type[ProviderRequestError],
    kind: str,
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    service = service_with("show/show-id", FakeSession({}))
    failure = transport_error(f"Max retries exceeded with url: {SIGNED_URL}")

    with patch.object(service.session, "post", side_effect=failure):
        with pytest.raises(expected, match=kind) as raised:
            getattr(service, hook)(
                challenge=b"challenge", title=None, track=SimpleNamespace(data={"hmax_license_url": SIGNED_URL})
            )

    for text in (str(raised.value), str(raised.value.__cause__), str(raised.value.__context__)):
        assert "default.any-apac.prd.api.discomax.com" not in text
        assert "auth=" not in text
        assert "synthetic-licence-token" not in text
    if expected is ProviderUnavailableError:
        assert_retryable_outage(raised.value)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example/widevine",
        "https://discomax.com.evil.example/widevine",
        "http://default.any-apac.prd.api.discomax.com/widevine",
    ],
)
def test_license_rejects_untrusted_license_url_domain(bad_url: str) -> None:
    session = FakeSession({})
    service = service_with("show/show-id", session)
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    track = SimpleNamespace(data={"hmax_license_url": bad_url})

    with pytest.raises(ValueError, match="licence URL"):
        service.get_widevine_license(challenge=b"challenge", title=None, track=track)

    assert session.calls == []


def test_license_disables_redirects_and_rejects_redirect_response() -> None:
    license_url = "https://default.any-apac.prd.api.discomax.com/drm/widevine"
    recorded: list[dict[str, object]] = []

    class RedirectSession:
        def post(self, url: str, **kwargs: object) -> FakeResponse:
            recorded.append({"url": url, **kwargs})
            response = FakeResponse(headers={"Location": "https://evil.example/steal"})
            response.status_code = 302
            return response

    service = service_with("show/show-id", RedirectSession())
    service._api_headers = {"Authorization": "Bearer private-session-value"}
    track = SimpleNamespace(data={"hmax_license_url": license_url})

    with pytest.raises(ValueError, match="redirect|302"):
        service.get_widevine_license(challenge=b"challenge", title=None, track=track)

    assert len(recorded) == 1
    assert recorded[0].get("allow_redirects") is False


def test_authenticate_cookies_filters_st_and_session_by_domain_and_expiry() -> None:
    from requests.cookies import RequestsCookieJar, create_cookie

    bootstrap_url = "https://api.example.test/bootstrap"
    session = FakeSession({("POST", bootstrap_url): FakeResponse(headers={"x-wbd-session-state": "state"})})
    service = service_with("show/show-id", session)
    service.device_id = "default-device"

    foreign_and_expired = RequestsCookieJar()
    foreign_and_expired.set_cookie(create_cookie("st", "evil-token", domain=".evil.example"))
    foreign_and_expired.set_cookie(create_cookie("st", "expired-token", domain=".hbomax.com", expires=1))
    foreign_and_expired.set_cookie(create_cookie("session", '{"uuid":"evil-device"}', domain=".evil.example"))
    assert service._authenticate_cookies(foreign_and_expired) is False
    assert session.calls == []

    valid = RequestsCookieJar()
    valid.set_cookie(create_cookie("st", "evil-token", domain=".evil.example"))
    valid.set_cookie(create_cookie("st", "good-token", domain=".hbomax.com", expires=4_102_444_800))
    valid.set_cookie(create_cookie("session", '{"uuid":"evil-device"}', domain=".evil.example"))
    valid.set_cookie(create_cookie("session", '{"uuid":"expired-device"}', domain=".hbomax.com", expires=1))
    valid.set_cookie(create_cookie("session", '{"uuid":"good-device"}', domain=".hbomax.com", expires=4_102_444_800))
    assert service._authenticate_cookies(valid) is True
    assert service.device_id == "good-device"
    assert service._api_headers["Authorization"] == "Bearer good-token"


def test_authenticated_request_serializes_concurrent_recovery() -> None:
    import threading
    import time

    content_url = "https://default.prd.api.hbomax.com/content"
    both_rejected = threading.Barrier(2)
    recovery_started = threading.Event()
    recovery_calls = 0

    class ConcurrentSession:
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            headers = kwargs.get("headers")
            assert isinstance(headers, dict)
            if headers.get("Authorization") == "Bearer expired-token":
                both_rejected.wait(timeout=5)
                response = FakeResponse()
                response.status_code = 401
                return response
            return FakeResponse(content=b"ok")

    service = service_with("show/show-id", ConcurrentSession())
    service._paired = True
    service._paired_token = "expired-token"
    service._paired_expires_at = int(time.time()) + 3600
    service._api_headers = {"Authorization": "Bearer expired-token"}

    def fake_ensure_fresh(*, force: bool = False, rejected_token: str | None = None) -> bool:
        nonlocal recovery_calls
        if not force:
            return False
        recovery_calls += 1
        recovery_started.set()
        time.sleep(0.05)
        service._paired_token = "fresh-token"
        service._api_headers = {"Authorization": "Bearer fresh-token"}
        return True

    service._ensure_fresh_paired_session = fake_ensure_fresh  # type: ignore[method-assign]

    statuses: list[int] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            statuses.append(service._authenticated_request("GET", content_url).status_code)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert errors == []
    assert statuses == [200, 200]
    assert recovery_calls == 1


def test_authenticated_request_uses_send_time_paired_mode_for_rejection() -> None:
    content_url = "https://default.prd.api.hbomax.com/content"
    recovery_calls = 0

    class ModeFlipSession:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, url: str, **kwargs: object) -> FakeResponse:
            del url, kwargs
            self.calls += 1
            if self.calls == 1:
                response = FakeResponse()
                response.status_code = 401
                return response
            return FakeResponse(content=b"ok")

    session = ModeFlipSession()
    service = service_with("show/show-id", session)
    service._paired = False
    service._api_headers = {"Authorization": "Bearer initial"}

    real_lock = service._get_auth_lock()
    exits = 0

    class FlipAfterFirstLock:
        def __enter__(self) -> object:
            return real_lock.__enter__()

        def __exit__(self, *args: object) -> bool | None:
            nonlocal exits
            exits += 1
            result = real_lock.__exit__(*args)  # type: ignore[arg-type]
            if exits == 1:
                service._paired = True
                service._paired_token = "stale-paired"
            return result

    service._auth_lock = FlipAfterFirstLock()  # type: ignore[assignment]

    def fake_ensure_fresh(*, force: bool = False, rejected_token: str | None = None) -> bool:
        nonlocal recovery_calls
        if not force:
            return False
        recovery_calls += 1
        service._paired_token = "fresh-paired"
        return True

    service._ensure_fresh_paired_session = fake_ensure_fresh  # type: ignore[method-assign]

    response = service._authenticated_request("GET", content_url)

    assert response.status_code == 200
    assert recovery_calls == 1


def test_get_chapters_ignores_bool_non_finite_and_negative_annotations() -> None:
    service = service_with("movie/movie-id", FakeSession({}))
    title = SimpleNamespace(
        data={
            "annotations": [
                {"secondaryType": "intro", "start": False, "end": True},
                {"secondaryType": "intro", "start": float("nan"), "end": 30.0},
                {"secondaryType": "intro", "start": 10.0, "end": float("inf")},
                {"type": "end-credits", "start": -5.0, "end": 10.0},
                {"type": "end-credits", "start": 1e30, "end": 1e31},
                {"secondaryType": "intro", "start": 15.0, "end": 45.0},
            ]
        }
    )

    chapters = list(service.get_chapters(title))

    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", None),
        ("00:00:15.000", "Intro"),
        ("00:00:45.000", None),
    ]
