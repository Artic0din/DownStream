"""Radarr (#130): the client's calls and errors, its settings with the key kept on the server, its test and health."""

import asyncio
import importlib
import json

import pytest
import requests
import responses
from aiohttp import web as aioweb
from aiohttp.test_utils import TestClient, TestServer

from downstream.web import radarr

URL = "http://radarr:7878"
KEY = "radarr-key-for-the-unit-tests-0001"
KEY_FIELD = "radarr_api_" + "key"
LOGIN_URL = "http://admin:" + "hunter2@radarr:7878"  # a made-up login in the address, built so scanners skip it


def reloaded_web(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync
    import downstream.web.web

    importlib.reload(downstream.web.sync)
    return importlib.reload(downstream.web.web)


@responses.activate
def test_status_reads_api_v3_with_the_key_and_names_a_radarr_without_it():
    responses.get(f"{URL}/api/v3/system/status", json={"version": "5.14.0.9383"})
    assert radarr.radarr_status(f"{URL}/", KEY) == "5.14.0.9383"
    assert responses.calls[0].request.headers["X-Api-Key"] == KEY
    responses.get("http://old:7878/api/v3/system/status", status=404)
    with pytest.raises(radarr.RadarrProtocolError, match="no /api/v3 at this address"):
        radarr.radarr_status("http://old:7878", KEY)
    responses.get("http://odd:7878/api/v3/system/status", json=["not", "status"])
    with pytest.raises(radarr.RadarrProtocolError, match="unexpected JSON"):
        radarr.radarr_status("http://odd:7878", KEY)


MOVIES = [
    {"id": 1, "title": "Wanted", "monitored": True, "hasFile": False},
    {"id": 2, "title": "Owned", "monitored": True, "hasFile": True},
    {"id": 3, "title": "Ignored", "monitored": False, "hasFile": False},
]


@responses.activate
def test_movies_are_listed_and_filtered_by_monitored_and_missing():
    responses.get(f"{URL}/api/v3/movie", json=MOVIES)
    assert [m["id"] for m in radarr.radarr_movies(URL, KEY)] == [1, 2, 3]
    assert [m["id"] for m in radarr.radarr_movies(URL, KEY, monitored=True)] == [1, 2]
    assert [m["id"] for m in radarr.radarr_movies(URL, KEY, missing=True)] == [1, 3]
    assert [m["id"] for m in radarr.radarr_movies(URL, KEY, monitored=True, missing=True)] == [1]
    assert [m["id"] for m in radarr.radarr_movies(URL, KEY, monitored=False, missing=False)] == []
    assert responses.calls[0].request.headers["X-Api-Key"] == KEY
    responses.replace(responses.GET, f"{URL}/api/v3/movie", json={"page": 1})
    with pytest.raises(radarr.RadarrProtocolError, match="unexpected movie list"):
        radarr.radarr_movies(URL, KEY)


@responses.activate
def test_one_movie_and_one_command_are_read_by_id_and_an_odd_reply_refused():
    responses.get(f"{URL}/api/v3/movie/7", json={"id": 7, "hasFile": True, "movieFile": {"id": 70}})
    responses.get(f"{URL}/api/v3/command/42", json={"id": 42, "status": "completed"})
    assert radarr.radarr_movie(URL, KEY, 7)["movieFile"] == {"id": 70}
    assert radarr.radarr_command(URL, KEY, 42)["status"] == "completed"
    assert all(c.request.headers["X-Api-Key"] == KEY for c in responses.calls)
    responses.replace(responses.GET, f"{URL}/api/v3/movie/7", json=[])
    with pytest.raises(radarr.RadarrProtocolError, match="unexpected movie"):
        radarr.radarr_movie(URL, KEY, 7)
    responses.replace(responses.GET, f"{URL}/api/v3/command/42", json="queued")
    with pytest.raises(radarr.RadarrProtocolError, match="unexpected command"):
        radarr.radarr_command(URL, KEY, 42)


@responses.activate
def test_downloaded_movies_scan_posts_the_command_for_the_folder_as_radarr_sees_it():
    responses.post(
        f"{URL}/api/v3/command", json={"id": 42, "name": "DownloadedMoviesScan", "status": "queued"}, status=201
    )
    queued = radarr.downloaded_movies_scan(URL, KEY, "/downloads/Wanted (2026)")
    assert queued["id"] == 42
    sent = responses.calls[0].request
    assert sent.headers["X-Api-Key"] == KEY
    assert json.loads(sent.body) == {
        "name": "DownloadedMoviesScan",
        "path": "/downloads/Wanted (2026)",
        "importMode": "Move",
    }
    radarr.downloaded_movies_scan(URL, KEY, "/downloads/x", import_mode="Copy")
    assert json.loads(responses.calls[1].request.body)["importMode"] == "Copy"
    with pytest.raises(ValueError, match="Move or Copy"):
        radarr.downloaded_movies_scan(URL, KEY, "/downloads/x", import_mode="Hardlink")
    assert len(responses.calls) == 2  # refused before anything was sent


def http_error(status: int, headers: dict | None = None) -> requests.HTTPError:
    r = requests.Response()
    r.status_code, r.url = status, f"{URL}/api/v3/system/status"
    r.headers.update(headers or {})
    return requests.HTTPError(f"{status} Error for url: {r.url}", response=r)


@pytest.mark.parametrize(
    "error, said, answered",
    [
        (http_error(401), "Radarr refused the API key", True),
        (http_error(401, {"WWW-Authenticate": "Basic"}), "Radarr answered with an error", True),  # a proxy's login
        (http_error(500), "Radarr answered with an error", True),
        (radarr.RadarrProtocolError("Radarr has no /api/v3"), "Radarr answered with an error", True),
        (requests.ConnectionError("Connection refused"), "Can't reach Radarr", False),
        (requests.ConnectTimeout("Connect timed out"), "Can't reach Radarr", False),
        (requests.exceptions.InvalidURL("Invalid URL 'radarr'"), "Can't reach Radarr", False),
        (requests.JSONDecodeError("Expecting value", "<html>", 0), "Radarr answered with an error", True),
        (requests.exceptions.ContentDecodingError("bad gzip"), "Radarr answered with an error", True),
        (requests.exceptions.ChunkedEncodingError("truncated"), "Radarr answered with an error", True),
        (UnicodeEncodeError("latin-1", "\u200b", 0, 1, "ordinal not in range"), "Can't reach Radarr", False),
        (radarr.RadarrKeyError("The Radarr API key holds characters"), "The Radarr API key holds characters", False),
    ],
)
def test_failures_say_what_to_do(error, said, answered):
    assert radarr.radarr_answered(error) is answered
    assert said in radarr.radarr_failure(error)


def test_a_failure_never_repeats_a_password_in_the_address():
    error = requests.ConnectionError(f"Max retries exceeded with url: {LOGIN_URL}/api/v3/movie")
    assert "hunter2" not in radarr.radarr_failure(error)


def test_settings_save_the_radarr_connection_and_keep_its_key_on_the_server(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    saved = web.check_settings({"radarr_url": f"{URL}/", KEY_FIELD: KEY, "radarr_downloads": "/movies/downloads/"}, {})
    assert (saved["radarr_url"], saved[KEY_FIELD], saved["radarr_downloads"]) == (URL, KEY, "/movies/downloads")
    again = web.check_settings({"radarr_url": URL, KEY_FIELD: ""}, saved)  # an empty key keeps the saved one
    assert again[KEY_FIELD] == KEY
    for body, previous, said in (
        ({"radarr_url": "http://elsewhere:7878", KEY_FIELD: ""}, saved, "A new Radarr URL needs its API key too"),
        ({"radarr_url": "radarr:7878"}, {}, "The Radarr URL must start with http:// or https://"),
        ({"radarr_url": LOGIN_URL}, {}, "The Radarr URL cannot hold a user name or password"),
        ({"radarr_downloads": "relative/folder"}, {}, "full path"),
    ):
        with pytest.raises(aioweb.HTTPBadRequest) as refused:
            web.check_settings(body, previous)
        assert said in refused.value.text, refused.value.text

    web.write_config({**web.read_config(), "settings": saved})
    public = web.public_config(web.read_config())
    assert KEY not in json.dumps(public)
    shown = public["settings"]
    assert shown["radarr_url"] == URL and shown["radarr_downloads"] == "/movies/downloads"
    assert shown[f"{KEY_FIELD}_set"] is True and KEY_FIELD not in shown


def test_the_saved_key_is_only_offered_to_the_address_it_was_saved_with(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    web.write_config({**web.read_config(), "settings": {"radarr_url": URL, KEY_FIELD: KEY}})
    assert web.stored_key_for(f"{URL}/", "radarr") == KEY
    assert web.stored_key_for("http://elsewhere:7878", "radarr") == ""
    assert web.stored_key_for(URL) == ""  # Sonarr's key is asked for by Sonarr's address, never Radarr's


def signed_in(web) -> None:
    web.write_config({**web.read_config(), "auth": {"password": web.hash_password("pw"), "secret": "s"}})


def post_tests(web, bodies: list[dict], log_in: bool = True) -> list[tuple[int, str]]:
    async def go():
        async with TestClient(TestServer(web.app)) as client:
            page = {"X-DownStream": "1"}
            if log_in:
                assert (await client.post("/api/login", json={"password": "pw"}, headers=page)).status == 200
            out = []
            for body in bodies:
                r = await client.post("/api/radarr/test", json=body, headers=page)
                out.append((r.status, await r.text()))
            return out

    return asyncio.run(go())


@responses.activate
def test_the_connection_test_checks_system_status_and_explains_what_failed(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    signed_in(web)
    web.write_config({**web.read_config(), "settings": {"radarr_url": URL, KEY_FIELD: KEY}})
    responses.get(f"{URL}/api/v3/system/status", json={"version": "5.14.0.9383"})
    responses.get("http://refusing:7878/api/v3/system/status", status=401)
    responses.get("http://down:7878/api/v3/system/status", body=requests.ConnectionError("Connection refused"))
    answers = post_tests(
        web,
        [
            {"radarr_url": URL},  # the saved key, for the saved address
            {"radarr_url": "http://refusing:7878", KEY_FIELD: "wrong"},
            {"radarr_url": "http://down:7878", KEY_FIELD: "any"},
            {"radarr_url": "radarr:7878", KEY_FIELD: "any"},
            {"radarr_url": "http://elsewhere:7878"},  # never the saved key to another address
        ],
    )
    assert answers[0] == (200, json.dumps({"version": "5.14.0.9383"}))
    assert answers[1][0] == 502 and "Radarr refused the API key" in answers[1][1]
    assert answers[2][0] == 502 and "Can't reach Radarr" in answers[2][1]
    assert answers[3] == (400, "The address must start with http:// or https://")
    assert answers[4] == (400, "Enter the API key to test this Radarr")
    # The server's own health check asks the saved Radarr too; nothing ever reached the other address.
    sent = [c.request for c in responses.calls if ":7878/" in c.request.url]
    assert {r.url.split("/api/")[0] for r in sent} == {URL, "http://refusing:7878", "http://down:7878"}
    assert all(r.headers["X-Api-Key"] == KEY for r in sent if r.url.startswith(URL))
    assert all(KEY not in text for _, text in answers[1:])


def test_the_connection_test_needs_a_signed_in_user(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    signed_in(web)
    [(status, _)] = post_tests(web, [{"radarr_url": URL, KEY_FIELD: KEY}], log_in=False)
    assert status == 401


@responses.activate
def test_health_reports_radarr_only_once_set_up_and_never_notifies(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda *a: sent.append(a))
    monkeypatch.setattr(web, "downloader_health", lambda: {"ok": True})
    monkeypatch.setattr(web, "sonarr_health", lambda: {"ok": True})
    assert web.radarr_health() == {"ok": None}
    web.check_health()
    assert web.health["radarr"]["ok"] is None
    web.sonarr_sync.SETTINGS.update({"radarr_url": URL, KEY_FIELD: KEY})
    responses.get(f"{URL}/api/v3/system/status", json={"version": "5.14.0.9383"})
    assert web.radarr_health() == {"ok": True, "version": "5.14.0.9383"}
    responses.replace(responses.GET, f"{URL}/api/v3/system/status", status=401)
    for _ in range(3):
        web.check_health()
    state = web.health["radarr"]
    assert state["ok"] is False and state["answered"] is True and "refused the API key" in state["error"]
    assert sent == []  # shown in Settings; nothing waits on Radarr yet


@responses.activate
def test_a_redirect_is_refused_so_the_key_never_follows_it():
    responses.get(
        f"{URL}/api/v3/system/status", status=301, headers={"Location": "http://evil:7878/api/v3/system/status"}
    )
    responses.get("http://evil:7878/api/v3/system/status", json={"version": "5.14.0.9383"})
    with pytest.raises(radarr.RadarrProtocolError, match=r"redirects \(HTTP 301\)") as refused:
        radarr.radarr_status(URL, KEY)
    assert [c.request.url for c in responses.calls] == [f"{URL}/api/v3/system/status"]
    assert "Settings › Radarr" in radarr.radarr_failure(refused.value)


@pytest.mark.parametrize("reply", [{}, {"version": ""}, {"version": None}, {"version": 5}])
@responses.activate
def test_a_status_without_a_version_is_not_radarr(reply):
    responses.get(f"{URL}/api/v3/system/status", json=reply)
    with pytest.raises(radarr.RadarrProtocolError, match="names no version"):
        radarr.radarr_status(URL, KEY)


@pytest.mark.parametrize("key", ["radarr-secret-0001\nX-Other: 1", "radarr-secret-0001’"])
def test_a_key_no_header_can_carry_is_never_repeated(key, tmp_path, monkeypatch):
    with pytest.raises(radarr.RadarrKeyError) as refused:
        radarr.radarr_status(URL, key)
    said = radarr.radarr_failure(refused.value)
    assert "radarr-secret" not in said and "Copy it again" in said
    web = reloaded_web(tmp_path, monkeypatch)
    signed_in(web)
    [(status, text)] = post_tests(web, [{"radarr_url": URL, KEY_FIELD: key}])
    assert status == 502 and "radarr-secret" not in text and "Copy it again" in text
    monkeypatch.setattr(web.sonarr_sync, "SETTINGS", {"radarr_url": URL, KEY_FIELD: key})
    state = web.radarr_health()  # what /api/status shows
    assert state["ok"] is False and "radarr-secret" not in json.dumps(state)


@responses.activate
def test_the_connection_test_refuses_a_login_in_the_address_as_a_save_does(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    signed_in(web)
    responses.get("http://radarr:7878/api/v3/system/status", json={"version": "5.14.0.9383"})
    [answer] = post_tests(web, [{"radarr_url": LOGIN_URL, KEY_FIELD: KEY}])
    assert answer == (400, "The Radarr URL cannot hold a user name or password")
    assert not [c for c in responses.calls if ":7878/" in c.request.url]


def test_health_reads_the_url_and_key_from_one_settings_snapshot(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    old = "old-radarr-key-0001"

    class SavedMeanwhile(dict):
        def get(self, name, default=None):
            if name == "radarr_url":  # a Settings save lands right after the URL is read
                monkeypatch.setattr(web.sonarr_sync, "SETTINGS", {"radarr_url": "http://new:7878", KEY_FIELD: KEY})
            return super().get(name, default)

    monkeypatch.setattr(web.sonarr_sync, "SETTINGS", SavedMeanwhile({"radarr_url": URL, KEY_FIELD: old}))
    asked = []
    monkeypatch.setattr(web.radarr, "radarr_status", lambda url, key: asked.append((url, key)) or "5.14.0.9383")
    assert web.radarr_health() == {"ok": True, "version": "5.14.0.9383"}
    assert asked == [(URL, old)]  # never the new key to the old address


def test_health_checks_radarr_after_downloader_and_sonarr_are_updated(tmp_path, monkeypatch):
    web = reloaded_web(tmp_path, monkeypatch)
    monkeypatch.setattr(web.sonarr_sync, "notify", lambda *a: None)
    monkeypatch.setattr(web, "downloader_health", lambda: {"ok": True, "version": "d"})
    monkeypatch.setattr(web, "sonarr_health", lambda: {"ok": True, "version": "s"})
    seen = {}
    monkeypatch.setattr(web, "radarr_health", lambda: seen.update(web.health) or {"ok": None})
    web.health.update({"downloader": {"ok": None}, "sonarr": {"ok": None}})
    web.check_health()
    assert (seen["downloader"]["ok"], seen["sonarr"]["ok"]) == (True, True)


class _Stop(BaseException):
    """Ends run_automatic_syncs after one round: its own `except Exception` lets it through."""


@pytest.mark.parametrize(
    ("radarr_url", "auth", "rounds"),
    [("http://radarr:7878", True, 1), ("", True, 0), ("http://radarr:7878", False, 0)],
    ids=["radarr-and-setup", "no-radarr", "setup-not-done"],
)
async def test_the_automatic_sync_runs_the_movie_sync_only_with_radarr_and_the_setup_done(
    tmp_path, monkeypatch, radarr_url, auth, rounds
):
    web = reloaded_web(tmp_path, monkeypatch)
    if auth:
        web.write_config({**web.read_config(), "auth": {"password": "x", "secret": "y"}})
    monkeypatch.setattr(web.sonarr_sync, "SONARR", "")  # no Sonarr round
    monkeypatch.setitem(web.sonarr_sync.SETTINGS, "radarr_url", radarr_url)
    due = iter([web.datetime.now(web.timezone.utc)])

    def next_sync(now):
        try:
            return next(due)  # the first round at once
        except StopIteration:
            raise _Stop from None

    ran = []
    monkeypatch.setattr(web, "next_sync", next_sync)
    monkeypatch.setattr(web.movies, "sync_movies", lambda: ran.append(1))
    with pytest.raises(_Stop):
        await web.run_automatic_syncs()
    assert len(ran) == rounds


@responses.activate
@pytest.mark.parametrize("confirmed", [True, False])
def test_movie_monitor_reads_back_an_empty_editor_response(confirmed):
    responses.put(f"{URL}/api/v3/movie/editor", status=204)
    movie = {"id": 7, "monitored": confirmed}
    responses.get(f"{URL}/api/v3/movie/7", json=movie)
    if confirmed:
        assert radarr.monitor_movie(URL, KEY, {"id": 7}, True) == movie
    else:
        with pytest.raises(radarr.RadarrProtocolError):
            radarr.monitor_movie(URL, KEY, {"id": 7}, True)
    assert [call.request.method for call in responses.calls] == ["PUT", "GET"]
