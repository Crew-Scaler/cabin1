"""Live acceptance tests of phase Data that need the owner: kinds O and H.

Only the owner runs them, typed at a terminal, one at a time, and no other live
test beside them (``workflow/gates.md``, "Owner-present sessions"):

    python3 tests/run.py --live T-14

T-14 and T-54 have a part of kind L in ``test_live_data.py``; without
``--kind`` both parts run. The parts of kind O run ``restore``, which asks for
Touch ID. They ask the owner to copy the two files of the approval key into the
state folder of the test, and remove the copies at the end.

T-49 is run twice, before and after a restart of the Mac.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess  # nosec B404  # sysctl, ps and cabin1 at the terminal
import time
import unittest
from collections.abc import Iterator
from pathlib import Path

import kit.live
from kit import guard
from kit.env import TEST_STATE, Result
from kit.live import GLOBAL_RULE, WAIT_S, Lab, live, say
from test_live_data import (
    PACKAGE_SET,
    assert_whole,
    backups,
    digest,
    install_sandbox,
    leftovers,
    node_version,
    package_json,
    pause_install,
    run_install,
    running_job,
    write_files,
)

from cabin1 import contract

_KEY_FILES = ("approval-key", "approval-key.pub")
# What the first run of T-49 leaves for the second.
_SAVED = TEST_STATE / "t-49.json"
_VERSION = 'require("ms/package.json").version'
# Stands in front of sbx for cabin1: it fails "policy ls" while the test asks
# for it, and passes every other call on.
_SHIM = """#!/bin/sh
if [ "$1 $2" = "policy ls" ]; then
  if [ -e "{folder}/always" ] || mv "{folder}/once" "{folder}/taken" 2>/dev/null; then
    echo failed >> "{folder}/failed"
    echo "error: injected by the test" >&2
    exit 1
  fi
fi
exec "{sbx}" "$@"
"""
# Makes files of several kinds in a project.
_FILES = (
    "mkdir -p d/e empty && echo content > d/e/f && ln -s d/e/f link && "
    "printf '#!/bin/sh\\n' > run.sh && chmod 755 run.sh && "
    "head -c 1048576 /dev/urandom > random"
)


@contextlib.contextmanager
def _approval_key(lab: Lab) -> Iterator[None]:
    """Have the owner's approval key in the test state for a while.

    The kit keeps this process away from the real state folder, so the owner
    makes the copies. They are removed at the end.
    """
    real = guard.real_state_root()
    sources = " ".join(f"'{real / name}'" for name in _KEY_FILES)
    try:
        say(
            "This test needs your approval key. In a second terminal, run:\n"
            f"  cp -p {sources} '{lab.env.state}/'\n"
            "Then press Enter here. The copies are removed at the end."
        )
        input()
        missing = [n for n in _KEY_FILES if not (lab.env.state / n).is_file()]
        if missing:
            raise AssertionError(f"not copied: {', '.join(missing)}")
        yield
    finally:
        for name in _KEY_FILES:
            (lab.env.state / name).unlink(missing_ok=True)
        say("The copies of the approval key are removed.")


def _as_owner(lab: Lab, *argv: str) -> Result:
    """Run a command at the owner's terminal, where Touch ID is asked for."""
    lab.restart_clock()
    say(f"Running: cabin1 {' '.join(argv)}\nTouch the sensor when macOS asks.")
    done = subprocess.run(  # nosec B603  # cabin1 under test
        lab.env.command_line(argv),
        env=lab.env.environ(),
        cwd=lab.env.root,
        stdout=subprocess.PIPE,  # input and messages stay the terminal
        text=True,
        timeout=600,
        check=False,
    )
    lab.env.settle(180)
    return Result(done.returncode, done.stdout, "")


def _restore_argv(project: str) -> tuple[str, ...]:
    return ("restore", "--project", project, "--wait", str(WAIT_S), "--json")


def _backup(lab: Lab, project: str) -> str:
    """Make a backup and return its ID."""
    argv = ("backup", "--project", project, "--wait", str(WAIT_S), "--json")
    made = str(lab.cabin(*argv).data["backup"]["id"])
    lab.env.settle(180)
    return made


class Restore(unittest.TestCase):
    """The owner's ``restore``."""

    @live("T-14", "O")
    def test_t14_the_owner_restores_what_rm_backed_up(self) -> None:
        """The restored files are those that were removed."""
        with Lab(self, "t-14", minutes=15) as lab, _approval_key(lab):
            name = contract.sandbox_name("t-14")
            lab.create("t-14")
            lab.shell("t-14", _FILES)
            lab.env.settle(180)
            files = digest(lab, "t-14", ".")
            ident = lab.host.sandboxes()[name]["id"]
            argv = ("rm", "--project", "t-14", "--wait", str(WAIT_S), "--json")
            removed = lab.cabin(*argv).data
            self.assertNotIn(name, lab.host.sandboxes())
            assert_whole(lab, "t-14", backups(lab, "t-14")[removed["backup"]])

            data = lab.check(_as_owner(lab, *_restore_argv("t-14")), 0).data
            self.assertEqual(data["backup"], removed["backup"])
            self.assertNotEqual(data["sandbox_id"], ident)
            self.assertEqual(digest(lab, "t-14", "."), files)

    @live("T-54", "O")
    def test_t54_the_owner_restores_a_sandbox_that_is_gone(self) -> None:
        """``restore`` brings it back; the other project is not affected."""
        with Lab(self, "t-54", "t-54b", minutes=15) as lab, _approval_key(lab):
            name, other = (contract.sandbox_name(p) for p in ("t-54", "t-54b"))
            for project in ("t-54", "t-54b"):
                lab.create(project)
                write_files(lab, project, {"kept.txt": f"{project}\n"})
            newest = _backup(lab, "t-54")
            files = digest(lab, "t-54", ".")
            beside = digest(lab, "t-54b", ".")
            ident = lab.host.sandboxes()[other]["id"]
            lab.env.settle(180)
            lab.host.sbx("rm", name, "--force", timeout=200)

            data = lab.check(_as_owner(lab, *_restore_argv("t-54")), 0).data
            self.assertEqual(data["backup"], newest)
            self.assertIsNone(data["saved"])
            self.assertEqual(digest(lab, "t-54", "."), files)
            self.assertEqual(digest(lab, "t-54b", "."), beside)
            self.assertEqual(lab.host.sandboxes()[other]["id"], ident)

    @live("T-55", "O")
    def test_t55_a_damaged_newest_backup(self) -> None:
        """``restore`` refuses it and names the previous good one."""
        with Lab(self, "t-55", minutes=15) as lab, _approval_key(lab):
            name = contract.sandbox_name("t-55")
            lab.create("t-55")
            write_files(lab, "t-55", {"kept.txt": "first\n"})
            good = _backup(lab, "t-55")
            write_files(lab, "t-55", {"kept.txt": "second\n"})
            newest = _backup(lab, "t-55")
            path = lab.paths.backup("t-55", newest)
            content = path.read_bytes()
            path.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
            ident = lab.host.sandboxes()[name]["id"]

            data = lab.check(_as_owner(lab, *_restore_argv("t-55")), 8).data
            self.assertEqual(data["backup"], newest)
            self.assertEqual(data["previous_good"], good)
            self.assertIn(good, data["message"])
            self.assertEqual(lab.host.sandboxes()[name]["id"], ident)
            self.assertEqual(lab.shell("t-55", "cat kept.txt"), "second\n")


def _boot_time() -> int:
    """Return when the Mac was started."""
    done = subprocess.run(  # nosec B603  # fixed read-only call
        ["/usr/sbin/sysctl", "-n", "kern.boottime"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    found = re.search(r"\bsec = (\d+)", done.stdout)
    if found is None:
        raise AssertionError(f"the boot time is not readable: {done.stdout}")
    return int(found[1])


def _end_worker(pid: int) -> None:
    """End the worker that the first run of T-49 stopped, if it is still it."""
    done = subprocess.run(  # nosec B603  # fixed read-only call
        ["/bin/ps", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if "from cabin1 import worker" in done.stdout:
        os.kill(pid, signal.SIGKILL)


class Restart(unittest.TestCase):
    """The Mac is restarted during an install."""

    @live("T-49", "H")
    def test_t49_restart_during_an_install(self) -> None:
        """The install sandbox is deleted unstarted; the old packages work.

        The first run prepares and ends as skipped. It stops the worker with
        ``SIGSTOP``, so that the install is still under way when the owner
        restarts, however long that takes within an hour. It leaves its two
        sandboxes and its state folder for the second run.
        """
        if _SAVED.exists():
            self._after_the_restart()
        else:
            self._before_the_restart()

    def _before_the_restart(self) -> None:
        with Lab(self, "t-49", minutes=15) as lab:
            lab.owner_session(
                "you restart this Mac while an install runs",
                "nothing to undo; the second run of T-49 removes its sandboxes",
            )
            lab.create("t-49")
            write_files(lab, "t-49", {"package.json": package_json({"ms": "2.1.2"})})
            run_install(lab, "t-49", "--update-lockfile")
            old = digest(lab, "t-49", *PACKAGE_SET)
            write_files(lab, "t-49", {"package.json": package_json({"ms": "2.1.3"})})
            running = pause_install(lab, "t-49", "delete", "--update-lockfile")
            box = install_sandbox(lab, "t-49")
            job = running_job(lab, "t-49")
            worker = lab.record("t-49", job)["worker_pid"]
            os.kill(worker, signal.SIGSTOP)
            running.kill()
            saved = {
                "root": str(lab.env.root),
                "boot": _boot_time(),
                "worker": worker,
                "job": job,
                "install": box,
                "old": old,
            }
            _SAVED.write_text(json.dumps(saved), "utf-8")
            # Keep the state folder and the sandboxes for the second run.
            lab.envs.clear()
            lab.host.owned.clear()
            say(
                "Prepared. Restart the Mac now (Apple menu, Restart), within a few "
                "minutes. Afterwards run again: python3 tests/run.py --live T-49"
            )
            self.skipTest("T-49 is prepared; it goes on after the restart")

    def _after_the_restart(self) -> None:
        saved = json.loads(_SAVED.read_text("utf-8"))
        _SAVED.unlink()
        root = Path(saved["root"])
        box = saved["install"]
        try:
            with Lab(self, minutes=15) as lab:
                name = contract.sandbox_name("t-49")
                lab.env.state = root / "state"
                lab.host.owned.update((name, box))  # made by the first run
                lab.host.ensure_daemon()
                if _boot_time() == saved["boot"]:
                    _end_worker(saved["worker"])
                    self.fail(
                        "the Mac was not restarted; what the first run made is "
                        "removed, so run T-49 again"
                    )
                found = lab.host.sandboxes()
                self.assertIn(name, found)
                if box not in found:
                    self.skipTest(
                        "the install sandbox was gone before any command ran, so "
                        "its recovery was not tried"
                    )
                seen = {found[box]["status"]}
                argv = ("exec", "--project", "t-49", "--wait", str(WAIT_S))
                running = lab.env.start(*argv, "--", "true")
                while running.popen.poll() is None:
                    entry = lab.host.sandboxes().get(box)
                    if entry:
                        seen.add(entry["status"])
                    time.sleep(0.2)
                lab.check(running.finish(), 0)
                self.assertNotIn("running", seen, "the install sandbox was started")
                self.assertNotIn(box, lab.host.sandboxes())
                self.assertEqual(lab.job("t-49", saved["job"])["state"], "lost")
                self.assertEqual(digest(lab, "t-49", *PACKAGE_SET), saved["old"])
                self.assertEqual(node_version(lab, "t-49", _VERSION), "2.1.2")
                self.assertEqual(leftovers(lab, "t-49"), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)


class Policy(unittest.TestCase):
    """The global policy changes, or cannot be read, during an install."""

    @live("T-74", "H")
    def test_t74_the_policy_during_an_install(self) -> None:
        """A global allow rule, one failed read, and reads that keep failing.

        The policy is made unreadable for cabin1 alone, by a program in front of
        sbx that fails ``policy ls``. With the worker killed, the watchdog deletes
        the install sandbox because the worker is gone: an install cannot go on
        then, so one failed read is not tried with it, and the exit code is that
        of a lost install unless the watchdog saw the rule first.
        """
        cases = (
            ("rule", False, {8}),
            ("rule", True, {8, 10}),
            ("once", False, {0}),
            ("always", False, {10}),
            ("always", True, {10}),
        )
        with Lab(self, "t-74", minutes=30) as lab:
            lab.owner_session(
                f"a global allow rule for {GLOBAL_RULE}, twice for a few seconds",
                "removing the rule",
            )
            folder = lab.env.tmp / "shim"
            folder.mkdir()
            shim = folder / "sbx"
            shim.write_text(_SHIM.format(folder=folder, sbx=lab.host.program), "utf-8")
            shim.chmod(0o700)
            lab.env.extra["PATH"] = f"{folder}:{lab.env.environ()['PATH']}"
            lab.create("t-74")
            write_files(lab, "t-74", {"package.json": package_json({"ms": "2.1.3"})})
            for fault, kill, codes in cases:
                with self.subTest(fault=fault, worker_killed=kill):
                    lab.restart_clock()
                    self._one_case(lab, folder, fault, kill, codes)
            lab.execute("t-74", "true")
            self.assertEqual(leftovers(lab, "t-74"), [])

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _one_case(
        self, lab: Lab, folder: Path, fault: str, kill: bool, codes: set[int]
    ) -> None:
        (folder / "failed").unlink(missing_ok=True)
        running = pause_install(lab, "t-74", "install", "--update-lockfile")
        box = install_sandbox(lab, "t-74")
        worker = lab.record("t-74", running_job(lab, "t-74"))["worker_pid"]
        rule = lab.global_allow() if fault == "rule" else contextlib.nullcontext()
        try:
            with rule:
                if fault != "rule":
                    (folder / fault).touch()
                start = time.monotonic()
                if kill:
                    os.kill(worker, signal.SIGKILL)
                if fault == "once":
                    lab.until((folder / "failed").exists, 12, "a read fails", 0.2)
                    time.sleep(12)  # two more checks of the watchdog
                    self.assertIn(box, lab.host.sandboxes(), "deleted for one error")
                else:
                    lab.until(
                        lambda: box not in lab.host.sandboxes(),
                        12,  # "about 5 seconds", with the reads and the removal
                        "the install sandbox is deleted",
                        0.2,
                    )
                    say(
                        f"{fault}, worker killed {kill}: the install sandbox was gone "
                        f"after {time.monotonic() - start:.1f} s"
                    )
                running.release()
                result = running.finish(timeout=900)
        finally:
            (folder / "always").unlink(missing_ok=True)
            (folder / "once").unlink(missing_ok=True)
        lab.check(result, None)
        lab.env.settle(180)
        self.assertIn(result.code, codes, result.stdout)
        self.assertNotIn(box, lab.host.sandboxes())


if __name__ == "__main__":
    kit.live.say("run these with: python3 tests/run.py --live T-nn")
