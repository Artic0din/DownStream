import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.ci import check_local

HOOK = Path(__file__).resolve().parents[2] / "tools/ci/pre-push"
REFRESH = 'cp tools/ci/pre-push "$hook"'


def isolate_git(monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        cwd=repo,
        text=True,
    ).strip()


def prepare_repo(tmp_path, monkeypatch, installed=None):
    isolate_git(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--template=", "-b", "main")
    (repo / "tools/ci").mkdir(parents=True)
    source = repo / "tools/ci/pre-push"
    source.write_bytes(HOOK.read_bytes())
    (repo / "README").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    hook = Path(git(repo, "rev-parse", "--git-path", "hooks/pre-push"))
    if not hook.is_absolute():
        hook = repo / hook
    hook.parent.mkdir(parents=True, exist_ok=True)
    if installed is not None:
        hook.write_bytes(installed)
        hook.chmod(0o755)
    monkeypatch.setattr(check_local, "ROOT", repo)
    return repo, hook, source


def drifted_copy():
    return HOOK.read_bytes().replace(b'CI_PYTHON = "3.13"\n', b"")


def test_matching_installed_hook_is_silent(tmp_path, monkeypatch, capsys):
    prepare_repo(tmp_path, monkeypatch, HOOK.read_bytes())
    check_local.warn_if_pre_push_drifted()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_missing_installed_hook_is_silent(tmp_path, monkeypatch, capsys):
    prepare_repo(tmp_path, monkeypatch)
    check_local.warn_if_pre_push_drifted()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_drifted_downstream_copy_warns_with_the_safe_refresh_command(tmp_path, monkeypatch, capsys):
    repo, hook, source = prepare_repo(tmp_path, monkeypatch, drifted_copy())
    before = hook.read_bytes()
    check_local.warn_if_pre_push_drifted()
    err = capsys.readouterr().err
    assert "differs from tools/ci/pre-push" in err
    assert "git rev-parse --git-path hooks/pre-push" in err
    assert REFRESH in err
    assert 'chmod +x "$hook"' in err
    assert hook.read_bytes() == before
    assert source.read_bytes() == HOOK.read_bytes()
    assert repo.joinpath("tools/ci/pre-push").read_bytes() == HOOK.read_bytes()


def test_custom_installed_hook_is_not_offered_an_overwrite(tmp_path, monkeypatch, capsys):
    custom = b'#!/bin/sh\nexec ./my-own-pre-push "$@"\n'
    _, hook, _ = prepare_repo(tmp_path, monkeypatch, custom)
    check_local.warn_if_pre_push_drifted()
    err = capsys.readouterr().err
    assert REFRESH not in err
    assert hook.read_bytes() == custom


def test_drift_check_does_not_execute_the_installed_hook(tmp_path, monkeypatch, capsys):
    canary = tmp_path / "executed"
    payload = drifted_copy() + f"\nopen({str(canary)!r}, 'w').write('ran')\n".encode()
    prepare_repo(tmp_path, monkeypatch, payload)
    check_local.warn_if_pre_push_drifted()
    assert "differs from tools/ci/pre-push" in capsys.readouterr().err
    assert not canary.exists()


def test_list_warns_on_stderr_and_still_prints_selected_tests(tmp_path, monkeypatch, capsys):
    repo, _, _ = prepare_repo(tmp_path, monkeypatch, drifted_copy())
    inbox = repo / "frontend/src/features/inbox"
    inbox.mkdir(parents=True)
    (inbox / "InboxPage.tsx").write_text("note\n")
    git(repo, "add", "frontend/src/features/inbox/InboxPage.tsx")
    git(repo, "commit", "-m", "ui")
    monkeypatch.setattr(sys, "argv", ["check_local.py", "--list"])
    check_local.main()
    captured = capsys.readouterr()
    assert "tests/web/beta/test_beta_navigation.py" in captured.out
    assert "differs from tools/ci/pre-push" in captured.err


def test_github_run_skips_the_installed_hook_check(tmp_path, monkeypatch, capsys):
    prepare_repo(tmp_path, monkeypatch, drifted_copy())
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["check_local.py", "--github", "--base", "HEAD"])
    monkeypatch.setattr(check_local, "run", lambda *args: None)
    check_local.main()
    assert "differs from tools/ci/pre-push" not in capsys.readouterr().err
    assert output.read_text() == "image=false\nwheel=false\n"


def test_local_lint_still_runs_when_the_installed_hook_has_drifted(tmp_path, monkeypatch, capsys):
    prepare_repo(tmp_path, monkeypatch, drifted_copy())
    monkeypatch.setattr(sys, "argv", ["check_local.py"])
    monkeypatch.setattr(check_local, "changed_files", lambda bases, new_branch: {"docs/guide.md"})
    calls = []
    monkeypatch.setattr(check_local, "run", lambda *args: calls.append(args))
    check_local.main()
    assert "differs from tools/ci/pre-push" in capsys.readouterr().err
    assert calls == [("uv", "run", "python", "tools/ci/check_zero_residue.py")]


@pytest.mark.parametrize("absolute", [False, True])
def test_custom_hooks_path_is_the_installed_copy_that_is_compared(tmp_path, monkeypatch, capsys, absolute):
    repo, default_hook, _ = prepare_repo(tmp_path, monkeypatch, HOOK.read_bytes())
    custom_dir = repo / "custom-hooks"
    custom_dir.mkdir()
    custom_hook = custom_dir / "pre-push"
    custom_hook.write_bytes(drifted_copy())
    git(repo, "config", "core.hooksPath", str(custom_dir) if absolute else "custom-hooks")
    git_path = Path(git(repo, "rev-parse", "--git-path", "hooks/pre-push"))
    assert git_path.is_absolute() is absolute
    check_local.warn_if_pre_push_drifted()
    err = capsys.readouterr().err
    assert "differs from tools/ci/pre-push" in err
    assert default_hook.read_bytes() == HOOK.read_bytes()
    assert custom_hook.read_bytes() == drifted_copy()
