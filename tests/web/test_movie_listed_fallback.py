"""A movie whose ladder tries an unlisted codec first takes the best listed step when the service can't supply it (#289)."""

from __future__ import annotations

import asyncio
import importlib
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from downstream.downloader.core.engine import EngineError, JobStarted
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.titles import Movie, Movies
from downstream.web import jobs
from tests.web.test_movies import MATRIX, env, on_services, set_config, video  # noqa: F401
from tests.web.test_refused_filters import OTHER_FAILURES, StandIn, adapter, server, work  # noqa: F401
from tests.web.test_workers import MockWorkerHTTP, _configure_worker

HEVC = {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080}
AVC = {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}
SMALL = {"codec": "AVC", "range": "SDR", "min": 720, "max": 720}
REFUSED = {
    "status": "failed",
    "error_code": "FILTERS_REJECTED",
    "error_message": "AMZN can't supply the codec or range asked for.",
}
NO_TRACK = {
    "status": "failed",
    "error_code": "DOWNLOAD_ERROR",
    "error_message": "Download failed: The Matrix (1999): There's no H.265 Video Track...",
}
MADE = {"status": "completed"}
NAMES = {codec: f"The.Matrix.1999.1080p.WEB-DL.{name}.mkv" for codec, name in (("HEVC", "H.265"), ("AVC", "H.264"))}


def failed(code: str, message: str) -> dict[str, str]:
    return {"status": "failed", "error_code": code, "error_message": message}


class Killed(BaseException):
    """Stands in for SIGKILL: no handler of DownStream's catches it."""


class Engine:
    """Downloader's jobs, which outlive a restart of DownStream. `answers` is how a job for each codec ends."""

    def __init__(self, fake: Any) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.asked: list[str] = []
        self.forced: list[bool] = []
        self.cancelled: list[str] = []
        self.reads_before_the_end = 0
        self.answers: dict[str, dict[str, Any]] = {"HEVC": REFUSED, "AVC": MADE}
        self.on_start: Callable[[dict], None] = lambda job: None
        self.on_read: Callable[[dict], None] = lambda job: None
        for name in ("start", "get", "list", "cancel"):
            fake.on_call(f"jobs.{name}", getattr(self, name))

    def start(self, service: str, title_id: str, *, options: Any = None, **_: Any) -> JobStarted:
        job = {
            "job_id": f"{len(self.asked) + 1:08d}",
            "service": service,
            "title_id": title_id,
            "created_time": datetime.now(timezone.utc).isoformat(),
            "status": "queued",
            "codec": options["vcodec"][0],
            "parameters": dict(options),
        }
        self.asked.append(job["codec"])
        self.forced.append(bool(options.get("force")))
        self.jobs[job["job_id"]] = job
        self.on_start(job)
        return JobStarted(job_id=job["job_id"], status="queued", created_time=job["created_time"])

    def get(self, job_id: str, **_: Any) -> dict[str, Any]:
        if job_id not in self.jobs:
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found")
        job = self.jobs[job_id]
        self.on_read(job)
        if self.reads_before_the_end:
            self.reads_before_the_end -= 1
        else:
            self.end(job)
        return dict(job)

    def end(self, job: dict[str, Any]) -> None:
        if job["status"] != "queued":
            return
        job.update(self.answers[job["codec"]])
        if job["status"] == "completed":
            name = NAMES[job["codec"]]
            (Path(job["parameters"]["output_dir"]) / name).write_bytes(b"film")
            job["output_files"] = [name]

    def list(self, **_: Any) -> list[dict[str, Any]]:
        return [dict(job) for job in self.jobs.values()]

    def cancel(self, job_id: str, **_: Any) -> Any:
        self.cancelled.append(job_id)
        if self.jobs[job_id]["status"] == "queued":
            self.jobs[job_id].update(status="cancelled", completed_time="now")
        return SimpleNamespace(action="cancelled")


class Film:
    """The Matrix asked for on AMZN with a ladder of HEVC, unlisted there, then AVC."""

    def __init__(self, parts: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sync, self.movies, self.downloads, self.fake, _ = parts
        self.monkeypatch = monkeypatch
        self.batch = ""
        self.ladder([HEVC, AVC, SMALL])
        self.offer(video(1080, codec="AVC"), video(720, codec="AVC"))
        self.engine = Engine(self.fake)
        self.boot()

    def boot(self) -> None:
        self.monkeypatch.setattr(self.sync, "no_cdm", lambda *a, **kw: "")
        self.monkeypatch.setattr(self.sync, "notify", lambda *a, **kw: None)
        self.monkeypatch.setattr(self.sync, "RETRY_AFTER", ())
        self.sync.set_engine(self.fake.sync())
        import downstream.web.web as page

        self.web = importlib.reload(page)

    def ladder(self, steps: list[dict]) -> None:
        ladder = {"name": "HEVC first", "blind": True, "steps": steps}
        set_config(self.sync, quality_ladders=[ladder], settings={"quality_ladder": "HEVC first"})

    def offer(self, *videos: dict) -> None:
        on_services(self.fake, {"AMZN": list(videos)})

    def request(self, **film: Any) -> jobs.NormalizedJobRequest:
        config = self.sync.read_file()
        return self.movies.movie_request(
            {}, {**MATRIX, **film}, "AMZN", "AMZN-603", config, self.downloads, self.fake.sync()
        )

    def admit(self, request: jobs.NormalizedJobRequest | None = None) -> None:
        self.batch = self.sync.job_store().admit(request or self.request()).job_id

    @property
    def job(self) -> jobs.DownstreamJob:
        return self.sync.job_store().get_job(self.batch)

    def run(self) -> str:
        self.sync.run_direct_child(self.job, self.job.children[0])
        return self.job.children[0].state

    def killed_run(self) -> None:
        with self.monkeypatch.context() as patch, pytest.raises(Killed):
            patch.setattr(self.sync, "_discard_staging", lambda *a, **k: False)  # a killed process cleans nothing up
            self.run()

    def restart(self) -> str:
        """DownStream started again over the same data folder, its queue restored, its download followed to its end."""
        importlib.reload(self.sync)
        importlib.reload(self.movies)
        self.boot()
        self.web.resume_queue()
        return self.ended()

    def ended(self) -> str:
        wait_for(lambda: self.job.state not in jobs.ACTIVE_JOB_STATES and not self.sync.COORDINATOR.active_runs)
        return self.job.children[0].state

    def call(self, handler: Any, **match: str) -> None:
        """A route of the page, as its button calls it."""
        asyncio.run(handler(make_mocked_request("POST", "/", match_info=match, app=web.Application())))

    @property
    def card(self) -> dict[str, Any]:
        return max(self.sync.list_run_cards(), key=lambda card: card["started"])

    @property
    def files(self) -> list[str]:
        return [p.name for p in (self.downloads / "radarr-603").rglob("*") if p.is_file()]


def wait_for(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 15
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


@pytest.fixture
def film(env: Any, monkeypatch: pytest.MonkeyPatch) -> Film:  # noqa: F811
    return Film(env, monkeypatch)


# ---- The two steps ----


@pytest.mark.parametrize("answer", [REFUSED, NO_TRACK, failed("TRACK_NOT_FOUND", "No video")])
def test_the_listed_step_is_downloaded_when_the_service_cant_supply_the_unlisted_one(film: Film, answer: dict) -> None:
    film.ladder([{**HEVC, "range": "HDR10"}, {**AVC, "min": 720, "max": 720}])
    film.engine.answers["HEVC"] = answer
    film.admit()
    assert film.run() == "completed"
    assert film.engine.asked == ["HEVC", "AVC"]
    wanted = [(job["parameters"]["quality"], job["parameters"]["range"]) for job in film.engine.jobs.values()]
    assert wanted == [([1080], ["HDR10"]), ([720], ["SDR"])]
    assert film.files == [NAMES["AVC"]]


def test_the_saved_result_is_the_quality_that_was_downloaded(film: Film) -> None:
    film.engine.answers["AVC"] = {
        "status": "completed",
        "track_progress": [{"label": "video 1080p SDR", "progress": 100}],
    }
    film.admit()
    film.run()
    command = film.card["command"]
    assert film.card["outcome"] == "downloaded"
    assert "AVC" in command and "HEVC" not in command
    assert [t["label"] for t in film.card["tracks"]] == ["video 1080p SDR H.264"]


def test_the_unlisted_step_alone_runs_when_the_service_has_it(film: Film) -> None:
    film.engine.answers["HEVC"] = MADE
    film.admit()
    assert film.run() == "completed"
    assert film.engine.asked == ["HEVC"]
    assert film.files == [NAMES["HEVC"]]


def test_the_listed_step_is_tried_once_and_again_only_by_a_retry(film: Film) -> None:
    film.engine.answers["AVC"] = NO_TRACK
    film.admit()
    assert film.run() == "failed"
    assert film.engine.asked == ["HEVC", "AVC"]  # never the 720p step, nor AVC twice

    film.sync.job_store().retry_failed(film.batch)
    film.engine.answers["AVC"] = MADE
    assert film.run() == "completed"
    assert film.engine.asked == ["HEVC", "AVC", "HEVC", "AVC"]


def test_the_listed_step_keeps_to_what_the_archive_already_has(film: Film) -> None:
    film.admit()
    film.run()
    assert film.engine.forced == [False, False]


@pytest.mark.parametrize(
    "answer",
    [
        failed("AUTH_FAILED", "Login failed: cookies expired"),
        failed("GEOFENCE", "Not available in your region"),
        failed("DOWNLOAD_ERROR", "Widevine licence refused"),
        failed("NETWORK_ERROR", "Connection refused"),
        failed("INVALID_INPUT", "Amazon supports AVC only"),
        failed("", "stopped"),
    ],
    ids=["sign-in", "region", "licence", "network", "invalid-input", "unknown"],
)
def test_another_failure_never_takes_the_listed_step(film: Film, answer: dict) -> None:
    film.engine.answers["HEVC"] = answer
    film.admit()
    assert film.run() == "failed"
    assert film.engine.asked == ["HEVC"]
    assert answer["error_message"] in film.card["cause"]


def test_with_nothing_listed_on_the_ladder_the_download_fails_as_before(film: Film) -> None:
    film.ladder([HEVC, {"codec": "AV1", "range": "", "min": 0, "max": 0}])
    film.admit()
    assert film.run() == "failed"
    assert film.engine.asked == ["HEVC"]
    assert film.card["cause"] == REFUSED["error_message"]


def test_a_first_step_that_wrote_a_video_is_not_followed_by_another(film: Film) -> None:
    film.engine.on_start = lambda job: (Path(job["parameters"]["output_dir"]) / "part.mkv").touch()
    film.admit()
    assert film.run() == "failed"
    assert film.engine.asked == ["HEVC"]


# ---- On a worker ----


@pytest.mark.parametrize("adapter", ["AMZN"], indirect=True)
@pytest.mark.parametrize("failure", [None, *OTHER_FAILURES], ids=["refused", "sign-in", "region", "network"])
def test_the_workers_own_answer_decides_here_and_through_a_relay(
    film: Film,
    adapter: type[StandIn],  # noqa: F811
    work: Callable[[dict], Any],  # noqa: F811
    failure: Exception | None,
) -> None:
    def in_the_worker(job: dict) -> None:
        if job["codec"] == "HEVC":
            [result] = ThreadPoolExecutor(1).map(work, [job["parameters"]])
            film.engine.answers["HEVC"] = failed(result.error_code, result.message)

    matrix = Movie(id_="amzn-603", service=adapter, name="The Matrix", year=1999)
    film.monkeypatch.setattr(adapter, "get_titles", lambda self: Movies([matrix]))
    adapter.failing = {1: lambda: failure} if failure else {}
    film.engine.on_start = in_the_worker
    film.admit()
    assert film.run() == ("failed" if failure else "completed")
    assert film.engine.asked == (["HEVC"] if failure else ["HEVC", "AVC"])


def test_the_listed_step_is_downloaded_on_a_remote_worker(film: Film) -> None:
    worker = MockWorkerHTTP(film.downloads, services=["AMZN"])
    asked: list[str] = []

    def start(body: dict) -> dict | None:
        asked.append(body["vcodec"][0])
        return None if asked[-1] == "AVC" else {"job_id": "00000001-hevc", "status": "queued", "created_time": ""}

    worker.on_start = start
    worker.on_get = lambda job_id, job: {**job, **REFUSED} if job_id == "00000001-hevc" else None
    try:
        film.admit()
        _configure_worker(film.sync, worker, service="AMZN")
        assert film.run() == "completed"
        assert asked == ["HEVC", "AVC"]
        assert film.card["backend"] == "eu-worker"
        assert len(film.files) == 1
        assert film.fake.recorded("jobs.start") == []
    finally:
        film.sync.COORDINATOR.close_workers()
        worker.close()


def test_a_job_paused_over_a_restart_waits_before_it_takes_the_listed_step(film: Film) -> None:
    worker = MockWorkerHTTP(film.downloads, services=["AMZN"])
    staging = film.downloads / ".downstream-staging" / "before-the-restart"
    staging.mkdir(parents=True)
    seen = f"{worker.worker_downloads}/{staging.relative_to(film.downloads)}"
    worker.jobs_data["00000001-hevc"] = {"job_id": "00000001-hevc", "parameters": {"output_dir": seen}, **REFUSED}
    asked: list[str] = []
    worker.on_start = lambda body: asked.append(body["vcodec"][0])
    try:
        film.admit()
        _configure_worker(film.sync, worker, service="AMZN")
        child = film.job.children[0].id
        film.sync.job_store().start_child_attempt(film.batch, child, "00000001-hevc", backend="eu-worker")
        film.sync.pause_job(film.batch, True)
        worker.draining = True  # it takes no new download for now
        running = threading.Thread(target=film.run, daemon=True)
        running.start()
        wait_for(lambda: film.job.children[0].listed_fallback_started)
        running.join(0.5)
        assert running.is_alive() and film.job.state == "paused"
        worker.draining = False
        film.sync.pause_job(film.batch, False)
        running.join(10)
        assert film.job.children[0].state == "completed" and asked == ["AVC"]
    finally:
        film.sync.COORDINATOR.close_workers()
        worker.close()


@pytest.mark.parametrize("wrote", [False, True], ids=["nothing-written", "video-written"])
def test_a_restart_follows_a_remote_workers_first_step_to_the_listed_one(film: Film, wrote: bool) -> None:
    worker = MockWorkerHTTP(film.downloads, services=["AMZN"])
    staging = film.downloads / ".downstream-staging" / "before-the-restart"
    staging.mkdir(parents=True)
    if wrote:
        (staging / "part.mkv").touch()
    seen = f"{worker.worker_downloads}/{staging.relative_to(film.downloads)}"
    worker.jobs_data["00000001-hevc"] = {"job_id": "00000001-hevc", "parameters": {"output_dir": seen}, **REFUSED}
    asked: list[str] = []
    worker.on_start = lambda body: asked.append(body["vcodec"][0])
    try:
        film.admit()
        _configure_worker(film.sync, worker, service="AMZN")
        child = film.job.children[0].id
        film.sync.job_store().start_child_attempt(film.batch, child, "00000001-hevc", backend="eu-worker")
        assert film.run() == ("failed" if wrote else "completed")
        assert asked == ([] if wrote else ["AVC"])
    finally:
        film.sync.COORDINATOR.close_workers()
        worker.close()


# ---- Stopped ----


def test_a_stop_during_the_first_step_ends_the_download(film: Film) -> None:
    film.engine.answers["HEVC"] = {}  # still downloading
    film.admit()
    running = threading.Thread(target=film.run, daemon=True)
    running.start()
    wait_for(lambda: film.engine.jobs and film.card.get("job_id"))
    film.call(film.web.stop_run, run_id=film.card["id"])
    running.join(10)
    assert not running.is_alive()
    assert film.engine.asked == ["HEVC"] and "00000001" in film.engine.cancelled
    assert film.job.children[0].state == "stopped"


def test_a_stop_that_the_refusal_beat_still_ends_the_download(film: Film) -> None:
    film.engine.on_read = lambda job: film.sync.stop_waiting_runs([film.card["id"]])  # as Stop does before it cancels
    film.admit()
    assert film.run() == "stopped"
    assert film.engine.asked == ["HEVC"] and film.engine.jobs["00000001"]["status"] == "failed"


@pytest.mark.parametrize("write", ["_clear_ended_attempt", "start_listed_fallback"])
def test_a_stop_as_the_listed_step_is_taken_still_ends_the_download(film: Film, write: str) -> None:
    owner = film.sync if write.startswith("_") else film.sync.job_store()
    real = getattr(owner, write)

    def stopped_first(*a: Any, **kw: Any) -> Any:
        film.call(film.web.stop_job, batch=film.batch)
        return real(*a, **kw)

    film.admit()
    film.monkeypatch.setattr(owner, write, stopped_first)
    assert film.run() == "stopped"
    assert film.engine.asked == ["HEVC"]
    assert (film.card["outcome"], film.card["cause"]) == ("stopped", "Stopped before it started")


@pytest.mark.parametrize("stop", [True, False], ids=["stopped", "resumed"])
def test_a_job_paused_during_the_first_step_holds_the_second(film: Film, stop: bool) -> None:
    film.admit()
    film.engine.on_read = lambda job: film.sync.pause_job(film.batch, True) if job["codec"] == "HEVC" else None
    running = threading.Thread(target=film.run, daemon=True)
    running.start()
    wait_for(lambda: film.engine.jobs and film.engine.jobs["00000001"]["status"] == "failed")
    running.join(0.5)
    assert running.is_alive() and film.engine.asked == ["HEVC"]
    if stop:
        film.call(film.web.stop_job, batch=film.batch)
    else:
        film.sync.pause_job(film.batch, False)
    running.join(10)
    assert not running.is_alive()
    assert film.engine.asked == (["HEVC"] if stop else ["HEVC", "AVC"])
    assert film.job.children[0].state == ("stopped" if stop else "completed")


# ---- An unknown result ----


def test_the_listed_step_waits_for_a_first_step_whose_result_is_unknown(
    film: Film, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(film.sync, "POLL_MISSES", 1)
    monkeypatch.setattr(film.sync, "SERVE_RETRY_AFTER", ())
    down = True

    def unreachable(job: dict) -> None:
        if down and job["codec"] == "HEVC":
            raise EngineError(APIErrorCode.NETWORK_ERROR, "downloader serve is unreachable")

    def refuse(job_id: str, **_: Any) -> None:
        raise EngineError(APIErrorCode.NETWORK_ERROR, "downloader serve is unreachable")

    film.engine.on_read = unreachable
    film.fake.on_call("jobs.cancel", refuse)
    film.admit()
    running = threading.Thread(target=film.run, daemon=True)
    running.start()
    wait_for(lambda: film.batch in film.sync.COORDINATOR.paused_jobs)
    assert film.engine.asked == ["HEVC"]  # it may still be downloading

    down = False  # found again, and refused by the service
    film.sync.pause_job(film.batch, False)
    running.join(10)
    assert not running.is_alive()
    assert film.engine.asked == ["HEVC", "AVC"] and film.job.state == "completed"


def test_the_listed_step_is_never_started_beside_a_job_not_known_to_have_ended(
    film: Film, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def refused_but_unconfirmed(payload: dict, run: Any) -> list[str]:
        asked.append(payload["vcodec"][0])
        run.card["unconfirmed_job"] = {"backend": "", "job_id": "00000001"}
        raise film.sync.JobFailed(REFUSED["error_message"], error_code="FILTERS_REJECTED")

    monkeypatch.setattr(film.sync, "run_job_retrying", refused_but_unconfirmed)
    film.admit()
    film.run()
    assert asked == ["HEVC"] and film.job.state == "paused"


# ---- Restarts ----


def killed(codec: str) -> Callable[[dict], None]:
    def kill(job: dict) -> None:
        if job["codec"] == codec:
            raise Killed

    return kill


def kill_and_restart(film: Film, *, on_start: str = "", on_read: str = "", change: Any = None) -> str:
    if on_start:
        film.engine.on_start = killed(on_start)
    if on_read:
        film.engine.on_read = killed(on_read)
    film.admit()
    film.killed_run()
    film.engine.on_start = film.engine.on_read = lambda job: None
    if change:
        change(film.engine)
    return film.restart()


def still_running(engine: Engine) -> None:
    engine.reads_before_the_end = 2  # the queue's look at startup, then the resumed run's


def ended(engine: Engine) -> None:
    for job in engine.jobs.values():
        engine.end(job)


def forgotten(engine: Engine) -> None:
    engine.jobs.clear()


@pytest.mark.parametrize("change", [still_running, ended], ids=["still-running", "refused-meanwhile"])
def test_a_restart_during_the_first_step_still_takes_the_listed_one(film: Film, change: Any) -> None:
    assert kill_and_restart(film, on_read="HEVC", change=change) == "completed"
    assert film.engine.asked == ["HEVC", "AVC"]


def test_a_restart_that_lost_the_first_step_asks_for_both_again(film: Film) -> None:
    assert kill_and_restart(film, on_read="HEVC", change=forgotten) == "completed"
    assert film.engine.asked == ["HEVC", "HEVC", "AVC"]


def test_a_restart_as_the_first_step_is_let_go_asks_for_both_again(film: Film, monkeypatch: pytest.MonkeyPatch) -> None:
    cleared = film.sync._clear_ended_attempt

    def clear_then_die(*args: Any, **kwargs: Any) -> None:
        cleared(*args, **kwargs)
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(film.sync, "_clear_ended_attempt", clear_then_die)
        film.admit()
        film.killed_run()
    assert film.restart() == "completed"
    assert film.engine.asked == ["HEVC", "HEVC", "AVC"]


def test_a_restart_before_the_listed_step_is_taken_goes_on_with_it(film: Film) -> None:
    assert kill_and_restart(film, on_start="AVC", change=forgotten) == "completed"
    assert film.engine.asked == ["HEVC", "AVC", "AVC"]


def test_a_restart_before_the_listed_steps_answer_follows_it(film: Film) -> None:
    assert kill_and_restart(film, on_start="AVC") == "completed"
    assert film.engine.asked == ["HEVC", "AVC"]


@pytest.mark.parametrize("change", [still_running, ended], ids=["still-running", "refused-meanwhile"])
def test_a_restart_during_the_listed_step_never_tries_a_second_fallback(film: Film, change: Any) -> None:
    film.engine.answers["AVC"] = REFUSED
    assert kill_and_restart(film, on_read="AVC", change=change) == "failed"
    assert film.engine.asked == ["HEVC", "AVC"]


def test_a_restart_during_the_listed_step_follows_it_to_its_file(film: Film) -> None:
    assert kill_and_restart(film, on_read="AVC") == "completed"
    assert film.engine.asked == ["HEVC", "AVC"]
    assert film.files == [NAMES["AVC"]]


def test_a_restart_never_takes_the_listed_step_over_a_video_already_written(film: Film) -> None:
    def write(engine: Engine) -> None:
        for job in engine.jobs.values():
            (Path(job["parameters"]["output_dir"]) / "part.mkv").touch()

    assert kill_and_restart(film, on_read="HEVC", change=write) == "failed"
    assert film.engine.asked == ["HEVC"]


def test_a_restart_that_cant_tell_where_the_first_step_wrote_takes_no_other(film: Film) -> None:
    def forget(engine: Engine) -> None:
        for job in engine.jobs.values():
            del job["parameters"]["output_dir"]
            job.update(REFUSED)

    assert kill_and_restart(film, on_read="HEVC", change=forget) == "failed"
    assert film.engine.asked == ["HEVC"]
    assert film.card["cause"] == REFUSED["error_message"]


def test_a_stop_after_a_restart_that_the_refusal_beat_still_ends_the_download(film: Film) -> None:
    def stopped(engine: Engine) -> None:
        film.monkeypatch.setattr(film.sync, "no_cdm", lambda *a, **kw: "No CDM configured")
        engine.on_read = lambda job: film.sync.stop_waiting_runs(list(film.sync.COORDINATOR.active_runs))

    film.monkeypatch.setattr(film, "restart", film.run)  # the same process: its patches are kept
    assert kill_and_restart(film, on_read="HEVC", change=stopped) == "stopped"
    assert film.engine.asked == ["HEVC"]
    assert film.card["outcome"] == "stopped"


def test_a_restart_tells_why_another_failure_ended_the_first_step(film: Film) -> None:
    film.engine.answers["HEVC"] = failed("DOWNLOAD_ERROR", "Widevine licence refused")
    assert kill_and_restart(film, on_read="HEVC", change=ended) == "failed"
    assert film.engine.asked == ["HEVC"]
    assert film.card["cause"] == "Widevine licence refused"


# ---- What is stored ----


def test_a_job_saved_without_a_listed_step_runs_as_it_did(film: Film) -> None:
    request = film.request()
    older = {k: v for k, v in request.runtime_options().items() if k != "listed_fallback"}
    film.admit(replace(request, effective_options=older))
    assert set(film.job.to_dict()["children"][0]) == {
        "id",
        "request",
        "state",
        "attempt_job_id",
        "interruption_count",
        "failure",
        "attempt_history",
    }
    assert film.run() == "failed"
    assert film.engine.asked == ["HEVC"]
    assert film.card["cause"] == REFUSED["error_message"]


def test_a_ladder_that_tries_nothing_unlisted_stores_no_listed_step(film: Film) -> None:
    film.ladder([AVC, SMALL])
    assert "listed_fallback" not in film.request().effective_options


# ---- A movie already on disk ----


def on_disk(codec: str, resolution: str, **info: str) -> dict[str, Any]:
    media = {"videoCodec": codec, "resolution": resolution, **info} if resolution else None
    return {"hasFile": True, "movieFile": {"id": 5, "mediaInfo": media}}


@pytest.mark.parametrize(
    ("file", "falls_back"),
    [
        (on_disk("AVC", "1280x720"), True),
        (on_disk("MPEG2", "720x576"), True),
        (on_disk("HEVC", "1920x1080"), False),
        (on_disk("AVC", "1920x1080"), False),
        (on_disk("HEVC", "3840x2160", videoDynamicRangeType="DV HDR10"), False),
        (on_disk("", ""), False),
        (on_disk("", "1920x1080"), False),
    ],
    ids=["lower-step", "off-ladder-smaller", "first-step", "same-step", "off-ladder-better", "unknown", "no-codec"],
)
def test_a_listed_step_replaces_only_a_worse_file(film: Film, file: dict, falls_back: bool) -> None:
    film.admit(film.request(**file))
    film.run()
    assert film.engine.asked == (["HEVC", "AVC"] if falls_back else ["HEVC"])
