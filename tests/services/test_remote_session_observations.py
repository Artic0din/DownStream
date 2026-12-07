"""A remote session keeps its bridge after login, and the core accepts later observations.

After ``authenticate()`` returns, the core marks the bridge AUTHENTICATED and
``InputBridge.set_authentication_observation`` still accepts a report. Services
report state while listing titles or recovering a session, so every such report
must reach the bridge, while a cancelled or failed session keeps raising. A
request with no user must still stop before a provider pairing step. These tests
use the core's real InputBridge.
"""

from pathlib import Path
from typing import Any
from types import SimpleNamespace

import pytest

from downstream.downloader.core.api.input_bridge import AuthStatus, InputBridge
from downstream.downloader.core.authentication import AuthenticationObservation, AuthenticationState
from downstream.downloader.core.services import load_service

ROOT = Path(__file__).resolve().parents[2] / "downstream" / "services"
# AUBC and DSNP observe only inside authenticate(), which finishes before the bridge refuses.
OBSERVING_AFTER_LOGIN = (
    "AMZN",
    "ATVP",
    "BINGE",
    "HAYU",
    "HMAX",
    "NF",
    "NINE",
    "PMTP",
    "SBS",
    "SEVEN",
    "STAN",
    "TEN",
)
OBSERVATION = AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies")


def _authenticated_bridge() -> InputBridge:
    bridge = InputBridge()
    bridge.login_status = AuthStatus.AUTHENTICATED
    return bridge


def _service(tag: str, bridge: InputBridge) -> Any:
    service = object.__new__(load_service(ROOT / tag / "__init__.py"))
    service._input_bridge = bridge
    return service


@pytest.mark.parametrize("tag", OBSERVING_AFTER_LOGIN)
def test_observation_after_login_is_published(tag: str) -> None:
    bridge = _authenticated_bridge()

    _service(tag, bridge).observe_authentication(OBSERVATION)

    assert bridge.get_authentication_observation() == OBSERVATION


@pytest.mark.parametrize("tag", OBSERVING_AFTER_LOGIN)
def test_observation_still_stops_a_cancelled_session(tag: str) -> None:
    bridge = _authenticated_bridge()
    bridge.cancel()

    with pytest.raises(RuntimeError, match="no longer active"):
        _service(tag, bridge).observe_authentication(OBSERVATION)


@pytest.mark.parametrize("tag", OBSERVING_AFTER_LOGIN)
def test_observation_still_stops_a_failed_session(tag: str) -> None:
    bridge = InputBridge()
    bridge.login_status = AuthStatus.FAILED

    with pytest.raises(RuntimeError, match="no longer active"):
        _service(tag, bridge).observe_authentication(OBSERVATION)


@pytest.mark.parametrize("tag", OBSERVING_AFTER_LOGIN)
def test_observation_while_logging_in_is_still_published(tag: str) -> None:
    bridge = InputBridge()

    _service(tag, bridge).observe_authentication(OBSERVATION)

    assert bridge.get_authentication_observation() == OBSERVATION


class _Response:
    status_code = 200

    def __init__(self, payload: object) -> None:
        self._payload = payload

    def json(self) -> object:
        return self._payload

    def raise_for_status(self) -> None:
        return None


def test_atvp_title_lookup_succeeds_in_an_authenticated_remote_session() -> None:
    service = _service("ATVP", _authenticated_bridge())
    service.config = {"endpoints": {"show": "{api}/uts/v3/shows/{id}"}}
    service.api_base = "https://uts-api.itunes.apple.com"
    service.api_params = {}
    service.title_id = "umc.cmc.1"
    service._developer_token = "developer"
    service._user_token = "user"
    service.session = SimpleNamespace(
        get=lambda *_args, **_kwargs: _Response({"data": {"content": {"id": "umc.cmc.1"}}})
    )

    assert service._content("show") == ({"id": "umc.cmc.1"}, [])


def test_stan_cookie_fallback_completes_in_an_authenticated_remote_session() -> None:
    service = _service("STAN", _authenticated_bridge())
    service.config = {}
    service._endpoints = {}
    service._stream_leases = []
    service._stream_cleanups = []
    auth = service._build_auth()
    cookies = object()
    auth.replace_snapshot(paired=True, session_value="rejected")
    auth.set_fallback_cookies(cookies)  # type: ignore[arg-type]
    auth.cookie_session_value = lambda _cookies: "cookie-session"  # type: ignore[method-assign]
    adopted: list[str] = []
    auth.authenticate_cookies = lambda _cookies, value, **_kwargs: adopted.append(value)  # type: ignore[method-assign]

    assert auth.fallback_to_cookies("rejected") is True
    assert adopted == ["cookie-session"]


def test_user_presence_check_allows_a_pairing_after_login() -> None:
    from downstream.services._common.session_files import ensure_user_present

    ensure_user_present(_authenticated_bridge())


def test_user_presence_check_allows_a_pairing_while_logging_in() -> None:
    from downstream.services._common.session_files import ensure_user_present

    ensure_user_present(InputBridge())


@pytest.mark.parametrize("tag", ["SBS", "STAN", "TEN"])
def test_request_without_a_user_asks_the_provider_for_no_pairing_code(tag: str, provider_requests: list[str]) -> None:
    import requests
    from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge

    service = _service(tag, NoUserBridge())
    service.session = requests.Session()
    service.config = {}
    service._endpoints = {}

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        if tag == "STAN":
            service._build_auth().pair_interactively()
        else:
            service._pair_interactively()

    assert provider_requests == []
