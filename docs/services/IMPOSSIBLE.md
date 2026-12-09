# IMPOSSIBLE.md

Empirical log of ambitious tasks tried and blocked under real verification. Re-run entries as sessions, hardware, checks, or provider contracts change. Review/kill date for parked entries: `2027-01-05`.

---

## [2026-12-06] Stan UHD and HDR10/Dolby Vision live profile comparison (#609)

- **Status:** `OPEN`
- **Diagnosis:** `missing-check`
- **Goal:** Compare Stan's current 1080p SDR `/streams` request against 2160p SDR, HDR10, and Dolby Vision capability payloads on an entitled title (`Breaking Bad` Pilot, `id=333294`, `uhd: true`), confirm licence exchange and `ffprobe` stream metadata, and implement opt-in selection if supported.
- **Prompt used:**
  > Run read-only `/streams` profile comparisons (`1920x1080/sdr`, `3840x2160/sdr`, `3840x2160/hdr10`, `3840x2160/dolbyvision`) against the live NAS Stan session and verify Widevine licence exchange + `ffprobe` codec/HDR signalling before writing adapter code.
- **Context:** `Artic0din/DownStream` `origin/main` `d73143a`, live NAS `downstream` container (paired Stan session file), `downstream/services/STAN/__init__.py`.
- **Failing check:** `POST /concurrency/v1/streams` returned HTTP 403 `{"errors":[{"code":"Streamco.Concurrency.InvalidMPXToken"}]}` on every profile including baseline `1920x1080` `h264` `sdr` (while catalogue/search succeeded).
- **Next time, try:** Re-pair Stan once on the NAS (`stan.com.au/activate`) to refresh the paired session, then re-run the 4-profile comparison probe with immediate `StreamLease.close()` cleanup and `ffprobe` inspection.

---

## [2026-12-06] Netflix 2160p PlayReady hardware SL3000 licensing (#530 remainder)

- **Status:** `OPEN`
- **Diagnosis:** `missing-check`
- **Goal:** License and decrypt 2160p HEVC Netflix streams over PlayReady (1080p web HD was already restored in PR #548 using a genuine Windows SL2000 identity).
- **Prompt used:**
  > Verify live 2160p PlayReady licence acquisition and decryption on Netflix AU without relying on revoked public device certificates.
- **Context:** `Artic0din/DownStream` `origin/main` `d73143a`, `downstream/services/NF/__init__.py`, `docs/services/netflix-4k.md`.
- **Failing check:** Public/shared `.prd` certificates are capped at 540p + `playapi-1044`; genuine SL3000 hardware keys (Intel PAVP / TEE) are non-exportable and cannot be loaded as a local `.prd` file on the Linux NAS container.
- **Next time, try:** Stand up a small Windows remote-CDM licence-acquisition service on a PlayReady SL3000-capable PC (accepting PSSH, returning challenge/licence) and verify end-to-end 2160p download + `ffprobe`. Review/kill date: `2027-01-05`.

---

## [2026-12-06] Netflix TV device pairing (#266)

- **Status:** `OPEN`
- **Diagnosis:** `missing-check`
- **Goal:** Implement provider-supported Netflix TV device pairing persisted via the shared private-session helper.
- **Prompt used:**
  > Investigate and implement Netflix TV device pairing if a legitimate provider-issued TV identity is available.
- **Context:** `Artic0din/DownStream` `origin/main` `d73143a`, `downstream/services/NF/__init__.py` (`AUTH_METHODS = ("cookies", "credentials")`).
- **Failing check:** No legitimate Netflix-issued TV device identity / ESN provisioning path is available to this runtime; cookies + Android/MSL credentials remain the working two-method contract.
- **Next time, try:** Re-open only if a legitimate provider-issued TV identity becomes available, or close on `2027-01-05` and accept the two-method adapter.

---

## [2026-12-06] Apple TV+ QR device pairing (#254)

- **Status:** `OPEN`
- **Diagnosis:** `missing-check`
- **Goal:** Implement Apple TV+ QR device pairing on the Linux NAS runtime with cookies retained as fallback.
- **Prompt used:**
  > Implement Apple TV+ QR device pairing once a Fire TV Anisette v1.5 and SAP device proof exists on Linux.
- **Context:** `Artic0din/DownStream` `origin/main` `d73143a`, `downstream/services/ATVP/__init__.py` (`AUTH_METHODS = ("cookies",)`).
- **Failing check:** The Linux runtime has no reviewed Fire TV Anisette v1.5 + SAP device-proof implementation or compatible official client runtime to mint Apple QR pairing sessions.
- **Next time, try:** Re-test once a verified Linux-compatible Anisette v1.5 / SAP proof exists, or close on `2027-01-05` and keep the retry condition in #186.

---

## [2026-12-06] Netflix per-manifest playback-stop MSL events (#531 — watch item)

- **Status:** `OPEN`
- **Diagnosis:** `underspecified`
- **Goal:** Send Netflix `playapi/cadmium/event/1` playback-stop MSL events after manifest/licence acquisition if Netflix begins blocking downloads for simultaneous-stream limits.
- **Prompt used:**
  > Implement Netflix playback-stop events only once simultaneous-stream blocking is observed on DownStream runs.
- **Context:** `Artic0din/DownStream` `origin/main` `d73143a`, `downstream/services/NF/__init__.py`.
- **Failing check:** Trigger condition has not occurred (zero simultaneous-stream refusals observed on DownStream Netflix runs); implementing preemptively adds unverified MSL event traffic with no observed user benefit.
- **Next time, try:** Keep parked until a real DownStream run hits a Netflix simultaneous-stream limit; close on `2027-01-05` if still untriggered.
