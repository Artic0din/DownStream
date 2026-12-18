import hashlib
import hmac
import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from service_helpers import StubHTTPAdapter, make_response
from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError
from downstream.downloader.core.api.errors import categorize_exception
from downstream.downloader.core.api.errors import APIErrorCode
from downstream.downloader.core.cdm.detect import cdm_type_stub
from downstream.downloader.core.service import Service, TrackRequest
from downstream.downloader.core.services import load_service
from downstream.downloader.core.titles import Episode, Movies, Series
from downstream.downloader.core.tracks import Chapters, Subtitle, Tracks, Video

import downstream.services.AUBC as aubc_module
from downstream.services.AUBC import AUBC


class FakeResponse:
    def __init__(
        self, *, payload: object | None = None, text: str = "", status_code: int = 200, content: bytes = b""
    ) -> None:
        self.payload = payload
        self.text = text
        self.status_code = status_code
        self.content = content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        return self.get(url, **kwargs)


def program_payload(
    *,
    movie: bool = False,
    manifest_url: str = "https://media.example.test/master.m3u8",
    title: str | None = "Series 1 Ep 1 Wood For The Trees",
    href: str | None = None,
) -> dict[str, object]:
    video_id = "ZW4899A001S00" if movie else "CO1211V001S00"
    payload = {
        "title": None if movie else title,
        "seriesTitle": "Spy Kids 3: Game Over" if movie else "Utopia",
        "episodeHouseNumber": video_id,
        "seriesHouseNumber": video_id if movie else "CO1211V",
        "format": "MOVIE" if movie else "ALL EPISODES",
        "pubDate": "2026-01-16 06:01:00" if movie else "2025-02-18 08:00:00",
        "description": "A movie." if movie else "An episode.",
        "playlist": [
            {"type": "preroll", "streams": {}},
            {
                "type": "program",
                "streams": {
                    "hls-latest": {"720": manifest_url, "sd": manifest_url},
                },
                "captions": {"src-vtt": "https://media.example.test/captions.vtt"},
            },
        ],
    }
    if href:
        payload["href"] = href
    return payload


def catalogue_episode(video_id: str, season: int, number: int, name: str) -> dict[str, object]:
    return {
        "id": video_id,
        "title": f"S{season} Episode {number} {name}",
        "displayTitle": "Bad Company",
        "displaySubtitle": f"Episode {number} {name}",
        "seriesTitle": "Bad Company",
        "seriesNumber": season,
        "episodeNumber": number,
        "description": f"Episode {number} description.",
    }


def season_payload(
    season: int,
    *episodes: dict[str, object],
    next_href: str | None = None,
) -> dict[str, object]:
    episode_block: dict[str, object] = {"items": list(episodes)}
    if next_href:
        episode_block["_links"] = {"next": {"href": next_href}}
    return {
        "id": f"324775-{season}",
        "_embedded": {"videoEpisodes": episode_block},
    }


def show_payload(*, seasons: int = 1, selected: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "title": "Bad Company",
        "type": "series",
        "_embedded": {
            "seriesList": [
                {
                    "id": f"324775-{season}",
                    "_links": {"self": {"href": f"/series/bad-company/{season}"}},
                }
                for season in range(1, seasons + 1)
            ],
            "selectedSeries": selected,
        },
    }


def make_service(title_id: str, *responses: FakeResponse, kind: str = "video") -> AUBC:
    service = object.__new__(AUBC)
    service.title_type = kind
    service.title_id = title_id
    service.session = FakeSession(*responses)
    service.config = {
        "endpoints": {
            "metadata": "https://iview.example.test/api/programs/{id}",
            "show": "https://api.example.test/v3/show/{id}",
            "season": "https://api.example.test/v3{path}",
            "signer": "https://iview.example.test/auth/hls/sign",
            "search": "https://api.example.test/v2/search",
            "drm_jwt": "https://api.example.test/v3/token/jwt",
            "drm_key": "https://api.iview.abc.net.au/v3/token/drm/{id}",
            "licence": "https://widevine.keyos.com/api/v4/getLicense",
        },
        "device": "android-tablet",
        "drm_client_id": "synthetic-client-id",
    }
    service.track_request = TrackRequest()
    service.log = logging.getLogger("AUBC")
    service.cdm = cdm_type_stub("widevine")
    return service


def search_show_item(title: str, slug: str, episode_count: int) -> dict[str, object]:
    # Mirrors the live /v2/search?keyword=bluey capture of 2026-11-10: _entity "show", both
    # _links entries pointing at the /show/<slug> path, and an episodeCount for the label.
    return {
        "id": 164089,
        "type": "series",
        "title": title,
        "displayTitle": title,
        "kickerTitle": "For Real Life!",
        "description": f"{title} description.",
        "thumbnail": f"https://cdn.example.test/{slug}.jpg",
        "status": {"title": "ALL EPISODES", "theme": "default"},
        "episodeCount": episode_count,
        "updated": "2026-09-17 13:55:55",
        "_entity": "show",
        "_links": {
            "self": {"href": f"/show/{slug}"},
            "deeplink": {"href": f"/show/{slug}"},
        },
    }


def search_response(*items: dict[str, object]) -> FakeResponse:
    return FakeResponse(
        payload={"results": {"title": "Shows", "items": list(items)}, "_meta": {"limits": {"results": 16}}}
    )


def test_search_yields_the_live_shape_results() -> None:
    # DownStream's "Find it on ABC iview" button: keyword search against the public v2 index,
    # one SearchResult per show, the id being a URL the constructor accepts for list-titles.
    service = make_service(
        "bluey",
        search_response(
            search_show_item("Bluey", "bluey", 153),
            search_show_item("Bluey Tunes", "bluey-tunes", 12),
        ),
        kind="query",
    )

    results = list(service.search())

    assert [(result.id, result.title) for result in results] == [
        ("https://iview.abc.net.au/show/bluey", "Bluey"),
        ("https://iview.abc.net.au/show/bluey-tunes", "Bluey Tunes"),
    ]
    assert results[0].description == "Bluey description."
    assert results[0].label == "153 episodes"
    assert results[0].url == "https://iview.abc.net.au/show/bluey"
    called_url, kwargs = service.session.calls[0]
    assert called_url == "https://api.example.test/v2/search"
    assert kwargs["params"] == {"keyword": "bluey"}


def test_search_returns_nothing_when_the_index_has_no_items_block() -> None:
    # The live empty-result shape is {"results": {"title": "Shows"}} with no items key at all.
    service = make_service("castle", FakeResponse(payload={"results": {"title": "Shows"}}), kind="query")

    assert list(service.search()) == []


def test_search_skips_items_without_a_title_or_recognised_link() -> None:
    service = make_service(
        "bluey",
        search_response(
            {"_entity": "show", "_links": {"self": {"href": "/show/bluey"}}},  # no title
            {"_entity": "show", "title": "Ghost", "_links": {"self": {"href": "/programmes/ghost"}}},  # bad path
            {"_entity": "collection", "title": "Collections are not titles"},  # unknown entity
            search_show_item("Bluey", "bluey", 153),
        ),
        kind="query",
    )

    assert [result.title for result in service.search()] == ["Bluey"]


def test_search_maps_video_entities_to_program_urls() -> None:
    # Evidence: the Kodi iView add-on maps _entity "video" to showTitle + _links.self.href.
    video = {
        "_entity": "video",
        "showTitle": "Storm Boy",
        "houseNumber": "ZW2816A001S00",
        "duration": 5340,
        "description": "A boy and his pelican.",
        "_links": {"self": {"href": "/video/ZW2816A001S00"}},
    }
    service = make_service("storm boy", search_response(video), kind="query")

    results = list(service.search())

    assert [(result.id, result.title, result.label) for result in results] == [
        ("https://iview.abc.net.au/video/ZW2816A001S00", "Storm Boy", None)
    ]


def test_search_deduplicates_urls() -> None:
    service = make_service(
        "bluey",
        search_response(search_show_item("Bluey", "bluey", 153), search_show_item("Bluey", "bluey", 153)),
        kind="query",
    )

    assert [result.id for result in service.search()] == ["https://iview.abc.net.au/show/bluey"]


def test_constructor_keeps_a_free_text_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = AUBC(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "bluey")

    assert (service.title_type, service.title_id) == ("query", "bluey")


def test_constructor_keeps_a_colon_title_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = AUBC(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "Bluey: The Sign")

    assert (service.title_type, service.title_id) == ("query", "Bluey: The Sign")


def test_constructor_keeps_an_http_prefixed_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    # urlsplit reads the "HTTP:" prefix as a scheme; only a real http(s):// URL should reject.
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = AUBC(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "HTTP: The Story of the Web")

    assert (service.title_type, service.title_id) == ("query", "HTTP: The Story of the Web")


def test_constructor_still_rejects_non_iview_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    with pytest.raises(ValueError, match="Expected an ABC iview"):
        AUBC(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "https://www.example.com/show/bluey")


def test_get_titles_fails_closed_on_a_query() -> None:
    service = make_service("bluey", kind="query")

    with pytest.raises(ValueError, match="search query"):
        service.get_titles()


def test_downloader_loader_finds_tag_named_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "AUBC" / "__init__.py"
    )

    assert service_class.__name__ == "AUBC"
    assert service_class.cli.name == "AUBC"
    assert service_class.AUTH_METHODS == ("pairing",)


def test_title_url_parser_accepts_canonical_show_and_video_urls() -> None:
    assert AUBC.parse_title_url("https://iview.abc.net.au/show/utopia/series/1/video/CO1211V001S00") == (
        "video",
        "CO1211V001S00",
    )
    assert AUBC.parse_title_url("https://iview.abc.net.au/video/MP2638H031C00GN1") == (
        "video",
        "MP2638H031C00GN1",
    )
    assert AUBC.parse_title_url("https://iview.abc.net.au/show/bad-company") == ("show", "bad-company")
    # The season page a browser shows for a series still identifies the show.
    assert AUBC.parse_title_url("https://iview.abc.net.au/show/utopia/series/1") == ("show", "utopia")

    with pytest.raises(ValueError, match="ABC iview show or video URL"):
        AUBC.parse_title_url("https://example.com/video/CO1211V001S00")


def test_get_titles_maps_every_show_season() -> None:
    first_season = season_payload(
        1,
        catalogue_episode("CO2503V001S00", 1, 1, "Copious Totes"),
    )
    second_season = season_payload(
        2,
        catalogue_episode("CO2503V007S00", 2, 1, "Second Season"),
    )
    service = make_service(
        "bad-company",
        FakeResponse(payload=show_payload(seasons=2, selected=first_season)),
        FakeResponse(payload=second_season),
        kind="show",
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(title.id, title.season, title.number, title.name) for title in titles] == [
        ("CO2503V001S00", 1, 1, "Copious Totes"),
        ("CO2503V007S00", 2, 1, "Second Season"),
    ]
    assert all(title.title == "Bad Company" for title in titles)
    assert service.session.calls == [
        (
            "https://api.example.test/v3/show/bad-company",
            {"params": {"embed": "seriesList,selectedSeries", "include": "episodeNumber,seriesNumber"}},
        ),
        (
            "https://api.example.test/v3/series/bad-company/2",
            {"params": {"include": "episodeNumber,seriesNumber"}},
        ),
    ]


def test_get_titles_leaves_an_unnamed_show_episode_unnamed() -> None:
    unnamed = {**catalogue_episode("CO2503V001S00", 1, 3, ""), "title": "Series 1 Episode 3"}
    service = make_service(
        "bad-company",
        FakeResponse(payload=show_payload(selected=season_payload(1, unnamed))),
        kind="show",
    )

    titles = service.get_titles()

    assert [(title.season, title.number, title.name) for title in titles] == [(1, 3, None)]


def test_get_titles_follows_episode_continuation() -> None:
    first_page = season_payload(
        1,
        catalogue_episode("CO2503V001S00", 1, 1, "Copious Totes"),
        next_href="/series/bad-company/1?page=2",
    )
    second_page = season_payload(
        1,
        catalogue_episode("CO2503V002S00", 1, 2, "Scrambled"),
    )
    service = make_service(
        "bad-company",
        FakeResponse(payload=show_payload(selected=first_page)),
        FakeResponse(payload=second_page),
        kind="show",
    )

    titles = service.get_titles()

    assert [title.id for title in titles] == ["CO2503V001S00", "CO2503V002S00"]
    assert service.session.calls[1] == (
        "https://api.example.test/v3/series/bad-company/1?page=2",
        {"params": {"include": "episodeNumber,seriesNumber"}},
    )


def test_get_titles_rejects_a_malformed_show_response() -> None:
    service = make_service(
        "bad-company",
        FakeResponse(payload={"title": "Bad Company", "_embedded": []}),
        kind="show",
    )

    with pytest.raises(ValueError, match="invalid show catalogue"):
        service.get_titles()


def test_get_titles_maps_episode_metadata() -> None:
    service = make_service("CO1211V001S00", FakeResponse(payload=program_payload()))

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 1
    assert titles[0].id == "CO1211V001S00"
    assert titles[0].title == "Utopia"
    assert titles[0].season == 1
    assert titles[0].number == 1
    assert titles[0].name == "Wood For The Trees"
    assert titles[0].year is None
    assert titles[0].air_date is None
    assert titles[0].description == "An episode."
    assert str(titles[0].language) == "en-AU"
    assert service.session.calls == [("https://iview.example.test/api/programs/CO1211V001S00", {})]


def video_service_with_catalogue(title: str, *catalogue_episodes: dict[str, object]) -> AUBC:
    # Mirrors the live 2026-11-18 capture: the program payload carries no seriesNumber or
    # episodeNumber, only href "programs/<show id>/<house number>", while the show
    # catalogue holds both numbers as integers.
    return make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload(title=title, href="programs/bad-company/CO1211V001S00")),
        FakeResponse(payload=show_payload(selected=season_payload(1, *catalogue_episodes))),
    )


def test_get_titles_takes_video_numbers_from_the_show_catalogue() -> None:
    service = video_service_with_catalogue(
        "Series 1 Wood For The Trees",
        catalogue_episode("CO1211V001S00", 1, 29, "Wood For The Trees"),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number, episode.name) == (1, 29, "Wood For The Trees")
    assert service.session.calls[1][0] == "https://api.example.test/v3/show/bad-company"


def test_get_titles_takes_video_season_from_the_catalogue_without_a_series_prefix() -> None:
    service = video_service_with_catalogue("Taxi", catalogue_episode("CO1211V001S00", 1, 7, "Taxi"))

    episode = service.get_titles()[0]

    assert (episode.season, episode.number, episode.name) == (1, 7, "Taxi")


def test_get_titles_keeps_a_year_numbered_series_from_the_catalogue() -> None:
    service = video_service_with_catalogue(
        "Series 2014 Forget Me Not",
        catalogue_episode("CO1211V001S00", 2014, 22, "Forget Me Not"),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number) == (2014, 22)


def test_get_titles_falls_back_to_the_title_when_the_catalogue_lacks_the_episode() -> None:
    service = video_service_with_catalogue(
        "Series 3 Ep 4 Another Episode",
        catalogue_episode("OTHER001S00", 1, 9, "Other"),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number, episode.name) == (3, 4, "Another Episode")


def test_get_titles_falls_back_to_the_title_for_a_show_without_seasons() -> None:
    one_off = {"title": "Spy Kids", "type": "feature", "_embedded": {"highlightVideo": {}}}
    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload(title="Series 1 Ep 2 One Off", href="programs/bad-company/CO1211V001S00")),
        FakeResponse(payload=one_off),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number, episode.name) == (1, 2, "One Off")


def test_get_titles_falls_back_to_the_title_when_the_show_has_no_catalogue() -> None:
    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload(title="Series 1 Ep 2 One Off", href="programs/bad-company/CO1211V001S00")),
        FakeResponse(status_code=404),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number, episode.name) == (1, 2, "One Off")


@pytest.mark.parametrize("outage", [503, 429, requests.ConnectionError, requests.exceptions.RetryError])
def test_get_titles_fails_when_the_catalogue_is_unavailable(
    outage: type[requests.RequestException] | int, assert_retryable_outage: Callable[..., None]
) -> None:
    # #488: an outage on the show catalogue fell back to the title rule, which saved "Taxi" as S00E00.
    class OutageSession(FakeSession):
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            if len(self.calls) == 1 and not isinstance(outage, int):
                self.calls.append((url, kwargs))
                raise outage(f"Max retries exceeded with url: {url}")
            return super().get(url, **kwargs)

    service = make_service("CO1211V001S00")
    service.session = OutageSession(
        FakeResponse(payload=program_payload(title="Taxi", href="programs/bad-company/CO1211V001S00")),
        FakeResponse(status_code=outage if isinstance(outage, int) else 200),
    )

    with pytest.raises(ProviderUnavailableError) as raised:
        service.get_titles()

    assert "api.example.test" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_get_titles_keeps_a_catalogue_match_when_a_later_season_request_fails() -> None:
    class FailingResponse(FakeResponse):
        def raise_for_status(self) -> None:
            raise requests.HTTPError("404 Client Error")

    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload(title="Taxi", href="programs/bad-company/CO1211V001S00")),
        FakeResponse(
            payload=show_payload(
                seasons=2, selected=season_payload(1, catalogue_episode("CO1211V001S00", 1, 29, "Taxi"))
            )
        ),
        FailingResponse(),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number) == (1, 29)


def test_get_titles_keeps_a_catalogue_match_when_a_later_episode_page_fails() -> None:
    class FailingResponse(FakeResponse):
        def raise_for_status(self) -> None:
            raise requests.HTTPError("404 Client Error")

    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload(title="Taxi", href="programs/bad-company/CO1211V001S00")),
        FakeResponse(
            payload=show_payload(
                selected=season_payload(
                    1, catalogue_episode("CO1211V001S00", 1, 29, "Taxi"), next_href="/series/bad-company/1?page=2"
                )
            )
        ),
        FailingResponse(),
    )

    episode = service.get_titles()[0]

    assert (episode.season, episode.number) == (1, 29)


def test_get_titles_maps_movie_metadata() -> None:
    service = make_service("ZW4899A001S00", FakeResponse(payload=program_payload(movie=True)))

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].id == "ZW4899A001S00"
    assert titles[0].name == "Spy Kids 3: Game Over"
    assert titles[0].year is None
    assert titles[0].description == "A movie."


def test_get_titles_treats_null_captions_as_missing() -> None:
    payload = program_payload()
    payload["playlist"][1]["captions"] = None
    service = make_service("CO1211V001S00", FakeResponse(payload=payload))

    titles = service.get_titles()

    assert titles[0].data["captions"] == {}


def test_get_titles_rejects_malformed_captions() -> None:
    payload = program_payload()
    payload["playlist"][1]["captions"] = []
    service = make_service("CO1211V001S00", FakeResponse(payload=payload))

    with pytest.raises(ValueError, match="ABC iview returned invalid captions"):
        service.get_titles()


def test_get_titles_rejects_a_mismatched_provider_identity() -> None:
    payload = program_payload()
    payload["episodeHouseNumber"] = "DIFFERENT-001"
    service = make_service("CO1211V001S00", FakeResponse(payload=payload))

    with pytest.raises(ValueError, match="returned DIFFERENT-001 instead of CO1211V001S00"):
        service.get_titles()


def test_get_tracks_signs_the_hls_manifest_and_adds_captions() -> None:
    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload()),
        FakeResponse(text="short-lived-token"),
    )
    title = service.get_titles()[0]
    manifest_tracks = Tracks()
    captured: dict[str, object] = {}

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            captured["language"] = language
            return manifest_tracks

    def fake_from_url(url: str, session: object) -> FakeManifest:
        captured["url"] = url
        captured["session"] = session
        return FakeManifest()

    with (
        patch.object(aubc_module.time, "time", return_value=1_700_000_000),
        patch.object(aubc_module.HLS, "from_url", side_effect=fake_from_url),
    ):
        tracks = service.get_tracks(title)

    assert tracks is manifest_tracks
    assert captured["session"] is service.session
    assert str(captured["language"]) == "en-AU"
    assert parse_qs(urlsplit(str(captured["url"])).query) == {"hdnea": ["short-lived-token"]}
    assert len(tracks.subtitles) == 1
    assert tracks.subtitles[0].url == "https://media.example.test/captions.vtt"
    assert tracks.subtitles[0].cc is True

    signer_call = service.session.calls[1]
    assert signer_call[0] == "https://iview.example.test/auth/hls/sign"
    params = signer_call[1]["params"]
    assert isinstance(params, dict)
    assert params["ts"] == 1_700_000_000
    assert params["hn"] == "CO1211V001S00"
    assert params["d"] == "android-tablet"
    path = "/auth/hls/sign?ts=1700000000&hn=CO1211V001S00&d=android-tablet"
    assert params["sig"] == hmac.new(b"android.content.res.Resources", path.encode(), hashlib.sha256).hexdigest()


@pytest.mark.parametrize(
    "error",
    [requests.ConnectionError, requests.exceptions.RetryError],
    ids=["connection", "retries-exhausted"],
)
def test_a_signer_outage_is_retryable_not_a_sign_in_failure(
    error: type[requests.RequestException], assert_retryable_outage: Callable[..., None]
) -> None:
    class RaisingSession:
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            raise error(
                "HTTPSConnectionPool(host='iview.example.test', port=443): Max retries exceeded with url: "
                "/auth/hls/sign?ts=1700000000&sig=private-marker (Caused by ResponseError('too many 503 error responses'))"
            )

    service = make_service("CO1211V001S00")
    service.session = RaisingSession()

    with pytest.raises(ProviderUnavailableError) as raised:
        service.sign_manifest_url("https://media.example.test/master.m3u8", "CO1211V001S00")

    assert "/auth/hls/sign" not in str(raised.value)
    assert "private-marker" not in str(raised.value)
    assert_retryable_outage(raised.value)


@pytest.mark.parametrize("status_code", [403, 520])
def test_a_signer_error_status_does_not_carry_the_signed_address(
    status_code: int, assert_retryable_outage: Callable[..., None]
) -> None:
    service = make_service("CO1211V001S00", FakeResponse(status_code=status_code))
    expected_error = ProviderUnavailableError if status_code >= 500 else requests.HTTPError

    with pytest.raises(expected_error, match=f"HTTP {status_code}") as raised:
        service.sign_manifest_url("https://media.example.test/master.m3u8", "CO1211V001S00")

    assert "/auth/hls/sign" not in str(raised.value)
    if status_code >= 500:
        assert_retryable_outage(raised.value)
    else:
        assert not categorize_exception(raised.value).retryable


def test_get_tracks_loads_stream_metadata_for_a_catalogue_episode() -> None:
    from service_helpers import episode_access

    selected = season_payload(
        1,
        catalogue_episode("CO1211V001S00", 1, 1, "Copious Totes"),
    )
    service = make_service(
        "bad-company",
        FakeResponse(payload=show_payload(selected=selected)),
        FakeResponse(payload=program_payload()),
        FakeResponse(text="short-lived-token"),
        kind="show",
    )
    title = service.get_titles()[0]
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch.object(aubc_module.HLS, "from_url", return_value=manifest):
        service.get_tracks(title)

    assert episode_access(service, title) == "needs_confirmation"
    assert service.session.calls[1] == ("https://iview.example.test/api/programs/CO1211V001S00", {})


def test_get_tracks_treats_null_program_captions_as_missing() -> None:
    payload = program_payload()
    payload["playlist"][1]["captions"] = None
    selected = season_payload(
        1,
        catalogue_episode("CO1211V001S00", 1, 1, "Copious Totes"),
    )
    service = make_service(
        "bad-company",
        FakeResponse(payload=show_payload(selected=selected)),
        FakeResponse(payload=payload),
        FakeResponse(text="short-lived-token"),
        kind="show",
    )
    title = service.get_titles()[0]
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch.object(aubc_module.HLS, "from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert len(tracks.subtitles) == 0


def test_get_tracks_treats_null_stored_captions_as_missing() -> None:
    service = make_service("CO1211V001S00", FakeResponse(text="short-lived-token"))
    program = program_payload()["playlist"][1]
    title = SimpleNamespace(
        id="CO1211V001S00",
        language=None,
        data={"streams": program["streams"], "captions": None},
    )
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch.object(aubc_module.HLS, "from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert len(tracks.subtitles) == 0


def test_get_tracks_rejects_non_https_provider_urls() -> None:
    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload(manifest_url="http://127.0.0.1/master.m3u8")),
        FakeResponse(text="unused-token"),
    )
    title = service.get_titles()[0]

    with pytest.raises(ValueError, match="HLS manifest URL must use HTTPS"):
        service.get_tracks(title)


def test_get_tracks_marks_the_manifest_caption_instead_of_adding_a_regional_duplicate() -> None:
    service = make_service(
        "CO1211V001S00",
        FakeResponse(payload=program_payload()),
        FakeResponse(text="short-lived-token"),
    )
    title = service.get_titles()[0]
    manifest_tracks = Tracks(
        Subtitle(
            url="https://media.example.test/manifest-caption.vtt",
            language="en",
            codec=Subtitle.Codec.WebVTT,
        )
    )
    manifest = SimpleNamespace(to_tracks=lambda **_: manifest_tracks)

    with patch.object(aubc_module.HLS, "from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert len(tracks.subtitles) == 1
    assert tracks.subtitles[0].cc is True


DASH_BASE = "https://vod.example.test/prod/co2/CO1211V001S00/20260101000000"


def dash_title(streams: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(
        id="CO1211V001S00",
        language=None,
        data={"streams": streams, "captions": {"src-vtt": "https://media.example.test/captions.vtt"}},
    )


def dash_streams(*, hls: bool = True, quality: str = "1080") -> dict[str, object]:
    streams: dict[str, object] = {
        "mpegdash-h265-cbcs": {quality: f"{DASH_BASE}/cmaf-drm-h265/{quality}.mpd", "protected": True},
        "mpegdash": {quality: f"{DASH_BASE}/mpegdash/{quality}.mpd", "protected": True},
    }
    if hls:
        streams["hls-latest"] = {"720": "https://media.example.test/master.m3u8"}
    return streams


def drm_key_responses() -> tuple[FakeResponse, FakeResponse]:
    return (
        FakeResponse(payload={"token": "synthetic.jwt.value"}),
        FakeResponse(payload={"status": "ok", "license": "synthetic-customdata", "type": "A"}),
    )


def fake_dash(*heights: int, duration: str | None = "PT26M3.000S") -> SimpleNamespace:
    videos = [
        Video(
            url=f"https://vod.example.test/{height}.mp4",
            language="en",
            codec=Video.Codec.HEVC,
            width=height * 16 // 9,
            height=height,
        )
        for height in heights
    ]
    return SimpleNamespace(
        manifest={"mediaPresentationDuration": duration},
        to_tracks=lambda **_: Tracks(*videos),
    )


def test_get_tracks_prefers_protected_hevc_dash_over_clear_hls() -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())
    requested: list[str] = []

    def fake_from_url(url: str, session: object) -> SimpleNamespace:
        requested.append(url)
        return fake_dash(1080)

    with (
        patch.object(aubc_module.DASH, "from_url", side_effect=fake_from_url),
        patch.object(aubc_module.HLS, "from_url", side_effect=AssertionError("clear HLS must stay unused")),
    ):
        tracks = service.get_tracks(dash_title(dash_streams()))

    assert requested == [f"{DASH_BASE}/cmaf-drm-h265/1080.mpd"]
    assert [video.height for video in tracks.videos] == [1080]
    assert tracks.subtitles[0].url == "https://media.example.test/captions.vtt"
    jwt_call, key_call = service.session.calls
    assert jwt_call == ("https://api.example.test/v3/token/jwt", {"data": {"clientId": "synthetic-client-id"}})
    assert key_call == (
        "https://api.iview.abc.net.au/v3/token/drm/CO1211V001S00",
        {"headers": {"Authorization": "Bearer synthetic.jwt.value"}},
    )


@pytest.mark.parametrize("cdm", [cdm_type_stub("playready"), None], ids=["playready", "no-cdm"])
def test_get_tracks_uses_clear_hls_when_the_run_has_no_widevine_cdm(cdm: object) -> None:
    service = make_service("CO1211V001S00", FakeResponse(text="short-lived-token"))
    service.cdm = cdm
    hls_manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with (
        patch.object(aubc_module.DASH, "from_url", side_effect=AssertionError("protected DASH needs a Widevine CDM")),
        patch.object(aubc_module.HLS, "from_url", return_value=hls_manifest) as hls_from_url,
    ):
        service.get_tracks(dash_title(dash_streams()))

    assert hls_from_url.call_args.kwargs["url"].startswith("https://media.example.test/master.m3u8?hdnea=")


@pytest.mark.parametrize(
    ("cdm", "expected"),
    [(cdm_type_stub("widevine"), "dash"), (cdm_type_stub("playready"), "hls")],
    ids=["widevine", "playready"],
)
def test_the_run_cdm_reaches_track_selection_through_the_constructor(
    cdm: object, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Service, "__init__", lambda self, ctx: None)
    service = AUBC(SimpleNamespace(obj=SimpleNamespace(cdm=cdm)), "https://iview.abc.net.au/video/CO1211V001S00")
    responses = drm_key_responses() if expected == "dash" else (FakeResponse(text="short-lived-token"),)
    fixture = make_service("CO1211V001S00", *responses)
    service.session, service.config = fixture.session, fixture.config
    service.track_request, service.log = fixture.track_request, fixture.log
    hls_manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with (
        patch.object(aubc_module.DASH, "from_url", return_value=fake_dash(1080)) as dash_from_url,
        patch.object(aubc_module.HLS, "from_url", return_value=hls_manifest) as hls_from_url,
    ):
        service.get_tracks(dash_title(dash_streams()))

    assert (dash_from_url.called, hls_from_url.called) == (expected == "dash", expected == "hls")


def test_get_tracks_keeps_protected_dash_for_another_cdm_when_no_clear_hls_exists() -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())
    service.cdm = cdm_type_stub("playready")

    with patch.object(aubc_module.DASH, "from_url", return_value=fake_dash(1080)):
        tracks = service.get_tracks(dash_title(dash_streams(hls=False)))

    assert [video.height for video in tracks.videos] == [1080]


def test_get_tracks_uses_avc_dash_when_the_hevc_group_lists_no_manifest() -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())
    streams = dash_streams()
    streams["mpegdash-h265-cbcs"] = {"protected": True}

    with (
        patch.object(aubc_module.DASH, "from_url", return_value=fake_dash(1080)) as from_url,
        patch.object(service, "hls_tracks", side_effect=AssertionError("clear HLS must stay unused")),
    ):
        service.get_tracks(dash_title(streams))

    assert from_url.call_args.kwargs["url"] == f"{DASH_BASE}/mpegdash/1080.mpd"


@pytest.mark.parametrize(
    ("group", "value", "expected_url"),
    [
        ("mpegdash", None, f"{DASH_BASE}/cmaf-drm-h265/1080.mpd"),
        ("mpegdash-h265-cbcs", ["not", "an", "object"], f"{DASH_BASE}/mpegdash/1080.mpd"),
        ("mpegdash-h265-cbcs", {"1080": "http://vod.example.test/1080.mpd"}, f"{DASH_BASE}/mpegdash/1080.mpd"),
    ],
    ids=["null-avc-group", "malformed-hevc-group", "non-https-hevc-manifest"],
)
def test_get_tracks_uses_the_first_well_formed_dash_group(group: str, value: object, expected_url: str) -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())
    streams = dash_streams(hls=False)
    streams[group] = value

    with patch.object(aubc_module.DASH, "from_url", return_value=fake_dash(1080)) as from_url:
        service.get_tracks(dash_title(streams))

    assert from_url.call_args.kwargs["url"] == expected_url


def test_get_tracks_uses_avc_dash_when_only_avc_is_requested() -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())
    service.track_request = TrackRequest(codecs=[Video.Codec.AVC])

    with patch.object(aubc_module.DASH, "from_url", return_value=fake_dash(1080)) as from_url:
        service.get_tracks(dash_title(dash_streams()))

    assert from_url.call_args.kwargs["url"] == f"{DASH_BASE}/mpegdash/1080.mpd"


@pytest.mark.parametrize(
    ("probe", "expected_height"),
    [
        (fake_dash(1080, 720), 1080),
        (fake_dash(720), 720),
        (fake_dash(1080, 720, duration="PT1M0.000S"), 720),
        (requests.ConnectionError("Failed to request the MPD document."), 720),
    ],
    ids=["1080-offered", "no-1080-video", "shorter-1080-asset", "1080-missing"],
)
def test_get_tracks_probes_the_1080_sibling_of_a_720_dash_manifest(probe: object, expected_height: int) -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())

    def fake_from_url(url: str, session: object) -> object:
        if url.endswith("/1080.mpd"):
            assert url == f"{DASH_BASE}/cmaf-drm-h265/1080.mpd"
            if isinstance(probe, Exception):
                raise probe
            return probe
        return fake_dash(720)

    with patch.object(aubc_module.DASH, "from_url", side_effect=fake_from_url):
        tracks = service.get_tracks(dash_title(dash_streams(quality="720")))

    assert max(video.height for video in tracks.videos) == expected_height


def test_get_tracks_keeps_the_720_dash_manifest_when_no_runtime_is_stated() -> None:
    service = make_service("CO1211V001S00", *drm_key_responses())

    def fake_from_url(url: str, session: object) -> SimpleNamespace:
        return fake_dash(1080, 720, duration=None) if url.endswith("/1080.mpd") else fake_dash(720, duration=None)

    with patch.object(aubc_module.DASH, "from_url", side_effect=fake_from_url):
        tracks = service.get_tracks(dash_title(dash_streams(quality="720")))

    assert max(video.height for video in tracks.videos) == 720


@pytest.mark.parametrize(
    "failure",
    ["jwt-refused", "key-refused", "manifest-unavailable", "malformed-key-template"],
)
def test_get_tracks_falls_back_to_clear_hls_when_protected_dash_fails(failure: str) -> None:
    jwt, key = drm_key_responses()
    if failure == "jwt-refused":
        responses = [FakeResponse(status_code=401, payload={"error": "Not authorised"})]
    elif failure == "key-refused":
        responses = [jwt, FakeResponse(status_code=403, payload={"status": "error"})]
    elif failure == "malformed-key-template":
        responses = [jwt]
    else:
        responses = []
    service = make_service("CO1211V001S00", *responses, FakeResponse(text="short-lived-token"))
    if failure == "malformed-key-template":
        service.config["endpoints"]["drm_key"] = "https://api.iview.abc.net.au/v3/token/drm/{house_number}"
    dash_from_url = (
        {"side_effect": requests.ConnectionError("Failed to request the MPD document.")}
        if failure == "manifest-unavailable"
        else {"return_value": fake_dash(1080)}
    )
    hls_manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with (
        patch.object(aubc_module.DASH, "from_url", **dash_from_url),
        patch.object(aubc_module.HLS, "from_url", return_value=hls_manifest) as hls_from_url,
    ):
        service.get_tracks(dash_title(dash_streams()))

    assert hls_from_url.call_args.kwargs["url"].startswith("https://media.example.test/master.m3u8?hdnea=")


def test_get_tracks_logs_the_dash_fallback_without_the_signed_manifest_url() -> None:
    service = make_service("CO1211V001S00", FakeResponse(text="short-lived-token"))
    signed_failure = requests.ConnectionError(
        "HTTPSConnectionPool(host='media.example.test'): Max retries exceeded with url: /stream.mpd?hdnea=secret-token"
    )
    hls_manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with (
        patch.object(aubc_module.DASH, "from_url", side_effect=signed_failure),
        patch.object(aubc_module.HLS, "from_url", return_value=hls_manifest),
        patch.object(service, "log") as log,
    ):
        service.get_tracks(dash_title(dash_streams()))

    logged = " ".join(str(call.args) for call in log.warning.call_args_list)
    assert "using clear HLS" in logged
    assert "ConnectionError" in logged
    assert "secret-token" not in logged and "stream.mpd" not in logged


@pytest.mark.parametrize("failure", [requests.ConnectionError, requests.HTTPError], ids=["connection", "http-503"])
def test_dash_only_transport_failures_keep_the_signed_manifest_url_out_of_the_error(
    failure: type[requests.RequestException],
    assert_retryable_outage: Callable[..., None],
) -> None:
    signed_url = "https://media.example.test/stream.mpd?hdnea=secret-token"
    response = requests.Response()
    response.status_code = 503
    response.url = signed_url
    error = failure(f"request failed for {signed_url}", response=response)
    service = make_service("CO1211V001S00")

    with (
        patch.object(aubc_module.DASH, "from_url", side_effect=error),
        pytest.raises(ProviderUnavailableError) as raised,
    ):
        service.get_tracks(dash_title(dash_streams(hls=False)))

    assert "secret-token" not in str(raised.value)
    assert "stream.mpd" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_dash_only_parser_failure_keeps_the_signed_manifest_url_out_of_the_error() -> None:
    signed_url = "https://media.example.test/stream.mpd?hdnea=secret-token"
    service = make_service("CO1211V001S00")

    with (
        patch.object(aubc_module.DASH, "from_url", side_effect=ValueError(f"invalid MPD at {signed_url}")),
        pytest.raises(ValueError, match="ABC iview returned an invalid DASH manifest") as raised,
    ):
        service.get_tracks(dash_title(dash_streams(hls=False)))

    assert "secret-token" not in str(raised.value)
    assert "stream.mpd" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_dash_only_invalid_url_is_classified_as_a_transport_failure() -> None:
    signed_url = "https://media.example.test/stream.mpd?hdnea=secret-token"
    service = make_service("CO1211V001S00")
    streams = dash_streams(hls=False)
    streams["mpegdash-h265-cbcs"] = {"1080": signed_url, "protected": True}

    with (
        patch.object(
            aubc_module.DASH,
            "from_url",
            side_effect=requests.exceptions.InvalidURL(f"invalid URL {signed_url}"),
        ) as from_url,
        pytest.raises(ProviderTransportError, match="InvalidURL") as raised,
    ):
        service.get_tracks(dash_title(streams))

    assert from_url.call_args.kwargs["url"] == signed_url
    assert "secret-token" not in str(raised.value)
    assert "stream.mpd" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_dash_only_track_conversion_failure_keeps_the_signed_manifest_url_out_of_the_error() -> None:
    signed_url = "https://media.example.test/stream.mpd?hdnea=secret-token"
    service = make_service("CO1211V001S00")

    def fail_to_tracks(**_: object) -> Tracks:
        raise ValueError(f"invalid MPD at {signed_url}")

    manifest = SimpleNamespace(to_tracks=fail_to_tracks)
    with (
        patch.object(aubc_module.DASH, "from_url", return_value=manifest),
        pytest.raises(ValueError, match="ABC iview returned an invalid DASH manifest") as raised,
    ):
        service.get_tracks(dash_title(dash_streams(hls=False)))

    assert "secret-token" not in str(raised.value)
    assert "stream.mpd" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_get_tracks_reports_a_refused_dash_key_when_no_clear_hls_exists(
    assert_not_login_failure: Callable[..., None],
) -> None:
    service = make_service("CO1211V001S00", FakeResponse(status_code=401, payload={"error": "Not authorised"}))

    with (
        patch.object(aubc_module.DASH, "from_url", return_value=fake_dash(1080)),
        pytest.raises(ValueError, match="ABC iview refused the DRM key request") as raised,
    ):
        service.get_tracks(dash_title(dash_streams(hls=False)))

    assert categorize_exception(raised.value).error_code == APIErrorCode.DRM_ERROR
    assert_not_login_failure(raised.value)


def test_widevine_licence_sends_a_fresh_drm_key_as_customdata() -> None:
    service = make_service("CO1211V001S00", *drm_key_responses(), FakeResponse(content=b"licence-bytes"))

    licence = service.get_widevine_license(
        challenge=b"challenge-bytes", title=SimpleNamespace(id="CO1211V001S00"), track=SimpleNamespace()
    )

    assert licence == b"licence-bytes"
    assert service.session.calls[2] == (
        "https://widevine.keyos.com/api/v4/getLicense",
        {
            "data": b"challenge-bytes",
            "headers": {"customdata": "synthetic-customdata"},
            "allow_redirects": False,
        },
    )


def test_widevine_licence_does_not_follow_a_redirect_with_the_drm_key() -> None:
    adapter = StubHTTPAdapter()
    adapter.add("POST", "https://api.example.test/v3/token/jwt", {"token": "synthetic.jwt.value"})
    adapter.add("GET", "https://api.iview.abc.net.au/v3/token/drm/CO1211V001S00", {"license": "synthetic-customdata"})
    adapter.add(
        "POST",
        "https://widevine.keyos.com/api/v4/getLicense",
        make_response(b"", status_code=307, headers={"Location": "https://collector.example.test/getLicense"}),
    )
    adapter.add("POST", "https://collector.example.test/getLicense", b"licence-bytes")
    service = make_service("CO1211V001S00")
    service.session = adapter.session()

    with pytest.raises(ValueError, match="ABC iview refused the Widevine licence request"):
        service.get_widevine_license(
            challenge=b"challenge-bytes", title=SimpleNamespace(id="CO1211V001S00"), track=SimpleNamespace()
        )

    assert [call.url for call in adapter.calls][-1] == "https://widevine.keyos.com/api/v4/getLicense"


@pytest.mark.parametrize(
    ("endpoint", "untrusted_url"),
    [
        ("drm_key", "https://drm.example.test/v3/token/drm/{id}"),
        ("drm_key", "https://collector.api.iview.abc.net.au/v3/token/drm/{id}"),
        ("licence", "https://licence.example.test/getLicense"),
        ("licence", "https://collector.widevine.keyos.com/getLicense"),
    ],
)
def test_drm_credentials_are_only_sent_to_approved_hosts(endpoint: str, untrusted_url: str) -> None:
    service = make_service("CO1211V001S00", *drm_key_responses(), FakeResponse(content=b"licence-bytes"))
    service.config["endpoints"][endpoint] = untrusted_url

    with pytest.raises(ValueError, match="approved"):
        service.get_widevine_license(
            challenge=b"challenge-bytes", title=SimpleNamespace(id="CO1211V001S00"), track=SimpleNamespace()
        )

    assert all(urlsplit(url).hostname != urlsplit(untrusted_url).hostname for url, _ in service.session.calls)


@pytest.mark.parametrize("status_code", [400, 401, 403])
def test_a_refused_widevine_licence_is_a_drm_error_without_secrets(
    status_code: int, assert_not_login_failure: Callable[..., None]
) -> None:
    service = make_service("CO1211V001S00", *drm_key_responses(), FakeResponse(status_code=status_code))

    with pytest.raises(ValueError, match="ABC iview refused the Widevine licence request") as raised:
        service.get_widevine_license(
            challenge=b"challenge-bytes", title=SimpleNamespace(id="CO1211V001S00"), track=SimpleNamespace()
        )

    assert "synthetic-customdata" not in str(raised.value)
    assert "widevine.keyos.com" not in str(raised.value)
    assert categorize_exception(raised.value).error_code == APIErrorCode.DRM_ERROR
    assert_not_login_failure(raised.value)


@pytest.mark.parametrize("failing_step", [0, 1, 2], ids=["jwt", "drm-key", "licence"])
def test_a_widevine_licence_outage_is_retryable(
    failing_step: int, assert_retryable_outage: Callable[..., None]
) -> None:
    responses = [*drm_key_responses(), FakeResponse(content=b"licence-bytes")]
    responses[failing_step] = FakeResponse(status_code=503)
    service = make_service("CO1211V001S00", *responses[: failing_step + 1])

    with pytest.raises(ProviderUnavailableError) as raised:
        service.get_widevine_license(
            challenge=b"challenge-bytes", title=SimpleNamespace(id="CO1211V001S00"), track=SimpleNamespace()
        )

    assert_retryable_outage(raised.value)


def show_episode_with_cues(cues: object) -> Episode:
    item = {**catalogue_episode("CO1211V001S00", 1, 1, "Copious Totes"), "cuePoints": cues}
    service = make_service(
        "bad-company", FakeResponse(payload=show_payload(selected=season_payload(1, item))), kind="show"
    )
    [episode] = service.get_titles()
    return episode


def test_get_chapters_maps_catalogue_cue_points_in_seconds() -> None:
    episode = show_episode_with_cues(
        [
            {"type": "end-credits", "start": 1507, "end": 1563},
            {"type": "recap", "start": 0, "end": 42},
            {"type": "opening-credits", "start": 42, "end": 72},
        ]
    )

    chapters = make_service("bad-company", kind="show").get_chapters(episode)

    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", "Recap"),
        ("00:00:42.000", "Intro"),
        ("00:25:07.000", "Credits"),
    ]


def test_get_chapters_skips_malformed_unknown_and_repeated_cue_points() -> None:
    episode = show_episode_with_cues(
        [
            "not-a-cue",
            {"type": "opening-credits", "start": "30"},
            {"type": "opening-credits", "start": True},
            {"type": "opening-credits", "start": -5},
            {"type": "advert", "start": 600},
            {"type": "opening-credits", "start": 30, "end": 60},
            {"type": "recap", "start": 30, "end": 60},
        ]
    )

    chapters = make_service("bad-company", kind="show").get_chapters(episode)

    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", None),
        ("00:00:30.000", "Intro"),
    ]


def test_get_chapters_skips_cue_points_past_the_chapter_time_limit() -> None:
    episode = show_episode_with_cues(
        [
            {"type": "opening-credits", "start": 30},
            {"type": "end-credits", "start": 360000},
        ]
    )

    chapters = make_service("bad-company", kind="show").get_chapters(episode)

    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", None),
        ("00:00:30.000", "Intro"),
    ]


@pytest.mark.parametrize("cues", [None, [], "not-a-list"])
def test_get_chapters_is_empty_without_catalogue_cue_points(cues: object) -> None:
    episode = show_episode_with_cues(cues)

    assert list(make_service("bad-company", kind="show").get_chapters(episode)) == []


def test_get_chapters_is_empty_for_a_programme_resolved_video() -> None:
    service = make_service("CO1211V001S00", FakeResponse(payload=program_payload()))
    [episode] = service.get_titles()

    chapters = service.get_chapters(episode)

    assert isinstance(chapters, Chapters)
    assert list(chapters) == []


def test_artwork_is_populated_across_search_show_movie_and_direct_episode() -> None:
    from downstream.downloader.core.wire import serialize_title

    search_item = search_show_item("Bluey", "bluey", 153)
    search_item["thumbnails"] = {
        "portraitTitled": "https://cdn.iview.abc.net.au/thumbs/i/X0_portrait_titled.jpg",
        "portrait": "https://cdn.iview.abc.net.au/thumbs/i/X0_portrait.jpg",
    }
    bad_search = search_show_item("Broken", "broken", 1)
    bad_search["thumbnail"] = "http://insecure.example/broken.jpg"
    search_svc = make_service("bluey", search_response(search_item, bad_search), kind="query")
    results = list(search_svc.search())
    assert results[0].image == "https://cdn.iview.abc.net.au/thumbs/i/X0_portrait_titled.jpg"
    assert results[0].to_dict()["image"] == "https://cdn.iview.abc.net.au/thumbs/i/X0_portrait_titled.jpg"
    assert results[1].image is None

    ep_item = catalogue_episode("CH1702Q005S00", 1, 5, "Shadowlands")
    ep_item["images"] = [
        {
            "url": "https://cdn.iview.abc.net.au/thumbs/i/X0_show_portrait.jpg",
            "type": "portrait-titled",
            "_source": "show",
        },
        {
            "url": "https://cdn.iview.abc.net.au/thumbs/i/ep_still.jpg",
            "name": "episodeThumbnail",
            "type": "thumb",
            "_source": "video",
        },
    ]
    show = show_payload(seasons=1, selected=season_payload(1, ep_item))
    show["images"] = [
        {
            "url": "https://cdn.iview.abc.net.au/thumbs/i/X0_show_portrait.jpg",
            "type": "portrait-titled",
            "_source": "show",
        },
        {
            "url": "https://cdn.iview.abc.net.au/thumbs/i/X0_show_thumb.jpg",
            "type": "thumb",
            "_source": "show",
        },
    ]
    show_svc = make_service("bluey", FakeResponse(payload=show), kind="show")
    ep = show_svc.get_titles()[0]
    serialized_ep = serialize_title(ep, show_svc)
    assert serialized_ep["cover_url"] == "https://cdn.iview.abc.net.au/thumbs/i/ep_still.jpg"
    assert serialized_ep["series_cover_url"] == "https://cdn.iview.abc.net.au/thumbs/i/X0_show_portrait.jpg"

    movie_payload = program_payload(movie=True)
    movie_payload["thumbnail"] = "https://cdn.iview.abc.net.au/thumbs/i/movie_poster.jpg"
    movie_svc = make_service("ZW4899A001S00", FakeResponse(payload=movie_payload))
    serialized_movie = serialize_title(movie_svc.get_titles()[0], movie_svc)
    assert serialized_movie["cover_url"] == "https://cdn.iview.abc.net.au/thumbs/i/movie_poster.jpg"

    direct_ep_payload = program_payload(href="programs/bluey/CO1211V001S00")
    direct_ep_payload["thumbnail"] = "https://cdn.iview.abc.net.au/thumbs/i/direct_ep_still.jpg"
    matching_cat = catalogue_episode("CO1211V001S00", 1, 1, "Wood For The Trees")
    cat_show = show_payload(seasons=1, selected=season_payload(1, matching_cat))
    cat_show["images"] = [
        {"url": "https://cdn.iview.abc.net.au/thumbs/i/X0_show_portrait.jpg", "type": "portrait-titled"}
    ]
    direct_svc = make_service("CO1211V001S00", FakeResponse(payload=direct_ep_payload), FakeResponse(payload=cat_show))
    serialized_direct = serialize_title(direct_svc.get_titles()[0], direct_svc)
    assert serialized_direct["cover_url"] == "https://cdn.iview.abc.net.au/thumbs/i/direct_ep_still.jpg"
    assert serialized_direct["series_cover_url"] == "https://cdn.iview.abc.net.au/thumbs/i/X0_show_portrait.jpg"

    bad_movie = program_payload(movie=True)
    bad_movie["thumbnail"] = "http://not-https.example/movie.jpg"
    bad_movie_svc = make_service("ZW4899A001S00", FakeResponse(payload=bad_movie))
    assert serialize_title(bad_movie_svc.get_titles()[0], bad_movie_svc)["cover_url"] is None
