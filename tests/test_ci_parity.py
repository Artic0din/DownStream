"""Enforce repository invariants from AGENTS.md: GitHub/Forgejo CI parity, pinned uv sync, and dual names."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
GITHUB_CI = ROOT / ".github" / "workflows" / "ci.yml"
FORGEJO_CI = ROOT / ".forgejo" / "workflows" / "ci.yml"
APP_DOCKERFILE = ROOT / "Dockerfile"
UNSHACKLE_DOCKERFILE = ROOT / "docker" / "unshackle.Dockerfile"
PYPROJECT = ROOT / "pyproject.toml"


def _workflow_check_commands(workflow_path: Path) -> list[str]:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf8"))
    steps = data["jobs"]["test"]["steps"]
    tests_step = next(step for step in steps if step.get("name") == "Tests")
    commands = []
    for raw in tests_step["run"].splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("uv ", "uvx ", "TZ=")):
            commands.append(line)
    return commands


def _checkout_pins(workflow_path: Path) -> set[str]:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf8"))
    pins: set[str] = set()
    for job in data["jobs"].values():
        for step in job.get("steps") or []:
            uses = str(step.get("uses") or "")
            if uses.startswith("actions/checkout@"):
                pins.add(uses.split("@", 1)[1])
    return pins


def test_uv_version_matches_across_ci_and_dockerfiles():
    gh_match = re.search(r'uses:\s*astral-sh/setup-uv@[^\n]+\n\s+with:\n\s+version:\s*"([^"]+)"', GITHUB_CI.read_text(encoding="utf8"))
    fj_match = re.search(r"astral-sh/uv/releases/download/([^/]+)/uv-", FORGEJO_CI.read_text(encoding="utf8"))
    app_match = re.search(r"ghcr\.io/astral-sh/uv:([^@\s]+)@(sha256:[0-9a-f]{64})", APP_DOCKERFILE.read_text(encoding="utf8"))
    core_match = re.search(r"ghcr\.io/astral-sh/uv:([^@\s]+)@(sha256:[0-9a-f]{64})", UNSHACKLE_DOCKERFILE.read_text(encoding="utf8"))

    assert gh_match and fj_match and app_match and core_match, "Could not parse pinned uv version from CI or Dockerfiles"
    versions = {
        ".github/workflows/ci.yml": gh_match.group(1),
        ".forgejo/workflows/ci.yml": fj_match.group(1),
        "Dockerfile": app_match.group(1),
        "docker/unshackle.Dockerfile": core_match.group(1),
    }
    assert len(set(versions.values())) == 1, f"Update uv version in all four files together: {versions}"
    assert app_match.group(2) == core_match.group(2), (
        f"Dockerfile and docker/unshackle.Dockerfile pin different uv image digests: "
        f"{app_match.group(2)} vs {core_match.group(2)}"
    )


def test_github_and_forgejo_test_jobs_stay_in_step():
    gh_cmds = _workflow_check_commands(GITHUB_CI)
    fj_cmds = _workflow_check_commands(FORGEJO_CI)
    assert gh_cmds and gh_cmds == fj_cmds, (
        "Keep .github/workflows/ci.yml and .forgejo/workflows/ci.yml running the exact same Tests commands: "
        f"github={gh_cmds!r} vs forgejo={fj_cmds!r}"
    )

    gh_pins = _checkout_pins(GITHUB_CI)
    fj_pins = _checkout_pins(FORGEJO_CI)
    assert len(gh_pins) == 1 and gh_pins == fj_pins, (
        "Pin the same actions/checkout commit SHA in both .github/workflows/ci.yml and .forgejo/workflows/ci.yml: "
        f"github={sorted(gh_pins)} vs forgejo={sorted(fj_pins)}"
    )


def test_legacy_and_downstream_commands_and_images_both_stay():
    pyproject_text = PYPROJECT.read_text(encoding="utf8")
    scripts_section = re.search(r"(?ms)^\[project\.scripts\]\s*\n(.*?)(?:^\[|\Z)", pyproject_text)
    assert scripts_section, "Missing [project.scripts] in pyproject.toml"
    scripts = dict(re.findall(r'^([a-z0-9_-]+)\s*=\s*"([^"]+)"', scripts_section.group(1), re.M))
    assert scripts.get("downstream") == "unshacklarr.web:main", (
        "Keep the `downstream` console script in pyproject.toml [project.scripts]"
    )
    assert scripts.get("unshacklarr") == "unshacklarr.web:main", (
        "Keep the legacy `unshacklarr` console script in pyproject.toml [project.scripts] for pre-rename installs"
    )

    for workflow in (GITHUB_CI, FORGEJO_CI):
        text = workflow.read_text(encoding="utf8")
        rel = workflow.relative_to(ROOT).as_posix()
        for image_suffix in ("/downstream", "/unshacklarr"):
            assert image_suffix in text, f"{rel} must publish both downstream and legacy unshacklarr images (missing {image_suffix})"
        assert re.search(r'retag\.sh\s+\S+\s+"[^"]*/downstream"', text), f"{rel} must retag the downstream image on release"
        assert re.search(r'retag\.sh\s+\S+\s+"[^"]*/unshacklarr"', text), f"{rel} must retag the legacy unshacklarr image on release"
