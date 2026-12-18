"""Offline coverage contract for #527. No application startup or browser required."""

import ast
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

import pytest

from tools.ci.benchmark_inventory import inventory

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "frontend/src"
BETA = ROOT / "tests/web/beta"


@pytest.fixture(scope="module")
def manifest():
    return inventory()


def test_cli_matches_the_importable_inventory(manifest):
    command = [sys.executable, str(ROOT / "tools/ci/benchmark_inventory.py")]
    printed = json.loads(subprocess.check_output(command, cwd=ROOT))
    assert manifest["version"] == 1
    assert json.loads(json.dumps(manifest)) == manifest
    assert printed.keys() == manifest.keys()
    assert printed["gaps"] == manifest["gaps"]  # The fixture's failed run gets a new timestamp per process.
    groups = ("routes", "apis", "assets", "screens", "controls", "dialogs", "overlays", "transitions", "workflows")
    entries = [row for group in groups for row in manifest[group]]
    assert all(manifest[group] for group in groups)
    assert len(set(manifest["gaps"])) == len(manifest["gaps"]) == len(entries)
    assert set(manifest["gaps"]) == {row["id"] for row in entries}
    for row in entries:
        assert row["status"] == "unmeasured"
        assert row["environment"] == "isolated"
        assert row["label"] and row["completion"] and (ROOT / row["source"]).is_file()


def test_router_matches_both_metadata_and_seed_data(manifest, monkeypatch):
    monkeypatch.syspath_prepend(str(BETA))
    import beta_harness as seed
    import test_beta_late_answers as late
    from downstream.web import profiles, quality

    routes = manifest["routes"]
    assert Counter(row["kind"] for row in routes) == {"destination": 38, "variant": 1, "fallback": 1}
    hashes = {row["hash"]: row for row in routes}
    assert len(hashes) == 40
    tvdb = seed.SERIES[0][1]
    assert seed.episodes(seed.SERIES[0][0])[2]["id"] == 1003
    assert hashes[f"#/series/{tvdb}/episodes/1003"]["component"] == "EpisodeDetailView"
    assert hashes[f"#/movies/{seed.FILM['tmdbId']}"]["component"] == "MovieDetailScreen"
    run = next(key for key in hashes if key.startswith("#/downloads/log/"))
    assert run.split("/")[-1].endswith(f"-{tvdb}-S01E03")
    expected = {key for pattern, _ in late.ROUTES for key in late.every(pattern)}
    expected = {
        key.replace(seed.FAILED_RUN, run.split("/")[-1]).replace(f"/episodes/{tvdb}", "/episodes/1003")
        for key in expected
    }
    expected = {url.replace("/profiles/0", "/profiles/1") for url in expected}
    fallback = next(row for row in routes if row["kind"] == "fallback")
    assert fallback["expected_hash"] == "#/"
    assert set(hashes) == expected | {fallback["hash"]}
    assert hashes["#/settings/account"]["label"] == "Account & Security"
    assert hashes["#/inbox"]["component"] == "HomeScreen"
    assert "bell" in hashes["#/inbox"]["completion"].lower()
    assert hashes["#/services?signin=DSNP&return=%23%2Fseries"]["expected_hash"] == "#/services"
    assert "DSNP" in {service["tag"] for service in seed.SERVICES}
    preset = next(key for key in hashes if "/profiles/new/" in key)
    assert unquote(preset.split("/")[-1]) in {p["name"] for p in profiles.templates()["quality_ladders"]}
    assert quality.BUILTIN_LADDERS[0]
    assert profiles.templates()["quality_ladders"][0]["profile"]
    assert hashes["#/settings/profiles/1"]["requires"] != hashes["#/settings/quality/0"]["requires"]


def test_all_mounted_families_including_conditional_routes(manifest):
    from downstream.downloader.core.api.routes import DASHBOARD_ROUTES, ROUTES
    from downstream.web.web import UI_ROUTES, V1_ROUTES

    endpoints = manifest["apis"] + manifest["assets"]
    assert Counter(row["family"] for row in endpoints) == {
        "ui": len(UI_ROUTES),
        "v1": len(V1_ROUTES),
        "downloader_api": len(ROUTES),
        "dashboard": len(DASHBOARD_ROUTES),
        "widevine_cdm": 7,
        "playready_cdm": 7,
        "docs": 3,
    }
    by_key = {(row["method"], row["path"]): row for row in manifest["apis"]}
    assert len(by_key) == len(manifest["apis"])
    assert by_key["GET", "/api/session"]["family"] == "ui"
    assert by_key["GET", "/api/v1/status"]["family"] == "v1"
    assert by_key["GET", "/api/networks"]["environment"] == "isolated"
    assert by_key["GET", "/api/docs/swagger.json"]["optional"]
    assert by_key["*", "/playready"]["optional"]
    assert by_key["GET", "/{device}/open"]["optional"]
    assert by_key["GET", "/api/dashboard/status"]["optional"]
    assert by_key["GET", "/artwork/{key}"]["family"] == "ui"
    assert "read|clear" in by_key["POST", "/api/inbox/{action}"]["pattern"]
    for method, path, _, remote in ROUTES:
        assert by_key[method, path]["remote_only"] is remote
    assert not any(
        row["remote_only"] for row in endpoints if row["family"] in {"docs", "widevine_cdm", "playready_cdm"}
    )


def test_dialog_and_control_coverage_includes_shared_and_native_entry_points(manifest):
    files = sorted(path for path in SRC.rglob("*.tsx") if ".test." not in path.name)
    text = "\n".join(path.read_text() for path in files)
    tags = Counter(row["tag"] for row in manifest["dialogs"])
    for tag in (
        "dialog",
        "Sheet",
        "PasswordSheet",
        "ConfirmDialog",
        "ProfileReviewSheet",
        "SeriesMatchPanel",
        "SortFilterDialog",
        "QuickPickerDialog",
        "BatchReviewDialog",
        "LibraryContextMenu",
        "TrackPickerSheet",
    ):
        assert tags[tag] == len(re.findall(rf"<{tag}\b", text)) > 0
    assert tags == Counter(
        re.findall(r"<(dialog|Sheet|\w+(?:Dialog|Sheet|Modal)|LibraryContextMenu|SeriesMatchPanel)\b", text)
    ) + Counter(confirm=21)
    assert tags["confirm"] == text.count("confirm({") + (SRC / "ui/useLeaveGuard.ts").read_text().count("confirm({")
    controls = Counter(row["tag"] for row in manifest["controls"])
    for tag in ("button", "input", "select", "textarea", "a", "Link"):
        assert controls[tag] == len(re.findall(rf"<{tag}\b", text)) > 0
    assert any("Remote Device" in row["label"] for row in manifest["dialogs"])
    assert any("Password" in row["label"] for row in manifest["dialogs"])


def test_screen_and_navigation_cases_have_observable_goals(manifest):
    screens = {row["component"] for row in manifest["screens"]}
    assert screens >= {route["component"] for route in manifest["routes"]}
    assert {"SignInScreen", "SetupWizardScreen", "UnreachableScreen", "FailedScreen", "RunLogView"} <= screens
    assert {row["id"] for row in manifest["overlays"]} >= {
        "overlay:command-palette",
        "overlay:global-search",
        "overlay:bell",
        "overlay:progress",
    }
    ids = {row["id"] for row in manifest["workflows"]}
    for key in (
        "signin",
        "expired",
        "unreachable",
        "stale-chunk",
        "reconnect",
        "progress",
        "inbox-requests",
        "inbox-updates",
        "inbox-activity",
        "inbox-log",
        "mobile-navigation",
        "run-log",
        "sheet-drag",
        "sheet-dismiss",
        "back-focus",
        "empty",
        "denied",
        "partial",
        "error",
    ):
        assert f"workflow:{key}" in ids
    for library in ("series", "movies"):
        for key in ("filter", "grid", "list", "deep-scroll", "back"):
            assert f"workflow:{library}-{key}" in ids
    transitions = manifest["transitions"]
    for source, target in (
        ("AppShell.tsx", "/series"),
        ("SettingsScreen.tsx", "/settings/account"),
        ("CommandPalette.tsx", "/schedule"),
        ("HomeScreen.tsx", "/services/devices"),
    ):
        assert any(row["source"].endswith(source) and row["target"] == target for row in transitions)
    assert any(row["target"] == "back" for row in transitions)
    assert any(row["tag"] == "navigate" for row in transitions)
    assert any(row["tag"] == "hash" for row in transitions)
    assert not any(row["target"].endswith((".png", "/series/")) or "/api/" in row["target"] for row in transitions)
    assert not any(row["owner"] in {"isLibraryPath", "isDownloadsPath"} for row in transitions)
    assert all(" ? " not in row["label"] for row in manifest["controls"])
    assert any(row.get("route") == "route:episodeDetailRoute" for row in transitions)
    by_id = {row["id"]: row for row in manifest["routes"]}
    for row in transitions:
        if row["target"].startswith("/"):
            assert row["route"] in by_id
            assert row["completion"] == by_id[row["route"]]["completion"]


def test_existing_browser_workflows_are_discoverable_but_not_measurements(manifest):
    cases = {
        f"{path.relative_to(ROOT)}::{fn.name}"
        for path in BETA.glob("test_*.py")
        if not path.name.startswith("test_benchmark_")
        for fn in ast.parse(path.read_text()).body
        if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_")
    }
    assert {row["test"] for row in manifest["workflows"] if "test" in row} == cases
