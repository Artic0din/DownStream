# Unshackle services

Private provider adapters for Unshackle 6.

This repository keeps provider-specific code behind Unshackle's service interface so the core can follow upstream.
It replaces the service portion of the archived `Artic0din/unshackled` integration repository.
Fresh provider implementations replace archived integrations as their current contracts are verified; [issue #1](https://github.com/Artic0din/unshackle-services/issues/1) tracks the remaining migration.

## Service inventory

The archived `Artic0din/unshackled` repository is a behaviour reference only.
Prefer a maintained current source when one exists; otherwise implement the service fresh against the current provider contract.

| Tag | Provider | Preferred starting point | Status |
| --- | --- | --- | --- |
| `AMZM` | Amazon Movies | [`n0stal6ic/AMZM`](https://github.com/n0stal6ic/unshackle-services/tree/main/AMZM) | Implementation review required |
| `AMZN` | Amazon Prime Video | Fresh implementation against Unshackle 6 and the provider protocol | Entitled title reaches tracks; Widevine licence HTTP 403 tracked in [#80](https://github.com/Artic0din/unshackle-services/issues/80) |
| `ATVP` | Apple TV+ | [`ncxcy/ATVP`](https://github.com/ncxcy/Unshackle-Services/tree/main/ATVP) | Authorised complete S01E01 temp download verified (1080 best-available) |
| `AUBC` | ABC iview | [Freevine ABC iview](https://github.com/stabbedbybrick/freevine/tree/main/services/abciview), [yt-dlp ABC](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/abc.py), and [UniDL ABC iview](https://github.com/chis47747/unidl/tree/main/src/unidl/services/abciview) | Show catalogues supported; authorised complete S01E01 temp download verified |
| `BINGE` | Binge Australia | Fresh implementation against Unshackle 6 and the live provider protocol | Web-profile L3 licence fix merged in [#76](https://github.com/Artic0din/unshackle-services/pull/76); complete-download retest tracked in [#83](https://github.com/Artic0din/unshackle-services/issues/83); private session bootstrap tracked in [#41](https://github.com/Artic0din/unshackle-services/issues/41) |
| `DSNP` | Disney+ | Fresh implementation against the current BAMSDK and Unshackle 6 contracts | Entity IDs, browse URLs, and series or movie page URLs accepted; live listing of Australia-only slugs tracked in [#81](https://github.com/Artic0din/unshackle-services/issues/81); authenticated playback 401s tracked in [#42](https://github.com/Artic0din/unshackle-services/issues/42) |
| `HMAX` | HBO Max | [`n0stal6ic/HMAX`](https://github.com/n0stal6ic/unshackle-services/tree/main/HMAX) | Authorised complete S01E01 temp download verified; the current AU account/title may still advertise no 1080p representation |
| `NF` | Netflix | Fresh implementation against Netflix MSL and Unshackle 6 | Authorised complete S01E01 temp download verified on the Widevine H.264 SDR web-player path |
| `NINE` | 9Now | [yt-dlp 9Now extractor](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/ninenow.py) | Show catalogues and full episode URLs supported |
| `PLEX` | Plex | [`stabbedbybrick/PLEX`](https://git.gay/stabbedbybrick/unshackle-services/src/branch/master/PLEX) | Reference only; source repository is archived |
| `PMTP` | Paramount+ Australia | Fresh implementation for movie, episode, and paginated show catalogue URLs | Show catalogues supported; account stream-limit retest tracked in [#45](https://github.com/Artic0din/unshackle-services/issues/45) |
| `SBS` | SBS On Demand | [StingoDL](https://github.com/stingodl/stingodl) | Series catalogues supported; authorised complete S01E01 temp download verified |
| `SEVEN` | 7plus | [yt-dlp SevenPlus](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/sevenplus.py) | Search and multi-season catalogues supported; authorised complete S01E01 temp download verified |
| `STAN` | Stan Australia | Fresh implementation against the current web protocol | Parent-series catalogues supported; playback denial after cookie refresh tracked in [#49](https://github.com/Artic0din/unshackle-services/issues/49) |
| `TEN` | 10 Play | Fresh implementation against Unshackle 6 and the provider protocol | Title search and full-series catalogues supported; authorised complete S01E01 temp download verified after [#72](https://github.com/Artic0din/unshackle-services/pull/72)/[#74](https://github.com/Artic0din/unshackle-services/pull/74)/[#75](https://github.com/Artic0din/unshackle-services/pull/75) |
| `TUBI` | Tubi | [`ncxcy/TUBI`](https://github.com/ncxcy/Unshackle-Services/tree/main/TUBI) | Implementation review required |

## Live end-to-end download matrix (2026-11-07)

Authorised temp downloads on the NAS Unshackle stack (core `6ca2503a`, services synced to `37fe864`; `#76` later landed on `main` as `d570f51`).
Each row is one S01E01 attempt at 1080 best-available.

| Tag | Result | Boundary |
| --- | --- | --- |
| `AMZN` | FAIL | Widevine licence HTTP 403 — [#80](https://github.com/Artic0din/unshackle-services/issues/80) |
| `ATVP` | PASS | Complete temp download |
| `AUBC` | PASS | Complete temp download |
| `BINGE` | FAIL on `37fe864` | Licence denied before [#76](https://github.com/Artic0din/unshackle-services/pull/76); retest [#83](https://github.com/Artic0din/unshackle-services/issues/83) |
| `DSNP` | FAIL | Series slug URL rejected — [#81](https://github.com/Artic0din/unshackle-services/issues/81) |
| `HMAX` | PASS | Complete temp download |
| `NF` | PASS | Complete temp download |
| `NINE` | FAIL on `37fe864` | Show URL rejected before show-page support ([#82](https://github.com/Artic0din/unshackle-services/issues/82)); NAS retest pending |
| `PMTP` | FAIL | Account stream limit — [#45](https://github.com/Artic0din/unshackle-services/issues/45) |
| `SBS` | PASS | Complete temp download |
| `SEVEN` | PASS | Complete temp download |
| `STAN` | FAIL | Session/access denied — [#49](https://github.com/Artic0din/unshackle-services/issues/49) |
| `TEN` | PASS | Complete temp download |
| `AMZM` / `PLEX` / `TUBI` | Not run | Reference / review only |

Migration progress and remaining acceptance criteria live in [issue #1](https://github.com/Artic0din/unshackle-services/issues/1).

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
With the default `orig` language, AMZN selects Amazon's default audio for the account, which can be a dub, or the manifest's only audio language.
A title with several audio languages and no usable default needs an explicit language.
Registered-device UHD and HDR flows are outside the current implementation.

NF uses browser cookies and the Widevine H.264 SDR web-player path.
HDR, Dolby Vision, PlayReady, and partially hydrated tracks are outside the current implementation.

BINGE requires a private `services.BINGE.session_file` with mode `0600`.
The supported bootstrap flow is tracked in [issue #41](https://github.com/Artic0din/unshackle-services/issues/41).

DSNP accepts an entity ID, a browse/entity URL, or an HTTPS `disneyplus.com` page URL with an optional locale:

- `/series/<slug>/<encoded ID>` and `/movies/<slug>/<encoded ID>` follow Disney's public redirect to the entity.
- `/series/<slug>` and `/movies/<slug>` search for one exact title, then continue the same way.

Bare slugs are not pages on the live site, so they rely on search:

- The first search needs no sign-in and was verified live, but it reflects the US catalogue, so Australia-only titles such as `9-1-1: Nashville` are missing.
- Those titles fall back to the signed-in catalogue search, which has only synthetic test coverage until sign-in works ([issue #42](https://github.com/Artic0din/unshackle-services/issues/42)).

If a bare slug fails, use the title's `/browse/entity-<ID>` URL.

NINE accepts a show URL, which lists every available season for `--wanted` selection, or a full episode URL, which lists that season.

TEN also requires its public client signing value in private configuration:

```yaml
services:
  TEN:
    api_key: <provider client signing value>
```

Keep the signing value and account credentials outside this repository.

## Runtime material

Provider work may inspect credentials, cookies, API keys, signed URLs, content keys, device material, downloaded samples, and private runtime configuration from ignored local files.
Do not block or redact local inspection solely because a value is secret-shaped.
If a tool filters output, use a narrower local inspection method against the same source rather than stopping the work.
Keep runtime material out of commits, pull requests, issues, chat responses, and shared logs.
Do not use code from `Artic0din/unshackled` when a cleaner maintained source or a fresh implementation can replace it.

## Validation

Each adapter needs focused synthetic tests against the selected Unshackle 6 revision.
Live checks must report catalogue, track discovery, licence acquisition, complete download, and playback evidence separately.
A successful import or manifest response does not establish account, device, or full-download readiness.
When Unshacklarr or Sonarr feeds a show/series URL, confirm the adapter accepts that URL shape before treating a parse error as an authentication or DRM failure.
