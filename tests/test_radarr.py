"""Fixture & GUI persistence tests for Phase 16 (#17): Radarr v3 client, movie scheduler, and import."""

from __future__ import annotations

import http.server
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from downstream.config_store import RadarrConfig
from downstream.queue import JobQueue, MediaIdentity
from downstream.radarr import (
    MissingMovie,
    MovieScheduleRule,
    RadarrClient,
    RadarrError,
    is_movie_eligible,
    schedule_missing_movies,
)
from ui_helpers import assert_gui_edit_persists

RADARR_API_KEY = "radarr-test-key-never-leak-54321"


def _start_fake_radarr(state: dict[str, Any]) -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, code: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.headers.get("X-Api-Key") != RADARR_API_KEY:
                self._send_json(401, {"error": "unauthorized"})
                return
            if self.path == "/api":
                self._send_json(200, {"current": "v3", "deprecated": []})
            elif self.path == "/api/v3/movie":
                self._send_json(200, [{"id": 77, "title": "The Matrix", "year": 1999, "tmdbId": 603}])
            elif self.path == "/api/v3/movie/77":
                self._send_json(200, {"id": 77, "movieFileId": state["movie_file_id"]})
            elif self.path.startswith("/api/v3/wanted/missing"):
                self._send_json(
                    200,
                    {
                        "records": [
                            {
                                "id": 77,
                                "title": "The Matrix",
                                "year": 1999,
                                "tmdbId": 603,
                                "digitalRelease": "2026-04-15T00:00:00Z",
                            }
                        ]
                    },
                )
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.headers.get("X-Api-Key") != RADARR_API_KEY:
                self._send_json(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            state["commands"].append(body)
            if self.path == "/api/v3/command" and body.get("name") == "DownloadedMoviesScan":
                if state.get("fail_import"):
                    self._send_json(201, {"id": 50, "status": "queued"})
                    return
                state["movie_file_id"] = 4401
                self._send_json(201, {"id": 50, "status": "completed"})
                return
            self._send_json(400, {"error": "bad command"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}"


def test_radarr_v3_client_movie_scheduling_import_and_dedupe(tmp_path: Path) -> None:
    state: dict[str, Any] = {"commands": [], "movie_file_id": 0, "fail_import": False}
    server, base_url = _start_fake_radarr(state)
    try:
        cfg = RadarrConfig(
            enabled=True,
            url=base_url,
            api_key_ref="secret://credentials/radarr_api_key",
            local_downloads_root="/downloads",
            remote_downloads_root="/mnt/radarr/downloads",
        )
        client = RadarrClient(cfg, api_key=RADARR_API_KEY)
        assert client.probe_api_version() == "v3"
        assert client.list_movies()[0]["tmdbId"] == 603
        missing_raw = client.get_wanted_missing()
        assert len(missing_raw) == 1

        rule = MovieScheduleRule(
            tmdb_id=603,
            service="STAN",
            provider_title_id="stan-603",
            since="2026-04-01",
            release_time="06:00",
            timezone="Australia/Melbourne",
        )
        movie = MissingMovie(
            movie_id=77,
            title="The Matrix",
            year=1999,
            tmdb_id=603,
            release_date="2026-04-15",
        )
        assert is_movie_eligible(movie, rule, now=datetime(2026, 4, 14, 19, 59, 59, tzinfo=UTC)) is False
        assert is_movie_eligible(movie, rule, now=datetime(2026, 4, 14, 20, 0, 0, tzinfo=UTC)) is True

        queue = JobQueue(tmp_path / "jobs.db")
        r1 = schedule_missing_movies(
            [movie], {603: rule}, queue, now=datetime(2026, 4, 14, 20, 0, 0, tzinfo=UTC)
        )
        r2 = schedule_missing_movies(
            [movie], {603: rule}, queue, now=datetime(2026, 4, 14, 20, 0, 0, tzinfo=UTC)
        )
        assert len(r1) == 1 and r1[0].created is True and r2[0].created is False

        imp = client.import_completed_job(
            queue,
            r1[0].job.job_id,
            movie_id=77,
            local_path="/downloads/The Matrix (1999).mkv",
        )
        assert imp.before_file_id == 0 and imp.after_file_id == 4401
        assert imp.mapped_path == "/mnt/radarr/downloads/The Matrix (1999).mkv"
        assert state["commands"][0]["name"] == "DownloadedMoviesScan"

        # *arr-owned movie job refuses direct Radarr import
        arr_job = queue.enqueue(
            identity=MediaIdentity.for_movie(title="Inception", year=2010, tmdb_id=27205),
            service="NF",
            provider_title_id="nf-1",
            request_origin="arr",
        ).job
        with pytest.raises(RadarrError) as own_err:
            client.import_completed_job(queue, arr_job.job_id, movie_id=77, local_path="/downloads/i.mkv")
        assert own_err.value.code == "wrong_import_owner"

        # Failed import never leaks API key
        state["fail_import"] = True
        fail_job = queue.enqueue(
            identity=MediaIdentity.for_movie(title="Tenet", year=2020, tmdb_id=577922),
            service="STAN",
            provider_title_id="s-2",
            request_origin="scheduler",
        ).job
        with pytest.raises(RadarrError) as imp_err:
            client.import_completed_job(queue, fail_job.job_id, movie_id=77, local_path="/downloads/t.mkv")
        assert imp_err.value.code == "import_failed"
        assert RADARR_API_KEY not in str(imp_err.value)
    finally:
        server.shutdown()
        server.server_close()


def test_radarr_settings_edit_in_real_gui_persists_across_reload(tmp_path: Path) -> None:
    assert_gui_edit_persists(
        tmp_path,
        field_path="radarr.timeout_seconds",
        new_value="75",
        expected_yaml_substring="timeout_seconds: 75",
    )
