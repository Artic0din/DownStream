"""Disney+ service for entity IDs and browse URLs."""

from __future__ import annotations

import re
from http.cookiejar import CookieJar
from typing import cast
from urllib.parse import urlsplit

import click
from langcodes import Language
from requests import Response

from .pairing import DevicePairing
from unshackle.core.constants import AnyTrack
from unshackle.core.credential import Credential
from unshackle.core.manifests import HLS
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapter, Chapters, Tracks


JsonObject = dict[str, object]


def require_object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"Disney+ returned invalid {label}")
    return cast(JsonObject, value)


def require_list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"Disney+ returned invalid {label}")
    return value


def require_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Disney+ returned invalid {label}")
    return value


def optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def require_int(value: object, label: str) -> int:
    parsed = optional_int(value)
    if parsed is None:
        raise ValueError(f"Disney+ returned invalid {label}")
    return parsed


class DSNP(Service):
    """Disney+ (https://www.disneyplus.com).

    Accepts a Disney+ entity ID or browse URL. Authentication uses a saved
    account, an emailed code when Disney requires one, or Disney's browser-based
    device pairing. The web-player path supports HLS up to 720p with Widevine.
    """

    ALIASES = ("DisneyPlus", "Disney+")
    AUTH_METHODS = ("credentials",)
    ID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    ID_RE = re.compile(ID_PATTERN, re.IGNORECASE)
    ENTITY_RE = re.compile(rf"entity-(?P<id>{ID_PATTERN})", re.IGNORECASE)

    REGISTER_DEVICE_QUERY = (
        "mutation registerDevice($input: RegisterDeviceInput!) { "
        "registerDevice(registerDevice: $input) { grant { grantType assertion } } }"
    )
    LOGIN_QUERY = (
        "mutation login($input: LoginInput!) { login(login: $input) { account { profiles { id attributes { "
        "isDefault parentalControls { isPinProtected } } } } } }"
    )
    CHECK_EMAIL_QUERY = "query Check($email: String!) { check(email: $email) { operations nextOperation } }"
    REQUEST_OTP_QUERY = "mutation requestOtp($input: RequestOtpInput!) { requestOtp(requestOtp: $input) { accepted } }"
    AUTHENTICATE_OTP_QUERY = (
        "mutation authenticateWithOtp($input: AuthenticateWithOtpInput!) { "
        "authenticateWithOtp(authenticateWithOtp: $input) { actionGrant securityAction } }"
    )
    LOGIN_ACTION_GRANT_QUERY = (
        "mutation loginWithActionGrant($input: LoginWithActionGrantInput!) { "
        "loginWithActionGrant(login: $input) { account { profiles { id attributes { "
        "isDefault parentalControls { isPinProtected } } } } } }"
    )
    REQUEST_LICENSE_PLATE_QUERY = (
        "mutation requestLicensePlate { requestLicensePlate { licensePlate expiresInSeconds } }"
    )
    REFRESH_TOKEN_QUERY = (
        "mutation refreshToken($input: RefreshTokenInput!) { "
        "refreshToken(refreshToken: $input) { activeSession { sessionId } } }"
    )
    SWITCH_PROFILE_QUERY = (
        "mutation switchProfile($input: SwitchProfileInput!) { "
        "switchProfile(switchProfile: $input) { account { id } } }"
    )

    @staticmethod
    @click.command(name="DSNP", short_help="https://www.disneyplus.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> DSNP:
        return DSNP(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title_id = self.parse_title(title)
        self._playback: dict[str, JsonObject] = {}
        self._authorization = ""
        super().__init__(ctx)

    @classmethod
    def parse_title(cls, value: str) -> str:
        if cls.ID_RE.fullmatch(value):
            return value.lower()
        entity = cls.ENTITY_RE.fullmatch(value)
        if entity:
            return entity.group("id").lower()

        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        valid_host = hostname == "disneyplus.com" or hostname.endswith(".disneyplus.com")
        entity = cls.ENTITY_RE.search(parsed.path)
        if parsed.scheme != "https" or not valid_host or not entity:
            raise ValueError("Expected a Disney+ entity ID or browse URL")
        return entity.group("id").lower()

    def authenticate(
        self,
        cookies: CookieJar | None = None,
        credential: Credential | None = None,
    ) -> None:
        super().authenticate(cookies, credential)
        client_id, client_key = self._web_client()
        device, region = self._graphql_response(
            self._endpoint("register"),
            "registerDevice",
            self.REGISTER_DEVICE_QUERY,
            {"input": self._device_input()},
            client_key,
        )
        self._set_bamsdk_headers(client_id)

        if credential:
            account, operation = self._credential_login(credential, self._access_token(device))
            profile_id = self._default_profile(account, operation)
            authenticated = self._graphql(
                self._endpoint("graphql"),
                "switchProfile",
                self.SWITCH_PROFILE_QUERY,
                {"input": {"profileId": profile_id}},
                self._access_token(account),
            )
        else:
            authenticated = self._device_login(device, region, client_key)

        self._authorization = f"Bearer {self._access_token(authenticated)}"

    def _set_bamsdk_headers(self, client_id: str) -> None:
        bamsdk = require_object(self.config.get("bamsdk"), "BAMSDK configuration")
        self.session.headers.update(
            {
                "x-bamsdk-client-id": client_id,
                "x-bamsdk-platform": require_string(bamsdk.get("platform"), "BAMSDK platform"),
                "x-bamsdk-version": require_string(bamsdk.get("version"), "BAMSDK version"),
                "x-application-version": require_string(bamsdk.get("application_version"), "application version"),
                "x-dss-edge-accept": "vnd.dss.edge+json; version=2",
                "x-dss-feature-filtering": "true",
            }
        )

    def _credential_login(self, credential: Credential, device_access: str) -> tuple[JsonObject, str]:
        check = self._graphql(
            self._endpoint("graphql"),
            "Check",
            self.CHECK_EMAIL_QUERY,
            {"email": credential.username},
            device_access,
        )
        operation = self._login_operation(check)
        if operation.lower() == "register":
            raise EnvironmentError("Disney+ did not find that account")
        if operation.lower() == "otp":
            return self._otp_login(credential.username, device_access), "loginWithActionGrant"
        return (
            self._graphql(
                self._endpoint("graphql"),
                "login",
                self.LOGIN_QUERY,
                {"input": {"email": credential.username, "password": credential.password}},
                device_access,
            ),
            "login",
        )

    def _otp_login(self, email: str, device_access: str) -> JsonObject:
        requested = self._graphql(
            self._endpoint("graphql"),
            "requestOtp",
            self.REQUEST_OTP_QUERY,
            {"input": {"email": email, "reason": "Login"}},
            device_access,
        )
        request_data = require_object(
            require_object(requested.get("data"), "OTP data").get("requestOtp"), "OTP request"
        )
        if request_data.get("accepted") is not True:
            raise EnvironmentError("Disney+ did not accept the emailed-code request")

        passcode = self.request_input(f"Enter the six-digit Disney+ code emailed to {email}").strip()
        if not re.fullmatch(r"\d{6}", passcode):
            raise ValueError("Disney+ requires a six-digit emailed code")
        verified = self._graphql(
            self._endpoint("graphql"),
            "authenticateWithOtp",
            self.AUTHENTICATE_OTP_QUERY,
            {"input": {"email": email, "passcode": passcode}},
            device_access,
        )
        verified_data = require_object(
            require_object(verified.get("data"), "OTP verification data").get("authenticateWithOtp"),
            "OTP verification",
        )
        action_grant = require_string(verified_data.get("actionGrant"), "OTP action grant")
        return self._graphql(
            self._endpoint("graphql"),
            "loginWithActionGrant",
            self.LOGIN_ACTION_GRANT_QUERY,
            {"input": {"actionGrant": action_grant}},
            device_access,
        )

    @staticmethod
    def _login_operation(payload: JsonObject) -> str:
        data = require_object(payload.get("data"), "account check data")
        check = require_object(data.get("check"), "account check")
        operations = require_list(check.get("operations"), "account operations")
        if not operations:
            raise ValueError("Disney+ returned no account login operation")
        return require_string(operations[0], "account login operation")

    def _device_login(self, device: JsonObject, region: str, client_key: str) -> JsonObject:
        config = self._bamsdk_config()
        license_plate, expires = self._request_license_plate(self._access_token(device))
        pairing = self._pairing_client(config, region, device)
        try:
            pairing.start()
            paired = self.wait_for_approval(
                f"Open https://www.disneyplus.com/begin and enter code {license_plate}",
                pairing.poll,
                timeout=expires,
                interval=1,
            )
        finally:
            pairing.close()

        refresh_token = self._exchange_pairing(config, paired, self._refresh_token(device), client_key)
        return self._graphql(
            self._endpoint("register"),
            "refreshToken",
            self.REFRESH_TOKEN_QUERY,
            {"input": {"refreshToken": refresh_token}},
            client_key,
        )

    def _bamsdk_config(self) -> JsonObject:
        response = self.session.get(self._endpoint("bamsdk_config"))
        response.raise_for_status()
        return require_object(response.json(), "BAMSDK client configuration")

    def _request_license_plate(self, device_access: str) -> tuple[str, int]:
        response = self._graphql(
            self._endpoint("graphql"),
            "requestLicensePlate",
            self.REQUEST_LICENSE_PLATE_QUERY,
            {},
            device_access,
        )
        data = require_object(response.get("data"), "device-code data")
        plate = require_object(data.get("requestLicensePlate"), "device code")
        code = require_string(plate.get("licensePlate"), "device code")
        expires = require_int(plate.get("expiresInSeconds"), "device-code expiry")
        if expires <= 0:
            raise ValueError("Disney+ returned an expired device code")
        return code, min(expires, 600)

    def _pairing_client(self, config: JsonObject, region: str, device: JsonObject) -> DevicePairing:
        endpoint = self._mapped_bamsdk_endpoint(
            config,
            service="connectionPairing",
            mapping="regionalEndpointMapping",
            region=region,
            scheme="https",
        )
        response = self.session.post(
            endpoint,
            json={
                "algorithm": "Felix",
                "application": {"id": "com.disney.disneyplus", "name": "Disney+", "version": "1"},
                "device": {
                    "manufacturer": "microsoft",
                    "model": "chrome",
                    "operatingSystem": "windows",
                    "operatingSystemVersion": "1",
                },
            },
            headers={"Authorization": f"Bearer {self._access_token(device)}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, "connection pairing")
        pairing = require_object(payload.get("pairing"), "connection pairing")
        sdk = self._sdk_data(device)
        session = require_object(sdk.get("session"), "device session")
        headers = {str(name): str(value) for name, value in self.session.headers.items()}
        proxy = self.session.proxies.get("all") or self.session.proxies.get("https") or self.session.proxies.get("http")
        return DevicePairing(
            url=self._mapped_bamsdk_endpoint(
                config,
                service="socket",
                mapping="pairedConnectionEndpointMapping",
                region=region,
                scheme="wss",
            ),
            pairing_id=require_string(pairing.get("id"), "connection pairing ID"),
            verification=require_string(pairing.get("verification"), "connection pairing verification"),
            algorithm_parameter=require_string(payload.get("algorithmParameter"), "connection pairing parameters"),
            session_id=require_string(session.get("sessionId"), "device session ID"),
            headers=headers,
            proxy=optional_string(proxy),
        )

    def _exchange_pairing(
        self,
        config: JsonObject,
        paired: JsonObject,
        device_refresh: str,
        client_key: str,
    ) -> str:
        response = self.session.post(
            self._bamsdk_endpoint(config, service="token", endpoint="exchange", scheme="https"),
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": require_string(paired.get("refreshToken"), "paired refresh token"),
                "subject_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
                "actor_token": device_refresh,
                "actor_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
                "platform": "browser",
            },
            headers={"Authorization": f"Bearer {client_key}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, "device token exchange")
        return require_string(payload.get("refresh_token"), "account refresh token")

    @classmethod
    def _mapped_bamsdk_endpoint(
        cls,
        config: JsonObject,
        *,
        service: str,
        mapping: str,
        region: str,
        scheme: str,
    ) -> str:
        client = cls._bamsdk_client(config, service)
        extras = require_object(client.get("extras"), f"{service} extras")
        regions = require_object(extras.get(mapping), f"{service} region mapping")
        endpoint = require_string(regions.get(region), f"{service} endpoint name")
        return cls._bamsdk_endpoint(config, service=service, endpoint=endpoint, scheme=scheme)

    @classmethod
    def _bamsdk_endpoint(
        cls,
        config: JsonObject,
        *,
        service: str,
        endpoint: str,
        scheme: str,
    ) -> str:
        client = cls._bamsdk_client(config, service)
        endpoints = require_object(client.get("endpoints"), f"{service} endpoints")
        value = require_object(endpoints.get(endpoint), f"{service} endpoint")
        url = require_string(value.get("href"), f"{service} endpoint URL")
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != scheme or not (hostname == "bamgrid.com" or hostname.endswith(".bamgrid.com")):
            raise ValueError(f"Disney+ returned invalid {service} endpoint URL")
        return url

    @staticmethod
    def _bamsdk_client(config: JsonObject, service: str) -> JsonObject:
        services = require_object(config.get("services"), "BAMSDK services")
        selected = require_object(services.get(service), f"{service} service")
        return require_object(selected.get("client"), f"{service} client")

    def _web_client(self) -> tuple[str, str]:
        response = self.session.get(self._endpoint("home"))
        response.raise_for_status()
        match = re.search(
            r'"clientId"\s*:\s*"([^"]+)"\s*,\s*"clientApiKey"\s*:\s*"([^"]+)"',
            response.text,
        )
        if not match:
            raise ValueError("Disney+ did not expose its web client configuration")
        return match.group(1), match.group(2)

    @staticmethod
    def _device_input() -> JsonObject:
        return {
            "deviceFamily": "browser",
            "applicationRuntime": "chrome",
            "deviceProfile": "windows",
            "deviceLanguage": "en-AU",
            "devicePlatformId": "browser",
            "attributes": {
                "brand": "chrome",
                "browserName": "chrome",
                "browserVersion": "1",
                "manufacturer": "microsoft",
                "operatingSystem": "windows",
                "operatingSystemVersion": "1",
            },
        }

    def _graphql(
        self,
        url: str,
        operation: str,
        query: str,
        variables: JsonObject,
        bearer: str,
    ) -> JsonObject:
        response = self.session.post(
            url,
            json={"operationName": operation, "query": query, "variables": variables},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        response.raise_for_status()
        return self._api_payload(response, operation)

    def _graphql_response(
        self,
        url: str,
        operation: str,
        query: str,
        variables: JsonObject,
        bearer: str,
    ) -> tuple[JsonObject, str]:
        response = self.session.post(
            url,
            json={"operationName": operation, "query": query, "variables": variables},
            headers={"Authorization": f"Bearer {bearer}"},
        )
        response.raise_for_status()
        payload = self._api_payload(response, operation)
        region = optional_string(response.headers.get("x-bamtech-region")) or ""
        return payload, region

    @staticmethod
    def _api_payload(response: Response, operation: str) -> JsonObject:
        payload = require_object(response.json(), f"{operation} response")
        errors = payload.get("errors")
        if errors:
            first = require_object(require_list(errors, f"{operation} errors")[0], f"{operation} error")
            message = optional_string(first.get("message")) or optional_string(first.get("description"))
            raise ValueError(message or f"Disney+ {operation} failed")
        return payload

    @staticmethod
    def _access_token(payload: JsonObject) -> str:
        sdk = DSNP._sdk_data(payload)
        token = require_object(sdk.get("token"), "authentication token")
        return require_string(token.get("accessToken"), "access token")

    @staticmethod
    def _refresh_token(payload: JsonObject) -> str:
        token = require_object(DSNP._sdk_data(payload).get("token"), "authentication token")
        return require_string(token.get("refreshToken"), "refresh token")

    @staticmethod
    def _sdk_data(payload: JsonObject) -> JsonObject:
        extensions = require_object(payload.get("extensions"), "authentication extensions")
        return require_object(extensions.get("sdk"), "authentication SDK data")

    @staticmethod
    def _default_profile(payload: JsonObject, operation: str = "login") -> str:
        data = require_object(payload.get("data"), "login data")
        login = require_object(data.get(operation), "login account")
        account = require_object(login.get("account"), "account")
        profiles = [require_object(value, "profile") for value in require_list(account.get("profiles"), "profiles")]
        unlocked: list[str] = []
        for profile in profiles:
            attributes = require_object(profile.get("attributes"), "profile attributes")
            parental = require_object(attributes.get("parentalControls"), "profile parental controls")
            if parental.get("isPinProtected") is False:
                profile_id = require_string(profile.get("id"), "profile ID")
                if attributes.get("isDefault") is True:
                    return profile_id
                unlocked.append(profile_id)
        if unlocked:
            return unlocked[0]
        raise EnvironmentError("Disney+ has no unlocked profile available")

    def get_titles(self) -> Titles_T:
        response = self.session.get(
            self._endpoint("page", id=self.title_id),
            params={"disableSmartFocus": "true", "limit": 999, "limitEnhanced": 0},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(require_object(response.json(), "page response").get("data"), "page data")
        page = require_object(data.get("page"), "page")
        containers = [
            require_object(value, "page container") for value in require_list(page.get("containers"), "page containers")
        ]
        details = next((value for value in containers if value.get("type") == "details"), None)
        if details is None:
            raise ValueError("Disney+ page did not contain title details")

        visuals = require_object(details.get("visuals"), "title visuals")
        name = require_string(visuals.get("title") or visuals.get("name"), "title name")
        episodes = next((value for value in containers if value.get("type") == "episodes"), None)
        if episodes:
            return Series(self._episodes(name, episodes))

        action = self._playback_action(details)
        return Movies(
            [
                Movie(
                    id_=self.title_id,
                    service=type(self),
                    name=name,
                    year=self._year(visuals),
                    language=self._language(action),
                    data={"resource_id": require_string(action.get("resourceId"), "movie resource ID")},
                    description=self._description(visuals),
                )
            ]
        )

    def _episodes(self, show_name: str, container: JsonObject) -> list[Episode]:
        seasons = [require_object(value, "season") for value in require_list(container.get("seasons"), "seasons")]
        episodes: list[Episode] = []
        language: Language | None = None
        for season in seasons:
            season_id = require_string(season.get("id"), "season ID")
            for item in self._season_items(season_id):
                visuals = require_object(item.get("visuals"), "episode visuals")
                action = self._playback_action(item)
                if language is None:
                    # shortcut: one language per series, from the first episode; upgrade if per-episode originals appear
                    language = self._language(action)
                episodes.append(
                    Episode(
                        id_=require_string(item.get("id"), "episode ID"),
                        service=type(self),
                        title=show_name,
                        season=require_int(visuals.get("seasonNumber"), "season number"),
                        number=require_int(visuals.get("episodeNumber"), "episode number"),
                        name=optional_string(visuals.get("episodeTitle")),
                        year=self._year(visuals),
                        language=language,
                        data={"resource_id": require_string(action.get("resourceId"), "episode resource ID")},
                        description=self._description(visuals),
                    )
                )
        return episodes

    def _season_items(self, season_id: str) -> list[JsonObject]:
        items: list[JsonObject] = []
        episode_ids: set[str] = set()
        offset = 0
        while True:
            response = self.session.get(
                self._endpoint("season", id=season_id),
                params={"limit": 200, "offset": offset},
                headers=self._auth_headers(),
            )
            response.raise_for_status()
            data = require_object(require_object(response.json(), "season response").get("data"), "season data")
            season = require_object(data.get("season"), "season")
            page = [require_object(value, "episode") for value in require_list(season.get("items"), "episodes")]
            pagination = require_object(season.get("pagination"), "season pagination")
            has_more = pagination.get("hasMore")
            current_offset = optional_int(pagination.get("currentOffset"))
            if not isinstance(has_more, bool) or current_offset != offset:
                raise ValueError("Disney+ returned invalid season pagination")
            page_ids = [require_string(item.get("id"), "episode ID") for item in page]
            if len(page_ids) != len(set(page_ids)) or episode_ids.intersection(page_ids):
                raise ValueError("Disney+ returned repeated episodes in season pagination")
            episode_ids.update(page_ids)
            items.extend(page)
            next_offset = offset + len(page)
            total = optional_int(pagination.get("totalCount"))
            if has_more and total is None:
                raise ValueError("Disney+ returned invalid season pagination")
            if not has_more or (total is not None and next_offset >= total):
                return items
            if not page:
                raise ValueError("Disney+ returned an empty non-terminal season page")
            offset = next_offset

    def _language(self, action: JsonObject) -> Language:
        availability_id = require_string(action.get("availId"), "availability ID")
        response = self.session.get(
            self._endpoint("player_experience", id=availability_id),
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        data = require_object(
            require_object(response.json(), "player experience response").get("data"), "player experience data"
        )
        experience = require_object(data.get("playerExperience"), "player experience")
        audio = require_object(experience.get("audioSelection"), "audio selection")
        return Language.get(require_string(audio.get("default"), "original language"))

    @staticmethod
    def _playback_action(value: JsonObject) -> JsonObject:
        actions = [require_object(item, "title action") for item in require_list(value.get("actions"), "title actions")]
        action = next((item for item in actions if item.get("type") == "playback"), None)
        if action is None:
            raise ValueError("Disney+ title is not playable")
        return action

    @staticmethod
    def _description(visuals: JsonObject) -> str | None:
        value = visuals.get("description")
        if not isinstance(value, dict):
            return None
        description = require_object(value, "description")
        return next(
            (text for key in ("full", "medium", "brief") if (text := optional_string(description.get(key)))),
            None,
        )

    @staticmethod
    def _year(visuals: JsonObject) -> int | None:
        parts = visuals.get("metastringParts")
        if not isinstance(parts, dict):
            return None
        years = require_object(parts, "metadata strings").get("releaseYearRange")
        if not isinstance(years, dict):
            return None
        years = require_object(years, "release years")
        return optional_int(years.get("startYear"))

    def get_tracks(self, title: Title_T) -> Tracks:
        title_data = require_object(title.data, "title data")
        resource_id = require_string(title_data.get("resource_id"), "playback resource ID")
        payload = {
            "playbackId": resource_id,
            "playback": {
                "attributes": {
                    "codecs": {"supportsMultiCodecMaster": False},
                    "protocol": "HTTPS",
                    "frameRates": [60],
                    "assetInsertionStrategy": "SGAI",
                    "playbackInitializationContext": "ONLINE",
                    "resolution": {"max": ["1280x720"]},
                }
            },
        }
        response = self.session.post(
            self._endpoint("playback"),
            json=payload,
            headers=self._auth_headers(Accept="application/vnd.media-service+json"),
        )
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        stream = require_object(playback.get("stream"), "playback stream")
        source = require_object(require_list(stream.get("sources"), "playback sources")[0], "playback source")
        complete = require_object(source.get("complete"), "complete playback source")
        manifest_url = require_string(complete.get("url"), "manifest URL")
        manifest = urlsplit(manifest_url)
        if manifest.scheme != "https" or not manifest.hostname:
            raise ValueError("Disney+ returned invalid manifest URL")
        self._playback[str(title.id)] = playback
        return HLS.from_url(manifest_url, session=self.session).to_tracks(language=title.language)

    def get_chapters(self, title: Title_T) -> Chapters:
        playback = self._playback.get(str(title.id))
        if not playback:
            return Chapters()
        stream = require_object(playback.get("stream"), "playback stream")
        editorial = stream.get("editorial", [])
        names = {"recap_start": "Recap", "intro_start": "Intro", "up_next": "Credits", "tag_start": "Tag"}
        markers: dict[int, str] = {}
        for value in require_list(editorial, "editorial markers"):
            marker = require_object(value, "editorial marker")
            label = optional_string(marker.get("label"))
            milliseconds = optional_int(marker.get("offsetMillis"))
            if label in names and milliseconds is not None:
                markers.setdefault(milliseconds, names[label])
        return Chapters(Chapter(milliseconds / 1000, markers[milliseconds]) for milliseconds in sorted(markers))

    def get_widevine_license(
        self,
        *,
        challenge: bytes,
        title: Title_T,
        track: AnyTrack,
    ) -> bytes:
        del title, track
        response = self.session.post(
            self._endpoint("license"),
            data=challenge,
            headers=self._auth_headers(**{"Content-Type": "application/octet-stream"}),
        )
        response.raise_for_status()
        return response.content

    def _auth_headers(self, **headers: str) -> dict[str, str]:
        if not self._authorization:
            raise EnvironmentError("Disney+ authentication is not initialized")
        return {"Authorization": self._authorization, **headers}

    def _endpoint(self, name: str, **values: str) -> str:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        endpoint = require_string(endpoints.get(name), f"{name} endpoint").format(**values)
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"Disney+ returned invalid {name} endpoint")
        return endpoint
