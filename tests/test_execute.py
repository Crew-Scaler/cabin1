"""Tests of ``exec``, markers and pending stops (unit C7, design 9 and 11).

cabin1 runs as a real process. Run with a cabin1 command line, this file is that
process: the commands of this unit, with ``recovery`` (unit C9) replaced by two
small fakes. ``stop_sandbox`` stops through the replaced sbx.
"""

from __future__ import annotations

import contextlib
import functools
import json
import sys
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

from kit import common
from kit import env as kit_env
from kit import jsoncheck, processes

from cabin1 import contract, copy, execute, locks, recovery, sbx, state

PROJECT = "t-1"
SANDBOX = "cabin1-t-1"
# Shorter limits, so that an sbx that fails or hangs is given up on at once.
SHORT = {"sbx_retry_wait_s": 0, "sbx_kill_after_s": 1, "inner_kill_after_s": 1}


def cli(argv: list[str]) -> int:
    """Run one command of this unit with the recovery of unit C9 replaced."""

    def prepare(_ctx: contract.Context, _project: str, _wait_s: float) -> list[str]:
        return []

    def stop_sandbox(_ctx: contract.Context, name: str) -> bool:
        return sbx.Sbx(state.load_limits()).stop(name)

    setattr(recovery, "prepare", prepare)
    setattr(recovery, "stop_sandbox", stop_sandbox)
    registry = contract.Registry.of(execute.COMMANDS + copy.COMMANDS)
    return contract.main(argv, registry=registry)


def configure(made: kit_env.Env, **limits: int) -> None:
    """Write the owner configuration."""
    config = {"format": contract.FORMAT, "limits": {**SHORT, **limits}}
    (made.state / "config.json").write_text(json.dumps(config), "utf-8")


def make_project(made: kit_env.Env) -> str:
    """Add a project and its sandbox, as ``create`` would; return the ID."""
    digest = contract.image_pin().digest
    sandbox_id = made.fake.add_sandbox(SANDBOX, image_digest=digest)
    made.fake.add_rule(SANDBOX, "**", "deny")
    record = contract.ProjectRecord(
        format=contract.FORMAT,
        project=PROJECT,
        sandbox=SANDBOX,
        sandbox_id=sandbox_id,
        created_at=contract.timestamp(),
        image_digest=digest,
        cpus=2,
        memory_gib=4,
        disk_gib=20,
        stuck=None,
        seed=None,
        last_install=None,
        last_submit=None,
    )
    with mock.patch.object(contract, "state_root", lambda: made.state):
        state.save_project(record)
    configure(made)
    return sandbox_id


class Host(unittest.TestCase):
    """A test host with one project whose sandbox passes every check."""

    def setUp(self) -> None:
        self.env = kit_env.Env(program=Path(__file__).resolve())
        self.addCleanup(self.env.close)
        patch = mock.patch.object(contract, "state_root", lambda: self.env.state)
        patch.start()
        self.addCleanup(patch.stop)
        self.sandbox_id = make_project(self.env)

    def run_cabin1(self, *argv: str, code: int = 0, **options: Any) -> dict[str, Any]:
        """Run a command, check its JSON and exit code, and return the object."""
        result = self.env.run(*argv, **options)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data

    def exec(self, *command: str, code: int = 0, timeout: int = 0) -> dict[str, Any]:
        """Run ``cabin1 exec`` for the project."""
        options = ["--timeout", str(timeout)] if timeout else []
        return self.run_cabin1(
            "exec",
            "--project",
            PROJECT,
            *options,
            "--wait",
            "1",
            "--",
            *(command or ("true",)),
            code=code,
        )

    def script(self, **fault: Any) -> None:
        """Change what the replaced sbx does with commands of the user."""
        self.env.fake.on("exec", contains="timeout", **fault)

    def commands(self) -> list[list[str]]:
        """Return the ``sbx exec`` calls of commands under ``timeout``."""
        return [
            call["argv"]
            for call in self.env.fake.calls()
            if call["argv"][0] == "exec" and "timeout" in call["argv"]
        ]

    def stops(self) -> int:
        """Return how often ``sbx stop`` was called."""
        return sum(call["argv"][0] == "stop" for call in self.env.fake.calls())

    def status(self) -> str:
        """Return the status of the sandbox."""
        return str(self.env.fake.sandboxes()[SANDBOX]["status"])

    def markers(self) -> list[Path]:
        """Return the marker files."""
        folder = self.env.state / "projects" / PROJECT / "markers"
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def pending_file(self) -> Path:
        """Return the file of a pending stop."""
        return contract.paths().pending_stop(PROJECT)

    def pending(self) -> contract.PendingStop:
        """Return the pending stop, which must be there."""
        found = execute.pending_stop(PROJECT)
        if found is None:
            self.fail("there is no pending stop")
        return found

    @contextlib.contextmanager
    def held(self, mode: contract.Lock) -> Iterator[None]:
        """Let other work hold the project, such as a job."""
        holder = contract.Active(id="other", command="run", deadline=None)
        with locks.project_lock(PROJECT, mode, 0, holder):
            yield


class ExecTest(Host):
    """``cabin1 exec`` itself."""

    def test_success(self) -> None:
        """Output, exit code, the time limit inside and no marker left."""
        self.script(stdout="out\n", stderr="note\n")
        data = self.exec("echo", "a b")
        self.assertEqual(
            (data["stdout"], data["stderr"], data["truncated"]),
            ("out\n", "note\n", False),
        )
        self.assertEqual(data["command_exit_code"], 0)
        self.assertIs(data["cleanup_pending"], False)
        inner = ["timeout", "--kill-after=1s", "90", "echo", "a b"]
        self.assertEqual(self.commands(), [["exec", "--no-input", SANDBOX, *inner]])
        self.assertEqual(self.markers(), [])
        self.assertFalse(self.pending_file().exists())
        self.assertEqual(self.stops(), 0)
        entries = state.read_audit(PROJECT, [])
        self.assertEqual(
            [(e["command"], e["exit_code"]) for e in entries], [("exec", 0)]
        )

    def test_timeout_option(self) -> None:
        """``--timeout`` is the time limit inside."""
        self.exec(timeout=7)
        self.assertIn("7", self.commands()[0])

    def test_output_is_clean_and_capped(self) -> None:
        """Escape sequences go, long output is cut with a note (T-26)."""
        configure(self.env, output_bytes=200)
        self.script(stdout="\x1b[31mhead\x07" + "x" * 1000 + "tail", stderr="\x00e")
        data = self.exec()
        self.assertTrue(data["truncated"])
        self.assertTrue(data["stdout"].startswith("[31mhead"))
        self.assertTrue(data["stdout"].endswith("tail"))
        self.assertIn("bytes cut", data["stdout"])
        self.assertLess(len(data["stdout"]), 300)
        self.assertEqual(data["stderr"], "e")

    def test_failed_command(self) -> None:
        """Exit code 6 with the exit code and the output of the command."""
        self.script(exit=3, stdout="so far", apply=True)
        data = self.exec(code=6)
        self.assertEqual((data["command_exit_code"], data["stdout"]), (3, "so far"))
        self.assertEqual(data["changed"], "unknown")
        self.assertTrue(data["next"].startswith("cabin1 exec --project t-1 -- "))
        self.assertEqual(self.stops(), 0)
        self.assertEqual(self.markers(), [])

    def test_command_not_found(self) -> None:
        """127 is the status of the command."""
        self.assertEqual(self.exec("no-such-command", code=6)["command_exit_code"], 127)

    def test_own_exit_codes_of_a_time_limit(self) -> None:
        """124 and 137 long before the limit are the command's own."""
        for status in (124, 137):
            with self.subTest(status=status):
                self.script(exit=status, apply=True)
                self.assertEqual(self.exec(code=6)["command_exit_code"], status)
        self.assertEqual(self.stops(), 0)

    def test_sbx_could_not_run_the_command(self) -> None:
        """125 is a temporary failure and nothing is left to stop."""
        self.script(exit=125)
        self.exec(code=10)
        self.assertEqual(self.markers(), [])
        self.assertFalse(self.pending_file().exists())

    def test_unknown_project(self) -> None:
        """Exit code 4, and sbx is not asked."""
        data = self.run_cabin1("exec", "--project", "t-none", "--", "true", code=4)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.env.fake.calls(), [])

    def test_blocked_host(self) -> None:
        """Exit code 8 and the command does not run."""
        self.env.fake.add_rule(None, "example.com:443")
        self.exec(code=8)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.markers(), [])

    def test_busy_project(self) -> None:
        """Exit code 5 with ``active`` after ``--wait``."""
        with self.held(contract.Lock.EXCLUSIVE):
            data = self.exec(code=5)
        self.assertEqual(data["active"]["id"], "other")
        self.assertEqual(self.commands(), [])

    def test_no_place(self) -> None:
        """A command waits for a free place."""
        self.env.fake.set_sandbox(SANDBOX, status="stopped")
        for name in ("cabin1-a", "cabin1-b", "cabin1-c"):
            self.env.fake.add_sandbox(name)
        self.exec(code=5)
        self.assertEqual(self.commands(), [])


class TimeoutTest(Host):
    """Exit code 7 and the stop that follows it (design 11)."""

    def time_out(self) -> dict[str, Any]:
        """Run a command that the time limit inside ends."""
        self.script(exit=124, delay=1.2, apply=True, stdout="part", times=1)
        return self.exec("sleep", "60", timeout=1, code=7)

    def test_alone_the_sandbox_is_stopped_at_once(self) -> None:
        """The stop also happens although the main command has ended."""
        data = self.time_out()
        self.assertEqual(data["stdout"], "part")
        self.assertIs(data["cleanup_pending"], False)
        self.assertEqual(data["changed"], "yes")
        self.assertEqual(data["next"], "cabin1 run --project t-1 -- sleep 60")
        self.assertEqual(self.status(), "stopped")
        self.assertEqual(self.stops(), 1)
        self.assertFalse(self.pending_file().exists())
        self.assertEqual(self.markers(), [])

    def test_host_side_limit(self) -> None:
        """An sbx exec that does not end is ended, then the sandbox is stopped."""
        self.script(hang=True, times=1)
        self.exec(timeout=1, code=7)
        self.assertEqual(self.status(), "stopped")
        self.assertEqual(len(self.commands()), 1)

    def test_beside_a_job_the_stop_waits(self) -> None:
        """``exec`` keeps working and says ``cleanup_pending`` (T-46)."""
        with self.held(contract.Lock.JOB):
            self.assertIs(self.time_out()["cleanup_pending"], True)
            self.assertEqual(self.stops(), 0)
            self.assertEqual(self.pending()["sandbox_id"], self.sandbox_id)
            self.assertIs(self.exec()["cleanup_pending"], True)
            self.assertEqual(self.stops(), 0)
        data = self.exec()
        self.assertIs(data["cleanup_pending"], False)
        self.assertEqual(self.stops(), 1)
        argv = [call["argv"] for call in self.env.fake.calls()]
        stop = next(i for i, words in enumerate(argv) if words[0] == "stop")
        self.assertEqual(argv.index(self.commands()[-1], stop) > stop, True)
        self.assertFalse(self.pending_file().exists())

    def test_without_a_job_new_commands_wait_for_the_stop(self) -> None:
        """Beside another ``exec``, the next one waits, then exit code 5."""
        with self.held(contract.Lock.SHARED):
            self.assertIs(self.time_out()["cleanup_pending"], True)
            before = len(self.commands())
            data = self.exec(code=5)
            self.assertIs(data["cleanup_pending"], True)
            self.assertEqual(len(self.commands()), before)
        self.exec()
        self.assertEqual(self.stops(), 1)

    def test_a_stuck_sandbox(self) -> None:
        """If the stop fails, the project is blocked and the stop stays pending."""
        self.env.fake.on("stop", exit=1)
        data = self.time_out()
        self.assertIs(data["cleanup_pending"], True)
        self.assertTrue(data["warnings"])
        self.assertEqual(self.exec(code=8)["next"], "ask_owner")
        self.assertEqual(len(self.commands()), 1)
        self.assertTrue(self.pending_file().exists())


class MarkerTest(Host):
    """A killed caller leaves a marker (design 11, T-69)."""

    def kill_caller(self) -> None:
        """Kill ``exec`` while it runs its command."""
        self.env.run("exec", "--project", PROJECT, "--", "true", stop_at="exec")
        self.assertTrue(self.env.killed.exists())
        self.assertEqual(len(self.markers()), 1)

    def test_a_left_marker_is_a_pending_stop(self) -> None:
        """The next command stops the sandbox first."""
        self.kill_caller()
        self.assertEqual(self.pending()["project"], PROJECT)
        self.assertFalse(self.pending_file().exists())  # looking changes nothing
        data = self.exec()
        self.assertIs(data["cleanup_pending"], False)
        self.assertEqual(self.stops(), 1)
        self.assertEqual(self.markers(), [])
        self.assertIsNone(execute.pending_stop(PROJECT))

    def test_beside_a_job(self) -> None:
        """Later results show ``cleanup_pending`` and ``exec`` still works."""
        with self.held(contract.Lock.JOB):
            self.kill_caller()
            self.assertIs(self.exec()["cleanup_pending"], True)
            self.assertEqual(self.stops(), 0)
        self.assertIs(self.exec()["cleanup_pending"], False)
        self.assertEqual(self.stops(), 1)
        self.assertEqual(self.markers(), [])

    def test_the_marker_of_running_work_is_left_alone(self) -> None:
        """A locked marker is neither a pending stop nor cleared."""
        running = self.env.start(
            "exec", "--project", PROJECT, "--", "true", pause_at="marker"
        )
        running.wait_until_paused()
        self.assertEqual(len(self.markers()), 1)
        self.assertIsNone(execute.pending_stop(PROJECT))
        execute.clear_pending_stops(PROJECT)
        self.assertEqual(len(self.markers()), 1)
        self.assertIs(self.exec()["cleanup_pending"], False)
        running.release()
        self.assertEqual(running.finish().code, 0)
        self.assertEqual(self.markers(), [])
        self.assertEqual(self.stops(), 0)


class CutOffTest(Host):
    """Exit code 11: the command may have done part of its work."""

    def cut_off(self, changed: str = "unknown") -> dict[str, Any]:
        """Run a command that is cut off; it ran once and the next step looks."""
        data = self.exec("make", code=11)
        self.assertEqual(data["changed"], changed)
        self.assertEqual(data["next"], "cabin1 exec --project t-1 -- ls -la")
        self.assertEqual(len(self.commands()), 1)
        return data

    def test_sbx_fails_partway(self) -> None:
        """Not 10, and the command is not run again (T-60)."""
        self.script(
            exit=1,
            stdout="part",
            stderr="error: request failed: context canceled\n",
            apply=True,
        )
        data = self.cut_off(changed="yes")  # the sandbox was stopped afterwards
        self.assertEqual(data["stdout"], "part")
        self.assertEqual(self.stops(), 1)  # what it started may still run
        self.assertIs(data["cleanup_pending"], False)

    def test_sbx_stops_answering(self) -> None:
        """A failure that the status of sbx exec does not show."""
        self.script(exit=1, apply=True)
        running = self.env.start(
            "exec", "--project", PROJECT, "--", "make", pause_at="exec"
        )
        running.wait_until_paused()
        self.env.fake.on("ls", exit=1)
        running.release()
        result = running.finish()
        self.assertEqual(result.code, 11, result.stdout)
        self.assertEqual(len(self.commands()), 1)

    def test_the_sandbox_was_stopped(self) -> None:
        """``stop`` or a timeout of the job ended the command (T-59)."""
        self.env.fake.set_sandbox(SANDBOX, status="stopped")
        self.script(exit=137)
        self.cut_off()
        self.assertEqual(self.stops(), 0)
        self.assertFalse(self.pending_file().exists())

    def test_the_job_beside_it_timed_out(self) -> None:
        """Also while its worker is still stopping the sandbox (T-59)."""
        record: dict[str, Any] = {
            "format": contract.FORMAT,
            "id": "job-1",
            "project": PROJECT,
            "state": contract.JobState.RUNNING.value,
            "started_awake": contract.clock().awake() - 100,
            "timeout_s": 10,
            "ended_at": None,
        }
        path = contract.paths().job(PROJECT, "job-1")
        state.write_record(path, record)
        self.script(exit=137, apply=True)
        with self.held(contract.Lock.JOB), locks.file_lock(path.with_suffix(".lock")):
            self.cut_off()
        # Without a live worker the old record says nothing about this command.
        self.assertEqual(self.exec(code=6)["command_exit_code"], 137)


class InterruptionTest(unittest.TestCase):
    """Common test 4, run here so that it does not wait for ``create``."""

    def make_env(self) -> kit_env.Env:
        """Return a fresh host with the project."""
        made = kit_env.Env(program=Path(__file__).resolve())
        self.addCleanup(made.close)
        make_project(made)
        return made

    def test_every_step(self) -> None:
        """A repeat after a kill has the result of an uninterrupted run."""
        for command in execute.COMMANDS + copy.COMMANDS:
            with self.subTest(command=command.name):
                argv = functools.partial(common.example_argv, command=command)
                processes.check_interruption(self.make_env, argv, command.steps)


class PendingStopTest(Host):
    """The functions that other units use."""

    def setUp(self) -> None:
        super().setUp()
        self.called: list[str] = []

    def context(self) -> contract.Context:
        """Return the context of some command."""
        return contract.Context(execute.COMMANDS[0], {"project": PROJECT})

    def settle(self, stops: bool = True) -> bool:
        """Settle with a ``stop_sandbox`` that records its calls."""
        self.called.clear()

        def stop_sandbox(_ctx: contract.Context, name: str) -> bool:
            self.called.append(name)
            return stops

        with mock.patch.object(recovery, "stop_sandbox", stop_sandbox):
            return execute.settle_pending_stop(self.context(), PROJECT, 0)

    def test_record_and_clear(self) -> None:
        """A recorded stop is read back until it is cleared."""
        self.assertIsNone(execute.pending_stop(PROJECT))
        execute.record_pending_stop(PROJECT, "Some reason.")
        found = self.pending()
        self.assertEqual(
            (found["reason"], found["sandbox_id"]), ("Some reason.", self.sandbox_id)
        )
        execute.clear_pending_stops(PROJECT)
        self.assertIsNone(execute.pending_stop(PROJECT))

    def test_a_damaged_record_is_still_a_pending_stop(self) -> None:
        """The safe reading of a damaged file is that a stop is due."""
        self.pending_file().write_text("{", "utf-8")
        self.assertIsNotNone(execute.pending_stop(PROJECT))
        self.assertIsNotNone(execute.pending_stop(PROJECT))
        self.assertTrue(self.settle())
        self.assertIsNone(execute.pending_stop(PROJECT))

    def test_nothing_to_settle(self) -> None:
        """No pending stop, no stop."""
        self.assertFalse(self.settle())
        self.assertEqual(self.called, [])

    def test_settle(self) -> None:
        """The sandbox is stopped and the stop is cleared."""
        execute.record_pending_stop(PROJECT, "Some reason.")
        self.assertTrue(self.settle())
        self.assertEqual(self.called, [SANDBOX])
        self.assertIsNone(execute.pending_stop(PROJECT))

    def test_a_job_is_never_ended_for_it(self) -> None:
        """While a job runs, settling does nothing and does not wait."""
        execute.record_pending_stop(PROJECT, "Some reason.")
        with self.held(contract.Lock.JOB):
            self.assertFalse(self.settle())
        self.assertEqual(self.called, [])
        self.assertIsNotNone(execute.pending_stop(PROJECT))

    def test_other_work_keeps_it_waiting(self) -> None:
        """Beside another command it is a conflict and stays pending."""
        execute.record_pending_stop(PROJECT, "Some reason.")
        with self.held(contract.Lock.SHARED):
            with self.assertRaises(contract.CabinError) as caught:
                self.settle()
        self.assertEqual(caught.exception.code, contract.Exit.CONFLICT)
        self.assertEqual(self.called, [])
        self.assertIsNotNone(execute.pending_stop(PROJECT))

    def test_stuck(self) -> None:
        """A stop that fails raises and stays pending."""
        execute.record_pending_stop(PROJECT, "Some reason.")
        with self.assertRaises(contract.CabinError) as caught:
            self.settle(stops=False)
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        self.assertIsNotNone(execute.pending_stop(PROJECT))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(cli(sys.argv[1:]))
    unittest.main()
