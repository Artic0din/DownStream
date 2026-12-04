# Developing provider services

This repository is loaded by Unshackle 7 as a service directory; it is not a standalone application.

## Local reference

The ignored official documentation mirror is in `reference/unshackle-docs/pages/`.
Read the service guide, architecture page, and relevant API references before changing provider code.

## Local configuration

Add this repository's absolute path to the private Unshackle configuration while developing:

```yaml
directories:
  services:
    - /absolute/path/to/Molt
```

Do not commit the private configuration.
The first configured service directory that defines a tag wins.

Provider work may inspect credentials, cookies, API keys, signed URLs, content keys, and device material from ignored local runtime files.
Do not block or redact local inspection solely because a value is secret-shaped.
If a tool filters output, inspect the same source through a narrower local path.
Keep the values out of commits, pull requests, issues, chat responses, and shared logs.

## Service layout

```text
<TAG>/
├── __init__.py
├── config.yaml
└── tests/
```

`__init__.py` is required.
`config.yaml` and `tests/` are added only when the service needs them.
The service folder and class names must match exactly.

## Modules shared between services

`tests/test_shared_module_loading.py` proves that a single-file module in the services directory root loads under Unshackle's real `load_service`, with the repository root absent from the starting search path.
`load_service` inserts the services directory into `sys.path` itself, so a top-level `import <module>` from a service resolves.

Constraints for any future shared module:

- Use a single `<name>.py` file.
  A directory containing `__init__.py` is also importable, but the Unshackle loader discovers every `*/__init__.py` as a service candidate.
  Directly loading another service does not import that candidate or record a load error; listing all services does, so shared packages remain unsupported without a core discovery change.
- Hot reload (`reload_services`) works per service tag.
  A change to the shared file reloads nothing, and a changed service re-imports against the old shared module until restart.
- The services directory is inserted ahead of the standard library and `site-packages`, so give the module a name neither uses.

`session_files.py` exposes `SessionStore` (the shared Session Store for path validation, re-entrant `.lock` coordination with bridge cancellation, atomic `0600` persistence, and unsaved in-memory fallback) and `ensure_user_present`.
`provider_http.py` exposes the shared URL-redacting transport and outage helpers (`request`, `poll_request`, `raise_if_outage`, `classify_error`, and `clone_session`) and the `ProviderRequestError` hierarchy (`ProviderUnavailableError` for retryable network/5xx outages, `ProviderTransportError` for fail-fast proxy, TLS, and malformed-URL faults).
`payloads.py` exposes the shared pure payload validator (`PayloadValidator`, `JsonObject`, `optional_string`, `optional_int`, `parse_secure_url`, `decode_jwt_claims`, `jwt_expiry`, and `service_default`) for JSON type guards, Unshackle's per-service `default_language`/`default_country` (read safely on runtimes that predate it), strict HTTPS/trusted-host URL validation (rejecting userinfo, whitespace, backslashes, control characters, and malformed ports without chaining raw URLs), and 3-segment JWT claim and `exp` decoding.
Provider-specific `4xx` rules, auth-denial semantics, pending poll payloads, title-URL path parsers, and one-off provider field rules remain inside each provider folder.
See `GLOSSARY.md` and `docs/adr/0001-keep-volatile-provider-protocols-out-of-root-modules.md` for what belongs in shared root modules versus provider folders.
`retry_log_filter.py` installs one process-wide filter that strips the query string from every URL urllib3 logs on a retry, so signed manifest and token URLs never reach the log.
Every service imports it, because a run that loads one service must be covered; importing it again installs nothing new.

## Session write failures

A failed session write warns and the run continues.
The renewed token is already in memory, so the run finishes with it.
Services that store through `SessionStore.write(...)` (with `strict=False`, the default) keep the state they failed to save in memory inside the store so a later refresh in the same run does not act on the file's older state; `SessionStore.read(from_disk=True)` bypasses that cache when checking for peer writes.
A write error before the file is replaced leaves the previous file; a write error after it (the directory sync) leaves the new one, and the store then reports success because the file holds the state.
Either way the next run renews the saved session or re-pairs, and Disney+ deletes the previous account's file when a fresh credential login cannot be saved, so a later unattended run cannot restore the wrong account; if that file cannot be deleted either, the login fails with an error naming the file instead of continuing.
`SessionStore.write(...)` logs `<TAG> session could not be stored; this run continues, and the next run renews the saved session or re-pairs: <error>` for an `OSError` only.
An unsafe session file (symlink, non-regular file, wrong owner, or group/world-accessible permissions) raises `UnsafeSessionFileError` on both reads and writes across every provider.
Services that tolerate corrupt JSON in an otherwise private `0600` file (`DSNP`, `NF`, `STAN`) opt in via `recover_corrupt=True`, which logs one warning naming only the file basename and returns `None`.
Binge's refresh path retries `SessionStore.write(..., strict=True)` and warns on failure, and Stan keeps its local hard-link no-clobber publish alongside `SessionStore` locking.
After an unsaved 7plus rotation, a rejected playback token goes to the cookie fallback, because the file holds only the spent predecessor.
The bootstrap command (`DSNP.bootstrap`), Netflix Android cache writes, and Stan's approved-activation flow pass `strict=True` (or fail closed) because their purpose is to leave a stored session.

## Development sequence

1. Confirm the provider issue and current provider contract.
2. Write the smallest synthetic test that proves the next service behaviour.
3. Implement against the installed Unshackle service contract.
4. Run focused tests and static import checks; use authorised local account material when live verification requires it.
5. Perform authorised live checks separately and report their exact boundary.

Install the Unshackle 7 test environment at the fork's latest `dev` commit and run the repository-wide suite:

```shell
uv sync --python 3.13 --group test --upgrade-package unshackle
uv run --group test pytest
```

`uv.lock` is not committed, so nothing pins the fork; without `--upgrade-package unshackle`, uv keeps the commit from your last sync.
Your local `uv.lock` names that commit: it is the hash after `#` in the `unshackle` source line.
For a focused provider run, pass its test directory, such as `uv run --group test pytest NF/tests`.

## Live download evidence

When reporting live readiness, keep these boundaries separate:

1. Title URL acceptance (show/series page vs episode/entity/browse URL).
2. Catalogue listing.
3. Track discovery.
4. Licence acquisition.
5. Complete download and resulting file.
6. Decryption for protected media.
7. Decode validation.
8. Observed playback when authorised.

Unshacklarr and Sonarr often store show or series pages.
If the adapter rejects that URL shape, record it as a title-acceptance gap before treating the run as an auth, DRM, or account failure.
Verification history and open follow-ups live in the service records [#185–#197](https://github.com/Artic0din/Molt/issues/185) and [#229](https://github.com/Artic0din/Molt/issues/229).
The authentication campaign is tracked in [#258](https://github.com/Artic0din/Molt/issues/258), and current running-system acceptance is tracked separately in [#257](https://github.com/Artic0din/Molt/issues/257).

## Service provenance

The archived `Artic0din/unshackled` repository is a behaviour reference only.
Prefer a maintained current source when one exists; otherwise the service was implemented fresh against the current provider contract.
Apply the [project non-goals](NON_GOALS.md) before porting capabilities from any reference adapter.
Do not use code from `Artic0din/unshackled` when a cleaner maintained source or a fresh implementation can replace it.

| Tag | Starting point |
| --- | --- |
| `AMZM` | [`n0stal6ic/AMZM`](https://github.com/n0stal6ic/unshackle-services/tree/main/AMZM) — implementation review required, not loaded |
| `ATVP` | [`ncxcy/ATVP`](https://github.com/ncxcy/Unshackle-Services/tree/main/ATVP) |
| `AUBC` | [Freevine ABC iview](https://github.com/stabbedbybrick/freevine/tree/main/services/abciview), [yt-dlp ABC](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/abc.py), [UniDL ABC iview](https://github.com/chis47747/unidl/tree/main/src/unidl/services/abciview) |
| `HMAX` | [`n0stal6ic/HMAX`](https://github.com/n0stal6ic/unshackle-services/tree/main/HMAX) |
| `NINE` | [yt-dlp 9Now extractor](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/ninenow.py) |
| `PLEX` | [`stabbedbybrick/PLEX`](https://git.gay/stabbedbybrick/unshackle-services/src/branch/master/PLEX) — reference only, source archived, not loaded |
| `PMTP` | Android-app implementation (community drop, hardened) |
| `SBS` | [StingoDL](https://github.com/stingodl/stingodl) |
| `SEVEN` | [yt-dlp SevenPlus](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/sevenplus.py) |
| `TUBI` | [`ncxcy/TUBI`](https://github.com/ncxcy/Unshackle-Services/tree/main/TUBI) — implementation review required, not loaded |
| `AMZN` / `BINGE` / `DSNP` / `HAYU` / `NF` / `STAN` / `TEN` | Fresh implementations against Unshackle 6 and the current provider protocol |
