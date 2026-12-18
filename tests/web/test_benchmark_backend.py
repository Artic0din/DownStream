"""The probe follows isolated requests across the event loop and worker pool."""

import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from playwright.sync_api import sync_playwright

from tools.ci.benchmark_fixture import start_offline_server


def test_offline_server_work_is_measured_per_request(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        from pathlib import Path

        server, stop = start_offline_server(Path(folder), profile=True)
        try:
            with sync_playwright() as playwright:
                client = SimpleNamespace(request=playwright.request.new_context())
                server.log_in(client)

                def details(path):
                    response = client.request.get(server.url + "/api/" + path)
                    assert response.ok
                    row = json.loads(response.headers["x-benchmark"])
                    assert row["server_ms"] > 0 and row["cpu_ms"] > 0 and row["peak_rss_bytes"] > 0
                    assert row["input_blocks"] >= 0 and row["output_blocks"] >= 0
                    assert not row["upstream"]
                    return row

                first = details("movies")
                assert first["statements"] > 0
                assert first["queue_ms"] >= 0
                assert details("cdm")["engine"]["cdm.inventory"] == 1
                assert "cdm.inventory" not in details("movies")["engine"]
        finally:
            stop()
