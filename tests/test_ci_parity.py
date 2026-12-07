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
    script = "\n".join(
        str(step.get("run") or "") for step in data["jobs"]["test"]["steps"]
    )
    commands = []
    for raw in script.splitlines():
        line = raw.strip()
        # Forgejo has no setup-uv action, so it fetches uv in this step: every such line names /tmp/uv
        if not line or line.startswith("#") or "/tmp/uv" in line:
            continue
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


def _image_job_lines(workflow_path: Path) -> list[str]:
    """The image job's shell lines, comments dropped: a name left only in a comment does not count."""
    data = yaml.safe_load(workflow_path.read_text(encoding="utf8"))
    script = "\n".join(
        str(step.get("run") or "") for step in data["jobs"]["image"]["steps"]
    )
    return [
        re.sub(r"\s#\s.*$", "", line)
        for line in script.splitlines()
        if not line.strip().startswith("#")
    ]


def test_uv_version_matches_across_ci_and_dockerfiles():
    docker_pin = r"ghcr\.io/astral-sh/uv:([^@\s]+)(?:@(sha256:[0-9a-f]{64}))?"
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
    # comment lines dropped: a uv image named only in a comment is not used
    app_pins = re.findall(
        docker_pin,
        re.sub(r"(?m)^\s*#.*$", "", APP_DOCKERFILE.read_text(encoding="utf8")),
    )
    core_pins = re.findall(
        docker_pin,
        re.sub(r"(?m)^\s*#.*$", "", UNSHACKLE_DOCKERFILE.read_text(encoding="utf8")),
    )

    assert gh_versions and fj_versions and app_pins and core_pins, (
        "Could not parse pinned uv version from CI or Dockerfiles"
    )
    versions = {
        ".github/workflows/ci.yml": sorted(set(gh_versions)),
        ".forgejo/workflows/ci.yml": sorted(set(fj_versions)),
        "Dockerfile": sorted({v for v, _ in app_pins}),
        "docker/unshackle.Dockerfile": sorted({v for v, _ in core_pins}),
    }
    assert len({v for vs in versions.values() for v in vs}) == 1, (
        f"Update uv version in all four files together: {versions}"
    )
    digests = {d for _, d in app_pins + core_pins}
    assert "" not in digests, (
        "Pin every ghcr.io/astral-sh/uv image in the Dockerfiles by @sha256 digest"
    )
    assert len(digests) == 1, (
        f"Dockerfile and docker/unshackle.Dockerfile must pin one uv image digest: {sorted(digests)}"
    )


def test_github_and_forgejo_test_jobs_stay_in_step():
    gh_cmds = _workflow_check_commands(GITHUB_CI)
    fj_cmds = _workflow_check_commands(FORGEJO_CI)
    assert gh_cmds and gh_cmds == fj_cmds, (
        "Keep .github/workflows/ci.yml and .forgejo/workflows/ci.yml running the exact same test job commands: "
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


def test_legacy_and_downstream_commands_and_images_both_stay():
    pyproject_text = PYPROJECT.read_text(encoding="utf8")
    scripts_section = re.search(
        r"(?ms)^\[project\.scripts\]\s*\n(.*?)(?:^\[|\Z)", pyproject_text
    )
    assert scripts_section, "Missing [project.scripts] in pyproject.toml"
    scripts = dict(
        re.findall(r'^([a-z0-9_-]+)\s*=\s*"([^"]+)"', scripts_section.group(1), re.M)
    )
    assert scripts.get("downstream") == "unshacklarr.web:main", (
        "Keep the `downstream` console script in pyproject.toml [project.scripts]"
    )
    assert scripts.get("unshacklarr") == "unshacklarr.web:main", (
        "Keep the legacy `unshacklarr` console script in pyproject.toml [project.scripts] for pre-rename installs"
    )

    for workflow in (GITHUB_CI, FORGEJO_CI):
        lines = _image_job_lines(workflow)
        text = "\n".join(lines)
        rel = workflow.relative_to(ROOT).as_posix()
        # the names the build pushes: the retag lines name both too, so they do not count here
        build = "\n".join(line for line in lines if "retag.sh" not in line)
        for image_suffix in ("/downstream", "/unshacklarr"):
            assert image_suffix in build, (
                f"{rel} must build and push both downstream and legacy unshacklarr images (missing {image_suffix})"
            )
        assert re.search(r'retag\.sh\s+\S+\s+"[^"]*/downstream"', text), (
            f"{rel} must retag the downstream image on release"
        )
        assert re.search(r'retag\.sh\s+\S+\s+"[^"]*/unshacklarr"', text), (
            f"{rel} must retag the legacy unshacklarr image on release"
        )


AGENTS = ROOT / "AGENTS.md"
CHECK_COMMAND = re.compile(r"^-\s+`([^`]+)`\s*$")
# uv sync prepares the env; AGENTS.md ## Checks lists only the checks that follow it
SETUP_COMMANDS = frozenset(
    {
        "uv sync --locked --group test",
        "uv run --group test playwright install --with-deps chromium",
    }
)


def _agents_checks_section() -> str:
    text = AGENTS.read_text(encoding="utf8")
    section = re.search(r"(?ms)^## Checks\s*\n(.*?)(?:^## |\Z)", text)
    assert section, "AGENTS.md must have a ## Checks section"
    return section.group(1)


def _agents_check_commands() -> list[str]:
    """Fenced check commands under ## Checks; reject other backtick lines so they cannot hide."""
    body = _agents_checks_section()
    commands: list[str] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = CHECK_COMMAND.fullmatch(line)
        if match:
            commands.append(match.group(1))
            continue
        assert "`" not in line, (
            "AGENTS.md ## Checks: put each check on its own `- `command`` line "
            f"(no numbered lists or prose with backticks): {line!r}"
        )
    return commands


def test_agents_check_commands_run_in_both_ci_workflows():
    """AGENTS.md ## Checks and both CI test jobs list the same check commands."""
    agents_cmds = _agents_check_commands()
    assert agents_cmds, (
        "AGENTS.md ## Checks must list at least one fenced check command"
    )
    for workflow in (GITHUB_CI, FORGEJO_CI):
        ci_cmds = _workflow_check_commands(workflow)
        rel = workflow.relative_to(ROOT).as_posix()
        check_cmds = [cmd for cmd in ci_cmds if cmd not in SETUP_COMMANDS]
        assert check_cmds == agents_cmds, (
            f"Keep AGENTS.md ## Checks and {rel} in step "
            f"(after dropping setup {sorted(SETUP_COMMANDS)}): "
            f"agents={agents_cmds!r} vs ci={check_cmds!r}"
        )
