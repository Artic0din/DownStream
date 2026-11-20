# Source Inventory 3: `Artic0din/Molt`

- **Repository:** `https://github.com/Artic0din/Molt` (private)
- **Pinned revision:** `1ea11d653650e0713bf8e1ab0ea5d88b5abf14b0` (`main`, clean checkout)
- **Role in consolidation:** 14 Australian and international streaming service adapters loaded by Unshackle 6, plus shared session-file safety and retry-log redaction modules.

## 1. Shared repository helpers

| File | Purpose |
| --- | --- |
| `session_files.py` | Private `0600` JSON session-file read/write, atomic flush-before-publish, exclusive cross-process session locks (60s–31m windows with cancel checks), and repository-path rejection (`ensure_outside_repository`) |
| `retry_log_filter.py` | Shared `urllib3` retry-log filter stripping query strings (signed manifests, playback/licence tokens, login params) from retry/debug logs across all services |

## 2. Service adapter matrix (14 adapters)

All 14 services implement `search()`, `get_titles()`, `get_tracks()`, and `get_chapters()`.

| Tag | Service | Lines (`__init__.py`) | Aux modules | DRM / CDM | Auth methods | Geofence | Clear / Non-CDM path | User-facing `services.<TAG>.*` keys |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video (AU Far East stack only) | 1,118 | `pairing.py` | Widevine, PlayReady | Device pairing (`session_file`), Cookies | AU stack enforced | None (DRM) | `session_file` |
| `ATVP` | Apple TV+ | 603 | — | PlayReady only | Cookies (search works unauthenticated) | Global/AU | None (DRM) | None (uses cookies) |
| `AUBC` | ABC iview | 557 | `pairing.py` | None (HLS `AES-128` segment encryption; no CDM) | Device pairing (`session_file`); catalogue, search & HLS signing are public in AU | AU | **Yes** (DRM-free / no CDM; HLS `METHOD=AES-128` public HTTPS key URI) | `session_file`, `profile_api_key` (for account pairing) |
| `BINGE` | Binge | 911 | `lease.py`, `pairing.py` | Widevine | Device pairing (`session_file`) + playback lease heartbeat (search works unauthenticated) | AU | None (DRM) | `session_file` |
| `DSNP` | Disney+ | 1,328 | `bootstrap.py`, `pairing.py`, `socks.py` | Widevine, PlayReady | Device pairing / bootstrap (`session_file`), User/Pass fallback; proactive 4h token renewal | Global/AU | None (DRM) | `session_file` |
| `HAYU` | Hayu | 706 | `pairing.py` | Widevine | Device pairing (`session_file`), Cookies (search works unauthenticated); 720p fallback on per-quality keyed 1080p | AU/Global | None (DRM) | `session_file` |
| `HMAX` | HBO Max | 1,029 | `pairing.py` | Widevine, PlayReady | Device pairing (`session_file`), Cookies; paginated seasons (>100 eps), `/mini-series/` support | AU/Global | None (DRM) | `session_file` |
| `NF` | Netflix | 1,227 | `android.py`, `msl.py` | Widevine | Cookies (required for search), User/Pass; MSL handshake signature verification, skip-marker chapters | Global/AU | None (DRM) | None (uses cookies/credentials) |
| `NINE` | 9Now | 612 | `pairing.py` | Widevine, PlayReady (only on DRM titles) | Device pairing (`session_file`; search works unauthenticated); Melbourne-time overnight air dates | AU | Partial (some titles clear; CDM needed on DRM titles) | `session_file` |
| `PMTP` | Paramount+ (INTL platform only) | 1,481 | `pairing.py` | Widevine, PlayReady | Device pairing (`session_file`), Cookies; 1 CLI option | INTL/AU | None (DRM) | `session_file` |
| `SBS` | SBS On Demand | 658 | `pairing.py` | Widevine, PlayReady (KeyOS + Google DAI) | Device pairing (`session_file`); clear stream now refused by SBS on protected titles; ad stripping | AU | Degraded (SBS refuses clear streams on protected shows like *Alone Australia*) | `session_file`, `auth_api_key` |
| `SEVEN` | 7plus | 712 | `pairing.py` | Widevine | Device pairing (`session_file`), Cookies | AU | None (DRM) | `session_file`, `api_key` |
| `STAN` | Stan | 1,857 | `pairing.py`, `session.py` | Widevine, PlayReady | Device pairing (`session_file`), Cookies; selects DRM system from loaded CDM | AU | None (DRM) | `session_file` |
| `TEN` | 10 Play | 673 | `pairing.py` | None | Device pairing (`session_file`); Google DAI HLS with ad-segment filtering | AU | **Yes** (no CDM, requires 10 Play paired session) | `session_file` |

## 3. Static `config.yaml` keys per adapter

Every adapter ships its own `config.yaml` containing public provider endpoints, headers, device fingerprints, public client identifiers, and streaming profiles (not user secrets):

- `AMZN`: `headers`, `device_type`, `pairing`, `stacks`, `endpoints`
- `ATVP`: `endpoints`
- `AUBC`: `endpoints`, `device`, `profile_url`
- `BINGE`: `client`, `auth`, `endpoints`
- `DSNP`: `endpoints`, `bamsdk`
- `HAYU`: `endpoints`, `gigya`, `mpx`
- `HMAX`: `endpoints`, `headers`, `ace_region`, `ace_tier`, `ace_flags`, `time_zone`, `pairing`, `device`
- `NF`: `certificate`, `endpoints`, `android`, `profiles` (`video`, `video_sd`, `video_hd`, `audio`, `subtitles`)
- `NINE`: `login_url`, `client_id`, `approval_url`, `brightcove`, `endpoints`
- `PMTP`: `device_type`, `user_agent_int`, `app_secret_int`, `user_agent_tv`, `device`, `pairing`, `streaming`, `regions`
- `SBS`: `endpoints`, `search_api_key`
- `SEVEN`: `endpoints`, `market_id`, `search`, `playback`
- `STAN`: `endpoints`
- `TEN`: `headers`, `endpoints`, `pairing`
