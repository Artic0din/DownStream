"""State-migration reconciliation and 14-service parity-gate evaluation for cutover (#20)."""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from downstream.config_store import ConfigStore
from downstream.secrets_store import CdmFormat, SecretStore, SecretValidationError

RETAINED_SERVICES: tuple[str, ...] = (
    "AUBC",
    "TEN",
    "NINE",
    "SEVEN",
    "SBS",
    "STAN",
    "BINGE",
    "HAYU",
    "AMZN",
    "ATVP",
    "DSNP",
    "HMAX",
    "NF",
    "PMTP",
)

# Explicitly dropped legacy split-process & audit-dropped keys (CFG-22, CORE-06, CORE-11, AUTO-11).
DROPPED_LEGACY_KEYS: frozenset[str] = frozenset(
    {
        "backends",
        "unshackle_url",
        "unshackle_api_key",
        "remote_services",
        "serve",
        "dashboard",
        "spoiler_free",
        "justwatch",
        "justwatch_enabled",
        "live_record",
        "language",
        "i18n",
        "terminal",
    }
)

_NUMBERING_KEYS = frozenset(
    {
        "season_map",
        "season_offset",
        "season_offset_from",
        "episode_offset",
        "episode_map",
        "sonarr_order",
        "join_parts",
        "parts",
    }
)

_SERIES_RETAINED_KEYS = frozenset(
    {
        "service",
        "title",
        "fallback",
        "options",
        "service_options",
        "since",
        "release_time",
        "release_day",
        "release_gap",
        "broadcast",
        "file_name",
        "episode_name",
        "ladder",
        "download_only",
        "audio_accept",
        "audio_prefer",
        "subs_accept",
        "notifications",
        "sonarrs",
    }
)


@dataclass(frozen=True, slots=True)
class MigrationReport:
    """Secret-free reconciliation report from dry-run or applied legacy migration."""

    dry_run: bool
    series_migrated: int
    series_missing_since: list[str] = field(default_factory=list)
    cookies_found: list[str] = field(default_factory=list)
    cdms_found: list[str] = field(default_factory=list)
    secret_refs_created: list[str] = field(default_factory=list)
    dropped_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ParityReport:
    """Cutover parity gate report across all 14 retained services."""

    ready_for_cutover: bool
    passed_services: list[str]
    blocking_services: list[str]
    details: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_secret_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_.-")
    return (cleaned or "item")[:96]


def _load_yaml_dict(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    loaded = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    return dict(loaded) if isinstance(loaded, dict) else {}


def migrate_legacy_state(
    *,
    unshacklarr_config: Path | None = None,
    unshackle_config: Path | None = None,
    cookies_dir: Path | None = None,
    cdms_dir: Path | None = None,
    target_config_dir: Path | None = None,
    dry_run: bool = True,
) -> MigrationReport:
    """Reconcile and optionally migrate retained legacy Unshacklarr/unshackle state to DownStream."""
    arr_doc = _load_yaml_dict(unshacklarr_config)
    eng_doc = _load_yaml_dict(unshackle_config)

    dropped: set[str] = set()
    warnings: list[str] = []
    secret_refs: list[str] = []
    pending_credentials: dict[str, str] = {}

    updates: dict[str, Any] = {
        "downloads": {},
        "scheduler": {"enabled": False, "series_rules": {}},
        "sonarr": {},
        "radarr": {},
        "numbering": {"series_overrides": {}},
        "drm": {},
        "adapters": {},
    }

    # 1. Legacy unshackle.yaml retained settings
    for key in eng_doc:
        if key in DROPPED_LEGACY_KEYS:
            dropped.add(key)
    if isinstance(eng_doc.get("tag"), str) and eng_doc["tag"].strip():
        updates["tag"] = eng_doc["tag"].strip()
    if eng_doc.get("decryption") in {"shaka-packager", "mp4decrypt"}:
        updates["drm"]["decryptor"] = eng_doc["decryption"]

    # 2. Legacy Unshacklarr settings section
    raw_settings = arr_doc.get("settings")
    if isinstance(raw_settings, Mapping):
        for key, value in raw_settings.items():
            if key in DROPPED_LEGACY_KEYS:
                dropped.add(str(key))
                continue
            if key == "sonarr_url" and isinstance(value, str) and value.strip():
                updates["sonarr"]["url"] = value.strip()
            elif key == "sonarr_api_key" and isinstance(value, str) and value.strip():
                updates["sonarr"]["api_key_ref"] = "secret://credentials/sonarr_api_key"
                pending_credentials["sonarr_api_key"] = value.strip()
                secret_refs.append("secret://credentials/sonarr_api_key")
            elif key == "radarr_url" and isinstance(value, str) and value.strip():
                updates["radarr"]["url"] = value.strip()
            elif key == "radarr_api_key" and isinstance(value, str) and value.strip():
                updates["radarr"]["api_key_ref"] = "secret://credentials/radarr_api_key"
                pending_credentials["radarr_api_key"] = value.strip()
                secret_refs.append("secret://credentials/radarr_api_key")
            elif key == "downloads_at_once" and isinstance(value, int):
                updates["downloads"]["workers"] = max(1, min(64, value))
            elif key == "min_free_gb" and isinstance(value, (int, float)):
                updates["downloads"]["min_free_gb"] = max(0.0, float(value))
            elif key == "sync_every_hours" and isinstance(value, int):
                updates["scheduler"]["sync_every_hours"] = max(1, min(168, value))

    # 3. Service defaults -> adapters.<TAG>
    svc_defaults = arr_doc.get("service_defaults")
    if isinstance(svc_defaults, Mapping):
        for svc_tag, raw_svc_cfg in svc_defaults.items():
            if not isinstance(raw_svc_cfg, Mapping):
                continue
            opts = raw_svc_cfg.get("options")
            updates["adapters"][str(svc_tag).upper()] = {
                "enabled": True,
                "options": dict(opts) if isinstance(opts, Mapping) else {},
            }

    # 4. Complete series rules + numbering overrides (never backfill missing `since`)
    raw_series = arr_doc.get("series")
    series_missing_since: list[str] = []
    series_count = 0
    if isinstance(raw_series, Mapping):
        for tvdb_key, raw_entry in raw_series.items():
            if not isinstance(raw_entry, Mapping):
                continue
            series_id = str(tvdb_key)
            series_count += 1
            rule_entry: dict[str, Any] = {}
            num_entry: dict[str, Any] = {}
            for k, v in raw_entry.items():
                key_str = str(k)
                if key_str in DROPPED_LEGACY_KEYS:
                    dropped.add(key_str)
                elif key_str in _NUMBERING_KEYS:
                    num_entry[key_str] = v
                elif key_str in _SERIES_RETAINED_KEYS:
                    rule_entry[key_str] = v
            if not rule_entry.get("since"):
                rule_entry["since"] = None
                series_missing_since.append(series_id)
                warnings.append(
                    f"Series {series_id} has no `since` enrollment date; kept manual-only (no backfill)."
                )
            updates["scheduler"]["series_rules"][series_id] = rule_entry
            if num_entry:
                updates["numbering"]["series_overrides"][series_id] = num_entry

    # 5. Inventory cookies & CDMs recursively (flat or nested Cookies/<SVC>/*.txt, WVDs/, PRDs/)
    cookie_files: list[tuple[str, Path]] = []
    if cookies_dir is not None and cookies_dir.is_dir():
        for fp in sorted(cookies_dir.rglob("*.txt")):
            if not fp.is_file() or fp.is_symlink():
                continue
            rel_parts = fp.relative_to(cookies_dir).parts
            raw_provider = rel_parts[0] if len(rel_parts) >= 2 else fp.stem
            cookie_files.append((_safe_secret_name(raw_provider), fp))

    cdm_files: list[tuple[str, CdmFormat, Path]] = []
    cdm_patterns: tuple[tuple[str, CdmFormat], ...] = (("*.wvd", "wvd"), ("*.prd", "prd"))
    if cdms_dir is not None and cdms_dir.is_dir():
        for ext, fmt in cdm_patterns:
            for fp in sorted(cdms_dir.rglob(ext)):
                if fp.is_file() and not fp.is_symlink():
                    cdm_files.append((_safe_secret_name(fp.stem), fmt, fp))

    if not dry_run:
        if target_config_dir is None:
            raise ValueError("target_config_dir is required when dry_run=False")
        target_config_dir.mkdir(parents=True, exist_ok=True)
        secret_store = SecretStore(target_config_dir / "secrets")
        for cred_name, cred_val in pending_credentials.items():
            secret_store.put_credential(cred_name, value=cred_val)
        for provider, fp in cookie_files:
            try:
                meta = secret_store.put_cookies(provider, fp.read_text(encoding="utf-8", errors="ignore"))
                secret_refs.append(meta.ref)
            except SecretValidationError as exc:
                warnings.append(f"Skipped cookie file {fp.name} ({provider}): {exc}")
        for cdm_name, fmt, fp in cdm_files:
            try:
                b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
                meta = secret_store.put_cdm(cdm_name, fmt, b64)
                secret_refs.append(meta.ref)
            except SecretValidationError as exc:
                warnings.append(f"Skipped CDM file {fp.name}: {exc}")

        # Remove empty dicts so unrelated sections remain clean
        pruned = {k: v for k, v in updates.items() if v != {}}
        store = ConfigStore(target_config_dir / "config.yaml")
        snap = store.load()
        store.update(snap.version, pruned)

    return MigrationReport(
        dry_run=dry_run,
        series_migrated=series_count,
        series_missing_since=sorted(series_missing_since),
        cookies_found=[provider for provider, _ in cookie_files],
        cdms_found=[fp.name for _, _, fp in cdm_files],
        secret_refs_created=sorted(set(secret_refs)),
        dropped_keys=sorted(dropped),
        warnings=warnings,
    )


def evaluate_parity_gate(ledger: Mapping[str, Mapping[str, Any]]) -> ParityReport:
    """Enforce that all 14 retained services have a manual live-check `passed` record."""
    passed: list[str] = []
    blocking: list[str] = []
    details: dict[str, str] = {}
    for svc in RETAINED_SERVICES:
        entry = ledger.get(svc) or ledger.get(svc.lower())
        status = str(entry.get("status", "missing")).lower() if isinstance(entry, Mapping) else "missing"
        details[svc] = status
        if status == "passed":
            passed.append(svc)
        else:
            blocking.append(svc)
    return ParityReport(
        ready_for_cutover=len(blocking) == 0,
        passed_services=passed,
        blocking_services=blocking,
        details=details,
    )
