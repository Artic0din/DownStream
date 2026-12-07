<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="DownStream — Missing episodes in Sonarr v5, fetched by Unshackle at release time and imported">
</p>

<p align="center">
  <img alt="Version 1.6.0" src="https://img.shields.io/badge/version-1.6.0-f4f5f6?style=flat-square&labelColor=151619">
  <img alt="License GPL-3.0" src="https://img.shields.io/badge/license-GPL--3.0-2c7a52?style=flat-square&labelColor=151619">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-2c2c32?style=flat-square&labelColor=151619">
  <img alt="Sonarr v5" src="https://img.shields.io/badge/sonarr-v5-2c2c32?style=flat-square&labelColor=151619">
  <img alt="Unshackle 5.4, 6, and 7" src="https://img.shields.io/badge/unshackle-5.4%20%7C%206%20%7C%207-2c2c32?style=flat-square&labelColor=151619">
  <img alt="Light and dark UI" src="https://img.shields.io/badge/UI-light%20%26%20dark-2c2c32?style=flat-square&labelColor=151619">
</p>

<p align="center">
  <a href="https://unshacklarr.ownzzzz.workers.dev"><strong>Live demo</strong></a> ·
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#features">Features</a> ·
  <a href="#tour">Tour</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#api">API</a> ·
  <a href="#security">Security</a> ·
  <a href="https://discord.gg/5HmNgaGASy">Discord</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

DownStream connects **Sonarr v5** and **[Unshackle](https://github.com/unshackle-dl/unshackle)**. Pick a streaming service for a series once, and every aired episode Sonarr is missing gets downloaded at release time, tidied, and imported into your library automatically.

> [!TIP]
> **Prefer to click around first?** Try the **[interactive live demo](https://unshacklarr.ownzzzz.workers.dev)** with sample data (no Sonarr or Unshackle required). The screenshots below show the new `:beta` Shelf interface.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/screens/series-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/screens/series-light.webp">
    <img src="./assets/readme/screens/series-dark.webp" width="900" alt="DownStream Series view showing the live download stage card and managed Sonarr series mapped to streaming services">
  </picture>
  <br>
  <sub><strong>Series:</strong> live download stage card and your Sonarr library shelf in light and dark mode, each series mapped to its streaming service.</sub>
</p>

## How it works

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="Four-step automation loop: Sonarr v5 reports missing aired episodes, DownStream schedules capture with quality ladders and season maps, unshackle serve fetches and muxes tracks, and DownStream joins parts, renames files, and verifies Sonarr import through the shared downloads folder">
</p>

1. **Watches Sonarr v5** for episodes that have aired and are still missing across one or more Sonarr instances.
2. **Triggers `unshackle serve`** at the series' release time (retrying every 30 s for 10 minutes), or on the next scheduled sync for up to 14 days after airing.
3. **Tidies the output** — joins split parts back together (or keeps them separate when Sonarr expects parts) and renames files to match Sonarr's series and numbering.
4. **Hands files to Sonarr** for import, verifies the import succeeded, and protects existing library files from downgrades.

## Features

<table>
  <tr>
    <td width="50%" valign="top"><strong>Release-time capture</strong><br>Runs at each series' release time in your time zone, retrying every 30 s for 10 minutes, then falling back to regular sync for 14 days.</td>
    <td width="50%" valign="top"><strong>Quality ladders &amp; no downgrades</strong><br>Matches ordered codec, dynamic range, resolution, and language steps against real tracks before downloading; never downgrades an existing Sonarr file unless asked.</td>
  </tr>
  <tr>
    <td valign="top"><strong>Numbering maps &amp; split parts</strong><br>Handles season remaps, episode/season offsets, and per-episode exceptions; joins multi-part files and never imports a half-complete multi-part episode.</td>
    <td valign="top"><strong>Service catalogue inspection</strong><br>Lists what a streaming service has without downloading anything, matching by title when the service numbers episodes differently.</td>
  </tr>
  <tr>
    <td valign="top"><strong>Multi-Sonarr &amp; multi-Unshackle</strong><br>Run 4K and 1080p Sonarr libraries side by side, each with its own quality ladder, and route services across multiple <code>unshackle serve</code> instances.</td>
    <td valign="top"><strong>Services, cookies &amp; devices</strong><br>Dedicated Services and Devices screens track sign-ins, interactive prompts, cookie expiry, and Widevine (<code>.wvd</code>) / PlayReady (<code>.prd</code>) assignments per service.</td>
  </tr>
  <tr>
    <td valign="top"><strong>Resumable jobs &amp; resilient proxies</strong><br>Queue a full series in one steerable job that survives restarts, retries failed episodes first, rotates failing proxy servers, and sticks to the working NordVPN node.</td>
    <td valign="top"><strong>Adaptive Shelf UI &amp; alerts</strong><br>Light and dark monochrome interface with desktop sidebar, mobile pill tab bar, keyboard and screen-reader support, plus quiet-hours alerts via Discord, Telegram, ntfy, Pushover, email, and <a href="https://github.com/caronc/apprise#supported-notifications">100+ Apprise targets</a>.</td>
  </tr>
</table>

## Tour

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="./assets/readme/screens/detail-dark.webp" alt="DownStream Series detail screen showing the stage header, missing episodes with live download progress, next airing, and streaming service check"><br>
      <strong>Series detail:</strong> missing episodes with live progress, next airing time, service link check, and one-tap episode picker.
    </td>
    <td width="50%" valign="top">
      <img src="./assets/readme/screens/schedule-dark.webp" alt="DownStream Schedule screen showing the Up Next stage card, episodes grouped by day, and the Next Sync late-episodes list"><br>
      <strong>Schedule:</strong> upcoming episodes by day, Up Next stage card, and late episodes surfaced under Next Sync.
    </td>
  </tr>
  <tr>
    <td valign="top">
      <img src="./assets/readme/screens/downloads-dark.webp" alt="DownStream Downloads screen showing live track progress, Waiting to Import controls, and History with import status and retry buttons"><br>
      <strong>Downloads:</strong> live track progress, interactive sign-in prompts, Waiting to Import actions, History with retry, plus Catch-Up, Upgrades, Languages, and Stats.
    </td>
    <td valign="top" align="center">
      <img src="./assets/readme/screens/mobile-series-dark.webp" width="31%" alt="DownStream Series screen on mobile with the floating 5-tab pill bar">
      <img src="./assets/readme/screens/mobile-schedule-dark.webp" width="31%" alt="DownStream Schedule screen on mobile">
      <img src="./assets/readme/screens/mobile-downloads-dark.webp" width="31%" alt="DownStream Downloads screen on mobile"><br>
      <strong>On a phone:</strong> responsive mobile layout with a floating 5-tab pill bar, bottom sheets, and live progress.
    </td>
  </tr>
</table>

## Quick start

**Requirements:**
- **Unshackle** 5.4.0+ (including 6 and 7) with your services, cookies, and CDMs configured
- **Sonarr v5**
- **MKVToolNix** (`mkvmerge`, `mkvpropedit`) — bundled in the Docker image

### With Docker (recommended)

Docker pulls DownStream's prebuilt image and builds a companion `unshackle serve` container from source once (x86-64 host). While the Shelf UI lives on `feat/beta-ui-rebuild`, switch the `downstream` image tag in `docker-compose.yml` to `:beta` (`ghcr.io/artic0din/unshacklarr:beta`).

1. **Fetch the compose and environment files, and switch `downstream` to `:beta`:**

   ```bash
   mkdir unshacklarr && cd unshacklarr
   curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/Artic0din/Unshacklarr/feat/beta-ui-rebuild/docker-compose.example.yml
   curl -fsSLo .env https://raw.githubusercontent.com/Artic0din/Unshacklarr/feat/beta-ui-rebuild/.env.example
   sed -i.bak 's|unshacklarr:latest|unshacklarr:beta|' docker-compose.yml && rm docker-compose.yml.bak
   ```

2. **Fill in `.env`:**

   | Variable | Value |
   |---|---|
   | `PUID`, `PGID` | User and group Sonarr runs as, so it can move imported files. |
   | `TZ` | Your time zone (e.g. `Australia/Melbourne`) used for release times. |
   | `DOWNLOADS_DIR` | Host folder for downloads, also mounted by Sonarr's container. |
   | `SONARR_DOWNLOADS` | That same folder as Sonarr sees it inside its container. |
   | `UNSHACKLE_API_KEY` | Random secret (`openssl rand -hex 32`), matched in `unshackle.yaml` below. |
   | `SONARR_URL` | Address DownStream's container can reach Sonarr on (see step 5). |

3. **Provide your Unshackle config:** place `unshackle.yaml`, `Cookies/`, `WVDs/`, and `PRDs/` in `./unshackle`, and your services in `./services` (Unshackle ships only `EXAMPLE`). In `unshackle.yaml`, set the API key and container paths:

   ```yaml
   serve:
     api_secret: the-UNSHACKLE_API_KEY-of-.env
   directories:
     cookies: /config/unshackle/Cookies
     wvds: /config/unshackle/WVDs
     prds: /config/unshackle/PRDs
     cache: /data/cache
     temp: /data/temp
     logs: /data/logs
   ```

4. **Create mounted directories** so Docker does not create them as root:

   ```bash
   mkdir -p data unshackle-data/temp "$(grep ^DOWNLOADS_DIR= .env | cut -d= -f2)"
   ```

5. **Connect to Sonarr:** if Sonarr runs in another Compose project, uncomment `networks:` in `docker-compose.yml` with its network name (`docker network ls`). Otherwise set `SONARR_URL` to a container-reachable address like `http://<host-ip>:8989` (not `localhost`).

6. **Start and complete setup** (the first run builds Unshackle's image in a few minutes), read the one-time setup code from the logs, and open `http://<server>:8788`:

   ```bash
   docker compose up -d
   docker logs downstream
   ```

   Enter your password, Sonarr URL and API key (Sonarr › Settings › General), and [the downloads folder as Sonarr sees it](#downloads-folder), then open **Series** and assign a service to each show.

### On the host where Unshackle already runs

```bash
uv tool install git+https://github.com/Artic0din/Unshacklarr.git@feat/beta-ui-rebuild
# or: pipx install git+https://github.com/Artic0din/Unshacklarr.git@feat/beta-ui-rebuild
downstream
```

Open `http://localhost:8788`, enter the setup code printed at startup, and pick **Local**. DownStream starts `unshackle serve` automatically using your existing `unshackle.yaml` and stops it on exit.

> [!TIP]
> If `unshackle` is not on your `PATH` (for example, a git clone using `uv run`), enter its full path in **Command** under **Unshackle** (during setup or in **Settings**), such as `/home/you/unshackle/.venv/bin/unshackle` (do not use `~`).

<details>
<summary><strong>Unshackle 6 &amp; 7 permissions, proxy keys, and remote servers</strong></summary>

- **Interactive prompts & `--remote`:** answering service prompts (e.g. email verification codes) in **Downloads** requires Unshackle 6.0+; downloading via `--remote` and answering remote login prompts require Unshackle 7.
- **Dashboard key (Unshackle 6.0.1+):** setting `serve: dashboard: key:` in `unshackle.yaml` (any long random string) unlocks logs, tools/upkeep, and (in Local mode) graceful restart under **Settings › Unshackle › Tools and Log**.
- **Unshackle 6 API key proxy permissions:** in Local mode, DownStream's key is allowed automatically. With Docker or a remote server, **Services** shows a banner offering to allow it on the first refusal. To configure it manually (note that listing a key under `serve: users:` drops implicit admin rights, so include every flag below, then restart Unshackle; 5.4 reads `server_cdm` and device lists and ignores the rest):

```yaml
serve:
  users:
    <your UNSHACKLE_API_KEY>:
      devices: [<your .wvd names>]
      playready_devices: [<your .prd names>]
      username: api_user
      admin: true
      server_cdm: true
      server_vault: true
      server_accounts: true
      server_proxy: true
```

</details>

<details>
<summary><strong>Updating, Synology NAS, Unshackle forks, and existing remote <code>serve</code></strong></summary>

- **Updating DownStream without interrupting active downloads:**
  ```bash
  docker compose pull downstream && docker compose up -d --no-deps downstream
  ```
  Omitting `--no-deps` can recreate `unshackle`, cutting active downloads. Update Unshackle when idle with `docker compose build --pull unshackle && docker compose up -d`.
- **Synology NAS:** DSM marks containers stopped on shutdown, so use `restart: always` instead of `restart: unless-stopped`. On lower-powered NAS units, set `downloads_at_once: 1` under `settings:` in `config.yaml` to avoid saturating disks.
- **Using an Unshackle fork:**
  ```bash
  docker compose build --build-arg UNSHACKLE_REPO=<git-url> --build-arg UNSHACKLE_COMMIT=<commit-sha> unshackle
  docker compose up -d
  ```
- **Using an existing `unshackle serve`:** remove the `unshackle` service and `depends_on: [unshackle]` from `docker-compose.yml`, then pick **Remote** during setup with its URL and API key.

</details>

## Configuration

Everything is managed in the web UI; these concepts matter before you start.

<a id="downloads-folder"></a>

### The downloads folder

Each episode downloads into `unshackle-<tvdb id>-S01E02` inside a shared downloads folder accessed by DownStream (join and rename), Unshackle (write), and Sonarr (import). Map each program's view of that folder when paths differ:

| Setting | Path as seen by | Default if empty |
|---|---|---|
| **Downloads Folder** (Settings › DownStream) | DownStream | `downloads` inside DownStream's data folder |
| **Downloads Folder** (Settings › Unshackle, Remote only) | `unshackle serve` | Same path as DownStream |
| **Downloads Folder** (Settings › Sonarr) | Sonarr | Same path as DownStream |

In `docker-compose.example.yml`, both containers mount `DOWNLOADS_DIR` at `/downloads`. If Sonarr mounts its parent directory at `/downloads`, set `SONARR_DOWNLOADS` to `/downloads/unshacklarr`.

> [!NOTE]
> A folder left behind means an episode is waiting for Sonarr and will not be re-downloaded. If Sonarr keeps its existing file (because the download was not an upgrade), DownStream warns you and holds the folder in **Downloads › Waiting to Import** to import manually or delete; waiting folders auto-delete after 14 days (`0` keeps them indefinitely).

### Download options & quality ladders

Options use standard Unshackle flags (`--quality 1080`, `--a-lang fr`) and cascade across three levels — **global defaults → per service → per series** — each overriding the previous level. Unshackle 6+ flags (`--cdm`, `--proxy-download`, `--forced-subs-only`, `--require-audio`, etc.) are labeled clearly since older versions ignore them silently.

**Quality ladders** (**Settings › Quality**) evaluate an ordered list of codec, dynamic range, and 16:9 height rules against an episode's actual tracks right before download. The first matching step wins; if no step matches, the episode fails rather than downloading outside your ladder. Three presets ship built in (`1080p`, `4K, then 1080p`, `Archival`), and ladders can also carry default audio/subtitle language priority lists in `config.yaml` (e.g. `en-AU`, then `en`).

### Services, devices & data locations

**Services** and **Services › Devices** manage Unshackle's cookie files, Widevine (`.wvd`) and PlayReady (`.prd`) devices, and per-service `cdm:` entries directly in `unshackle.yaml` (Unshackle reloads them on every download):
- **Local host:** DownStream queries Unshackle for their paths automatically.
- **Docker:** mount Unshackle's config directory in both containers and set `UNSHACKLE_CONFIG_DIR` (preconfigured in `docker-compose.example.yml`).
- **Remote host without a shared mount:** that server manages its own files.
- **Per-series/service `--cdm` override (Unshackle 6+):** requires `serve: { cdm_overrides: true }` (or a list of allowed devices) in `unshackle.yaml`.

| Platform | Settings, history, and caches |
|---|---|
| Linux | `~/.config/downstream` |
| macOS | `~/Library/Application Support/DownStream` |
| Windows | `%APPDATA%\DownStream` |
| Docker | `/data` (`./data` beside `docker-compose.yml`) |

Override with `DOWNSTREAM_DATA`, `HOST`, and `PORT` (default `8788`).

<details>
<summary><strong>Advanced workflows: multi-Sonarr, multiple Unshackle servers, Catch-Up, Upgrades, optional automations, backups &amp; pre-rename migration</strong></summary>

- **Download only** (`config.yaml` or classic UI): downloads, checks, and renames the episode, then holds it indefinitely in **Downloads › Waiting to Import** for manual import.
- **Multiple Unshackle servers** (`config.yaml` or classic UI): add extra `unshackle serve` nodes (e.g. behind a VPN) with their own URL, API key, and downloads path, then route services per server. Each server is health-checked independently.
- **Multiple Sonarr instances** (`config.yaml` or classic UI): attach additional Sonarr libraries (e.g. 4K alongside 1080p) with distinct quality ladders and post-download rules. Managed series matching by TVDB ID download into instance-scoped folders (`unshackle-sonarr-2-<tvdb>-SxxEyy`) and import into each library.
- **Upgrades** (**Downloads › Upgrades**): checks on-disk episodes weekly against your quality ladder (caching answers for 30 days) and replaces them only when you approve them.
- **Catch-Up** (**Downloads › Catch-Up**): lists older missing aired episodes (7, 30, 90 days, or all) for your main Sonarr so you can queue one or all without duplicate submissions.
- **Muxing progress** (**Downloads**): tracks decrypt/mux progress live when DownStream can read Unshackle's `directories: temp` folder (mounted read-only via `UNSHACKLE_TEMP_DIR` in Docker); otherwise displays elapsed time.
- **Optional automations (off by default):**
  - **Add audio track** (**Settings › Audio** / **Downloads › Languages**): downloads only a newly available preferred audio track and muxes it into the existing library file for Sonarr to re-import (requires mapped library paths).
  - **Fallback service** (series setup / `config.yaml`): tries a secondary service when the primary lacks the episode or preferred language (supports per-fallback `season_map` and `episode_offset` under `fallback:` in `config.yaml`).
  - **Auto release times** (`config.yaml`): learns a series' release time once 3 episodes land at the same time without overwriting manual times.
  - **Download window** (`config.yaml`): restricts automatic downloads (and optionally release-time triggers) to a time range that can cross midnight; manual downloads run anytime.
- **Backups** (**Settings › Backup › Automatic Backups**): exports every setting except your password (keep the file private — it contains API keys), supports scheduled backups to `<data>/backups`, **WebDAV**, or **S3**, and restores directly during initial setup.
- **Installed before the rename from Unshacklarr?** Existing `unshacklarr` data folders, `UNSHACKLARR_DATA`/`UNSHACKLARR_BUILD`, the `unshacklarr` CLI, and the `unshacklarr` Docker image continue to work (`DOWNSTREAM_*` wins if both are set). To switch container names cleanly: run `docker compose down`, rename the service and `container_name` to `downstream` while keeping `name: unshacklarr` (to preserve named volumes), then run `docker compose up -d`.

</details>

## Reverse proxy

> [!WARNING]
> **Never expose port 8788 directly to the internet.** DownStream holds API keys for Sonarr and Unshackle plus access to cookies and CDM devices. Keep it on your private network and reach it externally only through a reverse proxy, VPN, or firewall.

| Access method | What it provides |
|---|---|
| **Reverse proxy** (Nginx Proxy Manager, Caddy, Traefik) | HTTPS and an outer lock before the page (access list, basic auth, or Authelia/Authentik). |
| **VPN** (WireGuard, Tailscale) | Private access from your own devices without public exposure. |
| **Firewall** | Port `8788` reachable on LAN only, never port-forwarded by your router. |

When running behind a reverse proxy:
- **Bind locally:** map `127.0.0.1:8788:8788` on the same host, or omit `ports:` when sharing a Docker network with the proxy.
- **Forward client IP and scheme:** send `X-Real-IP` (for per-IP login rate limiting) and `X-Forwarded-Proto` (so session cookies are `Secure` over HTTPS). Nginx Proxy Manager sends both by default.
- **Trust the proxy's address:** list the proxy's IP (e.g. its fixed container IP `172.18.0.5`) in `proxy_auth_from` (`config.yaml`; also editable in the classic UI), even without proxy SSO. `X-Real-IP` is only trusted from listed addresses; until listed, all proxied clients share one 5-attempt / 5-minute login limit. Only list a subnet if nothing else shares it.
- **Allow WebSockets and streaming:** required for live download updates and run logs (enable *Websockets Support* in Nginx Proxy Manager).
- **Preserve the original `Host` header:** live terminal WebSockets reject requests whose `Origin` host does not match `Host`. Nginx Proxy Manager, Caddy, and Traefik preserve it; plain Nginx needs `proxy_set_header Host $http_host;` (not `$host`, which strips non-standard ports).
- **Optional proxy SSO:** pass an identity header such as `Remote-User` from Authelia or Authentik (trusted only from listed proxy IPs); sensitive changes still require your password.

## API

Automate DownStream from scripts, Home Assistant, or iOS Shortcuts using an API key created in **Settings**:

```bash
curl -H "X-Api-Key: <your key>" http://localhost:8788/api/v1/status
```

Full endpoint and response reference: **[docs/API.md](docs/API.md)**.

## Security

> [!NOTE]
> DownStream was built with an AI coding assistant — inspect rather than assume trust. Below is the threat model, what enforces it, how it was audited, and where its boundaries lie.

DownStream is a **single-user self-hosted tool**. Anyone with its password controls your connected Sonarr and Unshackle instances, cookies, and CDM devices, so the web boundary is locked down tightly. In Local mode, `unshackle serve` binds to `127.0.0.1` only with a fresh ephemeral API key on every start.

<details>
<summary><strong>Security controls &amp; audit summary</strong></summary>

| Threat | Mitigation |
|---|---|
| **Unauthorized access** | Password hashed with `scrypt` (constant-time compare); 5 failed tries per IP (per `/64` for IPv6) every 5 minutes, counted before verification (no global cap that could lock out the owner); first run requires a setup code printed to server logs. |
| **Session theft or forgery** | HMAC-SHA256 signed cookies (`HttpOnly`, `SameSite=Strict`, `Secure` over HTTPS, 30-day expiry) with server-side logout; password changes or "log out other devices" revoke all other sessions and Web Push subscriptions. |
| **API key misuse** | Scoped strictly to `/api/v1` (no settings, cookies, devices, or password changes); requires explicit `"replace": true` to overwrite library files; stored hashed and displayed once after password re-entry. |
| **CSRF** | Mutating requests require a custom header triggering a CORS preflight the server never grants. |
| **XSS & clickjacking** | DOM constructed safely via escaped markup / `textContent`; all scripts self-hosted with no CDN; framing blocked. |
| **Browser key leakage** | Sonarr, Unshackle, and TMDB keys never leave the server; saved keys never follow a changed URL; notification URLs and proxy passwords are masked; raw `unshackle.yaml` requires password re-entry. |
| **On-disk secrets & traversal** | `config.yaml` and Web Push keys are owner-readable only (cookies/devices owner-only or group-shared when setgid); private device keys are never returned; strict filename validation and symlink refusal block path traversal. |
| **SSRF** | URL connectivity tests require the setup code (pre-setup) or an authenticated session. |
| **Supply chain** | 7 direct runtime dependencies (`aiohttp`, `apprise`, `pyyaml`, `requests`, `pywebpush`, `cryptography`, `py-vapid`; 28 total packages) pinned in `uv.lock`; Docker and CI verify downloaded tools by SHA-256; DRM stays inside `unshackle serve`. |

**Verification performed:**
- **Automated security regression tests** on every push (key-on-URL-change isolation, file permissions, symlink/path traversal, concurrent login burst limits, token masking, ReDoS in translations, `/api/v1` scoping).
- **Multi-agent security audit (October 2026):** 10 attack surfaces reviewed with adversarial verification; 0 critical/high findings, 10 medium findings fixed (including burst login limit bypass, masked notification tokens, push revocation on password change, self-hosted terminal, translation regex hardening, shared-folder symlinks, and SHA-256 pinning).
- **Continuous reviews & history scan:** prior multi-agent review findings fixed and full repository history scanned for secrets and personal data before publishing.

</details>

> [!WARNING]
> **Limits:** No independent human security audit has been performed. DownStream is designed for **one trusted owner** (no multi-user accounts or roles) — keep it [behind a reverse proxy, VPN, or firewall](#reverse-proxy).

**Locked out?** Reset the password directly on the host without losing settings or series:

```bash
downstream reset-password
docker exec -it downstream downstream reset-password     # Docker
docker exec -it unshacklarr unshacklarr reset-password   # Docker (pre-rename container)
```

## Community

| Need | Where to go |
|---|---|
| Questions, setup help, feature ideas | **[DownStream Discord](https://discord.gg/5HmNgaGASy)** |
| Bug in DownStream | **[GitHub Issues](https://github.com/Artic0din/Unshacklarr/issues)** (include run log output) |
| Unshackle services, logins, CDMs, or download errors | **[Unshackle GitHub](https://github.com/unshackle-dl/unshackle/issues)** or **[Unshackle Discord](https://discord.gg/mHYyPaCbFK)** |
| Security vulnerability | **[Private security advisory](https://github.com/Artic0din/Unshacklarr/security/advisories/new)** (never a public issue) |

> [!IMPORTANT]
> **DownStream only drives `unshackle serve` over its API.** It does not log in, download, or decrypt streams itself — service, cookie, and CDM errors reported in run logs belong to Unshackle's GitHub or Discord.

<a id="versions"></a>

## What's new & development

Full release notes live in **[CHANGELOG.md](CHANGELOG.md)**.

**Built for Sonarr v5:** DownStream uses Sonarr's `/api/v5` directly to read on-disk audio tracks for **Downloads › Languages**, offer localized series titles when Sonarr lists English ones, and detect episode-order changes (DVD, Netflix, etc.) before downloading with stale numbering.

<details>
<summary><strong>Development, beta shell reference, releases &amp; CI</strong></summary>

#### Run it from the source

```bash
uv sync --group test
uv run --group test pytest
DOWNSTREAM_DATA=/tmp/downstream uv run downstream
```

The page starts at `unshacklarr/static/index.html`, with no framework and no build step.
Its style is `static/css/app.css` and its script `static/js/app.js`;
each screen is a module in `static/js/`, loaded the first time it is opened.
`ROUTES` in `app.js` names every screen's address, module and stylesheet:

| Address | Module | Stylesheet |
| --- | --- | --- |
| `#/series` | `series.js` | `app.css` |
| `#/series/<tvdb>`, with `/setup` or `/episodes` | `detail.js` | `app.css` and `detail.css` |
| `#/schedule` | `schedule.js` | `schedule.css` |
| `#/downloads`, `#/downloads/waiting`, `#/downloads/log/<run>` | `downloads.js` | `app.css` |
| `#/downloads/catchup` | `catchup.js` | `catchup.css` |
| `#/downloads/upgrades` | `upgrades.js` | `upgrades.css` |
| `#/downloads/stats` | `stats.js` | `stats.css` |
| `#/downloads/languages` | `languages.js` | `languages.css` |
| `#/services` | `services.js` | `app.css` |
| `#/services/devices` | `devices.js` | `devices.css` |
| `#/settings` | `settings.js` | `app.css` |
| `#/settings/quality`, with `/new` or `/<ladder>` | `quality.js` | `quality.css` |
| `#/settings/audio` | `audio.js` | `audio.css` |
| `#/settings/unshackle`, with `/yaml` | `unshackle.js` | `unshackle.css` |
| `#/settings/backups` | `backups.js` | `backups.css` |

`detail.js` takes what only a series' screens share from `./series.js`: an episode's code, release times, a series' logo and backdrop, its live runs,
and `ask(ids, options)`, which asks for downloads, as Catch-Up and Upgrades do too; given groups of ids, it asks group by group.
`schedule.js` takes a series' logo, backdrop and a day's words from `./series.js` too.
`upgrades.js` and `quality.js` take a series' poster in a row (`mini`) and the ladder it downloads with (`ladderOf`) from `./series.js` too.
A screen exports `render(root, params)`, draws its heading first and returns its cleanup.
Its params are the address's named groups (`tvdb`, `view`, `run`, `ladder`).
A module or stylesheet that doesn't load, such as a screen not built yet, shows that screen's Can't Load.
The core screens' styles are in `app.css`, always on.
Every other screen keeps its styles in `static/css/<name>.css`: the shell loads it together with the module,
at its version's address, and the screen first draws once both are in.
Only the open screen's stylesheet is on, so a screen's rules never meet another's.
It imports what it shares from `app`:

- `esc(value)` escapes text for markup, and `ic(name, cls)` draws the icon `#i-<name>` of `index.html`.
  `glyph(cls, icon)` draws an icon in a round badge: `ok`, `warn` or `bad`, with `lg` for the large one.
  `img(src, alt, attrs)` draws an image, or nothing without a `src`; `attrs` is markup added to the tag, such as `loading="lazy"`.
  `epLine(sxxeyy, title)` words an episode as `S01E02 · Pilot`, escaped, without Sonarr's `TBA`.
  `connected(answer)` words a passed connection test: `Connected · 4.0.14` (Sonarr's version), `Connected · 3 services` (Unshackle's).
- `activation(message)` reads an approval or a sign-in into `{ text, url, code }`: the server's words, every line, and the link and code an older Unshackle sends on lines of their own.
  `url` is a web address or absent.
- `empty(icon, title, text, action, bad)` draws an empty or error state.
  `failed(label, title, message)` draws a whole section that didn't load: its heading and a Try Again button.
- `goRow(href, label, trail, attrs)` draws a row to another screen; `trail` is markup on its right, such as a count, and `attrs` is markup added to the link.
  `badge(n)` draws the amber count of `n` things waiting on the user, or nothing for 0; the link's `aria-label` says it, with `needing(name, n)`: `Languages, 1 needs you`.
  `ask()` asks `/api/counts` again for the badges, as a screen does once it has changed what they count, such as an audio question answered.
- `skeleton(rows = 3)` draws a group of rows still loading, under the heading, until the content comes.
- `paint(root, html)` draws a whole screen again, once it has loaded; focus inside the screen goes to its heading, and focus elsewhere stays.
- `field(name, label, { value, type, err, note, attrs, trail })` draws an input with its label, its error or note linked to it.
  `type: 'textarea'` draws a text area; `trail` is markup beside the input, such as a Copy button.
  `unmark(input)` takes the input's error back, as the next edit should.
- `day(at)` and `time(at)` word a moment as Melbourne reads it: `3 Dec` (with the year when not this one), `13:12`.
  `day(at, options)` words other parts of the day, such as `{ weekday: 'short' }`; `when(at)` is the time today, else the day.
- `language(code)` names a language code in English (`fr`: French, `orig`: Original), or gives the code when the browser doesn't know it.
- `S` is `/api/state` as last loaded, `null` until then; `state()` loads it again, and an answer older than the one kept is dropped.
  `svc(tag)` names a service as `S` has it, or gives the tag until `S` has loaded.
- `values(form)` reads a form's fields into an object, by name.
- `copy(text)` puts the text on the clipboard and says so; it rejects where the page isn't secure.
- `chosen(input)` reads the file a file input holds into `{ name, size, text }`, or `null` when none is chosen; a file that can't be read throws, worded.
- `say(text)` reads the text out to a screen reader, from inside a sheet when one is open, and still when that sheet closes or is replaced straight after.
  Said again before that was read out, the newer text takes its place.
- `api(path, body, method)` calls the server, JSON both ways: GET without a body, POST with one.
  It throws an `Error` with the server's own words and a `status` (0 when nothing answered).
  A session that ended goes to sign-in, and the call never settles.
- `busy(button, label, work)` shows a spinner on the button while `await work()` runs, and holds its form's other buttons.
  Work that draws a new view leaves it; work that returns `LATE`, or throws, gives the button back, its own name included.
  A button or link with `aria-disabled="true"` or `aria-busy="true"` takes no press: the shell stops the click, so a screen need not check.
- `sheet(title, body, { action, cancel, submit })` opens a form in a sheet (from the bottom on a phone, centred when wide) and returns its `<dialog>`.
  Its `action` button runs `await submit(form)`, busy meanwhile.
  Resolved, the sheet closes with `returnValue` `'ok'`, unless `submit` opened a new sheet, which stays; thrown, the error's message shows under the form, as written, and the sheet stays.
  A button with `data-close`, of any type, closes it with its `value`; Cancel and Esc leave `''`.
  While it is busy, none of them closes it.
  The dialog's `close` event tells the screen, and calling `sheet()` while one is open replaces what it shows.
  Every sheet on a screen is the same `<dialog>`, so listen for `close` with `{ once: true }`.
  A change of view leaves the screen, then closes it: the screen still hears, and knows it has gone.
- `confirmed(title, action, text, danger)` asks before what can't be undone, and resolves `true` for the action, `false` for Cancel, Esc or a change of view.
  `danger` `false` draws the action as the primary button, not a red one, for one that keeps what it replaces.
- `withPassword(title, action, work, before)` asks for the password in a sheet, then runs `await work(password)`; `before` is markup above the field.
  A 403 marks the field with the server's words and keeps what was typed, selected; anything else `work` throws shows under the form.
  The password is never kept: `work` sends it with the one request that needs it.
- `banner(cls, icon, title, text, action)` draws a message over a screen's content (`.callout`): `cls` `ok`, `warn`, `bad` (an alert) or `''`.
  It can take focus, for a refusal drawn after a sheet closes.
- `size(bytes)` words a file's size: `19 KB`, `340.0 MB`.
- `save(config, unit, edits)` saves one unit of the config: `'settings'` (or another section) or `'series:<tvdb>'`.
  `save(config, { unit: edits, … })` saves several in one go, as a ladder renamed with every unit that names it: the server refuses them one at a time.
  `config` is the `config` of `/api/state` or of `GET /api/config` (which answers without asking Sonarr), or what the last save resolved to; it holds no secret.
  `edits` holds only the keys the screen shows, a secret only when typed, or is `null` to stop managing a series.
  A section that is a list (`tmdb_countries`) takes the whole new list.
  It resolves to the config as saved, its `versions` included, for the next save.
  A refusal throws the server's words; `status` 409 means the unit changed elsewhere and the page needs a reload.
- `live(fn)` calls `fn(cards, queue)` with the downloads running now, at once when known and on every change, and returns the function that stops it.
  A card that waits for an answer has a `prompt`: `{ id, text, service, run }`.
  The queue and approvals are not among them: `/api/busy` has those.
  `queue` is a mark that changes whenever an episode joins or leaves the queue, the stream's message id, so a screen knows when to read it again.
  One stream (`/api/runs/live`) serves every listener and the navigation's badges; signing out closes it.
  The Downloads badge counts the questions and approvals waiting and the audio questions `/api/counts` reports;
  the Services badge counts the services in use whose sign-in needs the user.
  The navigation asks `/api/counts`, never `/api/busy`: `/api/busy` gives a finished sign-in's result once, to the screen that follows it.
  A screen that reads the sign-ins itself hands them over with `signIns(authentication)`, and the Services badge follows.
  Wide, the sidebar also counts the series, and the downloads running and queued.

`app.css` holds the shared classes: rows (`.group` of `.cell`, `.fcell` or `.banner`; `.cell.lead`, `.go`, `.destructive`; a `button.cell` or `a.cell` acts),
buttons (`.btn` with `.primary`, `.sm`, `.lg`, `.block` or `.danger`, and `.icon-btn` with an `aria-label`),
status (`.status` and `.glyph` with `.ok`, `.warn` or `.bad`; `.glyph.lg`),
layout (`.titlebar`, `.navrow`, `.quiet`, `.cols` for two columns when wide, `.wide-only`, `.narrow-only`, `.field[readonly]`, `.stack` for a column of buttons, set apart from the form above it in a sheet),
a pushed screen's title bar (`.titlebar.pg.sub` with its actions in `.tb-acts`), a refusal over a form (`.group.callout` holding a `.banner`),
a refusal under a screen's heading (`.fnote.bad` with `data-err`, spaced once it has words),
a picture in a row (`.thumb`, 16:9, with `.none` for no picture and `.sk` while loading), a poster in a row (`.thumb.mini`),
the stage, dark in both themes and lit by a series' art (`.stage` with `.card`, `.amb` and `.band` holding an image, `.copy` and `.acts`),
a progress `.bar` with an `<i>` set by `--p`, `.clamp2` and `.clamp3`, an approval's `.act-code` with its `.link` and `.code`,
and `.mt`, monospaced text such as a file's name or path.

#### Make a release

1. Move `CHANGELOG.md` *Unreleased* entries under a new version and date, and update the compare links at the bottom.
2. Update the version in `pyproject.toml`, `unshacklarr/__init__.py`, and the README version badge (URL and `alt`; verified by tests), then run `uv lock` so `uv sync --locked` succeeds in CI and Docker builds.
3. Commit and push `main` with an annotated tag:

   ```bash
   git tag -a v1.6.0 -m "DownStream 1.6.0" && git push origin main v1.6.0
   ```

#### Continuous integration

Tests run on every push in both GitHub Actions (`.github/workflows/ci.yml`) and Forgejo (`.forgejo/workflows/ci.yml`). On `main`, each builds and pushes `:latest` and the first 12 characters of the commit. While the new web UI is built, its branch `feat/beta-ui-rebuild` is pushed as `:beta` and its commit, never `:latest`. Version tags retag the existing commit image (`tools/ci/retag.sh`) and publish a GitHub Release from the changelog (`ghcr.io/<owner>/downstream` and `ghcr.io/<owner>/unshacklarr`; Forgejo requires `REGISTRY_TOKEN`).

</details>

## License

DownStream is free software under the [GNU General Public License v3.0](LICENSE), matching Unshackle and Sonarr.
