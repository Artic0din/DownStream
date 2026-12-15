"""Unified secret redaction for DownStream logs, Engine errors, and public web responses.

One complete secret-pattern set with two explicit presets:
- ``RedactionPreset.LOG`` (``"log"``): masks embedded credentials, auth/API/cookie headers,
  sensitive query/key-value params, and known secrets while preserving non-secret query params
  for CLI/log diagnostics.
- ``RedactionPreset.PUBLIC`` (``"public"``): applies the same secret patterns, strips all URL
  query strings and sensitive fragments, and redacts local filesystem path prefixes for
  browser-facing or externally visible messages.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable, Mapping
from enum import Enum
from pathlib import Path
from typing import Literal, overload
from urllib.parse import unquote, urlsplit, urlunsplit

REDACTED = "***"


class RedactionPreset(str, Enum):
    """Redaction surface presets sharing one complete secret-pattern set."""

    LOG = "log"
    PUBLIC = "public"


PresetName = RedactionPreset | Literal["log", "public"]

# user:pass@ userinfo embedded in any URL (proxy URLs, remote server URLs).
# Kept exported for direct callers scrubbing standalone proxy strings.
URL_USERINFO_RE = re.compile(r"(?<=://)[^/@]+@")

# http://user:password@host through the last @ before a path: a password may hold @, ? or #.
CREDENTIALS = re.compile(r"//[^/\s]+@")
CREDENTIALS_WITH_REST = re.compile(r"//([^/\s]+)@((?:[^\s\"<>\\]|\\(?!\"))*)")

# Secret-bearing query parameters and key=value pairs in free text.
# Scanned linearly via KEY_EQ_RE (one pass over key= tokens) and classified with
# _SENSITIVE_PARAM_KEY_RE to avoid both quadratic backtracking and non-secret keys swallowing
# subsequent semicolon-delimited secret params (e.g. "?a=1;device_code=secret").
KEY_EQ_RE = re.compile(r"(?<![\w-])([\w-]+)=")
_SENSITIVE_VAL_RE = re.compile(r"[^&#\s\"]+")
_SENSITIVE_PARAM_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|token|api[_-]?key|secret|^(?:device[_-]?(?:code|id|secret)|auth(?:orization)?)$)"
)
# Exported compatibility pattern for callers referencing the combined regex.
SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?i)(?<![\w-])((?:[\w-]*(?:password|passwd|pwd|token|api[_-]?key|secret)[\w-]*"
    r"|device[_-]?(?:code|id|secret)|auth(?:orization)?)=)([^&#\s\"]+)"
)
# Legacy alias used by web/files.py re-exports.
SENSITIVE_QUERY = SENSITIVE_QUERY_PARAM_RE

# An Authorization header echoed into free text ("Authorization: Bearer <token>",
# {"authorization": "Basic <b64>"}), and a bare "Bearer <token>".
# Basic and Bearer always match as opaque tokens first so base64 padding ("Basic YTpiYw==,tail")
# is never misparsed as a name=value parameter; all other schemes (Digest, OAuth, Token, Signature,
# etc.) support comma-separated name=value / name="value" parameter lists with an opaque fallback.
AUTH_PARAM_VAL = r"[^\s\"',]+"
AUTH_TOKEN = r"(?:[^\s\"',]|,(?!\s|$))+"
AUTH_PARAM = rf"[\w-]+=(?:\\?\"[^\"]*\"|{AUTH_PARAM_VAL})"
AUTHORIZATION_RE = re.compile(
    r"(?i)\b(?:"
    rf"(authorization[\"']?[ \t]*:[ \t]*[\"']?(?:basic|bearer)[ \t]+|bearer[ \t]+){AUTH_TOKEN}"
    rf"|(authorization[\"']?[ \t]*:[ \t]*[\"']?(?:[\w-]+[ \t]+)?)(?:{AUTH_PARAM}(?:[ \t]*,[ \t]*{AUTH_PARAM})*|{AUTH_TOKEN})"
    r")"
)

# API-key style headers: quote-aware forms for JSON/dict reprs first (independent key/value quotes),
# then full non-whitespace raw HTTP tokens.
API_KEY_HEADER_JSON_DQ_RE = re.compile(
    r'(?i)\b((?:X-Api-Key|X-Secret-Key|X-DownStream-Sonarr|Api-Key)["\'][ \t]*:[ \t]*")(?:\\.|[^"\\\r\n])+'
)
API_KEY_HEADER_JSON_SQ_RE = re.compile(
    r"(?i)\b((?:X-Api-Key|X-Secret-Key|X-DownStream-Sonarr|Api-Key)[\"'][ \t]*:[ \t]*')(?:\\.|[^'\\\r\n])+"
)
API_KEY_HEADER_RE = re.compile(r"(?i)\b((?:X-Api-Key|X-Secret-Key|X-DownStream-Sonarr|Api-Key):[ \t]*)\S+")

# Cookie / Set-Cookie headers (JSON/dict quoted forms first, then raw HTTP lines).
COOKIE_HEADER_JSON_DQ_RE = re.compile(r'(?i)\b((?:Set-)?Cookie["\'][ \t]*:[ \t]*")(?:\\.|[^"\\\r\n])+')
COOKIE_HEADER_JSON_SQ_RE = re.compile(r"(?i)\b((?:Set-)?Cookie[\"'][ \t]*:[ \t]*')(?:\\.|[^'\\\r\n])+")
COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:Set-)?Cookie:)[ \t]*[^\r\n]+")

# Combined raw HTTP header pattern kept exported for compatibility with web/files.py.
SENSITIVE_HEADER = re.compile(
    r"\b(Authorization:[ \t]*(?:Bearer|Basic)[ \t]+|(?:X-Api-Key|X-Secret-Key|X-DownStream-Sonarr|Api-Key):[ \t]*)\S+"
    r"|\b((?:Set-)?Cookie:)[ \t]*[^\r\n]+",
    re.IGNORECASE,
)

# A query after anything (absolute URL, relative URL like "/seg.mp4?...", JSON-escaped URL, bare filename),
# never the ? ending a sentence; a fragment after a path, or one carrying a value. Strictly linear on any text.
URL_QUERY = re.compile(r"(?<=\S)\?(?:[^\s\"<>\\]|\\(?!\"))+")
URL_FRAGMENT = re.compile(r"(?<![^\s\"<>#])([^\s\"<>#]+)(#(?:[^\s\"<>\\]|\\(?!\"))*)")

PRIVATE_QUERY_KEY = re.compile(
    r"[?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|key|auth|secret|password|passwd|"
    r"sig|signature|session|jwt|credential|device[_-]?(?:code|id|secret))(?:=|[&#]|$)",
    re.I,
)
PRIVATE_PARAM_NAME_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|token|api[_-]?key|access[_-]?key|auth[_-]?key|secret|signature|hmac|credential|"
    r"session[_-]?id|^(?:key|sig|jwt|session|auth(?:orization)?|device[_-]?(?:code|id|secret))$)"
)
_PRIVATE_EMBEDDED_KV_RE = re.compile(
    r"(?i)((?:^|[~;,?&]|%3[Ff]|%26)(?:[\w-]*(?:password|passwd|pwd|token|api[_-]?key|access[_-]?key|auth[_-]?key|"
    r"secret|signature|hmac|credential|session[_-]?id)[\w-]*|key|sig|jwt|session|auth(?:orization)?)"
    r"(?:=|%3[Dd]))(?:(?!%26|%3[Ff]|%3[Bb]|%23)[^~;,&#\s\"])+"
)


def _mask_userinfo(match: re.Match[str]) -> str:
    seg = match.group(0)[2:-1]
    before_q, sep, _ = seg.partition("?")
    if sep and "@" not in before_q and (":" not in before_q or before_q.startswith("[")):
        return match.group(0)
    return f"//{REDACTED}@"


def _mask_userinfo_public(match: re.Match[str]) -> str:
    seg, after = match.group(1), match.group(2)
    before_q, sep, after_q = seg.partition("?")
    if sep:
        if "@" not in before_q and (":" not in before_q or before_q.startswith("[")):
            return match.group(0)
        head = after.split("?", 1)[0]
        host, colon, port = before_q.rpartition(":")
        is_host_port = bool(colon and port.isdigit() and "." in host)
        if is_host_port or ("@" in before_q and "=" in after_q) or "&" in head or "=" in head:
            return f"//{REDACTED}" + after[len(after.rstrip(".,;:!?)'\"]")) :]
    return f"//{REDACTED}@{after}"


def _mask_sensitive_params(text: str) -> str:
    if "=" not in text:
        return text
    out: list[str] = []
    pos = 0
    track_delims = "<" in text or "'" in text
    scan_pos = 0
    angle_depth = 0
    in_single_quote = False
    prev_ch = " "
    for match in KEY_EQ_RE.finditer(text):
        if match.start() < pos:
            continue
        if not _SENSITIVE_PARAM_KEY_RE.search(match.group(1)):
            continue
        val_match = _SENSITIVE_VAL_RE.match(text, match.end())
        if val_match is None:
            continue
        val = val_match.group(0)
        # Track enclosing '<' / "'" wrapper state incrementally in one forward O(N) pass so
        # multi-parameter URLs ("<https://...?token=a&secret=b>prose") and single-quoted dicts
        # ("{'url': 'https://...?token=k'}") preserve closing delimiters without quadratic rescans
        # or misclassifying embedded apostrophes inside unquoted query values ("?foo=a'b&token='x").
        if track_delims:
            for ch in text[scan_pos : match.start()]:
                if ch.isspace():
                    angle_depth = 0
                    in_single_quote = False
                elif ch == "<":
                    angle_depth += 1
                elif ch == ">":
                    if angle_depth > 0:
                        angle_depth -= 1
                elif ch == "'":
                    if in_single_quote:
                        if prev_ch != "\\":
                            in_single_quote = False
                    elif prev_ch in " \t\r\n{[(,:;":
                        in_single_quote = True
                prev_ch = ch
            scan_pos = match.start()
            if angle_depth > 0 and ">" in val:
                val = val.split(">", 1)[0]
            if in_single_quote and "'" in val:
                val = val.split("'", 1)[0]
        parens = val.count(")") - val.count("(")
        brackets = val.count("]") - val.count("[")
        angles = val.count(">") - val.count("<")
        end = len(val)
        while end:
            ch = val[end - 1]
            if ch in ".,;:!?'\"":
                end -= 1
            elif ch == ")" and parens > 0:
                parens -= 1
                end -= 1
            elif ch == "]" and brackets > 0:
                brackets -= 1
                end -= 1
            elif ch == ">" and angles > 0:
                angles -= 1
                end -= 1
            else:
                break
        if end:
            out.append(text[pos : match.end()])
            out.append(REDACTED)
            pos = match.end() + end
        else:
            out.append(text[pos : match.end()])
            out.append(REDACTED)
            pos = match.end() + len(val)
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


def _strip_query(match: re.Match[str], placeholder: str = "") -> str:
    token = match.group(0)
    core = token.rstrip(".,;:!?)'\"]")
    if not core:
        return token
    return placeholder + token[len(core) :]


def _strip_fragment(match: re.Match[str]) -> str:
    prefix, frag = match.group(1), match.group(2)
    if "/" not in prefix and "=" not in frag:
        return match.group(0)
    return prefix + frag[len(frag.rstrip(".,;:!?)'\"]")) :]


def strip_url_secrets(text: str, query_placeholder: str = "") -> str:
    """Strip URL queries (or replace with ``query_placeholder``) and sensitive fragments in linear time."""
    if "?" in text:
        text = URL_QUERY.sub(lambda m: _strip_query(m, query_placeholder), text)
    if "#" in text:
        text = URL_FRAGMENT.sub(_strip_fragment, text)
    return text


def _mask_headers(text: str) -> str:
    text = AUTHORIZATION_RE.sub(lambda match: f"{match.group(1) or match.group(2)}{REDACTED}", text)
    text = API_KEY_HEADER_JSON_DQ_RE.sub(rf"\1{REDACTED}", text)
    text = API_KEY_HEADER_JSON_SQ_RE.sub(rf"\1{REDACTED}", text)
    text = API_KEY_HEADER_RE.sub(rf"\1{REDACTED}", text)
    text = COOKIE_HEADER_JSON_DQ_RE.sub(rf"\1{REDACTED}", text)
    text = COOKIE_HEADER_JSON_SQ_RE.sub(rf"\1{REDACTED}", text)
    text = COOKIE_HEADER_RE.sub(rf"\1 {REDACTED}", text)
    return text


def _normalize_preset(preset: PresetName) -> RedactionPreset:
    if isinstance(preset, RedactionPreset):
        return preset
    try:
        return RedactionPreset(preset)
    except ValueError as error:
        raise ValueError(f"Unknown redaction preset: {preset!r}") from error


@overload
def redact(
    text: str,
    *,
    preset: PresetName = RedactionPreset.LOG,
    secrets: Iterable[str] = (),
    redact_paths: bool | None = None,
) -> str: ...
@overload
def redact(
    text: None,
    *,
    preset: PresetName = RedactionPreset.LOG,
    secrets: Iterable[str] = (),
    redact_paths: bool | None = None,
) -> None: ...
def redact(
    text: str | None,
    *,
    preset: PresetName = RedactionPreset.LOG,
    secrets: Iterable[str] = (),
    redact_paths: bool | None = None,
) -> str | None:
    """Redact secrets from ``text`` using the shared pattern set and an explicit preset.

    - ``preset="log"``: masks URL userinfo, Authorization/Bearer/API-key/Cookie headers,
      sensitive query/key-value parameters, and explicit ``secrets`` while keeping non-secret
      query parameters readable. Defaults ``redact_paths=False``.
    - ``preset="public"``: applies all secret patterns, strips all URL query strings and
      sensitive fragments, and defaults ``redact_paths=True``.
    """
    resolved = _normalize_preset(preset)
    if not isinstance(text, str) or not text:
        return text

    if resolved is RedactionPreset.PUBLIC:
        text = CREDENTIALS_WITH_REST.sub(_mask_userinfo_public, text)
    else:
        text = CREDENTIALS.sub(_mask_userinfo, text)

    text = _mask_headers(text)
    text = _mask_sensitive_params(text)

    # longest first so substrings don't survive partial replacement
    for secret in sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)

    if resolved is RedactionPreset.PUBLIC:
        text = strip_url_secrets(text)

    should_redact_paths = (resolved is RedactionPreset.PUBLIC) if redact_paths is None else redact_paths
    if should_redact_paths:
        text = redact_path(text, force=(resolved is RedactionPreset.PUBLIC))

    return text


@overload
def redact_text(text: str, secrets: Iterable[str] = ()) -> str: ...
@overload
def redact_text(text: None, secrets: Iterable[str] = ()) -> None: ...
def redact_text(text: str | None, secrets: Iterable[str] = ()) -> str | None:
    """Mask secrets in free text under the ``log`` preset (preserving non-secret query params)."""
    return redact(text, preset=RedactionPreset.LOG, secrets=secrets, redact_paths=False)


def mask_credentials(text: object) -> str:
    """Credentials in URLs, headers, and sensitive params masked; non-secret queries preserved."""
    return redact(str(text), preset=RedactionPreset.LOG, redact_paths=False)


def _redact_embedded_params(value: str) -> str:
    return _PRIVATE_EMBEDDED_KV_RE.sub(rf"\1{REDACTED}", mask_credentials(value))


def redact_query_params(query: Mapping[str, object]) -> dict[str, str]:
    """Redact sensitive query-parameter values while preserving non-secret parameters."""
    return {
        str(k): (REDACTED if PRIVATE_PARAM_NAME_RE.search(str(k)) else _redact_embedded_params(str(v)))
        for k, v in query.items()
    }


def redact_query_string(query: str) -> str:
    """Redact sensitive parameters in a raw URL query string while preserving non-secret params."""
    if not query:
        return query
    parts: list[str] = []
    for item in query.split("&"):
        key, sep, val = item.partition("=")
        if sep and PRIVATE_PARAM_NAME_RE.search(unquote(key)):
            parts.append(f"{key}={REDACTED}")
        elif sep:
            parts.append(f"{key}={_redact_embedded_params(val)}")
        else:
            parts.append(_redact_embedded_params(item))
    return "&".join(parts)


def no_credentials(text: object) -> str:
    """Public message under the ``public`` preset: secrets masked, URL queries/fragments stripped, local paths hidden."""
    return redact(str(text), preset=RedactionPreset.PUBLIC, redact_paths=True)


def display_argument(value: str) -> str:
    """Display one CLI argument safely: hide whole value if it carries a private query key, else mask credentials."""
    if PRIVATE_QUERY_KEY.search(unquote(value)):
        return REDACTED
    return mask_credentials(value)


PROXY_USERINFO_RE = re.compile(r"(^|://)[^:/@]+(?::[^/@]*)?@")
PROXY_HOST_RE = re.compile(r"(://(?:[^/@]*@)?)(\[[^\]]+\]|[^:/?#]+)")


def mask_proxy(uri: str, mask_host: bool = False, allow_debug: bool = True) -> str:
    """Replace proxy userinfo with ``xxxxx:xxxxx@host`` for console display.

    ``mask_host`` also replaces the hostname and keeps the scheme and the port, for
    a user-supplied proxy whose hostname identifies the account on its own.
    The full URI passes through while DEBUG logging is active (``-d``), so a debug
    run keeps the complete proxy URI and a normal run never shows the credentials.
    Pass ``allow_debug=False`` where the output can reach more than the operator's
    own terminal, such as ``serve`` logs and the dashboard, so that debug mode does
    not widen the exposure.
    """
    if not isinstance(uri, str) or not uri:
        return uri
    if allow_debug and logging.getLogger().getEffectiveLevel() <= logging.DEBUG:
        return uri
    uri = PROXY_USERINFO_RE.sub(r"\1xxxxx:xxxxx@", uri)
    if mask_host:
        uri = PROXY_HOST_RE.sub(r"\1xxxxx", uri)
    return uri


def safe_display_url(url: str) -> str:
    """Rebuild a URL from its scheme/host/port/path only, so downstream can never log the userinfo."""
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def path_bases() -> list[tuple[str, str]]:
    """Local base directories to remove from logged paths, longest-first.

    Anchors everything left of the downstream install/root (and the venv / home dir) so an
    absolute path like ``/home/me/Projects/downstream-live/temp`` logs as ``<downstream>/temp``,
    hiding the username and machine layout on both Linux and Windows.
    """
    candidates: list[tuple[str, str]] = []
    try:
        # redact.py lives at <root>/downstream/downloader/core/utils/redact.py -> parents[4] == project/install root
        candidates.append((str(Path(__file__).resolve().parents[4]), "<downstream>"))
    except (OSError, IndexError):
        pass
    for raw in (getattr(sys, "prefix", ""), getattr(sys, "base_prefix", "")):
        if raw:
            candidates.append((str(Path(raw)), "<venv>"))
    try:
        candidates.append((str(Path.home()), "~"))
    except (OSError, RuntimeError):
        pass

    bases: list[tuple[str, str]] = []
    seen: set[str] = set()
    for base, token in candidates:
        # cover both separator conventions (a path may be logged with / even on Windows)
        for variant in (base, base.replace("\\", "/"), base.replace("/", "\\")):
            if variant and variant not in seen:
                seen.add(variant)
                bases.append((variant, token))
    bases.sort(key=lambda item: len(item[0]), reverse=True)
    return bases


PATH_BASES = path_bases()


def path_redaction_enabled() -> bool:
    """Path-prefix redaction is on unless ``config.redact_paths`` is explicitly False."""
    try:
        from downstream.downloader.core.config import config  # lazy: config doesn't import redact, so no cycle

        return bool(getattr(config, "redact_paths", True))
    except (ImportError, AttributeError):
        return True


@overload
def redact_path(text: str, *, force: bool = False) -> str: ...
@overload
def redact_path(text: None, *, force: bool = False) -> None: ...
def redact_path(text: str | None, *, force: bool = False) -> str | None:
    """Replace local base-directory prefixes (install root, venv, home) in ``text`` with tokens.

    Idempotent and cheap. It touches only the strings that contain a known base dir, so URLs
    and relative paths pass through unchanged. Disabled by ``config.redact_paths: false`` unless
    ``force=True`` (used by the ``public`` preset so browser-facing errors never leak host paths).
    """
    if not isinstance(text, str) or not text or (not force and not path_redaction_enabled()):
        return text
    for base, token in PATH_BASES:
        if base in text:
            text = text.replace(base, token)
    return text


# any http(s) URL embedded in free text (content/manifest/segment/api locations)
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.IGNORECASE)
# a plausible file extension to preserve (e.g. .mpd, .m3u8, .mp4, .m4s, .vtt)
EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,5}$")


def collapse_url(match: re.Match[str]) -> str:
    url = match.group(0)
    try:
        suffix = Path(urlsplit(url).path).suffix
    except Exception:
        suffix = ""
    if not EXT_RE.match(suffix):
        suffix = ""
    return f"redacted{suffix}"


def redact_url(text: str | None) -> str | None:
    """Collapse every http(s) URL in ``text`` to ``redacted[.ext]``.

    Hides media/CDN/manifest/segment/api locations (host + path + query) from shareable debug
    logs while keeping the file extension so the manifest/segment type stays visible
    (e.g. ``redacted.mpd``). Non-URL strings pass through unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    return URL_RE.sub(collapse_url, text)


def redact_all(text: str | None) -> str | None:
    """Full redaction for logged strings: secrets, then URLs, then local path prefixes."""
    return redact_path(redact_url(redact_text(text)))


def redact_secrets(text: str | None) -> str | None:
    """Redact text that goes back to the caller: secrets and local path prefixes only.

    URLs stay readable. The caller supplied the URL that failed, or already holds it, so a
    collapsed URL hides nothing from them. It only removes the useful part of a message like
    ``404 Not Found: <url>``. Use ``redact_all`` for a debug log file that other people read.
    """
    return redact(text, preset=RedactionPreset.LOG, redact_paths=True)
