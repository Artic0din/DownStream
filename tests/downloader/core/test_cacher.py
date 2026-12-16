import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from threading import Event
from typing import IO, Any

import jwt
import pytest

from downstream.downloader.core import cacher
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.titles import Album, Episode, Movie, Movies, Series, Song

CLOSE = timedelta(seconds=5)


def set_zone(monkeypatch: pytest.MonkeyPatch, zone: str) -> None:
    monkeypatch.setenv("TZ", zone)
    time.tzset()


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Let a test change the process time zone, and put it back afterwards."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    yield lambda name: set_zone(monkeypatch, name)
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cacher:
    monkeypatch.setattr(cacher.config.directories, "cache", tmp_path)
    return Cacher("TAG")


def test_seconds_until_expiration_ignore_the_1970_utc_offset(zone) -> None:  # type: ignore[no-untyped-def]
    zone("Asia/Kathmandu")
    if time.localtime(0).tm_gmtoff == time.localtime().tm_gmtoff:
        pytest.skip("zone data missing: the 1970 offset equals the current one")
    assert abs(Cacher.resolve_datetime(283) - (datetime.now() + timedelta(seconds=283))) < CLOSE


@pytest.mark.parametrize("value", [283, 283.5, "283"])
def test_small_number_is_seconds_until_expiration(value: object) -> None:
    assert abs(Cacher.resolve_datetime(value) - (datetime.now() + timedelta(seconds=283))) < CLOSE  # type: ignore[arg-type]


@pytest.mark.parametrize("offset", [-3600, 3600])
def test_unix_timestamp_is_absolute_also_when_it_is_in_the_past(offset: int) -> None:
    stamp = int(time.time()) + offset
    assert Cacher.resolve_datetime(stamp) == datetime.fromtimestamp(stamp)
    assert Cacher.resolve_datetime(stamp * 1000) == datetime.fromtimestamp(stamp)


def test_iso_string_with_utc_offset_becomes_naive_local_time() -> None:
    moment = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    expected = datetime.fromtimestamp(moment.timestamp())
    assert Cacher.resolve_datetime(moment.isoformat()) == expected
    assert Cacher.resolve_datetime(moment.strftime("%Y-%m-%dT%H:%M:%SZ")) == expected
    assert Cacher.resolve_datetime(moment) == expected


@pytest.mark.parametrize("value", [float("inf"), 10**17, "not a time"])
def test_unusable_value_raises_value_error(value: object) -> None:
    with pytest.raises(ValueError):
        Cacher.resolve_datetime(value)  # type: ignore[arg-type]


def test_expired_jwt_is_stored_as_expired(cache: Cacher) -> None:
    entry = cache.get("key")
    entry.set(jwt.encode({"exp": int(time.time()) - 60}, "k" * 32, algorithm="HS256"))
    assert entry.expired


def test_jwt_without_exp_is_stored_with_no_expiration(cache: Cacher) -> None:
    token = jwt.encode({"sub": "user"}, "k" * 32, algorithm="HS256")
    cache.get("key").set(token)
    stored = cache.get("key")
    assert stored.data == token
    assert stored.expiration is None


def test_expiration_survives_a_change_of_time_zone(cache: Cacher, zone) -> None:  # type: ignore[no-untyped-def]
    zone("UTC")
    cache.get("key").set({"a": 1}, expiration=300)
    zone("America/Denver")
    entry = cache.get("key")
    assert entry.data == {"a": 1}
    assert abs(entry.expiration - (datetime.now() + timedelta(seconds=300))) < CLOSE


def test_entry_without_expires_at_reads_its_local_expiration(cache: Cacher) -> None:
    entry = cache.get("key")
    expires = datetime.now() + timedelta(seconds=300)
    payload = {"data": {"a": 1}, "expiration": expires.isoformat(), "version": 1}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf8")
    payload["crc32"] = cacher.zlib.crc32(canonical)
    entry.path.parent.mkdir(parents=True, exist_ok=True)
    entry.path.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")), encoding="utf8")

    loaded = cache.get("key")
    assert loaded.data == {"a": 1}
    assert not loaded.expired
    assert loaded.expiration is not None
    assert abs(loaded.expiration - expires) < CLOSE


def test_cacher_writes_plain_json_without_jsonpickle_markers(cache: Cacher) -> None:
    entry = cache.get("plain")
    entry.set({"token": "abc", "count": 2}, expiration=300)

    raw_text = entry.path.read_text(encoding="utf8")
    assert "py/" not in raw_text
    parsed = json.loads(raw_text)
    assert parsed["data"] == {"token": "abc", "count": 2}
    assert isinstance(parsed["expires_at"], (int, float))
    assert isinstance(parsed["crc32"], int)


def test_cacher_does_not_execute_jsonpickle_reduce_payloads(cache: Cacher, tmp_path: Path) -> None:
    marker = tmp_path / "pwned.txt"
    payload = {
        "data": {
            "py/reduce": [
                {"py/function": "builtins.eval"},
                {"py/tuple": [f"open({str(marker)!r}, 'w').write('owned')"]},
            ]
        },
        "expiration": None,
        "expires_at": None,
        "version": 1,
    }
    payload["crc32"] = cacher.zlib.crc32(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf8"))
    entry = cache.get("exploit")
    entry.path.parent.mkdir(parents=True, exist_ok=True)
    entry.path.write_text(json.dumps(payload), encoding="utf8")

    loaded = cache.get("exploit")

    assert not marker.exists()
    assert not loaded
    assert loaded.data == {}


@pytest.mark.parametrize(
    "legacy_text",
    [
        json.dumps(
            {
                "data": {"token": "legacy"},
                "expiration": {"py/object": "datetime.datetime", "__reduce__": [{"py/type": "datetime.datetime"}, []]},
                "expires_at": 4102444800.0,
                "version": 1,
                "crc32": 12345,
            }
        ),
        (
            lambda p: json.dumps(
                {**p, "crc32": cacher.zlib.crc32(json.dumps(p, sort_keys=True, separators=(",", ":")).encode("utf8"))}
            )
        )(
            {
                "data": {"__downstream_type__": "movies", "items": [{"a": 1}]},
                "expiration": None,
                "expires_at": None,
                "version": 1,
            }
        ),
        '{"data": {}}}',
        "null",
        "{}",
    ],
    ids=["jsonpickle-object", "malformed-collection", "malformed-json", "non-object", "missing-fields"],
)
def test_cacher_invalidates_unreadable_or_legacy_cache_as_miss(cache: Cacher, legacy_text: str) -> None:
    entry = cache.get("legacy")
    entry.path.parent.mkdir(parents=True, exist_ok=True)
    entry.path.write_text(legacy_text, encoding="utf8")

    loaded = cache.get("legacy")

    assert not loaded
    assert loaded.data == {}
    # Writing a fresh value atomically replaces the unreadable legacy file.
    loaded.set({"token": "fresh"}, expiration=300)
    assert cache.get("legacy").data == {"token": "fresh"}


def test_cacher_reads_valid_tag_free_legacy_spaced_json_cache(cache: Cacher) -> None:
    payload = {"data": {"refresh": "abc"}, "expiration": None, "expires_at": None, "version": 1}
    legacy_crc = cacher.zlib.crc32(json.dumps(payload).encode("utf8"))
    entry = cache.get("legacy_plain")
    entry.path.parent.mkdir(parents=True, exist_ok=True)
    entry.path.write_text(json.dumps({**payload, "crc32": legacy_crc}), encoding="utf8")

    loaded = cache.get("legacy_plain")

    assert loaded.data == {"refresh": "abc"}
    assert loaded.expiration is None


def test_title_cacher_skips_cache_write_when_title_data_is_not_json_serializable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from downstream.downloader.core.title_cacher import TitleCacher

    monkeypatch.setattr(cacher.config.directories, "cache", tmp_path)
    monkeypatch.setattr(cacher.config, "title_cache_enabled", True)

    class CustomSvc:
        pass

    expected = Movies([Movie("movie-9999", CustomSvc, "Unserializable", data={"tags": {"a", "b"}, "path": tmp_path})])
    title_cacher = TitleCacher("CUSTOM")
    real_set = Cacher.set
    attempts: list[object] = []

    def spy_set(self: Cacher, data: Any, expiration: Any = None) -> Any:
        attempts.append(data)
        return real_set(self, data, expiration=expiration)

    monkeypatch.setattr(Cacher, "set", spy_set)

    result = title_cacher.get_cached_titles("movie-9999", lambda: expected)

    assert result is expected
    assert attempts == [expected]
    cache_key = title_cacher.generate_cache_key("movie-9999")
    assert not title_cacher.cacher.get(cache_key).path.exists()


def test_cacher_rejects_non_string_dict_keys_and_handles_deep_nesting_as_miss(
    cache: Cacher, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TypeError, match="keys must be strings"):
        cache.get("bad_keys").set({1: "a", "1": "b"})

    entry = cache.get("deep")
    entry.set({"ok": True})
    monkeypatch.setattr(cacher, "_payload_checksum", lambda _p: (_ for _ in ()).throw(RecursionError("deep")))
    loaded = cache.get("deep")
    assert not loaded
    assert loaded.data == {}


def test_cacher_rejects_tampered_checksum_and_outdated_version(cache: Cacher) -> None:
    entry = cache.get("checked")
    entry.set({"token": "good"}, expiration=300)
    raw = json.loads(entry.path.read_text(encoding="utf8"))

    with pytest.raises(ValueError, match="outdated"):
        cache.get("checked", version=2)

    raw["data"] = {"token": "tampered"}
    entry.path.write_text(json.dumps(raw, sort_keys=True, separators=(",", ":")), encoding="utf8")
    with pytest.raises(ValueError, match="checksum mismatch"):
        cache.get("checked")


def test_cacher_round_trips_title_collections_and_provider_metadata(cache: Cacher) -> None:
    class DemoSvc:
        pass

    movies = Movies([Movie("movie-1234", DemoSvc, "The Movie", year=2025, language="en-AU", data={"k": "v"})])
    now = datetime.now().replace(microsecond=0)
    movies.tmdb_data = {"detail": {"id": 42}, "fetched_at": now, "expires_at": now + timedelta(days=7)}  # type: ignore[attr-defined]
    cache.get("movies_key").set(movies, expiration=300)

    loaded_movies = cache.get("movies_key").data
    assert isinstance(loaded_movies, Movies)
    assert loaded_movies[0].name == "The Movie"
    assert loaded_movies[0].year == 2025
    assert str(loaded_movies[0].language) == "en-AU"
    assert loaded_movies[0].service.__name__ == "DemoSvc"
    assert loaded_movies.tmdb_data["detail"] == {"id": 42}
    assert loaded_movies.tmdb_data["expires_at"] == now + timedelta(days=7)

    series = Series(
        [
            Episode(
                "ep-1234",
                DemoSvc,
                "The Show",
                season=1,
                number=2,
                name="Pilot",
                air_date=date(2025, 1, 15),
                part=2,
                absolute=12,
                sport=True,
            )
        ]
    )
    cache.get("series_key").set(series, expiration=300)
    loaded_series = cache.get("series_key").data
    assert isinstance(loaded_series, Series)
    assert loaded_series[0].title == "The Show"
    assert loaded_series[0].air_date == date(2025, 1, 15)
    assert loaded_series[0].part == 2
    assert loaded_series[0].absolute == 12
    assert loaded_series[0].sport is True

    album = Album(
        [Song("song-1234", DemoSvc, "Track One", "Artist", "Album", track=1, position=3)],
        title="Album",
        artist="Artist",
        year=2024,
    )
    cache.get("album_key").set(album, expiration=300)
    loaded_album = cache.get("album_key").data
    assert isinstance(loaded_album, Album)
    assert loaded_album.title == "Album"
    assert loaded_album[0].position == 3


def test_concurrent_writes_leave_a_readable_cache(cache: Cacher, monkeypatch: pytest.MonkeyPatch) -> None:
    old, first, second = {"value": "old"}, {"value": "first"}, {"value": "second"}
    cache.get("key").set(old)
    real_fdopen = os.fdopen
    calls = 0
    first_half_written = Event()
    resume = Event()

    class PausingHandle:
        def __init__(self, handle: IO[bytes]) -> None:
            self.handle = handle

        def __enter__(self) -> "PausingHandle":
            self.handle.__enter__()
            return self

        def __exit__(self, *args: Any) -> None:
            self.handle.__exit__(*args)

        def write(self, content: bytes) -> int:
            half = len(content) // 2
            written = self.handle.write(content[:half])
            self.handle.flush()
            first_half_written.set()
            assert resume.wait(timeout=5)
            return written + self.handle.write(content[half:])

        def __getattr__(self, name: str) -> Any:
            return getattr(self.handle, name)

    def hooked_fdopen(descriptor: int, *args: Any, **kwargs: Any) -> IO[bytes] | PausingHandle:
        nonlocal calls
        calls += 1
        handle = real_fdopen(descriptor, *args, **kwargs)
        return PausingHandle(handle) if calls == 1 else handle

    # The cache writer opens its temporary file with os.fdopen, so that is where a write can be paused.
    monkeypatch.setattr(os, "fdopen", hooked_fdopen)
    with ThreadPoolExecutor(max_workers=1) as executor:
        paused_writer = executor.submit(cache.get("key").set, first)
        try:
            if not first_half_written.wait(timeout=5):
                paused_writer.result(timeout=0)  # a writer that failed before writing raises its own error here
                pytest.fail("the pausing write hook was never reached")
            assert cache.get("key").data == old
            cache.get("key").set(second)
            assert cache.get("key").data == second
        finally:
            resume.set()
        paused_writer.result(timeout=5)

    assert cache.get("key").data == first
    assert calls == 2


def test_replacing_a_private_cache_keeps_it_private(tmp_path: Path) -> None:
    target = tmp_path / "session.json"
    target.write_bytes(b"old")
    target.chmod(0o600)
    previous = os.umask(0o022)
    try:
        cacher.write_cache_file(target, b"new")
    finally:
        os.umask(previous)

    assert target.read_bytes() == b"new"
    assert S_IMODE(target.stat().st_mode) == 0o600


def test_a_cache_name_at_the_filesystem_limit_still_writes(tmp_path: Path) -> None:
    target = tmp_path / ("k" * 255)

    cacher.write_cache_file(target, b"data")

    assert target.read_bytes() == b"data"


def test_cacher_rejects_escaped_jsonpickle_keys(cache: Cacher) -> None:
    entry = cache.get("escaped")
    entry.set({"nested": [{"py/object": "bad"}]})
    assert not cache.get("escaped")
    raw = entry.path.read_bytes()
    entry.path.write_bytes(raw.replace(b"py/object", rb"p\u0079\/object"))
    assert not cache.get("escaped")


def test_native_renewal_preserves_disk_format_and_rechecks_changed_data(cache: Cacher) -> None:
    payload = {"shows": [{"id": 1, "title": "Example"}]}
    entry = cache.get("renewed")
    for duration in (30, 60):
        entry.set(payload, expiration=duration)
        disk = json.loads(entry.path.read_bytes())
        checksum = disk.pop("crc32")
        assert disk["data"] == payload
        assert checksum == cacher.zlib.crc32(json.dumps(disk, sort_keys=True, separators=(",", ":")).encode())
        loaded = cache.get("renewed")
        loaded.data["shows"].clear()
        assert cache.get("renewed").data == payload

    payload["shows"][0]["title"] = "Changed"
    entry.set(payload)
    assert cache.get("renewed").data == payload
    entry.path.write_bytes(entry.path.read_bytes().replace(b"Changed", b"Damaged"))
    with pytest.raises(ValueError, match="checksum mismatch"):
        cache.get("renewed")


def test_native_renewals_keep_legacy_markers_and_nonfinite_values_distinct(cache: Cacher) -> None:
    import math

    entry = cache.get("renewed")
    entry.set({"number": None})
    entry.set({"number": float("nan")})
    assert math.isnan(cache.get("renewed").data["number"])
    entry.set(({"py/object": "bad"},))
    assert not cache.get("renewed")
    tagged = {"__downstream_type__": "not a type", "title": "Café"}
    entry.set(tagged)
    assert cache.get("renewed").data == tagged
