"""Pin Unshackle's service directory to this checkout.

Importing `unshackle.core.services` loads every service from the user's configured
`directories.services` into `sys.modules` under its tag, so tests would otherwise
import another checkout's copy of the service they claim to test.
"""

from pathlib import Path

import pytest

from unshackle.core.config import config
from unshackle.core.authentication import AuthenticationObservation
from unshackle.core.service import Service

config.directories.services = [str(Path(__file__).parent)]

# Unit fixtures construct services with __new__; production Service.__init__ supplies this bridge.
Service._input_bridge = None


@pytest.fixture
def authentication_observations() -> list[AuthenticationObservation]:
    return []
