"""Repository-root pytest setup: isolate tests from user-local downstream config."""

from __future__ import annotations

import pytest


def _isolate_downstream_services() -> None:
    """Reset user-local downstream.yaml service directories to built-in services before discovery."""
    from downstream.downloader.core.config import config as downstream_config

    downstream_config.directories.services = [downstream_config.directories.builtin_services]


# Run at import time so subdir conftests cannot trigger service_repo refreshes on user clones
# before pytest invokes pytest_configure.
_isolate_downstream_services()


def pytest_configure(config: pytest.Config) -> None:
    """Keep user-local downstream.yaml service directories out of collection."""
    del config
    _isolate_downstream_services()
