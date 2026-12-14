"""Packed HLS audio merges without the ID3 tags that head each segment."""

from __future__ import annotations

import io
from pathlib import Path

from downstream.downloader.core.manifests.hls import append_packed_audio, leading_id3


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
