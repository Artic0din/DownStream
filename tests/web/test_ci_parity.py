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
def github_jobs():
    return yaml.safe_load(GITHUB_CI.read_text(encoding="utf8"))["jobs"]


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
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def build_wheel(args, **kwargs):
        if args[:3] == ["uv", "build", "--wheel"]:
            output = Path(args[args.index("--out-dir") + 1])
            assert output.parent == tmp_path
            (output / "downstream-1.0-py3-none-any.whl").touch()

    with patch("shutil.which", return_value="/bin/tool"), patch("subprocess.run", side_effect=build_wheel) as run:
        check_local.main()
    assert os.environ["TZ"] == "UTC"
    commands = [item.args[0] for item in run.call_args_list]
    output = next(args[-1] for args in commands if args[:2] == ["uv", "build"])
    assert not Path(output).exists()
    for item in run.call_args_list:
        assert item.kwargs["cwd"] == ROOT
        assert item.kwargs["check"] is True
        if "pytest" in item.args[0]:
            assert item.kwargs["env"]["TZ"] == "Australia/Melbourne"
            assert item.kwargs["env"]["PATH"] == os.environ["PATH"]
    ci_only_prefixes = (
        "uv sync ",
        "uv run python -c ",
        "uv run python tools/ci/check_baseline_parity.py",
    )
    reverse_order_unit_cmd = (
        "uv run --group test pytest -c pyproject.toml -n auto --dist loadfile "
        "tests/services tests/web tests/downloader "
        '--ignore=tests/web/beta -m "not live and not slow and not process" -q'
    )
    ci_cmds = [
        cmd.replace(" -p tools.ci.baseline_plugin", "")
        .replace("uv run pytest ", "uv run --group test pytest ")
        .replace("playwright install --with-deps", "playwright install --only-shell")
        for job_name in ("lint-and-security", "test-unit", "test-playwright")
        for cmd in _job_uv_commands(github_jobs[job_name]["steps"])
    ]
    expected_local = [
        shlex.split(cmd) for cmd in ci_cmds if not cmd.startswith(ci_only_prefixes) and cmd != reverse_order_unit_cmd
    ]
    for args in expected_local:
        if args == ["uv", "build", "--wheel"]:
            args.extend(["--out-dir", output])
        elif args[-1] in ("tools/ci/check_wheel_manifest.py", "tools/ci/verify_wheel_runtime.py"):
            args.append(str(Path(output) / "downstream-1.0-py3-none-any.whl"))
    assert commands == expected_local, "Sync tools/ci/check_local.py with .github/workflows/ci.yml"
