"""Tests of ``run`` and ``job`` (unit C8, design sections 9 and 11).

``job`` reads real state files in this process. The tests from end to end use
real worker processes, the replaced sbx and the real locks and operation
records. For those, this file is also the ``cabin1`` program and its worker,
with the calls of units C3, C7 and C9 replaced by the smallest stand-ins.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from kit import common
from kit import env as kit_env
from kit import jsoncheck
from test_execute import recent_backup

from cabin1 import (
    contract,
    defaults,
    execute,
    jobs,
    locks,
    operations,
    recovery,
    sbx,
    state,
    worker,
)

PROJECT = "t-1"
SANDBOX = "cabin1-t-1"
HERE = Path(__file__).resolve()
REGISTRY = contract.Registry.of(jobs.COMMANDS)
STARTED_LINE = f"\u2713 sandbox {SANDBOX} \u2014 started\n"
Replace = Callable[[Any, str, Any], None]


def _project_record(sandbox_id: str) -> contract.ProjectRecord:
    return common.project_record(PROJECT, sandbox_id)


def _job_record(job_id: str, job_state: str, **changes: Any) -> contract.JobRecord:
    record = contract.JobRecord(
        format=contract.FORMAT,
        id=job_id,
        project=PROJECT,
        sandbox_id="id-1",
        kind="run",
        state=job_state,
        argv=["make", "all"],
        task=None,
        data={},
        created_at="2030-01-01T00:00:00Z",
        ended_at=None if job_state == "running" else "2030-01-01T00:01:00Z",
        timeout_s=3600,
        started_awake=1.0,
        deadline_at="2030-01-01T01:00:00Z",
        worker_pid=1,
        exit_code=None,
        truncated=False,
        message=None,
    )
    record.update(changes)  # type: ignore[typeddict-item]
    return record


class VirtualClock(contract.Clock):
    """Time awake that only moves when somebody sleeps."""

    def __init__(self) -> None:
        self.time = 1000.0
        self.on_sleep: Callable[[], None] | None = None

    def awake(self) -> float:
        """Return the virtual time."""
        return self.time

    def sleep(self, seconds: float) -> None:
        """Move on at once."""
        self.time += seconds
        if self.on_sleep:
            self.on_sleep()


class HostCase(unittest.TestCase):
    """A state folder with one project, and cabin1 run in this process."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.replace(contract, "state_root", lambda: self.root)
        self.pending: contract.PendingStop | None = None
        self.replace(execute, "pending_stop", lambda project: self.pending)
        state.save_project(_project_record("id-1"))

    def replace(self, target: Any, name: str, value: Any) -> None:
        """Replace an attribute until the test ends."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def cabin1(self, *argv: str) -> dict[str, Any]:
        """Run one command and return its checked JSON object."""
        out = io.StringIO()
        code = contract.main(list(argv), registry=REGISTRY, out=out)
        return jsoncheck.check(out.getvalue(), code, REGISTRY)

    def limits(self, **values: int) -> None:
        """Write an owner configuration with these limits."""
        config = {"format": contract.FORMAT, "limits": values}
        state.write_record(contract.paths().config, config)

    def write_job(
        self, job_id: str = "j1", job_state: str = "succeeded", **changes: Any
    ) -> Path:
        """Write a job record and return its path."""
        path = contract.paths().job(PROJECT, job_id)
        state.write_record(path, _job_record(job_id, job_state, **changes))
        return path

    def write_output(self, job_id: str, stream: str, content: bytes) -> None:
        """Write an output file of a job."""
        path = contract.paths().job_output(PROJECT, job_id, stream)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def alive(self, path: Path) -> None:
        """Hold the lock that a living worker holds, until the test ends."""
        # pylint: disable-next=no-member  # there since Python 3.11
        self.assertTrue(self.enterContext(locks.file_lock(path.with_suffix(".lock"))))

    def show(self, *more: str, job_id: str = "j1") -> dict[str, Any]:
        """Return the result of ``job --id``."""
        return self.cabin1("job", "--project", PROJECT, "--id", job_id, *more)


class JobTest(HostCase):
    """``job --id``."""

    def test_every_state(self) -> None:
        """All six job states are shown; the command itself succeeds."""
        for number, job_state in enumerate(contract.JobState):
            with self.subTest(state=job_state.value):
                path = self.write_job(f"j{number}", job_state.value)
                if job_state is contract.JobState.RUNNING:
                    self.alive(path)
                data = self.show(job_id=f"j{number}")
                self.assertEqual(data["exit_code"], 0, data)
                self.assertEqual(data["job"]["state"], job_state.value)
                self.assertEqual(data["changed"], "no")

    def test_fields_of_a_finished_job(self) -> None:
        """State, times, exit status and output."""
        self.write_job(job_state="failed", exit_code=2, message="It failed.")
        self.write_output("j1", "stdout", b"built\n")
        self.write_output("j1", "stderr", b"oops\n")
        job = self.show()["job"]
        self.assertEqual(
            (job["id"], job["kind"], job["argv"], job["exit_code"], job["message"]),
            ("j1", "run", ["make", "all"], 2, "It failed."),
        )
        self.assertEqual(job["deadline"], "2030-01-01T01:00:00Z")
        self.assertEqual(job["ended_at"], "2030-01-01T00:01:00Z")
        self.assertEqual(
            (job["stdout"], job["stderr"], job["truncated"]),
            ("built\n", "oops\n", False),
        )
        self.assertNotIn("error", job)
        self.assertNotIn("cleanup_pending", self.show())

    def test_running_job_suggests_waiting(self) -> None:
        """``next`` is ``job --wait`` while the job runs, and only then."""
        self.alive(self.write_job(job_state="running"))
        self.assertEqual(
            self.show()["next"], "cabin1 job --project t-1 --id j1 --wait 90 --json"
        )
        self.write_job("j2", "succeeded")
        self.assertNotIn("next", self.show(job_id="j2"))

    def test_lost_job_is_reported_and_not_written(self) -> None:
        """A running record without its worker is lost; ``job`` only reports."""
        path = self.write_job(job_state="running")
        self.write_output("j1", "stdout", b"so far\n")
        job = self.show()["job"]
        self.assertEqual((job["state"], job["stdout"]), ("lost", "so far\n"))
        self.assertEqual(json.loads(path.read_text("utf-8"))["state"], "running")

    def test_output_is_cut_and_cleaned(self) -> None:
        """Both ends of long output are kept, without control characters."""
        self.limits(output_bytes=20)
        self.write_job()
        self.write_output("j1", "stdout", b"begin\x1b[31m" + b"x" * 500 + b"the end")
        job = self.show()["job"]
        self.assertTrue(job["truncated"])
        self.assertTrue(job["stdout"].startswith("begin[31m"), job["stdout"])
        self.assertTrue(job["stdout"].endswith("the end"), job["stdout"])
        self.assertIn("bytes cut", job["stdout"])

    def test_started_line_of_sbx_is_left_out(self) -> None:
        """The line that sbx prints when it starts a sandbox is not output."""
        self.write_job()
        self.write_output("j1", "stderr", f"{STARTED_LINE}warning: x\n".encode())
        self.write_output("j1", "stdout", STARTED_LINE.encode())
        job = self.show()["job"]
        self.assertEqual(job["stderr"], "warning: x\n")
        self.assertEqual(job["stdout"], STARTED_LINE)  # the command's own words

    def test_only_the_first_line_of_sbx_is_left_out(self) -> None:
        """The same words later, or about another sandbox, are output."""
        self.write_job()
        other = STARTED_LINE.replace(SANDBOX, "cabin1-t-2")
        text = f"{other}{STARTED_LINE}"
        self.write_output("j1", "stderr", text.encode())
        self.assertEqual(self.show()["job"]["stderr"], text)

    def test_error_and_warnings_of_a_task(self) -> None:
        """Other operations show their error, warnings and data."""
        error = {"code": 10, "message": "The registry is unavailable."}
        self.write_job(
            job_state="failed",
            kind="install",
            task="install",
            argv=[],
            data={"error": error, "warnings": ["Slow."], "versions": 2},
        )
        data = self.show()
        job = data["job"]
        self.assertEqual((job["kind"], job["task"]), ("install", "install"))
        self.assertEqual(job["error"], error)
        self.assertEqual(job["warnings"], ["Slow."])
        self.assertEqual(job["data"], {"versions": 2})
        self.assertEqual(data["warnings"], [])

    def test_describe_is_the_same_object(self) -> None:
        """``describe`` is what other commands put into their result."""
        self.write_job()
        self.write_output("j1", "stdout", b"done\n")
        ctx = contract.Context(REGISTRY.get("job"), {"project": PROJECT})
        record = worker.job(PROJECT, "j1", [])
        if record is None:
            self.fail("the job is gone")
        self.assertEqual(jobs.describe(ctx, record), self.show()["job"])

    def test_output_cut_on_the_host_is_reported(self) -> None:
        """``truncated`` also says what was cut before anything was read."""
        self.write_job(truncated=True)
        self.write_output("j1", "stdout", b"begin end\n")
        self.assertIs(self.show()["job"]["truncated"], True)

    def test_unknown_job(self) -> None:
        """An unknown job gives 4 and points to the list."""
        data = self.show(job_id="j9")
        self.assertEqual(data["exit_code"], 4, data)
        self.assertEqual(data["next"], "cabin1 job --project t-1 --list --json")

    def test_unknown_project(self) -> None:
        """An unknown project gives 4, also for the list."""
        data = self.cabin1("job", "--project", "t-none", "--list")
        self.assertEqual((data["exit_code"], data["next"]), (4, "ask_owner"))
        self.assertFalse(contract.paths().project("t-none").exists())

    def test_damaged_project_record(self) -> None:
        """Job results stay readable from host records (design 11)."""
        self.write_job()
        path = contract.paths().project_record(PROJECT)
        path.write_text("{", "utf-8")
        data = self.show()
        self.assertEqual(data["exit_code"], 0, data)
        self.assertEqual(data["job"]["state"], "succeeded")
        self.assertTrue(data["warnings"])

    def test_bad_configuration(self) -> None:
        """``job`` works with the shipped limits and says so."""
        self.write_job()
        contract.paths().config.write_text(
            '{"format": 1, "limits": {"no_such": 1}}', "utf-8"
        )
        data = self.show()
        self.assertEqual(data["exit_code"], 0, data)
        self.assertIn("no_such", " ".join(data["warnings"]))

    def test_pending_stop_is_shown(self) -> None:
        """Every result shows a stop that waits for the job (design 11)."""
        self.write_job()
        self.pending = contract.PendingStop(
            format=contract.FORMAT,
            project=PROJECT,
            sandbox_id="id-1",
            reason="An exec timed out.",
            created_at=contract.timestamp(),
        )
        self.assertIs(self.show()["cleanup_pending"], True)
        data = self.cabin1("job", "--project", PROJECT, "--list")
        self.assertIs(data["cleanup_pending"], True)

    def test_unreadable_pending_stop_is_reported(self) -> None:
        """The job stays readable; the problem is a warning."""

        def broken(project: str) -> None:
            raise contract.CabinError(
                contract.Exit.PREREQUISITE,
                f"The stop record of {project} is damaged.",
                next=contract.ASK_OWNER,
            )

        self.replace(execute, "pending_stop", broken)
        self.write_job()
        data = self.show()
        self.assertEqual(data["exit_code"], 0, data)
        self.assertIn("damaged", " ".join(data["warnings"]))


class WaitTest(HostCase):
    """``job --wait``."""

    def setUp(self) -> None:
        super().setUp()
        self.virtual = VirtualClock()
        self.replace(contract, "CLOCK", self.virtual)
        self.path = self.write_job(job_state="running")
        self.alive(self.path)

    def waited(self, *more: str) -> float:
        """Return how long ``job`` waited for the running job."""
        before = self.virtual.time
        self.assertEqual(self.show(*more)["job"]["state"], "running")
        return self.virtual.time - before

    def test_without_wait(self) -> None:
        """Without ``--wait`` the state is returned at once."""
        self.assertEqual(self.waited(), 0)

    def test_wait_ends(self) -> None:
        """``--wait S`` waits S seconds."""
        self.assertAlmostEqual(self.waited("--wait", "5"), 5, delta=0.5)

    def test_wait_is_at_most_90_seconds(self) -> None:
        """A larger value ends at ``job_wait_max_s``."""
        self.assertAlmostEqual(self.waited("--wait", "1000"), 90, delta=0.5)

    def test_owner_limit_of_waiting(self) -> None:
        """The owner can shorten the longest wait."""
        self.limits(job_wait_max_s=3)
        self.assertAlmostEqual(self.waited("--wait", "1000"), 3, delta=0.5)

    def test_returns_when_the_job_ends(self) -> None:
        """Waiting ends with the job."""
        start = self.virtual.time

        def end() -> None:
            if self.virtual.time - start >= 2:
                self.write_job(job_state="succeeded", exit_code=0)

        self.virtual.on_sleep = end
        self.assertEqual(self.show("--wait", "60")["job"]["state"], "succeeded")
        self.assertLess(self.virtual.time - start, 3)


class ListTest(HostCase):
    """``job --list``."""

    def test_oldest_first_without_output(self) -> None:
        """Every job and operation, without their output."""
        self.write_job("j2", "failed", created_at="2030-01-02T00:00:00Z")
        self.write_job("j1", "succeeded", kind="backup", task="backup")
        self.write_job("j3", "running", created_at="2030-01-03T00:00:00Z")
        self.write_output("j1", "stdout", b"secret words")
        data = self.cabin1("job", "--project", PROJECT, "--list")
        self.assertEqual(
            [(j["id"], j["kind"], j["state"]) for j in data["jobs"]],
            [("j1", "backup", "succeeded"), ("j2", "run", "failed")]
            + [("j3", "run", "lost")],
        )
        self.assertNotIn("secret words", json.dumps(data))
        self.assertNotIn("stdout", data["jobs"][0])

    def test_no_jobs(self) -> None:
        """A project without jobs has an empty list."""
        data = self.cabin1("job", "--project", PROJECT, "--list")
        self.assertEqual((data["exit_code"], data["jobs"]), (0, []))

    def test_wait_is_not_for_the_list(self) -> None:
        """``--wait`` with ``--list`` is not silently ignored."""
        data = self.cabin1("job", "--project", PROJECT, "--list", "--wait", "5")
        self.assertEqual(data["exit_code"], 0, data)
        self.assertIn("--wait", " ".join(data["warnings"]))


class RunTest(HostCase):
    """``run``: what it asks of the worker and what it returns."""

    def setUp(self) -> None:
        super().setUp()
        self.started: list[dict[str, Any]] = []
        self.failure: contract.CabinError | None = None
        self.replace(worker, "start", self.start)
        self.free = 500 * 2**30
        self.replace(shutil, "disk_usage", lambda path: SimpleNamespace(free=self.free))

    # pylint: disable-next=too-many-arguments  # the signature of worker.start
    def start(
        self,
        ctx: contract.Context,
        project: str,
        kind: contract.JobKind,
        *,
        timeout_s: int,
        argv: list[str],
    ) -> contract.JobRecord:
        """Stand in for ``worker.start``."""
        if self.failure:
            raise self.failure
        self.started.append(
            {"project": project, "kind": kind, "timeout_s": timeout_s, "argv": argv}
        )
        ctx.did_change()
        return _job_record("j1", "running", timeout_s=timeout_s, argv=argv)

    def run_job(self, *more: str, project: str = PROJECT) -> dict[str, Any]:
        """Run ``run``."""
        return self.cabin1("run", "--project", project, *more, "--", "make", "-j", "2")

    def test_job_id_and_deadline(self) -> None:
        """The result names the job, its deadline and how to look at it."""
        data = self.run_job()
        self.assertEqual((data["exit_code"], data["changed"]), (0, "yes"), data)
        job = data["job"]
        self.assertEqual(
            (job["id"], job["state"], job["deadline"]),
            ("j1", "running", "2030-01-01T01:00:00Z"),
        )
        self.assertEqual(
            data["next"], "cabin1 job --project t-1 --id j1 --wait 90 --json"
        )
        self.assertEqual(
            self.started,
            [
                {
                    "project": PROJECT,
                    "kind": contract.JobKind.RUN,
                    "timeout_s": 3600,
                    "argv": ["make", "-j", "2"],
                }
            ],
        )

    def test_timeout_option(self) -> None:
        """``--timeout`` sets the deadline of the job."""
        self.run_job("--timeout", "120")
        self.assertEqual(self.started[0]["timeout_s"], 120)

    def test_owner_default_timeout(self) -> None:
        """Without ``--timeout`` the limit of the owner applies."""
        self.limits(job_timeout_s=600)
        self.run_job()
        self.assertEqual(self.started[0]["timeout_s"], 600)

    def test_timeout_above_the_maximum(self) -> None:
        """2 before a worker starts, with the maximum; nothing is clamped."""
        data = self.run_job("--timeout", "3601")
        self.assertEqual((data["exit_code"], data["changed"]), (2, "no"), data)
        self.assertIn("3600", data["message"])
        self.assertEqual(
            data["next"], "cabin1 run --project t-1 --timeout 3600 -- make -j 2"
        )
        self.assertEqual(self.started, [])

    def test_owner_maximum_of_timeout(self) -> None:
        """The configured job timeout is the maximum, and may be asked for."""
        self.limits(job_timeout_s=600)
        data = self.run_job("--timeout", "601")
        self.assertEqual(data["exit_code"], 2, data)
        self.assertIn("600", data["message"])
        self.assertEqual(self.started, [])
        self.assertEqual(self.run_job("--timeout", "600")["exit_code"], 0)
        self.assertEqual(self.started[0]["timeout_s"], 600)

    def test_unknown_project(self) -> None:
        """An unknown project gives 4 before anything is made for it."""
        data = self.run_job(project="t-none")
        self.assertEqual((data["exit_code"], data["changed"]), (4, "no"), data)
        self.assertEqual(self.started, [])
        self.assertFalse(contract.paths().project("t-none").exists())

    def test_low_disk_space(self) -> None:
        """Below the threshold no job starts (design 10)."""
        self.free = 10 * 2**30 - 1
        data = self.run_job()
        self.assertEqual((data["exit_code"], data["changed"]), (3, "no"), data)
        self.assertIn("disk", data["message"])
        self.assertEqual(self.started, [])

    def test_disk_space_at_the_threshold(self) -> None:
        """Exactly the threshold is enough."""
        self.free = 10 * 2**30
        self.assertEqual(self.run_job()["exit_code"], 0)

    def test_error_of_the_worker(self) -> None:
        """What the worker found is the result of ``run`` (T-47)."""
        self.failure = contract.CabinError(
            contract.Exit.CONFLICT,
            "Project t-1 is busy.",
            next="cabin1 job --project t-1 --id j0 --wait 90 --json",
            retryable=True,
            active={"id": "j0", "command": "run", "deadline": None},
        )
        data = self.run_job()
        self.assertEqual((data["exit_code"], data["active"]["id"]), (5, "j0"))


class RecoveryTest(HostCase):
    """An interrupted ``run``: what the next command does (design 11)."""

    def setUp(self) -> None:
        super().setUp()
        self.stopped: list[str] = []

        def stop(_ctx: contract.Context, name: str) -> bool:
            self.stopped.append(name)
            return True

        self.replace(operations, "stop_sandbox", stop)

    def interrupt(self, job_id: str) -> None:
        """Leave the operation record of a ``run`` that was cut off."""
        ctx = contract.Context(REGISTRY.get("run"), {"project": PROJECT})
        with self.assertRaises(KeyboardInterrupt):
            with operations.operation(ctx, PROJECT, SANDBOX, "id-1") as operation:
                operation.note(job=job_id)
                operation.step("record")
                raise KeyboardInterrupt

    def settle(self) -> tuple[contract.Context, list[str]]:
        """Settle as the next command does."""
        ctx = contract.Context(REGISTRY.get("run"), {"project": PROJECT})
        return ctx, operations.settle(ctx, PROJECT, 5)

    def stored(self, path: Path) -> dict[str, Any]:
        """Return the job record as it is on disk."""
        found: dict[str, Any] = json.loads(path.read_text("utf-8"))
        return found

    def test_job_is_written_as_lost(self) -> None:
        """The job is lost, its output kept and the sandbox stopped (T-44)."""
        self.limits(output_bytes=4)
        path = self.write_job(job_state="running")
        self.write_output("j1", "stdout", b"so far\n")
        for suffix in (".lock", ".cancel"):
            path.with_suffix(suffix).touch()
        self.interrupt("j1")
        ctx, done = self.settle()
        record = self.stored(path)
        self.assertEqual(record["state"], "lost")
        self.assertIsNotNone(record["ended_at"])
        self.assertIn("without recording", record["message"])
        self.assertTrue(record["truncated"])
        self.assertEqual(self.stopped, [SANDBOX])
        self.assertIs(ctx.changed, contract.Changed.YES)
        self.assertIn("j1", " ".join(done))
        kept = contract.paths().job_output(PROJECT, "j1", "stdout")
        self.assertEqual(kept.read_bytes(), b"so far\n")
        self.assertFalse(path.with_suffix(".lock").exists())
        self.assertFalse(path.with_suffix(".cancel").exists())
        self.assertEqual(operations.unfinished(PROJECT, []), [])

    def test_lost_job_with_cut_output(self) -> None:
        """The mark of the worker stays in the record, then it is removed."""
        path = self.write_job(job_state="running")
        self.write_output("j1", "stdout", b"begin end\n")
        path.with_suffix(".cut").touch()
        self.interrupt("j1")
        self.settle()
        self.assertIs(self.stored(path)["truncated"], True)
        self.assertFalse(path.with_suffix(".cut").exists())

    def test_recorded_end_is_kept(self) -> None:
        """A result that the worker still wrote stays as it is."""
        path = self.write_job(job_state="succeeded", exit_code=0)
        before = self.stored(path)
        self.interrupt("j1")
        _, done = self.settle()
        self.assertEqual(self.stored(path), before)
        self.assertEqual(self.stopped, [SANDBOX])
        self.assertTrue(done)
        self.assertEqual(operations.unfinished(PROJECT, []), [])

    def test_cut_off_before_the_job_record(self) -> None:
        """Without a job record there is only the sandbox to stop."""
        self.interrupt("j1")
        self.settle()
        self.assertEqual(self.stopped, [SANDBOX])
        self.assertFalse(contract.paths().job(PROJECT, "j1").exists())
        self.assertEqual(operations.unfinished(PROJECT, []), [])


# --- With real workers ------------------------------------------------------


def _stop_sandbox(_ctx: contract.Context, name: str) -> bool:
    return sbx.Sbx(state.load_limits()).stop(name)


def _stand_ins(replace: Replace) -> None:
    """Replace what units C3, C7 and C9 build."""
    replace(defaults, "require_ready", lambda ctx, project: None)
    replace(defaults, "exposed", lambda ctx, name: [])
    replace(recovery, "prepare", lambda ctx, project, wait_s: [])
    replace(recovery, "stop_sandbox", _stop_sandbox)
    replace(operations, "stop_sandbox", _stop_sandbox)
    replace(execute, "record_pending_stop", lambda project, reason: None)
    replace(execute, "pending_stop", lambda project: None)
    replace(execute, "settle_pending_stop", lambda ctx, project, wait_s: False)


class WorkerRunTest(unittest.TestCase):
    """``run`` and ``job`` as processes, with a real worker."""

    def setUp(self) -> None:
        self.env = kit_env.Env(program=HERE)
        self.addCleanup(self.env.close)
        sandbox_id = self.env.fake.add_sandbox(SANDBOX, status="stopped")
        with mock.patch.object(contract, "state_root", lambda: self.env.state):
            state.save_project(_project_record(sandbox_id))
        self.folder = self.env.state / "projects" / PROJECT / "jobs"
        recent_backup(self.env)  # so that no recovery point is due

    def cabin1(self, *argv: str) -> dict[str, Any]:
        """Run one command and return its checked JSON object."""
        result = self.env.run(*argv)
        try:
            return jsoncheck.check(result.stdout, result.code, REGISTRY)
        except AssertionError as error:
            raise AssertionError(f"{error}\n{result.stderr}") from error

    def run_job(self, *more: str) -> dict[str, Any]:
        """Start a job."""
        return self.cabin1("run", "--project", PROJECT, *more, "--", "make", "all")

    def show(self, job_id: str, *more: str) -> dict[str, Any]:
        """Return the job as ``job`` shows it."""
        data = self.cabin1("job", "--project", PROJECT, "--id", job_id, *more)
        self.assertEqual(data["exit_code"], 0, data)
        found: dict[str, Any] = data["job"]
        return found

    def until_output(self, job_id: str) -> None:
        """Wait until the job has written output."""
        path = self.folder / f"{job_id}.stdout"
        end = time.monotonic() + 30
        while not (path.exists() and path.stat().st_size):
            self.assertLess(time.monotonic(), end, "no output")
            time.sleep(0.02)

    def test_run_then_job(self) -> None:
        """The job ends in the background; output and status are recorded."""
        # The line that sbx prints when it has to start the sandbox itself.
        started = f"  \u2713 sandbox {SANDBOX} \u2014 started\n"
        self.env.fake.on("exec", stdout="built\n", stderr=f"{started}note\n")
        data = self.run_job()
        self.assertEqual(data["exit_code"], 0, data)
        self.assertIsNotNone(data["job"]["deadline"])
        job = self.show(data["job"]["id"], "--wait", "30")
        self.assertEqual((job["state"], job["exit_code"]), ("succeeded", 0), job)
        self.assertEqual((job["stdout"], job["stderr"]), ("built\n", "note\n"))
        stored = (self.folder / f"{job['id']}.stderr").read_text("utf-8")
        self.assertIn("started", stored)  # the line that sbx printed is there
        # The declared steps of both commands, for the interruption tests.
        self.assertEqual(self.env.steps_reached(), ["record", "start", "read"])
        self.env.settle()

    def test_recovery_point_after_a_run(self) -> None:
        """Without a recent backup one is made in the background (D-15)."""
        backups = self.env.state / "projects" / PROJECT / "backups"
        shutil.rmtree(backups)
        job_id = self.run_job()["job"]["id"]
        self.assertEqual(self.show(job_id, "--wait", "30")["state"], "succeeded")
        self.env.settle()
        found = [json.loads(p.read_text("utf-8")) for p in backups.glob("*.json")]
        self.assertEqual([r["origin"] for r in found], ["automatic"])

    def test_output_past_the_limit(self) -> None:
        """Through the real sbx client: failed, stopped, and the file bounded."""
        config = {"format": 1, "limits": {"job_output_max_bytes": 1000}}
        (self.env.state / "config.json").write_text(json.dumps(config), "utf-8")
        self.env.fake.on("exec", contains="make", stdout="x" * 500_000, hang=True)
        first = self.run_job()["job"]["id"]
        job = self.show(first, "--wait", "30")
        self.assertEqual((job["state"], job["truncated"]), ("failed", True), job)
        self.assertIn("job_output_max_bytes", job["message"])
        self.assertLessEqual((self.folder / f"{first}.stdout").stat().st_size, 1000)
        self.assertEqual(self.env.fake.sandboxes()[SANDBOX]["status"], "stopped")
        self.env.settle()

    def test_second_run_then_deadline(self) -> None:
        """A second job is refused; the first ends at its deadline (T-47, T-32)."""
        self.env.fake.on("exec", contains="make", hang=True)
        first = self.run_job("--timeout", "100")["job"]["id"]
        second = self.cabin1("run", "--project", PROJECT, "--wait", "0", "--", "true")
        self.assertEqual(second["exit_code"], 5, second)
        self.assertEqual(second["active"]["id"], first)
        self.assertIn(f"--id {first}", second["next"])
        self.env.clock.advance(101)
        self.assertEqual(self.show(first, "--wait", "30")["state"], "timed_out")
        self.assertEqual(self.env.fake.sandboxes()[SANDBOX]["status"], "stopped")
        self.env.settle()

    def test_killed_worker(self) -> None:
        """Lost, output readable, and written down by the next job (T-44)."""
        self.env.fake.on("exec", contains="make", stdout="so far\n", hang=True, times=1)
        first = self.run_job()["job"]["id"]
        self.until_output(first)
        path = self.folder / f"{first}.json"
        # The worker that this test started with its own `run`.
        os.kill(json.loads(path.read_text("utf-8"))["worker_pid"], signal.SIGKILL)
        self.env.settle()
        job = self.show(first)
        self.assertEqual((job["state"], job["stdout"]), ("lost", "so far\n"))
        self.assertEqual(json.loads(path.read_text("utf-8"))["state"], "running")
        data = self.run_job()
        self.assertEqual(data["exit_code"], 0, data)
        self.assertIn(first, " ".join(data["warnings"]))
        self.assertEqual(json.loads(path.read_text("utf-8"))["state"], "lost")
        self.assertIn("stop", [call["argv"][0] for call in self.env.fake.calls()])
        self.assertEqual(self.show(data["job"]["id"], "--wait", "30")["exit_code"], 0)
        self.env.settle()


def _as_program(argv: list[str]) -> int:
    """Run as ``cabin1`` or as its worker, with the stand-ins."""
    _stand_ins(setattr)
    if argv == ["--worker"]:
        return worker.main([sys.stdin.read()])
    setattr(worker, "_command_line", lambda: [sys.executable, str(HERE), "--worker"])
    return contract.main(argv)


if __name__ == "__main__":
    if sys.argv[1:2] in (["--worker"], ["run"], ["job"]):
        sys.exit(_as_program(sys.argv[1:]))
    unittest.main()
