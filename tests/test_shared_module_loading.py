"""Prove whether a module shared between services loads under Unshackle's real service loader.

Pytest's `pythonpath = ["."]` puts the repository root on `sys.path`, so an in-process import
of a shared module would pass here even if a real Unshackle run could not find it.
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

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_TAG = "SEVEN"
SHARED_MODULE = "session_files"

# Runs inside the clean interpreter: configure the services directory the way conftest.py does,
# then call the production entry point on the service's file path.
LOADER_SCRIPT = textwrap.dedent(
    """
    import json
    import sys
    from pathlib import Path

    from unshackle.core.config import config

    services_dir, tag, shared = sys.argv[1:4]
    config.directories.services = [services_dir]

    on_path_before = any(Path(p).resolve() == Path(services_dir).resolve() for p in sys.path if p)
    import unshackle.core.services as services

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

SHARED_SOURCE = (REPO_ROOT / f"{SHARED_MODULE}.py").read_text(encoding="utf-8")


def scratch_services_dir(tmp_path: Path, *, shared_module: str | None) -> Path:
    """Copy the real service into a temp services dir and make it import the shared module."""
    services_dir = tmp_path / "services"
    shutil.copytree(
        REPO_ROOT / SERVICE_TAG,
        services_dir / SERVICE_TAG,
        ignore=shutil.ignore_patterns("tests", "__pycache__"),
    )
    # The service imports these other shared modules on its own; they are not the module under test.
    for helper_module in ("retry_log_filter.py", "provider_http.py"):
        (services_dir / helper_module).write_text((REPO_ROOT / helper_module).read_text(encoding="utf-8"))
    entry = services_dir / SERVICE_TAG / "__init__.py"
    future_import = "from __future__ import annotations\n"
    shared_import = f"{future_import}\nimport {SHARED_MODULE}  # noqa: F401\n"
    entry.write_text(entry.read_text().replace(future_import, shared_import, 1))
    if shared_module is not None:
        target = services_dir / shared_module
        if shared_module.endswith(".py"):
            target.write_text(SHARED_SOURCE)
        else:
            target.mkdir()
            (target / "__init__.py").write_text(SHARED_SOURCE)
    return services_dir


def run_loader(tmp_path: Path, services_dir: Path) -> dict:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    completed = subprocess.run(
        [sys.executable, "-I", "-c", LOADER_SCRIPT, str(services_dir), SERVICE_TAG, SHARED_MODULE],
        cwd=outside,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_single_file_shared_module_loads_with_repo_root_absent(tmp_path: Path) -> None:
    services_dir = scratch_services_dir(tmp_path, shared_module=f"{SHARED_MODULE}.py")

    result = run_loader(tmp_path, services_dir)

    assert result["on_path_before"] is False
    assert result["loaded"] == SERVICE_TAG
    assert result["shared_file"] == str(services_dir / f"{SHARED_MODULE}.py")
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
