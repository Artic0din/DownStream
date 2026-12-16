import os
import re
import shlex
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tools.ci import check_local

ROOT = Path(__file__).resolve().parents[2]
GITHUB_CI = ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = ROOT / "pyproject.toml"


@pytest.fixture(scope="module")
def github_ci():
    return yaml.safe_load(GITHUB_CI.read_text(encoding="utf8"))


@pytest.fixture(scope="module")
def github_jobs(github_ci):
    return github_ci["jobs"]


def _job_uv_commands(steps: list[dict]) -> list[str]:
    raw = "\n".join(str(step.get("run") or "") for step in steps)
    joined = re.sub(r"\\\n\s*", " ", raw)
    cmds: list[str] = []
    for line in joined.splitlines():
        s = re.sub(r"\s+", " ", line.strip())
        s = re.sub(r"^(?:[A-Z0-9_]+=\S+\s+)+", "", s)
        if s.startswith("uv "):
            cmds.append(s)
    return cmds


def test_github_jobs_use_one_pinned_uv_version(github_jobs):
    versions = set()
    for name, job in github_jobs.items():
        steps = job.get("steps", [])
        setups = [step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")]
        if setups or _job_uv_commands(steps):
            assert len(setups) == 1, f"{name} must have exactly one setup-uv step"
            versions.add(setups[0]["with"]["version"])
    assert len(versions) == 1
    assert re.fullmatch(r"\d+\.\d+\.\d+", next(iter(versions)))


def test_github_checkout_is_pinned_to_one_commit(github_jobs):
    pins = set()
    for name, job in github_jobs.items():
        if "steps" not in job:
            continue
        checkouts = [step["uses"] for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        assert len(checkouts) == 1, f"{name} must have exactly one checkout step"
        pins.add(checkouts[0])
    assert len(pins) == 1
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", next(iter(pins)))


def test_ci_event_routing(github_ci, github_jobs):
    # PyYAML parses the unquoted workflow key "on" as True.
    assert github_ci[True] == {
        "push": {"branches": ["main"], "tags": ["v*"]},
        "pull_request": None,
        "schedule": [{"cron": "17 16 * * *"}],
        "workflow_dispatch": None,
    }
    assert github_ci["concurrency"]["group"] == "${{ github.workflow }}-${{ github.event_name }}-${{ github.ref }}"
    assert github_ci["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "if" not in github_jobs["lint-and-security"]
    security = github_jobs["lint-and-security"]["steps"]
    assert any(
        step.get("run")
        == "uv run pytest -c pyproject.toml tests/test_unified_route_auth_matrix.py "
        "tests/test_backup_secret_redaction.py -q"
        and "if" not in step
        and not step.get("continue-on-error")
        for step in security
    )
    for name in ("test-unit", "test-playwright"):
        assert github_jobs[name]["if"] == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"

    smoke = github_jobs["docker-build-and-smoke"]
    publish = github_jobs["docker-publish"]
    assert smoke["needs"] == publish["needs"] == ["lint-and-security"]
    assert smoke["if"] == "github.event_name == 'pull_request' || github.event_name == 'workflow_dispatch'"
    assert publish["if"] == (
        "github.event_name == 'push' && (github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v'))"
    )
    steps = publish["steps"]
    verify = "python3 tools/ci/verify_container_runtime.py downstream-ci:smoke --user 1026:100"
    smoke_index = next(i for i, step in enumerate(steps) if step.get("run") == verify)
    assert "if" not in steps[smoke_index]
    assert not steps[smoke_index].get("continue-on-error")
    push_index = next(i for i, step in enumerate(steps) if "docker push " in step.get("run", ""))
    assert smoke_index < push_index


def test_downstream_console_scripts_declared():
    pyproject_text = PYPROJECT.read_text(encoding="utf8")
    scripts_section = re.search(r"(?ms)^\[project\.scripts\]\s*\n(.*?)(?:^\[|\Z)", pyproject_text)
    assert scripts_section, "Missing [project.scripts] in pyproject.toml"
    scripts = dict(re.findall(r'^([a-z0-9_-]+)\s*=\s*"([^"]+)"', scripts_section.group(1), re.M))
    assert scripts.get("downstream") == "downstream.web.web:main"
    assert scripts.get("downstream-dl") == "downstream.downloader.core.__main__:main"


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe"])
def test_local_checks_require_media_tools(missing):
    with (
        patch("shutil.which", side_effect=lambda name: None if name == missing else name),
        patch("subprocess.run") as run,
    ):
        with pytest.raises(SystemExit, match=missing):
            check_local.main()
        run.assert_not_called()


def test_local_checks_match_github_ci(monkeypatch, tmp_path, github_jobs):
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("DOWNSTREAM_BASELINE_OUT", "inherited.json")
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def build_wheel(args, **kwargs):
        if args[:3] == ["uv", "build", "--wheel"]:
            output = Path(args[args.index("--out-dir") + 1])
            assert output.parent == tmp_path
            (output / "downstream-1.0-py3-none-any.whl").touch()

    with patch("shutil.which", return_value="/bin/tool"), patch("subprocess.run", side_effect=build_wheel) as run:
        check_local.main()
    assert os.environ["TZ"] == "UTC"
    assert os.environ["DOWNSTREAM_BASELINE_OUT"] == "inherited.json"
    commands = [item.args[0] for item in run.call_args_list]
    output = next(args[-1] for args in commands if args[:2] == ["uv", "build"])
    assert not Path(output).exists()
    unit_envs = []
    for item in run.call_args_list:
        assert item.kwargs["cwd"] == ROOT
        assert item.kwargs["check"] is True
        env = item.kwargs["env"]
        assert env["PATH"] == os.environ["PATH"]
        if "tools.ci.baseline_plugin" in item.args[0]:
            unit_envs.append(env)
        else:
            assert env["TZ"] == "Australia/Melbourne"
            assert "DOWNSTREAM_BASELINE_OUT" not in env
    assert [env["TZ"] for env in unit_envs] == ["Australia/Melbourne", "UTC"]
    paths = [Path(env["DOWNSTREAM_BASELINE_OUT"]) for env in unit_envs]
    assert len(set(paths)) == 2
    assert all(path.parent.parent == tmp_path and not path.parent.exists() for path in paths)
    ci_units = [
        step["env"] for step in github_jobs["test-unit"]["steps"] if "--ignore=tests/web/beta" in step.get("run", "")
    ]
    assert [env["TZ"] for env in ci_units] == ["Australia/Melbourne", "UTC"]
    baselines = {env["DOWNSTREAM_BASELINE_OUT"]: str(path) for env, path in zip(ci_units, paths, strict=True)}
    expected_local = []
    for name in ("lint-and-security", "test-unit", "test-playwright"):
        for cmd in _job_uv_commands(github_jobs[name]["steps"]):
            if cmd.startswith(("uv sync ", "uv run python -c ")):
                continue
            if "--ignore=tests/web/beta" not in cmd:
                cmd = cmd.replace(" -p tools.ci.baseline_plugin", "")
            cmd = cmd.replace("uv run pytest ", "uv run --group test pytest ")
            cmd = cmd.replace("playwright install --with-deps", "playwright install --only-shell")
            expected_local.append([baselines.get(arg, arg) for arg in shlex.split(cmd)])
    for args in expected_local:
        if args == ["uv", "build", "--wheel"]:
            args.extend(["--out-dir", output])
        elif args[-1] in ("tools/ci/check_wheel_manifest.py", "tools/ci/verify_wheel_runtime.py"):
            args.append(str(Path(output) / "downstream-1.0-py3-none-any.whl"))
    assert commands == expected_local, "Sync tools/ci/check_local.py with .github/workflows/ci.yml"
