"""Real runtime health probing for media binaries and writable state directories."""

from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from downstream import __version__
from downstream.settings import RuntimeSettings

REQUIRED_MEDIA_TOOLS: tuple[str, ...] = (
    "ffmpeg",
    "mkvmerge",
    "shaka-packager",
    "mp4decrypt",
    "dovi_tool",
    "hdr10plus_tool",
)


class DirectoryCheck(BaseModel):
    """Non-sensitive existence and writability status for a mounted runtime directory."""

    exists: bool
    writable: bool


class HealthReport(BaseModel):
    """Real process health report exposed at `/health` and `/api/v1/health`."""

    status: Literal["ok", "degraded"]
    version: str
    python_version: str
    architecture: str
    media_tools: dict[str, bool]
    directories: dict[str, DirectoryCheck]


def _check_directory(path: Path) -> DirectoryCheck:
    exists = path.is_dir()
    writable = exists and os.access(path, os.W_OK | os.X_OK)
    return DirectoryCheck(exists=exists, writable=writable)


def collect_health(settings: RuntimeSettings) -> HealthReport:
    """Probe media tools on `PATH` and writability of configured state directories."""
    tools = {tool: shutil.which(tool) is not None for tool in REQUIRED_MEDIA_TOOLS}
    directories = {
        "data": _check_directory(settings.data_dir),
        "config": _check_directory(settings.config_dir),
    }
    all_ok = all(tools.values()) and all(d.exists and d.writable for d in directories.values())
    return HealthReport(
        status="ok" if all_ok else "degraded",
        version=__version__,
        python_version=platform.python_version(),
        architecture=platform.machine(),
        media_tools=tools,
        directories=directories,
    )
