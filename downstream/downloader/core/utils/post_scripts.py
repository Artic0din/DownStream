"""Operate user-defined scripts after a download completes.

downstream tokenizes a command one time, then substitutes the variables into the
resulting argv tokens, then spawns the process with ``shell=False``. Substituting after tokenizing
is what makes a title like ``Bob"; rm -rf ~`` harmless: a value can never become a new
token or a shell operator. The cost is that the command has no shell features and no
interpreter lookup, so users name the interpreter themselves (``python upload.py``).

Scripts are fire-and-forget by default: downstream spawns them, logs the command, and moves
on. With ``wait: true`` downstream waits for the script to exit, which runs heavy scripts one
at a time over a season pack. It logs the exit code, but a script never changes downstream's
own exit code, and downstream never captures output. A waited script that outlives its
``timeout`` is stopped, together with its process group.

A script never inherits downstream's environment: it gets the OS, path and locale variables in
``SAFE_ENV``, the variables its entry names in ``pass_env``, and an ``DOWNSTREAM_*`` variable
for each post-script variable. Proxy credentials, API keys and tokens stay with downstream.
"""

from __future__ import annotations

import ctypes
import logging
import math
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

from downstream.downloader.core import process_exit
from downstream.downloader.core.config import config
from downstream.downloader.core.console import console
from downstream.downloader.core.utilities import log_event
from downstream.downloader.core.utils.redact import redact_path, redact_text

log = logging.getLogger("post-script")

VARIABLE_RE = re.compile(r"\{([a-z_]+)\}")

EVENTS = ("success", "failure")
MODES = ("file", "season", "run")

SIDECAR_SEPARATOR = "\n"
NO_POST_SCRIPTS: tuple[str, ...] = ("",)
"""``dl --no-postscript``: an override list that replaces the config and holds no command to run."""

_NO_MEDIA = SimpleNamespace(video_tracks=[], audio_tracks=[])
"""Stands in for MediaInfo on the failure path: the title's template builder needs the two track lists."""

_warned_entries: set[str] = set()

SAFE_ENV = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "COMSPEC",
    "TMP",
    "TEMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "LANGUAGE",
    "TERM",
    "TZ",
)
"""Parent variables every script gets: what a process needs to find programs, temp space and its locale."""

DEFAULT_TIMEOUT = 120.0
"""Seconds a ``wait: true`` script may run before downstream stops it. ``timeout: 0`` or ``null`` disables it."""

KILL_GRACE = 5.0
"""Seconds between asking a timed-out script's process group to stop and killing it."""


KILL_ON_JOB_CLOSE = 0x2000
"""JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Windows ends every process in a job when its last handle closes."""

_EXTENDED_LIMIT_INFORMATION = 9
"""JobObjectExtendedLimitInformation, the info class that carries ``LimitFlags``."""

CREATE_SUSPENDED = 0x4
"""Windows creation flag: the script's first thread waits until downstream resumes it, after it joins its job."""


class _JobLimits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION, with its basic-limit and IO-counter members inlined."""

    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class Entry(NamedTuple):
    command: str
    wait: bool = False
    timeout: float | None = DEFAULT_TIMEOUT
    pass_env: tuple[str, ...] = ()


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned_entries:
        _warned_entries.add(key)
        log.warning(message, *args)


def tokenize(command: str) -> list[str]:
    """Split a command string into argv tokens, before downstream substitutes any variable."""
    if os.name == "nt":

        def unquote(token: str) -> str:
            if len(token) > 1 and token[0] == token[-1] and token[0] in "\"'":
                return token[1:-1]
            match = re.match(r"^([^\"']*=)([\"'])(.*)\2$", token)
            return f"{match.group(1)}{match.group(3)}" if match else token

        return [unquote(token) for token in shlex.split(command, posix=False)]
    return shlex.split(command)


def substitute(tokens: Sequence[str], context: dict[str, str]) -> list[str]:
    """Replace every ``{variable}`` inside each token. Unknown or empty ones become ''."""
    unknown: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in context:
            unknown.add(name)
        return context.get(name, "")

    argv = [VARIABLE_RE.sub(replace, token) for token in tokens]
    if unknown:
        log.warning("Unknown post-script variables treated as empty: %s", ", ".join(sorted(unknown)))
    return argv


def _data_injected_flag(tokens: Sequence[str], argv: Sequence[str]) -> str | None:
    """A token that only became a ``-flag`` after substitution.

    Tokenizing before substituting stops a value becoming a *new* token, but a bare
    ``{title}`` token whose value is service-controlled (``--upload-file=x``) still becomes a
    whole option token to the user's script. Flag it when the leading ``-`` came from the
    value, not the template. A literal flag like ``--opt={var}`` starts with ``-`` in the
    template itself and is the user's own, so it is never flagged.
    """
    for template, token in zip(tokens, argv, strict=False):
        if token.startswith("-") and not template.startswith("-"):
            return token
    return None


def build_context(
    title: Any,
    media_info: Any | None = None,
    *,
    filepath: Path | None = None,
    folder: Path | None = None,
    sidecars: Sequence[Path] = (),
    service: str = "",
    ids: dict[str, Any] | None = None,
    error: str = "",
) -> dict[str, str]:
    """Assemble the variable set for one output file.

    Metadata comes from the same naming context that produced the file's name, so
    ``{quality}`` and ``{hdr}`` always give the values of *this* file. That is what lets
    ``-q 1080,2160 -r HDR10,SDR`` label its four outputs correctly. downstream gives the
    season and the episode as plain numbers rather than in the filename's ``S01E05``
    form: the spacer and padding belong to the filename template, not to the data.
    """
    context: dict[str, str] = {}

    if media_info is None:
        media_info = _NO_MEDIA
    try:
        for key, value in title.build_template_context(media_info, show_service=True).items():
            context[key] = "" if value is None else str(value)
    except Exception as e:  # noqa: BLE001 - a naming quirk must never stop the download
        log.debug("Could not build post-script metadata context: %s", e)

    context["vcodec"] = context.get("video", "")
    context["acodec"] = context.get("audio", "")

    season = getattr(title, "season", None)
    number = getattr(title, "number", None)
    context["season"] = "" if season is None else str(season)
    context["episode"] = "" if number is None else str(number)
    part = getattr(title, "part", None)
    context["part"] = "" if part is None else str(part)
    context["episode_name"] = str(getattr(title, "name", "") or "") if season is not None else ""
    context["title_raw"] = str(getattr(title, "title", None) or getattr(title, "name", "") or "")
    context.setdefault("title", context["title_raw"].replace("$", "S"))
    context.setdefault("year", str(getattr(title, "year", "") or ""))
    context["title_id"] = str(getattr(title, "id", "") or "")
    context["service"] = service

    context["filepath"] = str(filepath) if filepath else ""
    context["filename"] = filepath.name if filepath else ""
    context["ext"] = filepath.suffix if filepath else ""
    context["folder"] = str(folder or (filepath.parent if filepath else ""))
    context["sidecars"] = SIDECAR_SEPARATOR.join(str(path) for path in sidecars)

    ids = ids or {}
    for name in ("tmdb", "imdb", "tvdb"):
        value = ids.get(name)
        context[name] = "" if value is None else str(value)

    context["error"] = error
    return context


def season_context(context: dict[str, str], folder: Path) -> dict[str, str]:
    """Blank the file-level variables so a season/album post-script describes the folder."""
    out = dict(context)
    for key in (
        "filepath",
        "filename",
        "ext",
        "sidecars",
        "episode",
        "part",
        "episode_name",
        "season_episode",
        "absolute",
        "date",
    ):
        out[key] = ""
    if out.get("album"):  # music: the album stands in for the season
        for key in ("track_number", "disc", "isrc"):
            if key in out:
                out[key] = ""
        out["title"] = out["title_raw"] = out["album"]
    return out | {"folder": str(folder)}


def child_env(context: dict[str, str], event: str, mode: str, pass_env: Sequence[str] = ()) -> dict[str, str]:
    """The whole environment a script runs with. Nothing else from ``os.environ`` reaches it."""
    env = {name: os.environ[name] for name in (*SAFE_ENV, *pass_env) if name in os.environ}
    metadata = {**context, "event": event, "mode": mode}
    for key, value in metadata.items():
        if re.fullmatch(r"\w+", key):
            env[f"DOWNSTREAM_{key.upper()}"] = str(value).replace("\0", "")  # NUL cannot cross exec
    return env


def _timeout(entry: dict[str, Any], command: str) -> float | None:
    if "timeout" not in entry:
        return DEFAULT_TIMEOUT
    value = entry["timeout"]
    if value is None or (not isinstance(value, bool) and value == 0):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            seconds = float(value)
        except OverflowError:  # an int too large for a float
            seconds = math.inf
        if math.isfinite(seconds):
            return seconds
    _warn_once(
        f"{command}\0timeout",
        "Ignoring invalid post_scripts timeout %r, using %ss (use 0 or null to disable)",
        value,
        DEFAULT_TIMEOUT,
    )
    return DEFAULT_TIMEOUT


def _pass_env(entry: dict[str, Any], command: str) -> tuple[str, ...]:
    raw = entry.get("pass_env")
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or not all(isinstance(name, str) and name for name in raw):
        _warn_once(f"{command}\0pass_env", "Ignoring malformed post_scripts pass_env %r: expected a list of names", raw)
        return ()
    return tuple(raw)


def _entries(event: str, mode: str, overrides: Sequence[str] = ()) -> Iterator[Entry]:
    """The entries to run for this event and mode. --postscript replaces the config list."""
    if overrides:
        if event == "success" and mode == "file":
            yield from (Entry(command) for command in overrides)
        return

    raw = config.post_scripts
    if isinstance(raw, (str, dict)):
        raw = [raw]
    elif not isinstance(raw, list):
        if raw:
            log.warning("Ignoring malformed post_scripts config: %r", raw)
        raw = []
    for entry in raw:
        if isinstance(entry, str):
            entry = {"command": entry}
        if not isinstance(entry, dict):
            log.warning("Ignoring malformed post_scripts entry: %r", entry)
            continue
        command = str(entry.get("command") or "").strip()
        if not command:
            continue
        entry_event = str(entry.get("event") or "success")
        entry_mode = str(entry.get("mode") or "file")
        if entry_event not in EVENTS or entry_mode not in MODES:
            _warn_once(
                command,
                "Ignoring post_scripts entry with unknown event/mode %r/%r (valid: %s / %s)",
                entry_event,
                entry_mode,
                "|".join(EVENTS),
                "|".join(MODES),
            )
            continue
        if entry_event != event or entry_mode != mode:
            continue
        yield Entry(command, bool(entry.get("wait", False)), _timeout(entry, command), _pass_env(entry, command))


def _kernel32() -> Any:
    """kernel32 with the Job Object calls typed, so a handle passes through ctypes whole."""
    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
    handle = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    kernel32.CreateJobObjectW.restype = handle
    kernel32.SetInformationJobObject.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    kernel32.AssignProcessToJobObject.argtypes = (handle, handle)
    kernel32.TerminateJobObject.argtypes = (handle, ctypes.c_uint32)
    kernel32.CloseHandle.argtypes = (handle,)
    return kernel32


def _ntdll() -> Any:
    """ntdll with NtResumeProcess typed: Popen closes the first thread's handle, so the whole process is resumed."""
    ntdll = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    ntdll.NtResumeProcess.argtypes = (ctypes.c_void_p,)
    ntdll.NtResumeProcess.restype = ctypes.c_long
    return ntdll


def _set_job_limits(kernel32: Any, job: int, flags: int) -> bool:
    info = _JobLimits(LimitFlags=flags)
    return bool(
        kernel32.SetInformationJobObject(job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info))
    )


def _job(proc: subprocess.Popen[bytes]) -> int | None:
    """Put a waited Windows script, launched suspended, in a Job Object, then start it.

    ``taskkill /T`` follows parent links and misses a grandchild whose parent already exited; a job
    holds every descendant whatever its ancestry, and joining before the script runs leaves no child
    outside it. The script starts whether or not it joined. None when Windows refuses a job: ``_stop``
    then falls back to ``taskkill``.
    """
    kernel32 = _kernel32()
    handle = int(proc._handle)  # type: ignore[attr-defined]
    job = None
    joined: int | None = None
    try:
        job = kernel32.CreateJobObjectW(None, None)
        if job and _set_job_limits(kernel32, job, KILL_ON_JOB_CLOSE) and kernel32.AssignProcessToJobObject(job, handle):
            joined = job
    finally:
        if job and not joined:
            kernel32.CloseHandle(job)
        try:
            failed = _ntdll().NtResumeProcess(handle)  # an NTSTATUS: 0 is success
        except BaseException:
            if joined:
                kernel32.CloseHandle(joined)  # KILL_ON_JOB_CLOSE is still set, so this ends the script
            proc.kill()
            raise
        if failed:
            log.warning("Could not start the post-script after creating it suspended; stopping it")
            proc.kill()
    if joined:
        return joined  # the caller owns it from here
    log.debug("Could not put the post-script in a job object; a timeout falls back to taskkill")
    return None


def _release(job: int, timed_out: bool) -> None:
    """Close a script's job, leaving what a script that exited on time still runs, as POSIX leaves its group.

    After a timeout ``KILL_ON_JOB_CLOSE`` stays set, so closing the job ends whatever ``_stop`` missed.
    """
    kernel32 = _kernel32()
    if not timed_out:
        _set_job_limits(kernel32, job, 0)
    kernel32.CloseHandle(job)


def _stop(proc: subprocess.Popen[bytes], job: int | None = None) -> None:
    """Stop a timed-out script and everything it started: SIGTERM to its group, then SIGKILL."""
    if os.name == "nt":
        # A job ends every process in it. /T reaches only those whose parent still runs; proc.kill() just the script.
        if job is None or not _kernel32().TerminateJobObject(job, 1):
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(  # nosec B603 B607
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=KILL_GRACE
                )
        proc.kill()
        proc.wait()
        return
    # start_new_session made the script its own group leader, so its pid is the group id. The script
    # stays unreaped until the SIGKILL: its zombie pins that id, so no signal can reach a group that
    # reused the number. The cost is the full grace, as a pinned group always looks occupied.
    with suppress(OSError):  # the group is already gone
        os.killpg(proc.pid, signal.SIGTERM)
    time.sleep(KILL_GRACE)
    with suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)  # also reaches children that outlived the script
    proc.wait()


def dispatch(event: str, mode: str, context: dict[str, str], overrides: Sequence[str] = ()) -> None:
    """Spawn every post-script configured for `event` and `mode`, or none when a signal stops the process. Never raises."""
    if process_exit.stopping():
        return
    for command, wait, timeout, pass_env in _entries(event, mode, overrides):
        try:
            tokens = tokenize(command)
        except ValueError as e:  # shlex: unbalanced quote in the command template
            log.warning("Skipping malformed post-script command (%s): %s", e, redact_path(command))
            continue
        argv = substitute(tokens, context)
        if not argv:
            continue
        injected = _data_injected_flag(tokens, argv)
        if injected is not None:
            log.warning(
                "Skipping post-script: a substituted value expands to the option-like token %r",
                redact_text(redact_path(injected)),
            )
            continue
        safe_command = redact_text(redact_path(shlex.join(argv)))
        log.debug("Running post-script: %s", safe_command)
        log_event(
            "post_script_dispatch",
            message=f"Running post-script for {event}/{mode}",
            context={"event": event, "mode": mode, "command": safe_command, "argc": len(argv)},
        )
        detach: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | (CREATE_SUSPENDED if wait else 0)}  # type: ignore[attr-defined]
            if os.name == "nt"
            else {"start_new_session": True}
        )
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, env=child_env(context, event, mode, pass_env), **detach
            )
        except (OSError, ValueError) as e:
            log.warning("Post-script failed to start (%s): %s", e, redact_text(redact_path(argv[0])))
            continue
        if wait:
            job, timed_out = None, False
            try:
                job = _job(proc) if os.name == "nt" else None
                with console.status(f"Waiting for post-script ({redact_path(argv[0])})...", spinner="dots"):
                    try:
                        rc = proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        _stop(proc, job)
                        log.warning(
                            "Post-script exceeded its %ss timeout and was stopped: %s",
                            f"{timeout:g}",
                            redact_text(redact_path(argv[0])),
                        )
                        log_event(
                            "post_script_timeout",
                            message=f"Post-script for {event}/{mode} timed out after {timeout:g}s",
                            context={"event": event, "mode": mode, "command": safe_command, "timeout": timeout},
                        )
                        continue
            finally:
                if job is not None:
                    _release(job, timed_out)
            log.debug("Post-script exited %s: %s", rc, safe_command)
            log_event(
                "post_script_exit",
                message=f"Post-script for {event}/{mode} exited {rc}",
                context={"event": event, "mode": mode, "command": safe_command, "returncode": rc},
            )
