import base64
import json
from subprocess import CompletedProcess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import click
import pytest
from requests import HTTPError
from requests.cookies import RequestsCookieJar
from unshackle.core.search_result import SearchResult
from unshackle.core.services import load_service
from unshackle.core.titles import Movies, Series
from unshackle.core.tracks import Tracks

import SEVEN as seven_module
from SEVEN import SEVEN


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
    service._auth_api_key = "public-api-key"
    service._auth_token = jwt()
    service._auth_token_expires_at = 2_000_000_000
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
    assert SEVEN.AUTH_METHODS == ("cookies", "pairing")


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


def test_pairing_lock_works_without_fcntl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeMsvcrt:
        LK_NBLCK = 1

        def __init__(self) -> None:
            self.locked = False

        def locking(self, _descriptor: int, _mode: int, _length: int) -> None:
            self.locked = True

    fake_msvcrt = FakeMsvcrt()
    service = make_service()
    service.config["session_file"] = str(tmp_path / "seven-session.json")
    monkeypatch.setattr("SEVEN.fcntl", None)
    monkeypatch.setattr("SEVEN.msvcrt", fake_msvcrt)

    with service._pairing_lock():
        pass

    assert fake_msvcrt.locked


def test_session_permissions_apply_a_windows_owner_only_acl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "seven-session.json"
    path.touch()
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> CompletedProcess[str]:
        calls.append(command)
        stdout = "desktop\\viewer\n" if command == ["whoami"] else ""
        return CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(seven_module, "IS_WINDOWS", True)
    monkeypatch.setattr(seven_module.subprocess, "run", run)
    monkeypatch.setattr(
        seven_module.os,
        "fchmod",
        lambda _descriptor, _mode: pytest.fail("Windows must not call os.fchmod"),
        raising=False,
    )

    seven_module._restrict_file_permissions(path, 123)

    assert calls == [
        ["whoami"],
        ["icacls", str(path), "/inheritance:r", "/grant:r", "desktop\\viewer:(F)"],
    ]


def test_reading_a_windows_session_reapplies_the_owner_only_acl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "seven-session.json"
    session_file.write_text(
        json.dumps({"device_id": "saved-device", "refresh_token": "saved-refresh"}),
        encoding="utf-8",
    )
    service = make_service()
    service.config["session_file"] = str(session_file)
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> CompletedProcess[str]:
        commands.append(command)
        return CompletedProcess(command, 0, stdout="desktop\\viewer\n" if command == ["whoami"] else "")

    monkeypatch.setattr(seven_module, "IS_WINDOWS", True)
    monkeypatch.setattr(seven_module.subprocess, "run", run)

    assert service._read_paired_state() == {"device_id": "saved-device", "refresh_token": "saved-refresh"}
    assert commands[-1] == ["icacls", str(session_file), "/inheritance:r", "/grant:r", "desktop\\viewer:(F)"]


def test_pairing_lock_times_out_instead_of_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service()
    session_file = tmp_path / "seven-session.json"
    service.config["session_file"] = str(session_file)
    lock = service._pairing_thread_lock(session_file)
    lock.acquire()
    monkeypatch.setattr("SEVEN.PAIRING_LOCK_WAIT_SECONDS", 0)
    try:
        with pytest.raises(TimeoutError, match="Another 7plus process"):
            with service._pairing_lock():
                pass
    finally:
        lock.release()


def test_authenticate_pairs_a_tv_when_cookies_are_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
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
        FakeResponse(
            {"error": "authorization_pending", "description": "Waiting for the viewer"},
            status_code=400,
        ),
        {"access_token": "paired-access", "expires_in": 3600, "refresh_token": "paired-refresh"},
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    monkeypatch.setattr("SEVEN.time.sleep", lambda _seconds: None)

    service.authenticate(cookies=RequestsCookieJar())

    output = capsys.readouterr().out
    assert "ABC123" in output
    assert "https://7plus.com.au/connect" in output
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


def test_authenticate_falls_back_to_cookies_when_saved_pairing_is_rejected(tmp_path: Path) -> None:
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

    service.authenticate(cookies=cookies)

    assert [url for url, _kwargs in service.session.calls] == [
        "https://auth.example/connect/token?api-version=1.1",
        "https://login.example/accounts.getJWT",
    ]
    assert service._paired_state is None


def test_playback_refresh_falls_back_to_cookies_when_pairing_is_revoked(tmp_path: Path) -> None:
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
    )
    service.config.update({"api_key": "tv-client-key", "session_file": str(session_file)})
    cookies = RequestsCookieJar()
    cookies.set("glt_public-api-key", "login-token", domain=".login.7plus.com.au")
    service.authenticate(cookies=cookies)
    service._auth_token_expires_at = 0

    assert service._playback_headers() == {"Authorization": f"Bearer {jwt()}"}

    assert service._paired_state is None
    assert [url for url, _kwargs in service.session.calls] == [
        "https://auth.example/connect/token?api-version=1.1",
        "https://auth.example/connect/token?api-version=1.1",
        "https://login.example/accounts.getJWT",
    ]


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
    monkeypatch.setattr("SEVEN.time.time", lambda: now)
    service.authenticate(cookies=cookies)
    title = service.get_titles()[0]

    class FakeManifest:
        def to_tracks(self, language: object) -> Tracks:
            return Tracks()

    monkeypatch.setattr("SEVEN.DASH.from_url", lambda url, session: FakeManifest())

    service.get_tracks(title)

    auth_calls = [call for call in service.session.calls if call[0] == "https://login.example/accounts.getJWT"]
    assert len(auth_calls) == 2
    assert auth_calls[1][1]["data"]["login_token"] == "login-token"
    playback_call = service.session.calls[-1]
    assert playback_call[1]["headers"] == {"Authorization": f"Bearer {refreshed_token}"}


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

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


def test_colon_title_is_treated_as_a_search_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("SEVEN.Service.__init__", lambda *_: None)

    service = SEVEN(click.Context(SEVEN.cli), "NCIS: New Orleans")

    assert service.title == "NCIS: New Orleans"
    assert service.title_path == ""
    assert service.episode_id is None


def test_search_maps_canonical_show_results() -> None:
    service = make_service(search_payload(), title="NCIS", title_path="", episode_id=None)

    results = list(service.search())

    assert len(results) == 1
    assert isinstance(results[0], SearchResult)
    assert results[0].id == "637492"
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


def test_search_skips_entries_it_cannot_map() -> None:
    valid = search_payload()[0]
    payload = [
        "not an object",
        {"id": "1", "type": "SeriesCard", "contentLink": {"url": "/no-image"}},
        {**valid, "contentLink": {"url": "/ncis"}, "id": ""},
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

    monkeypatch.setattr("SEVEN.DASH.from_url", fake_from_url)

    assert service.get_tracks(title) is expected_tracks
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

    monkeypatch.setattr("SEVEN.HLS.from_url", fake_from_url)

    service.get_tracks(title)

    assert parse_qs(urlsplit(str(parsed["url"])).query, keep_blank_values=True) == {
        "ticket": ["opaque"],
        "rule": [""],
    }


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

    monkeypatch.setattr("SEVEN.DASH.from_url", lambda url, session: FakeManifest())

    service.get_tracks(title)
