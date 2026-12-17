"""Browsing a warm catalogue never needs the upstream library servers."""

import requests

from beta_harness import FILM, wait_until, with_radarr


def test_library_survives_upstream_outage(downstream, tmp_path, page, monkeypatch):
    server = downstream(with_radarr(tmp_path), sweep=False)
    server.sonarr.radarr = [FILM]
    server.log_in(page)

    def shelves():
        shows = page.request.get(server.url + "/api/state").json()["series"]
        films = page.request.get(server.url + "/api/movies").json()["movies"]
        assert shows[0]["title"] == "Harbor Lights"
        assert films[0]["title"] == FILM["title"]
        return shows, films

    original = shelves()
    attempts = []

    def offline(*args, **kwargs):
        attempts.append(True)
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(requests.Session, "request", offline)
    server.web.clear_sonarr_series_cache()
    assert shelves() == original
    assert not attempts


def test_catalogue_artwork_is_local_private_and_shared(downstream, tmp_path, page, monkeypatch, playwright):
    server = downstream(with_radarr(tmp_path), sweep=False)
    url = "https://image.tmdb.org/t/p/original/test.jpg"
    images = [{"coverType": "poster", "remoteUrl": url}]
    server.sonarr.radarr = [dict(FILM, images=images)]
    server.sonarr.changed[1] = {"images": images}
    picture = (server.web.HERE / "static/services/ATVP.png").read_bytes()
    loaded = []

    async def fetch(session, source):
        loaded.append(source)
        return picture

    monkeypatch.setattr(server.web.artwork, "download", fetch)
    server.log_in(page)
    shows = page.request.get(server.url + "/api/state").json()["series"]
    films = page.request.get(server.url + "/api/movies").json()["movies"]
    path = shows[0]["poster"]
    assert path.startswith("/artwork/") and path == films[0]["poster"]
    response = page.request.get(server.url + path)
    assert response.ok and response.body() == picture
    assert response.headers["content-type"].startswith("image/png")
    assert page.request.get(server.url + path).body() == picture
    assert loaded == ["https://image.tmdb.org/t/p/w780/test.jpg"]
    anonymous = playwright.request.new_context()
    try:
        assert anonymous.get(server.url + path).status == 401
    finally:
        anonymous.dispose()


def test_series_sync_refreshes_only_changed_episode_lists(downstream, tmp_path, page, monkeypatch):
    import asyncio

    server = downstream(with_radarr(tmp_path), sweep=False)
    server.log_in(page)
    assert page.request.get(server.url + "/api/state").json()["series"]
    calls = []
    original = server.sonarr.answer

    def answer(method, path, params, body):
        if path == "episode" and "seriesId" in params:
            calls.append(int(params["seriesId"]))
        return original(method, path, params, body)

    monkeypatch.setattr(server.sonarr, "answer", answer)

    def episodes(sid):
        return page.request.get(f"{server.url}/api/series/{sid}/episodes").json()

    first = episodes(1)
    second = episodes(2)
    assert first and second and episodes(1) == first
    assert calls == [1, 2]
    server.sonarr.added.append(dict(server.sonarr.episodes(1)[0], id=1099, episodeNumber=99))
    server.web.clear_sonarr_series_cache()
    shelf = server.web.app[server.web.catalogue.SHELVES]["tv"]
    asyncio.run_coroutine_threadsafe(shelf.read(refresh=True), shelf.loop).result(5)
    wait_until(lambda: episodes(1)[-1]["id"] == 1099)
    assert episodes(2) == second
    assert calls == [1, 2, 1]
