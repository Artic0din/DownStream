import atexit
import os
import tempfile

# Importing the app loads config.yaml from its data folder, by default this machine's install (#585): every test gets a
# temporary one, and a test that needs its own sets UNSHACKLARR_DATA itself. A DOWNSTREAM_DATA exported in the shell
# would win over both and send the tests' writes to a real install.
os.environ.pop("DOWNSTREAM_DATA", None)
DATA = tempfile.TemporaryDirectory(prefix="downstream-tests-")
atexit.register(
    DATA.cleanup
)  # removed when the run ends, without the ResourceWarning of an implicit cleanup
os.environ["UNSHACKLARR_DATA"] = DATA.name

# The settings the app reads from the environment (sync.SETTINGS_FROM_ENV, TZ aside): exported in the shell, they would
# send the tests to a real Sonarr or unshackle (#581). A test that needs one sets it itself.
for name in (
    "UNSHACKLE_URL",
    "UNSHACKLE_API_KEY",
    "DOWNLOADS",
    "UNSHACKLE_DOWNLOADS",
    "COOKIES_DIR",
    "CACHE_DIR",
    "UNSHACKLE_CONFIG_DIR",
    "UNSHACKLE_TEMP_DIR",
    "SONARR_URL",
    "SONARR_API_KEY",
    "SONARR_DOWNLOADS",
):
    os.environ.pop(name, None)
