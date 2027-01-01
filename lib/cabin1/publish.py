"""``publish`` (unit P4, design 13).

    cabin1 publish --project P --hash H --json

``H`` is the full candidate hash. It puts an approved candidate on GitHub as
three things: a commit, the branch ``cabin1/P/`` with the first 12 characters of
the hash, and a pull request. Run again, it goes on at the first that is missing;
it never moves a branch or edits a pull request.

What the owner sets up once, each command typed at a terminal (design 13):

1. ``cabin1 setup approval-key``.
2. ``cabin1 setup github-app``: a GitHub App of the account that owns the
   repositories, with write access to Contents and Pull requests only (no
   Administration, no Workflows). It stores the app ID and the encrypted key
   that ``github`` reads.

No installation ID is configured. At each publish the owner shows presence
(Touch ID) and types the passphrase in the terminal.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ParamSpec, TypeVar

from cabin1 import (
    approvals,
    candidate,
    contract,
    github,
    locks,
    operations,
    presence,
    state,
)

_HASH = r"[0-9a-f]{64}"
_BRANCH_HASH = 12

_Wanted = ParamSpec("_Wanted")
_Made = TypeVar("_Made")


def _again(verb: str, project: str, digest: str) -> str:
    """Return the command line of ``next``."""
    return f"cabin1 {verb} --project {project} --hash {digest} --json"


def _conflict(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.CONFLICT, message, next=contract.ASK_OWNER)


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


# --- The approval ------------------------------------------------------------


def _check_times(approval: approvals.Approval) -> None:
    """Hold publishing to the signed times (exit code 9).

    It has to start before the first and finish before the second. That it has
    started is a note on the host, which cannot move the second.
    """
    now = contract.CLOCK.now()
    why = None
    if now >= approval.finish_s:
        why = "its finish time has passed"
    elif approval.used_s is None and now >= approval.start_s:
        why = "its start time passed before publishing began"
    elif approval.used_s is not None and approval.used_s > approval.start_s:
        why = "it is noted as started after its start time"
    if why:
        raise contract.CabinError(
            contract.Exit.APPROVAL,
            f"The approval no longer holds: {why}; the owner approves again.",
            next=_again("approve", approval.project, approval.candidate),
        )


def _approval(project: str, digest: str, warnings: list[str]) -> approvals.Approval:
    """Return the signed approval of this candidate, still in time."""
    approval = approvals.load(project, digest, warnings)
    if (approval.project, approval.candidate) != (project, digest):
        raise contract.CabinError(
            contract.Exit.APPROVAL,
            "That approval is of another candidate.",
            next=_again("approve", project, digest),
        )
    _check_times(approval)
    return approval


# --- What GitHub has ---------------------------------------------------------


def _noted(project: str, digest: str, warnings: list[str]) -> list[str]:
    """Return the commits that interrupted runs recorded, the newest first."""
    found = [
        record["data"].get("commit")
        for record in operations.unfinished(project, warnings)
        if record["command"] == "publish" and record["data"].get("hash") == digest
    ]
    return [sha for sha in reversed(found) if isinstance(sha, str)]


def _edited(pull: github.Pull, proposal: candidate.Proposal) -> list[dict[str, str]]:
    """Return what somebody changed on GitHub in the title and text."""

    def plain(text: str) -> str:
        return text.replace("\r\n", "\n").strip()

    return [
        {"field": name, "approved": approved, "on_github": there}
        for name, approved, there in (
            ("title", proposal.title, pull.title),
            ("text", proposal.body, pull.body),
        )
        if plain(approved) != plain(there)
    ]


@dataclass
class _Work:
    """One publish of an approved candidate to its repository."""

    ctx: contract.Context
    approved: candidate.Candidate
    approval: approvals.Approval
    hub: github.Repository
    bot: str

    @property
    def branch(self) -> str:
        """The branch, the same for every run of this candidate."""
        start = self.approved.digest[:_BRANCH_HASH]
        return f"cabin1/{self.approved.project}/{start}"

    def differences(self, commit: github.Commit | None) -> list[str]:
        """Say in what a commit is not the approved one, made by the app."""
        if commit is None:
            return ["existence"]
        wanted = self.approved
        checks = (
            ("files", commit.tree == wanted.tree),
            ("base commit", commit.parents == (wanted.commit,)),
            (
                "commit message",
                commit.message.rstrip("\n") == wanted.proposal.message.rstrip("\n"),
            ),
            (
                "author",
                (commit.author, commit.author_type) == (self.bot, "Bot")
                and commit.verified,
            ),
        )
        return [name for name, same in checks if not same]

    def look(self) -> tuple[str | None, github.Pull | None]:
        """Return branch commit and pull request that are there, or exit code 5."""
        head = self.hub.branch(self.branch)
        if head is not None:
            differ = self.differences(self.hub.commit(head))
            if differ:
                raise _conflict(
                    f"Branch {self.branch} on GitHub differs from the approval in "
                    f"{', '.join(differ)}; nothing was overwritten."
                )
        target = self.approved.proposal.branch
        found = [p for p in self.hub.pulls(self.branch) if p.head == self.branch]
        own = [p for p in found if p.author == self.bot]
        fitting = [p for p in own if p.base == target]
        if own and not fitting:
            raise _conflict(
                f"Pull request {own[-1].url} does not target the approved branch "
                f"{target}."
            )
        if not own and any(p.state == "open" and p.base == target for p in found):
            raise _conflict(
                f"A pull request from {self.branch} is open that the app did not open."
            )
        pull = max(fitting, key=lambda p: (p.state == "open", p.number), default=None)
        if pull is None:
            self.check_base()
            if head is None:
                self.check_room()
        return head, pull

    def check_base(self) -> None:
        """Give exit code 5 if the target branch does not hold the base commit.

        The pull request would hold commits that the owner was not shown.
        """
        target, base = self.approved.proposal.branch, self.approved.commit
        if self.hub.branch(target) is None or not self.hub.on_branch(base, target):
            raise _conflict(
                f"The base commit {base[:12]} is not on branch {target}, so the pull "
                "request would also hold commits that `approve` did not show. Seed "
                "the project again and submit."
            )

    def check_room(self) -> None:
        """Give exit code 5 if a branch is in the way of the name of ours."""
        for name in ("cabin1", f"cabin1/{self.approved.project}"):
            if self.hub.branch(name) is not None:
                raise _conflict(
                    f"A branch named {name} is in the repository, and Git cannot "
                    f"hold {self.branch} beside it; rename or delete it."
                )

    def write(
        self,
        send: Callable[_Wanted, _Made],
        *args: _Wanted.args,
        **kwargs: _Wanted.kwargs,
    ) -> _Made:
        """Write to GitHub, if the approval still holds."""
        _check_times(self.approval)
        self.ctx.changing()
        made = send(*args, **kwargs)
        self.ctx.did_change()
        return made

    def warn_if_unprotected(self) -> None:
        """Warn if the default branch is seen to have no rule (design 13).

        Branch protection is optional, so nothing here stops publishing.
        """
        try:
            name = self.hub.default_branch()
        except contract.CabinError as error:
            self.ctx.warn(
                "cabin1 could not check the protection of the default branch: "
                f"{error.message}"
            )
            return
        if not self.hub.requires_pull_request(name):
            self.ctx.warn(
                "cabin1 sees no ruleset that requires a pull request on the default "
                f"branch {name}; `cabin1 setup branch-protection --repo NAME` can "
                "add one."
            )

    def commit(self) -> str:
        """Return the approved commit on GitHub, made now if there is none."""
        wanted = self.approved
        for sha in _noted(wanted.project, wanted.digest, self.ctx.warnings):
            if not self.differences(self.hub.commit(sha)):
                return sha
        base = self.hub.tree_of(wanted.commit)
        entries: list[tuple[str, str, str | None]] = []
        sent: set[str] = set()
        with candidate.blobs(wanted) as read:
            for change in wanted.changes:
                if change.status == "deleted":
                    entries.append((change.path, "100644", None))
                    continue
                if change.blob not in sent:
                    stored = self.write(self.hub.create_blob, read(change.blob))
                    if stored != change.blob:
                        raise _refused(f"GitHub stored {change.path!r} differently.")
                    sent.add(change.blob)
                entries.append((change.path, change.mode, change.blob))
        tree = self.write(self.hub.create_tree, base, entries) if entries else base
        if tree != wanted.tree:
            raise _refused(
                "GitHub built another tree than the approved one; no commit was made."
            )
        sha = self.write(
            self.hub.create_commit, wanted.proposal.message, tree, wanted.commit
        )
        differ = self.differences(self.hub.commit(sha))
        if differ:
            raise _refused(
                "The commit that GitHub made is not a signed one of the app as "
                f"approved ({', '.join(differ)}); no branch was made."
            )
        return sha

    def publish(self) -> dict[str, Any]:
        """Do what is missing and record each step."""
        head, pull = self.look()
        found = pull
        if pull is None:
            # Publishing starts; the passphrase may have taken a while.
            _check_times(self.approval)
            if self.approval.used_s is None:
                self.ctx.changing()
                self.approval = approvals.mark_used(self.approval)
                self.ctx.did_change()
        project, proposal = self.approved.project, self.approved.proposal
        sandbox = contract.sandbox_name(project)
        with operations.operation(self.ctx, project, sandbox, None) as record:
            record.note(hash=self.approved.digest)
            # With a pull request there is nothing to make, also no new branch
            # after a merge deleted it.
            commit = head if head is not None or pull is not None else self.commit()
            if commit is not None:
                record.note(commit=commit)
            record.step("commit")
            if head is None and pull is None and commit is not None:
                self.write(self.hub.create_branch, self.branch, commit)
            record.step("branch")
            if pull is None:
                pull = self.write(
                    self.hub.create_pull,
                    self.branch,
                    proposal.branch,
                    proposal.title,
                    proposal.body,
                )
            record.step("pull")
        self.warn_if_unprotected()
        differences = [] if found is None else _edited(found, proposal)
        if differences:
            names = " and ".join(one["field"] for one in differences)
            self.ctx.warn(
                f"The {names} of the pull request was edited on GitHub; the edit "
                "is left in place."
            )
        if found is not None and found.state != "open":
            self.ctx.warn(f"Pull request {found.number} is {found.state} already.")
        if found is not None and head is None:
            self.ctx.warn(f"Branch {self.branch} is gone; it was not made again.")
        return {
            "branch": self.branch,
            "commit": commit,
            "pull_request": {
                "number": pull.number,
                "url": pull.url,
                "state": pull.state,
            },
            "differences": differences,
        }


# --- The command -------------------------------------------------------------


def _send(
    ctx: contract.Context, project: str, digest: str, passphrase: bytes
) -> dict[str, Any]:
    """Check everything on the host, then publish with a token of the app."""
    approval = _approval(project, digest, ctx.warnings)
    approved = candidate.load(project, digest, ctx.warnings)
    owner, name = github.repository(approved.url)
    app = github.load_app(owner, ctx.warnings)
    app = dataclasses.replace(app, passphrase=passphrase)
    # From here on the key is used and GitHub is reached.
    jwt = github.app_jwt(app)
    where = github.installation(app, jwt, owner, name)
    token = github.access_token(where, jwt, owner, name, ctx.warnings)
    try:
        hub = github.Repository(owner, name, token)
        work = _Work(ctx, approved, approval, hub, where.bot)
        done = work.publish()
    finally:
        github.revoke(token, ctx.warnings)
    return {
        "project": project,
        "hash": digest,
        "repository": f"{owner}/{name}",
        **done,
    }


def _audit(
    ctx: contract.Context, code: contract.Exit, detail: Mapping[str, Any]
) -> None:
    if ctx.changed is not contract.Changed.NO:
        project = ctx.args["project"]
        state.audit("publish", project, code, ctx.changed, detail)


def _publish(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    digest: str = ctx.args["hash"]
    descriptor = ctx.args["passphrase_fd"]
    if descriptor is None:
        # First of all: the owner has nothing to type ahead of this prompt, and
        # what is typed at it is not shown.
        passphrase = github.ask_passphrase()
    else:
        # Read before anything is opened that could take its number.
        passphrase = github.read_passphrase(descriptor)
    presence.require(f"publish candidate {digest[:12]} of project {project} to GitHub")
    repeat = _again("publish", project, digest)
    lock = contract.paths().locks / f"publish-{digest}.lock"
    with locks.file_lock(lock) as got:
        if not got:
            raise contract.CabinError(
                contract.Exit.CONFLICT,
                "Another publish of this candidate is running.",
                next=repeat,
                retryable=True,
            )
        try:
            done = _send(ctx, project, digest, passphrase)
        except contract.CabinError as error:
            if error.retryable:
                error.next = repeat
            _audit(ctx, error.code, {"hash": digest})
            raise
    detail = {name: done[name] for name in ("hash", "repository", "branch", "commit")}
    detail["pull_request"] = done["pull_request"]["number"]
    _audit(ctx, contract.Exit.OK, detail)
    return done


def _check(args: Mapping[str, Any]) -> str | None:
    if not re.fullmatch(_HASH, args["hash"]):
        return "Invalid input: --hash is the full candidate hash, as submit prints it."
    return None


COMMANDS = (
    approvals.hash_command(
        "publish",
        _publish,
        lock=contract.Lock.NONE,
        steps=("commit", "branch", "pull"),
        check=_check,
        extra=(github.PASSPHRASE_FD,),
    ),
)
