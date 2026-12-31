"""``approve`` and then ``publish``, with the approval record between them (T-22).

The tests of each command replace the other side. Here only the owner is stood
for: the terminal, the key and GitHub.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

from kit import jsoncheck
from test_approve import check, signature
from test_candidate import PROJECT
from test_publish import DAY, HOUR, PublishCase

from cabin1 import approvals, approve, contract, presence

LOAD, MARK_USED = approvals.load, approvals.mark_used


class ApproveThenPublish(PublishCase):
    """The owner approves what ``submit`` saved and publishes it."""

    def setUp(self) -> None:
        super().setUp()
        self.patch(approvals, "load", LOAD)
        self.patch(approvals, "mark_used", MARK_USED)
        self.patch(presence, "terminal", lambda: True)
        self.patch(presence, "sign", signature)
        self.patch(presence, "verify", check)
        self.patch(os, "get_terminal_size", lambda *_: os.terminal_size((100, 24)))

    def owner_approves(self) -> None:
        """Run ``cabin1 approve`` and answer yes."""
        argv = ["approve", "--project", PROJECT, "--hash", self.made.digest]
        registry = contract.Registry.of(approve.COMMANDS)
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("yes\n")):
            with contextlib.redirect_stderr(io.StringIO()):
                code = contract.main(argv, registry=registry, out=out)
        data = jsoncheck.check(out.getvalue(), code, registry)
        self.assertEqual(code, 0, data)

    def test_the_approval_opens_one_pull_request_and_is_used(self) -> None:
        """What approve stores is what publish accepts."""
        self.owner_approves()
        self.good()
        self.published_once()
        self.assertIsNotNone(LOAD(PROJECT, self.made.digest, []).used_s)

    def test_without_approve_nothing_is_published(self) -> None:
        """A saved candidate alone gives 9."""
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.nothing_published()

    def test_an_approval_that_was_not_used_in_time(self) -> None:
        """Past the start time the owner approves again, and then it publishes."""
        self.owner_approves()
        self.clock.value += HOUR + 1
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.nothing_published()
        self.owner_approves()
        self.good()
        self.published_once()

    def test_a_time_changed_on_the_host_extends_nothing(self) -> None:
        """The times are signed: a later one in the record gives 9 (T-65)."""
        self.owner_approves()
        folder = contract.paths().approvals / PROJECT
        record = folder / f"{self.made.digest}.json"
        stored = json.loads(record.read_text("utf-8"))
        stored["start_s"] += DAY
        stored["finish_s"] += DAY
        record.write_text(json.dumps(stored), "utf-8")
        record.with_name(f"{record.name}.prev").unlink(missing_ok=True)
        self.clock.value += HOUR + 1
        ran = self.publish()
        self.assertEqual(ran.code, contract.Exit.APPROVAL, ran.data)
        self.nothing_published()


if __name__ == "__main__":
    unittest.main()
