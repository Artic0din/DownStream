"""Files written whole or not at all: next to their target, then swapped in, so a reader or a crash
never meets half a file; and with the permissions the caller asks for, not the umask's."""

import json
import ntpath
import os
import posixpath
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import unquote

PRIVATE = 0o600  # its owner only: what anything holding a secret gets


def check_full_path(folder: str) -> None:
    """An empty path leaves the folder unset."""
    if folder and (not (posixpath.isabs(folder) or ntpath.isabs(folder)) or ".." in re.split(r"[\\/]", folder)):
        raise ValueError(f"{folder} must be a full path, from / (or a drive letter), without ..")


def shared_or_private(folder: Path) -> int:
    """For a secret in a folder shared by group (setgid and group-writable, as a Samba share of
    Unshackle's config is): its group too, never other users; elsewhere its owner only."""
    return 0o660 if folder.stat().st_mode & 0o2020 == 0o2020 else PRIVATE


CREDENTIALS = re.compile(r"//[^/\s]+@")  # http://user:password@host, through the last @ before a path: a password may hold @, ? or #


SENSITIVE_QUERY = re.compile(
    r"([?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)=)[^&#\s]+",
    re.IGNORECASE,
)
SENSITIVE_HEADER = re.compile(
    r"\b(Authorization:[ \t]*(?:Bearer|Basic)[ \t]+|(?:X-Api-Key|X-Secret-Key|Api-Key):[ \t]*)\S+|\b((?:Set-)?Cookie:)[ \t]*[^\r\n]+",
    re.IGNORECASE,
)


def no_credentials(text) -> str:
    """A public message with credentials in URLs and HTTP metadata masked."""
    masked = CREDENTIALS.sub("//***@", str(text))
    masked = SENSITIVE_QUERY.sub(r"\1***", masked)
    return SENSITIVE_HEADER.sub(lambda match: f"{(match.group(1) or match.group(2)).rstrip()} ***", masked)


PRIVATE_QUERY_KEY = re.compile(
    r"[?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|key|auth|secret|password|passwd|"
    r"sig|signature|session|jwt|credential)(?:=|[&#]|$)", re.I,
)


def display_argument(value: str) -> str:
    if PRIVATE_QUERY_KEY.search(unquote(value)):
        return "***"
    return no_credentials(value)


def read_json(path: Path, empty, strict: bool = False, invalid_raises: bool = False):
    """A JSON file's content, or `empty` when it is missing or unreadable (never half-written: see write_atomic).
    strict, for a read that is written back: only a missing file is `empty`; another read error (a NAS share gone
    for a moment) raises, so the write is skipped instead of replacing the file it could not read."""
    try:
        content = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return empty
    except OSError:
        if strict:
            raise
        return empty
    except (ValueError, RecursionError) as error:  # RecursionError: nested past the parser's depth
        if invalid_raises:  # a file whose content must not be guessed (the revoked sessions): malformed fails closed
            raise OSError(f"Invalid JSON in {path}") from error
        return empty
    if invalid_raises and not isinstance(content, type(empty)):  # valid JSON, but not the shape it must have
        raise OSError(f"Invalid JSON in {path}: not a {type(empty).__name__}")
    return content


def write_atomic(path: Path, content: bytes | str, mode: int | None = None) -> None:
    """Write content to path. mode: these permissions; None: the file's own if it exists, else PRIVATE."""
    path = Path(path)
    if mode is None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = PRIVATE
    data = content.encode("utf8") if isinstance(content, str) else content
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")  # its own name: no clash
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())  # on disk before the rename: a power cut never leaves an empty file
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)  # nothing half-written left behind
        raise
