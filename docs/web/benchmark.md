# Measure DownStream interactions

Use a clean feature branch on the same reference computer for both builds. Save results in a private directory outside the checkout. The runner creates files exclusively, so each attempt needs its own name. Rebuild after switching commits.

```sh
uv sync --locked --python 3.13 --group test --group dev
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend run build
uv run --group test playwright install chromium webkit
results=$(mktemp -d "$HOME/downstream-results.XXXXXXXX")
uv run --group test python tools/ci/benchmark_inventory.py > "$results/inventory.json"
uv run --group test python tools/ci/benchmark_frontend.py \
  --browser chromium --profile desktop --scale 1 --runs 30 \
  --state cold --only home movies devices --output "$results/start.json"
```

The inventory records source entry points, including conditional controls and tests. Every item starts unmeasured. A route timing does not establish timings for its dialogs, actions or errors.

## Choose the workload

| State | What one attempt does |
| --- | --- |
| `cold` | Open the destination in a fresh authenticated browser context. The fixture verification has already warmed the server. |
| `routes` | Change the URL hash from a populated library, return and repeat. This measures hash navigation separately from user input. |
| `library` | Click or tap Movies from TV, return to TV and revisit Movies. |
| `keyboard` | Use Enter for the same shelf sequence. |
| `workflows` | Switch grid and list, filter and clear, open sort and search, type a query and open the desktop command palette. |
| `api` | Warm each selected endpoint once and measure individual reads through receipt of its HTTP response body. Omit browser and profile. |

For cold and route runs, `--only` selects names from `tools/ci/benchmark_journeys.py`. Cold runs start a fresh browser context and retain each destination’s budget. Home has 300 ms, details have 100 ms and ordinary destinations have 50 ms. Revisits have 16 ms.

For API runs, `--only` selects unique keys from `READS` in `tools/ci/benchmark_backend.py`. The runner verifies the fixture before timing, then warms and measures only the selected reads in the requested order. Omit the option for a full sweep.

Run Chromium and WebKit separately with desktop (1280 × 800, DPR 1) and mobile (390 × 844, DPR 3, touch) profiles. Both use default motion and the Melbourne time zone. These are emulated viewports. Run one timing job at a time. Preserve machine load and network conditions with each result.

Scale 1 seeds 359 shows, 7,180 episodes, 1,101 movies, 65 synthetic device entries, 1,000 runs, 200 inbox items and two local images per title. Scale 3 triples each count. The isolated process disables outbound network connections and automatic jobs. Its upstream counters measure calls to fakes. Their elapsed times do not predict service or NAS latency.

## Compare matched runs

```sh
uv run --group test python tools/ci/benchmark_frontend.py \
  --state api --only movies counts --scale 3 --runs 30 --output "$results/api.json"
uv run python tools/ci/benchmark_scorecard.py \
  --before "$results"/before-*.json --after "$results/after.json"
```

Pass only matching workload files to the comparator. The runner fingerprints its own scripts and the built frontend, checks the checkout before and after collection and records host load. The comparator requires different application builds on the two sides. It rejects dirty checkouts, changes to the measurement scripts and inconsistent baseline bundles. Discard timings collected during competing host activity. Use five independent unchanged runs for each already-fast statistic. For a slow statistic, one unchanged run with at least 30 attempts suffices to establish its reference. The reference is their median. The noise band is their range with a 1 ms floor, extended to one measured frame for frame-quantized timestamps. Any increase within that band is inconclusive. A slow median or p95 must improve by at least 70% and meet its absolute budget. Every row needs at least 30 successful attempts. Investigate the maximum separately.

The observer checks populated content, visible image decoding and blocking motion. It brackets browser presentation between two animation frames. A threshold within that interval is inconclusive. DOM readiness and animation settlement have separate timings. Resource Timing can omit requests, especially open streams. Missing long-task or dropped-frame diagnostics remain unknown. The server probe records process CPU, block I/O, SQLite statement count and execute time, thread dispatch delay and JSON response construction. The report records the server process’s peak resident memory once per API run, including fixture setup. Unavailable load, memory and block counters are null. Execute time excludes later row iteration. HTTP time includes the measurement client's overhead.

A rejected, incomplete or interrupted run cannot establish improvement. The runner saves partial results when its browser worker times out. Inspect failed requests even if another source populated the screen. A successful collection exit alone does not mean the timings passed.

## Check network coverage

Read `incomplete_network_attempts` alongside each interaction's latency. The collection CLI sums the counters across included visits. A missing value makes that total unavailable. The scorecard also shows the distribution and unavailable count for each metric on each side. One incomplete visit on either side prevents a pass, even when the latency improves. Older reports lack the evidence to establish coverage.

- `requests` counts Playwright page requests, including uncertain starts. `untimed_requests` counts starts without a usable timestamp. The network and document clocks round independently, so `boundary_requests` counts every start up to 1 ms outside either end of the window. Either kind of uncertainty leaves the transfer total unknown, even when the entry counts agree.
- `completed_requests` counts observed finishes, including completed HTTP error responses. `transport_failures` counts failed transfers. `failed_requests` includes both kinds of error and counts each request once.
- `open_streams` counts established EventSource responses still open at observation. The observer never waits for them. Other unfinished work, including background artwork, counts as `pending_requests` and leaves coverage incomplete.
- `resource_entries` counts browser timing entries through frame confirmation, including navigation. `matched_entries` counts entries paired with completed requests by URL and multiplicity. The observer discards the URLs before returning a sample. A decoded image reused without a request or timing entry adds neither.
- `known_transfer_bytes` sums reported sizes, including estimated headers. `cached_entries` counts explicit browser cache reports. Missing sizes and unexplained zeros count as `unknown_transfer_entries`. Unsupported diagnostics are null. Only `transfer_bytes` represents a reconciled total for completed transfers. It excludes live streams.

### Service worker traffic

Use a dedicated browser context for each measured page. `worker_requests` counts requests that the browser reports only through the context and attributes to a service worker from the page's origin. The observer uses the same start window as page requests. It counts a request seen on the page only in the page counters. For example, Chromium reports the registration script through the context, while WebKit reports it on the page.

`failed_worker_requests` counts HTTP and transport errors once per worker request. A worker error makes collection exit with an error and fails the current comparison. An error in a baseline prevents a pass.

Page timing supplies no size for these extra requests. Any such request leaves `transfer_bytes` unknown, even when all page transfers match. The page subtotal remains in `known_transfer_bytes`. If several tabs share the worker's origin, the browser cannot identify which tab started the request. Both worker counts are then unknown. Missing counts in older reports also prevent a pass.

## Investigate an interrupted browser attempt

Use `attempt_start_ms` and `attempt_end_ms` to locate an attempt within the supervisor run. These offsets include driver overhead. Use `visible_ms` and `visible_upper_ms` to bound the wait for the first usable frame.

On a `TimeoutError`, check `triggered`, `dom_ready`, `visible_ready` and `settled_ready` when available. A `driver-timeout` or `driver-exit` can leave only the attempt boundaries and failure reason. A dependent action that never started has no sample.

Check `online_start`, `online_end`, `offline_events` and `online_events` together. The browser can reconnect before the screen becomes usable. These signals describe the browser's connection state. They cannot establish whether the server was reachable.

Full navigations use a temporary blank page in the same browser context to observe connection changes while one document replaces another. The runner brings the measured page to the front before navigation and closes the blank page at the end of the attempt. In-page actions use the measured document alone. Use an explicit `browser.new_context()` when calling the observer directly.

The CLI and scorecard count failures in excluded visits separately. `excluded_failed_requests` and `excluded_failed_worker_requests` count observed page and worker failures. `excluded_request_counts_missing` and `excluded_worker_request_counts_missing` count visits without the corresponding failure evidence.

If a visit reconnects and finishes, `requests` and `worker_requests` count only starts in the measured window. A visit without a completed window omits both counts. In either case, failure counts cover the entire observation, including failures before the trigger or after the measured frame. Pending requests can still fail after observation stops.

Keep outage and recovery probes separate. The comparator excludes disconnected attempts, connection changes and older browser samples without connection evidence. Collect both sides with the same observer.

## Production boundary

The runner starts an isolated server and accepts no production URL or login details. [#527](https://github.com/threadalus/DownStream/issues/527) tracks authenticated measurements, cold server trials on an isolated copy, fault cases and the full workflow matrix.

Keep all raw samples, cookies, traces and snapshots private. Share aggregate observations only.
