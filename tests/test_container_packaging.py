"""Static and unit checks for Phase 5 container packaging artifacts (#58)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from tools.ci import verify_container_runtime as vcr

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_pins_sha256_media_tools_non_root_and_healthcheck() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.13-slim-trixie AS media-tools" in text
    assert "FROM python:3.13-slim-trixie AS builder" in text
    assert "FROM python:3.13-slim-trixie AS runtime" in text
    # Pinned uv digest + SHA-256 checksums for all four media binaries.
    assert "ghcr.io/astral-sh/uv:0.13.12@sha256:" in text
    for arg in ("SHAKA_SHA256=", "DOVI_SHA256=", "HDR10PLUS_SHA256=", "BENTO4_SHA256="):
        match = re.search(rf"{arg}([0-9a-f]{{64}})", text)
        assert match is not None, f"Missing 64-hex SHA-256 pin for {arg}"
    assert "sha256sum -c -" in text
    # Runtime packages required for media processing and Melbourne tzdata.
    for pkg in ("ca-certificates", "ffmpeg", "libmediainfo0v5", "mkvtoolnix", "tzdata"):
        assert pkg in text, f"Missing runtime apt package {pkg}"
    # Non-root user, read-only friendly bytecode env, healthcheck, and entrypoint.
    assert "UV_PYTHON_PREFERENCE=only-system" in text
    assert "DOWNSTREAM_DOWNLOADS=/downloads" in text
    assert "USER 1000:1000" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text
    assert "TZ=Australia/Melbourne" in text
    assert "HEALTHCHECK" in text and "/health" in text
    assert 'ENTRYPOINT ["downstream"]' in text


def test_dockerignore_uses_allowlist_and_excludes_secrets_and_cdms() -> None:
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines[0] == "*", ".dockerignore must be allowlist-first starting with '*'"
    for allowed in ("!pyproject.toml", "!uv.lock", "!downstream/", "!downstream/**", "!CHANGELOG.md"):
        assert allowed in lines, f"Missing allowlist entry {allowed}"
    allow_all_idx = lines.index("!downstream/**")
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
    assert any("127.0.0.1" in str(p) for p in svc["ports"]), "Compose port must bind loopback by default"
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
    assert "github.event_name == 'push'" in publish_job["if"]
