# NF: Netflix

Netflix (`NF`, alias `Netflix`) serves its global catalogue with no `GEOFENCE` or `GEOBLOCK`, resolving on-demand movies (`Movies`) and episodic shows (`Series`).
It authenticates with browser cookies (`WebPlayback`) or account credentials (`AndroidPlayback`) and licenses Widevine and PlayReady tracks over Netflix's Message Security Layer (`MslClient`).
User setup: [README](../README.md#nf) and [docs/netflix-4k.md](../docs/netflix-4k.md).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `NF` service hooks, `parse_title`, `get_titles_cached` locking, metadata mapping, Pinot GraphQL `search`, `_tracks_from_manifest`, `get_chapters`, and DRM licence hooks |
| `msl.py` | `MslClient`, `MslKeys`, `MslError`, RSA `handshake` and `widevine_handshake`, AES-CBC `decrypt_envelope`, HMAC-SHA256 verification, and `redact_url_queries` |
| `android.py` | `AndroidSession`, two-chunk `AndroidMslClient`, `load_or_bootstrap_android_session`, `build_esn`, `has_android_cdm`, and CRC32-checked `0600` cache I/O (`read_android_cache`, `write_android_cache`) |
| `playback.py` | `PlaybackClient`, `WebPlayback` (Widevine v2 and PlayReady cadmium v4 `_request_manifest_v4`, `_v2_manifest`), `AndroidPlayback` (`merge_android_manifests`), `endpoint_url`, `extract_license_response`, and `_format_manifest_summary` |

## Flow

1. **Authenticate.** `NF.authenticate` calls `super().authenticate`, emits `AuthenticationState.READY`, and inspects `NetflixId` and `SecureNetflixId` in `self.session.cookies`.
   When `self.cdm` is `None` (core `search` runs), it requires both cookies, leaves `_playback` as `None`, and skips MSL setup (#406).
   Otherwise it requires `is_widevine_cdm` or `is_playready_cdm`, prefers complete cookies via `WebPlayback.create` (building `create_manifest_challenge` or `create_playready_manifest_challenge` and running RSA `MslClient.handshake` against `endpoints.manifest`) while keeping `credential` in `_fallback_credential`, and falls back to `_authenticate_android` when cookies are absent (#119, #285, #544).
2. **Resolve titles.** `NF.get_titles_cached` locks each title-cache file via `SessionStore.for_path`, unlinks unreadable entries (#228), and namespaces pre-`title_cache_region` runtimes by `default_language` (#551).
   `NF.get_titles` calls `GET` on `endpoints.metadata` (`movieid`, `languages` from `service_default` or `"en-US"`) and builds `Movies` (`_movie`) or flattened `Series` (`_series`).
3. **Discover tracks.** `NF.get_tracks` calls `_request_manifest`, derives `title.language` via `_original_language` (preferring `languageDescription` ending with `" [Original]"`, then the first `PRIMARY` track with `isNative`, then the first track), and builds direct-URL `Video`, `Audio`, and `Subtitle` tracks in `_tracks_from_manifest` without `DASH` or `HLS` parsers.
   `WebPlayback` runs either one Widevine v2 request to `endpoints.manifest` or PlayReady's cadmium v4 two-step (`endpoints.manifest_bootstrap` for `cadToken`, then `licensedManifest` on `endpoints.manifest` translated by `_v2_manifest`, #548), while `AndroidPlayback` requests `video_sd`, `video_hd`, and (on L1, unless the run asks only for SDR at 1080p or below without H.265 and the HD ladder was served) `video_uhd` from `endpoints.manifest` and merges them in `merge_android_manifests` (#119, #490).
4. **Licence.** `get_widevine_service_certificate` reads `config["certificate"]`.
   `get_widevine_license` and `get_playready_license` read `track.data["license_url"]`, send the challenge through `PlaybackClient.request_license` (`WebPlayback` posts to `endpoints.license` while `AndroidPlayback` posts to `endpoints.manifest` with `echo="drmsessionId"`), and unwrap `licenseResponseBase64` via `extract_license_response`.
5. **Chapters.** `NF.get_chapters` maps `skipMarkers` (`recap` to `"Recap"`, `credit` to `"Intro"`, closed by `"Main"` in integer milliseconds) and `creditsOffset` (seconds to `"Credits"`) into timestamp-sorted `Chapters` (#424).
6. **Search.** `ANONYMOUS_SEARCH` is not set (defaults to `False`).
   `NF.search` requires `NetflixId` and `SecureNetflixId` cookies with no active `AndroidPlayback`, posts `SearchPageQueryResults` (`GRAPHQL_PERSISTED_QUERY_ID`, `GRAPHQL_PERSISTED_QUERY_VERSION`) to `endpoints.graphql` for up to 48 `PinotGallerySection` `Movie`/`Show` hits, and refreshes stale query IDs once via `_refresh_persisted_query_id` from `endpoints.browse` and the `akiraClient` bundle (#156).

## Title references

Accepted by `NF.parse_title` (`ID_RE`):

- Numeric ID: `80000001`
- Title URL (optional locale segment): `https://www.netflix.com/title/80000001` or `https://www.netflix.com/au/title/80000001`
- Watch URL: `https://netflix.com/au/watch/80000001?trackId=1`
- Browse or search pop-up `jbv` query URL (#590): `https://www.netflix.com/search?jbv=80000001` (`title` or `watch` path segment wins if both are present)

`NF.__init__` keeps non-URL free text on `self.title` for `search()`, whereas `get_titles` rejects non-numeric strings (#156).
Non-`netflix.com` hosts, non-numeric IDs, and Netflix URLs lacking `/title/<id>`, `/watch/<id>`, or numeric `jbv` raise `ValueError`.

## Authentication and session

- `AUTH_METHODS = ("cookies", "credentials")`, with complete browser cookies (`NetflixId` and `SecureNetflixId`) taking precedence over `credentials`.
- `NF` does not use `services.NF.session_file`.
  `AndroidPlayback` stores its session in Unshackle's cache directory via `android_cache_entry` (`android_session_{credential.sha1}_{system_id}`), locked and written at `0600` through `SessionStore.for_path(..., provider="NF", recover_corrupt=True)` with `write(..., strict=True)` (#119, #490, #513).
- Stored cache envelope keys are `data` (`esn`, `keys.encryption`, `keys.signing`, `keys.master_token`, `user_auth`, `message_id`), `expiration`, `expires_at`, `version`, and `crc32`.
  `AndroidSession.from_cache` drops sessions within `CACHE_RENEWAL_HEADROOM_SECONDS` (10 hours) of `mastertoken_renewal_window`, and `read_android_cache` recovers legacy `jsonpickle` `py/id` `mastertoken` aliases and treats corrupt JSON or bad checksums as misses while raising `UnsafeSessionFileError` on symlinks or non-`0600` files (#342, #394).
- `load_or_bootstrap_android_session` holds `SessionStore.lock()` across cache read, peer-replacement check (`_android_master_token`), `AndroidSession.bootstrap` (`GET` `/`, `POST` `android_appboot` for `nfvdid`, `widevine_handshake` to `android_handshake`, `GET` `/login` for `flwssn`, `VerifyLoginMslRequest` to `android_verify` for `useridtoken`), and `write_android_cache` (#342).
- On `MslError` with `response_code` in `USER_REAUTH_RESPONSE_CODES` (`4`, `7`, `10`) during `_request_manifest`, `WebPlayback` falls back once to `_authenticate_android` if `_fallback_credential` is set and `has_android_cdm(self.cdm)` holds (#285, #503), and a restored `AndroidPlayback` repairs once under lock (#342, #493).
- `NF` has no device pairing (`wait_for_approval` is unused), so headless `NoUserBridge` runs behave identically (#305).

## Tracks and DRM

- Manifests are Netflix JSON payloads over MSL, converted to direct CDN `Video` and `Audio` tracks (`needs_repack=True`, `data={"license_url": license_url}`) and direct HTTPS `Subtitle` tracks.
- `WebPlayback` with Widevine stays on v2 manifests capped by Netflix CUP at 540p (`playapi-535`).
- `WebPlayback` with PlayReady runs cadmium v4 (`_request_manifest_v4`), adding `profiles.video_uhd` (#544, #548).
  Genuine machine-provisioned SL2000 `.prd` files license up to 1080p, whereas shared/leaked `.prd` certificates are capped at 540p with `playapi-1044`, and 2160p requires non-exportable hardware SL3000 keys (#548).
- `AndroidPlayback` requires an Android Widevine CDM (`has_android_cdm`).
  L3 reaches 1080p AVC (`profiles.video_hd`), and L1 (`cdm.security_level == 1`) also probes `profiles.video_uhd`, except when every `-q` is 1080 or below, the range is SDR only, and `-v H.265` is not requested; a capped HD ladder (`playapi-535`) still probes UHD for its 1080p HEVC rungs (SDR HEVC plus Dolby Vision Profile 5 `hevc-dv5-main10-*`, mapped to `Video.Range.DV` by `_video_range`, #490, #534).
- `LANGUAGE_OVERRIDES` maps `"es"` to `"es-419"` and `"pt"` to `"pt-PT"`.
  Audio sets `descriptive` on `rawTrackType == "assistive"` and `joc=6` on `"atmos"` profiles, and `_add_subtitle_tracks` skips `isNoneTrack` and unhydrated tracks (#490), validates HTTPS URLs via `_subtitle_url` (#62, #515), and sets `cc`, `sdh` (`STRIPPED_SDH` when not `cc`), and `forced`.

## Configuration

- `config.yaml`: `certificate`, `endpoints` (`metadata`, `graphql`, `browse`, `manifest`, `manifest_bootstrap`, `license`, `android_appboot`, `android_handshake`, `android_verify`), `android` (`user_agent`, `app_version`, `device_model`), and `profiles` (`video`, `video_sd`, `video_hd`, `video_uhd`, `audio`, `subtitles`).
- Private `services.NF` and global keys: optional `default_language` (via `service_default`, #551), optional `certificate` override, `NetflixId` and `SecureNetflixId` browser cookies, `credentials.NF`, and `cdm.NF` (Widevine or PlayReady).

## Errors

| Raised | When |
| --- | --- |
| `EnvironmentError` | `authenticate` has a CDM with neither complete cookies nor `credential` (supply `Cookies/NF.txt` or `credentials.NF`) |
| `PermissionError` | `AndroidSession.bootstrap` receives `incorrect_password` from `VerifyLoginMslRequest` (fix `credentials.NF`) |
| `MslError` | MSL `errordata` reply (`response_code` in `USER_REAUTH_RESPONSE_CODES` triggers one fallback/repair before raising) |
| `UnsafeSessionFileError` | Android cache or `.lock` file is a symlink, non-regular, wrong owner, or not `0600` (fix or delete the file) |
| `SessionFileBusyError` / `SessionFileLockError` | Another worker holds a session or title-cache `.lock` past `SESSION_LOCK_TIMEOUT_SECONDS`, or lock open fails |
| `RuntimeError` | `_playback_client` is called when `_playback` is `None` (such as a CDM-less search session) |
| `ValueError` | Invalid URL/ID, missing/unsupported/non-Android CDM, HTTP `401` or HTML on `metadata` (#600), empty `Series`, missing `cadToken`, cookie-less `search`, licence error in `extract_license_response`, or invalid payload/endpoint |
| `requests.HTTPError` / `requests.RequestException` | Non-`401` HTTP failures, or MSL transport/HTTP errors re-raised by `MslClient.request_with_header` with queries stripped (#121, #126) |

## Invariants and gotchas

- Enhancement `video_tracks` in `merge_android_manifests` must inherit the SD `drmHeader` and SD `links.license.href` while keeping their own stream `drmHeaderId` (`kid`), because Netflix's HD/UHD licence URLs reject Widevine challenges with `playapi-1049` (#119, #121, #490).
- `VerifyLoginMslRequest` puts `userLoginId` and `password` in URL query params and `MslClient` does not use `provider_http.request`, so `request_with_header` must re-raise `RequestException` and `HTTPError` `from None` through `redact_url_queries` without `request`/`response` metadata, `_require_netflix_host` must gate Android endpoints to HTTPS `netflix.com` before any network call, and `retry_log_filter` must stay imported (#121, #126, #342, #418).
- Cadmium v4 (`_request_manifest_v4`) fingerprints the exact canned WRM header in `playready_manifest_init_data` (hand-built `pssh` box, valid only for single-record 4.x headers) to issue `cadToken` in `MslClient.last_common`, and `licensedManifest` and `request_license` must reuse the same `cadToken` and `xid` (#545, #548).
- `create_playready_manifest_challenge` must omit `rev_lists` because remote PlayReady CDMs reject it, and `get_playready_license` must encode `str` challenges from `pyplayready` to `bytes` (#544).
- `android_appboot` normally returns HTTP `400` (`MSL_PARSE_ERROR`) while minting `nfvdid`, `AndroidMslClient` frames two payload chunks, and `parse_response_with_header` joins raw chunk bytes before UTF-8 decoding (#34), verifies HMAC-SHA256 over decoded `headerdata` (#425), and returns unwrapped bodies when `"result"` is absent (#119).
- Android fallback regexes for `playapi-535` and `playapi-105` require `(?!\d)` so longer codes like `playapi-5350` stay fatal, and `playapi-105` on `video_hd` downgrades to SD only when `title.data["hd"] is False` and the error is not `MslError` (#145, #221, #465).
- Cookie-to-Android fallback runs only when `has_android_cdm(self.cdm)` is true so non-Android CDMs report the cookie rejection rather than a CDM mismatch (#503), and keeps `_fallback_credential` when restoring a cached session so a double rejection repairs under lock without clobbering a peer's fresh `master_token` (#342, #493).
- `_series` stamps every episode with the show-level `video["year"]` (never per-season `year`) so multi-season filenames match in Sonarr (#390), and `get_titles` raises non-JSON metadata errors outside `except ValueError` so `JSONDecodeError.doc` is not chained (#600).
- Core's root `Cacher` is falsy when empty and rejects aware `datetime` comparisons, so `_persisted_query_id` checks `cache is not None` and passes integer seconds to `cache.get(key).set` (#156), while `get_chapters` sorts timestamps and drops colliding `creditsOffset` entries because `Chapters` rejects duplicates and post-hoc `0` insertions (#424).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_nf.py` | Service load, `parse_title`, auth precedence and fallback, `get_titles` / `get_titles_cached` locking, track/subtitle/chapter mapping, Pinot `search` and query-ID refresh, artwork, and `default_language` |
| `tests/test_android.py` | `build_esn`, `widevine_handshake`, `AndroidSession.bootstrap`, `0600` cache and peer-repair locking, SD/HD/UHD merging, `playapi-535`/`playapi-105` fallbacks, and query redaction |
| `tests/test_playback.py` | `WebPlayback` Widevine v2 and PlayReady cadmium v4 (`cadToken`, `xid`, `_v2_manifest`), `playready_manifest_init_data`, `AndroidPlayback` merge/fallback, `extract_license_response`, and `_format_manifest_summary` |
| `tests/test_msl.py` | RSA `handshake`, AES-CBC envelopes, multi-chunk UTF-8 decoding, HMAC-SHA256 header/payload verification, and `MslError` `response_code` |
| `tests/test_dv5.py` | `merge_android_manifests` preservation of `hevc-dv5-main10-*` UHD groups with SD `drmHeader` and `AndroidPlayback` wire profile requests |
| `tests/test_dv5_config.py` | `config.yaml` contract for `profiles.video_uhd` (DV5 + SDR HEVC ladders) and `_video_codec` coverage |
| `tests/test_dv5_range.py` | `_video_range` mapping of `dv5`, `hdr10`/`-hdr-`, and SDR profiles to `Video.Range` |

Run: `uv run --group test pytest NF/tests`.
