#!/usr/bin/env python3
"""Verify the built DownStream wheel in a fresh isolated venv with read-only site-packages.

Checks:
1. Built-in discovery loads the exact 14 production services from site-packages/downstream/services/
   with zero dual sys.modules entries and zero writable paths inside site-packages.
2. External override directory (DOWNSTREAM_SERVICES_DIR) override -> reload -> removal -> built-in fallback.
3. Booting the real `downstream` web CLI from that same read-only wheel serves static assets,
   renders CHANGELOG.md via /api/changelog, runs in-process with ZERO `serve` subprocesses
   (reporting all 14 services via /api/downloader/test), and enforces external REST auth on
   /api/health (X-Secret-Key) and /api/v1/status (X-Api-Key).
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from tools.ci.constants import EXPECTED_SERVICES
except ModuleNotFoundError:
    from constants import EXPECTED_SERVICES  # type: ignore[import-not-found,no-redef]

DISCOVERY_AND_OVERRIDE_SCRIPT = """
import importlib
import os
import secrets
import shutil
import sys
from pathlib import Path

expected = sorted(os.environ["VERIFY_EXPECTED_SERVICES"].split(","))
site_packages = Path(os.environ["VERIFY_SITE_PACKAGES"]).resolve()
override_dir = Path(os.environ["VERIFY_OVERRIDE_DIR"]).resolve()

import downstream
from downstream.downloader.core.config import Config, config
from downstream.downloader.core.service_repo import repos_base
from downstream.downloader.core.services import Services, discover_services, reload_services

# 1. Verify package resolves from read-only site-packages, NOT the repo checkout.
pkg_file = Path(downstream.__file__).resolve()
assert site_packages in pkg_file.parents, f"Expected wheel install under {site_packages}, got {pkg_file}"

# 2. Verify all writable directory defaults and service_repo repos_base stay outside site-packages.
for attr in (
    "user_configs",
    "data",
    "plugins",
    "downloads",
    "temp",
    "cache",
    "cookies",
    "logs",
    "exports",
    "wvds",
    "prds",
    "dcsl",
):
    val = getattr(config.directories, attr).resolve()
    assert site_packages not in val.parents and val != site_packages, (
        f"Writable directory config.directories.{attr} points inside site-packages: {val}"
    )

rb = repos_base().resolve()
assert site_packages not in rb.parents and rb != site_packages, (
    f"service_repo.repos_base() points inside site-packages: {rb}"
)

# 3. Verify built-in discovery loads exact 14 production services from site-packages with zero dual sys.modules.
discovered_paths, _shadowed = discover_services()
discovered = {p.parent.stem: p for p in discovered_paths}
assert sorted(discovered) == expected, f"Expected {expected}, got {sorted(discovered)}"
for tag, init_path in discovered.items():
    resolved = init_path.resolve()
    expected_path = (site_packages / "downstream" / "services" / tag / "__init__.py").resolve()
    assert resolved == expected_path, f"Service {tag} resolved to {resolved}, expected {expected_path}"

initial_sys_path = list(sys.path)
for tag in expected:
    svc_cls = Services.load(tag)
    assert svc_cls is not None
    assert f"downstream.services.{tag}" in sys.modules, f"Missing canonical sys.modules['downstream.services.{tag}']"
    assert tag not in sys.modules, f"Dual bare sys.modules[{tag!r}] entry detected!"

# Verify Commands and Vaults load under canonical downstream.downloader.* with zero bare entries or sys.path mutation.
from downstream.downloader.core.commands import Commands
from downstream.downloader.core.vaults import MODULES as VAULT_MODULES

cmd_names = Commands().list_commands(None)
assert cmd_names, "No CLI commands discovered"
for bare in ("dl", "env", "serve", "setup", "cfg", "kv", "SQLite", "HTTP"):
    assert bare not in sys.modules, f"Dual bare sys.modules[{bare!r}] entry detected!"
assert VAULT_MODULES, "No vaults discovered"
assert sys.path == initial_sys_path, f"sys.path mutated during discovery/loading: {sys.path} != {initial_sys_path}"

# Verify reload_services ignores _common so shared state cannot be evicted.
common_before = sys.modules.get("downstream.services._common.session_files")
assert reload_services(["_common"]) == []
if common_before is not None:
    assert sys.modules.get("downstream.services._common.session_files") is common_before

# 4. Verify external override directory -> reload -> removal -> built-in fallback.
override_amzn = override_dir / "AMZN"
override_amzn.mkdir(parents=True, exist_ok=True)
(override_amzn / "__init__.py").write_text(
    "from downstream.downloader.core.service import Service\\n"
    "class AMZN(Service):\\n"
    "    OVERRIDE_SENTINEL = 'from-override-dir'\\n"
    "    ALIASES = ('AMZN',)\\n",
    encoding="utf-8",
)

os.environ["DOWNSTREAM_SERVICES_DIR"] = str(override_dir)
reloaded_cfg = Config()
assert reloaded_cfg.directories.services[0].resolve() == override_dir, (
    f"Expected DOWNSTREAM_SERVICES_DIR first in services list, got {reloaded_cfg.directories.services}"
)
config.directories.services = reloaded_cfg.directories.services
errs = reload_services(["AMZN"])
assert not errs, f"reload_services(override) returned errors: {errs}"

assert Services.get_path("AMZN").resolve() == override_amzn.resolve()
override_cls = Services.load("AMZN")
assert getattr(override_cls, "OVERRIDE_SENTINEL", None) == "from-override-dir"
assert "downstream.services.AMZN" in sys.modules
assert "AMZN" not in sys.modules

# Remove override -> reload -> built-in fallback.
shutil.rmtree(override_amzn)
errs = reload_services(["AMZN"])
assert not errs, f"reload_services(fallback) returned errors: {errs}"
fallback_path = Services.get_path("AMZN").resolve()
expected_builtin = (site_packages / "downstream" / "services" / "AMZN").resolve()
assert fallback_path == expected_builtin, f"Expected built-in fallback {expected_builtin}, got {fallback_path}"
fallback_cls = Services.load("AMZN")
assert not hasattr(fallback_cls, "OVERRIDE_SENTINEL"), "Stale override class survived reload_services()"
assert "downstream.services.AMZN" in sys.modules
assert "AMZN" not in sys.modules

print("OK: discovery (14 services), zero dual sys.modules, read-only site-packages, override->reload->fallback passed")
"""


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def chmod_tree(root: Path, add_write: bool) -> None:
    for dirpath, _dirnames, filenames in os.walk(root, topdown=not add_write):
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                continue
            mode = p.stat().st_mode
            p.chmod(mode | 0o200 if add_write else mode & ~0o222)
        dp = Path(dirpath)
        mode = dp.stat().st_mode
        dp.chmod(mode | 0o200 if add_write else mode & ~0o222)


def snapshot_tree(root: Path) -> set[str]:
    entries: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        entries.add(rel_dir)
        for name in filenames:
            entries.add((Path(dirpath) / name).relative_to(root).as_posix())
    return entries


def http_request(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: float = 30.0,
) -> tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    active_opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with active_opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def wait_for_server(base_url: str, proc: subprocess.Popen[str], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"downstream web CLI exited early ({proc.returncode}):\n{out}")
        try:
            code, _ = http_request(f"{base_url}/", timeout=2.0)
            if code == 200:
                return
        except Exception as e:
            last_err = e
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {base_url}: {last_err}")


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a child server and its descendants safely on both POSIX and Windows."""
    if os.name == "nt" or not hasattr(os, "killpg"):
        if proc.poll() is not None:
            return
        try:
            subprocess.run(  # nosec B603 B607 - Windows process-tree cleanup in CI helper
                ["taskkill", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(  # nosec B603 B607 - Windows process-tree cleanup in CI helper
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                    timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        return
    # With start_new_session=True, proc.pid is the process group ID even after the parent exits,
    # so we still clean up any surviving descendants in that group.
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        pgid = proc.pid
    if proc.poll() is None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if proc.poll() is None:
        proc.wait(timeout=5)


def verify_wheel(wheel_path: Path, python_version: str = "3.13") -> None:
    wheel_path = wheel_path.resolve()
    if not wheel_path.is_file():
        raise FileNotFoundError(f"Wheel not found: {wheel_path}")

    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("uv binary not found on PATH")

    tmp_root = Path(tempfile.mkdtemp(prefix="downstream-wheel-verify-"))
    venv_dir = tmp_root / "venv"
    site_packages: Path | None = None

    try:
        res = subprocess.run(
            [uv_bin, "venv", str(venv_dir), "--python", python_version],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"uv venv failed:\n{res.stdout}\n{res.stderr}")
        venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        venv_python = venv_bin / ("python.exe" if os.name == "nt" else "python")
        downstream_cli = venv_bin / ("downstream.exe" if os.name == "nt" else "downstream")
        downstream_dl_cli = venv_bin / ("downstream-dl.exe" if os.name == "nt" else "downstream-dl")

        res = subprocess.run(
            [uv_bin, "pip", "install", "--python", str(venv_python), str(wheel_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"uv pip install failed:\n{res.stdout}\n{res.stderr}")

        sp_out = subprocess.run(
            [str(venv_python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
            check=True,
            capture_output=True,
            text=True,
        )
        site_packages = Path(sp_out.stdout.strip()).resolve()
        assert site_packages.is_dir(), f"Missing site-packages: {site_packages}"

        # Lock site-packages read-only before running any runtime check.
        before_snapshot = snapshot_tree(site_packages)
        chmod_tree(site_packages, add_write=False)

        empty_cwd = tmp_root / "empty_cwd"
        empty_cwd.mkdir()
        dl_config = tmp_root / "dl_config"
        dl_data = tmp_root / "dl_data"
        web_data = tmp_root / "web_data"
        downloads_dir = tmp_root / "downloads"
        override_dir = tmp_root / "override_services"
        for d in (dl_config, dl_data, web_data, downloads_dir, override_dir):
            d.mkdir(parents=True, exist_ok=True)

        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "PYTHONSTARTUP", "VIRTUAL_ENV", "DOWNSTREAM_SERVICES_DIR")
        }
        base_env.update(
            {
                "PATH": f"{venv_bin}{os.pathsep}{base_env.get('PATH', '')}",
                "DOWNSTREAM_CONFIG_DIR": str(dl_config),
                "DOWNSTREAM_DATA_DIR": str(dl_data),
                "DOWNSTREAM_DATA": str(web_data),
                "DOWNSTREAM_DOWNLOADS": str(downloads_dir),
                "HOME": str(tmp_root / "home"),
                "XDG_CONFIG_HOME": str(tmp_root / "xdg_config"),
                "XDG_DATA_HOME": str(tmp_root / "xdg_data"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        (tmp_root / "home").mkdir()

        # Check 1 + 2: discovery, zero dual sys.modules, writable path isolation, override->reload->fallback.
        check1_env = {
            **base_env,
            "VERIFY_EXPECTED_SERVICES": ",".join(EXPECTED_SERVICES),
            "VERIFY_SITE_PACKAGES": str(site_packages),
            "VERIFY_OVERRIDE_DIR": str(override_dir),
        }
        res = subprocess.run(
            [str(venv_python), "-c", DISCOVERY_AND_OVERRIDE_SCRIPT],
            cwd=empty_cwd,
            env=check1_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Wheel discovery/override check failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        print(res.stdout.strip())

        # Check 1b: verify default user_paths stay outside site-packages even when DOWNSTREAM_*_DIR are unset.
        default_paths_env = {
            k: v for k, v in base_env.items() if k not in ("DOWNSTREAM_CONFIG_DIR", "DOWNSTREAM_DATA_DIR")
        }
        res_def = subprocess.run(
            [
                str(venv_python),
                "-c",
                (
                    "import os\n"
                    "from pathlib import Path\n"
                    "from downstream.downloader.core.config import config\n"
                    "sp = Path(os.environ['VERIFY_SITE_PACKAGES']).resolve()\n"
                    "for attr in ('user_configs', 'data', 'downloads', 'temp', 'cache', 'logs', 'wvds', 'prds'):\n"
                    "    val = getattr(config.directories, attr).resolve()\n"
                    "    assert sp not in val.parents and val != sp, f'{attr} inside site-packages: {val}'\n"
                ),
            ],
            cwd=empty_cwd,
            env={**default_paths_env, "VERIFY_SITE_PACKAGES": str(site_packages)},
            capture_output=True,
            text=True,
            check=False,
        )
        if res_def.returncode != 0:
            raise RuntimeError(f"Default user_paths check failed:\n{res_def.stdout}\n{res_def.stderr}")

        # Seed engine downstream.yaml with an external API secret so we can verify external REST auth too.
        dl_secret = secrets.token_urlsafe(24)
        (dl_config / "downstream.yaml").write_text(f"serve:\n  api_secret: {dl_secret}\n", encoding="utf-8")

        # Check 3: boot real unified web CLI from read-only wheel and verify single-process runtime.
        port = find_free_port()
        password = secrets.token_urlsafe(16)
        # Seed minimal auth config via the installed wheel so we can sign in via /api/login.
        seed_res = subprocess.run(
            [
                str(venv_python),
                "-c",
                (
                    "import os, secrets; "
                    "from datetime import datetime, timezone; "
                    "import downstream.web.web as w; "
                    "cfg = w.read_config(); "
                    "cfg['auth'] = {"
                    "  'password': w.hash_password(os.environ['SMOKE_PW']), "
                    "  'secret': secrets.token_hex(32), "
                    "  'changed': datetime.now(timezone.utc).isoformat(), "
                    "}; "
                    "w.write_config(cfg)"
                ),
            ],
            cwd=empty_cwd,
            env={**base_env, "SMOKE_PW": password},
            capture_output=True,
            text=True,
            check=False,
        )
        if seed_res.returncode != 0:
            raise RuntimeError(f"Failed seeding web config:\n{seed_res.stdout}\n{seed_res.stderr}")

        web_env = {
            **base_env,
            "HOST": "127.0.0.1",
            "PORT": str(port),
        }
        popen_kwargs: dict[str, object] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        )
        proc = subprocess.Popen(
            [str(downstream_cli)],
            cwd=empty_cwd,
            env=web_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            **popen_kwargs,  # type: ignore[arg-type]
        )
        try:
            base_url = f"http://127.0.0.1:{port}"
            wait_for_server(base_url, proc)

            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPCookieProcessor(jar),
            )

            code, html = http_request(f"{base_url}/", opener=opener)
            assert code == 200 and b"DownStream" in html, f"Unexpected / response ({code})"
            html_text = html.decode("utf-8")
            script_match = re.search(r'<script\b[^>]*\bsrc="(/assets/[^"]+\.js)"', html_text)
            assert script_match is not None, f"Missing Vite entry script in /: {html_text[:400]!r}"
            style_match = re.search(r'<link\b[^>]*rel="stylesheet"[^>]*\bhref="(/assets/[^"]+\.css)"', html_text)
            assert style_match is not None, f"Missing Vite entry stylesheet in /: {html_text[:400]!r}"

            code, js = http_request(f"{base_url}{script_match.group(1)}", opener=opener)
            assert code == 200 and len(js) > 500, (
                f"Unexpected {script_match.group(1)} response ({code}, {len(js)} bytes)"
            )

            code, css = http_request(f"{base_url}{style_match.group(1)}", opener=opener)
            assert code == 200 and len(css) > 100, f"Unexpected {style_match.group(1)} response ({code})"

            try:
                stale_code, _ = http_request(f"{base_url}/assets/stale-nonexistent.js", opener=opener)
            except urllib.error.HTTPError as exc:
                stale_code = exc.code
            assert stale_code == 404, f"Expected 404 for stale chunk, got {stale_code}"

            code, _ = http_request(
                f"{base_url}/api/login",
                method="POST",
                headers={"X-DownStream": "1"},
                body={"password": password},
                opener=opener,
            )
            assert code == 200, f"Login failed with HTTP {code}"

            code, cl_raw = http_request(f"{base_url}/api/changelog", opener=opener)
            assert code == 200
            cl_data = json.loads(cl_raw)
            assert cl_data.get("releases"), f"Empty changelog releases from wheel: {cl_data}"

            # Exercise REAL in-process downloader bridge (ZERO `serve` daemon subprocesses).
            code, bridge_raw = http_request(
                f"{base_url}/api/downloader/test",
                method="POST",
                headers={"X-DownStream": "1"},
                body={},
                opener=opener,
                timeout=30.0,
            )
            assert code == 200, f"In-process downloader test failed with HTTP {code}: {bridge_raw!r}"
            bridge_data = json.loads(bridge_raw)
            assert bridge_data.get("services", 0) >= len(EXPECTED_SERVICES), (
                f"Expected at least {len(EXPECTED_SERVICES)} services from in-process engine, got {bridge_data}"
            )
            code, ui_health_raw = http_request(f"{base_url}/api/ui/health", opener=opener, timeout=10.0)
            assert code == 200 and isinstance(json.loads(ui_health_raw), dict)
            code, jobs_raw = http_request(
                f"{base_url}/api/download/jobs",
                headers={"X-Secret-Key": dl_secret},
                timeout=10.0,
            )
            assert code == 200 and isinstance(json.loads(jobs_raw).get("jobs"), list)

            # Verify zero child `serve` daemon subprocesses were spawned.
            if sys.platform != "win32":
                ps_out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,args="], text=True)
                child_serves = [
                    line
                    for line in ps_out.splitlines()
                    if len(line.strip().split(None, 2)) == 3
                    and line.strip().split(None, 2)[1] == str(proc.pid)
                    and "serve" in line.strip().split(None, 2)[2]
                ]
                assert not child_serves, f"Unexpected child serve subprocess(es): {child_serves}"

            # Verify external Downloader REST auth (X-Secret-Key) on the same unified server.
            try:
                http_request(f"{base_url}/api/health", timeout=10.0)
                raise AssertionError("Expected 401 on /api/health without X-Secret-Key")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401, f"Expected 401 on /api/health, got {exc.code}"
            code, dl_health_raw = http_request(
                f"{base_url}/api/health",
                headers={"X-Secret-Key": dl_secret},
                timeout=10.0,
            )
            assert code == 200 and json.loads(dl_health_raw).get("status") == "ok"

            # Verify /api/v1/* auth (X-Api-Key) on the same unified server.
            code, key_raw = http_request(
                f"{base_url}/api/api-key/new",
                method="POST",
                headers={"X-DownStream": "1"},
                body={"password": password},
                opener=opener,
            )
            assert code == 200
            v1_key = json.loads(key_raw)["key"]
            code, v1_raw = http_request(
                f"{base_url}/api/v1/status",
                headers={"X-Api-Key": v1_key},
                timeout=10.0,
            )
            assert code == 200 and isinstance(json.loads(v1_raw), dict)

            assert downstream_dl_cli.is_file()
            print(
                f"OK: unified single-process read-only wheel passed "
                f"(services={bridge_data['services']}, changelog_releases={len(cl_data['releases'])}, "
                f"zero_serve_subprocesses=True)"
            )
        finally:
            terminate_process_tree(proc)

        after_snapshot = snapshot_tree(site_packages)
        assert before_snapshot == after_snapshot, (
            f"site-packages mutated during runtime! Added: {sorted(after_snapshot - before_snapshot)}, "
            f"Removed: {sorted(before_snapshot - after_snapshot)}"
        )
        print("OK: zero writes to read-only site-packages verified")
    finally:
        if site_packages is not None and site_packages.exists():
            chmod_tree(site_packages, add_write=True)
        shutil.rmtree(tmp_root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", nargs="?", help="Path to built .whl file (default: sole wheel in dist/)")
    parser.add_argument("--python", default="3.13", help="Python version for isolated venv (default: 3.13)")
    args = parser.parse_args()

    if args.wheel:
        wheel_path = Path(args.wheel)
    else:
        wheels = sorted(Path("dist").glob("downstream-*.whl"))
        if len(wheels) != 1:
            print(f"Expected exactly 1 wheel in dist/, found {len(wheels)}", file=sys.stderr)
            return 1
        wheel_path = wheels[0]

    verify_wheel(wheel_path, python_version=args.python)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
