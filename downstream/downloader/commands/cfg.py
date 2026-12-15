import ast
import io
import logging
import stat
import sys
from collections.abc import MutableMapping
from typing import Any

import click
from ruamel.yaml import YAML
from ruamel.yaml.constructor import DuplicateKeyError

from downstream.downloader.core.config import (
    duplicate_key_lines,
    get_config_path,
    get_writable_config_path,
    load_yaml,
)
from downstream.downloader.core.constants import context_settings
from downstream.downloader.core.utils.atomic_io import PRIVATE, shared_or_private, write_atomic
from downstream.migration import is_legacy_engine_config
from downstream.services._common import windows_files


@click.command(
    short_help="Manage configuration values for the program and its services.", context_settings=context_settings
)
@click.argument("key", type=str, required=False)
@click.argument("value", type=str, required=False)
@click.option("--unset", is_flag=True, default=False, help="Unset/remove the configuration value.")
@click.option("--list", "list_", is_flag=True, default=False, help="List all set configuration values.")
@click.pass_context
def cfg(ctx: click.Context, key: str, value: str, unset: bool, list_: bool) -> None:
    """
    Manage configuration values for the program and its services.

    \b
    Known Issues:
    - Config changes remove all comments of the changed files, which may hold critical data. (#14)
    """
    if not key and not value and not list_:
        raise click.UsageError("Nothing to do.", ctx)

    if value:
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            value = ast.literal_eval(value.title()) if value.lower() in ("true", "false") else value

    log = logging.getLogger("cfg")

    yaml, data = YAML(), None
    yaml.default_flow_style = False

    found_path = get_config_path()
    if found_path is None:
        config_path = get_writable_config_path()
        write_path = config_path
    elif is_legacy_engine_config(found_path):
        config_path = found_path
        write_path = get_writable_config_path()
    else:
        config_path = found_path
        write_path = found_path
    if config_path.exists():
        try:
            data = yaml.load(config_path)
        except DuplicateKeyError as e:
            if duplicate_key_lines(yaml.compose(config_path)):
                load_yaml(config_path)
            else:
                log.warning(
                    f"{config_path}: duplicate key on line {e.problem_mark.line + 1}. DownStream uses the later one."
                )
            sys.exit(1)

    if not data:
        log.warning("No config file was found or it has no data, yet")
        # yaml.load() returns `None` if the input data is blank instead of a usable object
        # force a usable object by making one and removing the only item within it
        data = yaml.load("""__TEMP__: null""")
        del data["__TEMP__"]

    if list_:
        yaml.dump(data, sys.stdout)
        return

    key_items = key.split(".")
    parent_key = key_items[:-1]
    trailing_key = key_items[-1]

    is_write = value is not None
    is_delete = unset
    if is_write and is_delete:
        raise click.ClickException("You cannot set a value and use --unset at the same time.")

    if not is_write and not is_delete:
        data = data.mlget(key_items, default=KeyError)
        if data is KeyError:
            raise click.ClickException(f"Key '{key}' does not exist in the config.")
        yaml.dump(data, sys.stdout)
    else:
        try:
            parent_data: MutableMapping[str, Any] = data
            if is_write:
                for part in parent_key:
                    if part not in parent_data or parent_data[part] is None:
                        parent_data[part] = {}
                    next_data = parent_data[part]
                    if not isinstance(next_data, MutableMapping):
                        raise click.ClickException(f"Cannot set '{key}': '{part}' is not a mapping.")
                    parent_data = next_data
                parent_data[trailing_key] = value
                log.info(f"Set {key} to {repr(value)}")
            elif is_delete:
                for part in parent_key:
                    next_data = parent_data[part]
                    if not isinstance(next_data, MutableMapping):
                        raise KeyError(part)
                    parent_data = next_data
                del parent_data[trailing_key]
                log.info(f"Unset {key}")
        except KeyError:
            raise click.ClickException(f"Key '{key}' does not exist in the config.") from None
        buf = io.StringIO()
        yaml.dump(data, buf)
        write_path.parent.mkdir(parents=True, exist_ok=True)
        ceiling = shared_or_private(write_path.parent)
        if write_path.exists():
            mode = stat.S_IMODE(write_path.stat().st_mode) & ceiling
        elif config_path.exists():
            mode = stat.S_IMODE(config_path.stat().st_mode) & PRIVATE
        else:
            mode = ceiling
        opener = windows_files.create_new if sys.platform == "win32" else None
        write_atomic(write_path, buf.getvalue(), mode=mode, opener=opener)
