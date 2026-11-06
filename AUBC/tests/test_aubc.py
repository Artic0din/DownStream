import hashlib
import hmac
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from unshackle.core.services import load_service
from unshackle.core.titles import Movies, Series
from unshackle.core.tracks import Chapters, Subtitle, Tracks

AUBC_SOURCE = Path(__file__).parents[1] / "__init__.py"
AUBC_SPEC = importlib.util.spec_from_file_location("aubc_under_test", AUBC_SOURCE)
assert AUBC_SPEC and AUBC_SPEC.loader
aubc_module = importlib.util.module_from_spec(AUBC_SPEC)
AUBC_SPEC.loader.exec_module(aubc_module)
AUBC = aubc_module.AUBC


class FakeResponse:
    def __init__(self, *, payload: object | None = None, text: str = "") -> None:
        self.payload = payload
        self.text = text

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def program_payload(*, movie: bool = False, manifest_url: str = "https://media.example.test/master.m3u8") -> dict[str, object]:
    video_id = "ZW4899A001S00" if movie else "CO1211V001S00"
    return {
        "title": None if movie else "Series 1 Ep 1 Wood For The Trees",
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
                    "mpegdash": {"sd": "https://media.example.test/master.mpd"},
                },
                "captions": {"src-vtt": "https://media.example.test/captions.vtt"},
            },
        ],
    }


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
        },
        "device": "android-tablet",
    }
    return service


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "AUBC"
    assert service_class.cli.name == "AUBC"


def test_title_url_parser_accepts_canonical_show_and_video_urls() -> None:
    assert AUBC.parse_title_url(
        "https://iview.abc.net.au/show/utopia/series/1/video/CO1211V001S00"
    ) == ("video", "CO1211V001S00")
    assert AUBC.parse_title_url("https://iview.abc.net.au/video/MP2638H031C00GN1") == (
        "video",
        "MP2638H031C00GN1",
    )
    assert AUBC.parse_title_url("https://iview.abc.net.au/show/bad-company") == ("show", "bad-company")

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


def test_get_titles_maps_movie_metadata() -> None:
    service = make_service("ZW4899A001S00", FakeResponse(payload=program_payload(movie=True)))

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].id == "ZW4899A001S00"
    assert titles[0].name == "Spy Kids 3: Game Over"
    assert titles[0].year is None
    assert titles[0].description == "A movie."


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

    with patch.object(aubc_module.time, "time", return_value=1_700_000_000), patch.object(
        aubc_module.HLS, "from_url", side_effect=fake_from_url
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


def test_get_tracks_loads_stream_metadata_for_a_catalogue_episode() -> None:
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

    assert service.session.calls[1] == ("https://iview.example.test/api/programs/CO1211V001S00", {})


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


def test_get_chapters_returns_an_empty_collection() -> None:
    service = make_service("CO1211V001S00")

    assert isinstance(service.get_chapters(SimpleNamespace()), Chapters)
