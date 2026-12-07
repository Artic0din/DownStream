"""Workspace-root pytest setup: isolate tests from user-local unshackle config."""

from __future__ import annotations

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Keep user-local unshackle.yaml service directories out of collection."""
    del config
    from unshackle.core.config import config as unshackle_config

    unshackle_config.directories.services = [unshackle_config.directories.namespace_dir / "services"]
