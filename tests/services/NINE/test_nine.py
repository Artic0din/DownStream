from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from langcodes import Language

from downstream.services.NINE import NINE
from downstream.downloader.core.service import Service
from downstream.downloader.core.services import load_service
from downstream.downloader.core.tracks import Chapter, Chapters, Subtitle, Tracks


CONFIG = {
    "login_url": "https://login.nine.com.au",
    "client_id": "9nowdevice",
    "approval_url": "https://www.9now.com.au/activate",
    "brightcove": {
        "account_id": "4460760524001",
        "player_id": "default",
    },
    "endpoints": {
        "page": "https://www.9now.com.au/{path}",
        "player_config": "https://players.brightcove.net/{account_id}/{player_id}_default/config.json",
        "playback": "https://edge.api.brightcove.com/playback/v1/accounts/{account_id}/videos/{video_id}",
        "show": "https://tv-api.9now.com.au/v2/pages/tv-series/{show}?device=web",
        "season_episodes": (
            "https://tv-api.9now.com.au/v2/pages/tv-series/{show}/seasons/{season}/episodes?device=web&take=500"
        ),
        "search": "https://tv-api.9now.com.au/v2/pages/search?device=web",
    },
}

SEARCH_URL = "https://tv-api.9now.com.au/v2/pages/search?device=web"


def search_series_item(name: str, slug: str, seasons: int) -> dict[str, Any]:
    # Mirrors the live /v2/pages/search?q= capture of 2026-11-10: type "tv-series", name, slug,
    # description, episode/season counts, and a link.webUrl of "/<slug>".
    return {
        "type": "tv-series",
        "id": 5381,
        "name": name,
        "slug": slug,
        "description": f"{name} description.",
        "episodeCount": 126,
        "seasonCount": seasons,
        "genre": {"id": 1, "slug": "drama", "name": "Drama"},
        "link": {"type": "tv-series", "id": 5381, "webUrl": f"/{slug}"},
    }


def search_payload(*items: dict[str, Any], rail: str = "Search results") -> dict[str, Any]:
    return {"version": 3, "results": [{"title": rail, "count": len(items), "items": list(items)}]}


def curated_payload() -> dict[str, Any]:
    # The live no-match shape: the "Search results" rail is absent and curated rails return.
    return {
        "version": 3,
        "results": [
            {"title": "Featured Shows", "count": 1, "items": [search_series_item("Chances", "chances", 2)]},
            {"title": "Top Drama", "count": 1, "items": [search_series_item("Love My Way", "love-my-way", 3)]},
        ],
    }


def test_search_yields_the_live_shape_results() -> None:
    # DownStream's "Find it on 9Now" button: the tv-api search page's "Search results" rail,
    # one result per series, the id being a show URL get_titles accepts directly.
    session = FakeSession(
        {
            SEARCH_URL: FakeResponse(
                payload=search_payload(
                    search_series_item("Chances", "chances", 2),
                    search_series_item("Second Chance", "second-chance", 1),
                )
            )
        }
    )
    service = service_with("chances", session)

    results = list(service.search())

    assert [(result.id, result.title) for result in results] == [
        ("https://www.9now.com.au/chances", "Chances"),
        ("https://www.9now.com.au/second-chance", "Second Chance"),
    ]
    assert results[0].description == "Chances description."
    assert results[0].label == "2 seasons"
    assert results[1].label == "1 season"
    assert results[0].url == "https://www.9now.com.au/chances"
    _, called_url, kwargs = session.calls[0]
    assert called_url == SEARCH_URL
    assert kwargs["params"] == {"q": "chances"}


def test_search_ignores_curated_rails_when_nothing_matches() -> None:
    # Fail closed: a no-hit query returns curated rails instead of a "Search results" rail;
    # those are browse promotions, not matches, so the search must come back empty.
    session = FakeSession({SEARCH_URL: FakeResponse(payload=curated_payload())})
    service = service_with("xyzzy-not-a-show", session)

    assert list(service.search()) == []


def test_search_skips_items_without_a_name_or_valid_show_link() -> None:
    episode_item = {
        "type": "episode",
        "name": "Chances: Series 2 Episode 3",
        "link": {"type": "episode", "webUrl": "/chances/season-2/episode-3"},
    }
    no_name = {"type": "tv-series", "slug": "ghost", "link": {"webUrl": "/ghost"}}
    bad_slug = search_series_item("Bad Slug", "nested/path", 1)  # SHOW_RE takes one path segment
    session = FakeSession(
        {
            SEARCH_URL: FakeResponse(
                payload=search_payload(episode_item, no_name, bad_slug, search_series_item("Chances", "chances", 2))
            )
        }
    )
    service = service_with("chances", session)

    assert [result.title for result in service.search()] == ["Chances"]


def test_search_deduplicates_shows_across_rails() -> None:
    payload = {
        "version": 3,
        "results": [
            {"title": "Search results", "count": 1, "items": [search_series_item("Chances", "chances", 2)]},
            {"title": "Search results", "count": 1, "items": [search_series_item("Chances", "chances", 2)]},
        ],
    }
    session = FakeSession({SEARCH_URL: FakeResponse(payload=payload)})
    service = service_with("chances", session)

    assert [result.id for result in service.search()] == ["https://www.9now.com.au/chances"]


class FakeResponse:
    def __init__(
        self,
        *,
        text: str = "",
        payload: dict[str, Any] | None = None,
        content: bytes = b"",
        status_code: int = 200,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.payload = payload
        self.content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        if self.payload is None:
            raise AssertionError("No JSON payload configured")
        return self.payload


class FakeSession:
    def __init__(self, responses: dict[str, FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses[url]

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses[url]


def flight_page(payload: dict[str, Any]) -> str:
    flight_data = ["$", "$L17", None, {"payload": payload}]
    chunk = f"17:{json.dumps(flight_data)}\n"
    return f"<script>self.__next_f.push({json.dumps([1, chunk])})</script>"


def service_with(title: str, session: FakeSession) -> NINE:
    service = object.__new__(NINE)
    service.title = title
    service.config = CONFIG
    service.session = session
    service._chapters = {}
    service._license_urls = {}
    service._policy_key = None
    return service


def title_payload() -> dict[str, Any]:
    episodes = [
        {
            "id": 167923,
            "name": "Episode 1",
            "displayName": "Episode 1",
            "description": "The first episode.",
            "episodeNumber": 1,
            "availability": "2026-10-31T11:00:00.000Z",
            "airDate": "2026-10-31T11:00:00.000Z",
            "hasCaptions": True,
            "video": {"brightcoveId": "6405468467112", "drm": True},
        },
        {
            "id": 167924,
            "name": "Episode 2",
            "displayName": "A New Start",
            "description": "The second episode.",
            "episodeNumber": 2,
            "availability": "2026-11-01T11:00:00.000Z",
            "airDate": None,
            "hasCaptions": False,
            "video": {"brightcoveId": "6405468467113", "drm": False},
        },
    ]
    return {
        "tvSeries": {"name": "Chances"},
        "season": {"seasonNumber": 1},
        "episode": episodes[0],
        "episodes": {"items": episodes},
    }


def test_downloader_discovers_nine_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "NINE" / "__init__.py"
    )

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "NINE"
    assert NINE.cli.name == "NINE"
    assert NINE.GEOFENCE == ("AU",)


def test_get_titles_maps_the_current_season() -> None:
    page_url = "https://www.9now.com.au/chances/season-1/episode-1"
    session = FakeSession({page_url: FakeResponse(text=flight_page(title_payload()))})
    service = service_with(page_url, session)

    titles = service.get_titles()

    assert len(titles) == 2
    assert titles[0].id == "167923"
    assert titles[0].title == "Chances"
    assert titles[0].season == 1
    assert titles[0].number == 1
    # Season 1 is numbered, so the air date must not replace SxxExx in the file name.
    assert titles[0].air_date is None
    assert titles[0].year is None
    assert titles[0].folder_season() == "S01"
    assert "S01E01" in str(titles[0])
    assert "2026" not in str(titles[0])
    assert titles[0].data == {"brightcove_id": "6405468467112"}
    assert titles[1].name == "A New Start"
    assert titles[1].year is None
    assert session.calls == [("GET", page_url, {})]


def test_get_titles_rejects_non_9now_urls_before_requesting() -> None:
    session = FakeSession({})
    service = service_with("https://example.com/chances/season-1/episode-1", session)

    with pytest.raises(ValueError, match="9Now episode URL"):
        service.get_titles()

    assert session.calls == []


SHOW_API = "https://tv-api.9now.com.au/v2/pages/tv-series/travel-guides?device=web"


def season_api(season: str) -> str:
    return f"https://tv-api.9now.com.au/v2/pages/tv-series/travel-guides/seasons/{season}/episodes?device=web&take=500"


def season_payload(season_number: int, *episode_numbers: int) -> dict[str, Any]:
    return {
        "tvSeries": {"name": "Travel Guides"},
        "season": {"seasonNumber": season_number},
        "episodes": {
            "items": [
                {
                    "id": season_number * 100 + number,
                    "displayName": f"Ep {number}",
                    "episodeNumber": number,
                    "airDate": "2017-02-14T11:00:00.000Z",
                    "video": {"brightcoveId": f"bc-{season_number}-{number}"},
                }
                for number in episode_numbers
            ]
        },
    }


@pytest.mark.parametrize(
    ("air_date", "local_date", "year"),
    [
        ("2026-11-17T21:00:00.000Z", "2026-11-18", 2026),
        ("2026-05-07T14:00:00.000Z", "2026-05-08", 2026),
        ("2025-12-31T14:00:00.000Z", "2026-01-01", 2026),
        ("2026-11-17T11:00:00.000Z", "2026-11-17", 2026),
        # 13:30Z is 00:30 next day in daylight time (+11) but 23:30 same day in standard time (+10).
        ("2026-11-17T13:30:00.000Z", "2026-11-18", 2026),
        ("2026-05-17T13:30:00.000Z", "2026-05-17", 2026),
    ],
)
def test_air_date_is_the_melbourne_local_date_of_the_utc_instant(air_date: str, local_date: str, year: int) -> None:
    payload = season_payload(2026, 1)
    payload["episodes"]["items"][0]["airDate"] = air_date
    show = {"seasons": [{"slug": "2026", "seasonNumber": 2026, "episodeCount": 1}]}
    session = FakeSession(
        {
            SHOW_API: FakeResponse(payload=show),
            season_api("2026"): FakeResponse(payload=payload),
        }
    )

    titles = service_with("https://www.9now.com.au/travel-guides", session).get_titles()

    assert titles[0].air_date is not None
    assert titles[0].air_date.isoformat() == local_date
    assert titles[0].year == year


def test_unparseable_air_time_keeps_the_first_ten_characters() -> None:
    payload = season_payload(2026, 1)
    payload["episodes"]["items"][0]["airDate"] = "2026-11-18T25:00:00.000Z"
    show = {"seasons": [{"slug": "2026", "seasonNumber": 2026, "episodeCount": 1}]}
    session = FakeSession({SHOW_API: FakeResponse(payload=show), season_api("2026"): FakeResponse(payload=payload)})

    titles = service_with("https://www.9now.com.au/travel-guides", session).get_titles()

    assert titles[0].air_date is not None
    assert titles[0].air_date.isoformat() == "2026-11-18"
    assert titles[0].year == 2026


def test_config_declares_the_endpoints_the_service_uses() -> None:
    config = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "downstream" / "services" / "NINE" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )

    assert config == CONFIG


@pytest.mark.parametrize(
    "show_url",
    [
        "https://www.9now.com.au/travel-guides",
        "https://www.9now.com.au/travel-guides/",
        "https://9now.com.au/travel-guides",
    ],
)
def test_show_url_builds_a_catalogue_across_seasons(show_url: str) -> None:
    show = {
        "seasons": [
            {"slug": "season-2", "seasonNumber": 2, "episodeCount": 1},
            {"slug": "2016", "seasonNumber": 2016, "episodeCount": 0},
            {"slug": "season-1", "seasonNumber": 1, "episodeCount": 2},
        ]
    }
    session = FakeSession(
        {
            SHOW_API: FakeResponse(payload=show),
            season_api("season-2"): FakeResponse(payload=season_payload(2, 1)),
            season_api("season-1"): FakeResponse(payload=season_payload(1, 1, 2)),
        }
    )
    service = service_with(show_url, session)

    titles = service.get_titles()

    assert [(title.title, title.season, title.number) for title in titles] == [
        ("Travel Guides", 1, 1),
        ("Travel Guides", 1, 2),
        ("Travel Guides", 2, 1),
    ]
    assert titles[0].id == "0101"
    assert titles[0].air_date is None
    assert titles[0].folder_season() == "S01"
    assert "S01E01" in str(titles[0])
    assert titles[0].data == {"brightcove_id": "bc-1-1"}
    # A season the API reports as empty is never requested.
    assert [call[1] for call in session.calls] == [SHOW_API, season_api("season-2"), season_api("season-1")]


def test_year_numbered_season_keeps_the_air_date() -> None:
    show = {"seasons": [{"slug": "2017", "seasonNumber": 2017, "episodeCount": 1}]}
    session = FakeSession(
        {
            SHOW_API: FakeResponse(payload=show),
            season_api("2017"): FakeResponse(payload=season_payload(2017, 1)),
        }
    )

    titles = service_with("https://www.9now.com.au/travel-guides", session).get_titles()

    assert titles[0].season == 2017
    assert titles[0].air_date is not None
    assert titles[0].air_date.isoformat() == "2017-02-14"
    assert titles[0].folder_season() == "2017"
    assert "2017" in str(titles[0])
    assert "S2017E01" not in str(titles[0])


def test_wanted_selects_one_episode_from_a_show_catalogue() -> None:
    show = {"seasons": [{"slug": "season-1", "seasonNumber": 1, "episodeCount": 2}]}
    session = FakeSession(
        {
            SHOW_API: FakeResponse(payload=show),
            season_api("season-1"): FakeResponse(payload=season_payload(1, 1, 2)),
        }
    )

    titles = service_with("https://www.9now.com.au/travel-guides", session).get_titles()

    assert [title.id for title in titles if title.matches_wanted(["1x1"])] == ["0101"]


def test_unknown_show_is_rejected_with_a_clear_error() -> None:
    session = FakeSession({SHOW_API: FakeResponse(status_code=404)})
    service = service_with("https://www.9now.com.au/travel-guides", session)

    with pytest.raises(ValueError, match="9Now show not found: travel-guides"):
        service.get_titles()


@pytest.mark.parametrize(
    "show",
    [
        {},
        {"seasons": []},
        {"seasons": [{"slug": "season-1", "seasonNumber": 1, "episodeCount": 0}]},
    ],
)
def test_show_without_available_episodes_is_rejected(show: dict[str, Any]) -> None:
    session = FakeSession({SHOW_API: FakeResponse(payload=show)})
    service = service_with("https://www.9now.com.au/travel-guides", session)

    with pytest.raises(ValueError, match="9Now show has no available episodes"):
        service.get_titles()


@pytest.mark.parametrize(
    "url",
    [
        "https://www.9now.com.au/",
        "https://www.9now.com.au/travel-guides/season-1",
        "https://www.9now.com.au/travel-guides?tab=clips",
        "http://www.9now.com.au/travel-guides",
        "https://example.com/travel-guides",
    ],
)
def test_unsupported_urls_are_rejected_before_requesting(url: str) -> None:
    session = FakeSession({})
    service = service_with(url, session)

    with pytest.raises(ValueError, match="9Now show URL"):
        service.get_titles()
    assert session.calls == []


def test_episode_url_with_a_player_query_or_fragment_lists_the_season() -> None:
    # A browser-copied player URL carries ?autoplay=1 or a #fragment; neither
    # changes which episode the path names. Show URLs keep rejecting queries:
    # there a query like ?tab=clips selects different page content.
    page_url = "https://www.9now.com.au/chances/season-1/episode-1"
    for title in (f"{page_url}?autoplay=1", f"{page_url}#play"):
        session = FakeSession({page_url: FakeResponse(text=flight_page(title_payload()))})
        service = service_with(title, session)

        titles = service.get_titles()

        assert [episode.id for episode in titles] == ["167923", "167924"]
        assert session.calls == [("GET", page_url, {})]


def test_get_tracks_uses_brightcove_playback_and_adds_captions() -> None:
    player_url = "https://players.brightcove.net/4460760524001/default_default/config.json"
    playback_url = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/6405468467112"
    manifest_url = "https://media.example.test/manifest.mpd"
    caption_url = "http://media.example.test/captions.vtt"
    session = FakeSession(
        {
            player_url: FakeResponse(payload={"video_cloud": {"policy_key": "policy"}}),
            playback_url: FakeResponse(
                payload={
                    "sources": [
                        {
                            "type": "application/dash+xml",
                            "src": "http://media.example.test/manifest.mpd",
                            "key_systems": {
                                "com.widevine.alpha": {"license_url": "https://license.example.test/widevine"},
                                "com.microsoft.playready": {"license_url": "https://license.example.test/playready"},
                            },
                        },
                        {
                            "type": "application/dash+xml",
                            "src": manifest_url,
                            "key_systems": {
                                "com.widevine.alpha": {"license_url": "https://license.example.test/widevine"},
                                "com.microsoft.playready": {"license_url": "https://license.example.test/playready"},
                            },
                        },
                    ],
                    "text_tracks": [
                        {
                            "id": "caption-en",
                            "kind": "captions",
                            "srclang": "en",
                            "mime_type": "text/webvtt",
                            "src": caption_url,
                        },
                        {"id": "thumbs", "kind": "metadata", "src": "https://media.example.test/thumbs.vtt"},
                    ],
                    "duration": 1_800_000,
                    "cue_points": [
                        {"type": "CODE", "name": "Recap", "time": 12.5},
                        {"type": "CODE", "name": "Intro Start", "time": 70},
                        {"type": "CODE", "name": "Chapter 1", "time": 300},
                        {"type": "CODE", "name": "Credits", "time": 300},
                        {"type": "CODE", "name": "Chapter 2 internal", "time": 600},
                        {"type": "CODE", "name": "Credits Start", "time": 1_740.25},
                        {"type": "CODE", "name": "Intro", "time": 0},
                        {"type": "AD", "name": "Intro", "time": 20},
                        {"type": "CODE", "name": "Advertisement", "time": 600},
                        {"type": "CODE", "name": "Chapter 2", "time": "invalid"},
                        {"type": "CODE", "name": "Chapter 3", "time": 1_900},
                        {"type": "CODE", "name": "Chapter 4", "time": 1e308},
                    ],
                }
            ),
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    title = SimpleNamespace(data={"brightcove_id": "6405468467112"}, language=Language.get("en-AU"))
    manifest_tracks = Tracks(
        Subtitle(
            url="https://media.example.test/captions.vtt",
            language="en",
            codec=Subtitle.Codec.WebVTT,
        )
    )
    manifest = SimpleNamespace(to_tracks=lambda **_: manifest_tracks)

    with patch("downstream.services.NINE.DASH.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    from_url.assert_called_once_with(url=manifest_url, session=session)
    assert len(tracks.subtitles) == 1
    assert tracks.subtitles[0].url == "https://media.example.test/captions.vtt"
    assert tracks.subtitles[0].codec.name == "WebVTT"
    assert tracks.subtitles[0].cc is True
    assert service._license_urls == {
        "com.widevine.alpha": "https://license.example.test/widevine",
        "com.microsoft.playready": "https://license.example.test/playready",
    }
    assert [(chapter.timestamp, chapter.name) for chapter in service.get_chapters(title)] == [
        ("00:00:00.000", "Intro"),
        ("00:00:12.500", "Recap"),
        ("00:01:10.000", "Intro"),
        ("00:05:00.000", "Chapter 1"),
        ("00:29:00.250", "Credits"),
    ]
    assert session.calls[1] == ("GET", playback_url, {"headers": {"Accept": "application/json;pk=policy"}})


def test_playback_chapters_skip_unrepresentable_numeric_metadata() -> None:
    chapters = NINE._playback_chapters(
        {
            "duration": 10**400,
            "cue_points": [
                {"type": "CODE", "name": "Intro", "time": 10**400},
                {"type": "CODE", "name": "Chapter 2", "time": 30},
                {"type": "CODE", "name": "Chapter 3: The Return", "time": 45},
                {"type": "CODE", "name": "Chapter 4: \ud800", "time": 60},
            ],
        }
    )

    assert [(chapter.timestamp, chapter.name) for chapter in chapters] == [
        ("00:00:00.000", None),
        ("00:00:30.000", "Chapter 2"),
        ("00:00:45.000", "Chapter 3: The Return"),
    ]


def test_failed_playback_does_not_replace_cached_chapters() -> None:
    playback_url = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/6405468467112"
    manifest_url = "https://media.example.test/manifest.mpd"
    session = FakeSession(
        {
            playback_url: FakeResponse(
                payload={
                    "sources": [{"type": "application/dash+xml", "src": manifest_url}],
                    "cue_points": [],
                }
            )
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    service._policy_key = "policy"
    service._chapters["6405468467112"] = Chapters([Chapter(1_000, "Existing")])
    title = SimpleNamespace(data={"brightcove_id": "6405468467112"}, language=Language.get("en-AU"))

    with (
        patch("downstream.services.NINE.DASH.from_url", side_effect=ValueError("invalid manifest")),
        pytest.raises(ValueError, match="9Now returned an invalid DASH manifest"),
    ):
        service.get_tracks(title)

    assert [(chapter.timestamp, chapter.name) for chapter in service.get_chapters(title)] == [
        ("00:00:00.000", None),
        ("00:00:01.000", "Existing"),
    ]


def test_get_tracks_caches_the_brightcove_policy_key_across_episodes() -> None:
    # The policy key is account/player-scoped, not per video: a season run must
    # not re-fetch the identical player configuration for every episode.
    player_url = "https://players.brightcove.net/4460760524001/default_default/config.json"
    playback_one = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/6405468467112"
    playback_two = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/6405468467113"
    playback_payload = {
        "sources": [{"type": "application/dash+xml", "src": "https://media.example.test/manifest.mpd"}],
        "text_tracks": [],
    }
    session = FakeSession(
        {
            player_url: FakeResponse(payload={"video_cloud": {"policy_key": "policy"}}),
            playback_one: FakeResponse(payload=playback_payload),
            playback_two: FakeResponse(payload=playback_payload),
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch("downstream.services.NINE.DASH.from_url", return_value=manifest):
        service.get_tracks(SimpleNamespace(data={"brightcove_id": "6405468467112"}, language=Language.get("en-AU")))
        service.get_tracks(SimpleNamespace(data={"brightcove_id": "6405468467113"}, language=Language.get("en-AU")))

    assert [url for _method, url, _kwargs in session.calls].count(player_url) == 1
    assert session.calls[0] == ("GET", player_url, {})


def test_get_tracks_prefers_an_https_source_with_the_most_key_systems() -> None:
    player_url = "https://players.brightcove.net/4460760524001/default_default/config.json"
    playback_url = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/6405468467112"
    licence = {"license_url": "https://license.example.test/drm"}
    session = FakeSession(
        {
            player_url: FakeResponse(payload={"video_cloud": {"policy_key": "policy"}}),
            playback_url: FakeResponse(
                payload={
                    "sources": [
                        {
                            "type": "application/dash+xml",
                            "src": "http://media.example.test/insecure.mpd",
                            "key_systems": {"com.widevine.alpha": licence, "com.microsoft.playready": licence},
                        },
                        {"type": "application/dash+xml", "src": "https://media.example.test/clear.mpd"},
                        {
                            "type": "application/dash+xml",
                            "src": "https://media.example.test/widevine.mpd",
                            "key_systems": {"com.widevine.alpha": licence},
                        },
                        {
                            "type": "application/dash+xml",
                            "src": "https://media.example.test/both.mpd",
                            "key_systems": {"com.widevine.alpha": licence, "com.microsoft.playready": licence},
                        },
                    ],
                    "text_tracks": [],
                }
            ),
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    manifest = SimpleNamespace(to_tracks=lambda **_: Tracks())

    with patch("downstream.services.NINE.DASH.from_url", return_value=manifest) as from_url:
        service.get_tracks(SimpleNamespace(data={"brightcove_id": "6405468467112"}, language=Language.get("en-AU")))

    from_url.assert_called_once_with(url="https://media.example.test/both.mpd", session=session)
    assert set(service._license_urls) == {"com.widevine.alpha", "com.microsoft.playready"}


def test_get_tracks_rejects_non_https_provider_urls() -> None:
    player_url = "https://players.brightcove.net/4460760524001/default_default/config.json"
    playback_url = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/6405468467112"
    session = FakeSession(
        {
            player_url: FakeResponse(payload={"video_cloud": {"policy_key": "policy"}}),
            playback_url: FakeResponse(
                payload={
                    "sources": [{"type": "application/dash+xml", "src": "http://127.0.0.1/manifest.mpd"}],
                    "text_tracks": [],
                }
            ),
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    title = SimpleNamespace(data={"brightcove_id": "6405468467112"}, language=Language.get("en-AU"))

    with pytest.raises(ValueError, match="manifest URL must use HTTPS"):
        service.get_tracks(title)


def test_drm_hooks_send_the_challenge_to_the_matching_endpoint() -> None:
    widevine_url = "https://license.example.test/widevine"
    playready_url = "https://license.example.test/playready"
    session = FakeSession(
        {
            widevine_url: FakeResponse(content=b"widevine-response"),
            playready_url: FakeResponse(content=b"playready-response"),
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    service._license_urls = {
        "com.widevine.alpha": widevine_url,
        "com.microsoft.playready": playready_url,
    }

    widevine = service.get_widevine_license(challenge=b"widevine-challenge", title=None, track=None)
    playready = service.get_playready_license(challenge=b"playready-challenge", title=None, track=None)

    assert widevine == b"widevine-response"
    assert playready == b"playready-response"
    assert session.calls == [
        (
            "POST",
            widevine_url,
            {"data": b"widevine-challenge", "headers": {"Content-Type": "application/octet-stream"}},
        ),
        (
            "POST",
            playready_url,
            {"data": b"playready-challenge", "headers": {"Content-Type": "text/xml; charset=utf-8"}},
        ),
    ]


def test_get_chapters_returns_an_empty_collection() -> None:
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", FakeSession({}))

    assert isinstance(service.get_chapters(SimpleNamespace()), Chapters)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://",
        "https://:pass@cdn.example/master.mpd",
        "https://evil.example\\@cdn.example/master.mpd",
    ],
)
def test_https_url_rejects_empty_host_userinfo_and_backslash(bad_url: str) -> None:
    with pytest.raises(ValueError, match="9Now manifest URL must use HTTPS"):
        NINE._https_url(bad_url, "manifest")


def test_artwork_is_populated_across_search_show_and_episode_page() -> None:
    from downstream.downloader.core.wire import serialize_title

    good_item = search_series_item("The Block", "the-block", 22)
    good_item["image"] = {
        "sizes": {
            "w480": "https://imageresizer.static9.net.au/sig/480x0/show.png",
            "w1280": "https://imageresizer.static9.net.au/sig/1280x0/show.png",
        }
    }
    bad_item = search_series_item("Broken", "broken", 1)
    bad_item["image"] = {"sizes": {"w1280": "http://insecure.example/show.png"}}
    search_svc = service_with(
        "block", FakeSession({SEARCH_URL: FakeResponse(payload=search_payload(good_item, bad_item))})
    )
    results = list(search_svc.search())
    assert results[0].image == "https://imageresizer.static9.net.au/sig/1280x0/show.png"
    assert results[1].image is None

    season_payload = {
        "tvSeries": {
            "name": "The Block",
            "image": {"sizes": {"w1280": "https://imageresizer.static9.net.au/sig/1280x0/series.png"}},
        },
        "season": {"seasonNumber": 22},
        "episodes": {
            "items": [
                {
                    "id": 9001,
                    "episodeNumber": 1,
                    "name": "Auction",
                    "image": {"sizes": {"w1280": "https://imageresizer.static9.net.au/sig/1280x0/ep1.png"}},
                    "video": {"brightcoveId": "6405468467112"},
                }
            ]
        },
    }
    show_url = "https://tv-api.9now.com.au/v2/pages/tv-series/the-block?device=web"
    season_url = (
        "https://tv-api.9now.com.au/v2/pages/tv-series/the-block/seasons/season-22/episodes?device=web&take=500"
    )
    show_svc = service_with(
        "https://www.9now.com.au/the-block",
        FakeSession(
            {
                show_url: FakeResponse(payload={"seasons": [{"slug": "season-22", "episodeCount": 1}]}),
                season_url: FakeResponse(payload=season_payload),
            }
        ),
    )
    serialized_ep = serialize_title(show_svc.get_titles()[0], show_svc)
    assert serialized_ep["cover_url"] == "https://imageresizer.static9.net.au/sig/1280x0/ep1.png"
    assert serialized_ep["series_cover_url"] == "https://imageresizer.static9.net.au/sig/1280x0/series.png"


def test_interleaved_get_tracks_scopes_license_urls_per_title() -> None:
    player_url = "https://players.brightcove.net/4460760524001/default_default/config.json"
    playback_one = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/1111"
    playback_two = "https://edge.api.brightcove.com/playback/v1/accounts/4460760524001/videos/2222"
    lic_one = "https://license.example.test/ep1"
    lic_two = "https://license.example.test/ep2"
    session = FakeSession(
        {
            player_url: FakeResponse(payload={"video_cloud": {"policy_key": "policy"}}),
            playback_one: FakeResponse(
                payload={
                    "sources": [
                        {
                            "type": "application/dash+xml",
                            "src": "https://media.example.test/ep1.mpd",
                            "key_systems": {"com.widevine.alpha": {"license_url": lic_one}},
                        }
                    ],
                    "text_tracks": [],
                }
            ),
            playback_two: FakeResponse(
                payload={
                    "sources": [
                        {
                            "type": "application/dash+xml",
                            "src": "https://media.example.test/ep2.mpd",
                            "key_systems": {"com.widevine.alpha": {"license_url": lic_two}},
                        }
                    ],
                    "text_tracks": [],
                }
            ),
            lic_one: FakeResponse(content=b"lic-ep1"),
            lic_two: FakeResponse(content=b"lic-ep2"),
        }
    )
    service = service_with("https://www.9now.com.au/chances/season-1/episode-1", session)
    ep1 = SimpleNamespace(data={"brightcove_id": "1111"}, language=Language.get("en-AU"))
    ep2 = SimpleNamespace(data={"brightcove_id": "2222"}, language=Language.get("en-AU"))

    with patch(
        "downstream.services.NINE.DASH.from_url",
        side_effect=[
            SimpleNamespace(
                to_tracks=lambda **_: Tracks(
                    [Subtitle(url="https://m.test/1.vtt", language="en", codec=Subtitle.Codec.WebVTT)]
                )
            ),
            SimpleNamespace(
                to_tracks=lambda **_: Tracks(
                    [Subtitle(url="https://m.test/2.vtt", language="en", codec=Subtitle.Codec.WebVTT)]
                )
            ),
        ],
    ):
        tracks_one = service.get_tracks(ep1)
        tracks_two = service.get_tracks(ep2)

    assert service.get_widevine_license(challenge=b"c1", title=ep1, track=next(iter(tracks_one))) == b"lic-ep1"
    assert service.get_widevine_license(challenge=b"c2", title=ep2, track=next(iter(tracks_two))) == b"lic-ep2"
    unprepared = SimpleNamespace(data={"brightcove_id": "3333"}, language=Language.get("en-AU"))
    with pytest.raises(RuntimeError, match="licence URL"):
        service.get_widevine_license(challenge=b"c3", title=unprepared, track=SimpleNamespace(data={}))
    missing_id_title = SimpleNamespace(data={}, language=Language.get("en-AU"))
    with pytest.raises(RuntimeError, match="licence URL"):
        service.get_widevine_license(challenge=b"c4", title=missing_id_title, track=SimpleNamespace(data={}))


def test_provider_get_rejects_plain_http_for_authenticated_requests() -> None:
    session = FakeSession({})
    service = service_with("https://www.9now.com.au/chances", session)
    service._access_token = "secret-token"

    with pytest.raises(ValueError, match="untrusted host|HTTPS"):
        service._provider_get("http://tv-api.9now.com.au/v2/pages/tv-series/chances?device=web")

    assert session.calls == []


def test_show_episodes_and_get_tracks_reject_traversal_slugs_and_video_ids() -> None:
    show_url = "https://tv-api.9now.com.au/v2/pages/tv-series/chances?device=web"
    session = FakeSession(
        {
            show_url: FakeResponse(payload={"seasons": [{"slug": "../admin", "episodeCount": 1}]}),
        }
    )
    service = service_with("https://www.9now.com.au/chances", session)
    service._policy_key = "policy"

    with pytest.raises(ValueError, match="season slug"):
        service.get_titles()

    with pytest.raises(ValueError, match="Brightcove video ID"):
        service.get_tracks(SimpleNamespace(data={"brightcove_id": "../other"}, language=Language.get("en-AU")))

    bad_episode_svc = service_with("https://www.9now.com.au/show/..%2fadmin/episode-1", FakeSession({}))
    with pytest.raises(ValueError, match="episode path"):
        bad_episode_svc.get_titles()


def test_season_episodes_rejects_bool_identifiers_and_numbers() -> None:
    service = service_with("https://www.9now.com.au/chances", FakeSession({}))
    base = {
        "tvSeries": {"name": "Chances"},
        "season": {"seasonNumber": 1},
        "episodes": {
            "items": [
                {"id": 1001, "episodeNumber": 1, "video": {"brightcoveId": "bc-1"}},
            ]
        },
    }

    with pytest.raises(ValueError, match="season number"):
        service._season_episodes({**base, "season": {"seasonNumber": True}})
    with pytest.raises(ValueError, match="episode ID"):
        service._season_episodes(
            {**base, "episodes": {"items": [{"id": True, "episodeNumber": 1, "video": {"brightcoveId": "bc-1"}}]}}
        )
    with pytest.raises(ValueError, match="episode number"):
        service._season_episodes(
            {**base, "episodes": {"items": [{"id": 1001, "episodeNumber": False, "video": {"brightcoveId": "bc-1"}}]}}
        )
