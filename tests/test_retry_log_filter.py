"""One process-wide filter keeps every provider's signed query out of urllib3's retry logs."""

import importlib
import importlib.util
import logging
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

import retry_log_filter  # noqa: F401  # importing installs the filter under test

FILTER_NAME = "retry-log-query"
SIGNED_MANIFEST = "https://cdn.example.test/vod/stream.mpd?sig=fake-signature&Expires=1&Key-Pair-Id=fake-key"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SERVICE_ENTRY_POINTS = sorted(REPOSITORY_ROOT.glob("*/__init__.py"))


def test_refused_manifest_request_logs_the_path_and_no_query(retry_log_messages: Callable[..., list[str]]) -> None:
    messages = retry_log_messages(FILTER_NAME, "GET", SIGNED_MANIFEST)

    assert any("/vod/stream.mpd" in message for message in messages)
    assert not any("?" in message or "fake-signature" in message or "fake-key" in message for message in messages)


def test_query_with_parentheses_and_apostrophes_leaves_no_suffix(retry_log_messages: Callable[..., list[str]]) -> None:
    url = "https://cdn.example.test/vod/stream.mpd?option=(hd)&note=it's&sig=fake-signature"

    messages = retry_log_messages(FILTER_NAME, "GET", url)

    assert any(message.endswith("/vod/stream.mpd") for message in messages if "Retrying" in message)
    assert not any("(hd)" in message or "fake-signature" in message or "it's" in message for message in messages)


def test_only_the_shared_filter_is_installed_on_each_transport_logger() -> None:
    # #480: four services kept a filter of their own beside this one, and PMTP added another on every reload.
    for entry_point in SERVICE_ENTRY_POINTS:
        importlib.import_module(entry_point.parent.name)
    # A second import of one service, as the server's reload_services does after a repository refresh.
    source = REPOSITORY_ROOT / "PMTP" / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "pmtp_reloaded", source, submodule_search_locations=[str(source.parent)]
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["pmtp_reloaded"] = module
    try:
        spec.loader.exec_module(module)
    finally:
        for name in [name for name in sys.modules if name.startswith("pmtp_reloaded")]:
            del sys.modules[name]

    for logger_name in ("urllib3.connectionpool", "urllib3.util.retry"):
        assert [item.name for item in logging.getLogger(logger_name).filters] == [FILTER_NAME]


@pytest.mark.parametrize("entry_point", SERVICE_ENTRY_POINTS, ids=lambda path: path.parent.name)
def test_every_service_loads_the_filter(entry_point: Path) -> None:
    assert "import retry_log_filter" in entry_point.read_text(encoding="utf-8")
