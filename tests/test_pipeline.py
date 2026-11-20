"""Fixture tests for Phase 9 (#10): manifest, resume, subtitle, chapter, HDR, and naming paths."""

from __future__ import annotations

import http.server
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.clear_media import probe_media_file
from downstream.config_store import PipelineConfig
from downstream.pipeline import (
    ChapterMark,
    DownloadCheckpoint,
    PipelineError,
    SubtitleTrack,
    build_hdr_metadata_command,
    convert_subtitle_to_srt,
    download_segments_resumable,
    format_chapters_ffmetadata,
    format_release_name,
    parse_dash_manifest,
    parse_hls_manifest,
    resolve_proxy_for_service,
)
from downstream.settings import RuntimeSettings

APP_TOKEN = "pipe-test-bearer-token-012345"
ARR_KEY = "pipe-test-arr-key-67890"

SAMPLE_MPD = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013"
     type="static" mediaPresentationDuration="PT10S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed">
        <cenc:pssh>AAAAWXBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7Q==</cenc:pssh>
      </ContentProtection>
      <Representation id="v1080" bandwidth="5000000" width="1920" height="1080" codecs="avc1.640028">
        <BaseURL>video_1080.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="en">
      <Representation id="a128" bandwidth="128000" codecs="mp4a.40.2">
        <BaseURL>audio_en.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="text" mimeType="text/vtt" lang="en">
      <Representation id="s_en" bandwidth="1000">
        <BaseURL>subs_en.vtt</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""

SAMPLE_HLS_MASTER = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",LANGUAGE="en",NAME="English",URI="audio_en.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="en",NAME="English CC",'
    'CHARACTERISTICS="public.accessibility.describes-music-and-sound",URI="subs_en.m3u8"\n'
    "#EXT-X-STREAM-INF:BANDWIDTH=4200000,RESOLUTION=1920x1080,"
    'CODECS="avc1.640028,mp4a.40.2",AUDIO="aud",SUBTITLES="subs"\n'
    "video_1080.m3u8\n"
)

SAMPLE_TTML = """<?xml version="1.0" encoding="utf-8"?>
<tt xmlns="http://www.w3.org/ns/ttml">
  <body>
    <div>
      <p begin="00:00:01.250" end="00:00:03.500">Hello<br/>DownStream</p>
      <p begin="00:00:04.000" end="00:00:06.100">Second line</p>
    </div>
  </body>
</tt>
"""

SAMPLE_VTT = """WEBVTT

00:00:00.500 --> 00:00:02.000 align:center
<b>First cue</b>

00:00:02.500 --> 00:00:04.000
Second cue
"""


def test_parse_dash_and_hls_manifests_and_reject_dropped_formats() -> None:
    dash = parse_dash_manifest(SAMPLE_MPD, base_url="https://cdn.example/show/manifest.mpd")
    assert len(dash.video) == 1
    assert dash.video[0].height == 1080
    assert dash.video[0].url == "https://cdn.example/show/video_1080.mp4"
    assert dash.video[0].pssh == "AAAAWXBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7Q=="
    assert len(dash.audio) == 1 and dash.audio[0].lang == "en"
    assert len(dash.subtitles) == 1 and dash.subtitles[0].url == "https://cdn.example/show/subs_en.vtt"

    hls = parse_hls_manifest(SAMPLE_HLS_MASTER, base_url="https://cdn.example/hls/master.m3u8")
    assert len(hls.video) == 1
    assert hls.video[0].height == 1080
    assert hls.video[0].url == "https://cdn.example/hls/video_1080.m3u8"
    assert len(hls.audio) == 1 and hls.audio[0].url == "https://cdn.example/hls/audio_en.m3u8"
    assert len(hls.subtitles) == 1 and hls.subtitles[0].sdh is True

    # Live DASH (type="dynamic") is explicitly dropped (PIPE-10)
    with pytest.raises(PipelineError) as live_err:
        parse_dash_manifest('<MPD type="dynamic"></MPD>', base_url="https://cdn.example/live.mpd")
    assert live_err.value.code == "unsupported_manifest"

    # Malformed XML/HLS fails cleanly
    with pytest.raises(PipelineError) as bad_err:
        parse_dash_manifest("<not-xml", base_url="https://cdn.example/bad.mpd")
    assert bad_err.value.code == "invalid_manifest"


def test_resumable_segment_downloader_survives_interruption_and_skips_completed(tmp_path: Path) -> None:
    seg_dir = tmp_path / "srv"
    seg_dir.mkdir()
    for i in range(4):
        (seg_dir / f"seg_{i}.bin").write_bytes(f"chunk-{i}-payload".encode())

    hits: dict[str, int] = {}

    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(seg_dir), **kwargs)

        def do_GET(self) -> None:  # noqa: N802
            hits[self.path] = hits.get(self.path, 0) + 1
            if self.path == "/seg_2.bin" and hits[self.path] == 1:
                self.send_response(500)
                self.end_headers()
                return
            super().do_GET()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        urls = [f"http://127.0.0.1:{port}/seg_{i}.bin" for i in range(4)]
        ckpt = DownloadCheckpoint(tmp_path / "work" / "checkpoint.json")
        out_file = tmp_path / "work" / "track.bin"

        # First attempt fails on seg_2 (max_retries=0) but persists completed segments
        with pytest.raises(PipelineError) as exc_info:
            download_segments_resumable(urls, out_file, ckpt, workers=2, max_retries=0)
        assert exc_info.value.code == "download_failed"
        assert len(ckpt.completed_indices()) >= 2

        # Second attempt resumes from checkpoint and does not re-fetch already completed segments
        before_seg0_hits = hits.get("/seg_0.bin", 0)
        assembled = download_segments_resumable(urls, out_file, ckpt, workers=2, max_retries=1)
        assert assembled.read_bytes() == b"".join(f"chunk-{i}-payload".encode() for i in range(4))
        assert hits.get("/seg_0.bin", 0) == before_seg0_hits
        assert ckpt.stage() == "downloaded"
    finally:
        server.shutdown()
        server.server_close()


def test_subtitle_conversion_chapters_hdr_commands_naming_and_real_mux(tmp_path: Path) -> None:
    srt_from_vtt = convert_subtitle_to_srt(SAMPLE_VTT, fmt="vtt")
    assert "00:00:00,500 --> 00:00:02,000" in srt_from_vtt
    assert "First cue" in srt_from_vtt and "<b>" not in srt_from_vtt

    srt_from_ttml = convert_subtitle_to_srt(SAMPLE_TTML, fmt="ttml")
    assert "00:00:01,250 --> 00:00:03,500" in srt_from_ttml
    assert "Hello\nDownStream" in srt_from_ttml

    ffmeta = format_chapters_ffmetadata(
        [
            ChapterMark(start_ms=0, end_ms=1000, title="Intro"),
            ChapterMark(start_ms=1000, end_ms=2000, title="Main"),
        ]
    )
    assert ";FFMETADATA1" in ffmeta and "title=Intro" in ffmeta and "title=Main" in ffmeta

    dovi_cmd = build_hdr_metadata_command(
        "dovi", "/usr/local/bin/dovi_tool", tmp_path / "in.hevc", tmp_path / "rpu.bin"
    )
    assert dovi_cmd[0].endswith("dovi_tool") and "extract-rpu" in dovi_cmd
    hdr_cmd = build_hdr_metadata_command(
        "hdr10plus", "/usr/local/bin/hdr10plus_tool", tmp_path / "in.hevc", tmp_path / "hdr.json"
    )
    assert hdr_cmd[0].endswith("hdr10plus_tool") and "extract" in hdr_cmd

    rel_name = format_release_name(
        title="Bluey: Special?",
        season=1,
        episode=2,
        episode_title="Hospital",
        height=1080,
        service="AUBC",
        video_codec="H.265",
        audio_codec="DDP5.1",
        hdr="DV.HDR",
        container="mkv",
    )
    assert rel_name == "Bluey Special - S01E02 - Hospital [1080p AUBC WEB-DL DV.HDR DDP5.1 H.265].mkv"

    # Representative subtitle + chapter + media mux into MKV
    video_in = tmp_path / "src.mp4"
    sub_srt = tmp_path / "subs.srt"
    chap_file = tmp_path / "chapters.ffmeta"
    out_mkv = tmp_path / rel_name
    sub_srt.write_text(srt_from_vtt, encoding="utf-8")
    chap_file.write_text(ffmeta, encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=320x180:rate=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(video_in),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_in),
            "-i",
            str(sub_srt),
            "-i",
            str(chap_file),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-map",
            "1:0",
            "-map_metadata",
            "2",
            "-c:v",
            "copy",
            "-c:a",
            "copy",
            "-c:s",
            "srt",
            str(out_mkv),
        ],
        check=True,
    )
    probe = probe_media_file(out_mkv)
    assert probe.video_streams == 1
    assert probe.audio_streams == 1
    assert probe.subtitle_streams == 1
    assert SubtitleTrack(url="https://cdn.example/s.vtt", lang="en", sdh=True).sdh is True


def test_pipeline_config_proxy_routing_and_schema_api_persistence(tmp_path: Path) -> None:
    cfg = PipelineConfig(
        default_proxy="http://proxy.internal:8080",
        service_proxies={"AUBC": "socks5://au-proxy.internal:1080"},
    )
    assert resolve_proxy_for_service("AUBC", cfg) == "socks5://au-proxy.internal:1080"
    assert resolve_proxy_for_service("NINE", cfg) == "http://proxy.internal:8080"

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
    client = TestClient(create_app(settings))
    headers = {"Authorization": f"Bearer {APP_TOKEN}"}

    schema = client.get("/api/v1/config/schema", headers=headers).json()
    assert "pipeline" in schema["properties"]

    v1 = client.get("/api/v1/config", headers=headers).json()["version"]
    resp = client.put(
        "/api/v1/config",
        headers=headers,
        json={
            "expected_version": v1,
            "updates": {
                "pipeline": {
                    "segment_workers": 6,
                    "subtitle_format": "srt",
                    "container": "mkv",
                    "default_proxy": "http://proxy.internal:8080",
                }
            },
        },
    )
    assert resp.status_code == 200
    assert resp.json()["config"]["pipeline"]["segment_workers"] == 6
