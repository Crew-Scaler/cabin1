"""Marks a test as live: it runs only if the runner was asked for its ID.

    @kit.live.live("T-13", "L")
    def test_files_survive_a_stop(self): ...

Kinds: L live in cabin1 test sandboxes, O action of the owner, H affects the
whole host (test plan).
"""

from __future__ import annotations

import functools
import unittest
from collections.abc import Callable
from typing import Any

SELECTED: set[str] = set()


def live(
    test_id: str, kind: str = "L"
) -> Callable[[Callable[[Any], None]], Callable[[Any], None]]:
    """Run this test method only with ``tests/run.py --live test_id``."""
    if kind not in ("L", "O", "H"):
        raise ValueError(f"unknown kind {kind}")

    def wrap(test: Callable[[Any], None]) -> Callable[[Any], None]:
        @functools.wraps(test)
        def run(case: unittest.TestCase) -> None:
            if test_id not in SELECTED:
                case.skipTest(f"live test {test_id}: run with --live {test_id}")
            test(case)

        setattr(run, "cabin1_live", (test_id, kind))
        return run

    return wrap
