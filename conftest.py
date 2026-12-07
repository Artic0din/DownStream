"""Workspace-root pytest setup: isolate tests from user-local unshackle config."""

from __future__ import annotations

import pytest


def _isolate_unshackle_services() -> None:
    """Reset user-local unshackle.yaml service directories before any service discovery runs."""
    from unshackle.core.config import config as unshackle_config

    unshackle_config.directories.services = [unshackle_config.directories.namespace_dir / "services"]


# Run at import time so subdir conftests cannot trigger service_repo refreshes on user clones
# before pytest invokes pytest_configure.
_isolate_unshackle_services()


def pytest_configure(config: pytest.Config) -> None:
    """Keep user-local unshackle.yaml service directories out of collection."""
    del config
    _isolate_unshackle_services()
