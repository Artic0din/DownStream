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

Use `--only` with cold or route runs to select names from `tools/ci/benchmark_journeys.py`. Omit it to attempt all destinations. Run Chromium and WebKit separately with desktop (1280 × 800, DPR 1) and mobile (390 × 844, DPR 3, touch) profiles. Both use default motion and the Melbourne time zone. These are emulated viewports. Run one timing job at a time. Preserve machine load and network conditions with each result.

Scale 1 seeds 359 shows, 7,180 episodes, 1,101 movies, 65 synthetic device entries, 1,000 runs, 200 inbox items and two local images per title. Scale 3 triples each count. The isolated process disables outbound network connections and automatic jobs. Its upstream counters measure calls to fakes. Their elapsed times do not predict service or NAS latency.

## Compare matched runs

```sh
uv run --group test python tools/ci/benchmark_frontend.py \
  --state api --scale 3 --runs 30 --output "$results/api.json"
uv run python tools/ci/benchmark_scorecard.py \
  --before "$results"/before-*.json --after "$results/after.json"
```

Pass only matching workload files to the comparator. The runner fingerprints its own scripts and the built frontend, checks the checkout before and after collection and records host load. The comparator rejects dirty checkouts, changes to the measurement scripts and inconsistent baseline bundles. Discard timings collected during competing host activity. Use five independent unchanged runs for already-fast statistics. The reference is their median. The noise band is their range with a 1 ms floor, extended to one measured frame for frame-quantized timestamps. Any increase within that band is inconclusive. A slow median or p95 must improve by at least 70% and meet its absolute budget. Every row needs at least 30 successful attempts. Investigate the maximum separately.

The observer checks populated content, visible image decoding and blocking motion. It brackets browser presentation between two animation frames. A threshold within that interval is inconclusive. DOM readiness and animation settlement have separate timings. Resource Timing can omit requests, especially open streams. Missing long-task or dropped-frame diagnostics remain unknown. The server probe records process CPU, peak resident memory, block I/O, SQLite statement count and execute time, thread dispatch delay and JSON response construction. Execute time excludes later row iteration. HTTP time includes the measurement client's overhead.

A rejected, incomplete or interrupted run cannot establish improvement. The runner saves partial results when its browser worker times out. Inspect failed requests even if another source populated the screen. A successful collection exit alone does not mean the timings passed.

## Production boundary

The offline runner accepts no production URL. The separate `benchmark_live.py --live-readonly` command takes the password on standard input from a secure source, signs in normally and permits only its explicit subset of GET requests. It checks activity before and after each read, disallows redirects and stops on unexpected or changed responses. Do not use this command to measure startup, simulate failures or restart production. It has no browser journeys or server instrumentation. Live application baselines, cold server trials on an isolated copy, fault cases and the full workflow matrix are tracked in [#527](https://github.com/threadalus/DownStream/issues/527).

Keep all raw samples, cookies, traces and snapshots private. Share aggregate observations only.
