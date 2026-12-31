"""Test-environment hardening for Windows checkouts with long sandbox roots."""

from __future__ import annotations

import os
from pathlib import Path


def pytest_configure(config):
    # The repository's developer .env enables the CLS spool.  Tests provide
    # this setting explicitly when they exercise the Docker mount path.
    os.environ.pop("CLS_LOG_SPOOL_ENABLED", None)
    if os.name == "nt" and not config.option.basetemp:
        base = Path.cwd() / ".pytest-temp"
        base.mkdir(parents=True, exist_ok=True)
        config.option.basetemp = str(base)
