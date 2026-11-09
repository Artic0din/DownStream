import json
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langcodes import Language
from lxml.etree import fromstring
from unshackle.core.service import Service
from unshackle.core.services import load_service
from unshackle.core.titles import Movie, Movies, Series
from unshackle.core.utilities import resolve_sort_langs
from unshackle.core.tracks import Audio, Chapters, Tracks, Video

from PMTP import PMTP


class FakeResponse:
    def __init__(
        self,
        *,
        text: str = "",
        content: bytes = b"",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.text = text
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)


LICENCE_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJl"


def playback_page(*, episode: bool = False, entitled: bool = True, content_id: str | None = None) -> str:
    # The live watch page always embeds the stream-limit lock slate and its
    # translation strings; playback detection must not treat them as state.
    content_id = content_id or ("episode_1234" if episode else "movie_1234")
    api_metadata: dict[str, object] = {
        "contentId": content_id,
        "title": "Example Episode" if episode else "Example Movie",
        "description": "Provider description",
        "mediaType": "Full Episode" if episode else "Movie",
        "fullEpisode": True,
        "isLive": False,
        "status": "AVAILABLE" if entitled else "UNAVAILABLE",
        "expired": not entitled,
        "streamingUrl": "https://media.example.test/content/manifest.mpd?session=temporary",
        "playbackEvents": {
            "openCreditStartTime": 10_000,
            "openCreditEndTimeMs": 70_000,
            "endCreditChapterTimeMs": 3_000_000,
            "previewStartTimeMs": None,
        },
    }
    if episode:
        api_metadata.update(
            {
                "seriesTitle": "Example Series",
                "seasonNum": 2,
                "episodeNum": 3,
                "label": "Example Episode",
            }
        )
    else:
        api_metadata["originalReleaseYear"] = 0

    drm = {
        "enabled": True,
        "sessionId": "",
        "ticket": "",
        "name": "Widevine",
        "widevine": {
            "url": "https://cbsi.live.ott.irdeto.com/widevine/getlicense"
            f"?CrmId=cbsi&AccountId=cbsi&SubContentType=Default&ContentId={content_id}",
            "header": {"Authorization": f"Bearer {LICENCE_TOKEN}"},
        },
    }
    lock_slate = (
        '"youve_reached_the_maximum_number_of_simultaneous_video":"You\\u2019ve reached the '
        'maximum number of streams allowed with your account";\n'
        '<div class="video__lock-slate-text">You’ve reached the maximum number of streams allowed '
        "with your account</div>;"
    )
    return f"{lock_slate}\nplayer.apiMetadata = {json.dumps(api_metadata)};\nplayer.drm = {json.dumps(drm)};"


def catalogue_episode(
    content_id: str,
    season: int,
    number: int,
    *,
    with_chapters: bool = True,
) -> dict[str, object]:
    playback_events = {"endCreditChapterTimeMs": 2_400_000} if with_chapters else None
    return {
        "content_id": content_id,
        "type": "Full Episode",
        "series_title": "Ambulance Australia",
        "season_number": str(season),
        "episode_number": str(number),
        "label": f"Episode {number}",
        "description": "Catalogue description",
        "apiMetadata": {
            "contentId": content_id,
            "fullEpisode": True,
            "isLive": False,
            "streamingUrl": "https://media.example.test/content/manifest.mpd?session=temporary",
        },
        "metaData": {
            "contentId": content_id,
            "fullEpisode": True,
            "isServiceAllowed": True,
            "seriesTitle": "Ambulance Australia",
            "showPageURL": "shows/ambulance-australia/video",
            "playbackEvents": playback_events,
        },
    }


def catalogue_page(entries: list[dict[str, object]], total: int) -> str:
    return json.dumps({"result": {"data": entries, "total": total}})


def make_service(*responses: FakeResponse, episode: bool = False, show_slug: str | None = None) -> PMTP:
    service = object.__new__(PMTP)
    service.content_id = None if show_slug else "episode_1234" if episode else "movie_1234"
    service.content_kind = "shows" if episode or show_slug else "movies"
    service.title_path = f"shows/{show_slug}" if show_slug else f"{service.content_kind}/video/{service.content_id}"
    service.config = {
        "base_url": "https://www.paramountplus.com",
        "client": {
            "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
        },
        "endpoints": {
            "home": "/home/",
            "catalogue": "/shows/{slug}/video/xhr/episodes/page/{page}/size/50/xs/0/season/0/",
        },
        "widevine": {
            "host": "cbsi.live.ott.irdeto.com",
            "path": "/widevine/getlicense",
        },
    }
    service.session = FakeSession(*responses)
    service.playready = False
    return service


def test_service_discovery_and_url_boundary() -> None:
    service_class = load_service(Path(__file__).parents[1] / "__init__.py")

    assert service_class.__name__ == "PMTP"
    assert service_class.cli.name == "PMTP"
    assert PMTP.parse_title_url("https://www.paramountplus.com/au/movies/video/movie_1234/") == (
        "movies",
        "movie_1234",
        "movies/video/movie_1234",
    )
    assert PMTP.parse_title_url("https://www.paramountplus.com/au/shows/example-series/video/episode_1234/") == (
        "shows",
        "episode_1234",
        "shows/example-series/video/episode_1234",
    )
    assert PMTP.parse_title_url("https://www.paramountplus.com/shows/ambulance-australia/") == (
        "shows",
        None,
        "shows/ambulance-australia",
    )
    assert PMTP.parse_title_url("https://www.paramountplus.com/au/shows/ambulance-australia/") == (
        "shows",
        None,
        "shows/ambulance-australia",
    )

    with pytest.raises(ValueError, match=r"Paramount\+ Australia movie, episode, or show URL"):
        PMTP.parse_title_url("https://example.test/au/movies/video/movie_1234/")


def test_cookie_authentication_requires_an_entitled_australian_session() -> None:
    page = """
        CBS.UserAuthStatus = true;
        CBS.Registry.userSubscriptionCountry = "AU";
        CBS.Registry.region = { property: "AU" };
        CBS.Registry.user.sub_status = "SUBSCRIBER";
    """
    service = make_service(FakeResponse(text=page))

    with patch.object(Service, "authenticate") as base_authenticate:
        service.authenticate(CookieJar(), None)

    base_authenticate.assert_called_once()
    assert service.session.calls[0][1] == "https://www.paramountplus.com/home/"
    assert service.session.headers["User-Agent"] == service.config["client"]["user_agent"]

    service = make_service(FakeResponse(text=page.replace("SUBSCRIBER", "EXPIRED")))
    with patch.object(Service, "authenticate"), pytest.raises(ValueError, match="active subscription"):
        service.authenticate(CookieJar(), None)


@pytest.mark.parametrize("episode", [False, True])
def test_titles_map_only_full_entitled_content(episode: bool) -> None:
    service = make_service(FakeResponse(text=playback_page(episode=episode)), episode=episode)

    titles = service.get_titles()

    assert isinstance(titles, Series if episode else Movies)
    assert len(titles) == 1
    assert titles[0].id == service.content_id
    assert titles[0].description == "Provider description"
    assert titles[0].data == {
        "title_path": service.title_path,
        "playback_events": {
            "openCreditStartTime": 10_000,
            "openCreditEndTimeMs": 70_000,
            "endCreditChapterTimeMs": 3_000_000,
            "previewStartTimeMs": None,
        },
    }
    if episode:
        assert titles[0].title == "Example Series"
        assert titles[0].season == 2
        assert titles[0].number == 3
    else:
        assert titles[0].name == "Example Movie"
        assert titles[0].year is None

    service = make_service(FakeResponse(text=playback_page(episode=episode, entitled=False)), episode=episode)
    with pytest.raises(ValueError, match="not entitled"):
        service.get_titles()


def test_show_catalogue_paginates_and_maps_episodes() -> None:
    service = make_service(
        FakeResponse(
            text=catalogue_page(
                [catalogue_episode("episode_5001", 5, 1), catalogue_episode("episode_4001", 4, 1, with_chapters=False)],
                3,
            )
        ),
        FakeResponse(text=catalogue_page([catalogue_episode("episode_5002", 5, 2)], 3)),
        show_slug="ambulance-australia",
    )

    titles = service.get_titles()

    assert isinstance(titles, Series)
    assert [(title.season, title.number, title.id) for title in titles] == [
        (4, 1, "episode_4001"),
        (5, 1, "episode_5001"),
        (5, 2, "episode_5002"),
    ]
    assert titles[0].title == "Ambulance Australia"
    assert titles[0].description == "Catalogue description"
    assert titles[0].data == {
        "title_path": "shows/video/episode_4001",
        "playback_events": {},
    }
    assert [call[1] for call in service.session.calls] == [
        "https://www.paramountplus.com/shows/ambulance-australia/video/xhr/episodes/page/0/size/50/xs/0/season/0/",
        "https://www.paramountplus.com/shows/ambulance-australia/video/xhr/episodes/page/1/size/50/xs/0/season/0/",
    ]


def test_show_catalogue_rejects_repeated_pagination_entries() -> None:
    repeated = catalogue_episode("episode_5001", 5, 1)
    service = make_service(
        FakeResponse(text=catalogue_page([repeated], 2)),
        FakeResponse(text=catalogue_page([repeated], 2)),
        show_slug="ambulance-australia",
    )

    with pytest.raises(ValueError, match="repeated catalogue entries"):
        service.get_titles()


def test_tracks_use_the_current_manifest_and_scoped_widevine_url() -> None:
    service = make_service(
        FakeResponse(text=playback_page()),
        FakeResponse(text=playback_page()),
        FakeResponse(text="<MPD />"),
    )
    title = service.get_titles()[0]
    tracks = Tracks(
        [
            Video(
                "https://media.example.test/video.mp4",
                Language.get("pt-BR"),
                codec=Video.Codec.AVC,
                range_=Video.Range.SDR,
                bitrate=1_000_000,
                width=1920,
                height=1080,
                id_="video-1",
            ),
            Audio(
                "https://media.example.test/audio.mp4",
                Language.get("pt-BR"),
                codec=Audio.Codec.AAC,
                bitrate=128_000,
                channels=2,
                id_="audio-1",
            ),
        ]
    )
    manifest_xml = fromstring(
        b"""
        <MPD>
          <Period id="content">
            <AdaptationSet contentType="video">
              <Representation id="video" mimeType="video/mp4" />
            </AdaptationSet>
            <AdaptationSet contentType="audio" lang="pt-BR">
              <Role schemeIdUri="urn:mpeg:dash:role:2011" value="main" />
              <Representation id="audio" mimeType="audio/mp4" />
            </AdaptationSet>
          </Period>
        </MPD>
        """
    )
    captured: dict[str, object] = {}

    class FakeManifest:
        manifest = manifest_xml

        def to_tracks(self, language: Language) -> Tracks:
            captured["language"] = language
            return tracks

    with patch("PMTP.DASH.from_text", return_value=FakeManifest()):
        returned_tracks = service.get_tracks(title)

    assert returned_tracks is tracks
    assert str(captured["language"]) == "pt-BR"
    assert title.data["licence_authorization"] == (
        "https://cbsi.live.ott.irdeto.com/widevine/getlicense"
        "?CrmId=cbsi&AccountId=cbsi&SubContentType=Default&ContentId=movie_1234",
        LICENCE_TOKEN,
    )
    assert service.session.calls[-1] == (
        "GET",
        "https://media.example.test/content/manifest.mpd?session=temporary",
        {"allow_redirects": False, "timeout": 30},
    )


def original_language_manifest() -> str:
    return """
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT60S">
          <Period id="content" duration="PT60S">
            <AdaptationSet contentType="video" mimeType="video/mp4" segmentAlignment="true">
              <SegmentTemplate timescale="1000" duration="4000" initialization="v-init.mp4" media="v-$Number$.m4s" />
              <Representation id="video" codecs="avc1.64001f" bandwidth="1000000" width="1280" height="720" />
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="pt-BR">
              <Role schemeIdUri="urn:mpeg:dash:role:2011" value="main" />
              <SegmentTemplate timescale="1000" duration="4000" initialization="a-init.mp4" media="a-$Number$.m4s" />
              <Representation id="audio" codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="48000" />
            </AdaptationSet>
          </Period>
        </MPD>
        """


def get_tracks_with_manifest_language(language: Language | None) -> tuple[Movie, Tracks]:
    service = make_service(
        FakeResponse(text=playback_page()),
        FakeResponse(text=playback_page()),
        FakeResponse(text=original_language_manifest()),
    )
    title = service.get_titles()[0]
    title.language = language
    return title, service.get_tracks(title)


def test_default_orig_selection_follows_the_manifest_language() -> None:
    title, tracks = get_tracks_with_manifest_language(None)

    assert title.language == Language.get("pt-BR")
    resolved = resolve_sort_langs(["orig"], title.language)
    assert Tracks.by_language(tracks.videos, resolved)
    assert Tracks.by_language(tracks.audio, resolved)


def test_get_tracks_keeps_an_existing_title_language() -> None:
    title, _ = get_tracks_with_manifest_language(Language.get("en"))

    assert title.language == Language.get("en")


def test_missing_playback_metadata_is_not_reported_as_a_stream_limit() -> None:
    # The lock-slate text is static page furniture; a missing playback assignment
    # on its own says nothing about the account stream limit.
    service = make_service(FakeResponse(text="You've reached the maximum number of streams allowed"))
    title = SimpleNamespace(id="movie_1234", language=None, data={"title_path": service.title_path})

    with pytest.raises(ValueError) as exc_info:
        service.get_tracks(title)

    assert "player.apiMetadata" in str(exc_info.value)
    assert "stream limit" not in str(exc_info.value)


def test_playback_requires_widevine_metadata() -> None:
    page = playback_page()
    page = page[: page.index("player.drm")].rstrip()
    service = make_service(FakeResponse(text=page))
    title = SimpleNamespace(id="movie_1234", language=None, data={"title_path": service.title_path})

    with pytest.raises(ValueError, match="player.drm"):
        service.get_tracks(title)


def test_catalogue_track_refresh_uses_current_episode_page() -> None:
    service = make_service(
        FakeResponse(text=playback_page(episode=True, content_id="episode_5001")),
        FakeResponse(text="<MPD />"),
        show_slug="ambulance-australia",
    )
    title = SimpleNamespace(
        id="episode_5001",
        language=None,
        data={
            "title_path": "shows/video/episode_5001",
        },
    )
    tracks = Tracks(
        [
            Video(
                "https://media.example.test/video.mp4",
                Language.get("en"),
                codec=Video.Codec.AVC,
                range_=Video.Range.SDR,
                bitrate=1_000_000,
                width=1280,
                height=720,
                id_="video-1",
            ),
            Audio(
                "https://media.example.test/audio.mp4",
                Language.get("en"),
                codec=Audio.Codec.AAC,
                bitrate=128_000,
                channels=2,
                id_="audio-1",
            ),
        ]
    )

    class FakeManifest:
        def to_tracks(self, language: Language) -> Tracks:
            assert str(language) == "en"
            return tracks

    with (
        patch.object(PMTP, "_manifest_language", return_value=Language.get("en")),
        patch("PMTP.DASH.from_text", return_value=FakeManifest()),
    ):
        returned_tracks = service.get_tracks(title)

    assert returned_tracks is tracks
    assert title.data["playback_events"] == {
        "openCreditStartTime": 10_000,
        "openCreditEndTimeMs": 70_000,
        "endCreditChapterTimeMs": 3_000_000,
        "previewStartTimeMs": None,
    }
    assert title.data["licence_authorization"] == (
        "https://cbsi.live.ott.irdeto.com/widevine/getlicense"
        "?CrmId=cbsi&AccountId=cbsi&SubContentType=Default&ContentId=episode_5001",
        LICENCE_TOKEN,
    )
    assert service.session.calls[0] == (
        "GET",
        "https://www.paramountplus.com/shows/video/episode_5001/",
        {"allow_redirects": False, "timeout": 30},
    )


def test_foreign_manifest_and_licence_endpoints_are_rejected() -> None:
    foreign_manifest = playback_page().replace("https://media.example.test", "http://127.0.0.1")
    service = make_service(FakeResponse(text=foreign_manifest))
    title = SimpleNamespace(id="movie_1234", language=None, data={"title_path": service.title_path})

    with pytest.raises(ValueError, match="secure DASH manifest"):
        service.get_tracks(title)

    foreign_licence = playback_page().replace("cbsi.live.ott.irdeto.com", "licence.example.test")
    service = make_service(FakeResponse(text=foreign_licence))
    with pytest.raises(ValueError, match="Widevine licence"):
        service.get_tracks(title)


def test_chapters_and_licence_response_are_bounded() -> None:
    service = make_service(FakeResponse(content=b"licence", headers={"Content-Type": "application/octet-stream"}))
    title = SimpleNamespace(
        id="movie_1234",
        data={
            "playback_events": {
                "openCreditStartTime": 10_000,
                "openCreditEndTimeMs": 70_000,
                "previewStartTimeMs": 70_000,
                "unknown": 80_000,
            }
        },
    )
    title.data["licence_authorization"] = (
        "https://cbsi.live.ott.irdeto.com/widevine/getlicense?ContentId=movie_1234",
        "current-licence-session",
    )

    chapters = service.get_chapters(title)
    licence = service.get_widevine_license(challenge=b"challenge", title=title, track=object())

    assert isinstance(chapters, Chapters)
    assert [(chapter.name, chapter.timestamp) for chapter in chapters] == [
        (None, "00:00:00.000"),
        ("Opening Credits", "00:00:10.000"),
        ("End of Opening Credits", "00:01:10.000"),
    ]
    assert licence == b"licence"
    assert service.session.calls[-1][2] == {
        "allow_redirects": False,
        "data": b"challenge",
        "headers": {
            "Authorization": "Bearer current-licence-session",
            "Content-Type": "application/octet-stream",
        },
        "timeout": 30,
    }

    service = make_service(FakeResponse(status_code=403, headers={"Content-Type": "application/json"}))
    title.data["licence_authorization"] = (
        "https://cbsi.live.ott.irdeto.com/widevine/getlicense?ContentId=movie_1234",
        "current-licence-session",
    )
    with pytest.raises(ValueError, match=r"denied \(HTTP 403\)"):
        service.get_widevine_license(challenge=b"challenge", title=title, track=object())


def test_licence_authorization_travels_with_its_own_title() -> None:
    service = make_service(FakeResponse(content=b"licence", headers={"Content-Type": "application/octet-stream"}))
    current = SimpleNamespace(
        id="movie_1234",
        data={
            "licence_authorization": (
                "https://cbsi.live.ott.irdeto.com/widevine/getlicense?ContentId=movie_1234",
                "current-licence-session",
            )
        },
    )
    stale = SimpleNamespace(id="movie_1234", data={})

    with pytest.raises(ValueError, match="no current licence authorization"):
        service.get_widevine_license(challenge=b"challenge", title=stale, track=object())

    assert service.get_widevine_license(challenge=b"challenge", title=current, track=object()) == b"licence"
    assert service.session.calls[-1][2]["headers"]["Authorization"] == "Bearer current-licence-session"
