from __future__ import annotations

import base64
import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
import session_files
import yaml
from unshackle.core.api.errors import APIErrorCode, categorize_exception
from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from langcodes import Language
from requests.cookies import RequestsCookieJar

from DSNP import DSNP
from provider_http import ProviderUnavailableError
from session_files import SessionFileBusyError, UnsafeSessionFileError
from unshackle.core.credential import Credential
from unshackle.core.service import Service
from unshackle.core.services import load_service
from unshackle.core.titles import Movie, Movies, Series
from unshackle.core.tracks import Audio, Tracks, Video


CONFIG = {
    "endpoints": {
        "home": "https://www.disneyplus.com",
        "bamsdk_config": "https://client-sdk-configs.bamgrid.com/bam-sdk/v7.0/disney-svod-3d9324fc/android/v19.0.0/google/tv/prod.json",
        "register": "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql",
        "graphql": "https://disney.api.edge.bamgrid.com/v1/public/graphql",
        "page": "https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{id}",
        "search": "https://disney.api.edge.bamgrid.com/explore/v1.10/search",
        "legacy_search": "https://legacy.example.bamgrid.com/search/query/{query}",
        "season": "https://disney.api.edge.bamgrid.com/explore/v1.10/season/{id}",
        "player_experience": "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/{id}",
        "playback": "https://disney.playback.edge.bamgrid.com/v7/playback/{scenario}",
        "license": "https://disney.playback.edge.bamgrid.com/widevine/v1/obtain-license",
        "license_playready": "https://disney.playback.edge.bamgrid.com/playready/v1/obtain-license.asmx",
    },
    "bamsdk": {
        "platform": "android/google/tv",
        "version": "32.6",
        "application_version": "1.1.2",
    },
}


def test_device_identity_matches_the_android_tv_bamsdk_configuration() -> None:
    device = DSNP._device_input()
    assert device == {
        "applicationRuntime": "google",
        "attributes": {
            "brand": "NVIDIA",
            "manufacturer": "NVIDIA",
            "model": "SHIELD Android TV",
            "operatingSystem": "Android",
            "operatingSystemVersion": "11",
            "osDeviceIds": [],
        },
        "deviceFamily": "android",
        "deviceLanguage": "en-AU",
        "deviceProfile": "tv",
        "devicePlatformId": "android-tv",
    }
    config = yaml.safe_load((Path(__file__).parents[1] / "config.yaml").read_text(encoding="utf8"))
    assert config["bamsdk"]["platform"] == "android/google/tv"
    assert "/android/" in config["endpoints"]["bamsdk_config"]
    assert "/google/tv/" in config["endpoints"]["bamsdk_config"]
    assert device["applicationRuntime"] == "google"
    assert device["deviceFamily"] == "android"
    assert device["deviceProfile"] == "tv"


class FakeResponse:
    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        text: str = "",
        content: bytes = b"",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "",
    ) -> None:
        self.payload = payload
        self.text = text
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}
        self.ok = status_code < 400
        self.url = url

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(response=SimpleNamespace(status_code=self.status_code))

    def json(self) -> dict[str, Any]:
        if self.payload is None:
            raise AssertionError("No JSON payload configured")
        return self.payload


class FakeSession:
    def __init__(self, responses: dict[tuple[str, str], FakeResponse | list[FakeResponse]]) -> None:
        self.responses = responses
        self.cookies = RequestsCookieJar()
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def _response(self, method: str, url: str) -> FakeResponse:
        response = self.responses[(method, url)]
        if isinstance(response, list):
            if not response:
                raise AssertionError(f"No response left for {method} {url}")
            return response.pop(0)
        return response

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self._response("GET", url)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self._response("POST", url)


def service_with(session: FakeSession, title_id: str = "422f6dcc-226f-44e7-98d4-22de69b31cf3") -> DSNP:
    service = object.__new__(DSNP)
    service.config = CONFIG
    service.session = session
    service.title_id = title_id
    service._playback = {}
    service._authorization = "Bearer test-session"
    service._device_authorization = "Bearer test-device"
    service._cdm = None
    return service


def playback_action(resource_id: str, availability_id: str) -> dict[str, str]:
    return {
        "type": "playback",
        "resourceId": resource_id,
        "availId": availability_id,
    }


def player_experience(language: str) -> FakeResponse:
    return FakeResponse(
        payload={
            "data": {
                "playerExperience": {
                    "audioSelection": {"default": language},
                }
            }
        }
    )


def test_unshackle_discovers_dsnp_service() -> None:
    service_class = load_service(Path("DSNP/__init__.py"))

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "DSNP"
    assert DSNP.cli.name == "DSNP"
    assert service_class.AUTH_METHODS == ("pairing", "credentials")


def test_parse_title_accepts_id_and_disney_url() -> None:
    title_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"

    assert DSNP.parse_title(title_id) == title_id
    assert DSNP.parse_title(f"entity-{title_id}") == title_id
    assert DSNP.parse_title(f"https://www.disneyplus.com/en-au/browse/entity-{title_id}") == title_id


@pytest.mark.parametrize(
    "url",
    [
        "https://www.disneyplus.com/en-au/series/9-1-1-nashville",
        "https://www.disneyplus.com/series/9-1-1-nashville/",
        "https://disneyplus.com/en-gb/series/the-mandalorian/3jLIGMDYINqD",
        "https://www.disneyplus.com/zh-tw/movies/soul/77zlWrb9vRYp",
        "https://www.disneyplus.com/es-419/series/the-mandalorian/3jLIGMDYINqD",
        "https://www.disneyplus.com/en-au/movies/soul",
    ],
)
def test_parse_title_keeps_slug_urls_for_resolution(url: str) -> None:
    assert DSNP.parse_title(url) == url


@pytest.mark.parametrize(
    "value",
    [
        "http://www.disneyplus.com/en-au/series/9-1-1-nashville",
        "https://www.example.com/en-au/series/9-1-1-nashville",
        "https://disneyplus.com.example.com/en-au/series/9-1-1-nashville",
        "https://www.disneyplus.com@example.com/en-au/series/9-1-1-nashville",
        "https://www.disneyplus.com/en-au/home",
        "https://www.disneyplus.com/en-au/series",
        "https://www.disneyplus.com/en-au/series/a/b/c",
        "9-1-1-nashville",
    ],
)
def test_parse_title_rejects_other_values(value: str) -> None:
    with pytest.raises(ValueError, match="Expected a Disney"):
        DSNP.parse_title(value)


def movie_page() -> FakeResponse:
    return FakeResponse(
        payload={
            "data": {
                "page": {
                    "containers": [
                        {
                            "type": "details",
                            "visuals": {"title": "Soul"},
                            "actions": [playback_action("movie-resource", "movie-avail")],
                        }
                    ]
                }
            }
        }
    )


def series_page(title: str = "Shared Title") -> FakeResponse:
    return FakeResponse(
        payload={
            "data": {
                "page": {
                    "containers": [
                        {"type": "details", "visuals": {"title": title}},
                        {"type": "episodes", "seasons": []},
                    ]
                }
            }
        }
    )


def search_result(title: str, entity_id: str) -> dict[str, Any]:
    return {
        "visuals": {"title": title},
        "actions": [{"type": "browse", "pageId": f"entity-{entity_id}"}],
    }


def search_response(*items: dict[str, Any]) -> FakeResponse:
    return FakeResponse(payload={"data": {"page": {"containers": [{"type": "set", "items": list(items)}]}}})


def test_get_titles_follows_the_public_redirect_for_a_legacy_slug_url() -> None:
    entity_id = "5f055dc5-cc07-43f2-839e-bf073b16a823"
    url = "https://www.disneyplus.com/en-au/movies/soul/77zlWrb9vRYp"
    session = FakeSession(
        {
            ("GET", url): FakeResponse(url=f"https://www.disneyplus.com/en-au/browse/entity-{entity_id}"),
            ("GET", f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{entity_id}"): movie_page(),
            ("GET", "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/movie-avail"): (
                player_experience("en")
            ),
        }
    )
    service = service_with(session, url)

    titles = service.get_titles()

    assert titles[0].id == entity_id
    assert service.title_id == entity_id
    assert "Authorization" not in session.calls[0][2].get("headers", {})


@pytest.mark.parametrize(
    "final_url",
    [
        "https://www.example.com/browse/entity-5f055dc5-cc07-43f2-839e-bf073b16a823",
        "http://www.disneyplus.com/browse/entity-5f055dc5-cc07-43f2-839e-bf073b16a823",
        "https://www.disneyplus.com/en-au/home",
    ],
)
def test_legacy_slug_url_rejects_a_redirect_without_a_disney_entity(final_url: str) -> None:
    url = "https://www.disneyplus.com/en-au/movies/soul/77zlWrb9vRYp"
    service = service_with(FakeSession({("GET", url): FakeResponse(url=final_url)}), url)

    with pytest.raises(ValueError, match="did not resolve"):
        service.get_titles()


def test_legacy_slug_url_surfaces_a_missing_page_after_retrying() -> None:
    url = "https://www.disneyplus.com/series/the-mandalorian/notarealid12"
    session = FakeSession({("GET", url): FakeResponse(status_code=404, url=url)})

    with pytest.raises(requests.HTTPError):
        service_with(session, url).get_titles()
    assert len(session.calls) == 3


def test_legacy_slug_url_retries_an_intermittent_not_found() -> None:
    entity_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"
    url = "https://www.disneyplus.com/en-au/series/the-mandalorian/3jLIGMDYINqD"
    session = FakeSession(
        {
            ("GET", url): [
                FakeResponse(status_code=404, url=url),
                FakeResponse(url=f"https://www.disneyplus.com/en-au/browse/entity-{entity_id}"),
            ]
        }
    )

    assert service_with(session, url)._resolve_title_url(url) == entity_id
    assert len(session.calls) == 2


def legacy_series(title: str, encoded_id: str) -> dict[str, Any]:
    return {
        "hit": {
            "type": "DmcSeries",
            "encodedSeriesId": encoded_id,
            "text": {"title": {"full": {"series": {"default": {"content": title}}}}},
        }
    }


def legacy_movie(title: str, encoded_id: str, program_type: str = "movie") -> dict[str, Any]:
    return {
        "hit": {
            "type": "DmcVideo",
            "programType": program_type,
            "family": {"encodedFamilyId": encoded_id},
            "text": {"title": {"full": {"program": {"default": {"content": title}}}}},
        }
    }


def legacy_response(*hits: dict[str, Any]) -> FakeResponse:
    return FakeResponse(payload={"data": {"search": {"hits": list(hits)}}})


EXPLORE_SEARCH_URL = "https://disney.api.edge.bamgrid.com/explore/v1.10/search"


def test_bare_series_slug_resolves_through_the_exact_legacy_title_and_redirect() -> None:
    entity_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"
    url = "https://www.disneyplus.com/en-au/series/the-mandalorian/?ref=link"
    page = "https://www.disneyplus.com/en-au/series/the-mandalorian/3jLIGMDYINqD"
    legacy_url = "https://legacy.example.bamgrid.com/search/query/the%20mandalorian"
    session = FakeSession(
        {
            ("GET", legacy_url): legacy_response(
                legacy_series("Disney Gallery / Star Wars: The Mandalorian", "2JXj6pZBPAyE"),
                legacy_movie("The Mandalorian", "movieSameName"),
                legacy_series("The Mandalorian", "3jLIGMDYINqD"),
            ),
            ("GET", page): FakeResponse(url=f"https://www.disneyplus.com/en-au/browse/entity-{entity_id}"),
        }
    )

    assert service_with(session, url)._resolve_title_url(url) == entity_id
    assert session.calls[0][2]["headers"] == {"Authorization": "Bearer test-device"}
    assert [call[1] for call in session.calls] == [legacy_url, page]


def test_bare_slug_uses_signed_in_search_without_a_device_token() -> None:
    entity_id = "0123456789abcdef0123456789abcdef"
    url = "https://www.disneyplus.com/en-au/series/the-mandalorian"
    service = service_with(FakeSession({}), url)
    service._device_authorization = ""

    with (
        patch.object(
            service,
            "_legacy_search",
            side_effect=lambda *_args: pytest.fail("legacy search needs a device token"),
        ) as legacy,
        patch.object(service, "_explore_search", return_value={entity_id}),
    ):
        assert service._resolve_title_url(url) == entity_id

    legacy.assert_not_called()


def test_signed_in_search_keeps_only_the_requested_title_kind() -> None:
    movie_id = "e6d2f6f5-1111-4111-8111-111111111111"
    series_id = "cabb865a-8f10-4e11-8c35-d07d2aae6082"
    url = "https://www.disneyplus.com/en-au/series/shared-title"
    session = FakeSession(
        {
            ("GET", EXPLORE_SEARCH_URL): search_response(
                search_result("Shared Title", movie_id),
                search_result("Shared Title", series_id),
            ),
            ("GET", f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{movie_id}"): movie_page(),
            ("GET", f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{series_id}"): series_page(),
        }
    )
    service = service_with(session, url)
    service._device_authorization = ""

    assert service._resolve_title_url(url) == series_id


def test_bare_movie_slug_takes_the_movie_family_id_and_skips_short_forms() -> None:
    entity_id = "5f055dc5-cc07-43f2-839e-bf073b16a823"
    url = "https://www.disneyplus.com/movies/soul"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/soul"): legacy_response(
                legacy_series("Soul", "seriesSameName"),
                legacy_movie("Soul", "shortSameName", "short-form"),
                legacy_movie("Soul", "77zlWrb9vRYp"),
            ),
            ("GET", "https://www.disneyplus.com/movies/soul/77zlWrb9vRYp"): FakeResponse(
                url=f"https://www.disneyplus.com/browse/entity-{entity_id}"
            ),
        }
    )

    assert service_with(session, url)._resolve_title_url(url) == entity_id


def test_title_absent_from_legacy_search_falls_back_to_explore_exact_title() -> None:
    entity_id = "cabb865a-8f10-4e11-8c35-d07d2aae6082"
    url = "https://www.disneyplus.com/en-au/series/9-1-1-nashville"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/9%201%201%20nashville"): legacy_response(
                legacy_series("Dance Moms", "HOXlKMzPShW7"),
            ),
            ("GET", EXPLORE_SEARCH_URL): search_response(
                search_result("9-1-1", "e6d2f6f5-1111-4111-8111-111111111111"),
                search_result("9-1-1: Lone Star", "1a5a4925-15ae-41f5-b4d5-c1318df30732"),
                {"type": "promo"},
                {"visuals": {"title": "9-1-1: Nashville"}, "actions": []},
                search_result("9-1-1: Nashville", entity_id),
            ),
            ("GET", f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{entity_id}"): [
                series_page("9-1-1: Nashville"),
                series_page("9-1-1: Nashville"),
            ],
        }
    )
    service = service_with(session, url)

    service.get_titles()

    assert service.title_id == entity_id
    _, called_url, kwargs = session.calls[1]
    assert called_url == EXPLORE_SEARCH_URL
    assert kwargs["params"] == {"query": "9 1 1 nashville", "queryType": "ge"}
    assert kwargs["headers"]["Authorization"] == "Bearer test-session"


def live_search_result(title: str, entity_id: str) -> dict[str, Any]:
    # Mirrors the signed-in Explore capture of 2026-11-10 (#140): items are type "view" with a
    # bare-uuid id/refreshId, and every action carries both pageId and deeplinkId alongside
    # pageStyle, params, visuals, and infoBlock payloads.
    return {
        "type": "view",
        "id": entity_id,
        "infoBlock": "EiR1cm46ZXZlbnQ=",
        "personalization": {"hidden": False},
        "refreshId": entity_id,
        "visuals": {"title": title},
        "actions": [
            {
                "pageId": f"entity-{entity_id}",
                "deeplinkId": f"entity-{entity_id}",
                "pageStyle": {"name": "details_standard", "fallback": "details_standard"},
                "params": {},
                "visuals": {"displayText": "DETAILS", "title": title},
                "infoBlock": "EiR1cm46ZXZlbnQ=",
            }
        ],
    }


def test_bare_series_slug_resolves_through_the_signed_in_explore_shape() -> None:
    # The Artful Dodger capture: one "set" container of fifty results where the exact title
    # sits among near-matches. The exact match is placed last so an early-exit parser fails,
    # and the season special must not count as a second match.
    entity_id = "f3c3093b-8674-43dd-a0a8-a154ac024985"
    url = "https://www.disneyplus.com/en-au/series/the-artful-dodger"
    page_url = f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{entity_id}"
    season_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/season/season-1"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/the%20artful%20dodger"): legacy_response(),
            ("GET", EXPLORE_SEARCH_URL): search_response(
                live_search_result(
                    "The Artful Dodger Season 2: A Special Look", "bafd4fef-87ff-4b78-99b1-45be51b4cff1"
                ),
                {"type": "promo"},
                live_search_result("Oliver & Company", "10b2725c-2f6c-4646-929c-400a26c5e6fa"),
                live_search_result("The Aristocats", "ddf5fd68-acd7-47ae-8632-22aa3b6a4ba8"),
                live_search_result("The Artful Dodger", entity_id),
            ),
            ("GET", page_url): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {"type": "details", "visuals": {"title": "The Artful Dodger"}},
                                {"type": "episodes", "seasons": [{"id": "season-1"}]},
                            ]
                        }
                    }
                }
            ),
            ("GET", season_url): FakeResponse(
                payload={
                    "data": {
                        "season": {
                            "items": [
                                {
                                    "id": "episode-1",
                                    "visuals": {
                                        "seasonNumber": 1,
                                        "episodeNumber": 1,
                                        "episodeTitle": "The Nobody",
                                    },
                                    "actions": [playback_action("resource-1", "avail-1")],
                                }
                            ],
                            "pagination": {
                                "hasMore": False,
                                "hasPrev": False,
                                "currentOffset": 0,
                                "totalCount": 1,
                            },
                        }
                    }
                }
            ),
            ("GET", "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/avail-1"): (
                player_experience("en")
            ),
        }
    )
    service = service_with(session, url)

    titles = service.get_titles()

    assert service.title_id == entity_id
    assert isinstance(titles, Series)
    assert [(episode.season, episode.number, episode.name) for episode in titles] == [(1, 1, "The Nobody")]
    _, called_url, kwargs = session.calls[1]
    assert called_url == EXPLORE_SEARCH_URL
    assert kwargs["params"] == {"query": "the artful dodger", "queryType": "ge"}
    assert kwargs["headers"]["Authorization"] == "Bearer test-session"


def test_search_yields_the_live_explore_results() -> None:
    # Unshacklarr's "Find it on Disney+" button: a free-text query against the same signed-in
    # Explore endpoint the slug resolver uses (#140 shape), one SearchResult per titled entity.
    entity_id = "f3c3093b-8674-43dd-a0a8-a154ac024985"
    special = live_search_result("The Artful Dodger Season 2: A Special Look", "bafd4fef-87ff-4b78-99b1-45be51b4cff1")
    dodger = live_search_result("The Artful Dodger", entity_id)
    dodger["visuals"]["description"] = {
        "brief": "A reformed thief.",
        "medium": "A reformed thief tries to survive.",
        "full": "A reformed thief tries to survive while keeping his past at bay.",
    }
    dodger["visuals"]["metastringParts"] = {"releaseYearRange": {"startYear": "2023"}}
    session = FakeSession({("GET", EXPLORE_SEARCH_URL): search_response(special, dodger)})
    service = service_with(session, "the artful dodger")

    results = list(service.search())

    assert [(result.id, result.title) for result in results] == [
        ("bafd4fef-87ff-4b78-99b1-45be51b4cff1", "The Artful Dodger Season 2: A Special Look"),
        (entity_id, "The Artful Dodger"),
    ]
    assert results[1].description == "A reformed thief tries to survive while keeping his past at bay."
    assert results[1].label == "2023"
    assert results[1].url == f"https://www.disneyplus.com/browse/entity-{entity_id}"
    _, called_url, kwargs = session.calls[0]
    assert called_url == EXPLORE_SEARCH_URL
    assert kwargs["params"] == {"query": "the artful dodger", "queryType": "ge"}
    assert kwargs["headers"]["Authorization"] == "Bearer test-session"


def test_search_skips_results_without_a_title_or_entity() -> None:
    session = FakeSession(
        {
            ("GET", EXPLORE_SEARCH_URL): search_response(
                {"type": "view", "actions": []},  # no visuals title
                {  # no entity id in the actions
                    "type": "view",
                    "visuals": {"title": "Ghost"},
                    "actions": [{"pageId": "browse"}],
                },
                live_search_result("The Aristocats", "ddf5fd68-acd7-47ae-8632-22aa3b6a4ba8"),
            )
        }
    )
    service = service_with(session, "aristocats")

    assert [result.title for result in service.search()] == ["The Aristocats"]


def test_search_deduplicates_entities_across_containers() -> None:
    entity_id = "10b2725c-2f6c-4646-929c-400a26c5e6fa"
    payload = {
        "data": {
            "page": {
                "containers": [
                    {"type": "set", "items": [live_search_result("Oliver & Company", entity_id)]},
                    {"type": "set", "items": [live_search_result("Oliver & Company", entity_id)]},
                ]
            }
        }
    }
    session = FakeSession({("GET", EXPLORE_SEARCH_URL): FakeResponse(payload=payload)})
    service = service_with(session, "oliver")

    assert [result.id for result in service.search()] == [entity_id]


def test_constructor_keeps_a_free_text_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = DSNP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "the artful dodger")

    assert service.title_id == "the artful dodger"


def test_constructor_still_rejects_non_disney_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    with pytest.raises(ValueError, match="Expected a Disney"):
        DSNP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "https://www.example.com/en-au/series/9-1-1-nashville")


def test_constructor_keeps_a_colon_title_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review follow-up: urlsplit reads "Alien: Romulus" as scheme "alien", so a scheme-shaped
    # free-text query must not count as a URL — Disney+ titles are full of colons.
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = DSNP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "Alien: Romulus")

    assert service.title_id == "Alien: Romulus"


def test_constructor_keeps_an_http_prefixed_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    # urlsplit reads the "HTTP:" prefix as a scheme; only a real http(s):// URL should reject.
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = DSNP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "HTTP: The Story of the Web")

    assert service.title_id == "HTTP: The Story of the Web"


@pytest.mark.parametrize("title", ["http:/series/the-artful-dodger", "alien:/movies/alien-romulus"])
def test_get_titles_fails_closed_on_hostless_title_paths(title: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Review follow-up: free text kept for search can carry a Disney+ title path without a host;
    # get_titles must reject it rather than resolve the path through title search.
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = DSNP(SimpleNamespace(obj=SimpleNamespace(cdm=None)), title)
    service.config = CONFIG
    service.session = FakeSession({})

    with pytest.raises(ValueError, match="did not resolve"):
        service.get_titles()
    assert service.session.calls == []


def test_search_skips_items_with_multiple_entities() -> None:
    # Review follow-up: when one item's actions name different entities, no entity id is a safe
    # pick for the displayed title — fail closed and drop the item instead of linking the wrong one.
    confused = live_search_result("Confused", "ddf5fd68-acd7-47ae-8632-22aa3b6a4ba8")
    confused["actions"].append(
        {
            "pageId": "entity-10b2725c-2f6c-4646-929c-400a26c5e6fa",
            "deeplinkId": "entity-10b2725c-2f6c-4646-929c-400a26c5e6fa",
        }
    )
    session = FakeSession(
        {
            ("GET", EXPLORE_SEARCH_URL): search_response(
                confused,
                live_search_result("The Aristocats", "ddf5fd68-acd7-47ae-8632-22aa3b6a4ba8"),
            )
        }
    )
    service = service_with(session, "aristocats")

    assert [result.title for result in service.search()] == ["The Aristocats"]


def test_bare_slug_matches_titles_with_punctuation_and_a_trailing_slash() -> None:
    entity_id = "cabb865a-8f10-4e11-8c35-d07d2aae6082"
    url = "https://www.disneyplus.com/series/Marvels-Agent-Carter/"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/Marvels%20Agent%20Carter"): legacy_response(),
            ("GET", EXPLORE_SEARCH_URL): search_response(search_result("Marvel\u2019s Agent Carter", entity_id)),
            ("GET", f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{entity_id}"): series_page(
                "Marvel\u2019s Agent Carter"
            ),
        }
    )

    assert service_with(session, url)._resolve_title_url(url) == entity_id


def test_uppercase_scheme_url_is_still_resolved_before_the_page_request() -> None:
    entity_id = "5f055dc5-cc07-43f2-839e-bf073b16a823"
    url = "HTTPS://www.disneyplus.com/movies/soul/77zlWrb9vRYp"
    session = FakeSession(
        {
            ("GET", url): FakeResponse(url=f"https://www.disneyplus.com/browse/entity-{entity_id}"),
            ("GET", f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{entity_id}"): movie_page(),
            ("GET", "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/movie-avail"): (
                player_experience("en")
            ),
        }
    )
    service = service_with(session, DSNP.parse_title(url))

    service.get_titles()

    assert service.title_id == entity_id


@pytest.mark.parametrize(
    "explore",
    [
        search_response(),
        search_response(search_result("9-1-1", "e6d2f6f5-1111-4111-8111-111111111111")),
        search_response(
            search_result("9-1-1: Nashville", "cabb865a-8f10-4e11-8c35-d07d2aae6082"),
            search_result("9-1-1 Nashville", "1a5a4925-15ae-41f5-b4d5-c1318df30732"),
        ),
        FakeResponse(status_code=400),
    ],
)
def test_bare_slug_fails_closed_without_one_exact_explore_title(explore: FakeResponse) -> None:
    url = "https://www.disneyplus.com/en-au/series/9-1-1-nashville"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/9%201%201%20nashville"): legacy_response(),
            ("GET", EXPLORE_SEARCH_URL): explore,
            (
                "GET",
                "https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-cabb865a-8f10-4e11-8c35-d07d2aae6082",
            ): series_page("9-1-1: Nashville"),
            (
                "GET",
                "https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-1a5a4925-15ae-41f5-b4d5-c1318df30732",
            ): series_page("9-1-1 Nashville"),
        }
    )

    with pytest.raises(ValueError, match="entity browse URL"):
        service_with(session, url).get_titles()


def test_ambiguous_legacy_titles_fail_closed_without_searching_explore() -> None:
    url = "https://www.disneyplus.com/series/doctor-who"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/doctor%20who"): legacy_response(
                legacy_series("Doctor Who", "firstEncodedId"),
                legacy_series("Doctor Who", "otherEncodedId"),
            ),
        }
    )

    with pytest.raises(ValueError, match="entity browse URL"):
        service_with(session, url).get_titles()
    assert len(session.calls) == 1


def test_slug_with_no_latin_letters_never_matches_an_untitled_or_foreign_result() -> None:
    url = "https://www.disneyplus.com/ja-jp/series/\u9b3c\u6ec5"
    session = FakeSession(
        {
            ("GET", "https://legacy.example.bamgrid.com/search/query/%E9%AC%BC%E6%BB%85"): legacy_response(
                legacy_series("\u546a\u8853\u5efb\u6226", "otherEncodedId"),
            ),
            ("GET", EXPLORE_SEARCH_URL): search_response(
                search_result("\u546a\u8853\u5efb\u6226", "e6d2f6f5-1111-4111-8111-111111111111"),
                {"visuals": {}, "actions": [{"pageId": "entity-1a5a4925-15ae-41f5-b4d5-c1318df30732"}]},
            ),
        }
    )

    with pytest.raises(ValueError, match="entity browse URL"):
        service_with(session, url).get_titles()


def test_authenticate_registers_logs_in_and_selects_default_profile(
    authentication_observations: list[object],
) -> None:
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["password"], "nextOperation": "password"}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-session"}}},
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {"sdk": {"token": {"accessToken": "profile-session"}}},
                    }
                ),
            ],
        }
    )
    service = service_with(session)
    service.observe_authentication = authentication_observations.append

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert service._authorization == "Bearer profile-session"
    assert service._device_authorization == "Bearer device-session"
    assert "Authorization" not in session.headers
    assert session.headers["x-bamsdk-client-id"] == "disney-web"
    assert [call[0:2] for call in session.calls] == [
        ("GET", home),
        ("POST", register),
        ("POST", graphql),
        ("POST", graphql),
        ("POST", graphql),
    ]
    assert session.calls[2][2]["json"]["operationName"] == "Check"
    assert session.calls[3][2]["json"]["operationName"] == "login"
    assert session.calls[4][2]["json"]["operationName"] == "switchProfile"
    assert [item.state.value for item in authentication_observations] == ["ready", "authenticated"]


def test_authenticate_uses_emailed_otp_when_disney_requires_it() -> None:
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-client-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-access"}}}},
                headers={"x-bamtech-region": "us-east-1"},
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["otp"], "nextOperation": "otp"}}}),
                FakeResponse(payload={"data": {"requestOtp": {"accepted": True}}}),
                FakeResponse(payload={"data": {"authenticateWithOtp": {"actionGrant": "action-grant"}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "loginWithActionGrant": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-access"}}},
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {"sdk": {"token": {"accessToken": "profile-access"}}},
                    }
                ),
            ],
        }
    )
    service = service_with(session)

    with patch.object(service, "request_input", return_value="123456") as request_input:
        service.authenticate(credential=Credential("person@example.com", "saved-value"))

    request_input.assert_called_once_with("Enter the six-digit Disney+ code emailed to person@example.com")
    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert operations == [
        "registerDevice",
        "Check",
        "requestOtp",
        "authenticateWithOtp",
        "loginWithActionGrant",
        "switchProfile",
    ]
    assert "saved-value" not in repr(session.calls[2:])
    assert service._authorization == "Bearer profile-access"


def test_authenticate_with_credentials_bypasses_a_differently_labelled_session(tmp_path: Path) -> None:
    # A session known to belong to another account must not win over the
    # explicitly configured credential fallback.
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(
        json.dumps({"refresh_token": "stored-refresh", "method": "pairing", "account": "other@example.test"}),
        encoding="utf-8",
    )
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["password"], "nextOperation": "password"}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-session"}}},
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {"sdk": {"token": {"accessToken": "profile-session"}}},
                    }
                ),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert service._authorization == "Bearer profile-session"
    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert "refreshToken" not in operations
    assert operations == ["registerDevice", "Check", "login", "switchProfile"]
    # The login response carried no persistable refresh token, so the previous
    # account's stored session must not survive for a later restore.
    assert not session_file.exists()


def test_authenticate_restores_a_stored_session(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "stored-refresh"}), encoding="utf-8")
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                FakeResponse(
                    payload={
                        "data": {"refreshToken": {"activeSession": {"sessionId": "session-1"}}},
                        "extensions": {
                            "sdk": {"token": {"accessToken": "restored-session", "refreshToken": "rotated-refresh"}}
                        },
                    }
                ),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate()

    assert service._authorization == "Bearer restored-session"
    assert [call[0:2] for call in session.calls] == [("GET", home), ("POST", register)]
    assert session.calls[1][2]["json"]["operationName"] == "refreshToken"
    assert session.calls[1][2]["json"]["variables"] == {"input": {"refreshToken": "stored-refresh"}}
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "rotated-refresh",
        "method": "pairing",
    }
    assert stat.S_IMODE(session_file.stat().st_mode) == 0o600


def expiring_session(access: str, refresh: str, expires_in: int = 14400) -> FakeResponse:
    return FakeResponse(
        payload={
            "data": {"refreshToken": {"activeSession": {"sessionId": "session-1"}}},
            "extensions": {
                "sdk": {
                    "token": {
                        "accessToken": access,
                        "accessTokenType": "Account",
                        "expiresIn": expires_in,
                        "refreshToken": refresh,
                        "tokenType": "Bearer",
                    }
                }
            },
        }
    )


def test_auth_headers_renew_the_account_token_near_its_expiry(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "stored-refresh"}), encoding="utf-8")
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                expiring_session("first-access", "first-refresh"),
                expiring_session("second-access", "second-refresh"),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    with patch("DSNP.time.time", return_value=1000.0):
        service.authenticate()
    with patch("DSNP.time.time", return_value=1000.0 + 14400 - 301):
        assert service._auth_headers()["Authorization"] == "Bearer first-access"
    assert len(session.calls) == 2

    with patch("DSNP.time.time", return_value=1000.0 + 14400 - 299):
        assert service._auth_headers()["Authorization"] == "Bearer second-access"
        assert service._auth_headers()["Authorization"] == "Bearer second-access"

    assert len(session.calls) == 3
    renewal = session.calls[2][2]["json"]
    assert renewal["operationName"] == "refreshToken"
    assert renewal["variables"] == {"input": {"refreshToken": "first-refresh"}}
    assert json.loads(session_file.read_text(encoding="utf-8"))["refresh_token"] == "second-refresh"


def test_auth_headers_keep_another_runs_session_file_after_renewing(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "stored-refresh"}), encoding="utf-8")
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                expiring_session("first-access", "first-refresh"),
                expiring_session("second-access", "second-refresh"),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}
    with patch("DSNP.time.time", return_value=1000.0):
        service.authenticate()
    other_run = {"refresh_token": "other-refresh", "method": "credentials", "account": "other@example.test"}
    session_file.write_text(json.dumps(other_run), encoding="utf-8")

    with patch("DSNP.time.time", return_value=1000.0 + 14400 - 299):
        assert service._auth_headers()["Authorization"] == "Bearer second-access"

    assert json.loads(session_file.read_text(encoding="utf-8")) == other_run


def test_auth_headers_save_a_later_renewal_after_a_failed_renewal_save(tmp_path: Path) -> None:
    """A failed renewal save must not make the next renewal treat the file as another run's."""
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "stored-refresh"}), encoding="utf-8")
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                expiring_session("first-access", "first-refresh"),
                expiring_session("second-access", "second-refresh"),
                expiring_session("third-access", "third-refresh"),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}
    with patch("DSNP.time.time", return_value=1000.0):
        service.authenticate()

    with (
        patch("DSNP.time.time", return_value=1000.0 + 14400 - 299),
        patch.object(service._sessions, "write", return_value=False),
    ):
        assert service._auth_headers()["Authorization"] == "Bearer second-access"
    assert json.loads(session_file.read_text(encoding="utf-8"))["refresh_token"] == "first-refresh"

    with patch("DSNP.time.time", return_value=1000.0 + 2 * 14400 - 299):
        assert service._auth_headers()["Authorization"] == "Bearer third-access"
    assert json.loads(session_file.read_text(encoding="utf-8"))["refresh_token"] == "third-refresh"


def test_auth_headers_keep_renewing_when_the_session_file_is_busy(tmp_path: Path) -> None:
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession({("POST", register): [expiring_session("second-access", "second-refresh")]})
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(tmp_path / "dsnp-session.json")}
    service._client_key = "public-test-value"
    service._session_refresh_token = "first-refresh"
    service._token_expires_at = 1000.0

    with (
        patch("DSNP.time.time", return_value=1000.0),
        patch.object(DSNP, "_store_session", side_effect=SessionFileBusyError("busy")),
    ):
        assert service._auth_headers()["Authorization"] == "Bearer second-access"


class UnreadableResponse(FakeResponse):
    def json(self) -> dict[str, Any]:
        raise requests.JSONDecodeError("Expecting value", "<html>", 0)


@pytest.mark.parametrize("reply", [FakeResponse(status_code=401), UnreadableResponse()], ids=["rejected", "unreadable"])
def test_auth_headers_report_a_failed_token_renewal(reply: FakeResponse) -> None:
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    service = service_with(FakeSession({("POST", register): [reply]}))
    service._client_key = "public-test-value"
    service._session_refresh_token = "first-refresh"
    service._token_expires_at = 1000.0

    with patch("DSNP.time.time", return_value=1000.0):
        with pytest.raises(ValueError, match="could not renew the access token") as raised:
            service._auth_headers()

    assert categorize_exception(raised.value).error_code == APIErrorCode.AUTH_FAILED


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("Max retries exceeded with url: /graph/v1/device/graphql"),
        requests.exceptions.RetryError("too many 503 error responses"),
        requests.HTTPError(response=SimpleNamespace(status_code=408)),
        requests.HTTPError(response=SimpleNamespace(status_code=425)),
        requests.HTTPError(response=SimpleNamespace(status_code=520)),
    ],
    ids=["connection", "retries-exhausted", "request-timeout", "too-early", "server-error"],
)
def test_a_renewal_outage_is_retryable_not_a_sign_in_failure(
    error: requests.RequestException, assert_retryable_outage: Callable[..., None]
) -> None:
    service = service_with(FakeSession({}))
    service._client_key = "public-test-value"
    service._session_refresh_token = "first-refresh"
    service._token_expires_at = 1000.0

    with (
        patch("DSNP.time.time", return_value=1000.0),
        patch.object(service.session, "post", side_effect=error),
        pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as raised,
    ):
        service._auth_headers()

    assert "graphql" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_a_failed_session_store_warns_once_and_the_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the renewed token is already in memory; a disk error must not kill the run.
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "stored-refresh"}), encoding="utf-8")
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                FakeResponse(
                    payload={
                        "data": {"refreshToken": {"activeSession": {"sessionId": "session-1"}}},
                        "extensions": {
                            "sdk": {"token": {"accessToken": "restored-session", "refreshToken": "rotated-refresh"}}
                        },
                    }
                ),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(session_files.tempfile, "mkstemp", failing_mkstemp)

    with caplog.at_level(logging.WARNING, logger="DSNP"):
        service.authenticate()

    assert service._authorization == "Bearer restored-session"
    warnings = [record.getMessage() for record in caplog.records if record.name == "DSNP"]
    assert warnings == [
        "DSNP session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    # The on-disk state keeps the old token; the next run stores again.
    assert json.loads(session_file.read_text(encoding="utf-8")) == {"refresh_token": "stored-refresh"}


def credential_login_with_a_failing_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, *, eviction_blocked: bool = False
) -> Path:
    # A saved session for another account, then a fresh credential login whose store fails.
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stored-refresh", "account": "other@example.test"},
    )
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}
            ),
            ("POST", graphql): credential_login_chain(),
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}
    if failure == "before_replace":

        def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(session_files.tempfile, "mkstemp", failing_mkstemp)
    else:
        real_fsync = os.fsync
        calls = 0

        def fsync_failing_on_the_directory(descriptor: int) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("directory sync failed")
            real_fsync(descriptor)

        monkeypatch.setattr(session_files.os, "fsync", fsync_failing_on_the_directory)

    if eviction_blocked:

        def failing_unlink(self: Path, missing_ok: bool = False) -> None:
            raise PermissionError(f"[Errno 13] Permission denied: '{self}'")

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        with pytest.raises(ValueError, match="could not remove the previous account's session") as raised:
            service.authenticate(credential=Credential("viewer@example.test", "test-value"))
        assert str(tmp_path) not in str(raised.value)
        return session_file

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert service._authorization == "Bearer profile-session"
    return session_file


def test_a_credential_login_whose_store_fails_does_not_leave_another_accounts_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #369: a later unattended run without credentials must not restore the previous account.
    session_file = credential_login_with_a_failing_store(tmp_path, monkeypatch, "before_replace")

    assert not session_file.exists()


def test_a_credential_login_fails_when_the_previous_accounts_session_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #369: a read-only session directory must not leave the old account restorable after a switch.
    session_file = credential_login_with_a_failing_store(tmp_path, monkeypatch, "before_replace", eviction_blocked=True)

    assert json.loads(session_file.read_text(encoding="utf-8"))["account"] == "other@example.test"


def test_a_credential_login_whose_store_fails_after_the_replace_keeps_the_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_file = credential_login_with_a_failing_store(tmp_path, monkeypatch, "after_replace")

    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "fresh-refresh",
        "method": "credentials",
        "account": "viewer@example.test",
    }


def test_restore_rejects_a_session_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "stored-refresh"}), encoding="utf-8")
    session_file.chmod(0o600)
    service = service_with(FakeSession({}))
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr("session_files.os.geteuid", lambda: session_file.stat().st_uid + 1)

    with patch.object(service, "_graphql", side_effect=lambda *_args, **_kwargs: pytest.fail("refresh attempted")):
        with pytest.raises(UnsafeSessionFileError):
            service._restore_session("client-key")


def test_restore_rejects_a_group_readable_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text('{"refresh_token": "stored-refresh"}', encoding="utf-8")
    session_file.chmod(0o644)
    service = service_with(FakeSession({}))
    service.config = {**CONFIG, "session_file": str(session_file)}

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        service._restore_session("client-key")


def test_restore_names_the_reason_when_it_ignores_an_invalid_json_session_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text("not json", encoding="utf-8")
    session_file.chmod(0o600)
    service = service_with(FakeSession({}))
    service.config = {**CONFIG, "session_file": str(session_file)}

    with caplog.at_level(logging.WARNING, logger="DSNP"):
        assert service._restore_session("client-key") is None

    warning = next(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    assert "ignored" in warning
    assert "dsnp-session.json" in warning
    assert "must contain valid JSON" in warning
    assert str(tmp_path) not in warning
    assert "stored-refresh" not in warning


def test_authenticate_with_credentials_restores_an_unlabelled_paired_session(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(
        json.dumps({"refresh_token": "stored-refresh", "method": "pairing"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = service_with(
        FakeSession(
            {
                ("GET", "https://www.disneyplus.com"): FakeResponse(
                    text='{"clientId":"disney-web","clientApiKey":"client-key"}'
                )
            }
        )
    )
    service.config = {**CONFIG, "session_file": str(session_file)}
    refreshed = {
        "extensions": {
            "sdk": {
                "token": {
                    "accessToken": "restored-session",
                    "refreshToken": "rotated-refresh",
                }
            }
        }
    }

    with (
        patch.object(service, "_graphql", return_value=refreshed) as refresh,
        patch.object(
            service,
            "_graphql_response",
            side_effect=AssertionError("registered a device instead of restoring pairing"),
        ),
    ):
        service.authenticate(credential=Credential("person@example.com", "test-value"))

    assert service._authorization == "Bearer restored-session"
    refresh.assert_called_once()
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["method"] == "pairing"
    assert "account" not in stored


def test_restore_rejects_an_unlabelled_credential_session_for_a_configured_account(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(
        json.dumps({"refresh_token": "stored-refresh", "method": "credentials"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = service_with(FakeSession({}))
    service.config = {**CONFIG, "session_file": str(session_file)}

    with patch.object(service, "_graphql", side_effect=AssertionError("refreshed an unlabelled credential session")):
        assert service._restore_session("client-key", account="viewer@example.test") is None


def test_authenticate_adopts_a_saved_session_before_registering_a_device(caplog: pytest.LogCaptureFixture) -> None:
    service = service_with(FakeSession({}))
    restored = {"restored": True}
    events: list[str] = []

    with (
        caplog.at_level(logging.INFO, logger="DSNP"),
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(
            service,
            "_restore_session",
            side_effect=lambda *_args, **_kwargs: events.append("restore") or (restored, "pairing"),
        ),
        patch.object(
            service,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("register") or ({}, "AU"),
        ),
        patch.object(service, "_access_token", return_value="restored-access"),
        patch.object(service, "_store_session"),
    ):
        service.authenticate()

    assert events == ["restore"]
    assert service._authorization == "Bearer restored-access"
    assert "DSNP authentication path: saved_refresh" in caplog.messages


@pytest.mark.parametrize(
    ("failure", "expected_error", "pattern"),
    [
        (requests.Timeout("refresh timed out"), ProviderUnavailableError, "temporarily unavailable"),
        (ValueError("unexpected refresh response"), ValueError, "could not restore the saved account"),
    ],
)
def test_authenticate_does_not_fall_back_when_saved_refresh_is_inconclusive(
    tmp_path: Path,
    failure: Exception,
    expected_error: type[Exception],
    pattern: str,
    authentication_observations: list[object],
    assert_retryable_outage: Callable[..., None],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "account": "viewer@example.test"},
    )
    service = service_with(FakeSession({}))
    service.observe_authentication = authentication_observations.append
    service.config = {**CONFIG, "session_file": str(session_file)}
    register = MagicMock(return_value=({}, "AU"))
    credential_login = MagicMock()

    with (
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(service, "_graphql", side_effect=failure),
        patch.object(service, "_graphql_response", register),
        patch.object(service, "_credential_login", credential_login),
        pytest.raises(expected_error, match=pattern) as raised,
    ):
        service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    if expected_error is ProviderUnavailableError:
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None
        assert_retryable_outage(raised.value)

    register.assert_not_called()
    credential_login.assert_not_called()
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "saved-refresh",
        "account": "viewer@example.test",
    }
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


@pytest.mark.parametrize(
    "rejection",
    [
        "invalid refresh token",
        "Encrypted JWT rejected: XChaCha20Poly1305 decryption failed: "
        "java.security.GeneralSecurityException: invalid MAC",
    ],
)
def test_authenticate_falls_back_once_after_saved_pairing_is_rejected(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    rejection: str,
    authentication_observations: list[object],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "account": "viewer@example.test"},
    )
    service = service_with(FakeSession({}))
    service.observe_authentication = authentication_observations.append
    service.config = {**CONFIG, "session_file": str(session_file)}
    events: list[str] = []

    def graphql(
        _url: str,
        operation: str,
        _query: str,
        _variables: dict[str, object],
        _bearer: str,
    ) -> dict[str, object]:
        events.append(operation)
        if operation == "refreshToken":
            raise ValueError(rejection)
        return {"authenticated": True}

    with (
        caplog.at_level(logging.INFO, logger="DSNP"),
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(service, "_graphql", side_effect=graphql),
        patch.object(
            service,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("registerDevice") or ({"device": True}, "AU"),
        ),
        patch.object(
            service,
            "_credential_login",
            side_effect=lambda *_args, **_kwargs: events.append("credentialLogin") or ({"account": True}, "login"),
        ) as credential_login,
        patch.object(service, "_default_profile", return_value="profile-1"),
        patch.object(service, "_access_token", return_value="access"),
        patch.object(service, "_device_login") as device_login,
        patch.object(service, "_store_session") as store_session,
    ):
        service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert events == ["refreshToken", "registerDevice", "credentialLogin", "switchProfile"]
    credential_login.assert_called_once()
    device_login.assert_not_called()
    assert store_session.call_args.kwargs["method"] == "credentials"
    assert "DSNP authentication path: credential_fallback" in caplog.messages
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "renewing",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


def test_authenticate_restores_credential_origin_observations(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "account": "viewer@example.test",
            "method": "credentials",
        },
    )
    service = service_with(FakeSession({}))
    service.observe_authentication = authentication_observations.append
    service.config = {**CONFIG, "session_file": str(session_file)}

    with (
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(service, "_graphql", return_value={"restored": True}),
        patch.object(service, "_access_token", return_value="access"),
        patch.object(service, "_refresh_token", return_value="next-refresh"),
    ):
        service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "renewing",
        "authenticated",
    ]
    assert [item.method for item in authentication_observations[1:]] == [
        "credentials",
        "credentials",
        "credentials",
    ]
    assert json.loads(session_file.read_text(encoding="utf-8"))["method"] == "credentials"


def test_rejected_restored_credential_session_keeps_its_origin(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "account": "viewer@example.test",
            "method": "credentials",
        },
    )
    service = service_with(FakeSession({}))
    service.observe_authentication = authentication_observations.append
    service.config = {**CONFIG, "session_file": str(session_file)}

    with patch.object(service, "_graphql", side_effect=ValueError("invalid refresh token")):
        assert service._restore_session("client-key", account="viewer@example.test") is None

    assert [item.state.value for item in authentication_observations] == [
        "session_present",
        "renewing",
        "session_rejected",
    ]
    assert [item.method for item in authentication_observations] == [
        "credentials",
        "credentials",
        "credentials",
    ]


@pytest.mark.parametrize(
    ("credential", "transition", "authenticated_method"),
    [
        (Credential("viewer@example.test", "test-value"), "repairing", "credentials"),
        (None, "fallback", "pairing"),
    ],
    ids=["credential-repair", "pairing-fallback"],
)
def test_authenticate_classifies_recovery_from_rejected_credential_session(
    tmp_path: Path,
    authentication_observations: list[object],
    credential: Credential | None,
    transition: str,
    authenticated_method: str,
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "account": "viewer@example.test",
            "method": "credentials",
        },
    )
    service = service_with(FakeSession({}))
    service.observe_authentication = authentication_observations.append
    service.config = {**CONFIG, "session_file": str(session_file)}

    def graphql(
        _url: str,
        operation: str,
        _query: str,
        _variables: dict[str, object],
        _bearer: str,
    ) -> dict[str, object]:
        if operation == "refreshToken":
            raise ValueError("invalid refresh token")
        return {"authenticated": True}

    with (
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(service, "_graphql", side_effect=graphql),
        patch.object(service, "_graphql_response", return_value=({"device": True}, "AU")),
        patch.object(service, "_credential_login", return_value=({"account": True}, "login")),
        patch.object(service, "_default_profile", return_value="profile-1"),
        patch.object(service, "_device_login", return_value={"paired": True}),
        patch.object(service, "_access_token", return_value="access"),
        patch.object(service, "_store_session"),
    ):
        service.authenticate(credential=credential)

    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "renewing",
        "session_rejected",
        transition,
        "authenticated",
    ]
    recovery = authentication_observations[-2]
    assert recovery.method == "credentials"
    assert recovery.next_method == ("pairing" if transition == "fallback" else None)
    assert authentication_observations[-1].method == authenticated_method


def test_authenticate_registers_only_after_saved_refresh_is_rejected(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_file = session_file_config(tmp_path / "dsnp-session.json", {"refresh_token": "saved-refresh"})
    service = service_with(FakeSession({}))
    service.config = {**CONFIG, "session_file": str(session_file)}
    events: list[str] = []
    paired = {"paired": True}

    def refresh(*_args: object, **_kwargs: object) -> dict[str, object]:
        events.append("refresh")
        raise ValueError("invalid refresh token")

    with (
        caplog.at_level(logging.INFO, logger="DSNP"),
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(service, "_graphql", side_effect=refresh),
        patch.object(
            service,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("register") or ({"device": True}, "AU"),
        ),
        patch.object(service, "_device_login", return_value=paired),
        patch.object(service, "_access_token", return_value="paired-access"),
        patch.object(service, "_store_session"),
    ):
        service.authenticate()

    assert events == ["refresh", "register"]
    assert service._authorization == "Bearer paired-access"
    assert "DSNP authentication path: pairing_fallback" in caplog.messages


def refreshed_session(access: str = "restored-session", refresh: str = "rotated-refresh") -> FakeResponse:
    return FakeResponse(
        payload={
            "data": {"refreshToken": {"activeSession": {"sessionId": "session-1"}}},
            "extensions": {"sdk": {"token": {"accessToken": access, "refreshToken": refresh}}},
        }
    )


def credential_login_chain(refresh: str = "fresh-refresh") -> list[FakeResponse]:
    return [
        FakeResponse(payload={"data": {"check": {"operations": ["password"], "nextOperation": "password"}}}),
        FakeResponse(
            payload={
                "data": {
                    "login": {
                        "account": {
                            "profiles": [
                                {
                                    "id": "profile-1",
                                    "attributes": {"isDefault": True, "parentalControls": {"isPinProtected": False}},
                                }
                            ]
                        }
                    }
                },
                "extensions": {"sdk": {"token": {"accessToken": "account-session"}}},
            }
        ),
        FakeResponse(
            payload={
                "data": {"switchProfile": {"account": {"id": "account-1"}}},
                "extensions": {"sdk": {"token": {"accessToken": "profile-session", "refreshToken": refresh}}},
            }
        ),
    ]


def session_file_config(session_file: Path, content: dict[str, str]) -> Path:
    session_file.write_text(json.dumps(content), encoding="utf-8")
    os.chmod(session_file, 0o600)
    return session_file


def test_authenticate_with_credentials_reuses_a_session_labelled_for_the_same_account(tmp_path: Path) -> None:
    # A stored session labelled for the configured credential's account is
    # refreshed instead of triggering another (possibly emailed-OTP) login.
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stored-refresh", "account": "Viewer@Example.test"},
    )
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                refreshed_session(),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert service._authorization == "Bearer restored-session"
    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert operations == ["refreshToken"]
    assert session.calls[1][2]["json"]["variables"] == {"input": {"refreshToken": "stored-refresh"}}
    # A paired session keeps its provider-approved account label rather than
    # relabelling it from the fallback credential.
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "rotated-refresh",
        "method": "pairing",
        "account": "Viewer@Example.test",
    }


def test_authenticate_with_credentials_ignores_a_session_labelled_for_another_account(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stored-refresh", "account": "other@example.test"},
    )
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}
            ),
            ("POST", graphql): credential_login_chain(),
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert "refreshToken" not in operations
    assert operations == ["registerDevice", "Check", "login", "switchProfile"]
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "fresh-refresh",
        "method": "credentials",
        "account": "viewer@example.test",
    }


def test_authenticate_restore_preserves_the_account_label_without_credentials(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stored-refresh", "account": "viewer@example.test"},
    )
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                refreshed_session(),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate()

    assert service._authorization == "Bearer restored-session"
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "rotated-refresh",
        "method": "pairing",
        "account": "viewer@example.test",
    }


def test_authenticate_with_credentials_ignores_a_stale_stored_session(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(
        json.dumps({"refresh_token": "stale-refresh", "method": "credentials"}),
        encoding="utf-8",
    )
    os.chmod(session_file, 0o600)
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                FakeResponse(payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}),
                FakeResponse(payload={"errors": [{"message": "invalid refresh token"}]}),
            ],
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["password"], "nextOperation": "password"}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-session"}}},
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {
                            "sdk": {"token": {"accessToken": "profile-session", "refreshToken": "fresh-refresh"}}
                        },
                    }
                ),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert operations == ["registerDevice", "Check", "login", "switchProfile"]
    assert service._authorization == "Bearer profile-session"
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "fresh-refresh",
        "method": "credentials",
        "account": "viewer@example.test",
    }


def test_authenticate_stores_the_session_after_login(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["password"], "nextOperation": "password"}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-session"}}},
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {
                            "sdk": {"token": {"accessToken": "profile-session", "refreshToken": "profile-refresh"}}
                        },
                    }
                ),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "profile-refresh",
        "method": "credentials",
        "account": "viewer@example.test",
    }
    assert stat.S_IMODE(session_file.stat().st_mode) == 0o600


def test_authenticate_device_pairing_after_a_failed_restore_drops_the_account_label(tmp_path: Path) -> None:
    # The stored session is labelled for one account but no longer refreshes;
    # the interactive pairing that follows may approve any account, so its
    # session must be stored without the previous label.
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stale-refresh", "account": "viewer@example.test"},
    )
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): [
                FakeResponse(payload={"errors": [{"message": "invalid refresh token"}]}),
                FakeResponse(payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}),
            ],
        }
    )
    service = service_with(session)
    service.config = {**CONFIG, "session_file": str(session_file)}
    paired = {"extensions": {"sdk": {"token": {"accessToken": "paired-access", "refreshToken": "paired-refresh"}}}}

    with patch.object(service, "_device_login", return_value=paired):
        service.authenticate()

    assert service._authorization == "Bearer paired-access"
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "paired-refresh",
        "method": "pairing",
    }


def test_authenticate_uses_device_pairing_without_credentials() -> None:
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-client-value"}'),
            ("POST", register): FakeResponse(
                payload={
                    "extensions": {
                        "sdk": {
                            "session": {"sessionId": "device-session"},
                            "token": {
                                "accessToken": "device-access",
                                "refreshToken": "device-refresh",
                            },
                        }
                    }
                },
                headers={"x-bamtech-region": "us-east-1"},
            ),
        }
    )
    service = service_with(session)
    paired = {"extensions": {"sdk": {"token": {"accessToken": "paired-access"}}}}

    with patch.object(service, "_device_login", return_value=paired) as device_login:
        service.authenticate()

    device_login.assert_called_once()
    assert device_login.call_args.args[1:] == ("us-east-1", "public-client-value")
    assert service._authorization == "Bearer paired-access"


def test_device_pairing_relays_code_and_exchanges_refresh_tokens() -> None:
    config_url = CONFIG["endpoints"]["bamsdk_config"]
    graphql = CONFIG["endpoints"]["graphql"]
    register = CONFIG["endpoints"]["register"]
    pairing_url = "https://disney.connections.edge.bamgrid.com/pair"
    socket_url = "wss://disney.connections.edge.bamgrid.com/paired"
    exchange_url = "https://disney.api.edge.bamgrid.com/token"
    bamsdk_config = {
        "services": {
            "connectionPairing": {
                "client": {
                    "extras": {"regionalEndpointMapping": {"us-east-1": "pairing"}},
                    "endpoints": {"pairing": {"href": pairing_url}},
                }
            },
            "socket": {
                "client": {
                    "extras": {"pairedConnectionEndpointMapping": {"us-east-1": "socket"}},
                    "endpoints": {"socket": {"href": socket_url}},
                }
            },
            "token": {"client": {"endpoints": {"exchange": {"href": exchange_url}}}},
        }
    }
    session = FakeSession(
        {
            ("GET", config_url): FakeResponse(payload=bamsdk_config),
            ("POST", graphql): FakeResponse(
                payload={
                    "data": {
                        "requestLicensePlate": {
                            "licensePlate": "ABC123",
                            "expiresInSeconds": 600,
                        }
                    }
                }
            ),
            ("POST", pairing_url): FakeResponse(
                payload={
                    "algorithmParameter": base64.b64encode(bytes(range(48))).decode(),
                    "pairing": {"id": "pairing-1", "verification": "verification-1"},
                }
            ),
            ("POST", exchange_url): FakeResponse(payload={"refresh_token": "account-refresh"}),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "paired-access"}}}}
            ),
        }
    )
    service = service_with(session)
    service.session.proxies["all"] = "http://proxy.example:8080"
    device = {
        "extensions": {
            "sdk": {
                "session": {"sessionId": "device-session"},
                "token": {"accessToken": "device-access", "refreshToken": "device-refresh"},
            }
        }
    }
    pairing_class = MagicMock()

    with (
        patch.dict(DSNP._pairing_client.__globals__, {"DevicePairing": pairing_class}),
        patch.object(
            service,
            "wait_for_approval",
            return_value={"refreshToken": "paired-refresh"},
        ) as wait_for_approval,
    ):
        result = service._device_login(device, "us-east-1", "public-client-value")

    assert pairing_class.call_args.kwargs["proxy"] == "http://proxy.example:8080"
    pairing_class.return_value.start.assert_called_once_with()
    pairing_class.return_value.close.assert_called_once_with()
    assert wait_for_approval.call_args.args[0] == ("Open https://www.disneyplus.com/begin and enter code ABC123")
    assert wait_for_approval.call_args.args[1] is pairing_class.return_value.poll
    assert result["extensions"]["sdk"]["token"]["accessToken"] == "paired-access"
    assert session.calls[-2][2]["data"]["actor_token"] == "device-refresh"
    assert session.calls[-1][2]["json"]["operationName"] == "refreshToken"


def test_device_pairing_closes_when_start_is_interrupted() -> None:
    service = service_with(FakeSession({}))
    device = {"extensions": {"sdk": {"token": {"accessToken": "device-access"}}}}
    pairing = MagicMock()
    pairing.start.side_effect = KeyboardInterrupt

    with (
        patch.object(service, "_bamsdk_config", return_value={}),
        patch.object(service, "_request_license_plate", return_value=("ABC123", 600)),
        patch.object(service, "_pairing_client", return_value=pairing),
        pytest.raises(KeyboardInterrupt),
    ):
        service._device_login(device, "us-east-1", "public-client-value")

    pairing.close.assert_called_once_with()


def test_get_titles_returns_movie_metadata() -> None:
    title_id = "e8896bfa-1052-41f7-ae2e-00255d77cf05"
    page_url = f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{title_id}"
    language_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/movie-avail"
    session = FakeSession(
        {
            ("GET", page_url): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {
                                    "type": "details",
                                    "visuals": {
                                        "title": "Moana",
                                        "description": {"full": "An ocean adventure."},
                                        "metastringParts": {"releaseYearRange": {"startYear": "2016"}},
                                    },
                                    "actions": [playback_action("movie-resource", "movie-avail")],
                                }
                            ]
                        }
                    }
                }
            ),
            ("GET", language_url): player_experience("en"),
        }
    )
    service = service_with(session, title_id)

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].name == "Moana"
    assert titles[0].year == 2016
    assert titles[0].language == Language.get("en")
    assert titles[0].data == {"resource_id": "movie-resource", "language_inferred": False}


def test_get_titles_paginates_series_episodes() -> None:
    title_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"
    page_url = f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{title_id}"
    season_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/season/season-1"
    session = FakeSession(
        {
            ("GET", page_url): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {
                                    "type": "details",
                                    "visuals": {"title": "The Mandalorian"},
                                },
                                {
                                    "type": "episodes",
                                    "seasons": [{"id": "season-1"}],
                                },
                            ]
                        }
                    }
                }
            ),
            ("GET", season_url): [
                FakeResponse(
                    payload={
                        "data": {
                            "season": {
                                "items": [
                                    {
                                        "id": "episode-1",
                                        "visuals": {
                                            "seasonNumber": 1,
                                            "episodeNumber": 1,
                                            "episodeTitle": "Chapter 1",
                                            "description": {"medium": "The journey begins."},
                                        },
                                        "actions": [playback_action("resource-1", "avail-1")],
                                    }
                                ],
                                "pagination": {
                                    "hasMore": True,
                                    "hasPrev": False,
                                    "currentOffset": 0,
                                    "totalCount": 2,
                                },
                            }
                        }
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {
                            "season": {
                                "items": [
                                    {
                                        "id": "episode-2",
                                        "visuals": {
                                            "seasonNumber": 1,
                                            "episodeNumber": 2,
                                            "episodeTitle": "Chapter 2",
                                        },
                                        "actions": [playback_action("resource-2", "avail-2")],
                                    }
                                ],
                                "pagination": {
                                    "hasMore": False,
                                    "hasPrev": True,
                                    "currentOffset": 1,
                                    "totalCount": 2,
                                },
                            }
                        }
                    }
                ),
            ],
            ("GET", "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/avail-1"): player_experience(
                "en"
            ),
        }
    )
    service = service_with(session, title_id)

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(episode.season, episode.number, episode.name) for episode in titles] == [
        (1, 1, "Chapter 1"),
        (1, 2, "Chapter 2"),
    ]
    assert [episode.language for episode in titles] == [Language.get("en"), Language.get("en")]
    season_calls = [call for call in session.calls if call[1] == season_url]
    assert [call[2]["params"]["offset"] for call in season_calls] == [0, 1]


def test_language_reads_the_live_top_level_original_language() -> None:
    """Live playerExperience responses carry originalLanguage at the top level
    with no audioSelection object (verified against a paired AU account)."""
    base = "https://disney.api.edge.bamgrid.com/explore/v1.10"
    session = FakeSession(
        {
            ("GET", f"{base}/playerExperience/avail-live"): FakeResponse(
                payload={
                    "data": {
                        "playerExperience": {
                            "availId": "avail-live",
                            "title": "The Bear",
                            "targetLanguage": "en",
                            "originalLanguage": "en",
                        }
                    }
                }
            ),
        }
    )
    service = service_with(session)

    assert service._language(playback_action("resource-live", "avail-live")) == (Language.get("en"), False)


def test_language_prefers_audio_selection_over_target_language() -> None:
    """Legacy responses omit originalLanguage: the content's default audio is the
    original language, not the viewer's playback locale (targetLanguage)."""
    base = "https://disney.api.edge.bamgrid.com/explore/v1.10"
    session = FakeSession(
        {
            ("GET", f"{base}/playerExperience/avail-legacy"): FakeResponse(
                payload={
                    "data": {
                        "playerExperience": {
                            "availId": "avail-legacy",
                            "targetLanguage": "en",
                            "audioSelection": {"default": "es"},
                        }
                    }
                }
            ),
        }
    )
    service = service_with(session)

    assert service._language(playback_action("resource-legacy", "avail-legacy")) == (Language.get("es"), False)


def test_language_marks_the_viewer_locale_fallback() -> None:
    """audioSelection absent: targetLanguage is the viewer's locale, not the content's."""
    base = "https://disney.api.edge.bamgrid.com/explore/v1.10"
    session = FakeSession(
        {
            ("GET", f"{base}/playerExperience/avail-locale"): FakeResponse(
                payload={
                    "data": {
                        "playerExperience": {
                            "availId": "avail-locale",
                            "targetLanguage": "en",
                        }
                    }
                }
            ),
        }
    )
    service = service_with(session)

    assert service._language(playback_action("resource-locale", "avail-locale")) == (Language.get("en"), True)


def test_get_titles_looks_up_the_series_language_once() -> None:
    title_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"
    base = "https://disney.api.edge.bamgrid.com/explore/v1.10"

    def season_response(season: int) -> FakeResponse:
        items = [
            {
                "id": f"episode-{season}-{number}",
                "visuals": {"seasonNumber": season, "episodeNumber": number},
                "actions": [playback_action(f"resource-{season}-{number}", f"avail-{season}-{number}")],
            }
            for number in range(1, 11)
        ]
        return FakeResponse(
            payload={
                "data": {
                    "season": {
                        "items": items,
                        "pagination": {"hasMore": False, "hasPrev": False, "currentOffset": 0, "totalCount": 10},
                    }
                }
            }
        )

    session = FakeSession(
        {
            ("GET", f"{base}/page/entity-{title_id}"): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {"type": "details", "visuals": {"title": "Bluey"}},
                                {"type": "episodes", "seasons": [{"id": "season-1"}, {"id": "season-2"}]},
                            ]
                        }
                    }
                }
            ),
            ("GET", f"{base}/season/season-1"): season_response(1),
            ("GET", f"{base}/season/season-2"): season_response(2),
            ("GET", f"{base}/playerExperience/avail-1-1"): player_experience("en"),
        }
    )
    service = service_with(session, title_id)

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 20
    assert {episode.language for episode in titles} == {Language.get("en")}
    assert [call[1] for call in session.calls if "playerExperience" in call[1]] == [
        f"{base}/playerExperience/avail-1-1"
    ]
    assert [episode.data["resource_id"] for episode in titles] == [
        f"resource-{season}-{number}" for season in (1, 2) for number in range(1, 11)
    ]


def test_season_pagination_rejects_a_repeated_page() -> None:
    season_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/season/season-1"
    repeated_page = {
        "data": {
            "season": {
                "items": [{"id": "episode-1"}],
                "pagination": {
                    "hasMore": True,
                    "hasPrev": False,
                    "currentOffset": 0,
                    "totalCount": 2,
                },
            }
        }
    }
    terminal_repeat = {
        "data": {
            "season": {
                "items": [{"id": "episode-1"}],
                "pagination": {
                    "hasMore": False,
                    "hasPrev": True,
                    "currentOffset": 0,
                    "totalCount": 2,
                },
            }
        }
    }
    service = service_with(
        FakeSession(
            {
                ("GET", season_url): [
                    FakeResponse(payload=repeated_page),
                    FakeResponse(payload=terminal_repeat),
                ]
            }
        )
    )

    with pytest.raises(ValueError, match="season pagination"):
        service._season_items("season-1")


def test_playback_chapters_and_widevine_license() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    license_url = "https://disney.playback.edge.bamgrid.com/widevine/v1/obtain-license"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {
            ("POST", playback_url): FakeResponse(
                payload={
                    "stream": {
                        "sources": [{"complete": {"url": manifest_url}}],
                        "editorial": [
                            {"label": "intro_start", "offsetMillis": 62_000},
                            {"label": "tag_start", "offsetMillis": 62_000},
                            {"label": "recap_start", "offsetMillis": 0},
                            {"label": "up_next", "offsetMillis": 1_422_000},
                        ],
                    }
                }
            ),
            ("POST", license_url): FakeResponse(content=b"widevine-license"),
        }
    )
    service = service_with(session)
    title = Movie(
        id_="movie-title",
        service=DSNP,
        name="Movie",
        language="en",
        data={"resource_id": "movie-resource"},
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: Tracks())

    with patch("DSNP.HLS.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    assert isinstance(tracks, Tracks)
    from_url.assert_called_once_with(manifest_url, session=session)
    assert session.calls[0][2]["headers"]["Authorization"] == "Bearer test-session"
    assert "Authorization" not in session.headers
    assert (
        service.get_chapters(title).dumps()
        == "CHAPTER01=00:00:00.000\nCHAPTER01NAME=Recap\nCHAPTER02=00:01:02.000\nCHAPTER02NAME=Intro\nCHAPTER03=00:23:42.000\nCHAPTER03NAME=Credits"
    )
    assert service.get_widevine_license(challenge=b"challenge", title=title, track=object()) == b"widevine-license"
    playback_payload = session.calls[0][2]["json"]
    assert playback_payload["playbackId"] == "movie-resource"
    assert playback_payload["playback"]["attributes"]["resolution"] == {"max": ["1280x720"]}
    assert session.calls[0][1].endswith("/v7/playback/ctr-regular")


def test_playback_requests_uhd_ladder_for_high_security_cdm() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/tv-drm-ctr-h265-hdr10-atmos"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {("POST", playback_url): FakeResponse(payload={"stream": {"sources": [{"complete": {"url": manifest_url}}]}})}
    )
    service = service_with(session)
    service._cdm = SimpleNamespace(drm="playready", security_level=3000)
    title = Movie(
        id_="movie-1",
        service=DSNP,
        name="Example Movie",
        year=2024,
        data={"resource_id": "movie-resource"},
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: Tracks())
    with patch("DSNP.HLS.from_url", return_value=manifest):
        service.get_tracks(title)
    playback_payload = session.calls[0][2]["json"]
    assert session.calls[0][1] == playback_url
    attributes = playback_payload["playback"]["attributes"]
    assert attributes["resolution"] == {"max": ["3840x2160"]}
    assert attributes["codecs"] == {"supportsMultiCodecMaster": True, "video": ["h.264", "h.265"]}
    assert attributes["audioTypes"] == ["ATMOS", "DTS_X"]


@pytest.mark.parametrize(
    ("drm", "security_level"),
    [("widevine", 1), ("widevine", 2), ("playready", 2000)],
)
def test_other_cdms_keep_the_licensable_regular_scenario(drm: str, security_level: int) -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {("POST", playback_url): FakeResponse(payload={"stream": {"sources": [{"complete": {"url": manifest_url}}]}})}
    )
    service = service_with(session)
    service._cdm = SimpleNamespace(drm=drm, security_level=security_level)
    title = Movie(
        id_="movie-1",
        service=DSNP,
        name="Example Movie",
        year=2024,
        data={"resource_id": "movie-resource"},
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: Tracks())

    with patch("DSNP.HLS.from_url", return_value=manifest):
        service.get_tracks(title)

    attributes = session.calls[0][2]["json"]["playback"]["attributes"]
    assert session.calls[0][1] == playback_url
    assert attributes["resolution"] == {"max": ["1280x720"]}
    assert attributes["codecs"] == {"supportsMultiCodecMaster": False}


def test_get_playready_license_posts_soap_challenge() -> None:
    license_url = "https://disney.playback.edge.bamgrid.com/playready/v1/obtain-license.asmx"
    session = FakeSession({("POST", license_url): FakeResponse(content=b"playready-license")})
    service = service_with(session)
    result = service.get_playready_license(challenge=b"challenge", title=object(), track=object())
    assert result == b"playready-license"
    headers = session.calls[0][2]["headers"]
    assert headers["Authorization"] == "Bearer test-session"
    assert headers["Content-Type"] == "text/xml; charset=utf-8"
    assert headers["SOAPAction"] == "http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense"


def test_playback_rejects_an_insecure_manifest_url() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    session = FakeSession(
        {
            ("POST", playback_url): FakeResponse(
                payload={"stream": {"sources": [{"complete": {"url": "http://media.example.test/master.m3u8"}}]}}
            )
        }
    )
    service = service_with(session)
    title = Movie(
        id_="movie-title",
        service=DSNP,
        name="Movie",
        language="en",
        data={"resource_id": "movie-resource"},
    )

    with pytest.raises(ValueError, match="manifest URL"):
        service.get_tracks(title)


def test_get_tracks_adopts_the_manifest_audio_language() -> None:
    # `targetLanguage` is the viewer's locale, so the manifest's single audio
    # language must win over it.
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {("POST", playback_url): FakeResponse(payload={"stream": {"sources": [{"complete": {"url": manifest_url}}]}})}
    )
    service = service_with(session)
    title = Movie(
        id_="movie-1",
        service=DSNP,
        name="Example Movie",
        language="en",
        data={"resource_id": "movie-resource", "language_inferred": True},
    )
    tracks = Tracks(
        Video(url="https://media.example.test/video.mp4", language=Language.get("en")),
        Audio(url="https://media.example.test/audio.mp4", language=Language.get("es"), channels=2.0),
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: tracks)

    with patch("DSNP.HLS.from_url", return_value=manifest):
        service.get_tracks(title)

    assert str(title.language) == "es"
    assert {str(track.language) for track in tracks.videos} == {"es"}
    assert tracks.videos[0].is_original_lang is True
    assert tracks.audio[0].is_original_lang is True


def test_get_tracks_keeps_an_explicit_catalogue_language_over_the_manifest() -> None:
    # A dub-only manifest must not overwrite the catalogue's originalLanguage.
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {("POST", playback_url): FakeResponse(payload={"stream": {"sources": [{"complete": {"url": manifest_url}}]}})}
    )
    service = service_with(session)
    title = Movie(
        id_="movie-1",
        service=DSNP,
        name="Example Movie",
        language="en",
        data={"resource_id": "movie-resource", "language_inferred": False},
    )
    tracks = Tracks(
        Video(url="https://media.example.test/video.mp4", language=Language.get("en")),
        Audio(url="https://media.example.test/audio.mp4", language=Language.get("fr"), channels=2.0),
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: tracks)

    with patch("DSNP.HLS.from_url", return_value=manifest):
        service.get_tracks(title)

    assert str(title.language) == "en"
    assert {str(track.language) for track in tracks.videos} == {"en"}
    assert tracks.audio[0].is_original_lang is False


def test_get_tracks_keeps_the_title_language_when_the_manifest_agrees() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {("POST", playback_url): FakeResponse(payload={"stream": {"sources": [{"complete": {"url": manifest_url}}]}})}
    )
    service = service_with(session)
    title = Movie(
        id_="movie-1",
        service=DSNP,
        name="Example Movie",
        language="en",
        data={"resource_id": "movie-resource"},
    )
    tracks = Tracks(
        Video(url="https://media.example.test/video.mp4", language=Language.get("en")),
        Audio(url="https://media.example.test/audio.mp4", language=Language.get("en"), channels=2.0),
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: tracks)

    with patch("DSNP.HLS.from_url", return_value=manifest):
        service.get_tracks(title)

    assert str(title.language) == "en"
    assert {str(track.language) for track in tracks.videos} == {"en"}


def test_session_file_inside_the_repository_is_rejected() -> None:
    service = object.__new__(DSNP)
    service.config = {"session_file": str(Path(__file__).resolve().parents[2] / "session.json")}

    with pytest.raises(ValueError, match="outside this repository"):
        service._sessions.read()


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = service_with(requests.Session())
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._device_login({}, "us-east-1", "public-client-value")

    assert provider_requests == []


def test_emailed_code_sign_in_without_a_user_does_not_request_a_code() -> None:
    # #473: nobody can enter the code, so asking Disney+ to email one only sends mail on every scheduled job.
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", "https://www.disneyplus.com"): FakeResponse(
                text='{"clientId":"disney-web","clientApiKey":"public-client-value"}'
            ),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-access"}}}},
                headers={"x-bamtech-region": "us-east-1"},
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["otp"], "nextOperation": "otp"}}}),
                FakeResponse(payload={"data": {"requestOtp": {"accepted": True}}}),
            ],
        }
    )
    service = service_with(session)
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service.authenticate(credential=Credential("person@example.com", "saved-value"))

    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert operations == ["registerDevice", "Check"]


def test_login_without_a_user_or_credential_does_not_register_a_device() -> None:
    service = service_with(FakeSession({}))
    service._input_bridge = NoUserBridge()
    events: list[str] = []

    with (
        patch.object(service, "_web_client", return_value=("client-id", "client-key")),
        patch.object(service, "_set_bamsdk_headers"),
        patch.object(service, "_restore_session", return_value=None),
        patch.object(
            service,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("register") or ({}, "AU"),
        ),
        patch.object(service, "_access_token", return_value="device-access"),
        pytest.raises(RuntimeError, match=NO_USER_MESSAGE),
    ):
        service.authenticate()

    assert events == []


def test_get_chapters_closes_named_chapters_with_unnamed_ones_at_exact_milliseconds() -> None:
    service = service_with(FakeSession({}))
    title = Movie(id_="movie-title", service=DSNP, name="Movie", data={})
    service._playback["movie-title"] = {
        "stream": {
            "editorial": [
                {"label": "recap_start", "offsetMillis": 0},
                {"label": "recap_end", "offsetMillis": 5_001},
                {"label": "intro_start", "offsetMillis": 62_000},
                {"label": "intro_end", "offsetMillis": 90_501},
                {"label": "up_next", "offsetMillis": 1_422_000},
            ]
        }
    }

    assert service.get_chapters(title).dumps(fallback_name="Chapter {j}") == (
        "CHAPTER01=00:00:00.000\nCHAPTER01NAME=Recap\n"
        "CHAPTER02=00:00:05.001\nCHAPTER02NAME=Chapter 1\n"
        "CHAPTER03=00:01:02.000\nCHAPTER03NAME=Intro\n"
        "CHAPTER04=00:01:30.501\nCHAPTER04NAME=Chapter 2\n"
        "CHAPTER05=00:23:42.000\nCHAPTER05NAME=Credits"
    )


def test_get_chapters_keeps_a_named_start_when_an_end_shares_its_offset() -> None:
    service = service_with(FakeSession({}))
    title = Movie(id_="movie-title", service=DSNP, name="Movie", data={})
    service._playback["movie-title"] = {
        "stream": {
            "editorial": [
                {"label": "recap_end", "offsetMillis": 62_000},
                {"label": "intro_start", "offsetMillis": 62_000},
            ]
        }
    }

    assert [(chapter.timestamp, chapter.name) for chapter in service.get_chapters(title)] == [
        ("00:00:00.000", None),
        ("00:01:02.000", "Intro"),
    ]


def test_get_tracks_rejects_empty_playback_sources() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    session = FakeSession({("POST", playback_url): FakeResponse(payload={"stream": {"sources": []}})})
    service = service_with(session)
    title = Movie(id_="movie-title", service=DSNP, name="Movie", language="en", data={"resource_id": "movie-resource"})

    with pytest.raises(ValueError, match="Disney\\+ returned invalid playback source"):
        service.get_tracks(title)


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "https://user:secret@disney.api.edge.bamgrid.com/v1/public/graphql",
        "https://disney.api.edge.bamgrid.com\\evil.test/v1/public/graphql",
        "https://disney.api.edge.bamgrid.com:badport/v1/public/graphql",
    ],
)
def test_endpoint_rejects_unsafe_configured_urls(unsafe_url: str) -> None:
    session = FakeSession({})
    service = service_with(session)
    service.config = {"endpoints": {"graphql": unsafe_url}}

    with pytest.raises(ValueError, match="Disney\\+ returned invalid graphql endpoint"):
        service._endpoint("graphql")
    assert session.calls == []
