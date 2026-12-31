"""Tests of the watchdog of an install sandbox (unit D5, design 8), kind A.

The watchdog runs as a real process beside the replaced sbx. The test plays the
worker: it starts the watchdog, says how far the install is, and changes the
host.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from collections.abc import Callable
from typing import Any
from unittest import mock

from kit import env as kit_env
from kit import fakesbx
from kit.clock import OffsetClock

from cabin1 import contract, operations, sbx, state, watchdog

PROJECT = "t-1"
INSTALL = "cabin1-t-1.install-ab12"
JOB = "20261230000000-0000abcd"
LIMITS = {"sbx_retry_wait_s": 0, "sbx_kill_after_s": 1, "stop_timeout_s": 3}
# The watchdog looks every 5 seconds; this much longer is still "about".
ABOUT_S = 8


class WatchdogCase(unittest.TestCase):
    """A host with an install sandbox and its registry rule."""

    def setUp(self) -> None:
        self.env = kit_env.Env()
        self.addCleanup(self.env.close)
        self.fake = self.env.fake
        for patch in (
            mock.patch.dict(os.environ, self.env.environ(), clear=True),
            mock.patch.object(contract, "state_root", lambda: self.env.state),
            mock.patch.object(contract, "CLOCK", OffsetClock(self.env.clock.path)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.configure()
        self.guards: list[watchdog.Guard] = []
        self.addCleanup(self.stop_guards)

    def configure(self, **limits: int) -> None:
        """Write the owner configuration."""
        config = {"format": contract.FORMAT, "limits": {**LIMITS, **limits}}
        (self.env.state / "config.json").write_text(json.dumps(config), "utf-8")

    def stop_guards(self) -> None:
        """Let every watchdog of the test end."""
        for guard in self.guards:
            guard.end()
            guard.wait(30)

    def add_install(self) -> None:
        """Add the install sandbox as cabin1 makes it."""
        self.fake.add_sandbox(INSTALL)
        sbx.Sbx(state.load_limits()).allow_registry(INSTALL, "pypi.org")

    def start(self, seconds: float = 600, sandbox: str = INSTALL) -> watchdog.Guard:
        """Start the watchdog as the worker does."""
        guard = watchdog.start(PROJECT, sandbox, JOB, contract.Deadline.after(seconds))
        self.guards.append(guard)
        return guard

    def running(self) -> watchdog.Guard:
        """Return the watchdog of an install sandbox that exists."""
        guard = self.start()
        guard.creating()
        self.add_install()
        guard.created()
        return guard

    def there(self) -> bool:
        """Tell whether the install sandbox exists."""
        return INSTALL in self.fake.sandboxes()

    def gone_within(self, seconds: float) -> None:
        """Wait until the install sandbox is deleted."""
        end = time.monotonic() + seconds
        while self.there():
            if time.monotonic() > end:
                raise AssertionError("the install sandbox was not deleted")
            time.sleep(0.05)

    def verdict(self) -> contract.CabinError:
        """Return the verdict, which must be there."""
        found = watchdog.verdict(PROJECT, JOB)
        if found is None:
            self.fail("there is no verdict")
        return found

    def stays(self, seconds: float = ABOUT_S) -> None:
        """Fail if the sandbox is deleted or a verdict is given."""
        time.sleep(seconds)
        self.assertTrue(self.there())
        self.assertIsNone(watchdog.verdict(PROJECT, JOB))

    def dies(self, guard: watchdog.Guard) -> None:
        """Do what the end of the worker does: its pipe closes."""
        stdin: Any = guard.process.stdin
        stdin.close()


class EndTest(WatchdogCase):
    """The install ends, is cancelled, or its worker is gone."""

    def test_end(self) -> None:
        """The sandbox is deleted and the watchdog exits."""
        guard = self.running()
        self.assertTrue(guard.alive())
        self.assertIsNone(watchdog.verdict(PROJECT, JOB))
        guard.end()
        self.assertEqual(guard.wait(30), 0)
        self.assertFalse(self.there())
        self.assertFalse(guard.alive())

    def test_own_session(self) -> None:
        """It survives the terminal and the process group of the worker."""
        guard = self.running()
        self.assertNotEqual(os.getsid(guard.process.pid), os.getsid(0))

    def test_worker_gone(self) -> None:
        """Deleted when the worker ends without a word."""
        guard = self.running()
        self.dies(guard)
        self.gone_within(ABOUT_S)
        self.assertEqual(guard.wait(30), 0)

    def test_worker_gone_during_the_create(self) -> None:
        """A sandbox that appears after the worker ended is deleted too."""
        guard = self.start()
        guard.creating()
        self.dies(guard)
        time.sleep(1.5)
        self.assertTrue(guard.alive())
        self.add_install()
        self.gone_within(15)
        self.assertEqual(guard.wait(30), 0)

    def not_confirmed(self) -> watchdog.Guard:
        """Return the watchdog of a create that did not say that it worked."""
        ctx = contract.Context(contract.discover().get("install"), {})
        operations.keep_name(ctx, INSTALL)  # as the worker does before it starts
        guard = self.start()
        guard.creating()
        return guard

    def appears_later(self, guard: watchdog.Guard) -> None:
        """The name is kept, and what appears under it is deleted."""
        time.sleep(1.5)
        self.assertTrue(operations.kept_file(INSTALL).is_file())
        self.assertTrue(guard.alive())
        self.add_install()
        self.gone_within(15)

    def test_end_of_a_create_that_is_not_confirmed(self) -> None:
        """``sbx create`` timed out on the host; the daemon may still work."""
        guard = self.not_confirmed()
        guard.end()
        self.appears_later(guard)
        self.assertEqual(guard.wait(30), 0)
        self.assertFalse(operations.kept_file(INSTALL).exists())

    def test_deadline_during_the_create(self) -> None:
        """The name stays while the create runs, also past the deadline."""
        guard = self.not_confirmed()
        self.env.clock.advance(601)
        self.appears_later(guard)
        guard.end()
        self.assertEqual(guard.wait(30), 0)

    def test_create_that_makes_nothing(self) -> None:
        """The watchdog gives up after a while and leaves the name."""
        self.configure(create_timeout_s=3)
        guard = self.not_confirmed()
        guard.end()
        self.assertEqual(guard.wait(30), 0)
        self.assertTrue(operations.kept_file(INSTALL).is_file())

    def test_deadline(self) -> None:
        """Deleted when the deadline passes; host sleep does not count."""
        self.running()
        self.env.clock.host_sleep(3600)
        self.stays(1)
        self.env.clock.advance(601)
        self.gone_within(ABOUT_S)

    def test_job_cancelled(self) -> None:
        """Deleted when the job is asked to end."""
        for suffix in (".cancel", ".lost"):
            with self.subTest(suffix=suffix):
                guard = self.running()
                jobs = contract.paths().job(PROJECT, JOB).parent
                jobs.mkdir(parents=True, exist_ok=True)
                (jobs / (JOB + suffix)).touch()
                self.gone_within(ABOUT_S)
                (jobs / (JOB + suffix)).unlink()
                guard.end()
                guard.wait(30)

    def test_job_stopped(self) -> None:
        """Deleted when the worker stops the job's sandbox."""
        self.running()
        record = {"format": 1, "state": "running", "stopped": True}
        state.write_record(contract.paths().job(PROJECT, JOB), record)
        self.gone_within(ABOUT_S)

    def test_only_install_sandboxes(self) -> None:
        """It never deletes anything else."""
        for name in ("cabin1-t-1", "cabin1-t-2.install-ab12", "other"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.start(sandbox=name)


class PolicyTest(WatchdogCase):
    """The policy and the rules of the sandbox are checked every 5 seconds."""

    def refused(self, change: Callable[[], None], code: int) -> None:
        """Change the host and expect the sandbox to be deleted."""
        guard = self.running()
        change()
        self.gone_within(ABOUT_S)
        self.assertEqual(self.verdict().code, code)
        guard.end()
        self.assertEqual(guard.wait(30), 0)

    def test_global_allow_rule(self) -> None:
        """Exit code 8 (T-67, T-74)."""
        self.refused(lambda: self.fake.add_rule(None, "example.com:443"), 8)
        self.assertEqual(self.verdict().next, "ask_owner")

    def test_no_deny_all(self) -> None:
        """The global deny rule is gone while installing: exit code 8 (design 8)."""

        def remove_deny_all() -> None:
            # pylint: disable-next=protected-access  # as another program would
            with fakesbx._state(self.fake.data) as held:
                held["rules"] = [
                    r for r in held["rules"] if r["name"] != "default-deny-all"
                ]

        self.refused(remove_deny_all, 8)
        self.assertIn("deny-all", self.verdict().message)

    def test_rule_on_the_sandbox(self) -> None:
        """A rule that cabin1 did not add: exit code 8 (T-87)."""
        self.refused(lambda: self.fake.add_rule(INSTALL, "example.com:443"), 8)

    def test_allow_rule_without_methods(self) -> None:
        """A registry host with every method is not cabin1's rule."""
        self.refused(lambda: self.fake.add_rule(INSTALL, "pypi.org:443"), 8)

    def test_unreadable_once(self) -> None:
        """It is read again and the install goes on."""
        self.running()
        self.fake.on("policy", "ls", exit=1, times=1)
        self.stays()

    def test_unreadable_for_good(self) -> None:
        """Exit code 10."""
        self.refused(lambda: self.fake.on("policy", "ls", exit=1), 10)
        self.assertTrue(self.verdict().retryable)

    def test_policy_hangs(self) -> None:
        """A check that does not answer counts as unreadable."""
        self.running()
        self.fake.on("policy", "ls", hang=True)
        self.gone_within(30)
        self.assertEqual(self.verdict().code, 10)

    def test_published_port(self) -> None:
        """An exposed install sandbox is deleted within a minute."""
        self.running()
        self.fake.set_sandbox(INSTALL, ports=[{"host_port": 1, "sandbox_port": 1}])
        self.env.clock.advance(61)
        self.gone_within(ABOUT_S + 2)
        self.assertEqual(self.verdict().code, 8)

    def test_bad_before_the_create(self) -> None:
        """The verdict is there at once; a sandbox made later is deleted."""
        self.fake.add_rule(None, "example.com:443")
        guard = self.start()
        self.assertEqual(self.verdict().code, 8)
        guard.creating()
        self.fake.add_sandbox(INSTALL)
        guard.created()
        self.gone_within(ABOUT_S)


class DeleteTest(WatchdogCase):
    """An install sandbox that cannot be deleted (T-66, T-76)."""

    def test_fails_for_a_while(self) -> None:
        """Tried again until it works."""
        guard = self.running()
        self.fake.on("rm", exit=1, stderr="error: boom\n", times=4)
        guard.end()
        self.assertEqual(guard.wait(30), 0)
        self.assertFalse(self.there())

    def test_fails_for_good(self) -> None:
        """Stopped, its allow rules removed, a deny rule added; then given up."""
        guard = self.running()
        self.fake.on("rm", exit=1, stderr="error: boom\n")
        guard.end()
        self.assertEqual(guard.wait(30), 0)
        self.assertEqual(self.fake.sandboxes()[INSTALL]["status"], "stopped")
        rules = [r for r in self.fake.rules() if r.get("sandbox_id") == INSTALL]
        self.assertEqual(
            [(r["decision"], r["resources"]) for r in rules], [("deny", ["**"])]
        )
        self.assertTrue(operations.kept_file(INSTALL).is_file())
        self.assertEqual([c for c in self.fake.calls() if c["argv"][0] == "exec"], [])

    def test_sbx_does_not_answer(self) -> None:
        """Deleted once sbx answers (T-76)."""
        self.configure(sbx_timeout_s=2, sbx_attempts=1, stop_timeout_s=10)
        guard = self.running()
        self.fake.on("ls", hang=True, times=2)
        self.dies(guard)
        self.gone_within(40)

    def test_discard(self) -> None:
        """Nothing for a sandbox that is gone; its kept name is removed."""
        client = sbx.Sbx(state.load_limits())
        ctx = contract.Context(contract.discover().get("install"), {})
        self.assertIsNone(watchdog.discard(ctx, client, INSTALL))
        self.add_install()
        self.assertIsNone(watchdog.discard(ctx, client, INSTALL))
        self.assertFalse(self.there())
        self.assertFalse(operations.kept_file(INSTALL).exists())
        self.add_install()
        self.fake.on("rm", exit=1, stderr="error: boom\n")
        problem = watchdog.discard(ctx, client, INSTALL)
        self.assertIn(INSTALL, problem or "")
        self.assertTrue(operations.kept_file(INSTALL).is_file())


if __name__ == "__main__":
    unittest.main()
