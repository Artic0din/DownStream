from __future__ import annotations

import base64
import json
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY

import pytest
from requests import HTTPError

import BINGE as binge_module
import BINGE.lease as lease_module
from BINGE import BINGE
from BINGE.lease import PlaybackLease
from langcodes import Language
from unshackle.core.manifests import DASH
from unshackle.core.service import Service
from unshackle.core.session import MaxRetriesError, RnetSession, session as core_session
from unshackle.core.services import load_service
from unshackle.core.titles import Movie
from unshackle.core.tracks import Chapters, Tracks
from unshackle.core.utilities import resolve_sort_langs


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
RAIL_URL = "https://ruleset-rail-router.discovery.indazn.com/jp/v1/Rail"
EVENT_URL = "https://event.discovery.indazn.com/jp/v7/Event"
PLAYBACK_URL = "https://api.playback.indazn.com/v5/Playback"
REFRESH_URL = "https://ott-authz-bff-prod.ar.indazn.com/v5/RefreshAccessToken"
CONCURRENCY_URL = "https://concurrency-v2.playback.indazn.com/v3/concurrency/lock"
SEARCH_URL = "https://search-binge.discovery.indazn.com/v1/search"

CONFIG: dict[str, object] = {
    "client": {
        "app_version": "0.150.3",
        "player_id": "@dazn/peng-html5-core/web/web",
        "user_agent": "Dalvik/2.1.0 (Linux; U; Android 12; SHIELD Android TV Build/SR1A.211012.001)",
    },
    "endpoints": {
        "rail": RAIL_URL,
        "event": EVENT_URL,
        "playback": PLAYBACK_URL,
        "refresh": REFRESH_URL,
        "concurrency": CONCURRENCY_URL,
        "search": SEARCH_URL,
    },
}


class FakeResponse:
    def __init__(self, payload: object = None, *, status_code: int = 200, content: bytes = b"") -> None:
        self.payload = payload
        self.status_code = status_code
        self.content = content

    def json(self) -> object:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.responses: dict[tuple[str, str], deque[FakeResponse]] = {}
        self.headers: dict[str, str] = {}
        self.closed = False

    def add(self, method: str, url: str, *responses: FakeResponse) -> None:
        self.responses[(method, url)] = deque(responses)

    def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        method = method.upper()
        self.calls.append((method, url, kwargs))
        return self.responses[(method, url)].popleft()

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: object) -> FakeResponse:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: object) -> FakeResponse:
        return self.request("DELETE", url, **kwargs)

    def close(self) -> None:
        self.closed = True


def make_service(title: str, session: FakeSession) -> BINGE:
    service = BINGE.__new__(BINGE)
    service.title = title
    service.config = CONFIG
    service.session = session
    service.access_token = "session-token"
    service.dazn_id = "user-id"
    service.device_id = "device-id"
    service._playback_lease = None
    service._playback_finalizer = None
    return service


def fake_jwt(**claims: object) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{payload}.signature"


def episode(asset_id: str, number: int) -> dict[str, object]:
    return {
        "AssetId": asset_id,
        "Title": f"Episode {number}",
        "Type": "Episode",
        "Description": f"Episode {number} description",
        "Season": {"SeasonNumber": 7},
        "Episode": {"EpisodeNumber": number},
        "Event": {"ShowTitle": "See No Evil", "ReleaseYear": "2022"},
    }


def test_unshackle_discovers_binge_service() -> None:
    service_class = load_service(REPOSITORY_ROOT / "BINGE/__init__.py")

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "BINGE"
    assert BINGE.cli.name == "BINGE"
    assert BINGE.AUTH_METHODS == ()
    assert BINGE.GEOFENCE == ("AU",)


def test_binge_uses_core_tls_fingerprinted_session() -> None:
    transport = BINGE.get_session()

    assert isinstance(transport, RnetSession)
    assert transport.impersonate_name == "OkHttp4_12"


def test_public_config_contains_no_private_session_material() -> None:
    public_config = (REPOSITORY_ROOT / "BINGE/config.yaml").read_text()

    assert 'app_version: "0.150.3"' in public_config
    assert "session_file" not in public_config
    assert "device_id" not in public_config
    assert "token" not in public_config


def test_authenticate_refreshes_the_private_session_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add(
        "POST",
        REFRESH_URL,
        FakeResponse({"AuthToken": {"Token": refreshed_token}}),
    )
    service = make_service("show-id", session)
    service.dazn_id = ""
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    service.authenticate()

    assert service.access_token == refreshed_token
    assert service.dazn_id == "user-id"
    assert json.loads(session_file.read_text()) == {
        "token": refreshed_token,
        "device_id": "device-id",
        "profile": "adult",
    }
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert session.calls == [
        (
            "POST",
            REFRESH_URL,
            {
                "json": {"DeviceId": "device-id"},
                "headers": {
                    "Authorization": "Bearer old-token",
                    "X-BRAND": "binge",
                    "x-correlation-id": ANY,
                    "x-dazn-device": "device-id",
                },
                "timeout": 30,
            },
        )
    ]


def test_request_json_reports_access_denial_before_parsing_html() -> None:
    session = FakeSession()
    session.add("GET", PLAYBACK_URL, FakeResponse(ValueError("not JSON"), status_code=403))
    service = make_service("movie-id", session)

    with pytest.raises(ValueError, match="session expired or access was denied"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)


def test_request_json_normalizes_rnet_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession()
    service = make_service("movie-id", session)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise MaxRetriesError("transport failed")

    monkeypatch.setattr(session, "request", fail)

    with pytest.raises(ValueError, match="Binge request failed"):
        service._request_json("GET", PLAYBACK_URL, authorized=True)


def test_get_titles_maps_all_show_seasons_and_episodes() -> None:
    session = FakeSession()
    session.add(
        "GET",
        RAIL_URL,
        FakeResponse({"Tiles": [{"AssetId": "show-id", "Title": "See No Evil", "Type": "Show"}]}),
        FakeResponse(
            {
                "Tiles": [
                    {"AssetId": "season-7", "SeasonNumber": 7},
                    {"AssetId": "season-8", "SeasonNumber": 8},
                ]
            }
        ),
        FakeResponse({"Tiles": [episode("episode-1", 1)]}),
        FakeResponse({"Tiles": [episode("episode-2", 2)]}),
    )
    service = make_service("show-id", session)

    titles = service.get_titles()

    assert len(titles) == 2
    assert titles[0].id == "episode-1"
    assert titles[0].title == "See No Evil"
    assert titles[0].season == 7
    assert titles[0].number == 1
    assert titles[0].year == 2022
    assert titles[0].language is None
    assert titles[1].id == "episode-2"
    assert [call[2]["params"]["id"] for call in session.calls] == ["Hero", "Seasons", "Episodes", "Episodes"]


def test_get_titles_rejects_non_binge_urls_without_requesting() -> None:
    session = FakeSession()
    service = make_service("https://example.com/en-AU/show-detail/example/ArticleId:show-id/show-id", session)

    with pytest.raises(ValueError, match="Binge title URL"):
        service.get_titles()

    assert session.calls == []


def test_get_tracks_adds_the_cdn_signature_and_removes_the_manifest_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession()
    playback_response = FakeResponse(
        {
            "PlaybackDetails": [
                {
                    "ManifestUrl": "https://media.example.test/manifest.mpd?aws.manifestfilter=video_height:1-2&existing=yes",
                    "CdnToken": {"Name": "cdn-token", "Value": "signed-value"},
                    "LaUrl": "https://license.drm.indazn.com/widevine",
                }
            ],
            "PlaybackLock": {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
        }
    )
    session.add("GET", PLAYBACK_URL, playback_response)
    session.add("POST", PLAYBACK_URL, playback_response)
    service = make_service("movie-id", session)
    title = Movie("movie-id", BINGE, "Example", language=None, data={})
    tracks = [SimpleNamespace(is_original_lang=True)]
    fallback_languages: list[object] = []

    def to_tracks(*, language: object) -> list[SimpleNamespace]:
        fallback_languages.append(language)
        return tracks

    dash = SimpleNamespace(
        url="",
        manifest=DASH.from_text(language_manifest(("en", True)), "https://media.example.test/manifest.mpd").manifest,
        to_tracks=to_tracks,
    )
    manifest_urls: list[str] = []

    def from_url(url: str, **_kwargs: object) -> SimpleNamespace:
        manifest_urls.append(url)
        dash.url = url
        return dash

    leases: list[FakePlaybackLease] = []

    class FakePlaybackLease:
        def __init__(self, endpoint: str, token: str, lock: object, source: object) -> None:
            self.args = (endpoint, token, lock, source)
            self.closed = False
            leases.append(self)

        def request_close(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(binge_module.DASH, "from_url", from_url)
    monkeypatch.setattr(binge_module, "PlaybackLease", FakePlaybackLease)

    returned = service.get_tracks(title)

    assert returned is tracks
    method, url, request = session.calls[0]
    assert method == "POST"
    assert url == PLAYBACK_URL
    assert request["json"] == {}
    assert request["params"]["PlayerId"] == "@dazn/peng-html5-core/web/web"
    assert request["params"]["Platform"] == "androidtv"
    assert request["params"]["Model"] == "SHIELD Android TV"
    assert request["params"]["Manufacturer"] == "NVIDIA"
    assert request["headers"]["X-DAZNID"] == "user-id"
    assert session.headers["User-Agent"] == CONFIG["client"]["user_agent"]
    assert "X-DAZNID" not in session.headers
    assert manifest_urls == [
        "https://media.example.test/manifest.mpd?aws.manifestfilter=video_height%3A1-2&existing=yes&cdn-token=signed-value"
    ]
    assert dash.url == "https://media.example.test/manifest.mpd?existing=yes&cdn-token=signed-value"
    assert fallback_languages == [Language.get("en")]
    assert title.data["playback"]["LaUrl"] == "https://license.drm.indazn.com/widevine"
    assert leases[0].args == (
        CONCURRENCY_URL,
        "session-token",
        {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
        session,
    )
    service.close()
    assert leases[0].closed is True


def language_manifest(*audio: tuple[str, bool]) -> str:
    adaptation_sets = "".join(
        f"""
        <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="{language}">
          {'<Role schemeIdUri="urn:mpeg:dash:role:2011" value="main" />' if is_main else ""}
          <SegmentTemplate timescale="1000" duration="4000" initialization="{language}-init.mp4" media="{language}-$Number$.m4s" />
          <Representation id="audio-{language}" codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="48000" />
        </AdaptationSet>
        """
        for language, is_main in audio
    )
    return f"""
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT60S">
          <Period id="content" duration="PT60S">
            <AdaptationSet contentType="video" mimeType="video/mp4" segmentAlignment="true">
              <SegmentTemplate timescale="1000" duration="4000" initialization="v-init.mp4" media="v-$Number$.m4s" />
              <Representation id="video" codecs="avc1.64001f" bandwidth="1000000" width="1280" height="720" />
            </AdaptationSet>
            {adaptation_sets}
          </Period>
        </MPD>
        """


def service_with_manifest(monkeypatch: pytest.MonkeyPatch, manifest: str) -> BINGE:
    session = FakeSession()
    session.add(
        "POST",
        PLAYBACK_URL,
        FakeResponse(
            {
                "PlaybackDetails": [
                    {
                        "ManifestUrl": "https://media.example.test/manifest.mpd",
                        "LaUrl": "https://license.drm.indazn.com/widevine",
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(binge_module.DASH, "from_url", lambda url, **_kwargs: DASH.from_text(manifest, url))
    return make_service("movie-id", session)


@pytest.mark.parametrize(
    ("audio", "original"),
    [
        ((("fr", True), ("en", False)), "fr"),
        ((("en", True),), "en"),
        ((("ko", False),), "ko"),
    ],
)
def test_default_orig_selection_follows_the_manifest_language(
    monkeypatch: pytest.MonkeyPatch,
    audio: tuple[tuple[str, bool], ...],
    original: str,
) -> None:
    title = Movie("movie-id", BINGE, "Example", language=None, data={})

    tracks = service_with_manifest(monkeypatch, language_manifest(*audio)).get_tracks(title)

    assert title.language == Language.get(original)
    resolved = resolve_sort_langs(["orig"], title.language)
    assert Tracks.by_language(tracks.videos, resolved)
    selected_audio = Tracks.by_language(tracks.audio, resolved)
    assert [str(track.language) for track in selected_audio] == [original]
    assert [str(track.language) for track in tracks.audio if track.is_original_lang] == [original]


@pytest.mark.parametrize(
    "audio",
    [
        (("en", False), ("es", False)),
        (("en", True), ("es", True)),
    ],
)
def test_ambiguous_manifest_keeps_explicit_language_selection_working(
    monkeypatch: pytest.MonkeyPatch,
    audio: tuple[tuple[str, bool], ...],
) -> None:
    title = Movie("movie-id", BINGE, "Example", language=None, data={})

    tracks = service_with_manifest(monkeypatch, language_manifest(*audio)).get_tracks(title)

    assert title.language is None
    assert not any(track.is_original_lang for track in (*tracks.videos, *tracks.audio))
    assert Tracks.by_language(tracks.videos, ["en"])
    assert [str(track.language) for track in Tracks.by_language(tracks.audio, ["en"])] == ["en"]


def test_widevine_license_is_limited_to_indazn_https() -> None:
    session = FakeSession()
    license_url = "https://license.drm.indazn.com/widevine"
    session.add("POST", license_url, FakeResponse(content=b"license"))
    service = make_service("movie-id", session)
    title = Movie("movie-id", BINGE, "Example", data={"playback": {"LaUrl": license_url}})

    result = service.get_widevine_license(challenge=b"challenge", title=title, track=SimpleNamespace())

    assert result == b"license"
    assert session.calls == [
        (
            "POST",
            license_url,
            {
                "data": b"challenge",
                "headers": {
                    "X-BRAND": "binge",
                    "X-DAZNID": "user-id",
                },
                "timeout": 30,
            },
        )
    ]

    title.data["playback"]["LaUrl"] = "https://license.drm.indazn.com.example.test/widevine"
    with pytest.raises(ValueError, match="licence endpoint"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=SimpleNamespace())


def test_widevine_license_normalizes_rnet_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession()
    service = make_service("movie-id", session)
    title = Movie(
        "movie-id",
        BINGE,
        "Example",
        data={"playback": {"LaUrl": "https://license.drm.indazn.com/widevine"}},
    )

    def fail(*_args: object, **_kwargs: object) -> None:
        raise MaxRetriesError("transport failed")

    monkeypatch.setattr(session, "post", fail)

    with pytest.raises(ValueError, match="licence request failed"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=SimpleNamespace())


def test_playback_lease_refreshes_then_releases_the_lock() -> None:
    transport = FakeSession()
    refresh_url = f"{CONCURRENCY_URL}/refresh/lock-id"
    release_url = f"{CONCURRENCY_URL}/lock-id"
    transport.add("PUT", refresh_url, FakeResponse())
    transport.add("DELETE", release_url, FakeResponse(status_code=204))
    waits = deque([False, True])
    lease = PlaybackLease.__new__(PlaybackLease)
    lease.endpoint = CONCURRENCY_URL
    lease.identifier = "lock-id"
    lease.interval = 30
    lease.stopped = SimpleNamespace(wait=lambda _interval: waits.popleft())
    lease.session = transport

    lease._run()

    assert [(method, url) for method, url, _kwargs in transport.calls] == [
        ("PUT", refresh_url),
        ("DELETE", release_url),
    ]


def test_playback_lease_accepts_fingerprinted_source_without_trust_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = core_session("Chrome131")
    source.proxies.update({"https": "https://proxy.example.test:443"})
    monkeypatch.setattr(lease_module.atexit, "register", lambda _callback: None)
    monkeypatch.setattr(lease_module.threading.Thread, "start", lambda _thread: None)

    lease = PlaybackLease(
        CONCURRENCY_URL,
        "session-token",
        {"LockId": "lock-id", "UpdateLockIntervalSeconds": 30},
        source,
    )

    assert lease.session.proxies == {"https": "https://proxy.example.test:443"}
    assert lease.session.trust_env is False
    lease.session.close()


def test_get_chapters_returns_an_empty_collection() -> None:
    service = make_service("movie-id", FakeSession())

    assert isinstance(service.get_chapters(SimpleNamespace()), Chapters)


# ---------------------------------------------------------------------------
# search() — the binge-specific discovery index (no login needed)
# ---------------------------------------------------------------------------


def search_item(asset_id: str, item_type: str, title: object, synopsis: object = None) -> dict[str, object]:
    return {
        "Id": asset_id,
        "AssetId": asset_id,
        "Type": item_type,
        "Title": title,
        "Synopsis": synopsis,
        "NavParams": f"PageType:ShowDetail;ContentType:Show;ContentId:{asset_id}",
    }


def search_payload(*items: dict[str, object]) -> dict[str, object]:
    return {
        "categories": {"all": [item["Id"] for item in items], "shows": [], "movies": [], "live": [], "collections": []},
        "metadata": {item["Id"]: item for item in items},
    }


def test_search_is_anonymous_and_yields_shows_and_movies() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(
            search_payload(
                search_item("show-id-1", "Show", "Colin From Accounts", "A comedy."),
                search_item("movie-id-1", "Movie", "Twelve Monkeys"),
                search_item("catchup-id", "CatchUp", "Fiji Day 9"),
            )
        ),
    )
    service = make_service("colin", session)

    results = list(service.search())

    assert BINGE.ANONYMOUS_SEARCH is True
    assert [(r.id, r.title, r.label, r.url, r.description) for r in results] == [
        (
            "show-id-1",
            "Colin From Accounts",
            "TV Show",
            "https://binge.com.au/title/ArticleId:show-id-1",
            "A comedy.",
        ),
        ("movie-id-1", "Twelve Monkeys", "Movie", "https://binge.com.au/title/ArticleId:movie-id-1", None),
    ]
    method, url, kwargs = session.calls[0]
    assert url == SEARCH_URL
    assert kwargs["params"] == {"searchTerm": "colin", "langCode": "en", "country": "au", "brand": "binge"}
    headers = kwargs["headers"]
    assert headers == {"X-BRAND": "binge"}


def test_search_skips_junk_and_duplicate_items() -> None:
    session = FakeSession()
    payload = search_payload(
        search_item("show-id-1", "Show", "The Twelve"),
        search_item("show-id-1", "Show", "The Twelve"),
        search_item("bad-id-1", "Show", ""),
        search_item("bad id 2", "Show", "Broken ID"),
        search_item("mismatch-id", "Show", "Mismatched"),
    )
    payload["metadata"]["mismatch-id"]["Id"] = "other-id"
    payload["metadata"]["orphan"] = search_item("orphan", "Movie", "Not In All")
    session.add("GET", SEARCH_URL, FakeResponse(payload))
    service = make_service("the twelve", session)

    results = list(service.search())

    assert [(r.id, r.title) for r in results] == [("show-id-1", "The Twelve")]


def test_search_empty_when_no_results() -> None:
    session = FakeSession()
    session.add("GET", SEARCH_URL, FakeResponse(search_payload()))
    service = make_service("zzqxv", session)

    assert list(service.search()) == []


def test_search_result_urls_feed_back_into_title_parsing() -> None:
    session = FakeSession()
    session.add(
        "GET",
        SEARCH_URL,
        FakeResponse(search_payload(search_item("w2bszq8dmctavdn40tx3ejz825", "Show", "The Twelve"))),
    )
    service = make_service("the twelve", session)

    (result,) = list(service.search())

    assert result.url is not None
    assert BINGE._parse_title_value(result.url) == ("w2bszq8dmctavdn40tx3ejz825", False)
    assert BINGE._parse_title_value(result.id) == ("w2bszq8dmctavdn40tx3ejz825", False)


def test_get_titles_still_fails_closed_on_free_text() -> None:
    service = make_service("game of thrones", FakeSession())

    with pytest.raises(ValueError, match="Binge title URL or asset ID"):
        service.get_titles()


def test_a_failed_session_store_does_not_kill_the_refreshed_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #169: the refreshed token is already in memory when the store runs; a
    # disk error must not kill the run with only the old token on disk.
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.dazn_id = ""
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(binge_module.tempfile, "mkstemp", failing_mkstemp)

    service.authenticate()

    assert service.access_token == refreshed_token
    assert service.dazn_id == "user-id"
    # The on-disk state keeps the old token; the next login stores again.
    assert json.loads(session_file.read_text())["token"] == "old-token"


def test_a_failed_fchmod_does_not_leak_the_temporary_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The mkstemp descriptor must be closed when fchmod fails before
    # fdopen takes ownership; the run itself continues on the outer warning.
    refreshed_token = fake_jwt(user="user-id")
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({"token": "old-token", "device_id": "device-id", "profile": "adult"}))
    session_file.chmod(0o600)
    session = FakeSession()
    session.add("POST", REFRESH_URL, FakeResponse({"AuthToken": {"Token": refreshed_token}}))
    service = make_service("show-id", session)
    service.dazn_id = ""
    service.config = {**CONFIG, "session_file": str(session_file)}
    monkeypatch.setattr(Service, "authenticate", lambda *_args, **_kwargs: None)

    captured_fds: list[int] = []
    real_mkstemp = binge_module.tempfile.mkstemp

    def capturing_mkstemp(*args: object, **kwargs: object) -> tuple[int, object]:
        fd, path = real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]
        captured_fds.append(fd)
        return fd, path

    def failing_fchmod(*_args: object, **_kwargs: object) -> None:
        raise OSError("fchmod denied")

    monkeypatch.setattr(binge_module.tempfile, "mkstemp", capturing_mkstemp)
    monkeypatch.setattr(binge_module.os, "fchmod", failing_fchmod)

    service.authenticate()

    assert service.access_token == refreshed_token
    assert captured_fds, "mkstemp must have run"
    import os as os_module
    for fd in captured_fds:
        with pytest.raises(OSError):
            os_module.fstat(fd)
