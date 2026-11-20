"""Process entrypoint for running the DownStream HTTP server."""

from __future__ import annotations

import sys

import uvicorn

from downstream.app import create_app
from downstream.logging import build_uvicorn_log_config
from downstream.settings import RuntimeSettings, StartupConfigError


def main() -> int:
    """Validate runtime settings and start the Uvicorn ASGI server."""
    try:
        settings = RuntimeSettings.from_env()
        settings.validate_writable_runtime_dirs()
    except StartupConfigError as exc:
        print(f"[downstream] startup error: {exc}", file=sys.stderr)
        return 2

    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        log_config=build_uvicorn_log_config(settings.log_level),
        access_log=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
