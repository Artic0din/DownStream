"""Export or verify the generated DownStream OpenAPI contract (`docs/openapi.json`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from downstream.app import create_app
from downstream.settings import RuntimeSettings

DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"


def render_openapi_json() -> str:
    """Build the OpenAPI contract deterministically without reading host secrets."""
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": "openapi-export-placeholder-token",
            "DOWNSTREAM_ARR_API_KEY": "openapi-export-placeholder-arr-key",
        }
    )
    schema = create_app(settings).openapi()
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export or verify docs/openapi.json.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Target OpenAPI JSON path.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if the target file is missing or differs from the generated contract.",
    )
    args = parser.parse_args(argv)

    rendered = render_openapi_json()
    if args.check:
        if not args.output.is_file():
            print(f"error: {args.output} does not exist; run scripts/export_openapi.py", file=sys.stderr)
            return 1
        current = args.output.read_text(encoding="utf-8")
        if current != rendered:
            print(
                f"error: {args.output} is out of date; run scripts/export_openapi.py",
                file=sys.stderr,
            )
            return 1
        print(f"ok: {args.output} matches generated OpenAPI contract")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
