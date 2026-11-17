"""Every provider that waits on a session lock must ignore the API's no-user bridge.

The API serves list and search requests with ``NoUserBridge``, whose
``ensure_active()`` always raises. A provider that asks it before taking a free
lock fails every request with "this login needs the user", which per-provider
tests missed because they never installed a bridge at all.
"""

from pathlib import Path

import pytest

from unshackle.core.services import load_service

SERVICE_DIRS = sorted(
    path.parent
    for path in Path(__file__).resolve().parents[1].glob("*/__init__.py")
    if path.parent.name.isupper()
)


class NoUserBridge:
    def ensure_active(self) -> None:
        raise RuntimeError("This login needs the user, and only a download job or a remote session can reach the user")


class CancelledBridge:
    def ensure_active(self) -> None:
        raise RuntimeError("Session was cancelled")


def _service_with_bridge(service_dir: Path, bridge: object) -> object:
    service = object.__new__(load_service(service_dir / "__init__.py"))
    if not hasattr(service, "_check_session_wait_active"):
        pytest.skip(f"{service_dir.name} has no session-lock activity check")
    service._input_bridge = bridge
    return service


@pytest.mark.parametrize("service_dir", SERVICE_DIRS, ids=lambda path: path.name)
def test_activity_check_ignores_a_request_without_a_user(service_dir: Path) -> None:
    service = _service_with_bridge(service_dir, NoUserBridge())

    service._check_session_wait_active()


@pytest.mark.parametrize("service_dir", SERVICE_DIRS, ids=lambda path: path.name)
def test_activity_check_still_stops_a_cancelled_run(service_dir: Path) -> None:
    service = _service_with_bridge(service_dir, CancelledBridge())

    with pytest.raises(RuntimeError, match="cancelled"):
        service._check_session_wait_active()
