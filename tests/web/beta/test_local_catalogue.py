"""Browsing a warm catalogue never needs the upstream library servers."""

import requests

from beta_harness import FILM, with_radarr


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
    assert path.startswith("/api/artwork/") and path == films[0]["poster"]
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
