# DSNP: Disney+

`DSNP` resolves on-demand movies, episodic series, and signed-in catalogue search from Disney+ (`disneyplus.com`), defaulting to `AU` and `en` when no per-service country or language is set.
It authenticates with a saved refresh token in `session_file`, `Credential` sign-in (password or emailed six-digit code), or browser-approved device pairing.
Media delivery uses `HLS` manifests protected by Widevine or PlayReady.
User setup: [README](../README.md#dsnp).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `class DSNP`, `parse_title`, slug and redirect resolution, `search`, `get_titles`, `get_tracks`, `get_chapters`, `get_widevine_license`, and `get_playready_license`. |
| `auth.py` | Click-free `DsnpAuth`, `DsnpApiError`, `endpoint_url`, session restore and persistence, credential and OTP login, profile switching, pairing orchestration, and proactive token renewal. |
| `pairing.py` | `DevicePairing` background `asyncio` WebSocket listener (`start`, `poll`, `close`) with HMAC-SHA256 and AES-128-CFB frame encryption. |
| `socks.py` | `SocksConnector` and `_NoResolver`, tunneling `DevicePairing` `aiohttp` WebSocket connections through `socks5` and `socks5h` proxies. |
| `bootstrap.py` | Standalone CLI (`python -m DSNP.bootstrap`, `main`, `run_pairing`, `_run_bootstrap`) that pairs on a temporary sibling file and publishes a `0600` `session_file`. |
| `config.yaml` | Checked-in `endpoints`, `bamsdk` client header values, and `preferences` (`profile`). |

## Flow

1. **Authenticate.** `DSNP.authenticate` delegates to `DsnpAuth.authenticate` inside `SessionStore.lock`.
   `_web_client` scrapes `clientId` and `clientApiKey` from the `home` endpoint, `_set_bamsdk_headers` updates `self.session.headers`, and `_restore_session` posts `refreshToken` (`REFRESH_TOKEN_QUERY`) to `register` before registering any device (#238).
   When restore returns `None`, `DsnpAuth.authenticate` checks `ensure_user_present` if `credential` is absent (#331), then posts `registerDevice` (`REGISTER_DEVICE_QUERY`) to `register` for `device_authorization` and `x-bamtech-region`.
   With `credential`, `_credential_login` posts `Check` to `graphql`, runs `login` or `_otp_login` (`requestOtp`, `request_input`, `authenticateWithOtp`, `loginWithActionGrant`), selects a profile via `_default_profile` (the default unlocked non-kids profile, else the first one; a configured or all-kids choice logs a warning, #570), and posts `switchProfile` to `graphql`.
   Without `credential`, `_device_login` fetches `bamsdk_config`, posts `requestLicensePlate` to `graphql`, runs `DevicePairing` over BAMSDK `connectionPairing` and `socket`, exchanges tokens at BAMSDK `token` (`exchange`), and redeems the account token via `refreshToken` at `register`.
2. **Resolve titles.** For non-UUID inputs, `get_titles` calls `_resolve_title_url`.
   URLs carrying `encoded_id` follow the unauthenticated redirect in `_redirect_entity` (retrying HTTP `404` `REDIRECT_RETRIES` times, #106), while bare slugs try `_legacy_search` (`legacy_search`) when `device_authorization` is set and otherwise fall back to `_explore_search` (`search`) checked by `_entity_matches_kind` (`page`, #238).
   `get_titles` then fetches `page`.
   When an `episodes` container exists, `_episodes` paginates `season` (`offset`) in `_season_items`, fetches `_language` (`player_experience`) once on the first episode (#97), and returns `Series`, and otherwise `get_titles` returns `Movies` via `_playback_action(page)`, because a film page carries its playback action on `data.page.actions` while its details container lists none (#610).
3. **Discover tracks.** `get_tracks` picks `tv-drm-ctr-h265-hdr10-atmos` when `_supports_uhd_tv_scenario` confirms PlayReady SL3000+ and `ctr-regular` otherwise (#137, #489).
   It posts `resource_id` as `playbackId` to `playback`, caches the reply in `self._playback`, parses the `complete` `url` with `HLS.from_url` and `to_tracks`, sets `_is_dub_card_segment` as every track's `OnSegmentFilter`, and runs `_align_title_language` (#302).
4. **Licence.** `get_widevine_license` posts raw `challenge` bytes to `license` with `_auth_headers` and `application/octet-stream`.
   `get_playready_license` posts raw `challenge` bytes to `license_playready` with `_auth_headers`, `Content-Type` `text/xml`, `Accept`, and `SOAPAction` (#137).
5. **Chapters.** `get_chapters` reads `editorial` markers cached in `self._playback` and maps `recap_start`, `recap_end`, `intro_start`, `intro_end`, `FFEC` (or `up_next` when `FFEC` is missing), and `tag_start` by integer `offsetMillis` into sorted `Chapters`, closing `Recap` and `Intro` with unnamed `None` markers; the older `FFEI` and `LFEI` labels stand in for `intro_start` and `intro_end` only when those are missing (#332).
6. **Search.** `search` (`ANONYMOUS_SEARCH` is not set) queries `search` (`queryType` `ge`) with `_auth_headers`, drops untitled or multi-entity items (#148), deduplicates across containers, and yields `SearchResult` items via `make_search_result` (#147, #547).

## Title references

Accepted shapes in `DSNP.parse_title` (`ID_RE`, `ENTITY_RE`, `TITLE_PATH_RE`, `_disney_url`):

- Entity UUID: `11111111-1111-1111-1111-111111111111`.
- Prefixed entity ID: `entity-11111111-1111-1111-1111-111111111111`.
- Browse URL (optional locale): `https://www.disneyplus.com/en-au/browse/entity-11111111-1111-1111-1111-111111111111`.
- Encoded-ID page URL (optional locale): `https://www.disneyplus.com/en-gb/series/the-mandalorian/3jLIGMDYINqD` or `https://www.disneyplus.com/movies/soul/77zlWrb9vRYp`.
- Bare slug page URL (optional locale): `https://www.disneyplus.com/en-au/series/the-artful-dodger` or `https://www.disneyplus.com/en-au/movies/soul`.

`__init__` keeps non-URL free text (including titles with colons or an `HTTP:` prefix without `http://`, `https://`, or a host, #148, #211) in `self.title_id` for `search`, while `get_titles` rejects any non-UUID that is not an HTTPS `disneyplus.com` URL.
Rejected shapes include `http://` URLs, non-`disneyplus.com` hosts, `/video/` or `/play/` URLs, bare slugs without a URL, non-ASCII bare slugs (`_title_slug` strips non-ASCII characters), and bare slugs that match zero or multiple titles (use `/browse/entity-<id>` instead).

## Authentication and session

- `AUTH_METHODS` is `("pairing", "credentials")`, and cookies are unused.
  `_restore_session` runs first, where an unlabelled `"pairing"` session wins even when `credential` is supplied (#295), `"credentials"` sessions require matching `account` and `profile_index` (#127, #557), and `"pairing"` sessions with a different `account` are skipped.
  When restore returns `None`, `credential` takes precedence over interactive `_device_login` (#122).
- `services.DSNP.session_file` uses `SessionStore.from_config` (`required=False`, `recover_corrupt=True`) and stores `refresh_token`, `method`, optional `account`, and optional `profile_index`.
  `DsnpAuth.headers` renews tokens via `_renew_token` within `TOKEN_RENEWAL_MARGIN_SECONDS` (300s) of `expiresIn` using `time.time()` (#429).
  Foreground `authenticate` waits up to `SESSION_LOCK_TIMEOUT_SECONDS` (1860s, #413) and writes with `strict=False` (#415), `_renew_token` locks for `RENEWED_SESSION_SAVE_WAIT_SECONDS` (5s) and writes only if `_file_refresh_token` matches `_saved_refresh_token` (#429), and `DSNP.bootstrap` locks the target for `PUBLISH_LOCK_WAIT_SECONDS` (60s) and writes with `strict=True` (#332).
- Pairing displays `APPROVAL_URL` (`https://www.disneyplus.com/begin`) and `licensePlate` through `wait_for_approval` with `interval=1` and `timeout` set to `min(expires, 600)` (#524).
  `DevicePairing.poll` returns `None` while pending, returns the event `data` dict on `urn:dss:event:offdevicelogin:refresh`, and raises `RuntimeError` on socket closure, verification mismatch, or frame errors, while `wait_for_approval` raises `TimeoutError` on expiry.
- Under `NoUserBridge` (search, list, or scheduler), runs succeed when `_restore_session` or password `login` completes without prompts, while `ensure_user_present` raises `RuntimeError` before `registerDevice` when `credential` is absent (#331) and before `requestOtp` when `Check` requires an emailed code (#491).

## Tracks and DRM

- `get_tracks` posts playback attributes to `playback` and fetches an HLS master playlist (`HLS.from_url`) from the first source's `complete` `url`.
- PlayReady CDMs with `security_level` at or above `3000` (`_supports_uhd_tv_scenario`, `level >= 3000`) request `tv-drm-ctr-h265-hdr10-atmos` (`3840x2160` `h.264` and `h.265` HDR10 with `ATMOS` and `DTS_X`), whereas Widevine (L1, L2, and L3) and lower PlayReady tiers stay on `ctr-regular` (`1280x720`) because Disney+ returns HTTP `403` on Widevine licences for higher scenarios (#137, #489).
- `_language` reads `originalLanguage`, then `audioSelection` (`default`), and falls back to viewer `targetLanguage` with `language_inferred` set (#137), which `_align_title_language` replaces when the manifest carries one concrete audio language (#302).
  Playback sets `assetInsertionStrategy` to `"SGAI"`.
- `_is_dub_card_segment` drops the dubbing-studio credit card that ends every media playlist of a dubbed title (video, audio and subtitles): segments whose URI contains `-DUB_CARD/`.
  Unshackle fetches an `EXT-X-MAP` only for a kept segment, so the card's init maps are dropped with it (#569).

## Configuration

- `config.yaml`: `endpoints` (`home`, `bamsdk_config`, `register`, `graphql`, `page`, `image`, `legacy_search`, `search`, `season`, `player_experience`, `playback`, `license`, `license_playready`), `bamsdk` (`platform`, `version`, `application_version`), and `preferences` (`profile`).
- Private `services.DSNP` keys: `session_file` (optional `0600` path outside the repository), `preferences` (`profile`, optional non-negative `int` zero-based unlocked profile index for `credential` logins, #557), and optional `default_country` and `default_language` read via `service_default` for `_legacy_search` (#551).

## Errors

| Raised | When |
| --- | --- |
| `DsnpApiError` | GraphQL `errors` is non-empty (`code` holds `extensions.code`), falling back in `_restore_session` on `REJECTED_SESSION_CODES` or surfacing to the caller. |
| `ProviderUnavailableError` | `_restore_session` or `_renew_token` hits a timeout, connection drop, or HTTP `408`, `425`, `429`, or `5xx` via `classify_error`, so callers retry. |
| `ProviderTransportError` | `_restore_session` or `_renew_token` hits a proxy, TLS, or URL fault via `classify_error`, so callers rotate proxies or abort. |
| `UnsafeSessionFileError` | `session_file` or its `.lock` is a symlink, non-regular, wrong-owner, or not `0600`, requiring permission repair. |
| `SessionFileBusyError` | Another run holds `.lock` past the lock timeout (`SessionFileLockError` if opening `.lock` fails), so callers retry later. |
| `EnvironmentError` | Auth headers are read before `authenticate`, the email is unknown, `requestOtp` is refused, or the chosen profile is PIN-protected or unavailable. |
| `RuntimeError` | `NoUserBridge` blocks pairing or OTP (`ensure_user_present`), an interactive handler is missing, or `DevicePairing` WebSocket transport fails. |
| `TimeoutError` | `wait_for_approval` or `DevicePairing` `CONNECT_TIMEOUT` expires before approval. |
| `ValueError` | Invalid title or ambiguous bare slug, malformed payload or non-HTTPS URL, broken season pagination, failed renewal, or blocked session eviction. |
| `requests.HTTPError` | Catalogue, search, redirect, playback, or licence HTTP call returns a non-OK status via `raise_for_status`. |

## Invariants and gotchas

- Keep `Authorization` off `self.session.headers` and fetch it per request via `_auth_headers` (`DsnpAuth.headers`) so CDN manifest and segment requests receive no account token (#36) and long batches trigger proactive renewal (#429).
- `_restore_session` and `_renew_token` pass `operation="account renewal"` to `classify_error` and raise outside `except` so outage messages never contain `"token"` or `"session"` or chain raw URLs that trip sign-in classification (#492, #514).
- `DsnpAuth.authenticate` resets mutable auth fields inside `with self.sessions.lock()`, preventing a waiting login from clearing `_session_profile_index` before the active login saves it (#557).
- `_restore_session` falls back only on `REJECTED_SESSION_CODES`, `"invalid refresh token"`, or `"encrypted jwt rejected:"` with `"decryption failed:"`, while timeouts and other GraphQL errors raise without registering a device or overwriting `session_file` (#238, #287, #594).
- When a fresh `credential` login fails to write `session_file` and the file does not already hold the new state, `_evict_session` unlinks it (raising `ValueError` if `unlink` fails) so a later unattended run cannot restore the previous account (#127, #415).
- `_legacy_search` reflects the US catalogue and needs `device_authorization` (absent on restored sessions), so `_resolve_title_url` falls back to `_explore_search` and checks `_entity_matches_kind` to avoid picking a movie for a series slug (#106, #238).
- `_align_title_language` replaces `title.language` only when `language_inferred` is true, preventing a dub-only manifest from overwriting an explicit catalogue `originalLanguage` (#302).
- `DSNP.bootstrap` pairs against a temporary sibling `.tmp` path before taking `target_store.lock`, avoiding 31-minute download stalls during user approval and stopping `--force` from refreshing the old session (#122, #127, #332).
- `SocksConnector` overrides private `aiohttp.TCPConnector` methods (`_wrap_create_connection`, `_wrap_existing_connection`, `_loop`) under `aiohttp` (`>=3.14,<4`), guarded by `test_websocket_exchanges_binary_data_through_socks5h` (#392).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_dsnp.py` | Service discovery, `parse_title`, slug and redirect resolution, `search`, catalogue pagination, language lookup and alignment, HLS playback scenarios, chapters, licences, and artwork. |
| `tests/test_dsnp_auth.py` | `DsnpAuth` session restore, account and `profile_index` binding, rejection codes, proactive renewal, outage redaction, failed-write eviction, and `NoUserBridge` guards. |
| `tests/test_dsnp_bootstrap.py` | `DSNP.bootstrap` temporary-sibling pairing, `0600` publish, `--force` safety, repo-path and symlink refusal, lock contention, and approval notice cleanup. |
| `tests/test_pairing.py` | `DevicePairing` AES-CFB and HMAC-SHA256 framing, replay and tamper checks, cancellation, handshake timeout, and `SocksConnector` `socks5h` WebSocket tunneling. |

Run: `uv run --group test pytest DSNP/tests`.
