"""Seeded recovery scenarios (#171): the real JobStore, Sonarr event queue and atomic file writes, driven through random
admissions, authenticated events, worker results, stalls, retries, rollbacks and restarts against isolated fixtures.

Every scenario is repeatable from its seed. A fixed subset runs in the normal suite; all 10,000 run under
``-m slow``. Rerun chosen seeds with ``RECOVERY_SEEDS=12,345 uv run pytest tests/web/test_recovery_scenarios.py``.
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

import pytest

from downstream.web import jobs, sonarr_events
from downstream.web.files import write_atomic

TOTAL_SEEDS = 10_000
SHARD_SIZE = 100
FAST_SEEDS = tuple(range(0, TOTAL_SEEDS, 250))
BASE_OPTIONS = {"quality": "1080p", "service": "FAKE"}
CONFIG_TEXT = (
    "settings:\n  workers:\n    - {name: eu-worker, enabled: true}\nservice_defaults:\n  FAKE: {worker: eu-worker}\n"
)
CHILD_FAILURES = ("download", "manifest", "licence", "decrypt", "mux")
DRAIN_ROUNDS = 60


class ScenarioFailure(AssertionError): ...


class NetworkUsed(AssertionError): ...


@dataclass
class Library:
    """One fake Sonarr instance: its episodes, the files it has imported, and its webhook secret."""

    name: str
    address: str
    token: str
    files: dict[int, tuple[int, ...]]  # episode ID -> every episode the same file covers
    has_file: set[int] = field(default_factory=set)

    def path(self, episode: int) -> str:
        covered = self.files[episode]
        return f"{self.name}/S01" + "".join(f"E{e:04d}" for e in covered) + ".mkv"


@dataclass
class Attempt:
    job_id: str
    item_id: str
    attempt_id: str
    backend: str
    generation: int


@dataclass
class World:
    seed: int
    root: Path
    rng: random.Random
    libraries: list[Library]
    store: jobs.JobStore = field(init=False)
    events: sonarr_events.EventQueue = field(init=False)
    clock: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)
    routing: str = "eu-worker"
    inflight: list[Attempt] = field(default_factory=list)
    running: dict[str, set[str]] = field(default_factory=lambda: {"builtin": set(), "eu-worker": set()})
    unconfirmed: dict[tuple[str, str], tuple[str, str] | None] = field(default_factory=dict)  # submission -> attempt
    publishes: Counter[str] = field(default_factory=Counter)
    sent: list[tuple[str, dict]] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)
    counter: int = 0
    stale_rejected: int = 0

    def __post_init__(self) -> None:
        self.data = self.root / "data"
        self.downloads = self.root / "downloads"
        self.data.mkdir()
        self.downloads.mkdir()
        self.config = self.data / "config.yaml"
        self.config.write_text(CONFIG_TEXT, encoding="utf-8")
        self.config_digest = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.open_process()
        for library in self.libraries:
            self.events.configure(library.name, library.address, library.token)

    def open_process(self) -> None:
        self.store = jobs.JobStore(self.data / "jobs.json")
        self.events = sonarr_events.EventQueue(self.data)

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
    return World(seed, root, rng, libraries)


# Scheduled and event-driven sync: the library is authoritative; wanted episodes have no file yet.
def sync(world: World, library: Library) -> None:
    wanted = sorted(set(library.files) - library.has_file)
    if world.rng.random() < 0.6:  # the scheduler's own filter; otherwise admission alone must refuse duplicates
        pending = {
            child.request.sonarr_episode_id
            for job, child in world.children(active_jobs=True)
            if job.request.sonarr == library.name and child.state in jobs.ACTIVE_CHILD_STATES
        }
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
    if isinstance(result, jobs.Refused):
        assert result.code in ("partial_overlap", "active_failed_child"), result


def send_event(world: World) -> None:
    library = world.rng.choice(world.libraries)
    if world.rng.random() < 0.3:  # Sonarr gained an episode; only the event (or the next schedule) reveals it
        episode = max(e for lib in world.libraries for e in lib.files) + 1
        library.files[episode] = (episode,)
    before = world.events.pending()
    roll = world.rng.random()
    if roll < 0.15 and world.sent:  # replay: the same delivery again must not create new work
        name, body = world.rng.choice(world.sent)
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
    world.sent.append((library.name, body))
    world.trace.append(f"event {library.name}")
    assert library.name in world.events.pending()


def reconcile_events(world: World) -> None:
    pending = list(world.events.pending().items())
    world.rng.shuffle(pending)  # out-of-order handling across instances
    for name, generation in pending:
        sync(world, world.library(name))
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


def start(world: World, job: jobs.DownstreamJob, child: jobs.JobChild) -> None:
    library = world.library(job.request.sonarr)
    covered = covered_episodes(world, job, child)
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
    backend = world.routing
    attempt_id = world.next_id("attempt")
    if world.rng.random() < 0.3:  # submit first, then confirm: a restart in between leaves the outcome uncertain
        submission = jobs.Submission(backend, "FAKE", "title", str(world.downloads), (child.request.id,), world.tick())
        updated = world.store.set_child_submission(job.id, child.id, submission)
        reached = world.rng.random() < 0.7
        world.unconfirmed[job.id, child.id] = (attempt_id, backend) if reached else None
        if reached:
            world.running[backend].add(attempt_id)
            generation = next(c for c in updated.children if c.id == child.id).attempt_generation
            world.inflight.append(Attempt(job.id, child.id, attempt_id, backend, generation))
        world.trace.append(f"submit {child.id} {attempt_id}@{backend} reached={reached}")
        if world.rng.random() < 0.5:
            confirm_submission(world, job.id, child.id)
        return
    updated = world.store.start_child_attempt(
        job.id, child.id, attempt_id, state="downloading", backend=backend, now=world.tick()
    )
    generation = next(c for c in updated.children if c.id == child.id).attempt_generation
    world.running[backend].add(attempt_id)
    world.inflight.append(Attempt(job.id, child.id, attempt_id, backend, generation))
    world.trace.append(f"start {child.id} {attempt_id}@{backend}")


def observe(world: World, attempt: tuple[str, str] | None) -> jobs.AttemptObservation:
    if attempt is not None and attempt[0] in world.running.get(attempt[1], ()):
        return jobs.AttemptObservation("downloading", attempt_id=attempt[0])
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


def deliver(world: World, attempt: Attempt, outcome: str) -> None:
    world.inflight.remove(attempt)
    world.running[attempt.backend].discard(attempt.attempt_id)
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
    job = world.store.get_job(attempt.job_id)
    assert job is not None
    child = job.find_child(attempt.item_id)
    assert child is not None
    if outcome == "completed":
        library = world.library(job.request.sonarr)
        covered = covered_episodes(world, job, child)
        path = library.path(covered[0])
        destination = world.downloads / path
        assert not destination.exists(), f"{path} was published twice"
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(destination, f"{path}\n")
        world.publishes[path] += 1
        library.has_file.update(covered)  # Sonarr imports the one file for every episode it covers
        world.store.complete_child(attempt.job_id, attempt.item_id, now=world.tick(), **expected)
    else:
        scope, code = (
            ("shared", "provider_access") if outcome == "shared" else ("child", world.rng.choice(CHILD_FAILURES))
        )
        failure = jobs.FailureClassification(scope, code)
        world.store.fail_child(attempt.job_id, attempt.item_id, failure, now=world.tick(), **expected)
    world.trace.append(f"{outcome} {attempt.attempt_id}")


def stall(world: World) -> None:
    """Ten minutes without progress: stop the attempt and requeue it with temporary options. The worker may still
    answer later; that answer is stale."""
    owned = [a for a in world.inflight if owns(world, a)]
    if not owned:
        return
    attempt = world.rng.choice(owned)
    world.store.stop_child(
        attempt.job_id,
        attempt.item_id,
        expected_attempt_id=attempt.attempt_id,
        expected_backend=attempt.backend,
        expected_generation=attempt.generation,
    )
    world.trace.append(f"stall {attempt.attempt_id}")
    retry(world, attempt.job_id, [attempt.item_id])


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
    """The process dies: the built-in engine's downloads die with it, a remote worker's keep running. A fresh
    process reloads the durable store and reconciles every attempt it had before resubmitting anything."""
    before = world.store.load()
    lost = world.running["builtin"]
    world.inflight = [a for a in world.inflight if a.attempt_id not in lost]
    world.running["builtin"] = set()
    world.open_process()
    assert world.store.load() == before, "jobs changed across restart"
    unconfirmed = dict(world.unconfirmed)
    world.unconfirmed.clear()

    def probe(job: jobs.DownstreamJob, child: jobs.JobChild) -> jobs.AttemptObservation:
        if child.attempt_job_id is not None:
            return observe(world, (child.attempt_job_id, child.attempt_backend or ""))
        return observe(world, unconfirmed.get((job.id, child.id)))

    world.store.reconcile_startup(probe, now=world.tick())
    world.trace.append(f"restart lost={sorted(lost)}")


def rollback_worker(world: World) -> None:
    """The service goes back to the built-in engine; attempts already on the worker stay pinned to it."""
    world.routing = "builtin" if world.routing == "eu-worker" else "eu-worker"
    world.trace.append(f"route {world.routing}")


def check_no_duplicate_work(world: World) -> None:
    owners: dict[str, str] = {}
    for _, child in world.children(active_jobs=True):
        if child.attempt_job_id is None and child.submission is None:
            continue
        for key in {child.request.id, *child.covered_items}:
            assert key not in owners, f"{key} is downloading in {owners[key]} and {child.id}"
            owners[key] = child.id


def step(world: World) -> None:
    rng = world.rng
    roll = rng.random()
    waiting = [(j, c) for j, c in world.children(active_jobs=True) if startable(world, j, c)]
    retryable = [(j, c) for j, c in world.children() if c.state in ("failed", "stopped")]
    if roll < 0.18:
        sync(world, rng.choice(world.libraries))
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
    check_no_duplicate_work(world)


def startable(world: World, job: jobs.DownstreamJob, child: jobs.JobChild) -> bool:
    return (
        job.state == "waiting"
        and child.state == "waiting"
        and child.attempt_job_id is None
        and child.submission is None
        and (job.id, child.id) not in world.unconfirmed
    )


def drain(world: World) -> None:
    """Healthy workers from here on: everything left must finish, exactly once."""
    for _ in range(DRAIN_ROUNDS):
        for attempt in world.rng.sample(world.inflight, len(world.inflight)):
            deliver(world, attempt, "completed")
        for key in sorted(world.unconfirmed):
            confirm_submission(world, *key)
        for job in world.store.load():
            if job.state == "paused":
                world.store.set_job_paused(job.id, False, now=world.tick())
            if any(c.state in ("failed", "stopped") for c in job.children):
                retry(world, job.id, None)
        reconcile_events(world)
        for library in world.libraries:
            sync(world, library)
        for job, child in list(world.children(active_jobs=True)):
            job, child = fresh(world, job.id, child.id)  # an earlier start this round may have settled it
            if startable(world, job, child):
                start(world, job, child)
        for key in sorted(world.unconfirmed):
            confirm_submission(world, *key)
        check_no_duplicate_work(world)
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
    expected = {lib.path(episode) for lib in world.libraries for episode in lib.files}
    on_disk = {p.relative_to(world.downloads).as_posix() for p in world.downloads.rglob("*") if p.is_file()}
    assert on_disk == expected, f"files on disk {sorted(on_disk)} != expected {sorted(expected)}"
    for path in expected:
        assert (world.downloads / path).read_text(encoding="utf-8") == f"{path}\n"
    assert world.publishes == Counter(dict.fromkeys(expected, 1)), f"publish counts {dict(world.publishes)}"
    for library in world.libraries:
        assert library.has_file == set(library.files), f"{library.name} missing {set(library.files) - library.has_file}"
    for job in world.store.load():
        assert all(c.state == "completed" for c in job.children), f"{job.id} ended {[c.state for c in job.children]}"
        assert base_options(job) == BASE_OPTIONS, f"{job.id} defaults changed: {base_options(job)}"
    assert hashlib.sha256(world.config.read_bytes()).hexdigest() == world.config_digest, "configuration changed"
    assert world.events.pending() == {}
    restarted = jobs.JobStore(world.data / "jobs.json").load()
    assert restarted == world.store.load(), "the durable store differs from what the process saw"


def run_scenario(seed: int, root: Path) -> World:
    world = build_world(seed, root)
    try:
        for _ in range(world.rng.randint(10, 40)):
            step(world)
        drain(world)
        check_outcome(world)
    except NetworkUsed:
        raise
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
            except ScenarioFailure as failure:
                failures.append(str(failure))
    seeds = [line.split(":", 1)[0].removeprefix("seed ") for line in failures]
    assert not failures, f"failing seeds: {', '.join(seeds)} (rerun: RECOVERY_SEEDS={','.join(seeds)})\n" + "\n".join(
        failures
    )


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
        "retry",
        "rollback",
        "restart",
        "route",
        "skip",
        "claim",
    ):
        assert seen[path], f"no fixed seed reaches {path}: {dict(seen)}"
