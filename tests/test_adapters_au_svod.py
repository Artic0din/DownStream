"""Fixture tests for Adapter Batch 2 (#24): STAN, BINGE (lease cleanup), and HAYU (720p fallback)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from downstream.adapters import AdapterLoader

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICES_DIR = REPO_ROOT / "services"


class _FakeHttp:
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
                if callable(value):
                    return dict(value(method, url, json_body))
                if isinstance(value, Exception):
                    raise value
                return dict(value)
        raise LookupError(f"Unexpected URL: {url}")


def test_stan_cdm_driven_drm_selection_and_flushed_session_lock(tmp_path: Path) -> None:
    http = _FakeHttp(
        {
            "config/web/app.json": {
                "api": {
                    "search": "https://api.stan.com.au/search",
                    "program": "https://api.stan.com.au/programs/{id}",
                    "stream": "https://api.stan.com.au/stream/{id}",
                }
            },
            "api.stan.com.au/search": {"items": [{"id": "stan-100", "name": "Bump"}]},
            "api.stan.com.au/programs/stan-100": {
                "name": "Bump",
                "episodes": [{"id": "stan-ep-1", "season": 1, "episode": 1, "name": "Pilot"}],
            },
            "api.stan.com.au/stream/stan-ep-1": {
                "dash_url": "https://cdn.stan.example/manifest.mpd",
                "widevine_license": "https://lic.stan.example/wv",
                "playready_license": "https://lic.stan.example/pr",
            },
        }
    )
    loader = AdapterLoader(SERVICES_DIR)
    mod, cfg = loader.load_package("STAN")
    sess_file = tmp_path / "stan_session.json"

    stan_wv = mod.STAN(config=cfg, http=http, session_path=sess_file, cdm_format="wvd")
    stan_wv.save_session({"token": "stan-secret-tok"})
    assert oct(sess_file.stat().st_mode)[-3:] == "600"
    res_wv = stan_wv.discover("stan-100")
    assert res_wv["tracks"]["videos"][0]["drm"] == "Widevine"
    assert stan_wv.select_licence_url(
        http.request_json("GET", "https://api.stan.com.au/stream/stan-ep-1")
    ) == ("https://lic.stan.example/wv")

    stan_pr = mod.STAN(config=cfg, http=http, session_path=sess_file, cdm_format="prd")
    res_pr = stan_pr.discover("stan-100")
    assert res_pr["tracks"]["videos"][0]["drm"] == "PlayReady"
    assert stan_pr.select_licence_url(
        http.request_json("GET", "https://api.stan.com.au/stream/stan-ep-1")
    ) == ("https://lic.stan.example/pr")


def test_binge_playback_lease_heartbeat_and_cleanup_on_error() -> None:
    events: list[str] = []

    def _lease_handler(method: str, _url: str, body: dict[str, Any] | None) -> dict[str, Any]:
        action = (body or {}).get("action", method)
        events.append(f"{method}:{action}")
        return {"lease_id": "lease-42", "status": "ok"}

    http = _FakeHttp(
        {
            "v2/subscribe/qr": {"device_code": "b-dev", "user_code": "BINGE-1"},
            "v1/search": {"items": [{"id": "b-show-1", "name": "Colin from Accounts"}]},
            "v7/Event": {
                "name": "Colin from Accounts",
                "episodes": [{"id": "b-ep-1", "season": 2, "episode": 1, "name": "Return"}],
            },
            "v5/Playback": {
                "manifest_url": "https://cdn.binge.example/dash.mpd",
                "widevine_license": "https://lic.binge.example/wv",
            },
            "v3/concurrency/lock": _lease_handler,
        }
    )
    loader = AdapterLoader(SERVICES_DIR)
    mod, cfg = loader.load_package("BINGE")
    binge = mod.BINGE(config=cfg, http=http)

    assert binge.start_pairing()["user_code"] == "BINGE-1"
    res = binge.discover("b-show-1")
    assert res["titles"][0]["name"] == "Colin from Accounts"
    assert res["tracks"]["videos"][0]["drm"] == "Widevine"

    # Normal playback lease context acquires, allows heartbeat, and releases
    with binge.playback_lease("b-ep-1") as lease_id:
        assert lease_id == "lease-42"
        binge.heartbeat_lease(lease_id)
    assert events == ["POST:acquire", "POST:heartbeat", "DELETE:release"]

    # Lease is STILL released when inner work raises an exception
    events.clear()
    with pytest.raises(RuntimeError, match="download interrupted"), binge.playback_lease("b-ep-1"):
        raise RuntimeError("download interrupted")
    assert events == ["POST:acquire", "DELETE:release"]


def test_hayu_widevine_720p_fallback_and_batch2_hot_reload(tmp_path: Path) -> None:
    http = _FakeHttp(
        {
            "device/pairing": {"device_code": "h-dev", "user_code": "HAYU-7"},
            "content/search": {"items": [{"id": "rhobh", "name": "RHOBH"}]},
            "page/show/rhobh": {
                "name": "RHOBH",
                "episodes": [{"id": "hayu-ep-1", "season": 14, "episode": 3, "name": "Dinner"}],
            },
            "content/episode/hayu-ep-1": {
                "tracks": [
                    {
                        "id": "v1080",
                        "height": 1080,
                        "url": "https://cdn.hayu.example/1080.mpd",
                        "drm": "Widevine",
                    },
                    {
                        "id": "v720",
                        "height": 720,
                        "url": "https://cdn.hayu.example/720.mpd",
                        "drm": "Widevine",
                    },
                ]
            },
        }
    )
    loader = AdapterLoader(SERVICES_DIR)
    mod, cfg = loader.load_package("HAYU")
    hayu = mod.HAYU(config=cfg, cookies="# Netscape HTTP Cookie File\n", http=http)

    res = hayu.discover("rhobh")
    assert len(res["tracks"]["videos"]) == 2

    # 1080p per-quality licence failure triggers clean fallback to 720p
    def _licence_probe(track: dict[str, Any]) -> dict[str, str]:
        if track["height"] == 1080:
            raise PermissionError("403 key tier denied for 1080p")
        return {"kid1": "key720"}

    selected, keys = hayu.select_playable_track(res["tracks"]["videos"], licence_probe=_licence_probe)
    assert selected["height"] == 720
    assert keys == {"kid1": "key720"}

    # Verify all 3 AU SVOD adapters reload cleanly via #12 hot-reload path
    copy_dir = tmp_path / "services"
    shutil.copytree(SERVICES_DIR, copy_dir)
    tmp_loader = AdapterLoader(copy_dir)
    for tag in ("STAN", "BINGE", "HAYU"):
        rel = tmp_loader.reload_package(tag)
        assert rel.reloaded is True and rel.service == tag
