"""Pytest plugin to record per-nodeid dispositions and per-suite counts to JSON."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

_OUT_ENV = "DOWNSTREAM_BASELINE_OUT"


def _suite_for(nodeid: str) -> str:
    if nodeid.startswith("unshacklarr/tests/beta/"):
        return "unshacklarr_beta"
    if nodeid.startswith("unshacklarr/"):
        return "unshacklarr"
    if nodeid.startswith("unshackle/"):
        return "unshackle"
    if nodeid.startswith("molt/"):
        return "molt"
    return "other"


def _empty_bucket() -> dict[str, int]:
    return {
        "collected": 0,
        "selected": 0,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
        "error": 0,
        "deselected": 0,
        "missing": 0,
    }


class _BaselineRecorder:
    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        self.selected: set[str] = set()
        self.deselected: set[str] = set()
        self.outcomes: dict[str, str] = {}

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        self.selected = {item.nodeid for item in items}

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        for item in items:
            self.deselected.add(item.nodeid)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        nodeid = report.nodeid
        self.selected.add(nodeid)
        if report.when == "setup":
            if report.failed:
                self.outcomes[nodeid] = "error"
            elif report.skipped:
                self.outcomes[nodeid] = "xfailed" if hasattr(report, "wasxfail") else "skipped"
        elif report.when == "call":
            if report.failed:
                self.outcomes[nodeid] = "failed"
            elif report.skipped:
                self.outcomes[nodeid] = "xfailed" if hasattr(report, "wasxfail") else "skipped"
            elif hasattr(report, "wasxfail"):
                self.outcomes[nodeid] = "xpassed"
            else:
                self.outcomes[nodeid] = "passed"
        elif report.when == "teardown" and report.failed:
            self.outcomes[nodeid] = "error"

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        del error
        workeroutput = getattr(node, "workeroutput", None)
        if isinstance(workeroutput, dict):
            self.selected.update(workeroutput.get("selected", ()))
            self.deselected.update(workeroutput.get("deselected", ()))

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        # Under pytest-xdist, send worker collection sets back to controller; only controller writes JSON.
        if hasattr(session.config, "workerinput"):
            session.config.workeroutput["selected"] = sorted(self.selected)
            session.config.workeroutput["deselected"] = sorted(self.deselected)
            return

        selected = self.selected - self.deselected
        missing = sorted(selected - set(self.outcomes))
        suites: dict[str, dict[str, int]] = {}
        for nodeid, status in sorted(self.outcomes.items()):
            bucket = suites.setdefault(_suite_for(nodeid), _empty_bucket())
            bucket["collected"] += 1
            bucket["selected"] += 1
            bucket[status] = bucket.get(status, 0) + 1
        for nodeid in missing:
            bucket = suites.setdefault(_suite_for(nodeid), _empty_bucket())
            bucket["collected"] += 1
            bucket["selected"] += 1
            bucket["missing"] += 1
        for nodeid in sorted(self.deselected):
            bucket = suites.setdefault(_suite_for(nodeid), _empty_bucket())
            bucket["collected"] += 1
            bucket["deselected"] += 1

        payload: dict[str, Any] = {
            "suites": suites,
            "totals": {
                "collected": len(selected) + len(self.deselected),
                "selected": len(selected),
                "deselected": len(self.deselected),
                "passed": sum(1 for v in self.outcomes.values() if v == "passed"),
                "failed": sum(1 for v in self.outcomes.values() if v == "failed"),
                "skipped": sum(1 for v in self.outcomes.values() if v == "skipped"),
                "xfailed": sum(1 for v in self.outcomes.values() if v == "xfailed"),
                "xpassed": sum(1 for v in self.outcomes.values() if v == "xpassed"),
                "error": sum(1 for v in self.outcomes.values() if v == "error"),
                "missing": len(missing),
            },
            "outcomes": dict(sorted(self.outcomes.items())),
            "deselected": sorted(self.deselected),
            "missing": missing,
        }
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")


def pytest_configure(config: pytest.Config) -> None:
    out = os.environ.get(_OUT_ENV)
    if out:
        config.pluginmanager.register(_BaselineRecorder(Path(out)), name="downstream_baseline_recorder")
