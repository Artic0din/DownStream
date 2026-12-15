"""End-to-end tests for multi-service sync ranking, fallthrough, probing, qualities, and upgrades."""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.engine import FakeEngine
from downstream.downloader.core.engine.types import EngineConfig
from downstream.downloader.core.remote_protocol import APIErrorCode


def _reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    sync_mod = importlib.reload(sync_mod)
    web_mod = importlib.reload(web_mod)
    monkeypatch.setattr(web_mod, "SERVICE_LIST_PAUSE", 0)
    monkeypatch.setattr(web_mod, "UPGRADE_PAUSE", 0)
    return sync_mod, web_mod


def _fbi_show(*, ladder: str = "4K, then 1080p", extra_show: dict | None = None) -> dict:
    base = {
        "file_name": "FBI",
        "ladder": ladder,
        "sources": [
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
            {"service": "BINGE", "title": "https://binge.com.au/shows/fbi"},
            {"service": "PMTP", "title": "https://www.paramountplus.com/shows/fbi"},
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
        ],
    }
    if extra_show:
        base.update(extra_show)
    return base


def _fbi_config(
    *,
    priority: list[str] | None = None,
    upgrade_by_service_priority: bool = True,
    ladder: str = "4K, then 1080p",
    show_overrides: dict | None = None,
) -> dict:
    return {
        "settings": {
            "service_priority": priority if priority is not None else ["ATVP", "PMTP", "BINGE", "STAN"],
            "upgrade_by_service_priority": upgrade_by_service_priority,
        },
        "series": {
            349464: _fbi_show(ladder=ladder, extra_show=show_overrides),
        },
    }


def _episode(ep_id: int, season: int, number: int, *, title: str = "", file_info: dict | None = None) -> dict:
    ep = {
        "id": ep_id,
        "seriesId": 42,
        "seasonNumber": season,
        "episodeNumber": number,
        "title": title or f"Episode {season}x{number}",
        "airDateUtc": "2025-01-01T00:00:00Z",
        "monitored": True,
        "hasFile": file_info is not None,
        "series": {"id": 42, "tvdbId": 349464, "title": "FBI", "monitored": True},
    }
    if file_info is not None:
        ep["episodeFileId"] = file_info["id"]
        ep["episodeFile"] = file_info
    return ep


def _track_part(
    *,
    height: int = 1080,
    width: int = 1920,
    codec: str = "AVC",
    range_: str = "SDR",
    bitrate: int = 8000,
    audio_langs: list[str] | None = None,
    season: int | None = None,
    number: int | None = None,
    channels: str = "5.1",
    atmos: bool = False,
) -> dict:
    langs = audio_langs if audio_langs is not None else ["en"]
    part: dict = {
        "video": [{"height": height, "width": width, "codec": codec, "range": range_, "bitrate": bitrate}],
        "audio": [
            {
                "language": lang,
                "codec": "EC3",
                "codec_display": "DD+",
                "channels": channels,
                "atmos": atmos,
                "bitrate": 640,
            }
            for lang in langs
        ],
        "subtitles": [{"language": "en"}],
    }
    if season is not None and number is not None:
        part["title"] = {"season": season, "number": number}
    return part


def _stub_sync_runtime(sync, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Stub Engine, worker resolution, CDM, and Sonarr import for fast in-process run_episodes tests."""
    downloads = tmp_path / "downloads"
    downloads.mkdir(exist_ok=True)
    monkeypatch.setattr(sync, "DOWNLOADS", downloads)
    fake_engine = FakeEngine(config=EngineConfig(dl={}, cdm={})).sync()
    sync.set_engine(fake_engine)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **k: "")
    monkeypatch.setattr(sync, "resolve_worker", lambda svc, cfg, coordinator=None: ("", fake_engine))
    monkeypatch.setattr(sync, "find_by_title", None)
    monkeypatch.setattr(sync, "free_space_problem", lambda: "")
    monkeypatch.setattr(sync, "library_space_problem", lambda serie: "")
    monkeypatch.setattr(sync, "finalize", lambda *a, **k: None)
    monkeypatch.setattr(sync, "check_audio", lambda *a, **k: None)
    monkeypatch.setattr(sync, "check_subs", lambda *a, **k: None)
    monkeypatch.setattr(sync, "lacks_preferred", lambda *a, **k: "")
    monkeypatch.setattr(sync, "import_episode", lambda *a, **k: None)
    monkeypatch.setattr(sync, "notify_series", lambda *a, **k: None)
    return downloads


def _read_run_cards(sync) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(sync.RUNS_DIR.glob("*.json"))]


# ---- Helper unit behavior ----


def test_file_source_service_and_is_multi_source(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)

    candidates = ["ATVP", "PMTP", "BINGE", "STAN", "iP"]
    assert sync.file_source_service({"sceneName": "FBI.S07E01.1080p.BINGE.WEB-DL.H.264-GRP.mkv"}, candidates) == "BINGE"
    assert (
        sync.file_source_service({"path": "/tv/FBI/FBI.S01E01.2160p.STAN.WEB-DL.DDP5.1.DV.HEVC-GRP.mkv"}, candidates)
        == "STAN"
    )
    assert sync.file_source_service({"originalFilePath": "Show.S01E01.1080p.iP.WEB-DL.mkv"}, candidates) == "iP"
    # Short tags (<= 3 chars) stay case-sensitive as in same_source
    assert sync.file_source_service({"originalFilePath": "Show.S01E01.1080p.ip.WEB-DL.mkv"}, candidates) is None
    # Non-matching or ambiguous returns None
    assert sync.file_source_service({"sceneName": "FBI.S07E01.1080p.HDTV-GRP.mkv"}, candidates) is None
    assert sync.file_source_service({"sceneName": "FBI.S07E01.1080p.ATVP.WEB.STAN.WEB-DL.mkv"}, candidates) is None
    assert sync.file_source_service(None, candidates) is None
    # Duplicate tags in candidate_services do not count as ambiguous
    assert (
        sync.file_source_service({"sceneName": "FBI.S07E01.1080p.ATVP.WEB-DL.mkv"}, ["ATVP", "ATVP", "STAN"]) == "ATVP"
    )

    assert sync.is_multi_source({"service": "STAN", "title": "fbi"}) is False
    assert (
        sync.is_multi_source({"service": "STAN", "title": "fbi", "fallback": {"service": "BINGE", "title": "fbi"}})
        is False
    )
    assert sync.is_multi_source({"sources": [{"service": "STAN", "title": "fbi"}]}) is False
    assert sync.is_multi_source(_fbi_show()) is True


# ---- Ryan's FBI multi-service download scenario ----


def test_fbi_download_selects_4k_stan_then_priority_atvp_then_pmtp_with_zero_duplicate_list_tracks(
    tmp_path, monkeypatch
):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()

    tracks_by_ep_and_svc = {
        ("S01E01", "STAN"): [_track_part(height=2160, width=3840, codec="HEVC", range_="DV", bitrate=16000)],
        ("S01E01", "ATVP"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=10000)],
        ("S01E01", "PMTP"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=9000)],
        ("S01E01", "BINGE"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=8000)],
        ("S07E01", "STAN"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=11000)],
        ("S07E01", "ATVP"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=9500)],
        ("S07E01", "PMTP"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=8500)],
        ("S07E01", "BINGE"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=8000)],
        ("S08E01", "ATVP"): [],  # absent on Apple TV+
        ("S08E01", "PMTP"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=8500)],
        ("S08E01", "BINGE"): [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=8000)],
        ("S08E01", "STAN"): [],
    }
    list_calls: list[tuple[str, str]] = []
    download_calls: list[tuple[str, str]] = []

    def fake_list_tracks(show, cfg, req, ladder=None, engine=None):
        code = req["wanted"][0]
        svc = req["service"]
        list_calls.append((code, svc))
        return tracks_by_ep_and_svc[(code, svc)]

    def fake_run_job(req, run, backend=""):
        code = req["wanted"][0]
        svc = req["service"]
        download_calls.append((code, svc))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{code}.1080p.{svc}.WEB-DL.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    monkeypatch.setattr(sync, "run_job_retrying", fake_run_job)

    eps = [_episode(101, 1, 1), _episode(701, 7, 1), _episode(801, 8, 1)]
    rc = sync.run_episodes(config, {}, eps, manual=True, replace=False, kind="manual")
    assert rc == 0

    assert download_calls == [
        ("S01E01", "STAN"),
        ("S07E01", "ATVP"),
        ("S08E01", "PMTP"),
    ]
    # Zero duplicate list_tracks calls for any winning source
    for ep_code, winning_svc in download_calls:
        assert list_calls.count((ep_code, winning_svc)) == 1

    cards = {c["sxxeyy"]: c for c in _read_run_cards(sync)}
    assert cards["S01E01"]["service"] == "STAN"
    assert cards["S07E01"]["service"] == "ATVP"
    assert cards["S08E01"]["service"] == "PMTP"
    assert all(c["outcome"] == "downloaded" for c in cards.values())


def test_multi_source_absent_everywhere_finishes_unavailable_without_failure(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()

    monkeypatch.setattr(sync, "list_tracks", lambda *a, **k: [])
    monkeypatch.setattr(sync, "run_job_retrying", lambda *a, **k: pytest.fail("Should not start download"))

    rc = sync.run_episodes(config, {}, [_episode(901, 9, 1)], manual=True, replace=False, kind="manual")
    assert rc == 0
    cards = _read_run_cards(sync)
    assert len(cards) == 1
    assert cards[0]["outcome"] == "unavailable"


# ---- Automatic fallthrough on Missing language & download failure, and no fallthrough on cancel ----


def test_multi_source_falls_through_on_missing_language_and_job_failure(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config(show_overrides={"audio_accept": "en"})

    def fake_list_tracks(show, cfg, req, ladder=None, engine=None):
        code = req["wanted"][0]
        svc = req["service"]
        if code == "S01E01":
            if svc == "STAN":
                # 4K DV wins quality ranking, but only has French audio -> Missing("audio") -> fallthrough to ATVP
                return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV", audio_langs=["fr"])]
            if svc == "ATVP":
                return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", audio_langs=["en"])]
            return []
        if code == "S07E01":
            if svc in ("ATVP", "PMTP"):
                return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", audio_langs=["en"])]
            return []
        return []

    attempts: list[tuple[str, str]] = []

    def fake_run_job(req, run, backend=""):
        code, svc = req["wanted"][0], req["service"]
        attempts.append((code, svc))
        if (code, svc) == ("S07E01", "ATVP"):
            raise sync.JobFailed("ATVP transient failure", "failed")
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{code}.1080p.{svc}.WEB-DL.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    monkeypatch.setattr(sync, "run_job_retrying", fake_run_job)

    rc = sync.run_episodes(
        config,
        {},
        [_episode(101, 1, 1), _episode(701, 7, 1)],
        manual=True,
        replace=False,
        kind="manual",
    )
    assert rc == 0
    # S01E01 skipped STAN before run_job due to missing audio, fell through to ATVP
    # S07E01 tried ATVP, failed, fell through to PMTP
    assert attempts == [("S01E01", "ATVP"), ("S07E01", "ATVP"), ("S07E01", "PMTP")]

    cards = {c["sxxeyy"]: c for c in _read_run_cards(sync)}
    assert cards["S01E01"]["service"] == "ATVP"
    assert cards["S01E01"]["fallback"] == "STAN"
    assert cards["S01E01"]["outcome"] == "downloaded"
    assert cards["S07E01"]["service"] == "PMTP"
    assert cards["S07E01"]["fallback"] == "ATVP"
    assert cards["S07E01"]["outcome"] == "downloaded"


def test_multi_source_cancellation_never_falls_through(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda *a, **k: [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")],
    )
    tried: list[str] = []

    def cancel_first(req, run, backend=""):
        tried.append(req["service"])
        raise sync.JobFailed("Stopped", "cancelled")

    monkeypatch.setattr(sync, "run_job_retrying", cancel_first)

    rc = sync.run_episodes(config, {}, [_episode(701, 7, 1)], manual=True, replace=False, kind="manual")
    assert rc == 0
    assert tried == ["ATVP"]
    cards = _read_run_cards(sync)
    assert cards[0]["outcome"] == "stopped"


# ---- Targeted service download + /api/ui/download + cdm_refusal ----


def test_target_service_download_and_ui_endpoint_and_cdm_refusal(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda show, cfg, req, ladder=None, engine=None: [
            _track_part(height=2160, width=3840, codec="HEVC", range_="DV")
            if req["service"] == "STAN"
            else _track_part(height=1080, width=1920, codec="AVC", range_="SDR")
        ],
    )
    downloaded: list[str] = []

    def fake_run_job(req, run, backend=""):
        downloaded.append(req["service"])
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.S01E01.{req['service']}.WEB-DL.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_run_job)

    # Even though STAN has 4K and ATVP has highest priority, target_service="PMTP" tries PMTP first
    rc = sync.run_episodes(
        config,
        {},
        [_episode(101, 1, 1)],
        manual=True,
        replace=True,
        kind="manual",
        target_service="PMTP",
    )
    assert rc == 0
    assert downloaded == ["PMTP"]

    # Verify POST /api/ui/download accepts standalone `service` and passes it to run_sync
    launched: list[tuple[list[int], dict]] = []
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [_episode(101, 1, 1)])
    monkeypatch.setattr(web, "still_on_serve", lambda *a, **k: "")
    monkeypatch.setattr(web, "run_sync", lambda ids, **kw: launched.append((list(ids), kw)))

    def post(body: dict):
        return asyncio.run(web.download(SimpleNamespace(json=AsyncMock(return_value=body))))

    # Invalid service tag rejected
    with pytest.raises(web.web.HTTPBadRequest):
        post({"episodeIds": [101], "service": "bad/tag!"})
    with pytest.raises(web.web.HTTPBadRequest):
        post({"episodeIds": [101], "service": 123})

    resp = post({"episodeIds": [101], "service": "STAN", "replace": True})
    assert json.loads(resp.body)["outcome"] == "added"
    assert launched and launched[0][0] == [101]
    assert launched[0][1]["service"] == "STAN"
    assert launched[0][1]["replace"] is True

    # cdm_refusal for multi-source: allowed if at least one attached source has a CDM; refused if targeted one lacks it
    monkeypatch.setattr(
        sync,
        "no_cdm",
        lambda tag, cfg=None, engine=None: f"{tag} has no CDM" if tag == "STAN" else "",
    )
    assert web.cdm_refusal([101]) == ""
    assert web.cdm_refusal([101], target_service="STAN") == "STAN has no CDM"
    assert web.cdm_refusal([101], target_service="ATVP") == ""

    # Refused when NO attached source has a CDM
    monkeypatch.setattr(sync, "no_cdm", lambda tag, cfg=None, engine=None: f"{tag} has no CDM")
    assert web.cdm_refusal([101]) == "ATVP has no CDM"


# ---- Multi-service probe_series, season_qualities, keep_service_list, same_listing ----


def test_multi_service_probe_series_season_qualities_and_listing_persistence(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})

    sonarr_eps = [
        _episode(101, 1, 1, title="Pilot"),
        _episode(701, 7, 1, title="Abandoned"),
        _episode(801, 8, 1, title="Fresh Start"),
    ]
    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}

    def fake_sonarr_get(endpoint, **params):
        if endpoint == "episode":
            return sonarr_eps
        if endpoint == "series/42":
            return serie
        return []

    monkeypatch.setattr(sync, "sonarr_get", fake_sonarr_get)

    def fake_list_titles(src_show):
        svc = src_show["service"]
        if svc == "BINGE":
            raise EngineError(APIErrorCode.AUTH_FAILED, "Binge auth expired")
        if svc == "STAN":
            return [{"type": "episode", "season": 1, "number": 1, "name": "Pilot", "series_title": "FBI"}]
        if svc == "ATVP":
            return [
                {"type": "episode", "season": 1, "number": 1, "name": "Pilot", "series_title": "FBI"},
                {"type": "episode", "season": 7, "number": 1, "name": "Abandoned", "series_title": "FBI"},
            ]
        if svc == "PMTP":
            return [
                {"type": "episode", "season": 1, "number": 1, "name": "Pilot", "series_title": "FBI"},
                {"type": "episode", "season": 7, "number": 1, "name": "Abandoned", "series_title": "FBI"},
                {"type": "episode", "season": 8, "number": 1, "name": "Fresh Start", "series_title": "FBI"},
            ]
        return []

    monkeypatch.setattr(web, "list_titles", fake_list_titles)

    show = config["series"][349464]
    found = web.probe_series(show, 42, "FBI")

    # Per-source results kept, failing BINGE recorded without breaking other sources
    assert set(found["sources"]) == {"ATVP", "PMTP", "BINGE", "STAN"}
    assert "Binge auth expired" in found["sources"]["BINGE"]["error"]
    assert found["sources"]["STAN"]["count"] == 1
    assert found["sources"]["ATVP"]["count"] == 2
    assert found["sources"]["PMTP"]["count"] == 3

    # Merged available preserves episode codes and tags higher-priority source
    assert found["available"][101]["source"] == "ATVP"
    assert found["available"][101]["service"] == "S01E01"
    assert found["available"][701]["source"] == "ATVP"
    assert found["available"][801]["source"] == "PMTP"
    assert found["available"][801]["service"] == "S08E01"

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        svc = page["service"]
        code = req["wanted"][0]
        if svc == "STAN" and code == "S01E01":
            return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV", atmos=True)]
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    qualities = web.season_qualities(show, serie, found)
    assert qualities is not None
    assert qualities["1"]["service"] == "STAN"
    assert "2160p" in qualities["1"]["video"]
    assert qualities["1"]["step"] == 1
    assert qualities["1"]["reason"].startswith("Higher quality")
    assert set(qualities["1"]["by_service"]) == {"STAN", "ATVP", "PMTP"}

    assert qualities["7"]["service"] == "ATVP"
    assert "1080p" in qualities["7"]["video"]
    assert qualities["7"]["reason"] == "Higher priority"

    assert qualities["8"]["service"] == "PMTP"
    assert "1080p" in qualities["8"]["video"]
    assert qualities["8"]["reason"] == "Only available source"

    # Persist in service_lists.json and validate same_listing invalidation on priority/source changes
    web.keep_service_list(349464, show, found, qualities=qualities)
    saved = web.read_json(web.SERVICE_LISTS, {})["349464"]
    assert saved["qualities"]["1"]["service"] == "STAN"
    assert "sources" in saved
    assert web.same_listing(saved, show, config=config) is True

    reordered_cfg = _fbi_config(priority=["STAN", "ATVP", "PMTP", "BINGE"])
    assert web.same_listing(saved, show, config=reordered_cfg) is False

    fewer_sources_show = {**show, "sources": show["sources"][:2]}
    assert web.same_listing(saved, fewer_sources_show, config=config) is False


# ---- Multi-service Upgrades scanning ----


def _file_1080p_sdr(file_id: int, service_tag: str, code: str) -> dict:
    return {
        "id": file_id,
        "sceneName": f"FBI.{code}.1080p.{service_tag}.WEB-DL.DDP5.1.H.264-GRP.mkv",
        "path": f"/tv/FBI/FBI - {code}.mkv",
        "dateAdded": "2025-01-02T00:00:00Z",
        "releaseGroup": "GRP",
        "mediaInfo": {
            "resolution": "1920x1080",
            "videoCodec": "h264",
            "videoDynamicRange": "",
            "videoDynamicRangeType": "",
        },
    }


def test_multi_service_scan_upgrades_quality_and_service_priority_and_cache_invalidation(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}
    ep_s1 = _episode(101, 1, 1, file_info=_file_1080p_sdr(501, "BINGE", "S01E01"))
    ep_s7 = _episode(701, 7, 1, file_info=_file_1080p_sdr(507, "BINGE", "S07E01"))

    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: serie})
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [ep_s1, ep_s7])

    # 1) Cross-service quality upgrade (1080p BINGE -> 4K DV STAN) AND same-step service upgrade (1080p BINGE -> 1080p ATVP)
    active_config = _fbi_config(ladder="4K, then 1080p", upgrade_by_service_priority=True)
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: active_config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: active_config)

    track_calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        svc = page["service"]
        wanted = tuple(req["wanted"])
        track_calls.append((svc, wanted))
        out = []
        for code in wanted:
            s_num = int(code[1:3])
            e_num = int(code[4:6])
            if svc == "STAN" and code == "S01E01":
                out.append(
                    _track_part(
                        height=2160,
                        width=3840,
                        codec="HEVC",
                        range_="DV",
                        bitrate=16000,
                        season=s_num,
                        number=e_num,
                    )
                )
            else:
                out.append(
                    _track_part(
                        height=1080,
                        width=1920,
                        codec="AVC",
                        range_="SDR",
                        bitrate=9000,
                        season=s_num,
                        number=e_num,
                    )
                )
        return out

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    assert web.scan_upgrades_in(None, "") is True
    items = {i["episodeId"]: i for i in web.read_json(web.upgrades_file(""), {})["items"]}
    assert items[101]["service"] == "STAN"
    assert items[101]["upgrade_reason"] == "quality"
    assert items[101]["current_service"] == "BINGE"
    assert items[101]["betterStep"] == 1

    assert items[701]["service"] == "ATVP"
    assert items[701]["upgrade_reason"] == "service"
    assert items[701]["current_service"] == "BINGE"

    # Re-scanning with identical config uses upgrades_seen cache (zero extra list_tracks calls)
    track_calls.clear()
    assert web.scan_upgrades_in(None, "") is True
    assert track_calls == []

    # 2) Same-step service-priority upgrade on 1080p-only ladder where disk file is ALREADY step == 0!
    active_config = _fbi_config(ladder="1080p", upgrade_by_service_priority=True)
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [ep_s7])
    track_calls.clear()
    assert web.scan_upgrades_in(None, "") is True
    assert track_calls  # cache invalidated by ladder change
    items_1080 = {i["episodeId"]: i for i in web.read_json(web.upgrades_file(""), {})["items"]}
    assert items_1080[701]["service"] == "ATVP"
    assert items_1080[701]["upgrade_reason"] == "service"
    assert items_1080[701]["current_service"] == "BINGE"

    # 3) Disabled globally: skipped on 1080p ladder (step == 0) AND skipped on 4K ladder when same step
    active_config = _fbi_config(ladder="1080p", upgrade_by_service_priority=False)
    assert web.upgrade_candidates(active_config) == []
    assert web.scan_upgrades_in(None, "") is True
    assert web.read_json(web.upgrades_file(""), {})["items"] == []

    # 4) Disabled per-series (even when globally enabled): skipped!
    active_config = _fbi_config(
        ladder="1080p",
        upgrade_by_service_priority=True,
        show_overrides={"upgrade_by_service_priority": False},
    )
    assert web.upgrade_candidates(active_config) == []
    assert web.scan_upgrades_in(None, "") is True
    assert web.read_json(web.upgrades_file(""), {})["items"] == []

    # 5) Changing service_priority invalidates upgrades_seen cache and finds new priority winner
    active_config = _fbi_config(
        ladder="4K, then 1080p",
        priority=["BINGE", "ATVP", "PMTP", "STAN"],
        upgrade_by_service_priority=True,
    )
    track_calls.clear()
    assert web.scan_upgrades_in(None, "") is True
    # BINGE is rank 0, so 1080p BINGE on disk has no upgrade when only 1080p exists for S07E01
    assert web.read_json(web.upgrades_file(""), {})["items"] == []
    assert track_calls  # queried once and cached

    # Re-scan without change: cached -> 0 calls
    track_calls.clear()
    assert web.scan_upgrades_in(None, "") is True
    assert track_calls == []

    # Now flip priority so ATVP > BINGE -> cache invalidated by ladder_stamp -> finds ATVP service upgrade!
    active_config = _fbi_config(
        ladder="4K, then 1080p",
        priority=["ATVP", "BINGE", "PMTP", "STAN"],
        upgrade_by_service_priority=True,
    )
    track_calls.clear()
    assert web.scan_upgrades_in(None, "") is True
    assert track_calls  # re-queried after priority change!
    items_flipped = {i["episodeId"]: i for i in web.read_json(web.upgrades_file(""), {})["items"]}
    assert items_flipped[701]["service"] == "ATVP"
    assert items_flipped[701]["upgrade_reason"] == "service"
    assert items_flipped[701]["current_service"] == "BINGE"


def test_multi_source_all_probe_errors_report_failure_and_no_ladder_ranks_by_height_hdr_then_priority(
    tmp_path, monkeypatch
):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    # 1) All sources error during track probe -> finishes failed (rc == 1)
    config = _fbi_config()

    def failing_list(show, cfg, req, ladder=None, engine=None):
        raise EngineError(APIErrorCode.AUTH_FAILED, f"{req['service']} cookies expired")

    monkeypatch.setattr(sync, "list_tracks", failing_list)
    rc = sync.run_episodes(config, {}, [_episode(101, 1, 1)], manual=True, replace=False, kind="manual")
    assert rc == 1
    cards = _read_run_cards(sync)
    assert cards[0]["outcome"] == "failed"
    assert "cookies expired" in (cards[0].get("cause") or "")

    # 2) No ladder ("off"): highest resolution/HDR wins over service priority, priority breaks ties
    no_ladder_cfg = _fbi_config(ladder="off")

    def no_ladder_list(show, cfg, req, ladder=None, engine=None):
        svc = req["service"]
        if svc == "STAN":
            return [_track_part(height=2160, width=3840, codec="HEVC", range_="HDR10", bitrate=12000)]
        if svc == "ATVP":
            return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=10000)]
        if svc == "PMTP":
            return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=14000)]
        return []

    monkeypatch.setattr(sync, "list_tracks", no_ladder_list)
    ranked = sync.rank_episode_sources(
        no_ladder_cfg["series"][349464],
        _episode(101, 1, 1),
        no_ladder_cfg,
        tmp_path / "out",
    )
    assert [c["service"] for c in ranked] == ["STAN", "ATVP", "PMTP"]


def test_multi_service_scan_upgrades_uses_per_source_service_list_to_skip_absent_sources(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = _fbi_config(ladder="4K, then 1080p", upgrade_by_service_priority=True)
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}
    ep_s8 = _episode(801, 8, 1, file_info=_file_1080p_sdr(508, "BINGE", "S08E01"))
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: serie})
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [ep_s8])

    # Cached multi-service listing shows ATVP & STAN only have S01, while PMTP & BINGE have S08E01
    show = config["series"][349464]
    found = {
        "available": {801: {"service": "S08E01", "name": "Ep 1", "source": "PMTP"}},
        "titles": [{"key": "S08E01", "part": None, "name": "Ep 1", "service": "PMTP"}],
        "sources": {
            "ATVP": {
                "title": "t",
                "available": {},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
            "STAN": {
                "title": "t",
                "available": {},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
            "PMTP": {
                "title": "t",
                "available": {"801": {"service": "S08E01", "name": "Ep 1"}},
                "titles": [{"key": "S08E01", "part": None, "name": "Ep 1"}],
                "count": 1,
            },
            "BINGE": {
                "title": "t",
                "available": {"801": {"service": "S08E01", "name": "Ep 1"}},
                "titles": [{"key": "S08E01", "part": None, "name": "Ep 1"}],
                "count": 1,
            },
        },
    }
    web.keep_service_list(349464, show, found)

    asked_services: list[str] = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        asked_services.append(page["service"])
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", season=8, number=1)]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    assert web.scan_upgrades_in(None, "") is True
    assert set(asked_services) == {"PMTP", "BINGE"}
    items = {i["episodeId"]: i for i in web.read_json(web.upgrades_file(""), {})["items"]}
    assert items[801]["service"] == "PMTP"
    assert items[801]["upgrade_reason"] == "service"
    assert items[801]["current_service"] == "BINGE"
