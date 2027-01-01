"""The record of an owner's approval (unit P3, design 13).

``approve`` writes it and ``publish`` reads it. Unit P3 builds this module; its
interface is fixed here so that ``publish`` can be built at the same time.

One record per project and candidate, ``approvals/PROJECT/HASH.json`` in the
state folder, named after the full candidate hash. The hash does not cover the
project, so two projects may hold the same candidate.

The signature, made with ``presence.sign`` under ``presence.APPROVAL``, covers
the project, the candidate hash, the nonce and both times. ``used_s`` is not
signed: it is the host's note that publishing started. The signed times hold
whatever a record on the host says.

Times are whole seconds since the epoch, from ``contract.CLOCK.now()``. Whether
a time has passed is for ``publish`` to decide.
"""

from __future__ import annotations

import dataclasses
import json
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cabin1 import contract, presence, state

_DIGEST = r"[0-9a-f]{64}"


@dataclass(frozen=True)
class Approval:
    """A signature that was found right."""

    project: str
    candidate: str  # the full candidate hash
    nonce: str
    start_s: int  # publishing has to start before
    finish_s: int  # and has to finish before
    used_s: int | None = None  # when publishing first started


def _refused(
    digest: str, why: str, changed: contract.Changed | None = None
) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.APPROVAL,
        f"Candidate {digest[:12]} {why}; the owner runs `cabin1 approve`.",
        next=contract.ASK_OWNER,
        changed=changed,
    )


def _path(project: str, digest: str) -> Path:
    if not contract.valid_project(project):
        raise ValueError("unsafe or invalid project name")
    if not re.fullmatch(_DIGEST, digest):
        raise ValueError("unsafe or invalid candidate hash")
    return contract.paths().approvals / project / f"{digest}.json"


def _message(approval: Approval) -> bytes:
    """Return what is signed: everything but the note that publishing started."""
    covered = {
        "format": contract.FORMAT,
        "project": approval.project,
        "candidate": approval.candidate,
        "nonce": approval.nonce,
        "start_s": approval.start_s,
        "finish_s": approval.finish_s,
    }
    return json.dumps(covered, sort_keys=True, separators=(",", ":")).encode("ascii")


def _write(approval: Approval, signature: str) -> None:
    record = {
        "format": contract.FORMAT,
        **dataclasses.asdict(approval),
        "signature": signature,
    }
    state.write_record(_path(approval.project, approval.candidate), record)


def _whole(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("not a whole number")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("not a text")
    return value


def _parse(record: Mapping[str, Any]) -> tuple[Approval, str]:
    """Return approval and signature of a record with the right types."""
    used = record["used_s"]
    approval = Approval(
        project=_text(record["project"]),
        candidate=_text(record["candidate"]),
        nonce=_text(record["nonce"]),
        start_s=_whole(record["start_s"]),
        finish_s=_whole(record["finish_s"]),
        used_s=None if used is None else _whole(used),
    )
    signature = _text(record["signature"])
    signature.encode("ascii")
    return approval, signature


def _stored(project: str, digest: str, warnings: list[str]) -> tuple[Approval, str]:
    """Return what is stored for a candidate; nothing of it is checked yet."""
    if not contract.valid_project(project) or not re.fullmatch(_DIGEST, digest):
        raise _refused(digest, "has no approval")
    try:
        record = state.read_record(_path(project, digest), warnings)
    except state.Damaged as error:
        why = "has an approval that is damaged"
        raise _refused(digest, why, error.changed) from error
    if record is None:
        raise _refused(digest, "has no approval")
    try:
        return _parse(record)
    except (KeyError, TypeError, ValueError) as error:
        raise _refused(digest, "has an approval that is damaged") from error


def create(project: str, digest: str) -> Approval:
    """Sign, store and return a new approval; macOS asks for Touch ID.

    The times come from the limits ``approval_start_s`` and
    ``approval_finish_s``. A new approval replaces an older one of the same
    candidate. Exit code 9 without a right signature, with nothing stored.
    """
    _path(project, digest)  # refuses another name before anything is signed
    limits = state.load_limits()
    now = int(contract.CLOCK.now())
    approval = Approval(
        project=project,
        candidate=digest,
        nonce=secrets.token_hex(32),
        start_s=now + limits.approval_start_s,
        finish_s=now + limits.approval_finish_s,
    )
    message = _message(approval)
    signature = presence.sign(message, presence.APPROVAL)
    # A key handle that is not the one of the pinned key signs as well.
    presence.verify(message, signature, presence.APPROVAL)
    _write(approval, signature.decode("ascii"))
    return approval


def load(project: str, digest: str, warnings: list[str]) -> Approval:
    """Return the stored approval of a candidate after checking its signature.

    Exit code 9 if there is none, if it is damaged, if it is of another project
    or candidate, or if the signature is not the owner's.
    """
    approval, signature = _stored(project, digest, warnings)
    if (approval.project, approval.candidate) != (project, digest):
        raise _refused(digest, f"has no approval for project {project}")
    signed = signature.encode("ascii")
    presence.verify(_message(approval), signed, presence.APPROVAL)
    return approval


def mark_used(approval: Approval) -> Approval:
    """Store that publishing started and return the approval with that time.

    The first time stays: repeating this changes nothing. Exit code 9 if this is
    not the stored approval any more.
    """
    found, signature = _stored(approval.project, approval.candidate, [])
    if _message(found) != _message(approval):
        raise _refused(approval.candidate, "has another approval now")
    if found.used_s is not None:
        return found
    used = dataclasses.replace(found, used_s=int(contract.CLOCK.now()))
    _write(used, signature)
    return used


# --- The commands that take a candidate -------------------------------------


# pylint: disable-next=too-many-arguments  # what differs between two commands
def hash_command(
    name: str,
    handler: contract.Handler,
    *,
    lock: contract.Lock,
    steps: tuple[str, ...],
    check: Callable[[Mapping[str, Any]], str | None],
    extra: tuple[contract.Option, ...] = (),
) -> contract.Command:
    """Describe ``approve`` or ``publish``: the owner names a candidate.

    Both ask for the owner before they say that anything is unknown.
    """
    return contract.Command(
        name=name,
        handler=handler,
        lock=lock,
        steps=steps,
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--hash", required=True),
            *extra,
        ),
        example=("--project", "t-1", "--hash", "0" * 64),
        owner_only=True,
        needs_sbx=False,
        check=check,
    )
