"""Packed HLS audio merges without the ID3 tags that head each segment."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

import downstream.downloader.core.manifests.hls as hls_module
from downstream.downloader.core.config import config
from downstream.downloader.core.manifests.hls import HLS, append_packed_audio, leading_id3
from downstream.downloader.core.tracks import Audio, Track
from downstream.downloader.core.tracks.track import DownloadContext


def id3(body: bytes, footer: bool = False) -> bytes:
    """An ID3v2.4 tag of `body`, with its synchsafe size."""
    n = len(body)
    size = bytes(((n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F))
    tag = b"ID3\x04\x00" + (b"\x10" if footer else b"\x00") + size + body
    return tag + (b"3DI\x04\x00\x10" + size if footer else b"")


ADTS = b"\xff\xf1\x50\x80\x02\x1f\xfc" + bytes(9)


def test_leading_tags_are_skipped_and_the_frames_kept(tmp_path: Path) -> None:
    segment = tmp_path / "0.aac"
    segment.write_bytes(id3(b"PRIV" + bytes(60)) + id3(b"x" * 200, footer=True) + ADTS + id3(b"mid") + ADTS)

    out = io.BytesIO()
    append_packed_audio(out, segment)

    assert out.getvalue() == ADTS + id3(b"mid") + ADTS


def test_a_segment_with_no_tag_is_copied_whole(tmp_path: Path) -> None:
    segment = tmp_path / "0.aac"
    segment.write_bytes(ADTS * 3)

    assert leading_id3(segment) == 0


def test_a_tag_that_claims_more_than_the_file_stays(tmp_path: Path) -> None:
    segment = tmp_path / "0.aac"
    whole = id3(b"PRIV")
    segment.write_bytes(whole + id3(b"y" * 500)[:40])

    assert leading_id3(segment) == len(whole)


@pytest.mark.parametrize(("drm", "expected_strip"), [(None, True), ("widevine", False)], ids=["clear", "whole-track"])
def test_rolling_merge_keeps_packed_id3_for_whole_track_decryption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drm: str | None, expected_strip: bool
) -> None:
    monkeypatch.setattr(config, "merge_segments", True)
    seen_append: list[Any] = []

    class FakeWidevine:
        pass

    plan = SimpleNamespace(
        drm=FakeWidevine() if drm else None,
        bridged=None,
        first=None,
        license=lambda ctx: None,
        single_init=lambda segs: True,
        probe_eligible=lambda segs: False,
    )
    monkeypatch.setattr("downstream.downloader.core.manifests.hls_key_plan.HlsKeyPlan.build", lambda *a, **k: plan)
    if drm:
        monkeypatch.setattr(hls_module, "Widevine", FakeWidevine)
    monkeypatch.setattr(hls_module, "can_use", lambda *a, **k: False)
    monkeypatch.setattr(
        hls_module,
        "fetch_segments",
        lambda *a, **kw: seen_append.append(kw.get("append")) or (SimpleNamespace(merged=1), None),
    )
    monkeypatch.setattr(hls_module, "check_merged", lambda *a, **k: None)
    monkeypatch.setattr(hls_module, "complete_track", lambda *a, **k: None)

    track = Audio(
        url="https://example.test/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Audio.Codec.AAC,
        data={"hls": {"playlist_text": "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\n0.aac\n#EXT-X-ENDLIST\n"}},
    )
    ctx = DownloadContext(
        save_path=tmp_path / "out.aac",
        save_dir=tmp_path / "segments",
        progress=lambda **_: None,
        session=requests.Session(),
        license_widevine=lambda *a, **k: None,
    )
    HLS.download_track(track, ctx)

    assert seen_append == [append_packed_audio if expected_strip else None]
