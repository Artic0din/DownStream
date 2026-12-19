"""A batch whose episodes need several settings groups runs them one after another, and keeps its slot throughout (#251).

Every test steps the real launchers, ``run_sync`` and ``main`` through the handoff with events: a group that has
``arrived`` joined the one before it and has not registered yet, which is when the batch used to lose its slot.
"""

from __future__ import annotations

import asyncio
import threading
from collections import defaultdict
from types import SimpleNamespace

import pytest

from downstream.downloader.core.engine import FakeEngine
from downstream.web import jobs
from downstream.web.coordinator import JobCoordinator

WAIT = 10
BATCH = "20261219-120000-abcdef"


class Groups:
    """Steps each settings group by its first episode's id: ``arrived`` -> ``enter`` -> ``running`` -> ``finish``."""

    def __init__(self, web, data_dir, monkeypatch):
        self.web = web
        self.monkeypatch = monkeypatch
        self.coord = JobCoordinator(data_dir=data_dir, engine=FakeEngine(), capacity_limit=1)
        self.arrived, self.enter, self.running, self.finish = (defaultdict(threading.Event) for _ in range(4))
        self.paused, self.resumed = threading.Event(), threading.Event()
        self.fails_before: dict[int, BaseException] = {}  # raised before the group registers
        self.crashes: dict[int, BaseException] = {}  # raised by the registered group
        self.fails: set[int] = set()  # the download fails, the group goes on
        self.audio: dict[int, str] = {}  # episode -> what adding its audio answers
        self.started: list[int] = []
        self.threads: dict[int, threading.Thread] = {}
        self.audio_thread: threading.Thread | None = None
        self.downloaded: list[int] = []
        self.held_slot = False
        self.releases = 0  # times the batch gave up a download slot it held
        release_slot = self.coord.release_slot

        def counted(job, *, keep_place=False):
            self.releases += job == BATCH and BATCH in self.coord.slot_jobs.get("", [])
            release_slot(job, keep_place=keep_place)

        sync = web.sonarr_sync
        monkeypatch.setattr(self.coord, "release_slot", counted)
        monkeypatch.setattr(sync, "chosen_episodes", self.chosen_episodes)
        monkeypatch.setattr(sync, "run_episodes", self.run_episodes)
        monkeypatch.setattr(sync, "notify", lambda *_a, **_kw: None)
        monkeypatch.setattr(web, "try_add_audio", self.try_add_audio)

    def chosen_episodes(self, ids):
        first = ids[0]
        self.started.append(first)
        self.threads[first] = threading.current_thread()
        self.arrived[first].set()
        assert self.enter[first].wait(WAIT)
        if error := self.fails_before.get(first):
            raise error
        return [{"id": i, "series": {"tvdbId": 1, "title": "Show"}} for i in ids]

    def download(self, coord, batch, episode_id):
        with coord.download_slot("", job=batch, batch=batch, limit_provider=lambda: 1):
            self.held_slot |= batch == BATCH
            self.running[episode_id].set()
            assert self.finish[episode_id].wait(WAIT)

    def run_episodes(self, _config, _settings, episodes, _manual, _replace, _kind, batch, *_a, **_kw):
        coord = self.web.sonarr_sync.current_coordinator()
        store = coord.job_store()

        def wait_while_paused(_seconds):
            self.paused.set()
            assert self.resumed.wait(WAIT)

        for ep in coord.iter_job_episodes(episodes, batch, sleep=wait_while_paused):
            child = coord.durable_child(batch, ep["id"])
            if child.state in jobs.TERMINAL_CHILD_STATES:
                continue
            self.download(coord, batch, ep["id"])
            self.downloaded.append(ep["id"])
            if error := self.crashes.get(ep["id"]):
                raise error
            if ep["id"] in self.fails:
                store.fail_child(batch, child.id, jobs.classify_failure())
            else:
                store.complete_child(batch, child.id)
        return 0

    def try_add_audio(self, episode_id, _want, _anyway=False):
        self.audio_thread = threading.current_thread()
        self.download(self.coord, BATCH, episode_id)
        return self.audio[episode_id]

    # ---- What launches a chain ----

    def request(self, groups):
        retries = [(ids, {"season_offset": n}, False, "", None, "") for n, ids in enumerate(groups, 1)]
        ids = [i for group in groups for i in group]
        return retries, self.web._grouped_retry_request(ids, retries, None, {})

    def retry(self, *groups):
        retries, request = self.request(groups)
        added = self.web.admit_download(self.coord.job_store(), request, BATCH, coordinator=self.coord)
        assert isinstance(added, jobs.Added)
        self.web.start_admitted_retry_groups(added, retries, coordinator=self.coord)

    def resume(self, *groups):
        self.coord.job_store().admit(self.request(groups)[1], job_id=BATCH)
        self.web.resume_queue(self.coord)

    def resume_audio(self, audio, downloads=()):
        """Resume a batch that adds audio to ``audio``'s episodes ({id: language}), then downloads ``downloads``."""
        options = {f"sonarr:{i}": {"kind": "audio_add", "audio": language} for i, language in audio.items()}
        options |= {f"sonarr:{i}": {"kind": "retry", "replace": False} for i in downloads}
        items = tuple(jobs.episode_item(i) for i in (*audio, *downloads))
        request = jobs.NormalizedJobRequest(
            None, None, items, {"kind": "audio_add", "audio": "fr", "item_options": options}
        )
        self.coord.job_store().admit(request, job_id=BATCH)
        self.web.resume_queue(self.coord)

    def before_group(self, number, action):
        """Call ``action`` as the launcher comes to start group ``number`` (from 1), every earlier group over."""
        run_sync, calls = self.web.run_sync, []

        def stepped(ids, **options):
            calls.append(ids)
            if len(calls) == number:
                if previous := options.get("after"):
                    previous.join(WAIT)
                    assert not previous.is_alive()
                return action(lambda: run_sync(ids, **options))
            return run_sync(ids, **options)

        self.monkeypatch.setattr(self.web, "run_sync", stepped)

    # ---- Steps and checks ----

    def let(self, *firsts):
        for first in firsts:
            self.enter[first].set()
            self.finish[first].set()

    def reach(self, first):
        assert self.arrived[first].wait(WAIT)

    def join(self):
        if self.audio_thread:  # it launches the downloads it falls back to, so it ends before they are listed
            self.audio_thread.join(WAIT)
        for thread in list(self.coord.sync_threads):
            thread.join(WAIT)
            assert not thread.is_alive()

    def call(self, handler, **request):
        app = {"_coordinator": self.coord}
        return asyncio.run(handler(SimpleNamespace(app=app, match_info={"batch": BATCH}, **request)))

    def assert_held(self, *, downloading_slot=True):
        assert self.coord.reserve_start("other") is False
        if downloading_slot:
            assert self.coord.slot_jobs[""] == [BATCH]

    def assert_over(self, *, releases=1):
        """The slot came back once: one other batch gets in, a third doesn't."""
        coord = self.coord
        snapshot = coord.queue_snapshot()
        assert BATCH not in snapshot.running_batches | snapshot.reserved_batches | snapshot.audio_pass_batches
        assert BATCH not in coord.batch_jobs
        assert BATCH not in coord.slot_jobs.get("", [])
        assert self.releases == (releases if self.held_slot else 0)
        assert coord.reserve_start("other") is True
        assert coord.reserve_start("third") is False


@pytest.fixture
def groups(tmp_path, monkeypatch):
    from downstream.web import web

    return Groups(web, tmp_path, monkeypatch)


both_chains = pytest.mark.parametrize("launch", ["retry", "resume"])


@both_chains
@pytest.mark.parametrize("count", [2, 3, 5])
def test_no_other_batch_gets_in_between_two_groups(groups, launch, count):
    getattr(groups, launch)(*([i] for i in range(1, count + 1)))
    for i in range(1, count + 1):
        groups.reach(i)
        groups.assert_held(downloading_slot=i > 1)
        groups.let(i)
    groups.join()
    assert groups.downloaded == list(range(1, count + 1))
    groups.assert_over()


@both_chains
def test_the_slot_is_kept_when_a_group_ends_before_the_next_is_launched(groups, launch):
    groups.let(1, 2)

    def launch_second(run_sync):
        groups.assert_held()
        return run_sync()

    groups.before_group(2, launch_second)
    getattr(groups, launch)([1], [2])
    groups.join()
    assert groups.downloaded == [1, 2]
    groups.assert_over()


@both_chains
def test_a_waiting_batch_gets_the_download_slot_only_after_the_last_group(groups, launch):
    getattr(groups, launch)([1], [2])
    groups.reach(1)
    groups.enter[1].set()
    assert groups.running[1].wait(WAIT)
    waiting, got_it = threading.Event(), threading.Event()

    def other():
        with groups.coord.download_slot(
            "", job="other", batch="other", limit_provider=lambda: 1, on_wait=lambda _limit: waiting.set()
        ):
            groups.downloaded.append("other")
            got_it.set()

    threading.Thread(target=other, daemon=True).start()
    assert waiting.wait(WAIT)
    groups.let(1)
    groups.reach(2)
    groups.let(2)
    assert got_it.wait(WAIT)
    assert groups.downloaded == [1, 2, "other"]


def test_a_download_group_after_an_audio_pass_keeps_the_slot(groups):
    groups.audio = {1: "added"}
    groups.resume_audio({1: "fr"}, [2])
    assert groups.running[1].wait(WAIT)
    groups.let(1)
    groups.reach(2)
    groups.assert_held()
    groups.let(2)
    groups.join()
    assert groups.downloaded == [2]
    groups.assert_over()


def test_the_downloads_an_audio_pass_falls_back_to_keep_the_slot(groups):
    groups.audio = {1: "fallback", 2: "fallback"}
    groups.let(1)
    groups.finish[2].set()
    groups.resume_audio({1: "fr", 2: "de"})  # one group for each language
    groups.reach(2)
    groups.assert_held()
    groups.let(2)
    groups.join()
    assert groups.downloaded == [1, 2]
    groups.assert_over()


@pytest.mark.parametrize("registers", [True, False])
def test_the_download_an_audio_pass_falls_back_to_takes_its_slot_over(groups, registers):
    groups.audio = {1: "fallback", 2: "asked"}  # the question leaves the batch open after the download
    groups.finish[1].set()
    groups.finish[2].set()
    if not registers:
        groups.fails_before[1] = RuntimeError("Sonarr is down")
    groups.resume_audio({1: "fr", 2: "fr"})
    groups.reach(1)
    groups.assert_held()
    groups.let(1)
    groups.join()
    assert groups.downloaded == ([1] if registers else [])
    assert groups.coord.job_store().get_job(BATCH).state in jobs.ACTIVE_JOB_STATES
    groups.assert_over()


def test_a_fallback_still_to_register_keeps_the_slot_when_the_download_group_ends(groups):
    groups.audio = {1: "fallback"}
    groups.finish[1].set()
    groups.resume_audio({1: "fr"}, [2])
    groups.reach(1)
    groups.reach(2)
    groups.let(2)
    groups.threads[2].join(WAIT)
    assert groups.downloaded == [2]
    groups.assert_held()
    groups.let(1)
    groups.join()
    assert groups.downloaded == [2, 1]
    groups.assert_over()


def test_a_fallback_keeps_the_slot_when_another_worker_of_its_batch_ends_first(groups):
    groups.audio = {1: "fallback"}
    groups.resume_audio({1: "fr"})
    assert groups.running[1].wait(WAIT)
    worker = {"episodes": [], "stubs": {}, "closed": False}
    groups.coord.register_batch_worker(BATCH, worker)  # such as a retry in the batch
    groups.finish[1].set()
    groups.reach(1)
    groups.coord.unregister_batch_worker(BATCH, worker)
    groups.assert_held()
    groups.let(1)
    groups.join()
    assert groups.downloaded == [1]
    groups.assert_over()


@both_chains
@pytest.mark.parametrize("how", ["download", "crash"])
def test_later_groups_still_run_when_the_first_fails(groups, launch, how):
    if how == "crash":
        groups.crashes[1] = RuntimeError("boom")
    else:
        groups.fails.add(1)
    getattr(groups, launch)([1], [2])
    groups.let(1)
    groups.reach(2)
    groups.assert_held()
    groups.let(2)
    groups.join()
    states = [child.state for child in groups.coord.job_store().get_job(BATCH).children]
    assert states == ["failed", "completed"]
    groups.assert_over()


@both_chains
@pytest.mark.parametrize("failing", [1, 2, 3])
def test_a_group_that_ends_before_it_registers_neither_loses_nor_leaks_the_slot(groups, launch, failing):
    groups.fails_before[failing] = RuntimeError("Sonarr is down")
    getattr(groups, launch)([1], [2], [3])
    for i in (1, 2, 3):
        groups.reach(i)
        groups.assert_held(downloading_slot=bool(groups.downloaded))
        groups.let(i)
    groups.join()
    assert groups.downloaded == [i for i in (1, 2, 3) if i != failing]
    groups.assert_over()


@both_chains
@pytest.mark.parametrize("failing", [1, 2, 3])
def test_a_group_whose_thread_cannot_start_ends_the_chain(groups, launch, failing):
    class NoMoreThreads(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    def without_threads(run_sync):
        with groups.monkeypatch.context() as patch:
            patch.setattr(threading, "Thread", NoMoreThreads)
            return run_sync()

    groups.let(1, 2, 3)
    groups.before_group(failing, without_threads)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        getattr(groups, launch)([1], [2], [3])
    groups.join()
    assert groups.downloaded == list(range(1, failing))  # nothing waits for the group that never started
    groups.assert_over()


@both_chains
def test_the_slot_outlives_a_failed_launch_while_an_earlier_group_runs(groups, launch):
    def refuse(*_a, **_kw):
        raise RuntimeError("can't start new thread")

    run_sync = groups.web.run_sync
    groups.monkeypatch.setattr(
        groups.web, "run_sync", lambda ids, **kw: refuse() if kw.get("after") else run_sync(ids, **kw)
    )
    with pytest.raises(RuntimeError, match="can't start new thread"):
        getattr(groups, launch)([1], [2])
    groups.reach(1)
    groups.assert_held(downloading_slot=False)
    groups.let(1)
    groups.join()
    assert groups.downloaded == [1]
    groups.assert_over()


def test_a_refused_group_ends_the_chain(groups):
    groups.let(1)
    groups.before_group(2, lambda _run_sync: jobs.ADMISSION_CAPACITY_REFUSAL)
    with pytest.raises(groups.web.web.HTTPException):
        groups.retry([1], [2])
    groups.join()
    assert groups.downloaded == [1]
    groups.assert_over()


@both_chains
@pytest.mark.parametrize("moment", ["before the next group", "as the next group looks up its episodes"])
def test_stopping_the_batch_between_groups_frees_the_slot_and_runs_nothing_more(groups, launch, moment):
    stop = groups.web.stop_job
    if moment == "before the next group":
        sync, fetch = groups.web.sonarr_sync, groups.run_episodes

        def stop_as_the_first_ends(*args, **kwargs):
            try:
                return fetch(*args, **kwargs)
            finally:
                groups.call(stop)

        groups.monkeypatch.setattr(sync, "run_episodes", stop_as_the_first_ends)
        groups.let(1)
        getattr(groups, launch)([1], [2], [3])
    else:
        getattr(groups, launch)([1], [2], [3])
        groups.let(1)
        groups.reach(2)
        groups.assert_held()
        groups.call(stop)
        groups.let(2)
    groups.join()
    assert groups.downloaded == [1]
    assert groups.started == ([1] if moment == "before the next group" else [1, 2])
    states = [child.state for child in groups.coord.job_store().get_job(BATCH).children]
    assert states == ["completed", "cancelled", "cancelled"]
    assert BATCH not in groups.coord.paused_jobs
    groups.assert_over()


def pause(groups, scope, pausing):
    action = "pause" if pausing else "resume"
    if scope == "queue":
        groups.call(groups.web.pause_all_jobs, path=f"/api/jobs/{action}-all")
    else:
        app = {"_coordinator": groups.coord}
        match = {"batch": BATCH, "action": action}
        asyncio.run(groups.web.pause_job(SimpleNamespace(app=app, match_info=match)))


@both_chains
@pytest.mark.parametrize("scope", ["queue", "batch"])
def test_pausing_between_groups_holds_the_next_one_until_resumed(groups, launch, scope):
    getattr(groups, launch)([1], [2])
    groups.let(1)
    groups.reach(2)
    pause(groups, scope, True)
    assert groups.coord.slot_jobs[""] == []  # a paused batch lends its download slot and keeps its place
    assert BATCH in groups.coord.job_order
    groups.let(2)
    assert groups.paused.wait(WAIT)
    assert groups.downloaded == [1]
    pause(groups, scope, False)
    groups.resumed.set()
    groups.join()
    assert groups.started == groups.downloaded == [1, 2]
    groups.assert_over(releases=2)  # once to pause, once at the end


@both_chains
@pytest.mark.parametrize("scope", ["queue", "batch"])
def test_resuming_between_groups_does_not_launch_the_next_one_twice(groups, launch, scope):
    getattr(groups, launch)([1], [2])
    groups.let(1)
    groups.reach(2)
    pause(groups, scope, True)
    pause(groups, scope, False)
    groups.assert_held(downloading_slot=False)
    groups.let(2)
    groups.join()
    assert groups.started == groups.downloaded == [1, 2]
    groups.assert_over(releases=2)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_shutting_down_between_groups_leaves_the_rest_for_the_next_start(groups, tmp_path):
    from aiohttp.test_utils import TestServer

    groups.coord.job_store().admit(groups.request([[1], [2]])[1], job_id=BATCH)
    groups.let(1)

    async def serve_until_the_handoff():
        server = TestServer(groups.web.build_app(coordinator=groups.coord, register_loops=False))
        await server.start_server()  # restore_queue launches the chain
        assert await asyncio.to_thread(groups.arrived[2].wait, WAIT)
        await asyncio.wait_for(server.close(), WAIT)

    asyncio.run(serve_until_the_handoff())
    groups.assert_held()
    groups.fails_before[2] = SystemExit()  # the process ends with the group not started
    groups.let(2)
    groups.join()
    groups.assert_over()

    del groups.fails_before[2]
    restarted = JobCoordinator(data_dir=tmp_path, engine=FakeEngine(), capacity_limit=1)
    assert groups.web.resume_queue(restarted) == 1
    for thread in list(restarted.sync_threads):
        thread.join(WAIT)
    assert groups.downloaded == [1, 2]
    assert restarted.job_store().get_job(BATCH).state == "completed"
    assert restarted.reserve_start("other") is True


def test_a_retry_in_the_same_batch_between_groups_needs_no_second_slot(groups):
    groups.fails.add(1)
    groups.retry([1], [2])
    groups.let(1)
    groups.reach(2)
    assert groups.web.reserve_activity_retry(BATCH, coordinator=groups.coord) is False
    groups.let(2)
    groups.join()
    groups.assert_over()


def test_a_chain_keeps_the_retry_priority_and_shows_the_group_that_runs(groups):
    retries, request = groups.request([[1], [2]])
    extra = {"options": {"--quality": "720"}, "service_options": {}}
    added = groups.web.admit_download(groups.coord.job_store(), request, BATCH, coordinator=groups.coord)
    groups.web.start_admitted_retry_groups(added, retries, extra=extra, coordinator=groups.coord)
    assert groups.coord.job_order[BATCH] < 0  # ahead of the picks waiting
    for i in (1, 2):
        groups.enter[i].set()
        assert groups.running[i].wait(WAIT)
        assert [ep["id"] for ep in groups.coord.running_jobs[BATCH]["episodes"]] == [i]
        groups.finish[i].set()
    groups.join()
    groups.assert_over()
