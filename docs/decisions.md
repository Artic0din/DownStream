# Architecture Decisions

## ADR-001: Select Pure Python 3.13 Runtime for DownStream

- **Status:** Accepted (Phase 3 runtime spike, [`#4`](https://github.com/Artic0din/DownStream/issues/4))
- **Date:** 2026-11-20
- **Decision:** Build DownStream on **Pure Python 3.13** (`uv`, `asyncio`, `ruamel.yaml`, `pytest`), delegating CPU-intensive media decryption and muxing to the existing native binaries (`ffmpeg`, `mkvtoolnix`, `shaka-packager` 2.6.1, Bento4 `mp4decrypt`, `dovi_tool`, `hdr10plus_tool`).
- **Eliminated alternatives:** All-Rust (eliminated early) and Rust + embedded Python via `pyo3` (evaluated via bounded prototype and rejected).

---

## 1. Context and evaluation criteria

Phase 2 ([`#3`](https://github.com/Artic0din/DownStream/issues/3), [`docs/feature-inventory.md`](feature-inventory.md)) finalized **103/103** scope decisions (`82 keep`, `6 later`, `15 drop`), retaining:

- All **14 Molt adapters** (`34` Python source files, `17,402` lines excluding tests at `Artic0din/Molt@1ea11d653650e0713bf8e1ab0ea5d88b5abf14b0`), which import `unshackle.core.*` (`Click`, `Service`, `HLS`/`DASH`, `Widevine`/`PlayReady`, `Tracks`, `Chapters`, `AuthenticationObservation`, `requests`/`rnet`).
- **Importable, same-PID hot-reloadable adapters** (`ADPT-01`, `ADPT-02`, `#12`).
- **GUI-first, file-backed configuration** with comment- and key-order-preserving YAML round-trips (`CORE-02`, `#6`).
- **One private Docker image** targeting the verified NAS architecture (`CORE-01`, `#5`).

Three runtime options were tested against real code (`Artic0din/unshackle@fad202327ab137f3f8c637fe946369f9030bb5b1`, `Artic0din/Molt@1ea11d653650e0713bf8e1ab0ea5d88b5abf14b0`) on Apple Silicon macOS (`CPython 3.13.14` via `uv 0.13.6`, `rustc 1.95.0`, `cargo 1.95.0`).

---

## 2. Empirical experiment matrix

| Check | Option A: All-Rust | Option B: Pure Python 3.13 (`uv` + `ruamel.yaml`) | Option C: Rust 1.95 + embedded Python (`pyo3 0.23.5`) |
| --- | --- | --- | --- |
| **Unmodified Molt adapter load + sign-in/licence callbacks (synthetic)** | **FAIL** — Cannot load 17,402 lines of external Python adapters without rewriting all 14 services and abandoning unmodified reuse | **PASS** — Loaded unmodified `Molt/AUBC` (`518.79 ms` cold) + `Molt/SEVEN`; exercised `authenticate()` → `wait_for_approval` + `AuthenticationObservation` (`ready` → `authenticated`) + `0600` session file + `SEVEN.get_widevine_license` (`19 B` synthetic response in `test_runtime_spike.py`) | **PASS with friction** — Loaded unmodified `Molt/AUBC` (`469.7 ms`) + `Molt/SEVEN` via embedded CPython (`23.8 ms` init); Rust `#[pyfunction]` callback crossed GIL (`RUST_HOST_SAW:...`). Required explicit `DYLD_LIBRARY_PATH` / `libpython3.13` dynamic linking and explicit `site.addsitedir(...)` because `pyo3` `auto-initialize` skipped `.venv` `.pth` editable installs (`ModuleNotFoundError: No module named 'unshackle'` on first run) |
| **Live read-only adapter check (`AUBC` *Bluey* `CH1702Q005S00`)** | **FAIL** (eliminated) | **PASS (live)** — `982.6 ms` read-only `get_titles()` + `get_tracks()`: title `"The Magic Xylophone"`, `7` video tracks, `2` audio tracks, `1` WebVTT subtitle track (zero media downloaded, zero credentials) | Not re-run separately because embedded CPython executes the identical Pure Python adapter load path |
| **Same-PID hot reload (`__init__.py` + submodule `pairing.py`, same-second edit)** | **FAIL** — Compiled Rust cannot hot-reload external Python modules | **PASS** — `5.03 ms` reload inside same PID (`16762`), updating both `__init__.py` and `pairing.py` (`["v1-init", "v1-pairing"]` → `["v2-init", "v2-pairing"]`) after evicting `sys.modules` and clearing adapter `__pycache__` | **PASS (via Python)** — `8.31 ms` inner reload (`31.27 ms` across FFI, same Rust PID `17061`), still executing 100% inside the single embedded CPython interpreter and requiring the exact same `sys.modules` + `__pycache__` eviction |
| **Representative `unshackle.yaml` round-trip (comments, key order, quotes, invalid input)** | **FAIL** — `serde_yml 0.0.12` **stripped 100% of header and inline comments** (`rust_serde_yml_preserves_comments: false`, emitting `tag: DSGRP\ndl:\n  workers: 8\n`) | **PASS** — `ruamel.yaml 0.18.17` (`4.06 ms`), preserved all header/section/inline comments, exact key order, and quoted `"no"` language string; invalid schema (`ValueError`) and invalid syntax (`YAMLError`) failed visibly with atomic preservation | **FAIL natively / PASS only by calling Python `ruamel.yaml` over FFI** (`4.74 ms`), proving Rust still delegates config editing to Python |
| **Build & runtime footprint** | Eliminated | `uv` resolved 84 packages in `1.82 s` (install `127 ms`), venv size `214 MB` (includes `unshackle`, `pywidevine`, `pyplayready`, `cryptography`, `lxml`, `wasmtime`, `aiohttp`, `ruamel.yaml`) | Ships the **exact same `214 MB` Python venv**, **plus** `9.36 s` cold Rust release compile (`cargo build --release`), **plus** `852 KB` binary dynamically coupled to `libpython3.13` |

### Fixture vs live evidence boundary

- **Synthetic / deterministic fixture evidence:** `AUBC` device-pairing callback (`READY` → `AUTHENTICATED`, `0600` session file), `SEVEN` Widevine licence callback (`19 B` synthetic licence in `test_runtime_spike.py`), same-PID hot reload on both a synthetic adapter package and a temp copy of `Molt/AUBC`, `ruamel.yaml` round-trip & invalid-input checks, and the Rust + `pyo3` + `serde_yml` scratch prototype.
- **Live provider evidence (reported separately):** Unmodified `Molt/AUBC` read-only `get_titles()` + `get_tracks()` against ABC iview *Bluey* `S01E01` (`CH1702Q005S00`) on 2026-11-20 (`982.6 ms`, `7` video, `2` audio, `1` WebVTT caption track).

---

## 3. Key technical findings from the spike

1. **CPython 1-second `.pyc` cache trap on hot reload (critical finding for `#12`):**
   An initial hot-reload run edited `__init__.py` and `pairing.py` with same-byte-length strings (`"v1-init"` → `"v2-init"`) within the same 1-second timestamp tick.
   Evicting `sys.modules` and calling `importlib.invalidate_caches()` alone **reloaded stale `.pyc` bytecode** because CPython's default timestamp `.pyc` header compares 1-second `mtime` and file size.
   Clearing the adapter package's `__pycache__` directory during hot reload eliminated the bug deterministically (`5.03 ms`).
2. **Rust + `pyo3` adds dual-runtime overhead without removing Python:**
   Because all 14 retained Molt adapters, `pywidevine`/`pyplayready`, adapter hot reload, and comment-preserving YAML (`ruamel.yaml`) all require CPython 3.13 anyway, wrapping them in a Rust `pyo3` binary ships the full `214 MB` Python runtime plus a Rust compiler stage, `libpython` dynamic-link/venv activation fragility, and GIL contention between Tokio async tasks and Python callbacks — for zero meaningful runtime or image-size win.
3. **Reusable code vs bounded experiment:**
   The bounded Rust + `pyo3` crate was built and measured in a local scratch directory and is **not** committed to this repository (avoiding a second runtime).
   Reusable Pure Python spike helpers and automated `pytest` tests live in [`tests/spike/spike_helpers.py`](../tests/spike/spike_helpers.py) and [`tests/spike/test_runtime_spike.py`](../tests/spike/test_runtime_spike.py).

---

## 4. Limitations and mitigations

- **GIL & synchronous adapter I/O:** Molt adapters execute synchronous HTTP (`requests`/`rnet`) and blocking pairing waits.
  *Mitigation (`#5`, `#8`, `#11`):* Run adapter operations in isolated worker threads or subprocesses behind DownStream's `asyncio` API so SSE streams, health checks, and `*arr` routes never block.
- **In-flight job safety during hot reload:** Evicting `sys.modules` while another job actively imports submodules from the same adapter can race.
  *Mitigation (`#12`):* Gate adapter reload between jobs per service tag (or run each download job in a short-lived worker process) so active jobs finish on their loaded revision and the next job loads the updated code cleanly.
- **Idle memory vs bare Rust:** A single Python 3.13 process uses more idle RAM than a standalone Rust binary, though consolidating `Unshacklarr` and `unshackle serve` into one Python container already eliminates a full second Python interpreter.
- **Docker image build observation limit:** `docker` is not installed on the local macOS development workstation (containers run on the Synology NAS via Dockhand); footprint measurements above reflect the local `214 MB` Python 3.13 venv and `852 KB` Rust binary rather than a local `docker build`. Full container build verification for the target NAS architecture is covered in Phase 4 ([`#5`](https://github.com/Artic0din/DownStream/issues/5)).

---

## 5. Downstream issue scope updates

Reconcile the following implementation issues with ADR-001:

- **[`#5`](https://github.com/Artic0din/DownStream/issues/5) (Docker spine & API):** Python 3.13 + `uv` single-container Docker image for the verified NAS target architecture with `asyncio` HTTP server and native media tools (`ffmpeg`, `mkvtoolnix`, `shaka-packager` 2.6.1, Bento4 `mp4decrypt`, `dovi_tool`, `hdr10plus_tool`); no Rust build stage.
- **[`#6`](https://github.com/Artic0din/DownStream/issues/6) (Config store):** Build on `ruamel.yaml` (`typ="rt"`, `preserve_quotes=True`) with atomic temp-file replacement and typed schema validation, preserving comments, key order, and quoted language tags (`"no"` / `"yes"`).
- **[`#8`](https://github.com/Artic0din/DownStream/issues/8) (First adapter `AUBC`):** Load unmodified Python Molt adapters directly in Python 3.13 worker contexts without an FFI bridge.
- **[`#12`](https://github.com/Artic0din/DownStream/issues/12) (Hot reload):** Evict `<tag>` and `<tag>.*` (plus any edited shared helper modules under the services root, such as `session_files` or `retry_log_filter`) from `sys.modules`, clear adapter `__pycache__` to avoid CPython's 1-second `.pyc` cache trap, and fence reloads so in-flight jobs complete cleanly while the next job picks up edited modules.
