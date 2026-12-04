"""Source-level conventions every adapter follows, checked without importing the adapter."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TAGS = sorted(path.parent.name for path in ROOT.glob("*/__init__.py"))
PROVIDER_HTTP_CALLS = {"request", "poll_request", "raise_if_outage", "classify_error", "provider_request"}
# DSNP/bootstrap.py is a standalone terminal command, not a hook Unshackle calls, so it may print.
TERMINAL_COMMANDS = {Path("DSNP/bootstrap.py")}
# DownStream's LOGIN pattern (Unshacklarr unshacklarr/sync.py): matching text asks the user to sign in again.
DOWNSTREAM_LOGIN = re.compile(
    r"\b40[13]\b|unauthori[sz]ed|forbidden|not logged|\blog ?in(?![a-z])|\bsign ?in(?![a-z])|cookie|expired|session|"
    r"invalid token|access token|credential|authenticat",
    re.IGNORECASE,
)


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def adapter_modules(tag: str) -> list[Path]:
    return sorted((ROOT / tag).glob("*.py"))


def service_class(tag: str) -> ast.ClassDef:
    classes = [node for node in parse(ROOT / tag / "__init__.py").body if isinstance(node, ast.ClassDef)]
    matching = [node for node in classes if node.name == tag]
    assert matching, f"{tag}/__init__.py defines no class named {tag}"
    return matching[0]


def string_text(node: ast.AST) -> str:
    return " ".join(
        part.value for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)
    )


@pytest.mark.parametrize("tag", TAGS)
def test_folder_class_and_command_share_the_tag(tag: str) -> None:
    cli = next(
        (node for node in service_class(tag).body if isinstance(node, ast.FunctionDef) and node.name == "cli"), None
    )
    assert cli is not None, f"{tag} has no cli command"
    names = [
        keyword.value.value
        for decorator in cli.decorator_list
        if isinstance(decorator, ast.Call) and ast.unparse(decorator.func) == "click.command"
        for keyword in decorator.keywords
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
    ]
    assert names == [tag]


@pytest.mark.parametrize("tag", TAGS)
def test_adapter_installs_the_retry_log_filter(tag: str) -> None:
    imports = {
        alias.name for node in parse(ROOT / tag / "__init__.py").body if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "retry_log_filter" in imports


@pytest.mark.parametrize("tag", TAGS)
def test_adapter_imports_its_own_modules_relatively(tag: str) -> None:
    absolute = [
        f"{path.name}:{node.lineno}"
        for path in adapter_modules(tag)
        for node in ast.walk(parse(path))
        if (isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == tag)
        or (isinstance(node, ast.Import) and any(alias.name.split(".")[0] == tag for alias in node.names))
    ]
    assert absolute == [], "the services directory can hold a second copy of this tag; import siblings with '.'"


@pytest.mark.parametrize("tag", TAGS)
def test_adapter_reaches_the_user_only_through_the_core(tag: str) -> None:
    calls = [
        f"{path.name}:{node.lineno} {node.func.id}()"
        for path in adapter_modules(tag)
        if path.relative_to(ROOT) not in TERMINAL_COMMANDS
        for node in ast.walk(parse(path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"print", "input"}
    ]
    assert calls == [], "use wait_for_approval or request_input, which also work in remote sessions and REST jobs"


def auth_methods(tag: str) -> tuple[str, ...]:
    for node in service_class(tag).body:
        if isinstance(node, ast.Assign) and any(ast.unparse(target) == "AUTH_METHODS" for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{tag} declares no plain AUTH_METHODS assignment")


@pytest.mark.parametrize("tag", [tag for tag in TAGS if "pairing" in auth_methods(tag)])
def test_pairing_adapter_splits_device_pairing_into_start_and_poll(tag: str) -> None:
    pairing = ROOT / tag / "pairing.py"
    assert pairing.exists(), f"{tag} pairs but has no pairing.py"
    classes = {node.name: node for node in parse(pairing).body if isinstance(node, ast.ClassDef)}
    assert "DevicePairing" in classes
    methods = {node.name for node in classes["DevicePairing"].body if isinstance(node, ast.FunctionDef)}
    assert {"start", "poll"} <= methods


@pytest.mark.parametrize("path", [ROOT / "provider_http.py", *(path for tag in TAGS for path in adapter_modules(tag))],
                         ids=lambda path: str(path.relative_to(ROOT)))
def test_outage_text_avoids_downstream_sign_in_words(path: Path) -> None:
    offending = []
    for node in ast.walk(parse(path)):
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func).rsplit(".", 1)[-1]
        if name == "ProviderUnavailableError":
            texts = [string_text(node)]
        elif name in PROVIDER_HTTP_CALLS:
            texts = [string_text(keyword.value) for keyword in node.keywords if keyword.arg in {"service", "operation"}]
        else:
            continue
        offending += [f"{node.lineno}: {text}" for text in texts if DOWNSTREAM_LOGIN.search(text)]
    assert offending == [], "DownStream would ask the user to sign in again instead of retrying the outage"
