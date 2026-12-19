"""Run the CircleCI publish step against local Git history and a fake registry."""

import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from tools.ci import promote_image

ROOT = Path(__file__).resolve().parents[2]
STEPS = yaml.safe_load((ROOT / ".circleci/config.yml").read_text())["jobs"]["docker-publish"]["steps"]
IMAGE = "ghcr.io/example/downstream"
DIGEST = "sha256:" + "a" * 64

DOCKER = r"""#!/bin/bash
set -eu
echo "$*" >> calls
case "$1" in
    tag) test "$2" = downstream-ci:smoke; exit ;;
    push) echo "$DIGEST" > "$(basename "$2")"; exit ;;
esac
test "$1 $2" = "buildx imagetools"
case "$3" in
    inspect)
        test "$4" = --format
        if [ "$5" = '{{.Manifest.Digest}}' ]; then
            cat "$(basename "$6")"
        else
            test "$5" = '{{index .Image.Config.Labels "org.opencontainers.image.revision"}}'
            test "$6" = ghcr.io/example/downstream:latest
            case "$REVISION" in
                missing) echo "ERROR: $6: not found" >&2; exit 1 ;;
                denied) echo "ERROR: access denied" >&2; exit 1 ;;
                *) echo "$REVISION" ;;
            esac
        fi ;;
    create)
        test "$4 $5" = "--prefer-index=false --tag"
        test "$7" = "ghcr.io/example/downstream@$DIGEST"
        echo "$6" >> attempts
        if [ "$(wc -l < attempts)" -le "$FAILURES" ]; then exit 1; fi
        echo "$RESULT" > "$(basename "$6")" ;;
    *) exit 1 ;;
esac
"""


@pytest.fixture
def publish(tmp_path):
    env = dict(PATH=f"{tmp_path}:{os.environ['PATH']}", HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM="1")

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path,
            env=env,
            text=True,
        ).strip()

    git("init", "--template=", "-b", "main")
    tree = git("write-tree")
    old = git("commit-tree", tree, "-m", "old")
    new = git("commit-tree", tree, "-p", old, "-m", "new")
    revisions = {
        "old": old,
        "new": new,
        "diverged": git("commit-tree", tree, "-p", old, "-m", "other branch"),
        "unrelated": git("commit-tree", tree, "-m", "unrelated"),
    }

    docker = tmp_path / "docker"
    docker.write_text(DOCKER)
    docker.chmod(0o755)
    (tmp_path / "tools").symlink_to(ROOT / "tools")
    command = next(
        step["run"]["command"] for step in STEPS if "run" in step and "docker push" in step["run"]["command"]
    )

    def run(commit="new", latest="old", tag="", failures=0, result=DIGEST):
        env.update(
            IMAGE_OWNER="Example",
            CIRCLE_SHA1=revisions[commit],
            CI_MODE="tag" if tag else "main",
            CIRCLE_TAG=tag,
            REVISION=revisions.get(latest, latest),
            DIGEST=DIGEST,
            RESULT=result,
            FAILURES=str(failures),
        )
        proc = subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env, text=True, capture_output=True)
        calls = (tmp_path / "calls").read_text().splitlines()
        assert [c for c in calls if c.startswith("push ")] == [f"push {IMAGE}:sha-{revisions[commit]}"]
        return proc, calls

    return run


def test_publish_checks_out_full_history():
    assert {"checkout": {"method": "full"}} in STEPS


def test_old_main_keeps_its_sha_without_replacing_a_newer_latest(publish):
    proc, calls = publish(commit="old", latest="new")
    assert proc.returncode == 0, proc.stderr
    assert not any("imagetools create" in call for call in calls)


@pytest.mark.parametrize("latest", ["old", "new", "missing"])
def test_main_promotes_a_descendant_same_commit_or_first_image(publish, tmp_path, latest):
    proc, _ = publish(latest=latest)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "downstream:latest").read_text().strip() == DIGEST


@pytest.mark.parametrize("latest", ["", "HEAD", "unrelated", "diverged", "b" * 40, "denied"])
def test_no_write_when_revision_or_history_is_unsafe(publish, latest):
    proc, calls = publish(latest=latest)
    assert proc.returncode != 0
    assert f"{IMAGE}:latest" in proc.stderr
    assert not any("imagetools create" in call for call in calls)


@pytest.mark.parametrize("tag", ["v1.0.0", "v1.0.0-rc.1"])
def test_older_releases_never_read_or_write_latest(publish, tmp_path, tag):
    proc, calls = publish(commit="old", latest="new", tag=tag)
    assert proc.returncode == 0, proc.stderr
    assert not any(":latest" in call for call in calls)
    assert (tmp_path / f"downstream:{tag[1:]}").read_text().strip() == DIGEST


@pytest.mark.parametrize(("tag", "target"), [("", "latest"), ("v2.0.0", "2.0.0")])
def test_only_the_failed_tag_is_retried(publish, tmp_path, tag, target):
    proc, _ = publish(tag=tag, failures=2)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "attempts").read_text().splitlines() == [f"{IMAGE}:{target}"] * 3
    assert (tmp_path / f"downstream:{target}").read_text().strip() == DIGEST


@pytest.mark.parametrize(
    ("tag", "target", "failure"),
    [
        ("", "latest", {"failures": 4}),
        ("", "latest", {"result": "sha256:" + "b" * 64}),
        ("v2.0.0", "2.0.0", {"result": "sha256:" + "b" * 64}),
    ],
)
def test_persistent_failure_or_wrong_digest_fails_after_three_attempts(publish, tmp_path, tag, target, failure):
    proc, _ = publish(tag=tag, **failure)
    assert proc.returncode != 0
    assert (tmp_path / "attempts").read_text().splitlines() == [f"{IMAGE}:{target}"] * 3
    assert f"{IMAGE}:{target}" in proc.stderr


@pytest.mark.parametrize(
    ("tag", "stalled", "message", "calls"),
    [
        ("", "inspect", "did not answer", 1),
        ("v2.0.0", "create", "Failed to verify", 3),
        ("v2.0.0", "Manifest.Digest", "Failed to verify", 6),
    ],
)
def test_a_stalled_registry_call_is_stopped(tmp_path, monkeypatch, tag, stalled, message, calls):
    docker = tmp_path / "docker"
    docker.write_text(f'#!/bin/bash\ncase "$*" in *{stalled}*) exec sleep 30 ;; esac\n')
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("CI_MODE", "tag" if tag else "main")
    monkeypatch.setenv("CIRCLE_TAG", tag)
    monkeypatch.setenv("CIRCLE_SHA1", "a" * 40)
    limits = []
    run = subprocess.run

    def run_with_short_stall(command, *, timeout, **options):
        # Only the stalled call gets a short limit, so a busy machine cannot time out the others.
        limits.append(timeout)
        return run(command, timeout=0.3 if any(stalled in part for part in command) else 30, **options)

    monkeypatch.setattr(subprocess, "run", run_with_short_stall)
    started = time.monotonic()
    with pytest.raises(SystemExit, match=message):
        promote_image.promote(IMAGE, DIGEST)
    assert time.monotonic() - started < 15
    assert limits == [promote_image.TIMEOUT] * calls
