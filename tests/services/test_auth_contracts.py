import logging
from base64 import urlsafe_b64encode
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple, Never, Protocol
from unittest.mock import Mock

import click
import pytest
import requests
import yaml
from requests.cookies import RequestsCookieJar
from downstream.downloader.core.api.errors import APIErrorCode, categorize_exception
from downstream.downloader.core.api.handlers import instantiate_service, serialize_approval
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, InputBridge, NoUserBridge
from downstream.downloader.core.authentication import AuthenticationObservation
from downstream.downloader.core.config import config
from downstream.downloader.core.credential import Credential
from downstream.downloader.core.service import AUTH_ONLY_TITLE, Service

ROOT = Path(__file__).resolve().parents[2] / "downstream" / "services"


class AuthContract(NamedTuple):
    methods: tuple[str, ...]
    anonymous_search: bool
    approval_url: str | None
    expiry_source: str | None


CONTRACTS = {
    "AMZN": AuthContract(("pairing", "cookies"), False, "https://www.amazon.com/code", "relative"),
    "ATVP": AuthContract(("cookies",), False, None, None),
    "AUBC": AuthContract(("pairing",), True, "https://abc.net.au/linktv", "absolute"),
    "BINGE": AuthContract(("pairing",), True, "https://binge.com.au/signin/device/public-session", None),
    "DSNP": AuthContract(("pairing", "credentials"), False, "https://www.disneyplus.com/begin", "relative"),
    "HAYU": AuthContract(("pairing", "cookies"), True, "https://www.hayu.com/pair", None),
    "HMAX": AuthContract(("pairing", "cookies"), False, "https://www.hbomax.com/signin", None),
    "NF": AuthContract(("cookies", "credentials"), False, None, None),
    "NINE": AuthContract(("pairing",), True, "https://www.9now.com.au/activate", "relative"),
    "PMTP": AuthContract(("pairing", "cookies"), False, "https://www.paramountplus.com/activate/androidtv", "relative"),
    "SBS": AuthContract(("pairing",), False, "https://sbs.com.au/connect", "relative"),
    "SEVEN": AuthContract(("pairing", "cookies"), True, "https://7plus.com.au/connect", "relative"),
    "STAN": AuthContract(("pairing", "cookies"), False, "https://stan.com.au/activate", None),
    "TEN": AuthContract(("pairing",), True, "https://10.com.au/activate", "epoch"),
}


class Construct(Protocol):
    def __call__(self, tag: str, *, auth_only: bool = True) -> Any: ...


def test_inventory_covers_installed_adapters() -> None:
    assert {path.parent.name for path in ROOT.glob("*/__init__.py") if path.parent.name.isupper()} == set(CONTRACTS)


@pytest.fixture
def construct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider_requests: list[str]) -> Iterator[Construct]:
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(Service, "get_session", staticmethod(requests.Session))

    def build(tag: str, *, auth_only: bool = True) -> Any:
        options = yaml.safe_load((ROOT / tag / "config.yaml").read_text())
        options.update(session_file=str(tmp_path / "session.json"))
        if tag == "AUBC":
            options["profile_api_key"] = "synthetic"
        if tag == "SBS":
            options["auth_api_key"] = "synthetic"
        if tag == "SEVEN":
            options["api_key"] = "synthetic"
        service_type = getattr(import_module(f"downstream.services.{tag}"), tag)
        if auth_only:

            def unexpected_catalogue(*args: object, **kwargs: object) -> Never:
                pytest.fail("auth-only session accessed the catalogue")

            monkeypatch.setattr(service_type, "search", unexpected_catalogue)
            monkeypatch.setattr(service_type, "get_titles", unexpected_catalogue)
        ctx = click.Context(click.Command("dl"), obj=SimpleNamespace(config=options, cdm=None))
        ctx.params.update(auth_only=auth_only, no_proxy=True, profile="contract")
        service = instantiate_service(ctx, service_type, "sample query", {})
        service._input_bridge = InputBridge()
        return service

    yield build
    assert provider_requests == []


@pytest.mark.parametrize("tag", CONTRACTS)
def test_title_free_construction(tag: str, construct: Construct) -> None:
    service_type = getattr(import_module(f"downstream.services.{tag}"), tag)
    contract = CONTRACTS[tag]
    assert service_type.AUTH_METHODS == contract.methods
    assert service_type.ANONYMOUS_SEARCH is contract.anonymous_search
    service = construct(tag)
    assert AUTH_ONLY_TITLE == ""
    assert service.ctx.params["title"] == AUTH_ONLY_TITLE


def prepare_disney(service: Service, auth: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_build_auth", lambda: auth)
    monkeypatch.setattr(auth, "_web_client", lambda: ("synthetic", "private-client"))
    monkeypatch.setattr(auth, "_graphql_response", lambda *_: ({}, "AU"))
    monkeypatch.setattr(auth, "_access_token", lambda _: "private-access")


class LoginDispatched(Exception):
    pass


class ApprovalObserved(Exception):
    pass


def fake_pairing(url: str, expires_at: datetime | None, epoch: int) -> SimpleNamespace:
    code = "PUBLIC42"
    ttl = 173
    return SimpleNamespace(
        start=lambda: None,
        poll=Mock(),
        close=lambda: None,
        approval_url=url,
        verification_uri=url,
        user_code=code,
        code=code,
        pin=code,
        expires_in=ttl,
        remaining=lambda: ttl,
        expires_at=expires_at,
        expiry=epoch,
        interval=1,
        device_id="private-device",
        device_code="private-device-code",
        private_code="private-amazon",
        _device_id="private-device",
        _device_identifier="private-ten",
        id="private-socket",
        verification="private-verification",
        challengeCode="private-challenge",
        guest_token="private-guest",
        token="private-token",
        _device_token="private-device-token",
        _poll_url="private-poll",
        did="private-did",
    )


def install_pairing(tag: str, service: Any, pairing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    if tag == "DSNP":
        auth = service._build_auth()
        monkeypatch.setattr(auth, "_bamsdk_config", lambda: {})
        monkeypatch.setattr(
            auth,
            "_graphql",
            lambda *_: {
                "data": {"requestLicensePlate": {"licensePlate": pairing.code, "expiresInSeconds": pairing.expires_in}}
            },
        )
        monkeypatch.setattr(auth, "_pairing_client", lambda *_: pairing)
        prepare_disney(service, auth, monkeypatch)
    elif tag == "STAN":
        monkeypatch.setitem(service._auth.pair_interactively.__globals__, "DevicePairing", lambda *_: pairing)
        monkeypatch.setattr(service, "_load_endpoints", lambda: None)
        monkeypatch.setattr(service, "_endpoint", lambda *_: "https://example.invalid")
    elif tag in {"AUBC", "BINGE", "NINE", "PMTP"}:
        monkeypatch.setattr(service, "_device_pairing", lambda *_: pairing)
    elif tag == "SEVEN":
        monkeypatch.setattr("downstream.services.SEVEN.DevicePairing.start", lambda *_: pairing)
    else:
        monkeypatch.setattr(f"downstream.services.{tag}.DevicePairing", lambda *args, **kwargs: pairing)


@pytest.mark.parametrize("pairing_clock", ["downstream.services.DSNP.auth"], indirect=True)
@pytest.mark.parametrize("tag", [tag for tag, contract in CONTRACTS.items() if contract.approval_url])
def test_pairing_delivers_public_notice(
    tag: str,
    construct: Construct,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pairing_clock: datetime,
) -> None:
    service = construct(tag)
    contract = CONTRACTS[tag]
    url = contract.approval_url
    assert url is not None
    epoch = int(pairing_clock.timestamp()) + 173
    expiries = {
        "relative": pairing_clock + timedelta(seconds=173),
        "absolute": datetime(2035, 1, 2, 3, 4, 5, tzinfo=UTC),
        "epoch": datetime.fromtimestamp(epoch, UTC),
    }
    expected = expiries[contract.expiry_source] if contract.expiry_source is not None else None
    pairing = fake_pairing(url, expected, epoch)
    bridge: InputBridge = service._input_bridge
    wait = service.wait_for_approval

    def poll() -> Never:
        notice = bridge.get_pending_approval()
        assert notice is not None
        payload = serialize_approval(notice)
        assert payload is not None
        assert url in payload["message"] and pairing.code in payload["message"]
        assert "private-" not in str(payload)
        assert (payload.get("url"), payload.get("code")) == (url, pairing.code)
        assert payload.get("expires_at") == (expected.isoformat().replace("+00:00", "Z") if expected else None)
        raise ApprovalObserved

    def inspect_wait(message: str, check: Callable[[], object], *args: object, **kwargs: object) -> object:
        assert kwargs.get("expires_at") == expected
        return wait(message, poll, *args, **kwargs)

    monkeypatch.setattr(service, "wait_for_approval", inspect_wait)
    install_pairing(tag, service, pairing, monkeypatch)
    with caplog.at_level(logging.DEBUG), pytest.raises(ApprovalObserved):
        service.authenticate()
    assert "Waiting for device approval" in caplog.text
    assert pairing.code not in caplog.text
    assert "private-" not in caplog.text
    assert bridge.get_pending_approval() is None


def configure_cookie_jar(tag: str, service: Any, jar: RequestsCookieJar) -> str:
    if tag == "AMZN":
        jar.set("at-main", "synthetic", domain=".primevideo.com")
        boundary = "_configure_account"
    elif tag == "ATVP":
        jar.set("itua", "AU", domain=".apple.com")
        jar.set("media-user-token", "synthetic", domain=".apple.com")
        boundary = "_load_web_config"
    elif tag == "HAYU":
        jar.set("glt_" + service.config["gigya"]["site_id"], "synthetic", domain=".hayu.com")
        jar.set("gmid", "synthetic", domain="idp.hayu.com")
        boundary = "mpx_token"
    elif tag == "HMAX":
        jar.set("st", "synthetic", domain=".max.com")
        boundary = "_install_authentication"
    elif tag == "PMTP":
        jar.set("CBS_COM", "synthetic", domain=".paramountplus.com")
        boundary = "_install_retained_cookie_fallback"
    elif tag == "SEVEN":
        jar.set("glt_test", "synthetic", domain=".7plus.com.au")
        boundary = "_refresh_auth_token"
    else:
        payload = urlsafe_b64encode(b'{"exp":4102444800}').decode().rstrip("=")
        jar.set("streamco_token", f"x.{payload}.x", domain=".stan.com.au")
        boundary = "authenticate_cookies"
    return boundary


@pytest.mark.parametrize("tag", [tag for tag, contract in CONTRACTS.items() if "cookies" in contract.methods])
def test_cookie_dispatch_without_title(tag: str, construct: Construct, monkeypatch: pytest.MonkeyPatch) -> None:
    service = construct(tag)
    service._input_bridge = NoUserBridge()
    events: list[AuthenticationObservation] = []
    monkeypatch.setattr(service, "observe_authentication", events.append)
    jar = RequestsCookieJar()
    if tag in {"HAYU", "SEVEN"}:
        service._sessions.write({"device_id": "previous"})
        rejected = import_module(f"downstream.services.{tag}").PairingDeniedError("synthetic rejection")
        monkeypatch.setattr(service, "_authenticate_paired", Mock(side_effect=rejected))
    if tag == "STAN":
        monkeypatch.setattr(
            service._auth,
            "_session_state_under_lock",
            lambda: nullcontext((None, {"deviceID": "previous"}, True, False)),
        )
        monkeypatch.setattr(service._auth, "adopt_or_renew_paired_session", lambda *args, **kwargs: False)
    if tag == "NF":
        for name in ("NetflixId", "SecureNetflixId"):
            jar.set(name, "synthetic", domain=".netflix.com")
        credential = Credential("sample@example.test", "synthetic")
        service.ctx.obj.cdm = object()
        monkeypatch.setattr("downstream.services.NF.is_widevine_cdm", lambda candidate: candidate is service.cdm)
        monkeypatch.setattr(service, "get_widevine_service_certificate", lambda: b"synthetic")
        playback = Mock()
        monkeypatch.setattr("downstream.services.NF.WebPlayback.create", playback)
        service.authenticate(cookies=jar, credential=credential)
        playback.assert_called_once()
        assert service._fallback_credential is credential
        return
    boundary = configure_cookie_jar(tag, service, jar)
    login = Mock(return_value=True)
    monkeypatch.setattr(service._auth if tag == "STAN" else service, boundary, login)
    service.authenticate(cookies=jar)
    login.assert_called_once()
    if CONTRACTS[tag].methods[0] == "pairing":
        assert any((event.method, event.next_method) == ("pairing", "cookies") for event in events)


@pytest.mark.parametrize("tag", ["DSNP", "NF"])
def test_credentials_dispatch_without_title(tag: str, construct: Construct, monkeypatch: pytest.MonkeyPatch) -> None:
    service = construct(tag)
    credential = Credential("sample@example.test", "synthetic")
    restore: Mock | None = None
    login = Mock(side_effect=LoginDispatched)
    if tag == "DSNP":
        auth = service._build_auth()
        prepare_disney(service, auth, monkeypatch)
        service._sessions.write({"refresh_token": "synthetic", "method": "pairing"})
        restore = Mock(side_effect=ValueError("invalid refresh token"))
        monkeypatch.setattr(auth, "_graphql", restore)
        monkeypatch.setattr(auth, "_credential_login", login)
    else:
        with pytest.raises(ValueError, match="requires a Widevine or PlayReady CDM"):
            service.authenticate(credential=credential)
        service.ctx.obj.cdm = object()
        monkeypatch.setattr("downstream.services.NF.is_widevine_cdm", lambda candidate: candidate is service.cdm)
        monkeypatch.setattr(service, "_authenticate_android", login)
    with pytest.raises(LoginDispatched):
        service.authenticate(credential=credential)
    assert login.call_args.args[0] is credential
    if tag == "DSNP":
        assert restore is not None
        assert restore.call_args.args[1] == "refreshToken"


SEARCH_PAYLOADS = {
    "AUBC": {"results": {"items": []}},
    "BINGE": {"categories": {"all": []}, "metadata": {}},
    "HAYU": {"shows": {"items": []}},
    "NINE": {"results": []},
    "SEVEN": [],
    "TEN": None,
}


@pytest.mark.parametrize("tag", SEARCH_PAYLOADS)
def test_search_with_no_login(tag: str, construct: Construct, monkeypatch: pytest.MonkeyPatch) -> None:
    service = construct(tag, auth_only=False)
    monkeypatch.setattr(service, "authenticate", lambda *_: pytest.fail("search requested login"))
    if tag == "TEN":
        monkeypatch.setattr(service, "_page_data", lambda _: {})
    response = Mock(status_code=200, text='const searchLandingPageData = {"results":[]};')
    response.json.return_value = SEARCH_PAYLOADS[tag]
    request = Mock(return_value=response)
    monkeypatch.setattr(service.session, "request", request)
    assert list(service.search()) == []
    request.assert_called_once()
    assert not service.session.cookies


@pytest.mark.parametrize("tag", SEARCH_PAYLOADS)
def test_public_search_capability_does_not_grant_authentication(tag: str, construct: Construct) -> None:
    service = construct(tag)
    service._input_bridge = NoUserBridge()
    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service.authenticate()


@pytest.mark.parametrize(
    ("tag", "key"),
    [
        ("SBS", "auth_api_key"),
        ("SEVEN", "api_key"),
        ("AUBC", "profile_api_key"),
    ],
)
def test_tv_pairing_adapters_ship_public_app_keys(tag: str, key: str) -> None:
    cfg = yaml.safe_load((ROOT / tag / "config.yaml").read_text(encoding="utf-8"))
    assert isinstance(cfg.get(key), str) and cfg[key].strip()


def _assert_auth_failed(exc: Exception) -> None:
    classified = categorize_exception(exc)
    assert classified.error_code == APIErrorCode.AUTH_FAILED, (
        f"Expected AUTH_FAILED (401) for {type(exc).__name__}({str(exc)!r}), got {classified.error_code.name}"
    )
    assert classified.http_status == 401


def test_refused_session_errors_classify_as_auth_failed(construct: Construct, monkeypatch: pytest.MonkeyPatch) -> None:
    # AMZN: search page redirecting to sign-in, and authenticated home rejecting browser cookies
    amzn = construct("AMZN", auth_only=False)
    amzn.endpoints["search"] = "https://www.primevideo.com/search"
    signin_reply = Mock(status_code=200, text="<html></html>", url="https://www.amazon.com.au/ap/signin", history=[])
    monkeypatch.setattr(amzn, "_authenticated_request", Mock(return_value=signin_reply))
    with pytest.raises(ValueError) as raised:
        list(amzn.search())
    _assert_auth_failed(raised.value)
    amzn_home = construct("AMZN", auth_only=False)
    monkeypatch.setattr(amzn_home.session, "get", Mock(return_value=signin_reply))
    with pytest.raises(EnvironmentError) as raised:
        amzn_home._request_authenticated_home("https://www.primevideo.com/")
    _assert_auth_failed(raised.value)

    # ATVP: rejected session + missing cookies + purchases without sign-in
    atvp = construct("ATVP", auth_only=False)
    with pytest.raises(RuntimeError) as raised:
        atvp._reject_session()
    _assert_auth_failed(raised.value)
    with pytest.raises(ValueError) as raised:
        atvp.authenticate(RequestsCookieJar(), None)
    _assert_auth_failed(raised.value)
    with pytest.raises(ValueError) as raised:
        list(atvp._purchases())
    _assert_auth_failed(raised.value)

    # HAYU: missing gmid cookie with glt cookie present
    hayu = construct("HAYU")
    hayu._input_bridge = NoUserBridge()
    hayu_jar = RequestsCookieJar()
    hayu_jar.set("glt_" + hayu.config["gigya"]["site_id"], "synthetic", domain=".hayu.com")
    with pytest.raises(ValueError) as raised:
        hayu.authenticate(hayu_jar, None)
    _assert_auth_failed(raised.value)

    # HMAX: missing st cookie and rejected browser session
    hmax = construct("HMAX")
    hmax.config["session_file"] = ""
    with pytest.raises(ValueError) as raised:
        hmax.authenticate(RequestsCookieJar(), None)
    _assert_auth_failed(raised.value)
    hmax_jar = RequestsCookieJar()
    hmax_jar.set("st", "synthetic", domain=".hbomax.com")
    monkeypatch.setattr(hmax, "_install_authentication", Mock(return_value=False))
    with pytest.raises(ValueError) as raised:
        hmax._authenticate_cookies(hmax_jar, raise_if_rejected=True)
    _assert_auth_failed(raised.value)
    hmax_paired = construct("HMAX")
    valid_payload = urlsafe_b64encode(b'{"exp":4102444800}').decode().rstrip("=")
    monkeypatch.setattr(
        hmax_paired,
        "_pair_interactively",
        Mock(return_value={"data": {"attributes": {"token": f"x.{valid_payload}.x"}}}),
    )
    monkeypatch.setattr(hmax_paired, "_install_authentication", Mock(return_value=False))
    with pytest.raises(ValueError) as raised:
        hmax_paired.authenticate(None, None)
    _assert_auth_failed(raised.value)

    # PMTP: newly paired session rejected by provider
    pmtp = construct("PMTP")
    monkeypatch.setattr(pmtp, "_pair_interactively", Mock(return_value=SimpleNamespace(cookies=[])))
    monkeypatch.setattr(pmtp, "_install_cookie_fallback", Mock(return_value=False))
    with pytest.raises(ValueError) as raised:
        pmtp.authenticate(None, None)
    _assert_auth_failed(raised.value)

    # SEVEN: missing signed-in cookies when no pairing file is configured
    seven = construct("SEVEN")
    seven.config["session_file"] = ""
    with pytest.raises(ValueError) as raised:
        seven.authenticate(RequestsCookieJar(), None)
    _assert_auth_failed(raised.value)

    # STAN: missing cookie, expired cookie, and rejected stream error
    stan_mod = import_module("downstream.services.STAN")
    with pytest.raises(ValueError) as raised:
        stan_mod.StanSession.cookie_session_value(RequestsCookieJar())
    _assert_auth_failed(raised.value)
    expired_payload = urlsafe_b64encode(b'{"exp":1}').decode().rstrip("=")
    expired_jar = RequestsCookieJar()
    expired_jar.set("streamco_token", f"x.{expired_payload}.x", domain=".stan.com.au")
    with pytest.raises(ValueError) as raised:
        stan_mod.StanSession.cookie_session_value(expired_jar)
    _assert_auth_failed(raised.value)
    _assert_auth_failed(stan_mod._PairedStreamRejected("expired-token"))

    # STAN cookie path: region 403 must NOT misclassify as AUTH_FAILED
    stan = construct("STAN", auth_only=False)
    region_403 = Mock(status_code=403, headers={})
    region_403.json.return_value = {"errors": [{"code": "Streamco.Region.DENIED"}]}
    monkeypatch.setattr(stan.session, "request", Mock(return_value=region_403))
    with pytest.raises(ValueError) as raised:
        stan._request_json("GET", "https://api.stan.com.au/cat/v12/programs/1.json")
    assert categorize_exception(raised.value).error_code != APIErrorCode.AUTH_FAILED

    # STAN cookie path: HTTP 400 with Streamco.Login.* classifies as AUTH_FAILED
    login_400 = Mock(status_code=400, headers={})
    login_400.json.return_value = {"errors": [{"code": "Streamco.Login.AccountDetailsChanged"}]}
    monkeypatch.setattr(stan.session, "request", Mock(return_value=login_400))
    with pytest.raises(ValueError) as raised:
        stan._request_json("GET", "https://api.stan.com.au/cat/v12/programs/1.json")
    _assert_auth_failed(raised.value)

    # STAN paired path: HTTP 403 with non-UNAUTHORIZED Streamco.Login.* triggers paired recovery
    stan_paired = construct("STAN", auth_only=False)
    stan_paired._auth.replace_snapshot(paired=True, session_value="old-paired", playback_token="old-paired")
    login_403 = Mock(status_code=403, headers={})
    login_403.json.return_value = {"errors": [{"code": "Streamco.Login.AccountDetailsChanged"}]}
    ok_reply = Mock(status_code=200, headers={})
    ok_reply.json.return_value = {"id": "1"}
    monkeypatch.setattr(stan_paired.session, "request", Mock(side_effect=[login_403, ok_reply]))
    repaired_tokens: list[str] = []
    monkeypatch.setattr(stan_paired._auth, "repair_rejected_paired_session", repaired_tokens.append)
    monkeypatch.setattr(stan_paired._auth, "mark_recovery_pending", lambda *_args, **_kwargs: (1, "fresh-paired"))
    assert stan_paired._request_json("GET", "https://api.stan.com.au/cat/v12/programs/1.json") == {"id": "1"}
    assert repaired_tokens == ["old-paired"]

    # STAN paired path: HTTP 500 with Streamco.Login.UNAVAILABLE must NOT trigger sign-in recovery
    stan_outage = construct("STAN", auth_only=False)
    stan_outage._auth.replace_snapshot(paired=True, session_value="live-paired", playback_token="live-paired")
    outage_500 = Mock(status_code=500, headers={})
    outage_500.json.return_value = {"errors": [{"code": "Streamco.Login.UNAVAILABLE"}]}
    monkeypatch.setattr(stan_outage.session, "request", Mock(return_value=outage_500))
    outage_repairs: list[str] = []
    outage_fallbacks: list[str] = []
    monkeypatch.setattr(stan_outage._auth, "repair_rejected_paired_session", outage_repairs.append)
    monkeypatch.setattr(stan_outage._auth, "fallback_to_cookies", lambda token: outage_fallbacks.append(token) or False)
    with pytest.raises(ValueError, match="HTTP 500"):
        stan_outage._request_json("GET", "https://api.stan.com.au/cat/v12/programs/1.json")
    assert outage_repairs == []
    assert outage_fallbacks == []

    # STAN paired renewal: HTTP 400 with Streamco.Login.* raises SessionDeniedError -> AUTH_FAILED
    stan_pairing = import_module("downstream.services.STAN.pairing")
    renewal_session = Mock()
    renewal_400 = Mock(status_code=400, headers={})
    renewal_400.json.return_value = {"errors": [{"code": "Streamco.Login.AccountDetailsChanged"}]}
    renewal_session.post.return_value = renewal_400
    with pytest.raises(stan_pairing.SessionDeniedError) as raised:
        stan_pairing.renew_paired_token(
            renewal_session,
            "https://api.stan.com.au/login/v1",
            {"timezone": "Australia/Melbourne"},
            "old-token",
            "profile-1",
        )
    _assert_auth_failed(raised.value)
