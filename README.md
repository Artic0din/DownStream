# Molt

Private provider adapters for [Unshackle](https://github.com/unshackle-dl/unshackle) 6.

Each provider lives in a folder matching its service tag, such as `NINE/__init__.py` defining `class NINE`.

## Install

```bash
uv sync --group test
```

Point Unshackle at this repository:

```yaml
directories:
  services:
    - Artic0din/Molt
```

The first configured source defining a tag wins.

## Services

✓ = yes · ✗ = no · — = unknown

| Tag | Name | .wvd | .prd | Cookies | User/Pass |
| --- | --- | --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video | ✓ | ✓ | ✓ | ✗ |
| `ATVP` | Apple TV+ | ✗ | ✓ | ✓ | ✗ |
| `AUBC` | ABC iview | ✗ | ✗ | ✗ | ✗ |
| `BINGE` | Binge | ✓ | ✗ | ✗ | ✗ |
| `DSNP` | Disney+ | ✓ | ✗ | ✗ | ✓ |
| `HMAX` | HBO Max | ✓ | ✓ | ✓ | ✗ |
| `NF` | Netflix | ✓ | ✗ | ✓ | ✓ |
| `NINE` | 9Now | ✗ | ✗ | ✗ | ✗ |
| `PMTP` | Paramount+ | ✓ | ✓ | ✗ | ✓ |
| `SBS` | SBS On Demand | ✗ | ✗ | ✗ | ✓ |
| `SEVEN` | 7plus | ✓ | ✗ | ✗ | ✗ |
| `STAN` | Stan | ✓ | ✗ | ✓ | ✗ |
| `TEN` | 10 Play | ✗ | ✗ | ✗ | ✓ |

BINGE authenticates with a private session file created by its bootstrap flow (see below), not with cookies or a stored password.
DSNP accepts a stored password, or the same kind of private session file from its bootstrap flow.
AMZN negotiates Widevine or PlayReady from the loaded CDM.
TEN also needs its provider `api_key` in private configuration (see below).

## Availability

Highest tier the adapter path offers. ✓ = available · ✗ = not offered on this path · — = unverified.

| Tag | Name | SD (540p) | HD (720p) | FHD (1080p) | UHD (2160p) |
| --- | --- | --- | --- | --- | --- |
| `AMZN` | Amazon Prime Video | ✓ | ✓ | ✓ | ✗ |
| `ATVP` | Apple TV+ | ✓ | ✓ | ✓ | ✗ |
| `AUBC` | ABC iview | ✓ | ✓ | — | ✗ |
| `BINGE` | Binge | ✓ | ✓ | ✓ | ✗ |
| `DSNP` | Disney+ | ✓ | ✓ | — | — |
| `HMAX` | HBO Max | ✓ | ✓ | ✓ | — |
| `NF` | Netflix | ✓ | ✓ | ✓ | ✗ |
| `NINE` | 9Now | ✓ | ✓ | — | ✗ |
| `PMTP` | Paramount+ | ✓ | ✓ | ✓ | ✓ |
| `SBS` | SBS On Demand | ✓ | ✓ | ✓ | ✗ |
| `SEVEN` | 7plus | ✓ | — | — | — |
| `STAN` | Stan | — | — | — | — |
| `TEN` | 10 Play | ✓ | — | — | ✗ |

Open playback issues: STAN [#49](https://github.com/Artic0din/Molt/issues/49).
AMZN's 1080p path is verified downloading through remote vault CDMs ([#80](https://github.com/Artic0din/Molt/issues/80) closed); Amazon gates licences by CDM family, so local file-CDM follow-ups live in [#118](https://github.com/Artic0din/Molt/issues/118).
DSNP above 720p is tracked in [#136](https://github.com/Artic0din/Molt/issues/136).

## Configuration

AMZN uses browser cookies and the web-player DASH SDR path.
With the default `orig` language, AMZN selects Amazon's default audio for the account, which can be a dub, or the manifest's only audio language.
A title with several audio languages and no usable default needs an explicit language.
Registered-device UHD and HDR flows are outside the current implementation.

NF uses browser cookies and the Widevine H.264 SDR web-player path, which caps playback at 540p; HD and FHD require the credentials login on an Android Widevine CDM.
HDR, Dolby Vision, PlayReady, and partially hydrated tracks are outside the current implementation.

BINGE requires a private `services.BINGE.session_file` with mode `0600`, stored outside this repository.
Create or refresh it with the supported import flow:

1. Sign in at <https://binge.com.au> in a desktop browser.
2. Open the developer tools network panel, filter for `indazn`, and pick any API request.
3. Copy the request's `Authorization` header value and its `x-dazn-device` header value.
4. From the repository root, run `uv run python -m BINGE.bootstrap --output ~/.config/unshackle/binge-session.json` and paste both values at the hidden prompts.

The importer validates the pair against the provider, then writes the private file with mode `0600`; pass `--force` to replace an existing file.
Tokens rotate, so capture shortly before importing, and re-import if the file ever becomes invalid.
Only re-import between runs: a running batch keeps its in-memory session, and its next token refresh would overwrite the newly imported file.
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

If a bare slug fails, use the title's `/browse/entity-<ID>` URL.

For unattended runs DSNP needs either a stored password or a private session file.
The session bootstrap login (device pairing or an emailed code) is interactive but only happens once.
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

## Development

Synthetic tests run against the pinned Unshackle 6 revision:

```bash
uv run pytest
```

Live checks must report catalogue, track discovery, licence acquisition, complete download, and playback evidence separately.
A successful import or manifest response does not establish account, device, or full-download readiness.
When Unshacklarr or Sonarr feeds a show/series URL, confirm the adapter accepts that URL shape before treating a parse error as an authentication or DRM failure.

See [CONTRIBUTING.md](CONTRIBUTING.md), [DEVELOPMENT.md](DEVELOPMENT.md), and [AGENTS.md](AGENTS.md) for workflow and per-service provenance.

## Runtime material

Provider work may inspect credentials, cookies, API keys, signed URLs, content keys, device material, downloaded samples, and private runtime configuration from ignored local files.
Do not block or redact local inspection solely because a value is secret-shaped.
If a tool filters output, use a narrower local inspection method against the same source rather than stopping the work.
Keep runtime material out of commits, pull requests, issues, chat responses, and shared logs.
