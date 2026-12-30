"""``cabin1 create`` and package manager defaults (unit C6)."""

# pylint: disable=unused-argument  # stub until unit C6
from __future__ import annotations

from cabin1 import contract


def create_sandbox(
    ctx: contract.Context, name: str, project: str, kind: contract.SandboxKind
) -> str:
    """Create a project, install or test sandbox and return its ID.

    The caller holds the project and a place, and has recorded the name.
    """
    raise contract.NotBuilt("C6")


def ensure_project(ctx: contract.Context, project: str) -> contract.ProjectRecord:
    """Return the project with its sandbox, creating it if it is missing."""
    raise contract.NotBuilt("C6")


def package_environment(kind: contract.SandboxKind) -> dict[str, str]:
    """Return the package manager defaults of design section 8."""
    raise contract.NotBuilt("C6")


COMMANDS = (
    contract.Command(
        name="create",
        handler=contract.Stub("C6"),
        lock=contract.Lock.EXCLUSIVE,
        steps=("record", "create", "record-id", "verify"),
        options=(contract.Option("--project", contract.Kind.PROJECT, required=True),),
        example=("--project", "t-1"),
        uses_sandbox=True,
        unrepeatable=("record-id",),  # T-63: the sandbox exists without an ID
    ),
)
