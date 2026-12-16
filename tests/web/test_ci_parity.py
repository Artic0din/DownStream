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
FORGEJO_CI = ROOT / ".forgejo" / "workflows" / "ci.yml"
PYPROJECT = ROOT / "pyproject.toml"


def _checkout_pins(workflow_path: Path) -> set[str]:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf8"))
    pins: set[str] = set()
    for job in data["jobs"].values():
        for step in job.get("steps") or []:
            uses = str(step.get("uses") or "")
            if uses.startswith("actions/checkout@"):
                pins.add(uses.split("@", 1)[1])
    return pins


def _job_uv_commands(workflow_path: Path, job_name: str) -> list[str]:
    """Extract normalized `uv ...` commands from a workflow job (joining backslash-continued lines)."""
    data = yaml.safe_load(workflow_path.read_text(encoding="utf8"))
    raw = "\n".join(str(step.get("run") or "") for step in data["jobs"][job_name]["steps"])
    joined = re.sub(r"\\\n\s*", " ", raw)
    cmds: list[str] = []
    for line in joined.splitlines():
        s = re.sub(r"\s+", " ", line.strip())
        if not s or s.startswith("#") or "/tmp/uv" in s:
            continue
        # Strip leading inline env var assignments (e.g. TZ=UTC DOWNSTREAM_BASELINE_OUT=... uv run ...)
        s = re.sub(r"^(?:[A-Z0-9_]+=\S+\s+)+", "", s)
        if s.startswith("uv "):
            cmds.append(s)
    return cmds


def test_uv_version_matches_across_ci():
    gh_versions = [
        str((step.get("with") or {}).get("version"))
        for job in yaml.safe_load(GITHUB_CI.read_text(encoding="utf8"))["jobs"].values()
        for step in job.get("steps") or []
        if str(step.get("uses") or "").startswith("astral-sh/setup-uv@")
    ]
    fj_versions = re.findall(
        r"astral-sh/uv/releases/download/([^/]+)/uv-",
        FORGEJO_CI.read_text(encoding="utf8"),
    )
    assert gh_versions and fj_versions, "Could not parse pinned uv version from CI workflows"
    assert len(set(gh_versions + fj_versions)) == 1, (
        f"Update uv version in both CI workflows together: github={sorted(set(gh_versions))} forgejo={sorted(set(fj_versions))}"
    )


def test_github_and_forgejo_jobs_stay_in_step():
    for job_name in ("lint-and-security", "test-unit", "test-playwright"):
        gh_cmds = _job_uv_commands(GITHUB_CI, job_name)
        fj_cmds = _job_uv_commands(FORGEJO_CI, job_name)
        assert gh_cmds and gh_cmds == fj_cmds, (
            f"Keep .github/workflows/ci.yml and .forgejo/workflows/ci.yml in parity for job {job_name!r}: "
            f"github={gh_cmds!r} vs forgejo={fj_cmds!r}"
        )

    gh_pins = _checkout_pins(GITHUB_CI)
    fj_pins = _checkout_pins(FORGEJO_CI)
    assert all(re.fullmatch(r"[0-9a-f]{40}", pin) for pin in gh_pins | fj_pins), (
        f"Pin actions/checkout by full commit SHA, not a tag or branch: github={sorted(gh_pins)} forgejo={sorted(fj_pins)}"
    )
    assert len(gh_pins) == 1 and gh_pins == fj_pins, (
        "Pin the same actions/checkout commit SHA in both .github/workflows/ci.yml and .forgejo/workflows/ci.yml: "
        f"github={sorted(gh_pins)} vs forgejo={sorted(fj_pins)}"
    )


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


def test_local_checks_match_both_ci_workflows(monkeypatch, tmp_path):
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
    for workflow in (GITHUB_CI, FORGEJO_CI):
        ci_cmds = [
            cmd.replace(" -p tools.ci.baseline_plugin", "")
            .replace("uv run pytest ", "uv run --group test pytest ")
            .replace("playwright install --with-deps", "playwright install --only-shell")
            for job_name in ("lint-and-security", "test-unit", "test-playwright")
            for cmd in _job_uv_commands(workflow, job_name)
        ]
        rel = workflow.relative_to(ROOT).as_posix()
        expected_local = [
            shlex.split(cmd)
            for cmd in ci_cmds
            if not cmd.startswith(ci_only_prefixes) and cmd != reverse_order_unit_cmd
        ]
        for args in expected_local:
            if args == ["uv", "build", "--wheel"]:
                args.extend(["--out-dir", output])
            elif args[-1] in ("tools/ci/check_wheel_manifest.py", "tools/ci/verify_wheel_runtime.py"):
                args.append(str(Path(output) / "downstream-1.0-py3-none-any.whl"))
        assert commands == expected_local, f"Sync tools/ci/check_local.py with {rel}"
