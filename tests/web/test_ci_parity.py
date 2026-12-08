"""Enforce repository invariants from AGENTS.md: GitHub/Forgejo CI parity, pinned uv, and console scripts."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
GITHUB_CI = ROOT / ".github" / "workflows" / "ci.yml"
FORGEJO_CI = ROOT / ".forgejo" / "workflows" / "ci.yml"
PYPROJECT = ROOT / "pyproject.toml"
AGENTS = ROOT / "AGENTS.md"

CHECK_COMMAND = re.compile(r"^-\s+`([^`]+)`\s*$")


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


def _agents_check_commands() -> list[str]:
    text = AGENTS.read_text(encoding="utf8")
    section = re.search(r"(?ms)^## Checks\s*\n(.*?)(?:^## |\Z)", text)
    assert section, "AGENTS.md must have a ## Checks section"
    commands: list[str] = []
    for raw in section.group(1).splitlines():
        line = raw.strip()
        if not line:
            continue
        match = CHECK_COMMAND.fullmatch(line)
        if match:
            commands.append(match.group(1))
            continue
        assert "`" not in line, f"AGENTS.md ## Checks: put each check on its own `- `command`` line: {line!r}"
    return commands


def test_agents_check_commands_run_in_both_ci_workflows():
    agents_cmds = _agents_check_commands()
    assert agents_cmds, "AGENTS.md ## Checks must list at least one fenced check command"
    # CI-only setup/artifact steps and the second TZ=UTC reverse-order full-suite pass
    # (which compares baseline_plugin JSON artifacts across Melbourne vs UTC) are omitted
    # from AGENTS.md ## Checks so local checks stay single-pass.
    ci_only_prefixes = (
        "uv sync ",
        "uv run python -c ",
        "uv run --group test playwright install",
        "uv run python tools/ci/check_baseline_parity.py",
    )
    reverse_order_unit_cmd = (
        "uv run pytest -c pyproject.toml -n auto --dist loadfile "
        "tests/services tests/web tests/downloader "
        '--ignore=tests/web/beta -m "not live and not slow and not process" -q'
    )
    for workflow in (GITHUB_CI, FORGEJO_CI):
        ci_cmds = [
            cmd.replace(" -p tools.ci.baseline_plugin", "")
            for job_name in ("lint-and-security", "test-unit", "test-playwright")
            for cmd in _job_uv_commands(workflow, job_name)
        ]
        rel = workflow.relative_to(ROOT).as_posix()
        expected_local = [
            cmd for cmd in ci_cmds if not cmd.startswith(ci_only_prefixes) and cmd != reverse_order_unit_cmd
        ]
        for cmd in agents_cmds:
            assert cmd in expected_local, f"{rel} missing local check from AGENTS.md (or check is CI-only): {cmd!r}"
        for cmd in expected_local:
            assert cmd in agents_cmds, f"AGENTS.md ## Checks missing local CI check from {rel}: {cmd!r}"
