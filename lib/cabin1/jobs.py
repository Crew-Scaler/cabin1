"""``cabin1 run`` and ``cabin1 job`` (unit C8)."""

# pylint: disable=unused-argument  # stub until unit C8
# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cabin1 import contract


def describe(ctx: contract.Context, record: contract.JobRecord) -> dict[str, Any]:
    """Return state and capped output of a job for the JSON result."""
    raise contract.NotBuilt("C8")


def _id_or_list(args: Mapping[str, Any]) -> str | None:
    if (args["id"] is None) != args["list"]:
        return "Give either --id or --list."
    return None


_PROJECT = contract.Option("--project", contract.Kind.PROJECT, required=True)

COMMANDS = (
    contract.Command(
        name="run",
        handler=contract.Stub("C8"),
        lock=contract.Lock.JOB,
        steps=("record", "start"),
        options=(
            _PROJECT,
            contract.Option("--timeout", contract.Kind.INT, minimum=1),
        ),
        example=("--project", "t-1", "--", "true"),
        argv=True,
        needs_project=True,
        uses_sandbox=True,
    ),
    contract.Command(
        name="job",
        handler=contract.Stub("C8"),
        lock=contract.Lock.NONE,
        steps=("read",),
        options=(
            _PROJECT,
            contract.Option("--id", contract.Kind.ID),
            contract.Option("--list", contract.Kind.SWITCH),
            # Waiting ends at job_wait_max_s, also for a larger value.
            contract.Option("--wait", contract.Kind.INT),
        ),
        example=("--project", "t-1", "--list"),
        needs_sbx=False,  # host records stay readable
        needs_project=True,
        check=_id_or_list,
    ),
)
