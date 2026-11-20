"""Reusable headless Chrome Playwright helper proving real GUI edits persist across reload."""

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

from downstream.app import create_app
from downstream.settings import RuntimeSettings

GUI_TEST_TOKEN = "gui-persist-test-token-012345"
GUI_TEST_ARR_KEY = "gui-persist-arr-key-67890"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def assert_gui_edit_persists(
    tmp_path: Path,
    *,
    field_path: str,
    new_value: str,
    expected_yaml_substring: str,
) -> None:
    """Launch FastAPI + headless Chrome, edit `field_path` in GUI, reload, and verify `config.yaml`."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not installed")

    data_dir = tmp_path / "gui_data"
    cfg_dir = tmp_path / "gui_config"
    data_dir.mkdir(exist_ok=True)
    cfg_dir.mkdir(exist_ok=True)
    cfg_file = cfg_dir / "config.yaml"
    if not cfg_file.exists():
        cfg_file.write_text("# preserve comment\ntag: NOGRP\n", encoding="utf-8")

    port = _free_port()
    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": GUI_TEST_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": GUI_TEST_ARR_KEY,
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

        script = tmp_path / "gui_edit_check.mjs"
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
  await page.goto('http://127.0.0.1:{port}', {{ waitUntil: 'networkidle' }});
  await page.fill('#api-token-input', {json.dumps(GUI_TEST_TOKEN)});
  await page.click('#auth-submit');
  const selector = {json.dumps(f'[data-field-path="{field_path}"]')};
  await page.waitForSelector(selector);
  const tag = await page.$eval(selector, (el) => el.tagName.toLowerCase());
  const inputType = await page.$eval(selector, (el) => el.type || '');
  if (inputType === 'checkbox') {{
    const want = {json.dumps(new_value)} === 'true';
    if (want) await page.check(selector); else await page.uncheck(selector);
  }} else if (tag === 'select') {{
    await page.selectOption(selector, {json.dumps(new_value)});
  }} else {{
    await page.fill(selector, {json.dumps(new_value)});
  }}
  await page.click('#save-config-btn');
  await page.waitForFunction(() => document.querySelector('#status-banner')?.textContent?.includes('Saved'));
  await page.reload({{ waitUntil: 'networkidle' }});
  await page.waitForSelector(selector);
  const got = inputType === 'checkbox'
    ? String(await page.isChecked(selector))
    : await page.inputValue(selector);
  if (got !== {json.dumps(new_value)}) {{
    throw new Error(`Expected ${{JSON.stringify({json.dumps(new_value)})}} after reload, got ${{got}}`);
  }}
  console.log(JSON.stringify({{ ok: true, got }}));
}} finally {{
  await browser.close();
}}
""",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node_bin, str(script)], capture_output=True, text=True, check=False, timeout=60
        )
        assert proc.returncode == 0, f"GUI edit test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        if out.get("skipped"):
            pytest.skip(out["skipped"])
        assert out["ok"] is True

        raw_yaml = cfg_file.read_text(encoding="utf-8")
        assert "# preserve comment" in raw_yaml
        assert expected_yaml_substring in raw_yaml
    finally:
        server.should_exit = True
        thread.join(timeout=5)
