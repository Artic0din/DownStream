"""An answer that arrives after its screen was left draws nothing and says nothing (LATE in app.js, #513).

One case for each route in app.js's ROUTES, read from the file: a route added there is a case here. Every request
the screen makes on opening is held, the page leaves for another screen, then they are answered: each as the server
answers it, and again each as a failure (a 500).
"""
import re
from pathlib import Path

import pytest
from playwright.sync_api import Page

import unshacklarr
from beta_harness import configured

APP = Path(unshacklarr.__file__).parent / "static" / "js" / "app.js"
PARAMS = {"tvdb": "900001"}  # a required param's value: Harbor Lights, managed in configured()
ELSEWHERE = ["#/downloads/stats", "#/settings"]  # where the page goes: the first of another module, drawn once
BLOCK = APP.read_text().split("const ROUTES = [", 1)[1].split("\n];", 1)[0]
ROUTES = re.findall(r"^\s*\[/(.+)/, '[^']+', '([^']+)'", BLOCK, re.M)  # (its JS pattern, its module)


def matches(pattern: str, hash: str) -> bool:
    return bool(re.fullmatch(pattern.replace("(?<", "(?P<"), hash))  # a JS named group, as Python names it


def sample(pattern: str) -> str:
    """The route's plainest hash: its optional parts left out, a required param given its PARAMS value."""
    hash = re.sub(r"\(\?:(?:[^()\\]|\\.|\((?:[^()\\]|\\.)*\))*\)\?", "", pattern.strip("^$"))
    hash = re.sub(r"\(\?<(\w+)>(?:[^()\\]|\\.)*\)", lambda m: PARAMS[m[1]], hash)
    hash = re.sub(r"\\(.)", r"\1", hash)
    assert matches(pattern, hash), f"{hash} does not match its route {pattern}"
    return hash


XFAIL = {("#/series", "failed"): "#545", ("#/series/900001", "failed"): "#546"}  # (hash, answer): the issue that fixes it
CASES = [pytest.param(sample(pattern), file, answer, id=f"{sample(pattern)}-{answer}",
                      marks=[pytest.mark.xfail(strict=True, reason=XFAIL[sample(pattern), answer])] if (sample(pattern), answer) in XFAIL else [])
         for pattern, file in ROUTES for answer in ("answered", "failed")]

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
IDLE = "() => net.done === net.asked && !net.soon.size"  # polled each frame: what an answer led to has run by the next one


def test_every_route_is_read():
    assert len(ROUTES) == len(re.findall(r"^\s*\[", BLOCK, re.M))  # a route written another way would be left out without a case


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
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.add_init_script(NET)
    page.goto(f"{server.url}/{elsewhere}")
    settled(page)

    held, holding = [], [True]
    page.route(re.compile(r"/api/(?!runs/live$)"), lambda route: held.append(route) if holding[0] else route.fallback())
    keep, drawn = "() => { window.leftRoot = document.querySelector('main'); }", "() => document.querySelector('main') !== window.leftRoot"
    page.evaluate(keep)
    base = page.evaluate("() => net.asked")
    go(page, hash)
    page.wait_for_function(drawn)  # a new root: the screen asked for, not the one before it

    def opened() -> bool:  # every request the screen asks on opening is held, and two frames on it asks no more
        asked = page.evaluate(FRAMES)
        return asked - base == len(held) and page.evaluate(FRAMES) == asked
    until(page, opened)
    page.evaluate(keep)  # the screen to be left: nothing may be drawn into its root once it is gone
    holding[0] = False

    go(page, elsewhere)  # left before any answer
    page.wait_for_function(drawn)
    settled(page)
    before = seen(page)
    for route in held:  # none held: a screen that asks nothing has nothing to answer late
        route.continue_() if answer == "answered" else route.fulfill(status=500, content_type="text/plain", body="Late failure")
    page.wait_for_function(IDLE)  # the answers in, what they led to asked and answered too, and anything said after them
    after = seen(page)
    assert after == before
    assert after["live"] == ""
