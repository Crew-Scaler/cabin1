"""The record of an owner's approval (unit P3, design 13).

``approve`` writes it and ``publish`` reads it. Unit P3 builds this module; its
interface is fixed here so that ``publish`` can be built at the same time.

One record per candidate, in the state folder under ``approvals``, named after
the full candidate hash. The signature, made with ``presence.sign`` under
``presence.APPROVAL``, covers the project, the candidate hash, the nonce and both
times. ``used_s`` is not signed: it is the host's note that publishing started.
The signed times hold whatever a record on the host says.

Times are whole seconds since the epoch, from ``contract.CLOCK.now()``. Whether
a time has passed is for ``publish`` to decide.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Approval:
    """A signature that was found right."""

    project: str
    candidate: str  # the full candidate hash
    nonce: str
    start_s: int  # publishing has to start before
    finish_s: int  # and has to finish before
    used_s: int | None = None  # when publishing first started


def create(project: str, digest: str) -> Approval:
    """Sign, store and return a new approval; macOS asks for Touch ID.

    The times come from the limits ``approval_start_s`` and
    ``approval_finish_s``. A new approval replaces an older one of the same
    candidate. Exit code 9 without a right signature, with nothing stored.
    """
    raise NotImplementedError("unit P3")


def load(project: str, digest: str, warnings: list[str]) -> Approval:
    """Return the stored approval of a candidate after checking its signature.

    Exit code 9 if there is none, if it is damaged, if it is of another project
    or candidate, or if the signature is not the owner's.
    """
    raise NotImplementedError("unit P3")


def mark_used(approval: Approval) -> Approval:
    """Store that publishing started and return the approval with that time.

    The first time stays: repeating this changes nothing.
    """
    raise NotImplementedError("unit P3")
