"""Global pytest safeguards: per-test anti-hang thread traceback watchdog."""

from __future__ import annotations

import faulthandler
import os
import sys
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _docvault_per_test_hang_watchdog() -> Iterator[None]:
    """Dump all thread tracebacks if a test stalls past DOCVAULT_TEST_TIMEOUT_SEC (default 180s)."""
    raw = os.environ.get("DOCVAULT_TEST_TIMEOUT_SEC", "180").strip()
    try:
        timeout_sec = float(raw)
    except ValueError:
        timeout_sec = 180.0
    if timeout_sec <= 0:
        yield
        return
    faulthandler.dump_traceback_later(timeout_sec, repeat=False, file=sys.stderr, exit=False)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()
