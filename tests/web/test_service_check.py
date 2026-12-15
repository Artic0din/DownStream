"""The daily check of each service through Downloader's HTTP API (#319), against a faked Downloader."""

import asyncio
import importlib
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from test_sync import load
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.engine import (
    EngineConfig,
    FakeEngine,
    SearchResult,
    ServiceCatalogue,
    SyncEngine,
    TitlesResult,
    TrackList,
)
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web.files import write_atomic

NOW = datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc)
ALLOWED = {"catalogue.search", "catalogue.list_titles", "catalogue.list_tracks"}
TITLES = [
    {"type": "episode", "season": 1, "number": 9, "name": "Old"},
    {"type": "episode", "season": 2, "number": 3, "name": "Latest"},
    {"type": "episode", "season": 2, "number": 1, "name": "Earlier"},
]
TRACKS = {"video": [{"height": 1080}], "audio": [{"language": "en"}], "subtitles": []}


def _err(message: str, *, code: APIErrorCode = APIErrorCode.SERVICE_ERROR) -> EngineError:
    return EngineError(code, message)


class Serve:
    """FakeEngine-backed test harness for servicecheck: replies per operation (value or exception), recording calls & timeouts."""

    def __init__(self, replies=None):
        self.replies = {
            "catalogue.search": {
                "results": [
                    {"title": "Show", "id": "show-1"},
                    {"title": "Other", "id": "o"},
                ]
            },
            "catalogue.list_titles": {"titles": TITLES},
            "catalogue.list_tracks": TRACKS,
            **(replies or {}),
        }
        self.calls = []
        self.timeouts = []
        self.by_title = {}  # (op, title_id) -> a reply for that series only
        self._services = lambda: [{"tag": "RTLP", "cli_params": []}, {"tag": "MLT", "cli_params": []}]
        self._dl_config = lambda: {}
        self.fake = FakeEngine()
        self.fake.on_call("catalogue.list_services", self._handle_services)
        self.fake.on_call("system.config", self._handle_config)
        self.fake.on_call("catalogue.search", self._handle_search)
        self.fake.on_call("catalogue.list_titles", self._handle_list_titles)
        self.fake.on_call("catalogue.list_tracks", self._handle_list_tracks)

        def runner(coro, timeout):
            self.timeouts.append(timeout)
            return asyncio.run(coro)

        self.engine = SyncEngine(self.fake, runner=runner)

    @property
    def services(self):
        return self._services

    @services.setter
    def services(self, fn):
        self._services = fn

    @property
    def dl_config(self):
        return self._dl_config

    @dl_config.setter
    def dl_config(self, fn):
        self._dl_config = fn

    def _handle_services(self, *, remote=None, policy=None):
        return ServiceCatalogue(services=self._services(), load_errors=[])

    def _handle_config(self, *, policy=None):
        return EngineConfig(dl=self._dl_config(), cdm={})

    def _dispatch(self, op, payload):
        self.calls.append((op, payload))
        reply = self.by_title.get((op, payload.get("title_id")), self.replies[op])
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply()
        return reply

    def _handle_search(self, service, query, *, options=None, remote=None, policy=None):
        payload = {**(options or {}), "service": service, "query": query}
        if remote is not None:
            payload["remote"] = remote
        reply = self._dispatch("catalogue.search", payload)
        results = reply.get("results") if isinstance(reply, dict) else reply
        count = len(results) if isinstance(results, list) else 0
        return SearchResult(results=results, count=count)  # type: ignore[arg-type]

    def _handle_list_titles(self, service, title_id, *, options=None, remote=None, policy=None):
        payload = {**(options or {}), "service": service, "title_id": title_id}
        if remote is not None:
            payload["remote"] = remote
        reply = self._dispatch("catalogue.list_titles", payload)
        titles = reply.get("titles") if isinstance(reply, dict) else reply
        return TitlesResult(titles=titles)  # type: ignore[arg-type]

    def _handle_list_tracks(self, service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        payload = {**(options or {}), "service": service, "title_id": title_id}
        if wanted is not None:
            payload["wanted"] = list(wanted) if not isinstance(wanted, str) else [wanted]
        if remote is not None:
            payload["remote"] = remote
        reply = self._dispatch("catalogue.list_tracks", payload)
        return TrackList(raw=reply)  # type: ignore[arg-type]

    def ops(self):
        return [op for op, _ in self.calls]


@pytest.fixture
def check(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(
        "series:\n  111: {service: RTLP, title: show-1}\n  222: {service: MLT, title: show-2}\n"
        "notifications: {urls: []}\n"
    )
    from downstream.web import servicecheck

    module = importlib.reload(servicecheck)
    module.serve = Serve()
    module.sent = []
    sync.set_engine(module.serve.engine)
    monkeypatch.setattr(
        sync,
        "sonarr_series",
        lambda wanted, keep=3600: {tvdb: {"title": "Show"} for tvdb in wanted},
    )
    monkeypatch.setattr(
        sync,
        "notify",
        lambda settings, level, title, message, **kw: module.sent.append((level, title, message)) or True,
    )
    monkeypatch.setattr(sync, "slot_active", {})
    return module


def test_a_service_passes_when_each_stage_answers(check):
    results = check.run_check(NOW)["services"]

    assert results["RTLP"]["ok"] is True and results["RTLP"]["failed"] == []
    assert results["RTLP"]["stages"]["search"] == {
        "ok": True,
        "count": 2,
        "found": True,
    }
    assert results["RTLP"]["stages"]["list"] == {"ok": True, "count": 3}
    assert results["RTLP"]["stages"]["tracks"] == {
        "ok": True,
        "episode": "S02E03",
        "video": 1,
        "audio": 1,
    }
    assert results["RTLP"]["checked"] == NOW.isoformat()
    listed = [c[1] for c in check.serve.calls if c[0] == "catalogue.list_tracks"][0]
    assert (listed["service"], listed["title_id"], listed["wanted"]) == (
        "RTLP",
        "show-1",
        ["S02E03"],
    )  # the latest listed episode
    searched = [c[1] for c in check.serve.calls if c[0] == "catalogue.search"][0]
    assert searched["query"] == "Show"
    assert check.sent == []


def test_no_licence_download_or_session_request_is_made(check):
    check.run_check(NOW)
    check.serve.replies["catalogue.list_tracks"] = _err("boom")
    check.run_check(NOW + timedelta(days=1))

    assert set(check.serve.ops()) == ALLOWED


def test_search_records_when_the_series_is_not_among_the_results_without_failing(check):
    check.serve.replies["catalogue.search"] = {"results": [{"title": "Other", "id": "o"}]}

    result = check.run_check(NOW)["services"]["RTLP"]

    assert result["ok"] is True and result["stages"]["search"] == {
        "ok": True,
        "count": 1,
        "found": False,
    }
    assert check.sent == []


def test_a_failed_search_does_not_skip_the_listing_or_the_tracks(check):
    check.serve.replies["catalogue.search"] = _err("search is down")

    result = check.run_check(NOW)["services"]["RTLP"]

    assert result["failed"] == ["search"]
    assert (
        result["stages"]["search"]["code"] == "SERVICE_ERROR"
        and "search is down" in result["stages"]["search"]["message"]
    )
    assert result["stages"]["list"]["ok"] and result["stages"]["tracks"]["ok"]


def test_a_failed_listing_fails_its_tracks_and_leaves_the_search_alone(check):
    check.serve.replies["catalogue.list_titles"] = _err("no listing")

    result = check.run_check(NOW)["services"]["RTLP"]

    assert result["failed"] == ["list", "tracks"]
    assert result["stages"]["search"]["ok"] is True
    assert result["stages"]["tracks"]["code"] == "NOT_RUN"
    assert "catalogue.list_tracks" not in check.serve.ops()


def test_an_empty_listing_and_tracks_without_video_fail(check):
    check.serve.replies["catalogue.list_titles"] = {"titles": []}
    assert check.run_check(NOW)["services"]["RTLP"]["stages"]["list"]["code"] == "EMPTY"

    check.serve.replies["catalogue.list_titles"] = {"titles": TITLES}
    check.serve.replies["catalogue.list_tracks"] = {
        "video": [],
        "audio": [{"language": "en"}],
        "subtitles": [],
    }
    tracks = check.run_check(NOW)["services"]["RTLP"]["stages"]["tracks"]
    assert tracks["ok"] is False and tracks["code"] == "NO_TRACKS" and (tracks["video"], tracks["audio"]) == (0, 1)


def test_tracks_pass_with_video_and_no_audio_list(check):
    check.serve.replies["catalogue.list_tracks"] = {
        "video": [{"height": 1080}],
        "audio": [],
        "subtitles": [],
    }  # 10 Play: audio inside the video

    result = check.run_check(NOW)["services"]["RTLP"]

    assert result["ok"] is True and result["stages"]["tracks"] == {
        "ok": True,
        "episode": "S02E03",
        "video": 1,
        "audio": 0,
    }


def several(tmp_path, *lines):
    write_atomic(
        tmp_path / "config.yaml",
        "series:\n" + "".join(f"  {tvdb}: {{service: RTLP, title: show-{tvdb}{extra}}}\n" for tvdb, extra in lines),
    )


def test_another_series_stands_in_when_the_first_is_not_the_services_problem(check, tmp_path):
    several(tmp_path, (111, ""), (112, ""))
    check.serve.by_title[("catalogue.list_tracks", "show-111")] = _err("not entitled to this title")

    result = check.run_check(NOW)["services"]["RTLP"]

    assert (result["ok"], result["failed"], result["tvdb"], result["tried"]) == (
        True,
        [],
        112,
        2,
    )
    assert result["stages"]["tracks"]["ok"] and result["stages"]["list"]["ok"]
    assert [c[0] for c in check.serve.calls].count("catalogue.search") == 1  # asked for the first series only
    assert check.sent == [] and set(check.serve.ops()) == ALLOWED


def test_a_sign_in_failure_stops_at_once_it_is_the_session_not_the_title(check, tmp_path):
    several(tmp_path, (111, ""), (112, ""))
    check.serve.by_title[("catalogue.list_tracks", "show-111")] = _err(
        "HTTP 401: session expired", code=APIErrorCode.AUTH_FAILED
    )

    result = check.run_check(NOW)["services"]["RTLP"]

    assert (result["ok"], result["failed"], result["tvdb"], result["tried"]) == (
        False,
        ["tracks"],
        111,
        1,
    )
    assert result["stages"]["tracks"]["code"] == "AUTH_FAILED"
    assert "show-112" not in [(c[1] or {}).get("title_id") for c in check.serve.calls]
    assert set(check.serve.ops()) == ALLOWED


def refuse(check, *tvdbs):
    for tvdb in tvdbs:
        check.serve.by_title[("catalogue.list_tracks", f"show-{tvdb}")] = _err(f"refused {tvdb}")


def asked_of(check, op, tvdb):
    return [c for c in check.serve.calls if c[0] == op and (c[1] or {}).get("title_id") == f"show-{tvdb}"]


def test_a_service_fails_when_ten_series_fail_and_keeps_the_first_ones_stages(check, tmp_path):
    several(
        tmp_path,
        (111, ", season_pages: {1: {url: show-111b}}"),
        *[(tvdb, "") for tvdb in range(112, 123)],
    )
    refuse(check, *range(111, 123))

    result = check.run_check(NOW)["services"]["RTLP"]

    assert (result["ok"], result["failed"], result["tvdb"], result["tried"]) == (
        False,
        ["tracks"],
        111,
        10,
    )
    assert "refused 111" in result["stages"]["tracks"]["message"]
    asked = {(c[1] or {}).get("title_id") for c in check.serve.calls}
    assert asked >= {"show-111", "show-120"} and not asked & {
        "show-111b",
        "show-121",
        "show-122",
    }  # one series is one try
    assert [(level, title) for level, title, _ in check.sent] == [("error", "RTLP failed its daily check")]


def test_a_playable_series_further_down_the_config_stands_for_the_service(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112, 113, 114)])
    refuse(check, 111, 112, 113)

    result = check.run_check(NOW)["services"]["RTLP"]

    assert (result["ok"], result["tvdb"], result["tried"]) == (True, 114, 4)
    assert check.sent == []  # a title refused is not the service failing


def test_the_next_run_starts_with_the_series_that_passed(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112, 113, 114)])
    refuse(check, 111, 112, 113)
    check.run_check(NOW)
    check.serve.calls.clear()

    result = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]

    assert (result["ok"], result["tvdb"], result["tried"]) == (True, 114, 1)
    assert len(asked_of(check, "catalogue.list_titles", 114)) == len(asked_of(check, "catalogue.list_tracks", 114)) == 1
    assert [c for c in check.serve.calls if c[0] == "catalogue.list_tracks"] == asked_of(
        check, "catalogue.list_tracks", 114
    )


def test_a_failing_service_is_probed_with_one_series_and_told_once(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112, 113)])
    refuse(check, 111, 112, 113)
    first = check.run_check(NOW)["services"]["RTLP"]
    assert (first["ok"], first["tried"]) == (False, 3) and len(check.sent) == 1
    check.serve.calls.clear()

    second = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]

    assert (second["ok"], second["tried"], second["tvdb"]) == (False, 1, 111)
    assert len([c for c in check.serve.calls if c[0] == "catalogue.list_tracks"]) == 1
    assert len(check.sent) == 1  # the same failure is not told again
    assert set(check.serve.ops()) == ALLOWED


def test_a_failing_service_that_passes_its_one_probe_is_told_it_recovered(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112)])
    refuse(check, 111, 112)
    check.run_check(NOW)
    del check.serve.by_title[("catalogue.list_tracks", "show-111")]

    result = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]

    assert (result["ok"], result["tvdb"], result["tried"]) == (True, 111, 1)
    assert [(level, title) for level, title, _ in check.sent] == [
        ("error", "RTLP failed its daily check"),
        ("success", "RTLP passes its daily check again"),
    ]


def test_a_stored_series_that_left_the_config_falls_back_to_config_order(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112)])
    refuse(check, 111)
    assert check.run_check(NOW)["services"]["RTLP"]["tvdb"] == 112
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 113)])

    result = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]

    assert (result["ok"], result["tvdb"], result["tried"]) == (True, 113, 2)


def test_a_search_that_cannot_run_is_skipped_not_failed(check, monkeypatch):
    def down(wanted, keep=3600):
        raise check.requests.ConnectionError("sonarr is down")

    monkeypatch.setattr(check.sync, "sonarr_series", down)

    result = check.run_check(NOW)["services"]["RTLP"]

    assert result["ok"] is True and result["failed"] == []
    assert result["stages"]["search"]["ok"] is None and result["stages"]["search"]["message"]
    assert result["stages"]["list"]["ok"] and result["stages"]["tracks"]["ok"]
    assert "catalogue.search" not in check.serve.ops() and check.sent == []


def test_a_relayed_series_is_never_asked_through_its_relay(check, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "series:\n  111: {service: RTLP, title: relayed-1, options: {--remote: true, --server: far}}\n"
        "  112: {service: RTLP, title: local-1}\n  222: {service: MLT, title: relayed-2, options: {--remote: true}}\n"
        "  333: {service: CRAVE, title: show-3}\nservice_defaults: {CRAVE: {options: {--remote: true}}}\n"
    )

    results = check.run_check(NOW)["services"]

    assert (
        results["RTLP"]["ok"] is True
        and results["MLT"]["skipped"] == "relay"
        and results["CRAVE"]["skipped"] == "relay"
    )
    assert results["MLT"]["ok"] is None and results["MLT"]["failed"] == [] and results["MLT"]["stages"] == {}
    sent = [payload for _, payload in check.serve.calls]
    assert (
        sent
        and {p["service"] for p in sent} == {"RTLP"}
        and {p["title_id"] for p in sent if "title_id" in p} == {"local-1"}
    )  # the relay-only services were not asked at all
    assert all("remote" not in p and "server" not in p for p in sent)
    assert (results["RTLP"]["tvdb"], results["RTLP"]["tried"]) == (
        112,
        1,
    )  # the relayed one is not counted
    assert check.sent == []  # skipped is not a failure


def test_a_session_that_needs_a_person_is_a_sign_in_failure(check):
    check.serve.replies["catalogue.list_tracks"] = _err(
        "RTLP through Downloader: HTTP 401: session expired", code=APIErrorCode.AUTH_FAILED
    )

    result = check.run_check(NOW)["services"]["RTLP"]

    assert result["failed"] == ["tracks"] and result["stages"]["tracks"]["code"] == "AUTH_FAILED"
    assert set(check.serve.ops()) == ALLOWED  # no pairing started


def test_a_stage_that_does_not_answer_times_out_and_the_others_still_run(check, monkeypatch):
    monkeypatch.setattr(check, "STAGE_TIMEOUT", 0.2)
    stuck = threading.Event()
    check.serve.replies["catalogue.list_titles"] = lambda: stuck.wait(10) or {"titles": TITLES}

    try:
        result = check.run_check(NOW)["services"]["RTLP"]
    finally:
        stuck.set()

    assert result["stages"]["list"]["code"] == "TIMEOUT" and result["stages"]["search"]["ok"]
    assert result["stages"]["tracks"]["code"] == "NOT_RUN"


def test_each_service_has_its_own_result(check):
    answers = iter([_err("x"), TRACKS])

    def tracks():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    check.serve.replies["catalogue.list_tracks"] = tracks

    results = check.run_check(NOW)["services"]

    assert {tag: r["ok"] for tag, r in results.items()} == {"RTLP": False, "MLT": True}


def test_the_check_waits_while_a_download_runs_and_tries_later_the_same_day(check, monkeypatch):
    monkeypatch.setattr(check.sync, "slot_active", {"job": 1})

    assert check.run_if_due(NOW) == check.RETRY_AFTER
    assert check.serve.calls == [] and check.read_results() == {}

    monkeypatch.setattr(check.sync, "slot_active", {})
    assert check.run_if_due(NOW + timedelta(seconds=check.RETRY_AFTER)) == check.CHECK_EVERY.total_seconds()
    assert check.serve.calls


def test_results_and_the_last_run_survive_a_restart(check):
    check.run_if_due(NOW)
    asked = len(check.serve.calls)

    restarted = importlib.reload(check)  # what a restart loses: everything in memory

    saved = restarted.read_results()
    assert saved["last_run"] == NOW.isoformat() and saved["services"]["RTLP"]["ok"] is True
    assert (
        restarted.run_if_due(NOW + timedelta(hours=5)) == timedelta(hours=19).total_seconds()
    )  # not again the same day
    assert len(check.serve.calls) == asked
    restarted.run_if_due(NOW + restarted.CHECK_EVERY)
    assert len(check.serve.calls) == asked * 2


def test_a_change_is_notified_once_and_an_unchanged_failure_never_again(check):
    check.run_check(NOW)
    assert check.sent == []  # first run, all well

    check.serve.replies["catalogue.list_tracks"] = _err("token 1 refused")
    check.run_check(NOW + timedelta(days=1))
    assert [(level, title) for level, title, _ in check.sent] == [
        ("error", "RTLP failed its daily check"),
        ("error", "MLT failed its daily check"),
    ]

    check.serve.replies["catalogue.list_tracks"] = _err("token 2 refused")  # another words, the same failure
    check.run_check(NOW + timedelta(days=2))
    assert len(check.sent) == 2

    check.serve.replies["catalogue.list_tracks"] = TRACKS
    check.run_check(NOW + timedelta(days=3))
    assert [(level, title) for level, title, _ in check.sent[2:]] == [
        ("success", "RTLP passes its daily check again"),
        ("success", "MLT passes its daily check again"),
    ]
    check.run_check(NOW + timedelta(days=4))
    assert len(check.sent) == 4


def test_a_first_run_that_fails_is_notified(check):
    check.serve.replies["catalogue.search"] = _err("search is down")

    check.run_check(NOW)

    assert [(level, title) for level, title, _ in check.sent] == [
        ("error", "RTLP failed its daily check"),
        ("error", "MLT failed its daily check"),
    ]


def test_stored_and_sent_errors_hold_no_credentials_or_url_query(check, tmp_path):
    check.serve.replies["catalogue.list_titles"] = _err(
        "RTLP: GET https://rtl.example/show?token=SECRET-1&x=2 failed. X-Secret-Key: SECRET-2 via http://user:SECRET-3@proxy:8080 "
        "then (https://cdn.example/seg.mp4?hdnea=fixture) and https://cdn.example/a.m3u8#frag-fixture"
    )

    check.run_check(NOW)

    saved = (tmp_path / "service_checks.json").read_text()
    for text in (saved, *(message for _, _, message in check.sent)):
        assert "SECRET" not in text and "?token" not in text and "x=2" not in text
        assert "hdnea" not in text and "fixture" not in text
    messages = [
        stage["message"]
        for r in json.loads(saved)["services"].values()
        for stage in r["stages"].values()
        if "message" in stage
    ]
    assert messages and all("?" not in m and "#" not in m for m in messages)
    assert "https://rtl.example/show" in saved and "https://cdn.example/seg.mp4" in saved


def test_the_service_checks_endpoints_return_the_results_and_start_a_run(check, monkeypatch):
    import downstream.web.web

    web = importlib.reload(downstream.web.web)
    web.servicecheck = check
    check.run_check(NOW)

    shown = json.loads(asyncio.run(web.service_checks(None)).text)
    assert shown["last_run"] == NOW.isoformat() and shown["running"] is False and shown["services"]["MLT"]["ok"] is True

    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow(now=None, reserved=False):
        assert reserved  # the lock was taken before the answer
        started.set()
        release.wait(5)
        check._running.release()
        finished.set()

    monkeypatch.setattr(check, "run_check", slow)
    try:
        assert asyncio.run(web.start_service_check(None)).status == 202
        with pytest.raises(web.web.HTTPConflict) as refused:  # at once, before the run's thread need have started
            asyncio.run(web.start_service_check(None))
        assert "already running" in refused.value.text
        assert started.wait(5)
    finally:
        release.set()
        assert finished.wait(5)  # the run's thread is done before the next test reloads the module


def test_the_watcher_runs_the_check_and_waits_as_long_as_it_says(check, monkeypatch):
    import downstream.web.web

    web = importlib.reload(downstream.web.web)
    web.servicecheck = check
    waits, answers = [], [900.0, RuntimeError("Sonarr is down"), 86400.0]

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 4:
            raise asyncio.CancelledError

    def due():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(web.asyncio, "sleep", sleep)
    monkeypatch.setattr(web, "read_config", lambda: {"auth": {"password": "set"}})
    monkeypatch.setattr(web.sonarr_sync, "SONARR", "http://sonarr")
    monkeypatch.setattr(check, "run_if_due", due)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(web.watch_service_checks())

    # not at start; then as long as each look says, and the retry wait after a look that failed
    assert waits == [600, 900.0, check.RETRY_AFTER, 86400.0] and answers == []


def test_the_scheduled_check_runs_in_a_thread_that_shutdown_does_not_wait_for(check, monkeypatch):
    import downstream.web.web

    web = importlib.reload(downstream.web.web)
    web.servicecheck = check
    ran = {}

    def due():
        ran["daemon"] = threading.current_thread().daemon
        return 5.0

    async def sleep(seconds):
        if seconds == 5.0:
            raise asyncio.CancelledError

    monkeypatch.setattr(web.asyncio, "sleep", sleep)
    monkeypatch.setattr(web, "read_config", lambda: {"auth": {"password": "set"}})
    monkeypatch.setattr(web.sonarr_sync, "SONARR", "http://sonarr")
    monkeypatch.setattr(check, "run_if_due", due)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(web.watch_service_checks())

    assert ran == {"daemon": True}


def test_a_service_only_a_season_page_uses_is_checked_too(check, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "series:\n  111: {service: RTLP, title: show-1, season_pages: {2: {url: page-2, service: MLT}}}\n"
        "notifications: {urls: []}\n"
    )

    done = check.run_check(NOW)

    assert {tag: result["ok"] for tag, result in done["services"].items()} == {
        "RTLP": True,
        "MLT": True,
    }
    assert ("catalogue.list_titles", "page-2") in [
        (op, (asked or {}).get("title_id")) for op, asked in check.serve.calls
    ]
    assert set(check.serve.ops()) <= ALLOWED


def test_a_check_on_demand_waits_for_the_downloads_like_the_daily_one(check, monkeypatch):
    import downstream.web.web

    web = importlib.reload(downstream.web.web)
    web.servicecheck = check
    monkeypatch.setattr(check.sync, "slot_active", {"job": 1})

    with pytest.raises(web.web.HTTPConflict) as refused:
        asyncio.run(web.start_service_check(None))

    assert "download is running" in refused.value.text
    assert check.serve.calls == [] and check.state()["running"] is False  # nothing started, nothing left locked


def test_a_sign_in_failure_stands_while_its_stage_cannot_run(check, tmp_path):
    several(tmp_path, (111, ""))
    check.serve.replies["catalogue.list_tracks"] = _err(
        "RTLP through Downloader: HTTP 401: session expired", code=APIErrorCode.AUTH_FAILED
    )
    check.run_check(NOW)

    check.serve.replies["catalogue.list_titles"] = _err("listing is down")  # the tracks cannot be asked for now
    kept = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]
    assert (
        kept["failed"] == ["list", "tracks"] and kept["stages"]["tracks"]["code"] == "AUTH_FAILED"
    )  # still to sign in

    check.serve.replies.update({"catalogue.list_titles": {"titles": TITLES}, "catalogue.list_tracks": TRACKS})
    assert check.run_check(NOW + timedelta(days=2))["services"]["RTLP"]["ok"] is True


def test_a_service_that_has_no_search_is_not_asked_to_search(check):
    searched = lambda since: [
        payload["service"] for op, payload in check.serve.calls[since:] if op == "catalogue.search"
    ]
    check.serve.replies["catalogue.search"] = _err("Downloader: HTTP 400: search is not supported")
    first = check.run_check(NOW)["services"]
    assert first["RTLP"]["failed"] == ["search"] and searched(0) == [
        "RTLP",
        "MLT",
    ]  # a serve that does not say: asked

    check.serve.services = lambda: [
        {"tag": "RTLP", "cli_params": [], "has_search": False},
        {"tag": "MLT", "cli_params": [], "has_search": True},
    ]
    asked = len(check.serve.calls)
    results = check.run_check(NOW + timedelta(days=1))["services"]

    assert searched(asked) == ["MLT"]  # each service by its own entry, not another's
    assert results["RTLP"]["stages"]["search"] == {
        "ok": None,
        "code": "UNSUPPORTED",
        "message": "Not run: the service has no search",
    }
    assert (results["RTLP"]["ok"], results["RTLP"]["unresolved"]) == (
        True,
        {},
    )  # nothing to search: no failure of it is kept
    assert results["MLT"]["failed"] == ["search"]


def test_a_catalogue_that_cannot_be_read_does_not_stop_the_search(check, tmp_path):
    several(tmp_path, (111, ""))
    reads = iter([[{"tag": "RTLP", "cli_params": []}]])  # read once for the request's options, then gone

    def gone():
        for services in reads:
            return services
        raise _err("downloader serve is unreachable")

    check.serve.services = gone

    check.run_check(NOW)

    assert "catalogue.search" in check.serve.ops()  # it cannot say the service has no search: asked


def test_a_run_that_cannot_start_frees_its_reservation_and_is_not_called_a_download(check, monkeypatch):
    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(check.threading.Thread, "start", no_thread)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        check.start()

    assert check.state()["running"] is False  # the next Check now is not told one is running


def test_a_dead_series_does_not_keep_the_service_failing_for_good(check, tmp_path):
    several(
        tmp_path, *[(tvdb, "") for tvdb in range(111, 122)]
    )  # eleven series: the first ten refused, the eleventh plays
    refuse(check, *range(111, 121))
    first = check.run_check(NOW)["services"]["RTLP"]
    assert (first["ok"], first["tried"], first["next"]) == (False, 10, 121)
    check.serve.calls.clear()

    second = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]

    assert (second["ok"], second["tvdb"], second["tried"]) == (True, 121, 1)
    assert [(level, title) for level, title, _ in check.sent] == [
        ("error", "RTLP failed its daily check"),
        ("success", "RTLP passes its daily check again"),
    ]


def test_the_probe_of_a_failing_service_moves_on_each_day_and_wraps_without_telling_again(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112, 113)])
    refuse(check, 111, 112, 113)
    check.run_check(NOW)
    probed = []
    for day in (1, 2):
        check.serve.calls.clear()
        result = check.run_check(NOW + timedelta(days=day))["services"]["RTLP"]
        probed.append((result["tvdb"], result["ok"], result["tried"]))
    assert probed == [(111, False, 1), (112, False, 1)] and len(check.sent) == 1
    del check.serve.by_title[("catalogue.list_tracks", "show-113")]

    result = check.run_check(NOW + timedelta(days=3))["services"]["RTLP"]

    assert (result["ok"], result["tvdb"], result["tried"]) == (True, 113, 1)
    assert [title for _, title, _ in check.sent] == [
        "RTLP failed its daily check",
        "RTLP passes its daily check again",
    ]


def test_a_probe_that_fails_to_sign_in_asks_the_same_series_again(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112)])
    check.serve.by_title[("catalogue.list_tracks", "show-111")] = _err(
        "HTTP 401: session expired", code=APIErrorCode.AUTH_FAILED
    )
    assert check.run_check(NOW)["services"]["RTLP"]["next"] == 111

    result = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]

    assert (result["tvdb"], result["tried"], result["next"]) == (111, 1, 111)
    assert "show-112" not in [(c[1] or {}).get("title_id") for c in check.serve.calls]


def test_the_sign_in_failure_of_a_later_series_is_the_result(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112)])
    refuse(check, 111)
    check.serve.by_title[("catalogue.list_tracks", "show-112")] = _err(
        "HTTP 401: session expired", code=APIErrorCode.AUTH_FAILED
    )

    result = check.run_check(NOW)["services"]["RTLP"]

    assert (result["ok"], result["tvdb"], result["tried"], result["failed"]) == (
        False,
        112,
        2,
        ["tracks"],
    )
    assert (
        result["stages"]["tracks"]["code"] == "AUTH_FAILED" and result["stages"]["search"]["count"] == 2
    )  # the first series' search
    assert "session expired" in check.sent[0][2]


def test_a_bare_401_ends_the_tries_too(check, tmp_path):
    several(tmp_path, *[(tvdb, "") for tvdb in (111, 112)])
    check.serve.by_title[("catalogue.list_tracks", "show-111")] = _err("unauthorised", code=APIErrorCode.AUTH_FAILED)

    result = check.run_check(NOW)["services"]["RTLP"]

    assert (result["tried"], result["stages"]["tracks"]["code"]) == (1, "AUTH_FAILED")


@pytest.mark.parametrize(
    "op, reply, stage",
    [
        ("catalogue.search", {"results": [None]}, "search"),
        ("catalogue.search", ["unexpected"], "search"),
        ("catalogue.list_titles", {"titles": ["unexpected"]}, "list"),
        ("catalogue.list_titles", ["unexpected"], "list"),
        ("catalogue.list_tracks", ["unexpected"], "tracks"),
        ("catalogue.list_tracks", {"video": [None], "audio": []}, "tracks"),
    ],
)
def test_a_malformed_reply_fails_its_stage_and_the_other_services_are_still_checked(check, tmp_path, op, reply, stage):
    check.serve.replies[op] = reply

    done = check.run_check(NOW)

    assert (
        done["services"]["RTLP"]["stages"][stage]["code"] == "BAD_REPLY" and stage in done["services"]["RTLP"]["failed"]
    )
    assert (
        set(done["services"]) == {"RTLP", "MLT"} and check.read_results() == done
    )  # the next service ran, and the day is kept


@pytest.mark.parametrize(
    "op, reply",
    [
        ("catalogue.search", {"results": False}),
        ("catalogue.search", {"results": "none"}),
        ("catalogue.list_titles", {"titles": 0}),
    ],
)
def test_a_reply_that_is_not_a_list_is_a_bad_reply_not_an_empty_one(check, op, reply):
    check.serve.replies[op] = reply

    stage = check.run_check(NOW)["services"]["RTLP"]["stages"]["search" if op == "catalogue.search" else "list"]

    assert (stage["ok"], stage["code"]) == (False, "BAD_REPLY")


def test_an_unexpected_exception_in_one_service_leaves_the_others_and_the_save(check, monkeypatch):
    real = check.check_series

    def boom(engine, tag, *args, **kwargs):
        if tag == "RTLP":
            raise KeyError("odd")
        return real(engine, tag, *args, **kwargs)

    monkeypatch.setattr(check, "check_series", boom)

    done = check.run_check(NOW)

    assert done["services"]["RTLP"]["failed"] == ["search", "list", "tracks"] and done["services"]["MLT"]["ok"] is True
    assert done["services"]["RTLP"]["backend"] == ""
    assert check.read_results() == done


def test_a_failing_service_that_is_skipped_or_cannot_search_is_not_announced_as_recovered(check, tmp_path, monkeypatch):
    check.serve.by_title[("catalogue.search", None)] = _err("search is down")
    check.serve.replies["catalogue.search"] = _err("search is down")
    check.run_check(NOW)
    told = len(check.sent)  # RTLP and MLT failed their search
    assert told == 2

    def down(wanted, keep=3600):
        raise check.requests.ConnectionError("sonarr is down")

    monkeypatch.setattr(check.sync, "sonarr_series", down)
    check.run_check(NOW + timedelta(days=1))  # a failing stage that is skipped now has not passed
    assert len(check.sent) == told

    several(tmp_path, (111, ", options: {--remote: true}"))  # RTLP only relayed now
    monkeypatch.setattr(
        check.sync,
        "sonarr_series",
        lambda wanted, keep=3600: {t: {"title": "Show"} for t in wanted},
    )
    results = check.run_check(NOW + timedelta(days=2))["services"]
    assert results["RTLP"]["skipped"] == "relay" and len(check.sent) == told  # skipping tells nothing


def test_a_failure_stays_unresolved_through_skips_and_its_recovery_is_told_once(check, tmp_path, monkeypatch):
    several(tmp_path, (111, ""))  # RTLP alone
    told = lambda: [(level, title) for level, title, _ in check.sent]
    named = lambda wanted, keep=3600: {t: {"title": "Show"} for t in wanted}

    def down(wanted, keep=3600):
        raise check.requests.ConnectionError("sonarr is down")

    check.serve.replies["catalogue.search"] = _err("search is down")
    check.run_check(NOW)
    assert told() == [("error", "RTLP failed its daily check")]

    monkeypatch.setattr(check.sync, "sonarr_series", down)
    kept = check.run_check(NOW + timedelta(days=1))["services"]["RTLP"]  # the search could not run: it has not passed
    assert (kept["ok"], kept["failed"], list(kept["unresolved"])) == (
        False,
        ["search"],
        ["search"],
    ) and len(check.sent) == 1
    assert kept["stages"]["search"]["message"].endswith(
        "search is down"
    )  # its failure is kept, and shown, till it passes
    assert kept["stages"]["list"]["ok"] and kept["stages"]["tracks"]["ok"]

    monkeypatch.setattr(check.sync, "sonarr_series", named)
    again = check.run_check(NOW + timedelta(days=2))["services"][
        "RTLP"
    ]  # the same search error is back: said once already
    assert again["failed"] == ["search"] and len(check.sent) == 1

    several(tmp_path, (111, ", options: {--remote: true}"))  # only relayed now: skipped, its failure still unresolved
    kept = check.run_check(NOW + timedelta(days=3))["services"]["RTLP"]
    assert kept["skipped"] == "relay" and list(kept["unresolved"]) == ["search"] and len(check.sent) == 1

    several(tmp_path, (111, ""))  # back, with no name to search with: the failure it had before the skip stands
    monkeypatch.setattr(check.sync, "sonarr_series", down)
    kept = check.run_check(NOW + timedelta(days=4))["services"]["RTLP"]
    assert (kept["ok"], kept["failed"]) == (False, ["search"]) and len(check.sent) == 1

    check.serve.replies["catalogue.search"] = {"results": [{"title": "Show", "id": "show-111"}]}
    monkeypatch.setattr(check.sync, "sonarr_series", named)
    passed = check.run_check(NOW + timedelta(days=5))["services"]["RTLP"]
    assert passed["ok"] is True and passed["unresolved"] == {}
    assert told()[1:] == [("success", "RTLP passes its daily check again")]
    check.run_check(NOW + timedelta(days=6))
    assert len(check.sent) == 2  # told once


def test_a_service_only_programmes_series_use_is_shown_as_skipped_not_left_out(check, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "series:\n  111: {service: RTLP, title: show-1}\n  222: {service: IP, programmes: true}\n"
        "notifications: {urls: []}\n"
    )

    results = check.run_check(NOW)["services"]

    assert results["RTLP"]["ok"] is True
    assert results["IP"]["skipped"] == "programmes" and results["IP"]["ok"] is None and results["IP"]["stages"] == {}
    assert {payload["service"] for _, payload in check.serve.calls} == {"RTLP"} and check.sent == []


@pytest.mark.parametrize(
    "text",
    [
        "Max retries exceeded with url: /seg.mp4?hdnea=exp=1~hmac=SECRET",
        r'{"url":"https:\/\/cdn.example\/a.m3u8?hdnea=SECRET"}',
        "failed /manifest?hdnea=fixture#fixture",
        "403 for segment.m4s?hdnea=TEST",  # a file with no path
        "redirected to callback#access_token=SECRET",
    ],
)  # a fragment that carries a value, path or not
def test_every_shape_of_url_loses_its_query_and_fragment(check, tmp_path, text):
    check.serve.replies["catalogue.list_titles"] = _err(text)

    check.run_check(NOW)

    saved = (tmp_path / "service_checks.json").read_text()
    for kept in (saved, *(message for _, _, message in check.sent)):
        assert "SECRET" not in kept and "fixture" not in kept and "hdnea" not in kept and "exp=1" not in kept


def test_a_stage_that_never_answers_leaves_no_thread_that_holds_up_the_shutdown(check, monkeypatch):
    monkeypatch.setattr(check, "STAGE_TIMEOUT", 0.2)
    stuck = threading.Event()
    check.serve.replies["catalogue.list_titles"] = lambda: stuck.wait(10) or {"titles": TITLES}
    try:
        check.run_check(NOW)
        stages = [t for t in threading.enumerate() if t.name == "service-check-stage" and t.is_alive()]
        assert stages and all(t.daemon for t in stages)
    finally:
        stuck.set()


def test_every_request_is_bounded_by_the_stage_timeout(check, monkeypatch):
    monkeypatch.setattr(check, "STAGE_TIMEOUT", 30)

    check.run_check(NOW)

    assert check.serve.timeouts and all(timeout is not None and timeout <= 30 for timeout in check.serve.timeouts)


def test_remote_and_server_are_taken_out_of_every_request(check):
    control = {
        "service": "RTLP",
        "title": "show-1",
        "options": {"--remote": True, "--server": "far"},
    }
    config = check.sync.read_file()
    assert (
        check.sync.serve_params(control, config, check.serve.engine)["remote"] is True
    )  # the series does ask for a relay

    stages = check.check_series(check.serve.engine, "RTLP", control, config, "Show", True)

    assert all(stage["ok"] for stage in stages.values())
    assert check.serve.calls and all("remote" not in p and "server" not in p for _, p in check.serve.calls)


def test_every_request_signs_in_as_downloader_yaml_says_but_never_relays(check, monkeypatch):
    # #326: a check sent without downstream.yaml's dl: profile and proxy could fail a service its downloads reach
    check.serve.dl_config = lambda: {
        "profile": "yaml",
        "proxy": "http://yaml:3128",
        "remote": True,
        "server": "far",
        "RTLP": {"no_proxy": True},
    }

    check.run_check(NOW)

    sent = {(p["service"], p.get("profile"), p.get("proxy"), p.get("no_proxy")) for _, p in check.serve.calls}
    assert sent == {
        ("RTLP", "yaml", None, True),
        ("MLT", "yaml", "http://yaml:3128", None),
    }
    assert all("remote" not in p and "server" not in p for _, p in check.serve.calls)


def test_a_full_run_makes_only_the_documented_engine_calls(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(
        "series:\n  111: {service: RTLP, title: show-1}\n  222: {service: MLT, title: show-2}\nnotifications: {urls: []}\n"
    )
    from downstream.web import servicecheck

    check = importlib.reload(servicecheck)
    fake = FakeEngine(
        services=[{"tag": "RTLP", "cli_params": []}, {"tag": "MLT", "cli_params": []}],
        config=EngineConfig(dl={"profile": "yaml"}, cdm={}),
        search_results={
            ("RTLP", "Show"): [{"title": "Show", "id": "show-1"}],
            ("MLT", "Show"): [{"title": "Show", "id": "show-2"}],
        },
        titles={("RTLP", "show-1"): TITLES, ("MLT", "show-2"): TITLES},
        tracks={("RTLP", "show-1"): TRACKS, ("MLT", "show-2"): TRACKS},
    )
    sync.set_engine(fake)
    monkeypatch.setattr(
        sync,
        "sonarr_series",
        lambda wanted, keep=3600: {t: {"title": "Show"} for t in wanted},
    )
    monkeypatch.setattr(sync, "notify", lambda *a, **k: True)
    monkeypatch.setattr(sync, "slot_active", {})

    done = check.run_check(NOW)

    assert {tag: r["ok"] for tag, r in done["services"].items()} == {
        "RTLP": True,
        "MLT": True,
    }
    asked = {op for op, _, _ in fake.calls}
    assert asked == {
        "catalogue.list_services",
        "system.config",
        "catalogue.search",
        "catalogue.list_titles",
        "catalogue.list_tracks",
    }
    assert not [op for op in asked if op.startswith(("auth.", "jobs.", "cdm."))]
    for op, _args, kwargs in fake.calls:
        if op in ALLOWED:
            assert (kwargs.get("options") or {}).get("profile") == "yaml"


def _programmes(check, tmp_path, monkeypatch, config: str, kept: dict, episodes=None):
    """A config with programmes series, Sonarr's episodes of each (series id = TVDB id) and the kept programmes."""
    from downstream.web.sonarr import FakeSonarr

    (tmp_path / "config.yaml").write_text(config + "notifications: {urls: []}\n")
    write_atomic(check.sync.PROGRAMMES_FILE, json.dumps(kept))
    every = episodes or {
        222: [
            {"id": 7, "seasonNumber": 1, "episodeNumber": 1},
            {"id": 9, "seasonNumber": 1, "episodeNumber": 3},
            {"id": 8, "seasonNumber": 1, "episodeNumber": 2},
        ]
    }
    series_list = [{"id": tvdb, "tvdbId": tvdb, "title": "Docs"} for tvdb in every]
    ep_list = [{**ep, "seriesId": sid} for sid, eps in every.items() for ep in eps]
    fake = FakeSonarr(series=series_list, episodes=ep_list)
    check.sync.set_sonarr(fake)
    return fake


PROGRAMMES_ONLY = "series:\n  111: {service: RTLP, title: show-1}\n  222: {service: IP, programmes: true}\n"


def test_a_programmes_only_service_is_checked_through_a_kept_programme(check, tmp_path, monkeypatch):
    kept = {
        ":IP:7": {"title": "film-7", "code": "S01E01", "name": "Seven", "how": "title"},
        ":IP:9": {"title": "brand-9", "code": "S04E02", "name": "Nine", "how": "title, in its series"},
    }
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept)
    before = check.sync.PROGRAMMES_FILE.read_bytes()

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is True and "skipped" not in result and result["tvdb"] == 222 and result["tried"] == 1
    assert result["stages"]["list"]["ok"] is True and result["stages"]["tracks"]["ok"] is True
    asked = [(op, p["title_id"]) for op, p in check.serve.calls if p["service"] == "IP" and op != "catalogue.search"]
    assert asked == [
        ("catalogue.list_titles", "brand-9"),
        ("catalogue.list_tracks", "brand-9"),
    ]  # the latest episode's programme
    assert set(check.serve.ops()) == ALLOWED
    assert check.sync.PROGRAMMES_FILE.read_bytes() == before  # nothing matched or kept by the check


def test_a_programmes_only_service_with_no_usable_kept_programme_stays_skipped(check, tmp_path, monkeypatch):
    kept = {
        "miss::IP:9": {"at": 1, "why": "Not found on the service"},  # a miss is no match
        ":ITVX:9": {"title": "old-service", "code": "S01E03", "name": "Nine", "how": "title"},  # the service it had
        ":IP:44": {"title": "removed-series", "code": "S01E01", "name": "Gone", "how": "title"},  # no episode of it
        "Other:IP:9": {"title": "other-sonarr", "code": "S01E03", "name": "Nine", "how": "title"},
    }
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept)

    results = check.run_check(NOW)["services"]

    assert results["IP"]["skipped"] == "programmes" and results["IP"]["stages"] == {}
    assert {payload["service"] for _, payload in check.serve.calls} == {"RTLP"}


def test_a_programmes_only_service_stays_skipped_when_sonarr_does_not_answer(check, tmp_path, monkeypatch):
    fake = _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, {":IP:9": {"title": "brand-9"}})
    fake.set_error("episodes", check.sync.requests.ConnectionError("refused"))

    assert check.run_check(NOW)["services"]["IP"]["skipped"] == "programmes"


def test_a_stale_kept_programme_does_not_fail_the_service_when_another_plays(check, tmp_path, monkeypatch):
    kept = {
        ":IP:9": {"title": "gone-9", "code": "S01E03", "name": "Nine", "how": "title"},
        ":IP:8": {"title": "film-8", "code": "S01E02", "name": "Eight", "how": "title"},
    }
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept)
    check.serve.by_title[("catalogue.list_titles", "gone-9")] = _err("Title not found")

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is True and result["tried"] == 2 and check.sent == []

    # the run after a failure: every kept programme of the probe's series is tried again, not only the first
    write_atomic(
        check.sync.SERVICE_CHECKS_FILE,
        json.dumps({"services": {"IP": {"ok": False, "tvdb": 222, "next": 222, "failed": ["list"]}}}),
    )
    check.serve.calls.clear()
    after = check.run_check(NOW + timedelta(days=1))["services"]["IP"]

    assert after["ok"] is True and after["tried"] == 2
    listed = [p["title_id"] for op, p in check.serve.calls if op == "catalogue.list_titles" and p["service"] == "IP"]
    assert listed == ["gone-9", "film-8"]


def test_a_programmes_only_service_fails_when_no_kept_programme_plays(check, tmp_path, monkeypatch):
    kept = {f":IP:{i}": {"title": f"p-{i}", "code": "S01E01", "name": "", "how": "title"} for i in (7, 8, 9)}
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept)
    check.serve.replies["catalogue.list_titles"] = _err("Title not found")

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is False and result["failed"] == ["list", "tracks"] and result["next"] == 222
    assert result["tried"] == check.STAND_INS


def test_a_relayed_programmes_series_is_not_checked_through_a_kept_programme(check, tmp_path, monkeypatch):
    config = "series:\n  222: {service: IP, programmes: true, options: {--remote: true}}\n"
    _programmes(check, tmp_path, monkeypatch, config, {":IP:9": {"title": "brand-9"}})

    result = check.run_check(NOW)["services"]["IP"]

    assert result["skipped"] == "programmes" and check.serve.calls == []


def test_kept_programmes_are_not_tried_for_a_service_with_a_series_of_its_own(check, tmp_path, monkeypatch):
    config = "series:\n  111: {service: IP, title: show-1}\n  222: {service: IP, programmes: true}\n"
    _programmes(check, tmp_path, monkeypatch, config, {":IP:9": {"title": "brand-9"}})
    check.serve.replies["catalogue.list_titles"] = _err("Title not found")

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is False and result["tvdb"] == 111 and result["tried"] == 1
    assert {p["title_id"] for op, p in check.serve.calls if op != "catalogue.search"} == {"show-1"}


def _listed(check, service: str = "IP") -> list:
    return [p["title_id"] for op, p in check.serve.calls if op == "catalogue.list_titles" and p["service"] == service]


def test_a_programme_kept_by_another_sonarr_is_tried_through_that_sonarr(check, tmp_path, monkeypatch):
    from downstream.web.sonarr import FakeSonarr

    kept = {"4K:IP:55": {"title": "uhd-55", "code": "S01E05", "name": "Five", "how": "title"}}
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept)
    monkeypatch.setattr(check.sync, "SONARRS", {"4K": {"name": "4K", "url": "http://4k", "api_key": "k"}})
    asked: list[str] = []
    fake = FakeSonarr(
        series={
            "": [{"id": 222, "tvdbId": 222, "title": "Docs"}],
            "4K": [{"id": 50, "tvdbId": 222, "title": "Docs"}],
        },
        episodes={
            "": [],
            "4K": [{"id": 55, "seriesId": 50, "seasonNumber": 1, "episodeNumber": 5}],
        },
    )

    def record_episodes(target, *, series_id=None, **_kw):
        asked.append(target.url)
        return [{"id": 55, "seriesId": 50, "seasonNumber": 1, "episodeNumber": 5}] if series_id == 50 else []

    fake.on_call("episodes", record_episodes)
    check.sync.set_sonarr(fake)

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is True and _listed(check) == ["uhd-55"]
    assert asked[-1] == "http://4k"


def test_episodes_sharing_one_kept_programme_take_one_try(check, tmp_path, monkeypatch):
    episodes = {222: [{"id": i, "seasonNumber": 1, "episodeNumber": i} for i in (6, 7, 8, 9)]}
    kept = {f":IP:{i}": {"title": "gone", "code": f"S01E0{i}", "name": "", "how": "title"} for i in (7, 8, 9)}
    kept[":IP:6"] = {"title": "film-6", "code": "S01E06", "name": "", "how": "title"}
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept, episodes)
    check.serve.by_title[("catalogue.list_titles", "gone")] = _err("Title not found")

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is True and result["tried"] == 2 and _listed(check) == ["gone", "film-6"]


def test_a_kept_programme_is_searched_by_its_name_and_its_own_episode_asked(check, tmp_path, monkeypatch):
    kept = {":IP:9": {"title": "brand-9", "code": "S04E02", "name": "Nine", "how": "title, in its series"}}
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept)

    check.run_check(NOW)

    calls = [(op, p) for op, p in check.serve.calls if p["service"] == "IP"]
    assert [p["query"] for op, p in calls if op == "catalogue.search"] == ["Nine"]
    assert [p["wanted"] for op, p in calls if op == "catalogue.list_tracks"] == [["S04E02"]]


def test_odd_episode_numbers_and_early_matches_do_not_crowd_out_a_playable_programme(check, tmp_path, monkeypatch):
    soon = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    episodes = {
        222: [
            {"id": 9, "seasonNumber": 1, "episodeNumber": 9, "airDateUtc": soon},
            {"id": 8, "seasonNumber": "x", "episodeNumber": None, "airDateUtc": "2020-01-01T00:00:00Z"},
        ]
    }
    kept = {
        ":IP:9": {"title": "early-9", "code": "S01E09", "name": "", "how": "title"},
        ":IP:8": {"title": "film-8", "code": "S01E08", "name": "", "how": "title"},
    }
    _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, kept, episodes)

    result = check.run_check(NOW)["services"]["IP"]

    assert result["ok"] is True and _listed(check) == ["film-8"]  # aired first, the odd numbers sorted, not raised


def test_a_sonarr_whose_connection_changes_mid_check_gives_no_kept_programme(check, tmp_path, monkeypatch):
    fake = _programmes(check, tmp_path, monkeypatch, PROGRAMMES_ONLY, {":IP:9": {"title": "brand-9"}})

    def moved(_target):
        monkeypatch.setattr(check.sync, "SONARR", "http://elsewhere")
        return [{"id": 222, "tvdbId": 222, "title": "Docs"}]

    fake.on_call("series_list", moved)

    assert check.run_check(NOW)["services"]["IP"]["skipped"] == "programmes"
