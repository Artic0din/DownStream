"""Prove whether a module shared between services loads under DownStream's real service loader.

Pytest's `pythonpath = ["."]` puts the repository root on `sys.path`, so an in-process import
of a shared module would pass here even if a real DownStream run could not find it.
Each case therefore runs `load_service` in a clean `python -I` subprocess, started outside
the repository, against a scratch copy of one real service in a temporary services directory.
Nothing under the repository's service folders is modified.
"""

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2] / "downstream" / "services"
COMMON_ROOT = REPO_ROOT / "_common"
SERVICE_TAG = "SEVEN"
SHARED_MODULES = tuple(sorted(path.stem for path in COMMON_ROOT.glob("*.py") if path.stem != "__init__"))
SHARED_MODULE = "session_files"

# Runs inside the clean interpreter: configure the services directory the way conftest.py does,
# then call the production entry point on the service's file path.
LOADER_SCRIPT = textwrap.dedent(
    """
    import json
    import sys
    from pathlib import Path

    from downstream.downloader.core.config import config

    services_dir, tag, shared = sys.argv[1:4]
    config.directories.services = [services_dir]

    on_path_before = any(Path(p).resolve() == Path(services_dir).resolve() for p in sys.path if p)
    import downstream.downloader.core.services as services

    result = {"on_path_before": on_path_before, "load_errors": list(services.LOAD_ERRORS)}
    try:
        service_class = services.load_service(Path(services_dir) / tag / "__init__.py")
        shared_module = sys.modules.get(shared)
        result["loaded"] = service_class.__name__
        result["shared_file"] = getattr(shared_module, "__file__", None)
    except RuntimeError as error:
        result["loaded"] = None
        result["error"] = str(error)
    print(json.dumps(result))
    """
)


def scratch_services_dir(
    tmp_path: Path,
    *,
    shared_module: str | None,
    module_name: str = SHARED_MODULE,
) -> Path:
    """Copy the real service into a temp services dir and make it import the shared module."""
    services_dir = tmp_path / "services"
    shutil.copytree(
        REPO_ROOT / SERVICE_TAG,
        services_dir / SERVICE_TAG,
        ignore=shutil.ignore_patterns("tests", "__pycache__"),
    )
    # The service imports these other shared modules on its own; they are not the module under test.
    for helper_name in SHARED_MODULES:
        if helper_name == module_name:
            continue
        helper_module = f"{helper_name}.py"
        (services_dir / helper_module).write_text((COMMON_ROOT / helper_module).read_text(encoding="utf-8"))
    entry = services_dir / SERVICE_TAG / "__init__.py"
    future_import = "from __future__ import annotations\n"
    shared_import = f"{future_import}\nimport {module_name}  # noqa: F401\n"
    entry.write_text(entry.read_text().replace(future_import, shared_import, 1))
    if shared_module is not None:
        source = (COMMON_ROOT / f"{module_name}.py").read_text(encoding="utf-8")
        target = services_dir / shared_module
        if shared_module.endswith(".py"):
            target.write_text(source)
        else:
            target.mkdir()
            (target / "__init__.py").write_text(source)
    return services_dir


def run_loader(tmp_path: Path, services_dir: Path, *, module_name: str = SHARED_MODULE) -> dict:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    completed = subprocess.run(
        [sys.executable, "-I", "-c", LOADER_SCRIPT, str(services_dir), SERVICE_TAG, module_name],
        cwd=outside,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("module_name", SHARED_MODULES)
def test_single_file_shared_module_loads_with_repo_root_absent(tmp_path: Path, module_name: str) -> None:
    services_dir = scratch_services_dir(tmp_path, shared_module=f"{module_name}.py", module_name=module_name)

    result = run_loader(tmp_path, services_dir, module_name=module_name)

    assert result["on_path_before"] is False
    assert result["loaded"] == SERVICE_TAG
    assert result["shared_file"] == str(services_dir / f"{module_name}.py")
    assert result["load_errors"] == []


def test_missing_shared_module_fails_to_load(tmp_path: Path) -> None:
    """Negative control: the harness reports a real failure rather than finding the module by accident."""
    services_dir = scratch_services_dir(tmp_path, shared_module=None)

    result = run_loader(tmp_path, services_dir)

    assert result["on_path_before"] is False
    assert result["loaded"] is None
    assert f"No module named '{SHARED_MODULE}'" in result["error"]


def test_shared_package_with_init_is_not_discovered_as_a_service(tmp_path: Path) -> None:
    """A shared package remains importable without being treated as a service."""
    services_dir = scratch_services_dir(tmp_path, shared_module=SHARED_MODULE)

    result = run_loader(tmp_path, services_dir)

    assert result["loaded"] == SERVICE_TAG
    assert result["load_errors"] == []
