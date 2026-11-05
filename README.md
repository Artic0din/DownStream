# Unshackle services

Private provider adapters for Unshackle 6.

This repository keeps provider-specific code behind Unshackle's service interface so the core can follow upstream.
It replaces the service portion of the archived `Artic0din/unshackled` integration repository.
No adapters have been imported yet; [issue #1](https://github.com/Artic0din/unshackle-services/issues/1) tracks the migration.

## Service inventory

The archived `Artic0din/unshackled` repository is a behaviour reference only.
Prefer a maintained, licensed source when one exists; otherwise implement the service fresh against the current provider contract.

| Tag | Provider | Preferred starting point | Status |
| --- | --- | --- | --- |
| `AMZM` | Amazon Movies | [`n0stal6ic/AMZM`](https://github.com/n0stal6ic/unshackle-services/tree/main/AMZM) | Licence audit required |
| `AMZN` | Amazon Prime Video | [`n0stal6ic/AMZN`](https://github.com/n0stal6ic/unshackle-services/tree/main/AMZN) and [`ncxcy/AMZN`](https://github.com/ncxcy/Unshackle-Services/tree/main/AMZN) | Licence and provenance audit required |
| `ATVP` | Apple TV+ | [`ncxcy/ATVP`](https://github.com/ncxcy/Unshackle-Services/tree/main/ATVP) | Provenance audit required |
| `AUBC` | ABC iview | [Freevine ABC iview](https://github.com/stabbedbybrick/freevine/tree/main/services/abciview) and [yt-dlp ABC](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/abc.py) | Fresh implementation from licensed references |
| `BINGE` | Binge Australia | No clean replacement supplied | Fresh implementation required |
| `DSNP` | Disney+ | [`ncxcy/DSNP`](https://github.com/ncxcy/Unshackle-Services/tree/main/DSNP) | Provenance audit required |
| `HMAX` | HBO Max | [`n0stal6ic/HMAX`](https://github.com/n0stal6ic/unshackle-services/tree/main/HMAX) | Licence audit required |
| `NF` | Netflix | [`ncxcy/NF`](https://github.com/ncxcy/Unshackle-Services/tree/main/NF) | Provenance audit required |
| `NINE` | 9Now | [yt-dlp 9Now extractor](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/ninenow.py) | Implemented fresh from an Unlicense protocol reference |
| `PLEX` | Plex | [`stabbedbybrick/PLEX`](https://git.gay/stabbedbybrick/unshackle-services/src/branch/master/PLEX) | Reference only; source repository is archived and unlicensed |
| `PMTP` | Paramount+ Australia | No clean replacement supplied | Fresh implementation required |
| `SBS` | SBS On Demand | [StingoDL](https://github.com/stingodl/stingodl) | Fresh implementation from a licensed reference |
| `SEVEN` | 7plus | [yt-dlp SevenPlus](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/sevenplus.py) | Fresh implementation from a licensed reference |
| `STAN` | Stan Australia | No clean replacement supplied | Fresh implementation required |
| `TEN` | 10 Play | [`unshackle-dl/community-services/TEN`](https://github.com/unshackle-dl/community-services/tree/main/TEN) | Licence confirmation required |
| `TUBI` | Tubi | [`ncxcy/TUBI`](https://github.com/ncxcy/Unshackle-Services/tree/main/TUBI) | Provenance audit required |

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
Do not use code from `Artic0din/unshackled` when a cleaner maintained source or a fresh implementation can replace it.
Do not copy credentials, cookies, signed URLs, content keys, device material, downloaded media, or private runtime configuration into Git.

## Validation

Each adapter needs focused synthetic tests against the selected Unshackle 6 revision.
Live checks must report catalogue, track discovery, licence acquisition, complete download, and playback evidence separately.
A successful import or manifest response does not establish account, device, or full-download readiness.
