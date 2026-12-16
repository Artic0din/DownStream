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
from downstream.web import quality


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
            part = _track_part(height=2160, width=3840, codec="HEVC", range_="DV", atmos=True)
            part["video"].extend(_track_part()["video"])
            return [part]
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

    limited = web.season_qualities({**show, "ladder": "1080p"}, serie, found, seasons={1}, pause=0)
    assert limited["1"]["video"] == "1080p AVC SDR"
    assert limited["1"]["by_service"]["STAN"]["video"] == "2160p HEVC DV"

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


# ---- Regression tests for Issue #274 review findings ----


def test_multi_source_combined_episodes_resolved_per_winning_candidate_and_fallthrough(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ep1 = _episode(101, 1, 1, title="Part 1")
    ep2 = _episode(102, 1, 2, title="Part 2")
    monkeypatch.setattr(sync, "sonarr_get", lambda endpoint, **kw: [ep1, ep2] if endpoint == "episode" else [])

    # 1a: Higher-priority ATVP combines E01+E02 (1080p), while winning STAN serves them separately (4K).
    show = {
        "file_name": "FBI",
        "ladder": "4K, then 1080p",
        "sources": [
            {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "episode_map": {"S01E01": "S01E01", "S01E02": "S01E01"},
            },
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
        ],
    }
    config = {"settings": {"service_priority": ["ATVP", "STAN"]}, "series": {349464: show}}

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda src, cfg, req, ladder=None, engine=None: (
            [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")]
            if req["service"] == "STAN"
            else [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]
        ),
    )
    imported: list[tuple[int, list[int] | None]] = []

    def fake_import(ep, out, replace, covered=None):
        imported.append((ep["id"], [m["id"] for m in covered] if covered else None))
        for f in list(out.glob("*.mkv")):
            f.unlink(missing_ok=True)

    monkeypatch.setattr(sync, "import_episode", fake_import)

    def fake_dl(req, run, backend=""):
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.{req['service']}.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.run_episodes(config, {}, [ep1, ep2], manual=True, replace=False, kind="manual")
    assert rc == 0
    # STAN won both separately; neither import should claim both episodes, and E02 must NOT be skipped.
    assert imported == [(101, None), (102, None)]

    # 1b: Combined STAN ranks first (4K) but download fails -> falls through to separate ATVP (1080p).
    show_fallthrough = {
        "file_name": "FBI",
        "ladder": "4K, then 1080p",
        "sources": [
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "episode_map": {"S01E01": "S01E01", "S01E02": "S01E01"},
            },
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
        ],
    }
    config_ft = {"settings": {"service_priority": ["STAN", "ATVP"]}, "series": {349464: show_fallthrough}}
    imported.clear()

    def fake_dl_fail_stan(req, run, backend=""):
        if req["service"] == "STAN":
            raise sync.JobFailed("STAN failed", "failed")
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.{req['service']}.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl_fail_stan)
    rc2 = sync.run_episodes(config_ft, {}, [ep1, ep2], manual=True, replace=False, kind="manual")
    assert rc2 == 0
    assert imported == [(101, None), (102, None)]

    # 1c: Separate STAN ranks first (4K) but fails -> falls through to combined ATVP (1080p) covering E01+E02.
    config_ft_comb = {"settings": {"service_priority": ["STAN", "ATVP"]}, "series": {349464: show}}
    imported.clear()
    rc3 = sync.run_episodes(config_ft_comb, {}, [ep1, ep2], manual=True, replace=False, kind="manual")
    assert rc3 == 0
    assert imported == [(101, [101, 102])]


def test_targeted_upgrade_replace_does_not_fallback_to_lower_quality_source(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()

    probed_services: list[str] = []

    def fake_list_tracks(show, cfg, req, ladder=None, engine=None):
        probed_services.append(req["service"])
        if req["service"] == "STAN":
            return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")]
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    attempted_downloads: list[str] = []

    def fake_dl(req, run, backend=""):
        attempted_downloads.append(req["service"])
        if req["service"] == "STAN":
            raise sync.JobFailed("STAN temporary outage", "failed")
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.S01E01.{req['service']}.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.run_episodes(
        config,
        {},
        [_episode(101, 1, 1)],
        manual=True,
        replace=True,
        kind="manual",
        target_service="STAN",
    )
    assert rc == 1
    assert probed_services == ["STAN"]
    assert attempted_downloads == ["STAN"]
    cards = _read_run_cards(sync)
    assert cards[-1]["outcome"] == "failed"
    assert cards[-1]["service"] == "STAN"


def test_fallthrough_resets_stale_card_numbering_and_retry_numbering_is_source_scoped(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = {
        "settings": {"service_priority": ["STAN", "ATVP"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                ],
            }
        },
    }

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda show, cfg, req, ladder=None, engine=None: (
            [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")]
            if req["service"] == "STAN"
            else [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]
        ),
    )

    def fake_find_by_title(src_show, ep):
        if src_show["service"] == "STAN":
            return {
                "available": {ep["id"]: {"service": "S01E99", "match": "title", "same": True}},
                "listed": {"S01E01", "S01E99"},
                "titled": set(),
            }
        return {
            "available": {ep["id"]: {"service": "S01E01", "match": "number"}},
            "listed": {"S01E01"},
            "titled": set(),
        }

    monkeypatch.setattr(sync, "find_by_title", fake_find_by_title)
    asked_pairs: list[tuple[str, str]] = []

    def fake_dl(req, run, backend=""):
        asked_pairs.append((req["service"], req["wanted"][0]))
        if req["service"] == "STAN":
            run.card["already_present"] = [{"reason": "already_present", "title": "stale"}]
            raise sync.JobFailed("STAN failed after remap", "failed")
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.ATVP.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.run_episodes(config, {}, [_episode(101, 1, 1)], manual=True, replace=False, kind="manual")
    assert rc == 0
    assert asked_pairs == [("STAN", "S01E99"), ("ATVP", "S01E01")]
    card = _read_run_cards(sync)[-1]
    assert card["service"] == "ATVP"
    assert card["serviceEpisode"] == "S01E01"
    assert "numbering" not in card
    assert "already_present" not in card

    # Scoped retry numbering survives retried_numbering + jobs._numbering and applies ONLY to matching source in sync().
    scoped_card = {
        "id": "r1",
        "episodeId": 101,
        "service": "STAN",
        "numbering": {
            "service": "STAN",
            "title": "https://www.stan.com.au/watch/fbi",
            "episode_map": {"S01E01": "S01E99"},
        },
    }
    monkeypatch.setattr(web, "last_attempts", lambda *a, **k: [scoped_card])
    retried = web.retried_numbering([101], "", "")
    assert retried == {
        "service": "STAN",
        "title": "https://www.stan.com.au/watch/fbi",
        "episode_map": {"S01E01": "S01E99"},
    }
    assert web.jobs._numbering(retried) == retried

    import shutil

    shutil.rmtree(sync.episode_folder(_episode(101, 1, 1)), ignore_errors=True)
    asked_pairs.clear()
    monkeypatch.setattr(sync, "find_by_title", None)
    rc_retry = sync.sync(config, {}, [_episode(101, 1, 1)], manual=True, kind="retry", numbering=retried)
    assert rc_retry == 0
    assert asked_pairs == [("STAN", "S01E99"), ("ATVP", "S01E01")]


def test_empty_track_response_uses_by_title_lookup_before_discarding_source(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                ],
            }
        },
    }

    def fake_find_by_title(src_show, ep):
        if src_show["service"] == "STAN":
            return {
                "available": {ep["id"]: {"service": "S01E13", "match": "title", "same": True}},
                "listed": {"S01E13"},
                "titled": set(),
            }
        return {
            "available": {ep["id"]: {"service": "S02E01", "match": "number"}},
            "listed": {"S02E01"},
            "titled": set(),
        }

    monkeypatch.setattr(sync, "find_by_title", fake_find_by_title)

    def fake_list_tracks(show, cfg, req, ladder=None, engine=None):
        svc, code = req["service"], req["wanted"][0]
        if svc == "STAN":
            return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")] if code == "S01E13" else []
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    downloaded: list[tuple[str, str]] = []

    def fake_dl(req, run, backend=""):
        downloaded.append((req["service"], req["wanted"][0]))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.{req['service']}.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.run_episodes(
        config, {}, [_episode(201, 2, 1, title="Special Op")], manual=True, replace=False, kind="manual"
    )
    assert rc == 0
    assert downloaded == [("STAN", "S01E13")]
    card = _read_run_cards(sync)[-1]
    assert card["service"] == "STAN"
    assert card["serviceEpisode"] == "S01E13"
    assert card["numbering"]["service"] == "STAN"
    assert card["numbering"]["episode_map"] == {"S02E01": "S01E13"}


def test_single_entry_sources_list_materializes_options_numbering_and_season_pages(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    show = {
        "service": "STAN",
        "title": "https://www.stan.com.au/watch/fbi",
        "file_name": "FBI",
        "sources": [
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "options": {"--quality": "720"},
                "service_options": {"--custom-flag": "yes"},
                "season_map": {2: 1},
                "season_pages": {3: {"url": "https://www.stan.com.au/watch/fbi-s3", "season": 1}},
            }
        ],
    }
    config = {"settings": {}, "series": {349464: show}}
    requests_sent: list[dict] = []

    def fake_dl(req, run, backend=""):
        requests_sent.append(dict(req))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.STAN.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.run_episodes(
        config,
        {},
        [_episode(201, 2, 4), _episode(301, 3, 2)],
        manual=True,
        replace=False,
        kind="manual",
    )
    assert rc == 0
    assert len(requests_sent) == 2
    assert requests_sent[0]["title_id"] == "https://www.stan.com.au/watch/fbi"
    assert requests_sent[0]["wanted"] == ["S01E04"]
    assert requests_sent[0]["quality"] == [720]
    assert requests_sent[0]["service_params"] == {"custom_flag": "yes"}
    assert requests_sent[1]["title_id"] == "https://www.stan.com.au/watch/fbi-s3"
    assert requests_sent[1]["wanted"] == ["S01E02"]
    assert requests_sent[1]["quality"] == [720]


def test_no_ladder_ranking_respects_request_video_constraints(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    show = {
        "file_name": "FBI",
        "ladder": "off",
        "sources": [
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "options": {"--quality": "720"}},
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
        ],
    }
    config = {"settings": {"service_priority": ["STAN", "ATVP"]}, "series": {349464: show}}

    def fake_list_tracks(src, cfg, req, ladder=None, engine=None):
        if req["service"] == "STAN":
            return [
                {
                    "video": [
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                        {"height": 720, "width": 1280, "codec": "AVC", "range": "SDR", "bitrate": 4000},
                    ],
                    "audio": [],
                    "subtitles": [],
                }
            ]
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", bitrate=9000)]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    ranked = sync.rank_episode_sources(show, _episode(101, 1, 1), config, tmp_path / "downloads" / "ep")
    assert [c["service"] for c in ranked] == ["ATVP", "STAN"]
    assert ranked[1]["track"]["height"] == 720


def test_cross_ladder_mapping_does_not_count_lone_dv_as_hybrid(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    hybrid_ladder = {
        "name": "Hybrid-4K",
        "steps": [
            {"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 2160},
            {"codec": "HEVC", "range": "DV", "min": 2160, "max": 2160},
            {"codec": "", "range": "", "min": 1080, "max": 1080},
        ],
    }
    any_4k_ladder = {
        "name": "Any-4K",
        "steps": [
            {"codec": "HEVC", "range": "", "min": 2160, "max": 2160},
            {"codec": "", "range": "", "min": 1080, "max": 1080},
        ],
    }
    stan_hybrid_ladder = {
        "name": "Stan-Hybrid",
        "steps": [
            {"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 2160},
            {"codec": "", "range": "", "min": 1080, "max": 1080},
        ],
    }
    show = {
        "file_name": "FBI",
        "ladder": "Hybrid-4K",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "ladder": "Any-4K"},
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "ladder": "Stan-Hybrid"},
        ],
    }
    config = {
        "quality_ladders": [hybrid_ladder, any_4k_ladder, stan_hybrid_ladder],
        "settings": {"service_priority": ["ATVP", "STAN"], "upgrade_by_service_priority": False},
        "series": {349464: show},
    }

    # ATVP has ONLY lone DV (no HDR10); STAN has BOTH DV + HDR10 (real HYBRID).
    def fake_list_tracks(src, cfg, req, ladder=None, engine=None):
        if req["service"] == "ATVP":
            return [
                {
                    "title": {"season": 1, "number": 1},
                    "video": [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 18000}],
                    "audio": [],
                    "subtitles": [],
                }
            ]
        return [
            {
                "title": {"season": 1, "number": 1},
                "video": [
                    {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 15000},
                    {"height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 14000},
                ],
                "audio": [],
                "subtitles": [],
            }
        ]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    # 1. Ranking in sync.py: STAN (true HYBRID -> step 1) beats higher-priority ATVP (lone DV -> step 2).
    ranked = sync.rank_episode_sources(show, _episode(101, 1, 1), config, tmp_path / "downloads" / "ep")
    assert [c["service"] for c in ranked] == ["STAN", "ATVP"]
    assert ranked[0]["step"] == 1
    assert ranked[1]["step"] == 2

    # 2. scan_upgrades_in in web.py: when only ATVP (lone DV) is attached beside an existing 2160p DV file,
    #    ATVP must NOT be counted as HYBRID (step 1) over the existing DV file (step 2).
    dv_file = {
        "id": 901,
        "sceneName": "FBI.S01E01.2160p.ATVP.WEB-DL.DV.HEVC-GRP.mkv",
        "dateAdded": "2025-01-01T00:00:00Z",
        "releaseGroup": "GRP",
        "mediaInfo": {
            "videoCodec": "x265",
            "videoDynamicRange": "HDR",
            "videoDynamicRangeType": "DV",
            "resolution": "3840x2160",
        },
    }
    lone_dv_config = {
        **config,
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "Hybrid-4K",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "ladder": "Any-4K"},
                    {"service": "PMTP", "title": "https://www.paramountplus.com/shows/fbi", "ladder": "Any-4K"},
                ],
            }
        },
    }
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: lone_dv_config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: lone_dv_config)
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI"}})
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [_episode(101, 1, 1, file_info=dv_file)])
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda src, cfg, req, ladder=None, engine=None: [
            {
                "title": {"season": 1, "number": 1},
                "video": [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 18000}],
                "audio": [],
                "subtitles": [],
            }
        ],
    )
    assert web.scan_upgrades_in(None, "") is True
    assert web.read_json(web.upgrades_file(""), {})["items"] == []


def test_post_download_no_upgrade_cache_skipped_after_partial_probe_failure(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                ],
            }
        },
    }

    def fake_dl(req, run, backend=""):
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.{req['service']}.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    # STAN throws transient error during probe; ATVP 1080p downloads -> must NOT write upgrades_seen "no upgrade".
    def fake_list_tracks_partial_fail(show, cfg, req, ladder=None, engine=None):
        if req["service"] == "STAN":
            raise EngineError(APIErrorCode.DOWNLOAD_ERROR, "STAN temporarily unavailable")
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks_partial_fail)
    rc = sync.run_episodes(config, {}, [_episode(101, 1, 1)], manual=True, replace=False, kind="manual")
    assert rc == 0
    seen_after_partial = web.read_json(web.upgrades_seen_file(""), {})
    assert "101" not in seen_after_partial

    # When ALL sources probe cleanly (STAN genuinely absent [], ATVP has 1080p), upgrades_seen IS written.
    def fake_list_tracks_clean(show, cfg, req, ladder=None, engine=None):
        if req["service"] == "STAN":
            return []
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks_clean)
    rc2 = sync.run_episodes(config, {}, [_episode(102, 1, 2)], manual=True, replace=False, kind="manual")
    assert rc2 == 0
    seen_after_clean = web.read_json(web.upgrades_seen_file(""), {})
    assert "102" in seen_after_clean and seen_after_clean["102"]["download"] is True


def test_upgrades_seen_invalidated_when_listing_remaps_episode_code(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = {
        "settings": {"service_priority": ["ATVP", "STAN"], "upgrade_by_service_priority": True},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                ],
            }
        },
    }
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}
    ep = _episode(101, 1, 1, file_info=_file_1080p_sdr(501, "ATVP", "S01E01"))
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: serie})
    monkeypatch.setattr(sync, "sonarr_get", lambda endpoint, **kw: [ep])

    show = config["series"][349464]
    listing_v1 = {
        "available": {101: {"service": "S01E01", "name": "Pilot", "source": "ATVP"}},
        "titles": [{"key": "S01E01", "part": None, "name": "Pilot", "service": "ATVP"}],
        "sources": {
            "ATVP": {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "available": {"101": {"service": "S01E01", "name": "Pilot"}},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
            "STAN": {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "available": {"101": {"service": "S01E01", "name": "Pilot"}},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
        },
    }
    web.keep_service_list(349464, show, listing_v1)

    asked: list[tuple[str, str]] = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        code = req["wanted"][0]
        asked.append((page["service"], code))
        if page["service"] == "STAN" and code == "S01E02":
            return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV", season=1, number=2)]
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", season=1, number=1)]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    # First scan caches no upgrade for (ATVP:S01E01, STAN:S01E01).
    assert web.scan_upgrades_in(None, "") is True
    assert len(asked) == 2
    assert web.read_json(web.upgrades_file(""), {})["items"] == []

    # Second scan with same listing hits cache (0 new calls).
    asked.clear()
    assert web.scan_upgrades_in(None, "") is True
    assert asked == []

    # Refreshed listing remaps STAN's episode 101 to S01E02 (which has 4K) -> invalidates cache and finds upgrade!
    listing_v2 = {
        **listing_v1,
        "sources": {
            **listing_v1["sources"],
            "STAN": {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "available": {"101": {"service": "S01E02", "match": "title", "same": True, "name": "Pilot"}},
                "titles": [{"key": "S01E02", "part": None, "name": "Pilot"}],
                "count": 1,
            },
        },
    }
    web.keep_service_list(349464, show, listing_v2)

    assert web.scan_upgrades_in(None, "") is True
    assert ("STAN", "S01E02") in asked
    items = web.read_json(web.upgrades_file(""), {})["items"]
    assert len(items) == 1 and items[0]["service"] == "STAN" and "2160p" in items[0]["better"]


def test_download_title_matches_preserves_combined_multi_source_service_list(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})

    ep1 = _episode(101, 1, 1, title="Pilot")
    ep2 = _episode(701, 7, 1, title="Abandoned")
    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda endpoint, **kw: [ep1, ep2] if endpoint == "episode" else (serie if endpoint == "series/42" else []),
    )

    # 1. When no combined entry exists yet, single-source title_matches must NOT write a single-source entry.
    monkeypatch.setattr(
        web,
        "list_titles",
        lambda src: [{"type": "episode", "season": 1, "number": 1, "name": "Pilot", "series_title": "FBI"}],
    )
    single_stan = {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"}
    res = web.title_matches(single_stan, ep1)
    assert 101 in res["available"]
    assert web.read_json(web.SERVICE_LISTS, {}) == {}

    # 2. When a combined multi-source entry exists, title_matches updates ONLY STAN's slice and keeps the combined entry.
    show = config["series"][349464]
    combined = {
        "available": {
            101: {"service": "S01E01", "name": "Pilot", "source": "STAN"},
            701: {"service": "S07E01", "name": "Abandoned", "source": "ATVP"},
        },
        "titles": [
            {"key": "S01E01", "part": None, "name": "Pilot", "service": "STAN"},
            {"key": "S07E01", "part": None, "name": "Abandoned", "service": "ATVP"},
        ],
        "sources": {
            "STAN": {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "available": {"101": {"service": "S01E01", "name": "Pilot"}},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
            "ATVP": {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "available": {"701": {"service": "S07E01", "name": "Abandoned"}},
                "titles": [{"key": "S07E01", "part": None, "name": "Abandoned"}],
                "count": 1,
            },
        },
    }
    web.keep_service_list(349464, show, combined, qualities={"1": {"service": "STAN", "video": "2160p HEVC DV"}})

    monkeypatch.setattr(
        web,
        "list_titles",
        lambda src: [
            {"type": "episode", "season": 1, "number": 1, "name": "Pilot", "series_title": "FBI"},
            {"type": "episode", "season": 1, "number": 2, "name": "Second", "series_title": "FBI"},
        ],
    )
    web.title_matches(single_stan, ep1)

    saved = web.read_json(web.SERVICE_LISTS, {})["349464"]
    assert web.same_listing(saved, show, config=config) is True
    assert saved["qualities"]["1"]["service"] == "STAN"
    assert saved["sources"]["STAN"]["count"] == 2
    assert saved["sources"]["ATVP"]["count"] == 1
    assert "701" in saved["available"]


def test_api_probe_normalizes_nested_sources_season_map_keys_to_int(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    config = _fbi_config()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})
    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda endpoint, **kw: (
            [_episode(201, 2, 1, title="Season Two Opener")]
            if endpoint == "episode"
            else (serie if endpoint == "series/42" else [])
        ),
    )

    seen_maps: dict[str, dict] = {}

    def fake_list_titles(src_show):
        seen_maps[src_show["service"]] = dict(src_show.get("season_map") or {})
        season_num = 1 if src_show["service"] == "STAN" else 3
        return [{"type": "episode", "season": season_num, "number": 1, "name": "Season Two Opener"}]

    monkeypatch.setattr(web, "list_titles", fake_list_titles)

    body = {
        "show": {
            "service": "STAN",
            "title": "https://www.stan.com.au/watch/fbi",
            "season_map": {"2": 1},
            "sources": [
                {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "season_map": {"2": 1}},
                {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "season_map": {"2": 3}},
            ],
        },
        "seriesId": 42,
        "title": "FBI",
    }
    resp = asyncio.run(web.probe(SimpleNamespace(json=AsyncMock(return_value=body))))
    data = json.loads(resp.body)
    assert seen_maps["STAN"] == {2: 1}
    assert seen_maps["ATVP"] == {2: 3}
    assert data["sources"]["STAN"]["available"]["201"]["service"] == "S01E01"
    assert data["sources"]["ATVP"]["available"]["201"]["service"] == "S03E01"


def test_two_title_urls_on_same_service_do_not_clobber_each_other(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    url1 = "https://www.stan.com.au/watch/show-part-1"
    url2 = "https://www.stan.com.au/watch/show-part-2"
    show = {
        "file_name": "Split Show",
        "ladder": "4K, then 1080p",
        "sources": [
            {"service": "STAN", "title": url1},
            {"service": "STAN", "title": url2, "season_map": {2: 1}},
        ],
    }
    config = {"settings": {"service_priority": ["STAN"]}, "series": {349464: show}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})

    ep1 = _episode(101, 1, 1, title="First", file_info=_file_1080p_sdr(501, "STAN", "S01E01"))
    ep2 = _episode(201, 2, 1, title="Second", file_info=_file_1080p_sdr(502, "STAN", "S02E01"))
    serie = {"id": 42, "tvdbId": 349464, "title": "Split Show"}
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: serie})
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda endpoint, **kw: [ep1, ep2] if endpoint == "episode" else (serie if endpoint == "series/42" else []),
    )

    def fake_list_titles(src_show):
        if str(src_show["title"]) == url1:
            return [{"type": "episode", "season": 1, "number": 1, "name": "First", "series_title": "Split Show"}]
        return [{"type": "episode", "season": 1, "number": 1, "name": "Second", "series_title": "Split Show"}]

    monkeypatch.setattr(web, "list_titles", fake_list_titles)

    found = web.probe_series(show, 42, "Split Show")
    assert set(found["sources"]) == {f"STAN:{url1}", f"STAN:{url2}"}
    assert 101 in found["sources"][f"STAN:{url1}"]["available"]
    assert 201 in found["sources"][f"STAN:{url2}"]["available"]

    asked_urls: list[tuple[str, str]] = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        asked_urls.append((str(page["title"]), req["wanted"][0]))
        return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV", season=1, number=1)]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    qualities = web.season_qualities(show, serie, found)
    assert qualities is not None
    assert set(qualities) == {"1", "2"}
    assert "2160p" in qualities["1"]["video"]
    assert "2160p" in qualities["2"]["video"]

    web.keep_service_list(349464, show, found, qualities=qualities)
    asked_urls.clear()
    assert web.scan_upgrades_in(None, "") is True
    assert (url1, "S01E01") in asked_urls
    assert (url2, "S01E01") in asked_urls
    items = {i["episodeId"]: i for i in web.read_json(web.upgrades_file(""), {})["items"]}
    assert set(items) == {101, 201}


def test_combined_sibling_locks_do_not_deadlock_between_concurrent_durable_jobs(tmp_path, monkeypatch):
    # Finding 1: two durable jobs for E01 and E02 in a combined file must NEVER deadlock acquiring sibling locks.
    import threading

    from downstream.web import jobs

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ep1 = _episode(101, 1, 1, title="Part 1")
    ep2 = _episode(102, 1, 2, title="Part 2")
    monkeypatch.setattr(sync, "sonarr_get", lambda endpoint, **kw: [ep1, ep2] if endpoint == "episode" else [])

    config = {
        "settings": {"service_priority": ["STAN", "ATVP"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "episode_map": {"S01E02": "S01E01"},
                    },
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                ],
            }
        },
    }

    store = sync.job_store()
    store.admit(jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 101),), {}), job_id="job-e1")
    store.admit(jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 102),), {}), job_id="job-e2")

    # Barrier guarantees BOTH threads hold their own base episode_lock before expanding into the combined sibling lock.
    barrier = threading.Barrier(2, timeout=5)
    seen_threads: set[int] = set()
    seen_lock = threading.Lock()

    def fake_list_tracks(show, cfg, req, ladder=None, engine=None):
        tid = threading.get_ident()
        wait_here = False
        with seen_lock:
            if tid not in seen_threads:
                seen_threads.add(tid)
                wait_here = True
        if wait_here:
            barrier.wait()
        if req["service"] == "STAN":
            return [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")]
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    downloads: list[tuple[str, str]] = []
    dl_lock = threading.Lock()

    def fake_dl(req, run, backend=""):
        with dl_lock:
            downloads.append((req["service"], req["wanted"][0]))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.STAN.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    results: dict[str, int] = {}
    errors: list[BaseException] = []

    def worker(batch_id: str, ep: dict) -> None:
        try:
            results[batch_id] = sync.run_episodes(
                config, {}, [ep], manual=True, replace=False, kind="manual", batch=batch_id
            )
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("job-e1", ep1))
    t2 = threading.Thread(target=worker, args=("job-e2", ep2))
    t1.start()
    t2.start()
    t1.join(timeout=8)
    t2.join(timeout=8)

    assert not t1.is_alive() and not t2.is_alive(), "Concurrent durable jobs deadlocked on combined sibling locks"
    assert errors == []
    assert results == {"job-e1": 0, "job-e2": 0}
    assert len(downloads) == 1
    assert downloads[0] == ("STAN", "S01E01")
    assert store.get_job("job-e1").children[0].state == "completed"
    assert store.get_job("job-e2").children[0].state == "completed"


def test_combined_coverage_persisted_before_submit_cleared_on_fallthrough_and_resumed(tmp_path, monkeypatch):
    # Finding 2: persist selected source + covered episode IDs BEFORE submitting; release on fallthrough;
    # restore both source and all covered episode IDs on mid-transfer restart.
    from downstream.web import jobs

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ep1 = _episode(101, 1, 1, title="Part 1")
    ep2 = _episode(102, 1, 2, title="Part 2")
    monkeypatch.setattr(sync, "sonarr_get", lambda endpoint, **kw: [ep1, ep2] if endpoint == "episode" else [])

    stan_url = "https://www.stan.com.au/watch/fbi"
    atvp_url = "https://tv.apple.com/show/fbi"
    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "ATVP", "title": atvp_url},
                    {"service": "STAN", "title": stan_url, "episode_map": {"S01E02": "S01E01"}},
                ],
            }
        },
    }

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda show, cfg, req, ladder=None, engine=None: (
            [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")]
            if req["service"] == "STAN"
            else [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]
        ),
    )

    store = sync.job_store()

    # Part A: STAN (combined E01+E02) claims BEFORE submit, fails, falls through to ATVP (non-combined) -> claim cleared.
    store.admit(
        jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 101), jobs.episode_item(None, 102)), {}),
        job_id="batch-fallthrough",
    )
    observed_during_submit: list[tuple[str, tuple[str, ...], str | None, str | None]] = []

    def fake_dl_fallthrough(req, run, backend=""):
        child = store.get_job("batch-fallthrough").find_child("sonarr:101")
        observed_during_submit.append((req["service"], child.covered_items, child.attempt_service, child.attempt_title))
        if req["service"] == "STAN":
            raise sync.JobFailed("STAN transfer failed", "failed")
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.ATVP.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl_fallthrough)
    rc = sync.run_episodes(config, {}, [ep1], manual=True, replace=False, kind="manual", batch="batch-fallthrough")
    assert rc == 0
    assert observed_during_submit == [
        ("STAN", ("sonarr:101", "sonarr:102"), "STAN", stan_url),
        ("ATVP", (), "ATVP", atvp_url),
    ]
    job_ft = store.get_job("batch-fallthrough")
    assert job_ft.find_child("sonarr:101").state == "completed"
    assert job_ft.find_child("sonarr:101").covered_items == ()
    assert job_ft.find_child("sonarr:102").state == "waiting"

    # Part B: Mid-transfer restart resumes persisted STAN source AND imports ALL covered episode IDs [101, 102].
    store.complete_child("batch-fallthrough", "sonarr:102")
    sync.imported_at.clear()
    admitted = store.admit(
        jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 101), jobs.episode_item(None, 102)), {}),
        job_id="batch-resume",
    )
    assert admitted.outcome == "added"
    store.claim_episodes("batch-resume", "sonarr:101", [101, 102], service="STAN", title=stan_url)
    store.start_child_attempt("batch-resume", "sonarr:101", "engine-job-42", backend="")

    out_dir = sync.episode_folder(ep1)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "FBI.S01E01.STAN.mkv").write_bytes(b"video")

    imported_calls: list[tuple[list[int], str]] = []
    monkeypatch.setattr(
        sync,
        "import_episode",
        lambda ep, out, replace=False, covered=None: imported_calls.append(
            ([m["id"] for m in (covered or [ep])], out.name)
        ),
    )
    monkeypatch.setattr(sync, "resume_durable_attempt", lambda run, batch, child, backend: "downloaded")
    monkeypatch.setattr(sync, "run_job_retrying", lambda *a, **k: pytest.fail("must observe, not re-submit"))

    rc_res = sync.run_episodes(config, {}, [ep1, ep2], manual=True, replace=False, kind="manual", batch="batch-resume")
    assert rc_res == 0
    assert imported_calls == [([101, 102], out_dir.name)]
    job_res = store.get_job("batch-resume")
    assert job_res.find_child("sonarr:101").state == "completed"
    assert job_res.find_child("sonarr:102").state == "completed"


def test_resume_pending_submission_prefers_submission_source_over_stale_attempt_source(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from downstream.web import jobs

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ep1 = _episode(101, 1, 1, title="Pilot")
    monkeypatch.setattr(sync, "sonarr_get", lambda endpoint, **kw: [ep1] if endpoint == "episode" else [])

    stan_url = "https://www.stan.com.au/watch/fbi"
    atvp_url = "https://tv.apple.com/show/fbi"
    config = {
        "settings": {"service_priority": ["STAN", "ATVP"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "STAN", "title": stan_url},
                    {"service": "ATVP", "title": atvp_url},
                ],
            }
        },
    }

    store = sync.job_store()
    batch = "batch-sub-resume"
    assert (
        store.admit(jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 101),), {}), job_id=batch).outcome
        == "added"
    )
    out_dir = sync.episode_folder(ep1)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "FBI.S01E01.ATVP.mkv").write_bytes(b"video")

    # Pre-existing stale attempt source must not override a newer pending submission on resume.
    store.set_child_source(batch, "sonarr:101", "STAN", stan_url)
    store.set_child_submission(
        batch,
        "sonarr:101",
        jobs.Submission(
            "", "ATVP", atvp_url, str(out_dir), ("S01E01",), datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        ),
    )

    resumed_services: list[str] = []

    def fake_resume(run, batch_id, child, backend):
        resumed_services.append(run.card["service"])
        return "downloaded"

    monkeypatch.setattr(sync, "resume_durable_attempt", fake_resume)
    monkeypatch.setattr(sync, "import_episode", lambda ep, out, replace=False, covered=None: None)
    monkeypatch.setattr(sync, "run_job_retrying", lambda *a, **k: pytest.fail("must observe, not re-submit"))

    rc = sync.run_episodes(config, {}, [ep1], manual=True, replace=False, kind="manual", batch=batch)
    assert rc == 0
    assert resumed_services == ["ATVP"]


def test_strict_replacement_filters_after_season_page_resolution(tmp_path, monkeypatch):
    # Finding 3: strict replacement (replace=True, target_service=...) filters against resolved season_page service.
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    sbs_url = "https://www.sbs.com.au/ondemand/tv-series/fbi-s2"
    show = {
        "file_name": "FBI",
        "ladder": "4K, then 1080p",
        "sources": [
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "season_pages": {2: {"url": sbs_url, "service": "SBS", "season": 1}},
            },
            {"service": "BINGE", "title": "https://binge.com.au/shows/fbi"},
        ],
    }
    config = {"settings": {"service_priority": ["STAN", "BINGE", "SBS"]}, "series": {349464: show}}
    ep_s2 = _episode(201, 2, 1, title="Season 2 Opener")

    probed: list[tuple[str, str]] = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        probed.append((page["service"], str(page["title"])))
        return [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    # Targeting SBS (season 2's effective season_page service) MUST include and rank that page.
    ranked_sbs = sync.rank_episode_sources(
        show, ep_s2, config, tmp_path / "downloads" / "s2", target_service="SBS", strict_target=True
    )
    assert [(c["service"], str(c["show"]["title"]), c["service_sxxeyy"]) for c in ranked_sbs] == [
        ("SBS", sbs_url, "S01E01")
    ]
    assert probed == [("SBS", sbs_url)]

    # Targeting STAN strictly on Season 2 MUST NOT match the source whose Season 2 page resolves to SBS.
    probed.clear()
    ranked_stan = sync.rank_episode_sources(
        show, ep_s2, config, tmp_path / "downloads" / "s2", target_service="STAN", strict_target=True
    )
    assert ranked_stan == []
    assert probed == []


def test_cdm_refusal_materializes_single_entry_sources_list(tmp_path, monkeypatch):
    # Finding 4: cdm_refusal must materialize 1-entry `sources` lists before collecting services & season_pages.
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ep_s1 = _episode(101, 1, 1)
    ep_s2 = _episode(201, 2, 1)
    monkeypatch.setattr(sync, "chosen_episodes", lambda ids: [ep_s1 if 101 in ids else ep_s2])
    monkeypatch.setattr(
        sync,
        "no_cdm",
        lambda svc, cfg, engine=None: f"No CDM for {svc}" if svc in ("NF", "SBS") else "",
    )

    # Case 1: 1-entry sources list without top-level `service` -> missing CDM on NF is refused.
    cfg_missing = {
        "settings": {},
        "series": {
            349464: {
                "sources": [
                    {
                        "service": "NF",
                        "title": "https://www.netflix.com/title/123",
                        "season_pages": {2: {"url": "https://sbs/s2", "service": "SBS"}},
                    }
                ]
            }
        },
    }
    monkeypatch.setattr(web, "read_config", lambda *a, **k: cfg_missing)
    assert web.cdm_refusal([101]) == "No CDM for NF"
    assert web.cdm_refusal([201]) == "No CDM for SBS"

    # Case 2: per-source `--cdm` option inside the 1-entry sources list satisfies CDM check.
    cfg_ok = {
        "settings": {},
        "series": {
            349464: {
                "sources": [
                    {
                        "service": "NF",
                        "title": "https://www.netflix.com/title/123",
                        "options": {"--cdm": "local-cdm"},
                    }
                ]
            }
        },
    }
    monkeypatch.setattr(web, "read_config", lambda *a, **k: cfg_ok)
    assert web.cdm_refusal([101]) == ""


def test_scoped_retry_numbering_applies_to_resolved_season_page_and_title_safety(tmp_path, monkeypatch):
    # Finding 5: scoped retry numbering matches resolved season_page (service, title) AND bypasses title-safety check.
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    sbs_url = "https://www.sbs.com.au/ondemand/tv-series/fbi-s2"
    config = {
        "settings": {"service_priority": ["STAN", "BINGE"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "season_pages": {2: {"url": sbs_url, "service": "SBS", "season": 1}},
                    },
                    {"service": "BINGE", "title": "https://binge.com.au/shows/fbi"},
                ],
            }
        },
    }

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, ladder=None, engine=None: (
            [_track_part(height=2160, width=3840, codec="HEVC", range_="DV")]
            if page["service"] == "SBS"
            else [_track_part(height=1080, width=1920, codec="AVC", range_="SDR")]
        ),
    )

    # Listing reports S01E03 belongs to a DIFFERENT episode -> wrong_number would block UNLESS title-safety sees override.
    monkeypatch.setattr(
        sync,
        "find_by_title",
        lambda src_show, ep: {
            "available": {999: {"service": "S01E03", "match": "title", "same": True}},
            "listed": {"S01E01", "S01E03"},
            "titled": {"S01E03"},
        },
    )

    asked: list[tuple[str, str, str]] = []

    def fake_dl(req, run, backend=""):
        asked.append((req["service"], req["title_id"], req["wanted"][0]))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"FBI.{req['wanted'][0]}.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    # Scoped to resolved season_page (SBS, sbs_url) with episode_offset=2 -> S02E01 becomes S01E03 on SBS and downloads.
    rc = sync.sync(
        config,
        {},
        [_episode(201, 2, 1)],
        manual=True,
        kind="retry",
        numbering={"service": "SBS", "title": sbs_url, "episode_offset": 2},
    )
    assert rc == 0
    assert asked == [("SBS", sbs_url, "S01E03")]

    # Scoped to parent source (STAN, main URL) must NOT leak onto Season 2's resolved SBS page.
    asked.clear()
    monkeypatch.setattr(sync, "find_by_title", None)
    rc2 = sync.sync(
        config,
        {},
        [_episode(202, 2, 2)],
        manual=True,
        kind="retry",
        numbering={
            "service": "STAN",
            "title": "https://www.stan.com.au/watch/fbi",
            "episode_map": {"S02E02": "S01E99"},
        },
    )
    assert rc2 == 0
    assert asked == [("SBS", sbs_url, "S01E02")]


def test_no_ladder_ranking_honors_exact_vbitrate_option(tmp_path, monkeypatch):
    # Finding 6: exact --vbitrate filters tracks (including HYBRID DV exemption) in no-ladder ranking.
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    show = {
        "file_name": "FBI",
        "ladder": "off",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "options": {"--vbitrate": 5000}},
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
        ],
    }
    config = {"settings": {"service_priority": ["ATVP", "STAN"]}, "series": {349464: show}}

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        if page["service"] == "ATVP":
            return [
                {
                    "video": [
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 15000},
                        {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 5000},
                    ]
                }
            ]
        return [{"video": [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "SDR", "bitrate": 12000}]}]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    ranked = sync.rank_episode_sources(show, _episode(101, 1, 1), config, tmp_path / "downloads" / "ep")
    assert [c["service"] for c in ranked] == ["STAN", "ATVP"]
    assert ranked[1]["track"]["height"] == 1080
    assert ranked[1]["track"]["bitrate"] == 5000

    # HYBRID mode keeps DV track for RPU metadata when HDR10 base matches exact vbitrate, else drops all.
    hybrid_parts = [
        {
            "video": [
                {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 6000},
                {"height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 8000},
            ]
        }
    ]
    kept = quality.filter_parts_for_request(hybrid_parts, {"range": ["HYBRID"], "vbitrate": 8000})
    assert {t["range"] for t in kept[0]["video"]} == {"DV", "HDR10"}
    missed = quality.filter_parts_for_request(hybrid_parts, {"range": ["HYBRID"], "vbitrate": 9000})
    assert missed[0]["video"] == []


def test_cross_ladder_ranking_uses_effective_selected_track_not_unrelated_step_tracks(tmp_path, monkeypatch):
    # Finding 7: a source whose own non-HYBRID ladder step selects 2160p SDR (highest bitrate) must map to SDR
    # on shared_ladder, NOT HYBRID from unrelated lower-bitrate DV/HDR10 tracks in the same broad step.
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    shared_ladder = {
        "name": "Shared-Hybrid",
        "steps": [
            {"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 2160},
            {"codec": "HEVC", "range": "HDR10", "min": 2160, "max": 2160},
            {"codec": "HEVC", "range": "SDR", "min": 2160, "max": 2160},
        ],
    }
    broad_ladder = {
        "name": "Broad-4K",
        "steps": [{"codec": "HEVC", "range": "", "min": 1080, "max": 2160}],
    }
    show = {
        "file_name": "FBI",
        "ladder": "Shared-Hybrid",
        "sources": [
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "ladder": "Broad-4K"},
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
        ],
    }
    config = {
        "quality_ladders": [shared_ladder, broad_ladder],
        "settings": {"service_priority": ["STAN", "ATVP"], "upgrade_by_service_priority": False},
        "series": {349464: show},
    }

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        if page["service"] == "STAN":
            return [
                {
                    "title": {"season": 1, "number": 1},
                    "video": [
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "SDR", "bitrate": 20000},
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 12000},
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 15000},
                    ],
                }
            ]
        return [
            {
                "title": {"season": 1, "number": 1},
                "video": [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 14000}],
            }
        ]

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    # STAN's Broad-4K selects 2160p SDR (step 3 on Shared-Hybrid), so ATVP (2160p HDR10 -> step 2) wins!
    ranked = sync.rank_episode_sources(show, _episode(101, 1, 1), config, tmp_path / "downloads" / "ep")
    assert [c["service"] for c in ranked] == ["ATVP", "STAN"]
    assert ranked[0]["step"] == 2
    assert ranked[1]["step"] == 3

    # Same in web.scan_upgrades_in: an existing 2160p HDR10 file (step 2) must NOT be "upgraded" to STAN's Broad-4K SDR.
    hdr10_file = {
        "id": 902,
        "sceneName": "FBI.S01E01.2160p.ATVP.WEB-DL.HDR10.HEVC-GRP.mkv",
        "dateAdded": "2025-01-01T00:00:00Z",
        "releaseGroup": "GRP",
        "mediaInfo": {
            "videoCodec": "x265",
            "videoDynamicRange": "HDR",
            "videoDynamicRangeType": "HDR10",
            "resolution": "3840x2160",
        },
    }
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI"}})
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [_episode(101, 1, 1, file_info=hdr10_file)])
    assert web.scan_upgrades_in(None, "") is True
    assert web.read_json(web.upgrades_file(""), {})["items"] == []


def test_legacy_download_upgrades_seen_without_target_coordinates_is_cache_miss(tmp_path, monkeypatch):
    # Finding 8: legacy post-download upgrades_seen entries missing `target`/`targets` must NOT backfill and hit cache.
    from datetime import datetime, timedelta, timezone

    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    now = datetime.now(timezone.utc)
    added = (now + timedelta(minutes=30)).isoformat()

    # Single-source legacy entry without "target"
    single_show = {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "ladder": "4K, then 1080p"}
    single_cfg = {"settings": {}, "series": {349464: single_show}}
    ep_single = _episode(101, 1, 1, file_info={**_file_1080p_sdr(501, "STAN", "S01E01"), "dateAdded": added})
    ladder = sync.ladder_of(single_show, single_cfg)
    web.write_atomic(
        web.upgrades_seen_file(""),
        json.dumps(
            {
                "101": {
                    "checked": now.isoformat(),
                    "file": None,
                    "item": None,
                    "groups": "",
                    "ladder": sync.ladder_stamp(ladder, single_show, single_cfg, False),
                    "download": True,
                }
            }
        ),
    )
    asked: list[str] = []
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: single_cfg)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: single_cfg)
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI"}})
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [ep_single])
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, lad=None, engine=None: (
            asked.append(page["service"])
            or [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", season=1, number=1)]
        ),
    )
    assert web.scan_upgrades_in(None, "") is True
    assert asked == ["STAN"]

    # Multi-source legacy entry without "targets"
    multi_cfg = _fbi_config(priority=["ATVP", "STAN"])
    multi_show = multi_cfg["series"][349464]
    multi_show["sources"] = multi_show["sources"][:2]
    multi_lad = sync.series_ladder_of(multi_show, multi_cfg)
    web.write_atomic(
        web.upgrades_seen_file(""),
        json.dumps(
            {
                "101": {
                    "checked": now.isoformat(),
                    "file": None,
                    "item": None,
                    "groups": "",
                    "ladder": sync.ladder_stamp(multi_lad, multi_show, multi_cfg, False),
                    "download": True,
                }
            }
        ),
    )
    asked.clear()
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: multi_cfg)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: multi_cfg)
    assert web.scan_upgrades_in(None, "") is True
    assert sorted(asked) == ["BINGE", "STAN"]


def test_multi_source_upgrades_seen_targets_order_is_canonical(tmp_path, monkeypatch):
    # Finding 9: quality-ranked download targets (STAN before ATVP) match priority-ordered scan targets (ATVP before STAN).
    from datetime import datetime, timedelta

    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K, then 1080p",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                ],
            }
        },
    }

    # STAN has 4K (ranks #1) while ATVP is priority #1 (1080p) -> ranked_candidates order is [STAN, ATVP] != [ATVP, STAN].
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, lad=None, engine=None: (
            [_track_part(height=2160, width=3840, codec="HEVC", range_="DV", season=1, number=1)]
            if page["service"] == "STAN"
            else [_track_part(height=1080, width=1920, codec="AVC", range_="SDR", season=1, number=1)]
        ),
    )

    def fake_dl(req, run, backend=""):
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "FBI.S01E01.STAN.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.run_episodes(config, {}, [_episode(101, 1, 1)], manual=True, replace=False, kind="manual")
    assert rc == 0

    seen_after_dl = web.read_json(web.upgrades_seen_file(""), {})["101"]
    assert seen_after_dl["targets"] == [
        ["ATVP", "https://tv.apple.com/show/fbi", "S01E01"],
        ["STAN", "https://www.stan.com.au/watch/fbi", "S01E01"],
    ]

    # Now scan_upgrades_in sees the newly imported file -> MUST be a cache HIT (zero list_tracks calls).
    checked_dt = datetime.fromisoformat(seen_after_dl["checked"])
    ep_file = {
        **_file_1080p_sdr(501, "STAN", "S01E01"),
        "dateAdded": (checked_dt + timedelta(minutes=10)).isoformat(),
    }
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(sync, "sonarr_series", lambda ids: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI"}})
    monkeypatch.setattr(sync, "sonarr_get", lambda ep, **kw: [_episode(101, 1, 1, file_info=ep_file)])
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda *a, **k: pytest.fail("canonicalized targets should hit upgrades_seen cache"),
    )
    assert web.scan_upgrades_in(None, "") is True


def test_download_time_title_matches_does_not_merge_temporary_numbering_into_service_lists(tmp_path, monkeypatch):
    # Finding 11: temporary retry numbering must NOT overwrite the saved source's cached listing in service_lists.json.
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = _fbi_config(priority=["STAN", "ATVP"])
    show = config["series"][349464]
    show["sources"] = [
        {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
        {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
    ]
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(web, "_read_config_raw", lambda: config)
    monkeypatch.setattr(web, "tmdb_key", lambda: "")
    monkeypatch.setattr(web, "tvdb_titles", lambda tvdb: {})

    ep1 = _episode(101, 1, 1, title="Pilot")
    serie = {"id": 42, "tvdbId": 349464, "title": "FBI"}
    monkeypatch.setattr(
        sync,
        "sonarr_get",
        lambda endpoint, **kw: [ep1] if endpoint == "episode" else (serie if endpoint == "series/42" else []),
    )

    combined = {
        "available": {"101": {"service": "S01E01", "name": "Pilot"}},
        "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
        "local_titles": {},
        "titlesAgree": True,
        "sources": {
            "STAN": {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "available": {"101": {"service": "S01E01", "name": "Pilot"}},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
            "ATVP": {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "available": {"101": {"service": "S01E01", "name": "Pilot"}},
                "titles": [{"key": "S01E01", "part": None, "name": "Pilot"}],
                "count": 1,
            },
        },
    }
    web.keep_service_list(349464, show, combined)
    before_saved = web.read_json(web.SERVICE_LISTS, {})["349464"]

    # Temporary override numbering (season_offset=2) on STAN during retry download:
    temp_stan = {
        "service": "STAN",
        "title": "https://www.stan.com.au/watch/fbi",
        "season_offset": 2,
    }
    monkeypatch.setattr(
        web,
        "list_titles",
        lambda src: [
            {"type": "episode", "season": 3, "number": 1, "name": "Pilot", "series_title": "FBI"},
            {"type": "episode", "season": 3, "number": 2, "name": "Other", "series_title": "FBI"},
        ],
    )
    web.title_matches(temp_stan, ep1)

    after_saved = web.read_json(web.SERVICE_LISTS, {})["349464"]
    assert after_saved == before_saved
    assert after_saved["sources"]["STAN"]["available"]["101"]["service"] == "S01E01"


def test_cross_ladder_mapping_does_not_score_passed_over_lower_bitrate_track(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    shared_ladder = {
        "name": "Capped 1080p",
        "steps": [
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080, "max_kbps": 4000},
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
        ],
    }
    source_step = {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}
    selected = {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 6000}
    parts = [
        {
            "video": [
                {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 3000},
                selected,
            ]
        }
    ]
    mapped = quality.map_tracks_to_ladder(shared_ladder, parts, source_step=source_step, selected_track=selected)
    assert mapped is not None
    step, track = mapped
    assert step == 2
    assert track["bitrate"] == 6000


def test_source_scoped_retry_parts_override_does_not_leak_to_fallback_source(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                ],
            }
        },
    }
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, ladder=None, engine=None: [
            _track_part(height=1080, width=1920, codec="AVC", range_="SDR")
        ],
    )

    def fake_dl(req, run, backend=""):
        if req["service"] == "ATVP":
            raise sync.JobFailed("ATVP failed", error_code="DOWNLOAD_ERROR")
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "FBI.S01E01.mkv").write_bytes(b"single-file-video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.sync(
        config,
        {},
        [_episode(101, 1, 1)],
        manual=True,
        kind="retry",
        numbering={"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "parts": 2},
    )
    assert rc == 0
    cards = _read_run_cards(sync)
    assert cards and cards[-1]["service"] == "STAN" and cards[-1]["outcome"] == "downloaded"


def test_ladder_disabled_source_evaluated_by_request_constraints_in_upgrades(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    show = {
        "file_name": "FBI",
        "ladder": "4K, then 1080p",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "ladder": "off",
                "options": {"--quality": "720"},
            },
        ],
    }
    config = {
        "settings": {
            "service_priority": ["ATVP", "STAN"],
            "upgrade_by_service_priority": True,
            "upgrade_other_groups": True,
        },
        "series": {349464: show},
        "quality_ladders": quality.BUILTIN_LADDERS,
    }
    ep1 = _episode(
        101,
        1,
        1,
        file_info={
            "id": 5001,
            "path": "/tv/FBI/FBI.S01E01.1080p.ATVP.WEB-DL.mkv",
            "sceneName": "FBI.S01E01.1080p.ATVP.WEB-DL",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {"videoCodec": "h264", "videoBitDepth": 8, "resolution": "1920x1080"},
        },
    )
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(
        sync, "sonarr_series", lambda *a, **k: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI", "monitored": True}}
    )
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [ep1] if path == "episode" else [])
    monkeypatch.setattr(sync, "SETTINGS", {**sync.SETTINGS, "upgrade_other_groups": True})
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, ladder=None, engine=None: [
            {
                "title": {"season": 1, "number": 1},
                "video": (
                    [
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                        {"height": 720, "width": 1280, "codec": "AVC", "range": "SDR", "bitrate": 3000},
                    ]
                    if page["service"] == "STAN"
                    else [{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000}]
                ),
            }
        ],
    )
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)

    assert web.scan_upgrades_in(None, "") is True
    found = web.read_json(web.upgrades_file(""), {}).get("items") or []
    assert found == []


def test_secondary_sonarr_instance_config_overrides_per_source_ladder(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    config = {
        "series": {
            349464: {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "ladder": "1080p",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "ladder": "1080p"},
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "ladder": "1080p"},
                ],
            }
        },
        "quality_ladders": quality.BUILTIN_LADDERS,
    }
    inst = {"name": "4k", "url": "http://sonarr-4k", "quality_ladder": "4K, then 1080p"}
    inst_cfg = sync.instance_config(inst, config)
    mat = sync.sources.series_sources(inst_cfg["series"][349464])
    assert [m["ladder"] for m in mat] == ["4K, then 1080p", "4K, then 1080p"]


def test_multi_source_programmes_resolves_per_source_and_falls_through_on_unmatched(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = {
        "settings": {"service_priority": ["SBS", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "sources": [
                    {"service": "SBS", "title": "https://www.sbs.com.au/show/fbi", "programmes": True},
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                ],
            }
        },
    }

    def fake_programme_for(show, ep, cfg, manual=False):
        raise sync.Unmatched("Not on SBS")

    monkeypatch.setattr(sync, "programme_for", fake_programme_for)
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, ladder=None, engine=None: [
            _track_part(height=1080, width=1920, codec="AVC", range_="SDR")
        ],
    )
    downloaded: list[tuple[str, str, str]] = []

    def fake_dl(req, run, backend=""):
        downloaded.append((req["service"], req["title_id"], req["wanted"][0]))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "FBI.S01E01.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.sync(config, {}, [_episode(101, 1, 1)], manual=True)
    assert rc == 0
    assert downloaded == [("STAN", "https://www.stan.com.au/watch/fbi", "S01E01")]


def test_ladder_stamp_includes_effective_source_ladder_steps(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    show = {
        "ladder": "4K, then 1080p",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "ladder": "CustomStan"},
        ],
    }
    lad_4k = next(lad for lad in quality.BUILTIN_LADDERS if lad["name"] == "4K, then 1080p")
    cfg_before = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "quality_ladders": [
            *quality.BUILTIN_LADDERS,
            {"name": "CustomStan", "steps": [{"codec": "", "range": "DV", "min": 2160, "max": 0}]},
        ],
    }
    cfg_after = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "quality_ladders": [
            *quality.BUILTIN_LADDERS,
            {"name": "CustomStan", "steps": [{"codec": "", "range": "SDR", "min": 720, "max": 720}]},
        ],
    }
    assert sync.ladder_stamp(lad_4k, show, cfg_before) != sync.ladder_stamp(lad_4k, show, cfg_after)


def test_order_changed_checks_source_owned_numbering(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    show = {
        "sonarr_order": "official",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "season_map": {1: 2}},
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
        ],
    }
    serie = {"title": "FBI", "seasonType": "dvd"}
    reason = sync.order_changed(show, serie)
    assert "dvd order" in reason and "aired order" in reason


def test_secondary_sonarr_instance_config_preserves_service_options_on_sources(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    config = {
        "series": {
            349464: {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "sources": [
                    {
                        "service": "ATVP",
                        "title": "https://tv.apple.com/show/fbi",
                        "service_options": {"--region": "au"},
                    },
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "service_options": {"--stan-flag": "1"},
                    },
                ],
                "sonarrs": {
                    "4k": {
                        "service_options": {"--profile": "uhd"},
                    }
                },
            }
        },
        "quality_ladders": quality.BUILTIN_LADDERS,
    }
    inst = {"name": "4k", "url": "http://sonarr-4k", "quality_ladder": "4K, then 1080p"}
    inst_cfg = sync.instance_config(inst, config)
    mat = sync.sources.series_sources(inst_cfg["series"][349464])
    by_svc = {m["service"]: m for m in mat}
    assert by_svc["ATVP"]["service_options"] == {"--region": "au", "--profile": "uhd"}
    assert by_svc["STAN"]["service_options"] == {"--stan-flag": "1"}


def test_multi_source_upgrades_skip_divergent_source_ladders_without_shared_ladder(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ladders = [
        {"name": "720p-only", "steps": [{"codec": "", "range": "", "min": 720, "max": 720}]},
        {"name": "1080p-only", "steps": [{"codec": "", "range": "", "min": 1080, "max": 1080}]},
    ]
    show = {
        "file_name": "FBI",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "ladder": "720p-only"},
            {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi", "ladder": "1080p-only"},
        ],
    }
    config = {
        "settings": {"service_priority": ["ATVP", "STAN"], "upgrade_by_service_priority": True},
        "series": {349464: show},
        "quality_ladders": ladders,
    }
    ep1 = _episode(
        101,
        1,
        1,
        file_info={
            "id": 5001,
            "path": "/tv/FBI/FBI.S01E01.1080p.STAN.WEB-DL.mkv",
            "sceneName": "FBI.S01E01.1080p.STAN.WEB-DL",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {"videoCodec": "h264", "videoBitDepth": 8, "resolution": "1920x1080"},
        },
    )
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(
        sync, "sonarr_series", lambda *a, **k: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI", "monitored": True}}
    )
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [ep1] if path == "episode" else [])
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)

    assert web.upgrade_candidates(config) == []
    assert web.scan_upgrades_in(None, "") is True
    assert (web.read_json(web.upgrades_file(""), {}).get("items") or []) == []


def test_multi_source_upgrades_compare_release_group_against_winning_source(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    show = {
        "file_name": "FBI",
        "ladder": "4K, then 1080p",
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/fbi", "options": {"--tag": "APPLE"}},
            {"service": "DSNP", "title": "https://www.disneyplus.com/series/fbi", "options": {"--tag": "DISNEY"}},
        ],
    }
    config = {
        "settings": {
            "service_priority": ["ATVP", "DSNP"],
            "upgrade_by_service_priority": True,
            "upgrade_other_groups": True,
        },
        "series": {349464: show},
        "quality_ladders": quality.BUILTIN_LADDERS,
    }
    ep_own = _episode(
        101,
        1,
        1,
        file_info={
            "id": 6001,
            "path": "/tv/FBI/FBI.S01E01.2160p.DSNP.WEB-DL-DISNEY.mkv",
            "sceneName": "FBI.S01E01.2160p.DSNP.WEB-DL-DISNEY",
            "releaseGroup": "DISNEY",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {
                "videoCodec": "hevc",
                "videoBitDepth": 10,
                "videoDynamicRange": "HDR",
                "videoDynamicRangeType": "DV",
                "resolution": "3840x2160",
            },
        },
    )
    ep_foreign = _episode(
        102,
        1,
        2,
        file_info={
            "id": 6002,
            "path": "/tv/FBI/FBI.S01E02.2160p.DSNP.WEB-DL-FOREIGN.mkv",
            "sceneName": "FBI.S01E02.2160p.DSNP.WEB-DL-FOREIGN",
            "releaseGroup": "FOREIGN",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {
                "videoCodec": "hevc",
                "videoBitDepth": 10,
                "videoDynamicRange": "HDR",
                "videoDynamicRangeType": "DV",
                "resolution": "3840x2160",
            },
        },
    )
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(
        sync, "sonarr_series", lambda *a, **k: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI", "monitored": True}}
    )
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [ep_own, ep_foreign] if path == "episode" else [])
    monkeypatch.setattr(sync, "SETTINGS", {**sync.SETTINGS, "upgrade_other_groups": True})
    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, ladder=None, engine=None: [
            {
                "title": {"season": 1, "number": n},
                "video": (
                    [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}]
                    if page["service"] == "DSNP"
                    else [{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000}]
                ),
            }
            for n in (1, 2)
        ],
    )
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)

    assert web.scan_upgrades_in(None, "") is True
    found = web.read_json(web.upgrades_file(""), {}).get("items") or []
    assert [i["episodeId"] for i in found] == [102]
    assert found[0]["service"] == "DSNP"
    assert found[0]["group"] == "FOREIGN"


def test_multi_source_probe_resolves_title_correction_before_ranking(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ladders = [{"name": "4K-only", "steps": [{"codec": "", "range": "", "min": 2160, "max": 0}]}]
    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K-only",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                ],
            }
        },
        "quality_ladders": ladders,
    }
    ep = _episode(201, 2, 1, title="The Real Episode")

    def fake_find_by_title(show, episode):
        if show["service"] == "ATVP":
            return {
                "listed": {"S02E01", "S01E13"},
                "available": {201: {"service": "S01E13", "match": "title", "same": True}},
                "titled": set(),
                "number_conflicts": set(),
            }
        return {"listed": set(), "available": {}, "titled": set(), "number_conflicts": set()}

    monkeypatch.setattr(sync, "find_by_title", fake_find_by_title)
    probed = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        code = req["wanted"][0]
        probed.append((page["service"], code))
        if page["service"] == "ATVP" and code == "S01E13":
            return [
                {
                    "title": {"season": 1, "number": 13},
                    "video": [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}],
                }
            ]
        if page["service"] == "ATVP" and code == "S02E01":
            return [
                {
                    "title": {"season": 2, "number": 1},
                    "video": [{"height": 720, "width": 1280, "codec": "AVC", "range": "SDR", "bitrate": 3000}],
                }
            ]
        return []

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)
    downloaded = []

    def fake_dl(req, run, backend=""):
        downloaded.append((req["service"], req["wanted"][0]))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "FBI.S02E01.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.sync(config, {}, [ep], manual=True)
    assert rc == 0
    assert downloaded == [("ATVP", "S01E13")]
    assert ("ATVP", "S02E01") not in probed
    assert ("ATVP", "S01E13") in probed

    # When listing says S02E02 belongs to another episode and no other source has it, fail without probing tracks.
    probed.clear()
    downloaded.clear()
    sync.title_matches.clear()
    ep_conflict = _episode(202, 2, 2, title="Missing Episode")
    monkeypatch.setattr(
        sync,
        "find_by_title",
        lambda show, episode: (
            {
                "listed": {"S02E02"},
                "available": {},
                "titled": {"S02E02"},
                "number_conflicts": set(),
            }
            if show["service"] == "ATVP"
            else {"listed": set(), "available": {}, "titled": set(), "number_conflicts": set()}
        ),
    )
    rc2 = sync.sync(config, {}, [ep_conflict], manual=True)
    assert rc2 == 1
    assert downloaded == []
    assert ("ATVP", "S02E02") not in probed
    recent = _read_run_cards(sync)[-1]
    assert recent["outcome"] == "failed"
    assert "another episode" in (recent.get("cause") or "")


def test_multi_source_profile_retry_restores_failed_source_episode_selector(tmp_path, monkeypatch):
    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    config = {
        "settings": {"service_priority": ["ATVP", "STAN"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "season_offset": 1,
                        "fallback_profiles": "backup_au",
                    },
                ],
            }
        },
    }
    probed: list[tuple[str, str]] = []

    def fake_list_tracks(page, cfg, req, ladder=None, engine=None):
        probed.append((page["service"], req["wanted"][0]))
        raise sync.EngineError(sync.APIErrorCode.AUTH_FAILED, f"{page['service']} HTTP 401: login expired")

    monkeypatch.setattr(sync, "list_tracks", fake_list_tracks)

    downloaded: list[tuple[str, str, str | None]] = []

    def fake_dl(req, run, backend=""):
        downloaded.append((req["service"], req["wanted"][0], req.get("profile")))
        out_dir = Path(req["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "FBI.S01E01.mkv").write_bytes(b"video")

    monkeypatch.setattr(sync, "run_job_retrying", fake_dl)

    rc = sync.sync(config, {}, [_episode(101, 1, 1)], manual=True)
    assert rc == 0
    assert probed == [("ATVP", "S01E01"), ("STAN", "S02E01")]
    assert downloaded == [("STAN", "S02E01", "backup_au")]
    card = _read_run_cards(sync)[-1]
    assert card["service"] == "STAN"
    assert card["serviceEpisode"] == "S02E01"
    assert card["profile"] == "backup_au"

    # When programme lookup fails authentication before resolving a selector, do not submit a profile-retry download.
    prog_config = {
        "settings": {"service_priority": ["ATVP", "SBS"]},
        "series": {
            349464: {
                "file_name": "FBI",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {
                        "service": "SBS",
                        "title": "https://www.sbs.com.au/show/fbi",
                        "programmes": True,
                        "fallback_profiles": "backup_sbs",
                    },
                ],
            }
        },
    }
    downloaded.clear()

    def fail_programme_for(show, ep, cfg, manual=False):
        raise sync.EngineError(sync.APIErrorCode.AUTH_FAILED, "SBS HTTP 401: login expired")

    monkeypatch.setattr(sync, "programme_for", fail_programme_for)
    rc_prog = sync.sync(prog_config, {}, [_episode(102, 1, 2)], manual=True)
    assert rc_prog == 1
    assert downloaded == []
    prog_card = _read_run_cards(sync)[-1]
    assert prog_card["service"] == "SBS"
    assert prog_card["outcome"] == "failed"
    assert prog_card["serviceEpisode"] == "S01E02"


def test_multi_source_upgrade_identifies_season_page_override_service(tmp_path, monkeypatch):
    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)

    ladders = [{"name": "4K-only", "steps": [{"codec": "", "range": "DV", "min": 2160, "max": 0}]}]
    config = {
        "settings": {"service_priority": ["ATVP", "STAN"], "upgrade_by_service_priority": True},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K-only",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "season_pages": {
                            2: {"url": "https://www.sbs.com.au/show/fbi-s2", "service": "SBS", "season": 1}
                        },
                    },
                ],
            }
        },
        "quality_ladders": ladders,
    }
    ep_s2 = _episode(
        201,
        2,
        1,
        file_info={
            "id": 7001,
            "path": "/tv/FBI/FBI.S02E01.2160p.SBS.WEB-DL-GRP.mkv",
            "sceneName": "FBI.S02E01.2160p.SBS.WEB-DL-GRP",
            "releaseGroup": "GRP",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {
                "videoCodec": "hevc",
                "videoBitDepth": 10,
                "videoDynamicRange": "HDR",
                "videoDynamicRangeType": "DV",
                "resolution": "3840x2160",
            },
        },
    )
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: config)
    monkeypatch.setattr(
        sync, "sonarr_series", lambda *a, **k: {349464: {"id": 42, "tvdbId": 349464, "title": "FBI", "monitored": True}}
    )
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [ep_s2] if path == "episode" else [])
    monkeypatch.setattr(sync, "SETTINGS", {**sync.SETTINGS, "upgrade_other_groups": False})
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)

    candidates = web.upgrade_candidates(config)
    assert len(candidates) == 1
    assert candidates[0][3]["id"] == 201
    assert candidates[0][4]["source_service"] == "SBS"

    monkeypatch.setattr(
        sync,
        "list_tracks",
        lambda page, cfg, req, ladder=None, engine=None: [
            {
                "title": {"season": 1 if page["service"] == "SBS" else 2, "number": 1},
                "video": [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}],
            }
        ],
    )

    assert web.scan_upgrades_in(None, "") is True
    found = web.read_json(web.upgrades_file(""), {}).get("items") or []
    assert [i["episodeId"] for i in found] == [201]
    assert found[0]["service"] == "ATVP"
    assert found[0]["upgrade_reason"] == "service"
    assert found[0]["current_service"] == "SBS"

    # Without explicit service_priority, fallback order follows season-resolved source order ([SBS, ATVP]).
    fallback_config = {
        "settings": {"upgrade_by_service_priority": True},
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K-only",
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "season_pages": {
                            2: {"url": "https://www.sbs.com.au/show/fbi-s2", "service": "SBS", "season": 1}
                        },
                    },
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                ],
            }
        },
        "quality_ladders": ladders,
    }
    ep_atvp = _episode(
        202,
        2,
        1,
        file_info={
            "id": 7002,
            "path": "/tv/FBI/FBI.S02E01.2160p.ATVP.WEB-DL-GRP.mkv",
            "sceneName": "FBI.S02E01.2160p.ATVP.WEB-DL-GRP",
            "releaseGroup": "GRP",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {
                "videoCodec": "hevc",
                "videoBitDepth": 10,
                "videoDynamicRange": "HDR",
                "videoDynamicRangeType": "DV",
                "resolution": "3840x2160",
            },
        },
    )
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: fallback_config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: fallback_config)
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [ep_atvp] if path == "episode" else [])
    web.upgrades_seen_file("").unlink(missing_ok=True)

    assert web.scan_upgrades_in(None, "") is True
    found_fb = web.read_json(web.upgrades_file(""), {}).get("items") or []
    assert [i["episodeId"] for i in found_fb] == [202]
    assert found_fb[0]["service"] == "SBS"
    assert found_fb[0]["upgrade_reason"] == "service"
    assert found_fb[0]["current_service"] == "ATVP"

    # Pre-patch cached upgrades_seen decision (old multi-source ladder_stamp without season-tags-v2) is invalidated.
    import hashlib
    import json as json_mod
    from datetime import datetime, timezone

    sbs_own_config = {
        "settings": {
            "service_priority": ["ATVP", "STAN"],
            "upgrade_by_service_priority": False,
        },
        "service_defaults": {
            "ATVP": {"release_group": "ATVPGRP"},
            "SBS": {"release_group": "SBSGRP"},
        },
        "series": {
            349464: {
                "file_name": "FBI",
                "ladder": "4K-only",
                "sources": [
                    {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    {
                        "service": "STAN",
                        "title": "https://www.stan.com.au/watch/fbi",
                        "season_pages": {
                            2: {"url": "https://www.sbs.com.au/show/fbi-s2", "service": "SBS", "season": 1}
                        },
                    },
                ],
            }
        },
        "quality_ladders": ladders,
    }
    ep_sbs_own = _episode(
        203,
        2,
        1,
        file_info={
            "id": 7003,
            "path": "/tv/FBI/FBI.S02E01.2160p.SBS.WEB-DL-SBSGRP.mkv",
            "sceneName": "FBI.S02E01.2160p.SBS.WEB-DL-SBSGRP",
            "releaseGroup": "SBSGRP",
            "dateAdded": "2025-01-01T00:00:00Z",
            "mediaInfo": {
                "videoCodec": "hevc",
                "videoBitDepth": 10,
                "videoDynamicRange": "HDR",
                "videoDynamicRangeType": "DV",
                "resolution": "3840x2160",
            },
        },
    )
    show_sbs = sbs_own_config["series"][349464]
    ordered_sbs = sync.sources.ordered_sources(show_sbs, sbs_own_config)
    old_source_sig = [
        [
            src["service"],
            str(src.get("title")),
            "",
            str([src.get(k) for k in sync.sources.SOURCE_NUMBERING_KEYS]),
            json_mod.dumps(
                {str(k): v for k, v in (src.get("season_pages") or {}).items()}, sort_keys=True, default=str
            ),
            [ladders[0]["name"], ladders[0]["steps"]],
        ]
        for src in ordered_sbs
    ]
    old_judged = [
        ladders[0]["name"],
        ladders[0]["steps"],
        old_source_sig,
        sync.sources.effective_service_priority(show_sbs, sbs_own_config),
        sync.sources.upgrade_by_service_priority_enabled(show_sbs, sbs_own_config),
    ]
    old_stamp = hashlib.sha1(json_mod.dumps(old_judged, sort_keys=True).encode(), usedforsecurity=False).hexdigest()[
        :12
    ]
    assert old_stamp != sync.ladder_stamp(ladders[0], show_sbs, sbs_own_config)

    monkeypatch.setattr(sync, "read_file", lambda *a, **k: sbs_own_config)
    monkeypatch.setattr(web, "read_config", lambda *a, **k: sbs_own_config)
    monkeypatch.setattr(sync, "sonarr_get", lambda path, **kw: [ep_sbs_own] if path == "episode" else [])
    monkeypatch.setattr(sync, "SETTINGS", {**sync.SETTINGS, "upgrade_other_groups": True})
    web.write_atomic(
        web.upgrades_seen_file(""),
        json_mod.dumps(
            {
                "203": {
                    "checked": datetime.now(timezone.utc).isoformat(),
                    "file": 7003,
                    "item": {"episodeId": 203, "service": "ATVP", "group": "SBSGRP"},
                    "groups": sync.release_groups_stamp(show_sbs, sbs_own_config, 2),
                    "ladder": old_stamp,
                    "targets": [
                        ["ATVP", "https://tv.apple.com/show/fbi", "S02E01"],
                        ["SBS", "https://www.sbs.com.au/show/fbi-s2", "S01E01"],
                    ],
                }
            }
        ),
    )

    assert web.scan_upgrades_in(None, "") is True
    assert (web.read_json(web.upgrades_file(""), {}).get("items") or []) == []
