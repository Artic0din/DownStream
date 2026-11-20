"""Minimal clear-media and HLS AES-128 download, mux, ffprobe validation, and filename formatting."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_UNSAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DOT_RE = re.compile(r"\.{2,}")


class MediaProcessingError(RuntimeError):
    """Raised when downloading, muxing, or probing clear media fails."""


@dataclass(frozen=True, slots=True)
class MuxResult:
    """Verified metadata of a produced output media file."""

    output_path: Path
    size_bytes: int
    duration_seconds: float
    video_streams: int
    audio_streams: int
    subtitle_streams: int


def _sanitize_token(value: str) -> str:
    cleaned = _UNSAFE_CHARS_RE.sub(".", value.strip())
    return _MULTI_DOT_RE.sub(".", cleaned).strip(".")


def format_output_filename(
    *,
    name: str,
    source: str,
    tag: str,
    codec: str = "H.264",
    height: int | None = None,
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    episode_name: str | None = None,
    ext: str = "mkv",
) -> str:
    """Build a deterministic scene-style output filename for episodes or movies."""
    parts = [_sanitize_token(name)]
    if season is not None and episode is not None:
        parts.append(f"S{season:02d}E{episode:02d}")
        if episode_name:
            parts.append(_sanitize_token(episode_name))
    elif year is not None:
        parts.append(str(year))
    if height is not None:
        parts.append(f"{height}p")
    parts.append(_sanitize_token(source))
    parts.append("WEB-DL")
    clean_codec = _sanitize_token(codec)
    clean_tag = _sanitize_token(tag)
    stem = ".".join(p for p in parts if p)
    return f"{stem}.{clean_codec}-{clean_tag}.{ext.lstrip('.')}"


def probe_media_file(path: Path) -> MuxResult:
    """Inspect a muxed file with `ffprobe` and verify non-empty playable streams."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise MediaProcessingError("ffprobe binary not found on PATH")
    if not path.is_file() or path.stat().st_size == 0:
        raise MediaProcessingError(f"Output file missing or empty: {path}")

    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise MediaProcessingError(f"ffprobe failed: {proc.stderr.strip()}")

    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    video_n = sum(1 for s in streams if s.get("codec_type") == "video")
    audio_n = sum(1 for s in streams if s.get("codec_type") == "audio")
    sub_n = sum(1 for s in streams if s.get("codec_type") == "subtitle")
    duration = float((data.get("format") or {}).get("duration") or 0.0)
    if video_n < 1:
        raise MediaProcessingError("Probed output contains no video stream")
    return MuxResult(
        output_path=path,
        size_bytes=path.stat().st_size,
        duration_seconds=duration,
        video_streams=video_n,
        audio_streams=audio_n,
        subtitle_streams=sub_n,
    )


def download_and_mux_clear_media(
    media_url: str,
    output_path: Path,
    *,
    audio_url: str | None = None,
    subtitle_url: str | None = None,
    headers: dict[str, str] | None = None,
) -> MuxResult:
    """Download and mux clear or HLS AES-128 media (plus optional audio/WebVTT) via `ffmpeg`."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaProcessingError("ffmpeg binary not found on PATH")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_suffix(".part" + output_path.suffix)

    # shortcut: uses ffmpeg directly for clear/HLS AES-128 streams, upgrade to full segment downloader in #10.
    cmd: list[str] = [ffmpeg, "-y", "-loglevel", "error"]
    header_blob = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())

    def add_input(url: str) -> None:
        cmd.extend(["-protocol_whitelist", "file,http,https,tcp,tls,crypto"])
        if ".m3u8" in url.lower():
            cmd.extend(["-allowed_extensions", "ALL"])
        if header_blob:
            cmd.extend(["-headers", header_blob])
        cmd.extend(["-i", url])

    add_input(media_url)

    input_idx = 1
    audio_idx: int | None = None
    sub_idx: int | None = None
    if audio_url:
        add_input(audio_url)
        audio_idx = input_idx
        input_idx += 1
    if subtitle_url:
        add_input(subtitle_url)
        sub_idx = input_idx

    cmd.extend(["-map", "0:v:0"])
    if audio_idx is not None:
        cmd.extend(["-map", f"{audio_idx}:a:0"])
    else:
        cmd.extend(["-map", "0:a?"])
    if sub_idx is not None:
        cmd.extend(["-map", f"{sub_idx}:s:0"])

    cmd.extend(["-c:v", "copy", "-c:a", "copy"])
    if sub_idx is not None:
        cmd.extend(["-c:s", "srt" if output_path.suffix == ".mkv" else "mov_text"])
    cmd.append(str(tmp_out))

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)
        if proc.returncode != 0:
            raise MediaProcessingError(f"ffmpeg mux failed: {proc.stderr.strip()}")
        tmp_out.replace(output_path)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise

    return probe_media_file(output_path)
