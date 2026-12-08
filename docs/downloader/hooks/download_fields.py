"""MkDocs hook that renders the POST /api/download request body table from core/api/openapi.yaml.

It reads openapi.yaml with PyYAML and never imports downstream, because the docs build installs only the docs requirements.
"""

import json
from pathlib import Path
from typing import Any

import yaml

MARKER = "<!-- download-fields -->"
PAGE = "dev/rest-api/endpoints.md"
OPENAPI = Path(__file__).parents[3] / "downstream/downloader/core/api/openapi.yaml"


def request_schema() -> dict[str, Any]:
    """The JSON schema of the POST /api/download request body, read from ``openapi.yaml``."""
    spec = yaml.safe_load(OPENAPI.read_text(encoding="utf-8"))
    return spec["paths"]["/api/download"]["post"]["requestBody"]["content"]["application/json"]["schema"]


def type_text(schema: dict[str, Any]) -> str:
    if "oneOf" in schema:
        return " / ".join(type_text(option) for option in schema["oneOf"])
    if "enum" in schema:
        return ", ".join(f"`{value}`" for value in schema["enum"])
    if schema["type"] == "array":
        return type_text(schema["items"]) + "[]"
    return schema["type"] + (f" ≥ {schema['minimum']}" if "minimum" in schema else "")


def render(schema: dict[str, Any]) -> str:
    rows = ["| Field | Type | Default | Description |", "| --- | --- | --- | --- |"]
    for name, field in schema["properties"].items():
        default = "required" if name in schema.get("required", ()) else f"`{json.dumps(field.get('default'))}`"
        description = " ".join(field.get("description", "").split()).replace("|", "\\|")
        rows.append(f"| `{name}` | {type_text(field)} | {default} | {description} |")
    return "\n".join(rows)


def on_page_markdown(markdown: str, page: Any, **kwargs: Any) -> str:
    if MARKER not in markdown:
        if page.file.src_uri == PAGE:
            raise ValueError(f"{PAGE} has no {MARKER} marker for the download request table")
        return markdown
    return markdown.replace(MARKER, render(request_schema()))
