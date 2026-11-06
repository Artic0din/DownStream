"""Pin Unshackle's service directory to this checkout.

Importing `unshackle.core.services` loads every service from the user's configured
`directories.services` into `sys.modules` under its tag, so tests would otherwise
import another checkout's copy of the service they claim to test.
"""

from pathlib import Path

from unshackle.core.config import config

config.directories.services = [str(Path(__file__).parent)]
