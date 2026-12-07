# The Configuration File

A single configuration file named `downstream.yaml` controls almost everything about how downstream behaves. It sets where downstream saves downloads, which CDM it uses, your credentials, proxies, filename templates, and more. This page gives where that file lives, how downstream finds it, and the shape of its contents. It also gives the directory layout downstream makes around it, and how to edit values from the command line.

!!! note "Where the exhaustive key list lives"
    This page is an overview. For the complete, key-by-key breakdown of every setting, its type, and its default, see the [Configuration Reference](../reference/configuration/index.md).

## The config filename

The main configuration file is always named `downstream.yaml`. It uses plain YAML. You can open and edit it in any text editor, or manage individual values with the [`downstream-dl cfg`](#editing-the-config-with-downstream-cfg) command.

The file only needs to contain the keys you want to change from their defaults, with one exception: `dl` needs an [`output_template`](../reference/configuration/output.md#output_template) to name its files, and stops with an error without one. [`downstream setup`](installation.md#what-downstream-setup-does) writes a first config that has one.

## Where the config file lives

When downstream starts, it searches a fixed list of locations and uses the **first one that exists**. In order of priority:

| # | Location | Typical path |
|---|----------|--------------|
| 1 | The downstream package folder | `<clone>/downstream/downstream.yaml` (a `uv` tool install: `.../site-packages/downstream/downstream.yaml`) |
| 2 | The parent of the package folder | `<clone>/downstream.yaml` (a `uv` tool install: `.../site-packages/downstream.yaml`) |
| 3 | Your OS user-config directory | see the table below |

Where the file belongs depends on how you installed downstream:

- **Git clone (recommended).** Keep the file at `downstream/downstream.yaml` inside the clone, which is location 1. [`downstream setup`](installation.md#what-downstream-setup-does) writes a new config there, and it stays with the clone when you update it.
- **`uv` tool install.** Use location 3, your per-user config directory. A `uv` tool upgrade replaces the package folder, so a file at location 1 or 2 is lost. `downstream setup` writes a new config there.

The path of the per-user config directory depends on your operating system:

=== "Linux"

    ```text
    ~/.config/downstream/downstream.yaml
    ```

=== "macOS"

    ```text
    ~/Library/Application Support/downstream/downstream.yaml
    ```

!!! tip "Not sure which file is being used?"
    Operate `downstream-dl env info`. It prints the path downstream loaded the config from, or tells you that it found none. It also prints every directory downstream currently uses.

downstream reads the config once, when it starts. If you edit the file, the change takes effect on the next command.

## Top-level structure

`downstream.yaml` is a flat map of top-level config keys. Each config key configures one area of the program. You include only the config keys you want to change. Everything else falls back to its default.

Here is a small, realistic example that sets a download location, filename templates, a release tag, a default CDM, and one service's credentials:

```yaml title="downstream.yaml"
# Where finished downloads are written
directories:
  downloads: ~/Videos/downstream

# How dl names movie and episode files (dl needs this key)
output_template:
  movies: "{title}.{year}.{quality}.{source}.WEB-DL.{audio_full}.{video}-{tag?}"
  series: "{title}.{season_episode}.{episode_name?}.{quality}.{source}.WEB-DL.{audio_full}.{video}-{tag?}"

# Release group tag appended to filenames
tag: MYGRP

# Default Widevine/PlayReady device to use, with per-service overrides
cdm:
  default: my_device_l3
  EXAMPLE: my_device_l1

# Per-service login details (service tag -> "username:password")
credentials:
  EXAMPLE: my_email@example.com:hunter2

# Default HTTP headers merged into every request
headers:
  Accept-Language: en-US,en;q=0.9
```

The [quick index](../reference/configuration/index.md#quick-index) of the Configuration Reference lists every top-level key, grouped by area, with a link to its types and defaults.

!!! warning "Unknown keys are silently ignored"
    downstream does not validate your config against a schema. If you misspell a config key, downstream skips it and uses the default. You will not get an error. Examine the config key names (and their nesting) if a setting does not seem to apply.

## Setting download defaults (`dl:`)

If you always pass the same `dl` flags (a language, a resolution, a codec), put them under a
`dl:` config key once and downstream applies them to every download. An explicit flag on the
command line still wins.

```yaml title="downstream.yaml"
dl:
  lang: [en]          # -l en
  quality: [1080]     # -q 1080
  sub_format: srt     # convert subtitles to SRT
```

The [`dl` reference](../reference/configuration/download.md#dl) gives how a flag becomes a config key, the
keys that do not follow that rule, per-service defaults and the order in which the values
apply.

## The directory layout

The `directories` config key controls where downstream reads and writes its files. Each
directory has a default, and a path can use `~` for your home directory:

```yaml title="downstream.yaml"
directories:
  downloads: ~/Videos/downstream
  temp: /mnt/fast/downstream-temp
```

The [Directories reference](../reference/configuration/directories.md) lists every directory with its default,
the directories that you cannot move, and how the `services` list loads services from local
folders and Git repositories. The `filenames` config key on the same page changes the names
of downstream's own working and log files.

## Editing the config with `downstream-dl cfg`

You do not have to edit `downstream.yaml` by hand. The `downstream-dl cfg` command reads and writes individual values for you, creating the config file (and its parent directory) if it does not exist yet.

**Read a single value** by passing its config key. Nested config keys use dot notation:

```console
$ downstream-dl cfg tag
$ downstream-dl cfg cdm.default
```

**Set a value** by passing a config key and a value:

```console
$ downstream-dl cfg tag MYGRP
$ downstream-dl cfg cdm.default my_device_l3
```

downstream parses the value as a Python literal, so write booleans as `True`/`False` and quote the strings inside a list (`"['en']"`). downstream stores anything that is not valid Python literal syntax as a plain string:

```console
$ downstream-dl cfg update_checks False
$ downstream-dl cfg vault_timeout 30
```

**Remove a value** with `--unset`:

```console
$ downstream-dl cfg cdm.default --unset
```

**Show everything** currently set with `--list`:

```console
$ downstream-dl cfg --list
```

When it writes, `downstream-dl cfg` targets the config file that downstream loaded. If none exists yet, it makes `downstream.yaml` in the `downstream` package folder (location 1 above):

- **Git clone.** That is `downstream/downstream.yaml` in the clone, which is the correct place.
- **`uv` tool install.** A tool upgrade replaces the package folder and deletes that file. Run `downstream setup` first, which writes the config to your user config directory, or make the file there yourself. Then `downstream-dl cfg` writes to it.

!!! warning "Editing with `cfg` strips comments"
    Because `downstream-dl cfg` rewrites the whole file when it saves, a write removes any comments in `downstream.yaml`. If you keep important notes as comments, edit the file by hand instead, or keep those notes elsewhere.

## Next steps

- Browse the [Configuration Reference](../reference/configuration/index.md) for every config key and default.
- Set up your first download in [Downloading](../guide/downloading.md).
- Learn how downstream discovers and updates services in [Creating a Service](../dev/creating-a-service.md).
