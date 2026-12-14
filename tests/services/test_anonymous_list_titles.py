"""A public-catalogue adapter lists titles with no login; every other adapter keeps the login (#189)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import click
import pytest
import requests
import yaml
from requests.adapters import HTTPAdapter

from downstream.downloader.core.api.service_options import instantiate_service
from downstream.downloader.core.config import config
from downstream.downloader.core.service import Service

ROOT = Path(__file__).resolve().parents[2] / "downstream" / "services"
PUBLIC_CATALOGUE = {"AUBC", "BINGE", "HAYU", "NINE", "SEVEN"}
INSTALLED = sorted(path.parent.name for path in ROOT.glob("*/__init__.py") if path.parent.name.isupper())


def adapter(tag: str) -> type[Service]:
    return getattr(import_module(f"downstream.services.{tag}"), tag)


@pytest.mark.parametrize("tag", INSTALLED)
def test_only_a_public_catalogue_adapter_lists_titles_without_a_login(tag: str) -> None:
    # TEN stays logged in: its catalogue calls go through _authenticated_get, which pairs on any 401.
    assert adapter(tag).ANONYMOUS_LIST_TITLES is (tag in PUBLIC_CATALOGUE)


def _json(payload: object) -> tuple[str, str]:
    return "application/json", json.dumps(payload)


def _nine_page() -> tuple[str, str]:
    episodes = [
        {"id": 167923, "name": "Episode 1", "episodeNumber": 1, "video": {"brightcoveId": "6405468467112"}},
        {"id": 167924, "name": "Episode 2", "episodeNumber": 2, "video": {"brightcoveId": "6405468467113"}},
    ]
    payload = {"tvSeries": {"name": "Chances"}, "season": {"seasonNumber": 1}, "episodes": {"items": episodes}}
    chunk = f"17:{json.dumps(['$', '$L17', None, {'payload': payload}])}\n"
    return "text/html", f"<script>self.__next_f.push({json.dumps([1, chunk])})</script>"


def _binge_episode(asset_id: str, number: int) -> dict[str, object]:
    return {
        "AssetId": asset_id,
        "Title": f"Episode {number}",
        "Type": "Episode",
        "Season": {"SeasonNumber": 7},
        "Episode": {"EpisodeNumber": number},
        "Event": {"ShowTitle": "See No Evil", "ReleaseYear": "2022"},
    }


def _binge_rail(params: dict[str, list[str]]) -> tuple[str, str]:
    rail = params["id"][0]
    tiles: list[dict[str, object]] = {
        "Hero": [{"AssetId": "show-id", "Title": "See No Evil", "Type": "Show"}],
        "Seasons": [{"AssetId": "season-7"}],
        "Episodes": [_binge_episode("episode-1", 1), _binge_episode("episode-2", 2)],
    }[rail]
    return _json({"Tiles": tiles})


def _hayu_season_item(identifier: str, number: int) -> dict[str, object]:
    return {
        "id": identifier,
        "episodeTitle": f"Episode {number}",
        "mediaUrl": f"https://link.theplatform.eu/s/RDXHfC/media/media-{identifier}",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": number,
        "isAvailable": False,
        "isTrailer": False,
        "subtype": "episode",
    }


def _aubc_episode(video_id: str, number: int) -> dict[str, object]:
    return {
        "id": video_id,
        "title": f"S1 Episode {number}",
        "seriesTitle": "Bad Company",
        "seriesNumber": 1,
        "episodeNumber": number,
    }


def _seven_content() -> tuple[str, str]:
    return _json(
        {
            "items": [
                {
                    "componentData": {"componentType": "mediaPlayer"},
                    "episodePlayerId": "MTYS05-006",
                    "videoType": "vod",
                    "videoMetadata": {
                        "showType": "Series",
                        "showTitle": "Mighty Ships",
                        "videoTitle": "Umiak 1",
                        "seasonNumber": 5,
                        "episodeNumber": 6,
                    },
                },
                {"componentData": {"componentType": "infoPanel"}, "shortSynopsis": "A working vessel documentary."},
            ]
        }
    )


Route = Callable[[dict[str, list[str]]], tuple[str, str]]


@dataclass(frozen=True)
class ListingCase:
    tag: str
    title: str
    routes: dict[str, Route]
    titles: list[str]


LISTING_CASES = [
    ListingCase(
        "AUBC",
        "https://iview.abc.net.au/show/bad-company",
        {
            "api.iview.abc.net.au/v3/show/bad-company": lambda _: _json(
                {
                    "title": "Bad Company",
                    "_embedded": {
                        "seriesList": [{"id": "324775-1", "_links": {"self": {"href": "/series/bad-company/1"}}}],
                        "selectedSeries": {
                            "id": "324775-1",
                            "_embedded": {
                                "videoEpisodes": {
                                    "items": [_aubc_episode("CO2503V001S00", 1), _aubc_episode("CO2503V002S00", 2)]
                                }
                            },
                        },
                    },
                }
            )
        },
        ["CO2503V001S00", "CO2503V002S00"],
    ),
    ListingCase(
        "BINGE",
        "show-id",
        {"ruleset-rail-router.discovery.indazn.com/jp/v1/Rail": _binge_rail},
        ["episode-1", "episode-2"],
    ),
    ListingCase(
        "HAYU",
        "https://www.hayu.com/show/29518376363",
        {
            "api.hayu.com/page/show/29518376363": lambda _: _json(
                {
                    "header": {"show": {"id": "29518376363", "title": "Below Deck"}},
                    "seasons": [{"number": 1, "id": "60663336200"}],
                }
            ),
            "api.hayu.com/content/season/60663336200": lambda _: _json(
                {
                    "type": "season",
                    "items": [_hayu_season_item("30034472282", 1), _hayu_season_item("30034472283", 2)],
                }
            ),
        },
        ["30034472282", "30034472283"],
    ),
    ListingCase(
        "NINE",
        "https://www.9now.com.au/chances/season-1/episode-1",
        {"www.9now.com.au/chances/season-1/episode-1": lambda _: _nine_page()},
        ["167923", "167924"],
    ),
    ListingCase(
        "SEVEN",
        "https://7plus.com.au/mighty-ships?episode-id=MTYS05-006",
        {"component-cdn.swm.digital/content/mighty-ships": lambda _: _seven_content()},
        ["MTYS05-006"],
    ),
]


def test_every_public_catalogue_adapter_has_a_listing_case() -> None:
    assert {case.tag for case in LISTING_CASES} == PUBLIC_CATALOGUE


@pytest.mark.parametrize("case", LISTING_CASES, ids=[case.tag for case in LISTING_CASES])
def test_a_public_catalogue_lists_titles_on_a_service_that_never_logged_in(
    case: ListingCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[requests.PreparedRequest] = []

    def answer(_adapter: HTTPAdapter, request: requests.PreparedRequest, **_: object) -> requests.Response:
        sent.append(request)
        parsed = urlsplit(request.url or "")
        route = case.routes.get(f"{parsed.hostname}{parsed.path}")
        if route is None:
            raise AssertionError(f"unexpected request: {parsed.hostname}{parsed.path}")
        content_type, body = route(parse_qs(parsed.query))
        response = requests.Response()
        response.status_code = 200
        response.url = request.url or ""
        response.headers["Content-Type"] = content_type
        response._content = body.encode()
        response.request = request
        return response

    def refuse_login(*_: object, **__: object) -> None:
        raise AssertionError("an anonymous title listing reached authenticate()")

    service_type = adapter(case.tag)
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(HTTPAdapter, "send", answer)
    monkeypatch.setattr(service_type, "get_session", staticmethod(requests.Session))
    monkeypatch.setattr(service_type, "authenticate", refuse_login)
    options = yaml.safe_load((ROOT / case.tag / "config.yaml").read_text())
    options.update(session_file=str(tmp_path / "session.json"), profile_api_key="unused", api_key="unused")
    ctx = click.Context(click.Command("dl"), obj=SimpleNamespace(config=options, cdm=None))
    ctx.params.update(no_proxy=True, profile="anonymous")
    service: Any = instantiate_service(ctx, service_type, case.title, {})

    titles = list(service.get_titles())

    assert [title.id for title in titles] == case.titles
    assert sent, "the listing made no request"
    for request in sent:
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
