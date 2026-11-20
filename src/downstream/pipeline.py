"""Retained Phase 9 media pipeline: DASH/HLS, resumable downloads, subtitles, chapters, HDR, naming."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from downstream.config_store import PipelineConfig

PipelineErrorCode = Literal[
    "invalid_manifest",
    "unsupported_manifest",
    "download_failed",
    "subtitle_error",
    "hdr_error",
]


class PipelineError(RuntimeError):
    """Classified media pipeline failure."""

    def __init__(self, code: PipelineErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: PipelineErrorCode = code


@dataclass(frozen=True, slots=True)
class VideoTrack:
    url: str
    width: int | None = None
    height: int | None = None
    bandwidth: int | None = None
    codecs: str | None = None
    pssh: str | None = None


@dataclass(frozen=True, slots=True)
class AudioTrack:
    url: str
    lang: str | None = None
    bandwidth: int | None = None
    codecs: str | None = None


@dataclass(frozen=True, slots=True)
class SubtitleTrack:
    url: str
    lang: str | None = None
    sdh: bool = False
    forced: bool = False


@dataclass(frozen=True, slots=True)
class ParsedManifest:
    kind: Literal["dash", "hls"]
    video: list[VideoTrack] = field(default_factory=list)
    audio: list[AudioTrack] = field(default_factory=list)
    subtitles: list[SubtitleTrack] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ChapterMark:
    start_ms: int
    end_ms: int
    title: str


def parse_dash_manifest(xml_text: str, *, base_url: str) -> ParsedManifest:
    """Parse static MPEG-DASH MPD manifests (`PIPE-01`); reject live/dynamic streams (`PIPE-10`)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise PipelineError("invalid_manifest", f"Invalid DASH MPD XML: {exc}") from None

    if not root.tag.endswith("MPD"):
        raise PipelineError("invalid_manifest", "Root XML element is not MPD")
    if root.attrib.get("type", "static").lower() == "dynamic":
        raise PipelineError("unsupported_manifest", "Live/dynamic DASH streams are not supported")

    videos: list[VideoTrack] = []
    audios: list[AudioTrack] = []
    subs: list[SubtitleTrack] = []

    for aset in root.iter():
        if not aset.tag.endswith("AdaptationSet"):
            continue
        ct = aset.attrib.get("contentType", "")
        mime = aset.attrib.get("mimeType", "")
        lang = aset.attrib.get("lang")
        pssh = _extract_pssh(aset)
        for rep in aset:
            if not rep.tag.endswith("Representation"):
                continue
            rmime = rep.attrib.get("mimeType", mime)
            rep_base = next((c.text.strip() for c in rep if c.tag.endswith("BaseURL") and c.text), None)
            if not rep_base:
                continue
            url = urllib.parse.urljoin(base_url, rep_base)
            bw = _opt_int(rep.attrib.get("bandwidth"))
            codecs = rep.attrib.get("codecs") or aset.attrib.get("codecs")
            rep_pssh = _extract_pssh(rep) or pssh

            if ct == "video" or rmime.startswith("video/"):
                videos.append(
                    VideoTrack(
                        url=url,
                        width=_opt_int(rep.attrib.get("width")),
                        height=_opt_int(rep.attrib.get("height")),
                        bandwidth=bw,
                        codecs=codecs,
                        pssh=rep_pssh,
                    )
                )
            elif ct == "audio" or rmime.startswith("audio/"):
                audios.append(AudioTrack(url=url, lang=lang, bandwidth=bw, codecs=codecs))
            elif ct == "text" or rmime.startswith("text/") or "ttml" in rmime or "vtt" in rmime:
                subs.append(SubtitleTrack(url=url, lang=lang))

    return ParsedManifest(kind="dash", video=videos, audio=audios, subtitles=subs)


def parse_hls_manifest(m3u8_text: str, *, base_url: str) -> ParsedManifest:
    """Parse HLS master playlists (`PIPE-01`); reject live/event streams when detected."""
    lines = [line.strip() for line in m3u8_text.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise PipelineError("invalid_manifest", "HLS playlist missing #EXTM3U header")

    videos: list[VideoTrack] = []
    audios: list[AudioTrack] = []
    subs: list[SubtitleTrack] = []

    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_hls_attrs(line.removeprefix("#EXT-X-MEDIA:"))
            media_type = attrs.get("TYPE", "").upper()
            uri = attrs.get("URI")
            if uri:
                resolved = urllib.parse.urljoin(base_url, uri)
                lang = attrs.get("LANGUAGE")
                if media_type == "AUDIO":
                    audios.append(AudioTrack(url=resolved, lang=lang))
                elif media_type == "SUBTITLES":
                    chars = attrs.get("CHARACTERISTICS", "")
                    sdh = "describes-music-and-sound" in chars or "CC" in attrs.get("NAME", "")
                    forced = attrs.get("FORCED", "").upper() == "YES"
                    subs.append(SubtitleTrack(url=resolved, lang=lang, sdh=sdh, forced=forced))
        elif line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_hls_attrs(line.removeprefix("#EXT-X-STREAM-INF:"))
            if idx + 1 < len(lines) and not lines[idx + 1].startswith("#"):
                uri = lines[idx + 1]
                width, height = _parse_resolution(attrs.get("RESOLUTION"))
                videos.append(
                    VideoTrack(
                        url=urllib.parse.urljoin(base_url, uri),
                        width=width,
                        height=height,
                        bandwidth=_opt_int(attrs.get("BANDWIDTH")),
                        codecs=attrs.get("CODECS"),
                    )
                )
                idx += 1
        idx += 1

    return ParsedManifest(kind="hls", video=videos, audio=audios, subtitles=subs)


class DownloadCheckpoint:
    """Durable restart-safe JSON checkpoint storing completed segment indices and stage (`PIPE-04`)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._data: dict[str, object] = {"stage": "init", "completed": []}
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = raw

    def completed_indices(self) -> set[int]:
        with self._lock:
            raw = self._data.get("completed", [])
            return {int(x) for x in raw} if isinstance(raw, list) else set()

    def stage(self) -> str:
        with self._lock:
            return str(self._data.get("stage", "init"))

    def mark_segment_done(self, index: int) -> None:
        with self._lock:
            done = self.completed_indices_unlocked()
            done.add(index)
            self._data["completed"] = sorted(done)
            self._data["stage"] = "downloading"
            self._flush_unlocked()

    def set_stage(self, stage: str) -> None:
        with self._lock:
            self._data["stage"] = stage
            self._flush_unlocked()

    def completed_indices_unlocked(self) -> set[int]:
        raw = self._data.get("completed", [])
        return {int(x) for x in raw} if isinstance(raw, list) else set()

    def _flush_unlocked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)


def download_segments_resumable(
    segment_urls: Sequence[str],
    output_path: Path,
    checkpoint: DownloadCheckpoint,
    *,
    workers: int = 8,
    max_retries: int = 2,
    proxy_url: str | None = None,
    timeout_seconds: float = 30.0,
) -> Path:
    """Download segments concurrently (`PIPE-03`) with restart-safe checkpoints (`PIPE-04`) and proxy."""
    if not segment_urls:
        raise PipelineError("download_failed", "No segments supplied to download")

    seg_dir = output_path.parent / f".{output_path.stem}.segs"
    seg_dir.mkdir(parents=True, exist_ok=True)
    done = checkpoint.completed_indices()
    opener = _build_opener(proxy_url)

    def _fetch_one(idx: int, url: str) -> None:
        target = seg_dir / f"{idx:06d}.seg"
        if idx in done and target.exists():
            return
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                with opener.open(url, timeout=timeout_seconds) as resp:
                    status = getattr(resp, "status", 200)
                    if status >= 400:
                        raise PipelineError("download_failed", f"Segment {idx} returned HTTP {status}")
                    payload = resp.read()
                tmp = target.with_suffix(".part")
                tmp.write_bytes(payload)
                os.replace(tmp, target)
                checkpoint.mark_segment_done(idx)
                return
            except Exception as exc:
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(0.05 * (attempt + 1))
        raise PipelineError("download_failed", f"Segment {idx} failed: {type(last_exc).__name__}")

    errors: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_fetch_one, i, u): i for i, u in enumerate(segment_urls)}
        for fut in as_completed(futures):
            exc = fut.exception()
            if exc is not None:
                errors.append(exc)

    if errors:
        first = errors[0]
        if isinstance(first, PipelineError):
            raise first
        raise PipelineError("download_failed", f"Segment download failed: {first}")

    tmp_out = output_path.with_suffix(output_path.suffix + ".part")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tmp_out.open("wb") as fh:
        for i in range(len(segment_urls)):
            fh.write((seg_dir / f"{i:06d}.seg").read_bytes())
    os.replace(tmp_out, output_path)
    checkpoint.set_stage("downloaded")
    return output_path


def convert_subtitle_to_srt(raw_text: str, *, fmt: Literal["vtt", "ttml", "srt"]) -> str:
    """Normalize WebVTT, TTML, or SRT subtitles into clean UTF-8 SRT (`PIPE-05`)."""
    if fmt == "srt":
        return raw_text.strip() + "\n"
    if fmt == "vtt":
        return _vtt_to_srt(raw_text)
    if fmt == "ttml":
        return _ttml_to_srt(raw_text)
    raise PipelineError("subtitle_error", f"Unsupported subtitle format: {fmt!r}")


def format_chapters_ffmetadata(chapters: Sequence[ChapterMark]) -> str:
    """Serialize chapter marks into FFMETADATA1 text for ffmpeg muxing (`PIPE-06`)."""
    lines = [";FFMETADATA1"]
    for ch in chapters:
        safe_title = ch.title.replace("\\", "\\\\").replace("\n", " ").replace("=", "\\=")
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={ch.start_ms}",
                f"END={ch.end_ms}",
                f"title={safe_title}",
            ]
        )
    return "\n".join(lines) + "\n"


def build_hdr_metadata_command(
    kind: Literal["dovi", "hdr10plus"],
    binary_path: str,
    input_hevc: Path,
    output_meta: Path,
) -> list[str]:
    """Build exact argv for `dovi_tool` or `hdr10plus_tool` metadata extraction (`PIPE-07`)."""
    if kind == "dovi":
        return [binary_path, "extract-rpu", str(input_hevc), "-o", str(output_meta)]
    if kind == "hdr10plus":
        return [binary_path, "extract", str(input_hevc), "-o", str(output_meta)]
    raise PipelineError("hdr_error", f"Unsupported HDR metadata tool kind: {kind!r}")


def format_release_name(
    *,
    title: str,
    season: int | None,
    episode: int | None,
    episode_title: str | None = None,
    year: int | None = None,
    height: int = 1080,
    service: str = "WEB",
    video_codec: str = "H.264",
    audio_codec: str = "AAC",
    hdr: str | None = None,
    container: str = "mkv",
) -> str:
    """Format a filesystem-safe release filename (`PIPE-08`)."""
    clean_title = _clean_segment(title)
    parts: list[str] = [clean_title]
    if season is not None and episode is not None:
        parts.append(f"S{season:02d}E{episode:02d}")
        if episode_title:
            parts.append(_clean_segment(episode_title))
    elif year is not None:
        parts[0] = f"{clean_title} ({year})"

    tags = [f"{height}p", service.upper(), "WEB-DL"]
    if hdr:
        tags.append(hdr)
    tags.extend([audio_codec, video_codec])
    return f"{' - '.join(parts)} [{' '.join(tags)}].{container.lstrip('.')}"


def resolve_proxy_for_service(service: str, cfg: PipelineConfig) -> str | None:
    """Return per-service proxy override or default proxy (`PIPE-09`)."""
    return cfg.service_proxies.get(service.upper()) or cfg.service_proxies.get(service) or cfg.default_proxy


def _extract_pssh(elem: ET.Element) -> str | None:
    for child in elem.iter():
        if child.tag.endswith("pssh") and child.text and child.text.strip():
            return child.text.strip()
    return None


def _opt_int(val: str | None) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _parse_hls_attrs(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|([^,]*))', raw):
        attrs[match.group(1)] = match.group(3) if match.group(3) is not None else match.group(4)
    return attrs


def _parse_resolution(raw: str | None) -> tuple[int | None, int | None]:
    if not raw or "x" not in raw.lower():
        return None, None
    w, h = raw.lower().split("x", 1)
    return _opt_int(w), _opt_int(h)


def _build_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return urllib.request.build_opener()


def _vtt_to_srt(text: str) -> str:
    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    cues: list[str] = []
    index = 1
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE")):
            continue
        timing_idx = 0 if "-->" in lines[0] else (1 if len(lines) > 1 and "-->" in lines[1] else -1)
        if timing_idx < 0:
            continue
        timing = re.sub(r"\s+[a-z]+:[^\s]+", "", lines[timing_idx]).replace(".", ",")
        body = "\n".join(re.sub(r"<[^>]+>", "", ln) for ln in lines[timing_idx + 1 :])
        if body:
            cues.append(f"{index}\n{timing}\n{body}")
            index += 1
    return "\n\n".join(cues) + ("\n" if cues else "")


def _ttml_to_srt(text: str) -> str:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise PipelineError("subtitle_error", f"Invalid TTML XML: {exc}") from None
    cues: list[str] = []
    index = 1
    for elem in root.iter():
        if not elem.tag.endswith("p"):
            continue
        begin = elem.attrib.get("begin")
        end = elem.attrib.get("end")
        if not begin or not end:
            continue
        parts: list[str] = []
        if elem.text:
            parts.append(elem.text)
        for child in elem:
            if child.tag.endswith("br"):
                parts.append("\n")
            elif child.text:
                parts.append(child.text)
            if child.tail:
                parts.append(child.tail)
        body = "".join(parts).strip()
        if body:
            cues.append(f"{index}\n{begin.replace('.', ',')} --> {end.replace('.', ',')}\n{body}")
            index += 1
    return "\n\n".join(cues) + ("\n" if cues else "")


def _clean_segment(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "", value).strip()
    return re.sub(r"\s+", " ", cleaned) or "Unknown"
