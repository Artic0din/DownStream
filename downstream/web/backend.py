"""downloader, through its REST API (`downloader serve`).

Remote: a serve that already runs (another container, another machine), reached with
its URL and API key. Local: DownStream starts one itself from the Downloader installed
on this computer, bound to 127.0.0.1 on a free port, with a key made up for the run
and set in memory, so the user's downstream.yaml is never touched.
"""

import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

from downstream.web.files import no_credentials

# Runs with Downloader's own Python: its config, cookies and CDMs, plus a key for this run.
# Port and key come through the environment, never the command line (which every user of the machine
# can read). Where it can, DownStream binds the socket itself and hands it over: no moment when the port
# is free for another program to take and pass for serve.
LAUNCHER = """
import os
from downstream.downloader.core.config import config
config.serve["api_secret"] = key = os.environ.pop("DOWNSTREAM_SERVE_KEY")
# Downloader 6 lets a key use the server's proxies (a country code, nordvpn:fr) only with server_proxy. A key listed in
# serve.users is no longer the admin one (unlisted: every right), so this run's key gets every right the admin key has,
# and the devices serve would give it; 5.4 reads server_cdm and the devices among them, and serves as before
from pathlib import Path
def device_names(folder, pattern):
    try:
        return [p.stem for p in Path(getattr(config.directories, folder)).glob(pattern)]
    except (AttributeError, TypeError, OSError):
        return []
users = config.serve.get("users") if isinstance(config.serve.get("users"), dict) else {}
users[key] = {"devices": device_names("wvds", "*.wvd"), "playready_devices": device_names("prds", "*.prd"),
              "username": "api_user", "admin": True, "server_cdm": True, "server_vault": True, "server_accounts": True,
              "server_proxy": True}
config.serve["users"] = users
port, fd = os.environ.pop("DOWNSTREAM_SERVE_PORT"), os.environ.pop("DOWNSTREAM_SERVE_FD", "")
if fd:
    import socket
    from aiohttp import web
    sock, run_app = socket.socket(fileno=int(fd)), web.run_app
    web.run_app = lambda app, *args, host=None, port=None, **kw: run_app(app, *args, sock=sock, **kw)
from downstream.downloader.core.__main__ import main
main(["serve", "--api-only", "-h", "127.0.0.1", "-p", port])
"""

TERMINAL = {"completed", "failed", "cancelled"}

AUTHENTICATION_STATES = {
    "ready",
    "session_present",
    "session_expired",
    "session_rejected",
    "renewing",
    "repairing",
    "fallback",
    "waiting",
    "authenticated",
    "timed_out",
    "cancelled",
    "error",
}
AUTHENTICATION_METHODS = {"cookies", "credentials", "pairing"}
AUTHENTICATION_FAILURES = {
    "authentication_rejected",
    "entitlement",
    "region",
    "concurrency",
    "network",
    "manifest",
    "drm",
    "licence",
    "application",
}
TERMINAL_AUTHENTICATION_STATES = {"authenticated", "timed_out", "cancelled", "error"}


def authentication_observation(value) -> dict | None:
    """Return one strictly allowlisted core lifecycle snapshot."""
    allowed = {"state", "method", "available_methods", "next_method", "failure"}
    if not isinstance(value, dict) or set(value) - allowed:
        return None
    state = value.get("state")
    method = value.get("method")
    next_method = value.get("next_method")
    failure = value.get("failure")
    methods = value.get("available_methods", [])
    if not isinstance(state, str) or state not in AUTHENTICATION_STATES:
        return None
    if method is not None and (not isinstance(method, str) or method not in AUTHENTICATION_METHODS):
        return None
    if next_method is not None and (not isinstance(next_method, str) or next_method not in AUTHENTICATION_METHODS):
        return None
    if failure is not None and (not isinstance(failure, str) or failure not in AUTHENTICATION_FAILURES):
        return None
    if not isinstance(methods, (list, tuple)) or any(
        not isinstance(item, str) or item not in AUTHENTICATION_METHODS for item in methods
    ):
        return None
    if len(set(methods)) != len(methods):
        return None
    if state == "ready":
        if not methods or method or next_method or failure:
            return None
    elif methods:
        return None
    if state == "fallback":
        if not method or not next_method or method == next_method or failure is None:
            return None
    elif next_method is not None:
        return None
    if state == "error":
        if failure is None:
            return None
    elif state != "fallback" and failure is not None:
        return None
    result = {"state": state}
    if method is not None:
        result["method"] = method
    if methods:
        result["available_methods"] = list(methods)
    if next_method is not None:
        result["next_method"] = next_method
    if failure is not None:
        result["failure"] = failure
    return result


class DownloaderError(Exception):
    """downloader cannot be reached or refused a request; the message says why."""

    retry_after = 0  # serve's own limit on requests reached (Downloader 6): seconds before it answers again
    status = 0  # the HTTP status serve answered with, when it answered one
    error_code = ""  # fixed API classification, when serve supplied one


# Downloader 6 serves its proxies (a country code, a provider) only to a key allowed to (server_proxy)
PASSING = (
    "NETWORK_ERROR",
    "SERVICE_UNAVAILABLE",
    "SERVER_DRAINING",
)  # serve's error codes worth another try
PROXY_REFUSED = re.compile(
    r"does not resolve country codes into proxies|in a different region from yours",
    re.IGNORECASE,
)
PROXY_HINT = (
    "Downloader 6 doesn't let DownStream use its proxies (a country code such as au, or a provider): "
    "allow it in Services"
)


def response_error(response: requests.Response) -> tuple[dict, str, str | None]:
    """The useful, safe parts of an Downloader error response."""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    message = next(
        (
            value.strip()
            for key in ("message", "error", "detail")
            if isinstance((value := payload.get(key)), str) and value.strip()
        ),
        response.text.strip(),
    )
    if not message or re.search(r"<\s*(?:!doctype|html|head|body|h\d)\b", message, re.IGNORECASE):
        message = response.reason or "Request failed"
    message = no_credentials(message)[:500]
    reference = no_credentials(str(payload.get("ref") or "").strip())[:490]
    if reference and reference not in message:
        suffix = f" (ref {reference})"
        message = f"{message[: 500 - len(suffix)].rstrip()}{suffix}"
    details = payload.get("details") or {}
    service = str(details.get("service") or "").strip() if isinstance(details, dict) else ""
    return payload, message, service or None


def downloader_python(command: str) -> tuple[str, Path]:
    """The Python that runs the `downstream-dl` command (its script's shebang, or the current venv's Python),
    and the folder to run it from: a git clone's, when the command is in its .venv."""
    requested = command or "downstream-dl"
    found = shutil.which(requested)
    if not found and not command:
        sibling = Path(sys.executable).parent / "downstream-dl"
        if sibling.is_file():
            found = str(sibling)
        else:
            return sys.executable, Path.home()
    if not found:
        raise DownloaderError(
            f"The {requested!r} command was not found. Install DownStream, "
            "or give the full path to its command in Settings › Downloader."
        )
    script = Path(found).resolve()
    venv = script.parent.parent
    folder = venv.parent if venv.name == ".venv" else Path.home()
    with script.open("rb") as f:
        first = f.readline(512)
    if first.startswith(b"#!") and b"python" in first:
        words = first[2:].decode(errors="replace").strip().split()
        if Path(words[0]).name == "env":  # #!/usr/bin/env python3: the Python env would find, not env itself
            named = next((w for w in words[1:] if not w.startswith("-")), "")
            if resolved := shutil.which(named):
                return resolved, folder
        else:
            return words[0], folder
    for name in (
        "python.exe",
        "python3",
        "python",
    ):  # a Windows .exe launcher, or an odd shebang
        if (script.parent / name).exists():
            return str(script.parent / name), folder
    raise DownloaderError(
        f"Could not tell which Python runs {script}. Check the Downloader command in Settings › Downloader, then try again."
    )


EXAMPLE_KEYS = {"change-me-to-a-long-random-string", "the-DOWNSTREAM_DL_API_KEY-of-.env"}


class Local:
    """A serve of our own, started on demand and restarted if it dies."""

    def __init__(self, log_file: Path):
        self.log_file = log_file
        self.process: subprocess.Popen | None = None
        self.started: datetime | None = None
        self.url = self.key = ""
        self.command = None
        self.lock = threading.Lock()
        self.failed: tuple[str, float, DownloaderError] | None = None  # the command that would not start, when, and why
        self.closed = False  # stopped at shutdown: never started again

    def refuse_if_closed(self) -> None:
        if self.closed:
            self.stop()
            raise DownloaderError("DownStream is shutting down: downloader serve is not started again")

    def recent_failure(self, command: str) -> None:
        """Say a start that failed under a minute ago again, instead of every caller waiting up to 90 s for another."""
        failed = self.failed  # once: a restart or a save may clear it from another thread meanwhile
        if failed and failed[0] == command and time.monotonic() - failed[1] < 60:
            raise failed[2]

    def endpoint(self, command: str) -> tuple[str, str]:
        self.recent_failure(command)
        with self.lock:
            self.recent_failure(command)  # callers that waited for the start that has just failed
            if self.process and self.process.poll() is None and command == self.command:
                return self.url, self.key
            self.stop()
            try:
                self.start(command)
            except DownloaderError as e:
                self.failed = (command, time.monotonic(), e)
                raise
            return self.url, self.key

    def start(self, command: str) -> None:
        self.refuse_if_closed()
        python, folder = downloader_python(command)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        handed = os.name != "nt"  # Windows cannot pass a socket this way: there, serve binds the port itself
        if handed:
            sock.listen(128)
            sock.set_inheritable(True)
        else:
            sock.close()
        self.key, self.url, self.command = (
            secrets.token_urlsafe(24),
            f"http://127.0.0.1:{port}",
            command,
        )
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        if self.log_file.exists() and self.log_file.stat().st_size > 20_000_000:  # one older log kept, no more
            self.log_file.replace(self.log_file.with_suffix(".log.1"))
        log = self.log_file.open("ab")
        env = {
            **os.environ,
            "DOWNSTREAM_SERVE_KEY": self.key,
            "DOWNSTREAM_SERVE_PORT": str(port),
        }
        if handed:
            env["DOWNSTREAM_SERVE_FD"] = str(sock.fileno())
        try:
            self.process = subprocess.Popen(
                [python, "-c", LAUNCHER],
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=folder,
                env=env,
                pass_fds=(sock.fileno(),) if handed else (),
            )
        except OSError as e:  # its Python is gone or not runnable: health and callers handle DownloaderError only
            raise DownloaderError(f"Could not start downloader serve with {python}: {no_credentials(e)}") from e
        finally:
            if handed:
                sock.close()  # serve has its own copy
        deadline = time.monotonic() + 90  # Downloader loads every service at start
        while time.monotonic() < deadline:
            self.refuse_if_closed()
            if self.process.poll() is not None:
                raise DownloaderError(f"downloader serve stopped at start: {self.tail()}")
            probe = {
                "headers": {"X-Secret-Key": self.key},
                "timeout": 2,
                "allow_redirects": False,
                "proxies": {"http": None, "https": None, "all": None},
            }
            try:
                health = requests.get(f"{self.url}/api/health", **probe)
                if not 200 <= health.status_code < 300:
                    raise requests.HTTPError(
                        f"Unexpected health response status: {health.status_code}",
                        response=health,
                    )
            except requests.RequestException:
                time.sleep(0.5)
                continue
            try:
                response = requests.get(f"{self.url}/api/remote/logins", **probe)
                if response.status_code in (404, 405):
                    self.stop()
                    raise DownloaderError(
                        "The configured Downloader does not support secure device approvals; update it before using this local core"
                    )
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError(
                        f"Unexpected remote logins response status: {response.status_code}",
                        response=response,
                    )
            except DownloaderError:
                raise
            except requests.RequestException:
                time.sleep(0.5)
                continue
            self.started = datetime.now(timezone.utc)
            return
        self.stop()
        raise DownloaderError(f"downloader serve did not answer within 90 s: {self.tail()}")

    def tail(self, lines: int = 3, sep: str = " / ") -> str:
        try:
            with self.log_file.open("rb") as f:  # its end only: the log grows for as long as serve runs
                f.seek(max(0, f.seek(0, os.SEEK_END) - 400_000))
                text = f.read().decode(errors="replace")
        except OSError:
            return "no output"
        return sep.join(text.strip().splitlines()[-lines:]) or "no output"

    def paths(self, command: str) -> dict[str, Path]:
        """Where this downloader keeps its config file, cookies and CDMs, as it says itself (asked once)."""
        cached = getattr(self, "_paths", (None, None))  # read once: a restart may drop it meanwhile
        if cached[0] != command:
            python, folder = downloader_python(command)
            ask = (
                "from downstream.downloader.core.config import config, config_path; d = config.directories\n"
                "print(config_path or ''); print(d.cookies.resolve()); print(d.wvds.resolve()); print(d.prds.resolve());"
                " print(d.temp.resolve()); print(d.cache.resolve())"
            )
            try:
                out = subprocess.run(
                    [python, "-c", ask],
                    cwd=folder,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except subprocess.TimeoutExpired as e:
                raise DownloaderError(
                    f"Downloader did not answer within 60 s when asked where its files are ({python})"
                ) from e
            except OSError as e:
                raise DownloaderError(
                    f"Could not ask Downloader where its files are with {python} ({no_credentials(e)}). Check the Downloader command in Settings › Downloader, then try again."
                ) from e
            lines = out.stdout.rstrip("\n").split("\n")[-6:]  # its first line is empty with no downstream.yaml yet
            if out.returncode or len(lines) != 6:
                raise DownloaderError(
                    f"Could not ask Downloader where its files are: {no_credentials(out.stderr.strip())[-300:]}"
                )
            cached = self._paths = (
                command,
                dict(
                    zip(
                        ("config", "cookies", "wvds", "prds", "temp", "cache"),
                        map(Path, lines),
                    )
                ),
            )
        return cached[1]

    def cookies_dir(self, command: str) -> Path:
        return self.paths(command)["cookies"]

    def restart(self, command: str) -> None:
        with self.lock:
            self.failed = None  # asked for: tried now, not refused for the minute
            self.__dict__.pop("_paths", None)  # downstream.yaml's directories: may have changed: asked again
            self.stop()
            try:
                self.start(command)
            except DownloaderError as e:
                self.failed = (
                    command,
                    time.monotonic(),
                    e,
                )  # the callers waiting on this lock are told, not made to start again
                raise

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()  # reaped: no zombie left behind
        self.process, self.started = None, None

    def close(self) -> None:
        """The final stop: no serve runs after it, not even from a start already under way."""
        self.closed = True  # before the lock: a start under way gives up instead of holding it for up to 90 s
        with self.lock:
            self.stop()


class Downloader:
    name = ""  # another serve's name in Settings; the main one has none

    def __init__(self, data_dir: Path):
        self.local = Local(data_dir / "downloader-serve.log")
        self.settings: dict = {}
        self._services: tuple[float, list] = (0.0, [])
        self._remote: tuple[float, list] = (0.0, [])
        self._config: tuple[float, dict] = (0.0, {})
        self._down: dict[str, tuple[float, DownloaderError]] = {}
        self._cache_lock = threading.Lock()
        self.proxy_refused = ""  # when serve last refused its proxies to this key (Downloader 6, no server_proxy)

    def configure(self, settings: dict) -> None:
        self.settings = settings
        self._services = (0.0, [])
        self._remote = (0.0, [])
        with self._cache_lock:
            self._config = (0.0, {})
            self._down = {}
        self.local.failed = None  # settings or downstream.yaml changed: a start is worth another try

    def cached_get(self, path: str, *, cache_404: bool = False) -> dict:
        """A GET whose answer is kept: an unreachable endpoint is said at once for a minute, instead of each call
        waiting for the connection to time out (5 s) again, without poisoning unrelated endpoints."""
        down = self._down
        at, error = down.get(path, (0.0, None))
        if error and time.monotonic() - at < 60:
            raise error
        try:
            payload = self.call("GET", path)
            down.pop(path, None)
            return payload
        except DownloaderError as e:
            if "unreachable" in str(e) or (cache_404 and getattr(e, "status", None) == 404):
                down[path] = (time.monotonic(), e)
            raise

    def logins(self) -> list[dict]:
        """Transient caller-owned remote login state, strictly bounded at the core response."""
        if self.mode == "local" and not (self.local.process and self.local.process.poll() is None):
            return []
        try:
            payload = self.call("GET", "/api/remote/logins", timeout=(2, 4))
        except DownloaderError:
            return []  # an older or temporarily unavailable core: download-job approvals still work
        logins = payload.get("logins") or [] if isinstance(payload, dict) else []
        result = []
        for login in logins if isinstance(logins, list) else []:
            if not isinstance(login, dict):
                continue
            approval = login.get("approval") if isinstance(login, dict) else None
            message = approval.get("message") if isinstance(approval, dict) else None
            observation = authentication_observation(login.get("authentication"))
            item = {
                "id": str(login.get("id") or "")[:128],
                "service": str(login.get("service") or "")[:64],
            }
            if isinstance(message, str) and message:
                item["approval"] = {"message": message[:2000]}
            if observation is not None:
                item["authentication"] = observation
            if (item.get("approval") or observation is not None) and item["service"]:
                result.append(item)
        return result

    def approvals(self) -> list[dict[str, str]]:
        """Transient approvals for caller-owned remote logins; never read them from durable logs."""
        return [
            {"service": login["service"], "message": login["approval"]["message"]}
            for login in self.logins()
            if login.get("approval")
        ]

    @property
    def mode(self) -> str:
        return self.settings.get("downloader_mode") or ("remote" if self.settings.get("downloader_url") else "local")

    def endpoint(self) -> tuple[str, str]:
        if self.mode == "remote":
            url = str(self.settings.get("downloader_url") or "").rstrip("/")
            if not url:
                raise DownloaderError("Set the address of downloader serve in Settings › Downloader")
            key = str(self.settings.get("downloader_api_key") or "")
            if key in EXAMPLE_KEYS:  # the value of .env.example: anyone who read it knows it
                raise DownloaderError(
                    "The API key of downloader serve is still the example one: put a long random one in "
                    "DOWNSTREAM_DL_API_KEY and in serve: api_secret (openssl rand -hex 32)"
                )
            return url, key
        return self.local.endpoint(str(self.settings.get("downloader_command") or ""))

    def call(self, method: str, path: str, secret: str | None = None, **kwargs):
        if path in (
            "/api/search",
            "/api/list-titles",
            "/api/list-tracks",
        ) and isinstance(kwargs.get("json"), dict):
            kwargs["json"] = self.relayed(kwargs["json"])
        url, key = self.endpoint()
        timeout = kwargs.pop("timeout", (5, 60))
        try:
            r = requests.request(
                method,
                f"{url}{path}",
                headers={"X-Secret-Key": secret or key},
                timeout=timeout,  # a server down: 5 s, not 60
                allow_redirects=False,
                **kwargs,
            )  # the key is sent only where it was configured
        except requests.RequestException as e:
            raise DownloaderError(no_credentials(f"downloader serve is unreachable at {url}: {e}")) from e
        if r.is_redirect:
            to = urlparse(urljoin(r.url, r.headers.get("Location", "")))  # http to https, or a base path, shows as such
            host = f"{to.scheme}://{to.netloc.rpartition('@')[2]}" if to.netloc else ""
            if host and path and to.path.endswith(path):  # the same route under another address: that address to type
                raise DownloaderError(
                    no_credentials(
                        f"{url} redirects to {host}{to.path[: -len(path)]}: use that address "
                        "for downloader serve in Settings › Downloader"
                    )
                )
            # another route: no address can be told from it, so none is offered as the one to type
            raise DownloaderError(
                no_credentials(
                    f"{url} redirects to {host + to.path if host else 'another address'}, "
                    "which is not downloader serve's: check its address in Settings › Downloader"
                )
            )
        if r.status_code == 429:  # a limit set on the key (Downloader 6): waited for, not a lost job
            err = DownloaderError("downloader serve is busy: its limit of requests for this key is reached")
            asked = str(r.headers.get("Retry-After") or "60")
            err.retry_after = (
                max(1, int(asked)) if asked.isdigit() else 60
            )  # never 0: callers read that as "no wait asked"
            raise err
        if not r.ok:
            payload, message, service = response_error(r)
            provider_auth_failed = payload.get("error_code") == "AUTH_FAILED"
            if (
                code := str(payload.get("error_code") or "")
            ) in PASSING:  # after 6.0.0: a network or service hitch (424),
                message = f"{message.strip()[:480]} ({code})"  # or serve draining before a restart (409)
            if r.status_code == 401:
                if provider_auth_failed:
                    message = f"{message}. Check this service's sign-in/session in Downloader."
                else:
                    message = (
                        "Downloader rejected the internal API key. Check the server API key in Settings › Downloader."
                    )
            if (
                not provider_auth_failed and "requested CDM is not permitted" in message
            ):  # --cdm, Downloader 6: the operator's opt-in
                message = (
                    "Downloader refuses to pick the CDM device named in --cdm: allow it in downstream.yaml "
                    "with serve: cdm_overrides: true (or a list of devices), then restart Downloader"
                )
            if not provider_auth_failed and PROXY_REFUSED.search(message):
                self.proxy_refused = datetime.now(timezone.utc).isoformat()
                message = PROXY_HINT
            owner = f"{service} through Downloader" if service else "Downloader"
            err = DownloaderError(no_credentials(f"{owner}: HTTP {r.status_code}: {message}"))
            err.status = r.status_code
            err.error_code = "AUTH_FAILED" if provider_auth_failed else ""
            raise err
        try:
            return r.json()
        except ValueError:  # a proxy's login page, or another program at this address
            raise DownloaderError(
                no_credentials(f"{url} did not answer like downloader serve (no JSON): is the address right?")
            ) from None

    def services(self) -> list[dict]:
        """Tag, URL and help of each service, kept 10 minutes."""
        fetched, services = self._services
        if not services or time.monotonic() - fetched > 600:
            services = self.cached_get("/api/services")["services"]
            self._services = (time.monotonic(), services)
        return services

    def remote_services(self) -> list[dict]:
        """The servers of Downloader's remote_services and the services each offers (for --remote), kept
        10 minutes: their names in /api/config and each one's /api/services?remote= (Downloader after 6.0.0); none when
        this Downloader cannot tell (unreachable, say), asked again after a minute."""
        until, servers = self._remote  # until when the answer holds: 0.0 at first, so asked at once whatever the uptime
        if time.monotonic() >= until:
            servers, keep = [], 600
            try:
                names = self.config().get("remote_services")
            except DownloaderError:  # serve still starting after a reboot, say: not kept the full 10 minutes
                names, keep = None, 60
            for name in names if isinstance(names, list) else []:
                try:
                    servers.append(
                        {
                            "name": name,
                            "services": self.call("GET", "/api/services", params={"remote": name}).get("services")
                            or [],
                        }
                    )
                except DownloaderError:
                    keep = 60  # that server down: the others' options still shown, and it is asked again soon
            self._remote = (time.monotonic() + keep, servers)
        return servers

    def health(self) -> dict:
        """Its version, and whether a newer one is out."""
        return self.call("GET", "/api/health")

    def tools(self) -> list[dict]:
        """The programs Downloader needs (ffmpeg, mkvmerge, shaka-packager…): found or not, and their version."""
        return self.call("GET", "/api/env/check")["checks"]

    def jobs(self) -> list[dict]:
        return self.call("GET", "/api/download/jobs")["jobs"]

    def restart(self, dashboard_key: str = "") -> None:
        if self.mode == "remote":
            raise DownloaderError("A remote downloader serve is restarted where it runs")
        try:  # after 6.0.0, with serve.dashboard.key: no new work while it checks, never a download cut off by the restart
            status = self.call("POST", "/api/dashboard/drain", secret=dashboard_key) if dashboard_key else None
        except DownloaderError:
            status = None  # 6.0.0, or not running: restarted as before
        if status:
            busy = sum(int((status.get("jobs") or {}).get(s) or 0) for s in ("downloading", "queued")) + int(
                status.get("sessions") or 0
            )
            if busy:
                try:
                    self.call("DELETE", "/api/dashboard/drain", secret=dashboard_key)
                except DownloaderError:
                    pass
                raise DownloaderError("Downloader is still downloading: restart it once it is done")
        self.local.restart(str(self.settings.get("downloader_command") or ""))
        self.configure(
            self.settings
        )  # a restarted serve reads downstream.yaml afresh: so does the copy kept 10 minutes

    def dashboard(self, dashboard_key: str, what: str = "status", **params) -> dict | None:
        """/api/dashboard/<what>: its stats, log, remote sessions (after 6.0.0, with serve.dashboard.key);
        None when it cannot tell."""
        if not dashboard_key:
            return None
        try:
            return self.call(
                "GET",
                f"/api/dashboard/{what}",
                secret=dashboard_key,
                params=params or None,
            )
        except DownloaderError:
            return None

    def remote_logins(self) -> list[dict]:
        """The logins a remote server waits on (an OTP, a PIN) while a listing goes through it (after 6.0.0)."""
        return self.call("GET", "/api/remote/logins").get("logins") or []

    def dl_config(self) -> dict:
        """The `dl:` section of its downstream.yaml (secrets redacted), kept 10 minutes."""
        dl = self.config().get("dl")
        return dl if isinstance(dl, dict) else {}

    def cdm_config(self) -> dict:
        """The `cdm:` section of its downstream.yaml: the device each service decrypts with, and the default."""
        return self.config().get("cdm") or {}

    def config(self) -> dict:
        """Its downstream.yaml (secrets redacted), kept 10 minutes."""
        with self._cache_lock:
            fetched, config = self._config
            down = self._down
        if not fetched or time.monotonic() - fetched > 600:
            payload = self.cached_get("/api/config", cache_404=True)
            if not isinstance(payload, dict) or not isinstance(payload.get("config"), dict):
                return {}
            config = payload["config"]
            now = time.monotonic()
            with self._cache_lock:
                if self._down is down:
                    self._config = (now, config)
        return config

    def relayed(self, payload: dict) -> dict:
        """dl's --remote [--server X] as serve takes it: the server's name in "remote", the one of remote_services
        when none is named. A download, a search and a listing all go through that server."""
        if payload.get("remote") is not True:
            return payload
        names = self.config().get("remote_services")
        names = names if isinstance(names, list) else []
        server = payload.get("server") or (names[0] if len(names) == 1 else None)
        if not server:
            raise DownloaderError(
                "--remote needs --server: name one of remote_services in downstream.yaml"
                if names
                else "--remote needs a server in remote_services of downstream.yaml (and Downloader after 6.0.0)"
            )
        return {**{k: v for k, v in payload.items() if k != "server"}, "remote": server}

    def download(self, payload: dict) -> str:
        payload = self.relayed(payload)
        if not payload.get("remote"):
            # A service that failed to import is in serve's load_errors (Downloader after 5.4.0; none before): told
            # now, not once the job fails. Asked afresh each time, not the cached list: serve may have restarted.
            catalogue = self.call("GET", "/api/services")
            tag = str(payload.get("service") or "")
            for error in catalogue.get("load_errors") or []:
                if isinstance(error, str) and error.partition(":")[0].casefold() == tag.casefold():
                    # its own words stay out: the error may quote a secret; a missing module is safe to name
                    if module := re.search(r"No module named '([A-Za-z0-9_.]+)'", error):
                        raise DownloaderError(
                            f"{tag} did not load in downloader serve: the Python module {module[1]} is missing "
                            "on the machine where it runs. Its startup log has more details"
                        )
                    raise DownloaderError(f"{tag} did not load in downloader serve: its startup log says why")
        return self.call("POST", "/api/download", json=payload)["job_id"]

    def job(self, job_id: str) -> dict:
        return self.call("GET", f"/api/download/jobs/{job_id}")

    def cancel(self, job_id: str) -> None:
        self.call("DELETE", f"/api/download/jobs/{job_id}")

    def close(self) -> None:
        self.local.close()


if __name__ == "__main__":  # python -m downstream.web.backend [command]: start a local serve and list its services
    u = Downloader(Path(os.environ.get("TMPDIR", "/tmp")))  # nosec B108 - CLI dev entry point default
    u.configure({"downloader_command": sys.argv[1] if len(sys.argv) > 1 else ""})
    try:
        print(sorted(s["tag"] for s in u.services()))
    finally:
        u.close()
