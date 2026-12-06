import os

# The tests point the app at temporary folders with UNSHACKLARR_DATA: a DOWNSTREAM_DATA exported in the shell would
# win over it and send their writes to a real install.
os.environ.pop("DOWNSTREAM_DATA", None)

# The settings the app reads from the environment (sync.SETTINGS_FROM_ENV, TZ aside): exported in the shell, they would
# send the tests to a real Sonarr or unshackle (#581). A test that needs one sets it itself.
for name in ("UNSHACKLE_URL", "UNSHACKLE_API_KEY", "DOWNLOADS", "UNSHACKLE_DOWNLOADS", "COOKIES_DIR", "CACHE_DIR",
             "UNSHACKLE_CONFIG_DIR", "UNSHACKLE_TEMP_DIR", "SONARR_URL", "SONARR_API_KEY", "SONARR_DOWNLOADS"):
    os.environ.pop(name, None)
