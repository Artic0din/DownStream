from __future__ import annotations

from collections import deque

import pytest

from BINGE.pairing import DevicePairing, OAuthRenewalDeniedError, OAuthTokens


DEVICE_CODE_URL = "https://auth.streamotion.com.au/oauth/device/code"
TOKEN_URL = "https://auth.streamotion.com.au/oauth/token"


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = deque(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.responses.popleft()


def pairing(session: FakeSession) -> DevicePairing:
    return DevicePairing(
        session,
        device_code_url=DEVICE_CODE_URL,
        token_url=TOKEN_URL,
        client_id="public-client-id",
        audience="streamotion.com.au",
        scope="openid offline_access drm:low",
    )


def test_device_pairing_starts_and_polls_until_approved() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "device_code": "device-code",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://auth.streamotion.com.au/activate",
                "verification_uri_complete": "https://auth.streamotion.com.au/activate?user_code=ABCD-EFGH",
                "expires_in": 900,
                "interval": 5,
            }
        ),
        FakeResponse(
            {"error": "authorization_pending", "error_description": "User has yet to authorize device code."},
            status_code=403,
        ),
        FakeResponse(
            {
                "access_token": "approved-access-token",
                "refresh_token": "unused-refresh-token",
                "id_token": "unused-id-token",
                "scope": "openid offline_access drm:low",
                "token_type": "Bearer",
                "expires_in": 7200,
            }
        ),
    )
    device_pairing = pairing(session)

    device_pairing.start()

    assert device_pairing.code == "ABCD-EFGH"
    assert device_pairing.approval_url == "https://auth.streamotion.com.au/activate?user_code=ABCD-EFGH"
    assert device_pairing.expires_in == 900
    assert device_pairing.interval == 5
    assert device_pairing.poll() is None
    tokens = device_pairing.poll()
    assert tokens is not None
    assert tokens.access_token == "approved-access-token"
    assert tokens.refresh_token
    assert session.calls == [
        (
            DEVICE_CODE_URL,
            {
                "data": {
                    "client_id": "public-client-id",
                    "audience": "streamotion.com.au",
                    "scope": "openid offline_access drm:low email",
                },
                "timeout": 10,
            },
        ),
        (
            TOKEN_URL,
            {
                "data": {
                    "client_id": "public-client-id",
                    "device_code": "device-code",
                    "scope": "openid offline_access drm:low",
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                "timeout": 10,
            },
        ),
        (
            TOKEN_URL,
            {
                "data": {
                    "client_id": "public-client-id",
                    "device_code": "device-code",
                    "scope": "openid offline_access drm:low",
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                "timeout": 10,
            },
        ),
    ]


def test_device_pairing_renews_with_the_saved_refresh_token() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "access_token": "renewed-access-token",
                "id_token": "renewed-id-token",
                "scope": "openid offline_access drm:low",
                "token_type": "Bearer",
                "expires_in": 7200,
            }
        )
    )

    tokens = pairing(session).renew("saved-refresh-token")

    assert tokens == OAuthTokens(
        access_token="renewed-access-token",
        refresh_token="saved-refresh-token",
    )
    assert session.calls == [
        (
            TOKEN_URL,
            {
                "data": {
                    "client_id": "public-client-id",
                    "grant_type": "refresh_token",
                    "refresh_token": "saved-refresh-token",
                    "scope": "openid offline_access drm:low",
                },
                "timeout": 10,
            },
        )
    ]


def test_device_pairing_reports_a_denied_session_renewal() -> None:
    session = FakeSession(FakeResponse({"error": "invalid_grant"}, status_code=403))

    with pytest.raises(OAuthRenewalDeniedError):
        pairing(session).renew("revoked-refresh-token")


def test_device_pairing_preserves_a_transient_session_renewal_failure() -> None:
    session = FakeSession(FakeResponse({"error": "server_error"}, status_code=503))

    with pytest.raises(ValueError, match="could not be renewed") as error:
        pairing(session).renew("saved-refresh-token")

    assert not isinstance(error.value, OAuthRenewalDeniedError)


def test_device_pairing_rejects_an_untrusted_approval_url() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "device_code": "device-code",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://attacker.example/activate",
                "expires_in": 900,
                "interval": 5,
            }
        )
    )

    with pytest.raises(ValueError, match="invalid approval URL"):
        pairing(session).start()


def test_device_pairing_reports_a_denied_code() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "device_code": "device-code",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://auth.streamotion.com.au/activate",
                "expires_in": 900,
                "interval": 5,
            }
        ),
        FakeResponse({"error": "access_denied"}, status_code=403),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="denied or expired"):
        device_pairing.poll()
