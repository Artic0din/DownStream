"""HBO Max Android TV device pairing."""

from __future__ import annotations

from typing import cast
from urllib.parse import urlsplit

import requests


JsonObject = dict[str, object]
PAIRING_TIMEOUT = 600
POLL_INTERVAL = 5
REQUEST_TIMEOUT = 30


def _object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"HBO Max returned invalid {name}")
    return cast(JsonObject, value)


def _list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"HBO Max returned invalid {name}")
    return value


def _string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"HBO Max returned invalid {name}")
    return value


def _provider_url(value: object, name: str, domains: tuple[str, ...]) -> str:
    url = _string(value, f"{name} URL")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname is None
        or not any(parsed.hostname == domain or parsed.hostname.endswith(f".{domain}") for domain in domains)
        or parsed.username
        or parsed.password
    ):
        raise ValueError(f"HBO Max {name} URL is invalid")
    return url


class DevicePairing:
    def __init__(
        self,
        session: requests.Session,
        *,
        base_url: str,
        realm: str,
        headers: dict[str, str],
    ) -> None:
        self._session = session
        self._base_url = _provider_url(base_url, "pairing API", ("discomax.com",)).rstrip("/")
        self._realm = _string(realm, "pairing realm")
        self._headers = headers.copy()
        self._login_url = ""
        self.code = ""
        self.approval_url = ""
        self.expires_in = PAIRING_TIMEOUT
        self.interval = POLL_INTERVAL

    def start(self) -> None:
        anonymous = self._request(
            "GET",
            f"{self._base_url}/token",
            headers=self._headers,
            params={"realm": self._realm},
        )
        token = _string(
            _object(
                _object(anonymous.get("data"), "anonymous token data").get("attributes"), "anonymous token attributes"
            ).get("token"),
            "anonymous token",
        )
        headers = {**self._headers, "Authorization": f"Bearer {token}"}
        bootstrap = self._request(
            "POST",
            f"{self._base_url}/session-context/headwaiter/v1/bootstrap",
            headers=headers,
            json={},
        )
        initiate_url = self._endpoint(bootstrap, "/authentication/linkDevice/initiate")
        self._login_url = self._endpoint(bootstrap, "/authentication/linkDevice/login")
        pairing = self._request("POST", initiate_url, headers=headers, json={})
        attributes = _object(_object(pairing.get("data"), "pairing data").get("attributes"), "pairing attributes")
        self.code = _string(attributes.get("linkingCode"), "pairing code")
        self.approval_url = _provider_url(
            attributes.get("targetUrl"),
            "pairing approval",
            ("hbomax.com", "max.com"),
        )
        self._headers = headers

    def poll(self) -> JsonObject | None:
        if not self.code or not self._login_url:
            raise ValueError("HBO Max pairing has not started")
        try:
            response = self._session.post(
                self._login_url,
                headers=self._headers,
                json={},
                timeout=REQUEST_TIMEOUT,
            )
        except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
            # Retrying cannot fix a TLS or proxy fault; the exception text carries the URL.
            raise ValueError("HBO Max pairing request failed") from None
        except requests.RequestException:
            return None
        if response.status_code == 204 or response.status_code in {408, 425, 429} or response.status_code >= 500:
            return None
        if response.status_code != 200:
            raise ValueError(f"HBO Max pairing status failed with HTTP {response.status_code}")
        try:
            payload = _object(response.json(), "paired session")
            attributes = _object(
                _object(payload.get("data"), "paired session data").get("attributes"), "paired session attributes"
            )
            _string(attributes.get("token"), "paired session token")
        except (TypeError, ValueError):
            raise ValueError("HBO Max returned an invalid paired session") from None
        return payload

    def _request(self, method: str, url: str, **kwargs: object) -> JsonObject:
        try:
            response = self._session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
        except requests.RequestException:
            raise ValueError("HBO Max pairing request failed") from None
        if response.status_code != 200:
            raise ValueError(f"HBO Max pairing request failed with HTTP {response.status_code}")
        try:
            return _object(response.json(), "pairing response")
        except (TypeError, ValueError):
            raise ValueError("HBO Max returned an invalid pairing response") from None

    @staticmethod
    def _endpoint(config: JsonObject, path: str) -> str:
        routing = _object(config.get("routing"), "pairing routing")
        api_groups = _object(config.get("apiGroups"), "pairing API groups")
        matches: list[tuple[int, str]] = []
        for raw_endpoint in _list(config.get("endpoints"), "pairing endpoints"):
            endpoint = _object(raw_endpoint, "pairing endpoint")
            prefix = _string(endpoint.get("path"), "pairing endpoint path")
            if path != prefix and not path.startswith(prefix):
                continue
            group = _object(api_groups.get(_string(endpoint.get("apiGroup"), "pairing API group")), "pairing API group")
            try:
                base_url = _string(group.get("baseUrl"), "pairing API base URL").format(**routing)
            except (KeyError, ValueError):
                raise ValueError("HBO Max returned invalid pairing routing") from None
            matches.append((len(prefix), _provider_url(base_url, "pairing API", ("discomax.com",))))
        if not matches:
            raise ValueError(f"HBO Max pairing bootstrap omitted {path}")
        return f"{max(matches)[1].rstrip('/')}{path}"
