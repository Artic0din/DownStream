#!/usr/bin/env python3
"""Smoke-test and layer-audit a built DownStream linux/amd64 container image.

Checks:
1. Image metadata: linux/amd64, non-root default user, HEALTHCHECK configured, zero leaked secrets in Env.
2. Filesystem & layer audit inside image: zero .wvd/.prd/.env/.pem/.key/Cookies/downstream.yaml/.git/tests leaks,
   all 14 built-in service adapters + config.yaml + web static assets + CHANGELOG.md present under /opt/venv.
3. Media tools & bindings under arbitrary non-root UID:GID (--user 1026:100):
   shaka-packager, dovi_tool, hdr10plus_tool, mp4decrypt (banner without missing shared libs),
   ffmpeg, ffprobe, mkvmerge, pymediainfo (libmediainfo0v5), and ZoneInfo('Australia/Melbourne').
4. Live single-process runtime under --user 1026:100 --read-only --tmpfs /tmp:rw,noexec,nosuid:
   - Non-root writes succeed in /data while rootfs is read-only.
   - /health returns 200 and web GUI / + Vite /assets/*.js and /assets/*.css load cleanly.
   - Exactly one aiohttp server process and zero `serve` daemon subprocesses.
   - External Downloader REST API enforces X-Secret-Key (401 without/wrong key, 200 with valid key)
     and lists the exact 14 built-in adapters loaded from site-packages/downstream/services/.
   - External /api/v1/status enforces X-Api-Key (401 without key).
   - Zero Python tracebacks in container logs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess  # nosec B404 - invokes local docker CLI for CI container verification
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from tools.ci.constants import EXPECTED_SERVICES
except ModuleNotFoundError:
    from constants import EXPECTED_SERVICES  # type: ignore[import-not-found,no-redef]

PRIVATE_IP_RE = re.compile(r"\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b")

LAYER_AUDIT_SCRIPT = """
import json
import os
import sysconfig
from pathlib import Path

expected = sorted(os.environ["VERIFY_EXPECTED_SERVICES"].split(","))
site_packages = Path(sysconfig.get_paths()["purelib"]).resolve()
pkg_root = site_packages / "downstream"
assert pkg_root.is_dir(), f"Missing downstream package under {site_packages}"

# Check required files in installed wheel.
for rel in (
    "downstream/__init__.py",
    "downstream/downloader/downstream-example.yaml",
    "downstream/web/CHANGELOG.md",
    "downstream/web/dist/index.html",
    "downstream/web/dist/manifest.json",
    "downstream/web/dist/THIRD_PARTY_LICENSES.txt",
    "downstream/web/static/wordmark.svg",
    "downstream/web/static/sw.js",
):
    assert (site_packages / rel).is_file(), f"Missing required asset: {site_packages / rel}"

import shutil
assert shutil.which("node") is None and shutil.which("pnpm") is None, "Node/pnpm must not exist in runtime image"

# Verify exact 14 built-in services with __init__.py and config.yaml.
svc_root = pkg_root / "services"
found_svcs = sorted(p.name for p in svc_root.iterdir() if p.is_dir() and not p.name.startswith("_"))
assert found_svcs == expected, f"Expected {expected}, got {found_svcs}"
for tag in expected:
    assert (svc_root / tag / "__init__.py").is_file(), f"Missing {tag}/__init__.py"
    assert (svc_root / tag / "config.yaml").is_file(), f"Missing {tag}/config.yaml"

# Scan /opt/venv, /config, /data, /downloads, and /src (if any) for forbidden private/dev artifacts.
forbidden_suffixes = (".wvd", ".prd", ".pem", ".key")
forbidden_names = {"downstream.yaml", ".env", ".env.local", ".env.production"}
forbidden_dirs = {"cookies", "wvds", "prds", ".git", "_repos"}
leaks = []

for base in (pkg_root, Path("/config"), Path("/data"), Path("/downloads"), Path("/src")):
    if not base.exists():
        continue
    for dirpath, dirnames, filenames in os.walk(base):
        dp = Path(dirpath)
        for d in list(dirnames):
            if d.lower() in forbidden_dirs or (base == pkg_root and d == "tests"):
                leaks.append(f"forbidden directory: {dp / d}")
        for fn in filenames:
            fp = dp / fn
            lower = fn.lower()
            if lower.endswith(forbidden_suffixes) or fn in forbidden_names or fn.startswith(".env."):
                leaks.append(f"forbidden file: {fp}")

assert not leaks, "Leaked private/dev artifacts in image:\\n" + "\\n".join(leaks[:30])
print(json.dumps({"site_packages": str(site_packages), "services": found_svcs, "leaks": 0}))
"""

TOOLS_CHECK_SCRIPT = """
import json
import subprocess
from zoneinfo import ZoneInfo

import pymediainfo

def run(cmd, *, expect_zero=True):
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = (res.stdout + "\\n" + res.stderr).strip()
    if expect_zero and res.returncode != 0:
        raise RuntimeError(f"{cmd} exited {res.returncode}: {combined[:300]}")
    return res.returncode, combined

results = {}
for name, cmd in (
    ("shaka-packager", ["shaka-packager", "--version"]),
    ("dovi_tool", ["dovi_tool", "--version"]),
    ("hdr10plus_tool", ["hdr10plus_tool", "--version"]),
    ("ffmpeg", ["ffmpeg", "-version"]),
    ("ffprobe", ["ffprobe", "-version"]),
    ("git", ["git", "--version"]),
    ("mkvmerge", ["mkvmerge", "--version"]),
):
    _, out = run(cmd, expect_zero=True)
    results[name] = out.splitlines()[0] if out else "ok"

# Bento4 mp4decrypt has no --version flag; running without args prints its banner and exits non-zero.
_, mp4_out = run(["mp4decrypt"], expect_zero=False)
if "error while loading shared libraries" in mp4_out.lower() or "not found" in mp4_out.lower():
    raise RuntimeError(f"mp4decrypt failed to execute: {mp4_out[:300]}")
if "mp4 decrypter" not in mp4_out.lower() and "bento4" not in mp4_out.lower():
    raise RuntimeError(f"Unexpected mp4decrypt banner: {mp4_out[:300]}")
results["mp4decrypt"] = mp4_out.splitlines()[0]

assert pymediainfo.MediaInfo.can_parse(), "pymediainfo failed to load libmediainfo0v5"
results["pymediainfo"] = "can_parse=True"

expected_tz = "Australia/Melbourne"
tz = ZoneInfo(expected_tz)
assert tz.key == expected_tz
results["tzdata"] = expected_tz

print(json.dumps(results))
"""

PROC_AND_PATHS_SCRIPT = """
import json
import os
import sysconfig
from pathlib import Path

from downstream.downloader.core.config import config
from downstream.downloader.core.services import Services

assert config.directories.downloads.resolve() == Path("/downloads"), (
    f"Expected engine downloads dir /downloads, got {config.directories.downloads}"
)
site_packages = Path(sysconfig.get_paths()["purelib"]).resolve()
service_paths = {}
for tag in sorted(Services.get_tags()):
    p = Services.get_path(tag).resolve()
    assert site_packages in p.parents, f"Service {tag} loaded outside site-packages: {p}"
    service_paths[tag] = str(p)

# Verify /proc process tree has exactly one downstream server process and zero `serve` subprocesses.
procs = []
for entry in Path("/proc").iterdir():
    if not entry.name.isdigit():
        continue
    try:
        raw = (entry / "cmdline").read_bytes()
    except OSError:
        continue
    if not raw:
        continue
    args = [a.decode("utf-8", errors="replace") for a in raw.split(b"\\x00") if a]
    if not args:
        continue
    joined = " ".join(args)
    if int(entry.name) == os.getpid():
        continue
    procs.append((int(entry.name), joined))

serve_procs = [p for p in procs if " serve" in p[1] or p[1].endswith("serve")]
assert not serve_procs, f"Unexpected serve subprocess(es): {serve_procs}"
pid1 = [p for p in procs if p[0] == 1]
assert pid1 and ("tini" in pid1[0][1] or "docker-init" in pid1[0][1]), (
    f"Expected PID 1 reaper (tini/docker-init), found {pid1}"
)
server_procs = [p for p in procs if "downstream" in p[1] and not p[1].split()[0].endswith("tini")]
assert len(server_procs) == 1, f"Expected exactly 1 downstream server process, found {server_procs}"

# Verify non-root writes succeed in /data under --read-only rootfs.
probe = Path("/data/.nonroot-write-probe")
probe.write_text("ok", encoding="utf-8")
assert probe.read_text(encoding="utf-8") == "ok"
probe.unlink()

print(json.dumps({"service_count": len(service_paths), "server_procs": server_procs}))
"""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get(url: str, headers: dict[str, str] | None = None, timeout: float = 10.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _run_docker(args: list[str], *, check: bool = True, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("docker CLI not found on PATH")
    res = subprocess.run(  # nosec B603 - fixed local docker executable with controlled argument list
        [docker_bin, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed ({res.returncode}):\n{res.stdout}\n{res.stderr}")
    return res


def inspect_image_metadata(image: str) -> dict:
    raw = _run_docker(["image", "inspect", image]).stdout
    data = json.loads(raw)
    if not data:
        raise RuntimeError(f"docker image inspect returned empty result for {image}")
    info = data[0]
    assert info.get("Os") == "linux", f"Expected linux OS, got {info.get('Os')}"
    assert info.get("Architecture") == "amd64", f"Expected amd64 architecture, got {info.get('Architecture')}"
    cfg = info.get("Config") or {}
    user = str(cfg.get("User") or "")
    assert user and user not in ("root", "0", "0:0"), f"Expected non-root default USER, got {user!r}"
    assert cfg.get("Healthcheck"), "Missing HEALTHCHECK in image metadata"

    for env_entry in cfg.get("Env") or []:
        key, _, val = env_entry.partition("=")
        if key in ("SONARR_API_KEY", "SETUP_TOKEN", "DOWNSTREAM_DL_API_KEY") and val:
            raise AssertionError(f"Secret env var {key} baked into image metadata!")
        if PRIVATE_IP_RE.search(val):
            raise AssertionError(f"Private IP address leaked into image env {key}={val!r}")
    return info


def verify_container(image: str, *, uid_gid: str = "1026:100") -> None:
    info = inspect_image_metadata(image)
    print(f"OK: image metadata verified (linux/amd64, USER={info['Config']['User']}, id={info['Id'][:19]})")

    # 1. Layer / filesystem secret & manifest audit.
    audit_res = _run_docker(
        [
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            uid_gid,
            "-e",
            f"VERIFY_EXPECTED_SERVICES={','.join(EXPECTED_SERVICES)}",
            "--entrypoint",
            "python",
            image,
            "-c",
            LAYER_AUDIT_SCRIPT,
        ]
    )
    audit_data = json.loads(audit_res.stdout.strip().splitlines()[-1])
    print(f"OK: image layer/filesystem audit clean ({len(audit_data['services'])} services, 0 leaks)")

    # 2. Media tools + pymediainfo/libmediainfo0v5 + tzdata under non-root --user 1026:100.
    tools_res = _run_docker(
        [
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            uid_gid,
            "-e",
            "HOME=/tmp",
            "-e",
            "TZ=Australia/Melbourne",
            "--entrypoint",
            "python",
            image,
            "-c",
            TOOLS_CHECK_SCRIPT,
        ]
    )
    tools_data = json.loads(tools_res.stdout.strip().splitlines()[-1])
    print(f"OK: all media tools and bindings verified under --user {uid_gid}: {sorted(tools_data)}")

    # 3. Live container smoke test under --user 1026:100 + --read-only rootfs.
    tmp_root = Path(tempfile.mkdtemp(prefix="downstream-container-smoke-"))
    cid = ""
    try:
        cfg_dir = tmp_root / "config"
        data_dir = tmp_root / "data"
        dl_dir = tmp_root / "downloads"
        for d in (cfg_dir, data_dir, dl_dir):
            d.mkdir(parents=True)
            os.chmod(d, 0o777)  # nosec B103 - ephemeral CI mount dirs accessed by arbitrary non-root UID 1026:100

        dl_secret = secrets.token_urlsafe(24)
        v1_api_key = secrets.token_urlsafe(24)
        ui_password = secrets.token_urlsafe(16)
        cfg_file = cfg_dir / "downstream.yaml"
        cfg_file.write_text(f"serve:\n  api_secret: {dl_secret}\n", encoding="utf-8")
        os.chmod(cfg_file, 0o644)

        # Seed web auth (password + X-Api-Key hash) as non-root UID:GID inside the container to verify non-root writes.
        seed_script = (
            "import hashlib, os, secrets; "
            "from datetime import datetime, timezone; "
            "import downstream.web.web as w; "
            "cfg = w.read_config(); "
            "cfg['auth'] = {"
            "  'password': w.hash_password(os.environ['SMOKE_PW']), "
            "  'secret': secrets.token_hex(32), "
            "  'api_key': hashlib.sha256(os.environ['SMOKE_V1_KEY'].encode()).hexdigest(), "
            "  'changed': datetime.now(timezone.utc).isoformat(), "
            "}; "
            "w.write_config(cfg)"
        )
        _run_docker(
            [
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                uid_gid,
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid",  # nosec B108 - Docker container tmpfs mount point, not host temp file
                "-e",
                "HOME=/data",
                "-e",
                "DOWNSTREAM_CONFIG_DIR=/config",
                "-e",
                "DOWNSTREAM_DATA_DIR=/data",
                "-e",
                "DOWNSTREAM_DATA=/data",
                "-e",
                "DOWNSTREAM_DOWNLOADS=/downloads",
                "-e",
                "DOWNLOADS=/downloads",
                "-e",
                f"SMOKE_PW={ui_password}",
                "-e",
                f"SMOKE_V1_KEY={v1_api_key}",
                "-v",
                f"{cfg_dir}:/config",
                "-v",
                f"{data_dir}:/data",
                "-v",
                f"{dl_dir}:/downloads",
                "--entrypoint",
                "python",
                image,
                "-c",
                seed_script,
            ]
        )

        port = _find_free_port()
        # Omit --rm on detached run so startup crash logs stay inspectable before finally: docker rm -f.
        start_res = _run_docker(
            [
                "run",
                "-d",
                "--user",
                uid_gid,
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid",  # nosec B108 - Docker container tmpfs mount point, not host temp file
                "-p",
                f"127.0.0.1:{port}:8788",
                "-e",
                "HOME=/data",
                "-e",
                "TZ=Australia/Melbourne",
                "-e",
                "DOWNSTREAM_CONFIG_DIR=/config",
                "-e",
                "DOWNSTREAM_DATA_DIR=/data",
                "-e",
                "DOWNSTREAM_DATA=/data",
                "-e",
                "DOWNSTREAM_DOWNLOADS=/downloads",
                "-e",
                "DOWNLOADS=/downloads",
                "-v",
                f"{cfg_dir}:/config",
                "-v",
                f"{data_dir}:/data",
                "-v",
                f"{dl_dir}:/downloads",
                image,
            ]
        )
        cid = start_res.stdout.strip()
        assert cid, "docker run -d returned empty container id"

        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30.0
        ready = False
        last_status = 0
        while time.monotonic() < deadline:
            running = _run_docker(["inspect", "--format", "{{.State.Running}}", cid], check=False)
            if running.returncode != 0 or running.stdout.strip() != "true":
                logs = _run_docker(["logs", cid], check=False)
                raise RuntimeError(f"Container exited early:\n{logs.stdout}\n{logs.stderr}")
            try:
                status, _ = _http_get(f"{base_url}/health", timeout=2.0)
                last_status = status
                if status == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.3)
        if not ready:
            logs = _run_docker(["logs", cid], check=False)
            raise RuntimeError(f"Timed out waiting for /health (last={last_status}):\n{logs.stdout}\n{logs.stderr}")

        # Verify Web GUI serves cleanly through the Vite production build.
        code, body = _http_get(f"{base_url}/")
        assert code == 200 and b"DownStream" in body, f"Unexpected GET /: HTTP {code}"
        html_text = body.decode("utf-8")
        script_match = re.search(r'<script\b[^>]*\bsrc="(/assets/[^"]+\.js)"', html_text)
        assert script_match is not None, f"Missing Vite entry script in GET /: {html_text[:400]!r}"
        style_match = re.search(r'<link\b[^>]*rel="stylesheet"[^>]*\bhref="(/assets/[^"]+\.css)"', html_text)
        assert style_match is not None, f"Missing Vite entry stylesheet in GET /: {html_text[:400]!r}"
        code, js_body = _http_get(f"{base_url}{script_match.group(1)}")
        assert code == 200 and len(js_body) > 500, f"Unexpected GET {script_match.group(1)}: HTTP {code}"
        code, css_body = _http_get(f"{base_url}{style_match.group(1)}")
        assert code == 200 and len(css_body) > 100, f"Unexpected GET {style_match.group(1)}: HTTP {code}"
        code, _ = _http_get(f"{base_url}/assets/stale-nonexistent.js")
        assert code == 404, f"Expected 404 for stale asset, got HTTP {code}"

        # Verify external Downloader REST API auth enforcement (401 without/wrong key, 200 with valid key).
        code, _ = _http_get(f"{base_url}/api/health")
        assert code == 401, f"Expected 401 on /api/health without key, got {code}"
        code, _ = _http_get(f"{base_url}/api/health", headers={"X-Secret-Key": "wrong-key"})
        assert code == 401, f"Expected 401 on /api/health with wrong key, got {code}"
        code, health_raw = _http_get(f"{base_url}/api/health", headers={"X-Secret-Key": dl_secret})
        assert code == 200 and json.loads(health_raw).get("status") == "ok", f"Unexpected /api/health: {code}"

        # Verify exact 14 built-in adapters returned by /api/services.
        code, svcs_raw = _http_get(f"{base_url}/api/services", headers={"X-Secret-Key": dl_secret})
        assert code == 200, f"Unexpected /api/services: HTTP {code}"
        tags = sorted(s["tag"] for s in json.loads(svcs_raw).get("services", []) if s.get("tag") != "EXAMPLE")
        assert tags == sorted(EXPECTED_SERVICES), f"Expected {sorted(EXPECTED_SERVICES)}, got {tags}"

        # Verify external /api/v1/status enforces X-Api-Key (401 without/wrong/cross-family key, 200 with valid key).
        code, _ = _http_get(f"{base_url}/api/v1/status")
        assert code == 401, f"Expected 401 on /api/v1/status without key, got {code}"
        code, _ = _http_get(f"{base_url}/api/v1/status", headers={"X-Api-Key": "wrong-v1-key"})
        assert code == 401, f"Expected 401 on /api/v1/status with wrong key, got {code}"
        code, _ = _http_get(f"{base_url}/api/v1/status", headers={"X-Secret-Key": dl_secret})
        assert code == 401, f"Expected 401 on /api/v1/status with downloader key, got {code}"
        code, v1_raw = _http_get(f"{base_url}/api/v1/status", headers={"X-Api-Key": v1_api_key})
        assert code == 200 and isinstance(json.loads(v1_raw), dict), f"Unexpected /api/v1/status: HTTP {code}"

        # Verify single aiohttp server process, zero serve subprocesses, site-packages adapter paths, and /data writes.
        exec_res = _run_docker(["exec", "--user", uid_gid, cid, "python", "-c", PROC_AND_PATHS_SCRIPT])
        proc_data = json.loads(exec_res.stdout.strip().splitlines()[-1])
        assert proc_data["service_count"] == len(EXPECTED_SERVICES)

        # Verify zero Python tracebacks in container logs.
        logs_res = _run_docker(["logs", cid], check=False)
        combined_logs = logs_res.stdout + "\n" + logs_res.stderr
        assert "Traceback (most recent call last)" not in combined_logs, (
            f"Python traceback found in container logs:\n{combined_logs[-2000:]}"
        )

        print(
            f"OK: live container smoke test passed under --user {uid_gid} --read-only "
            f"(14 services, single server process, external API auth verified, 0 tracebacks)"
        )
    finally:
        if cid:
            _run_docker(["rm", "-f", cid], check=False)
        shutil.rmtree(tmp_root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="Built Docker image tag or ID to verify")
    parser.add_argument("--user", default="1026:100", help="Non-root UID:GID for runtime test (default: 1026:100)")
    args = parser.parse_args()
    verify_container(args.image, uid_gid=args.user)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
