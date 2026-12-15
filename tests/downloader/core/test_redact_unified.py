"""Unit tests for the unified secret redaction module and its log vs public presets."""

from __future__ import annotations

from pathlib import Path

import pytest

from downstream.downloader.core.utils import redact as core_redact
from downstream.downloader.core.utils.redact import (
    REDACTED,
    RedactionPreset,
    display_argument,
    mask_credentials,
    no_credentials,
    redact,
    redact_all,
    redact_secrets,
    redact_text,
)
from downstream.web import files as web_files

pytestmark = pytest.mark.unit


def test_web_files_reexports_shared_redaction_primitives() -> None:
    assert web_files.redact is core_redact.redact
    assert web_files.RedactionPreset is core_redact.RedactionPreset
    assert web_files.mask_credentials is core_redact.mask_credentials
    assert web_files.no_credentials is core_redact.no_credentials
    assert web_files.display_argument is core_redact.display_argument
    assert web_files.strip_url_secrets is core_redact.strip_url_secrets


@pytest.mark.parametrize(
    ("raw", "leaked"),
    [
        ("Cookie: session=super-secret-cookie; theme=dark", "super-secret-cookie"),
        ("Set-Cookie: sid=set-cookie-val; Path=/; HttpOnly", "set-cookie-val"),
        ('{"Cookie": "sid=json-cookie-val", "ok": true}', "json-cookie-val"),
        ("{'Set-Cookie': 'sid=sq-cookie-val; Path=/'}", "sq-cookie-val"),
        ("X-Api-Key: header-api-key-val", "header-api-key-val"),
        ("X-Secret-Key: header-secret-key-val", "header-secret-key-val"),
        ("Api-Key: plain-api-key-val", "plain-api-key-val"),
        ("Authorization: Basic dTpw;2", "dTpw;2"),
        ("Bearer bare-bearer-token-999", "bare-bearer-token-999"),
        ("https://auth.example/pair?device_code=DC-SECRET-123&lang=en", "DC-SECRET-123"),
        ("https://auth.example/pair?device_id=DEV-SECRET-456&lang=en", "DEV-SECRET-456"),
        ("failure device_secret=DS-SECRET-789", "DS-SECRET-789"),
        ("http://admin:pa@ss@proxy.example:8080/path", "pa@ss"),
    ],
)
def test_log_and_public_presets_share_the_complete_secret_rule_set(raw: str, leaked: str) -> None:
    for fn in (
        lambda text: redact(text, preset=RedactionPreset.LOG),
        lambda text: redact(text, preset="log"),
        lambda text: redact(text, preset=RedactionPreset.PUBLIC),
        lambda text: redact(text, preset="public"),
        redact_text,
        redact_secrets,
        redact_all,
        mask_credentials,
        no_credentials,
    ):
        result = fn(raw)
        assert result is not None
        assert leaked not in result, f"{leaked!r} leaked via {result!r}"


def test_log_preset_preserves_non_secret_query_params_while_public_strips_all_queries_and_fragments() -> None:
    url = "https://cdn.example/manifest.mpd?language=en&token=secret-tok&page=2#hdnea=frag-tok"

    log_out = redact(url, preset="log")
    assert log_out == "https://cdn.example/manifest.mpd?language=en&token=***&page=2#hdnea=frag-tok"
    assert redact_text(url) == log_out
    assert mask_credentials(url) == log_out

    public_out = redact(url, preset="public")
    assert public_out == "https://cdn.example/manifest.mpd"
    assert no_credentials(url) == public_out


def test_public_preset_and_no_credentials_redact_local_filesystem_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.core.config import config

    root = str(Path(core_redact.__file__).resolve().parents[4])
    home = str(Path.home())
    message = f"failed reading {root}/temp/out.mp4 and {home}/.config/auth.json?token=tok Bearer bare-tok"

    shown = no_credentials(message)
    assert root not in shown
    assert home not in shown
    assert "bare-tok" not in shown
    assert "token=tok" not in shown
    assert "<downstream>/temp/out.mp4" in shown
    assert "~/.config/auth.json" in shown
    assert f"Bearer {REDACTED}" in shown

    # Public errors still hide local paths even if operator disables log path redaction.
    monkeypatch.setattr(config, "redact_paths", False, raising=False)
    shown_opt_out = no_credentials(message)
    assert root not in shown_opt_out and home not in shown_opt_out
    assert "<downstream>/temp/out.mp4" in shown_opt_out


def test_json_cookie_redaction_preserves_valid_json_structure() -> None:
    import json

    raw = '{"Cookie": "sid=secret-1", "Set-Cookie": "s=secret-2; Path=/", "status": 200}'
    cleaned = redact_text(raw)
    assert json.loads(cleaned) == {"Cookie": "***", "Set-Cookie": "***", "status": 200}


def test_display_argument_hides_device_code_and_device_id_queries_and_masks_bare_bearer() -> None:
    assert display_argument("https://auth.example/pair?device_code=secret") == REDACTED
    assert display_argument("https://auth.example/pair?device_id=secret") == REDACTED
    assert display_argument("Bearer raw-secret-token") == f"Bearer {REDACTED}"
    assert display_argument("https://provider.example/show?language=en") == "https://provider.example/show?language=en"


def test_redact_handles_none_empty_and_invalid_preset() -> None:
    assert redact(None, preset="log") is None
    assert redact(None, preset="public") is None
    assert redact("", preset="public") == ""
    with pytest.raises(ValueError, match="Unknown redaction preset"):
        redact("hello", preset="invalid")  # type: ignore[arg-type]


def test_parameter_redaction_is_linear_and_handles_angle_brackets_and_comma_api_keys() -> None:
    import json
    import time

    start = time.monotonic()
    assert redact_text("password" * 50_000) == "password" * 50_000
    assert redact_text("password" * 50_000 + "=secret") == "password" * 50_000 + f"={REDACTED}"
    assert no_credentials("token-" * 50_000) == "token-" * 50_000
    many_params = "<https://example.com/?" + "&".join(["token=a"] * 8_000) + ">tail"
    assert redact_text(many_params).endswith(f"token={REDACTED}>tail")
    assert time.monotonic() - start < 1.0

    # Non-secret params before a semicolon must not swallow a following secret param.
    assert (
        redact_text("https://tv.example/?a=1;device_code=secret") == f"https://tv.example/?a=1;device_code={REDACTED}"
    )

    # Plaintext angle brackets inside secret values are masked in full; wrapping markup keeps closing '>' and prose.
    assert redact_text("failure password=a<b") == f"failure password={REDACTED}"
    assert redact_text("failure password=a<b>c") == f"failure password={REDACTED}"
    assert redact_text("failure password=<secret>") == f"failure password={REDACTED}"
    assert redact_text("<https://example.com/p?token=secret>") == f"<https://example.com/p?token={REDACTED}>"
    assert redact_text("<https://example.com/p?token=secret>prose") == f"<https://example.com/p?token={REDACTED}>prose"
    assert (
        redact_text("<https://example.com/p?token=first&secret=second>prose")
        == f"<https://example.com/p?token={REDACTED}&secret={REDACTED}>prose"
    )
    assert no_credentials("<https://example.com/p?token=first&secret=second>prose") == "<https://example.com/p>prose"

    # Apostrophes inside unquoted query secrets are masked; single-quoted URLs/dicts keep closing delimiters.
    assert mask_credentials("https://cdm.example/api?token=pa'ss") == f"https://cdm.example/api?token={REDACTED}"
    assert mask_credentials("https://host/?foo=a'b&token='SECRET") == f"https://host/?foo=a'b&token={REDACTED}"
    assert redact_text("'https://cdm.example/api?token=abc'") == f"'https://cdm.example/api?token={REDACTED}'"
    assert (
        redact_text("{'url': 'https://example.com/p?token=key'}")
        == f"{{'url': 'https://example.com/p?token={REDACTED}'}}"
    )

    # Comma-bearing and base64-padded raw Basic/Bearer tokens are masked whole while comma+space prose stays intact.
    assert redact_text("Authorization: Bearer part1,part2") == f"Authorization: Bearer {REDACTED}"
    assert redact_text("Authorization: Basic YTpiYw==,tail") == f"Authorization: Basic {REDACTED}"
    assert no_credentials("Authorization: Basic YTpiYw==,tail") == f"Authorization: Basic {REDACTED}"
    assert no_credentials("Authorization: Basic dTpw,2") == f"Authorization: Basic {REDACTED}"
    assert redact_text("Authorization: Bearer abc, then more") == f"Authorization: Bearer {REDACTED}, then more"

    # Parameterized Authorization schemes beyond Digest/OAuth (Token, Signature) stay masked.
    assert redact_text('Authorization: Token key="SECRET"') == f"Authorization: Token {REDACTED}"
    assert (
        redact_text('Authorization: Signature keyId="k1", algorithm="rsa-sha256", signature="s3cr3t"')
        == f"Authorization: Signature {REDACTED}"
    )

    # Opaque API keys containing commas are masked whole; mixed-quote dict/JSON headers stay intact.
    assert redact_text("X-Api-Key: part1,part2") == f"X-Api-Key: {REDACTED}"
    assert no_credentials("X-Api-Key: part1,part2") == f"X-Api-Key: {REDACTED}"
    cleaned_json = redact_text('{"X-Api-Key": "part1,part2", "ok": 1}')
    assert json.loads(cleaned_json) == {"X-Api-Key": REDACTED, "ok": 1}
    assert redact_text("{\"X-Api-Key\": 'part1,part2', 'ok': 1}") == f"{{\"X-Api-Key\": '{REDACTED}', 'ok': 1}}"
    assert redact_text("{'Cookie': \"sid=secret\"}") == f"{{'Cookie': \"{REDACTED}\"}}"


def test_gluetun_env_redaction_is_case_insensitive_and_masks_values() -> None:
    from downstream.downloader.core.proxies.gluetun import _redact_env_vars

    safe = _redact_env_vars(
        {
            "WIREGUARD_PRIVATE_KEY": "priv1",
            "api_token": "tok2",
            "custom_password": "pw3",
            "AUTH_HEADER": "hdr4",
            "HTTP_PROXY": "http://alice:hunter2@proxy.example:8080",
            "SERVER_COUNTRIES": "Australia",
        }
    )
    assert safe["WIREGUARD_PRIVATE_KEY"] == "***"
    assert safe["api_token"] == "***"
    assert safe["custom_password"] == "***"
    assert safe["AUTH_HEADER"] == "***"
    assert "hunter2" not in safe["HTTP_PROXY"]
    assert safe["SERVER_COUNTRIES"] == "Australia"
