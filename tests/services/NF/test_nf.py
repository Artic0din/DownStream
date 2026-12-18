from __future__ import annotations

import base64
import json
import logging
import os
import stat
import struct
import threading
import time
from collections.abc import Callable
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest
import requests
from langcodes import Language
from pywidevine.cdm import Cdm
from pywidevine.pssh import PSSH
from requests.cookies import RequestsCookieJar

from downstream.downloader.core.cdm.choice import reported_client
from downstream.services.NF import NF, _audio_codec, _subtitle_codec, _video_codec
import downstream.services.NF.android as nf_android
from downstream.services.NF.android import AndroidSession, android_cache_entry, read_android_cache, write_android_cache
from downstream.services.NF.msl import MslError
from downstream.services.NF.playback import AndroidPlayback, WebPlayback
from downstream.services._common.session_files import UnsafeSessionFileError
from downstream.downloader.core.authentication import AuthenticationFailure, AuthenticationState
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.config import config as downstream_config
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.service import Service, TrackRequest
from downstream.downloader.core.services import load_service
from downstream.downloader.core.title_cacher import TitleCacher
from downstream.downloader.core.titles import Movie, Movies, Series
from downstream.downloader.core.tracks import Audio, Chapters, Subtitle, Tracks, Video


class FakeResponse:
    status_code = 200

    def __init__(self, payload: object, text: str = "") -> None:
        self.payload = payload
        self.text = text

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.cookies = RequestsCookieJar()
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.post_calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.post_calls.append((url, kwargs))
        return self.responses.pop(0)


class FakeCdm:
    is_playready = False
    system_id = 12063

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
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def config() -> dict[str, object]:
    return {
        "certificate": "public-netflix-certificate",
        "endpoints": {
            "metadata": "https://netflix.test/metadata",
            "manifest": "https://netflix.test/manifest",
            "license": "https://netflix.test/license",
            "graphql": "https://netflix.test/graphql",
            "browse": "https://netflix.test/browse",
        },
        "profiles": {
            "video": [
                "playready-h264bpl30-dash",
                "playready-h264mpl30-dash",
                "playready-h264hpl40-dash",
            ],
            "video_uhd": [
                "hevc-main10-L30-dash-cenc",
                "hevc-main10-L31-dash-cenc",
                "hevc-main10-L40-dash-cenc",
                "hevc-main10-L41-dash-cenc",
                "hevc-main10-L50-dash-cenc",
                "hevc-main10-L51-dash-cenc",
                "hevc-main10-L30-dash-cenc-prk",
                "hevc-main10-L31-dash-cenc-prk",
                "hevc-main10-L40-dash-cenc-prk",
                "hevc-main10-L41-dash-cenc-prk",
                "hevc-main10-L50-dash-cenc-prk",
                "hevc-main10-L51-dash-cenc-prk",
                "hevc-main10-L30-dash-cenc-prk-do",
                "hevc-main10-L31-dash-cenc-prk-do",
                "hevc-main10-L40-dash-cenc-prk-do",
                "hevc-main10-L41-dash-cenc-prk-do",
                "hevc-main10-L50-dash-cenc-prk-do",
                "hevc-main10-L51-dash-cenc-prk-do",
            ],
            "audio": ["heaac-2-dash", "ddplus-5.1-dash"],
            "subtitles": ["webvtt-lssdh-ios8"],
        },
    }


def make_service(*responses: FakeResponse, msl: FakeMsl | None = None) -> NF:
    service = object.__new__(NF)
    service.title = "80057281"
    service.session = FakeSession(*responses)
    service.log = logging.getLogger("test.nf")
    service.config = config()
    service.default_language = None
    service.default_country = None
    service.ctx = SimpleNamespace(obj=SimpleNamespace(cdm=FakeCdm()))
    service.track_request = TrackRequest()
    service._playback = WebPlayback(
        msl=msl if msl is not None else FakeMsl(),  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge=base64.b64encode(b"manifest-challenge").decode(),
        user_auth={
            "scheme": "NETFLIXID",
            "authdata": {"netflixid": "cookie-one", "securenetflixid": "cookie-two"},
        },
        config=service.config,
        log=service.log,
    )
    service._fallback_credential = None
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


def test_downloader_loader_finds_nf_service() -> None:
    service_class = load_service(Path(__file__).resolve().parents[3] / "downstream" / "services" / "NF" / "__init__.py")

    assert service_class.__name__ == "NF"
    assert service_class.ALIASES == ("Netflix",)


@pytest.mark.parametrize(
    "value",
    [
        "80057281",
        "https://www.netflix.com/title/80057281",
        "https://netflix.com/au/watch/80057281?trackId=1",
        "https://www.netflix.com/browse?jbv=80057281",
        "https://www.netflix.com/au/title/80057281?jbv=123",
    ],
)
def test_parse_title_accepts_ids_and_netflix_urls(value: str) -> None:
    assert NF.parse_title(value) == "80057281"


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/title/80057281",
        "https://example.com/browse?jbv=80057281",
        "https://www.netflix.com/browse?jbv=abc",
    ],
)
def test_parse_title_rejects_other_hosts_and_non_numeric_ids(value: str) -> None:
    with pytest.raises(ValueError, match="Netflix title ID or URL"):
        NF.parse_title(value)


def test_authenticate_uses_cookie_auth_and_builds_device_challenge() -> None:
    service = make_service()
    cookies = RequestsCookieJar()
    cookies.set("NetflixId", "cookie-one", domain=".netflix.com")
    cookies.set("SecureNetflixId", "cookie-two", domain=".netflix.com")

    with patch("downstream.services.NF.playback.MslClient.handshake", return_value=FakeMsl()) as handshake:
        service.authenticate(cookies, None)

    assert service.cdm.closed
    assert service.cdm.certificate == "public-netflix-certificate"
    assert isinstance(service._playback, WebPlayback)
    assert service._playback.manifest_challenge == base64.b64encode(b"manifest-challenge").decode()
    handshake.assert_called_once_with(service.session, "https://netflix.test/manifest", service._playback.esn)


def test_authenticate_prefers_complete_cookies_before_credentials(
    authentication_observations: list[object],
) -> None:
    service = make_service()
    service.observe_authentication = authentication_observations.append
    cookies = RequestsCookieJar()
    cookies.set("NetflixId", "cookie-one", domain=".netflix.com")
    cookies.set("SecureNetflixId", "cookie-two", domain=".netflix.com")
    credential = Credential("username", "password")

    with (
        patch.object(service, "_authenticate_android") as authenticate_android,
        patch("downstream.services.NF.playback.MslClient.handshake", return_value=FakeMsl()) as handshake,
    ):
        service.authenticate(cookies, credential)

    authenticate_android.assert_not_called()
    assert isinstance(service._playback, WebPlayback)
    handshake.assert_called_once_with(service.session, "https://netflix.test/manifest", service._playback.esn)
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == ["ready", "session_present", "authenticated"]


def test_authenticate_uses_credentials_when_complete_cookies_are_absent(
    authentication_observations: list[object],
) -> None:
    service = make_service()
    service.observe_authentication = authentication_observations.append
    credential = Credential("username", "password")

    with patch.object(service, "_authenticate_android", return_value=False) as authenticate_android:
        service.authenticate(RequestsCookieJar(), credential)

    authenticate_android.assert_called_once_with(credential)
    assert service._fallback_credential is None
    assert [item.state.value for item in authentication_observations] == ["ready", "authenticated"]


def test_authenticate_requires_both_netflix_cookies() -> None:
    service = make_service()
    cookies: CookieJar = RequestsCookieJar()

    with pytest.raises(EnvironmentError, match="NetflixId and SecureNetflixId"):
        service.authenticate(cookies, None)


@pytest.mark.parametrize("response_code", [4, 7, 10])
def test_manifest_falls_back_to_credentials_after_cookie_rejection(response_code: int) -> None:
    service = make_service(msl=FakeMsl(MslError("Browser session rejected", response_code=response_code)))
    service.cdm.device_type = "ANDROID"
    observations = []
    service.observe_authentication = observations.append  # type: ignore[method-assign]
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})
    manifest = manifest_payload()
    requested: list[object] = []

    class FakeAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            requested.append(item)
            return manifest

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        del credential, rejected
        service._playback = FakeAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth) as authenticate_android:
        result = service._request_manifest(title)

    assert result is manifest
    authenticate_android.assert_called_once()
    assert requested == [title]
    assert service._fallback_credential is None
    assert [
        (observation.state, observation.method, observation.next_method, observation.failure)
        for observation in observations
    ] == [
        (AuthenticationState.SESSION_REJECTED, "cookies", None, None),
        (
            AuthenticationState.FALLBACK,
            "cookies",
            "credentials",
            AuthenticationFailure.AUTHENTICATION_REJECTED,
        ),
        (AuthenticationState.AUTHENTICATED, "credentials", None, None),
    ]


def test_manifest_reports_cookie_rejection_when_the_cdm_cannot_run_the_credential_login() -> None:
    # #483: with a non-Android CDM the fallback raised the Android-CDM requirement and hid the rejected cookies.
    error = MslError("Browser session rejected", response_code=4)
    service = make_service(msl=FakeMsl(error))
    authentication_observations: list[object] = []
    service.observe_authentication = authentication_observations.append
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    with pytest.raises(MslError) as caught:
        service._request_manifest(title)

    assert caught.value is error
    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


@pytest.mark.parametrize("response_code", [4, 7, 10])
def test_manifest_reports_cookie_rejection_without_fallback_credentials(response_code: int) -> None:
    error = MslError("Browser session rejected", response_code=response_code)
    service = make_service(msl=FakeMsl(error))
    service.cdm.device_type = "ANDROID"  # so only the missing credential stops the fallback
    authentication_observations: list[object] = []
    service.observe_authentication = authentication_observations.append
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    with pytest.raises(MslError) as caught:
        service._request_manifest(title)

    assert caught.value is error
    assert [item.state.value for item in authentication_observations] == ["session_rejected"]
    assert authentication_observations[0].method == "cookies"


@pytest.mark.parametrize(
    "error",
    [
        MslError("Entity reauthentication required", response_code=3),
        ValueError("Invalid manifest response"),
        OSError("Network unavailable"),
    ],
)
def test_manifest_does_not_fall_back_for_unrelated_failures(
    error: BaseException,
    authentication_observations: list[object],
) -> None:
    service = make_service(msl=FakeMsl(error))
    service.observe_authentication = authentication_observations.append
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    with patch.object(service, "_authenticate_android") as authenticate_android:
        with pytest.raises(type(error)) as caught:
            service._request_manifest(title)

    assert caught.value is error
    authenticate_android.assert_not_called()
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_manifest_cookie_fallback_retries_only_once() -> None:
    first_error = MslError("Browser session rejected", response_code=4)
    retry_error = MslError("Credential session rejected", response_code=4)
    service = make_service(msl=FakeMsl(first_error))
    service.cdm.device_type = "ANDROID"
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})
    requested: list[object] = []

    class FailingAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            requested.append(item)
            raise retry_error

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        del credential, rejected
        service._playback = FailingAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth) as authenticate_android:
        with pytest.raises(MslError) as caught:
            service._request_manifest(title)

    assert caught.value is retry_error
    authenticate_android.assert_called_once()
    assert requested == [title]
    assert service._fallback_credential is None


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
    from service_helpers import episode_access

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
    assert episode_access(service, titles[0]) == "needs_confirmation"
    assert titles[0].id == 80123456
    assert titles[0].season == 1
    assert titles[0].number == 2


def series_with_season_years(**video_fields: object) -> Series:
    seasons = [
        {"seq": 1, "year": 2019, "episodes": [{"episodeId": 80123456, "seq": 1, "title": "One"}]},
        {"seq": 2, "year": 2022, "episodes": [{"episodeId": 80123457, "seq": 1, "title": "Two"}]},
    ]
    service = make_service(
        FakeResponse(
            {"video": {"id": 80057281, "type": "show", "title": "The Show", "seasons": seasons, **video_fields}}
        )
    )
    return service.get_titles()


def test_series_episodes_share_the_shows_year_not_their_seasons() -> None:
    # DownStream puts the year in the file name: "Show.2019.S01E01" next to "Show.2022.S02E01" breaks Sonarr matching.
    titles = series_with_season_years(year=2019)

    assert [episode.year for episode in titles] == [2019, 2019]


def test_series_episodes_have_no_year_when_the_show_has_none() -> None:
    titles = series_with_season_years()

    assert [episode.year for episode in titles] == [None, None]


@pytest.mark.parametrize(
    "seasons",
    [
        [],
        [{"seq": 1, "year": 2025, "episodes": []}],
    ],
    ids=["no-seasons", "empty-season"],
)
def test_get_titles_rejects_a_series_with_no_episodes(seasons: list[object]) -> None:
    # An empty catalogue answer must fail loudly, not surface later as a
    # generic "no titles returned" selection error.
    service = make_service(
        FakeResponse(
            {
                "video": {
                    "id": 80057281,
                    "type": "show",
                    "title": "The Show",
                    "seasons": seasons,
                }
            }
        )
    )

    with pytest.raises(ValueError, match="no series episodes"):
        service.get_titles()


@pytest.mark.parametrize("unreadable_payload", ['{"data": {}}}', "null"])
def test_get_titles_cached_replaces_an_unreadable_nf_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unreadable_payload: str
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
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
    service.ctx = SimpleNamespace(parent=SimpleNamespace(params={}))
    service.credential = None
    service.current_region = "au"
    service.title_cache = TitleCacher("NF")
    service.cache_dir = tmp_path / "NF"
    service.log = logging.getLogger("NF")
    cache_key = service.title_cache.generate_cache_key(service.title, service.current_region)
    cache_file = service.cache_dir / f"{cache_key}.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text(unreadable_payload, encoding="utf8")

    titles = service.get_titles_cached()

    assert titles[0].name == "The Movie"
    assert service.title_cache.cacher.get(cache_key).data[0].name == "The Movie"


def test_get_titles_cached_serializes_same_nf_cache_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    active = 0
    maximum_active = 0
    counter_lock = threading.Lock()
    start = threading.Barrier(3)

    def get_titles_cached(_service: Service, _title_id: str | None = None) -> Movies:
        nonlocal active, maximum_active
        with counter_lock:
            active += 1
            maximum_active = max(maximum_active, active)
        time.sleep(0.05)
        with counter_lock:
            active -= 1
        return Movies([])

    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    monkeypatch.setattr(Service, "get_titles_cached", get_titles_cached)
    services = [make_service(), make_service()]
    for service in services:
        service.ctx = SimpleNamespace(parent=SimpleNamespace(params={}))
        service.credential = None
        service.current_region = "au"
        service.title_cache = TitleCacher("NF")
        service.cache_dir = tmp_path / "NF"
        service.log = logging.getLogger("NF")

    def run(service: NF) -> None:
        start.wait()
        service.get_titles_cached()

    threads = [threading.Thread(target=run, args=(service,)) for service in services]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join()

    assert maximum_active == 1


def test_get_titles_cached_does_not_serialize_different_nf_cache_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    active = 0
    maximum_active = 0
    counter_lock = threading.Lock()
    start = threading.Barrier(3)
    both_entered = threading.Barrier(2)

    def get_titles_cached(_service: Service, _title_id: str | None = None) -> Movies:
        nonlocal active, maximum_active
        with counter_lock:
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            both_entered.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass
        with counter_lock:
            active -= 1
        return Movies([])

    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    monkeypatch.setattr(Service, "get_titles_cached", get_titles_cached)
    services = [make_service(), make_service()]
    services[1].title = "80105699"
    for service in services:
        service.ctx = SimpleNamespace(parent=SimpleNamespace(params={}))
        service.credential = None
        service.current_region = "au"
        service.title_cache = TitleCacher("NF")
        service.cache_dir = tmp_path / "NF"
        service.log = logging.getLogger("NF")

    def run(service: NF) -> None:
        start.wait()
        service.get_titles_cached()

    threads = [threading.Thread(target=run, args=(service,)) for service in services]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join()

    assert maximum_active == 2


def test_get_titles_cached_no_cache_does_not_touch_the_cache_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = make_service()
    service.ctx = SimpleNamespace(parent=SimpleNamespace(params={"no_cache": True}))
    service.credential = None
    service.current_region = "au"
    service.title_cache = TitleCacher("NF")
    service.cache_dir = tmp_path / "missing" / "NF"
    monkeypatch.setattr(Service, "get_titles_cached", lambda *_: Movies([]))

    service.get_titles_cached()

    assert not service.cache_dir.exists()


def test_android_session_cache_is_written_with_owner_only_permissions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The cached Android session holds live MSL keys and the master token, so
    # it must land on disk with the same 0600 rule the other services enforce.
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_service()
    service.cache = Cacher("NF")
    service.cdm.device_type = "PIXEL_ANDROID"
    android_session = SimpleNamespace(
        cache_data=lambda: {"keys": {"master_token": "secret"}},
        expires=3600,
        user_auth={"scheme": "USER_ID_TOKEN"},
    )
    # Patch the shared class, not the "downstream.services.NF.AndroidSession" binding: downstream's
    # service loader re-imports the package by path, so the binding the service
    # code uses is not the one a dotted-string patch would find.
    monkeypatch.setattr(AndroidSession, "bootstrap", lambda **_: android_session)
    credential = Credential("person@example.invalid", "unit-test-password")

    service._authenticate_android(credential)

    cache_file = tmp_path / "NF" / f"android_session_{credential.sha1}_12063.json"
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600


def test_android_session_cache_is_scoped_to_the_widevine_system_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_service()
    credential = Credential("user@test.com", "secret")

    service.cdm.system_id = 12063
    l3_cache = android_cache_entry("NF", credential, service.cdm)
    service.cdm.system_id = 8131
    l1_cache = android_cache_entry("NF", credential, service.cdm)

    assert l3_cache.path != l1_cache.path
    assert l3_cache.path.name.endswith("_12063.json")
    assert l1_cache.path.name.endswith("_8131.json")


def test_android_session_private_cache_round_trips_realistic_key_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    cached = Cacher("NF", "android_session_round_trip")
    master_token = {"tokendata": "e30="}
    data = {
        "esn": "NFANDROID1",
        "keys": {
            "encryption": "ZW5jcnlwdGlvbg==",
            "signing": "c2lnbmluZw==",
            "master_token": master_token,
        },
        "user_auth": {
            "scheme": "USER_ID_TOKEN",
            "authdata": {"mastertoken": master_token},
        },
        "message_id": 1,
    }

    write_android_cache(cached, data, 3600)

    assert read_android_cache(cached) == data


def test_android_session_restores_a_legacy_cache_written_in_another_timezone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    cached = Cacher("NF", "android_session_legacy_timezone")
    original_timezone = os.environ.get("TZ")
    master_token = {"tokendata": "e30="}
    data = {
        "keys": {"master_token": master_token},
        "user_auth": {"authdata": {"mastertoken": master_token}},
    }

    try:
        os.environ["TZ"] = "Australia/Melbourne"
        time.tzset()
        cached.set(data, expiration=3600)
        cached.path.chmod(0o600)

        os.environ["TZ"] = "UTC"
        time.tzset()

        assert read_android_cache(cached) == data
    finally:
        if original_timezone is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original_timezone
        time.tzset()


def test_android_session_restores_a_valid_legacy_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_service()
    service.cache = Cacher("NF")
    service.cdm.device_type = "PIXEL_ANDROID"
    credential = Credential("person@example.invalid", "unit-test-password")
    cache_entry = service.cache.get(f"android_session_{credential.sha1}_12063")
    cache_entry.set({"legacy": True}, expiration=3600)
    cache_entry.path.chmod(0o600)
    restored = SimpleNamespace(user_auth={"scheme": "USER_ID_TOKEN"})
    monkeypatch.setattr(AndroidSession, "from_cache", lambda *_args: restored)
    monkeypatch.setattr(AndroidSession, "bootstrap", lambda **_kwargs: pytest.fail("cache was not restored"))

    service._authenticate_android(credential)

    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android is restored


def test_android_session_is_cleared_when_the_private_cache_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A failed private write must not leave an in-memory session (including any
    # previous Android session) that a later call could mistake for durable state.
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_service()
    previous_android = SimpleNamespace(user_auth={"scheme": "USER_ID_TOKEN"})
    service._playback = AndroidPlayback(
        android=previous_android,  # type: ignore[arg-type]
        cdm=service.cdm,
        config=service.config,
        log=service.log,
    )
    service.cache = Cacher("NF")
    service.cdm.device_type = "PIXEL_ANDROID"
    android_session = SimpleNamespace(
        cache_data=lambda: {"keys": {"master_token": "secret"}},
        expires=3600,
        user_auth={"scheme": "USER_ID_TOKEN"},
    )
    monkeypatch.setattr(AndroidSession, "bootstrap", lambda **_: android_session)
    monkeypatch.setattr(
        nf_android,
        "write_android_cache",
        lambda *_: (_ for _ in ()).throw(OSError("write denied")),
    )
    credential = Credential("person@example.invalid", "unit-test-password")

    with pytest.raises(OSError, match="write denied"):
        service._authenticate_android(credential)

    cache_file = tmp_path / "NF" / f"android_session_{credential.sha1}_12063.json"
    assert not cache_file.exists()
    # A retry must bootstrap and persist again, not reuse the unpersisted or prior session.
    assert service._playback is None


@pytest.mark.parametrize(
    "state",
    [
        {"data": {"old": True}, "expiration": None, "version": 1, "crc32": 0},
        {"data": {"old": True}, "expires_at": 4102444800, "version": 99, "crc32": 0},
        {"data": {"old": True}, "expires_at": 4102444800, "version": 1, "crc32": 0},
        '{"data": {"old": true}, "expires_at": 41024',
        "[]",
        b"\xff\xfe",
    ],
    ids=["no-expires-at", "other-version", "bad-checksum", "truncated-json", "not-an-object", "not-utf8"],
)
def test_android_session_replaces_an_unreadable_private_cache(
    state: dict[str, object] | str | bytes,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_service()
    service.cache = Cacher("NF")
    service.cdm.device_type = "PIXEL_ANDROID"
    credential = Credential("person@example.invalid", "unit-test-password")
    cache_entry = Cacher("NF", f"android_session_{credential.sha1}_12063")
    cache_entry.path.parent.mkdir(parents=True)
    contents = state if isinstance(state, bytes) else (state if isinstance(state, str) else json.dumps(state)).encode()
    cache_entry.path.write_bytes(contents)
    cache_entry.path.chmod(0o600)
    fresh = SimpleNamespace(
        cache_data=lambda: {"fresh": True},
        expires=3600,
        user_auth={"scheme": "USER_ID_TOKEN"},
    )
    monkeypatch.setattr(AndroidSession, "bootstrap", lambda **_: fresh)

    assert service._authenticate_android(credential) is False

    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android is fresh
    assert read_android_cache(cache_entry) == {"fresh": True}


def test_android_session_cache_rejects_a_symlink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    service = make_service()
    service.cache = Cacher("NF")
    service.cdm.device_type = "PIXEL_ANDROID"
    credential = Credential("person@example.invalid", "unit-test-password")
    cache_entry = service.cache.get(f"android_session_{credential.sha1}_12063")
    cache_entry.set({"placeholder": True}, expiration=3600)
    target = tmp_path / "target.json"
    cache_entry.path.replace(target)
    cache_entry.path.symlink_to(target)
    monkeypatch.setattr(AndroidSession, "from_cache", lambda *_args: pytest.fail("symlink was followed"))

    with pytest.raises(ValueError, match="regular owner-only"):
        service._authenticate_android(credential)


@pytest.mark.parametrize("unsafe_case", ["symlink", "directory", "fifo", "group-readable", "other-owner"])
def test_android_session_cache_stops_on_an_unsafe_file(
    unsafe_case: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    cached = Cacher("NF", "android_session_unsafe")
    cached.path.parent.mkdir(parents=True)
    if unsafe_case == "symlink":
        target = tmp_path / "target.json"
        target.write_text("{}", encoding="utf-8")
        target.chmod(0o600)
        cached.path.symlink_to(target)
    elif unsafe_case == "directory":
        cached.path.mkdir()
    elif unsafe_case == "fifo":
        os.mkfifo(cached.path, 0o600)
    else:
        cached.path.write_text("{}", encoding="utf-8")
        cached.path.chmod(0o644 if unsafe_case == "group-readable" else 0o600)
        if unsafe_case == "other-owner":
            other_uid = cached.path.stat().st_uid + 1
            monkeypatch.setattr("downstream.services._common.session_files.os.geteuid", lambda: other_uid)

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        read_android_cache(cached)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_android_session_cache_logs_in_again_when_the_owner_only_file_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    cached = Cacher("NF", "android_session_unreadable")
    cached.path.parent.mkdir(parents=True)
    cached.path.write_text("{}", encoding="utf-8")
    cached.path.chmod(0o000)

    assert read_android_cache(cached) is None


def test_get_tracks_builds_playready_drm_with_the_stream_kid() -> None:
    """A PlayReady CDM must get PlayReady DRM that carries the per-stream KID."""
    kid_hex = "000000004e097c660000000000000000"
    xml = (
        '<WRMHEADER xmlns="http://schemas.microsoft.com/DRM/2007/03/PlayReadyHeader" version="4.0.0.0">'
        f"<DATA><PROTECTINFO><KEYLEN>16</KEYLEN><ALGID>AESCTR</ALGID></PROTECTINFO>"
        f"<KID>{base64.b64encode(bytes.fromhex(kid_hex)).decode()}</KID></DATA></WRMHEADER>"
    ).encode("utf-16-le")
    record = struct.pack("<HH", 1, len(xml)) + xml
    playready_header = base64.b64encode(struct.pack("<IH", 6 + len(record), 1) + record).decode()

    manifest = manifest_payload()
    for group in manifest["video_tracks"]:
        group["drmHeader"]["bytes"] = playready_header
    for group in manifest["video_tracks"]:
        for stream in group["streams"]:
            stream["drmHeaderId"] = kid_hex

    service = make_service(msl=FakeMsl(manifest))
    service.cdm.is_playready = True

    tracks = service._tracks_from_manifest(manifest, Language.get("en"))

    video = tracks.videos[0]
    assert len(video.drm) == 1
    assert type(video.drm[0]).__name__ == "PlayReady"
    assert UUID(kid_hex) in video.drm[0].kids


def test_get_playready_license_accepts_a_str_challenge() -> None:
    """pyplayready returns a str challenge; MSL needs bytes or the request raises TypeError."""
    msl = FakeMsl([{"licenseResponseBase64": "pr-b64"}])
    service = make_service(msl=msl)
    service.cdm.is_playready = True
    title = Movie(id_="80057281", service=NF, name="Test", data={"id": 80057281})
    track = SimpleNamespace(data={"license_url": "https://netflix.test/lic"})

    result = service.get_playready_license(challenge="<soap:Envelope/>", title=title, track=track)

    assert result == "pr-b64"


def test_get_tracks_maps_manifest_and_preserves_license_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(Video.Codec, "from_netflix_profile", raising=False)
    monkeypatch.delattr(Audio.Codec, "from_netflix_profile", raising=False)
    monkeypatch.delattr(Subtitle.Codec, "from_netflix_profile", raising=False)
    msl = FakeMsl(manifest_payload())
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
        ),
        msl=msl,
    )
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

    assert isinstance(service._playback, WebPlayback)
    call = msl.calls[0]
    application_data = call[2]
    parameters = application_data["params"]
    assert isinstance(parameters, dict)
    assert parameters["viewableId"] == 80057281
    assert parameters["challenge"] == service._playback.manifest_challenge
    assert parameters["challanges"] == {"default": service._playback.manifest_challenge}
    assert parameters["supportsPartialHydration"] is False
    assert parameters["profiles"] == [
        "ddplus-5.1-dash",
        "heaac-2-dash",
        "playready-h264bpl30-dash",
        "playready-h264hpl40-dash",
        "playready-h264mpl30-dash",
        "webvtt-lssdh-ios8",
    ]


def tracks_service_with(manifest: dict[str, object]) -> NF:
    return make_service(
        FakeResponse(
            {
                "video": {
                    "id": 80057281,
                    "type": "movie",
                    "title": "The Movie",
                    "year": 2025,
                }
            }
        ),
        msl=FakeMsl(manifest),
    )


def test_get_tracks_rejects_a_video_stream_with_no_urls() -> None:
    # An empty urls list must fail with a clear error, not an IndexError.
    manifest = manifest_payload()
    manifest["video_tracks"][0]["streams"][0]["urls"] = []
    service = tracks_service_with(manifest)

    with pytest.raises(ValueError, match="no video URLs"):
        service.get_tracks(service.get_titles()[0])


def test_get_tracks_logs_web_manifest_summary(caplog: pytest.LogCaptureFixture) -> None:
    manifest = manifest_payload()
    manifest["deviceSecurityLevel"] = "2000"
    manifest["hdcpVersion"] = "1.4"
    service = tracks_service_with(manifest)
    title = service.get_titles()[0]

    with caplog.at_level(logging.INFO):
        service.get_tracks(title)

    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert info_messages == [
        "Netflix manifest: requested 6 profiles; offered 1 video stream, maximum height 1080p; level 2000; HDCP 1.4"
    ]
    assert "https://" not in info_messages[0]
    assert "NFCDIE-03-TEST" not in info_messages[0]


def test_get_tracks_rejects_an_audio_stream_with_no_urls() -> None:
    manifest = manifest_payload()
    manifest["audio_tracks"][0]["streams"][0]["urls"] = []
    service = tracks_service_with(manifest)

    with pytest.raises(ValueError, match="no audio URLs"):
        service.get_tracks(service.get_titles()[0])


def audio_track(language: str, description: str, track_type: str, *, native: bool) -> dict[str, object]:
    track = manifest_payload()["audio_tracks"][0]
    track.update(language=language, languageDescription=description, trackType=track_type, isNative=native)
    track["streams"][0]["downloadable_id"] = f"audio-{language}-{track_type}"
    return track


def test_get_tracks_takes_the_native_primary_audio_as_the_original_language() -> None:
    manifest = manifest_payload()
    manifest["audio_tracks"] = [
        audio_track("it", "Italian", "PRIMARY", native=False),
        audio_track("en", "English - Audio Description", "ASSISTIVE", native=True),
        audio_track("ko", "Korean", "PRIMARY", native=True),
    ]
    service = tracks_service_with(manifest)
    title = service.get_titles()[0]

    service.get_tracks(title)

    assert title.language == Language.get("ko")


def test_get_tracks_prefers_the_original_label_over_the_native_flag() -> None:
    manifest = manifest_payload()
    manifest["audio_tracks"] = [
        audio_track("ko", "Korean", "PRIMARY", native=True),
        audio_track("en", "English [Original]", "PRIMARY", native=False),
    ]
    service = tracks_service_with(manifest)
    title = service.get_titles()[0]

    service.get_tracks(title)

    assert title.language == Language.get("en")


def test_get_tracks_rejects_a_zero_framerate_scale() -> None:
    # A zero scale must fail with a clear error, not a ZeroDivisionError.
    manifest = manifest_payload()
    manifest["video_tracks"][0]["streams"][0]["framerate_scale"] = 0
    service = tracks_service_with(manifest)

    with pytest.raises(ValueError, match="frame-rate scale"):
        service.get_tracks(service.get_titles()[0])


def tracks_with_subtitle_download(download: dict[str, object]) -> Tracks:
    manifest = manifest_payload()
    subtitle = manifest["timedtexttracks"][0]
    subtitle["ttDownloadables"]["webvtt-lssdh-ios8"] = download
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
        ),
        msl=FakeMsl(manifest),
    )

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
        {"urls": [{"url": "https://user:secret@cdn.test/subtitle.vtt"}]},
        {"urls": [{"url": "https://cdn.test\\evil.test/subtitle.vtt"}]},
        {"urls": [{"url": "https://cdn.test:badport/subtitle.vtt"}]},
        {"urls": [{"url": "not a URL"}]},
        {"downloadUrls": {"main": ""}},
    ],
)
def test_get_tracks_rejects_subtitle_downloads_without_an_https_url(download: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="invalid subtitle URLs"):
        tracks_with_subtitle_download(download)


def test_get_tracks_skips_unsafe_https_subtitle_url_for_safe_fallback() -> None:
    tracks = tracks_with_subtitle_download(
        {
            "urls": [
                {"url": "https://user:secret@cdn.test/subtitle.vtt"},
                {"url": "https://cdn.test/safe-subtitle.vtt"},
            ]
        }
    )

    assert tracks.subtitles[0].url == "https://cdn.test/safe-subtitle.vtt"


@pytest.mark.parametrize(
    ("mapper", "profile", "expected"),
    [
        (_video_codec, "playready-h264hpl40-dash", Video.Codec.AVC),
        (_video_codec, "hevc-main10-L51-dash-cenc", Video.Codec.HEVC),
        (_audio_codec, "heaac-2-dash", Audio.Codec.AAC),
        (_audio_codec, "dd-5.1-dash", Audio.Codec.AC3),
        (_audio_codec, "ddplus-5.1-dash", Audio.Codec.EC3),
        (_subtitle_codec, "webvtt-lssdh-ios8", Subtitle.Codec.WebVTT),
    ],
)
def test_netflix_profiles_map_to_downstream_codecs(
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


def chapter_pairs(data: dict[str, object]) -> list[tuple[str | None, str]]:
    title = Movie(id_=80057281, service=NF, name="The Movie", data=data)
    chapters = make_service().get_chapters(title)
    assert isinstance(chapters, Chapters)
    return [(chapter.name, chapter.timestamp) for chapter in chapters]


def test_get_chapters_reads_credit_marker_in_milliseconds() -> None:
    # Shape captured live: skipMarkers holds integer milliseconds, creditsOffset is seconds.
    assert chapter_pairs(
        {
            "skipMarkers": {"credit": {"start": 5000, "end": 23625}, "recap": {"start": 0, "end": 0}},
            "runtime": 3462,
            "creditsOffset": 3279,
        }
    ) == [
        (None, "00:00:00.000"),
        ("Intro", "00:00:05.000"),
        ("Main", "00:00:23.625"),
        ("Credits", "00:54:39.000"),
    ]


def test_get_chapters_reads_recap_marker() -> None:
    assert chapter_pairs(
        {
            "skipMarkers": {"credit": {"start": 0, "end": 0}, "recap": {"start": 5000, "end": 136320}},
            "creditsOffset": 3279,
        }
    ) == [
        (None, "00:00:00.000"),
        ("Recap", "00:00:05.000"),
        ("Main", "00:02:16.320"),
        ("Credits", "00:54:39.000"),
    ]


def test_get_chapters_names_both_markers_when_recap_and_credit_share_a_start() -> None:
    assert chapter_pairs(
        {"skipMarkers": {"credit": {"start": 5000, "end": 23625}, "recap": {"start": 5000, "end": 136320}}}
    ) == [
        (None, "00:00:00.000"),
        ("Recap / Intro", "00:00:05.000"),
        ("Main", "00:00:23.625"),
        ("Main", "00:02:16.320"),
    ]


def test_get_chapters_adds_a_zero_start_marker_after_a_later_one() -> None:
    # Chapters inserts its own unnamed zero chapter on the first add, then rejects an explicit one.
    assert chapter_pairs(
        {"skipMarkers": {"credit": {"start": 5000, "end": 23625}, "recap": {"start": 0, "end": 136320}}}
    ) == [
        ("Recap", "00:00:00.000"),
        ("Intro", "00:00:05.000"),
        ("Main", "00:00:23.625"),
        ("Main", "00:02:16.320"),
    ]


def test_get_chapters_adds_a_zero_start_intro_before_a_later_recap() -> None:
    assert chapter_pairs(
        {"skipMarkers": {"credit": {"start": 0, "end": 23625}, "recap": {"start": 5000, "end": 136320}}}
    ) == [
        ("Intro", "00:00:00.000"),
        ("Recap", "00:00:05.000"),
        ("Main", "00:00:23.625"),
        ("Main", "00:02:16.320"),
    ]


@pytest.mark.parametrize(
    ("markers", "expected"),
    [
        ({"credit": {"start": 5000, "end": 23625}}, ("Intro", "00:00:05.000")),
        ({"credit": {"start": 1000, "end": 5000}}, ("Main", "00:00:05.000")),
    ],
)
def test_get_chapters_keeps_a_marker_chapter_that_lands_on_the_credits_offset(
    markers: dict[str, object], expected: tuple[str, str]
) -> None:
    # Chapters rejects a repeated timestamp, so the existing chapter keeps its name.
    pairs = chapter_pairs({"skipMarkers": markers, "creditsOffset": 5})
    assert expected in pairs
    assert [timestamp for _, timestamp in pairs].count("00:00:05.000") == 1


def test_get_chapters_names_a_marker_start_over_another_marker_end() -> None:
    assert chapter_pairs(
        {"skipMarkers": {"credit": {"start": 5000, "end": 23625}, "recap": {"start": 1000, "end": 5000}}}
    ) == [
        (None, "00:00:00.000"),
        ("Recap", "00:00:01.000"),
        ("Intro", "00:00:05.000"),
        ("Main", "00:00:23.625"),
    ]


@pytest.mark.parametrize(
    "markers",
    [
        {"credit": {"start": 0, "end": 0}, "recap": {"start": 0, "end": 0}},
        {"credit": {"start": 30000, "end": 30000}},
        {"credit": {"start": 40000, "end": 30000}},
        {"credit": {"start": None, "end": None}, "recap": {"start": None, "end": None}},
        {"intro": {"start": 12500, "end": 42000}},
        {},
    ],
)
def test_get_chapters_skips_empty_or_unknown_markers(markers: dict[str, object]) -> None:
    assert chapter_pairs({"skipMarkers": markers, "creditsOffset": 5400}) == [
        (None, "00:00:00.000"),
        ("Credits", "01:30:00.000"),
    ]


def test_audio_widevine_license_returns_provider_payload() -> None:
    msl = FakeMsl([{"licenseResponseBase64": "license-response"}])
    service = make_service(msl=msl)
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
    call = msl.calls[0]
    application_data = call[2]
    parameters = application_data["params"]
    assert isinstance(parameters, list)
    assert parameters[0]["challengeBase64"] == base64.b64encode(b"challenge").decode()


# ---------------------------------------------------------------------------
# search() — the website's Pinot GraphQL search page
# ---------------------------------------------------------------------------


class FakeCacheEntry:
    """Mirrors core's keyed Cacher entry: falsy while empty, set() writes in place."""

    def __init__(self, data: object = None) -> None:
        self.data = data
        self.expired = False
        self.sets: list[tuple[object, object]] = []

    def __bool__(self) -> bool:
        return bool(self.data)

    def set(self, data: object, expiration: object = None) -> None:
        self.sets.append((data, expiration))
        self.data = data


class FakeCache:
    """Mirrors core's root Cacher: an empty root is falsy, and get() always returns the keyed entry."""

    def __init__(self, data: object = None) -> None:
        self.entry = FakeCacheEntry(data)

    def __bool__(self) -> bool:
        return False

    def get(self, key: str) -> FakeCacheEntry:
        return self.entry


def gallery_entity(kind: str, video_id: int, display: str) -> dict[str, object]:
    return {
        "node": {
            "__typename": "PinotStandardBoxshotEntityTreatment",
            "displayString": display,
            "unifiedEntity": {"__typename": kind, "unifiedEntityId": f"Video:{video_id}", "videoId": video_id},
        }
    }


def gallery_section(*entities: dict[str, object]) -> dict[str, object]:
    return {
        "__typename": "PinotGallerySection",
        "displayString": "Movies & TV",
        "entities": {"edges": list(entities), "totalCount": len(entities)},
    }


def suggestion_section() -> dict[str, object]:
    return {
        "__typename": "PinotListSection",
        "displayString": "More to explore",
        "entities": {"edges": [{"node": {"__typename": "PinotSuggestionEntityTreatment", "displayString": "rogue"}}]},
    }


def search_page(*sections: dict[str, object]) -> dict[str, object]:
    return {
        "data": {
            "page": {
                "__typename": "PinotDefaultQuerySearchPage",
                "sections": {"edges": [{"node": section} for section in sections], "totalCount": len(sections)},
            }
        }
    }


def make_search_service(*responses: FakeResponse, cache: FakeCache | None = None) -> NF:
    service = make_service(*responses)
    service.title = "rogue"
    service.session.cookies.set("NetflixId", "test-web-session", domain=".netflix.com")
    service.session.cookies.set("SecureNetflixId", "test-secure-web-session", domain=".netflix.com")
    if cache is not None:
        service.cache = cache
    return service


def _web_cookie_jar() -> RequestsCookieJar:
    cookies = RequestsCookieJar()
    cookies.set("NetflixId", "test-web-session", domain=".netflix.com")
    cookies.set("SecureNetflixId", "test-secure-web-session", domain=".netflix.com")
    return cookies


def make_cdm_less_service(*responses: FakeResponse) -> NF:
    # #398: the core search command builds the service with no CDM.
    service = make_service(*responses)
    service.title = "rogue"
    service.ctx.obj.cdm = None
    service._playback = None
    return service


def test_search_authenticates_with_browser_cookies_when_no_cdm_is_loaded() -> None:
    service = make_cdm_less_service(FakeResponse(search_page(gallery_section(gallery_entity("Movie", 1, "Rogue")))))

    with patch("downstream.services.NF.playback.MslClient.handshake") as handshake:
        service.authenticate(_web_cookie_jar(), None)
    results = list(service.search())

    handshake.assert_not_called()
    assert service._playback is None
    assert [result.id for result in results] == ["1"]
    assert service.session.post_calls[0][0] == "https://netflix.test/graphql"


def test_authenticate_without_a_cdm_needs_browser_cookies() -> None:
    service = make_cdm_less_service()
    credential = Credential("user@example.test", "password")

    with patch.object(NF, "_authenticate_android") as android:
        with pytest.raises(
            ValueError, match="requires a Widevine or PlayReady CDM; search without one needs NetflixId"
        ):
            service.authenticate(None, credential)

    android.assert_not_called()
    assert service.session.post_calls == []


def test_authenticate_accepts_a_playready_cdm() -> None:
    service = make_service()
    service.cdm.is_playready = True

    with (
        patch("downstream.services.NF.playback.MslClient.handshake") as handshake,
        patch("downstream.services.NF.playback.create_playready_manifest_challenge", return_value="pr-b64"),
    ):
        service.authenticate(_web_cookie_jar(), None)

    assert isinstance(service._playback, WebPlayback)
    assert service._playback.playready_challenge == "pr-b64"
    handshake.assert_called_once()


def test_authenticate_rejects_a_cdm_that_is_neither_widevine_nor_playready() -> None:
    service = make_service()
    service.cdm.is_playready = False
    service.cdm.drm_system = "clearkey"

    with pytest.raises(ValueError, match="Netflix currently requires a Widevine or PlayReady CDM"):
        service.authenticate(_web_cookie_jar(), None)


def test_requesting_tracks_without_a_cdm_fails_before_the_manifest_request() -> None:
    service = make_cdm_less_service()
    service.authenticate(_web_cookie_jar(), None)
    title = Movie(id_="80057281", service=NF, name="Test", data={"id": 80057281})

    with pytest.raises(ValueError, match="Netflix currently requires a Widevine or PlayReady CDM"):
        service.get_tracks(title)

    assert service.session.post_calls == []


def test_search_requires_web_cookies() -> None:
    service = make_search_service(FakeResponse(search_page(gallery_section())))
    service.session.cookies.clear()

    with pytest.raises(ValueError, match="browser cookies"):
        list(service.search())

    assert service.session.post_calls == []


def test_search_requires_both_web_cookies() -> None:
    service = make_search_service(FakeResponse(search_page(gallery_section())))
    service.session.cookies.clear(".netflix.com", "/", "SecureNetflixId")

    with pytest.raises(ValueError, match="browser cookies"):
        list(service.search())

    assert service.session.post_calls == []


def test_search_rejects_an_android_session_with_web_cookies() -> None:
    service = make_search_service(FakeResponse(search_page(gallery_section())))
    service._playback = AndroidPlayback(
        android=SimpleNamespace(),  # type: ignore[arg-type]
        cdm=service.cdm,
        config=service.config,
        log=service.log,
    )

    with pytest.raises(ValueError, match="browser cookies"):
        list(service.search())

    assert service.session.post_calls == []


def test_search_yields_movie_and_show_results() -> None:
    page = search_page(
        gallery_section(
            gallery_entity("Movie", 81607404, "Rogue Agent"),
            gallery_entity("Show", 81556755, "Rogue City"),
        ),
        suggestion_section(),
    )
    service = make_search_service(FakeResponse(page))

    results = list(service.search())

    assert [(r.id, r.title, r.label, r.url) for r in results] == [
        ("81607404", "Rogue Agent", "Movie", "https://www.netflix.com/title/81607404"),
        ("81556755", "Rogue City", "TV Show", "https://www.netflix.com/title/81556755"),
    ]
    url, kwargs = service.session.post_calls[0]
    assert url == "https://netflix.test/graphql"
    body = kwargs["json"]
    assert body["operationName"] == "SearchPageQueryResults"
    assert body["variables"]["searchTerm"] == "rogue"
    assert body["variables"]["options"]["session"]["id"]
    persisted = body["extensions"]["persistedQuery"]
    assert persisted["version"] == 102
    assert isinstance(persisted["id"], str) and persisted["id"]


def test_search_skips_junk_and_unsupported_entities() -> None:
    page = search_page(
        gallery_section(
            gallery_entity("Game", 70000001, "A Game"),
            gallery_entity("Movie", 81607404, ""),
            {"node": {"__typename": "PinotStandardBoxshotEntityTreatment", "displayString": "No Entity"}},
            gallery_entity("Show", 81556755, "Rogue City"),
        )
    )
    service = make_search_service(FakeResponse(page))

    results = list(service.search())

    assert [(r.id, r.title) for r in results] == [("81556755", "Rogue City")]


def test_search_empty_when_no_gallery_sections() -> None:
    service = make_search_service(FakeResponse(search_page(suggestion_section())))

    assert list(service.search()) == []


def test_search_raises_on_graphql_errors() -> None:
    payload = {"errors": [{"message": " boom "}], "data": None}
    service = make_search_service(FakeResponse(payload))

    with pytest.raises(ValueError, match="Netflix search failed"):
        list(service.search())


def test_search_refreshes_stale_persisted_query_id() -> None:
    stale = {"errors": [{"message": "PersistedQueryNotFound", "extensions": {"code": "PERSISTED_QUERY_NOT_FOUND"}}]}
    browse_html = (
        '<html><script src="https://assets.nflxext.com/web/ffe/wp/ui/akira/akiraClient.deadbeef.js"></script></html>'
    )
    bundle_js = 'i.SearchPageQueryResultsDocument={__meta__:{q:"11111111-2222-3333-4444-555555555555"},kind:"Document"}'
    fresh_id = "11111111-2222-3333-4444-555555555555"
    page = search_page(gallery_section(gallery_entity("Movie", 81607404, "Rogue Agent")))
    cache = FakeCache()
    service = make_search_service(
        FakeResponse(stale),
        FakeResponse(None, text=browse_html),
        FakeResponse(None, text=bundle_js),
        FakeResponse(page),
        cache=cache,
    )

    results = list(service.search())

    assert [(r.id, r.title) for r in results] == [("81607404", "Rogue Agent")]
    assert len(service.session.post_calls) == 2
    retry_body = service.session.post_calls[1][1]["json"]
    assert retry_body["extensions"]["persistedQuery"]["id"] == fresh_id
    assert cache.entry.sets and cache.entry.sets[0][0] == fresh_id
    # core's Cacher accepts seconds-until-expiration; a datetime mixes naive and aware
    # comparisons, so the cache must use a duration.
    expiration = cache.entry.sets[0][1]
    assert isinstance(expiration, int) and expiration > 0
    get_urls = [url for url, _ in service.session.calls]
    assert get_urls == [
        "https://netflix.test/browse",
        "https://assets.nflxext.com/web/ffe/wp/ui/akira/akiraClient.deadbeef.js",
    ]


def test_search_prefers_cached_persisted_query_id() -> None:
    page = search_page(gallery_section(gallery_entity("Movie", 81607404, "Rogue Agent")))
    service = make_search_service(FakeResponse(page), cache=FakeCache("cached-query-id"))

    list(service.search())

    body = service.session.post_calls[0][1]["json"]
    assert body["extensions"]["persistedQuery"]["id"] == "cached-query-id"


def test_search_request_body_matches_the_live_gateway_contract() -> None:
    """The full request body Netflix accepted live 2026-11-10, normalizing the session id."""
    page = search_page(gallery_section(gallery_entity("Movie", 81607404, "Rogue Agent")))
    service = make_search_service(FakeResponse(page))

    list(service.search())

    body = service.session.post_calls[0][1]["json"]
    session_id = body["variables"]["options"]["session"]["id"]
    assert isinstance(session_id, str) and len(session_id) == 32
    artwork = {
        "artworkType": "SDP",
        "dimension": {"width": 342, "height": 192},
        "features": {"enableLockBadgeChecks": True, "fallbackStrategy": "STILL"},
    }
    video_kinds = ["MOVIE", "SHOW", "EPISODE", "SEASON", "SUPPLEMENTAL", "SPORT_EVENT"]
    gallery_treatment = {
        "pinotStandardBoxshot": {"base": {"canHandleEntityKinds": video_kinds}},
        "pinotStandardCloudAppIcon": {"base": {"canHandleEntityKinds": ["GAME"]}},
        "pinotStandardMobileAppIcon": {"base": {"canHandleEntityKinds": ["GAME"]}},
    }
    gallery_section_caps = {"base": {"capabilitiesByEntityTreatment": gallery_treatment, "maxTotalEntities": 300}}
    expected = {
        "operationName": "SearchPageQueryResults",
        "variables": {
            "searchTerm": "rogue",
            "pageSize": 48,
            "options": {
                "pageCapabilities": {
                    "base": {
                        "canHandlePlayingCloudGames": False,
                        "capabilitiesBySection": {
                            "pinotGallery": {
                                "base": {
                                    "capabilitiesBySectionTreatment": {
                                        "pinotCreatorHome": gallery_section_caps,
                                        "pinotStandard": gallery_section_caps,
                                    }
                                }
                            },
                            "pinotList": {
                                "base": {
                                    "capabilitiesBySectionTreatment": {
                                        "pinotSuggestions": {
                                            "base": {
                                                "capabilitiesByEntityTreatment": {
                                                    "pinotSuggestion": {
                                                        "base": {
                                                            "canHandleEntityKinds": [
                                                                "AUTOCOMPLETE",
                                                                *video_kinds,
                                                                "CHARACTER",
                                                                "GENERIC_CONTAINER",
                                                                "GENRE",
                                                                "PERSON",
                                                            ]
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            },
                        },
                        "maxTotalSections": 24,
                    },
                    "canHandleComplexSectionId": True,
                    "canSupportPreLaunchGames": False,
                },
                "session": {"id": session_id},
            },
            "eddEnabled": False,
            "loceEnabled": False,
            "includeSearchDestinationCards": False,
            "channelsCardV2Enabled": False,
            "endCursor": None,
            "galleryVersion": None,
            "selectedSuggestionId": None,
            "carouselPageSize": 12,
            "carouselAfterCursor": None,
            "carouselVersion": None,
            "fetchHighResCards": False,
            "imageParamsForStandardBoxart": artwork,
            "imageParamsForStandardBoxartHighRes": artwork,
            "imageParamsForCloudGameBoxart": artwork,
            "imageParamsForCloudGameBoxartHighRes": artwork,
            "imageParamsForMobileGameBoxart": artwork,
            "imageParamsForPodcastEpisodicStill": artwork,
            "imageParamsForPodcastEpisodicStillHighRes": artwork,
            "imageParamsForPodcastEpisodicLogo": artwork,
            "imageParamsForRankedBoxart": artwork,
            "imageParamsForContinueWatchingBoxart": artwork,
            "imageParamsForContinueWatchingBoxartHighRes": artwork,
            "imageParamsForCharacterCircle": artwork,
            "imageParamsForChannel": artwork,
            "imageParamsForChannelLogo": artwork,
            "imageParamsForEntryPointBackground": artwork,
            "imageParamsForEntryPointLogo": artwork,
        },
        "extensions": {"persistedQuery": {"id": "a55510de-dd9d-4698-929b-05d6579e6496", "version": 102}},
    }
    assert body == expected


def test_constructor_keeps_free_text_search_query() -> None:
    ctx = SimpleNamespace(obj=SimpleNamespace(cdm=None))
    with patch.object(Service, "__init__", lambda self, ctx: None):
        service = NF(ctx, "rogue one")
    assert service.title == "rogue one"


def test_constructor_keeps_http_prefixed_title_text() -> None:
    ctx = SimpleNamespace(obj=SimpleNamespace(cdm=None))
    with patch.object(Service, "__init__", lambda self, ctx: None):
        service = NF(ctx, "HTTP: The Story of the Web")
    assert service.title == "HTTP: The Story of the Web"


def test_constructor_rejects_foreign_urls() -> None:
    ctx = SimpleNamespace(obj=SimpleNamespace(cdm=None))
    with (
        patch.object(Service, "__init__", lambda self, ctx: None),
        pytest.raises(ValueError, match="Netflix title ID or URL"),
    ):
        NF(ctx, "https://example.com/title/80057281")


def metadata_response(status_code: int, body: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body.encode()
    response.url = "https://netflix.test/metadata?movieid=80057281"
    return response


def test_get_titles_reports_a_rejected_cookie_session_without_the_url() -> None:
    service = make_service(metadata_response(401, ""))

    with pytest.raises(ValueError, match="Netflix cookie session rejected") as caught:
        service.get_titles()

    assert "://" not in str(caught.value)


def test_get_titles_reports_a_non_json_metadata_body_as_region_or_id() -> None:
    service = make_service(metadata_response(200, "<html><body>Not available</body></html>"))

    with pytest.raises(ValueError, match="not available in this region, or the title ID is wrong") as caught:
        service.get_titles()

    assert "://" not in str(caught.value)


def test_get_titles_does_not_chain_the_metadata_body_to_the_error() -> None:
    service = make_service(metadata_response(200, "<html><body>Not available</body></html>"))

    with pytest.raises(ValueError, match="no title metadata") as caught:
        service.get_titles()

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_get_titles_rejects_a_search_query() -> None:
    service = make_service()
    service.title = "rogue"

    with pytest.raises(ValueError, match="search query"):
        service.get_titles()


def test_search_result_urls_round_trip_parse_title() -> None:
    page = search_page(
        gallery_section(
            gallery_entity("Movie", 81607404, "Rogue Agent"),
            gallery_entity("Show", 81556755, "Rogue City"),
        )
    )
    service = make_search_service(FakeResponse(page))

    for result in service.search():
        assert result.url is not None
        assert NF.parse_title(result.url) == result.id


def test_artwork_is_populated_across_search_series_and_movie() -> None:
    from downstream.downloader.core.wire import serialize_title

    good_edge = gallery_entity("Show", 80057281, "Stranger Things")
    good_edge["node"]["contextualArtwork"] = {
        "artwork": {"url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/search-boxart.jpg"}
    }
    bad_edge = gallery_entity("Movie", 80230399, "Extraction")
    bad_edge["node"]["contextualArtwork"] = {"artwork": {"url": "http://insecure.example/bad.jpg"}}
    search_svc = make_search_service(FakeResponse(search_page(gallery_section(good_edge, bad_edge))))
    results = list(search_svc.search())
    assert results[0].image == "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/search-boxart.jpg"
    assert results[1].image is None

    series_meta = {
        "video": {
            "id": 80057281,
            "type": "show",
            "title": "Stranger Things",
            "year": 2016,
            "boxart": [
                {"w": 284, "h": 405, "url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/box-sm.jpg"},
                {"w": 426, "h": 607, "url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/box-lg.jpg"},
            ],
            "seasons": [
                {
                    "seq": 1,
                    "episodes": [
                        {
                            "id": 80077368,
                            "seq": 1,
                            "title": "The Vanishing of Will Byers",
                            "thumbs": [
                                {"w": 350, "h": 197, "url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/ep-sm.jpg"}
                            ],
                            "stills": [
                                {
                                    "w": 1920,
                                    "h": 1080,
                                    "url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/ep-hd.jpg",
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    }
    series_svc = make_service(FakeResponse(series_meta))
    serialized_ep = serialize_title(series_svc.get_titles()[0], series_svc)
    assert serialized_ep["cover_url"] == "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/ep-hd.jpg"
    assert serialized_ep["series_cover_url"] == "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/box-lg.jpg"

    movie_meta = {
        "video": {
            "id": 80230399,
            "type": "movie",
            "title": "Extraction",
            "year": 2020,
            "boxart": [{"w": 426, "h": 607, "url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/movie-box.jpg"}],
        }
    }
    movie_svc = make_service(FakeResponse(movie_meta))
    movie_svc.title = "80230399"
    assert (
        serialize_title(movie_svc.get_titles()[0], movie_svc)["cover_url"]
        == "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/movie-box.jpg"
    )

    bad_movie_meta = {
        "video": {
            "id": 80230399,
            "type": "movie",
            "title": "Extraction",
            "cover_url": "http://spoofed.example/bad.jpg",
            "boxart": [{"w": 426, "h": 607, "url": "http://insecure.example/bad.jpg"}],
        }
    }
    bad_movie_svc = make_service(FakeResponse(bad_movie_meta))
    bad_movie_svc.title = "80230399"
    assert serialize_title(bad_movie_svc.get_titles()[0], bad_movie_svc)["cover_url"] is None

    stills_only_movie_meta = {
        "video": {
            "id": 80230399,
            "type": "movie",
            "title": "Extraction",
            "stills": [{"w": 1280, "h": 720, "url": "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/movie-still.jpg"}],
        }
    }
    stills_only_svc = make_service(FakeResponse(stills_only_movie_meta))
    stills_only_svc.title = "80230399"
    assert (
        serialize_title(stills_only_svc.get_titles()[0], stills_only_svc)["cover_url"]
        == "https://occ-0-7262-2567.1.nflxso.net/dnm/api/v6/movie-still.jpg"
    )


@pytest.mark.parametrize(
    ("attribute", "configured", "expected"),
    [
        pytest.param(None, None, "en-US", id="pre-49-runtime-keeps-en-US"),
        pytest.param("en-AU", None, "en-AU", id="service-attribute"),
        pytest.param(None, "de", "de", id="service-config"),
        pytest.param("fr", "de", "fr", id="attribute-beats-config"),
    ],
)
def test_get_titles_requests_metadata_in_the_service_default_language(
    attribute: str | None, configured: str | None, expected: str
) -> None:
    service = make_service(FakeResponse({"video": {"id": 1, "type": "movie", "title": "M", "year": 2025}}))
    if attribute is not None:
        service.default_language = attribute
    if configured is not None:
        service.config["default_language"] = configured

    service.get_titles()

    assert service.session.calls[0][1]["params"]["languages"] == expected


def test_get_titles_cached_separates_languages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)

    def build(lang: str, title_name: str) -> NF:
        svc = make_service(
            FakeResponse({"video": {"id": 80057281, "type": "movie", "title": title_name, "year": 2025}})
        )
        svc.ctx = SimpleNamespace(parent=SimpleNamespace(params={}))
        svc.credential = None
        svc.current_region = "au"
        svc.title_cache = TitleCacher("NF")
        svc.cache_dir = tmp_path / "NF"
        svc.log = logging.getLogger("NF")
        svc.config["default_language"] = lang
        svc.default_language = lang
        return svc

    en_svc = build("en-AU", "The Movie")
    en_repeat = build("en-AU", "Unexpected network title")
    de_svc = build("de", "Der Film")

    assert en_svc.get_titles_cached()[0].name == "The Movie"
    assert en_repeat.get_titles_cached()[0].name == "The Movie"
    assert not en_repeat.session.calls
    assert de_svc.get_titles_cached()[0].name == "Der Film"
    assert len(de_svc.session.calls) == 1


def test_get_titles_cached_recovers_unreadable_locale_cache_with_title_cache_region(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(downstream_config.directories, "cache", tmp_path)
    monkeypatch.setattr(NF, "title_cache_region", property(lambda self: "r-au_l-en-au"), raising=False)

    service = make_service(
        FakeResponse({"video": {"id": 80057281, "type": "movie", "title": "The Movie", "year": 2025}})
    )
    service.config["default_language"] = "en-AU"
    service.ctx = SimpleNamespace(parent=SimpleNamespace(params={}))
    service.credential = None
    service.current_region = "au"
    service.title_cache = TitleCacher("NF")
    service.cache_dir = tmp_path / "NF"
    service.log = logging.getLogger("NF")

    def fake_super_cached(self_svc: Service, title_id: str | None = None) -> Movies:
        return self_svc.title_cache.get_cached_titles(
            title_id=str(title_id or self_svc.title),
            fetch_function=self_svc.get_titles,
            region=self_svc.title_cache_region,
            account_hash=None,
            no_cache=False,
            reset_cache=False,
        )

    monkeypatch.setattr(Service, "get_titles_cached", fake_super_cached)
    cache_key = service.title_cache.generate_cache_key(service.title, "r-au_l-en-au")
    cache_file = service.cache_dir / f"{cache_key}.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("null", encoding="utf8")

    titles = service.get_titles_cached()

    assert titles[0].name == "The Movie"
    assert service.title_cache.cacher.get(cache_key).data[0].name == "The Movie"


def _cookie_jar() -> RequestsCookieJar:
    cookies = RequestsCookieJar()
    cookies.set("NetflixId", "cookie-one", domain=".netflix.com")
    cookies.set("SecureNetflixId", "cookie-two", domain=".netflix.com")
    return cookies


def follow_kinds(service: NF, devices: dict[str | None, object]) -> list[str | None]:
    """Give ``service`` core's ``follow_client``: it loads the device of the reported kind and records each kind."""
    followed: list[str | None] = []

    def follow(served: NF) -> None:
        followed.append(kind := reported_client(served))
        served.ctx.obj.cdm = devices.get(kind, served.ctx.obj.cdm)

    service.ctx.obj.follow_client = follow
    return followed


def android_cdm() -> FakeCdm:
    cdm = FakeCdm()
    cdm.device_type = "ANDROID"  # type: ignore[attr-defined]
    return cdm


@pytest.mark.parametrize(
    ("with_cookies", "credential", "client"),
    [(True, None, "web"), (True, Credential("username", "password"), "web"), (False, Credential("u", "p"), "android")],
)
def test_authenticate_reports_the_client_kind_and_connects_at_once_without_client_keys(
    with_cookies: bool, credential: Credential | None, client: str
) -> None:
    # #191: a cdm entry with no client keys keeps the device loaded before authenticate().
    service = make_service()
    service._playback = None
    first = service.cdm
    followed = follow_kinds(service, {})

    with (
        patch("downstream.services.NF.playback.MslClient.handshake", return_value=FakeMsl()),
        patch.object(service, "_authenticate_android", return_value=False) as authenticate_android,
    ):
        service.authenticate(_cookie_jar() if with_cookies else RequestsCookieJar(), credential)

    assert service.cdm_client == client
    assert followed == [None]
    assert service.cdm is first
    assert (authenticate_android.call_count == 1) is (client == "android")
    assert isinstance(service._playback, WebPlayback) is (client == "web")


def test_web_client_connects_at_authenticate_on_the_device_core_loads_for_it() -> None:
    service = make_service()
    service._playback = None
    service.cdm_clients = ("android", "web")
    first, web = service.cdm, FakeCdm()
    follow_kinds(service, {"web": web})

    with patch("downstream.services.NF.playback.MslClient.handshake", return_value=FakeMsl()) as handshake:
        service.authenticate(_cookie_jar(), Credential("username", "password"))

    assert reported_client(service) == "web"
    assert isinstance(service._playback, WebPlayback)
    handshake.assert_called_once()
    assert web.closed and web.certificate == "public-netflix-certificate"
    assert not first.closed


@pytest.mark.parametrize("title", ["80057281", ""], ids=["download", "sign-in-only"])
def test_android_sign_in_runs_at_authenticate_on_the_device_core_loads_for_it(title: str) -> None:
    # #191 review: a deferred Android sign-in left the title metadata request without the session it needs (HTTP 401).
    service = make_service()
    service.title = title
    service._playback = None
    service.cdm_clients = ("android", "web")
    service.cdm.device_type = "CHROME"
    service.cache = SimpleNamespace(service_tag="NF")
    credential = Credential("username", "password")
    android, android_session = android_cdm(), object()
    follow_kinds(service, {"android": android})

    with patch(
        "downstream.services.NF.load_or_bootstrap_android_session", return_value=(android_session, True)
    ) as load:
        service.authenticate(RequestsCookieJar(), credential)

    assert reported_client(service) == "android"
    assert load.call_args.kwargs["cdm"] is android
    assert isinstance(service._playback, AndroidPlayback)
    assert service._playback.android is android_session
    assert service._playback.cdm is android
    assert service._fallback_credential is credential


def test_android_only_client_key_prefers_credentials_over_cookies() -> None:
    service = make_service()
    service.cdm_clients = ("android",)

    with patch.object(service, "_authenticate_android", return_value=False) as authenticate_android:
        service.authenticate(_cookie_jar(), Credential("username", "password"))

    assert service.cdm_client == "android"
    authenticate_android.assert_called_once()


def test_client_keys_still_require_cookies_or_credentials_at_authenticate() -> None:
    service = make_service()
    service.cdm_clients = ("android", "web")

    with pytest.raises(EnvironmentError, match="NetflixId and SecureNetflixId"):
        service.authenticate(RequestsCookieJar(), None)


def test_get_tracks_reads_the_live_cdm() -> None:
    service = make_service()
    service.ctx.obj.cdm = SimpleNamespace(drm_system="clearkey")

    with pytest.raises(ValueError, match="requires a Widevine or PlayReady CDM"):
        service.get_tracks(Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281}))


def test_cookie_rejection_falls_back_on_the_android_device_of_the_cdm_entry() -> None:
    # #191 review: the fallback checked the active Chrome device and raised the rejection instead of signing in.
    service = make_service(msl=FakeMsl(MslError("Browser session rejected", response_code=4)))
    service.cdm.device_type = "CHROME"
    service.cdm_clients = ("android", "web")
    service.cdm_client = "web"
    service._fallback_credential = Credential("username", "password")
    android = android_cdm()
    followed = follow_kinds(service, {"android": android})
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})
    manifest = manifest_payload()
    devices: list[object] = []

    class FakeAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            return manifest

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        devices.append(service.cdm)
        service._playback = FakeAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth):
        assert service._request_manifest(title) is manifest

    assert followed == ["android"]
    assert devices == [android]
    assert service.cdm_client == "android"


def test_authenticate_and_search_filter_netflix_cookies_by_domain_and_expiry() -> None:
    from requests.cookies import create_cookie

    foreign = RequestsCookieJar()
    foreign.set_cookie(create_cookie("NetflixId", "evil", domain=".evil.example"))
    foreign.set_cookie(create_cookie("SecureNetflixId", "evil-sec", domain=".evil.example"))
    service = make_service()
    with pytest.raises(EnvironmentError, match="NetflixId and SecureNetflixId"):
        service.authenticate(foreign, None)

    expired = RequestsCookieJar()
    expired.set_cookie(create_cookie("NetflixId", "old", domain=".netflix.com", expires=1))
    expired.set_cookie(create_cookie("SecureNetflixId", "old-sec", domain=".netflix.com", expires=1))
    service_expired = make_service()
    with pytest.raises(EnvironmentError, match="NetflixId and SecureNetflixId"):
        service_expired.authenticate(expired, None)

    search_svc = make_service()
    search_svc.title = "rogue"
    search_svc.session.cookies.set_cookie(create_cookie("NetflixId", "evil", domain=".evil.example"))
    search_svc.session.cookies.set_cookie(create_cookie("SecureNetflixId", "evil-sec", domain=".evil.example"))
    with pytest.raises(ValueError, match="browser cookies"):
        list(search_svc.search())


def test_refresh_persisted_query_id_rejects_untrusted_akira_bundle_host() -> None:
    browse_html = '<html><script src="https://evil.example/web/akiraClient.deadbeef.js"></script></html>'
    service = make_search_service(FakeResponse(None, text=browse_html))

    with pytest.raises(ValueError, match="web client bundle|untrusted"):
        service._refresh_persisted_query_id()

    assert [url for url, _kwargs in service.session.calls] == ["https://netflix.test/browse"]


def test_refresh_persisted_query_id_rejects_redirect_on_akira_bundle() -> None:
    browse_html = (
        '<html><script src="https://assets.nflxext.com/web/ffe/wp/ui/akira/akiraClient.deadbeef.js"></script></html>'
    )
    redirect = FakeResponse(None, text="")
    redirect.status_code = 302
    service = make_search_service(FakeResponse(None, text=browse_html), redirect)

    with pytest.raises(ValueError, match="redirect"):
        service._refresh_persisted_query_id()

    assert service.session.calls[1][1].get("allow_redirects") is False


def test_v4_tracks_never_leak_cad_token_in_serialized_tracks_and_scope_shared_license_url() -> None:
    from downstream.downloader.core.wire import serialize_tracks
    from downstream.services.NF.playback import WebPlayback

    shared_license_url = "https://license.test/shared"
    m1 = manifest_payload()
    m1["links"] = {"license": {"href": shared_license_url}}
    m1["_v4_xid"] = "111111111111111111"
    m2 = manifest_payload()
    m2["links"] = {"license": {"href": shared_license_url}}
    m2["_v4_xid"] = "222222222222222222"

    msl = FakeMsl(
        [{"licenseResponseBase64": "bGljMQ=="}],
        [{"licenseResponseBase64": "bGljMg=="}],
    )
    playback = WebPlayback(
        msl=msl,  # type: ignore[arg-type]
        esn="NFCDIE-03-TEST",
        manifest_challenge="",
        playready_challenge="pr-challenge",
        user_auth={"scheme": "NETFLIXID", "authdata": {"netflixid": "a", "securenetflixid": "b"}},
        config={"endpoints": {"license": "https://netflix.test/license"}},
    )
    playback._v4_sessions_by_xid["111111111111111111"] = "secret-cad-token-ep1"
    playback._v4_sessions_by_xid["222222222222222222"] = "secret-cad-token-ep2"
    playback.cad_token = "secret-cad-token-ep2"
    playback.xid = "222222222222222222"

    service = make_service()
    service._playback = playback
    tracks1 = service._tracks_from_manifest(m1, Language.get("en"))
    tracks2 = service._tracks_from_manifest(m2, Language.get("en"))

    ep1 = Movie(id_=101, service=NF, name="Ep 1", data={"id": 101})
    ep2 = Movie(id_=202, service=NF, name="Ep 2", data={"id": 202})
    serialized = json.dumps(serialize_tracks(tracks1, ep1))
    assert "secret-cad-token-ep1" not in serialized
    assert "cad_token" not in serialized

    service.get_playready_license(challenge=b"c1", title=ep1, track=next(iter(tracks1.videos)))
    service.get_playready_license(challenge=b"c2", title=ep2, track=next(iter(tracks2.videos)))

    assert msl.calls[0][2]["common"] == {"cadToken": "secret-cad-token-ep1"}
    assert msl.calls[0][2]["params"][0]["xid"] == "111111111111111111"  # type: ignore[index]
    assert msl.calls[1][2]["common"] == {"cadToken": "secret-cad-token-ep2"}
    assert msl.calls[1][2]["params"][0]["xid"] == "222222222222222222"  # type: ignore[index]


def test_nf_payload_guards_reject_bool_nan_and_inf() -> None:
    from downstream.services.NF import require_number

    for bad in (True, False, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="video width"):
            require_number(bad, "video width")

    service = make_service()
    movie = service._movie({"id": 1001, "title": "Film", "year": True})
    assert movie.year is None

    with pytest.raises(ValueError, match="invalid season number"):
        service._series({"title": "Show", "seasons": [{"seq": True, "episodes": []}]})
    with pytest.raises(ValueError, match="invalid episode number"):
        service._series({"title": "Show", "seasons": [{"seq": 1, "episodes": [{"seq": False, "id": 1}]}]})

    chapters_bool = service.get_chapters(
        Movie(
            id_=1001,
            service=NF,
            name="Film",
            data={"skipMarkers": {"credit": {"start": False, "end": True}}, "creditsOffset": True},
        )
    )
    assert list(chapters_bool) == []

    for bad_credits in (float("nan"), float("inf"), float("-inf"), 1e30):
        chapters = service.get_chapters(Movie(id_=1001, service=NF, name="Film", data={"creditsOffset": bad_credits}))
        assert list(chapters) == []

    for huge_bitrate in (1e308, 10**308):
        overflow_manifest = manifest_payload()
        overflow_manifest["video_tracks"][0]["streams"][0]["bitrate"] = huge_bitrate  # type: ignore[index]
        with pytest.raises(ValueError, match="video bitrate"):
            service._tracks_from_manifest(overflow_manifest, Language.get("en"))

    fps_overflow_manifest = manifest_payload()
    fps_overflow_manifest["video_tracks"][0]["streams"][0]["framerate_value"] = 10**309  # type: ignore[index]
    fps_overflow_manifest["video_tracks"][0]["streams"][0]["framerate_scale"] = 1  # type: ignore[index]
    with pytest.raises(ValueError, match="frame rate"):
        service._tracks_from_manifest(fps_overflow_manifest, Language.get("en"))

    channels_overflow_manifest = manifest_payload()
    channels_overflow_manifest["audio_tracks"][0]["streams"][0]["channels"] = 10**309  # type: ignore[index]
    with pytest.raises(ValueError, match="audio channels"):
        service._tracks_from_manifest(channels_overflow_manifest, Language.get("en"))


def _manifest_with_height(height: int) -> dict[str, object]:
    payload = manifest_payload()
    stream = payload["video_tracks"][0]["streams"][0]  # type: ignore[index]
    stream["res_h"] = height
    stream["res_w"] = 960 if height == 540 else 1920
    return payload


def _playready_cdm() -> SimpleNamespace:
    return SimpleNamespace(is_playready=True, security_level=2000)


def test_authenticate_uses_android_with_android_widevine_cdm_when_cookies_and_credentials_present() -> None:
    service = make_service()
    service._playback = None
    service.ctx.obj.cdm = android_cdm()
    credential = Credential("username", "password")

    with (
        patch.object(service, "_authenticate_android", return_value=False) as authenticate_android,
        patch("downstream.services.NF.playback.MslClient.handshake") as handshake,
    ):
        service.authenticate(_cookie_jar(), credential)

    assert service.cdm_client == "android"
    authenticate_android.assert_called_once_with(credential)
    handshake.assert_not_called()
    assert service.session.cookies.get("NetflixId") == "cookie-one"


def test_manifest_falls_back_to_android_when_web_playready_manifest_is_capped_at_540p() -> None:
    web_manifest = _manifest_with_height(540)
    android_manifest = _manifest_with_height(1080)
    service = make_service(msl=FakeMsl(web_manifest))
    playready = _playready_cdm()
    widevine = android_cdm()
    service.ctx.obj.cdm = playready
    service.ctx.obj.cdm_for = lambda system, quality=None: widevine if system == "widevine" else playready
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    class FakeAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            assert item is title
            return android_manifest

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        assert service.cdm is widevine
        service._playback = FakeAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth) as authenticate_android:
        tracks = service.get_tracks(title)

    authenticate_android.assert_called_once_with(service._fallback_credential)
    assert service.cdm is widevine
    assert service.cdm_client == "android"
    assert isinstance(service._playback, FakeAndroidPlayback)
    video = next(iter(tracks.videos))
    assert video.height == 1080
    assert video.drm is not None and video.drm[0].__class__.__name__ == "Widevine"


def test_manifest_keeps_web_manifest_when_android_fallback_does_not_improve_height() -> None:
    web_manifest = _manifest_with_height(540)
    android_manifest = _manifest_with_height(540)
    service = make_service(msl=FakeMsl(web_manifest))
    service.session.headers = {"User-Agent": "web-ua"}  # type: ignore[attr-defined]
    playready = _playready_cdm()
    widevine = android_cdm()
    service.ctx.obj.cdm = playready
    service.ctx.obj.cdm_for = lambda system, quality=None: widevine if system == "widevine" else playready
    service.cdm_client = "web"
    service._fallback_credential = Credential("username", "password")
    prior_playback = service._playback
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    class FakeAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            return android_manifest

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        service.session.headers["User-Agent"] = "android-ua"  # type: ignore[attr-defined]
        service._playback = FakeAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth) as authenticate_android:
        result = service._request_manifest(title)

    authenticate_android.assert_called_once_with(service._fallback_credential)
    assert result is web_manifest
    assert service._playback is prior_playback
    assert service.cdm is playready
    assert service.cdm_client == "web"
    assert service.session.headers == {"User-Agent": "web-ua"}  # type: ignore[attr-defined]


def test_manifest_keeps_web_manifest_when_android_fallback_fails() -> None:
    web_manifest = _manifest_with_height(540)
    service = make_service(msl=FakeMsl(web_manifest))
    service.session.headers = {"User-Agent": "web-ua"}  # type: ignore[attr-defined]
    playready = _playready_cdm()
    widevine = android_cdm()
    service.ctx.obj.cdm = playready
    service.ctx.obj.cdm_for = lambda system, quality=None: widevine if system == "widevine" else playready
    service.cdm_client = "web"
    service._fallback_credential = Credential("username", "password")
    prior_playback = service._playback
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    def failing_auth(credential: Credential, rejected: object = None) -> bool:
        service.session.headers["User-Agent"] = "android-ua"  # type: ignore[attr-defined]
        raise PermissionError("Netflix rejected the account password")

    with patch.object(service, "_authenticate_android", side_effect=failing_auth) as authenticate_android:
        result = service._request_manifest(title)

    authenticate_android.assert_called_once_with(service._fallback_credential)
    assert result is web_manifest
    assert service._playback is prior_playback
    assert service.cdm is playready
    assert service.cdm_client == "web"
    assert service.session.headers == {"User-Agent": "web-ua"}  # type: ignore[attr-defined]


def test_manifest_skips_android_fallback_for_sd_only_title_or_540p_request() -> None:
    for title_data, qualities in (
        ({"id": 80057281, "hd": False}, ()),
        ({"id": 80057281}, (540,)),
    ):
        web_manifest = _manifest_with_height(540)
        service = make_service(msl=FakeMsl(web_manifest))
        service.ctx.obj.cdm = _playready_cdm()
        service.ctx.obj.cdm_for = lambda system, quality=None: android_cdm()
        service._fallback_credential = Credential("username", "password")
        service.track_request = TrackRequest(qualities=qualities)
        title = Movie(id_=80057281, service=NF, name="The Movie", data=title_data)

        with patch.object(service, "_authenticate_android") as authenticate_android:
            result = service._request_manifest(title)

        assert result is web_manifest
        authenticate_android.assert_not_called()


def test_manifest_reauthenticates_expired_cached_android_session_during_540p_fallback() -> None:
    web_manifest = _manifest_with_height(540)
    android_manifest = _manifest_with_height(1080)
    service = make_service(msl=FakeMsl(web_manifest))
    playready = _playready_cdm()
    widevine = android_cdm()
    service.ctx.obj.cdm = playready
    service.ctx.obj.cdm_for = lambda system, quality=None: widevine if system == "widevine" else playready
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})
    rejected_calls: list[object] = []

    class StaleAndroidPlayback:
        android = SimpleNamespace(cache_data=lambda: {"esn": "stale"})

        def request_manifest(self, item: object) -> dict[str, object]:
            raise MslError("Expired android session", response_code=4)

    class FreshAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            return android_manifest

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        rejected_calls.append(rejected)
        if rejected is None:
            service._playback = StaleAndroidPlayback()  # type: ignore[assignment]
            return True
        service._playback = FreshAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth):
        result = service._request_manifest(title)

    assert result is android_manifest
    assert rejected_calls == [None, {"esn": "stale"}]
    assert service.cdm is widevine
    assert service.cdm_client == "android"


def test_authenticate_falls_back_to_cookies_when_auto_android_credentials_fail() -> None:
    service = make_service()
    service._playback = None
    service.session.headers = {"User-Agent": "web-ua"}  # type: ignore[attr-defined]
    service.ctx.obj.cdm = android_cdm()
    credential = Credential("username", "wrong-password")

    def failing_android(cred: Credential, rejected: object = None) -> bool:
        service.session.headers["User-Agent"] = "android-ua"  # type: ignore[attr-defined]
        service.session.cookies.set("NetflixId", "mutated", domain=".netflix.com")
        service.session.cookies.set("flwssn", "temp", domain=".netflix.com")
        raise PermissionError("Netflix rejected the account password")

    with (
        patch.object(service, "_authenticate_android", side_effect=failing_android) as authenticate_android,
        patch("downstream.services.NF.playback.MslClient.handshake", return_value=FakeMsl()) as handshake,
    ):
        service.authenticate(_cookie_jar(), credential)

    authenticate_android.assert_called_once_with(credential)
    handshake.assert_called_once()
    assert service.cdm_client == "web"
    assert isinstance(service._playback, WebPlayback)
    assert service._fallback_credential is None
    assert service.session.headers == {"User-Agent": "web-ua"}  # type: ignore[attr-defined]
    assert service.session.cookies.get("NetflixId") == "cookie-one"
    assert service.session.cookies.get("flwssn") is None


def test_manifest_restores_session_cookies_when_android_fallback_rolls_back() -> None:
    web_manifest = _manifest_with_height(540)
    android_manifest = _manifest_with_height(540)
    service = make_service(msl=FakeMsl(web_manifest))
    service.session.cookies.update(_cookie_jar())
    playready = _playready_cdm()
    widevine = android_cdm()
    service.ctx.obj.cdm = playready
    service.ctx.obj.cdm_for = lambda system, quality=None: widevine if system == "widevine" else playready
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    class FakeAndroidPlayback:
        def request_manifest(self, item: object) -> dict[str, object]:
            return android_manifest

    def fake_auth(credential: Credential, rejected: object = None) -> bool:
        service.session.cookies.set("NetflixId", "android-overwritten", domain=".netflix.com")
        service.session.cookies.set("nfvdid", "temp-android", domain=".netflix.com")
        service._playback = FakeAndroidPlayback()  # type: ignore[assignment]
        return False

    with patch.object(service, "_authenticate_android", side_effect=fake_auth):
        result = service._request_manifest(title)

    assert result is web_manifest
    assert service.session.cookies.get("NetflixId") == "cookie-one"
    assert service.session.cookies.get("SecureNetflixId") == "cookie-two"
    assert service.session.cookies.get("nfvdid") is None


def test_manifest_keeps_web_manifest_when_android_cdm_resolution_or_cache_raises() -> None:
    import click

    # 1. follow_client raising ClickException during Android CDM resolution
    web_manifest = _manifest_with_height(540)
    service = make_service(msl=FakeMsl(web_manifest))
    playready = _playready_cdm()
    service.ctx.obj.cdm = playready
    service.cdm_clients = ("android", "web")
    service.cdm_client = "web"
    service._fallback_credential = Credential("username", "password")
    prior_playback = service._playback
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    def broken_follow(served: NF) -> None:
        if served.cdm_client == "android":
            raise click.ClickException("Failed to load CDM")

    service.ctx.obj.follow_client = broken_follow
    assert service._request_manifest(title) is web_manifest
    assert service._playback is prior_playback
    assert service.cdm is playready
    assert service.cdm_client == "web"

    # 2. Filesystem OSError from Android session cache during fallback
    service2 = make_service(msl=FakeMsl(web_manifest))
    service2.ctx.obj.cdm = playready
    service2.ctx.obj.cdm_for = lambda system, quality=None: android_cdm() if system == "widevine" else playready
    service2.cdm_client = "web"
    service2._fallback_credential = Credential("username", "password")
    prior_playback2 = service2._playback

    with patch.object(service2, "_authenticate_android", side_effect=OSError("disk full")) as auth_android:
        assert service2._request_manifest(title) is web_manifest

    auth_android.assert_called_once()
    assert service2._playback is prior_playback2
    assert service2.cdm is playready
    assert service2.cdm_client == "web"


def test_manifest_keeps_540p_web_manifest_without_fallback_credential() -> None:
    web_manifest = _manifest_with_height(540)
    service = make_service(msl=FakeMsl(web_manifest))
    service.ctx.obj.cdm_for = lambda system, quality=None: android_cdm()
    service._fallback_credential = None
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    with patch.object(service, "_authenticate_android") as authenticate_android:
        result = service._request_manifest(title)

    assert result is web_manifest
    authenticate_android.assert_not_called()


def test_manifest_keeps_540p_web_manifest_when_no_widevine_cdm_is_configured() -> None:
    web_manifest = _manifest_with_height(540)
    service = make_service(msl=FakeMsl(web_manifest))
    playready = _playready_cdm()
    service.ctx.obj.cdm = playready

    def missing_widevine(system: str, quality: int | None = None) -> None:
        raise ValueError(f"no {system} device configured")

    service.ctx.obj.cdm_for = missing_widevine
    service._fallback_credential = Credential("username", "password")
    title = Movie(id_=80057281, service=NF, name="The Movie", data={"id": 80057281})

    with patch.object(service, "_authenticate_android") as authenticate_android:
        result = service._request_manifest(title)

    assert result is web_manifest
    authenticate_android.assert_not_called()
    assert service.cdm is playready
