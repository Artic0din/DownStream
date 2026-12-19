# Directories { #directories }

The `directories` config key is a **dict** mapping directory names to filesystem paths.
downstream honours only the names listed below. A handful are **protected** and you cannot
move them, and downstream silently ignores an override of one. downstream computes all
defaults relative to the installed package, and passes every user-settable path through
`Path(...).expanduser()`, so `~` works.

```yaml title="downstream.yaml"
directories:
  downloads: ~/Media/downstream
  temp: /mnt/fast-scratch/downstream-temp
  wvds: ~/.downstream/WVDs
  prds: ~/.downstream/PRDs
```

| Key | Type | Default | Overridable | Purpose |
|-----|------|---------|:-----------:|---------|
| `downloads` | path | `<repo>/downloads` | Yes | Default output directory for finished files. |
| `temp` | path | `<repo>/temp` | Yes | Temporary working files during download/decrypt/mux. |
| `cache` | path | `<data>/cache` | Yes | Generic cache, title cache, and the update-check store. |
| `cookies` | path | `<data>/cookies` | Yes | Per-service cookie files (and VPN cookie files). |
| `logs` | path | `<data>/logs` | Yes | Log files. |
| `exports` | path | `<data>/exports` | Yes | Export JSON files. |
| `wvds` | path | `<data>/WVDs` | Yes | WVD files (Widevine devices, `.wvd`). |
| `prds` | path | `<data>/PRDs` | Yes | PRD files (PlayReady devices, `.prd`). |
| `plugins` | path | `downstream/plugins` | Yes | DRM plugins: zip files or folders (see [DRM plugins](../../guide/drm-and-cdm.md#drm-plugins)). |
| `dcsl` | path | `<data>/DCSL` | Yes | DCSL data. |
| `commands` | path | `downstream/downloader/commands` | Yes | CLI command modules. |
| `services` | list \| path | `[downstream/services]` | Yes | Service search paths and/or remote repo specs (see below). |
| `vaults` | path | `downstream/vaults` | Yes | Vault backend modules. |
| `fonts` | path | `downstream/fonts` | Yes | Bundled fonts. |
| `user_configs` | path | `downstream/` | No protected | Where `downstream.yaml` lives. |
| `data` | path | `downstream/` | No protected | Base for the data subdirectories above. |
| `core_dir` | path | `downstream/downloader/core` | No protected | Package core. |
| `namespace_dir` | path | `downstream/` | No protected | Package root. |
| `app_dirs` | - | - | No protected | Reserved former directory setting; overrides are ignored. |

!!! note "The `services` directory is special"
    `services` may be a **list**, and each entry can be either a local directory or a
    **repository spec**: a git URL (`https://...`, `ssh://...`, `git@...`, or anything ending in
    `.git`) or `owner/repo` shorthand. downstream clones and updates repo specs automatically,
    and uses plain paths as they are. **List order is priority**: the first source to define a
    service tag wins.

    ```yaml
    directories:
      services:
        - you/your-services                 # cloned from GitHub
        - https://example.com/private.git@stable
        - ~/my-services                      # local, lowest priority
    ```

!!! info "How git-backed service repos are handled"
    downstream's use of git is **read-only on the remote**: it only ever does a shallow
    `clone`, `fetch`, `pull`, and a local `reset`. **downstream never pushes anything**. Your
    existing git credential helper authenticates private repos, and downstream stores no
    tokens of its own. Clones live under `<first-local-services-dir>/_repos/<host>__<owner>__<repo>/`
    (or the bundled `downstream/services`), and **downstream writes nothing to the cache directory**. After
    the first clone downstream re-pulls **at most once every 24 h**, so it does not touch the
    network on every run.

!!! warning "Automatic and manual refresh behave differently"
    The **automatic** 24 h-TTL refresh that happens during a normal `dl`/`search` run
    **refuses to refresh and exits** (naming the offending clone) if that clone has
    uncommitted changes to tracked files or unpushed local commits. Untracked files (new
    service folders, `__pycache__`), Python bytecode (`.pyc`, `.pyo`, also when the repo
    commits it) and `.DS_Store` never block it. The **manual**
    `downstream util refresh-services` command instead **hard-resets** the clone to upstream,
    discarding any local edits.

    A configuration reload also refreshes a clone that is due, and only moves it **forward**. If
    upstream rewrote its history, so that its newest commit does not descend from the one in the
    clone, downstream keeps the clone as it is and logs a warning.

    Set `services_repo_force: true` to make the automatic 24 h refresh behave like
    `refresh-services`. When a refresh is due, the run fetches and hard-resets every clone,
    and discards any local edits in `_repos/`. Runs between refreshes do not touch the
    network. Use it on unattended hosts where nobody edits the clones by hand.

    ```yaml
    services_repo_force: true
    ```

!!! info "Refresh inside `serve`"
    A running server does not restart to pick up a refresh. Both the periodic refresh
    (`serve.services_refresh_interval`, see [serve](services.md#serve)) and the manual
    `POST /api/maintenance/refresh-services` endpoint hard-reset the clones and then re-import
    only the services that changed. A service with a running or queued download job keeps its
    current code until that job finishes, then swaps; `GET /api/services` marks it with
    `pending_update` in the meantime.

!!! warning "Read-only installs and reinstalls"
    If the services directory lives inside the installed package, a reinstall can delete the
    `_repos` clones. They are re-cloned on next use. On **read-only installs** you must
    point `services` at a writable path, or cloning will fail.

## Filenames { #filenames }

The `filenames` config key is a **dict** of templated file/name patterns. downstream uses
each value verbatim (no path processing). It fills in braced fields like `{time}` and
`{service}` at runtime.

| Key | Type | Default | Notes |
|-----|------|---------|-------|
| `log` | str | `"downstream_{name}_{time}.log"` | Written under `directories.logs`. |
| `debug_log` | str | `"downstream_debug_{service}_{time}.jsonl"` | Structured debug log, under `directories.logs`. |
| `config` | str | `"config.yaml"` | Per-service config file, under that service's directory. |
| `root_config` | str | `"downstream.yaml"` | The main config filename itself. |
| `chapters` | str | `"Chapters_{title}_{random}.txt"` | Under `directories.temp`. |
| `subtitle` | str | `"Subtitle_{id}_{language}.srt"` | Under `directories.temp`. |
