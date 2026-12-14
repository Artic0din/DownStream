"""A film's TMDB and IMDb ids across the REST API: what tells it from a remake of the same title (#131)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from langcodes import Language

from downstream.downloader.core.api import handlers
from downstream.downloader.core.api.handlers import list_titles_handler, search_handler
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.remote_service import RemoteService
from downstream.downloader.core.search_result import SearchResult
from downstream.downloader.core.titles.episode import Episode
from downstream.downloader.core.titles.movie import Movie
from downstream.downloader.core.wire import build_title, serialize_title

pytestmark = pytest.mark.unit


class _FakeSvc:
    pass


class _FakeService:
    def __init__(self, results: list[SearchResult] | None = None, titles: list[Any] | None = None) -> None:
        self._results, self._titles = results or [], titles or []
        self.cache = Cacher("FAKE")

    def search(self) -> list[SearchResult]:
        return self._results

    def get_titles(self) -> list[Any]:
        return self._titles


def _stub(monkeypatch: pytest.MonkeyPatch, service: Any) -> None:
    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: "FAKE")
    monkeypatch.setattr(handlers, "launch_served", lambda *a, **kw: handlers.Launched(service, None, None))


def _matrix(data: Any) -> Movie:
    return Movie(
        id_="movie-0603", service=_FakeSvc, name="The Matrix", year=1999, language=Language.get("en"), data=data
    )


async def test_a_search_result_carries_the_films_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    sr = SearchResult(id_="m1", title="The Matrix", tmdb_id=603, imdb_id="tt0133093")
    assert sr.to_dict() == {
        "id": "m1",
        "title": "The Matrix",
        "description": None,
        "label": None,
        "url": None,
        "tmdb_id": "603",
        "imdb_id": "tt0133093",
    }
    _stub(monkeypatch, _FakeService(results=[sr, SearchResult(id_="m2", title="Other")]))
    body = json.loads((await search_handler({"service": "FAKE", "query": "matrix"})).body)
    assert body["results"][0]["tmdb_id"] == "603" and body["results"][0]["imdb_id"] == "tt0133093"
    assert "tmdb_id" not in body["results"][1] and "imdb_id" not in body["results"][1]


@pytest.mark.parametrize("bad", [{"tmdb_id": True}, {"tmdb_id": 6.03}, {"imdb_id": 133093}])
def test_a_search_result_refuses_ids_of_another_kind(bad: dict[str, Any]) -> None:
    with pytest.raises(TypeError, match="Expected (tmdb|imdb)_id"):
        SearchResult(id_="m1", title="The Matrix", **bad)


async def test_a_listed_film_carries_the_ids_its_service_put_in_its_data(monkeypatch: pytest.MonkeyPatch) -> None:
    film = _matrix({"tmdb_id": 603, "imdb_id": "tt0133093", "other": "kept out"})
    serialized = serialize_title(film, None)
    assert (serialized["tmdb_id"], serialized["imdb_id"]) == ("603", "tt0133093")
    _stub(monkeypatch, _FakeService(titles=[film]))
    body = json.loads((await list_titles_handler({"service": "FAKE", "title_id": "x"})).body)
    assert body["titles"][0]["tmdb_id"] == "603" and body["titles"][0]["imdb_id"] == "tt0133093"
    # a relay peer's film, rebuilt and listed again, keeps them
    rebuilt = build_title(serialized, "FAKE", "fallback-id")
    assert serialize_title(rebuilt, None)["tmdb_id"] == "603"


@pytest.mark.parametrize("data", [None, {}, {"tmdb_id": None}, {"tmdb_id": ""}, {"tmdb_id": True}, {"imdb_id": []}])
def test_a_film_without_valid_ids_lists_none(data: Any) -> None:
    serialized = serialize_title(_matrix(data), None)
    assert "tmdb_id" not in serialized and "imdb_id" not in serialized


def test_an_episode_never_lists_a_films_ids() -> None:
    episode = Episode(
        id_="ep-0001", service=_FakeSvc, title="Show", season=1, number=1, name="Pilot", data={"tmdb_id": 1}
    )
    assert "tmdb_id" not in serialize_title(episode, None)


def test_a_relay_peers_search_forwards_the_ids() -> None:
    class _FakeClient:
        server_url = "https://server.example"
        tunnel: Any = None

        def post(self, endpoint: str, data: dict[str, Any]) -> dict[str, Any]:
            return {"results": [{"id": "m1", "title": "The Matrix", "tmdb_id": "603", "imdb_id": "tt0133093"}]}

    svc = RemoteService.__new__(RemoteService)
    svc.service_tag = "TEST"
    svc.title_id = "query"
    svc.client = _FakeClient()  # type: ignore[assignment]
    svc.ctx = SimpleNamespace(parent=SimpleNamespace(params={}), obj=None)  # type: ignore[assignment]
    svc._server_accounts = {"global": True}
    svc._anonymous_search = True
    svc.save_returned_cache = lambda data, profile=None: None  # type: ignore[method-assign]
    result = next(iter(svc.search())).to_dict()
    assert (result["tmdb_id"], result["imdb_id"]) == ("603", "tt0133093")
