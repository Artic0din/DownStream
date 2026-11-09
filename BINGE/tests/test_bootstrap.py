"""Tests for the supported BINGE private session import flow."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections import deque
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from BINGE import bootstrap  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int, payload: object = None) -> None:
        self.status_code = status_code
        self.payload = payload

    def json(self) -> object:
        return self.payload


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.responses: deque[FakeResponse] = deque()

    def add(self, *responses: FakeResponse) -> None:
        self.responses.extend(responses)

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.popleft()


def prompted(values: dict[str, str]):
    def prompt(message: str) -> str:
        for key, value in values.items():
            if key in message:
                return value
        raise AssertionError(f"unexpected prompt: {message}")

    return prompt


def run_import(
    tmp_path: Path,
    session: FakeSession,
    *argv: str,
    answers: dict[str, str] | None = None,
) -> int:
    return bootstrap.main(
        [*argv],
        session=session,
        prompt=prompted(answers or {}),
    )


def test_import_writes_private_session_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "binge-session.json"

    result = run_import(
        tmp_path,
        session,
        "--output",
        str(target),
        answers={"Bearer": "captured-token", "device": "captured-device"},
    )

    assert result == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    state = json.loads(target.read_text(encoding="utf-8"))
    assert state == {"device_id": "captured-device", "profile": None, "token": "renewed-token"}
    output = capsys.readouterr().out
    assert "captured-token" not in output
    assert "renewed-token" not in output
    assert "captured-device" not in output


def test_import_validates_against_the_refresh_endpoint(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))

    run_import(
        tmp_path,
        session,
        "--output",
        str(tmp_path / "session.json"),
        answers={"Bearer": "captured-token", "device": "captured-device"},
    )

    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url == bootstrap.REFRESH_ENDPOINT
    headers = kwargs["headers"]
    assert headers["Authorization"] == "Bearer captured-token"
    assert headers["X-BRAND"] == "binge"
    assert kwargs["json"] == {"DeviceId": "captured-device"}


def test_import_strips_a_pasted_bearer_prefix(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))

    run_import(
        tmp_path,
        session,
        "--output",
        str(tmp_path / "session.json"),
        answers={"Bearer": "Bearer captured-token", "device": "captured-device"},
    )

    headers = session.calls[0][2]["headers"]
    assert headers["Authorization"] == "Bearer captured-token"


def test_import_rejects_a_denied_token_without_writing(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(401, {}))
    target = tmp_path / "session.json"

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(target),
            answers={"Bearer": "stale-token", "device": "captured-device"},
        )

    assert not target.exists()


def test_import_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(target),
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )

    assert json.loads(target.read_text(encoding="utf-8")) == {"token": "existing"}


def test_import_overwrites_with_force_and_keeps_private_mode(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.write_text('{"token": "existing"}', encoding="utf-8")
    os.chmod(target, 0o644)

    result = run_import(
        tmp_path,
        session,
        "--output",
        str(target),
        "--force",
        answers={"Bearer": "captured-token", "device": "captured-device"},
    )

    assert result == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert json.loads(target.read_text(encoding="utf-8"))["token"] == "renewed-token"


def test_import_refuses_a_path_inside_the_repository(tmp_path: Path) -> None:
    session = FakeSession()
    inside = REPOSITORY_ROOT / "binge-session.json"

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(inside),
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )

    assert not inside.exists()
    assert not session.calls


def test_import_refuses_an_unwritable_existing_symlink(tmp_path: Path) -> None:
    session = FakeSession()
    session.add(FakeResponse(200, {"AuthToken": {"Token": "renewed-token"}}))
    target = tmp_path / "session.json"
    target.symlink_to(tmp_path / "elsewhere.json")

    with pytest.raises(SystemExit):
        run_import(
            tmp_path,
            session,
            "--output",
            str(target),
            "--force",
            answers={"Bearer": "captured-token", "device": "captured-device"},
        )
