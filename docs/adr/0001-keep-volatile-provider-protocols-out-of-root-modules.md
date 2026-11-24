---
status: accepted
---

# Keep volatile provider protocols out of root modules

Individual streaming providers in Molt can break weekly when upstream platforms change endpoints, status codes, pairing flows, or playback leases.
Unshackle's `reload_services` hot-reloads per provider folder only; changes to shared root `.py` modules do not hot-reload and affect every loaded provider at once.

We keep all upstream provider protocol logic—including pairing polling rules, provider-specific HTTP quirks, and playback concurrency leases—inside each provider's own folder.
Shared root modules hold only provider-agnostic, low-churn OS and Unshackle invariants (such as private session-file locking, retry-log query redaction, and pure payload/URL/JWT validation).

## Considered Options

- **Unify overlapping provider mechanics at repo root** (for example, a shared `stream_lease.py` for `STAN` and `BINGE`, or a shared `pairing.py` polling loop across 11 providers): rejected because weekly upstream changes in one provider would force edits to non-hot-reloading root files and risk regressing unrelated providers.
- **Keep volatile protocol logic per provider, share only stable invariants at root** (chosen): keeps weekly break-fixes isolated, fast, and hot-reloadable inside a single provider folder while still localizing cross-cutting safety invariants.

## Consequences

- `STAN/session.py` and `BINGE/lease.py` remain separate provider-local modules; bug fixes discovered in one are ported deliberately rather than coupled behind a shared root lease.
- Each provider's `pairing.py` owns its own provider-specific pending and denial status codes and response schemas, while generic HTTP transport redaction and transient outage handling (`408`/`425`/`429`/`5xx`, proxy, TLS) live in root `provider_http.py`, and RFC-level JSON type guards, strict HTTPS/trusted-host URL checks, and 3-segment JWT claim/`exp` parsing live in root `payloads.py`.
- Future architecture reviews should only propose root shared modules for provider-agnostic invariants whose change cadence is independent of upstream streaming platforms.
