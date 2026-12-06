"""The header's lights show the server's last check as soon as the page opens, not after the slow loads."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).parents[1] / "unshacklarr" / "static" / "js"

PAINT = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const fn = src.match(/function paintLights\b[\s\S]*?\n}\n/)[0];
const light = () => ({ dataset: {}, title: "", dot: { className: "" }, small: { textContent: "" },
  querySelector(sel) { return sel === ".dot" ? this.dot : this.small; } });
const lights = { unshackle: light(), sonarr: light() };
const ctx = {
  document: { querySelector: (sel) => lights[sel.match(/data-health=(\w+)/)[1]] },
  trWith: (t, ...fill) => t.replace(/\{(\d+)\}/g, (_, i) => fill[i]),
};
vm.createContext(ctx);
vm.runInContext(fn, ctx);
ctx.paintLights(JSON.parse(process.argv[2]));
console.log(JSON.stringify(Object.fromEntries(Object.entries(lights).map(([k, l]) => [k, [l.dataset.state, l.dot.className, l.small.textContent, l.ariaLabel, l.title]]))));
"""

SONARR_STATE = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const fn = src.match(/function renderSonarrState\b[\s\S]*?\n}\n/)[0];
const node = () => ({ textContent: "", className: "", hidden: false, href: "" });
const box = { ...node(), b: node(), small: node(), querySelector(sel) { return this[sel]; } };
const nodes = { "#sx-state": box, "#sx-where": node(), "#sx-open": node() };
const ctx = { $: (sel) => nodes[sel], S: { config: { settings: { sonarr_url: "http://sonarr:8989" } } }, sonarrWeb: () => "" };
vm.createContext(ctx);
vm.runInContext(fn, ctx);
console.log(JSON.stringify(JSON.parse(process.argv[2]).map(([st, tested]) => {
  ctx.renderSonarrState(st, tested);
  return [box.className, box.b.textContent, box.small.textContent];
})));
"""


def paint(script: str, js: str, given) -> dict | list:
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    out = subprocess.run(
        ["node", "-e", script, "--", str(JS / js), json.dumps(given)],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_lights_paint_from_a_status_answer():
    shown = paint(
        PAINT,
        "schedule.js",
        {
            "unshackle": {"ok": True, "version": "6.1"},
            "sonarr": {"ok": False, "error": "Sonarr is unreachable"},
        },
    )
    # the name says the state: a phone shows only the dot
    assert shown == {
        "unshackle": [
            "ok",
            "dot ok",
            "",
            "Unshackle: running",
            "Unshackle 6.1 is running",
        ],
        "sonarr": [
            "down",
            "dot down",
            "Unreachable",
            "Sonarr: unreachable",
            "Sonarr is unreachable",
        ],
    }


def test_a_sonarr_that_answered_with_an_error_is_failing_not_unreachable():
    refused = "Sonarr refused the API key. Copy it again from Sonarr's Settings › General, then try again."
    shown = paint(
        PAINT,
        "schedule.js",
        {
            "unshackle": {"ok": False, "error": "unshackle serve is unreachable"},
            "sonarr": {"ok": False, "answered": True, "error": refused},
        },
    )
    # still down, as the layout knows it; only the words change, and only for an answer
    assert shown == {
        "unshackle": [
            "down",
            "dot down",
            "Unreachable",
            "Unshackle: unreachable",
            "unshackle serve is unreachable",
        ],
        "sonarr": ["down", "dot down", "Failing", "Sonarr: failing", refused],
    }

    if shutil.which("node"):
        translated = subprocess.run(
            [
                "node",
                "-e",
                r"""
const fs = require("fs"), vm = require("vm");
const core = fs.readFileSync(process.argv[1], "utf8");
const schedule = fs.readFileSync(process.argv[2], "utf8");
const fr = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const light = () => ({ dataset: {}, title: "", dot: { className: "" }, small: { textContent: "" },
  querySelector(sel) { return sel === ".dot" ? this.dot : this.small; } });
const lights = { unshackle: light(), sonarr: light() };
const ctx = {
  document: { querySelector: (sel) => lights[sel.match(/data-health=(\w+)/)[1]] },
  STRINGS: fr,
  tr: (s) => fr[s] ?? s,
};
vm.createContext(ctx);
vm.runInContext(core.match(/^const trWith = .*$/m)[0] + "\n" + schedule.match(/function paintLights\b[\s\S]*?\n}\n/)[0], ctx);
ctx.paintLights({ unshackle: { ok: false }, sonarr: { ok: false, answered: true, error: "err" } });
console.log(JSON.stringify([lights.sonarr.ariaLabel, lights.unshackle.ariaLabel]));
""",
                "--",
                str(JS / "core.js"),
                str(JS / "schedule.js"),
                str(JS.parent / "i18n" / "fr.json"),
            ],
            capture_output=True,
            text=True,
        )
        assert translated.returncode == 0, translated.stderr
        assert json.loads(translated.stdout) == [
            "Sonarr : en échec",
            "Unshackle : injoignable",
        ]


def test_the_sonarr_settings_state_does_not_call_an_answer_unreachable():
    refused = "Sonarr refused the API key. Copy it again from Sonarr's Settings › General, then try again."
    unreachable = "Can't reach Sonarr. Check its address and API key, and that Sonarr is running, then try again. (Connection refused)"
    shown = paint(
        SONARR_STATE,
        "settings-services.js",
        [
            [
                {"ok": False, "answered": True, "error": refused},
                False,
            ],  # the health check
            [
                {"ok": False, "error": refused},
                True,
            ],  # a test: the page only has its message
            [{"ok": False, "answered": False, "error": unreachable}, False],
        ],
    )
    # the line below says which: refused, or not reached
    assert shown == [
        ["sx-state down", "Not connected", refused],
        ["sx-state down", "Not connected", refused],
        ["sx-state down", "Not connected", unreachable],
    ]


def test_page_asks_the_cached_lights_before_waiting_for_its_state():
    boot = (JS / "setup.js").read_text(encoding="utf8")
    logged_in = boot.index("if (!session.logged_in) return showLogin();")
    lights = re.search(
        r'api\("/api/status"\)\.then\(\(h\) => \{ if \(!\$\("\[data-health=unshackle\]"\)\.dataset\.state\) paintLights\(h\)',
        boot,
    )
    assert lights, (
        "the page never asks the plain, cached /api/status, or paints it over a newer answer"
    )
    assert logged_in < lights.start() < boot.index("await stateAsked")


def test_cached_lights_never_paint_over_a_newer_answer():
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = r"""
const fs = require("fs"), vm = require("vm");
const boot = fs.readFileSync(process.argv[1], "utf8");
const then = boot.match(/api\("\/api\/status"\)\.then\((\(h\) => \{[^\n]*?\}),/)[1];
const painted = [], light = { dataset: {} };
const ctx = { $: () => light, paintLights: (h) => painted.push(h.from) };
vm.createContext(ctx);
const onCached = vm.runInContext(then, ctx);
onCached({ from: "cached-first" });
light.dataset.state = "down";  // the live check painted meanwhile
onCached({ from: "cached-late" });
console.log(JSON.stringify(painted));
"""
    out = subprocess.run(
        ["node", "-e", script, "--", str(JS / "setup.js")],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ["cached-first"]
