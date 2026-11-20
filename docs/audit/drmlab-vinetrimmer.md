# Source Inventory 5: Local DRMLAB `vinetrimmer` Reference

- **Artifact:** Local directory `DRMLAB v3.1.8-2.WV` (stored under `Molt/reference/drmlab-3.1.8/DRMLAB v3.1.8-2.WV`, outside git tracking)
- **Pinned artifact identity:** 13 files (excluding `.DS_Store` and `__pycache__`), deterministic tree SHA-256 `d9824761c54dad3ff02930b683740db8e16da45241739eb403d6a35866a8e186` (computed over sorted relative paths as `SHA256(concat(relpath + NUL + file_bytes + NUL))`)
- **Role in consolidation:** Secondary reference for provider-specific playback techniques and options not yet mirrored in Molt or `unshackle`.

## 1. Exact artifact scope and coverage boundary

This local reference is **not** a complete `vinetrimmer` core checkout.
It contains 13 files only:

- `pyproject.toml` (`sha256:9cacad76aea2`, Poetry manifest referencing local `./scripts/subby` and `./scripts/pyplayready-0.6.0`, which are absent from this archive)
- `How.to.use.txt` (`sha256:f19d26685cc5`) and `DisneyPlus how to use.txt` (`sha256:09b086819e5f`)
- 5 Windows `.bat` wrappers (`download.Amazon.bat`, `download.AppleTVPlus.bat`, `download.DisneyPlus.bat`, `download.ParamountPlus.bat`, `download.Stan.bat`)
- `vinetrimmer/config/services/amazon.yml` (`sha256:600e6df6a08e`)
- 4 Python service modules under `vinetrimmer/services/`:
  - `amazon.py` (1,964 lines, `sha256:44239bfe11a4`)
  - `disneyplus.py` (1,069 lines, `sha256:dde38878bf57`)
  - `paramountplus.py` (467 lines, `sha256:e074bfec1f42`)
  - `stan.py` (333 lines, `sha256:38c9468caf47`)

**Scope boundary recorded explicitly:** `vinetrimmer` core (`vinetrimmer/vinetrimmer.py`, `vinetrimmer/objects/`, `vinetrimmer/utils/`, `vinetrimmer/vinetrimmer.yml`, `scripts/subby`, `scripts/pyplayready-0.6.0`, and `appletvplus.py`) is **absent** from `DRMLAB v3.1.8-2.WV`.
No coverage is assumed for absent core files; only the 13 present files were audited.

## 2. Capabilities and options present in the 4 service modules & usage docs

| Area | Source file | Capability / Option | Comparison vs `Molt` / `unshackle` |
| --- | --- | --- | --- |
| Amazon Prime Video | `vinetrimmer/services/amazon.py`, `vinetrimmer/config/services/amazon.yml` | Multi-bitrate (`--bitrate CBR|CVBR`), audio manifest (`--amanifest`), CDN selection (`--cdn`), `--player html5`, `--vquality`, `--aquality`, `--single`, `--no_true_region`, `playbackEnvelope` session management, `generate_nerid()`, large marketplace/device catalog in `amazon.yml` | Molt's `AMZN` is intentionally scoped to Australia (Far East stack) and simplified; DRMLAB's `playbackEnvelope` / `CBR|CVBR` / CDN selection are useful reference techniques if AU 4K/bitrate gaps arise |
| Disney+ | `vinetrimmer/services/disneyplus.py`, `DisneyPlus how to use.txt` | `--imax` (IMAX Enhanced preference), `--remastered-ar` (Remastered Aspect Ratio preference), `-ext`/`--extras` (list/download extras), version listing (`-versions`), OTP auth action flow (`_request_otp`, `_auth_action_with_otp`), profile switching (`_switch_profile`) | Extras (`--extras`), IMAX Enhanced (`--imax`), and remastered aspect ratio (`--remastered-ar`) are distinct provider options not exposed as CLI flags in Molt's `DSNP` |
| Paramount+ | `vinetrimmer/services/paramountplus.py` | `-m`/`--movie` flag, bearer login (`get_barrear`), subscription check (`is_subscribed`), movie/show metadata & licence flow | Superseded by Molt's `PMTP` (1,481 lines, INTL Android/TV pairing + Irdeto session token + cookie fallback + dual Widevine/PlayReady) |
| Stan | `vinetrimmer/services/stan.py` | `--device-type tv|web`, `--vquality uhd|hd`, TV token & cookie check | Superseded by Molt's `STAN` (1,857 lines, full TV pairing, session lock, CDM-driven Widevine/PlayReady selection) |
| PlayReady `.prd` reprovisioning | `How.to.use.txt` (step 7) | Describes automatic hourly `.prd` reprovisioning from a device folder containing `bgroupcert.dat` and `zgpriv.dat` | Already covered conceptually by `unshackle` `/api/cdm/devices/reprovision` and `Unshacklarr` CDM reprovision UI |
| Windows `.bat` wrappers | `download.*.bat` | Interactive Windows batch launchers for Poetry `vt dl` | Not applicable to a Linux Docker application (`drop`) |
