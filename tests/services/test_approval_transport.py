import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from downstream.downloader.core.api.input_bridge import InputBridge
from downstream.downloader.core.approval import ApprovalNotice
from downstream.downloader.core.service import Service


ROOT = Path(__file__).resolve().parents[2] / "downstream" / "services"
PAIRING_SERVICES = (
    "AMZN",
    "AUBC",
    "BINGE",
    "DSNP",
    "HAYU",
    "HMAX",
    "NINE",
    "PMTP",
    "SBS",
    "SEVEN",
    "STAN",
    "TEN",
)
SECRET_FIELDS = {"approval_url", "code", "license_plate", "pin", "user_code", "verification_uri"}
DURABLE_SINKS = {"critical", "debug", "echo", "error", "exception", "info", "log", "print", "warning"}


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _reads_approval_secret(call: ast.Call) -> bool:
    return any(
        isinstance(node, (ast.Attribute, ast.Name))
        and (node.attr if isinstance(node, ast.Attribute) else node.id) in SECRET_FIELDS
        for argument in (*call.args, *(keyword.value for keyword in call.keywords))
        for node in ast.walk(argument)
    )


def test_durable_log_guard_recognizes_disney_license_plate() -> None:
    tree = ast.parse('logger.info("%s", license_plate)')
    call = next(node for node in ast.walk(tree) if isinstance(node, ast.Call))

    assert _reads_approval_secret(call)


def test_paired_auth_coordinator_uses_only_the_transient_core_channel() -> None:
    calls = [
        node
        for node in ast.walk(ast.parse((ROOT / "_common" / "paired_auth.py").read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
    ]

    assert sum(_called_name(call) == "wait_for_approval" for call in calls) == 1
    assert not [call for call in calls if _called_name(call) in DURABLE_SINKS and _reads_approval_secret(call)]


@pytest.mark.parametrize("service", PAIRING_SERVICES)
def test_pairing_approval_uses_only_the_transient_core_channel(service: str) -> None:
    calls = [
        node
        for path in sorted((ROOT / service).glob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
    ]

    assert sum(_called_name(call) == "run_device_pairing" for call in calls) == 1
    assert not [call for call in calls if _called_name(call) in DURABLE_SINKS and _reads_approval_secret(call)]


def _service(bridge: InputBridge) -> SimpleNamespace:
    service = SimpleNamespace(log=logging.getLogger("approval-transport"), _input_bridge=bridge)
    service.observe_authentication = lambda observation: Service.observe_authentication(service, observation)
    return service


def test_pinned_core_delivers_retries_and_clears_approval_without_logging(caplog: pytest.LogCaptureFixture) -> None:
    bridge = InputBridge()
    service = _service(bridge)
    calls = 0

    def check() -> str | None:
        nonlocal calls
        calls += 1
        assert bridge.get_pending_approval() == ApprovalNotice("Open the TV link and enter the code")
        return "approved" if calls == 2 else None

    with caplog.at_level(logging.INFO, logger="approval-transport"):
        result = Service.wait_for_approval(service, "Open the TV link and enter the code", check, 5, 0)

    assert result == "approved"
    assert calls == 2
    assert caplog.messages == ["Waiting for device approval"]
    assert bridge.get_pending_approval() is None


@pytest.mark.parametrize("terminal", ["timeout", "cancel"], ids=["timeout", "cancel"])
def test_pinned_core_clears_approval_after_terminal_failure(terminal: str) -> None:
    bridge = InputBridge()
    service = _service(bridge)

    def check() -> None:
        assert bridge.get_pending_approval() is not None
        if terminal == "cancel":
            bridge.cancel()

    error = TimeoutError if terminal == "timeout" else RuntimeError
    with pytest.raises(error):
        Service.wait_for_approval(service, "Open the TV link and enter the code", check, 0.05, 0.01)

    assert bridge.get_pending_approval() is None
