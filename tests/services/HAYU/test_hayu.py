import base64
import hashlib
import io
import json
import logging
import uuid
from collections.abc import Callable
from email.utils import formatdate
from http.cookiejar import CookieJar
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl

import click
import pytest
from service_helpers import RecordedRequest, StubHTTPAdapter, make_response
from downstream.services._common.retry_log_filter import FILTER_NAME
from downstream.services._common.provider_http import ProviderTransportError, ProviderUnavailableError
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, InputBridge, NoUserBridge
import requests
import downstream.services.HAYU as hayu_module
import downstream.services.HAYU.pairing as pairing_module
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import unpad
from langcodes import Language
from requests import HTTPError
from requests.cookies import RequestsCookieJar, create_cookie
from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.services import load_service
from downstream.downloader.core.titles import Series
from downstream.downloader.core.tracks import Audio, Tracks

from downstream.services.HAYU import HAYU
from downstream.services.HAYU.pairing import (
    POLL_TIMEOUT_SECONDS,
    DevicePairing,
    PairingDeniedError,
    authorize_paired_device,
)


API_KEY = "4_testapikey"
GLT_COOKIE = f"glt_{API_KEY}"


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200, headers: dict[str, str] | None = None) -> None:
        self.payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self.payload

    @property
    def text(self) -> str:
        return json.dumps(self.payload)

    @property
    def content(self) -> bytes:
        assert isinstance(self.payload, bytes)
        return self.payload


class FailingResponse(FakeResponse):
    def __init__(self, message: str, *, status_code: int = 500) -> None:
        super().__init__({}, status_code=status_code)
        self.message = message

    def raise_for_status(self) -> None:
        raise HTTPError(self.message)


class PairingDeniedResponse(FakeResponse):
    def __init__(self) -> None:
        super().__init__({"errorCode": "5003_0000_0003"}, status_code=400)

    def raise_for_status(self) -> None:
        raise HTTPError("400 invalid pairing secret", response=self)


class StatusResponse(FakeResponse):
    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code}", response=self)


class FakeSession:
    def __init__(self, responses: dict[tuple[str, str], object]) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.cookies: CookieJar = RequestsCookieJar()

    def _request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        payload = self.responses.pop((method, url), None)
        if payload is None:
            raise AssertionError(f"Unexpected {method} {url}")
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, FakeResponse):
            return payload
        return FakeResponse(payload)

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        return self._request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        return self._request("POST", url, **kwargs)


def jwt(expiration: int = 4_102_444_800) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiration}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{payload}.signature"


def show_payload() -> dict[str, object]:
    return {
        "header": {
            "show": {
                "id": "29518376363",
                "title": "Below Deck",
                "description": "Upstairs and downstairs worlds collide at sea.",
            }
        },
        "seasons": [
            {"number": 1, "id": "60663336200", "isActive": True},
            {"number": 2, "id": "29542952260", "isActive": False},
        ],
        "episodes": {"items": []},
    }


def season_item(
    identifier: str = "30034472282",
    number: int = 0,
    title: str = "All Hands on Deck",
    *,
    subtype: str = "episode",
    is_trailer: bool = False,
) -> dict[str, object]:
    return {
        "id": identifier,
        "guid": "VLP01",
        "episodeTitle": title,
        "mediaUrl": f"https://link.theplatform.eu/s/RDXHfC/media/media-{identifier}",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": number,
        "duration": 1297.23,
        "isAvailable": False,
        "isTrailer": is_trailer,
        "subtype": subtype,
    }


def season_payload(*items: dict[str, object]) -> dict[str, object]:
    return {"type": "season", "seasonId": "60663336200", "items": list(items) or [season_item()]}


def episode_payload() -> dict[str, object]:
    return {
        "id": 30034472282,
        "title": "Below Deck",
        "episodeTitle": "All Hands on Deck",
        "mediaUrl": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282",
        "seasonId": 60663336200,
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 0,
        "subtype": "episode",
        "show": {"id": "29518376363", "title": "Below Deck", "description": "Yachties."},
    }


def search_payload() -> dict[str, object]:
    return {
        "shows": {
            "items": [
                {
                    "id": "29518376363",
                    "title": "Below Deck",
                    "description": "Upstairs and downstairs worlds collide at sea.",
                }
            ]
        }
    }


def smil_payload(
    manifest: str = "https://manifest.example/below-deck/manifest.mpd",
    release_pid: str = "pQrStUvWxYz1",
) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<smil xmlns="http://www.w3.org/2005/SMIL21/Language">
  <body>
    <seq>
      <video src="{manifest}" guid="media-30034472282">
        <param name="trackingData" value="aid=2669535363|pid={release_pid}|cid=media-30034472282"/>
      </video>
    </seq>
  </body>
</smil>""".encode()


def smil_error_payload(title: str = "InvalidAuthToken") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<smil xmlns="http://www.w3.org/2005/SMIL21/Language">
  <body>
    <ref src="https://link.theplatform.eu/s/RDXHfC/media/media-30034472282" title="{title}" guid="media-30034472282"/>
  </body>
</smil>""".encode()


def make_service(
    responses: dict[tuple[str, str], object] | None = None,
    *,
    title: str = "https://www.hayu.com/show/29518376363",
    content_type: str = "show",
    content_id: str = "29518376363",
) -> HAYU:
    service = object.__new__(HAYU)
    service.title = title
    service.content_type = content_type
    service.content_id = content_id
    service._glt = None
    service._jwt = None
    service._jwt_exp = 0
    service._mpx_token = None
    service._mpx_exp = 0.0
    service._mpx_auth_method = None
    service._paired_state_denied = False
    service.session = FakeSession(responses or {})
    service.config = {
        "endpoints": {
            "show": "https://api.example/page/show/{show_id}?portabilityEcho=true&platform=web",
            "season": "https://api.example/content/season/{season_id}?portabilityEcho=true&platform=web",
            "episode": "https://api.example/content/episode/{episode_id}?portabilityEcho=true&platform=web",
            "search": "https://api.example/content/search?q={query}&portabilityEcho=true&platform=web",
            "jwt": "https://idp.example/accounts.getJWT",
            "authorize": "https://api.example/user/authorize?portabilityEcho=true&platform=web",
            "pair_register": "https://api.example/device/{device_id}?platform=androidtv",
            "pair_poll": "https://api.example/device/pairing?platform=androidtv&did={did}",
            "pair_authorize": "https://api.example/device/auth?platform=androidtv",
        },
        "gigya": {
            "site_id": API_KEY,
            "jwt_expiration": 86400,
            "jwt_fields": "firstName,lastName,loginProvider,data.country",
        },
        "mpx": {
            "token_guard_seconds": 100,
            "release_url": "{media_url}?auth={auth_token}&formats=MPEG-DASH+widevine&format=SMIL"
            "&tracking=true&assetTypes=Dash%20Video%20Widevine",
            "license_url": "https://license.example/getRawWidevineLicense?schema=1.0&token={auth_token}"
            "&account=http://account.example/2669535363&releasePid={release_pid}",
        },
    }
    return service


def make_authenticated_service(responses: dict[tuple[str, str], object] | None = None, **kwargs: object) -> HAYU:
    service = make_service(responses, **kwargs)
    service._glt = "glt-token"
    service._mpx_token = "mpx-token"
    service._mpx_exp = float("inf")
    service._mpx_auth_method = "cookies"
    return service


def glt_cookie_jar(value: str = "glt-token") -> RequestsCookieJar:
    jar = RequestsCookieJar()
    jar.set_cookie(create_cookie(name=GLT_COOKIE, value=value, domain=".hayu.com"))
    jar.set_cookie(create_cookie(name="gmid", value="gmid-token", domain=".idp.hayu.com"))
    return jar


def test_downloader_loader_finds_tag_named_service() -> None:
    service_class = load_service(
        Path(__file__).resolve().parents[3] / "downstream" / "services" / "HAYU" / "__init__.py"
    )

    assert service_class.__name__ == "HAYU"
    assert service_class.cli.name == "HAYU"
    assert service_class.AUTH_METHODS == ("pairing", "cookies")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.hayu.com/show/29518376363", ("show", "29518376363")),
        ("https://www.hayu.com/show/season/60663336200", ("season", "60663336200")),
        ("https://www.hayu.com/show/episode/30034472282", ("episode", "30034472282")),
        ("https://hayu.com/show/29518376363", ("show", "29518376363")),
        (
            "https://www.hayu.com/watch/episode/below-deck/all-hands-on-deck/30034472282",
            ("episode", "30034472282"),
        ),
    ],
)
def test_parse_title_accepts_hayu_url_shapes(url: str, expected: tuple[str, str]) -> None:
    assert HAYU.parse_title(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/show/29518376363",
        "http://www.hayu.com/show/29518376363",
        "https://www.hayu.com/show",
        "https://www.hayu.com/show/not-a-number",
        "https://www.hayu.com/player/episode/30034472282",
    ],
)
def test_parse_title_rejects_untrusted_or_unsupported_urls(url: str) -> None:
    with pytest.raises(ValueError, match="Hayu"):
        HAYU.parse_title(url)


def test_authenticate_requires_session_file_before_pairing_without_browser_cookies() -> None:
    service = make_service()

    with pytest.raises(ValueError, match="session_file"):
        service.authenticate(cookies=RequestsCookieJar())


def test_authenticate_rejects_cookie_jar_without_the_idp_session_cookie() -> None:
    service = make_service()
    jar = RequestsCookieJar()
    jar.set_cookie(create_cookie(name=GLT_COOKIE, value="glt-token", domain=".hayu.com"))
    jar.set_cookie(create_cookie(name="gmid", value="wrong-domain", domain=".notidp.hayu.com"))

    with pytest.raises(ValueError, match="gmid"):
        service.authenticate(cookies=jar)


def test_authenticate_pairs_without_browser_cookies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    device_id = "11111111-2222-3333-4444-555555555555"
    session_file = tmp_path / "hayu-session.json"
    service = make_service(
        {
            ("POST", f"https://api.example/device/{device_id}?platform=androidtv"): {
                "did": "paired-device",
                "pin": "ABC123",
                "pinExpiry": 4_102_444_800_000,
            },
            ("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): {
                "did": "paired-device",
                "pin": "ABC123",
                "key": 1.2345678901234567e308,
                "keyToString": "1234567890123456700",
            },
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
        }
    )
    service.config["session_file"] = str(session_file)
    notices: list[str] = []

    def approve(message: str, check: object, **kwargs: object) -> object:
        assert (kwargs.get("url"), kwargs.get("code"), kwargs.get("expires_at")) == (
            "https://www.hayu.com/pair",
            "ABC123",
            None,
        )
        notices.append(message)
        assert callable(check)
        return check()

    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(device_id))
    monkeypatch.setattr(service, "wait_for_approval", approve)

    service.authenticate()

    assert notices == ["Open https://www.hayu.com/pair, sign in, and enter code ABC123"]
    assert service._mpx_token == "paired-playback-token"
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "did": "paired-device",
        "key": "1.2345678901234567e+308",
    }
    assert session_file.stat().st_mode & 0o777 == 0o600


def test_authenticate_keeps_an_approved_pairing_when_the_first_token_request_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    device_id = "11111111-2222-3333-4444-555555555555"
    session_file = tmp_path / "hayu-session.json"
    service = make_service(
        {
            ("POST", f"https://api.example/device/{device_id}?platform=androidtv"): {
                "did": "paired-device",
                "pin": "ABC123",
            },
            ("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): {
                "did": "paired-device",
                "key": "pairing-key",
            },
            ("POST", "https://api.example/device/auth?platform=androidtv"): FailingResponse("HTTP 503"),
        }
    )
    service.config["session_file"] = str(session_file)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(device_id))
    monkeypatch.setattr(service, "wait_for_approval", lambda _message, check, **_kwargs: check())

    with pytest.raises(ProviderUnavailableError, match="temporarily unavailable"):
        service.authenticate()

    assert json.loads(session_file.read_text(encoding="utf-8")) == {"did": "paired-device", "key": "pairing-key"}


def test_authenticate_reuses_a_stored_pairing(tmp_path: Path) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "restored-playback-token",
                "expire": 4_102_444_800,
            },
        }
    )
    service.config["session_file"] = str(session_file)

    service.authenticate()

    assert service._mpx_token == "restored-playback-token"
    assert [call[:2] for call in service.session.calls] == [
        ("POST", "https://api.example/device/auth?platform=androidtv")
    ]


def test_paired_state_read_rejects_a_symlink_without_reading_its_target(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    target.chmod(0o600)
    session_file = tmp_path / "hayu-session.json"
    session_file.symlink_to(target)
    service = make_service()
    service.config["session_file"] = str(session_file)

    with pytest.raises(ValueError, match="regular owner-only file"):
        service.authenticate()

    assert json.loads(target.read_text(encoding="utf-8")) == {
        "did": "paired-device",
        "key": "pairing-key",
    }


def test_pairing_transaction_rechecks_saved_state_before_creating_a_device(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"did": "paired-device", "key": "pairing-key"}
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps(state), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service()
    service.config["session_file"] = str(session_file)
    restored = []
    monkeypatch.setattr(service, "_authenticate_paired", lambda saved: restored.append(saved) or "playback-token")
    monkeypatch.setattr(
        hayu_module,
        "DevicePairing",
        lambda *_args, **_kwargs: pytest.fail("a competing run already saved the session"),
    )

    service._pair_interactively()

    assert restored == [state]


def test_authenticate_uses_cookies_after_a_stored_pairing_is_rejected(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): PairingDeniedResponse(),
            ("POST", "https://idp.example/accounts.getJWT"): {
                "id_token": jwt(),
                "statusCode": 200,
            },
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "cookie-playback-token",
                "duration": 3600,
            },
        }
    )
    service.config["session_file"] = str(session_file)
    service.observe_authentication = authentication_observations.append

    service.authenticate(cookies=glt_cookie_jar("glt-token"))

    assert service._mpx_token == "cookie-playback-token"
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_present",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


@pytest.mark.parametrize(
    "denial",
    [
        PairingDeniedResponse(),
        StatusResponse({}, status_code=401),
        StatusResponse({}, status_code=403),
        StatusResponse({"success": False, "errorCode": "5003_0030_0001"}, status_code=404),
        {"success": False},
    ],
    ids=["400-invalid-secret", "401", "403", "404-evicted-device", "unsuccessful-payload"],
)
def test_reauthenticate_with_the_same_cookie_drops_a_cached_paired_token_after_pairing_is_denied(
    tmp_path: Path,
    authentication_observations: list[object],
    denial: object,
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    pair_authorize_url = "https://api.example/device/auth?platform=androidtv"
    cookie_authorize_url = "https://api.example/user/authorize?portabilityEcho=true&platform=web"
    service = make_service({("POST", pair_authorize_url): {"token": "paired-playback-token", "expire": 4_102_444_800}})
    service.config["session_file"] = str(session_file)
    service.authenticate(cookies=glt_cookie_jar("browser-login-token"))
    assert service._mpx_token == "paired-playback-token"
    assert service._mpx_auth_method == "pairing"
    service.observe_authentication = authentication_observations.append
    service.session.responses.update(
        {
            ("POST", pair_authorize_url): denial,
            ("POST", "https://idp.example/accounts.getJWT"): {"id_token": jwt(), "statusCode": 200},
            ("POST", cookie_authorize_url): {"token": "cookie-playback-token", "duration": 3600},
        }
    )

    service.authenticate(cookies=glt_cookie_jar("browser-login-token"))

    assert service._mpx_token == "cookie-playback-token"
    assert service._mpx_auth_method == "cookies"
    assert service.mpx_token() == "cookie-playback-token"
    assert ("POST", cookie_authorize_url) in [(method, url) for method, url, _ in service.session.calls]
    assert [item.to_dict() for item in authentication_observations[-3:]] == [
        {"state": "session_rejected", "method": "pairing"},
        {
            "state": "fallback",
            "method": "pairing",
            "next_method": "cookies",
            "failure": "authentication_rejected",
        },
        {"state": "authenticated", "method": "cookies"},
    ]
    assert service._auth_lifecycle.pending_recovery_method is None


def test_mpx_token_renews_from_a_stored_pairing(tmp_path: Path) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "renewed-playback-token",
                "expire": 4_102_444_800,
            },
        }
    )
    service.config["session_file"] = str(session_file)

    assert service.mpx_token() == "renewed-playback-token"


def test_mpx_token_falls_back_to_browser_cookies_when_a_restored_pairing_is_revoked(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    pair_authorize_url = "https://api.example/device/auth?platform=androidtv"
    jwt_url = "https://idp.example/accounts.getJWT"
    cookie_authorize_url = "https://api.example/user/authorize?portabilityEcho=true&platform=web"
    service = make_service(
        {
            ("POST", pair_authorize_url): {
                "token": "restored-playback-token",
                "expire": 4_102_444_800,
            },
        }
    )
    service.config["session_file"] = str(session_file)
    service.authenticate(cookies=glt_cookie_jar("browser-login-token"))
    service.observe_authentication = authentication_observations.append
    service._mpx_token = None
    service._mpx_exp = 0
    service.session.responses.update(
        {
            ("POST", pair_authorize_url): PairingDeniedResponse(),
            ("POST", jwt_url): {"id_token": jwt(), "statusCode": 200},
            ("POST", cookie_authorize_url): {
                "token": "cookie-playback-token",
                "duration": 3600,
            },
        }
    )

    assert service.mpx_token() == "cookie-playback-token"
    assert service._paired_state_denied
    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]
    assert [item.to_dict() for item in authentication_observations] == [
        {"state": "session_rejected", "method": "pairing"},
        {
            "state": "fallback",
            "method": "pairing",
            "next_method": "cookies",
            "failure": "authentication_rejected",
        },
        {"state": "authenticated", "method": "cookies"},
    ]


def test_cookie_fallback_completion_survives_a_failed_authorization_request(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    pair_authorize_url = "https://api.example/device/auth?platform=androidtv"
    jwt_url = "https://idp.example/accounts.getJWT"
    cookie_authorize_url = "https://api.example/user/authorize?portabilityEcho=true&platform=web"
    service = make_service(
        {
            ("POST", pair_authorize_url): PairingDeniedResponse(),
            ("POST", jwt_url): {"id_token": jwt(), "statusCode": 200},
            ("POST", cookie_authorize_url): FailingResponse("provider unavailable", status_code=503),
        }
    )
    service.config["session_file"] = str(session_file)
    service.observe_authentication = authentication_observations.append

    with pytest.raises(HTTPError, match="provider unavailable"):
        service.authenticate(cookies=glt_cookie_jar("browser-login-token"))

    assert authentication_observations[-2].state.value == "session_rejected"
    assert authentication_observations[-1].state.value == "fallback"
    assert all(item.state.value != "authenticated" for item in authentication_observations)

    service.session.responses[("POST", cookie_authorize_url)] = {
        "token": "cookie-playback-token",
        "duration": 3600,
    }

    assert service.mpx_token() == "cookie-playback-token"
    assert authentication_observations[-1].state.value == "authenticated"
    assert authentication_observations[-1].method == "cookies"


def test_cookie_fallback_completion_uses_a_cached_cookie_token(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): PairingDeniedResponse(),
        }
    )
    service.config["session_file"] = str(session_file)
    service._glt = "browser-login-token"
    service._mpx_token = "cached-cookie-token"
    service._mpx_exp = 4_102_444_800
    service._mpx_auth_method = "cookies"
    service.observe_authentication = authentication_observations.append

    service.authenticate(cookies=glt_cookie_jar("browser-login-token"))

    assert service._mpx_token == "cached-cookie-token"
    assert service.mpx_token() == "cached-cookie-token"
    assert [item.state.value for item in authentication_observations[-3:]] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "cookies"
    assert sum(item.state.value == "authenticated" for item in authentication_observations) == 1
    assert service._auth_lifecycle.pending_recovery_method is None


def test_cached_paired_token_does_not_complete_pending_cookie_recovery(
    authentication_observations: list[object],
) -> None:
    service = make_service()
    service._mpx_token = "cached-paired-token"
    service._mpx_exp = 4_102_444_800
    service._mpx_auth_method = "pairing"
    service._auth_lifecycle.mark_recovery_pending("cookies", key="cookies")
    service.observe_authentication = authentication_observations.append

    assert service.mpx_token() == "cached-paired-token"
    assert authentication_observations == []
    assert service._auth_lifecycle.pending_recovery_key == "cookies"


def test_paired_authorization_matches_the_android_tv_crypto() -> None:
    session = FakeSession(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "playback-token",
                "expire": 4_102_444_800,
            }
        }
    )
    state = {"did": "paired-device", "key": "pairing-key"}

    assert authorize_paired_device(
        session,
        "https://api.example/device/auth?platform=androidtv",
        state,
        now=1_700_000_000,
        iv=b"I" * 16,
    ) == ("playback-token", 4_102_444_800)

    request = session.calls[0][2]["json"]
    assert isinstance(request, dict)
    assert request["did"] == "paired-device"
    assert request["cipherMode"] == "cryptojs"
    encoded_iv, encoded_ciphertext = str(request["secret"]).split("|", 1)
    assert bytes.fromhex(encoded_iv) == b"I" * 16
    encryption_key = hashlib.pbkdf2_hmac("sha256", b"pairing-key", b"hayu.2.0", 1000, dklen=32)
    plaintext = AES.new(encryption_key, AES.MODE_CBC, b"I" * 16).decrypt(base64.b64decode(encoded_ciphertext))
    assert unpad(plaintext, AES.block_size) == b"paired-device|1700000000000"


PROVIDER_NOW = 1_800_000_000
PIN_EXPIRY_MS = 1_800_000_300_000
PAIRING_DEVICE_ID = "11111111-2222-3333-4444-555555555555"
PAIRING_POLL_URL = "https://api.example/device/pairing?platform=androidtv&did=paired-device"


class FakeClock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, host_now: float, *, sleep_overshoot: float = 0) -> None:
        self.host_now = host_now
        self.ticks = 0.0
        monkeypatch.setattr(pairing_module.time, "time", lambda: self.host_now + self.ticks)
        monkeypatch.setattr(pairing_module.time, "monotonic", lambda: self.ticks)
        monkeypatch.setattr(pairing_module.time, "sleep", lambda seconds: self.advance(seconds + sleep_overshoot))

    def advance(self, seconds: float) -> None:
        self.ticks += seconds


def start_pairing(clock: FakeClock, *, payload: dict[str, object], headers: dict[str, str]) -> DevicePairing:
    register_url = "https://api.example/device/register"
    pairing = DevicePairing(
        FakeSession({("POST", register_url): FakeResponse(payload, headers=headers)}),
        register_url,
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )
    pairing.start()
    return pairing


def make_pairing_service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pin_expiry_ms: int) -> HAYU:
    service = make_service(
        {
            ("POST", f"https://api.example/device/{PAIRING_DEVICE_ID}?platform=androidtv"): FakeResponse(
                {"did": "paired-device", "pin": "ABC123", "pinExpiry": pin_expiry_ms},
                headers={"Date": formatdate(PROVIDER_NOW, usegmt=True)},
            ),
        }
    )
    service.config["session_file"] = str(tmp_path / "hayu-session.json")
    service.log = logging.getLogger("HAYU")
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(PAIRING_DEVICE_ID))
    return service


@pytest.mark.parametrize(
    ("host_now", "pin_expiry_ms", "clock_offset", "expires_at", "remaining"),
    [
        (PROVIDER_NOW + 60, PIN_EXPIRY_MS, -60, 1_800_000_360, 300),
        (PROVIDER_NOW - 60, PIN_EXPIRY_MS, 60, 1_800_000_240, 300),
        (PROVIDER_NOW, PIN_EXPIRY_MS, 0, 1_800_000_300, 300),
        (PROVIDER_NOW - 60, (PROVIDER_NOW - 30) * 1000, 60, 1_799_999_910, 0),
    ],
    ids=["host-ahead", "host-behind", "no-skew", "host-behind-provider-expired"],
)
def test_pairing_deadline_follows_the_provider_clock(
    monkeypatch: pytest.MonkeyPatch,
    host_now: int,
    pin_expiry_ms: int,
    clock_offset: int,
    expires_at: int,
    remaining: int,
) -> None:
    pairing = start_pairing(
        FakeClock(monkeypatch, host_now),
        payload={"did": "paired-device", "pin": "ABC123", "pinExpiry": pin_expiry_ms},
        headers={"Date": formatdate(PROVIDER_NOW, usegmt=True)},
    )

    assert (pairing.clock_offset, pairing.expires_at, pairing.remaining()) == (clock_offset, expires_at, remaining)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Date": "not a date"},
        {"Date": "Fri, 15 Jan 2027 08:00:00 -0000"},
        {"Date": formatdate(PROVIDER_NOW + 60 + 301, usegmt=True)},
        {"Date": formatdate(PROVIDER_NOW + 60 - 301, usegmt=True)},
    ],
    ids=["missing", "unparseable", "no-zone", "far-ahead", "far-behind"],
)
def test_pairing_deadline_uses_the_host_clock_without_a_usable_date_header(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    pairing = start_pairing(
        FakeClock(monkeypatch, PROVIDER_NOW + 60),
        payload={"did": "paired-device", "pin": "ABC123", "pinExpiry": PIN_EXPIRY_MS},
        headers=headers,
    )

    assert (pairing.clock_offset, pairing.expires_at, pairing.remaining()) == (0, 1_800_000_300, 240)


@pytest.mark.parametrize(
    "pin_expiry",
    [
        None,
        "1800000300000",
        True,
        1.8000003e12,
        0,
        -1,
        (PROVIDER_NOW + 1_900) * 1000,
        (PROVIDER_NOW + 10 * 365 * 86_400) * 1000,
        10**400,
        PROVIDER_NOW + 300,
    ],
    ids=[
        "missing",
        "string",
        "bool",
        "float",
        "zero",
        "negative",
        "past-the-lock-wait",
        "years-away",
        "oversized",
        "seconds-not-milliseconds",
    ],
)
def test_pairing_keeps_the_fixed_wait_without_a_valid_pin_expiry(
    monkeypatch: pytest.MonkeyPatch, pin_expiry: object
) -> None:
    payload: dict[str, object] = {"did": "paired-device", "pin": "ABC123"}
    if pin_expiry is not None:
        payload["pinExpiry"] = pin_expiry
    pairing = start_pairing(
        FakeClock(monkeypatch, PROVIDER_NOW),
        payload=payload,
        headers={"Date": formatdate(PROVIDER_NOW, usegmt=True)},
    )

    assert (pairing.expires_at, pairing.remaining()) == (None, 600)


def test_pairing_with_an_already_expired_code_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    pairing = start_pairing(
        FakeClock(monkeypatch, PROVIDER_NOW + 400),
        payload={"did": "paired-device", "pin": "ABC123", "pinExpiry": PIN_EXPIRY_MS},
        headers={"Date": formatdate(PROVIDER_NOW + 400, usegmt=True)},
    )

    assert (pairing.expires_at, pairing.remaining()) == (1_800_000_300, 0)


def test_pairing_poll_rejects_a_key_that_arrives_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(monkeypatch, PROVIDER_NOW)
    pairing = start_pairing(
        clock,
        payload={"did": "paired-device", "pin": "ABC123", "pinExpiry": PIN_EXPIRY_MS},
        headers={"Date": formatdate(PROVIDER_NOW, usegmt=True)},
    )
    clock.advance(295)

    def late_key(_url: str, **_kwargs: object) -> FakeResponse:
        clock.advance(6)
        return FakeResponse({"did": "paired-device", "key": "pairing-key"})

    monkeypatch.setattr(pairing.session, "get", late_key)

    assert pairing.poll() is None


def test_interactive_pairing_waits_until_the_provider_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = make_pairing_service(monkeypatch, tmp_path, PIN_EXPIRY_MS)
    service.session.responses[("GET", PAIRING_POLL_URL)] = {"did": "paired-device", "key": "pairing-key"}
    service.session.responses[("POST", "https://api.example/device/auth?platform=androidtv")] = {
        "token": "paired-playback-token",
        "expire": 4_102_444_800,
    }
    waits: list[tuple[object, object]] = []

    def approve(_message: str, check: Callable[[], object], **kwargs: object) -> object:
        waits.append((kwargs.get("timeout"), kwargs.get("interval")))
        return check()

    FakeClock(monkeypatch, PROVIDER_NOW + 60)
    monkeypatch.setattr(service, "wait_for_approval", approve)

    service._pair_interactively()

    assert waits == [(300, 5)]


def test_authenticate_times_out_an_expired_code_without_polling_or_showing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = make_pairing_service(monkeypatch, tmp_path, (PROVIDER_NOW - 30) * 1000)
    service.session.responses[("GET", PAIRING_POLL_URL)] = FakeResponse({}, status_code=404)
    bridge = InputBridge()
    notices: list[object] = []
    monkeypatch.setattr(bridge, "set_approval", notices.append)
    service._input_bridge = bridge
    observations: list[AuthenticationObservation] = []
    service.observe_authentication = observations.append
    FakeClock(monkeypatch, PROVIDER_NOW - 60)

    with pytest.raises(TimeoutError, match=r"^No approval within 0s$"):
        service.authenticate()

    assert observations[-1] == AuthenticationObservation(AuthenticationState.TIMED_OUT, method="pairing")
    assert [method for method, _url, _kwargs in service.session.calls] == ["POST"]
    assert notices == []


def test_authenticate_stops_polling_at_the_provider_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = make_pairing_service(monkeypatch, tmp_path, PIN_EXPIRY_MS)
    observations: list[AuthenticationObservation] = []
    service.observe_authentication = observations.append
    clock = FakeClock(monkeypatch, PROVIDER_NOW - 60, sleep_overshoot=2)
    polls: list[tuple[float, object]] = []

    def pending(_url: str, **kwargs: object) -> FakeResponse:
        polls.append((clock.ticks, kwargs.get("timeout")))
        return FakeResponse({}, status_code=404)

    monkeypatch.setattr(service.session, "get", pending)
    monkeypatch.setattr("downstream.downloader.core.service.show_approval", lambda _approval: None)

    with pytest.raises(TimeoutError, match=r"^No approval within 300s$"):
        service.authenticate()

    assert polls == [(7 * poll, 10) for poll in range(42)] + [(294, 6)]
    assert observations[-1] == AuthenticationObservation(AuthenticationState.TIMED_OUT, method="pairing")


def test_pairing_poll_treats_hayus_not_ready_response_as_pending() -> None:
    pairing = DevicePairing(
        FakeSession(
            {
                ("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): FakeResponse(
                    {"did": "paired-device", "key": 0.0, "keyToString": ""}, status_code=404
                )
            }
        ),
        "https://api.example/device/register",
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )
    pairing.did = "paired-device"

    assert pairing.poll() is None


def test_pairing_poll_passes_a_bounded_request_timeout() -> None:
    session = FakeSession(
        {
            ("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): FakeResponse(
                {"did": "paired-device", "key": "pairing-key"}
            )
        }
    )
    pairing = DevicePairing(
        session,
        "https://api.example/device/register",
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )
    pairing.did = "paired-device"

    assert pairing.poll() == {"did": "paired-device", "key": "pairing-key"}
    assert session.calls[0][2]["timeout"] == POLL_TIMEOUT_SECONDS
    assert session.calls[0][2].get("allow_redirects") is False


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 502, 503, 504])
def test_pairing_poll_keeps_waiting_on_transient_statuses(status_code: int) -> None:
    pairing = DevicePairing(
        FakeSession(
            {
                ("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): FakeResponse(
                    {}, status_code=status_code
                )
            }
        ),
        "https://api.example/device/register",
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )
    pairing.did = "paired-device"

    assert pairing.poll() is None


@pytest.mark.parametrize(
    "error",
    [requests.Timeout("slow"), requests.ConnectionError("dropped")],
    ids=["timeout", "connection"],
)
def test_pairing_poll_keeps_waiting_on_transient_transport_errors(error: requests.RequestException) -> None:
    pairing = DevicePairing(
        FakeSession({("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): error}),
        "https://api.example/device/register",
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )
    pairing.did = "paired-device"

    assert pairing.poll() is None


@pytest.mark.parametrize(
    "error_type",
    [requests.exceptions.SSLError, requests.exceptions.ProxyError],
    ids=["tls", "proxy"],
)
def test_pairing_poll_stops_on_tls_and_proxy_errors_without_leaking_url(
    error_type: type[requests.RequestException],
) -> None:
    poll_url = "https://api.example/device/pairing?platform=androidtv&did=secret-device-id"
    pairing = DevicePairing(
        FakeSession({("GET", poll_url): error_type(f"failed for {poll_url}")}),
        "https://api.example/device/register",
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )
    pairing.did = "secret-device-id"

    with pytest.raises(ProviderTransportError, match="Hayu pairing status failed") as raised:
        pairing.poll()

    message = str(raised.value)
    assert error_type.__name__ in message
    assert "secret-device-id" not in message
    assert "api.example" not in message
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


def test_paired_authorization_identifies_a_removed_device() -> None:
    session = FakeSession(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): PairingDeniedResponse(),
        }
    )

    with pytest.raises(PairingDeniedError, match="rejected the stored device pairing"):
        authorize_paired_device(
            session,
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
            now=1_700_000_000,
            iv=b"I" * 16,
        )


def test_paired_authorization_identifies_an_evicted_device_404() -> None:
    adapter = StubHTTPAdapter()
    adapter.add(
        "POST",
        "https://api.example/device/auth?platform=androidtv",
        make_response(
            {
                "success": False,
                "isException": True,
                "message": "Device guid not found",
                "errorCode": "5003_0030_0001",
                "statusCode": 404,
            },
            status_code=404,
        ),
    )

    with pytest.raises(PairingDeniedError, match="rejected the stored device pairing"):
        authorize_paired_device(
            adapter.session(),
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
            now=1_700_000_000,
            iv=b"I" * 16,
        )


def test_authenticate_repairs_after_an_evicted_device_404(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    device_id = "11111111-2222-3333-4444-555555555555"
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "expired-device", "key": "old-pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)

    evicted_payload = {
        "success": False,
        "errorCode": "5003_0030_0001",
        "message": "Device guid not found",
    }
    adapter = StubHTTPAdapter()
    adapter.add(
        "POST",
        "https://api.example/device/auth?platform=androidtv",
        make_response(evicted_payload, status_code=404),
        make_response(evicted_payload, status_code=404),
        make_response({"token": "fresh-playback-token", "expire": 4_102_444_800}),
    )
    adapter.add(
        "POST",
        f"https://api.example/device/{device_id}?platform=androidtv",
        {"did": "fresh-device", "pin": "NEW123", "pinExpiry": 4_102_444_800_000},
    )
    adapter.add(
        "GET",
        "https://api.example/device/pairing?platform=androidtv&did=fresh-device",
        {"did": "fresh-device", "pin": "NEW123", "key": "fresh-pairing-key"},
    )

    service = make_service()
    service.session = adapter.session()
    service.config["session_file"] = str(session_file)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(device_id))
    monkeypatch.setattr(service, "wait_for_approval", lambda _message, check, **_kwargs: check())

    service.authenticate()

    assert service._mpx_token == "fresh-playback-token"
    assert not service._paired_state_denied
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "did": "fresh-device",
        "key": "fresh-pairing-key",
    }
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "repairing",
        "authenticated",
    ]
    assert [(call.method, call.url) for call in adapter.calls] == [
        ("POST", "https://api.example/device/auth?platform=androidtv"),
        ("POST", "https://api.example/device/auth?platform=androidtv"),
        ("POST", f"https://api.example/device/{device_id}?platform=androidtv"),
        ("GET", "https://api.example/device/pairing?platform=androidtv&did=fresh-device"),
        ("POST", "https://api.example/device/auth?platform=androidtv"),
    ]


@pytest.mark.parametrize(
    ("status_code", "payload", "headers"),
    [
        (404, {"success": False, "errorCode": "5003_9999_9999", "message": "Other error"}, None),
        (404, {"errorCode": "5003_0000_0003"}, None),
        (404, b"<html><body>404 Not Found</body></html>", {"Content-Type": "text/html"}),
        (404, b"", None),
        (404, ["not found"], None),
        (400, {"errorCode": "5003_0030_0001"}, None),
        (400, b"<html><body>400 Bad Request</body></html>", {"Content-Type": "text/html"}),
        (400, ["bad request"], None),
    ],
    ids=[
        "404-different-error-code",
        "404-with-400-error-code",
        "404-html-body",
        "404-empty-body",
        "404-non-object-json",
        "400-with-404-error-code",
        "400-html-body",
        "400-non-object-json",
    ],
)
def test_paired_authorization_leaves_non_denial_400_and_404_responses_as_http_errors(
    status_code: int,
    payload: object,
    headers: dict[str, str] | None,
) -> None:
    adapter = StubHTTPAdapter()
    adapter.add(
        "POST",
        "https://api.example/device/auth?platform=androidtv",
        make_response(payload, status_code=status_code, headers=headers),
    )

    with pytest.raises(HTTPError, match=f"Hayu pairing renewal failed with HTTP {status_code}"):
        authorize_paired_device(
            adapter.session(),
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
            now=1_700_000_000,
            iv=b"I" * 16,
        )


@pytest.mark.parametrize("status_code", [401, 403])
def test_paired_authorization_treats_unauthorized_and_forbidden_as_a_revoked_device(status_code: int) -> None:
    session = FakeSession(
        {("POST", "https://api.example/device/auth?platform=androidtv"): StatusResponse({}, status_code=status_code)}
    )

    with pytest.raises(PairingDeniedError, match="rejected the stored device pairing"):
        authorize_paired_device(
            session,
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
            now=1_700_000_000,
            iv=b"I" * 16,
        )


def test_paired_authorization_leaves_other_http_errors_alone() -> None:
    session = FakeSession(
        {("POST", "https://api.example/device/auth?platform=androidtv"): StatusResponse({}, status_code=500)}
    )

    with pytest.raises(ProviderUnavailableError, match="HTTP 500"):
        authorize_paired_device(
            session,
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
            now=1_700_000_000,
            iv=b"I" * 16,
        )


def test_paired_authorization_treats_an_unsuccessful_payload_as_a_revoked_device() -> None:
    session = FakeSession({("POST", "https://api.example/device/auth?platform=androidtv"): {"success": False}})

    with pytest.raises(PairingDeniedError, match="rejected the stored device pairing"):
        authorize_paired_device(
            session,
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
            now=1_700_000_000,
            iv=b"I" * 16,
        )


def test_authenticate_exchanges_gigya_jwt_for_an_mpx_token() -> None:
    token = jwt()
    service = make_service(
        {
            ("POST", "https://idp.example/accounts.getJWT"): {
                "id_token": token,
                "statusCode": 200,
            },
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "mpx-token",
                "duration": 3600.0,
            },
        }
    )

    # The real glt cookie is percent-encoded and ends with a |UUID= suffix; the web SDK
    # decodes the value and strips the suffix before posting it as login_token.
    service.authenticate(cookies=glt_cookie_jar("st2.s.a%2Fb%3D%3D%7CUUID%3Dcafef00d"))

    assert service._mpx_token == "mpx-token"
    jwt_call = next(call for call in service.session.calls if call[1].endswith("/accounts.getJWT"))
    assert jwt_call[0] == "POST"
    assert jwt_call[2]["data"] == {
        "APIKey": API_KEY,
        "login_token": "st2.s.a/b==",
        "expiration": 86400,
        "fields": "firstName,lastName,loginProvider,data.country",
    }
    post_call = next(call for call in service.session.calls if "/user/authorize" in call[1])
    assert post_call[2]["headers"] == {"Authorization": f"Bearer {token}"}


def test_authenticate_reuses_cached_tokens_for_the_same_cookie() -> None:
    service = make_service(
        {
            ("POST", "https://idp.example/accounts.getJWT"): {"id_token": jwt(), "statusCode": 200},
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "mpx-token",
                "duration": 3600,
            },
        }
    )
    service.authenticate(cookies=glt_cookie_jar())

    service.authenticate(cookies=glt_cookie_jar())

    assert len(service.session.calls) == 2


def test_authenticate_with_a_new_cookie_drops_the_old_account_tokens() -> None:
    responses = {
        ("POST", "https://idp.example/accounts.getJWT"): {"id_token": jwt(), "statusCode": 200},
        ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
            "token": "mpx-token-b",
            "duration": 3600,
        },
    }
    service = make_service(responses)
    service._glt = "old-glt-token"
    service._jwt = jwt()
    service._jwt_exp = 4_102_444_800
    service._mpx_token = "mpx-token-a"
    service._mpx_exp = float("inf")

    service.authenticate(cookies=glt_cookie_jar("new-glt-token"))

    assert service._mpx_token == "mpx-token-b"
    jwt_call = next(call for call in service.session.calls if call[1].endswith("/accounts.getJWT"))
    assert jwt_call[2]["data"]["login_token"] == "new-glt-token"


def test_get_titles_maps_a_show_to_every_season_episode() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): show_payload(),
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 0, "All Hands on Deck"),
                season_item("30034472283", 1, "It's Not Easy Being Green"),
                season_item("30034472284", 2, "Trailer", subtype="fftus", is_trailer=True),
            ),
            ("GET", "https://api.example/content/season/29542952260?portabilityEcho=true&platform=web"): {
                "type": "season",
                "seasonId": "29542952260",
                "items": [
                    {
                        **season_item("30034472290", 1, "New Season"),
                        "tvSeasonNumber": 2,
                    }
                ],
            },
        }
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 3
    first = titles[0]
    assert first.id == "30034472282"
    assert first.title == "Below Deck"
    assert first.season == 1
    assert first.number == 0
    assert first.name == "All Hands on Deck"
    assert first.language is None
    assert first.data["media_url"] == "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"
    assert first.data["language_inferred"] is False
    assert titles[2].season == 2
    assert service.session.calls[0][2]["timeout"] == 30


@pytest.mark.parametrize("has_seasons", [False, True], ids=["no-seasons", "only-trailers"])
def test_get_titles_raises_for_a_show_with_no_episodes(has_seasons: bool) -> None:
    # #475: an empty listing read as "no titles", so the scheduler skipped the show without an error.
    payload = show_payload()
    payload["seasons"] = payload["seasons"][:1] if has_seasons else []
    service = make_service(
        {
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): payload,
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472284", 2, "Trailer", subtype="fftus", is_trailer=True)
            ),
        }
    )

    with pytest.raises(ValueError, match="no episodes for Below Deck"):
        service.get_titles()


def test_get_titles_episode_url_lists_the_whole_show() -> None:
    service = make_service(
        {
            (
                "GET",
                "https://api.example/content/episode/30034472282?portabilityEcho=true&platform=web",
            ): episode_payload(),
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): show_payload(),
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 0, "All Hands on Deck"),
                season_item("30034472283", 1, "It's Not Easy Being Green"),
            ),
            ("GET", "https://api.example/content/season/29542952260?portabilityEcho=true&platform=web"): {
                "type": "season",
                "seasonId": "29542952260",
                "items": [{**season_item("30034472290", 1, "New Season"), "tvSeasonNumber": 2}],
            },
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(episode.season, episode.number) for episode in titles] == [(1, 0), (1, 1), (2, 1)]
    assert all(episode.title == "Below Deck" for episode in titles)


def test_get_titles_season_url_uses_the_episode_show_title() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472284", 0, "Trailer", subtype="fftus", is_trailer=True),
                season_item("30034472282", 1, "It's Not Easy Being Green"),
            ),
            (
                "GET",
                "https://api.example/content/episode/30034472282?portabilityEcho=true&platform=web",
            ): episode_payload(),
            (
                "GET",
                "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web",
            ): show_payload(),
        },
        title="https://www.hayu.com/show/season/60663336200",
        content_type="season",
        content_id="60663336200",
    )

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].title == "Below Deck"


def test_get_titles_uses_the_availability_language_for_the_episodes() -> None:
    payload = show_payload()
    payload["header"]["show"]["availability"] = ["en-AU", "en-GB"]
    service = make_service(
        {
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): payload,
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 0, "All Hands on Deck")
            ),
            (
                "GET",
                "https://api.example/content/season/29542952260?portabilityEcho=true&platform=web",
            ): season_payload(),
        }
    )

    titles = service.get_titles()

    assert {episode.language for episode in titles} == {Language.get("en")}
    assert all(episode.data["language_inferred"] is True for episode in titles)


def test_get_titles_leaves_the_language_unknown_when_availability_disagrees() -> None:
    payload = show_payload()
    payload["header"]["show"]["availability"] = ["en-AU", "es-ES"]
    service = make_service(
        {
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): payload,
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 0, "All Hands on Deck")
            ),
            (
                "GET",
                "https://api.example/content/season/29542952260?portabilityEcho=true&platform=web",
            ): season_payload(),
        }
    )

    titles = service.get_titles()

    assert {episode.language for episode in titles} == {None}


def test_get_titles_season_url_reads_the_availability_language() -> None:
    payload = show_payload()
    payload["header"]["show"]["availability"] = ["en-AU"]
    service = make_service(
        {
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 1, "It's Not Easy Being Green"),
            ),
            (
                "GET",
                "https://api.example/content/episode/30034472282?portabilityEcho=true&platform=web",
            ): episode_payload(),
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): payload,
        },
        title="https://www.hayu.com/show/season/60663336200",
        content_type="season",
        content_id="60663336200",
    )

    titles = service.get_titles()

    assert titles[0].language == Language.get("en")


def test_get_titles_season_url_survives_a_failed_show_page() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 1, "It's Not Easy Being Green"),
            ),
            (
                "GET",
                "https://api.example/content/episode/30034472282?portabilityEcho=true&platform=web",
            ): episode_payload(),
            (
                "GET",
                "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web",
            ): FakeResponse({}, status_code=503),
        },
        title="https://www.hayu.com/show/season/60663336200",
        content_type="season",
        content_id="60663336200",
    )

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].language is None


def test_get_titles_raises_the_api_error_message() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/page/show/1?portabilityEcho=true&platform=web"): {
                "success": False,
                "isException": True,
                "message": "The show is not available",
                "errorCode": "5076",
                "statusCode": 404,
            }
        },
        title="https://www.hayu.com/show/1",
        content_id="1",
    )

    with pytest.raises(ValueError, match="The show is not available"):
        service.get_titles()


def test_get_tracks_resolves_the_smil_and_stamps_the_release_pid() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = type(
        "FakeManifest",
        (),
        {
            "to_tracks": lambda self, language: [
                type("FakeVideo", (), {"data": {}, "drm": None})(),
                type("FakeAudio", (), {"data": {}, "drm": None})(),
            ]
        },
    )()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    from_url.assert_called_once_with(url="https://manifest.example/below-deck/manifest.mpd", session=service.session)
    assert all(track.data["hayu_release_pid"] == "pQrStUvWxYz1" for track in tracks)
    # A SMIL without a concurrency lock in its head has nothing to release.
    assert [method for method, _url, _kwargs in service.session.calls] == ["GET"]


LOCKED_SMIL_URL = (
    "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
    "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
)
CONCURRENCY_URL = "https://concurrency.delivery.theplatform.eu/concurrency"
UNLOCK_URL = f"{CONCURRENCY_URL}/web/Concurrency/unlock"


def locked_smil(body: bytes, **overrides: str | None) -> bytes:
    lock = {
        "concurrencyServiceUrl": CONCURRENCY_URL,
        "lockId": "fake-lock-id",
        "lockSequenceToken": "fake-sequence-token",
        "lock": "fake-encrypted-lock",
    } | overrides
    meta = "".join(f'<meta name="{name}" content="{value}"/>' for name, value in lock.items() if value is not None)
    return body.replace(b"<body>", f"<head>{meta}</head><body>".encode(), 1)


def locked_playback(
    monkeypatch: pytest.MonkeyPatch,
    smil: bytes,
    unlock: object | None = None,
) -> tuple[HAYU, StubHTTPAdapter, object, object]:
    responses: dict[tuple[str, str], object] = {("GET", LOCKED_SMIL_URL): smil}
    if unlock is not None:
        responses[("POST", UNLOCK_URL)] = unlock
    adapter = StubHTTPAdapter(responses)
    adapter.patch_http_adapter(monkeypatch)
    service = make_authenticated_service(
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    service.session = adapter.session()
    manifest = type(
        "FakeManifest",
        (),
        {"to_tracks": lambda self, language: [type("FakeVideo", (), {"data": {}, "drm": None})()]},
    )()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()
    return service, adapter, manifest, title


def unlock_calls(adapter: StubHTTPAdapter) -> list[RecordedRequest]:
    return [call for call in adapter.calls if call.method == "POST"]


def test_get_tracks_releases_the_concurrency_lock_from_the_smil_head(monkeypatch: pytest.MonkeyPatch) -> None:
    service, adapter, manifest, title = locked_playback(
        monkeypatch, locked_smil(smil_payload()), {"unlockResponse": {}}
    )
    allow_redirects_flags: list[object] = []
    real_post = requests.Session.post

    def record_post(session: requests.Session, url: str, *args: object, **kwargs: object) -> requests.Response:
        allow_redirects_flags.append(kwargs.get("allow_redirects"))
        return real_post(session, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "post", record_post)

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert all(track.data["hayu_release_pid"] == "pQrStUvWxYz1" for track in tracks)
    assert (adapter.calls[-1].method, adapter.calls[-1].url) == ("POST", UNLOCK_URL)
    [unlock] = unlock_calls(adapter)
    assert isinstance(unlock.body, str)
    data = dict(parse_qsl(unlock.body))
    assert uuid.UUID(data.pop("_clientId"))
    assert data == {
        "schema": "1.0",
        "form": "json",
        "_id": "fake-lock-id",
        "_sequenceToken": "fake-sequence-token",
        "_encryptedLock": "fake-encrypted-lock",
        "token": "mpx-token",
    }
    assert allow_redirects_flags == [False]
    assert unlock.stream is True
    assert unlock.timeout == (2.0, 3.0)


def test_get_tracks_releases_the_concurrency_lock_when_the_smil_body_is_unusable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    smil = locked_smil(smil_payload().replace(b"|pid=pQrStUvWxYz1", b""))
    service, adapter, manifest, title = locked_playback(monkeypatch, smil, {"unlockResponse": {}})

    with pytest.raises(ValueError, match="no releasePid"):
        service.get_tracks(title)

    assert len(unlock_calls(adapter)) == 1


@pytest.mark.parametrize(
    "service_url",
    [
        "http://concurrency.delivery.theplatform.eu/concurrency",
        "https://evil.example/concurrency",
        "https://theplatform.eu.evil.example/concurrency",
        "https://evil.example\\.theplatform.eu/concurrency",
        "https://concurrency.delivery.theplatform.eu/concurrency/../other",
        "https://concurrency.delivery.theplatform.eu/concurrency/%2e%2e/other",
        "https://user:secret@concurrency.delivery.theplatform.eu/concurrency",
        "https://concurrency.delivery.theplatform.eu:8443/concurrency",
        "https://concurrency.delivery.theplatform.eu:notaport/concurrency",
        "https://[invalid/concurrency",
        "https://concurrency.delivery.theplatform.eu/concurrency?next=evil",
        "https://concurrency.delivery.theplatform.eu/concurrency#evil",
    ],
)
def test_get_tracks_never_sends_the_token_to_an_untrusted_concurrency_service(
    service_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, adapter, manifest, title = locked_playback(
        monkeypatch, locked_smil(smil_payload(), concurrencyServiceUrl=service_url)
    )
    caplog.set_level("WARNING", logger="HAYU")

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert all(track.data["hayu_release_pid"] == "pQrStUvWxYz1" for track in tracks)
    assert unlock_calls(adapter) == []
    assert any("concurrency" in record.getMessage() for record in caplog.records if record.name == "HAYU")


@pytest.mark.parametrize(
    "unlock",
    [
        requests.ConnectionError("connection reset while sending mpx-token"),
        make_response({}, status_code=500),
        make_response({}, status_code=307, headers={"Location": "https://evil.example/steal"}),
        {"isException": True, "title": "ConcurrencyLimitViolation", "description": "fake-lock-id"},
    ],
)
def test_get_tracks_warns_and_continues_when_the_concurrency_unlock_fails(
    unlock: object,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, adapter, manifest, title = locked_playback(monkeypatch, locked_smil(smil_payload()), unlock)
    caplog.set_level("WARNING", logger="HAYU")

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert all(track.data["hayu_release_pid"] == "pQrStUvWxYz1" for track in tracks)
    assert len(unlock_calls(adapter)) == 1
    warnings = [record.getMessage() for record in caplog.records if record.name == "HAYU"]
    assert any("concurrency" in warning for warning in warnings)
    for secret in ("mpx-token", "fake-lock-id", "fake-sequence-token", "fake-encrypted-lock"):
        assert secret not in caplog.text


def test_get_tracks_warns_without_unlocking_when_the_lock_metadata_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, adapter, manifest, title = locked_playback(monkeypatch, locked_smil(smil_payload(), lock=None))
    caplog.set_level("WARNING", logger="HAYU")

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert all(track.data["hayu_release_pid"] == "pQrStUvWxYz1" for track in tracks)
    assert unlock_calls(adapter) == []
    assert any("concurrency" in record.getMessage() for record in caplog.records if record.name == "HAYU")


def test_concurrency_unlock_does_not_retry_and_preserves_session_transport_settings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:9999")
    service = make_authenticated_service()
    service.session = HAYU.get_session()
    service.session.headers["User-Agent"] = "hayu-test-agent"
    service.session.proxies["https"] = "http://proxy.internal:8080"
    service.session.trust_env = False
    service.session.verify = "/etc/ssl/custom-ca.pem"
    service.session.cert = "/etc/ssl/client.pem"

    seen: list[dict[str, object]] = []

    def fake_send(
        adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **kwargs: object,
    ) -> requests.Response:
        seen.append(
            {
                "url": request.url,
                "user_agent": request.headers.get("User-Agent"),
                "max_retries": adapter.max_retries.total,
                "proxies": dict(kwargs.get("proxies") or {}),
                "verify": kwargs.get("verify"),
                "cert": kwargs.get("cert"),
                "timeout": kwargs.get("timeout"),
            }
        )
        response = requests.Response()
        response.status_code = 503
        response.url = request.url or ""
        response.raw = io.BytesIO(b"")
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    caplog.set_level("WARNING", logger="HAYU")

    lock = hayu_module._ConcurrencyLock(
        service_url=CONCURRENCY_URL,
        lock_id="fake-lock-id",
        sequence_token="fake-sequence-token",
        encrypted_lock="fake-encrypted-lock",
    )
    service._release_concurrency_lock(lock, "mpx-token")

    assert len(seen) == 1
    assert seen[0] == {
        "url": UNLOCK_URL,
        "user_agent": "hayu-test-agent",
        "max_retries": 0,
        "proxies": {"https": "http://proxy.internal:8080"},
        "verify": "/etc/ssl/custom-ca.pem",
        "cert": "/etc/ssl/client.pem",
        "timeout": (2.0, 3.0),
    }
    assert any("concurrency" in record.getMessage() for record in caplog.records if record.name == "HAYU")


def test_concurrency_unlock_enforces_overall_deadline_on_trickling_response(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import http.server
    import threading
    import time

    first_chunk_sent = threading.Event()
    stop_server_writes = threading.Event()
    handler_done = threading.Event()

    class TrickleHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            body = b'{"unlockResponse":{}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                for idx, chunk in enumerate((body[:5], body[5:10], body[10:15], body[15:])):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if idx == 0:
                        first_chunk_sent.set()
                    if stop_server_writes.wait(0.25):
                        break
            except OSError:
                pass
            finally:
                handler_done.set()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrickleHandler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    original_send = requests.adapters.HTTPAdapter.send

    def send_to_loopback(
        adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **kwargs: object,
    ) -> requests.Response:
        assert request.url == UNLOCK_URL
        request.url = f"http://127.0.0.1:{port}/web/Concurrency/unlock"
        return original_send(adapter, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send_to_loopback)
    monkeypatch.setattr(hayu_module, "_CONCURRENCY_UNLOCK_DEADLINE_SECONDS", 0.3, raising=False)
    caplog.set_level("WARNING", logger="HAYU")

    service = make_authenticated_service()
    service.session = HAYU.get_session()
    lock = hayu_module._ConcurrencyLock(
        service_url=CONCURRENCY_URL,
        lock_id="fake-lock-id",
        sequence_token="fake-sequence-token",
        encrypted_lock="fake-encrypted-lock",
    )

    try:
        started = time.monotonic()
        service._release_concurrency_lock(lock, "mpx-token")
        elapsed = time.monotonic() - started
    finally:
        stop_server_writes.set()
        finished = handler_done.wait(timeout=2.0)
        server.shutdown()
        server.server_close()

    assert first_chunk_sent.is_set()
    assert finished
    assert 0.25 <= elapsed < 0.55
    assert [record.getMessage() for record in caplog.records if record.name == "HAYU"] == [
        "Hayu playback concurrency lock release timed out; the next playback may be refused"
    ]


def test_concurrency_unlock_does_not_read_redirect_response_body(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    body_read = False

    class UnreadableBody(io.BytesIO):
        def read(self, *_args: object, **_kwargs: object) -> bytes:
            nonlocal body_read
            body_read = True
            raise AssertionError("redirect response body must not be read")

    def fake_send(
        _adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **_kwargs: object,
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = 307
        response.url = request.url or ""
        response.headers["Location"] = "https://evil.example/steal"
        response.raw = UnreadableBody(b"redirect-body")
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    caplog.set_level("WARNING", logger="HAYU")

    service = make_authenticated_service()
    service.session = HAYU.get_session()
    lock = hayu_module._ConcurrencyLock(
        service_url=CONCURRENCY_URL,
        lock_id="fake-lock-id",
        sequence_token="fake-sequence-token",
        encrypted_lock="fake-encrypted-lock",
    )
    service._release_concurrency_lock(lock, "mpx-token")

    assert not body_read
    assert [record.getMessage() for record in caplog.records if record.name == "HAYU"] == [
        "Hayu playback concurrency lock release was redirected; the stream lock was not released"
    ]


def test_concurrency_unlock_streams_successful_real_session_response(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = b'{"unlockResponse":{}}'
    bytes_read = 0

    class TrackingBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            nonlocal bytes_read
            chunk = super().read(size)
            bytes_read += len(chunk)
            return chunk

    body = TrackingBody(payload)
    sent = 0

    def fake_send(
        _adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **_kwargs: object,
    ) -> requests.Response:
        nonlocal sent
        sent += 1
        response = requests.Response()
        response.status_code = 200
        response.url = request.url or ""
        response.raw = body
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    caplog.set_level("WARNING", logger="HAYU")

    service = make_authenticated_service()
    service.session = HAYU.get_session()
    lock = hayu_module._ConcurrencyLock(
        service_url=CONCURRENCY_URL,
        lock_id="fake-lock-id",
        sequence_token="fake-sequence-token",
        encrypted_lock="fake-encrypted-lock",
    )
    service._release_concurrency_lock(lock, "mpx-token")

    assert sent == 1
    assert bytes_read == len(payload)
    assert [record.getMessage() for record in caplog.records if record.name == "HAYU"] == []


def test_concurrency_unlock_stops_reading_oversized_response(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bytes_read = 0

    class OversizedBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            nonlocal bytes_read
            chunk = super().read(size)
            bytes_read += len(chunk)
            return chunk

    total_size = hayu_module._CONCURRENCY_UNLOCK_MAX_BYTES * 4

    def fake_send(
        _adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **_kwargs: object,
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.url = request.url or ""
        response.raw = OversizedBody(b"x" * total_size)
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    caplog.set_level("WARNING", logger="HAYU")

    service = make_authenticated_service()
    service.session = HAYU.get_session()
    lock = hayu_module._ConcurrencyLock(
        service_url=CONCURRENCY_URL,
        lock_id="fake-lock-id",
        sequence_token="fake-sequence-token",
        encrypted_lock="fake-encrypted-lock",
    )
    service._release_concurrency_lock(lock, "mpx-token")

    assert bytes_read <= hayu_module._CONCURRENCY_UNLOCK_MAX_BYTES + 4096
    assert bytes_read < total_size
    assert [record.getMessage() for record in caplog.records if record.name == "HAYU"] == [
        "Hayu playback concurrency lock release failed; the next playback may be refused"
    ]


def test_concurrency_unlock_caps_outstanding_workers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import threading

    started = threading.Event()
    release_first = threading.Event()
    send_calls = 0

    def fake_send(
        _adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **_kwargs: object,
    ) -> requests.Response:
        nonlocal send_calls
        send_calls += 1
        started.set()
        release_first.wait(timeout=2.0)
        response = requests.Response()
        response.status_code = 200
        response.url = request.url or ""
        response.raw = io.BytesIO(b'{"unlockResponse":{}}')
        return response

    slot = threading.BoundedSemaphore(1)
    monkeypatch.setattr(hayu_module, "_CONCURRENCY_UNLOCK_WORKERS", slot, raising=False)
    monkeypatch.setattr(hayu_module, "_CONCURRENCY_UNLOCK_DEADLINE_SECONDS", 0.1)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    caplog.set_level("WARNING", logger="HAYU")

    service = make_authenticated_service()
    service.session = HAYU.get_session()
    lock = hayu_module._ConcurrencyLock(
        service_url=CONCURRENCY_URL,
        lock_id="fake-lock-id",
        sequence_token="fake-sequence-token",
        encrypted_lock="fake-encrypted-lock",
    )

    try:
        service._release_concurrency_lock(lock, "mpx-token")
        assert started.wait(timeout=1.0)
        service._release_concurrency_lock(lock, "mpx-token")
    finally:
        release_first.set()
        assert slot.acquire(timeout=2.0)
        slot.release()

    assert send_calls == 1
    assert [record.getMessage() for record in caplog.records if record.name == "HAYU"] == [
        "Hayu playback concurrency lock release timed out; the next playback may be refused",
        "Hayu playback concurrency lock release skipped; an earlier unlock is still running",
    ]


@pytest.mark.parametrize(
    (
        "title_language",
        "manifest_language",
        "expected_language",
        "requested_language",
        "is_original",
        "selects",
    ),
    [
        (None, "unk", "unk", "en", False, False),
        ("en", "unk", "en", "en", True, True),
        ("es", "unk", "es", "es", True, True),
        ("en", "fr", "fr", "fr", False, True),
        (None, "fr", "fr", "fr", False, True),
    ],
)
def test_get_tracks_applies_language_precedence(
    title_language: str | None,
    manifest_language: str,
    expected_language: str,
    requested_language: str,
    is_original: bool,
    selects: bool,
) -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = type(
        "FakeManifest",
        (),
        {
            "to_tracks": lambda self, language: Tracks(
                Audio(
                    id_="audio-1",
                    url="https://manifest.example/audio.mp4",
                    language=manifest_language,
                    codec=Audio.Codec.AAC,
                    channels=2.0,
                )
            )
        },
    )()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": Language.get(title_language) if title_language else None,
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert tracks.audio[0].language == Language.get(expected_language)
    assert tracks.audio[0].is_original_lang is is_original
    assert (Tracks.by_language(tracks.audio, [requested_language]) == tracks.audio) is selects


def test_get_tracks_preserves_unlabelled_representations_with_the_real_dash_parser() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = hayu_module.DASH.from_text(
        """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="video" bandwidth="1000000" codecs="avc1.640028" width="1920" height="1080">
                <BaseURL>video.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="en">
              <Representation id="audio" bandwidth="128000" codecs="mp4a.40.2">
                <BaseURL>audio.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """,
        "https://manifest.example/manifest.mpd",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert str(tracks.videos[0].language) == "unk"
    assert tracks.videos[0].is_original_lang is False
    assert str(tracks.audio[0].language) == "en"
    assert tracks.audio[0].is_original_lang is False


def tiered_manifest(top_key: str) -> object:
    # Live 2026-11-18 shape (The Real Housewives of London S02E11): one AdaptationSet per tier,
    # each tier under its own key.
    def video_set(height: int, width: int, key: str) -> str:
        return (
            f'<AdaptationSet contentType="video" mimeType="video/mp4">'
            f'<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc" cenc:default_KID="{key}"/>'
            f'<Representation id="v{height}" bandwidth="{height * 1000}" codecs="avc1.640028" width="{width}" height="{height}">'
            f"<BaseURL>v{height}.mp4</BaseURL></Representation></AdaptationSet>"
        )

    return hayu_module.DASH.from_text(
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" mediaPresentationDuration="PT10S"><Period>'
        + video_set(1080, 1920, top_key)
        + video_set(720, 1280, "bbebbc45-9e18-477a-8eeb-377c0b381c16")
        + video_set(540, 960, "98cad416-ccef-45ba-abb9-1e7527e76195")
        + "</Period></MPD>",
        "https://manifest.example/manifest.mpd",
    )


def tracks_from(manifest: object) -> object:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    title = type(
        "FakeTitle",
        (),
        {"data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"}, "language": None},
    )()
    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        return service.get_tracks(title)


def test_get_tracks_leaves_out_a_top_tier_under_its_own_key() -> None:
    # Hayu's licence never carries the 1080p tier's own key (CEKNotFound), so that tier is left out.
    tracks = tracks_from(tiered_manifest("b0b652d7-aa64-4f99-8105-0543be018a49"))

    assert sorted(video.height for video in tracks.videos) == [540, 720]


def test_get_tracks_keeps_1080p_when_it_shares_a_licensed_key() -> None:
    # 1080p under the same key as a lower tier is licensed, so it stays.
    tracks = tracks_from(tiered_manifest("bbebbc45-9e18-477a-8eeb-377c0b381c16"))

    assert sorted(video.height for video in tracks.videos) == [540, 720, 1080]


def test_get_tracks_labels_unlabelled_tracks_with_the_title_language() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = hayu_module.DASH.from_text(
        """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="video" bandwidth="1000000" codecs="avc1.640028" width="1920" height="1080">
                <BaseURL>video.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="und">
              <Representation id="audio" bandwidth="128000" codecs="mp4a.40.2">
                <BaseURL>audio.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """,
        "https://manifest.example/manifest.mpd",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": Language.get("en"),
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert Tracks.by_language(tracks.videos, ["en"]) == tracks.videos
    assert Tracks.by_language(tracks.audio, ["en"]) == tracks.audio


def test_get_tracks_relabels_manifest_unknown_languages() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = hayu_module.DASH.from_text(
        """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4" lang="unk">
              <Representation id="video" bandwidth="1000000" codecs="avc1.640028" width="1920" height="1080">
                <BaseURL>video.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="unk">
              <Representation id="audio" bandwidth="128000" codecs="mp4a.40.2">
                <BaseURL>audio.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """,
        "https://manifest.example/manifest.mpd",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": Language.get("en"),
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert Tracks.by_language(tracks.videos, ["en"]) == tracks.videos
    assert Tracks.by_language(tracks.audio, ["en"]) == tracks.audio


def test_get_tracks_leaves_subtitle_languages_alone() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = hayu_module.DASH.from_text(
        """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4" lang="unk">
              <Representation id="video" bandwidth="1000000" codecs="avc1.640028" width="1920" height="1080">
                <BaseURL>video.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="unk">
              <Representation id="audio" bandwidth="128000" codecs="mp4a.40.2">
                <BaseURL>audio.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="text" mimeType="text/vtt" lang="unk">
              <Representation id="subs" bandwidth="1000">
                <BaseURL>subs.vtt</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """,
        "https://manifest.example/manifest.mpd",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": Language.get("en"),
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert str(tracks.subtitles[0].language) == "unk"
    assert tracks.subtitles[0].is_original_lang is False


def test_get_tracks_does_not_mark_an_inferred_language_original() -> None:
    # A cache hit never runs get_titles, so the title itself must carry the
    # provenance; a fresh service instance must still see it.
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = hayu_module.DASH.from_text(
        """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4" lang="unk">
              <Representation id="video" bandwidth="1000000" codecs="avc1.640028" width="1920" height="1080">
                <BaseURL>video.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="unk">
              <Representation id="audio" bandwidth="128000" codecs="mp4a.40.2">
                <BaseURL>audio.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """,
        "https://manifest.example/manifest.mpd",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {
                "media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282",
                "language_inferred": True,
            },
            "language": Language.get("en"),
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert str(tracks.audio[0].language) == "en"
    assert tracks.audio[0].is_original_lang is False


@pytest.mark.parametrize(
    "media_url",
    [
        "http://link.theplatform.eu/s/RDXHfC/media/episode",
        "https://example.invalid/s/RDXHfC/media/episode",
        "https://user:password@link.theplatform.eu/s/RDXHfC/media/episode",
    ],
)
def test_get_tracks_rejects_unsafe_media_url_before_requesting_a_token(media_url: str) -> None:
    service = make_service({})
    title = type("FakeTitle", (), {"data": {"media_url": media_url}, "language": None})()

    with patch.object(service, "mpx_token") as mpx_token:
        with pytest.raises(
            ValueError,
            match="Hayu episode media URL must use HTTPS on link.theplatform.eu",
        ):
            service.get_tracks(title)

    mpx_token.assert_not_called()
    assert service.session.calls == []


def test_get_tracks_sanitizes_token_renewal_failures() -> None:
    service = make_authenticated_service()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/episode"},
            "language": None,
        },
    )()

    with (
        patch.object(service, "mpx_token", side_effect=HTTPError("upstream rejected a private token")),
        pytest.raises(ValueError, match="Hayu playback request failed"),
    ):
        service.get_tracks(title)


def test_get_tracks_sanitizes_token_bearing_request_failures() -> None:
    service = make_authenticated_service()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/episode"},
            "language": None,
        },
    )()

    with patch.object(
        service.session,
        "get",
        return_value=FailingResponse("401 for a playback URL containing mpx-token"),
    ):
        with pytest.raises(ValueError, match="Hayu playback request failed") as error:
            service.get_tracks(title)

    assert "mpx-token" not in str(error.value)
    assert error.value.__cause__ is None


def test_get_tracks_accepts_a_video_element_with_a_title_attribute() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload().replace(b"<video src=", b'<video title="Below Deck" src='),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = type("FakeManifest", (), {"to_tracks": lambda self, language: []})()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest) as from_url:
        service.get_tracks(title)

    from_url.assert_called_once_with(url="https://manifest.example/below-deck/manifest.mpd", session=service.session)


def test_get_tracks_raises_the_smil_error_title() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_error_payload("InvalidAuthToken"),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with pytest.raises(ValueError, match="InvalidAuthToken"):
        service.get_tracks(title)


def test_get_tracks_retries_once_with_cookies_when_paired_playback_is_rejected(tmp_path: Path) -> None:
    session_file = tmp_path / "hayu-session.json"
    paired_state = {"did": "paired-device", "key": "pairing-key"}
    session_file.write_text(json.dumps(paired_state), encoding="utf-8")
    session_file.chmod(0o600)
    paired_url = (
        "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=paired-playback-token"
        "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
    )
    cookie_url = paired_url.replace("paired-playback-token", "cookie-playback-token")
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
            ("GET", paired_url): smil_error_payload("Invalid Token"),
            ("POST", "https://idp.example/accounts.getJWT"): {
                "id_token": jwt(),
                "statusCode": 200,
            },
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "cookie-playback-token",
                "duration": 3600,
            },
            ("GET", cookie_url): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    service.config["session_file"] = str(session_file)
    observations = []
    service.observe_authentication = observations.append  # type: ignore[method-assign]
    service.authenticate(cookies=glt_cookie_jar("browser-login-token"))
    observations.clear()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()
    manifest = type("FakeManifest", (), {"to_tracks": lambda self, language: []})()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        service.get_tracks(title)

    assert service._mpx_token == "cookie-playback-token"
    assert service._paired_state_denied
    assert json.loads(session_file.read_text(encoding="utf-8")) == paired_state
    assert [url for method, url, _kwargs in service.session.calls if method == "GET"] == [paired_url, cookie_url]
    assert [
        (observation.state, observation.method, observation.next_method, observation.failure)
        for observation in observations
    ] == [
        (AuthenticationState.SESSION_REJECTED, "pairing", None, None),
        (
            AuthenticationState.FALLBACK,
            "pairing",
            "cookies",
            AuthenticationFailure.AUTHENTICATION_REJECTED,
        ),
        (AuthenticationState.AUTHENTICATED, "cookies", None, None),
    ]
    assert [observation.to_dict() for observation in observations] == [
        {"state": "session_rejected", "method": "pairing"},
        {
            "state": "fallback",
            "method": "pairing",
            "next_method": "cookies",
            "failure": "authentication_rejected",
        },
        {"state": "authenticated", "method": "cookies"},
    ]


def test_playback_cookie_fallback_completion_survives_a_failed_authorization_request(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    paired_url = (
        "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=paired-playback-token"
        "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
    )
    cookie_url = paired_url.replace("paired-playback-token", "cookie-playback-token")
    authorize_url = "https://api.example/user/authorize?portabilityEcho=true&platform=web"
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
            ("GET", paired_url): smil_error_payload("Invalid Token"),
            ("POST", "https://idp.example/accounts.getJWT"): {
                "id_token": jwt(),
                "statusCode": 200,
            },
            ("POST", authorize_url): FailingResponse("provider unavailable", status_code=503),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    service.config["session_file"] = str(session_file)
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=glt_cookie_jar("browser-login-token"))
    authentication_observations.clear()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()
    manifest = type("FakeManifest", (), {"to_tracks": lambda self, language: []})()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        with pytest.raises(ValueError, match="Hayu playback request failed"):
            service.get_tracks(title)

    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    service.session.responses[("POST", authorize_url)] = {
        "token": "cookie-playback-token",
        "duration": 3600,
    }
    service.session.responses[("GET", cookie_url)] = smil_payload()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        service.get_tracks(title)

    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "cookies"


def test_get_tracks_reports_when_paired_playback_is_rejected_without_cookies(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    paired_state = {"did": "paired-device", "key": "pairing-key"}
    session_file.write_text(json.dumps(paired_state), encoding="utf-8")
    session_file.chmod(0o600)
    paired_url = (
        "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=paired-playback-token"
        "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
    )
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
            ("GET", paired_url): smil_error_payload(),
        }
    )
    service.config["session_file"] = str(session_file)
    service.authenticate()
    service.observe_authentication = authentication_observations.append
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with pytest.raises(ValueError, match="cookie fallback is unavailable"):
        service.get_tracks(title)

    assert service._mpx_token is None
    assert service._paired_state_denied
    assert json.loads(session_file.read_text(encoding="utf-8")) == paired_state
    assert [url for method, url, _kwargs in service.session.calls if method == "GET"] == [paired_url]
    assert [item.state.value for item in authentication_observations] == ["session_rejected"]


def test_cookie_playback_recovery_completes_only_after_later_playback_success(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    paired_url = (
        "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=paired-playback-token"
        "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
    )
    cookie_url = paired_url.replace("paired-playback-token", "cookie-playback-token")
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
            ("GET", paired_url): smil_error_payload("InvalidAuthToken"),
            ("POST", "https://idp.example/accounts.getJWT"): {
                "id_token": jwt(),
                "statusCode": 200,
            },
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "cookie-playback-token",
                "duration": 3600,
            },
            ("GET", cookie_url): smil_error_payload("Invalid Token"),
        }
    )
    service.config["session_file"] = str(session_file)
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=glt_cookie_jar())
    authentication_observations.clear()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with pytest.raises(ValueError, match="pairing and cookie playback authentication were rejected"):
        service.get_tracks(title)

    assert [url for method, url, _kwargs in service.session.calls if method == "GET"] == [paired_url, cookie_url]
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]

    service.session.responses[("GET", cookie_url)] = smil_payload()
    manifest = type("FakeManifest", (), {"to_tracks": lambda self, language: []})()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        service.get_tracks(title)
        service.session.responses[("GET", cookie_url)] = smil_payload()
        service.get_tracks(title)

    assert [item.state.value for item in authentication_observations] == [
        "session_rejected",
        "fallback",
        "authenticated",
    ]
    assert authentication_observations[-1].method == "cookies"
    assert service._auth_lifecycle.pending_recovery_method is None


def test_get_tracks_does_not_fallback_for_unrelated_paired_playback_errors(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "hayu-session.json"
    session_file.write_text(json.dumps({"did": "paired-device", "key": "pairing-key"}), encoding="utf-8")
    session_file.chmod(0o600)
    paired_url = (
        "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=paired-playback-token"
        "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
    )
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
            ("GET", paired_url): smil_error_payload("ConcurrentStreams"),
        }
    )
    service.config["session_file"] = str(session_file)
    service.observe_authentication = authentication_observations.append
    service.authenticate(cookies=glt_cookie_jar())
    authentication_observations.clear()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with pytest.raises(ValueError, match="ConcurrentStreams"):
        service.get_tracks(title)

    assert service._mpx_token == "paired-playback-token"
    assert not service._paired_state_denied
    assert [url for method, url, _kwargs in service.session.calls if method == "GET"] == [paired_url]
    assert authentication_observations == []


def test_cookie_fallback_does_not_reclassify_a_network_failure_as_auth_rejection(
    authentication_observations: list[object],
) -> None:
    paired_url = (
        "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=paired-playback-token"
        "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine"
    )
    service = make_service({("GET", paired_url): smil_error_payload()})
    service._glt = "browser-login-token"
    service._mpx_auth_method = "pairing"
    service.observe_authentication = authentication_observations.append
    calls = 0

    def mpx_token() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "paired-playback-token"
        raise HTTPError("cookie authorization network failure")

    service.mpx_token = mpx_token  # type: ignore[method-assign]
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with pytest.raises(ValueError, match="Hayu playback request failed"):
        service.get_tracks(title)

    assert calls == 2
    assert [item.state.value for item in authentication_observations] == ["session_rejected", "fallback"]


def test_get_widevine_license_posts_the_challenge_and_returns_raw_bytes() -> None:
    service = make_authenticated_service(
        {
            (
                "POST",
                "https://license.example/getRawWidevineLicense?schema=1.0&token=mpx-token"
                "&account=http://account.example/2669535363&releasePid=pQrStUvWxYz1",
            ): b"license-bytes",
        }
    )
    track = type(
        "FakeTrack",
        (),
        {"data": {"hayu_release_pid": "pQrStUvWxYz1"}},
    )()

    license_message = service.get_widevine_license(challenge=b"challenge-bytes", title=None, track=track)

    assert license_message == b"license-bytes"
    assert service.session.calls[0][2]["data"] == b"challenge-bytes"


def test_get_widevine_license_uses_a_current_mpx_token() -> None:
    service = make_authenticated_service()
    fresh_url = service.mpx_template("license_url", auth_token="fresh-token", release_pid="pQrStUvWxYz1")
    service.session.responses[("POST", fresh_url)] = b"license-bytes"
    track = type(
        "FakeTrack",
        (),
        {"data": {"hayu_release_pid": "pQrStUvWxYz1"}},
    )()

    with patch.object(service, "mpx_token", return_value="fresh-token") as mpx_token:
        license_message = service.get_widevine_license(challenge=b"challenge", title=None, track=track)

    assert license_message == b"license-bytes"
    mpx_token.assert_called_once_with()


def test_get_widevine_license_sanitizes_token_bearing_request_failures() -> None:
    service = make_authenticated_service()
    track = type(
        "FakeTrack",
        (),
        {"data": {"hayu_release_pid": "pQrStUvWxYz1"}},
    )()

    with patch.object(
        service.session,
        "post",
        return_value=FailingResponse("401 for a licence URL containing mpx-token"),
    ):
        with pytest.raises(ValueError, match="Hayu licence request failed") as error:
            service.get_widevine_license(challenge=b"challenge", title=None, track=track)

    assert "mpx-token" not in str(error.value)
    assert error.value.__cause__ is None


LICENCE_TRACK = type("FakeTrack", (), {"data": {"hayu_release_pid": "pQrStUvWxYz1"}})()
COOKIE_AUTHORIZE_URL = "https://api.example/user/authorize?portabilityEcho=true&platform=web"


def licence_retry_service(first: object, retry: object) -> tuple[HAYU, list[str]]:
    service = make_authenticated_service()
    service._jwt = jwt()
    service._jwt_exp = 4_102_444_800
    stale_url = service.mpx_template("license_url", auth_token="mpx-token", release_pid="pQrStUvWxYz1")
    fresh_url = service.mpx_template("license_url", auth_token="fresh-token", release_pid="pQrStUvWxYz1")
    service.session.responses.update(
        {
            ("POST", stale_url): first,
            ("POST", COOKIE_AUTHORIZE_URL): {"token": "fresh-token", "duration": 3600},
            ("POST", fresh_url): retry,
        }
    )
    return service, [stale_url, COOKIE_AUTHORIZE_URL, fresh_url]


def test_get_widevine_license_retries_once_with_a_fresh_token_after_401() -> None:
    service, expected_urls = licence_retry_service(StatusResponse(b"", 401), b"license-bytes")

    license_message = service.get_widevine_license(challenge=b"challenge", title=None, track=LICENCE_TRACK)

    assert license_message == b"license-bytes"
    assert [url for _method, url, _kwargs in service.session.calls] == expected_urls
    assert service.session.calls[2][2]["data"] == b"challenge"


def test_get_widevine_license_names_the_status_when_the_fresh_token_is_also_refused(
    assert_scheduler_login_failure: Callable[[BaseException], None],
) -> None:
    service, expected_urls = licence_retry_service(StatusResponse(b"", 403), StatusResponse(b"", 403))

    with pytest.raises(ValueError, match=r"^Hayu licence request failed \(HTTP 403\)$") as error:
        service.get_widevine_license(challenge=b"challenge", title=None, track=LICENCE_TRACK)

    assert [url for _method, url, _kwargs in service.session.calls] == expected_urls
    assert "fresh-token" not in str(error.value)
    assert_scheduler_login_failure(error.value)


def test_get_widevine_license_does_not_keep_a_token_refused_twice() -> None:
    service, expected_urls = licence_retry_service(StatusResponse(b"", 403), StatusResponse(b"", 403))

    with pytest.raises(ValueError):
        service.get_widevine_license(challenge=b"challenge", title=None, track=LICENCE_TRACK)
    assert [url for _method, url, _kwargs in service.session.calls] == expected_urls
    service.session.responses[("POST", COOKIE_AUTHORIZE_URL)] = {"token": "newer-token", "duration": 3600}

    assert service.mpx_token() == "newer-token"


def test_get_widevine_license_names_the_status_when_token_renewal_is_refused(
    assert_scheduler_login_failure: Callable[[BaseException], None],
) -> None:
    service, _ = licence_retry_service(StatusResponse(b"", 401), b"license-bytes")
    service.session.responses[("POST", COOKIE_AUTHORIZE_URL)] = StatusResponse(b"", 401)

    with pytest.raises(ValueError, match=r"^Hayu licence request failed \(HTTP 401\)$") as error:
        service.get_widevine_license(challenge=b"challenge", title=None, track=LICENCE_TRACK)

    assert_scheduler_login_failure(error.value)


def test_get_widevine_license_does_not_retry_a_server_error() -> None:
    service, expected_urls = licence_retry_service(StatusResponse(b"", 500), b"license-bytes")

    with pytest.raises(ValueError, match=r"^Hayu licence request failed$"):
        service.get_widevine_license(challenge=b"challenge", title=None, track=LICENCE_TRACK)

    assert [url for _method, url, _kwargs in service.session.calls] == expected_urls[:1]


def test_search_maps_show_results_anonymously() -> None:
    service = make_service(
        {
            (
                "GET",
                "https://api.example/content/search?q=below%20deck&portabilityEcho=true&platform=web",
            ): search_payload(),
        },
        title="below deck",
        content_type="query",
        content_id="below deck",
    )

    results = list(service.search())

    assert len(results) == 1
    assert isinstance(results[0], SearchResult)
    assert results[0].id == "https://www.hayu.com/show/29518376363"
    assert results[0].title == "Below Deck"
    assert results[0].url == "https://www.hayu.com/show/29518376363"


def test_search_result_id_opens_the_show(monkeypatch: pytest.MonkeyPatch) -> None:
    query = "portabilityEcho=true&platform=web"
    [result] = make_service(
        {("GET", f"https://api.example/content/search?q=below%20deck&{query}"): search_payload()},
        title="below deck",
        content_type="query",
        content_id="below deck",
    ).search()
    monkeypatch.setattr("downstream.services.HAYU.Service.__init__", lambda *_: None)
    opened = HAYU(click.Context(HAYU.cli), result.id)
    show = show_payload()
    show["seasons"] = show["seasons"][:1]
    service = make_service(
        {
            ("GET", f"https://api.example/page/show/29518376363?{query}"): show,
            ("GET", f"https://api.example/content/season/60663336200?{query}"): season_payload(),
        },
        title=opened.title,
        content_type=opened.content_type,
        content_id=opened.content_id,
    )

    titles = service.get_titles()

    assert [title.id for title in titles] == ["30034472282"]


@pytest.mark.parametrize("query", ["1883", "29518376363", "below deck"])
def test_free_text_stays_a_search_query(monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    # A show named "1883" must not open whichever show has id 1883; search results carry URLs instead.
    monkeypatch.setattr("downstream.services.HAYU.Service.__init__", lambda *_: None)
    service = HAYU(click.Context(HAYU.cli), query)

    assert (service.content_type, service.content_id) == ("query", query)
    with pytest.raises(ValueError, match="not a search query"):
        service.get_titles()


def test_search_returns_nothing_for_a_query_without_shows() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/search?q=missing&portabilityEcho=true&platform=web"): {
                "suggested": []
            },
        },
        title="missing",
        content_type="query",
        content_id="missing",
    )

    assert list(service.search()) == []


def test_search_warns_and_skips_when_show_url_is_not_accepted(caplog: pytest.LogCaptureFixture) -> None:
    service = make_service(
        {
            (
                "GET",
                "https://api.example/content/search?q=mixed&portabilityEcho=true&platform=web",
            ): {
                "shows": {
                    "items": [
                        {
                            "id": "not-a-number",
                            "title": "Broken ID",
                            "description": "Should be skipped with a warning.",
                        },
                        {
                            "id": "29518376363",
                            "title": "Below Deck",
                            "description": "Upstairs and downstairs worlds collide at sea.",
                        },
                    ]
                }
            },
        },
        title="mixed",
        content_type="query",
        content_id="mixed",
    )
    caplog.set_level("WARNING", logger="HAYU")

    results = list(service.search())

    assert [result.id for result in results] == ["https://www.hayu.com/show/29518376363"]
    assert any(
        record.levelno == logging.WARNING and "not-a-number" in record.getMessage()
        for record in caplog.records
        if record.name == "HAYU"
    )


def test_get_tracks_clears_a_parser_fallback_original_flag_for_inferred_language() -> None:
    # An "und" manifest makes the parser apply the fallback and mark the stream
    # original before this loop sees it; an inferred language must clear that too.
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = hayu_module.DASH.from_text(
        """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="video" bandwidth="1000000" codecs="avc1.640028" width="1920" height="1080">
                <BaseURL>video.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="und">
              <Representation id="audio" bandwidth="128000" codecs="mp4a.40.2">
                <BaseURL>audio.mp4</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """,
        "https://manifest.example/manifest.mpd",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {
                "media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282",
                "language_inferred": True,
            },
            "language": Language.get("en"),
        },
    )()

    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        tracks = service.get_tracks(title)

    assert str(tracks.audio[0].language) == "en"
    assert tracks.audio[0].is_original_lang is False


def test_playback_retry_logs_do_not_carry_the_mpx_token(retry_log_messages) -> None:
    messages = retry_log_messages(
        FILTER_NAME, "GET", "https://media.example.test/release?auth=fake-hayu-auth&format=SMIL"
    )
    messages += retry_log_messages(
        FILTER_NAME, "POST", "https://licence.example.test/wv?schema=1.0&token=fake-hayu-token", data=b"x"
    )

    assert any("/release" in message for message in messages)
    assert any("/wv" in message for message in messages)
    assert not any("fake-hayu-auth" in message or "fake-hayu-token" in message for message in messages)


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = make_service()
    service.session = requests.Session()
    service.config["session_file"] = str(tmp_path / "hayu.json")
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []


def test_a_failed_session_store_warns_and_the_pairing_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the paired token is already in memory; a disk error must not kill the run.
    device_id = "11111111-2222-3333-4444-555555555555"
    session_file = tmp_path / "hayu-session.json"
    service = make_service(
        {
            ("POST", f"https://api.example/device/{device_id}?platform=androidtv"): {
                "did": "paired-device",
                "pin": "ABC123",
                "pinExpiry": 4_102_444_800_000,
            },
            ("GET", "https://api.example/device/pairing?platform=androidtv&did=paired-device"): {
                "did": "paired-device",
                "pin": "ABC123",
                "key": 1.2345678901234567e308,
                "keyToString": "1234567890123456700",
            },
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": 4_102_444_800,
            },
        }
    )
    service.config["session_file"] = str(session_file)

    def approve(_message: str, check: object, **_kwargs: object) -> object:
        assert callable(check)
        return check()

    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(device_id))
    monkeypatch.setattr(service, "wait_for_approval", approve)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="HAYU")

    service.authenticate()

    assert service._mpx_token == "paired-playback-token"
    warnings = [record.getMessage() for record in caplog.records if record.name == "HAYU"]
    assert warnings == [
        "HAYU session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert not session_file.exists()


def test_renewal_after_a_failed_first_save_uses_the_run_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #369: with no file and no browser login, renewal must still use the pairing approved in this run.
    service = make_service(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "renewed-token",
                "expire": 4_102_444_800,
            }
        }
    )
    service.config["session_file"] = str(tmp_path / "hayu-session.json")

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    service._sessions.write({"did": "paired-device", "key": "1234567890123456700"})

    assert service.mpx_token() == "renewed-token"


def test_jwt_expiration_rejects_non_object_payload_and_non_finite_exp() -> None:
    list_payload = base64.urlsafe_b64encode(b"[1, 2, 3]").decode("ascii").rstrip("=")
    nan_payload = base64.urlsafe_b64encode(b'{"exp": NaN}').decode("ascii").rstrip("=")

    with pytest.raises(ValueError, match="unreadable Gigya JWT"):
        HAYU.jwt_expiration(f"header.{list_payload}.signature")
    with pytest.raises(ValueError, match="invalid Gigya JWT expiry"):
        HAYU.jwt_expiration(f"header.{nan_payload}.signature")


def test_artwork_is_populated_across_search_show_and_season_paths() -> None:
    from downstream.downloader.core.wire import serialize_title

    sp = search_payload()
    sp["shows"]["items"][0]["images"] = {  # type: ignore[index]
        "showtitle2x3": "https://loudic.akamaized.net/Show_BDE_showtitle2x3.jpg",
        "16x9": "https://loudic.akamaized.net/Show_BDE_16x9.jpg",
    }
    sp["shows"]["items"].append(  # type: ignore[attr-defined]
        {
            "id": "9999",
            "title": "Broken",
            "images": {"showtitle2x3": "http://insecure.example/bad.jpg"},
        }
    )
    query = "portabilityEcho=true&platform=web"
    search_svc = make_service(
        {("GET", f"https://api.example/content/search?q=below&{query}"): sp},
        content_type="query",
        content_id="below",
        title="below",
    )
    results = list(search_svc.search())
    assert results[0].image == "https://loudic.akamaized.net/Show_BDE_showtitle2x3.jpg"
    assert results[1].image is None

    show = show_payload()
    show["seasons"] = [{"number": 1, "id": "1111", "isActive": True}]
    show["header"]["show"]["images"] = {  # type: ignore[index]
        "showtitle2x3": "https://loudic.akamaized.net/Show_BDE_showtitle2x3.jpg",
    }
    ep = season_item()
    ep["image"] = "https://loudic.akamaized.net/BelowDeck_S1E1_still.jpg"
    ep_detail = episode_payload()
    ep_detail["show"]["id"] = "2021"  # type: ignore[index]
    show_svc = make_service(
        {
            ("GET", f"https://api.example/page/show/2021?{query}"): show,
            ("GET", f"https://api.example/content/season/1111?{query}"): season_payload(ep),
        },
        content_type="show",
        content_id="2021",
    )
    serialized_ep = serialize_title(show_svc.get_titles()[0], show_svc)
    assert serialized_ep["cover_url"] == "https://loudic.akamaized.net/BelowDeck_S1E1_still.jpg"
    assert serialized_ep["series_cover_url"] == "https://loudic.akamaized.net/Show_BDE_showtitle2x3.jpg"

    season_svc = make_service(
        {
            ("GET", f"https://api.example/content/season/1111?{query}"): season_payload(ep),
            ("GET", f"https://api.example/content/episode/{ep['id']}?{query}"): ep_detail,
            ("GET", f"https://api.example/page/show/2021?{query}"): show,
        },
        content_type="season",
        content_id="1111",
    )
    serialized_season_ep = serialize_title(season_svc.get_titles()[0], season_svc)
    assert serialized_season_ep["cover_url"] == "https://loudic.akamaized.net/BelowDeck_S1E1_still.jpg"
    assert serialized_season_ep["series_cover_url"] == "https://loudic.akamaized.net/Show_BDE_showtitle2x3.jpg"


def test_authenticate_filters_glt_and_gmid_by_domain_and_expiry() -> None:
    foreign = RequestsCookieJar()
    foreign.set_cookie(create_cookie(name=GLT_COOKIE, value="evil-glt", domain=".evil.example"))
    foreign.set_cookie(create_cookie(name="gmid", value="gmid-token", domain=".idp.hayu.com"))
    service = make_service({})
    with pytest.raises(ValueError):
        service.authenticate(cookies=foreign)
    assert service._glt is None

    expired = RequestsCookieJar()
    expired.set_cookie(create_cookie(name=GLT_COOKIE, value="old-glt", domain=".hayu.com", expires=1))
    expired.set_cookie(create_cookie(name="gmid", value="old-gmid", domain=".idp.hayu.com", expires=1))
    service_expired = make_service({})
    with pytest.raises(ValueError):
        service_expired.authenticate(cookies=expired)
    assert service_expired._glt is None


@pytest.mark.parametrize("bad_did", ["abc&evil=1", "../other", "did/path", "did?x=1", "did#frag"])
def test_device_pairing_rejects_unsafe_did_in_start_and_poll(bad_did: str) -> None:
    session = FakeSession(
        {
            ("POST", "https://api.example/device/register"): FakeResponse(
                {"did": bad_did, "pin": "ABC123", "pinExpiry": PIN_EXPIRY_MS}
            )
        }
    )
    pairing = DevicePairing(
        session,
        "https://api.example/device/register",
        "https://api.example/device/pairing?platform=androidtv&did={did}",
    )

    with pytest.raises(ValueError, match="pairing device id"):
        pairing.start()

    pairing.did = bad_did
    with pytest.raises(ValueError, match="pairing device id"):
        pairing.poll()


def test_identifier_and_release_pid_reject_traversal_and_query_injection() -> None:
    from downstream.services.HAYU import identifier

    with pytest.raises(ValueError, match="show id"):
        identifier("../admin", "show id")
    with pytest.raises(ValueError, match="release PID"):
        HAYU._smil_playback(
            HAYU._read_smil(
                b'<smil><head><meta name="x"/></head><body><video src="https://m.test/a.mpd"/>'
                b'<param name="trackingData" value="aid=1|pid=bad&amp;extra=1|cid=2"/></body></smil>'
            )
        )


@pytest.mark.parametrize("bad_expire", [float("nan"), float("inf"), float("-inf"), True, False, 1.5])
def test_authorize_paired_device_rejects_non_finite_and_bool_expiry(bad_expire: object) -> None:
    from downstream.services.HAYU.pairing import authorize_paired_device

    session = FakeSession(
        {
            ("POST", "https://api.example/device/auth?platform=androidtv"): {
                "token": "paired-playback-token",
                "expire": bad_expire,
            }
        }
    )

    with pytest.raises(ValueError, match="paired playback token expiry"):
        authorize_paired_device(
            session,  # type: ignore[arg-type]
            "https://api.example/device/auth?platform=androidtv",
            {"did": "paired-device", "key": "pairing-key"},
        )


@pytest.mark.parametrize("locked", [False, True])
def test_episode_access_requires_a_complete_playback_lock(monkeypatch, locked):
    from service_helpers import episode_access

    body = locked_smil(smil_payload()) if locked else smil_payload()
    service, _, manifest, _ = locked_playback(monkeypatch, body, {"unlockResponse": {}})
    title = service.episode_title(season_item(number=1), "Below Deck", None)
    assert episode_access(service, title) == "needs_confirmation"
    with patch("downstream.services.HAYU.DASH.from_url", return_value=manifest):
        service.get_tracks(title)
    assert episode_access(service, title) == ("eligible" if locked else "needs_confirmation")
