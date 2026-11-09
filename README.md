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
| `AMZN` | Amazon Prime Video | Fresh implementation against Unshackle 6 and the provider protocol | Entitled titles reach tracks with `orig` language; web licence shape fixed in [#108](https://github.com/Artic0din/unshackle-services/pull/108); residual 403 points to CDM/player-family mismatch ([#80](https://github.com/Artic0din/unshackle-services/issues/80)) |
| `ATVP` | Apple TV+ | [`ncxcy/ATVP`](https://github.com/ncxcy/Unshackle-Services/tree/main/ATVP) | Authorised complete S01E01 download verified (1080 best-available PlayReady) |
| `AUBC` | ABC iview | [Freevine ABC iview](https://github.com/stabbedbybrick/freevine/tree/main/services/abciview), [yt-dlp ABC](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/abc.py), and [UniDL ABC iview](https://github.com/chis47747/unidl/tree/main/src/unidl/services/abciview) | Show catalogues supported; authorised complete S01E01 download verified |
| `BINGE` | Binge Australia | Fresh implementation against Unshackle 6 and the live provider protocol | Authorised complete 1080p S01E01 download verified via the Android TV playback profile; supported private session bootstrap in `BINGE.bootstrap` |
| `DSNP` | Disney+ | Fresh implementation against the current BAMSDK and Unshackle 6 contracts | Entity, browse, and series/movie page URLs (including slugs) accepted and verified to authentication; account session persists across runs after a one-time pairing bootstrap — signed-in catalogue verification tracked in [#42](https://github.com/Artic0din/unshackle-services/issues/42) |
| `HMAX` | HBO Max | [`n0stal6ic/HMAX`](https://github.com/n0stal6ic/unshackle-services/tree/main/HMAX) | Authorised complete 1080p S01E01 download verified (H.265 + DD+ Atmos) via the primary manifest and Android TV profile |
| `NF` | Netflix | Fresh implementation against Netflix MSL and Unshackle 6 | Authorised complete S01E01 download verified on the Widevine H.264 SDR web-player path |
| `NINE` | 9Now | [yt-dlp 9Now extractor](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/ninenow.py) | Show catalogues and full episode URLs supported; live `--wanted` track listing verified |
| `PLEX` | Plex | [`stabbedbybrick/PLEX`](https://git.gay/stabbedbybrick/unshackle-services/src/branch/master/PLEX) | Reference only; source repository is archived |
| `PMTP` | Paramount+ Australia | Fresh implementation for movie, episode, and paginated show catalogue URLs | Show catalogues and track listing verified to 1080p; downloads blocked by Irdeto unverified-CDM licence policy (final findings in [#45](https://github.com/Artic0din/unshackle-services/issues/45)) |
| `SBS` | SBS On Demand | [StingoDL](https://github.com/stingodl/stingodl) | Series catalogues supported; authorised complete S01E01 download verified |
| `SEVEN` | 7plus | [yt-dlp SevenPlus](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/sevenplus.py) | Search and multi-season catalogues supported; authorised complete S01E01 download verified |
| `STAN` | Stan Australia | Fresh implementation against the current web protocol | Parent-series catalogues supported; playback-session exchange fixed in [#115](https://github.com/Artic0din/unshackle-services/pull/115), end-to-end re-verification pending in [#49](https://github.com/Artic0din/unshackle-services/issues/49) |
| `TEN` | 10 Play | Fresh implementation against Unshackle 6 and the provider protocol | Title search and full-series catalogues supported; authorised complete S01E01 download verified |
| `TUBI` | Tubi | [`ncxcy/TUBI`](https://github.com/ncxcy/Unshackle-Services/tree/main/TUBI) | Implementation review required |

## Download capability

What each **loaded** adapter can fetch today, what path it uses, and the highest quality that path is built for.
**Max path** is the adapter ceiling (not every title or account offers that high).
**Verified download** is the highest complete authorised download observed on the AU NAS stack; track-only proof is called out when the licence or mux step has not passed.

| Tag | Can download | Protocol | DRM | Max path | Verified download |
| --- | --- | --- | --- | --- | --- |
| `AMZN` | Movies and series episodes from Prime IDs / URLs; cookies | DASH (web player) | Widevine L3 | 1080p AVC SDR (no UHD/HDR device path) | Tracks listed through 1080 ladder; licence shape fixed in [#108](https://github.com/Artic0din/unshackle-services/pull/108), residual 403 under CDM/player-family investigation ([#80](https://github.com/Artic0din/unshackle-services/issues/80)) |
| `ATVP` | Movies and series episodes from Apple IDs / URLs; cookies | HLS | PlayReady (SL3000 path verified) | 1080p | 1080p complete S01E01 |
| `AUBC` | Show pages and episodes; clear streams | HLS | None (clear) | Best clear representation the show publishes (typically ≤1080p) | Complete S01E01 |
| `BINGE` | Show pages and episodes; needs private `session_file` | DASH | Widevine L3 (Android TV profile) | 1080p AVC via the Android TV profile | 1080p complete S01E01 (Billion Dollar Playground) |
| `DSNP` | Entity / browse / series or movie page URLs; account login | HLS | Widevine | Best HLS rung the account receives | Slug URLs verified to authentication; session persists via `DSNP.bootstrap` ([#116](https://github.com/Artic0din/unshackle-services/pull/116)); signed-in catalogue and download verification pending ([#42](https://github.com/Artic0din/unshackle-services/issues/42)) |
| `HMAX` | Series/movies via cookies | DASH | Widevine / PlayReady SL3000 (Android TV profile) | 2160p HEVC advertised; 1080p+ practical with an SL3000 PRD | 1080p H.265 + DD+ Atmos complete S01E01 (The Last of Us, TCL SL3000 PRD) |
| `NF` | Series/movies via cookies | MSL / web player | Widevine L3 | 1080p H.264 SDR web path (no HDR / Dolby Vision / PlayReady) | Complete S01E01 on H.264 SDR path |
| `NINE` | Show pages (`--wanted`) and full episode URLs; clear streams | DASH | None (clear) | Best clear representation (typically ≤1080p) | Live `--list` on show URL (5 video tracks); complete download not re-run after show-page support |
| `PMTP` | Movie, episode, and paginated show URLs; cookies | DASH | Widevine | Best DASH rung the account receives | Catalogue and track listing OK; licence blocked by unverified-CDM platform policy ([#45](https://github.com/Artic0din/unshackle-services/issues/45)) |
| `SBS` | Series pages and episodes; clear streams | HLS | None (clear) | Best clear representation (1080p when published) | 720p complete S01E01 on a title without 1080p; earlier 1080p clear tracks also verified |
| `SEVEN` | Search, multi-season catalogues, and episodes | DASH (preferred) / HLS | Widevine | Best DASH rung the account receives | Complete S01E01 |
| `STAN` | Parent-series catalogues and episodes; cookies | DASH | Widevine | Best DASH rung the account receives | Catalogue OK; `/streams` returns DASH media and licence data after the session exchange in [#115](https://github.com/Artic0din/unshackle-services/pull/115); download re-verification pending account cool-down ([#49](https://github.com/Artic0din/unshackle-services/issues/49)) |
| `TEN` | Search, full-series catalogues, and episodes; needs `api_key` | HLS | Account / clear per title | Best HLS rung the account receives | Complete S01E01 |
| `AMZM` / `PLEX` / `TUBI` | Not loaded | — | — | — | Reference / review only |

## Live end-to-end download matrix

Authorised temp downloads on the NAS Unshackle stack.
Unless noted, each row is one S01E01 attempt at 1080 best-available.

### 2026-11-07 (services `37fe864`, before later main fixes)

| Tag | Result | Boundary |
| --- | --- | --- |
| `AMZN` | FAIL | Widevine licence HTTP 403 — [#80](https://github.com/Artic0din/unshackle-services/issues/80) |
| `ATVP` | PASS | Complete temp download |
| `AUBC` | PASS | Complete temp download |
| `BINGE` | FAIL | Licence denied before web-profile fix [#76](https://github.com/Artic0din/unshackle-services/pull/76) |
| `DSNP` | FAIL | Series slug URL rejected before [#106](https://github.com/Artic0din/unshackle-services/pull/106) |
| `HMAX` | PASS | Complete temp download |
| `NF` | PASS | Complete temp download |
| `NINE` | FAIL | Show URL rejected before [#105](https://github.com/Artic0din/unshackle-services/pull/105) |
| `PMTP` | FAIL | Tracks listed to 1080p; licence denied by unverified-CDM platform policy — [#45](https://github.com/Artic0din/unshackle-services/issues/45) |
| `SBS` | PASS | Complete temp download |
| `SEVEN` | PASS | Complete temp download |
| `STAN` | FAIL | Session/access denied — [#49](https://github.com/Artic0din/unshackle-services/issues/49) |
| `TEN` | PASS | Complete temp download |
| `AMZM` / `PLEX` / `TUBI` | Not run | Reference / review only |

### Later NAS retests on `main` (through `07f14f0`)

| Tag | Result | Boundary |
| --- | --- | --- |
| `AMZN` | Tracks PASS / licence FAIL | `-l orig` lists tracks; Widevine still 403 — [#80](https://github.com/Artic0din/unshackle-services/issues/80) |
| `ATVP` | PASS | PlayReady licence keys cached on `--skip-dl` after token scoping |
| `BINGE` | PASS | Complete 720p download after [#76](https://github.com/Artic0din/unshackle-services/pull/76); `-l orig` track list OK |
| `DSNP` | BLOCKED | Slug URLs accepted; NAS login hits OTP / Identity errors — [#42](https://github.com/Artic0din/unshackle-services/issues/42), [#81](https://github.com/Artic0din/unshackle-services/issues/81) |
| `NINE` | Tracks PASS | Show URL + `--wanted S01E01` lists clear tracks after [#105](https://github.com/Artic0din/unshackle-services/pull/105) |
| `SBS` | PASS | Complete 720p download after bearer scoping |

### 2026-11-10 (services `0f81bb6`)

| Tag | Result | Boundary |
| --- | --- | --- |
| `BINGE` | PASS | Complete 1080p S01E01 (Billion Dollar Playground) through the Android TV profile in [#113](https://github.com/Artic0din/unshackle-services/pull/113); Widevine key from a DRMLAB L3 device; muxed MKV verified (1920x1080 H.264 + AC-3 5.1 + STPP subs) |
| `DSNP` | BLOCKED | Slug URL resolves and reaches authentication after [#106](https://github.com/Artic0din/unshackle-services/pull/106); unattended runs now restore a persisted session from [#116](https://github.com/Artic0din/unshackle-services/pull/116) once the account holder runs the one-time pairing bootstrap — [#42](https://github.com/Artic0din/unshackle-services/issues/42) |
| `HMAX` | PASS | Complete 1080p S01E01 (The Last of Us, H.265 + DD+ Atmos) through the primary manifest and Android TV profile in [#112](https://github.com/Artic0din/unshackle-services/pull/112), decrypted with a TCL SL3000 PRD |
| `STAN` | PARTIAL | `/streams` returns 200 with DASH media and licence data after the session exchange in [#115](https://github.com/Artic0din/unshackle-services/pull/115); the account then entered a soft cool-down (`VideoNotFound` on every title) — full download re-verification pending in [#49](https://github.com/Artic0din/unshackle-services/issues/49) |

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

BINGE requires a private `services.BINGE.session_file` with mode `0600`, stored outside this repository.
Create or refresh it with the supported import flow:

1. Sign in at <https://binge.com.au> in a desktop browser.
2. Open the developer tools network panel, filter for `indazn`, and pick any API request.
3. Copy the request's `Authorization` header value and its `x-dazn-device` header value.
4. From the repository root, run `uv run python -m BINGE.bootstrap --output ~/.config/unshackle/binge-session.json` and paste both values at the hidden prompts.

The importer validates the pair against the provider, then writes the private file with mode `0600`; pass `--force` to replace an existing file.
Tokens rotate, so capture shortly before importing, and re-import if the file ever becomes invalid.
Then point the private configuration at the file:

```yaml
services:
  BINGE:
    session_file: /home/user/.config/unshackle/binge-session.json
```

Keep the session file, the captured values, and account credentials outside this repository, and never commit or log them.

DSNP accepts an entity ID, a browse/entity URL, or an HTTPS `disneyplus.com` page URL with an optional locale:

- `/series/<slug>/<encoded ID>` and `/movies/<slug>/<encoded ID>` follow Disney's public redirect to the entity.
- `/series/<slug>` and `/movies/<slug>` search for one exact title, then continue the same way.

Bare slugs are not pages on the live site, so they rely on search:

- The first search needs no sign-in and was verified live, but it reflects the US catalogue, so Australia-only titles such as `9-1-1: Nashville` are missing.
- Those titles fall back to the signed-in catalogue search, which has only synthetic test coverage until the session bootstrap below has been run once ([issue #42](https://github.com/Artic0din/unshackle-services/issues/42)).

If a bare slug fails, use the title's `/browse/entity-<ID>` URL.

DSNP requires an interactive login (device pairing or an emailed code) that unattended workers cannot complete on every run.
Create a private session once, outside this repository, with the supported bootstrap:

```console
$ uv run python -m DSNP.bootstrap --output ~/.config/unshackle/dsnp-session.json
```

Approve the shown code at <https://www.disneyplus.com/begin> while signed in; the bootstrap stores the account refresh token with mode `0600`.
Then point the private configuration at the file, and later runs refresh it silently without another interactive login:

```yaml
services:
  DSNP:
    session_file: /home/user/.config/unshackle/dsnp-session.json
```

Keep the session file and account credentials outside this repository, and never commit or log them.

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
