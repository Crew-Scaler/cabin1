"""Live acceptance tests of Core that affect the whole host, kind H.

Only the owner runs them, at a terminal, one at a time, with no sandbox of their
own running (``workflow/gates.md``, "Owner-present sessions"):

    python3 tests/run.py --live T-07

Each says what it changes, asks before it does it, and undoes it however the
test ends.
"""

from __future__ import annotations

import signal
import sys
import unittest

import kit.live
from kit.live import GLOBAL_RULE, Lab, global_allows, live, say

from cabin1 import contract

_RESTART = "SSH agent forwarding on and off again, each with `sbx daemon restart`"
_UNDO = "setting it to false and restarting the daemon"


class Forwarding(unittest.TestCase):
    """SSH agent forwarding turned on from outside cabin1."""

    @live("T-07", "H")
    def test_t07_drift_is_reported_and_blocks(self) -> None:
        """``doctor`` reports it; work commands exit 8."""
        with Lab(self, "t-07") as lab:
            lab.owner_session(_RESTART, _UNDO)
            lab.create("t-07")
            lab.execute("t-07", "true")
            with lab.forwarding_on(restart=True):
                report = lab.cabin("doctor", "--json", expect=8).data
                self.assertIn(
                    "ssh-agent-forwarding", [f["check"] for f in report["findings"]]
                )
                blocked = lab.execute("t-07", "true", expect=8).data
                self.assertIn(
                    "ssh-agent-forwarding", [f["check"] for f in blocked["findings"]]
                )
                lab.cabin(*("run", "--project", "t-07", "--", "true"), expect=8)
                lab.create("t-07", expect=8)
            lab.execute("t-07", "true")

    @live("T-38", "H")
    def test_t38_setup_does_not_restart_the_daemon(self) -> None:
        """A needed restart is reported while a sandbox runs; nothing restarts."""
        with Lab(self, "t-38") as lab:
            name = contract.sandbox_name("t-38")
            lab.require_setup_safe()
            lab.owner_session(_RESTART, _UNDO)
            lab.create("t-38")
            with lab.forwarding_on(restart=True):
                session = lab.host.hold(name, 600)
                # Forwarding is on for this test; the policy must still be safe.
                self.assertEqual(global_allows(lab.host.rules()), [])
                data = lab.cabin("setup", "--json", expect=8, timeout=300).data
                self.assertIs(data["restart_needed"], True)
                self.assertIn(name, data["running_sandboxes"])
                self.assertIn(
                    "daemon-restart-needed", [f["check"] for f in data["findings"]]
                )
                self.assertEqual(lab.host.forwarding(), "false")
                self.assertIsNone(session.poll(), "the daemon was restarted")
                self.assertEqual(lab.host.status(name), "running")

    @live("T-68", "H")
    def test_t68_forwarding_turned_on_during_a_job(self) -> None:
        """The sandbox is stopped within about a minute."""
        with Lab(self, "t-68") as lab:
            lab.owner_session(
                "SSH agent forwarding on, without a daemon restart", "setting it false"
            )
            lab.create("t-68")
            job = lab.start_job("t-68", "sleep 400")
            with lab.forwarding_on(restart=False):
                lab.stopped("t-68", 100)
                record = lab.ended("t-68", job, 30)
                self.assertEqual(record["state"], "failed", record)
                self.assertIn("exposed", record["message"])


class HostEvents(unittest.TestCase):
    """Sleep, a stopped daemon and a global allow rule."""

    @live("T-48", "H")
    def test_t48_the_host_sleeps_during_a_job(self) -> None:
        """The job goes on or is ``lost``; sleep does not count for its deadline."""
        with Lab(self, "t-48", minutes=20) as lab:
            lab.owner_session("the Mac sleeps for at least 5 minutes", "waking it")
            lab.create("t-48")
            job = lab.start_job("t-48", "sleep 200; echo end", timeout_s=240)
            clock = contract.clock()
            wall, awake = clock.now(), clock.awake()
            signal.alarm(0)
            say(
                "Put the Mac to sleep now (Apple menu, Sleep). Wake it after at "
                "least 5 minutes, then press Enter."
            )
            sys.stdin.readline()
            lab.restart_clock()
            slept = (clock.now() - wall) - (clock.awake() - awake)
            self.assertGreater(
                slept, 240, "the host did not sleep longer than the job timeout"
            )
            record = lab.ended("t-48", job, 330)
            self.assertIn(record["state"], ("succeeded", "lost"), record)
            self.assertEqual(lab.job("t-48", job)["state"], record["state"])
            if record["state"] == "succeeded":
                self.assertIn("end", lab.job_output("t-48", job))

    @live("T-50", "H")
    def test_t50_the_daemon_stops_during_a_job(self) -> None:
        """``status`` answers; commands recover or exit 10; the job ends right."""
        with Lab(self, "t-50") as lab:
            lab.owner_session("`sbx daemon stop`", "starting the daemon again")
            lab.create("t-50")
            job = lab.start_job("t-50", "sleep 300")
            try:
                lab.host.sbx("daemon", "stop")
                status = lab.cabin("status", "--json").data
                self.assertIn(status["live"], ("ok", "unknown"))
                self.assertIn("t-50", [p["project"] for p in status["projects"]])
                during = lab.execute("t-50", "true", expect=None)
                self.assertIn(during.code, (0, 10), during.stdout)
                record = lab.ended("t-50", job, 150)
                # It was cut off: not succeeded, timed out or cancelled.
                self.assertIn(record["state"], ("lost", "failed"), record)
                self.assertEqual(lab.job("t-50", job)["state"], record["state"])
            finally:
                signal.alarm(0)
                if lab.host.sbx("ls", "--json", check=False).returncode:
                    lab.host.restart_daemon()
                say("The sbx daemon answers again.")
                lab.restart_clock()
            self.assertNotIn("sleep 300", lab.processes("t-50"))

    @live("T-67", "H")
    def test_t67_a_global_allow_rule_during_a_job(self) -> None:
        """The job finishes without network access; new commands exit 8."""
        with Lab(self, "t-67") as lab:
            lab.owner_session(
                f"a global allow rule for {GLOBAL_RULE}, for a few seconds",
                "removing the rule",
            )
            lab.create("t-67")
            job = lab.start_job(
                "t-67",
                "for i in $(seq 1 60); do curl -s -o /dev/null -m 5 "
                "-w '%{http_code}\\n' https://example.com/; sleep 1; done; echo end",
            )

            def answers() -> list[str]:
                return lab.job_output("t-67", job).split()

            lab.until(lambda: len(answers()) >= 3, 60, "the job sends requests")
            with lab.global_allow():
                added = global_allows(lab.host.rules())
                self.assertIn(
                    GLOBAL_RULE, [r for rule in added for r in rule["resources"]]
                )
                sent = len(answers())
                blocked = lab.execute("t-67", "true", expect=8).data
                self.assertIn(
                    "global-allow-rules", [f["check"] for f in blocked["findings"]]
                )
                lab.until(
                    lambda: len(answers()) >= sent + 3, 30, "requests under the rule"
                )
            record = lab.ended("t-67", job, 200)
            self.assertEqual(record["state"], "succeeded", record)
            self.assertEqual(answers()[-1], "end")
            self.assertLessEqual(set(answers()[:-1]), {"403", "000"})
            log = lab.host.policy_log(contract.sandbox_name("t-67"))
            self.assertFalse(
                [e for e in log["allowed"] if e["host"].startswith("example.com")]
            )


if __name__ == "__main__":
    kit.live.say("run these with: python3 tests/run.py --live T-nn")
