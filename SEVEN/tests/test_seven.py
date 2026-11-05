from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from unshackle.core.services import load_service
from unshackle.core.titles import Movies, Series
from unshackle.core.tracks import Tracks

from SEVEN import SEVEN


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

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return FakeResponse(self.payloads.pop(0))


def content_payload(player_id: str = "MTYS05-006", show_type: str = "Series") -> dict[str, object]:
    return {
        "items": [
            {
                "componentData": {"componentType": "mediaPlayer"},
                "episodePlayerId": player_id,
                "videoType": "vod",
                "videoMetadata": {
                    "showType": show_type,
                    "showTitle": "Mighty Ships",
                    "videoTitle": "Umiak 1",
                    "seasonNumber": 5,
                    "episodeNumber": 6,
                },
            },
            {
                "componentData": {"componentType": "infoPanel"},
                "shortSynopsis": "A working vessel documentary.",
            },
        ]
    }


def playback_payload(reference_id: str = "MTYS05-006") -> dict[str, object]:
    return {
        "media": {
            "reference_id": reference_id,
            "sources": [
                {
                    "type": "application/x-mpegURL",
                    "src": "https://media.example/master.m3u8?ticket=opaque&rule=ads",
                }
            ],
        }
    }


def make_service(*payloads: object) -> SEVEN:
    service = object.__new__(SEVEN)
    service.title_path = "mighty-ships"
    service.episode_id = "MTYS05-006"
    service.session = FakeSession(*payloads)
    service.config = {
        "endpoints": {
            "content": "https://content.example/{path}",
            "playback": "https://playback.example",
        },
        "market_id": "4",
        "playback": {
            "app_id": "7plus",
            "account_id": 5303576322001,
            "device_type": "web",
            "platform_type": "web",
            "delivery_id": "csai",
        },
    }
    return service


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "SEVEN"
    assert service_class.cli.name == "SEVEN"


def test_title_url_parser_requires_a_7plus_episode_url() -> None:
    assert SEVEN.parse_title_url("https://7plus.com.au/mighty-ships?episode-id=MTYS05-006") == (
        "mighty-ships",
        "MTYS05-006",
    )

    with pytest.raises(ValueError, match="7plus episode URL"):
        SEVEN.parse_title_url("https://example.com/mighty-ships?episode-id=MTYS05-006")


def test_get_titles_maps_matching_series_metadata() -> None:
    service = make_service(content_payload())

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 1
    assert titles[0].id == "MTYS05-006"
    assert titles[0].title == "Mighty Ships"
    assert titles[0].season == 5
    assert titles[0].number == 6
    assert titles[0].name == "Umiak 1"
    assert titles[0].description == "A working vessel documentary."
    assert titles[0].data == {"video_type": "vod"}
    assert service.session.calls == [
        (
            "https://content.example/mighty-ships",
            {"params": {"episode-id": "MTYS05-006"}, "headers": {"market-id": "4"}},
        )
    ]


def test_get_titles_rejects_a_stale_page_identity() -> None:
    service = make_service(content_payload(player_id="DIFFERENT-001"))

    with pytest.raises(ValueError, match="returned DIFFERENT-001 instead of MTYS05-006"):
        service.get_titles()


def test_get_titles_maps_non_series_content_as_a_movie() -> None:
    service = make_service(content_payload(show_type="Movie"))

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].id == "MTYS05-006"
    assert titles[0].name == "Umiak 1"
    assert titles[0].description == "A working vessel documentary."


def test_get_tracks_validates_playback_and_disables_the_ad_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(content_payload(), playback_payload())
    title = service.get_titles()[0]
    expected_tracks = Tracks()
    parsed: dict[str, object] = {}

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            parsed["language"] = language
            return expected_tracks

    def fake_from_url(url: str, session: object) -> FakeManifest:
        parsed["url"] = url
        parsed["session"] = session
        return FakeManifest()

    monkeypatch.setattr("SEVEN.HLS.from_url", fake_from_url)

    assert service.get_tracks(title) is expected_tracks
    manifest_query = parse_qs(urlsplit(str(parsed["url"])).query, keep_blank_values=True)
    assert manifest_query == {"ticket": ["opaque"], "rule": [""]}
    assert parsed["session"] is service.session
    assert str(parsed["language"]) == "en"

    playback_call = service.session.calls[1]
    assert playback_call[0] == "https://playback.example"
    assert playback_call[1]["params"] == {
        "appId": "7plus",
        "deviceType": "web",
        "platformType": "web",
        "accountId": 5303576322001,
        "referenceId": "ref:MTYS05-006",
        "deliveryId": "csai",
        "videoType": "vod",
    }


def test_get_tracks_rejects_a_mismatched_playback_identity() -> None:
    service = make_service(content_payload(), playback_payload(reference_id="DIFFERENT-001"))
    title = service.get_titles()[0]

    with pytest.raises(ValueError, match="returned DIFFERENT-001 instead of MTYS05-006"):
        service.get_tracks(title)
