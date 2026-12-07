"""Reserved migration module for one-time legacy config/env/export compatibility."""

from __future__ import annotations

# mediaexport.from_unshackle_v2() stores legacy v2 extension metadata under this key.
LEGACY_EXPORT_EXTENSION_KEY = "x-unshackle"
