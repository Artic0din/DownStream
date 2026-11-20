"""Fixture & GUI persistence tests for Phase 17 (#18): Newznab indexer, RSS cache, and stub NZB."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.newznab import ReleaseDescriptor, decode_stub_nzb, encode_stub_nzb
from downstream.settings import RuntimeSettings
from ui_helpers import assert_gui_edit_persists

APP_TOKEN = "nzb-test-bearer-token-012345"
ARR_KEY = "nzb-test-arr-key-67890"


def _write_counting_adapter(services_dir: Path, counter_file: Path) -> None:
    pkg = services_dir / "TESTSVC"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        f"""
from pathlib import Path

class TESTSVC:
    def __init__(self, config, cookies=None):
        pass

    def discover(self, query):
        p = Path({str(counter_file)!r})
        n = int(p.read_text()) if p.exists() else 0
        p.write_text(str(n + 1))
        if "matrix" in query.lower():
            return {{
                "titles": [{{"id": "m-603", "name": "The Matrix", "kind": "movie", "year": 1999}}],
                "tracks": {{
                    "videos": [{{"id": "v1", "kind": "video", "url": "https://ex/m.mpd", "height": 1080}}]
                }},
            }}
        return {{
            "titles": [{{
                "id": "ep-1",
                "name": "Bluey",
                "kind": "episode",
                "season": 1,
                "episode": 2,
                "episode_name": "Hospital",
            }}],
            "tracks": {{
                "videos": [{{"id": "v1", "kind": "video", "url": "https://ex/e.mpd", "height": 1080}}]
            }},
        }}
""",
        encoding="utf-8",
    )


def test_newznab_caps_rss_cache_explicit_search_stub_nzb_zero_jobs_and_auth(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    services_dir = cfg_dir / "services"
    counter_file = tmp_path / "adapter_calls.txt"
    data_dir.mkdir()
    _write_counting_adapter(services_dir, counter_file)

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

    # Configure services_dir
    v0 = client.get("/api/v1/config", headers=bearer).json()["version"]
    client.put(
        "/api/v1/config",
        headers=bearer,
        json={"expected_version": v0, "updates": {"directories": {"services": str(services_dir)}}},
    )

    # Scope separation: Bearer token rejected on Newznab; *arr key rejected on /api/v1/jobs
    assert client.get("/api/v1/arr/newznab?t=caps", headers=bearer).status_code == 403
    assert client.get("/api/v1/jobs", headers=arr_hdr).status_code == 403

    # t=caps succeeds with *arr key
    caps = client.get(f"/api/v1/arr/newznab?t=caps&apikey={ARR_KEY}")
    assert caps.status_code == 200
    assert "<caps>" in caps.text and 'tv-search available="yes"' in caps.text

    # Seed RSS cache and verify timed RSS poll (no query) serves cache WITHOUT calling live adapters
    cached_ep = ReleaseDescriptor(
        release_id="rel_cached_1",
        service="TESTSVC",
        title_id="ep-cached",
        media_type="episode",
        title="Bluey",
        season=1,
        episode=1,
        tvdb_id=354308,
        quality="1080p",
    )
    app.state.release_cache.put(cached_ep)
    rss = client.get("/api/v1/arr/newznab?t=tvsearch", headers=arr_hdr)
    assert rss.status_code == 200
    assert "S01E01" in rss.text
    assert not counter_file.exists()  # Live adapter NOT invoked during RSS poll!

    # Explicit Sonarr tvsearch calls adapter and returns parseable episode release
    tv = client.get("/api/v1/arr/newznab?t=tvsearch&q=Bluey&tvdbid=354308&season=1&ep=2", headers=arr_hdr)
    assert tv.status_code == 200
    assert "Bluey" in tv.text and "S01E02" in tv.text
    assert int(counter_file.read_text()) == 1

    # Explicit Radarr movie search calls adapter and returns movie release
    mv = client.get("/api/v1/arr/newznab?t=movie&q=The+Matrix&tmdbid=603", headers=arr_hdr)
    assert mv.status_code == 200
    assert "The Matrix" in mv.text
    assert int(counter_file.read_text()) == 2

    # Parse enclosure URL from RSS and fetch t=get stub NZB; verify exact release identity preserved
    root = ET.fromstring(tv.text)
    enclosure = root.find(".//enclosure")
    assert enclosure is not None
    get_url = enclosure.attrib["url"]
    nzb_resp = client.get(get_url, headers=arr_hdr)
    assert nzb_resp.status_code == 200
    assert "application/x-nzb" in nzb_resp.headers["content-type"]
    decoded = decode_stub_nzb(nzb_resp.content)
    assert decoded.service == "TESTSVC"
    assert decoded.title_id == "ep-1"
    assert decoded.season == 1 and decoded.episode == 2 and decoded.tvdb_id == 354308

    # Invalid/unknown stub get returns 404; malformed NZB rejected cleanly
    assert client.get("/api/v1/arr/newznab?t=get&id=nonexistent", headers=arr_hdr).status_code == 404
    raw_valid = encode_stub_nzb(cached_ep)
    assert decode_stub_nzb(raw_valid).release_id == "rel_cached_1"
    try:
        decode_stub_nzb(b"<nzb><invalid/></nzb>")
        raise AssertionError("Expected ValueError for invalid stub NZB")
    except ValueError:
        pass

    # CRITICAL: Search + RSS + t=get stub retrieval created ZERO jobs!
    assert client.get("/api/v1/jobs", headers=bearer).json()["jobs"] == []


def test_indexer_settings_edit_in_real_gui_persists_across_reload(tmp_path: Path) -> None:
    assert_gui_edit_persists(
        tmp_path,
        field_path="indexer.rss_cache_limit",
        new_value="250",
        expected_yaml_substring="rss_cache_limit: 250",
    )
