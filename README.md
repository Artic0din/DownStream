# DownStream

![Version](https://img.shields.io/badge/version-2.0.4-blue)

Unified streaming archival downloader, built-in service adapters, web UI, and Sonarr automation application.

## Package Layout

- `downstream/downloader/` — core download engine and `downstream-dl` CLI
- `downstream/services/` — 14 built-in streaming service adapters and shared `_common/` helpers (with optional override directory via `DOWNSTREAM_SERVICES_DIR` or `downstream/downloader/downstream-example.yaml`)
- `downstream/web/` — web UI, Sonarr scheduler, and `downstream` CLI

## Built-in Services (Authentication and CDM)

| Tag | Name | .wvd | .prd | Pairing | Cookies | User/Pass |
| --- | --- | --- | --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video | ✓ | ✓ | ✓ | ✓ | ✗ |
| `ATVP` | Apple TV+ | ✓ | ✓ | ✗ | ✓ | ✗ |
| `AUBC` | ABC iview | ✓ | ✗ | ✓ | ✗ | ✗ |
| `BINGE` | Binge | ✓ | ✗ | ✓ | ✗ | ✗ |
| `DSNP` | Disney+ | ✓ | ✓ | ✓ | ✗ | ✓ |
| `HAYU` | Hayu | ✓ | ✗ | ✓ | ✓ | ✗ |
| `HMAX` | HBO Max | ✓ | ✓ | ✓ | ✓ | ✗ |
| `NF` | Netflix | ✓ | ✓ | ✗ | ✓ | ✓ |
| `NINE` | 9Now | ✓ | ✓ | ✓ | ✗ | ✗ |
| `PMTP` | Paramount+ | ✓ | ✓ | ✓ | ✓ | ✗ |
| `SBS` | SBS On Demand | ✓ | ✓ | ✓ | ✗ | ✗ |
| `SEVEN` | 7plus | ✓ | ✓ | ✓ | ✓ | ✗ |
| `STAN` | Stan | ✓ | ✓ | ✓ | ✓ | ✗ |
| `TEN` | 10 Play | ✗ | ✗ | ✓ | ✗ | ✗ |

## Deployment

DownStream publishes a single `linux/amd64` container image at `ghcr.io/threadalus/downstream` with all 14 built-in adapters and pinned media tools included. Private config (`/config/downstream.yaml`), CDMs (`WVDs/`, `PRDs/`), and `Cookies/` are mounted externally at `/config`.

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for Docker Compose setup, the environment variable migration table, non-root `PUID:PGID` configuration, and rollback instructions.

## Documentation

- [API.md](API.md): control DownStream from a script or another app
- [Releases](https://github.com/threadalus/DownStream/releases) and [CHANGELOG.md](CHANGELOG.md): what changed
- [CONTRIBUTING.md](CONTRIBUTING.md): report a problem or change the code
- [SECURITY.md](SECURITY.md): report a vulnerability privately

## Licence

Licensed under **GNU General Public License v3.0 only** ([LICENSE](LICENSE)). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream copyright notices and the GPL-3.0 §5(a) modification notice.
