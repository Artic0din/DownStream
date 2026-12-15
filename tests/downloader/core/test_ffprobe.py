from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from downstream.downloader.core import binaries
from downstream.downloader.core.utils import subprocess as subproc_mod

needs_ffmpeg = pytest.mark.skipif(
    binaries.FFMPEG is None or binaries.FFProbe is None, reason="requires ffmpeg and ffprobe"
)


def test_ffprobe_escapes_lavfi_metacharacters_and_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_run(args, **kwargs):
        captured["args"] = [str(a) for a in args]
        captured["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps({"streams": [{"codec_type": "video"}]}).encode(), stderr=b""
        )

    monkeypatch.setattr(subproc_mod.binaries, "FFProbe", Path("ffprobe"))
    monkeypatch.setattr(subproc_mod.subprocess, "run", fake_run)

    path = Path(r"C:\Media\O'Brien's [1080p], a;b=c:d\clip.mp4")
    result = subproc_mod.ffprobe(path)

    assert result == {"streams": [{"codec_type": "video"}]}
    timeout = captured["timeout"]
    assert isinstance(timeout, (int, float)) and timeout > 0
    args = captured["args"]
    assert isinstance(args, list)
    lavfi_arg = args[args.index("-i") + 1]
    assert lavfi_arg.startswith("movie=") and lavfi_arg.endswith("[out+subcc]")
    inner = lavfi_arg.removeprefix("movie=").removesuffix("[out+subcc]")
    # All lavfi filtergraph and option metacharacters must be escaped
    assert r"\\\\" in inner  # backslashes double-escaped
    assert r"\\:" in inner  # colons escaped for option + filtergraph
    assert r"\\\'" in inner  # single quotes escaped for option + filtergraph
    assert r"\\=" in inner  # equals escaped for option + filtergraph
    assert r"\," in inner
    assert r"\;" in inner
    assert r"\[" in inner
    assert r"\]" in inner


def test_ffprobe_returns_empty_dict_on_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 1))

    monkeypatch.setattr(subproc_mod.binaries, "FFProbe", Path("ffprobe"))
    monkeypatch.setattr(subproc_mod.subprocess, "run", fake_run)

    assert subproc_mod.ffprobe(tmp_path / "video.mp4") == {}


@needs_ffmpeg
def test_ffprobe_probes_real_media_with_special_characters(tmp_path: Path) -> None:
    if sys.platform == "win32":
        name = "O'Brien's [1080p], a;b=c.mp4"
    else:
        name = r"O'Brien's [1080p], a;b=c:d\e.mp4"
    media = tmp_path / name
    subprocess.run(
        [
            str(binaries.FFMPEG),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=0.2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(media),
        ],
        check=True,
    )

    result = subproc_mod.ffprobe(media)

    assert "streams" in result
    assert any(stream.get("codec_type") == "video" for stream in result["streams"])
