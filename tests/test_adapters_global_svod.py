"""Fixture tests for Adapter Batch 3 (#25): AMZN, ATVP, DSNP, HMAX, NF (MSL), and PMTP (INTL)."""

from __future__ import annotations

import hashlib
import hmac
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


def test_amzn_far_east_atvp_playready_and_dsnp_4h_refresh() -> None:
    loader = AdapterLoader(SERVICES_DIR)

    # AMZN: AU Far East stack enforced
    amzn_mod, amzn_cfg = loader.load_package("AMZN")
    amzn_http = _FakeHttp(
        {
            "atv-ps-fe.amazon.com/cdp/catalog": {
                "name": "The Boys",
                "episodes": [{"id": "B001", "season": 4, "episode": 1, "name": "Dirty Tricks"}],
            },
            "atv-ps-fe.amazon.com/cdp/playback": {
                "manifest_url": "https://cdn.amzn.example/dash.mpd",
                "drm": "Widevine,PlayReady",
            },
        }
    )
    amzn = amzn_mod.AMZN(config=amzn_cfg, http=amzn_http)
    assert "atv-ps-fe.amazon.com" in amzn.endpoint("catalog")
    amzn_res = amzn.discover("B001")
    assert amzn_res["titles"][0]["name"] == "The Boys"
    assert "Widevine" in (amzn_res["tracks"]["videos"][0]["drm"] or "")

    # ATVP: cookies + PlayReady
    atvp_mod, atvp_cfg = loader.load_package("ATVP")
    atvp_http = _FakeHttp(
        {
            "uts-api.itunes.apple.com": {
                "name": "Severance",
                "episodes": [{"id": "umc.cmc.1", "season": 2, "episode": 1, "name": "Hello, Ms. Cobel"}],
                "stream_url": "https://cdn.atvp.example/master.m3u8",
            }
        }
    )
    atvp = atvp_mod.ATVP(config=atvp_cfg, cookies="# Netscape HTTP Cookie File\n", http=atvp_http)
    atvp_res = atvp.discover("umc.cmc.1")
    assert atvp_res["tracks"]["videos"][0]["drm"] == "PlayReady"

    # DSNP: proactive 4h refresh (14400s)
    dsnp_mod, dsnp_cfg = loader.load_package("DSNP")
    dsnp_http = _FakeHttp(
        {
            "bamgrid.com/content": {
                "name": "Andor",
                "episodes": [{"id": "dsnp-1", "season": 2, "episode": 1, "name": "One Year Later"}],
                "manifest_url": "https://cdn.dsnp.example/dash.mpd",
            }
        }
    )
    dsnp = dsnp_mod.DSNP(config=dsnp_cfg, http=dsnp_http)
    assert dsnp.needs_token_refresh(issued_at=1000.0, now=1000.0 + 14_399.0) is False
    assert dsnp.needs_token_refresh(issued_at=1000.0, now=1000.0 + 14_400.0) is True
    assert dsnp.discover("andor")["titles"][0]["name"] == "Andor"


def test_hmax_pagination_nf_msl_signature_pmtp_intl_and_hot_reload(tmp_path: Path) -> None:
    loader = AdapterLoader(SERVICES_DIR)

    # HMAX: paginated >100-episode season + /mini-series/ URL normalization
    hmax_mod, hmax_cfg = loader.load_package("HMAX")
    page1_eps = [{"id": f"e{i}", "season": 1, "episode": i, "name": f"Ep {i}"} for i in range(1, 101)]
    page2_eps = [{"id": "e101", "season": 1, "episode": 101, "name": "Ep 101"}]
    hmax_http = _FakeHttp(
        {
            "page=2": {"name": "Long Series", "episodes": page2_eps, "next_page": None},
            "hmax.example/content": {
                "name": "Long Series",
                "episodes": page1_eps,
                "next_page": 2,
                "manifest_url": "https://cdn.hmax.example/dash.mpd",
            },
        }
    )
    hmax = hmax_mod.HMAX(config=hmax_cfg, http=hmax_http)
    assert hmax.normalize_slug("https://play.max.com/mini-series/chernobyl") == "chernobyl"
    hmax_res = hmax.discover("https://play.max.com/mini-series/long-series")
    assert len(hmax_res["titles"]) == 101

    # NF: Android MSL HMAC-SHA256 verification + skip-marker chapters
    nf_mod, nf_cfg = loader.load_package("NF")
    nf_http = _FakeHttp(
        {
            "netflix.example/metadata": {
                "name": "Dark",
                "episodes": [{"id": "80100172", "season": 1, "episode": 1, "name": "Secrets"}],
                "manifest_url": "https://cdn.nf.example/manifest.mpd",
                "skip_markers": [{"label": "Intro", "start_ms": 12000, "end_ms": 95000}],
            }
        }
    )
    nf = nf_mod.NF(config=nf_cfg, http=nf_http)
    sig_key = b"synthetic-msl-hmac-key"
    payload = b'{"messageid":1}'
    good_sig = hmac.new(sig_key, payload, hashlib.sha256).digest()
    assert nf.verify_msl_signature(payload, good_sig, sig_key) is True
    assert nf.verify_msl_signature(payload, b"tampered", sig_key) is False
    nf_res = nf.discover("80100172")
    assert nf_res["tracks"]["videos"][0]["drm"] == "Widevine"
    assert nf.extract_skip_chapters(
        {"skip_markers": [{"label": "Intro", "start_ms": 12000, "end_ms": 95000}]}
    ) == [{"title": "Intro", "start_ms": 12000, "end_ms": 95000}]

    # PMTP: INTL platform enforced + Irdeto token
    pmtp_mod, pmtp_cfg = loader.load_package("PMTP")
    pmtp_http = _FakeHttp(
        {
            "intl.paramountplus.com/irdeto": {"irdeto_token": "irdeto-sess-1"},
            "intl.paramountplus.com/shows": {
                "name": "Yellowjackets",
                "episodes": [{"id": "pmtp-1", "season": 3, "episode": 1, "name": "It Girl"}],
                "manifest_url": "https://cdn.pmtp.example/dash.mpd",
            },
        }
    )
    with pytest.raises(ValueError, match="INTL"):
        pmtp_mod.PMTP(config={**pmtp_cfg, "platform": "US"}, http=pmtp_http)
    pmtp = pmtp_mod.PMTP(config=pmtp_cfg, http=pmtp_http)
    assert pmtp.fetch_irdeto_token("pmtp-1") == "irdeto-sess-1"
    assert pmtp.discover("yellowjackets")["titles"][0]["name"] == "Yellowjackets"

    # Hot-reload all 6 global SVOD adapters via #12 path
    copy_dir = tmp_path / "services"
    shutil.copytree(SERVICES_DIR, copy_dir)
    tmp_loader = AdapterLoader(copy_dir)
    for tag in ("AMZN", "ATVP", "DSNP", "HMAX", "NF", "PMTP"):
        rel = tmp_loader.reload_package(tag)
        assert rel.reloaded is True and rel.service == tag
