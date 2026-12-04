"""Sidecar and ``--no-mux`` subtitle file names across one run of ``dl``, through the real title loop."""

from __future__ import annotations

import inspect
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import unshackle.commands.dl as dl_module
from tests.core.test_download_archive_loop import EXAMPLE, Harness
from unshackle.commands.dl import dl
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DOWNLOAD_LICENCE_ONLY
from unshackle.core.dl_options import DEFAULT_DOWNLOAD_PARAMS
from unshackle.core.titles import Episode
from unshackle.core.tracks import Audio, Subtitle, Tracks


class SUBBED(EXAMPLE):
    """Episodes with one video, an audio track per codec in ``audio``, and an English subtitle per id in ``subs``."""

    NO_SUBTITLES = False

    def __init__(self, count: int, audio: tuple[Audio.Codec, ...], subs: tuple[str, ...]) -> None:
        super().__init__(720, count)
        self.audio = audio
        self.subs = subs

    def get_tracks(self, title: Episode) -> Tracks:
        tracks = super().get_tracks(title)
        tracks.audio = [
            Audio(id_=f"a{title.number}-{codec.name}", url="https://example.invalid/a", language="en", codec=codec)
            for codec in self.audio
        ]
        tracks.subtitles = [
            Subtitle(
                id_=f"{sub}{title.number}", url="https://example.invalid/s", language="en", codec=Subtitle.Codec.SubRip
            )
            for sub in self.subs
        ]
        return tracks


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Run ``dl.result`` to the end with downloads and muxing faked; each subtitle file holds its track id."""
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp")
    monkeypatch.setattr(config.directories, "downloads", tmp_path / "out")
    monkeypatch.setattr(config, "subtitle", {})
    monkeypatch.setattr("unshackle.core.providers.search_metadata", lambda *a, **k: None)
    monkeypatch.setattr(
        dl_module, "load_tracks", lambda service, title, **k: setattr(title, "tracks", service.get_tracks(title))
    )
    monkeypatch.setattr(dl_module.tags, "tag_file", lambda *a, **k: None)
    monkeypatch.setattr(dl_module.MediaInfo, "parse", lambda *a, **k: SimpleNamespace(general_tracks=[]))
    monkeypatch.setattr(
        Episode,
        "get_filename",
        lambda self, *a, folder=False, **k: "Example" if folder else f"Example.S01E{self.number:02}",
    )
    monkeypatch.setattr(dl_module, "dispatch", lambda *a, **k: None)

    def download(tracks: list[Any], *a: Any, **k: Any) -> None:
        config.directories.temp.mkdir(parents=True, exist_ok=True)
        for track in tracks:
            track.path = config.directories.temp / f"{track.id}.{'srt' if isinstance(track, Subtitle) else 'bin'}"
            track.path.write_text(
                f"1\n00:00:01,000 --> 00:00:02,000\n{track.id}\n" if isinstance(track, Subtitle) else "x"
            )

    monkeypatch.setattr(dl_module, "download_tracks_in_passes", download)
    muxes: list[int] = []

    def mux(self: Tracks, *a: Any, **k: Any) -> tuple[Path, int, list[str]]:
        muxes.append(1)
        path = config.directories.temp / f"mux-{len(muxes)}.mkv"
        path.write_text("mux")
        return path, 0, []

    monkeypatch.setattr(Tracks, "mux", mux)

    def invoke(
        count: int = 1,
        audio: tuple[Audio.Codec, ...] = (Audio.Codec.AAC,),
        subs: tuple[str, ...] = ("s",),
        **flags: Any,
    ) -> dl:
        cmd = Harness.__new__(Harness)
        cmd.log = logging.getLogger("sidecar-run-names")
        cmd.service = "EXAMPLE"
        cmd.completed_files = []
        cmd.already_present = []
        cmd.skipped_titles = []
        cmd.skipped_subtitles = []
        kwargs: dict[str, Any] = {}
        for name, param in inspect.signature(dl.result).parameters.items():
            if name in DEFAULT_DOWNLOAD_PARAMS:
                kwargs[name] = DEFAULT_DOWNLOAD_PARAMS[name]
            elif name not in ("self", "service"):
                kwargs[name] = None if param.default is inspect.Parameter.empty else param.default
        kwargs.update(quality=[], vcodec=[], acodec=[], range_=[], wanted=[], cdm_only=None, downloads=1)
        kwargs.update(flags)
        try:
            cmd.result(SUBBED(count, audio, subs), **kwargs)
        finally:
            DOWNLOAD_CANCELLED.clear()
            DOWNLOAD_LICENCE_ONLY.clear()
        return cmd

    return invoke


def subtitle_ids(folder: Path) -> dict[str, str]:
    """Each subtitle file in ``folder`` by name, with the track id it holds."""
    return {p.name: p.read_text().split("\n")[2] for p in sorted(folder.glob("*.srt"))}


@pytest.mark.parametrize("flags", [{"mux_subtitles": False}, {"no_mux": True}], ids=["sidecar", "no-mux"])
def test_a_template_name_two_titles_share_keeps_both_files(run: Any, tmp_path: Path, flags: dict) -> None:
    config.subtitle["file_name_template"] = "{code}"
    done = run(count=2, **flags)
    folder = tmp_path / "out" / "Example"
    assert subtitle_ids(folder) == {"en.srt": "s1", "en.2.srt": "s2"}
    assert {folder / "en.srt", folder / "en.2.srt"} <= set(done.completed_files)


def test_each_split_audio_output_gets_sidecars_named_after_it(run: Any, tmp_path: Path) -> None:
    codecs = [Audio.Codec.AAC, Audio.Codec.AC3]
    done = run(audio=tuple(codecs), acodec=codecs, split_audio=True, mux_subtitles=False)
    folder = tmp_path / "out" / "Example"
    assert sorted(p.name for p in folder.glob("*.mkv")) == ["Example.S01E01.AC3.mkv", "Example.S01E01.mkv"]
    assert subtitle_ids(folder) == {"Example.S01E01.AC3.en.srt": "s1", "Example.S01E01.en.srt": "s1"}
    assert {folder / "Example.S01E01.en.srt", folder / "Example.S01E01.AC3.en.srt"} <= set(done.completed_files)
