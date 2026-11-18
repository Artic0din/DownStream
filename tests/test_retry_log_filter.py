"""One process-wide filter keeps every provider's signed query out of urllib3's retry logs."""

import logging
from collections.abc import Callable
from pathlib import Path

import pytest

import retry_log_filter  # noqa: F401  # importing installs the filter under test

FILTER_NAME = "retry-log-query"
SIGNED_MANIFEST = "https://cdn.example.test/vod/stream.mpd?sig=fake-signature&Expires=1&Key-Pair-Id=fake-key"
SERVICE_ENTRY_POINTS = sorted(Path(__file__).resolve().parents[1].glob("*/__init__.py"))


def test_refused_manifest_request_logs_the_path_and_no_query(retry_log_messages: Callable[..., list[str]]) -> None:
    messages = retry_log_messages(FILTER_NAME, "GET", SIGNED_MANIFEST)

    assert any("/vod/stream.mpd" in message for message in messages)
    assert not any("?" in message or "fake-signature" in message or "fake-key" in message for message in messages)


def test_query_with_parentheses_and_apostrophes_leaves_no_suffix(retry_log_messages: Callable[..., list[str]]) -> None:
    url = "https://cdn.example.test/vod/stream.mpd?option=(hd)&note=it's&sig=fake-signature"

    messages = retry_log_messages(FILTER_NAME, "GET", url)

    assert any(message.endswith("/vod/stream.mpd") for message in messages if "Retrying" in message)
    assert not any("(hd)" in message or "fake-signature" in message or "it's" in message for message in messages)


def test_filter_is_installed_once_on_each_transport_logger() -> None:
    for logger_name in ("urllib3.connectionpool", "urllib3.util.retry"):
        installed = [item for item in logging.getLogger(logger_name).filters if item.name == FILTER_NAME]
        assert len(installed) == 1


@pytest.mark.parametrize("entry_point", SERVICE_ENTRY_POINTS, ids=lambda path: path.parent.name)
def test_every_service_loads_the_filter(entry_point: Path) -> None:
    assert "import retry_log_filter" in entry_point.read_text(encoding="utf-8")
