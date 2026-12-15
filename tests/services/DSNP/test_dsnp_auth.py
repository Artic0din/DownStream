"""Tests for Click-free Disney+ authentication, pairing, renewal, and session persistence."""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
import yaml
from requests.cookies import RequestsCookieJar

from downstream.services.DSNP import auth as auth_module
from downstream.services.DSNP.auth import DsnpAuth
from downstream.services._common.payloads import JsonObject
from downstream.services._common.provider_http import ProviderUnavailableError
from downstream.services._common.session_files import (
    ActivityBridge,
    SessionFileBusyError,
    SessionStore,
    UnsafeSessionFileError,
)
from downstream.downloader.core.api.errors import APIErrorCode, categorize_exception
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from downstream.downloader.core.authentication import AuthenticationObservation
from downstream.downloader.core.credential import Credential


CONFIG: dict[str, object] = {
    "endpoints": {
        "home": "https://www.disneyplus.com",
        "bamsdk_config": "https://client-sdk-configs.bamgrid.com/bam-sdk/v7.0/disney-svod-3d9324fc/android/v19.0.0/google/tv/prod.json",
        "register": "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql",
        "graphql": "https://disney.api.edge.bamgrid.com/v1/public/graphql",
    },
    "bamsdk": {
        "platform": "android/google/tv",
        "version": "32.6",
        "application_version": "1.1.2",
    },
}

HOME_URL = "https://www.disneyplus.com"
REGISTER_URL = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
GRAPHQL_URL = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
HOME_TEXT = '{"clientId":"disney-web","clientApiKey":"public-test-value"}'


class FakeResponse:
    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        text: str = "",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.payload = payload
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}
        self.ok = status_code < 400

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(response=SimpleNamespace(status_code=self.status_code))

    def json(self) -> dict[str, Any]:
        if self.payload is None:
            raise AssertionError("No JSON payload configured")
        return self.payload


class UnreadableResponse(FakeResponse):
    def json(self) -> dict[str, Any]:
        raise requests.JSONDecodeError("Expecting value", "<html>", 0)


class FakeSession:
    def __init__(self, responses: dict[tuple[str, str], FakeResponse | list[FakeResponse]]) -> None:
        self.responses = responses
        self.cookies = RequestsCookieJar()
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def _response(self, method: str, url: str) -> FakeResponse:
        response = self.responses[(method, url)]
        if isinstance(response, list):
            if not response:
                raise AssertionError(f"No response left for {method} {url}")
            return response.pop(0)
        return response

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self._response("GET", url)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self._response("POST", url)


def sdk_payload(access_token: str, refresh_token: str, *, expires_in: int = 14_400) -> dict[str, Any]:
    return {
        "data": {"refreshToken": {"activeSession": {"sessionId": "session-1"}}},
        "extensions": {
            "sdk": {
                "token": {
                    "accessToken": access_token,
                    "accessTokenType": "Account",
                    "expiresIn": expires_in,
                    "refreshToken": refresh_token,
                    "tokenType": "Bearer",
                }
            }
        },
    }


def session_file_config(session_file: Path, content: Mapping[str, object]) -> Path:
    session_file.write_text(json.dumps(content), encoding="utf-8")
    os.chmod(session_file, 0o600)
    return session_file


def make_auth(
    session: FakeSession | requests.Session,
    *,
    session_file: Path | None = None,
    observations: list[AuthenticationObservation] | None = None,
    wait_for_approval: Callable[..., Any] | None = None,
    request_input: Callable[[str], str] | None = None,
    input_bridge: ActivityBridge | None = None,
    authorization: str = "",
    device_authorization: str = "",
) -> DsnpAuth:
    config = dict(CONFIG)
    if session_file is not None:
        config["session_file"] = str(session_file)
        store = SessionStore.for_path(session_file, provider="DSNP", recover_corrupt=True)
    else:
        store = SessionStore(provider="DSNP", required=False, recover_corrupt=True)
    return DsnpAuth(
        session,  # type: ignore[arg-type]
        config,
        store,
        wait_for_approval=wait_for_approval or (lambda *_args, **_kwargs: pytest.fail("unexpected approval wait")),
        request_input=request_input or (lambda _prompt: pytest.fail("unexpected input prompt")),
        observe_authentication=observations.append if observations is not None else None,
        input_bridge=input_bridge,
        authorization=authorization,
        device_authorization=device_authorization,
    )


def test_device_identity_matches_the_android_tv_bamsdk_configuration() -> None:
    device = DsnpAuth._device_input()
    assert device == {
        "applicationRuntime": "google",
        "attributes": {
            "brand": "NVIDIA",
            "manufacturer": "NVIDIA",
            "model": "SHIELD Android TV",
            "operatingSystem": "Android",
            "operatingSystemVersion": "11",
            "osDeviceIds": [],
        },
        "deviceFamily": "android",
        "deviceLanguage": "en-AU",
        "deviceProfile": "tv",
        "devicePlatformId": "android-tv",
    }
    config = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "downstream" / "services" / "DSNP" / "config.yaml").read_text(
            encoding="utf8"
        )
    )
    assert config["bamsdk"]["platform"] == "android/google/tv"
    assert "/android/" in config["endpoints"]["bamsdk_config"]
    assert "/google/tv/" in config["endpoints"]["bamsdk_config"]
    assert device["applicationRuntime"] == "google"
    assert device["deviceFamily"] == "android"
    assert device["deviceProfile"] == "tv"


def test_dsnp_auth_headers_requires_initialization() -> None:
    auth = make_auth(FakeSession({}))

    with pytest.raises(EnvironmentError, match="not initialized"):
        auth.headers()


def test_configured_profile_index_selects_that_unlocked_profile(tmp_path: Path) -> None:
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): FakeResponse(
                payload=sdk_payload("device-access", "device-refresh"),
                headers={"x-bamtech-region": "AU"},
            ),
            ("POST", GRAPHQL_URL): [
                FakeResponse(payload={"data": {"check": {"operations": ["Login"]}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "default-profile",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        },
                                        {
                                            "id": "selected-profile",
                                            "attributes": {
                                                "isDefault": False,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        },
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-access"}}},
                    }
                ),
                FakeResponse(payload=sdk_payload("profile-access", "rotated-refresh")),
            ],
        }
    )
    session_file = tmp_path / "dsnp-session.json"
    auth = make_auth(session, session_file=session_file)
    auth.config["preferences"] = {"profile": 1}

    with patch.object(auth, "_configured_profile_index", side_effect=[1, 0]) as profile_preference:
        auth.authenticate(credential=Credential("viewer@example.test", "secret"))

    profile_preference.assert_called_once()
    switch_profile = next(
        kwargs["json"]
        for method, url, kwargs in session.calls
        if method == "POST" and url == GRAPHQL_URL and kwargs["json"]["operationName"] == "switchProfile"
    )
    assert switch_profile["variables"] == {"input": {"profileId": "selected-profile"}}
    saved_session = json.loads(session_file.read_text(encoding="utf-8"))
    assert saved_session["profile_index"] == 1
    assert saved_session["refresh_token"] == "rotated-refresh"


def test_changed_profile_index_replaces_a_saved_credential_session(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "method": "credentials",
            "account": "viewer@example.test",
            "profile_index": 0,
        },
    )
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): FakeResponse(
                payload=sdk_payload("device-access", "device-refresh"),
                headers={"x-bamtech-region": "AU"},
            ),
            ("POST", GRAPHQL_URL): [
                FakeResponse(payload={"data": {"check": {"operations": ["Login"]}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "default-profile",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        },
                                        {
                                            "id": "selected-profile",
                                            "attributes": {
                                                "isDefault": False,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        },
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-access"}}},
                    }
                ),
                FakeResponse(payload=sdk_payload("profile-access", "rotated-refresh")),
            ],
        }
    )
    auth = make_auth(session, session_file=session_file)
    auth.config["preferences"] = {"profile": 1}

    auth.authenticate(credential=Credential("viewer@example.test", "secret"))

    register_call = next(kwargs for method, url, kwargs in session.calls if method == "POST" and url == REGISTER_URL)
    assert register_call["json"]["operationName"] == "registerDevice"
    switch_profile = next(
        kwargs["json"]
        for method, url, kwargs in session.calls
        if method == "POST" and url == GRAPHQL_URL and kwargs["json"]["operationName"] == "switchProfile"
    )
    assert switch_profile["variables"] == {"input": {"profileId": "selected-profile"}}
    saved_session = json.loads(session_file.read_text(encoding="utf-8"))
    assert saved_session["profile_index"] == 1
    assert saved_session["refresh_token"] == "rotated-refresh"


def test_restored_credential_session_preserves_its_profile_index_without_credentials(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "method": "credentials",
            "account": "viewer@example.test",
            "profile_index": 0,
        },
    )
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [
                FakeResponse(payload=sdk_payload("restored-access", "rotated-refresh", expires_in=600)),
                FakeResponse(payload=sdk_payload("renewed-access", "renewed-refresh", expires_in=600)),
            ],
        }
    )
    auth = make_auth(session, session_file=session_file)
    auth.config["preferences"] = {"profile": 1}

    with patch("downstream.services.DSNP.auth.time.time", return_value=1_000.0):
        auth.authenticate()

    saved_session = json.loads(session_file.read_text(encoding="utf-8"))
    assert saved_session["profile_index"] == 0
    assert saved_session["refresh_token"] == "rotated-refresh"

    with patch("downstream.services.DSNP.auth.time.time", return_value=2_000.0):
        assert auth.headers()["Authorization"] == "Bearer renewed-access"

    renewed_session = json.loads(session_file.read_text(encoding="utf-8"))
    assert renewed_session["profile_index"] == 0
    assert renewed_session["refresh_token"] == "renewed-refresh"


def test_malformed_stored_profile_index_is_rejected_before_refresh(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "method": "credentials",
            "account": "viewer@example.test",
            "profile_index": "1",
        },
    )
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): FakeResponse(payload=sdk_payload("restored-access", "rotated-refresh")),
        }
    )
    auth = make_auth(session, session_file=session_file, input_bridge=NoUserBridge())

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        auth.authenticate()

    assert [(method, url) for method, url, _kwargs in session.calls] == [("GET", HOME_URL)]


class LockRequestRecorder(SessionStore):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.lock_requests = threading.Semaphore(0)

    @contextmanager
    def lock(self, *, timeout: float | None = None) -> Iterator[Path | None]:
        self.lock_requests.release()
        with super().lock(timeout=timeout) as path:
            yield path


def test_contending_authentication_keeps_the_selected_profile_index(tmp_path: Path) -> None:
    switching_profile = threading.Event()
    resume_switch = threading.Event()

    class PausingSession(FakeSession):
        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            if kwargs.get("json", {}).get("operationName") == "switchProfile":
                switching_profile.set()
                assert resume_switch.wait(5)
            return super().post(url, **kwargs)

    profiles = [
        {"id": profile_id, "attributes": {"isDefault": is_default, "parentalControls": {"isPinProtected": False}}}
        for profile_id, is_default in (("default-profile", True), ("selected-profile", False))
    ]
    session = PausingSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [
                FakeResponse(
                    payload=sdk_payload("device-access", "device-refresh"), headers={"x-bamtech-region": "AU"}
                ),
                FakeResponse(status_code=500),
            ],
            ("POST", GRAPHQL_URL): [
                FakeResponse(payload={"data": {"check": {"operations": ["Login"]}}}),
                FakeResponse(
                    payload={
                        "data": {"login": {"account": {"profiles": profiles}}},
                        "extensions": {"sdk": {"token": {"accessToken": "account-access"}}},
                    }
                ),
                FakeResponse(payload=sdk_payload("profile-access", "rotated-refresh")),
            ],
        }
    )
    session_file = tmp_path / "dsnp-session.json"
    auth = make_auth(session, session_file=session_file)
    store = LockRequestRecorder(provider="DSNP", required=True, recover_corrupt=True, path=session_file)
    auth.sessions = store
    auth.config["preferences"] = {"profile": 1}
    credential = Credential("viewer@example.test", "secret")
    errors: dict[str, Exception] = {}

    def authenticate(name: str) -> None:
        try:
            auth.authenticate(credential=credential)
        except Exception as error:
            errors[name] = error

    first = threading.Thread(target=authenticate, args=("first",))
    second = threading.Thread(target=authenticate, args=("second",))
    first.start()
    assert switching_profile.wait(5)
    second.start()
    assert store.lock_requests.acquire(timeout=5)
    assert store.lock_requests.acquire(timeout=5)
    resume_switch.set()
    first.join(5)
    second.join(5)

    assert not first.is_alive() and not second.is_alive()
    assert "first" not in errors
    assert "second" in errors
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "rotated-refresh",
        "method": "credentials",
        "account": "viewer@example.test",
        "profile_index": 1,
    }


@pytest.mark.parametrize(
    ("profile_preference", "message"),
    [
        (True, "non-negative integer"),
        (-1, "non-negative integer"),
        (2, "outside the available profile list"),
    ],
)
def test_configured_profile_index_rejects_invalid_values(profile_preference: object, message: str) -> None:
    auth = make_auth(FakeSession({}))
    auth.config["preferences"] = {"profile": profile_preference}
    payload = {
        "data": {
            "login": {
                "account": {
                    "profiles": [
                        {
                            "id": "profile-1",
                            "attributes": {
                                "isDefault": True,
                                "parentalControls": {"isPinProtected": False},
                            },
                        }
                    ]
                }
            }
        }
    }

    with pytest.raises(ValueError, match=message):
        auth._default_profile(payload, configured_index=auth._configured_profile_index())


def test_invalid_profile_preference_fails_before_credential_login() -> None:
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): FakeResponse(
                payload=sdk_payload("device-access", "device-refresh"),
                headers={"x-bamtech-region": "AU"},
            ),
            ("POST", GRAPHQL_URL): [
                FakeResponse(payload={"data": {"check": {"operations": ["otp"]}}}),
                FakeResponse(payload={"data": {"requestOtp": {"accepted": True}}}),
            ],
        }
    )
    auth = make_auth(session)
    auth.config["preferences"] = {"profile": "1"}

    with pytest.raises(ValueError, match="non-negative integer"):
        auth.authenticate(credential=Credential("viewer@example.test", "secret"))

    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert operations == ["registerDevice"]


def test_configured_profile_index_rejects_a_pin_protected_profile() -> None:
    auth = make_auth(FakeSession({}))
    auth.config["preferences"] = {"profile": 0}
    payload = {
        "data": {
            "login": {
                "account": {
                    "profiles": [
                        {
                            "id": "profile-1",
                            "attributes": {
                                "isDefault": True,
                                "parentalControls": {"isPinProtected": True},
                            },
                        }
                    ]
                }
            }
        }
    }

    with pytest.raises(EnvironmentError, match="PIN-protected"):
        auth._default_profile(payload, configured_index=auth._configured_profile_index())


def kids_profiles_payload(*profiles: tuple[str, bool, bool]) -> JsonObject:
    return {
        "data": {
            "login": {
                "account": {
                    "profiles": [
                        {
                            "id": profile_id,
                            "attributes": {
                                "isDefault": is_default,
                                "kidsModeEnabled": kids,
                                "parentalControls": {"isPinProtected": False},
                            },
                        }
                        for profile_id, is_default, kids in profiles
                    ]
                }
            }
        }
    }


@pytest.mark.parametrize("query", [auth_module.LOGIN_QUERY, auth_module.LOGIN_ACTION_GRANT_QUERY])
def test_login_queries_request_the_kids_mode_flag(query: str) -> None:
    assert "kidsModeEnabled" in query


def test_automatic_profile_choice_skips_a_kids_default_profile(caplog: pytest.LogCaptureFixture) -> None:
    auth = make_auth(FakeSession({}))
    payload = kids_profiles_payload(("kids-default", True, True), ("adult", False, False))

    with caplog.at_level(logging.WARNING, logger="DSNP"):
        assert auth._default_profile(payload, configured_index=None) == "adult"

    assert caplog.records == []


def test_automatic_profile_choice_returns_an_adult_default_before_later_profiles() -> None:
    auth = make_auth(FakeSession({}))
    payload = kids_profiles_payload(("adult-default", True, False))
    payload["data"]["login"]["account"]["profiles"].append({"id": "malformed"})

    assert auth._default_profile(payload, configured_index=None) == "adult-default"


def test_configured_kids_profile_is_used_with_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    auth = make_auth(FakeSession({}))
    payload = kids_profiles_payload(("adult", True, False), ("kids", False, True))

    with caplog.at_level(logging.WARNING, logger="DSNP"):
        assert auth._default_profile(payload, configured_index=1) == "kids"

    assert [record.getMessage() for record in caplog.records] == [
        "The configured Disney+ profile is a kids profile, so the catalogue is restricted"
    ]


def test_all_kids_account_keeps_the_default_profile_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    auth = make_auth(FakeSession({}))
    payload = kids_profiles_payload(("kids-1", False, True), ("kids-default", True, True))

    with caplog.at_level(logging.WARNING, logger="DSNP"):
        assert auth._default_profile(payload, configured_index=None) == "kids-default"

    assert [record.getMessage() for record in caplog.records] == [
        "Every unlocked Disney+ profile is a kids profile, so the catalogue is restricted"
    ]


def test_dsnp_auth_failed_reauthentication_clears_previous_bearer() -> None:
    session = FakeSession(
        {
            ("GET", HOME_URL): [FakeResponse(text=HOME_TEXT), FakeResponse(status_code=500)],
            ("POST", REGISTER_URL): [
                FakeResponse(payload=sdk_payload("device-access", "device-refresh"), headers={"x-bamtech-region": "AU"})
            ],
            ("POST", GRAPHQL_URL): [
                FakeResponse(payload={"data": {"check": {"operations": ["Login"]}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-access"}}},
                    }
                ),
                FakeResponse(payload=sdk_payload("first-access", "rotated-refresh", expires_in=3600)),
            ],
        }
    )
    auth = make_auth(session)
    auth.authenticate(credential=Credential("viewer@example.test", "secret"))
    assert auth.headers()["Authorization"] == "Bearer first-access"
    assert auth.device_authorization == "Bearer device-access"
    assert auth._session_refresh_token == "rotated-refresh"
    assert auth._token_expires_at is not None

    with pytest.raises(requests.HTTPError):
        auth.authenticate()

    assert auth.authorization == ""
    assert auth.device_authorization == ""
    assert auth._session_refresh_token is None
    assert auth._token_expires_at is None
    with pytest.raises(EnvironmentError, match="not initialized"):
        auth.headers()


def test_dsnp_auth_restores_saved_pairing_without_service_or_click(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "method": "pairing"},
    )
    observations: list[AuthenticationObservation] = []
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [FakeResponse(payload=sdk_payload("restored-access", "rotated-refresh"))],
        }
    )
    auth = make_auth(session, session_file=session_file, observations=observations)

    auth.authenticate()

    assert auth.authorization == "Bearer restored-access"
    assert auth.headers(Accept="application/json") == {
        "Authorization": "Bearer restored-access",
        "Accept": "application/json",
    }
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "method": "pairing",
        "refresh_token": "rotated-refresh",
    }
    assert [obs.state.value for obs in observations] == ["ready", "session_present", "renewing", "authenticated"]


def test_dsnp_auth_proactively_renews_expiring_token_and_redacts_outages(
    tmp_path: Path,
    assert_retryable_outage: Callable[[BaseException], None],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "method": "pairing"},
    )
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [
                FakeResponse(payload=sdk_payload("first-access", "second-refresh", expires_in=600)),
                FakeResponse(payload=sdk_payload("second-access", "third-refresh", expires_in=600)),
            ],
        }
    )
    auth = make_auth(session, session_file=session_file)

    with patch("downstream.services.DSNP.auth.time.time", return_value=1000.0):
        auth.authenticate()
        assert auth.headers()["Authorization"] == "Bearer first-access"

    with patch("downstream.services.DSNP.auth.time.time", return_value=1300.0):
        assert auth.headers()["Authorization"] == "Bearer second-access"

    with (
        patch("downstream.services.DSNP.auth.time.time", return_value=1700.0),
        patch.object(
            session,
            "post",
            side_effect=requests.ConnectionError("Max retries exceeded with url: /graph/v1/device/graphql"),
        ),
        pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as raised,
    ):
        auth.headers()

    assert "graphql" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_auth_headers_keep_renewing_when_the_session_file_is_busy(tmp_path: Path) -> None:
    session = FakeSession(
        {("POST", REGISTER_URL): [FakeResponse(payload=sdk_payload("second-access", "second-refresh"))]}
    )
    auth = make_auth(session, session_file=tmp_path / "dsnp-session.json", authorization="Bearer first-access")
    auth._client_key = "public-test-value"
    auth._session_refresh_token = "first-refresh"
    auth._token_expires_at = 1000.0

    with (
        patch("downstream.services.DSNP.auth.time.time", return_value=1000.0),
        patch.object(DsnpAuth, "_store_session", side_effect=SessionFileBusyError("busy")),
    ):
        assert auth.headers()["Authorization"] == "Bearer second-access"


@pytest.mark.parametrize("reply", [FakeResponse(status_code=401), UnreadableResponse()], ids=["rejected", "unreadable"])
def test_auth_headers_report_a_failed_token_renewal(reply: FakeResponse) -> None:
    auth = make_auth(FakeSession({("POST", REGISTER_URL): [reply]}), authorization="Bearer first-access")
    auth._client_key = "public-test-value"
    auth._session_refresh_token = "first-refresh"
    auth._token_expires_at = 1000.0

    with patch("downstream.services.DSNP.auth.time.time", return_value=1000.0):
        with pytest.raises(ValueError, match="could not renew the access token") as raised:
            auth.headers()

    assert categorize_exception(raised.value).error_code == APIErrorCode.AUTH_FAILED


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("Max retries exceeded with url: /graph/v1/device/graphql"),
        requests.exceptions.RetryError("too many 503 error responses"),
        requests.HTTPError(response=SimpleNamespace(status_code=408)),
        requests.HTTPError(response=SimpleNamespace(status_code=425)),
        requests.HTTPError(response=SimpleNamespace(status_code=520)),
    ],
    ids=["connection", "retries-exhausted", "request-timeout", "too-early", "server-error"],
)
def test_a_renewal_outage_is_retryable_not_a_sign_in_failure(
    error: requests.RequestException, assert_retryable_outage: Callable[..., None]
) -> None:
    auth = make_auth(FakeSession({}), authorization="Bearer first-access")
    auth._client_key = "public-test-value"
    auth._session_refresh_token = "first-refresh"
    auth._token_expires_at = 1000.0

    with (
        patch("downstream.services.DSNP.auth.time.time", return_value=1000.0),
        patch.object(auth.session, "post", side_effect=error),
        pytest.raises(ProviderUnavailableError, match="temporarily unavailable") as raised,
    ):
        auth.headers()

    assert "graphql" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert_retryable_outage(raised.value)


def test_dsnp_auth_rejects_unsafe_session_file_and_no_user_pairing(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text(json.dumps({"refresh_token": "saved-refresh"}), encoding="utf-8")
    os.chmod(session_file, 0o644)
    session = FakeSession({("GET", HOME_URL): FakeResponse(text=HOME_TEXT)})
    auth = make_auth(session, session_file=session_file)

    with pytest.raises(UnsafeSessionFileError):
        auth.authenticate()

    os.chmod(session_file, 0o600)
    session_file.unlink()
    no_user_auth = make_auth(
        FakeSession({("GET", HOME_URL): FakeResponse(text=HOME_TEXT)}),
        session_file=session_file,
        input_bridge=NoUserBridge(),
    )
    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        no_user_auth.authenticate()


def test_dsnp_auth_evicts_previous_account_file_when_fresh_credential_write_fails(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "old-refresh", "method": "credentials", "account": "old@example.test"},
    )
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [
                FakeResponse(
                    payload=sdk_payload("device-access", "device-refresh"), headers={"x-bamtech-region": "AU"}
                ),
            ],
            ("POST", GRAPHQL_URL): [
                FakeResponse(payload={"data": {"check": {"operations": ["Login"]}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "login": {
                                "account": {
                                    "profiles": [
                                        {
                                            "id": "profile-1",
                                            "attributes": {
                                                "isDefault": True,
                                                "parentalControls": {"isPinProtected": False},
                                            },
                                        }
                                    ]
                                }
                            }
                        },
                        "extensions": {"sdk": {"token": {"accessToken": "account-access"}}},
                    }
                ),
                FakeResponse(payload=sdk_payload("profile-access", "new-refresh")),
            ],
        }
    )
    auth = make_auth(session, session_file=session_file)

    with patch.object(auth.sessions, "write", return_value=False):
        auth.authenticate(credential=Credential("new@example.test", "secret"))

    assert auth.authorization == "Bearer profile-access"
    assert not session_file.exists()


def test_restore_rejects_a_session_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = session_file_config(tmp_path / "dsnp-session.json", {"refresh_token": "stored-refresh"})
    auth = make_auth(FakeSession({}), session_file=session_file)
    monkeypatch.setattr("downstream.services._common.session_files.os.geteuid", lambda: session_file.stat().st_uid + 1)

    with patch.object(auth, "_graphql", side_effect=lambda *_args, **_kwargs: pytest.fail("refresh attempted")):
        with pytest.raises(UnsafeSessionFileError):
            auth._restore_session("client-key")


def test_restore_rejects_a_group_readable_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text('{"refresh_token": "stored-refresh"}', encoding="utf-8")
    session_file.chmod(0o644)
    auth = make_auth(FakeSession({}), session_file=session_file)

    with pytest.raises(UnsafeSessionFileError, match="regular owner-only file"):
        auth._restore_session("client-key")


def test_restore_names_the_reason_when_it_ignores_an_invalid_json_session_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    session_file = tmp_path / "dsnp-session.json"
    session_file.write_text("not json", encoding="utf-8")
    session_file.chmod(0o600)
    auth = make_auth(FakeSession({}), session_file=session_file)

    with caplog.at_level(logging.WARNING, logger="DSNP"):
        assert auth._restore_session("client-key") is None

    warning = next(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    assert "ignored" in warning
    assert "dsnp-session.json" in warning
    assert "must contain valid JSON" in warning
    assert str(tmp_path) not in warning
    assert "stored-refresh" not in warning


def test_authenticate_with_credentials_restores_an_unlabelled_paired_session(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stored-refresh", "method": "pairing"},
    )
    auth = make_auth(
        FakeSession({("GET", HOME_URL): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"client-key"}')}),
        session_file=session_file,
    )
    refreshed = {
        "extensions": {
            "sdk": {
                "token": {
                    "accessToken": "restored-session",
                    "refreshToken": "rotated-refresh",
                }
            }
        }
    }

    with (
        patch.object(auth, "_graphql", return_value=refreshed) as refresh,
        patch.object(
            auth,
            "_graphql_response",
            side_effect=AssertionError("registered a device instead of restoring pairing"),
        ),
    ):
        auth.authenticate(credential=Credential("person@example.com", "test-value"))

    assert auth.authorization == "Bearer restored-session"
    refresh.assert_called_once()
    stored = json.loads(session_file.read_text(encoding="utf-8"))
    assert stored["method"] == "pairing"
    assert "account" not in stored


def test_restore_rejects_an_unlabelled_credential_session_for_a_configured_account(tmp_path: Path) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stored-refresh", "method": "credentials"},
    )
    auth = make_auth(FakeSession({}), session_file=session_file)

    with patch.object(auth, "_graphql", side_effect=AssertionError("refreshed an unlabelled credential session")):
        assert auth._restore_session("client-key", account="viewer@example.test") is None


def test_authenticate_adopts_a_saved_session_before_registering_a_device(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_file = session_file_config(tmp_path / "dsnp-session.json", {"refresh_token": "saved-refresh"})
    auth = make_auth(FakeSession({}), session_file=session_file)
    restored = {"restored": True}
    events: list[str] = []

    with (
        caplog.at_level(logging.INFO, logger="DSNP"),
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(
            auth,
            "_graphql",
            side_effect=lambda *_args, **_kwargs: events.append("restore") or restored,
        ),
        patch.object(
            auth,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("register") or ({}, "AU"),
        ),
        patch.object(auth, "_access_token", return_value="restored-access"),
        patch.object(auth, "_store_session"),
    ):
        auth.authenticate()

    assert events == ["restore"]
    assert auth.authorization == "Bearer restored-access"
    assert "DSNP authentication path: saved_refresh" in caplog.messages


@pytest.mark.parametrize(
    ("failure", "expected_error", "pattern"),
    [
        (requests.Timeout("refresh timed out"), ProviderUnavailableError, "temporarily unavailable"),
        (ValueError("unexpected refresh response"), ValueError, "could not restore the saved account"),
    ],
)
def test_authenticate_does_not_fall_back_when_saved_refresh_is_inconclusive(
    tmp_path: Path,
    failure: Exception,
    expected_error: type[Exception],
    pattern: str,
    authentication_observations: list[object],
    assert_retryable_outage: Callable[..., None],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "account": "viewer@example.test"},
    )
    auth = make_auth(FakeSession({}), session_file=session_file, observations=authentication_observations)  # type: ignore[arg-type]
    register = MagicMock(return_value=({}, "AU"))
    credential_login = MagicMock()

    with (
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_graphql", side_effect=failure),
        patch.object(auth, "_graphql_response", register),
        patch.object(auth, "_credential_login", credential_login),
        pytest.raises(expected_error, match=pattern) as raised,
    ):
        auth.authenticate(credential=Credential("viewer@example.test", "test-value"))

    if expected_error is ProviderUnavailableError:
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None
        assert_retryable_outage(raised.value)

    register.assert_not_called()
    credential_login.assert_not_called()
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "saved-refresh",
        "account": "viewer@example.test",
    }
    assert not {"session_rejected", "repairing", "fallback"} & {
        item.state.value
        for item in authentication_observations  # type: ignore[attr-defined]
    }


@pytest.mark.parametrize(
    "rejection",
    [
        "invalid refresh token",
        "Encrypted JWT rejected: XChaCha20Poly1305 decryption failed: "
        "java.security.GeneralSecurityException: invalid MAC",
    ],
)
def test_authenticate_falls_back_once_after_saved_pairing_is_rejected(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    rejection: str,
    authentication_observations: list[object],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "account": "viewer@example.test"},
    )
    auth = make_auth(FakeSession({}), session_file=session_file, observations=authentication_observations)  # type: ignore[arg-type]
    events: list[str] = []

    def graphql(
        _url: str,
        operation: str,
        _query: str,
        _variables: dict[str, object],
        _bearer: str,
    ) -> dict[str, object]:
        events.append(operation)
        if operation == "refreshToken":
            raise ValueError(rejection)
        return {"authenticated": True}

    with (
        caplog.at_level(logging.INFO, logger="DSNP"),
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_graphql", side_effect=graphql),
        patch.object(
            auth,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("registerDevice") or ({"device": True}, "AU"),
        ),
        patch.object(
            auth,
            "_credential_login",
            side_effect=lambda *_args, **_kwargs: events.append("credentialLogin") or ({"account": True}, "login"),
        ) as credential_login,
        patch.object(auth, "_default_profile", return_value="profile-1"),
        patch.object(auth, "_access_token", return_value="access"),
        patch.object(auth, "_device_login") as device_login,
        patch.object(auth, "_store_session") as store_session,
    ):
        auth.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert events == ["refreshToken", "registerDevice", "credentialLogin", "switchProfile"]
    credential_login.assert_called_once()
    device_login.assert_not_called()
    assert store_session.call_args.kwargs["method"] == "credentials"
    assert "DSNP authentication path: credential_fallback" in caplog.messages
    assert authentication_observations[0].available_methods == auth.AUTH_METHODS  # type: ignore[attr-defined]
    assert [item.state.value for item in authentication_observations] == [  # type: ignore[attr-defined]
        "ready",
        "session_present",
        "renewing",
        "session_rejected",
        "fallback",
        "authenticated",
    ]


def test_authenticate_restores_credential_origin_observations(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "account": "viewer@example.test",
            "method": "credentials",
        },
    )
    auth = make_auth(FakeSession({}), session_file=session_file, observations=authentication_observations)  # type: ignore[arg-type]

    with (
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_graphql", return_value={"restored": True}),
        patch.object(auth, "_access_token", return_value="access"),
        patch.object(auth, "_refresh_token", return_value="next-refresh"),
    ):
        auth.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert [item.state.value for item in authentication_observations] == [  # type: ignore[attr-defined]
        "ready",
        "session_present",
        "renewing",
        "authenticated",
    ]
    assert [item.method for item in authentication_observations[1:]] == [  # type: ignore[attr-defined]
        "credentials",
        "credentials",
        "credentials",
    ]
    assert json.loads(session_file.read_text(encoding="utf-8"))["method"] == "credentials"


def test_rejected_restored_credential_session_keeps_its_origin(
    tmp_path: Path,
    authentication_observations: list[object],
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "account": "viewer@example.test",
            "method": "credentials",
        },
    )
    auth = make_auth(FakeSession({}), session_file=session_file, observations=authentication_observations)  # type: ignore[arg-type]

    with patch.object(auth, "_graphql", side_effect=ValueError("invalid refresh token")):
        assert auth._restore_session("client-key", account="viewer@example.test") is None

    assert [item.state.value for item in authentication_observations] == [  # type: ignore[attr-defined]
        "session_present",
        "renewing",
        "session_rejected",
    ]
    assert [item.method for item in authentication_observations] == [  # type: ignore[attr-defined]
        "credentials",
        "credentials",
        "credentials",
    ]


@pytest.mark.parametrize(
    ("credential", "transition", "authenticated_method"),
    [
        (Credential("viewer@example.test", "test-value"), "repairing", "credentials"),
        (None, "fallback", "pairing"),
    ],
    ids=["credential-repair", "pairing-fallback"],
)
def test_authenticate_classifies_recovery_from_rejected_credential_session(
    tmp_path: Path,
    authentication_observations: list[object],
    credential: Credential | None,
    transition: str,
    authenticated_method: str,
) -> None:
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {
            "refresh_token": "saved-refresh",
            "account": "viewer@example.test",
            "method": "credentials",
        },
    )
    auth = make_auth(FakeSession({}), session_file=session_file, observations=authentication_observations)  # type: ignore[arg-type]

    def graphql(
        _url: str,
        operation: str,
        _query: str,
        _variables: dict[str, object],
        _bearer: str,
    ) -> dict[str, object]:
        if operation == "refreshToken":
            raise ValueError("invalid refresh token")
        return {"authenticated": True}

    with (
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_graphql", side_effect=graphql),
        patch.object(auth, "_graphql_response", return_value=({"device": True}, "AU")),
        patch.object(auth, "_credential_login", return_value=({"account": True}, "login")),
        patch.object(auth, "_default_profile", return_value="profile-1"),
        patch.object(auth, "_device_login", return_value={"paired": True}),
        patch.object(auth, "_access_token", return_value="access"),
        patch.object(auth, "_store_session"),
    ):
        auth.authenticate(credential=credential)

    assert [item.state.value for item in authentication_observations] == [  # type: ignore[attr-defined]
        "ready",
        "session_present",
        "renewing",
        "session_rejected",
        transition,
        "authenticated",
    ]
    recovery = authentication_observations[-2]
    assert recovery.method == "credentials"  # type: ignore[attr-defined]
    assert recovery.next_method == ("pairing" if transition == "fallback" else None)  # type: ignore[attr-defined]
    assert authentication_observations[-1].method == authenticated_method  # type: ignore[attr-defined]


def test_authenticate_registers_only_after_saved_refresh_is_rejected(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_file = session_file_config(tmp_path / "dsnp-session.json", {"refresh_token": "saved-refresh"})
    auth = make_auth(FakeSession({}), session_file=session_file)
    events: list[str] = []
    paired = {"paired": True}

    def refresh(*_args: object, **_kwargs: object) -> dict[str, object]:
        events.append("refresh")
        raise ValueError("invalid refresh token")

    with (
        caplog.at_level(logging.INFO, logger="DSNP"),
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_graphql", side_effect=refresh),
        patch.object(
            auth,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("register") or ({"device": True}, "AU"),
        ),
        patch.object(auth, "_device_login", return_value=paired),
        patch.object(auth, "_access_token", return_value="paired-access"),
        patch.object(auth, "_store_session"),
    ):
        auth.authenticate()

    assert events == ["refresh", "register"]
    assert auth.authorization == "Bearer paired-access"
    assert "DSNP authentication path: pairing_fallback" in caplog.messages


def test_authenticate_device_pairing_after_a_failed_restore_drops_the_account_label(tmp_path: Path) -> None:
    # The stored session is labelled for one account but no longer refreshes;
    # the interactive pairing that follows may approve any account, so its
    # session must be stored without the previous label.
    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "stale-refresh", "account": "viewer@example.test"},
    )
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [
                FakeResponse(payload={"errors": [{"message": "invalid refresh token"}]}),
                FakeResponse(payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}),
            ],
        }
    )
    auth = make_auth(session, session_file=session_file)
    paired = {"extensions": {"sdk": {"token": {"accessToken": "paired-access", "refreshToken": "paired-refresh"}}}}

    with patch.object(auth, "_device_login", return_value=paired):
        auth.authenticate()

    assert auth.authorization == "Bearer paired-access"
    assert json.loads(session_file.read_text(encoding="utf-8")) == {
        "refresh_token": "paired-refresh",
        "method": "pairing",
    }


@pytest.mark.parametrize(
    ("error", "rejected"),
    [
        ({"message": "reworded refusal", "extensions": {"code": "token.service.invalid.grant"}}, True),
        ({"message": "reworded refusal", "extensions": {"code": "token.service.unauthorized.client"}}, True),
        ({"message": "reworded refusal", "extensions": {"code": "idp.error.identity.bad-credentials"}}, True),
        ({"message": "invalid refresh token"}, True),
        ({"message": "something else", "extensions": {"code": "unrelated.error"}}, False),
    ],
)
def test_authenticate_treats_known_refresh_error_codes_as_a_rejected_session(
    tmp_path: Path, error: JsonObject, rejected: bool
) -> None:
    session_file = session_file_config(tmp_path / "dsnp-session.json", {"refresh_token": "stale-refresh"})
    session = FakeSession(
        {
            ("GET", HOME_URL): FakeResponse(text=HOME_TEXT),
            ("POST", REGISTER_URL): [
                FakeResponse(payload={"errors": [error]}),
                FakeResponse(payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}),
            ],
        }
    )
    auth = make_auth(session, session_file=session_file)
    paired = {"extensions": {"sdk": {"token": {"accessToken": "paired-access", "refreshToken": "paired-refresh"}}}}

    with patch.object(auth, "_device_login", return_value=paired) as device_login:
        if rejected:
            auth.authenticate()
        else:
            with pytest.raises(ValueError, match="could not restore the saved account"):
                auth.authenticate()

    assert device_login.called is rejected


@pytest.mark.parametrize("duration", [300, 900, 10**30])
def test_device_pairing_relays_code_and_exchanges_refresh_tokens(
    monkeypatch: pytest.MonkeyPatch, duration: int
) -> None:
    requested_at = datetime(2030, 4, 5, 6, 7, 8, 123456, tzinfo=UTC)
    now = requested_at
    monkeypatch.setitem(DsnpAuth._device_login.__globals__, "datetime", MagicMock(now=lambda _tz=None: now))
    config_url = CONFIG["endpoints"]["bamsdk_config"]  # type: ignore[index]
    pairing_url = "https://disney.connections.edge.bamgrid.com/pair"
    socket_url = "wss://disney.connections.edge.bamgrid.com/paired"
    exchange_url = "https://disney.api.edge.bamgrid.com/token"
    bamsdk_config = {
        "services": {
            "connectionPairing": {
                "client": {
                    "extras": {"regionalEndpointMapping": {"us-east-1": "pairing"}},
                    "endpoints": {"pairing": {"href": pairing_url}},
                }
            },
            "socket": {
                "client": {
                    "extras": {"pairedConnectionEndpointMapping": {"us-east-1": "socket"}},
                    "endpoints": {"socket": {"href": socket_url}},
                }
            },
            "token": {"client": {"endpoints": {"exchange": {"href": exchange_url}}}},
        }
    }
    session = FakeSession(
        {
            ("GET", config_url): FakeResponse(payload=bamsdk_config),
            ("POST", GRAPHQL_URL): FakeResponse(
                payload={
                    "data": {
                        "requestLicensePlate": {
                            "licensePlate": "ABC123",
                            "expiresInSeconds": duration,
                        }
                    }
                }
            ),
            ("POST", pairing_url): FakeResponse(
                payload={
                    "algorithmParameter": base64.b64encode(bytes(range(48))).decode(),
                    "pairing": {"id": "pairing-1", "verification": "verification-1"},
                }
            ),
            ("POST", exchange_url): FakeResponse(payload={"refresh_token": "account-refresh"}),
            ("POST", REGISTER_URL): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "paired-access"}}}}
            ),
        }
    )
    wait_for_approval = MagicMock(return_value={"refreshToken": "paired-refresh"})
    auth = make_auth(session, wait_for_approval=wait_for_approval)
    auth.session.proxies["all"] = "http://proxy.example:8080"
    device: JsonObject = {
        "extensions": {
            "sdk": {
                "session": {"sessionId": "device-session"},
                "token": {"accessToken": "device-access", "refreshToken": "device-refresh"},
            }
        }
    }
    pairing_class = MagicMock()

    def advance_setup() -> None:
        nonlocal now
        now = requested_at + timedelta(seconds=4)

    pairing_class.return_value.start.side_effect = advance_setup

    if duration > 900:
        with pytest.raises(ValueError, match=r"Disney\+ returned invalid device-code expiry"):
            auth._device_login(device, "us-east-1", "public-client-value")
        return
    with patch.dict(DsnpAuth._pairing_client.__globals__, {"DevicePairing": pairing_class}):
        result = auth._device_login(device, "us-east-1", "public-client-value")

    expected_timeout = min(duration, 600)
    expected_expiry = min(
        requested_at + timedelta(seconds=duration),
        requested_at + timedelta(seconds=4 + expected_timeout),
    )
    assert pairing_class.call_args.kwargs["proxy"] == "http://proxy.example:8080"
    pairing_class.return_value.start.assert_called_once_with()
    pairing_class.return_value.close.assert_called_once_with()
    assert wait_for_approval.call_args.args[0] == ("Open https://www.disneyplus.com/begin and enter code ABC123")
    assert wait_for_approval.call_args.kwargs.get("url") == "https://www.disneyplus.com/begin"
    assert wait_for_approval.call_args.kwargs.get("code") == "ABC123"
    assert wait_for_approval.call_args.kwargs["timeout"] == expected_timeout
    assert wait_for_approval.call_args.kwargs["expires_at"] == expected_expiry
    assert wait_for_approval.call_args.args[1] is pairing_class.return_value.poll
    assert result["extensions"]["sdk"]["token"]["accessToken"] == "paired-access"
    assert session.calls[-2][2]["data"]["actor_token"] == "device-refresh"
    assert session.calls[-1][2]["json"]["operationName"] == "refreshToken"


def test_device_pairing_closes_when_start_is_interrupted() -> None:
    auth = make_auth(FakeSession({}))
    device = {"extensions": {"sdk": {"token": {"accessToken": "device-access"}}}}
    pairing = MagicMock()
    pairing.start.side_effect = KeyboardInterrupt

    with (
        patch.object(auth, "_bamsdk_config", return_value={}),
        patch.object(auth, "_request_license_plate", return_value=("ABC123", 600)),
        patch.object(auth, "_pairing_client", return_value=pairing),
        pytest.raises(KeyboardInterrupt),
    ):
        auth._device_login(device, "us-east-1", "public-client-value")

    pairing.close.assert_called_once_with()


def test_pairing_without_a_user_makes_no_provider_request(provider_requests: list[str]) -> None:
    auth = make_auth(requests.Session(), input_bridge=NoUserBridge())

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        auth._device_login({}, "us-east-1", "public-client-value")

    assert provider_requests == []


def test_login_without_a_user_or_credential_does_not_register_a_device() -> None:
    auth = make_auth(FakeSession({}), input_bridge=NoUserBridge())
    events: list[str] = []

    with (
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_restore_session", return_value=None),
        patch.object(
            auth,
            "_graphql_response",
            side_effect=lambda *_args, **_kwargs: events.append("register") or ({}, "AU"),
        ),
        patch.object(auth, "_access_token", return_value="device-access"),
        pytest.raises(RuntimeError, match=NO_USER_MESSAGE),
    ):
        auth.authenticate()

    assert events == []


def test_concurrent_headers_renew_rotating_refresh_token_once(tmp_path: Path) -> None:
    import threading
    import time

    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "first-refresh", "method": "pairing"},
    )
    auth = make_auth(FakeSession({}), session_file=session_file, authorization="Bearer first-access")
    auth._client_key = "public-test-value"
    auth._session_refresh_token = "first-refresh"
    auth._saved_refresh_token = "first-refresh"
    auth._token_expires_at = time.time() + 10

    start_barrier = threading.Barrier(4)
    refresh_calls: list[str] = []

    def fake_graphql(
        endpoint: str,
        operation: str,
        query: str,
        variables: dict[str, object],
        token: str,
    ) -> dict[str, object]:
        del endpoint, query, token
        assert operation == "refreshToken"
        refresh_token = str(variables["input"]["refreshToken"])  # type: ignore[index]
        refresh_calls.append(refresh_token)
        time.sleep(0.05)
        return sdk_payload("second-access", "second-refresh", expires_in=14_400)

    auth._graphql = fake_graphql  # type: ignore[method-assign]

    results: list[dict[str, str]] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            start_barrier.wait(timeout=5)
            results.append(auth.headers())
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert refresh_calls == ["first-refresh"]
    assert results == [{"Authorization": "Bearer second-access"}] * 4


def test_authenticate_and_renew_token_use_consistent_lock_order(tmp_path: Path) -> None:
    import threading
    import time

    session_file = session_file_config(
        tmp_path / "dsnp-session.json",
        {"refresh_token": "saved-refresh", "method": "pairing"},
    )
    auth = make_auth(FakeSession({}), session_file=session_file, authorization="Bearer first-access")
    auth._client_key = "public-test-value"
    auth._session_refresh_token = "first-refresh"
    auth._saved_refresh_token = "saved-refresh"
    auth._token_expires_at = time.time() + 10

    renew_entered = threading.Event()
    errors: list[BaseException] = []

    def fake_graphql(
        endpoint: str,
        operation: str,
        query: str,
        variables: dict[str, object],
        token: str,
    ) -> dict[str, object]:
        del endpoint, operation, query, variables, token
        renew_entered.set()
        time.sleep(0.05)
        return sdk_payload("renewed-access", "renewed-refresh", expires_in=14_400)

    def run_renew() -> None:
        try:
            auth.headers()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def run_authenticate() -> None:
        try:
            assert renew_entered.wait(timeout=5)
            auth.authenticate()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with (
        patch.object(auth, "_web_client", return_value=("client-id", "client-key")),
        patch.object(auth, "_set_bamsdk_headers"),
        patch.object(auth, "_graphql", side_effect=fake_graphql),
    ):
        t_renew = threading.Thread(target=run_renew)
        t_auth = threading.Thread(target=run_authenticate)
        t_renew.start()
        t_auth.start()
        t_renew.join(timeout=5)
        t_auth.join(timeout=5)

    assert not t_renew.is_alive()
    assert not t_auth.is_alive()
    assert errors == []
