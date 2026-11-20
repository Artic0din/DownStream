"""Process entrypoint for running the DownStream HTTP server and migration/parity CLI tools."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn
from ruamel.yaml import YAML

from downstream.app import create_app
from downstream.logging import build_uvicorn_log_config
from downstream.migration import evaluate_parity_gate, migrate_legacy_state
from downstream.settings import RuntimeSettings, StartupConfigError


def _run_server() -> int:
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


def _run_migrate(args: argparse.Namespace) -> int:
    report = migrate_legacy_state(
        unshacklarr_config=Path(args.unshacklarr_config) if args.unshacklarr_config else None,
        unshackle_config=Path(args.unshackle_config) if args.unshackle_config else None,
        cookies_dir=Path(args.cookies_dir) if args.cookies_dir else None,
        cdms_dir=Path(args.cdms_dir) if args.cdms_dir else None,
        target_config_dir=Path(args.target_config_dir) if args.target_config_dir else None,
        dry_run=not bool(args.apply),
    )
    print(json.dumps(report.to_dict(), indent=2))
    return 0


def _run_parity_check(args: argparse.Namespace) -> int:
    ledger_path = Path(args.ledger)
    raw = YAML(typ="safe").load(ledger_path.read_text(encoding="utf-8"))
    ledger = raw if isinstance(raw, dict) else {}
    report = evaluate_parity_gate(ledger)
    print(json.dumps(report.to_dict(), indent=2))
    return 0 if report.ready_for_cutover else 2


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch `migrate` / `parity-check` subcommands or start the Uvicorn ASGI server."""
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        return _run_server()

    parser = argparse.ArgumentParser(prog="downstream")
    sub = parser.add_subparsers(dest="command")

    p_mig = sub.add_parser("migrate", help="Reconcile/migrate legacy Unshacklarr/unshackle state")
    p_mig.add_argument("--unshacklarr-config", default=None)
    p_mig.add_argument("--unshackle-config", default=None)
    p_mig.add_argument("--cookies-dir", default=None)
    p_mig.add_argument("--cdms-dir", default=None)
    p_mig.add_argument("--target-config-dir", default=None)
    p_mig.add_argument("--apply", action="store_true", help="Write target files (default is dry-run)")

    p_par = sub.add_parser("parity-check", help="Evaluate the 14-service cutover parity gate")
    p_par.add_argument("--ledger", required=True, help="Path to YAML/JSON parity ledger")

    parsed = parser.parse_args(args_list)
    if parsed.command == "migrate":
        return _run_migrate(parsed)
    if parsed.command == "parity-check":
        return _run_parity_check(parsed)
    return _run_server()


if __name__ == "__main__":
    raise SystemExit(main())
