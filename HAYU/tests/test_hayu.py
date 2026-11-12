import base64
import json
from http.cookiejar import CookieJar
from pathlib import Path
from unittest.mock import patch

import pytest
from requests import HTTPError
from requests.cookies import RequestsCookieJar, create_cookie
from unshackle.core.search_result import SearchResult
from unshackle.core.services import load_service
from unshackle.core.titles import Series

from HAYU import HAYU


API_KEY = "4_testapikey"
GLT_COOKIE = f"glt_{API_KEY}"


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload

    @property
    def content(self) -> bytes:
        assert isinstance(self.payload, bytes)
        return self.payload


class FailingResponse(FakeResponse):
    def __init__(self, message: str) -> None:
        super().__init__({})
        self.message = message

    def raise_for_status(self) -> None:
        raise HTTPError(self.message)


class FakeSession:
    def __init__(self, responses: dict[tuple[str, str], object]) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.cookies: CookieJar = RequestsCookieJar()

    def _request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        payload = self.responses.pop((method, url), None)
        if payload is None:
            raise AssertionError(f"Unexpected {method} {url}")
        return FakeResponse(payload)

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        return self._request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        return self._request("POST", url, **kwargs)


def jwt(expiration: int = 4_102_444_800) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiration}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{payload}.signature"


def show_payload() -> dict[str, object]:
    return {
        "header": {
            "show": {
                "id": "29518376363",
                "title": "Below Deck",
                "description": "Upstairs and downstairs worlds collide at sea.",
            }
        },
        "seasons": [
            {"number": 1, "id": "60663336200", "isActive": True},
            {"number": 2, "id": "29542952260", "isActive": False},
        ],
        "episodes": {"items": []},
    }


def season_item(
    identifier: str = "30034472282",
    number: int = 0,
    title: str = "All Hands on Deck",
    *,
    subtype: str = "episode",
    is_trailer: bool = False,
) -> dict[str, object]:
    return {
        "id": identifier,
        "guid": "VLP01",
        "episodeTitle": title,
        "mediaUrl": f"https://link.theplatform.eu/s/RDXHfC/media/media-{identifier}",
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": number,
        "duration": 1297.23,
        "isAvailable": False,
        "isTrailer": is_trailer,
        "subtype": subtype,
    }


def season_payload(*items: dict[str, object]) -> dict[str, object]:
    return {"type": "season", "seasonId": "60663336200", "items": list(items) or [season_item()]}


def episode_payload() -> dict[str, object]:
    return {
        "id": 30034472282,
        "title": "Below Deck",
        "episodeTitle": "All Hands on Deck",
        "mediaUrl": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282",
        "seasonId": 60663336200,
        "tvSeasonNumber": 1,
        "tvSeasonEpisodeNumber": 0,
        "subtype": "episode",
        "show": {"id": "29518376363", "title": "Below Deck", "description": "Yachties."},
    }


def search_payload() -> dict[str, object]:
    return {
        "shows": {
            "items": [
                {
                    "id": "29518376363",
                    "title": "Below Deck",
                    "description": "Upstairs and downstairs worlds collide at sea.",
                }
            ]
        }
    }


def smil_payload(
    manifest: str = "https://manifest.example/below-deck/manifest.mpd",
    release_pid: str = "pQrStUvWxYz1",
) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<smil xmlns="http://www.w3.org/2005/SMIL21/Language">
  <body>
    <seq>
      <video src="{manifest}" guid="media-30034472282">
        <param name="trackingData" value="aid=2669535363|pid={release_pid}|cid=media-30034472282"/>
      </video>
    </seq>
  </body>
</smil>""".encode()


def smil_error_payload(title: str = "InvalidAuthToken") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<smil xmlns="http://www.w3.org/2005/SMIL21/Language">
  <body>
    <ref src="https://link.theplatform.eu/s/RDXHfC/media/media-30034472282" title="{title}" guid="media-30034472282"/>
  </body>
</smil>""".encode()


def make_service(
    responses: dict[tuple[str, str], object] | None = None,
    *,
    title: str = "https://www.hayu.com/show/29518376363",
    content_type: str = "show",
    content_id: str = "29518376363",
) -> HAYU:
    service = object.__new__(HAYU)
    service.title = title
    service.content_type = content_type
    service.content_id = content_id
    service._glt = None
    service._jwt = None
    service._jwt_exp = 0
    service._mpx_token = None
    service._mpx_exp = 0.0
    service.session = FakeSession(responses or {})
    service.config = {
        "endpoints": {
            "show": "https://api.example/page/show/{show_id}?portabilityEcho=true&platform=web",
            "season": "https://api.example/content/season/{season_id}?portabilityEcho=true&platform=web",
            "episode": "https://api.example/content/episode/{episode_id}?portabilityEcho=true&platform=web",
            "search": "https://api.example/content/search?q={query}&portabilityEcho=true&platform=web",
            "jwt": "https://idp.example/accounts.getJWT",
            "authorize": "https://api.example/user/authorize?portabilityEcho=true&platform=web",
        },
        "gigya": {
            "site_id": API_KEY,
            "jwt_expiration": 86400,
            "jwt_fields": "firstName,lastName,loginProvider,data.country",
        },
        "mpx": {
            "token_guard_seconds": 100,
            "release_url": "{media_url}?auth={auth_token}&formats=MPEG-DASH+widevine&format=SMIL"
            "&tracking=true&assetTypes=Dash%20Video%20Widevine",
            "license_url": "https://license.example/getRawWidevineLicense?schema=1.0&token={auth_token}"
            "&account=http://account.example/2669535363&releasePid={release_pid}",
        },
    }
    return service


def make_authenticated_service(
    responses: dict[tuple[str, str], object] | None = None, **kwargs: object
) -> HAYU:
    service = make_service(responses, **kwargs)
    service._glt = "glt-token"
    service._mpx_token = "mpx-token"
    service._mpx_exp = float("inf")
    return service


def glt_cookie_jar(value: str = "glt-token") -> RequestsCookieJar:
    jar = RequestsCookieJar()
    jar.set_cookie(create_cookie(name=GLT_COOKIE, value=value, domain=".hayu.com"))
    jar.set_cookie(create_cookie(name="gmid", value="gmid-token", domain=".idp.hayu.com"))
    return jar


def test_unshackle_loader_finds_tag_named_service() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "HAYU"
    assert service_class.cli.name == "HAYU"
    assert service_class.AUTH_METHODS == ("cookies",)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.hayu.com/show/29518376363", ("show", "29518376363")),
        ("https://www.hayu.com/show/season/60663336200", ("season", "60663336200")),
        ("https://www.hayu.com/show/episode/30034472282", ("episode", "30034472282")),
        ("https://hayu.com/show/29518376363", ("show", "29518376363")),
        (
            "https://www.hayu.com/watch/episode/below-deck/all-hands-on-deck/30034472282",
            ("episode", "30034472282"),
        ),
    ],
)
def test_parse_title_accepts_hayu_url_shapes(url: str, expected: tuple[str, str]) -> None:
    assert HAYU.parse_title(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/show/29518376363",
        "http://www.hayu.com/show/29518376363",
        "https://www.hayu.com/show",
        "https://www.hayu.com/show/not-a-number",
        "https://www.hayu.com/player/episode/30034472282",
    ],
)
def test_parse_title_rejects_untrusted_or_unsupported_urls(url: str) -> None:
    with pytest.raises(ValueError, match="Hayu"):
        HAYU.parse_title(url)


def test_authenticate_rejects_cookie_jar_without_gigya_login_token() -> None:
    service = make_service()

    with pytest.raises(ValueError, match=GLT_COOKIE):
        service.authenticate(cookies=RequestsCookieJar())

def test_authenticate_rejects_cookie_jar_without_the_idp_session_cookie() -> None:
    service = make_service()
    jar = RequestsCookieJar()
    jar.set_cookie(create_cookie(name=GLT_COOKIE, value="glt-token", domain=".hayu.com"))
    jar.set_cookie(create_cookie(name="gmid", value="wrong-domain", domain=".notidp.hayu.com"))

    with pytest.raises(ValueError, match="gmid"):
        service.authenticate(cookies=jar)


def test_authenticate_exchanges_gigya_jwt_for_an_mpx_token() -> None:
    token = jwt()
    service = make_service(
        {
            ("POST", "https://idp.example/accounts.getJWT"): {
                "id_token": token,
                "statusCode": 200,
            },
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "mpx-token",
                "duration": 3600.0,
            },
        }
    )

    # The real glt cookie is percent-encoded and ends with a |UUID= suffix; the web SDK
    # decodes the value and strips the suffix before posting it as login_token.
    service.authenticate(cookies=glt_cookie_jar("st2.s.a%2Fb%3D%3D%7CUUID%3Dcafef00d"))

    assert service._mpx_token == "mpx-token"
    jwt_call = next(call for call in service.session.calls if call[1].endswith("/accounts.getJWT"))
    assert jwt_call[0] == "POST"
    assert jwt_call[2]["data"] == {
        "APIKey": API_KEY,
        "login_token": "st2.s.a/b==",
        "expiration": 86400,
        "fields": "firstName,lastName,loginProvider,data.country",
    }
    post_call = next(call for call in service.session.calls if "/user/authorize" in call[1])
    assert post_call[2]["headers"] == {"Authorization": f"Bearer {token}"}


def test_authenticate_reuses_cached_tokens_for_the_same_cookie() -> None:
    service = make_service(
        {
            ("POST", "https://idp.example/accounts.getJWT"): {"id_token": jwt(), "statusCode": 200},
            ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
                "token": "mpx-token",
                "duration": 3600,
            },
        }
    )
    service.authenticate(cookies=glt_cookie_jar())

    service.authenticate(cookies=glt_cookie_jar())

    assert len(service.session.calls) == 2


def test_authenticate_with_a_new_cookie_drops_the_old_account_tokens() -> None:
    responses = {
        ("POST", "https://idp.example/accounts.getJWT"): {"id_token": jwt(), "statusCode": 200},
        ("POST", "https://api.example/user/authorize?portabilityEcho=true&platform=web"): {
            "token": "mpx-token-b",
            "duration": 3600,
        },
    }
    service = make_service(responses)
    service._glt = "old-glt-token"
    service._jwt = jwt()
    service._jwt_exp = 4_102_444_800
    service._mpx_token = "mpx-token-a"
    service._mpx_exp = float("inf")

    service.authenticate(cookies=glt_cookie_jar("new-glt-token"))

    assert service._mpx_token == "mpx-token-b"
    jwt_call = next(call for call in service.session.calls if call[1].endswith("/accounts.getJWT"))
    assert jwt_call[2]["data"]["login_token"] == "new-glt-token"


def test_get_titles_maps_a_show_to_every_season_episode() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): show_payload(),
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 0, "All Hands on Deck"),
                season_item("30034472283", 1, "It's Not Easy Being Green"),
                season_item("30034472284", 2, "Trailer", subtype="fftus", is_trailer=True),
            ),
            ("GET", "https://api.example/content/season/29542952260?portabilityEcho=true&platform=web"): {
                "type": "season",
                "seasonId": "29542952260",
                "items": [
                    {
                        **season_item("30034472290", 1, "New Season"),
                        "tvSeasonNumber": 2,
                    }
                ],
            },
        }
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert len(titles) == 3
    first = titles[0]
    assert first.id == "30034472282"
    assert first.title == "Below Deck"
    assert first.season == 1
    assert first.number == 0
    assert first.name == "All Hands on Deck"
    assert first.data["media_url"] == "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"
    assert titles[2].season == 2


def test_get_titles_episode_url_lists_the_whole_show() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/episode/30034472282?portabilityEcho=true&platform=web"): episode_payload(),
            ("GET", "https://api.example/page/show/29518376363?portabilityEcho=true&platform=web"): show_payload(),
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472282", 0, "All Hands on Deck"),
                season_item("30034472283", 1, "It's Not Easy Being Green"),
            ),
            ("GET", "https://api.example/content/season/29542952260?portabilityEcho=true&platform=web"): {
                "type": "season",
                "seasonId": "29542952260",
                "items": [{**season_item("30034472290", 1, "New Season"), "tvSeasonNumber": 2}],
            },
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(episode.season, episode.number) for episode in titles] == [(1, 0), (1, 1), (2, 1)]
    assert all(episode.title == "Below Deck" for episode in titles)


def test_get_titles_season_url_uses_the_episode_show_title() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/season/60663336200?portabilityEcho=true&platform=web"): season_payload(
                season_item("30034472284", 0, "Trailer", subtype="fftus", is_trailer=True),
                season_item("30034472282", 1, "It's Not Easy Being Green"),
            ),
            ("GET", "https://api.example/content/episode/30034472282?portabilityEcho=true&platform=web"): episode_payload(),
        },
        title="https://www.hayu.com/show/season/60663336200",
        content_type="season",
        content_id="60663336200",
    )

    titles = service.get_titles()

    assert len(titles) == 1
    assert titles[0].title == "Below Deck"


def test_get_titles_raises_the_api_error_message() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/page/show/1?portabilityEcho=true&platform=web"): {
                "success": False,
                "isException": True,
                "message": "The show is not available",
                "errorCode": "5076",
                "statusCode": 404,
            }
        },
        title="https://www.hayu.com/show/1",
        content_id="1",
    )

    with pytest.raises(ValueError, match="The show is not available"):
        service.get_titles()


def test_get_tracks_resolves_the_smil_and_stamps_the_release_pid() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload(),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = type(
        "FakeManifest",
        (),
        {
            "to_tracks": lambda self, language: [
                type("FakeVideo", (), {"data": {}, "drm": None})(),
                type("FakeAudio", (), {"data": {}, "drm": None})(),
            ]
        },
    )()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with patch("HAYU.DASH.from_url", return_value=manifest) as from_url:
        tracks = service.get_tracks(title)

    from_url.assert_called_once_with(url="https://manifest.example/below-deck/manifest.mpd", session=service.session)
    assert all(track.data["hayu_release_pid"] == "pQrStUvWxYz1" for track in tracks)


@pytest.mark.parametrize(
    "media_url",
    [
        "http://link.theplatform.eu/s/RDXHfC/media/episode",
        "https://example.invalid/s/RDXHfC/media/episode",
        "https://user:password@link.theplatform.eu/s/RDXHfC/media/episode",
    ],
)
def test_get_tracks_rejects_unsafe_media_url_before_requesting_a_token(media_url: str) -> None:
    service = make_service({})
    title = type("FakeTitle", (), {"data": {"media_url": media_url}, "language": None})()

    with patch.object(service, "mpx_token") as mpx_token:
        with pytest.raises(
            ValueError,
            match="Hayu episode media URL must use HTTPS on link.theplatform.eu",
        ):
            service.get_tracks(title)

    mpx_token.assert_not_called()
    assert service.session.calls == []


def test_get_tracks_sanitizes_token_bearing_request_failures() -> None:
    service = make_authenticated_service()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/episode"},
            "language": None,
        },
    )()

    with patch.object(
        service.session,
        "get",
        return_value=FailingResponse("401 for a playback URL containing mpx-token"),
    ):
        with pytest.raises(ValueError, match="Hayu playback request failed") as error:
            service.get_tracks(title)

    assert "mpx-token" not in str(error.value)
    assert error.value.__cause__ is None


def test_get_tracks_accepts_a_video_element_with_a_title_attribute() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_payload().replace(b"<video src=", b'<video title="Below Deck" src='),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    manifest = type("FakeManifest", (), {"to_tracks": lambda self, language: []})()
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with patch("HAYU.DASH.from_url", return_value=manifest) as from_url:
        service.get_tracks(title)

    from_url.assert_called_once_with(url="https://manifest.example/below-deck/manifest.mpd", session=service.session)


def test_get_tracks_raises_the_smil_error_title() -> None:
    service = make_authenticated_service(
        {
            (
                "GET",
                "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282?auth=mpx-token"
                "&formats=MPEG-DASH+widevine&format=SMIL&tracking=true&assetTypes=Dash%20Video%20Widevine",
            ): smil_error_payload("InvalidAuthToken"),
        },
        title="https://www.hayu.com/show/episode/30034472282",
        content_type="episode",
        content_id="30034472282",
    )
    title = type(
        "FakeTitle",
        (),
        {
            "data": {"media_url": "https://link.theplatform.eu/s/RDXHfC/media/media-30034472282"},
            "language": None,
        },
    )()

    with pytest.raises(ValueError, match="InvalidAuthToken"):
        service.get_tracks(title)


def test_get_widevine_license_posts_the_challenge_and_returns_raw_bytes() -> None:
    service = make_authenticated_service(
        {
            (
                "POST",
                "https://license.example/getRawWidevineLicense?schema=1.0&token=mpx-token"
                "&account=http://account.example/2669535363&releasePid=pQrStUvWxYz1",
            ): b"license-bytes",
        }
    )
    track = type(
        "FakeTrack",
        (),
        {
            "data": {"hayu_release_pid": "pQrStUvWxYz1"}
        },
    )()

    license_message = service.get_widevine_license(challenge=b"challenge-bytes", title=None, track=track)

    assert license_message == b"license-bytes"
    assert service.session.calls[0][2]["data"] == b"challenge-bytes"


def test_get_widevine_license_uses_a_current_mpx_token() -> None:
    service = make_authenticated_service()
    fresh_url = service.mpx_template("license_url", auth_token="fresh-token", release_pid="pQrStUvWxYz1")
    service.session.responses[("POST", fresh_url)] = b"license-bytes"
    track = type(
        "FakeTrack",
        (),
        {
            "data": {"hayu_release_pid": "pQrStUvWxYz1"}
        },
    )()

    with patch.object(service, "mpx_token", return_value="fresh-token") as mpx_token:
        license_message = service.get_widevine_license(challenge=b"challenge", title=None, track=track)

    assert license_message == b"license-bytes"
    mpx_token.assert_called_once_with()


def test_get_widevine_license_sanitizes_token_bearing_request_failures() -> None:
    service = make_authenticated_service()
    track = type(
        "FakeTrack",
        (),
        {"data": {"hayu_release_pid": "pQrStUvWxYz1"}},
    )()

    with patch.object(
        service.session,
        "post",
        return_value=FailingResponse("401 for a licence URL containing mpx-token"),
    ):
        with pytest.raises(ValueError, match="Hayu licence request failed") as error:
            service.get_widevine_license(challenge=b"challenge", title=None, track=track)

    assert "mpx-token" not in str(error.value)
    assert error.value.__cause__ is None


def test_search_maps_show_results_anonymously() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/search?q=below%20deck&portabilityEcho=true&platform=web"): search_payload(),
        },
        title="below deck",
        content_type="query",
        content_id="below deck",
    )

    results = list(service.search())

    assert len(results) == 1
    assert isinstance(results[0], SearchResult)
    assert results[0].id == "29518376363"
    assert results[0].title == "Below Deck"
    assert results[0].url == "https://www.hayu.com/show/29518376363"


def test_search_returns_nothing_for_a_query_without_shows() -> None:
    service = make_service(
        {
            ("GET", "https://api.example/content/search?q=missing&portabilityEcho=true&platform=web"): {
                "suggested": []
            },
        },
        title="missing",
        content_type="query",
        content_id="missing",
    )

    assert list(service.search()) == []
