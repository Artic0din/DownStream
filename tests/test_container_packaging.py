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
    for allowed in ("!pyproject.toml", "!uv.lock", "!downstream/", "!downstream/**", "!CHANGELOG.md"):
        assert allowed in lines, f"Missing allowlist entry {allowed}"
    allow_all_idx = max(i for i, line in enumerate(lines) if line == "!downstream/**")
    for denied in ("**/*.wvd", "**/*.prd", "**/*.env", "**/*.pem", "**/*.key", "**/Cookies/", "**/downstream.yaml"):
        assert denied in lines, f"Missing secret/private exclusion {denied}"
        assert lines.index(denied) > allow_all_idx, (
            f"Secret/private exclusion {denied!r} must appear AFTER '!downstream/**' in .dockerignore"
        )


def test_compose_and_env_example_have_no_secrets_or_private_ips() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = compose["services"]["downstream"]
    assert svc["image"] == "ghcr.io/artic0din/downstream:latest"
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
    from tools.ci.check_wheel_manifest import EXPECTED_SERVICES as WHEEL_SERVICES

    assert set(vcr.EXPECTED_SERVICES) == set(WHEEL_SERVICES)
    assert len(vcr.EXPECTED_SERVICES) == 14


def test_ci_pr_docker_job_has_read_only_permissions() -> None:
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    smoke_job = ci["jobs"]["docker-build-and-smoke"]
    assert smoke_job["permissions"] == {"contents": "read"}
    publish_job = ci["jobs"]["docker-publish"]
    assert publish_job["permissions"] == {"contents": "read", "packages": "write"}
    assert publish_job["concurrency"] == {
        "group": "ghcr-publish",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "github.event_name == 'push'" in publish_job["if"]
    for job_name, job in (("docker-build-and-smoke", smoke_job), ("docker-publish", publish_job)):
        checkout = next((s for s in job["steps"] if "actions/checkout" in str(s.get("uses", ""))), None)
        assert checkout is not None, f"{job_name} missing checkout step"
        assert (checkout.get("with") or {}).get("persist-credentials") is False, (
            f"{job_name} checkout must set persist-credentials: false"
        )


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
