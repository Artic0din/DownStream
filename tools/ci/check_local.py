"""Run the tests affected by a push or PR. GitHub runs the complete matrix overnight."""

from __future__ import annotations

import argparse
import ast
import os
import shlex
import shutil
import subprocess
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BETA = "tests/web/beta/"
AUTH = "tests/test_unified_route_auth_matrix.py"
BACKUP = "tests/test_backup_secret_redaction.py"
RUNTIME = "tests/test_unified_in_process_runtime.py"
PACKAGING = "tests/test_container_packaging.py"
CI = {"tests/web/test_ci_parity.py", "tests/web/test_pre_push.py"}
BUILD = {
    "pyproject.toml",
    "uv.lock",
    "hatch_build.py",
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yml",
    ".github/workflows/ci.yml",
}
BACKEND_SHARED_UI = {
    "downstream/web/web.py",
    "frontend/index.html",
    "downstream/web/static/js/app.js",
    "downstream/web/static/css/app.css",
    "hatch_build.py",
}
FEATURE_ROUTE_FILTERS: dict[str, str | None] = {
    "detail": "series/900001",
    "tracks": "downloads",
    "profile-preview": "profiles",
    "availability": "settings/availability",
    "automation": "settings/automation",
    "connections": "settings/connections",
    "maintenance": "settings/maintenance",
    "account": "settings/account",
    "forms": None,
    "drag": None,
    "setup": None,
}
PACKAGED = {"CHANGELOG.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "README.md"}
WHEEL_CHECKS = {"tools/ci/check_wheel_manifest.py", "tools/ci/verify_wheel_runtime.py", "tools/ci/constants.py"}
CONTRACTS = {f"tests/services/test_{name}.py" for name in ("adapter_conventions", "auth_contracts", "search_contracts")}
SCREENS = {
    "audio": "audio_languages",
    "languages": "audio_languages",
    "availability": "where_to_watch",
    "backups": "downloader_backups",
    "downloader": "downloader_backups",
    "catchup": "catchup_stats parity_and_layout",
    "stats": "catchup_stats",
    "detail": "series bulk_episodes parity_and_layout keyboard_motion stream_profiles",
    "movies": "movies stream_profiles",
    "drag": "sheet_drag",
    "forms": "services_settings downloader_backups audio_languages quality_upgrades core_paths series",
    "inbox": "navigation",
    "options": "audio_languages quality_upgrades",
    "quality": "quality_upgrades stream_profiles",
    "profiles": "stream_profiles",
    "profile-preview": "stream_profiles movies bulk_episodes schedule catchup_stats parity_and_layout",
    "upgrades": "quality_upgrades series_upgrades stream_profiles",
    "series": "series series_holds series_upgrades bulk_episodes poster_press",
    "services": "services_settings",
    "settings": "services_settings workers keyboard_motion recheck stream_profiles",
    "setup": "core_paths",
    "tracks": "downloads",
}
SHARED = "shared navigation core_paths screen_styles parity_and_layout sidebar display_preferences keyboard_motion"
WEB_MODULES = {
    "_arr_http": "sonarr radarr movies web",
    "profiles": "stream_profiles quality movies sources",
    "cdm": "modules",
    "cookies": "modules",
    "files": "modules file_stamp",
    "options": "modules web",
    "push": "push_endpoint_guard",
    "recheck": "recheck availability movies",
    "servicecheck": "service_check",
    "state_db": "state_db web sync jobs startup_recovery movies availability recheck workers recovery_scenarios web_perf multi_service_sync tracks",
}


def git(*args: str) -> str:
    return os.fsdecode(subprocess.check_output(["git", *args], cwd=ROOT))


def branch_base(new_branch: bool) -> str:
    # Installed copies of the original hook call this script without arguments.
    branch = git("branch", "--show-current").strip()
    refs = git("for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines()
    if not new_branch and branch and f"refs/remotes/origin/{branch}" in refs:
        return f"refs/remotes/origin/{branch}"
    bases = [
        ref
        for ref in refs
        if ref in {"refs/remotes/origin/main", "refs/remotes/origin/HEAD"}
        or ref.startswith("refs/remotes/origin/integration/")
    ]
    if not bases:
        raise SystemExit("Fetch origin/main or specify --base before running changed tests.")
    return git("merge-base", "HEAD", *bases).strip()


def changed_files(bases: list[str], *, new_branch: bool = False) -> set[str]:
    paths = set()
    if new_branch or not bases:
        bases = [*bases, branch_base(new_branch)]
    for base in bases:
        diff = git("diff", "--name-only", "-z", "--no-renames", "--end-of-options", base, "HEAD", "--")
        paths.update(filter(None, diff.split("\0")))
    return paths


@cache
def tests_under(directory: str) -> set[str]:
    return {p.relative_to(ROOT).as_posix() for p in (ROOT / directory).rglob("test_*.py")}


def downloader_tests(file: Path) -> set[str]:
    area = file.parts[3] if file.parts[2] == "core" else file.parts[2]
    if area in {"commands", "downloaders"}:
        return tests_under(f"tests/downloader/{area}")

    core = tests_under("tests/downloader/core")
    candidates = core
    module = ".".join(file.with_suffix("").parts).removesuffix(".__init__")
    package = ".".join(file.parent.parts)
    if area in {"api", "engine", "tracks"}:
        candidates = core | {p.relative_to(ROOT).as_posix() for p in (ROOT / "tests/downloader").glob("test_*.py")}
        # Public symbols are also imported from the package that re-exports them.
        exports = ROOT / file.parent / "__init__.py"
        if exports.is_file() and f".{file.stem} import " in exports.read_text(encoding="utf-8"):
            module = package
    matches = set()
    for path in candidates:
        source = (ROOT / path).read_text(encoding="utf-8")
        if f"_{file.stem}_" in f"{Path(path).stem}_" or module in source:
            matches.add(path)
        elif (
            f"from {package} import " in source
            and file.stem in source
            and any(
                alias.name == file.stem
                for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.ImportFrom) and node.module == package
                for alias in node.names
            )
        ):
            matches.add(path)
    if area in {"api", "engine"} or area.startswith("remote_"):
        return matches | {AUTH, RUNTIME, *tests_under("tests/downloader/remote/unit")}
    if area == "tracks":
        return matches | tests_under("tests/downloader/tracks") | tests_under("tests/downloader/lang_selection")
    return matches or core


def frontend_feature_stem(path: str) -> str | None:
    parts = Path(path).parts
    if len(parts) >= 4 and parts[:3] == ("frontend", "src", "features"):
        return parts[3]
    return None


def _is_frontend_unit_test(path: str) -> bool:
    return path.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))


def needs_full_chromium(changes: set[str]) -> bool:
    for p in changes:
        if p in BACKEND_SHARED_UI:
            return True
        if p.startswith("frontend/") and not p.endswith(".md") and not _is_frontend_unit_test(p):
            if frontend_feature_stem(p) is None:
                return True
    return False


def leaf_route_filters(changes: set[str]) -> list[str]:
    if needs_full_chromium(changes):
        return []
    routes: set[str] = set()
    for p in changes:
        stem = frontend_feature_stem(p)
        if not stem:
            continue
        if stem in FEATURE_ROUTE_FILTERS:
            token = FEATURE_ROUTE_FILTERS[stem]
            if token:
                routes.add(token)
        elif stem in SCREENS or (ROOT / BETA / f"test_beta_{stem}.py").is_file():
            routes.add(stem)
    return sorted(routes)


def screen_tests(stem: str) -> set[str]:
    groups = SCREENS.get(stem, stem if (ROOT / BETA / f"test_beta_{stem}.py").is_file() else SHARED)
    return {f"{BETA}test_beta_{group}.py" for group in groups.split()}


def select_tests(changes: set[str]) -> set[str]:
    selected = set()
    for path in changes:
        file = Path(path)
        stem = file.stem
        if path in PACKAGED or path in {".env.example", "docs/DEPLOYMENT.md"}:
            selected.add(PACKAGING)
        if path == "README.md":
            selected.add("tests/services/test_adapter_conventions.py")
        if path.endswith(".md"):
            continue
        if path.startswith(("tools/ci/", ".github/workflows/")):
            selected.update(CI)
        if path in BUILD or path.startswith(("scripts/", "tools/ci/verify_", "tools/ci/check_wheel")):
            selected.add(PACKAGING)
        if path.startswith("frontend/"):
            selected.update(
                {
                    "tests/web/test_css_hygiene.py",
                    "tests/web/test_js_hygiene.py",
                    "tests/web/test_dom_xss_guard.py",
                    BETA + "test_beta_config_and_budget.py",
                    BETA + "test_beta_csp_and_xss.py",
                }
            )
            feature = frontend_feature_stem(path)
            if feature:
                selected.update(screen_tests(feature))
            continue
        if path in {"conftest.py", "tests/conftest.py", "pyproject.toml", "uv.lock", "downstream/__init__.py"}:
            selected.update({RUNTIME, AUTH, BACKUP, *CI, "tests/services/test_adapter_conventions.py"})
            if file.name == "conftest.py":
                selected.update(
                    {
                        "tests/downloader/core/test_config_resolution.py",
                        "tests/downloader/core/test_service_repo.py",
                        BETA + "test_beta_harness.py",
                    }
                )
        elif path.startswith("tests/"):
            if file.match("test_*.py"):
                if (ROOT / file).is_file():
                    selected.add(path)
            elif path.startswith(BETA + "line_budget/"):
                selected.add(BETA + "test_beta_config_and_budget.py")
            elif path.startswith("tests/web/corpus/"):
                selected.add("tests/web/test_corpus.py")
            elif path == "tests/web/fixtures/sonarr-v5-test.json":
                selected.add("tests/web/test_sonarr_events.py")
            elif len(file.parts) >= 3:
                directory = file.parent
                while len(directory.parts) > 2 and not tests_under(str(directory)):
                    directory = directory.parent
                selected.update(tests_under(str(directory)))
        elif path.startswith("downstream/web/static/"):
            selected.update(screen_tests(stem))
            selected.add(BETA + "test_beta_config_and_budget.py")
            if file.suffix in {".css", ".html", ".js"}:
                selected.add("tests/web/test_css_hygiene.py")
            if file.suffix in {".html", ".js"}:
                selected.update({"tests/web/test_js_hygiene.py", "tests/web/test_dom_xss_guard.py"})
            if stem in {"sw", "manifest"}:
                selected.add("tests/web/test_pwa_and_notifications.py")
        elif path.startswith("downstream/web/"):
            selected.add("tests/web/test_file_stamp.py")
            for group in WEB_MODULES.get(stem, stem).split():
                target = f"tests/web/test_{group}.py"
                selected.add(target if (ROOT / target).is_file() else "tests/web/test_web.py")
            if stem == "jobs":
                selected.update(
                    {
                        "tests/web/test_startup_recovery.py",
                        "tests/web/test_workers.py",
                        "tests/web/test_recovery_scenarios.py",
                    }
                )
            if stem in {"web", "config_store", "offsite", "cookies", "push", "sync"}:
                selected.update({AUTH, BACKUP})
            if stem in SCREENS or (ROOT / BETA / f"test_beta_{stem}.py").is_file():
                selected.update(screen_tests(stem))
        elif path.startswith("downstream/services/"):
            adapter = f"tests/services/{file.parts[2]}"
            selected.update(CONTRACTS)
            selected.update(tests_under(adapter) or tests_under("tests/services"))
        elif path.startswith("downstream/downloader/"):
            selected.update(downloader_tests(file))
        elif path.startswith("downstream/"):
            selected.update({RUNTIME, AUTH, BACKUP})
    return {
        p
        for p in selected
        if not p.startswith("tests/downloader/remote/e2e/") and p != "tests/downloader/test_downloader_leaks.py"
    }


def needs_frontend_build(tests: set[str]) -> bool:
    """Return True when any selected test imports or serves the built web UI."""
    return any(test_path.startswith("tests/web/") or test_path in {AUTH, RUNTIME} for test_path in tests)


def ensure_frontend_built() -> None:
    frontend_dir = ROOT / "frontend"
    if not (frontend_dir / "package.json").is_file():
        return
    if not (frontend_dir / "node_modules").is_dir():
        run("pnpm", "--dir", "frontend", "install", "--frozen-lockfile")
    run("pnpm", "--dir", "frontend", "run", "build")


def run(*command: str) -> None:
    print(shlex.join(command), flush=True)
    env = {**os.environ, "TZ": "Australia/Melbourne"}
    env.pop("DOWNSTREAM_BASELINE_OUT", None)
    subprocess.run(command, cwd=ROOT, check=True, env=env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", action="append", default=[], help="compare HEAD with this revision")
    parser.add_argument("--new-branch", action="store_true", help="include changes since the branch point")
    parser.add_argument("--list", action="store_true", help="print selected tests without running them")
    parser.add_argument("--github", action="store_true", help="run after the workflow's static checks")
    args = parser.parse_args()
    changes = changed_files(args.base, new_branch=args.new_branch)
    tests = select_tests(changes)
    if not tests:
        print("No affected tests.")
    if args.list:
        print(*sorted(tests), sep="\n")
        return

    full_chromium = needs_full_chromium(changes)
    if args.github:
        image = bool(changes & (BUILD | PACKAGED)) or any(
            p.startswith(("downstream/", "frontend/", "tools/ci/verify_container")) for p in changes
        )
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"image={str(image).lower()}", file=output)
            print(f"wheel={str(image or bool(changes & WHEEL_CHECKS)).lower()}", file=output)
            print(f"full_chromium={str(full_chromium).lower()}", file=output)
    else:
        python = sorted(p for p in changes if (p.endswith(".py") or p == "tools/ci/pre-push") and (ROOT / p).is_file())
        if python:
            run("uv", "run", "ruff", "check", "--", *python)
            run("uv", "run", "ruff", "format", "--check", "--", *python)
        source = [
            p for p in python if p.startswith(("downstream/", "tools/")) or p in {"conftest.py", "hatch_build.py"}
        ]
        if source:
            run(
                "uv",
                "run",
                "bandit",
                "-q",
                "-c",
                "pyproject.toml",
                "--severity-level",
                "medium",
                "--confidence-level",
                "medium",
                *source,
            )
        if any(p.startswith("downstream/downloader/") for p in changes):
            run("uv", "run", "mypy", "downstream/downloader")
        ran_frontend_check = False
        if (
            any(p.startswith(("frontend/", "downstream/web/static/js/", "downstream/web/static/css/")) for p in changes)
            and (ROOT / "frontend" / "package.json").is_file()
        ):
            if not (ROOT / "frontend" / "node_modules").is_dir():
                run("pnpm", "--dir", "frontend", "install", "--frozen-lockfile")
            run("pnpm", "--dir", "frontend", "run", "check")
            ran_frontend_check = True
        if tests:
            run("uv", "run", "python", "tools/ci/check_zero_residue.py")
        if needs_frontend_build(tests) and not ran_frontend_check:
            ensure_frontend_built()

    if any(p.startswith("tests/downloader/") for p in tests):
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                raise SystemExit(f"Install FFmpeg and make sure {tool} is on PATH before running downloader tests.")
    browser = {p for p in tests if p.startswith(BETA)}
    pytest = ("uv", "run", "--group", "test", "pytest", "-c", "pyproject.toml", "-q")
    if tests - browser:
        run(*pytest, "-m", "not live and not slow", *sorted(tests - browser))
    if browser and not (args.github and full_chromium):
        install = "--with-deps" if args.github else "--only-shell"
        run("uv", "run", "--group", "test", "playwright", "install", install, "chromium")
        run(
            *pytest,
            "-p",
            "no:asyncio",
            "-p",
            "no:aiohttp",
            "-n",
            "2",
            "--dist",
            "loadfile",
            "-o",
            "pythonpath=. tests/web/beta",
            *sorted(browser),
        )
        routes = leaf_route_filters(changes)
        if routes and (BETA + "test_beta_late_answers.py") not in browser:
            run(
                *pytest,
                "-p",
                "no:asyncio",
                "-p",
                "no:aiohttp",
                "-o",
                "pythonpath=. tests/web/beta",
                "-k",
                " or ".join(routes),
                BETA + "test_beta_late_answers.py",
            )


if __name__ == "__main__":
    main()
