import os
import sys
from pathlib import Path

from platformdirs import PlatformDirs

from downstream.migration import resolve_env

_dirs = PlatformDirs("downstream", appauthor=False)


def _user_dir(env_var: str, default: str) -> Path:
    # Match appdirs: ignore XDG on macOS and use unmodified values on Unix.
    if sys.platform == "darwin":
        return Path(os.path.expanduser("~/Library/Application Support/downstream"))
    if sys.platform != "win32" and (path := os.environ.get(env_var)) is not None:
        return Path(path) / "downstream"
    return Path(default)


def get_user_config_dir() -> Path:
    if explicit := resolve_env("DOWNSTREAM_CONFIG_DIR"):
        path = Path(explicit).expanduser()
        if not path.is_dir() and (path.is_file() or path.suffix.lower() in (".yaml", ".yml")):
            return path.parent
        return path
    return _user_dir("XDG_CONFIG_HOME", _dirs.user_config_dir)


def get_user_data_dir() -> Path:
    if explicit := resolve_env("DOWNSTREAM_DATA_DIR"):
        return Path(explicit).expanduser()
    return _user_dir("XDG_DATA_HOME", _dirs.user_data_dir)


USER_CONFIG_DIR = get_user_config_dir()
USER_DATA_DIR = get_user_data_dir()
