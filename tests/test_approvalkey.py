"""Tests of ``cabin1 setup approval-key`` (unit P5, design 13, T-93).

No test reaches the Secure Enclave. ``sc_auth`` and ``ssh-keygen`` are replaced
by scripts before anything runs: the replaced ``sc_auth`` keeps its identities
in a folder of the test, and the replaced ``ssh-keygen`` copies prepared
software keys where ``-K`` would export. Signing and checking are those of the
real ``ssh-keygen`` with such a key.
"""

from __future__ import annotations

import contextlib
import io
import shutil
import stat
import subprocess  # nosec B404  # makes software keys for the tests
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path
from kit import jsoncheck
from test_githubapp import refused_to_an_agent

from cabin1 import approvalkey, contract, presence

REAL_TOOL = "/usr/bin/ssh-keygen"
SOFTWARE = "ssh-ed25519"

_LISTER = """#!/bin/sh
here='{here}'
echo "sc_auth $*" >> "$here/calls"
case "$1" in
create-ctk-identity)
    [ -f "$here/create-fails" ] && exit 1
    cat "$here/pending" >> "$here/rows"
    ;;
list-ctk-identities)
    echo "Key Type Public Key Hash  Prot Label  Common Name  Valid To  Valid"
    if [ "$3" = sha1 ]; then
        echo "p-256-ne 0A0A0A0A bio other other 1/1/30 NO"
    else
        cat "$here/rows"
    fi
    ;;
esac
"""

_KEYGEN = """#!/bin/sh
here='{here}'
for word in "$@"; do
    if [ "$word" = -K ]; then
        echo "ssh-keygen $*" >> "$here/calls"
        cp "$here"/export/* . 2>/dev/null
        exit 0
    fi
done
[ -f "$here/sign-fails" ] && [ "$3" = sign ] && exit 1
exec {tool} "$@"
"""


def make_key(path: Path) -> str:
    """Make a software key and return its fingerprint."""
    for argv in (
        ["-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(path)],
        ["-l", "-f", f"{path}.pub"],
    ):
        done = subprocess.run(  # nosec B603  # fixed program, keys of this test
            [REAL_TOOL, *argv], check=True, capture_output=True, timeout=60
        )
    return done.stdout.decode("ascii").split()[1]


def row(fingerprint: str, label: str, protection: str = "bio") -> str:
    """One line of the list of identities."""
    return f"p-256-ne {fingerprint} {protection} {label} name 1/1/30 NO\n"


class Host:
    """The replaced programs of one test and what they know."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.export = folder / "export"
        self.export.mkdir(parents=True)
        for name, text in (("sc_auth", _LISTER), ("ssh-keygen", _KEYGEN)):
            path = folder / name
            path.write_text(text.format(here=folder, tool=REAL_TOOL), "utf-8")
            path.chmod(0o700)
        (folder / "rows").write_text("", "utf-8")
        (folder / "calls").write_text("", "utf-8")
        # The key that creating an identity makes, and another one of the Mac.
        made = make_key(self.export / "zz_made")
        other = make_key(self.export / "aa_other")
        self.fingerprint = made
        self.other = other
        (folder / "pending").write_text(row(made, approvalkey.LABEL), "utf-8")
        self.list_rows(row(other, "someone-else"))

    def list_rows(self, *rows: str) -> None:
        """Set the identities that are there."""
        (self.folder / "rows").write_text("".join(rows), "utf-8")

    def calls(self, word: str = "") -> list[str]:
        """Return the calls of the replaced programs that hold ``word``."""
        lines = (self.folder / "calls").read_text("utf-8").splitlines()
        return [line for line in lines if word in line]


class Base(unittest.TestCase):
    """A state folder, the replaced programs and an owner at a terminal."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.state = self.root / "state"
        self.host = Host(self.root / "host")
        self.patch(contract, "state_root", lambda: self.state)
        self.patch(presence, "LISTER", str(self.host.folder / "sc_auth"))
        self.patch(presence, "TOOL", str(self.host.folder / "ssh-keygen"))
        self.patch(presence, "PROVIDER", str(self.root / "no-provider"))
        self.patch(presence, "KEY_TYPE", SOFTWARE)
        self.patch(presence, "terminal", lambda: True)
        self.shown = io.StringIO()

    def patch(self, target: Any, name: str, value: Any) -> None:
        """Replace an attribute for one test."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_setup(self, code: int = 0) -> dict[str, Any]:
        """Run the command in this process."""
        out = io.StringIO()
        registry = contract.Registry.of(approvalkey.COMMANDS)
        with contextlib.redirect_stderr(self.shown):
            found = contract.main(["setup", "approval-key"], registry=registry, out=out)
        data = jsoncheck.check(out.getvalue(), found)
        self.assertEqual(found, code, data)
        return data

    def files(self) -> list[str]:
        """Return the files of the state folder that hold a key."""
        if not self.state.exists():
            return []
        names = {"audit.jsonl", "lock"}
        return sorted(
            path.relative_to(self.state).as_posix()
            for path in self.state.rglob("*")
            if path.is_file() and path.name not in names
        )

    def installed(self) -> tuple[bytes, bytes]:
        """Return handle and public key of the state folder."""
        return (
            (self.state / "approval-key").read_bytes(),
            (self.state / "approval-key.pub").read_bytes(),
        )


class Create(Base):
    """A host without an approval key."""

    def test_the_key_is_created_and_installed(self) -> None:
        """The exported key of the new identity, whatever its file is called."""
        data = self.run_setup()
        self.assertTrue(data["created"])
        self.assertEqual(data["fingerprint"], self.host.fingerprint)
        self.assertEqual(data["changed"], "yes")
        handle, public = self.installed()
        self.assertEqual(handle, (self.host.export / "zz_made").read_bytes())
        self.assertEqual(public, (self.host.export / "zz_made.pub").read_bytes())
        self.assertEqual(self.files(), ["approval-key", "approval-key.pub"])
        for name in self.files():
            mode = stat.S_IMODE((self.state / name).stat().st_mode)
            self.assertEqual(mode & 0o077, 0, name)
        created = self.host.calls("create-ctk-identity")
        self.assertEqual(
            created,
            [
                f"sc_auth create-ctk-identity -l {approvalkey.LABEL} "
                "-k p-256-ne -t bio"
            ],
        )
        export = self.host.calls("ssh-keygen")
        self.assertEqual(len(export), 1)
        self.assertIn("-K", export[0])
        # What the command installed is what the presence check accepts.
        presence.require("try it")

    def test_an_identity_of_an_earlier_run_is_used_again(self) -> None:
        """Repeating after an interruption makes no second identity."""
        self.host.list_rows(row(self.host.fingerprint, approvalkey.LABEL))
        self.run_setup()
        self.assertEqual(self.host.calls("create-ctk-identity"), [])
        self.assertEqual(self.files(), ["approval-key", "approval-key.pub"])

    def test_an_identity_without_touch_id_is_not_used(self) -> None:
        """A label alone is not enough."""
        self.host.list_rows(row(self.host.other, approvalkey.LABEL, "none"))
        self.run_setup()
        self.assertEqual(len(self.host.calls("create-ctk-identity")), 1)
        self.assertEqual(
            self.installed()[1], (self.host.export / "zz_made.pub").read_bytes()
        )

    def test_without_a_terminal(self) -> None:
        """T-93: exit code 9, and no program runs."""
        self.patch(presence, "terminal", lambda: False)
        data = self.run_setup(9)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.host.calls(), [])
        self.assertEqual(self.files(), [])

    def test_sc_auth_fails(self) -> None:
        """Nothing is installed."""
        (self.host.folder / "create-fails").touch()
        data = self.run_setup(3)
        self.assertEqual(self.files(), [])
        self.assertEqual(data["next"], "ask_owner")

    def test_nothing_of_the_new_identity_is_exported(self) -> None:
        """Another key of the Mac is never taken instead."""
        (self.host.export / "zz_made").unlink()
        (self.host.export / "zz_made.pub").unlink()
        data = self.run_setup(3)
        self.assertEqual(self.files(), [])
        self.assertEqual(data["changed"], "yes")

    def test_the_owner_does_not_confirm(self) -> None:
        """Without the signature the files are removed again."""
        (self.host.folder / "sign-fails").touch()
        data = self.run_setup(9)
        self.assertEqual(self.files(), [])
        self.assertEqual(data["changed"], "yes")

    def test_no_folder_of_the_export_stays(self) -> None:
        """Exported handles do not lie around."""
        self.run_setup()
        folders = [path.name for path in self.state.iterdir() if path.is_dir()]
        self.assertEqual(folders, [])


class Existing(Base):
    """A key is there already; it is never replaced."""

    def place(self, *names: str) -> None:
        """Put key files where the key is kept."""
        self.state.mkdir(exist_ok=True)
        for name in names:
            source = "aa_other.pub" if name.endswith(".pub") else "aa_other"
            shutil.copy(self.host.export / source, self.state / name)

    def test_it_is_kept(self) -> None:
        """Success without a change, after the owner showed presence."""
        self.place("approval-key", "approval-key.pub")
        self.host.list_rows(row(self.host.other, "by-hand"))
        before = self.installed()
        data = self.run_setup()
        self.assertFalse(data["created"])
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.installed(), before)
        self.assertEqual(self.host.calls("create-ctk-identity"), [])
        self.assertEqual(self.host.calls("ssh-keygen -w"), [])

    def test_one_that_is_not_accepted_is_kept_too(self) -> None:
        """Exit code 9, and nothing is touched."""
        self.place("approval-key", "approval-key.pub")
        self.host.list_rows(row(self.host.other, "by-hand", "none"))
        before = self.installed()
        data = self.run_setup(9)
        self.assertEqual(self.installed(), before)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.host.calls("create-ctk-identity"), [])

    def test_half_a_key(self) -> None:
        """One of the two files alone is neither replaced nor completed."""
        for name in ("approval-key", "approval-key.pub"):
            with self.subTest(name=name):
                shutil.rmtree(self.state, ignore_errors=True)
                self.place(name)
                data = self.run_setup(8)
                self.assertEqual(data["changed"], "no")
                self.assertEqual(self.files(), [name])
                self.assertEqual(self.host.calls("create-ctk-identity"), [])


class AsProcess(unittest.TestCase):
    """The command as an agent would run it."""

    def test_an_agent_gets_9(self) -> None:
        """T-93: without a terminal nothing is changed."""
        refused_to_an_agent(self, "setup", "approval-key")


if __name__ == "__main__":
    unittest.main()
