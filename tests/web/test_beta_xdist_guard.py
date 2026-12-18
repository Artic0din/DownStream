"""Guard: sync-Playwright beta tests must not share a pytest-xdist run with async unit tests (#518)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

GUARD = Path(__file__).resolve().parent / "beta" / "xdist_guard.py"
HERE = GUARD.parent
ROOT = HERE.parents[2]


def _load_guard():
    spec = importlib.util.spec_from_file_location("_beta_xdist_guard", GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


class _Item:
    def __init__(self, path: Path) -> None:
        self.path = path


def _items() -> list[_Item]:
    return [
        _Item(HERE.parent / "test_episode_cache.py"),
        _Item(HERE / "test_beta_navigation.py"),
        _Item(HERE.parent / "test_catalogue.py"),
    ]


def _config(
    *,
    numprocesses=None,
    worker: bool = False,
    args: list[str] | None = None,
    invocation_dir: Path | None = None,
) -> SimpleNamespace:
    config = SimpleNamespace(
        option=SimpleNamespace(numprocesses=numprocesses),
        args=args or [],
        rootpath=ROOT,
        invocation_params=SimpleNamespace(dir=invocation_dir or ROOT),
    )
    if worker:
        config.workerinput = {"workerid": "gw0"}
    return config


def test_mixed_beta_and_unit_under_xdist_raises_usage_error():
    items = _items()
    with pytest.raises(pytest.UsageError, match=r"no:asyncio.*no:aiohttp|own pytest process"):
        guard.guard_mixed_beta_xdist(_config(numprocesses=2), items)


def test_mixed_beta_and_unit_on_xdist_worker_raises_usage_error():
    items = _items()
    with pytest.raises(pytest.UsageError, match=r"tests/web/beta"):
        guard.guard_mixed_beta_xdist(_config(worker=True), items)


def test_mixed_cli_args_under_xdist_raises_usage_error_on_controller():
    config = _config(
        numprocesses=2,
        args=[
            "tests/web/beta/test_beta_harness.py::test_a_held_sweep_is_the_sync_the_server_runs",
            "tests/web/test_catalogue.py",
        ],
    )
    with pytest.raises(pytest.UsageError, match=r'-o "pythonpath=\. tests/web/beta" tests/web/beta'):
        guard.guard_mixed_beta_xdist_args(config)


def test_relative_cli_args_use_invocation_dir_not_rootpath(tmp_path):
    """Relative paths are resolved from the invocation directory, which can differ from rootpath."""
    config = _config(
        numprocesses=2,
        invocation_dir=tmp_path,
        args=["beta/test_beta_harness.py", "test_catalogue.py"],
    )
    (tmp_path / "beta").mkdir()
    # Paths need not exist on disk; resolution is string-based against invocation_dir.
    with pytest.raises(pytest.UsageError, match=r"tests/web/beta"):
        # Point beta_root at tmp_path/beta so the relative args classify correctly.
        guard.guard_mixed_beta_xdist_args(config, beta_root=tmp_path / "beta")


def test_beta_only_cli_args_under_xdist_are_allowed():
    guard.guard_mixed_beta_xdist_args(_config(numprocesses=2, args=["tests/web/beta/test_beta_harness.py"]))


def test_mixed_cli_args_without_xdist_are_allowed():
    guard.guard_mixed_beta_xdist_args(
        _config(args=["tests/web/beta/test_beta_harness.py", "tests/web/test_catalogue.py"])
    )


def test_mixed_cli_args_on_xdist_worker_are_ignored():
    # Workers rely on collection_modifyitems; configure-time args guard is controller-only.
    guard.guard_mixed_beta_xdist_args(
        _config(
            numprocesses=2,
            worker=True,
            args=["tests/web/beta/test_beta_harness.py", "tests/web/test_catalogue.py"],
        )
    )


def test_beta_only_under_xdist_is_allowed():
    items = [_Item(HERE / "test_beta_navigation.py"), _Item(HERE / "test_beta_movies.py")]
    guard.guard_mixed_beta_xdist(_config(numprocesses=2), items)
    assert [item.path.name for item in items] == ["test_beta_navigation.py", "test_beta_movies.py"]


def test_mixed_without_xdist_sorts_beta_last():
    items = _items()
    guard.guard_mixed_beta_xdist(_config(numprocesses=0), items)
    assert [item.path.is_relative_to(HERE) for item in items] == [False, False, True]


def test_usage_error_names_positional_beta_path():
    assert '-o "pythonpath=. tests/web/beta" tests/web/beta)' in guard.MIXED_XDIST_MESSAGE


def test_beta_conftest_rejects_mixed_xdist_invocation():
    """Wire through tests/web/beta/conftest.py, not only the imported guard helpers."""
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "2",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:asyncio",
            "-p",
            "no:aiohttp",
            "-o",
            "pythonpath=. tests/web/beta",
            "--collect-only",
            "tests/web/beta/test_beta_harness.py::test_a_held_sweep_is_the_sync_the_server_runs",
            "tests/web/test_beta_xdist_guard.py::test_beta_only_under_xdist_is_allowed",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    combined = out.stdout + out.stderr
    assert out.returncode != 0, combined[-2000:]
    assert "own pytest process" in combined
