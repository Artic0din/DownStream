"""DV5 confirmation tests: does the merged manifest keep a Dolby Vision group?

The research record decoded Netflix's DV5 profile names and a live NAS run showed they
return a 1920x1080 ladder up to 3672 kbps that DownStream never requests today. These tests pin
the merge behaviour so the DV5 group survives SD/HD/UHD merging and is licensed against
the SD DRM header like every other enhancement group.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

from pywidevine.pssh import PSSH

from downstream.services.NF.playback import merge_android_manifests

DV5_PROFILE = "hevc-dv5-main10-L40-dash-cenc-prk-do"


def _sample_config_dv5() -> dict[str, object]:
    return {
        "endpoints": {
            "manifest": "https://netflix.test/manifest",
            "license": "https://netflix.test/license",
        },
        "profiles": {
            "video": ["hevc-dv5-main10-L40-dash-cenc-prk-do"],
            "video_sd": ["playready-h264bpl30-dash"],
            "video_hd": ["playready-h264hpl40-dash"],
            "video_uhd": [
                "hevc-main10-L51-dash-cenc",
                DV5_PROFILE,
            ],
            "audio": ["ddplus-5.1-dash"],
            "subtitles": ["webvtt-lssdh-ios8"],
        },
    }


def _manifest(height: int, kid: UUID, profile: str) -> dict[str, object]:
    pssh = PSSH.new(system_id=UUID("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"), key_ids=[kid])
    return {
        "links": {"license": {"href": f"https://netflix.test/lic/{profile}"}},
        "video_tracks": [
            {
                "drmHeader": {"bytes": pssh.dumps()},
                "streams": [
                    {
                        "downloadable_id": f"v-{profile}-{height}",
                        "urls": [{"url": "https://cdn.test/v.mp4"}],
                        "content_profile": profile,
                        "bitrate": 3672,
                        "res_w": 1920,
                        "res_h": height,
                        "drmHeaderId": kid.hex,
                    }
                ],
            }
        ],
        "audio_tracks": [{"language": "en", "streams": []}],
        "timedtexttracks": [{"hydrated": True, "language": "en"}],
    }


def test_merge_keeps_a_dv5_group_and_licenses_it_against_the_sd_header() -> None:
    """A DV5 UHD group must survive the merge with the SD DRM header attached."""
    sd_kid = UUID("11111111-1111-1111-1111-111111111111")
    uhd_kid = UUID("33333333-3333-3333-3333-333333333333")

    sd = _manifest(540, sd_kid, "playready-h264bpl30-dash")
    uhd = _manifest(1080, uhd_kid, DV5_PROFILE)

    merged = merge_android_manifests(sd, None, [uhd])

    profiles = [stream["content_profile"] for group in merged["video_tracks"] for stream in group["streams"]]
    assert DV5_PROFILE in profiles, f"DV5 profile lost in merge; got {profiles}"

    dv5_group = next(
        group for group in merged["video_tracks"] if any(s["content_profile"] == DV5_PROFILE for s in group["streams"])
    )
    sd_header = sd["video_tracks"][0]["drmHeader"]
    assert dv5_group["drmHeader"] == sd_header, "DV5 group must inherit the SD DRM header"

    heights = [s["res_h"] for s in dv5_group["streams"]]
    assert max(heights) == 1080


def test_android_playback_requests_dv5_profiles_when_configured() -> None:
    """AndroidPlayback must put the configured DV5 names on the wire for video_uhd."""
    from downstream.services.NF.playback import AndroidPlayback

    captured: list[dict[str, object]] = []

    class CapturingMsl:
        def request(self, endpoint, *, params, application_data, user_auth):
            captured.append(application_data)
            height = 540 if len(captured) == 1 else 1080
            kid = UUID(f"{len(captured)}" * 8 + "-1111-1111-1111-111111111111")
            return _manifest(height, kid, DV5_PROFILE if height == 1080 else "playready-h264bpl30-dash")

    playback = AndroidPlayback(
        android=SimpleNamespace(
            msl=CapturingMsl(),
            esn="NFANDROID1-TEST",
            user_auth={"scheme": "USER_ID_TOKEN", "authdata": {}},
        ),
        cdm=SimpleNamespace(security_level=1),
        config=_sample_config_dv5(),
        log=SimpleNamespace(warning=lambda *a, **k: None, info=lambda *a, **k: None),
    )
    title = SimpleNamespace(id=80057281, data={"episodeId": 80057281})

    playback.request_manifest(title)

    requested = [
        profile
        for call in captured
        for profile in call["params"]["profiles"]  # type: ignore[index]
    ]
    assert DV5_PROFILE in requested, "DV5 profile was never requested; got {}".format(sorted(set(requested)))
