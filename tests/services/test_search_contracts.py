"""Cross-adapter contract: every SearchResult.id must open cleanly in get_titles()."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import click
import pytest
import requests
import yaml
from downstream.downloader.core.api.service_options import instantiate_service
from downstream.downloader.core.config import config
from downstream.downloader.core.service import Service

ROOT = Path(__file__).resolve().parents[2] / "downstream" / "services"


class _CatalogueReached(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.url = url


def _json_response(payload: object, *, status: int = 200, url: str = "https://example.invalid/") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.url = url
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode("utf-8")
    return response


def _html_response(body: str, *, status: int = 200, url: str = "https://example.invalid/") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.url = url
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response._content = body.encode("utf-8")
    return response


def _prepare_amzn(service: Any) -> None:
    service.endpoints = {
        "search": "https://www.primevideo.com/search",
        "details": "https://www.primevideo.com/gp/video/api/getDetailWidgets",
    }
    service._paired_authentication = False


def _prepare_atvp(service: Any) -> None:
    service.api_base = "https://tv.apple.com/api/uts/v3"
    service.api_params = {
        "caller": "web",
        "locale": "en-AU",
        "pfm": "web",
        "sf": "143460",
        "utscf": "OjAAAAE",
        "v": "72",
    }
    service._developer_token = "synthetic-dev-token"
    service._user_token = "synthetic-user-token"


def _prepare_dsnp(service: Any) -> None:
    service._auth = SimpleNamespace(headers=lambda **extra: {"Authorization": "Bearer synthetic", **extra})


def _prepare_hmax(service: Any) -> None:
    service._api_headers = {"Authorization": "Bearer synthetic"}
    service._paired = False


def _prepare_nf(service: Any) -> None:
    service.session.cookies.set("NetflixId", "synthetic-id", domain=".netflix.com")
    service.session.cookies.set("SecureNetflixId", "synthetic-secure", domain=".netflix.com")


def _prepare_stan(service: Any) -> None:
    service._endpoints = {
        "search": {"v12": "https://api.stan.com.au/search/v12"},
        "cat": {"v12": "https://api.stan.com.au/cat/v12"},
    }


def _prepare_noop(service: Any) -> None:
    del service


@dataclass(frozen=True)
class SearchContractCase:
    tag: str
    query: str
    expected_ids: tuple[str, ...]
    prepare: Callable[[Any], None]
    respond: Callable[[requests.PreparedRequest], requests.Response]
    case_id: str | None = None


def _amzn_respond(request: requests.PreparedRequest) -> requests.Response:
    html = """
    <article data-testid="card" data-card-title="Valid Show" data-card-entity-type="TV Show">
      <a href="/detail/0ABCDEFGHIJ1234567890ABCD">Valid Show</a>
    </article>
    <article data-testid="card" data-card-title="Bad Route" data-card-entity-type="TV Show">
      <a href="/collection/not-a-title">Bad Route</a>
    </article>
    """
    return _html_response(html, url=request.url or "https://www.primevideo.com/search")


def _atvp_search_respond(request: requests.PreparedRequest) -> requests.Response:
    url = request.url or ""
    if "/search" in url:
        return _json_response(
            {
                "data": {
                    "canvas": {
                        "shelves": [
                            {
                                "items": [
                                    {
                                        "type": "Show",
                                        "id": "umc.cmc.validshow123",
                                        "title": "Valid Show",
                                        "url": "https://tv.apple.com/au/show/valid-show/umc.cmc.validshow123",
                                    },
                                    {
                                        "type": "Show",
                                        "id": "umc.collection.notopenable",
                                        "title": "Bad Collection",
                                        "url": "https://tv.apple.com/au/collection/umc.collection.notopenable",
                                    },
                                ]
                            }
                        ]
                    }
                }
            },
            url=url,
        )
    return _json_response(
        {
            "data": {
                "playables": {
                    "p1": {
                        "canonicalId": "umc.cmc.validshow123",
                        "isEntitledToPlay": True,
                        "isPlayable": True,
                        "entitlementReason": "Subscription",
                        "assets": {"hlsUrl": "https://cdn.example/master.m3u8"},
                    }
                }
            }
        },
        url=url,
    )


def _atvp_purchases_respond(request: requests.PreparedRequest) -> requests.Response:
    url = request.url or ""
    if "/purchases" in url:
        if "types=movies" in url:
            return _json_response(
                {
                    "data": [
                        {"id": "1001", "attributes": {"name": "Owned Movie"}},
                        {"id": "1002", "attributes": {"name": "Non-Canonical Item"}},
                    ],
                    "meta": {"total": 2},
                },
                url=url,
            )
        return _json_response({"data": [], "meta": {"total": 0}}, url=url)
    return _json_response(
        {
            "data": {
                "content": {
                    "1001": {
                        "id": "umc.cmc.ownedmovie123",
                        "url": "https://tv.apple.com/au/movie/owned-movie/umc.cmc.ownedmovie123",
                    },
                    "1002": {
                        "id": "umc.bundle.notopenable",
                        "url": "https://tv.apple.com/au/bundle/umc.bundle.notopenable",
                    },
                }
            }
        },
        url=url,
    )


def _aubc_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "results": {
                "items": [
                    {
                        "_entity": "show",
                        "title": "Bluey",
                        "_links": {"deeplink": {"href": "/show/bluey"}},
                    },
                    {
                        "_entity": "show",
                        "title": "Unopenable Collection",
                        "_links": {"deeplink": {"href": "/collection/kids"}},
                    },
                ]
            }
        },
        url=request.url or "",
    )


def _binge_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "categories": {"all": ["12345", "bad/id"]},
            "metadata": {
                "12345": {"Id": "12345", "Type": "Show", "Title": "Valid Show"},
                "bad/id": {"Id": "bad/id", "Type": "Show", "Title": "Bad Show"},
            },
        },
        url=request.url or "",
    )


def _dsnp_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "data": {
                "page": {
                    "containers": [
                        {
                            "items": [
                                {
                                    "visuals": {"title": "Valid Show"},
                                    "actions": [{"pageId": "entity-11111111-2222-3333-4444-555555555555"}],
                                },
                                {
                                    "visuals": {"title": "Collection"},
                                    "actions": [{"pageId": "collection-not-an-entity"}],
                                },
                            ]
                        }
                    ]
                }
            }
        },
        url=request.url or "",
    )


def _hayu_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "success": True,
            "statusCode": 200,
            "shows": {
                "items": [
                    {"id": "29518376363", "title": "Below Deck"},
                    {"id": "not-a-numeric-id", "title": "Bad Show Slug"},
                    {"id": "season/123", "title": "Season Path Injection"},
                ]
            },
        },
        url=request.url or "",
    )


def _hmax_respond(request: requests.PreparedRequest) -> requests.Response:
    url = request.url or ""
    if "collections" not in url:
        return _json_response(
            {
                "included": [
                    {
                        "type": "collection",
                        "id": "col-results",
                        "attributes": {"alias": "search-page-rail-results"},
                    }
                ]
            },
            url=url,
        )
    return _json_response(
        {
            "data": {
                "relationships": {
                    "items": {
                        "data": [
                            {"type": "collectionItem", "id": "ci-1"},
                            {"type": "collectionItem", "id": "ci-2"},
                        ]
                    }
                }
            },
            "included": [
                {
                    "type": "collectionItem",
                    "id": "ci-1",
                    "relationships": {"show": {"data": {"type": "show", "id": "11111111-2222-3333-4444-555555555555"}}},
                },
                {
                    "type": "collectionItem",
                    "id": "ci-2",
                    "relationships": {"show": {"data": {"type": "show", "id": "22222222-2222-3333-4444-555555555555"}}},
                },
                {
                    "type": "show",
                    "id": "11111111-2222-3333-4444-555555555555",
                    "attributes": {"name": "Valid Show"},
                    "relationships": {"routes": {"data": [{"type": "route", "id": "r-1"}]}},
                },
                {
                    "type": "show",
                    "id": "22222222-2222-3333-4444-555555555555",
                    "attributes": {"name": "Bad Route Show"},
                    "relationships": {"routes": {"data": [{"type": "route", "id": "r-2"}]}},
                },
                {
                    "type": "route",
                    "id": "r-1",
                    "attributes": {"url": "/show/11111111-2222-3333-4444-555555555555"},
                },
                {
                    "type": "route",
                    "id": "r-2",
                    "attributes": {"url": "/collection/not-openable"},
                },
            ],
        },
        url=url,
    )


def _nf_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "data": {
                "page": {
                    "sections": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "PinotGallerySection",
                                    "entities": {
                                        "edges": [
                                            {
                                                "node": {
                                                    "displayString": "Valid Show",
                                                    "unifiedEntity": {"__typename": "Show", "videoId": 80057281},
                                                }
                                            },
                                            {
                                                "node": {
                                                    "displayString": "Invalid Video ID",
                                                    "unifiedEntity": {"__typename": "Show", "videoId": -1},
                                                }
                                            },
                                        ]
                                    },
                                }
                            }
                        ]
                    }
                }
            }
        },
        url=request.url or "",
    )


def _nine_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "results": [
                {
                    "title": "Search results",
                    "items": [
                        {"type": "tv-series", "name": "Valid Show", "slug": "valid-show"},
                        {"type": "tv-series", "name": "Bad Slug", "slug": "bad/slug"},
                    ],
                }
            ]
        },
        url=request.url or "",
    )


def _pmtp_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "terms": [
                {"term_type": "show", "title": "Valid Show", "path": "/shows/valid-show/"},
                {"term_type": "show", "title": "Collection", "path": "/collections/sci-fi/"},
            ]
        },
        url=request.url or "",
    )


def _sbs_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "items": [
                {"entityType": "TV_SERIES", "title": "Valid Series", "slug": "valid-series"},
                {"entityType": "TV_SERIES", "title": "Bad Slug", "slug": "bad/slug"},
            ],
            "meta": {},
        },
        url=request.url or "",
    )


def _seven_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        [
            {
                "type": "Show",
                "contentLink": {"url": "/valid-show"},
                "image": {"altTag": "Valid Show", "url": "https://images.7plus.com.au/valid.jpg"},
            },
            {
                "type": "Collection",
                "contentLink": {"url": "/"},
                "image": {"altTag": "Homepage", "url": "https://images.7plus.com.au/bad.jpg"},
            },
        ],
        url=request.url or "",
    )


def _stan_respond(request: requests.PreparedRequest) -> requests.Response:
    return _json_response(
        {
            "entries": [
                {"id": "123456", "title": "Valid Show", "programType": "series"},
                {"id": "collection-42", "title": "Collection", "programType": "collection"},
            ]
        },
        url=request.url or "",
    )


def _ten_respond(request: requests.PreparedRequest) -> requests.Response:
    url = request.url or ""
    path = urlsplit(url).path
    if path == "/api/v3/web/search":
        return _json_response(
            {
                "title": "Recommended For You",
                "items": [
                    {
                        "urlCode": "sh190320val",
                        "title": "Valid Show",
                        "contentType": "shows",
                        "link": {"href": "/show/valid-show/sh190320val", "type": "Internal"},
                    },
                    {
                        "urlCode": "mv260825val",
                        "title": "Valid Movie",
                        "contentType": "movie",
                        "link": {"href": "/movie/valid-movie/mv260825val", "type": "Internal"},
                    },
                    {
                        "urlCode": "nws123",
                        "title": "Bad Route",
                        "contentType": "news",
                        "link": {"href": "/news/live/stream", "type": "Internal"},
                    },
                    {
                        "urlCode": "ch123",
                        "title": "Live Channel",
                        "contentType": "channel",
                        "link": {"href": "/live/moviesphere", "type": "Internal"},
                    },
                ],
                "pagination": {
                    "pageNumber": 1,
                    "pageSize": 24,
                    "hasMore": False,
                    "totalResults": 4,
                    "pageItemCount": 4,
                    "totalPages": 1,
                },
            },
            url=url,
        )
    return _html_response("<html></html>", status=404, url=url)


def _ten_punctuation_query_respond(request: requests.PreparedRequest) -> requests.Response:
    url = request.url or ""
    return _json_response(
        {
            "title": "Recommended For You",
            "items": [
                {
                    "urlCode": "sh190320val",
                    "title": "Valid Show",
                    "contentType": "shows",
                    "link": {"href": "/show/valid-show/sh190320val", "type": "Internal"},
                }
            ],
        },
        url=url,
    )


SEARCH_CASES: tuple[SearchContractCase, ...] = (
    SearchContractCase("AMZN", "valid show", ("0ABCDEFGHIJ1234567890ABCD",), _prepare_amzn, _amzn_respond),
    SearchContractCase("ATVP", "valid show", ("umc.cmc.validshow123",), _prepare_atvp, _atvp_search_respond),
    SearchContractCase(
        "ATVP",
        "purchases",
        ("umc.cmc.ownedmovie123",),
        _prepare_atvp,
        _atvp_purchases_respond,
        case_id="ATVP-purchases",
    ),
    SearchContractCase("AUBC", "bluey", ("https://iview.abc.net.au/show/bluey",), _prepare_noop, _aubc_respond),
    SearchContractCase("BINGE", "valid show", ("12345",), _prepare_noop, _binge_respond),
    SearchContractCase(
        "DSNP",
        "valid show",
        ("11111111-2222-3333-4444-555555555555",),
        _prepare_dsnp,
        _dsnp_respond,
    ),
    SearchContractCase("HAYU", "below deck", ("https://www.hayu.com/show/29518376363",), _prepare_noop, _hayu_respond),
    SearchContractCase(
        "HMAX",
        "valid show",
        ("https://www.hbomax.com/show/11111111-2222-3333-4444-555555555555",),
        _prepare_hmax,
        _hmax_respond,
    ),
    SearchContractCase("NF", "valid show", ("80057281",), _prepare_nf, _nf_respond),
    SearchContractCase("NINE", "valid show", ("https://www.9now.com.au/valid-show",), _prepare_noop, _nine_respond),
    SearchContractCase(
        "PMTP",
        "valid show",
        ("https://www.intl.paramountplus.com/shows/valid-show/",),
        _prepare_noop,
        _pmtp_respond,
    ),
    SearchContractCase(
        "SBS",
        "valid series",
        ("https://www.sbs.com.au/ondemand/tv-series/valid-series",),
        _prepare_noop,
        _sbs_respond,
    ),
    SearchContractCase("SEVEN", "valid show", ("https://7plus.com.au/valid-show",), _prepare_noop, _seven_respond),
    SearchContractCase("STAN", "valid show", ("123456",), _prepare_stan, _stan_respond),
    SearchContractCase(
        "TEN",
        "valid show",
        ("https://10.com.au/show/valid-show/sh190320val", "https://10.com.au/movie/valid-movie/mv260825val"),
        _prepare_noop,
        _ten_respond,
    ),
    SearchContractCase(
        "TEN",
        "!!!",
        (),
        _prepare_noop,
        _ten_punctuation_query_respond,
        case_id="TEN-punctuation-query",
    ),
)


def test_inventory_covers_installed_adapters() -> None:
    installed = {path.parent.name for path in ROOT.glob("*/__init__.py") if path.parent.name.isupper()}
    covered = {case.tag for case in SEARCH_CASES}
    assert installed == covered


@pytest.fixture
def build_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider_requests: list[str]
) -> Iterator[Callable[[str, str], Any]]:
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(Service, "get_session", staticmethod(requests.Session))

    def build(tag: str, title: str) -> Any:
        options = yaml.safe_load((ROOT / tag / "config.yaml").read_text())
        options.update(session_file=str(tmp_path / "session.json"))
        if tag == "AUBC":
            options["profile_api_key"] = "synthetic"
        if tag == "SBS":
            options["auth_api_key"] = "synthetic"
            options.setdefault("search_api_key", "synthetic")
        if tag == "SEVEN":
            options["api_key"] = "synthetic"
        service_type = getattr(import_module(f"downstream.services.{tag}"), tag)
        monkeypatch.setattr(service_type, "get_session", staticmethod(requests.Session))
        ctx = click.Context(click.Command("dl"), obj=SimpleNamespace(config=options, cdm=None))
        ctx.params.update(no_proxy=True, profile="contract")
        return instantiate_service(ctx, service_type, title, {})

    yield build
    assert provider_requests == []


@pytest.mark.parametrize("case", SEARCH_CASES, ids=[case.case_id or case.tag for case in SEARCH_CASES])
def test_search_result_ids_open_in_get_titles(
    case: SearchContractCase,
    build_service: Callable[[str, str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    searcher = build_service(case.tag, case.query)
    case.prepare(searcher)
    monkeypatch.setattr(searcher.session, "send", lambda request, **_: case.respond(request))

    results = list(searcher.search())

    assert tuple(result.id for result in results) == case.expected_ids
    for result in results:
        opened = build_service(case.tag, result.id)
        case.prepare(opened)

        def reach_catalogue(request: requests.PreparedRequest, **_: object) -> requests.Response:
            raise _CatalogueReached(request.url or "")

        monkeypatch.setattr(opened.session, "send", reach_catalogue)
        if hasattr(opened, "client") and isinstance(opened.client, requests.Session):
            monkeypatch.setattr(opened.client, "send", reach_catalogue)

        with pytest.raises(_CatalogueReached):
            opened.get_titles()
