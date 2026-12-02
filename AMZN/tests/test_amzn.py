from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import click
import yaml
from langcodes import Language

from AMZN import AMZN
from unshackle.core.manifests import DASH
from unshackle.core.service import Service
from unshackle.core.services import load_service
from unshackle.core.titles import Movies, Series
from unshackle.core.tracks import Chapters, Subtitle, Tracks, Video
from unshackle.core.utilities import resolve_sort_langs


class FakeResponse:
    def __init__(self, payload: object, *, status_code: int = 200, text: str = "", url: str = "") -> None:
        self.payload = payload
        self.status_code = status_code
        self.text = text
        self.url = url
        self.history: list[FakeResponse] = []

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)


def make_service(*responses: FakeResponse) -> AMZN:
    service = object.__new__(AMZN)
    service.title = "0FQ3FRT54P5UTYEE2JNMN6KOEA"
    service.session = FakeSession(*responses)
    service.config = {
        "device_type": "WEB-DEVICE",
        "endpoints": {
            "home": "https://www.primevideo.test/",
            "details": "https://www.primevideo.test/gp/video/api/getDetailPage",
            "widgets": "https://www.primevideo.test/gp/video/api/getDetailWidgets",
            "metadata": "https://www.primevideo.test/api/enrichItemMetadata",
            "playback": "https://playback.primevideo.test/playback/prs/GetVodPlaybackResources",
            "widevine_license": "https://playback.primevideo.test/playback/drm-vod/GetWidevineLicense",
            "playready_license": "https://playback.primevideo.test/playback/drm-vod/GetPlayReadyLicense",
        },
    }
    service.endpoints = service.config["endpoints"]
    service.device_id = "device-id"
    service.marketplace_id = "marketplace-id"
    service.drm_type = "Widevine"
    return service


def movie_payload() -> dict[str, object]:
    return {
        "widgets": {
            "pageContext": {"subPageType": "Movie"},
            "productDetails": {
                "detail": {
                    "catalogId": "amzn1.dv.gti.movie-1234",
                    "title": "The Map That Leads to You",
                    "releaseYear": 2025,
                    "synopsis": "A film.",
                }
            },
        }
    }


def series_payload() -> dict[str, object]:
    return {
        "widgets": {
            "pageContext": {"subPageType": "Season"},
            "productDetails": {
                "detail": {
                    "catalogId": "amzn1.dv.gti.season-1234",
                    "title": "Mystery City - Season 1",
                    "parentTitle": "Mystery City",
                    "seasonNumber": 1,
                }
            },
            "episodeList": {
                "episodes": [
                    {
                        "self": {"sequenceNumber": 1},
                        "detail": {
                            "catalogId": "amzn1.dv.gti.episode-1234",
                            "title": "Just Add Opposites",
                            "releaseYear": 2020,
                            "synopsis": "An episode.",
                        },
                    }
                ]
            },
        }
    }


def test_unshackle_loader_finds_amzn_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "AMZN"
    assert service_class.cli.name == "AMZN"
    assert service_class.AUTH_METHODS == ("pairing", "cookies")


def test_init_applies_configured_browser_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    config = yaml.safe_load((Path(__file__).parents[1] / "config.yaml").read_text())

    def fake_service_init(service: AMZN, _: object) -> None:
        service.config = config
        service.session = SimpleNamespace(headers={})

    monkeypatch.setattr("AMZN.Service.__init__", fake_service_init)
    monkeypatch.setattr("AMZN.is_playready_cdm", lambda _: False)

    service = AMZN(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "0FQ3FRT54P5UTYEE2JNMN6KOEA")

    assert service.session.headers["User-Agent"] == config["headers"]["User-Agent"]


def test_parse_title_accepts_prime_video_ids_and_urls() -> None:
    assert AMZN.parse_title("0FQ3FRT54P5UTYEE2JNMN6KOEA") == "0FQ3FRT54P5UTYEE2JNMN6KOEA"
    assert AMZN.parse_title("https://www.primevideo.com/detail/0FQ3FRT54P5UTYEE2JNMN6KOEA") == (
        "0FQ3FRT54P5UTYEE2JNMN6KOEA"
    )

    with pytest.raises(ValueError, match="Prime Video title ID or URL"):
        AMZN.parse_title("https://example.com/detail/0FQ3FRT54P5UTYEE2JNMN6KOEA")

    with pytest.raises(ValueError, match="Prime Video title ID or URL"):
        AMZN.parse_title("https://amazon.evil.example/detail/0FQ3FRT54P5UTYEE2JNMN6KOEA")


def test_parse_title_reads_the_id_after_a_detail_slug() -> None:
    assert AMZN.parse_title("https://www.primevideo.com/detail/Rogue-One/0FQ3FRT54P5UTYEE2JNMN6KOEA") == (
        "0FQ3FRT54P5UTYEE2JNMN6KOEA"
    )
    assert AMZN.parse_title("https://www.primevideo.com/detail/RogueOneStory/0FQ3FRT54P5UTYEE2JNMN6KOEA") == (
        "0FQ3FRT54P5UTYEE2JNMN6KOEA"
    )
    assert AMZN.parse_title("https://www.primevideo.com/detail/0FQ3FRT54P5UTYEE2JNMN6KOEA/ref=atv_hm") == (
        "0FQ3FRT54P5UTYEE2JNMN6KOEA"
    )


def test_get_titles_maps_movie_without_guessing_original_language() -> None:
    service = make_service(FakeResponse(movie_payload()))

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert titles[0].id == "amzn1.dv.gti.movie-1234"
    assert titles[0].name == "The Map That Leads to You"
    assert titles[0].year == 2025
    assert titles[0].language is None
    assert titles[0].description == "A film."


def test_get_titles_maps_series_episode() -> None:
    service = make_service(FakeResponse(series_payload()))

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert titles[0].id == "amzn1.dv.gti.episode-1234"
    assert titles[0].title == "Mystery City"
    assert titles[0].season == 1
    assert titles[0].number == 1
    assert titles[0].name == "Just Add Opposites"
    assert titles[0].language is None


@pytest.mark.parametrize("year", (0, -1))
def test_get_titles_treats_a_non_positive_movie_year_as_unknown(year: int) -> None:
    payload = movie_payload()
    payload["widgets"]["productDetails"]["detail"]["releaseYear"] = year
    service = make_service(FakeResponse(payload))

    assert service.get_titles()[0].year is None


@pytest.mark.parametrize("year", (0, -1))
def test_get_titles_treats_a_non_positive_episode_year_as_unknown(year: int) -> None:
    payload = series_payload()
    payload["widgets"]["episodeList"]["episodes"][0]["detail"]["releaseYear"] = year
    service = make_service(FakeResponse(payload))

    assert service.get_titles()[0].year is None


def test_get_titles_follows_episode_pagination() -> None:
    first_page = series_payload()
    first_page["widgets"]["episodeList"]["actions"] = {"pagination": [{"tokenType": "NextPage", "token": "page-2"}]}
    second_page = {
        "widgets": {
            "episodeList": {
                "episodes": [
                    {
                        "self": {"sequenceNumber": 2},
                        "detail": {
                            "catalogId": "amzn1.dv.gti.episode-5678",
                            "title": "Just Add Numbers",
                            "releaseYear": 2020,
                        },
                    }
                ],
                "actions": {"pagination": []},
            }
        }
    }
    service = make_service(FakeResponse(first_page), FakeResponse(second_page))

    titles = service.get_titles()

    assert [episode.id for episode in titles] == [
        "amzn1.dv.gti.episode-1234",
        "amzn1.dv.gti.episode-5678",
    ]
    pagination_call = service.session.calls[1]
    assert pagination_call[0:2] == (
        "GET",
        "https://www.primevideo.test/gp/video/api/getDetailWidgets",
    )
    assert pagination_call[2]["params"]["titleID"] == service.title
    assert json.loads(pagination_call[2]["params"]["widgets"]) == [
        {"widgetType": "EpisodeList", "widgetToken": "page-2"}
    ]


def test_get_titles_lists_every_season_from_the_season_selector() -> None:
    first = series_payload()
    first["widgets"]["seasonSelector"] = [{"titleID": "0FQ3FRT54P5UTYEE2JNMN6KOEA"}, {"titleID": "SEASON2TITLEID"}]
    second = series_payload()
    second["widgets"]["productDetails"]["detail"]["seasonNumber"] = 2
    second["widgets"]["episodeList"]["episodes"][0]["detail"]["catalogId"] = "amzn1.dv.gti.episode-season-2"
    service = make_service(FakeResponse(first), FakeResponse(second))

    titles = service.get_titles()

    assert [(episode.season, episode.id) for episode in titles] == [
        (1, "amzn1.dv.gti.episode-1234"),
        (2, "amzn1.dv.gti.episode-season-2"),
    ]
    assert len(service.session.calls) == 2
    season_call = service.session.calls[1]
    assert ("titleID", "SEASON2TITLEID") in season_call[2]["params"]
    assert [value for name, value in season_call[2]["params"] if name == "sections"] == ["Btf"]


def test_get_titles_treats_null_episode_actions_as_no_pagination() -> None:
    payload = series_payload()
    payload["widgets"]["episodeList"]["actions"] = None
    service = make_service(FakeResponse(payload))

    titles = service.get_titles()

    assert [episode.id for episode in titles] == ["amzn1.dv.gti.episode-1234"]
    assert len(service.session.calls) == 1


def test_get_titles_rejects_malformed_episode_actions() -> None:
    payload = series_payload()
    payload["widgets"]["episodeList"]["actions"] = []
    service = make_service(FakeResponse(payload))

    with pytest.raises(ValueError, match="Amazon returned invalid episode actions"):
        service.get_titles()


def test_playback_body_requests_avc_sdr_by_default() -> None:
    service = make_service()
    service.track_request = SimpleNamespace(codecs=[Video.Codec.AVC], ranges=[Video.Range.SDR])

    body = service._playback_body(SimpleNamespace(id="amzn1.dv.gti.movie-1234"), "envelope")

    technology = body["vodPlaybackUrlsRequest"]["device"]["streamingTechnologies"]["DASH"]
    assert technology["codecs"] == ["H264"]


def test_playback_body_refuses_non_avc_video() -> None:
    service = make_service()
    service.track_request = SimpleNamespace(codecs=[Video.Codec.HEVC], ranges=[Video.Range.SDR])

    with pytest.raises(ValueError, match="AVC video only"):
        service._playback_body(SimpleNamespace(id="amzn1.dv.gti.movie-1234"), "envelope")


def test_playback_body_refuses_non_sdr_video() -> None:
    service = make_service()
    service.track_request = SimpleNamespace(codecs=[], ranges=[Video.Range.HDR10])

    with pytest.raises(ValueError, match="SDR video only"):
        service._playback_body(SimpleNamespace(id="amzn1.dv.gti.movie-1234"), "envelope")


def test_get_tracks_rejects_preroll_when_account_lacks_entitlement() -> None:
    metadata = {
        "enrichments": {
            "amzn1.dv.gti.movie-1234": {
                "playbackActions": [],
                "prerollsEnvelope": {"playbackEnvelope": "preview-only"},
                "entitlementCues": {"focusMessage": {"message": "Free trial, rent or buy"}},
            }
        }
    }
    service = make_service(FakeResponse(metadata))
    title = SimpleNamespace(
        id="amzn1.dv.gti.movie-1234",
        language=None,
        data={},
    )

    with pytest.raises(click.ClickException, match="Free trial, rent or buy"):
        service.get_tracks(title)


def test_get_tracks_names_the_channel_a_title_belongs_to() -> None:
    # Live 2026-11-18 enrichment of a Binge Amazon Channel episode.
    metadata = {
        "enrichments": {
            "amzn1.dv.gti.movie-1234": {
                "playbackActions": [],
                "entitlementCues": {
                    "entitlementType": "Unentitled",
                    "focusMessage": {"icon": "OFFER_ICON", "message": "Subscribe"},
                    "providerLogo": {"message": "binge"},
                },
                "promotedAcquisitionGroup": {"label": "Subscribe to BINGE"},
            }
        }
    }
    service = make_service(FakeResponse(metadata))
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234", language=None, data={})

    with pytest.raises(click.ClickException, match=r"on the BINGE Channel, not included with Prime; use BINGE"):
        service.get_tracks(title)


def test_get_tracks_fetches_dash_and_adds_provider_subtitles(
    authentication_observations: list[object],
) -> None:
    metadata = {
        "enrichments": {
            "amzn1.dv.gti.movie-1234": {
                "playbackActions": [{"playbackExperienceMetadata": {"playbackEnvelope": "full-title-envelope"}}]
            }
        }
    }
    playback = {
        "sessionization": {"sessionHandoffToken": "session-token"},
        "vodPlaybackUrls": {
            "result": {
                "playbackUrls": {
                    "audioTracks": [
                        {"audioTrackId": "en-us_dialog_0", "languageCode": "en_US"},
                        {"audioTrackId": "ja-jp_dialog_0", "languageCode": "ja_JP"},
                    ],
                    "defaultAudioTrackId": "ja-jp_dialog_0",
                    "urlSets": [
                        {"cdn": "Cloudfront", "url": "https://media.example.test/cloudfront.mpd"},
                        {"cdn": "Akamai", "url": "https://media.example.test/manifest.mpd"},
                    ],
                    "urlMetadata": {"streamingProtocol": "DASH"},
                }
            }
        },
        "timedTextUrls": {
            "result": {
                "subtitleUrls": [
                    {
                        "trackGroupId": "sub-1",
                        "languageCode": "en-US",
                        "type": "SDH",
                        "subtype": "Subtitle",
                        "url": "https://media.example.test/subtitles.ttml",
                    }
                ],
                "forcedNarrativeUrls": [],
            }
        },
        "transitionTimecodes": {"result": {"events": [{"eventType": "END_CREDITS", "startTimeMs": 7_200_000}]}},
    }
    playback_response = FakeResponse(playback)
    service = make_service(FakeResponse(metadata), playback_response)
    service.observe_authentication = authentication_observations.append
    service._authentication_recovery_request = ("POST", "playback")
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234", language=None, data={})
    manifest_tracks = Tracks(
        Subtitle(
            url="https://media.example.test/manifest-subtitle.vtt",
            language=Language.get("en-US"),
            codec=Subtitle.Codec.WebVTT,
            is_original_lang=True,
        )
    )
    manifest_languages: list[Language] = []

    def to_tracks(*, language: Language) -> Tracks:
        manifest_languages.append(language)
        return manifest_tracks

    manifest = SimpleNamespace(to_tracks=to_tracks)

    with patch("AMZN.DASH.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    assert [(item.state.value, item.method) for item in authentication_observations] == [("authenticated", "cookies")]
    assert service._authentication_recovery_request is None
    service._complete_cookie_recovery(("POST", "playback"), playback_response)
    assert len(authentication_observations) == 1
    from_url.assert_called_once_with(url="https://media.example.test/manifest.mpd", session=service.session)
    assert manifest_languages == [Language.get("ja-JP")]
    assert title.language == Language.get("ja-JP")
    assert len(tracks.subtitles) == 2
    assert tracks.subtitles[1].sdh is True
    assert tracks.subtitles[1].codec == Subtitle.Codec.TimedTextMarkupLang
    assert tracks.subtitles[0].data["amzn"]["playback_envelope"] == "full-title-envelope"
    assert tracks.subtitles[0].data["amzn"]["session_handoff_token"] == "session-token"
    assert title.data["amzn_transitions"] == playback["transitionTimecodes"]["result"]["events"]
    playback_call = service.session.calls[1]
    assert playback_call[0:2] == (
        "POST",
        "https://playback.primevideo.test/playback/prs/GetVodPlaybackResources",
    )
    assert playback_call[2]["params"]["marketplaceID"] == "marketplace-id"


def _null_blob_service(**playback_overrides: object) -> AMZN:
    metadata = {
        "enrichments": {
            "amzn1.dv.gti.movie-1234": {
                "playbackActions": [{"playbackExperienceMetadata": {"playbackEnvelope": "full-title-envelope"}}]
            }
        }
    }
    playback = {
        "sessionization": {"sessionHandoffToken": "session-token"},
        "vodPlaybackUrls": {
            "result": {
                "playbackUrls": {
                    "urlSets": [{"cdn": "Akamai", "url": "https://media.example.test/manifest.mpd"}],
                    "urlMetadata": {"streamingProtocol": "DASH"},
                }
            }
        },
        **playback_overrides,
    }
    return make_service(FakeResponse(metadata), FakeResponse(playback))


def test_get_tracks_treats_null_timed_text_urls_as_no_subtitles() -> None:
    service = _null_blob_service(timedTextUrls=None)
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234", language=Language.get("en"), data={})
    manifest = SimpleNamespace(to_tracks=lambda *, language: Tracks())

    with patch("AMZN.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert len(tracks.subtitles) == 0


def test_get_tracks_treats_null_transition_timecodes_as_no_events() -> None:
    service = _null_blob_service(transitionTimecodes=None)
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234", language=Language.get("en"), data={})
    manifest = SimpleNamespace(to_tracks=lambda *, language: Tracks())

    with patch("AMZN.DASH.from_url", return_value=manifest):
        service.get_tracks(title)

    assert title.data["amzn_transitions"] == []


def _mpd(audio_lang_attr: str) -> str:
    return (
        '<?xml version="1.0"?>'
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT10S">'
        '<Period><AdaptationSet contentType="audio" mimeType="audio/mp4"' + audio_lang_attr + ">"
        '<Representation id="a1" codecs="mp4a.40.2" bandwidth="128000">'
        "<BaseURL>audio.mp4</BaseURL>"
        '<SegmentBase indexRange="0-100"><Initialization range="0-50"/></SegmentBase>'
        "</Representation></AdaptationSet></Period></MPD>"
    )


def _title_and_tracks_with_manifest(
    mpd: str, *, language: Language | None = None, playback_urls: dict[str, object] | None = None
) -> tuple[SimpleNamespace, Tracks]:
    metadata = {
        "enrichments": {
            "amzn1.dv.gti.movie-1234": {
                "playbackActions": [{"playbackExperienceMetadata": {"playbackEnvelope": "full-title-envelope"}}]
            }
        }
    }
    playback = {
        "sessionization": {"sessionHandoffToken": "session-token"},
        "vodPlaybackUrls": {
            "result": {
                "playbackUrls": {
                    "urlSets": [{"cdn": "Akamai", "url": "https://media.example.test/manifest.mpd"}],
                    "urlMetadata": {"streamingProtocol": "DASH"},
                    **(playback_urls or {}),
                }
            }
        },
    }
    service = make_service(FakeResponse(metadata), FakeResponse(playback))
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234", language=language, data={})
    manifest = DASH.from_text(mpd, "https://media.example.test/manifest.mpd")
    with patch("AMZN.DASH.from_url", return_value=manifest):
        return title, service.get_tracks(title)


def _tracks_with_manifest(mpd: str) -> Tracks:
    return _title_and_tracks_with_manifest(mpd)[1]


def test_get_tracks_uses_stream_language_when_playback_has_no_default_audio() -> None:
    tracks = _tracks_with_manifest(_mpd(' lang="ja"'))

    assert [track.language for track in tracks.audio] == [Language.get("ja")]


def test_get_tracks_reports_parser_error_when_stream_needs_missing_fallback() -> None:
    with pytest.raises(ValueError, match=r"(?i)fallback language"):
        _tracks_with_manifest(_mpd(""))


def language_attr(language: str) -> str:
    return f' lang="{language}"' if language else ""


def _av_mpd(*audio_languages: str, video_lang_attr: str = "") -> str:
    audio_sets = "".join(
        f'<AdaptationSet contentType="audio" mimeType="audio/mp4"{language_attr(language)}>'
        f'<Representation id="audio-{language}" codecs="mp4a.40.2" bandwidth="128000">'
        "<BaseURL>audio.mp4</BaseURL>"
        '<SegmentBase indexRange="0-100"><Initialization range="0-50"/></SegmentBase>'
        "</Representation></AdaptationSet>"
        for language in audio_languages
    )
    return (
        '<?xml version="1.0"?>'
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT10S">'
        f'<Period><AdaptationSet contentType="video" mimeType="video/mp4"{video_lang_attr}>'
        '<Representation id="video" codecs="avc1.64001f" bandwidth="1000000" width="1280" height="720">'
        "<BaseURL>video.mp4</BaseURL>"
        '<SegmentBase indexRange="0-100"><Initialization range="0-50"/></SegmentBase>'
        f"</Representation></AdaptationSet>{audio_sets}</Period></MPD>"
    )


def _default_audio(language_code: str = "ja_JP") -> dict[str, object]:
    return {
        "audioTracks": [
            {"audioTrackId": "en-us_dialog_0", "languageCode": "en_US"},
            {"audioTrackId": "default_dialog_0", "languageCode": language_code},
        ],
        "defaultAudioTrackId": "default_dialog_0",
    }


def _assert_orig_selects(title: SimpleNamespace, tracks: Tracks, expected_audio: Language) -> None:
    resolved = resolve_sort_langs(["orig"], title.language)
    assert Tracks.by_language(tracks.videos, resolved)
    assert [track.language for track in Tracks.by_language(tracks.audio, resolved)] == [expected_audio]
    assert all(track.is_original_lang is True for track in tracks.videos)
    assert {str(track.language): track.is_original_lang for track in tracks.audio}[str(expected_audio)] is True


def test_orig_selection_follows_the_playback_default_audio() -> None:
    title, tracks = _title_and_tracks_with_manifest(_av_mpd("en-US", "ja-JP"), playback_urls=_default_audio())

    assert title.language == Language.get("ja-JP")
    _assert_orig_selects(title, tracks, Language.get("ja-JP"))
    assert {str(track.language): track.is_original_lang for track in tracks.audio}["en-US"] is False


def test_orig_selection_follows_a_single_manifest_audio_language_without_playback_default() -> None:
    title, tracks = _title_and_tracks_with_manifest(_av_mpd("ja-JP"))

    assert title.language == Language.get("ja-JP")
    _assert_orig_selects(title, tracks, Language.get("ja-JP"))


def test_existing_title_language_beats_the_playback_default_audio() -> None:
    title, tracks = _title_and_tracks_with_manifest(
        _av_mpd("en-US", "ja-JP"), language=Language.get("en-US"), playback_urls=_default_audio()
    )

    assert title.language == Language.get("en-US")
    _assert_orig_selects(title, tracks, Language.get("en-US"))
    assert {str(track.language): track.is_original_lang for track in tracks.audio}["ja-JP"] is False


def test_ambiguous_audio_keeps_tracks_without_claiming_an_original_language() -> None:
    title, tracks = _title_and_tracks_with_manifest(_av_mpd("en-US", "ja-JP", video_lang_attr=' lang="en-US"'))

    assert title.language is None
    assert len(tracks.videos) == 1
    assert len(tracks.audio) == 2
    assert not any(track.is_original_lang for track in tracks)


def test_partly_labelled_audio_still_needs_a_fallback_language() -> None:
    with pytest.raises(ValueError, match=r"(?i)fallback language"):
        _title_and_tracks_with_manifest(_av_mpd("ja-JP", "", video_lang_attr=' lang="ja-JP"'))


@pytest.mark.parametrize(
    "playback_urls",
    (
        pytest.param({"defaultAudioTrackId": "missing", "audioTracks": _default_audio()["audioTracks"]}, id="no-match"),
        pytest.param(
            {
                "defaultAudioTrackId": "default_dialog_0",
                "audioTracks": [
                    {"audioTrackId": "default_dialog_0", "languageCode": "en_US"},
                    {"audioTrackId": "default_dialog_0", "languageCode": "ja_JP"},
                ],
            },
            id="disagreeing-matches",
        ),
        pytest.param(_default_audio("und"), id="und"),
        pytest.param(_default_audio("mul"), id="mul"),
        pytest.param(_default_audio("zxx"), id="zxx"),
        pytest.param(_default_audio("not a tag"), id="invalid-tag"),
    ),
)
def test_unusable_playback_default_audio_sets_no_title_language(playback_urls: dict[str, object]) -> None:
    title, tracks = _title_and_tracks_with_manifest(
        _av_mpd("en-US", "ja-JP", video_lang_attr=' lang="en-US"'), playback_urls=playback_urls
    )

    assert title.language is None
    assert len(tracks.audio) == 2


@pytest.mark.parametrize(
    ("system", "response_key", "challenge"),
    (("widevine", "widevineLicense", b"challenge"), ("playready", "playReadyLicense", "challenge")),
)
def test_license_returns_provider_payload_and_forwards_session_handoff(
    system: str,
    response_key: str,
    challenge: bytes | str,
) -> None:
    service = make_service(FakeResponse({response_key: {"license": "base64-license"}}))
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234")
    track = SimpleNamespace(
        data={
            "amzn": {
                "playback_envelope": "full-title-envelope",
                "session_handoff_token": "session-token",
            }
        },
        kid=None,
    )

    license_payload = getattr(service, f"get_{system}_license")(challenge=challenge, title=title, track=track)

    assert license_payload == "base64-license"
    request = service.session.calls[0]
    assert request[0:2] == (
        "POST",
        service.endpoints[f"{system}_license"],
    )
    assert request[2]["json"]["licenseChallenge"] == "Y2hhbGxlbmdl"
    assert request[2]["json"]["sessionHandoff"] == "session-token"
    assert "sessionHandoffToken" not in request[2]["json"]
    assert request[2]["headers"]["Content-Type"] == "application/json; charset=utf-8"


def test_license_surfaces_http_rejection_reason() -> None:
    service = make_service(FakeResponse({"message": "InvalidSessionHandoff"}, status_code=403))
    title = SimpleNamespace(id="amzn1.dv.gti.movie-1234")
    track = SimpleNamespace(
        data={
            "amzn": {
                "playback_envelope": "full-title-envelope",
                "session_handoff_token": "session-token",
            }
        },
        kid=None,
    )

    with pytest.raises(RuntimeError, match="Amazon widevine licence HTTP 403: InvalidSessionHandoff"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=track)


def test_get_chapters_maps_transition_ranges() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_INTRO", "startTimeMs": 10_000, "endTimeMs": 70_000},
                {"eventType": "END_CREDITS", "startTimeMs": 7_200_000},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert isinstance(chapters, Chapters)
    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Intro", "00:00:10.000"),
        ("Main Content", "00:01:10.000"),
        ("Credits", "02:00:00.000"),
    ]


def test_get_chapters_ends_the_recap_with_main_content() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_RECAP", "startTimeMs": 5_000, "endTimeMs": 30_000},
                {"eventType": "END_CREDITS", "startTimeMs": 7_200_000},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Recap", "00:00:05.000"),
        ("Main Content", "00:00:30.000"),
        ("Credits", "02:00:00.000"),
    ]


def test_get_chapters_lets_an_intro_start_where_the_recap_ends() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_RECAP", "startTimeMs": 5_000, "endTimeMs": 30_000},
                {"eventType": "SKIP_INTRO", "startTimeMs": 30_000, "endTimeMs": 70_000},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Recap", "00:00:05.000"),
        ("Intro", "00:00:30.000"),
        ("Main Content", "00:01:10.000"),
    ]


def test_get_chapters_converts_float_milliseconds_to_int() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_INTRO", "startTimeMs": 10_000.0, "endTimeMs": 70_000.0},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Intro", "00:00:10.000"),
        ("Main Content", "00:01:10.000"),
    ]


def test_get_chapters_skips_bad_timestamps_and_keeps_valid_chapters() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_RECAP", "startTimeMs": "30000"},
                {"eventType": "END_CREDITS", "startTimeMs": 7_200_000},
                {"eventType": "SKIP_INTRO", "startTimeMs": True, "endTimeMs": 70_000},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Credits", "02:00:00.000"),
    ]


def test_get_chapters_skips_non_finite_timestamps() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_RECAP", "startTimeMs": float("inf")},
                {"eventType": "SKIP_INTRO", "startTimeMs": 10_000, "endTimeMs": float("nan")},
                {"eventType": "END_CREDITS", "startTimeMs": 7_200_000},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Intro", "00:00:10.000"),
        ("Credits", "02:00:00.000"),
    ]


def test_get_chapters_drops_duplicate_timestamps() -> None:
    service = make_service()
    title = SimpleNamespace(
        data={
            "amzn_transitions": [
                {"eventType": "SKIP_INTRO", "startTimeMs": 10_000, "endTimeMs": 70_000.0},
                {"eventType": "SKIP_RECAP", "startTimeMs": 70_000},
            ]
        }
    )

    chapters = service.get_chapters(title)

    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Intro", "00:00:10.000"),
        ("Recap", "00:01:10.000"),
    ]


ROGUE_ID = "0R89H4GSVVJRGFAKXMTBS0PSLT"
ROGUE_ONE_ID = "0HBJS7VJ4TQW0G8M5W3QK9XYZ1"


def search_card(
    title: str, entity_type: str, href: str | None, position: int = 1, entitlement: str = "Entitled"
) -> str:
    link = f'<a class="card-link" href="{href}">watch</a>' if href is not None else ""
    return (
        f'<article class="card" data-card-title="{title}" data-card-entity-type="{entity_type}" '
        f'data-card-entitlement="{entitlement}" data-card-position="{position}" data-testid="card" role="listitem">'
        f'<section class="card-section"><div><button aria-label="Rogue"></button>{link}</div></section></article>'
    )


def search_html(*cards: str) -> str:
    return "<html><body><div>" + "".join(cards) + "</div></body></html>"


def search_service(*responses: FakeResponse, title: str = "rogue") -> AMZN:
    service = make_service(*responses)
    service.title = title
    service.config["endpoints"]["search"] = "https://www.primevideo.test/search"
    service.endpoints = service.config["endpoints"]
    return service


def test_search_yields_constructor_compatible_results() -> None:
    service = search_service(
        FakeResponse(
            None,
            text=search_html(
                search_card("Rogue", "TV Show", f"/detail/{ROGUE_ID}?ref_=atv_sr_1"),
                search_card("Rogue One: A Star Wars Story", "Movie", f"/detail/{ROGUE_ONE_ID}?ref_=atv_sr_2", 2),
                search_card("No Link Documentary", "Movie", None, 3),
                search_card("Rogue", "TV Show", f"/detail/{ROGUE_ID}?ref_=atv_sr_4", 4),
            ),
        )
    )

    results = list(service.search())

    assert [result.title for result in results] == ["Rogue", "Rogue One: A Star Wars Story"]
    show, movie = results
    assert show.id == ROGUE_ID
    assert show.label == "TV Show"
    assert show.url == f"https://www.primevideo.com/detail/{ROGUE_ID}"
    assert show.description is None
    assert movie.id == ROGUE_ONE_ID
    assert movie.label == "Movie"
    assert movie.url == f"https://www.primevideo.com/detail/{ROGUE_ONE_ID}"

    called_url, kwargs = service.session.calls[0][1], service.session.calls[0][2]
    assert called_url == "https://www.primevideo.test/search"
    assert kwargs["params"] == {"phrase": "rogue"}


def test_search_without_cards_yields_nothing() -> None:
    service = search_service(FakeResponse(None, text=search_html()))

    assert list(service.search()) == []


def test_search_skips_episode_cards() -> None:
    service = search_service(
        FakeResponse(
            None,
            text=search_html(
                search_card("Rogue: Part One", "Episode", f"/detail/{ROGUE_ONE_ID}", 1),
                search_card("Rogue", "TV Show", f"/detail/{ROGUE_ID}?ref_=atv_sr_2", 2),
            ),
        )
    )

    assert [result.title for result in service.search()] == ["Rogue"]


def test_search_skips_titles_not_included_with_prime() -> None:
    # Live 2026-11-18: a Binge Amazon Channel show and a store-only movie both carry
    # data-card-entitlement="Unentitled"; Prime-included titles carry "Entitled".
    service = search_service(
        FakeResponse(
            None,
            text=search_html(
                search_card("Border Interceptors", "TV Show", f"/detail/{ROGUE_ID}", 1),
                search_card(
                    "Border Security: Australia's Front Line", "TV Show", f"/detail/{ROGUE_ONE_ID}", 2, "Unentitled"
                ),
            ),
        )
    )

    assert [result.title for result in service.search()] == ["Border Interceptors"]


def test_search_query_text_never_triggers_the_signin_guard() -> None:
    page = FakeResponse(
        None,
        text=search_html(),
        url="https://www.primevideo.test/search?phrase=the+signing+captcha",
    )
    service = search_service(page, title="the signing captcha")

    assert list(service.search()) == []


def test_search_skips_cards_with_invalid_detail_links() -> None:
    service = search_service(
        FakeResponse(
            None,
            text=search_html(
                search_card("Junk ID", "Movie", "/detail/not valid!", 1),
                search_card("Wrong Path", "Movie", f"/browse/{ROGUE_ID}", 2),
                search_card("Foreign Host", "Movie", f"https://www.example.com/detail/{ROGUE_ID}", 3),
                search_card("Protocol Relative", "Movie", f"//evil.example/detail/{ROGUE_ONE_ID}", 4),
                search_card("Rogue", "TV Show", f"/detail/{ROGUE_ID}?ref_=atv_sr_5", 5),
            ),
        )
    )

    assert [result.title for result in service.search()] == ["Rogue"]


def test_search_keeps_cards_whose_first_anchor_is_unrelated() -> None:
    card = (
        f'<article class="card" data-card-title="Rogue" data-card-entity-type="TV Show" role="listitem">'
        f'<a class="badge" href="/help">help</a>'
        f'<a class="card-link" href="/detail/{ROGUE_ID}?ref_=atv_sr_1">watch</a>'
        f"</article>"
    )
    service = search_service(FakeResponse(None, text=search_html(card)))

    results = list(service.search())

    assert [(result.id, result.title) for result in results] == [(ROGUE_ID, "Rogue")]


def test_search_raises_when_the_login_flow_answers() -> None:
    signin = FakeResponse(None, text="<html><body>Sign-In</body></html>", url="https://www.primevideo.com/ap/signin")
    service = search_service(signin)

    with pytest.raises(ValueError, match="sign-in"):
        list(service.search())


@pytest.mark.parametrize("path", ("/ap/cvf", "/captcha"))
def test_search_raises_when_an_account_challenge_answers(path: str) -> None:
    challenge = FakeResponse(
        None, text="<html><body>Verify account</body></html>", url=f"https://www.primevideo.com{path}"
    )
    service = search_service(challenge)

    with pytest.raises(ValueError, match="sign-in"):
        list(service.search())


def test_search_keeps_relative_links_with_urls_in_their_query() -> None:
    service = search_service(
        FakeResponse(
            None,
            text=search_html(
                search_card("Rogue", "TV Show", f"/detail/{ROGUE_ID}?ref_=atv_sr_1&target=https://example.com/x"),
            ),
        )
    )

    assert [result.id for result in service.search()] == [ROGUE_ID]


def test_search_decodes_entities_in_card_titles() -> None:
    service = search_service(
        FakeResponse(
            None,
            text=search_html(
                search_card("Roger Corman&#x27;s Operation Rogue", "Movie", f"/detail/{ROGUE_ID}"),
            ),
        )
    )

    assert [result.title for result in service.search()] == ["Roger Corman's Operation Rogue"]


def seed_config(self: AMZN, ctx: object) -> None:
    self.config = {"headers": {}}
    self.session = FakeSession()


def test_constructor_keeps_a_free_text_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", seed_config)
    service = AMZN(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "rogue one")

    assert service.title == "rogue one"


def test_constructor_keeps_a_colon_title_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", seed_config)
    service = AMZN(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "Rogue One: A Star Wars Story")

    assert service.title == "Rogue One: A Star Wars Story"


def test_constructor_keeps_an_http_prefixed_query_for_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", seed_config)
    service = AMZN(SimpleNamespace(obj=SimpleNamespace(cdm=None)), "HTTP: The Story of the Web")

    assert service.title == "HTTP: The Story of the Web"


def test_constructor_still_rejects_non_amazon_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Service, "__init__", seed_config)
    with pytest.raises(ValueError, match="Expected an Amazon Prime Video"):
        AMZN(
            SimpleNamespace(obj=SimpleNamespace(cdm=None)), "https://www.example.com/detail/0R89H4GSVVJRGFAKXMTBS0PSLT"
        )


def test_get_titles_fails_closed_on_a_query() -> None:
    service = search_service(title="rogue")

    with pytest.raises(ValueError, match="search query"):
        service.get_titles()


def test_artwork_is_populated_across_search_series_and_movie() -> None:
    from unshackle.core.api.handlers import serialize_title

    good_card = (
        '<article data-card-title="Fallout" data-card-entity-type="TV Show" data-card-entitlement="Entitled">'
        '<a href="/detail/0HAQAA7JM43QWX0H6GUD3IOF70">Fallout</a>'
        '<picture><img src="https://m.media-amazon.com/images/S/pv-target-images/fallout-card.jpg"/></picture>'
        "</article>"
    )
    bad_card = (
        '<article data-card-title="Broken" data-card-entity-type="Movie" data-card-entitlement="Entitled">'
        '<a href="/detail/0HBJS7VJ4TQW0G8M5W3QK9XYZ1">Broken</a>'
        '<img src="http://insecure.example/broken.jpg"/>'
        "</article>"
    )
    search_svc = search_service(FakeResponse(None, text=search_html(good_card, bad_card)), title="fallout")
    results = list(search_svc.search())
    assert results[0].image == "https://m.media-amazon.com/images/S/pv-target-images/fallout-card.jpg"
    assert results[1].image is None

    movie = movie_payload()
    movie["widgets"]["productDetails"]["detail"]["images"] = {  # type: ignore[index]
        "packshot": "https://m.media-amazon.com/images/S/pv-target-images/movie-packshot.jpg",
        "covershot": "https://m.media-amazon.com/images/S/pv-target-images/movie-cover.jpg",
    }
    movie_svc = make_service(FakeResponse(movie))
    assert serialize_title(movie_svc.get_titles()[0])["cover_url"] == (
        "https://m.media-amazon.com/images/S/pv-target-images/movie-packshot.jpg"
    )

    series = series_payload()
    series["widgets"]["productDetails"]["detail"]["images"] = {  # type: ignore[index]
        "packshot": "https://m.media-amazon.com/images/S/pv-target-images/show-packshot.jpg",
    }
    series["widgets"]["episodeList"]["episodes"][0]["detail"]["images"] = {  # type: ignore[index]
        "covershot": "https://m.media-amazon.com/images/S/pv-target-images/ep-still.jpg",
    }
    series_svc = make_service(FakeResponse(series))
    serialized_ep = serialize_title(series_svc.get_titles()[0])
    assert serialized_ep["cover_url"] == "https://m.media-amazon.com/images/S/pv-target-images/ep-still.jpg"
    assert serialized_ep["series_cover_url"] == "https://m.media-amazon.com/images/S/pv-target-images/show-packshot.jpg"


@pytest.mark.parametrize(
    ("attributes", "configured", "expected"),
    [
        pytest.param({}, {}, "en_EN", id="pre-49-runtime-keeps-en_EN"),
        pytest.param({"default_language": "en-AU"}, {}, "en_AU", id="service-attribute"),
        pytest.param({}, {"default_language": "de-DE"}, "de_DE", id="service-config"),
    ],
)
def test_playback_ux_locale_follows_the_service_default_language(
    attributes: dict[str, str], configured: dict[str, str], expected: str
) -> None:
    metadata = {
        "enrichments": {
            "amzn1.dv.gti.movie-1234": {
                "playbackActions": [{"playbackExperienceMetadata": {"playbackEnvelope": "full-title-envelope"}}]
            }
        }
    }
    service = make_service(FakeResponse(metadata), FakeResponse({}))
    service.config.update(configured)
    for name, value in attributes.items():
        setattr(service, name, value)

    service._request_playback(SimpleNamespace(id="amzn1.dv.gti.movie-1234", data={}))

    method, _, kwargs = service.session.calls[-1]
    assert method == "POST"
    assert kwargs["params"]["uxLocale"] == expected
