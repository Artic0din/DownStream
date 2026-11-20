"""Fixture & real-browser UI tests for Phase 12 (#13): API-backed schema-driven Web UI."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.settings import RuntimeSettings

APP_TOKEN = "webui-test-bearer-token-012345"
ARR_KEY = "webui-test-arr-key-67890"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_web_ui_serves_accessible_shell_and_static_assets(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    data_dir.mkdir()
    cfg_dir.mkdir()
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(cfg_dir),
        }
    )
    client = TestClient(create_app(settings))

    root = client.get("/")
    assert root.status_code == 200
    assert "text/html" in root.headers["content-type"]
    html = root.text
    assert 'lang="en"' in html
    assert 'role="tablist"' in html
    assert 'role="alert"' in html
    assert 'aria-live="polite"' in html
    assert "/static/app.js" in html
    assert "/static/app.css" in html
    assert APP_TOKEN not in html

    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "/api/v1/config/schema" in js.text
    assert "/api/v1/secrets" in js.text

    css = client.get("/static/app.css")
    assert css.status_code == 200
    assert ":focus-visible" in css.text


def test_real_browser_gui_edit_persists_handles_conflict_and_hides_secrets(tmp_path: Path) -> None:
    """Exercise the actual rendered Web UI against a live FastAPI server using Playwright."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not installed")

    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    data_dir.mkdir()
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "config.yaml"
    cfg_file.write_text("# user comment must survive GUI edits\ndownloads:\n  workers: 8\n", encoding="utf-8")

    port = _free_port()
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(cfg_dir),
            "DOWNSTREAM_PORT": str(port),
        }
    )
    app = create_app(settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started

        script = tmp_path / "check_ui.mjs"
        script.write_text(
            f"""
import {{ createRequire }} from 'node:module';
import fs from 'node:fs';
const require = createRequire(import.meta.url);
let chromium;
try {{
  ({{ chromium }} = require('playwright'));
}} catch {{
  try {{
    ({{ chromium }} = require('/opt/homebrew/lib/node_modules/playwright'));
  }} catch {{
    console.log(JSON.stringify({{ skipped: 'playwright module not found' }}));
    process.exit(0);
  }}
}}

const baseUrl = 'http://127.0.0.1:{port}';
const cfgPath = {json.dumps(str(cfg_file))};
const token = {json.dumps(APP_TOKEN)};
let browser;
try {{
  browser = await chromium.launch({{ headless: true }});
}} catch {{
  const chromeApp = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  if (fs.existsSync(chromeApp)) {{
    browser = await chromium.launch({{ headless: true, executablePath: chromeApp }});
  }} else {{
    console.log(JSON.stringify({{ skipped: 'no chromium binary installed' }}));
    process.exit(0);
  }}
}}
const page = await browser.newPage();
try {{
  await page.goto(baseUrl, {{ waitUntil: 'networkidle' }});
  await page.fill('#api-token-input', token);
  await page.click('#auth-submit');
  await page.waitForSelector('[data-field-path="downloads.workers"]');

  // Verify schema-rendered controls exist for earlier settings
  for (const path of [
    'tag',
    'downloads.workers',
    'scheduler.enabled',
    'directories.services',
    'drm.decryptor',
    'pipeline.segment_workers',
    'queue.max_concurrent_jobs',
    'adapter_reload.enabled',
  ]) {{
    const el = await page.$(`[data-field-path="${{path}}"]`);
    if (!el) throw new Error(`Missing schema control: ${{path}}`);
  }}

  // Edit downloads.workers in the real GUI and save
  await page.fill('[data-field-path="downloads.workers"]', '12');
  await page.click('#save-config-btn');
  await page.waitForFunction(() => document.querySelector('#status-banner')?.textContent?.includes('Saved'));

  // Reload page and confirm persisted value is displayed
  await page.reload({{ waitUntil: 'networkidle' }});
  await page.waitForSelector('[data-field-path="downloads.workers"]');
  const reloadedVal = await page.inputValue('[data-field-path="downloads.workers"]');
  if (reloadedVal !== '12') throw new Error(`Expected 12 after reload, got ${{reloadedVal}}`);

  // Hand-edit config.yaml externally and trigger 409 conflict without overwriting
  const currentText = fs.readFileSync(cfgPath, 'utf8');
  fs.writeFileSync(cfgPath, currentText.replace('workers: 12', 'workers: 15'), 'utf8');
  await page.fill('[data-field-path="downloads.workers"]', '20');
  await page.click('#save-config-btn');
  await page.waitForFunction(
    () => document.querySelector('#error-banner')?.textContent?.toLowerCase().includes('conflict')
  );

  // Switch to Secrets tab via keyboard/click and upload a write-only credential
  await page.click('#tab-secrets');
  await page.fill('#cred-name', 'test_svc_key');
  await page.fill('#cred-value', 'ultra-secret-gui-value-999');
  await page.click('#cred-submit');
  await page.waitForFunction(() => document.querySelector('#secrets-table')?.textContent?.includes('secret://credentials/test_svc_key'));
  const domText = await page.content();
  if (domText.includes('ultra-secret-gui-value-999')) {{
    throw new Error('Secret value leaked into DOM!');
  }}

  console.log(JSON.stringify({{ ok: true, reloadedVal }}));
}} finally {{
  await browser.close();
}}
""",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node_bin, str(script)], capture_output=True, text=True, check=False, timeout=60
        )
        assert proc.returncode == 0, f"Browser UI check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        if out.get("skipped"):
            pytest.skip(out["skipped"])
        assert out["ok"] is True

        # Verify hand-edit survived (workers: 15, NOT overwritten by 20) and comment survived!
        final_yaml = cfg_file.read_text(encoding="utf-8")
        assert "# user comment must survive GUI edits" in final_yaml
        assert "workers: 15" in final_yaml
        assert "workers: 20" not in final_yaml
    finally:
        server.should_exit = True
        thread.join(timeout=5)
