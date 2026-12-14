import atexit
import os
import socket
import tempfile

import pytest

# Importing the app loads config.yaml from its data folder, by default this machine's install (#585): every test gets a
# temporary one, and a test that needs its own sets DOWNSTREAM_DATA itself. A DOWNSTREAM_DATA exported in the shell
# would win over both and send the tests' writes to a real install.
os.environ.pop("DOWNSTREAM_DATA", None)
DATA = tempfile.TemporaryDirectory(prefix="downstream-tests-")
atexit.register(DATA.cleanup)  # removed when the run ends, without the ResourceWarning of an implicit cleanup
os.environ["DOWNSTREAM_DATA"] = DATA.name

from downstream.migration import DEPRECATED_ENV_VARS, LEGACY_ENV_ALIASES

# The settings the app reads from the environment (sync.SETTINGS_FROM_ENV, TZ aside): exported in the shell, they would
# send the tests to a real Sonarr or downloader (#581). A test that needs one sets it itself.
_LEGACY_NAMES = (*DEPRECATED_ENV_VARS, *(a for aliases in LEGACY_ENV_ALIASES.values() for a in aliases))
for name in (
    *_LEGACY_NAMES,
    "DOWNSTREAM_DL_URL",
    "DOWNSTREAM_DL_API_KEY",
    "DOWNLOADS",
    "DOWNSTREAM_DOWNLOADS",
    "COOKIES_DIR",
    "CACHE_DIR",
    "DOWNSTREAM_CONFIG_DIR",
    "DOWNSTREAM_TEMP_DIR",
    "SONARR_URL",
    "SONARR_API_KEY",
    "SONARR_DOWNLOADS",
):
    os.environ.pop(name, None)


@pytest.fixture(autouse=True)
def push_example_resolves(monkeypatch):
    """The tests' push endpoints are on push.example, which Push now resolves (#187): a public answer here, no real DNS."""
    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host == "push.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.215.14", port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
