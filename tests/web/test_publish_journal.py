"""A kill part way through publishing a multi-file direct download is settled from its journal (#204)."""

from __future__ import annotations

import errno
import importlib
import json
import os
import shutil
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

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
    stage = downloads / ".downstream-staging" / run.id  # as _submit_direct names it
    stage.mkdir(parents=True)
    for name in FILES:
        (stage / name).write_bytes(f"new {name}".encode())
    yield sync, run, stage, out
    run.finish("failed", "cleanup")


def _publish(sync, run, stage, out):
    return sync._publish_staged_direct_outputs(
        run, stage, out, [FILES[0]], str(stage), require_video=True, policy="replace"
    )


def _kill_on_move(sync, monkeypatch, nth: int, *, after: bool = False, copy_only: bool = False) -> None:
    real = sync._move_with_exdev_fallback
    calls = 0

    def move(src: Path, dst: Path, on_copy=None) -> None:
        nonlocal calls
        calls += 1
        if calls == nth and copy_only:
            with monkeypatch.context() as m:  # the real cross-device path, killed after the copy lands
                _cross_device(sync, m, kill_at=src)
                real(src, dst, on_copy)
        if calls == nth and not after:
            raise Killed
        real(src, dst, on_copy)
        if calls == nth:
            raise Killed

    monkeypatch.setattr(sync, "_move_with_exdev_fallback", move)


def _cross_device(sync, m, *, kill_at: Path) -> None:
    """Every rename out of ``kill_at``'s folder crosses a filesystem, and removing ``kill_at`` is a kill."""
    real_replace, real_unlink = sync.os.replace, Path.unlink

    def replace(src, dst):
        if Path(src).parent == kill_at.parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    def unlink(self, missing_ok=False):
        if self == kill_at:
            raise Killed
        return real_unlink(self, missing_ok=missing_ok)

    m.setattr(sync.os, "replace", replace)
    m.setattr(Path, "unlink", unlink)


def _marked_done(sync, stage: Path) -> bool:
    """The publish finished; its journal stays as its record until the run's outcome is saved."""
    return all(
        entry.get("done") for entry in json.loads(sync._publish_journal_path(stage, sync.COORDINATOR).read_text())
    )


def _contents(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted(folder.iterdir()) if p.is_file()}


def test_kill_mid_publish_then_cleanup_restores_destination(env, monkeypatch):
    sync, run, stage, out = env
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    # The kill left a partial set: the first file is new, the second original sits in its backup.
    assert journal.is_file()
    assert (out / "movie.mkv").read_text() == "new movie.mkv" and not (out / "movie.en.srt").exists()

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
    assert not list(out.glob(".downstream-backup-*"))
    assert _marked_done(sync, stage)
    run.finish("downloaded")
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
    # A worker writes staging, so a file it plants there must not pass for the backup of the original.
    (stage / ".backup").mkdir()
    (stage / ".backup" / FILES[1]).write_bytes(b"forged")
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
    entry["ino"] = stamp.st_ino
    journal.write_text(json.dumps([entry]))

    with pytest.raises(sync.JobFailed, match="interrupted publish"):
        _publish(sync, run, stage, out)
    sync._discard_staging(stage, sync.COORDINATOR)

    assert victim.read_text() == "keep" and stage.exists() and journal.exists()


def _startup(sync, monkeypatch, run, status: str) -> None:
    """Restart the queue with the run's attempt still on record, its worker answering ``status`` for it."""
    import downstream.web.web as web

    web = importlib.reload(web)
    store = sync.job_store()
    store.start_child_attempt(run.card["batch"], run.card["childId"], "attempt-204", backend="")
    monkeypatch.setattr(web.sonarr_sync, "probe_attempt", lambda *_a, **_k: jobs.AttemptObservation(status))
    monkeypatch.setattr(web, "launch_durable_records", lambda *_a, **_k: 0)
    web.resume_queue()


def test_startup_settles_a_journal_whose_worker_forgot_the_attempt(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)

    _startup(sync, monkeypatch, run, "missing")  # the worker answers 404: no resumed run will publish again

    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}
    assert not sync._publish_journal_path(stage, sync.COORDINATOR).exists() and not stage.exists()


def test_startup_leaves_a_live_attempts_journal_to_its_resumed_run(env, monkeypatch):
    sync, run, stage, out = env
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)

    _startup(sync, monkeypatch, run, "downloading")

    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file()
    assert (out / "movie.mkv").read_text() == "new movie.mkv" and stage.is_dir()


def test_occupied_destination_keeps_the_journal_and_the_backup(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    (out / FILES[1]).write_text("a different download")  # lands where the backed-up original belongs

    assert sync._discard_staging(stage, sync.COORDINATOR) is False

    assert journal.is_file() and stage.is_dir()
    assert (out / FILES[1]).read_text() == "a different download"
    assert [p.read_text() for p in out.glob(".downstream-backup-*")] == [f"old {FILES[1]}"]
    # Once the other file is gone, the kept journal finishes restoring the original.
    (out / FILES[1]).unlink()
    assert sync._discard_staging(stage, sync.COORDINATOR) is True
    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}
    assert not journal.exists() and not stage.exists()


def test_recovery_refuses_paths_through_a_symlinked_folder(env, monkeypatch, tmp_path):
    sync, run, stage, out = env
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (stage / "sub").symlink_to(elsewhere)
    assert not sync._plain_under(stage.resolve() / "sub" / "movie.mkv", stage.resolve())
    assert sync._plain_under(stage.resolve() / "movie.mkv", stage.resolve())
    (stage / "sub").unlink()
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    out.rename(elsewhere / "target")
    out.symlink_to(elsewhere / "target")
    before = _contents(elsewhere / "target")

    assert sync._discard_staging(stage, sync.COORDINATOR) is False

    assert _contents(elsewhere / "target") == before
    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file()


def test_failed_in_process_rollback_keeps_the_journal(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    calls = 0

    def flaky_move(src, dst, on_copy=None):
        nonlocal calls
        calls += 1
        if calls in (2, 3):  # the sidecar move fails, then moving movie.mkv back fails too
            raise OSError("move failed")
        return real_move(src, dst, on_copy)

    monkeypatch.setattr(sync, "_move_with_exdev_fallback", flaky_move)
    with pytest.raises(sync.JobFailed, match="Failed to publish download atomically"):
        _publish(sync, run, stage, out)
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    assert journal.is_file()

    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)
    assert sync._discard_staging(stage, sync.COORDINATOR) is True
    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}
    assert not journal.exists()


def test_cross_device_copy_whose_source_removal_fails_is_rolled_back(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    calls = 0

    def move(src, dst, on_copy=None):
        nonlocal calls
        calls += 1
        if calls == 3:  # the new sidecar, with no original, lands but its staged source cannot be removed
            shutil.copy2(src, dst)
            raise OSError("unlink failed")
        return real_move(src, dst, on_copy)

    monkeypatch.setattr(sync, "_move_with_exdev_fallback", move)
    with pytest.raises(sync.JobFailed, match="Failed to publish download atomically"):
        _publish(sync, run, stage, out)

    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}
    assert sorted(_contents(stage)) == sorted(FILES)
    assert not sync._publish_journal_path(stage, sync.COORDINATOR).exists()


def test_a_superseded_attempt_never_settles_a_journal(env, monkeypatch):
    sync, run, stage, out = env
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)

    def superseded():
        raise jobs.AttemptConflict("Attempt superseded")

    monkeypatch.setattr(run, "verify_ownership", superseded)
    with pytest.raises(jobs.AttemptConflict):
        _publish(sync, run, stage, out)

    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file()
    assert (out / "movie.mkv").read_text() == "new movie.mkv"


def test_published_files_are_flushed_before_the_journal_is_marked_done(env, monkeypatch):
    sync, run, stage, out = env
    flushed: list[Path] = []

    def flush(paths):
        assert not _marked_done(sync, stage)  # a power cut before this point still has the journal to undo the moves
        flushed.extend(paths)

    monkeypatch.setattr(sync, "_flush_publish", flush)
    _publish(sync, run, stage, out)

    assert {out / name for name in FILES} <= set(flushed) and _marked_done(sync, stage)


def test_a_finished_run_does_not_wait_for_another_publish_to_the_folder(env):
    """That one can be copying a large file to another disk for minutes."""
    sync, run, stage, out = env
    _publish(sync, run, stage, out)

    with sync._publish_lock(out):
        finish = threading.Thread(target=run.finish, args=("downloaded",), daemon=True)
        finish.start()
        finish.join(10)
        assert not finish.is_alive()

    assert not sync._publish_journal_path(stage, sync.COORDINATOR).exists() and not stage.exists()


def test_the_record_stays_while_an_original_set_aside_cannot_be_deleted(env, monkeypatch):
    sync, run, stage, out = env
    journal, real_unlink = sync._publish_journal_path(stage, sync.COORDINATOR), Path.unlink

    def unlink(self, missing_ok=False):
        if self.name.startswith(".downstream-backup-"):
            raise OSError(errno.EIO, "Input/output error")
        return real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        _publish(sync, run, stage, out)
        run.finish("downloaded")
    assert journal.is_file() and len(list(out.glob(".downstream-backup-*"))) == 2

    sync.settle_publish_journals(sync.COORDINATOR)  # the next start

    assert not journal.exists() and _contents(out) == {name: f"new {name}" for name in FILES}


def test_another_file_of_the_same_size_and_time_is_never_taken_for_the_publish(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)
    # A different file, the published one's size and time, takes movie.mkv's place before recovery.
    impostor = out / "impostor.tmp"
    impostor.write_text("NEW movie.mkv")
    shutil.copystat(out / FILES[0], impostor)
    os.replace(impostor, out / FILES[0])

    assert sync._discard_staging(stage, sync.COORDINATOR) is False

    assert (out / FILES[0]).read_text() == "NEW movie.mkv"
    assert [p.read_text() for p in out.glob(".downstream-backup-*")] == [f"old {FILES[0]}"]
    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file() and stage.is_dir()


def test_a_superseded_attempt_leaves_staging_and_the_journal_alone(env, monkeypatch):
    sync, run, stage, out = env
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    store = sync.job_store()
    batch, child_id = run.card["batch"], run.card["childId"]
    store.start_child_attempt(batch, child_id, "attempt-1", backend="")
    # A retry hands the item to generation 2 while generation 1 resumes to publish what it downloaded.
    store.fail_child(batch, child_id, jobs.FailureClassification("child", "download"))
    store.retry_item(batch, child_id)
    store.start_child_attempt(batch, child_id, "attempt-2", backend="")

    def resumed(stale, *_):
        stale.attempt_generation = 1
        stale.card.update(job_id="attempt-1", staging_dir=str(stage), output_files=[FILES[0]])
        return "downloaded"

    monkeypatch.setattr(sync.COORDINATOR.engine.system, "config", lambda: SimpleNamespace(dl={}))
    monkeypatch.setattr(sync, "resume_durable_attempt", resumed)
    sync.run_direct_child(store.get_job(batch), store.get_job(batch).children[0])

    assert journal.is_file() and stage.is_dir()
    assert (out / "movie.mkv").read_text() == "new movie.mkv"
    assert store.get_job(batch).children[0].attempt_job_id == "attempt-2"


def _fail_journal_sync(sync, monkeypatch, stage) -> None:
    journal_dir = sync._publish_journal_path(stage, sync.COORDINATOR).parent
    real_sync = sync.fsync_directory

    def fsync_directory(folder):
        if Path(folder) == journal_dir:
            raise OSError(errno.EIO, "Input/output error")
        return real_sync(folder)

    monkeypatch.setattr(sync, "fsync_directory", fsync_directory)


def test_an_io_error_syncing_the_journal_folder_keeps_the_backups(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, len(FILES), after=True)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)
    _fail_journal_sync(sync, monkeypatch, stage)

    with pytest.raises(sync.JobFailed, match="Input/output error"):
        _publish(sync, run, stage, out)

    assert sorted(p.read_text() for p in out.glob(".downstream-backup-*")) == sorted(
        f"old {name}" for name in FILES[:2]
    )


def test_an_io_error_syncing_the_journal_folder_fails_the_publish(env, monkeypatch):
    sync, run, stage, out = env
    _fail_journal_sync(sync, monkeypatch, stage)

    with pytest.raises(sync.JobFailed, match="Input/output error"):
        _publish(sync, run, stage, out)

    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}


@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOTSUP])
def test_a_share_that_cannot_sync_folders_still_publishes(env, monkeypatch, code):
    sync, run, stage, out = env
    monkeypatch.setattr(sync, "fsync_directory", lambda _folder: (_ for _ in ()).throw(OSError(code, "no sync")))

    assert _publish(sync, run, stage, out)[0] == "downloaded"
    assert _contents(out) == {name: f"new {name}" for name in FILES}


@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOTSUP])
def test_a_share_whose_folders_refuse_fsync_still_writes_the_journal(env, monkeypatch, code):
    sync, run, stage, out = env
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(code, "no sync")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)

    assert _publish(sync, run, stage, out)[0] == "downloaded"
    assert _contents(out) == {name: f"new {name}" for name in FILES}
    assert _marked_done(sync, stage)


def test_an_io_error_as_the_journal_is_marked_done_unmarks_it(env, monkeypatch):
    sync, run, stage, out = env
    journal = sync._publish_journal_path(stage, sync.COORDINATOR)
    real_move, real_sync = sync._move_with_exdev_fallback, sync.fsync_directory
    _kill_on_move(sync, monkeypatch, len(FILES), after=True)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)

    def fsync_directory(folder):
        if Path(folder) == journal.parent and _marked_done(sync, stage):
            raise OSError(errno.EIO, "Input/output error")
        return real_sync(folder)

    monkeypatch.setattr(sync, "fsync_directory", fsync_directory)

    assert not sync._discard_staging(stage, sync.COORDINATOR)
    assert not _marked_done(sync, stage) and stage.is_dir()
    assert len(list(out.glob(".downstream-backup-*"))) == 2

    monkeypatch.setattr(sync, "fsync_directory", real_sync)
    assert sync._discard_staging(stage, sync.COORDINATOR, forget=True)
    assert not journal.exists() and not stage.exists()
    assert _contents(out) == {name: f"new {name}" for name in FILES}


def test_startup_preserves_staging_on_state_db_error_during_journal_owner_lookup(env, monkeypatch):
    from downstream.web.state_db import StateDBError

    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)
    monkeypatch.setattr(sync, "read_run_card", lambda *_a, **_k: (_ for _ in ()).throw(StateDBError("busy")))

    sync.settle_publish_journals(sync.COORDINATOR)

    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file()
    assert stage.is_dir()
    assert (out / "movie.mkv").read_text() == "new movie.mkv"


def test_startup_missing_run_row_preserves_staging_only_when_live_attempts_exist(env, monkeypatch):
    sync, run, stage, out = env
    real_move = sync._move_with_exdev_fallback
    _kill_on_move(sync, monkeypatch, 2)
    with pytest.raises(Killed):
        _publish(sync, run, stage, out)
    monkeypatch.setattr(sync, "_move_with_exdev_fallback", real_move)

    # Delete the run row from SQLite to simulate a pruned/missing run card.
    sync.delete_run_cards([run.id], coordinator=sync.COORDINATOR, remove_sidecars=False)
    store = sync.job_store()
    store.start_child_attempt(run.card["batch"], run.card["childId"], "attempt-live", backend="")

    # With a live attempt present, confirmed missing row preserves staging & journal.
    sync.settle_publish_journals(sync.COORDINATOR)
    assert sync._publish_journal_path(stage, sync.COORDINATOR).is_file()
    assert stage.is_dir()

    # With no live attempts, confirmed missing row settles journal and restores backups.
    store.stop_child(run.card["batch"], run.card["childId"])
    sync.settle_publish_journals(sync.COORDINATOR)
    assert not sync._publish_journal_path(stage, sync.COORDINATOR).exists()
    assert not stage.exists()
    assert _contents(out) == {"movie.en.srt": "old movie.en.srt", "movie.mkv": "old movie.mkv"}
