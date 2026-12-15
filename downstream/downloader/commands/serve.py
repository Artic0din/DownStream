"""Standalone ``downstream-dl serve`` CLI adapter over :mod:`downstream.downloader.core.server_runtime`."""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import datetime
from typing import Any

import click
from aiohttp import web

from downstream.downloader.core import binaries
from downstream.downloader.core import session as http_session
from downstream.downloader.core.api import cors_middleware, no_5xx_middleware, setup_routes
from downstream.downloader.core.api.compression import compression_middleware
from downstream.downloader.core.api.auth_policy import dashboard_key, server_account_regions
from downstream.downloader.core.api.stats import cdm_log_middleware, ring, stats, stats_middleware
from downstream.downloader.core.config import config
from downstream.downloader.core.console import console
from downstream.downloader.core.constants import HTTP_LOGGERS, context_settings
from downstream.downloader.core.downloaders import format_speed, parse_speed_limit
from downstream.downloader.core.server_runtime import (
    RESTART_KEYS,
    MaskAccessKey,
    ServerRuntime,
    ServerRuntimeOptions,
    install_access_key_mask,
    install_service_refresh,
    install_session_store,
    make_api_auth_middleware,
    make_dashboard_auth_middleware,
    make_integrated_auth_middleware,
    mount_playready_subapp,
    mount_widevine_routes,
)

# Preserve private aliases imported by unit tests.
_MaskAccessKey = MaskAccessKey
_install_session_store = install_session_store

log = logging.getLogger("serve")

__all__ = (
    "RESTART_KEYS",
    "_MaskAccessKey",
    "_install_session_store",
    "reload_config",
    "serve",
)


def reload_config(app: web.Application, *, no_key: bool, serve_widevine: bool, serve_playready: bool) -> bool:
    """Re-read ``downstream.yaml`` and atomically swap it into ``app``; return True when applied."""
    runtime = app.get("server_runtime")
    if not isinstance(runtime, ServerRuntime):
        runtime = ServerRuntime.for_existing_app(
            app,
            no_key=no_key,
            serve_widevine=serve_widevine,
            serve_playready=serve_playready,
            require_api_secret=not no_key,
            logger=log,
        )
    return runtime.reload_from_path(logger=log).applied


@click.command(
    short_help="Serve your Local Widevine/PlayReady Devices and REST API for Remote Access.",
    context_settings=context_settings,
)
@click.option("-h", "--host", type=str, default="127.0.0.1", help="Host to serve from.")
@click.option("-p", "--port", type=int, default=8786, help="Port to serve from.")
@click.option("--caddy", is_flag=True, default=False, help="Also serve with Caddy.")
@click.option(
    "--api-only", is_flag=True, default=False, help="Serve only the REST API, not pywidevine/pyplayready CDM."
)
@click.option(
    "--cdm-only",
    is_flag=True,
    default=False,
    help="Serve only the pywidevine/pyplayready CDM endpoints (plus health and the dashboard), not the REST API.",
)
@click.option("--no-widevine", is_flag=True, default=False, help="Disable Widevine CDM endpoints.")
@click.option("--no-playready", is_flag=True, default=False, help="Disable PlayReady CDM endpoints.")
@click.option("--no-key", is_flag=True, default=False, help="Disable API key authentication (allows all requests).")
@click.option(
    "--debug-api",
    is_flag=True,
    default=False,
    help="Include technical debug information (tracebacks, stderr) in API error responses.",
)
@click.option(
    "--debug",
    is_flag=True,
    default=False,
    help="Enable debug logging for API operations.",
)
@click.option(
    "--remote-only",
    is_flag=True,
    default=False,
    help="Only expose the remote session routes (health, services, search, session, tunnel).",
)
@click.option(
    "-q",
    "--quiet",
    is_flag=True,
    default=False,
    help="Headless mode: no banner and no Rich output, plain log lines on stderr.",
)
def serve(
    host: str,
    port: int,
    caddy: bool,
    api_only: bool,
    cdm_only: bool,
    no_widevine: bool,
    no_playready: bool,
    no_key: bool,
    debug_api: bool,
    debug: bool,
    remote_only: bool,
    quiet: bool,
) -> None:
    """
    Serve your Local Widevine and PlayReady Devices and REST API for Remote Access.

    \b
    CDM ENDPOINTS:
    - Widevine: /{device}/open, /{device}/close/{session_id}, and others
    - PlayReady: /playready/{device}/open, /playready/{device}/close/{session_id}, and others

    \b
    You may serve with Caddy at the same time with --caddy. You can use Caddy
    as a reverse-proxy to serve with HTTPS. The config used will be the Caddyfile
    next to the downstream config.

    \b
    DEVICE CONFIGURATION:
    WVD files are auto-loaded from the WVDs directory, PRD files from the PRDs directory.
    Configure user access in downstream.yaml:

    \b
    serve:
      api_secret: "your-api-secret"
      users:
        your-secret-key:
          devices: ["device_name"]  # Widevine devices
          playready_devices: ["device_name"]  # PlayReady devices
          username: user
    """
    http_session.record_bodies = False

    if quiet:
        logging.basicConfig(
            force=True,
            level=logging.DEBUG if debug else logging.INFO,
            format="%(asctime)s %(name)s %(levelname)s %(message)s",
            stream=sys.stderr,
        )
        console.quiet = True
        if not debug:
            for handler in logging.getLogger().handlers:
                handler.addFilter(lambda record: record.name != "aiohttp.access")
        if debug:
            log_path = config.directories.logs / config.filenames.log.format(
                name="serve", time=datetime.now().strftime("%Y%m%d-%H%M%S")
            )
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(log_path, encoding="utf-8")
            file_handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
            logging.getLogger().addHandler(file_handler)
            log.info("Writing log to %s", log_path)
    elif debug:
        logging.getLogger().setLevel(logging.DEBUG)
    if debug:
        log.info("Debug logging enabled for API operations")
    elif not quiet:
        logging.getLogger("api").setLevel(logging.WARNING)
        logging.getLogger("api.remote").setLevel(logging.WARNING)

    ring.setFormatter(logging.Formatter("%(message)s"))
    ring.addFilter(
        lambda record: (
            record.levelno > logging.DEBUG
            or not (record.name == "RnetSession" or record.name.split(".")[0] in HTTP_LOGGERS)
        )
    )
    if not debug:
        ring.addFilter(lambda record: record.name != "aiohttp.access")
    logging.getLogger().addHandler(ring)
    install_access_key_mask()

    if no_key:
        log.warning("Running with --no-key: Authentication is DISABLED for all API endpoints!")
    if debug_api:
        log.warning("Running with --debug-api: Error responses will include technical debug information!")
    if api_only and (no_widevine or no_playready):
        raise click.ClickException("Cannot use --api-only with --no-widevine or --no-playready.")
    if cdm_only and (api_only or remote_only):
        raise click.ClickException("Cannot use --cdm-only with --api-only or --remote-only.")

    if caddy:
        if not binaries.Caddy:
            raise click.ClickException('Caddy executable "caddy" not found but is required for --caddy.')
        caddy_p: subprocess.Popen[Any] | None = subprocess.Popen(
            [binaries.Caddy, "run", "--config", str(config.directories.user_configs / "Caddyfile")]
        )
    else:
        caddy_p = None

    try:
        effective_remote_only = remote_only or bool((config.serve or {}).get("remote_only", False))
        effective_api_only = api_only or effective_remote_only
        effective_cdm_only = cdm_only and not effective_remote_only
        serve_widevine = not effective_api_only and not no_widevine
        serve_playready = not effective_api_only and not no_playready
        startup_dashboard = bool(dashboard_key())

        try:
            runtime = ServerRuntime(
                ServerRuntimeOptions(
                    no_key=no_key,
                    require_api_secret=not no_key,
                    validate_server_accounts=not effective_cdm_only,
                    strict_devices=True,
                    remote_only=remote_only,
                    cdm_only=effective_cdm_only,
                    serve_widevine=serve_widevine,
                    serve_playready=serve_playready,
                    enable_docs=not (effective_remote_only or effective_cdm_only),
                    enable_dashboard=startup_dashboard,
                    restart_on_last_playready_removed=True,
                ),
                logger=log,
                strict_startup=True,
                log_policies=True,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc

        stats.host, stats.port = host, port
        stats.mode = (
            "remote_only"
            if runtime.remote_only
            else "api_only"
            if effective_api_only
            else "cdm_only"
            if effective_cdm_only
            else "full"
        )
        dashboard = runtime.dashboard_enabled
        if dashboard:
            log.info("Server dashboard endpoints available at http://%s:%s/api/dashboard/", host, port)
        elif quiet:
            log.info("Server dashboard disabled: set serve.dashboard.key in downstream.yaml to enable it")

        if not effective_cdm_only:
            global_speed_limit = parse_speed_limit(runtime.raw_serve.get("global_speed_limit"))
            if global_speed_limit:
                log.info(
                    "Global speed limit: %s (split evenly across job slots)",
                    format_speed(global_speed_limit),
                )
            global_services = runtime.raw_serve.get("services")
            if global_services:
                log.info("Global service allowlist: %s", ", ".join(global_services))
            for tag in runtime.server_accounts:
                regions = server_account_regions(tag) or {}
                covered = list(regions.get("regions") or []) + (["global"] if regions.get("global") else [])
                log.info("Server accounts for %s: %s", tag, ", ".join(covered))
            from downstream.downloader.core.vaults import flag_stores

            if config.key_vaults and not flag_stores(config.key_vaults):
                log.warning(
                    "No SQLite key vault configured: a content key a remote client proves wrong cannot be flagged"
                )

        base_middlewares: list[Any] = [cors_middleware, no_5xx_middleware, stats_middleware]
        dash_auth = make_dashboard_auth_middleware(prefix_only=True)
        playready_app: web.Application | None = None

        if effective_api_only:
            log.info("Starting REST API server (pywidevine/pyplayready CDM disabled)")
            middlewares: list[Any] = [
                *base_middlewares,
                dash_auth,
                *([] if no_key else [make_api_auth_middleware(no_key=False, skip_dashboard_prefix=True)]),
                compression_middleware,
            ]
            app = web.Application(middlewares=middlewares)
        else:
            cdm_parts = []
            if serve_widevine:
                cdm_parts.append("pywidevine CDM")
            if serve_playready:
                cdm_parts.append("pyplayready CDM")
            log.info("Starting integrated server (%s + REST API)", " + ".join(cdm_parts))
            middlewares = [
                *base_middlewares,
                cdm_log_middleware,
                dash_auth,
                *([] if no_key else [make_integrated_auth_middleware(serve_playready=runtime.playready_enabled)]),
                compression_middleware,
            ]
            app = web.Application(middlewares=middlewares)

        app["config"] = runtime.serve_config
        app["debug_api"] = debug_api

        if effective_cdm_only:
            from downstream.downloader.core import services

            services.load_all()
        else:
            install_session_store(app)
            install_service_refresh(app, runtime.refresh_interval, logger=log, eager_load=True)
        runtime.install_sighup_reload(app, logger=log)

        if not effective_api_only:
            if serve_widevine:
                mount_widevine_routes(app, guard_ui_prefixes=False)
            if runtime.playready_enabled:
                playready_app = mount_playready_subapp(app, runtime.playready_config, no_key=no_key, isolated=False)
                log.info("PlayReady CDM endpoints available at http://%s:%s/playready/", host, port)
            elif serve_playready:
                log.info("No PlayReady devices found, skipping PlayReady CDM endpoints")

        setup_routes(
            app,
            remote_only=runtime.remote_only,
            dashboard=dashboard,
            cdm_only=effective_cdm_only,
            docs=runtime.docs_enabled,
        )
        runtime.attach(
            app,
            playready_app=playready_app,
            widevine_mounted=serve_widevine,
            playready_mounted=playready_app is not None,
            dashboard_mounted=dashboard,
            engine=app.get("engine"),
        )

        if not effective_api_only and serve_widevine:
            log.info("Widevine CDM endpoints available at http://%s:%s/{device}/open", host, port)
        if effective_cdm_only:
            log.info("REST API disabled (--cdm-only): only /api/health and the dashboard answer under /api/")
        elif runtime.remote_only:
            log.info("Remote service endpoints available at http://%s:%s/api/session/", host, port)
        else:
            log.info("REST API endpoints available at http://%s:%s/api/", host, port)
            log.info("Swagger UI available at http://%s:%s/api/docs/", host, port)
        log.info("(Press CTRL+C to quit)")
        web.run_app(app, host=host, port=port, print=None)
    finally:
        if caddy_p:
            caddy_p.kill()
