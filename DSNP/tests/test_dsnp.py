from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import requests
import pytest
from langcodes import Language
from requests.cookies import RequestsCookieJar

from DSNP import DSNP
from unshackle.core.credential import Credential
from unshackle.core.service import Service
from unshackle.core.services import load_service
from unshackle.core.titles import Movie, Movies, Series
from unshackle.core.tracks import Tracks


CONFIG = {
    "endpoints": {
        "home": "https://www.disneyplus.com",
        "bamsdk_config": "https://client-sdk-configs.bamgrid.com/bam-sdk/v7.0/disney-svod-3d9324fc/android/v19.0.0/google/tv/prod.json",
        "register": "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql",
        "graphql": "https://disney.api.edge.bamgrid.com/v1/public/graphql",
        "page": "https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{id}",
        "season": "https://disney.api.edge.bamgrid.com/explore/v1.10/season/{id}",
        "player_experience": "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/{id}",
        "playback": "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular",
        "license": "https://disney.playback.edge.bamgrid.com/widevine/v1/obtain-license",
    },
    "bamsdk": {
        "platform": "javascript/windows/chrome",
        "version": "32.6",
        "application_version": "1.1.2",
    },
}


class FakeResponse:
    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        text: str = "",
        content: bytes = b"",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.payload = payload
        self.text = text
        self.content = content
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


def service_with(session: FakeSession, title_id: str = "422f6dcc-226f-44e7-98d4-22de69b31cf3") -> DSNP:
    service = object.__new__(DSNP)
    service.config = CONFIG
    service.session = session
    service.title_id = title_id
    service._playback = {}
    service._authorization = "Bearer test-session"
    return service


def playback_action(resource_id: str, availability_id: str) -> dict[str, str]:
    return {
        "type": "playback",
        "resourceId": resource_id,
        "availId": availability_id,
    }


def player_experience(language: str) -> FakeResponse:
    return FakeResponse(
        payload={
            "data": {
                "playerExperience": {
                    "audioSelection": {"default": language},
                }
            }
        }
    )


def test_unshackle_discovers_dsnp_service() -> None:
    service_class = load_service(Path("DSNP/__init__.py"))

    assert issubclass(service_class, Service)
    assert service_class.__name__ == "DSNP"
    assert DSNP.cli.name == "DSNP"
    assert DSNP.AUTH_METHODS == ("credentials",)


def test_parse_title_accepts_id_and_disney_url() -> None:
    title_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"

    assert DSNP.parse_title(title_id) == title_id
    assert DSNP.parse_title(f"entity-{title_id}") == title_id
    assert DSNP.parse_title(f"https://www.disneyplus.com/en-au/browse/entity-{title_id}") == title_id


def test_authenticate_registers_logs_in_and_selects_default_profile() -> None:
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-test-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-session"}}}}
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["password"], "nextOperation": "password"}}}),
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
                        "extensions": {"sdk": {"token": {"accessToken": "account-session"}}},
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {"sdk": {"token": {"accessToken": "profile-session"}}},
                    }
                ),
            ],
        }
    )
    service = service_with(session)

    service.authenticate(credential=Credential("viewer@example.test", "test-value"))

    assert service._authorization == "Bearer profile-session"
    assert "Authorization" not in session.headers
    assert session.headers["x-bamsdk-client-id"] == "disney-web"
    assert [call[0:2] for call in session.calls] == [
        ("GET", home),
        ("POST", register),
        ("POST", graphql),
        ("POST", graphql),
        ("POST", graphql),
    ]
    assert session.calls[2][2]["json"]["operationName"] == "Check"
    assert session.calls[3][2]["json"]["operationName"] == "login"
    assert session.calls[4][2]["json"]["operationName"] == "switchProfile"


def test_authenticate_uses_emailed_otp_when_disney_requires_it() -> None:
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    graphql = "https://disney.api.edge.bamgrid.com/v1/public/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-client-value"}'),
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "device-access"}}}},
                headers={"x-bamtech-region": "us-east-1"},
            ),
            ("POST", graphql): [
                FakeResponse(payload={"data": {"check": {"operations": ["otp"], "nextOperation": "otp"}}}),
                FakeResponse(payload={"data": {"requestOtp": {"accepted": True}}}),
                FakeResponse(payload={"data": {"authenticateWithOtp": {"actionGrant": "action-grant"}}}),
                FakeResponse(
                    payload={
                        "data": {
                            "loginWithActionGrant": {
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
                FakeResponse(
                    payload={
                        "data": {"switchProfile": {"account": {"id": "account-1"}}},
                        "extensions": {"sdk": {"token": {"accessToken": "profile-access"}}},
                    }
                ),
            ],
        }
    )
    service = service_with(session)

    with patch.object(service, "request_input", return_value="123456") as request_input:
        service.authenticate(credential=Credential("person@example.com", "saved-value"))

    request_input.assert_called_once_with("Enter the six-digit Disney+ code emailed to person@example.com")
    operations = [call[2]["json"]["operationName"] for call in session.calls if call[0] == "POST"]
    assert operations == [
        "registerDevice",
        "Check",
        "requestOtp",
        "authenticateWithOtp",
        "loginWithActionGrant",
        "switchProfile",
    ]
    assert "saved-value" not in repr(session.calls[2:])
    assert service._authorization == "Bearer profile-access"


def test_authenticate_uses_device_pairing_without_credentials() -> None:
    home = "https://www.disneyplus.com"
    register = "https://disney.api.edge.bamgrid.com/graph/v1/device/graphql"
    session = FakeSession(
        {
            ("GET", home): FakeResponse(text='{"clientId":"disney-web","clientApiKey":"public-client-value"}'),
            ("POST", register): FakeResponse(
                payload={
                    "extensions": {
                        "sdk": {
                            "session": {"sessionId": "device-session"},
                            "token": {
                                "accessToken": "device-access",
                                "refreshToken": "device-refresh",
                            },
                        }
                    }
                },
                headers={"x-bamtech-region": "us-east-1"},
            ),
        }
    )
    service = service_with(session)
    paired = {"extensions": {"sdk": {"token": {"accessToken": "paired-access"}}}}

    with patch.object(service, "_device_login", return_value=paired) as device_login:
        service.authenticate()

    device_login.assert_called_once()
    assert device_login.call_args.args[1:] == ("us-east-1", "public-client-value")
    assert service._authorization == "Bearer paired-access"


def test_device_pairing_relays_code_and_exchanges_refresh_tokens() -> None:
    config_url = CONFIG["endpoints"]["bamsdk_config"]
    graphql = CONFIG["endpoints"]["graphql"]
    register = CONFIG["endpoints"]["register"]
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
            ("POST", graphql): FakeResponse(
                payload={
                    "data": {
                        "requestLicensePlate": {
                            "licensePlate": "ABC123",
                            "expiresInSeconds": 600,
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
            ("POST", register): FakeResponse(
                payload={"extensions": {"sdk": {"token": {"accessToken": "paired-access"}}}}
            ),
        }
    )
    service = service_with(session)
    service.session.proxies["all"] = "http://proxy.example:8080"
    device = {
        "extensions": {
            "sdk": {
                "session": {"sessionId": "device-session"},
                "token": {"accessToken": "device-access", "refreshToken": "device-refresh"},
            }
        }
    }
    pairing_class = MagicMock()

    with (
        patch.dict(DSNP._pairing_client.__globals__, {"DevicePairing": pairing_class}),
        patch.object(
            service,
            "wait_for_approval",
            return_value={"refreshToken": "paired-refresh"},
        ) as wait_for_approval,
    ):
        result = service._device_login(device, "us-east-1", "public-client-value")

    assert pairing_class.call_args.kwargs["proxy"] == "http://proxy.example:8080"
    pairing_class.return_value.start.assert_called_once_with()
    pairing_class.return_value.close.assert_called_once_with()
    assert wait_for_approval.call_args.args[0] == ("Open https://www.disneyplus.com/begin and enter code ABC123")
    assert wait_for_approval.call_args.args[1] is pairing_class.return_value.poll
    assert result["extensions"]["sdk"]["token"]["accessToken"] == "paired-access"
    assert session.calls[-2][2]["data"]["actor_token"] == "device-refresh"
    assert session.calls[-1][2]["json"]["operationName"] == "refreshToken"


def test_device_pairing_closes_when_start_is_interrupted() -> None:
    service = service_with(FakeSession({}))
    device = {"extensions": {"sdk": {"token": {"accessToken": "device-access"}}}}
    pairing = MagicMock()
    pairing.start.side_effect = KeyboardInterrupt

    with (
        patch.object(service, "_bamsdk_config", return_value={}),
        patch.object(service, "_request_license_plate", return_value=("ABC123", 600)),
        patch.object(service, "_pairing_client", return_value=pairing),
        pytest.raises(KeyboardInterrupt),
    ):
        service._device_login(device, "us-east-1", "public-client-value")

    pairing.close.assert_called_once_with()


def test_get_titles_returns_movie_metadata() -> None:
    title_id = "e8896bfa-1052-41f7-ae2e-00255d77cf05"
    page_url = f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{title_id}"
    language_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/movie-avail"
    session = FakeSession(
        {
            ("GET", page_url): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {
                                    "type": "details",
                                    "visuals": {
                                        "title": "Moana",
                                        "description": {"full": "An ocean adventure."},
                                        "metastringParts": {"releaseYearRange": {"startYear": "2016"}},
                                    },
                                    "actions": [playback_action("movie-resource", "movie-avail")],
                                }
                            ]
                        }
                    }
                }
            ),
            ("GET", language_url): player_experience("en"),
        }
    )
    service = service_with(session, title_id)

    titles = service.get_titles()

    assert isinstance(titles, Movies)
    assert len(titles) == 1
    assert titles[0].name == "Moana"
    assert titles[0].year == 2016
    assert titles[0].language == Language.get("en")
    assert titles[0].data == {"resource_id": "movie-resource"}


def test_get_titles_paginates_series_episodes() -> None:
    title_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"
    page_url = f"https://disney.api.edge.bamgrid.com/explore/v1.10/page/entity-{title_id}"
    season_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/season/season-1"
    session = FakeSession(
        {
            ("GET", page_url): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {
                                    "type": "details",
                                    "visuals": {"title": "The Mandalorian"},
                                },
                                {
                                    "type": "episodes",
                                    "seasons": [{"id": "season-1"}],
                                },
                            ]
                        }
                    }
                }
            ),
            ("GET", season_url): [
                FakeResponse(
                    payload={
                        "data": {
                            "season": {
                                "items": [
                                    {
                                        "id": "episode-1",
                                        "visuals": {
                                            "seasonNumber": 1,
                                            "episodeNumber": 1,
                                            "episodeTitle": "Chapter 1",
                                            "description": {"medium": "The journey begins."},
                                        },
                                        "actions": [playback_action("resource-1", "avail-1")],
                                    }
                                ],
                                "pagination": {
                                    "hasMore": True,
                                    "hasPrev": False,
                                    "currentOffset": 0,
                                    "totalCount": 2,
                                },
                            }
                        }
                    }
                ),
                FakeResponse(
                    payload={
                        "data": {
                            "season": {
                                "items": [
                                    {
                                        "id": "episode-2",
                                        "visuals": {
                                            "seasonNumber": 1,
                                            "episodeNumber": 2,
                                            "episodeTitle": "Chapter 2",
                                        },
                                        "actions": [playback_action("resource-2", "avail-2")],
                                    }
                                ],
                                "pagination": {
                                    "hasMore": False,
                                    "hasPrev": True,
                                    "currentOffset": 1,
                                    "totalCount": 2,
                                },
                            }
                        }
                    }
                ),
            ],
            ("GET", "https://disney.api.edge.bamgrid.com/explore/v1.10/playerExperience/avail-1"): player_experience(
                "en"
            ),
        }
    )
    service = service_with(session, title_id)

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(episode.season, episode.number, episode.name) for episode in titles] == [
        (1, 1, "Chapter 1"),
        (1, 2, "Chapter 2"),
    ]
    assert [episode.language for episode in titles] == [Language.get("en"), Language.get("en")]
    season_calls = [call for call in session.calls if call[1] == season_url]
    assert [call[2]["params"]["offset"] for call in season_calls] == [0, 1]


def test_get_titles_looks_up_the_series_language_once() -> None:
    title_id = "422f6dcc-226f-44e7-98d4-22de69b31cf3"
    base = "https://disney.api.edge.bamgrid.com/explore/v1.10"

    def season_response(season: int) -> FakeResponse:
        items = [
            {
                "id": f"episode-{season}-{number}",
                "visuals": {"seasonNumber": season, "episodeNumber": number},
                "actions": [playback_action(f"resource-{season}-{number}", f"avail-{season}-{number}")],
            }
            for number in range(1, 11)
        ]
        return FakeResponse(
            payload={
                "data": {
                    "season": {
                        "items": items,
                        "pagination": {"hasMore": False, "hasPrev": False, "currentOffset": 0, "totalCount": 10},
                    }
                }
            }
        )

    session = FakeSession(
        {
            ("GET", f"{base}/page/entity-{title_id}"): FakeResponse(
                payload={
                    "data": {
                        "page": {
                            "containers": [
                                {"type": "details", "visuals": {"title": "Bluey"}},
                                {"type": "episodes", "seasons": [{"id": "season-1"}, {"id": "season-2"}]},
                            ]
                        }
                    }
                }
            ),
            ("GET", f"{base}/season/season-1"): season_response(1),
            ("GET", f"{base}/season/season-2"): season_response(2),
            ("GET", f"{base}/playerExperience/avail-1-1"): player_experience("en"),
        }
    )
    service = service_with(session, title_id)

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 20
    assert {episode.language for episode in titles} == {Language.get("en")}
    assert [call[1] for call in session.calls if "playerExperience" in call[1]] == [
        f"{base}/playerExperience/avail-1-1"
    ]
    assert [episode.data["resource_id"] for episode in titles] == [
        f"resource-{season}-{number}" for season in (1, 2) for number in range(1, 11)
    ]


def test_season_pagination_rejects_a_repeated_page() -> None:
    season_url = "https://disney.api.edge.bamgrid.com/explore/v1.10/season/season-1"
    repeated_page = {
        "data": {
            "season": {
                "items": [{"id": "episode-1"}],
                "pagination": {
                    "hasMore": True,
                    "hasPrev": False,
                    "currentOffset": 0,
                    "totalCount": 2,
                },
            }
        }
    }
    terminal_repeat = {
        "data": {
            "season": {
                "items": [{"id": "episode-1"}],
                "pagination": {
                    "hasMore": False,
                    "hasPrev": True,
                    "currentOffset": 0,
                    "totalCount": 2,
                },
            }
        }
    }
    service = service_with(
        FakeSession(
            {
                ("GET", season_url): [
                    FakeResponse(payload=repeated_page),
                    FakeResponse(payload=terminal_repeat),
                ]
            }
        )
    )

    with pytest.raises(ValueError, match="season pagination"):
        service._season_items("season-1")


def test_playback_chapters_and_widevine_license() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    license_url = "https://disney.playback.edge.bamgrid.com/widevine/v1/obtain-license"
    manifest_url = "https://media.example.test/master.m3u8"
    session = FakeSession(
        {
            ("POST", playback_url): FakeResponse(
                payload={
                    "stream": {
                        "sources": [{"complete": {"url": manifest_url}}],
                        "editorial": [
                            {"label": "intro_start", "offsetMillis": 62_000},
                            {"label": "tag_start", "offsetMillis": 62_000},
                            {"label": "recap_start", "offsetMillis": 0},
                            {"label": "up_next", "offsetMillis": 1_422_000},
                        ],
                    }
                }
            ),
            ("POST", license_url): FakeResponse(content=b"widevine-license"),
        }
    )
    service = service_with(session)
    title = Movie(
        id_="movie-title",
        service=DSNP,
        name="Movie",
        language="en",
        data={"resource_id": "movie-resource"},
    )
    manifest = SimpleNamespace(to_tracks=lambda **kwargs: Tracks())

    with patch("DSNP.HLS.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    assert isinstance(tracks, Tracks)
    from_url.assert_called_once_with(manifest_url, session=session)
    assert session.calls[0][2]["headers"]["Authorization"] == "Bearer test-session"
    assert "Authorization" not in session.headers
    assert (
        service.get_chapters(title).dumps()
        == "CHAPTER01=00:00:00.000\nCHAPTER01NAME=Recap\nCHAPTER02=00:01:02.000\nCHAPTER02NAME=Intro\nCHAPTER03=00:23:42.000\nCHAPTER03NAME=Credits"
    )
    assert service.get_widevine_license(challenge=b"challenge", title=title, track=object()) == b"widevine-license"
    playback_payload = session.calls[0][2]["json"]
    assert playback_payload["playbackId"] == "movie-resource"
    assert playback_payload["playback"]["attributes"]["resolution"] == {"max": ["1280x720"]}


def test_playback_rejects_an_insecure_manifest_url() -> None:
    playback_url = "https://disney.playback.edge.bamgrid.com/v7/playback/ctr-regular"
    session = FakeSession(
        {
            ("POST", playback_url): FakeResponse(
                payload={"stream": {"sources": [{"complete": {"url": "http://media.example.test/master.m3u8"}}]}}
            )
        }
    )
    service = service_with(session)
    title = Movie(
        id_="movie-title",
        service=DSNP,
        name="Movie",
        language="en",
        data={"resource_id": "movie-resource"},
    )

    with pytest.raises(ValueError, match="manifest URL"):
        service.get_tracks(title)
