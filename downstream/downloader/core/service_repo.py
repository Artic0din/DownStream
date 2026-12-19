from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess  # nosec B404 - git is resolved via binaries.find, args are composed locally
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from downstream.downloader.core import binaries
from downstream.downloader.core.utils.redact import no_credentials

log = logging.getLogger("services")


class DirtyServiceRepo(Exception):
    """A clone has uncommitted or unpushed local changes. downstream refuses to refresh it, to protect them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(str(path))


DEFAULT_TTL = 24 * 60 * 60  # refresh at most once a day (mirrors UpdateChecker)
STAMP_SUFFIX = ".fetch"  # last-fetch unix time, kept beside (not inside) the clone
GIT_LOCAL_TIMEOUT = 30.0
GIT_NETWORK_TIMEOUT = 120.0


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    args: list[str],
    *,
    timeout: float = GIT_LOCAL_TIMEOUT,
    check: bool = False,
    input: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "timeout": timeout,
        "env": _git_env(),
    }
    if check:
        kwargs["check"] = True
    if input is not None:
        kwargs["input"] = input
    return subprocess.run(args, **kwargs)  # nosec B603


def stamp_for(dest: Path) -> Path:
    """Fetch-timestamp file path, kept OUTSIDE the clone so it never shows up in `git status`."""
    return dest.parent / f"{dest.name}{STAMP_SUFFIX}"


SHORTHAND_RE = re.compile(r"^[\w.-]+/[\w.-]+$")

JUNK_GLOBS = ("**/__pycache__/**", "**/*.pyc", "**/*.pyo", "**/.DS_Store")
JUNK = tuple(f":(glob){g}" for g in JUNK_GLOBS)
NOT_JUNK = (".", *(f":(exclude,glob){g}" for g in JUNK_GLOBS))


def discard_junk_workdir(dest: Path) -> None:
    """Restore tracked bytecode the import rewrote and delete untracked ``__pycache__`` files, so
    neither can block ``git pull --ff-only``. It never touches compiled ``.so``/``.pyd`` modules."""
    git = str(binaries.Git)
    try:
        _run_git([git, "-C", str(dest), "clean", "-fdqx", "--", JUNK[0]])
        changed = _run_git([git, "-C", str(dest), "diff", "--name-only", "-z", "--", *JUNK])
        if not changed.stdout:
            return
        _run_git(
            [git, "--literal-pathspecs", "-C", str(dest), "checkout", "--pathspec-from-file=-", "--pathspec-file-nul"],
            input=changed.stdout,
        )
    except subprocess.TimeoutExpired:
        log.warning("timed out cleaning bytecode in service repo at %s", dest)


def is_repo_spec(value: object) -> bool:
    """True if value is a git repo spec (URL or owner/repo shorthand), not a local path."""
    if not isinstance(value, str):
        return False
    if value.startswith(("http://", "https://", "ssh://", "git@")) or value.endswith(".git"):
        return True
    # owner/repo shorthand, but only if there's no local dir by that name (paths win)
    base = value.split("@", 1)[0]
    return bool(SHORTHAND_RE.match(base)) and not Path(value).expanduser().exists()


def parse_spec(spec: str) -> tuple[str, str | None, str]:
    """Return (clone_url, branch, dest_name). This function honours `@branch` for http/shorthand, not for ssh."""
    is_ssh = spec.startswith(("git@", "ssh://"))
    branch: str | None = None
    url = spec
    if not is_ssh and "@" in spec:
        url, branch = spec.rsplit("@", 1)
    if SHORTHAND_RE.match(url) and not url.startswith(("http", "ssh", "git@")):
        url = f"https://github.com/{url}"
    return url, branch, slug(url)


def slug(url: str) -> str:
    """Filesystem-safe clone dir name from a repo URL, host included so same owner/repo on
    different hosts do not collide, e.g. github.com__owner__repo."""
    cleaned = re.sub(r"^[a-z]+://", "", url).split("@")[-1].replace(":", "/")
    cleaned = re.sub(r"\.git$", "", cleaned)
    return "__".join(p for p in cleaned.split("/") if p)


def repos_base(service_entries: Any = None, *, data_dir: Path | None = None) -> Path:
    """Where clones live: <first configured override services dir>/_repos, else <data>/services_repos."""
    from downstream.downloader.core.config import Config, config  # lazy: avoid config <-> service_repo import cycle

    builtin = Config._Directories.builtin_services.resolve()
    entries = config.directories.services if service_entries is None else service_entries
    if not isinstance(entries, (list, tuple)):
        entries = [entries]
    for entry in entries:
        if not entry:
            continue
        if not (isinstance(entry, str) and is_repo_spec(entry)):
            candidate = Path(entry).expanduser()
            try:
                if candidate.resolve() == builtin:
                    continue
            except (OSError, RuntimeError):
                pass
            return candidate / "_repos"
    resolved_data = Path(config.directories.data if data_dir is None else data_dir).expanduser()
    return resolved_data / "services_repos"


def resolve_service_repo(spec: str, *, ttl: int = DEFAULT_TTL, force: bool = False) -> Path | None:
    """Find the local clone dir of a repo spec.

    First use clones it. Only a TTL-stale clone touches the network. With ``force=True``
    (``services_repo_force``) the refresh hard-resets the clone to upstream and discards local
    changes. Without it the refresh fast-forwards, and a dirty clone raises ``DirtyServiceRepo``
    so the automated dl/search path can warn and exit instead of clobbering in-progress edits.
    Manual ``refresh-services`` uses ``refresh_repo`` and ignores the TTL.
    """
    url, branch, dest_name = parse_spec(spec)
    dest = repos_base() / dest_name
    stamp = stamp_for(dest)

    if not dest.exists():
        return clone(url, branch, dest, stamp)
    if is_stale(stamp, ttl):
        force_sync(dest, stamp) if force else pull(dest, stamp)
    return dest


def clone(url: str, branch: str | None, dest: Path, stamp: Path) -> Path | None:
    if not binaries.Git:
        log.error("git not found on PATH; cannot fetch service repo %s", url)
        return None
    try:
        shallow_clone(url, branch, dest)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.error("failed to clone service repo %s: %s", url, stderr_text(e))
        return None
    write_stamp(stamp)
    log.info("cloned service repo %s", url)
    return dest


def shallow_clone(url: str, branch: str | None, dest: Path) -> None:
    """``git clone --depth 1`` into ``dest``; a failed clone leaves no half-cloned dir that sticks on retries."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = [str(binaries.Git), "clone", "--depth", "1"]
    if branch:
        args += ["-b", branch]
    args += ["--", url, str(dest)]
    try:
        _run_git(args, check=True, timeout=GIT_NETWORK_TIMEOUT)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        shutil.rmtree(dest, ignore_errors=True)
        raise


def pull(dest: Path, stamp: Path) -> None:
    if not binaries.Git:
        write_stamp(stamp)
        return
    discard_junk_workdir(dest)
    # never clobber local edits: refuse to refresh a dirty clone and let the caller exit cleanly
    if is_dirty(dest):
        raise DirtyServiceRepo(dest)
    try:
        _run_git([str(binaries.Git), "-C", str(dest), "pull", "--ff-only"], check=True, timeout=GIT_NETWORK_TIMEOUT)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning("could not update service repo at %s, using existing copy: %s", dest, stderr_text(e))
    write_stamp(stamp)  # stamp regardless so a flaky remote can't trigger a fetch every run (force overrides)


def refresh_repo(spec: str) -> tuple[Path | None, list[str]]:
    """Force-sync a repo to upstream and return (clone dir, git-style per-service change lines).

    Used by the manual ``refresh-services`` command. Each line is one service tag with a status
    prefix: ``+TAG`` added, ``~TAG`` modified, ``-TAG`` removed, ``!TAG`` local changes discarded.
    An empty list means the clone is already up to date.
    """
    url, branch, dest_name = parse_spec(spec)
    dest = repos_base() / dest_name
    stamp = stamp_for(dest)
    if not dest.exists():
        return clone(url, branch, dest, stamp), ["cloned (new)"]
    if not binaries.Git:
        return dest, []
    old = head(dest)
    discarded = local_dirty_services(dest)
    force_sync(dest, stamp)
    lines = [f"!{tag}" for tag in discarded]  # ! = local changes discarded
    lines += changed_services(dest, old, head(dest))
    return dest, lines


def upstream_ref(dest: Path) -> str | None:
    """The full name of the remote-tracking ref the clone's branch follows, e.g. ``refs/remotes/origin/main``."""
    try:
        r = _run_git([str(binaries.Git), "-C", str(dest), "rev-parse", "--symbolic-full-name", "@{u}"])
    except subprocess.TimeoutExpired:
        return None
    ref = r.stdout.decode(errors="ignore").strip() if r.returncode == 0 else ""
    return ref or None


STAGING_PREFIX = ".staging-"  # per-reload dir beside the live clones, so promotion is a same-filesystem rename


@dataclass(frozen=True)
class StagedServiceRepo:
    """A candidate clone fetched beside the live one, pinned to the exact commit a reload validated."""

    spec: str
    dest: Path  # the live clone dir this revision creates or updates
    path: Path  # the staged clone dir, or ``dest`` itself when the live copy is pinned
    sha: str
    force: bool = False
    live_head: str | None = None  # the live clone's HEAD when staged, None for a new clone


class PromotionError(Exception):
    """A staged revision could not go live, so the reload that validated it must not apply."""


def stage_service_repo(
    spec: str, base: Path, root: Path, *, force: bool = False, ttl: int = DEFAULT_TTL
) -> StagedServiceRepo | None:
    """Clone ``spec`` under ``root`` when its live clone under ``base`` is missing or TTL-stale.

    It never writes to the live clone. It returns None, so candidate discovery reads the live
    clone as it is, when that clone is fresh, when it is dirty and ``force`` is off (promotion
    would refuse it), when git is missing, or when a new clone fails. A stale clone that cannot
    be staged is pinned: ``path`` is the live clone, so promotion only stamps it and discovery
    does not fetch a revision that validation never saw. Without ``force``, so is one whose staged
    commit does not descend from the live HEAD, or can't be shown to.
    """
    if not binaries.Git:
        return None
    url, branch, dest_name = parse_spec(spec)
    if dest_name in ("", ".", ".."):  # root / dest_name must name a dir inside the staging root
        return None
    dest = base / dest_name
    live_head = None
    if dest.exists():
        if not is_stale(stamp_for(dest), ttl):
            return None
        if not force and is_dirty(dest):
            return None
        if not (live_head := head(dest)):
            return None
        # an existing clone refreshes the branch it tracks, as `pull` does
        tracked = upstream_ref(dest)
        if tracked and tracked.startswith("refs/remotes/origin/"):
            branch = tracked.removeprefix("refs/remotes/origin/")
    staged = root / dest_name
    try:
        shallow_clone(url, branch, staged)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning("could not stage service repo %s, validating the existing copy: %s", url, stderr_text(e))
        if live_head is None:
            return None
        return StagedServiceRepo(spec=spec, dest=dest, path=dest, sha=live_head, force=force, live_head=live_head)
    sha = head(staged)
    if not sha:
        shutil.rmtree(staged, ignore_errors=True)
        return None
    if live_head and not force and sha != live_head and not _fast_forwards(url, branch, staged, sha, dest, live_head):
        shutil.rmtree(staged, ignore_errors=True)
        return StagedServiceRepo(spec=spec, dest=dest, path=dest, sha=live_head, live_head=live_head)
    return StagedServiceRepo(spec=spec, dest=dest, path=staged, sha=sha, force=force, live_head=live_head)


def _fast_forwards(url: str, branch: str | None, staged: Path, sha: str, dest: Path, live_head: str) -> bool:
    """Whether ``sha`` descends from ``live_head``. Logs why not, without Git's own text: it can hold the URL's secrets."""
    # from the URL, as dest.name starts at the last @, even one inside a query; a quote or < ends what is redacted
    name = re.split(r"[\s\"<>\\?#&]", slug(no_credentials(url)), maxsplit=1)[0]
    try:
        if _descends(url, branch, staged, sha, dest, live_head):
            return True
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning(
            "could not check the history of service repo %s, using existing copy until the next refresh: %s",
            name,
            stderr_text(e) if isinstance(e, subprocess.TimeoutExpired) else "git could not read it",
        )
        return False
    log.warning(
        "did not update service repo %s, using existing copy: upstream commit %s does not descend from %s, the one in use"
        " (set services_repo_force to move to it and discard local changes)",
        name,
        sha[:12],
        live_head[:12],
    )
    return False


def _descends(url: str, branch: str | None, staged: Path, sha: str, dest: Path, live_head: str) -> bool:
    """Look for ``live_head`` in the history of ``sha``, and raise when that history can't be read to its end.

    Both clones hold one commit, so a throwaway copy of the live one fetches the history. The server sends it only
    down to ``live_head``. It sends all of it when ``live_head`` isn't there, or when a merge brought in a branch
    from before it. A partial clone (``--filter``) would make that cheaper, but there each commit the server lacks
    starts a nested fetch, without end.
    """
    git = str(binaries.Git)
    named = _run_git([git, "-C", str(staged), "rev-parse", "--symbolic-full-name", "HEAD"], check=True)
    ref = os.fsdecode(named.stdout).strip()  # by name: a server can refuse to send a commit by its hash
    if ref == "HEAD" and branch:  # detached, so ``branch`` is a tag
        ref = f"refs/tags/{branch}"
    with tempfile.TemporaryDirectory(prefix=".history-", dir=staged.parent, ignore_cleanup_errors=True) as tmp:
        _run_git([git, "clone", "-q", "--bare", "--no-local", "--depth", "1", "--", str(dest), tmp], check=True)
        history = [git, "--git-dir", tmp]
        _run_git(
            [*history, "fetch", "-q", "--no-tags", f"--negotiation-tip={live_head}", "--", url, ref],
            check=True,
            timeout=GIT_NETWORK_TIMEOUT,
        )
        # rev-list fails on a missing commit, so a history cut short never passes for a rewritten one
        commits = _run_git([*history, "rev-list", sha], check=True).stdout.decode().split()
    return live_head in commits


def promote_staged_repo(staged: StagedServiceRepo) -> Callable[[], None]:
    """Make the staged commit live at ``staged.dest`` and return a callable that puts the live clone back.

    A missing live clone takes the staged clone by rename. An existing clone fetches the exact staged
    commit from the staged clone (no network), resets onto it, and moves its upstream ref there.
    Without ``services_repo_force`` the reset is ``--keep``: like ``pull --ff-only`` it refuses to
    overwrite a local edit or an untracked file that the staged commit tracks. A clone that turned
    dirty since staging raises ``DirtyServiceRepo`` unless the reload runs with ``services_repo_force``,
    and one whose HEAD moved since staging raises ``PromotionError``. The caller stamps the clone
    once the reload commits.
    """
    dest = staged.dest
    if staged.path == dest:  # pinned: validation read the live clone as it is
        return lambda: None
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        staged.path.rename(dest)

        def unrename() -> None:
            dest.rename(staged.path)

        return unrename
    git = str(binaries.Git)
    discard_junk_workdir(dest)
    if not staged.force and is_dirty(dest):
        raise DirtyServiceRepo(dest)
    if head(dest) != staged.live_head:
        raise PromotionError("it changed while the reload ran")
    tracked = upstream_ref(dest)
    old_upstream = head_of(dest, tracked) if tracked else None
    _run_git(
        [git, "-C", str(dest), "fetch", "-q", "--no-tags", "--depth", "1", str(staged.path), staged.sha],
        check=True,
    )

    def restore_head() -> None:
        _run_git([git, "-C", str(dest), "reset", "-q", "--keep", str(staged.live_head)], check=True)

    def undo() -> None:
        restore_head()
        if tracked and old_upstream:
            _run_git([git, "-C", str(dest), "update-ref", tracked, old_upstream], check=True)

    mode = "--hard" if staged.force else "--keep"
    try:
        _run_git([git, "-C", str(dest), "reset", "-q", mode, staged.sha], check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        try:
            restore_head()
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            log.error("could not restore service repo %s after a failed reset: %s", dest, stderr_text(e))
        raise
    if tracked:
        try:
            _run_git([git, "-C", str(dest), "update-ref", tracked, staged.sha], check=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # the caller never gets this clone's undo, so put its HEAD back here (the ref did not move)
            try:
                restore_head()
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                log.error("could not restore service repo %s after a failed promotion: %s", dest, stderr_text(e))
            raise

    return undo


def surviving_untracked_services(dest: Path, staged: Path) -> list[Path]:
    """The ``TAG/__init__.py`` files only the live clone at ``dest`` has and promoting the clone at ``staged`` keeps.

    In both modes promotion keeps an untracked file, git-ignored or not, unless the staged commit has something
    in its place. Links are skipped, because what they point at can be outside the clone or removed by promotion.
    """
    inits = []
    for init in dest.glob("*/__init__.py"):
        service, replacement = init.parent, staged / init.parent.name
        if service.name.startswith(".") or service.is_symlink() or init.is_symlink() or not init.is_file():
            continue
        if replacement.is_symlink() or replacement.is_file() or os.path.lexists(replacement / init.name):
            continue
        inits.append(init)
    if not inits:
        return []
    # list the tracked files, not the untracked ones: git reports an untracked nested repo without its files
    try:
        listed = _run_git(
            [str(binaries.Git), "-C", str(dest), "ls-files", "-z", "--", ":(glob,icase)*/__init__.py"], check=True
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning("could not list the untracked services at %s, validating without them: %s", dest, stderr_text(e))
        return []
    # compare files, not names: a disk can ignore letter case or normalise accents, and so name a tracked file its own way
    tracked = {_file_id(dest / name) for name in os.fsdecode(listed.stdout).split("\0") if name}
    return [init for init in inits if (found := _file_id(init)) and found not in tracked]


def _file_id(path: Path) -> tuple[int, ...] | None:
    """Identify a file whatever its name, or None when it is gone or can't be read.

    The folder counts too, as a hard link in another folder is another service.
    """
    try:
        folder, file = path.parent.lstat(), path.lstat()
    except OSError:
        return None
    return folder.st_dev, folder.st_ino, file.st_dev, file.st_ino


class StagedServiceRepos:
    """The candidate clones of one config reload, held in a ``.staging-*`` dir until promotion or cleanup."""

    def __init__(self) -> None:
        self.root: Path | None = None
        self.repos: list[StagedServiceRepo] = []
        self._undo: list[Callable[[], None]] = []

    def stage(self, service_entries: Any, *, data_dir: Path | None = None, force: bool = False) -> None:
        """Stage every missing or stale repo spec in ``service_entries`` (blocking: git subprocesses)."""
        raw = list(service_entries) if isinstance(service_entries, (list, tuple)) else [service_entries]
        specs: dict[str, str] = {}  # clone dir name -> first spec naming it, as discovery resolves them
        for entry in raw:
            if isinstance(entry, str) and is_repo_spec(entry):
                specs.setdefault(parse_spec(entry)[2], entry)
        if not specs or not binaries.Git:
            return
        base = repos_base(raw, data_dir=data_dir)
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=base))
        for spec in specs.values():
            if staged := stage_service_repo(spec, base, self.root, force=force):
                self.repos.append(staged)
        if not self.repos:
            self.cleanup()

    @property
    def overrides(self) -> dict[str, Path]:
        """Clone dir name -> staged clone dir, for candidate discovery.

        A staged commit equal to the live HEAD leaves the live clone in place, so validation reads
        the live clone and services loaded from it keep the aliases they computed at import.
        """
        return {staged.dest.name: staged.path for staged in self.repos if staged.sha != staged.live_head}

    def promote(self) -> None:
        """Make every staged revision live, or none: on a failure, put back those before it and raise ``PromotionError``."""
        for staged in self.repos:
            try:
                self._undo.append(promote_staged_repo(staged))
            except (
                DirtyServiceRepo,
                PromotionError,
                OSError,
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
            ) as e:
                self.rollback()
                if isinstance(e, DirtyServiceRepo):
                    detail = "it has local changes (set services_repo_force to discard them)"
                else:
                    detail = stderr_text(e).partition("\n")[0]
                raise PromotionError(f"could not update service repo {staged.dest.name}: {detail}") from e

    def commit(self) -> None:
        """Keep the promoted revisions once their config applied, stamped so discovery does not refetch them."""
        for staged in self.repos:
            write_stamp(stamp_for(staged.dest))
        self.repos = []
        self._undo = []

    def rollback(self) -> None:
        """Put back every live clone that was promoted but not committed, newest first."""
        while self._undo:
            try:
                self._undo.pop()()
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                log.error("could not restore a service repo after the reload failed: %s", stderr_text(e))

    def cleanup(self) -> None:
        """Put back uncommitted promotions, then delete the staging dir and whatever was not promoted out of it."""
        self.rollback()
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
            self.root = None
        self.repos = []


def head(dest: Path) -> str | None:
    return head_of(dest, "HEAD")


def head_of(dest: Path, ref: str) -> str | None:
    """The commit ``ref`` names in the clone at ``dest``, or None."""
    if not binaries.Git:
        return None
    try:
        r = _run_git([str(binaries.Git), "-C", str(dest), "rev-parse", ref])
    except subprocess.TimeoutExpired:
        return None
    return r.stdout.decode(errors="ignore").strip() if r.returncode == 0 else None


def local_dirty_services(dest: Path) -> list[str]:
    """Top-level service dirs with uncommitted edits to tracked files (lost on a force reset)."""
    try:
        r = _run_git([str(binaries.Git), "-C", str(dest), "diff", "--name-only", "HEAD", "--", *NOT_JUNK])
    except subprocess.TimeoutExpired:
        log.warning("timed out listing local dirty services in %s", dest)
        return []
    if r.returncode != 0:
        return []
    return sorted({line.split("/")[0] for line in r.stdout.decode(errors="ignore").splitlines() if line})


def changed_services(dest: Path, old: str | None, new: str | None) -> list[str]:
    """Summarise a HEAD old->new diff as one ``+TAG``/``~TAG``/``-TAG`` token per top-level service directory."""
    if not old or not new or old == new:
        return []
    git = str(binaries.Git)
    try:
        name_status = _run_git([git, "-C", str(dest), "diff", "--name-status", f"{old}..{new}"])
    except subprocess.TimeoutExpired:
        return []
    by_dir: dict[str, set[str]] = {}
    if name_status.returncode == 0:
        for raw in name_status.stdout.decode(errors="ignore").splitlines():
            parts = raw.split("\t")
            if len(parts) < 2:
                continue
            by_dir.setdefault(parts[-1].split("/")[0], set()).add(parts[0][0])  # parts[-1]=new path (handles renames)
    sym = {"added": "+", "modified": "~", "removed": "-"}
    lines = []
    for top in sorted(by_dir):
        codes = by_dir[top]
        kind = "added" if codes == {"A"} else "removed" if codes == {"D"} else "modified"
        lines.append(f"{sym[kind]}{top}")
    return lines


def force_sync(dest: Path, stamp: Path) -> None:
    """Hard-reset the clone to its upstream, discarding local changes."""
    if not binaries.Git:
        write_stamp(stamp)
        return
    git = str(binaries.Git)
    try:
        _run_git([git, "-C", str(dest), "fetch", "--depth", "1", "origin"], check=True, timeout=GIT_NETWORK_TIMEOUT)
        _run_git([git, "-C", str(dest), "reset", "--hard", "@{u}"], check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.warning("could not force-refresh service repo at %s, using existing copy: %s", dest, stderr_text(e))
    write_stamp(stamp)


def is_dirty(dest: Path) -> bool:
    """True if the clone has uncommitted edits to tracked files or local commits not on its upstream.

    This function ignores untracked files, tracked bytecode and ``.DS_Store``: importing a service
    rewrites a committed ``.pyc`` whose source modification time changed on checkout.
    """
    git = str(binaries.Git)
    try:
        status = _run_git([git, "-C", str(dest), "status", "--porcelain", "--untracked-files=no", "--", *NOT_JUNK])
        if status.returncode == 0 and status.stdout.strip():
            return True
        # local commits ahead of upstream (committed but not pushed); no upstream → treat as clean
        ahead = _run_git([git, "-C", str(dest), "rev-list", "--count", "@{u}..HEAD"])
    except subprocess.TimeoutExpired:
        log.warning("timed out checking dirty state of service repo at %s; treating as dirty", dest)
        return True
    if ahead.returncode == 0:
        try:
            return int(ahead.stdout.strip() or b"0") > 0
        except ValueError:
            return False
    return False


def is_stale(stamp: Path, ttl: int) -> bool:
    try:
        return (time.time() - float(stamp.read_text().strip())) >= ttl
    except (OSError, ValueError):
        return True


def write_stamp(stamp: Path) -> None:
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(time.time()))
    except OSError:
        pass


def stderr_text(e: BaseException) -> str:
    if isinstance(e, subprocess.TimeoutExpired):
        return f"timed out after {e.timeout}s"
    if isinstance(e, subprocess.CalledProcessError):
        return (e.stderr or b"").decode(errors="ignore").strip()
    return str(e)
