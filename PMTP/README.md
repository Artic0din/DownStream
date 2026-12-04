# PMTP: Paramount+

`PMTP` adapts Paramount+'s international (`INTL`) Android-app platform for Australia, with no region switch (#447).
It resolves movies, series, single-episode videos, and optional `-c`/`--clips` items, and runs authenticated catalogue search.
Authentication uses Android TV pairing (`pairing`) or exported `paramountplus.com` cookies (`cookies`), and protected DASH or HLS streams license through Irdeto for Widevine and PlayReady.
User setup: [README](../README.md#pmtp).

## Modules

| File | Owns |
| --- | --- |
| `__init__.py` | `PMTP` service class: Click `cli`, `authenticate`, `search`, `get_titles`, `get_tracks`, `get_chapters`, `_get_irdeto_session`, `get_widevine_license`, and `get_playready_license`. |
| `client.py` | `ParamountClient`, `_TimedSession`, `build_single_shot_session`, `generate_at_token` (`_AT_TOKEN_KEY`), `redact_at_token`, `loggable_url`, `LoginStatusForbiddenError`, and single-jar `CBS_COM` cookie helpers. |
| `catalogue.py` | Pure show-menu, season, classification, and section pagination helpers (`extract_show_id`, `fetch_seasons`, `fetch_menu`, `extract_configs_from_menu`, `fetch_from_configs`, `fetch_section_items`, `is_clip`, `is_full_episode`, `MenuResult`, `SectionResult`, `PartialSectionError`). |
| `pairing.py` | Android TV code activation (`DevicePairing`, `PairedSession`, `TransientPairingError`, `is_paramount_domain`, `PAIRING_PATH`, `STATUS_PATH`). |
| `config.yaml` | Shared Android phone and TV headers (`user_agent_int`, `user_agent_tv`), `app_secret_int`, `device`, `pairing`, `streaming.rows`, and `regions.INTL` endpoints. |

## Flow

1. **Authenticate.** `authenticate` ignores `credential`, copies Paramount+-domain cookies via `filter_paramount_cookies`, and checks `_sessions.is_configured`.
   Without `session_file`, it verifies exported cookies via `_install_retained_cookie_fallback` (`ParamountClient.install_cookies` calling `check_login_status` on `endpoints.login_status`).
   With `session_file`, it locks `_sessions`, verifies saved `cookies` first, falls back once to retained browser cookies on rejection or `NoUserBridge`, or runs `_pair_interactively` (`DevicePairing.start` and `wait_for_approval` polling `DevicePairing.poll`) before writing `{"cookies": paired.cookies}`.
2. **Resolve titles.** `get_titles` matches `TITLE_RE` and dispatches `/movies/` URLs to `_get_movie` (`endpoints.movie`), `/shows/video/` URLs to `_single_video` (`endpoints.single_video`), and `/shows/<slug>` URLs to `_get_series`.
   `_get_series` fetches `endpoints.shows`, reads `extract_show_id` and `fetch_seasons`, loads `endpoints.menu` via `_fetch_menu` (falling back to the show payload's `showMenu`), extracts `videoConfigUniqueName` values in `extract_configs_from_menu`, paginates `/apps-api/v2.0/{device_type}/videos/section/{section_id}.json` via `fetch_from_configs` and `fetch_section_items`, and builds `Episode` objects in `_build_episode`.
3. **Discover tracks.** `get_tracks` reads `streamingUrl` from `title.data`, validates it with `parse_secure_url`, normalizes path filters and probes `cenc_` candidates in `_replace_asset_type`, parses `.mpd` with `DASH.from_url` or `.m3u8` with `HLS.from_url` on `self.session`, and runs `_align_title_language`.
4. **Licence.** `get_widevine_license` and `get_playready_license` call `_post_license`, which caches a per-`contentId` `ls_session` JWT from `_get_irdeto_session` (`endpoints.irdeto_session` on `self.session`) in `_session_cache` and POSTs `challenge` once via `self.client` (`single_shot=True`) to `endpoints.wv_license` or `endpoints.pr_license` with `Authorization: Bearer <token>`, `X-DEVICE-CAPS`, and `CrmId`/`AccountId`/`SubContentType`/`ContentId`/`at` query parameters.
   `get_widevine_license` unwraps JSON `license` when present or returns `response.content`, while `get_playready_license` validates via `ParamountClient.check_status` and returns `response.content`.
5. **Chapters.** `get_chapters` reads `playbackEvents` from `title.data` (kept from the catalogue item, no extra request): an `Intro` range from `openCreditStartTime` to `openCreditEndTimeMs` and `Credits` at `endCreditChapterTimeMs`, all integer milliseconds, skipping preview markers and values past the item's `duration` (seconds).
6. **Search.** `search` (`ANONYMOUS_SEARCH = False`) calls `_authenticated_get` on `endpoints.search` with `term`, `termCount`, and `_locale()`, skips `term_type` values other than `"movie"` and `"show"` (#205), resolves URLs against `regions.INTL.base_url`, and yields `SearchResult` items via `make_search_result`.

## Title references

`TITLE_RE` accepts `http://` or `https://` URLs on `paramountplus.com` or any subdomain, with an optional two-letter locale prefix:

- Movie URL: `https://www.paramountplus.com/movies/example-movie/` or `https://www.intl.paramountplus.com/movies/video/example1234/`
- Show page URL: `https://www.paramountplus.com/shows/example-show/` or `https://www.paramountplus.com/au/shows/example-show/`
- Single-episode video URL: `https://www.intl.paramountplus.com/shows/video/AbCdEf123456/`

Rejected or hazardous shapes for Unshacklarr and Sonarr:

- Bare slugs or content IDs (such as `example-show` or `AbCdEf123456`) do not match `TITLE_RE`, causing `get_titles` to return `None`.
- Show-plus-video URLs shaped `https://www.paramountplus.com/shows/example-show/video/AbCdEf123456/` bind `p1` to `example-show` while `"/video/" in self.title` routes to `_single_video(p1)` instead of `_get_series`.

## Authentication and session

- `AUTH_METHODS` is `("pairing", "cookies")`, and `session_file` takes precedence over exported cookies whenever `services.PMTP.session_file` is configured (#292).
- Without `session_file`, `authenticate` installs exported `paramountplus.com` cookies carrying a non-empty `CBS_COM` cookie, emitting `AuthenticationState.SESSION_REJECTED` and raising `ValueError` when `CBS_COM` is rejected rather than asking for `session_file` (#502).
- `_sessions` (`SessionStore.from_config("PMTP")`, `required=True`, `recover_corrupt=False`) validates `session_file` even when valid browser cookies are present (#292) and holds `_sessions.lock()` across session reads, `check_login_status` probes, interactive pairing, and writes.
- The session file stores `{"cookies": [...]}` with `name`, `value`, `domain`, `path`, `expires`, `secure`, and `domain_specified` per `paramountplus.com` cookie (`cookie_jar_from_state`), requiring `CBS_COM` and using `SessionStore.write` (`strict=False`) so disk `OSError`s warn and continue (#415).
- There is no token-renewal endpoint: `ParamountClient.check_login_status` verifies `CBS_COM` against `endpoints.login_status` and requires HTTP `200` with `isLoggedIn: true` (#428).
- If `check_login_status` raises `ValueError` or `ProviderRequestError` immediately after pairing approval, `authenticate` still writes `{"cookies": paired.cookies}` before re-raising so the next run re-checks the approved session instead of re-pairing (#389).
- `DevicePairing` runs on a `clone_session` carrying `user_agent_tv`, calls `PAIRING_PATH` (`/apps-api/v3.0/androidtv/ott/auth/code.json`) in `start` for `https://www.paramountplus.com/activate/androidtv/`, and polls `STATUS_PATH` (`/apps-api/v3.0/androidtv/ott/devices/auth/status.json`) via `poll_request` at `retryInterval // 1000` seconds until `retryDuration // 1000` seconds elapse.
- During `DevicePairing.poll`, transient outages and `payload.get("success") is not True` return `None` (pending), non-`200` HTTP statuses raise `ValueError`, and `success: True` requires a `CBS_COM` cookie in the pairing jar.
- Mid-run, `_authenticated_get` treats only HTTP `401` as paired-session rejection and switches once to retained browser cookies (`_install_retained_cookie_fallback`) to retry the request without rewriting `session_file` (#292).
- When `NoUserBridge` serves a search, list, or scheduled job, `ensure_user_present` stops `DevicePairing` before any network call (#331), and `authenticate` tries retained browser cookies once when no usable saved session exists (#509).

## Tracks and DRM

- `get_tracks` validates `title.data["streamingUrl"]` with `parse_secure_url` (#515), strips `/l(...)`, `/o(...)`, and `r(3840x2160)`/`r(2560x1440)`/`r(1920x1080)` path caps in `_replace_asset_type`, rewrites `bakery.pplus.paramount.tech` to `vod.pplus.paramount.tech`, and probes `cenc_` in place of `cenc_precon_` once via `ParamountClient.probe_manifest_candidate` on `self.client`.
- Manifests parse through `DASH.from_url` (`.mpd`) or `HLS.from_url` (`.m3u8`) on `self.session`, while other formats raise `EnvironmentError` (#204).
- Android-app Irdeto `ls_session` tokens license Widevine (`endpoints.wv_license`, up to 1080p on Widevine L3) and PlayReady (`endpoints.pr_license`, up to 2160p HEVC on PlayReady SL3000) (#120).
- Catalogue builders stamp `language="en"` and omit `Episode.year` (`None`) so cross-year seasons stay in one folder, and `_align_title_language` replaces `title.language`, inherited video languages, and `is_original_lang` when `tracks.audio` (excluding `"und"` and `"unk"`) names a single disagreeing language (#302).
- No `OnSegmentFilter` ad-stripping hook runs, and clips are separated from full episodes during catalogue pagination via `is_clip` and `is_full_episode` (#341).

## Configuration

- `config.yaml`: `device_type` sets the API device path segment, `user_agent_int` and `user_agent_tv` set phone and Android TV headers, `app_secret_int` supplies the 16-character secret encrypted into `at` tokens (#120, #461), `device` (`model`, `firmware_version`, `platform`, `app_version`) populates `_get_irdeto_session`, `pairing` (`approval_url`, `device_name`) configures `DevicePairing`, `streaming.rows` sets section page size, and `regions.INTL` (`base_url`, `endpoints`) defines `login_status`, `movie`, `shows`, `menu`, `irdeto_session`, `single_video`, `wv_license`, `pr_license`, `search`, and `image`.
- Private `services.PMTP` keys: `session_file` sets the external `0600` session path, and `default_language` sets the optional request `locale` via `service_default` (defaulting to `"en-us"`, while playback stays fixed to `regions.INTL` (#551)).

## Errors

| Raised | When |
| --- | --- |
| `EnvironmentError` | `_fail` or `generate_at_token` hits invalid config, `404` or `success: false` title/Irdeto payloads, non-JSON replies, total menu/config failure, malformed or unsupported `streamingUrl`, or Widevine licence refusal. |
| `PartialSectionError` | `fetch_section_items` or `fetch_from_configs` loses a page after collecting items, hits the 51-page cap, or loses a season without a clean fallback config (#206, #341). |
| `LoginStatusForbiddenError` | `check_login_status` receives HTTP `403` (region or proxy block), leaving `session_file` untouched so the caller fixes routing (#423). |
| `TransientPairingError` | `DevicePairing.start` hits a retryable outage or HTTP `408`/`425`/`429` on `PAIRING_PATH`. |
| `ProviderUnavailableError` | `check_login_status` encounters a retryable `429`/`5xx` or network outage (#492, #514). |
| `ProviderTransportError` | `check_login_status` or `DevicePairing` hits a fail-fast proxy, TLS, or URL fault (#514). |
| `requests.HTTPError` | `ParamountClient.check_status` rejects a non-200 movie, show, single-video, or PlayReady licence response with a URL-free message (#389). |
| `ValueError` | Cookies or pairing are rejected, saved cookie domains fail `is_paramount_domain`, or `session_file` is missing or invalid. |
| `UnsafeSessionFileError` | `SessionStore` rejects a symlink, non-regular file, wrong owner, or non-`0600` permissions on `session_file`. |
| `SessionFileBusyError` / `SessionFileLockError` | `SessionStore.lock` times out waiting on a competing run or cannot open the `.lock` file. |
| `RuntimeError` | `ensure_user_present` blocks interactive pairing under `NoUserBridge` when no valid fallback cookies exist (#331, #509). |

## Invariants and gotchas

- Scrub `at` query tokens, signed manifest URLs, and Irdeto bearer tokens from every log and exception chain (#220, #389, #520, #596).
  `ParamountClient.send` re-raises `requests.RequestException` via `redact_at_token` with `from None`, `ParamountClient.check_status` omits the URL, `get_tracks` validates `streamingUrl` with `parse_secure_url` before fetching and logs via `loggable_url`, `_error_detail` caps provider text at `ERROR_DETAIL_LIMIT`, and `get_widevine_license` omits refusal bodies that could echo the `Bearer` token (#596).
- Keep API calls on `self.session` and licence POSTs plus `cenc_` probes on `self.client` (#341, #428).
  `self.session` retries `429`/`5xx` (covered by `retry_log_filter`), whereas `self.client` (`build_single_shot_session`, pinned to the run proxy via `run_proxy.pin`) never retries so a licence POST cannot consume extra licences and a `cenc_` probe never triggers urllib3 retry logs.
- Install cookies onto `self.session.cookies` only (`ParamountClient.install_cookies`) and roll back on failure (#520).
  `replace_paramount_cookies` clears only `is_paramount_domain` entries so unrelated `RnetCookieAdapter` cookies survive, and `self.client` stays cookie-free.
- Never treat HTTP `403` as an expired session (#292, #423).
  Paramount+ returns empty-body `403` on region or proxy blocks and `403` on unentitled catalogue items, so `check_login_status` raises `LoginStatusForbiddenError` without overwriting `session_file` and `_authentication_rejected` checks `status_code == 401` only.
- Isolate `api_ignores_season` and partial items per section and per config (#206, #341, #540).
  `fetch_section_items` double-passes `seasonNum` (`seasonNum` and `params`), `fetch_from_configs` switches to an unfiltered fetch plus client-side `allowed_seasons` when >80% of IDs overlap season 1, and failed configs discard partial state unless a sibling config completes with episodes or `clean_empty`.

## Tests

| File | Covers |
| --- | --- |
| `tests/test_pmtp.py` | `TITLE_RE`, `generate_at_token`, `_replace_asset_type` and `cenc_` probe redaction, `_get_irdeto_session`, Widevine/PlayReady licences, episode/clip building, pagination/config fallbacks, `_align_title_language`, `get_chapters`, artwork, and `default_language`. |
| `tests/test_pmtp_client.py` | `ParamountClient` routing and redaction, single-jar `RnetCookieAdapter` rollback, null-safe `catalogue.py` extractors, and pre-fetch `parse_secure_url` checks. |
| `tests/test_pmtp_pairing.py` | `authenticate` precedence, bootstrap and mid-run `401` cookie fallback, `LoginStatusForbiddenError` `403` preservation, `NoUserBridge` fallback, `DevicePairing`, and `SessionStore` write warnings. |

Run: `uv run --group test pytest PMTP/tests`.
