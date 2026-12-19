"""Unit tests for remote git service-repo resolution. No network; only the bytecode tests run a real git."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from downstream.downloader.core import service_repo


@pytest.mark.parametrize(
    "value, expected",
    [
        ("https://github.com/owner/repo", True),
        ("http://example.com/me/svc", True),
        ("git@gitlab.com:me/my-services.git", True),
        ("ssh://git@host/me/svc", True),
        ("me/svc.git", True),
        ("owner/repo", True),
        ("owner/repo@main", True),
        ("/abs/local/path", False),
        ("~/my-local-services", False),
        (123, False),
    ],
)
def test_is_repo_spec(value, expected):
    assert service_repo.is_repo_spec(value) is expected


def test_is_repo_spec_existing_path_wins(tmp_path):
    # an owner/repo-looking value that exists locally is a path, not a repo
    local = tmp_path / "owner" / "repo"
    local.mkdir(parents=True)
    assert service_repo.is_repo_spec(str(local)) is False


@pytest.mark.parametrize(
    "spec, url, branch, dest",
    [
        ("owner/repo@main", "https://github.com/owner/repo", "main", "github.com__owner__repo"),
        ("owner/repo", "https://github.com/owner/repo", None, "github.com__owner__repo"),
        ("git@gitlab.com:me/my-services.git", "git@gitlab.com:me/my-services.git", None, "gitlab.com__me__my-services"),
        ("https://github.com/a/b", "https://github.com/a/b", None, "github.com__a__b"),
    ],
)
def test_parse_spec(spec, url, branch, dest):
    assert service_repo.parse_spec(spec) == (url, branch, dest)


def test_clone_invokes_git(monkeypatch, tmp_path):
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    monkeypatch.setattr(service_repo, "repos_base", lambda: tmp_path)

    calls = []

    def fake_run(args, **kw):
        calls.append(args)
        (tmp_path / "github.com__owner__repo").mkdir(parents=True, exist_ok=True)  # simulate clone output
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(service_repo.subprocess, "run", fake_run)

    dest = service_repo.resolve_service_repo("owner/repo@main")
    assert dest == tmp_path / "github.com__owner__repo"
    assert calls[0][:4] == ["git", "clone", "--depth", "1"]
    assert "-b" in calls[0] and "main" in calls[0]
    assert service_repo.stamp_for(dest).exists()  # stamp written (beside the clone, not inside)


def test_clone_missing_git_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(service_repo.binaries, "Git", None)
    monkeypatch.setattr(service_repo, "repos_base", lambda: tmp_path)
    assert service_repo.resolve_service_repo("a/b") is None


def test_fresh_clone_skips_pull(monkeypatch, tmp_path):
    dest = tmp_path / "github.com__a__b"
    dest.mkdir(parents=True)
    service_repo.stamp_for(dest).write_text(str(time.time()))
    monkeypatch.setattr(service_repo, "repos_base", lambda: tmp_path)
    monkeypatch.setattr(
        service_repo.subprocess, "run", lambda *a, **k: pytest.fail("git should not run for a fresh clone")
    )
    assert service_repo.resolve_service_repo("a/b") == dest


def git_stub(porcelain=b"", ahead=b"0"):
    """Fake subprocess.run for git: dirty checks return given output, pull succeeds."""

    def run(args, **kw):
        sub = args[3] if len(args) > 3 else ""
        if sub == "status":
            return subprocess.CompletedProcess(args, 0, porcelain, b"")
        if sub == "rev-list":
            return subprocess.CompletedProcess(args, 0, ahead, b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")  # pull

    return run


def test_is_dirty_uncommitted(monkeypatch):
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    monkeypatch.setattr(service_repo.subprocess, "run", git_stub(porcelain=b" M EXAMPLE/__init__.py\n"))
    assert service_repo.is_dirty(Path("/x")) is True


def test_is_dirty_commits_ahead(monkeypatch):
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    monkeypatch.setattr(service_repo.subprocess, "run", git_stub(porcelain=b"", ahead=b"2"))
    assert service_repo.is_dirty(Path("/x")) is True


def test_is_dirty_clean(monkeypatch):
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    monkeypatch.setattr(service_repo.subprocess, "run", git_stub(porcelain=b"", ahead=b"0"))
    assert service_repo.is_dirty(Path("/x")) is False


def test_auto_refresh_refuses_dirty_clone(monkeypatch, tmp_path):
    """Auto path (force=False): a stale clone with local edits raises instead of clobbering."""
    dest = tmp_path / "github.com__a__b"
    dest.mkdir(parents=True)
    service_repo.stamp_for(dest).write_text("0")  # stale → refresh due
    monkeypatch.setattr(service_repo, "repos_base", lambda: tmp_path)
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    monkeypatch.setattr(service_repo.subprocess, "run", git_stub(porcelain=b" M f\n"))
    with pytest.raises(service_repo.DirtyServiceRepo) as ei:
        service_repo.resolve_service_repo("a/b")
    assert ei.value.path == dest


def test_manual_refresh_force_overwrites(monkeypatch, tmp_path):
    """Force path (services_repo_force): hard-resets a stale clone, never raises; leaves a fresh clone alone."""
    dest = tmp_path / "github.com__a__b"
    dest.mkdir(parents=True)
    monkeypatch.setattr(service_repo, "repos_base", lambda: tmp_path)
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    calls = []
    monkeypatch.setattr(
        service_repo.subprocess,
        "run",
        lambda args, **kw: (calls.append(args[3]), subprocess.CompletedProcess(args, 0, b"", b""))[1],
    )
    assert service_repo.resolve_service_repo("a/b", force=True) == dest
    assert "fetch" in calls and "reset" in calls  # force-sync ran
    assert "status" not in calls  # no dirty gate on the force path
    calls.clear()
    service_repo.write_stamp(service_repo.stamp_for(dest))  # fresh stamp, inside the TTL
    assert service_repo.resolve_service_repo("a/b", force=True) == dest
    assert calls == []  # no network before the TTL expires


def test_changed_services_groups_by_top_dir(monkeypatch):
    monkeypatch.setattr(service_repo.binaries, "Git", "git")

    def run(args, **kw):
        if "--name-status" in args:
            out = b"A\tNEW/__init__.py\nM\tOLD/__init__.py\nM\tOLD/config.yaml\nD\tGONE/__init__.py\n"
        else:
            out = b""
        return subprocess.CompletedProcess(args, 0, out, b"")

    monkeypatch.setattr(service_repo.subprocess, "run", run)
    lines = service_repo.changed_services(Path("/x"), "aaa", "bbb")
    assert lines == ["-GONE", "+NEW", "~OLD"]


def test_local_dirty_services_lists_edited_dirs(monkeypatch):
    monkeypatch.setattr(service_repo.binaries, "Git", "git")
    monkeypatch.setattr(
        service_repo.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a, 0, b"EXAMPLE/__init__.py\nEXAMPLE/config.yaml\nDEMO/__init__.py\n", b""
        ),
    )
    assert service_repo.local_dirty_services(Path("/x")) == ["DEMO", "EXAMPLE"]


def test_refresh_reports_discarded_local_edits(monkeypatch, tmp_path):
    """Force refresh with no upstream advance still reports the local edits it wiped."""
    dest = tmp_path / "github.com__a__b"
    dest.mkdir(parents=True)
    monkeypatch.setattr(service_repo, "repos_base", lambda: tmp_path)
    monkeypatch.setattr(service_repo.binaries, "Git", "git")

    def run(args, **kw):
        if "diff" in args and "--name-only" in args:
            return subprocess.CompletedProcess(args, 0, b"EXAMPLE/__init__.py\n", b"")  # local edit present
        if "rev-parse" in args:
            return subprocess.CompletedProcess(args, 0, b"samehead\n", b"")  # upstream did not advance
        return subprocess.CompletedProcess(args, 0, b"", b"")  # fetch/reset/diff

    monkeypatch.setattr(service_repo.subprocess, "run", run)
    _, changes = service_repo.refresh_repo("a/b")
    assert changes == ["!EXAMPLE"]


@pytest.fixture
def bytecode_clone(tmp_path):
    """A clone of a repo that commits a ``.pyc``, with that ``.pyc`` rewritten as an import does."""
    git = service_repo.binaries.Git
    if not git:
        pytest.skip("git not found")
    upstream, dest = tmp_path / "upstream", tmp_path / "clone"
    (upstream / "EXAMPLE" / "__pycache__").mkdir(parents=True)
    (upstream / "EXAMPLE" / "__init__.py").write_text("X = 1\n")
    (upstream / "EXAMPLE" / "__pycache__" / "__init__.cpython-312.pyc").write_bytes(b"old")

    def run(*args: str, cwd: Path = upstream) -> None:
        subprocess.run(
            [git, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
        )

    run("init", "-q", "-b", "main")
    run("add", "-A")
    run("commit", "-qm", "init")
    run("clone", "-q", str(upstream), str(dest), cwd=tmp_path)
    (dest / "EXAMPLE" / "__pycache__" / "__init__.cpython-312.pyc").write_bytes(b"rewritten")
    return upstream, dest, run


def test_rewritten_bytecode_does_not_block_pull(bytecode_clone, tmp_path):
    upstream, dest, run = bytecode_clone
    assert service_repo.is_dirty(dest) is False
    assert service_repo.local_dirty_services(dest) == []
    (upstream / "EXAMPLE" / "__init__.py").write_text("X = 2\n")
    (upstream / "EXAMPLE" / "__pycache__" / "__init__.cpython-312.pyc").write_bytes(b"new")
    run("commit", "-qam", "update")
    service_repo.pull(dest, tmp_path / "stamp")
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = 2\n"


def test_source_edit_still_dirty_beside_bytecode(bytecode_clone):
    _, dest, _ = bytecode_clone
    (dest / "EXAMPLE" / "__init__.py").write_text("X = 3\n")
    assert service_repo.is_dirty(dest) is True
    assert service_repo.local_dirty_services(dest) == ["EXAMPLE"]


def test_untracked_bytecode_does_not_block_pull(bytecode_clone, tmp_path):
    upstream, dest, run = bytecode_clone
    (dest / "EXAMPLE" / "__pycache__" / "__init__.cpython-314.pyc").write_bytes(b"local")
    (dest / "OTHER").mkdir()
    (dest / "OTHER" / "__init__.py").write_text("")
    (dest / "OTHER" / "__init__.cpython-314-x86_64-linux-gnu.so").write_bytes(b"compiled")
    (upstream / "EXAMPLE" / "__init__.py").write_text("X = 2\n")
    (upstream / "EXAMPLE" / "__pycache__" / "__init__.cpython-314.pyc").write_bytes(b"upstream")
    run("add", "-A")
    run("commit", "-qm", "update")
    service_repo.pull(dest, tmp_path / "stamp")
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = 2\n"
    assert (dest / "OTHER" / "__init__.cpython-314-x86_64-linux-gnu.so").read_bytes() == b"compiled"


def test_repos_base_skips_builtin_and_falls_back_to_data(monkeypatch, tmp_path):
    from downstream.downloader.core.config import Config, config

    data_dir = tmp_path / "data"
    monkeypatch.setattr(config.directories, "data", data_dir)
    monkeypatch.setattr(config.directories, "services", [Config._Directories.builtin_services])
    assert service_repo.repos_base() == data_dir / "services_repos"


def test_repos_base_uses_first_override_services_dir(monkeypatch, tmp_path):
    from downstream.downloader.core.config import Config, config

    override_dir = tmp_path / "custom_services"
    monkeypatch.setattr(config.directories, "services", [override_dir, Config._Directories.builtin_services])
    assert service_repo.repos_base() == override_dir / "_repos"


@pytest.fixture
def upstream(tmp_path):
    """A local upstream repo with one service, its ``file://`` spec, and a helper that commits a new revision."""
    git = service_repo.binaries.Git
    if not git:
        pytest.skip("git not found")
    repo = tmp_path / "svc.git"
    (repo / "EXAMPLE").mkdir(parents=True)
    (repo / "EXAMPLE" / "__init__.py").write_text("X = 1\n")

    def run(*args: str) -> None:
        subprocess.run(
            [git, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    def commit(text: str, path: str = "EXAMPLE/__init__.py") -> str:
        (repo / path).write_text(text)
        run("add", "-A")
        run("commit", "-qm", text)
        return service_repo.head(repo)

    run("init", "-q", "-b", "main")
    run("add", "-A")
    run("commit", "-qm", "init")
    spec = f"file://{repo}"
    data = tmp_path / "data"
    base = data / "services_repos"
    return SimpleNamespace(
        spec=spec, repo=repo, data=data, base=base, dest=base / service_repo.parse_spec(spec)[2], commit=commit
    )


def live_clone(up) -> Path:
    """A live clone with no fetch stamp, so the TTL treats it as stale."""
    service_repo.shallow_clone(up.spec, None, up.dest)
    return up.dest


def staging_dirs(up) -> list[Path]:
    return list(up.base.glob(f"{service_repo.STAGING_PREFIX}*"))


@pytest.mark.parametrize("force", [False, True])
def test_staged_reload_validates_and_loads_untracked_services(upstream, monkeypatch, force):
    import downstream.services as services_pkg
    from downstream.downloader.core import services
    from downstream.downloader.core.api.auth_policy import validate_server_accounts
    from downstream.downloader.core.config import config

    upstream.commit("IGNORED/\n", ".gitignore")
    dest = live_clone(upstream)
    for tag, alias in (("HANDMADE", "by-hand"), ("IGNORED", "private")):
        (dest / tag).mkdir()
        (dest / tag / "__init__.py").write_text(
            "from pathlib import Path\nPath(__file__).with_name('loaded').touch()\n"
            f"class {tag}:\n    ALIASES = ('{alias}',)\n"
        )
    upstream.commit("X = 2\n")

    directories = SimpleNamespace(services=[upstream.spec], data=upstream.data, cookies=upstream.data / "cookies")
    accounts = {key: {"main": "us"} for key in ("by-hand", "HANDMADE", "handmade", "private")}
    creds = {tag: {"main": "u:p"} for tag in ("HANDMADE", "IGNORED")}
    cfg = SimpleNamespace(directories=directories, serve={"server_accounts": accounts}, credentials=creds)
    staging = service_repo.StagedServiceRepos()
    staging.stage(directories.services, data_dir=directories.data, force=force)
    metadata = services.CandidateServiceMetadata.for_server_accounts(directories, cfg.serve, staged=staging.overrides)
    assert validate_server_accounts(cfg, candidate_services=metadata) == accounts
    assert not list(dest.glob("*/loaded"))
    staging.promote()
    staging.commit()
    staging.cleanup()

    monkeypatch.setattr(config.directories, "services", directories.services)
    monkeypatch.setattr(config.directories, "data", directories.data)
    for name in ("SERVICES", "SHADOWED", "LOAD_ERRORS", "MODULES", "ALIASES", "LOADED_COMMITS"):
        monkeypatch.setattr(services, name, getattr(services, name).copy())
    try:
        assert services.reload_services(creds) == []
        assert services.MODULES["HANDMADE"].ALIASES == ("by-hand",)
        assert services.MODULES["IGNORED"].ALIASES == ("private",)
    finally:
        for tag in creds:
            sys.modules.pop(f"downstream.services.{tag}", None)
            if hasattr(services_pkg, tag):
                delattr(services_pkg, tag)


@pytest.fixture
def handmade(upstream, tmp_path, monkeypatch):
    """HANDMADE, added by hand to a live clone and running from it, and a helper that runs the engine's reload."""
    import asyncio

    import yaml

    import downstream.services as services_pkg
    from downstream.downloader.core import config as config_module
    from downstream.downloader.core import services
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine

    local = tmp_path / "local"  # the first local dir holds the clones
    dest = upstream.dest = local / "_repos" / upstream.dest.name
    (upstream.repo / "EXAMPLE" / "__init__.py").unlink()  # a reload would re-import the built-in service's module
    upstream.commit("1\n", "README")
    live_clone(upstream)
    init = dest / "HANDMADE" / "__init__.py"
    init.parent.mkdir()
    init.write_text("class HANDMADE:\n    ALIASES = ('v1',)\n")

    for name in ("SERVICES", "SHADOWED", "LOAD_ERRORS", "MODULES", "ALIASES", "LOADED_COMMITS"):
        monkeypatch.setattr(services, name, type(getattr(services, name))())
    cfg_file = tmp_path / "downstream.yaml"
    monkeypatch.setattr(config_module, "get_config_path", lambda: cfg_file)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    monkeypatch.setattr(get_session_store(), "list", lambda: [])
    directories = {"services": [str(local), upstream.spec], **{n: str(tmp_path / n) for n in ("cache", "cookies")}}

    def reload(alias: str, *, force: bool = False) -> tuple[str, ...]:
        """Reload with a server account under ``alias``, the clone being stale; returns the re-imported tags."""
        service_repo.stamp_for(dest).unlink(missing_ok=True)
        cfg = {
            "directories": directories,
            "services_repo_force": force,
            "credentials": {"HANDMADE": {"main": "u:p"}},
            "serve": {"server_accounts": {alias: {"main": "us"}}},
        }
        cfg_file.write_text(yaml.safe_dump(cfg))
        return asyncio.run(EmbeddedEngine().system.reload()).changed_services

    live_config = dict(config_module.config.__dict__)
    builtin = config_module.config.directories.builtin_services  # every config adds it, so a reload finds it unchanged
    monkeypatch.setattr(config_module.config.directories, "services", [*directories["services"], builtin])
    try:
        assert services.reload_services(["HANDMADE"]) == []
        assert services.LOADED_COMMITS["HANDMADE"] == service_repo.head(dest)
        yield SimpleNamespace(init=init, reload=reload)
    finally:
        config_module.config.__dict__.clear()
        config_module.config.__dict__.update(live_config)
        sys.modules.pop("downstream.services.HANDMADE", None)
        if hasattr(services_pkg, "HANDMADE"):
            delattr(services_pkg, "HANDMADE")


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("edit", "loads", "refused"),
    [
        ("class HANDMADE:\n    ALIASES = ('v2',)\n", "v2", "v1"),
        ("class HANDMADE(:\n", "v1", "v2"),  # the import fails, so the running module stays
    ],
    ids=["renamed_alias", "broken"],
)
def test_staged_reload_checks_an_edited_untracked_service_as_it_will_load(
    upstream, handmade, force, edit, loads, refused
):
    from downstream.downloader.core import services
    from downstream.downloader.core.engine import EngineError

    handmade.init.write_text(edit)
    for revision in ("2\n", "3\n"):  # after the first, a failed import still runs from an older commit
        upstream.commit(revision, "README")
        running = services.MODULES["HANDMADE"]
        with pytest.raises(EngineError, match=f"server_accounts.{refused}"):
            handmade.reload(refused, force=force)
        assert services.MODULES["HANDMADE"] is running
        assert handmade.reload(loads, force=force) == ("HANDMADE",)
        assert services.ALIASES["HANDMADE"] == (loads,)


def test_staged_reload_back_to_the_loaded_commit_checks_the_running_aliases(upstream, handmade):
    from downstream.downloader.core import services
    from downstream.downloader.core.engine import EngineError

    upstream.commit("2\n", "README")
    service_repo.force_sync(upstream.dest, service_repo.stamp_for(upstream.dest))  # re-imports no untracked service
    subprocess.run(
        [str(service_repo.binaries.Git), "-C", str(upstream.repo), "reset", "-q", "--hard", "@~"], check=True
    )
    handmade.init.write_text("class HANDMADE:\n    ALIASES = ('v2',)\n")

    with pytest.raises(EngineError, match="server_accounts.v2"):
        handmade.reload("v2")
    assert handmade.reload("v1") == ()
    assert services.ALIASES["HANDMADE"] == ("v1",)


@pytest.fixture
def running(upstream, monkeypatch):
    """Pretend one service runs from a path, then ask which tag a staged reload gives an alias."""
    from downstream.downloader.core import services

    def resolve(alias: str, entries: list[str], loaded_from: Path, *, commit: str | None = None) -> str:
        tag = loaded_from.parent.name
        monkeypatch.setattr(services, "SERVICES", [loaded_from])
        monkeypatch.setattr(services, "MODULES", {tag: object()})
        monkeypatch.setattr(services, "ALIASES", {tag: ("running",)})
        monkeypatch.setattr(services, "LOADED_COMMITS", {tag: commit} if commit else {})
        directories = SimpleNamespace(services=entries, data=upstream.data)
        staging = service_repo.StagedServiceRepos()
        staging.stage(entries, data_dir=upstream.data)
        try:
            assert staging.overrides
            metadata = services.CandidateServiceMetadata.from_directories(directories, staged=staging.overrides)
            return metadata.get_tag(alias)
        finally:
            staging.cleanup()

    return resolve


def test_staged_reload_does_not_mix_up_another_repo_with_the_same_folder_name(upstream, running, tmp_path):
    live_clone(upstream)
    mine = tmp_path / "mine" / upstream.dest.name  # a clone made by hand, listed by its path
    subprocess.run([str(service_repo.binaries.Git), "clone", "-q", str(upstream.repo), str(mine)], check=True)
    init = mine / "EXAMPLE" / "__init__.py"
    init.write_text("class EXAMPLE:\n    ALIASES = ('edited',)\n")  # its commit stays, so a reload keeps what runs
    upstream.commit("X = 2\n")
    entries, commit = [str(mine), upstream.spec], service_repo.head(mine)

    assert running("running", entries, init, commit=commit) == "EXAMPLE"
    assert running("edited", entries, init, commit=commit) == "edited"


def test_staged_reload_does_not_give_an_added_service_the_aliases_of_the_one_it_replaces(upstream, running, tmp_path):
    added = live_clone(upstream) / "HANDMADE" / "__init__.py"
    replaced = tmp_path / "local" / "HANDMADE" / "__init__.py"
    for init in (added, replaced):
        init.parent.mkdir(parents=True)
        init.write_text("class HANDMADE:\n    ALIASES = tuple(name for name in ['computed'])\n")
    upstream.commit("X = 2\n")

    assert running("running", [upstream.spec], replaced) == "running"
    assert running("running", [upstream.spec], added) == "HANDMADE"  # it may fail to import, and so keep running


def test_staged_discovery_leaves_out_a_service_removed_while_git_lists_the_files(upstream, monkeypatch):
    from downstream.downloader.core import services

    removed = live_clone(upstream) / "HANDMADE" / "__init__.py"
    removed.parent.mkdir()
    removed.touch()
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    real_git = service_repo._run_git

    def remove_then_list(args, **kwargs):
        removed.unlink(missing_ok=True)
        return real_git(args, **kwargs)

    monkeypatch.setattr(service_repo, "_run_git", remove_then_list)
    found = services.discover_candidate_service_paths([upstream.spec], data_dir=upstream.data, staged=staging.overrides)
    staging.cleanup()

    assert [path.parent.name for path in found] == ["EXAMPLE"]


def test_staged_discovery_works_beside_a_tracked_service_it_cannot_read(upstream):
    from downstream.downloader.core import services

    dest = live_clone(upstream)
    (dest / "HANDMADE").mkdir()
    (dest / "HANDMADE" / "__init__.py").touch()
    shutil.rmtree(dest / "EXAMPLE")
    (dest / "EXAMPLE").symlink_to("EXAMPLE")  # leads only to itself
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    found = services.discover_candidate_service_paths([upstream.spec], data_dir=upstream.data, staged=staging.overrides)
    staging.cleanup()

    assert sorted(path.parent.name for path in found) == ["EXAMPLE", "HANDMADE"]


@pytest.mark.parametrize("force", [False, True])
def test_staged_discovery_offers_the_services_promotion_keeps(upstream, tmp_path, force):
    from downstream.downloader.core import services

    local = tmp_path / "local"  # the first local dir holds the clones
    upstream.dest = local / "_repos" / upstream.dest.name
    upstream.commit("IGNORED/\n", ".gitignore")
    dest = live_clone(upstream)
    for root in (dest / "LOCAL", dest / "IGNORED", dest / "NESTED", local / "LOCAL"):
        root.mkdir()
        (root / "__init__.py").touch()
    git = str(service_repo.binaries.Git)
    subprocess.run([git, "init", "-q", str(dest / "NESTED")], check=True)  # a service cloned in by hand
    (dest / "HARDLINK").mkdir()
    (dest / "HARDLINK" / "__init__.py").hardlink_to(dest / "EXAMPLE" / "__init__.py")
    for name in ("EMPTY", "__pycache__", "_private"):
        (dest / name).mkdir()
    (dest / "__pycache__" / "__init__.py").touch()
    (dest / "_private" / "__init__.py").touch()
    (dest / "stray.py").touch()
    (upstream.repo / "EXAMPLE" / "__init__.py").unlink()
    for name in ("LOCAL", "NEW"):
        (upstream.repo / name).mkdir()
    (upstream.repo / "LOCAL" / "README").touch()  # beside the untracked __init__.py, so both stay
    upstream.commit("X = 1\n", "NEW/__init__.py")

    def discover(staged=None) -> list[Path]:
        return services.discover_candidate_service_paths([upstream.spec, str(local)], staged=staged)

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec, str(local)], force=force)
    [staged] = staging.repos
    kept = [dest / tag / "__init__.py" for tag in ("HARDLINK", "IGNORED", "LOCAL", "NESTED")]
    assert discover(staging.overrides) == [*kept, staged.path / "NEW" / "__init__.py"]
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert discover() == [*kept, dest / "NEW" / "__init__.py"]


def test_staged_discovery_skips_hidden_and_linked_services(upstream, tmp_path):
    from downstream.downloader.core import services

    dest = live_clone(upstream)
    outside = tmp_path / "outside"
    for root in (outside, dest / ".hidden"):
        root.mkdir()
        (root / "__init__.py").touch()
    (dest / "LINK").symlink_to(outside, target_is_directory=True)
    (dest / "LINKED_INIT").mkdir()
    (dest / "LINKED_INIT" / "__init__.py").symlink_to(outside / "__init__.py")
    upstream.commit("X = 2\n")

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [staged] = staging.repos
    assert services.discover_candidate_service_paths(
        [upstream.spec], data_dir=upstream.data, staged=staging.overrides
    ) == [staged.path / "EXAMPLE" / "__init__.py"]
    staging.cleanup()


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("tracked", "on_disk"),
    [
        ("FOO/__init__.py", "foo/__init__.py"),
        ("SVC/__INIT__.PY", "SVC/__init__.py"),
        ("CAF\u00c9/__init__.py", "CAFE\u0301/__init__.py"),
    ],
    ids=["folder_case", "file_case", "accent"],
)
def test_staged_discovery_skips_a_tracked_service_the_disk_names_differently(upstream, force, tracked, on_disk):
    from downstream.downloader.core import services

    (upstream.repo / tracked).parent.mkdir()
    upstream.commit("X = 1\n", tracked)
    dest = live_clone(upstream)
    (dest / tracked).parent.rename((dest / on_disk).parent)
    if not ((dest / tracked).exists() and (dest / on_disk).exists()):
        pytest.skip("on this disk the two names are different files")
    (upstream.repo / tracked).unlink()
    upstream.commit("X = 2\n")

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data, force=force)
    [staged] = staging.repos
    assert services.discover_candidate_service_paths(
        [upstream.spec], data_dir=upstream.data, staged=staging.overrides
    ) == [staged.path / "EXAMPLE" / "__init__.py"]
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert not (dest / on_disk).exists()


def test_staged_discovery_skips_an_added_service_a_forced_promotion_removes(upstream):
    from downstream.downloader.core import services

    dest = live_clone(upstream)
    (dest / "ADDED").mkdir()
    (dest / "ADDED" / "__init__.py").touch()
    subprocess.run([str(service_repo.binaries.Git), "-C", str(dest), "add", "ADDED"], check=True)
    (dest / "EXAMPLE" / "__init__.py").unlink()  # still tracked, and put back by the promotion
    upstream.commit("X = 2\n")

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data, force=True)
    [staged] = staging.repos
    assert services.discover_candidate_service_paths(
        [upstream.spec], data_dir=upstream.data, staged=staging.overrides
    ) == [staged.path / "EXAMPLE" / "__init__.py"]
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert not (dest / "ADDED").exists()


def test_staged_discovery_leaves_out_live_services_when_git_cannot_list_them(upstream, caplog):
    from downstream.downloader.core import services

    dest = live_clone(upstream)
    (dest / "LOCAL").mkdir()
    (dest / "LOCAL" / "__init__.py").touch()
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [staged] = staging.repos
    (dest / ".git" / "index").write_text("not an index")

    assert services.discover_candidate_service_paths(
        [upstream.spec], data_dir=upstream.data, staged=staging.overrides
    ) == [staged.path / "EXAMPLE" / "__init__.py"]
    assert "could not list the untracked services" in caplog.text
    staging.cleanup()


@pytest.mark.parametrize(
    ("force", "ignored", "refused"),
    [
        (False, False, True),
        (True, False, False),
        (False, True, False),
        (True, True, False),
    ],  # git replaces ignored files
)
@pytest.mark.parametrize("replacement", ["package", "file", "link", "init_directory"])
def test_staged_commit_that_tracks_an_untracked_service_wins(upstream, force, ignored, refused, replacement):
    from downstream.downloader.core import services

    if ignored:
        upstream.commit("BOTH\n", ".gitignore")
    dest = live_clone(upstream)
    init = dest / "BOTH" / "__init__.py"
    init.parent.mkdir()
    init.write_text("class BOTH:\n    ALIASES = ('local',)\n")
    (upstream.repo / ".gitignore").unlink(missing_ok=True)
    if replacement == "package":
        (upstream.repo / "BOTH").mkdir()
        upstream.commit("class BOTH:\n    ALIASES = ('upstream',)\n", "BOTH/__init__.py")
    elif replacement == "file":
        upstream.commit("now a file\n", "BOTH")
    elif replacement == "link":
        (upstream.repo / "BOTH").symlink_to("nowhere")
        upstream.commit("now a link\n", "README")
    else:
        (upstream.repo / "BOTH" / "__init__.py").mkdir(parents=True)
        upstream.commit("now a directory\n", "BOTH/__init__.py/README")
    directories = SimpleNamespace(services=[upstream.spec], data=upstream.data)

    def resolved(staged=None) -> list[str]:
        metadata = services.CandidateServiceMetadata.from_directories(directories, staged=staged)
        return [metadata.get_tag(name) for name in ("both", "upstream", "local")]

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data, force=force)
    theirs = ["BOTH", "BOTH", "local"] if replacement == "package" else ["both", "upstream", "local"]
    assert resolved(staging.overrides) == theirs
    if refused:
        with pytest.raises(service_repo.PromotionError):
            staging.promote()
        staging.cleanup()
        assert resolved() == ["BOTH", "upstream", "BOTH"]  # the live clone is as it was
    else:
        staging.promote()
        staging.commit()
        staging.cleanup()
        assert resolved() == theirs


def test_stage_new_spec_then_promote_pins_the_staged_commit(upstream, monkeypatch):
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [staged] = staging.repos
    assert not upstream.dest.exists()  # staging never creates the live clone
    assert staging.overrides == {upstream.dest.name: staged.path}
    assert (staged.path / "EXAMPLE" / "__init__.py").read_text() == "X = 1\n"

    upstream.commit("X = 2\n")  # upstream moves on after validation
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert service_repo.head(upstream.dest) == staged.sha
    assert staging_dirs(upstream) == []

    # discovery after promotion keeps the staged commit: the fresh stamp skips the network
    monkeypatch.setattr(service_repo, "repos_base", lambda: upstream.base)
    assert service_repo.resolve_service_repo(upstream.spec) == upstream.dest
    assert (upstream.dest / "EXAMPLE" / "__init__.py").read_text() == "X = 1\n"


def test_stage_stale_clone_leaves_it_alone_until_promotion(upstream):
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    (dest / "notes.txt").write_text("mine")  # untracked: must survive promotion
    new = upstream.commit("X = 2\n")

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [staged] = staging.repos
    assert staged.sha == new
    assert service_repo.head(dest) == old
    assert service_repo.upstream_ref(dest) == "refs/remotes/origin/main"
    assert not service_repo.stamp_for(dest).exists()

    upstream.commit("X = 3\n")
    staging.promote()
    assert not service_repo.stamp_for(dest).exists()  # stamped only once the reload commits
    staging.commit()
    staging.cleanup()
    assert service_repo.head(dest) == new
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = 2\n"
    assert (dest / "notes.txt").read_text() == "mine"
    assert service_repo.is_dirty(dest) is False  # the upstream ref moved with HEAD
    assert not service_repo.is_stale(service_repo.stamp_for(dest), service_repo.DEFAULT_TTL)
    assert staging_dirs(upstream) == []


def test_stage_skips_fresh_and_dirty_clones(upstream):
    dest = live_clone(upstream)
    upstream.commit("X = 2\n")
    service_repo.write_stamp(service_repo.stamp_for(dest))
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    assert staging.repos == [] and staging.root is None
    assert staging_dirs(upstream) == []

    service_repo.stamp_for(dest).unlink()
    (dest / "EXAMPLE" / "__init__.py").write_text("X = local\n")
    staging.stage([upstream.spec], data_dir=upstream.data)
    assert staging.repos == []  # promotion would refuse it, so validation reads the live clone

    staging.stage([upstream.spec], data_dir=upstream.data, force=True)
    [staged] = staging.repos
    assert staged.force is True
    staging.cleanup()
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = local\n"

    # services_repo_force promotion discards the local edit, as force_sync does
    staging.stage([upstream.spec], data_dir=upstream.data, force=True)
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert service_repo.head(dest) == staged.sha
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = 2\n"


def test_cleanup_without_promotion_leaves_live_state_untouched(upstream):
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec, "file:///nowhere/missing.git"], data_dir=upstream.data)
    assert len(staging.repos) == 1  # the failed clone is skipped, not left half-cloned
    staging.cleanup()
    assert service_repo.head(dest) == old
    assert not service_repo.stamp_for(dest).exists()
    assert staging_dirs(upstream) == []


def test_promotion_refuses_a_clone_dirtied_after_staging(upstream):
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [staged] = staging.repos
    (dest / "EXAMPLE" / "__init__.py").write_text("X = local\n")

    with pytest.raises(service_repo.DirtyServiceRepo):
        service_repo.promote_staged_repo(staged)
    with pytest.raises(service_repo.PromotionError, match="local changes"):
        staging.promote()  # the reload fails instead of applying a config validated against another revision
    staging.cleanup()
    assert service_repo.head(dest) == old
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = local\n"
    assert not service_repo.stamp_for(dest).exists()


def test_promotion_keeps_an_untracked_file_the_staged_commit_tracks(upstream):
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    (dest / "notes.txt").write_text("mine")
    upstream.commit("theirs\n", "notes.txt")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)

    with pytest.raises(service_repo.PromotionError, match="notes.txt"):
        staging.promote()
    staging.cleanup()
    assert service_repo.head(dest) == old
    assert (dest / "notes.txt").read_text() == "mine"
    assert service_repo.is_dirty(dest) is False  # the upstream ref did not move either
    assert not service_repo.stamp_for(dest).exists()

    staging.stage([upstream.spec], data_dir=upstream.data, force=True)
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert (dest / "notes.txt").read_text() == "theirs\n"


def test_promotion_refuses_a_clone_whose_head_moved_after_staging(upstream):
    dest = live_clone(upstream)
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    newer = upstream.commit("X = 3\n")
    subprocess.run([str(service_repo.binaries.Git), "-C", str(dest), "pull", "-q", "--ff-only"], check=True)

    with pytest.raises(service_repo.PromotionError, match="changed"):
        staging.promote()
    staging.cleanup()
    assert service_repo.head(dest) == newer  # never rolled back to the older staged revision


def test_failed_upstream_ref_update_puts_the_clone_head_back(upstream):
    """The reset already moved HEAD when update-ref fails, and the caller never gets this clone's undo."""
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    old_upstream = service_repo.head_of(dest, "refs/remotes/origin/main")
    upstream.commit("X = 2\n")
    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    lock = dest / ".git" / "refs" / "remotes" / "origin" / "main.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")  # another git process holds the upstream ref

    with pytest.raises(service_repo.PromotionError, match=dest.name):
        staging.promote()
    assert service_repo.head(dest) == old
    assert (dest / "EXAMPLE" / "__init__.py").read_text() == "X = 1\n"
    assert service_repo.head_of(dest, "refs/remotes/origin/main") == old_upstream
    lock.unlink()
    staging.cleanup()
    assert service_repo.head(dest) == old
    assert service_repo.is_dirty(dest) is False


def test_failed_or_uncommitted_promotion_puts_every_clone_back(upstream, tmp_path):
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    old_upstream = service_repo.head_of(dest, "refs/remotes/origin/main")
    upstream.commit("X = 2\n")
    other_repo = tmp_path / "other.git"
    subprocess.run([str(service_repo.binaries.Git), "clone", "-q", upstream.spec, str(other_repo)], check=True)
    other_spec = f"file://{other_repo}"
    other_dest = upstream.base / service_repo.parse_spec(other_spec)[2]

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec, other_spec], data_dir=upstream.data)
    assert [s.dest for s in staging.repos] == [dest, other_dest]
    # the second repo fails: the first, already promoted, goes back
    staging.repos[1] = service_repo.StagedServiceRepo(spec=other_spec, dest=other_dest, path=tmp_path / "gone", sha="0")
    with pytest.raises(service_repo.PromotionError, match=other_dest.name):
        staging.promote()
    assert service_repo.head(dest) == old
    assert service_repo.head_of(dest, "refs/remotes/origin/main") == old_upstream
    assert not other_dest.exists()
    staging.cleanup()

    # promoted but never committed (the config was rejected): cleanup puts both back
    staging.stage([upstream.spec, other_spec], data_dir=upstream.data)
    staging.promote()
    assert other_dest.exists() and service_repo.head(dest) != old
    staging.cleanup()
    assert service_repo.head(dest) == old
    assert service_repo.head_of(dest, "refs/remotes/origin/main") == old_upstream
    assert service_repo.is_dirty(dest) is False
    assert not other_dest.exists()
    assert not service_repo.stamp_for(dest).exists() and not service_repo.stamp_for(other_dest).exists()
    assert staging_dirs(upstream) == []


def test_unchanged_stale_clone_validates_against_the_live_aliases(upstream, monkeypatch):
    """An expired stamp with no upstream change keeps the aliases the loaded service computed at import."""
    from downstream.downloader.core import services as services_mod

    dest = live_clone(upstream)
    loaded = dest / "EXAMPLE" / "__init__.py"  # declares no ALIASES that static extraction could read
    monkeypatch.setattr(services_mod, "SERVICES", [loaded])
    monkeypatch.setattr(services_mod, "MODULES", {"EXAMPLE": object()})
    monkeypatch.setattr(services_mod, "ALIASES", {"EXAMPLE": ("computed",)})
    monkeypatch.setattr(services_mod, "LOADED_COMMITS", {"EXAMPLE": service_repo.head(dest)})
    directories = SimpleNamespace(services=[upstream.spec], data=upstream.data)
    serve = {"server_accounts": {"computed": {"p1": "us"}}}

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [staged] = staging.repos
    assert staged.sha == staged.live_head
    assert staging.overrides == {}
    metadata = services_mod.CandidateServiceMetadata.for_server_accounts(directories, serve, staged=staging.overrides)
    assert metadata is not None and metadata.get_tag("computed") == "EXAMPLE"
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert service_repo.head(dest) == staged.sha
    assert not service_repo.is_stale(service_repo.stamp_for(dest), service_repo.DEFAULT_TTL)


def test_stale_clone_that_cannot_be_staged_is_pinned(upstream, tmp_path):
    dest = live_clone(upstream)
    old = service_repo.head(dest)
    Path(upstream.spec.removeprefix("file://")).rename(tmp_path / "moved.git")  # the remote is unreachable

    staging = service_repo.StagedServiceRepos()
    staging.stage([upstream.spec], data_dir=upstream.data)
    [pinned] = staging.repos
    assert pinned.path == dest and pinned.sha == old
    assert staging.overrides == {}
    staging.promote()
    staging.commit()
    staging.cleanup()
    assert service_repo.head(dest) == old
    # stamped, so discovery after the reload keeps the validated copy instead of fetching again
    assert not service_repo.is_stale(service_repo.stamp_for(dest), service_repo.DEFAULT_TTL)


def test_stage_skips_a_spec_whose_clone_dir_name_is_not_a_plain_name(upstream):
    live_clone(upstream)
    staging = service_repo.StagedServiceRepos()
    staging.stage(["https://..", "https://."], data_dir=upstream.data)
    assert staging.repos == []
    assert service_repo.head(upstream.dest)  # the repos base and its clones are untouched
