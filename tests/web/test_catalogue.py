import asyncio
import threading

import pytest
from aiohttp import web

from downstream.web import artwork, catalogue
from downstream.web.state_db import StateDB


@pytest.fixture
def db(tmp_path):
    database = StateDB(tmp_path / "state.db")
    yield database
    database.close()


async def test_warm_read_during_refresh_restart_failure_and_removal(db, tmp_path):
    started = threading.Event()
    release = threading.Event()
    calls = []
    art = artwork.Artwork(tmp_path)
    original = {"art": {}, "titles": ["One"]}
    empty = {"art": {}, "titles": []}

    def fetch():
        calls.append(True)
        if len(calls) == 1:
            return original
        started.set()
        assert release.wait(5)
        if len(calls) == 2:
            raise OSError("upstream down")
        return empty

    shelf = catalogue.Shelf(db, "tv", lambda: "one", fetch, art)
    assert await asyncio.gather(shelf.read(), shelf.read()) == [original, original]
    assert len(calls) == 1
    db.close()
    shelf = catalogue.Shelf(db, "tv", lambda: "one", fetch, art)
    assert await shelf.read() == original
    refreshing = asyncio.create_task(shelf.read(refresh=True))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        assert await asyncio.wait_for(shelf.read(), 1) == original
    finally:
        release.set()
    with pytest.raises(OSError):
        await refreshing
    assert await shelf.read() == original
    assert await shelf.read(refresh=True) == empty
    assert await shelf.read() == empty
    assert len(calls) == 3


async def test_repoint_during_fetch_does_not_publish_old_library(db, tmp_path):
    source = ["one"]

    def load():
        old = source[0]
        source[0] = "two"
        return {"art": {}, "titles": [old]}

    shelf = catalogue.Shelf(db, "movies", lambda: source[0], load, artwork.Artwork(tmp_path))
    with pytest.raises(web.HTTPServiceUnavailable):
        await shelf.read()
    assert await shelf.read() == {"art": {}, "titles": ["two"]}
    source[0] = ""
    assert await shelf.read() is None


async def test_artwork_survives_restart_and_reclaims_removed_titles(tmp_path):
    cache = artwork.Artwork(tmp_path)
    sources = {}
    key = artwork.local_url("https://image.tmdb.org/t/p/original/a.jpg", sources).split("/")[-1]
    data = b"\xff\xd8\xfftest"
    (tmp_path / key).write_bytes(data)
    cache.scan()
    cache.publish("tv", sources)
    assert (await cache.serve(key)).body == data
    cache.publish("tv", {})
    await cache.prune()
    assert not (tmp_path / key).exists()
    with pytest.raises(web.HTTPNotFound):
        await cache.serve(key)


@pytest.mark.parametrize(
    "url", ["https://example.com/a.jpg", "http://image.tmdb.org/a", "https://image.tmdb.org/a?key=value"]
)
def test_only_known_public_artwork_is_mirrored(url):
    sources = {}
    assert artwork.local_url(url, sources) is None
    assert not sources


async def test_background_refresh_publishes_changes_without_a_browse(db, tmp_path, monkeypatch):
    monkeypatch.setattr(catalogue, "SYNC_SECONDS", 0.02)
    monkeypatch.setattr(catalogue, "STARTUP_DELAY", 0)
    titles = ["Original"]
    synced = asyncio.Event()
    loop = asyncio.get_running_loop()

    def load():
        loop.call_soon_threadsafe(synced.set)
        return {"art": {}, "titles": list(titles)}

    shelf = catalogue.Shelf(db, "tv", lambda: "one", load, artwork.Artwork(tmp_path))
    task = asyncio.create_task(shelf.sync())
    try:
        await asyncio.wait_for(synced.wait(), 2)
        titles[:] = ["Replacement"]
        synced.clear()
        await asyncio.wait_for(synced.wait(), 2)
        async with shelf.lock:
            assert db.get_cache_entry("catalogue.v1", "tv")["data"]["titles"] == titles
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_download_limits_bytes_and_rejects_redirects_and_non_images(monkeypatch):
    import aiohttp
    from aiohttp.test_utils import TestServer

    monkeypatch.setattr(artwork, "MAX_IMAGE", 64)
    app = web.Application()
    png = b"\x89PNG\r\n\x1a\n" + bytes(12)

    async def content(request):
        match request.match_info["name"]:
            case "redirect":
                raise web.HTTPFound("/png")
            case "large":
                return web.Response(body=png * 4)
            case "html":
                return web.Response(body=b"<html>invalid</html>")
            case _:
                return web.Response(body=png)

    app.router.add_get("/{name}", content)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        assert await artwork.download(session, server.make_url("/png")) == png
        for name in ("redirect", "large", "html"):
            assert await artwork.download(session, server.make_url("/" + name)) is None


async def test_repoint_warm_shelf_discards_previous_library(db, tmp_path):
    source = "one"
    shelf = catalogue.Shelf(
        db, "tv", lambda: source, lambda: {"art": {}, "titles": [source]}, artwork.Artwork(tmp_path)
    )
    assert (await shelf.read())["titles"] == ["one"]
    source = "two"
    assert (await shelf.read())["titles"] == ["two"]


async def test_failed_import_refresh_can_be_signalled_again(db, tmp_path):
    marker = 0
    calls = 0
    failed = asyncio.Event()
    recovered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def fetch():
        nonlocal calls
        calls += 1
        if calls == 2:
            loop.call_soon_threadsafe(failed.set)
            raise OSError
        if calls == 3:
            loop.call_soon_threadsafe(recovered.set)
        return {"art": {}}

    shelf = catalogue.Shelf(db, "movies", lambda: "one", fetch, artwork.Artwork(tmp_path), lambda: marker)
    await shelf.read()
    marker = 1
    assert shelf.import_marker() == 0
    task = asyncio.create_task(shelf.sync())
    try:
        await asyncio.wait_for(failed.wait(), 2)
        async with shelf.lock:
            assert shelf.import_marker() == 0
        await asyncio.wait_for(recovered.wait(), 2)
        async with shelf.lock:
            assert shelf.import_marker() == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
