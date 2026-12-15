"""A real remote session entry for the tests that call the session and licence handlers directly."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
import requests

from downstream.downloader.core.api import key_policy, service_launch, service_options
from downstream.downloader.core.api.input_bridge import InputBridge
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.service_launch import Launched, SessionLaunch
from downstream.downloader.core.api.session_store import SessionEntry
from downstream.downloader.core.remote_lifetime import RemoteSessionLifetime
from downstream.downloader.core.remote_protocol import LicensingMode, Licensor
from downstream.downloader.core.remote_service import RemoteClient


def session_entry(**fields: Any) -> SessionEntry:
    """A remote session that the server CDM licenses and whose client attached its channel, unless *fields* say other."""
    entry = SessionEntry(
        **{
            "session_id": "sess",
            "service_tag": "EXAMPLE",
            "service_instance": SimpleNamespace(fairplay_bridge=lambda: None),
            "licensing": LicensingMode(Licensor.SERVER_CDM),
            **fields,
        }
    )
    entry.presence.attached()
    return entry


def session_launch(licensor: Licensor = Licensor.NO_DEVICE, **fields: Any) -> SessionLaunch:
    """The session purpose of ``launch_served``: no device and no server account, unless *fields* set another value."""
    return SessionLaunch(
        **{
            "proxy": (None, []),
            "policy": KeyPolicy.of(None),
            "server_account": False,
            "licensing": LicensingMode(licensor),
            "input_bridge": InputBridge(),
            "cache_dir": "_sessions/test/EXAMPLE",
            **fields,
        }
    )


def launch_session(
    service: str,
    title: str,
    data: dict,
    profile: str | None = None,
    licensor: Licensor = Licensor.NO_DEVICE,
    **fields: Any,
) -> Launched:
    """``launch_served`` for a remote session of *service* with the :func:`session_launch` purpose."""
    return service_launch.launch_served(session_launch(licensor, **fields), data, service, title, profile)


def stub_service_build(monkeypatch: pytest.MonkeyPatch, build: Callable[[], Any]) -> None:
    """Make every served launch build its service with *build*, with no service config or CDM behind it."""
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a: None)
    monkeypatch.setattr(service_options, "instantiate_service", lambda *a, **k: build())


def hold_session(service: Any, session_id: str | None = "sess") -> None:
    """Give a remote client built without its constructor a session lifetime, with *session_id* open in it."""

    def unreachable(*args: Any, **kwargs: Any) -> NoReturn:
        raise requests.ConnectionError("EXAMPLE server is down")

    client = getattr(service, "client", None)
    if not isinstance(client, RemoteClient):
        client = SimpleNamespace(send=unreachable, timeout=1, tunnel=None)
    service.lifetime = RemoteSessionLifetime(client, lambda cache: None)  # type: ignore[arg-type]
    if session_id:
        service.lifetime._held.add(session_id)
        service.lifetime.adopt(session_id)
