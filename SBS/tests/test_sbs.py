from pathlib import Path
from types import SimpleNamespace

import pytest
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


def make_service(*payloads: object) -> SBS:
    service = object.__new__(SBS)
    service.mpx_media_id = "2496193091620"
    service.session = FakeSession(*payloads)
    service.config = {
        "endpoints": {
            "auth": "https://auth.example.test/login",
            "playback": "https://playback.example.test/stream/{id}",
        }
    }
    service._streams = {}
    return service


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "SBS"
    assert service_class.cli.name == "SBS"
    assert service_class.AUTH_METHODS == ("credentials",)


def test_title_url_parser_requires_an_sbs_watch_url() -> None:
    assert SBS.parse_title_url("https://www.sbs.com.au/ondemand/watch/2496193091620") == "2496193091620"

    with pytest.raises(ValueError, match="SBS On Demand watch URL"):
        SBS.parse_title_url("https://example.com/ondemand/watch/2496193091620")


def test_authenticate_exchanges_credentials_for_a_bearer_token() -> None:
    service = make_service({"accessToken": "access-token"})

    service.authenticate(credential=Credential("viewer@example.test", "example-password"))

    assert service.session.calls == [
        (
            "https://auth.example.test/login",
            {"json": {"email": "viewer@example.test", "password": "example-password"}},
        )
    ]
    assert service.session.headers["Authorization"] == "Bearer access-token"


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
    assert parsed == {
        "url": "https://media.example.test/master.m3u8?signature=opaque",
        "session": service.session,
        "language": "und",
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
