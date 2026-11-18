from __future__ import annotations

import base64
import logging
import os
import re
import time
import traceback
import uuid
from collections.abc import Generator as GeneratorABC
from contextlib import contextmanager
from copy import copy
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Generator, Optional, Union
from urllib.parse import urljoin, urlsplit, urlunsplit

import click
import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from langcodes import Language

from unshackle.core.authentication import AuthenticationFailure, AuthenticationObservation, AuthenticationState
from unshackle.core.cdm.detect import is_playready_cdm, is_widevine_cdm
from unshackle.core.constants import AnyTrack
from unshackle.core.manifests import DASH, HLS
from unshackle.core.search_result import SearchResult
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks
from unshackle.core.utilities import is_close_match
from unshackle.core.utils import run_proxy

import retry_log_filter  # noqa: F401
from session_files import (
    SessionFileBusyError,
    ensure_outside_repository,
    ensure_user_active,
    ensure_user_present,
    exclusive_session_lock,
    publish_observation_unless_logged_in,
    read_private_json,
    write_private_json_or_warn,
)

from .pairing import DevicePairing, PairedSession, is_paramount_domain

_AT_QUERY = re.compile(r"([?&]at=)[^&\s'\")]+")
_RETRY_STATUS = re.compile(r"too many (\d{3}) error responses")
_API_HEADERS = {"Accept": "application/json, text/plain, */*", "Referer": "https://www.paramountplus.com/"}


def _redact(value: object) -> str:
    """Text with the encrypted `at` query value removed; requests embeds full URLs in its errors."""
    return _AT_QUERY.sub(r"\1[REDACTED]", str(value))


def _exhausted_retry_status(error: BaseException) -> Optional[str]:
    """The HTTP status behind a RetryError, which carries no response; None for any other error."""
    match = _RETRY_STATUS.search(str(error)) if isinstance(error, requests.exceptions.RetryError) else None
    return match.group(1) if match else None


class _RedactAtToken(logging.Filter):
    """urllib3 logs the path and query of each retry; the session retries API calls, so strip the `at` token there."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact(record.getMessage())
        record.args = None
        return True


# Logger filters do not reach child loggers, so each urllib3 logger that prints a request URL is named.
for _urllib3_logger in ("urllib3.connectionpool", "urllib3.util.retry"):
    logging.getLogger(_urllib3_logger).addFilter(_RedactAtToken())


class _PartialSectionError(EnvironmentError):
    """A section listing failed after some items were already fetched.

    Distinct from a plain EnvironmentError so _fetch_from_configs can tell a
    real mid-pagination failure (worth re-raising when nothing recovers) from
    an unrelated config error (legacy silent fallback)."""


class _LoginStatusForbiddenError(ValueError):
    """Login status answered 403, a region or proxy block rather than a verdict on the session."""


class PMTP(Service):
    """
    Service code for Paramount+ streaming service (https://paramountplus.com).

    Authorization: Android TV pairing or exported Paramount+ cookies
    Security Levels:
    - WV L1 2160p DDP5.1 Atmos, L3: up to 1080p DDP5.1 Atmos
    - PR SL3000/SL2000: up to 4K DDP5.1 Atmos

    --updated at 05-11-2026

    Use the url from web page for Movies, Tv Show, Single Episode and Sports Playback.
    """

    ALIASES = ("pmtp", "paramountplus", "paramount+")
    AUTH_METHODS = ("pairing", "cookies")
    GEOFENCE = (
        "US",
        "GB",
        "AU",
        "AT",
        "FR",
        "DE",
        "IT",
        "IE",
        "CH",
        "CA",
        "MX",
        "AR",
        "BO",
        "BR",
        "CL",
        "CO",
        "CR",
        "DO",
        "EC",
        "SV",
        "GT",
        "HN",
        "NI",
        "PA",
        "PY",
        "PE",
        "UY",
        "VE",
        "SE",
        "FI",
        "DK",
        "NO",
    )
    ANONYMOUS_SEARCH = False

    TITLE_RE = r"https?://(?:[a-z0-9-]+\.)*paramountplus\.com(?:/[a-z]{2})?/(?P<type>movies|shows)/(?:video/)?(?P<p1>[a-zA-Z0-9_-]+)(?:/(?P<p2>[a-zA-Z0-9_-]+))?"

    @staticmethod
    @click.command(name="PMTP", short_help="https://paramountplus.com")
    @click.argument("title", type=str, required=True)
    @click.option("-r", "--region", default=None, help="Specify region (us, intl). Auto-detects if omitted.")
    @click.option("-c", "--clips", is_flag=True, default=False, help="Download clips instead of full episodes")
    @click.pass_context
    def cli(ctx, **kwargs):
        return PMTP(ctx, **kwargs)

    def __init__(self, ctx, title: str, region: str = None, clips: bool = False):
        self.title = title
        self.clips = clips
        self.region = region

        # super().__init__ wires up self.config, self.log, self.session (rnet TLS),
        # self.cache, self.title_cache, self.request_input, self.current_region,
        # and builds self.track_request from the global `dl` flags.
        super().__init__(ctx)

        self.cdm = ctx.obj.cdm

        self.is_playready = is_playready_cdm(self.cdm)
        self.is_widevine = is_widevine_cdm(self.cdm)

        if self.is_playready:
            self.log.info(" + PlayReady CDM detected")
        elif self.is_widevine:
            self.log.info(" + Widevine CDM detected")

        if self.config is None:
            raise EnvironmentError("config.yaml is missing for this service.")

        proxies = getattr(self.session, "proxies", None) or {}
        proxy_value = proxies.get("all") or proxies.get("https") or proxies.get("http") or None

        class _TimedSession(requests.Session):
            def request(self, method, url, **kwargs):
                kwargs.setdefault("timeout", 30)
                return super().request(method, url, **kwargs)

        self.client = _TimedSession()
        self.client.headers.update(
            {
                "User-Agent": self.config.get(
                    "user_agent",
                    "Paramount+/17.1.1 (com.cbs.app; build:420000873; Android SDK 34; androidphone; SM-S911B) okhttp/5.5.0",
                ),
                **_API_HEADERS,
            }
        )
        if proxy_value:
            self.client.proxies.update({"http": proxy_value, "https": proxy_value})
            run_proxy.pin(self.client)

        self.region = None
        self.app_secret = None  # set from config by _apply_region, never hardcoded
        region_override = self._map_region_override(region)
        if region_override:
            # An explicit override must be backed by its own region section;
            # otherwise the endpoint fallback below would pair this region's
            # secret and user agent with another region's endpoints.
            if region_override not in self.config.get("regions", {}):
                self._fail(f" - No configuration found for region {region_override}")
            self.country = None
            self.log.info(f" + Region override: {region_override}")
            self._apply_region(region_override)
        else:
            self.country = None
            try:
                self.log.info("Auto-detecting region...")
                ip_info = self._send(
                    "get",
                    "https://www.intl.paramountplus.com/apps/user/ip.json",
                    headers={"User-Agent": self.client.headers["User-Agent"]},
                    timeout=30,
                ).json()
                self.country = ip_info["region"].upper() or None
            except Exception as e:
                self.log.debug(f" + Region detection failed: {e}")
            # Failed outside the handler: a guessed US platform would send a
            # non-US account to the wrong endpoints with the wrong secret.
            if self.country is None:
                self._fail(" - Could not detect the Paramount+ region. Run it again with -r/--region us or intl.")
            self.log.info(f" + Detected region: {self.country}")

            if self.country not in self.GEOFENCE:
                self._fail(f" - Paramount+ is not available in {self.country}. Run it with a specified vpn/proxy.")

            self._apply_region("US" if self.country == "US" else "INTL")

        self.session.headers.update({"User-Agent": self.client.headers["User-Agent"]})

        # Get region config
        regions = self.config.get("regions", {})

        if "regions" not in self.config:
            self._fail(" - No 'regions' section found in configuration file")

        if self.region in regions:
            region_key = self.region
        else:
            region_key = "INTL" if "INTL" in regions else "US" if "US" in regions else list(regions.keys())[0]

        self.log.info(f" + Using configuration for: {region_key}")
        self.region_config = regions[region_key]

        if not self.region_config:
            self._fail(f" - No configuration found for region {region_key}")

        self.endpoints = self.region_config.get("endpoints", {})

        # P0: irdeto session cache (content_id → response dict)
        self._session_cache: dict = {}

    _REGION_OVERRIDES = {"us": "US", "intl": "INTL"}

    def _map_region_override(self, value: Optional[str]) -> Optional[str]:
        """Map a -r/--region value to a region key, or None to auto-detect."""
        if value is None:
            return None
        mapped = self._REGION_OVERRIDES.get(value.strip().lower())
        if not mapped:
            self._fail(f" - Unknown region '{value}'. Use us or intl.")
        return mapped

    def _apply_region(self, region: str) -> None:
        """Select a region's app secret and user agent (US vs the INTL platform)."""
        self.region = region
        secret_key = "app_secret_us" if region == "US" else "app_secret_int"
        self.app_secret = self.config.get(secret_key)
        if not isinstance(self.app_secret, str):
            self._fail(f" - {secret_key} must be a string in the configuration file")
        if region != "US":
            self.client.headers["User-Agent"] = self.config.get("user_agent_int")

    def _fail(self, message: str):
        self.log.error(message)
        raise EnvironmentError(message)

    def _send(self, method: str, url: str, *, single_shot: bool = False, **kwargs: object) -> requests.Response:
        """Send an API call through the core session, which retries; a transport error keeps its type but loses the `at` token.

        `single_shot` sends through the run client instead, which never retries: a retried licence request can use up a licence.
        """
        if single_shot:
            transport = self.client
        else:
            transport = self.session
            kwargs["headers"] = {**_API_HEADERS, **kwargs.get("headers", {})}
        try:
            return getattr(transport, method)(url, **kwargs)
        except requests.RequestException as error:
            raise type(error)(_redact(error)) from None

    @staticmethod
    def _check_status(response: requests.Response, operation: str) -> None:
        # raise_for_status() puts the request URL, including the `at` token, in its message.
        if response.status_code >= 400:
            raise requests.HTTPError(
                f"Paramount+ {operation} failed with HTTP {response.status_code}", response=response
            )

    def _generate_at_token(self) -> str:

        # AES-256-CBC key (32 bytes) for token generation.
        # This is a fixed key used by Paramount+ for generating the 'at' token. search "[r1 / 2] = (byte) (Character.digit(" in jadx to find it.
        KEY = bytes.fromhex("302a6a0d70a7e9b967f91d39fef3e387816e3095925ae4537bce96063311f9c5")
        # Generate the 'at' token using the current timestamp and the app_secret.
        timestamp_ms = time.time_ns() // 1_000_000
        if not self.app_secret or len(self.app_secret) != 16:
            self._fail("app_secret must be 16 bytes long (32 hex characters). Check your config.yaml.")
        plaintext = f"{timestamp_ms}|{self.app_secret}"
        iv = os.urandom(16)  # random 16-byte IV for AES-CBC
        padder = padding.PKCS7(128).padder()  # PKCS7 padding for AES
        padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
        enc = Cipher(algorithms.AES(KEY), modes.CBC(iv)).encryptor()  # AES-256-CBC encryption
        ciphertext = enc.update(padded) + enc.finalize()
        package = len(iv).to_bytes(2, "big") + iv + ciphertext  # Package the token with IV and ciphertext
        return base64.b64encode(package).decode("utf-8")

    def search(self) -> Generator[SearchResult, None, None]:
        response = self._authenticated_get(
            url=self.endpoints["search"],
            authenticated_operation=True,
            params=self._get_params(
                {"term": self.title, "showCanVids": "false", "showBadges": "true", "termCount": "10", "locale": "en-us"}
            ),
        )
        if response.status_code != 200:
            self._fail(f" - Paramount+ search failed with HTTP {response.status_code}")
        try:
            results = response.json()
        except ValueError:
            results = None
        terms = results.get("terms") if isinstance(results, dict) else None
        if not isinstance(terms, list):
            self._fail(" - Paramount+ search returned an unexpected response")

        for result in terms:
            term_type = result.get("term_type")
            if term_type == "movie" and result.get("movie_content_id"):
                content_slug = f"/movies/video/{result['movie_content_id']}/"
            elif term_type == "show" and result.get("path"):
                content_slug = result["path"]
            else:
                # Sports, collections, other term types, and terms without an ID or path have no URL.
                continue
            content_url = urljoin(self.region_config["base_url"], content_slug)
            available_features = result.get("premiumFeatures", [])
            # search api usually returns correct premium features but result for some content doesn't have correct info, check tracks of content manually.
            yield SearchResult(
                id_=content_url or result["cms_id"],
                title=result["title"],
                description=f"Available features: {', '.join(available_features)}"
                if available_features
                else "No premium features",
                label="SERIES" if result["term_type"] == "show" else result["term_type"].upper(),
                url=content_url,
            )

    def _get_params(self, extra: dict = None) -> dict:
        """Get base parameters for API calls."""
        params = dict(extra) if extra else {}
        params["at"] = self._generate_at_token()
        return params

    def observe_authentication(self, observation: AuthenticationObservation) -> None:
        publish_observation_unless_logged_in(super().observe_authentication, self._input_bridge, observation)

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: object | None = None,
    ) -> None:
        del credential
        self.observe_authentication(
            AuthenticationObservation(AuthenticationState.READY, available_methods=self.AUTH_METHODS)
        )
        self._fallback_cookies = self._paramount_cookies(cookies)
        self._fallback_attempted = False
        self._using_paired_session = False
        if self.config.get("session_file") is None and self._install_retained_cookie_fallback():
            self.observe_authentication(
                AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="cookies")
            )
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
            return
        session_path = self._session_path()
        with self._session_file_lock(session_path):
            state = self._read_session_state(session_path)
            if state is not None:
                cookie_state = state.get("cookies")
                saved_cookies = self._cookie_jar_from_state(cookie_state)
                has_auth_cookie = saved_cookies is not None and any(
                    cookie.name == "CBS_COM" and bool(cookie.value) for cookie in saved_cookies
                )
                if has_auth_cookie:
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.SESSION_PRESENT, method="pairing")
                    )
                    if self._install_cookie_fallback(saved_cookies):
                        self._using_paired_session = True
                        self.observe_authentication(
                            AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing")
                        )
                        return
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                    )
                    if self._install_retained_cookie_fallback():
                        self.observe_authentication(
                            AuthenticationObservation(
                                AuthenticationState.FALLBACK,
                                method="pairing",
                                next_method="cookies",
                                failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                            )
                        )
                        self.observe_authentication(
                            AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies")
                        )
                        return
                elif self._install_retained_cookie_fallback():
                    self.observe_authentication(
                        AuthenticationObservation(
                            AuthenticationState.FALLBACK,
                            method="pairing",
                            next_method="cookies",
                            failure=AuthenticationFailure.APPLICATION,
                        )
                    )
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies")
                    )
                    return
            if state is not None:
                self.observe_authentication(AuthenticationObservation(AuthenticationState.REPAIRING, method="pairing"))
            paired = self._pair_interactively()
            # Raises for malformed cookies before anything is saved: a saved bad file would fail every later run.
            paired_jar = self._cookie_jar_from_state(paired.cookies)
            try:
                accepted = self._install_cookie_state(paired.cookies)
            except _LoginStatusForbiddenError:
                # A region or proxy block says nothing about the approval; never write over the saved session.
                raise
            except ValueError:
                # The check itself failed (outage, bad reply), not the approval:
                # keep the approval so the next run re-checks it instead of re-pairing.
                if paired_jar is not None:
                    self._write_session_state(session_path, {"cookies": paired.cookies})
                raise
            if not accepted:
                self.observe_authentication(
                    AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing")
                )
                if self._install_retained_cookie_fallback():
                    self.observe_authentication(
                        AuthenticationObservation(
                            AuthenticationState.FALLBACK,
                            method="pairing",
                            next_method="cookies",
                            failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
                        )
                    )
                    self.observe_authentication(
                        AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies")
                    )
                    return
                raise ValueError("Paramount+ paired session was not accepted")
            self._write_session_state(session_path, {"cookies": paired.cookies})
            self._using_paired_session = True
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="pairing"))

    def _pair_interactively(self) -> PairedSession:
        ensure_user_present(self._input_bridge)
        pairing_session = requests.Session()
        pairing_session.headers["User-Agent"] = self.config["user_agent_tv"]
        pairing_session.proxies.update(getattr(self.session, "proxies", {}))
        pairing_session.trust_env = bool(getattr(self.session, "trust_env", False))
        try:
            pairing = self._device_pairing(pairing_session)
            pairing.start()
            return self.wait_for_approval(
                f"Open {pairing.approval_url}, sign in, and enter Paramount+ code {pairing.code}",
                pairing.poll,
                timeout=pairing.expires_in,
                interval=pairing.interval,
            )
        finally:
            pairing_session.close()

    def _device_pairing(self, pairing_session: requests.Session) -> DevicePairing:
        pairing_config = self.config.get("pairing")
        if not isinstance(pairing_config, dict):
            raise ValueError("Paramount+ pairing configuration is missing")
        base_url = self.region_config.get("base_url")
        approval_url = pairing_config.get("approval_url")
        device_name = pairing_config.get("device_name")
        if not all(isinstance(value, str) and value for value in (base_url, approval_url, device_name)):
            raise ValueError("Paramount+ pairing configuration is invalid")
        return DevicePairing(
            pairing_session,
            base_url=base_url,
            approval_url=approval_url,
            device_name=device_name,
            at_token=self._generate_at_token,
            device_id=str(uuid.uuid4()),
        )

    def _install_cookie_fallback(self, cookies: CookieJar) -> bool:
        selected = self._paramount_cookies(cookies)
        if not any(cookie.name == "CBS_COM" for cookie in selected):
            return False
        previous_client = self._paramount_cookies(self.client.cookies)
        previous_manifest = self._paramount_cookies(self.session.cookies)
        accepted = False
        try:
            self._replace_paramount_cookies(self.client.cookies, selected)
            self._replace_paramount_cookies(self.session.cookies, selected)
            accepted = self._check_login_status()
            return accepted
        finally:
            if not accepted:
                self._replace_paramount_cookies(self.client.cookies, previous_client)
                self._replace_paramount_cookies(self.session.cookies, previous_manifest)

    @staticmethod
    def _paramount_cookies(cookies: CookieJar | None) -> requests.cookies.RequestsCookieJar:
        selected = requests.cookies.RequestsCookieJar()
        if cookies is not None:
            source = getattr(cookies, "jar", cookies)
            for cookie in source:
                if is_paramount_domain(cookie.domain):
                    selected.set_cookie(copy(cookie))
        return selected

    @classmethod
    def _replace_paramount_cookies(cls, target: object, cookies: CookieJar) -> None:
        source = getattr(target, "jar", target)
        for cookie in list(source):
            if is_paramount_domain(cookie.domain):
                target.clear(cookie.domain, cookie.path, cookie.name)
        target.update(cls._paramount_cookies(cookies))

    def _install_retained_cookie_fallback(self) -> bool:
        if getattr(self, "_fallback_attempted", False):
            return False
        fallback = getattr(self, "_fallback_cookies", None)
        accepted = fallback is not None and self._install_cookie_fallback(fallback)
        self._fallback_attempted = True
        if not accepted:
            return False
        self._using_paired_session = False
        return True

    def _authenticated_get(
        self,
        url: str,
        *,
        authenticated_operation: bool = False,
        **kwargs: object,
    ) -> requests.Response:
        response = self._send("get", url, **kwargs)
        if (
            getattr(self, "_authentication_recovery_pending", False)
            and authenticated_operation
            and self._authenticated_operation_succeeded(response)
        ):
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
            self._authentication_recovery_pending = False
        if not getattr(self, "_using_paired_session", False) or not self._authentication_rejected(response):
            return response
        self.observe_authentication(AuthenticationObservation(AuthenticationState.SESSION_REJECTED, method="pairing"))
        if not self._install_retained_cookie_fallback():
            return response
        self.observe_authentication(
            AuthenticationObservation(
                AuthenticationState.FALLBACK,
                method="pairing",
                next_method="cookies",
                failure=AuthenticationFailure.AUTHENTICATION_REJECTED,
            )
        )
        self._authentication_recovery_pending = True
        retried = self._send("get", url, **kwargs)
        if authenticated_operation and self._authenticated_operation_succeeded(retried):
            self.observe_authentication(AuthenticationObservation(AuthenticationState.AUTHENTICATED, method="cookies"))
            self._authentication_recovery_pending = False
        return retried

    @staticmethod
    def _authenticated_operation_succeeded(response: requests.Response) -> bool:
        if not 200 <= response.status_code < 300:
            return False
        try:
            payload = response.json()
        except (TypeError, ValueError):
            return True
        return not (isinstance(payload, dict) and payload.get("success") is False)

    @staticmethod
    def _authentication_rejected(response: requests.Response) -> bool:
        # Paramount also uses 403 for entitlement and region failures.
        return response.status_code == 401

    @staticmethod
    def _cookie_jar_from_state(value: object) -> requests.cookies.RequestsCookieJar | None:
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

    def _install_cookie_state(self, value: object) -> bool:
        jar = self._cookie_jar_from_state(value)
        return jar is not None and self._install_cookie_fallback(jar)

    def _session_path(self) -> Path:
        value = self.config.get("session_file")
        if not isinstance(value, str) or not value:
            raise ValueError("Configure services.PMTP.session_file before pairing Paramount+")
        path = Path(value).expanduser().resolve(strict=False)
        ensure_outside_repository(path, "Paramount+ session_file must be outside the service repository")
        return path

    @contextmanager
    def _session_file_lock(self, path: Path) -> GeneratorABC[None, None, None]:
        try:
            with exclusive_session_lock(
                path,
                timeout=35 * 60,
                check_active=self._check_session_wait_active,
            ):
                yield
        except SessionFileBusyError:
            raise TimeoutError("Timed out waiting for the Paramount+ session lock") from None

    def _check_session_wait_active(self) -> None:
        bridge = getattr(self, "_input_bridge", None)
        if bridge is not None:
            ensure_user_active(bridge)

    @staticmethod
    def _read_session_state(path: Path) -> dict[str, object] | None:
        try:
            value = read_private_json(path)
        except (OSError, ValueError):
            raise ValueError("Paramount+ session_file must be valid JSON in a private 0600 file") from None
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("Paramount+ session_file must contain a JSON object")
        return value

    @staticmethod
    def _write_session_state(path: Path, state: dict[str, object]) -> None:
        write_private_json_or_warn(path, state, service="PMTP")

    def _check_login_status(self) -> bool:
        status_url = self.endpoints.get("login_status")
        headers = {"Cache-Control": "no-cache", "Accept-Encoding": "gzip"}

        try:
            response = self._send(
                "get",
                status_url,
                params=self._get_params({"locale": "en-us"}),
                headers=headers,
            )
        except requests.RequestException as error:
            status = _exhausted_retry_status(error)
            if status:
                raise ValueError(f"Paramount+ login status failed with HTTP {status}") from None
            raise ValueError("Paramount+ login status request failed") from None
        if response.status_code == 401:
            self.log.debug("Login status check returned HTTP 401")
            return False
        if response.status_code != 200:
            message = f"Paramount+ login status failed with HTTP {response.status_code}"
            raise _LoginStatusForbiddenError(message) if response.status_code == 403 else ValueError(message)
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
        if isinstance(cbs_info, list) and len(cbs_info) > 0:
            if cbs_info[0].get("planType") == "ads":
                self.log.info(" + User has standard with ads plan.")
            else:
                plan_type = f"{cbs_info[0].get('planType', 'Unknown')} plan"
                self.log.info(f" + User has {plan_type}.")

        return True

    def get_titles(self) -> Titles_T:
        """Get title(s) from URL."""
        match = re.search(self.TITLE_RE, self.title)
        if not match:
            return None

        content_type = match.group("type")  # "movies" or "shows"
        p1 = match.group("p1")  # ID or slug
        is_video_url = "/video/" in self.title

        if content_type == "movies":
            return self._get_movie(p1)
        elif content_type == "shows" and not is_video_url:
            return self._get_series(p1)
        elif content_type == "shows" and is_video_url:
            return self._single_video(p1)
        else:
            return None

    def _single_video(self, content_id):
        video_cid_url = self.endpoints["single_video"].format(content_id=content_id)

        response = self._authenticated_get(
            video_cid_url,
            authenticated_operation=True,
            params=self._get_params(
                {
                    "locale": "en-us",
                }
            ),
            headers={"Cache-Control": "no-cache", "Accept-Encoding": "gzip"},
        )

        if response.status_code == 404:
            self._fail(f" - Show not found with ID: {content_id}")

        self._check_status(response, "video request")
        data = response.json()

        if not data.get("success"):
            error_msg = data.get("errors") or "Unknown error"
            self._fail(f" - Error getting show: {error_msg}")

        episodes = []

        episodes = data.get("itemList", [])

        return Series([title for title in (self._build_episode(ep) for ep in episodes) if title is not None])

    def _build_episode(self, ep: dict) -> Optional[Episode]:
        """Build an Episode from a metadata item, or None when the item is too
        incomplete to construct one (no content ID, series title, or usable
        season/episode/clip number). One bad item must not kill the whole listing."""
        content_id = ep.get("contentId") or ep.get("content_id")
        # Clips are numbered by their rail position; everything else keeps its
        # episode number, including flag-less items that _is_full_episode lets
        # into the series listing. positionNum is the fallback for odd items.
        if self._is_clip(ep):
            number = ep.get("positionNum")
        else:
            episode_num = ep.get("episodeNum")
            number = episode_num if episode_num is not None else ep.get("positionNum")
        if not content_id or number is None:
            return None
        try:
            return Episode(
                id_=content_id,
                service=self.__class__,
                title=ep.get("seriesTitle") or ep.get("series_title"),
                season=ep.get("seasonNum") or ep.get("season_number") or 0,
                number=number,
                name=ep.get("label"),
                description=ep.get("shortDescription", "") if ep.get("shortDescription") else "",
                # No year: the episode's own air year would split one season across two year folders.
                language="en",
                data=ep,
            )
        except (TypeError, ValueError) as error:
            # Skipped, never silently: a whole season can carry a label the core rejects.
            self.log.warning(f" - Skipped item {content_id}: {type(error).__name__} building its episode")
            return None

    def _get_movie(self, content_id: str):

        url = self.endpoints["movie"].format(title_id=content_id)

        params = self._get_params(
            {
                "locale": "en-us",
                "includeTrailerInfo": False,
                "packageCode": "CBS_ALL_ACCESS_AD_FREE_PACKAGE",
                "platformType": "androidphone",
                "start": 0,
                "rows": 12,
                "includeContentInfo": True,
            }
        )

        response = self._authenticated_get(url, authenticated_operation=True, params=params)

        if response.status_code == 404:
            self._fail(f" - Movie not found with ID: {content_id}")

        self._check_status(response, "movie request")
        metadata = response.json()

        if not metadata.get("success"):
            error_msg = metadata.get("errors") or "Unknown error"
            self._fail(f" - Error getting show: {error_msg}")

        data = metadata["movie"]["movieContent"]

        air_year = (data.get("_airDateISO") or "")[:4]
        year = int(air_year) if len(air_year) == 4 and air_year.isdigit() else None

        return Movies(
            [
                Movie(
                    id_=data["contentId"],
                    service=self.__class__,
                    name=metadata["movie"].get("title") or data.get("title"),
                    description=data.get("shortDescription", "") if data.get("shortDescription") else "",
                    year=year,
                    language="en",
                    data=data,
                )
            ]
        )

    def _get_series(self, content_id: str):
        """Get series episodes or clips."""
        # P0: Support numeric show ID in addition to slug

        url = self.endpoints["shows"].format(title=content_id)

        response = self._authenticated_get(
            url,
            authenticated_operation=True,
            params=self._get_params({"locale": "en-us"}),
        )

        if response.status_code == 404:
            self._fail(f" - Show not found with ID: {content_id}")

        self._check_status(response, "show request")
        data = response.json()

        if not data.get("success"):
            self._fail(f" - Error getting show: {data.get('message', 'Unknown error')}")

        # Get show_id
        show_id = None

        show_results = data.get("show", {}).get("results", [])
        for result in show_results:
            if result.get("type") == "show":
                show_id = result.get("show_id") or result.get("id")
                break

        if not show_id:
            show_id = data.get("show_id") or data.get("id")

        if not show_id:
            for key in ["cbsShowId", "showId", "seriesId"]:
                if data.get(key):
                    show_id = data[key]
                    break

        if not show_id:
            self._fail(" - Could not find show_id")

        self.log.info(f" + Found show_id: {show_id}")

        # Get seasons
        seasons = self._get_seasons(data, show_id)
        self.log.info(f" + Seasons to fetch: {seasons[:10]}{'...' if len(seasons) > 10 else ''}")

        # Determine content type based on clips flag
        clips_mode = getattr(self, "clips", False)

        if clips_mode:
            self.log.info(" + Clip mode enabled - searching for clips")

        episodes = []

        # P0: FIRST — try independent menu endpoint
        menu_configs = []
        menu_data = self._fetch_menu(show_id)
        if menu_data:
            menu_configs = self._extract_configs_from_menu(menu_data, clips_mode)

        # Fallback: try show data's showMenu (usually empty for INTL but may work for US)
        if not menu_configs:
            menu_configs = self._extract_configs_from_menu(data, clips_mode)

        menu_failure = getattr(self, "_menu_failure", None)
        if not menu_configs and menu_failure:
            # An outage must not read as a show with no titles.
            self._fail(f" - Could not load the Paramount+ menu for this show ({menu_failure}); try again later")

        if menu_configs:
            self.log.debug(f" + Found menu configs: {menu_configs}")
            episodes = self._fetch_from_configs(show_id, menu_configs, seasons, clips_mode)

        if not episodes:
            return None

        # _fetch_from_configs already dedupes by item ID, and Series sorts itself.
        return Series([title for title in (self._build_episode(ep) for ep in episodes) if title is not None])

    def _fetch_menu(self, show_id: str) -> Optional[dict]:
        """P0: Fetch show menu from independent endpoint."""

        menu_url = self.endpoints["menu"].format(show_id=show_id)
        self._menu_failure = None

        try:
            resp = self._authenticated_get(menu_url, authenticated_operation=True, params=self._get_params())
            if resp.status_code == 200:
                data = resp.json()
                if data.get("showMenu"):
                    self.log.debug(f" + Got menu from independent endpoint ({len(data['showMenu'])} items)")
                    return data
            else:
                self._menu_failure = f"HTTP {resp.status_code}"
        except Exception as e:
            status = _exhausted_retry_status(e)
            self._menu_failure = f"HTTP {status}" if status else type(e).__name__
            self.log.debug(f" + Menu endpoint failed: {_redact(e)}")
        if self._menu_failure:
            self.log.warning(f" + Menu request failed ({self._menu_failure}); trying the show's own menu")

        return None

    def _extract_configs_from_menu(self, data: dict, clips_mode: bool) -> list:
        """Extract video config names from show menu data."""
        configs = []
        show_menu = data.get("showMenu", [])

        # Keywords for episodes vs clips
        episode_keywords = ["Episodes", "Full Episodes", "Episodios", "Fight Selector"]
        clip_keywords = ["Clips", "Match Replays", "Highlights", "Most Recent Clips"]

        target_keywords = clip_keywords if clips_mode else episode_keywords

        for menu_item in show_menu:
            links = menu_item.get("links", [])
            for link in links:
                title_text = link.get("title", "").strip()

                # Check if title matches any target keyword
                for keyword in target_keywords:
                    if keyword.lower() in title_text.lower():
                        config_name = link.get("videoConfigUniqueName")
                        if config_name and config_name not in configs:
                            configs.append(config_name)
                            self.log.debug(f" + Found config from menu: {title_text} -> {config_name}")

        return configs

    def _get_seasons(self, data: dict, show_id: str) -> list:
        """Get available seasons."""
        seasons = []

        # Method 1: available_video_seasons
        available_seasons = data.get("available_video_seasons")
        if isinstance(available_seasons, dict):
            items = available_seasons.get("itemList", [])
            for season in items:
                if season.get("seasonNum"):
                    seasons.append(str(season["seasonNum"]))
            if seasons:
                # Numbers ascending, then non-numeric labels such as "2024A".
                seasons.sort(key=lambda season: (0, int(season)) if season.isdecimal() else (1, season))
                return seasons

        # Method 2: availability API (P1: v3.0)
        if not seasons:
            try:
                device_type = self.config.get("device_type", "androidphone")
                season_endpoint = f"/apps-api/v3.0/{device_type}/shows/{show_id}/video/season/availability.json"
                season_url = urljoin(self.region_config["base_url"], season_endpoint)

                season_resp = self._authenticated_get(
                    season_url,
                    authenticated_operation=True,
                    params=self._get_params(),
                )
                if season_resp.status_code == 200:
                    season_data = season_resp.json()
                    if season_data.get("success") and "video_available_season" in season_data:
                        season_items = season_data["video_available_season"].get("itemList", [])
                        seasons = [str(item.get("seasonNum")) for item in season_items if item.get("seasonNum")]
            except Exception as e:
                self.log.debug(f" + Error fetching seasons from API: {_redact(e)}")

        if not seasons:
            self.log.warning(" + No seasons list found, will discover from content")
            seasons = ["all"]

        return seasons

    def _is_full_episode(self, ep: dict) -> bool:
        if self._is_clip(ep):
            return False
        full_ep = ep.get("fullEpisode")
        if full_ep is True or (isinstance(full_ep, str) and full_ep.lower() == "true") or full_ep == 1:
            return True

        media_type = str(ep.get("mediaType", "")).lower().replace(" ", "").replace("-", "")
        if media_type in ("fullepisode", "episode", "full"):
            return True

        ep_type = str(ep.get("type", "")).lower().replace(" ", "").replace("-", "")
        if ep_type in ("fullepisode", "episode", "full"):
            return True

        return bool(ep.get("seasonNum") and ep.get("episodeNum"))

    def _is_clip(self, ep: dict) -> bool:
        full_ep = ep.get("fullEpisode")
        if full_ep is False or (isinstance(full_ep, str) and full_ep.lower() == "false") or full_ep == 0:
            return True

        clip_flag = ep.get("isClip") or ep.get("clip")
        if clip_flag is True or (isinstance(clip_flag, str) and clip_flag.lower() == "true"):
            return True

        media_type = str(ep.get("mediaType", "")).lower().replace(" ", "").replace("-", "")
        if media_type in ("clip", "highlight", "replay"):
            return True

        return False

    @staticmethod
    def _item_id(item: dict) -> object:
        return item.get("contentId") or item.get("content_id") or item.get("id")

    def _fetch_from_configs(self, show_id: str, configs: list, seasons: list, clips_mode: bool):
        episode_list = []
        device_type = self.config.get("device_type", "androidphone")

        content_filter = self._is_clip if clips_mode else self._is_full_episode

        seen_ids = set()

        last_error = None
        clean_empty = False

        for config in configs:
            # Per-config state: a failed config must not leak partial episodes,
            # dedup state, or a soft section failure into the fallback.
            self._section_fetch_failed = False
            self.log.debug(f" + Trying config: {config}")

            config_url = f"/apps-api/v2.0/{device_type}/shows/{show_id}/videos/config/{config}.json"
            config_full_url = urljoin(self.region_config["base_url"], config_url)

            try:
                config_resp = self._authenticated_get(
                    config_full_url,
                    authenticated_operation=True,
                    params=self._get_params({"platformType": "apps", "rows": "1", "begin": "0"}),
                )

                if config_resp.status_code != 200:
                    continue

                config_data = config_resp.json()
                if not config_data.get("success", True):
                    continue

                section_ids = config_data.get("sectionIds", [])
                if not section_ids:
                    for result in config_data.get("results", []):
                        if result.get("id"):
                            section_ids.append(result["id"])

                if not section_ids:
                    # A successful config with no sections is a legitimate
                    # empty answer and suppresses other configs' failures,
                    # same as sections that all return zero items.
                    clean_empty = True
                    continue

                self.log.debug(f" + Found section_ids: {section_ids} with config {config}")

                section_metadata = config_data.get("videoSectionMetadata", [])
                display_seasons = False
                for meta in section_metadata:
                    if meta.get("sectionId") in section_ids:
                        display_seasons = meta.get("display_seasons", False)

                for section_id in section_ids:
                    # The season-blind verdict belongs to one section's API.
                    first_page_ids = None
                    api_ignores_season = False
                    if display_seasons and seasons and seasons[0] != "all":
                        all_items = []

                        for i, season in enumerate(seasons):
                            if season == "all":
                                continue

                            items = self._fetch_items_from_section(section_id, show_id, season)

                            if i == 0:
                                first_page_ids = {self._item_id(item) for item in items}
                            elif not api_ignores_season and first_page_ids:
                                current_ids = {self._item_id(item) for item in items}
                                overlap = len(first_page_ids & current_ids)
                                if len(first_page_ids) > 0 and overlap / len(first_page_ids) > 0.8:
                                    api_ignores_season = True
                                    self.log.debug(
                                        f" + API appears to ignore seasonNum param (overlap: {overlap}/{len(first_page_ids)}), switching to client-side filter"
                                    )
                                    all_items = self._fetch_items_from_section(section_id, show_id, None)
                                    break

                            all_items.extend(items)

                        if api_ignores_season:
                            season_set = set(str(s) for s in seasons if s != "all")
                            for item in all_items:
                                ep_id = self._item_id(item)
                                item_season = str(item.get("seasonNum") or item.get("seasonNumber") or "")
                                if (
                                    ep_id
                                    and ep_id not in seen_ids
                                    and item_season in season_set
                                    and content_filter(item)
                                ):
                                    seen_ids.add(ep_id)
                                    episode_list.append(item)
                        else:
                            for item in all_items:
                                ep_id = self._item_id(item)
                                if ep_id and ep_id not in seen_ids and content_filter(item):
                                    seen_ids.add(ep_id)
                                    episode_list.append(item)
                    else:
                        items = self._fetch_items_from_section(section_id, show_id, None)
                        for item in items:
                            ep_id = self._item_id(item)
                            if ep_id and ep_id not in seen_ids and content_filter(item):
                                seen_ids.add(ep_id)
                                episode_list.append(item)

                if episode_list:
                    if self._section_fetch_failed:
                        raise _PartialSectionError(
                            f" - Config {config} lost a section page; refusing to return a partial listing."
                        )
                    return episode_list

                # A config that completes with zero items and no failed
                # section fetch is a legitimate empty answer (clips rail,
                # unmatched seasons) and suppresses other configs' failures.
                if not self._section_fetch_failed:
                    clean_empty = True

            except _PartialSectionError as e:
                self.log.error(f" + Error with config {config}: {_redact(e)}")
                # A real mid-pagination failure is preserved; if no fallback
                # recovers, it surfaces instead of an empty listing.
                last_error = e
                episode_list = []
                seen_ids = set()
                continue

            except Exception as e:
                self.log.error(f" + Error with config {config}: {_redact(e)}")
                self.log.error(_redact(traceback.format_exc()))
                # Unrelated config error (bad JSON, dead endpoint, ...): the
                # legacy silent fallback — discard and try the next config.
                episode_list = []
                seen_ids = set()
                continue

        if last_error is not None and not clean_empty:
            raise last_error

        return episode_list

    def _fetch_items_from_section(self, section_id: str, show_id: str, season_num: str = None):
        """Fetch items (episodes/clips) from a section ID."""
        items = []
        device_type = self.config.get("device_type", "androidphone")

        section_url = f"/apps-api/v2.0/{device_type}/videos/section/{section_id}.json"
        full_url = urljoin(self.region_config["base_url"], section_url)

        page = 0
        # P1: rows=30 (matches APP behavior; API response has no itemCount)
        rows = self.config.get("streaming", {}).get("rows", 30)

        while True:
            params = self._get_params({"begin": str(page * rows), "rows": str(rows), "locale": "en-us"})

            # P1: Double-pass seasonNum (both direct param and params=)
            if season_num:
                params["seasonNum"] = season_num
                params["params"] = f"seasonNum={season_num}"

            self.log.debug(
                f" + Fetching section {section_id} page {page}" + (f" season {season_num}" if season_num else "")
            )

            try:
                resp = self._authenticated_get(full_url, authenticated_operation=True, params=params)
                if resp.status_code != 200:
                    if items:
                        self.log.error(
                            f" - Section {section_id} page {page} failed with HTTP {resp.status_code} "
                            f"after {len(items)} items; refusing to return a partial section."
                        )
                        raise _PartialSectionError(
                            f" - Section {section_id} page {page} failed with HTTP {resp.status_code} "
                            f"after {len(items)} items; refusing to return a partial section."
                        )
                    self._section_fetch_failed = True
                    self.log.debug(f" + Section request failed: {resp.status_code}")
                    break

                data = resp.json()
                page_items = []

                # Method 1: results array (INTL)
                if "results" in data:
                    for result in data["results"]:
                        section_items = result.get("sectionItems", {})
                        item_list = section_items.get("itemList", [])
                        if item_list:
                            page_items.extend(item_list)

                # Method 2: sectionItems direct
                elif "sectionItems" in data:
                    item_list = data["sectionItems"].get("itemList", [])
                    if item_list:
                        page_items.extend(item_list)

                # Method 3: itemList direct
                elif "itemList" in data:
                    page_items = data["itemList"]

                if not page_items:
                    self.log.debug(f" + No items found on page {page}")
                    break

                items.extend(page_items)

                # P1: itemCount may not exist in response; rely on page_items < rows
                total_count = None
                if "results" in data and data["results"]:
                    total_count = data["results"][0].get("sectionItems", {}).get("itemCount", 0)
                elif "sectionItems" in data:
                    total_count = data["sectionItems"].get("itemCount", 0)
                elif "itemCount" in data:
                    total_count = data["itemCount"]

                if page == 0:
                    self.log.debug(f" + Section {section_id} itemCount={total_count}, page_items={len(page_items)}")

                # Prefer itemCount if available
                if total_count and len(items) >= total_count:
                    self.log.debug(f" + Reached total count: {total_count}")
                    break

                # P1: Fallback — last page when fewer items than rows
                if len(page_items) < rows:
                    self.log.debug(f" + Last page reached (got {len(page_items)} < {rows})")
                    break

                page += 1

                if page > 50:
                    raise _PartialSectionError(
                        f" - Section {section_id} reached the {page}-page limit; refusing to return a partial section."
                    )

            except _PartialSectionError:
                raise  # raised above inside the try; do not re-wrap
            except Exception as e:
                if items:
                    self.log.error(
                        f" - Section {section_id} page {page} failed after {len(items)} items "
                        f"({_redact(e)}); refusing to return a partial section."
                    )
                    raise _PartialSectionError(
                        f" - Section {section_id} page {page} failed after {len(items)} items "
                        f"({_redact(e)}); refusing to return a partial section."
                    ) from None
                # First-page failure: this config cannot serve the section.
                # Flag it so the caller does not mistake the empty result for
                # a cleanly completed (genuinely empty) config.
                self._section_fetch_failed = True
                self.log.error(f" + Error fetching section {section_id}: {_redact(e)}")
                self.log.debug(_redact(traceback.format_exc()))
                break

        self.log.debug(f" + Returning {len(items)} items from section {section_id}")
        return items

    def get_tracks(self, title: Title_T) -> Tracks:
        """Get tracks for the title."""
        self.log.info(f" + Getting tracks for: {title.name}")

        # ── Primary: streamingUrl from episode/movie metadata ──
        raw_url = title.data.get("streamingUrl")
        if not isinstance(raw_url, str) or not raw_url.strip():
            self._fail(" - Title metadata has no usable streamingUrl; cannot fetch tracks.")

        raw_url = self._replace_asset_type(raw_url)

        try:
            # .port forces the lazy port validation: urlsplit alone accepts
            # a non-numeric port that requests would reject mid-fetch.
            urlsplit(raw_url).port
        except ValueError:
            malformed_url = True
        else:
            malformed_url = False
        if malformed_url:
            # requests' InvalidURL embeds the full URL — signed query and
            # user-info included — and is an OSError, so it would surface
            # like a controlled failure while leaking credentials. Reject
            # here with a sanitized message instead (Kody review on #209).
            # Fail outside the handler: urlsplit's NFKC message embeds the
            # netloc (user-info included), and chaining it via __context__
            # would leak credentials into formatted tracebacks.
            self._fail(" - Manifest URL is malformed; cannot fetch tracks.")

        # The manifest fetch below still uses the full signed URL; the log
        # shows only the debuggable scheme/host/path (#209).
        self.log.info(f" Manifest URL: {self._loggable_url(raw_url)}")

        manifest_error = None
        try:
            if raw_url.endswith(".mpd") or "mpd" in raw_url.lower():
                dash_manifest = DASH.from_url(url=raw_url, session=self.session)
                tracks = dash_manifest.to_tracks(language=title.language)
            # i am not sure if pmtp supports hls but i will add it just in case
            elif raw_url.endswith(".m3u8") or "m3u8" in raw_url.lower():
                hls_manifest = HLS.from_url(url=raw_url, session=self.session)
                tracks = hls_manifest.to_tracks(language=title.language)
            else:
                # No URL in the error: signed manifests carry credentials in the
                # query string. The INFO log above carries the query-free URL.
                self._fail(" - Unsupported manifest type (not DASH or HLS).")
        except requests.exceptions.InvalidURL:
            # The guard above covers the shapes urlsplit rejects; requests
            # can still refuse other forms. Flag and fail below, outside
            # the handler (Kody #209).
            manifest_error = " - Manifest URL is malformed; cannot fetch tracks."
        except requests.RequestException as exc:
            manifest_error = f" - Manifest request failed ({type(exc).__name__}); cannot fetch tracks."
        if manifest_error:
            # requests exception messages embed the full signed URL;
            # failing inside the handler would chain it via __context__
            # and leak credentials into formatted tracebacks.
            self._fail(manifest_error)

        if not tracks.videos and not tracks.audio:
            self._fail(" - No tracks could be obtained for this title.")

        self._align_title_language(title, tracks)

        return tracks

    @staticmethod
    def _align_title_language(title: Title_T, tracks: Tracks) -> None:
        """Adopt the one language the manifest states when the title's label disagrees.

        The catalogue hardcodes English, so a manifest naming a single audio
        language is the only evidence of what the title carries.
        """
        languages = {str(track.language) for track in tracks.audio} - {"und", "unk"}
        if len(languages) != 1:
            return
        manifest_language = Language.get(languages.pop())
        if title.language is not None and is_close_match(manifest_language, [title.language]):
            return
        previous = title.language
        title.language = manifest_language
        for video in tracks.videos:
            inherited = str(video.language) in {"und", "unk"} or (
                previous is not None and is_close_match(video.language, [previous])
            )
            if inherited:
                video.language = manifest_language
        for track in tracks:
            track.is_original_lang = is_close_match(track.language, [manifest_language])

    @staticmethod
    def _loggable_url(url: str) -> str:
        """Scheme/host/path only: signed manifests carry credentials in the
        query string (and possibly user-info), so logs show only the
        debuggable parts (#209). Fetches always use the full signed URL."""
        try:
            parsed_url = urlsplit(url)
        except ValueError:
            # A malformed authority makes urlsplit raise; the unparseable
            # string may still carry credentials, so log a placeholder and
            # let the fetch fail with the controlled manifest error instead.
            return "<invalid URL>"
        return urlunsplit((parsed_url.scheme, parsed_url.netloc.rpartition("@")[-1], parsed_url.path, "", ""))

    def _replace_asset_type(self, url: str) -> str:
        """Normalize manifest URL."""

        # Remove language /l(...)/ and omit /o(...)/ and resolution prefixes
        url = re.sub(r"/l\([^)]*\)/", "/", url)
        url = re.sub(r"/o\([^)]*\)/", "/", url)
        url = url.replace("r(3840x2160)/", "")
        url = url.replace("r(2560x1440)/", "")
        url = url.replace("r(1920x1080)/", "")

        # Replace bakery hostname
        url = url.replace(
            "bakery.pplus.paramount.tech",
            "vod.pplus.paramount.tech",
        )

        if "cenc_precon_" in url:
            candidate_url = url.replace("cenc_precon_", "cenc_")
            # Try cenc_ instead of cenc_precon_. The probe carries the signed URL, so it goes through the
            # client pinned to the run proxy, which does not retry: a retry would log the signed query.
            try:
                response = self.client.get(
                    candidate_url,
                    headers={
                        "Accept": "*/*",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36",
                    },
                    timeout=10,
                )

                self.log.debug("%s ---> HTTP %s", self._loggable_url(candidate_url), response.status_code)
                if response.status_code == 200:
                    return candidate_url
            except requests.RequestException as exc:
                # requests exception messages embed the failed URL; log the
                # type, not the text, so the signed query cannot leak (#209).
                self.log.debug("%s ---> request failed: %s", self._loggable_url(candidate_url), type(exc).__name__)

        return url

    def get_chapters(self, title: Title_T) -> Chapters:
        chapters = []
        return Chapters(chapters)

    def _get_irdeto_session(self, content_id: str) -> dict:
        # api returns bearer token, mpd url and widevine license url for the content id

        # Return cached if available
        if content_id in self._session_cache:
            return self._session_cache[content_id].get("ls_session")

        irdeto_url = self.region_config["endpoints"].get("irdeto_session")
        if not irdeto_url:
            self._fail(" - irdeto_session endpoint not configured in YAML")

        device_cfg = self.config.get("device", {})
        platform = device_cfg.get("platform", "PP_AndroidApp")
        app_version = device_cfg.get("app_version", "17.2.0")

        params = self._get_params(
            {
                "contentId": content_id,
                "model": device_cfg.get("model", "SM-S911B"),
                "firmwareVersion": device_cfg.get("firmware_version", "14"),
                "version": f"{platform} {app_version}",
                "platform": platform,
                "locale": "en-us",
            }
        )

        response = self._authenticated_get(
            irdeto_url,
            authenticated_operation=True,
            params=params,
            headers={"Cache-Control": "max-age=10", "Accept-Encoding": "gzip"},
        )

        if response.status_code != 200:
            self._fail(f" - Failed to get irdeto session: {response.status_code}")

        data = response.json()

        if not data.get("success"):
            self._fail(f" - irdeto session error: {data.get('message', 'Unknown error')}")
        if not isinstance(data.get("ls_session"), str) or not data["ls_session"].strip():
            self._fail(" - irdeto session reply has no ls_session")

        # Cache for reuse by license()
        self._session_cache[content_id] = data
        self.log.debug(f" + irdeto session OK for {content_id} (JWT ~2h TTL)")

        return data.get("ls_session")

    def _post_license(
        self, title: Title_T, endpoint: str, challenge: bytes, headers: dict[str, str]
    ) -> requests.Response:
        content_id = title.data.get("contentId") or title.data.get("content_id")
        token = self._get_irdeto_session(content_id)
        params = self._get_params(
            {
                "CrmId": "cbsi",
                "AccountId": "cbsi",
                "SubContentType": "Default",
                "ContentId": content_id,
            }
        )
        headers = {
            **headers,
            "Host": "cbsi.live.ott.irdeto.com",
            "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14; SM-S911B Build/UE1A.230829.050)",
            "Accept-Encoding": "gzip",
            "Authorization": f"Bearer {token}",
            "X-DEVICE-CAPS": "GAAAGA",
        }
        return self._send(
            "post",
            self.endpoints[endpoint],
            single_shot=True,
            params=params,
            headers=headers,
            data=challenge,
            timeout=30,
        )

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> Optional[Union[bytes, str]]:
        response = self._post_license(
            title, "wv_license", challenge, {"Content-Type": "application/octet-stream", "Connection": "Keep-Alive"}
        )

        if not response.ok:
            self._fail(f" - License request failed: {response.text}")

        # Services return the license either as raw bytes or wrapped in JSON.
        try:
            return response.json()["license"]
        except (ValueError, KeyError):
            return response.content

    def get_playready_license(
        self, *, challenge: bytes, title: Title_T, track: AnyTrack
    ) -> Optional[Union[bytes, str]]:
        response = self._post_license(title, "pr_license", challenge, {"Content-Type": "text/xml; charset=utf-8"})
        self._check_status(response, "PlayReady licence request")
        return response.content
