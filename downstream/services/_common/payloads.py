"""Pure JSON type guards, strict HTTPS URL validation, and JWT claim parsing.

Every provider in DownStream validates untrusted JSON payloads, service/manifest URLs,
and JWT expiry claims against the same RFC-level invariants: string-keyed JSON
objects, explicit integer coercion without bool/NaN/Inf leaks, strict HTTPS URLs
without userinfo, whitespace, backslashes, or malformed ports, and 3-segment JWT
claim extraction that never retains raw tokens in exception chains.
"""

from __future__ import annotations

import base64
import inspect
import json
import math
import re
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, TypeVar, cast
from urllib.parse import SplitResult, urlsplit


__all__ = [
    "JsonObject",
    "PayloadValidator",
    "cookie_dict",
    "cookie_matches_domain",
    "cookie_value",
    "decode_jwt_claims",
    "jwt_expiry",
    "make_search_result",
    "optional_https_url",
    "optional_int",
    "optional_string",
    "parse_secure_url",
    "with_artwork",
]

JsonObject = dict[str, object]
_T = TypeVar("_T")

_DNS_LABEL_RE = re.compile(r"[a-z0-9-]+")
_B64URL_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-]+")
_URL_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")


def optional_string(value: object) -> str | None:
    """Return ``value`` when it is a non-empty string, otherwise ``None``."""
    return value if isinstance(value, str) and value else None


def service_default(service: object, key: str) -> str | None:
    """DownStream #49's per-service ``default_language``/``default_country``, or ``None`` when unset.

    Pre-#49 runtimes set no attribute but still merge ``services.<TAG>`` into ``service.config``.
    """
    config = getattr(service, "config", None)
    for value in (getattr(service, key, None), config.get(key) if isinstance(config, Mapping) else None):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def optional_int(
    value: object,
    *,
    minimum: int | None = None,
    allow_str: bool = False,
    allow_whole_float: bool = False,
) -> int | None:
    """Parse an integer with explicit coercion rules, returning ``None`` when invalid."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif allow_whole_float and isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        parsed = int(value)
    elif allow_str and isinstance(value, str):
        if not value or not value.isascii() or not value.isdigit():
            return None
        try:
            parsed = int(value)
        except ValueError:
            return None
    else:
        return None
    if minimum is not None and parsed < minimum:
        return None
    return parsed


def _has_valid_subdomain_labels(prefix: str) -> bool:
    return bool(prefix) and all(_DNS_LABEL_RE.fullmatch(label) is not None for label in prefix.split("."))


def _matches_domain(hostname: str, domain: str) -> bool:
    normalized = domain.lower()
    if normalized.startswith("."):
        if not hostname.endswith(normalized):
            return False
        return _has_valid_subdomain_labels(hostname[: -len(normalized)])
    if hostname == normalized:
        return True
    suffix = f".{normalized}"
    if not hostname.endswith(suffix):
        return False
    return _has_valid_subdomain_labels(hostname[: -len(suffix)])


def cookie_matches_domain(
    cookie_domain: object,
    *,
    domains: Collection[str] | None = None,
    exact_hosts: Collection[str] | None = None,
) -> bool:
    """Return True when ``cookie_domain`` belongs to an allowed host or domain."""
    if not isinstance(cookie_domain, str):
        return False
    hostname = cookie_domain.strip().lstrip(".").lower()
    if not hostname:
        return False
    if exact_hosts is not None and hostname in {host.strip().lstrip(".").lower() for host in exact_hosts}:
        return True
    if domains is not None and any(_matches_domain(hostname, domain) for domain in domains):
        return True
    return False


def _cookie_expired(cookie: object, now: float | None = None) -> bool:
    is_expired = getattr(cookie, "is_expired", None)
    if callable(is_expired):
        return bool(is_expired(now))
    expires = getattr(cookie, "expires", None)
    if isinstance(expires, (int, float)) and not isinstance(expires, bool):
        return expires <= (time.time() if now is None else now)
    return False


def cookie_value(
    cookies: Iterable[Any] | None,
    name: str,
    *,
    domains: Collection[str] | None = None,
    exact_hosts: Collection[str] | None = None,
    now: float | None = None,
) -> str | None:
    """Return the first non-expired value of cookie ``name`` scoped to ``domains``/``exact_hosts``."""
    if cookies is None:
        return None
    for cookie in cookies:
        if getattr(cookie, "name", None) != name:
            continue
        if not cookie_matches_domain(getattr(cookie, "domain", None), domains=domains, exact_hosts=exact_hosts):
            continue
        if _cookie_expired(cookie, now):
            continue
        value = getattr(cookie, "value", None)
        if isinstance(value, str) and value:
            return value
    return None


def cookie_dict(
    cookies: Iterable[Any] | None,
    *,
    domains: Collection[str] | None = None,
    exact_hosts: Collection[str] | None = None,
    now: float | None = None,
) -> dict[str, str]:
    """Return a name->value mapping of non-expired cookies scoped to ``domains``/``exact_hosts``."""
    result: dict[str, str] = {}
    if cookies is None:
        return result
    for cookie in cookies:
        cookie_name = getattr(cookie, "name", None)
        value = getattr(cookie, "value", None)
        if not isinstance(cookie_name, str) or not isinstance(value, str):
            continue
        if not cookie_matches_domain(getattr(cookie, "domain", None), domains=domains, exact_hosts=exact_hosts):
            continue
        if _cookie_expired(cookie, now):
            continue
        result[cookie_name] = value
    return result


def parse_secure_url(
    value: object,
    *,
    scheme: str = "https",
    hosts: Collection[str] | None = None,
    domains: Collection[str] | None = None,
    allow_port: bool = True,
    allow_query: bool = True,
    allow_fragment: bool = True,
) -> SplitResult | None:
    """Validate and split a strict HTTPS (or ``scheme``) URL, returning ``None`` when unsafe."""
    if not isinstance(value, str) or not value:
        return None
    # Browsers and URL parsers disagree on whitespace, control characters, and backslashes,
    # which can make the validated host differ from the host actually contacted.
    if any(ch.isspace() or ch == "\\" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    hostname = parsed.hostname
    if parsed.scheme != scheme.lower() or not hostname or parsed.username is not None or parsed.password is not None:
        return None
    if not allow_port and port is not None:
        return None
    if not allow_query and parsed.query:
        return None
    if not allow_fragment and parsed.fragment:
        return None
    if hosts is not None or domains is not None:
        host_allowed = hosts is not None and hostname in {host.lower() for host in hosts}
        domain_allowed = domains is not None and any(_matches_domain(hostname, domain) for domain in domains)
        if not (host_allowed or domain_allowed):
            return None
    return parsed


def optional_https_url(value: object) -> str | None:
    """Return ``value`` when it is a well-formed strict HTTPS URL, otherwise ``None``."""
    return value if isinstance(value, str) and parse_secure_url(value) is not None else None


def with_artwork(
    data: Mapping[str, object] | None = None,
    *,
    cover_url: object = None,
    series_cover_url: object = None,
) -> JsonObject:
    """Return a shallow copy of ``data`` with validated DownStream artwork fields."""
    result: JsonObject = dict(data) if isinstance(data, Mapping) else {}
    # Some adapters retain the whole catalogue record. Its native availability field
    # cannot establish account access, even if its keys happen to match the wire format.
    raw = result.pop("availability", None)
    if isinstance(raw, Mapping):
        if raw.get("access") == "denied":
            result["availability"] = {"access": "denied"}
        elif raw.get("paid") is True:
            result["availability"] = {"paid": True}
        elif raw.get("access") == "unknown":
            result["availability"] = {"access": "unknown"}
    validated_cover = optional_https_url(cover_url)
    if validated_cover is not None:
        result["cover_url"] = validated_cover
    else:
        result.pop("cover_url", None)
    validated_series_cover = optional_https_url(series_cover_url)
    if validated_series_cover is not None:
        result["series_cover_url"] = validated_series_cover
    else:
        result.pop("series_cover_url", None)
    return result


@lru_cache(maxsize=8)
def _supported_search_kwargs(cls: type[Any]) -> frozenset[str]:
    return frozenset(inspect.signature(cls.__init__).parameters)


def _optional_trimmed_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed if trimmed else None


def make_search_result(
    cls: type[_T],
    *,
    id_: str | int,
    title: str,
    description: str | None = None,
    label: str | None = None,
    url: str | None = None,
    image: object = None,
    entitlement: object = None,
    channel: object = None,
    catalog: object = None,
) -> _T:
    """Build a ``SearchResult``, omitting optional fields unsupported by the runtime."""
    supported = _supported_search_kwargs(cls)
    extra: dict[str, str | None] = {}
    if "image" in supported:
        extra["image"] = optional_https_url(image)
    if "entitlement" in supported:
        extra["entitlement"] = _optional_trimmed_string(entitlement)
    if "channel" in supported:
        extra["channel"] = _optional_trimmed_string(channel)
    if "catalog" in supported:
        extra["catalog"] = _optional_trimmed_string(catalog)
    return cls(
        id_=id_,
        title=title,
        description=description,
        label=label,
        url=url,
        **extra,
    )


def decode_jwt_claims(token: object) -> JsonObject | None:
    """Decode the unverified JSON-object payload of a 3-segment JWT, or return ``None``."""
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[0] or not parts[1]:
        return None
    payload_segment = parts[1].rstrip("=")
    if _B64URL_SEGMENT_RE.fullmatch(payload_segment) is None:
        return None
    padded = payload_segment + "=" * (-len(payload_segment) % 4)
    try:
        decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(decoded, dict) or not all(isinstance(key, str) for key in decoded):
        return None
    return cast(JsonObject, decoded)


def jwt_expiry(token: object) -> float | None:
    """Return a finite POSIX ``exp`` claim from a 3-segment JWT, or ``None`` when unreadable."""
    claims = decode_jwt_claims(token)
    if claims is None:
        return None
    expiry = claims.get("exp")
    if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
        return None
    try:
        numeric = float(expiry)
    except OverflowError:
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


@dataclass(frozen=True, slots=True)
class PayloadValidator:
    """Provider-bound validator for untrusted JSON payloads, URLs, and JWT claims."""

    service: str

    def object(self, value: object, label: str) -> JsonObject:
        if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
            raise ValueError(f"{self.service} returned invalid {label}")
        return cast(JsonObject, value)

    def optional_object(self, value: object, label: str) -> JsonObject:
        """Read an optional object the provider may send as null instead of omitting."""
        return self.object({} if value is None else value, label)

    def list(self, value: object, label: str) -> list[object]:
        if not isinstance(value, list):
            raise ValueError(f"{self.service} returned invalid {label}")
        return value

    def string(self, value: object, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{self.service} returned invalid {label}")
        return value

    def integer(
        self,
        value: object,
        label: str,
        *,
        minimum: int | None = None,
        allow_str: bool = False,
        allow_whole_float: bool = False,
    ) -> int:
        parsed = optional_int(
            value,
            minimum=minimum,
            allow_str=allow_str,
            allow_whole_float=allow_whole_float,
        )
        if parsed is None:
            raise ValueError(f"{self.service} returned invalid {label}")
        return parsed

    def positive_int(
        self,
        value: object,
        label: str,
        *,
        allow_str: bool = False,
        allow_whole_float: bool = False,
    ) -> int:
        return self.integer(
            value,
            label,
            minimum=1,
            allow_str=allow_str,
            allow_whole_float=allow_whole_float,
        )

    def https_url(
        self,
        value: object,
        label: str,
        *,
        scheme: str = "https",
        hosts: Collection[str] | None = None,
        domains: Collection[str] | None = None,
        allow_port: bool = True,
        allow_query: bool = True,
        allow_fragment: bool = True,
        message: str | None = None,
    ) -> str:
        if message is None:
            url = self.string(value, f"{label} URL")
        else:
            url = value if isinstance(value, str) and value else ""
        if (
            not url
            or parse_secure_url(
                url,
                scheme=scheme,
                hosts=hosts,
                domains=domains,
                allow_port=allow_port,
                allow_query=allow_query,
                allow_fragment=allow_fragment,
            )
            is None
        ):
            raise ValueError(message if message is not None else f"{self.service} {label} URL must use HTTPS")
        return url

    def jwt_claims(self, token: object, label: str, *, message: str | None = None) -> JsonObject:
        claims = decode_jwt_claims(token)
        if claims is None:
            raise ValueError(message if message is not None else f"{self.service} returned invalid {label}")
        return claims

    def path_segment(self, value: object, label: str, *, message: str | None = None) -> str:
        """Validate a single URL path/query identifier against traversal and URL injection."""
        text = self.string(value, label) if message is None else (value if isinstance(value, str) else "")
        if not text or text in {".", ".."} or ".." in text or _URL_SEGMENT_RE.fullmatch(text) is None:
            raise ValueError(message if message is not None else f"{self.service} returned invalid {label}")
        return text
