# DownStream Cutover & Rollback Runbook (`#20`)

Do **not** switch live NAS traffic until the migration reconciliation dry-run and the 14-service live parity gate both pass.

## 1. Pre-cutover state migration & parity gate

1. Run a dry-run reconciliation against the existing Unshacklarr/unshackle state (read-only; prints zero secrets):
   ```sh
   downstream migrate \
     --unshacklarr-config /path/to/unshacklarr/config.yaml \
     --unshackle-config /path/to/unshackle/unshackle.yaml \
     --cookies-dir /path/to/cookies \
     --cdms-dir /path/to/cdms
   ```
2. Review `series_migrated`, `series_missing_since` (kept manual-only — never backfilled), `dropped_keys` (`CFG-22` / `AUTO-11` / split-process keys), `cookies_found`, and `cdms_found`.
3. Stage the DownStream config directory (keeps `scheduler.enabled: false` and stores all secrets as `0600` files in `secrets/`):
   ```sh
   downstream migrate \
     --unshacklarr-config /path/to/unshacklarr/config.yaml \
     --unshackle-config /path/to/unshackle/unshackle.yaml \
     --cookies-dir /path/to/cookies \
     --cdms-dir /path/to/cdms \
     --target-config-dir /path/to/downstream-config \
     --apply
   ```
4. Verify the 14-service manual live parity gate (`AUBC`, `TEN`, `NINE`, `SEVEN`, `SBS`, `STAN`, `BINGE`, `HAYU`, `AMZN`, `ATVP`, `DSNP`, `HMAX`, `NF`, `PMTP`):
   ```sh
   downstream parity-check --ledger /path/to/parity-ledger.yaml
   ```

## 2. Ordered cutover (record exact UTC timestamps at every step)

1. Confirm migration reconciliation and parity gate exit `0`.
2. Pause the legacy `Unshacklarr` scheduler and pause Sonarr/Radarr automatic grabs (RSS + automatic search); halt manual production grabs during the switch.
3. Drain all in-flight legacy downloads and Sonarr/Radarr imports.
4. Switch Sonarr and Radarr indexers (Newznab `/api/v1/arr/newznab`) and download clients (SABnzbd `/api/v1/arr/sabnzbd`) to DownStream while grabs remain paused; remove temporary test-only tag restrictions and record switch timestamps.
5. Refresh Sonarr/Radarr missing lists, set `scheduler.enabled: true` in DownStream via the Web UI, and resume `*arr` automatic grabs.
6. Retain the old stack (paused, not deleted) for **one week** after the first verified post-cutover scheduled import.

## 3. Ordered rollback

1. Pause Sonarr/Radarr automatic grabs and disable DownStream's scheduler (`scheduler.enabled: false`), indexer, and download-client grabs.
2. Drain in-flight DownStream downloads and imports.
3. Restore previous Sonarr/Radarr indexer and download-client settings while grabs stay paused.
4. Reconcile imported state and refresh Sonarr/Radarr missing lists.
5. Re-enable the legacy `Unshacklarr` scheduler and resume `*arr` grabs, leaving DownStream production grab paths disabled.
