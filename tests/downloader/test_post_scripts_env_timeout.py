"""Post-scripts run with a scrubbed environment, and a waited script cannot hang the run."""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import downstream.downloader.core.utils.post_scripts as ps
from downstream.downloader.core.config import config
from downstream.downloader.core.utils.post_scripts import DEFAULT_TIMEOUT, SAFE_ENV, _entries, dispatch

SECRETS = {
    "API_TOKEN": "tok-123",
    "VAULT_PASSWORD": "hunter2",
    "HTTPS_PROXY": "http://user:pw@proxy:8080",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "DOWNSTREAM_DL_API_KEY": "parent-downstream-key",
}

posix_only = pytest.mark.skipif(os.name == "nt", reason="process groups and signals are POSIX")


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch):
    monkeypatch.setattr(ps, "_warned_entries", set())


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(ps, "log_event", lambda name, message="", context=None, **kw: seen.append((name, context)))
    return seen


def _py(tmp_path: Path, name: str, source: str, *args: str) -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(source, encoding="utf-8")
    return " ".join(f'"{part}"' for part in (sys.executable, script, *args))


def _child_environ(monkeypatch, tmp_path: Path, entry: dict, overrides: tuple[str, ...] = ()) -> dict[str, str]:
    out = tmp_path / "env.json"
    command = _py(
        tmp_path, "dump", "import json, os, sys\nopen(sys.argv[1], 'w').write(json.dumps(dict(os.environ)))\n", str(out)
    )
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MY_VAR", "forwarded")
    # With overrides the configured entry must not run: it cannot start, so only the override writes `out`.
    configured = "downstream-configured-entry-must-not-run" if overrides else command
    monkeypatch.setattr(config, "post_scripts", [{"command": configured, "wait": True, **entry}])
    context = {"title": "Show", "season": "1", "filepath": "/out/Show.mkv"}
    dispatch("success", "file", context, (command,) if overrides else ())
    for _ in range(100):  # --postscript entries never wait, so give the child a moment to write
        if out.exists() and out.stat().st_size:
            break
        time.sleep(0.05)
    return json.loads(out.read_text(encoding="utf-8"))


def test_parent_secrets_never_reach_a_post_script(monkeypatch, tmp_path):
    env = _child_environ(monkeypatch, tmp_path, {})
    for name in (*SECRETS, "MY_VAR"):
        assert name not in env, name
    assert "parent-downstream-key" not in env.values()


def test_safe_variables_and_downstream_metadata_are_passed(monkeypatch, tmp_path):
    monkeypatch.setenv("TZ", "Australia/Melbourne")
    env = _child_environ(monkeypatch, tmp_path, {})
    assert env["PATH"] == os.environ["PATH"]
    assert env["TZ"] == "Australia/Melbourne"
    assert env["DOWNSTREAM_TITLE"] == "Show"
    assert env["DOWNSTREAM_SEASON"] == "1"
    assert env["DOWNSTREAM_FILEPATH"] == "/out/Show.mkv"
    assert env["DOWNSTREAM_EVENT"] == "success"
    assert env["DOWNSTREAM_MODE"] == "file"
    # macOS adds __CF_USER_TEXT_ENCODING to every process it starts; nothing else may appear.
    extra = {n for n in env if n not in SAFE_ENV and not n.startswith("DOWNSTREAM_")} - {"__CF_USER_TEXT_ENCODING"}
    assert extra == set(), extra


def test_pass_env_forwards_only_the_named_variables(monkeypatch, tmp_path):
    env = _child_environ(monkeypatch, tmp_path, {"pass_env": ["MY_VAR", "NOT_SET_ANYWHERE"]})
    assert env["MY_VAR"] == "forwarded"
    assert "NOT_SET_ANYWHERE" not in env
    for name in SECRETS:
        assert name not in env, name


def test_postscript_override_commands_are_scrubbed_too(monkeypatch, tmp_path):
    env = _child_environ(monkeypatch, tmp_path, {}, overrides=("placeholder",))
    for name in (*SECRETS, "MY_VAR"):
        assert name not in env, name
    assert env["DOWNSTREAM_TITLE"] == "Show"


def test_child_env_drops_nul_and_parent_downstream_variables(monkeypatch):
    monkeypatch.setenv("DOWNSTREAM_DL_API_KEY", "parent")
    env = ps.child_env({"title": "a\0b", "bad key": "x"}, "failure", "file")
    assert env["DOWNSTREAM_TITLE"] == "ab"
    assert "DOWNSTREAM_DL_API_KEY" not in env
    assert not any(" " in name for name in env)


@pytest.mark.parametrize(
    "entry,timeout",
    [
        ({}, DEFAULT_TIMEOUT),
        ({"timeout": 30}, 30.0),
        ({"timeout": 0.5}, 0.5),
        ({"timeout": 0}, None),
        ({"timeout": None}, None),
    ],
)
def test_timeout_config(monkeypatch, entry, timeout):
    monkeypatch.setattr(config, "post_scripts", [{"command": "x.py", **entry}])
    assert [e.timeout for e in _entries("success", "file")] == [timeout]


@pytest.mark.parametrize(
    "bad", ["soon", True, -5, [1], float("inf"), float("nan"), 10**400], ids=lambda value: repr(value)[:12]
)
def test_invalid_timeout_falls_back_to_the_default_and_warns_once(monkeypatch, caplog, bad):
    monkeypatch.setattr(config, "post_scripts", [{"command": "x.py", "timeout": bad}])
    for _ in range(3):
        assert [e.timeout for e in _entries("success", "file")] == [DEFAULT_TIMEOUT]
    assert caplog.text.count("invalid post_scripts timeout") == 1


@pytest.mark.parametrize(
    "raw,expected,warns",
    [
        (None, (), False),
        (["A", "B"], ("A", "B"), False),
        ("A", ("A",), False),
        (42, (), True),
        (False, (), True),
        (0, (), True),
        ("", (), True),
        (["A", 3], (), True),
    ],
)
def test_pass_env_config(monkeypatch, caplog, raw, expected, warns):
    monkeypatch.setattr(config, "post_scripts", [{"command": "x.py", "pass_env": raw}])
    assert [e.pass_env for e in _entries("success", "file")] == [expected]
    assert ("malformed post_scripts pass_env" in caplog.text) is warns


def test_hanging_waited_script_is_stopped_and_the_run_continues(monkeypatch, tmp_path, caplog, events):
    command = _py(tmp_path, "hang", "import time\ntime.sleep(60)\n") + " --token=SECRET-IN-ARGS"
    monkeypatch.setattr(config, "post_scripts", [{"command": command, "wait": True, "timeout": 0.5}])
    start = time.monotonic()
    dispatch("success", "file", {})  # must not raise
    elapsed = time.monotonic() - start
    assert 0.5 <= elapsed < 10
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("exceeded its 0.5s timeout" in message for message in warnings), warnings
    assert not any("SECRET-IN-ARGS" in message for message in warnings)
    assert [name for name, _ in events] == ["post_script_dispatch", "post_script_timeout"]
    assert events[1][1]["timeout"] == 0.5


@posix_only
@pytest.mark.parametrize("ignores_sigterm", [False, True])
def test_timeout_kills_the_whole_process_group(monkeypatch, tmp_path, ignores_sigterm):
    monkeypatch.setattr(ps, "KILL_GRACE", 0.3)
    ready, survived = tmp_path / "ready", tmp_path / "survived"
    lifetime = 4  # seconds the grandchild lives past `ready`: longer than the timeout, so only a kill stops it
    ignore = "signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignores_sigterm else ""
    grandchild = (
        f"import signal, time; {ignore}open({str(ready)!r}, 'w').close(); "
        f"time.sleep({lifetime}); open({str(survived)!r}, 'w').close()"
    )
    parent = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {grandchild!r}])\ntime.sleep(60)\n"
    monkeypatch.setattr(
        config, "post_scripts", [{"command": _py(tmp_path, "parent", parent), "wait": True, "timeout": 3}]
    )
    dispatch("success", "file", {})
    assert ready.exists(), "the grandchild never started, so the test proves nothing"
    time.sleep(max(0.0, ready.stat().st_mtime + lifetime + 0.5 - time.time()))
    assert not survived.exists(), "a process the script started outlived the timeout"


@posix_only
def test_a_script_that_ignores_sigterm_is_killed(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(ps, "KILL_GRACE", 0.3)
    stubborn = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n"
    monkeypatch.setattr(
        config, "post_scripts", [{"command": _py(tmp_path, "stubborn", stubborn), "wait": True, "timeout": 1}]
    )
    start = time.monotonic()
    dispatch("success", "file", {})
    assert time.monotonic() - start < 10
    assert "exceeded its 1s timeout" in caplog.text


@posix_only
def test_the_script_stays_unreaped_until_its_group_is_killed(monkeypatch):
    monkeypatch.setattr(ps, "KILL_GRACE", 0.2)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    sent, killpg = [], os.killpg

    def record(pgid, sig):
        sent.append((sig, proc.returncode))  # a reaped leader frees its pid for another group to reuse
        killpg(pgid, sig)

    monkeypatch.setattr(ps.os, "killpg", record)
    ps._stop(proc)
    assert sent == [(signal.SIGTERM, None), (signal.SIGKILL, None)]
    assert proc.returncode is not None


def test_timeout_kills_a_grandchild_whose_parent_already_exited(monkeypatch, tmp_path):
    """Issue #96: on Windows taskkill /T misses an orphan, so only the job object reaches it."""
    monkeypatch.setattr(ps, "KILL_GRACE", 0.3)
    ready, survived = tmp_path / "ready", tmp_path / "survived"
    lifetime = 4  # seconds the grandchild lives past `ready`: longer than the timeout, so only a kill stops it
    grandchild = (
        f"import time; open({str(ready)!r}, 'w').close(); time.sleep({lifetime}); open({str(survived)!r}, 'w').close()"
    )
    detached = "{'creationflags': 0x208} if os.name == 'nt' else {}"  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    launcher = f"import os, subprocess, sys; subprocess.Popen([sys.executable, '-c', {grandchild!r}], **({detached}))"
    script = f"import subprocess, sys, time\nsubprocess.run([sys.executable, '-c', {launcher!r}])\ntime.sleep(60)\n"
    monkeypatch.setattr(
        config, "post_scripts", [{"command": _py(tmp_path, "script", script), "wait": True, "timeout": 3}]
    )
    dispatch("success", "file", {})
    assert ready.exists(), "the grandchild never started, so the test proves nothing"
    time.sleep(max(0.0, ready.stat().st_mtime + lifetime + 0.5 - time.time()))
    assert not survived.exists(), "a process whose parent had exited outlived the timeout"


JOB = 0x1F0


class _Kernel32:
    """Stands in for kernel32 off Windows: records each Job Object call and answers it from `results`."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.results: dict[str, object] = {"CreateJobObjectW": JOB, "NtResumeProcess": 0}

    def __getattr__(self, name: str):
        def call(*args):
            if name == "SetInformationJobObject":  # record the flags the struct carries, not its pointer
                job, info_class, info, size = args
                args = (job, info_class, info._obj.LimitFlags, size)
            self.calls.append((name, *args))
            result = self.results.get(name, 1)
            if isinstance(result, BaseException):
                raise result
            return result

        return call


class _Proc:
    pid, _handle = 4321, 0x2A

    def __init__(self, hangs: bool = False) -> None:
        self.hangs, self.killed = hangs, False

    def wait(self, timeout: float | None = None) -> int:
        if self.hangs and not self.killed and timeout is not None:
            raise subprocess.TimeoutExpired("script", timeout)
        return 0

    def kill(self) -> None:
        self.killed = True


@pytest.fixture
def windows(monkeypatch) -> _Kernel32:
    kernel32 = _Kernel32()
    monkeypatch.setattr(ps.os, "name", "nt")
    monkeypatch.setattr(ps, "_kernel32", lambda: kernel32)
    monkeypatch.setattr(ps, "_ntdll", lambda: kernel32)
    monkeypatch.setattr(ps.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    return kernel32


@pytest.fixture
def taskkills(monkeypatch) -> list[list[str]]:
    runs: list[list[str]] = []
    monkeypatch.setattr(ps.subprocess, "run", lambda argv, **kw: runs.append(argv))
    return runs


def _set_limits(flags: int) -> tuple:
    return ("SetInformationJobObject", JOB, 9, flags, ctypes.sizeof(ps._JobLimits))


JOINED = [("CreateJobObjectW", None, None), _set_limits(0x2000), ("AssignProcessToJobObject", JOB, 0x2A)]
RESUME = ("NtResumeProcess", 0x2A)


def _popen(monkeypatch, proc: _Proc) -> list[dict]:
    launches: list[dict] = []
    monkeypatch.setattr(ps.subprocess, "Popen", lambda argv, **kw: launches.append(kw) or proc)
    return launches


def test_job_limits_match_the_windows_struct_layout():
    # sizeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION) is 144 on 64-bit Windows and 112 on 32-bit.
    assert ctypes.sizeof(ps._JobLimits) == (144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)
    assert ps._JobLimits.LimitFlags.offset == 16


@pytest.mark.parametrize("hangs,terminates", [(False, True), (True, True), (True, False)])
def test_windows_waited_script_runs_in_a_kill_on_close_job(monkeypatch, windows, taskkills, events, hangs, terminates):
    proc = _Proc(hangs)
    launches = _popen(monkeypatch, proc)
    windows.results["TerminateJobObject"] = int(terminates)
    monkeypatch.setattr(config, "post_scripts", [{"command": "script.cmd", "wait": True, "timeout": 1}])
    dispatch("success", "file", {})
    assert launches[0]["creationflags"] == 0x200 | ps.CREATE_SUSPENDED
    assert windows.calls == [
        *JOINED,
        RESUME,  # the script runs only once it is in the job, so no child it starts escapes
        # On time, it keeps what it started running, as on POSIX. After a timeout KILL_ON_JOB_CLOSE
        # stays set, so closing the job ends whatever a failed TerminateJobObject and taskkill /T missed.
        *([("TerminateJobObject", JOB, 1)] if hangs else [_set_limits(0)]),
        ("CloseHandle", JOB),
    ]
    assert taskkills == ([] if terminates else [["taskkill", "/F", "/T", "/PID", "4321"]])
    assert proc.killed is hangs
    assert events[-1][0] == ("post_script_timeout" if hangs else "post_script_exit")


def test_windows_fire_and_forget_script_gets_no_job(monkeypatch, windows, events):
    launches = _popen(monkeypatch, _Proc())
    monkeypatch.setattr(config, "post_scripts", [{"command": "script.cmd"}])
    dispatch("success", "file", {})
    assert launches[0]["creationflags"] == 0x200
    assert windows.calls == []


@pytest.mark.parametrize(
    "refused,calls",
    [
        ("CreateJobObjectW", [("CreateJobObjectW", None, None), RESUME]),
        ("SetInformationJobObject", [*JOINED[:2], ("CloseHandle", JOB), RESUME]),
        ("AssignProcessToJobObject", [*JOINED, ("CloseHandle", JOB), RESUME]),
    ],
)
def test_windows_job_refused_closes_it_and_still_starts_the_script(windows, refused, calls):
    windows.results[refused] = None if refused == "CreateJobObjectW" else 0
    proc = _Proc()
    assert ps._job(proc) is None
    assert windows.calls == calls
    assert not proc.killed


def test_windows_interrupted_job_setup_closes_the_job_and_starts_the_script(windows):
    windows.results["AssignProcessToJobObject"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        ps._job(_Proc())
    assert windows.calls == [*JOINED, ("CloseHandle", JOB), RESUME]


def test_windows_interrupt_entering_the_wait_still_releases_the_job(monkeypatch, windows, events):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    _popen(monkeypatch, _Proc())
    monkeypatch.setattr(ps.console, "status", interrupted)
    monkeypatch.setattr(config, "post_scripts", [{"command": "script.cmd", "wait": True}])
    with pytest.raises(KeyboardInterrupt):
        dispatch("success", "file", {})
    assert windows.calls == [*JOINED, RESUME, _set_limits(0), ("CloseHandle", JOB)]


def test_windows_script_that_cannot_resume_is_killed_not_left_suspended(windows):
    windows.results["NtResumeProcess"] = 0xC0000022  # STATUS_ACCESS_DENIED
    proc = _Proc()
    assert ps._job(proc) == JOB
    assert proc.killed


def test_windows_interrupt_while_resuming_kills_the_script_and_closes_its_job(windows):
    windows.results["NtResumeProcess"] = KeyboardInterrupt()
    proc = _Proc()
    with pytest.raises(KeyboardInterrupt):
        ps._job(proc)
    assert windows.calls == [*JOINED, RESUME, ("CloseHandle", JOB)]  # KILL_ON_JOB_CLOSE still set
    assert proc.killed


def test_windows_timeout_terminates_the_job(windows, taskkills):
    proc = _Proc()
    ps._stop(proc, JOB)
    assert windows.calls == [("TerminateJobObject", JOB, 1)]
    assert taskkills == []
    assert proc.killed


@pytest.mark.parametrize("job", [None, JOB])
def test_windows_timeout_without_a_working_job_falls_back_to_taskkill(windows, taskkills, job):
    windows.results["TerminateJobObject"] = 0
    proc = _Proc()
    ps._stop(proc, job)
    assert taskkills == [["taskkill", "/F", "/T", "/PID", "4321"]]
    assert proc.killed


@pytest.mark.parametrize("disabled", [{"timeout": 0}, {"timeout": None}])
def test_timeout_zero_or_null_disables_it(monkeypatch, tmp_path, caplog, events, disabled):
    caplog.set_level("DEBUG", logger="post-script")
    monkeypatch.setattr(ps, "DEFAULT_TIMEOUT", 0.1)  # the default alone would stop this script
    command = _py(tmp_path, "slow", "import sys, time\ntime.sleep(0.5)\nsys.exit(3)\n")
    monkeypatch.setattr(config, "post_scripts", [{"command": command, "wait": True, **disabled}])
    dispatch("success", "file", {})
    assert "Post-script exited 3" in caplog.text
    assert "exceeded" not in caplog.text
    assert [name for name, _ in events] == ["post_script_dispatch", "post_script_exit"]


def test_the_default_timeout_applies_when_none_is_set(monkeypatch, tmp_path, events):
    monkeypatch.setattr(ps, "DEFAULT_TIMEOUT", 0.3)
    command = _py(tmp_path, "hang", "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(config, "post_scripts", [{"command": command, "wait": True}])
    dispatch("success", "file", {})
    assert [name for name, _ in events] == ["post_script_dispatch", "post_script_timeout"]
