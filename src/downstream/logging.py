"""Logging configuration that redacts sensitive query parameters from HTTP access logs."""

from __future__ import annotations

import copy
import logging
import re
from typing import Any
from urllib.parse import unquote_plus

from uvicorn.config import LOGGING_CONFIG as UVICORN_LOGGING_CONFIG

SENSITIVE_QUERY_KEYS = frozenset({"apikey", "api_key", "token", "access_token"})
_QUERY_STRING_RE = re.compile(r"\?([^\s#]+)")


def _redact_query_match(match: re.Match[str]) -> str:
    raw_query = match.group(1)
    redacted_parts: list[str] = []
    for part in raw_query.split("&"):
        if "=" not in part:
            redacted_parts.append(part)
            continue
        raw_key, _, _ = part.partition("=")
        decoded_key = unquote_plus(raw_key).strip().lower()
        if decoded_key in SENSITIVE_QUERY_KEYS:
            redacted_parts.append(f"{raw_key}=REDACTED")
        else:
            redacted_parts.append(part)
    return "?" + "&".join(redacted_parts)


def redact_sensitive_query_params(value: str) -> str:
    """Replace sensitive query-parameter values (including percent-encoded names) with `REDACTED`."""
    return _QUERY_STRING_RE.sub(_redact_query_match, value)


class RedactQuerySecretsFilter(logging.Filter):
    """Logging filter that strips sensitive query values from log messages and format arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_query_params(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_sensitive_query_params(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: redact_sensitive_query_params(v) if isinstance(v, str) else v
                for k, v in record.args.items()
            }
        return True


def build_uvicorn_log_config(log_level: str) -> dict[str, Any]:
    """Build a Uvicorn logging config with query-secret redaction and `uvicorn.asgi` suppressed."""
    config: dict[str, Any] = copy.deepcopy(UVICORN_LOGGING_CONFIG)
    filters = config.setdefault("filters", {})
    filters["redact_query_secrets"] = {"()": "downstream.logging.RedactQuerySecretsFilter"}

    for handler_name in ("default", "access"):
        handler = config.get("handlers", {}).get(handler_name)
        if isinstance(handler, dict):
            handler_filters = list(handler.get("filters", []))
            if "redact_query_secrets" not in handler_filters:
                handler_filters.append("redact_query_secrets")
            handler["filters"] = handler_filters

    level_name = log_level.upper()
    loggers = config.setdefault("loggers", {})
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger_cfg = loggers.get(logger_name)
        if isinstance(logger_cfg, dict):
            logger_cfg["level"] = level_name
    # Never dump raw ASGI scope dicts (which contain query strings and auth headers).
    loggers["uvicorn.asgi"] = {"handlers": ["default"], "level": "WARNING", "propagate": False}

    return config
