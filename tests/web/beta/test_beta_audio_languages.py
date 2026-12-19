"""Audio and Languages (#459), each at 390px and 1280px: the core path against the fakes, then each state the design
draws, some of the server's answers replaced to reach what the fakes do not give (a refusal, a check running)."""

import json
import re

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import (
    AUDIO,
    SETTLED,
    _until_route,
    ask_audio,
    assert_accessible,
    configured,
    jobs_for,
    on_screen,
    wait_until,
)
from downstream.web.profiles import templates

STALE = (
    "These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again."
)
BUSY = "Too many downloads requested at once: wait for some to finish"
GONE = "That episode no longer waits for an answer"
CHECKED = "2026-11-02T01:00:00+00:00"  # 2 Nov in Melbourne
QUESTION = re.compile(r"^The French audio is on Apple TV\+")  # the server names the language and service (#503)


def answer(page: Page, path: str, body, status: int = 200, method: str = "GET") -> None:
    """The server's answer to <method> /api/<path> replaced: JSON, or its own words (text/plain) when refused."""
    text, kind = (body, "text/plain") if status >= 400 else (json.dumps(body), "application/json")
    page.route(
        re.compile(rf"/api/{path}(\?.*)?$"),
        lambda route: (
            route.fulfill(status=status, body=text, content_type=kind)
            if route.request.method == method
            else route.fallback()
        ),
    )


def open_at(downstream, tmp_path, page: Page, path: str, **settings):
    config = configured(tmp_path)
    config["settings"].update(settings)
    server = downstream(config)
    server.log_in(page)
    page.goto(f"{server.url}/#/{path}")
    return server


def box(page: Page, name: str):
    return page.get_by_role("textbox", name=name, exact=True)


def scan(**found) -> dict:
    """GET /api/languages: a check that ran, with what it found."""
    return {
        "scan": {"running": False, "done": 1, "total": 1, "series": "", "errors": 0},
        "checked": CHECKED,
        "items": [],
        "stopped": False,
        **found,
    }


def test_8_audio_and_languages(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path), sweep=False)  # The hourly sweep also takes S01E04.
    server.log_in(screen)
    screen.goto(f"{server.url}/#/settings/downloads")
    ask_audio(1004, watched=True)
    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Audio\b")).click()
    expect(screen.get_by_role("heading", name="Audio", exact=True)).to_be_visible()
    box(screen, "Accepted").fill("en, fr")
    expect(on_screen(screen, "English, French", exact=True)).to_be_visible()  # the names follow what is typed
    box(screen, "Preferred").fill("fr")
    expect(screen.get_by_role("heading", name="When French Is Missing")).to_be_visible()
    screen.get_by_text("Add the Track").click()
    expect(screen.get_by_role("heading", name="Library Folders")).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.get_by_role("button", name="Save").click()
    wait_until(
        lambda: (
            {k: server.config()["settings"].get(k) for k in [*AUDIO, "upgrade_mode"]}
            == {**AUDIO, "upgrade_mode": "add_track"}
        )
    )
    expect(screen.get_by_role("button", name="Save")).to_be_disabled()

    screen.goto(f"{server.url}/#/downloads/languages")  # the ways in to it are the navigation's (#488)
    expect(screen.get_by_role("heading", name="Not Checked Yet")).to_be_visible()
    nav = screen.get_by_role("navigation", name="DownStream")
    settings = nav.get_by_role("link", name=re.compile(r"^Settings\b"))
    expect(settings).to_have_accessible_name("Settings, 1 needs you")
    question = screen.get_by_role("region", name=QUESTION)
    expect(question).to_contain_text("Harbor Lights · S01E04")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    question.get_by_role("button", name="Download Again, Harbor Lights S01E04").click()
    expect(question).to_have_count(0)
    expect(settings).to_have_accessible_name("Settings")

    screen.get_by_role("button", name="Check Languages").click()
    expect(screen.get_by_role("heading", name="Without French 1")).to_be_visible()
    expect(on_screen(screen, "Japanese", exact=True)).to_be_visible()
    assert_accessible(screen)
    screen.get_by_role("checkbox", name=re.compile("S01E01")).check()
    screen.get_by_role("button", name="Download Again 1").click()
    screen.get_by_role("alertdialog", name="Replace 1 Episode?").get_by_role("button", name="Replace").click()
    expect(screen.get_by_role("heading", name=re.compile("^Without an Accepted Language"))).to_have_count(0)
    wait_until(lambda: jobs_for(server, "S01E01"), 15)
    screen.get_by_role("checkbox", name=re.compile("S01E02")).check()
    screen.get_by_role("button", name="Watch for French 1").click()
    expect(on_screen(screen, "Watching", exact=True)).to_be_visible()


def test_audio_refusals_are_the_servers_words(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "settings/audio", **AUDIO)
    expect(on_screen(screen, "English, French", exact=True)).to_be_visible()
    box(screen, "Accepted").fill("en, english")
    expect(on_screen(screen, "English, French", exact=True)).to_be_hidden()  # english is no language code: no names
    screen.get_by_role("button", name="Save").click()
    alert = screen.get_by_role("alert")
    expect(alert).to_contain_text("Not Saved")
    expect(alert).to_contain_text(
        "Accepted audio languages of the settings: 'english' is not a language code like fr or en-US"
    )
    expect(alert.get_by_role("button", name="Reload")).to_have_count(0)
    screen.evaluate("Promise.all(document.getAnimations().map(a => a.finished))")  # Save's colour, back from busy
    assert_accessible(screen)
    answer(screen, "ui/config", STALE, 409, "PUT")
    box(screen, "Accepted").fill("en")
    expect(alert).to_have_count(0)  # an edit takes the refusal back
    screen.get_by_role("button", name="Save").click()
    expect(screen.get_by_role("alert")).to_contain_text(STALE)
    expect(screen.get_by_role("alert").get_by_role("button", name="Reload")).to_be_visible()


def test_audio_finds_the_library_and_picks_its_folders(downstream, tmp_path, screen):
    library = tmp_path / "library"
    (library / "Harbor Lights" / "Season 01").mkdir(parents=True)
    open_at(
        downstream,
        tmp_path,
        screen,
        "settings/audio",
        upgrade_mode="add_track",
        library_sonarr_root="/tv",
        library_local_root=str(library),
    )
    check = screen.get_by_role("main").get_by_role("button", name="Check", exact=True)
    check.click()
    expect(on_screen(screen, "No File There", exact=True)).to_be_visible()
    (library / "Harbor Lights" / "Season 01" / "Harbor Lights - S01E01.mkv").write_bytes(b"")
    check.click()
    expect(on_screen(screen, "Found an Episode File", exact=True)).to_be_visible()

    guess = {
        "roots": ["/tv"],
        "ok": False,
        "sonarr_path": "/tv/x.mkv",
        "local_path": "/library/x.mkv",
        "why": "",
        "guess": {"sonarr_root": "/tv", "local_root": str(library)},
    }
    answer(screen, "library/check", guess)
    local = box(screen, "As DownStream Sees It")
    local.fill("/library")
    expect(on_screen(screen, "Not Checked")).to_be_visible()  # an edit takes the last answer back
    check.click()
    expect(on_screen(screen, f"Found It Under {library}")).to_be_visible()
    assert_accessible(screen)
    screen.get_by_role("button", name="Use These").click()
    expect(local).to_have_value(str(library))

    local.fill(str(tmp_path))
    screen.get_by_role("button", name="Browse DownStream’s folders").click()
    sheet = screen.get_by_role("dialog", name="As DownStream Sees It")
    sheet.get_by_role("button", name="library", exact=True).click()
    expect(sheet.get_by_role("button", name="Harbor Lights", exact=True)).to_be_visible()
    assert_accessible(screen)
    sheet.get_by_role("button", name="Choose").click()
    expect(sheet).to_be_hidden()
    expect(local).to_have_value(str(library))

    screen.get_by_role("button", name="Browse Sonarr’s folders").click()  # the fake Sonarr has no folder browser
    sheet = screen.get_by_role("dialog", name="As Sonarr Sees It")
    expect(
        on_screen(
            sheet,
            re.compile(r"^Sonarr did not list /tv: .+ Check that Sonarr is running, then try again\.$"),
        )
    ).to_be_visible()
    expect(sheet.get_by_role("button", name="Choose")).to_have_attribute("aria-disabled", "true")
    expect(sheet.get_by_role("button", name="Try Again")).to_be_visible()


def test_audio_that_cannot_load_says_why(downstream, tmp_path, screen):
    answer(screen, "ui/config", "Could not read config.yaml", 503)
    open_at(downstream, tmp_path, screen, "settings/audio")
    expect(screen.get_by_role("heading", name="Can’t Load Audio")).to_be_visible()
    expect(on_screen(screen, "Could not read config.yaml")).to_be_visible()
    assert_accessible(screen)


def test_languages_before_a_check_and_without_settings(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "downloads/languages")
    expect(screen.get_by_role("heading", name="No Languages Set")).to_be_visible()
    expect(screen.get_by_role("link", name="Open Audio")).to_have_attribute("href", "#/settings/audio")
    assert_accessible(screen)
    answer(screen, "ui/config", {"config": {"settings": AUDIO, "series": {}}})
    answer(screen, "languages", scan())
    screen.reload()
    expect(screen.get_by_role("heading", name="Every File Has Its Audio")).to_be_visible()
    expect(on_screen(screen, "Each file has an accepted language and French.")).to_be_visible()
    expect(on_screen(screen, re.compile(r"^Checked 2 Nov"))).to_be_visible()  # in Melbourne
    assert_accessible(screen)


def test_a_check_runs_stops_and_can_be_refused(downstream, tmp_path, screen):
    running = scan(
        scan={
            "running": True,
            "done": 3,
            "total": 9,
            "series": "Harbor Lights",
            "errors": 0,
        },
        checked=None,
    )
    answer(screen, "languages", running)
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(on_screen(screen, "Checking Harbor Lights")).to_be_visible()
    expect(screen.get_by_role("progressbar", name="Languages check")).to_have_attribute("aria-valuenow", "3")
    assert_accessible(screen)
    answer(screen, "languages/stop", {"running": True}, method="POST")
    answer(screen, "languages", scan(stopped=True))
    screen.get_by_role("button", name="Stop").click()
    expect(on_screen(screen, re.compile(r"^Stopped 2 Nov"))).to_be_visible()
    refused = "Can't reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again."
    answer(screen, "languages/check", refused, 502, "POST")
    screen.get_by_role("button", name="Check", exact=True).click()
    expect(screen.get_by_role("main").get_by_role("alert")).to_have_text(refused)
    assert_accessible(screen)


def test_a_download_refused_and_a_question_no_longer_waiting(downstream, tmp_path, screen):
    item = {
        "tvdbId": 900001,
        "series": "Harbor Lights",
        "episodeId": 1001,
        "season": 1,
        "number": 1,
        "sxxeyy": "S01E01",
        "file": "Harbor Lights - S01E01.mkv",
        "audio": ["ja"],
        "forced": [],
        "lacks": "accepted",
        "want": "en, fr",
        "waiting": False,
    }
    answer(screen, "languages", scan(items=[item]))
    answer(screen, "ui/download", BUSY, 429, "POST")
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    ask_audio(1004)  # not watched for French: the server takes no answer to it
    screen.reload()
    screen.get_by_role("checkbox", name=re.compile("S01E01")).check()
    screen.get_by_role("button", name="Download Again 1").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Replace").click()
    expect(screen.get_by_role("alertdialog")).to_have_count(0)
    banner = screen.get_by_role("alert").filter(has_text="Not Queued")
    expect(banner).to_contain_text(BUSY)
    expect(screen.get_by_role("checkbox", name=re.compile("S01E01"))).to_be_checked()  # still picked, to try again
    assert_accessible(screen)
    question = screen.get_by_role("region", name=QUESTION)
    question.get_by_role("button", name="Add the Audio, Harbor Lights S01E04").click()
    expect(question.get_by_role("status")).to_have_text(GONE)
    expect(question).to_have_count(0, timeout=4_000)


def test_download_again_asks_before_replacing_the_files_picked(downstream, tmp_path, screen):
    # #248: the picked episodes listed before any file on disk is replaced; Cancel sends nothing; the files seen are sent
    item = {
        "tvdbId": 900001,
        "series": "Harbor Lights",
        "season": 1,
        "file": "",
        "audio": ["ja"],
        "forced": [],
        "lacks": "accepted",
    }
    items = [
        {
            **item,
            "episodeId": 1000 + n,
            "episodeFileId": 5000 + n,
            "number": n,
            "sxxeyy": f"S01E0{n}",
            "want": "en, fr",
            "waiting": False,
        }
        for n in (1, 2, 3)
    ]
    running = {"running": True, "done": 0, "total": 1, "series": "Harbor Lights", "errors": 0}
    answer(screen, "languages", scan(items=items, scan=running))  # asked again each second while it runs
    asked = []
    screen.on("request", lambda r: r.url.endswith("/api/ui/download") and asked.append(r.post_data_json))
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    screen.get_by_role("checkbox", name=re.compile("S01E01")).check()
    screen.get_by_role("checkbox", name=re.compile("S01E03")).check()
    screen.get_by_role("button", name="Download Again 2").click()
    confirm = screen.get_by_role("alertdialog", name="Replace 2 Episodes?")
    expect(confirm).to_contain_text("Replaces the file on disk of Harbor Lights S01E01, Harbor Lights S01E03.")
    confirm.get_by_role("button", name="Cancel").click()
    expect(confirm).to_have_count(0)
    screen.wait_for_timeout(300)
    assert not asked  # cancelled: no file replaced
    expect(screen.get_by_role("button", name="Download Again 2")).to_be_enabled()  # still picked
    screen.get_by_role("button", name="Download Again 2").click()
    newer = [{**i, "episodeFileId": i["episodeFileId"] + 1000} for i in items]  # replaced on disk while asked
    with screen.expect_response(re.compile(r"/api/languages$")):
        answer(screen, "languages", scan(items=newer))
    with screen.expect_request(re.compile(r"/api/ui/download$")):
        confirm.get_by_role("button", name="Replace").click()
    assert asked == [{"episodeIds": [1001, 1003], "replace": True, "episodeFileIds": {"1001": 5001, "1003": 5003}}]


def test_languages_that_cannot_load_say_why(downstream, tmp_path, screen):
    answer(screen, "languages", "Could not read languages_found.json", 503)
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(screen.get_by_role("heading", name="Can’t Load Languages")).to_be_visible()
    expect(on_screen(screen, "Could not read languages_found.json")).to_be_visible()
    expect(screen.get_by_role("main").get_by_role("link", name="Downloads")).to_be_visible()
    assert_accessible(screen)


def test_audio_opens_with_no_audio_languages_saved(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "settings/audio", audio_accept=False)  # as a restored backup can hold it
    expect(box(screen, "Accepted")).to_have_value("")
    expect(screen.get_by_role("button", name="Save")).to_be_disabled()


def test_languages_follow_a_series_own_rules(downstream, tmp_path, screen):
    config = configured(tmp_path)
    config["series"][900001].update(audio_accept="en", audio_prefer="de")  # no languages in the settings
    item = {
        "tvdbId": 900001,
        "series": "Harbor Lights",
        "episodeId": 1002,
        "season": 1,
        "number": 2,
        "sxxeyy": "S01E02",
        "file": "Harbor Lights - S01E02.mkv",
        "audio": ["en"],
        "forced": [],
        "lacks": "preferred",
        "want": "de",
        "waiting": False,
    }
    server = downstream(config)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/downloads/languages")
    expect(
        screen.get_by_role("button", name="Check Languages")
    ).to_be_visible()  # never checked: the series' rules are enough
    other = {
        **item,
        "tvdbId": 900002,
        "series": "The Long Field",
        "episodeId": 2001,
        "file": "The Long Field - S01E02.mkv",
        "want": "fr",
    }
    answer(screen, "languages", scan(items=[item, other]))
    screen.reload()
    expect(
        screen.get_by_role("heading", name="Without German, French 2")
    ).to_be_visible()  # the series' own, not the settings'
    screen.get_by_role("checkbox", name=re.compile("Harbor Lights S01E02")).check()
    expect(screen.get_by_role("button", name="Watch for German 1")).to_be_visible()  # what is picked
    expect(screen.get_by_role("button", name="Check", exact=True)).to_be_visible()


def test_a_check_stopped_or_short_of_a_series_is_not_all_clear(downstream, tmp_path, screen):
    answer(screen, "languages", scan(stopped=True))
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(on_screen(screen, re.compile(r"^Stopped 2 Nov"))).to_be_visible()
    expect(screen.get_by_role("heading", name="Every File Has Its Audio")).to_have_count(0)
    answer(
        screen,
        "languages",
        scan(scan={"running": False, "done": 2, "total": 2, "series": "", "errors": 1}),
    )
    screen.reload()
    expect(screen.get_by_role("main").get_by_role("alert")).to_have_text("Not every series could be checked")
    expect(screen.get_by_role("heading", name="Every File Has Its Audio")).to_have_count(0)
    assert_accessible(screen)


def test_a_poll_that_fails_mid_check_says_so_and_polls_on(downstream, tmp_path, screen):
    answer(
        screen,
        "languages",
        scan(
            scan={
                "running": True,
                "done": 3,
                "total": 9,
                "series": "Harbor Lights",
                "errors": 0,
            },
            checked=None,
        ),
    )
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(on_screen(screen, "Checking Harbor Lights")).to_be_visible()
    answer(screen, "languages", "DownStream stopped answering", 503)
    expect(screen.get_by_role("main").get_by_role("alert")).to_have_text("DownStream stopped answering")
    answer(screen, "languages", scan())
    expect(on_screen(screen, re.compile(r"^Checked 2 Nov"))).to_be_visible()  # the next poll still asks
    expect(screen.get_by_role("main").get_by_role("alert")).to_have_count(0)


def test_a_poll_answered_after_stop_does_not_bring_the_check_back(downstream, tmp_path, screen):
    running = scan(
        scan={
            "running": True,
            "done": 3,
            "total": 9,
            "series": "Harbor Lights",
            "errors": 0,
        },
        checked=None,
    )
    answer(screen, "languages", running)
    answer(screen, "languages/stop", {"running": True}, method="POST")
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(on_screen(screen, "Checking Harbor Lights")).to_be_visible()
    held = []
    screen.route(
        re.compile(r"/api/languages$"),
        lambda route: held.append(route) if route.request.method == "GET" else route.fallback(),
    )

    def hold(
        n: int,
    ) -> None:  # Playwright's own wait runs the route handler; a plain sleep would not
        for _ in range(50):
            if len(held) >= n:
                return
            screen.wait_for_timeout(100)
        raise AssertionError(f"{len(held)} of {n} requests held")

    hold(1)  # a poll on its way
    screen.get_by_role("button", name="Stop").click()
    hold(2)
    held[1].fulfill(json=scan(stopped=True))
    expect(on_screen(screen, re.compile(r"^Stopped 2 Nov"))).to_be_visible()
    held[0].fulfill(json=running)  # the older answer, last
    screen.wait_for_timeout(300)
    expect(on_screen(screen, re.compile(r"^Stopped 2 Nov"))).to_be_visible()
    expect(screen.get_by_role("progressbar")).to_have_count(0)


def test_hidden_track_fields_are_not_saved(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "settings/audio", **AUDIO)
    screen.get_by_text("Add the Track").click()
    box(screen, "As Sonarr Sees It").fill("/tv")
    screen.get_by_text("Download Again").click()  # its fields hidden: what they hold is not what Save sends
    expect(screen.get_by_role("button", name="Save")).to_be_disabled()


def test_a_folder_that_cannot_be_listed_offers_no_way_up_to_itself(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "settings/audio", upgrade_mode="add_track")
    box(screen, "As DownStream Sees It").fill("library")  # not a full path: the server refuses it
    screen.get_by_role("button", name="Browse DownStream’s folders").click()
    sheet = screen.get_by_role("dialog", name="As DownStream Sees It")
    expect(sheet.get_by_role("button", name="Try Again")).to_be_visible()
    expect(sheet.get_by_role("button", name="Up a folder")).to_have_count(0)
    expect(sheet.get_by_role("button", name="Choose")).to_have_attribute("aria-disabled", "true")


def test_use_these_keeps_focus_in_the_library_folders(downstream, tmp_path, screen):
    guess = {
        "roots": ["/tv"],
        "ok": False,
        "sonarr_path": "/tv/x.mkv",
        "local_path": "/library/x.mkv",
        "why": "",
        "guess": {"sonarr_root": "/tv", "local_root": str(tmp_path)},
    }
    answer(screen, "library/check", guess)
    open_at(downstream, tmp_path, screen, "settings/audio", upgrade_mode="add_track")
    screen.get_by_role("main").get_by_role("button", name="Check", exact=True).click()
    screen.get_by_role("button", name="Use These").focus()
    screen.keyboard.press("Enter")
    expect(screen.get_by_role("main").get_by_role("button", name="Check", exact=True)).to_be_focused()


def test_an_answer_refused_keeps_focus_on_its_question(downstream, tmp_path, screen):
    answer(screen, "audio-upgrade/1004", BUSY, 429, "POST")
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    ask_audio(1004, watched=True)
    screen.reload()
    question = screen.get_by_role("region", name=QUESTION)
    question.get_by_role("button", name="Add the Audio, Harbor Lights S01E04").focus()
    screen.keyboard.press("Enter")
    expect(question.get_by_role("alert")).to_have_text(BUSY)
    expect(question.get_by_role("heading", name=QUESTION)).to_be_focused()


def test_a_check_done_at_once_says_what_it_found(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(screen.get_by_role("heading", name="Not Checked Yet")).to_be_visible()
    answer(screen, "languages/check", {"running": True}, method="POST")
    answer(screen, "languages", scan())  # a small library: done before it is first asked
    screen.get_by_role("button", name="Check Languages").focus()
    screen.keyboard.press("Enter")
    expect(screen.locator("#live")).to_have_text(
        "0 episodes without their audio"
    )  # said: the screen shows the empty state
    expect(screen.get_by_role("button", name="Check", exact=True)).to_be_focused()


def test_languages_say_they_are_loading(downstream, tmp_path, screen):
    screen.route(re.compile(r"/api/languages$"), lambda route: None)  # never answered
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(on_screen(screen, "Loading languages", exact=True)).to_be_attached()


def test_a_poll_redrawn_mid_check_keeps_focus_on_stop(downstream, tmp_path, screen):
    answer(
        screen,
        "languages",
        scan(
            scan={
                "running": True,
                "done": 3,
                "total": 9,
                "series": "Harbor Lights",
                "errors": 0,
            },
            checked=None,
        ),
    )
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    screen.get_by_role("button", name="Stop").focus()
    answer(screen, "languages", "DownStream stopped answering", 503)
    expect(screen.get_by_role("main").get_by_role("alert")).to_have_text("DownStream stopped answering")
    expect(screen.get_by_role("button", name="Stop")).to_be_focused()


def test_a_check_short_of_a_series_says_so(downstream, tmp_path, screen):
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    expect(screen.get_by_role("heading", name="Not Checked Yet")).to_be_visible()
    answer(screen, "languages/check", {"running": True}, method="POST")
    answer(
        screen,
        "languages",
        scan(scan={"running": False, "done": 2, "total": 2, "series": "", "errors": 1}),
    )
    screen.get_by_role("button", name="Check Languages").click()
    expect(screen.locator("#live")).to_have_text("Not every series could be checked")


def test_a_folder_that_cannot_be_listed_goes_back_to_the_last_one(downstream, tmp_path, screen):
    library = tmp_path / "library"
    (library / "Harbor Lights").mkdir(parents=True)
    locked = library / "locked"
    locked.mkdir(mode=0)  # listed in its parent, but not readable itself
    try:
        open_at(
            downstream,
            tmp_path,
            screen,
            "settings/audio",
            upgrade_mode="add_track",
            library_local_root=str(library),
        )
        screen.get_by_role("button", name="Browse DownStream’s folders").click()
        sheet = screen.get_by_role("dialog", name="As DownStream Sees It")
        sheet.get_by_role("button", name="locked", exact=True).click()
        expect(sheet.get_by_role("button", name="Try Again")).to_be_visible()
        sheet.get_by_role("button", name="Up a folder").click()
        expect(sheet.get_by_role("button", name="Harbor Lights", exact=True)).to_be_visible()
    finally:
        locked.chmod(0o755)


# #266: the same replacement is never sent twice. The review and the download are held until the test answers them.
GO = "[data-go=accepted]"  # found the same way busy or not
LACKING = [
    {
        "tvdbId": 900001,
        "series": "Harbor Lights",
        "episodeId": 1000 + n,
        "episodeFileId": 5000 + n,
        "season": 1,
        "number": n,
        "sxxeyy": f"S01E0{n}",
        "file": f"Harbor Lights - S01E0{n}.mkv",
        "audio": ["ja"],
        "forced": [],
        "lacks": "accepted",
        "want": "en, fr",
        "waiting": False,
    }
    for n in (1, 2, 3)
]
CHECKING = {"running": True, "done": 0, "total": 1, "series": "Harbor Lights", "errors": 0}


def hold(page: Page, path: str, method: str = "POST") -> list[Route]:
    """Every <method> /api/<path> from now on, each unanswered until the test answers it."""
    held: list[Route] = []
    page.route(
        re.compile(rf"/api/{path}$"),
        lambda route: held.append(route) if route.request.method == method else route.fallback(),
    )
    return held


def reports(*episodes: int) -> list[dict]:
    """The review's answer: two sources for each episode, so that a choice splits the download into two requests."""

    def source(service: str) -> dict:
        return {
            "service": service,
            "listing_id": f"{service}-harbor",
            "tier": 1,
            "score": 100,
            "stamp": service.lower() * 8,
            "parts": [{"video": {"height": 1080}, "audio": {"language": "en"}}],
            "unknown": [],
            "contributions": [],
        }

    return [
        {
            "id": episode,
            "code": f"S01E0{episode - 1000}",
            "complete": True,
            "matches": [source("ATVP"), source("DSNP")],
            "failures": [],
        }
        for episode in episodes
    ]


def languages_with_a_profile(downstream, tmp_path, page: Page):
    """Languages with a streaming profile in use, so that Download Again asks for a review."""
    config = configured(tmp_path)
    config.update(templates())
    config["settings"].update(AUDIO, quality_ladder="1080p Quality HDR")
    server = downstream(config)
    server.log_in(page)
    page.goto(f"{server.url}/#/downloads/languages")
    return server


def going(n: int, step: str = "downloading") -> dict:
    """S01E0n's download in GET /api/runs?live=1, waiting its turn or under way."""
    return {
        "id": f"run-{n}",
        "tvdbId": 900001,
        "episodeId": 1000 + n,
        "series": "Harbor Lights",
        "sxxeyy": f"S01E0{n}",
        "service": "ATVP",
        "outcome": "running",
        "step": step,
        "waiting": step == "queued",
        "live": {},
        "tracks": [],
    }


def tick(page: Page, n: int):
    return page.get_by_role("checkbox", name=re.compile(f"S01E0{n}"))


def download_again(page: Page, *numbers: int) -> None:
    """Picks the episodes and answers the confirmation."""
    for n in numbers:
        tick(page, n).check()
    page.locator(GO).click()
    page.get_by_role("alertdialog").get_by_role("button", name="Replace").click()


def redownload(page: Page, *, second_source_for: int | None = None) -> None:
    """Accepts the review, with another source than the recommended one for an episode."""
    sheet = page.get_by_role("dialog", name="Review Redownload")
    if second_source_for:
        sheet.locator(f"[name=source-{second_source_for}]").select_option("1")
    sheet.get_by_role("button", name="Redownload", exact=True).click()


def sent(downloads: list[Route]) -> list[list[int]]:
    return [route.request.post_data_json["episodeIds"] for route in downloads]


def test_a_second_click_while_the_review_loads_sends_nothing(downstream, tmp_path, page):
    answer(page, "languages", scan(items=LACKING))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    languages_with_a_profile(downstream, tmp_path, page)
    download_again(page, 1, 3)
    _until_route(page, lambda: len(reviews) == 1)

    page.locator(GO).click()
    expect(page.get_by_role("alertdialog")).to_have_count(0)  # it asks nothing again
    page.locator(GO).press("Enter")
    expect(page.get_by_role("alertdialog")).to_have_count(0)
    busy = page.get_by_role("button", name="Queuing", exact=True)
    expect(busy).to_have_attribute("aria-busy", "true")
    assert_accessible(page)
    reviews[0].fulfill(json=reports(1001, 1003))
    redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    expect(busy).to_have_attribute("aria-busy", "true")  # still, while the download is being queued
    page.locator(GO).click()
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("2 episodes queued")
    assert len(reviews) == 1
    assert sent(downloads) == [[1001, 1003]]


def test_a_redraw_at_any_stage_does_not_send_an_episode_twice(downstream, tmp_path, page):
    polls = hold(page, "languages", "GET")
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    hold(page, "runs/live", "GET")
    answer(page, "runs", [])
    languages_with_a_profile(downstream, tmp_path, page)
    _until_route(page, lambda: len(polls) == 1)

    def redraw() -> None:
        """The running check's next answer, still listing every file. It is drawn once the page asks for another."""
        n = len(polls)
        polls[-1].fulfill(json=scan(items=LACKING, scan=CHECKING))
        _until_route(page, lambda: len(polls) > n)

    redraw()
    tick(page, 1).check()
    tick(page, 3).check()
    page.locator(GO).click()
    confirm = page.get_by_role("alertdialog", name="Replace 2 Episodes?")
    expect(confirm).to_be_visible()
    redraw()
    confirm.get_by_role("button", name="Replace").click()
    _until_route(page, lambda: len(reviews) == 1)
    redraw()
    page.locator(GO).click()  # redrawn, yet still the first click's
    expect(page.get_by_role("alertdialog")).to_have_count(0)
    expect(page.get_by_role("button", name="Queuing", exact=True)).to_have_attribute("aria-busy", "true")
    reviews[0].fulfill(json=reports(1001, 1003))
    expect(page.get_by_role("dialog", name="Review Redownload")).to_be_visible()
    redraw()
    redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    redraw()
    page.locator(GO).click()
    answer(page, "runs", [going(1), going(3)])
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("2 episodes queued")
    redraw()  # the server lists them until its next check ends
    expect(tick(page, 2)).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)
    expect(tick(page, 3)).to_have_count(0)
    polls[-1].fulfill(json=scan(items=LACKING))  # ended before the download did: the same files
    expect(on_screen(page, re.compile(r"^Checked 2 Nov"))).to_be_visible()
    expect(tick(page, 2)).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)
    assert len(reviews) == 1
    assert sent(downloads) == [[1001, 1003]]

    answer(page, "languages/check", {"running": True}, method="POST")
    answer(page, "runs", [going(3)])
    n = len(polls)
    page.get_by_role("button", name="Check", exact=True).click()
    _until_route(page, lambda: len(polls) > n)
    replaced = {**LACKING[0], "episodeFileId": 6001}  # downloaded, and still without an accepted language
    polls[-1].fulfill(json=scan(items=[replaced, *LACKING[1:]]))
    expect(tick(page, 1)).to_be_visible()  # another file: offered again
    expect(tick(page, 3)).to_have_count(0)


def test_a_download_refused_part_way_retries_only_what_was_refused(downstream, tmp_path, page):
    answer(page, "languages", scan(items=LACKING))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    languages_with_a_profile(downstream, tmp_path, page)
    download_again(page, 1, 3)
    _until_route(page, lambda: len(reviews) == 1)
    reviews[0].fulfill(json=reports(1001, 1003))
    redownload(page, second_source_for=1001)
    _until_route(page, lambda: len(downloads) == 1)
    downloads[0].fulfill(json={})
    _until_route(page, lambda: len(downloads) == 2)
    downloads[1].fulfill(status=429, body=BUSY, content_type="text/plain")
    expect(page.get_by_role("alert").filter(has_text="Not Queued")).to_contain_text(BUSY)
    assert sent(downloads) == [[1001], [1003]]
    expect(tick(page, 1)).to_have_count(0)
    expect(tick(page, 2)).not_to_be_checked()
    expect(tick(page, 3)).to_be_checked()  # still to send
    expect(page.locator("#live")).to_have_text(f"1 episode queued. {BUSY}")

    page.get_by_role("button", name="Download Again 1").click()
    confirm = page.get_by_role("alertdialog", name="Replace 1 Episode?")
    expect(confirm).to_contain_text("Replaces the file on disk of Harbor Lights S01E03.")
    confirm.get_by_role("button", name="Replace").click()
    _until_route(page, lambda: len(reviews) == 2)
    reviews[1].fulfill(json=reports(1003))
    redownload(page)
    _until_route(page, lambda: len(downloads) == 3)
    downloads[2].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    expect(page.get_by_role("alert").filter(has_text="Not Queued")).to_have_count(0)
    assert sent(downloads) == [[1001], [1003], [1003]]


def test_cancelling_the_confirmation_or_the_review_frees_download_again(downstream, tmp_path, page):
    answer(page, "languages", scan(items=LACKING))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    languages_with_a_profile(downstream, tmp_path, page)
    tick(page, 1).check()
    button = page.get_by_role("button", name="Download Again 1")
    button.click()
    page.get_by_role("alertdialog").get_by_role("button", name="Cancel").click()
    expect(button).to_be_enabled()
    expect(button).not_to_have_attribute("aria-busy", "true")
    assert not reviews

    download_again(page, 1)
    _until_route(page, lambda: len(reviews) == 1)
    reviews[0].fulfill(json=reports(1001))
    sheet = page.get_by_role("dialog", name="Review Redownload")
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_have_count(0)
    expect(button).to_be_enabled()
    expect(button).not_to_have_attribute("aria-busy", "true")
    expect(tick(page, 1)).to_be_checked()  # still picked
    assert not downloads

    download_again(page, 1)  # and it works again
    _until_route(page, lambda: len(reviews) == 2)
    reviews[1].fulfill(json=reports(1001))
    redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")


@pytest.mark.parametrize("checking", [False, True], ids=["checked", "checking"])
def test_a_review_that_fails_says_why_and_can_be_tried_again(downstream, tmp_path, page, checking):
    answer(page, "languages", scan(items=LACKING[:1], **({"scan": CHECKING} if checking else {})))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    languages_with_a_profile(downstream, tmp_path, page)
    download_again(page, 1)
    _until_route(page, lambda: len(reviews) == 1)
    why = "The downloader could not be reached. Check that it is running, then try again."
    reviews[0].fulfill(status=502, body=why, content_type="text/plain")
    banner = page.get_by_role("alert").filter(has_text="Not Queued")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text(why)
    expect(page.locator("#live")).to_have_text(why)
    button = page.get_by_role("button", name="Download Again 1")
    expect(button).not_to_have_attribute("aria-busy", "true")
    assert_accessible(page)

    button.click()
    page.get_by_role("alertdialog").get_by_role("button", name="Replace").click()
    _until_route(page, lambda: len(reviews) == 2)
    reviews[1].fulfill(json=reports(1001))
    redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    expect(banner).to_have_count(0)
    expect(tick(page, 1)).to_have_count(0)
    expect(page.get_by_role("heading", name="Every File Has Its Audio")).to_have_count(0)  # queued, not replaced yet


def leave_then_return(page: Page, answer_late) -> None:
    """Leaves Languages, answers what it was waiting for, and comes back."""
    page.evaluate("location.hash = '#/downloads/upgrades'")
    expect(page.get_by_role("heading", name="Upgrades", exact=True)).to_be_visible()
    with page.expect_event("requestfinished", lambda request: request.method == "POST"):
        answer_late()
    page.evaluate("location.hash = '#/downloads/languages'")
    expect(tick(page, 1)).not_to_be_checked()


def test_leaving_while_the_review_loads_frees_download_again(downstream, tmp_path, page):
    answer(page, "languages", scan(items=LACKING))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    languages_with_a_profile(downstream, tmp_path, page)
    download_again(page, 1)
    _until_route(page, lambda: len(reviews) == 1)
    leave_then_return(page, lambda: reviews[0].fulfill(status=502, body="Too late", content_type="text/plain"))

    download_again(page, 1)
    _until_route(page, lambda: len(reviews) == 2)
    expect(page.locator("#live")).to_have_text("")  # the failure was the left screen's
    reviews[1].fulfill(json=reports(1001))
    redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert sent(downloads) == [[1001]]


def test_leaving_part_way_through_a_download_does_not_send_the_rest_twice(downstream, tmp_path, page):
    answer(page, "languages", scan(items=LACKING))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    languages_with_a_profile(downstream, tmp_path, page)
    download_again(page, 1, 3)
    _until_route(page, lambda: len(reviews) == 1)
    reviews[0].fulfill(json=reports(1001, 1003))
    redownload(page, second_source_for=1001)
    _until_route(page, lambda: len(downloads) == 1)
    leave_then_return(page, lambda: downloads[0].fulfill(json={}))  # S01E03 is not sent yet

    download_again(page, 3)
    _until_route(page, lambda: len(reviews) == 2)
    reviews[1].fulfill(json=reports(1003))
    redownload(page)
    _until_route(page, lambda: len(downloads) >= 2)
    downloads[-1].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert sent(downloads) == [[1001], [1003]]  # once, not again for the screen that was left


WATCH = "[data-go=preferred]"
PREFERRED = {**LACKING[1], "lacks": "preferred", "want": "fr"}


def click_at_once(page: Page, *buttons: str) -> None:
    """Clicks the buttons in one frame: the page is not redrawn in between."""
    page.evaluate("buttons => buttons.forEach((b) => document.querySelector(b).click())", list(buttons))


def check_again(page: Page) -> None:
    page.get_by_role("button", name="Check", exact=True).click()


@pytest.mark.parametrize("profile", [False, True], ids=["no-profile", "profile"])
def test_two_clicks_in_one_frame_download_once(downstream, tmp_path, page, profile):
    answer(page, "languages", scan(items=LACKING[:1]))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    if profile:
        languages_with_a_profile(downstream, tmp_path, page)
    else:
        open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    tick(page, 1).check()
    click_at_once(page, GO, GO)
    busy = page.get_by_role("button", name="Queuing", exact=True)
    page.get_by_role("alertdialog").get_by_role("button", name="Replace").click()
    if profile:
        _until_route(page, lambda: len(reviews) == 1)
        expect(busy).to_have_attribute("aria-busy", "true")
        page.locator(GO).click()
        expect(page.get_by_role("alertdialog")).to_have_count(0)
        reviews[0].fulfill(json=reports(1001))
        redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    expect(busy).to_have_attribute("aria-busy", "true")
    page.locator(GO).click()
    expect(page.get_by_role("alertdialog")).to_have_count(0)
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert len(reviews) == int(profile)
    assert sent(downloads) == [[1001]]


@pytest.mark.parametrize("profile", [False, True], ids=["no-profile", "profile"])
def test_two_clicks_in_one_frame_watch_once(downstream, tmp_path, page, profile):
    answer(page, "languages", scan(items=[PREFERRED]))
    waits = hold(page, "languages/wait")
    if profile:
        languages_with_a_profile(downstream, tmp_path, page)
    else:
        open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    tick(page, 2).check()
    click_at_once(page, WATCH, WATCH)
    _until_route(page, lambda: len(waits) >= 1)
    waits[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("Watching 1 episode for French")
    assert sent(waits) == [[1002]]


@pytest.mark.parametrize("profile", [False, True], ids=["no-profile", "profile"])
def test_download_again_then_watch_in_one_frame_only_downloads(downstream, tmp_path, page, profile):
    answer(page, "languages", scan(items=[LACKING[0], PREFERRED]))
    reviews, downloads = hold(page, "profiles/preview"), hold(page, "ui/download")
    waits = hold(page, "languages/wait")
    if profile:
        languages_with_a_profile(downstream, tmp_path, page)
    else:
        open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    tick(page, 1).check()
    tick(page, 2).check()
    click_at_once(page, GO, WATCH)
    busy = page.get_by_role("button", name="Queuing", exact=True)
    page.get_by_role("alertdialog").get_by_role("button", name="Replace").click()
    if profile:
        _until_route(page, lambda: len(reviews) == 1)
        reviews[0].fulfill(json=reports(1001))
        redownload(page)
    _until_route(page, lambda: len(downloads) == 1)
    expect(busy).to_have_attribute("aria-busy", "true")  # the refused click did not free it
    page.locator(WATCH).click()
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    assert sent(downloads) == [[1001]]
    assert not waits

    page.locator(WATCH).click()  # free again
    _until_route(page, lambda: len(waits) == 1)


@pytest.mark.parametrize("profile", [False, True], ids=["no-profile", "profile"])
def test_watch_then_download_again_in_one_frame_only_watches(downstream, tmp_path, page, profile):
    answer(page, "languages", scan(items=[LACKING[0], PREFERRED]))
    waits = hold(page, "languages/wait")
    if profile:
        languages_with_a_profile(downstream, tmp_path, page)
    else:
        open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    tick(page, 1).check()
    tick(page, 2).check()
    click_at_once(page, WATCH, GO)
    _until_route(page, lambda: len(waits) == 1)
    expect(page.get_by_role("alertdialog")).to_have_count(0)
    expect(page.get_by_role("button", name="Watching", exact=True)).to_have_attribute("aria-busy", "true")
    waits[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("Watching 1 episode for French")
    assert len(waits) == 1

    page.locator(GO).click()  # free again
    expect(page.get_by_role("alertdialog", name="Replace 1 Episode?")).to_be_visible()


@pytest.mark.parametrize(
    "path, clicks, checking",
    [
        ("languages/check", ["[data-check]", "[data-check]"], False),
        ("languages/stop", ["[data-stop]", "[data-stop]"], True),
        ("audio-upgrade/1004", ["[data-aq=add]", "[data-aq=whole]"], False),
    ],
    ids=["check", "stop", "answer"],
)
def test_two_clicks_in_one_frame_send_one_request(downstream, tmp_path, page, path, clicks, checking):
    answer(page, "languages", scan(items=LACKING, **({"scan": CHECKING} if checking else {})))
    asked = hold(page, path)
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    ask_audio(1004, watched=True)
    page.reload()
    expect(page.get_by_role("region", name=QUESTION)).to_be_visible()
    click_at_once(page, *clicks)
    _until_route(page, lambda: len(asked) >= 1)
    asked[0].fulfill(json={"running": True})
    expect(page.get_by_role("main").locator("[aria-busy=true]")).to_have_count(0)
    assert len(asked) == 1


@pytest.mark.parametrize("file", [5001, None], ids=["file-id", "no-file-id"])
def test_a_check_offers_an_episode_again_after_its_download_failed(downstream, tmp_path, page, file):
    hold(page, "runs/live", "GET")
    answer(page, "runs", [])
    answer(page, "languages", scan(items=[{**LACKING[0], "episodeFileId": file}, LACKING[1]]))
    answer(page, "languages/check", {"running": True}, method="POST")
    answer(page, "ui/download", {}, method="POST")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    download_again(page, 1)
    expect(page.locator("#live")).to_have_text("1 episode queued")
    expect(tick(page, 1)).to_have_count(0)

    check_again(page)  # the download has failed: nothing is going on, and the file is still listed
    expect(page.locator("#live")).to_have_text("2 episodes without their audio")
    expect(page.get_by_role("heading", name="Without an Accepted Language 2")).to_be_visible()
    expect(tick(page, 1)).to_be_visible()
    expect(tick(page, 1)).not_to_be_checked()


@pytest.mark.parametrize("step", ["queued", "downloading"])
def test_a_check_does_not_offer_an_episode_still_going(downstream, tmp_path, page, step):
    hold(page, "runs/live", "GET")
    answer(page, "runs", [])
    answer(page, "languages", scan(items=LACKING))
    answer(page, "languages/check", {"running": True}, method="POST")
    downloads = hold(page, "ui/download")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    download_again(page, 1)
    _until_route(page, lambda: len(downloads) == 1)
    answer(page, "runs", [going(1, step)])
    downloads[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")

    check_again(page)
    expect(page.locator("#live")).to_have_text("2 episodes without their audio")
    expect(page.get_by_role("heading", name="Without an Accepted Language 2")).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)

    page.evaluate("location.hash = '#/downloads/upgrades'")
    expect(page.get_by_role("heading", name="Upgrades", exact=True)).to_be_visible()
    page.evaluate("location.hash = '#/downloads/languages'")
    expect(page.get_by_role("heading", name="Without an Accepted Language 2")).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)

    answer(page, "runs", [])  # it failed
    check_again(page)
    expect(page.locator("#live")).to_have_text("3 episodes without their audio")
    expect(tick(page, 1)).to_be_visible()


def test_a_check_offers_an_episode_the_live_stream_still_lists(downstream, tmp_path, page):
    streams = hold(page, "runs/live", "GET")
    answer(page, "runs", [])
    answer(page, "languages", scan(items=LACKING[:2]))
    answer(page, "languages/check", {"running": True}, method="POST")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    tick(page, 1).check()
    answer(page, "runs", [going(1, "queued")])  # queued on another screen
    streams[-1].fulfill(body=f"data: {json.dumps([going(1, 'queued')])}\n\n", content_type="text/event-stream")
    check_again(page)
    expect(page.locator("#live")).to_have_text("1 episode without their audio")
    expect(tick(page, 1)).to_have_count(0)

    answer(page, "runs", "DownStream runs unavailable", status=503)  # it ended, and the app's own read of that failed
    _until_route(page, lambda: len(streams) == 2)
    streams[-1].fulfill(body="data: []\n\nid: 1\ndata: []\n\n", content_type="text/event-stream")
    page.wait_for_timeout(300)
    answer(page, "runs", [])
    check_again(page)
    expect(page.locator("#live")).to_have_text("2 episodes without their audio")
    expect(tick(page, 1)).to_be_visible()
    expect(tick(page, 1)).not_to_be_checked()


@pytest.mark.parametrize("answered", [True, False], ids=["refused", "unanswered"])
@pytest.mark.parametrize("running", [False, True], ids=["at-once", "polled"])
def test_a_check_shows_what_it_found_when_the_queue_cannot_be_read(downstream, tmp_path, page, running, answered):
    hold(page, "runs/live", "GET")
    answer(page, "runs", [])
    answer(page, "languages", scan(items=LACKING[:2]))
    answer(page, "languages/check", {"running": True}, method="POST")
    answer(page, "ui/download", {}, method="POST")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    download_again(page, 1)
    expect(tick(page, 1)).to_have_count(0)

    if answered:
        answer(page, "runs", "DownStream runs unavailable", status=503)
    else:
        page.route(re.compile(r"/api/runs\?live=1$"), lambda route: None)
    if running:
        answer(page, "languages", scan(items=LACKING[:2], scan=CHECKING))
        check_again(page)
        expect(on_screen(page, "Checking Harbor Lights")).to_be_visible()
    answer(page, "languages", scan(items=LACKING))
    if not running:
        check_again(page)
    expect(page.locator("#live")).to_have_text("2 episodes without their audio", timeout=10_000)
    expect(page.get_by_role("main").locator("[aria-busy=true]")).to_have_count(0)
    expect(tick(page, 3)).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)  # it may still be going
    expect(page.get_by_role("main").get_by_role("alert")).to_have_count(0)


def test_a_poll_answered_while_stop_reads_the_queue_does_not_offer_a_queued_episode(downstream, tmp_path, page):
    hold(page, "runs/live", "GET")
    runs: list[Route] = []
    page.route(re.compile(r"/api/runs\?live=1$"), lambda route: runs.append(route))
    polls = hold(page, "languages", "GET")
    answer(page, "ui/download", {}, method="POST")
    answer(page, "languages/stop", {"stopped": True}, method="POST")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    _until_route(page, lambda: len(polls) == 1 and len(runs) == 1)
    runs[0].fulfill(json=[])
    polls[0].fulfill(json=scan(items=LACKING[:2], scan=CHECKING))
    download_again(page, 1)
    expect(page.locator("#live")).to_have_text("1 episode queued")
    _until_route(page, lambda: len(polls) == 2)
    page.locator("[data-stop]").click()
    _until_route(page, lambda: len(polls) == 3)
    polls[2].fulfill(json=scan(items=LACKING[:2], stopped=True))
    _until_route(page, lambda: len(runs) == 2)

    polls[1].fulfill(json=scan(items=LACKING[:2]))  # sent before Stop
    page.wait_for_timeout(300)
    expect(tick(page, 1)).to_have_count(0)
    runs[1].fulfill(json=[going(1, "queued")])
    expect(page.locator("#live")).to_have_text("Check stopped")
    expect(tick(page, 2)).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)


def test_languages_open_when_the_queue_cannot_be_read(downstream, tmp_path, page):
    hold(page, "runs/live", "GET")
    answer(page, "runs", "DownStream runs unavailable", status=503)
    answer(page, "languages", scan(items=LACKING))
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    expect(page.get_by_role("heading", name="Without an Accepted Language 3")).to_be_visible()
    expect(tick(page, 1)).to_be_visible()
    expect(page.get_by_role("main").get_by_role("alert")).to_have_count(0)


def test_a_queue_read_answered_after_a_newer_one_does_not_offer_a_queued_episode(downstream, tmp_path, page):
    hold(page, "runs/live", "GET")
    runs: list[Route] = []
    page.route(re.compile(r"/api/runs\?live=1$"), lambda route: runs.append(route))
    polls = hold(page, "languages", "GET")
    answer(page, "languages/stop", {"stopped": True}, method="POST")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    _until_route(page, lambda: len(polls) == 1 and len(runs) == 1)
    runs[0].fulfill(json=[])
    polls[0].fulfill(json=scan(items=LACKING[:2], scan=CHECKING))
    _until_route(page, lambda: len(polls) == 2)
    polls[1].fulfill(json=scan(items=LACKING[:2]))
    _until_route(page, lambda: len(runs) == 2)

    page.locator("[data-stop]").click()  # while the first queue read waits
    _until_route(page, lambda: len(polls) == 3)
    polls[2].fulfill(json=scan(items=LACKING[:2], stopped=True))
    _until_route(page, lambda: len(runs) == 3)
    runs[2].fulfill(json=[going(1, "queued")])  # queued on another screen
    expect(page.locator("#live")).to_have_text("Check stopped")
    expect(tick(page, 1)).to_have_count(0)

    runs[1].fulfill(json=[])
    page.wait_for_timeout(300)
    expect(page.locator("#live")).to_have_text("Check stopped")  # not what the older check found
    expect(tick(page, 2)).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)


@pytest.mark.parametrize("queued", ["before-it-is-answered", "with-it"])
def test_an_episode_queued_while_a_check_reads_the_queue_stays_hidden(downstream, tmp_path, page, queued):
    hold(page, "runs/live", "GET")
    runs: list[Route] = []
    page.route(re.compile(r"/api/runs\?live=1$"), lambda route: runs.append(route))
    polls, downloads = hold(page, "languages", "GET"), hold(page, "ui/download")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    _until_route(page, lambda: len(polls) == 1 and len(runs) == 1)
    runs[0].fulfill(json=[])
    polls[0].fulfill(json=scan(items=LACKING[:2], scan=CHECKING))
    _until_route(page, lambda: len(polls) == 2)

    polls[1].fulfill(json=scan(items=LACKING[:2]))
    _until_route(page, lambda: len(runs) == 2)
    download_again(page, 1)
    _until_route(page, lambda: len(downloads) == 1)
    downloads[0].fulfill(json={})
    if queued == "before-it-is-answered":
        expect(page.locator("#live")).to_have_text("1 episode queued")
    runs[1].fulfill(json=[])

    expect(page.locator("#live")).to_have_text("1 episode without their audio")
    expect(tick(page, 2)).to_be_visible()
    expect(tick(page, 1)).to_have_count(0)


@pytest.mark.parametrize("checked", [CHECKED, None], ids=["checked", "no-date"])
def test_everything_queued_is_said(downstream, tmp_path, screen, checked):
    hold(screen, "runs/live", "GET")
    answer(screen, "runs", [])
    answer(screen, "languages", scan(items=LACKING[:2], checked=checked))
    answer(screen, "ui/download", {}, method="POST")
    open_at(downstream, tmp_path, screen, "downloads/languages", **AUDIO)
    download_again(screen, 1, 2)
    expect(screen.get_by_role("heading", name="2 Episodes Queued", exact=True)).to_be_visible()
    expect(screen.get_by_role("heading", name="Not Checked Yet")).to_have_count(0)
    expect(screen.get_by_role("heading", name="Every File Has Its Audio")).to_have_count(0)
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_a_check_that_lists_only_queued_episodes_says_so(downstream, tmp_path, page):
    hold(page, "runs/live", "GET")
    answer(page, "runs", [going(1, "queued")])  # queued on another screen
    answer(page, "languages", scan(items=LACKING[:1]))
    answer(page, "languages/check", {"running": True}, method="POST")
    open_at(downstream, tmp_path, page, "downloads/languages", **AUDIO)
    queued = page.get_by_role("heading", name="1 Episode Queued", exact=True)
    expect(queued).to_be_visible()
    check_again(page)
    expect(page.locator("#live")).to_have_text("1 episode queued")
    expect(queued).to_be_visible()
