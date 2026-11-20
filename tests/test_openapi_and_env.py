"""Contract tests verifying generated OpenAPI schema and secret-free .env.example."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.settings import RuntimeSettings

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_openapi_describes_shipped_routes_and_auth_and_matches_committed_contract(tmp_path: Path) -> None:
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": "contract-test-app-token",
            "DOWNSTREAM_ARR_API_KEY": "contract-test-arr-key",
            "DOWNSTREAM_DATA_DIR": str(tmp_path),
            "DOWNSTREAM_CONFIG_DIR": str(tmp_path),
        }
    )
    client = TestClient(create_app(settings))
    resp = client.get("/api/v1/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()

    # Shipped routes present
    paths = schema["paths"]
    assert set(paths.keys()) == {
        "/health",
        "/api/v1/health",
        "/api/v1/system",
        "/api/v1/config",
        "/api/v1/config/schema",
        "/api/v1/secrets",
        "/api/v1/secrets/credentials/{name}",
        "/api/v1/secrets/cookies/{provider}",
        "/api/v1/secrets/cdms/{name}",
        "/api/v1/secrets/{kind}/{name}",
        "/api/v1/adapters",
        "/api/v1/adapters/{tag}/discover",
        "/api/v1/adapters/{tag}/reload",
        "/api/v1/jobs",
        "/api/v1/jobs/{job_id}",
        "/api/v1/jobs/{job_id}/retry",
        "/api/v1/arr/status",
        "/api/v1/arr/newznab",
        "/api/v1/arr/sabnzbd",
    }

    # Security schemes present and properly scoped
    schemes = schema["components"]["securitySchemes"]
    assert schemes["BearerAuth"]["type"] == "http"
    assert schemes["BearerAuth"]["scheme"] == "bearer"
    assert schemes["ArrApiKeyHeader"]["type"] == "apiKey"
    assert schemes["ArrApiKeyHeader"]["in"] == "header"
    assert schemes["ArrApiKeyHeader"]["name"] == "X-Api-Key"
    assert schemes["ArrApiKeyQuery"]["type"] == "apiKey"
    assert schemes["ArrApiKeyQuery"]["in"] == "query"
    assert schemes["ArrApiKeyQuery"]["name"] == "apikey"

    assert "security" not in paths["/health"]["get"]
    assert paths["/api/v1/health"]["get"]["security"] == [{"BearerAuth": []}]
    assert paths["/api/v1/system"]["get"]["security"] == [{"BearerAuth": []}]
    assert paths["/api/v1/config"]["get"]["security"] == [{"BearerAuth": []}]
    assert paths["/api/v1/config"]["put"]["security"] == [{"BearerAuth": []}]
    assert paths["/api/v1/config/schema"]["get"]["security"] == [{"BearerAuth": []}]
    assert paths["/api/v1/arr/status"]["get"]["security"] == [
        {"ArrApiKeyHeader": []},
        {"ArrApiKeyQuery": []},
    ]

    # Committed docs/openapi.json matches live OpenAPI output exactly
    committed_path = REPO_ROOT / "docs" / "openapi.json"
    assert committed_path.is_file(), "docs/openapi.json must be generated and committed"
    committed = json.loads(committed_path.read_text(encoding="utf-8"))
    assert committed == schema


def test_env_example_lists_variable_names_with_no_values_or_secrets() -> None:
    env_example = REPO_ROOT / ".env.example"
    assert env_example.is_file()

    seen_keys: list[str] = []
    for line_no, raw_line in enumerate(env_example.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f".env.example:{line_no} must be KEY= with no value"
        key, value = line.split("=", 1)
        assert key.isidentifier() and key == key.upper(), f"Invalid env var name {key!r}"
        assert value == "", f".env.example:{line_no} ({key}) must not contain any value or secret"
        seen_keys.append(key)

    required = {
        "PUID",
        "PGID",
        "TZ",
        "DOWNSTREAM_HOST",
        "DOWNSTREAM_PORT",
        "DOWNSTREAM_LOG_LEVEL",
        "DOWNSTREAM_DATA_DIR",
        "DOWNSTREAM_CONFIG_DIR",
        "DOWNSTREAM_DOWNLOADS_DIR",
        "DOWNSTREAM_API_TOKEN",
        "DOWNSTREAM_ARR_API_KEY",
    }
    assert required.issubset(set(seen_keys))
