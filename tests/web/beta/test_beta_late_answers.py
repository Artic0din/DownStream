"""An answer that arrives after its screen was left draws nothing and says nothing (LATE in app.js, #513).

One case for each view of each route in app.js's ROUTES, read from the file: a route added there, or a view added to
its optional part, is a case here. Every request the screen makes on opening is held, the page leaves for another
screen, then they are answered: each as the server answers it, and again each as a failure (a 500).
"""

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

import downstream.web
from beta_harness import FAILED_RUN, PASSWORD, configured, on_screen, seed_downloads

APP = Path(downstream.web.__file__).parent / "static" / "js" / "app.js"
# a param's value where the route takes more than a plain word: Harbor Lights, managed in configured(); the failed run
# seed_downloads() leaves; the first built-in ladder; a built-in profile preset
PARAMS = {
    "tvdb": "900001",
    "tmdb": "700001",
    "run": FAILED_RUN,
    "ladder": "0",
    "preset": "1080p%20Quality%20HDR",
    "query": "signin=DSNP&return=%23%2Fseries",
}
ELSEWHERE = [
    "#/downloads/stats",
    "#/settings",
]  # where the page goes: the first of another module, drawn once
BLOCK = APP.read_text().split("const ROUTES = [", 1)[1].split("\n];", 1)[0]
ROUTES = re.findall(r"^\s*\[/(.+)/, '[^']+', '([^']+)'", BLOCK, re.M)  # (its JS pattern, its module)


def matches(pattern: str, hash: str) -> bool:
    return bool(re.fullmatch(pattern.replace("(?<", "(?P<"), hash))  # a JS named group, as Python names it


def closing(rx: str, i: int) -> int:
    """Where the group opened at rx[i] closes."""
    depth = 0
    while True:
        depth += {"(": 1, ")": -1}.get(rx[i], 0)
        if depth == 0:
            return i
        i += 2 if rx[i] == "\\" else 1


def views(rx: str, name: str | None = None) -> list[str]:
    """Each hash a route's pattern reads as: each alternative of a group, an optional group left out and put in, and in
    the param `name`, an alternative that is not a plain word (letters, digits, - and _) given its PARAMS value."""
    alts, depth, last, i = [], 0, 0, 0
    while i < len(rx):
        if rx[i] == "|" and not depth:
            alts.append(rx[last:i])
            last = i + 1
        depth += {"(": 1, ")": -1}.get(rx[i], 0)
        i += 2 if rx[i] == "\\" else 1
    hashes = []
    for alt in [*alts, rx[last:]]:
        if name and not re.fullmatch(r"[\w-]+", alt):
            hashes.append(PARAMS[name])
            continue
        heads, i = [""], 0
        while i < len(alt):
            if alt[i] == "(":
                end = closing(alt, i)
                group = re.match(r"\(\?(?:<(\w+)>|:)", alt[i:])
                parts, i = views(alt[i + group.end() : end], group[1]), end + 1
                if alt[i : i + 1] == "?":
                    parts, i = ["", *parts], i + 1
            else:
                parts, i = (
                    [alt[i + 1] if alt[i] == "\\" else alt[i]],
                    i + (2 if alt[i] == "\\" else 1),
                )
            heads = [h + p for h in heads for p in parts]
        hashes += heads
    return hashes


def every(pattern: str) -> list[str]:
    hashes = views(pattern.strip("^$"))
    for hash in hashes:
        assert matches(pattern, hash), f"{hash} does not match its route {pattern}"
    return hashes


CASES = [
    pytest.param(hash, file, answer, id=f"{hash.replace(FAILED_RUN, '<run>')}-{answer}")  # an id that stays
    for pattern, file in ROUTES
    for hash in every(pattern)
    for answer in ("answered", "failed")
]

# What the page has asked and been answered (its body read, or no answer at all), and its timers of 100 ms or less still
# to run (say waits 50 ms): the test waits on these, not on a guess at how long a screen takes
NET = """(() => {
  const net = window.net = { asked: 0, done: 0, soon: new Set() }, fetch = window.fetch, set = window.setTimeout, clear = window.clearTimeout;
  window.fetch = (...args) => {
    net.asked++;
    return fetch(...args).then(r => {
      const text = r.text.bind(r);
      r.text = () => text().finally(() => net.done++);
      return r;
    }, e => { net.done++; throw e; });
  };
  window.setTimeout = (fn, ms, ...args) => {
    const id = set(() => { net.soon.delete(id); fn(...args); }, ms);
    if (!(ms > 100)) net.soon.add(id);
    return id;
  };
  window.clearTimeout = id => { net.soon.delete(id); clear(id); };
})()"""
FRAMES = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(net.soon.size ? -1 : net.asked))))"
IDLE = (
    "() => net.done === net.asked && !net.soon.size"  # polled each frame: what an answer led to has run by the next one
)


def test_every_route_is_read():
    assert len(ROUTES) == len(
        re.findall(r"^\s*\[", BLOCK, re.M)
    )  # a route written another way would be left out without a case


def test_every_view_of_a_route_is_a_case():
    hashes = [hash for pattern, _ in ROUTES for hash in every(pattern)]
    assert {
        "#/series/900001/episodes",
        "#/series/900001/setup",
        "#/downloads/waiting",
        f"#/downloads/log/{FAILED_RUN}",
        "#/settings/quality/new",
        "#/settings/quality/0",
        "#/settings/downloader/yaml",
    } < set(hashes)  # #547's views


def go(page: Page, hash: str) -> None:
    page.evaluate("hash => { location.hash = hash; }", hash)


def until(page: Page, check) -> None:
    """Playwright hands a request to its route only while the test waits on the page."""
    for _ in range(100):
        if check():
            return
        page.wait_for_timeout(50)
    raise AssertionError("still not true after 5 s")


def seen(page: Page) -> dict:
    """What a late answer must leave as it is: the screen now shown, the place, what is said, focus, an open sheet, and
    the left screen's own root, which nothing is drawn into once it is gone."""
    return page.evaluate("""() => ({ main: document.querySelector('main').innerHTML, live: document.getElementById('live').textContent,
        hash: location.hash, title: document.title, open: document.querySelectorAll('dialog[open]').length,
        focus: document.activeElement?.outerHTML.slice(0, 200), left: window.leftRoot.innerHTML })""")


def settled(page: Page) -> str:
    """The screen drawn whole: no row still loading, and the same twice in a row."""
    last = None

    def same() -> bool:
        nonlocal last
        now = page.evaluate("() => document.querySelector('main:not(:has(.sk))')?.innerHTML ?? null")
        done, last = now is not None and now == last, now
        return done

    until(page, same)
    return last


@pytest.mark.parametrize(("hash", "module", "answer"), CASES)
def test_an_answer_after_the_screen_was_left_draws_and_says_nothing(downstream, tmp_path, page, hash, module, answer):
    elsewhere = next(h for h in ELSEWHERE if next(f for p, f in ROUTES if matches(p, h)) != module)
    if FAILED_RUN in hash:  # a run's log: the run is kept
        seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.set_viewport_size(
        {"width": 390 if FAILED_RUN in hash else 1280, "height": 800}
    )  # a run's log is a screen of its own on a phone
    page.add_init_script(NET)
    page.goto(f"{server.url}/{elsewhere}")
    settled(page)

    held, holding = [], [True]
    page.route(
        re.compile(r"/api/(?!runs/live$)"),
        lambda route: held.append(route) if holding[0] else route.fallback(),
    )
    keep, drawn = (
        "() => { window.leftRoot = document.querySelector('main'); }",
        "() => document.querySelector('main') !== window.leftRoot",
    )
    page.evaluate(keep)
    base = page.evaluate("() => net.asked")
    go(page, hash)
    page.wait_for_function(drawn)  # a new root: the screen asked for, not the one before it

    def opened() -> bool:  # every request the screen asks on opening is held, and two frames on it asks no more
        asked = page.evaluate(FRAMES)
        return asked - base == len(held) and page.evaluate(FRAMES) == asked

    until(page, opened)
    password = page.locator("dialog[open] [name=password]")
    if password.count():  # a view that opens on the password (downstream.yaml): given, what it then asks is held
        password.fill(PASSWORD)
        password.press("Enter")
        until(page, opened)
    # /api/counts is the shell's, asked on every view: a screen that asks nothing of its own has no late answer to test
    assert any(not r.request.url.endswith("/api/counts") for r in held), f"{hash} asked nothing of its own on opening"
    page.evaluate(keep)  # the screen to be left: nothing may be drawn into its root once it is gone
    holding[0] = False

    go(page, elsewhere)  # left before any answer
    page.wait_for_function(drawn)
    settled(page)
    before = seen(page)
    for route in held:
        route.continue_() if answer == "answered" else route.fulfill(
            status=500, content_type="text/plain", body="Late failure"
        )
    page.wait_for_function(
        IDLE
    )  # the answers in, what they led to asked and answered too, and anything said after them
    after = seen(page)
    assert after == before
    assert after["live"] == ""


def gone(route) -> None:
    """/api/state answered as the server answers it, less the series PARAMS names: it has left Sonarr (#587)."""
    body = route.fetch().json()
    route.fulfill(
        json={
            **body,
            "series": [s for s in body["series"] if s["tvdbId"] != int(PARAMS["tvdb"])],
        }
    )


def test_a_series_gone_from_sonarr_says_so_on_its_own_screen(downstream, tmp_path, page):
    """Still on the series when the answer no longer lists it: the late-answer guard leaves the not-found state drawn (#587)."""
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.route(re.compile(r"/api/state$"), gone)
    page.goto(f"{server.url}/#/series/{PARAMS['tvdb']}")
    expect(on_screen(page, "Can’t Find This Series")).to_be_visible()


@pytest.mark.parametrize(
    ("hash", "answer"),
    [
        ("#/series", "failed"),
        ("#/series/900001", "failed"),
        ("#/series/900001", "gone"),
    ],
)
def test_a_late_answer_while_the_next_screen_loads_draws_nothing(downstream, tmp_path, page, hash, answer):
    """Left for a screen whose module is still loading, the old root still shows: a failure then is not drawn in it (#545, #546),
    nor a series that left Sonarr meanwhile (#587)."""
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.add_init_script(NET)
    state, module = [], []
    from beta_harness import vite_asset

    page.route(re.compile(r"/api/state$"), lambda route: state.append(route))
    page.route(f"**{vite_asset('stats.js')}", lambda route: module.append(route))
    page.goto(f"{server.url}/{hash}")
    until(page, lambda: len(state) > 0)
    go(page, "#/downloads/stats")
    until(page, lambda: len(module) > 0)
    page.evaluate("() => { window.leftRoot = document.querySelector('main'); }")
    before = seen(page)
    for route in state:
        route.fulfill(status=500, content_type="text/plain", body="Late failure") if answer == "failed" else gone(route)
    page.wait_for_function(IDLE)
    assert seen(page) == before
    module[0].continue_()
    expect(page.get_by_role("heading", name="Stats")).to_be_visible()
