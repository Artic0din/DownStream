# AMZN: Amazon Prime Video

`AMZN` adapts Amazon Prime Video for accounts on Amazon's Australian (`fe`) playback stack (#447).
It resolves on-demand movies, events, and multi-season TV series from title IDs and detail URLs, and searches the server-rendered Prime Video `/search` page.
Authentication uses Android TV pairing (`pairing`) or browser cookies (`cookies`), delivering `AVC` `SDR` DASH streams protected by Widevine or PlayReady.
User setup: [README](../README.md#amzn).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `AMZN` service class, `TVSession`, `TVAuthenticationRejected`, `SearchCardParser`, `CHANNEL_SERVICES`, Australian stack discovery, catalogue pagination, living-room and web playback/licences, and chapter mapping. |
| `pairing.py` | Android TV code-pair registration (`DevicePairing`, `API_BASE`, `APPROVAL_URL`, `positive_int`). |
| `config.yaml` | Browser `headers`, web `device_type`, Android TV `pairing.device` metadata, Australian `stacks.fe` host, and `endpoints`. |

## Flow

1. **Authenticate.** `authenticate` calls `super().authenticate`, snapshots unexpired `COOKIE_DOMAINS` cookies via `_retain_cookie_fallback`, either loads or pairs an Android TV session in `_ensure_fresh_paired_session` (when `session_file` is set) or installs browser cookies via `_install_cookie_fallback`, and runs `_configure_account`.
   `_configure_account` calls `_request_authenticated_home` on `endpoints.home` to verify sign-in and require the `fe` playback stack, validates `stacks.fe` under `primevideo.com`, and queries `endpoints.configuration` to populate `marketplace_id` and the SHA-224 `device_id`.
2. **Resolve titles.** `get_titles` checks `ID_RE.fullmatch(self.title)`, calls `_details` on `endpoints.details` with `sections=("Atf", "Btf")`, and returns `Movies` when `pageContext.subPageType` is `"Movie"` or `"Event"`.
   For series, it reads `seasonSelector` (calling `_details(season_id, ("Btf",))` for other seasons) and paginates `episodeList` `NextPage` tokens through `_episode_page` (`endpoints.widgets`) to return `Series`.
3. **Discover tracks.** `get_tracks` calls `_request_playback`, which tries `_request_living_room_playback` first when `_tv_session` is active (`_tv_access_token`, `_tv_profile_id`, `_tv_actor_token`, `_living_room_playback_envelope`, and `endpoints.playback` with `LivingRoomPlayer` and `vodPlaylistedPlaybackUrlsRequest`) and falls back to web playback (`_playback_envelope` on `endpoints.metadata` and `endpoints.playback` with `WebPlayer` and `vodPlaybackUrlsRequest`) when no living-room envelope exists or cookies take over.
   It prefers an `akamai` CDN entry from `urlSets`, parses DASH via `_living_room_manifest` (on `_tv_http`) or `DASH.from_url` (on `self.session`), sets `title.language`, stores `track.data["amzn"]`, appends external `timedTextUrls` (`subtitleUrls` and `forcedNarrativeUrls`), and stores `transitionTimecodes` in `title.data["amzn_transitions"]`.
4. **Licence.** `get_widevine_license` and `get_playready_license` call `_license`, which reads `playback_envelope`, `playback_family`, and `session_handoff_token` from `track.data["amzn"]`, base64-encodes `challenge` into `licenseChallenge` (with `includeHdcpTestKey: True` on Widevine), POSTs to `endpoints.widevine_license` or `endpoints.playready_license` via `_tv_request` (bearer auth, retrying once on `401` with a refreshed actor token) or `self.session.post` (`sessionHandoff`), and returns `widevineLicense.license` or `playReadyLicense.license`.
5. **Chapters.** `get_chapters` converts `title.data["amzn_transitions"]` millisecond `SKIP_INTRO`, `SKIP_RECAP`, and `END_CREDITS` events into `"Intro"`, `"Recap"`, `"Main Content"`, and `"Credits"` markers, deduplicating collisions so named transitions beat `"Main Content"` (#212, #336).
6. **Search.** `search` (`ANONYMOUS_SEARCH` is `False`, inherited from `Service`) GETs `endpoints.search` with `phrase=self.title`, parses `<article data-card-title=...>` cards with `SearchCardParser`, raises `ValueError` when zero cards parse on a sign-in or captcha redirect path (#155), skips `Unentitled` cards (#408) and `Episode`/`Episodes` cards (#155), extracts IDs via `parse_title` on the first `/detail/` anchor, and yields `SearchResult` items via `make_search_result`.

## Title references

`parse_title` accepts bare IDs matching `ID_RE` and `https://` `/detail/` or `/dp/` URLs on `COOKIE_DOMAINS` (`primevideo.com`, `amazon.com.au`, and subdomains) with at most one slug segment before the ID (#336):

- Bare ASIN or Prime Video ID: `0EXAMPLE1234567890ABCDEFGH` or `B09EXAMPLE`
- Bare GTI ID: `amzn1.dv.gti.00000000-0000-0000-0000-000000000000`
- Prime Video or Amazon AU URL: `https://www.primevideo.com/detail/Example-Show/0EXAMPLE1234567890ABCDEFGH` or `https://www.amazon.com.au/dp/B09EXAMPLE`

`__init__` keeps non-URL free text on `self.title` for `search()`, while `get_titles` rejects it with `ValueError`.
Rejected or hazardous shapes for Unshacklarr and Sonarr:

- Non-Australian retail URLs such as `https://www.amazon.com/dp/B09EXAMPLE` or `https://www.amazon.co.uk/gp/video/detail/B09EXAMPLE` fail host validation in `parse_title` (#447).
- Plain `http://` URLs and `/storefront/` or multi-slug `/detail/<slug1>/<slug2>/<id>` URLs raise `ValueError` in `parse_title`.
- Episode `/detail/<episode_id>` URLs pass `parse_title` as IDs, then fail in `get_titles` when the episode page omits `episodeList` (#155).

## Authentication and session

- `AUTH_METHODS` is `("pairing", "cookies")`, and `session_file` takes precedence over browser cookies whenever `services.AMZN.session_file` is configured (#250, #291).
- Without `session_file`, `_install_cookie_fallback` requires at least one `COOKIE_DOMAINS` cookie matching `AUTH_COOKIE_PREFIXES` (`at-`, `sess-at-`) valid beyond `COOKIE_EXPIRY_MARGIN_SECONDS`.
- `_sessions` (`SessionStore.from_config("AMZN")`, `required=True`, `recover_corrupt=False`) locks `_sessions.lock()` and reads `from_disk=True` in `_ensure_fresh_paired_session` and `_repair_rejected_paired_session`, writing `0600` JSON via `SessionStore.write` (`strict=False`) so disk `OSError`s warn and continue (#415).
- `_normalize_paired_session` stores `accessToken`, `refreshToken`, `expiresAt`, `deviceType`, `deviceSerialNumber`, and `cookies` (remapped from `.amazon.com` onto `.primevideo.com` with `*-main` renamed to `*-main-av`).
- `_paired_session_is_ready` requires fresh `cookies` (`_paired_cookies_are_fresh`) plus `accessToken`, `expiresAt`, `deviceType`, and `deviceSerialNumber` (forcing one re-pair for older files missing TV identity (#554)), and skips startup bearer renewal even when `expiresAt` is past because web calls use `cookies` (#430) while living-room playback lazily refreshes `access_token` (`_tv_access_token`) and `actor_access_token` (`_tv_actor_token`) in memory via `POST https://api.amazon.com/auth/token`.
- `DevicePairing.start` POSTs `https://api.amazon.com/auth/create/codepair` (`API_BASE`) with a fresh `device_serial` and `device_name`, and `wait_for_approval` polls `DevicePairing.poll` (`POST https://api.amazon.com/auth/register`) for `APPROVAL_URL` (`https://www.amazon.com/code`) using the returned `polling_interval_in_seconds` and `expires_in`.
- In `DevicePairing.poll`, `poll_request` returns `None` on transient outages, `error.code == "Unauthorized"` returns `None` (pending), and any other `error.code` raises `ValueError`.
- When `NoUserBridge` serves a search, list, or scheduled job, `ensure_user_present` stops `DevicePairing` before `create/codepair` (#331), and `_ensure_fresh_paired_session` tries unexpired retained browser cookies once before raising `NO_USER_MESSAGE` (#509).

## Tracks and DRM

- Paired sessions request living-room DASH manifests (`playback_family = "living_room"`, `LivingRoomPlayer`, `vodPlaylistedPlaybackUrlsRequest`, `drmStrength: "L40"`, `"Main"` item of `intraTitlePlaylist`) over `_tv_http` to expose EC-3 5.1 and Dolby Atmos (`joc`) audio (#554), falling back to `"web"` (`WebPlayer`, `vodPlaybackUrlsRequest`) when `detailsPageATF` offers no playable envelope or cookies take over.
- `_streaming_technology` restricts requests to `Video.Codec.AVC` (`H264`) and `Video.Range.SDR` up to `1080p`, selecting `PlayReady` (`SingleKey`) when `is_playready_cdm(ctx.obj.cdm)` is true or `Widevine` (`DualKey`, `includeHdcpTestKey: True`) otherwise, while Amazon gates `1080p` licences by CDM family.
- `get_titles` leaves `language=None`, and `get_tracks` resolves `title.language` from `_default_audio_language` (`defaultAudioTrackId`, which may be a dub, ignoring `mul`/`und`/`zxx`) or `_manifest_audio_language` (only when every MPD audio representation shares one language) (#93, #102).
- `get_tracks` merges external `timedTextUrls.result` (`subtitleUrls` and `forcedNarrativeUrls`, deduplicated by URL) as `WebVTT`, `SubRip`, or `TimedTextMarkupLang` with `forced` and `sdh` flags, and performs no segment filtering.

## Configuration

- `config.yaml`: `headers` sets the browser `User-Agent` on `self.session` (#61), `device_type` sets the web `deviceTypeID`, `pairing.device` supplies the Android TV registration profile and `user_agent` for `_tv_http`, `stacks.fe` sets the Australian playback host, and `endpoints` defines `home`, `configuration`, `search`, `details`, `widgets`, `metadata`, `playback`, `widevine_license`, and `playready_license`.
- Private `services.AMZN` keys: `session_file` sets the external `0600` session path, and `default_language` sets `uxLocale` via `_ux_locale` and `service_default` (defaulting to `"en_EN"`, while `_configure_account` still requires the Australian `fe` stack (#447, #551)).

## Errors

| Raised | When |
| --- | --- |
| `EnvironmentError` | Neither cookies nor `session_file` is configured, browser cookies are rejected on `endpoints.home`, or `PAIRED_HOME_MARKER` is still absent after fallback or re-pairing. |
| `click.ClickException` | `_playback_envelope` finds no `playbackActions` because the account lacks entitlement or the title belongs to an Amazon Channel in `CHANNEL_SERVICES` (#408). |
| `TVAuthenticationRejected` | `_validate_tv_response` or `_request_living_room_playback` sees `/auth/token` `400`/`401`/`403` or exhausted bearer `401`, triggering cookie fallback or repair (and mapping to `AUTH_FAILED` if uncaught (#554, #555)). |
| `ProviderUnavailableError` | `DevicePairing`, `_tv_request`, or `_living_room_manifest` hits a retryable `429`/`5xx` or network outage (#514, #554). |
| `ProviderTransportError` | `DevicePairing`, `_tv_request`, or `_living_room_manifest` hits a fail-fast proxy, TLS, or URL fault (#514). |
| `RuntimeError` | `ensure_user_present` blocks `NoUserBridge` pairing, living-room bearer calls return `403` or non-`401` `4xx` (#555), `playback` carries `globalError`/`errorsByResource`, or web `_license` fails. |
| `ValueError` | `parse_title`, `get_titles`, `_configure_account` (non-`fe` stack), `_streaming_technology` (non-`AVC`/`SDR`), `SearchCardParser` sign-in redirect, `DevicePairing` error codes, or `PayloadValidator` checks fail. |
| `UnsafeSessionFileError` | `SessionStore` rejects a symlink, non-regular file, wrong owner, or non-`0600` permissions on `session_file`. |
| `SessionFileBusyError` / `SessionFileLockError` | `SessionStore.lock` times out waiting on a competing run or cannot open the `.lock` file. |

## Invariants and gotchas

- Split TV rejection status codes between `/auth/token` and bearer endpoints (#555).
  `_tv_access_token` and `_tv_actor_token` check `TV_TOKEN_REJECTION_STATUSES` (`{400, 401, 403}`) because OAuth reports revoked refresh tokens as `400`, whereas bearer endpoints (`_tv_profile_id`, `_living_room_playback_envelope`, `_request_living_room_playback`, and `_license`) gate credential rejection and refresh retries on `TV_BEARER_REJECTION_STATUSES` (`{401}`) so a `400` or `403` request or entitlement refusal never discards a working TV session or downgrades surround audio to stereo.
- Isolate living-room traffic onto cookie-free `self._tv_http` (#554).
  `_install_paired_session` builds `_tv_http` via `clone_session` with `pairing.device.user_agent`, `TimeoutHTTPAdapter` (`TV_REQUEST_TIMEOUT_SECONDS`), and zero cookies, and `_tv_request` plus `_living_room_manifest` route through `provider_http` so transport errors never leak `deviceID` or `PVExchangeV1` signed URLs.
- Pair each living-room playback POST with the `actor_token` that fetched its envelope (#554).
  `_request_living_room_playback` passes `actor_token` into `_living_room_playback_envelope` (which skips `trailer` actions) and refreshes both the token and envelope together on its single `401` retry.
- Rebuild account configuration whenever browser cookies replace a paired session (#291).
  `_install_cookie_fallback` sets `_account_configuration_stale = True`, and `_configure_account` re-runs before web metadata or playback calls (restarting itself once if `endpoints.configuration` triggered the fallback and returned `200` or `403` on the prior stack).
- Read `playback_family` from `track.data["amzn"]` during `_license`, send `sessionHandoff` (not `sessionHandoffToken`) on `"web"` licence requests, and never fall back to cookies inside `_license` because tracks are already bound to their manifest's family (#108, #291, #554).
- Inspect `urlsplit(url).path` only when detecting sign-in or challenge redirects in `_authentication_rejected` and `search` so query strings like `?phrase=the+signing+captcha` never raise false auth errors (#155, #291).

## Tests

| File | Covers |
| --- | --- |
| `tests/test_amzn.py` | Loader, `parse_title`, movie and multi-season `seasonSelector`/`NextPage` listing, `AVC`/`SDR` guards, Channel `ClickException` hints, living-room and web tracks/licences, `400`/`401`/`403` TV status splitting, URL/device-ID redaction, language selection, `get_chapters`, `search`, artwork, and `_ux_locale`. |
| `tests/test_amzn_auth.py` | `_normalize_paired_session`, readiness without startup bearer renewal, legacy session fallback, Australian `fe` stack check, single-retry cookie fallback and `_configure_account` rebuilds, `_repair_rejected_paired_session`, `_tv_http` isolation, `NoUserBridge`, and `SessionStore` write warnings. |
| `tests/test_amzn_pairing.py` | `DevicePairing.start` and `DevicePairing.poll` pending (`Unauthorized`), approval, transient `503` retry, fatal error codes, and `ProviderTransportError` URL redaction. |

Run: `uv run --group test pytest AMZN/tests`.
