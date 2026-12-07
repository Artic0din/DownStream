"""Unit tests for the shared BaseAdapter HTTP test seam in conftest.py."""

from __future__ import annotations

import pytest
import requests

from service_helpers import StubHTTPAdapter, make_response


def test_stub_http_adapter_serves_json_bytes_and_custom_responses_through_real_session() -> None:
    adapter = StubHTTPAdapter()
    adapter.add("GET", "https://api.example.test/items", {"items": [1, 2]})
    adapter.add("POST", "https://api.example.test/raw", b"raw-bytes")
    adapter.add(
        "GET",
        "https://api.example.test/redirect",
        make_response(b"", status_code=302, headers={"Location": "https://api.example.test/final"}),
    )
    adapter.add("GET", "https://api.example.test/final", {"ok": True})

    session = adapter.session()
    session.headers["X-Test"] = "1"

    first = session.get("https://api.example.test/items", timeout=5)
    assert first.json() == {"items": [1, 2]}
    assert adapter.calls[0].headers["X-Test"] == "1"
    assert adapter.calls[0].timeout == 5

    second = session.post("https://api.example.test/raw", data={"k": "v"})
    assert second.content == b"raw-bytes"
    assert adapter.calls[1].body == "k=v"

    # Real requests.Session follows redirects by default and stops when allow_redirects=False.
    redirected = session.get("https://api.example.test/redirect")
    assert redirected.json() == {"ok": True}
    assert redirected.url == "https://api.example.test/final"

    adapter.add(
        "GET",
        "https://api.example.test/no-follow",
        make_response(b"", status_code=302, headers={"Location": "https://api.example.test/final"}),
    )
    unfollowed = session.get("https://api.example.test/no-follow", allow_redirects=False)
    assert unfollowed.status_code == 302


def test_stub_http_adapter_streams_chunks_and_raises_exceptions() -> None:
    adapter = StubHTTPAdapter()
    adapter.add("GET", "https://api.example.test/stream", b"hello world")
    adapter.add("GET", "https://api.example.test/down", requests.ConnectionError("reset"))
    session = adapter.session()

    with session.get("https://api.example.test/stream", stream=True) as response:
        assert b"".join(response.iter_content(chunk_size=5)) == b"hello world"
    assert adapter.calls[0].stream is True

    with pytest.raises(requests.ConnectionError, match="reset"):
        session.get("https://api.example.test/down")


def test_stub_http_adapter_patch_http_adapter_intercepts_child_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = StubHTTPAdapter({("POST", "https://child.example.test/unlock"): {"ok": True}})
    adapter.patch_http_adapter(monkeypatch)

    child = requests.Session()
    child.trust_env = False
    response = child.post("https://child.example.test/unlock", allow_redirects=False, timeout=(2.0, 3.0))

    assert response.json() == {"ok": True}
    assert len(adapter.calls) == 1
    assert adapter.calls[0].timeout == (2.0, 3.0)


def test_make_response_derives_encoding_from_content_type_charset() -> None:
    response = make_response(b"caf\xe9", headers={"Content-Type": "text/plain; charset=iso-8859-1"})

    assert response.encoding == "iso-8859-1"
    assert response.text == "café"


def test_make_response_encodes_json_payload_with_declared_charset() -> None:
    response = make_response(
        {"ok": True, "label": "café"}, headers={"content-type": "application/json; charset=utf-16"}
    )

    assert response.encoding == "utf-16"
    assert response.json() == {"ok": True, "label": "café"}
