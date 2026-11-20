"""Importable external service adapter loader and discovery contract."""

from __future__ import annotations

import importlib
import re
import shutil
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel, Field
from ruamel.yaml import YAML

from downstream.secrets_store import SecretNotFoundError, SecretStore

AdapterErrorCode = Literal[
    "not_found",
    "load_failed",
    "auth_required",
    "geo_blocked",
    "upstream_error",
    "invalid_manifest",
]

_SAFE_TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")


class AdapterError(RuntimeError):
    """Classified failure raised while loading or running a service adapter."""

    def __init__(self, code: AdapterErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: AdapterErrorCode = code


class TitleInfo(BaseModel):
    """Normalized title descriptor returned by an adapter."""

    id: str
    name: str
    kind: Literal["episode", "movie", "unknown"] = "unknown"
    season: int | None = None
    episode: int | None = None
    episode_name: str | None = None
    year: int | None = None


class TrackInfo(BaseModel):
    """Normalized media track descriptor."""

    id: str
    kind: Literal["video", "audio", "subtitle"]
    url: str
    codec: str | None = None
    height: int | None = None
    language: str | None = None
    drm: str | None = None


class TrackSet(BaseModel):
    """Discovered video, audio, and subtitle tracks for a title."""

    videos: list[TrackInfo] = Field(default_factory=list)
    audio: list[TrackInfo] = Field(default_factory=list)
    subtitles: list[TrackInfo] = Field(default_factory=list)


class DiscoveryResult(BaseModel):
    """Result of loading an adapter and querying title + track metadata."""

    service: str
    titles: list[TitleInfo]
    tracks: TrackSet
    headers: dict[str, str] = Field(default_factory=dict)


class ReloadResult(BaseModel):
    """Result of hot-reloading an external service adapter in the running process."""

    service: str
    reloaded: Literal[True] = True
    generation: int
    evicted_modules: list[str]


class _ServiceFence:
    """Reader/writer gate ensuring reloads wait for in-flight jobs on the same service tag."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        self._reader_threads: dict[int, int] = {}
        self.generation = 0

    @contextmanager
    def read(self) -> Iterator[None]:
        tid = threading.get_ident()
        with self._cond:
            if self._reader_threads.get(tid, 0) > 0:
                self._reader_threads[tid] += 1
            else:
                while self._writer or self._waiting_writers > 0:
                    self._cond.wait()
                self._readers += 1
                self._reader_threads[tid] = 1
        try:
            yield
        finally:
            with self._cond:
                depth = self._reader_threads.get(tid, 1) - 1
                if depth <= 0:
                    self._reader_threads.pop(tid, None)
                    self._readers -= 1
                    if self._readers == 0:
                        self._cond.notify_all()
                else:
                    self._reader_threads[tid] = depth

    @contextmanager
    def write(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


_FENCES_GUARD = threading.Lock()
_SERVICE_FENCES: dict[tuple[Path, str], _ServiceFence] = {}


def _fence_for(root: Path, tag: str) -> _ServiceFence:
    key = (root.resolve(), tag)
    with _FENCES_GUARD:
        fence = _SERVICE_FENCES.get(key)
        if fence is None:
            fence = _ServiceFence()
            _SERVICE_FENCES[key] = fence
        return fence


def _validate_tag(tag: str) -> str:
    if not _SAFE_TAG_RE.match(tag):
        raise AdapterError("not_found", f"Invalid adapter tag: {tag!r}")
    return tag


def _module_is_under(module: Any, root: Path) -> bool:
    mod_file = getattr(module, "__file__", None)
    if not mod_file:
        return False
    try:
        Path(mod_file).resolve().relative_to(root)
    except ValueError:
        return False
    return True


def _extract_url(raw_url: Any) -> str:
    if isinstance(raw_url, list) and raw_url:
        return str(raw_url[0])
    return str(raw_url or "")


def _normalize_unshackle_title(raw: Any) -> TitleInfo:
    cls_name = type(raw).__name__.lower()
    kind: Literal["episode", "movie", "unknown"]
    if "episode" in cls_name:
        kind = "episode"
    elif "movie" in cls_name:
        kind = "movie"
    else:
        kind = "unknown"
    season = getattr(raw, "season", None)
    episode = getattr(raw, "number", None)
    raw_title = getattr(raw, "title", None)
    raw_name = getattr(raw, "name", None)
    year = getattr(raw, "year", None)
    if kind == "episode":
        # In unshackle Episode: .title is the series name and .name is the episode name.
        name = str(raw_title or raw_name or "")
        ep_name = str(raw_name) if raw_name else None
    else:
        name = str(raw_name or raw_title or "")
        ep_name = None
    return TitleInfo(
        id=str(getattr(raw, "id", "")),
        name=name,
        kind=kind,
        season=int(season) if isinstance(season, int) else None,
        episode=int(episode) if isinstance(episode, int) else None,
        episode_name=ep_name,
        year=int(year) if isinstance(year, int) else None,
    )


def _normalize_unshackle_track(raw: Any, kind: Literal["video", "audio", "subtitle"]) -> TrackInfo:
    codec_obj = getattr(raw, "codec", None)
    codec = getattr(codec_obj, "name", None) or (str(codec_obj) if codec_obj is not None else None)
    drm_obj = getattr(raw, "drm", None)
    drm: str | None = None
    if isinstance(drm_obj, list) and drm_obj:
        drm = ",".join(type(d).__name__ for d in drm_obj)
    elif drm_obj:
        drm = type(drm_obj).__name__
    lang = getattr(raw, "language", None)
    height = getattr(raw, "height", None)
    return TrackInfo(
        id=str(getattr(raw, "id", "")),
        kind=kind,
        url=_extract_url(getattr(raw, "url", "")),
        codec=str(codec) if codec else None,
        height=int(height) if isinstance(height, int) else None,
        language=str(lang) if lang is not None else None,
        drm=drm,
    )


def _classify_exception(exc: Exception, tag: str) -> AdapterError:
    if isinstance(exc, AdapterError):
        return exc
    msg = str(exc) or type(exc).__name__
    lower = msg.lower()
    if isinstance(exc, PermissionError) or any(
        w in lower for w in ("auth", "login", "sign-in", "401", "403")
    ):
        return AdapterError("auth_required", f"{tag}: {msg}")
    if any(w in lower for w in ("geo", "region", "territory")):
        return AdapterError("geo_blocked", f"{tag}: {msg}")
    if any(w in lower for w in ("manifest", "m3u8", "mpd")):
        return AdapterError("invalid_manifest", f"{tag}: {msg}")
    return AdapterError("upstream_error", f"{tag}: {msg}")


class AdapterLoader:
    """Loads external service adapter packages from a configured services directory."""

    def __init__(self, services_dir: Path, secret_store: SecretStore | None = None) -> None:
        self._services_dir = services_dir
        self._secret_store = secret_store

    @property
    def services_dir(self) -> Path:
        return self._services_dir

    @contextmanager
    def use_adapter(self, tag: str) -> Iterator[None]:
        """Acquire a shared in-flight lease on `tag` so reloads wait until this work finishes."""
        safe = _validate_tag(tag)
        fence = _fence_for(self._services_dir, safe)
        with fence.read():
            yield

    def reload_package(
        self,
        tag: str,
        *,
        reload_shared_helpers: bool = True,
        clear_pycache: bool = True,
    ) -> ReloadResult:
        """Hot-reload `<services_dir>/<tag>` in-place for the next job without restarting."""
        safe = _validate_tag(tag)
        root = self._services_dir.resolve()
        pkg_dir = root / safe
        if not (pkg_dir / "__init__.py").is_file():
            raise AdapterError("not_found", f"Adapter {safe!r} not found under configured services directory")

        fence = _fence_for(root, safe)
        with fence.write():
            prefix = f"{safe}."
            to_evict: list[str] = []
            for mod_name, mod_obj in list(sys.modules.items()):
                if mod_name == safe or mod_name.startswith(prefix):
                    to_evict.append(mod_name)
                elif reload_shared_helpers and _module_is_under(mod_obj, root):
                    mod_file = getattr(mod_obj, "__file__", None)
                    if mod_file and Path(mod_file).resolve().parent == root:
                        to_evict.append(mod_name)

            saved = {name: sys.modules[name] for name in to_evict if name in sys.modules}
            try:
                if clear_pycache:
                    for pycache in list(pkg_dir.rglob("__pycache__")):
                        shutil.rmtree(pycache)
                    root_pycache = root / "__pycache__"
                    if reload_shared_helpers and root_pycache.is_dir():
                        shutil.rmtree(root_pycache)

                for mod_name in to_evict:
                    sys.modules.pop(mod_name, None)

                importlib.invalidate_caches()
                self.load_package(safe)
                fence.generation += 1
                return ReloadResult(
                    service=safe,
                    generation=fence.generation,
                    evicted_modules=sorted(set(to_evict)),
                )
            except Exception as exc:
                # Roll back previous module references so failed reloads do not corrupt runtime state.
                for mod_name in list(sys.modules):
                    if mod_name == safe or mod_name.startswith(prefix):
                        sys.modules.pop(mod_name, None)
                sys.modules.update(saved)
                if isinstance(exc, AdapterError):
                    raise
                raise AdapterError("load_failed", f"Failed to reload adapter {safe!r}: {exc}") from None

    def list_adapters(self) -> list[str]:
        """Return sorted adapter tags that contain an importable `__init__.py`."""
        if not self._services_dir.is_dir():
            return []
        tags: list[str] = []
        for entry in sorted(self._services_dir.iterdir()):
            if entry.is_dir() and _SAFE_TAG_RE.match(entry.name) and (entry / "__init__.py").is_file():
                tags.append(entry.name)
        return tags

    def load_package(self, tag: str) -> tuple[Any, dict[str, Any]]:
        """Import `<services_dir>/<tag>` and its optional `config.yaml`."""
        safe = _validate_tag(tag)
        root = self._services_dir.resolve()
        pkg_init = root / safe / "__init__.py"
        if not pkg_init.is_file():
            raise AdapterError("not_found", f"Adapter {safe!r} not found under configured services directory")

        existing = sys.modules.get(safe)
        if existing is not None and not _module_is_under(existing, root):
            # Evict stale module from a different services root (e.g. across tests/reloads).
            prefix = f"{safe}."
            for mod_name in [n for n in list(sys.modules) if n == safe or n.startswith(prefix)]:
                del sys.modules[mod_name]

        # Also evict any root-level helper module shadowing a `.py` file in this services root.
        for helper_py in root.glob("*.py"):
            helper_name = helper_py.stem
            helper_mod = sys.modules.get(helper_name)
            if helper_mod is not None and not _module_is_under(helper_mod, root):
                del sys.modules[helper_name]

        root_str = str(root)
        if root_str in sys.path:
            sys.path.remove(root_str)
        sys.path.insert(0, root_str)
        importlib.invalidate_caches()

        try:
            module = importlib.import_module(safe)
        except Exception as exc:
            raise AdapterError("load_failed", f"Failed to import adapter {safe!r}: {exc}") from None

        if not _module_is_under(module, root):
            raise AdapterError("load_failed", f"Adapter {safe!r} resolved outside services directory")

        cfg_path = root / safe / "config.yaml"
        cfg: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = YAML(typ="safe").load(cfg_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise AdapterError(
                    "load_failed", f"Invalid adapter config.yaml for {safe!r}: {exc}"
                ) from None
            if isinstance(loaded, dict):
                cfg = loaded
        return module, cfg

    def _resolve_cookie_text(self, cookie_ref: str | None) -> str | None:
        if not cookie_ref or self._secret_store is None:
            return None
        prefix = "secret://cookies/"
        if not cookie_ref.startswith(prefix):
            return None
        provider = cookie_ref.removeprefix(prefix)
        try:
            return self._secret_store.read_cookies(provider)
        except SecretNotFoundError:
            return None

    def discover(
        self,
        tag: str,
        title: str,
        *,
        profile: str = "default",
        cookie_ref: str | None = None,
        extra_config: Mapping[str, Any] | None = None,
    ) -> DiscoveryResult:
        """Load `<tag>` and discover titles and tracks for `title`."""
        with self.use_adapter(tag):
            module, cfg = self.load_package(tag)
            adapter_cls = getattr(module, tag, None)
            if adapter_cls is None:
                raise AdapterError("load_failed", f"Adapter module {tag!r} does not define class {tag}")

            merged_cfg = {**cfg, **(dict(extra_config) if extra_config else {})}
            cookies = self._resolve_cookie_text(cookie_ref)

            # Path 1: DownStream native adapter protocol (`discover(query)`).
            if hasattr(adapter_cls, "discover") and callable(adapter_cls.discover):
                try:
                    instance = adapter_cls(config=merged_cfg, cookies=cookies)
                    raw_result = instance.discover(title)
                    titles = [TitleInfo.model_validate(item) for item in raw_result.get("titles", [])]
                    tracks = TrackSet.model_validate(raw_result.get("tracks", {}))
                except Exception as exc:
                    raise _classify_exception(exc, tag) from None
                if not titles:
                    raise AdapterError("not_found", f"{tag}: no titles found for {title!r}")
                return DiscoveryResult(service=tag, titles=titles, tracks=tracks)

            # Path 2: Unmodified unshackle/Molt Service subclass (`cli`, `get_titles`, `get_tracks`).
            if hasattr(adapter_cls, "cli") and hasattr(adapter_cls, "get_titles"):
                try:
                    import click

                    ctx = click.Context(adapter_cls.cli)
                    ctx.obj = SimpleNamespace(
                        config=merged_cfg,
                        cdm=None,
                        proxy_providers=[],
                        profile=profile,
                    )
                    svc = adapter_cls(ctx, title)
                    raw_titles = list(svc.get_titles())
                    if not raw_titles:
                        raise AdapterError("not_found", f"{tag}: no titles found for {title!r}")
                    first_raw = raw_titles[0]
                    raw_tracks = svc.get_tracks(first_raw)
                    titles = [_normalize_unshackle_title(t) for t in raw_titles]
                    tracks = TrackSet(
                        videos=[
                            _normalize_unshackle_track(v, "video") for v in getattr(raw_tracks, "videos", [])
                        ],
                        audio=[
                            _normalize_unshackle_track(a, "audio") for a in getattr(raw_tracks, "audio", [])
                        ],
                        subtitles=[
                            _normalize_unshackle_track(s, "subtitle")
                            for s in getattr(raw_tracks, "subtitles", [])
                        ],
                    )
                    safe_headers: dict[str, str] = {}
                    sess_headers = getattr(getattr(svc, "session", None), "headers", None)
                    if isinstance(sess_headers, Mapping):
                        for hdr_key in ("User-Agent", "Referer", "Origin"):
                            for k, v in sess_headers.items():
                                if str(k).lower() == hdr_key.lower() and v:
                                    safe_headers[hdr_key] = str(v)
                    return DiscoveryResult(service=tag, titles=titles, tracks=tracks, headers=safe_headers)
                except Exception as exc:
                    raise _classify_exception(exc, tag) from None

            raise AdapterError("load_failed", f"Adapter {tag!r} does not implement a supported contract")
