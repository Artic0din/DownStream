import hashlib
import hmac
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from unshackle.core.services import load_service
from unshackle.core.titles import Movies, Series
from unshackle.core.tracks import Chapters, Subtitle, Tracks

from AUBC import AUBC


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


def make_service(video_id: str, *responses: FakeResponse) -> AUBC:
    service = object.__new__(AUBC)
    service.video_id = video_id
    service.session = FakeSession(*responses)
    service.config = {
        "endpoints": {
            "metadata": "https://iview.example.test/api/programs/{id}",
            "signer": "https://iview.example.test/auth/hls/sign",
        },
        "device": "android-tablet",
    }
    return service


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "AUBC"
    assert service_class.cli.name == "AUBC"


def test_title_url_parser_requires_an_abc_iview_video_url() -> None:
    assert AUBC.parse_title_url(
        "https://iview.abc.net.au/show/utopia/series/1/video/CO1211V001S00"
    ) == "CO1211V001S00"
    assert AUBC.parse_title_url("https://iview.abc.net.au/video/MP2638H031C00GN1") == "MP2638H031C00GN1"

    with pytest.raises(ValueError, match="ABC iview video URL"):
        AUBC.parse_title_url("https://example.com/video/CO1211V001S00")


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

    with patch("AUBC.time.time", return_value=1_700_000_000), patch("AUBC.HLS.from_url", side_effect=fake_from_url):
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

    with patch("AUBC.HLS.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert len(tracks.subtitles) == 1
    assert tracks.subtitles[0].cc is True


def test_get_chapters_returns_an_empty_collection() -> None:
    service = make_service("CO1211V001S00")

    assert isinstance(service.get_chapters(SimpleNamespace()), Chapters)
