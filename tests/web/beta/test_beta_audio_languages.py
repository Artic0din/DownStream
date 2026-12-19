"""Audio and Languages (#459), each at 390px and 1280px: the core path against the fakes, then each state the design
draws, some of the server's answers replaced to reach what the fakes do not give (a refusal, a check running)."""

import json
import re

from playwright.sync_api import Page, expect

from beta_harness import (
    AUDIO,
    SETTLED,
    ask_audio,
    assert_accessible,
    configured,
    jobs_for,
    on_screen,
    wait_until,
)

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
