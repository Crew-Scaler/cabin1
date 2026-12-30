"""Tests of project locks and places for running sandboxes (unit C2).

Run as a program with arguments, this file is a process that holds a lock or a
place until it is killed.
"""

from __future__ import annotations

import contextlib
import itertools
import shutil
import subprocess  # nosec B404  # runs this file and a sleeper
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Collection, Iterator
from pathlib import Path
from unittest import mock

import kit

from cabin1 import contract, locks

PROGRAM = kit.REPO / "tests" / "test_locks.py"
MODES = (contract.Lock.SHARED, contract.Lock.JOB, contract.Lock.EXCLUSIVE)


def holder(
    item: str = "h1", command: str = "exec", deadline: str | None = None
) -> contract.Active:
    """Return what a holder says about itself."""
    return {"id": item, "command": command, "deadline": deadline}


def take(
    mode: contract.Lock,
    wait_s: float = 0.0,
    who: contract.Active | None = None,
    project: str = "t-1",
) -> contextlib.AbstractContextManager[None]:
    """Return the project lock."""
    return locks.project_lock(project, mode, wait_s, who or holder())


def nothing_runs() -> Collection[str]:
    """No sandbox is running."""
    return ()


class StateCase(unittest.TestCase):
    """A test with a state folder of its own."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        patcher = mock.patch.object(contract, "state_root", lambda: self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def child(self, *argv: str) -> subprocess.Popen[str]:
        """Start this file as a holder and wait until it holds."""
        # pylint: disable-next=consider-using-with  # ended in the cleanup
        process = subprocess.Popen(  # nosec B603  # this file
            [sys.executable, str(PROGRAM), str(self.root), *argv],
            stdout=subprocess.PIPE,
            text=True,
        )

        def end() -> None:
            process.kill()
            process.communicate(timeout=30)

        self.addCleanup(end)
        if process.stdout is None:
            raise AssertionError("the holder has no output")
        self.assertEqual(process.stdout.readline(), "ready\n")
        return process

    def refused(
        self, attempt: contextlib.AbstractContextManager[None]
    ) -> contract.CabinError:
        """Return the exit code 5 that the attempt must raise."""
        with self.assertRaises(contract.CabinError) as caught:
            with attempt:
                self.fail("the lock was given")
        self.assertEqual(caught.exception.code, contract.Exit.CONFLICT)
        return caught.exception

    def later(self, seconds: float, action: threading.Event) -> None:
        """Set an event after a while."""
        timer = threading.Timer(seconds, action.set)
        timer.start()
        self.addCleanup(timer.cancel)

    @contextlib.contextmanager
    def held_elsewhere(
        self, make: contextlib.AbstractContextManager[None], release_after: float
    ) -> Iterator[None]:
        """Hold in another thread and release after a while."""
        holding, release = threading.Event(), threading.Event()

        def work() -> None:
            with make:
                holding.set()
                release.wait(30)

        thread = threading.Thread(target=work)
        thread.start()
        try:
            self.assertTrue(holding.wait(10))
            self.later(release_after, release)
            yield
        finally:
            release.set()
            thread.join(30)


class ProjectLockTest(StateCase):
    """The table "What can run together"."""

    def test_every_pair(self) -> None:
        """Each pair runs or waits as the table says."""
        for held, wanted in itertools.product(MODES, repeat=2):
            with self.subTest(held=held, wanted=wanted):
                with take(held, who=holder("first")):
                    if contract.can_run_together(held, wanted):
                        with take(wanted):
                            pass
                    else:
                        error = self.refused(take(wanted))
                        self.assertEqual(error.active, holder("first"))
                        self.assertTrue(error.retryable)

    def test_projects_are_separate(self) -> None:
        """A busy project does not block another one."""
        with take(contract.Lock.EXCLUSIVE):
            with take(contract.Lock.EXCLUSIVE, project="t-2"):
                pass

    def test_modes_without_a_lock_are_refused(self) -> None:
        """NONE and AS_NEEDED are not ways to hold a project."""
        for mode in (contract.Lock.NONE, contract.Lock.AS_NEEDED):
            with self.assertRaises(ValueError):
                with take(mode):
                    pass

    def test_active_names_the_job(self) -> None:
        """T-27: the job's id and deadline, also beside an exec."""
        job = holder("job-1", "run", "2030-01-01T00:00:00Z")
        with take(contract.Lock.SHARED, who=holder("e-1")):
            with take(contract.Lock.JOB, who=job):
                for wanted in (contract.Lock.JOB, contract.Lock.EXCLUSIVE):
                    error = self.refused(take(wanted))
                    self.assertEqual(error.active, job)
                    self.assertEqual(error.next, "cabin1 status --project t-1 --json")

    def test_next_waits_for_a_recorded_job(self) -> None:
        """With a job record, ``next`` waits for that job."""
        record = contract.paths().job("t-1", "job-1")
        record.parent.mkdir(parents=True)
        record.write_text("{}", "utf-8")
        with take(contract.Lock.JOB, who=holder("job-1", "run")):
            error = self.refused(take(contract.Lock.EXCLUSIVE))
        self.assertEqual(
            error.next, "cabin1 job --project t-1 --id job-1 --wait 90 --json"
        )

    def test_waiting_ends(self) -> None:
        """Waiting lasts as long as asked and ends with 5."""
        with take(contract.Lock.EXCLUSIVE):
            start = time.monotonic()
            self.refused(take(contract.Lock.SHARED, wait_s=0.3))
            self.assertGreaterEqual(time.monotonic() - start, 0.29)
            self.assertLess(time.monotonic() - start, 10)

    def test_waiting_succeeds(self) -> None:
        """A lock that is released while waiting is taken."""
        with self.held_elsewhere(take(contract.Lock.EXCLUSIVE), 0.2):
            with take(contract.Lock.EXCLUSIVE, wait_s=10):
                pass

    def test_a_refused_attempt_holds_nothing(self) -> None:
        """A job that was refused leaves no half of its two locks behind."""
        with take(contract.Lock.EXCLUSIVE):
            self.refused(take(contract.Lock.JOB))
        with take(contract.Lock.EXCLUSIVE):
            pass
        with take(contract.Lock.JOB):
            self.refused(take(contract.Lock.EXCLUSIVE))
        with take(contract.Lock.JOB):
            pass

    def test_kill_releases(self) -> None:
        """A lock cannot go stale: ``kill -9`` frees it."""
        process = self.child("lock", contract.Lock.JOB.value)
        self.refused(take(contract.Lock.EXCLUSIVE))
        self.assertEqual(len(locks.holders("t-1")), 1)
        process.kill()
        process.wait(timeout=30)
        self.assertEqual(locks.holders("t-1"), [])
        with take(contract.Lock.EXCLUSIVE):
            pass

    def test_children_do_not_inherit(self) -> None:
        """A child process, such as sbx, does not keep the lock."""
        with take(contract.Lock.EXCLUSIVE):
            # pylint: disable-next=consider-using-with  # ended below
            sleeper = subprocess.Popen(  # nosec B603  # fixed command line
                [sys.executable, "-c", "import time; time.sleep(60)"],
                close_fds=False,
            )
        try:
            with take(contract.Lock.EXCLUSIVE):
                self.assertIsNone(sleeper.poll())
        finally:
            sleeper.kill()
            sleeper.wait(timeout=30)

    def test_holders(self) -> None:
        """Every holder is listed while it holds, and only then."""
        self.assertEqual(locks.holders("t-1"), [])
        self.assertFalse(contract.paths().project("t-1").exists())
        with take(contract.Lock.SHARED, who=holder("a")):
            with take(contract.Lock.SHARED, who=holder("b", "cp")):
                found = sorted(locks.holders("t-1"), key=lambda h: h["id"])
                self.assertEqual(found, [holder("a"), holder("b", "cp")])
        self.assertEqual(locks.holders("t-1"), [])

    def test_folders_are_for_the_owner_only(self) -> None:
        """Folders that the lock creates are closed to others."""
        with take(contract.Lock.SHARED):
            folder = contract.paths().project("t-1")
            self.assertEqual(folder.stat().st_mode & 0o077, 0)


class FileLockTest(StateCase):
    """Locks of single files."""

    def test_one_holder(self) -> None:
        """The second one gets False, and True after the release."""
        path = self.root / "locks" / "setup.lock"
        with locks.file_lock(path) as first:
            self.assertTrue(first)
            with locks.file_lock(path) as second:
                self.assertFalse(second)
        with locks.file_lock(path) as third:
            self.assertTrue(third)

    def test_is_locked(self) -> None:
        """Only an existing file that someone holds is locked."""
        path = self.root / "a.lock"
        self.assertFalse(locks.is_locked(path))
        self.assertFalse(path.exists())
        with locks.file_lock(path):
            self.assertTrue(locks.is_locked(path))
        self.assertFalse(locks.is_locked(path))

    def test_a_removed_file_is_not_the_lock(self) -> None:
        """Whoever waited for a removed file locks the file at the path."""
        path = self.root / "a.lock"
        holding = threading.Event()

        def remove_later() -> None:
            with locks.file_lock(path):
                holding.set()
                time.sleep(0.2)
                path.unlink()

        thread = threading.Thread(target=remove_later)
        thread.start()
        self.assertTrue(holding.wait(10))
        with locks.file_lock(path, 10) as got:
            thread.join(30)
            self.assertTrue(got)
            self.assertTrue(locks.is_locked(path))


class PlacesTest(StateCase):
    """Places for running sandboxes."""

    def test_limit(self) -> None:
        """Reserved places count."""
        with locks.places(["a", "b"], 3, nothing_runs, 0):
            with locks.places(["c"], 3, nothing_runs, 0):
                self.refused(locks.places(["d"], 3, nothing_runs, 0))
        with locks.places(["d"], 1, nothing_runs, 0):
            pass

    def test_running_sandboxes_count(self) -> None:
        """A running name needs no new place; others do."""

        def running() -> set[str]:
            return {"a", "b", "c"}

        self.refused(locks.places(["d"], 3, running, 0))
        with locks.places(["a"], 3, running, 0):
            pass

    def test_all_or_none(self) -> None:
        """Two places are not reserved half."""

        def running() -> set[str]:
            return {"x"}

        self.refused(locks.places(["a", "b"], 2, running, 0))
        with locks.places(["a"], 2, running, 0):
            pass

    def test_a_reserved_running_sandbox_keeps_its_place(self) -> None:
        """A sandbox that stops by itself does not give up its place."""
        with locks.places(["a"], 1, lambda: {"a"}, 0):
            self.refused(locks.places(["b"], 1, nothing_runs, 0))

    def test_waits_for_a_place(self) -> None:
        """T-79: one waits for the other when both need two places."""
        first = locks.places(["a", "a.install-1"], 2, nothing_runs, 0)
        with self.held_elsewhere(first, 0.2):
            with locks.places(["b", "b.install-2"], 2, nothing_runs, 10):
                pass

    def test_kill_releases(self) -> None:
        """A killed process gives its places back."""
        process = self.child("places", "a", "b")
        self.refused(locks.places(["c"], 2, nothing_runs, 0))
        process.kill()
        process.wait(timeout=30)
        with locks.places(["c", "d"], 2, nothing_runs, 0):
            pass

    def test_more_than_the_limit(self) -> None:
        """What can never fit is not retried."""
        with self.assertRaises(contract.CabinError) as caught:
            with locks.places(["a", "b"], 1, nothing_runs, 30):
                self.fail("the places were given")
        self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)

    def test_active_names_the_work_that_has_a_place(self) -> None:
        """Exit code 5 says what is using a place, if something is."""
        job = holder("job-1", "run")
        name = contract.sandbox_name("t-2")
        with take(contract.Lock.JOB, who=job, project="t-2"):
            error = self.refused(locks.places(["a"], 1, lambda: {name}, 0))
        self.assertEqual(error.active, job)
        error = self.refused(locks.places(["a"], 1, lambda: {name}, 0))
        self.assertIsNone(error.active)


def hold(argv: list[str]) -> None:
    """Hold a lock or places until killed."""
    root, what, rest = Path(argv[0]), argv[1], argv[2:]
    setattr(contract, "state_root", lambda: root)
    held = (
        take(contract.Lock(rest[0]))
        if what == "lock"
        else locks.places(rest, len(rest), nothing_runs, 0)
    )
    with held:
        print("ready", flush=True)
        time.sleep(120)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        hold(sys.argv[1:])
    else:
        unittest.main()
