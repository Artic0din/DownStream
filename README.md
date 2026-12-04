<div align="center">

# Molt

[![Test](https://github.com/Artic0din/Molt/actions/workflows/test.yml/badge.svg)](https://github.com/Artic0din/Molt/actions/workflows/test.yml)
![Python](https://img.shields.io/badge/python-3.11%E2%80%933.14-blue)
![Unshackle](https://img.shields.io/badge/unshackle-7.0.0-blueviolet)

Private provider adapters for [Unshackle](https://github.com/unshackle-dl/unshackle) 7, covering 14 Australian and international streaming services.

[Getting started](#getting-started) •
[Services](#services) •
[Service setup](#service-setup) •
[Development](#development)

</div>

Molt is not a standalone application.
Unshackle loads it as a service directory: each provider lives in a folder named after its service tag, such as `NINE/__init__.py` defining `class NINE`.
Every service implements title listing, track discovery, chapters, and title search.

> [!IMPORTANT]
> This is a private repository.
> Account credentials, cookies, session files, and CDM or device material stay in your private Unshackle configuration, never in this repository.

## Getting started

### Prerequisites

- Python 3.11.5 to 3.14 (CI uses 3.13)
- [uv](https://docs.astral.sh/uv/)
- A working Unshackle 7 install, with a Widevine (`.wvd`) or PlayReady (`.prd`) CDM for the services that need one

### Install

```bash
uv sync --group test
```

Point Unshackle at this repository in your Unshackle configuration:

```yaml
directories:
  services:
    - Artic0din/Molt
```

When developing locally, use the absolute path to your checkout instead.

> [!NOTE]
> The first configured service directory that defines a tag wins.

## Services

### Authentication and CDM

✓ = yes · ✗ = no

| Tag | Name | .wvd | .prd | Pairing | Cookies | User/Pass |
| --- | --- | --- | --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video | ✓ | ✓ | ✓ | ✓ | ✗ |
| `ATVP` | Apple TV+ | ✓ | ✓ | ✗ | ✓ | ✗ |
| `AUBC` | ABC iview | ✓ | ✗ | ✓ | ✗ | ✗ |
| `BINGE` | Binge | ✓ | ✗ | ✓ | ✗ | ✗ |
| `DSNP` | Disney+ | ✓ | ✓ | ✓ | ✗ | ✓ |
| `HAYU` | Hayu | ✓ | ✗ | ✓ | ✓ | ✗ |
| `HMAX` | HBO Max | ✓ | ✓ | ✓ | ✓ | ✗ |
| `NF` | Netflix | ✓ | ✗ | ✗ | ✓ | ✓ |
| `NINE` | 9Now | ✓ | ✓ | ✓ | ✗ | ✗ |
| `PMTP` | Paramount+ | ✓ | ✓ | ✓ | ✓ | ✗ |
| `SBS` | SBS On Demand | ✓ | ✓ | ✓ | ✗ | ✗ |
| `SEVEN` | 7plus | ✓ | ✗ | ✓ | ✓ | ✗ |
| `STAN` | Stan | ✓ | ✓ | ✓ | ✓ | ✗ |
| `TEN` | 10 Play | ✗ | ✗ | ✓ | ✗ | ✗ |

- BINGE authenticates with a private session file created by its device pairing, not with cookies or a stored password.
- AUBC links an ABC Account to a private device session; current provider responses keep catalogue and media delivery public rather than authenticating playback with that link.
- DSNP accepts a stored password, or a private session file from its bootstrap flow.
- HMAX accepts exported HBO Max cookies, or a paired TV session stored in a private session file.
- PMTP accepts exported Paramount+ cookies, or an Android TV pairing stored in a private session file.
- SBS authenticates with Android TV pairing stored in a private session file.
- STAN accepts cookies, or a paired TV session stored in a private session file.
- TEN authenticates with TV pairing stored in a private session file.
- AMZN, DSNP, HMAX, NINE, PMTP, SBS, and STAN pick Widevine or PlayReady from the loaded CDM. NINE and SBS need a CDM only for DRM-protected titles.
- AUBC, BINGE, HAYU, NINE, SEVEN, and TEN search without signing in. NF search needs cookies, even when playback uses the credentials login.
- ATVP search needs cookies: it lists only titles the account can play (Apple TV+, subscribed channels and purchases), and searching for `purchases` lists the account's purchased movies and shows.
- AUBC, BINGE, NINE, SBS, SEVEN, STAN, and TEN are geofenced to Australia.

### Availability

Highest tier the adapter path offers.
✓ = available · ✗ = not offered on this path · — = unverified.

| Tag | Name | SD (540p) | HD (720p) | FHD (1080p) | UHD (2160p) |
| --- | --- | --- | --- | --- | --- |
| [`AMZN`](https://github.com/Artic0din/Molt/issues/185) | Amazon Prime Video | ✓ | ✓ | ✓ | ✗ |
| [`ATVP`](https://github.com/Artic0din/Molt/issues/186) | Apple TV+ | ✓ | ✓ | ✓ | — |
| [`AUBC`](https://github.com/Artic0din/Molt/issues/187) | ABC iview | ✓ | ✓ | — | ✗ |
| [`BINGE`](https://github.com/Artic0din/Molt/issues/188) | Binge | ✓ | ✓ | ✓ | ✗ |
| [`DSNP`](https://github.com/Artic0din/Molt/issues/189) | Disney+ | ✓ | ✓ | ✓ | ✓ |
| [`HAYU`](https://github.com/Artic0din/Molt/issues/229) | Hayu | ✓ | ✓ | ✓ | ✗ |
| [`HMAX`](https://github.com/Artic0din/Molt/issues/190) | HBO Max | ✓ | ✓ | ✓ | — |
| [`NF`](https://github.com/Artic0din/Molt/issues/191) | Netflix | ✓ | ✓ | ✓ | — |
| [`NINE`](https://github.com/Artic0din/Molt/issues/192) | 9Now | ✓ | ✓ | — | ✗ |
| [`PMTP`](https://github.com/Artic0din/Molt/issues/193) | Paramount+ | ✓ | ✓ | ✓ | ✓ |
| [`SBS`](https://github.com/Artic0din/Molt/issues/194) | SBS On Demand | ✓ | ✓ | ✓ | ✗ |
| [`SEVEN`](https://github.com/Artic0din/Molt/issues/195) | 7plus | ✓ | ✓ | — | — |
| [`STAN`](https://github.com/Artic0din/Molt/issues/196) | Stan | — | — | — | — |
| [`TEN`](https://github.com/Artic0din/Molt/issues/197) | 10 Play | ✓ | — | — | ✗ |

Each tag links to that service's living record, which holds verification evidence, known limits, and open work.
Implementation and live acceptance are tracked separately.
Current authentication work is tracked in [#258](https://github.com/Artic0din/Molt/issues/258), with running-system media acceptance in [#257](https://github.com/Artic0din/Molt/issues/257).

- AMZN 1080p is verified through remote vault CDMs; Amazon gates licences by CDM family, so report the CDM type with any licence evidence.
- DSNP requests its full ladder with PlayReady SL3000; Widevine and lower-security PlayReady CDMs stay on the regular 720p ladder.
  Protected 1080p download, decryption, decode, and playback are verified on merged revision `25b6bed`.
  A fresh Android-TV session returned a 3840×2160 H.265 HDR10 manifest and licensed the selected 2160p track with PlayReady SL3000.
  Direct Widevine L1 diagnostics exposed higher ladders, but Disney refused both 720p and 1080p licences outside the regular scenario; the regular 720p path completed without a licence error.
  The 2160p media download was skipped during this key-only verification.
- HAYU episodes that key each quality separately stop at 720p, because Hayu's licence never includes their 1080p key; episodes under a single key still reach 1080p.
- STAN has no full live pass recorded since its playback-denial fix.

## Service setup

Other services use the authentication shown in the [table above](#authentication-and-cdm).

### AMZN

AMZN prefers Amazon's TV pairing flow and stores the approved session outside this repository.
Configure its private owner-only session file before the first run:

```yaml
services:
  AMZN:
    session_file: /home/user/.config/unshackle/amazon-session.json
```

The first run displays Amazon's approval URL and five-character code through the transient approval prompt.
Browser cookies provide direct authentication when `session_file` is not configured.
With `session_file` configured, pairing stays first and current provider cookies provide one fallback after confirmed paired-session rejection.
A search or list job has no user to approve a pairing: when there is no usable saved pairing, it uses unexpired browser cookies instead of failing.
Paired playback uses Amazon's registered living-room DASH SDR path, which exposes 5.1 and Dolby Atmos audio when the title carries those tracks.
Browser-cookie fallback uses the web-player path and can expose fewer audio formats.
Sessions saved by an older adapter need one new pairing approval because they do not contain the registered TV identity.
AMZN supports only accounts on Amazon's Australian (Far East) playback region and refuses any other account.
With the default `orig` language, AMZN selects Amazon's default audio for the account, which can be a dub, or the manifest's only audio language.
A title with several audio languages and no usable default needs an explicit language.
Registered-device UHD and HDR flows are outside the current implementation.

Paired playback uses Amazon's default profile unless a zero-based profile index is configured:

```yaml
services:
  AMZN:
    preferences:
      profile: 1
```

Browser-cookie fallback ignores this setting.

### NF

NF takes either a Widevine or a PlayReady CDM, so both paths stay available.

With a **PlayReady** CDM it sends a PlayReady manifest challenge and Netflix returns the full ladder, offering up to 2160p HEVC where the account allows it. The 2160p stream is confirmed to be offered; licensing and decrypting it is not yet verified.
With a **Widevine** CDM it keeps the older web-player path, which Netflix caps at 540p for cookie sign-in (it drops every stream above that with `playapi-535`). Account credentials still reach 1080p through the Android path, which needs a Widevine CDM.

Account credentials bootstrap the Android Widevine path, which requests separate SD and HD manifests and also probes the HEVC UHD ladder when a Widevine L1 CDM is selected.
That path needs a Widevine CDM, so with only a PlayReady CDM, authenticate with browser cookies.
That UHD request now includes Netflix's Dolby Vision Profile 5 profiles, so an L1 CDM is offered `hevc-dv5-main10-*` up to 1920x1080 at 3672 kb/s; the SDR HEVC ladder stays as the fallback when a title has no DV rendition. Fresh L1 probes reached the UHD request but Netflix capped the exported device path below HD, so 2160p availability remains unverified; the DV ladder observed so far stops at 1080p on an Australian account.
The same UHD request also asks for the HDR10 profiles (`hevc-hdr-main10-*`), so an HDR10 rendition is returned as an HDR10 track; a live L1 run on an HDR10 title has not yet confirmed it.
Partially hydrated tracks are outside the current implementation.

Netflix rate-limits manifest and licence requests per account. The reference client recommends at most ten 4K requests per two hours; exceeding it drops the account to 540p for a while.
See [docs/netflix-4k.md](docs/netflix-4k.md) for the plain-English setup and troubleshooting guide.

### HMAX

HMAX can use HBO Max's TV-code flow and store the approved bearer outside this repository:

```yaml
services:
  HMAX:
    session_file: /home/user/.config/unshackle/hmax-session.json
```

The first authenticated run displays a six-digit code to enter at <https://www.hbomax.com/signin>.
HMAX stores the paired TV bearer with mode `0600`, reuses it until expiry, and starts a new pairing after expiry.
After a remote rejection, or a saved expiry that does not match its token, HMAX first tries the retained `st` cookie and starts a new pairing only if that cookie does not work.
Browser cookies remain supported when `session_file` is not configured.

### HAYU

HAYU prefers Hayu's TV pairing flow and stores the approved device outside this repository.
Configure its private owner-only session file before the first run:

```yaml
services:
  HAYU:
    session_file: /home/user/.config/unshackle/hayu-session.json
```

The first authenticated run displays a six-character code to enter at <https://www.hayu.com/pair>.
Browser cookies remain a fallback, including one automatic retry when Hayu explicitly rejects a paired playback token; an export must include the `idp.hayu.com` `gmid` session cookie alongside the Gigya login-token cookie.
Search works without signing in.

### AUBC

AUBC uses ABC iview's active four-letter TV-link flow.
Its public TV-app client API key ships in `AUBC/config.yaml`; keep the owner-only session file in private user configuration:

```yaml
services:
  AUBC:
    session_file: /home/user/.config/unshackle/aubc-session.json
```

The first authenticated run displays a code to enter at <https://abc.net.au/linktv>.
AUBC stores only the linked device and account identifiers with mode `0600`, checks the link before each run, and starts a new pairing after the account remotely unlinks the device.
ABC currently disables its newer OIDC device-linking flow for the production Android TV app, so this active flow has no renewable OAuth token.
Playback uses ABC's Widevine-protected DASH, preferring HEVC, and needs a Widevine CDM; its DRM key comes from an anonymous token, so the link does not change it.
AUBC falls back to clear HLS when a title has no DASH stream, or when its DASH manifest or DRM key request fails.
Search continues to work without signing in.

### SBS

SBS uses the current Android TV link flow and stores the renewable session outside this repository.
Its public Android TV client API key ships in `SBS/config.yaml`; keep the owner-only session file in private user configuration:

```yaml
services:
  SBS:
    session_file: /home/user/.config/unshackle/sbs-session.json
```

The first authenticated run displays a five-letter code to enter at <https://sbs.com.au/connect>.
SBS stores the refresh cookie and short-lived tokens with mode `0600`, renews them automatically, and starts a new pairing after revocation.
Search authenticates first even though the catalogue index itself is public.

### SEVEN

SEVEN can sign in with 7plus TV pairing when an owner-only `services.SEVEN.session_file` is configured (its public Android TV client API key ships in `SEVEN/config.yaml`).
Open the displayed `7plus.com.au/connect` URL, enter the six-character code, and the reusable device refresh token is saved outside the repository with mode `0600`.
Signed-in browser cookies for `7plus.com.au` and `login.7plus.com.au` remain a fallback; the export must include the `glt_...` login-token cookie.

### BINGE

BINGE requires a private `services.BINGE.session_file` with mode `0600`, stored outside this repository.
Point the private configuration at the file:

```yaml
services:
  BINGE:
    session_file: /home/user/.config/unshackle/binge-session.json
```

On the first BINGE run, open the Binge approval URL from the transient approval prompt and confirm the device.
BINGE stores the approved renewable playback session with mode `0600`.
If the provider denies a stored session, BINGE starts a fresh pairing flow.
Existing playback session files remain supported; obsolete OAuth session files are repaired through the current pairing flow.

> [!WARNING]
Keep the session file private because it contains renewable account access.

### DSNP

DSNP accepts an entity ID, a browse/entity URL, or an HTTPS `disneyplus.com` page URL with an optional locale:

- `/series/<slug>/<encoded ID>` and `/movies/<slug>/<encoded ID>` follow Disney's public redirect to the entity.
- `/series/<slug>` and `/movies/<slug>` search for one exact title, then continue the same way.

If a bare slug fails, use the title's `/browse/entity-<ID>` URL.
Playback above 720p uses the PlayReady SL3000 path.
Widevine stays on Disney's regular 720p scenario because the tested higher scenarios refused licences.

For unattended runs DSNP needs either a stored password or a private session file.
The session bootstrap login (device pairing or an emailed code) is interactive but happens only once:

1. Run the bootstrap:

   ```bash
   uv run python -m DSNP.bootstrap --output ~/.config/unshackle/dsnp-session.json
   ```

2. Approve the shown code at <https://www.disneyplus.com/begin> while signed in.
   The bootstrap stores the account refresh token with mode `0600`.
3. Point the private configuration at the file:

   ```yaml
   services:
     DSNP:
       session_file: /home/user/.config/unshackle/dsnp-session.json
   ```

Later runs refresh the session silently without another interactive login.
A run longer than the 4-hour access token lifetime renews the token itself, so a long batch keeps working.

Credential login uses Disney+'s default unlocked profile unless a zero-based profile index is configured:

```yaml
services:
  DSNP:
    preferences:
      profile: 1
```

The selected profile must not require a PIN.

### STAN

STAN accepts exported `app.stan.com.au` cookies, or a paired TV session stored in a private session file:

```yaml
services:
  STAN:
    session_file: /home/user/.config/unshackle/stan-session.json
```

With a session file configured and no cookies, the first run displays a transient activation code to approve at <https://stan.com.au/activate>, then stores the paired session with mode `0600`.
Later runs restore and renew it without another code.

### PMTP

PMTP accepts exported Paramount+ cookies, or stores an approved Android TV pairing in a private file outside this repository:

```yaml
services:
  PMTP:
    session_file: /home/user/.config/unshackle/pmtp-session.json
```

With `session_file` configured and no saved session, the first run starts Android TV pairing; exported cookies remain the fallback after rejection.
A search or list job has no user to approve a pairing: when there is no usable saved session, it tries the exported cookies once instead of failing.
Open <https://www.paramountplus.com/activate/androidtv/>, sign in, and enter the displayed five-character code.
Later runs reuse the saved `CBS_COM` session.
If Paramount rejects it during login, PMTP tries exported cookies once before starting a new pairing.
A paired catalogue or media API request rejected with HTTP 401 switches once to exported cookies and retries that request without replacing the saved pairing.
Paramount+ uses the international platform, which serves Australia; there is no region option.
Pass `-c/--clips` to download clips instead of full episodes.

### NINE

NINE uses 9Now's six-digit TV activation flow and stores the approved session in a private file outside this repository.

```yaml
services:
  NINE:
    session_file: /home/user/.config/unshackle/nine-session.json
```

On the first run, open the displayed activation URL, sign in, and enter the displayed code.
NINE renews the saved session automatically and starts a new pairing when 9Now revokes it.

NINE accepts a show URL, which lists every available season for `--wanted` selection, or a full episode URL, which lists that season.

### TEN

TEN uses 10 Play's TV activation flow and stores the approved renewable session in a private file outside this repository.

```yaml
services:
  TEN:
    session_file: /home/user/.config/unshackle/ten-session.json
```

On the first run, open the displayed activation URL, sign in, and enter the five-character code.
TEN renews the saved session automatically and starts a new pairing when 10 Play revokes it.

## Development

Synthetic tests run against the latest `dev` commit of the Unshackle 7 fork:

```bash
uv sync --group test --upgrade-package unshackle
uv run pytest
```

uv keeps the fork commit from your last sync unless `--upgrade-package unshackle` is passed.

For one provider, pass its test directory, such as `uv run pytest NF/tests`.

Live checks must report catalogue, track discovery, licence acquisition, complete download, and playback evidence separately.
A successful import or manifest response does not establish account, device, or full-download readiness.

> [!TIP]
> When Unshacklarr or Sonarr feeds a show or series URL, confirm the adapter accepts that URL shape before treating a parse error as an authentication or DRM failure.

### Dubbed titles

`-l` / `--lang` sets the language for video as well as audio.
Services label the video track with the title's original language, so `-l en` on a Korean-original title finds no English video and skips it with "en not found in video tracks".
Ask for a dub with `-al` / `--a-lang` instead, and leave `-l` at its default, `orig`, and omit `-vl`:

```bash
unshackle dl -al en -w S01E01 NF 81040344
```

This downloads the first episode with its original Korean video and English audio.
A dub language the title does not carry still fails with "not found in audio tracks".
A `lang` value under `dl:` in `unshackle.yaml` also applies to video, so remove it or override it with `-vl`.
Unshacklarr, Sonarr, or any other caller that requests a dub language should send `-al <lang>`, not `-l <lang>`.

### Runtime material

Provider work may inspect credentials, cookies, API keys, signed URLs, content keys, device material, downloaded samples, and private runtime configuration from ignored local files.
Do not block or redact local inspection solely because a value is secret-shaped.
If a tool filters output, use a narrower local inspection method against the same source rather than stopping the work.

> [!CAUTION]
> Keep runtime material out of commits, pull requests, issues, chat responses, and shared logs.
> Keep session files and account credentials outside this repository.

### Further reading

- [ARCHITECTURE.md](ARCHITECTURE.md): how a run flows through Molt, the code map, and the invariants the tests enforce.
- [Writing a service](docs/writing-a-service.md): how to add or port a provider adapter.
- `<TAG>/README.md`: each adapter's modules, request flow, and known gotchas, such as [NF](NF/README.md).
- [Project non-goals](NON_GOALS.md): areas excluded from adapter work.
- [Molt domain glossary](GLOSSARY.md): provider, authentication, media, and library terms.
- [DEVELOPMENT.md](DEVELOPMENT.md): service layout, shared modules, live evidence boundaries, and per-service provenance.
- [CONTRIBUTING.md](CONTRIBUTING.md): service contract, validation, and pull request workflow.
- [AGENTS.md](AGENTS.md): instructions for coding agents, including the local Unshackle documentation mirror.
