"""Seeded recovery scenarios (#171): the real JobStore, Sonarr event queue, config store, worker routing, stall
recovery and staged publish journal, driven through random admissions, authenticated events, worker results, stalls,
retries, rollbacks, restarts and kills part way through a publish, against isolated fixtures.

Every scenario is repeatable from its seed: the scenario's own clock drives the store and the event queue. A fixed
subset runs in the normal suite; all 10,000 run under ``-m slow``. Rerun chosen seeds with
``RECOVERY_SEEDS=12,345 uv run pytest "tests/web/test_recovery_scenarios.py::test_recovery_scenario"``.
"""

import hashlib
import os
import random
import socket
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from downstream.web import jobs, sonarr_events, sync
from downstream.web.coordinator import JobCoordinator

TOTAL_SEEDS = 10_000
SHARD_SIZE = 100
FAST_SEEDS = tuple(range(0, TOTAL_SEEDS, 250))
SERVICE = "FAKE"
WORKER = "eu-worker"
BUILTIN = ""  # the backend name of the built-in engine
BASE_OPTIONS = {"quality": "1080p", "service": SERVICE}
CHILD_FAILURES = ("download", "manifest", "licence", "decrypt", "mux")
DRAIN_ROUNDS = 60
REPLAY_WINDOW = timedelta(seconds=60)  # how long the event queue treats the same delivery as a replay


class ScenarioFailure(AssertionError): ...


class NetworkUsed(AssertionError): ...


class Killed(BaseException):
    """SIGKILL: nothing in the publish code catches it, so the process stops where it is."""


@dataclass
class Library:
    """One fake Sonarr instance: its episodes, the files it has imported, and its webhook secret."""

    name: str
    address: str
    token: str
    files: dict[int, tuple[int, ...]]  # episode ID -> every episode the same file covers
    has_file: set[int] = field(default_factory=set)

    def outputs(self, episode: int) -> tuple[str, str]:
        """The video one download of this episode's file makes, then its subtitles."""
        stem = "S01" + "".join(f"E{e:04d}" for e in self.files[episode])
        return f"{stem}.mkv", f"{stem}.en.srt"


@dataclass
class Attempt:
    job_id: str
    item_id: str
    attempt_id: str
    backend: str
    generation: int
    staging: Path | None = None  # where the worker wrote its download; a resumed run publishes from there


@dataclass
class World:
    seed: int
    root: Path
    rng: random.Random
    libraries: list[Library]
    coord: JobCoordinator = field(init=False)
    store: jobs.JobStore = field(init=False)
    events: sonarr_events.EventQueue = field(init=False)
    clock: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)
    healthy: bool = False  # from the drain on: no more kills
    kill_at: tuple[int, bool] | None = None  # this publish's file move to die at, and whether after it
    moves: int = 0  # file moves in this publish
    inflight: list[Attempt] = field(default_factory=list)
    running: dict[str, set[str]] = field(default_factory=lambda: {BUILTIN: set(), WORKER: set()})  # what each has
    finished: set[str] = field(default_factory=set)  # downloads done whose result no run has recorded yet
    unconfirmed: dict[tuple[str, str], tuple[str, str] | None] = field(default_factory=dict)  # submission -> attempt
    publishes: Counter[str] = field(default_factory=Counter)  # files moved into the library, less those moved out
    sent: list[tuple[str, dict, datetime]] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)
    counter: int = 0
    stale_rejected: int = 0

    def __post_init__(self) -> None:
        self.data = self.root / "data"
        self.data.mkdir()
        self.open_process()
        routed = {SERVICE: {"worker": WORKER}} if self.rng.random() < 0.5 else {}  # else the built-in engine
        self.coord.config_store.write({"settings": {"workers": [{"name": WORKER}]}, "service_defaults": routed})
        self.config = self.coord.config_store.config_path()
        self.config_digest = file_digest(self.config)
        self.downloads = sync._coord_downloads(self.coord)
        self.downloads.mkdir()
        for library in self.libraries:
            self.events.configure(library.name, library.address, library.token)

    def open_process(self) -> None:
        """A new process: a coordinator with nothing in memory, over the same durable files."""
        self.coord = JobCoordinator(
            data_dir=self.data, clock=lambda: self.clock, timezone_provider=lambda: ZoneInfo("UTC")
        )
        self.store = self.coord.job_store()
        self.events = sonarr_events.EventQueue(self.data, clock=lambda: self.clock.timestamp())

    def tick(self) -> datetime:
        self.clock += timedelta(seconds=1)
        return self.clock

    def next_id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter:05d}"

    def library(self, name: str | None) -> Library:
        return next(lib for lib in self.libraries if lib.name == name)

    def children(self, *, active_jobs: bool = False):
        for job in self.store.load():
            if not active_jobs or job.state in jobs.ACTIVE_JOB_STATES:
                for child in job.children:
                    yield job, child


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_world(seed: int, root: Path) -> World:
    rng = random.Random(seed)
    libraries = []
    next_episode = 100
    for index in range(rng.choice((1, 1, 2))):
        name = ("main", "anime")[index]
        files: dict[int, tuple[int, ...]] = {}
        for _ in range(rng.randint(1, 4)):
            covered = tuple(range(next_episode, next_episode + (2 if rng.random() < 0.3 else 1)))
            next_episode += len(covered)
            files.update(dict.fromkeys(covered, covered))
        libraries.append(Library(name, f"http://sonarr-{name}.invalid", f"token-{name}-{seed}", files))
    return World(seed, root.resolve(), rng, libraries)  # resolved: the publish code resolves its folders


# Scheduled and event-driven sync: the library is authoritative; wanted episodes have no file yet.
def sync_library(world: World, library: Library) -> None:
    rescan(world, library)
    wanted = sorted(set(library.files) - library.has_file)
    pending = {
        child.request.sonarr_episode_id
        for job, child in world.children(active_jobs=True)
        if job.request.sonarr == library.name and child.state in jobs.ACTIVE_CHILD_STATES
    }
    if world.rng.random() < 0.6:  # the scheduler's own filter; otherwise admission alone must refuse duplicates
        wanted = [episode for episode in wanted if episode not in pending]
    if not wanted:
        return
    items = tuple(jobs.episode_item(library.name, episode) for episode in wanted)
    request = jobs.NormalizedJobRequest(None, None, items, BASE_OPTIONS, library.name)
    now = world.tick()
    result = world.store.admit(request, job_id=f"{now:%Y%m%d-%H%M%S}-{world.counter:06x}", now=now)
    world.counter += 1
    world.trace.append(f"sync {library.name} {wanted} -> {type(result).__name__}")
    assert isinstance(result, jobs.Added | jobs.AlreadyQueued | jobs.Refused), result
    assert not (pending & set(wanted) and isinstance(result, jobs.Added)), "admission queued active work again"
    if isinstance(result, jobs.Refused):
        assert result.code in ("partial_overlap", "active_failed_child"), result


def send_event(world: World) -> None:
    library = world.rng.choice(world.libraries)
    if world.rng.random() < 0.3:  # Sonarr gained an episode; only the event (or the next schedule) reveals it
        episode = max(e for lib in world.libraries for e in lib.files) + 1
        library.files[episode] = (episode,)
    before = world.events.pending()
    roll = world.rng.random()
    recent = [(name, body) for name, body, at in world.sent if world.clock - at < REPLAY_WINDOW]
    if roll < 0.15 and recent:  # replay: the same delivery again must not create new work
        name, body = world.rng.choice(recent)
        lib = world.library(name)
        assert world.events.accept(lib.name, lib.address, lib.token, body)
        world.trace.append(f"replay {name}")
        assert world.events.pending() == before, "a replayed event created new pending work"
        return
    body = {"eventType": world.rng.choice(("Download", "SeriesAdd", "Grab")), "eventId": world.next_id("event")}
    if roll < 0.3:  # unauthenticated: wrong secret, another instance's secret, or none
        other = world.rng.choice(world.libraries)
        token = world.rng.choice(("", "forged", other.token if other is not library else "forged"))
        accepted = world.events.accept(library.name, library.address, token, body)
        world.trace.append(f"forged event {library.name}")
        assert not accepted, "an unauthenticated event was accepted"
        assert world.events.pending() == before, "an unauthenticated event created pending work"
        return
    assert world.events.accept(library.name, library.address, library.token, body)
    world.sent.append((library.name, body, world.clock))
    world.trace.append(f"event {library.name}")
    assert library.name in world.events.pending()


def reconcile_events(world: World) -> None:
    pending = list(world.events.pending().items())
    world.rng.shuffle(pending)  # out-of-order handling across instances
    for name, generation in pending:
        sync_library(world, world.library(name))
        if world.rng.random() < 0.2:  # a new event lands while this one is reconciled: it must survive completion
            library = world.library(name)
            body = {"eventType": "Download", "eventId": world.next_id("event")}
            assert world.events.accept(library.name, library.address, library.token, body)
            world.events.complete(name, generation)
            assert name in world.events.pending(), "completing an older generation dropped a newer event"
        else:
            world.events.complete(name, generation)
        world.trace.append(f"reconcile events {name}")


def covered_episodes(world: World, job: jobs.DownstreamJob, child: jobs.JobChild) -> tuple[int, ...]:
    library = world.library(job.request.sonarr)
    episode = child.request.sonarr_episode_id
    assert episode is not None
    return library.files[episode]


def rescan(world: World, library: Library) -> None:
    """Sonarr scans its folder: every episode whose video is there has its file."""
    for episode in library.files:
        if (world.downloads / library.name / library.outputs(episode)[0]).is_file():
            library.has_file.add(episode)


def route(world: World) -> str:
    """Where a new attempt goes, as the settings say: the service's worker, or the built-in engine."""
    name = sync.configured_worker_for_service(SERVICE, coordinator=world.coord)
    if name:
        worker = sync._find_worker_config(name, sync._worker_configs(world.coord))
        assert worker is not None and worker.get("enabled") is not False, f"{SERVICE} routed to unusable {name}"
    return name


def start(world: World, job: jobs.DownstreamJob, child: jobs.JobChild) -> None:
    library = world.library(job.request.sonarr)
    covered = covered_episodes(world, job, child)
    rescan(world, library)
    if set(covered) <= library.has_file:  # the run rechecks Sonarr first: an imported file is not downloaded again
        world.store.complete_child(job.id, child.id, now=world.tick())
        world.trace.append(f"skip imported {child.id}")
        return
    if len(covered) > 1 and child.coverage_owner is False:
        try:
            world.store.claim_episodes(job.id, child.request.id, covered)
        except jobs.AttemptConflict:
            world.trace.append(f"claim refused {child.id}")
            return
        world.trace.append(f"claimed {child.id} {covered}")
    backend = route(world)
    attempt_id = world.next_id("attempt")
    if world.rng.random() < 0.3:  # submit first, then confirm: a restart in between leaves the outcome uncertain
        submission = jobs.Submission(backend, SERVICE, "title", str(world.downloads), (child.request.id,), world.tick())
        updated = world.store.set_child_submission(job.id, child.id, submission)
        reached = world.rng.random() < 0.7
        world.unconfirmed[job.id, child.id] = (attempt_id, backend) if reached else None
        if reached:
            world.running[backend].add(attempt_id)
            generation = next(c for c in updated.children if c.id == child.id).attempt_generation
            world.inflight.append(Attempt(job.id, child.id, attempt_id, backend, generation))
        world.trace.append(f"submit {child.id} {attempt_id}@{backend or 'builtin'} reached={reached}")
        if world.rng.random() < 0.5:
            confirm_submission(world, job.id, child.id)
        return
    updated = world.store.start_child_attempt(
        job.id, child.id, attempt_id, state="downloading", backend=backend, now=world.tick()
    )
    generation = next(c for c in updated.children if c.id == child.id).attempt_generation
    world.running[backend].add(attempt_id)
    world.inflight.append(Attempt(job.id, child.id, attempt_id, backend, generation))
    world.trace.append(f"start {child.id} {attempt_id}@{backend or 'builtin'}")


def observe(world: World, attempt: tuple[str, str] | None) -> jobs.AttemptObservation:
    """What the worker says about an attempt: still downloading, finished, or unknown to it."""
    if attempt is not None and attempt[0] in world.running.get(attempt[1], ()):
        status = "completed" if attempt[0] in world.finished else "downloading"
        return jobs.AttemptObservation(status, attempt_id=attempt[0])
    return jobs.AttemptObservation("missing")


def confirm_submission(world: World, job_id: str, child_id: str) -> None:
    attempt = world.unconfirmed.pop((job_id, child_id))
    try:
        world.store.reconcile_child_attempt(job_id, child_id, None, observe(world, attempt))
    except (jobs.AttemptConflict, jobs.JobStoreError) as error:
        if not refused(error):
            raise
        world.trace.append(f"confirm superseded {child_id}")
        return
    world.trace.append(f"confirm {child_id}")


def attempt_run(world: World, attempt: Attempt) -> sync.EpisodeRun:
    """The run that owns an attempt, as a new or resumed run binds it: its card names the attempt, its generation."""
    job, child = fresh(world, attempt.job_id, attempt.item_id)
    run = sync.EpisodeRun({}, {"service": SERVICE}, "direct", batch=job.id, direct_child=child, coordinator=world.coord)
    run.card.update(job_id=attempt.attempt_id, backend=attempt.backend)
    run.attempt_generation = attempt.generation
    return run


def forget(world: World, attempt: Attempt) -> None:
    """The worker's result is recorded or the worker stopped the attempt: nothing of it is left to collect."""
    world.inflight.remove(attempt)
    world.running[attempt.backend].discard(attempt.attempt_id)
    world.finished.discard(attempt.attempt_id)


def deliver(world: World, attempt: Attempt, outcome: str) -> None:
    if attempt.attempt_id in world.finished:
        outcome = "completed"  # the download already finished on the worker: a resumed run collects it
    if outcome != "completed":
        report_failure(world, attempt, outcome)
        return
    world.finished.add(attempt.attempt_id)
    run = attempt_run(world, attempt)
    if attempt.staging is None:
        attempt.staging = download(world, attempt, run)
    kill = "none" if world.healthy else world.rng.choices(("none", "mid-publish", "after-publish"), (80, 10, 10))[0]
    world.moves = 0
    world.kill_at = (world.rng.choice((1, 2)), world.rng.random() < 0.5) if kill == "mid-publish" else None
    try:
        outcome = publish(world, attempt, run)
        if kill == "after-publish":  # moved and imported, but the process dies before the item is marked complete
            raise Killed
        run.finish(outcome)
    except Killed:
        world.kill_at = None
        run.log.close()  # the process dies, and its files with it
        world.trace.append(f"kill-{kill} {attempt.attempt_id}")
        restart(world)
        return
    except jobs.AttemptConflict as conflict:
        run.finish("stale", str(conflict))
    forget(world, attempt)
    if run.card["outcome"] == "stale":
        world.stale_rejected += 1
        world.trace.append(f"stale {attempt.attempt_id} rejected")
    else:
        world.trace.append(f"completed {attempt.attempt_id}")
    # As the run's own cleanup does: a run that lost its attempt leaves the staging to the attempt's owner.
    if not sync._has_unconfirmed_attempt(run) and not sync._taken_over(run):
        sync._discard_staging(attempt.staging, world.coord)


def download(world: World, attempt: Attempt, run: sync.EpisodeRun) -> Path:
    """The worker downloads into the run's staging folder: the video and its subtitles."""
    job, child = fresh(world, attempt.job_id, attempt.item_id)
    library = world.library(job.request.sonarr)
    staging = sync._staging_root(world.coord) / run.id
    staging.mkdir(parents=True)
    for name in library.outputs(covered_episodes(world, job, child)[0]):
        (staging / name).write_text(f"{library.name}/{name}\n", encoding="utf-8")
    return staging


def publish(world: World, attempt: Attempt, run: sync.EpisodeRun) -> str:
    """Move the download into the library through the publish journal, as a direct run does. A resumed run whose
    attempt an earlier process already moved (it died before marking the item complete) finds the files there."""
    job, child = fresh(world, attempt.job_id, attempt.item_id)
    library = world.library(job.request.sonarr)
    covered = covered_episodes(world, job, child)
    out = world.downloads / library.name
    video = library.outputs(covered[0])[0]
    assert attempt.staging is not None
    if sync._staging_has_files(attempt.staging) or sync._publish_journal_path(attempt.staging, world.coord).exists():
        outcome, _ = sync._publish_staged_direct_outputs(
            run, attempt.staging, out, [video], str(attempt.staging), require_video=True
        )
    else:
        out.mkdir(parents=True, exist_ok=True)
        with sync._publish_lock(out):
            run.verify_ownership()
            outcome, _, _ = sync._direct_output_outcome([video], [], [], out, str(out), require_video=True)
        world.trace.append(f"redeliver {attempt.attempt_id}")
    rescan(world, library)  # told to import: Sonarr takes the one file for every episode it covers
    return outcome


def tracked_move(world: World, real, src: Path, dst: Path, on_copy=None) -> None:
    """Each file move the publish code makes, counted into or out of the library, and killed where the scenario
    says: just before or just after one of them."""
    world.moves += 1
    if world.kill_at == (world.moves, False):
        raise Killed
    real(src, dst, on_copy)
    for path, change in ((Path(dst), 1), (Path(src), -1)):
        if path.is_relative_to(world.downloads) and ".downstream-staging" not in path.parts:
            world.publishes[path.relative_to(world.downloads).as_posix()] += change
    if world.kill_at == (world.moves, True):
        raise Killed


def report_failure(world: World, attempt: Attempt, outcome: str) -> None:
    forget(world, attempt)
    expected = dict(
        expected_attempt_id=attempt.attempt_id,
        expected_backend=attempt.backend,
        expected_generation=attempt.generation,
    )
    try:
        world.store.verify_attempt_ownership(
            attempt.job_id,
            attempt.item_id,
            attempt_id=attempt.attempt_id,
            backend=attempt.backend,
            generation=attempt.generation,
        )
    except (jobs.AttemptConflict, ValueError):
        world.stale_rejected += 1
        world.trace.append(f"stale {attempt.attempt_id} rejected")
        return
    scope, code = ("shared", "provider_access") if outcome == "shared" else ("child", world.rng.choice(CHILD_FAILURES))
    failure = jobs.FailureClassification(scope, code)
    world.store.fail_child(attempt.job_id, attempt.item_id, failure, now=world.tick(), **expected)
    world.trace.append(f"{outcome} {attempt.attempt_id}")


def stall(world: World) -> None:
    """Ten minutes without progress: the run asks the worker to stop. Confirmed, it clears the attempt and the item is
    submitted again. Unconfirmed, the worker may still be downloading: the item keeps its attempt and the job pauses."""
    owned = [a for a in world.inflight if owns(world, a) and a.attempt_id not in world.finished]
    if not owned:
        return
    attempt = world.rng.choice(owned)
    run = attempt_run(world, attempt)
    if world.rng.random() < 0.6:
        forget(world, attempt)  # the worker stopped it and said so
        run.ended_attempt = attempt.attempt_id
        sync._clear_ended_attempt(run, world.coord)
        run.log.close()
        world.coord.active_runs.discard(run.id)
        world.trace.append(f"stall {attempt.attempt_id}")
        return
    run.card["unconfirmed_job"] = {"backend": attempt.backend, "job_id": attempt.attempt_id}
    run.finish("failed", "No download progress for ten minutes. Could not confirm the worker stopped.")
    world.trace.append(f"unconfirmed-stall {attempt.attempt_id}")


def owns(world: World, attempt: Attempt) -> bool:
    job = world.store.get_job(attempt.job_id)
    child = job.find_child(attempt.item_id) if job else None
    return bool(child and child.attempt_job_id == attempt.attempt_id and child.attempt_generation == attempt.generation)


def retry(world: World, job_id: str, item_ids: list[str] | None) -> None:
    before = world.store.get_job(job_id)
    assert before is not None
    overrides = {"quality": world.rng.choice(("720p", "2160p"))} if world.rng.random() < 0.5 else None
    try:
        after = world.store.retry_items(job_id, item_ids, now=world.tick(), effective_options=overrides)
    except jobs.JobStoreError as error:
        if not refused(error):
            raise
        world.trace.append(f"retry refused {job_id} {item_ids}")
        return
    assert [c.id for c in after.children] == [c.id for c in before.children], "retry renumbered the job's items"
    assert base_options(after) == base_options(before), "a temporary retry option changed the job's defaults"
    world.trace.append(f"retry {job_id} {item_ids} {overrides}")


def retry_with_rollback(world: World, job: jobs.DownstreamJob, child: jobs.JobChild) -> None:
    """Activity retry staged, then rolled back (the slot it needed went away): the job returns exactly as it was."""
    request = replace(job.request, items=(child.request,), effective_options={**BASE_OPTIONS, "quality": "480p"})
    staged = world.store.stage_activity_retry(job.id, request, reserve=lambda: None)
    if not isinstance(staged, tuple):
        world.trace.append(f"activity retry refused {child.id}")
        return
    before, after = staged
    restored = world.store.rollback_activity_retry(before, after, {child.request.id})
    assert restored is not None
    assert restored.children == before.children, "rollback left the retried item changed"
    assert restored.state == before.state
    world.trace.append(f"rollback retry {child.id}")


def refused(error: Exception) -> bool:
    """The store refused the change (a ValueError, which it wraps in JobStoreError), rather than failing to save."""
    return isinstance(error, ValueError) or isinstance(error.__cause__, ValueError)


def base_options(job: jobs.DownstreamJob) -> dict:
    return {k: v for k, v in job.request.runtime_options().items() if k != "item_options"}


def restart(world: World) -> None:
    """The process dies: the built-in engine's downloads die with it, a remote worker's keep running and it keeps the
    ones that finished. A fresh process reconciles every attempt it had, then settles each publish a kill left part
    done whose attempt will not resume, before resubmitting anything."""
    before = world.store.load()
    lost = world.running[BUILTIN]
    world.inflight = [a for a in world.inflight if a.attempt_id not in lost]
    world.finished -= lost
    world.running[BUILTIN] = set()
    world.open_process()
    assert world.store.load() == before, "jobs changed across restart"
    unconfirmed = dict(world.unconfirmed)
    world.unconfirmed.clear()

    def probe(job: jobs.DownstreamJob, child: jobs.JobChild) -> jobs.AttemptObservation:
        if child.attempt_job_id is not None:
            return observe(world, (child.attempt_job_id, child.attempt_backend or BUILTIN))
        return observe(world, unconfirmed.get((job.id, child.id)))

    records = world.coord.reconcile_startup(probe)
    journals = world.coord.runs_dir() / "publish-journals"
    left = len(list(journals.glob("*.json")))
    sync.settle_publish_journals(records, world.coord)
    settled = left - len(list(journals.glob("*.json")))
    world.trace.append(f"restart lost={sorted(lost)}" + (f" settled={settled}" if settled else ""))


def rollback_worker(world: World) -> None:
    """Settings move the service between the worker and the built-in engine; attempts started stay pinned."""
    to_worker = not route(world)

    def edit(config: dict) -> None:
        defaults = config.setdefault("service_defaults", {})
        if to_worker:
            defaults[SERVICE] = {"worker": WORKER}
        else:
            defaults.pop(SERVICE, None)

    world.coord.config_store.update(edit, normalized=False)
    world.config_digest = file_digest(world.config)
    assert route(world) == (WORKER if to_worker else BUILTIN)
    world.trace.append(f"route {route(world) or 'builtin'}")


def check_invariants(world: World) -> None:
    """No episode downloads twice at once, by the store's owners or by what the workers are running; no finished item
    keeps an attempt; the configuration on disk is what settings last saved."""
    owners: dict[str, str] = {}
    for job, child in world.children():
        if child.state in jobs.TERMINAL_CHILD_STATES:
            assert child.attempt_job_id is None and child.submission is None, (
                f"{child.id} {child.state} kept its attempt"
            )
            continue
        if job.state not in jobs.ACTIVE_JOB_STATES or (child.attempt_job_id is None and child.submission is None):
            continue
        for key in {child.request.id, *child.covered_items}:
            assert key not in owners, f"{key} is downloading in {owners[key]} and {child.id}"
            owners[key] = child.id
    downloading: dict[tuple[str, int], str] = {}
    for attempt in world.inflight:
        if attempt.attempt_id not in world.running[attempt.backend] or attempt.attempt_id in world.finished:
            continue
        job, child = fresh(world, attempt.job_id, attempt.item_id)
        library = world.library(job.request.sonarr)
        for episode in covered_episodes(world, job, child):
            key = (library.name, episode)
            assert key not in downloading, f"{key} is downloading in {downloading[key]} and {attempt.attempt_id}"
            downloading[key] = attempt.attempt_id
    assert file_digest(world.config) == world.config_digest, "the configuration changed outside settings"


def step(world: World) -> None:
    rng = world.rng
    roll = rng.random()
    waiting = [(j, c) for j, c in world.children(active_jobs=True) if startable(world, j, c)]
    retryable = [(j, c) for j, c in world.children() if c.state in ("failed", "stopped")]
    if roll < 0.18:
        sync_library(world, rng.choice(world.libraries))
    elif roll < 0.30:
        send_event(world)
    elif roll < 0.38:
        reconcile_events(world)
    elif roll < 0.55 and waiting:
        start(world, *rng.choice(waiting))
    elif roll < 0.72 and world.inflight:
        outcome = rng.choices(("completed", "failed", "shared"), (70, 25, 5))[0]
        deliver(world, rng.choice(world.inflight), outcome)
    elif roll < 0.77:
        stall(world)
    elif roll < 0.84 and retryable:
        job, child = rng.choice(retryable)
        retry(world, job.id, None if rng.random() < 0.4 else [child.request.id])
    elif roll < 0.87 and retryable:
        retry_with_rollback(world, *rng.choice(retryable))
    elif roll < 0.90 and world.unconfirmed:
        confirm_submission(world, *rng.choice(sorted(world.unconfirmed)))
    elif roll < 0.95:
        restart(world)
    else:
        rollback_worker(world)
    check_invariants(world)


def startable(world: World, job: jobs.DownstreamJob, child: jobs.JobChild) -> bool:
    return (
        job.state == "waiting"
        and child.state == "waiting"
        and child.attempt_job_id is None
        and child.submission is None
        and (job.id, child.id) not in world.unconfirmed
    )


def drain(world: World) -> None:
    """Healthy workers and no more kills from here on: everything left must finish, exactly once."""
    world.healthy = True
    for _ in range(DRAIN_ROUNDS):
        for attempt in world.rng.sample(world.inflight, len(world.inflight)):
            deliver(world, attempt, "completed")
        for key in sorted(world.unconfirmed):
            confirm_submission(world, *key)
        for job in world.store.load():
            if job.state == "paused":
                world.coord.pause_job(job.id, False)
            if any(c.state in ("failed", "stopped") for c in job.children):
                retry(world, job.id, None)
        reconcile_events(world)
        for library in world.libraries:
            sync_library(world, library)
        for job, child in list(world.children(active_jobs=True)):
            job, child = fresh(world, job.id, child.id)  # an earlier start this round may have settled it
            if startable(world, job, child):
                start(world, job, child)
        for key in sorted(world.unconfirmed):
            confirm_submission(world, *key)
        check_invariants(world)
        if settled(world):
            return
    raise AssertionError(f"not settled after {DRAIN_ROUNDS} rounds")


def fresh(world: World, job_id: str, child_id: str) -> tuple[jobs.DownstreamJob, jobs.JobChild]:
    job = world.store.get_job(job_id)
    assert job is not None
    child = job.find_child(child_id)
    assert child is not None
    return job, child


def settled(world: World) -> bool:
    return (
        not world.inflight
        and not world.unconfirmed
        and not world.events.pending()
        and all(set(lib.files) <= lib.has_file for lib in world.libraries)
        and all(job.state == "completed" for job in world.store.load())
    )


def check_outcome(world: World) -> None:
    expected = {
        f"{lib.name}/{name}" for lib in world.libraries for episode in lib.files for name in lib.outputs(episode)
    }
    on_disk = {
        p.relative_to(world.downloads).as_posix()
        for p in world.downloads.rglob("*")
        if p.is_file() and ".downstream-staging" not in p.relative_to(world.downloads).parts
    }
    assert on_disk == expected, f"files on disk {sorted(on_disk)} != expected {sorted(expected)}"
    for path in expected:
        assert (world.downloads / path).read_text(encoding="utf-8") == f"{path}\n"
    assert world.publishes == Counter(dict.fromkeys(expected, 1)), f"publish counts {dict(world.publishes)}"
    assert not list((world.coord.runs_dir() / "publish-journals").glob("*.json")), "a publish journal was left behind"
    for library in world.libraries:
        assert library.has_file == set(library.files), f"{library.name} missing {set(library.files) - library.has_file}"
    for job in world.store.load():
        for child in job.children:
            assert child.state == "completed", f"{job.id} ended {[c.state for c in job.children]}"
            assert child.attempt_job_id is None and child.submission is None, f"{child.id} completed, still owned"
        assert base_options(job) == BASE_OPTIONS, f"{job.id} defaults changed: {base_options(job)}"
    assert file_digest(world.config) == world.config_digest, "the configuration changed outside settings"
    assert world.events.pending() == {}
    restarted = jobs.JobStore(world.store.path).load()
    assert restarted == world.store.load(), "the durable store differs from what the process saw"


def run_scenario(seed: int, root: Path) -> World:
    world = build_world(seed, root)
    real_move = sync._move_with_exdev_fallback
    try:
        with mock.patch.object(
            sync,
            "_move_with_exdev_fallback",
            lambda src, dst, on_copy=None: tracked_move(world, real_move, src, dst, on_copy),
        ):
            for _ in range(world.rng.randint(10, 40)):
                step(world)
            drain(world)
            check_outcome(world)
    except NetworkUsed as error:
        raise NetworkUsed(f"seed {seed}: {error}") from error
    except Exception as error:
        recent = "\n  ".join(world.trace[-12:])
        raise ScenarioFailure(f"seed {seed}: {type(error).__name__}: {error}\n  last steps:\n  {recent}") from error
    return world


@pytest.fixture
def offline(monkeypatch):
    """Zero outbound network: any connection or name lookup fails the scenario."""

    def refuse(*args, **kwargs):
        raise NetworkUsed(f"network used: {args[:2]}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def chosen_seeds() -> tuple[int, ...]:
    raw = os.environ.get("RECOVERY_SEEDS", "")
    return tuple(int(s) for s in raw.split(",") if s.strip()) or FAST_SEEDS


@pytest.mark.parametrize("seed", chosen_seeds(), ids=lambda seed: f"seed-{seed}")
def test_recovery_scenario(seed, tmp_path, offline):
    run_scenario(seed, tmp_path)


@pytest.mark.slow
@pytest.mark.parametrize("shard", range(TOTAL_SEEDS // SHARD_SIZE), ids=lambda shard: f"seeds-{shard * SHARD_SIZE}")
def test_recovery_all_seeds(shard, offline):
    failures = []
    for seed in range(shard * SHARD_SIZE, (shard + 1) * SHARD_SIZE):
        with tempfile.TemporaryDirectory(prefix=f"recovery-{seed}-") as root:
            try:
                run_scenario(seed, Path(root))
            except (ScenarioFailure, NetworkUsed) as failure:
                failures.append(str(failure))
    seeds = [line.split(":", 1)[0].removeprefix("seed ") for line in failures]
    rerun = (
        f'RECOVERY_SEEDS={",".join(seeds)} uv run pytest "tests/web/test_recovery_scenarios.py::test_recovery_scenario"'
    )
    assert not failures, f"failing seeds: {', '.join(seeds)} (rerun: {rerun})\n" + "\n".join(failures)


def test_scenarios_are_repeatable(tmp_path, offline):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first, second = run_scenario(4242, tmp_path / "a"), run_scenario(4242, tmp_path / "b")
    assert first.trace == second.trace
    assert first.publishes == second.publishes


def test_scenarios_cover_every_recovery_path(tmp_path, offline):
    """The fixed subset must actually reach each path it claims to test."""
    seen: Counter[str] = Counter()
    for seed in FAST_SEEDS:
        root = tmp_path / str(seed)
        root.mkdir()
        world = run_scenario(seed, root)
        seen["stale"] += world.stale_rejected
        seen["combined"] += any(len(set(lib.files.values())) < len(lib.files) for lib in world.libraries)
        for line in world.trace:
            seen[line.split(" ", 1)[0]] += 1
            seen["settled"] += "settled=" in line
    for path in (
        "stale",
        "combined",
        "sync",
        "event",
        "replay",
        "forged",
        "reconcile",
        "submit",
        "confirm",
        "start",
        "completed",
        "failed",
        "shared",
        "stall",
        "unconfirmed-stall",
        "retry",
        "rollback",
        "restart",
        "route",
        "skip",
        "claim",
        "claimed",
        "kill-mid-publish",
        "kill-after-publish",
        "settled",
        "redeliver",
    ):
        assert seen[path], f"no fixed seed reaches {path}: {dict(seen)}"
