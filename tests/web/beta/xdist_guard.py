"""Keep sync-Playwright beta tests out of mixed pytest-xdist runs with async unit tests (#518)."""

from __future__ import annotations

from pathlib import Path

import pytest

HERE = Path(__file__).parent

MIXED_XDIST_MESSAGE = (
    "tests/web/beta/ (sync Playwright) cannot share a pytest-xdist run with other tests: "
    "a worker that runs a beta test leaves an event loop open and later async tests fail with "
    "RuntimeError: Runner.run() cannot be called from a running event loop. "
    "Run tests/web/beta/ in its own pytest process "
    '(-p no:asyncio -p no:aiohttp -o "pythonpath=. tests/web/beta" tests/web/beta), '
    "as tools/ci/check_local.py does."
)


def xdist_enabled(config: pytest.Config) -> bool:
    """True when pytest-xdist is scheduling workers (`-n`) or this process is already a worker."""
    if hasattr(config, "workerinput"):
        return True
    return bool(getattr(config.option, "numprocesses", None))


def _invocation_dir(config: pytest.Config) -> Path:
    """Directory pytest resolves relative CLI paths against (may differ from rootpath)."""
    params = getattr(config, "invocation_params", None)
    if params is not None and getattr(params, "dir", None) is not None:
        return Path(params.dir)
    invocation_dir = getattr(config, "invocation_dir", None)
    if invocation_dir is not None:
        return Path(invocation_dir)
    return Path.cwd()


def _arg_path(arg: str, root: Path) -> Path:
    file_part = arg.split("::", 1)[0]
    path = Path(file_part)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def args_include_beta_and_other(config: pytest.Config, *, beta_root: Path = HERE) -> bool:
    """Whether CLI collection args point at both tests/web/beta/ and something outside it."""
    root = _invocation_dir(config)
    beta_root = beta_root.resolve()
    has_beta = has_other = False
    for arg in config.args:
        path = _arg_path(arg, root)
        in_beta = path == beta_root or path.is_relative_to(beta_root)
        if in_beta:
            has_beta = True
        else:
            has_other = True
        if has_beta and has_other:
            return True
    return False


def guard_mixed_beta_xdist_args(config: pytest.Config, *, beta_root: Path = HERE) -> None:
    """Controller-side fail-fast: under xdist, collection_modifyitems does not run on the controller."""
    if hasattr(config, "workerinput"):
        return
    if not bool(getattr(config.option, "numprocesses", None)):
        return
    if args_include_beta_and_other(config, beta_root=beta_root):
        raise pytest.UsageError(MIXED_XDIST_MESSAGE)


def guard_mixed_beta_xdist(config: pytest.Config, items: list[pytest.Item], *, beta_root: Path = HERE) -> None:
    """Raise UsageError when beta and non-beta items share an xdist run; otherwise sort beta last."""
    beta = [item for item in items if item.path.is_relative_to(beta_root)]
    other = [item for item in items if not item.path.is_relative_to(beta_root)]
    if beta and other and xdist_enabled(config):
        raise pytest.UsageError(MIXED_XDIST_MESSAGE)
    items.sort(key=lambda item: item.path.is_relative_to(beta_root))
