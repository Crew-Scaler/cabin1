"""All ``sbx`` calls (unit C3).

Every call gets ``--no-input``, a clean environment, no inherited descriptor
other than its standard streams, and a time limit that sends SIGTERM and, after
``sbx_kill_after_s``, SIGKILL. ``--cloud`` is never passed, and a pending
policy approval is never answered. Failures raise ``CabinError``: exit code 3
for a missing or signed-out sbx, 10 for a temporary failure.
"""

# pylint: disable=unused-argument  # stub until unit C3
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol

from cabin1 import contract


@dataclass(frozen=True)
class Completed:
    """The end of a command in a sandbox. ``stdout`` is empty if redirected."""

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False  # ended by the host-side limit


@dataclass(frozen=True)
class SandboxInfo:
    """One entry of ``sbx ls --json``, which says ``status``, not ``state``."""

    name: str
    id: str
    status: str
    created_at: str
    raw: dict[str, Any] = field(default_factory=dict)


class Session(Protocol):
    """An ``sbx exec`` that is held open."""

    def wait(self, timeout_s: float | None) -> int | None:
        """Return the exit code, or None if it still runs."""

    def end(self) -> None:
        """SIGTERM, then SIGKILL; the command inside may go on."""


# pylint: disable-next=too-many-public-methods  # one for each sbx operation
class Sbx:
    """The sbx client."""

    def __init__(self, limits: contract.Limits) -> None:
        self.limits = limits

    def version(self) -> str:
        """Return the version, such as 0.57.0."""
        raise contract.NotBuilt("C3")

    def ls(self) -> list[SandboxInfo]:
        """List all sandboxes."""
        raise contract.NotBuilt("C3")

    def inspect(self, name: str) -> dict[str, Any] | None:
        """Return ``sbx inspect --json``, or None for a missing sandbox."""
        raise contract.NotBuilt("C3")

    def responds(self, name: str) -> bool:
        """Tell whether ``sbx exec NAME true`` finishes within its limit."""
        raise contract.NotBuilt("C3")

    def create(
        self, name: str, *, image: str, cpus: int, memory_gib: int, disk_gib: int
    ) -> None:
        """Create a hardened sandbox without workspace and with its deny rule."""
        raise contract.NotBuilt("C3")

    def run(
        self,
        name: str,
        argv: Sequence[str],
        *,
        timeout_s: float,
        stdin: bytes | BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> Completed:
        """Run a command with ``sbx exec``; it is never run a second time.

        Without ``stdout`` the output is returned, cut to ``output_bytes``. An
        sbx status of 125 raises exit code 3 or 10, and a failure after the
        command may have started raises 11.
        """
        raise contract.NotBuilt("C3")

    def start(
        self,
        name: str,
        argv: Sequence[str],
        *,
        stdin: BinaryIO | None,
        stdout: BinaryIO,
        stderr: BinaryIO,
    ) -> Session:
        """Start a command for the worker and keep its session open."""
        raise contract.NotBuilt("C3")

    def stop(self, name: str) -> bool:
        """Stop a sandbox. False: it did not stop and is stuck."""
        raise contract.NotBuilt("C3")

    def remove(self, name: str) -> None:
        """Run ``sbx rm --force``. The caller has checked name and ID."""
        raise contract.NotBuilt("C3")

    def policy_rules(
        self, name: str | None, *, source: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the rules; method rules have resource_type ``http``."""
        raise contract.NotBuilt("C3")

    def deny_all(self, name: str) -> None:
        """Add the own ``**`` deny rule of a sandbox."""
        raise contract.NotBuilt("C3")

    def allow_registry(self, name: str, host: str) -> None:
        """Allow GET and HEAD to ``host:443`` for one install sandbox."""
        raise contract.NotBuilt("C3")

    def remove_rule(self, name: str, resource: str) -> None:
        """Remove a rule of one sandbox (``--force`` with ``--no-input``)."""
        raise contract.NotBuilt("C3")

    def policy_log(self, name: str | None) -> dict[str, Any]:
        """Return allowed and blocked requests."""
        raise contract.NotBuilt("C3")

    def init_policy(self) -> None:
        """Initialize an uninitialized global policy to deny-all."""
        raise contract.NotBuilt("C3")

    def setting(self, key: str) -> str:
        """Return one sbx setting."""
        raise contract.NotBuilt("C3")

    def set_setting(self, key: str, value: str) -> None:
        """Change one sbx setting. cabin1 never restarts the daemon."""
        raise contract.NotBuilt("C3")

    def secrets(self) -> list[str]:
        """Return the stored secrets; expected to be empty."""
        raise contract.NotBuilt("C3")

    def mcp_servers(self) -> list[str]:
        """Return the registered MCP servers; expected to be empty."""
        raise contract.NotBuilt("C3")

    def templates(self) -> list[dict[str, str]]:
        """Return the cached templates."""
        raise contract.NotBuilt("C3")

    def disk_usage(self) -> dict[str, Any]:
        """Return ``sbx df --format json``."""
        raise contract.NotBuilt("C3")

    def daemon_status(self) -> str:
        """Return ``sbx daemon status``."""
        raise contract.NotBuilt("C3")

    def daemon_log(self, lines: int) -> str:
        """Return the end of the daemon log."""
        raise contract.NotBuilt("C3")
