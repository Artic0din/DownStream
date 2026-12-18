"""The probe follows isolated requests across the event loop and worker pool."""

import json
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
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
                    assert row["server_ms"] > 0 and row["cpu_ms"] > 0
                    if row["process_peak_rss_bytes"] is not None:
                        assert row["process_peak_rss_bytes"] > 0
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


def test_selected_reads_include_only_the_requested_warmups_and_samples():
    from tools.ci.benchmark_backend import collect

    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(
            status=200,
            body=lambda: b'{"movies":[{}],"radarr":true}',
            dispose=lambda: None,
            headers={"x-benchmark": json.dumps({"upstream": {}, "engine": {}, "process_peak_rss_bytes": 1050})},
        )

    cells = {}
    peak = collect(
        SimpleNamespace(get=get), SimpleNamespace(url="http://localhost"), {"movies": 1}, 2, cells, ["movies"]
    )
    assert calls == ["http://localhost/api/movies"] * 3
    assert list(cells) == ["warm/api/movies"]
    assert peak == 1050
    samples = cells["warm/api/movies"]["samples"]
    assert len(samples) == 2
    assert all("process_peak_rss_bytes" not in row and "peak_rss_bytes" not in row for row in samples)


@pytest.mark.parametrize("warmup", [True, False])
@pytest.mark.parametrize("failure, error", [("timeout", TimeoutError), ("http", ValueError), ("content", ValueError)])
def test_failed_api_read_is_retained_without_counting_warmup_or_leaking_details(warmup, failure, error):
    from tools.ci.benchmark_backend import collect

    replies = iter([failure] if warmup else ["ok", "ok", failure])
    disposed = []

    def get(url, **kwargs):
        reply = next(replies)
        if reply == "timeout":
            raise TimeoutError("private diagnostic text")
        return SimpleNamespace(
            status=503 if reply == "http" else 200,
            body=lambda: b'{"unread":0}' if reply == "content" else b'{"unread":1}',
            headers={"x-benchmark": json.dumps({"upstream": {}, "engine": {}, "process_peak_rss_bytes": 17})},
            dispose=lambda: disposed.append(reply),
        )

    cells = {}
    with pytest.raises(error):
        collect(SimpleNamespace(get=get), SimpleNamespace(url="http://localhost"), {"inbox": 2}, 2, cells, ["counts"])
    cell = cells["warm/api/counts"]
    if warmup:
        assert cell["samples"] == []
        assert cell["warmup_failure"] == {"outcome": error.__name__}
    else:
        good, failed = cell["samples"]
        assert good["outcome"] == "ok"
        assert failed == {"outcome": error.__name__}
    assert disposed == ([] if warmup else ["ok", "ok"]) + ([] if failure == "timeout" else [failure])


def test_unsupported_unix_counters_remain_unavailable(monkeypatch):
    from tools.ci import benchmark_backend, benchmark_frontend

    monkeypatch.setattr(benchmark_backend, "resource", None)
    monkeypatch.delattr(benchmark_frontend.os, "getloadavg", raising=False)
    assert benchmark_frontend.host_load() is None
    assert benchmark_backend.process_usage() is None


@pytest.mark.parametrize("names", [["movies", "movies"], ["movies", "unknown"], ["https://example.invalid"]])
def test_bad_selection_stops_before_api_setup(monkeypatch, tmp_path, names, capsys):
    from tools.ci import benchmark_frontend as runner

    output = tmp_path / "unused.json"
    monkeypatch.setattr(sys, "argv", ["benchmark", "--state", "api", "--only", *names, "--output", str(output)])
    monkeypatch.setattr(runner, "benchmark", lambda *args: pytest.fail("Started an invalid benchmark"))
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 2
    assert "Choose unique API reads" in capsys.readouterr().err
    assert not output.exists()
