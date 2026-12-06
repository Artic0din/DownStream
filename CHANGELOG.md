# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Forwarded optional `SearchResult` `entitlement` and `channel` metadata in `payloads.make_search_result()` when supported by the installed Unshackle runtime, and populated them on Apple TV+ and Amazon Prime Video search results (#549).
- Added PlayReady downloads for 7plus, chosen automatically when a PlayReady CDM is loaded (#608).
- Added 7plus recap, intro and credits chapters to downloads, from the cue points in 7plus's playback response (#445).
- Made Amazon Prime Video download its manifest from the CDN Amazon lists first, and added an optional `preferences.cdn` setting to choose another, while responses without a CDN order still use Akamai first (#578).
- Made Disney+ downloads of dubbed titles end with the programme instead of the dubbing-studio credit card that Disney+ appends to the video, audio and subtitles (#569).
- Added ABC iview recap, intro and end-credits chapters to episodes resolved from a show URL, from the cue points in the show and season catalogue (#566).
- Made Disney+ start the Credits chapter at the first frame of the end credits instead of at the later Up Next prompt, and take the intro from Disney+'s older intro labels when the newer ones are missing (#580).
- Added Widevine licensing to Apple TV+, so a Widevine device (`.wvd`) can now download Apple TV+ titles alongside the existing PlayReady support (#603).
- Made ABC iview download Widevine-protected DASH, preferring HEVC and trying a 1080p rendition when a title lists only 720p, and fall back to clear HLS when a title has no DASH stream or its DASH manifest or DRM key request fails (#601).
- Added SBS On Demand intro and closing-credits chapters from the opening- and closing-credits markers in the playback reply (#561).
- Made SBS On Demand search also return standalone movies and TV programmes, each linking to a watch page that downloads as a movie, while news series, pages and live streams stay out of the results (#607).
- Added an optional Amazon Prime Video profile index for paired playback, while keeping the default profile when it is unset (#577).
- Gave Apple TV+ stereo audio tracks their bitrate from the master playlist's audio group, so the 32, 64, 128 and 160 kb/s tracks show their bitrate and can be chosen with the audio bitrate options (#602).
- Made Netflix also request its HDR10 profiles with every UHD manifest, so an HDR10 rendition comes back as a track labelled HDR10 alongside the SDR and Dolby Vision ladders (#565).
- Documented Molt's architecture in `ARCHITECTURE.md`, each adapter's modules, request flow, and gotchas in `<TAG>/README.md`, and how to add or port an adapter in `docs/writing-a-service.md`.
- Made Disney+ also recognise a refused saved session by its error code, so a reworded refusal still falls back to a fresh sign-in instead of failing the run (#571).
- Named Apple's licence status code in Apple TV+ PlayReady licence errors, with specific text for an invalid PSSH, a title not owned in the requested quality, and a missing L1 security level or revoked key (#568).
- Documented Molt's provider-adapter non-goals and removed stale Paramount+ sports and quality claims.
- Added an optional Disney+ profile index for credential login, while keeping the default unlocked profile when it is unset.
- Added 9Now recap, intro, chapter, and credits markers from its existing Brightcove playback response.
- Returned validated HTTPS artwork URLs (`SearchResult.image`, `title.data["cover_url"]`, and `title.data["series_cover_url"]` for episodes) across all 14 adapters using images already present in each provider's search and catalogue responses without extra HTTP requests (#527).
- Made Netflix, Disney+, Paramount+, HBO Max, Apple TV+, and Amazon Prime Video honor the per-service `services.<TAG>.default_language` setting, and Disney+ search and Apple TV+ honor `services.<TAG>.default_country`; each keeps its previous locale when the setting is unset, and Paramount+ and Amazon Prime Video still play only from Australia (#550).
- Logged one redacted INFO summary line per Netflix manifest request (web and each Android SD, HD, and UHD request) reporting the requested profile count, offered video stream count, maximum offered height, and security level and HDCP version when present (#529).
- Made Netflix request its Dolby Vision Profile 5 ladder on the Android path, so a Widevine L1 CDM is offered `hevc-dv5-main10-*` up to 1920x1080 at 3672 kb/s instead of only the SDR HEVC ladder at 896 kb/s.

- Made Apple TV+ search keep every result the signed-in account can play — originals, subscribed-channel titles, and purchased store titles — instead of only Apple originals, and added a `purchases` search that lists the account's owned iTunes movies and TV shows as downloadable `umc.cmc` titles; search now needs the account's cookies (#526).
- Netflix now accepts a PlayReady CDM and sends a PlayReady manifest challenge, which makes Netflix offer the 1080p and 2160p HEVC ladders instead of capping at 540p. Licensing and decrypting a 2160p track is not yet verified. A Widevine CDM still works and keeps the previous web path, whose cookie sign-in Netflix caps at 540p, while account credentials still reach 1080p. Both key types remain supported.
- Added `docs/netflix-4k.md`, a plain-English guide to setting up a PlayReady key and getting 4K from Netflix, including what to do when the quality drops.
- Documented the terms Molt, Unshackle, and DownStream use for provider access, media discovery, downloads, and library imports.

### Changed

- Made Disney+ skip kids profiles when it picks a profile automatically, and warn when the configured profile or every unlocked profile is a kids profile, because the catalogue is then restricted (#570).
- Made Netflix skip its separate UHD manifest request on the Android L1 path for SDR runs limited to 1080p or lower without H.265, saving one request per title (#576).
- Made Hayu device pairing wait until the pairing code's own expiry, measured on Hayu's clock, instead of a fixed 10 minutes, so a code is no longer abandoned early or polled after it has expired (#605).
- Made Netflix report a rejected cookie session, and a title that is not available in this region or has a wrong ID, as clear errors when it fetches title details, instead of a raw HTTP error with the request URL or a JSON parse error (#574).
- Made HBO Max name a show or movie from its own catalogue entry when the page's title alias is missing, instead of failing the whole title (#585).
- Made Hayu retry a licence request refused with HTTP 401 or 403 once with a fresh playback token, and name the status when the retry is also refused (#573).
- Added the public TV-app client API keys to the SBS On Demand, 7plus, and ABC iview adapter configs so device pairing works out of the box without copying production `unshackle.yaml` entries.
- Made all 12 TV pairing prompts provide the sign-in link and public code separately, with an expiry time when the provider supplies one.
- Updated the README badge, contributor and development docs, and the 7plus service docstring for Unshackle 7 (`7.0.0`).
- Brought the README and `CONTRIBUTING.md` in line with recent changes: SBS's DRM stream and CDM use, 7plus and 10 search without signing in, Hayu's 720p ceiling on separately keyed episodes, Amazon Prime Video's Australian-only accounts, committable shared app constants, and the pull request baseline check.
- Imported `Generator` and `Callable` from `collections.abc` instead of their deprecated `typing` aliases in Paramount+ and the Stan tests.
- Moved the test workflow to `actions/checkout` v7.0.1 and `astral-sh/setup-uv` v10.3.3, pinned by commit, so it no longer runs on the deprecated Node 20 action runtime.
- Raised the test suite's pytest requirement to 9.0.3 or later, which fixes the shared `/tmp/pytest-of-{user}` directory handling (CVE-2025-71176).
- Added a shared `StubHTTPAdapter` (`requests.adapters.BaseAdapter`) test transport in `conftest.py` and removed Hayu's four test-only `isinstance(self.session, requests.Session)` / `isinstance(response, requests.Response)` branches so Hayu concurrency-unlock tests run against a real `requests.Session` and `requests.Response`.
- Deepened Paramount+'s transport redaction, `at`-token signing, single-jar cookie management, and explicit menu/section pagination into `PMTP/client.py` and `PMTP/catalogue.py`, and enforced `parse_secure_url` on `streamingUrl` before probing or fetching manifests.
- Unified Netflix's web and Android Widevine playback behind a two-adapter seam in `NF/playback.py` (`WebPlayback` and `AndroidPlayback`), moved Android session cache persistence into `NF/android.py` reusing `NF/msl.py` AES-CBC decryption, and replaced Netflix's custom title-cache lock with `SessionStore`.
- Deepened Stan's session state, compare-and-swap file persistence, renewal, and cookie fallback into `STAN/auth.py` (`StanSession` and `SessionSnapshot`), and added an injectable `transport`/`autostart` seam to `StreamLease` in `STAN/session.py`, shrinking `STAN/__init__.py` to a thin Unshackle adapter with no external behaviour change.
- Extracted Disney+ authentication, device-pairing orchestration, proactive token renewal, and account-eviction session persistence into a Click-free `DSNP/auth.py` module (`DsnpAuth`) and drove `DSNP.bootstrap` directly through it without bypassing `Service.__init__`.
- Consolidated JSON type guards, strict HTTPS/trusted-host URL validation, and 3-segment JWT claim and `exp` decoding into one zero-I/O root `payloads.py` module across all 14 providers and pairing/transport helpers while keeping title-URL path parsers and provider-specific field rules inside each provider folder.
- Consolidated URL-redacting HTTP transport error classification, pairing-poll transient retry handling, `5xx` outage checks, and auxiliary session cloning behind `provider_http.py` across all pairing modules, playback leases, and foreground outage wrappers while keeping provider-specific `4xx` and JSON rules inside each provider folder.
- Consolidated session-file path validation, locking, atomic `0600` persistence, and unsaved in-memory fallback behind `SessionStore` in `session_files.py` across all 13 session-file providers and `DSNP.bootstrap`, unifying lock files on `<session_file>.lock` and foreground lock waits on the shared 31-minute default.
- Made Netflix probe the complete HEVC CENC, PRK, and PRK-DO ladder with a Widevine L1 CDM even when its separate HD request is capped, parse returned HEVC tracks, and isolate Android sessions by CDM system ID.
- Registered Disney+ as an Android-TV device and selected its HDR10 TV scenario for PlayReady SL3000, licensing a 3840×2160 HDR10 track while keeping Widevine on the regular ladder that the configured device can license.
- Made Stan fetch its endpoint configuration before taking the session-file lock on a normal start too, not only when the stored token is due for renewal, so a slow configuration request no longer holds other Stan jobs out of the session file (#479).
- Recorded in `AGENTS.md` that a provider's shared app constants may be committed while account, device, and session material may not, removed an unused Paramount+ TV app secret from a config comment, and marked the public SBS search key for the secret scanner.
- Made 10 list a show's episodes from the season catalogue it already fetches instead of one extra request per episode, and read the episode number from the card title when the link lacks it.
- Documented in the README that `-l` also sets the video language, and that a dubbed title should be requested with `-al <lang>` so the original video is kept.
- Made the shared session reader report an unsafe session file with its own error type, so Netflix no longer repeats the file-safety checks to tell an unsafe cache file from an unreadable one.
- Stopped pinning the tests to one Unshackle fork commit: they now install the latest `dev` commit of `Artic0din/unshackle`, and `uv.lock` is no longer committed; third-party releases newer than seven days are skipped instead.
- Removed the workarounds that dropped authentication status updates and refused a new pairing after login in a remote session: the fork's session bridge now accepts both and shows a new approval to the user, so providers publish status directly. List and search requests with no user still stop before any provider pairing request. Needs a NAS image built on fork `dev` with Artic0din/unshackle#19 and #20.
- Applied the configured Ruff formatting baseline across the 17 files reported by the repository check.
- Made Paramount+ API calls and the login check use the core session, so they retry on 429 and 5xx replies like other services; licence requests are still sent once.

### Removed

- Restricted Amazon Prime Video and Paramount+ to Australia. AMZN now refuses an account whose playback region is not the Far East stack, and no longer lists the North America or Europe stacks or other countries' Amazon cookie domains. PMTP no longer has the `-r/--region` option, the IP region lookup, the country list or the US platform settings, and always uses the international platform.
- Removed the hourly Amazon Prime Video bearer renewal: Amazon never receives that token, the saved website cookies authenticate on their own, so an AMZN session older than an hour no longer makes a renewal request, and existing session files keep working.
- Removed the Binge session import (`python -m BINGE.bootstrap`); first sign-in uses the device pairing the adapter starts on the first run, and existing session files keep working.

### Fixed

- Routed all DASH and HLS manifest fetches and track conversions through `provider_http` so signed manifest URLs cannot leak into transport or parser errors across any adapter, and enforced this with a convention check.
- Validated Hayu search show IDs and 10 direct-probe URLs against their title parsers before emitting search results, and added a cross-adapter contract test confirming every adapter's `search()` result IDs open cleanly in `get_titles()`.
- Classified refused and expired saved sessions on Stan, Amazon Prime Video, Apple TV+, Hayu, HBO Max, Paramount+, and 7plus as authentication failures (`AUTH_FAILED`, HTTP 401) instead of `INVALID_INPUT` (HTTP 400), and made Stan fall through to interactive re-pairing when both a stored pairing and a retained cookie export are refused (#451).
- Fixed HBO Max `--all-drm` sending the secondary DRM system's licence challenge to the primary DRM system's licence URL by tracking per-DRM licence URLs and fetching the secondary scheme's playback URL on demand (#441).
- Made HBO Max list every episode of a season with more than 100 episodes when it is the season the show page opens on, instead of stopping after the first page (#426).
- Decoupled Amazon Prime Video sign-in redirect host detection from its Australia-only cookie domain list (recognising `amazon.com.au`, `amazon.com`, and `primevideo.com` `/ap/signin` redirects while title links outside `primevideo.com` and `amazon.com.au` remain refused), reconciled contradictory Paramount+ region notes in `[Unreleased]`, and fixed the drifted Netflix PlayReady cell in the README table with an automated convention check (#460).
- Made an SBS On Demand series link for a title SBS does not carry fail with a message saying the series was not found, instead of an HTTP error showing the internal catalogue address (#452).
- Made 10 Play log the HTTP status when it refuses to renew a saved session, instead of re-pairing silently (#440).
- Stopped Paramount+ search from listing collections that could not be downloaded, and made an unsupported Paramount+ link fail with a message naming the accepted links instead of doing nothing (#644).
- Stopped Stan search from listing a result whose id is not a numeric programme id, which then failed to open (#645).
- Stopped Apple TV+ purchases search from listing an owned title under an ID that could not be opened (#646).
- Stopped HBO Max track errors from showing the signed manifest URL when the DASH manifest cannot be parsed (#641).
- Stopped Paramount+ track errors from showing the signed manifest URL when the DASH or HLS manifest cannot be parsed (#636).
- Stopped ABC iview protected-DASH manifest failures from showing a signed manifest URL when no clear-HLS fallback is available.
- Made Hayu search results open when their returned id is passed back to list titles, by returning the show URL as the id instead of Hayu's bare show id (#638).
- Made 7plus and 10 search results open when their returned id is passed back to list titles, by returning the title URL as the id instead of the provider's bare id (#552).
- Stopped Apple TV+ licence requests from following a redirect, which would have resent the licence challenge to the redirect target, and stopped a failed media-playlist request from showing its signed URL; a 429, 5xx, or dropped connection there now reads as a retryable outage (#627).
- Stopped the SBS On Demand licence request from following a redirect, so the stream's licence authentication stays on the KeyOS licence server and a redirect fails the licence with its HTTP status (#628).
- Stopped Netflix from tagging a dub as the original language when no audio track is labelled "[Original]": it now takes the primary audio track Netflix marks as native before falling back to the first track (#575).
- Made Disney+ films resolve with their release year, so downloaded film names and Radarr matching include it (#611).
- Restored Paramount+ intro and end-credits chapters, read from the episode data the catalogue already returns (#559).
- Fixed HBO Max episodes and series posters showing another season's artwork: each episode's image now comes from its own season's reply, and the series poster from the show's reply (#572).
- Stopped HBO Max connection, timeout, proxy and TLS failures on its API and licence requests from showing the request URL and its licence token; a dropped connection or timeout now reads as a retryable outage instead of a sign-in failure (#597).
- Stopped Paramount+ error messages from carrying whole provider replies: they now show the HTTP status and a short provider message, and a reply that is not JSON reports a clear error (#579).
- Stopped HBO Max licence and API failures from printing the request URL and its licence `auth=` token; the errors keep the HTTP status, and a 429 or 5xx reads as a retryable outage (#587).
- Fixed Disney+ films failing with "Disney+ title is not playable": the playback action is now read from the film page, where Disney+ returns it, instead of the empty details container.
- Fixed SBS titles losing every track when one subtitle entry has an empty or unsupported format or no language: that entry is now skipped with a warning, and a recognised file extension in its URL is used before giving up (#563).
- Made Netflix accept browse and search pop-up URLs that carry the title ID in the `jbv` query parameter, such as `netflix.com/browse?jbv=<id>` (#558).
- Made Stan stop an empty Widevine or PlayReady licence reply with a clear "empty licence response" error naming the DRM system, instead of handing empty bytes to the CDM (#564).
- Made paired Amazon Prime Video playback use the registered living-room device for manifests and licences, restoring 5.1 and Dolby Atmos tracks that the browser-only request limited to stereo.
- Stopped Amazon Prime Video from treating living-room HTTP 400 or 403 request refusals as rejected TV credentials or exposing provider error text, avoiding unnecessary re-pairing, stereo fallback, and actor-token refreshes.
- Kept background browsing and search from starting device pairing when Unshackle allows headless requests to continue.
- Reported a Paramount+ episode config or first-page section outage as an error naming the failure instead of "no titles" when no fallback config completes cleanly, while keeping empty listings for shows whose requests all succeed with no items (#455).
- Added a 10-second HTTP request timeout to Hayu's TV device-pairing poll so a stalled connection times out and lets the next poll retry instead of hanging indefinitely (#459).
- Made Disney+ bare-slug Explore search raise the HTTP error on non-OK replies (such as 401, 429, or 503) instead of reporting outages or rejected tokens as "title not found" (#456).
- Reported Stan pairing profile, cookie profile, and cookie playback exchange transport outages as retryable "temporarily unavailable" errors without the request URL or sign-in keywords instead of non-retryable "Invalid input" errors, while keeping permanent proxy/TLS faults fast-failing and unreadable JSON replies as invalid-reply errors (#498).
- Stopped a single unmatched 7plus episode card title from failing the whole series listing: 7plus now falls back to `image.altTag` (`SxxExx`), `catalogueNumber`, and leading `N.` episode numbers, and warns and skips any card that still has no episode number (#444).
- Kept the stored 7plus TV pairing refresh token when a token renewal reply omits `refresh_token` or returns it empty, instead of crashing the run with `ValueError` (#443).
- Made an SBS search reply that lacks its `items` list or `meta` object fail with an error instead of reading as "no results", which the scheduler took to mean the title is not on SBS; a real no-hit reply still returns nothing (#510).
- Filtered Apple TV+ `get_titles` results to the signed-in account's entitled content so store TV shows list only owned seasons and unentitled movies, episodes, and shows are excluded.
- Fixed Apple TV+ search missing iTunes store movies and partially owned TV shows: search now queries the full store catalogue (`pfm=appletv`) instead of the Apple TV+ web-only index, inspects every season playable on show pages so partially owned shows appear, and ignores linked third-party app punchouts (such as SBS, Paramount+, or Binge) that have no Apple stream in both search and track resolution.
- Stopped Binge's playback heartbeat from retrying a revoked session indefinitely during a deferred refresh; it now releases the playback lock after three permanent denials.
- Closed URL and JWT validation drift across providers by rejecting userinfo, whitespace, backslashes, control characters, empty hosts, and malformed ports uniformly in `payloads.py` without chaining raw URLs or tokens in tracebacks, fixing Hayu crashing on non-object JWT payloads or non-finite numbers and Stan accepting `NaN`/`Infinity` as JWT expiry timestamps.
- Stopped Disney+ saved-session refresh outages, Stan `5xx` pairing renewals, and SBS `5xx` account renewals from reporting sign-in wording that tripped `LOGIN` detection instead of retrying; unified Binge `rnet` proxy-tunnel failures on `ProxyError` so proxy rotation triggers consistently; and made Amazon Prime Video, Hayu, and Stan pairing polls fail fast on TLS/proxy faults without leaking request URLs while continuing to wait through transient `5xx` replies.
- Fixed Paramount+ following a leaf symlink in `session_file`, stopped Disney+ and Stan from silently ignoring unsafe (`0644`, symlink, or wrong-owner) session files, refused overwriting an existing non-private session file across all providers, and made `SessionFileBusyError` a retryable timeout so lock contention retries instead of tripping sign-in detection.
- Made Hayu release the one-stream playback lock its server takes for each playback request, so downloading right after listing tracks, or the next episode, no longer fails with "Hayu playback failed: Concurrency Restriction".
- Made an Apple TV+ licence request that Apple rejects with 401 stop with "export Apple TV+ cookies again", like the title, episode and playback requests already did, instead of a bare HTTP error (#484).
- Stopped a Binge show listing failing with "Binge returned invalid season numbering" when a season entry has no season number: that number was never used, and every episode still needs its own season and episode numbers (#486).
- Made 10 report a broken session file as invalid JSON and a group- or world-readable one as unsafe, using the shared session reader's own errors, instead of blaming "TEN session file permissions must be 0600" on any file whose mode was not exactly 0600 (#487).
- Made a Binge search reply that lacks its result keys fail with an error instead of reading as "no results", which the scheduler took to mean the title is not on Binge; a real no-hit reply still returns nothing (#485).
- Made an ABC iview episode downloaded from a video URL fail, and be retried, when the show catalogue cannot be reached, instead of taking its number from the title, which saved an episode such as "Taxi" as season 0 episode 0. A show that really has no catalogue entry still uses the title (#488).
- Made Paramount+ and Amazon Prime Video try the supplied browser cookies when a search or list job has no saved pairing and no user to approve a new one, instead of failing with the no-user error although the cookies would have worked. A run with a user present still pairs first (#481).
- Kept an approved Binge pairing when its session file cannot be written (a read-only directory or a full disk): the run now logs one warning and continues on the paired token, as a failed write after a token refresh already did, instead of failing after the approval was given (#477).
- Made Stan wait long enough for a slow playback-lock cleanup: the wait now covers the retries the session makes when the login service hangs (about 91 seconds instead of 35), so the next title no longer fails with "Stan stream cleanup is still running" while a token renewal is still retrying (#478).
- Made Stan wait long enough for a slow playback-lock cleanup: the wait now covers the retries the session makes when the login service hangs (up to about 171 seconds instead of 35), so the next title no longer fails with "Stan stream cleanup is still running" while a token renewal is still retrying (#478).
- Made Paramount+ report browser cookies that it rejects as rejected cookies when no `session_file` is configured, instead of stopping with "Configure services.PMTP.session_file before pairing Paramount+", which read as a configuration problem (#482).
- Made Netflix report rejected browser cookies as the Netflix rejection when the loaded CDM is not an Android device: the fallback to the account login needs an Android CDM, and without one the run ended with "Netflix credentials login requires an Android Widevine CDM", which hid the real cause (#483).
- Stopped Paramount+ adding one more log filter each time the server reloaded its services, and removed the Paramount+, Stan, Netflix and Hayu log filters that the shared retry-log filter already covers: it strips the whole query string, so passwords, tokens and signed queries still stay out of the retry log (#480).
- Stopped Paramount+ adding one more log filter each time the server reloaded its services, and removed the Paramount+, Stan, Netflix and Hayu log filters that the shared retry-log filter already covers: it strips the whole query string, so passwords, tokens and signed queries still stay out of the retry log. A server that is already running keeps the filters it had installed until it is restarted (#480).
- Made Netflix replace a saved Android session that Netflix rejects after the browser cookies were rejected too: the cookie fallback now deletes the rejected session and signs in once with the account credentials, instead of failing and reusing the same rejected session on every later run (#474).
- Made a Hayu show or episode link whose show page lists no episodes fail with "Hayu returned no episodes for <show>" instead of returning an empty list, which read as "no titles" and skipped the show without an error (#475).
- Made an HBO Max show listing stop with an error naming the episode when a playable episode from a season page has no video type, instead of leaving it out so the season came back one episode short with no error (#476).
- Stopped a Disney+ sign-in with no user present (a scheduled search or list job) from asking Disney+ to email a sign-in code nobody could enter: the emailed-code path now fails before the code is requested, as device pairing already did (#473).
- Kept the cause of a Binge request, Binge licence or 9Now renewal network failure in its error (the HTTP status or error type, never the address), so an outage is retried and a dead proxy is recognised instead of the job stopping with "Invalid input" (#472).
- Stopped a provider outage during sign-in or session renewal being reported as a sign-in failure for 7plus, 10, Paramount+, Disney+ and ABC iview: a dropped connection, a timeout, exhausted retries or a server error now reads as temporarily unavailable, so the job is retried instead of asking for a new pairing, and the 10 refresh and ABC iview signer errors no longer carry the request address (#471).
- Recorded a Stan login-service refusal on the saved paired session file, so a revoked session whose token expiry has not passed no longer reports signed in on the next sign-in attempt instead of showing a new activation code.
- Made HBO Max accept limited-series (`/mini-series/`) links such as Chernobyl, which were rejected and dropped from search results (#442).
- Made Netflix download a title that has no HD version (such as Kath and Kim): its extra HD-only request is refused as "Viewable not available" (playapi-105), which failed the whole title although the SD streams had already been returned.
- Made Stan license a Widevine stream from the key ID in Stan's stream reply: its manifest lists only generic CENC and PlayReady protection, so every download with a Widevine CDM stopped with "Title needs a PlayReady CDM but STAN is configured with Widevine" (#462).
- Made Stan request the DRM system of the CDM the run loaded, so a PlayReady CDM now gets a PlayReady stream and licence, and made a refused Stan licence request report its HTTP status instead of a bare failure.
- Updated the Paramount+ retry-log test to the shared filter, which now strips the whole query from retry logs, so the test suite passes again.
- Fixed HBO Max seasons of more than 100 episodes being cut at 100: the title listing now reads every page of each season other than the one the show page opens on, and stops with a clear error when the provider omits the page count.
- Made Netflix reject a post-handshake reply whose header signature does not match the session key, instead of reading it unchecked.
- Fixed ABC iview episodes downloaded from a video URL being numbered episode 0 (and season 0 when the title has no "Series" prefix): the season and episode numbers now come from the show catalogue, the same as for a show URL, and one-off videos keep the title-based numbers.
- Made the Paramount+ login check require `isLoggedIn`, so a reply with only `success` set no longer counts as signed in.
- Fixed 9Now episode dates for early-morning and overnight shows: the broadcast time is now read as Melbourne time, so an episode aired at 8:00 on 18 November is named 18 November instead of 17 November.
- Made Disney+ renew its account access token about five minutes before the 4-hour expiry during a long run, instead of failing with HTTP 401 on later requests.
- Made Netflix episodes get Intro and Recap chapters from the `credit` and `recap` skip markers Netflix sends in milliseconds; the code read an `intro` marker Netflix never sends, so no intro chapter was ever added.
- Made Hayu episodes that key each quality separately download at 720p instead of failing with `CEKNotFound`: Hayu's licence never includes their 1080p key, so that tier is left out; episodes under a single key still download at 1080p.
- Recovered HBO Max from a saved paired session whose expiry does not match its token: it is now reported as rejected and replaced by the retained browser cookies or a new pairing, instead of stopping the run with a ValueError.
- Kept signed manifest and token query strings out of the HTTP retry log lines for every service: one shared filter now strips the query from each URL urllib3 logs when a request is retried.
- Stopped SBS pairing at once with a clear error when SBS rejects the pairing code or the request, instead of waiting out the 30-minute approval window: only SBS's "authorization pending" reply now keeps it waiting.
- Stopped SBS pairing at once with a clear error when SBS answers 400 with anything other than "authorization pending", such as an unknown or missing pairing code, instead of waiting out the 30-minute approval window.
- Made an Apple TV+ title or playback request that Apple rejects with 401 stop with "export Apple TV+ cookies again" instead of a bare HTTP error.
- Made an Apple TV+ sign-in page, title, episode list or playback request that Apple rejects with 401 stop with "export Apple TV+ cookies again" instead of a bare HTTP error.
- Made Stan fetch its endpoint configuration before taking the session-file lock when the stored token is due for renewal, so a slow configuration request no longer holds other runs out of the session file.
- Stopped Paramount+ treating an HTTP 403 from the login check as an expired session, so a region or proxy block now fails with the HTTP status instead of re-pairing over a saved session that is still valid.
- Stopped Prime Video search offering titles that are not included with Prime, such as Binge Amazon Channel shows, and made a Channel title fail with the Channel's name and the service to use instead of a bare "Subscribe".
- Made 7plus, ABC iview, Binge and Disney+ wait for the shared 31-minute session lock instead of 60 seconds, so a second job queues behind a first-run pairing instead of failing.
- Made a failed session write warn and let the run continue for Amazon Prime Video, HBO Max, Disney+, 10, SBS, ABC iview, 7plus, 9Now, Hayu and Paramount+ instead of stopping it, so the next run renews the saved session or re-pairs.
- Changed the Binge "session could not be stored" warning to say the run continues and the next run renews or re-pairs, instead of telling you to re-import the browser session.
- Made the 10 pairing check and the SBS session refresh stop at once on a TLS or proxy error instead of treating it as a temporary outage, and removed the sign-in address from 7plus pairing, token-refresh and cookie sign-in error messages.
- Kept the Paramount+ app token out of error messages and logs: failed show, movie, video and licence requests now report only the HTTP status, and failed section fetches no longer print the request URL.
- Kept the Paramount+ app token out of the connection retry warnings that API calls now produce.
- Marked Apple TV+ 4K as unverified instead of "not offered" in the README availability table, because Apple's track list includes 4K-wide video that has not been downloaded yet.
- Reported a Paramount+ menu outage as an error naming the status instead of "no titles", rejected a licence session reply with no session value, and saved an approved Paramount+ pairing when the login check right after approval fails.
- Gave every Netflix episode of a show the same year in its file name instead of the year of its own season.
- Made `unshackle search NF` work with Netflix browser cookies: the search command loads no CDM, so Netflix now skips its CDM setup for that case and still refuses to request tracks without a Widevine CDM.
- Made Disney+ log why it ignored a session file with loose permissions or invalid JSON, instead of silently starting a new sign-in.
- Saved an approved Hayu pairing before the first token request, so a failed request right after approval no longer discards the approval and asks for a new code.
- Restored SBS On Demand downloads: SBS now refuses its clear stream for titles such as *Alone Australia*, so the adapter asks for the DRM stream your CDM can license, reads it through Google DAI, licenses it with the stream's KeyOS credentials, and leaves the inserted ads out of the download.
- Kept the Stan session token out of the HTTP retry log lines, which printed it when a request was retried.
- Kept Hayu playback and licence tokens out of the HTTP retry and debug log lines that printed the full request URL when a connection failed and was retried.
- Stopped the Apple TV+ episode listing at the first empty page, so a short response now fails after one request and names how many episodes were found instead of requesting further empty pages.
- Stopped the Disney+ session bootstrap from blocking other runs on the same session file while it waits for device approval, from leaving a temporary lock file behind, and from making requests with no timeout.
- Closed Disney+ Recap and Intro chapters at their end markers, kept chapter times exact to the millisecond, and reported a playback response with no sources as invalid instead of crashing.
- Kept the Netflix account password, email and login cookies out of the HTTP retry and debug log lines that printed the full login request URL when a connection failed and was retried.
- Named the HTTP status in Stan request rejection messages, so a denied or failed stream request now says which response Stan returned.
- Stopped Amazon Prime Video, HBO Max, SBS and 10 waiting up to 31 minutes on a busy session file: they now give up after 60 seconds with a clear error naming the service, and a cancelled job stops waiting at once.
- Refused a `session_file` inside the Molt repository for Disney+, ABC iview, 9Now, 7plus, Hayu and Stan, so a login token and its lock file can no longer be created where `git add -A` would stage them.
- Made the Binge session import wait for a running Binge download's session lock, so a forced import no longer replaces the session file while that run is rotating it.
- Kept the captured token valid when the Binge session import cannot write its output file: the import now checks it can write before renewing the token.
- Released Binge's new playback lock when the playback response carried an invalid manifest URL or CDN token, instead of leaving the lock held.
- Reported a Binge response whose body could not be read as an invalid response instead of stopping the download's playback heartbeat.
- Capped Binge's token refresh at one 30-second try, so a slow refresh no longer overruns playback lock cleanup and fails the next title.
- Kept running Binge downloads alive when another run refreshes the shared session: the heartbeat now picks up the newly stored token instead of failing on the old one.
- Stopped list and search requests that have no user from asking AMZN, AUBC, BINGE, DSNP, HAYU, HMAX, NINE, PMTP, SBS, SEVEN, STAN and TEN for a device pairing code they could never show, which left an unused device registration at the provider.
- Fixed Apple TV+, Prime Video, Stan, Paramount+, HBO Max and the other providers failing in a remote session after login: status updates the core no longer accepts are now dropped, so title listing and cookie fallbacks complete, while a cancelled or failed session still stops.
- Restored Binge, Disney+, Stan, Paramount+, 7plus, Hayu, Netflix, 9Now and ABC iview listing in the API, where the no-user bridge failed the session lock's activity check and every refresh reported "this login needs the user".
- Flushed a newly approved Stan pairing to disk before publishing its session file, so a crash or power loss right after approval cannot leave an empty file.
- Warned with the file name when Stan ignores an existing session file it cannot trust, such as one with group or world read permission, instead of re-pairing silently.
- Reported Stan pairing and session-renewal network failures, including exhausted 5xx retries, as a clear "Stan network request failed" error instead of a raw HTTP library exception.
- Started Stan device pairing when the exported `STAN.txt` cookie has expired and `session_file` is configured, instead of stopping with "Stan session expired".
- Selected Hayu tracks by language again: unlabelled `und`/`unk` tracks take the show's availability language, so a `-l en` download no longer fails in track selection with "en not found in video tracks and no fallback available".
- Labelled SBS titles with the language its catalogue publishes instead of English, and let Paramount+ and Disney+ adopt the manifest's single audio language over the hardcoded or locale-derived one.
- Fixed Paramount+ track discovery crashing on the removed `Tracks.audios` attribute.
- Fixed Amazon Prime Video `/detail/<name>/<ID>` links being read with the name as the title ID.
- Stopped Amazon Prime Video listing failing on titles and episodes whose release year is 0 or negative; the year is now left unknown.
- Stopped Amazon Prime Video TV pairing failing over device type and serial number fields that Amazon's approval response may omit and the service never uses.
- Marked where an Amazon Prime Video recap ends, so the episode itself is no longer labelled "Recap" in chapters.
- Restored unlabelled Disney+ device-pairing sessions before the configured credential fallback without weakening labelled account isolation.
- Retried 7plus playback once after a confirmed paired-session rejection, adopting newer shared pairing state before retained browser cookies without reclassifying unrelated provider failures.
- Preferred saved Paramount+ pairing over browser cookies and retried one rejected paired catalogue or media request through provider-scoped retained cookies.
- Reported HBO Max pairing TLS and proxy failures straight away instead of polling for the whole approval window and ending as "No approval".
- Fixed HBO Max chapter listing crashing when an intro end and a credits start fall in the same millisecond.
- Stopped HBO Max title listing aborting when a video in the response has a null `show` or `relationships` field.
- Kept the signed HBO Max manifest address out of the error shown when the manifest request fails to connect.
- Re-paired HBO Max when the saved pairing was revoked and the retained browser cookies were also rejected, instead of failing with "HBO Max rejected the browser session".
- Named HBO Max episodes by season and episode (`S01E01`) again instead of by air date, so Sonarr can match the files.
- Used valid HBO Max browser cookies for list and search requests with no user to approve a pairing code, instead of failing with the no-user error.
- Retried Amazon Prime Video requests once through retained provider cookies after a confirmed paired-session rejection, while preserving saved pairing and unrelated provider errors.
- Retried HBO Max requests once through retained browser cookies after a confirmed paired-session rejection, while preserving saved pairing and unrelated provider errors.
- Kept the 7plus licence ticket out of licence errors: a failed licence request now reports only its HTTP status instead of the full address with the ticket.
- Reported the real problem for an unreadable 7plus session file (for example broken JSON) instead of always saying it must be owner-only.
- Refused a 7plus sign-in address that is not https on a 7plus.com.au host, so a changed or spoofed pairing response can no longer send you to another site.
- Kept 7plus pairing waiting when the server asks to slow down or has a short outage, instead of treating it as a denied pairing or a failure; a TLS or proxy failure now stops with an error that carries no address.
- Retried Stan catalogue and stream requests once through retained browser cookies after confirmed paired-session rejection, including the protected-stream invalid-token response, while releasing outgoing leases before switching to the web playback identity.
- Kept the Apple TV+ master playlist address on the tracks it returns, so an export records the whole stream instead of a single rendition.
- Replaced Binge's obsolete Auth0 TV flow with the current second-screen pairing service so approval stores the playback bearer that catalogue renewal and protected media require.
- Adopted Stan's approved TV session directly, selecting the primary account profile when approval omits one instead of retrying the rejected fresh `/sessions/app` exchange. Pairing persists the approval before profile resolution so a transient lookup failure resumes without a new activation code, and failed private persistence prevents session adoption.
- Sent Stan TV session renewal with the provider's `tz` field so approved device pairing completes successfully.
- Kept the 9Now pairing code alive through a dropped or failed status check: a timeout, a 408, 425 or 429 reply or a server error now keeps waiting for approval instead of abandoning the code on screen.
- Stopped SBS pairing at once with a clear error when the connection fails on a TLS or proxy fault, instead of polling for the whole approval window and ending as "No approval".
- Stopped SBS requiring and saving an ID token it never uses, so a refresh response without one no longer fails after the refresh cookie has already rotated.
- Named the missing `services.SBS.auth_api_key` setting when SBS pairing or refresh starts without it, instead of reporting that SBS returned an invalid TV API key.
- Reported Disney+ credential login alongside pairing and recognized both legacy and encrypted-token saved-session rejections before transitioning once to credentials.
- Tried Netflix browser cookies before account credentials and retried once through Android/MSL only when MSL classified a user-authentication rejection.
- Routed every TV pairing approval through the transient core channel, including 7plus, so approval URLs and codes do not enter provider output or durable logs.
- Kept waiting for the ABC iview link code approval through a dropped connection or a temporary server error, instead of cancelling the 30-minute approval on one failed check.
- Stopped ABC iview login failing when the link check reply had no request ID, a field the login never used.
- Kept a saved ABC iview login through a dropped connection or a temporary server error on startup, which reported the device as unlinked and started a new pairing; the run now stops with a retry message instead.
- Left an ABC iview episode with no title of its own unnamed when listed from a show link, as it already was from a video link, instead of naming it "Series 1 Episode 3".
- Retried Hayu playback once through retained browser cookies when the provider explicitly rejects a paired-device token, without discarding the saved pairing.
- Restored legacy Netflix Android/MSL caches that contain shared-reference markers, including after a time-zone change.
- Applied the shared owner-only, no-follow, cross-process private-session guarantees to every remaining paired adapter and Netflix's Android/MSL state.
- Stopped a failed Paramount+ manifest request, such as one that ran out of retries, from printing the signed manifest URL in its error.
- Made the Paramount+ title argument required, so a run without one stops with a usage error instead of a `TypeError`.
- Stopped Paramount+ naming episodes with their own air year, which split one season across two year folders.
- Made Paramount+ search report a clear error for a failed or malformed response and skip results without a movie ID or show path, instead of crashing.
- Listed every Paramount+ episode whose metadata uses snake-case IDs instead of only the first, and stopped mixed text and number season values crashing the listing.
- Skipped a Paramount+ catalogue item with a blank episode number or no series title instead of failing the whole listing.
- Let Paramount+ shows without a season list ask the season availability API, and stopped a non-numeric season such as `2024A` crashing the listing.
- Kept Paramount+ clips that carry season and episode numbers out of the full-episode listing.
- Kept every Paramount+ request on the run's `--proxy`: the manifest probe no longer goes out from the real IP, and `HTTPS_PROXY` no longer overrides the proxy for API and licence calls.
- Kept Paramount+ episodes from a later section of a show when an earlier section ignored the season filter, instead of dropping them.
- Stopped Paramount+ returning a short series with no error when one season page failed or a section reached the 51-page limit; the listing now fails instead.
- Preserved Hayu audio language as unknown when neither the catalogue nor manifest identifies it, instead of labelling it English and original.
- Secured Hayu and Binge private-session reads against symlinks and serialized each complete first-run pairing transaction so competing processes reuse one saved device session.
- Repaired remotely revoked Stan TV sessions on the first rejected catalogue request, then retried that request once with the renewed or newly paired session.
- Accepted a Netflix MSL response whose only payload is an empty final chunk as an empty result instead of failing with a JSON decoding error.
- Refused a Netflix Android appboot, handshake or login endpoint that is not HTTPS on netflix.com before any request, so a misconfigured endpoint can no longer send the account password over plain HTTP or to another host.
- Stopped Netflix search early with a clear browser-cookies message when only one of `NetflixId` and `SecureNetflixId` is present or the run is signed in through the Android session, instead of an unexplained gateway rejection.
- Left out Netflix Intro and Main chapters when the intro marker is empty or reversed, which labelled the whole programme "Intro" or failed with a duplicate chapter timestamp.
- Signed in to Netflix again once with the stored account credentials when Netflix rejects a saved Android session, and replaced the saved session file, instead of reusing the rejected session on every run; a concurrent job that finds the session already replaced reuses it instead of deleting it and signing in again.
- Replaced an old-format, other-version, bad-checksum or unreadable saved Netflix Android session with a fresh password login instead of failing every run with "Netflix Android session cache is invalid".
- Accepted 10 Play's whole-number JSON expiry during TV pairing and session renewal.
- Accepted SBS On Demand's domain-scoped refresh cookie during TV pairing and renewal.
- Reported Disney+ device pairing in service authentication metadata.
- Restored Disney+ saved sessions before device registration and stopped transient refresh failures from triggering login fallback.
- Reported Stan TV pairing alongside browser cookies in service authentication metadata.
- Made Hayu episode URLs list every season of their parent show instead of only the linked episode's season.
- Reported the real reason when the saved 10 session file is unreadable (for example broken JSON), instead of always saying it must be a regular owner-only file.
- Refused to send the 10 login tokens to a session-refresh address that is not HTTPS on 10.com.au.
- Kept the full 10 episode name after the show title, so "Show - Part 1 - The Start" is named "Part 1 - The Start", and an episode with no title is left unnamed instead of named "None".
- Let 10 search work without signing in or pairing, and made a search with no matches return an empty list instead of an error.
- Reported 7plus TV pairing alongside browser cookies in service authentication metadata.
- Prevented parallel Netflix jobs from corrupting shared title caches, and made Netflix replace an unreadable title cache with fresh metadata.

### Added

- Added an HBO Max search test that replays a real recorded reply for a limited series (Chernobyl), so the reply shape the code reads is the one the service sends (#449).
- Added the shared DevKit pull request check, which rejects non-conventional titles and commit messages, agent attribution and forbidden paths such as `node_modules`.
- Added redacted authentication lifecycle observations for every service, including saved-session health, renewal, rejection, repair, and supported automatic fallbacks in real method priority.
- Added HBO Max TV-code authentication with owner-only bearer persistence, automatic re-pairing after expiry or remote rejection, and browser cookies as the existing fallback.
- Added Amazon Prime Video TV pairing with owner-only renewable-session persistence, automatic bearer renewal, automatic re-pairing after revocation, and browser cookies as the existing fallback.
- Added shared POSIX locking and atomic owner-only JSON persistence for paired-service sessions.
- Added 10 Play TV pairing with owner-only renewable-session persistence, automatic token renewal, and automatic re-pairing after revocation.
- Added SBS On Demand TV pairing with owner-only refresh-cookie persistence, automatic token renewal, and automatic re-pairing after revocation; title search now authenticates before querying the public index.
- Added Paramount+ Android TV pairing with owner-only cookie persistence and exported Paramount+ cookies as a fallback; title search now requires authentication like playback.
- Added 9Now TV device pairing with owner-only saved sessions, automatic access-token renewal, and automatic re-pairing after the saved device session is revoked.
- Added ABC iview TV pairing with private linked-device persistence, per-run revocation checks, and automatic re-pairing after remote unlink.
- Added Binge TV device pairing with owner-only persistence, cross-process first-run coordination, playback-token renewal, and automatic repair of obsolete Auth0 sessions through the current second-screen approval flow.
- Added Hayu TV-code authentication: a first run displays Hayu's six-character pairing code, stores the approved device pairing in an owner-only private session file, and reuses it without browser cookies. Cookie authentication remains available as a fallback. Refs [#229](https://github.com/Artic0din/Molt/issues/229).
- Added 7plus TV device pairing with owner-only saved sessions, automatic refresh-token rotation, and the existing browser-cookie login as a fallback.
- Added the Hayu service with anonymous title search, show/season/episode catalogue listing, cookie-based Gigya authentication, and DASH Widevine playback up to 1080p. Live search returned eight results for "below deck", and a 1080p episode completed, multiplexed, and decoded successfully. Fixes [#225](https://github.com/Artic0din/Molt/issues/225).
- Added Apple TV+ `/episode/` share-URL acceptance: the title parser now takes the `tv.apple.com/<cc>/episode/<slug>/<umc.cmc…>` links Apple's share sheet produces (with or without the `?showId=` query), and `get_titles` resolves an episode ID through the new `uts/v3/episodes/{id}` endpoint into a one-item `Series` carrying the episode's own season, number, name, language, year, and description. The endpoint's live anonymous payload shape was confirmed against the AU storefront (Slow Horses S01E01: complete metadata, clean 404s for show, movie, and bogus IDs), and show and movie flows are unchanged. Fixes [#183](https://github.com/Artic0din/Molt/issues/183).

### Documentation

- Recorded Disney+'s verified protected 1080p media path and clarified why shared packages remain unsupported under the pinned lazy service loader.
- Reconciled the authentication table, development evidence boundaries, and all living service records with the merged pairing and private-session implementation while keeping incomplete live media acceptance explicit.
- Restructured the README with a centred header, prerequisites, per-service setup sections, and GitHub admonitions, and refreshed it against the merged code: DSNP and NINE now show PlayReady support (NINE also Widevine), STAN and PMTP setup are documented, geofences and NF's cookie-only search are noted, and the closed open-work issues are replaced by links to each service's living record.
- Removed the obsolete TEN `api_key` setup instructions; the current timestamp-header login does not read a private signing value.
- Refreshed the README open-issues line: AMZN [#80](https://github.com/Artic0din/Molt/issues/80) is closed with the 1080p vault-CDM path verified downloading (licence gating is CDM-family dependent, follow-ups in [#118](https://github.com/Artic0din/Molt/issues/118)), and DSNP's above-720p work now points at [#136](https://github.com/Artic0din/Molt/issues/136).

### Added

- Added Binge title search for Unshacklarr's "Find it on Binge" button: `BINGE.search()` queries the binge-specific discovery index the web app uses (the startup ServiceDictionary's `SearchV2.bingev1` path — the generic DAZN search endpoint silently ignores the binge brand, which is what made this button look impossible). The index answers without any login (`ANONYMOUS_SEARCH`), returning its full ranked list in one page; each Show/Movie entry yields one result with a Movie/TV Show label, synopsis description, and a binge.com.au ArticleId URL the constructor accepts directly for list-titles, while catch-ups, highlights and collections are skipped. Verified live: "colin from accounts" ranks Colin From Accounts first and its result lists all 24 episodes; gibberish returns nothing. Fixes [#146](https://github.com/Artic0din/Molt/issues/146).
- Added Netflix title search for Unshacklarr's "Find it on Netflix" button: `NF.search()` runs the website's own Pinot search page over the shakti GraphQL gateway with the web client's pre-persisted `SearchPageQueryResults` document (the gateway safelists registered query IDs, so the pinned ID is recovered from the deployed akira bundle when Netflix rotates it, then cached). Each gallery title yields one result with the title's display string, a Movie/TV Show label, and a `netflix.com/title/<id>` URL the constructor accepts directly for list-titles. Pinot is a fuzzy related-titles engine that always fills the gallery, so queries without an exact match return Netflix's own related rows, exactly what the website shows. The constructor keeps a bare free-text query for search while URLs still fail fast, and `get_titles` fails closed on bare text. Verified live: "stranger things" ranks Stranger Things first and its result lists all 42 episodes. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added SBS On Demand title search for Unshacklarr's "Find it on SBS" button: `SBS.search()` pages through the web app's public content-search index (no login needed — `ANONYMOUS_SEARCH`), yielding one result per TV series with description, season-count label, and a tv-series URL the constructor accepts for list-titles. Movies, one-off programs, and news series are skipped until the constructor supports their paths. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added 9Now title search for Unshacklarr's "Find it on 9Now" button: `NINE.search()` queries the tv-api search page's `q` parameter (no login needed — `ANONYMOUS_SEARCH`), yielding one result per series with description, season-count label, and a show URL `get_titles` accepts directly. Only the "Search results" rail is read — a no-hit query returns curated browse rails, which are correctly ignored. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added HBO Max title search for Unshacklarr's "Find it on HBO Max" button: `HMAX.search()` resolves the app's `search-page-rail-results` collection from the `/search` route page and fills it with `pf[query]` using the signed-in session, yielding one result per series, movie, or standalone special with description, season-count or premiere-year label, and an hbomax.com URL the constructor accepts directly for list-titles. Episodes and route-less items are skipped; the endpoint caps at one 25-result page (its page parameters are silently ignored, verified live). The constructor keeps a bare free-text query for search while non-HBO Max URLs still fail fast, and `get_titles` fails closed on bare text. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added Apple TV+ title search for Unshacklarr's "Find it on Apple TV+" button: `ATVP.search()` bootstraps the public web configuration (API base, request parameters, developer token) from the tv.apple.com home page — no login needed, `ANONYMOUS_SEARCH` — and queries the site's own `/uts/v3/search` index, yielding one result per show or movie with release-year label and a canonical URL the constructor accepts directly for list-titles. The constructor keeps a bare free-text query for search while non-Apple URLs still fail fast, and `get_titles` fails closed on bare text with a clear "search query" error. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added Amazon Prime Video title search for Unshacklarr's "Find it on Prime Video" button: `AMZN.search()` parses the server-rendered result cards of the signed-in `/search` page (the SPA's only search contract — further pages are client-side RPC), yielding one result per card with TV Show/Movie label, bare title ID, and a detail URL the constructor accepts directly for list-titles. Cards without constructor-compatible detail links are skipped. The constructor keeps a bare free-text query for search while non-Amazon URLs still fail fast, and `get_titles` fails closed on bare text. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added ABC iView title search for Unshacklarr's "Find it on ABC iview" button: `AUBC.search()` queries the public v2 keyword index (no login needed — `ANONYMOUS_SEARCH`), yielding one result per show or one-off video with description, episode-count label, and an iview URL the constructor accepts directly for list-titles. The constructor keeps a bare free-text query for search while non-iview URLs still fail fast. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added Disney+ title search for Unshacklarr's "Find it on Disney+" button: `DSNP.search()` queries the signed-in Explore endpoint (the one the Disney+ app's own search box uses) with the free-text query, yielding one result per titled entity with description, release year, and browse URL. The constructor now keeps a bare free-text query for search instead of rejecting it at startup, while non-Disney+ URLs still fail fast and `get_titles` keeps failing closed on bare text. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Added Stan's `stan.com.au/activate` pairing bootstrap: a stored paired TV session restores without any cookie export, and with neither the adapter mints an activation code the account approves on the website. Paired sessions play through the Android TV device profile (form-encoded stream allocation, verified live to a 1080p track with DRM Today licensing), and renew through the login service near expiry, falling back to cookies or a fresh pairing when a renewal is refused.

### Changed

- Replaced the Paramount+ web-cookies service with the Android-app architecture: dynamic `at` request tokens, Android login with cached CBS_COM cookies, irdeto session-token authorisation for Widevine and PlayReady licences, and show-menu driven episode discovery. Reaches 1080p on a Widevine L3 CDM and 2160p H.265 on a PlayReady SL3000 CDM (verified against an AU account on the international platform), superseding the licence-policy dead end in [#45](https://github.com/Artic0din/Molt/issues/45).

### Fixed

- Fixed 7plus downloads being capped at 504p while signed-in website playback reached 720p: SEVEN now exchanges the exported Gigya login cookie for the short-lived playback JWT, refreshes it before expiry, and sends it only to the 7plus playback API. Live verification on The Rookie S08E18 returned 180p, 504p, and 720p DASH tracks without placing the account bearer on the shared HTTP session.
- Restored clean Ruff validation after the STAN session tests added typed helpers and recovery fixtures.
- Netflix's HD-manifest fallback now keys on the stable `playapi-535` error code instead of CUP's "maximum video height exceeded" prose, so a reworded message can no longer turn the SD fallback back into a fatal run for accounts or device classes capped below 1080p (refs [#142](https://github.com/Artic0din/Molt/issues/142)).
- HBO Max movie listings no longer crash when a trailer or bonus video carries an empty edit relation: JSON:API sends `"edit": {"data": null}` for those, which is now read as "no playable edit" and skipped instead of raising ([#162](https://github.com/Artic0din/Molt/issues/162)).
- ABC iview accepts the season page a browser shows (`https://iview.abc.net.au/show/<slug>/series/N`) as a show URL, and 10 accepts `www.10.com.au` title URLs (which 301-redirect to the apex host) instead of rejecting both before any request ([#163](https://github.com/Artic0din/Molt/issues/163)).
- 10 catalogue rows with a missing or non-numeric season/episode number now raise "TEN returned invalid season/episode number" instead of silently becoming S00/E00, and Netflix stream entries with an empty `urls` list or a zero `framerate_scale` raise clear errors instead of `IndexError`/`ZeroDivisionError` ([#177](https://github.com/Artic0din/Molt/issues/177)).
- Binge heartbeats no longer spend a beat on a bearer a peer run's rotation may already have invalidated, and Stan renewals no longer strand memory and disk on different tokens: when another run holds the shared session file past the heartbeat's short lock wait, Binge's token refresh now reports the deferral (new `RefreshDeferred`) so the lease skips that beat's PUT and retries on its next interruptible interval, and Stan defers the whole renewal to the next call instead of rotating the in-memory token while the disk keeps the pre-rotation one. Fixes [#215](https://github.com/Artic0din/Molt/issues/215).
- Paramount+ no longer writes signed manifest URLs to its logs: the `Manifest URL:` INFO line and the `cenc_precon_` probe DEBUG lines now log only scheme/host/path (dropping the query string and user-info that carry the signing credentials), the probe failure line logs the exception type instead of its URL-embedding text, while every fetch still uses the full signed URL ([#209](https://github.com/Artic0din/Molt/issues/209)).
- 9Now accepts episode URLs copied from the browser player: `https://www.9now.com.au/<show>/season-N/episode-M?autoplay=1` (or with a `#fragment`) now lists the season instead of failing before any request. Episode URLs match on scheme/host/path only; show URLs keep rejecting queries such as `?tab=clips`, which select different page content ([#179](https://github.com/Artic0din/Molt/issues/179)).
- 9Now fetches the Brightcove player configuration once per run instead of once per episode: the policy key is account/player-scoped, so it is cached on the service instance after the first successful fetch, removing one identical `players.brightcove.net` round-trip per episode on large season jobs ([#180](https://github.com/Artic0din/Molt/issues/180)).
- Overlapping runs that share a Disney+, Stan, or Binge `session_file` no longer race each other's session refresh: the restore, refresh, and store sequence now holds an exclusive lock on a `<session_file>.session-lock` file beside the session file, so a second run waits and then uses the session the first one stored (Binge adopts the other run's rotated token instead of refreshing with the invalidated one). The operating system drops the lock when its holder exits, so a crashed run leaves no stale lock; a run still waiting after 60 seconds stops with a clear "another run is using" error instead of racing it, the heartbeat waits at most one second and retries on its next beat, and Windows keeps the previous in-process locking ([#174](https://github.com/Artic0din/Molt/issues/174)).
- Netflix and 10 now write their cached session secrets owner-only: the Netflix Android session cache (MSL encryption/signing keys and master token) and the 10 access/refresh token cache go through Unshackle's `Cacher`, which writes `0644`; both are now tightened to `0600` right after each write, matching the mode every other secret file in this repo is written and enforced at — and a failed tighten deletes the cache rather than leaving live secrets behind at the weaker mode ([#171](https://github.com/Artic0din/Molt/issues/171)).
- Netflix series construction now fails loudly on an empty catalogue answer: a title whose seasons list no episodes raises "Netflix returned no series episodes" instead of returning an empty `Series` that surfaces later as a generic "no titles returned" selection error, matching the SBS/SEVEN behaviour ([#182](https://github.com/Artic0din/Molt/issues/182)).
- Fixed Disney+ and ABC iview search rejecting queries that start with "HTTP:" (for example "HTTP: The Story of the Web"): the constructor now treats input as a URL only when it has a host or an `http://`/`https://` prefix, matching the other search-capable services. Fixes [#151](https://github.com/Artic0din/Molt/issues/151).
- Apple TV+ manifests that mix CDN-tagged and untagged track URLs no longer lose audio, subtitles, or unique variants: the Apple-CDN (`cdn=vod-ap-*`) preference now applies only within groups of interchangeable alternates (same track type and identity), so a track with no Apple-CDN counterpart — an untagged subtitle or audio track, or a variant offered only off Apple's CDN — is always kept. Competing dual-CDN alternates still prefer the Apple variants, and manifests with no CDN parameters are untouched. Fixes [#161](https://github.com/Artic0din/Molt/issues/161).
- Binge show pages whose slug starts with "watch" (Watchmen is on Binge) no longer misroute to the episode Event API: title parsing now matches a literal `/watch/` path segment instead of the substring `/watch`, so the show lists its seasons ([#160](https://github.com/Artic0din/Molt/issues/160)).
- Binge access tokens are now refreshed mid-run: an authorized call that answers 401 re-runs the session refresh (with its atomic 0600 session-file write) once and retries before failing the title, and the playback lease now takes a token provider — a weak reference to the service's current token, refreshed once the JWT enters its 60-second expiry margin — so heartbeats stop carrying the frozen authenticate-time bearer on long batches. The heartbeat keeps a fresh bearer through refresh failures: a session-file write error is retried, then logged and treated like any other refresh failure — and when the mint succeeded but the write failed, the lease switches to the minted in-memory token (rotation invalidates the previous bearer server-side) and the write is retried at the next refresh. The heartbeat also skips its PUT when `close()` lands mid-refresh, and `close()` joins for the worst-case capped beat (60s) so a slow refresh cannot fail the next title ([#175](https://github.com/Artic0din/Molt/issues/175)).
- Binge `close()` no longer re-stalls on every later call after a playback-lease join times out: the lease is cleared before the join, so the timeout is paid once instead of poisoning the rest of a batch ([#181](https://github.com/Artic0din/Molt/issues/181)).
- Paramount+ title listings no longer die on incomplete metadata: an episode or movie missing `_airDateISO` now builds with no year instead of raising `TypeError`, and items with no usable episode or clip number are skipped, so one bad entry no longer fails the whole listing after a successful fetch ([#159](https://github.com/Artic0din/Molt/issues/159)). Episodes without a `fullEpisode` flag now keep their `episodeNum` instead of being silently dropped, while clip-flagged items keep their rail position.
- Paramount+ track fetching now fails with a clear message instead of a traceback when a title's metadata has no usable `streamingUrl`, or when the manifest is neither DASH nor HLS (for example Smooth Streaming) ([#166](https://github.com/Artic0din/Molt/issues/166)). The unsupported-manifest error no longer embeds the manifest URL, so signed-URL credentials cannot leak through raised exceptions.
- Paramount+ search no longer crashes or mislinks results on mixed term types: sports, collections, and other non-movie/non-show terms are skipped instead of raising `UnboundLocalError` (when such a term leads the results) or inheriting the previous result's URL ([#167](https://github.com/Artic0din/Molt/issues/167)).
- Paramount+ section pagination no longer returns silent partial episode lists: when a page fails after items were already collected, the fetch now raises (letting the caller fall back to the next video config) instead of completing a season with missing episodes and no error ([#168](https://github.com/Artic0din/Molt/issues/168)). A failed config no longer leaves partial episodes or season-detection state behind for the fallback configs, and when every config fails, the pagination error surfaces instead of an empty listing — while a fallback that completes cleanly with zero items (an empty clips rail, an unmatched season filter) still answers empty, unrelated config errors keep the legacy silent fallback, a fallback whose own section fetch failed no longer counts as a clean empty, and a successful config with no sections does.
- Paramount+ `authenticate()` now fails with a clear "credentials required" message when no credential is configured, instead of crashing with `'NoneType' object has no attribute 'sha1'`, so misconfiguration reports point at the real cause ([#176](https://github.com/Artic0din/Molt/issues/176)).
- Paramount+ reads its app secret from `config.yaml` instead of hardcoding it, and a non-string configured secret fails with a clear configuration error instead of a `TypeError` deep in token generation ([#184](https://github.com/Artic0din/Molt/issues/184)).
- SBS On Demand search pagination now stops on any repeated `nextCursor`, not just a consecutive repeat, so an upstream cursor cycle (A → B → A) can no longer page the content-search index forever (review follow-up to [#150](https://github.com/Artic0din/Molt/pull/150)).
- Stan's paired TV heartbeats now send the contract-required `appName` query parameter and the `common-access-token` response header captured at `/streams` time on every heartbeat and unlock, matching the captured Android TV contract; the web profile is unchanged ([#173](https://github.com/Artic0din/Molt/issues/173)).
- Stan's Widevine licence POST now carries the same 10-second timeout as every other Stan call, so a hung licence host can no longer stall an unattended batch forever ([#170](https://github.com/Artic0din/Molt/issues/170)).
- Stan and Binge no longer strand their only valid token when a session-file write fails: both adopt the renewed token in memory first and persist best-effort with a warning, so a disk error costs the next run a re-store, not a full re-pair or re-bootstrap ([#169](https://github.com/Artic0din/Molt/issues/169)).
- Disney+ search no longer rejects colon-containing queries: the constructor only treats `http(s)` schemes or a network location as a URL, so free text like "Alien: Romulus" reaches the Explore search instead of raising at startup (review follow-up to [#147](https://github.com/Artic0din/Molt/pull/147)). Search results whose actions name more than one entity are now dropped instead of arbitrarily linking the lexicographically smallest entity id. Refs [#146](https://github.com/Artic0din/Molt/issues/146).
- Netflix Android manifest requests no longer die when Netflix strips every stream from the HD-only request (playapi-535 "maximum video height exceeded"): the run now continues with the SD manifest, so titles capped below 1080p by the account's playback setting or the device class download at the best offered height instead of failing before track selection. Refs [#142](https://github.com/Artic0din/Molt/issues/142).
- Confirmed Disney+ bare series slug resolution through signed-in Explore search and locked the contract in with a live-shape fixture: `/series/<slug>` URLs absent from the legacy US index (Australia-only titles) resolve through Explore's exact-title match, verified live on The Artful Dodger (one exact title among fifty results, full episode catalogue listed). A signed-in session is required; Explore refuses device tokens, so without one the lookup still fails closed and asks for the entity browse URL. Closes [#140](https://github.com/Artic0din/Molt/issues/140).
- Minted Stan's web playback token through the browser's device-bound exchange (client id, user and profile ids, web client identity) instead of a bare `jwToken`, and kept the exported cookies on the HTTP session; Stan had begun rejecting the bare exchange with `Streamco.Concurrency.VideoNotFound`, breaking every stream request with a 404. Verified live: episode tracks allocate again and the lock releases cleanly.
- Pinned Stan's playback device identity to the exported `streamco_device_id` cookie so stream locks belong to the browser's stable device instead of a freshly minted one per request.
- Parsed the HBO Max primary playback manifest with an Android TV device profile, unlocking the 1080p-and-above ladder and PlayReady offers; verified end-to-end with a 1080p H.265 and DD+ Atmos download.
- Requested Binge playback through the Android TV profile so entitled 1080p tracks and licences are offered; verified with a complete 1080p download.
- Exchanged Stan's cookie token for a real playback session at the web login endpoint before stream requests, matching the browser player.
- Read the Paramount+ player bootstrap and sent a browser user agent so playback requests match the current site contract.
- 9Now numbered seasons are named `SxxExx` with no air year. The air date and its year are passed through only for a year-numbered daily season, which is the case Unshackle names by date.
- Apple TV+ account tokens no longer follow a redirect off HTTPS `apple.com`, including an `http://` URL on an Apple host. Only this account's own `Authorization` and `media-user-token` are removed. A redirect that returns to HTTPS `apple.com` gets `media-user-token` back; `requests` does not restore `Authorization` after a host change. The cookie still stays in the jar for `*.apple.com`, because the home page, API, and licence calls have not been shown to work without it.
- Amazon Widevine/PlayReady licence posts now send the web `sessionHandoff` field Amazon expects (instead of `sessionHandoffToken`), and HTTP rejections surface the provider message instead of a bare 403.
- Stopped adding Apple TV+ provider tokens as default headers on every request, including manifest and media requests; they are now sent as headers only on HTTPS API and licence requests to apple.com.
- Fixed Paramount+ Australia downloads stopping at track selection when the language setting is left at its `orig` default.
- Scoped the SBS On Demand account credential to the SBS playback API, so it no longer travels with manifest and segment requests.
- Fixed Amazon Prime Video downloads stopping at track selection when the language setting is left at its `orig` default; `orig` now follows Amazon's default audio for the account, which can be a dub, or the manifest's only audio language.
- Fixed Binge downloads stopping at track selection when the language setting is left at its `orig` default, and stopped labelling tracks as English when the manifest names another original language.

### Changed

- Updated the README inventory and live matrices, and added a download-capability table covering protocol, DRM, adapter max path, and verified download ceilings per service.
- Stopped Amazon track discovery failing when the playback response names no single default audio language and every stream already carries its own.
- Fetched the Disney+ series original language once per catalogue instead of once per episode.
- Removed the Binge session import's unused `--profile` option; new session files no longer store a `profile` value.
- Proved that a single-file module shared between services loads under Unshackle's real service loader, and recorded the constraints for extracting the duplicated validation helpers.
- Recorded the 2026-11-07 authorised end-to-end download matrix and linked the open follow-up issues for Amazon licence 403, Disney+ series URLs, 9Now show pages, and the Binge post-#76 retest.
- Removed an unreachable status branch from Stan stream-heartbeat retries.
- Stopped Stan device pairing before it starts when `services.STAN.session_file` is not set, with an error naming the setting, because an unsaved pairing added a new device on every run.
- Moved the Apple TV+, HBO Max, 9Now, and Stan tests into their service folders.
- Required test-first behaviour changes and a Ponytail review before every commit.
- Pinned the test suite to this checkout so a differently configured Unshackle services directory no longer replaces the services under test.
- Expanded 7plus with title search and full multi-season catalogue enumeration.
- Expanded SBS On Demand to accept TV series pages, enumerate every available episode, and preserve English track selection.
- Documented the verified 720p ceiling of the current HBO Max AU account and title.
- Added TEN title search with a validated canonical show URL fallback for automatic series setup.
- Added Disney+ emailed-code and browser-based device-pairing authentication through Unshackle's interactive input contracts.
- Clarified that local provider work may inspect private runtime material and removed legal-licensing review gates from repository guidance.
- Updated the provider inventory and development guide with current live-verification boundaries and the repository-wide test command.
- Expanded ABC iview to accept show pages and enumerate every available episode for Sonarr workflows.
- Expanded Paramount+ Australia to accept show pages and enumerate paginated episodes for Sonarr workflows.
- Expanded 9Now to accept show pages and enumerate every available season for `--wanted` selection.
- Sent Paramount+ Widevine requests with the server-issued licence session.

### Added

- Added a supported Binge session importer (`BINGE.bootstrap`) that validates a captured authorisation pair and stores it privately with mode `0600`.
- Added Disney+ session persistence: a one-time pairing bootstrap (`DSNP.bootstrap`) stores the account refresh token, and later runs restore and rotate it without another interactive login.
- Added Disney+ series and movie page URLs as accepted titles, resolved to their entity through the public redirect or an exact-title search.
- Added a GitHub Actions workflow that runs the repository-wide test suite on pull requests and main.
- Added a fresh Paramount+ Australia service for cookie-authenticated movie and episode metadata, DASH tracks, chapters, and Widevine licences.
- Added a fresh Netflix service for cookie-authenticated catalogue, H.264 tracks, subtitles, chapters, and Widevine licences.
- Added a fresh Disney+ service for account-authenticated catalogue, HLS track, chapter, and Widevine licence requests.
- Added a fresh HBO Max service for cookie-authenticated catalogue, DASH track, chapter, and DRM requests.
- Added a fresh Amazon Prime Video service for cookie-authenticated catalogue, DASH track, subtitle, chapter, and DRM requests.
- Added an Apple TV+ service for movie and episode metadata, entitled HLS tracks, and PlayReady licences.
- Added a fresh Binge Australia service for authenticated catalogue, DASH, and Widevine downloads.
- Added an ABC iview service for movie and episode metadata, signed HLS tracks, and captions.
- Added an SBS On Demand service for authenticated episode metadata, direct HLS tracks, and captions.
- Added a 7plus service for episode metadata, DASH and HLS tracks, subtitles, and Widevine licences.
- Added the Unshackle 6-compatible 9Now service with episode, DASH, caption, and DRM support.
- Added a fresh Unshackle 6 TEN service for authenticated 10 Play catalogue and HLS downloads.
- Added a fresh Stan Australia service for cookie-authenticated catalogue, DASH track, chapter, and DRM requests.
- Documented the twelve-provider Unshackle 6 service migration inventory and source policy.
- Expanded the inventory to sixteen services and recorded preferred clean-source candidates.
- Required provider changes to be checked against the ignored local mirror of the official Unshackle documentation.
- Moved the ignored documentation mirror to a visible `reference/` directory.
- Added provider-focused contribution guidance, development instructions, issue forms, and a pull request template.
- Added YAGNI scope discipline to the repository instructions.

### Fixed

- Skipped 7plus search results that cannot be mapped instead of failing the whole search.
- Requested Binge playback through the desktop web profile so software Widevine devices can receive licences.
- Restricted TEN bearer credentials to HTTPS requests on 10.com.au.
- Reported missing TEN catalogue metadata cleanly when a title page contains a null video record.
- Fell back to a fresh TEN login when cached authentication could no longer be refreshed.
- Fell back to a fresh TEN login when refreshing a saved token fails on a network error or the saved entry is not a dictionary, not only on an HTTP error.
- Accepted 7plus' current generic episode labels when building full-series catalogues.
- Preferred 7plus DASH playback over FairPlay-only HLS so supported Widevine downloads complete.
- Accepted Netflix subtitle URLs from both current list responses and legacy mapping responses.
- Restored Amazon Prime Video entitlement and track discovery with browser requests and Amazon's default audio language.
- Sent Binge requests through Unshackle's TLS-fingerprinted session so playback works from container runtimes.
- Updated TEN authentication for the current timestamp-header login and playback API.
- Resolved Stan episode IDs to their parent series catalogue.
- Made Netflix codec mapping compatible with current Unshackle runtimes.
