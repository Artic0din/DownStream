"""Direct unit tests for shared service helpers in downstream.services._common."""

from __future__ import annotations

import gc
import weakref
from collections import deque
from types import SimpleNamespace

import pytest
import requests

from downstream.services._common.brightcove import parse_brightcove_cue_points
from downstream.services._common.concurrency_lease import ConcurrencyLease, weak_token_provider
from downstream.services._common.dai import DAI_HLS_STREAM_URL, is_dai_ad_segment


def test_parse_brightcove_cue_points_handles_named_numbered_and_bounds() -> None:
    cues = [
        {"type": "CODE", "name": "Recap Start", "time": 12.5},
        {"type": "CODE", "name": "Intro", "time": 0},
        {"type": "CODE", "name": "Chapter 1", "time": 300},
        {"type": "CODE", "name": "Chapter 2: The Return", "time": 420},
        {"type": "CODE", "name": "Chapter 3: \ud800", "time": 500},
        {"type": "CODE", "name": "Credits", "time": 300},
        {"type": "CODE", "name": "End Credits", "time": 1_740.25},
        {"type": "AD", "name": "Intro", "time": 20},
        {"type": "CODE", "name": "Credits", "time": 1_800},
        {"type": "CODE", "name": "Credits", "time": 360_000},
    ]

    without_numbered = parse_brightcove_cue_points(cues, duration_ms=1_800_000)
    assert [(c.timestamp, c.name) for c in without_numbered] == [
        ("00:00:00.000", "Intro"),
        ("00:00:12.500", "Recap"),
        ("00:05:00.000", "Credits"),
        ("00:29:00.250", "Credits"),
    ]

    with_numbered = parse_brightcove_cue_points(cues, duration_ms=1_800_000, allow_numbered_chapters=True)
    assert [(c.timestamp, c.name) for c in with_numbered] == [
        ("00:00:00.000", "Intro"),
        ("00:00:12.500", "Recap"),
        ("00:05:00.000", "Chapter 1"),
        ("00:07:00.000", "Chapter 2: The Return"),
        ("00:29:00.250", "Credits"),
    ]


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        (SimpleNamespace(absolute_uri="https://redirector.googlevideo.com/videoplayback/a.ts"), True),
        (SimpleNamespace(uri="https://redirector.googlevideo.com/ad.ts"), True),
        (SimpleNamespace(uri="//redirector.googlevideo.com/ad.ts", absolute_uri="https://cdn.example/ad.ts"), True),
        (SimpleNamespace(absolute_uri="https://googlevideo.com/ad.ts"), True),
        (SimpleNamespace(absolute_uri="https://cdn.example.invalid/redirector.googlevideo.com/seg.ts"), False),
        (SimpleNamespace(uri="https://cdn.example.invalid/content.ts"), False),
        (SimpleNamespace(uri="https://[::1/malformed.ts"), False),
        (SimpleNamespace(), False),
    ],
)
def test_is_dai_ad_segment_matches_only_googlevideo_hosts(segment: object, expected: bool) -> None:
    assert is_dai_ad_segment(segment) is expected
    assert DAI_HLS_STREAM_URL.format(content_source="123", video="456") == (
        "https://dai.google.com/ondemand/v1/hls/content/123/vid/456/stream"
    )


def test_is_dai_ad_segment_exact_host_pins_to_single_host() -> None:
    redirector = SimpleNamespace(uri="https://redirector.googlevideo.com/ad.ts")
    other_sub = SimpleNamespace(uri="https://rr1---sn.googlevideo.com/seg.ts")
    assert is_dai_ad_segment(redirector, exact_host="redirector.googlevideo.com") is True
    assert is_dai_ad_segment(other_sub, exact_host="redirector.googlevideo.com") is False
    assert is_dai_ad_segment(other_sub) is True


def test_is_dai_ad_segment_handles_malformed_absolute_uri_property() -> None:
    class BrokenSegment:
        uri = "HTTPS://[broken/ad.ts"

        @property
        def absolute_uri(self) -> str:
            raise ValueError("Invalid IPv6 URL")

    assert is_dai_ad_segment(BrokenSegment()) is False


def test_weak_token_provider_returns_none_after_owner_is_collected() -> None:
    class Owner:
        def token(self) -> str:
            return "live-token"

    owner = Owner()
    ref = weakref.ref(owner)
    provider = weak_token_provider(owner.token)
    assert provider() == "live-token"

    del owner
    gc.collect()
    assert ref() is None
    assert provider() is None


def test_concurrency_lease_base_handles_deferral_and_releases_once() -> None:
    class _Deferred(Exception):
        pass

    class _Denied(Exception):
        pass

    class _FakeTransport:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    applied: list[str] = []
    heartbeats: list[int] = []
    releases: list[int] = []

    class _TestLease(ConcurrencyLease):
        _thread_name = "test-lease"
        _logger_name = "TEST"
        _defer_exception = _Deferred
        _denied_exception = _Denied

        def _apply_token(self, token: str) -> None:
            applied.append(token)

        def _send_heartbeat(self) -> int:
            heartbeats.append(len(heartbeats) + 1)
            return 200

        def _send_release(self) -> None:
            releases.append(1)

    outcomes: deque[Exception | str] = deque([_Deferred(), "fresh-token"])
    waits = deque([False, False, True])

    def provider() -> str | None:
        item = outcomes.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    transport = _FakeTransport()
    lease = _TestLease(token_provider=provider, interval=10, transport=transport, autostart=False)
    lease._stopped = SimpleNamespace(
        wait=lambda _t: waits.popleft(),
        is_set=lambda: False,
        set=lambda: None,
    )  # type: ignore[assignment]
    lease._run()

    assert applied == ["fresh-token"]
    assert heartbeats == [1]
    assert releases == [1]
    assert transport.closed is True

    # Idempotent release after close.
    lease._release()
    assert releases == [1]

    # Heartbeat HTTP failure cap stops and releases.
    class _FailingLease(_TestLease):
        def _send_heartbeat(self) -> int:
            heartbeats.append(99)
            raise requests.ConnectionError("down")

    transport2 = _FakeTransport()
    lease2 = _FailingLease(token_provider=lambda: "tok", interval=10, transport=transport2, autostart=False)
    lease2._stopped = SimpleNamespace(wait=lambda _t: False, is_set=lambda: False, set=lambda: None)  # type: ignore[assignment]
    lease2._run()
    assert heartbeats.count(99) == 3
    assert transport2.closed is True

    # Close arriving during a token refresh still applies the rotated token before release DELETE.
    release_tokens: list[str] = []
    current_token = ["initial-token"]
    mid_refresh_stopped = [False]

    class _CloseDuringRefreshLease(_TestLease):
        def _apply_token(self, token: str) -> None:
            current_token[0] = token

        def _send_heartbeat(self) -> int:
            raise AssertionError("heartbeat must be skipped when close landed mid-refresh")

        def _send_release(self) -> None:
            release_tokens.append(current_token[0])

    def rotating_provider() -> str:
        mid_refresh_stopped[0] = True
        return "rotated-token"

    transport3 = _FakeTransport()
    lease3 = _CloseDuringRefreshLease(
        token_provider=rotating_provider, interval=10, transport=transport3, autostart=False
    )
    lease3._stopped = SimpleNamespace(
        wait=lambda _t: mid_refresh_stopped[0],
        is_set=lambda: mid_refresh_stopped[0],
        set=lambda: None,
    )  # type: ignore[assignment]
    lease3._run()
    assert release_tokens == ["rotated-token"]
    assert transport3.closed is True
