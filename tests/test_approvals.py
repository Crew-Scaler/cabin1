"""Tests of the record of an owner's approval (unit P3, design 13).

The signatures are made and checked by the real program with a software key
made for the test; ``test_presence`` sets that up. The approval key of the
owner is never used.
"""

from __future__ import annotations

import json
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from test_presence import Base, make_key

from cabin1 import approvals, contract, presence, state

PROJECT = "t-1"
DIGEST = "ab" * 32
OTHER = "cd" * 32
NOW = 1_800_000_000


class FixedClock(contract.Clock):
    """A clock that shows what the test sets."""

    def __init__(self) -> None:
        self.moment = NOW + 0.75

    def now(self) -> float:
        """The set time."""
        return self.moment


class ApprovalCase(Base):
    """A state folder with a test key, and a clock."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = FixedClock()
        self.patch(contract, "CLOCK", self.clock)
        self.warnings: list[str] = []

    def record(self, digest: str = DIGEST, project: str = PROJECT) -> Path:
        """Return the file of an approval."""
        return contract.paths().approvals / project / f"{digest}.json"

    def stored(self) -> dict[str, Any]:
        """Return what is stored."""
        found: dict[str, Any] = json.loads(self.record().read_text("utf-8"))
        return found

    def put(self, **changed: Any) -> None:
        """Change the stored record behind cabin1's back."""
        self.record().write_text(json.dumps({**self.stored(), **changed}), "utf-8")

    def no_approval(self, project: str = PROJECT, digest: str = DIGEST) -> None:
        """Expect that ``load`` finds no approval: exit code 9."""
        self.refused(lambda: approvals.load(project, digest, self.warnings))

    def denied(self, call: Any) -> contract.CabinError:
        """Return the error of a call that must give exit code 9."""
        with self.assertRaises(contract.CabinError) as caught:
            call()
        self.assertEqual(caught.exception.code, contract.Exit.APPROVAL)
        return caught.exception

    def refused(self, call: Any) -> contract.CabinError:
        """Exit code 9, and only the owner can help."""
        error = self.denied(call)
        self.assertEqual(error.next, contract.ASK_OWNER)
        return error


class CreateTest(ApprovalCase):
    """A new approval."""

    def test_times_come_from_the_limits(self) -> None:
        """Start within one hour, finish within 24 hours, in whole seconds."""
        made = approvals.create(PROJECT, DIGEST)
        self.assertEqual(
            (made.project, made.candidate, made.start_s, made.finish_s, made.used_s),
            (PROJECT, DIGEST, NOW + 3600, NOW + 86400, None),
        )
        self.assertIsInstance(made.start_s, int)
        self.assertEqual(approvals.load(PROJECT, DIGEST, self.warnings), made)
        self.assertEqual(self.warnings, [])

    def test_the_owner_can_tighten_the_times(self) -> None:
        """The owner configuration counts."""
        limits = {"approval_start_s": 60, "approval_finish_s": 600}
        state.write_record(contract.paths().config, {"format": 1, "limits": limits})
        made = approvals.create(PROJECT, DIGEST)
        self.assertEqual((made.start_s, made.finish_s), (NOW + 60, NOW + 600))

    def test_every_approval_has_its_own_nonce(self) -> None:
        """A new one replaces the older one of the same candidate."""
        first = approvals.create(PROJECT, DIGEST)
        approvals.mark_used(first)
        self.clock.moment += 10
        second = approvals.create(PROJECT, DIGEST)
        self.assertNotEqual(first.nonce, second.nonce)
        self.assertGreaterEqual(len(second.nonce), 32)
        self.assertEqual(approvals.load(PROJECT, DIGEST, self.warnings), second)
        self.assertEqual(
            sorted(p.name for p in self.record().parent.glob("*.json")),
            [f"{DIGEST}.json"],
        )

    def test_the_signature_is_one_for_approvals(self) -> None:
        """Made under the approval namespace."""
        real = presence.sign
        with mock.patch.object(presence, "sign", wraps=real) as sign:
            approvals.create(PROJECT, DIGEST)
        self.assertEqual(sign.call_args.args[1], presence.APPROVAL)

    def test_nothing_is_stored_without_a_signature(self) -> None:
        """No terminal, or a program that says no."""
        for name, value in (("terminal", lambda: False), ("TOOL", "/usr/bin/false")):
            with self.subTest(name=name):
                with mock.patch.object(presence, name, value):
                    self.refused(lambda: approvals.create(PROJECT, DIGEST))
                self.assertFalse(self.record().exists())

    def test_nothing_is_stored_with_a_wrong_signature(self) -> None:
        """A key handle that is not the one of the pinned public key."""
        other = self.root / "other"
        make_key(other)
        shutil.copyfile(other, presence.key_file())
        self.refused(lambda: approvals.create(PROJECT, DIGEST))
        self.assertFalse(self.record().exists())

    def test_names_that_would_leave_the_folder(self) -> None:
        """A programming error, before anything is signed."""
        with mock.patch.object(presence, "sign", side_effect=AssertionError):
            for project, digest in ((PROJECT, "../x"), ("../x", DIGEST)):
                with self.assertRaises(ValueError):
                    approvals.create(project, digest)


class LoadTest(ApprovalCase):
    """Only the owner's signature of exactly this approval counts (T-22)."""

    def test_without_an_approval(self) -> None:
        """Also for something that is not a candidate hash."""
        self.no_approval()
        approvals.create(PROJECT, DIGEST)
        self.no_approval(digest=OTHER)
        self.no_approval(digest="../" + DIGEST)

    def test_of_another_project(self) -> None:
        """T-22: the approval names its project."""
        approvals.create(PROJECT, DIGEST)
        self.no_approval(project="t-2")

    def test_two_projects_with_the_same_candidate(self) -> None:
        """The hash does not cover the project; each keeps its own approval."""
        first = approvals.create(PROJECT, DIGEST)
        second = approvals.create("t-2", DIGEST)
        self.assertEqual(approvals.load(PROJECT, DIGEST, self.warnings), first)
        self.assertEqual(approvals.load("t-2", DIGEST, self.warnings), second)
        used = approvals.mark_used(first)
        self.assertEqual(approvals.load(PROJECT, DIGEST, self.warnings), used)
        self.assertIsNone(approvals.load("t-2", DIGEST, self.warnings).used_s)

    def test_copied_to_another_project(self) -> None:
        """T-22: the signature names the project."""
        approvals.create(PROJECT, DIGEST)
        self.record(project="t-2").parent.mkdir(mode=0o700)
        shutil.copyfile(self.record(), self.record(project="t-2"))
        self.no_approval(project="t-2")

    def test_copied_to_another_candidate(self) -> None:
        """T-22: an approval used for another candidate, also when renamed."""
        approvals.create(PROJECT, DIGEST)
        shutil.copyfile(self.record(), self.record(OTHER))
        self.no_approval(digest=OTHER)
        value = self.stored()
        value["candidate"] = OTHER
        self.record(OTHER).write_text(json.dumps(value), "utf-8")
        self.no_approval(digest=OTHER)

    def test_a_changed_field(self) -> None:
        """The signature covers project, candidate, nonce and both times."""
        approvals.create(PROJECT, DIGEST)
        good = self.stored()
        for name, value in (
            ("nonce", "0" * 32),
            ("start_s", good["start_s"] + 1),
            ("finish_s", good["finish_s"] + 86400),
        ):
            with self.subTest(name=name):
                self.put(**{name: value})
                self.no_approval()
                self.put(**good)
        approvals.load(PROJECT, DIGEST, self.warnings)
        self.put(project="t-2")
        self.no_approval(project="t-2")

    def test_a_damaged_record(self) -> None:
        """Not JSON, fields of another type, or fields that are missing."""
        approvals.create(PROJECT, DIGEST)
        good = self.record().read_text("utf-8")
        value = json.loads(good)
        broken = [
            "not JSON",
            json.dumps({**value, "start_s": "1"}),
            json.dumps({**value, "start_s": True}),
            json.dumps({**value, "finish_s": 1.5}),
            json.dumps({**value, "used_s": "now"}),
            json.dumps({**value, "nonce": None}),
            json.dumps({**value, "signature": 1}),
            json.dumps({**value, "signature": "\u00e9"}),
            json.dumps({**value, "signature": ""}),
            json.dumps({k: v for k, v in value.items() if k != "used_s"}),
            json.dumps({"format": 1}),
        ]
        for text in broken:
            with self.subTest(text=text[:60]):
                for left in self.record().parent.iterdir():
                    left.unlink()
                self.record().write_text(text, "utf-8")
                self.no_approval()

    def test_a_signature_that_is_not_for_an_approval(self) -> None:
        """One that shows presence, or one of another key."""
        real = presence.sign

        def presence_only(message: bytes, namespace: str) -> bytes:
            del namespace
            return real(message, presence.PRESENCE)

        approvals.create(PROJECT, DIGEST)
        good = self.stored()
        with mock.patch.object(presence, "sign", presence_only):
            with mock.patch.object(presence, "verify"):
                approvals.create(PROJECT, DIGEST)
        self.no_approval()
        with mock.patch.object(presence, "sign", lambda message, namespace: b""):
            with mock.patch.object(presence, "verify"):
                approvals.create(PROJECT, DIGEST)
        self.no_approval()
        self.put(**good)
        approvals.load(PROJECT, DIGEST, self.warnings)
        make_key(self.root / "other")
        shutil.copyfile(self.root / "other", presence.key_file())
        public = presence.key_file().with_name(presence.key_file().name + ".pub")
        shutil.copyfile(self.root / "other.pub", public)
        self.no_approval()


class UsedTest(ApprovalCase):
    """``used_s`` is the host's note that publishing started."""

    def test_the_first_time_stays(self) -> None:
        """Repeating changes nothing, and the signature still holds."""
        made = approvals.create(PROJECT, DIGEST)
        self.clock.moment += 100
        used = approvals.mark_used(made)
        self.assertEqual(used, replace(made, used_s=NOW + 100))
        self.clock.moment += 100
        self.assertEqual(approvals.mark_used(made), used)
        self.assertEqual(approvals.mark_used(used), used)
        self.assertEqual(approvals.load(PROJECT, DIGEST, self.warnings), used)

    def test_an_approval_that_is_not_stored(self) -> None:
        """Gone, or replaced by a new one: exit code 9, and the new one is unused."""
        made = approvals.create(PROJECT, DIGEST)
        newer = approvals.create(PROJECT, DIGEST)
        self.refused(lambda: approvals.mark_used(made))
        self.assertEqual(approvals.load(PROJECT, DIGEST, self.warnings), newer)
        state.delete_record(self.record())
        self.refused(lambda: approvals.mark_used(newer))
        self.assertFalse(self.record().exists())


if __name__ == "__main__":
    unittest.main()
