"""Shared CI verification constants."""

from __future__ import annotations

# CircleCI installs the project with `uv sync --locked --python 3.13`.
# The pre-push hook sets this same minor in its sanitized environment.
CI_PYTHON = "3.13"

EXPECTED_SERVICES: tuple[str, ...] = (
    "AMZN",
    "ATVP",
    "AUBC",
    "BINGE",
    "DSNP",
    "HAYU",
    "HMAX",
    "NF",
    "NINE",
    "PMTP",
    "SBS",
    "SEVEN",
    "STAN",
    "TEN",
)
