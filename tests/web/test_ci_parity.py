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
        "mobile_library",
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
            {
                BETA + "test_beta_movies.py",
                BETA + "test_beta_stream_profiles.py",
                BETA + "test_beta_mobile_library.py",
                *GUARDS,
            },
        ),
        ("frontend/src/features/inbox/InboxPage.tsx", {BETA + "test_beta_navigation.py", *GUARDS}),
        ("frontend/src/App.tsx", SHARED | GUARDS),
        ("frontend/src/features/library/useLibraryController.ts", SHARED | GUARDS),
        ("frontend/src/styles/library.css", SHARED | GUARDS),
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


def test_series_screen_selects_mobile_library():
    assert BETA + "test_beta_mobile_library.py" in check_local.select_tests(
        {"frontend/src/features/series/SeriesScreen.tsx"}
    )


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


def test_run_uses_ci_python_when_the_host_prefers_another_minor(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "probe"\nversion = "0"\nrequires-python = ">=3.11.5,<3.15"\n'
    )
    monkeypatch.setattr(check_local, "ROOT", project)
    monkeypatch.setenv("UV_PYTHON", "3.14")
    monkeypatch.setenv("UV_PYTHON_PREFERENCE", "only-system")
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setenv("UV_NO_MANAGED_PYTHON", "1")
    selected = project / "selected.txt"
    script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(selected)!r}).write_text("
        "'%s.%s\\n%s\\n%s\\n%s\\n%s\\n' % ("
        "sys.version_info[0], sys.version_info[1], os.environ['UV_PYTHON'], "
        "os.environ['UV_PYTHON_PREFERENCE'], os.environ['UV_PYTHON_DOWNLOADS'], "
        "os.environ.get('UV_NO_MANAGED_PYTHON', '')))\n"
    )
    check_local.run("uv", "run", "python", "-c", script)
    assert f"uv run --python {check_local.CI_PYTHON} python -c" in capsys.readouterr().out
    assert selected.read_text().splitlines() == [
        check_local.CI_PYTHON,
        check_local.CI_PYTHON,
        "managed",
        "automatic",
        "",
    ]


def test_check_local_script_imports_ci_python_without_the_package():
    """pre-push and CircleCI run this file as a script, so tools.ci is not on sys.path."""
    # -S skips the installed project, so this is the script path pre-push uses.
    listed = subprocess.run(
        [sys.executable, "-S", "tools/ci/check_local.py", "--list"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert listed.returncode == 0, listed.stderr
    probe = (
        "import check_local\n"
        "try:\n"
        "    import tools.ci.constants\n"
        "except ModuleNotFoundError:\n"
        "    print(check_local.CI_PYTHON)\n"
        "else:\n"
        "    raise SystemExit('package import succeeded')\n"
    )
    script_mode = subprocess.run(
        [sys.executable, "-S", "-c", probe],
        cwd=ROOT / "tools" / "ci",
        capture_output=True,
        text=True,
    )
    assert script_mode.returncode == 0, script_mode.stderr
    assert script_mode.stdout.strip() == check_local.CI_PYTHON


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
