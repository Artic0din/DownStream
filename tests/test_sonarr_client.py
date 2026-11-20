"""Fixture & GUI persistence tests for Phase 13 (#14): Sonarr v5 client, path mapping, and import."""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from downstream.config_store import SonarrConfig
from downstream.queue import JobQueue, MediaIdentity
from downstream.sonarr import SonarrClient, SonarrError, map_path_for_sonarr
from ui_helpers import assert_gui_edit_persists

SONARR_API_KEY = "sonarr-test-key-never-leak-98765"


def _start_fake_sonarr(state: dict[str, Any]) -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, code: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.headers.get("X-Api-Key") != SONARR_API_KEY:
                self._send_json(401, {"error": "unauthorized"})
                return
            state["paths"].append(("GET", self.path))
            if self.path == "/api":
                self._send_json(200, {"current": "v5", "deprecated": ["v3"]})
            elif self.path == "/api/v5/settings/naming":
                self._send_json(200, {"renameEpisodes": True})
            elif self.path == "/api/v5/series":
                self._send_json(200, [{"id": 10, "title": "Bluey", "tvdbId": 354308}])
            elif self.path == "/api/v5/episode/501":
                self._send_json(200, {"id": 501, "episodeFileId": state["episode_file_id"]})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.headers.get("X-Api-Key") != SONARR_API_KEY:
                self._send_json(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            state["paths"].append(("POST", self.path))
            state["commands"].append(body)
            if self.path == "/api/v5/command" and body.get("name") == "DownloadedEpisodesScan":
                if state.get("fail_import"):
                    self._send_json(201, {"id": 99, "status": "queued"})
                    return
                state["episode_file_id"] = 9001
                self._send_json(201, {"id": 99, "status": "completed"})
                return
            self._send_json(400, {"error": "bad command"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}"


def test_sonarr_v5_client_path_mapping_completed_import_and_error_redaction(tmp_path: Path) -> None:
    assert (
        map_path_for_sonarr("/downloads/Bluey/ep1.mkv", "/downloads", "/data/downloads")
        == "/data/downloads/Bluey/ep1.mkv"
    )

    state: dict[str, Any] = {"paths": [], "commands": [], "episode_file_id": 0, "fail_import": False}
    server, base_url = _start_fake_sonarr(state)
    try:
        cfg = SonarrConfig(
            enabled=True,
            url=base_url,
            api_key_ref="secret://credentials/sonarr_api_key",
            api_version="v5",
            timeout_seconds=60.0,
            local_downloads_root="/downloads",
            remote_downloads_root="/mnt/sonarr/downloads",
        )
        client = SonarrClient(cfg, api_key=SONARR_API_KEY)
        assert client.probe_api_version() == "v5"
        assert client.get_settings_naming()["renameEpisodes"] is True
        assert client.list_series()[0]["tvdbId"] == 354308

        queue = JobQueue(tmp_path / "jobs.db")
        job = queue.enqueue(
            identity=MediaIdentity.for_episode(title="Bluey", season=1, episode=1, tvdb_id=354308),
            service="AUBC",
            provider_title_id="p1",
            request_origin="scheduler",
        ).job
        queue.advance_checkpoint(job.job_id, state="running", checkpoint_stage="ready_for_import")

        res = client.import_completed_job(
            queue,
            job.job_id,
            episode_id=501,
            local_path="/downloads/Bluey - S01E01.mkv",
        )
        assert res.before_file_id == 0
        assert res.after_file_id == 9001
        assert res.mapped_path == "/mnt/sonarr/downloads/Bluey - S01E01.mkv"
        assert state["commands"][0]["path"] == "/mnt/sonarr/downloads/Bluey - S01E01.mkv"
        stored = queue.get(job.job_id)
        assert stored is not None and stored.imported is True and stored.state == "completed"

        # *arr-owned job refuses downstream direct import (single import owner!)
        arr_job = queue.enqueue(
            identity=MediaIdentity.for_episode(title="Bluey", season=1, episode=2, tvdb_id=354308),
            service="AUBC",
            provider_title_id="p2",
            request_origin="arr",
        ).job
        with pytest.raises(SonarrError) as owner_err:
            client.import_completed_job(queue, arr_job.job_id, episode_id=501, local_path="/downloads/e2.mkv")
        assert owner_err.value.code == "wrong_import_owner"

        # Failed import (file ID did not change) fails visibly and never leaks API key
        state["fail_import"] = True
        fail_job = queue.enqueue(
            identity=MediaIdentity.for_episode(title="Bluey", season=1, episode=3, tvdb_id=354308),
            service="AUBC",
            provider_title_id="p3",
            request_origin="scheduler",
        ).job
        with pytest.raises(SonarrError) as imp_err:
            client.import_completed_job(
                queue, fail_job.job_id, episode_id=501, local_path="/downloads/e3.mkv"
            )
        assert imp_err.value.code == "import_failed"
        assert SONARR_API_KEY not in str(imp_err.value)

        # Bad API key error also never leaks key
        bad_client = SonarrClient(cfg, api_key="wrong-key-secret")
        with pytest.raises(SonarrError) as auth_err:
            bad_client.list_series()
        assert auth_err.value.code == "auth_failed"
        assert "wrong-key-secret" not in str(auth_err.value)
    finally:
        server.shutdown()
        server.server_close()


def test_sonarr_settings_edit_in_real_gui_persists_across_reload(tmp_path: Path) -> None:
    assert_gui_edit_persists(
        tmp_path,
        field_path="sonarr.timeout_seconds",
        new_value="90",
        expected_yaml_substring="timeout_seconds: 90",
    )
