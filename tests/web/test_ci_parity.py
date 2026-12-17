import os
import re
import subprocess
import sys
from pathlib import Path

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


def test_github_jobs_use_one_pinned_node_and_pnpm_version(github_jobs):
    node_pins, node_versions, pnpm_pins, pnpm_versions = set(), set(), set(), set()
    for name in ("lint-and-security", "test-unit", "test-playwright"):
        steps = github_jobs[name]["steps"]
        nodes = [step for step in steps if step.get("uses", "").startswith("actions/setup-node@")]
        pnpms = [step for step in steps if step.get("uses", "").startswith("pnpm/action-setup@")]
        assert len(nodes) == 1, f"{name} must have exactly one setup-node step"
        assert len(pnpms) == 1, f"{name} must have exactly one pnpm/action-setup step"
        node_pins.add(nodes[0]["uses"])
        node_versions.add(str(nodes[0]["with"]["node-version"]))
        pnpm_pins.add(pnpms[0]["uses"])
        pnpm_versions.add(str(pnpms[0]["with"]["version"]))
    assert len(node_pins) == 1 and re.fullmatch(r"actions/setup-node@[0-9a-f]{40}", next(iter(node_pins)))
    assert len(pnpm_pins) == 1 and re.fullmatch(r"pnpm/action-setup@[0-9a-f]{40}", next(iter(pnpm_pins)))
    assert len(node_versions) == 1 and re.fullmatch(r"\d+\.\d+\.\d+", next(iter(node_versions)))
    assert len(pnpm_versions) == 1 and re.fullmatch(r"\d+\.\d+\.\d+", next(iter(pnpm_versions)))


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
    steps = github_jobs["lint-and-security"]["steps"]
    affected = next(s for s in steps if "tools/ci/check_local.py" in s.get("run", ""))
    assert "github.event_name == 'pull_request'" in affected["if"]
    assert "github.event.pull_request.base.sha" in affected["env"]["BASE"]
    assert '--base "$BASE"' in affected["run"]
    push_refs = (
        "(github.event_name == 'push' && (github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')))"
    )
    assert github_jobs["test-unit"]["if"] == f"github.event_name == 'schedule' || {push_refs}"
    assert github_jobs["test-playwright"]["needs"] == ["lint-and-security"]
    assert github_jobs["test-playwright"]["if"] == (
        f"github.event_name == 'schedule' || {push_refs} || "
        "((github.event_name == 'pull_request' || github.event_name == 'workflow_dispatch') && needs.lint-and-security.outputs.full_chromium == 'true')"
    )

    smoke = github_jobs["docker-build-and-smoke"]
    publish = github_jobs["docker-publish"]
    assert smoke["needs"] == ["lint-and-security"]
    assert publish["needs"] == ["lint-and-security", "test-unit", "test-playwright"]
    assert "needs.lint-and-security.outputs.image" in smoke["if"]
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


def test_nightly_covers_both_unit_orders_process_security_and_chromium(github_jobs):
    unit = github_jobs["test-unit"]["steps"]
    passes = [s for s in unit if "--ignore=tests/web/beta" in s.get("run", "")]
    assert [s["env"]["TZ"] for s in passes] == ["Australia/Melbourne", "UTC"]
    assert "tests/downloader tests/web tests/services" in passes[0]["run"]
    assert "tests/services tests/web tests/downloader" in passes[1]["run"]
    commands = _job_uv_commands(unit)
    assert any("check_baseline_parity.py compare" in c for c in commands)
    assert any('-m "process"' in c for c in commands)
    assert any("tests/test_container_packaging.py" in c for c in commands)
    assert any("pnpm --dir frontend run build" in str(s.get("run") or "") for s in unit)
    assert any(
        "pnpm --dir frontend run build" in str(s.get("run") or "") for s in github_jobs["test-playwright"]["steps"]
    )
    security = _job_uv_commands(github_jobs["lint-and-security"]["steps"])
    assert any("test_unified_route_auth_matrix.py" in c and "test_backup_secret_redaction.py" in c for c in security)
    assert any("tests/web/beta -q" in c for c in _job_uv_commands(github_jobs["test-playwright"]["steps"]))
    assert check_local.needs_frontend_build({"tests/web/beta/test_beta_series.py"})
    assert check_local.needs_frontend_build({"tests/web/test_web.py"})
    assert check_local.needs_frontend_build({check_local.AUTH})
    assert not check_local.needs_frontend_build({"tests/downloader/core/test_config_resolution.py"})


@pytest.mark.parametrize(
    ("changed", "expected", "excluded"),
    [
        ("docs/setup.md", set(), {"tests/"}),
        (
            "downstream/downloader/core/utils/collections.py",
            {"tests/downloader/core/test_config_resolution.py"},
            {"tests/web/"},
        ),
        (
            "README.md",
            {"tests/test_container_packaging.py", "tests/services/test_adapter_conventions.py"},
            {"tests/web/"},
        ),
        ("CHANGELOG.md", {"tests/test_container_packaging.py"}, {"tests/services/", "tests/web/"}),
        ("downstream/web/files.py", {"tests/web/test_modules.py", "tests/web/test_file_stamp.py"}, {"tests/services/"}),
        ("downstream/web/options.py", {"tests/web/test_modules.py", "tests/web/test_web.py"}, {"tests/services/"}),
        (
            "downstream/downloader/core/api/service_options.py",
            {"tests/downloader/test_client_session_auth.py"},
            {"tests/downloader/core/test_hls_keys.py"},
        ),
        (
            "downstream/downloader/core/api/session_handlers.py",
            {"tests/downloader/test_client_session_auth.py"},
            {"tests/downloader/core/test_hls_keys.py"},
        ),
        (
            "downstream/downloader/core/engine/remote_worker.py",
            {"tests/downloader/core/test_remote_worker_engine.py"},
            {"tests/downloader/core/test_hls_keys.py"},
        ),
        (
            "downstream/downloader/core/tracks/segment_store.py",
            {"tests/downloader/core/test_segment_store.py"},
            {"tests/downloader/core/test_remote_worker_engine.py"},
        ),
        (".env.example", {"tests/test_container_packaging.py"}, {"tests/web/"}),
        (
            "downstream/web/jobs.py",
            {
                "tests/web/test_startup_recovery.py",
                "tests/web/test_jobs.py",
                "tests/web/test_workers.py",
                "tests/web/test_recovery_scenarios.py",
            },
            {"tests/services/"},
        ),
        ("tests/web/test_deleted.py", set(), {"tests/"}),
        ("tests/downloader/remote/e2e/test_live_search.py", set(), {"tests/"}),
        ("tests/web/fixtures/sonarr-v5-test.json", {"tests/web/test_sonarr_events.py"}, {"tests/web/beta/"}),
        ("tests/web/test_movies.py", {"tests/web/test_movies.py"}, {"tests/web/beta/"}),
        (
            "downstream/web/static/css/catchup.css",
            {
                "tests/web/beta/test_beta_catchup_stats.py",
                "tests/web/beta/test_beta_parity_and_layout.py",
                "tests/web/test_css_hygiene.py",
            },
            {"tests/services/", "tests/downloader/", "tests/web/beta/test_beta_movies.py"},
        ),
        (
            "downstream/web/static/js/movies.js",
            {"tests/web/beta/test_beta_movies.py", "tests/web/test_js_hygiene.py"},
            {"tests/services/"},
        ),
        (
            "downstream/services/TEN/__init__.py",
            {
                "tests/services/TEN/test_ten.py",
                "tests/services/test_adapter_conventions.py",
                "tests/services/test_auth_contracts.py",
                "tests/services/test_search_contracts.py",
            },
            {"tests/services/NF/", "tests/web/"},
        ),
        (
            "downstream/downloader/core/downloaders/requests.py",
            {"tests/downloader/downloaders/test_ranges.py"},
            {"tests/services/", "tests/web/"},
        ),
        ("tools/ci/pre-push", {"tests/web/test_pre_push.py"}, {"tests/web/beta/"}),
        (
            "downstream/downloader/core/download_archive.py",
            {"tests/downloader/core/test_download_archive.py"},
            {"tests/web/", "tests/downloader/core/test_hls_keys.py"},
        ),
        ("downstream/server.py", {"tests/test_unified_route_auth_matrix.py"}, {"tests/web/beta/"}),
        (
            "frontend/src/features/inbox/InboxPage.tsx",
            {
                "tests/web/test_css_hygiene.py",
                "tests/web/test_js_hygiene.py",
                "tests/web/test_dom_xss_guard.py",
                "tests/web/beta/test_beta_navigation.py",
                "tests/web/beta/test_beta_config_and_budget.py",
                "tests/web/beta/test_beta_csp_and_xss.py",
            },
            {"tests/services/", "tests/downloader/", "tests/web/beta/test_beta_movies.py"},
        ),
        ("hatch_build.py", {"tests/test_container_packaging.py"}, {"tests/services/"}),
    ],
)
def test_affected_test_selection(changed, expected, excluded):
    selected = check_local.select_tests({changed})
    assert expected <= selected
    assert not any(path.startswith(tuple(excluded)) for path in selected)
    assert all((ROOT / path).is_file() for path in selected)


@pytest.mark.parametrize("path", ["conftest.py", "tests/conftest.py"])
def test_shared_setup_exercises_config_and_service_discovery_across_suites(path):
    selected = check_local.select_tests({path})
    assert {
        "tests/downloader/core/test_config_resolution.py",
        "tests/downloader/core/test_service_repo.py",
        "tests/services/test_adapter_conventions.py",
        "tests/web/beta/test_beta_harness.py",
    } <= selected
    assert "tests/web/beta/test_beta_movies.py" not in selected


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


def test_ci_runs_only_affected_tests_and_skips_documentation(monkeypatch, tmp_path):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["check_local.py", "--github", "--base", "base"])
    changes = {"docs/guide.md"}
    monkeypatch.setattr(check_local, "changed_files", lambda bases, new_branch: changes)
    calls = []
    monkeypatch.setattr(check_local, "run", lambda *args: calls.append(args))
    check_local.main()
    assert not calls
    assert output.read_text() == "image=false\nwheel=false\nfull_chromium=false\n"

    changes.add("tools/ci/check_wheel_manifest.py")
    check_local.main()
    assert output.read_text().endswith("image=false\nwheel=true\nfull_chromium=false\n")
    changes.clear()
    calls.clear()

    changes.update({"downstream/web/static/css/catchup.css", "tests/web/beta/test_beta_catchup_stats.py"})
    check_local.main()
    assert output.read_text().endswith("image=true\nwheel=true\nfull_chromium=false\n")
    unit, install, browser = calls
    assert "tests/web/test_css_hygiene.py" in unit
    assert "playwright" in install and "chromium" in install
    assert "no:asyncio" in browser and "no:aiohttp" in browser
    assert browser.count("tests/web/beta/test_beta_catchup_stats.py") == 1
    assert all("tests/web/beta" not in command and "tests/downloader" not in command for command in calls)

    changes.clear()
    calls.clear()
    changes.add("frontend/src/features/inbox/InboxPage.tsx")
    check_local.main()
    assert output.read_text().endswith("image=true\nwheel=true\nfull_chromium=false\n")
    assert any("tests/web/beta/test_beta_late_answers.py" in cmd and "inbox" in cmd for cmd in calls)

    changes.clear()
    calls.clear()
    changes.add("frontend/src/features/detail/DetailPage.tsx")
    check_local.main()
    assert output.read_text().endswith("image=true\nwheel=true\nfull_chromium=false\n")
    assert any("tests/web/beta/test_beta_late_answers.py" in cmd and "series/900001" in cmd for cmd in calls)

    changes.clear()
    calls.clear()
    changes.add("frontend/src/App.tsx")
    check_local.main()
    assert output.read_text().endswith("image=true\nwheel=true\nfull_chromium=true\n")
    assert not any("playwright" in cmd for cmd in calls)

    changes.clear()
    calls.clear()
    changes.add("hatch_build.py")
    check_local.main()
    assert output.read_text().endswith("image=true\nwheel=true\nfull_chromium=true\n")


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe"])
def test_downloader_preflight_rejects_missing_media_tools(monkeypatch, missing):
    monkeypatch.setattr(sys, "argv", ["check_local.py"])
    monkeypatch.setattr(
        check_local, "changed_files", lambda bases, new_branch: {"tests/downloader/core/test_ffmpeg_decodes.py"}
    )
    monkeypatch.setattr(check_local, "run", lambda *args: None)
    monkeypatch.setattr("shutil.which", lambda cmd: None if cmd == missing else "/bin/tool")
    with pytest.raises(SystemExit, match=missing):
        check_local.main()
