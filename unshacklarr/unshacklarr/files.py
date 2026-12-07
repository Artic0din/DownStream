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


def file_stamp(path: Path) -> tuple[int, int, int, int]:
    """Cache key for a file on disk: includes inode and device so same-tick atomic replaces invalidate."""
    st = path.stat()
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev)


def check_full_path(folder: str) -> None:
    """An empty path leaves the folder unset."""
    if folder and (
        not (posixpath.isabs(folder) or ntpath.isabs(folder))
        or ".." in re.split(r"[\\/]", folder)
    ):
        raise ValueError(
            f"{folder} must be a full path, from / (or a drive letter), without .."
        )


def shared_or_private(folder: Path) -> int:
    """For a secret in a folder shared by group (setgid and group-writable, as a Samba share of
    Unshackle's config is): its group too, never other users; elsewhere its owner only."""
    return 0o660 if folder.stat().st_mode & 0o2020 == 0o2020 else PRIVATE


CREDENTIALS = re.compile(
    r"//[^/\s]+@"
)  # http://user:password@host, through the last @ before a path: a password may hold @, ? or #
CREDENTIALS_WITH_REST = re.compile(r"//([^/\s]+)@((?:[^\s\"<>\\]|\\(?!\"))*)")


SENSITIVE_QUERY = re.compile(
    r"([?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)=)([^&#\s\"<>]+)",
    re.IGNORECASE,
)
SENSITIVE_HEADER = re.compile(
    r"\b(Authorization:[ \t]*(?:Bearer|Basic)[ \t]+|(?:X-Api-Key|X-Secret-Key|Api-Key):[ \t]*)\S+|\b((?:Set-)?Cookie:)[ \t]*[^\r\n]+",
    re.IGNORECASE,
)
# a query after anything (an absolute URL, a relative one as in "url: /seg.mp4?...", a JSON-escaped one, a bare file
# name), never the ? ending a sentence; a fragment after a path, or one that carries a value. Strictly linear on any text
URL_QUERY = re.compile(r"(?<=\S)\?(?:[^\s\"<>\\]|\\(?!\"))+")
URL_FRAGMENT = re.compile(r"(?<![^\s\"<>#])([^\s\"<>#]+)(#(?:[^\s\"<>\\]|\\(?!\"))*)")


def _mask_userinfo(match: re.Match[str]) -> str:
    seg = match.group(0)[2:-1]
    before_q, sep, _ = seg.partition("?")
    if (
        sep
        and "@" not in before_q
        and (":" not in before_q or before_q.startswith("["))
    ):
        return match.group(0)
    return "//***@"


def _mask_userinfo_public(match: re.Match[str]) -> str:
    seg, after = match.group(1), match.group(2)
    before_q, sep, after_q = seg.partition("?")
    if sep:
        if "@" not in before_q and (":" not in before_q or before_q.startswith("[")):
            return match.group(0)
        head = after.split("?", 1)[0]
        host, colon, port = before_q.rpartition(":")
        is_host_port = bool(colon and port.isdigit() and "." in host)
        if (
            is_host_port
            or ("@" in before_q and "=" in after_q)
            or "&" in head
            or "=" in head
        ):
            return "//***" + after[len(after.rstrip(".,;:!?)'\"]")) :]
    return f"//***@{after}"


def _mask_sensitive_query(match: re.Match[str]) -> str:
    prefix, val = match.group(1), match.group(2)
    parens = val.count(")") - val.count("(")
    brackets = val.count("]") - val.count("[")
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
        else:
            break
    return f"{prefix}***{val[end:]}" if end else f"{prefix}***"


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


def mask_credentials(text) -> str:
    """Credentials in URLs and HTTP metadata masked, the rest as written: what tells whether a value holds a secret."""
    masked = CREDENTIALS.sub(_mask_userinfo, str(text))
    masked = SENSITIVE_QUERY.sub(_mask_sensitive_query, masked)
    return SENSITIVE_HEADER.sub(
        lambda match: f"{(match.group(1) or match.group(2)).rstrip()} ***", masked
    )


def strip_url_secrets(text: str, query_placeholder: str = "") -> str:
    """Strip URL queries (or replace with `query_placeholder`) and sensitive fragments in linear time."""
    if "?" in text:
        text = URL_QUERY.sub(lambda m: _strip_query(m, query_placeholder), text)
    if "#" in text:
        text = URL_FRAGMENT.sub(_strip_fragment, text)
    return text


def no_credentials(text) -> str:
    """A public message: credentials masked, and no URL keeps its query or a fragment that may carry a token."""
    masked = CREDENTIALS_WITH_REST.sub(_mask_userinfo_public, str(text))
    masked = SENSITIVE_QUERY.sub(_mask_sensitive_query, masked)
    masked = SENSITIVE_HEADER.sub(
        lambda match: f"{(match.group(1) or match.group(2)).rstrip()} ***", masked
    )
    return strip_url_secrets(masked)


PRIVATE_QUERY_KEY = re.compile(
    r"[?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|key|auth|secret|password|passwd|"
    r"sig|signature|session|jwt|credential)(?:=|[&#]|$)",
    re.I,
)


def display_argument(value: str) -> str:
    if PRIVATE_QUERY_KEY.search(unquote(value)):
        return "***"
    return mask_credentials(value)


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
    except (
        ValueError,
        RecursionError,
    ) as error:  # RecursionError: nested past the parser's depth
        if invalid_raises:  # a file whose content must not be guessed (the revoked sessions): malformed fails closed
            raise OSError(f"Invalid JSON in {path}") from error
        return empty
    if invalid_raises and not isinstance(
        content, type(empty)
    ):  # valid JSON, but not the shape it must have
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
    fd, tmp = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )  # its own name: no clash
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(
                f.fileno()
            )  # on disk before the rename: a power cut never leaves an empty file
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)  # nothing half-written left behind
        raise
