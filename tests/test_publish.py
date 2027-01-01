"""Tests of ``publish`` (unit P4, design 13): T-22 to T-24, T-37, T-52, T-65.

A real candidate is built from a throwaway repository and published to a
scripted GitHub. The approval record of unit P3 and the passphrase prompt are
replaced; no network, no key of an app. Names of accounts are made up.
"""

# One file on purpose: unit P4 owns these tests only.
# pylint: disable=too-many-lines
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import unittest
from collections.abc import Iterator
from typing import Any
from unittest import mock

from kit import jsoncheck
from test_candidate import PROJECT, CandidateCase, Entry, symlink
from test_github import (
    BOT,
    GOOD_PERMISSIONS,
    NAME,
    OWNER,
    Killed,
    ScriptedGitHub,
    configure,
)

from cabin1 import (
    approvals,
    candidate,
    contract,
    github,
    locks,
    operations,
    presence,
    publish,
    state,
)

URL = f"https://github.com/{OWNER}/{NAME}.git"
NOW = 1_800_000_000
HOUR = 3600
DAY = 24 * HOUR


class Clock(contract.Clock):
    """A clock that stands until a test moves it."""

    def __init__(self) -> None:
        self.value = float(NOW)

    def now(self) -> float:
        return self.value


class Approvals:
    """The records of unit P3, as its interface describes them."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.records: dict[str, approvals.Approval] = {}
        self.tampered: set[str] = set()
        self.marked = 0

    def approve(self, digest: str, project: str = PROJECT) -> None:
        """Store what ``approve`` would sign now."""
        now = int(self.clock.now())
        self.records[digest] = approvals.Approval(
            project, digest, "nonce", now + HOUR, now + DAY
        )

    def refused(self) -> contract.CabinError:
        """The error of a record that is not there or not signed."""
        return contract.CabinError(
            contract.Exit.APPROVAL, "Not approved.", next=contract.ASK_OWNER
        )

    def load(
        self, project: str, digest: str, warnings: list[str]
    ) -> approvals.Approval:
        """Return a record whose signature is right."""
        del project, warnings
        if digest not in self.records or digest in self.tampered:
            raise self.refused()
        return self.records[digest]

    def mark_used(self, approval: approvals.Approval) -> approvals.Approval:
        """Note the first start."""
        stored = self.records[approval.candidate]
        if stored.used_s is None:
            self.marked += 1
            stored = dataclasses.replace(stored, used_s=int(self.clock.now()))
            self.records[approval.candidate] = stored
        return stored


@dataclasses.dataclass
class Ran:
    """The end of one ``publish``."""

    code: int
    data: dict[str, Any]


# pylint: disable-next=too-many-instance-attributes  # the parts of one publish
class PublishCase(CandidateCase):
    """An approved candidate of a repository on a scripted GitHub."""

    def setUp(self) -> None:
        super().setUp()
        self.register(URL)
        self.made = self.build(
            {"src/app.py": b"print('three')\n", "new/file.txt": b"new\n"},
            drop=("src/old.py",),
            extra=[
                Entry("./tool.sh", b"#!/bin/sh\n", 0o755),
                symlink("./other", "new/file.txt"),
            ],
        )
        candidate.save(self.made)
        self.branch = f"cabin1/{PROJECT}/{self.made.digest[:12]}"
        configure()
        self.hub = ScriptedGitHub(self.root, self.source)
        self.clock = Clock()
        self.approvals = Approvals(self.clock)
        self.real_require = presence.require
        self.asked: list[str] = []
        self.signed: list[bytes] = []
        self.patch(contract, "CLOCK", self.clock)
        self.patch(github, "send", self.hub.send)
        self.passphrases: list[bytes | None] = []
        # For each time it was typed, how often presence had been asked.
        self.typed_after: list[int] = []
        self.patch(github, "ask_passphrase", self.type_passphrase)
        self.patch(github, "sign", self.sign)
        self.patch(presence, "require", self.asked.append)
        self.patch(approvals, "load", self.approvals.load)
        self.patch(approvals, "mark_used", self.approvals.mark_used)

    def patch(self, target: object, name: str, value: object) -> None:
        """Replace a name for this test."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def type_passphrase(self) -> bytes:
        """Stand for the owner typing at the prompt of cabin1."""
        self.typed_after.append(len(self.asked))
        return b"typed-at-the-prompt"

    def sign(
        self, key: bytes, message: bytes, passphrase: bytes | None = None
    ) -> bytes:
        """Stand for openssl."""
        del key
        self.passphrases.append(passphrase)
        self.signed.append(message)
        return b"signature"

    def approve(self) -> None:
        """Approve the candidate now."""
        self.approvals.approve(self.made.digest)

    def publish(
        self, digest: str = "", project: str = PROJECT, extra: tuple[str, ...] = ()
    ) -> Ran:
        """Run ``cabin1 publish`` and check its one JSON object."""
        argv = ["publish", "--project", project, "--hash", digest or self.made.digest]
        argv += extra
        registry = contract.Registry.of(publish.COMMANDS)
        out = io.StringIO()
        with contextlib.redirect_stderr(io.StringIO()):
            code = contract.main(argv, registry=registry, out=out)
        data = jsoncheck.check(out.getvalue(), code, registry)
        return Ran(code, data)

    def good(self) -> dict[str, Any]:
        """Publish and expect success."""
        ran = self.publish()
        self.assertEqual(ran.code, 0, ran.data)
        return ran.data

    def nothing_published(self) -> None:
        """No branch and no pull request beside what there was."""
        self.assertEqual(list(self.hub.branches()), ["main"])
        self.assertEqual(self.hub.pulls, [])

    def published_once(self) -> None:
        """One branch and one pull request."""
        self.assertEqual(sorted(self.hub.branches()), [self.branch, "main"])
        self.assertEqual(len(self.hub.pulls), 1)

    def refused_locally(self, code: contract.Exit, digest: str = "") -> Ran:
        """Expect a refusal before GitHub or the passphrase is reached."""
        ran = self.publish(digest)
        self.assertEqual(ran.code, code, ran.data)
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.signed, [])
        self.assertEqual(self.approvals.marked, 0)
        self.assertEqual(ran.data["changed"], "no")
        return ran

    def records(self) -> list[contract.OperationRecord]:
        """Return the unfinished operation records."""
        return operations.unfinished(PROJECT, [])

    def only_record(self) -> contract.OperationRecord:
        """Return the one unfinished record."""
        found = self.records()
        self.assertEqual(len(found), 1)
        return found[0]

    def only_entry(self) -> contract.AuditEntry:
        """Return the one line of the audit log."""
        found = state.read_audit(PROJECT, [])
        self.assertEqual(len(found), 1)
        return found[0]

    @contextlib.contextmanager
    def stopped_at_step(self, name: str) -> Iterator[None]:
        """Kill the command right after it recorded a step."""
        step = contract.Context.step

        def stop(ctx: contract.Context, reached: str) -> None:
            step(ctx, reached)
            if reached == name:
                raise Killed()

        with mock.patch.object(contract.Context, "step", stop):
            yield


class Command(PublishCase):
    """The description of the command and its input."""

    def test_described(self) -> None:
        """Owner-only, no project lock, three steps."""
        self.assertEqual(len(publish.COMMANDS), 1)
        command = publish.COMMANDS[0]
        self.assertTrue(command.owner_only)
        self.assertEqual(command.lock, contract.Lock.NONE)
        self.assertEqual(command.steps, ("commit", "branch", "pull"))
        self.assertFalse(isinstance(command.handler, contract.Stub))

    def test_hash_is_the_full_one(self) -> None:
        """Anything else is invalid input (T-25)."""
        self.approve()
        for text in ("x", self.made.digest[:12], self.made.digest.upper()):
            with self.subTest(text=text):
                self.refused_locally(contract.Exit.INVALID, text)

    def test_presence_comes_first(self) -> None:
        """An agent gets 9 and nothing is looked at (T-24)."""
        self.approve()

        def refuse(action: str) -> None:
            del action
            raise contract.CabinError(
                contract.Exit.APPROVAL, "No owner.", next=contract.ASK_OWNER
            )

        with mock.patch.object(presence, "require", refuse):
            with mock.patch.object(approvals, "load") as load:
                self.refused_locally(contract.Exit.APPROVAL)
        load.assert_not_called()

    def test_without_terminal(self) -> None:
        """With the real presence check an agent cannot pass (T-24)."""
        self.approve()
        with mock.patch.object(presence, "require", self.real_require):
            with mock.patch.object(presence, "terminal", lambda: False):
                self.refused_locally(contract.Exit.APPROVAL)

    def test_owner_is_told_what_happens(self) -> None:
        """The presence check names project and candidate."""
        self.approve()
        self.good()
        self.assertEqual(len(self.asked), 1)
        action = self.asked[0]
        self.assertIn(PROJECT, action)
        self.assertIn(self.made.digest[:12], action)


class Publishing(PublishCase):
    """An approved publish (T-23)."""

    def test_commit_branch_and_pull_request(self) -> None:
        """The approved tree on the base commit, pushed to a new branch."""
        self.approve()
        data = self.good()
        self.published_once()
        head = self.hub.branches()[self.branch]
        tree, parents, message = self.hub.read_commit(head)
        self.assertEqual(tree, self.made.tree)
        self.assertEqual(parents, [self.made.commit])
        self.assertEqual(message, self.made.proposal.message)
        pull = self.hub.pulls[0]
        self.assertEqual(pull["head"]["ref"], self.branch)
        self.assertEqual(pull["base"]["ref"], "main")
        self.assertEqual(pull["title"], self.made.proposal.title)
        self.assertEqual(pull["body"], self.made.proposal.body)
        self.assertEqual(data["branch"], self.branch)
        self.assertEqual(data["commit"], head)
        self.assertEqual(data["repository"], f"{OWNER}/{NAME}")
        self.assertEqual(data["hash"], self.made.digest)
        self.assertEqual(
            data["pull_request"],
            {"number": 1, "url": pull["html_url"], "state": "open"},
        )
        self.assertEqual(data["differences"], [])
        self.assertEqual(data["changed"], "yes")

    def test_commit_of_the_app(self) -> None:
        """No author or committer is given (D-10); the branch is only created."""
        self.approve()
        self.good()
        sent = {path: body for method, path, _, body in self.hub.calls if body}
        prefix = f"/repos/{OWNER}/{NAME}"
        self.assertEqual(
            sorted(sent[f"{prefix}/git/commits"]), ["message", "parents", "tree"]
        )
        self.assertEqual(
            sorted(sent[f"{prefix}/git/refs"]), ["ref", "sha"]
        )  # no "force"
        methods = {method for method, *_ in self.hub.calls}
        self.assertLessEqual(methods, {"GET", "POST", "DELETE"})

    def test_one_passphrase_and_a_revoked_token(self) -> None:
        """One signature for the app, one token, useless afterwards."""
        self.approve()
        self.good()
        self.assertEqual(len(self.signed), 1)
        self.assertEqual(len(self.hub.tokens), 1)
        self.assertEqual(self.hub.revoked, self.hub.tokens)
        self.assertEqual(self.approvals.marked, 1)
        self.assertEqual(self.records(), [])

    def test_audit_without_secrets(self) -> None:
        """The audit log says what went out, and holds no token."""
        self.approve()
        ran = self.publish()
        entry = self.only_entry()
        self.assertEqual((entry["command"], entry["exit_code"]), ("publish", 0))
        self.assertEqual(entry["detail"]["hash"], self.made.digest)
        self.assertEqual(entry["detail"]["commit"], ran.data["commit"])
        written = json.dumps([entry, ran.data])
        self.assertNotIn(self.hub.tokens[0], written)


class Approval(PublishCase):
    """T-22 and T-37: nothing goes out without a fitting approval."""

    def test_none(self) -> None:
        """Without approval 9."""
        self.refused_locally(contract.Exit.APPROVAL)

    def test_another_hash(self) -> None:
        """The approval of one candidate does not publish another."""
        self.approve()
        self.refused_locally(contract.Exit.APPROVAL, "a" * 64)

    def test_approval_of_another(self) -> None:
        """A record that names another candidate or project is refused."""
        self.approve()
        record = self.approvals.records[self.made.digest]
        for other in (
            dataclasses.replace(record, candidate="b" * 64),
            dataclasses.replace(record, project="t-2"),
        ):
            with self.subTest(record=other):
                self.approvals.records[self.made.digest] = other
                self.refused_locally(contract.Exit.APPROVAL)

    def test_start_time_passed(self) -> None:
        """Publishing that did not begin in time needs a new approval."""
        self.approve()
        self.clock.value += HOUR
        ran = self.refused_locally(contract.Exit.APPROVAL)
        self.assertEqual(
            ran.data["next"],
            f"cabin1 approve --project {PROJECT} --hash {self.made.digest} --json",
        )

    def test_finish_time_passed(self) -> None:
        """After the finish time nothing happens, also if it had started."""
        self.approve()
        record = self.approvals.records[self.made.digest]
        self.approvals.records[self.made.digest] = dataclasses.replace(
            record, used_s=NOW
        )
        self.clock.value += DAY
        self.refused_locally(contract.Exit.APPROVAL)

    def test_start_note_after_the_start_time(self) -> None:
        """A note that says it began too late is not believed."""
        self.approve()
        record = self.approvals.records[self.made.digest]
        self.approvals.records[self.made.digest] = dataclasses.replace(
            record, used_s=NOW + HOUR + 60
        )
        self.clock.value += 2 * HOUR
        self.refused_locally(contract.Exit.APPROVAL)

    def test_start_time_passes_at_the_passphrase(self) -> None:
        """The time is looked at again when publishing really starts."""
        self.approve()

        def slow(key: bytes, message: bytes, given: bytes | None = None) -> bytes:
            self.clock.value += HOUR
            return self.sign(key, message, given)

        with mock.patch.object(github, "sign", slow):
            ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.assertEqual(self.hub.writes(), [])
        self.assertEqual(self.approvals.marked, 0)
        self.assertEqual(self.hub.revoked, self.hub.tokens)
        self.nothing_published()

    def test_finish_time_passes_on_the_way(self) -> None:
        """No write after the finish time; a new approval goes on."""
        self.approve()
        send = self.hub.send

        def slow(
            method: str, path: str, token: str, body: bytes | None
        ) -> github.Reply:
            reply = send(method, path, token, body)
            if path.endswith("/git/commits") and method == "POST":
                self.clock.value += DAY
            return reply

        with mock.patch.object(github, "send", slow):
            ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.assertEqual(ran.data["changed"], "yes")
        self.nothing_published()
        self.approve()
        self.good()
        self.published_once()

    def test_changed_texts(self) -> None:
        """A changed message, title or text no longer gives the hash (T-37)."""
        self.approve()
        path = contract.paths().candidates / PROJECT / self.made.digest
        original = (path / "candidate.json").read_text("utf-8")
        for name in ("message", "title", "body"):
            with self.subTest(name=name):
                record = json.loads(original)
                record[name] += " and more"
                (path / "candidate.json").write_text(json.dumps(record), "utf-8")
                self.refused_locally(contract.Exit.APPROVAL)

    def test_no_candidate(self) -> None:
        """An approved candidate that is gone gives 4."""
        self.approve()
        candidate.remove(PROJECT, self.made.digest)
        self.refused_locally(contract.Exit.NOT_FOUND)


class Resuming(PublishCase):
    """T-52: interrupted after each step, and run again."""

    def interrupted(self) -> None:
        """Check that the run was cut off and left its record."""
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.ERROR, ran.data)
        self.assertEqual([r["command"] for r in self.records()], ["publish"])

    def finished(self) -> None:
        """Publish again and check that there is one of everything."""
        self.good()
        self.published_once()
        self.assertEqual(self.records(), [])
        self.assertEqual(self.approvals.marked, 1)

    def test_github_has_done_it(self) -> None:
        """Killed after GitHub did a step and before cabin1 noted it."""
        for kind in ("blob", "tree", "commit", "branch", "pull"):
            with self.subTest(kind=kind):
                self.hub = ScriptedGitHub(self.root / kind, self.source)
                self.patch(github, "send", self.hub.send)
                self.approve()
                self.approvals.marked = 0
                self.hub.stop_after = kind
                self.interrupted()
                self.finished()

    def test_cabin1_has_noted_it(self) -> None:
        """Killed after each recorded step; between start and finish time."""
        for name in ("commit", "branch", "pull"):
            for later in (0, 2 * HOUR):
                with self.subTest(step=name, later=later):
                    folder = self.root / f"{name}-{later}"
                    self.hub = ScriptedGitHub(folder, self.source)
                    self.patch(github, "send", self.hub.send)
                    self.clock.value = NOW
                    self.approve()
                    self.approvals.marked = 0
                    with self.stopped_at_step(name):
                        self.interrupted()
                    self.clock.value += later
                    self.finished()
                    commits = self.hub.writes().count("git/commits")
                    self.assertEqual(commits, 1)

    def test_step_is_recorded(self) -> None:
        """The record says which step is done, and keeps the commit."""
        self.approve()
        with self.stopped_at_step("branch"):
            self.interrupted()
        record = self.only_record()
        self.assertEqual(record["step"], "branch")
        self.assertEqual(record["data"]["hash"], self.made.digest)
        self.assertEqual(record["data"]["commit"], self.hub.branches()[self.branch])

    def test_noted_commit_is_checked(self) -> None:
        """A commit of a record is used only if it is the approved one."""
        self.approve()
        with self.stopped_at_step("commit"):
            self.interrupted()
        record = self.only_record()
        other = self.hub.commit_object(
            "other", self.made.tree, [self.made.commit], BOT, True
        )
        record["data"]["commit"] = other
        path = contract.paths().operation(PROJECT, record["id"])
        state.write_record(path, record)
        self.good()
        self.assertNotEqual(self.hub.branches()[self.branch], other)

    def test_finished_again(self) -> None:
        """Repeating returns the pull request and changes nothing."""
        self.approve()
        first = self.good()
        self.hub.calls.clear()
        self.clock.value += 2 * HOUR
        again = self.good()
        self.assertEqual(again["pull_request"], first["pull_request"])
        self.assertEqual(again["commit"], first["commit"])
        self.assertEqual(again["changed"], "no")
        self.assertEqual(self.hub.writes(), [])
        self.published_once()

    def test_merged_and_branch_deleted(self) -> None:
        """A branch that was deleted after the merge is not made again."""
        self.approve()
        self.good()
        self.hub.pulls[0].update(state="closed", merged_at="2027-01-01T00:00:00Z")
        self.hub.git("update-ref", "-d", f"refs/heads/{self.branch}")
        self.hub.calls.clear()
        data = self.good()
        self.assertEqual(data["pull_request"]["state"], "merged")
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.hub.writes(), [])
        self.assertNotIn(self.branch, self.hub.branches())

    def test_after_expiry_with_a_new_approval(self) -> None:
        """A new approval finishes what an old one began."""
        self.approve()
        with self.stopped_at_step("branch"):
            self.interrupted()
        self.clock.value += DAY
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL)
        self.approve()
        self.approvals.marked = 0
        self.finished()


class ExistingRepository(PublishCase):
    """A repository that has its own history, branches and rules."""

    def retarget(self, branch: str) -> None:
        """Approve the candidate for another target branch that GitHub has."""
        self.made = self.build(
            {"src/app.py": b"print('three')\n"},
            proposal=self.proposal(branch=branch),
        )
        candidate.save(self.made)
        self.branch = f"cabin1/{PROJECT}/{self.made.digest[:12]}"
        self.hub.git("update-ref", f"refs/heads/{branch}", self.made.commit)
        self.approve()

    def test_only_a_new_branch_is_written(self) -> None:
        """A default branch of another name moved on; nothing there changes."""
        self.retarget("trunk")
        tree = f"{self.made.commit}^{{tree}}"
        later = self.hub.commit_object(
            "later", tree, [self.made.commit], "someone", False
        )
        self.hub.git("update-ref", "refs/heads/trunk", later)
        self.hub.git("update-ref", "refs/heads/release/1", self.made.commit)
        before = self.hub.branches()
        self.good()
        after = self.hub.branches()
        self.assertEqual({name: after[name] for name in before}, before)
        self.assertEqual(set(after) - set(before), {self.branch})
        self.assertEqual(self.hub.pulls[0]["base"]["ref"], "trunk")
        head = after[self.branch]
        self.assertEqual(self.hub.read_commit(head)[1], [self.made.commit])
        for method, path, _, payload in self.hub.calls:
            # No call moves or removes a branch, merges, or makes a repository.
            self.assertIn(method, ("GET", "POST", "DELETE"), path)
            if method == "DELETE":
                self.assertEqual(path, "/installation/token")
            if method == "POST" and path.endswith("/git/refs"):
                self.assertEqual(payload["ref"], f"refs/heads/{self.branch}")
            self.assertNotIn(path, ("/user/repos",))
            self.assertNotRegex(path, r"^/orgs/|/merges$|/merge$")

    def test_a_branch_in_the_way_of_the_name(self) -> None:
        """Git cannot hold cabin1/... beside a branch cabin1 or cabin1/PROJECT."""
        self.approve()
        for name in ("cabin1", f"cabin1/{PROJECT}"):
            with self.subTest(name=name):
                self.hub.git("update-ref", f"refs/heads/{name}", self.made.commit)
                ran = self.publish()
                self.assertEqual(ran.code, contract.Exit.CONFLICT, ran.data)
                self.assertIn(f"A branch named {name} ", ran.data["message"])
                self.assertEqual(ran.data["changed"], "no")
                self.assertEqual(self.approvals.marked, 0)
                self.assertEqual(sorted(self.hub.branches()), [name, "main"])
                self.hub.git("update-ref", "-d", f"refs/heads/{name}")

    def test_a_rule_that_refuses_the_branch(self) -> None:
        """What GitHub says is passed on; publish goes on once it is lifted."""
        self.approve()
        said = json.dumps({"message": "Repository rule violations found"}).encode()
        self.hub.answers["branch"] = github.Reply(422, {}, said)
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.REFUSED, ran.data)
        self.assertIn("rule violations", ran.data["message"])
        self.assertEqual(list(self.hub.branches()), ["main"])
        del self.hub.answers["branch"]
        self.good()
        self.published_once()


class PassphraseOfADescriptor(PublishCase):
    """``--passphrase-fd``: a password manager gives the passphrase (GD-5)."""

    def given(self, content: bytes) -> tuple[str, str]:
        """Return the option with a descriptor that holds this."""
        reading, writing = os.pipe()
        os.write(writing, content)
        os.close(writing)
        return "--passphrase-fd", str(reading)

    def test_it_is_handed_on_and_presence_is_still_asked(self) -> None:
        """One line, without its end."""
        self.approve()
        ran = self.publish(extra=self.given(b"from-a-manager\r\nmore\n"))
        self.assertEqual(ran.code, 0, ran.data)
        self.assertEqual(self.passphrases, [b"from-a-manager"])
        self.assertEqual(self.typed_after, [])
        self.assertEqual(len(self.asked), 1)
        self.published_once()

    def test_without_the_option_it_is_typed_first(self) -> None:
        """Before Touch ID and anything slow, so that nothing typed is shown."""
        self.approve()
        self.good()
        self.assertEqual(self.typed_after, [0])
        self.assertEqual(self.passphrases, [b"typed-at-the-prompt"])

    def test_what_cannot_be_used(self) -> None:
        """Exit code 2, and nothing is published."""
        self.approve()
        for name, extra in (
            ("a standard stream", ("--passphrase-fd", "0")),
            ("not open", ("--passphrase-fd", "987")),
            ("empty", self.given(b"\n")),
            ("too long", self.given(b"x" * 300 + b"\n")),
            # openssl would stop reading at the zero byte.
            ("a zero byte", self.given(b"a\x00long-enough-phrase\n")),
        ):
            with self.subTest(name=name):
                ran = self.publish(extra=extra)
                self.assertEqual(ran.code, 2, ran.data)
                self.assertEqual(self.passphrases, [])
                self.nothing_published()


class BaseOnTheTarget(PublishCase):
    """The pull request holds nothing that ``approve`` did not show."""

    def test_the_target_branch_was_rewritten(self) -> None:
        """Exit code 5 before anything is written."""
        self.approve()
        tree = f"{self.made.commit}^{{tree}}"
        other = self.hub.commit_object("rewritten", tree, [], "someone", False)
        self.hub.git("update-ref", "refs/heads/main", other)
        ran = self.publish()
        self.assertEqual((ran.code, ran.data["changed"]), (5, "no"), ran.data)
        self.assertIn("is not on branch main", ran.data["message"])
        self.nothing_published()

    def test_the_target_branch_moved_on(self) -> None:
        """The base commit is still on it, so it is published."""
        self.approve()
        tree = f"{self.made.commit}^{{tree}}"
        later = self.hub.commit_object(
            "later", tree, [self.made.commit], "someone", False
        )
        self.hub.git("update-ref", "refs/heads/main", later)
        self.good()
        self.published_once()


class UnprotectedDefaultBranch(PublishCase):
    """Branch protection is optional; publish says when it sees none."""

    def warnings_of_publish(self) -> list[str]:
        """Publish and return the warnings that name the default branch."""
        self.approve()
        data = self.good()
        self.published_once()
        return [one for one in data["warnings"] if "default branch" in one]

    def test_protected_gives_no_warning(self) -> None:
        """A ruleset requires a pull request."""
        self.assertEqual(self.warnings_of_publish(), [])

    def test_no_rule(self) -> None:
        """Warned, not refused; also for a default branch not called main."""
        self.hub.default_branch = "trunk"
        self.hub.rules = [{"type": "non_fast_forward"}]
        found = self.warnings_of_publish()
        self.assertEqual(len(found), 1)
        self.assertIn("default branch trunk", found[0])

    def test_rules_that_cannot_be_read(self) -> None:
        """A private repository on a free plan answers 403; still published."""
        self.hub.rules_status = 403
        self.assertEqual(len(self.warnings_of_publish()), 1)

    def test_the_repository_cannot_be_read(self) -> None:
        """Publishing is done already; only the check is missing."""
        self.approve()
        send = self.hub.send

        def fail(
            method: str, path: str, token: str, body: bytes | None
        ) -> github.Reply:
            if path == f"/repos/{OWNER}/{NAME}":
                return self.hub.reply(500, message="broken")
            return send(method, path, token, body)

        self.patch(github, "send", fail)
        data = self.good()
        self.published_once()
        self.assertTrue([one for one in data["warnings"] if "could not" in one])


class Different(PublishCase):
    """T-65: what was changed on the host or on GitHub."""

    def begun(self, step: str = "branch") -> None:
        """Publish up to a step."""
        self.approve()
        with self.stopped_at_step(step):
            self.publish()
        self.hub.calls.clear()

    def test_host_record_extends_nothing(self) -> None:
        """Times written into a record on the host count for nothing."""
        self.begun()
        record = self.only_record()
        record["data"].update(start_s=NOW + 10 * DAY, finish_s=NOW + 10 * DAY)
        state.write_record(contract.paths().operation(PROJECT, record["id"]), record)
        self.clock.value += DAY
        self.signed.clear()
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.assertEqual((self.signed, self.hub.calls), ([], []))

    def test_edited_approval(self) -> None:
        """An approval record that no longer carries its signature gives 9."""
        self.begun()
        self.approvals.tampered.add(self.made.digest)
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.assertEqual(self.hub.calls, [])

    def moved_branch(self, sha: str, pulls: bool) -> None:
        """Put another commit on the branch and expect it to stay."""
        self.hub.git("update-ref", f"refs/heads/{self.branch}", sha)
        self.hub.pulls.clear()
        if pulls:
            self.hub.open_pull(self.branch, "main", "t", "b")
        self.hub.calls.clear()
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.CONFLICT, ran.data)
        self.assertEqual(self.hub.writes(), [])
        self.assertEqual(self.hub.branches()[self.branch], sha)

    def test_changed_branch(self) -> None:
        """Another commit on the branch gives 5 and stays as it is."""
        base = self.made.commit
        message, tree = self.made.proposal.message, self.made.tree
        others = {
            "files": (message, f"{base}^{{tree}}", [base], BOT, True),
            "base": (message, tree, [], BOT, True),
            "message": ("other", tree, [base], BOT, True),
            "author": (message, tree, [base], "someone", True),
            "another app": (message, tree, [base], "another-app[bot]", True),
            "not signed": (message, tree, [base], BOT, False),
        }
        self.begun()
        for what, fields in others.items():
            for pulls in (False, True):
                with self.subTest(what=what, pull_request=pulls):
                    self.moved_branch(self.hub.commit_object(*fields), pulls)

    def test_edited_pull_request(self) -> None:
        """An edit of title or text is reported and kept."""
        self.approve()
        self.good()
        self.hub.pulls[0].update(title="Edited title", body="Edited text")
        self.hub.calls.clear()
        data = self.good()
        self.assertEqual(
            data["differences"],
            [
                {
                    "field": "title",
                    "approved": self.made.proposal.title,
                    "on_github": "Edited title",
                },
                {
                    "field": "text",
                    "approved": self.made.proposal.body,
                    "on_github": "Edited text",
                },
            ],
        )
        self.assertTrue(data["warnings"])
        self.assertEqual(self.hub.writes(), [])
        self.assertEqual(self.hub.pulls[0]["title"], "Edited title")

    def test_line_ends_of_the_web_page(self) -> None:
        """Other line ends alone are no edit."""
        self.approve()
        self.good()
        self.hub.pulls[0]["body"] = self.made.proposal.body + "\r\n"
        self.assertEqual(self.good()["differences"], [])

    def test_another_target_branch(self) -> None:
        """A pull request of the app into another branch gives 5."""
        self.begun()
        self.hub.open_pull(self.branch, "release", "t", "b")
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.CONFLICT, ran.data)
        self.assertEqual(self.hub.writes(), [])

    def test_pull_request_of_somebody_else(self) -> None:
        """A pull request that the app did not open is not taken for its own."""
        self.begun()
        self.hub.open_pull(self.branch, "main", "t", "b", login="someone")
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.CONFLICT, ran.data)
        self.assertEqual(self.hub.writes(), [])

    def test_one_at_a_time(self) -> None:
        """A second publish of the candidate waits for nobody and gets 5."""
        self.approve()
        lock = contract.paths().locks / f"publish-{self.made.digest}.lock"
        with locks.file_lock(lock) as got:
            self.assertTrue(got)
            ran = self.refused_locally(contract.Exit.CONFLICT)
        self.assertTrue(ran.data["retryable"])


class GitHubSaysNo(PublishCase):
    """What stops a publish on the side of GitHub."""

    def test_no_app_configured(self) -> None:
        """Exit code 3 and the place to put it."""
        self.approve()
        (github.app_folder(OWNER) / "app.json").unlink()
        ran = self.refused_locally(contract.Exit.PREREQUISITE)
        self.assertIn("app.json", ran.data["message"])

    def test_not_on_github(self) -> None:
        """A repository elsewhere cannot be published to."""
        url = str(self.source)
        self.register(url)
        made = self.build({"new.txt": b"x\n"})
        candidate.save(made)
        self.approvals.approve(made.digest)
        self.refused_locally(contract.Exit.PREREQUISITE, made.digest)

    def test_token_with_more_rights(self) -> None:
        """Nothing is written with a token that can do more."""
        self.approve()
        self.hub.permissions = {**GOOD_PERMISSIONS, "workflows": "write"}
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.REFUSED, ran.data)
        self.assertEqual(self.hub.writes(), [])
        self.assertEqual(self.approvals.marked, 0)
        self.assertEqual(self.hub.revoked, self.hub.tokens)

    def test_another_tree(self) -> None:
        """A tree that is not the approved one gets no commit."""
        self.approve()
        self.hub.wrong_tree = True
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.REFUSED, ran.data)
        self.assertNotIn("git/commits", self.hub.writes())
        self.nothing_published()

    def test_unsigned_commit(self) -> None:
        """A commit that GitHub did not sign gets no branch (D-10)."""
        self.approve()
        self.hub.sign_commits = False
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.REFUSED, ran.data)
        self.nothing_published()

    def test_refusal_is_passed_on(self) -> None:
        """What GitHub refuses, such as a workflow change, gives 8."""
        self.approve()
        said = json.dumps({"message": "refusing to update a workflow"}).encode()
        self.hub.answers["branch"] = github.Reply(422, {}, said)
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.REFUSED, ran.data)
        self.assertIn("workflow", ran.data["message"])
        self.assertEqual(self.hub.revoked, self.hub.tokens)
        entry = self.only_entry()
        self.assertEqual(entry["exit_code"], contract.Exit.REFUSED)

    def test_temporary_failure(self) -> None:
        """Exit code 10, and publishing again finishes it."""
        self.approve()
        self.hub.answers["pull"] = github.Reply(502, {}, b"")
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.TEMPORARY, ran.data)
        self.assertTrue(ran.data["retryable"])
        self.assertEqual(
            ran.data["next"],
            f"cabin1 publish --project {PROJECT} --hash {self.made.digest} --json",
        )
        del self.hub.answers["pull"]
        self.good()
        self.published_once()


if __name__ == "__main__":
    unittest.main()
