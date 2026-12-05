"""The beta UI's browser tests: a made-up Sonarr and Unshackle (only what the core paths of #447 need), their data, two helpers.

Sonarr is faked at the HTTP layer (requests.Session.request), so sonarr_status's requests.get and the ManualImport
post reach it too; anything else asked of the network fails as offline. Unshackle is faked at Unshackle.call.
"""
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

import requests
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Page

from unshacklarr.backend import UnshackleError

SONARR_URL = "http://sonarr.test:8989"
UNSHACKLE_URL = "http://unshackle.test:8786"
SONARR_KEY = "sonarr-key-for-the-beta-tests-0001"
UNSHACKLE_KEY = "unshackle-key-for-the-beta-tests-0001"
PASSWORD = "beta-password"
SETUP_CODE = "beta-setup-code"
JOB_PROMPT = "Enter the 6-digit code sent to your phone"
SIGN_IN_PROMPT = "Enter the one-time code sent to your email"
NOW = datetime.now(timezone.utc).replace(microsecond=0)

# (Sonarr id, TVDB id, title, the service's page): Harbor Lights is managed, The Long Field is not
SERIES = [(1, 900001, "Harbor Lights", "https://tv.apple.com/show/harbor-lights"),
          (2, 900002, "The Long Field", "https://tv.apple.com/show/the-long-field")]
AIRED_DAYS_AGO = [40, 30, 20, 3, -7]  # E01 to E05; E03 and E04 aired but missing, E05 not out yet
SERVICES = [{"tag": "ATVP", "url": "https://tv.apple.com", "help": "Apple TV+", "auth_methods": ["cookies", "credentials"], "cli_params": []},
            {"tag": "DSNP", "url": "https://disneyplus.com", "help": "Disney+", "auth_methods": ["credentials"], "cli_params": []}]


def episodes(sid: int) -> list[dict]:
    out = []
    for n, days in enumerate(AIRED_DAYS_AGO, 1):
        aired = NOW - timedelta(days=days)
        has_file = n < 3
        out.append({"id": sid * 1000 + n, "seriesId": sid, "seasonNumber": 1, "episodeNumber": n, "title": f"Episode {n}",
                    "airDateUtc": aired.isoformat().replace("+00:00", "Z"), "airDate": aired.date().isoformat(),
                    "hasFile": has_file, "monitored": True, "episodeFileId": sid * 1000 + n if has_file else 0})
    return out


def series(sid: int) -> dict:
    _, tvdb, title, _ = SERIES[sid - 1]
    eps = episodes(sid)
    aired = [e for e in eps if e["airDateUtc"] <= NOW.isoformat()]
    return {"id": sid, "tvdbId": tvdb, "tmdbId": tvdb + 90000, "title": title, "titleSlug": title.lower().replace(" ", "-"),
            "year": NOW.year, "monitored": True, "status": "continuing", "path": f"/tv/{title}", "images": [],
            "qualityProfileId": 1, "statistics": {"episodeCount": len(aired), "episodeFileCount": sum(e["hasFile"] for e in eps)}}


def response(url: str, body, status: int = 200) -> requests.Response:
    r = requests.Response()
    r.status_code, r.url, r._content = status, url, json.dumps(body).encode()
    r.headers["Content-Type"] = "application/json"
    return r


class FakeSonarr:
    def __init__(self):
        self.imports: list[dict] = []

    def request(self, method: str, url: str, params=None, json=None, **_):
        """requests.Session.request, as requests.get and requests.post call it (method and url by keyword)."""
        if not url.startswith(f"{SONARR_URL}/api/v5/"):
            raise requests.ConnectionError(f"offline: no {url} in the beta tests")
        parts = urlsplit(url)
        path = parts.path.removeprefix("/api/v5/")
        params = {**{k: v[0] for k, v in parse_qs(parts.query).items()}, **(params or {})}
        body = self.answer(method, path, params, json)
        return response(url, *body) if isinstance(body, tuple) else response(url, body)

    def answer(self, method: str, path: str, params: dict, body):
        everything = [e for sid, *_ in SERIES for e in episodes(sid)]
        if path == "system/status":
            return {"version": "5.0.0.2997"}
        if path == "series":
            found = [series(sid) for sid, *_ in SERIES]
            return [s for s in found if s["tvdbId"] == int(params["tvdbId"])] if "tvdbId" in params else found
        if path.startswith("series/"):
            return series(int(path.split("/")[1]))
        if path == "episode" and "seriesId" in params:
            return episodes(int(params["seriesId"]))
        if path == "episode":
            ids = {int(i) for i in params.get("episodeIds") or []}
            return [{**e, "series": series(e["seriesId"])} for e in everything if e["id"] in ids]
        if path.startswith("episode/"):
            e = next(e for e in everything if e["id"] == int(path.split("/")[1]))
            return {**e, "series": series(e["seriesId"])}
        if path in ("episodefile", "calendar", "language", "manualimport"):
            return []
        if path == "rootfolder":
            return [{"path": "/tv"}]
        if path == "command" and method == "POST":
            self.imports.append(body)
            return {"id": len(self.imports), "status": "completed"}
        if path.startswith("command/"):
            return {"id": int(path.split("/")[1]), "status": "completed"}
        return {"message": "NotFound"}, 404


class FakeUnshackle:
    """unshackle serve: downloads wait on JOB_PROMPT until answered and run until stopped; sign-ins wait on SIGN_IN_PROMPT."""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.answers: list[str] = []

    def call(self, method: str, path: str, secret: str | None = None, **kwargs):
        """Unshackle.call, set on the class: its own self is not passed."""
        body = kwargs.get("json") or {}
        key, _, rest = path.removeprefix("/api/").partition("/")
        if (method, path) == ("GET", "/api/health"):
            return {"version": "6.1.0", "update_check": {"update_available": False}}
        if (method, path) == ("GET", "/api/services"):
            return {"services": SERVICES}
        if (method, path) == ("GET", "/api/config"):
            return {"config": {"dl": {}, "cdm": {}}}
        if (method, path) == ("GET", "/api/env/check"):
            return {"checks": []}
        if (method, path) == ("GET", "/api/remote/logins"):
            return {"logins": []}
        if (method, path) == ("GET", "/api/cdm/devices"):
            return {"devices": []}
        if (method, path) == ("POST", "/api/search"):
            return {"results": [{"id": url.rsplit("/", 1)[1], "title": title, "url": url, "type": "series"}
                                for _, _, title, url in SERIES if body.get("query", "").lower() in title.lower()]}
        if (method, path) == ("POST", "/api/list-titles"):
            title = next((t for _, _, t, url in SERIES if body.get("title_id") in (url, url.rsplit("/", 1)[1])), None)
            if title is None:
                raise self.error(404, "no such title")
            return {"titles": [{"type": "episode", "season": 1, "number": n, "name": f"Episode {n}", "series_title": title}
                               for n, days in enumerate(AIRED_DAYS_AGO, 1) if days > 0]}
        if (method, path) == ("POST", "/api/list-tracks"):
            return {"audio": [{"language": "en"}], "subtitles": [{"language": "en"}]}
        if (method, path) == ("POST", "/api/download"):
            job_id = uuid.uuid4().hex
            self.jobs[job_id] = {"job_id": job_id, "status": "downloading", "progress": 10.0, "service": body.get("service"),
                                 "current_title": "Harbor Lights", "input_prompt": JOB_PROMPT, "wanted": body.get("wanted")}
            return {"job_id": job_id}
        if (method, path) == ("GET", "/api/download/jobs"):
            return {"jobs": list(self.jobs.values())}
        if key == "download" and rest.startswith("jobs/"):
            return self.job(method, rest.removeprefix("jobs/"), body)
        if (method, path) == ("POST", "/api/session/create"):
            session_id = uuid.uuid4().hex
            self.sessions[session_id] = {"prompt": SIGN_IN_PROMPT, "authentication": {"state": "waiting", "method": "credentials"}}
            return {"session_id": session_id}
        if key == "session" and rest.split("/")[0] in self.sessions:
            return self.session(method, rest, body)
        raise self.error(404, f"no {method} {path} in the fake Unshackle")

    def job(self, method: str, rest: str, body: dict) -> dict:
        job_id, _, action = rest.partition("/")
        job = self.jobs.get(job_id)
        if job is None:
            raise self.error(404, "no such job")
        if method == "POST" and action == "input":
            self.answers.append(body.get("response"))
            job["input_prompt"] = None
        elif method == "DELETE":
            job["status"] = "cancelled"
        return job

    def session(self, method: str, rest: str, body: dict) -> dict:
        session_id = rest.split("/")[0]
        if method == "DELETE":
            del self.sessions[session_id]
            return {}
        if method == "POST":
            self.answers.append(body.get("response"))
            self.sessions[session_id] = {"authentication": {"state": "authenticated", "method": "credentials"}}
        return self.sessions[session_id]

    @staticmethod
    def error(status: int, message: str) -> UnshackleError:
        e = UnshackleError(f"Unshackle: HTTP {status}: {message}")
        e.status = status
        return e


def configured(data: Path) -> dict:
    """An install set up with the fakes: Harbor Lights managed on ATVP since 60 days."""
    return {
        "settings": {"sonarr_url": SONARR_URL, "sonarr_api_key": SONARR_KEY, "sonarr_downloads": "/downloads",
                     "unshackle_mode": "remote", "unshackle_url": UNSHACKLE_URL, "unshackle_api_key": UNSHACKLE_KEY,
                     "downloads": str(data / "downloads"), "cookies_dir": str(data / "cookies"),
                     "unshackle_config_dir": str(data / "unshackle"), "timezone": "UTC", "country": "US"},
        "series": {900001: {"service": "ATVP", "title": SERIES[0][3], "file_name": "Harbor Lights",
                            "since": (NOW - timedelta(days=60)).isoformat()}},
    }


FAILED_RUN = "20260101-030000-000000-900001-S01E04"
FAILED_LOG = "\x1b[31m  ERROR : session expired\x1b[0m\r\n\x1b[31m\u2717 Download failed: session expired\x1b[0m\r\n"
WAITING_FOLDER = "unshackle-900001-S01E02"


def seed_downloads(data: Path) -> None:
    """A failed download in the history (with its log) and an episode waiting in the downloads folder."""
    runs = data / "runs"
    runs.mkdir(exist_ok=True)
    started = NOW - timedelta(hours=2)
    (runs / f"{FAILED_RUN}.json").write_text(json.dumps({
        "id": FAILED_RUN, "series": "Harbor Lights", "tvdbId": 900001, "sxxeyy": "S01E04", "service": "ATVP", "kind": "auto",
        "started": started.isoformat(), "ended": (started + timedelta(minutes=1)).isoformat(), "outcome": "failed",
        "episodeId": 1004, "step": "done", "tracks": [], "cause": "session expired", "detail": "", "attempts": 1}))
    (runs / f"{FAILED_RUN}.log").write_text(FAILED_LOG)
    waiting = data / "downloads" / WAITING_FOLDER
    waiting.mkdir(parents=True)
    (waiting / "Harbor.Lights.S01E02.1080p.WEB-DL.mkv").write_bytes(bytes(4096))


def assert_accessible(page: Page) -> None:
    results = Axe().run(page)
    assert results.violations_count == 0, results.generate_report()


def wait_until(check: Callable[[], object], timeout: float = 5.0) -> None:
    """For what the server or a fake does after a click, which the page alone cannot show."""
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise AssertionError(f"still not true after {timeout} s")
        time.sleep(0.05)
