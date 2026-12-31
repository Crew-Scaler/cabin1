"""``cabin1 approve`` (unit P3, design 13).

The owner reads the whole candidate at the terminal, types yes, and signs an
approval with Touch ID; ``approvals`` stores it. The signature is the check of
the owner's presence. The word before it only keeps the question of macOS, which
does not wait long, from coming up while the owner still reads.

Nearly all that is shown comes from a sandbox or a repository and is hostile.
Such text stands only behind a mark at the start of a line, "|" or ":" for the
rest of a wrapped line, so that it cannot pass for a line of cabin1. cabin1
wraps the lines itself, so that the terminal never does. A character that could
move the cursor, reorder or hide text, or show as nothing is replaced by its
number. Letters that only look like other letters are shown as they are.

Messages go to standard error, which is the terminal; standard output stays the
one JSON result.
"""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timezone
from typing import Any

from cabin1 import approvals, candidate, contract, presence, state

_DIGEST = r"[0-9a-f]{64}"
_TAB = 4
# The most combining marks that are shown on one letter.
_MARKS = 2
# Characters that count as printable and show as nothing.
_BLANK = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0"
)
# Such letters make a terminal show a line in another order.
_RIGHT_TO_LEFT = ("R", "AL", "AN")


# --- Text from elsewhere -----------------------------------------------------


def _unsafe(letter: str) -> bool:
    return (
        not letter.isprintable()
        or unicodedata.bidirectional(letter) in _RIGHT_TO_LEFT
        or letter in _BLANK
        or "\ufe00" <= letter <= "\ufe0f"
        or "\U000e0100" <= letter <= "\U000e01ef"
    )


def _pieces(line: str) -> Iterator[str]:
    """Return what is shown for each character of a line."""
    column = 0
    marks = -1  # combining marks on the last letter; -1 where none can be
    for letter in line:
        kind = unicodedata.category(letter)[0]
        if letter == "\t":
            spaces = " " * (_TAB - column % _TAB)
            marks = -1
            column += len(spaces)
            yield from spaces
            continue
        if _unsafe(letter) or (kind == "M" and not 0 <= marks < _MARKS):
            shown = f"<U+{ord(letter):04X}>"
            marks = -1
        else:
            shown = letter
            if kind == "M":
                marks += 1
            else:
                marks = 0 if kind == "L" else -1
        column += len(shown)
        yield shown


def _marked(line: str, width: int) -> Iterator[str]:
    """Return one line of text from elsewhere, wrapped, behind its marks."""
    mark, row, used = "| ", "", 0
    for piece in _pieces(line):
        # A character beyond ASCII may take two columns.
        size = len(piece) if piece.isascii() else 2
        if used + size > width:
            yield mark + row
            mark, row, used = ": ", "", 0
        row += piece
        used += size
    yield mark + row


def _width() -> int:
    """Return how many columns text behind a mark may take."""
    try:
        columns = os.get_terminal_size(2).columns
    except OSError:
        columns = 0
    # Two for the mark and one so that no line fills the terminal.
    return max((columns or 80) - 3, 10)


# --- What the owner reads ----------------------------------------------------


def _section(title: str, lines: Iterable[str], width: int) -> Iterator[str]:
    """Return a heading of cabin1 and, marked, the lines below it."""
    yield ""
    yield f"== {title} =="
    empty = True
    for line in lines:
        empty = False
        yield from _marked(line, width)
    if empty:
        yield "(none)"


def _listed(title: str, lines: list[str], width: int) -> Iterator[str]:
    return _section(f"{title} ({len(lines)})", lines, width)


def _nested(value: Any) -> bool:
    if isinstance(value, str):
        return "\n" in value
    return isinstance(value, (Mapping, list)) and bool(value)


def _scalar(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _outline(value: Any, indent: str = "") -> Iterator[str]:
    """Write what the test sandbox found, one value on each line."""
    if isinstance(value, Mapping):
        pairs = [(f"{key}:", item) for key, item in value.items()]
    elif isinstance(value, list):
        pairs = [("-", item) for item in value]
    else:
        # The mark keeps a line of a long text from passing for a value.
        for line in str(value).split("\n"):
            yield f"{indent}> {line}"
        return
    for label, item in pairs:
        if _nested(item):
            yield indent + label
            yield from _outline(item, indent + "  ")
        else:
            yield f"{indent}{label} {_scalar(item)}"


def _hidden(found: candidate.Hidden) -> str:
    places = ", ".join(f"line {n}" if n else "the file name" for n in found.lines)
    return (
        f"{found.codepoint} {found.name}, {found.count} time(s), "
        f"{places}: {found.where}"
    )


def _when(moment: int) -> str:
    utc = datetime.fromtimestamp(moment, timezone.utc)
    local = datetime.fromtimestamp(moment).astimezone()
    return f"{_utc(utc)} ({local:%Y-%m-%d %H:%M %Z} here)"


def _utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _times(limits: contract.Limits) -> Iterator[str]:
    """Return both times of an approval that is signed now."""
    now = int(contract.CLOCK.now())
    yield f"Publishing has to start before  {_when(now + limits.approval_start_s)}"
    yield f"Publishing has to finish before {_when(now + limits.approval_finish_s)}"


def _review(
    found: candidate.Candidate, warnings: list[str], width: int
) -> Iterator[str]:
    """Return the full candidate, line by line."""
    proposal = found.proposal
    hidden = [_hidden(one) for one in candidate.hidden_characters(found)]
    diff = candidate.diff(found).removesuffix("\n")
    lines = diff.split("\n") if diff else []
    # Git's own line; a line of a file starts with "+", "-" or a space.
    binary = sum(
        line.startswith("Binary files ") and line.endswith(" differ") for line in lines
    )
    count = found.base_findings
    findings = (
        "Credential findings in the base commit: "
        f"{'not counted' if count is None else count}"
    )

    yield f"cabin1 approve: project {found.project}, candidate"
    yield found.digest
    yield 'Lines that begin with "|" come from the sandbox or the repository; one'
    yield 'that begins with ":" goes on with the line above. <U+XXXX> stands for a'
    yield "character that is not shown as it is."
    yield from _section("Repository", (found.repo, found.url), width)
    yield from _section("Seeded ref", (found.ref,), width)
    yield from _section("Base commit", (found.commit,), width)
    yield from _section("Candidate tree", (found.tree,), width)
    yield from _section("Target branch", (proposal.branch,), width)
    for title, text in (
        ("Commit message", proposal.message),
        ("Pull request title", proposal.title),
        ("Pull request text", proposal.body),
    ):
        yield from _section(title, text.replace("\r\n", "\n").split("\n"), width)
    changes = [
        " ".join(filter(None, (c.status, c.mode, c.path))) for c in found.changes
    ]
    yield from _listed("Changed files", changes, width)
    yield from _listed("Highlighted for review", list(found.highlighted), width)
    yield from _listed("Ignored by .gitignore, left out", list(found.ignored), width)
    kept = [f"{why}: {path}" for path, why in found.kept]
    yield from _listed("New content left out, base commit kept", kept, width)
    skipped = [f"{i.skipped}: {i.path}" for i in found.items if i.skipped]
    yield from _listed("Not seeded, as in the base commit", skipped, width)
    if found.tests is None:
        yield from ("", "== Test results ==", "No test results were recorded.")
    else:
        yield from _section("Test results", _outline(found.tests), width)
    yield from ("", findings)
    yield from _listed("Hidden or bidirectional characters", hidden, width)
    yield from _section("Full diff", lines, width)
    yield from _section("Warnings", warnings, width)

    yield ""
    yield "== Before you sign =="
    yield "Candidate"
    yield found.digest
    yield f"Changed files: {len(changes)}"
    yield f"Highlighted for review: {len(found.highlighted)}"
    yield f"Hidden or bidirectional characters, entries: {len(hidden)}"
    yield f"Binary files, content not shown: {binary}"
    yield findings


# --- The command -------------------------------------------------------------


def _refused(why: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.APPROVAL, f"Not approved: {why}.", next=contract.ASK_OWNER
    )


def _show(lines: Iterable[str]) -> None:
    for line in lines:
        print(line, file=sys.stderr)
    sys.stderr.flush()


def _confirm() -> None:
    """Wait until the owner has read; anything but yes ends the command."""
    print("cabin1: type yes to sign with Touch ID: ", end="", file=sys.stderr)
    sys.stderr.flush()
    try:
        answer = sys.stdin.readline()
    except (OSError, ValueError):
        answer = ""
    if answer.strip() != "yes":
        raise _refused("the owner did not type yes")


def _approve(ctx: contract.Context) -> dict[str, Any]:
    """Run ``approve``."""
    project: str = ctx.args["project"]
    digest: str = ctx.args["hash"]
    # Before anything is read: an agent learns nothing and gets exit code 9.
    if not presence.terminal():
        raise _refused("this has to be typed by the owner at a terminal")
    found = candidate.load(project, digest, ctx.warnings)
    limits = state.load_limits()
    try:
        _show(_review(found, ctx.warnings, _width()))
        _show(_times(limits))
        ctx.step("sign")
        _confirm()
    except KeyboardInterrupt as error:
        raise _refused("it was interrupted") from error
    # Once more: the owner may have read for a long time.
    _show(_times(limits))
    _show(
        [f"cabin1: confirm with Touch ID: approve {digest[:12]} of project {project}"]
    )
    try:
        approval = approvals.create(project, digest)
    except contract.CabinError:
        raise  # nothing was stored
    except BaseException:
        ctx.changing()  # it may have been stored
        raise
    ctx.did_change()
    detail = {
        "candidate": digest,
        "start_s": approval.start_s,
        "finish_s": approval.finish_s,
    }
    state.audit("approve", project, contract.Exit.OK, ctx.changed, detail)
    return {
        "project": project,
        "hash": digest,
        "start_before": _utc(datetime.fromtimestamp(approval.start_s, timezone.utc)),
        "finish_before": _utc(datetime.fromtimestamp(approval.finish_s, timezone.utc)),
    }


def _check(args: Mapping[str, Any]) -> str | None:
    if not re.fullmatch(_DIGEST, args["hash"]):
        return "Invalid input: --hash is the whole candidate hash that submit prints."
    return None


COMMANDS = (
    contract.Command(
        name="approve",
        handler=_approve,
        lock=contract.Lock.NONE,
        steps=("sign",),
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--hash", required=True),
        ),
        example=("--project", "t-1", "--hash", "0" * 64),
        owner_only=True,  # asks for the owner before it says anything is unknown
        needs_sbx=False,
        check=_check,
    ),
)
