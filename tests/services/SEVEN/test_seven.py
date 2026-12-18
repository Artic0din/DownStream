import base64
import json
import logging
import os
import stat
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import click
import pytest
import requests
from requests import HTTPError
from requests.cookies import RequestsCookieJar
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.services import load_service
from downstream.downloader.core.titles import Movies, Series
from downstream.downloader.core.tracks import Tracks

from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError
from downstream.services.SEVEN import SEVEN
from downstream.services.SEVEN.pairing import DevicePairing, PairingDeniedError, refresh_paired_device


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self.payload

    @property
    def content(self) -> bytes:
        assert isinstance(self.payload, bytes)
        return self.payload


class FakeSession:
    def __init__(self, *payloads: object) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.cookies = RequestsCookieJar()
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        response = self.payloads.pop(0)
        return response if isinstance(response, FakeResponse) else FakeResponse(response)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        response = self.payloads.pop(0)
        return response if isinstance(response, FakeResponse) else FakeResponse(response)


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


def playback_payload(reference_id: str = "MTYS05-006", *, include_dash: bool = True) -> dict[str, object]:
    sources: list[dict[str, object]] = [
        {
            "type": "application/x-mpegURL",
            "src": "https://media.example/master.m3u8?ticket=opaque&rule=ads",
        }
    ]
    if include_dash:
        sources.append(
            {
                "type": "application/dash+xml",
                "src": "https://media.example/manifest.mpd?ticket=opaque",
                "key_systems": {
                    "com.widevine.alpha": {
                        "license_url": "https://media.example/license?ticket=opaque",
                    }
                },
            }
        )
    return {
        "media": {
            "reference_id": reference_id,
            "sources": sources,
        }
    }


def jwt(expires_at: int = 2_000_000_000) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expires_at}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def search_payload() -> list[dict[str, object]]:
    return [
        {
            "id": "637492",
            "type": "SeriesCard",
            "contentLink": {"url": "/ncis"},
            "image": {
                "altTag": "NCIS",
                "url": "https://images.example/ncis.jpg",
            },
        }
    ]


def episode_container(
    identifier: str,
    number: int,
    name: str,
    *,
    active: bool = True,
) -> dict[str, object]:
    return {
        "componentData": {"componentType": "EpisodeContainer"},
        "active": active,
        "catalogueNumber": identifier,
        "contentType": "episode",
        "playerData": {
            "episodePlayerId": identifier,
            "videoType": "vod",
        },
        "cardData": {
            "title": f"{number}. {name}",
            "synopsis": f"Synopsis for {name}.",
        },
    }


def series_payload() -> dict[str, object]:
    return {
        "title": "NCIS",
        "items": [
            {
                "componentData": {"componentType": "shelfContainer"},
                "items": [
                    {
                        "componentData": {"componentType": "seasonSelector"},
                        "items": [
                            {
                                "componentData": {"componentType": "SeasonContainer"},
                                "seasonTitle": "1",
                                "items": [
                                    episode_container("NCIS01-001", 1, "Yankee White"),
                                    episode_container("NCIS01-002", 2, "Hung Out to Dry"),
                                    episode_container("NCIS01-003", 3, "Seadog", active=False),
                                ],
                            },
                            {
                                "componentData": {"componentType": "SeasonContainer"},
                                "seasonTitle": "2",
                                "items": [episode_container("NCIS02-001", 1, "See No Evil")],
                            },
                        ],
                    }
                ],
            }
        ],
    }


def make_service(
    *payloads: object,
    title: str = "https://7plus.com.au/mighty-ships?episode-id=MTYS05-006",
    title_path: str = "mighty-ships",
    episode_id: str | None = "MTYS05-006",
) -> SEVEN:
    service = object.__new__(SEVEN)
    service.title = title
    service.title_path = title_path
    service.episode_id = episode_id
    service._widevine_license_url = None
    service._playready_license_url = None
    service.drm_system = "widevine"
    service._auth_api_key = "public-api-key"
    service._auth_token = jwt()
    service._auth_token_expires_at = 2_000_000_000
    service._paired_state = None
    service._cookie_fallback = None
    service.session = FakeSession(*payloads)
    service.config = {
        "endpoints": {
            "auth": "https://login.example/accounts.getJWT",
            "content": "https://content.example/{path}",
            "device_authorize": "https://auth.example/account/device/authorize",
            "playback": "https://playback.example",
            "search": "https://search.example/3.0/api/Search",
            "token": "https://auth.example/connect/token?api-version=1.1",
        },
        "market_id": "4",
        "search": {
            "api_version": "4.7",
            "platform_id": "Web",
            "results_limit": 30,
        },
        "playback": {
            "app_id": "7plus",
            "account_id": 5303576322001,
            "device_type": "web",
            "platform_type": "web",
            "delivery_id": "csai",
        },
    }
    return service


def test_auth_methods_advertise_cookies_and_tv_pairing() -> None:
    assert SEVEN.AUTH_METHODS == ("pairing", "cookies")


def test_authenticate_refreshes_and_rotates_a_saved_tv_pairing(tmp_path: Path) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service({"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"})
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})

    service.authenticate(cookies=RequestsCookieJar())

    assert service.session.calls == [
        (
            "https://auth.example/connect/token?api-version=1.1",
            {
                "headers": {"x-swm-apikey": "tv-client-key"},
                "data": {
                    "platformId": "androidtv",
                    "regSource": "7plus",
                    "refreshToken": "saved-refresh",
                    "deviceId": "saved-device",
                },
                "timeout": 30,
            },
        )
    ]
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "device_id": "saved-device",
        "refresh_token": "rotated-refresh",
    }
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert service._auth_token == "paired-access"


def test_paired_refresh_reloads_the_latest_saved_token(tmp_path: Path) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "initial-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "first-access", "expires_in": 3600, "refresh_token": "first-refresh"},
        {"access_token": "second-access", "expires_in": 3600, "refresh_token": "second-refresh"},
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    service.authenticate(cookies=RequestsCookieJar())
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "latest-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service._auth_token_expires_at = 0

    assert service._playback_headers() == {"Authorization": "Bearer second-access"}

    assert service.session.calls[-1][1]["data"] == {
        "platformId": "androidtv",
        "regSource": "7plus",
        "refreshToken": "latest-refresh",
        "deviceId": "saved-device",
    }


def pairing_start_payload(verification_uri: str = "https://7plus.com.au/connect") -> dict[str, object]:
    return {
        "device_code": "device-code",
        "user_code": "ABC123",
        "expires_in": 600,
        "interval": 10,
        "verification_uri": verification_uri,
    }


def test_pairing_start_accepts_a_7plus_sign_in_address() -> None:
    session = FakeSession(pairing_start_payload("https://www.7plus.com.au/connect"))

    pairing = DevicePairing.start(session, "https://auth.example/authorize", "tv-client-key", "device-id")

    assert pairing.verification_uri == "https://www.7plus.com.au/connect"


@pytest.mark.parametrize(
    "verification_uri",
    [
        "http://7plus.com.au/connect",
        "https://example.com/connect",
        "https://7plus.com.au.example.com/connect",
        "https://not7plus.com.au/connect",
        "https://7plus.com.au@example.com/connect",
        "https://user@7plus.com.au/connect",
        "https://attacker.example\\login.7plus.com.au/connect",
        "https://attacker.example\tlogin.7plus.com.au/connect",
        "https://login.7plus.com.au /connect",
        "7plus.com.au/connect",
    ],
)
def test_pairing_start_rejects_a_sign_in_address_that_is_not_https_on_7plus(verification_uri: str) -> None:
    session = FakeSession(pairing_start_payload(verification_uri))

    with pytest.raises(ValueError, match="invalid TV verification URL") as error:
        DevicePairing.start(session, "https://auth.example/authorize", "tv-client-key", "device-id")

    assert verification_uri not in str(error.value)


def started_pairing() -> DevicePairing:
    return DevicePairing(
        device_id="device-id",
        device_code="device-code",
        user_code="ABC123",
        verification_uri="https://7plus.com.au/connect",
        expires_in=600,
        interval=10,
    )


def poll(session: object) -> object:
    return started_pairing().poll(session, "https://auth.example/token", "tv-client-key")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse({"error": "slow_down"}, status_code=400),
        FakeResponse({}, status_code=408),
        FakeResponse({}, status_code=425),
        FakeResponse({}, status_code=429),
        FakeResponse({}, status_code=503),
    ],
    ids=["slow_down", "408", "425", "429", "503"],
)
def test_pairing_poll_keeps_waiting_when_the_viewer_has_not_finished_or_the_server_is_busy(
    response: FakeResponse,
) -> None:
    assert poll(FakeSession(response)) is None


class FailingSession:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        requests.Timeout("timed out"),
        requests.ConnectionError("connection dropped"),
        requests.exceptions.RetryError("too many 503 responses"),
        requests.exceptions.ChunkedEncodingError("body dropped"),
    ],
    ids=["timeout", "dropped-connection", "retries-exhausted", "body-dropped"],
)
def test_pairing_poll_keeps_waiting_after_a_network_hiccup(error: Exception) -> None:
    assert poll(FailingSession(error)) is None


@pytest.mark.parametrize(
    "error",
    [requests.exceptions.SSLError, requests.exceptions.ProxyError],
    ids=["tls", "proxy"],
)
def test_pairing_poll_fails_at_once_on_tls_and_proxy_errors_without_the_address(error: type[Exception]) -> None:
    secret_url = "https://auth.example/token?code=private-marker"

    with pytest.raises(ProviderTransportError) as raised:
        poll(FailingSession(error(f"failed for {secret_url}")))

    assert "private-marker" not in str(raised.value)
    assert "auth.example" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_pairing_poll_error_status_does_not_carry_the_address() -> None:
    class UrlErrorResponse(FakeResponse):
        def raise_for_status(self) -> None:
            raise HTTPError("403 Client Error for url: https://auth.example/token?code=private-marker")

    with pytest.raises(ValueError, match="HTTP 403") as raised:
        poll(FakeSession(UrlErrorResponse({}, status_code=403)))

    assert "private-marker" not in str(raised.value)
    assert "auth.example" not in str(raised.value)


def test_pairing_poll_treats_any_other_400_as_a_denial() -> None:
    with pytest.raises(PairingDeniedError, match="rejected the TV pairing"):
        poll(FakeSession(FakeResponse({"error": "expired_token"}, status_code=400)))


@pytest.mark.parametrize("status_code", [400, 401])
def test_paired_refresh_treats_400_and_401_as_a_rejected_pairing(status_code: int) -> None:
    session = FakeSession(FakeResponse({"error": "invalid_grant"}, status_code=status_code))

    with pytest.raises(PairingDeniedError, match="rejected the stored TV pairing"):
        refresh_paired_device(
            session,
            "https://auth.example/token",
            "tv-client-key",
            {"device_id": "saved-device", "refresh_token": "saved-refresh"},
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"access_token": "renewed-access", "expires_in": 3600},
        {"access_token": "renewed-access", "expires_in": 3600, "refresh_token": None},
        {"access_token": "renewed-access", "expires_in": 3600, "refresh_token": ""},
    ],
    ids=["omitted", "none", "empty"],
)
def test_paired_refresh_keeps_the_stored_refresh_token_when_the_reply_omits_it(
    payload: dict[str, object],
) -> None:
    session = FakeSession(payload)

    token, expires_at, state = refresh_paired_device(
        session,
        "https://auth.example/token",
        "tv-client-key",
        {"device_id": "saved-device", "refresh_token": "saved-refresh"},
    )

    assert token == "renewed-access"
    assert expires_at > 0
    assert state == {"device_id": "saved-device", "refresh_token": "saved-refresh"}


def test_paired_refresh_replaces_the_stored_refresh_token_when_the_reply_rotates_it() -> None:
    session = FakeSession({"access_token": "renewed-access", "expires_in": 3600, "refresh_token": "rotated-refresh"})

    token, expires_at, state = refresh_paired_device(
        session,
        "https://auth.example/token",
        "tv-client-key",
        {"device_id": "saved-device", "refresh_token": "saved-refresh"},
    )

    assert token == "renewed-access"
    assert expires_at > 0
    assert state == {"device_id": "saved-device", "refresh_token": "rotated-refresh"}


@pytest.mark.parametrize("refresh_token", [0, False, 123, {}, []], ids=["zero", "false", "int", "dict", "list"])
def test_paired_refresh_rejects_a_non_string_refresh_token(refresh_token: object) -> None:
    session = FakeSession({"access_token": "renewed-access", "expires_in": 3600, "refresh_token": refresh_token})

    with pytest.raises(ValueError, match="TV refresh token"):
        refresh_paired_device(
            session,
            "https://auth.example/token",
            "tv-client-key",
            {"device_id": "saved-device", "refresh_token": "saved-refresh"},
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"access_token": "paired-access", "expires_in": 3600},
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": None},
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": ""},
    ],
    ids=["omitted", "none", "empty"],
)
def test_pairing_poll_still_requires_a_refresh_token(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="TV refresh token"):
        poll(FakeSession(payload))


def test_playback_headers_report_a_missing_saved_pairing(tmp_path: Path) -> None:
    service = make_service()
    service.config["session_file"] = str(tmp_path / "seven-session.json")
    service._paired_state = {"device_id": "saved-device", "refresh_token": "saved-refresh"}
    service._auth_token_expires_at = 0

    with pytest.raises(ValueError, match="saved TV pairing is missing"):
        service._playback_headers()


@pytest.mark.parametrize("pairing_clock", ["downstream.services.SEVEN.pairing"], indirect=True)
@pytest.mark.parametrize("duration", [600, 10**30], ids=["valid", "overflow"])
def test_authenticate_pairs_a_tv_when_cookies_are_unavailable(
    pairing_clock: datetime,
    duration: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session_file = tmp_path / "seven-session.json"
    service = make_service(
        {
            "device_code": "device-code",
            "user_code": "ABC123",
            "expires_in": duration,
            "interval": 10,
            "verification_uri": "https://7plus.com.au/connect",
        },
        FakeResponse(
            {"error": "authorization_pending", "description": "Waiting for the viewer"},
            status_code=400,
        ),
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "paired-refresh"},
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    approvals: list[tuple[str, float, float]] = []

    def wait_for_approval(
        message: str,
        check: object,
        timeout: float,
        interval: float,
        url: str | None = None,
        code: str | None = None,
        expires_at: object = None,
    ) -> object:
        assert (url, code) == ("https://7plus.com.au/connect", "ABC123")
        assert expires_at == pairing_clock + timedelta(seconds=duration)
        assert "device-code" not in message
        approvals.append((message, timeout, interval))
        assert callable(check)
        assert check() is None
        return check()

    service.wait_for_approval = wait_for_approval  # type: ignore[method-assign]

    if duration != 600:
        with pytest.raises(ValueError, match=r"7plus returned invalid TV pairing expiry"):
            service.authenticate(cookies=RequestsCookieJar())
        return
    service.authenticate(cookies=RequestsCookieJar())

    assert capsys.readouterr().out == ""
    assert approvals == [
        ("Open https://7plus.com.au/connect and enter code ABC123", 600, 10),
    ]
    device_id = json.loads(session_file.read_text(encoding="utf-8"))["device_id"]
    assert service.session.calls == [
        (
            "https://auth.example/account/device/authorize",
            {
                "headers": {"x-swm-apikey": "tv-client-key"},
                "data": {
                    "platformId": "androidtv",
                    "regSource": "7plus",
                    "deviceId": device_id,
                    "locationVerificationRequired": "false",
                },
                "timeout": 30,
            },
        ),
        (
            "https://auth.example/connect/token?api-version=1.1",
            {
                "headers": {"x-swm-apikey": "tv-client-key"},
                "data": {
                    "platformId": "androidtv",
                    "regSource": "7plus",
                    "deviceCode": "device-code",
                    "deviceId": device_id,
                },
                "timeout": 30,
            },
        ),
        (
            "https://auth.example/connect/token?api-version=1.1",
            {
                "headers": {"x-swm-apikey": "tv-client-key"},
                "data": {
                    "platformId": "androidtv",
                    "regSource": "7plus",
                    "deviceCode": "device-code",
                    "deviceId": device_id,
                },
                "timeout": 30,
            },
        ),
    ]
    assert json.loads(session_file.read_text(encoding="utf-8"))["refresh_token"] == "paired-refresh"
    assert session_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("error_type", [TimeoutError, RuntimeError], ids=["timeout", "cancelled"])
def test_pairing_propagates_wait_failure_without_persisting_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error_type: type[Exception],
) -> None:
    session_file = tmp_path / "seven-session.json"
    service = make_service(
        {
            "device_code": "device-code",
            "user_code": "ABC123",
            "expires_in": 600,
            "interval": 10,
            "verification_uri": "https://7plus.com.au/connect",
        },
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})

    def fail_wait(*_args: object, **_kwargs: object) -> object:
        raise error_type("approval ended")

    service.wait_for_approval = fail_wait  # type: ignore[method-assign]

    with pytest.raises(error_type, match="approval ended"):
        service.authenticate(cookies=RequestsCookieJar())

    assert capsys.readouterr().out == ""
    assert not session_file.exists()


def test_authenticate_falls_back_to_cookies_when_saved_pairing_is_rejected(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "revoked-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        FakeResponse({"error": "invalid_grant"}, status_code=401), {"errorCode": 0, "id_token": jwt()}
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.observe_authentication = authentication_observations.append

    service.authenticate(cookies=cookies)

    assert [url for url, _kwargs in service.session.calls] == [
        "https://auth.example/connect/token?api-version=1.1",
        "https://login.example/accounts.getJWT",
    ]
    assert service._paired_state is None
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_present",
        "renewing",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


def test_playback_refresh_falls_back_to_cookies_when_pairing_is_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        FakeResponse({"error": "invalid_grant"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        content_payload(),
        playback_payload(),
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=cookies)
    service._auth_token_expires_at = 0
    authentication_observations.clear()

    assert service._playback_headers() == {"Authorization": f"Bearer {jwt()}"}

    assert service._paired_state is None
    assert [item.state.value for item in authentication_observations] == [
        "renewing",
        "session_rejected",
        "fallback",
    ]
    assert authentication_observations[-1].next_method == "cookies"
    assert authentication_observations[-1].failure.value == "authentication_rejected"
    assert [url for url, _kwargs in service.session.calls] == [
        "https://auth.example/connect/token?api-version=1.1",
        "https://auth.example/connect/token?api-version=1.1",
        "https://login.example/accounts.getJWT",
    ]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(service.get_titles()[0])

    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == "cookies"


def test_successful_playback_completes_proactive_paired_renewal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        {"access_token": "renewed-access", "expires_in": 3600, "refresh_token": "new-refresh"},
        FakeResponse({"error": "temporary"}, status_code=500),
        playback_payload(),
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=RequestsCookieJar())
    title = service.get_titles()[0]
    service._auth_token_expires_at = 0
    authentication_observations.clear()

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    with pytest.raises(HTTPError, match="HTTP 500"):
        service.get_tracks(title)
    assert [item.state.value for item in authentication_observations] == ["renewing"]

    service.get_tracks(title)

    assert [item.state.value for item in authentication_observations] == ["renewing", "authenticated"]
    assert authentication_observations[-1].method == "pairing"


def test_get_tracks_retries_once_with_cookies_when_paired_playback_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        playback_payload(),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("unrelated", "ignore-me", domain=".other.example")
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    source_cookie = next(cookie for cookie in cookies if cookie.name == "glt_public-api-key")

    def fail_pairing() -> None:
        raise AssertionError("cookie fallback must not create another device")

    service._pair_interactively = fail_pairing  # type: ignore[method-assign]

    service.authenticate(cookies=cookies)
    paired_state = session_file.read_text(encoding="utf-8")
    title = service.get_titles()[0]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 2
    assert playback_calls[0][1]["params"] == playback_calls[1][1]["params"]
    assert playback_calls[0][1]["headers"] != playback_calls[1][1]["headers"]
    assert service._paired_state is None
    assert session_file.read_text(encoding="utf-8") == paired_state
    assert service._cookie_fallback is not source_cookie
    assert service._cookie_fallback.name == "glt_public-api-key"
    assert service._cookie_fallback.domain == ".login.7plus.com.au"


def test_stale_playback_rejection_keeps_a_newer_in_memory_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        playback_payload(),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]
    newer_state = {"device_id": "newer-device", "refresh_token": "newer-refresh"}
    original_get = service.session.get

    def get_with_concurrent_refresh(url: str, **kwargs: object) -> FakeResponse:
        response = original_get(url, **kwargs)
        if url == "https://playback.example" and response.status_code == 401:
            service._paired_state = newer_state
            service._auth_token = "newer-access"
            service._auth_token_expires_at = 2_000_000_000
        return response

    service.session.get = get_with_concurrent_refresh  # type: ignore[method-assign]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 2
    assert playback_calls[1][1]["headers"] == {"Authorization": "Bearer newer-access"}
    assert service._paired_state is newer_state
    assert all(call[0] != "https://login.example/accounts.getJWT" for call in service.session.calls)


def test_stale_playback_rejection_adopts_a_newer_shared_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"access_token": "newer-access", "expires_in": 3600, "refresh_token": "newest-refresh"},
        playback_payload(),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]
    service.observe_authentication = authentication_observations.append
    original_get = service.session.get

    def get_after_peer_saved_pairing(url: str, **kwargs: object) -> FakeResponse:
        response = original_get(url, **kwargs)
        if url == "https://playback.example" and response.status_code == 401:
            session_file.write_text(
                json.dumps({"device_id": "newer-device", "refresh_token": "newer-refresh"}),
                encoding="utf-8",
            )
        return response

    service.session.get = get_after_peer_saved_pairing  # type: ignore[method-assign]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 2
    assert playback_calls[1][1]["headers"] == {"Authorization": "Bearer newer-access"}
    assert service._paired_state == {"device_id": "newer-device", "refresh_token": "newest-refresh"}
    assert all(call[0] != "https://login.example/accounts.getJWT" for call in service.session.calls)
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "renewing",
        "authenticated",
    ]


def test_newer_shared_pairing_rejection_uses_cookies_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"access_token": "newer-access", "expires_in": 3600, "refresh_token": "newest-refresh"},
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        playback_payload(),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]
    original_get = service.session.get
    rejected_playback_count = 0

    def get_after_peer_saved_pairing(url: str, **kwargs: object) -> FakeResponse:
        nonlocal rejected_playback_count
        response = original_get(url, **kwargs)
        if url == "https://playback.example" and response.status_code == 401:
            rejected_playback_count += 1
            if rejected_playback_count == 1:
                session_file.write_text(
                    json.dumps({"device_id": "newer-device", "refresh_token": "newer-refresh"}),
                    encoding="utf-8",
                )
        return response

    service.session.get = get_after_peer_saved_pairing  # type: ignore[method-assign]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 3
    assert playback_calls[0][1]["headers"] == {"Authorization": "Bearer paired-access"}
    assert playback_calls[1][1]["headers"] == {"Authorization": "Bearer newer-access"}
    assert playback_calls[2][1]["headers"] == {"Authorization": f"Bearer {jwt()}"}
    assert service._paired_state is None
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "device_id": "newer-device",
        "refresh_token": "newest-refresh",
    }


@pytest.mark.parametrize("retry_status", [401, 500])
def test_rejected_cookie_playback_is_not_retried_again(
    tmp_path: Path,
    retry_status: int,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        FakeResponse({"error": "invalid_token"}, status_code=retry_status),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]
    authentication_observations.clear()

    with pytest.raises(HTTPError, match=f"HTTP {retry_status}"):
        service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 2
    assert "authenticated" not in [item.state.value for item in authentication_observations]


@pytest.mark.parametrize("status_code", [403, 429, 500])
def test_unrelated_paired_playback_failure_does_not_use_cookies(
    tmp_path: Path,
    status_code: int,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "unrelated"}, status_code=status_code),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]
    authentication_observations.clear()

    with pytest.raises(HTTPError, match=f"HTTP {status_code}"):
        service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 1
    assert all(call[0] != "https://login.example/accounts.getJWT" for call in service.session.calls)
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value for item in authentication_observations
    }


def test_authenticate_exchanges_gigya_login_cookie_for_a_jwt() -> None:
    service = make_service({"errorCode": 0, "id_token": jwt()})
    cookies = RequestsCookieJar()
    cookies.set("glt_other-api-key", "wrong-login-token", domain=".login.other.example")
    cookies.set(
        "glt_public-api-key",
        "login%2Ftoken%3D%3D%7CUUID%3Dcafef00d",
        domain=".login.7plus.com.au",
    )

    service.authenticate(cookies=cookies)

    assert service.session.calls == [
        (
            "https://login.example/accounts.getJWT",
            {
                "data": {
                    "apiKey": "public-api-key",
                    "login_token": "login/token==",
                    "format": "json",
                }
            },
        )
    ]
    assert service.session.headers == {}


def test_authenticate_requires_a_gigya_login_cookie() -> None:
    service = make_service()

    with pytest.raises(ValueError, match="requires signed-in cookies"):
        service.authenticate(cookies=RequestsCookieJar())

    assert service.session.calls == []


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"errorCode": 403005}, "authentication failed"),
        ({"errorCode": 0, "id_token": "invalid"}, "invalid authentication token"),
    ],
)
def test_authenticate_rejects_invalid_gigya_responses(payload: object, message: str) -> None:
    service = make_service(payload)
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".7plus.com.au")

    with pytest.raises(ValueError, match=message):
        service.authenticate(cookies=cookies)


def test_get_tracks_refreshes_a_jwt_near_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_900_000_000
    initial_token = jwt(now + 5)
    refreshed_token = jwt(now + 300)
    service = make_service(
        {"errorCode": 0, "id_token": initial_token},
        content_payload(),
        {"errorCode": 0, "id_token": refreshed_token},
        playback_payload(),
    )
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "wrong-login-token", domain=".login.other.example")
    cookies.set("glt_public-api-key", "login-token", domain=".7plus.com.au")
    monkeypatch.setattr("downstream.services.SEVEN.time.time", lambda: now)
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())

    service.get_tracks(title)

    auth_calls = [call for call in service.session.calls if call[0] == "https://login.example/accounts.getJWT"]
    assert len(auth_calls) == 2
    assert auth_calls[1][1]["data"]["login_token"] == "login-token"
    playback_call = service.session.calls[-1]
    assert playback_call[1]["headers"] == {"Authorization": f"Bearer {refreshed_token}"}


def test_downloader_loader_finds_tag_named_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "SEVEN" / "__init__.py"
    )

    assert service_class.__name__ == "SEVEN"
    assert service_class.cli.name == "SEVEN"
    assert service_class.ANONYMOUS_SEARCH is True


def test_title_url_parser_requires_a_7plus_episode_url() -> None:
    assert SEVEN.parse_title_url("https://7plus.com.au/mighty-ships?episode-id=MTYS05-006") == (
        "mighty-ships",
        "MTYS05-006",
    )
    assert SEVEN.parse_title_url("https://7plus.com.au/ncis") == ("ncis", None)

    with pytest.raises(ValueError, match="7plus title URL"):
        SEVEN.parse_title_url("https://example.com/mighty-ships?episode-id=MTYS05-006")


@pytest.mark.parametrize(
    "query",
    ["episode-id=MTYS05-006&episode-id=MTYS05-007", "episode-id="],
    ids=["repeated", "empty"],
)
def test_title_url_parser_rejects_a_repeated_or_empty_episode_id(query: str) -> None:
    with pytest.raises(ValueError, match="at most one non-empty episode-id"):
        SEVEN.parse_title_url(f"https://7plus.com.au/mighty-ships?{query}")


def test_colon_title_is_treated_as_a_search_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("downstream.services.SEVEN.Service.__init__", lambda *_: None)

    service = SEVEN(click.Context(SEVEN.cli), "NCIS: New Orleans")

    assert service.title == "NCIS: New Orleans"
    assert service.title_path == ""
    assert service.episode_id is None


def test_search_maps_canonical_show_results() -> None:
    service = make_service(search_payload(), title="NCIS", title_path="", episode_id=None)

    results = list(service.search())

    assert len(results) == 1
    assert isinstance(results[0], SearchResult)
    assert results[0].id == "https://7plus.com.au/ncis"
    assert results[0].title == "NCIS"
    assert results[0].label == "SeriesCard"
    assert results[0].url == "https://7plus.com.au/ncis"
    assert service.session.calls == [
        (
            "https://search.example/3.0/api/Search",
            {
                "params": {
                    "searchTerm": "NCIS",
                    "market-id": "4",
                    "platform-id": "Web",
                    "size": 30,
                    "api-version": "4.7",
                }
            },
        )
    ]


def test_search_result_id_opens_the_title(monkeypatch: pytest.MonkeyPatch) -> None:
    [result] = make_service(search_payload(), title="NCIS", title_path="", episode_id=None).search()
    monkeypatch.setattr("downstream.services.SEVEN.Service.__init__", lambda *_: None)
    opened = SEVEN(click.Context(SEVEN.cli), result.id)
    service = make_service(
        series_payload(),
        title=opened.title,
        title_path=opened.title_path,
        episode_id=opened.episode_id,
    )

    titles = service.get_titles()

    assert titles[0].id == "NCIS01-001"
    assert service.session.calls[0][0] == "https://content.example/ncis"


def test_search_skips_entries_it_cannot_map() -> None:
    valid = search_payload()[0]
    payload = [
        "not an object",
        {"id": "1", "type": "SeriesCard", "contentLink": {"url": "/no-image"}},
        valid,
        valid,
    ]
    service = make_service(payload, title="NCIS", title_path="", episode_id=None)

    results = list(service.search())

    assert [result.url for result in results] == ["https://7plus.com.au/ncis"]


def test_search_returns_no_results_for_an_empty_response() -> None:
    service = make_service([], title="missing", title_path="", episode_id=None)

    assert list(service.search()) == []


def test_search_rejects_a_malformed_response() -> None:
    service = make_service({}, title="NCIS", title_path="", episode_id=None)

    with pytest.raises(ValueError, match="search response"):
        list(service.search())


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


def test_get_titles_maps_every_episode_from_every_returned_season() -> None:
    service = make_service(
        series_payload(),
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(title.id, title.season, title.number, title.name) for title in titles] == [
        ("NCIS01-001", 1, 1, "Yankee White"),
        ("NCIS01-002", 1, 2, "Hung Out to Dry"),
        ("NCIS01-003", 1, 3, "Seadog"),
        ("NCIS02-001", 2, 1, "See No Evil"),
    ]
    assert all(title.title == "NCIS" for title in titles)
    assert all(str(title.language) == "en" for title in titles)
    assert titles[0].description == "Synopsis for Yankee White."
    assert titles[0].data == {"video_type": "vod"}
    assert service.session.calls == [
        (
            "https://content.example/ncis",
            {"headers": {"market-id": "4"}},
        )
    ]


def test_get_titles_skips_season_items_that_are_not_episodes() -> None:
    payload = series_payload()
    first_season = payload["items"][0]["items"][0]["items"][0]
    first_season["items"].append({"componentData": {"componentType": "Promo"}, "contentType": "trailer"})
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    titles = service.get_titles()

    assert [title.id for title in titles] == ["NCIS01-001", "NCIS01-002", "NCIS01-003", "NCIS02-001"]


def test_get_titles_orders_episodes_by_season_then_number() -> None:
    payload = series_payload()
    seasons = payload["items"][0]["items"][0]["items"]
    seasons.reverse()
    seasons[1]["items"].reverse()
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    titles = service.get_titles()

    assert [(title.season, title.number) for title in titles] == [(1, 1), (1, 2), (1, 3), (2, 1)]


def test_get_titles_accepts_current_generic_episode_labels() -> None:
    payload = series_payload()
    shelf = payload["items"][0]
    first_episode = shelf["items"][0]["items"][0]["items"][0]
    first_episode["cardData"]["title"] = "Episode 1 - 27 Oct 2026 "
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    titles = service.get_titles()

    assert titles[0].number == 1
    assert titles[0].name is None


def test_get_titles_falls_back_to_image_alt_tag_episode_number() -> None:
    payload = series_payload()
    season_one_items = payload["items"][0]["items"][0]["items"][0]["items"]
    card_image_episode = episode_container("BCOP-CLIP-A", 4, "Shark Patrol")
    card_image_episode["cardData"]["title"] = "Shark Patrol"
    card_image_episode["cardData"]["image"] = {"altTag": "Beach Cops S01E04"}
    episode_image_episode = episode_container("BCOP01-099", 5, "Rip Current")
    episode_image_episode["cardData"]["title"] = "Rip Current"
    episode_image_episode["image"] = {"altTag": "Beach Cops S1 E5"}
    season_one_items.extend([card_image_episode, episode_image_episode])
    service = make_service(
        payload,
        title="https://7plus.com.au/beach-cops",
        title_path="beach-cops",
        episode_id=None,
    )

    titles = service.get_titles()

    by_id = {title.id: (title.season, title.number, title.name) for title in titles}
    assert by_id["BCOP-CLIP-A"] == (1, 4, "Shark Patrol")
    assert by_id["BCOP01-099"] == (1, 5, "Rip Current")


@pytest.mark.parametrize(
    ("identifier", "expected_number"),
    [
        ("NCIS01-004", 4),
        ("BCOP-S01E07", 7),
        ("S1E8", 8),
    ],
)
def test_get_titles_falls_back_to_catalogue_number_episode_patterns(
    identifier: str,
    expected_number: int,
) -> None:
    payload = series_payload()
    season_one_items = payload["items"][0]["items"][0]["items"][0]["items"]
    episode = episode_container(identifier, expected_number, "Special Patrol")
    episode["cardData"]["title"] = "Special Patrol"
    season_one_items.append(episode)
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    titles = service.get_titles()

    matched = next(title for title in titles if title.id == identifier)
    assert (matched.season, matched.number, matched.name) == (1, expected_number, "Special Patrol")


def test_get_titles_falls_back_to_leading_episode_number_in_title() -> None:
    payload = series_payload()
    season_one_items = payload["items"][0]["items"][0]["items"][0]["items"]
    episode = episode_container("BCOP-CLIP", 4, "Unnamed")
    episode["cardData"]["title"] = "4. "
    season_one_items.append(episode)
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    titles = service.get_titles()

    matched = next(title for title in titles if title.id == "BCOP-CLIP")
    assert (matched.season, matched.number, matched.name) == (1, 4, None)


def test_get_titles_skips_unmatched_episode_card_with_warning_and_returns_valid_episodes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = series_payload()
    season_one_items = payload["items"][0]["items"][0]["items"][0]["items"]
    odd_episode = episode_container("https://evil.example/item?token=id-secret-token", 99, "Sneak Peek")
    odd_episode["cardData"]["title"] = "Sneak Peek"
    odd_episode["cardData"]["image"] = {
        "altTag": "NCIS",
        "url": "https://images.example/sneak-peek.jpg?token=secret-token",
    }
    season_one_items.append(odd_episode)
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    with caplog.at_level(logging.WARNING, logger="SEVEN"):
        titles = service.get_titles()

    assert [title.id for title in titles] == ["NCIS01-001", "NCIS01-002", "NCIS01-003", "NCIS02-001"]
    assert any(
        record.levelno == logging.WARNING
        and "Skipped 7plus episode in season 1: could not determine episode number" in record.getMessage()
        for record in caplog.records
    )
    assert "images.example" not in caplog.text
    assert "evil.example" not in caplog.text
    assert "secret-token" not in caplog.text
    assert "id-secret-token" not in caplog.text


def test_get_titles_raises_when_all_episode_cards_are_skipped(caplog: pytest.LogCaptureFixture) -> None:
    payload = series_payload()
    odd_episode = episode_container("NCIS-EXTRA", 99, "Sneak Peek")
    odd_episode["cardData"]["title"] = "Sneak Peek"
    payload["items"][0]["items"][0]["items"] = [
        {
            "componentData": {"componentType": "SeasonContainer"},
            "seasonTitle": "1",
            "items": [odd_episode],
        }
    ]
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    with (
        caplog.at_level(logging.WARNING, logger="SEVEN"),
        pytest.raises(ValueError, match="7plus returned no series episodes"),
    ):
        service.get_titles()

    assert any(
        record.levelno == logging.WARNING
        and "Skipped 7plus episode in season 1: could not determine episode number" in record.getMessage()
        for record in caplog.records
    )


def test_get_titles_rejects_malformed_series_catalogue() -> None:
    payload = series_payload()
    shelf = payload["items"][0]
    shelf["items"][0]["items"] = "not a list"
    service = make_service(
        payload,
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )

    with pytest.raises(ValueError, match="season list"):
        service.get_titles()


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


def test_get_tracks_validates_playback_and_prefers_dash(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", fake_from_url)

    from service_helpers import episode_access

    assert episode_access(service, title) == "needs_confirmation"
    assert service.get_tracks(title) is expected_tracks
    assert episode_access(service, title) == "eligible"
    manifest_query = parse_qs(urlsplit(str(parsed["url"])).query, keep_blank_values=True)
    assert manifest_query == {"ticket": ["opaque"]}
    assert parsed["session"] is service.session
    assert service.session.headers == {}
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
    assert playback_call[1]["headers"] == {"Authorization": f"Bearer {jwt()}"}


def test_get_tracks_falls_back_to_hls_and_disables_the_ad_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(content_payload(), playback_payload(include_dash=False))
    title = service.get_titles()[0]
    parsed: dict[str, object] = {}

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    def fake_from_url(url: str, session: object) -> FakeManifest:
        parsed["url"] = url
        return FakeManifest()

    monkeypatch.setattr("downstream.services.SEVEN.HLS.from_url", fake_from_url)

    service.get_tracks(title)

    assert parse_qs(urlsplit(str(parsed["url"])).query, keep_blank_values=True) == {
        "ticket": ["opaque"],
        "rule": [""],
    }


def test_get_tracks_keeps_the_widevine_licence_address_for_the_licence_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = make_service(content_payload(), playback_payload(), b"license")
    title = service.get_titles()[0]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    assert service.get_widevine_license(challenge=b"challenge", title=title, track=object()) == b"license"
    assert service.session.calls[-1][0] == "https://media.example/license?ticket=opaque"


def test_get_widevine_license_posts_the_challenge() -> None:
    service = make_service(b"license")
    service._widevine_license_url = "https://media.example/license?ticket=opaque"

    assert service.get_widevine_license(challenge=b"challenge", title=object(), track=object()) == b"license"
    assert service.session.calls == [
        (
            "https://media.example/license?ticket=opaque",
            {
                "data": b"challenge",
                "headers": {"Content-Type": "application/octet-stream"},
            },
        )
    ]


def test_get_widevine_license_error_does_not_carry_the_ticket_address() -> None:
    class TicketErrorResponse(FakeResponse):
        def raise_for_status(self) -> None:
            raise HTTPError("403 Client Error for url: https://media.example/license?ticket=private-marker")

    service = make_service(TicketErrorResponse(b"", status_code=403))
    service._widevine_license_url = "https://media.example/license?ticket=private-marker"

    with pytest.raises(HTTPError, match="HTTP 403") as raised:
        service.get_widevine_license(challenge=b"challenge", title=object(), track=object())

    assert "private-marker" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_get_widevine_license_request_failure_does_not_carry_the_ticket_address() -> None:
    class RetryExhaustedSession:
        def post(self, url: str, **kwargs: object) -> FakeResponse:
            raise requests.exceptions.RetryError(f"too many 503 error responses for url: {url}")

    service = make_service()
    service.session = RetryExhaustedSession()  # type: ignore[assignment]
    service._widevine_license_url = "https://media.example/license?ticket=private-marker"

    with pytest.raises(ProviderUnavailableError, match="HTTP 503") as raised:
        service.get_widevine_license(challenge=b"challenge", title=object(), track=object())

    assert "private-marker" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


WV_URL = "https://media.example/license/widevine?ticket=wv-secret"
PR_URL = "https://media.example/license/playready?ticket=pr-secret"
SOAP_ACTION = '"http://schemas.microsoft.com/DRM/2007/03/protocols/AcquireLicense"'


def dual_playback(*, drm_only: str | None = None) -> dict[str, object]:
    def source(*systems: str) -> dict[str, object]:
        urls = {"com.widevine.alpha": WV_URL, "com.microsoft.playready": PR_URL}
        return {
            "type": "application/dash+xml",
            "src": f"https://media.example/{'-'.join(systems)}.mpd",
            "key_systems": {name: {"license_url": urls[name]} for name in systems},
        }

    sources = [source("com.widevine.alpha", "com.microsoft.playready"), source("com.microsoft.playready")]
    if drm_only:
        sources = [source(drm_only)]
    return {"media": {"reference_id": "MTYS05-006", "sources": sources}}


def tracks_for(monkeypatch: pytest.MonkeyPatch, playback: object, drm_system: str) -> tuple[SEVEN, list[str]]:
    service = make_service(content_payload(), playback)
    service.drm_system = drm_system
    title = service.get_titles()[0]
    manifests: list[str] = []

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    def from_url(url: str, session: object) -> FakeManifest:
        manifests.append(url)
        return FakeManifest()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", from_url)
    service.get_tracks(title)
    return service, manifests


@pytest.mark.parametrize("drm_system", ["widevine", "playready"])
def test_get_tracks_keeps_both_licence_addresses_from_the_dual_source(
    monkeypatch: pytest.MonkeyPatch, drm_system: str
) -> None:
    service, manifests = tracks_for(monkeypatch, dual_playback(), drm_system)

    assert manifests == ["https://media.example/com.widevine.alpha-com.microsoft.playready.mpd"]
    assert service._widevine_license_url == WV_URL
    assert service._playready_license_url == PR_URL


def test_get_tracks_playready_only_source_leaves_widevine_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = tracks_for(monkeypatch, dual_playback(drm_only="com.microsoft.playready"), "playready")

    assert service._widevine_license_url is None
    assert service._playready_license_url == PR_URL


def test_get_tracks_widevine_cdm_still_rejects_a_source_without_widevine(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="Widevine"):
        tracks_for(monkeypatch, dual_playback(drm_only="com.microsoft.playready"), "widevine")


def test_get_playready_license_posts_the_soap_challenge() -> None:
    soap_reply = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        b"<soap:Body><AcquireLicenseResponse><AcquireLicenseResult>"
        b"<Response><LicenseResponse><Licenses><License>AA==</License></Licenses></LicenseResponse></Response>"
        b"</AcquireLicenseResult></AcquireLicenseResponse></soap:Body></soap:Envelope>"
    )
    service = make_service(soap_reply)
    service._playready_license_url = PR_URL

    returned = service.get_playready_license(challenge=b"<soap/>", title=object(), track=object())
    assert returned == soap_reply
    import xml.etree.ElementTree as ET

    root = ET.fromstring(returned)
    assert root.find(".//License").text == "AA=="
    assert service.session.calls == [
        (
            PR_URL,
            {
                "data": b"<soap/>",
                "headers": {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": SOAP_ACTION},
            },
        )
    ]


def test_get_playready_license_prefers_per_title_url_and_keeps_tracks_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = tracks_for(monkeypatch, dual_playback(), "playready")
    title_a = type("Title", (), {"id": "MTYS05-006", "data": {}})()
    # Overwrite the single-slot fallback with another title's URL; per-title lookup must still win.
    service._playready_license_url = "https://media.example/license/playready?ticket=other-title"
    service.session = FakeSession(FakeResponse(b"<license-a/>"))

    assert service.get_playready_license(challenge=b"<soap/>", title=title_a, track=object()) == b"<license-a/>"
    assert service.session.calls[0][0] == PR_URL
    assert "seven_playready_license_url" not in title_a.data
    assert "seven_widevine_license_url" not in title_a.data


def test_get_playready_license_without_an_address_fails() -> None:
    service = make_service()

    with pytest.raises(RuntimeError, match="PlayReady licence URL"):
        service.get_playready_license(challenge=b"x", title=object(), track=object())


def test_get_playready_license_rejects_an_empty_reply_without_the_address() -> None:
    service = make_service(b"")
    service._playready_license_url = PR_URL

    with pytest.raises(HTTPError, match="empty PlayReady licence") as raised:
        service.get_playready_license(challenge=b"x", title=object(), track=object())

    assert "pr-secret" not in str(raised.value)


def test_get_playready_license_error_does_not_carry_the_address() -> None:
    class TicketErrorResponse(FakeResponse):
        def raise_for_status(self) -> None:
            raise HTTPError(f"403 for url: {PR_URL}")

    service = make_service(TicketErrorResponse(b"", status_code=403))
    service._playready_license_url = PR_URL

    with pytest.raises(HTTPError, match="HTTP 403") as raised:
        service.get_playready_license(challenge=b"x", title=object(), track=object())

    assert "pr-secret" not in str(raised.value)


def test_get_playready_license_transport_failure_does_not_carry_the_address() -> None:
    from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError

    class FailingPost:
        def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            raise requests.exceptions.RetryError(f"too many 503 for url: {url}")

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            return self.request("POST", url, **kwargs)

    service = make_service()
    service.session = FailingPost()  # type: ignore[assignment]
    service._playready_license_url = PR_URL

    with pytest.raises(ProviderUnavailableError, match="RetryError") as raised:
        service.get_playready_license(challenge=b"x", title=object(), track=object())

    assert "pr-secret" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None

    class ProxyFailingPost:
        def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            raise requests.exceptions.ProxyError(f"proxy failed for url: {url}")

    service.session = ProxyFailingPost()  # type: ignore[assignment]
    with pytest.raises(ProviderTransportError, match="ProxyError") as proxy_raised:
        service.get_playready_license(challenge=b"x", title=object(), track=object())

    assert "pr-secret" not in str(proxy_raised.value)


def test_get_tracks_rejects_a_licence_address_that_is_not_https() -> None:
    playback = dual_playback()
    media = playback["media"]
    assert isinstance(media, dict)
    media["sources"][0]["key_systems"]["com.microsoft.playready"]["license_url"] = "http://media.example/license"
    service = make_service(content_payload(), playback)

    with pytest.raises(ValueError, match="licence"):
        service.get_tracks(service.get_titles()[0])


def test_get_tracks_rejects_a_mismatched_playback_identity() -> None:
    service = make_service(content_payload(), playback_payload(reference_id="DIFFERENT-001"))
    title = service.get_titles()[0]

    with pytest.raises(ValueError, match="returned DIFFERENT-001 instead of MTYS05-006"):
        service.get_tracks(title)


def test_get_tracks_validates_the_selected_series_episode_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service(
        series_payload(),
        playback_payload(reference_id="NCIS02-001"),
        title="https://7plus.com.au/ncis",
        title_path="ncis",
        episode_id=None,
    )
    title = service.get_titles()[3]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())

    service.get_tracks(title)


def test_rejected_pairing_does_not_reuse_an_expired_fallback_cookie(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        playback_payload(),
    )
    service.config.update({"api_key": "public-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.authenticate(cookies=cookies)
    assert service._cookie_fallback is not None
    service._cookie_fallback.expires = 1
    title = service.get_titles()[0]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())

    with pytest.raises(HTTPError, match="HTTP 401"):
        service.get_tracks(title)

    assert all(call[0] != "https://login.example/accounts.getJWT" for call in service.session.calls)
    assert service._paired_state is not None


def test_cookie_fallback_replaces_stale_provider_login_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        playback_payload(),
    )
    service.config.update({"api_key": "public-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    cookies.set("unrelated", "keep-me", domain=".other.example")
    service.authenticate(cookies=cookies)
    for cookie in list(service.session.cookies):
        if cookie.name.startswith("glt_") and cookie.domain.lstrip(".").endswith("7plus.com.au"):
            service.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
    service.session.cookies.set("glt_public-api-key", "stale-token", domain=".7plus.com.au")
    title = service.get_titles()[0]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    login_call = next(call for call in service.session.calls if call[0] == "https://login.example/accounts.getJWT")
    assert isinstance(login_call[1]["data"], dict)
    assert login_call[1]["data"]["login_token"] == "login-token"
    provider_cookies = [
        cookie
        for cookie in service.session.cookies
        if cookie.name.startswith("glt_") and cookie.domain.lstrip(".").endswith("7plus.com.au")
    ]
    assert [(cookie.domain, cookie.value) for cookie in provider_cookies] == [(".login.7plus.com.au", "login-token")]
    assert service.session.cookies.get("unrelated", domain=".other.example") == "keep-me"


def test_second_pairing_rejection_adopts_the_latest_shared_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    newest_pairing_response = {
        "access_token": "newest-access",
        "expires_in": 3600,
        "refresh_token": "newest-rotated-refresh",
        "errorCode": 0,
        "id_token": jwt(),
    }
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"access_token": "newer-access", "expires_in": 3600, "refresh_token": "newer-rotated-refresh"},
        FakeResponse({"error": "invalid_token"}, status_code=401),
        newest_pairing_response,
        playback_payload(),
    )
    service.config.update({"api_key": "public-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]
    original_get = service.session.get
    rejected_playback_count = 0

    def get_after_peer_saved_pairing(url: str, **kwargs: object) -> FakeResponse:
        nonlocal rejected_playback_count
        response = original_get(url, **kwargs)
        if url == "https://playback.example" and response.status_code == 401:
            rejected_playback_count += 1
            state_name = "newer" if rejected_playback_count == 1 else "newest"
            session_file.write_text(
                json.dumps({"device_id": f"{state_name}-device", "refresh_token": f"{state_name}-refresh"}),
                encoding="utf-8",
            )
        return response

    service.session.get = get_after_peer_saved_pairing  # type: ignore[method-assign]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert len(playback_calls) == 3
    assert playback_calls[0][1]["headers"] == {"Authorization": "Bearer paired-access"}
    assert playback_calls[1][1]["headers"] == {"Authorization": "Bearer newer-access"}
    assert playback_calls[2][1]["headers"] == {"Authorization": "Bearer newest-access"}
    assert all(call[0] != "https://login.example/accounts.getJWT" for call in service.session.calls)


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = make_service()
    service.config.update({"api_key": "tv-client-key", "session_file": str(tmp_path / "seven.json")})
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []


@pytest.mark.parametrize("error", [{"code": "denied"}, ["denied"], None], ids=["object", "list", "missing"])
def test_pairing_poll_treats_a_non_text_error_as_a_denial(error: object) -> None:
    with pytest.raises(PairingDeniedError):
        poll(FakeSession(FakeResponse({"error": error}, status_code=400)))


class UrlLeakingResponse(FakeResponse):
    def raise_for_status(self) -> None:
        raise HTTPError("500 Server Error for url: https://auth.example/token?code=private-marker")


def test_pairing_start_error_status_does_not_carry_the_address() -> None:
    session = FakeSession(UrlLeakingResponse({}, status_code=500))

    with pytest.raises(ProviderUnavailableError, match="HTTP 500") as raised:
        DevicePairing.start(session, "https://auth.example/authorize", "tv-client-key", "device-id")

    assert "private-marker" not in str(raised.value)
    assert "auth.example" not in str(raised.value)


def test_paired_refresh_error_status_does_not_carry_the_address() -> None:
    session = FakeSession(UrlLeakingResponse({}, status_code=500))

    with pytest.raises(ProviderUnavailableError, match="HTTP 500") as raised:
        refresh_paired_device(
            session,
            "https://auth.example/token",
            "tv-client-key",
            {"device_id": "saved-device", "refresh_token": "saved-refresh"},
        )

    assert "private-marker" not in str(raised.value)
    assert "auth.example" not in str(raised.value)


@pytest.mark.parametrize(
    ("error", "expected_error"),
    [
        (requests.exceptions.SSLError, ProviderTransportError),
        (requests.exceptions.ProxyError, ProviderTransportError),
        (requests.ConnectionError, ProviderUnavailableError),
    ],
    ids=["tls", "proxy", "connection"],
)
@pytest.mark.parametrize("operation", ["start", "refresh"])
def test_pairing_transport_errors_keep_their_type_without_the_address(
    error: type[Exception], expected_error: type[Exception], operation: str
) -> None:
    session = FailingSession(error("failed for https://auth.example/token?code=private-marker"))

    with pytest.raises(expected_error, match=error.__name__) as raised:
        if operation == "start":
            DevicePairing.start(session, "https://auth.example/authorize", "tv-client-key", "device-id")
        else:
            refresh_paired_device(
                session,
                "https://auth.example/token",
                "tv-client-key",
                {"device_id": "saved-device", "refresh_token": "saved-refresh"},
            )

    assert "private-marker" not in str(raised.value)
    assert "auth.example" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_cookie_sign_in_error_status_does_not_carry_the_address() -> None:
    service = make_service(UrlLeakingResponse({}, status_code=500))
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".7plus.com.au")

    with pytest.raises(ProviderUnavailableError, match="HTTP 500") as raised:
        service.authenticate(cookies=cookies)

    assert "private-marker" not in str(raised.value)
    assert "auth.example" not in str(raised.value)


def test_cookie_sign_in_transport_error_keeps_its_type_without_the_address() -> None:
    class RaisingSession(FakeSession):
        def post(self, url: str, **kwargs: object) -> FakeResponse:
            raise requests.ConnectionError(f"Max retries exceeded with url: {url}?private-marker")

    service = make_service()
    service.session = RaisingSession()
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".7plus.com.au")

    with pytest.raises(ProviderUnavailableError, match="ConnectionError") as raised:
        service.authenticate(cookies=cookies)

    assert "private-marker" not in str(raised.value)
    assert "login.example" not in str(raised.value)


@pytest.mark.parametrize(
    "outage",
    [requests.ConnectionError, requests.Timeout, requests.exceptions.RetryError, 520],
    ids=["connection", "timeout", "retries-exhausted", "server-error"],
)
@pytest.mark.parametrize("operation", ["refresh", "cookie-sign-in"])
def test_an_outage_during_renewal_or_sign_in_is_retryable_not_a_sign_in_failure(
    outage: type[requests.RequestException] | int, operation: str, assert_retryable_outage: Callable[..., None]
) -> None:
    class OutageSession(FakeSession):
        def post(self, url: str, **kwargs: object) -> FakeResponse:
            if isinstance(outage, int):
                return FakeResponse({}, status_code=outage)
            raise outage(f"Max retries exceeded with url: {url} (Caused by ResponseError('too many 503 responses'))")

    with pytest.raises(ProviderUnavailableError) as raised:
        if operation == "refresh":
            refresh_paired_device(
                OutageSession(),
                "https://auth.example/token",
                "tv-client-key",
                {"device_id": "saved-device", "refresh_token": "saved-refresh"},
            )
        else:
            service = make_service()
            service.session = OutageSession()
            cookies = RequestsCookieJar()
            cookies.set("glt_public-api-key", "login-token", domain=".7plus.com.au")
            service.authenticate(cookies=cookies)

    assert_retryable_outage(raised.value)


def test_a_failed_session_store_warns_and_the_rotated_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the rotated token is already in memory; a disk error must not kill the run.
    session_file = tmp_path / "seven-session.json"
    saved = {"device_id": "saved-device", "refresh_token": "saved-refresh"}
    session_file.write_text(json.dumps(saved), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service({"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"})
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="SEVEN")

    service.authenticate(cookies=RequestsCookieJar())

    assert service._auth_token == "paired-access"
    warnings = [record.getMessage() for record in caplog.records if record.name == "SEVEN"]
    assert warnings == [
        "SEVEN session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert json.loads(session_file.read_text(encoding="utf-8")) == saved


def test_playback_refresh_after_a_failed_rotation_save_uses_the_run_token_not_the_stale_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #369: the file still holds the spent token; refreshing from it would be rejected.
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}), encoding="utf-8"
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "first-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        {"access_token": "second-access", "expires_in": 3600, "refresh_token": "second-refresh"},
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    service.authenticate(cookies=RequestsCookieJar())
    service._auth_token_expires_at = 0

    assert service._playback_headers() == {"Authorization": "Bearer second-access"}
    assert service.session.calls[-1][1]["data"]["refreshToken"] == "rotated-refresh"


def test_playback_refresh_after_a_failed_first_save_uses_the_run_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    service = make_service({"access_token": "second-access", "expires_in": 3600, "refresh_token": "second-refresh"})
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    service._paired_state = {"device_id": "new-device", "refresh_token": "new-refresh"}
    service._sessions.write(service._paired_state)
    service._auth_token_expires_at = 0

    assert service._playback_headers() == {"Authorization": "Bearer second-access"}
    assert service.session.calls[-1][1]["data"]["refreshToken"] == "new-refresh"


def fail_directory_syncs(monkeypatch: pytest.MonkeyPatch) -> None:
    real_fsync = os.fsync

    def fsync_failing_on_directories(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        real_fsync(descriptor)

    monkeypatch.setattr("downstream.services._common.session_files.os.fsync", fsync_failing_on_directories)


def test_playback_refresh_reloads_another_runs_save_after_a_directory_sync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The rotation reached the file before the sync failed, so a later run's save must win.
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}), encoding="utf-8"
    )
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "first-access", "expires_in": 3600, "refresh_token": "first-refresh"},
        {"access_token": "second-access", "expires_in": 3600, "refresh_token": "second-refresh"},
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    fail_directory_syncs(monkeypatch)
    service.authenticate(cookies=RequestsCookieJar())
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "latest-refresh"}),
        encoding="utf-8",
    )
    session_file.chmod(0o600)
    service._auth_token_expires_at = 0

    assert service._playback_headers() == {"Authorization": "Bearer second-access"}
    assert service.session.calls[-1][1]["data"]["refreshToken"] == "latest-refresh"


def test_playback_rejection_after_a_failed_rotation_save_uses_cookies_not_the_stale_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The file still holds the spent refresh token, so it is not a newer pairing to retry.
    session_file = tmp_path / "seven-session.json"
    saved = {"device_id": "saved-device", "refresh_token": "saved-refresh"}
    session_file.write_text(json.dumps(saved), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service(
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "rotated-refresh"},
        content_payload(),
        FakeResponse({"error": "invalid_token"}, status_code=401),
        {"errorCode": 0, "id_token": jwt()},
        playback_payload(),
    )
    service.config.update({"api_key": "tv-api-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]

    def unreadable(*_args: object, **_kwargs: object) -> None:
        raise OSError("unreadable session file")

    # The unsaved rotation already selects the cookie fallback, so the file is never read.
    monkeypatch.setattr("downstream.services._common.session_files._read_private_json", unreadable)

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    service.get_tracks(title)

    playback_calls = [call for call in service.session.calls if call[0] == "https://playback.example"]
    assert [call[1]["headers"] for call in playback_calls] == [
        {"Authorization": "Bearer paired-access"},
        {"Authorization": f"Bearer {jwt()}"},
    ]
    assert service._paired_state is None
    assert json.loads(session_file.read_text(encoding="utf-8")) == saved


def test_artwork_is_populated_across_search_series_movie_and_direct_episode() -> None:
    from downstream.downloader.core.wire import serialize_title

    search_items = [
        {
            "id": "637492",
            "type": "SeriesCard",
            "contentLink": {"url": "/ncis"},
            "image": {"altTag": "NCIS", "url": "https://images.example/ncis-card.jpg"},
        },
        {
            "id": "637493",
            "type": "SeriesCard",
            "contentLink": {"url": "/broken"},
            "image": {"altTag": "Broken", "url": "http://insecure.example/broken.jpg"},
        },
    ]
    search_svc = make_service(search_items, title="ncis", title_path="", episode_id=None)
    results = list(search_svc.search())
    assert results[0].image == "https://images.example/ncis-card.jpg"
    assert results[1].image is None

    series = series_payload()
    series["pageMetaData"] = {"objectGraphImage": {"url": "https://images.example/ncis-show.png"}}
    first_ep = series["items"][0]["items"][0]["items"][0]["items"][0]  # type: ignore[index]
    first_ep["cardData"]["image"] = {"url": "https://imagemap.swm.digital/image/NCIS01-001"}
    series_svc = make_service(series, title="https://7plus.com.au/ncis", title_path="ncis", episode_id=None)
    serialized_ep = serialize_title(series_svc.get_titles()[0], series_svc)
    assert (
        serialized_ep["cover_url"]
        == "https://images.swm.digital/image?u=https%3A%2F%2Fimagemap.swm.digital%2Fimage%2FNCIS01-001"
    )
    assert serialized_ep["series_cover_url"] == "https://images.example/ncis-show.png"

    direct = content_payload()
    direct["items"][0]["image"] = {"url": "https://imagemap.swm.digital/image/MTYS05-006"}  # type: ignore[index]
    direct["items"][0]["videoMetadata"]["image"] = {"show16x9": "https://images.example/mighty-ships.jpg"}  # type: ignore[index]
    direct_svc = make_service(direct)
    serialized_direct = serialize_title(direct_svc.get_titles()[0], direct_svc)
    assert (
        serialized_direct["cover_url"]
        == "https://images.swm.digital/image?u=https%3A%2F%2Fimagemap.swm.digital%2Fimage%2FMTYS05-006"
    )
    assert serialized_direct["series_cover_url"] == "https://images.example/mighty-ships.jpg"

    movie = content_payload(player_id="MOVI01-001", show_type="Movie")
    movie["pageMetaData"] = {"objectGraphImage": {"url": "https://images.example/movie-poster.jpg"}}
    movie_svc = make_service(movie, title="https://7plus.com.au/my-movie", title_path="my-movie", episode_id=None)
    assert (
        serialize_title(movie_svc.get_titles()[0], movie_svc)["cover_url"] == "https://images.example/movie-poster.jpg"
    )


def chapters_for(cue_points: object) -> list[tuple[str, str | None]]:
    title = type("Title", (), {"data": {"cue_points": cue_points}})()
    chapters = make_service().get_chapters(title)
    return [(chapter.timestamp, chapter.name) for chapter in chapters]


def test_get_tracks_keeps_cue_points_on_the_title(monkeypatch: pytest.MonkeyPatch) -> None:
    cues = [{"name": "credits", "time": 1298, "type": "CODE"}]
    payload = playback_payload()
    payload["media"]["cue_points"] = cues  # type: ignore[index]
    service = make_service(content_payload(), payload)

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("downstream.services.SEVEN.DASH.from_url", lambda url, session: FakeManifest())
    title = service.get_titles()[0]
    service.get_tracks(title)

    assert title.data["cue_points"] == cues
    assert [(c.timestamp, c.name) for c in service.get_chapters(title)] == [
        ("00:00:00.000", None),
        ("00:21:38.000", "Credits"),
    ]


def test_chapters_map_recap_and_credits_and_ignore_ads() -> None:
    cues = [
        {"name": "recapstart", "time": 0, "type": "CODE"},
        {"name": "recapend", "time": 100, "type": "CODE"},
        {"name": "ad_0", "time": 596, "type": "AD"},
        {"name": "credits", "time": 1298, "type": "CODE"},
    ]

    assert chapters_for(cues) == [("00:00:00.000", "Recap"), ("00:21:38.000", "Credits")]


@pytest.mark.parametrize("cue_points", [None, [], "nope", {"name": "credits"}, [None, 3, {"type": "CODE"}]])
def test_chapters_are_empty_without_usable_cue_points(cue_points: object) -> None:
    assert chapters_for(cue_points) == []


def test_chapters_skip_malformed_times() -> None:
    cues = [
        {"name": "intro", "time": "10", "type": "CODE"},
        {"name": "intro", "time": True, "type": "CODE"},
        {"name": "intro", "time": -5, "type": "CODE"},
        {"name": "intro", "time": float("inf"), "type": "CODE"},
        {"name": "intro", "time": float("nan"), "type": "CODE"},
        {"name": 7, "time": 5, "type": "CODE"},
        {"name": "credits", "time": 2.5, "type": "CODE"},
    ]

    assert chapters_for(cues) == [("00:00:00.000", None), ("00:00:02.500", "Credits")]


def test_chapters_sort_and_drop_duplicate_timestamps() -> None:
    cues = [
        {"name": "credits", "time": 900, "type": "CODE"},
        {"name": "intro", "time": 30, "type": "CODE"},
        {"name": "endcredits", "time": 900, "type": "CODE"},
    ]

    assert chapters_for(cues) == [("00:00:00.000", None), ("00:00:30.000", "Intro"), ("00:15:00.000", "Credits")]


def test_chapters_skip_out_of_range_subms_negative_and_past_duration_cues() -> None:
    cues = [
        {"name": "recap", "time": -0.0001, "type": "CODE"},
        {"name": "intro", "time": 10, "type": "CODE"},
        {"name": "credits", "time": 1298000, "type": "CODE"},
        {"name": "endcredits", "time": 360000, "type": "CODE"},
    ]
    assert chapters_for(cues) == [("00:00:00.000", None), ("00:00:10.000", "Intro")]

    title = type(
        "Title",
        (),
        {
            "data": {
                "cue_points": [
                    {"name": "intro", "time": 10, "type": "CODE"},
                    {"name": "credits", "time": 60, "type": "CODE"},
                ],
                "duration_ms": 60_000,
            }
        },
    )()
    chapters = make_service().get_chapters(title)
    assert [(c.timestamp, c.name) for c in chapters] == [("00:00:00.000", None), ("00:00:10.000", "Intro")]


def test_failed_get_tracks_preserves_existing_cue_points(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = playback_payload()
    payload["media"]["cue_points"] = [{"name": "credits", "time": 99, "type": "CODE"}]  # type: ignore[index]
    service = make_service(content_payload(), payload)
    title = service.get_titles()[0]
    existing = [{"name": "intro", "time": 5, "type": "CODE"}]
    title.data["cue_points"] = existing

    monkeypatch.setattr(
        "downstream.services.SEVEN.DASH.from_url",
        lambda url, session: (_ for _ in ()).throw(ValueError("bad manifest")),
    )
    with pytest.raises(ValueError, match="7plus returned an invalid DASH manifest"):
        service.get_tracks(title)

    assert title.data["cue_points"] == existing
