import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def test_the_demo_records_every_answer_it_plays_back(tmp_path):
    out = tmp_path / "data.json"
    subprocess.run(
        [sys.executable, str(ROOT / "demo" / "record.py"), str(out)],
        check=True,
        capture_output=True,
        cwd=ROOT,
    )
    data = json.loads(out.read_text())
    for route in (
        "/api/state",
        "/api/schedule",
        "/api/calendar",
        "/api/runs",
        "/api/cdm",
        "/api/cookies",
        "/api/inbox",
        "/api/status?full=1",
    ):
        assert route in data["routes"], route
    assert data["live"] and data["logs"]
    # every sign-in shown is on a service the demo has, so no row is invented and Retry is offered
    state = data["routes"]["/api/state"]
    assert state["authentication_setups"]
    assert all(
        setup["service"] in state["authentication_methods"] and not setup["backend"]
        for setup in state["authentication_setups"]
    )
    assert (
        "/var/" not in out.read_text() and "/tmp/" not in out.read_text()
    )  # no path of the machine it was recorded on
    subprocess.run(["node", "--check", str(ROOT / "demo" / "demo.js")], check=True)


def test_the_tour_card_takes_the_themes_colours_not_a_fixed_dark_one():
    """A fixed navy top left its light-theme heading and subtitle near-invisible."""
    js = (ROOT / "demo" / "demo.js").read_text()
    card = js[js.index("#tour-card {") :]
    card = card[: card.index("}")]
    assert (
        "background: var(--panel);" in card and "border: 1px solid var(--line);" in card
    )
    assert not re.search(r"#[0-9a-f]{6}", card, re.I), card


# demo.js in node, the page's globals stubbed: what its fetch answers for one request
DEMO_FETCH = r"""
const fs = require("fs"), vm = require("vm");
const [js, recorded, path, body] = process.argv.slice(1);
const anything = new Proxy(function () {}, { get: (t, k) => k === Symbol.toPrimitive ? () => "" : anything, apply: () => anything });
const store = () => ({ getItem: (k) => k === "downstream-demo" ? JSON.stringify({ configured: true, logged: true }) : null, setItem() {} });  // set up, signed in
class XMLHttpRequest { open() {} setRequestHeader() {} send() { this.responseText = fs.readFileSync(recorded, "utf8"); } }
const window = { fetch: async () => { throw new Error("not the demo's"); }, WebSocket: class {} };
const ctx = vm.createContext({ window, document: anything, navigator: {}, location: { href: "http://demo/" }, localStorage: store(),
  sessionStorage: store(), addEventListener() {}, XMLHttpRequest, URL, Response, TextEncoder, structuredClone, setTimeout, setInterval, clearInterval, console, Intl });
vm.runInContext(fs.readFileSync(js, "utf8"), ctx);
window.fetch(path, { method: "POST", body }).then(async (r) => { console.log(JSON.stringify({ status: r.status, text: await r.text() })); process.exit(); });  // its download timers never stop
"""


def test_test_this_series_gets_the_recorded_answer(tmp_path):
    """Test this series sends savedTvdbId, not tvdbId: the demo refused it for every series (#564)."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    recorded = tmp_path / "data.json"
    subprocess.run(
        [sys.executable, str(ROOT / "demo" / "record.py"), str(recorded)],
        check=True,
        capture_output=True,
        cwd=ROOT,
    )
    routes = json.loads(recorded.read_text())["routes"]
    probes = [k for k in routes if k.startswith("POST /api/probe ")]
    key = probes[
        -1
    ]  # not the first, whose answer a demo ignoring the series would also give
    assert routes[key] != routes[probes[0]]
    tvdb = key.split()[-1]
    body = json.dumps(
        {"show": {}, "seriesId": 1, "savedTvdbId": int(tvdb), "title": "x"}
    )
    out = subprocess.run(
        [
            "node",
            "-e",
            DEMO_FETCH,
            "--",
            str(ROOT / "demo" / "demo.js"),
            str(recorded),
            "/api/probe",
            body,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    answer = json.loads(out.stdout)
    assert answer["status"] == 200, answer["text"]
    assert {**json.loads(answer["text"]), "checked": None} == {
        **routes[key],
        "checked": None,
    }
