from __future__ import annotations

import base64
from collections.abc import Callable
from http.cookiejar import CookieJar
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from langcodes import Language
from pywidevine.cdm import Cdm
from pywidevine.pssh import PSSH
from requests.cookies import RequestsCookieJar

from NF import NF, _audio_codec, _subtitle_codec, _video_codec
from unshackle.core.services import load_service
from unshackle.core.titles import Movie, Movies, Series
from unshackle.core.tracks import Audio, Chapters, Subtitle, Tracks, Video


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.cookies = RequestsCookieJar()
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class FakeCdm:
    is_playready = False

    def __init__(self) -> None:
        self.closed = False
        self.certificate: str | None = None

    def open(self) -> bytes:
        return b"session"

    def set_service_certificate(self, session_id: bytes, certificate: str) -> None:
        assert session_id == b"session"
        self.certificate = certificate

    def get_license_challenge(
        self,
        session_id: bytes,
        pssh: PSSH,
        license_type: str = "STREAMING",
        privacy_mode: bool = True,
    ) -> bytes:
        assert session_id == b"session"
        assert pssh.system_id == Cdm.uuid
        assert license_type == "STREAMING"
        assert privacy_mode
        return b"manifest-challenge"

    def close(self, session_id: bytes) -> None:
        assert session_id == b"session"
        self.closed = True


class FakeMsl:
    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, dict[str, object], dict[str, object], dict[str, object]]] = []

    def request(
        self,
        endpoint: str,
        *,
        params: dict[str, object],
        application_data: dict[str, object],
        user_auth: dict[str, object],
    ) -> object:
        self.calls.append((endpoint, params, application_data, user_auth))
        return self.results.pop(0)


def config() -> dict[str, object]:
    return {
        "certificate": "public-netflix-certificate",
        "endpoints": {
            "metadata": "https://netflix.test/metadata",
            "manifest": "https://netflix.test/manifest",
            "license": "https://netflix.test/license",
        },
        "profiles": {
            "video": [
                "playready-h264bpl30-dash",
                "playready-h264mpl30-dash",
                "playready-h264hpl40-dash",
            ],
            "audio": ["heaac-2-dash", "ddplus-5.1-dash"],
            "subtitles": ["webvtt-lssdh-ios8"],
        },
    }


def make_service(*responses: FakeResponse) -> NF:
    service = object.__new__(NF)
    service.title = "80057281"
    service.session = FakeSession(*responses)
    service.config = config()
    service.cdm = FakeCdm()
    service.esn = "NFCDIE-03-TEST"
    service._manifest_challenge = base64.b64encode(b"manifest-challenge").decode()
    service._user_auth = {
        "scheme": "NETFLIXID",
        "authdata": {"netflixid": "cookie-one", "securenetflixid": "cookie-two"},
    }
    service._msl = FakeMsl()
    service._android = None
    return service


def manifest_payload() -> dict[str, object]:
    key_id = UUID("00000000-03d2-6749-0000-000000000000")
    pssh = PSSH.new(system_id=Cdm.uuid, key_ids=[key_id])
    return {
        "links": {"license": {"href": "https://netflix.test/license/path"}},
        "defaultTrackOrderList": [{"mediaId": "A:1:1;2;en;0;"}],
        "video_tracks": [
            {
                "drmHeader": {"bytes": pssh.dumps()},
                "streams": [
                    {
                        "downloadable_id": "video-1",
                        "urls": [{"url": "https://cdn.test/video.mp4"}],
                        "content_profile": "playready-h264hpl40-dash",
                        "bitrate": 5000,
                        "res_w": 1920,
                        "res_h": 1080,
                        "framerate_value": 24000,
                        "framerate_scale": 1001,
                        "drmHeaderId": key_id.hex,
                    }
                ],
            }
        ],
        "audio_tracks": [
            {
                "language": "en",
                "languageDescription": "English [Original]",
                "rawTrackType": "primary",
                "streams": [
                    {
                        "downloadable_id": "audio-1",
                        "urls": [{"url": "https://cdn.test/audio.mp4"}],
                        "content_profile": "ddplus-5.1-dash",
                        "bitrate": 640,
                        "channels": "5.1",
                    }
                ],
            }
        ],
        "timedtexttracks": [
            {
                "language": "en",
                "languageDescription": "English",
                "isNoneTrack": False,
                "hydrated": True,
                "downloadableIds": {"webvtt-lssdh-ios8": "subtitle-1"},
                "ttDownloadables": {"webvtt-lssdh-ios8": {"downloadUrls": {"main": "https://cdn.test/subtitle.vtt"}}},
                "isForcedNarrative": False,
                "rawTrackType": "closedcaptions",
                "trackVariant": "STRIPPED_SDH",
            }
        ],
    }


def test_unshackle_loader_finds_nf_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "NF"
    assert service_class.ALIASES == ("Netflix",)


@pytest.mark.parametrize(
    "value",
    [
        "80057281",
        "https://www.netflix.com/title/80057281",
        "https://netflix.com/au/watch/80057281?trackId=1",
    ],
)
def test_parse_title_accepts_ids_and_netflix_urls(value: str) -> None:
    assert NF.parse_title(value) == "80057281"


def test_parse_title_rejects_other_hosts() -> None:
    with pytest.raises(ValueError, match="Netflix title ID or URL"):
        NF.parse_title("https://example.com/title/80057281")


def test_authenticate_uses_cookie_auth_and_builds_device_challenge() -> None:
    service = make_service()
    cookies = RequestsCookieJar()
    cookies.set("NetflixId", "cookie-one", domain=".netflix.com")
    cookies.set("SecureNetflixId", "cookie-two", domain=".netflix.com")

    with patch("NF.MslClient.handshake", return_value=FakeMsl()) as handshake:
        service.authenticate(cookies, None)

    assert service.cdm.closed
    assert service.cdm.certificate == "public-netflix-certificate"
    assert service._manifest_challenge == base64.b64encode(b"manifest-challenge").decode()
    handshake.assert_called_once_with(service.session, "https://netflix.test/manifest", service.esn)


def test_authenticate_requires_both_netflix_cookies() -> None:
    service = make_service()
    cookies: CookieJar = RequestsCookieJar()

    with pytest.raises(EnvironmentError, match="NetflixId and SecureNetflixId"):
        service.authenticate(cookies, None)


def test_get_titles_maps_movie_metadata() -> None:
    service = make_service(
        FakeResponse(
            {
                "video": {
                    "id": 80057281,
                    "type": "movie",
                    "title": "The Movie",
                    "year": 2025,
                    "synopsis": "A film.",
                }
            }
        )
    )

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].id == 80057281
    assert titles[0].name == "The Movie"


def test_get_titles_maps_series_episodes() -> None:
    service = make_service(
        FakeResponse(
            {
                "video": {
                    "id": 80057281,
                    "type": "show",
                    "title": "The Show",
                    "seasons": [
                        {
                            "seq": 1,
                            "year": 2025,
                            "episodes": [
                                {
                                    "episodeId": 80123456,
                                    "seq": 2,
                                    "title": "Episode Two",
                                    "synopsis": "An episode.",
                                }
                            ],
                        }
                    ],
                }
            }
        )
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 1
    assert titles[0].id == 80123456
    assert titles[0].season == 1
    assert titles[0].number == 2


def test_get_tracks_maps_manifest_and_preserves_license_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(Video.Codec, "from_netflix_profile", raising=False)
    monkeypatch.delattr(Audio.Codec, "from_netflix_profile", raising=False)
    monkeypatch.delattr(Subtitle.Codec, "from_netflix_profile", raising=False)
    service = make_service(
        FakeResponse(
            {
                "video": {
                    "id": 80057281,
                    "type": "movie",
                    "title": "The Movie",
                    "year": 2025,
                }
            }
        )
    )
    service._msl = FakeMsl(manifest_payload())
    title = service.get_titles()[0]

    tracks = service.get_tracks(title)

    assert title.language == Language.get("en")
    assert isinstance(tracks, Tracks)
    assert len(tracks.videos) == 1
    assert len(tracks.audio) == 1
    assert len(tracks.subtitles) == 1
    assert isinstance(tracks.videos[0], Video)
    assert tracks.videos[0].codec == Video.Codec.AVC
    assert tracks.videos[0].range == Video.Range.SDR
    assert tracks.videos[0].data == {"license_url": "https://netflix.test/license/path"}
    assert isinstance(tracks.audio[0], Audio)
    assert tracks.audio[0].is_original_lang
    assert tracks.audio[0].channels == 5.1
    assert tracks.audio[0].data == {"license_url": "https://netflix.test/license/path"}
    assert isinstance(tracks.subtitles[0], Subtitle)
    assert tracks.subtitles[0].cc
    assert not tracks.subtitles[0].sdh

    call = service._msl.calls[0]
    application_data = call[2]
    parameters = application_data["params"]
    assert isinstance(parameters, dict)
    assert parameters["viewableId"] == 80057281
    assert parameters["challenge"] == service._manifest_challenge
    assert parameters["challanges"] == {"default": service._manifest_challenge}
    assert parameters["supportsPartialHydration"] is False
    assert parameters["profiles"] == [
        "ddplus-5.1-dash",
        "heaac-2-dash",
        "playready-h264bpl30-dash",
        "playready-h264hpl40-dash",
        "playready-h264mpl30-dash",
        "webvtt-lssdh-ios8",
    ]


def tracks_with_subtitle_download(download: dict[str, object]) -> Tracks:
    service = make_service(
        FakeResponse(
            {
                "video": {
                    "id": 80057281,
                    "type": "movie",
                    "title": "The Movie",
                    "year": 2025,
                }
            }
        )
    )
    manifest = manifest_payload()
    subtitle = manifest["timedtexttracks"][0]
    subtitle["ttDownloadables"]["webvtt-lssdh-ios8"] = download
    service._msl = FakeMsl(manifest)

    return service.get_tracks(service.get_titles()[0])


def test_get_tracks_accepts_list_subtitle_urls() -> None:
    tracks = tracks_with_subtitle_download({"urls": [{"url": "https://cdn.test/subtitle.vtt"}]})

    assert tracks.subtitles[0].url == "https://cdn.test/subtitle.vtt"


def test_get_tracks_falls_back_to_mapped_subtitle_urls() -> None:
    tracks = tracks_with_subtitle_download(
        {
            "urls": [{"url": "not a URL"}],
            "downloadUrls": {"main": "https://cdn.test/subtitle.vtt"},
        }
    )

    assert tracks.subtitles[0].url == "https://cdn.test/subtitle.vtt"


@pytest.mark.parametrize(
    "download",
    [
        {},
        {"urls": []},
        {"urls": [{"url": "http://cdn.test/subtitle.vtt"}]},
        {"urls": [{"url": "not a URL"}]},
        {"downloadUrls": {"main": ""}},
    ],
)
def test_get_tracks_rejects_subtitle_downloads_without_an_https_url(download: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="invalid subtitle URLs"):
        tracks_with_subtitle_download(download)


@pytest.mark.parametrize(
    ("mapper", "profile", "expected"),
    [
        (_video_codec, "playready-h264hpl40-dash", Video.Codec.AVC),
        (_audio_codec, "heaac-2-dash", Audio.Codec.AAC),
        (_audio_codec, "dd-5.1-dash", Audio.Codec.AC3),
        (_audio_codec, "ddplus-5.1-dash", Audio.Codec.EC3),
        (_subtitle_codec, "webvtt-lssdh-ios8", Subtitle.Codec.WebVTT),
    ],
)
def test_netflix_profiles_map_to_unshackle_codecs(
    mapper: Callable[[str], Video.Codec | Audio.Codec | Subtitle.Codec],
    profile: str,
    expected: Video.Codec | Audio.Codec | Subtitle.Codec,
) -> None:
    assert mapper(profile) == expected


@pytest.mark.parametrize("mapper", [_video_codec, _audio_codec, _subtitle_codec])
def test_netflix_profile_mappers_reject_unknown_values(
    mapper: Callable[[str], Video.Codec | Audio.Codec | Subtitle.Codec],
) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        mapper("unknown-profile")


def test_get_chapters_uses_intro_and_credits_markers() -> None:
    service = make_service()
    title = Movie(
        id_=80057281,
        service=NF,
        name="The Movie",
        data={
            "skipMarkers": {"intro": {"start": 12.5, "end": 42.0}},
            "creditsOffset": 5400,
        },
    )

    chapters = service.get_chapters(title)

    assert isinstance(chapters, Chapters)
    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Intro", "00:00:12.500"),
        ("Main", "00:00:42.000"),
        ("Credits", "01:30:00.000"),
    ]


def test_audio_widevine_license_returns_provider_payload() -> None:
    service = make_service()
    service._msl = FakeMsl([{"licenseResponseBase64": "license-response"}])
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})
    track = Audio(
        id_="audio-1",
        url="https://cdn.test/audio.mp4",
        language="en",
        codec=Audio.Codec.EC3,
        data={"license_url": "https://netflix.test/license/path"},
    )

    response = service.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert response == "license-response"
    call = service._msl.calls[0]
    application_data = call[2]
    parameters = application_data["params"]
    assert isinstance(parameters, list)
    assert parameters[0]["challengeBase64"] == base64.b64encode(b"challenge").decode()
