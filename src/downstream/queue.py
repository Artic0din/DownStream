"""SQLite-backed deduplicated job queue with single import ownership and restart-safe checkpoints."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

MediaType = Literal["episode", "movie"]
RequestOrigin = Literal["scheduler", "arr", "manual"]
ImportOwner = Literal["downstream", "arr"]
JobState = Literal["queued", "running", "completed", "failed"]
CheckpointStage = Literal["queued", "downloading", "decrypted", "muxed", "ready_for_import", "imported"]


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower()) or "unknown"


@dataclass(frozen=True, slots=True)
class MediaIdentity:
    """Canonical provider-independent media identity for deduplication."""

    media_type: MediaType
    title: str
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None

    @classmethod
    def for_episode(
        cls,
        *,
        title: str,
        season: int,
        episode: int,
        tvdb_id: int | None = None,
    ) -> MediaIdentity:
        return cls(media_type="episode", title=title, season=season, episode=episode, tvdb_id=tvdb_id)

    @classmethod
    def for_movie(
        cls,
        *,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
    ) -> MediaIdentity:
        return cls(media_type="movie", title=title, year=year, tmdb_id=tmdb_id)

    @property
    def dedupe_key(self) -> str:
        if self.media_type == "episode":
            s = self.season if self.season is not None else 0
            e = self.episode if self.episode is not None else 0
            if self.tvdb_id is not None:
                return f"episode:tvdb:{self.tvdb_id}:s{s:02d}e{e:02d}"
            return f"episode:title:{_slug(self.title)}:s{s:02d}e{e:02d}"
        if self.tmdb_id is not None:
            return f"movie:tmdb:{self.tmdb_id}"
        yr = self.year if self.year is not None else 0
        return f"movie:title:{_slug(self.title)}:{yr}"


@dataclass(frozen=True, slots=True)
class JobRecord:
    job_id: str
    dedupe_key: str
    media_type: MediaType
    title: str
    season: int | None
    episode: int | None
    year: int | None
    service: str
    provider_title_id: str
    request_origin: RequestOrigin
    import_owner: ImportOwner
    state: JobState
    checkpoint_stage: CheckpointStage
    output_path: str | None
    imported: bool
    attempts: int
    error_message: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    created: bool
    job: JobRecord


class JobQueue:
    """Thread-safe, restart-safe SQLite queue enforcing canonical dedupe and single import ownership."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._initialized = False

    def _ensure_db_unlocked(self) -> None:
        if self._initialized and self._db_path.exists():
            return
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    season INTEGER,
                    episode INTEGER,
                    year INTEGER,
                    service TEXT NOT NULL,
                    provider_title_id TEXT NOT NULL,
                    request_origin TEXT NOT NULL,
                    import_owner TEXT NOT NULL,
                    state TEXT NOT NULL,
                    checkpoint_stage TEXT NOT NULL,
                    output_path TEXT,
                    imported INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
        os.chmod(self._db_path, 0o600)
        self._initialized = True

    def enqueue(
        self,
        *,
        identity: MediaIdentity,
        service: str,
        provider_title_id: str,
        request_origin: RequestOrigin,
    ) -> EnqueueResult:
        """Atomically enqueue a job or converge onto the existing record for `identity.dedupe_key`."""
        dedupe_key = identity.dedupe_key
        import_owner: ImportOwner = "arr" if request_origin == "arr" else "downstream"
        now = datetime.now(UTC).isoformat()
        job_id = f"job_{uuid.uuid4().hex[:12]}"

        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO jobs (
                        job_id, dedupe_key, media_type, title, season, episode, year,
                        service, provider_title_id, request_origin, import_owner,
                        state, checkpoint_stage, output_path, imported, attempts,
                        error_message, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', NULL, 0, 0, NULL, ?, ?)
                    """,
                    (
                        job_id,
                        dedupe_key,
                        identity.media_type,
                        identity.title,
                        identity.season,
                        identity.episode,
                        identity.year,
                        service.upper(),
                        provider_title_id,
                        request_origin,
                        import_owner,
                        now,
                        now,
                    ),
                )
                created = cur.rowcount == 1
                row = conn.execute("SELECT * FROM jobs WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
                conn.commit()
        assert row is not None
        return EnqueueResult(created=created, job=_row_to_record(row))

    def list_jobs(self) -> list[JobRecord]:
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
        return [_row_to_record(r) for r in rows]

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_record(row) if row is not None else None

    def list_resumable(self) -> list[JobRecord]:
        """Return unfinished jobs persisted before a restart so work resumes safely."""
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE state IN ('queued', 'running') AND imported = 0 "
                    "ORDER BY created_at ASC"
                ).fetchall()
        return [_row_to_record(r) for r in rows]

    def advance_checkpoint(
        self,
        job_id: str,
        *,
        state: JobState,
        checkpoint_stage: CheckpointStage,
        output_path: str | None = None,
    ) -> JobRecord:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?, checkpoint_stage = ?,
                        output_path = COALESCE(?, output_path), updated_at = ?
                    WHERE job_id = ?
                    """,
                    (state, checkpoint_stage, output_path, now, job_id),
                )
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.commit()
        if row is None:
            raise KeyError(f"Job not found: {job_id}")
        return _row_to_record(row)

    def claim_import(self, job_id: str) -> bool:
        """Atomically claim the single import transition; returns False if already imported."""
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET imported = 1, state = 'completed', checkpoint_stage = 'imported', updated_at = ?
                    WHERE job_id = ? AND imported = 0
                    """,
                    (now, job_id),
                )
                conn.commit()
                return cur.rowcount == 1

    def mark_failed(self, job_id: str, error_message: str) -> JobRecord:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute(
                    "UPDATE jobs SET state = 'failed', error_message = ?, updated_at = ? WHERE job_id = ?",
                    (error_message, now, job_id),
                )
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.commit()
        if row is None:
            raise KeyError(f"Job not found: {job_id}")
        return _row_to_record(row)

    def retry(self, job_id: str) -> JobRecord:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._ensure_db_unlocked()
            with sqlite3.connect(self._db_path) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute(
                    """
                    UPDATE jobs
                    SET state = 'queued', error_message = NULL, attempts = attempts + 1, updated_at = ?
                    WHERE job_id = ? AND state = 'failed'
                    """,
                    (now, job_id),
                )
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.commit()
        if row is None:
            raise KeyError(f"Job not found: {job_id}")
        return _row_to_record(row)


def _row_to_record(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        job_id=str(row["job_id"]),
        dedupe_key=str(row["dedupe_key"]),
        media_type=row["media_type"],
        title=str(row["title"]),
        season=row["season"],
        episode=row["episode"],
        year=row["year"],
        service=str(row["service"]),
        provider_title_id=str(row["provider_title_id"]),
        request_origin=row["request_origin"],
        import_owner=row["import_owner"],
        state=row["state"],
        checkpoint_stage=row["checkpoint_stage"],
        output_path=row["output_path"],
        imported=bool(row["imported"]),
        attempts=int(row["attempts"]),
        error_message=row["error_message"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
