"""Coordinator-scoped movie and TV availability schedules."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from downstream.web import sources
from downstream.web.files import read_json, write_atomic

if TYPE_CHECKING:
    from downstream.web.coordinator import JobCoordinator

LIBRARIES = ("movies", "tv")
MODES = ("partial", "full")
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Policy:
    days: int = 0
    mode: Literal["partial", "full"] = "partial"
    scope: Literal["all", "monitored", "missing"] = "all"
    services: tuple[str, ...] = ()

    @property
    def ttl(self) -> timedelta:
        return timedelta(days=self.days or 1)

    @classmethod
    def read(cls, library: str, settings: Mapping) -> Policy:
        prefix = f"{library}_recheck_"
        days = settings.get(prefix + "days", 0)
        mode = settings.get(prefix + "mode", "partial")
        scope = settings.get(prefix + "scope", "all")
        tags = settings.get(prefix + "services", ())
        if type(days) is not int or not 0 <= days <= 365:
            raise ValueError("Use a whole number of days from 0 (off) to 365")
        if mode not in MODES or scope not in ("all", "monitored", "missing"):
            raise ValueError("Invalid availability recheck mode or title scope")
        if (
            not isinstance(tags, (list, tuple))
            or any(not isinstance(tag, str) or not sources.SERVICE_TAG_RE.fullmatch(tag) for tag in tags)
            or len(tags) != len(set(tags))
        ):
            raise ValueError("Choose valid, distinct services for availability checks")
        return cls(days, mode, scope, tuple(tags))

    def settings(self, library: str) -> dict:
        return {
            f"{library}_recheck_{key}": value
            for key, value in {**asdict(self), "services": list(self.services)}.items()
        }

    def titles(self, library: str, entries: list[dict]) -> list[dict]:
        movies = library == "movies"
        selected = {}
        for entry in entries:
            key = entry.get("tmdbId" if movies else "tvdbId")
            if type(key) is not int or key <= 0:
                continue
            if self.scope == "monitored" and not entry.get("monitored"):
                continue
            if self.scope == "missing" and (entry.get("hasFile") if movies else not entry.get("missing")):
                continue
            selected.setdefault(key, entry)
        return list(selected.values())


@dataclass
class Run:
    mode: str
    started_at: float
    total: int = 0
    checked: int = 0
    skipped: int = 0
    failed: int = 0
    error: str = ""
    finished_at: float = 0
    aborted: bool = False

    async def check(
        self,
        titles: list[dict],
        id_key: str,
        probe: Callable[[dict], Awaitable[tuple[dict, bool] | None]],
        save: Callable[[dict[str, dict]], None],
    ) -> None:
        """One title at a time. Skip cache hits and checkpoint completed probes in bounded batches."""
        self.total = len(titles)
        pending = {}
        try:
            for title in titles:
                await asyncio.sleep(0)  # a long stretch of TV cache hits otherwise never yields
                try:
                    result = await probe(title)
                except Exception as exc:
                    log.warning("Availability check failed (%s)", type(exc).__name__)
                    self.failed += 1
                    continue
                if result is None:
                    self.skipped += 1
                    continue
                update, ok = result
                pending[str(title[id_key])] = update
                if ok:
                    self.checked += 1
                else:
                    self.failed += 1
                if len(pending) == 25:
                    batch, pending = pending, {}
                    await asyncio.to_thread(save, batch)
        finally:
            if pending:
                await asyncio.to_thread(save, pending)


class Runner:
    def __init__(self, coord: JobCoordinator, library: str):
        self.coord = coord
        self.path = coord.data_path(f"{library}_recheck.json")
        self.task: asyncio.Task | None = None
        self.current: Run | None = None
        self.last: dict | None = None
        self._lock = asyncio.Lock()

    async def status(self) -> dict:
        if self.last is None:
            saved = await asyncio.to_thread(read_json, self.path, {})
            if self.last is None:
                self.last = saved if isinstance(saved, dict) and type(saved.get("finished_at")) in (int, float) else {}
        return {"running": asdict(self.current) if self.current else None, "last": self.last or None}

    async def start(
        self, policy: Policy, work: Callable[[Policy, Run], Awaitable[None]], *, mode: str | None = None
    ) -> bool:
        if mode is None and not policy.days:
            return False
        async with self._lock:
            await self.status()
            if self.current:
                return False
            now = self.coord.now().timestamp()
            if mode is None and self.last:
                unavailable = self.last.get("aborted") or (self.last.get("error") and not self.last.get("total"))
                delay = 3600 if unavailable else policy.ttl.total_seconds()
                if now < self.last.get("finished_at", 0) + delay:
                    return False
            if mode is not None:
                policy = replace(policy, mode=mode)
            self.current = Run(policy.mode, now)
            self.task = asyncio.create_task(self._run(policy, self.current, work))
            return True

    async def _run(self, policy: Policy, run: Run, work: Callable[[Policy, Run], Awaitable[None]]) -> None:
        try:
            try:
                await work(policy, run)
            except Exception as exc:
                log.warning("Library availability recheck failed (%s)", type(exc).__name__)
                run.aborted = True
                run.error = "Recheck failed. Check the library connection, services and storage."
            run.finished_at = self.coord.now().timestamp()
            self.last = asdict(run)
            try:
                await asyncio.to_thread(write_atomic, self.path, json.dumps(self.last))
            except OSError:
                self.last["error"] = "Could not save the recheck result."
        finally:
            self.current = None

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.current = None
