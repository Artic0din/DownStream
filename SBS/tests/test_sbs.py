import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import HTTPAdapter
from unshackle.core.credential import Credential
from unshackle.core.services import load_service
from unshackle.core.titles import Series
from unshackle.core.tracks import Chapters, Tracks

from SBS import SBS


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *payloads: object) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.headers: dict[str, str] = {}

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return FakeResponse(self.payloads.pop(0))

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
            "auth": "https://auth.example.test/login",
            "catalogue": "https://catalogue.example.test/tv-series/{slug}",
            "playback": "https://playback.example.test/stream/{id}",
        }
    }
    service._streams = {}
    service.access_token = None
    return service


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "SBS"
    assert service_class.cli.name == "SBS"
    assert service_class.AUTH_METHODS == ("credentials",)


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


def test_authenticate_exchanges_credentials_for_a_bearer_token() -> None:
    service = make_service({"accessToken": "access-token"})

    service.authenticate(credential=Credential("viewer@example.test", "example-password"))

    assert service.session.calls == [
        (
            "https://auth.example.test/login",
            {"json": {"email": "viewer@example.test", "password": "example-password"}},
        )
    ]
    assert "Authorization" not in service.session.headers
    assert service.access_token == "access-token"


def test_bearer_reaches_only_the_playback_api() -> None:
    manifest_url = "https://media.example.test/master.m3u8?signature=opaque"
    playback_url = "https://playback.example.test/stream/2496193091620"
    auth_url = "https://auth.example.test/login"
    adapter = RecordingAdapter(
        {
            auth_url: b'{"accessToken": "access-token"}',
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

    service.authenticate(credential=Credential("viewer@example.test", "password"))
    tracks = service.get_tracks(SimpleNamespace(id="2496193091620", language="en"))

    assert len(tracks.videos) == 1
    assert "Authorization" not in adapter.sent[manifest_url]
    assert "Authorization" not in adapter.sent[auth_url]
    assert adapter.sent[playback_url]["Authorization"] == "Bearer access-token"
    assert "Authorization" not in service.session.headers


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
    assert str(titles[0].language) == "en"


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
        {"accessToken": "access-token"},
        series_payload(),
        title_kind="series",
        title_id="code-of-silence-auslan",
    )
    service.authenticate(credential=Credential("viewer@example.test", "password"))

    service.get_titles()

    assert "Authorization" not in service.session.headers
    assert service.session.calls[1][1] == {"headers": {"Accept-Language": "en"}}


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

    monkeypatch.setattr("SBS.HLS.from_url", fake_from_url)

    tracks = service.get_tracks(title)

    assert tracks is manifest_tracks
    assert str(parsed.pop("language")) == "en"
    assert parsed == {
        "url": "https://media.example.test/master.m3u8?signature=opaque",
        "session": service.session,
    }
    assert len(tracks.subtitles) == 1
    assert tracks.subtitles[0].url == "https://media.example.test/captions.vtt?signature=opaque"
    assert tracks.subtitles[0].cc is True
    assert tracks.subtitles[0].codec.name == "WebVTT"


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


def test_get_chapters_returns_an_empty_collection() -> None:
    service = make_service()

    assert isinstance(service.get_chapters(SimpleNamespace()), Chapters)
