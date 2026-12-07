"""The harness itself, on the UI there is today: it passes now, so a broken harness can't hide behind the xfails.

Each test drives the backend endpoints a pending path of test_beta_core_paths.py (or the config round trip) clicks
through, and asserts the same server effect: what a pending test waits on is shown possible with these fakes.
"""

import base64
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from beta_harness import (
    API_KEY,
    AUDIO,
    CONNECTIONS,
    DAV_URL,
    FREED,
    KEYS,
    LOG_LINE,
    PLAYREADY,
    REVOKED,
    WIDEVINE,
    device_file,
    devised,
    offsite,
    tooled,
    DROPPED_BY_THE_SERVER,
    FAILED_LOG,
    FAILED_RUN,
    HEADERS,
    JOB_PROMPT,
    MOVED_DOWNLOADS,
    NOW,
    PASTED_TITLE,
    PASSWORD,
    SETUP_CODE,
    SIGN_IN_PROMPT,
    SONARR_DOWNLOADS,
    SONARR_KEY,
    SONARR_URL,
    UNSHACKLE_KEY,
    UNSHACKLE_URL,
    WAITING_TO_DELETE,
    WAITING_TO_IMPORT,
    airing_this_week,
    ask_audio,
    checked,
    configured,
    connections,
    jobs_for,
    leaves,
    rich,
    save_config,
    seed_downloads,
    seed_history,
    upgradable,
    upgrades,
    wait_until,
)


def test_the_app_runs_offline_against_the_fakes(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    state = page.request.get(f"{server.url}/api/state").json()
    assert {s["title"] for s in state["series"]} >= {
        "Harbor Lights",
        "The Long Field",
    }  # from the fake Sonarr

    # path 4: the Episodes screen lists the series' episodes, and its download reaches the fake Unshackle for the one asked
    r = page.request.get(f"{server.url}/api/series/1/episodes")
    assert r.ok and "1003" in r.text(), r.text()
    r = page.request.post(
        f"{server.url}/api/download", data={"episodeIds": [1003]}, headers=HEADERS
    )
    assert r.ok, r.text()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)

    assert page.goto(server.url).ok  # the page itself, in a real browser
    with page.expect_event(
        "requestfailed", lambda request: request.url == "http://example.test/"
    ) as failed:  # not the page's own
        page.evaluate("fetch('http://example.test/').catch(() => 0)")
    assert (
        failed.value.failure == "net::ERR_FAILED"
    )  # refused by the harness, not looked up on the network


def test_path_1_and_2_setup_and_sign_in(downstream, page):
    server = downstream(env={"SONARR_URL": SONARR_URL, "UNSHACKLE_URL": UNSHACKLE_URL})
    first = page.request.get(f"{server.url}/api/session").json()
    assert (first["configured"], first["logged_in"]) == (
        False,
        False,
    )  # the setup first
    r = page.request.post(
        f"{server.url}/api/sonarr/test",
        headers=HEADERS,
        data={
            "setup_code": SETUP_CODE,
            "sonarr_url": SONARR_URL,
            "sonarr_api_key": SONARR_KEY,
        },
    )
    assert r.ok, r.text()  # Connected, before there is a password
    found = page.request.post(
        f"{server.url}/api/setup/found",
        data={"setup_code": SETUP_CODE},
        headers=HEADERS,
    ).json()
    assert (found["sonarr_url"], found["unshackle_url"]) == (
        SONARR_URL,
        UNSHACKLE_URL,
    )  # prefilled
    r = page.request.post(
        f"{server.url}/api/setup",
        headers=HEADERS,
        data={"setup_code": SETUP_CODE, "password": PASSWORD, **CONNECTIONS},
    )
    assert r.ok, r.text()
    assert server.config()["auth"]["password"]
    assert connections(server) == CONNECTIONS

    assert page.request.post(f"{server.url}/api/logout", headers=HEADERS).ok
    wrong = page.request.post(
        f"{server.url}/api/login", data={"password": "wrong"}, headers=HEADERS
    )
    assert (wrong.status, wrong.text()) == (401, "Wrong password")
    server.log_in(page)
    assert page.request.get(f"{server.url}/api/state").ok
    page.context.clear_cookies()  # an expired session: refused, so the page goes back to Sign In
    assert page.request.get(f"{server.url}/api/state").status == 401


def test_path_1_setup_restores_a_backup(downstream, tmp_path, page):
    server = downstream(backup=configured(tmp_path))
    saved = page.request.post(
        f"{server.url}/api/setup/backups",
        data={"setup_code": SETUP_CODE},
        headers=HEADERS,
    ).json()
    r = page.request.post(
        f"{server.url}/api/setup/restore",
        headers=HEADERS,
        data={
            "setup_code": SETUP_CODE,
            "password": PASSWORD,
            "name": saved["saved"][0]["name"],
        },
    )
    assert r.ok, r.text()
    assert 900001 in server.config()["series"]
    assert connections(server) == CONNECTIONS


def test_path_3_series(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    long_field = {
        "service": "ATVP",
        "title": "https://tv.apple.com/show/the-long-field",
    }
    r = page.request.post(
        f"{server.url}/api/series/search",
        headers=HEADERS,
        data={"show": {"service": "ATVP"}, "query": "The Long Field"},
    )
    assert r.ok and long_field["title"] in r.text(), (
        r.text()
    )  # the result the page offers to pick
    r = page.request.post(
        f"{server.url}/api/probe",
        headers=HEADERS,
        data={
            "show": long_field,
            "seriesId": 2,
            "title": "The Long Field",
            "tvdbId": 900002,
        },
    )
    assert r.ok, r.text()
    found = r.json()
    assert (found["count"], found["season_map"]) == (
        4,
        {"1": 2},
    )  # the service numbers Sonarr's season 1 as 2

    r = save_config(
        page,
        server.url,
        {"series:900002": {**long_field, "season_map": found["season_map"]}},
    )
    assert r.ok, r.text()
    managed = server.config()["series"][900002]
    assert (managed["service"], managed["title"], managed["season_map"]) == (
        "ATVP",
        long_field["title"],
        {1: 2},
    )
    assert save_config(page, server.url, {"series:900001": None}).ok  # Stop Managing
    assert 900001 not in server.config()["series"]


def test_where_to_watch_through_the_api(downstream, tmp_path, page):
    """#489: what the Set-Up's Where to Watch shows (found, a brand, none, refused) and its region, from the fake TMDB."""
    server = downstream(configured(tmp_path))
    server.log_in(page)
    address = "https://tv.apple.com/show/the-long-field"
    server.tmdb.rows[990002] = [
        ("Stream", address, "Apple TV Plus"),
        ("Stream", "https://www.primevideo.com/detail/x", "Disney Plus Amazon Channel"),
    ]
    server.unshackle.unsearchable.add("DSNP")
    found = page.request.get(f"{server.url}/api/suggest/990002?network=").json()
    assert [
        (l["service"], l["url"], l["site"], l["section"]) for l in found["links"]
    ] == [("ATVP", address, "tv.apple.com", "stream")]
    assert found["brands"] == [
        "DSNP"
    ]  # a Channel's brand: no link, its service offered to find it by hand
    assert server.tmdb.asked == [
        (990002, "US")
    ]  # the country's page, from the fake: not TMDB

    none = page.request.get(f"{server.url}/api/suggest/990001").json()
    assert none == {
        "links": [],
        "brands": [],
        "checked": none["checked"],
    }  # none listed
    assert datetime.now(timezone.utc) - datetime.fromisoformat(
        none["checked"]
    ) < timedelta(minutes=1)  # asked just now
    server.tmdb.refused[990003] = (
        503  # a series never asked about: nothing kept to fall back on
    )
    r = page.request.get(f"{server.url}/api/suggest/990003")
    assert (r.status, r.text()) == (502, "TMDB answered 503")

    assert save_config(
        page, server.url, {"tmdb_countries": ["AU"]}
    ).ok  # the Region sheet's save
    assert (
        page.request.get(f"{server.url}/api/suggest/990002").json()["links"][0]["url"]
        == address
    )
    assert server.tmdb.asked[-1] == (990002, "AU")  # asked again for the new country


def test_path_5_downloads(downstream, tmp_path, page):
    seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(page)
    runs = lambda: page.request.get(f"{server.url}/api/runs").json()  # noqa: E731

    # a run's log, as the page reads it: raw, ANSI and bare \r and all (the page reduces it to plain text)
    page.goto(
        f"{server.url}/health"
    )  # the terminal answers pages of the app's own origin only
    raw = page.evaluate(
        """run => new Promise((done, failed) => {
        const ws = new WebSocket(`ws://${location.host}/api/terminal?run=${run}`), text = new TextDecoder(), got = [];
        ws.binaryType = "arraybuffer";
        ws.onmessage = e => got.push(text.decode(e.data, {stream: true}));
        ws.onclose = () => done(got.join(""));
        ws.onerror = failed;
    })""",
        FAILED_RUN,
    )
    assert raw == FAILED_LOG

    # Sync Now takes the episode aired within auto_days, S01E04: answer its question, then stop it
    assert page.request.post(f"{server.url}/api/sync", headers=HEADERS).ok
    asking = lambda: [
        run for run in runs() if (run.get("prompt") or {}).get("text") == JOB_PROMPT
    ]  # noqa: E731
    wait_until(asking, 15)
    assert [job["wanted"] for job in server.unshackle.jobs.values()] == [["S01E04"]]
    run = asking()[0]
    assert page.request.post(
        f"{server.url}/api/runs/{run['id']}/input",
        data={"response": "123456"},
        headers=HEADERS,
    ).ok
    wait_until(lambda: "123456" in server.unshackle.answers)
    assert page.request.post(
        f"{server.url}/api/runs/{run['id']}/stop", headers=HEADERS
    ).ok
    wait_until(
        lambda: (
            [job["status"] for job in server.unshackle.jobs.values()] == ["cancelled"]
        ),
        15,
    )
    wait_until(lambda: not [run for run in runs() if run["outcome"] == "running"], 15)
    assert FAILED_RUN in {
        run["id"] for run in runs()
    }  # still in the history for its Retry: a run's end clears old ones

    # Retry the failed S01E03: a job of its own, live alone; then stopped
    r = page.request.post(
        f"{server.url}/api/download",
        data={"episodeIds": [1003], "retry": True},
        headers=HEADERS,
    )
    assert r.ok, r.text()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)
    run = next(
        run
        for run in runs()
        if run["sxxeyy"] == "S01E03" and run["outcome"] == "running"
    )
    assert page.request.post(
        f"{server.url}/api/runs/{run['id']}/stop", headers=HEADERS
    ).ok
    wait_until(
        lambda: all(
            job["status"] == "cancelled" for job in server.unshackle.jobs.values()
        ),
        15,
    )
    wait_until(
        lambda: not [run for run in runs() if run["outcome"] == "running"], 15
    )  # its job over too

    # a job of two episodes, paused as the backend pauses one itself: it shows on the episode it holds back (a
    # running one carries no pause), which does not start when the running one ends, and does once resumed
    r = page.request.post(
        f"{server.url}/api/download", data={"episodeIds": [1003, 1004]}, headers=HEADERS
    )
    assert r.ok, r.text()
    batch = r.json()["job_id"]
    wait_until(lambda: len(jobs_for(server, "S01E03")) == 2, 15)
    paused = lambda: [
        c["sxxeyy"]
        for c in runs()
        if c.get("batch") == batch and c.get("waiting") and c.get("paused")
    ]  # noqa: E731
    assert not paused()
    r = page.request.post(f"{server.url}/api/jobs/{batch}/pause", headers=HEADERS)
    assert (r.ok, r.json()) == (True, {"paused": True})
    assert paused() == ["S01E04"]
    run = next(
        run
        for run in runs()
        if run["sxxeyy"] == "S01E03" and run["outcome"] == "running"
    )
    assert page.request.post(
        f"{server.url}/api/runs/{run['id']}/stop", headers=HEADERS
    ).ok
    wait_until(lambda: jobs_for(server, "S01E03")[-1]["status"] == "cancelled", 15)
    wait_until(
        lambda: (
            not [
                run
                for run in runs()
                if run["sxxeyy"] == "S01E03" and run["outcome"] == "running"
            ]
        ),
        15,
    )
    held = len(jobs_for(server, "S01E04"))
    assert paused() == ["S01E04"]  # still held back
    r = page.request.post(f"{server.url}/api/jobs/{batch}/resume", headers=HEADERS)
    assert (r.ok, r.json()) == (True, {"paused": False})
    wait_until(
        lambda: len(jobs_for(server, "S01E04")) == held + 1, 15
    )  # the held episode downloads
    assert not paused()

    # what waits in the downloads folder: one imported into Sonarr, one deleted
    left = page.request.get(f"{server.url}/api/leftovers").json()["items"]
    assert {
        (item["folder"], item["series"]) for item in left
    } == {  # named, as the buttons of path 5 name them
        (WAITING_TO_IMPORT, "Harbor Lights"),
        (WAITING_TO_DELETE, "Harbor Lights"),
    }
    r = page.request.post(
        f"{server.url}/api/leftovers/import",
        data={"folder": WAITING_TO_IMPORT},
        headers=HEADERS,
    )
    assert r.ok, r.text()
    assert not (tmp_path / "downloads" / WAITING_TO_IMPORT).exists()
    assert 1002 in server.sonarr.files  # Sonarr's S01E02 has the imported file
    assert (
        server.sonarr.imports[-1]["name"],
        server.sonarr.imports[-1]["importMode"],
    ) == ("ManualImport", "move")
    assert (
        server.sonarr.imports[-1]["files"][0]["path"]
        == f"{SONARR_DOWNLOADS}/{WAITING_TO_IMPORT}/Harbor.Lights.S01E02.1080p.WEB-DL.mkv"
    )
    assert page.request.post(
        f"{server.url}/api/leftovers/delete",
        data={"folder": WAITING_TO_DELETE},
        headers=HEADERS,
    ).ok
    assert not (tmp_path / "downloads" / WAITING_TO_DELETE).exists()


def test_path_6_services(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    cookie = ".tv.apple.com\tTRUE\t/\tTRUE\t2000000000\tsession\tbeta\n"
    r = page.request.post(
        f"{server.url}/api/cookies",
        data={"service": "ATVP", "profile": "", "text": cookie},
        headers=HEADERS,
    )
    assert r.ok, r.text()
    assert list((tmp_path / "cookies").glob("*.txt"))
    assert page.request.post(
        f"{server.url}/api/cookies/delete",
        data={"service": "ATVP", "profile": ""},
        headers=HEADERS,
    ).ok
    assert not list((tmp_path / "cookies").glob("*.txt"))

    # a sign-in waits on its question and takes the answer; a second one is cancelled
    sign_in = f"{server.url}/api/unshackle/authentication/ATVP"  # a service with a series set up
    setups = lambda: page.request.get(f"{server.url}/api/busy").json()[
        "authentication_setups"
    ]  # noqa: E731
    asking = lambda: [
        setup for setup in setups() if setup.get("prompt") == SIGN_IN_PROMPT
    ]  # noqa: E731
    assert page.request.post(sign_in, data={}, headers=HEADERS).ok
    wait_until(asking)  # as the app relays it
    r = page.request.post(
        f"{sign_in}/input", data={"response": "654321"}, headers=HEADERS
    )
    assert r.ok, r.text()
    assert "654321" in server.unshackle.answers
    wait_until(lambda: not asking())  # answered: the page closes its dialog
    r = page.request.post(sign_in, data={}, headers=HEADERS)
    assert r.ok, r.text()
    wait_until(asking)
    assert page.request.delete(sign_in, data={}, headers=HEADERS).ok
    wait_until(lambda: not server.unshackle.sessions)

    assert page.request.post(f"{server.url}/api/service-checks", headers=HEADERS).ok
    checked = lambda: page.request.get(f"{server.url}/api/service-checks").json()  # noqa: E731
    wait_until(
        lambda: not checked()["running"] and checked()["services"].get("ATVP"), 15
    )
    assert checked()["services"]["ATVP"]["ok"] is True, checked()  # Passed

    server.web.UNSHACKLE.proxy_refused = (
        "2026-12-01T00:00:00+00:00"  # serve refused its proxies to this key
    )
    refused = lambda: (
        page.request.get(f"{server.url}/api/status?auth=1")
        .json()["unshackle"]
        .get("proxy_refused")
    )  # noqa: E731
    assert refused()  # what the Services screen reads to offer Allow
    assert page.request.post(
        f"{server.url}/api/unshackle/allow-proxies", headers=HEADERS
    ).ok
    assert not refused()
    assert (
        "server_proxy: true" in (tmp_path / "unshackle" / "unshackle.yaml").read_text()
    )


def test_path_7_settings(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    r = page.request.post(
        f"{server.url}/api/sonarr/test",
        data={"sonarr_url": SONARR_URL},
        headers=HEADERS,
    )
    assert r.ok, r.text()  # Connected: the key stays on the server
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(
        page,
        server.url,
        {"settings": {**settings, "sonarr_downloads": MOVED_DOWNLOADS}},
    ).ok
    assert connections(server) == {
        **CONNECTIONS,
        "sonarr_downloads": MOVED_DOWNLOADS,
    }  # the change, and the key kept

    new = "a-new-beta-password"
    assert page.request.post(
        f"{server.url}/api/password",
        data={"current": PASSWORD, "new": new},
        headers=HEADERS,
    ).ok
    r = page.request.post(
        f"{server.url}/api/api-key/new", data={"password": new}, headers=HEADERS
    )
    assert API_KEY.fullmatch(r.json()["key"]) and server.config()["auth"]["api_key"]
    assert page.request.post(
        f"{server.url}/api/api-key/delete", data={}, headers=HEADERS
    ).ok
    assert "api_key" not in server.config()["auth"]

    backup = page.request.post(
        f"{server.url}/api/backup", data={"password": new}, headers=HEADERS
    ).json()
    assert backup["name"].endswith(".yaml")
    assert save_config(
        page, server.url, {"series:900001": None}
    ).ok  # changed after the backup
    r = page.request.post(
        f"{server.url}/api/restore",
        data={"password": new, "text": backup["text"]},
        headers=HEADERS,
    )
    assert (r.ok, r.json()) == (True, {"series": 1})
    assert 900001 in server.config()["series"]  # back as the backup has it
    assert (
        900001
        not in yaml.safe_load((tmp_path / "config-before-restore.yaml").read_text())[
            "series"
        ]
    )
    assert connections(server) == {**CONNECTIONS, "sonarr_downloads": MOVED_DOWNLOADS}
    assert page.request.post(
        f"{server.url}/api/login", data={"password": new}, headers=HEADERS
    ).ok  # the password kept


def test_path_8_catch_up_and_stats(downstream, tmp_path, page):
    seed_history(tmp_path)
    config = configured(tmp_path)
    config["series"][900002] = {
        "service": "ATVP",
        "title": "https://tv.apple.com/show/the-long-field",
    }
    server = downstream(config)
    server.log_in(page)
    missing = lambda days="": [
        (m["series"], m["sxxeyy"])
        for m in page.request.get(f"{server.url}/api/missing?days={days}").json()[
            "items"
        ]
    ]  # noqa: E731
    # oldest first, of both managed series; aired within 7 days, only the E04s
    assert missing() == [
        ("Harbor Lights", "S01E03"),
        ("The Long Field", "S01E03"),
        ("Harbor Lights", "S01E04"),
        ("The Long Field", "S01E04"),
    ]
    assert missing(7) == [("Harbor Lights", "S01E04"), ("The Long Field", "S01E04")]
    stats = page.request.get(f"{server.url}/api/stats").json()
    assert stats["month"] == {
        "downloaded": 3,
        "failed": 1,
        "kept": 0,
        "success": 75,
        "average": 400,
    }
    assert [
        (v["service"], v["downloaded"], v["failed"], v["success"], v["average"])
        for v in stats["services"]
    ] == [("ATVP", 4, 0, 100, 345), ("DSNP", 0, 1, 0, None)]
    assert len(stats["weeks"]) == 8 and stats["since"]
    r = page.request.post(
        f"{server.url}/api/download", data={"episodeIds": [1004]}, headers=HEADERS
    )  # the picked ones, together
    assert r.ok, r.text()
    wait_until(lambda: jobs_for(server, "S01E04"), 15)


def test_path_schedule(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    airing_this_week(server.sonarr)
    server.log_in(page)
    start = (
        (NOW - timedelta(days=2)).date().isoformat()
    )  # the page asks from two days before its week, for 24 days
    week = page.request.get(f"{server.url}/api/calendar?start={start}&days=24").json()
    found = {(e["series"], e["sxxeyy"]): e for e in week}
    assert (
        found["Harbor Lights", "S01E06"]["managed"]
        and not found["Harbor Lights", "S01E06"]["hasFile"]
    )  # Up Next
    assert not found["The Long Field", "S01E06"]["managed"]  # Not Managed
    assert found["Harbor Lights", "S01E07"]["finale"] == "season"
    late = page.request.get(f"{server.url}/api/schedule").json()
    assert late["nextSync"] and [
        (e["series"], e["sxxeyy"], e["run"]) for e in late["missing"]
    ] == [("Harbor Lights", "S01E04", None)]

    r = page.request.post(
        f"{server.url}/api/hidden",
        data={"tvdbId": 900002, "hidden": True},
        headers=HEADERS,
    )
    assert (r.ok, r.json(), server.config()["hidden_series"]) == (
        True,
        [900002],
        [900002],
    )  # saved at once
    assert page.request.get(f"{server.url}/api/state").json()["config"][
        "hidden_series"
    ] == [900002]  # what the page reads
    r = page.request.post(
        f"{server.url}/api/hidden",
        data={"tvdbId": 900002, "hidden": False},
        headers=HEADERS,
    )
    assert (r.ok, server.config()["hidden_series"]) == (True, [])


def test_saving_a_series_then_settings_loses_no_key(downstream, tmp_path, page):
    server = downstream(rich(tmp_path))
    expected = {
        p: v
        for p, v in leaves(server.config()).items()
        if p[:2] not in DROPPED_BY_THE_SERVER and p[0] != "auth"
    }
    server.log_in(page)
    state = lambda: page.request.get(f"{server.url}/api/state").json()["config"]  # noqa: E731

    def nothing_lost() -> None:
        after = leaves(server.config())
        assert not {p for p in expected if p not in after}, "keys lost"
        assert not {p: (v, after[p]) for p, v in expected.items() if after[p] != v}, (
            "values changed"
        )

    show = {
        **state()["series"]["900001"],
        "title": PASTED_TITLE,
    }  # the one change the series save makes
    r = page.request.post(
        f"{server.url}/api/probe",
        headers=HEADERS,
        data={"show": show, "seriesId": 1, "title": "Harbor Lights", "tvdbId": 900001},
    )
    assert r.ok and r.json()["count"] == 4, (
        r.text()
    )  # the Check before the Save takes the pasted title
    expected["series", 900001, "title"] = PASTED_TITLE
    r = save_config(page, server.url, {"series:900001": show})
    assert r.ok, r.text()
    nothing_lost()  # before the settings save, which would write its own settings over one lost here
    expected["settings", "sonarr_downloads"] = MOVED_DOWNLOADS
    r = save_config(
        page,
        server.url,
        {"settings": {**state()["settings"], "sonarr_downloads": MOVED_DOWNLOADS}},
    )
    assert r.ok, r.text()
    nothing_lost()
    assert "•••" not in (tmp_path / "config.yaml").read_text()
    assert UNSHACKLE_KEY == server.config()["settings"]["unshackle_api_key"]


def test_path_upgrades_and_quality(downstream, tmp_path, page):
    server = downstream(upgradable(tmp_path))
    server.log_in(page)
    never = upgrades(server, page)
    assert (never["checked"], never["items"]) == (None, [])  # Not Checked Yet

    # Check: each file below the ladder's first step, which the service has
    found = checked(server, page)["items"]
    assert [
        (i["episodeId"], i["sxxeyy"], i["ladder"], i["file"], i["better"])
        for i in found
    ] == [
        (1001, "S01E01", "1080p", "720p AVC SDR", "1080p AVC SDR"),
        (1002, "S01E02", "1080p", "720p AVC SDR", "1080p AVC SDR"),
    ]

    # Download: the ticked ones got again, replacing their files
    r = page.request.post(
        f"{server.url}/api/download",
        data={"episodeIds": [1001], "replace": True},
        headers=HEADERS,
    )
    assert r.ok, r.text()
    wait_until(lambda: jobs_for(server, "S01E01"), 15)

    # Quality: a number out of range is named as the page names it; a ladder renamed with the default that names it
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    r = save_config(
        page, server.url, {"settings": {**settings, "upgrade_recheck_spread": 91}}
    )
    assert (r.status, r.text()) == (400, "Spread Rechecks must be between 0 and 90")
    ladders = page.request.get(f"{server.url}/api/state").json()["config"][
        "quality_ladders"
    ]
    full_hd = [
        {**ladder, "name": "Full HD"} if ladder["name"] == "1080p" else ladder
        for ladder in ladders
    ]
    r = save_config(page, server.url, {"quality_ladders": full_hd})
    assert (r.status, r.text()) == (
        400,
        "the settings uses the quality ladder 1080p, which is not in Settings › Quality",
    )
    r = save_config(
        page,
        server.url,
        {
            "quality_ladders": full_hd,
            "settings": {**settings, "quality_ladder": "Full HD"},
        },
    )
    assert r.ok, r.text()
    assert (
        server.config()["settings"]["quality_ladder"],
        server.config()["quality_ladders"][0]["name"],
    ) == ("Full HD", "Full HD")
    groups = page.request.get(f"{server.url}/api/upgrades/groups").json()
    assert groups == {"groups": [], "none": [900001]}  # Release Groups: none set


def test_path_a_series_upgrades(downstream, tmp_path, page):
    """A series' upgrades (#497): its finds and whether a check covered it, a check of it alone, Stop, and a mixed
    download: the missing episode beside nothing, the upgrades replacing their files."""
    server = downstream(upgradable(tmp_path))
    server.log_in(page)
    server.web.UPGRADE_PAUSE = 0
    mine = lambda: page.request.get(f"{server.url}/api/upgrades?tvdb=900001").json()  # noqa: E731
    assert mine() == {"items": [], "scanned": False}  # Check for Upgrades

    r = page.request.post(
        f"{server.url}/api/upgrades/check", data={"series": [900001]}, headers=HEADERS
    )
    assert r.ok, r.text()
    wait_until(
        lambda: not upgrades(server, page)["scan"]["running"] and mine()["scanned"], 15
    )
    assert [(i["episodeId"], i["file"], i["better"]) for i in mine()["items"]] == [
        (1001, "720p AVC SDR", "1080p AVC SDR"),
        (1002, "720p AVC SDR", "1080p AVC SDR"),
    ]  # 2 Upgrades

    server.web.upgrade_scan.update(
        running=True, series="Harbor Lights"
    )  # Checking for Upgrades, with Stop
    r = page.request.post(f"{server.url}/api/upgrades/stop", headers=HEADERS)
    assert r.ok, r.text()
    assert upgrades(server, page)["scan"]["stopping"] is True
    server.web.upgrade_scan.update(running=False, series="", stop=False)

    for body in ({"episodeIds": [1003]}, {"episodeIds": [1001, 1002], "replace": True}):
        r = page.request.post(f"{server.url}/api/download", data=body, headers=HEADERS)
        assert r.ok, r.text()
    wait_until(
        lambda: (
            jobs_for(server, "S01E03")
            and (jobs_for(server, "S01E01") or jobs_for(server, "S01E02"))
        ),
        15,
    )
    cards = {
        c["sxxeyy"]: c.get("replace") is True
        for c in server.web.run_cards()
        if c.get("tvdbId") == 900001
    }
    assert cards["S01E03"] is False and True in (
        cards.get("S01E01"),
        cards.get("S01E02"),
    )  # replace on the upgrades only


def test_the_navigation_counts_the_audio_questions_waiting(downstream, tmp_path, page):
    """Downloads' badge (#488): /api/busy counts each audio question until it is answered."""
    import unshacklarr.sync

    server = downstream(configured(tmp_path))
    server.log_in(page)
    questions = lambda: page.request.get(f"{server.url}/api/busy").json()[
        "audio_questions"
    ]  # noqa: E731
    assert questions() == 0
    first, _ = ask_audio(1003), ask_audio(1004)
    assert questions() == 2
    unshacklarr.sync.close_question(
        first
    )  # answered: what web.py does with an answer to it
    assert questions() == 1


def test_path_8_audio_and_languages(downstream, tmp_path, page):
    """Audio and Languages (#459): the settings saved, the library's folders found, a check of the files' audio, each
    kind of row acted on, and an audio question answered."""
    server = downstream(configured(tmp_path))
    server.log_in(page)
    library = tmp_path / "library"
    (library / "Harbor Lights" / "Season 01").mkdir(parents=True)
    (
        library / "Harbor Lights" / "Season 01" / "Harbor Lights - S01E01.mkv"
    ).write_bytes(b"")
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    r = save_config(
        page,
        server.url,
        {
            "settings": {
                **settings,
                **AUDIO,
                "upgrade_mode": "add_track",
                "upgrade_days": 14,
                "library_sonarr_root": "/tv",
                "library_local_root": str(library),
            }
        },
    )
    assert r.ok, r.text()
    assert {k: server.config()["settings"][k] for k in AUDIO} == AUDIO
    browsed = page.request.get(
        f"{server.url}/api/library/browse",
        params={"side": "local", "path": str(tmp_path)},
    ).json()
    assert str(library) in browsed["dirs"]
    found = page.request.get(
        f"{server.url}/api/library/check",
        params={"sonarr_root": "/tv", "local_root": str(library)},
    ).json()
    assert found["ok"], found

    assert page.request.post(f"{server.url}/api/languages/check", headers=HEADERS).ok
    wait_until(
        lambda: (
            not page.request.get(f"{server.url}/api/languages").json()["scan"][
                "running"
            ]
        )
    )
    items = {
        i["episodeId"]: i
        for i in page.request.get(f"{server.url}/api/languages").json()["items"]
    }
    assert {k: (i["lacks"], i["audio"], i["want"]) for k, i in items.items()} == {
        1001: ("accepted", ["ja"], "en, fr"),
        1002: ("preferred", ["en"], "fr"),
    }
    assert page.request.post(
        f"{server.url}/api/languages/wait", data={"episodeIds": [1002]}, headers=HEADERS
    ).json() == {"watched": 1}
    assert page.request.get(f"{server.url}/api/languages").json()["items"][1]["waiting"]
    assert page.request.post(
        f"{server.url}/api/download",
        data={"episodeIds": [1001], "replace": True},
        headers=HEADERS,
    ).ok
    wait_until(lambda: jobs_for(server, "S01E01"), 15)

    ask_audio(1004, watched=True)
    questions = lambda: page.request.get(f"{server.url}/api/busy").json()[
        "audio_questions"
    ]  # noqa: E731
    assert questions() == 1
    items = page.request.get(f"{server.url}/api/inbox").json()[
        "items"
    ]  # the download's question to the phone is among them
    assert [
        i["action"]["episode"]
        for i in items
        if (i["action"] or {}).get("kind") == "confirm-audio"
        and not i["action"].get("done")
    ] == [1004]
    r = page.request.post(
        f"{server.url}/api/audio-upgrade/1004",
        data={"choice": "whole"},
        headers=HEADERS,
    )
    assert r.ok, r.text()
    assert questions() == 0
    runs = lambda: page.request.get(f"{server.url}/api/runs").json()  # noqa: E731
    wait_until(
        lambda: any(c["sxxeyy"] == "S01E04" for c in runs())
    )  # queued behind S01E01, or downloading


def test_path_8_unshackle_tools_unshackle_yaml_and_backups(downstream, tmp_path, page):
    """The Unshackle screen, its unshackle.yaml editor and Backups (#463), each step through the API."""
    server = downstream(configured(tmp_path), backup=configured(tmp_path))
    server.log_in(page)
    tooled(server)
    post = lambda path, body=None: page.request.post(
        f"{server.url}{path}", data=body or {}, headers=HEADERS
    )  # noqa: E731
    unshackle = page.request.get(f"{server.url}/api/status?full=1").json()["unshackle"]
    assert (unshackle["mode"], unshackle["errors"], unshackle["jobs"][0]["title"]) == (
        "remote",
        {"DSNP": 3},
        "Harbor Lights S01E03",
    )
    assert {t["name"] for t in unshackle["tools"]} >= {"ffmpeg", "dovi_tool"} and any(
        c["name"] == "Dashboard" and c["ok"] for c in unshackle["caps"]
    )
    assert LOG_LINE in page.request.get(f"{server.url}/api/unshackle/log").json()["log"]
    assert post("/api/unshackle/maintenance/clear-temp").json() == {
        "freed_bytes": FREED
    }
    assert post(
        "/api/unshackle/maintenance/clear-finished"
    ).ok and server.unshackle.maintenance == ["clear-temp", "clear-finished"]
    busy = post("/api/unshackle/cache/ATVP/clear")
    assert (busy.status, busy.text()) == (
        409,
        "Apple TV+ is downloading: clear its cache once it is done",
    )
    assert (
        post("/api/unshackle/jobs/0f1e2d3c4b5a/cancel").ok
        and server.unshackle.jobs["0f1e2d3c4b5a"]["status"] == "cancelled"
    )
    assert post("/api/unshackle/cache/ATVP/clear").json() == {"freed_bytes": 0}
    # Restart: refused for the harness's remote Unshackle; for a local one, refused while the drain finds a download
    r = post("/api/unshackle/restart")
    assert (r.status, r.text()) == (
        502,
        "A remote unshackle serve is restarted where it runs",
    )
    server.web.sonarr_sync.SETTINGS["unshackle_mode"] = "local"
    server.unshackle.draining = {"downloading": 1}
    r = post("/api/unshackle/restart")
    assert (r.status, r.text()) == (
        502,
        "Unshackle is still downloading: restart it once it is done",
    )
    server.web.sonarr_sync.SETTINGS["unshackle_mode"] = "remote"

    # unshackle.yaml: the password with every open, version and save; a save carries the base it was opened with
    assert post("/api/unshackle/config-file/open", {"password": "wrong"}).status == 403
    opened = post("/api/unshackle/config-file/open", {"password": PASSWORD}).json()
    assert opened["text"] == (
        tmp_path / "unshackle" / "unshackle.yaml"
    ).read_text() and opened["path"].endswith("unshackle.yaml")
    bad = post(
        "/api/unshackle/config-file/save",
        {"password": PASSWORD, "base": opened["base"], "text": "serve: [\n"},
    )
    assert bad.status == 400 and bad.text().startswith("Not valid YAML, line ")
    edited = opened["text"].replace("api_secret: x", "api_secret: y")
    saved = post(
        "/api/unshackle/config-file/save",
        {"password": PASSWORD, "base": opened["base"], "text": edited},
    ).json()
    assert (
        saved["saved"] and saved["restart"] and len(saved["versions"]) == 1
    )  # serve: changed; the file before kept
    stale = post(
        "/api/unshackle/config-file/save",
        {"password": PASSWORD, "base": opened["base"], "text": edited + "# again\n"},
    )
    assert stale.status == 409 and stale.text().startswith(
        "unshackle.yaml changed since you opened it"
    )
    version = post(
        "/api/unshackle/config-file/version",
        {"password": PASSWORD, "id": saved["versions"][0]["id"]},
    ).json()
    assert version["text"] == opened["text"]

    # Backups: every and keep with PUT /api/config, no password; the offsite target with it, a backup sent there at once
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(
        page,
        server.url,
        {"settings": {**settings, "backup_every_days": 7, "backup_keep": 3}},
    ).ok
    assert {
        k: server.config()["settings"][k] for k in ("backup_every_days", "backup_keep")
    } == {"backup_every_days": 7, "backup_keep": 3}
    r = offsite(page, server)
    assert r.ok and r.json()["sent"]["ok"], r.text()
    assert (
        list(server.sonarr.stored) == [r.json()["sent"]["name"]]
        and server.config()["settings"]["backup_remote_url"] == DAV_URL
    )
    refused = offsite(page, server, backup_passphrase="too short")
    assert (refused.status, refused.text()) == (
        400,
        "The passphrase must be at least 12 characters: a few words are easy to remember",
    )
    name = page.request.get(f"{server.url}/api/state").json()["backups"]["saved"][0][
        "name"
    ]
    assert (
        post("/api/backups/download", {"password": "wrong", "name": name}).status == 403
    )
    assert (
        "900001"
        in post("/api/backups/download", {"password": PASSWORD, "name": name}).json()[
            "text"
        ]
    )


def test_path_9_decryption_devices(downstream, tmp_path, page):
    """Devices (#462), each step through the API: list, test, add, choose, delete, reprovision and the remote ones.
    No device file's bytes and no remote secret ever come back."""
    server = downstream(configured(tmp_path))
    server.log_in(page)
    devised(server)
    post = lambda path, body: page.request.post(
        f"{server.url}{path}", data=body, headers=HEADERS
    )  # noqa: E731
    listed = lambda: page.request.get(f"{server.url}/api/cdm").json()  # noqa: E731
    D = listed()
    assert (
        D["folder"] == str(tmp_path / "unshackle")
        and D["services"] == ["ATVP", "DSNP"]
        and not D["read_only"]
    )
    assert [
        (d["name"], d["kind"], d["used_by"], d["info"]["model"]) for d in D["devices"]
    ] == [
        (WIDEVINE, "Widevine", ["default"], "Pixel 6"),
        (PLAYREADY, "PlayReady", [], "Smart TV"),
    ]
    assert (
        D["routes"]["default"]["devices"] == [WIDEVINE]
        and D["devices"][1]["info"]["reprovisionable"]
    )

    tested = post("/api/cdm/test", {"kind": "Widevine", "name": WIDEVINE}).json()
    assert (tested["ok"], tested["keys"]) == (True, KEYS) and listed()["devices"][0][
        "test"
    ]["ok"]

    # Add: the file as base64, refused unless it is one; the revoked one tests as revoked
    wvd = base64.b64encode(device_file("Widevine")).decode()
    refused = post(
        "/api/cdm/add",
        {
            "filename": f"{REVOKED}.wvd",
            "data": base64.b64encode(b"not a device").decode(),
        },
    )
    assert (refused.status, refused.text()) == (
        400,
        "Not a Widevine device: a .wvd file starts with WVD",
    )
    added = post("/api/cdm/add", {"filename": f"{REVOKED}.wvd", "data": wvd})
    assert (
        added.ok
        and REVOKED in [d["name"] for d in added.json()["devices"]]
        and wvd not in added.text()
    )
    assert (
        tmp_path / "unshackle" / "WVDs" / f"{REVOKED}.wvd"
    ).read_bytes() == device_file("Widevine")
    revoked = post("/api/cdm/test", {"kind": "Widevine", "name": REVOKED}).json()
    assert (revoked["ok"], revoked["revoked"]) == (False, True)

    # Choose: a service's device, then delete refused while it is used, allowed once the service is back on the default
    chosen = post("/api/cdm/choose", {"service": "ATVP", "device": REVOKED}).json()
    assert (
        chosen["routes"]["ATVP"]["devices"] == [REVOKED]
        and f"ATVP: {REVOKED}"
        in (tmp_path / "unshackle" / "unshackle.yaml").read_text()
    )
    in_use = post(
        "/api/cdm/delete", {"name": REVOKED, "kind": "Widevine", "folder": False}
    )
    assert (in_use.status, in_use.text()) == (
        400,
        f"{REVOKED} is used by ATVP: pick another device for them first",
    )
    assert (
        "ATVP"
        not in post("/api/cdm/choose", {"service": "ATVP", "device": None}).json()[
            "routes"
        ]
    )
    assert post(
        "/api/cdm/delete", {"name": REVOKED, "kind": "Widevine", "folder": False}
    ).ok
    assert not (tmp_path / "unshackle" / "WVDs" / f"{REVOKED}.wvd").exists()

    reprovisioned = post("/api/cdm/reprovision", {"name": PLAYREADY}).json()
    assert reprovisioned[
        "backup"
    ] == f"{PLAYREADY}.prd.bak" and server.unshackle.tested == [
        WIDEVINE,
        REVOKED,
        f"reprovision {PLAYREADY}",
    ]

    # Remote: saved with its secret, which only shows as saved; deleted
    saved = post(
        "/api/cdm/remote-save",
        {
            "form": {
                "name": "labs",
                "type": "decrypt_labs",
                "secret": "remote-secret-0001",
                "device_name": "L1",
            }
        },
    )
    assert [(r["name"], r["has_secret"]) for r in saved.json()["remote"]] == [
        ("labs", True)
    ] and "remote-secret-0001" not in saved.text()
    no_host = post(
        "/api/cdm/remote-save",
        {"form": {"name": "pywv", "type": "widevine", "secret": "x"}},
    )
    assert (no_host.status, no_host.text()) == (400, "Its address: http(s)://…")
    assert post("/api/cdm/remote-delete", {"name": "labs"}).json()["remote"] == []


def test_a_message_is_looked_up_on_screen():
    """#512: page.get_by_text also finds #live, the screen reader's copy, and an open sheet holds it: a test of a message
    passed while it was only said. A message on the page or in a sheet is looked up with on_screen."""
    unscoped = re.compile(
        r'expect\((page|screen|wide|sheet)(\.get_by_role\("dialog"\))?\.get_by_text\('
    )
    found = [
        f"{f.name}:{n}"
        for f in Path(__file__).parent.glob("test_*.py")
        for n, line in enumerate(f.read_text().splitlines(), 1)
        if unscoped.search(line)
    ]
    assert not found, found
