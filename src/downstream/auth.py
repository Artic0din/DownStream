"""Authentication and strict scope separation between application bearer tokens and `*arr` keys."""

from __future__ import annotations

import hmac
from typing import Annotated, Literal

from fastapi import HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader, APIKeyQuery, HTTPAuthorizationCredentials, HTTPBearer

from downstream.settings import RuntimeSettings, hash_secret

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    description="Application bearer token for `/api/v1/*` routes.",
)
arr_header_scheme = APIKeyHeader(
    name="X-Api-Key",
    auto_error=False,
    scheme_name="ArrApiKeyHeader",
    description="Dedicated `*arr` API key header limited to indexer and download-client routes.",
)
arr_query_scheme = APIKeyQuery(
    name="apikey",
    auto_error=False,
    scheme_name="ArrApiKeyQuery",
    description="Dedicated `*arr` API key query parameter limited to indexer and download-client routes.",
)


def _matches_digest(candidate: str | None, expected_digest: bytes | None) -> bool:
    if not candidate or expected_digest is None:
        return False
    return hmac.compare_digest(hash_secret(candidate), expected_digest)


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization")
    if not auth_header:
        return None
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    stripped = token.strip()
    return stripped or None


def _all_api_key_values(request: Request) -> list[str]:
    raw_values = [
        *request.headers.getlist("x-api-key"),
        *request.query_params.getlist("apikey"),
    ]
    return [value.strip() for value in raw_values if value.strip()]


def require_bearer_auth(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)] = None,
) -> Literal["application"]:
    """Authenticate application clients via `Authorization: Bearer <token>`.

    Explicitly rejects `*arr` API keys presented on any transport with HTTP 403 so `*arr`
    credentials can never unlock application, configuration, or secret-management routes.
    """
    settings: RuntimeSettings = request.app.state.settings
    bearer_token = (
        credentials.credentials.strip()
        if credentials is not None and credentials.scheme.lower() == "bearer"
        else None
    )

    if _matches_digest(bearer_token, settings.api_token_hash):
        return "application"

    arr_candidates = [
        *([] if bearer_token is None else [bearer_token]),
        *_all_api_key_values(request),
    ]
    if any(_matches_digest(candidate, settings.arr_api_key_hash) for candidate in arr_candidates):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="arr API key is restricted to indexer and download-client routes",
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Valid bearer token required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_arr_api_key(
    request: Request,
    header_key: Annotated[str | None, Security(arr_header_scheme)] = None,
    query_key: Annotated[str | None, Security(arr_query_scheme)] = None,
) -> Literal["arr"]:
    """Authenticate `*arr` clients via `X-Api-Key` header or `apikey` query parameter.

    Rejects duplicate/conflicting keys with HTTP 401 and rejects the application bearer token
    (on any transport) with HTTP 403 to enforce strict scope separation in both directions.
    """
    del header_key, query_key  # Declared for OpenAPI security schemes; full lists read below.
    settings: RuntimeSettings = request.app.state.settings

    key_values = _all_api_key_values(request)
    bearer_token = _extract_bearer_token(request)

    app_candidates = [
        *([] if bearer_token is None else [bearer_token]),
        *key_values,
    ]
    if any(_matches_digest(candidate, settings.api_token_hash) for candidate in app_candidates):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Application bearer token cannot access arr-only routes; use the dedicated arr API key",
        )

    if len(key_values) > 1:
        first_digest = hash_secret(key_values[0])
        if any(not hmac.compare_digest(first_digest, hash_secret(val)) for val in key_values[1:]):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Conflicting arr API keys supplied",
            )

    if settings.arr_api_key_hash is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="arr API key authentication is not configured",
        )

    supplied_key = key_values[0] if key_values else None
    if _matches_digest(supplied_key, settings.arr_api_key_hash):
        return "arr"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Valid arr API key required",
    )
