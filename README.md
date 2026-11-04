# Unshackle services

Private provider adapters for Unshackle 6.

This repository keeps provider-specific code behind Unshackle's service interface so the core can follow upstream.
It replaces the service portion of the archived `Artic0din/unshackled` integration repository.
No adapters have been imported yet; [issue #1](https://github.com/Artic0din/unshackle-services/issues/1) tracks the migration.

## Service inventory

| Tag | Provider | Migration source | Status |
| --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video | `n0stal6ic/unshackle-services` plus retained local fixes | Existing adapter to port |
| `ATV` | Apple TV | TwinVine-derived private adapter | Existing adapter to port |
| `BINGE` | Binge Australia | `Artic0din/unshackled` | Existing adapter to port |
| `HMAX` | HBO Max | `n0stal6ic/unshackle-services` plus retained local fixes | Existing adapter to port |
| `NF` | Netflix | TwinVine-derived private adapter | Existing adapter to port |
| `NINE` | 9Now | `Artic0din/unshackled` | Existing adapter to port |
| `PMTP` | Paramount+ Australia | `Artic0din/unshackled` | Existing adapter to port |
| `STAN` | Stan Australia | `Artic0din/unshackled` | Existing adapter to port |
| `TEN` | 10 Play | `unshackle-dl/community-services` plus retained local fixes | Existing adapter to port |
| `SEVEN` | 7plus | Public adapter and extractor candidates | Source and licence audit |
| `AUBC` | ABC iview | Public adapter and extractor candidates | Source and licence audit |
| `SBS` | SBS On Demand | Public adapter and extractor candidates | Source and licence audit |

## Unshackle configuration

Unshackle 6 can clone this private repository through the Git credential helper already configured on the machine.

```yaml
directories:
  services:
    - Artic0din/unshackle-services
```

Each provider lives in a folder matching its service class and tag, such as `NINE/__init__.py` defining `class NINE`.
The first configured source defining a tag wins.

## Source policy

Verify provenance and reuse permission before importing code.
Treat repositories without an explicit licence as research references only.
Preserve required attribution and third-party notices with each adapter.
Do not copy credentials, cookies, signed URLs, content keys, device material, downloaded media, or private runtime configuration into Git.

## Validation

Each adapter needs focused synthetic tests against the selected Unshackle 6 revision.
Live checks must report catalogue, track discovery, licence acquisition, complete download, and playback evidence separately.
A successful import or manifest response does not establish account, device, or full-download readiness.
