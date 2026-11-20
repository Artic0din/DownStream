"""Fixture & GUI persistence tests for Phase 18 (#19): SABnzbd download-client protocol."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.newznab import ReleaseDescriptor, encode_stub_nzb
from downstream.queue import MediaIdentity
from downstream.settings import RuntimeSettings
from ui_helpers import assert_gui_edit_persists

APP_TOKEN = "sab-test-bearer-token-012345"
ARR_KEY = "sab-test-arr-key-67890"


def test_sabnzbd_addfile_addurl_queue_history_dedupe_and_scope_guards(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    data_dir.mkdir()
    cfg_dir.mkdir()
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(cfg_dir),
        }
    )
    app = create_app(settings)
    client = TestClient(app)
    bearer = {"Authorization": f"Bearer {APP_TOKEN}"}
    arr_hdr = {"X-Api-Key": ARR_KEY}

    # Wrong-scope Bearer rejected on SABnzbd; *arr key rejected on /api/v1/jobs
    assert client.get("/api/v1/arr/sabnzbd?mode=version", headers=bearer).status_code == 403
    assert client.get("/api/v1/jobs", headers=arr_hdr).status_code == 403

    # Version & get_config probes
    ver = client.get(f"/api/v1/arr/sabnzbd?mode=version&apikey={ARR_KEY}")
    assert ver.status_code == 200 and ver.json()["version"] == "4.3.2"
    cfg = client.get("/api/v1/arr/sabnzbd?mode=get_config", headers=arr_hdr).json()["config"]
    assert {c["name"] for c in cfg["categories"]} >= {"tv", "movies"}

    # Episode grab via mode=addfile creates ONE job with import_owner="arr"
    ep_desc = ReleaseDescriptor(
        release_id="rel_ep_1",
        service="AUBC",
        title_id="CH1702Q005S00",
        media_type="episode",
        title="Bluey",
        season=1,
        episode=1,
        tvdb_id=354308,
        quality="1080p",
    )
    ep_nzb = encode_stub_nzb(ep_desc)
    grab = client.post(
        "/api/v1/arr/sabnzbd?mode=addfile&cat=tv",
        headers=arr_hdr,
        content=ep_nzb,
    )
    assert grab.status_code == 200
    nzo_id = grab.json()["nzo_ids"][0]
    job = app.state.job_queue.get(nzo_id)
    assert job is not None and job.import_owner == "arr" and job.request_origin == "arr"

    # Overlapping scheduler request for the same episode converges on the SAME job (no duplicate!)
    sched_dup = app.state.job_queue.enqueue(
        identity=MediaIdentity.for_episode(title="Bluey", season=1, episode=1, tvdb_id=354308),
        service="AUBC",
        provider_title_id="CH1702Q005S00",
        request_origin="scheduler",
    )
    assert sched_dup.created is False and sched_dup.job.job_id == nzo_id

    # Visible in mode=queue while running
    q_resp = client.get("/api/v1/arr/sabnzbd?mode=queue", headers=arr_hdr).json()
    assert len(q_resp["queue"]["slots"]) == 1
    assert q_resp["queue"]["slots"][0]["nzo_id"] == nzo_id

    # Advance to completed -> moves to mode=history with storage path for Sonarr import
    app.state.job_queue.advance_checkpoint(
        nzo_id, state="completed", checkpoint_stage="ready_for_import", output_path="/downloads/Bluey.mkv"
    )
    h_resp = client.get("/api/v1/arr/sabnzbd?mode=history", headers=arr_hdr).json()
    assert len(h_resp["history"]["slots"]) == 1
    slot = h_resp["history"]["slots"][0]
    assert slot["nzo_id"] == nzo_id
    assert slot["status"] == "Completed"
    assert slot["storage"] == "/downloads/Bluey.mkv"

    # Movie grab via mode=addurl from ReleaseCache + dedupe against scheduler
    mv_desc = ReleaseDescriptor(
        release_id="rel_mv_603",
        service="STAN",
        title_id="stan-603",
        media_type="movie",
        title="The Matrix",
        year=1999,
        tmdb_id=603,
        quality="1080p",
    )
    app.state.release_cache.put(mv_desc)
    mv_grab = client.get(
        f"/api/v1/arr/sabnzbd?mode=addurl&name=http://ds/api/v1/arr/newznab?t=get%26id=rel_mv_603&cat=movies&apikey={ARR_KEY}"
    )
    assert mv_grab.status_code == 200
    mv_id = mv_grab.json()["nzo_ids"][0]
    mv_sched = app.state.job_queue.enqueue(
        identity=MediaIdentity.for_movie(title="The Matrix", year=1999, tmdb_id=603),
        service="NF",
        provider_title_id="nf-603",
        request_origin="scheduler",
    )
    assert mv_sched.created is False and mv_sched.job.job_id == mv_id

    # Malformed NZB rejected cleanly with 400 and creates no job
    before_count = len(app.state.job_queue.list_jobs())
    bad = client.post("/api/v1/arr/sabnzbd?mode=addfile", headers=arr_hdr, content=b"<not-valid-nzb/>")
    assert bad.status_code == 400
    assert len(app.state.job_queue.list_jobs()) == before_count


def test_download_client_settings_edit_in_real_gui_persists_across_reload(tmp_path: Path) -> None:
    assert_gui_edit_persists(
        tmp_path,
        field_path="download_client.tv_category",
        new_value="tv-downstream",
        expected_yaml_substring="tv_category: tv-downstream",
    )
