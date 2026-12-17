"""Local Sonarr episode lists for browsing only."""

import asyncio
import logging
import time
from weakref import WeakValueDictionary

from aiohttp import web

from .catalogue import fingerprint

ROWS = "episodes.v1"
INDEX = "episode_versions.v1"
MAX_AGE = 86400
DAILY_BATCH = 10
LOG = logging.getLogger(__name__)


def version(series):
    stats = series.get("statistics") or {}
    return fingerprint(
        [
            series.get("tvdbId"),
            series.get("nextAiring"),
            series.get("monitored"),
            series.get("seasonType"),
            stats.get("totalEpisodeCount"),
            stats.get("episodeCount"),
            stats.get("episodeFileCount"),
            stats.get("sizeOnDisk"),
        ]
    )


class Episodes:
    def __init__(self, db, fetch):
        self.db = db
        self.fetch = fetch
        self.initialized = False
        self.locks = WeakValueDictionary()
        self.library = {}
        self.new = set()
        self.ready = asyncio.Event()

    @staticmethod
    def key(target, series_id):
        return fingerprint([target.connection_key, str(series_id)])

    def publish(self, library):
        if self.initialized:
            self.new.update(library.keys() - self.library.keys())
        self.new.intersection_update(library)
        self.initialized = True
        self.library = library
        self.ready.set()

    def save(self, key, rows, revision):
        with self.db.write() as conn:
            self.db.upsert_cache_entries_in(conn, ROWS, {key: rows})
            self.db.upsert_cache_entries_in(conn, INDEX, {key: [revision, time.time()]})

    async def read(self, target, series_id, *, refresh=False):
        key = self.key(target, series_id)
        if not refresh:
            saved = await asyncio.to_thread(self.db.get_cache_entry, ROWS, key)
            if saved is not None:
                return saved
        async with self.locks.setdefault(key, asyncio.Lock()):
            if not refresh:
                saved = await asyncio.to_thread(self.db.get_cache_entry, ROWS, key)
                if saved is not None:
                    return saved
            revision = self.library[key][2] if key in self.library else None
            rows = await asyncio.to_thread(self.fetch, target, series_id)
            await asyncio.to_thread(self.save, key, rows, revision)
            self.new.discard(key)
            return rows

    async def refresh(self):
        index = await asyncio.to_thread(self.db.get_cache_entries, INDEX)
        due = set(self.new) - index.keys()
        overdue = []
        now = time.time()
        for key, (revision, saved) in index.items():
            if key not in self.library:
                # A secondary Sonarr may be temporarily unavailable.
                if now - saved > 7 * 86400:
                    await asyncio.to_thread(self.db.delete_cache_entry, ROWS, key)
                    await asyncio.to_thread(self.db.delete_cache_entry, INDEX, key)
            elif self.library[key][2] != revision:
                due.add(key)
            elif now - saved >= MAX_AGE:
                overdue.append((saved, key))
        # Give additions priority over routine corrections after a long downtime.
        for key in [*due, *(key for _, key in sorted(overdue)[:DAILY_BATCH])]:
            if key in self.library:
                target, series_id, _ = self.library[key]
                try:
                    await self.read(target, series_id, refresh=key in index)
                except Exception as exc:
                    LOG.warning("Keeping cached episodes after %s", type(exc).__name__)

    async def sync(self):
        while True:
            await self.ready.wait()
            self.ready.clear()
            try:
                await self.refresh()
            except Exception as exc:
                LOG.warning("Could not refresh episode index (%s)", type(exc).__name__)


CACHE = web.AppKey("episode_cache", Episodes)
