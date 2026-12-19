from __future__ import annotations

import ast
import importlib.util
import inspect
import logging
import platform
import re
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Any

import click
from click.core import ParameterSource

from downstream.downloader.core import binaries
from downstream.downloader.core.config import config
from downstream.downloader.core.constants import DEFAULT_SAMPLE
from downstream.downloader.core.service import Service
from downstream.downloader.core.service_repo import (
    DirtyServiceRepo,
    head,
    is_repo_spec,
    parse_spec,
    refresh_repo,
    repos_base,
    resolve_service_repo,
    surviving_untracked_services,
)
from downstream.downloader.core.utilities import import_module_by_path
from downstream.downloader.core.utils.collections import ci_get
from downstream.downloader.core.utils.redact import redact_path

log = logging.getLogger("services")

DIRTY_REPOS: list[str] = []
SHADOWED: list[str] = []


def _scan_service_dirs(
    service_dirs: Iterable[Path], extra: Mapping[Path, list[Path]] | None = None
) -> tuple[list[Path], list[str]]:
    """Pick one path for each tag. ``extra`` maps a service dir to paths that rank just after its own."""
    seen: dict[str, Path] = {}
    shadowed: list[str] = []
    for service_dir in service_dirs:
        if not service_dir.is_dir():
            continue
        for path in (*service_dir.glob("*/__init__.py"), *(extra or {}).get(service_dir, ())):
            if not path.is_file():
                continue
            tag = path.parent.stem
            if tag.startswith("_"):
                continue
            if tag in seen:
                shadowed.append(
                    f"{tag}: using {redact_path(str(seen[tag]))}, ignoring duplicate {redact_path(str(path))}"
                )
            else:
                seen[tag] = path
    return sorted(seen.values(), key=lambda x: x.parent.stem), shadowed


def discover_candidate_service_paths(
    service_entries: Any, *, data_dir: Path | None = None, staged: Mapping[str, Path] | None = None
) -> list[Path]:
    """Discover candidate ``TAG/__init__.py`` paths without cloning repos or mutating live globals.

    ``staged`` maps a clone dir name to a staged clone (``StagedServiceRepos.overrides``), which
    stands in for the live clone of that repo, plus the live clone's untracked services that promotion keeps.
    """
    raw = list(service_entries) if isinstance(service_entries, (list, tuple)) else [service_entries]
    service_dirs: list[Path] = []
    untracked: dict[Path, list[Path]] = {}
    base: Path | None = None
    live_base: Path | None = None
    for entry in raw:
        if not entry:
            continue
        if isinstance(entry, str) and is_repo_spec(entry):
            if base is None:
                base = repos_base(raw, data_dir=data_dir)
            _, _, dest_name = parse_spec(entry)
            if staged and dest_name in staged:
                service_dirs.append(staged[dest_name])
                untracked[staged[dest_name]] = surviving_untracked_services(base / dest_name, staged[dest_name])
                continue
            dest = base / dest_name
            if dest.is_dir():
                service_dirs.append(dest)
            else:
                if live_base is None:
                    live_base = repos_base()
                fallback_dest = live_base / dest_name
                if fallback_dest != dest and fallback_dest.is_dir():
                    service_dirs.append(fallback_dest)
        else:
            service_dirs.append(Path(entry).expanduser())
    paths, _ = _scan_service_dirs(service_dirs, untracked)
    return paths


def _eval_static_str(node: ast.AST, env: Mapping[str, Any]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        val = env.get(node.id)
        return val if isinstance(val, str) else None
    return None


def _eval_static_strings(node: ast.AST, env: Mapping[str, Any]) -> tuple[str, ...] | None:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out: list[str] = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                unpacked = _eval_static_strings(elt.value, env)
                if unpacked is None:
                    return None
                out.extend(unpacked)
            else:
                item = _eval_static_str(elt, env)
                if item is None:
                    return None
                out.append(item)
        return tuple(out)
    if isinstance(node, ast.Name):
        val = env.get(node.id)
        return val if isinstance(val, tuple) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_static_strings(node.left, env)
        right = _eval_static_strings(node.right, env)
        if left is None or right is None:
            return None
        return left + right
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"tuple", "list", "set", "frozenset"}
        and not node.keywords
    ):
        if not node.args:
            return ()
        if len(node.args) == 1:
            return _eval_static_strings(node.args[0], env)
    return None


_UNSET = object()


def _resolve_relative_module_file(source_file: Path, package_root: Path, level: int, module: str | None) -> Path | None:
    if level <= 0:
        return None
    base = source_file.parent
    for _ in range(level - 1):
        base = base.parent
    rel_parts = module.split(".") if module else []
    target = base.joinpath(*rel_parts)
    candidates = [target / "__init__.py", target.with_suffix(".py")] if rel_parts else [target / "__init__.py"]
    try:
        root_resolved = package_root.resolve()
    except (OSError, RuntimeError):
        return None
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(root_resolved) and resolved.is_file():
            return resolved
    return None


def _collect_binding(stmt: ast.stmt, env: dict[str, Any]) -> None:
    targets: list[ast.expr] = []
    value: ast.expr | None = None
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
        value = stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        targets = [stmt.target]
        value = stmt.value
    elif isinstance(stmt, ast.AugAssign):
        if isinstance(stmt.target, ast.Name):
            env.pop(stmt.target.id, None)
        return
    if value is None:
        return
    evaluated: Any = _eval_static_strings(value, env)
    if evaluated is None:
        evaluated = _eval_static_str(value, env)
    for target in targets:
        if isinstance(target, ast.Name):
            if evaluated is None:
                env.pop(target.id, None)
            else:
                env[target.id] = evaluated
        else:
            for name in _bound_target_names(target):
                env.pop(name, None)


def _bound_target_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, ast.Name):
        names.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            names.update(_bound_target_names(elt))
    elif isinstance(node, ast.Starred):
        names.update(_bound_target_names(node.value))
    return names


def _assigned_names_in_stmt(stmt: ast.stmt) -> set[str]:
    """Collect names bound or deleted inside a compound statement outside nested scopes."""
    names: set[str] = set()
    stack: list[ast.AST] = list(ast.iter_child_nodes(stmt))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if getattr(node, "name", None):
                names.add(node.name)
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_bound_target_names(target))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            names.update(_bound_target_names(node.target))
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                names.update(_bound_target_names(target))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_bound_target_names(node.target))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            names.update(_bound_target_names(node.optional_vars))
        elif isinstance(node, ast.NamedExpr):
            names.update(_bound_target_names(node.target))
        stack.extend(ast.iter_child_nodes(node))
    return names


def _may_change_aliases(node: ast.AST) -> bool:
    """Whether code under ``node`` may set, delete or change ``ALIASES`` on an object, not counting a class body's own."""
    reads: set[ast.AST] = set()
    for child in ast.walk(node):
        match child:
            case ast.Attribute(attr="ALIASES", ctx=ast.Store() | ast.Del()):
                return True
            case (
                ast.Attribute(value=ast.Attribute(attr="ALIASES"))  # a list's append()
                | ast.Subscript(value=ast.Attribute(attr="ALIASES"), ctx=ast.Store() | ast.Del())
            ):
                return True
            case ast.Call(func=ast.Name(id="getattr" | "hasattr"), args=args):
                reads.update(args)
            # the name as text, for setattr(), delattr() or a namespace dict
            case ast.Constant(value="ALIASES") | ast.keyword(arg="ALIASES") if child not in reads:
                return True
    return False


def _extract_aliases_from_source(
    path: Path,
    class_name: str,
    *,
    package_root: Path | None = None,
    _seen_files: frozenset[Path] = frozenset(),
    _allow_unset: bool = False,
) -> tuple[str, ...] | None | object:
    """Statically extract ``ALIASES`` from a Service source file without executing it.

    Returns a ``tuple[str, ...]`` when statically proven, ``()`` when the class declares no aliases
    (or ``_UNSET`` when ``_allow_unset=True``), and ``None`` when the source is unreadable or broken or
    ``ALIASES`` or the class definition is dynamic/compiled/unprovable.

    After the class, only a module-level ``Class.ALIASES = ...`` is read. Any other code in the file that may change
    ``ALIASES`` gives ``None``. A change made by another file isn't seen.
    """
    pkg_root = path.parent if package_root is None else package_root
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    if resolved in _seen_files:
        return None
    seen_files = _seen_files | {resolved}

    try:
        source = resolved.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        tree = ast.parse(source, filename=str(resolved))
    except (SyntaxError, ValueError):
        return None

    classes: dict[
        str,
        tuple[
            ast.ClassDef,
            dict[str, Any],
            dict[str, tuple[int, str | None, str]],
            dict[str, Any],
            frozenset[str],
            frozenset[str],
        ],
    ] = {}
    module_env: dict[str, Any] = {}
    reexports: dict[str, tuple[int, str | None, str]] = {}
    no_aliases_bases: set[str] = {"object"}
    empty_aliases_bases: set[str] = set()
    reassigned: dict[ast.ClassDef, tuple[str, ...] | None] = {}

    def _invalidate_module_name(name: str) -> None:
        classes.pop(name, None)
        module_env.pop(name, None)
        reexports.pop(name, None)
        no_aliases_bases.discard(name)
        empty_aliases_bases.discard(name)

    for stmt in tree.body:
        if _may_change_aliases(stmt):
            match stmt:
                case (
                    ast.Assign(targets=[ast.Attribute(value=ast.Name(id=owner), attr="ALIASES")], value=value)
                    | ast.AnnAssign(target=ast.Attribute(value=ast.Name(id=owner), attr="ALIASES"), value=value)
                ) if owner in classes and value is not None and not _may_change_aliases(value):
                    reassigned[classes[owner][0]] = _eval_static_strings(value, module_env)
                    continue
            return None
        if isinstance(stmt, ast.ClassDef):
            classes[stmt.name] = (
                stmt,
                dict(module_env),
                dict(reexports),
                dict(classes),
                frozenset(no_aliases_bases),
                frozenset(empty_aliases_bases),
            )
            module_env.pop(stmt.name, None)
            reexports.pop(stmt.name, None)
            no_aliases_bases.discard(stmt.name)
            empty_aliases_bases.discard(stmt.name)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0:
                for alias in stmt.names:
                    if alias.name != "*":
                        bound = alias.asname or alias.name
                        _invalidate_module_name(bound)
                        reexports[bound] = (stmt.level, stmt.module, alias.name)
            elif stmt.module == "downstream.downloader.core.service":
                for alias in stmt.names:
                    if alias.name == "Service":
                        bound = alias.asname or alias.name
                        _invalidate_module_name(bound)
                        empty_aliases_bases.add(bound)
                    elif alias.name != "*":
                        _invalidate_module_name(alias.asname or alias.name)
            else:
                for alias in stmt.names:
                    if alias.name != "*":
                        _invalidate_module_name(alias.asname or alias.name)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                _invalidate_module_name(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for bound in _bound_target_names(target):
                        classes.pop(bound, None)
                        reexports.pop(bound, None)
                        no_aliases_bases.discard(bound)
                        empty_aliases_bases.discard(bound)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                for bound in _bound_target_names(stmt.target):
                    classes.pop(bound, None)
                    reexports.pop(bound, None)
                    no_aliases_bases.discard(bound)
                    empty_aliases_bases.discard(bound)
            elif isinstance(stmt, ast.AugAssign):
                for bound in _bound_target_names(stmt.target):
                    classes.pop(bound, None)
                    reexports.pop(bound, None)
                    no_aliases_bases.discard(bound)
                    empty_aliases_bases.discard(bound)
            _collect_binding(stmt, module_env)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                for bound in _bound_target_names(target):
                    _invalidate_module_name(bound)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _invalidate_module_name(stmt.name)
        else:
            for bound in _assigned_names_in_stmt(stmt):
                _invalidate_module_name(bound)

    def _from_class(
        entry: tuple[
            ast.ClassDef,
            dict[str, Any],
            dict[str, tuple[int, str | None, str]],
            dict[str, Any],
            frozenset[str],
            frozenset[str],
        ],
        visited: frozenset[int],
    ) -> tuple[str, ...] | None | object:
        cls_node, env_at_def, reexports_at_def, classes_at_def, no_aliases_at_def, empty_aliases_at_def = entry
        if cls_node in reassigned:
            return reassigned[cls_node]
        node_id = id(cls_node)
        if node_id in visited:
            return None
        next_visited = visited | {node_id}
        class_env = dict(env_at_def)
        assigned = False
        result: tuple[str, ...] | None = None
        for stmt in cls_node.body:
            if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "ALIASES":
                rhs = _eval_static_strings(stmt.value, class_env) if isinstance(stmt.op, ast.Add) else None
                result = result + rhs if assigned and result is not None and rhs is not None else None
                assigned = True
                if result is None:
                    class_env.pop("ALIASES", None)
                else:
                    class_env["ALIASES"] = result
                continue
            if isinstance(stmt, ast.Delete):
                deleted = {name for t in stmt.targets for name in _bound_target_names(t)}
                for name in deleted:
                    class_env.pop(name, None)
                if "ALIASES" in deleted:
                    assigned = True
                    result = None
                continue
            if isinstance(stmt, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "ALIASES" for t in stmt.targets
            ):
                assigned = True
                result = _eval_static_strings(stmt.value, class_env)
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "ALIASES"
                and stmt.value is not None
            ):
                assigned = True
                result = _eval_static_strings(stmt.value, class_env)
            elif isinstance(stmt, ast.Assign) and any("ALIASES" in _bound_target_names(t) for t in stmt.targets):
                assigned = True
                result = None
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                class_env.pop(stmt.name, None)
                continue
            elif not isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                written = _assigned_names_in_stmt(stmt)
                for name in written:
                    class_env.pop(name, None)
                if "ALIASES" in written:
                    assigned = True
                    result = None
                continue
            _collect_binding(stmt, class_env)
        if assigned:
            return result
        explicit_bases = [b for b in cls_node.bases if not (isinstance(b, ast.Name) and b.id in no_aliases_at_def)]
        if len(explicit_bases) > 1:
            # Guard against diamond MRO divergence: only traverse flat multi-base mixins where no base has
            # non-object ancestors of its own; otherwise treat inherited ALIASES as unproven (None).
            for base in explicit_bases:
                if not isinstance(base, ast.Name):
                    return None
                if base.id in empty_aliases_at_def:
                    continue
                if base.id not in classes_at_def:
                    return None
                base_node, _, _, _, base_no_aliases, _ = classes_at_def[base.id]
                if any(not (isinstance(gb, ast.Name) and gb.id in base_no_aliases) for gb in base_node.bases):
                    return None
        for base in explicit_bases:
            if not isinstance(base, ast.Name):
                return None
            if base.id in empty_aliases_at_def:
                return ()
            if base.id in classes_at_def:
                inherited = _from_class(classes_at_def[base.id], next_visited)
                if inherited is not _UNSET:
                    return inherited
            elif base.id in reexports_at_def:
                level, mod, orig = reexports_at_def[base.id]
                target = _resolve_relative_module_file(resolved, pkg_root, level, mod)
                if target is None:
                    return None
                inherited = _extract_aliases_from_source(
                    target, orig, package_root=pkg_root, _seen_files=seen_files, _allow_unset=True
                )
                if inherited is not _UNSET:
                    return inherited
            else:
                return None
        return _UNSET

    if class_name in classes:
        resolved_aliases = _from_class(classes[class_name], frozenset())
        if resolved_aliases is _UNSET and not _allow_unset:
            return ()
        return resolved_aliases
    if class_name in reexports:
        level, mod, orig = reexports[class_name]
        target_path = _resolve_relative_module_file(resolved, pkg_root, level, mod)
        if target_path is None:
            return None
        return _extract_aliases_from_source(
            target_path, orig, package_root=pkg_root, _seen_files=seen_files, _allow_unset=_allow_unset
        )
    return None


def _live_aliases(tag: str, path: Path) -> tuple[tuple[str, ...], str | None] | None:
    """Return live ``ALIASES[tag]`` and the commit it was loaded at, when ``tag`` is loaded from ``path``."""
    with RELOAD_LOCK:
        if tag not in MODULES or tag not in ALIASES:
            return None
        # Match EmbeddedSystem.reload()'s path-equality check (old_paths[t] != new_paths[t]):
        # switching to a symlink path triggers a reimport, so only exact Path equality keeps the live state.
        live_match = next((live_path for live_path in SERVICES if live_path.parent.stem == tag), None)
        if live_match != path:
            return None
        return tuple(ALIASES[tag]), LOADED_COMMITS.get(tag)


def _live_aliases_if_unchanged_reload(tag: str, path: Path, promoted: Path) -> tuple[str, ...] | None:
    """Return live ``ALIASES[tag]`` when ``tag`` is loaded from ``path`` at the HEAD of ``promoted``.

    ``promoted`` is the clone whose commit the repo of ``path`` will be at after the reload: usually that repo itself.
    """
    live = _live_aliases(tag, path)
    if live is None:
        return None
    live_aliases, loaded_commit = live
    if loaded_commit:
        if (path.parent.parent / ".git").exists():
            cur_head = head(promoted)
            if cur_head and cur_head != loaded_commit:
                return None
    return live_aliases


def _candidate_service_aliases(path: Path, staged: Mapping[Path, Path]) -> tuple[str, ...]:
    tag, source = path.parent.stem, path.parent.parent
    promoted = staged.get(source, source)
    live = _live_aliases_if_unchanged_reload(tag, path, promoted)
    if live is not None and not _edited_in_place({tag: path}):
        return live
    extracted = _extract_aliases_from_source(path, tag)
    if isinstance(extracted, tuple):
        return extracted
    # Source that proves no aliases (dynamic, compiled or broken) may fail to re-import and keep the old module live.
    if promoted != source and (running := _live_aliases(tag, path)):
        return running[0]
    return live or ()


class CandidateServiceMetadata:
    """Read-only Service tag/alias view discovered from candidate ``directories.services`` paths.

    ``staged`` maps a live clone dir to the staged clone whose commit that clone moves to.
    """

    def __init__(self, paths: Iterable[Path], *, staged: Mapping[Path, Path] | None = None) -> None:
        self._paths: tuple[Path, ...] = tuple(paths)
        self._staged = staged or {}
        self._aliases_cache: dict[str, tuple[str, ...]] = {}

    @classmethod
    def from_directories(
        cls, directories: Any, *, staged: Mapping[str, Path] | None = None
    ) -> CandidateServiceMetadata:
        service_entries = getattr(directories, "services", None)
        if service_entries is None:
            return cls(())
        data_dir = getattr(directories, "data", None)
        paths = discover_candidate_service_paths(service_entries, data_dir=data_dir, staged=staged)
        if not staged:
            return cls(paths)
        base = repos_base(service_entries, data_dir=data_dir)
        return cls(paths, staged={base / name: clone for name, clone in staged.items()})

    @classmethod
    def for_server_accounts(
        cls, directories: Any, *serves: Any, staged: Mapping[str, Path] | None = None
    ) -> CandidateServiceMetadata | None:
        """Discover and pre-resolve aliases for ``serve.server_accounts`` off the event loop."""
        if getattr(directories, "services", None) is None:
            return None
        tags_to_resolve: list[str] = []
        for serve in serves:
            if not isinstance(serve, Mapping):
                continue
            accounts = serve.get("server_accounts")
            if not isinstance(accounts, Mapping):
                continue
            tags_to_resolve.extend(
                str(tag) for tag, spec in accounts.items() if spec is True or (isinstance(spec, dict) and spec)
            )
        if not tags_to_resolve:
            return None
        metadata = cls.from_directories(directories, staged=staged)
        for tag in dict.fromkeys(tags_to_resolve):
            metadata.get_tag(tag)
        return metadata

    def get_tags(self) -> list[str]:
        return [path.parent.stem for path in self._paths]

    def get_tag(self, value: str) -> str:
        value_lower = value.lower()
        for path in self._paths:
            tag = path.parent.stem
            if value_lower == tag.lower():
                return tag

        failed = failed_tags(LOAD_ERRORS)
        # A failed plugin is retried on reload and may claim its aliases, but an unchanged one fails again: it never
        # takes an alias a working service also claims.
        for path in sorted(self._paths, key=lambda p: p.parent.stem in failed):
            tag = path.parent.stem
            aliases = self._aliases_cache.get(tag)
            if aliases is None:
                aliases = _candidate_service_aliases(path, self._staged)
                self._aliases_cache[tag] = aliases
            if any(value_lower == alias.lower() for alias in aliases):
                return tag

        return value


def discover_services() -> tuple[list[Path], list[str]]:
    """Resolve the configured service dirs and glob every ``TAG/__init__.py``.

    Priority IS list order: the first source to define a tag is the source, and discovery
    shadows a later source (local or repo) with the same tag. List local last to make it a
    fallback.
    Returns the sorted service paths and the human-readable shadow lines.
    """
    raw = config.directories.services
    if not isinstance(raw, list):
        raw = [raw]
    service_dirs: list[Path] = []
    for entry in raw:
        if isinstance(entry, str) and is_repo_spec(entry):
            try:
                resolved = resolve_service_repo(entry, force=config.services_repo_force)
            except DirtyServiceRepo as e:
                # local edits in the clone - record it and let check_load_errors() exit cleanly
                if (dirty := redact_path(str(e.path))) not in DIRTY_REPOS:
                    DIRTY_REPOS.append(dirty)
                resolved = None
            if resolved:
                service_dirs.append(resolved)
        else:
            service_dirs.append(Path(entry))

    return _scan_service_dirs(service_dirs)


SERVICES, SHADOWED = discover_services()


def compiled_import_hint(missing: str, path: Path) -> str:
    """Say why a compiled service submodule did not import.

    Python loads a compiled service only from a file named for the exact interpreter
    and platform that runs it, so name the build the service does not ship.
    """
    stem = missing.rsplit(".", 1)[-1]
    present = [f.name for f in path.parent.glob(f"{stem}.*") if f.suffix in (".so", ".pyd")]
    if not present or any(f"{stem}{suffix}" in present for suffix in EXTENSION_SUFFIXES):
        return ""
    return (
        f" - this service ships no build for Python {platform.python_version()}"
        f" on {platform.system()}, which needs {stem}{EXTENSION_SUFFIXES[0]}"
    )


def load_service(path: Path) -> type[Service]:
    """Load one Service module, returning its tag-named class.

    Raises a concise, single-line error naming the Service and the real cause so
    a broken Service never surfaces as a raw traceback pointing at the loader.
    """
    tag = path.parent.stem
    try:
        module = import_module_by_path(path, service=True)
    except (Exception, SystemExit) as e:
        hint = compiled_import_hint(e.name, path) if isinstance(e, ModuleNotFoundError) and e.name else ""
        raise RuntimeError(f"{tag}: failed to import - {type(e).__name__}: {e}{hint} ({path.name})") from e
    try:
        return getattr(module, tag)
    except AttributeError as e:
        raise RuntimeError(
            f"{tag}: no class named '{tag}' found in {path.name} - the class name must match the directory name"
        ) from e


def register_service_binaries(modules: dict[str, type[Service]]) -> None:
    """Register custom binary dependencies declared by services via get_binaries()."""

    for tag, service_cls in modules.items():
        get_binaries_fn = getattr(service_cls, "get_binaries", None)
        if callable(get_binaries_fn):
            try:
                for dep in get_binaries_fn():
                    name = dep.get("name")
                    if not name:
                        continue
                    candidates = dep.get("candidates") or (name.lower(),)
                    desc = dep.get("desc", f"{tag} dependency")
                    binaries.register(name, *candidates, desc=desc)
            except Exception as e:
                log.warning(f"Failed to register custom binaries for service {tag}: {e}")


MODULES: dict[str, type[Service]] = {}
LOAD_ERRORS: list[str] = []
ALIASES: dict[str, tuple[str, ...]] = {}

PENDING: set[str] = set()
PENDING_SINCE: dict[str, float] = {}
LOADED_COMMITS: dict[str, str] = {}
RELOAD_LOCK = threading.RLock()


def ensure_loaded(tag: str) -> type[Service] | None:
    """Import one discovered service on first use; None when the tag is unknown or its import failed.

    Startup imports no service: a command that runs one service pays only for that one.
    A failed import is kept in ``LOAD_ERRORS`` and is not tried again until a reload.
    """
    service = MODULES.get(tag)
    if service is not None or tag in failed_tags(LOAD_ERRORS):
        return service
    with RELOAD_LOCK:
        if tag in MODULES or tag in failed_tags(LOAD_ERRORS):
            return MODULES.get(tag)
        path = next((path for path in SERVICES if path.parent.stem == tag), None)
        if path is None:
            return None
        try:
            service = load_service(path)
        except Exception as e:
            LOAD_ERRORS.append(str(e))
            return None
        MODULES[tag] = service
        ALIASES[tag] = getattr(service, "ALIASES", ())
        register_service_binaries({tag: service})
        return service


def load_all() -> None:
    """Import every discovered service, for the callers that need all of them (help, serve, env)."""
    for tag in Services.get_tags():
        ensure_loaded(tag)


def record_loaded_commits(tags: Iterable[str] | None = None) -> None:
    """Stamp the repo HEAD each tag was imported from, so a staged update is visibly different.

    ``refresh_and_reload`` pulls before it defers a reload, so the working tree already holds
    the new commit while the import is still the old one; without this the two are the same
    hash and the staged state cannot be told apart.
    """
    wanted = set(tags) if tags is not None else None
    by_dir: dict[Path, str | None] = {}
    for path in SERVICES:
        tag = path.parent.stem
        if wanted is not None and tag not in wanted:
            continue
        source = path.parent.parent
        if source not in by_dir:
            by_dir[source] = head(source) if (source / ".git").exists() else None
        commit = by_dir[source]
        if commit:
            LOADED_COMMITS[tag] = commit
        else:
            LOADED_COMMITS.pop(tag, None)


def service_source_dir(tag: str) -> Path | None:
    """The directory a tag was discovered in: its repo clone, or a local services dir."""
    for path in SERVICES:
        if path.parent.stem == tag:
            return path.parent.parent
    return None


def _drop_bytecode(init: Path) -> None:
    """Delete the bytecode Python would reuse for the service at ``init``, wherever ``sys.pycache_prefix`` keeps it.

    It deletes file by file, because a relocated cache can hold other services' bytecode or lie beside the source.
    """
    source = init.resolve()  # the path import_module_by_path() imports, and so names the bytecode after
    for path in source.parent.rglob("*.py") if source.name == "__init__.py" else (source,):
        with suppress(OSError, NotImplementedError):  # NotImplementedError: this Python keeps no bytecode
            Path(importlib.util.cache_from_source(path)).unlink()


def reload_services(tags: Iterable[str]) -> list[str]:
    """Re-import the given service tags after a repo refresh; returns load errors.

    Mutates every module global in place so importers that bound ``SERVICES``,
    ``MODULES`` or ``ALIASES`` by name see the swap. Drops a tag that discovery no
    longer finds instead of reloading it.
    """
    wanted = {tag for tag in tags if tag and not tag.startswith("_")}
    if not wanted:
        return []
    with RELOAD_LOCK:
        import downstream.services as services_pkg

        for tag in wanted:
            prefixes = (tag, f"downstream.services.{tag}")
            for name in [
                n for n in sys.modules if n in prefixes or any(n.startswith(f"{prefix}.") for prefix in prefixes)
            ]:
                del sys.modules[name]
            if hasattr(services_pkg, tag):
                delattr(services_pkg, tag)
            LOAD_ERRORS[:] = [err for err in LOAD_ERRORS if not err.startswith(f"{tag}: ")]
        importlib.invalidate_caches()

        paths, shadowed = discover_services()
        SERVICES[:] = paths
        SHADOWED[:] = shadowed

        errors: list[str] = []
        imported: list[str] = []
        found = {path.parent.stem: path for path in paths}
        local = _local_service_dirs()
        for tag in wanted:
            if tag not in found:
                MODULES.pop(tag, None)
                ALIASES.pop(tag, None)
                continue
            if found[tag].parent.parent in local:
                # Bytecode is checked by whole-second mtime and size: a same-size edit within a second reuses it.
                _drop_bytecode(found[tag])
            try:
                MODULES[tag] = load_service(found[tag])
                ALIASES[tag] = getattr(MODULES[tag], "ALIASES", ())
                imported.append(tag)
            except Exception as e:
                errors.append(str(e))
        LOAD_ERRORS.extend(errors)
        register_service_binaries(MODULES)
        PENDING.difference_update(wanted)
        for tag in wanted:
            PENDING_SINCE.pop(tag, None)
        # Only the tags that imported: a failed re-import keeps the old module running, so
        # stamping it with the new HEAD would name code that is not running.
        record_loaded_commits(imported)
        return errors


def repo_specs() -> list[str]:
    """The git repo specs configured under ``directories.services``."""
    raw = config.directories.services
    entries: list[Any] = raw if isinstance(raw, list) else [raw]
    return [e for e in entries if isinstance(e, str) and is_repo_spec(e)]


def refresh_and_reload(busy: set[str] | None = None) -> list[dict[str, Any]]:
    """Force-sync every configured service repo and re-import the services that changed.

    Tags in ``busy`` (services with a download job that has not finished) go to ``PENDING``
    instead and appear as ``deferred``; ``apply_pending`` swaps them in later.
    Blocking (git subprocess): callers wrap it in ``asyncio.to_thread``.
    """
    busy = busy or set()
    repos: list[dict[str, Any]] = []
    for spec in repo_specs():
        dest, changes = refresh_repo(spec)
        tags = {line[1:] for line in changes if line[:1] in "+~-!" and not line[1:].startswith("_")}
        if dest and "cloned (new)" in changes:
            tags.update(p.parent.stem for p in dest.glob("*/__init__.py") if not p.parent.stem.startswith("_"))
        deferred = sorted(tags & busy)
        PENDING.update(deferred)
        now = time.time()
        for tag in deferred:
            PENDING_SINCE.setdefault(tag, now)
        errors = reload_services(tags - busy)
        repos.append(
            {
                "spec": spec,
                "updated": dest is not None,
                "changes": list(changes),
                "deferred": deferred,
                "load_errors": errors,
            }
        )
    return repos


def failed_tags(errors: Iterable[str]) -> set[str]:
    """The tags named by a list of load errors, which are all formatted ``TAG: reason``."""
    return {err.split(":", 1)[0] for err in errors if ":" in err}


def _edited_in_place(paths: Mapping[str, Path]) -> set[str]:
    """Loaded tags of ``paths`` (tag to ``__init__.py``) from a plain ``directories.services`` folder.

    Not a repo spec, whose HEAD tells a change, and not the built-in services: such files may have been edited in place.
    """
    local = _local_service_dirs()
    return {tag for tag, path in paths.items() if tag in MODULES and path.parent.parent in local}


def _local_service_dirs() -> set[Path]:
    """Plain ``directories.services`` folders: not repo specs and not the built-in services."""
    raw = config.directories.services
    entries = raw if isinstance(raw, list) else [raw]
    builtin = getattr(config.directories, "builtin_services", None)
    return {Path(e) for e in entries if not (isinstance(e, str) and is_repo_spec(e))} - {builtin}


def restart_reimports(paths: Mapping[str, Path]) -> set[str]:
    """Tags a drained restart re-imports though their path and repo HEAD are unchanged.

    A failed import is retried, and a loaded local service is read again in case it was edited in place.
    """
    return _edited_in_place(paths) | failed_tags(LOAD_ERRORS)


def staged_max_age() -> float:
    """Seconds a staged tag may wait for its jobs and sessions before it swaps in anyway; 0 waits forever."""
    return float((config.serve or {}).get("services_staged_max_age", 0) or 0)


def apply_pending(busy: set[str] | None = None) -> list[str]:
    """Reload every staged tag whose service is no longer busy; returns the tags now running.

    A tag staged for longer than ``serve.services_staged_max_age`` reloads even while busy:
    its live sessions keep the old class objects they already hold, and a popular tag would
    otherwise never see a quiet moment. A tag whose re-import failed is not counted as
    running: the old module keeps serving, so calling it applied would tell the dashboard
    that code is live when it is not.
    """
    max_age = staged_max_age()
    now = time.time()
    overdue = {tag for tag, since in PENDING_SINCE.items() if max_age and now - since >= max_age}
    ready = sorted((PENDING - (busy or set())) | (PENDING & overdue))
    if not ready:
        return []
    errors = reload_services(ready)
    for err in errors:
        log.error("Service reload failed: %s", err)
    failed = failed_tags(errors)
    return [tag for tag in ready if tag not in failed]


SUMMARY_LOGGED = False


def log_load_issues() -> None:
    """Log every service load problem without raising - for long-running hosts like serve.

    The loader skips broken services (the rest keep working), so the admin needs the log
    line the CLI would otherwise render as an error box.
    """
    log.info(f"Loaded {len(MODULES)} services" + (f" ({len(SHADOWED)} duplicate(s) ignored)" if SHADOWED else ""))
    for shadow in SHADOWED:
        log.debug("%s", shadow)
    for path in DIRTY_REPOS:
        log.warning(f"Service repo has local changes, not refreshed: {path}")
    for err in LOAD_ERRORS:
        log.error(f"Service skipped: {err}")


def check_load_errors(tag: str | None = None) -> None:
    """Log a one-line load summary (once) and raise a single clean error on failures.

    downstream calls this when it needs the services (listing/resolving), so Click
    renders the message once, without a traceback and without cascading through every
    command that imports this module. This function summarises the duplicate services
    (a tag that an earlier, higher-priority source also gives, and which downstream
    ignores). The full list - naming the path used and the duplicate ignored - is
    debug-only. With *tag*, only that service's load error counts, and the summary names
    only a duplicate of that tag.
    """
    if DIRTY_REPOS:
        joined = "\n".join(f"  - {p}" for p in DIRTY_REPOS)
        raise click.ClickException("Service repo has local changes, not refreshing:\n" + joined)
    errors = [err for err in LOAD_ERRORS if tag is None or err.startswith(f"{tag}: ")]
    if errors:
        joined = "\n".join(f"  - {err}" for err in errors)
        raise click.ClickException(f"Failed to load {len(errors)} service(s):\n{joined}")
    global SUMMARY_LOGGED
    if SUMMARY_LOGGED:
        return
    SUMMARY_LOGGED = True
    shadows = SHADOWED if tag is None else [shadow for shadow in SHADOWED if shadow.startswith(f"{tag}: ")]
    if tag is None:
        log.info(f"Loaded {len(MODULES)} services" + (f" ({len(SHADOWED)} duplicate(s) ignored)" if SHADOWED else ""))
    elif shadows:
        log.info(f"{tag}: {len(shadows)} duplicate(s) ignored")
    for shadow in shadows:
        log.debug("%s", shadow)


ROUTING_PARAMS = ("remote", "server")


class Services(click.Group):
    """Lazy-loaded command group of project services."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Name the commands panel ``Services``, because this group's commands are services."""
        config = getattr(formatter, "config", None)
        if config is not None:
            config.commands_panel_title = "Services"
        super().format_help(ctx, formatter)

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Preprocess ``--slow`` and ``--sample`` so each can take an optional range value before Click parses."""
        defaults = {"--slow": "60-120", "--sample": "{}-{}".format(*DEFAULT_SAMPLE)}
        processed = []
        i = 0
        while i < len(args):
            if args[i] in defaults:
                if i + 1 < len(args) and re.match(r"^\d+-\d+$", args[i + 1]):
                    processed.append(f"{args[i]}={args[i + 1]}")
                    i += 2
                else:
                    processed.append(f"{args[i]}={defaults[args[i]]}")
                    i += 1
            else:
                processed.append(args[i])
                i += 1
        return super().parse_args(ctx, processed)

    def list_commands(self, ctx: click.Context) -> list[str]:
        """Returns a list of all available Services as command names for Click.

        In remote mode, fetches the service list from the remote server
        so the user sees exactly what's available remotely.
        """
        remote = ctx.params.get("remote") or (ctx.parent and ctx.parent.params.get("remote"))
        if remote:
            remote_services = Services.fetch_remote_services(ctx.params.get("server"))
            if remote_services is not None:
                return [s["tag"] for s in remote_services]
            tags = Services.get_tags()
            for svc_cfg in config.remote_services.values():
                for remote_tag in (svc_cfg.get("services") or {}).keys():
                    if remote_tag not in tags:
                        tags.append(remote_tag)
            return tags
        load_all()
        check_load_errors()
        return Services.get_tags()

    def get_command(self, ctx: click.Context, name: str) -> click.Command:
        """Load the Service and return the Click CLI method."""
        tag = Services.get_tag(name)

        if Services.is_import(ctx):
            return Services.make_import_command(tag, ctx)

        routing = Services.routing(ctx, tag)
        remote = routing.get("remote") or (ctx.parent and ctx.parent.params.get("remote"))
        if remote:
            return Services.make_remote_command(name, routing.get("server"))

        ensure_loaded(tag)
        check_load_errors(tag)
        try:
            service = Services.load(tag)
        except KeyError as e:
            available_services = self.list_commands(ctx)
            if not available_services:
                raise click.ClickException(
                    f"There are no Services added yet, therefore the '{name}' Service could not be found."
                ) from None
            raise click.ClickException(f"{e}, available: {', '.join(available_services)}") from e

        if hasattr(service, "cli"):
            cli = service.cli
            cli.name = tag
            doc = service.__doc__
            if doc and doc.strip() and cli.help in (None, "", doc):
                cli.help = Services.docstring_help(doc)
            return cli

        raise click.ClickException(f"Service '{tag}' has no 'cli' method configured.")

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        """Resolve the service, then store its routing in ``ctx.params`` for the callback.

        ``get_command`` has already computed it, but help and shell completion call ``get_command`` on its own,
        so only this path may store it.
        """
        cmd_name, cmd, rest = super().resolve_command(ctx, args)
        if cmd_name:
            ctx.params.update(Services.routing(ctx, Services.get_tag(cmd_name)))
        return cmd_name, cmd, rest

    @staticmethod
    def is_import(ctx: click.Context) -> bool:
        return bool(ctx.params.get("import_file") or (ctx.parent and ctx.parent.params.get("import_file")))

    @staticmethod
    def routing(ctx: click.Context, tag: str) -> dict[str, Any]:
        """The ``remote`` and ``server`` values for one service: CLI/env, then ``services.<TAG>.dl``, then defaults.

        Built from the parameter sources, never read back from ``ctx.params``: help and shell completion resolve
        every service on one context, so a value stored for one service must not route the next one.
        An import never routes.
        """
        if Services.is_import(ctx):
            return {}
        service_dl = (ci_get(config.services, tag) or {}).get("dl") or {}
        routing: dict[str, Any] = {}
        for param in ctx.command.params:
            name = param.name
            if name not in ROUTING_PARAMS or name not in ctx.params:
                continue
            if ctx.get_parameter_source(name) not in (ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP):
                routing[name] = ctx.params[name]
                continue
            value = service_dl.get(name)
            try:
                routing[name] = param.type_cast_value(ctx, param.get_default(ctx) if value is None else value)
            except click.BadParameter as e:
                raise click.ClickException(f"services.{tag}.dl.{name}: {e.format_message()}") from e
        return routing

    @staticmethod
    def docstring_help(doc: str) -> str:
        """Format a service docstring for Click help, one \\b per paragraph so Click keeps the layout.

        The first paragraph stays unprefixed: it is the summary line, and a \\b there
        renders as a stray blank line and empties click's derived short help.
        """
        doc = inspect.cleandoc(doc)
        if "\b" in doc:
            return doc
        first, *rest = doc.split("\n\n")
        return "\n\n".join([first] + [f"\b\n{p}" for p in rest])

    @staticmethod
    def fetch_remote_services(server_name: str | None) -> list[dict] | None:
        """Fetch the service list from the remote server (cached); None when it is unreachable."""
        from downstream.downloader.core.remote_service import remote_service_list, resolve_server

        resolve_server(server_name)  # a bad --server raises its ClickException, not "unreachable"
        return remote_service_list(server_name)

    @staticmethod
    def make_remote_command(name: str, server_name: str | None) -> click.Command:
        """Make a Click command for a remote service, with the options the remote server gives."""
        # A failed fetch (None) means the remote server was unreachable, not that the name is
        # invalid - fall through to a bare stub so `-h` keeps working offline.
        services = Services.fetch_remote_services(server_name)
        if services is None:
            svc_info = None
            tag = Services.get_tag(name)
        else:
            # Resolve against the remote server's tags and aliases, not the local tables: the
            # two drift apart as soon as either side's services change. Tags win over aliases,
            # as in local get_tag.
            from downstream.downloader.core.remote_service import find_remote_service

            svc_info = find_remote_service(services, name)
            if svc_info is None:
                if services:
                    available = ", ".join(sorted(svc["tag"] for svc in services))
                    raise click.ClickException(
                        f"The remote server does not offer a service named '{name}', available: {available}"
                    )
                raise click.ClickException("The remote server offers no services to your API key.")
            tag = svc_info["tag"]
        short_help = svc_info.get("url") if svc_info else None
        help_text = svc_info.get("help") if svc_info else None
        if help_text:
            help_text = Services.docstring_help(help_text)
        cli_params = svc_info.get("cli_params") if svc_info else None

        title_arg = next(
            (p for p in cli_params or [] if p.get("kind") == "argument" and p.get("name") == "title"), None
        )

        @click.command(name=tag, short_help=short_help, help=help_text)
        @click.argument("title", type=str, required=bool(title_arg.get("required", True)) if title_arg else True)
        @click.pass_context
        def remote_cli(ctx: click.Context, title: str, **kwargs: object) -> object:
            from downstream.downloader.core.remote_service import make_remote_service

            return make_remote_service(ctx, server_name, tag, title, {"service_params": kwargs})

        if cli_params:
            for param in cli_params:
                if param.get("kind") == "option":
                    opts = param.get("opts", [f"--{param['name']}"])
                    opts = [*opts, *(f" /{s}" for s in param.get("secondary_opts") or [])]
                    kwargs: dict = {}
                    if param.get("is_flag"):
                        kwargs["is_flag"] = True
                        kwargs["default"] = param.get("default", False)
                    else:
                        kwargs["default"] = param.get("default")
                        choices = param.get("choices")
                        kwargs["type"] = click.Choice(choices, case_sensitive=False) if choices else str
                        if param.get("multiple"):
                            kwargs["multiple"] = True
                    if param.get("help"):
                        kwargs["help"] = param["help"]
                    remote_cli = click.option(param["name"], *opts, **kwargs)(remote_cli)

        return remote_cli

    @staticmethod
    def make_import_command(tag: str, ctx: click.Context) -> click.Command:
        """Make a synthetic command that yields an ImportService from an export JSON.

        Mirrors how downstream wires remote services, so dl.py's result() runs unchanged.
        """

        @click.command(name=tag, short_help="Reconstruct a download from an export JSON.")
        @click.argument("title", type=str, required=False, default="")
        @click.pass_context
        def import_cli(ctx: click.Context, title: str, **kwargs: object) -> object:
            from downstream.downloader.core.import_service import ImportService

            import_file = ctx.params.get("import_file") or (
                ctx.parent.params.get("import_file") if ctx.parent else None
            )
            return ImportService(ctx, tag, title, import_file)

        return import_cli

    @staticmethod
    def get_tags() -> list[str]:
        """Returns a list of service tags from all available Services."""
        return [x.parent.stem for x in SERVICES]

    @staticmethod
    def get_path(name: str) -> Path:
        """Get the directory path of a command."""
        tag = Services.get_tag(name)

        for service in SERVICES:
            if service.parent.stem == tag:
                return service.parent
        raise KeyError(f"There is no Service added by the Tag '{name}'")

    @staticmethod
    def get_tag(value: str) -> str:
        """
        Get the Service Tag (the name of the service's directory, not one of its aliases) by an Alias.
        Input value can be of any case-sensitivity, and so can the alias it matches.
        A real tag always wins over an alias: services do declare aliases that collide with another service's tag.
        This method returns the original input value if it does not match a service tag.
        """
        value_lower = value.lower()
        paths = list(SERVICES)
        tags = [path.parent.stem for path in paths]

        for tag in tags:
            if value_lower == tag.lower():
                return tag

        for path, tag in zip(paths, tags, strict=True):
            if tag not in ALIASES:
                aliases = _extract_aliases_from_source(path, tag)
                if isinstance(aliases, tuple) and not any(value_lower == alias.lower() for alias in aliases):
                    continue
                # Confirm a static hit before letting a broken plugin claim an alias.
                ensure_loaded(tag)
            if any(value_lower == alias.lower() for alias in ALIASES.get(tag, ())):
                return tag

        return value

    @staticmethod
    def load(tag: str) -> type[Service]:
        """Load a Service module by Service tag."""
        module = ensure_loaded(tag)
        if module:
            return module

        raise KeyError(f"There is no Service added by the Tag '{tag}'")

    @staticmethod
    def get_vault_tag(name: str) -> str:
        """Find the key-vault namespace tag for a service.

        Returns the service's VAULT_TAG override when set, otherwise its own tag.
        Falls back to the resolved tag for non-local services (remote/import).
        """
        tag = Services.get_tag(name)
        try:
            service = Services.load(tag)
        except KeyError:
            return tag
        return getattr(service, "VAULT_TAG", None) or tag


__all__ = ("CandidateServiceMetadata", "Services")
