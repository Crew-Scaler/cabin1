"""Sandboxes and policy rules before and after.

A source has ``sandboxes()``, name to fields with ``id``, and ``rules()``: the
replaced sbx in kind A tests, ``LiveSbx`` in live tests.
"""

from __future__ import annotations

import json
import subprocess  # nosec B404  # live tests only
from dataclasses import dataclass
from typing import Any, Protocol


class Source(Protocol):
    """Where a snapshot is taken from."""

    def sandboxes(self) -> dict[str, dict[str, Any]]:
        """Return the sandboxes by name."""

    def rules(self) -> list[dict[str, Any]]:
        """Return all policy rules."""


class LiveSbx:
    """The real sbx, read only. Usable only in a live test."""

    def _read(self, *argv: str) -> Any:
        done = subprocess.run(  # nosec B603 B607  # fixed read-only calls
            ["sbx", *argv, "--json", "--no-input"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(done.stdout)

    def sandboxes(self) -> dict[str, dict[str, Any]]:
        """Return the sandboxes by name."""
        return {entry["name"]: entry for entry in self._read("ls")}

    def rules(self) -> list[dict[str, Any]]:
        """Return all policy rules."""
        found: list[dict[str, Any]] = self._read("policy", "ls")["rules"]
        return found


@dataclass(frozen=True)
class Snapshot:
    """What exists at one moment."""

    sandboxes: frozenset[tuple[str, str]]  # name, ID
    rules: frozenset[tuple[str, str, str, str]]  # sandbox, decision, resources, ID

    @classmethod
    def take(cls, source: Source) -> Snapshot:
        """Look now."""
        return cls(
            frozenset((n, box["id"]) for n, box in source.sandboxes().items()),
            frozenset(
                (
                    rule.get("sandbox_id", ""),
                    rule["decision"],
                    " ".join(rule["resources"]),
                    rule["id"],
                )
                for rule in source.rules()
            ),
        )

    def assert_same(self, after: Snapshot, ignore: str | None = None) -> None:
        """Fail on any difference outside sandboxes whose name starts so.

        Global rules are always compared.
        """
        for label, before, now in (
            ("sandboxes", self.sandboxes, after.sandboxes),
            ("rules", self.rules, after.rules),
        ):
            changed = sorted(
                item
                for item in before ^ now
                if ignore is None or not item[0].startswith(ignore)
            )
            if changed:
                raise AssertionError(f"{label} were added or removed: {changed}")
