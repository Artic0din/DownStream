"""Pins hot-reload of services: re-import on change, drop on removal, and staged swaps for busy services."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from pathlib import Path

import pytest

from downstream.downloader.core import services
from downstream.downloader.core.config import config

pytestmark = pytest.mark.unit


def write_service(root: Path, version: int) -> None:
    pkg = root / "FOO"
    pkg.mkdir(exist_ok=True)
    init = pkg / "__init__.py"
    init.write_text(f"class FOO:\n    VERSION = {version}\n    ALIASES = ('foo{version}',)\n")
    # the bytecode cache keys on mtime and size; same-second rewrites of equal length would reuse the stale .pyc
    os.utime(init, (time.time() + version, time.time() + version))


@pytest.fixture
def service_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "svc"
    root.mkdir()
    write_service(root, 1)
    monkeypatch.setattr(config.directories, "services", [str(root)])
    monkeypatch.setattr(services, "SERVICES", [])
    monkeypatch.setattr(services, "MODULES", {})
    monkeypatch.setattr(services, "ALIASES", {})
    monkeypatch.setattr(services, "LOAD_ERRORS", [])
    monkeypatch.setattr(services, "PENDING", set())
    assert services.reload_services(["FOO"]) == []
    assert services.MODULES["FOO"].VERSION == 1
    yield root
    services.reload_services(["FOO"])


def test_reload_picks_up_new_code_and_removal(service_dir: Path):
    write_service(service_dir, 2)
    assert services.reload_services(["FOO"]) == []
    assert services.MODULES["FOO"].VERSION == 2
    assert services.ALIASES["FOO"] == ("foo2",)
    assert services.Services.get_tag("foo2") == "FOO"

    shutil.rmtree(service_dir / "FOO")
    assert services.reload_services(["FOO"]) == []
    assert "FOO" not in services.MODULES
    assert "FOO" not in services.Services.get_tags()


def test_busy_service_is_staged_then_applied(service_dir: Path, monkeypatch: pytest.MonkeyPatch):
    write_service(service_dir, 2)
    monkeypatch.setattr(services, "repo_specs", lambda: ["example/repo"])
    monkeypatch.setattr(services, "refresh_repo", lambda spec: (service_dir, ["~FOO"]))

    repos = services.refresh_and_reload(busy={"FOO"})
    assert repos == [
        {"spec": "example/repo", "updated": True, "changes": ["~FOO"], "deferred": ["FOO"], "load_errors": []}
    ]
    assert services.MODULES["FOO"].VERSION == 1
    assert "FOO" in services.PENDING

    assert services.apply_pending(busy={"FOO"}) == []
    assert services.MODULES["FOO"].VERSION == 1

    assert services.apply_pending(busy=set()) == ["FOO"]
    assert services.MODULES["FOO"].VERSION == 2
    assert services.PENDING == set()


def write_broken_service(root: Path, version: int) -> None:
    init = root / "FOO" / "__init__.py"
    init.write_text(f"raise ImportError('boom {version}')\n")
    os.utime(init, (time.time() + version, time.time() + version))


def test_apply_pending_never_reports_a_failed_reimport_as_applied(
    service_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed re-import keeps the old module serving, so the tag is not applied."""
    monkeypatch.setattr(services, "PENDING_SINCE", {})
    monkeypatch.setattr(services, "LOADED_COMMITS", {"FOO": "old-head"})
    monkeypatch.setattr(services, "head", lambda dest: "new-head")
    (service_dir / ".git").mkdir()

    write_broken_service(service_dir, 2)
    monkeypatch.setattr(services, "repo_specs", lambda: ["example/repo"])
    monkeypatch.setattr(services, "refresh_repo", lambda spec: (service_dir, ["~FOO"]))
    services.refresh_and_reload(busy={"FOO"})
    assert services.PENDING == {"FOO"}

    assert services.apply_pending(busy=set()) == []
    assert services.MODULES["FOO"].VERSION == 1
    assert services.LOAD_ERRORS and services.LOAD_ERRORS[0].startswith("FOO: ")
    # The commit must still name the code that is running, not the one that failed to import.
    assert services.LOADED_COMMITS["FOO"] == "old-head"

    write_service(service_dir, 3)
    services.PENDING.add("FOO")
    assert services.apply_pending(busy=set()) == ["FOO"]
    assert services.LOADED_COMMITS["FOO"] == "new-head"


def test_overdue_staged_service_applies_while_busy(service_dir: Path, monkeypatch: pytest.MonkeyPatch):
    write_service(service_dir, 2)
    monkeypatch.setattr(services, "repo_specs", lambda: ["example/repo"])
    monkeypatch.setattr(services, "refresh_repo", lambda spec: (service_dir, ["~FOO"]))
    monkeypatch.setattr(services, "staged_max_age", lambda: 60.0)

    services.refresh_and_reload(busy={"FOO"})
    assert services.apply_pending(busy={"FOO"}) == []
    assert services.MODULES["FOO"].VERSION == 1

    services.PENDING_SINCE["FOO"] -= 61
    assert services.apply_pending(busy={"FOO"}) == ["FOO"]
    assert services.MODULES["FOO"].VERSION == 2
    assert services.PENDING == set() and "FOO" not in services.PENDING_SINCE


def test_service_that_exits_on_import_fails_its_reload_only(service_dir: Path):
    """A service calling sys.exit at import time is a load error, not a stop of the process."""
    (service_dir / "FOO" / "__init__.py").write_text("import sys\nsys.exit(1)\n")
    os.utime(service_dir / "FOO" / "__init__.py", (time.time() + 9, time.time() + 9))
    services.reload_services(["FOO"])
    assert services.LOAD_ERRORS and services.LOAD_ERRORS[-1].startswith("FOO: failed to import - SystemExit")


def drained_restart(monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """Run Engine.system.reload() with no config file, jobs or sessions; returns the re-imported tags."""
    from downstream.downloader.core import config as config_module
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine

    monkeypatch.setattr(config_module, "get_config_path", lambda: None)
    monkeypatch.setattr(config_module, "config_load_error", None)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    monkeypatch.setattr(get_session_store(), "list", lambda: [])
    return asyncio.run(EmbeddedEngine().system.reload()).changed_services


def test_restart_reimports_a_local_service_edited_in_place(service_dir: Path, monkeypatch: pytest.MonkeyPatch):
    write_service(service_dir, 2)  # same path, no repo HEAD: nothing but the edit itself changed
    # A reload's config check predicts the aliases the restart will load, not the ones running now.
    candidates = services.CandidateServiceMetadata([service_dir / "FOO" / "__init__.py"])
    assert candidates.get_tag("foo2") == "FOO"

    assert drained_restart(monkeypatch) == ("FOO",)
    assert services.MODULES["FOO"].VERSION == 2
    assert services.Services.get_tag("foo2") == "FOO"


def test_restart_retries_a_service_that_failed_to_import(service_dir: Path, monkeypatch: pytest.MonkeyPatch):
    services.MODULES.pop("FOO")
    services.ALIASES.pop("FOO")
    write_broken_service(service_dir, 2)
    assert services.ensure_loaded("FOO") is None
    write_service(service_dir, 3)
    assert services.ensure_loaded("FOO") is None  # the failure is kept until a reload

    assert drained_restart(monkeypatch) == ("FOO",)
    assert services.MODULES["FOO"].VERSION == 3
    assert services.LOAD_ERRORS == []


def test_restart_rereads_only_local_folders_and_failed_imports(
    service_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    builtin = config.directories.builtin_services
    monkeypatch.setitem(services.MODULES, "BUILTIN", object)
    monkeypatch.setitem(services.MODULES, "CLONED", object)
    services.LOAD_ERRORS.append("BROKEN: failed to import - ImportError: boom (__init__.py)")
    paths = {
        "FOO": service_dir / "FOO" / "__init__.py",
        "UNLOADED": service_dir / "UNLOADED" / "__init__.py",  # a lazy import reads the file as it is now
        "BUILTIN": Path(builtin) / "BUILTIN" / "__init__.py",
        "CLONED": tmp_path / "repos" / "repo" / "CLONED" / "__init__.py",  # a HEAD change reloads a clone
    }

    with monkeypatch.context() as m:  # undone before the fixture's teardown reload, which would clone the repo
        m.setattr(config.directories, "services", [str(service_dir), "https://example.invalid/repo.git", builtin])
        assert services.restart_reimports(paths) == {"FOO", "BROKEN"}


@pytest.mark.parametrize(
    "source",
    [
        "class FOO(:\n",  # a syntax error
        "raise ImportError('boom')\n",  # no class to read
        "class FOO:\n    ALIASES = tuple(a for a in ('foo2',))\n",  # aliases only known by running it
    ],
)
def test_reload_check_keeps_the_aliases_a_failed_reimport_keeps_running(service_dir: Path, source: str):
    """An edit whose aliases its source cannot prove may fail to import, leaving the old module and aliases live."""
    init = service_dir / "FOO" / "__init__.py"
    init.write_text(source)
    assert services.CandidateServiceMetadata([init]).get_tag("foo1") == "FOO"


def test_reload_check_reads_a_failed_service_from_its_source(service_dir: Path, tmp_path: Path):
    services.MODULES.pop("FOO")
    services.ALIASES.pop("FOO")
    write_broken_service(service_dir, 2)
    assert services.ensure_loaded("FOO") is None
    write_service(service_dir, 3)  # repaired: the restart retries it
    init = service_dir / "FOO" / "__init__.py"
    assert services.CandidateServiceMetadata([init]).get_tag("foo3") == "FOO"

    bar = tmp_path / "other" / "BAR"
    bar.mkdir(parents=True)
    (bar / "__init__.py").write_text("class BAR:\n    ALIASES = ('foo3',)\n")
    # A working service keeps an alias the failed one claims too, should the retry fail again.
    assert services.CandidateServiceMetadata([init, bar / "__init__.py"]).get_tag("foo3") == "BAR"


def test_restart_loads_a_same_size_edit_made_within_the_same_second(service_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """Bytecode is checked by whole-second mtime and size, so an equal-length edit must not reuse the cached .pyc."""
    monkeypatch.setattr("sys.dont_write_bytecode", False)
    init = service_dir / "FOO" / "__init__.py"
    stamp = int(time.time())
    write_service(service_dir, 1)
    os.utime(init, (stamp, stamp))
    assert services.reload_services(["FOO"]) == []
    assert list((service_dir / "FOO" / "__pycache__").glob("*.pyc"))

    write_service(service_dir, 2)
    os.utime(init, (stamp, stamp))
    assert drained_restart(monkeypatch) == ("FOO",)
    assert services.MODULES["FOO"].VERSION == 2
    assert services.Services.get_tag("foo2") == "FOO"


def test_reload_check_refuses_server_accounts_under_an_alias_the_edit_renamed(service_dir: Path, tmp_path: Path):
    """An edit that renames a statically declared alias drops the old one, so a pool keyed on it fails validation."""
    from types import SimpleNamespace

    from downstream.downloader.core.api.auth_policy import validate_server_accounts

    cookies = tmp_path / "cookies"
    (cookies / "FOO").mkdir(parents=True)
    (cookies / "FOO" / "main.txt").write_text("# Netscape HTTP Cookie File\n")
    write_service(service_dir, 2)  # foo1 -> foo2
    init = service_dir / "FOO" / "__init__.py"

    def check(alias: str) -> dict:
        cfg = SimpleNamespace(
            serve={"server_accounts": {alias: {"main": "global"}}},
            credentials={},
            directories=SimpleNamespace(services=[service_dir], cookies=cookies, data=tmp_path / "data"),
        )
        return validate_server_accounts(cfg, candidate_services=services.CandidateServiceMetadata([init]))

    assert check("foo2") == {"foo2": {"main": "global"}}
    with pytest.raises(ValueError, match=r"server_accounts\.foo1\.main"):
        check("foo1")
