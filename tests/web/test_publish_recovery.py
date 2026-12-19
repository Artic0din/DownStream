"""A publish cut short by a failed rollback, or by a kill before its outcome is saved, ends as one complete copy (#222).

The kill tests run the download in a second process, which sends itself SIGKILL at a chosen step. This process then
restarts the queue over the same data folder.
"""

from __future__ import annotations

import errno
import importlib
import json
import os
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from downstream.downloader.core.engine import EngineConfig, EngineError, FakeEngine, JobStarted
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web import jobs

WORKERS = ("builtin", "remote")
FILES = ("movie.mkv", "movie.en.srt", "movie.fr.srt")
ENV = {
    "TZ": "Australia/Melbourne",
    "SONARR_URL": "http://sonarr",
    "SONARR_API_KEY": "k",
    "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
}
ENOSPC = OSError(errno.ENOSPC, "No space left on device")


class Engine:
    """Downloader's jobs. A remote worker keeps them in a file, so they outlive DownStream; the built-in engine's die."""

    def __init__(self, root: Path, *, remote: bool) -> None:
        self.kept, self.log = root / "worker-jobs.json" if remote else None, root / "asked.jsonl"
        self.jobs: dict[str, dict] = json.loads(self.kept.read_text()) if self.kept and self.kept.exists() else {}
        self.files = FILES
        self.fake = FakeEngine(
            services=[{"tag": "RTLP", "cli_params": []}], config=EngineConfig(dl={}, cdm={"default": "local_wvd"})
        )
        for name in ("start", "get", "list", "cancel"):
            self.fake.on_call(f"jobs.{name}", getattr(self, name))

    @property
    def asked(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def start(self, service: str, title_id: str, *, options: Any = None, **_: Any) -> JobStarted:
        turn = len(self.asked) + 1
        job_id = f"{'kept' if self.kept else 'lost'}-{turn}"
        created = datetime.now(timezone.utc).isoformat()
        with self.log.open("a") as log:
            log.write(json.dumps({"job_id": job_id, "force": bool(options.get("force"))}) + "\n")
        for name in self.files:
            (Path(options["output_dir"]) / name).write_text(f"download {turn} {name}")
        self.jobs[job_id] = {
            "job_id": job_id,
            "service": service,
            "title_id": title_id,
            "created_time": created,
            "status": "completed",
            "output_files": [self.files[0]],
            "parameters": {"output_dir": options["output_dir"]},
        }
        if self.kept:
            self.kept.write_text(json.dumps(self.jobs))
        return JobStarted(job_id=job_id, status="queued", created_time=created)

    def get(self, job_id: str, **_: Any) -> dict:
        if job_id not in self.jobs:
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found")
        return dict(self.jobs[job_id])

    def list(self, **_: Any) -> list[dict]:
        return list(self.jobs.values())

    def cancel(self, job_id: str, **_: Any) -> Any:
        self.jobs.pop(job_id, None)
        return SimpleNamespace(action="cancelled")


@dataclass
class World:
    """One DownStream over a data folder and a downloads folder, as a process finds them when it starts."""

    root: Path
    worker: str
    sync: Any = None
    web: Any = None
    engine: Any = None
    batches: list[str] = field(default_factory=list)

    @property
    def downloads(self) -> Path:
        return self.root / "dl"

    @property
    def out(self) -> Path:
        return self.downloads / "target"

    @property
    def journals(self) -> list[Path]:
        return sorted((self.root / "runs" / "publish-journals").glob("*.json"))

    def boot(self) -> None:
        import downstream.web.sync as sync

        worker = {"name": "eu-worker", "url": "http://worker", "api_key": "k", "downloads": "", "enabled": True}
        remote = self.worker == "remote"
        config = {
            "settings": {"workers": [worker] if remote else []},
            "service_defaults": {"RTLP": {"worker": "eu-worker"}} if remote else {},
            "defaults": {},
            "series": {},
        }
        (self.root / "config.yaml").write_text(json.dumps(config))
        self.sync = importlib.reload(sync)
        self.sync.no_cdm = lambda *_a, **_k: ""
        self.sync.SETTINGS["workers"] = config["settings"]["workers"]
        self.engine = Engine(self.root, remote=remote)
        if remote:
            self.sync.COORDINATOR.set_worker_engine("eu-worker", self.engine.fake.sync())
            self.sync.set_engine(FakeEngine(config=EngineConfig(dl={}, cdm={})).sync())
        else:
            self.sync.set_engine(self.engine.fake.sync())

    def admit(self, policy: str = "", title: str = "m222", out: Path | None = None) -> str:
        request = jobs.DirectDownloadRequest(
            "RTLP",
            title,
            (jobs.DirectItemRequest("a", None, "A"),),
            options={"--existing-file-policy": policy} if policy in ("replace", "skip", "keep_both") else {},
            output_dir=str(out or self.out),
        ).to_normalized_request(self.downloads)
        added = self.sync.job_store().admit(request)
        assert isinstance(added, jobs.Added)
        self.batches.append(added.job_id)
        return added.job_id

    def child(self, batch: str = "") -> jobs.JobChild:
        return self.sync.job_store().get_job(batch or self.batches[0]).children[0]

    def run(self, batch: str = "") -> str:
        job = self.sync.job_store().get_job(batch or self.batches[0])
        self.sync.run_direct_child(job, job.children[0])
        return self.child(batch).state

    def retry(self, batch: str = "") -> str:
        self.sync.job_store().retry_item(batch or self.batches[0], self.child(batch).id)
        return self.run(batch)

    def restart(self) -> None:
        """A fresh process restores its queue, and its downloads run to their end."""
        import downstream.web.web as web

        self.boot()
        self.batches = [job.id for job in self.sync.job_store().load()]
        self.web = importlib.reload(web)
        self.web.resume_queue()
        for thread in list(self.sync.COORDINATOR.sync_threads):
            thread.join(30)
            assert not thread.is_alive()

    def sweep(self) -> None:
        """What a start does with the journals, when the queue it read a moment earlier is out of date by then."""
        import downstream.web.web as web

        self.sync.COORDINATOR.reconcile_startup = lambda _probe: []
        importlib.reload(web).resume_queue()

    def card(self, outcome: str) -> dict:
        return next(c for c in self.sync.list_run_cards() if c.get("outcome") == outcome)

    def contents(self, folder: Path | None = None) -> dict[str, str]:
        folder = folder or self.out
        return {p.relative_to(folder).as_posix(): p.read_text() for p in sorted(folder.rglob("*")) if p.is_file()}

    def assert_nothing_left(self, *, undelivered: int = 0) -> None:
        """No record, no staged file, and no marker that would force a second download of a delivered item."""
        assert self.journals == []
        left = [p.name for p in (self.downloads / ".downstream-staging").iterdir()]
        assert len(left) == undelivered and all(name.startswith(".unpublished-") for name in left)


def downloaded(turn: int, *names: str, numbered: str = "") -> dict[str, str]:
    """What the files of one download hold, under the name keep_both gave them."""
    return {name.replace("movie", f"movie{numbered}", 1): f"download {turn} {name}" for name in names or FILES}


OLD = {"movie.mkv": "old movie.mkv", "movie.en.srt": "old movie.en.srt"}


def put(folder: Path, files: dict[str, str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text)


@pytest.fixture(params=WORKERS)
def worker(request) -> str:
    return request.param


@pytest.fixture
def make(tmp_path, monkeypatch, worker):
    def build(root: Path = tmp_path) -> World:
        (root / "dl").mkdir(exist_ok=True)
        for key, value in {**ENV, "DOWNSTREAM_DATA": str(root), "DOWNLOADS": str(root / "dl")}.items():
            monkeypatch.setenv(key, value)
        world = World(root, worker)
        world.boot()
        return world

    return build


# ---- A failed rollback, then a retry without a restart ----


def break_moves(world: World, patch, *, good: int = 1) -> None:
    """The disk fills after ``good`` moves: every later move fails, the rollback's and the cleanup's too."""
    real, calls = world.sync._move_with_exdev_fallback, 0

    def move(src, dst, *args):
        nonlocal calls
        calls += 1
        if calls > good:
            raise ENOSPC
        return real(src, dst, *args)

    patch.setattr(world.sync, "_move_with_exdev_fallback", move)


def fail_rollback(world: World, monkeypatch, policy: str, *, good: int = 1) -> str:
    """Attempt 1 moves ``good`` files, then neither the next one nor any of them back."""
    batch = world.admit(policy)
    with monkeypatch.context() as patch:
        break_moves(world, patch, good=good)
        assert world.run(batch) == "failed"
    return batch


@pytest.mark.parametrize("policy", ["keep_both", "refuse"])
def test_a_retry_after_a_failed_rollback_ends_with_one_unnumbered_set(make, monkeypatch, policy):
    world = make()
    batch = fail_rollback(world, monkeypatch, policy)
    assert world.contents() == downloaded(1, "movie.mkv")  # the orphan

    assert world.retry(batch) == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


def test_a_numbered_orphan_is_cleared_and_the_persons_own_file_is_kept(make, monkeypatch):
    world = make()
    put(world.out, {"movie.mkv": "mine"})
    batch = fail_rollback(world, monkeypatch, "keep_both")
    assert world.contents() == {"movie.mkv": "mine", **downloaded(1, "movie.mkv", numbered=" (1)")}

    assert world.retry(batch) == "completed"

    assert world.contents() == {"movie.mkv": "mine", **downloaded(2, numbered=" (1)")}
    world.assert_nothing_left()


def test_a_numbered_orphan_of_another_item_is_cleared_too(make, monkeypatch):
    world = make()
    put(world.out, {"movie.mkv": "mine"})
    fail_rollback(world, monkeypatch, "keep_both")

    assert world.run(world.admit("keep_both", title="other")) == "completed"

    assert world.contents() == {"movie.mkv": "mine", **downloaded(2, numbered=" (1)")}
    world.assert_nothing_left(undelivered=1)  # the marker of the item that failed


def test_replace_after_a_failed_rollback_ends_with_the_new_files(make, monkeypatch):
    world = make()
    put(world.out, OLD)
    batch = fail_rollback(world, monkeypatch, "replace")

    assert world.retry(batch) == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


def break_restores(world: World, patch) -> None:
    """No set-aside original can be put back."""
    real = world.sync.os.replace

    def replace(src, dst):
        if Path(src).name.startswith(".downstream-backup-"):
            raise OSError(errno.EIO, "Input/output error")
        return real(src, dst)

    patch.setattr(world.sync.os, "replace", replace)


def test_replace_after_an_original_could_not_be_restored_leaves_no_stray_backup(make, monkeypatch):
    world = make()
    put(world.out, OLD)
    with monkeypatch.context() as patch:
        break_restores(world, patch)
        fail_rollback(world, monkeypatch, "replace")
    assert sorted(v for k, v in world.contents().items() if k.startswith(".downstream-backup-")) == sorted(OLD.values())

    assert world.retry() == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("policy", ["keep_both", "refuse", "replace"])
def test_a_publish_that_could_not_be_marked_or_undone_is_replaced_by_the_retry(make, monkeypatch, policy, restarted):
    """Every file was moved, then the data folder and the moves back both failed: the item failed, so its files go."""
    world = make()
    put(world.out, OLD if policy == "replace" else {})
    flush = world.sync._flush_publish
    with monkeypatch.context() as patch:
        patch.setattr(world.sync, "_flush_publish", lambda *_: (_ for _ in ()).throw(ENOSPC))
        break_restores(world, patch)
        fail_rollback(world, monkeypatch, policy, good=len(FILES))
    assert world.sync._flush_publish is flush
    assert downloaded(1).items() <= world.contents().items()
    if restarted:
        world.restart()
        assert world.contents() == (OLD if policy == "replace" else {})  # what a failed download should leave

    assert world.retry() == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


def test_the_same_film_added_again_clears_what_the_deleted_download_left(make, monkeypatch):
    world = make()
    fail_rollback(world, monkeypatch, "refuse")
    # Its history is deleted and its job pruned, so nothing says whose the journal is. No other download is going on.
    world.sync.delete_run_cards([world.journals[0].stem], remove_sidecars=False)
    world.sync.job_store().save([])

    assert world.run(world.admit("refuse")) == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left(undelivered=1)  # the deleted item's marker, which no other item reads


def test_a_leftover_nobody_owns_stays_while_another_download_might_own_it(make, monkeypatch):
    world = make()
    fail_rollback(world, monkeypatch, "keep_both")
    journal = world.journals[0]
    world.sync.delete_run_cards([journal.stem], remove_sidecars=False)
    other = world.admit(title="other", out=world.downloads / "elsewhere")
    world.sync.job_store().start_child_attempt(other, world.child(other).id, "other-attempt")

    batch = world.admit("keep_both")
    assert world.run(batch) == "failed"

    assert "movie.mkv" in world.card("failed")["cause"] and "interrupted download" in world.card("failed")["cause"]
    assert world.contents() == downloaded(1, "movie.mkv")
    assert journal in world.journals


# ---- Files no journal claims ----


@pytest.mark.parametrize(
    ("policy", "state", "kept"),
    [
        ("refuse", "failed", {"movie.mkv": "mine"}),
        ("keep_both", "completed", {"movie.mkv": "mine", **downloaded(2, numbered=" (1)")}),
        ("skip", "completed", {"movie.mkv": "mine", **downloaded(2, *FILES[1:])}),
        ("replace", "completed", downloaded(2)),
    ],
)
def test_a_persons_own_file_put_there_after_the_failure_is_a_genuine_collision(make, monkeypatch, policy, state, kept):
    world = make()
    batch = fail_rollback(world, monkeypatch, policy)
    (world.out / "mine.tmp").write_text("mine")
    os.replace(world.out / "mine.tmp", world.out / "movie.mkv")

    assert world.retry(batch) == state

    assert world.contents() == kept
    if state == "failed":
        assert "Destination file already exists: movie.mkv" in [c.get("cause") for c in world.sync.list_run_cards()]
    world.assert_nothing_left(undelivered=state == "failed")


def test_a_persons_own_file_where_an_original_belongs_fails_the_retry_by_name(make, monkeypatch):
    world = make()
    put(world.out, OLD)
    with monkeypatch.context() as patch:
        break_restores(world, patch)
        batch = fail_rollback(world, monkeypatch, "replace")
    journal = world.journals[0].read_bytes()
    (world.out / "mine.tmp").write_text("mine")
    os.replace(world.out / "mine.tmp", world.out / "movie.mkv")

    for _ in range(2):  # it fails the same way each time, and loses nothing
        assert world.retry(batch) == "failed"
        cause = max(world.sync.list_run_cards(), key=lambda c: c["id"])["cause"]
        backup = next(p for p in world.out.iterdir() if p.read_text() == "old movie.mkv")
        assert f"Left in the output folder: movie.mkv, {backup.name} (the original movie.mkv). " in cause
        assert "Nothing was published" in cause
        assert world.contents()["movie.mkv"] == "mine" and world.contents()["movie.en.srt"] == "old movie.en.srt"
        assert [p.read_bytes() for p in world.journals] == [journal]

    (world.out / "movie.mkv").unlink()  # out of the way: the original goes back, then the new file replaces it
    assert world.retry(batch) == "completed"
    assert list(world.contents()) == sorted(FILES)
    world.assert_nothing_left()


def test_a_retry_fails_by_name_while_the_leftover_still_cannot_be_cleared(make, monkeypatch):
    world = make()
    batch = fail_rollback(world, monkeypatch, "keep_both")
    journal = world.journals[0].read_bytes()
    with monkeypatch.context() as patch:
        break_moves(world, patch, good=0)
        assert world.retry(batch) == "failed"

    cause = max(world.sync.list_run_cards(), key=lambda c: c["id"])["cause"]
    assert "movie.mkv" in cause and "Nothing was published" in cause
    assert world.contents() == downloaded(1, "movie.mkv")
    assert [p.read_bytes() for p in world.journals] == [journal]


@pytest.mark.parametrize("damage", [lambda text: text[: len(text) // 2], lambda _: "", lambda _: '[{"src": "x"}]'])
def test_an_unreadable_journal_fails_the_retry_and_touches_nothing(make, monkeypatch, damage):
    world = make()
    batch = fail_rollback(world, monkeypatch, "keep_both")
    journal = world.journals[0]
    journal.write_text(damage(journal.read_text()))
    before = journal.read_bytes()

    assert world.retry(batch) == "failed"

    assert journal.name in max(world.sync.list_run_cards(), key=lambda c: c["id"])["cause"]
    assert world.contents() == downloaded(1, "movie.mkv") and journal.read_bytes() == before
    # It names no files, so another title's download to the same folder goes on.
    world.engine.files = ("other.mkv",)
    assert world.run(world.admit("keep_both", title="other")) == "completed"
    assert journal.read_bytes() == before


# ---- A live attempt's publish ----


def live_part_publish(world: World, monkeypatch, *, files: dict[str, str]) -> tuple[str, bytes]:
    """Another batch's worker still has its attempt, and a kill left its publish part done."""
    put(world.out, files)
    batch = fail_rollback(world, monkeypatch, "replace")
    run_id = world.journals[0].stem
    card = world.sync.read_run_card(run_id)
    store = world.sync.job_store()
    job = store.get_job(batch)
    # As the kill left it: the item still holds the attempt, and its run never ended.
    held = jobs.replace(job.children[0], state="downloading", attempt_job_id=card["job_id"], failure=None)
    store.save([jobs.replace(job, state="running", children=(held,))])
    world.sync.write_run_card(run_id, {**card, "ended": None, "outcome": None})
    return batch, world.journals[0].read_bytes()


@pytest.mark.parametrize(
    ("policy", "state", "added"),
    [
        ("refuse", "failed", {}),
        ("replace", "failed", {}),
        ("keep_both", "completed", downloaded(2, numbered=" (1)")),
    ],
)
def test_a_live_attempts_part_publish_to_the_same_folder_is_left_alone(make, monkeypatch, policy, state, added):
    world = make()
    _, journal = live_part_publish(world, monkeypatch, files={})
    before = world.contents()

    assert world.run(world.admit(policy, title="other")) == state

    assert world.contents() == {**before, **added}
    assert [p.read_bytes() for p in world.journals] == [journal]


def test_a_name_a_live_attempt_has_set_aside_is_not_taken(make, monkeypatch):
    """Its original is set aside and its new file not there yet: the name looks free, but the original still needs it."""
    world = make()
    with monkeypatch.context() as patch:
        break_restores(world, patch)
        live, journal = live_part_publish(world, monkeypatch, files=OLD)
    (world.out / "movie.mkv").unlink()
    before = world.contents()

    assert world.run(world.admit("keep_both", title="second")) == "completed"
    assert world.run(world.admit("replace", title="third")) == "failed"
    assert "Another download has not finished publishing movie.mkv" in world.card("failed")["cause"]

    assert world.contents() == {**before, **downloaded(2, numbered=" (1)")}
    assert [p.read_bytes() for p in world.journals] == [journal]
    world.sync.job_store().stop_child(live, world.child(live).id)
    assert world.retry(live) == "completed"  # its own retry puts the originals back and replaces them
    assert world.contents() == {**downloaded(4), **downloaded(2, numbered=" (1)")}


def test_another_title_publishes_to_the_folder_beside_a_live_part_publish(make, monkeypatch):
    world = make()
    _, journal = live_part_publish(world, monkeypatch, files={})
    before = world.contents()
    world.engine.files = ("other.mkv", "other.en.srt")

    assert world.run(world.admit("refuse", title="other")) == "completed"

    assert world.contents() == {**before, **downloaded(2, "other.mkv", "other.en.srt")}
    assert [p.read_bytes() for p in world.journals] == [journal]


def test_the_sweep_asks_who_is_live_now_not_when_the_queue_was_read(make, monkeypatch):
    """A download admitted while the queue is restored can publish before the sweep reaches its journal."""
    world = make()
    live, journal = live_part_publish(world, monkeypatch, files={})
    before = world.contents()

    world.sweep()

    assert world.contents() == before and [p.read_bytes() for p in world.journals] == [journal]
    # Once ended, that attempt cannot start again, so the sweep can settle it at any later moment.
    store = world.sync.job_store()
    attempt = world.child(live).attempt_job_id
    store.stop_child(live, world.child(live).id)
    store.retry_item(live, world.child(live).id)
    with pytest.raises(jobs.AttemptConflict):
        store.start_child_attempt(live, world.child(live).id, attempt)
    world.sweep()
    assert world.contents() == {} and world.journals == []


def test_the_sweep_leaves_a_journal_without_a_card_while_any_attempt_is_live(make, monkeypatch):
    world = make()
    live, journal = live_part_publish(world, monkeypatch, files={})
    world.sync.delete_run_cards([world.journals[0].stem], remove_sidecars=False)
    before = world.contents()

    world.sweep()
    assert world.contents() == before and [p.read_bytes() for p in world.journals] == [journal]

    world.sync.job_store().stop_child(live, world.child(live).id)
    world.sweep()
    assert world.contents() == {} and world.journals == []


def test_the_sweep_touches_nothing_while_the_job_store_cannot_be_read(make, monkeypatch):
    world = make()
    fail_rollback(world, monkeypatch, "keep_both")
    before, journal = world.contents(), world.journals[0].read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(jobs.JobStore, "load", lambda *_: (_ for _ in ()).throw(jobs.JobStoreError("busy")))
        world.sweep()  # and the start goes on

    assert world.contents() == before and [p.read_bytes() for p in world.journals] == [journal]


# ---- Other names for the same destination ----


def test_the_downloads_folder_behind_a_link_recovers_too(make, tmp_path, monkeypatch):
    (tmp_path / "data" / "real").mkdir(parents=True)
    (tmp_path / "data" / "dl").symlink_to(tmp_path / "data" / "real")
    world = make(root=tmp_path / "data")
    batch = fail_rollback(world, monkeypatch, "keep_both")

    assert world.retry(batch) == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


def test_a_leftover_that_differs_only_in_case_is_cleared(make, monkeypatch):
    """On a case-insensitive share Movie.mkv and movie.mkv are one file."""
    world = make()
    world.engine.files = ("Movie.mkv", "Movie.en.srt")
    batch = fail_rollback(world, monkeypatch, "keep_both")
    assert list(world.contents()) == ["Movie.mkv"]
    world.engine.files = FILES

    assert world.retry(batch) == "completed"

    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


def test_every_spelling_of_a_name_a_live_attempt_claims_is_taken(make, monkeypatch):
    world = make()
    world.engine.files = ("MOVIE.mkv", "MOVIE.en.srt")
    _, journal = live_part_publish(world, monkeypatch, files={})
    before = world.contents()
    world.engine.files = ("Movie.mkv", "movie.mkv")

    assert world.run(world.admit("replace", title="other")) == "failed"

    assert "Another download has not finished publishing Movie.mkv" in world.card("failed")["cause"]
    assert world.contents() == before and [p.read_bytes() for p in world.journals] == [journal]


def test_a_retry_that_names_its_files_otherwise_still_clears_the_leftover(make, monkeypatch):
    world = make()
    world.engine.files = ("movie.1080p.mkv", "movie.1080p.srt")
    batch = fail_rollback(world, monkeypatch, "refuse")
    world.engine.files = ("movie.2160p.mkv", "movie.2160p.srt")

    assert world.retry(batch) == "completed"

    assert world.contents() == downloaded(2, *world.engine.files)
    world.assert_nothing_left()


def test_a_leftover_in_a_subfolder_is_cleared_with_its_set(make, monkeypatch):
    world = make()
    start = world.engine.start

    def with_extras(service, title_id, *, options=None, **kw):
        (Path(options["output_dir"]) / "Extras").mkdir()
        return start(service, title_id, options=options, **kw)

    world.engine.files = ("movie.mkv", "Extras/trailer.mkv", "movie.en.srt")
    world.engine.fake.on_call("jobs.start", with_extras)
    batch = fail_rollback(world, monkeypatch, "keep_both", good=2)

    assert world.retry(batch) == "completed"

    assert world.contents() == downloaded(2, *world.engine.files)
    world.assert_nothing_left()


# ---- A real kill, at each step ----

PART_WAY = ("move-1", "move-2")
COMPLETE = ("move-3", "done", "published", "cleaned", "delivered")
SAVED = ("saved", "card")
PLANS = {  # what the folder holds before, and after the interrupted download and after a second one
    "refuse": ({}, downloaded(1), downloaded(2)),
    "replace": (OLD, downloaded(1), downloaded(2)),
    "keep_both": (
        {"movie.mkv": "mine"},
        {"movie.mkv": "mine", **downloaded(1, numbered=" (1)")},
        {"movie.mkv": "mine", **downloaded(2, numbered=" (1)")},
    ),
}
KILLS = [
    ("builtin", "replace", False),
    ("builtin", "refuse", True),
    ("remote", "keep_both", False),
    ("remote", "replace", True),
]


def cross_device(sync) -> None:
    """Every rename between staging and the library crosses a filesystem."""
    real = sync.os.replace

    def replace(src, dst):
        if (".downstream-staging" in Path(src).parts) != (".downstream-staging" in Path(dst).parts):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(src, dst)

    sync.os = SimpleNamespace(**{**vars(sync.os), "replace": replace})


def killed_process(root: str, worker: str, policy: str, point: str, across: str) -> None:
    """Run one download and SIGKILL this process just after ``point``."""
    world = World(Path(root), worker)
    world.boot()
    sync, moves = world.sync, 0
    if across == "True":
        cross_device(sync)

    def kill_after(owner: Any, name: str, when=lambda *_a, **_k: True) -> None:
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            result = real(*args, **kwargs)
            if when(*args, **kwargs):
                os.kill(os.getpid(), signal.SIGKILL)
            return result

        setattr(owner, name, wrapped)

    def nth_move(*_a, **_k) -> bool:
        nonlocal moves
        moves += 1
        return point == f"move-{moves}"

    if point.startswith("move-"):
        kill_after(sync, "_move_with_exdev_fallback", nth_move)
    elif point == "done":
        kill_after(sync, "_write_journal", lambda _journal, entries: all(e.get("done") for e in entries))
    elif point == "published":
        kill_after(sync, "_publish_staged_direct_outputs")
    elif point == "cleaned":
        kill_after(sync, "_submit_direct")
    elif point == "delivered":
        kill_after(sync, "_delivered")
    elif point == "saved":
        kill_after(sync.EpisodeRun, "finish_durable")
    elif point == "card":
        kill_after(sync.EpisodeRun, "save", lambda run: bool(run.card.get("outcome")))
    world.run(world.admit(policy))


def kill_at(world: World, policy: str, point: str, across: bool = False) -> None:
    args = [sys.executable, __file__, str(world.root), world.worker, policy, point, str(across)]
    done = subprocess.run(args, capture_output=True, text=True, timeout=60)
    assert done.returncode == -signal.SIGKILL, f"not killed at {point}: {done.stdout}{done.stderr}"


@pytest.mark.parametrize("point", [*PART_WAY, *COMPLETE, *SAVED])
@pytest.mark.parametrize(("worker", "policy", "across"), KILLS)
def test_a_kill_at_any_step_ends_with_one_complete_copy(make, worker, policy, across, point):
    world = make()
    before, first, second = PLANS[policy]
    put(world.out, before)
    kill_at(world, policy, point, across)

    world.restart()

    assert world.child().state == "completed"
    # Part way, the built-in engine has lost the download and makes it again; a remote worker still has it.
    again = point in PART_WAY and worker == "builtin"
    assert len(world.engine.asked) == (2 if again else 1), "an item already in the library was downloaded again"
    assert world.contents() == (second if again else first)
    world.assert_nothing_left()
    if point in COMPLETE:
        names = sorted(Path(p).name for p in world.card("downloaded")["output_files"])
        assert names == sorted(name for name, text in first.items() if text.startswith("download"))

    world.restart()  # and nothing is left for a later start to undo
    assert world.contents() == (second if again else first) and len(world.engine.asked) == (2 if again else 1)


def kill_resumed_run(world: World, batch: str, step: str) -> None:
    """Another process takes the item up and dies at ``step``, an expression over its sync module."""
    script = f"""
import os, signal
from tests.web.test_publish_recovery import World, Path
world = World(Path({str(world.root)!r}), {world.worker!r}); world.boot()
real = {step}
def kill(*args, **kwargs):
    real(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
{step} = kill
world.run({batch!r})
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == -signal.SIGKILL, done.stderr


def test_a_second_kill_after_an_earlier_interruption_still_reports_the_download(make):
    """The built-in engine forgets its downloads, and a second interruption fails an item: not one already published."""
    world = make()
    batch = world.admit("refuse")
    store = world.sync.job_store()
    job = store.get_job(batch)
    store.save([jobs.replace(job, children=(jobs.replace(job.children[0], interruption_count=1),))])
    kill_resumed_run(world, batch, "world.sync._delivered")

    world.restart()

    assert world.child().state == "completed" and world.contents() == downloaded(1)
    world.assert_nothing_left()


def test_a_download_reported_from_an_unmarked_record_is_never_undone(make):
    """Killed before the mark, then again once the resumed run had saved its outcome; then a person swaps one file."""
    world = make()
    kill_at(world, "refuse", "move-3")
    world.boot()
    kill_resumed_run(world, world.sync.job_store().load()[0].id, "world.sync.EpisodeRun.finish_durable")
    (world.out / "mine.tmp").write_text("mine")
    os.replace(world.out / "mine.tmp", world.out / "movie.mkv")

    world.restart()

    assert world.child().state == "completed"
    assert world.contents() == {**downloaded(1), "movie.mkv": "mine"}
    world.assert_nothing_left()


def test_an_item_retried_while_its_record_is_read_keeps_its_new_attempts_marker(make, monkeypatch):
    world = make()
    kill_at(world, "refuse", "move-3")
    world.boot()
    store, batch = world.sync.job_store(), world.sync.job_store().load()[0].id
    settle = world.sync._settle_publish_journal

    def retried_meanwhile(*args, **kwargs):
        if world.child(batch).attempt_job_id:
            store.stop_child(batch, world.child(batch).id)
            store.retry_item(batch, world.child(batch).id)
        return settle(*args, **kwargs)

    monkeypatch.setattr(world.sync, "_settle_publish_journal", retried_meanwhile)

    assert world.run(batch) in jobs.ACTIVE_CHILD_STATES

    assert world.card("stale") and world.contents() == downloaded(1)
    assert list((world.downloads / ".downstream-staging").glob(".unpublished-*"))


@pytest.mark.parametrize("point", ["move-2", "cleaned"])
def test_a_record_damaged_after_a_kill_fails_by_name_and_touches_nothing(make, point):
    world = make()
    put(world.out, OLD)
    kill_at(world, "replace", point)
    journal = world.journals[0]
    journal.write_text(journal.read_text()[:-20])
    before, damaged = world.contents(), journal.read_bytes()

    world.restart()

    assert world.child().state == "failed" and journal.name in world.card("failed")["cause"]
    assert world.contents() == before and journal.read_bytes() == damaged
    assert len(world.engine.asked) == 1  # nor is it downloaded again only to fail the same way


def test_a_paused_item_is_reported_from_its_record_after_a_restart(make):
    world = make()
    kill_at(world, "refuse", "cleaned")
    world.boot()
    world.sync.job_store().pause_all()

    world.restart()

    assert world.child().state == "completed" and len(world.engine.asked) == 1
    world.assert_nothing_left()


@pytest.mark.parametrize("change", ["gone", "replaced"])
def test_a_published_file_that_is_no_longer_there_is_not_claimed(make, change):
    world = make()
    put(world.out, OLD)
    kill_at(world, "replace", "cleaned")
    kept = downloaded(1, *FILES[1:])
    if change == "gone":
        (world.out / "movie.mkv").unlink()
    else:
        (world.out / "mine.tmp").write_text("mine")
        os.replace(world.out / "mine.tmp", world.out / "movie.mkv")
        kept["movie.mkv"] = "mine"

    world.restart()

    assert world.child().state == "failed" and "movie.mkv" in world.card("failed")["cause"]
    assert world.contents() == kept  # a finished publish is never rolled back
    assert world.journals == [] and len(world.engine.asked) == 1
    assert world.retry() == "completed"
    assert world.engine.asked[1]["force"] is True  # the marker stayed, so the retry downloads it again
    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


@pytest.mark.parametrize("point", ["move-3", "done", "cleaned"])
def test_the_startup_sweep_never_undoes_a_finished_publish_whose_job_is_gone(make, point):
    world = make()
    put(world.out, OLD)
    kill_at(world, "replace", point)
    world.boot()
    world.sync.job_store().save([])
    for card in world.sync.list_run_cards():
        world.sync.delete_run_cards([card["id"]], remove_sidecars=False)

    world.restart()

    assert world.contents() == downloaded(1)
    assert world.journals == []


@pytest.mark.parametrize("point", ["move-3", "cleaned"])  # a kill just before its record was marked, and after
def test_a_stopped_items_finished_publish_stays_when_it_is_downloaded_again(make, point):
    world = make()
    kill_at(world, "keep_both", point)
    world.boot()
    world.batches = [job.id for job in world.sync.job_store().load()]
    world.sync.job_store().stop_child(world.batches[0], world.child().id)

    assert world.retry() == "completed"

    assert world.contents() == {**downloaded(1), **downloaded(2, numbered=" (1)")}
    world.sweep()
    world.assert_nothing_left()
    assert world.contents() == {**downloaded(1), **downloaded(2, numbered=" (1)")}


def test_the_last_copy_of_an_original_is_kept_when_the_file_that_replaced_it_is_gone(make):
    world = make()
    put(world.out, OLD)
    kill_at(world, "replace", "done")  # before the originals set aside are deleted
    (world.out / "movie.mkv").unlink()

    world.restart()

    assert world.child().state == "failed"
    assert "old movie.mkv" in world.contents().values() and len(world.journals) == 1
    assert world.retry() == "completed"  # with the film there again, the old one can go at the next start
    world.restart()
    assert world.contents() == downloaded(2)
    world.assert_nothing_left()


def test_the_record_stays_until_the_outcome_is_saved(make, monkeypatch):
    world = make()
    batch = world.admit("refuse")
    with monkeypatch.context() as patch:
        patch.setattr(
            jobs.JobStore, "complete_child", lambda *_a, **_k: (_ for _ in ()).throw(jobs.JobStoreError("disk full"))
        )
        world.run(batch)
    assert world.child().state in jobs.ACTIVE_CHILD_STATES and len(world.journals) == 1

    assert world.run(batch) == "completed"  # the worker takes the item up again: the record answers for it

    assert world.contents() == downloaded(1) and len(world.engine.asked) == 1
    world.assert_nothing_left()


def test_a_journal_of_the_release_before_is_still_read(make):
    """2.0.9 wrote the same entries without a done mark, and dropped the journal once the files were in place."""
    world = make()
    put(world.out, OLD)
    kill_at(world, "replace", "move-3")
    entries = json.loads(world.journals[0].read_text())
    assert {frozenset(entry) for entry in entries} == {
        frozenset({"src", "dst", "had_original", "backups", "ino", "size", "mtime"})
    }

    world.restart()

    assert world.child().state == "completed" and world.contents() == downloaded(1)
    world.assert_nothing_left()


if __name__ == "__main__":
    killed_process(*sys.argv[1:])
