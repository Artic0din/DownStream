"""Single locked, immutable-snapshot configuration store for DownStream's web & scheduler subsystem.

Replaces the duplicate YAML caches that previously lived in ``sync.py`` (``_READ``) and
``web.py`` (``config_read``) with one lock-protected cache whose snapshots are swapped
atomically, eliminating torn stamp/payload reads under concurrent access.
"""

from __future__ import annotations

import copy
import logging
import math
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

import yaml

from downstream.migration import LEGACY_ENV_ALIASES, LEGACY_WEB_SETTING_KEYS, legacy_web_config_path, resolve_env
from downstream.web import recheck
from downstream.web.files import PRIVATE, file_stamp, write_atomic

log = logging.getLogger("downstream.web.config_store")

_DICT_SECTIONS = frozenset({"settings", "auth", "defaults", "service_defaults", "series", "movies", "notifications"})
_LIST_SECTIONS = frozenset({"tmdb_countries", "hidden_series", "quality_ladders", "scoring_rules"})


class ConfigCorruptError(RuntimeError):
    """Raised when a write is attempted while config.yaml on disk is malformed or has invalid section types."""


T = TypeVar("T")

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

# Everything a user sets from the web UI's Settings (the ``settings:`` section of config.yaml).
# Environment variables fill in only what that section leaves empty so Docker setups can seed it.
SETTINGS_DEFAULTS: dict[str, Any] = {
    **recheck.Policy().settings("movies"),
    **recheck.Policy().settings("tv"),
    "downloads": "",
    "downloader_downloads": "",
    "cookies_dir": "",
    "cache_dir": "",
    "downloader_config_dir": "",
    "downloader_temp_dir": "",
    "sonarr_url": "",
    "sonarr_public_url": "",
    "sonarr_api_key": "",
    "sonarr_downloads": "",
    "radarr_url": "",
    "radarr_api_key": "",
    "radarr_downloads": "",
    "country": "AU",
    "timezone": "Australia/Melbourne",
    "language": "en",
    "tmdb_api_key": "",
    "sync_every_hours": 2,
    "auto_days": 14,
    "late_warning_hours": 24,
    "burst_every_seconds": 30,
    "burst_minutes": 10,
    "leftovers_days": 14,
    "downloads_at_once": 0,
    "history_keep": 300,
    "history_days": 60,
    "backup_every_days": 0,
    "backup_keep": 14,
    "backup_remote": "",
    "backup_remote_url": "",
    "backup_remote_user": "",
    "backup_remote_secret": "",
    "backup_remote_bucket": "",
    "backup_remote_region": "",
    "backup_passphrase": "",
    "proxy_auth_header": "",
    "proxy_auth_from": "",
    "min_free_gb": 0,
    "movie_audio": "",
    "movie_subtitles": "",
    "audio_accept": "",
    "audio_prefer": "",
    "upgrade_days": 30,
    "upgrade_recheck_days": 30,
    "upgrade_max_age_years": 0,
    "upgrade_check_days": 7,
    "upgrade_recheck_spread": 25,
    "upgrade_check_new": False,
    "upgrade_other_groups": False,
    "upgrade_mode": "redownload",
    "library_sonarr_root": "",
    "library_local_root": "",
    "add_track_other_source": "ask",
    "release_learn": False,
    "download_from": "",
    "download_to": "",
    "download_window_bursts": False,
    "spoiler_free": False,
    "subs_accept": "",
    "debug": False,
    "download_only": False,
    "quality_ladder": "",
    "movie_quality_ladder": "",
    "service_priority": [],
    "upgrade_by_service_priority": True,
    "workers": [],
    "after_download_url": "",
}

SETTINGS_FROM_ENV: dict[str, str] = {
    "downloads": "DOWNLOADS",
    "downloader_downloads": "DOWNSTREAM_DOWNLOADS",
    "cookies_dir": "COOKIES_DIR",
    "cache_dir": "CACHE_DIR",
    "downloader_config_dir": "DOWNSTREAM_CONFIG_DIR",
    "downloader_temp_dir": "DOWNSTREAM_TEMP_DIR",
    "sonarr_url": "SONARR_URL",
    "sonarr_api_key": "SONARR_API_KEY",
    "sonarr_downloads": "SONARR_DOWNLOADS",
    "timezone": "TZ",
}

ConfigStamp = tuple[str, tuple[int, int, int]] | tuple[()]


def _series_id(key: Any) -> Any:
    if isinstance(key, str) and key.isascii() and key.isdigit():
        try:
            return int(key)
        except ValueError:  # Beyond Python's integer digit limit.
            pass
    return key


def _series_by_id(series: Mapping) -> dict:
    # As in the upgrade scan, the last occurrence of a TVDB ID wins.
    return {_series_id(key): show for key, show in series.items()}


def _freeze_value(value: Any, *, _active: set[int] | None = None, strict: bool = False) -> Any:
    """Recursively freeze dicts and lists so read-only snapshot views cannot mutate cached state.

    Distinguishes true container cycles (active ancestor on the recursion stack) from non-cyclic
    shared YAML aliases. When ``strict=True``, raises ``ValueError`` on a cycle; otherwise replaces
    cyclic back-edges with ``None`` so hand-edited files cannot brick config/auth reads.
    """
    if isinstance(value, dict):
        obj_id = id(value)
        active = _active if _active is not None else set()
        if obj_id in active:
            if strict:
                raise ValueError("Cyclic configuration structure is not allowed")
            return None
        active.add(obj_id)
        try:
            return MappingProxyType({k: _freeze_value(v, _active=active, strict=strict) for k, v in value.items()})
        finally:
            active.remove(obj_id)
    if isinstance(value, set):
        return frozenset(value)
    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        active = _active if _active is not None else set()
        if obj_id in active:
            if strict:
                raise ValueError("Cyclic configuration structure is not allowed")
            return None
        active.add(obj_id)
        try:
            return tuple(_freeze_value(v, _active=active, strict=strict) for v in value)
        finally:
            active.remove(obj_id)
    return value


@dataclass(frozen=True)
class ConfigSnapshot:
    """Immutable view of a parsed config.yaml paired with its filesystem stamp.

    ``_data`` is never mutated after construction; callers needing a mutable copy
    call :meth:`copy` while hot read-only paths use deeply frozen :attr:`raw` or :meth:`auth`.
    """

    source: Path | None = None
    stamp: ConfigStamp = ()
    generation: int = 0
    _data: dict[str, Any] = field(default_factory=dict, repr=False)
    _frozen: Mapping[str, Any] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_frozen", _freeze_value(self._data))

    @property
    def raw(self) -> Mapping[str, Any]:
        return self._frozen

    def copy(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def copy_for_save(self, config: dict[str, Any]) -> dict[str, Any]:
        """Apply edits to the winning entry, keeping the original keys and any shadowed entries."""
        series = config.get("series")
        original = self._data.get("series")
        if not isinstance(original, dict) or not isinstance(series, dict):
            return copy.deepcopy(config)
        if not any(isinstance(k, str) for k in original) or any(_series_id(k) != k for k in series):
            return copy.deepcopy(config)
        keys = {_series_id(k): k for k in original}
        saved = {k: v for k, v in original.items() if _series_id(k) in series}
        for tvdb, show in series.items():
            saved[keys.get(tvdb, tvdb)] = show
        return copy.deepcopy({**config, "series": saved})

    def auth(self) -> dict[str, Any]:
        auth = self._data.get("auth")
        return dict(auth) if isinstance(auth, Mapping) else {}


EMPTY_SNAPSHOT = ConfigSnapshot()


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return float(default)
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return parsed if math.isfinite(parsed) else float(default)


def _coerce_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return int(default)


def _coerce_timedelta_hours(value: Any, default: float) -> timedelta:
    hours = _coerce_float(value, default)
    try:
        return timedelta(hours=hours)
    except OverflowError:
        return timedelta(hours=float(default))


@dataclass(frozen=True)
class SettingsSnapshot:
    """Derived runtime settings computed from a merged settings dictionary (deeply immutable)."""

    values: Mapping[str, Any]
    debug: bool
    sonarr_url: str
    sonarr_headers: Mapping[str, str]
    downloads: Path
    timezone: ZoneInfo
    late_after: timedelta
    auto_days: float
    runs_keep: int
    runs_max_days: int

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any], *, data_dir: Path) -> SettingsSnapshot:
        values = dict(settings)
        debug = values.get("debug") in (True, "true", "on", 1)
        sonarr_url = str(values.get("sonarr_url") or "").rstrip("/")
        sonarr_headers = {"X-Api-Key": str(values.get("sonarr_api_key") or "")}
        downloads_raw = values.get("downloads")
        downloads = Path(
            str(downloads_raw)
            if isinstance(downloads_raw, (str, os.PathLike)) and str(downloads_raw)
            else data_dir / "downloads"
        )
        try:
            tz = ZoneInfo(str(values.get("timezone") or ""))
        except (KeyError, ValueError, TypeError, OSError):
            tz = ZoneInfo("Australia/Melbourne")
        late_after = _coerce_timedelta_hours(values.get("late_warning_hours"), SETTINGS_DEFAULTS["late_warning_hours"])
        auto_days = _coerce_float(values.get("auto_days"), SETTINGS_DEFAULTS["auto_days"])
        runs_keep = _coerce_int(values.get("history_keep"), SETTINGS_DEFAULTS["history_keep"])
        runs_max_days = _coerce_int(values.get("history_days"), SETTINGS_DEFAULTS["history_days"])
        return cls(
            values=_freeze_value(values),
            debug=debug,
            sonarr_url=sonarr_url,
            sonarr_headers=_freeze_value(sonarr_headers),
            downloads=downloads,
            timezone=tz,
            late_after=late_after,
            auto_days=auto_days,
            runs_keep=runs_keep,
            runs_max_days=runs_max_days,
        )


def default_resolve_read_path(canonical: Path) -> Path:
    """Resolve the read-only web config source, falling back to legacy config.yaml without modifying it."""
    if not canonical.exists() and not resolve_env("DOWNSTREAM_DATA", ""):
        if legacy := legacy_web_config_path():
            return legacy
    return canonical


class ConfigStore:
    """Thread-safe YAML configuration store with atomic immutable snapshots and write locking."""

    def __init__(
        self,
        config_path: Path | Callable[[], Path],
        *,
        data_dir: Path | Callable[[], Path] | None = None,
        resolve_read_path: Callable[[Path], Path] | None = None,
        env_getter: Callable[[str], str | None] | None = None,
        on_external_reload: Callable[[dict[str, Any]], None] | None = None,
        on_write: Callable[[dict[str, Any]], None] | None = None,
        ladders_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._config_path = config_path
        self._data_dir = data_dir
        self._resolve_read_path = resolve_read_path or default_resolve_read_path
        self._custom_env_getter = env_getter
        self._on_external_reload = on_external_reload
        self._on_write = on_write
        self._ladders_fn = ladders_fn
        self.lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._callback_lock = threading.Lock()
        self._generation: int = 0
        self._applied_generation: int = 0
        self._observed_missing: bool = False
        self._bad_stamp: ConfigStamp = ()
        self._corrupt_stamp: ConfigStamp = ()
        self._last_read_error: str | None = None
        self._last_error: str | None = None
        self._snapshot: ConfigSnapshot = EMPTY_SNAPSHOT
        self._settings: SettingsSnapshot | None = None
        self._settings_generation: int = -1
        self._normalized: tuple[int, object, Mapping[str, Any]] | None = None

    @property
    def load_error(self) -> str | None:
        """Return the active error when config.yaml on disk is unreadable, unparseable, or has wrong section types."""
        try:
            _, stamp = self._current_disk_stamp(self.config_path())
        except OSError as exc:
            return f"config.yaml could not be read ({type(exc).__name__})"
        with self._cache_lock:
            if self._last_read_error is not None:
                return self._last_read_error
            if stamp and stamp in (self._bad_stamp, self._corrupt_stamp):
                return self._last_error or "config.yaml has invalid structure"
            return None

    def _resolve_setting_env(self, canonical: str) -> str | None:
        if self._custom_env_getter is None:
            return resolve_env(canonical) or None
        if val := self._custom_env_getter(canonical):
            return val
        for alias in LEGACY_ENV_ALIASES.get(canonical, ()):
            if val := self._custom_env_getter(alias):
                return val
        return None

    def settings_env_signature(self) -> tuple[str | None, ...]:
        """Use the same canonical names, aliases and coordinator overrides as load_settings."""
        return tuple(self._resolve_setting_env(name) for name in SETTINGS_FROM_ENV.values())

    def config_path(self) -> Path:
        return self._config_path() if callable(self._config_path) else self._config_path

    def data_dir(self) -> Path:
        if self._data_dir is not None:
            return self._data_dir() if callable(self._data_dir) else self._data_dir
        return self.config_path().parent

    def configure_hooks(
        self,
        *,
        config_path: Path | Callable[[], Path] | None = None,
        resolve_read_path: Callable[[Path], Path] | None = None,
        on_external_reload: Callable[[dict[str, Any]], None] | None = None,
        on_write: Callable[[dict[str, Any]], None] | None = None,
        ladders_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    ) -> None:
        """Bind or replace path/callback hooks (used by web.py to share sync.py's store)."""
        with self._cache_lock:
            if config_path is not None:
                self._config_path = config_path
            if resolve_read_path is not None:
                self._resolve_read_path = resolve_read_path
            if on_external_reload is not None:
                self._on_external_reload = on_external_reload
            if on_write is not None:
                self._on_write = on_write
            if ladders_fn is not None:
                self._ladders_fn = ladders_fn

    def invalidate(self) -> None:
        """Drop the cached snapshot so the next read parses from disk."""
        with self._cache_lock:
            self._generation += 1
            self._observed_missing = False
            self._bad_stamp = ()
            self._corrupt_stamp = ()
            self._last_read_error = None
            self._last_error = None
            self._snapshot = ConfigSnapshot(generation=self._generation)

    def _current_disk_stamp(self, canonical: Path) -> tuple[Path, ConfigStamp]:
        source = self._resolve_read_path(canonical)
        try:
            return source, (str(source), file_stamp(source))
        except FileNotFoundError:
            return source, ()

    def _dispatch_callback(
        self,
        generation: int,
        payload: dict[str, Any],
        callback: Callable[[dict[str, Any]], None],
    ) -> None:
        """Serialize reload/write callbacks strictly outside ``_cache_lock`` in monotonic generation order."""
        with self._callback_lock:
            with self._cache_lock:
                if generation <= self._applied_generation:
                    return
                latest = self._snapshot
                if latest.generation > generation and latest.stamp:
                    payload = latest.copy()
                    generation = latest.generation
                self._applied_generation = generation
            callback(payload)

    def snapshot(self) -> ConfigSnapshot:
        """Return an immutable snapshot of config.yaml, reparsing only when path or stamp changes.

        Revalidates the file stamp before publishing so a slow reader can never overwrite a
        newer snapshot or reapply older derived settings.
        """
        for _ in range(8):
            canonical = self.config_path()
            try:
                source, stamp = self._current_disk_stamp(canonical)
            except OSError as exc:
                err_label = type(exc).__name__
                log.warning("Could not stat config %s (%s)", canonical, err_label)
                with self._cache_lock:
                    self._last_read_error = f"config.yaml could not be read ({err_label})"
                    return self._snapshot

            with self._cache_lock:
                cached = self._snapshot
                seen_gen = self._generation
                if stamp and (cached.stamp == stamp or self._bad_stamp == stamp) and self._last_read_error is None:
                    return cached
                if not stamp and not cached.stamp and self._last_read_error is None:
                    self._observed_missing = True
                    return cached

            if stamp:
                try:
                    text = source.read_text(encoding="utf8")
                    post_stamp: ConfigStamp = (str(source), file_stamp(source))
                except FileNotFoundError:
                    stamp = ()
                    parsed: dict[str, Any] = {}
                except UnicodeDecodeError as exc:
                    err_label = type(exc).__name__
                    log.warning("Could not decode config %s as UTF-8 (%s)", source, err_label)
                    with self._cache_lock:
                        self._bad_stamp = stamp
                        self._last_read_error = None
                        self._last_error = f"config.yaml could not be decoded ({err_label})"
                        return self._snapshot
                except OSError as exc:
                    # Transient permission/IO errors are not cached against the file stamp so chmod recovery works,
                    # but _last_read_error still blocks destructive writes and first-run setup until a read succeeds.
                    err_label = type(exc).__name__
                    log.warning("Could not read config %s (%s)", source, err_label)
                    with self._cache_lock:
                        self._last_read_error = f"config.yaml could not be read ({err_label})"
                        return self._snapshot
                else:
                    if post_stamp != stamp:
                        continue  # File changed mid-read; re-read cleanly.
                    try:
                        loaded = yaml.load(text, Loader=YAML_LOADER)  # nosec B506 - YAML_LOADER is CSafeLoader/SafeLoader
                    except (yaml.YAMLError, ValueError, KeyError, IndexError, AttributeError) as exc:
                        err_label = type(exc).__name__
                        log.warning("Ignoring malformed YAML in %s (%s)", source, err_label)
                        with self._cache_lock:
                            self._bad_stamp = stamp
                            self._last_read_error = None
                            self._last_error = f"config.yaml could not be parsed ({err_label})"
                            return self._snapshot
                    if loaded is not None and not isinstance(loaded, dict):
                        log.warning("Ignoring non-mapping YAML root in %s (%s)", source, type(loaded).__name__)
                        with self._cache_lock:
                            self._bad_stamp = stamp
                            self._last_read_error = None
                            self._last_error = f"Expected YAML mapping, got {type(loaded).__name__}"
                            return self._snapshot
                    parsed = loaded if isinstance(loaded, dict) else {}
            else:
                parsed = {}

            has_corrupt_sections = any(
                (k in _DICT_SECTIONS and v is not None and not isinstance(v, dict))
                or (k in _LIST_SECTIONS and v is not None and not isinstance(v, list))
                for k, v in parsed.items()
            )

            edited = False
            with self._cache_lock:
                if self._generation != seen_gen:
                    if (
                        stamp
                        and (self._snapshot.stamp == stamp or self._bad_stamp == stamp)
                        and self._last_read_error is None
                    ):
                        return self._snapshot
                    _, disk_stamp = self._current_disk_stamp(self.config_path())
                    if disk_stamp != stamp:
                        continue
                else:
                    _, disk_stamp = self._current_disk_stamp(self.config_path())
                    if disk_stamp != stamp:
                        continue

                before = self._snapshot.stamp
                had_prior_error = bool(self._bad_stamp or self._corrupt_stamp or self._last_read_error is not None)
                edited = (bool(before) and stamp != before) or (
                    (self._observed_missing or had_prior_error) and bool(stamp)
                )
                self._observed_missing = not stamp
                self._bad_stamp = ()
                self._corrupt_stamp = stamp if has_corrupt_sections else ()
                self._last_read_error = None
                self._last_error = "config.yaml contains invalid section types" if has_corrupt_sections else None
                self._generation += 1
                gen = self._generation
                new_snapshot = ConfigSnapshot(
                    source=source if stamp else None,
                    stamp=stamp,
                    generation=gen,
                    _data=parsed,
                )
                self._snapshot = new_snapshot
                if edited:
                    self._settings = SettingsSnapshot.from_settings(
                        self.load_settings(new_snapshot.raw),
                        data_dir=self.data_dir(),
                    )
                    self._settings_generation = gen
                on_external = self._on_external_reload

            if edited and on_external is not None:
                self._dispatch_callback(gen, new_snapshot.copy(), on_external)

            return new_snapshot

        with self._cache_lock:
            return self._snapshot

    def read_raw(self) -> Mapping[str, Any]:
        """Read-only mapping view of the cached parsed config (zero deep-copy)."""
        return self.snapshot().raw

    def read_copy(self) -> dict[str, Any]:
        """Deep-copied raw YAML dict that callers may freely mutate."""
        return self.snapshot().copy()

    def read_for_sync(self) -> dict[str, Any]:
        """Resolve series IDs without adding web defaults or dropping other sections."""
        config = self.read_copy()
        if isinstance(config.get("series"), dict):
            config["series"] = _series_by_id(config["series"])
        return config

    def read_auth(self) -> dict[str, Any]:
        """Shallow copy of the auth section for hot middleware checks."""
        return self.snapshot().auth()

    def load_settings(self, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
        raw = self.read_copy() if config is None else config
        from_env = {k: val for k, env_name in SETTINGS_FROM_ENV.items() if (val := self._resolve_setting_env(env_name))}
        settings = raw.get("settings")
        own = {}
        if isinstance(settings, Mapping):
            own = {k: v for k, v in settings.items() if k not in LEGACY_WEB_SETTING_KEYS and v not in (None, "")}
            if config is not None and isinstance(settings, dict) and own:
                own = copy.deepcopy(own)  # Mutable callers keep their own settings, never copy the series.
        return {**SETTINGS_DEFAULTS, **from_env, **own}

    def settings_snapshot(self, config: Mapping[str, Any] | None = None) -> SettingsSnapshot:
        """Compute (or return cached) derived settings snapshot, refreshing if config.yaml changed."""
        if config is None:
            snap = self.snapshot()
            with self._cache_lock:
                if self._settings is not None and self._settings_generation == snap.generation:
                    return self._settings
            computed = SettingsSnapshot.from_settings(self.load_settings(snap.raw), data_dir=self.data_dir())
            with self._cache_lock:
                if self._snapshot.generation == snap.generation:
                    self._settings = computed
                    self._settings_generation = snap.generation
            return computed
        settings = self.load_settings(config)
        return SettingsSnapshot.from_settings(settings, data_dir=self.data_dir())

    def apply_settings(self, settings: Mapping[str, Any]) -> SettingsSnapshot:
        """Compute and cache a new SettingsSnapshot from the provided settings mapping."""
        snap = SettingsSnapshot.from_settings(settings, data_dir=self.data_dir())
        with self._cache_lock:
            self._settings = snap
            self._settings_generation = self._snapshot.generation
        return snap

    def read_normalized(
        self,
        *,
        ladders_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Return the full normalized 10-key web config dictionary."""
        return self._normalize(self.read_copy(), ladders_fn or self._ladders_fn)

    def read_normalized_readonly(
        self, ladders_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None
    ) -> Mapping[str, Any]:
        """Share the frozen sections of one generation, including any derived defaults."""
        snap = self.snapshot()
        resolver = ladders_fn or self._ladders_fn
        with self._cache_lock:
            cached = self._normalized
            if cached is not None and cached[0] == snap.generation and cached[1] is resolver:
                return cached[2]
        normalized = _freeze_value(self._normalize(dict(snap.raw), resolver))
        with self._cache_lock:
            if self._snapshot is snap:
                self._normalized = (snap.generation, resolver, normalized)
        return normalized

    def _normalize(
        self, config: dict[str, Any], ladders_resolver: Callable[[dict[str, Any]], list[dict[str, Any]]] | None
    ) -> dict[str, Any]:
        quality_ladders = (
            ladders_resolver(config)
            if ladders_resolver is not None
            else (config.get("quality_ladders") if isinstance(config.get("quality_ladders"), (list, tuple)) else [])
        )

        def _as_dict(key: str) -> Mapping[str, Any]:
            val = config.get(key)
            return val if isinstance(val, Mapping) else {}

        tmdb_countries = config.get("tmdb_countries")
        hidden_series = config.get("hidden_series")
        return {
            "settings": _as_dict("settings"),
            "auth": _as_dict("auth"),
            "defaults": _as_dict("defaults"),
            "service_defaults": _as_dict("service_defaults"),
            "series": _series_by_id(_as_dict("series")),
            "movies": _as_dict("movies"),  # kept through every save of the page, as series are
            "notifications": _as_dict("notifications"),
            "tmdb_countries": tmdb_countries
            if isinstance(tmdb_countries, (list, tuple)) and tmdb_countries
            else [self.load_settings(config)["country"]],
            "hidden_series": hidden_series if isinstance(hidden_series, (list, tuple)) else [],
            "quality_ladders": quality_ladders,
            **({"scoring_rules": config["scoring_rules"]} if "scoring_rules" in config else {}),
        }

    def write(
        self,
        config: dict[str, Any],
        *,
        preserve_series_keys: bool = True,
        writer: Callable[[Path, str, int], None] | None = None,
        serializer: Callable[[Path, dict[str, Any]], str] | None = None,
    ) -> None:
        """Validate, atomically persist YAML with mode 0600, publish its verified stamp, and fire write hooks."""
        # Re-probe disk state before saving so recoverable read failures clear and we use the current YAML keys.
        previous = self.snapshot()
        committed_data = previous.copy_for_save(config) if preserve_series_keys else copy.deepcopy(config)
        # Validate snapshot freezeability (rejecting cyclic YAML aliases) before modifying disk.
        _freeze_value(committed_data, strict=True)
        committed_settings = SettingsSnapshot.from_settings(
            self.load_settings(committed_data),
            data_dir=self.data_dir(),
        )
        target = self.config_path()
        try:
            _, disk_stamp = self._current_disk_stamp(target)
        except OSError as exc:
            raise ConfigCorruptError(
                f"Refusing to overwrite unreadable config.yaml ({type(exc).__name__}); fix permissions first."
            ) from None
        with self._cache_lock:
            if self._last_read_error is not None or (
                disk_stamp and disk_stamp in (self._bad_stamp, self._corrupt_stamp)
            ):
                raise ConfigCorruptError(
                    "Refusing to overwrite unreadable or malformed config.yaml; fix the file on disk first."
                )
        dump = (
            serializer(target, committed_data)
            if serializer is not None
            else yaml.safe_dump(committed_data, allow_unicode=True, sort_keys=False)
        )
        (writer or write_atomic)(target, dump, PRIVATE)
        committed_stamp: ConfigStamp = ("__written__", (0, 0, 0))
        try:
            pre_stamp: ConfigStamp = (str(target), file_stamp(target))
            on_disk = target.read_text(encoding="utf8")
            post_stamp: ConfigStamp = (str(target), file_stamp(target))
            if pre_stamp == post_stamp and on_disk == dump:
                committed_stamp = pre_stamp
        except OSError:
            pass
        with self._cache_lock:
            self._generation += 1
            gen = self._generation
            self._observed_missing = False
            self._bad_stamp = ()
            self._corrupt_stamp = ()
            self._last_read_error = None
            self._last_error = None
            self._snapshot = ConfigSnapshot(
                source=target if committed_stamp != ("__written__", (0, 0, 0)) else None,
                stamp=committed_stamp,
                generation=gen,
                _data=committed_data,
            )
            self._settings = committed_settings
            self._settings_generation = gen
            on_write = self._on_write
        if on_write is not None:
            self._dispatch_callback(gen, committed_data, on_write)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Serialize a read-modify-write config update under the store's write lock."""
        with self.lock:
            yield

    def update(
        self,
        mutator: Callable[[dict[str, Any]], T],
        *,
        normalized: bool = True,
        writer: Callable[[Path, str, int], None] | None = None,
    ) -> T:
        """Atomically read, mutate, and persist config under ``self.lock``."""
        with self.lock:
            config = self.read_normalized() if normalized else self.read_copy()
            result = mutator(config)
            self.write(config, preserve_series_keys=normalized, writer=writer)
            return result
