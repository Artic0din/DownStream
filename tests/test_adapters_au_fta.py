"""Fixture tests for Adapter Batch 1 (#23): TEN, NINE, SEVEN, SBS + session locks + retry-log redaction."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

import pytest

from downstream.adapters import AdapterError, AdapterLoader

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICES_DIR = REPO_ROOT / "services"


class _FakeHttp:
    """Deterministic HTTP stub injected into AU FTA adapters for synthetic tests."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, str]] = []

    def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((method, url))
        for pattern, value in self._responses.items():
            if pattern in url:
                if isinstance(value, Exception):
                    raise value
                return dict(value)
        raise LookupError(f"Unexpected URL: {url}")

    def request_text(self, url: str, *, headers: dict[str, str] | None = None) -> str:
        self.calls.append(("GET", url))
        for pattern, value in self._responses.items():
            if pattern in url:
                if isinstance(value, Exception):
                    raise value
                return str(value)
        raise LookupError(f"Unexpected URL: {url}")


def test_retry_log_filter_and_atomic_session_files(tmp_path: Path) -> None:
    loader = AdapterLoader(SERVICES_DIR)
    assert set(loader.list_adapters()) >= {"TEN", "NINE", "SEVEN", "SBS"}

    # Verify retry_log_filter strips query parameters from urllib3 logs (CORE-04)
    import sys

    if str(SERVICES_DIR) not in sys.path:
        sys.path.insert(0, str(SERVICES_DIR))
    import retry_log_filter
    import session_files

    record = logging.LogRecord(
        name="urllib3.connectionpool",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Retrying GET %s after error",
        args=("https://cdn.example/video.m3u8?token=supersecret&sig=abc",),
        exc_info=None,
    )
    filt = retry_log_filter.QueryStripFilter("test")
    assert filt.filter(record) is True
    assert "supersecret" not in record.getMessage()
    assert "https://cdn.example/video.m3u8" in record.getMessage()

    # Verify atomic 0600 session file writes and symlink rejection
    sess_path = tmp_path / "ten_session.json"
    session_files.write_session_json(sess_path, {"access_token": "tok-1"})
    assert oct(sess_path.stat().st_mode)[-3:] == "600"
    assert session_files.read_session_json(sess_path) == {"access_token": "tok-1"}

    sym = tmp_path / "sym.json"
    sym.symlink_to(sess_path)
    with pytest.raises(session_files.UnsafeSessionFileError):
        session_files.read_session_json(sym)


def test_ten_adapter_search_dai_ad_stripping_pairing_and_errors() -> None:
    http = _FakeHttp(
        {
            "/api/device/code": {"device_code": "dev-1", "user_code": "ABCD-1234", "interval": 5},
            "/api/device/status": {"status": "authorized", "access_token": "ten-tok"},
            "/api/v1/videos": {
                "items": [
                    {
                        "id": "ten-ep-1",
                        "series": "MasterChef Australia",
                        "season": 17,
                        "episode": 1,
                        "name": "Auditions",
                        "stream_url": "https://dai.google.com/ten/master.m3u8",
                    }
                ]
            },
            "dai.google.com/ten/master.m3u8": (
                "#EXTM3U\n"
                "#EXTINF:6.0,\n"
                "https://cdn.ten.example/content/seg_001.ts\n"
                "#EXT-X-DISCONTINUITY\n"
                "#EXTINF:15.0,\n"
                "https://pubads.g.doubleclick.net/gampad/ad_001.ts\n"
                "#EXT-X-DISCONTINUITY\n"
                "#EXTINF:6.0,\n"
                "https://cdn.ten.example/content/seg_002.ts\n"
            ),
        }
    )
    loader = AdapterLoader(SERVICES_DIR)
    mod, cfg = loader.load_package("TEN")
    adapter = mod.TEN(config=cfg, http=http)

    pair = adapter.start_pairing()
    assert pair["user_code"] == "ABCD-1234"
    token = adapter.poll_pairing(pair["device_code"])
    assert token["status"] == "authorized"

    hits = adapter.search("MasterChef")
    assert len(hits) == 1 and hits[0]["id"] == "ten-ep-1"

    result = adapter.discover("ten-ep-1")
    assert result["titles"][0]["name"] == "MasterChef Australia"
    assert result["tracks"]["videos"][0]["drm"] is None
    filtered_m3u8 = adapter.strip_dai_ads(http.request_text("https://dai.google.com/ten/master.m3u8"))
    assert "doubleclick.net" not in filtered_m3u8
    assert "seg_001.ts" in filtered_m3u8 and "seg_002.ts" in filtered_m3u8

    # Auth/geo failures classify cleanly via AdapterLoader
    bad_http = _FakeHttp({"/api/v1/videos": PermissionError("401 unauthorized")})
    with pytest.raises(PermissionError):
        mod.TEN(config=cfg, http=bad_http).discover("ten-ep-1")


def test_nine_adapter_melbourne_airdates_brightcove_drm_and_pairing() -> None:
    http = _FakeHttp(
        {
            "login.nine.com.au/device": {"device_code": "nine-d1", "user_code": "NINE-99"},
            "pages/search": {
                "items": [{"slug": "lego-masters", "name": "LEGO Masters Australia", "kind": "series"}]
            },
            "pages/tv-series/lego-masters": {
                "name": "LEGO Masters Australia",
                "episodes": [
                    {
                        "id": "bc-630001",
                        "season": 6,
                        "episode": 2,
                        "name": "Bridge Challenge",
                        "air_date_utc": "2026-04-15T09:30:00Z",
                    }
                ],
            },
            "edge.api.brightcove.com": {
                "sources": [
                    {
                        "src": "https://cdn.nine.example/dash.mpd",
                        "type": "application/dash+xml",
                        "key_systems": {
                            "com.widevine.alpha": {"license_url": "https://lic.nine.example/wv"},
                            "com.microsoft.playready": {"license_url": "https://lic.nine.example/pr"},
                        },
                    }
                ]
            },
        }
    )
    loader = AdapterLoader(SERVICES_DIR)
    mod, cfg = loader.load_package("NINE")
    adapter = mod.NINE(config=cfg, http=http)

    assert adapter.start_pairing()["user_code"] == "NINE-99"
    assert adapter.search("LEGO")[0]["slug"] == "lego-masters"

    # UTC 09:30 on 2026-04-15 is 19:30 AEST (+10) in Australia/Melbourne
    assert adapter.normalize_melbourne_air_date("2026-04-15T09:30:00Z") == "2026-04-15"
    assert adapter.normalize_melbourne_air_date("2026-04-15T14:30:00Z") == "2026-04-16"

    res = adapter.discover("lego-masters")
    assert res["titles"][0]["season"] == 6 and res["titles"][0]["episode"] == 2
    assert "Widevine" in (res["tracks"]["videos"][0]["drm"] or "")


def test_seven_and_sbs_adapters_auth_drm_dai_and_hot_reload(tmp_path: Path) -> None:
    seven_http = _FakeHttp(
        {
            "account/device/authorize": {"device_code": "s7-d", "user_code": "SEVEN-7"},
            "api/Search": {"items": [{"id": "home-and-away", "name": "Home and Away"}]},
            "swm.digital/content": {
                "name": "Home and Away",
                "episodes": [{"id": "7p-ep-1", "season": 38, "episode": 10, "name": "Episode 10"}],
            },
            "videoservice.swm.digital/playback": {
                "media": {
                    "sources": [
                        {
                            "src": "https://cdn.seven.example/manifest.mpd",
                            "key_systems": {"com.widevine.alpha": {"license_url": "https://lic.seven/wv"}},
                        }
                    ]
                }
            },
        }
    )
    sbs_http = _FakeHttp(
        {
            "sbsod.com/device": {"device_code": "sbs-d", "user_code": "SBS-12"},
            "content-search.pr.sbsod.com/catalogue": {
                "items": [{"slug": "alone-australia", "name": "Alone"}]
            },
            "catalogue.pr.sbsod.com/tv-series/alone-australia": {
                "name": "Alone Australia",
                "episodes": [{"id": "sbs-ep-1", "season": 3, "episode": 1, "name": "Drop"}],
            },
            "playback.pr.sbsod.com/stream/sbs-ep-1": {
                "stream_url": "https://dai.google.com/sbs/stream.mpd",
                "drm": {"keyos_widevine": "https://lic.keyos.example/wv"},
            },
        }
    )

    loader = AdapterLoader(SERVICES_DIR)
    seven_mod, seven_cfg = loader.load_package("SEVEN")
    seven = seven_mod.SEVEN(config=seven_cfg, cookies="# Netscape HTTP Cookie File\n", http=seven_http)
    assert seven.start_pairing()["user_code"] == "SEVEN-7"
    seven_res = seven.discover("home-and-away")
    assert seven_res["titles"][0]["episode"] == 10
    assert seven_res["tracks"]["videos"][0]["drm"] == "Widevine"

    sbs_mod, sbs_cfg = loader.load_package("SBS")
    sbs = sbs_mod.SBS(config=sbs_cfg, http=sbs_http)
    assert sbs.start_pairing()["user_code"] == "SBS-12"
    sbs_res = sbs.discover("alone-australia")
    assert sbs_res["titles"][0]["name"] == "Alone Australia"
    assert "KeyOS" in (sbs_res["tracks"]["videos"][0]["drm"] or "")
    cleaned = sbs.strip_dai_ads("#EXTM3U\nhttps://dai.google.com/ad/1.ts\nhttps://cdn.sbs.example/c1.ts\n")
    assert "dai.google.com/ad/" not in cleaned and "c1.ts" in cleaned

    # Verify all 4 AU FTA adapters reload cleanly via #12 hot-reload path
    copy_dir = tmp_path / "services"
    shutil.copytree(SERVICES_DIR, copy_dir)
    tmp_loader = AdapterLoader(copy_dir)
    for tag in ("TEN", "NINE", "SEVEN", "SBS"):
        rel = tmp_loader.reload_package(tag)
        assert rel.reloaded is True and rel.service == tag

    # Unknown adapter fails cleanly with not_found
    with pytest.raises(AdapterError) as err:
        tmp_loader.reload_package("NO_SUCH_SVC")
    assert err.value.code == "not_found"
