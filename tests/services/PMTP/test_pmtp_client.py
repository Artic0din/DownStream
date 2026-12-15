"""Focused unit tests for PMTP.client, PMTP.catalogue, and strict manifest URL validation."""

from __future__ import annotations

import base64
import time
import traceback
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from downstream.downloader.core.session import RnetCookieAdapter

from downstream.services.PMTP import PMTP
from downstream.services.PMTP.catalogue import (
    MenuResult,
    PartialSectionError,
    SectionResult,
    collect_unique_items,
    extract_configs_from_menu,
    extract_listed_seasons,
    extract_section_ids,
    extract_section_page,
    extract_show_id,
    fetch_from_configs,
    fetch_menu,
    fetch_section_items,
)
from downstream.services.PMTP.client import (
    API_HEADERS,
    LoginStatusForbiddenError,
    ParamountClient,
    build_single_shot_session,
    cookie_jar_from_state,
    exhausted_retry_status,
    generate_at_token,
    loggable_url,
    redact_at_token,
    replace_paramount_cookies,
)
from downstream.services._common.provider_http import ProviderUnavailableError


AT_KEY = bytes.fromhex("302a6a0d70a7e9b967f91d39fef3e387816e3095925ae4537bce96063311f9c5")
SECRET = "f202c302a39137fc"
SECRET_URL = "https://www.intl.paramountplus.com/api?at=SECRET-AT-TOKEN&locale=en-us"


def decrypt_at_token(token: str) -> str:
    package = base64.b64decode(token)
    iv_len = int.from_bytes(package[:2], "big")
    iv = package[2 : 2 + iv_len]
    ciphertext = package[2 + iv_len :]
    dec = Cipher(algorithms.AES(AT_KEY), modes.CBC(iv)).decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode()


class FormattingLog:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def _record(self, msg: object, *args: object) -> None:
        self.messages.append(str(msg) % args if args else str(msg))

    debug = info = warning = error = _record


class FakeResponse:
    def __init__(self, payload: object = None, *, status_code: int = 200, content: bytes = b"") -> None:
        self._payload = payload
        self.status_code = status_code
        self.content = content
        self.ok = status_code < 400
        self.text = "" if payload is None else str(payload)

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse | BaseException) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.cookies = requests.cookies.RequestsCookieJar()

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


class TestClientPrimitives:
    def test_generate_at_token_round_trips_with_unique_iv(self) -> None:
        first = generate_at_token(SECRET)
        second = generate_at_token(SECRET)
        assert first != second
        timestamp_ms, secret = decrypt_at_token(first).split("|", 1)
        assert secret == SECRET
        assert abs(int(timestamp_ms) - time.time() * 1000) < 60_000

    @pytest.mark.parametrize("bad_secret", ["", "short", "x" * 17])
    def test_generate_at_token_rejects_wrong_length(self, bad_secret: str) -> None:
        with pytest.raises(EnvironmentError, match="app_secret"):
            generate_at_token(bad_secret)

    def test_redact_at_token_scrubs_query_value(self) -> None:
        redacted = redact_at_token(f"GET {SECRET_URL} failed")
        assert "SECRET-AT-TOKEN" not in redacted
        assert "at=[REDACTED]" in redacted
        assert "locale=en-us" in redacted

    def test_exhausted_retry_status_extracts_status_code(self) -> None:
        err = requests.exceptions.RetryError(
            "Max retries exceeded (Caused by ResponseError('too many 429 error responses'))"
        )
        assert exhausted_retry_status(err) == "429"
        assert exhausted_retry_status(requests.ConnectionError("too many 429 error responses")) is None

    def test_loggable_url_strips_query_and_userinfo_and_handles_invalid(self) -> None:
        assert (
            loggable_url("https://user:pw@vod.example.com/x/stream.mpd?sig=SECRET")
            == "https://vod.example.com/x/stream.mpd"
        )
        assert loggable_url("https://[broken/stream.mpd?sig=SECRET") == "<invalid URL>"

    def test_build_single_shot_session_propagates_trust_env_and_verify(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
        monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)

        source = requests.Session()
        source.trust_env = False
        source.verify = "/etc/ssl/custom-ca.pem"
        client = build_single_shot_session(source, user_agent="PMTP/1.0")
        assert client.trust_env is False
        assert client.verify == "/etc/ssl/custom-ca.pem"
        client.close()

        proxied = requests.Session()
        proxied.proxies = {"https": "http://proxy.internal:8080"}
        proxied.verify = "/etc/ssl/proxied-ca.pem"
        proxied_client = build_single_shot_session(proxied, user_agent="PMTP/1.0")
        assert proxied_client.trust_env is False
        assert proxied_client.verify == "/etc/ssl/proxied-ca.pem"
        assert proxied_client.proxies == {
            "http": "http://proxy.internal:8080",
            "https": "http://proxy.internal:8080",
        }
        proxied_client.close()

        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/env-ca.pem")
        # RnetSession has no trust_env attribute and honours env proxies unless pinned by a run proxy.
        rnet_like = SimpleNamespace(proxies={})
        rnet_client = build_single_shot_session(rnet_like, user_agent="PMTP/1.0")
        assert rnet_client.trust_env is True
        assert rnet_client.verify is True
        rnet_client.close()

        pinned_no_proxy = requests.Session()
        pinned_no_proxy.trust_env = False
        pinned_client = build_single_shot_session(pinned_no_proxy, user_agent="PMTP/1.0")
        assert pinned_client.trust_env is False
        assert pinned_client.verify == "/etc/ssl/env-ca.pem"
        pinned_client.close()

        monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
        insecure = requests.Session()
        insecure.verify = False
        insecure_client = build_single_shot_session(insecure, user_agent="PMTP/1.0")
        assert insecure_client.verify is True
        insecure_client.close()

    def test_replace_paramount_cookies_keeps_unrelated_domains_on_rnet_adapter(self) -> None:
        adapter = RnetCookieAdapter(None)
        existing = requests.cookies.RequestsCookieJar()
        existing.set("CBS_COM", "stale", domain="www.paramountplus.com", path="/")
        existing.set("other", "keep", domain="example.com", path="/")
        adapter.update(existing)

        replacement = requests.cookies.RequestsCookieJar()
        replacement.set("CBS_COM", "fresh", domain=".paramountplus.com", path="/")
        replacement.set("other", "drop", domain="example.com", path="/")

        replace_paramount_cookies(adapter, replacement)

        paramount = [cookie.value for cookie in adapter.jar if "paramountplus.com" in cookie.domain]
        assert paramount == ["fresh"]
        assert adapter.get("other", domain="example.com") == "keep"

    def test_cookie_jar_from_state_preserves_host_only_and_rejects_foreign_domain(self) -> None:
        jar = cookie_jar_from_state(
            [
                {
                    "name": "CBS_COM",
                    "value": "tok",
                    "domain": "www.intl.paramountplus.com",
                    "path": "/",
                    "expires": None,
                    "secure": True,
                    "domain_specified": False,
                }
            ]
        )
        assert jar is not None
        restored = next(iter(jar))
        assert restored.domain_specified is False

        with pytest.raises(ValueError, match="saved cookie"):
            cookie_jar_from_state(
                [
                    {
                        "name": "CBS_COM",
                        "value": "tok",
                        "domain": "paramountplus.com.evil.test",
                        "path": "/",
                        "expires": None,
                        "secure": True,
                        "domain_specified": True,
                    }
                ]
            )


class TestParamountClient:
    def test_send_routes_retrying_and_single_shot_and_redacts_transport_errors(self) -> None:
        retrying = FakeSession(FakeResponse({"ok": True}), requests.ConnectionError(f"failed: {SECRET_URL}"))
        single = FakeSession(FakeResponse(content=b"lic"))
        client = ParamountClient(retrying, single, app_secret=SECRET, log=FormattingLog())

        client.send("get", "https://example.test/api", headers={"X-Test": "1"})
        assert retrying.calls[0][2]["headers"] == {**API_HEADERS, "X-Test": "1"}
        assert single.calls == []

        client.send("post", "https://cbsi.live.ott.irdeto.com/wv", single_shot=True, data=b"c")
        assert [call[0] for call in single.calls] == ["POST"]

        with pytest.raises(requests.ConnectionError) as raised:
            client.send("get", "https://example.test/api")
        assert "SECRET-AT-TOKEN" not in str(raised.value)
        assert raised.value.__cause__ is None

    def test_install_cookies_uses_single_jar_and_rolls_back_on_rejection_or_outage(self) -> None:
        retrying = FakeSession(
            FakeResponse({"isLoggedIn": True}),
            FakeResponse({}, status_code=401),
            FakeResponse({}, status_code=503),
        )
        single = FakeSession()
        client = ParamountClient(retrying, single, app_secret=SECRET, log=FormattingLog())

        first = requests.cookies.RequestsCookieJar()
        first.set("CBS_COM", "good", domain=".paramountplus.com", path="/")
        assert client.install_cookies(first, status_url="https://www.paramountplus.com/status") is True
        assert retrying.cookies.get("CBS_COM") == "good"
        assert list(single.cookies) == []

        rejected = requests.cookies.RequestsCookieJar()
        rejected.set("CBS_COM", "bad", domain=".paramountplus.com", path="/")
        assert client.install_cookies(rejected, status_url="https://www.paramountplus.com/status") is False
        assert retrying.cookies.get("CBS_COM") == "good"

        outage = requests.cookies.RequestsCookieJar()
        outage.set("CBS_COM", "during-outage", domain=".paramountplus.com", path="/")
        with pytest.raises(ProviderUnavailableError, match="HTTP 503"):
            client.install_cookies(outage, status_url="https://www.paramountplus.com/status")
        assert retrying.cookies.get("CBS_COM") == "good"

    def test_check_login_status_raises_forbidden_on_403(self) -> None:
        retrying = FakeSession(FakeResponse({}, status_code=403))
        client = ParamountClient(retrying, FakeSession(), app_secret=SECRET, log=FormattingLog())
        with pytest.raises(LoginStatusForbiddenError, match="HTTP 403"):
            client.check_login_status("https://www.paramountplus.com/status")

    def test_probe_manifest_candidate_redacts_logs_on_success_and_error(self) -> None:
        log = FormattingLog()
        url = "https://user:pw@vod.pplus.paramount.tech/x/cenc_fmp4/stream.mpd?sig=SECRET"
        single = FakeSession(
            FakeResponse(status_code=200),
            requests.ConnectionError(f"boom {url}"),
        )
        client = ParamountClient(FakeSession(), single, app_secret=SECRET, log=log)

        assert client.probe_manifest_candidate(url) is True
        assert client.probe_manifest_candidate(url) is False
        combined = "\n".join(log.messages)
        assert "SECRET" not in combined
        assert "user:pw" not in combined
        assert "vod.pplus.paramount.tech" in combined
        assert "ConnectionError" in combined


def _passthrough_params(extra: object = None) -> dict[str, object]:
    return dict(extra) if isinstance(extra, dict) else {}


class TestCatalogueHelpers:
    def test_pure_extractors_cover_all_shapes(self) -> None:
        assert extract_show_id({"show": {"results": [{"type": "show", "show_id": "s1"}]}}) == "s1"
        assert extract_show_id({"cbsShowId": "s2"}) == "s2"
        assert extract_listed_seasons(
            {"available_video_seasons": {"itemList": [{"seasonNum": "2024A"}, {"seasonNum": 10}, {"seasonNum": 2}]}}
        ) == [
            "2",
            "10",
            "2024A",
        ]
        assert extract_section_ids(
            {"sectionIds": ["sec-1"], "videoSectionMetadata": [{"sectionId": "sec-1", "display_seasons": True}]}
        ) == (["sec-1"], True)
        assert extract_section_page(
            {"results": [{"sectionItems": {"itemList": [{"contentId": "a"}], "itemCount": 5}}]}
        ) == (
            [{"contentId": "a"}],
            5,
        )
        assert extract_section_page({"sectionItems": {"itemList": [{"contentId": "b"}], "itemCount": 1}}) == (
            [{"contentId": "b"}],
            1,
        )
        assert extract_section_page({"itemList": [{"contentId": "c"}], "itemCount": 1}) == ([{"contentId": "c"}], 1)
        assert extract_configs_from_menu(
            {
                "showMenu": [
                    {
                        "links": [
                            {"title": "Full Episodes", "videoConfigUniqueName": "EP"},
                            {"title": "Clips", "videoConfigUniqueName": "CL"},
                        ]
                    }
                ]
            },
            clips_mode=False,
        ) == ["EP"]
        seen: set[object] = set()
        kept = collect_unique_items(
            [
                {"contentId": "1", "fullEpisode": True, "seasonNum": 1},
                {"contentId": "1", "fullEpisode": True, "seasonNum": 1},
                {"contentId": "2", "fullEpisode": True, "seasonNum": 2},
            ],
            seen_ids=seen,
            clips_mode=False,
            allowed_seasons={"1"},
        )
        assert [item["contentId"] for item in kept] == ["1"]

    def test_fetch_menu_returns_explicit_outcome_without_side_channel_state(self) -> None:
        log = FormattingLog()
        session = FakeSession(
            FakeResponse({"showMenu": [{"links": []}]}),
            FakeResponse({"showMenu": []}),
            FakeResponse({}, status_code=503),
            requests.exceptions.RetryError(
                f"Max retries exceeded with url: {SECRET_URL} (Caused by ResponseError('too many 429 error responses'))"
            ),
        )
        ok = fetch_menu(session.get, _passthrough_params, "https://example.test/menu", log=log)
        assert ok == MenuResult(data={"showMenu": [{"links": []}]}, failure=None)

        empty = fetch_menu(session.get, _passthrough_params, "https://example.test/menu", log=log)
        assert empty == MenuResult(data=None, failure=None)

        outage = fetch_menu(session.get, _passthrough_params, "https://example.test/menu", log=log)
        assert outage == MenuResult(data=None, failure="HTTP 503")

        exhausted = fetch_menu(session.get, _passthrough_params, "https://example.test/menu", log=log)
        assert exhausted == MenuResult(data=None, failure="HTTP 429")
        assert all("SECRET-AT-TOKEN" not in line for line in log.messages)

    def test_fetch_section_items_returns_explicit_failed_flag_on_page_zero(self) -> None:
        log = FormattingLog()
        session = FakeSession(
            FakeResponse(status_code=500),
            FakeResponse({"itemList": [{"contentId": "a"}]}),
        )

        failed = fetch_section_items(
            session.get,
            _passthrough_params,
            base_url="https://example.test",
            device_type="androidphone",
            section_id="sec-1",
            rows=2,
            log=log,
        )
        assert failed == SectionResult(items=[], failed=True, failure="HTTP 500")

        ok = fetch_section_items(
            session.get,
            _passthrough_params,
            base_url="https://example.test",
            device_type="androidphone",
            section_id="sec-1",
            rows=2,
            log=log,
        )
        assert ok == SectionResult(items=[{"contentId": "a"}], failed=False)

    def test_fetch_from_configs_raises_partial_error_without_mutable_state(self) -> None:
        log = FormattingLog()
        session = FakeSession(
            FakeResponse({"success": True, "sectionIds": ["s1"], "videoSectionMetadata": []}),
            FakeResponse(
                {"itemList": [{"contentId": "a", "fullEpisode": True}, {"contentId": "b", "fullEpisode": True}]}
            ),
            FakeResponse(status_code=500),
        )

        with pytest.raises(PartialSectionError, match="page 1"):
            fetch_from_configs(
                session.get,
                _passthrough_params,
                base_url="https://example.test",
                device_type="androidphone",
                show_id="show-1",
                configs=["cfg"],
                seasons=["all"],
                rows=2,
                clips_mode=False,
                log=log,
            )

    def test_null_section_ids_falls_back_to_results(self) -> None:
        assert extract_section_ids(
            {
                "sectionIds": None,
                "results": [{"id": "sec-fallback"}],
                "videoSectionMetadata": [{"sectionId": "sec-fallback", "display_seasons": True}],
            }
        ) == (["sec-fallback"], True)

    def test_null_config_results_and_metadata_return_clean_empty_values(self) -> None:
        assert extract_section_ids({"sectionIds": None, "results": None, "videoSectionMetadata": None}) == ([], False)
        assert extract_section_ids({"sectionIds": ["sec-1"], "results": None, "videoSectionMetadata": None}) == (
            ["sec-1"],
            False,
        )
        assert extract_section_ids({"sectionIds": ["sec-1"], "videoSectionMetadata": {}}) == (["sec-1"], False)

    def test_malformed_fallback_results_does_not_suppress_partial_section_error(self) -> None:
        with pytest.raises(TypeError):
            extract_section_ids({"sectionIds": [], "results": False})
        with pytest.raises(TypeError):
            extract_section_ids({"sectionIds": False})
        with pytest.raises(TypeError):
            extract_section_ids({"sectionIds": ["s1"], "videoSectionMetadata": False})

        log = FormattingLog()
        session = FakeSession(
            FakeResponse({"success": True, "sectionIds": ["s1"], "videoSectionMetadata": []}),
            FakeResponse(
                {"itemList": [{"contentId": "a", "fullEpisode": True}, {"contentId": "b", "fullEpisode": True}]}
            ),
            FakeResponse(status_code=500),
            FakeResponse({"success": True, "sectionIds": [], "results": False}),
        )

        with pytest.raises(PartialSectionError, match="page 1"):
            fetch_from_configs(
                session.get,
                _passthrough_params,
                base_url="https://example.test",
                device_type="androidphone",
                show_id="show-1",
                configs=["cfg-1", "cfg-2"],
                seasons=["all"],
                rows=2,
                clips_mode=False,
                log=log,
            )

    def test_null_results_wrapper_falls_through_to_populated_section_items(self) -> None:
        assert extract_section_page(
            {"results": None, "sectionItems": {"itemList": [{"contentId": "a"}], "itemCount": 1}}
        ) == ([{"contentId": "a"}], 1)
        assert extract_section_page(
            {"results": None, "sectionItems": {"itemList": [{"contentId": "a"}]}, "itemCount": 1}
        ) == ([{"contentId": "a"}], 1)
        assert extract_section_page({"results": None, "itemList": [{"contentId": "b"}], "itemCount": 1}) == (
            [{"contentId": "b"}],
            1,
        )

    def test_null_nested_section_response_shapes_return_empty_page(self) -> None:
        assert extract_section_page({"results": None}) == ([], None)
        assert extract_section_page({"results": [{"sectionItems": None}]}) == ([], 0)
        assert extract_section_page({"results": [{"sectionItems": {"itemList": None, "itemCount": 0}}]}) == ([], 0)
        assert extract_section_page({"sectionItems": None}) == ([], None)
        assert extract_section_page({"sectionItems": {"itemList": None, "itemCount": 0}}) == ([], 0)

    def test_null_top_level_item_list_ends_pagination_cleanly(self) -> None:
        assert extract_section_page({"itemList": None}) == ([], None)
        log = FormattingLog()
        session = FakeSession(
            FakeResponse({"itemList": [{"contentId": "a"}, {"contentId": "b"}]}),
            FakeResponse({"itemList": None}),
        )
        result = fetch_section_items(
            session.get,
            _passthrough_params,
            base_url="https://example.test",
            device_type="androidphone",
            section_id="sec-1",
            rows=2,
            log=log,
        )
        assert result == SectionResult(items=[{"contentId": "a"}, {"contentId": "b"}], failed=False)


class TestStrictManifestUrlValidation:
    """Kody #515 follow-up: streamingUrl must pass parse_secure_url before any probe or fetch."""

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://vod.example.com/x/cenc_precon_fmp4/stream.mpd?sig=SECRET",
            "https://user:SECRET@vod.example.com/x/cenc_precon_fmp4/stream.mpd?sig=SECRET",
            "https://vod.example.com\\evil.test/x/cenc_precon_fmp4/stream.mpd?sig=SECRET",
            "https://vod.example.com/x/cenc_precon_fmp4/stream.mpd\n?sig=SECRET",
            " https://vod.example.com/x/cenc_precon_fmp4/stream.mpd?sig=SECRET",
            "https:///x/cenc_precon_fmp4/stream.mpd?sig=SECRET",
            "https://vod.example.com:bad/x/cenc_precon_fmp4/stream.mpd?sig=SECRET",
        ],
        ids=["http", "userinfo", "backslash", "control-char", "whitespace", "empty-host", "bad-port"],
    )
    def test_unsafe_streaming_url_fails_before_probe_or_manifest_fetch(self, bad_url: str) -> None:
        service = object.__new__(PMTP)
        service.log = FormattingLog()
        service.session = None
        single = Mock()
        service.client = single
        service._api = ParamountClient(service.session, single, app_secret=SECRET, log=service.log)
        title = SimpleNamespace(name="Episode", data={"streamingUrl": bad_url}, language="en")

        with patch("downstream.services.PMTP.DASH") as mock_dash, patch("downstream.services.PMTP.HLS") as mock_hls:
            with pytest.raises(EnvironmentError, match="Manifest URL is malformed") as exc_info:
                service.get_tracks(title)

        assert exc_info.value.__context__ is None
        formatted = "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in formatted
        single.get.assert_not_called()
        mock_dash.from_url.assert_not_called()
        mock_hls.from_url.assert_not_called()


def test_check_login_status_ignores_non_dict_cbs_package_info() -> None:
    session = FakeSession(FakeResponse({"isLoggedIn": True, "maskedEmail": "a@b.c", "cbsPackageInfo": ["not-a-dict"]}))
    client = ParamountClient(session, FakeSession(), app_secret=SECRET, log=FormattingLog())

    assert client.check_login_status("https://example.test/status") is True


def test_extract_section_page_rejects_bool_item_count() -> None:
    items, total = extract_section_page({"itemList": [{"contentId": "1"}], "itemCount": True})
    assert items == [{"contentId": "1"}]
    assert total is None
