"""Tests of operation records and interrupted work (unit C2).

The state files (unit C1) and ``stop_sandbox`` (unit C9) are replaced by small
fakes. Run by the test kit, this file is also a small cabin1 whose commands use
the frame, so that they can be killed and run side by side.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from kit import env, processes

from cabin1 import contract, locks, operations, recovery, state

PROGRAM = Path(__file__).resolve()
PROJECT = "t-1"
SANDBOX = "cabin1-t-1"


class Boom(BaseException):
    """An interruption."""


# --- Fakes of other units ----------------------------------------------------


def fake_read(path: Path, _warnings: list[str]) -> dict[str, Any] | None:
    """Read a state file, as unit C1 will."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    try:
        found: dict[str, Any] = json.loads(text)
    except ValueError as error:
        raise contract.CabinError(
            contract.Exit.ERROR, "A state file is damaged.", next=contract.ASK_OWNER
        ) from error
    return found


def fake_write(path: Path, record: Any) -> None:
    """Replace a state file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(f".{os.getpid()}.tmp")
    draft.write_text(json.dumps(record), "utf-8")
    os.replace(draft, path)


def fake_delete(path: Path) -> None:
    """Remove a state file."""
    path.unlink(missing_ok=True)


# --- Toy commands ------------------------------------------------------------


def _half(project: str, name: str) -> Path:
    return contract.paths().project(project) / f"half-{name.split()[0]}"


def _log(line: str) -> None:
    """Write beside the state folder, so that fingerprints do not see it."""
    with open(contract.paths().root.parent / "recovered", "a", encoding="utf-8") as log:
        log.write(line + "\n")


def _undo(ctx: contract.Context, record: contract.OperationRecord) -> list[str]:
    ctx.changing()
    ctx.step("undo")
    _half(record["project"], record["command"]).unlink(missing_ok=True)
    _log(record["command"])
    return [f"Settled {record['command']}."]


def _asks_owner(_ctx: contract.Context, _record: Any) -> list[str]:
    raise contract.CabinError(
        contract.Exit.REFUSED, "The owner decides.", next=contract.ASK_OWNER
    )


def _work(ctx: contract.Context) -> None:
    project = ctx.args["project"]
    wait = ctx.args.get("wait")
    wait = 10 if wait is None else wait
    with operations.using(ctx, project, ctx.command.lock, wait):
        with operations.operation(
            ctx, project, contract.sandbox_name(project), None
        ) as record:
            ctx.changing()
            record.step("first")
            _half(project, ctx.command.name).write_text("half", "utf-8")
            record.step("second")
            # Two exec run side by side and share this file.
            _half(project, ctx.command.name).unlink(missing_ok=True)
        ctx.did_change()


def _toy(name: str, lock: contract.Lock, **changes: Any) -> contract.Command:
    values: dict[str, Any] = {
        "name": name,
        "handler": _work,
        "lock": lock,
        "steps": ("first", "second"),
        "options": (contract.Option("--project", contract.Kind.PROJECT, True),),
        "example": ("--project", PROJECT),
        "recover": _undo,
        "recovery_steps": ("undo",),
    }
    values.update(changes)
    return contract.Command(**values)


REGISTRY = contract.Registry.of(
    [
        _toy("exec", contract.Lock.SHARED),
        _toy("run", contract.Lock.JOB),
        _toy("seed", contract.Lock.EXCLUSIVE),
        _toy("create", contract.Lock.EXCLUSIVE, recover=_asks_owner),
        _toy("backup", contract.Lock.EXCLUSIVE, recover=None),
        _toy("restore", contract.Lock.EXCLUSIVE, owner_only=True),
        _toy("publish", contract.Lock.NONE, owner_only=True),
        _toy(
            "rm",
            contract.Lock.EXCLUSIVE,
            flag="--without-backup",
            owner_only=True,
        ),
    ]
)


def context(name: str, flag: str | None = None) -> contract.Context:
    """Return the context of a toy command."""
    return contract.Context(REGISTRY.get(name, flag), {"project": PROJECT})


def busy(mode: contract.Lock) -> contextlib.AbstractContextManager[None]:
    """Hold the project as other work would."""
    who: contract.Active = {"id": "j", "command": "run", "deadline": None}
    return locks.project_lock(PROJECT, mode, 0, who)


def interrupt(name: str, project: str = PROJECT, flag: str | None = None) -> str:
    """Leave an interrupted record behind and return its ID."""
    item = ""
    with contextlib.suppress(Boom):
        with operations.operation(
            context(name, flag), project, contract.sandbox_name(project), "sid"
        ) as record:
            item = record.id
            record.step("first")
            raise Boom
    return item


class FrameCase(unittest.TestCase):
    """A state folder and fakes of state files and ``stop_sandbox``."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "state"
        self.root.mkdir()
        self.stops: list[str] = []
        self.stop_works = True
        for target, name, value in (
            (contract, "state_root", lambda: self.root),
            (contract, "discover", lambda: REGISTRY),
            (state, "read_record", fake_read),
            (state, "write_record", fake_write),
            (state, "delete_record", fake_delete),
            (recovery, "stop_sandbox", self.fake_stop),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_stop(self, _ctx: contract.Context, name: str) -> bool:
        """Stop a sandbox, as unit C9 will."""
        self.stops.append(f"{name} after {len(self.recovered())}")
        return self.stop_works

    def recovered(self) -> list[str]:
        """Return the commands whose recovery ran."""
        path = self.base / "recovered"
        return path.read_text("utf-8").split("\n")[:-1] if path.exists() else []

    def items(self) -> list[str]:
        """Return the IDs of the unfinished records."""
        return [r["id"] for r in operations.unfinished(PROJECT, [])]

    def settle(self, name: str = "exec", wait_s: float = 0.0) -> list[str]:
        """Settle as a command would."""
        return operations.settle(context(name), PROJECT, wait_s)

    def only(self) -> contract.OperationRecord:
        """Return the one unfinished record."""
        found = operations.unfinished(PROJECT, [])
        self.assertEqual(len(found), 1, found)
        return found[0]

    def fails(
        self, code: contract.Exit, work: Callable[[], object]
    ) -> contract.CabinError:
        """Return the error that the work must raise."""
        with self.assertRaises(contract.CabinError) as caught:
            work()
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        return caught.exception


class RecordTest(FrameCase):
    """Operation records."""

    def record(self, item: str) -> dict[str, Any]:
        """Read a record from disk."""
        path = contract.paths().operation(PROJECT, item)
        found: dict[str, Any] = json.loads(path.read_text("utf-8"))
        return found

    def test_written_before_the_work(self) -> None:
        """The record is on disk before the first change."""
        with operations.operation(context("seed"), PROJECT, SANDBOX, "sid") as live:
            record = self.record(live.id)
            self.assertEqual(
                (record["format"], record["id"], record["command"]),
                (contract.FORMAT, live.id, "seed"),
            )
            self.assertEqual(
                (record["project"], record["sandbox"], record["sandbox_id"]),
                (PROJECT, SANDBOX, "sid"),
            )
            self.assertEqual((record["step"], record["data"]), ("", {}))
            self.assertRegex(record["started_at"], r"^\d{4}-\d\d-\d\dT")

    def test_step_and_note(self) -> None:
        """Steps and noted names are written at once."""
        with operations.operation(context("seed"), PROJECT, SANDBOX, None) as live:
            live.step("first")
            live.note(helper="h-1")
            live.note(file="f-1")
            record = self.record(live.id)
            self.assertEqual(record["step"], "first")
            self.assertEqual(record["data"], {"helper": "h-1", "file": "f-1"})

    def test_undeclared_step(self) -> None:
        """``ctx.step`` is called, which refuses an unknown step."""
        with self.assertRaisesRegex(RuntimeError, "not declared"):
            with operations.operation(context("seed"), PROJECT, SANDBOX, None) as live:
                live.step("nowhere")

    def test_deleted_after_success(self) -> None:
        """Nothing is left after a block that ended normally."""
        with operations.operation(context("seed"), PROJECT, SANDBOX, None) as live:
            live.step("first")
        folder = contract.paths().operation(PROJECT, live.id).parent
        self.assertEqual(list(folder.iterdir()), [])

    def test_kept_after_failure(self) -> None:
        """An exception or interrupt leaves the record as interrupted work."""
        item = interrupt("seed")
        self.assertEqual(self.items(), [item])
        self.assertFalse(operations.is_live(self.only()))

    def test_live(self) -> None:
        """A record is live as long as it is locked."""
        with operations.operation(context("seed"), PROJECT, SANDBOX, None) as live:
            record = self.only()
            self.assertEqual(record["id"], live.id)
            self.assertTrue(operations.is_live(record))

    def test_unfinished_of_all_projects(self) -> None:
        """Without a project, all are listed; nothing is changed."""
        self.assertEqual(operations.unfinished(None, []), [])
        self.assertEqual(operations.unfinished(PROJECT, []), [])
        self.assertFalse(contract.paths().projects.exists())
        one, two = interrupt("seed"), interrupt("run", "t-2")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        found = operations.unfinished(None, [])
        self.assertEqual(sorted(r["id"] for r in found), sorted([one, two]))
        after = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(self.stops, [])

    def test_unreadable_record(self) -> None:
        """A report warns; work does not go on over it."""
        path = contract.paths().operation(PROJECT, "broken")
        path.parent.mkdir(parents=True)
        path.write_text("{", "utf-8")
        warnings: list[str] = []
        self.assertEqual(operations.unfinished(PROJECT, warnings), [])
        self.assertEqual(len(warnings), 1)
        self.fails(contract.Exit.ERROR, self.settle)
        path.write_text('{"command": 3}', "utf-8")
        self.fails(contract.Exit.ERROR, self.settle)
        self.assertTrue(path.exists())

    def test_the_variant_is_recorded(self) -> None:
        """``rm --without-backup`` is not taken for ``rm``."""
        interrupt("rm", flag="--without-backup")
        self.assertEqual(self.only()["command"], "rm --without-backup")


class SettleTest(FrameCase):
    """Recovery of interrupted work."""

    def test_nothing_to_do(self) -> None:
        """Without records nothing is stopped or changed."""
        ctx = context("exec")
        self.assertEqual(operations.settle(ctx, PROJECT, 0), [])
        self.assertEqual((self.stops, ctx.changed), ([], contract.Changed.NO))

    def test_recovers(self) -> None:
        """The sandbox is stopped, then the recorded command recovers."""
        interrupt("seed")
        ctx = context("exec")
        self.assertEqual(operations.settle(ctx, PROJECT, 0), ["Settled seed."])
        self.assertEqual(self.stops, [f"{SANDBOX} after 0"])
        self.assertEqual(self.recovered(), ["seed"])
        self.assertEqual(self.items(), [])
        self.assertEqual(ctx.changed, contract.Changed.YES)
        self.assertEqual(locks.holders(PROJECT), [])

    def test_only_the_sandbox_of_the_project_is_stopped(self) -> None:
        """A name in a record is not trusted."""
        item = interrupt("seed")
        path = contract.paths().operation(PROJECT, item)
        record = json.loads(path.read_text("utf-8"))
        record["sandbox"] = "someone-else"
        fake_write(path, record)
        self.settle()
        self.assertEqual(self.stops, [f"{SANDBOX} after 0"])

    def test_live_work_is_left_alone(self) -> None:
        """T-58: a running job is not touched."""
        with busy(contract.Lock.JOB):
            with operations.operation(context("run"), PROJECT, SANDBOX, None):
                self.assertEqual(self.settle(), [])
                self.assertEqual(self.settle("seed"), [])
                self.assertEqual(len(self.items()), 1)
        self.assertEqual((self.stops, self.recovered()), ([], []))

    def test_work_that_ends_during_the_look(self) -> None:
        """A record that is deleted before its lock is checked is finished."""
        item = interrupt("backup")  # would be an error if taken as interrupted
        real = locks.is_locked
        looks: list[Path] = []

        def ends_at_second_look(path: Path) -> bool:
            looks.append(path)
            if len(looks) == 2:
                fake_delete(contract.paths().operation(PROJECT, item))
            return real(path)

        with mock.patch.object(locks, "is_locked", ends_at_second_look):
            self.assertEqual(self.settle(), [])
        self.assertEqual(self.stops, [])

    def test_failed_recovery(self) -> None:
        """The record stays when the recovery raises."""
        item = interrupt("create")
        self.fails(contract.Exit.REFUSED, self.settle)
        self.fails(contract.Exit.REFUSED, self.settle)
        self.assertEqual(self.items(), [item])
        self.assertEqual(locks.holders(PROJECT), [])

    def test_stuck_sandbox(self) -> None:
        """Without a stop there is no recovery; the project is blocked."""
        item = interrupt("seed")
        self.stop_works = False
        error = self.fails(contract.Exit.REFUSED, self.settle)
        self.assertIn("sbx daemon restart", error.message)
        self.assertEqual(error.next, contract.ASK_OWNER)
        self.assertEqual((self.recovered(), self.items()), ([], [item]))

    def test_waits_for_a_project_in_use(self) -> None:
        """Recovery takes the project alone, and waits like any command."""
        interrupt("seed")
        with busy(contract.Lock.SHARED):
            self.fails(contract.Exit.CONFLICT, self.settle)
        self.assertEqual((self.stops, self.recovered()), ([], []))

    def test_waiting_ends_when_another_one_recovered(self) -> None:
        """Nobody waits for the project once there is nothing left to do."""
        item = interrupt("seed")
        timer = threading.Timer(
            0.3, fake_delete, [contract.paths().operation(PROJECT, item)]
        )
        with busy(contract.Lock.JOB):
            timer.start()
            self.addCleanup(timer.cancel)
            self.assertEqual(self.settle(wait_s=10), [])
        self.assertEqual((self.stops, self.recovered()), ([], []))

    def test_exec_is_settled_beside_a_job(self) -> None:
        """An interrupted exec needs neither the project alone nor a stop."""
        interrupt("exec")
        with busy(contract.Lock.JOB):
            self.assertEqual(self.settle("seed"), ["Settled exec."])
        self.assertEqual((self.stops, self.items()), ([], []))

    def test_owner_only_work_is_never_finished(self) -> None:
        """The record stays for the owner and the project is stopped once."""
        item = interrupt("restore")
        [message] = self.settle()
        self.assertIn("restore", message)
        self.assertEqual(self.settle(), [])
        with operations.using(context("exec"), PROJECT, contract.Lock.SHARED, 0):
            pass
        self.assertEqual(self.stops, [f"{SANDBOX} after 0"])
        self.assertEqual((self.recovered(), self.items()), ([], [item]))

    def test_owner_only_work_beside_the_project(self) -> None:
        """An interrupted publish does not stop the sandbox."""
        item = interrupt("publish")
        with busy(contract.Lock.JOB):
            self.assertEqual(len(self.settle()), 1)
        self.assertEqual((self.stops, self.items()), ([], [item]))

    def test_the_owner_repeats_the_command(self) -> None:
        """A successful repeat removes the record of the interrupted run."""
        interrupt("restore")
        other = interrupt("publish")
        self.settle()
        with operations.operation(context("restore"), PROJECT, SANDBOX, None):
            pass
        self.assertEqual(self.items(), [other])

    def test_success_keeps_other_records(self) -> None:
        """Only an owner's repeat removes an earlier record."""
        item = interrupt("seed")
        with operations.operation(context("seed"), PROJECT, SANDBOX, None):
            pass
        self.assertEqual(self.items(), [item])

    def test_no_recovery(self) -> None:
        """A record that nothing can recover is kept and reported."""
        item = interrupt("backup")
        error = self.fails(contract.Exit.ERROR, self.settle)
        self.assertEqual(error.next, contract.ASK_OWNER)
        path = contract.paths().operation(PROJECT, item)
        record = json.loads(path.read_text("utf-8"))
        record["command"] = "no-such-command"
        fake_write(path, record)
        self.fails(contract.Exit.ERROR, self.settle)
        self.assertEqual(self.items(), [item])


class UsingTest(FrameCase):
    """Steps 1 to 4 of "Interrupted operations"."""

    def test_holds_the_project(self) -> None:
        """The command is listed as a holder while it works."""
        with operations.using(context("exec"), PROJECT, contract.Lock.SHARED, 0):
            [found] = locks.holders(PROJECT)
            self.assertEqual((found["command"], found["deadline"]), ("exec", None))
        self.assertEqual(locks.holders(PROJECT), [])

    def test_holder_of_a_job(self) -> None:
        """A worker says which job holds the project."""
        job: contract.Active = {"id": "job-1", "command": "run", "deadline": "soon"}
        with operations.using(context("run"), PROJECT, contract.Lock.JOB, 0, job):
            self.assertEqual(locks.holders(PROJECT), [job])

    def test_settles_first(self) -> None:
        """Interrupted work is settled and reported as a warning."""
        interrupt("seed")
        ctx = context("run")
        with operations.using(ctx, PROJECT, contract.Lock.JOB, 0):
            self.assertEqual(self.items(), [])
        self.assertEqual(ctx.warnings, ["Settled seed."])

    def test_looks_again(self) -> None:
        """Work that was interrupted before the lock is settled as well."""
        real = locks.project_lock
        seen: list[contract.Lock] = []

        def late(
            project: str, mode: contract.Lock, wait_s: float, who: contract.Active
        ) -> contextlib.AbstractContextManager[None]:
            if not seen:
                interrupt("seed")
            seen.append(mode)
            return real(project, mode, wait_s, who)

        with mock.patch.object(locks, "project_lock", late):
            with operations.using(context("exec"), PROJECT, contract.Lock.SHARED, 0):
                self.assertEqual(self.items(), [])
        self.assertEqual(
            seen,
            [contract.Lock.SHARED, contract.Lock.EXCLUSIVE, contract.Lock.SHARED],
        )

    def test_alone_means_stopped(self) -> None:
        """A command that takes the project alone finds the sandbox stopped."""
        for mode in (contract.Lock.SHARED, contract.Lock.JOB):
            with operations.using(context("exec"), PROJECT, mode, 0):
                pass
        self.assertEqual(self.stops, [])
        ctx = context("seed")
        with operations.using(ctx, PROJECT, contract.Lock.EXCLUSIVE, 0):
            self.assertEqual(self.stops, [f"{SANDBOX} after 0"])
        self.assertEqual(ctx.changed, contract.Changed.NO)
        self.stop_works = False
        with self.assertRaisesRegex(contract.CabinError, "stuck"):
            with operations.using(ctx, PROJECT, contract.Lock.EXCLUSIVE, 0):
                self.fail("the project was given")

    def test_releases_after_failure(self) -> None:
        """An error inside the block passes and frees the project."""
        with self.assertRaises(Boom):
            with operations.using(context("seed"), PROJECT, contract.Lock.EXCLUSIVE, 0):
                raise Boom
        self.assertEqual(locks.holders(PROJECT), [])


class ProcessTest(unittest.TestCase):
    """The frame in real processes: killed and side by side."""

    def make_env(self) -> env.Env:
        """Return an environment whose program is this file."""
        made = env.Env(program=PROGRAM, registry=REGISTRY)
        self.addCleanup(made.close)
        return made

    def recovered(self, made: env.Env) -> list[str]:
        """Return the commands whose recovery ran."""
        path = made.root / "recovered"
        return path.read_text("utf-8").split() if path.exists() else []

    def argv(self, name: str, *more: str) -> list[str]:
        """Return a command line."""
        return [name, "--project", PROJECT, *more]

    def test_every_pair(self) -> None:
        """Commands run together as the table says."""
        for first, second in itertools.product(("exec", "run", "seed"), repeat=2):
            with self.subTest(first=first, second=second):
                made = self.make_env()
                one, two = self.argv(first), self.argv(second, "--wait", "0")
                if contract.can_run_together(
                    REGISTRY.get(first).lock, REGISTRY.get(second).lock
                ):
                    processes.check_alongside(made, one, "first", two)
                else:
                    processes.check_excluded(made, one, "first", two)

    def test_every_interruption(self) -> None:
        """Stop at every step and in the recovery, then repeat."""
        for name in ("exec", "run", "seed"):
            with self.subTest(command=name):
                processes.check_interruption(
                    self.make_env,
                    self.argv(name),
                    ("first", "second"),
                    recovery_steps=("undo",),
                )

    def test_many_commands_after_a_killed_worker(self) -> None:
        """T-70: one of them recovers the project; none stays stuck."""
        made = self.make_env()
        worker = made.start(*self.argv("run"), pause_at="first")
        worker.wait_until_paused()
        worker.kill()
        started = [made.start(*self.argv(n)) for n in ("seed", "exec", "seed", "exec")]
        for running in started:
            result = running.finish()
            self.assertEqual(result.code, 0, result.stdout + result.stderr)
        self.assertEqual(self.recovered(made), ["run"])

    def test_a_running_job_is_not_touched(self) -> None:
        """T-58 and T-27: exec runs; a second job waits and names the first."""
        made = self.make_env()
        job = made.start(*self.argv("run"), pause_at="first")
        job.wait_until_paused()
        self.assertEqual(made.run(*self.argv("exec")).code, 0)
        second = made.run(*self.argv("run", "--wait", "0"))
        self.assertEqual(second.code, contract.Exit.CONFLICT, second.stdout)
        self.assertEqual(second.data["active"]["command"], "run")
        self.assertEqual(self.recovered(made), [])
        job.release()
        self.assertEqual(job.finish().code, 0)


def toy_main(argv: list[str]) -> int:
    """Run a toy command, with the fakes of the other units."""

    def stop(_ctx: contract.Context, name: str) -> bool:
        path = contract.paths().root.parent / "stops"
        with open(path, "a", encoding="utf-8") as log:
            log.write(name + "\n")
        return True

    setattr(state, "read_record", fake_read)
    setattr(state, "write_record", fake_write)
    setattr(state, "delete_record", fake_delete)
    setattr(recovery, "stop_sandbox", stop)
    setattr(contract, "discover", lambda: REGISTRY)
    return contract.main(argv, registry=REGISTRY)


if __name__ == "__main__":
    if os.environ.get("CABIN1_TEST_STATE"):
        sys.exit(toy_main(sys.argv[1:]))
    unittest.main()
