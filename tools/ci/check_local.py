"""Lint changed files before a push, or pick and run the browser tests a PR changes. CI runs every suite on release tags."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

try:
    from tools.ci.constants import CI_PYTHON
except ModuleNotFoundError:
    from constants import CI_PYTHON  # type: ignore[import-not-found,no-redef]

ROOT = Path(__file__).resolve().parents[2]
PRE_PUSH_COPY_MARKERS = (
    "Push blocked.",
    "tools/ci/check_local.py",
    "require_clean_head",
)
PRE_PUSH_REFRESH = """\
hook=$(git rev-parse --git-path hooks/pre-push) &&
  cp tools/ci/pre-push "$hook" &&
  chmod +x "$hook\""""
BETA = "tests/web/beta/"
BUILD = {
    "pyproject.toml",
    "uv.lock",
    "hatch_build.py",
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yml",
    ".circleci/config.yml",
}
BACKEND_SHARED_UI = {
    "downstream/web/web.py",
    "frontend/index.html",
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
SCREENS = {
    "audio": "audio_languages",
    "languages": "audio_languages",
    "availability": "where_to_watch",
    "backups": "downloader_backups",
    "downloader": "downloader_backups",
    "catchup": "catchup_stats parity_and_layout",
    "stats": "catchup_stats",
    "detail": "series bulk_episodes parity_and_layout keyboard_motion stream_profiles",
    "movies": "movies stream_profiles mobile_library",
    "drag": "sheet_drag",
    "forms": "services_settings downloader_backups audio_languages quality_upgrades core_paths series",
    "inbox": "navigation",
    "options": "audio_languages quality_upgrades",
    "quality": "quality_upgrades stream_profiles",
    "profiles": "stream_profiles",
    "profile-preview": "stream_profiles movies bulk_episodes schedule catchup_stats parity_and_layout",
    "upgrades": "quality_upgrades series_upgrades stream_profiles",
    "series": "series series_holds series_upgrades bulk_episodes poster_press mobile_library",
    "services": "services_settings",
    "settings": "services_settings workers keyboard_motion recheck stream_profiles",
    "setup": "core_paths",
    "tracks": "downloads",
}
SHARED = "shared navigation core_paths screen_styles parity_and_layout sidebar display_preferences keyboard_motion mobile_library"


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


def frontend_feature_stem(path: str) -> str | None:
    parts = Path(path).parts
    if len(parts) >= 4 and parts[:3] == ("frontend", "src", "features"):
        return parts[3]
    return None


def is_shared_ui(path: str) -> bool:
    """A change to the app shell or shared frontend code reaches every screen."""
    if path in BACKEND_SHARED_UI:
        return True
    return (
        path.startswith("frontend/")
        and not path.endswith((".md", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
        and frontend_feature_stem(path) is None
    )


def group(names: str) -> set[str]:
    return {f"{BETA}test_beta_{name}.py" for name in names.split()}


def screen_tests(stem: str) -> set[str]:
    return group(SCREENS.get(stem, stem if (ROOT / BETA / f"test_beta_{stem}.py").is_file() else SHARED))


def leaf_route_filters(changes: set[str]) -> list[str]:
    routes: set[str] = set()
    for p in changes:
        stem = frontend_feature_stem(p)
        if not stem:
            continue
        if stem in FEATURE_ROUTE_FILTERS:
            route = FEATURE_ROUTE_FILTERS[stem]
            if route:
                routes.add(route)
        elif stem in SCREENS or (ROOT / BETA / f"test_beta_{stem}.py").is_file():
            routes.add(stem)
    return sorted(routes)


def select_tests(changes: set[str]) -> set[str]:
    """Browser tests for the screens a change reaches. CI runs every Python unit test on each PR."""
    selected: set[str] = set()
    for path in changes:
        file = Path(path)
        if path.endswith(".md"):
            continue
        if path.startswith(BETA):
            # A changed browser test runs itself; a harness or fixture change runs the shared screens.
            selected |= {path} if file.match("test_*.py") and (ROOT / file).is_file() else group(SHARED + " harness")
        elif path in {"conftest.py", "tests/conftest.py"}:
            selected |= group(SHARED + " harness")
        elif is_shared_ui(path):
            selected |= group(SHARED)
        elif path.startswith("frontend/"):
            stem = frontend_feature_stem(path)
            if stem:
                selected |= screen_tests(stem)
        elif path.startswith("downstream/web/static/"):
            selected |= screen_tests(file.stem)
        elif path.startswith("downstream/web/") and (
            file.stem in SCREENS or (ROOT / BETA / f"test_beta_{file.stem}.py").is_file()
        ):
            selected |= screen_tests(file.stem)
        if path.startswith(("frontend/", "downstream/web/static/")):
            selected |= group("config_and_budget csp_and_xss")
    return selected


def command_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for a check command, pinned to CircleCI's Python minor."""
    env = dict(os.environ if base is None else base)
    env["TZ"] = "Australia/Melbourne"
    env["UV_PYTHON"] = CI_PYTHON
    # These override ~/.config/uv. Removing them leaves only-system or downloads=never in force.
    env["UV_PYTHON_PREFERENCE"] = "managed"
    env["UV_PYTHON_DOWNLOADS"] = "automatic"
    env.pop("UV_NO_MANAGED_PYTHON", None)
    return env


def uv_command(command: tuple[str, ...]) -> tuple[str, ...]:
    """Request the CI interpreter on uv runs. `--python` wins over a leaked UV_PYTHON."""
    if command[:2] == ("uv", "run"):
        return (*command[:2], "--python", CI_PYTHON, *command[2:])
    return command


def run(*command: str) -> None:
    command = uv_command(command)
    print(shlex.join(command), flush=True)
    subprocess.run(command, cwd=ROOT, check=True, env=command_env())


def lint(changes: set[str]) -> None:
    python = sorted(p for p in changes if (p.endswith(".py") or p == "tools/ci/pre-push") and (ROOT / p).is_file())
    if python:
        run("uv", "run", "ruff", "check", "--", *python)
        run("uv", "run", "ruff", "format", "--check", "--", *python)
    source = [p for p in python if p.startswith(("downstream/", "tools/")) or p in {"conftest.py", "hatch_build.py"}]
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
    if any(p.startswith("frontend/") for p in changes) and (ROOT / "frontend" / "package.json").is_file():
        if not (ROOT / "frontend" / "node_modules").is_dir():
            run("pnpm", "--dir", "frontend", "install", "--frozen-lockfile")
        run("pnpm", "--dir", "frontend", "run", "typecheck")
        run("pnpm", "--dir", "frontend", "run", "lint")
    if changes:
        run("uv", "run", "python", "tools/ci/check_zero_residue.py")


def run_browser_tests(tests: set[str], changes: set[str]) -> None:
    if not tests:
        return
    pytest = ("uv", "run", "--group", "test", "pytest", "-c", "pyproject.toml", "-q")
    browser = ("-p", "no:asyncio", "-p", "no:aiohttp", "-o", "pythonpath=. tests/web/beta")
    run("uv", "run", "--group", "test", "playwright", "install", "--with-deps", "chromium")
    run(*pytest, *browser, "-n", "2", "--dist", "loadfile", *sorted(tests))
    late_answers = BETA + "test_beta_late_answers.py"
    routes = leaf_route_filters(changes)
    if routes and late_answers not in tests:
        run(*pytest, *browser, "-k", " or ".join(routes), late_answers)


def installed_pre_push_path() -> Path | None:
    try:
        raw = git("rev-parse", "--git-path", "hooks/pre-push").strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def warn_if_pre_push_drifted() -> None:
    """Warn when a DownStream pre-push copy drifted. Never execute or replace the installed hook."""
    source = ROOT / "tools/ci/pre-push"
    installed = installed_pre_push_path()
    if installed is None or not source.is_file() or not installed.is_file():
        return
    try:
        current = source.read_bytes()
        copy = installed.read_bytes()
    except OSError:
        return
    if current == copy:
        return
    try:
        text = copy.decode()
    except UnicodeDecodeError:
        return
    if not all(marker in text for marker in PRE_PUSH_COPY_MARKERS):
        return
    print(
        "The installed pre-push hook differs from tools/ci/pre-push, "
        "so pushes can skip comparing with the previous remote tip. "
        "Compare the files, then refresh a DownStream copy from the repository root. "
        "Leave a customized hook in place.\n"
        f"{PRE_PUSH_REFRESH}",
        file=sys.stderr,
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", action="append", default=[], help="compare HEAD with this revision")
    parser.add_argument("--new-branch", action="store_true", help="include changes since the branch point")
    parser.add_argument("--list", action="store_true", help="print the browser tests a PR with these changes runs")
    parser.add_argument("--github", action="store_true", help="write the workflow outputs and run the browser tests")
    args = parser.parse_args()
    if not args.github:
        warn_if_pre_push_drifted()
    changes = changed_files(args.base, new_branch=args.new_branch)
    tests = select_tests(changes)
    if args.list:
        print(*sorted(tests), sep="\n")
        return
    if not args.github:
        lint(changes)
        return
    image = bool(changes & (BUILD | PACKAGED)) or any(
        p.startswith(("downstream/", "frontend/", "tools/ci/verify_container")) for p in changes
    )
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"image={str(image).lower()}", file=output)
        print(f"wheel={str(image or bool(changes & WHEEL_CHECKS)).lower()}", file=output)
    run_browser_tests(tests, changes)


if __name__ == "__main__":
    main()
