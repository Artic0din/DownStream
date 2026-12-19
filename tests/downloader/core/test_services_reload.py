"""Pins hot-reload of services: re-import on change, drop on removal, and staged swaps for busy services."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import py_compile
import shutil
import sys
import time
from pathlib import Path

import click
import pytest
import yaml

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


@pytest.fixture
def reload_with_accounts(service_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A helper that runs the engine's full reload with the given ``serve.server_accounts``; returns the tags it changed."""
    from downstream.downloader.core import config as config_module
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine

    cfg_file = tmp_path / "downstream.yaml"
    monkeypatch.setattr(config_module, "get_config_path", lambda: cfg_file)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    monkeypatch.setattr(get_session_store(), "list", lambda: [])
    folders = {name: str(tmp_path / name) for name in ("cache", "cookies")}
    # Every config adds the built-in services, so a reload must find them unchanged.
    monkeypatch.setattr(config.directories, "services", [str(service_dir), config.directories.builtin_services])
    assert services.reload_services(["FOO"]) == []

    def reload(accounts: dict) -> tuple[str, ...]:
        directories = {"services": [str(service_dir)], **folders}
        cfg_file.write_text(yaml.safe_dump({"directories": directories, "serve": {"server_accounts": accounts}}))
        return asyncio.run(EmbeddedEngine().system.reload()).changed_services

    live_config = dict(vars(config))
    yield reload
    vars(config).clear()
    vars(config).update(live_config)


@pytest.mark.parametrize(
    "edited",
    ["class FOO:\n    ALIASES = ('foo2',)\n", "class FOO:\n    ALIASES = ('foo1',)\nFOO.ALIASES = ('foo2',)\n"],
    ids=["literal", "set_after_the_class"],
)
def test_reload_refuses_a_boolean_account_under_an_alias_the_edit_removed(
    service_dir: Path, reload_with_accounts, edited: str
):
    from downstream.downloader.core.api import auth_policy
    from downstream.downloader.core.engine import EngineError

    assert reload_with_accounts({"foo1": True}) == ("FOO",)
    running, serve = services.MODULES["FOO"], config.serve
    assert auth_policy.server_account_spec("FOO") is True

    (service_dir / "FOO" / "__init__.py").write_text(edited)
    with pytest.raises(
        EngineError, match=r"serve\.server_accounts\.foo1: DownStream has no service with this tag or alias"
    ):
        reload_with_accounts({"foo1": True})
    assert services.MODULES["FOO"] is running and services.ALIASES["FOO"] == ("foo1",)
    assert config.serve is serve and auth_policy.server_account_spec("FOO") is True

    assert reload_with_accounts({"foo2": True}) == ("FOO",)
    assert services.ALIASES["FOO"] == ("foo2",)
    assert auth_policy.server_account_spec("FOO") is True


OLD = "class FOO:\n    ALIASES = ('old',)\n"


@pytest.mark.parametrize(
    ("source", "aliases"),
    [
        pytest.param(OLD, ("old",), id="class_body"),
        pytest.param(OLD + "FOO.ALIASES = ('new',)\n", ("new",), id="assigned"),
        pytest.param(OLD + "NAMES = ('new',)\nFOO.ALIASES: tuple = (*NAMES, 'two')\n", ("new", "two"), id="annotated"),
        pytest.param(OLD + "FOO.ALIASES = ('mid',)\nFOO.ALIASES = ('new',)\n", ("new",), id="assigned_twice"),
        pytest.param(OLD + "FOO.ALIASES = tuple(a for a in ('new',))\n", None, id="computed"),
        pytest.param(OLD + "FOO.ALIASES = OTHER.ALIASES = ('new',)\n", None, id="two_targets"),
        pytest.param(OLD + "FOO.ALIASES += ('new',)\n", None, id="augmented"),
        pytest.param(OLD + "FOO.ALIASES, X = ('new',), 1\n", None, id="unpacked"),
        pytest.param(OLD + "K = FOO\nK.ALIASES = ('new',)\n", None, id="another_name_for_the_class"),
        pytest.param(OLD + "for FOO.ALIASES in [('new',)]:\n    pass\n", None, id="for_target"),
        pytest.param(OLD + "del FOO.ALIASES\n", None, id="del"),
        pytest.param(OLD + "setattr(FOO, 'ALIASES', ('new',))\n", None, id="setattr"),
        pytest.param(OLD + "NAME = 'ALIASES'\nsetattr(FOO, NAME, ('new',))\n", None, id="setattr_by_name"),
        pytest.param(OLD + "type.__setattr__(FOO, 'ALIASES', ('new',))\n", None, id="type_setattr"),
        pytest.param(OLD + "delattr(FOO, 'ALIASES')\n", None, id="delattr"),
        pytest.param(OLD + "if True:\n    FOO.ALIASES = ('new',)\n", None, id="in_if"),
        pytest.param(OLD + "try:\n    FOO.ALIASES = ('new',)\nexcept Exception:\n    pass\n", None, id="in_try"),
        pytest.param(OLD + "def rename():\n    FOO.ALIASES = ('new',)\nrename()\n", None, id="in_function"),
        pytest.param(
            "def rename(cls):\n    cls.ALIASES = ('new',)\n    return cls\n@rename\n" + OLD, None, id="in_decorator"
        ),
        pytest.param("class FOO:\n    ALIASES = ['old']\nFOO.ALIASES.append('new')\n", None, id="list_append"),
        pytest.param("class FOO:\n    ALIASES = ['old']\nFOO.ALIASES[0] = 'new'\n", None, id="list_item"),
        pytest.param(
            "class FOO:\n    ALIASES = ['old']\ngetattr(FOO, 'ALIASES').append('new')\n", None, id="getattr_append"
        ),
        pytest.param(
            "class FOO:\n    ALIASES = {'old'}\nFOO.ALIASES.difference_update({'old'})\n",
            None,
            id="set_difference_update",
        ),
        pytest.param(
            "class FOO:\n    ALIASES = {'old'}\nFOO.ALIASES.intersection_update({'new'})\n",
            None,
            id="set_intersection_update",
        ),
        pytest.param(
            "class FOO:\n    ALIASES = {'old'}\nFOO.ALIASES.symmetric_difference_update({'new'})\n",
            None,
            id="set_symmetric_difference_update",
        ),
        pytest.param(
            OLD + "if getattr(FOO, 'ALIASES', None):\n    setattr(FOO, 'ALIASES', ('new',))\n",
            None,
            id="getattr_then_setattr",
        ),
        # tuple unpacking in the class body, and of a name the aliases use
        pytest.param(
            "class FOO:\n    ALIASES = ('old',)\n    ALIASES, X = ('new',), 1\n", None, id="unpacked_in_class_body"
        ),
        pytest.param("N = ('old',)\nN, X = ('new',), 1\nclass FOO:\n    ALIASES = N\n", None, id="unpacked_name"),
        pytest.param(
            OLD + "    d = {}\n    if d == {}:\n        d[(ALIASES := ('new',))]: int\n", None, id="typed_item"
        ),
        pytest.param(OLD + "    if True:\n        x: (ALIASES := ('new',))\n", None, id="walrus_in_a_type"),
        # other ways to rebind or change them in the class body, and a name the aliases use
        pytest.param(OLD + "    for ALIASES in [('new',)]:\n        pass\n", None, id="for_target_in_class_body"),
        pytest.param(OLD + "    X = (ALIASES := ('new',))\n", None, id="walrus_in_class_body"),
        pytest.param(OLD + "    match ('new',):\n        case ALIASES:\n            pass\n", None, id="match_capture"),
        pytest.param(OLD + "    match ['new']:\n        case [*ALIASES]:\n            pass\n", None, id="match_star"),
        pytest.param(
            OLD + "    match {'new': 1}:\n        case {**ALIASES}:\n            pass\n", None, id="match_mapping"
        ),
        pytest.param(
            OLD + "    try:\n        1 / 0\n    except ZeroDivisionError as ALIASES:\n        pass\n",
            None,
            id="except_as",
        ),
        pytest.param(OLD + "    import string as ALIASES\n", None, id="import_as"),
        pytest.param(OLD + "    async def ALIASES(self):\n        pass\n", None, id="async_def"),
        pytest.param(OLD + "    @property\n    def ALIASES(self):\n        return ('new',)\n", None, id="property"),
        pytest.param("class FOO:\n    ALIASES = ['old']\n    ALIASES.append('new')\n", None, id="append_in_class_body"),
        pytest.param("class FOO:\n    ALIASES = ['old']\n    ALIASES[0] = 'new'\n", None, id="item_in_class_body"),
        pytest.param("class FOO:\n    ALIASES = ['old']\n    del ALIASES[0]\n", None, id="del_item_in_class_body"),
        pytest.param(
            "N = ('old',)\nfor N in [('new',)]:\n    pass\nclass FOO:\n    ALIASES = N\n", None, id="for_target_name"
        ),
        pytest.param("N = ['old']\nN.append('new')\nclass FOO:\n    ALIASES = N\n", None, id="name_append"),
        pytest.param("N = ['old']\nN[0] = 'new'\nclass FOO:\n    ALIASES = N\n", None, id="name_item"),
        # a second class in the file
        pytest.param(OLD + "class BAR:\n    ALIASES = ('bar',)\nBAR.ALIASES = ('new',)\n", ("old",), id="second_class"),
        pytest.param(
            OLD + "class BAR:\n    ALIASES = ('bar',)\nFOO.ALIASES = BAR.ALIASES\n",
            None,
            id="second_class_aliases_used",
        ),
        # inherited aliases follow the base class until the service sets its own
        pytest.param(
            "class B:\n    ALIASES = ('old',)\nclass FOO(B):\n    pass\nB.ALIASES = ('new',)\n", ("new",), id="base_set"
        ),
        pytest.param(
            "class B:\n    ALIASES = ('old',)\nclass FOO(B):\n    pass\nFOO.ALIASES = ('new',)\n",
            ("new",),
            id="service_set_not_base",
        ),
        pytest.param(
            "class B:\n    ALIASES = ('b',)\nclass FOO(B):\n    ALIASES = ('old',)\nB.ALIASES = ('new',)\n",
            ("old",),
            id="base_set_service_has_own",
        ),
        pytest.param(
            "class B:\n    ALIASES = ('old',)\nclass FOO(B):\n    pass\nB.ALIASES += ('new',)\n",
            None,
            id="base_augmented",
        ),
        # neither a type on its own nor reading the aliases changes them
        pytest.param(OLD + "    ALIASES: tuple\n", ("old",), id="only_typed"),
        pytest.param("N = ('old',)\nN: tuple\nclass FOO:\n    ALIASES = N\n", ("old",), id="only_typed_name"),
        pytest.param(
            OLD
            + "    def names(self):\n        return self.ALIASES.index('old'), self.ALIASES[0], getattr(self, 'ALIASES', ())\n",
            ("old",),
            id="only_read",
        ),
    ],
)
def test_aliases_set_after_the_class_are_read_or_unknown(tmp_path: Path, source: str, aliases: tuple | None):
    """The reader returns the aliases Python would give the service, or None: never the ones that were replaced."""
    init = tmp_path / "FOO" / "__init__.py"
    init.parent.mkdir()
    init.write_text(source)
    assert services._extract_aliases_from_source(init, "FOO") == aliases

    if aliases is not None:
        namespace: dict = {}
        exec(source, namespace)  # what Python itself gives the class
        assert namespace["FOO"].ALIASES == aliases


def test_aliases_set_on_a_class_from_a_helper_module_are_unknown(tmp_path: Path):
    init = tmp_path / "FOO" / "__init__.py"
    init.parent.mkdir()
    (init.parent / "impl.py").write_text(OLD)
    init.write_text("from .impl import FOO\n")
    assert services._extract_aliases_from_source(init, "FOO") == ("old",)
    init.write_text("from .impl import FOO\nFOO.ALIASES = ('new',)\n")
    assert services._extract_aliases_from_source(init, "FOO") is None


@pytest.mark.parametrize(
    "change",
    ["FOO.ALIASES = ('NEW',)", "FOO.ALIASES += ('NEW',)", "setattr(FOO, 'ALIASES', ('NEW',))"],
)
def test_an_alias_set_after_the_class_finds_a_service_that_is_not_loaded_yet(
    service_dir: Path, monkeypatch: pytest.MonkeyPatch, change: str
):
    from downstream.downloader.core.api.auth_policy import validate_service

    (service_dir / "FOO" / "__init__.py").write_text(
        "import click\nclass FOO:\n    ALIASES = ('old',)\n    cli = click.Command('cli')\n" + change + "\n"
    )
    group = services.Services(name="dl")
    for look_up in (
        services.Services.get_tag,
        validate_service,
        lambda value: group.get_command(click.Context(group), value).name,
    ):
        services.reload_services(["FOO"])  # drops the copy the last lookup imported
        monkeypatch.setattr(services, "MODULES", {})
        monkeypatch.setattr(services, "ALIASES", {})
        assert look_up("new") == "FOO"


def test_literal_aliases_are_looked_up_without_importing_the_service(
    service_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(services, "MODULES", {})
    monkeypatch.setattr(services, "ALIASES", {})
    (service_dir / "FOO" / "__init__.py").write_text(OLD)
    assert services.Services.get_tag("new") == "new"
    assert services.MODULES == {}
    assert services.Services.get_tag("OLD") == "FOO"


def test_reload_check_never_runs_a_service_whose_aliases_it_cannot_read(service_dir: Path):
    new = service_dir / "NEW"
    new.mkdir()
    (new / "__init__.py").write_text(
        "from pathlib import Path\nPath(__file__).with_name('ran').touch()\n"
        "class NEW:\n    ALIASES = ('old',)\nif True:\n    NEW.ALIASES = ('new-alias',)\n"
    )
    inits = [service_dir / "FOO" / "__init__.py", new / "__init__.py"]
    candidates = services.CandidateServiceMetadata(inits)
    assert candidates.get_tag("old") == "old"
    assert candidates.get_tag("new-alias") == "new-alias"  # unknown: an account must use the tag
    assert candidates.get_tag("new") == "NEW"
    assert not (new / "ran").exists()


def bytecode_of(source: Path) -> Path:
    return Path(importlib.util.cache_from_source(source.resolve())).absolute()


def write_versioned_package(package: Path, version: int, stamp: int) -> list[Path]:
    """A service whose version comes from two helpers; every version has the same size and modification time."""
    tag = package.name
    sources = {
        "__init__.py": f"from .helper import A\nfrom .sub.deep import B\nclass {tag}:\n    VERSION = A, B, {version}\n",
        "helper.py": f"A = {version}\n",
        "sub/__init__.py": "",
        "sub/deep.py": f"B = {version}\n",
    }
    (package / "sub").mkdir(parents=True, exist_ok=True)
    for name, text in sources.items():
        (package / name).write_text(text)
        os.utime(package / name, (stamp, stamp))
    return [package / name for name in sources]


@pytest.mark.parametrize("linked", [False, True], ids=["folder", "linked_folder"])
@pytest.mark.parametrize("prefix", [None, "cache", "svc/FOO/cache", "svc/FOO/__pycache__", ".", "/", "relative"])
def test_reload_drops_only_the_bytecode_of_the_reloaded_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str | None, linked: bool
):
    """Bytecode is checked by whole-second mtime and size, so an equal edit loads only once the old bytecode is gone."""
    real = tmp_path / ("real" if linked else "svc")
    root, stamp = tmp_path / "svc", int(time.time())
    real.mkdir()
    if linked:
        root.symlink_to(real)
    if prefix == "relative":
        monkeypatch.chdir(tmp_path)
    elif prefix:
        prefix = str(tmp_path / prefix)  # "/" stays the root: there the bytecode lies beside the source
    monkeypatch.setattr(sys, "pycache_prefix", prefix)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(config.directories, "services", [str(root)])
    for name in ("SERVICES", "MODULES", "ALIASES", "LOAD_ERRORS", "LOADED_COMMITS"):
        monkeypatch.setattr(services, name, type(getattr(services, name))())

    tags = ("FOO", "FOOBAR")  # two services whose paths share a beginning
    try:
        sources = {tag: write_versioned_package(root / tag, 1, stamp) for tag in tags}
        assert services.reload_services(tags) == []
        outside = tmp_path / "outside.py"
        outside.write_text("")
        py_compile.compile(str(outside))
        kept = [bytecode_of(source) for source in (*sources["FOOBAR"], outside)]
        assert all(path.is_file() for path in (*kept, *map(bytecode_of, sources["FOO"])))

        for tag in tags:
            write_versioned_package(root / tag, 2, stamp)
        assert services.reload_services(["FOO"]) == []
        assert services.MODULES["FOO"].VERSION == (2, 2, 2)
        assert all(path.is_file() for path in (*kept, *sources["FOO"], *sources["FOOBAR"]))
    finally:
        shutil.rmtree(real)
        services.reload_services(tags)


def test_reload_keeps_the_bytecode_behind_a_link_out_of_the_service(service_dir: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "pycache_prefix", None)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "lib.py").write_text("")
    compiled = Path(py_compile.compile(str(shared / "lib.py")))
    (service_dir / "FOO" / "shared").symlink_to(shared)
    assert services.reload_services(["FOO"]) == []
    assert compiled.is_file()

    # A linked bytecode folder isn't the service's own either.
    shutil.rmtree(service_dir / "FOO" / "__pycache__", ignore_errors=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (service_dir / "FOO" / "__pycache__").symlink_to(elsewhere)
    (service_dir / "FOO" / "unused.py").write_text("")  # not imported, so the reload doesn't write its bytecode again
    linked = bytecode_of(service_dir / "FOO" / "unused.py")
    linked.write_bytes(b"another service's")
    assert services.reload_services(["FOO"]) == []
    assert linked.read_bytes() == b"another service's"

    # A linked __init__.py is the service's own, but the folder it lives in isn't.
    (shared / "foo.py").write_text("class FOO:\n    VERSION = 5\n")
    (service_dir / "FOO" / "__init__.py").unlink()
    (service_dir / "FOO" / "__init__.py").symlink_to(shared / "foo.py")
    assert services.reload_services(["FOO"]) == []
    assert services.MODULES["FOO"].VERSION == 5
    assert compiled.is_file()


@pytest.mark.parametrize("linked", ["services", "services/FOO"])
def test_reload_keeps_the_bytecode_behind_a_link_below_the_relocated_cache(
    service_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
):
    (tmp_path / "cache").mkdir()
    (tmp_path / "prefix").symlink_to("cache")  # the prefix itself may be a link, as /tmp is on macOS
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "prefix"))
    helper = service_dir / "FOO" / "sub" / "unused.py"  # not imported, so the reload doesn't write its bytecode again
    helper.parent.mkdir()
    helper.write_text("")
    compiled = bytecode_of(helper)
    compiled.parent.mkdir(parents=True)
    compiled.write_bytes(b"its own")
    assert services.reload_services(["FOO"]) == []
    assert not compiled.exists()

    folder = compiled.parents[1] if linked == "services/FOO" else compiled.parents[2]
    shutil.rmtree(folder)
    (tmp_path / "elsewhere").mkdir()
    folder.symlink_to(tmp_path / "elsewhere")
    compiled.parent.mkdir(parents=True)
    compiled.write_bytes(b"another service's")
    assert services.reload_services(["FOO"]) == []
    assert compiled.read_bytes() == b"another service's"


@pytest.mark.parametrize("prefix", [None, "cache"])
def test_reload_rereads_the_helpers_of_a_service_linked_to_a_folder_with_another_name(
    service_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str | None
):
    monkeypatch.setattr(sys, "pycache_prefix", prefix and str(tmp_path / prefix))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    target, stamp = tmp_path / "checkout", int(time.time())
    target.mkdir()
    shutil.rmtree(service_dir / "FOO")
    (service_dir / "FOO").symlink_to(target)
    for version in (1, 2):  # the same size and modification time
        (target / "__init__.py").write_text("from .helper import V\nclass FOO:\n    VERSION = V\n")
        (target / "helper.py").write_text(f"V = {version}\n")
        os.utime(target / "helper.py", (stamp, stamp))
        assert services.reload_services(["FOO"]) == []
        assert services.MODULES["FOO"].VERSION == version
    assert "downstream.services.checkout" not in sys.modules
