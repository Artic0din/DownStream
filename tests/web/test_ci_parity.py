import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.ci import check_local

ROOT = Path(__file__).resolve().parents[2]
BETA = "tests/web/beta/"
SHARED = {
    BETA + f"test_beta_{name}.py"
    for name in (
        "shared",
        "navigation",
        "core_paths",
        "screen_styles",
        "parity_and_layout",
        "sidebar",
        "display_preferences",
        "keyboard_motion",
    )
}
GUARDS = {BETA + "test_beta_config_and_budget.py", BETA + "test_beta_csp_and_xss.py"}


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("docs/setup.md", set()),
        ("downstream/downloader/core/utils/collections.py", set()),
        ("downstream/services/TEN/__init__.py", set()),
        (
            "frontend/src/features/movies/MoviesScreen.tsx",
            {BETA + "test_beta_movies.py", BETA + "test_beta_stream_profiles.py", *GUARDS},
        ),
        ("frontend/src/features/inbox/InboxPage.tsx", {BETA + "test_beta_navigation.py", *GUARDS}),
        ("frontend/src/App.tsx", SHARED | GUARDS),
        ("downstream/web/web.py", SHARED),
        (BETA + "test_beta_movies.py", {BETA + "test_beta_movies.py"}),
        (BETA + "beta_harness.py", SHARED | {BETA + "test_beta_harness.py"}),
        ("conftest.py", SHARED | {BETA + "test_beta_harness.py"}),
    ],
)
def test_browser_test_selection(changed, expected):
    selected = check_local.select_tests({changed})
    assert selected == expected
    assert all((ROOT / path).is_file() for path in selected)


def test_changed_files_cover_the_whole_branch_and_both_sides_of_renames(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "--template=", "-b", "main")
    (tmp_path / "old name").touch()
    git("add", ".")
    git("commit", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("switch", "-c", "topic")
    git("mv", "old name", "new name")
    git("commit", "-m", "rename")
    first = git("rev-parse", "HEAD")
    (tmp_path / "second").touch()
    git("add", ".")
    git("commit", "-m", "second")
    monkeypatch.setattr(check_local, "ROOT", tmp_path)
    assert check_local.changed_files([]) == {"old name", "new name", "second"}
    assert check_local.changed_files([first]) == {"second"}
    assert check_local.changed_files([first, "origin/main"]) == {"old name", "new name", "second"}
    git("update-ref", "refs/remotes/origin/topic", first)
    assert check_local.changed_files([]) == {"second"}
    assert check_local.changed_files([first], new_branch=True) == {"old name", "new name", "second"}
    assert check_local.changed_files(["HEAD"]) == set()


def test_ci_writes_outputs_and_runs_only_the_browser_tests_a_change_reaches(monkeypatch, tmp_path):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["check_local.py", "--github", "--base", "base"])
    changes = {"docs/guide.md"}
    monkeypatch.setattr(check_local, "changed_files", lambda bases, new_branch: changes)
    calls = []
    monkeypatch.setattr(check_local, "run", lambda *args: calls.append(args))
    check_local.main()
    assert not calls
    assert output.read_text() == "image=false\nwheel=false\n"

    changes.add("tools/ci/check_wheel_manifest.py")
    output.write_text("")
    check_local.main()
    assert output.read_text() == "image=false\nwheel=true\n"
    assert not calls

    changes.clear()
    changes.add("frontend/src/features/detail/DetailPage.tsx")
    output.write_text("")
    check_local.main()
    assert output.read_text() == "image=true\nwheel=true\n"
    install, browser, late = calls
    assert "playwright" in install and "chromium" in install
    assert "no:asyncio" in browser and BETA + "test_beta_series.py" in browser
    assert late[-3:] == ("-k", "series/900001", BETA + "test_beta_late_answers.py")


def test_uv_uses_ci_python_when_the_host_prefers_another_minor(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "probe"\nversion = "0"\nrequires-python = ">=3.11.5,<3.15"\n'
    )
    host = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "UV_PYTHON": "3.14",
        "UV_PYTHON_PREFERENCE": "only-system",
        "UV_NO_MANAGED_PYTHON": "1",
        "TEST_PRIVATE_VALUE": "canary",
    }
    env = check_local.command_env(host)
    assert env["UV_PYTHON"] == check_local.CI_PYTHON
    assert "UV_PYTHON_PREFERENCE" not in env
    assert "UV_NO_MANAGED_PYTHON" not in env
    assert env["TEST_PRIVATE_VALUE"] == "canary"
    command = check_local.uv_command(
        (
            "uv",
            "run",
            "python",
            "-c",
            "import os, sys\nprint('%s.%s' % sys.version_info[:2])\nprint(os.environ['UV_PYTHON'])\n",
        )
    )
    assert command[:4] == ("uv", "run", "--python", check_local.CI_PYTHON)
    completed = subprocess.run(command, cwd=project, env=env, check=True, capture_output=True, text=True)
    assert completed.stdout.splitlines() == [check_local.CI_PYTHON, check_local.CI_PYTHON]


def test_a_push_only_lints_the_changed_files(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["check_local.py"])
    monkeypatch.setattr(
        check_local, "changed_files", lambda bases, new_branch: {"downstream/web/web.py", "docs/guide.md"}
    )
    calls = []
    monkeypatch.setattr(check_local, "run", lambda *args: calls.append(args))
    check_local.main()
    assert calls[:2] == [
        ("uv", "run", "ruff", "check", "--", "downstream/web/web.py"),
        ("uv", "run", "ruff", "format", "--check", "--", "downstream/web/web.py"),
    ]
    assert not any("pytest" in call or "playwright" in call for call in calls)
