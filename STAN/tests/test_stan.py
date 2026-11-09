from __future__ import annotations

import base64
import json
import logging
import time
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any
from uuid import UUID

import requests
import pytest
from lxml.etree import Element, SubElement
from pywidevine.pssh import PSSH
from unshackle.core.service import TrackRequest
from unshackle.core.services import load_service
from unshackle.core.titles import Movie, Movies, Series
from unshackle.core.tracks import Tracks, Video

import STAN as stan_module
from STAN import STAN
from STAN.session import REQUEST_TIMEOUT_SECONDS, QueryTokenFilter, StreamLease


class StubResponse:
    def __init__(
        self,
        payload: object,
        *,
        status_code: int = 200,
        content: bytes | None = None,
        content_type: str = "application/json",
    ) -> None:
        self.payload = payload
        self.status_code = status_code
        self.content = content if content is not None else json.dumps(payload).encode()
        self.headers = {"Content-Type": content_type}

    def json(self) -> object:
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


class StubSession:
    def __init__(self, responses: list[StubResponse]) -> None:
        self.responses = iter(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.trust_env = True

    def request(self, method: str, url: str, **kwargs: Any) -> StubResponse:
        self.calls.append((method, url, kwargs))
        return next(self.responses)

    def post(self, url: str, **kwargs: Any) -> StubResponse:
        return self.request("POST", url, **kwargs)


def encoded_session(expiry: int) -> str:
    def encode(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode({'exp': expiry})}.signature"


def cookie_jar(session_value: str) -> CookieJar:
    jar = CookieJar()
    jar.set_cookie(
        Cookie(
            version=0,
            name="streamco_token",
            value=session_value,
            port=None,
            port_specified=False,
            domain=".stan.com.au",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=None,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
        )
    )
    return jar


def service(title: str, responses: list[StubResponse]) -> STAN:
    instance = object.__new__(STAN)
    instance.title = title
    instance.config = {"endpoints": {"config": "https://api.stan.com.au/config/web/app.json"}}
    instance.session = StubSession(responses)
    instance.track_request = TrackRequest()
    instance._session_value = "synthetic-session"
    instance._cookie_token = "synthetic-cookie"
    instance._playback_token = "synthetic-session"
    instance._playback_token_expiry = time.time() + 3600
    instance._endpoints = {
        "cat": {"v12": "https://api.stan.com.au/programs/v1/legacy"},
        "search": {"v12": "https://api.stan.com.au/search/v12"},
        "concurrency": {"v1": "https://api.stan.com.au/concurrency/v1"},
    }
    instance._stream_leases = []
    instance._stream_cleanups = []
    return instance


def test_service_discovery_loads_tag_named_class() -> None:
    discovered = load_service(Path("STAN/__init__.py"))

    assert discovered.__name__ == "STAN"
    assert discovered.cli.name == "STAN"
    assert discovered.AUTH_METHODS == ("cookies",)
    assert discovered.GEOFENCE == ("AU",)


def login_endpoints() -> dict[str, object]:
    return {
        "cat": {"v12": "https://api.stan.com.au/programs/v1/legacy"},
        "login": {"v1": "https://api.stan.com.au/login/v1"},
    }


def test_authentication_accepts_current_cookie_and_loads_live_endpoints() -> None:
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
        ],
    )

    cookie_value = encoded_session(int(time.time()) + 60)
    instance.authenticate(cookie_jar(cookie_value), None)

    # The exchange is deferred until playback: catalogue operations only need
    # the cookie token, and a login-service outage must not block them.
    assert instance._session_value == cookie_value
    assert len(instance.session.calls) == 1  # config fetch only, no exchange
    assert instance._endpoints["cat"]["v12"].endswith("/programs/v1/legacy")
    assert instance.session.headers["Origin"] == "https://app.stan.com.au"


def test_authentication_rejects_expired_cookie() -> None:
    instance = service("51543", [])

    with pytest.raises(ValueError, match="expired"):
        instance.authenticate(cookie_jar(encoded_session(int(time.time()) - 1)), None)


def test_playback_session_is_exchanged_lazily_and_cached_until_expiry() -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    playback_value = encoded_session(int(time.time()) + 3600)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": playback_value, "userId": "user-id"}),
        ],
    )
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    instance.authenticate(cookie_jar(cookie_value), None)

    token = instance._playback_session()

    method, url, kwargs = instance.session.calls[1]
    assert method == "POST"
    assert url == "https://api.stan.com.au/login/v1/sessions/web/app"
    assert kwargs["data"] == {"jwToken": cookie_value}
    assert token == playback_value
    # Cached while valid: a second request performs no further exchange.
    assert instance._playback_session() == playback_value
    assert len(instance.session.calls) == 2


def test_playback_session_is_re_exchanged_when_the_cached_token_expires() -> None:
    cookie_value = encoded_session(int(time.time()) + 3600)
    first_value = encoded_session(int(time.time()) + 10)
    second_value = encoded_session(int(time.time()) + 3600)
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse({"jwToken": first_value}),
            StubResponse({"jwToken": second_value}),
        ],
    )
    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    instance.authenticate(cookie_jar(cookie_value), None)

    assert instance._playback_session() == first_value
    # The first token is inside the refresh margin almost immediately.
    instance._playback_token_expiry = time.time() - 1
    assert instance._playback_session() == second_value
    assert len(instance.session.calls) == 3
    assert instance.session.calls[2][2]["data"] == {"jwToken": cookie_value}


def test_playback_session_denial_surfaces_at_playback_not_at_login() -> None:
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse({"errors": [{"code": "Streamco.Login.UNAUTHORIZED"}]}, status_code=403),
        ],
    )

    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 60)), None)
    with pytest.raises(ValueError, match="cookies"):
        instance._playback_session()


def test_playback_session_requires_the_exchanged_token_field() -> None:
    instance = service(
        "51543",
        [
            StubResponse(login_endpoints()),
            StubResponse({"userId": "user-id"}),
        ],
    )

    instance._playback_token = ""
    instance._playback_token_expiry = 0.0
    instance.authenticate(cookie_jar(encoded_session(int(time.time()) + 60)), None)
    with pytest.raises(ValueError, match="session"):
        instance._playback_session()


def test_episode_input_resolves_parent_series_catalogue() -> None:
    episode = {
        "id": "2373668",
        "title": "Daybreak",
        "programType": "episode",
        "seriesId": "51543",
        "seriesTitle": "Yellowstone",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 1,
    }
    series = {
        "id": "51543",
        "title": "Yellowstone",
        "programType": "series",
        "seasons": [{"seasonNumber": 1, "url": "https://api.stan.com.au/programs/v1/legacy/seasons/1"}],
    }
    instance = service(
        "2373668",
        [
            StubResponse(episode),
            StubResponse(series),
            StubResponse(
                {
                    "entries": [
                        {**episode, "audioTracks": []},
                        {
                            **episode,
                            "id": "2373669",
                            "title": "Kill the Messenger",
                            "tvSeasonEpisodeNumber": 2,
                            "audioTracks": [],
                        },
                    ]
                }
            ),
        ],
    )

    titles = instance.get_titles()

    assert isinstance(titles, Series)
    assert [title.id for title in titles] == [2373668, 2373669]
    assert instance.session.calls[1][1].endswith("/programs/51543.json")
    assert instance.session.calls[1][2]["timeout"] == REQUEST_TIMEOUT_SECONDS


def test_episode_input_rejects_missing_parent_series_id() -> None:
    instance = service(
        "2373668",
        [StubResponse({"id": "2373668", "title": "Daybreak", "programType": "episode"})],
    )

    with pytest.raises(ValueError, match="episode series ID"):
        instance.get_titles()


def test_movie_input_remains_a_direct_catalogue() -> None:
    instance = service(
        "7777",
        [
            StubResponse(
                {
                    "id": "7777",
                    "title": "Example",
                    "programType": "movie",
                    "releaseYear": 2025,
                    "audioTracks": [],
                }
            )
        ],
    )

    titles = instance.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].id == 7777


def test_series_catalogue_skips_bonus_season_and_maps_episodes() -> None:
    root = {
        "id": "51543",
        "title": "Yellowstone",
        "programType": "series",
        "seasons": [
            {"seasonNumber": 1, "url": "https://api.stan.com.au/programs/v1/legacy/seasons/1"},
            {"seasonNumber": 99, "bonusFeature": True, "url": "https://api.stan.com.au/programs/v1/legacy/bonus"},
        ],
    }
    episode = {
        "id": "2373668",
        "title": "Daybreak",
        "programType": "episode",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 1,
        "releaseYear": 0,
        "description": "Episode description",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    second_episode = {**episode, "id": "2373669", "title": "Kill the Messenger", "tvSeasonEpisodeNumber": 2}
    instance = service(
        "https://app.stan.com.au/programs/51543",
        [
            StubResponse(root),
            StubResponse(
                {
                    "entries": [episode],
                    "next": "https://api.stan.com.au/programs/v1/legacy/seasons/1?page=2",
                }
            ),
            StubResponse({"entries": [second_episode]}),
        ],
    )

    titles = instance.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 2
    assert titles[0].id == 2373668
    assert titles[0].title == "Yellowstone"
    assert titles[0].season == 1
    assert titles[0].number == 1
    assert titles[0].year is None
    assert titles[1].number == 2
    assert len(instance.session.calls) == 3


def test_catalogue_rejects_provider_supplied_off_host_pagination() -> None:
    root = {
        "id": "51543",
        "title": "Yellowstone",
        "programType": "series",
        "seasons": [{"seasonNumber": 1, "url": "https://example.test/private"}],
    }
    instance = service("51543", [StubResponse(root)])

    with pytest.raises(ValueError, match="provider URL"):
        instance.get_titles()

    assert len(instance.session.calls) == 1


def test_tracks_honour_avc_and_attach_playback(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    playback = {
        "concurrency": {"lockID": "lock", "lockSequenceToken": 1, "updateInterval": 30},
        "media": {
            "videoUrl": "https://stream.stan.video/example/manifest.mpd",
            "format": "dash",
            "drm": {"licenseServerUrl": "https://license.example.test", "customData": "synthetic"},
        },
    }
    instance = service("7777", [StubResponse(program), StubResponse(playback)])
    instance.track_request.codecs = [Video.Codec.AVC]
    title = Movie("7777", STAN, "Example", data={})
    lease_args: list[tuple[object, ...]] = []

    class DummyLease:
        def __init__(self, *args: object) -> None:
            lease_args.append(args)

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda *args, **kwargs: DummyManifest())

    instance.get_tracks(title)

    stream_call = instance.session.calls[1]
    assert stream_call[0] == "POST"
    assert stream_call[2]["params"]["videoCodec"] == "h264"
    assert stream_call[2]["params"]["jwToken"] == "synthetic-session"
    assert title.data["playback"]["format"] == "dash"
    assert lease_args


def test_tracks_fetch_each_requested_codec_and_keep_variant_drm(monkeypatch: Any) -> None:
    program = {
        "id": "7777",
        "title": "Example",
        "programType": "movie",
        "audioTracks": [{"type": "main", "language": {"iso": "en"}}],
    }
    avc_media = {
        "videoUrl": "https://stream.stan.video/example/avc.mpd",
        "format": "dash",
        "drm": {"licenseServerUrl": "https://license.example.test/avc", "customData": "avc"},
    }
    hevc_media = {
        "videoUrl": "https://stream.stan.video/example/hevc.mpd",
        "format": "dash",
        "drm": {"licenseServerUrl": "https://license.example.test/hevc", "customData": "hevc"},
    }
    instance = service(
        "7777",
        [
            StubResponse(program),
            StubResponse(
                {
                    "concurrency": {"lockID": "avc", "lockSequenceToken": 1, "updateInterval": 30},
                    "media": avc_media,
                }
            ),
            StubResponse(
                {
                    "concurrency": {"lockID": "hevc", "lockSequenceToken": 1, "updateInterval": 30},
                    "media": hevc_media,
                }
            ),
        ],
    )
    instance.track_request.codecs = [Video.Codec.AVC, Video.Codec.HEVC]
    title = Movie("7777", STAN, "Example", data={})
    leases: list[object] = []

    class DummyLease:
        def __init__(self, *args: object) -> None:
            leases.append(args)

        def close(self) -> None:
            return None

        def request_close(self) -> None:
            return None

    class DummyManifest:
        manifest = Element("MPD")

        def __init__(self, url: str) -> None:
            self.url = url

        def to_tracks(self, language: object) -> Tracks:
            codec = Video.Codec.AVC if "avc" in self.url else Video.Codec.HEVC
            return Tracks(Video(url=self.url, language="en", codec=codec))

    monkeypatch.setattr(stan_module, "StreamLease", DummyLease)
    monkeypatch.setattr(stan_module.DASH, "from_url", lambda url, **kwargs: DummyManifest(url))

    tracks = instance.get_tracks(title)

    stream_calls = [call for call in instance.session.calls if call[1].endswith("/streams")]
    assert [call[2]["params"]["videoCodec"] for call in stream_calls] == ["h264", "h265"]
    assert {track.codec for track in tracks.videos} == {Video.Codec.AVC, Video.Codec.HEVC}
    assert [track.data["stan_playback"]["drm"]["customData"] for track in tracks.videos] == ["avc", "hevc"]
    assert len(leases) == 2


def test_json_license_is_decoded_and_uses_provider_header() -> None:
    signed_message = b"synthetic-signed-message"
    response = StubResponse({"license": base64.b64encode(signed_message).decode()})
    instance = service("7777", [response])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={
            "playback": {
                "drm": {
                    "licenseServerUrl": "https://license.example.test/widevine",
                    "customData": "synthetic-custom-data",
                }
            }
        },
    )

    track = Video(url="https://stream.example.test/video", language="en")
    result = instance.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert result == signed_message
    assert instance.session.calls[0][2]["headers"] == {"dt-custom-data": "synthetic-custom-data"}


def test_license_uses_the_selected_track_variant() -> None:
    response = StubResponse({"license": base64.b64encode(b"signed-message").decode()})
    instance = service("7777", [response])
    title = Movie(
        "7777",
        STAN,
        "Example",
        data={
            "playback": {
                "drm": {"licenseServerUrl": "https://license.example.test/hevc", "customData": "hevc"}
            }
        },
    )
    track = Video(
        url="https://stream.example.test/avc",
        language="en",
        data={
            "stan_playback": {
                "drm": {"licenseServerUrl": "https://license.example.test/avc", "customData": "avc"}
            }
        },
    )

    instance.get_widevine_license(challenge=b"challenge", title=title, track=track)

    assert instance.session.calls[0][1] == "https://license.example.test/avc"
    assert instance.session.calls[0][2]["headers"] == {"dt-custom-data": "avc"}


def test_nested_widevine_metadata_is_unwrapped() -> None:
    key_id = UUID("12345678-1234-5678-1234-567812345678")
    inner = PSSH.new(PSSH.SystemId.Widevine, key_ids=[key_id])
    outer = PSSH.new(PSSH.SystemId.Widevine, init_data=inner.dump())
    manifest = Element("MPD")
    protection = SubElement(manifest, "ContentProtection")
    pssh = SubElement(protection, "{urn:mpeg:cenc:2013}pssh")
    pssh.text = outer.dumps()

    STAN._unwrap_nested_widevine_pssh(manifest)

    assert PSSH(pssh.text).key_ids == [key_id]


def test_stream_lease_updates_sequence_then_releases() -> None:
    class LeaseTransport:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.closed = False

        def put(self, url: str, **kwargs: Any) -> StubResponse:
            self.calls.append(("PUT", url, kwargs))
            return StubResponse({"updateResponse": {"lockSequenceToken": 2}})

        def delete(self, url: str, **kwargs: Any) -> StubResponse:
            self.calls.append(("DELETE", url, kwargs))
            return StubResponse({})

        def close(self) -> None:
            self.closed = True

    transport = LeaseTransport()
    lease = object.__new__(StreamLease)
    lease._base_url = "https://api.stan.com.au/concurrency/v1"
    lease._params = {"_sequenceToken": "1"}
    lease._transport = transport

    assert lease._heartbeat_once() == 200
    lease._release()

    assert lease._params["_sequenceToken"] == "2"
    assert [call[0] for call in transport.calls] == ["PUT", "DELETE"]
    assert transport.closed is True


def test_stream_lease_close_allows_heartbeat_and_release_timeouts() -> None:
    class StopEvent:
        stopped = False

        def set(self) -> None:
            self.stopped = True

    class PendingThread:
        joined_for = 0.0

        def join(self, timeout: float) -> None:
            self.joined_for = timeout

        def is_alive(self) -> bool:
            return self.joined_for < 20

    lease = object.__new__(StreamLease)
    lease._stopped = StopEvent()
    lease._thread = PendingThread()

    lease.close()

    assert lease._stopped.stopped is True
    assert lease._thread.joined_for >= 20


def test_transport_logging_redacts_session_query_value() -> None:
    record = logging.LogRecord(
        name="urllib3.connectionpool",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg="POST /streams?jwToken=private-value&programId=1234",
        args=(),
        exc_info=None,
    )

    QueryTokenFilter().filter(record)

    assert record.getMessage() == "POST /streams?jwToken=[REDACTED]&programId=1234"
