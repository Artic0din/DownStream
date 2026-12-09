"""The dl option table: which dl options the REST API takes, their API defaults, UI metadata, and remote forwarding."""

from dataclasses import dataclass
from typing import Any, Literal, get_args

import click

from downstream.downloader.core.tracks.priority import PRIORITY_CONFIG
from downstream.downloader.core.utils.service_params import cast_service_options

# Config keys accepted as natural names for params whose Python name dodges a builtin.
DL_OPTION_ALIASES = {"range": "range_", "list": "list_"}
DL_OPTION_API_NAMES = {click_name: api_name for api_name, click_name in DL_OPTION_ALIASES.items()}

RemoteKind = Literal["langs", "audio_codecs", "flag"]
UiKind = Literal["flag", "text", "int", "number", "list", "int_list"]

VIDEO_CODEC_CHOICES: tuple[str, ...] = (
    "avc",
    "H.264",
    "hevc",
    "H.265",
    "vc1",
    "VC-1",
    "vp8",
    "VP8",
    "vp9",
    "VP9",
    "av1",
    "AV1",
)
VIDEO_RANGE_CHOICES: tuple[str, ...] = ("SDR", "HLG", "HDR10", "HDR10+", "DV", "HYBRID")
SUBTITLE_FORMAT_CHOICES: tuple[str, ...] = (
    "subrip",
    "srt",
    "substationalpha",
    "ssa",
    "substationalphav4",
    "ass",
    "timedtextmarkuplang",
    "ttml",
    "webvtt",
    "vtt",
    "sami",
    "smi",
    "microdvd",
    "sub",
    "mpl2",
    "tmp",
    "fttml",
    "stpp",
    "fvtt",
    "wvtt",
    "original",
)
SDH_MODE_CHOICES: tuple[str, ...] = ("off", "instead", "in_addition")
TVDB_ORDER_CHOICES: tuple[str, ...] = ("official", "dvd", "absolute", "alternate", "regional")
EXISTING_FILE_POLICY_CHOICES: tuple[str, ...] = ("replace", "skip", "keep_both")


@dataclass(frozen=True)
class UiOption:
    """Presentation metadata for exposing a ``dl`` option in the web UI."""

    kind: UiKind
    help: str
    choices: tuple[str, ...] = ()
    flag: str | None = None
    api_only: bool = False
    since_6: bool = False


@dataclass(frozen=True)
class ApiOption:
    """A dl option that a REST API client can set, with its API default and web UI disposition.

    ``remote`` names how a remote client sends the option to the server in ``dl_params``, for a service that
    reads it from ``ctx.parent.params``.

    Every REST API option sets either ``ui`` (exposed in ``downstream.web.options``) or ``ui_excluded`` (a short
    reason why the web UI intentionally omits it), keeping the core table and web UI in lockstep.
    """

    default: Any
    remote: RemoteKind | None = None
    ui: UiOption | None = None
    ui_excluded: str | None = None

    def __post_init__(self) -> None:
        if self.ui is not None and self.ui_excluded is not None:
            raise ValueError("ApiOption cannot set both ui and ui_excluded")


CLI_ONLY = None

DL_OPTIONS: dict[str, ApiOption | None] = {
    "profile": ApiOption(
        None,
        ui=UiOption("text", "Profile to use for Credentials and Cookies (if available)."),
    ),
    "quality": ApiOption(
        [],
        ui=UiOption("int_list", "Download Resolution(s), defaults to the best available resolution."),
    ),
    "vcodec": ApiOption(
        [],
        ui=UiOption("list", "Video Codec(s) to download, defaults to any codec.", VIDEO_CODEC_CHOICES),
    ),
    "acodec": ApiOption(
        [],
        remote="audio_codecs",
        ui=UiOption("text", "Audio Codec(s) to download (comma-separated), e.g., 'AAC,EC3'. Defaults to any."),
    ),
    "vbitrate": ApiOption(
        None,
        ui=UiOption("int", "Video Bitrate to download (in kbps), defaults to highest available."),
    ),
    "abitrate": ApiOption(
        None,
        ui=UiOption("int", "Audio Bitrate to download (in kbps), defaults to highest available."),
    ),
    "vbitrate_range": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Video Bitrate range in kbps (e.g., '6000-7000'). Selects the highest bitrate within the range.",
        ),
    ),
    "abitrate_range": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Audio Bitrate range in kbps (e.g., '128-256'). Selects the highest bitrate within the range.",
        ),
    ),
    "range": ApiOption(
        ["SDR"],
        ui=UiOption("list", "Video Color Range(s) to download, defaults to SDR.", VIDEO_RANGE_CHOICES),
    ),
    "channels": ApiOption(
        None,
        ui=UiOption(
            "number", "Audio Channel(s) to download. Matches sub-channel layouts like 5.1 with 6.0 implicitly."
        ),
    ),
    "no_atmos": ApiOption(
        False,
        ui=UiOption("flag", "Exclude Dolby Atmos audio tracks when selecting audio.", flag="--noatmos"),
    ),
    "range_priority": ApiOption(
        None,
        ui=UiOption(
            "list",
            "Ranges AUTO tries in order when -r is not given, e.g. 'DV+HDR10+,DV,HDR10,SDR'. Defaults to video.range_priority.",
        ),
    ),
    "vcodec_priority": ApiOption(
        None,
        ui=UiOption(
            "list",
            "Video codecs AUTO prefers in order when -v is not given, e.g. 'HEVC,AVC,OTHER'. Defaults to video.codec_priority.",
        ),
    ),
    "acodec_priority": ApiOption(
        None,
        ui=UiOption(
            "list",
            "Audio formats AUTO prefers in order, e.g. 'ATMOS,EC3,AC3,AAC'. Defaults to audio.codec_priority.",
        ),
    ),
    "audio_quality_priority": ApiOption(
        None,
        ui=UiOption(
            "list",
            "Channel layouts AUTO prefers in order, bitrate breaking ties, e.g. '7.1,5.1,2.0'. Defaults to audio.channel_priority.",
        ),
    ),
    "wanted": ApiOption([], ui_excluded="Set automatically by DownStream per episode."),
    "latest_episode": ApiOption(False, ui_excluded="Sonarr selects episodes via wanted rather than latest-episode."),
    "latest_episodes": ApiOption(None, ui_excluded="Sonarr selects episodes via wanted rather than latest-episodes."),
    "max_downloads": ApiOption(None, ui_excluded="Batch CLI cap; Sonarr schedules individual episode jobs."),
    "lang": ApiOption(
        ["orig"],
        remote="langs",
        ui=UiOption(
            "list",
            "Language(s) wanted for Video and Audio (comma-separated). Use 'orig' to select the original language, e.g. 'orig,en' for both original and English. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
        ),
    ),
    "language": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Language the service uses, e.g. 'en-GB'. Defaults to services.<TAG>.default_language. Without -l, -al or -sl it also selects that language's tracks.",
        ),
    ),
    "country": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Country the service uses, a two-letter code such as 'AU'. Defaults to services.<TAG>.default_country.",
        ),
    ),
    "v_lang": ApiOption(
        [],
        remote="langs",
        ui=UiOption(
            "list",
            "Language wanted for Video. You would use this if the video language doesn't match the audio. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
        ),
    ),
    "a_lang": ApiOption(
        [],
        remote="langs",
        ui=UiOption(
            "list",
            "Language wanted for Audio, overrides -l/--lang for audio tracks. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
        ),
    ),
    "s_lang": ApiOption(
        ["all"],
        remote="langs",
        ui=UiOption(
            "list",
            "Language wanted for Subtitles. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
        ),
    ),
    "require_audio": ApiOption(
        [],
        ui=UiOption(
            "list",
            "Audio languages that must exist. The title fails even with --best-available.",
            since_6=True,
        ),
    ),
    "require_video": ApiOption(
        [],
        ui=UiOption(
            "list",
            "Video languages that must exist. The title fails even with --best-available.",
            since_6=True,
        ),
    ),
    "require_subs": ApiOption(
        [],
        ui=UiOption(
            "list",
            "Required subtitle languages. Downloads all subtitles only if these languages exist. Cannot be used with --s-lang.",
        ),
    ),
    "skip_missing": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Skip a title that misses a required language or track and continue with the next title.",
        ),
    ),
    "skip_existing": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Skip resolved variants recorded in the completion archive (does not check files on disk).",
        ),
    ),
    "force": ApiOption(
        False,
        ui=UiOption("flag", "Bypass the completion archive check for this run."),
    ),
    "forced_subs": ApiOption(
        False,
        remote="flag",
        ui=UiOption("flag", "Include forced subtitle tracks."),
    ),
    "forced_subs_only": ApiOption(
        False,
        ui=UiOption("flag", "Download forced subtitle tracks and no other subtitle tracks.", since_6=True),
    ),
    "forced_s_lang": ApiOption(
        [],
        ui=UiOption(
            "list",
            "Languages wanted for forced subtitles, implies -fs. Keeps forced subs only in these languages. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
        ),
    ),
    "sdh_mode": ApiOption(
        None,
        ui=UiOption(
            "text",
            "SDH and CC subtitles: 'off' drops them and skips Closed Caption extraction, 'instead' takes them in place of the plain track of their language, 'in_addition' keeps both. Default: subtitle.sdh_mode in the config, else in_addition.",
            SDH_MODE_CHOICES,
        ),
    ),
    "exact_lang": ApiOption(
        False,
        remote="flag",
        ui=UiOption(
            "flag",
            "Use exact language matching (no variants). With this flag, -l es-419 matches ONLY es-419, not es-ES or other variants.",
        ),
    ),
    "sub_format": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Set Output Subtitle Format, only converting if necessary. Use 'original' to keep source format.",
            SUBTITLE_FORMAT_CHOICES,
        ),
    ),
    "sub_font": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Font for subtitles converted to ASS, with the subtitle.ass_style look. Implies --sub-format ASS.",
        ),
    ),
    "subtitle_track_name_template": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Name muxed subtitle tracks from {name} {native} {tag} {code} {CODE} {region} {variant}, for example '{name} [{variant}]'. Overrides subtitle.track_name_template.",
            flag="--sub-track-name-template",
        ),
    ),
    "subtitle_file_name_template": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Name sidecar and --no-mux subtitle files from {base} {tag} {code} {CODE} {name} {region} {flag} {bracket} {variant}, for example '{base}.{tag}{flag}'; the extension is added. Overrides subtitle.file_name_template.",
            flag="--sub-file-name-template",
        ),
    ),
    "video_only": ApiOption(False, ui=UiOption("flag", "Only download video tracks.")),
    "audio_only": ApiOption(False, ui=UiOption("flag", "Only download audio tracks.")),
    "subs_only": ApiOption(False, ui=UiOption("flag", "Only download subtitle tracks.")),
    "chapters_only": ApiOption(False, ui=UiOption("flag", "Only download chapter markers.")),
    "no_subs": ApiOption(False, ui=UiOption("flag", "Do not download subtitle tracks.")),
    "skip_subtitle_errors": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "A subtitle track that fails to download is left out instead of failing the download. Taken by downloader serve, not by the command line.",
            api_only=True,
        ),
    ),
    "no_audio": ApiOption(False, ui=UiOption("flag", "Do not download audio tracks.")),
    "no_chapters": ApiOption(False, ui=UiOption("flag", "Do not download chapter markers.")),
    "no_video": ApiOption(False, ui=UiOption("flag", "Do not download video tracks.")),
    "no_attachments": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Do not download or mux attachments (cover art, subtitle fonts, and files the service attaches).",
            since_6=True,
        ),
    ),
    "audio_description": ApiOption(False, ui=UiOption("flag", "Download audio description tracks.")),
    "audio_description_only": ApiOption(
        False,
        ui=UiOption("flag", "Download audio description tracks and no standard audio tracks.", since_6=True),
    ),
    "slow": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Add a delay between each Title download to act more like a real device. Use --slow for a 60-120s delay, or --slow MIN-MAX (e.g., --slow 20-40) for a custom range. Minimum delay is 20 seconds.",
        ),
    ),
    "split_audio": ApiOption(
        None,
        ui=UiOption("text", "Create separate output files per audio codec instead of merging all audio."),
    ),
    "skip_dl": ApiOption(False, ui_excluded="Unattended web downloads always fetch media."),
    "license_first": ApiOption(
        False,
        ui=UiOption("flag", "Get the content keys of every track of a title before any track of the title downloads."),
    ),
    "all_drm": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "License each track with both Widevine and PlayReady. Needs a CDM for each DRM system.",
            since_6=True,
        ),
    ),
    "export": ApiOption(False, ui_excluded="Interactive CLI track/key export makes no sense unattended."),
    "cdm_only": ApiOption(
        None,
        ui=UiOption("text", "Only use CDM, or only use Key Vaults for retrieval of Decryption Keys."),
    ),
    "proxy": ApiOption(
        None,
        ui=UiOption(
            "text", "Proxy URI to use. If a 2-letter country is provided, it will try to get a proxy from the config."
        ),
    ),
    "no_proxy": ApiOption(False, ui=UiOption("flag", "Force disable all proxy use.")),
    "no_proxy_download": ApiOption(
        False,
        ui=UiOption("flag", "Bypass proxy for all downloads. Manifest, license, and auth still use proxy."),
    ),
    "proxy_download": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Proxy for the downloads only, in the same form as --proxy. Manifest, license, and auth use --proxy.",
            since_6=True,
        ),
    ),
    "no_folder": ApiOption(False, ui=UiOption("flag", "Disable folder creation for TV Shows.")),
    "no_source": ApiOption(
        False,
        ui=UiOption("flag", "Disable the source tag from the output file name and path."),
    ),
    "no_mux": ApiOption(False, ui=UiOption("flag", "Do not mux tracks into a container file.")),
    "mux_video": ApiOption(
        None,
        ui_excluded="Tri-state --mux-video/--no-mux-video switch; configure under muxing: in downstream.yaml.",
    ),
    "mux_audio": ApiOption(
        None,
        ui_excluded="Tri-state --mux-audio/--no-mux-audio switch; configure under muxing: in downstream.yaml.",
    ),
    "mux_subtitles": ApiOption(
        None,
        ui_excluded="Tri-state --mux-subtitles/--no-mux-subtitles switch; configure under muxing: in downstream.yaml.",
    ),
    "existing_file_policy": ApiOption(
        None,
        ui=UiOption(
            "text",
            "When an output file already exists: replace it, skip the new one, or keep both with a numbered name. Defaults to config existing_file_policy (replace).",
            EXISTING_FILE_POLICY_CHOICES,
        ),
    ),
    "sample": ApiOption(None, ui_excluded="Sample-only clips are not full episode downloads."),
    "include_sample": ApiOption(
        False,
        ui_excluded="Sample files next to muxed outputs would be picked up by episode joining and importing.",
    ),
    "workers": ApiOption(
        None,
        ui=UiOption("int", "Max workers/threads to download with per-track. Default depends on the downloader."),
    ),
    "adaptive_workers": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Scale per-track segment workers up to the --workers cap from measured CDN throughput and errors.",
            since_6=True,
        ),
    ),
    "download_processes": ApiOption(
        1,
        ui=UiOption(
            "int",
            "Split a track's segment downloads across this many processes; only engages for large segment batches (default 1).",
            since_6=True,
        ),
    ),
    "continue_downloads": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Keep completed segment files across runs and resume a previously failed download.",
            since_6=True,
        ),
    ),
    "downloads": ApiOption(1, ui=UiOption("int", "Amount of tracks to download concurrently.")),
    "worst": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Select the lowest bitrate track within the specified quality, or of the lowest resolution when no quality is set (requires -q/--quality before Downloader 7.0).",
        ),
    ),
    "best_available": ApiOption(
        False,
        ui=UiOption("flag", "Continue with best available quality if requested resolutions are not available."),
    ),
    "generate_dv": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "With -r HYBRID, make Dolby Vision from the HDR10+ metadata when a title has no Dolby Vision track.",
        ),
    ),
    "repack": ApiOption(False, ui=UiOption("flag", "Add REPACK tag to the output filename.")),
    "tag": ApiOption(
        None,
        ui=UiOption("text", "Set the Group Tag to be used, overriding the config tag and any tag rules."),
    ),
    "tmdb_id": ApiOption(
        None,
        ui=UiOption(
            "int",
            "Use this TMDB ID for tagging instead of an automatic search. Add --enrich to also take its title, year and original language.",
            flag="--tmdb",
        ),
    ),
    "imdb_id": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Use this IMDB ID (e.g. tt1375666) for tagging instead of an automatic search. Add --enrich to also take its title, year and original language.",
            flag="--imdb",
        ),
    ),
    "tvdb_id": ApiOption(
        None,
        ui=UiOption(
            "int",
            "Use this TVDB ID for --tvdb-order and tagging instead of looking the series up automatically. Add --enrich to also take its title, year and original language.",
            flag="--tvdb",
        ),
    ),
    "tvdb_order": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Renumber episodes to a TVDB season order. Services normally use 'official' (aired) order; a series' Streaming Order is 'alternate'. Defaults to the tvdb_order config option.",
            TVDB_ORDER_CHOICES,
        ),
    ),
    "continuous_episodes": ApiOption(
        False,
        ui_excluded="Renumbers episodes before wanted selection, which shifts Sonarr episode selectors.",
    ),
    "anilist_id": ApiOption(
        None,
        ui=UiOption(
            "text",
            "Use this AniList ID for tagging instead of an automatic search, or a MyAnimeList ID as mal:12345. Add --enrich to also take its title, year and original language. Combines with one of --tmdb, --imdb or --tvdb, which AniList does not know.",
            flag="--anilist",
        ),
    ),
    "enrich": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Overwrite the show title, year and original language with the external source's. Requires --tmdb, --imdb, --tvdb, or --anilist.",
        ),
    ),
    "daily": ApiOption(
        False,
        ui=UiOption(
            "flag",
            "Treat the title as daily/date-based content and fill missing air dates from TVDB during --enrich.",
        ),
    ),
    "output_dir": ApiOption(None, ui_excluded="Set automatically by DownStream's download staging path."),
    "output_template": ApiOption(
        None,
        ui=UiOption("text", "Override the filename template for this download."),
    ),
    "no_cache": ApiOption(False, ui=UiOption("flag", "Bypass title cache for this download.")),
    "reset_cache": ApiOption(False, ui=UiOption("flag", "Clear title cache before fetching.")),
    "select_titles": CLI_ONLY,
    "list": CLI_ONLY,
    "list_titles": CLI_ONLY,
    "import_file": CLI_ONLY,
    "cdm_name": CLI_ONLY,
    "remote": CLI_ONLY,
    "server": CLI_ONLY,
    "local_proxy": CLI_ONLY,
    "postscript": CLI_ONLY,
    "no_postscript": CLI_ONLY,
    "merge_video": CLI_ONLY,
    "real_video_bitrate": CLI_ONLY,
    "real_audio_bitrate": CLI_ONLY,
    "speed_limit": CLI_ONLY,
    "nfo": CLI_ONLY,
}
"""Every dl option, by its API and config name (``DL_OPTION_ALIASES`` gives the click name where it differs).

An option the REST API takes has an ``ApiOption``; a ``CLI_ONLY`` option never reaches dl from the API.
"""

DEFAULT_DOWNLOAD_PARAMS: dict[str, Any] = {name: option.default for name, option in DL_OPTIONS.items() if option}
UI_EXCLUDED_DL_OPTIONS: dict[str, str] = {
    name: option.ui_excluded for name, option in DL_OPTIONS.items() if option and option.ui_excluded is not None
}
# "" in one of these turns the config template off, as on the CLI, so it stays "" rather than reading as unset.
EMPTY_IS_A_VALUE = frozenset({"subtitle_track_name_template", "subtitle_file_name_template"})
FORWARDED_DL_PARAMS = [
    (name, option)
    for kind in get_args(RemoteKind)
    for name, option in DL_OPTIONS.items()
    if option and option.remote == kind
]


def cast_dl_params(cli: click.Command, params: dict[str, Any]) -> dict[str, Any]:
    """Cast each ``DEFAULT_DOWNLOAD_PARAMS`` parameter in ``params`` by its dl click type, under its dl option name.

    A missing, ``None`` or empty-string parameter, and an empty ``range``, take the API default, so
    ``output_dir: ""`` is not the working directory; an ``EMPTY_IS_A_VALUE`` ``""`` stays ``""``. A priority list
    keeps ``""`` and ``[]``, which clear the config's list for the job. A parameter outside ``DEFAULT_DOWNLOAD_PARAMS``
    never reaches dl, so API clients cannot set a new CLI option until the table opens it. Raises
    ``click.BadParameter``.
    """
    kept: dict[str, Any] = {}
    to_cast: dict[str, Any] = {}
    for key, default in DEFAULT_DOWNLOAD_PARAMS.items():
        value = params.get(key)
        empty_kept = key in EMPTY_IS_A_VALUE or key in PRIORITY_CONFIG
        if value is None or (value == "" and not empty_kept) or (key == "range" and value == []):
            value = default
        (kept if value is None else to_cast)[DL_OPTION_ALIASES.get(key, key)] = value
    try:
        return {**kept, **cast_service_options(cli.params, click.Context(cli), to_cast)}
    except click.BadParameter as e:
        name = (e.param.name if e.param else None) or ""
        key = DL_OPTION_API_NAMES.get(name, name)
        raise click.BadParameter(f"Invalid {key}: {e.message}") from e
