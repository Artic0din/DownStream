"""Fixture tests for Phase 19 (#20): state migration reconciliation, secret isolation, and parity gate."""

from __future__ import annotations

import json
from pathlib import Path

from downstream.cli import main as cli_main
from downstream.config_store import ConfigStore
from downstream.migration import (
    RETAINED_SERVICES,
    evaluate_parity_gate,
    migrate_legacy_state,
)
from downstream.secrets_store import SecretStore

VALID_WVD = b"WVD\x02" + b"\x00\x01\x02\x03" * 10
VALID_PRD_V3 = b"PRD\x03" + b"\x04\x05\x06\x07" * 10
VALID_COOKIE = (
    "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t1999999999\tsid\tsecret-cookie-val\n"
)
LEGACY_SONARR_KEY = "legacy-sonarr-secret-key-99999"
LEGACY_UNSHACKLE_KEY = "legacy-unshackle-secret-88888"

LEGACY_UNSHACKLARR_YAML = f"""
settings:
  sonarr_url: http://sonarr:8989
  sonarr_api_key: {LEGACY_SONARR_KEY}
  unshackle_url: http://unshackle:8787
  unshackle_api_key: {LEGACY_UNSHACKLE_KEY}
  downloads_at_once: 4
  min_free_gb: 12.5
  sync_every_hours: 3
  backends:
    - name: remote-1
  spoiler_free: true
  justwatch_enabled: true
  live_record: true

service_defaults:
  AUBC:
    options:
      quality: 1080p

series:
  "354308":
    service: AUBC
    title: CH1702Q005S00
    since: "2026-04-01"
    release_time: "06:00"
    season_map:
      2026: 3
    season_offset: 0
    episode_offset:
      3: -1
    episode_map:
      S03E01: S03E01
    sonarr_order: false
    join_parts: true
    spoiler_free: true
  "999001":
    service: NINE
    title: lego-masters
    release_time: "19:30"
"""

LEGACY_UNSHACKLE_YAML = """
tag: DSGRP
decryption: shaka-packager
serve:
  host: 0.0.0.0
"""


def test_migrate_legacy_state_dry_run_and_apply_preserves_series_and_isolates_secrets(tmp_path: Path) -> None:
    src_dir = tmp_path / "legacy"
    cookies_dir = src_dir / "cookies"
    cdms_dir = src_dir / "cdms"
    cookies_dir.mkdir(parents=True)
    cdms_dir.mkdir(parents=True)

    unshacklarr_cfg = src_dir / "unshacklarr.yaml"
    unshackle_cfg = src_dir / "unshackle.yaml"
    unshacklarr_cfg.write_text(LEGACY_UNSHACKLARR_YAML, encoding="utf-8")
    unshackle_cfg.write_text(LEGACY_UNSHACKLE_YAML, encoding="utf-8")
    (cookies_dir / "SEVEN.txt").write_text(VALID_COOKIE, encoding="utf-8")
    (cdms_dir / "WVDs").mkdir()
    (cdms_dir / "PRDs").mkdir()
    (cdms_dir / "WVDs" / "main_wv.wvd").write_bytes(VALID_WVD)
    (cdms_dir / "PRDs" / "samsung_electronics_co_ltd_samsung_internet_tv_2023pontusm_sl3000.prd").write_bytes(
        VALID_PRD_V3
    )

    target_dir = tmp_path / "downstream_config"

    # 1. Dry-run produces full reconciliation report without writing any target files or leaking secrets
    dry_report = migrate_legacy_state(
        unshacklarr_config=unshacklarr_cfg,
        unshackle_config=unshackle_cfg,
        cookies_dir=cookies_dir,
        cdms_dir=cdms_dir,
        target_config_dir=target_dir,
        dry_run=True,
    )
    assert dry_report.dry_run is True
    assert not target_dir.exists()
    assert dry_report.series_migrated == 2
    assert dry_report.series_missing_since == ["999001"]
    assert "backends" in dry_report.dropped_keys
    assert "spoiler_free" in dry_report.dropped_keys
    assert "justwatch_enabled" in dry_report.dropped_keys
    assert "unshackle_url" in dry_report.dropped_keys
    assert dry_report.cookies_found == ["SEVEN"]
    assert set(dry_report.cdms_found) == {
        "main_wv.wvd",
        "samsung_electronics_co_ltd_samsung_internet_tv_2023pontusm_sl3000.prd",
    }
    serialized = json.dumps(dry_report.to_dict())
    assert LEGACY_SONARR_KEY not in serialized
    assert LEGACY_UNSHACKLE_KEY not in serialized
    assert "secret-cookie-val" not in serialized

    # 2. Apply mode writes valid target config.yaml + 0600 SecretStore entries, keeping scheduler disabled
    applied = migrate_legacy_state(
        unshacklarr_config=unshacklarr_cfg,
        unshackle_config=unshackle_cfg,
        cookies_dir=cookies_dir,
        cdms_dir=cdms_dir,
        target_config_dir=target_dir,
        dry_run=False,
    )
    assert applied.dry_run is False

    cfg_text = (target_dir / "config.yaml").read_text(encoding="utf-8")
    assert LEGACY_SONARR_KEY not in cfg_text
    assert LEGACY_UNSHACKLE_KEY not in cfg_text
    assert "secret://credentials/sonarr_api_key" in cfg_text

    loaded = ConfigStore(target_dir / "config.yaml").load().config
    assert loaded["tag"] == "DSGRP"
    assert loaded["downloads"]["workers"] == 4
    assert loaded["downloads"]["min_free_gb"] == 12.5
    assert loaded["scheduler"]["enabled"] is False  # NEVER auto-enabled before cutover!
    assert loaded["scheduler"]["sync_every_hours"] == 3
    assert loaded["sonarr"]["url"] == "http://sonarr:8989"
    assert loaded["sonarr"]["api_key_ref"] == "secret://credentials/sonarr_api_key"

    # Series settings + numbering preserved; missing `since` stays None (no backfill!)
    bluey_rule = loaded["scheduler"]["series_rules"]["354308"]
    assert bluey_rule["service"] == "AUBC"
    assert bluey_rule["since"] == "2026-04-01"
    assert "spoiler_free" not in bluey_rule
    nine_rule = loaded["scheduler"]["series_rules"]["999001"]
    assert nine_rule.get("since") is None

    bluey_num = loaded["numbering"]["series_overrides"]["354308"]
    assert bluey_num["season_map"] == {"2026": 3}
    assert bluey_num["join_parts"] is True

    # Secrets migrated to 0600 SecretStore
    secrets = SecretStore(target_dir / "secrets")
    refs = {m.ref for m in secrets.list_metadata()}
    assert "secret://credentials/sonarr_api_key" in refs
    assert "secret://cookies/SEVEN" in refs
    assert "secret://cdms/main_wv" in refs
    assert "secret://cdms/samsung_electronics_co_ltd_samsung_internet_tv_2023pontusm_sl3000" in refs


def test_parity_gate_requires_all_14_retained_services_and_cli_subcommands(
    tmp_path: Path,
    capsys: object,
) -> None:
    assert len(RETAINED_SERVICES) == 14

    partial = evaluate_parity_gate({"AUBC": {"status": "passed", "evidence": "live Bluey S01E01"}})
    assert partial.ready_for_cutover is False
    assert len(partial.blocking_services) == 13

    complete_ledger = {svc: {"status": "passed", "evidence": f"live-{svc}"} for svc in RETAINED_SERVICES}
    full = evaluate_parity_gate(complete_ledger)
    assert full.ready_for_cutover is True
    assert full.blocking_services == []

    # Verify CLI `parity-check` returns 2 when incomplete and 0 when complete
    ledger_path = tmp_path / "parity.json"
    ledger_path.write_text(json.dumps({"AUBC": {"status": "passed"}}), encoding="utf-8")
    assert cli_main(["parity-check", "--ledger", str(ledger_path)]) == 2

    ledger_path.write_text(json.dumps(complete_ledger), encoding="utf-8")
    assert cli_main(["parity-check", "--ledger", str(ledger_path)]) == 0
