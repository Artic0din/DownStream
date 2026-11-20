"""Fixture & opt-in live tests for Phase 7 (#8): first adapter loading and clear-media processing."""

from __future__ import annotations

import functools
import http.server
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from downstream.adapters import AdapterError, AdapterLoader
from downstream.app import create_app
from downstream.clear_media import download_and_mux_clear_media, format_output_filename
from downstream.settings import RuntimeSettings

APP_TOKEN = "adpt-test-bearer-token-012345"
ARR_KEY = "adpt-test-arr-key-67890"


def _write_fixture_adapter(services_dir: Path, tag: str = "DEMO") -> None:
    pkg = services_dir / tag
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "config.yaml").write_text("device: test-device\n", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        """
from __future__ import annotations

class DEMO:
    def __init__(self, config: dict, cookies: str | None = None) -> None:
        self.config = config
        self.cookies = cookies

    def discover(self, query: str) -> dict:
        if query == "auth-fail":
            raise PermissionError("Sign-in required for DEMO")
        if query == "boom":
            raise RuntimeError("Upstream 503")
        return {
            "titles": [
                {
                    "id": "DEMO-01",
                    "name": "Demo Show",
                    "kind": "episode",
                    "season": 1,
                    "episode": 1,
                    "episode_name": "Pilot",
                    "year": 2026,
                }
            ],
            "tracks": {
                "videos": [
                    {
                        "id": "v1",
                        "kind": "video",
                        "url": "https://example.invalid/video.m3u8",
                        "codec": "H.264",
                        "height": 720,
                        "drm": None,
                    }
                ],
                "audio": [
                    {
                        "id": "a1",
                        "kind": "audio",
                        "url": "https://example.invalid/audio.m3u8",
                        "codec": "AAC",
                        "language": "en",
                        "drm": None,
                    }
                ],
                "subtitles": [
                    {
                        "id": "s1",
                        "kind": "subtitle",
                        "url": "https://example.invalid/subs.vtt",
                        "codec": "VTT",
                        "language": "en",
                        "drm": None,
                    }
                ],
            },
        }
""",
        encoding="utf-8",
    )


def _make_client(tmp_path: Path) -> tuple[TestClient, Path]:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    services_dir = config_dir / "services"
    data_dir.mkdir(exist_ok=True)
    services_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        f"tag: DSGRP\ndirectories:\n  services: {services_dir}\n  downloads: {tmp_path / 'downloads'}\n",
        encoding="utf-8",
    )
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(config_dir),
            "DOWNSTREAM_DOWNLOADS_DIR": str(tmp_path / "downloads"),
        }
    )
    return TestClient(create_app(settings)), services_dir


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {APP_TOKEN}"}


def test_adapter_routes_discover_classify_failures_and_enforce_auth(tmp_path: Path) -> None:
    client, services_dir = _make_client(tmp_path)
    _write_fixture_adapter(services_dir, "DEMO")

    # Auth & *arr scope separation
    assert client.get("/api/v1/adapters").status_code == 401
    assert client.get("/api/v1/adapters", headers={"X-Api-Key": ARR_KEY}).status_code == 403
    assert client.post("/api/v1/adapters/DEMO/discover", json={"title": "x"}).status_code == 401
    assert (
        client.post(
            "/api/v1/adapters/DEMO/discover", headers={"X-Api-Key": ARR_KEY}, json={"title": "x"}
        ).status_code
        == 403
    )

    # List & discover valid adapter
    listed = client.get("/api/v1/adapters", headers=_auth())
    assert listed.status_code == 200
    assert listed.json()["adapters"] == ["DEMO"]

    disc = client.post("/api/v1/adapters/DEMO/discover", headers=_auth(), json={"title": "demo-id"})
    assert disc.status_code == 200
    body = disc.json()
    assert body["service"] == "DEMO"
    assert body["titles"][0]["id"] == "DEMO-01"
    assert len(body["tracks"]["videos"]) == 1
    assert len(body["tracks"]["audio"]) == 1
    assert len(body["tracks"]["subtitles"]) == 1

    # Classified failures: missing adapter -> 404, auth required -> 401, upstream -> 502
    assert (
        client.post("/api/v1/adapters/MISSING/discover", headers=_auth(), json={"title": "x"}).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/adapters/DEMO/discover", headers=_auth(), json={"title": "auth-fail"}
        ).status_code
        == 401
    )
    assert (
        client.post("/api/v1/adapters/DEMO/discover", headers=_auth(), json={"title": "boom"}).status_code
        == 502
    )

    # Adapter config settings registered and writable via /api/v1/config (secret refs only)
    cfg = client.get("/api/v1/config", headers=_auth()).json()
    ok = client.put(
        "/api/v1/config",
        headers=_auth(),
        json={
            "expected_version": cfg["version"],
            "updates": {
                "adapters": {
                    "AUBC": {"enabled": True, "profile": "default", "cookie_ref": "secret://cookies/AUBC"}
                }
            },
        },
    )
    assert ok.status_code == 200
    assert ok.json()["config"]["adapters"]["AUBC"]["cookie_ref"] == "secret://cookies/AUBC"


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="Requires ffmpeg/ffprobe"
)
def test_synthetic_clear_hls_download_mux_and_naming(tmp_path: Path) -> None:
    hls_dir = tmp_path / "hls"
    hls_dir.mkdir()
    playlist = hls_dir / "index.m3u8"
    sub_vtt = hls_dir / "subs.vtt"
    sub_vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello DownStream\n", encoding="utf-8")

    # Generate a tiny 1-second synthetic clear HLS stream (video + audio)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=160x90:rate=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-f",
            "hls",
            "-hls_time",
            "1",
            "-hls_playlist_type",
            "vod",
            str(playlist),
        ],
        check=True,
    )

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(hls_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        filename = format_output_filename(
            name="Bluey",
            season=1,
            episode=1,
            episode_name="The Magic Xylophone",
            height=720,
            source="AUBC",
            codec="H.264",
            tag="DSGRP",
        )
        assert filename == "Bluey.S01E01.The.Magic.Xylophone.720p.AUBC.WEB-DL.H.264-DSGRP.mkv"
        out_path = tmp_path / "out" / filename
        result = download_and_mux_clear_media(
            f"http://127.0.0.1:{port}/index.m3u8",
            out_path,
            subtitle_url=f"http://127.0.0.1:{port}/subs.vtt",
        )
        assert result.output_path == out_path
        assert out_path.is_file() and result.size_bytes > 0
        assert result.video_streams >= 1
        assert result.audio_streams >= 1
        assert result.subtitle_streams >= 1
        assert result.duration_seconds > 0.5
    finally:
        server.shutdown()
        server.server_close()


def test_adapter_loader_rejects_broken_adapter_syntax(tmp_path: Path) -> None:
    bad_pkg = tmp_path / "BROKEN"
    bad_pkg.mkdir()
    (bad_pkg / "__init__.py").write_text("def oops(:\n", encoding="utf-8")
    loader = AdapterLoader(tmp_path)
    with pytest.raises(AdapterError) as exc_info:
        loader.discover("BROKEN", "any")
    assert exc_info.value.code == "load_failed"


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("DOWNSTREAM_LIVE_TESTS") != "1"
    or not os.environ.get("DOWNSTREAM_MOLT_DIR")
    or shutil.which("ffmpeg") is None,
    reason="Opt-in live AUBC check (set DOWNSTREAM_LIVE_TESTS=1 and DOWNSTREAM_MOLT_DIR)",
)
def test_live_aubc_discover_and_hls_aes128_mux(tmp_path: Path) -> None:
    molt_dir = Path(os.environ["DOWNSTREAM_MOLT_DIR"])
    loader = AdapterLoader(molt_dir)
    disc = loader.discover("AUBC", "https://iview.abc.net.au/show/bluey/series/1/video/CH1702Q005S00")
    assert len(disc.titles) == 1
    assert disc.titles[0].id == "CH1702Q005S00"
    assert len(disc.tracks.videos) >= 1
    assert len(disc.tracks.subtitles) >= 1

    # Pick lowest-bandwidth video for fast live proof of AES-128 HLS decryption + WebVTT mux
    video = sorted(disc.tracks.videos, key=lambda t: t.height or 9999)[0]
    audio_url = disc.tracks.audio[0].url if disc.tracks.audio else None
    subtitle = disc.tracks.subtitles[0]
    filename = format_output_filename(
        name=disc.titles[0].name,
        season=disc.titles[0].season,
        episode=disc.titles[0].episode,
        episode_name=disc.titles[0].episode_name,
        height=video.height or 720,
        source="AUBC",
        codec=video.codec or "H.264",
        tag="DSGRP",
    )
    out_path = tmp_path / filename
    res = download_and_mux_clear_media(
        video.url, out_path, audio_url=audio_url, subtitle_url=subtitle.url, headers=disc.headers
    )
    assert out_path.name.startswith("Bluey.")
    assert out_path.is_file() and res.size_bytes > 100_000
    assert res.video_streams >= 1
    assert res.audio_streams >= 1
    assert res.subtitle_streams >= 1
    assert res.duration_seconds > 300
