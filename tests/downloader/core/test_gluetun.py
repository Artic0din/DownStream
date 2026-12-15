"""Unit tests for Gluetun proxy lifecycle, FD cleanup, port matching, and instance registry."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from downstream.downloader.core.proxies import gluetun as gluetun_mod
from downstream.downloader.core.proxies.gluetun import Gluetun


def _make_gluetun(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Gluetun:
    monkeypatch.setattr(gluetun_mod.binaries, "Docker", "/usr/bin/docker")
    providers = kwargs.pop(
        "providers",
        {
            "nordvpn": {
                "vpn_type": "wireguard",
                "credentials": {"private_key": "test-private-key"},
                "server_countries": {"us": "United States"},
            }
        },
    )
    return Gluetun(providers=providers, verify_ip=False, **kwargs)


def test_create_container_closes_env_fd_exactly_once_on_validation_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When ValueError triggers inside `with os.fdopen(fd)`, fd must not be closed a second time."""
    provider = _make_gluetun(monkeypatch)
    monkeypatch.setattr(provider, "ensure_image_available", lambda image: True)

    env_path = str(tmp_path / "gluetun.env")
    fake_fd = os.open(env_path, os.O_CREAT | os.O_RDWR, 0o600)

    monkeypatch.setattr(gluetun_mod.tempfile, "mkstemp", lambda **_kw: (fake_fd, env_path))

    os_close_calls: list[int] = []
    real_os_close = os.close

    def tracking_close(fd: int) -> None:
        os_close_calls.append(fd)
        real_os_close(fd)

    monkeypatch.setattr(gluetun_mod.os, "close", tracking_close)

    bad_config = {
        "vpn_type": "wireguard",
        "credentials": {"private_key": "bad\nkey"},
    }
    try:
        with pytest.raises(ValueError, match="contains newline"):
            provider.create_container(
                container_name="downstream-gluetun-nordvpn-us",
                port=8888,
                provider_name="nordvpn",
                provider_config=bad_config,
                country="United States",
            )

        assert fake_fd not in os_close_calls, "os.close(fd) must not run after os.fdopen took ownership"
        assert not Path(env_path).exists(), "temporary env file must be deleted on error"
    finally:
        provider.cleanup()


def test_create_container_closes_fd_once_when_error_happens_before_fdopen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When an error occurs before os.fdopen takes ownership, os.close(fd) must run once."""
    provider = _make_gluetun(monkeypatch)
    monkeypatch.setattr(provider, "ensure_image_available", lambda image: True)

    env_path = str(tmp_path / "gluetun-before.env")
    fake_fd = os.open(env_path, os.O_CREAT | os.O_RDWR, 0o600)
    monkeypatch.setattr(gluetun_mod.tempfile, "mkstemp", lambda **_kw: (fake_fd, env_path))

    def fail_fdopen(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("fdopen failed")

    monkeypatch.setattr(gluetun_mod.os, "fdopen", fail_fdopen)

    os_close_calls: list[int] = []
    real_os_close = os.close

    def tracking_close(fd: int) -> None:
        os_close_calls.append(fd)
        real_os_close(fd)

    monkeypatch.setattr(gluetun_mod.os, "close", tracking_close)

    good_config = {
        "vpn_type": "wireguard",
        "credentials": {"private_key": "valid-key"},
    }
    try:
        with pytest.raises(OSError, match="fdopen failed"):
            provider.create_container(
                container_name="downstream-gluetun-nordvpn-us",
                port=8888,
                provider_name="nordvpn",
                provider_config=good_config,
                country="United States",
            )

        assert os_close_calls == [fake_fd]
        assert not Path(env_path).exists()
    finally:
        provider.cleanup()


@pytest.mark.parametrize(
    ("docker_ports_stdout", "port", "expected"),
    [
        ("0.0.0.0:8888->8888/tcp\n", 888, False),
        ("0.0.0.0:8888->8888/tcp\n", 8888, True),
        ("127.0.0.1:8888->8888/tcp\n", 888, False),
        ("127.0.0.1:8888->8888/tcp\n", 8888, True),
        ("[::]:8888->8888/tcp\n", 888, False),
        ("[::]:8888->8888/tcp\n", 8888, True),
        ("0.0.0.0:8880-8890->8880-8890/tcp\n", 8888, True),
        ("0.0.0.0:8880-8890->8880-8890/tcp\n", 888, False),
        ("8888/tcp\n", 8888, False),
    ],
)
def test_is_port_in_use_matches_exact_ports_not_substrings(
    monkeypatch: pytest.MonkeyPatch,
    docker_ports_stdout: str,
    port: int,
    expected: bool,
) -> None:
    provider = _make_gluetun(monkeypatch)

    class _FakeSocket:
        def __enter__(self) -> _FakeSocket:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def bind(self, _addr: Any) -> None:
            return None

    monkeypatch.setattr("socket.socket", lambda *_a, **_kw: _FakeSocket())
    monkeypatch.setattr(
        gluetun_mod.subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(["docker"], 0, stdout=docker_ports_stdout, stderr=""),
    )

    try:
        assert provider.is_port_in_use(port) is expected
    finally:
        provider.cleanup()


def test_cleanup_and_close_unregister_gluetun_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _make_gluetun(monkeypatch)
    monkeypatch.setattr(provider, "remove_container", lambda _name: None)
    monkeypatch.setattr(provider, "remove_stopped_container", lambda _name: False)
    monkeypatch.setattr(provider, "get_existing_container_info", lambda _name: None)
    monkeypatch.setattr(provider, "get_available_port", lambda: 8891)
    monkeypatch.setattr(provider, "create_container", lambda **_kw: None)
    monkeypatch.setattr(provider, "wait_for_container", lambda *_a, **_kw: True)

    # An idle provider with no containers is not retained in the global registry.
    assert provider not in gluetun_mod.gluetun_instances

    uri = provider.get_proxy("nordvpn:us")
    assert uri == "http://localhost:8891"
    assert provider in gluetun_mod.gluetun_instances

    provider.cleanup()
    assert provider not in gluetun_mod.gluetun_instances

    # Second instance closed via close() is also unregistered.
    provider2 = _make_gluetun(monkeypatch)
    monkeypatch.setattr(provider2, "remove_container", lambda _name: None)
    monkeypatch.setattr(provider2, "remove_stopped_container", lambda _name: False)
    monkeypatch.setattr(provider2, "get_existing_container_info", lambda _name: None)
    monkeypatch.setattr(provider2, "get_available_port", lambda: 8892)
    monkeypatch.setattr(provider2, "create_container", lambda **_kw: None)
    monkeypatch.setattr(provider2, "wait_for_container", lambda *_a, **_kw: True)
    provider2.get_proxy("nordvpn:us")
    assert provider2 in gluetun_mod.gluetun_instances

    provider2.close()
    assert provider2 not in gluetun_mod.gluetun_instances


def test_get_proxy_cleans_up_and_unregisters_on_start_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _make_gluetun(monkeypatch)
    removed: list[str] = []
    monkeypatch.setattr(provider, "remove_container", lambda name: removed.append(name))
    monkeypatch.setattr(provider, "remove_stopped_container", lambda _name: False)
    monkeypatch.setattr(provider, "get_existing_container_info", lambda _name: None)
    monkeypatch.setattr(provider, "get_available_port", lambda: 8890)
    monkeypatch.setattr(provider, "create_container", lambda **_kw: None)
    monkeypatch.setattr(provider, "wait_for_container", lambda *_a, **_kw: False)
    monkeypatch.setattr(provider, "get_container_logs", lambda *_a, **_kw: "fatal error")

    with pytest.raises(RuntimeError, match="Failed to create Gluetun container"):
        provider.get_proxy("nordvpn:us")

    assert removed == ["downstream-gluetun-nordvpn-us"]
    assert provider.active_containers == {}
    assert provider not in gluetun_mod.gluetun_instances
