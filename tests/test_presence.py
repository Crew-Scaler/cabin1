"""Tests of the owner presence check (unit D1, design 13, T-24).

No test reaches the Secure Enclave: the provider is replaced for every test,
keys are software keys made here, and where the real program names are looked
at, the program is not started.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess  # nosec B404  # makes software keys for the tests
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path
from kit import jsoncheck

from cabin1 import contract, presence

REAL_PROVIDER = presence.PROVIDER
REAL_KEY_TYPE = presence.KEY_TYPE
REAL_TOOL = presence.TOOL
SOFTWARE = "ssh-ed25519"


def make_key(path: Path) -> None:
    """Make a software key without a passphrase."""
    subprocess.run(  # nosec B603  # fixed program, a key for this test only
        [REAL_TOOL, "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(path)],
        check=True,
        capture_output=True,
        timeout=60,
    )


class Base(unittest.TestCase):
    """A state folder with a software key, and an owner at the terminal."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.patch(contract, "state_root", lambda: self.root / "state")
        self.patch(presence, "PROVIDER", str(self.root / "no-provider"))
        self.patch(presence, "KEY_TYPE", SOFTWARE)
        self.patch(presence, "terminal", lambda: True)
        (self.root / "state").mkdir()
        make_key(presence.key_file())
        self.shown = io.StringIO()
        redirect = contextlib.redirect_stderr(self.shown)
        redirect.__enter__()  # pylint: disable=unnecessary-dunder-call
        self.addCleanup(redirect.__exit__, None, None, None)

    def patch(self, target: Any, name: str, value: Any) -> None:
        """Replace an attribute for one test."""
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def refused(self, call: Callable[[], object]) -> contract.CabinError:
        """Return the error of a call that must give exit code 9."""
        with self.assertRaises(contract.CabinError) as caught:
            call()
        error = caught.exception
        self.assertEqual(error.code, contract.Exit.APPROVAL)
        self.assertEqual(error.next, contract.ASK_OWNER)
        self.assertIsNone(error.changed)
        return error

    def require(self) -> None:
        """Ask for the owner."""
        presence.require("remove project t-1")


class PresentTest(Base):
    """The owner is there."""

    def test_a_right_signature_passes(self) -> None:
        """Signed and verified by the real program."""
        self.require()
        self.assertIn("remove project t-1", self.shown.getvalue())

    def test_every_check_signs_something_new(self) -> None:
        """A fresh challenge each time."""
        signed: list[bytes] = []
        real = presence.sign

        def recording(message: bytes, namespace: str) -> bytes:
            signed.append(message)
            return real(message, namespace)

        self.patch(presence, "sign", recording)
        self.require()
        self.require()
        self.assertEqual(len(set(signed)), 2)

    def test_the_action_is_shown_without_control_characters(self) -> None:
        """Text from elsewhere cannot rewrite the line."""
        presence.require("restore t-1\x1b[2K\rharmless\nsecond")
        shown = self.shown.getvalue()
        self.assertNotIn("\x1b", shown)
        self.assertNotIn("\r", shown)
        self.assertEqual(shown.count("\n"), 1)

    def test_a_signature_for_later_checks(self) -> None:
        """Approvals are signed and verified with the same key."""
        signature = presence.sign(b"candidate", presence.APPROVAL)
        presence.verify(b"candidate", signature, presence.APPROVAL)
        self.refused(lambda: presence.verify(b"candidat", signature, presence.APPROVAL))
        self.refused(
            lambda: presence.verify(b"candidate", signature, presence.PRESENCE)
        )
        self.refused(lambda: presence.verify(b"candidate", b"", presence.APPROVAL))
        self.refused(lambda: presence.verify(b"candidate", b"x", presence.APPROVAL))


class AbsentTest(Base):
    """Everything else gives exit code 9."""

    def test_no_terminal(self) -> None:
        """Nothing is started."""
        self.patch(presence, "terminal", lambda: False)
        with mock.patch.object(subprocess, "run") as run:
            self.refused(self.require)
            self.refused(lambda: presence.sign(b"x", presence.APPROVAL))
        run.assert_not_called()

    def test_terminal_needs_input_and_messages(self) -> None:
        """Both have to be a terminal; standard output may be piped."""
        mock.patch.stopall()
        for ttys, want in (({0, 2}, True), ({0}, False), ({2}, False), (set(), False)):
            with mock.patch.object(os, "isatty", ttys.__contains__):
                self.assertIs(presence.terminal(), want, ttys)

        def closed(number: int) -> bool:
            raise OSError(number, "closed")

        with mock.patch.object(os, "isatty", closed):
            self.assertIs(presence.terminal(), False)

    def test_no_key(self) -> None:
        """Without either file."""
        handle = presence.key_file()
        public = handle.with_name(handle.name + ".pub")
        for missing in (handle, public):
            kept = missing.read_bytes()
            missing.unlink()
            with mock.patch.object(subprocess, "run") as run:
                error = self.refused(self.require)
            run.assert_not_called()
            self.assertIn(str(handle), error.message)
            missing.write_bytes(kept)
            missing.chmod(0o600)

    def test_a_key_of_another_type(self) -> None:
        """A key that signs without the Secure Enclave is not the approval key."""
        self.patch(presence, "KEY_TYPE", REAL_KEY_TYPE)
        with mock.patch.object(subprocess, "run") as run:
            self.refused(self.require)
            self.refused(lambda: presence.verify(b"x", b"y", presence.APPROVAL))
        run.assert_not_called()

    def test_a_public_key_file_with_other_content(self) -> None:
        """Options, two keys, or no key at all."""
        handle = presence.key_file()
        public = handle.with_name(handle.name + ".pub")
        key = public.read_text("utf-8")
        for content in (
            b"",
            b"cert-authority " + key.encode(),
            key.encode() * 2,
            b"ssh-ed25519\n",
            b"ssh-ed25519 not*base64\n",
            b"\xff\xfe\n",
            b"ssh-ed25519 " + b"A" * 100000 + b"\n",
        ):
            with self.subTest(content=content[:30]):
                public.write_bytes(content)
                self.refused(self.require)

    def test_the_key_handle_is_not_the_pinned_key(self) -> None:
        """A wrong signature."""
        other = self.root / "other"
        make_key(other)
        shutil.copyfile(other, presence.key_file())
        self.refused(self.require)

    def test_a_replayed_signature(self) -> None:
        """The signature of an earlier check does not pass a later one."""
        kept: list[bytes] = []
        real = presence.sign

        def recording(message: bytes, namespace: str) -> bytes:
            kept.append(real(message, namespace))
            return kept[-1]

        with mock.patch.object(presence, "sign", recording):
            self.require()
        self.patch(presence, "sign", lambda message, namespace: kept[0])
        self.refused(self.require)

    def test_a_signature_of_another_purpose(self) -> None:
        """An approval signature does not show presence."""
        real = presence.sign
        self.patch(
            presence,
            "sign",
            lambda message, namespace: real(message, presence.APPROVAL),
        )
        self.refused(self.require)

    def test_a_tool_that_is_missing_or_fails(self) -> None:
        """Every error of the program, and a user who cancels."""
        self.patch(presence, "TOOL", str(self.root / "no-such-program"))
        self.refused(self.require)
        self.patch(presence, "TOOL", "/usr/bin/false")
        self.refused(self.require)
        self.patch(presence, "TOOL", "/usr/bin/true")
        self.refused(self.require)
        for problem in (
            subprocess.TimeoutExpired("ssh-keygen", 1),
            PermissionError("no"),
            subprocess.SubprocessError("broken"),
            KeyboardInterrupt(),
        ):
            with self.subTest(problem=type(problem).__name__):
                with mock.patch.object(subprocess, "run", side_effect=problem):
                    self.refused(self.require)

    def test_a_temporary_file_is_not_needed(self) -> None:
        """Nothing that another process could swap is written."""
        with mock.patch.object(tempfile, "mkstemp", side_effect=AssertionError):
            with mock.patch.object(tempfile, "mkdtemp", side_effect=AssertionError):
                before = sorted(self.root.rglob("*"))
                self.require()
        self.assertEqual(sorted(self.root.rglob("*")), before)


class ProgramTest(Base):
    """What is started, and with what around it."""

    def test_the_fixed_program_provider_and_type(self) -> None:
        """Those of macOS (D-2)."""
        self.assertEqual(REAL_TOOL, "/usr/bin/ssh-keygen")
        self.assertEqual(REAL_PROVIDER, "/usr/lib/ssh-keychain.dylib")
        name = "-".join(("sk", "ecdsa-sha2-nistp256"))  # in parts for privacy check
        self.assertEqual(REAL_KEY_TYPE, name + "@openssh.com")

    def test_nothing_of_the_callers_environment_reaches_it(self) -> None:
        """Variables that would choose another provider or helper are dropped."""
        hostile = {
            name: "/hostile"
            for name in (
                "SSH_SK_PROVIDER",
                "SSH_SK_HELPER",
                "SSH_ASKPASS",
                "SSH_AUTH_SOCK",
                "KEYCHAIN_CERTIFICATES",
                "DYLD_INSERT_LIBRARIES",
                "HOME",
                "PATH",
            )
        }
        failed = subprocess.CompletedProcess([], 1, b"", b"")
        with mock.patch.dict(os.environ, hostile):
            with mock.patch.object(subprocess, "run", return_value=failed) as run:
                self.refused(self.require)
        argv = run.call_args.args[0]
        env = run.call_args.kwargs["env"]
        self.assertEqual(argv[0], REAL_TOOL)
        self.assertIn(str(presence.key_file()), argv)
        self.assertEqual(env["SSH_SK_PROVIDER"], presence.PROVIDER)
        self.assertNotIn("/hostile", env.values())
        self.assertNotIn("/hostile", argv)
        self.assertIsNotNone(run.call_args.kwargs["timeout"])


class CommandTest(Base):
    """The check inside a command (T-24)."""

    def test_an_agent_gets_9_and_nothing_changes(self) -> None:
        """One JSON object, exit code 9, ``changed`` no."""
        done: list[str] = []

        def handler(ctx: contract.Context) -> None:
            presence.require("remove the repository x")
            ctx.changing()
            done.append("changed")
            ctx.did_change()

        command = contract.Command(
            "repo remove",
            handler,
            contract.Lock.NONE,
            ("start",),
            (),
            (),
            owner_only=True,
            needs_sbx=False,
        )
        self.patch(presence, "terminal", lambda: False)
        out = io.StringIO()
        code = contract.main(
            ["repo", "remove"], registry=contract.Registry.of([command]), out=out
        )
        data = jsoncheck.check(out.getvalue(), code)
        self.assertEqual((code, data["changed"]), (contract.Exit.APPROVAL, "no"))
        self.assertEqual(done, [])


if __name__ == "__main__":
    unittest.main()
