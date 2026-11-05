# Unshackle services

Private provider adapters for Unshackle 6.

This repository keeps provider-specific code behind Unshackle's service interface so the core can follow upstream.
It replaces the service portion of the archived `Artic0din/unshackled` integration repository.
Fresh provider implementations replace archived integrations as their current contracts are verified; [issue #1](https://github.com/Artic0din/unshackle-services/issues/1) tracks the remaining migration.

## Service inventory

The archived `Artic0din/unshackled` repository is a behaviour reference only.
Prefer a maintained, licensed source when one exists; otherwise implement the service fresh against the current provider contract.

| Tag | Provider | Preferred starting point | Status |
| --- | --- | --- | --- |
| `AMZM` | Amazon Movies | [`n0stal6ic/AMZM`](https://github.com/n0stal6ic/unshackle-services/tree/main/AMZM) | Licence audit required |
| `AMZN` | Amazon Prime Video | Fresh implementation against Unshackle 6 and the provider protocol | Synthetic coverage complete; live catalogue and entitlement rejection verified |
| `ATVP` | Apple TV+ | [`ncxcy/ATVP`](https://github.com/ncxcy/Unshackle-Services/tree/main/ATVP) | Fresh implementation after provenance audit |
| `AUBC` | ABC iview | [Freevine ABC iview](https://github.com/stabbedbybrick/freevine/tree/main/services/abciview) and [yt-dlp ABC](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/abc.py) | Fresh implementation from licensed references |
| `BINGE` | Binge Australia | Fresh implementation against Unshackle 6 and the live provider protocol | Synthetic coverage and live catalogue/tracks verified; licence/download awaits an authorised provider device |
| `DSNP` | Disney+ | Fresh implementation informed by the MIT-licensed [Disney Plus API wrapper](https://github.com/pam-param-pam/Disney-Plus-api-wrapper) | Synthetic coverage complete; unauthenticated device registration verified live |
| `HMAX` | HBO Max | [`n0stal6ic/HMAX`](https://github.com/n0stal6ic/unshackle-services/tree/main/HMAX) | Licence audit required |
| `NF` | Netflix | Fresh implementation against Netflix MSL and Unshackle 6 | Synthetic coverage complete; live provider evidence pending |
| `NINE` | 9Now | [yt-dlp 9Now extractor](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/ninenow.py) | Implemented fresh from an Unlicense protocol reference |
| `PLEX` | Plex | [`stabbedbybrick/PLEX`](https://git.gay/stabbedbybrick/unshackle-services/src/branch/master/PLEX) | Reference only; source repository is archived and unlicensed |
| `PMTP` | Paramount+ Australia | Fresh implementation against Unshackle 6 and the current Australian web contract | Synthetic coverage complete; live catalogue, tracks, Widevine, and sample playback verified |
| `SBS` | SBS On Demand | [StingoDL](https://github.com/stingodl/stingodl) | Implemented fresh from an MIT protocol reference |
| `SEVEN` | 7plus | [yt-dlp SevenPlus](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/sevenplus.py) | Fresh implementation from a licensed reference |
| `STAN` | Stan Australia | Fresh implementation against the current web protocol | Synthetic coverage complete; live catalogue verified |
| `TEN` | 10 Play | Fresh implementation against Unshackle 6 and the provider protocol | Synthetic coverage complete; live catalogue, tracks, AES key, sample, and complete episode download verified |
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

AMZN uses browser cookies and the web-player DASH SDR path.
Registered-device UHD and HDR flows are outside the current implementation.

NF uses browser cookies and the Widevine H.264 SDR web-player path.
HDR, Dolby Vision, PlayReady, and partially hydrated tracks are outside the current implementation.

TEN also requires its public client signing value in private configuration:

```yaml
services:
  TEN:
    api_key: <provider client signing value>
```

Keep the signing value and account credentials outside this repository.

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
