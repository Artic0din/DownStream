"""Mirror known catalogue images into an authenticated, bounded local file cache."""

import asyncio
import hashlib
import re
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .files import write_atomic

MAX_IMAGE = 8 * 1024 * 1024
MAX_BYTES = 2 * 1024**3
HOSTS = {"image.tmdb.org", "artworks.thetvdb.com", "www.thetvdb.com", "thetvdb.com", "assets.fanart.tv"}
PREFIX = "/artwork/"


def local_url(url, sources):
    if not isinstance(url, str):
        return None
    if re.fullmatch(r"/services/[A-Za-z0-9_-]+\.png(?:\?[^#]*)?", url):
        return url
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc not in HOSTS or parsed.query or parsed.fragment:
        return None
    if parsed.netloc == "image.tmdb.org":
        url = url.replace("/t/p/original/", "/t/p/w780/", 1)
    key = hashlib.sha256(url.encode()).hexdigest()
    sources[key] = url
    return PREFIX + key


def media_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def download(session, url):
    async with session.get(url, allow_redirects=False) as response:
        if response.status != 200 or (response.content_length or 0) > MAX_IMAGE:
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > MAX_IMAGE:
                return None
        return bytes(data) if media_type(data) else None


class Artwork:
    def __init__(self, root: Path):
        self.root = root
        self.publication_lock = asyncio.Lock()
        self.pending = OrderedDict()
        self.ready = asyncio.Event()
        self.waiters = {}
        self.sources = {}
        self.files = {}
        self.size = 0

    def scan(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in self.root.iterdir():
            if re.fullmatch("[0-9a-f]{64}", path.name) and path.is_file() and not path.is_symlink():
                self.files[path.name] = path.stat().st_size
        self.size = sum(self.files.values())

    def publish(self, shelf, sources):
        self.sources[shelf] = sources
        for key, url in sources.items():
            if key not in self.files and key not in self.waiters:
                self.pending[key] = url
                self.waiters[key] = asyncio.Event()
        self.ready.set()

    async def worker(self, session):
        while True:
            await self.ready.wait()
            if not self.pending:
                self.ready.clear()
                continue
            key, url = self.pending.popitem(last=False)
            try:
                if not any(key in entries for entries in self.sources.values()):
                    continue
                if self.size >= MAX_BYTES or local_url(url, {}) != PREFIX + key:
                    continue
                data = await download(session, url)
                if data and self.size + len(data) <= MAX_BYTES:
                    self.size += len(data)
                    try:
                        await asyncio.to_thread(write_atomic, self.root / key, data)
                    except OSError:
                        self.size -= len(data)
                        raise
                    self.files[key] = len(data)
            except (aiohttp.ClientError, OSError, TimeoutError):
                pass
            finally:
                self.waiters.pop(key).set()

    async def prune(self):
        for key in list(self.files):
            async with self.publication_lock:
                if not any(key in entries for entries in self.sources.values()):
                    await asyncio.to_thread((self.root / key).unlink, missing_ok=True)
                    self.size -= self.files.pop(key, 0)

    async def serve(self, key):
        if not re.fullmatch("[0-9a-f]{64}", key) or not any(key in entries for entries in self.sources.values()):
            raise web.HTTPNotFound()
        if key in self.pending:
            self.pending.move_to_end(key, last=False)
        if event := self.waiters.get(key):
            try:
                await asyncio.wait_for(event.wait(), 8)
            except TimeoutError:
                raise web.HTTPServiceUnavailable() from None
        if key not in self.files or not any(key in entries for entries in self.sources.values()):
            raise web.HTTPNotFound()
        try:
            data = await asyncio.to_thread((self.root / key).read_bytes)
        except FileNotFoundError:
            self.size -= self.files.pop(key, 0)
            raise web.HTTPNotFound() from None
        kind = media_type(data)
        if not kind:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type=kind, headers={"Cache-Control": "private, max-age=86400"})


CACHE = web.AppKey("artwork", Artwork)


async def serve(request):
    return await request.app[CACHE].serve(request.match_info["key"])


async def lifecycle(coord, app):
    cache = Artwork(coord.data_path("artwork"))
    await asyncio.to_thread(cache.scan)
    app[CACHE] = cache
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=7), cookie_jar=aiohttp.DummyCookieJar()
    ) as session:
        workers = [asyncio.create_task(cache.worker(session)) for _ in range(4)]
        try:
            yield
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
