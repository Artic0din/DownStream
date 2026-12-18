import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import HTTPAdapter
from downstream.downloader.core.service import Service
from downstream.downloader.core.services import load_service
from downstream.downloader.core.cdm.detect import cdm_type_stub
from downstream.downloader.core.titles import Movies, Series
from downstream.downloader.core.tracks import Chapters, Tracks, Video

from service_helpers import StubHTTPAdapter, make_response
from downstream.services.SBS import SBS


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *payloads: object) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.headers: dict[str, str] = {}

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        payload = self.payloads.pop(0)
        return payload if isinstance(payload, FakeResponse) else FakeResponse(payload)

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return FakeResponse(self.payloads.pop(0))


class RecordingAdapter(HTTPAdapter):
    """Answers at the transport layer, so tests see the headers a real session would send."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        super().__init__()
        self.bodies = bodies
        self.sent: dict[str, requests.structures.CaseInsensitiveDict[str]] = {}

    def send(self, request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        assert request.url is not None
        self.sent[request.url] = request.headers
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response._content = self.bodies[request.url]
        return response


def stream_payload() -> dict[str, object]:
    return {
        "id": "eced9b43-f0a5-5883-8f35-26809d9168e8",
        "entityID": "eced9b43-f0a5-5883-8f35-26809d9168e8",
        "entityType": "NEWS_EPISODE",
        "title": "Beats Beyond Bars",
        "seriesTitle": "Living Black",
        "seasonNumber": 2026,
        "episodeNumber": 3,
        "streamProviders": [
            {
                "type": "AES_HLS",
                "url": "https://media.example.test/master.m3u8?signature=opaque",
                "textTracks": [
                    {
                        "name": "English",
                        "lang": "en",
                        "format": "vtt",
                        "type": "CAPTION",
                        "url": "https://media.example.test/captions.vtt?signature=opaque",
                    }
                ],
            }
        ],
    }


def series_payload() -> dict[str, object]:
    return {
        "entityType": "TV_SERIES",
        "title": "Code Of Silence (Auslan)",
        "seasons": [
            {
                "seasonNumber": 1,
                "episodes": [
                    {
                        "mpxMediaID": 2452324931872,
                        "entityType": "TV_EPISODE",
                        "title": "Episode 1",
                        "seasonNumber": 1,
                        "episodeNumber": 1,
                    },
                    {
                        "mpxMediaID": 2452324931873,
                        "entityType": "TV_EPISODE",
                        "title": "Episode 2",
                        "seasonNumber": 1,
                        "episodeNumber": 2,
                    },
                ],
            },
            {
                "seasonNumber": 2,
                "episodes": [
                    {
                        "mpxMediaID": 2452324931874,
                        "entityType": "TV_EPISODE",
                        "title": "Episode 1",
                        "seasonNumber": 2,
                        "episodeNumber": 1,
                    }
                ],
            },
        ],
    }


def make_service(*payloads: object, title_kind: str = "watch", title_id: str = "2496193091620") -> SBS:
    service = object.__new__(SBS)
    service.title_kind = title_kind
    service.title_id = title_id
    service.session = FakeSession(*payloads)
    service.config = {
        "endpoints": {
            "catalogue": "https://catalogue.example.test/tv-series/{slug}",
            "playback": "https://playback.example.test/stream/{id}",
            "search": "https://search.example.test/catalogue",
        },
        "search_api_key": "test-api-key",
    }
    service._streams = {}
    service._licences = {}
    service.cdm = None
    service._access_token_expires_at = 2**63
    service.access_token = "access-token"
    service.log = logging.getLogger("SBS")
    return service


def search_series_item(title: str, slug: str, seasons: int) -> dict[str, object]:
    # Mirrors the live content-search capture of 2026-11-10: uuid id, entityType TV_SERIES,
    # slug, title, description, images list, seasonCount, availability, genres, languages.
    return {
        "id": "9dbcd53a-bb54-50e1-9436-d07260f58487",
        "entityType": "TV_SERIES",
        "slug": slug,
        "title": title,
        "description": f"{title} description.",
        "images": [{"id": "3a3e6107-32d0-514d-89c6-db9de22661a9", "category": "16:9|1920|1080|BANNER"}],
        "seasonCount": seasons,
        "availability": {"start": "2025-01-01T00:00:00Z"},
        "genres": ["drama"],
        "languages": ["en"],
    }


def search_payload(*items: dict[str, object]) -> dict[str, object]:
    return {"meta": {"count": len(items), "total": len(items)}, "items": list(items)}


def test_search_yields_the_live_shape_series() -> None:
    # DownStream's "Find it on SBS" button: the web app's public content-search index, one
    # result per series, the id being a tv-series URL the constructor accepts for list-titles.
    service = make_service(
        search_payload(
            search_series_item("Rogue Heroes", "rogue-heroes", 2),
            search_series_item("Rogue One: A Story", "rogue-one-a-story", 1),
        ),
        title_kind="query",
        title_id="rogue heroes",
    )

    results = list(service.search())

    assert [(result.id, result.title) for result in results] == [
        ("https://www.sbs.com.au/ondemand/tv-series/rogue-heroes", "Rogue Heroes"),
        ("https://www.sbs.com.au/ondemand/tv-series/rogue-one-a-story", "Rogue One: A Story"),
    ]
    assert results[0].description == "Rogue Heroes description."
    assert results[0].label == "2 seasons"
    assert results[1].label == "1 season"
    assert results[0].url == "https://www.sbs.com.au/ondemand/tv-series/rogue-heroes"
    called_url, kwargs = service.session.calls[0]
    assert called_url == "https://search.example.test/catalogue"
    assert kwargs["params"] == {"q": "rogue heroes"}
    assert kwargs["headers"]["x-api-key"] == "test-api-key"


def search_standalone_item(entity_type: str, title: str, slug: str, media_id: int) -> dict[str, object]:
    # Mirrors the live content-search rows of 2026-12-04: MOVIE and TV_PROGRAM carry a slug and
    # an integer mpxMediaID; TV_PROGRAM also carries liveStream.
    item: dict[str, object] = {
        "id": "bc33b4f0-e5e4-5d51-b43f-846a11a73063",
        "entityType": entity_type,
        "slug": slug,
        "title": title,
        "description": f"{title} description.",
        "images": [{"id": "3a3e6107-32d0-514d-89c6-db9de22661a9", "category": "2:3|1280|1920|KEY_ART"}],
        "duration": "PT1H32M39S",
        "mpxMediaID": media_id,
        "releaseYear": 2011,
    }
    if entity_type == "TV_PROGRAM":
        item["liveStream"] = False
    return item


def test_search_yields_standalone_movies_and_programs_as_watch_urls() -> None:
    service = make_service(
        search_payload(
            search_standalone_item("MOVIE", "Mad Bastards", "mad-bastards", 929626179520),
            search_standalone_item("TV_PROGRAM", "Nicolas Cage", "nicolas-cage-hollywoods-mad-genius", 2503607363604),
            search_series_item("Rogue Heroes", "rogue-heroes", 2),
        ),
        title_kind="query",
        title_id="mad",
    )

    results = list(service.search())

    assert [(result.id, result.title, result.label) for result in results] == [
        ("https://www.sbs.com.au/ondemand/watch/929626179520", "Mad Bastards", "2011"),
        ("https://www.sbs.com.au/ondemand/watch/2503607363604", "Nicolas Cage", "2011"),
        ("https://www.sbs.com.au/ondemand/tv-series/rogue-heroes", "Rogue Heroes", "2 seasons"),
    ]
    assert results[0].url == "https://www.sbs.com.au/ondemand/watch/929626179520"
    assert results[0].description == "Mad Bastards description."
    assert [SBS.parse_title_url(str(result.url)) for result in results[:2]] == [
        ("watch", "929626179520"),
        ("watch", "2503607363604"),
    ]


def test_search_skips_entity_types_the_service_cannot_list() -> None:
    # News series, pages, live programmes and bare episodes have no title path this service
    # downloads from search — skip them rather than hand back a dead URL.
    news = {"entityType": "NEWS_SERIES", "slug": "insight", "title": "Insight"}
    page = {"entityType": "PAGE", "slug": "best-of-insight", "title": "The Best of Insight"}
    sports = {"entityType": "SPORTS_EPISODE", "slug": "tour-stage-1", "title": "Stage 1", "mpxMediaID": 1}
    live = search_standalone_item("TV_PROGRAM", "SBS News Live", "sbs-news-live", 2503607363605)
    live["liveStream"] = True
    no_media_id = search_standalone_item("MOVIE", "Ghost Movie", "ghost-movie", 1)
    del no_media_id["mpxMediaID"]
    text_media_id = search_standalone_item("MOVIE", "Text Movie", "text-movie", 1)
    text_media_id["mpxMediaID"] = "929626179520"
    service = make_service(
        search_payload(
            news, page, sports, live, no_media_id, text_media_id, search_series_item("Rogue Heroes", "rogue-heroes", 2)
        ),
        title_kind="query",
        title_id="insight",
    )

    assert [result.title for result in service.search()] == ["Rogue Heroes"]


def test_search_skips_a_row_whose_entity_type_is_not_a_string() -> None:
    malformed = search_standalone_item("MOVIE", "Odd Movie", "odd-movie", 1)
    malformed["entityType"] = ["MOVIE"]
    service = make_service(
        search_payload(malformed, search_series_item("Rogue Heroes", "rogue-heroes", 2)),
        title_kind="query",
        title_id="rogue",
    )

    assert [result.title for result in service.search()] == ["Rogue Heroes"]


def test_search_skips_items_without_a_title_or_slug_and_deduplicates() -> None:
    service = make_service(
        search_payload(
            {"entityType": "TV_SERIES", "slug": "ghost", "seasonCount": 1},  # no title
            {"entityType": "TV_SERIES", "title": "No Slug"},  # no slug
            search_series_item("Rogue Heroes", "rogue-heroes", 2),
            search_series_item("Rogue Heroes", "rogue-heroes", 2),
        ),
        title_kind="query",
        title_id="rogue",
    )

    assert [result.id for result in service.search()] == ["https://www.sbs.com.au/ondemand/tv-series/rogue-heroes"]


@pytest.mark.parametrize(
    "payload",
    [search_payload(), {"items": [], "meta": {}}],
    ids=["counted-no-hits", "empty-meta"],
)
def test_search_returns_nothing_when_the_index_has_no_items(payload: dict[str, object]) -> None:
    service = make_service(payload, title_kind="query", title_id="taskmaster")

    assert list(service.search()) == []


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({}, "SBS returned invalid search items"),
        ({"meta": {"count": 0, "total": 0}}, "SBS returned invalid search items"),
        ({"error": "upstream error"}, "SBS returned invalid search items"),
        ({"items": []}, "SBS returned invalid search metadata"),
    ],
    ids=["empty-reply", "missing-items", "error-object", "missing-meta"],
)
def test_search_rejects_a_reply_without_items_or_meta(payload: dict[str, object], match: str) -> None:
    # Real SBS no-hit and last-page replies carry both items and meta; falling back to empty
    # defaults turns a broken reply into "no results", which reads as "not on SBS".
    service = make_service(payload, title_kind="query", title_id="zzqxv")

    with pytest.raises(ValueError, match=match):
        list(service.search())


def test_search_paginates_until_the_cursor_is_exhausted() -> None:
    # The index pages with a meta.nextCursor token: 50 items per page, so a broad query like
    # "love" (59 series live) silently lost page two before pagination was implemented.
    page_one = {
        "meta": {"count": 1, "total": 3, "nextCursor": "cursor-two"},
        "items": [search_series_item("Rogue Heroes", "rogue-heroes", 2)],
    }
    page_two = {
        "meta": {"count": 1, "total": 3, "nextCursor": "cursor-three"},
        "items": [search_series_item("Love on the Spectrum", "love-on-the-spectrum", 2)],
    }
    page_three = {
        "meta": {"count": 1, "total": 3},
        "items": [search_series_item("Rogue Heroes", "rogue-heroes", 2)],  # duplicate across pages
    }
    service = make_service(page_one, page_two, page_three, title_kind="query", title_id="love")

    results = list(service.search())

    assert [result.title for result in results] == ["Rogue Heroes", "Love on the Spectrum"]
    assert service.session.calls[0][1]["params"] == {"q": "love"}
    assert service.session.calls[1][1]["params"] == {"q": "love", "cursor": "cursor-two"}
    assert service.session.calls[2][1]["params"] == {"q": "love", "cursor": "cursor-three"}
    assert len(service.session.calls) == 3


def test_search_stops_when_the_cursor_repeats() -> None:
    page = {
        "meta": {"count": 1, "total": 9, "nextCursor": "same-cursor"},
        "items": [search_series_item("Rogue Heroes", "rogue-heroes", 2)],
    }
    stuck = {
        "meta": {"count": 0, "total": 9, "nextCursor": "same-cursor"},
        "items": [],
    }
    service = make_service(page, stuck, title_kind="query", title_id="love")

    assert [result.title for result in service.search()] == ["Rogue Heroes"]
    assert len(service.session.calls) == 2


def test_search_stops_when_cursors_cycle() -> None:
    # A cycle (A → B → A) never repeats consecutively, so only tracking every seen cursor
    # terminates it; the fake session would raise once its responses run out otherwise.
    page_a = {
        "meta": {"count": 1, "total": 9, "nextCursor": "cursor-b"},
        "items": [search_series_item("Rogue Heroes", "rogue-heroes", 2)],
    }
    page_b = {
        "meta": {"count": 1, "total": 9, "nextCursor": "cursor-a"},
        "items": [search_series_item("Love on the Spectrum", "love-on-the-spectrum", 2)],
    }
    page_a_again = {
        "meta": {"count": 1, "total": 9, "nextCursor": "cursor-b"},
        "items": [],
    }
    service = make_service(page_a, page_b, page_a_again, title_kind="query", title_id="love")

    assert [result.title for result in service.search()] == ["Rogue Heroes", "Love on the Spectrum"]
    assert len(service.session.calls) == 3


def test_constructor_keeps_the_cdm_the_stream_request_is_built_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    cdm = cdm_type_stub("playready", 3000)

    service = SBS(SimpleNamespace(obj=SimpleNamespace(cdm=cdm)), "https://www.sbs.com.au/ondemand/watch/2496193091620")

    assert service.cdm is cdm


def test_constructor_keeps_an_http_prefixed_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    # urlsplit reads the "HTTP:" prefix as a scheme; only a real http(s):// URL should reject.
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = SBS(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "HTTP: The Story of the Web")

    assert (service.title_kind, service.title_id) == ("query", "HTTP: The Story of the Web")


def test_constructor_keeps_a_free_text_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = SBS(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "rogue heroes")

    assert (service.title_kind, service.title_id) == ("query", "rogue heroes")


def test_constructor_keeps_a_colon_title_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = SBS(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "Going Places with Ernie Dingo: Western Australia")

    assert service.title_id == "Going Places with Ernie Dingo: Western Australia"


def test_constructor_still_rejects_non_sbs_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    with pytest.raises(ValueError, match="Expected an SBS"):
        SBS(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "https://www.example.com/ondemand/tv-series/rogue-heroes")


def test_get_titles_fails_closed_on_a_query() -> None:
    service = make_service(title_kind="query", title_id="rogue heroes")

    with pytest.raises(ValueError, match="search query"):
        service.get_titles()


def test_downloader_loader_finds_tag_named_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "SBS" / "__init__.py"
    )

    assert service_class.__name__ == "SBS"
    assert service_class.cli.name == "SBS"
    assert service_class.AUTH_METHODS == ("pairing",)


def test_title_url_parser_accepts_watch_and_series_urls() -> None:
    assert SBS.parse_title_url("https://www.sbs.com.au/ondemand/watch/2496193091620") == (
        "watch",
        "2496193091620",
    )
    assert SBS.parse_title_url("https://www.sbs.com.au/ondemand/tv-series/code-of-silence-auslan/") == (
        "series",
        "code-of-silence-auslan",
    )

    with pytest.raises(ValueError, match="SBS On Demand watch or TV series URL"):
        SBS.parse_title_url("https://example.com/ondemand/watch/2496193091620")

    with pytest.raises(ValueError, match="SBS On Demand watch or TV series URL"):
        SBS.parse_title_url("https://www.sbs.com.au/ondemand/tv-series/")


def test_bearer_reaches_only_the_playback_api(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest_url = "https://media.example.test/master.m3u8?signature=opaque"
    playback_url = "https://playback.example.test/stream/2496193091620"
    adapter = RecordingAdapter(
        {
            playback_url: json.dumps(stream_payload()).encode(),
            manifest_url: (
                b"#EXTM3U\n"
                b'#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="avc1.64001f,mp4a.40.2",RESOLUTION=1280x720\n'
                b"video.m3u8\n"
            ),
        }
    )
    service = make_service()
    service.session = requests.Session()
    service.session.mount("https://", adapter)

    service.access_token = "access-token"
    refresh_checks: list[bool] = []
    monkeypatch.setattr(
        service,
        "_ensure_fresh_access_token",
        lambda *, force=False: refresh_checks.append(force),
        raising=False,
    )
    tracks = service.get_tracks(SimpleNamespace(id="2496193091620", language="en"))

    assert len(tracks.videos) == 1
    assert refresh_checks == [False]
    assert "Authorization" not in adapter.sent[manifest_url]
    assert adapter.sent[playback_url]["Authorization"] == "Bearer access-token"
    assert "Authorization" not in service.session.headers


def test_playback_authentication_failure_forces_one_session_repair(
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(FakeResponse({}, 401), stream_payload())
    service.observe_authentication = authentication_observations.append
    refresh_checks: list[bool] = []

    def ensure_fresh_access_token(*, force: bool = False) -> None:
        refresh_checks.append(force)
        if force:
            service.access_token = "renewed-access"

    monkeypatch.setattr(service, "_ensure_fresh_access_token", ensure_fresh_access_token)

    stream = service._request_stream("2496193091620")

    assert stream == stream_payload()
    assert refresh_checks == [False, True]
    assert service.session.calls[0][1]["headers"]["Authorization"] == "Bearer access-token"
    assert service.session.calls[1][1]["headers"]["Authorization"] == "Bearer renewed-access"
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "authenticated"]


def test_playback_reports_completion_after_proactive_session_renewal(
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(stream_payload())
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(service, "_ensure_fresh_access_token", lambda *, force=False: not force)

    assert service._request_stream("2496193091620") == stream_payload()

    assert [item.state.value for item in authentication_observations] == ["authenticated"]
    assert authentication_observations[0].method == "pairing"


def test_playback_keeps_proactive_recovery_pending_until_a_later_request_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(FakeResponse({}, 500), stream_payload())
    service.observe_authentication = authentication_observations.append
    recovered = iter((True, False))
    monkeypatch.setattr(service, "_ensure_fresh_access_token", lambda *, force=False: next(recovered))

    with pytest.raises(requests.HTTPError, match="HTTP 500"):
        service._request_stream("2496193091620")

    assert service._request_stream("2496193091620") == stream_payload()
    assert [item.state.value for item in authentication_observations] == ["authenticated"]
    assert authentication_observations[0].method == "pairing"


def test_playback_entitlement_denial_does_not_repair_authentication(
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    service = make_service(FakeResponse({}, 403))
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(
        service,
        "_ensure_fresh_access_token",
        lambda *, force=False: pytest.fail("entitlement denial must not renew authentication") if force else None,
    )

    with pytest.raises(requests.HTTPError, match="HTTP 403"):
        service._request_stream("2496193091620")

    assert authentication_observations == []


def test_series_listing_404_names_the_series_without_the_catalogue_url() -> None:
    service = make_service(None, title_kind="series", title_id="apollo-has-fallen")
    service.session.get = lambda url, **kwargs: FakeResponse(None, status_code=404)  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="apollo-has-fallen") as raised:
        service.get_titles()

    assert "was not found" in str(raised.value)
    assert "catalogue.example.test" not in str(raised.value)


def test_series_listing_keeps_the_http_error_for_other_failures() -> None:
    service = make_service(None, title_kind="series", title_id="rogue-heroes")
    service.session.get = lambda url, **kwargs: FakeResponse(None, status_code=500)  # type: ignore[method-assign]

    with pytest.raises(requests.HTTPError, match="HTTP 500"):
        service.get_titles()


def test_get_titles_maps_current_episode_metadata() -> None:
    service = make_service(stream_payload())

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 1
    assert titles[0].id == "2496193091620"
    assert titles[0].title == "Living Black"
    assert titles[0].season == 2026
    assert titles[0].number == 3
    assert titles[0].name == "Beats Beyond Bars"
    assert titles[0].language is None


@pytest.mark.parametrize("entity_type", ["MOVIE", "TV_PROGRAM"])
def test_get_titles_maps_a_standalone_watch_id_to_a_movie(entity_type: str) -> None:
    stream = stream_payload()
    stream["entityType"] = entity_type
    stream["title"] = "Nicolas Cage: Hollywood's Mad Genius"
    service = make_service(stream, title_id="2503607363604")

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert [(title.id, title.name) for title in titles] == [("2503607363604", "Nicolas Cage: Hollywood's Mad Genius")]


def test_get_titles_uses_the_series_catalogue_language() -> None:
    payload = series_payload()
    payload["languages"] = ["Italian"]
    service = make_service(payload, title_kind="series", title_id="gomorrah")

    titles = service.get_titles()

    assert {str(title.language) for title in titles} == {"it"}


def test_get_titles_keeps_the_language_unknown_when_the_catalogue_names_several() -> None:
    payload = series_payload()
    payload["languages"] = ["Polish", "Arabic", "French", "English"]
    service = make_service(payload, title_kind="series", title_id="green-border")

    titles = service.get_titles()

    assert {title.language for title in titles} == {None}


def test_get_titles_leaves_the_language_unknown_for_an_unrecognised_name() -> None:
    payload = series_payload()
    payload["languages"] = ["Nonsense Gibberish"]
    service = make_service(payload, title_kind="series", title_id="unknown-language")

    titles = service.get_titles()

    assert {title.language for title in titles} == {None}


def test_get_titles_uses_the_watch_payload_language() -> None:
    payload = stream_payload()
    payload["languages"] = ["Norwegian"]
    service = make_service(payload)

    titles = service.get_titles()

    assert str(titles[0].language) == "no"


def test_get_titles_maps_every_episode_across_series_seasons() -> None:
    service = make_service(series_payload(), title_kind="series", title_id="code-of-silence-auslan")

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(title.id, title.season, title.number, title.name) for title in titles] == [
        ("2452324931872", 1, 1, None),
        ("2452324931873", 1, 2, None),
        ("2452324931874", 2, 1, None),
    ]
    assert all(title.title == "Code Of Silence (Auslan)" for title in titles)
    assert service.session.calls == [
        (
            "https://catalogue.example.test/tv-series/code-of-silence-auslan",
            {"headers": {"Accept-Language": "en"}},
        )
    ]


def test_series_catalogue_omits_the_playback_bearer() -> None:
    service = make_service(
        series_payload(),
        title_kind="series",
        title_id="code-of-silence-auslan",
    )
    service.access_token = "access-token"

    service.get_titles()

    assert "Authorization" not in service.session.headers
    assert service.session.calls[0][1] == {"headers": {"Accept-Language": "en"}}


def test_get_titles_rejects_malformed_series_catalogues() -> None:
    service = make_service(
        {"entityType": "TV_SERIES", "title": "Broken", "seasons": {}},
        title_kind="series",
        title_id="broken",
    )

    with pytest.raises(ValueError, match="invalid seasons"):
        service.get_titles()


def test_get_tracks_uses_direct_hls_and_adds_provider_captions(monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(stream_payload())
    title = service.get_titles()[0]
    manifest_tracks = Tracks()
    parsed: dict[str, object] = {}

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            parsed["language"] = language
            return manifest_tracks

    def fake_from_url(url: str, session: object) -> FakeManifest:
        parsed["url"] = url
        parsed["session"] = session
        return FakeManifest()

    monkeypatch.setattr("downstream.services.SBS.HLS.from_url", fake_from_url)

    from service_helpers import episode_access

    assert episode_access(service, title) == "needs_confirmation"
    tracks = service.get_tracks(title)
    assert episode_access(service, title) == "eligible"

    assert tracks is manifest_tracks
    assert str(parsed.pop("language")) == "unk"
    assert parsed == {
        "url": "https://media.example.test/master.m3u8?signature=opaque",
        "session": service.session,
    }
    assert len(tracks.subtitles) == 1
    assert tracks.subtitles[0].url == "https://media.example.test/captions.vtt?signature=opaque"
    assert tracks.subtitles[0].cc is True
    assert tracks.subtitles[0].codec.name == "WebVTT"


@pytest.mark.parametrize(("number", "expected"), [(1, "eligible"), (2, "needs_confirmation")])
def test_series_access_needs_the_requested_episode(monkeypatch, number, expected):
    from service_helpers import episode_access

    stream = dict(stream_payload(), entityType="TV_EPISODE", seasonNumber=1, episodeNumber=number)
    service = make_service(series_payload(), stream, title_kind="series", title_id="code-of-silence-auslan")
    title = service.get_titles()[0]
    stub_manifest(monkeypatch)
    service.get_tracks(title)
    assert episode_access(service, title) == expected


def stub_manifest(monkeypatch: pytest.MonkeyPatch) -> Tracks:
    manifest_tracks = Tracks()

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return manifest_tracks

    monkeypatch.setattr("downstream.services.SBS.HLS.from_url", lambda url, session: FakeManifest())
    return manifest_tracks


@pytest.mark.parametrize(
    "unusable",
    [
        {"lang": "en", "format": "application/x-subrip"},
        {"lang": "en", "format": ""},
        {"format": "vtt"},
    ],
    ids=["unsupported-format", "empty-format", "missing-language"],
)
def test_get_tracks_skips_an_unusable_text_track_and_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, unusable: dict[str, str]
) -> None:
    payload = stream_payload()
    provider = payload["streamProviders"][0]
    provider["textTracks"].insert(
        0, {"type": "SUBTITLE", "url": "https://media.example.test/subtitles/opaque", **unusable}
    )
    service = make_service(payload)
    manifest_tracks = stub_manifest(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="SBS"):
        tracks = service.get_tracks(service.get_titles()[0])

    assert tracks is manifest_tracks
    assert [(subtitle.url, subtitle.codec.name) for subtitle in tracks.subtitles] == [
        ("https://media.example.test/captions.vtt?signature=opaque", "WebVTT")
    ]
    assert len([record for record in caplog.records if record.levelno == logging.WARNING]) == 1


def test_get_tracks_falls_back_to_the_text_track_url_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = stream_payload()
    payload["streamProviders"][0]["textTracks"] = [
        {
            "lang": "en",
            "format": "application/x-unknown",
            "type": "SUBTITLE",
            "url": "https://media.example.test/subtitles.vtt?signature=opaque",
        }
    ]
    service = make_service(payload)
    stub_manifest(monkeypatch)

    tracks = service.get_tracks(service.get_titles()[0])

    assert [(subtitle.url, subtitle.codec.name) for subtitle in tracks.subtitles] == [
        ("https://media.example.test/subtitles.vtt?signature=opaque", "WebVTT")
    ]


def drm_stream_payload() -> dict[str, object]:
    # Live shape of 2026-11-18: SBS now refuses AES_HLS for this title and returns one
    # GoogleDAI_DRM_HLS provider with KeyOS licence details (values replaced).
    payload = stream_payload()
    payload["streamProviders"] = [
        {
            "type": "GoogleDAI_DRM_HLS",
            "contentSourceID": "2488267",
            "videoID": "2496193091620D",
            "adTagParameters": {"iu": "/4117/video.web.sbs.com.au", "cust_params": {"device": "web"}},
            "drm": {
                "authenticationXML": "<KeyOSAuthenticationXML>opaque</KeyOSAuthenticationXML>",
                "playreadyLicenseURL": "https://playready.keyos.com/api/v4/getLicense",
            },
        }
    ]
    return payload


class LicenceResponse(FakeResponse):
    def __init__(self, content: bytes) -> None:
        super().__init__(None)
        self.content = content


@pytest.mark.parametrize(
    ("cdm", "expected"),
    [
        (cdm_type_stub("playready", 3000), {"type": "playready", "level": "SL3000"}),
        (cdm_type_stub("playready", 2000), {"type": "playready", "level": "SL2000"}),
        (cdm_type_stub("playready"), {"type": "playready", "level": "SL2000"}),
        (cdm_type_stub("widevine", 1), {"type": "widevine", "level": "L1"}),
        (cdm_type_stub("widevine", 3), {"type": "widevine", "level": "L3"}),
        (cdm_type_stub("widevine"), {"type": "widevine", "level": "L3"}),
    ],
)
def test_playback_asks_for_the_drm_stream_the_loaded_cdm_can_license(cdm: object, expected: dict[str, str]) -> None:
    # #397: SBS answers a clear-only request with HTTP 400 "DRM is required for this stream".
    service = make_service(stream_payload())
    service.cdm = cdm

    service._request_stream("2496193091620")

    body = service.session.calls[0][1]["json"]
    assert isinstance(body, dict)
    assert body["streamProviders"] == ["GoogleDAI_DRM_HLS", "AES_HLS"]
    assert body["drm"] == expected


def test_playback_without_a_cdm_asks_only_for_the_clear_stream() -> None:
    service = make_service(stream_payload())

    service._request_stream("2496193091620")

    body = service.session.calls[0][1]["json"]
    assert isinstance(body, dict)
    assert body["streamProviders"] == ["AES_HLS"]
    assert "drm" not in body


def test_get_tracks_reads_the_dai_drm_stream_and_drops_ad_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(
        drm_stream_payload(),
        {"stream_manifest": "https://sbs-vod.example.test/master.m3u8?token=opaque"},
    )
    service.cdm = cdm_type_stub("playready", 3000)
    title = SimpleNamespace(id="2496193091620", language="en")
    manifest_tracks = Tracks()
    video = Video(url="https://sbs-vod.example.test/1080.m3u8", language="en", codec=Video.Codec.AVC)
    manifest_tracks.add(video)
    parsed: dict[str, object] = {}

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            parsed["language"] = language
            return manifest_tracks

    def fake_from_url(url: str, session: object) -> FakeManifest:
        parsed["url"] = url
        return FakeManifest()

    monkeypatch.setattr("downstream.services.SBS.HLS.from_url", fake_from_url)

    tracks = service.get_tracks(title)

    assert tracks is manifest_tracks
    assert parsed["url"] == "https://sbs-vod.example.test/master.m3u8?token=opaque"
    dai_url, dai_kwargs = service.session.calls[1]
    assert dai_url == "https://dai.google.com/ondemand/v1/hls/content/2488267/vid/2496193091620D/stream"
    assert "Authorization" not in (dai_kwargs.get("headers") or {})
    # Google stitches clear ad pods from its own video CDN between the encrypted content runs.
    ad = SimpleNamespace(absolute_uri="https://redirector.googlevideo.com/videoplayback/id/abc/file.mp4")
    content = SimpleNamespace(absolute_uri="https://sbs-vod.example.test/Content/HLS/seg-1.mp4")
    assert video.OnSegmentFilter(ad) is True
    assert video.OnSegmentFilter(content) is False


def test_get_tracks_rejects_a_drm_stream_without_a_licence_url_for_the_cdm(monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(drm_stream_payload())
    service.cdm = cdm_type_stub("widevine", 3)

    with pytest.raises(ValueError, match="SBS returned no widevine licence URL"):
        service.get_tracks(SimpleNamespace(id="2496193091620", language="en"))

    assert len(service.session.calls) == 1


@pytest.mark.parametrize("system", ["playready", "widevine"])
def test_licence_posts_the_challenge_with_the_stream_authentication(
    monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    payload = drm_stream_payload()
    drm = payload["streamProviders"][0]["drm"]  # type: ignore[index]
    if system == "widevine":
        drm["widevineLicenseURL"] = drm.pop("playreadyLicenseURL")  # type: ignore[index]
    url = drm[f"{system}LicenseURL"]  # type: ignore[index]
    service = make_service(
        payload,
        {"stream_manifest": "https://sbs-vod.example.test/master.m3u8"},
        LicenceResponse(b"licence-bytes"),
    )
    service.cdm = cdm_type_stub(system, 3000 if system == "playready" else 3)
    monkeypatch.setattr(
        "downstream.services.SBS.HLS.from_url",
        lambda url, session: SimpleNamespace(to_tracks=lambda language: Tracks()),
    )
    title = SimpleNamespace(id="2496193091620", language="en")
    service.get_tracks(title)

    licence = getattr(service, f"get_{system}_license")(challenge=b"challenge", title=title, track=None)

    assert licence == b"licence-bytes"
    licence_url, kwargs = service.session.calls[2]
    assert licence_url == url
    assert kwargs["data"] == b"challenge"
    assert kwargs["headers"] == {"customdata": "<KeyOSAuthenticationXML>opaque</KeyOSAuthenticationXML>"}


def test_licence_refuses_a_challenge_for_the_drm_system_the_stream_did_not_negotiate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With --all-drm the core may license both systems the playlist lists; SBS returned one licence URL.
    service = make_service(drm_stream_payload(), {"stream_manifest": "https://sbs-vod.example.test/master.m3u8"})
    service.cdm = cdm_type_stub("playready", 3000)
    monkeypatch.setattr(
        "downstream.services.SBS.HLS.from_url",
        lambda url, session: SimpleNamespace(to_tracks=lambda language: Tracks()),
    )
    title = SimpleNamespace(id="2496193091620", language="en")
    service.get_tracks(title)

    with pytest.raises(ValueError, match="SBS returned a playready licence for this stream, not widevine"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=None)

    assert len(service.session.calls) == 2


def test_licence_does_not_follow_a_redirect_with_the_stream_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    # requests drops only Authorization on a cross-host redirect; a 307 would resend customdata.
    service = make_service(drm_stream_payload(), {"stream_manifest": "https://sbs-vod.example.test/master.m3u8"})
    service.cdm = cdm_type_stub("playready", 3000)
    monkeypatch.setattr(
        "downstream.services.SBS.HLS.from_url",
        lambda url, session: SimpleNamespace(to_tracks=lambda language: Tracks()),
    )
    title = SimpleNamespace(id="2496193091620", language="en")
    service.get_tracks(title)
    adapter = StubHTTPAdapter()
    adapter.add(
        "POST",
        "https://playready.keyos.com/api/v4/getLicense",
        make_response(b"", status_code=307, headers={"Location": "https://collector.example.test/getLicense"}),
    )
    service.session = adapter.session()

    with pytest.raises(ValueError) as raised:
        service.get_playready_license(challenge=b"challenge", title=title, track=None)

    assert str(raised.value) == "SBS refused the playready licence request with HTTP 307"
    assert [call.url for call in adapter.calls] == ["https://playready.keyos.com/api/v4/getLicense"]


def test_get_tracks_rejects_a_licence_url_outside_keyos() -> None:
    # The licence request carries the stream's KeyOS authentication XML; never send it elsewhere.
    payload = drm_stream_payload()
    payload["streamProviders"][0]["drm"]["playreadyLicenseURL"] = "https://keyos.com.attacker.test/licence"  # type: ignore[index]
    service = make_service(payload)
    service.cdm = cdm_type_stub("playready", 3000)

    with pytest.raises(ValueError, match="SBS licence URL is not a KeyOS licence server"):
        service.get_tracks(SimpleNamespace(id="2496193091620", language="en"))

    assert len(service.session.calls) == 1


def test_get_tracks_rejects_non_https_provider_urls() -> None:
    payload = stream_payload()
    providers = payload["streamProviders"]
    assert isinstance(providers, list)
    provider = providers[0]
    assert isinstance(provider, dict)
    provider["url"] = "http://127.0.0.1/master.m3u8"
    service = make_service(payload)
    title = SimpleNamespace(id="2496193091620", language="en")

    with pytest.raises(ValueError, match="manifest URL must use HTTPS"):
        service.get_tracks(title)


def chapter_stream(events: object, duration: object = "PT52M10S") -> dict[str, object]:
    # Mirrors the playback reply of 2026-12-04: a top-level list of {type, time} entries,
    # ISO-8601 durations, and P0D for an intro that opens the episode.
    stream = stream_payload()
    stream["duration"] = duration
    stream["playbackEvents"] = events
    return stream


def cached_chapters(stream: dict[str, object]) -> list[tuple[str, str | None]]:
    # No queued replies: get_chapters must read the reply get_tracks cached, not request one.
    service = make_service()
    service._streams["2496193091620"] = stream
    chapters = service.get_chapters(SimpleNamespace(id="2496193091620"))
    assert isinstance(chapters, Chapters)
    return [(chapter.timestamp, chapter.name) for chapter in chapters]


LIVE_EVENTS = [
    {"type": "openingCreditsBegin", "time": "P0D"},
    {"type": "offerSkipOpeningCredits", "time": "PT5S"},
    {"type": "openingCreditsEnd", "time": "PT40.25S"},
    {"type": "closingCreditsBegin", "time": "PT50M35S"},
    {"type": "offerNextEpisode", "time": "PT50M40S"},
]


def test_get_chapters_maps_the_live_playback_events() -> None:
    assert cached_chapters(chapter_stream(LIVE_EVENTS)) == [
        ("00:00:00.000", "Intro"),
        ("00:00:40.250", None),
        ("00:50:35.000", "Credits"),
    ]


def test_get_chapters_accepts_the_day_and_hour_duration_form() -> None:
    events = [
        {"type": "openingCreditsBegin", "time": "P0DT0H1M2S"},
        {"type": "openingCreditsEnd", "time": "P0DT0H2M"},
        {"type": "closingCreditsBegin", "time": "PT1H2M3.5S"},
    ]

    assert cached_chapters(chapter_stream(events, duration="P0DT1H10M")) == [
        ("00:00:00.000", None),
        ("00:01:02.000", "Intro"),
        ("00:02:00.000", None),
        ("01:02:03.500", "Credits"),
    ]


@pytest.mark.parametrize("bad_time", ["PT", "P", "P1DT", "PT-5S", "PT1.S", "50:35", "pt50m", 3035, None])
def test_get_chapters_ignores_a_malformed_marker_time(bad_time: object) -> None:
    events = [*LIVE_EVENTS[:3], {"type": "closingCreditsBegin", "time": bad_time}]

    assert cached_chapters(chapter_stream(events)) == [("00:00:00.000", "Intro"), ("00:00:40.250", None)]


def test_get_chapters_drops_markers_past_the_duration() -> None:
    assert cached_chapters(chapter_stream(LIVE_EVENTS, duration="PT50M")) == [
        ("00:00:00.000", "Intro"),
        ("00:00:40.250", None),
    ]


def test_get_chapters_keeps_markers_when_the_duration_is_malformed() -> None:
    assert len(cached_chapters(chapter_stream(LIVE_EVENTS, duration="fifty minutes"))) == 3


@pytest.mark.parametrize("huge_time", ["PT100H", "P5D", f"PT{'9' * 400}S"])
def test_get_chapters_drops_a_marker_beyond_the_core_timestamp_range(huge_time: str) -> None:
    events = [*LIVE_EVENTS[:3], {"type": "closingCreditsBegin", "time": huge_time}]

    assert cached_chapters(chapter_stream(events, duration=None)) == [
        ("00:00:00.000", "Intro"),
        ("00:00:40.250", None),
    ]


def test_get_chapters_drops_duplicate_and_out_of_order_markers() -> None:
    events = [
        {"type": "openingCreditsBegin", "time": "PT1M"},
        {"type": "openingCreditsBegin", "time": "PT2M"},
        {"type": "openingCreditsEnd", "time": "PT30S"},
        {"type": "closingCreditsBegin", "time": "PT50M"},
        {"type": "closingCreditsBegin", "time": "PT51M"},
    ]

    assert cached_chapters(chapter_stream(events)) == [
        ("00:00:00.000", None),
        ("00:01:00.000", "Intro"),
        ("00:50:00.000", "Credits"),
    ]


@pytest.mark.parametrize(
    "events",
    [
        None,
        "openingCreditsBegin",
        [],
        ["P0D", {"time": "PT1M"}, {"type": [], "time": "PT1M"}],
        [{"type": "openingCreditsEnd", "time": "PT40S"}],
    ],
)
def test_get_chapters_is_empty_without_usable_playback_events(events: object) -> None:
    stream = chapter_stream(events)
    if events is None:
        del stream["playbackEvents"]

    assert cached_chapters(stream) == []


def test_get_chapters_is_empty_before_the_playback_reply_is_cached() -> None:
    service = make_service()

    assert list(service.get_chapters(SimpleNamespace(id="2496193091620"))) == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "https:///missing-host.m3u8",
        "https://user:pass@cdn.example/master.m3u8",
        "https://evil.example\\@cdn.example/master.m3u8",
    ],
)
def test_https_url_rejects_hostless_credentialed_and_backslash_urls(bad_url: str) -> None:
    with pytest.raises(ValueError, match="SBS manifest URL must use HTTPS"):
        SBS._https_url(bad_url, "manifest")


def test_artwork_is_populated_across_search_series_and_direct_stream() -> None:
    from downstream.downloader.core.wire import serialize_title

    search_item = search_series_item("Alone", "alone", 11)
    search_item["images"] = [
        {"id": "5f305ce5-7ec9-5611-a481-fe08f3b2939c", "category": "16:9|3840|2160|BANNER"},
        {"id": "1ac009b7-6bf4-5e7d-b723-a3ef9a99f05a", "category": "2:3|1920|2880|KEY_ART"},
    ]
    bad_item = search_series_item("Bad", "bad", 1)
    bad_item["images"] = [{"id": "../escape", "category": "2:3|1920|2880|KEY_ART"}]
    search_svc = make_service(search_payload(search_item, bad_item), title_kind="query", title_id="alone")
    results = list(search_svc.search())
    assert results[0].image == "https://image.pr.sbsod.com/1ac009b7-6bf4-5e7d-b723-a3ef9a99f05a"
    assert results[1].image is None

    series = series_payload()
    series["images"] = [{"id": "1ac009b7-6bf4-5e7d-b723-a3ef9a99f05a", "category": "2:3|1920|2880|KEY_ART"}]
    series["seasons"][0]["episodes"][0]["images"] = [  # type: ignore[index]
        {"id": "45e58f2f-2820-5ecf-a0df-b058b0fa9d6c", "category": "16:9|3840|2160|KEY_ART"}
    ]
    series_svc = make_service(series, title_kind="series", title_id="alone")
    serialized_ep = serialize_title(series_svc.get_titles()[0], series_svc)
    assert serialized_ep["cover_url"] == "https://image.pr.sbsod.com/45e58f2f-2820-5ecf-a0df-b058b0fa9d6c"
    assert serialized_ep["series_cover_url"] == "https://image.pr.sbsod.com/1ac009b7-6bf4-5e7d-b723-a3ef9a99f05a"

    ep_stream = stream_payload()
    ep_stream["images"] = [
        {"id": "45e58f2f-2820-5ecf-a0df-b058b0fa9d6c", "category": "16:9|3840|2160|KEY_ART"},
        {"id": "49e6b3df-802c-5ecf-afc8-4be1504850aa", "category": "2:3|1280|1920|KEY_ART"},
    ]
    direct_svc = make_service(ep_stream)
    direct_ep = serialize_title(direct_svc.get_titles()[0], direct_svc)
    assert direct_ep["cover_url"] == "https://image.pr.sbsod.com/45e58f2f-2820-5ecf-a0df-b058b0fa9d6c"
    assert direct_ep["series_cover_url"] == "https://image.pr.sbsod.com/49e6b3df-802c-5ecf-afc8-4be1504850aa"

    movie_stream = stream_payload()
    movie_stream["entityType"] = "MOVIE"
    movie_stream["images"] = [{"id": "49e6b3df-802c-5ecf-afc8-4be1504850aa", "category": "2:3|1280|1920|KEY_ART"}]
    movie_svc = make_service(movie_stream)
    assert serialize_title(movie_svc.get_titles()[0], movie_svc)["cover_url"] == (
        "https://image.pr.sbsod.com/49e6b3df-802c-5ecf-afc8-4be1504850aa"
    )


@pytest.mark.parametrize(
    ("content_source", "video_id"),
    [
        ("../evil", "2496193091620D"),
        ("2488267", "2496193091620D?x=1"),
        ("2488267/extra", "2496193091620D"),
    ],
)
def test_drm_tracks_rejects_unsafe_dai_identifiers(content_source: str, video_id: str) -> None:
    payload = drm_stream_payload()
    payload["streamProviders"][0]["contentSourceID"] = content_source  # type: ignore[index]
    payload["streamProviders"][0]["videoID"] = video_id  # type: ignore[index]
    service = make_service(payload)
    service.cdm = cdm_type_stub("playready", 3000)

    with pytest.raises(ValueError, match="DAI"):
        service.get_tracks(SimpleNamespace(id="2496193091620", language="en"))

    assert len(service.session.calls) == 1


def test_search_enforces_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SBS, "MAX_SEARCH_PAGES", 3)
    pages = [
        {
            "meta": {"count": 1, "total": 5, "nextCursor": f"cursor-{index}"},
            "items": [search_series_item(f"Show {index}", f"show-{index}", 1)],
        }
        for index in range(1, 6)
    ]
    service = make_service(*pages, title_kind="query", title_id="show")

    results = list(service.search())

    assert len(service.session.calls) == 3
    assert [result.title for result in results] == ["Show 1", "Show 2", "Show 3"]


def test_search_enforces_result_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SBS, "MAX_SEARCH_RESULTS", 3)
    pages = [
        {
            "meta": {"count": 2, "total": 5, "nextCursor": "cursor-1"},
            "items": [
                search_series_item("Show 1", "show-1", 1),
                search_series_item("Show 2", "show-2", 1),
            ],
        },
        {
            "meta": {"count": 2, "total": 5, "nextCursor": "cursor-2"},
            "items": [
                search_series_item("Show 3", "show-3", 1),
                search_series_item("Show 4", "show-4", 1),
            ],
        },
        search_payload(search_series_item("Show 5", "show-5", 1)),
    ]
    service = make_service(*pages, title_kind="query", title_id="show")

    results = list(service.search())

    assert len(service.session.calls) == 2
    assert [result.title for result in results] == ["Show 1", "Show 2", "Show 3"]
