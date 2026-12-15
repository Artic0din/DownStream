"""Completion reporting survives the worker boundary and is scoped by the server."""

import asyncio
import hashlib
import json
from pathlib import Path

import click
import pytest

from downstream.downloader.core.api import download_manager as dm
from downstream.downloader.core.api import download_worker
from downstream.downloader.core.api.job_channel import WorkerResult
from downstream.downloader.core.config import config

PRESENT = [
    {
        "service": "EXAMPLE",
        "title_id": "example-1",
        "reason": "already_present",
        "variants": [{"quality": 720, "range": "SDR", "codec": "H.264"}],
    }
]


@pytest.mark.parametrize("fails", [False, True], ids=["success", "later-failure"])
def test_worker_takes_the_payload_scope_and_reports_already_present(monkeypatch, tmp_path, fails):
    seen = {}

    def perform(*args, **kwargs):
        seen.update(kwargs)
        kwargs["progress_callback"]({"already_present": PRESENT})
        if fails:
            raise RuntimeError("later title failed")
        return []

    monkeypatch.setattr(download_worker, "perform_download", perform)
    monkeypatch.setattr(download_worker, "relay_prompts", lambda *a, **kw: None)
    payload = tmp_path / "payload.json"
    progress = tmp_path / "progress.json"
    scope = "api-" + "a" * 64
    payload.write_text(
        json.dumps(
            {
                "job_id": "test",
                "service": "EXAMPLE",
                "title_id": "example-1",
                "archive_scope": scope,
                "parameters": {"archive_scope": "cli"},
            }
        )
    )
    assert download_worker.main(["worker", str(payload), str(tmp_path / "result.json"), str(progress)]) == int(fails)
    assert seen["archive_scope"] == scope
    assert json.loads(progress.read_text())["already_present"] == PRESENT


def test_manager_uses_owner_scope_and_keeps_already_present_in_history(monkeypatch, tmp_path):
    payloads = []

    class FakeWorker:
        returncode = 0

        async def wait(self, timeout):
            return True

        def read_progress(self):
            return {"already_present": PRESENT}

        def output(self):
            return "", ""

        async def result(self):
            return WorkerResult(status="success")

        async def close(self):
            pass

    async def spawn(payload):
        payloads.append(payload)
        return FakeWorker()

    monkeypatch.setattr(dm.WorkerProcess, "spawn", spawn)
    history = tmp_path / "api_history.jsonl"
    monkeypatch.setattr(dm, "history_path", lambda: history)
    manager = dm.DownloadQueueManager()
    job = manager.create_job("EXAMPLE", "example-1", owner_key="test-owner", archive_scope="cli")
    assert asyncio.run(manager.run_download_async(job)) == []
    assert [p.archive_scope for p in payloads] == ["api-" + hashlib.sha256(b"test-owner").hexdigest()]
    assert job.to_dict()["already_present"] == PRESENT
    assert job.skipped_titles == []
    job.status = dm.JobStatus.COMPLETED
    dm.record_job_history(job)
    assert json.loads(history.read_text())["already_present"] == PRESENT


def test_ownerless_job_has_no_archive_scope(monkeypatch):
    payloads = []

    async def spawn(payload):
        payloads.append(payload)
        raise RuntimeError("stop")

    monkeypatch.setattr(dm.WorkerProcess, "spawn", spawn)
    manager = dm.DownloadQueueManager()
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(manager.run_download_async(manager.create_job("EXAMPLE", "example-1")))
    assert payloads[0].archive_scope == "api-unowned"


def test_request_cannot_choose_archive_scope_or_credential_namespace(monkeypatch, tmp_path):
    import downstream.downloader.commands.dl as dl_module
    from downstream.downloader.core.api import service_launch
    from downstream.downloader.core.services import Services

    seen = {}

    class Captured(Exception):
        pass

    class FakeDl:
        cli = dl_module.dl.cli

        def __init__(self, ctx, **kwargs):
            pass

        def result(self, **kwargs):
            seen.update(scope=self.archive_scope, cache=self.archive_cache)
            raise Captured

    class FakeService:
        cli = click.Command("svc", callback=lambda title: object())

    monkeypatch.setattr(dl_module, "dl", FakeDl)
    monkeypatch.setattr(Services, "get_path", staticmethod(lambda s: tmp_path))
    monkeypatch.setattr(Services, "load", staticmethod(lambda s: FakeService))
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a: None)
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(config, "credentials", {})
    scope = "api-" + "c" * 64
    with pytest.raises(Captured):
        dm.perform_download(
            "test",
            "EXAMPLE",
            "example-1",
            {"archive_scope": "cli", "archive_cache": "/not-allowed", "credential": "test-user:test-password"},
            archive_scope=scope,
        )
    assert seen == {"scope": scope, "cache": tmp_path / "cache"}
    assert Path(config.directories.cache) != tmp_path / "cache"


@pytest.mark.parametrize("with_progress_file", [True, False], ids=["with-progress-file", "result-only"])
def test_worker_carries_skipped_files_and_already_present_in_worker_result(monkeypatch, tmp_path, with_progress_file):
    skipped = [str(tmp_path / "Example.S01E01.mkv")]

    def perform(*args, **kwargs):
        kwargs["progress_callback"]({"skipped_files": skipped, "already_present": PRESENT})
        return []

    monkeypatch.setattr(download_worker, "perform_download", perform)
    monkeypatch.setattr(download_worker, "relay_prompts", lambda *a, **kw: None)
    payload = tmp_path / "payload.json"
    result_path = tmp_path / "result.json"
    progress_path = tmp_path / "progress.json"
    payload.write_text(json.dumps({"job_id": "test", "service": "EXAMPLE", "title_id": "example-1"}))
    argv = ["worker", str(payload), str(result_path)]
    if with_progress_file:
        argv.append(str(progress_path))
    assert download_worker.main(argv) == 0
    saved_result = json.loads(result_path.read_text())
    assert saved_result["status"] == "success"
    assert saved_result["output_files"] == []
    assert saved_result["skipped_files"] == skipped
    assert saved_result["already_present"] == PRESENT
    if with_progress_file:
        saved_progress = json.loads(progress_path.read_text())
        assert saved_progress["skipped_files"] == skipped
        assert saved_progress["already_present"] == PRESENT


def test_manager_keeps_skipped_files_from_worker_result_and_history(monkeypatch, tmp_path):
    skipped = [str(tmp_path / "Example.S01E01.mkv")]

    class FakeWorker:
        returncode = 0

        async def wait(self, timeout):
            return True

        def read_progress(self):
            return None

        def output(self):
            return "", ""

        async def result(self):
            return WorkerResult(status="success", output_files=[], skipped_files=skipped, already_present=PRESENT)

        async def close(self):
            pass

    async def spawn(payload):
        return FakeWorker()

    monkeypatch.setattr(dm.WorkerProcess, "spawn", spawn)
    history = tmp_path / "api_history.jsonl"
    monkeypatch.setattr(dm, "history_path", lambda: history)
    manager = dm.DownloadQueueManager()
    job = manager.create_job("EXAMPLE", "example-1", owner_key="test-owner")
    assert asyncio.run(manager.run_download_async(job)) == []
    assert "skipped_files" not in job.to_dict()
    assert job.to_dict(include_full_details=True)["skipped_files"] == skipped
    assert job.to_dict()["already_present"] == PRESENT
    job.status = dm.JobStatus.COMPLETED
    dm.record_job_history(job)
    saved = json.loads(history.read_text())
    assert saved["skipped_files"] == skipped
    assert saved["already_present"] == PRESENT


def test_worker_result_keeps_skip_metadata_when_progress_file_write_fails(monkeypatch, tmp_path):
    from downstream.downloader.core.api import job_channel

    skipped = [str(tmp_path / "Example.S01E01.mkv")]

    def perform(*args, **kwargs):
        kwargs["progress_callback"]({"skipped_files": skipped, "already_present": PRESENT})
        return []

    real_write_json = job_channel.write_json
    progress_path = tmp_path / "progress.json"

    def flaky_write_json(path: Path, payload: dict):
        if path == progress_path:
            raise OSError("progress disk full")
        real_write_json(path, payload)

    monkeypatch.setattr(job_channel, "write_json", flaky_write_json)
    monkeypatch.setattr(download_worker, "perform_download", perform)
    monkeypatch.setattr(download_worker, "relay_prompts", lambda *a, **kw: None)
    payload = tmp_path / "payload.json"
    result_path = tmp_path / "result.json"
    payload.write_text(json.dumps({"job_id": "test", "service": "EXAMPLE", "title_id": "example-1"}))

    assert download_worker.main(["worker", str(payload), str(result_path), str(progress_path)]) == 0
    saved_result = json.loads(result_path.read_text())
    assert saved_result["status"] == "success"
    assert saved_result["skipped_files"] == skipped
    assert saved_result["already_present"] == PRESENT


def test_failed_worker_preserves_skip_metadata_when_progress_file_write_fails(monkeypatch, tmp_path):
    from downstream.downloader.core.api import job_channel

    skipped = [str(tmp_path / "Example.S01E01.mkv")]
    skipped_titles = [{"title": "Example S01E02", "reason": "missing en"}]

    def perform(*args, **kwargs):
        kwargs["progress_callback"](
            {"skipped_files": skipped, "already_present": PRESENT, "skipped_titles": skipped_titles}
        )
        raise RuntimeError("later title failed")

    real_write_json = job_channel.write_json
    progress_path = tmp_path / "progress.json"

    def flaky_write_json(path: Path, payload: dict):
        if path == progress_path:
            raise OSError("progress disk full")
        real_write_json(path, payload)

    monkeypatch.setattr(job_channel, "write_json", flaky_write_json)
    monkeypatch.setattr(download_worker, "perform_download", perform)
    monkeypatch.setattr(download_worker, "relay_prompts", lambda *a, **kw: None)
    payload = tmp_path / "payload.json"
    result_path = tmp_path / "result.json"
    payload.write_text(json.dumps({"job_id": "test", "service": "EXAMPLE", "title_id": "example-1"}))

    assert download_worker.main(["worker", str(payload), str(result_path), str(progress_path)]) == 1
    saved_result = json.loads(result_path.read_text())
    assert saved_result["status"] == "error"
    assert saved_result["skipped_files"] == skipped
    assert saved_result["already_present"] == PRESENT
    assert saved_result["skipped_titles"] == skipped_titles

    class FakeFailingWorker:
        returncode = 1

        async def wait(self, timeout):
            return True

        def read_progress(self):
            return None

        def output(self):
            return "", ""

        async def result(self):
            return WorkerResult(
                status="error",
                skipped_files=skipped,
                already_present=PRESENT,
                skipped_titles=skipped_titles,
                message="later title failed",
            )

        async def close(self):
            pass

    async def spawn(_payload):
        return FakeFailingWorker()

    monkeypatch.setattr(dm.WorkerProcess, "spawn", spawn)
    manager = dm.DownloadQueueManager()
    job = manager.create_job("EXAMPLE", "example-1", owner_key="test-owner")
    with pytest.raises(Exception, match="later title failed"):
        asyncio.run(manager.run_download_async(job))
    assert job.skipped_files == skipped
    assert job.already_present == PRESENT
    assert job.skipped_titles == skipped_titles
