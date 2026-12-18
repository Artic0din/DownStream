"""Unit tests for pure JSON, HTTPS URL, and JWT validation helpers in payloads.py."""

from __future__ import annotations

import base64
import json
import math
import traceback
from types import SimpleNamespace

import pytest

from downstream.services._common.payloads import (
    PayloadValidator,
    decode_jwt_claims,
    jwt_expiry,
    optional_https_url,
    optional_int,
    optional_string,
    parse_secure_url,
    service_default,
    with_artwork,
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _make_jwt(payload: object, *, header: str = "eyJhbGciOiJub25lIn0", sig: str = "sig") -> str:
    encoded = _b64url(json.dumps(payload).encode("utf-8"))
    return f"{header}.{encoded}.{sig}"


class TestJsonGuards:
    def test_object_list_string_and_optional_helpers(self) -> None:
        v = PayloadValidator("Example")

        assert v.object({"a": 1}, "payload") == {"a": 1}
        assert v.optional_object(None, "payload") == {}
        assert v.optional_object({"a": 1}, "payload") == {"a": 1}
        assert v.list([1, 2], "items") == [1, 2]
        assert v.string("ok", "token") == "ok"
        assert optional_string("ok") == "ok"
        assert optional_string("") is None
        assert optional_string(123) is None

        with pytest.raises(ValueError, match="^Example returned invalid payload$"):
            v.object(["not", "a", "dict"], "payload")
        with pytest.raises(ValueError, match="^Example returned invalid payload$"):
            v.object({1: "non-string-key"}, "payload")
        with pytest.raises(ValueError, match="^Example returned invalid payload$"):
            v.optional_object("bad", "payload")
        with pytest.raises(ValueError, match="^Example returned invalid items$"):
            v.list({"a": 1}, "items")
        with pytest.raises(ValueError, match="^Example returned invalid token$"):
            v.string("", "token")
        with pytest.raises(ValueError, match="^Example returned invalid token$"):
            v.string(None, "token")

    @pytest.mark.parametrize(
        ("value", "kwargs", "expected"),
        [
            (0, {}, 0),
            (-5, {}, -5),
            (42, {"minimum": 1}, 42),
            ("42", {"allow_str": True}, 42),
            ("0", {"allow_str": True, "minimum": 0}, 0),
            (7.0, {"allow_whole_float": True}, 7),
            (1.0, {"allow_whole_float": True, "minimum": 1}, 1),
        ],
    )
    def test_optional_int_and_integer_accept_valid_inputs(
        self, value: object, kwargs: dict[str, object], expected: int
    ) -> None:
        v = PayloadValidator("Example")
        assert optional_int(value, **kwargs) == expected  # type: ignore[arg-type]
        assert v.integer(value, "count", **kwargs) == expected  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("value", "kwargs"),
        [
            (True, {}),
            (False, {}),
            (True, {"allow_str": True, "allow_whole_float": True}),
            (1.0, {}),
            (1.5, {"allow_whole_float": True}),
            (math.nan, {"allow_whole_float": True}),
            (math.inf, {"allow_whole_float": True}),
            (-math.inf, {"allow_whole_float": True}),
            ("42", {}),
            ("-1", {"allow_str": True}),
            ("", {"allow_str": True}),
            (" 42 ", {"allow_str": True}),
            ("٢", {"allow_str": True}),
            ("²", {"allow_str": True}),
            ("9" * 5000, {"allow_str": True}),
            (0, {"minimum": 1}),
            (-1, {"minimum": 0}),
            ("0", {"allow_str": True, "minimum": 1}),
            (None, {}),
        ],
    )
    def test_optional_int_and_integer_reject_invalid_inputs(self, value: object, kwargs: dict[str, object]) -> None:
        v = PayloadValidator("Example")
        assert optional_int(value, **kwargs) is None  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="^Example returned invalid count$"):
            v.integer(value, "count", **kwargs)  # type: ignore[arg-type]

    def test_positive_int_enforces_minimum_one(self) -> None:
        v = PayloadValidator("Example")
        assert v.positive_int(1, "interval") == 1
        assert v.positive_int("5", "interval", allow_str=True) == 5
        assert v.positive_int(3.0, "interval", allow_whole_float=True) == 3

        for bad in (0, -1, True, False, "0", 0.0, 1.5, math.inf):
            with pytest.raises(ValueError, match="^Example returned invalid interval$"):
                v.positive_int(bad, "interval", allow_str=True, allow_whole_float=True)


class TestSecureUrls:
    def test_accepts_valid_https_and_constrained_urls(self) -> None:
        v = PayloadValidator("Example")

        assert v.https_url("https://cdn.example.com/path?sig=1", "manifest") == "https://cdn.example.com/path?sig=1"
        assert (
            v.https_url("https://API.EXAMPLE.COM/v1", "api", hosts=("api.example.com",)) == "https://API.EXAMPLE.COM/v1"
        )
        assert (
            v.https_url("https://sub.example.com/v1", "api", domains=("example.com",)) == "https://sub.example.com/v1"
        )
        assert v.https_url("https://example.com/v1", "api", domains=("example.com",)) == "https://example.com/v1"
        assert v.https_url("https://wv.keyos.com/lic", "licence", domains=(".keyos.com",)) == "https://wv.keyos.com/lic"
        assert (
            v.https_url("wss://socket.bamgrid.com/ws", "socket", scheme="wss", domains=("bamgrid.com",))
            == "wss://socket.bamgrid.com/ws"
        )
        assert (
            v.https_url("https://10.com.au/pair", "pair", hosts=("10.com.au",), allow_query=False, allow_fragment=False)
            == "https://10.com.au/pair"
        )

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "http://example.com/path",
            "https:///no-host",
            "https://",
            "https://user@example.com/path",
            "https://:pass@example.com/path",
            "https://user:pass@example.com/path",
            "https://@example.com/path",
            "https://evil.com\\@example.com/path",
            "https://example.com/path with space",
            "https://example.com/\tpath",
            "https://example.com/\npath",
            "https://example.com/\x00path",
            "https://example.com:notaport/path",
            "https://example.com:99999/path",
            "https://[invalid-ipv6/path",
        ],
    )
    def test_rejects_unsafe_and_malformed_urls(self, bad_url: str) -> None:
        assert parse_secure_url(bad_url) is None

    def test_domain_and_host_allowlists_prevent_bypass(self) -> None:
        assert parse_secure_url("https://keyos.com/lic", domains=(".keyos.com",)) is None
        assert parse_secure_url("https://evilkeyos.com/lic", domains=(".keyos.com",)) is None
        assert parse_secure_url("https://a..keyos.com/lic", domains=(".keyos.com",)) is None
        assert parse_secure_url("https://.keyos.com/lic", domains=(".keyos.com",)) is None

        assert parse_secure_url("https://evildisneyplus.com/x", domains=("disneyplus.com",)) is None
        assert parse_secure_url("https://bad_label.disneyplus.com/x", domains=("disneyplus.com",)) is None
        assert parse_secure_url("https://a..disneyplus.com/x", domains=("disneyplus.com",)) is None

        assert parse_secure_url("https://example.com:8443/x", allow_port=False) is None
        assert parse_secure_url("https://example.com/x?a=1", allow_query=False) is None
        assert parse_secure_url("https://example.com/x#frag", allow_fragment=False) is None

    def test_malformed_url_error_does_not_chain_raw_url_in_traceback(self) -> None:
        v = PayloadValidator("Example")
        secret_url = "https://secret-user:secret-pass@example.com:notaport/manifest?token=SECRET_TOKEN"
        with pytest.raises(ValueError, match="^Example manifest URL must use HTTPS$") as exc_info:
            v.https_url(secret_url, "manifest")

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        rendered = "".join(traceback.format_exception(exc_info.value))
        assert "SECRET_TOKEN" not in rendered
        assert "secret-pass" not in rendered

    def test_https_url_error_wording_defaults_and_custom_message(self) -> None:
        v = PayloadValidator("Example")

        with pytest.raises(ValueError, match="^Example returned invalid manifest URL$"):
            v.https_url(None, "manifest")
        with pytest.raises(ValueError, match="^Example manifest URL must use HTTPS$"):
            v.https_url("http://example.com/m.mpd", "manifest")
        with pytest.raises(ValueError, match="^Example licence URL must use HTTPS$"):
            v.https_url("https://evil.example/lic", "licence", domains=("trusted.example",))
        with pytest.raises(ValueError, match="^Custom URL error$"):
            v.https_url("http://evil.example/lic", "licence", message="Custom URL error")

    def test_optional_https_url_and_with_artwork_validate_and_strip_unsafe_urls(self) -> None:
        valid_cover = "https://cdn.example.com/poster.jpg"
        valid_series = "https://cdn.example.com/series.jpg"

        assert optional_https_url(valid_cover) == valid_cover
        assert optional_https_url("http://cdn.example.com/poster.jpg") is None
        assert optional_https_url("https://user@cdn.example.com/poster.jpg") is None
        assert optional_https_url("https://cdn.example.com/a b.jpg") is None
        assert optional_https_url(None) is None
        assert optional_https_url(123) is None

        source: dict[str, object] = {"id": "1234", "cover_url": "http://insecure.example/x.jpg"}
        built = with_artwork(source, cover_url=valid_cover, series_cover_url=valid_series)
        assert built == {"id": "1234", "cover_url": valid_cover, "series_cover_url": valid_series}
        assert source["cover_url"] == "http://insecure.example/x.jpg"

        stripped = with_artwork(source, cover_url="http://bad.example/a.jpg", series_cover_url="javascript:alert(1)")
        assert stripped == {"id": "1234"}
        assert with_artwork(None, cover_url=valid_cover) == {"cover_url": valid_cover}
        assert with_artwork(None) == {}


_VALID_EXP_B64 = _b64url(b'{"exp": 123}')
_BAD_UTF8_B64 = _b64url(b"\xff\xfe\xfd")
_LIST_B64 = _b64url(b"[1, 2, 3]")
_STR_B64 = _b64url(b'"just-a-string"')
_NULL_B64 = _b64url(b"null")
_DEEP_JSON_B64 = _b64url(b"[" * 2000 + b"]" * 2000)


class TestJwtParsing:
    def test_decode_jwt_claims_and_expiry_happy_paths(self) -> None:
        v = PayloadValidator("Example")
        token = _make_jwt({"sub": "user-1", "exp": 2_000_000_000})
        alg_none = _make_jwt({"exp": 123.5}, sig="")
        padded_payload = base64.urlsafe_b64encode(b'{"exp":12}').decode("ascii")
        assert padded_payload.endswith("==")
        padded_token = f"header.{padded_payload}.sig"

        assert decode_jwt_claims(token) == {"sub": "user-1", "exp": 2_000_000_000}
        assert v.jwt_claims(token, "session token") == {"sub": "user-1", "exp": 2_000_000_000}
        assert jwt_expiry(token) == 2_000_000_000.0
        assert jwt_expiry(alg_none) == 123.5
        assert decode_jwt_claims(padded_token) == {"exp": 12}
        assert jwt_expiry(padded_token) == 12.0

    @pytest.mark.parametrize(
        "bad_token",
        [
            None,
            123,
            "",
            "only-one-part",
            f"header.{_VALID_EXP_B64}",
            f"header.{_VALID_EXP_B64}.sig.extra",
            f".{_VALID_EXP_B64}.sig",
            "header..sig",
            "header.====.sig",
            "header.not valid b64!.sig",
            f"header.{_BAD_UTF8_B64}.sig",
            f"header.{_LIST_B64}.sig",
            f"header.{_STR_B64}.sig",
            f"header.{_NULL_B64}.sig",
            f"header.{_DEEP_JSON_B64}.sig",
        ],
    )
    def test_decode_jwt_claims_rejects_malformed_tokens(self, bad_token: object) -> None:
        v = PayloadValidator("Example")
        assert decode_jwt_claims(bad_token) is None
        assert jwt_expiry(bad_token) is None
        with pytest.raises(ValueError, match="^Example returned invalid session token$") as exc_info:
            v.jwt_claims(bad_token, "session token")
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        "raw_payload",
        [
            b"{}",
            b'{"exp": true}',
            b'{"exp": false}',
            b'{"exp": "2000000000"}',
            b'{"exp": NaN}',
            b'{"exp": Infinity}',
            b'{"exp": -Infinity}',
            json.dumps({"exp": 10**400}).encode("ascii"),
        ],
    )
    def test_jwt_expiry_rejects_non_finite_bool_and_overflow_values(self, raw_payload: bytes) -> None:
        token = f"header.{_b64url(raw_payload)}.sig"
        assert jwt_expiry(token) is None

    def test_jwt_claims_custom_message_and_no_token_leak(self) -> None:
        v = PayloadValidator("Hayu")
        bad = "header.SECRET_PAYLOAD_GARBAGE!.sig"
        with pytest.raises(ValueError, match="^Hayu returned an unreadable Gigya JWT$") as exc_info:
            v.jwt_claims(bad, "Gigya JWT", message="Hayu returned an unreadable Gigya JWT")
        rendered = "".join(traceback.format_exception(exc_info.value))
        assert "SECRET_PAYLOAD_GARBAGE" not in rendered


class TestMakeSearchResult:
    def test_make_search_result_passes_validated_image_when_supported(self) -> None:
        from downstream.downloader.core.search_result import SearchResult

        from downstream.services._common.payloads import make_search_result

        result = make_search_result(
            SearchResult,
            id_="123",
            title="Show",
            description="Desc",
            label="Series",
            url="https://example.test/show/123",
            image="https://cdn.example.test/poster.jpg",
        )
        assert result.image == "https://cdn.example.test/poster.jpg"

        invalid = make_search_result(
            SearchResult,
            id_="123",
            title="Show",
            image="http://insecure.example.test/poster.jpg",
        )
        assert invalid.image is None

    def test_make_search_result_omits_image_on_legacy_search_result_without_image_param(self) -> None:
        from downstream.services._common.payloads import make_search_result

        class LegacySearchResult:
            def __init__(
                self,
                id_: str | int,
                title: str,
                description: str | None = None,
                label: str | None = None,
                url: str | None = None,
            ) -> None:
                self.id = id_
                self.title = title
                self.description = description
                self.label = label
                self.url = url

        result = make_search_result(
            LegacySearchResult,
            id_="abc",
            title="Legacy Show",
            description="Desc",
            label="Show",
            url="https://example.test/show/abc",
            image="https://cdn.example.test/poster.jpg",
        )
        assert result.id == "abc"
        assert result.title == "Legacy Show"
        assert not hasattr(result, "image")

    def test_make_search_result_forwards_entitlement_and_channel_when_supported(self) -> None:
        from downstream.downloader.core.search_result import SearchResult

        from downstream.services._common.payloads import make_search_result

        result = make_search_result(
            SearchResult,
            id_="123",
            title="Show",
            entitlement="Available",
            channel="Paramount+",
            catalog=" itunes ",
        )
        assert result.entitlement == "Available"
        assert result.channel == "Paramount+"
        assert result.catalog == "itunes"

        blank = make_search_result(
            SearchResult,
            id_="123",
            title="Show",
            entitlement="   ",
            channel=123,
            catalog="   ",
        )
        assert blank.entitlement is None
        assert blank.channel is None
        assert blank.catalog is None

    def test_make_search_result_omits_entitlement_and_channel_on_legacy_stub(self) -> None:
        from downstream.services._common.payloads import make_search_result

        class ImageOnlySearchResult:
            def __init__(
                self,
                id_: str | int,
                title: str,
                description: str | None = None,
                label: str | None = None,
                url: str | None = None,
                image: str | None = None,
            ) -> None:
                self.id = id_
                self.title = title
                self.description = description
                self.label = label
                self.url = url
                self.image = image

        result = make_search_result(
            ImageOnlySearchResult,
            id_="abc",
            title="Legacy Show",
            image="https://cdn.example.test/poster.jpg",
            entitlement="Available",
            channel="Paramount+",
            catalog=" itunes ",
        )
        assert result.image == "https://cdn.example.test/poster.jpg"
        assert not hasattr(result, "entitlement")
        assert not hasattr(result, "channel")
        assert not hasattr(result, "catalog")


class TestServiceDefault:
    """DownStream #49 per-service default_language/default_country, safe on pre-#49 runtimes."""

    def test_service_attribute_wins_over_config(self) -> None:
        service = SimpleNamespace(default_language="de", config={"default_language": "en-AU"})
        assert service_default(service, "default_language") == "de"

    def test_config_value_is_used_when_the_runtime_has_no_attribute(self) -> None:
        service = SimpleNamespace(config={"default_country": "GB"})
        assert service_default(service, "default_country") == "GB"

    @pytest.mark.parametrize("value", [None, "", "   ", 3, ["en"]])
    def test_blank_or_non_string_values_are_unset(self, value: object) -> None:
        service = SimpleNamespace(default_language=value, config={"default_language": value})
        assert service_default(service, "default_language") is None

    def test_blank_attribute_falls_back_to_config(self) -> None:
        service = SimpleNamespace(default_language="  ", config={"default_language": " en-GB "})
        assert service_default(service, "default_language") == "en-GB"

    @pytest.mark.parametrize("service", [object(), SimpleNamespace(config=None), SimpleNamespace(config="bad")])
    def test_missing_attribute_and_config_never_raise(self, service: object) -> None:
        assert service_default(service, "default_language") is None


class TestCookieHelpers:
    def test_cookie_value_filters_by_domain_and_expiry(self) -> None:
        from requests.cookies import RequestsCookieJar, create_cookie

        from downstream.services._common.payloads import cookie_dict, cookie_value

        jar = RequestsCookieJar()
        jar.set_cookie(create_cookie("st", "wrong-host", domain=".evil.example"))
        jar.set_cookie(create_cookie("st", "expired", domain=".hbomax.com", expires=1))
        jar.set_cookie(create_cookie("st", "valid", domain=".api.hbomax.com", expires=4_102_444_800))
        jar.set_cookie(create_cookie("gmid", "wrong-sub", domain=".notidp.hayu.com"))
        jar.set_cookie(create_cookie("gmid", "right-host", domain=".idp.hayu.com"))

        assert cookie_value(jar, "st", domains=("hbomax.com",)) == "valid"
        assert cookie_value(jar, "st", domains=("max.com",)) is None
        assert cookie_value(jar, "gmid", exact_hosts=("idp.hayu.com",)) == "right-host"
        assert cookie_dict(jar, domains=("hbomax.com",)) == {"st": "valid"}

    @pytest.mark.parametrize("bad", ["", ".", "..", "../etc", "a/b", "a\\b", "a?b=1", "a#frag", "a b", "a%2fb"])
    def test_path_segment_rejects_traversal_and_url_metacharacters(self, bad: str) -> None:
        with pytest.raises(ValueError, match="Example returned invalid video ID"):
            PayloadValidator("Example").path_segment(bad, "video ID")

    @pytest.mark.parametrize("good", ["season-1", "2488267", "2496193091620D", "paired_device.1"])
    def test_path_segment_accepts_safe_identifiers(self, good: str) -> None:
        assert PayloadValidator("Example").path_segment(good, "video ID") == good


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"access": "granted"}, {}),
        ({"paid": False}, {}),
        ({"access": "denied"}, {"availability": {"access": "denied"}}),
        ({"paid": True}, {"availability": {"paid": True}}),
        ({"access": "unknown"}, {"availability": {"access": "unknown"}}),
    ],
)
def test_catalogue_artwork_cannot_grant_episode_access(raw, expected):
    assert with_artwork({"availability": raw}) == expected
