"""Identity-partitioned caching, client cache packaging, and temporary request cache lifecycle."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import logging
import os
import shutil
import uuid
import zlib
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from downstream.downloader.core.api import auth_policy
from downstream.downloader.core.api.compression import InflateLimitError, safe_inflate
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.sanitize import (
    MAX_SESSION_CACHE_BYTES,
    MAX_SESSION_CACHE_KEYS,
    safe_cache_key,
    safe_cache_payload,
    sanitize_log,
)
from downstream.downloader.core.cacher import Cacher, write_cache_file
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode

log = logging.getLogger("api")


def api_key_namespace(policy: KeyPolicy | None) -> str:
    """Name of the caller's cache directories, derived from its API key so no caller can guess another's."""
    return key_namespace(auth_policy.caller_key(policy))


@functools.lru_cache(maxsize=256)
def key_namespace(api_key: str) -> str:
    """The PBKDF2 behind :func:`api_key_namespace`, kept per key: 100k rounds cost about 20 ms a call."""
    return hashlib.pbkdf2_hmac("sha256", api_key.encode(), b"downstream-session-ns", 100_000).hex()[:12]


def cleanup_cache_dir(cache_tag: str | None, *, cache_root: Path | None = None) -> None:
    """Remove a session/request/identity cache directory and empty parents under ``cache_root``."""
    if not cache_tag:
        return
    base_dir = Path(cache_root) if cache_root is not None else config.directories.cache
    cache_dir = base_dir / cache_tag
    if cache_dir.is_dir():
        try:
            shutil.rmtree(cache_dir)
        except Exception as e:
            log.warning(f"Failed to remove session cache {cache_dir}: {e}")
    for parent in cache_dir.parents:
        if parent == base_dir:
            break
        try:
            parent.rmdir()
        except OSError:
            break


def _cleanup_all(cache_tags: Sequence[str | None]) -> None:
    for tag in cache_tags:
        cleanup_cache_dir(tag)


async def remove_cache_dirs(cache_tags: Sequence[str | None]) -> None:
    """Remove temporary cache directories on a worker thread."""
    if any(cache_tags):
        await asyncio.to_thread(_cleanup_all, cache_tags)


def write_client_cache(cache_data: Any, cache_tag: str, *, cache_root: Path | None = None) -> None:
    """Write a client-sent ``cache`` map into the cache directory ``cache_tag`` under ``cache_root``."""
    if not isinstance(cache_data, dict) or len(cache_data) > MAX_SESSION_CACHE_KEYS:
        raise APIError(APIErrorCode.INVALID_INPUT, f"cache must hold at most {MAX_SESSION_CACHE_KEYS} entries")
    files: dict[str, str] = {}
    budget = MAX_SESSION_CACHE_BYTES
    for key, content in cache_data.items():
        safe_name = safe_cache_key(key)
        if not safe_name:
            log.warning(f"Rejecting unsafe session cache key: {sanitize_log(key)}")
            continue
        if not isinstance(content, str):
            raise APIError(APIErrorCode.INVALID_INPUT, "cache values must be base64 strings")
        try:
            inflated = safe_inflate(base64.b64decode(content), budget)
            budget -= len(inflated)
            decompressed = inflated.decode("utf-8")
        except InflateLimitError:
            raise APIError(
                APIErrorCode.INVALID_INPUT, f"cache files inflate to more than {MAX_SESSION_CACHE_BYTES} bytes"
            ) from None
        except (ValueError, zlib.error):
            raise APIError(
                APIErrorCode.INVALID_INPUT, f"cache value {sanitize_log(key)} is not compressed text"
            ) from None
        if not safe_cache_payload(decompressed):
            log.warning(f"Rejecting session cache file {sanitize_log(key)}: it holds a type a peer may not send")
            continue
        files[safe_name] = decompressed
    cache_dir = (Path(cache_root) if cache_root is not None else config.directories.cache) / cache_tag
    cache_dir.mkdir(parents=True, exist_ok=True)
    for safe_name, decompressed in files.items():
        target = cache_dir / f"{safe_name}.json"
        try:
            write_cache_file(target, decompressed.encode("utf-8"))
        except OSError as e:
            log.warning(f"Skipping session cache key {sanitize_log(safe_name)}: {e}")


def collect_cache_files(cache_tag: str, *, cache_roots: Iterable[Path] | None = None) -> dict[str, str]:
    """Read the cache directory ``cache_tag`` back as a ``cache`` map for the client.

    ``cache_roots`` holds the roots to read, or None for the live one. The newest file wins when a key is under
    several roots, and the later root wins a tie.
    """
    newest: dict[str, tuple[int, str]] = {}
    for root in (Path(config.directories.cache),) if cache_roots is None else cache_roots:
        cache_dir = root / cache_tag
        try:
            os.listdir(cache_dir)  # rglob() hides the error of a directory it cannot read
            files = sorted(cache_dir.rglob("*.json"))
        except FileNotFoundError:
            continue
        except OSError as e:
            log.warning(f"Skipping session cache {cache_dir}: {e}")
            continue
        for f in files:
            key = f.relative_to(cache_dir).as_posix()[: -len(".json")]
            if f.stem.startswith("titles_") or not safe_cache_key(key):
                continue
            try:
                modified = f.stat().st_mtime_ns
                if key not in newest or modified >= newest[key][0]:
                    newest[key] = modified, base64.b64encode(zlib.compress(f.read_bytes())).decode("ascii")
            except OSError:
                pass
    return {key: content for key, (_, content) in newest.items()}


def keyed_cache(
    tag: str,
    service_instance: Any,
    service: str,
    api_key: str,
    policy: KeyPolicy,
    temporary: bool = False,
    client_identity: bool = False,
) -> Cacher:
    """A cache on ``tag`` with the service's ``IDENTITY_CACHE`` keys in the API key's own directory."""
    prefixes = tuple(getattr(service_instance, "IDENTITY_CACHE", ()))
    owns = policy.owns_identity(service)
    if owns and not prefixes:
        warn_no_identity_cache(service)
    if prefixes and (owns or (temporary and not client_identity)):
        return Cacher(tag, route=(prefixes, f"_identity/{key_namespace(api_key)}/{service}"))
    return Cacher(tag)


@functools.cache
def warn_no_identity_cache(service: str) -> None:
    """Warn once per service that an API key's own config runs on a service that marks no identity cache keys."""
    log.warning(f"{service}: an API key sets its own config, but the service lists no IDENTITY_CACHE")


def drop_identity_cache(api_keys: Iterable[str], *, cache_root: Path | None = None) -> None:
    """Delete the identity cache directories of API keys the server no longer has."""
    base_dir = Path(cache_root) if cache_root is not None else config.directories.cache
    if (base_dir / "_identity").is_dir():
        for api_key in api_keys:
            cleanup_cache_dir(f"_identity/{key_namespace(api_key)}", cache_root=base_dir)


class RequestCache:
    """The service cache of one list or search request on a ``--remote-only`` server."""

    def __init__(self) -> None:
        self.tag: str | None = None
        self.client_auth = False

    def attach(
        self,
        service_instance: Any,
        data: dict[str, Any],
        normalized_service: str,
        client_login: bool,
        policy: KeyPolicy,
    ) -> None:
        """Give the service a new cache directory, seeded from the client's ``cache``."""
        from downstream.downloader.core.api.stats import stats

        api_key = auth_policy.caller_key(policy)
        if stats.mode != "remote_only":
            tag = service_instance.cache.service_tag
            service_instance.cache = keyed_cache(tag, service_instance, normalized_service, api_key, policy)
            return
        self.tag = f"_requests/{key_namespace(api_key)}/{uuid.uuid4()}/{normalized_service}"
        service_instance.cache = keyed_cache(
            self.tag, service_instance, normalized_service, api_key, policy, temporary=True
        )
        cache_data = data.get("cache")
        if cache_data:
            write_client_cache(cache_data, self.tag)
        self.client_auth = client_login or bool(cache_data)

    async def finalize_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Return ``payload``, plus the updated ``cache`` for a client that logged in itself."""
        if self.tag and self.client_auth:
            cache_data = await asyncio.to_thread(collect_cache_files, self.tag)
            if cache_data:
                payload["cache"] = cache_data
        return payload

    async def cleanup(self) -> None:
        await remove_cache_dirs([self.tag])
