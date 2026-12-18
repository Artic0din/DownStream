"""Isolated, populated DownStream server for #527. Only the upstreams are synthetic."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import struct
import subprocess  # nosec B404
import sys
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from playwright.sync_api import Page

ROOT = Path(__file__).resolve().parents[2]
ZONE = ZoneInfo("Australia/Melbourne")
BASE = {"series": 359, "movies": 1101, "episodes": 7180, "devices": 65, "runs": 1000, "inbox": 200, "artwork": 2920}


@dataclass(frozen=True)
class OfflineServer:
    url: str
    data: Path
    pid: int
    failed_run: str
    fingerprint: str
    _password: str = field(repr=False)

    def log_in(self, page: Page) -> None:
        reply = page.request.post(
            self.url + "/api/login", data={"password": self._password}, headers={"X-DownStream": "1"}
        )
        if not reply.ok:
            raise RuntimeError(f"Offline login returned HTTP {reply.status}")


def _empty_directory(tmp_path: Path, scale: int) -> Path:
    if type(scale) is not int or scale not in (1, 3):
        raise ValueError("Expected scale 1 or 3")
    data = tmp_path.resolve()
    data.mkdir(parents=True, exist_ok=True)
    if any(data.iterdir()):
        raise ValueError("The benchmark needs an empty data directory")
    return data


def start_offline_server(
    tmp_path: Path, scale: int = 1, *, profile: bool = False, seeded_at: datetime | None = None
) -> tuple[OfflineServer, Callable[[], None]]:
    """Use a separate interpreter so imports, request fakes, jobs and configuration cannot leak between runs."""
    data = _empty_directory(tmp_path, scale)
    seeded = seeded_at.isoformat() if seeded_at is not None else ""
    child = subprocess.Popen(  # nosec B603
        [sys.executable, "-m", "tools.ci.benchmark_fixture", str(scale), seeded, str(int(profile))],
        cwd=ROOT,
        env={
            "PATH": os.defpath,
            **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if "SYSTEMROOT" in os.environ else {}),
            "TZ": ZONE.key,
            "HOME": str(data),
            "DOWNSTREAM_DATA": str(data),
            "DOWNSTREAM_CONFIG_DIR": str(data / "downloader"),
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )

    def cleanup() -> None:
        child.stdin.close()
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        finally:
            child.stdout.close()

    try:
        with ThreadPoolExecutor(max_workers=1) as reader:
            try:
                line = reader.submit(child.stdout.readline).result(timeout=90)
            except TimeoutError:
                child.kill()
                raise TimeoutError("Offline fixture did not start in 90 seconds") from None
        if not line:
            raise RuntimeError("Offline fixture exited before startup")
        return OfflineServer(data=data, pid=child.pid, **json.loads(line)), cleanup
    except BaseException:
        cleanup()
        raise


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


@cache
def _landscape(width: int, height: int) -> bytes:
    """Indexed PNG scanlines. A skyline and textured sky give the decoder a poster-sized workload."""
    grain = hashlib.shake_256(b"DownStream skyline").digest(width * height)
    skyline = hashlib.shake_256(b"buildings").digest(width)
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            sky = 144 * y < height * (70 + skyline[x // 14] // 6)
            shade = 12 + y * 80 // height if sky else 105 - y * 32 // height
            rows.append(shade + (grain[y * width + x] & 3))
    return _chunk(b"IDAT", zlib.compress(rows))


def _image(key: str, poster: bool) -> bytes:
    width, height = (384, 576) if poster else (768, 432)
    header = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    colors = bytes.fromhex(key)
    palette = bytes((colors[c] * (127 - i) + colors[c + 3] * i) // 127 for i in range(128) for c in range(3))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"PLTE", palette)
        + _landscape(width, height)
        + _chunk(b"IEND", b"")
    )


def _images(title_id: int) -> list[dict]:
    return [
        {"coverType": kind, "remoteUrl": f"https://image.tmdb.org/t/p/w780/benchmark-{title_id}-{kind}.png"}
        for kind in ("poster", "fanart")
    ]


def catch_up_fanart(scale: int) -> dict[int, str]:
    """The initial managed show and every fourth added show, excluding unmonitored ones."""
    from downstream.web.artwork import local_url

    ids = [1, *(n for n in range(3, BASE["series"] * scale + 1, 4) if n % 5)]
    fanart = {}
    for sid in ids:
        tvdb = 900000 + sid
        url = next(item["remoteUrl"] for item in _images(tvdb) if item["coverType"] == "fanart")
        fanart[tvdb] = local_url(url, {})
    return fanart


def _devices(scale: int) -> list[dict]:
    records = []
    for n in range(BASE["devices"] * scale):
        kind, level = ("PlayReady", "SL2000") if n % 3 == 2 else ("Widevine", "L3")
        name = f"test_device_{n:03}"
        records.append(
            {
                "kind": kind,
                "name": name,
                "level": level,
                "type": "TV",
                "folder": False,
                "size": 4096,
                "routable": True,
                "info": {
                    "kind": kind.lower(),
                    "name": name,
                    "company": "Example",
                    "model": f"Receiver {n % 8}",
                    "level": level,
                },
            }
        )
    return records


def _added_series(scale: int) -> list[tuple]:
    titles = ("Western Skies", "Under the Bridge", "Valley Stories", "Twilight Drive", "Yellow Creek")
    return [
        (n, 900000 + n, f"{titles[n % len(titles)]} {n:04}", f"https://tv.apple.com/show/series-{n}", 1)
        for n in range(3, BASE["series"] * scale + 1)
    ]


def _added_movies(scale: int):
    films = ("Winter Crossing", "Two Islands", "Untold History", "Tomorrow Morning", "Voyagers")
    for n in range(2, BASE["movies"] * scale + 1):
        yield {
            "id": n,
            "tmdbId": 700000 + n,
            "title": f"{films[n % len(films)]} {n:04}",
            "year": 1980 + n % 46,
            "monitored": n % 5 != 0,
            "hasFile": n % 3 != 0,
        }


def profile_titles(scale: int, *, radarr_configured: bool) -> dict[str, str]:
    """Only option values and labels. The two original beta titles are verified in _snapshot."""
    choices = {"s900001": "Harbor Lights"}
    for _, tvdb, title, *_ in _added_series(scale)[::4]:
        choices[f"s{tvdb}"] = title
    if radarr_configured:
        choices["m700001"] = "The Long Harbor"
        for movie in _added_movies(scale):
            choices[f"m{movie['tmdbId']}"] = movie["title"]
    return choices


def _upstreams(beta, data: Path, scale: int):
    beta.SERIES.extend(_added_series(scale))
    episodes = {}
    for sid, *_ in beta.SERIES:
        rows = beta.episodes(sid) if sid <= 2 else []
        for n in range(len(rows) + 1, 21):
            days = (n - 4) * 7 if sid <= 2 else (n - 20) * 7 + sid % 13 - 6
            aired = beta.NOW + timedelta(days=days)
            present = days < 0 and (n < 3 or sid % 5 == 0 or (n + sid) % 4 != 0)
            eid = sid * 1000 + n
            rows.append(
                {
                    "id": eid,
                    "seriesId": sid,
                    "seasonNumber": 1 + (n - 1) // 10,
                    "episodeNumber": (n - 1) % 10 + 1,
                    "title": f"Episode {n}",
                    "runtime": 42,
                    "monitored": True,
                    "hasFile": present,
                    "episodeFileId": eid + 500 if present else 0,
                    "airDateUtc": aired.isoformat(),
                    "airDate": aired.astimezone(ZONE).date().isoformat(),
                }
            )
        for ep in rows:
            if ep["hasFile"]:
                ep["episodeFile"] = {"id": ep["episodeFileId"], "mediaInfo": beta.FILE_MEDIA}
        episodes[sid] = rows

    class Library(beta.FakeSonarr):
        def episodes(self, sid):
            return episodes[sid]

        def series(self, sid):
            row = beta.series(sid, self.episodes(sid))
            row["statistics"].update(totalEpisodeCount=20, seasonCount=2)
            return {
                **row,
                "images": _images(row["tvdbId"]),
                "runtime": 42,
                "network": ("Example Television", "Coastal News", "Studio Nine")[sid % 3],
                "genres": ["Drama", ("Mystery", "Adventure", "Comedy")[sid % 3]],
                "year": 2020 + sid % 6,
                "overview": f"A coastal town investigates a disappearance in {row['title']}.",
                "monitored": sid % 5 != 0,
                "status": "continuing" if sid % 4 else "ended",
            }

        def answer(self, method, path, params, body):
            # The beta fallback builds a calendar for every request, even a single series' episode list.
            if path == "episode" and "seriesId" in params:
                return self.episodes(int(params["seriesId"]))
            return super().answer(method, path, params, body)

    sonarr = Library(data / "downloads")
    for movie in (beta.FILM, *_added_movies(scale)):
        if movie["hasFile"]:
            movie["movieFile"] = {"id": movie["id"], "size": 4_800_000_000, "mediaInfo": beta.FILE_MEDIA}
        sonarr.radarr.append(
            {
                **movie,
                "images": _images(movie["tmdbId"]),
                "overview": f"Two old friends meet on the last ferry home in {movie['title']}.",
            }
        )
    downloader = beta.FakeDownloader(data)
    devices = _devices(scale)
    downloader.engine.on_call("cdm.inventory", lambda **_: devices)
    downloader.described = [device["info"] for device in devices]
    return sonarr, downloader


def _seed_activity(beta, db, data: Path, scale: int) -> None:
    beta.seed_downloads(data)
    runs, items = [], []
    for n in range(3, BASE["runs"] * scale):
        sid, tvdb, title, *_ = beta.SERIES[n % len(beta.SERIES)]
        number = n % 10 + 1
        started = beta.SEEDED - timedelta(minutes=n * 20)
        code = f"S01E{number:02}"
        run = f"{started:%Y%m%d-%H%M%S}-{n:06}-{tvdb}-{code}"
        failed = n % 11 == 0
        card = {
            "id": run,
            "series": title,
            "tvdbId": tvdb,
            "sxxeyy": code,
            "episodeId": sid * 1000 + number,
            "service": "ATVP" if n % 2 else "DSNP",
            "kind": "manual" if n % 4 else "auto",
            "started": started.isoformat(),
            "ended": (started + timedelta(minutes=4)).isoformat(),
            "outcome": "failed" if failed else "downloaded",
            "step": "done",
            "attempts": 1,
            "tracks": [],
            "cause": "Service unavailable" if failed else "",
            "detail": "",
        }
        runs.append((run, card))
        if len(items) < BASE["inbox"] * scale:
            items.append(
                {
                    "id": f"{n:012x}",
                    "at": card["ended"],
                    "service": card["service"],
                    "level": "error" if failed else "success",
                    "title": f"{title} {code}",
                    "message": card["cause"] or "Downloaded and imported.",
                }
            )
    items[0].update(
        level="warning",
        service="ATVP",
        title="Audio to add: Harbor Lights S01E01",
        message="Choose whether to add French audio.",
        action={
            "kind": "confirm-audio",
            "id": "audio:1001",
            "episode": 1001,
            "label": "Harbor Lights S01E01",
            "service": "ATVP",
            "text": "Add the French audio track?",
        },
    )
    db.upsert_runs(runs)
    with db.write() as connection:
        db.replace_inbox_in(connection, items[len(items) // 2]["at"], items)


def _seed_library(web, data: Path, now: datetime) -> None:
    coord = web.COORDINATOR
    db = coord.state_db()
    target = coord.sonarr_target()
    tv = web._tv_catalogue(coord)
    movies = web._movie_catalogue(coord)
    sources = {"tv": target.connection_key, "movies": web.movies.radarr_setup(coord)}
    for name, snapshot in (("tv", tv), ("movies", movies)):
        source = web.catalogue.fingerprint(sources[name])
        db.set_cache_entry("catalogue.v1", name, {"source": source, "data": snapshot})
        for key, url in snapshot["art"].items():
            (data / "artwork" / key).write_bytes(_image(key, url.endswith("-poster.png")))
    db.set_cache_entries(
        web.TMDB_NETWORKS_STORE,
        {
            str(s["tmdbId"]): {"name": s["network"], "network_country": "AU", "checked": now.isoformat()}
            for s in tv["series"]
        },
    )
    rows, index = {}, {}
    for sid, revision in tv["versions"].items():
        key = web.episode_cache.Episodes.key(target, sid)
        rows[key] = web._episode_rows(coord.sonarr, target, sid)
        index[key] = [revision, now.timestamp()]
    db.set_cache_entries(web.episode_cache.ROWS, rows)
    db.set_cache_entries(web.episode_cache.INDEX, index)


def _verify_titles(cached, visible, field, art):
    by_id = {item[field]: item for item in visible}
    if len(cached) != len(visible) or len(by_id) != len(cached):
        raise ValueError("Incomplete catalogue response")
    for row in cached:
        item = by_id.get(row[field])
        if not item or any(item[k] != row[k] for k in ("title", "year", "monitored")):
            raise ValueError("Wrong title in catalogue response")
        images = {i["coverType"]: i["remoteUrl"] for i in row["images"]} if "images" in row else row
        for kind in ("poster", "fanart"):
            url = item[kind]
            if url != images[kind] or not url.startswith("/artwork/") or url[9:] not in art:
                raise ValueError("Wrong artwork in catalogue response")


def _snapshot(data: Path, failed_run: str, scale: int, get=None) -> dict:
    """Read the actual SQLite payloads and image bytes, including titles outside the first viewport."""
    with contextlib.closing(sqlite3.connect((data / "state.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")

        def entries(store):
            return {
                key: json.loads(payload)
                for key, payload in db.execute("SELECT key, payload_json FROM cache_entries WHERE store = ?", (store,))
            }

        shelves = entries("catalogue.v1")
        networks = entries("tmdb_networks")
        episodes = entries("episodes.v1")
        versions = entries("episode_versions.v1")
        runs = {key: json.loads(payload) for key, payload in db.execute("SELECT id, payload_json FROM runs")}
        items = [json.loads(row[0]) for row in db.execute("SELECT payload_json FROM inbox_items ORDER BY seq DESC")]
        read_at = db.execute("SELECT read_at FROM inbox_meta WHERE id = 1").fetchone()[0]

    shows = shelves["tv"]["data"]["series"]
    movies = shelves["movies"]["data"]["movies"]
    devices = _devices(scale)
    art = {key for shelf in shelves.values() for key in shelf["data"]["art"]}
    counts = {
        "series": len(shows),
        "movies": len(movies),
        "episodes": sum(map(len, episodes.values())),
        "devices": len(devices),
        "runs": len(runs),
        "inbox": len(items),
        "artwork": len(art),
    }
    for name, expected in BASE.items():
        if counts[name] != expected * scale:
            raise ValueError(f"Unexpected {name} count: {counts[name]}")

    if [(s["id"], s["tvdbId"], s["title"]) for s in shows[:2]] != [
        (1, 900001, "Harbor Lights"),
        (2, 900002, "The Long Field"),
    ] or (movies[0]["tmdbId"], movies[0]["title"]) != (700001, "The Long Harbor"):
        raise ValueError("Missing benchmark titles")
    if runs.get(failed_run, {}).get("episodeId") != 1003 or runs[failed_run]["outcome"] != "failed":
        raise ValueError("Missing failed run for episode 1003")
    by_series = {}
    for key, rows in episodes.items():
        sid = rows[0]["id"] // 1000
        if [e["id"] for e in rows] != [sid * 1000 + n for n in range(1, 21)] or (
            versions[key][0] != shelves["tv"]["data"]["versions"][str(sid)]
        ):
            raise ValueError("Invalid cached episode list")
        by_series[sid] = rows
    if len(by_series) != len(shows) or set(by_series) != {s["id"] for s in shows}:
        raise ValueError("Incomplete episode coverage")

    if get is not None:
        series = get("/api/state")["series"]
        films = get("/api/movies")["movies"]
        inventory = get("/api/cdm")
        history = get("/api/runs")
        inbox = get("/api/inbox")
        if len(history) != len(runs) or {run["id"]: run for run in history} != runs:
            raise ValueError("Run history differs from the fixture")
        if inbox["items"] != items or inbox["read_at"] != read_at:
            raise ValueError("Inbox differs from the fixture")
        found = inventory["devices"]
        if (
            inventory.get("details_error")
            or len(found) != len(devices)
            or any(
                any(actual.get(k) != v for k, v in expected.items())
                for actual, expected in zip(found, devices, strict=True)
            )
        ):
            raise ValueError("Device inventory differs from the fixture")
        for cached, visible, field in ((shows, series, "tvdbId"), (movies, films, "tmdbId")):
            _verify_titles(cached, visible, field, art)
            for kind in ("poster", "fanart"):
                path = visible[0][kind]
                if get(path) != (data / path.lstrip("/")).read_bytes():
                    raise ValueError("Wrong artwork response")
        for sid in (1, 2, len(shows)):
            if get(f"/api/series/{sid}/episodes") != by_series[sid]:
                raise ValueError("Wrong episode response")

    # Preserve ages and spacing while excluding the wall-clock origin and temporary paths.
    origin = datetime.fromisoformat(runs[failed_run]["started"])

    def age(value):
        return (datetime.fromisoformat(value) - origin).total_seconds()

    for run, row in runs.items():
        if row["id"] != run or not run.startswith(datetime.fromisoformat(row["started"]).strftime("%Y%m%d-%H%M%S")):
            raise ValueError("Run identifiers do not match their history")
        row["id"] = run[15:]
        row["started"], row["ended"] = age(row["started"]), age(row["ended"])
    for item in items:
        item["at"] = age(item["at"])
    for key, rows in episodes.items():
        versions[key][1] -= origin.timestamp()
        for row in rows:
            row["airDateUtc"] = age(row["airDateUtc"])
    for network in networks.values():
        network["checked"] = age(network["checked"])
    content = [
        shelves,
        networks,
        episodes,
        versions,
        sorted(runs.values(), key=lambda r: r["id"]),
        items,
        age(read_at),
        devices,
    ]
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode())
    digest.update((data / "runs" / f"{failed_run}.log").read_bytes())
    for key in sorted(art):
        digest.update(hashlib.sha256((data / "artwork" / key).read_bytes()).digest())
    return {"scale": scale, **counts, "fingerprint": digest.hexdigest()}


def verify_fixture(server: OfflineServer, page: Page, scale: int) -> dict:
    """Run after login and outside timed samples. These authenticated reads warm server caches."""

    def get(path):
        response = page.request.get(server.url + path, max_redirects=0)
        try:
            if not response.ok:
                raise ValueError(f"Fixture request returned HTTP {response.status}")
            return response.body() if path.startswith("/artwork/") else response.json()
        finally:
            response.dispose()

    result = _snapshot(server.data, server.failed_run, scale, get)
    if result["fingerprint"] != server.fingerprint:
        raise ValueError("Fixture fingerprint changed since seeding")
    return result


def _serve(scale: int, seeded: str, profile: bool) -> None:
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise OSError("Outbound network disabled during offline benchmark")

    sys.addaudithook(offline)
    data = _empty_directory(Path(os.environ["DOWNSTREAM_DATA"]), scale)
    for directory in ("downloads", "cookies", "downloader/WVDs", "downloader/PRDs", "artwork"):
        (data / directory).mkdir(parents=True, exist_ok=True)
    (data / "downloader" / "downstream.yaml").write_text("cdm:\n  default: test_device_000\n")

    if profile:
        from tools.ci import benchmark_backend

        benchmark_backend.install_sql()

    sys.path.insert(0, str(ROOT / "tests/web/beta"))
    import beta_harness as beta
    import conftest as beta_server
    import requests
    import downstream.web.sync as sync
    import downstream.web.web as web

    if seeded:
        beta.SEEDED = datetime.fromisoformat(seeded)
        beta.NOW = beta.SEEDED + timedelta(hours=2)
        beta.FAILED_RUN = f"{beta.SEEDED:%Y%m%d-%H%M%S}{beta.FAILED_RUN[15:]}"
    sonarr, downloader = _upstreams(beta, data, scale)
    requests.Session.request = sonarr.request
    sync.set_engine(downloader.engine)
    for name in web.COORDINATOR.loops.names():
        web.COORDINATOR.loops.unregister(name)

    config = beta.rich(data)
    profiles = web.stream_profiles.templates()
    config["quality_ladders"] = [sync.ladders(config)[0], *profiles["quality_ladders"]]
    config["scoring_rules"] = profiles["scoring_rules"]
    config["settings"].update(
        radarr_url=beta.RADARR_URL,
        radarr_api_key=beta.RADARR_KEY,
        radarr_downloads="/radarr-dl",
        timezone=ZONE.key,
        downloader_temp_dir=str(data / "temp"),
    )
    for _, tvdb, title, url, _ in beta.SERIES[2::4]:
        config["series"][tvdb] = {"service": "ATVP", "title": url, "file_name": title}
    config["auth"] = {
        "password": web.hash_password(beta.PASSWORD),
        "secret": os.urandom(32).hex(),
        "changed": beta.NOW.isoformat(),
    }
    web.write_config(config)
    episode = sonarr.episodes(1)[1]
    upgrade = web.upgrade_item(
        sonarr.series(1),
        config["quality_ladders"][0],
        episode,
        {"height": 720, "codec": "AVC"},
        3,
        (1, {"height": 1080, "codec": "AVC"}),
    )
    web.UPGRADES_FILE.write_text(json.dumps({"checked": beta.NOW.isoformat(), "items": [upgrade]}))
    _seed_activity(beta, web.COORDINATOR.state_db(), data, scale)
    _seed_library(web, data, beta.NOW)
    web.check_health()
    expected = _snapshot(data, beta.FAILED_RUN, scale)
    if profile:
        benchmark_backend.install(web.app, beta, downloader.engine)
    url, stop = beta_server.serve(web.app)
    try:
        ready = {
            "url": url,
            "failed_run": beta.FAILED_RUN,
            "_password": beta.PASSWORD,
            "fingerprint": expected["fingerprint"],
        }
        print(json.dumps(ready), file=sys.__stdout__, flush=True)
        sys.stdin.read()
    finally:
        stop()


if __name__ == "__main__":
    with contextlib.redirect_stdout(sys.stderr):
        _serve(int(sys.argv[1]), sys.argv[2], sys.argv[3] == "1")
