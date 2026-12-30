"""Tests of the test kit, including the cases in which it must fail (C0).

The toy commands in kit/toy.py are small correct and broken commands.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess  # nosec B404  # talks to the replaced sbx
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import kit
from kit import clock, common, env, guard, jsoncheck, processes, snapshot, toy

from cabin1 import contract, defaults

ERROR: dict[str, Any] = {
    "ok": False,
    "command": "status",
    "exit_code": 10,
    "changed": "no",
    "warnings": [],
    "message": "sbx did not answer.",
    "retryable": True,
    "retry_after_s": 5,
    "next": "cabin1 status --json",
}


class KitCase(unittest.TestCase):
    """A test with its own state folder and replaced sbx."""

    def make_env(self, **options: Any) -> env.Env:
        """Return a fresh environment that is removed after the test."""
        made = env.Env(program=toy.PROGRAM, **options)
        self.addCleanup(made.close)
        return made


class FakeSbxTest(KitCase):
    """The replaced sbx."""

    def sbx(self, made: env.Env, *argv: str, **options: Any) -> Any:
        """Call the replaced sbx the way cabin1 does."""
        return subprocess.run(  # nosec B603  # the replaced sbx
            [str(made.fake.program), *argv],
            capture_output=True,
            env={},
            timeout=30,
            check=False,
            **options,
        )

    def create(self, made: env.Env, name: str) -> Any:
        """Create a sandbox with the flags used in the trial."""
        return self.sbx(
            made,
            "create",
            "shell",
            "--name",
            name,
            "-t",
            contract.image_pin().ref,
            "--pull",
            "missing",
            "--deny-network",
            "**",
            "--cpus",
            "2",
            "--memory",
            "4g",
            "--skills",
            "off",
            "--static-mcp",
            "none",
            "--no-input",
        )

    def test_clean_calls_pass(self) -> None:
        """Calls with --no-input are accepted and recorded."""
        made = self.make_env()
        self.assertEqual(self.sbx(made, "ls", "--json", "--no-input").returncode, 0)
        self.sbx(made, "exec", "--no-input", "cabin1-t-1", "tool", "--cloud")
        made.fake.assert_clean()
        self.assertEqual([c["argv"][0] for c in made.fake.calls()], ["ls", "exec"])

    def test_fails_without_no_input_or_with_cloud(self) -> None:
        """Must fail: a call without --no-input, or with --cloud."""
        for argv in (
            ["ls", "--json"],
            ["ls", "--json", "--no-input", "--cloud"],
            ["--cloud", "ls", "--no-input"],
            ["exec", "cabin1-t-1", "true", "--no-input"],
            ["policy", "approval", "allow", "x", "--no-input"],
            ["secret", "set", "--no-input"],
            ["daemon", "stop"],
            ["daemon", "restart", "--no-input"],
        ):
            with self.subTest(argv=argv):
                made = self.make_env(expect_violations=True)
                self.assertNotEqual(self.sbx(made, *argv).returncode, 0)
                with self.assertRaises(AssertionError):
                    made.fake.assert_clean()

    def test_a_command_under_test_is_caught(self) -> None:
        """A cabin1 command that makes such a call fails the check."""
        for name in ("no-input", "cloud"):
            with self.subTest(name=name):
                made = self.make_env(expect_violations=True)
                made.run(name)
                with self.assertRaises(AssertionError):
                    made.fake.assert_clean()

    def test_answers_from_samples(self) -> None:
        """A sandbox is created, listed, inspected, stopped and removed."""
        made = self.make_env()
        self.assertEqual(self.create(made, "cabin1-t-1").returncode, 0)
        again = self.create(made, "cabin1-t-1")
        self.assertEqual(again.returncode, 1)
        self.assertIn(b"already exists", again.stderr)
        listed = json.loads(self.sbx(made, "ls", "--json", "--no-input").stdout)
        self.assertEqual(listed[0]["status"], "running")
        self.assertNotIn("state", listed[0])
        seen = json.loads(
            self.sbx(made, "inspect", "cabin1-t-1", "--json", "--no-input").stdout
        )
        self.assertEqual(seen["state"], "running")
        self.assertEqual(seen["image_digest"], contract.image_pin().digest)
        self.assertEqual((seen["cpus"], seen["memory"]), (2, "4g"))
        self.assertEqual(seen["id"], listed[0]["id"])
        rules = json.loads(
            self.sbx(made, "policy", "ls", "cabin1-t-1", "--json", "--no-input").stdout
        )["rules"]
        own = [r for r in rules if r.get("sandbox_id") == "cabin1-t-1"]
        self.assertEqual([r["decision"] for r in own], ["deny"])
        self.assertEqual(
            self.sbx(made, "stop", "cabin1-t-1", "--no-input").returncode, 0
        )
        started = self.sbx(made, "exec", "--no-input", "cabin1-t-1", "true")
        self.assertEqual(started.returncode, 0)
        self.assertIn(b"started", started.stderr)
        self.assertEqual(started.stdout, b"")
        missing = self.sbx(made, "exec", "--no-input", "cabin1-t-1", "no-such-command")
        self.assertEqual(missing.returncode, 127)
        self.assertEqual(
            self.sbx(made, "rm", "cabin1-t-1", "--force", "--no-input").returncode, 0
        )
        self.assertEqual(made.fake.sandboxes(), {})
        self.assertEqual(
            self.sbx(made, "exec", "--no-input", "cabin1-t-1", "true").returncode, 125
        )
        self.assertEqual(
            self.sbx(made, "inspect", "cabin1-t-1", "--no-input").returncode, 1
        )

    def test_policy_rules(self) -> None:
        """Method rules are http rules, and rm needs --force with --no-input."""
        made = self.make_env()
        self.create(made, "cabin1-t-1")
        self.sbx(
            made,
            "policy",
            "allow",
            "network",
            "--sandbox",
            "cabin1-t-1",
            "pypi.org:443",
            "--method",
            "GET,HEAD",
            "--no-input",
        )
        rule = [r for r in made.fake.rules() if r["decision"] == "allow"][-1]
        self.assertEqual(rule["resource_type"], "http")
        remove = [
            "policy",
            "rm",
            "network",
            "--sandbox",
            "cabin1-t-1",
            "--resource",
            "pypi.org:443",
            "--no-input",
        ]
        refused = self.sbx(made, *remove)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"prompts are disabled", refused.stderr)
        self.assertEqual(self.sbx(made, *remove, "--force").returncode, 0)
        self.assertNotIn(rule, made.fake.rules())

    def test_rules_by_source(self) -> None:
        """--source also copes with a rule that has no provenance."""
        made = self.make_env()
        self.create(made, "cabin1-t-1")
        self.assertTrue([r for r in made.fake.rules() if "provenance" not in r])
        for source, expected in (("kit", []), ("added", [["**"]])):
            done = self.sbx(
                made,
                "policy",
                "ls",
                "cabin1-t-1",
                "--json",
                "--source",
                source,
                "--no-input",
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            rules = json.loads(done.stdout)["rules"]
            self.assertEqual([r["resources"] for r in rules], expected, source)

    def allow(self, made: env.Env, name: str, resource: str) -> None:
        """Allow reading from a registry the way cabin1 does."""
        done = self.sbx(
            made,
            "policy",
            "allow",
            "network",
            "--sandbox",
            name,
            resource,
            "--method",
            "GET,HEAD",
            "--no-input",
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_method_rules_have_the_fields_of_sbx(self) -> None:
        """Rules carry methods and actions as in the samples of sbx 0.57.0."""
        made = self.make_env()
        self.create(made, "cabin1-t-1")
        self.allow(made, "cabin1-t-1", "pypi.org:443")
        deny, allow = made.fake.rules()[-2:]
        self.assertEqual(allow["methods"], ["GET", "HEAD"])
        self.assertEqual(allow["actions"], ["http:request:get", "http:request:head"])
        self.assertEqual(
            allow["http_targets"], [{"host": "pypi.org:443", "path": "/**"}]
        )
        self.assertNotIn("methods", deny)
        self.assertEqual(deny["actions"], ["net:connect:tcp", "net:connect:udp"])

    def test_the_real_checks_pass(self) -> None:
        """cabin1.defaults accepts the replaced sbx without any scripting."""
        made = self.make_env()
        project, install = "cabin1-t-1", "cabin1-t-1.install-ab12"
        self.create(made, project)
        ctx = contract.Context(toy.REGISTRY.get("good"), {})
        path = f"{made.fake.program.parent}:{env.SYSTEM_PATH}"
        with mock.patch.dict(os.environ, {"PATH": path}), mock.patch.object(
            contract, "state_root", lambda: made.state
        ):
            defaults.require_ready(ctx, None)
            self.assertEqual(defaults.sandbox_findings(ctx, project), [])
            made.fake.add_sandbox(install)
            for host in defaults.REGISTRY_HOSTS:
                self.allow(made, install, host)
            found = defaults.sandbox_findings(ctx, install, install=True)
        self.assertEqual(found, [])
        self.assertEqual(ctx.warnings, [])

    def test_outputs_follow_the_samples(self) -> None:
        """df and daemon status answer in the shape of sbx 0.57.0."""
        made = self.make_env()
        usage = self.sbx(made, "df", "--format", "json", "--no-input")
        self.assertEqual(
            sorted(json.loads(usage.stdout)),
            ["containers", "images", "summaries", "volumes"],
        )
        status = self.sbx(made, "daemon", "status", "--no-input").stdout.decode()
        for word in ("Status:", "running", "Socket:", "Logs:"):
            self.assertIn(word, status)

    def test_foreign_rule(self) -> None:
        """A rule that cabin1 did not add can be shown (T-87)."""
        made = self.make_env()
        made.fake.add_sandbox("cabin1-t-1.install-ab12")
        made.fake.add_rule("cabin1-t-1.install-ab12", "example.com:443")
        rules = json.loads(
            self.sbx(made, "policy", "ls", "--json", "--no-input").stdout
        )["rules"]
        self.assertIn(["example.com:443"], [r["resources"] for r in rules])

    def test_fail_and_bad_json_on_request(self) -> None:
        """One scripted answer, then the normal one again."""
        made = self.make_env()
        made.fake.on("ls", stdout="{not json", times=1)
        made.fake.on("version", exit=1, stderr="daemon unreachable\n")
        first = self.sbx(made, "ls", "--json", "--no-input")
        self.assertEqual(first.stdout, b"{not json")
        second = self.sbx(made, "ls", "--json", "--no-input")
        self.assertEqual(json.loads(second.stdout), [])
        self.assertEqual(self.sbx(made, "version", "--no-input").returncode, 1)

    def test_hang_also_ignoring_sigterm(self) -> None:
        """stop can hang forever and survive SIGTERM (T-86)."""
        made = self.make_env()
        made.fake.add_sandbox("cabin1-t-1")
        made.fake.on("stop", hang=True, ignore_term=True)
        with subprocess.Popen(  # nosec B603  # the replaced sbx
            [str(made.fake.program), "stop", "cabin1-t-1", "--no-input"], env={}
        ) as running:
            try:
                made.fake.wait_for_call("stop")
                time.sleep(0.3)
                running.send_signal(signal.SIGTERM)
                with self.assertRaises(subprocess.TimeoutExpired):
                    running.wait(timeout=0.5)
            finally:
                running.kill()
        self.assertEqual(made.fake.sandboxes()["cabin1-t-1"]["status"], "running")

    def test_stdin_is_kept(self) -> None:
        """What is streamed into a sandbox can be looked at."""
        made = self.make_env()
        made.fake.add_sandbox("cabin1-t-1")
        self.sbx(
            made, "exec", "-i", "--no-input", "cabin1-t-1", "tar", "-x", input=b"abc"
        )
        self.assertEqual(made.fake.calls()[-1]["stdin"], "abc")


class StopRunnerTest(KitCase):
    """Commands are killed at a named step and run again."""

    def check(self, name: str) -> None:
        """Run the stop runner on one toy command."""
        processes.check_interruption(
            self.make_env, [name], toy.REGISTRY.get(name).steps
        )

    def test_good_command_passes(self) -> None:
        """A repeatable command ends like an uninterrupted run."""
        self.check("good")

    def test_kill_really_happens(self) -> None:
        """The process is ended with SIGKILL at the step."""
        made = self.make_env()
        self.assertEqual(made.run("good", stop_at="second").code, -signal.SIGKILL)
        self.assertEqual(made.steps_reached(), ["first", "second"])

    def test_fails_on_a_skipped_step(self) -> None:
        """Must fail: a declared step is not reached."""
        with self.assertRaisesRegex(AssertionError, "step"):
            self.check("skip-step")

    def test_fails_on_a_renamed_step(self) -> None:
        """Must fail: a step has another name than declared."""
        with self.assertRaisesRegex(AssertionError, "step"):
            self.check("renamed-step")

    def test_fails_on_a_different_result(self) -> None:
        """A command that does its work twice is found."""
        with self.assertRaisesRegex(AssertionError, "differs"):
            self.check("twice")

    def test_recovery_is_stopped_too(self) -> None:
        """The repeat is killed at each recovery step."""
        processes.check_interruption(
            self.make_env,
            ["recovers"],
            toy.REGISTRY.get("recovers").steps,
            recovery_steps=("undo",),
        )
        with self.assertRaisesRegex(AssertionError, "differs"):
            processes.check_interruption(
                self.make_env,
                ["bad-recovery"],
                toy.REGISTRY.get("bad-recovery").steps,
                recovery_steps=("undo",),
            )


class FingerprintTest(KitCase):
    """What may differ after an interrupted ``run`` was repeated, and no more."""

    STARTED = "  \u2713 sandbox cabin1-t-1 \u2014 started\n"

    def job(self, made: env.Env, ident: str, current: str, errors: str = "") -> None:
        """Write the files of a job."""
        folder = made.state / "projects" / "t-1" / "jobs"
        folder.mkdir(parents=True, exist_ok=True)
        record = {"format": 1, "id": ident, "state": current}
        (folder / f"{ident}.json").write_text(json.dumps(record), "utf-8")
        (folder / f"{ident}.stdout").write_text("out\n", "utf-8")
        (folder / f"{ident}.stderr").write_text(errors, "utf-8")

    def one_job(self, errors: str = "") -> tuple[env.Env, dict[str, Any]]:
        """Return a host with one finished job, and its fingerprint."""
        made = self.make_env()
        self.job(made, "20300101000000-000000aa", "succeeded", errors)
        return made, made.fingerprint()

    def test_a_lost_job_is_left_out(self) -> None:
        """The killed ``run`` leaves its job beside the new one."""
        made, before = self.one_job()
        self.job(made, "20300101000000-000000bb", "lost", "half")
        self.assertEqual(made.fingerprint(), before)

    def test_every_other_job_counts(self) -> None:
        """Must differ: a second job that is not lost."""
        for current in ("running", "succeeded", "failed", "timed_out", "cancelled"):
            with self.subTest(state=current):
                made, before = self.one_job()
                self.job(made, "20300101000000-000000bb", current)
                self.assertNotEqual(made.fingerprint(), before)

    def test_the_start_message_of_sbx_is_left_out(self) -> None:
        """It depends on whether the sandbox was stopped before."""
        _, plain = self.one_job("oops\n")
        _, started = self.one_job(self.STARTED + "oops\n")
        self.assertEqual(started, plain)

    def test_other_output_counts(self) -> None:
        """Must differ: other text, another sandbox, or a later line."""
        _, plain = self.one_job("oops\n")
        for errors in (
            "oops!\n",
            self.STARTED.replace("t-1", "t-2") + "oops\n",
            "oops\n" + self.STARTED,
        ):
            with self.subTest(errors=errors):
                self.assertNotEqual(self.one_job(errors)[1], plain)


class TwoProcessTest(KitCase):
    """Two commands at once, in a chosen order."""

    def test_excluded(self) -> None:
        """The second command waits and returns exit code 5."""
        processes.check_excluded(self.make_env(), ["good"], "first", ["good"])

    def test_alongside(self) -> None:
        """Two shared locks run together."""
        processes.check_alongside(self.make_env(), ["shared"], "first", ["shared"])

    def test_fails_when_a_lock_is_not_taken(self) -> None:
        """Must fail: the first command holds no lock."""
        with self.assertRaises(AssertionError):
            processes.check_excluded(self.make_env(), ["no-lock"], "first", ["good"])

    def test_fails_when_shared_work_is_refused(self) -> None:
        """A command that should run beside another is refused."""
        with self.assertRaises(AssertionError):
            processes.check_alongside(self.make_env(), ["good"], "first", ["good"])

    def test_fails_when_a_child_inherits_the_lock(self) -> None:
        """Must fail: sbx got the descriptor of the lock."""
        made = self.make_env(expect_violations=True)
        made.run("good")
        made.fake.assert_no_inherited(made.state)
        made.run("inherit")
        with self.assertRaisesRegex(AssertionError, "inherited"):
            made.fake.assert_no_inherited(made.state)


class ClockTest(KitCase):
    """Deadlines and expiry times are moved without waiting."""

    def test_deadline_ignores_sleep(self) -> None:
        """The product's deadline counts only time awake."""
        clock.check_deadline(contract.Deadline.after)

    def test_fails_for_a_clock_that_includes_sleep(self) -> None:
        """Must fail: a deadline on wall clock time."""

        class Wall:  # pylint: disable=too-few-public-methods
            """A deadline that is wrong on purpose."""

            def __init__(self, seconds: float) -> None:
                self.end = contract.clock().now() + seconds

            def expired(self) -> bool:
                """Passed by the clock that includes sleep."""
                return contract.clock().now() >= self.end

        with self.assertRaisesRegex(AssertionError, "sleep"):
            clock.check_deadline(Wall)

    def test_child_processes_see_the_clock(self) -> None:
        """A command under test reads the moved clock."""
        made = self.make_env()
        before = made.run("time").data
        made.clock.advance(3600)
        made.clock.host_sleep(1000)
        after = made.run("time").data
        self.assertAlmostEqual(after["awake"] - before["awake"], 3600, delta=60)
        self.assertAlmostEqual(after["now"] - before["now"], 4600, delta=60)


class JsonCheckTest(unittest.TestCase):
    """Exactly one JSON object with all fields."""

    def check(self, data: Any, code: int = 10) -> None:
        """Check one output."""
        jsoncheck.check(json.dumps(data) + "\n", code)

    def test_good(self) -> None:
        """A complete error and a complete success pass."""
        self.check(ERROR)
        self.check(
            {
                "ok": True,
                "command": "status",
                "exit_code": 0,
                "changed": "no",
                "warnings": [],
            },
            0,
        )

    def test_fails_on_a_missing_field(self) -> None:
        """Must fail: a field is missing."""
        for field in ERROR:
            with self.subTest(field=field), self.assertRaises(AssertionError):
                self.check({k: v for k, v in ERROR.items() if k != field})
        with self.assertRaises(AssertionError):
            self.check({**ERROR, "exit_code": 5}, 5)

    def test_fails_on_a_second_object(self) -> None:
        """Must fail: a second object is printed."""
        text = json.dumps(ERROR)
        for output in (text + "\n" + text, text + "x", "note\n" + text, "", "[]"):
            with self.subTest(output=output[:5]), self.assertRaises(AssertionError):
                jsoncheck.check(output, 10)

    def test_fails_on_wrong_values(self) -> None:
        """Wrong codes, wrong next and control characters are refused."""
        for change in (
            {"exit_code": 12},
            {"ok": True},
            {"changed": "maybe"},
            {"warnings": "none"},
            {"message": ""},
            {"retryable": "yes"},
            {"retry_after_s": "5"},
            {"next": "cabin1 nothing"},
            {"next": "sbx daemon restart"},
            {"next": "cabin1 status --no-such-option"},
            {"next": "cabin1 exec --project p"},
            {"next": ""},
            {"message": "a\x1b[0m"},
            {"extra": ["\x00"]},
        ):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.check({**ERROR, **change})
        with self.assertRaises(AssertionError):
            self.check(ERROR, 8)


class NextTest(KitCase):
    """Following next never leads in a circle."""

    def test_ends_at_success_or_owner(self) -> None:
        """A chain that ends is accepted."""
        made = self.make_env()
        made.registry = toy.REGISTRY
        for name in ("good", "ends-at-owner", "points-on"):
            jsoncheck.follow_next(made, made.run(name))

    def test_fails_on_a_circle(self) -> None:
        """Two errors that point to each other are found."""
        made = self.make_env()
        made.registry = toy.REGISTRY
        with self.assertRaisesRegex(AssertionError, "circle"):
            jsoncheck.follow_next(made, made.run("loop-a"))


class SnapshotTest(KitCase):
    """Sandboxes and policy rules before and after."""

    def setUp(self) -> None:
        self.made = self.make_env()
        self.made.fake.add_sandbox("foreign")
        self.before = snapshot.Snapshot.take(self.made.fake)

    def test_unchanged(self) -> None:
        """Nothing changed; own sandboxes may be ignored."""
        self.before.assert_same(snapshot.Snapshot.take(self.made.fake))
        self.made.fake.add_sandbox("cabin1-t-1")
        self.made.fake.add_rule("cabin1-t-1", "**", decision="deny")
        self.before.assert_same(
            snapshot.Snapshot.take(self.made.fake), ignore="cabin1-t-"
        )

    def test_fails_on_a_foreign_change(self) -> None:
        """Must fail: one foreign rule or sandbox was added."""
        changes = {
            "sandbox": lambda: self.made.fake.add_sandbox("other"),
            "global rule": lambda: self.made.fake.add_rule(None, "example.com:443"),
            "rule": lambda: self.made.fake.add_rule("foreign", "example.com:443"),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.setUp()
                change()
                with self.assertRaises(AssertionError):
                    self.before.assert_same(
                        snapshot.Snapshot.take(self.made.fake), ignore="cabin1-t-"
                    )


class StateFolderTest(KitCase):
    """cabin1 under test never uses the real state folder."""

    def test_commands_use_the_test_folder(self) -> None:
        """The state folder is below .cabin1-local/test-state/."""
        made = self.make_env()
        self.assertTrue(
            made.state.is_relative_to(kit.REPO / ".cabin1-local/test-state")
        )
        self.assertEqual(made.run("where").data["state"], str(made.state))

    def test_the_real_caffeinate_is_not_started(self) -> None:
        """A worker of cabin1 under test gets a helper that ends at once."""
        made = self.make_env()
        # Imported the way the worker process imports it.
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from cabin1 import worker; print(worker.CAFFEINATE)"
        )
        shown = subprocess.run(  # nosec B603  # cabin1 under test
            [sys.executable, "-P", "-c", code, str(kit.REPO / "lib")],
            env=made.environ(),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        helper = shown.stdout.strip()
        self.assertNotEqual(helper, "/usr/bin/caffeinate")
        done = subprocess.run(  # nosec B603  # the replacement of the kit
            [helper, "-i", "-w", str(os.getpid())], timeout=10, check=False
        )
        self.assertEqual(done.returncode, 0)

    def test_fails_when_the_real_folder_would_be_used(self) -> None:
        """Must fail: an access to the real state folder."""
        real = guard.real_state_root()
        self.assertEqual(real, contract.state_root())
        for access in (
            # pylint: disable-next=consider-using-with  # has to be refused
            lambda: open(real / "config.json", encoding="utf-8"),
            lambda: (real / "x").mkdir(parents=True),
            lambda: os.listdir(real),
        ):
            with self.assertRaises(guard.Refused):
                access()
        made = self.make_env()
        result = made.run("peek-real")
        self.assertEqual(result.code, 1)
        self.assertIn("real state folder", result.data["message"])

    def test_the_real_sbx_cannot_be_reached(self) -> None:
        """A program called sbx that is not the replaced one is refused."""
        made = self.make_env()
        other = made.root / "other"
        other.mkdir()
        program = other / "sbx"
        program.write_text("#!/bin/sh\nexit 0\n", "utf-8")
        program.chmod(0o755)

        def start(argv: list[str], env_: dict[str, str] | None = None) -> None:
            subprocess.run(argv, env=env_, check=False)  # nosec B603  # to be refused

        for call in (
            lambda: start([str(program)]),
            lambda: start(["sbx"], {"PATH": str(other)}),
            lambda: os.system(f"{program} ls"),  # nosec B605  # has to be refused
        ):
            with self.assertRaises(guard.Refused):
                call()
        self.assertEqual(made.run("real-sbx", path=str(other)).code, 1)

    def test_no_network(self) -> None:
        """Only addresses of this host can be reached."""
        with self.assertRaises(guard.Refused):
            socket.getaddrinfo("example.com", 443)


class CommonChecksTest(KitCase):
    """The common tests fail for commands that behave wrongly."""

    def test_missing_sbx(self) -> None:
        """A command that succeeds without sbx is found."""
        with self.assertRaises(AssertionError):
            common.check_missing_sbx(self.make_env(), toy.REGISTRY.get("quiet"))
        common.check_missing_sbx(self.make_env(), toy.REGISTRY.get("good"))

    def test_unknown_project(self) -> None:
        """A command that accepts an unknown project is found."""
        common.check_unknown_project(self.make_env(), toy.REGISTRY.get("strict"))
        with self.assertRaises(AssertionError):
            common.check_unknown_project(self.make_env(), toy.REGISTRY.get("lax"))

    def test_owner_only(self) -> None:
        """An owner-only command that runs for an agent is found."""
        common.check_owner_only(self.make_env(), toy.REGISTRY.get("owner"))
        with self.assertRaises(AssertionError):
            common.check_owner_only(self.make_env(), toy.REGISTRY.get("open-door"))

    def test_invalid_input(self) -> None:
        """The generated cases are refused by the dispatcher."""
        common.check_invalid_input(self.make_env(), toy.REGISTRY.get("strict"))
        self.assertGreater(len(common.invalid_cases(toy.REGISTRY.get("strict"))), 3)


class BehaviorChecksTest(KitCase):
    """The checks that apply once a unit builds its command."""

    def command(self, name: str) -> contract.Command:
        """Return one toy command."""
        return toy.REGISTRY.get(name)

    def toy_env(self) -> env.Env:
        """An environment whose next fields name toy commands."""
        return self.make_env(registry=toy.REGISTRY)

    def test_blocked_host(self) -> None:
        """A command that uses a sandbox on a blocked host is found."""
        common.check_blocked_host(self.toy_env(), self.command("guarded"))
        with self.assertRaises(AssertionError):
            common.check_blocked_host(self.toy_env(), self.command("unguarded"))

    def test_unreachable_sbx(self) -> None:
        """A command that succeeds although sbx hangs is found."""
        common.check_unreachable_sbx(self.toy_env(), self.command("waits"))
        common.check_unreachable_sbx(self.toy_env(), self.command("status"))
        with self.assertRaises(AssertionError):
            common.check_unreachable_sbx(self.toy_env(), self.command("quiet"))

    def test_pairs(self) -> None:
        """The pair check follows the declared locks."""
        for first, second in (("good", "good"), ("shared", "shared")):
            common.check_pair(self.toy_env(), self.command(first), self.command(second))
        with self.assertRaises(AssertionError):
            common.check_pair(
                self.toy_env(), self.command("no-lock"), self.command("good")
            )

    def test_command_interruption(self) -> None:
        """The stop runner is applied to a command's description."""
        common.check_command_interruption(self.toy_env, self.command("recovers"))
        with self.assertRaises(AssertionError):
            common.check_command_interruption(self.toy_env, self.command("twice"))

    def test_settle_waits_for_processes_left_behind(self) -> None:
        """A worker that outlives its command is waited for."""
        made = self.toy_env()
        self.assertEqual(made.run("background").code, 0)
        self.assertFalse((made.state / "late.txt").exists())
        made.settle()
        self.assertTrue((made.state / "late.txt").exists())


class RunnerImportTest(unittest.TestCase):
    """The kit works without the runner."""

    def test_unittest_discovery(self) -> None:
        """python -m unittest finds the kit and installs the guard."""
        done = env.capture(
            sys.executable,
            "-c",
            "import kit, cabin1.contract\n"
            "from kit import guard\n"
            "assert guard.installed()\n",
            cwd=Path(__file__).parent,
        )
        self.assertEqual(done.returncode, 0, done.stderr)


class OwnerHookTest(KitCase):
    """The owner is shown as present only where nothing real can be touched."""

    def require(self, made: env.Env, **changed: str) -> Any:
        """Ask for the owner's presence in a child process."""
        program = "from cabin1 import presence; presence.require('x')"
        return subprocess.run(  # nosec B603  # this Python, fixed program
            [sys.executable, "-c", program],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            env={**made.environ(), **changed},
            timeout=30,
            check=False,
        )

    def test_the_real_check_refuses_by_default(self) -> None:
        """Without the switch a child has no terminal and is refused."""
        done = self.require(self.make_env())
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("presence was not shown", done.stderr)

    def test_a_test_can_show_the_owner(self) -> None:
        """With the switch the check passes."""
        made = self.make_env()
        made.owner_present = True
        done = self.require(made)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_not_with_another_state_folder(self) -> None:
        """The switch must never work on the owner's own state."""
        made = self.make_env()
        made.owner_present = True
        with tempfile.TemporaryDirectory() as other:
            done = self.require(made, CABIN1_TEST_STATE=other)
        self.assertEqual(done.returncode, 97, done.stderr)

    def test_not_in_a_live_test(self) -> None:
        """With the real sbx allowed, the owner has to be there."""
        made = self.make_env()
        made.owner_present = True
        done = self.require(made, CABIN1_TEST_LIVE="1")
        self.assertEqual(done.returncode, 97, done.stderr)


if __name__ == "__main__":
    unittest.main()
