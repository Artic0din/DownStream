"""Static and unit checks for Phase 5 container packaging artifacts (#58)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tools.ci import verify_container_runtime as vcr

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_pins_sha256_media_tools_non_root_and_healthcheck() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"FROM node:26\.14\.0-trixie-slim@sha256:([0-9a-f]{64}) AS frontend-builder", text) is not None, (
        "Missing pinned node:26.14.0-trixie-slim@sha256 digest for stage frontend-builder"
    )
    assert "COPY pyproject.toml uv.lock hatch_build.py" in text
    assert "COPY --from=frontend-builder /src/downstream/web/dist ./downstream/web/dist" in text
    for stage in ("media-tools", "builder", "runtime"):
        match = re.search(rf"FROM python:3\.13-slim-trixie@sha256:([0-9a-f]{{64}}) AS {stage}", text)
        assert match is not None, f"Missing pinned python:3.13-slim-trixie@sha256 digest for stage {stage}"
    # Pinned uv digest + SHA-256 checksums for all four media binaries.
    assert "ghcr.io/astral-sh/uv:0.13.12@sha256:" in text
    for arg in ("SHAKA_SHA256=", "DOVI_SHA256=", "HDR10PLUS_SHA256=", "BENTO4_SHA256="):
        match = re.search(rf"{arg}([0-9a-f]{{64}})", text)
        assert match is not None, f"Missing 64-hex SHA-256 pin for {arg}"
    assert "sha256sum -c -" in text
    # Runtime packages required for media processing, remote service repos, PID 1 reaping, and Melbourne tzdata.
    for pkg in ("ca-certificates", "ffmpeg", "git", "libmediainfo0v5", "mkvtoolnix", "tini", "tzdata"):
        assert pkg in text, f"Missing runtime apt package {pkg}"
    # Non-root user, read-only friendly bytecode env, healthcheck, and tini PID 1 entrypoint.
    assert "UV_PYTHON_PREFERENCE=only-system" in text
    assert "DOWNSTREAM_DOWNLOADS=/downloads" in text
    assert "USER 1000:1000" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text
    assert "TZ=Australia/Melbourne" in text
    assert "HEALTHCHECK" in text and "/health" in text
    assert 'ENTRYPOINT ["/usr/bin/tini", "-s", "--", "downstream"]' in text


def test_dockerignore_uses_allowlist_and_excludes_secrets_and_cdms() -> None:
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines[0] == "*", ".dockerignore must be allowlist-first starting with '*'"
    for allowed in (
        "!pyproject.toml",
        "!uv.lock",
        "!hatch_build.py",
        "!frontend/",
        "!frontend/**",
        "!downstream/",
        "!downstream/**",
        "!CHANGELOG.md",
    ):
        assert allowed in lines, f"Missing allowlist entry {allowed}"
    allow_all_idx = max(i for i, line in enumerate(lines) if line in ("!downstream/**", "!frontend/**"))
    for denied in (
        "frontend/node_modules/",
        "downstream/web/dist/",
        "**/*.wvd",
        "**/*.prd",
        "**/*.env",
        "**/*.pem",
        "**/*.key",
        "**/Cookies/",
        "**/downstream.yaml",
    ):
        assert denied in lines, f"Missing secret/private exclusion {denied}"
        assert lines.index(denied) > allow_all_idx, (
            f"Secret/private exclusion {denied!r} must appear AFTER '!downstream/**' and '!frontend/**' in .dockerignore"
        )


def test_compose_and_env_example_have_no_secrets_or_private_ips() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["downstream"]
    assert svc["image"] == "ghcr.io/threadalus/downstream:latest"
    assert svc["user"] == "${PUID:-1000}:${PGID:-1000}"
    assert svc["init"] is True
    assert svc["read_only"] is True
    tmpfs_entries = [str(entry) for entry in (svc.get("tmpfs") or [])]
    tmp_mounts = [entry for entry in tmpfs_entries if entry == "/tmp" or entry.startswith("/tmp:")]
    assert tmp_mounts, "docker-compose.yml must mount /tmp as tmpfs"
    tmp_opts = set(tmp_mounts[0].split(":", 1)[1].split(",")) if ":" in tmp_mounts[0] else set()
    assert {"noexec", "nosuid"}.issubset(tmp_opts), f"/tmp tmpfs mount must include noexec,nosuid (got {tmp_mounts[0]})"
    assert svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in (svc.get("security_opt") or [])
    log_opts = (svc.get("logging") or {}).get("options") or {}
    assert log_opts.get("max-size") and log_opts.get("max-file")
    assert svc["ports"] == ["${BIND_HOST:-127.0.0.1}:${PORT:-8788}:8788"], "Compose port must bind loopback by default"
    env_map = svc["environment"]
    assert env_map["HOME"] == "/data"
    assert env_map["DOWNSTREAM_CONFIG_DIR"] == "/config"
    assert env_map["DOWNSTREAM_DATA_DIR"] == "/data"
    assert env_map["DOWNSTREAM_DOWNLOADS"] == "/downloads"
    assert env_map["DOWNLOADS"] == "/downloads"

    for fname in ("docker-compose.yml", ".env.example", "Dockerfile", "docs/DEPLOYMENT.md"):
        content = (ROOT / fname).read_text(encoding="utf-8")
        assert not vcr.PRIVATE_IP_RE.search(content), f"Private IP found in {fname}"

    env_lines = [
        line.strip()
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    env_dict = dict(line.split("=", 1) for line in env_lines)
    assert env_dict["SONARR_API_KEY"] == ""
    assert env_dict["SETUP_TOKEN"] == ""


def test_verify_container_runtime_expected_services_match_wheel_manifest() -> None:
    from tools.ci import check_wheel_manifest, constants, verify_wheel_runtime

    disk_services = {
        p.name for p in (ROOT / "downstream" / "services").iterdir() if p.is_dir() and not p.name.startswith("_")
    }
    assert vcr.EXPECTED_SERVICES is constants.EXPECTED_SERVICES
    assert check_wheel_manifest.EXPECTED_SERVICES is constants.EXPECTED_SERVICES
    assert verify_wheel_runtime.EXPECTED_SERVICES is constants.EXPECTED_SERVICES
    assert set(constants.EXPECTED_SERVICES) == disk_services
    assert len(constants.EXPECTED_SERVICES) == 14


def test_verify_wheel_runtime_terminate_process_tree_posix_and_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    from tools.ci import verify_wheel_runtime as vwr

    # POSIX clean-exit path: SIGTERM followed by SIGKILL to the process group so descendants cannot outlive parent.
    posix_signals: list[tuple[int, int]] = []

    class FakePosixCleanProc:
        pid = 4321
        exited = False

        def poll(self) -> int | None:
            return 0 if self.exited else None

        def wait(self, timeout: float | None = None) -> int:
            self.exited = True
            return 0

    monkeypatch.setattr(vwr.os, "name", "posix")
    monkeypatch.setattr(vwr.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(vwr.os, "killpg", lambda pgid, sig: posix_signals.append((pgid, sig)), raising=False)
    vwr.terminate_process_tree(FakePosixCleanProc())  # type: ignore[arg-type]
    assert posix_signals == [(4321, signal.SIGTERM), (4321, signal.SIGKILL)]

    # POSIX timeout path: SIGTERM times out -> SIGKILL + final wait.
    posix_signals.clear()
    waits: list[float] = []

    class FakePosixTimeoutProc:
        pid = 4322

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            waits.append(timeout or 0)
            if len(waits) == 1:
                raise subprocess.TimeoutExpired(["downstream"], timeout or 0)
            return 0

    vwr.terminate_process_tree(FakePosixTimeoutProc())  # type: ignore[arg-type]
    assert posix_signals == [(4322, signal.SIGTERM), (4322, signal.SIGKILL)]
    assert waits == [10, 5]

    # POSIX already-exited parent: still sends SIGKILL to proc.pid group so surviving descendants die.
    posix_signals.clear()

    class FakePosixExitedParent:
        pid = 4323

        def poll(self) -> int:
            return 0

    monkeypatch.setattr(vwr.os, "getpgid", lambda _pid: (_ for _ in ()).throw(ProcessLookupError()), raising=False)
    vwr.terminate_process_tree(FakePosixExitedParent())  # type: ignore[arg-type]
    assert posix_signals == [(4323, signal.SIGKILL)]

    # Windows clean-exit path: taskkill /T runs while parent is alive so descendants are terminated too.
    win_clean_events: list[object] = []

    class FakeWinCleanProc:
        pid = 9875

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            win_clean_events.append(("wait", timeout))
            return 0

    monkeypatch.setattr(vwr.os, "name", "nt")
    monkeypatch.setattr(
        vwr.subprocess,
        "run",
        lambda cmd, **_kw: (win_clean_events.append(cmd), subprocess.CompletedProcess(cmd, 0))[1],
    )
    vwr.terminate_process_tree(FakeWinCleanProc())  # type: ignore[arg-type]
    assert win_clean_events == [["taskkill", "/T", "/PID", "9875"], ("wait", 10)]

    # Windows timeout path: taskkill /T times out -> escalates to taskkill /F /T + kill().
    win_events: list[object] = []

    class FakeWinTimeoutProc:
        pid = 9876

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            win_events.append("kill")

        def wait(self, timeout: float | None = None) -> int:
            win_events.append(("wait", timeout))
            if win_events.count(("wait", 10)) == 1 and "kill" not in win_events:
                raise subprocess.TimeoutExpired(["downstream"], timeout or 0)
            return 0

    monkeypatch.setattr(
        vwr.subprocess,
        "run",
        lambda cmd, **_kw: (win_events.append(cmd), subprocess.CompletedProcess(cmd, 0))[1],
    )
    vwr.terminate_process_tree(FakeWinTimeoutProc())  # type: ignore[arg-type]
    assert win_events == [
        ["taskkill", "/T", "/PID", "9876"],
        ("wait", 10),
        ["taskkill", "/F", "/T", "/PID", "9876"],
        "kill",
        ("wait", 5),
    ]


def test_dev_scripts_reference_current_paths_and_keep_offline_mode_offline() -> None:
    import scripts.fetch_manifest_corpus as corpus

    assert corpus.OUT == ROOT / "tests" / "downloader" / "fixtures" / "manifests"
    assert corpus.OUT.is_dir()

    for name in ("bench_suite.sh", "bench_suite.ps1"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "tests/downloader/test_downloader_leaks.py" in text
        assert "tests/test_downloader_leaks.py" not in text
        assert "npx --yes fast-cli" not in text
        assert "skipped in offline mode" in text
        assert "--offline" in text


def test_ci_only_the_publish_job_touches_the_registry_token() -> None:
    ci = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    jobs = ci["jobs"]
    publish_steps = json.dumps(jobs["docker-publish"]["steps"])
    assert "GHCR_TOKEN" in publish_steps
    assert "--password-stdin" in publish_steps
    for name, job in jobs.items():
        if name != "docker-publish":
            assert "GHCR_TOKEN" not in json.dumps(job), f"{name} must not read the registry token"

    assert "docker-publish" not in json.dumps(ci["workflows"]["nightly"])
    workflow = ci["workflows"]["ci"]
    entries = {name: opts for job in workflow["jobs"] for name, opts in job.items()}
    publish = entries["docker-publish"]
    assert publish["context"] == "downstream-ghcr"
    assert all("context" not in opts for name, opts in entries.items() if name != "docker-publish")
    assert publish["serial-group"].endswith("/ghcr-publish")
    assert publish["requires"] == ["lint-and-security", "test-unit", "test-playwright"]
    assert publish["filters"]["branches"] == {"only": "main"}
    assert publish["filters"]["tags"] == {"only": "/^v.*/"}


def test_private_ip_regex_controls() -> None:
    for private in ("10.0.0.1", "192.168.1.1", "172.16.0.1", "172.31.255.255"):
        assert vcr.PRIVATE_IP_RE.search(f"http://{private}:8788"), f"Expected match for {private}"
    for public in ("172.15.0.1", "172.32.0.1", "8.8.8.8", "127.0.0.1"):
        assert not vcr.PRIVATE_IP_RE.search(f"http://{public}:8788"), f"Unexpected match for {public}"


def _valid_image_inspect() -> dict:
    return {
        "Id": "sha256:0123456789abcdef",
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {
            "User": "1000:1000",
            "Healthcheck": {"Test": ["CMD-SHELL", "python -c 'pass'"]},
            "Env": ["HOME=/data", "TZ=Australia/Melbourne"],
        },
    }


def test_inspect_image_metadata_accepts_valid_image(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = [_valid_image_inspect()]
    monkeypatch.setattr(
        vcr,
        "_run_docker",
        lambda _args, **_kw: subprocess.CompletedProcess(["docker"], 0, stdout=json.dumps(payload), stderr=""),
    )
    info = vcr.inspect_image_metadata("downstream-ci:smoke")
    assert info["Architecture"] == "amd64"


@pytest.mark.parametrize(
    ("mutate", "expected_fragment"),
    [
        (lambda info: info.__setitem__("Os", "windows"), "Expected linux OS"),
        (lambda info: info.__setitem__("Architecture", "arm64"), "Expected amd64 architecture"),
        (lambda info: info["Config"].__setitem__("User", "0:0"), "Expected non-root default USER"),
        (lambda info: info["Config"].__setitem__("User", "root"), "Expected non-root default USER"),
        (lambda info: info["Config"].__setitem__("User", ""), "Expected non-root default USER"),
        (lambda info: info["Config"].pop("Healthcheck"), "Missing HEALTHCHECK"),
        (
            lambda info: info["Config"]["Env"].append("SONARR_API_KEY=leaked-key"),
            "Secret env var SONARR_API_KEY",
        ),
        (
            lambda info: info["Config"]["Env"].append("SETUP_TOKEN=leaked-token"),
            "Secret env var SETUP_TOKEN",
        ),
        (
            lambda info: info["Config"]["Env"].append("DOWNSTREAM_DL_API_KEY=leaked-secret"),
            "Secret env var DOWNSTREAM_DL_API_KEY",
        ),
        (
            lambda info: info["Config"]["Env"].append("SONARR_URL=http://192.168.1.50:8989"),
            "Private IP address leaked",
        ),
    ],
)
def test_inspect_image_metadata_rejects_invalid_images(
    monkeypatch: pytest.MonkeyPatch, mutate, expected_fragment: str
) -> None:
    info = _valid_image_inspect()
    mutate(info)
    monkeypatch.setattr(
        vcr,
        "_run_docker",
        lambda _args, **_kw: subprocess.CompletedProcess(["docker"], 0, stdout=json.dumps([info]), stderr=""),
    )
    with pytest.raises(AssertionError, match=expected_fragment):
        vcr.inspect_image_metadata("downstream-ci:smoke")
