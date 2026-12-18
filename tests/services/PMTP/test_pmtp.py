"""Tests for the Paramount+ Android-app service path.

The old AU web-cookies implementation was capped well below 1080p. The
Android-app architecture (dynamic `at` token, Android login, irdeto
session tokens, WV/PR licences) reaches 1080p on WV L3 and 2160p on a
PlayReady SL3000 CDM.
"""

from __future__ import annotations

import base64
import logging
import re
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import click
import pytest
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
from downstream.downloader.core.titles import Series
import requests
import yaml
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from langcodes import Language

from downstream.services.PMTP import PMTP
from downstream.services.PMTP.catalogue import (
    SectionResult,
    extract_configs_from_menu,
    fetch_from_configs,
    fetch_seasons,
    fetch_section_items,
    is_clip,
    is_full_episode,
)
from downstream.services.PMTP.client import ParamountClient, generate_at_token, loggable_url
from downstream.downloader.core.service import Service
from downstream.downloader.core.tracks import Audio, Tracks, Video

AT_KEY = bytes.fromhex("302a6a0d70a7e9b967f91d39fef3e387816e3095925ae4537bce96063311f9c5")
US_SECRET = "3c99000d0faa8dd6"
INT_SECRET = "f202c302a39137fc"


def decrypt_at_token(token: str) -> str:
    package = base64.b64decode(token)
    iv_len = int.from_bytes(package[:2], "big")
    iv = package[2 : 2 + iv_len]
    ciphertext = package[2 + iv_len :]
    dec = Cipher(algorithms.AES(AT_KEY), modes.CBC(iv)).decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode()


class FakeLog:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def __getattr__(self, name: str):
        def log(msg: object, *args: object) -> None:
            self.messages.append(str(msg))

        return log


def make_service(**attrs: object) -> PMTP:
    service = object.__new__(PMTP)
    service.app_secret = US_SECRET
    service._session_cache = {}
    service.log = FakeLog()
    service.session = None
    service.client = None
    for key, value in attrs.items():
        setattr(service, key, value)
    service._api = ParamountClient(service.session, service.client, app_secret=service.app_secret, log=service.log)
    return service


class FakeResponse:
    def __init__(self, payload: object = None, *, content: bytes = b"", status_code: int = 200) -> None:
        self.payload = payload
        self.content = content
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = "" if payload is None else str(payload)

    def json(self) -> object:
        if self.payload is None:
            raise ValueError("no json")
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise ValueError(f"HTTP {self.status_code}")


LONG_PROVIDER_DETAIL = "Access denied " + "x" * 5000 + " tail-marker"


def raw_response(status_code: int, body: bytes) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body
    response.encoding = "utf-8"
    return response


class FakeClient:
    def __init__(self, *responses: FakeResponse | requests.Response | BaseException) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        reply = self.responses.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        reply = self.responses.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class TestTitleRe:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.paramountplus.com/shows/landman/",
            "https://www.intl.paramountplus.com/shows/landman/",
            "https://intl.paramountplus.com/shows/landman/",
            "https://paramountplus.com/shows/landman/",
            "https://www.paramountplus.com/au/shows/landman/",
            "https://www.paramountplus.com/movies/example-movie/",
            "https://www.intl.paramountplus.com/shows/video/abcDEF123-_/",
        ],
    )
    def test_supported_urls_match(self, url: str) -> None:
        assert re.search(PMTP.TITLE_RE, url), url

    def test_intl_show_url_groups(self) -> None:
        match = re.search(PMTP.TITLE_RE, "https://www.intl.paramountplus.com/shows/landman/")
        assert match.group("type") == "shows"
        assert match.group("p1") == "landman"

    def test_movie_url_groups(self) -> None:
        match = re.search(PMTP.TITLE_RE, "https://www.paramountplus.com/movies/example-movie/")
        assert match.group("type") == "movies"
        assert match.group("p1") == "example-movie"

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.example.com/shows/landman/",
            "https://notparamountplus.com/shows/landman/",
            "https://www.paramountplus.com.evil.com/shows/landman/",
        ],
    )
    def test_foreign_hosts_do_not_match(self, url: str) -> None:
        assert not re.search(PMTP.TITLE_RE, url), url


class TestAtToken:
    def test_token_decrypts_to_timestamp_and_secret(self) -> None:
        token = generate_at_token(US_SECRET)
        plaintext = decrypt_at_token(token)
        timestamp_ms, secret = plaintext.split("|", 1)
        assert secret == US_SECRET
        assert abs(int(timestamp_ms) - time.time() * 1000) < 60_000

    def test_tokens_are_unique_per_call(self) -> None:
        assert generate_at_token(US_SECRET) != generate_at_token(US_SECRET)

    def test_bad_secret_length_fails(self) -> None:
        with pytest.raises(EnvironmentError):
            generate_at_token("tooshort")

    def test_intl_secret_round_trips(self) -> None:
        plaintext = decrypt_at_token(generate_at_token(INT_SECRET))
        assert plaintext.endswith(f"|{INT_SECRET}")


class TestContentClassification:
    @pytest.mark.parametrize(
        "item",
        [
            {"fullEpisode": True},
            {"fullEpisode": "true"},
            {"fullEpisode": 1},
            {"mediaType": "Full Episode"},
            {"type": "episode"},
            {"seasonNum": 1, "episodeNum": 2},
        ],
    )
    def test_full_episode_detection(self, item: dict) -> None:
        assert is_full_episode(item) is True
        assert is_clip(item) is False

    @pytest.mark.parametrize(
        "item",
        [
            {"fullEpisode": False},
            {"fullEpisode": "false"},
            {"isClip": True},
            {"mediaType": "clip"},
            {"mediaType": "Highlight"},
            {"fullEpisode": False, "seasonNum": 1, "episodeNum": 7},
            {"mediaType": "clip", "type": "episode"},
        ],
    )
    def test_clip_detection(self, item: dict) -> None:
        assert is_clip(item) is True
        assert is_full_episode(item) is False


class TestAssetTypeNormalization:
    def test_strips_resolution_and_locale_markers(self) -> None:
        service = make_service()
        url = "https://vod.pplus.paramount.tech/intl_vms/x/l(en-US)/o(123)/r(3840x2160)/cenc_fmp4_dash/stream.mpd"
        normalized = service._replace_asset_type(url)
        assert "/l(" not in normalized
        assert "/o(" not in normalized
        assert "r(3840x2160)" not in normalized

    def test_precon_probe_goes_through_the_pinned_client(self) -> None:
        client = Mock()
        client.get.return_value = SimpleNamespace(status_code=200)
        service = make_service(client=client)
        url = "https://vod.pplus.paramount.tech/intl_vms/x/cenc_precon_fmp4_dash/stream.mpd"
        with patch("downstream.services.PMTP.requests.get") as direct_get:
            direct_get.return_value = SimpleNamespace(status_code=404)
            normalized = service._replace_asset_type(url)
        direct_get.assert_not_called()
        assert normalized == url.replace("cenc_precon_", "cenc_")
        assert client.get.call_args.args[0] == normalized

    def test_precon_probe_does_not_use_the_retrying_session(self) -> None:
        # The core session retries, and urllib3 logs each retried URL with its signed query.
        session = Mock()
        client = Mock()
        client.get.return_value = SimpleNamespace(status_code=200)
        service = make_service(session=session, client=client)
        url = "https://vod.pplus.paramount.tech/intl_vms/x/cenc_precon_fmp4_dash/stream.mpd?sig=fake-signature"
        normalized = service._replace_asset_type(url)
        session.get.assert_not_called()
        assert client.get.call_args.args[0] == normalized

    def test_precon_candidate_is_used_when_it_responds_200(self) -> None:
        url = "https://vod.pplus.paramount.tech/intl_vms/x/cenc_precon_fmp4_dash/stream.mpd"
        client = Mock()
        client.get.return_value = SimpleNamespace(status_code=200)
        service = make_service(client=client)
        normalized = service._replace_asset_type(url)
        assert normalized == "https://vod.pplus.paramount.tech/intl_vms/x/cenc_fmp4_dash/stream.mpd"

    def test_precon_falls_back_when_candidate_unavailable(self) -> None:
        url = "https://vod.pplus.paramount.tech/intl_vms/x/cenc_precon_fmp4_dash/stream.mpd"
        client = Mock()
        client.get.return_value = SimpleNamespace(status_code=404)
        service = make_service(client=client)
        normalized = service._replace_asset_type(url)
        assert normalized == url

    class FormattingLog:
        """FakeLog drops %-positional args; the probe logs pass the URL that way."""

        def __init__(self) -> None:
            self.messages: list[str] = []

        def debug(self, fmt: object, *args: object) -> None:
            self.messages.append(str(fmt) % args if args else str(fmt))

        def info(self, msg: object, *args: object) -> None:
            self.messages.append(str(msg) % args if args else str(msg))

    def test_precon_probe_debug_log_strips_signed_query_and_user_info(self) -> None:
        # Sol round 1 on #209: the cenc_ probe logged the full candidate URL at
        # DEBUG, leaking the signed query and user-info the INFO scrub removed.
        url = "https://user:pass@vod.pplus.paramount.tech/intl_vms/x/cenc_precon_fmp4_dash/stream.mpd?sig=SECRET&token=SECRET2"
        client = Mock()
        client.get.return_value = SimpleNamespace(status_code=200)
        service = make_service(log=self.FormattingLog(), client=client)
        service._replace_asset_type(url)
        combined = "\n".join(service.log.messages)
        assert service.log.messages, "the probe must log its outcome"
        assert "SECRET" not in combined
        assert "user:pass" not in combined
        assert "vod.pplus.paramount.tech" in combined and "stream.mpd" in combined
        # The probe itself still fetches the full signed candidate.
        assert client.get.call_args.args[0] == url.replace("cenc_precon_", "cenc_")

    def test_precon_probe_failure_log_strips_url_and_exception_text(self) -> None:
        # requests exception messages embed the failed URL, so the failure log
        # must not interpolate the exception at all.
        url = "https://vod.pplus.paramount.tech/intl_vms/x/cenc_precon_fmp4_dash/stream.mpd?sig=SECRET"
        client = Mock()
        client.get.side_effect = requests.ConnectionError(
            "HTTPSConnectionPool(host='vod.pplus.paramount.tech'): Max retries exceeded "
            "with url: /intl_vms/x/cenc_precon_fmp4_dash/stream.mpd?sig=SECRET"
        )
        service = make_service(log=self.FormattingLog(), client=client)
        service._replace_asset_type(url)
        combined = "\n".join(service.log.messages)
        assert service.log.messages, "the failed probe must log its outcome"
        assert "SECRET" not in combined
        assert "vod.pplus.paramount.tech" in combined and "stream.mpd" in combined

    def test_malformed_url_logs_placeholder_without_raising(self) -> None:
        # Kody review on #209: `urlsplit` raises on a malformed authority, so
        # the scrub itself aborted track selection during logging — and the
        # unparseable string may still carry credentials, so it must not be
        # echoed back either.
        broken = "https://[broken/manifest.ism?sig=SECRET"
        redacted = loggable_url(broken)
        assert redacted == "<invalid URL>"
        assert "SECRET" not in redacted and "broken" not in redacted

    def test_bakery_host_is_replaced(self) -> None:
        service = make_service()
        url = "https://bakery.pplus.paramount.tech/intl_vms/x/cenc_fmp4_dash/stream.mpd"
        assert service._replace_asset_type(url).startswith("https://vod.pplus.paramount.tech/")

    def test_plain_url_is_untouched(self) -> None:
        service = make_service()
        url = "https://vod.pplus.paramount.tech/intl_vms/x/cenc_fmp4_dash/stream.mpd"
        assert service._replace_asset_type(url) == url


class TestMenuConfigExtraction:
    def menu_data(self) -> dict:
        return {
            "showMenu": [
                {
                    "links": [
                        {"title": "Full Episodes", "videoConfigUniqueName": "INTL_SHOW_LANDING"},
                        {"title": "Clips", "videoConfigUniqueName": "INTL_SHOW_CLIPS"},
                    ]
                }
            ]
        }

    def test_episode_mode_picks_episode_configs(self) -> None:
        configs = extract_configs_from_menu(self.menu_data(), clips_mode=False)
        assert configs == ["INTL_SHOW_LANDING"]

    def test_clip_mode_picks_clip_configs(self) -> None:
        configs = extract_configs_from_menu(self.menu_data(), clips_mode=True)
        assert configs == ["INTL_SHOW_CLIPS"]


class TestIrdetoSession:
    def make_irdeto_service(self, payload: dict) -> tuple[PMTP, FakeClient]:
        client = FakeClient(FakeResponse(payload))
        service = make_service(
            log=FakeLog(),
            config={"device": {"platform": "PPINTL_AndroidApp", "app_version": "17.2.0"}},
            region_config={
                "base_url": "https://www.intl.paramountplus.com",
                "endpoints": {"irdeto_session": "https://example.test/irdeto"},
            },
            session=client,
        )
        service.endpoints = service.region_config["endpoints"]
        return service, client

    def test_session_token_is_returned_and_cached(self) -> None:
        service, client = self.make_irdeto_service({"success": True, "ls_session": "jwt-token"})
        assert service._get_irdeto_session("cid-1") == "jwt-token"
        assert service._get_irdeto_session("cid-1") == "jwt-token"
        assert len(client.calls) == 1  # second call served from cache

    def test_unsuccessful_response_fails(self) -> None:
        service, _ = self.make_irdeto_service({"success": False, "message": "denied"})
        with pytest.raises(EnvironmentError):
            service._get_irdeto_session("cid-1")

    def test_unsuccessful_response_message_is_bounded(self) -> None:
        service, _ = self.make_irdeto_service({"success": False, "message": LONG_PROVIDER_DETAIL})
        with pytest.raises(EnvironmentError, match="irdeto session error: Access denied") as caught:
            service._get_irdeto_session("cid-1")
        assert "tail-marker" not in str(caught.value)
        assert len(str(caught.value)) < 200

    def test_unsuccessful_response_message_redacts_an_echoed_at_token(self) -> None:
        message = "Rejected https://example.test/wv?ContentId=cid-1&at=synthetic-token"
        service, _ = self.make_irdeto_service({"success": False, "message": message})
        with pytest.raises(EnvironmentError) as caught:
            service._get_irdeto_session("cid-1")
        assert "synthetic-token" not in str(caught.value)

    def test_non_json_reply_fails_clearly(self) -> None:
        service, client = self.make_irdeto_service({})
        client.responses = [raw_response(200, b"<html>maintenance</html>")]
        with pytest.raises(EnvironmentError, match="irdeto session returned an unexpected response"):
            service._get_irdeto_session("cid-1")


class TestLicenses:
    def make_license_service(self, response: FakeResponse | requests.Response) -> tuple[PMTP, FakeClient]:
        client = FakeClient(response)
        service = make_service(
            log=FakeLog(),
            endpoints={
                "wv_license": "https://example.test/wv",
                "pr_license": "https://example.test/pr",
            },
            client=client,
        )
        service._get_irdeto_session = lambda content_id: "jwt-token"
        return service, client

    def make_title(self) -> SimpleNamespace:
        return SimpleNamespace(data={"contentId": "cid-1"})

    def test_widevine_license_posts_challenge_with_bearer(self) -> None:
        service, client = self.make_license_service(FakeResponse(content=b"raw-license"))
        result = service.get_widevine_license(challenge=b"challenge", title=self.make_title(), track=None)
        assert result == b"raw-license"
        method, url, kwargs = client.calls[0]
        assert method == "POST" and url == "https://example.test/wv"
        assert kwargs["data"] == b"challenge"
        assert kwargs["headers"]["Authorization"] == "Bearer jwt-token"
        assert kwargs["headers"]["Content-Type"] == "application/octet-stream"
        assert kwargs["params"]["ContentId"] == "cid-1"

    def test_widevine_license_unwraps_json(self) -> None:
        service, _ = self.make_license_service(FakeResponse({"license": "wrapped-license"}))
        result = service.get_widevine_license(challenge=b"c", title=self.make_title(), track=None)
        assert result == "wrapped-license"

    def test_widevine_license_failure_carries_only_the_status(self) -> None:
        # The licence request sends the Irdeto session as a bearer token, which a refusal body could echo.
        body = b"Rejected Bearer jwt-token for https://example.test/wv?ContentId=cid-1&at=synthetic-token"
        service, _ = self.make_license_service(raw_response(403, body))
        with pytest.raises(EnvironmentError) as caught:
            service.get_widevine_license(challenge=b"c", title=self.make_title(), track=None)
        assert str(caught.value) == " - License request failed with HTTP 403"

    def test_playready_license_posts_xml_challenge(self) -> None:
        service, client = self.make_license_service(FakeResponse(content=b"pr-license"))
        result = service.get_playready_license(challenge=b"<xml/>", title=self.make_title(), track=None)
        assert result == b"pr-license"
        method, url, kwargs = client.calls[0]
        assert url == "https://example.test/pr"
        assert kwargs["data"] == b"<xml/>"
        assert kwargs["headers"]["Content-Type"].startswith("text/xml")
        assert kwargs["headers"]["Authorization"] == "Bearer jwt-token"


class TestEpisodeConstruction:
    """#159: incomplete metadata must not kill a whole listing."""

    def make_video_service(self, payload: dict) -> PMTP:
        return make_service(
            endpoints={"single_video": "https://example.test/video/{content_id}"},
            session=FakeClient(FakeResponse(payload)),
        )

    def full_episode(self, **overrides: object) -> dict:
        item = {
            "contentId": "cid-1",
            "seriesTitle": "Show",
            "seasonNum": 1,
            "episodeNum": 2,
            "fullEpisode": True,
            "label": "Episode 2",
        }
        item.update(overrides)
        return item

    def test_episode_access_ignores_an_unverified_catalogue_field(self) -> None:
        from service_helpers import episode_access

        item = self.full_episode(availability={"access": "granted", "paid": False})
        service = self.make_video_service({"success": True, "itemList": [item]})
        [title] = service._single_video("abc")
        assert episode_access(service, title) == "needs_confirmation"

    def test_full_episode_without_air_date_builds_with_none_year(self) -> None:
        service = self.make_video_service({"success": True, "itemList": [self.full_episode()]})
        titles = service._single_video("abc")
        assert len(titles) == 1
        assert titles[0].year is None
        assert titles[0].number == 2

    def test_episode_year_ignores_the_air_date(self) -> None:
        # The air year differs across one season, so it would split the season into two year folders.
        service = self.make_video_service(
            {"success": True, "itemList": [self.full_episode(**{"_airDateISO": "2023-04-05"})]}
        )
        titles = service._single_video("abc")
        assert titles[0].year is None

    def test_clip_without_position_num_is_skipped(self) -> None:
        clip = {"contentId": "cid-2", "seriesTitle": "Show", "fullEpisode": False}
        service = self.make_video_service({"success": True, "itemList": [clip, self.full_episode()]})
        titles = service._single_video("abc")
        assert [t.id for t in titles] == ["cid-1"]

    def test_flagless_episode_keeps_its_episode_num(self) -> None:
        # Kody review on PR #202: items with seasonNum+episodeNum but no
        # fullEpisode flag pass _is_full_episode into the series listing, so
        # _build_episode must not discard them for lack of a positionNum.
        flagless = self.full_episode(contentId="cid-4", episodeNum=5)
        del flagless["fullEpisode"]
        service = self.make_video_service({"success": True, "itemList": [flagless]})
        titles = service._single_video("abc")
        assert len(titles) == 1
        assert titles[0].number == 5

    def test_zero_episode_num_is_kept(self) -> None:
        # Sol review on PR #202: episodeNum 0 is a valid number for the core
        # Episode constructor and the pre-change code kept it; an `or`
        # fallback would drop the item when positionNum is absent.
        zero = self.full_episode(contentId="cid-7", episodeNum=0)
        service = self.make_video_service({"success": True, "itemList": [zero]})
        titles = service._single_video("abc")
        assert len(titles) == 1
        assert titles[0].number == 0

    def test_zero_episode_num_wins_over_position_num(self) -> None:
        zero = self.full_episode(contentId="cid-8", episodeNum=0, positionNum=3)
        service = self.make_video_service({"success": True, "itemList": [zero]})
        titles = service._single_video("abc")
        assert titles[0].number == 0

    def test_flagless_item_falls_back_to_position_num(self) -> None:
        flagless = {"contentId": "cid-5", "seriesTitle": "Show", "positionNum": 7}
        service = self.make_video_service({"success": True, "itemList": [flagless]})
        titles = service._single_video("abc")
        assert len(titles) == 1
        assert titles[0].number == 7

    def test_clip_flagged_item_keeps_position_num(self) -> None:
        # fullEpisode=False marks a clip; even with season/episode numbers
        # present, the clip rail position remains the number.
        clip = self.full_episode(contentId="cid-6", positionNum=3, **{"fullEpisode": False})
        service = self.make_video_service({"success": True, "itemList": [clip]})
        titles = service._single_video("abc")
        assert len(titles) == 1
        assert titles[0].number == 3

    def test_full_episode_without_episode_num_is_skipped(self) -> None:
        broken = self.full_episode(contentId="cid-3")
        del broken["episodeNum"]
        service = self.make_video_service({"success": True, "itemList": [broken, self.full_episode()]})
        titles = service._single_video("abc")
        assert [t.id for t in titles] == ["cid-1"]

    def test_item_with_blank_episode_num_is_skipped(self) -> None:
        broken = self.full_episode(contentId="cid-9", episodeNum="")
        service = self.make_video_service({"success": True, "itemList": [broken, self.full_episode()]})
        titles = service._single_video("abc")
        assert [t.id for t in titles] == ["cid-1"]

    def test_item_without_series_title_is_skipped(self) -> None:
        broken = self.full_episode(contentId="cid-9")
        del broken["seriesTitle"]
        service = self.make_video_service({"success": True, "itemList": [broken, self.full_episode()]})
        titles = service._single_video("abc")
        assert [t.id for t in titles] == ["cid-1"]

    def test_a_skipped_item_is_named_in_a_warning(self) -> None:
        broken = self.full_episode(contentId="cid-9", seasonNum="2024A")
        service = self.make_video_service({"success": True, "itemList": [broken, self.full_episode()]})
        titles = service._single_video("abc")
        assert [t.id for t in titles] == ["cid-1"]
        assert any("cid-9" in message for message in service.log.messages)

    def test_item_without_content_id_is_skipped(self) -> None:
        broken = self.full_episode()
        del broken["contentId"]
        service = self.make_video_service({"success": True, "itemList": [broken, self.full_episode()]})
        titles = service._single_video("abc")
        assert [t.id for t in titles] == ["cid-1"]

    def test_movie_without_air_date_builds_with_none_year(self) -> None:
        service = make_service(
            endpoints={"movie": "https://example.test/movie/{title_id}"},
            session=FakeClient(
                FakeResponse({"success": True, "movie": {"title": "Film", "movieContent": {"contentId": "mid-1"}}})
            ),
        )
        titles = service._get_movie("film")
        assert len(titles) == 1
        assert titles[0].year is None


class TestChapters:
    """Chapters come from the catalogue item's millisecond playbackEvents; duration is in seconds."""

    def chapters(self, **fields: object) -> list[tuple[str, str | None]]:
        service = make_service()
        item = {"contentId": "cid-1", "seriesTitle": "Show", "seasonNum": 1, "episodeNum": 1, **fields}
        episode = service._build_episode(item)
        return [(chapter.timestamp, chapter.name) for chapter in service.get_chapters(episode)]

    def test_credits_and_intro_come_from_the_playback_events(self) -> None:
        events = {
            "endCreditChapterTimeMs": 2554510,
            "openCreditStartTime": 344470,
            "openCreditEndTimeMs": 354650,
            "previewStartTimeMs": 2600000,
            "previewEndTimeMs": 2610000,
        }
        assert self.chapters(duration=2700, playbackEvents=events) == [
            ("00:00:00.000", None),
            ("00:05:44.470", "Intro"),
            ("00:05:54.650", None),
            ("00:42:34.510", "Credits"),
        ]

    @pytest.mark.parametrize("value", [None, "2554510", True, {}, -1])
    def test_unusable_credits_marker_adds_no_chapter(self, value: object) -> None:
        assert self.chapters(playbackEvents={"endCreditChapterTimeMs": value}) == []

    def test_intro_needs_both_ends(self) -> None:
        events = {"endCreditChapterTimeMs": 2554510, "openCreditStartTime": 344470, "openCreditEndTimeMs": None}
        assert self.chapters(playbackEvents=events) == [("00:00:00.000", None), ("00:42:34.510", "Credits")]

    def test_a_marker_past_the_title_end_adds_no_chapter(self) -> None:
        events = {"endCreditChapterTimeMs": 2554510, "openCreditStartTime": 344470, "openCreditEndTimeMs": 354650}
        assert self.chapters(duration=2000, playbackEvents=events) == [
            ("00:00:00.000", None),
            ("00:05:44.470", "Intro"),
            ("00:05:54.650", None),
        ]

    @pytest.mark.parametrize("fields", [{}, {"playbackEvents": None}, {"playbackEvents": []}])
    def test_title_without_playback_events_has_no_chapters(self, fields: dict[str, object]) -> None:
        assert self.chapters(**fields) == []


def test_cli_requires_a_title() -> None:
    with pytest.raises(click.MissingParameter, match="title"):
        PMTP.cli.make_context("PMTP", [])


class TestGetTitlesDispatch:
    def make_titles_service(self) -> PMTP:
        service = make_service()
        service.log = FakeLog()
        return service

    def test_movie_url_dispatches_to_movie(self) -> None:
        service = self.make_titles_service()
        service.title = "https://www.paramountplus.com/movies/example-movie/"
        called = {}

        def fake_get_movie(p1: str) -> str:
            called["movie"] = p1
            return "movie-result"

        service._get_movie = fake_get_movie
        assert service.get_titles() == "movie-result"
        assert called["movie"] == "example-movie"

    def test_show_url_dispatches_to_series(self) -> None:
        service = self.make_titles_service()
        service.title = "https://www.intl.paramountplus.com/shows/landman/"
        service._get_series = lambda p1: "series-result"
        assert service.get_titles() == "series-result"

    def test_show_video_url_dispatches_to_single_video(self) -> None:
        service = self.make_titles_service()
        service.title = "https://www.paramountplus.com/shows/video/abc123/"
        called = {}

        def fake_single_video(p1: str) -> str:
            called["video"] = p1
            return "video-result"

        service._single_video = fake_single_video
        assert service.get_titles() == "video-result"
        assert called["video"] == "abc123"

    def test_a_pasted_link_with_surrounding_whitespace_still_opens(self) -> None:
        service = self.make_titles_service()
        service.title = " https://www.paramountplus.com/shows/landman/\n"
        service._get_series = lambda p1: ("series", p1)
        assert service.get_titles() == ("series", "landman")

    @pytest.mark.parametrize(
        "title",
        [
            "https://www.intl.paramountplus.com/collections/landman/",
            "https://www.intl.paramountplus.com/collections/landman/?next=https://www.paramountplus.com/shows/other/",
            "c3",
        ],
    )
    def test_unsupported_title_names_the_accepted_shapes(self, title: str) -> None:
        service = self.make_titles_service()
        service.title = title
        with pytest.raises(ValueError, match="/shows/video/"):
            service.get_titles()


class TestTitleErrorReplies:
    def make_title_service(self, response: FakeResponse | requests.Response) -> PMTP:
        service = make_service(
            endpoints={
                "single_video": "https://example.test/video/{content_id}",
                "movie": "https://example.test/movie/{title_id}",
                "shows": "https://example.test/shows/{title}",
            }
        )
        service._locale = lambda: "en-us"
        service._authenticated_get = lambda *args, **kwargs: response
        return service

    @pytest.mark.parametrize(
        ("method", "field"),
        [("_single_video", "errors"), ("_get_movie", "errors"), ("_get_series", "message")],
    )
    def test_provider_error_detail_is_bounded(self, method: str, field: str) -> None:
        service = self.make_title_service(FakeResponse({"success": False, field: LONG_PROVIDER_DETAIL}))
        with pytest.raises(EnvironmentError, match="Error getting show: Access denied") as caught:
            getattr(service, method)("cid-1")
        assert "tail-marker" not in str(caught.value)
        assert len(str(caught.value)) < 200

    @pytest.mark.parametrize(
        ("method", "operation"),
        [("_single_video", "video request"), ("_get_movie", "movie request"), ("_get_series", "show request")],
    )
    def test_non_json_reply_fails_clearly(self, method: str, operation: str) -> None:
        service = self.make_title_service(raw_response(200, b"<html>maintenance</html>"))
        with pytest.raises(
            EnvironmentError, match=f"Paramount\\+ {operation} returned an unexpected response"
        ) as caught:
            getattr(service, method)("cid-1")
        assert "example.test" not in str(caught.value)


class TestIntlOnly:
    """Paramount+ is Australian only: the INTL platform, with no region option or lookup."""

    @staticmethod
    def service_config() -> dict:
        return yaml.safe_load(
            (Path(__file__).resolve().parents[3] / "downstream" / "services" / "PMTP" / "config.yaml").read_text()
        )

    @staticmethod
    def make_ctx(config_map: dict) -> click.Context:
        parent = click.Context(click.Command("dl"))
        parent.params = {"no_proxy": True}
        ctx = click.Context(click.Command("PMTP"), parent=parent, obj=SimpleNamespace(config=config_map, cdm=None))
        return ctx

    @staticmethod
    def make_probe(payload: dict | None = None) -> tuple[list, object]:
        """A requests.Session.request stand-in that records every call.

        Override paths must make no HTTP calls at all."""
        calls: list[tuple[str, str]] = []

        def probe(self: requests.Session, method: str, url: str, **kwargs: object) -> SimpleNamespace:
            calls.append((method, url))
            return SimpleNamespace(json=lambda: payload or {})

        return calls, probe

    def test_init_uses_the_intl_config_without_any_lookup(self) -> None:
        config_map = self.service_config()
        calls, probe = self.make_probe()
        with patch.object(requests.Session, "request", probe):
            service = PMTP(self.make_ctx(config_map), title="landman")
        assert service.region_config == config_map["regions"]["INTL"]
        assert service.app_secret == config_map["app_secret_int"]
        assert service.client.headers["User-Agent"] == config_map["user_agent_int"]
        assert set(config_map["regions"]) == {"INTL"}
        assert calls == []

    def test_region_option_is_gone(self) -> None:
        assert "region" not in [param.name for param in PMTP.cli.params]

    def test_client_ignores_the_environment_proxy_when_the_run_has_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:3128")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        config_map = self.service_config()

        def run_with_proxy(self: PMTP, ctx: click.Context) -> None:
            self.config = config_map
            self.log = FakeLog()
            self.session = requests.Session()
            self.session.proxies["all"] = "http://run-proxy.invalid:8080"

        with patch.object(Service, "__init__", run_with_proxy):
            service = PMTP(self.make_ctx(config_map), title="landman")
        settings = service.client.merge_environment_settings("https://www.paramountplus.com/x", {}, None, None, None)
        assert settings["proxies"]["https"] == "http://run-proxy.invalid:8080"


class TestGetTracksUrlGuard:
    """#166: missing or unsupported streamingUrl must fail clearly, not crash."""

    def make_tracks_service(self) -> PMTP:
        service = make_service()
        service.session = None
        return service

    def make_title(self, data: dict) -> SimpleNamespace:
        return SimpleNamespace(name="Episode", data=data, language="en")

    def test_missing_streaming_url_fails_with_clear_message(self) -> None:
        service = self.make_tracks_service()
        with pytest.raises(EnvironmentError, match="streamingUrl"):
            service.get_tracks(self.make_title({}))

    def test_blank_streaming_url_fails_with_clear_message(self) -> None:
        service = self.make_tracks_service()
        with pytest.raises(EnvironmentError, match="streamingUrl"):
            service.get_tracks(self.make_title({"streamingUrl": "  "}))

    def test_non_string_streaming_url_fails_with_clear_message(self) -> None:
        service = self.make_tracks_service()
        with pytest.raises(EnvironmentError, match="streamingUrl"):
            service.get_tracks(self.make_title({"streamingUrl": None}))

    def test_unsupported_manifest_type_fails_with_clear_message(self) -> None:
        service = self.make_tracks_service()
        with pytest.raises(EnvironmentError, match="DASH or HLS"):
            service.get_tracks(self.make_title({"streamingUrl": "https://vod.example.com/x/manifest.ism"}))

    def test_unsupported_manifest_error_omits_signed_url(self) -> None:
        # Kody review on PR #204: a signed manifest URL carries credentials in
        # its query string; the raised error must not copy them. (The URL
        # remains available in the INFO log for debugging.)
        service = self.make_tracks_service()
        signed_url = "https://vod.example.com/x/manifest.ism?sig=secret-token&expires=999"
        with pytest.raises(EnvironmentError) as exc_info:
            service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        message = str(exc_info.value)
        assert "DASH or HLS" in message
        assert "secret-token" not in message
        assert "manifest.ism" not in message

    def fake_tracks(self) -> SimpleNamespace:
        # One video passes the no-tracks guard; no audio leaves the title language alone.
        return SimpleNamespace(videos=[SimpleNamespace()], audio=[])

    def test_dash_url_still_builds_tracks(self) -> None:
        service = self.make_tracks_service()
        tracks = self.fake_tracks()
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.return_value.to_tracks.return_value = tracks
            result = service.get_tracks(self.make_title({"streamingUrl": "https://vod.example.com/x/stream.mpd"}))
        assert result is tracks
        assert mock_dash.from_url.call_args.kwargs["url"].endswith("stream.mpd")

    def test_hls_url_still_builds_tracks(self) -> None:
        service = self.make_tracks_service()
        tracks = self.fake_tracks()
        with patch("downstream.services.PMTP.HLS") as mock_hls:
            mock_hls.from_url.return_value.to_tracks.return_value = tracks
            result = service.get_tracks(self.make_title({"streamingUrl": "https://vod.example.com/x/master.m3u8"}))
        assert result is tracks

    def test_manifest_log_strips_signed_query(self) -> None:
        # Paramount+ manifest URLs carry signed credentials in their query
        # string; the INFO log must keep the debuggable host/path without
        # leaking the signature (#209).
        service = self.make_tracks_service()
        tracks = self.fake_tracks()
        signed_url = "https://vod.example.com/x/stream.mpd?sig=secret-token&expires=999"
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.return_value.to_tracks.return_value = tracks
            service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        logged = "\n".join(service.log.messages)
        assert "secret-token" not in logged
        assert "https://vod.example.com/x/stream.mpd" in logged
        # The manifest fetch itself still receives the full signed URL.
        assert mock_dash.from_url.call_args.kwargs["url"] == signed_url

    def test_malformed_manifest_url_fails_before_the_fetch_without_leaking(self) -> None:
        # Kody review on #209: a malformed signed URL reaching DASH.from_url
        # makes requests raise InvalidURL with the full URL (credentials
        # included) in the message. Reject it with a sanitized error before
        # the fetch is attempted.
        service = self.make_tracks_service()
        signed_url = "https://[broken/x/stream.mpd?sig=secret-token"
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.side_effect = requests.exceptions.InvalidURL(f"Invalid URL: {signed_url}")
            with pytest.raises(EnvironmentError, match="malformed") as exc_info:
                service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        assert "secret-token" not in str(exc_info.value)
        mock_dash.from_url.assert_not_called()

    def test_malformed_port_fails_before_the_fetch_without_leaking(self) -> None:
        # Kody review on #209: urlsplit accepts a non-numeric port (port
        # validation is lazy), so the guard must force it; otherwise
        # requests rejects the URL mid-fetch with the signed URL in the
        # exception message.
        service = self.make_tracks_service()
        signed_url = "https://vod.example.com:bad/x/stream.mpd?sig=secret-token"
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.side_effect = requests.exceptions.InvalidURL(f"Invalid URL: {signed_url}")
            with pytest.raises(EnvironmentError, match="malformed") as exc_info:
                service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        assert "secret-token" not in str(exc_info.value)
        mock_dash.from_url.assert_not_called()

    def test_fetch_rejection_is_sanitized_when_the_guard_misses(self) -> None:
        # Kody review on #209: urlsplit cannot anticipate every shape
        # requests rejects, so an InvalidURL from the fetch itself must be
        # re-raised sanitized rather than propagate the signed URL.
        service = self.make_tracks_service()
        signed_url = "https://vod.example.com/x/stream.mpd?sig=secret-token"
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.side_effect = requests.exceptions.InvalidURL(f"Invalid URL: {signed_url}")
            with pytest.raises(EnvironmentError, match="malformed") as exc_info:
                service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        assert "secret-token" not in str(exc_info.value)

    def test_manifest_transport_error_is_sanitized(self) -> None:
        service = self.make_tracks_service()
        signed_url = "https://vod.example.com/x/stream.mpd?hdnts=secret-token"
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.side_effect = requests.exceptions.RetryError(
                f"Max retries exceeded with url: /x/stream.mpd?hdnts=secret-token ({signed_url})"
            )
            with pytest.raises(EnvironmentError, match="Manifest request failed") as exc_info:
                service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        assert exc_info.value.__context__ is None
        formatted = "".join(traceback.format_exception(exc_info.value))
        assert "secret-token" not in formatted

    def test_malformed_url_traceback_does_not_chain_the_parse_error(self) -> None:
        # Kody review on #209: urlsplit's NFKC error message embeds the
        # netloc — user-info included. Failing inside the handler chains
        # that ValueError into __context__, so a formatted traceback leaks
        # the credentials even though the raised message is sanitized.
        service = self.make_tracks_service()
        nfkc_url = "https://user:secret@example.com／x/stream.mpd?sig=token"
        with pytest.raises(EnvironmentError, match="malformed") as exc_info:
            service.get_tracks(self.make_title({"streamingUrl": nfkc_url}))
        assert exc_info.value.__context__ is None
        formatted = "".join(traceback.format_exception(exc_info.value))
        assert "user:secret" not in formatted

    def test_fetch_rejection_traceback_does_not_chain_invalid_url(self) -> None:
        # Kody review on #209: the same chaining leak applies to the fetch
        # handler — requests' InvalidURL message embeds the full signed URL.
        service = self.make_tracks_service()
        signed_url = "https://vod.example.com/x/stream.mpd?sig=secret-token"
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.side_effect = requests.exceptions.InvalidURL(f"Invalid URL: {signed_url}")
            with pytest.raises(EnvironmentError, match="malformed") as exc_info:
                service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        assert exc_info.value.__context__ is None
        formatted = "".join(traceback.format_exception(exc_info.value))
        assert "secret-token" not in formatted

    @pytest.mark.parametrize("stage", ["from_url", "to_tracks"])
    @pytest.mark.parametrize("parser_error", [ValueError, SyntaxError])
    @pytest.mark.parametrize(
        ("manifest", "signed_url"),
        [
            ("DASH", "https://vod.example.com/x/stream.mpd?hdnts=secret-token"),
            ("HLS", "https://vod.example.com/x/master.m3u8?hdnts=secret-token"),
        ],
        ids=["dash", "hls"],
    )
    def test_manifest_parser_error_is_sanitized(
        self, manifest: str, signed_url: str, parser_error: type[Exception], stage: str
    ) -> None:
        service = self.make_tracks_service()
        with patch(f"downstream.services.PMTP.{manifest}") as mock_manifest:
            failing = mock_manifest.from_url if stage == "from_url" else mock_manifest.from_url.return_value.to_tracks
            failing.side_effect = parser_error(f"cannot parse {signed_url}")
            with pytest.raises(EnvironmentError, match="Manifest is invalid") as exc_info:
                service.get_tracks(self.make_title({"streamingUrl": signed_url}))
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        formatted = "".join(traceback.format_exception(exc_info.value))
        assert "secret-token" not in formatted
        assert "vod.example.com" not in formatted


class TestSearchTermTypes:
    """#167: mixed-type search results must not crash the whole search."""

    def make_search_service(self, terms: list, response: FakeResponse | None = None) -> PMTP:
        return make_service(
            title="landman",
            endpoints={"search": "https://example.test/search"},
            region_config={"base_url": "https://www.intl.paramountplus.com"},
            session=FakeClient(response if response is not None else FakeResponse({"terms": terms})),
        )

    def test_leading_non_movie_non_show_term_does_not_crash(self) -> None:
        # With no previous iteration to bind content_slug, the first mixed
        # type raises UnboundLocalError on the unfixed code path.
        service = self.make_search_service(
            [
                {"term_type": "sport", "title": "Match", "cms_id": "c2"},
                {"term_type": "show", "path": "/shows/landman/", "title": "Landman", "cms_id": "c3"},
            ]
        )
        results = list(service.search())
        assert [r.title for r in results] == ["Landman"]

    def test_non_movie_non_show_terms_are_skipped(self) -> None:
        service = self.make_search_service(
            [
                {"term_type": "movie", "movie_content_id": "abc123", "title": "Film", "cms_id": "c1"},
                {"term_type": "sport", "title": "Match", "cms_id": "c2"},
                {"term_type": "show", "path": "/shows/landman/", "title": "Landman", "cms_id": "c3"},
            ]
        )
        results = list(service.search())
        assert [r.title for r in results] == ["Film", "Landman"]

    def test_terms_without_an_id_or_path_are_skipped(self) -> None:
        service = self.make_search_service(
            [
                {"term_type": "movie", "title": "No ID", "cms_id": "c1"},
                {"term_type": "show", "title": "No Path", "cms_id": "c2"},
                {"term_type": "show", "path": "/shows/landman/", "title": "Landman", "cms_id": "c3"},
            ]
        )
        assert [r.title for r in service.search()] == ["Landman"]

    def test_every_result_opens_and_unsupported_paths_are_skipped(self) -> None:
        service = self.make_search_service(
            [
                {"term_type": "show", "path": "/collections/landman/", "title": "Landman Collection", "cms_id": "c4"},
                {
                    "term_type": "show",
                    "path": "/collections/landman/?next=https://www.paramountplus.com/shows/other/",
                    "title": "Redirecting Collection",
                    "cms_id": "c5",
                },
                {"term_type": "movie", "movie_content_id": "abc123", "title": "Film", "cms_id": "c1"},
                {"term_type": "show", "path": "/shows/landman/", "title": "Landman", "cms_id": "c3"},
            ]
        )
        results = list(service.search())
        assert [r.title for r in results] == ["Film", "Landman"]

        opener = make_service(_get_movie=lambda p1: ("movie", p1), _get_series=lambda p1: ("series", p1))
        opened = []
        for result in results:
            opener.title = result.id
            opened.append(opener.get_titles())
        assert opened == [("movie", "abc123"), ("series", "landman")]

    @pytest.mark.parametrize(
        "response",
        [
            FakeResponse({"success": False, "message": "bad request"}, status_code=500),
            FakeResponse({"success": False, "message": "bad request"}),
            FakeResponse(None),
        ],
    )
    def test_error_body_fails_with_a_clear_message(self, response: FakeResponse) -> None:
        service = self.make_search_service([], response=response)
        with pytest.raises(EnvironmentError, match="search"):
            list(service.search())

    def test_movie_and_show_urls_resolve_against_base(self) -> None:
        service = self.make_search_service(
            [
                {"term_type": "movie", "movie_content_id": "abc123", "title": "Film", "cms_id": "c1"},
                {"term_type": "show", "path": "/shows/landman/", "title": "Landman", "cms_id": "c3"},
            ]
        )
        results = list(service.search())
        assert results[0].url == "https://www.intl.paramountplus.com/movies/video/abc123/"
        assert results[1].url == "https://www.intl.paramountplus.com/shows/landman/"


class TestSectionPagination:
    """#168: a mid-pagination failure must not silently return a partial list."""

    def fetch(self, *responses: FakeResponse):
        service = make_service(session=FakeClient(*responses))
        return fetch_section_items(
            service._authenticated_get,
            service._get_params,
            base_url="https://example.test",
            device_type="androidphone",
            section_id="sec-1",
            rows=2,
            log=service.log,
        )

    @staticmethod
    def page(*ids: str) -> FakeResponse:
        return FakeResponse({"itemList": [{"contentId": i} for i in ids]})

    def test_http_error_after_first_page_raises_instead_of_returning_partial(self) -> None:
        with pytest.raises(EnvironmentError, match="page 1"):
            self.fetch(self.page("a", "b"), FakeResponse(status_code=500))

    def test_exception_after_first_page_raises_instead_of_returning_partial(self) -> None:
        with pytest.raises(EnvironmentError, match="page 1"):
            self.fetch(self.page("a", "b"), FakeResponse(None))

    def test_http_error_on_first_page_records_failure(self) -> None:
        result = self.fetch(FakeResponse(status_code=500))
        assert result == SectionResult(items=[], failed=True, failure="HTTP 500")

    def test_complete_pagination_collects_all_pages(self) -> None:
        result = self.fetch(self.page("a", "b"), self.page("c"))
        assert [i["contentId"] for i in result.items] == ["a", "b", "c"]
        assert result.failed is False

    def test_page_cap_raises_instead_of_returning_a_truncated_section(self) -> None:
        with pytest.raises(EnvironmentError, match="partial"):
            self.fetch(*(self.page(f"a{n}", f"b{n}") for n in range(51)))


class TestConfigFallback:
    """#168 (Kody review on PR #206): a failed config must not leave partial
    episodes, season-detection state, or a swallowed error for the fallback
    configs that follow it."""

    def fetch_configs(
        self,
        configs: list[str],
        seasons: list[str],
        clips_mode: bool,
        *responses: FakeResponse | BaseException,
    ) -> list[dict]:
        service = make_service(session=FakeClient(*responses))
        return fetch_from_configs(
            service._authenticated_get,
            service._get_params,
            base_url="https://example.test",
            device_type="androidphone",
            show_id="show-1",
            configs=configs,
            seasons=seasons,
            rows=2,
            clips_mode=clips_mode,
            log=service.log,
        )

    @staticmethod
    def config_payload(*section_ids: str, display_seasons: bool = False) -> FakeResponse:
        return FakeResponse(
            {
                "success": True,
                "sectionIds": list(section_ids),
                "videoSectionMetadata": [
                    {"sectionId": section_id, "display_seasons": display_seasons} for section_id in section_ids
                ],
            }
        )

    @staticmethod
    def item(content_id: str, **extra: object) -> dict:
        return {"contentId": content_id, "fullEpisode": True, **extra}

    def test_error_surfaces_when_every_config_fails(self) -> None:
        with pytest.raises(EnvironmentError, match="partial"):
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                self.config_payload("s1", "s2"),
                FakeResponse({"itemList": [self.item("a")]}),  # s1 completes (< rows)
                FakeResponse({"itemList": [self.item("c1"), self.item("c2")]}),  # s2 page 0 (== rows)
                FakeResponse(status_code=500),  # s2 page 1 dies mid-pagination
                self.config_payload("sB"),
                FakeResponse({"itemList": [self.item("d1"), self.item("d2")]}),  # sB page 0
                FakeResponse(status_code=500),  # sB page 1 dies too
            )

    def test_clean_empty_fallback_suppresses_pagination_error(self) -> None:
        # Sol review R2 on PR #206: a config that completes cleanly with zero
        # items is a legitimate empty answer (clips rail, unmatched season
        # filter), so it suppresses a failed config's error in either order.
        assert (
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                self.config_payload("s1", "s2"),
                FakeResponse({"itemList": [self.item("a")]}),
                FakeResponse({"itemList": [self.item("c1"), self.item("c2")]}),
                FakeResponse(status_code=500),
                self.config_payload("sB"),
                FakeResponse({"itemList": []}),  # fallback completes cleanly, empty
            )
            == []
        )

    def test_clean_empty_first_config_suppresses_later_error(self) -> None:
        assert (
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                self.config_payload("sA"),
                FakeResponse({"itemList": []}),  # first config completes cleanly, empty
                self.config_payload("sB"),
                FakeResponse({"itemList": [self.item("d1"), self.item("d2")]}),
                FakeResponse(status_code=500),  # second config dies mid-pagination
            )
            == []
        )

    def test_fallback_with_failed_section_fetch_is_not_a_clean_empty(self) -> None:
        # Codex review on PR #206: a fallback whose own section fetch fails on
        # its first page did not complete cleanly, so it must not suppress the
        # first config's mid-pagination error.
        with pytest.raises(EnvironmentError, match="partial"):
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                self.config_payload("s1", "s2"),
                FakeResponse({"itemList": [self.item("a")]}),
                FakeResponse({"itemList": [self.item("c1"), self.item("c2")]}),
                FakeResponse(status_code=500),  # cfgA dies mid-pagination
                self.config_payload("sB"),
                FakeResponse(status_code=500),  # cfgB's section fails on page 0
            )

    def test_empty_sections_fallback_suppresses_pagination_error(self) -> None:
        # Kody review on PR #206: a successful config whose response yields no
        # sections is a legitimate empty answer; skipping it without setting
        # clean_empty wrongly re-raises the earlier pagination error.
        assert (
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                self.config_payload("s1"),
                FakeResponse({"itemList": [self.item("c1"), self.item("c2")]}),
                FakeResponse(status_code=500),  # cfgA dies mid-pagination
                FakeResponse({"success": True, "sectionIds": []}),  # cfgB: healthy, no sections
            )
            == []
        )

    def test_unrelated_config_errors_raise_instead_of_returning_empty(self) -> None:
        # #455: config failures with no clean fallback must surface an error
        # instead of looking like a show with no titles.
        with pytest.raises(EnvironmentError, match="HTTP 404"):
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                FakeResponse(None),  # cfgA's config response is invalid JSON
                FakeResponse(status_code=404),  # cfgB is unavailable
            )

    @pytest.mark.parametrize("status_code", [404, 429, 500, 503])
    def test_config_http_error_raises_instead_of_returning_empty(self, status_code: int) -> None:
        with pytest.raises(EnvironmentError, match=f"HTTP {status_code}"):
            self.fetch_configs(["cfgA"], ["all"], False, FakeResponse({}, status_code=status_code))

    def test_config_unsuccessful_payload_raises_instead_of_returning_empty(self) -> None:
        with pytest.raises(EnvironmentError, match="success=false"):
            self.fetch_configs(["cfgA"], ["all"], False, FakeResponse({"success": False}))

    def test_config_invalid_json_raises_instead_of_returning_empty(self) -> None:
        with pytest.raises(EnvironmentError, match="ValueError"):
            self.fetch_configs(["cfgA"], ["all"], False, FakeResponse(None))

    def test_config_transport_failure_raises_without_leaking_url_or_token(self) -> None:
        with pytest.raises(EnvironmentError, match="ConnectionError") as raised:
            self.fetch_configs(
                ["cfgA"],
                ["all"],
                False,
                requests.ConnectionError(f"Max retries exceeded with url: {SECRET_QUERY_URL}"),
            )
        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert "example.test" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None

    def test_config_retry_exhaustion_reports_status_without_leaking_url_or_token(self) -> None:
        with pytest.raises(EnvironmentError, match="HTTP 503") as raised:
            self.fetch_configs(
                ["cfgA"],
                ["all"],
                False,
                requests.exceptions.RetryError(
                    f"Max retries exceeded with url: {SECRET_QUERY_URL} "
                    "(Caused by ResponseError('too many 503 error responses'))"
                ),
            )
        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert "example.test" not in str(raised.value)

    def test_first_page_section_http_error_raises_instead_of_returning_empty(self) -> None:
        with pytest.raises(EnvironmentError, match="HTTP 503"):
            self.fetch_configs(
                ["cfgA"],
                ["all"],
                False,
                self.config_payload("s1"),
                FakeResponse(status_code=503),
            )

    def test_first_page_section_transport_error_raises_without_leaking_url_or_token(self) -> None:
        with pytest.raises(EnvironmentError, match="ConnectionError") as raised:
            self.fetch_configs(
                ["cfgA"],
                ["all"],
                False,
                self.config_payload("s1"),
                requests.ConnectionError(f"Max retries exceeded with url: {SECRET_QUERY_URL}"),
            )
        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert "example.test" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None

    def test_failed_first_config_recovers_when_later_config_returns_episodes(self) -> None:
        items = self.fetch_configs(
            ["cfgA", "cfgB"],
            ["all"],
            False,
            FakeResponse({}, status_code=503),
            self.config_payload("sB"),
            FakeResponse({"itemList": [self.item("b1")]}),
        )
        assert [i["contentId"] for i in items] == ["b1"]

    def test_failed_first_config_returns_empty_when_later_config_is_cleanly_empty(self) -> None:
        assert (
            self.fetch_configs(
                ["cfgA", "cfgB"],
                ["all"],
                False,
                FakeResponse({}, status_code=503),
                self.config_payload("sB"),
                FakeResponse({"itemList": []}),
            )
            == []
        )

    def test_failed_section_first_page_recovers_when_later_config_succeeds(self) -> None:
        items = self.fetch_configs(
            ["cfgA", "cfgB"],
            ["all"],
            False,
            self.config_payload("sA"),
            FakeResponse(status_code=503),
            self.config_payload("sB"),
            FakeResponse({"itemList": [self.item("b1")]}),
        )
        assert [i["contentId"] for i in items] == ["b1"]

    def test_clean_empty_single_config_returns_empty(self) -> None:
        assert (
            self.fetch_configs(
                ["cfgA"],
                ["all"],
                False,
                self.config_payload("sA"),
                FakeResponse({"itemList": []}),
            )
            == []
        )

    def test_recovering_fallback_is_not_contaminated_by_failed_config(self) -> None:
        items = self.fetch_configs(
            ["cfgA", "cfgB"],
            ["all"],
            False,
            self.config_payload("s1", "s2"),
            FakeResponse({"itemList": [self.item("a")]}),
            FakeResponse({"itemList": [self.item("c1"), self.item("c2")]}),
            FakeResponse(status_code=500),
            self.config_payload("sB"),
            FakeResponse({"itemList": [self.item("b1")]}),
        )
        assert [i["contentId"] for i in items] == ["b1"]

    def test_failed_season_page_fails_instead_of_returning_other_seasons(self) -> None:
        with pytest.raises(EnvironmentError, match="partial"):
            self.fetch_configs(
                ["cfgA"],
                ["1", "2"],
                False,
                self.config_payload("sec", display_seasons=True),
                FakeResponse({"itemList": [self.item("s1e1", seasonNum=1)]}),  # season 1
                FakeResponse(status_code=500),  # season 2 fails on its first page
            )

    def test_season_detection_state_resets_between_sections(self) -> None:
        items = self.fetch_configs(
            ["cfgA"],
            ["1", "2"],
            False,
            self.config_payload("secA", "secB", display_seasons=True),
            # secA ignores the season parameter, so it is judged season-blind.
            FakeResponse({"itemList": [self.item("x1", seasonNum=1)]}),  # season 1
            FakeResponse({"itemList": [self.item("x1", seasonNum=1)]}),  # season 2 -> overlap
            FakeResponse({"itemList": [self.item("x1", seasonNum=1)]}),  # unfiltered retry
            # secB items carry no season fields; a leaked verdict would filter them out.
            FakeResponse({"itemList": [self.item("b1")]}),  # season 1
            FakeResponse({"itemList": [self.item("b2")]}),  # season 2
        )
        assert [i["contentId"] for i in items] == ["x1", "b1", "b2"]

    def test_season_detection_state_resets_between_configs(self) -> None:
        items = self.fetch_configs(
            ["cfgA", "cfgB"],
            ["1", "2"],
            False,
            # cfgA: season fetches return identical ids, so the API is judged
            # season-blind; the unfiltered retry then filters to zero items.
            self.config_payload("secA", display_seasons=True),
            FakeResponse({"itemList": [self.item("x1", seasonNum=1)]}),  # season 1
            FakeResponse({"itemList": [self.item("x1", seasonNum=2)]}),  # season 2 -> overlap
            FakeResponse({"itemList": [self.item("x1", seasonNum=3)]}),  # unfiltered retry
            # cfgB: items carry no season fields; a leaked api_ignores_season
            # would discard them via the client-side season filter.
            self.config_payload("secB", display_seasons=True),
            FakeResponse({"itemList": [self.item("b1")]}),  # season 1
            FakeResponse({"itemList": [self.item("b2")]}),  # season 2
        )
        assert [i["contentId"] for i in items] == ["b1", "b2"]


class TestGetSeries:
    def make_series_service(self, *items: dict) -> PMTP:
        return make_service(
            config={"streaming": {"rows": 30}},
            region_config={"base_url": "https://example.test"},
            endpoints={
                "shows": "https://example.test/shows/{title}.json",
                "menu": "https://example.test/menu/{show_id}.json",
            },
            session=FakeClient(
                FakeResponse(
                    {
                        "success": True,
                        "show": {"results": [{"type": "show", "show_id": "show-1"}]},
                        "available_video_seasons": {"itemList": [{"seasonNum": 1}, {"seasonNum": 2}]},
                    }
                ),
                FakeResponse({"showMenu": [{"links": [{"title": "Episodes", "videoConfigUniqueName": "CFG"}]}]}),
                FakeResponse({"success": True, "sectionIds": ["sec"], "videoSectionMetadata": []}),
                FakeResponse({"itemList": list(items)}),
            ),
        )

    @staticmethod
    def episode(content_id: str, season: object, number: object) -> dict:
        return {
            "contentId": content_id,
            "seriesTitle": "Show",
            "seasonNum": season,
            "episodeNum": number,
            "fullEpisode": True,
        }

    def test_lists_menu_config_episodes_in_season_order(self) -> None:
        service = self.make_series_service(
            self.episode("ep-3", 2, 1), self.episode("ep-1", 1, 1), self.episode("ep-2", 1, 2)
        )
        titles = service._get_series("show")
        assert [(t.season, t.number) for t in titles] == [(1, 1), (1, 2), (2, 1)]
        assert "/menu/show-1.json" in service.session.calls[1][1]

    def test_snake_case_items_keep_every_episode(self) -> None:
        items = [
            {"content_id": f"cid-{n}", "series_title": "Show", "season_number": 1, "episodeNum": n, "fullEpisode": True}
            for n in (1, 2)
        ]
        titles = self.make_series_service(*items)._get_series("show")
        assert [t.id for t in titles] == ["cid-1", "cid-2"]

    def test_mixed_type_season_numbers_do_not_crash_the_listing(self) -> None:
        titles = self.make_series_service(self.episode("ep-2", "2", 1), self.episode("ep-1", 1, 1))._get_series("show")
        assert [t.id for t in titles] == ["ep-1", "ep-2"]

    def test_show_without_episodes_returns_empty_series(self) -> None:
        titles = self.make_series_service()._get_series("show")
        assert isinstance(titles, Series)
        assert list(titles) == []

    def test_config_outage_raises_instead_of_returning_none(self) -> None:
        service = self.make_series_service()
        service.session.responses[2] = FakeResponse({}, status_code=503)

        with pytest.raises(EnvironmentError, match="HTTP 503"):
            service._get_series("show")

    def test_first_page_section_outage_raises_instead_of_returning_none(self) -> None:
        service = self.make_series_service()
        service.session.responses[3] = FakeResponse({}, status_code=503)

        with pytest.raises(EnvironmentError, match="HTTP 503"):
            service._get_series("show")


class TestGetSeasons:
    def fetch(self, data: dict, *responses: FakeResponse) -> tuple[list[str], FakeClient]:
        session = FakeClient(*responses)
        service = make_service(session=session)
        seasons = fetch_seasons(
            data,
            "show-1",
            authenticated_get=service._authenticated_get,
            make_params=service._get_params,
            base_url="https://example.test",
            device_type="androidphone",
            log=service.log,
        )
        return seasons, session

    @staticmethod
    def availability(*season_nums: object) -> FakeResponse:
        return FakeResponse(
            {"success": True, "video_available_season": {"itemList": [{"seasonNum": n} for n in season_nums]}}
        )

    def test_listed_seasons_sort_numerically_without_a_request(self) -> None:
        data = {"available_video_seasons": {"itemList": [{"seasonNum": 10}, {"seasonNum": 2}]}}
        seasons, session = self.fetch(data)
        assert seasons == ["2", "10"]
        assert session.calls == []

    def test_non_numeric_season_sorts_after_numbers(self) -> None:
        data = {"available_video_seasons": {"itemList": [{"seasonNum": "2024A"}, {"seasonNum": 10}, {"seasonNum": 2}]}}
        seasons, _ = self.fetch(data)
        assert seasons == ["2", "10", "2024A"]

    def test_missing_season_list_uses_the_availability_api(self) -> None:
        seasons, session = self.fetch({}, self.availability(1, 2))
        assert seasons == ["1", "2"]
        assert "/shows/show-1/video/season/availability.json" in session.calls[0][1]

    def test_empty_season_list_uses_the_availability_api(self) -> None:
        seasons, _ = self.fetch({"available_video_seasons": {"itemList": []}}, self.availability(3))
        assert seasons == ["3"]

    def test_no_seasons_anywhere_discovers_from_content(self) -> None:
        seasons, _ = self.fetch({}, FakeResponse(status_code=404))
        assert seasons == ["all"]


class TestAppSecretConfig:
    """#184: the app secret always comes from config, never a hardcoded default."""

    SENTINEL = "eeeeeeeeeeeeeeee"  # 16 chars, deliberately not the checked-in value

    @staticmethod
    def service_config() -> dict:
        return yaml.safe_load(
            (Path(__file__).resolve().parents[3] / "downstream" / "services" / "PMTP" / "config.yaml").read_text()
        )

    @staticmethod
    def make_ctx(config_map: dict) -> click.Context:
        parent = click.Context(click.Command("dl"))
        parent.params = {"no_proxy": True}
        return click.Context(click.Command("PMTP"), parent=parent, obj=SimpleNamespace(config=config_map, cdm=None))

    def test_secret_is_read_from_config(self) -> None:
        config_map = self.service_config()
        config_map["app_secret_int"] = self.SENTINEL

        service = PMTP(self.make_ctx(config_map), title="landman")
        assert service.app_secret == self.SENTINEL
        # The token pipeline consumes the config secret end to end.
        assert decrypt_at_token(service._api.at_token()).endswith(f"|{self.SENTINEL}")

    def test_numeric_app_secret_fails_with_clear_message(self) -> None:
        config_map = self.service_config()
        config_map["app_secret_int"] = 1234567890123456

        with pytest.raises(EnvironmentError, match="app_secret_int"):
            PMTP(self.make_ctx(config_map), title="landman")


class TestGetTracksLanguage:
    """The catalogue hardcodes English; a manifest that names one language wins."""

    def make_title(self, language: str | None = "en") -> SimpleNamespace:
        return SimpleNamespace(
            name="Episode", data={"streamingUrl": "https://vod.example.com/x/stream.mpd"}, language=language
        )

    def make_service(self) -> PMTP:
        service = make_service()
        service.session = None
        service.log = FakeLog()
        return service

    def run_tracks(self, tracks: Tracks, title: SimpleNamespace) -> None:
        with patch("downstream.services.PMTP.DASH") as mock_dash:
            mock_dash.from_url.return_value.to_tracks.return_value = tracks
            self.make_service().get_tracks(title)

    def test_adopts_the_one_language_the_manifest_states(self) -> None:
        video = Video(url="https://cdn.example/v.mp4", language=Language.get("en"))
        tracks = Tracks(video, Audio(url="https://cdn.example/a.mp4", language=Language.get("es"), channels=2.0))
        title = self.make_title()

        self.run_tracks(tracks, title)

        assert str(title.language) == "es"
        assert {str(track.language) for track in tracks.videos} == {"es"}
        assert tracks.videos[0].is_original_lang is True
        assert tracks.audio[0].is_original_lang is True

    def test_keeps_the_title_language_when_the_manifest_has_several(self) -> None:
        video = Video(url="https://cdn.example/v.mp4", language=Language.get("en"))
        tracks = Tracks(
            video,
            Audio(url="https://cdn.example/a.mp4", language=Language.get("en"), channels=2.0),
            Audio(url="https://cdn.example/a2.mp4", language=Language.get("es"), channels=2.0),
        )
        title = self.make_title()

        self.run_tracks(tracks, title)

        assert str(title.language) == "en"
        assert {str(track.language) for track in tracks.videos} == {"en"}

    def test_adopts_the_manifest_language_when_the_title_language_is_unknown(self) -> None:
        video = Video(url="https://cdn.example/v.mp4", language=Language.get("unk"))
        tracks = Tracks(video, Audio(url="https://cdn.example/a.mp4", language=Language.get("fr"), channels=2.0))
        title = self.make_title(language=None)

        self.run_tracks(tracks, title)

        assert str(title.language) == "fr"
        assert {str(track.language) for track in tracks.videos} == {"fr"}


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = make_service(
        config={
            "user_agent_tv": "tv-agent",
            "pairing": {"approval_url": "https://www.paramountplus.com/activate", "device_name": "DownStream"},
        },
        region_config={"base_url": "https://www.paramountplus.com"},
        session=SimpleNamespace(proxies={}, trust_env=False),
    )
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []


SECRET_QUERY_URL = "https://example.test/api?at=SECRET-AT-TOKEN&locale=en-us"


def http_response(status_code: int, url: str = SECRET_QUERY_URL) -> requests.Response:
    """A real response, so `raise_for_status` would embed the request URL."""
    response = requests.Response()
    response.status_code = status_code
    response.url = url
    response._content = b"{}"
    return response


class TestRequestFailuresHideTheAtToken:
    """The `at` token is a query parameter; failures must not print it."""

    def make_api_service(self, transport: FakeClient) -> PMTP:
        service = make_service(
            config={"streaming": {"rows": 30}},
            region_config={"base_url": "https://example.test"},
            endpoints={
                "shows": "https://example.test/shows/{title}.json",
                "movie": "https://example.test/movie/{title_id}.json",
                "single_video": "https://example.test/video/{content_id}.json",
                "pr_license": "https://example.test/pr",
            },
            client=transport,
            session=transport,
        )
        service._get_irdeto_session = lambda content_id: "jwt-token"
        return service

    @pytest.mark.parametrize(
        "call",
        [
            lambda service: service._get_series("show"),
            lambda service: service._get_movie("movie-1"),
            lambda service: service._single_video("video-1"),
            lambda service: service.get_playready_license(
                challenge=b"c", title=SimpleNamespace(data={"contentId": "cid-1"}), track=None
            ),
        ],
        ids=["series", "movie", "single-video", "playready-license"],
    )
    def test_http_failure_names_the_status_and_not_the_url(self, call) -> None:
        service = self.make_api_service(FakeClient(http_response(500)))

        with pytest.raises(requests.HTTPError, match="HTTP 500") as raised:
            call(service)

        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert "example.test" not in str(raised.value)

    @pytest.mark.parametrize(
        "call",
        [
            lambda service: service._get_series("show"),
            lambda service: service._get_movie("movie-1"),
            lambda service: service._single_video("video-1"),
            lambda service: service.get_playready_license(
                challenge=b"c", title=SimpleNamespace(data={"contentId": "cid-1"}), track=None
            ),
        ],
        ids=["series", "movie", "single-video", "playready-license"],
    )
    def test_transport_failure_keeps_its_type_and_hides_the_token(self, call) -> None:
        class Failing(FakeClient):
            def get(self, url: str, **kwargs: object) -> FakeResponse:
                raise requests.ConnectionError(f"Max retries exceeded with url: {SECRET_QUERY_URL}")

            post = get

        service = self.make_api_service(Failing())

        with pytest.raises(requests.ConnectionError) as raised:
            call(service)

        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert raised.value.__cause__ is None

    def test_section_failure_text_and_logs_hide_the_token(self) -> None:
        page = FakeResponse({"itemList": [{"contentId": "a"}, {"contentId": "b"}]})
        failure = requests.ConnectionError(f"Max retries exceeded with url: {SECRET_QUERY_URL}")

        class FailingSecondPage(FakeClient):
            def get(self, url: str, **kwargs: object) -> FakeResponse:
                if self.calls:
                    raise failure
                return super().get(url, **kwargs)

        service = make_service(session=FailingSecondPage(page))

        with pytest.raises(EnvironmentError, match="page 1") as raised:
            fetch_section_items(
                service._authenticated_get,
                service._get_params,
                base_url="https://example.test",
                device_type="androidphone",
                section_id="sec-1",
                rows=2,
                log=service.log,
            )

        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__
        assert service.log.messages
        assert all("SECRET-AT-TOKEN" not in message for message in service.log.messages)

    def test_first_page_failure_logs_hide_the_token(self) -> None:
        class Failing(FakeClient):
            def get(self, url: str, **kwargs: object) -> FakeResponse:
                raise requests.ConnectionError(f"Max retries exceeded with url: {SECRET_QUERY_URL}")

        service = make_service(session=Failing())

        result = fetch_section_items(
            service._authenticated_get,
            service._get_params,
            base_url="https://example.test",
            device_type="androidphone",
            section_id="sec-1",
            rows=2,
            log=service.log,
        )
        assert result.items == []
        assert result.failed is True
        assert any("Error fetching section" in message for message in service.log.messages)
        assert all("SECRET-AT-TOKEN" not in message for message in service.log.messages)


class TestMenuOutage:
    def make_menu_service(self, session: FakeClient) -> PMTP:
        return make_service(
            config={"streaming": {"rows": 30}},
            region_config={"base_url": "https://example.test"},
            endpoints={
                "shows": "https://example.test/shows/{title}.json",
                "menu": "https://example.test/menu/{show_id}.json",
            },
            session=session,
        )

    @staticmethod
    def show_reply() -> FakeResponse:
        return FakeResponse(
            {
                "success": True,
                "show": {"results": [{"type": "show", "show_id": "show-1"}]},
                "available_video_seasons": {"itemList": [{"seasonNum": 1}]},
            }
        )

    def test_menu_outage_is_reported_instead_of_no_titles(self) -> None:
        service = self.make_menu_service(FakeClient(self.show_reply(), FakeResponse({}, status_code=503)))

        with pytest.raises(EnvironmentError, match="menu.*HTTP 503"):
            service._get_series("show")

        assert any("503" in message for message in service.log.messages)

    @pytest.mark.parametrize("status_code", [429, 503])
    def test_menu_outage_after_retries_keeps_the_status(self, status_code: int) -> None:
        class Exhausted(FakeClient):
            def get(self, url: str, **kwargs: object) -> FakeResponse:
                if self.calls:
                    raise requests.exceptions.RetryError(
                        f"Max retries exceeded with url: {SECRET_QUERY_URL} "
                        f"(Caused by ResponseError('too many {status_code} error responses'))"
                    )
                return super().get(url, **kwargs)

        service = self.make_menu_service(Exhausted(self.show_reply()))

        with pytest.raises(EnvironmentError, match=f"menu.*HTTP {status_code}") as raised:
            service._get_series("show")

        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert any(f"HTTP {status_code}" in message for message in service.log.messages)

    def test_menu_transport_failure_is_reported_without_the_url(self) -> None:
        class Failing(FakeClient):
            def get(self, url: str, **kwargs: object) -> FakeResponse:
                if self.calls:
                    raise requests.ConnectionError(f"failed: {SECRET_QUERY_URL}")
                return super().get(url, **kwargs)

        service = self.make_menu_service(Failing(self.show_reply()))

        with pytest.raises(EnvironmentError, match="menu") as raised:
            service._get_series("show")

        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert any("Menu request failed" in message for message in service.log.messages)
        assert all("SECRET-AT-TOKEN" not in message for message in service.log.messages)

    def test_a_genuinely_empty_menu_still_returns_no_titles(self) -> None:
        service = self.make_menu_service(FakeClient(self.show_reply(), FakeResponse({"showMenu": []})))

        titles = service._get_series("show")
        assert isinstance(titles, Series)
        assert list(titles) == []


class TestIrdetoSessionValidation:
    def make_irdeto_service(self, payload: dict) -> PMTP:
        service = make_service(
            config={"device": {"platform": "PPINTL_AndroidApp", "app_version": "17.2.0"}},
            region_config={
                "base_url": "https://www.intl.paramountplus.com",
                "endpoints": {"irdeto_session": "https://example.test/irdeto"},
            },
            session=FakeClient(FakeResponse(payload)),
        )
        service.endpoints = service.region_config["endpoints"]
        return service

    @pytest.mark.parametrize(
        "payload",
        [
            {"success": True},
            {"success": True, "ls_session": ""},
            {"success": True, "ls_session": "  "},
            {"success": True, "ls_session": 7},
        ],
    )
    def test_a_reply_without_a_session_value_fails_and_is_not_cached(self, payload: dict) -> None:
        service = self.make_irdeto_service(payload)

        with pytest.raises(EnvironmentError, match="ls_session"):
            service._get_irdeto_session("cid-1")

        assert service._session_cache == {}

    def test_cached_irdeto_jwt_refreshes_after_exp_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import base64
        import json

        def encode_jwt(exp: int) -> str:
            header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode("ascii").rstrip("=")
            payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8")).decode("ascii").rstrip("=")
            return f"{header}.{payload}.sig"

        now = 1_700_000_000.0
        first_jwt = encode_jwt(int(now) + 120)
        second_jwt = encode_jwt(int(now) + 3600)
        service = make_service(
            config={"device": {"platform": "PPINTL_AndroidApp", "app_version": "17.2.0"}},
            region_config={
                "base_url": "https://www.intl.paramountplus.com",
                "endpoints": {"irdeto_session": "https://example.test/irdeto"},
            },
            session=FakeClient(
                FakeResponse({"success": True, "ls_session": first_jwt}),
                FakeResponse({"success": True, "ls_session": second_jwt}),
            ),
        )
        service.endpoints = service.region_config["endpoints"]
        monkeypatch.setattr("downstream.services.PMTP.time.time", lambda: now)

        assert service._get_irdeto_session("cid-1") == first_jwt
        assert service._get_irdeto_session("cid-1") == first_jwt
        assert len(service.session.calls) == 1

        now += 100.0
        assert service._get_irdeto_session("cid-1") == second_jwt
        assert len(service.session.calls) == 2

    def test_already_expired_irdeto_jwt_is_rejected_and_not_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import base64
        import json

        header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode("ascii").rstrip("=")
        payload = (
            base64.urlsafe_b64encode(json.dumps({"exp": 1_699_999_000}).encode("utf-8")).decode("ascii").rstrip("=")
        )
        expired_jwt = f"{header}.{payload}.sig"
        service = self.make_irdeto_service({"success": True, "ls_session": expired_jwt})
        monkeypatch.setattr("downstream.services.PMTP.time.time", lambda: 1_700_000_000.0)

        with pytest.raises(EnvironmentError, match="expired ls_session"):
            service._get_irdeto_session("cid-1")

        assert service._session_cache == {}

    def test_close_closes_single_shot_client_idempotently(self) -> None:
        closed: list[bool] = []

        class CloseableClient:
            def close(self) -> None:
                closed.append(True)

        service = make_service(client=CloseableClient())
        service.close()
        service.close()

        assert closed == [True]

    def test_concurrent_irdeto_session_calls_deduplicate_under_lock(self) -> None:
        import threading

        calls = 0
        calls_lock = threading.Lock()
        first_entered = threading.Event()
        all_waiting_on_lock = threading.Event()
        release_first = threading.Event()

        class TrackingLock:
            def __init__(self) -> None:
                self._lock = threading.Lock()
                self._count_lock = threading.Lock()
                self._attempts = 0

            def __enter__(self) -> None:
                with self._count_lock:
                    self._attempts += 1
                    if self._attempts == 4:
                        all_waiting_on_lock.set()
                self._lock.acquire()

            def __exit__(self, *args: object) -> None:
                self._lock.release()

        class BlockingIrdetoSession:
            def __init__(self) -> None:
                self.cookies = requests.cookies.RequestsCookieJar()

            def get(self, url: str, **kwargs: object) -> FakeResponse:
                nonlocal calls
                with calls_lock:
                    calls += 1
                    current = calls
                if current == 1:
                    first_entered.set()
                    release_first.wait(timeout=5)
                return FakeResponse({"success": True, "ls_session": f"jwt-{current}"})

        service = make_service(
            config={"device": {"platform": "PPINTL_AndroidApp", "app_version": "17.2.0"}},
            region_config={
                "base_url": "https://www.intl.paramountplus.com",
                "endpoints": {"irdeto_session": "https://example.test/irdeto"},
            },
            session=BlockingIrdetoSession(),
        )
        service.endpoints = service.region_config["endpoints"]
        service._session_cache_lock = TrackingLock()  # type: ignore[assignment]

        results: list[str] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                results.append(service._get_irdeto_session("cid-shared"))
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        assert first_entered.wait(timeout=5)
        assert all_waiting_on_lock.wait(timeout=5)
        release_first.set()
        for thread in threads:
            thread.join(timeout=5)

        assert errors == []
        assert calls == 1
        assert results == ["jwt-1"] * 4


class TestApiCallsUseTheRetryingSession:
    """#379: API calls ride the core session (retries); a licence request is sent once."""

    def make_service(self) -> PMTP:
        return make_service(
            session=FakeClient(FakeResponse({"success": True, "ls_session": "jwt-token"})),
            client=FakeClient(FakeResponse(content=b"licence")),
            config={"device": {}},
            region_config={"endpoints": {"irdeto_session": "https://example.test/irdeto"}},
            endpoints={"wv_license": "https://example.test/wv"},
        )

    def test_an_api_get_goes_through_the_session_with_the_app_headers(self) -> None:
        service = self.make_service()

        service._send("get", "https://example.test/api", headers={"Cache-Control": "no-cache"})

        _, url, kwargs = service.session.calls[0]
        assert url == "https://example.test/api"
        assert kwargs["headers"] == {
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.paramountplus.com/",
            "Cache-Control": "no-cache",
        }
        assert service.client.calls == []

    def test_the_irdeto_session_request_goes_through_the_session(self) -> None:
        service = self.make_service()

        assert service._get_irdeto_session("cid-1") == "jwt-token"

        assert len(service.session.calls) == 1
        assert service.client.calls == []

    def test_a_licence_request_is_sent_once_on_the_client(self) -> None:
        service = self.make_service()
        service._get_irdeto_session = lambda content_id: "jwt-token"

        service.get_widevine_license(challenge=b"c", title=SimpleNamespace(data={"contentId": "cid-1"}), track=None)

        assert [call[0] for call in service.client.calls] == ["POST"]
        assert service.session.calls == []


@pytest.mark.parametrize("logger_name", ["urllib3.connectionpool", "urllib3.util.retry"])
def test_the_retry_logs_of_the_session_do_not_show_the_app_token(
    caplog: pytest.LogCaptureFixture, logger_name: str
) -> None:
    """#379: urllib3 logs the path and query of every retry, and the session now retries API calls."""
    with caplog.at_level(logging.DEBUG):
        logging.getLogger(logger_name).warning(
            "Retrying (%r): %s", "Retry(total=4)", "/x.json?at=SECRETTOKEN&locale=en-us"
        )

    assert "SECRETTOKEN" not in caplog.text
    # The shared retry-log filter (#365) strips the whole query, which also drops the token.
    assert "/x.json" in caplog.text


def test_artwork_is_populated_across_search_movie_series_and_single_video() -> None:
    from downstream.downloader.core.wire import serialize_title

    endpoints = {
        "search": "https://www.intl.paramountplus.com/apps-api/v3.1/androidphone/contentsearch/search.json",
        "movie": "https://www.intl.paramountplus.com/apps-api/v3.0/androidphone/movies/{title_id}.json",
        "shows": "https://www.intl.paramountplus.com/apps-api/v3.0/androidphone/shows/slug/{title}.json",
        "menu": "https://www.intl.paramountplus.com/apps-api/v3.0/androidphone/shows/{show_id}/menu.json",
        "single_video": "https://www.intl.paramountplus.com/apps-api/v2.0/androidphone/video/cid/{content_id}.json",
        "image": "https://wwwimage-intl.pplusstatic.com/base/",
    }
    region_config = {"base_url": "https://www.intl.paramountplus.com", "endpoints": endpoints}

    search_client = FakeClient(
        FakeResponse(
            {
                "terms": [
                    {
                        "term_type": "show",
                        "title": "Star Trek: Short Treks",
                        "cms_id": 61456549,
                        "path": "shows/star-trek-short-treks/",
                        "showAssets": {"filepath_show_poster": "files/show_asset/show-poster.jpg"},
                    },
                    {
                        "term_type": "movie",
                        "title": "Star Trek",
                        "cms_id": 464,
                        "movie_content_id": "movie1234",
                        "movieAssets": {"filepath_movie_poster": "files/movie_asset/movie-poster.jpg"},
                    },
                    {
                        "term_type": "show",
                        "title": "Broken",
                        "cms_id": 999,
                        "path": "shows/broken/",
                        "showAssets": {"filepath_show_poster": "../escape.jpg"},
                    },
                ]
            }
        )
    )
    search_svc = make_service(
        title="star trek",
        session=search_client,
        client=search_client,
        region_config=region_config,
        endpoints=endpoints,
    )
    results = list(search_svc.search())
    assert results[0].image == "https://wwwimage-intl.pplusstatic.com/base/files/show_asset/show-poster.jpg"
    assert results[1].image == "https://wwwimage-intl.pplusstatic.com/base/files/movie_asset/movie-poster.jpg"
    assert results[2].image is None

    movie_client = FakeClient(
        FakeResponse(
            {
                "success": True,
                "movie": {
                    "title": "Star Trek",
                    "movieAssets": {"filepath_movie_poster": "files/movie_asset/movie-poster.jpg"},
                    "movieContent": {
                        "contentId": "movie1234",
                        "title": "Star Trek",
                        "thumbnail": "https://thumbnails.cbsig.net/movie-thumb.jpg",
                    },
                },
            }
        )
    )
    movie_svc = make_service(
        title="https://www.intl.paramountplus.com/movies/video/movie1234/",
        session=movie_client,
        client=movie_client,
        region_config=region_config,
        endpoints=endpoints,
    )
    assert serialize_title(movie_svc.get_titles()[0], movie_svc)["cover_url"] == (
        "https://wwwimage-intl.pplusstatic.com/base/files/movie_asset/movie-poster.jpg"
    )

    video_client = FakeClient(
        FakeResponse(
            {
                "success": True,
                "itemList": [
                    {
                        "contentId": "ep123456",
                        "seriesTitle": "Strange New Worlds",
                        "seasonNum": 1,
                        "episodeNum": 1,
                        "label": "Strange New Worlds",
                        "thumbnail": "https://thumbnails.cbsig.net/ep1-still.jpg",
                        "showAssets": {"filepath_show_poster": "files/show_asset/snw-poster.jpg"},
                    }
                ],
            }
        )
    )
    video_svc = make_service(
        title="https://www.intl.paramountplus.com/shows/video/ep123456/",
        session=video_client,
        client=video_client,
        region_config=region_config,
        endpoints=endpoints,
    )
    serialized_ep = serialize_title(video_svc.get_titles()[0], video_svc)
    assert serialized_ep["cover_url"] == "https://thumbnails.cbsig.net/ep1-still.jpg"
    assert serialized_ep["series_cover_url"] == (
        "https://wwwimage-intl.pplusstatic.com/base/files/show_asset/snw-poster.jpg"
    )


class TestServiceDefaultLanguage:
    """#550: Paramount+ requests carry the per-service default language as their locale."""

    @pytest.mark.parametrize(
        ("attributes", "config", "expected"),
        [
            pytest.param({}, None, "en-us", id="pre-49-runtime-keeps-en-us"),
            pytest.param({"default_language": "en-AU"}, None, "en-au", id="service-attribute"),
            pytest.param({}, {"default_language": "en-GB"}, "en-gb", id="service-config"),
        ],
    )
    def test_search_locale_follows_the_service_default_language(
        self, attributes: dict[str, str], config: dict[str, str] | None, expected: str
    ) -> None:
        session = FakeClient(FakeResponse({"terms": []}))
        service = make_service(
            title="landman",
            endpoints={"search": "https://example.test/search"},
            region_config={"base_url": "https://www.intl.paramountplus.com"},
            session=session,
            config=config,
            **attributes,
        )

        assert list(service.search()) == []
        assert session.calls[0][2]["params"]["locale"] == expected


def test_pmtp_payload_edge_cases_do_not_raise_raw_key_or_type_errors() -> None:
    search_session = FakeClient(
        FakeResponse(
            {
                "terms": [
                    "not-a-dict",
                    {"term_type": "movie", "movie_content_id": "m1"},  # missing title
                    {
                        "term_type": "movie",
                        "movie_content_id": "m2",
                        "title": "Valid Film",
                        "premiumFeatures": None,
                    },
                    {
                        "term_type": "movie",
                        "movie_content_id": 12345,
                        "title": "Int ID Film",
                        "premiumFeatures": None,
                    },
                    {
                        "term_type": "movie",
                        "movie_content_id": True,
                        "title": "Bool ID Film",
                    },
                    {
                        "term_type": "show",
                        "path": "/shows/valid-show/",
                        "title": "Valid Show",
                        "premiumFeatures": ["4K", 123, None],
                    },
                ]
            }
        )
    )
    search_service = make_service(
        title="valid",
        endpoints={"search": "https://example.test/search"},
        region_config={"base_url": "https://www.intl.paramountplus.com"},
        session=search_session,
    )
    results = list(search_service.search())
    assert [result.title for result in results] == ["Valid Film", "Int ID Film", "Valid Show"]
    assert results[0].description == "No premium features"
    assert results[1].url == "https://www.intl.paramountplus.com/movies/video/12345/"
    assert results[2].description == "Available features: 4K"

    for bad_movie_payload in (
        {"success": True},
        {"success": True, "movie": {}},
        {"success": True, "movie": {"movieContent": {}}},
    ):
        movie_service = make_service(
            endpoints={"movie": "https://example.test/movies/{title_id}.json"},
            region_config={"base_url": "https://www.intl.paramountplus.com"},
            session=FakeClient(FakeResponse(bad_movie_payload)),
        )
        with pytest.raises(EnvironmentError, match="unexpected response"):
            movie_service._get_movie("m1")

    non_str_air_date_service = make_service(
        endpoints={"movie": "https://example.test/movies/{title_id}.json"},
        region_config={"base_url": "https://www.intl.paramountplus.com"},
        session=FakeClient(
            FakeResponse(
                {
                    "success": True,
                    "movie": {
                        "title": "Film",
                        "movieContent": {"contentId": "movie-1", "_airDateISO": 2024},
                    },
                }
            )
        ),
    )
    movies = non_str_air_date_service._get_movie("m1")
    assert movies[0].year is None

    single_video_bad = make_service(
        endpoints={"single_video": "https://example.test/video/{content_id}.json"},
        region_config={"base_url": "https://www.intl.paramountplus.com"},
        session=FakeClient(FakeResponse({"success": True, "itemList": "not-a-list"})),
    )
    with pytest.raises(EnvironmentError, match="unexpected response"):
        single_video_bad._single_video("cid-1")

    ep_service = make_service()
    assert ep_service._build_episode("not-a-dict") is None  # type: ignore[arg-type]
    assert ep_service._build_episode({"contentId": "c1", "seriesTitle": "Show", "episodeNum": True}) is None
    assert (
        ep_service._build_episode({"contentId": "c1", "seriesTitle": "Show", "seasonNum": True, "episodeNum": 1})
        is None
    )
    fallback_ep = ep_service._build_episode(
        {"contentId": "cid-fallback", "seriesTitle": "Show", "seasonNum": "", "season_number": 3, "episodeNum": 1}
    )
    assert fallback_ep is not None and fallback_ep.season == 3
