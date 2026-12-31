"""Tests of ``cabin1 approve`` (unit P3, design 13; T-22, T-24, T-37).

The command runs in this process, on a real candidate of a throwaway
repository. The functions of ``presence`` are replaced: the terminal is said to
be there, and signatures are made up. No key is used and no sandbox.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import unicodedata
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from unittest import mock

from kit import common, env, jsoncheck
from test_approvals import NOW, FixedClock
from test_candidate import PROJECT, CandidateCase

from cabin1 import approvals, candidate, contract, presence, state

WIDTH = 80


def signature(message: bytes, namespace: str) -> bytes:
    """Stand in for ``presence.sign``."""
    return f"signed {namespace} {hashlib.sha256(message).hexdigest()}".encode()


def check(message: bytes, given: bytes, namespace: str) -> None:
    """Stand in for ``presence.verify``."""
    if given != signature(message, namespace):
        raise contract.CabinError(
            contract.Exit.APPROVAL, "Wrong signature.", next=contract.ASK_OWNER
        )


def utc(moment: int) -> str:
    """Return a time as the result and the display show it."""
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApproveCase(CandidateCase):
    """A saved candidate, and an owner at the terminal who says yes."""

    def setUp(self) -> None:
        super().setUp()
        self.shown = io.StringIO()
        self.shown_at_signing: list[str] = []
        self.answer = io.StringIO("yes\n")
        self.width = WIDTH
        self.patch(contract, "CLOCK", FixedClock())
        self.patch(presence, "terminal", lambda: True)
        self.patch(presence, "sign", self.sign)
        self.patch(presence, "verify", check)
        self.patch(os, "get_terminal_size", self.size)

    def patch(self, target: Any, name: str, value: Any) -> None:
        """Replace an attribute for one test."""
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def size(self, *_: Any) -> os.terminal_size:
        """The size of the owner's terminal."""
        return os.terminal_size((self.width, 24))

    def sign(self, message: bytes, namespace: str) -> bytes:
        """Note what the owner could read when macOS asks."""
        self.shown_at_signing.append(self.shown.getvalue())
        return signature(message, namespace)

    def saved(
        self,
        put: dict[str, bytes] | None = None,
        *,
        tests: dict[str, Any] | None = None,
        base_findings: int | None = None,
        **options: Any,
    ) -> candidate.Candidate:
        """Build a candidate as ``submit`` does, and record it."""
        made = self.build(put, **options)
        made = replace(made, tests=tests, base_findings=base_findings)
        candidate.save(made)
        return made

    def approve(
        self, digest: str, code: int = 0, project: str = PROJECT
    ) -> dict[str, Any]:
        """Run ``approve`` and return the checked result."""
        out = io.StringIO()
        argv = ["approve", "--project", project, "--hash", digest]
        with mock.patch.object(sys, "stdin", self.answer):
            with contextlib.redirect_stderr(self.shown):
                found = contract.main(argv, out=out)
        data = jsoncheck.check(out.getvalue(), found)
        self.assertEqual(found, code, f"{data}\n{self.shown.getvalue()[-3000:]}")
        return data

    def display(self) -> str:
        """Return what the owner saw when the signature was asked for."""
        self.assertEqual(len(self.shown_at_signing), 1)
        return self.shown_at_signing[0]

    def stored(self) -> list[str]:
        """Return the stored approvals."""
        folder = contract.paths().approvals
        return sorted(p.name for p in folder.glob("*/*"))

    def refused_without_change(self, digest: str, code: int = 9) -> dict[str, Any]:
        """Run ``approve`` and check that nothing was signed or stored."""
        data = self.approve(digest, code=code)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.shown_at_signing, [])
        self.assertEqual(self.stored(), [])
        return data


class ApprovedTest(ApproveCase):
    """The owner reads and signs."""

    def test_the_approval_is_stored_with_both_times(self) -> None:
        """Start within one hour, finish within 24 hours."""
        made = self.saved({"README.md": b"new\n"})
        data = self.approve(made.digest)
        self.assertEqual(
            (data["project"], data["hash"], data["changed"]),
            (PROJECT, made.digest, "yes"),
        )
        self.assertEqual(data["start_before"], utc(NOW + 3600))
        self.assertEqual(data["finish_before"], utc(NOW + 86400))
        found = approvals.load(PROJECT, made.digest, self.warnings)
        self.assertEqual(
            (found.start_s, found.finish_s, found.used_s),
            (NOW + 3600, NOW + 86400, None),
        )

    def test_it_is_audited(self) -> None:
        """One line that names the candidate."""
        made = self.saved({"README.md": b"new\n"})
        self.approve(made.digest)
        lines = contract.paths().audit_log.read_text("utf-8").splitlines()
        entry = json.loads(lines[-1])
        self.assertEqual(
            (entry["command"], entry["project"], entry["changed"]),
            ("approve", PROJECT, "yes"),
        )
        self.assertEqual(entry["detail"]["candidate"], made.digest)

    def test_the_full_candidate_is_shown_before_signing(self) -> None:
        """Everything that is covered, and what is only shown."""
        proposal = self.proposal(
            message="Commit subject\n\nWhy it was done",
            title="Pull request title here",
            body="First paragraph\nSecond paragraph",
        )
        made = self.saved(
            {
                "src/app.py": b"print('one')\nprint('changed')\n",
                "Makefile": b"all:\n",
                "debug.log": b"noise\n",
                "model.bin": b"weights\n",
                "added.py": "x = 1  # \u202e tail\n".encode(),
                "blob.png": b"\0\1\2",
            },
            drop=("src/old.py",),
            proposal=proposal,
            tests={"status": "failed", "output": "line one\nFAILED test_x"},
            base_findings=7,
        )
        self.approve(made.digest)
        shown = self.display()
        for text in (
            made.digest,
            made.commit,
            made.tree,
            str(self.source),
            "main",
            "Commit subject",
            "Why it was done",
            "Pull request title here",
            "Second paragraph",
            "| -print('two')",
            "| +print('changed')",
            "| -old",
            "| +x = 1  # <U+202E> tail",
            "U+202E RIGHT-TO-LEFT OVERRIDE",
            "added 100644 added.py",
            "modified 100644 src/app.py",
            "deleted src/old.py",
            "debug.log",
            "lfs: model.bin",
            "excluded: node_modules/kept.js",
            "status: failed",
            "> FAILED test_x",
            "Credential findings in the base commit: 7",
            "Binary files /dev/null and b/blob.png differ",
            "Binary files, content not shown: 1",
            utc(NOW + 3600),
            utc(NOW + 86400),
        ):
            with self.subTest(text=text):
                self.assertIn(text, shown)
        highlighted = shown.split("== Highlighted", 1)[1].split("==", 2)[1]
        self.assertIn("| Makefile", highlighted)
        ignored = shown.split("== Ignored", 1)[1].split("==", 2)[1]
        self.assertIn("| debug.log", ignored)

    def test_a_nul_byte_hides_no_script(self) -> None:
        """Only a file whose name says it is binary is not shown."""
        made = self.saved(
            {
                "run.sh": b"#!/bin/sh\n# \x00\necho hidden-words \xe2\x80\xae\n",
                "tool": b"\x00\necho more-words\n",
                "icon.png": b"\x89PNG\r\n\x00\x00not-shown",
            }
        )
        self.approve(made.digest)
        shown = self.display()
        self.assertIn("echo hidden-words", shown)
        self.assertIn("echo more-words", shown)
        self.assertIn("U+202E RIGHT-TO-LEFT OVERRIDE", shown)
        self.assertNotIn("not-shown", shown)
        self.assertIn("Binary files, content not shown: 1", shown)

    def test_what_was_not_recorded_is_said(self) -> None:
        """No tests and no count are not shown as good results."""
        made = self.saved({"README.md": b"new\n"})
        self.approve(made.digest)
        self.assertIn("No test results were recorded.", self.display())
        self.assertIn(
            "Credential findings in the base commit: not counted", self.display()
        )

    def test_a_candidate_without_changes(self) -> None:
        """It can be read and signed."""
        made = self.saved()
        self.approve(made.digest)
        self.assertIn("== Changed files (0) ==", self.display())


class HostileTextTest(ApproveCase):
    """Nothing from the sandbox or the repository acts on the terminal."""

    ESCAPES = "\x1b[2J\x1b[H\x07\x08\r\x9b31m\u202e\u2066\u200b\ufeff\u2028"
    INVISIBLE = "\u3164\u2800\ufe0f\u034f\u00a0\u05d0\u0627"

    def hostile(self) -> candidate.Candidate:
        """Put hostile text in every place that is shown."""
        bad = self.ESCAPES + self.INVISIBLE
        proposal = self.proposal(
            branch=f"feature{bad}",
            message=f"message{bad}\n== Full diff ==",
            title=f"title{bad}",
            body=f"body{bad}\r\nmore\n\u0301\u0301accent",
        )
        return self.saved(
            {
                "added.py": f"code = 1  {bad}\n".encode() + b"\xff\xfe\n",
                "name\u202egpj.py": b"x\n",
                "\u05d0.log": b"ignored\n",
                "model.bin": b"weights\n",
            },
            proposal=proposal,
            tests={f"key{bad}": [f"value{bad}", {"log": f"a\nb{bad}"}]},
            base_findings=1,
        )

    def test_only_harmless_characters_reach_the_terminal(self) -> None:
        """Every other one is shown as its number."""
        self.approve(self.hostile().digest)
        shown = self.shown.getvalue()
        wrong = {
            f"U+{ord(c):04X}"
            for c in shown
            if c != "\n"
            and (
                not c.isprintable()
                or unicodedata.bidirectional(c) in ("R", "AL", "AN")
                or c in self.INVISIBLE
            )
        }
        self.assertEqual(wrong, set())
        for number in ("001B", "009B", "202E", "200B", "2800", "05D0", "00A0"):
            self.assertIn(f"<U+{number}>", shown)
        self.assertIn("name<U+202E>gpj.py", shown)

    def test_a_heading_cannot_be_imitated(self) -> None:
        """Text from elsewhere always stands behind a mark."""
        self.approve(self.hostile().digest)
        lines = self.display().split("\n")
        self.assertEqual(lines.count("== Full diff =="), 1)
        self.assertIn("| == Full diff ==", lines)

    def test_long_lines_are_wrapped_by_cabin1(self) -> None:
        """The terminal never wraps, so no text starts a line of its own."""
        fake = "== Test results =="
        padded = "x" * 500 + " " * 200 + fake
        wide = "\uff21" * 100  # two columns each
        made = self.saved(
            {"README.md": f"{padded}\n{wide}\n\ttab\n".encode()},
            proposal=self.proposal(title=padded, body="y" * 74 + fake),
            tests={"output": padded},
        )
        for width in (WIDTH, 30):
            with self.subTest(width=width):
                self.width = width
                self.shown = io.StringIO()
                self.shown_at_signing = []
                self.answer = io.StringIO("yes\n")
                self.approve(made.digest)
                lines = self.display().split("\n")
                self.assertEqual(lines.count(fake), 1)  # only the real heading
                hostile = [line for line in lines if line[:2] in ("| ", ": ")]
                self.assertTrue(any(line.startswith(": ") for line in hostile))
                for line in hostile:
                    columns = sum(1 if c.isascii() else 2 for c in line)
                    self.assertLess(columns, width, line)
                joined = "".join(line[2:] for line in hostile)
                self.assertIn(fake, joined)
                self.assertEqual(joined.count("\uff21"), 100)
                self.assertNotIn("\t", self.display())


class RefusedTest(ApproveCase):
    """Nothing is signed or stored."""

    def test_an_agent_gets_9(self) -> None:
        """T-24: no terminal, so nothing of the candidate is shown either."""
        made = self.saved({"README.md": b"secret words\n"})
        self.patch(presence, "terminal", lambda: False)
        data = self.refused_without_change(made.digest)
        self.assertEqual(data["next"], "ask_owner")
        self.assertNotIn("secret words", self.shown.getvalue())
        self.refused_without_change("0" * 64)

    def test_the_owner_does_not_say_yes(self) -> None:
        """Another answer, the end of the input, or an interrupt."""
        made = self.saved({"README.md": b"new\n"})
        for answer in ("no\n", "\n", "", "yes please\n"):
            with self.subTest(answer=answer):
                self.answer = io.StringIO(answer)
                self.refused_without_change(made.digest)
        for problem in (KeyboardInterrupt, OSError):
            with self.subTest(problem=problem.__name__):
                self.answer = mock.Mock()
                self.answer.readline.side_effect = problem
                self.refused_without_change(made.digest)

    def test_no_touch_id(self) -> None:
        """The owner cancels at the key."""
        made = self.saved({"README.md": b"new\n"})

        def cancel(message: bytes, namespace: str) -> bytes:
            check(message, b"", namespace)
            raise AssertionError

        self.patch(presence, "sign", cancel)
        data = self.approve(made.digest, code=9)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.stored(), [])

    def test_a_record_that_cannot_be_written(self) -> None:
        """What was changed is then not known."""
        made = self.saved({"README.md": b"new\n"})
        with mock.patch.object(state, "write_record", side_effect=OSError):
            with contextlib.redirect_stderr(io.StringIO()):
                data = self.approve(made.digest, code=1)
        self.assertEqual(data["changed"], "unknown")

    def test_another_hash_or_project(self) -> None:
        """T-22: there is nothing to approve under it."""
        made = self.saved({"README.md": b"new\n"})
        self.refused_without_change("0" * 64, code=4)
        data = self.approve(made.digest, code=4, project="t-2")
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.stored(), [])

    def test_something_that_is_not_a_hash(self) -> None:
        """Invalid input."""
        for text in ("x", "A" * 64, "0" * 63, "0" * 65, "../" + "0" * 61):
            with self.subTest(text=text):
                self.refused_without_change(text, code=2)

    def test_text_that_changed_after_submit(self) -> None:
        """T-37: the record no longer gives the hash."""
        made = self.saved({"README.md": b"new\n"})
        path = contract.paths().candidates / PROJECT / made.digest / "candidate.json"
        record = json.loads(path.read_text("utf-8"))
        for name in ("message", "title", "body"):
            with self.subTest(name=name):
                path.write_text(json.dumps({**record, name: "other"}), "utf-8")
                self.refused_without_change(made.digest)

    def test_an_approval_does_not_carry_over_to_other_text(self) -> None:
        """T-37: another message or text is another candidate."""
        first = self.saved({"README.md": b"new\n"})
        self.approve(first.digest)
        for changed in ({"message": "other"}, {"title": "other"}, {"body": "other"}):
            with self.subTest(changed=changed):
                proposal = self.proposal(**changed)
                made = self.saved({"README.md": b"new\n"}, proposal=proposal)
                self.assertNotEqual(made.digest, first.digest)
                with self.assertRaises(contract.CabinError) as caught:
                    approvals.load(PROJECT, made.digest, self.warnings)
                self.assertEqual(caught.exception.code, contract.Exit.APPROVAL)


class CommandTest(unittest.TestCase):
    """The command as a process, with the common test for owner-only commands."""

    def test_common_owner_check(self) -> None:
        """An agent gets 9 and nothing changes (T-24)."""
        registry = contract.discover()
        self.assertIn(("approve", None), registry.commands)
        command = registry.get("approve")
        self.assertTrue(command.owner_only)
        made = env.Env()
        self.addCleanup(made.close)
        common.check_owner_only(made, command)


if __name__ == "__main__":
    unittest.main()
