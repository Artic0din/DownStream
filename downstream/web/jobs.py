import contextlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from types import MappingProxyType
from typing import Literal, NamedTuple, TypeVar, cast, get_args
from urllib.parse import quote, unquote, urlsplit

from downstream.web import state_db
from downstream.web.files import (
    FSYNC_UNSUPPORTED_ERRNOS,
    PRIVATE,
    PRIVATE_QUERY_KEY,
    check_full_path,
    fsync_directory,
    mask_credentials,
    no_credentials,
    write_atomic,
)

log = logging.getLogger("downstream.web.jobs")

SCHEMA_VERSION = 1
LEGACY_QUEUE_FILENAME = "queue.json"
JOBS_MIGRATED_MARKER = ".jobs-migrated"
BATCH_ID_PATTERN = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
ALLOWED_PARTS = ("2", "3", "4")
EPISODE_NAME_MODES = ("joined", "keep", "always")
EPISODE_RE = re.compile(r"S(\d+)E(\d+)(\.\d+)?")
STORE_UPDATE_ATTEMPTS = 8
DEFAULT_MAX_TERMINAL_JOBS = 300
JobState = Literal[
    "waiting",
    "running",
    "paused",
    "completed",
    "completed_with_errors",
    "failed",
    "cancelled",
    "removed",
]
JobChildState = Literal[
    "waiting",
    "queued",
    "downloading",
    "completed",
    "failed",
    "cancelled",
    "interrupted",
    "stopped",
]
FailureScope = Literal["child", "shared"]
ChildFailureCode = Literal[
    "title",
    "manifest",
    "licence",
    "download",
    "decrypt",
    "mux",
    "decode",
    "interrupted",
]
SharedFailureCode = Literal["provider_access", "cdm_route", "proxy", "storage", "output_path"]
FailureCode = Literal[ChildFailureCode, SharedFailureCode]
JOB_STATES: frozenset[JobState] = frozenset(get_args(JobState))
JOB_CHILD_STATES: frozenset[JobChildState] = frozenset(get_args(JobChildState))
CHILD_FAILURE_CODES: frozenset[ChildFailureCode] = frozenset(get_args(ChildFailureCode))
SHARED_FAILURE_CODES: frozenset[SharedFailureCode] = frozenset(get_args(SharedFailureCode))
FAILURE_SCOPES: dict[FailureScope, frozenset[FailureCode]] = {
    "child": CHILD_FAILURE_CODES,
    "shared": SHARED_FAILURE_CODES,
}
ACTIVE_JOB_STATES: frozenset[JobState] = frozenset({"waiting", "running", "paused"})
TERMINAL_JOB_STATES: frozenset[JobState] = JOB_STATES - ACTIVE_JOB_STATES
ACTIVE_CHILD_STATES: frozenset[JobChildState] = frozenset({"waiting", "queued", "downloading", "interrupted"})
TERMINAL_CHILD_STATES: frozenset[JobChildState] = JOB_CHILD_STATES - ACTIVE_CHILD_STATES
AttemptStatus = Literal[
    "queued",
    "downloading",
    "completed",
    "failed",
    "cancelled",
    "missing",
    "unreachable",
]
RefusalCode = Literal[
    "invalid_request",
    "active_failed_child",
    "partial_overlap",
    "destination_conflict",
    "retry_conflict",
    "persistence_failed",
    "reconciliation_failed",
    "timeout",
    "capacity_full",
    "legacy_queue_invalid",
]
T = TypeVar("T")


class JobError(Exception): ...


class LegacyQueueConversionError(JobError, ValueError): ...


class JobStoreError(JobError, OSError): ...


class _AdmissionCancelled(Exception): ...


class _CapacityFull(Exception): ...


def _expect(value: object, kind: type[T]) -> T:
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ValueError(f"Expected {kind.__name__}")
    return value


def _optional(value: object, kind: type[T]) -> T | None:
    return None if value is None else _expect(value, kind)


def _choice(value: object, choices: Collection[T]) -> T:
    for choice in choices:
        if value == choice:
            return choice
    raise ValueError("Unrecognized job state or failure classification")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _strip_fields(record: object, **fields: str | None) -> None:
    for name, value in fields.items():
        if value is not None:
            _require(bool(value := value.strip()), "Expected non-empty text")
            object.__setattr__(record, name, value)


@dataclass(frozen=True)
class Added:
    job_id: str
    outcome: Literal["added"] = field(default="added", init=False)

    def __post_init__(self) -> None:
        _strip_fields(self, job_id=_expect(self.job_id, str))


@dataclass(frozen=True)
class AlreadyQueued:
    job_id: str
    outcome: Literal["already_queued"] = field(default="already_queued", init=False)

    def __post_init__(self) -> None:
        _strip_fields(self, job_id=_expect(self.job_id, str))


@dataclass(frozen=True)
class Refused:
    code: RefusalCode
    message: str
    job_id: str | None = None
    child_id: str | None = None
    outcome: Literal["refused"] = field(default="refused", init=False)

    def __post_init__(self) -> None:
        _strip_fields(
            self,
            code=_expect(self.code, str),
            message=no_credentials(_expect(self.message, str)),
            job_id=self.job_id,
            child_id=self.child_id,
        )


AdmissionResult = Added | AlreadyQueued | Refused
ADMISSION_PERSISTENCE_FAILURE = Refused(
    "persistence_failed",
    "DownStream could not save the download job. Check disk space and permissions, then try again.",
)
ADMISSION_TIMEOUT_REFUSAL = Refused(
    "timeout", "DownStream timed out before the download job could be saved. Try again."
)
ADMISSION_CAPACITY_REFUSAL = Refused("capacity_full", "Too many downloads requested at once: wait for some to finish")
ADMISSION_MIGRATION_REFUSAL = Refused("legacy_queue_invalid", "DownStream could not restore the legacy download queue.")


def generate_job_id(now: datetime | None = None, existing_ids: Collection[str] = ()) -> str:
    prefix = _utc(now).strftime("%Y%m%d-%H%M%S")
    while True:
        candidate = f"{prefix}-{uuid.uuid4().hex[:6]}"
        if candidate not in existing_ids:
            return candidate


def _utc(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _object(value: object) -> dict[str, object]:
    return {_expect(key, str): item for key, item in _expect(value, Mapping).items()}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _sequence(value: object) -> Sequence[object]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray, memoryview)):
        raise ValueError("Expected a sequence")
    return value


def _integer(value: object) -> int:
    return int(value) if isinstance(value, str) else _expect(value, int)


def _freeze_json(value: object, path: tuple[str, ...] = ()) -> object:
    if path[-2:] == ("numbering", "season_map"):
        fields = _expect(value, Mapping)
        seasons = {_integer(key): _integer(item) for key, item in fields.items()}
        _require(len(seasons) == len(fields), "Duplicate season map key")
        return MappingProxyType(seasons)
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_json(item, (*path, key)) for key, item in _object(value).items()})
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, memoryview)):
        return tuple(_freeze_json(item) for item in value)
    valid = math.isfinite(value) if isinstance(value, float) else value is None or isinstance(value, (str, int))
    _require(valid, "Expected a JSON value")
    return value


def _thaw_json(value: object, *, stringify_keys: bool = True) -> object:
    if isinstance(value, Mapping):
        return {
            (str(key) if stringify_keys else key): _thaw_json(item, stringify_keys=stringify_keys)
            for key, item in value.items()
        }
    return [_thaw_json(item, stringify_keys=stringify_keys) for item in value] if isinstance(value, tuple) else value


def _canonical_json(value: object) -> str:
    return json.dumps(_thaw_json(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class FailureClassification:
    scope: FailureScope
    code: FailureCode

    def __post_init__(self) -> None:
        _require(
            self.code in FAILURE_SCOPES.get(self.scope, ()),
            "Invalid failure classification",
        )

    @classmethod
    def from_dict(cls, value: object) -> "FailureClassification":
        fields = _object(value)
        scope = _choice(fields["scope"], FAILURE_SCOPES)
        return cls(scope, _choice(fields["code"], FAILURE_SCOPES[scope]))


@dataclass(frozen=True)
class JobItemRequest:
    id: str
    label: str
    selector: str | None = None
    sonarr_episode_id: int | None = None
    covered_items: tuple[str, ...] = ()
    destination_path: str | None = None

    def __post_init__(self) -> None:
        _strip_fields(
            self,
            id=self.id,
            label=self.label,
            selector=self.selector,
            destination_path=self.destination_path,
        )
        if self.selector is not None and self.id.startswith("direct:"):
            object.__setattr__(self, "selector", direct_selector(self.selector))
        if (episode_id := self.sonarr_episode_id) is not None:
            _require(
                not isinstance(episode_id, bool) and episode_id > 0,
                "Expected a positive Sonarr episode ID",
            )
        if self.covered_items:
            covered = tuple(sorted({_expect(item, str).strip() for item in self.covered_items}))
            _require(all(covered), "Expected non-empty covered item IDs")
            object.__setattr__(self, "covered_items", covered)

    def to_dict(self) -> dict[str, object]:
        record = asdict(self)
        if self.covered_items:
            record["covered_items"] = list(self.covered_items)
        else:
            record.pop("covered_items")
        if self.destination_path is None:
            record.pop("destination_path")
        return record

    @classmethod
    def from_dict(cls, value: object) -> "JobItemRequest":
        item = _object(value)
        item_id = _expect(item["id"], str)
        episode_id = _optional(item["sonarr_episode_id"], int)
        # Keep old jobs readable without replaying another library's episode IDs.
        if item_id.startswith("sonarr:") and item_id != f"sonarr:{episode_id}":
            episode_id = None
        return cls(
            item_id,
            _expect(item["label"], str),
            _optional(item["selector"], str),
            episode_id,
            tuple(_expect(v, str) for v in _sequence(item.get("covered_items", []))),
            _optional(item.get("destination_path"), str),
        )


@dataclass(frozen=True)
class NormalizedJobRequest:
    service: str | None
    title_id: str | None
    items: tuple[JobItemRequest, ...]
    effective_options: Mapping[str, object] = field(compare=False)
    _options_json: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _strip_fields(self, service=self.service, title_id=self.title_id)
        _require(
            0 < len({item.id for item in self.items}) == len(self.items),
            "Expected non-empty unique items",
        )
        frozen = _freeze_json(self.effective_options)
        object.__setattr__(self, "effective_options", frozen)
        object.__setattr__(self, "_options_json", _canonical_json(frozen))

    def to_dict(self) -> dict[str, object]:
        return {
            "service": self.service,
            "title_id": self.title_id,
            "items": [item.to_dict() for item in self.items],
            "effective_options": _thaw_json(self.effective_options),
            "sonarr": None,  # Earlier job store readers require this key on rollback.
        }

    @property
    def direct(self) -> bool:
        return self.effective_options.get("mode") == "direct"

    def options_for_item(self, item_id: str) -> Mapping[str, object]:
        overrides = self.effective_options.get("item_options")
        options = overrides.get(item_id) if isinstance(overrides, Mapping) else None
        return _object(options) if isinstance(options, Mapping) else self.effective_options

    def runtime_options(self) -> dict[str, object]:
        return {key: _thaw_json(value, stringify_keys=False) for key, value in self.effective_options.items()}

    @classmethod
    def from_dict(cls, value: object) -> "NormalizedJobRequest":
        request = _object(value)
        return cls(
            _optional(request["service"], str),
            _optional(request["title_id"], str),
            tuple(map(JobItemRequest.from_dict, _expect(request["items"], list))),
            _object(request["effective_options"]),
        )


class DirectRequestValidationError(ValueError): ...


def _direct_require(condition: bool, message: str) -> None:
    if not condition:
        raise DirectRequestValidationError(message)


def _direct_text(value: object, limit: int, field_name: str, *, spaces: bool = False) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise DirectRequestValidationError(f"Invalid {field_name}")
    text = value.strip()
    _direct_require(
        0 < len(text) <= limit and (spaces or not any(c.isspace() for c in text)),
        f"Invalid {field_name}",
    )
    return text


def direct_selector(value: str) -> str:
    match = re.fullmatch(r"S([0-9]{1,4})E([0-9]{1,10})(?:\.([0-9]{1,2}))?", value, re.I)
    if not match:
        raise DirectRequestValidationError("Invalid selector")
    season, episode, part = match.groups()
    return f"S{int(season):02d}E{int(episode):02d}" + (f".{int(part)}" if part else "")


def direct_output_path(value: str | None, downloads_root: Path) -> Path:
    folder = downloads_root if value is None else Path(_direct_text(value, 4096, "output directory", spaces=True))
    try:
        check_full_path(str(folder))
    except ValueError as error:
        raise DirectRequestValidationError("Expected an absolute output path without traversal") from error
    _direct_require(folder.is_absolute(), "Expected an absolute output path")
    root = downloads_root.resolve()
    prefix = next((base for base in (downloads_root, root) if folder.is_relative_to(base)), None)
    if prefix is None:
        raise DirectRequestValidationError("Output directory must be inside downloads")
    parts = folder.relative_to(prefix).parts
    _direct_require(
        not (parts and parts[0].startswith("downloader-")),
        "Output directory cannot use Sonarr download folders",
    )
    target = root
    for part in parts:
        target /= part
        _direct_require(not target.is_symlink(), "Symlink in output directory")
    target = target.resolve()
    _direct_require(target.is_relative_to(root), "Output directory must be inside downloads")
    return target


def _public_text(text: str) -> bool:
    decoded = unquote(text)
    return (
        mask_credentials(decoded) == decoded
        and not re.search(
            r"\b(?:bearer\s+|(?:password|token|secret|api[_-]?key)\s*[:=])|[\w.+-]+@[\w.-]+\.[\w.-]+",
            decoded,
            re.I,
        )
        and not any(re.search(r"[A-Za-z0-9_+=-]{32,}", part) for part in decoded.split("/"))
    )


_TITLE_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_TITLE_SLUG = re.compile(r"[a-z][a-z0-9]{0,19}(?:-[a-z0-9]{1,20})+", re.I)


def _validate_title(title: str) -> None:
    decoded = unquote(title)
    _direct_require(
        not decoded.startswith("-")
        and decoded.isprintable()
        and not any(c.isspace() for c in decoded)
        and "\\" not in decoded
        and not re.search(r"\beyJ[\w-]*\.", decoded)
        and not PRIVATE_QUERY_KEY.search(decoded),
        "Invalid title ID",
    )
    try:
        url = urlsplit(title)
        path = unquote(url.path)
        if url.scheme or url.netloc:
            _direct_require(
                url.scheme in ("http", "https")
                and bool(url.hostname)
                and url.username is None
                and bool(path.strip("/")),
                "Invalid title URL",
            )
        else:
            _direct_require(not path.startswith("/"), "Invalid title ID")
    except ValueError as error:
        raise DirectRequestValidationError("Invalid title URL") from error
    parts = path.split("/")
    _direct_require(
        ".." not in parts
        and all(_TITLE_UUID.fullmatch(p) or _TITLE_SLUG.fullmatch(p) or _public_text(p) for p in parts)
        and all(_public_text(v) for v in (url.netloc, url.query, url.fragment)),
        "Invalid title ID",
    )


@dataclass(frozen=True)
class DirectItemRequest:
    id: str
    selector: str | None
    label: str


@dataclass(frozen=True)
class DirectDownloadRequest:
    service: str
    title_id: str
    items: tuple[DirectItemRequest, ...]
    options: Mapping[str, object] = field(default_factory=dict)
    service_options: Mapping[str, object] = field(default_factory=dict)
    output_dir: str | None = None

    def to_normalized_request(self, downloads_root: Path) -> NormalizedJobRequest:
        service = _direct_text(self.service, 64, "service")
        _direct_require(
            bool(re.fullmatch(r"[A-Za-z0-9_-]+", service)) and service.upper() != "EXAMPLE",
            "Invalid service",
        )
        title = _direct_text(self.title_id, 2048, "title ID")
        _direct_require(title == self.title_id, "Invalid title ID")
        _validate_title(title)
        _direct_require(
            isinstance(self.items, tuple) and bool(self.items),
            "Select at least one item",
        )
        items: list[JobItemRequest] = []
        for item in self.items:
            _direct_require(isinstance(item, DirectItemRequest), "Invalid direct item")
            identity = _direct_text(item.id, 128, "item ID")
            label = _direct_text(item.label, 256, "label", spaces=True)
            _direct_require(not re.search(r"[<>]", label) and _public_text(label), "Invalid label")
            selector = item.selector
            if selector is None:
                _direct_require(len(self.items) == 1, "Select one film or one or more episodes")
            else:
                selector = _direct_text(selector, 19, "selector")
            key = ":".join(quote(v, safe="") for v in (service, title, identity))
            items.append(JobItemRequest("direct:" + key, label, selector))
        _direct_require(
            len({i.id for i in items}) == len(items) == len({i.selector for i in items}),
            "Duplicate selection",
        )
        return NormalizedJobRequest(
            service,
            title,
            tuple(items),
            {
                "mode": "direct",
                "options": self.options,
                "service_options": self.service_options,
                "output_dir": str(direct_output_path(self.output_dir, downloads_root)),
            },
        )


@dataclass(frozen=True)
class Submission:
    backend: str
    service: str
    title_id: str
    output_dir: str
    wanted: tuple[str, ...]
    started_at: datetime

    @classmethod
    def from_dict(cls, value: object) -> "Submission":
        entry = _object(value)
        started_at = datetime.fromisoformat(_expect(entry["started_at"], str))
        _require(
            started_at.utcoffset() is not None,
            "Expected a timezone-aware submission time",
        )
        return cls(
            _expect(entry["backend"], str),
            _expect(entry["service"], str),
            _expect(entry["title_id"], str),
            _expect(entry["output_dir"], str),
            tuple(_expect(item, str) for item in _expect(entry["wanted"], list)),
            started_at,
        )


@dataclass(frozen=True)
class AttemptObservation:
    status: AttemptStatus
    failure: FailureClassification | None = None
    attempt_id: str | None = None
    service: str | None = field(default=None, compare=False)
    wanted: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class JobChild:
    id: str
    request: JobItemRequest
    state: JobChildState = "waiting"
    attempt_job_id: str | None = None
    interruption_count: int = 0
    failure: FailureClassification | None = None
    submission: Submission | None = None
    attempt_backend: str | None = None
    attempt_history: tuple[str, ...] = ()
    covered_items: tuple[str, ...] = ()
    coverage_owner: bool = False
    attempt_generation: int = 0
    attempt_service: str | None = None
    attempt_title: str | None = None
    listed_fallback_started: bool = False  # its unlisted ladder step is over: it downloads the listed one

    def __post_init__(self) -> None:
        _strip_fields(
            self,
            id=self.id,
            attempt_job_id=self.attempt_job_id,
            attempt_service=self.attempt_service,
            attempt_title=self.attempt_title,
        )
        if self.attempt_job_id and self.attempt_job_id not in self.attempt_history:
            object.__setattr__(self, "attempt_history", (*self.attempt_history, self.attempt_job_id))
        _require(self.state in JOB_CHILD_STATES, "Invalid child state")
        _require(
            not isinstance(self.interruption_count, bool) and self.interruption_count >= 0,
            "Invalid interruption count",
        )
        _require(
            not isinstance(self.attempt_generation, bool) and self.attempt_generation >= 0,
            "Invalid attempt generation",
        )
        _require(
            self.failure is None or self.state != "completed",
            "Completed children cannot have a failure",
        )

    @property
    def failure_scope(self) -> FailureScope | None:
        return self.failure.scope if self.failure else None

    def to_dict(self) -> dict[str, object]:
        record = asdict(self)
        record["request"] = self.request.to_dict()
        record["attempt_history"] = list(self.attempt_history)
        if self.covered_items:
            record["covered_items"] = list(self.covered_items)
        else:
            record.pop("covered_items")
            record.pop("coverage_owner")
        record.pop("submission")
        if self.attempt_backend is None:
            record.pop("attempt_backend")
        if self.attempt_generation == 0:
            record.pop("attempt_generation")
        if self.attempt_service is None:
            record.pop("attempt_service")
        if self.attempt_title is None:
            record.pop("attempt_title")
        if not self.listed_fallback_started:
            record.pop("listed_fallback_started")
        if self.submission is not None:
            record["submission"] = asdict(self.submission) | {"started_at": self.submission.started_at.isoformat()}
        return record

    @classmethod
    def from_dict(cls, value: object) -> "JobChild":
        child = _object(value)
        failure, submission = child["failure"], child.get("submission")
        return cls(
            _expect(child["id"], str),
            JobItemRequest.from_dict(child["request"]),
            _choice(child["state"], JOB_CHILD_STATES),
            _optional(child["attempt_job_id"], str),
            _expect(child["interruption_count"], int),
            FailureClassification.from_dict(failure) if failure is not None else None,
            Submission.from_dict(submission) if submission is not None else None,
            _optional(child.get("attempt_backend"), str),
            tuple(_expect(v, str) for v in _sequence(child.get("attempt_history", []))),
            tuple(_expect(v, str) for v in _sequence(child.get("covered_items", []))),
            _expect(child.get("coverage_owner", False), bool),
            _expect(child.get("attempt_generation", 0), int),
            _optional(child.get("attempt_service"), str),
            _optional(child.get("attempt_title"), str),
            _expect(child.get("listed_fallback_started", False), bool),
        )


@dataclass(frozen=True)
class DownstreamJob:
    schema_version: int
    id: str
    request: NormalizedJobRequest
    children: tuple[JobChild, ...]
    state: JobState
    created_at: datetime
    updated_at: datetime
    pause_reason: FailureClassification | None = None  # the shared failure it paused itself for, until resumed

    def __post_init__(self) -> None:
        _strip_fields(self, id=self.id)
        _require(
            not isinstance(self.schema_version, bool) and self.schema_version == SCHEMA_VERSION,
            "Invalid job schema",
        )
        _require(self.state in JOB_STATES, "Invalid job state")
        _require(
            tuple(child.request for child in self.children) == self.request.items,
            "Children must match request order",
        )
        _require(
            len({child.id for child in self.children}) == len(self.children),
            "Duplicate child ID",
        )
        for name, timestamp in (
            ("created_at", self.created_at),
            ("updated_at", self.updated_at),
        ):
            _require(timestamp.utcoffset() is not None, "Expected a timezone-aware datetime")
            object.__setattr__(self, name, timestamp.astimezone(timezone.utc))
        _require(self.updated_at >= self.created_at, "Job was updated before creation")
        if (
            self.state in TERMINAL_JOB_STATES
        ):  # a job that ended is paused by nothing: a retry, then Pause All, must not show the old failure
            object.__setattr__(self, "pause_reason", None)

    def find_child(self, identifier: str) -> JobChild | None:
        exact = next((c for c in self.children if identifier in (c.id, c.request.id)), None)
        if exact or not self.request.direct:
            return exact
        return next(
            (c for c in self.children if unquote(c.request.id.rsplit(":", 1)[-1]) == identifier),
            None,
        )

    def to_dict(self) -> dict[str, object]:
        record = vars(self) | {
            "request": self.request.to_dict(),
            "children": [child.to_dict() for child in self.children],
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }
        record.pop("pause_reason")
        if self.pause_reason:
            record["pause_reason"] = asdict(self.pause_reason)
        return record

    @classmethod
    def from_dict(cls, data: object) -> "DownstreamJob":
        record = _object(data)
        request = NormalizedJobRequest.from_dict(record["request"])
        children = tuple(map(JobChild.from_dict, _expect(record["children"], list)))
        created, updated = (datetime.fromisoformat(_expect(record[key], str)) for key in ("created_at", "updated_at"))
        reason = record.get("pause_reason")  # none in a jobs.json written before it was kept
        return cls(
            _expect(record["schema_version"], int),
            _expect(record["id"], str),
            request,
            children,
            _choice(record["state"], JOB_STATES),
            created,
            updated,
            FailureClassification.from_dict(reason) if reason is not None else None,
        )


class StoreDocument(NamedTuple):
    jobs: tuple[DownstreamJob, ...]
    staged_job_ids: frozenset[str]
    staged_baselines: Mapping[str, tuple[NormalizedJobRequest, JobState]] = MappingProxyType({})
    paused_all: bool = False
    paused_job_ids: tuple[str, ...] = ()
    legacy_migrated: bool = False

    def holds(self, job: DownstreamJob) -> bool:
        return self.paused_all or job.state == "paused" or job.id in self.paused_job_ids


def _parse_store_document(raw: bytes) -> StoreDocument:
    document = _expect(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object), dict)
    _require(
        _expect(document["schema_version"], int) == SCHEMA_VERSION,
        "Unknown job store schema",
    )
    records = tuple(map(DownstreamJob.from_dict, _expect(document["jobs"], list)))
    return _store_from_records(document, records)


def _store_from_records(document: dict, records: tuple[DownstreamJob, ...]) -> StoreDocument:
    child_ids = [child.id for job in records for child in job.children]
    job_ids = {job.id for job in records}
    _require(
        len(job_ids) == len(records) and len(set(child_ids)) == len(child_ids),
        "Duplicate ID",
    )
    staged_ids = _expect(document.get("staged_job_ids", []), list)
    staged = frozenset(_expect(job_id, str) for job_id in staged_ids)
    _require(len(staged) == len(staged_ids) and staged <= job_ids, "Invalid staged job IDs")
    raw_baselines = _object(document.get("staged_baselines", {}))
    _require(raw_baselines.keys() <= staged, "Invalid staged baseline IDs")
    baselines: dict[str, tuple[NormalizedJobRequest, JobState]] = {}
    for job_id, baseline in raw_baselines.items():
        fields = _object(baseline)
        baselines[job_id] = (
            NormalizedJobRequest.from_dict(fields["request"]),
            _choice(fields["state"], JOB_STATES),
        )
    paused = tuple(_expect(job_id, str) for job_id in _expect(document.get("paused_job_ids", []), list))
    _require(
        len(set(paused)) == len(paused) and set(paused) <= job_ids,
        "Invalid paused job IDs",
    )
    legacy_migrated = _expect(document.get("legacy_migrated", False), bool)
    _require(not (legacy_migrated and (staged or baselines)), "Invalid migrated store")
    return StoreDocument(
        records,
        staged,
        MappingProxyType(baselines),
        _expect(document.get("paused_all", False), bool),
        paused,
        legacy_migrated,
    )


def _encode_store_document(
    updated: StoreDocument, previous: dict[str, tuple[DownstreamJob, bytes]]
) -> tuple[bytes, dict[str, tuple[DownstreamJob, bytes]]]:
    # Jobs and their nested request data are immutable. Reuse only the exact instance we verified.
    encoded: dict[str, tuple[DownstreamJob, bytes]] = {}
    for job in updated.jobs:
        cached = previous.get(job.id)
        if cached is not None and cached[0] is job:
            encoded[job.id] = cached
        else:
            raw = json.dumps(job.to_dict(), allow_nan=False, separators=(",", ":")).encode()
            restored = DownstreamJob.from_dict(json.loads(raw, object_pairs_hook=_unique_object))
            _require(restored == job, "Encoded job records differ from the originals")
            encoded[job.id] = job, raw
    document: dict[str, object] = {"schema_version": SCHEMA_VERSION}
    if updated.staged_job_ids:
        document["staged_job_ids"] = sorted(updated.staged_job_ids)
    if updated.staged_baselines:
        document["staged_baselines"] = {
            job_id: {"request": request.to_dict(), "state": state}
            for job_id, (request, state) in updated.staged_baselines.items()
        }
    if updated.paused_all:
        document["paused_all"] = True
    if updated.paused_job_ids:
        document["paused_job_ids"] = list(updated.paused_job_ids)
    if updated.legacy_migrated:
        document["legacy_migrated"] = True
    header = json.dumps(document, allow_nan=False, separators=(",", ":")).encode()
    _require(_store_from_records(document, updated.jobs) == updated, "Invalid job store metadata")
    records = b",".join(raw for _, raw in encoded.values())
    return header[:-1] + b',"jobs":[' + records + b"]}", encoded


class _JobsCacheToken(NamedTuple):
    path: Path
    generation: int
    revision: int | None


class _RowRecord(NamedTuple):
    seq: int
    job: DownstreamJob
    payload_json: str


class _StoreSnapshot(NamedTuple):
    token: _JobsCacheToken
    exists: bool
    document: StoreDocument
    rows: dict[str, _RowRecord]


def _encode_job_payload(job: DownstreamJob) -> str:
    raw = json.dumps(job.to_dict(), allow_nan=False, separators=(",", ":"))
    restored = DownstreamJob.from_dict(json.loads(raw, object_pairs_hook=_unique_object))
    _require(restored == job, "Encoded job records differ from the originals")
    return raw


def _decode_staged_baselines(
    baselines_json: str,
    staged_ids: frozenset[str],
) -> Mapping[str, tuple[NormalizedJobRequest, JobState]]:
    raw_baselines = _object(json.loads(baselines_json, object_pairs_hook=_unique_object))
    _require(raw_baselines.keys() <= staged_ids, "Invalid staged baseline IDs")
    baselines: dict[str, tuple[NormalizedJobRequest, JobState]] = {}
    for job_id, baseline in raw_baselines.items():
        fields = _object(baseline)
        baselines[job_id] = (
            NormalizedJobRequest.from_dict(fields["request"]),
            _choice(fields["state"], JOB_STATES),
        )
    return MappingProxyType(baselines)


def _encode_meta(
    document: StoreDocument,
    *,
    prev_rows: Mapping[str, _RowRecord] | None = None,
) -> tuple[int, int, str, str, str, int]:
    job_ids = {job.id for job in document.jobs}
    _require(len(job_ids) == len(document.jobs), "Duplicate ID")
    check_children = prev_rows is None
    if not check_children and prev_rows is not None:
        for job in document.jobs:
            prev = prev_rows.get(job.id)
            if prev is None:
                check_children = True
                break
            if prev.job is not job and tuple(c.id for c in job.children) != tuple(c.id for c in prev.job.children):
                check_children = True
                break
    if check_children:
        child_ids = [child.id for job in document.jobs for child in job.children]
        _require(len(set(child_ids)) == len(child_ids), "Duplicate ID")
    _require(document.staged_job_ids <= job_ids, "Invalid staged job IDs")
    _require(document.staged_baselines.keys() <= document.staged_job_ids, "Invalid staged baseline IDs")
    _require(
        len(set(document.paused_job_ids)) == len(document.paused_job_ids) and set(document.paused_job_ids) <= job_ids,
        "Invalid paused job IDs",
    )
    _require(
        not (document.legacy_migrated and (document.staged_job_ids or document.staged_baselines)),
        "Invalid migrated store",
    )
    paused_json = json.dumps(list(document.paused_job_ids), allow_nan=False, separators=(",", ":"))
    staged_json = json.dumps(sorted(document.staged_job_ids), allow_nan=False, separators=(",", ":"))
    baselines_dict = {
        job_id: {"request": request.to_dict(), "state": state}
        for job_id, (request, state) in document.staged_baselines.items()
    }
    baselines_json = json.dumps(baselines_dict, allow_nan=False, separators=(",", ":"))
    if baselines_dict:
        restored = _decode_staged_baselines(baselines_json, document.staged_job_ids)
        _require(restored == document.staged_baselines, "Invalid job store metadata")
    return (
        SCHEMA_VERSION,
        1 if document.paused_all else 0,
        paused_json,
        staged_json,
        baselines_json,
        1 if document.legacy_migrated else 0,
    )


def _decode_meta_and_rows(
    meta_row: tuple[object, ...],
    job_rows: Sequence[tuple[object, ...]],
    prev_rows: Mapping[str, _RowRecord] | None = None,
) -> tuple[StoreDocument, dict[str, _RowRecord]]:
    schema_ver, paused_all, paused_json, staged_json, baselines_json, legacy_migrated, _rev = meta_row
    _require(not isinstance(schema_ver, bool) and int(schema_ver) == SCHEMA_VERSION, "Unknown job store schema")
    _require(paused_all in (0, 1) and legacy_migrated in (0, 1), "Invalid job store flag")
    records: list[DownstreamJob] = []
    new_rows: dict[str, _RowRecord] = {}
    for row_id, seq, payload_json in job_rows:
        job_id = _expect(row_id, str)
        seq_int = _expect(seq, int)
        payload = _expect(payload_json, str)
        prev = prev_rows.get(job_id) if prev_rows is not None else None
        if prev is not None and prev.payload_json == payload:
            job = prev.job
        else:
            job = DownstreamJob.from_dict(json.loads(payload, object_pairs_hook=_unique_object))
            _require(job.id == job_id, "Mismatched job ID in SQLite row")
        records.append(job)
        new_rows[job_id] = _RowRecord(seq_int, job, payload)
    meta_doc: dict[str, object] = {
        "schema_version": int(schema_ver),
        "paused_all": bool(paused_all),
        "paused_job_ids": json.loads(_expect(paused_json, str), object_pairs_hook=_unique_object),
        "staged_job_ids": json.loads(_expect(staged_json, str), object_pairs_hook=_unique_object),
        "staged_baselines": json.loads(_expect(baselines_json, str), object_pairs_hook=_unique_object),
        "legacy_migrated": bool(legacy_migrated),
    }
    return _store_from_records(meta_doc, tuple(records)), new_rows


def _plan_row_changes(
    updated_jobs: tuple[DownstreamJob, ...],
    prev_rows: Mapping[str, _RowRecord],
    *,
    force: bool = False,
) -> tuple[
    list[str],
    list[tuple[str, int, str, str, str, str]],
    list[tuple[int, str, str, str, str, str]],
    dict[str, _RowRecord],
]:
    insert_rows: list[tuple[str, int, str, str, str, str]] = []
    update_rows: list[tuple[int, str, str, str, str, str]] = []
    # Single-pass optimistic fast path: kept jobs stay in strictly increasing seq order, new jobs append at the end.
    last_kept_seq = 0
    seen_new = False
    max_seq = 0
    kept_count = 0
    fast_order = True
    changed_in_fast: list[tuple[int, DownstreamJob]] = []
    added_in_fast: list[DownstreamJob] = []
    for job in updated_jobs:
        prev = prev_rows.get(job.id)
        if prev is not None:
            if seen_new or prev.seq <= last_kept_seq:
                fast_order = False
                break
            last_kept_seq = prev.seq
            if prev.seq > max_seq:
                max_seq = prev.seq
            kept_count += 1
            if force or prev.job is not job:
                changed_in_fast.append((prev.seq, job))
        else:
            seen_new = True
            added_in_fast.append(job)

    if fast_order:
        if kept_count == len(prev_rows):
            delete_ids: list[str] = []
            new_rows = dict(prev_rows)
        else:
            updated_ids = {job.id for job in updated_jobs}
            delete_ids = [job_id for job_id in prev_rows if job_id not in updated_ids]
            new_rows = {job_id: rec for job_id, rec in prev_rows.items() if job_id in updated_ids}
            if prev_rows:
                max_seq = max(rec.seq for rec in prev_rows.values())
        for seq, job in changed_in_fast:
            payload = _encode_job_payload(job)
            new_rows[job.id] = _RowRecord(seq, job, payload)
            update_rows.append(
                (seq, job.state, job.created_at.isoformat(), job.updated_at.isoformat(), payload, job.id)
            )
        next_seq = max_seq + 1
        for job in added_in_fast:
            seq = next_seq
            next_seq += 1
            payload = _encode_job_payload(job)
            new_rows[job.id] = _RowRecord(seq, job, payload)
            insert_rows.append(
                (job.id, seq, job.state, job.created_at.isoformat(), job.updated_at.isoformat(), payload)
            )
        return delete_ids, insert_rows, update_rows, new_rows

    new_rows = {}
    for seq, job in enumerate(updated_jobs, start=1):
        prev = prev_rows.get(job.id)
        if prev is not None:
            if prev.job is job and not force:
                payload = prev.payload_json
                changed = prev.seq != seq
            else:
                payload = _encode_job_payload(job)
                changed = True
            new_rows[job.id] = _RowRecord(seq, job, payload)
            if changed:
                update_rows.append(
                    (seq, job.state, job.created_at.isoformat(), job.updated_at.isoformat(), payload, job.id)
                )
        else:
            payload = _encode_job_payload(job)
            new_rows[job.id] = _RowRecord(seq, job, payload)
            insert_rows.append(
                (job.id, seq, job.state, job.created_at.isoformat(), job.updated_at.isoformat(), payload)
            )

    updated_ids = {job.id for job in updated_jobs}
    delete_ids = [job_id for job_id in prev_rows if job_id not in updated_ids]
    return delete_ids, insert_rows, update_rows, new_rows


def _read_bytes(target: Path) -> bytes | None:
    try:
        return target.read_bytes()
    except FileNotFoundError:
        try:
            return _backup_path(target).read_bytes()
        except FileNotFoundError:
            return None


def _backup_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.bak")


def _jobs_migrated_marker(data_dir: Path) -> Path:
    return data_dir / JOBS_MIGRATED_MARKER


def _ensure_jobs_migrated_marker(data_dir: Path) -> None:
    marker = _jobs_migrated_marker(data_dir)
    try:
        st = marker.stat()
        if os.name == "nt" or (stat.S_IMODE(st.st_mode) & 0o077) == 0:
            return
        os.chmod(marker, PRIVATE)
        return
    except FileNotFoundError:
        pass
    except OSError:
        pass
    try:
        write_atomic(marker, b"1\n", mode=PRIVATE)
        fsync_directory(data_dir, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)
    except OSError as exc:
        log.warning("Could not write jobs migration marker %s: %s", marker, exc)


def _archive_legacy_file(src: Path, *, private: bool = False) -> None:
    dst = src.with_name(f"{src.name}.migrated")
    try:
        os.replace(src, dst)
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("Could not archive legacy file %s to %s: %s", src, dst, exc)
        return
    if private and os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(dst, PRIVATE)
    with contextlib.suppress(OSError):
        fsync_directory(dst.parent, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)


def _seed_anti_resurrection_guard(db: state_db.StateDB, data_dir: Path, *, reason: str) -> bool:
    now_iso = datetime.now(timezone.utc).isoformat()
    seeded = False
    with db.write() as conn:
        if conn.execute("SELECT 1 FROM jobs_meta WHERE id = 1").fetchone() is not None:
            return False
        conn.execute(
            """
            INSERT INTO jobs_meta(
                id, schema_version, paused_all, paused_job_ids_json,
                staged_job_ids_json, staged_baselines_json, legacy_migrated, revision
            ) VALUES (1, ?, 1, '[]', '[]', '{}', 1, 1)
            """,
            (SCHEMA_VERSION,),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_migrations(store, source_path, migrated_at, row_count)
            VALUES (?, ?, ?, 0)
            """,
            (state_db.JOBS_STORE, str(data_dir / "jobs.json"), now_iso),
        )
        db.bump_revision(conn, state_db.JOBS_STORE)
        seeded = True
    if seeded:
        _ensure_jobs_migrated_marker(data_dir)
        log.error(
            "Seeded paused_all=1 and legacy_migrated=1 in %s because %s; "
            "legacy queue.json will NOT be re-imported to prevent resurrecting completed or cancelled jobs. "
            "Inspect Activity and resume downloads when ready.",
            db.path,
            reason,
        )
    return seeded


def _on_state_db_quarantined(quarantined_path: Path) -> None:
    base_name = quarantined_path.name.split(".corrupt-", 1)[0]
    db_path = quarantined_path.with_name(base_name)
    data_dir = db_path.parent
    jobs_file = data_dir / "jobs.json"
    jobs_bak = _backup_path(jobs_file)
    marker = _jobs_migrated_marker(data_dir)
    archived = jobs_file.with_name(f"{jobs_file.name}.migrated")
    if not marker.exists() and not archived.exists() and (jobs_file.exists() or jobs_bak.exists()):
        log.warning(
            "State database %s was quarantined to %s; unmigrated %s will be imported on next access",
            db_path,
            quarantined_path,
            jobs_file,
        )
        return
    db = state_db.StateDB.for_path(db_path)
    _seed_anti_resurrection_guard(
        db,
        data_dir,
        reason=f"state.db was quarantined to {quarantined_path.name}",
    )


def register_jobs_corruption_handler(db: state_db.StateDB) -> None:
    """Ensure ``db`` seeds the anti-resurrection guard immediately after corruption quarantine."""
    db.register_corruption_handler(_on_state_db_quarantined)


def migrate_jobs_file(db: state_db.StateDB, target: Path) -> bool:
    """One-time idempotent import of legacy ``jobs.json`` (or ``jobs.json.bak``) into SQLite.

    Also enforces the anti-resurrection guard when ``state.db`` is missing or recreated while
    ``.jobs-migrated`` or ``jobs.json.migrated`` exists.
    """
    try:
        resolved = target.resolve()
        _require(
            LEGACY_QUEUE_FILENAME not in (target.name, resolved.name),
            "The legacy queue cannot be a job store",
        )
        data_dir = resolved.parent
        backup = _backup_path(resolved)
        archived = resolved.with_name(f"{resolved.name}.migrated")
        default_archived = data_dir / "jobs.json.migrated"
        marker = _jobs_migrated_marker(data_dir)
        legacy_queue = data_dir / LEGACY_QUEUE_FILENAME
        archived_queue = legacy_queue.with_name(f"{legacy_queue.name}.migrated")

        register_jobs_corruption_handler(db)

        has_legacy = resolved.exists() or backup.exists()
        has_marker = marker.exists() or archived.exists() or default_archived.exists()
        if not db.path.exists() and not has_legacy and not has_marker:
            return False

        with db.read() as conn:
            meta_row = conn.execute("SELECT legacy_migrated FROM jobs_meta WHERE id = 1").fetchone()
            mig_row = conn.execute(
                "SELECT row_count FROM schema_migrations WHERE store = ?",
                (state_db.JOBS_STORE,),
            ).fetchone()

        if meta_row is not None:
            if bool(meta_row[0]):
                _ensure_jobs_migrated_marker(data_dir)
            if has_legacy:
                if mig_row is not None and not archived.exists():
                    _archive_legacy_file(resolved, private=True)
                    _archive_legacy_file(backup, private=True)
                    if bool(meta_row[0]) and legacy_queue.exists() and not archived_queue.exists():
                        _archive_legacy_file(legacy_queue)
                else:
                    log.warning(
                        "Legacy job file %s reappeared after jobs store was already migrated to %s; ignoring legacy file",
                        resolved,
                        db.path,
                    )
            return False

        if has_marker or (db.recovered_from_corruption and not has_legacy):
            reason = (
                f"state.db was quarantined to {db.quarantined_path.name}"
                if db.recovered_from_corruption and db.quarantined_path is not None
                else f"state.db was missing or reinitialized while migration marker existed in {data_dir}"
            )
            if has_legacy:
                log.warning(
                    "Ignoring leftover legacy job file %s because %s",
                    resolved,
                    reason,
                )
            return _seed_anti_resurrection_guard(db, data_dir, reason=reason)

        if has_legacy:
            raw = _read_bytes(resolved)
            if raw is None:
                return False
            document = _parse_store_document(raw)
            meta_cols = _encode_meta(document)
            job_rows = [
                (
                    job.id,
                    seq,
                    job.state,
                    job.created_at.isoformat(),
                    job.updated_at.isoformat(),
                    _encode_job_payload(job),
                )
                for seq, job in enumerate(document.jobs, start=1)
            ]
            now_iso = datetime.now(timezone.utc).isoformat()
            committed = False
            with db.write() as conn:
                if conn.execute("SELECT 1 FROM jobs_meta WHERE id = 1").fetchone() is not None:
                    return False
                conn.execute(
                    """
                    INSERT INTO jobs_meta(
                        id, schema_version, paused_all, paused_job_ids_json,
                        staged_job_ids_json, staged_baselines_json, legacy_migrated, revision
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    meta_cols,
                )
                if job_rows:
                    cur = conn.executemany(
                        """
                        INSERT INTO jobs(id, seq, state, created_at, updated_at, payload_json)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        job_rows,
                    )
                    if int(cur.rowcount) != len(job_rows):
                        raise state_db.StateDBError(
                            f"Jobs migration inserted {cur.rowcount} rows, expected {len(job_rows)}"
                        )
                actual_count = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
                if actual_count != len(document.jobs):
                    raise state_db.StateDBError(
                        f"Jobs migration verified {actual_count} rows, expected {len(document.jobs)}"
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO schema_migrations(store, source_path, migrated_at, row_count)
                    VALUES (?, ?, ?, ?)
                    """,
                    (state_db.JOBS_STORE, str(resolved), now_iso, len(document.jobs)),
                )
                db.bump_revision(conn, state_db.JOBS_STORE)
                committed = True

            if committed:
                if document.legacy_migrated:
                    _ensure_jobs_migrated_marker(data_dir)
                _archive_legacy_file(resolved, private=True)
                _archive_legacy_file(backup, private=True)
                if document.legacy_migrated and legacy_queue.exists():
                    _archive_legacy_file(legacy_queue)
            return committed

        return False
    except JobStoreError:
        raise
    except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
        raise JobStoreError(f"Cannot load job store {target}") from error


def derive_job_state(children: Sequence[JobChild], *, paused: bool = False) -> JobState:
    states = {child.state for child in children}
    if states <= TERMINAL_CHILD_STATES:
        if "completed" in states:
            return "completed" if len(states) == 1 else "completed_with_errors"
        return "failed" if "failed" in states else "cancelled"
    if states & {"queued", "downloading"}:
        return "running"
    return "paused" if paused else "waiting"


def _paused_for(job: DownstreamJob, before: tuple[JobChild, ...]) -> DownstreamJob:
    """A job paused by the shared failure an episode of it just met keeps that failure as why: the episode's own record
    of it goes when the episode is retried, and the episodes run out of their listed order once one is."""
    met = next(
        (
            child.failure
            for child, prior in zip(job.children, before)
            if child.failure_scope == "shared" and child != prior
        ),
        None,
    )
    return replace(job, pause_reason=met) if met and job.state == "paused" else job


def classify_failure(
    cause: str = "",
    *,
    error_code: str = "",
    phase: str = "",
    stage: str = "",
    proxy_down: bool = False,
    auth_failed: bool = False,
) -> FailureClassification:
    text = cause.lower()
    code = error_code.upper()
    if (
        proxy_down
        or code == "INVALID_PROXY"
        or re.search(
            r"proxy check failed|proxyerror|unable to connect to proxy|407 proxy authentication|does not resolve country codes into proxies",
            text,
        )
    ):
        return FailureClassification("shared", "proxy")
    if (
        auth_failed
        or code == "AUTH_FAILED"
        or (
            code != "FILES_REFUSED"
            and re.search(
                r"(login|log in|sign in|cookie|auth).*(fail|invalid|expir|reject|required|denied|missing)|"
                r"(fail|invalid|expir|reject|required|denied|missing|could not).*(login|log in|sign in|cookie|authentication)|"
                r"unauthori[sz]ed|not logged in|invalid credentials|expired session",
                text,
            )
        )
    ):
        return FailureClassification("shared", "provider_access")
    if stage == "cdm" or re.search(
        r"no cdm|cdm device|requested cdm is not permitted|cdm_overrides|missing.*\.(wvd|prd)",
        text,
    ):
        return FailureClassification("shared", "cdm_route")
    if stage == "storage" or re.search(
        r"no space left on device|enospc|not enough free space|room kept free|disk full",
        text,
    ):
        return FailureClassification("shared", "storage")
    if stage == "output_path" or re.search(
        r"read-only file system|erofs|permission denied.*(output|download)|(output|download).*permission denied|downloads folder reachable",
        text,
    ):
        return FailureClassification("shared", "output_path")
    if stage in CHILD_FAILURE_CODES:
        return FailureClassification("child", cast(ChildFailureCode, stage))
    rules: tuple[tuple[ChildFailureCode, str], ...] = (
        ("mux", r"mkvmerge|mkvpropedit|mux"),
        (
            "decode",
            r"ffprobe|mediainfo|missing.*(audio|subtitle)|(audio|subtitle).*check fail|no .* (audio|subtitles) in the download|decode error",
        ),
        ("decrypt", r"shaka|mp4decrypt|decrypt"),
        ("licence", r"licen[cs]e|widevine|playready"),
        ("manifest", r"manifest|\bmpd\b|m3u8|\bhls\b|\bdash\b|list-tracks"),
        (
            "title",
            r"another episode, by its title|not on .* yet|unmatched|programme|invalid_title|list-titles",
        ),
    )
    detail = f"{phase.lower()} {code.lower()} {text}"
    for kind, pattern in rules:
        if re.search(pattern, detail):
            return FailureClassification("child", kind)
    return FailureClassification("child", "download")


class AttemptConflict(ValueError): ...


def _check_attempt_owner(child: JobChild, identifier: str, document: StoreDocument) -> None:
    if child.attempt_job_id is None and identifier in child.attempt_history:
        raise AttemptConflict("Attempt already ended")
    if any(
        other is not child and identifier in other.attempt_history for job in document.jobs for other in job.children
    ):
        raise AttemptConflict("Attempt already belongs to another child")


def _require_attempt_match(
    child: JobChild,
    *,
    expected_attempt_id: str | None = None,
    expected_backend: str | None = None,
    expected_generation: int | None = None,
) -> None:
    if child.state in TERMINAL_CHILD_STATES:
        raise AttemptConflict("Stale worker result: item already finished")
    if expected_attempt_id is not None and child.attempt_job_id != expected_attempt_id:
        raise AttemptConflict("Stale worker result: attempt ID mismatch")
    if expected_backend is not None:
        if child.attempt_job_id is not None:
            if (child.attempt_backend or "") != expected_backend:
                raise AttemptConflict("Stale worker result: worker backend mismatch")
        elif child.submission is not None:
            if (child.submission.backend or "") != expected_backend:
                raise AttemptConflict("Stale worker result: worker backend mismatch")
    if expected_generation is not None and child.attempt_generation != expected_generation:
        raise AttemptConflict("Stale worker result: attempt generation mismatch")


def _reconcile_child(
    child: JobChild, result: AttemptStatus | AttemptObservation, request: NormalizedJobRequest
) -> JobChild:
    observed = result if isinstance(result, AttemptObservation) else AttemptObservation(result)
    if observed.attempt_id and observed.attempt_id not in child.attempt_history:
        child = replace(child, attempt_history=(*child.attempt_history, observed.attempt_id))
    status = observed.status
    # a failed first ladder step is followed to its error, which says whether the listed step comes next
    undecided = status == "failed" and "listed_fallback" in request.effective_options
    if status in ("queued", "downloading", "completed") or (undecided and not child.listed_fallback_started):
        return replace(
            child,
            state="queued" if status == "queued" else "downloading",
            attempt_job_id=observed.attempt_id or child.attempt_job_id,
            attempt_backend=child.submission.backend if child.submission else child.attempt_backend,
            attempt_service=child.submission.service if child.submission else child.attempt_service,
            attempt_title=child.submission.title_id if child.submission else child.attempt_title,
            submission=None,
        )
    if status == "cancelled":
        return replace(
            child,
            state="stopped",
            attempt_job_id=None,
            failure=None,
            submission=None,
            attempt_backend=None,
            attempt_service=None,
            attempt_title=None,
        )
    if status == "failed":
        return replace(
            child,
            state="failed",
            attempt_job_id=None,
            submission=None,
            attempt_backend=None,
            attempt_service=None,
            attempt_title=None,
            failure=observed.failure or classify_failure(),
        )
    if status == "missing":
        return replace(
            child,
            state="failed" if child.interruption_count else "waiting",
            attempt_job_id=None,
            submission=None,
            attempt_backend=None,
            attempt_service=None,
            attempt_title=None,
            interruption_count=child.interruption_count + 1,
            failure=FailureClassification("child", "interrupted") if child.interruption_count else None,
        )
    return child


def _propagate_combined_outcome(children: Sequence[JobChild], updated: JobChild) -> list[JobChild]:
    """Propagate a combined-attempt terminal outcome from its owner to waiting sibling items."""
    if not (updated.coverage_owner and updated.state in TERMINAL_CHILD_STATES):
        return list(children)
    return [
        replace(
            peer,
            state=updated.state,
            failure=updated.failure,
            covered_items=updated.covered_items,
            coverage_owner=False,
        )
        if peer.request.id in updated.covered_items
        and (
            peer.state == "waiting"
            or (
                updated.state == "completed"
                and peer.state in ("failed", "stopped")
                and peer.covered_items == updated.covered_items
            )
        )
        and not (peer.attempt_job_id or peer.submission)
        else peer
        for peer in children
    ]


def _normalized_destination(path: str | None) -> str | None:
    if not path:
        return None
    text = str(path).strip().replace("\\", "/")
    while "//" in text and not text.startswith("//"):
        text = text.replace("//", "/")
    trimmed = text.rstrip("/")
    return trimmed or ("/" if text.startswith("/") else None)


def _requested_item_keys(items: Sequence[JobItemRequest]) -> set[str]:
    keys: set[str] = set()
    for item in items:
        keys.add(item.id)
        keys.update(item.covered_items)
    return keys


def _requested_destinations(
    items: Sequence[JobItemRequest],
    request: NormalizedJobRequest | None = None,
) -> set[str]:
    dests: set[str] = set()
    for item in items:
        if norm := _normalized_destination(item.destination_path):
            dests.add(norm)
    if request is not None and isinstance(opt_dest := request.effective_options.get("destination_path"), str):
        if norm := _normalized_destination(opt_dest):
            dests.add(norm)
    return dests


def _destinations_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    try:
        p_left, p_right = Path(left), Path(right)
        return p_left.is_relative_to(p_right) or p_right.is_relative_to(p_left)
    except ValueError:
        return False


def _child_item_keys(child: JobChild) -> set[str]:
    return {child.request.id, *child.request.covered_items, *child.covered_items}


def _existing_admission(
    active: Sequence[DownstreamJob], request: NormalizedJobRequest
) -> AlreadyQueued | Refused | None:
    return _check_active_jobs(
        active,
        _requested_item_keys(request.items),
        request=request,
        requested_destinations=_requested_destinations(request.items, request=request),
    )


def _check_active_jobs(
    active: Sequence[DownstreamJob],
    requested: set[str],
    *,
    request: NormalizedJobRequest | None = None,
    retry: bool = False,
    requested_destinations: set[str] | None = None,
) -> AlreadyQueued | Refused | None:
    if request and request.direct:
        targets = {i.selector for i in request.items if i.id in requested}
        requested = requested | {
            c.request.id
            for job in active
            if job.request.direct and (job.request.service, job.request.title_id) == (request.service, request.title_id)
            for c in job.children
            if c.request.selector in targets
        }
    for job in active:
        for child in job.children:
            if child.state == "failed" and requested.intersection(_child_item_keys(child)):
                return Refused(
                    "active_failed_child",
                    f"{child.request.label} failed in active job {job.id}. Retry that item in Activity.",
                    job.id,
                    child.id,
                )
    if request is not None and not retry:
        for job in active:
            if all(child.state != "cancelled" for child in job.children) and _same_job_request(job.request, request):
                return AlreadyQueued(job.id)
    for job in active:
        labels = [
            child.request.label
            for child in job.children
            if child.state != "cancelled" and requested.intersection(_child_item_keys(child))
        ]
        if labels:
            return Refused(
                "partial_overlap",
                f"Already in active job {job.id}: {', '.join(labels)}. Change the selection or wait for that job to finish.",
                job.id,
            )
    if requested_destinations:
        for job in active:
            job_dest = (
                _normalized_destination(opt_dest)
                if isinstance(opt_dest := job.request.effective_options.get("destination_path"), str)
                else None
            )
            for child in job.children:
                if child.state == "cancelled":
                    continue
                child_dest = _normalized_destination(child.request.destination_path) or job_dest
                if child_dest and any(
                    _destinations_overlap(child_dest, req_dest) for req_dest in requested_destinations
                ):
                    return Refused(
                        "destination_conflict",
                        f"Destination {child_dest} is already reserved by active job {job.id}.",
                        job.id,
                        child.id,
                    )
    return None


def _same_job_request(saved: NormalizedJobRequest, request: NormalizedJobRequest) -> bool:
    if saved == request:
        return True
    if "item_options" not in saved.effective_options:
        return False
    options = saved.runtime_options()
    per_item = options.pop("item_options")
    if not isinstance(per_item, Mapping):
        return False
    audio_job = options.get("kind") == "audio_add"

    def continuation(value: object) -> bool:
        return isinstance(value, Mapping) and (
            value.get("kind") == "retry"
            or audio_job
            and (
                value.get("kind") == "upgrade"
                or value.get("kind") == "audio_add"
                and (value.get("anyway") is True or value.get("asked") is True)
            )
        )

    overrides = {item: value for item, value in _object(per_item).items() if not continuation(value)}
    if overrides:
        options["item_options"] = overrides
    return replace(saved, effective_options=options) == request


def activity_retry_duplicate(job: DownstreamJob, request: NormalizedJobRequest) -> bool:
    selected = {item.id for item in request.items}
    items = [child for child in job.children if child.request.id in selected]
    if len(items) != len(selected) or any(child.state not in ACTIVE_CHILD_STATES for child in items):
        return False
    if job.request.direct and request.direct:
        return (
            job.request.service == request.service
            and job.request.title_id == request.title_id
            and (job.request.effective_options == request.effective_options)
        )
    if job.request == request:
        return True
    overrides = job.request.effective_options.get("item_options")
    return isinstance(overrides, Mapping) and all(
        child.request.id in overrides
        and _canonical_json(overrides[child.request.id]) == _canonical_json(request.options_for_item(child.request.id))
        for child in items
    )


def _prune_terminal_jobs(
    document: StoreDocument,
    *,
    max_terminal_jobs: int | None,
    max_age: timedelta | None = None,
    now: datetime | None = None,
    protect_ids: Collection[str] = (),
) -> StoreDocument:
    if max_terminal_jobs is None and max_age is None:
        return document
    if max_age is None and max_terminal_jobs is not None and len(document.jobs) <= max_terminal_jobs:
        return document
    protected = set(protect_ids) | document.staged_job_ids | set(document.paused_job_ids)
    prunable: list[tuple[int, DownstreamJob]] = []
    protected_terminal = 0
    for index, job in enumerate(document.jobs):
        if job.state not in TERMINAL_JOB_STATES:
            continue
        if job.id in protected:
            protected_terminal += 1
        else:
            prunable.append((index, job))
    if not prunable:
        return document
    drop_indices: set[int] = set()
    kept_prunable: list[tuple[int, DownstreamJob]] = prunable
    if max_age is not None:
        cutoff = _utc(now) - max_age
        next_kept: list[tuple[int, DownstreamJob]] = []
        for index, job in kept_prunable:
            if job.updated_at < cutoff:
                drop_indices.add(index)
            else:
                next_kept.append((index, job))
        kept_prunable = next_kept
    if max_terminal_jobs is not None:
        budget = max(0, max_terminal_jobs - protected_terminal)
        if len(kept_prunable) > budget:
            ranked = sorted(
                kept_prunable,
                key=lambda pair: (pair[1].updated_at, pair[0]),
                reverse=True,
            )
            for index, _ in ranked[budget:]:
                drop_indices.add(index)
    if not drop_indices:
        return document
    remaining = tuple(job for index, job in enumerate(document.jobs) if index not in drop_indices)
    return document._replace(jobs=remaining)


class JobStore:
    def __init__(
        self,
        path: Path,
        *,
        max_terminal_jobs: int | Callable[[], int | None] | None = DEFAULT_MAX_TERMINAL_JOBS,
    ) -> None:
        if not callable(max_terminal_jobs):
            _require(
                max_terminal_jobs is None or (not isinstance(max_terminal_jobs, bool) and max_terminal_jobs >= 0),
                "Expected a non-negative terminal job limit",
            )
        self.path = path
        self._max_terminal_jobs = max_terminal_jobs
        self._target_path()
        self._snapshot_lock = Lock()
        self._snapshot: _StoreSnapshot | None = None
        self._cached_db: tuple[Path, state_db.StateDB] | None = None

    def _resolve_max_terminal_jobs(self, override: int | None = None) -> int | None:
        limit = (
            (self._max_terminal_jobs() if callable(self._max_terminal_jobs) else self._max_terminal_jobs)
            if override is None
            else override
        )
        _require(
            limit is None or (not isinstance(limit, bool) and limit >= 0),
            "Expected a non-negative terminal job limit",
        )
        return limit

    def _target_path(self) -> Path:
        resolved = self.path.resolve()
        _require(
            LEGACY_QUEUE_FILENAME not in (self.path.name, resolved.name),
            "The legacy queue cannot be a job store",
        )
        return resolved

    def _db_path(self, target: Path | None = None) -> Path:
        resolved = target if target is not None else self._target_path()
        return resolved.parent / "state.db"

    def _db(self, target: Path | None = None) -> state_db.StateDB:
        db_path = self._db_path(target)
        with self._snapshot_lock:
            cached = self._cached_db
            if cached is not None and cached[0] == db_path:
                return cached[1]
        db = state_db.StateDB.for_path(db_path)
        register_jobs_corruption_handler(db)
        with self._snapshot_lock:
            self._cached_db = (db_path, db)
        return db

    def _ensure_migrated(self, target: Path, db: state_db.StateDB) -> None:
        with self._snapshot_lock:
            snap = self._snapshot
        if snap is not None and snap.exists and snap.token.path == db.path and snap.token.generation == db.generation:
            return
        migrate_jobs_file(db, target)

    def _read_document_in(
        self,
        conn: sqlite3.Connection,
        db: state_db.StateDB,
        *,
        update_cache: bool = True,
    ) -> tuple[bool, StoreDocument, dict[str, _RowRecord], int | None]:
        """Read ``jobs_meta`` + ``jobs`` inside an active transaction, hitting cache when revision matches."""
        meta_row = conn.execute(
            """
            SELECT
                schema_version,
                paused_all,
                paused_job_ids_json,
                staged_job_ids_json,
                staged_baselines_json,
                legacy_migrated,
                revision
            FROM jobs_meta
            WHERE id = 1
            """
        ).fetchone()
        revision = int(meta_row[6]) if meta_row is not None else None
        token = _JobsCacheToken(db.path, db.generation, revision)
        with self._snapshot_lock:
            snap = self._snapshot
        if snap is not None and snap.token == token:
            return snap.exists, snap.document, snap.rows, revision
        if meta_row is None:
            empty = StoreDocument((), frozenset())
            if update_cache:
                with self._snapshot_lock:
                    self._snapshot = _StoreSnapshot(token, False, empty, {})
            return False, empty, {}, None
        job_rows = conn.execute("SELECT id, seq, payload_json FROM jobs ORDER BY seq ASC").fetchall()
        prev_rows = snap.rows if snap is not None and snap.token.path == db.path else None
        document, new_rows = _decode_meta_and_rows(meta_row, job_rows, prev_rows)
        if update_cache:
            with self._snapshot_lock:
                self._snapshot = _StoreSnapshot(token, True, document, new_rows)
        return True, document, new_rows, revision

    def _read_document(self, target: Path, db: state_db.StateDB) -> tuple[bool, StoreDocument]:
        """Read the store inside one explicit ``db.read()`` transaction without creating ``state.db`` if empty."""
        data_dir = target.parent
        has_marker = (
            _jobs_migrated_marker(data_dir).exists()
            or target.with_name(f"{target.name}.migrated").exists()
            or (data_dir / "jobs.json.migrated").exists()
        )
        if not db.path.exists() and not target.exists() and not _backup_path(target).exists() and not has_marker:
            with self._snapshot_lock:
                self._snapshot = None
            return False, StoreDocument((), frozenset())
        with db.read() as conn:
            exists, document, _, _ = self._read_document_in(conn, db)
            return exists, document

    def exists(self) -> bool:
        """Return whether durable job store state exists (distinguishing uninitialized from empty-after-write)."""
        try:
            target = self._target_path()
            db = self._db(target)
            with self._snapshot_lock:
                snap = self._snapshot
            if (
                snap is not None
                and snap.exists
                and snap.token.path == db.path
                and snap.token.generation == db.generation
            ):
                with db.read() as conn:
                    if conn.execute("SELECT 1 FROM jobs_meta WHERE id = 1").fetchone() is not None:
                        return True
                    with self._snapshot_lock:
                        self._snapshot = None
                    return False
            data_dir = target.parent
            if target.exists() or _backup_path(target).exists():
                return True
            has_marker = (
                _jobs_migrated_marker(data_dir).exists()
                or target.with_name(f"{target.name}.migrated").exists()
                or (data_dir / "jobs.json.migrated").exists()
            )
            if not db.path.exists() and not has_marker:
                return False
            self._ensure_migrated(target, db)
            with db.read() as conn:
                return conn.execute("SELECT 1 FROM jobs_meta WHERE id = 1").fetchone() is not None
        except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            raise JobStoreError(f"Cannot inspect job store {self.path}") from error

    def revision_token(self) -> str | None:
        """Return an opaque revision token for the current SQLite jobs snapshot, or ``None`` if uninitialized."""
        with self._snapshot_lock:
            snap = self._snapshot
        if snap is not None and snap.exists and snap.token.revision is not None:
            return f"{snap.token.generation}:{snap.token.revision}"
        try:
            target = self._target_path()
            db = self._db(target)
            if not db.path.exists():
                return None
            with db.read() as conn:
                row = conn.execute("SELECT revision FROM jobs_meta WHERE id = 1").fetchone()
                if row is None:
                    return None
                return f"{db.generation}:{int(row[0])}"
        except (state_db.StateDBError, OSError, ValueError) as error:
            raise JobStoreError(f"Cannot read job store revision {self.path}") from error

    def export_jobs_json(self, dest_path: Path) -> Path:
        """Export the current SQLite job store to a legacy ``jobs.json`` file (``0o600``) for rollback."""
        try:
            dest_resolved = dest_path.resolve()
            _require(
                LEGACY_QUEUE_FILENAME not in (dest_path.name, dest_resolved.name),
                "Cannot export job store over the legacy queue file",
            )
            document = self._load_document()
            data, _ = _encode_store_document(document, {})
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(dest_path, data, mode=PRIVATE)
            fsync_directory(dest_path.parent, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)
            return dest_path
        except JobStoreError:
            raise
        except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            raise JobStoreError(f"Cannot export job store to {dest_path}") from error

    def _load_document(self) -> StoreDocument:
        try:
            target = self._target_path()
            db = self._db(target)
            self._ensure_migrated(target, db)
            _, document = self._read_document(target, db)
            return document
        except JobStoreError:
            raise
        except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            raise JobStoreError(f"Cannot load job store {self.path}") from error

    def load(self) -> tuple[DownstreamJob, ...]:
        return self._load_document().jobs

    def is_paused_all(self) -> bool:
        return self._load_document().paused_all

    def pause_state(self) -> tuple[bool, tuple[str, ...]]:
        document = self._load_document()
        return document.paused_all, document.paused_job_ids

    def get_job(self, job_id: str) -> DownstreamJob | None:
        return next((job for job in self.load() if job.id == job_id), None)

    def save(self, jobs: Sequence[DownstreamJob]) -> tuple[DownstreamJob, ...]:
        records = tuple(jobs)
        job_ids = {job.id for job in records}

        def keep_staged(existing: StoreDocument) -> StoreDocument:
            kept = existing.staged_job_ids & job_ids
            baselines = {job_id: baseline for job_id, baseline in existing.staged_baselines.items() if job_id in kept}
            return StoreDocument(
                records,
                kept,
                MappingProxyType(baselines),
                existing.paused_all,
                tuple(job_id for job_id in existing.paused_job_ids if job_id in job_ids),
                existing.legacy_migrated and not kept,
            )

        return self._update(keep_staged, force=True, prune=False)

    def prune_terminal_jobs(
        self,
        *,
        max_terminal_jobs: int | None = None,
        max_age: timedelta | None = None,
        now: datetime | None = None,
    ) -> int:
        limit = self._resolve_max_terminal_jobs(max_terminal_jobs)
        current = self._load_document()
        if _prune_terminal_jobs(current, max_terminal_jobs=limit, max_age=max_age, now=now) == current:
            return 0
        removed = 0

        def merge(existing: StoreDocument) -> StoreDocument:
            nonlocal removed
            pruned = _prune_terminal_jobs(existing, max_terminal_jobs=limit, max_age=max_age, now=now)
            removed = len(existing.jobs) - len(pruned.jobs)
            return pruned

        self._update(merge, prune=False)
        return removed

    def _update_locked(
        self,
        conn: sqlite3.Connection,
        db: state_db.StateDB,
        merge: Callable[[StoreDocument], StoreDocument],
        *,
        initialize: bool = False,
        force: bool = False,
        before_write: Callable[[], None] | None = None,
        prune: bool = True,
        max_terminal_jobs: int | None = None,
        protect_ids: Collection[str] = (),
        preloaded: tuple[bool, StoreDocument, dict[str, _RowRecord], int | None] | None = None,
    ) -> tuple[bool, StoreDocument, _StoreSnapshot | None]:
        """Apply ``merge`` inside an open ``db.write()`` transaction without re-entering locks."""
        exists, existing, prev_rows, prev_revision = (
            preloaded if preloaded is not None else self._read_document_in(conn, db)
        )
        updated = merge(existing)
        changed = updated is not existing and updated != existing
        if prune and max_terminal_jobs is not None and changed:
            updated = _prune_terminal_jobs(
                updated,
                max_terminal_jobs=max_terminal_jobs,
                protect_ids=protect_ids,
            )
            changed = updated is not existing and updated != existing
        if not force and not changed and (exists or not initialize):
            return False, existing, None
        meta_cols = _encode_meta(updated, prev_rows=None if (force or initialize) else prev_rows)
        delete_ids, insert_rows, update_rows, new_rows = _plan_row_changes(
            updated.jobs,
            prev_rows,
            force=force or initialize,
        )
        if before_write is not None:
            before_write()
        if delete_ids:
            for start in range(0, len(delete_ids), 500):
                chunk = delete_ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", chunk)
        if update_rows:
            conn.executemany(
                """
                UPDATE jobs
                SET seq = ?, state = ?, created_at = ?, updated_at = ?, payload_json = ?
                WHERE id = ?
                """,
                update_rows,
            )
        if insert_rows:
            conn.executemany(
                """
                INSERT INTO jobs(id, seq, state, created_at, updated_at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                insert_rows,
            )
        next_revision = (prev_revision or 0) + 1
        conn.execute(
            """
            INSERT INTO jobs_meta(
                id, schema_version, paused_all, paused_job_ids_json,
                staged_job_ids_json, staged_baselines_json, legacy_migrated, revision
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                schema_version = excluded.schema_version,
                paused_all = excluded.paused_all,
                paused_job_ids_json = excluded.paused_job_ids_json,
                staged_job_ids_json = excluded.staged_job_ids_json,
                staged_baselines_json = excluded.staged_baselines_json,
                legacy_migrated = excluded.legacy_migrated,
                revision = excluded.revision
            """,
            (*meta_cols, next_revision),
        )
        snapshot = _StoreSnapshot(
            token=_JobsCacheToken(db.path, db.generation, next_revision),
            exists=True,
            document=updated,
            rows=new_rows,
        )
        return True, updated, snapshot

    def _update(
        self,
        merge: Callable[[StoreDocument], StoreDocument],
        *,
        initialize: bool = False,
        force: bool = False,
        before_write: Callable[[], None] | None = None,
        prune: bool = True,
        protect_ids: Collection[str] = (),
    ) -> tuple[DownstreamJob, ...]:
        try:
            target = self._target_path()
            limit = self._resolve_max_terminal_jobs() if prune else None
            db = self._db(target)
            self._ensure_migrated(target, db)
            pending_snapshot: _StoreSnapshot | None = None
            wrote_legacy_migrated = False

            def commit_cache() -> None:
                if pending_snapshot is not None:
                    with self._snapshot_lock:
                        self._snapshot = pending_snapshot

            with db.write(on_commit=commit_cache) as conn:
                wrote, updated, pending_snapshot = self._update_locked(
                    conn,
                    db,
                    merge,
                    initialize=initialize,
                    force=force,
                    before_write=before_write,
                    prune=prune,
                    max_terminal_jobs=limit,
                    protect_ids=protect_ids,
                )
                wrote_legacy_migrated = wrote and updated.legacy_migrated

            if wrote_legacy_migrated:
                _ensure_jobs_migrated_marker(target.parent)
            return updated.jobs
        except (AttemptConflict, LegacyQueueConversionError, JobStoreError):
            raise
        except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            raise JobStoreError(f"Cannot save job store {self.path}") from error

    def admit(
        self,
        request: NormalizedJobRequest,
        *,
        job_id: str | None = None,
        now: datetime | None = None,
        paused: bool = False,
        deadline: float | None = None,
        cancel_event: Event | None = None,
        reserve_slot: Callable[[], bool] | None = None,
        release_slot: Callable[[], None] | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> AdmissionResult:
        result: AdmissionResult = ADMISSION_PERSISTENCE_FAILURE
        reserved = persisted = False

        def merge(existing: StoreDocument) -> StoreDocument:
            nonlocal result
            active = [job for job in existing.jobs if job.state in ACTIVE_JOB_STATES]
            if prior := _existing_admission(active, request):
                result = prior
                return existing
            ids = {job.id for job in existing.jobs}
            timestamp = _utc(now)
            identifier = generate_job_id(timestamp, ids) if job_id is None else job_id.strip()
            _require(bool(identifier) and identifier not in ids, "Expected a new job ID")
            children = tuple(JobChild(f"{identifier}:{item.id}", item) for item in request.items)
            job = DownstreamJob(
                SCHEMA_VERSION,
                identifier,
                request,
                children,
                "paused" if paused or existing.paused_all else "waiting",
                timestamp,
                timestamp,
            )
            result = Added(identifier)
            held = (*existing.paused_job_ids, identifier) if paused else existing.paused_job_ids
            return existing._replace(jobs=(*existing.jobs, job), paused_job_ids=held)

        def check_before_write() -> None:
            nonlocal reserved
            if before_write is not None:
                before_write()
            if reserve_slot is not None:
                if not reserve_slot():
                    raise _CapacityFull
                reserved = True
            if (cancel_event is not None and cancel_event.is_set()) or (
                deadline is not None and monotonic() >= deadline
            ):
                raise _AdmissionCancelled

        try:
            self._update(merge, before_write=check_before_write)
            persisted = True
            return result
        except _AdmissionCancelled:
            result = ADMISSION_TIMEOUT_REFUSAL
        except _CapacityFull:
            result = ADMISSION_CAPACITY_REFUSAL
        except (OSError, ValueError):
            result = ADMISSION_PERSISTENCE_FAILURE
        finally:
            if reserved and not persisted and release_slot is not None:
                release_slot()
        return result

    def check_admission(self, request: NormalizedJobRequest) -> AlreadyQueued | Refused | None:
        try:
            target = self._target_path()
            db = self._db(target)
            self._ensure_migrated(target, db)
            with db.write() as conn:
                _, document, _, _ = self._read_document_in(conn, db)
                return _existing_admission([job for job in document.jobs if job.state in ACTIVE_JOB_STATES], request)
        except JobStoreError:
            raise
        except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            raise JobStoreError(f"Cannot check job store admission {self.path}") from error

    def reconcile_admission(
        self,
        request: NormalizedJobRequest,
        *,
        job_id: str | None = None,
        not_before: datetime | None = None,
    ) -> AdmissionResult:
        try:
            target = self._target_path()
            db = self._db(target)
            self._ensure_migrated(target, db)
            with db.write() as conn:
                _, document, _, _ = self._read_document_in(conn, db)
                active = [job for job in document.jobs if job.state in ACTIVE_JOB_STATES]
                exact = next(
                    (job for job in active if job.id == job_id and job.request == request),
                    None,
                )
                if exact and (not_before is None or exact.created_at >= _utc(not_before)):
                    return Added(exact.id)
                prior = _existing_admission(active, request)
                return prior if isinstance(prior, AlreadyQueued) else ADMISSION_TIMEOUT_REFUSAL
        except OSError:
            return Refused(
                "reconciliation_failed",
                "DownStream could not confirm whether the download job was saved. Try again.",
            )

    def migrate_legacy_queue(
        self, source_path: Path, *, converted_at: datetime | None = None
    ) -> tuple[DownstreamJob, ...]:
        try:
            target = self._target_path()
            _require(target != source_path.resolve(), "Invalid migration target")
            db = self._db(target)
            self._ensure_migrated(target, db)
            exists, document = self._read_document(target, db)
            if exists and document.legacy_migrated:
                return document.jobs
            if not exists and not source_path.exists():
                return ()
            limit = self._resolve_max_terminal_jobs()
            raw_source: bytes | None
            try:
                raw_source = source_path.read_bytes()
            except FileNotFoundError:
                raw_source = None
            converted = convert_legacy_queue(raw_source, converted_at=converted_at) if raw_source is not None else None
            pending_snapshot: _StoreSnapshot | None = None
            wrote_legacy_migrated = False

            def commit_cache() -> None:
                if pending_snapshot is not None:
                    with self._snapshot_lock:
                        self._snapshot = pending_snapshot

            with db.write(on_commit=commit_cache) as conn:
                preloaded = self._read_document_in(conn, db)
                cur_exists, cur_doc, _, _ = preloaded
                if cur_exists and cur_doc.legacy_migrated:
                    return cur_doc.jobs
                if converted is None:
                    if not cur_exists:
                        return ()
                    wrote, updated, pending_snapshot = self._update_locked(
                        conn,
                        db,
                        lambda existing: existing._replace(
                            staged_job_ids=frozenset(),
                            staged_baselines=MappingProxyType({}),
                            legacy_migrated=True,
                        ),
                        max_terminal_jobs=limit,
                        preloaded=preloaded,
                    )
                else:
                    wrote, updated, pending_snapshot = self._update_locked(
                        conn,
                        db,
                        lambda existing: _merge_legacy(existing, converted, live=True),
                        initialize=True,
                        max_terminal_jobs=limit,
                        preloaded=preloaded,
                    )
                wrote_legacy_migrated = wrote and updated.legacy_migrated

            if wrote_legacy_migrated:
                _ensure_jobs_migrated_marker(target.parent)
            return updated.jobs
        except (LegacyQueueConversionError, JobStoreError):
            raise
        except (state_db.StateDBError, OSError, ValueError, KeyError, RecursionError, OverflowError) as error:
            raise JobStoreError(f"Cannot migrate legacy queue into {self.path}") from error

    def _change_job(
        self,
        job_id: str,
        change: Callable[[DownstreamJob, StoreDocument], DownstreamJob | None],
        now: datetime | None,
        *,
        paused: bool | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> DownstreamJob:
        def merge(document: StoreDocument) -> StoreDocument:
            records = list(document.jobs)
            for index, job in enumerate(records):
                if job.id != job_id:
                    continue
                updated = change(job, document)
                if updated is None:
                    return document
                updated = _paused_for(updated, job.children)
                if updated != job:
                    records[index] = replace(updated, updated_at=max(job.updated_at, _utc(now)))
                held = dict.fromkeys(document.paused_job_ids)
                if updated.state in TERMINAL_JOB_STATES or paused is False:
                    held.pop(job_id, None)
                elif (
                    paused
                    or (job.state == "paused" and not document.paused_all)
                    or any(
                        child.failure_scope == "shared" and child != prior
                        for child, prior in zip(updated.children, job.children)
                    )
                ):
                    held[job_id] = None
                return document._replace(jobs=tuple(records), paused_job_ids=tuple(held))
            raise ValueError("Unknown job")

        return next(
            job for job in self._update(merge, before_write=before_write, protect_ids=(job_id,)) if job.id == job_id
        )

    def _change_child(
        self,
        job_id: str,
        child_or_item_id: str,
        change: Callable[[JobChild, StoreDocument], JobChild],
        *,
        paused: bool | None = None,
        now: datetime | None = None,
    ) -> DownstreamJob:
        def update(job: DownstreamJob, document: StoreDocument) -> DownstreamJob:
            children = list(job.children)
            child = job.find_child(child_or_item_id)
            if child is None:
                raise ValueError("Unknown job item")
            updated = change(child, document)
            if updated == child:
                return job
            _require(
                job.state in ACTIVE_JOB_STATES and child.state in ACTIVE_CHILD_STATES,
                "Job item is not active",
            )
            children[children.index(child)] = updated
            children = _propagate_combined_outcome(children, updated)
            hold = document.holds(job) or bool(paused)
            failure = updated.failure
            state = derive_job_state(children, paused=hold or bool(failure and failure.scope == "shared"))
            return replace(job, children=tuple(children), state=state)

        return self._change_job(job_id, update, now)

    def claim_episodes(
        self,
        job_id: str,
        item_id: str,
        episode_ids: Collection[int],
        *,
        service: str | None = None,
        title: str | None = None,
    ) -> DownstreamJob:
        """Reserve all IDs for one combined file before starting its first attempt."""

        def claim(child: JobChild, document: StoreDocument) -> JobChild:
            keys = tuple(sorted({episode_item(i).id for i in episode_ids}))
            _require(child.request.id in keys and len(keys) > 1, "Invalid combined episode claim")
            if child.covered_items and child.covered_items != keys:
                raise AttemptConflict("The combined episode mapping changed")
            for other in document.jobs:
                if other.state not in ACTIVE_JOB_STATES:
                    continue
                for peer in other.children:
                    if peer.id == child.id or peer.state not in ACTIVE_CHILD_STATES:
                        continue
                    overlap = not set(keys).isdisjoint(peer.covered_items)
                    if (overlap and (other.id != job_id or peer.coverage_owner)) or (
                        peer.request.id in keys and (peer.attempt_job_id or peer.submission)
                    ):
                        raise AttemptConflict("Another download owns this combined episode")
            return replace(
                child,
                covered_items=keys,
                coverage_owner=True,
                attempt_service=service if service is not None else child.attempt_service,
                attempt_title=title if title is not None else child.attempt_title,
            )

        return self._change_child(job_id, item_id, claim)

    def set_child_source(
        self,
        job_id: str,
        item_id: str,
        service: str | None,
        title: str | None,
    ) -> DownstreamJob:
        """Persist the selected source coordinates on an active child before submitting."""

        def update(child: JobChild, _: StoreDocument) -> JobChild:
            return replace(child, attempt_service=service, attempt_title=title)

        return self._change_child(job_id, item_id, update)

    def release_episodes(self, job_id: str, item_id: str) -> DownstreamJob:
        """Clear a pending multi-source selection and combined claim before trying another source."""

        def release(child: JobChild, document: StoreDocument) -> JobChild:
            job = next(j for j in document.jobs if j.id == job_id)
            if job.state not in ACTIVE_JOB_STATES or child.state not in ACTIVE_CHILD_STATES:
                return child
            if (
                not child.covered_items
                and not child.coverage_owner
                and child.attempt_service is None
                and child.attempt_title is None
            ):
                return child
            return replace(
                child,
                covered_items=(),
                coverage_owner=False,
                attempt_service=None,
                attempt_title=None,
            )

        return self._change_child(job_id, item_id, release)

    def set_child_submission(self, job_id: str, item_id: str, submission: Submission | None) -> DownstreamJob:
        def update(child: JobChild, _: StoreDocument) -> JobChild:
            # A new or replaced pending submission invalidates results tagged with the old generation.
            if submission is not None and submission != child.submission and child.attempt_job_id is None:
                return replace(
                    child,
                    submission=submission,
                    attempt_generation=child.attempt_generation + 1,
                )
            return replace(child, submission=submission)

        return self._change_child(job_id, item_id, update)

    def start_child_attempt(
        self,
        job_id: str,
        child_or_item_id: str,
        attempt_job_id: str,
        *,
        state: Literal["queued", "downloading"] = "queued",
        backend: str | None = None,
        now: datetime | None = None,
    ) -> DownstreamJob:
        def start(child: JobChild, document: StoreDocument) -> JobChild:
            identifier = attempt_job_id.strip()
            _require(
                bool(identifier) and child.state in ACTIVE_CHILD_STATES,
                "Expected an active item and attempt ID",
            )
            _check_attempt_owner(child, identifier, document)
            _require(
                child.attempt_job_id in (None, identifier),
                "Item already has an attempt",
            )
            same_attempt = child.attempt_job_id == identifier
            next_gen = (
                child.attempt_generation
                if same_attempt or child.submission is not None
                else child.attempt_generation + 1
            )
            return replace(
                child,
                state=state,
                attempt_job_id=identifier,
                attempt_backend=backend,
                attempt_service=child.submission.service if child.submission else child.attempt_service,
                attempt_title=child.submission.title_id if child.submission else child.attempt_title,
                attempt_generation=next_gen,
                failure=None,
                submission=None,
            )

        return self._change_child(job_id, child_or_item_id, start, now=now)

    def verify_attempt_ownership(
        self,
        job_id: str,
        child_or_item_id: str,
        *,
        attempt_id: str | None = None,
        backend: str | None = None,
        generation: int | None = None,
    ) -> JobChild:
        job = self.get_job(job_id)
        if job is None:
            raise ValueError("Unknown job")
        child = job.find_child(child_or_item_id)
        if child is None:
            raise ValueError("Unknown job item")
        _require_attempt_match(
            child,
            expected_attempt_id=attempt_id,
            expected_backend=backend,
            expected_generation=generation,
        )
        return child

    def clear_child_attempt(self, job_id: str, item_id: str, attempt_job_id: str) -> DownstreamJob:
        def clear(child: JobChild, _: StoreDocument) -> JobChild:
            _require(child.attempt_job_id == attempt_job_id, "Attempt changed")
            return replace(
                child,
                attempt_job_id=None,
                attempt_backend=None,
                attempt_service=None,
                attempt_title=None,
                state="waiting",
            )

        return self._change_child(job_id, item_id, clear)

    def start_listed_fallback(self, job_id: str, item_id: str) -> DownstreamJob:
        def started(child: JobChild, _: StoreDocument) -> JobChild:
            # one stopped meanwhile is left as it is: submit_job() then refuses to start its download
            return replace(child, listed_fallback_started=True) if child.state in ACTIVE_CHILD_STATES else child

        return self._change_child(job_id, item_id, started)

    def mark_child_downloading(
        self, job_id: str, child_or_item_id: str, *, now: datetime | None = None
    ) -> DownstreamJob:
        return self._change_child(
            job_id,
            child_or_item_id,
            lambda child, _: replace(child, state="downloading"),
            now=now,
        )

    def complete_child(
        self,
        job_id: str,
        child_or_item_id: str,
        *,
        paused: bool | None = None,
        now: datetime | None = None,
        expected_attempt_id: str | None = None,
        expected_backend: str | None = None,
        expected_generation: int | None = None,
    ) -> DownstreamJob:
        return self._finish_child(
            job_id,
            child_or_item_id,
            "completed",
            None,
            paused,
            now,
            expected_attempt_id=expected_attempt_id,
            expected_backend=expected_backend,
            expected_generation=expected_generation,
        )

    def cancel_child(
        self,
        job_id: str,
        child_or_item_id: str,
        *,
        paused: bool | None = None,
        now: datetime | None = None,
        expected_attempt_id: str | None = None,
        expected_backend: str | None = None,
        expected_generation: int | None = None,
    ) -> DownstreamJob:
        return self._finish_child(
            job_id,
            child_or_item_id,
            "cancelled",
            None,
            paused,
            now,
            expected_attempt_id=expected_attempt_id,
            expected_backend=expected_backend,
            expected_generation=expected_generation,
        )

    def stop_child(
        self,
        job_id: str,
        child_or_item_id: str,
        *,
        paused: bool | None = None,
        expected_attempt_id: str | None = None,
        expected_backend: str | None = None,
        expected_generation: int | None = None,
    ) -> DownstreamJob:
        return self._finish_child(
            job_id,
            child_or_item_id,
            "stopped",
            None,
            paused,
            None,
            expected_attempt_id=expected_attempt_id,
            expected_backend=expected_backend,
            expected_generation=expected_generation,
        )

    def fail_child(
        self,
        job_id: str,
        child_or_item_id: str,
        failure: FailureClassification,
        *,
        paused: bool | None = None,
        now: datetime | None = None,
        expected_attempt_id: str | None = None,
        expected_backend: str | None = None,
        expected_generation: int | None = None,
    ) -> DownstreamJob:
        return self._finish_child(
            job_id,
            child_or_item_id,
            "failed",
            failure,
            paused,
            now,
            expected_attempt_id=expected_attempt_id,
            expected_backend=expected_backend,
            expected_generation=expected_generation,
        )

    def fail_unstarted_children(
        self, job_id: str, item_ids: Collection[str], failure: FailureClassification
    ) -> DownstreamJob:
        def fail(job: DownstreamJob, document: StoreDocument) -> DownstreamJob:
            children = tuple(
                replace(child, state="failed", failure=failure)
                if child.request.id in item_ids
                and child.state == "waiting"
                and not (child.attempt_job_id or child.submission)
                else child
                for child in job.children
            )
            if children == job.children:
                return job
            state = derive_job_state(children, paused=document.holds(job) or failure.scope == "shared")
            return replace(job, children=children, state=state)

        return self._change_job(job_id, fail, None)

    def stage_audio_fallback(self, job_id: str, episode_ids: Collection[int]) -> list[int]:
        return self._stage_audio_items(
            job_id,
            episode_ids,
            {"kind": "upgrade", "replace": True},
            preserve_audio=True,
        )

    def stage_confirmed_audio(self, job_id: str, episode_id: int, language: str) -> bool:
        return bool(
            self._stage_audio_items(
                job_id,
                (episode_id,),
                {"kind": "audio_add", "audio": language, "anyway": True},
            )
        )

    def stage_audio_question(self, job_id: str, episode_id: int, language: str) -> bool:
        return bool(
            self._stage_audio_items(
                job_id,
                (episode_id,),
                {"kind": "audio_add", "audio": language, "asked": True},
            )
        )

    def _stage_audio_items(
        self,
        job_id: str,
        episode_ids: Collection[int],
        item_options: Mapping[str, object],
        *,
        preserve_audio: bool = False,
    ) -> list[int]:
        def eligible(child: JobChild) -> bool:
            return (
                child.request.sonarr_episode_id in episode_ids
                and child.state == "waiting"
                and child.attempt_job_id is None
                and child.submission is None
            )

        def stage(job: DownstreamJob, _: StoreDocument) -> DownstreamJob:
            options = job.request.runtime_options()
            _require(options.get("kind") == "audio_add", "Expected an audio add job")
            per_item = _object(options.get("item_options", {}))
            staged: dict[str, Mapping[str, object]] = {}
            for child in job.children:
                if eligible(child):
                    item_id = child.request.id
                    audio = job.request.options_for_item(item_id).get("audio") if preserve_audio else None
                    staged[item_id] = (
                        {**item_options, "audio": audio.strip()}
                        if isinstance(audio, str) and audio.strip()
                        else item_options
                    )
            if not staged:
                return job
            options["item_options"] = {**per_item, **staged}
            return replace(job, request=replace(job.request, effective_options=options))

        job = self._change_job(job_id, stage, None)
        return [
            episode_id
            for child in job.children
            if (episode_id := child.request.sonarr_episode_id) is not None and eligible(child)
        ]

    def _finish_child(
        self,
        job_id: str,
        item_id: str,
        state: JobChildState,
        failure: FailureClassification | None,
        paused: bool | None,
        now: datetime | None,
        *,
        expected_attempt_id: str | None = None,
        expected_backend: str | None = None,
        expected_generation: int | None = None,
    ) -> DownstreamJob:
        enforced = any(v is not None for v in (expected_attempt_id, expected_backend, expected_generation))

        def finish(child: JobChild, _: StoreDocument) -> JobChild:
            if enforced:
                _require_attempt_match(
                    child,
                    expected_attempt_id=expected_attempt_id,
                    expected_backend=expected_backend,
                    expected_generation=expected_generation,
                )
            elif child.state in TERMINAL_CHILD_STATES:
                return child
            return replace(
                child,
                state=state,
                attempt_job_id=None,
                attempt_backend=None,
                attempt_service=None,
                attempt_title=None,
                failure=failure,
                submission=None,
            )

        return self._change_child(job_id, item_id, finish, paused=paused, now=now)

    def reconcile_child_attempt(
        self,
        job_id: str,
        child_or_item_id: str,
        attempt_job_id: str | None,
        status: AttemptStatus | AttemptObservation,
    ) -> DownstreamJob:
        def reconcile(child: JobChild, document: StoreDocument) -> JobChild:
            identifier = status.attempt_id if isinstance(status, AttemptObservation) else None
            if child.attempt_job_id != attempt_job_id or (
                identifier and child.attempt_job_id not in (None, identifier)
            ):
                raise AttemptConflict("Attempt changed")
            if identifier:
                _check_attempt_owner(child, identifier, document)
            return _reconcile_child(child, status, next(job.request for job in document.jobs if job.id == job_id))

        return self._change_child(job_id, child_or_item_id, reconcile)

    def reconcile_startup(
        self,
        probe_attempt: Callable[[DownstreamJob, JobChild], AttemptStatus | AttemptObservation],
        *,
        now: datetime | None = None,
    ) -> tuple[DownstreamJob, ...]:
        snapshot = self.load()
        changes = {}
        claims: Counter[str] = Counter()
        for job in snapshot:
            if job.state in ACTIVE_JOB_STATES:
                for child in job.children:
                    if child.state in ACTIVE_CHILD_STATES and (
                        child.attempt_job_id is not None
                        or child.submission is not None
                        or child.state in ("queued", "downloading", "interrupted")
                    ):
                        observed = probe_attempt(job, child)
                        if (
                            isinstance(observed, AttemptObservation)
                            and observed.attempt_id
                            and child.attempt_job_id not in (None, observed.attempt_id)
                        ):
                            continue
                        if (
                            isinstance(observed, AttemptObservation)
                            and observed.attempt_id
                            and child.attempt_job_id is None
                        ):
                            if observed.attempt_id in child.attempt_history:
                                continue
                            claims[observed.attempt_id] += 1
                        updated = _reconcile_child(child, observed, job.request)
                        if updated != child:
                            changes[job.id, child.id] = child, updated
        if not changes:
            # Another writer may have changed the jobs while the probes ran.
            return self.load()

        def merge(document: StoreDocument) -> StoreDocument:
            owners = {
                identifier: (job.id, child.id)
                for job in document.jobs
                for child in job.children
                for identifier in child.attempt_history
            }

            def apply(job_id: str, child: JobChild) -> JobChild:
                owner = job_id, child.id
                pair = changes.get(owner)
                if not pair or pair[0] != child:
                    return child
                for identifier in pair[1].attempt_history:
                    if owners.get(identifier, owner) != owner or (
                        identifier not in child.attempt_history and claims[identifier] > 1
                    ):
                        return child
                owners.update(dict.fromkeys(pair[1].attempt_history, owner))
                return pair[1]

            records = []
            held = dict.fromkeys(document.paused_job_ids)
            for job in document.jobs:
                updated_list = [apply(job.id, c) for c in job.children]
                changed = [child for child, prior in zip(updated_list, job.children) if child != prior]
                for child in changed:
                    updated_list = _propagate_combined_outcome(updated_list, child)
                children = tuple(updated_list)
                if job.state in ACTIVE_JOB_STATES and children != job.children:
                    shared_failure = any(
                        child.failure_scope == "shared" and child != prior
                        for child, prior in zip(children, job.children)
                    )
                    state = derive_job_state(children, paused=document.holds(job) or shared_failure)
                    if state in TERMINAL_JOB_STATES:
                        held.pop(job.id, None)
                    elif shared_failure or (job.state == "paused" and not document.paused_all):
                        held[job.id] = None
                    job = _paused_for(
                        replace(
                            job,
                            children=children,
                            state=state,
                            updated_at=max(job.updated_at, _utc(now)),
                        ),
                        job.children,
                    )
                records.append(job)
            return document._replace(jobs=tuple(records), paused_job_ids=tuple(held))

        return self._update(merge)

    def retry_item(
        self,
        job_id: str,
        item_id: str,
        *,
        now: datetime | None = None,
        effective_options: Mapping[str, object] | None = None,
    ) -> DownstreamJob:
        return self.retry_items(job_id, (item_id,), now=now, effective_options=effective_options)

    def requeue_cancelled(self, job_id: str, item_id: str) -> DownstreamJob:
        return self._retry_children(job_id, (item_id,), {"cancelled"}, None, None)

    def retry_failed(self, job_id: str, *, now: datetime | None = None) -> DownstreamJob:
        return self.retry_items(job_id, None, now=now)

    def retry_items(
        self,
        job_id: str,
        item_ids: Collection[str] | None,
        *,
        now: datetime | None = None,
        effective_options: Mapping[str, object] | None = None,
    ) -> DownstreamJob:
        return self._retry_children(job_id, item_ids, {"failed", "stopped"}, now, effective_options)

    def _retry_children(
        self,
        job_id: str,
        item_ids: Collection[str] | None,
        states: Collection[JobChildState],
        now: datetime | None,
        effective_options: Mapping[str, object] | None,
    ) -> DownstreamJob:
        def retry(job: DownstreamJob, document: StoreDocument) -> DownstreamJob:
            updated = _retry_job(job, document, item_ids, states, effective_options)
            if isinstance(updated, Refused):
                raise ValueError("Job item is active elsewhere")
            return updated

        return self._change_job(job_id, retry, now)

    def stage_activity_retry(
        self, job_id: str, request: NormalizedJobRequest, *, reserve: Callable[[], None]
    ) -> tuple[DownstreamJob, DownstreamJob] | AlreadyQueued | Refused:
        before: DownstreamJob | None = None
        item_ids = {item.id for item in request.items}
        prior: AlreadyQueued | Refused | None = None

        def stage(job: DownstreamJob, document: StoreDocument) -> DownstreamJob | None:
            nonlocal before, prior
            before = job
            prior = None
            if activity_retry_duplicate(job, request):
                prior = AlreadyQueued(job_id)
                return None
            updated = _retry_job(
                job,
                document,
                item_ids,
                {"failed", "stopped"},
                request.effective_options,
            )
            if isinstance(updated, Refused):
                prior = updated
                return None
            return updated

        staged = self._change_job(job_id, stage, None, before_write=reserve)
        assert before is not None
        return prior if prior is not None else (before, staged)

    def rollback_activity_retry(
        self, before: DownstreamJob, staged: DownstreamJob, item_ids: Collection[str]
    ) -> DownstreamJob | None:
        def merge(document: StoreDocument) -> StoreDocument:
            for index, job in enumerate(document.jobs):
                if job.id != before.id:
                    continue
                restored = _rollback_retry(job, before, staged, item_ids, document.holds(job))
                if restored == job:
                    return document
                held = document.paused_job_ids
                if restored.state in TERMINAL_JOB_STATES:
                    held = tuple(job_id for job_id in held if job_id != before.id)
                return document._replace(
                    jobs=(
                        *document.jobs[:index],
                        restored,
                        *document.jobs[index + 1 :],
                    ),
                    paused_job_ids=held,
                )
            return document

        return next((job for job in self._update(merge, protect_ids=(before.id,)) if job.id == before.id), None)

    def set_job_paused(
        self,
        job_id: str,
        paused: bool,
        *,
        reason: FailureClassification | None = None,
        now: datetime | None = None,
    ) -> DownstreamJob:
        """Pause a job, for the shared failure it pauses itself for (reason) or by hand, or resume it. Resuming, or a
        pause by hand of a job that runs, takes the why away; a job paused already keeps its own."""

        def change(job: DownstreamJob, document: StoreDocument) -> DownstreamJob:
            if job.state not in ACTIVE_JOB_STATES:
                return job
            state = "paused" if paused else derive_job_state(job.children, paused=document.paused_all)
            why = (reason or (job.pause_reason if job.state == "paused" else None)) if paused else None
            return replace(job, state=state, pause_reason=why)

        return self._change_job(job_id, change, now, paused=paused)

    def set_job_options(
        self,
        job_id: str,
        options_override: Mapping[str, object] | None,
        *,
        now: datetime | None = None,
    ) -> DownstreamJob:
        def change(job: DownstreamJob, _: StoreDocument) -> DownstreamJob:
            options = dict(job.request.effective_options)
            options.pop("options", None)
            if options_override:
                options["options"] = options_override
            return replace(job, request=replace(job.request, effective_options=options))

        return self._change_job(job_id, change, now)

    def _set_all_paused(self, paused: bool, now: datetime | None) -> tuple[DownstreamJob, ...]:
        def merge(document: StoreDocument) -> StoreDocument:
            records = []
            for job in document.jobs:
                if job.state in ACTIVE_JOB_STATES:
                    state, why = (
                        derive_job_state(job.children, paused=paused),
                        job.pause_reason if paused else None,
                    )
                    if (job.state, job.pause_reason) != (state, why):
                        job = replace(
                            job,
                            state=state,
                            pause_reason=why,
                            updated_at=max(job.updated_at, _utc(now)),
                        )
                records.append(job)
            return document._replace(
                jobs=tuple(records),
                paused_all=paused,
                paused_job_ids=document.paused_job_ids if paused else (),
            )

        return tuple(job for job in self._update(merge) if job.state in ACTIVE_JOB_STATES)

    def pause_all(self, *, now: datetime | None = None) -> tuple[DownstreamJob, ...]:
        return self._set_all_paused(True, now)

    def resume_all(self, *, now: datetime | None = None) -> tuple[DownstreamJob, ...]:
        return self._set_all_paused(False, now)


def _retry_job(
    job: DownstreamJob,
    document: StoreDocument,
    item_ids: Collection[str] | None,
    states: Collection[JobChildState],
    effective_options: Mapping[str, object] | None,
) -> DownstreamJob | Refused:
    candidates = (
        job.children if item_ids is None else tuple(c for i in item_ids if (c := job.find_child(i)) is not None)
    )
    selected = [child for child in candidates if child.state in states]
    _require(
        bool(selected) and (item_ids is None or len({c.id for c in selected}) == len(item_ids)),
        "Job items are not eligible to retry",
    )
    selected_ids = {key for child in selected for key in _child_item_keys(child)}
    selected_dests = _requested_destinations(
        [child.request for child in selected],
        request=job.request if job.request.direct else None,
    )
    active = [other for other in document.jobs if other.id != job.id and other.state in ACTIVE_JOB_STATES]
    conflict = _check_active_jobs(
        active,
        selected_ids,
        request=job.request if job.request.direct else None,
        retry=True,
        requested_destinations=selected_dests,
    )
    if isinstance(conflict, Refused):
        return conflict
    children = tuple(
        replace(
            child,
            state="waiting",
            attempt_job_id=None,
            failure=None,
            interruption_count=0,
            covered_items=(),
            coverage_owner=False,
            attempt_service=None,
            attempt_title=None,
            listed_fallback_started=False,
        )
        if child in selected
        else child
        for child in job.children
    )
    request = job.request
    if effective_options is not None and not request.direct:
        options = request.runtime_options()
        overrides = _object(options.get("item_options", {}))
        per_item = effective_options.get("item_options")
        for item_id in {child.request.id for child in selected}:
            chosen = per_item.get(item_id) if isinstance(per_item, Mapping) else None
            overrides[item_id] = {**_object(chosen)} if isinstance(chosen, Mapping) else {**effective_options}
        options["item_options"] = overrides
        request = replace(request, effective_options=options)
    return replace(
        job,
        request=request,
        children=children,
        state=derive_job_state(children, paused=document.holds(job)),
    )


def _rollback_retry(
    job: DownstreamJob,
    before: DownstreamJob,
    staged: DownstreamJob,
    item_ids: Collection[str],
    paused: bool,
) -> DownstreamJob:
    options = job.request.runtime_options()
    overrides = _object(options.pop("item_options", {}))
    prior = _object(before.request.runtime_options().get("item_options", {}))
    expected = _object(staged.request.runtime_options().get("item_options", {}))
    previous_children = {child.id: child for child in before.children}
    staged_children = {child.id: child for child in staged.children}
    children = []
    for child in job.children:
        item = child.request.id
        if item in item_ids and child == staged_children.get(child.id) and overrides.get(item) == expected.get(item):
            child = previous_children[child.id]
            if item in prior:
                overrides[item] = prior[item]
            else:
                overrides.pop(item, None)
        children.append(child)
    restored = tuple(children)
    if restored == job.children:
        return job
    if overrides or before.request.effective_options.get("item_options") == {}:
        options["item_options"] = overrides
    request = replace(job.request, effective_options=options)
    if job == staged and request == before.request and restored == before.children:
        return before
    return replace(
        job,
        request=request,
        children=restored,
        state=derive_job_state(restored, paused=paused),
    )


def _whole(value: object) -> int:
    if isinstance(value, float):
        _require(math.isfinite(value), "Expected a finite number")
        return int(value)
    return int(value) if isinstance(value, (int, str)) else _expect(value, int)


def _numbering(raw: object) -> dict[str, object]:
    show = _object(raw)
    numbering: dict[str, object] = {}
    if raw_seasons := show.get("season_map"):
        seasons = {_whole(key): _whole(value) for key, value in _expect(raw_seasons, Mapping).items()}
        if seasons:
            numbering["season_map"] = seasons
    if file_name := str(show.get("file_name") or "").strip():
        numbering["file_name"] = file_name
    if (raw_episodes := show.get("episode_map")) and (mapped := _episode_map(raw_episodes)):
        numbering["episode_map"] = mapped
    if (raw_ep := show.get("episode_offset")) and (ep_offset := _whole(raw_ep)):
        numbering["episode_offset"] = ep_offset
    if (raw_season := show.get("season_offset")) and (season_offset := _whole(raw_season)):
        numbering["season_offset"] = season_offset
        if (raw_from := show.get("season_offset_from")) and (start := _whole(raw_from)) > 1:
            numbering["season_offset_from"] = start
    if show.get("join_parts") is False:
        numbering["join_parts"] = False
    if parts := show.get("parts"):
        _require(str(parts) in ALLOWED_PARTS, "Invalid parts count")
        numbering["parts"] = _whole(parts)
    if (name := show.get("episode_name") or "joined") != "joined":
        _require(name in EPISODE_NAME_MODES, "Invalid episode name mode")
        numbering["episode_name"] = name
    if svc := str(show.get("service") or "").strip():
        numbering["service"] = svc
    if ttl := str(show.get("title") or "").strip():
        numbering["title"] = ttl
    return numbering


def _episode_map(raw: object) -> dict[str, str]:
    episode_map: dict[str, str] = {}
    for source, target in _expect(raw, Mapping).items():
        match = EPISODE_RE.fullmatch(str(source).strip().upper())
        mapped = EPISODE_RE.fullmatch(str(target).strip().upper())
        if not match or match[3] or not mapped:
            raise ValueError("Invalid episode map entry")
        episode_map[f"S{int(match[1]):02}E{int(match[2]):02}"] = (
            f"S{int(mapped[1]):02}E{int(mapped[2]):02}{mapped[3] or ''}"
        )
    return episode_map


def _sync_options(entry: Mapping[str, object]) -> dict[str, object]:
    texts = {key: _expect(entry[key], str) for key in ("proxy", "audio", "kind") if key in entry}
    _require(
        all(value.strip() for value in texts.values()),
        "Expected non-empty legacy option",
    )
    options: dict[str, object] = {
        "kind": "manual",
        "replace": _expect(entry.get("replace", False), bool),
        **texts,
    }
    options.update(
        {key: _object(entry[key]) for key in ("options", "service_options", "video", "extra") if key in entry}
    )
    if "numbering" in entry:
        options["numbering"] = _numbering(entry["numbering"])
    return {key: _freeze_json(item, (key,)) for key, item in options.items()}


def episode_item(episode: int) -> JobItemRequest:
    return JobItemRequest(f"sonarr:{episode}", f"Episode {episode}", sonarr_episode_id=episode)


def _batch_request(entries: Sequence[Mapping[str, object]]) -> NormalizedJobRequest:
    base_options = _sync_options(entries[0])
    base_json = _canonical_json(base_options)
    items: dict[int, JobItemRequest] = {}
    per_item: dict[str, dict[str, object]] = {}
    for index, entry in enumerate(entries):
        options = _sync_options(entry) if index else base_options
        differs = _canonical_json(options) != base_json
        episodes = _sequence(entry["episodes"])
        _require(bool(episodes), "Expected one or more episodes")
        for raw_episode in episodes:
            episode = _expect(raw_episode, int)
            if episode in items:
                continue
            item = items[episode] = episode_item(episode)
            if differs:
                per_item[item.id] = options
    effective = {**base_options, "item_options": per_item} if per_item else base_options
    return NormalizedJobRequest(None, None, tuple(items.values()), effective)


def _convert_batch(batch: str, value: object, updated: datetime | None) -> DownstreamJob | None:
    _require(bool(BATCH_ID_PATTERN.fullmatch(batch)), "Invalid legacy batch ID")
    entries = [_object(value)] if isinstance(value, Mapping) else list(map(_object, _sequence(value)))
    _require(bool(entries), "Expected one or more legacy syncs")
    # A legacy batch may mix libraries whose episode IDs overlap.
    entries = [entry for entry in entries if not _expect(entry.get("sonarr", ""), str)]
    if not entries:
        return None
    paused = [_expect(entry.get("paused", False), bool) for entry in entries]
    state: JobState = "paused" if any(paused) else "waiting"
    try:
        created = datetime.strptime(batch.rsplit("-", 1)[0], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        created = updated or EPOCH_UTC

    request = _batch_request(entries)
    children = tuple(JobChild(f"{batch}:{item.id}", item) for item in request.items)
    return DownstreamJob(SCHEMA_VERSION, batch, request, children, state, created, updated or created)


def convert_legacy_queue(
    raw: bytes | str | Mapping[str, object], *, converted_at: datetime | None = None
) -> tuple[DownstreamJob, ...]:
    """Convert a legacy snapshot without I/O or starting work."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        payload: object = json.loads(text, object_pairs_hook=_unique_object) if isinstance(text, str) else text
        _require(
            converted_at is None or converted_at.utcoffset() is not None,
            "Expected a timezone-aware datetime",
        )
        updated = converted_at.astimezone(timezone.utc) if converted_at is not None else None
        return tuple(
            job
            for batch, value in sorted(_object(payload).items())
            if (job := _convert_batch(batch, value, updated)) is not None
        )
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as error:
        raise LegacyQueueConversionError("Invalid legacy queue") from error


def _reconcile_staged_job(
    prior: DownstreamJob | None,
    incoming: DownstreamJob,
    baseline: tuple[NormalizedJobRequest, JobState] | None,
) -> DownstreamJob:
    if prior is None:
        return incoming
    if baseline is not None and incoming.request == baseline[0]:
        request, children, added_work = prior.request, prior.children, False
    else:
        request = incoming.request
        prior_children = {child.id: child for child in prior.children}
        children = tuple(
            replace(saved, request=child.request) if (saved := prior_children.get(child.id)) is not None else child
            for child in incoming.children
        )
        added_work = any(child.id not in prior_children for child in incoming.children)
    next_state = prior.state
    if added_work and prior.state not in ("waiting", "running", "paused"):
        if prior.state in ("cancelled", "removed"):
            raise LegacyQueueConversionError(f"Cannot add work to {prior.state} job {prior.id}")
        next_state = incoming.state
    elif prior.state in ("waiting", "paused") and baseline is not None and incoming.state != baseline[1]:
        next_state = incoming.state
    if (prior.request, prior.children, prior.state) == (request, children, next_state):
        return prior
    return replace(
        prior,
        request=request,
        children=children,
        state=next_state,
        updated_at=max(prior.updated_at, incoming.updated_at),
    )


def convert_legacy_queue_file(
    source_path: Path, target: JobStore | Path, *, converted_at: datetime | None = None
) -> tuple[DownstreamJob, ...]:
    store = target if isinstance(target, JobStore) else JobStore(target)
    _require(store._target_path() != source_path.resolve(), "Invalid staging target")

    def merge(existing: StoreDocument) -> StoreDocument:
        _require(store._target_path() != source_path.resolve(), "Invalid staging target")
        return _merge_legacy(
            existing,
            convert_legacy_queue(source_path.read_bytes(), converted_at=converted_at),
        )

    return store._update(merge, initialize=True)


def _merge_legacy(existing: StoreDocument, records: Sequence[DownstreamJob], *, live: bool = False) -> StoreDocument:
    _require(live or not existing.legacy_migrated, "Cannot stage a migrated store")
    converted = {job.id: job for job in records}
    unstaged = {job.id for job in existing.jobs if job.id not in existing.staged_job_ids}
    _require(unstaged.isdisjoint(converted), "Cannot overwrite an unstaged job")
    merged = {job.id: job for job in existing.jobs if job.id in converted or job.id in unstaged}
    for job_id, job in converted.items():
        merged[job_id] = _reconcile_staged_job(merged.get(job_id), job, existing.staged_baselines.get(job_id))
    baselines: dict[str, tuple[NormalizedJobRequest, JobState]] = (
        {} if live else {job_id: (job.request, job.state) for job_id, job in converted.items()}
    )
    return existing._replace(
        jobs=tuple(merged.values()),
        staged_job_ids=frozenset() if live else frozenset(converted),
        staged_baselines=MappingProxyType(baselines),
        paused_job_ids=tuple(job_id for job_id in existing.paused_job_ids if job_id in merged),
        legacy_migrated=live,
    )
