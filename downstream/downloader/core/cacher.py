from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import zlib
from collections import deque
from datetime import date, datetime
from os import stat_result
from pathlib import Path
from typing import Any

import jwt
import orjson

from downstream.downloader.core.config import config

EXP_T = datetime | str | int | float

# A number below this is seconds until expiration; at or above it, a unix timestamp (2001-09-09 onwards).
ABSOLUTE_TIMESTAMP_MIN = 1_000_000_000

_TYPE_TAG = "__downstream_type__"


# Remember only fingerprints, never cached credentials or mutable decoded values.
_verified_files: deque[bytes] = deque(maxlen=64)
_plain_files: deque[bytes] = deque(maxlen=64)
_plain_payloads: deque[bytes] = deque(maxlen=64)


def _encode_data(data: Any) -> tuple[bytes, bool]:
    """A renewal can reuse the native encoding once it has matched the canonical writer byte for byte."""
    try:
        encoded = orjson.dumps(
            data,
            option=(
                orjson.OPT_SORT_KEYS
                | orjson.OPT_PASSTHROUGH_DATETIME
                | orjson.OPT_PASSTHROUGH_DATACLASS
                | orjson.OPT_PASSTHROUGH_SUBCLASS
            ),
        )
    except orjson.JSONEncodeError:
        encoded = None
    digest = hashlib.sha256(encoded).digest() if encoded is not None else None
    if encoded is not None and digest in _plain_payloads:
        return encoded, True

    value = _encode_cache_value(data)
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf8")
    # Native JSON maps non-finite floats to null. Never let a prior null approve such a conversion.
    if digest is not None and encoded == canonical and b"null" not in canonical and not _has_jsonpickle_tag(value):
        _plain_payloads.append(digest)
        return canonical, True
    return canonical, False


def _payload_checksum(payload: dict[str, Any] | bytes) -> int:
    """CRC32 over canonical JSON (sorted keys, compact separators)."""
    if isinstance(payload, bytes):
        return zlib.crc32(payload)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf8")
    return zlib.crc32(encoded)


def _has_jsonpickle_tag(root: Any) -> bool:
    """Return True if *root* contains any legacy jsonpickle marker key anywhere in its tree."""
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and (key.startswith("py/") or key == "__reduce__"):
                    return True
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return False


def _provider_attrs(obj: Any) -> dict[str, Any]:
    return {
        k: _encode_cache_value(v)
        for k, v in vars(obj).items()
        if isinstance(k, str) and k.endswith("_data") and k.isidentifier() and not k.startswith("_")
    }


def _apply_provider_attrs(obj: Any, raw_attrs: Any) -> None:
    if raw_attrs is None:
        return
    if not isinstance(raw_attrs, dict):
        raise ValueError("Invalid cached provider attributes")
    for key, value in raw_attrs.items():
        if not (isinstance(key, str) and key.endswith("_data") and key.isidentifier() and not key.startswith("_")):
            raise ValueError(f"Invalid cached provider attribute name: {key!r}")
        setattr(obj, key, _decode_cache_value(value))


def _service_stub(name: Any) -> type:
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError(f"Invalid cached service tag: {name!r}")
    return type(name, (), {})


def _encode_cache_value(value: Any) -> Any:
    """Convert *value* into plain JSON data, using explicit tags only for allowlisted domain types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return {_TYPE_TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {_TYPE_TAG: "date", "value": value.isoformat()}
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise TypeError("Cache dictionary keys must be strings")
        encoded = {k: _encode_cache_value(v) for k, v in value.items()}
        if _TYPE_TAG in encoded:
            return {_TYPE_TAG: "dict", "value": encoded}
        return encoded
    if isinstance(value, (list, tuple)):
        return [_encode_cache_value(item) for item in value]

    from langcodes import Language

    from downstream.downloader.core.titles import Album, Episode, Movie, Movies, Music, Series, Song
    from downstream.downloader.core.titles.music import MUSIC_FIELDS, SONG_FIELDS

    if isinstance(value, Language):
        return {_TYPE_TAG: "language", "value": str(value)}
    if isinstance(value, Movie):
        return {
            _TYPE_TAG: "movie",
            "id": _encode_cache_value(value.id),
            "service": value.service.__name__,
            "name": value.name,
            "year": value.year,
            "language": str(value.language) if value.language is not None else None,
            "data": _encode_cache_value(value.data),
            "description": value.description,
            "anime": value.anime,
            "daily": value.daily,
            "metadata_provider": value.metadata_provider,
        }
    if isinstance(value, Episode):
        return {
            _TYPE_TAG: "episode",
            "id": _encode_cache_value(value.id),
            "service": value.service.__name__,
            "title": value.title,
            "season": value.season,
            "number": value.number,
            "name": value.name,
            "year": value.year,
            "language": str(value.language) if value.language is not None else None,
            "data": _encode_cache_value(value.data),
            "description": value.description,
            "air_date": _encode_cache_value(value.air_date),
            "part": value.part,
            "absolute": value.absolute,
            "sport": value.sport,
            "anime": value.anime,
            "daily": value.daily,
            "metadata_provider": value.metadata_provider,
        }
    if isinstance(value, Song):
        return {
            _TYPE_TAG: "song",
            "id": _encode_cache_value(value.id),
            "service": value.service.__name__,
            "name": value.name,
            "year": value.year,
            "language": str(value.language) if value.language is not None else None,
            "data": _encode_cache_value(value.data),
            "anime": value.anime,
            "daily": value.daily,
            "metadata_provider": value.metadata_provider,
            **{field: getattr(value, field, None) for field in SONG_FIELDS},
        }
    if isinstance(value, Movies):
        return {
            _TYPE_TAG: "movies",
            "items": [_encode_cache_value(item) for item in value],
            "attrs": _provider_attrs(value),
        }
    if isinstance(value, Series):
        return {
            _TYPE_TAG: "series",
            "items": [_encode_cache_value(item) for item in value],
            "attrs": _provider_attrs(value),
        }
    if isinstance(value, Music):
        return {
            _TYPE_TAG: "album" if type(value) is Album else "music",
            "items": [_encode_cache_value(item) for item in value],
            "fields": {field: getattr(value, field, None) for field in MUSIC_FIELDS},
            "attrs": _provider_attrs(value),
        }
    raise TypeError(f"Object of type {type(value).__name__} is not cache-serializable")


def _decode_cache_value(value: Any) -> Any:
    """Restore plain JSON data and allowlisted domain types without importing arbitrary classes."""
    if isinstance(value, list):
        return [_decode_cache_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    if _TYPE_TAG not in value:
        return {k: _decode_cache_value(v) for k, v in value.items()}

    kind = value[_TYPE_TAG]
    if kind == "dict":
        inner = value.get("value")
        if not isinstance(inner, dict):
            raise ValueError("Invalid escaped cache dict")
        return {k: _decode_cache_value(v) for k, v in inner.items()}
    if kind == "datetime":
        raw = value.get("value")
        if not isinstance(raw, str):
            raise ValueError("Invalid cached datetime")
        return datetime.fromisoformat(raw)
    if kind == "date":
        raw = value.get("value")
        if not isinstance(raw, str):
            raise ValueError("Invalid cached date")
        return date.fromisoformat(raw)

    from langcodes import Language

    from downstream.downloader.core.titles import Album, Episode, Movie, Movies, Music, Series, Song

    if kind == "language":
        raw = value.get("value")
        if not isinstance(raw, str):
            raise ValueError("Invalid cached language")
        return Language.get(raw)
    if kind == "movie":
        movie = Movie(
            id_=_decode_cache_value(value["id"]),
            service=_service_stub(value["service"]),
            name=value["name"],
            year=value.get("year"),
            language=value.get("language"),
            data=_decode_cache_value(value.get("data")),
            description=value.get("description"),
        )
        movie.anime = value.get("anime")
        movie.daily = value.get("daily")
        movie.metadata_provider = value.get("metadata_provider")
        return movie
    if kind == "episode":
        episode = Episode(
            id_=_decode_cache_value(value["id"]),
            service=_service_stub(value["service"]),
            title=value["title"],
            season=value["season"],
            number=value["number"],
            name=value.get("name"),
            year=value.get("year"),
            language=value.get("language"),
            data=_decode_cache_value(value.get("data")),
            description=value.get("description"),
            air_date=_decode_cache_value(value.get("air_date")),
            part=value.get("part"),
            absolute=value.get("absolute"),
            sport=bool(value.get("sport", False)),
        )
        episode.anime = value.get("anime")
        episode.daily = value.get("daily")
        episode.metadata_provider = value.get("metadata_provider")
        return episode
    if kind == "song":
        song = Song(
            id_=_decode_cache_value(value["id"]),
            service=_service_stub(value["service"]),
            name=value["name"],
            artist=value["artist"],
            album=value["album"],
            track=value["track"],
            disc=value.get("disc", 1),
            year=value.get("year"),
            language=value.get("language"),
            data=_decode_cache_value(value.get("data")),
            album_artist=value.get("album_artist"),
            release_type=value.get("release_type") or "album",
            total_tracks=value.get("total_tracks"),
            total_discs=value.get("total_discs"),
            genre=value.get("genre"),
            explicit=value.get("explicit"),
            isrc=value.get("isrc"),
            upc=value.get("upc"),
            copyright=value.get("copyright"),
            label=value.get("label"),
            lyrics=value.get("lyrics"),
            artwork_url=value.get("artwork_url"),
            synced_lyrics=value.get("synced_lyrics"),
            lyrics_suffix=value.get("lyrics_suffix"),
            position=value.get("position"),
        )
        song.anime = value.get("anime")
        song.daily = value.get("daily")
        song.metadata_provider = value.get("metadata_provider")
        return song
    if kind == "movies":
        items = value.get("items")
        if not isinstance(items, list):
            raise ValueError("Invalid cached Movies collection")
        decoded_items = _decode_cache_value(items)
        if not all(isinstance(item, Movie) for item in decoded_items):
            raise ValueError("Invalid cached Movie item")
        movies = Movies(decoded_items)
        _apply_provider_attrs(movies, value.get("attrs"))
        return movies
    if kind == "series":
        items = value.get("items")
        if not isinstance(items, list):
            raise ValueError("Invalid cached Series collection")
        decoded_items = _decode_cache_value(items)
        if not all(isinstance(item, Episode) for item in decoded_items):
            raise ValueError("Invalid cached Episode item")
        series = Series(decoded_items)
        _apply_provider_attrs(series, value.get("attrs"))
        return series
    if kind in ("music", "album"):
        items = value.get("items")
        fields = value.get("fields")
        if not isinstance(items, list) or not isinstance(fields, dict):
            raise ValueError("Invalid cached Music collection")
        decoded_items = _decode_cache_value(items)
        if not all(isinstance(item, Song) for item in decoded_items):
            raise ValueError("Invalid cached Song item")
        cls = Album if kind == "album" else Music
        collection = cls(
            decoded_items,
            kind=fields.get("kind") or "album",
            title=fields.get("title"),
            artist=fields.get("artist"),
            year=fields.get("year"),
            total_tracks=fields.get("total_tracks"),
            total_discs=fields.get("total_discs"),
            artwork_url=fields.get("artwork_url"),
            total_duration=fields.get("total_duration"),
            owner=fields.get("owner"),
            description=fields.get("description"),
        )
        _apply_provider_attrs(collection, value.get("attrs"))
        return collection
    raise ValueError(f"Unknown cache type tag: {kind!r}")


def write_cache_file(path: Path, content: bytes) -> None:
    """Write a cache file so a reader never sees it half-written, and a failed write keeps the old file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp creates the file 0600 whatever the umask, so a private session cache stays private, and its
    # short name fits beside any destination name the filesystem accepts
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class Cacher:
    """Cacher for Services to get and set cached data with expiration dates."""

    def __init__(
        self,
        service_tag: str,
        key: str | None = None,
        version: int | None = 1,
        data: Any | None = None,
        expiration: datetime | None = None,
        route: tuple[tuple[str, ...], str] | None = None,
    ) -> None:
        """``route`` is ``(prefixes, tag)``: a cache key that starts with one of ``prefixes`` lives under ``tag``."""
        self.service_tag = service_tag
        self.route = route
        self.key = key
        self.version = version
        self.data: Any = data or {}
        self.expiration = expiration

        if self.expiration and self.expired:
            self.data = None
            self.path.unlink()

    def __bool__(self) -> bool:
        return bool(self.data)

    @property
    def path(self) -> Path:
        """Get the path at which the cache will be read and written."""
        assert self.key is not None, "Cacher has no key"
        return (config.directories.cache / self.service_tag / self.key).with_suffix(".json")

    @property
    def expired(self) -> bool:
        """
        Compare as unix time: wall-clock comparison is wrong for an hour at each DST change.
        The 1 µs allowance covers datetime rounding the expiry up past a coarse clock (15.6 ms on Windows).
        """
        return bool(self.expiration and self.expiration.timestamp() < time.time() + 1e-6)

    def get(self, key: str, version: int = 1) -> Cacher:
        """
        Get the cached data of the service by cache key.
        :param key: the filename to save the data to, should be url-safe.
        :param version: the config data version you expect to use.
        :returns: Cache object containing the cached data or empty if missing/unreadable legacy.
        """
        tag = self.route[1] if self.route and key.startswith(self.route[0]) else self.service_tag
        cache = Cacher(tag, key, version, route=self.route)
        try:
            raw = cache.path.read_bytes()
            digest = hashlib.sha256(raw).digest()
            plain = digest in _plain_files
            data = orjson.loads(raw) if plain else json.loads(raw.decode("utf8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            return cache
        # Escaped keys need inspection too, including markers written with Unicode escapes.
        escaped = not plain and b"\\u" in raw
        if not isinstance(data, dict) or (
            not plain
            and (escaped or b'"py/' in raw or b'"__reduce__"' in raw or b"\\/" in raw)
            and _has_jsonpickle_tag(data)
        ):
            return cache
        if "crc32" not in data or "data" not in data or "version" not in data:
            return cache
        checksum = data["crc32"]
        if isinstance(checksum, bool) or not isinstance(checksum, int):
            return cache
        try:
            if plain or digest in _verified_files:
                # Our writer always puts crc32 first. Other files may have different spacing or key order.
                calculated = _payload_checksum(b"{" + raw[raw.index(b",") + 1 :])
            else:
                payload = {k: v for k, v in data.items() if k != "crc32"}
                calculated = _payload_checksum(payload)
                if calculated != checksum and zlib.crc32(json.dumps(payload).encode("utf8")) == checksum:
                    calculated = checksum
        except RecursionError:
            return cache
        if calculated != checksum:
            raise ValueError(f"Cache payload checksum mismatch: {checksum} != calculated {calculated}")
        expires_at = data.get("expires_at")
        expiration_raw = data.get("expiration")
        try:
            if expires_at is not None:
                if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
                    raise ValueError("Invalid cached expires_at")
                cache.expiration = datetime.fromtimestamp(expires_at)
            elif expiration_raw is not None:
                if not isinstance(expiration_raw, str):
                    raise ValueError("Invalid cached expiration")
                cache.expiration = self.resolve_datetime(expiration_raw)
            else:
                cache.expiration = None
            decoded_data = data["data"]
            if not plain and (escaped or b'"__downstream_type__"' in raw):
                decoded_data = _decode_cache_value(decoded_data)
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError, OverflowError, OSError):
            return cache
        cache.data = decoded_data
        cache.version = data["version"]
        if cache.version != version:
            raise ValueError(f"The {self.service_tag} {key} cache is outdated, delete {cache.path}")
        return cache

    def set(self, data: Any, expiration: EXP_T | None = None) -> Any:
        """
        Set the cached data of the service by cache key.
        :param data: JSON-serializable data or allowlisted title collections, including None.
        :param expiration: when the data expires, optional. Can be ISO 8601, seconds
            til expiration, unix timestamp, or a datetime object.
        :returns: the data provided for quick wrapping of functions or vars.
        """
        self.data = data

        if expiration is None:
            try:
                expiration = jwt.decode(self.data, options={"verify_signature": False}).get("exp")
            except jwt.DecodeError:
                pass

        self.expiration = self.resolve_datetime(expiration) if expiration is not None else None

        payload: dict[str, Any] = {
            "expiration": None,
            "expires_at": self.expiration.timestamp() if self.expiration else None,
            "version": self.version,
        }
        encoded_data, plain = _encode_data(self.data)
        metadata = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf8")
        encoded = b'{"data":' + encoded_data + b"," + metadata[1:]
        checksum = _payload_checksum(encoded)
        content = b'{"crc32":' + str(checksum).encode() + b"," + encoded[1:]
        write_cache_file(self.path, content)
        fingerprints = _plain_files if plain else _verified_files
        fingerprints.append(hashlib.sha256(content).digest())

        return self.data

    def stat(self) -> stat_result:
        """
        Get Cache file OS Stat data like Creation Time, Modified Time, and such.
        :returns: an os.stat_result tuple
        """
        return self.path.stat()

    @staticmethod
    def resolve_datetime(timestamp: EXP_T) -> datetime:
        """
        Change an expiration in one of several formats to a naive local datetime.

        A datetime or an ISO 8601 string is taken as given, and one with a UTC offset
        (or a final `Z`) is converted to local time. A number is a unix timestamp, in
        seconds or 13-digit milliseconds, or the seconds until expiration when it is
        smaller than `ABSOLUTE_TIMESTAMP_MIN`. A numeric string is read as a number.
        """
        if isinstance(timestamp, str):
            try:
                timestamp = datetime.fromisoformat(timestamp)
            except ValueError:
                timestamp = float(str(timestamp))
        if isinstance(timestamp, datetime):
            # naive local time is the one form every consumer of `expiration` can do arithmetic with
            return timestamp.astimezone().replace(tzinfo=None) if timestamp.tzinfo else timestamp
        try:
            if len(str(abs(int(timestamp)))) == 13:  # JS-style timestamp
                timestamp /= 1000
            if timestamp < ABSOLUTE_TIMESTAMP_MIN:
                timestamp += time.time()
            return datetime.fromtimestamp(timestamp)
        except (ValueError, OverflowError, OSError):
            raise ValueError(f"Unrecognized Timestamp value {timestamp!r}") from None
