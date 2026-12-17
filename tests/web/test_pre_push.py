import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tools.ci.constants import CI_PYTHON

HOOK = Path(__file__).resolve().parents[2] / "tools/ci/pre-push"
ROOT = HOOK.parents[2]


def prepare_repo(tmp_path, check_script=""):
    work = tmp_path / "work"
    work.mkdir()
    # These tests also run inside a push. Keep Git away from the outer checkout and its hooks.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def git(*args, check=True):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=work,
            env=env,
            check=check,
            capture_output=True,
            text=True,
        )

    git("init", "--template=", "-b", "main")
    git("init", "--template=", "--bare", "../remote.git")
    git("remote", "add", "origin", "../remote.git")
    (work / "tools/ci").mkdir(parents=True)
    (work / "tools/ci/check_local.py").write_text(f"""\
from pathlib import Path
with Path('../runs').open('a') as log:
    log.write('checked\\n')
{check_script}
""")
    (work / ".gitignore").write_text("ignored\n")
    git("add", ".")
    git("commit", "-m", "Install check stub")
    (work / ".git/hooks").mkdir()
    shutil.copy(HOOK, work / ".git/hooks/pre-push")
    return git


def test_checks_once_per_push_including_annotated_tags_and_skips_deletions(tmp_path):
    git = prepare_repo(tmp_path)
    (tmp_path / "work/ignored").touch()
    git("tag", "-a", "v1", "-m", "release")
    git("push", "origin", "main", "v1")
    assert (tmp_path / "runs").read_text() == "checked\n"
    assert "refs/tags/v1" in git("ls-remote", "origin").stdout
    git("push", "origin", ":refs/tags/v1", "HEAD:refs/heads/other")
    assert (tmp_path / "runs").read_text() == "checked\nchecked\n"
    (tmp_path / "work/untracked").touch()
    git("push", "origin", "--delete", "other")
    assert "refs/heads/other" not in git("ls-remote", "origin").stdout
    assert (tmp_path / "runs").read_text() == "checked\nchecked\n"


def test_hook_passes_previous_remote_tip_even_without_an_upstream(tmp_path):
    git = prepare_repo(
        tmp_path,
        """import sys
Path('../args').write_text(' '.join(sys.argv[1:]))
""",
    )
    git("push", "origin", "HEAD:refs/heads/topic")
    assert (tmp_path / "args").read_text() == "--new-branch"
    first = git("rev-parse", "HEAD").stdout.strip()
    git("commit", "--allow-empty", "-m", "one")
    git("commit", "--allow-empty", "-m", "two")
    git("push", "origin", "HEAD:refs/heads/topic")
    assert (tmp_path / "args").read_text() == f"--base {first}"
    second = git("rev-parse", "HEAD").stdout.strip()
    git("commit", "--allow-empty", "-m", "three")
    git("push", "origin", "HEAD:refs/heads/topic", "HEAD:refs/heads/other")
    assert (tmp_path / "args").read_text() == f"--base {second} --new-branch"


def test_missing_remote_tip_requires_fetch_even_when_other_bases_are_known(tmp_path):
    git = prepare_repo(tmp_path)
    base = git("rev-parse", "HEAD").stdout.strip()
    git("commit", "--allow-empty", "-m", "next")
    tip = git("rev-parse", "HEAD").stdout.strip()
    (tmp_path / "refs").write_text(f"HEAD {tip} refs/heads/main {base}\nHEAD {tip} refs/heads/topic {'a' * len(tip)}\n")
    result = git("hook", "run", "--to-stdin=../refs", "pre-push", check=False)
    assert result.returncode != 0
    assert "git fetch" in result.stderr and "refs/heads/topic" in result.stderr
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("state", ["unstaged", "staged", "untracked", "other-tip", "non-commit"])
def test_rejects_unchecked_content_before_running_checks(tmp_path, state):
    git = prepare_repo(tmp_path)
    refs = ["main"]
    if state == "other-tip":
        git("tag", "-a", "old", "-m", "previous")
        git("commit", "--allow-empty", "-m", "new head")
        refs.append("refs/tags/old")
    elif state == "non-commit":
        git("tag", "tree", "HEAD^{tree}")
        refs.append("refs/tags/tree")
    elif state == "untracked":
        (tmp_path / "work/untracked").touch()
    else:
        (tmp_path / "work/.gitignore").write_text("changed\n")
        if state == "staged":
            git("add", ".gitignore")

    assert git("push", "origin", *refs, check=False).returncode != 0
    assert not (tmp_path / "runs").exists()
    assert git("ls-remote", "origin").stdout == ""


@pytest.mark.parametrize(
    "script",
    [
        "raise SystemExit(1)",
        "Path('untracked').touch()",
        "Path('.git/index').write_bytes(b'corrupt')",
    ],
    ids=["suite-failed", "became-dirty", "status-failed"],
)
def test_rejects_failed_or_stale_checks(tmp_path, script):
    git = prepare_repo(tmp_path, script)
    assert git("push", "origin", "main", check=False).returncode != 0
    assert (tmp_path / "runs").read_text() == "checked\n"
    assert git("ls-remote", "origin").stdout == ""


def test_ci_python_pin_matches_circleci_and_the_hook():
    assigned = re.search(r'^CI_PYTHON = "([^"]+)"$', HOOK.read_text(), re.M)
    assert assigned is not None
    assert assigned.group(1) == CI_PYTHON
    circle = (ROOT / ".circleci/config.yml").read_text()
    pins = re.findall(r"(?m)^(?!\s*#).*uv sync --locked --python (\S+)", circle)
    assert pins == [CI_PYTHON]


def test_hook_selects_ci_python_without_leaking_the_host_interpreter(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_PYTHON", "3.14")
    monkeypatch.setenv("UV_PYTHON_PREFERENCE", "only-system")
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setenv("UV_NO_MANAGED_PYTHON", "1")
    monkeypatch.setenv("TEST_PRIVATE_VALUE", "canary")
    expected = f"{CI_PYTHON}\n{CI_PYTHON}\n"
    git = prepare_repo(
        tmp_path,
        f"""import os
import subprocess
assert os.environ["UV_PYTHON"] == {CI_PYTHON!r}
assert os.environ["UV_PYTHON_PREFERENCE"] == "managed"
assert os.environ["UV_PYTHON_DOWNLOADS"] == "automatic"
assert "UV_NO_MANAGED_PYTHON" not in os.environ
assert "TEST_PRIVATE_VALUE" not in os.environ
version = subprocess.check_output(
    [
        "uv",
        "run",
        "--no-project",
        "python",
        "-c",
        "import os, sys\\nprint('%s.%s' % sys.version_info[:2])\\nprint(os.environ['UV_PYTHON'])\\n",
    ],
    text=True,
)
assert version == {expected!r}, version
""",
    )
    git("push", "origin", "main")
    assert (tmp_path / "runs").read_text() == "checked\n"


def test_suite_does_not_inherit_the_pushing_repository_or_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_PRIVATE_VALUE", "canary")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/test/agent")
    monkeypatch.setenv("PNPM_HOME", "/test/pnpm-home")
    monkeypatch.setenv("PNPM_STORE_DIR", "/test/pnpm-store")
    monkeypatch.setenv("XDG_DATA_HOME", "/test/xdg-data")
    monkeypatch.setenv("COREPACK_HOME", "/test/corepack")
    monkeypatch.setenv("NVM_DIR", "/test/nvm")
    git = prepare_repo(
        tmp_path,
        """import os
import subprocess
local = subprocess.check_output(["git", "rev-parse", "--local-env-vars"], text=True).splitlines()
assert not set(local).intersection(os.environ)
assert "TEST_PRIVATE_VALUE" not in os.environ
assert "SSH_AUTH_SOCK" not in os.environ
assert os.environ.get("PNPM_HOME") == "/test/pnpm-home"
assert os.environ.get("PNPM_STORE_DIR") == "/test/pnpm-store"
assert os.environ.get("XDG_DATA_HOME") == "/test/xdg-data"
assert os.environ.get("COREPACK_HOME") == "/test/corepack"
assert os.environ.get("NVM_DIR") == "/test/nvm"
""",
    )
    git("--git-dir", str(tmp_path / "work/.git"), "--work-tree", str(tmp_path / "work"), "push", "origin", "main")
    assert (tmp_path / "runs").read_text() == "checked\n"


def test_rejects_clean_checkout_if_head_moved_during_checks(tmp_path):
    git = prepare_repo(
        tmp_path,
        """import subprocess
subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-m", "changed"], check=True)
""",
    )
    before = git("rev-parse", "HEAD").stdout
    assert git("push", "origin", "main", check=False).returncode != 0
    assert git("rev-parse", "HEAD").stdout != before
    assert git("status", "--porcelain").stdout == ""
    assert git("ls-remote", "origin").stdout == ""
