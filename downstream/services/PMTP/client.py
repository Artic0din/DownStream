"""Paramount+ API client, `at`-token signing, URL redaction, and single-jar cookies."""

from __future__ import annotations

import base64
import os
import re
import time
from collections.abc import Mapping
from copy import copy
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from downstream.downloader.core.utils import run_proxy

from downstream.services._common.provider_http import raise_if_outage, request as provider_request

from .pairing import is_paramount_domain


API_HEADERS = {"Accept": "application/json, text/plain, */*", "Referer": "https://www.paramountplus.com/"}

# Public AES-256-CBC key shipped in the Paramount+ Android app for signing the `at` query parameter
# (search "[r1 / 2] = (byte) (Character.digit(" in jadx).
_AT_TOKEN_KEY = bytes.fromhex("302a6a0d70a7e9b967f91d39fef3e387816e3095925ae4537bce96063311f9c5")
_AT_QUERY = re.compile(r"([?&]at=)[^&\s'\")]+")
_RETRY_STATUS = re.compile(r"too many (\d{3}) error responses")
_PROBE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
)


class LoginStatusForbiddenError(ValueError):
    """Login status answered 403, a region or proxy block rather than a verdict on the session."""


class _TimedSession(requests.Session):
    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", 30)
        return super().request(method, url, **kwargs)


def redact_at_token(value: object) -> str:
    """Return text with the encrypted `at` query parameter scrubbed; requests embeds full URLs in errors."""
    return _AT_QUERY.sub(r"\1[REDACTED]", str(value))


def exhausted_retry_status(error: BaseException) -> str | None:
    """Return the HTTP status behind a RetryError (which carries no response), or None for other errors."""
    match = _RETRY_STATUS.search(str(error)) if isinstance(error, requests.exceptions.RetryError) else None
    return match.group(1) if match else None


def loggable_url(url: str) -> str:
    """Return scheme/host/path only so signed queries and userinfo stay out of logs."""
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return "<invalid URL>"
    return urlunsplit((parsed_url.scheme, parsed_url.netloc.rpartition("@")[-1], parsed_url.path, "", ""))


def generate_at_token(app_secret: str) -> str:
    """Encrypt the current timestamp and 16-byte app secret into a Paramount+ `at` query token."""
    if not isinstance(app_secret, str) or len(app_secret) != 16:
        raise EnvironmentError("app_secret must be 16 bytes long (32 hex characters). Check your config.yaml.")
    timestamp_ms = time.time_ns() // 1_000_000
    plaintext = f"{timestamp_ms}|{app_secret}"
    iv = os.urandom(16)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(_AT_TOKEN_KEY), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    package = len(iv).to_bytes(2, "big") + iv + ciphertext
    return base64.b64encode(package).decode("utf-8")


# No retries: a repeated licence POST can use up another licence, and retry logs would carry signed probe URLs.
def build_single_shot_session(session: Any, *, user_agent: str | None) -> requests.Session:
    """Build a non-retrying session pinned to the run proxy for licence POSTs and signed probes."""
    client = _TimedSession()
    client.headers.update({"User-Agent": user_agent, **API_HEADERS})
    client.trust_env = bool(getattr(session, "trust_env", True))
    verify = getattr(session, "verify", None)
    if verify:
        client.verify = verify
    proxies = getattr(session, "proxies", None) or {}
    proxy_value = proxies.get("all") or proxies.get("https") or proxies.get("http") or None
    if proxy_value:
        client.proxies.update({"http": proxy_value, "https": proxy_value})
        run_proxy.pin(client)
    elif client.trust_env is False and client.verify is True:
        client.verify = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True
    return client


def filter_paramount_cookies(cookies: CookieJar | None) -> requests.cookies.RequestsCookieJar:
    """Return a copy of only Paramount+-domain cookies from a CookieJar or RnetCookieAdapter."""
    selected = requests.cookies.RequestsCookieJar()
    if cookies is not None:
        source = getattr(cookies, "jar", cookies)
        for cookie in source:
            if is_paramount_domain(cookie.domain):
                selected.set_cookie(copy(cookie))
    return selected


def has_auth_cookie(cookies: CookieJar | None) -> bool:
    """Return True when the cookie collection carries a non-empty CBS_COM session cookie."""
    return cookies is not None and any(cookie.name == "CBS_COM" and bool(cookie.value) for cookie in cookies)


def replace_paramount_cookies(target: Any, cookies: CookieJar) -> None:
    """Replace only Paramount+-domain cookies on a RequestsCookieJar or RnetCookieAdapter."""
    source = getattr(target, "jar", target)
    for cookie in list(source):
        if is_paramount_domain(cookie.domain):
            target.clear(cookie.domain, cookie.path, cookie.name)
    target.update(filter_paramount_cookies(cookies))


def cookie_jar_from_state(value: object) -> requests.cookies.RequestsCookieJar | None:
    """Parse and validate persisted Paramount+ cookie dictionaries into a RequestsCookieJar."""
    if not isinstance(value, list):
        return None
    jar = requests.cookies.RequestsCookieJar()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Paramount+ saved cookie is invalid")
        name = item.get("name")
        cookie_value = item.get("value")
        domain = item.get("domain")
        path = item.get("path")
        expires = item.get("expires")
        secure = item.get("secure")
        domain_specified = item.get("domain_specified", True)
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(cookie_value, str)
            or not isinstance(domain, str)
            or not domain
            or not isinstance(path, str)
            or not path
            or (expires is not None and (not isinstance(expires, int) or isinstance(expires, bool)))
            or not isinstance(secure, bool)
            or not isinstance(domain_specified, bool)
            or not is_paramount_domain(domain)
        ):
            raise ValueError("Paramount+ saved cookie is invalid")
        cookie = requests.cookies.create_cookie(
            name=name,
            value=cookie_value,
            domain=domain,
            path=path,
            expires=expires,
            secure=secure,
        )
        cookie.domain_specified = domain_specified
        jar.set_cookie(cookie)
    return jar


class ParamountClient:
    """Owns Paramount+ API transport, `at` signing, redaction, and single-jar cookie installation."""

    def __init__(self, session: Any, single_shot_session: Any, *, app_secret: str, log: Any) -> None:
        self.session = session
        self.single_shot_session = single_shot_session
        self.app_secret = app_secret
        self.log = log

    def at_token(self) -> str:
        return generate_at_token(self.app_secret)

    def params(self, extra: Mapping[str, object] | None = None) -> dict[str, object]:
        result: dict[str, object] = dict(extra) if extra else {}
        result["at"] = self.at_token()
        return result

    def send(self, method: str, url: str, *, single_shot: bool = False, **kwargs: Any) -> requests.Response:
        """Send an API call through the retrying core session or non-retrying single-shot session.

        Every `requests.RequestException` keeps its type with the `at` token scrubbed and no chained cause.
        """
        if single_shot:
            transport = self.single_shot_session
        else:
            transport = self.session
            kwargs["headers"] = {**API_HEADERS, **kwargs.get("headers", {})}
        try:
            return getattr(transport, method)(url, **kwargs)
        except requests.RequestException as error:
            raise type(error)(redact_at_token(error)) from None

    @staticmethod
    def check_status(response: requests.Response, operation: str) -> None:
        # raise_for_status() embeds the full request URL, including the `at` token.
        if response.status_code >= 400:
            raise requests.HTTPError(
                f"Paramount+ {operation} failed with HTTP {response.status_code}", response=response
            )

    # Paramount+ pairing has no renewal endpoint, so the saved cookie is checked instead of renewed.
    def check_login_status(self, status_url: str | None) -> bool:
        headers = {**API_HEADERS, "Cache-Control": "no-cache", "Accept-Encoding": "gzip"}
        # Worded without "login": the API reads that word as a sign-in failure and stops retrying.
        response = provider_request(
            self.session,
            "GET",
            status_url,
            service="Paramount+",
            operation="account check",
            params=self.params({"locale": "en-us"}),
            headers=headers,
        )
        if response.status_code == 401:
            self.log.debug("Login status check returned HTTP 401")
            return False
        raise_if_outage(response, service="Paramount+", operation="account check")
        if response.status_code != 200:
            message = f"Paramount+ login status failed with HTTP {response.status_code}"
            raise LoginStatusForbiddenError(message) if response.status_code == 403 else ValueError(message)
        try:
            data = response.json()
        except (TypeError, ValueError):
            raise ValueError("Paramount+ returned an invalid login status response") from None
        if not isinstance(data, dict):
            raise ValueError("Paramount+ returned an invalid login status response")

        if not data.get("isLoggedIn"):
            self.log.debug("Session invalid or user not logged in.")
            return False

        self.log.debug(" + Successfully logged in.")
        self.log.info(f" + Session started for: {data.get('maskedEmail', 'Unknown')}")

        cbs_info = data.get("cbsPackageInfo")
        if isinstance(cbs_info, list) and len(cbs_info) > 0 and isinstance(cbs_info[0], dict):
            if cbs_info[0].get("planType") == "ads":
                self.log.info(" + User has standard with ads plan.")
            else:
                plan_type = f"{cbs_info[0].get('planType', 'Unknown')} plan"
                self.log.info(f" + User has {plan_type}.")

        return True

    def install_cookies(self, cookies: CookieJar, *, status_url: str | None) -> bool:
        """Install Paramount+ cookies onto `session.cookies`, rolling back if verification fails."""
        selected = filter_paramount_cookies(cookies)
        if not has_auth_cookie(selected):
            return False
        previous = filter_paramount_cookies(self.session.cookies)
        accepted = False
        try:
            replace_paramount_cookies(self.session.cookies, selected)
            accepted = self.check_login_status(status_url)
            return accepted
        finally:
            if not accepted:
                replace_paramount_cookies(self.session.cookies, previous)

    def probe_manifest_candidate(self, candidate_url: str, *, timeout: int = 10) -> bool:
        """Probe a signed `cenc_` manifest URL once without retries or URL leakage in logs."""
        try:
            response = self.single_shot_session.get(
                candidate_url,
                headers={"Accept": "*/*", "User-Agent": _PROBE_USER_AGENT},
                timeout=timeout,
            )
            self.log.debug("%s ---> HTTP %s", loggable_url(candidate_url), response.status_code)
            return response.status_code == 200
        except requests.RequestException as exc:
            # requests exception messages embed the failed URL; log only the exception type name.
            self.log.debug("%s ---> request failed: %s", loggable_url(candidate_url), type(exc).__name__)
            return False
