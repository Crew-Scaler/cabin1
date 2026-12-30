"""Move deadlines and expiry times without waiting.

The offsets live in a file, so that cabin1 and its worker under test see the
same clock as the test.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from unittest import mock

from cabin1 import contract


# pylint: disable-next=too-few-public-methods
class Expiring(Protocol):
    """Anything with a deadline."""

    def expired(self) -> bool:
        """Tell whether it has passed."""


class FakeClock:
    """Offsets on top of the real clock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._write({"now": 0.0, "awake": 0.0})

    def offsets(self) -> dict[str, float]:
        """Return the current offsets."""
        found: dict[str, float] = json.loads(self.path.read_text("utf-8"))
        return found

    def _write(self, offsets: dict[str, float]) -> None:
        draft = self.path.with_suffix(".tmp")
        draft.write_text(json.dumps(offsets), "utf-8")
        os.replace(draft, self.path)

    def advance(self, seconds: float) -> None:
        """Let time pass while the host is awake."""
        offsets = self.offsets()
        self._write({k: v + seconds for k, v in offsets.items()})

    def host_sleep(self, seconds: float) -> None:
        """Let the host sleep: only the normal clock moves."""
        offsets = self.offsets()
        offsets["now"] += seconds
        self._write(offsets)


class OffsetClock(contract.Clock):
    """The product's clock, moved by a ``FakeClock``."""

    def __init__(self, control: Path) -> None:
        self.control = control

    def now(self) -> float:
        """The real time plus the offset."""
        offsets = json.loads(self.control.read_text("utf-8"))
        return super().now() + float(offsets["now"])

    def awake(self) -> float:
        """The real time awake plus the offset."""
        offsets = json.loads(self.control.read_text("utf-8"))
        return super().awake() + float(offsets["awake"])


def check_deadline(make: Callable[[float], Expiring]) -> None:
    """Fail unless ``make(seconds)`` counts only the time the host is awake."""
    with tempfile.TemporaryDirectory() as folder:
        control = FakeClock(Path(folder) / "clock.json")
        with mock.patch.object(contract, "CLOCK", OffsetClock(control.path)):
            deadline = make(60)
            if deadline.expired():
                raise AssertionError("the deadline has expired at once")
            control.host_sleep(3600)
            if deadline.expired():
                raise AssertionError("the deadline counts the time of host sleep")
            control.advance(61)
            if not deadline.expired():
                raise AssertionError("the deadline does not expire")
