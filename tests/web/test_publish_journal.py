"""A kill part way through publishing a multi-file direct download is settled from its journal (#204)."""

from __future__ import annotations

import importlib
import json
import shutil
from pathlib import Path

import pytest

from downstream.web import jobs

FILES = ("movie.mkv", "movie.en.srt", "movie.fr.srt")


class Killed(BaseException):
    """Stands in for SIGKILL: nothing in the publish loop catches it, so the loop just stops."""


@pytest.fixture
def env(tmp_path, monkeypatch):
    downloads = tmp_path / "dl"
    downloads.mkdir()
    (tmp_path / "config.yaml").write_text("defaults: {}\nseries: {}\n", encoding="utf-8")
    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setenv("SONARR_URL", "http://sonarr")
    monkeypatch.setenv("SONARR_API_KEY", "k")
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    monkeypatch.setenv("DOWNLOADS", str(downloads))
    import downstream.web.sync as sync

    sync = importlib.reload(sync)
    out = downloads / "target"
    out.mkdir()
    for name in FILES[:2]:
        (out / name).write_bytes(f"old {name}".encode())
    stage = downloads / ".downstream-staging" / "run-204"
    stage.mkdir(parents=True)
    for name in FILES:
        (stage / name).write_bytes(f"new {name}".encode())
    req = jobs.DirectDownloadRequest(
        "RTLP", "m204", (jobs.DirectItemRequest("a", None, "A"),), output_dir=str(out)
    ).to_normalized_request(downloads)
    store = sync.job_store()
    batch = store.admit(req).job_id
    run = sync.EpisodeRun(
        {},
        {"service": "RTLP"},
        "direct",
        batch=batch,
        direct_child=store.get_job(batch).children[0],
        coordinator=sync.COORDINATOR,
    )
    yield sync, run, stage, out
    run.finish("failed", "cleanup")


def _publish(sync, run, stage, out):
    return sync._publish_staged_direct_outputs(
        run, stage, out, [FILES[0]], str(stage), require_video=True, policy="replace"
    )


def _kill_on_move(sync, monkeypatch, nth: int, *, after: bool = False, copy_only: bool = False) -> None:
    real = sync._move_with_exdev_fallback
    calls = 0

    def move(src: Path, dst: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == nth and copy_only:
            shutil.copy2(src, dst)  # an EXDEV copy landed but the source was not yet removed
            raise Killed
        if calls == nth and not after:
            raise Killed
        real(src, dst)
        if calls == nth:
            raise Killed

    monkeypatch.setattr(sync, "_move_with_exdev_fallback", move)


def _contents(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted(folder.iterdir()) if p.is_file()}


def test_kill_mid_publish_then_cleanup_restores_destination(env, monkeypatch):
    sync, run, stage, out = env
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    # The kill left a partial set: the first file is new, the second original sits in the backup folder.
    assert journal.is_file()
    assert _contents(out) == {"movie.mkv": "new movie.mkv"}

    sync._discard_staging(stage, sync.COORDINATOR)

    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}
    assert not stage.exists() and not journal.exists()


def test_kill_mid_publish_then_resume_publishes_every_file(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, 3)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)

    outcome, published = _publish(sync, run, stage, out)

    assert outcome == "downloaded"
    assert sorted(published) == sorted(str(out / name) for name in FILES)
    assert _contents(out) == {name: f"new {name}" for name in FILES}
    assert not [p for p in (stage / ".backup").rglob("*") if p.is_file()]
    assert not sync._publish_journal_path(stage, sync.COORDINATOR).exists()


def test_kill_after_last_move_keeps_the_finished_publish(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, len(FILES), after=True)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)
    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file()

    # Every file reached its destination, so recovery keeps it and reports it instead of undoing it.
    outcome, published = _publish(sync, run, stage, out)
    assert outcome == "downloaded"
    assert sorted(published) == sorted(str(out / name) for name in FILES)
    sync._discard_staging(stage, sync.COORDINATOR)
    assert _contents(out) == {name: f"new {name}" for name in FILES}
    assert not stage.exists()


def test_kill_between_cross_device_copy_and_source_removal(env, monkeypatch):
    sync, run, stage, out = env
    _kill_on_move(sync, monkeypatch, 2, copy_only=True)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    assert (out / FILES[1]).read_text() == f"new {FILES[1]}" and (stage / FILES[1]).exists()

    sync._discard_staging(stage, sync.COORDINATOR)

    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}


def test_kill_before_backup_never_takes_the_original(env, monkeypatch):
    sync, run, stage, out = env
    # The staged sidecar has the same size and time as the original it would replace.
    original = out / FILES[1]
    original.write_bytes((stage / FILES[1]).read_bytes().replace(b"new", b"old"))
    shutil.copystat(stage / FILES[1], original)
    real_replace = sync.os.replace

    def replace(src, dst):
        if Path(src) == original:
            raise Killed
        return real_replace(src, dst)

    monkeypatch.setattr(sync.os, "replace", replace)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync.os, "replace", real_replace)

    sync._discard_staging(stage, sync.COORDINATOR)

    assert original.read_text() == f"old {FILES[1]}"
    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}


def test_journal_naming_paths_outside_downloads_is_refused(env, tmp_path):
    sync, run, stage, out = env
    victim = tmp_path / "elsewhere.txt"
    victim.write_text("keep")
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    journal.parent.mkdir(parents=True, exist_ok=True)
    stamp = victim.stat()
    entry = {
        "src": str(stage.resolve() / "x"),
        "dst": str(victim),
        "had_original": False,
        "backups": [],
        "size": stamp.st_size,
        "mtime": stamp.st_mtime,
    }
    journal.write_text(json.dumps([entry]))

    with pytest.raises(sync.JobFailed, match="interrupted publish"):
        _publish(sync, run, stage, out)
    sync._discard_staging(stage, sync.COORDINATOR)

    assert victim.read_text() == "keep" and stage.exists() and journal.exists()
