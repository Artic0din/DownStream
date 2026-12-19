"""Connection-scoped snapshots for browsing. Mutations still use the live clients."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable

from aiohttp import web

from .artwork import Artwork
from .state_db import StateDB

LOG = logging.getLogger(__name__)
STARTUP_DELAY = 5
SYNC_SECONDS = 60


def fingerprint(connections) -> str:
    return hashlib.sha256(json.dumps(connections, sort_keys=True).encode()).hexdigest()


class Shelf:
    def __init__(
        self,
        db: StateDB,
        name: str,
        source: Callable[[], str],
        fetch: Callable[[], dict],
        artwork: Artwork,
        marker: Callable[[], int] | None = None,
    ):
        self.db = db
        self.name = name
        self.source = source
        self.fetch = fetch
        self.artwork = artwork
        self.marker = marker
        self.observed = marker() if marker else 0
        # One behind until this process has read the library: the saved one may miss an import that ended as the last
        # process stopped, and a page that was answered from it must be told of the first read (#268).
        self.published = self.observed - 1 if marker else 0
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self._pending_save = False
        self.current = None
        self.on_refresh: Callable[[dict], None] | None = None

    async def _publish(self, snapshot):
        async with self.artwork.publication_lock:
            if snapshot and snapshot["source"] != self.source():
                raise web.HTTPServiceUnavailable(text="Library connection changed. Reload the page.")
            self.current = snapshot
            self.artwork.publish(self.name, snapshot["data"]["art"] if snapshot else {})

    def _notify_refresh(self, data):
        if self.on_refresh:
            try:
                self.on_refresh(data)
            except Exception as exc:
                # A secondary cache can retry on the next sync without blocking browsing.
                LOG.warning("Could not notify %s catalogue subscriber (%s)", self.name, type(exc).__name__)

    async def read(self, *, refresh: bool = False, cached_only: bool = False) -> dict | None:
        source = self.source()
        if not source:
            await self._publish(None)
            return None
        if self.current and self.current["source"] != source:
            await self._publish(None)
        if self.current and not refresh:
            return self.current["data"]
        if cached_only and self.lock.locked():
            return None
        async with self.lock:
            if self.source() != source:
                raise web.HTTPServiceUnavailable(text="Library connection changed. Reload the page.")
            if not self.current:
                saved = await asyncio.to_thread(self.db.get_cache_entry, "catalogue.v1", self.name)
                if saved and saved["source"] == source and self.source() == source:
                    await self._publish(saved)
                    self._notify_refresh(saved["data"])
            if self.current and not refresh:
                return self.current["data"]
            if cached_only:
                return None
            marker = self.marker() if self.marker else 0
            data = await asyncio.to_thread(self.fetch)
            if self.source() != source:
                raise web.HTTPServiceUnavailable(text="Library connection changed. Reload the page.")
            if data.pop("schedule_failed", False) and self.current:
                overrides = self.current["data"].get("schedule", {})
                data["schedule"] = overrides
                for row in data["series"]:
                    if str(row["tvdbId"]) in overrides:
                        row["nextAiring"] = overrides[str(row["tvdbId"])]
            record = {"source": source, "data": data}
            if record != self.current or self._pending_save:
                await asyncio.to_thread(self.db.set_cache_entry, "catalogue.v1", self.name, record)
                self._pending_save = False
            if self.source() != source:
                raise web.HTTPServiceUnavailable(text="Library connection changed. Reload the page.")
            initial = self.current is None
            await self._publish(record)
            self.published = marker
            self._notify_refresh(data)
            if initial and self.marker and self.marker() != marker:
                self.wake.set()
            return data

    async def set_monitored(self, source, identity, monitored):
        async with self.lock:
            if source != self.source():
                raise web.HTTPConflict(text="Library connection changed. Reload the page.")
            if not self.current or self.current["source"] != source:
                self.wake.set()
                return
            key = "movies" if self.name == "movies" else "series"
            data = self.current["data"]
            rows = [{**row, "monitored": monitored} if row["id"] == identity else row for row in data[key]]
            record = {"source": source, "data": {**data, key: rows}}
            try:
                await asyncio.to_thread(self.db.set_cache_entry, "catalogue.v1", self.name, record)
                self._pending_save = False
            except OSError as exc:
                LOG.warning("Could not persist %s monitoring change (%s)", self.name, type(exc).__name__)
                self._pending_save = True
                self.wake.set()
            await self._publish(record)

    def import_marker(self):
        if not self.marker:
            return 0
        latest = self.marker()
        if not self.current and not self.lock.locked() and not self.source():
            return latest
        if latest != self.observed:
            self.wake.set()
        return self.published

    async def sync(self):
        delay = STARTUP_DELAY
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                pass
            self.wake.clear()
            before, self.observed = self.observed, self.marker() if self.marker else 0
            try:
                await self.read(refresh=True)
                if self.name == "tv" and len(self.artwork.sources) == 2:
                    await self.artwork.prune()
            except Exception as exc:
                # A live reader can retry the unpublished import on its next tick.
                self.observed = max(before, self.published)
                LOG.warning(
                    "Could not sync %s catalogue (%s), keeping previous snapshot", self.name, type(exc).__name__
                )
            delay = SYNC_SECONDS


SHELVES = web.AppKey("catalogue", dict)
