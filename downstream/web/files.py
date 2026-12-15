"""Files written whole or not at all, inode-aware file stamps, and web redaction re-exports.

Shared atomic I/O and secret redaction live in ``downstream.downloader.core.utils.atomic_io`` and
``downstream.downloader.core.utils.redact``; this module re-exports them for full caller compatibility
and keeps web-specific path validation and resilient JSON reading.
"""

import json
import ntpath
import posixpath
import re
from pathlib import Path

from downstream.downloader.core.utils.atomic_io import (
    FSYNC_UNSUPPORTED_ERRNOS,
    PRIVATE,
    FileStamp,
    exclusive_file_lock,
    file_stamp,
    fsync_directory,
    fsync_fd,
    fsync_file,
    lock_fd,
    shared_or_private,
    unlock_fd,
    write_atomic,
)
from downstream.downloader.core.utils.redact import (
    CREDENTIALS,
    CREDENTIALS_WITH_REST,
    PRIVATE_QUERY_KEY,
    REDACTED,
    SENSITIVE_HEADER,
    SENSITIVE_QUERY,
    URL_FRAGMENT,
    URL_QUERY,
    RedactionPreset,
    display_argument,
    mask_credentials,
    no_credentials,
    redact,
    strip_url_secrets,
)

__all__ = [
    "CREDENTIALS",
    "CREDENTIALS_WITH_REST",
    "FSYNC_UNSUPPORTED_ERRNOS",
    "FileStamp",
    "PRIVATE",
    "PRIVATE_QUERY_KEY",
    "REDACTED",
    "RedactionPreset",
    "SENSITIVE_HEADER",
    "SENSITIVE_QUERY",
    "URL_FRAGMENT",
    "URL_QUERY",
    "check_full_path",
    "display_argument",
    "exclusive_file_lock",
    "file_stamp",
    "fsync_directory",
    "fsync_fd",
    "fsync_file",
    "lock_fd",
    "mask_credentials",
    "no_credentials",
    "read_json",
    "redact",
    "shared_or_private",
    "strip_url_secrets",
    "unlock_fd",
    "write_atomic",
]


def check_full_path(folder: str) -> None:
    """An empty path leaves the folder unset."""
    if folder and (not (posixpath.isabs(folder) or ntpath.isabs(folder)) or ".." in re.split(r"[\\/]", folder)):
        raise ValueError(f"{folder} must be a full path, from / (or a drive letter), without ..")


def read_json(path: Path, empty, strict: bool = False, invalid_raises: bool = False):
    """A JSON file's content, or `empty` when it is missing or unreadable (never half-written: see write_atomic).
    strict, for a read that is written back: only a missing file is `empty`; another read error (a NAS share gone
    for a moment) raises, so the write is skipped instead of replacing the file it could not read."""
    try:
        content = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty
    except OSError:
        if strict:
            raise
        return empty
    except (
        ValueError,
        RecursionError,
    ) as error:  # RecursionError: nested past the parser's depth
        if invalid_raises:  # a file whose content must not be guessed (the revoked sessions): malformed fails closed
            raise OSError(f"Invalid JSON in {path}") from error
        return empty
    if invalid_raises and not isinstance(content, type(empty)):  # valid JSON, but not the shape it must have
        raise OSError(f"Invalid JSON in {path}: not a {type(empty).__name__}")
    return content
