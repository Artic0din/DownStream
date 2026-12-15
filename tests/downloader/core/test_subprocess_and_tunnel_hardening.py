"""Unit tests for subprocess cleanup/timeouts, mkvmerge progress parsing, tunnel handshake, and HTTP heartbeat (#314)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from aiohttp import web

from downstream.downloader.core import service_repo, tunnel
from downstream.downloader.core.api import http as api_http
from downstream.downloader.core.drm import decrypters
from downstream.downloader.core.tracks.tracks import Tracks


class _FakePopen:
    def __init__(self, lines: list[str], *, raise_on_line: int | None = None, returncode: int = 0) -> None:
        self._lines = list(lines)
        self._raise_on_line = raise_on_line
        self._read_count = 0
        self._returncode: int | None = None
        self._final_rc = returncode
        self.terminated = False
        self.killed = False
        self.waited = False
        self.stdout_closed = False
        self.stderr_closed = False

        class _Stream:
            def __init__(self, owner: _FakePopen, is_err: bool = False) -> None:
                self._owner = owner
                self._is_err = is_err

            def readline(self) -> str:
                if self._owner._raise_on_line is not None and self._owner._read_count == self._owner._raise_on_line:
                    raise KeyboardInterrupt("interrupted")
                self._owner._read_count += 1
                if self._owner._lines:
                    return self._owner._lines.pop(0)
                return ""

            def close(self) -> None:
                if self._is_err:
                    self._owner.stderr_closed = True
                else:
                    self._owner.stdout_closed = True

        self.stdout = _Stream(self, is_err=False)
        self.stderr = _Stream(self, is_err=True)

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        if self._returncode is None:
            self._returncode = self._final_rc
        return self._returncode


def test_mkvmerge_progress_ignores_non_progress_lines_containing_word_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Warnings or filenames containing 'progress' must not crash mkvmerge progress parsing."""
    from downstream.downloader.core.tracks.chapter import Chapter

    monkeypatch.setattr("downstream.downloader.core.tracks.tracks.binaries.MKVToolNix", Path("/usr/bin/mkvmerge"))
    out_file = tmp_path / "out.mkv"
    fake_proc = _FakePopen(
        [
            "#GUI#warning In progress (2024).mkv has weird timestamps\n",
            "Muxing file: work_in_progress.mp4\n",
            "#GUI#progress 42%\n",
            "#GUI#progress 100%\n",
        ]
    )
    removed_chapters: list[Path] = []

    def fake_popen(cmd: list[Any], *_a: Any, **_kw: Any) -> _FakePopen:
        # Remove the generated chapters file before mux() reaches its finally cleanup,
        # proving chapters_path.unlink(missing_ok=True) handles already-missing files.
        for idx, arg in enumerate(cmd):
            if str(arg) == "--chapters" and idx + 1 < len(cmd):
                chap_path = Path(cmd[idx + 1])
                if chap_path.exists():
                    chap_path.unlink()
                    removed_chapters.append(chap_path)
        return fake_proc

    monkeypatch.setattr("downstream.downloader.core.tracks.tracks.subprocess.Popen", fake_popen)

    updates: list[tuple[int, int]] = []
    tracks = Tracks()
    tracks.add(Chapter(timestamp="00:00:00.000", name="Intro"))
    _, rc, errors = tracks.mux(
        "Title",
        delete=False,
        progress=lambda total=100, completed=0: updates.append((total, completed)),  # type: ignore[arg-type]
        output_path=out_file,
    )
    assert rc == 0
    assert len(removed_chapters) == 1
    assert not removed_chapters[0].exists()
    assert updates == [(100, 42), (100, 100)]
    assert len(errors) == 1
    assert fake_proc.stdout_closed is True


def test_mkvmerge_terminates_process_on_interrupt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("downstream.downloader.core.tracks.tracks.binaries.MKVToolNix", Path("/usr/bin/mkvmerge"))
    fake_proc = _FakePopen(["#GUI#progress 10%\n", "#GUI#progress 20%\n"], raise_on_line=1)
    monkeypatch.setattr("downstream.downloader.core.tracks.tracks.subprocess.Popen", lambda *_a, **_kw: fake_proc)

    tracks = Tracks()
    with pytest.raises(KeyboardInterrupt):
        tracks.mux("Title", delete=False, output_path=tmp_path / "out.mkv")

    assert fake_proc.terminated is True
    assert fake_proc.waited is True
    assert fake_proc.stdout_closed is True


def test_shaka_decrypt_terminates_process_on_interrupt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(decrypters.binaries, "ShakaPackager", Path("/usr/bin/shaka-packager"))
    monkeypatch.setattr(decrypters.config.directories, "temp", tmp_path)
    src = tmp_path / "video.mp4"
    src.write_bytes(b"encrypted")

    fake_proc = _FakePopen(["line 1\n", "line 2\n"], raise_on_line=1)
    monkeypatch.setattr(decrypters.subprocess, "Popen", lambda *_a, **_kw: fake_proc)

    with pytest.raises(KeyboardInterrupt):
        decrypters.shaka_decrypt(src, "label=:key_id=00:key=11")

    assert fake_proc.terminated is True
    assert fake_proc.waited is True
    assert fake_proc.stderr_closed is True


def test_service_repo_git_calls_pass_timeout_no_prompt_and_double_dash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    captured: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append((list(args), dict(kw)))
        return subprocess.CompletedProcess(args, 0, b"deadbeef\n", b"")

    monkeypatch.setattr(service_repo.subprocess, "run", fake_run)

    dest = tmp_path / "repo"
    service_repo.shallow_clone("https://github.com/owner/repo", "main", dest)
    args, kw = captured[0]
    assert "--" in args
    dash_idx = args.index("--")
    assert args[dash_idx + 1] == "https://github.com/owner/repo"
    assert kw.get("timeout") is not None and kw["timeout"] > 0
    assert kw.get("env", {}).get("GIT_TERMINAL_PROMPT") == "0"

    captured.clear()
    service_repo.head_of(dest, "HEAD")
    _, local_kw = captured[0]
    assert local_kw.get("timeout") is not None and local_kw["timeout"] > 0
    assert local_kw.get("env", {}).get("GIT_TERMINAL_PROMPT") == "0"


def test_service_repo_shallow_clone_cleans_dest_on_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    dest = tmp_path / "half-cloned"

    def timeout_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "partial").write_text("x")
        raise subprocess.TimeoutExpired(args, kw.get("timeout", 1))

    monkeypatch.setattr(service_repo.subprocess, "run", timeout_run)
    result = service_repo.clone("https://github.com/owner/repo", None, dest, tmp_path / "stamp")
    assert result is None
    assert not dest.exists()


def test_service_repo_is_dirty_fails_closed_on_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(service_repo.binaries, "Git", "git")

    def timeout_run(args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(args, kw.get("timeout", 1))

    monkeypatch.setattr(service_repo.subprocess, "run", timeout_run)
    assert service_repo.is_dirty(tmp_path) is True


@pytest.mark.asyncio
async def test_tunnel_accept_times_out_stalled_socks5_handshake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnel, "HANDSHAKE_TIMEOUT", 0.05)
    t = tunnel.Tunnel("tid", "owner")

    reader = asyncio.StreamReader()  # never receives any bytes -> stalls on readexactly(2)
    writer = MagicMock()
    writer.close = MagicMock()

    await asyncio.wait_for(t.accept(reader, writer), timeout=1.0)
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_tunnel_accept_closes_writer_on_cancel_during_handshake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnel, "HANDSHAKE_TIMEOUT", 10.0)
    t = tunnel.Tunnel("tid", "owner")

    reader = asyncio.StreamReader()
    writer = MagicMock()
    writer.close = MagicMock()

    task = asyncio.create_task(t.accept(reader, writer))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_tunnel_accept_does_not_swallow_cancelled_error() -> None:
    t = tunnel.Tunnel("tid", "owner")

    class FakeWS:
        closed = False

        async def send_bytes(self, _data: bytes) -> None:
            return None

    link = tunnel.Link(FakeWS())  # type: ignore[arg-type]
    t.link = link
    t.linked.set()

    reader = asyncio.StreamReader()
    # Valid SOCKS5 greeting (v5, 1 method: user/pass=2), auth (v1, user=tid, pass=secret), CONNECT 1.2.3.4:80
    payload = (
        b"\x05\x01\x02"
        + b"\x01"
        + bytes([len(t.id)])
        + t.id.encode()
        + bytes([len(t.secret)])
        + t.secret.encode()
        + b"\x05\x01\x00\x01\x01\x02\x03\x04\x00\x50"
    )
    reader.feed_data(payload)
    writer = MagicMock()
    writer.write = MagicMock()
    writer.close = MagicMock()

    task = asyncio.create_task(t.accept(reader, writer))
    # Wait until accept has registered a pending OPEN future.
    for _ in range(50):
        if t.pending:
            break
        await asyncio.sleep(0.01)
    assert t.pending

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not t.pending
    writer.close.assert_called()


@pytest.mark.asyncio
async def test_heartbeat_cancels_handler_task_when_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_http, "HEARTBEAT_INTERVAL", 0.05)
    cancelled = asyncio.Event()

    async def slow_handler(_request: web.Request) -> web.StreamResponse:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return web.json_response({"ok": True})

    wrapped = api_http.heartbeat(slow_handler)
    req = MagicMock()
    req.path = "/api/test"
    req.app = {}
    req.headers = {}

    task = asyncio.create_task(wrapped(req))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set(), "heartbeat wrapper must cancel underlying handler task on CancelledError"


@pytest.mark.asyncio
async def test_heartbeat_retrieves_exception_after_client_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_http, "HEARTBEAT_INTERVAL", 0.02)
    release = asyncio.Event()
    unretrieved: list[dict[str, Any]] = []

    loop = asyncio.get_running_loop()
    orig_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unretrieved.append(ctx))

    class DisconnectingStreamResponse(web.StreamResponse):
        async def prepare(self, request: web.BaseRequest) -> Any:
            return None

        async def write(self, data: bytes) -> None:
            raise ConnectionResetError("client gone")

    monkeypatch.setattr(api_http.web, "StreamResponse", DisconnectingStreamResponse)

    raised_after_disconnect = asyncio.Event()

    async def failing_handler(_request: web.Request) -> web.StreamResponse:
        await release.wait()
        raised_after_disconnect.set()
        raise RuntimeError("boom after disconnect")

    wrapped = api_http.heartbeat(failing_handler)
    req = MagicMock()
    req.path = "/api/test"
    req.app = {}
    req.headers = {}

    try:
        await wrapped(req)
        release.set()
        await asyncio.wait_for(raised_after_disconnect.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        # Force GC so any unretrieved task exception would be reported to the loop handler.
        import gc

        gc.collect()
        assert raised_after_disconnect.is_set()
        assert unretrieved == [], f"Detached heartbeat task leaked unretrieved exception: {unretrieved}"
    finally:
        loop.set_exception_handler(orig_handler)
