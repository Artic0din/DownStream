"""Every provider that waits on a Session Store lock must ignore the API's no-user bridge.

The API serves list and search requests with ``NoUserBridge``, whose
``ensure_active()`` always raises. A provider that asks it before taking a free
lock fails every request with "this login needs the user", which per-provider
tests missed because they never installed a bridge at all.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from downstream.services._common.session_files import SessionStoreDescriptor
from downstream.downloader.core.services import load_service

SERVICE_DIRS = sorted(
    path.parent
    for path in (Path(__file__).resolve().parents[2] / "downstream" / "services").glob("*/__init__.py")
    if path.parent.name.isupper()
)


class NoUserBridge:
    def ensure_active(self) -> None:
        raise RuntimeError("This login needs the user, and only a download job or a remote session can reach the user")


class CancelledBridge:
    def ensure_active(self) -> None:
        raise RuntimeError("Session was cancelled")


def _service_with_bridge(service_dir: Path, tmp_path: Path, bridge: object) -> object:
    service_cls = load_service(service_dir / "__init__.py")
    if not isinstance(getattr(service_cls, "_sessions", None), SessionStoreDescriptor):
        pytest.skip(f"{service_dir.name} has no config-backed SessionStore")
    service = object.__new__(service_cls)
    service.config = {"session_file": str(tmp_path / f"{service_dir.name.lower()}-session.json")}
    service._input_bridge = bridge
    return service


@pytest.mark.parametrize("service_dir", SERVICE_DIRS, ids=lambda path: path.name)
def test_session_store_lock_ignores_a_request_without_a_user(service_dir: Path, tmp_path: Path) -> None:
    service = _service_with_bridge(service_dir, tmp_path, NoUserBridge())

    with service._sessions.lock():
        pass


@pytest.mark.parametrize("service_dir", SERVICE_DIRS, ids=lambda path: path.name)
def test_session_store_lock_still_stops_a_cancelled_run(service_dir: Path, tmp_path: Path) -> None:
    service = _service_with_bridge(service_dir, tmp_path, CancelledBridge())

    with pytest.raises(RuntimeError, match="cancelled"):
        with service._sessions.lock():
            pass
