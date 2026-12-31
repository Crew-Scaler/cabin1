"""Tests of the shared contracts and the command dispatch (unit C0)."""

from __future__ import annotations

import copy
import dataclasses
import inspect
import io
import json
import shutil
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

import kit
from kit import env, jsoncheck

from cabin1 import contract

# The fixed interface that other units call. A unit may add names, not remove.
INTERFACES = {
    "state": "read_record write_record delete_record load_limits load_project "
    "save_project delete_project list_projects audit read_audit",
    "locks": "project_lock holders file_lock is_locked places",
    "operations": "Operation operation unfinished is_live using settle",
    "sbx": "Completed SandboxInfo Session Sbx",
    "defaults": "global_findings sandbox_findings exposed require_ready",
    "worker": "start job jobs wait output cancel main",
    "doctor": "findings COMMANDS",
    "setup": "install_record COMMANDS",
    "create": "create_sandbox ensure_project package_environment COMMANDS",
    "execute": "run_command record_pending_stop pending_stop clear_pending_stops "
    "settle_pending_stop COMMANDS",
    "copy": "send_files receive_files COMMANDS",
    "paths": "Entry Problem safe_relative problems check_local",
    "jobs": "describe COMMANDS",
    "recovery": "prepare stop_sandbox rebuild_project COMMANDS",
    "status": "project_report COMMANDS",
    "pending": "record_pending_stop pending_stop clear_pending_stops "
    "settle_pending_stop",
    "jobrecords": "job jobs cancel",
}
SBX_METHODS = (
    "version ls inspect responds create run start stop remove policy_rules deny_all "
    "allow_registry remove_rule policy_log init_policy setting set_setting secrets "
    "mcp_servers templates disk_usage daemon_status daemon_log"
)


def command(handler: Any, **changes: Any) -> contract.Command:
    """Return a toy command around one handler."""
    values: dict[str, Any] = {
        "name": "toy",
        "handler": handler,
        "lock": contract.Lock.NONE,
        "steps": ("work",),
        "options": (),
        "example": (),
    }
    values.update(changes)
    return contract.Command(**values)


def dispatch(argv: list[str], *commands: contract.Command) -> tuple[int, str]:
    """Run the dispatcher in this process and return exit code and stdout."""
    out = io.StringIO()
    registry = contract.Registry.of(commands) if commands else None
    with mock.patch("sys.stderr", new_callable=io.StringIO):
        code = contract.main(argv, registry=registry, out=out)
    return code, out.getvalue()


class DispatchTest(unittest.TestCase):
    """The dispatcher prints one JSON object for every outcome."""

    def result(self, argv: list[str], *commands: contract.Command) -> dict[str, Any]:
        """Dispatch and check the output against the JSON contract."""
        code, out = dispatch(argv, *commands)
        return jsoncheck.check(out, code)

    def test_success(self) -> None:
        """A handler's data is merged into the success envelope."""
        data = self.result(["toy"], command(lambda ctx: {"answer": 42}))
        self.assertEqual(data["ok"], True)
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["command"], "toy")
        self.assertEqual(data["changed"], "no")
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["answer"], 42)

    def test_json_option_is_accepted_everywhere(self) -> None:
        """--json is accepted and changes nothing."""
        self.assertTrue(self.result(["toy", "--json"], command(lambda c: {}))["ok"])

    def test_cabin_error_fields(self) -> None:
        """An expected error carries all error fields and its extra data."""

        def fail(ctx: contract.Context) -> None:
            raise contract.CabinError(
                contract.Exit.TEMPORARY,
                "sbx did not answer.",
                next="cabin1 status --json",
                retryable=True,
                retry_after_s=5,
                data={"stdout": "x"},
            )

        data = self.result(["toy"], command(fail))
        self.assertEqual(data["exit_code"], 10)
        self.assertEqual(data["message"], "sbx did not answer.")
        self.assertEqual((data["retryable"], data["retry_after_s"]), (True, 5))
        self.assertEqual(data["next"], "cabin1 status --json")
        self.assertEqual(data["stdout"], "x")
        self.assertNotIn("active", data)

    def test_conflict_names_what_is_active(self) -> None:
        """Exit code 5 always has the field active."""
        active: contract.Active = {"id": "j1", "command": "run", "deadline": None}

        def fail(ctx: contract.Context) -> None:
            raise contract.CabinError(
                contract.Exit.CONFLICT,
                "The project is busy.",
                next="cabin1 job --project p --id j1 --wait 90",
                active=active,
            )

        self.assertEqual(self.result(["toy"], command(fail))["active"], active)

    def test_changed_before_and_after_the_first_change(self) -> None:
        """changed is no before a change, unknown during it, yes after it."""
        for calls, expected in (
            ((), "no"),
            (("changing",), "unknown"),
            (("changing", "did_change"), "yes"),
        ):
            for error in (contract.CabinError, RuntimeError):
                with self.subTest(calls=calls, error=error.__name__):

                    def fail(ctx: contract.Context, calls=calls, error=error) -> None:
                        for name in calls:
                            getattr(ctx, name)()
                        if error is RuntimeError:
                            raise RuntimeError("boom")
                        raise contract.CabinError(
                            contract.Exit.TEMPORARY, "x.", next=contract.ASK_OWNER
                        )

                    self.assertEqual(
                        self.result(["toy"], command(fail))["changed"], expected
                    )

    def test_an_error_cannot_hide_a_change(self) -> None:
        """An error that claims no change does not override what happened."""

        def fail(ctx: contract.Context) -> None:
            ctx.did_change()
            raise contract.CabinError(
                contract.Exit.ERROR,
                "x.",
                next=contract.ASK_OWNER,
                changed=contract.Changed.NO,
            )

        self.assertEqual(self.result(["toy"], command(fail))["changed"], "yes")

    def test_unexpected_errors_give_1(self) -> None:
        """Any other exception gives 1, and repair is the next step."""
        for error in (RuntimeError("boom"), KeyboardInterrupt(), SystemExit(0)):
            with self.subTest(error=type(error).__name__):

                def fail(ctx: contract.Context, error=error) -> None:
                    raise error

                data = self.result(["toy"], command(fail))
                self.assertEqual(data["exit_code"], 1)

                self.assertIn(data["next"], ("cabin1 repair --json", "ask_owner"))

    def test_failed_repair_does_not_suggest_repair(self) -> None:
        """following next never leads back to the command that just failed."""

        def fail(ctx: contract.Context) -> None:
            raise RuntimeError("boom")

        data = self.result(["repair"], command(fail, name="repair"))
        self.assertEqual(data["next"], "ask_owner")

    def test_warnings_are_listed(self) -> None:
        """Problems that did not stop the command are listed."""

        def warn(ctx: contract.Context) -> None:
            ctx.warn("old backup")

        self.assertEqual(
            self.result(["toy"], command(warn))["warnings"], ["old backup"]
        )

    def test_stray_prints_do_not_break_the_object(self) -> None:
        """A handler that prints does not add to stdout."""

        def noisy(_ctx: contract.Context) -> None:
            print('{"second": "object"}')

        self.assertTrue(self.result(["toy"], command(noisy))["ok"])

    def test_hostile_strings_are_cleaned(self) -> None:
        """Control characters are removed, newline and tab stay."""
        hostile = "a\x1b[31mb\x00c\rd\ne\tf\x7f\x9b\udcff"
        data = self.result(
            ["toy"], command(lambda ctx: {"stdout": hostile, "list": [hostile]})
        )
        self.assertEqual(data["stdout"], "a[31mbcd\ne\tf\ufffd")
        self.assertEqual(data["list"], [data["stdout"]])

    def test_data_cannot_replace_the_envelope(self) -> None:
        """A handler cannot report success through its data."""
        data = self.result(["toy"], command(lambda ctx: {"ok": False}))
        self.assertEqual(data["exit_code"], 1)

    def test_output_that_is_no_json_gives_1(self) -> None:
        """Data that cannot be written as JSON is an unexpected error."""
        for bad in (object(), float("nan"), b"x"):
            data = self.result(["toy"], command(lambda ctx, bad=bad: {"x": bad}))
            self.assertEqual(data["exit_code"], 1)

    def test_stub_handler(self) -> None:
        """An unbuilt command says so and is never a success."""
        data = self.result(["toy"], command(contract.Stub("C9")))
        self.assertEqual(data["exit_code"], 1)
        self.assertIn("C9 is not built", data["message"])
        self.assertEqual(data["next"], "ask_owner")


class ParsingTest(unittest.TestCase):
    """Invalid input gives 2 before the handler runs."""

    def setUp(self) -> None:
        self.seen: list[Mapping[str, Any]] = []
        self.command = command(
            lambda ctx: self.seen.append(ctx.args),
            options=(
                contract.Option("--project", contract.Kind.PROJECT, required=True),
                contract.Option("--timeout", contract.Kind.INT, minimum=1),
                contract.Option("--id", contract.Kind.ID),
                contract.Option("--list", contract.Kind.SWITCH),
            ),
            argv=True,
            lock=contract.Lock.SHARED,
        )

    def code(self, *argv: str) -> int:
        """Return the exit code for one command line."""
        code, out = dispatch(["toy", *argv], self.command)
        data = jsoncheck.check(out, code)
        self.assertEqual(data["changed"], "no")
        return code

    def test_valid(self) -> None:
        """Values are converted; everything after -- belongs to the command."""
        self.assertEqual(
            self.code("--project", "p-1", "--timeout", "5", "--", "ls", "--", "-l"), 0
        )
        self.assertEqual(self.seen[0]["project"], "p-1")
        self.assertEqual(self.seen[0]["timeout"], 5)
        self.assertEqual(self.seen[0]["argv"], ["ls", "--", "-l"])
        self.assertIsNone(self.seen[0]["id"])
        self.assertIsNone(self.seen[0]["wait"])
        self.assertFalse(self.seen[0]["list"])

    def test_invalid(self) -> None:
        """Each of these is refused and the handler is not called."""
        good = ("--project", "p", "--", "ls")
        cases = [
            ("--", "ls"),
            ("--project", "p"),
            ("--project", "p", "--"),
            ("--no-such-option", *good),
            ("--proj", "p", "--", "ls"),
            ("--help", *good),
            ("extra", *good),
            ("--timeout", "0", *good),
            ("--timeout", "x", *good),
            ("--wait", "-1", *good),
            ("--id", "../x", *good),
            ("--id", "A", *good),
        ]
        for name in ("", "-a", "a-", "A", "a.b", "a/b", "a" * 32, "p\n"):
            cases.append(("--project", name, "--", "ls"))
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.code(*argv), 2)
        self.assertEqual(self.seen, [])

    def test_cross_option_check(self) -> None:
        """A command's own rule for its options gives 2."""
        checked = command(lambda ctx: {}, check=lambda args: "Give one of them.")
        code, out = dispatch(["toy"], checked)
        self.assertEqual(code, 2)
        self.assertEqual(jsoncheck.check(out, code)["message"], "Give one of them.")

    def test_argv_refused_without_argv_command(self) -> None:
        """-- is invalid for a command that takes no command line."""
        self.assertEqual(dispatch(["toy", "--", "ls"], command(lambda c: {}))[0], 2)

    def test_unknown_or_missing_command(self) -> None:
        """No command and unknown commands give 2."""
        for argv in ([], ["nothing"], ["--json"], ["backup", "nothing"]):
            with self.subTest(argv=argv):
                code, out = dispatch(argv, command(lambda ctx: {}))
                self.assertEqual(code, 2)
                self.assertEqual(jsoncheck.check(out, code)["next"], "ask_owner")

    def test_two_words_and_variants(self) -> None:
        """Command names of two words and variants selected by a flag."""
        commands = [
            command(lambda ctx: {"got": "backup"}, name="backup"),
            command(lambda ctx: {"got": "prune"}, name="backup prune"),
            command(lambda ctx: {"got": "rm"}, name="rm"),
            command(
                lambda ctx: {"got": "rm-without"},
                name="rm",
                flag="--without-backup",
            ),
        ]
        for argv, got in (
            (["backup"], "backup"),
            (["backup", "prune"], "prune"),
            (["rm"], "rm"),
            (["rm", "--without-backup"], "rm-without"),
        ):
            code, out = dispatch(argv, *commands)
            self.assertEqual(json.loads(out)["got"], got, argv)
            self.assertEqual(code, 0)


class CommandTest(unittest.TestCase):
    """A command has to describe its options, its lock and its steps."""

    def test_missing_description(self) -> None:
        """Options, lock and steps have no default."""
        values: dict[str, Any] = {
            "name": "toy",
            "handler": lambda ctx: {},
            "lock": contract.Lock.NONE,
            "steps": ("a",),
            "options": (),
            "example": (),
        }
        contract.Command(**values)
        for field in ("options", "lock", "steps", "example"):
            with self.subTest(field=field), self.assertRaises(TypeError):
                contract.Command(**{k: v for k, v in values.items() if k != field})

    def test_wrong_description(self) -> None:
        """Empty or repeated steps and a wrong lock are refused."""
        for change in (
            {"steps": ()},
            {"steps": ("a", "a")},
            {"lock": "shared"},
            {"options": [contract.Option("--x")]},
            {"recovery_steps": ("work",)},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                command(lambda ctx: {}, **change)

    def test_undeclared_step(self) -> None:
        """A step that is not declared is an error, so a rename is seen."""
        ctx = contract.Context(command(lambda c: {}, recovery_steps=("undo",)), {})
        ctx.step("work")
        ctx.step("undo")
        with self.assertRaises(RuntimeError):
            ctx.step("renamed")

    def test_lock_table(self) -> None:
        """The table of design section 11, "What can run together"."""
        lock = contract.Lock
        together = {
            (lock.SHARED, lock.SHARED),
            (lock.SHARED, lock.JOB),
            (lock.JOB, lock.SHARED),
        }
        for held in (lock.SHARED, lock.JOB, lock.EXCLUSIVE):
            for wanted in (lock.SHARED, lock.JOB, lock.EXCLUSIVE):
                self.assertEqual(
                    contract.can_run_together(held, wanted),
                    (held, wanted) in together,
                    (held, wanted),
                )
        for other in lock:
            self.assertTrue(contract.can_run_together(lock.NONE, other))
            self.assertTrue(contract.can_run_together(other, lock.NONE))

    def test_design_table(self) -> None:
        """Every command of design section 9 is in the table of commands."""
        names = {key[0] for key in contract.DESIGN_COMMANDS}
        for name in (
            "doctor setup create seed exec run job install cp backup submit stop "
            "repair status rm approve publish restore"
        ).split():
            self.assertIn(name, names)
        owner = {key for key, spec in contract.DESIGN_COMMANDS.items() if spec[1]}
        self.assertEqual(
            owner,
            {
                ("approve", None),
                ("publish", None),
                ("restore", None),
                ("repo add", None),
                ("repo remove", None),
                ("backup prune", None),
                ("rm", "--without-backup"),
                ("setup", "--update-sbx"),
                ("setup approval-key", None),
                ("setup github-app", None),
                ("setup branch-protection", None),
            },
        )


class SharedTest(unittest.TestCase):
    """Names, output limits, clock, paths and data files."""

    def test_sandbox_names(self) -> None:
        """Sandbox names of the three kinds never clash."""
        self.assertEqual(contract.sandbox_name("p-1"), "cabin1-p-1")
        for kind in ("install", "test"):
            name = contract.helper_name("p", contract.SandboxKind(kind), "ab12")
            self.assertEqual(name, f"cabin1-p.{kind}-ab12")
            self.assertEqual(contract.project_of(name), "p")
        self.assertEqual(contract.project_of("cabin1-p"), "p")
        for foreign in ("other", "cabin1-", "cabin1-A", "cabin1-p.x-1", "cabin1p"):
            self.assertIsNone(contract.project_of(foreign), foreign)
        with self.assertRaises(ValueError):
            contract.sandbox_name("../x")

    def test_new_id(self) -> None:
        """IDs are unique and safe as file names."""
        ids = {contract.new_id() for _ in range(100)}
        self.assertEqual(len(ids), 100)
        for one in ids:
            self.assertTrue(contract.valid_id(one))

    def test_cap_output(self) -> None:
        """The beginning and the end are kept."""
        self.assertEqual(contract.cap_output(b"abc\x1b", 10), ("abc", False))
        text, cut = contract.cap_output(b"A" * 40 + b"B" * 40 + b"C" * 40, 20)
        self.assertTrue(cut)
        self.assertTrue(text.startswith("A" * 10))
        self.assertTrue(text.endswith("C" * 10))
        self.assertNotIn("B", text)
        self.assertLess(len(text), 80)
        self.assertEqual(contract.cap_output(b"\xff", 10), ("\ufffd", False))

    def test_inside(self) -> None:
        """Every command in a sandbox runs under timeout."""
        self.assertEqual(
            contract.inside(["sleep", "1"], 90, 10),
            ["timeout", "--kill-after=10s", "90", "sleep", "1"],
        )

    def test_clock_excludes_sleep(self) -> None:
        """Deadlines use the clock that stops while the host sleeps."""
        asked: list[int] = []

        def fake(which: int) -> float:
            asked.append(which)
            return 7.0

        with mock.patch("time.clock_gettime", fake):
            value = contract.Clock().awake()
        if sys.platform == "darwin":
            self.assertEqual(value, 7.0)
            self.assertEqual(asked, [__import__("time").CLOCK_UPTIME_RAW])

    def test_stuck_sandbox(self) -> None:
        """A sandbox that cannot be stopped: exit 8 and ask the owner."""
        error = contract.stuck("cabin1-p")
        self.assertEqual(error.code, contract.Exit.REFUSED)
        self.assertEqual(error.next, contract.ASK_OWNER)
        self.assertIn("sbx daemon restart", error.message)

    def test_state_paths(self) -> None:
        """All state paths are below the root and reject unsafe names."""
        paths = contract.StatePaths(Path("/x"))
        for path in (
            paths.project_record("p"),
            paths.project_lock("p"),
            paths.job_lock("p"),
            paths.job("p", "j1"),
            paths.job_output("p", "j1", "stdout"),
            paths.operation("p", "o1"),
            paths.marker("p", "m1"),
            paths.pending_stop("p"),
            paths.backup("p", "b1"),
            paths.staging("p"),
            paths.install_name("p", "cabin1-p.install-ab12"),
        ):
            self.assertEqual(path.relative_to("/x").parts[:2], ("projects", "p"))
        self.assertEqual(
            paths.install_name("p", "cabin1-p.install-ab12"),
            Path("/x/projects/p/installs/cabin1-p.install-ab12.json"),
        )
        for name in ("cabin1-p", "cabin1-q.install-ab12", "cabin1-p.test-ab12"):
            with self.assertRaises(ValueError):
                paths.install_name("p", name)
        with self.assertRaises(ValueError):
            paths.project_record("..")
        with self.assertRaises(ValueError):
            paths.job("p", "../../x")

    def test_default_state_folder_ignores_home(self) -> None:
        """An agent cannot move the state folder with an environment variable."""
        with tempfile.TemporaryDirectory() as other:
            with mock.patch.dict("os.environ", {"HOME": other}):
                self.assertNotIn(other, str(contract.state_root()))

    def test_data_files(self) -> None:
        """The data formats that several units rely on."""
        limits = json.loads((kit.REPO / "share/limits.json").read_text("utf-8"))
        self.assertEqual(limits["format"], contract.FORMAT)
        parsed = contract.Limits.from_json(limits)
        self.assertEqual(
            (parsed.cpus, parsed.memory_gib, parsed.max_running), (2, 4, 3)
        )
        self.assertEqual(parsed.exec_timeout_s, 90)
        self.assertEqual(parsed.lock_wait_s, 10)
        self.assertEqual(parsed.output_bytes, 1048576)
        self.assertEqual(parsed.sbx_kill_after_s, 5)
        with self.assertRaises(ValueError):
            contract.Limits.from_json({**limits, "surprise": 1})
        with self.assertRaises(ValueError):
            contract.Limits.from_json({**limits, "cpus": "2"})
        pin = contract.image_pin()
        self.assertEqual(pin.reference, "dhi.io/sbx-templates:shell")
        self.assertRegex(pin.digest, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(pin.ref, f"{pin.reference}@{pin.digest}")

    def test_limits_of_host_files(self) -> None:
        """Job output is 64 MiB a stream, copying out 1 GiB."""
        data = json.loads((kit.REPO / "share/limits.json").read_text("utf-8"))
        parsed = contract.Limits.from_json(data)
        self.assertEqual(parsed.job_output_max_bytes, 64 * 2**20)
        self.assertEqual(parsed.copy_out_max_bytes, 2**30)
        self.assertEqual(parsed.publish_max_file_bytes, 100 * 2**20)
        self.assertEqual(parsed.approval_start_s, 3600)
        self.assertEqual(parsed.approval_finish_s, 24 * 3600)

    def test_images_lock(self) -> None:
        """The shipped file names one image; earlier ones may be listed."""
        text = (kit.REPO / "share/images.lock").read_text("utf-8")
        shipped = contract.parse_images(json.loads(text))["shell"]
        self.assertEqual(shipped.earlier, ())
        self.assertTrue(shipped.lists(shipped.digest))
        old = "sha256:" + "1" * 64
        data = json.loads(text)
        data["images"]["shell"]["earlier"] = [old]
        pin = contract.parse_images(data)["shell"]
        self.assertEqual((pin.digest, pin.earlier), (shipped.digest, (old,)))
        self.assertTrue(pin.lists(old))
        self.assertFalse(pin.lists("sha256:" + "2" * 64))
        self.assertFalse(pin.lists(None))

    def test_malformed_images_lock(self) -> None:
        """Every entry is checked; nothing unknown is passed over."""
        good = {"reference": "a.example/b:c", "digest": "sha256:" + "0" * 64}
        old = "sha256:" + "1" * 64
        entries: tuple[Any, ...] = (
            [],
            {"reference": good["reference"]},
            {"digest": good["digest"]},
            {**good, "surprise": 1},
            {**good, "reference": ""},
            {**good, "reference": "a b"},
            {**good, "reference": "a@sha256:x"},
            {**good, "reference": 1},
            {**good, "digest": "sha256:" + "0" * 63},
            {**good, "digest": "sha256:" + "G" * 64},
            {**good, "digest": None},
            {**good, "earlier": old},
            {**good, "earlier": None},
            {**good, "earlier": [1]},
            {**good, "earlier": [{"digest": old}]},
            {**good, "earlier": ["sha256:short"]},
            {**good, "earlier": [old + "\n"]},
            {**good, "earlier": [old, old]},
            {**good, "earlier": [good["digest"]]},
        )
        files: list[Any] = [{"format": 1, "images": {"shell": e}} for e in entries]
        files += [
            [],
            {"format": 2, "images": {"shell": good}},
            {"format": 1},
            {"format": 1, "images": []},
            {"format": 1, "images": {"shell": good}, "surprise": 1},
        ]
        for data in files:
            with self.subTest(data=data), self.assertRaises(ValueError):
                contract.parse_images(data)

    def test_records_have_a_format(self) -> None:
        """Every shared record carries the format version."""
        for record in (
            contract.ProjectRecord,
            contract.JobRecord,
            contract.OperationRecord,
            contract.PendingStop,
            contract.BackupRecord,
        ):
            self.assertIn("format", record.__annotations__, record.__name__)


class ReleaseTest(unittest.TestCase):
    """bin/cabin1 and the modules as they are installed."""

    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        for part in ("bin", "lib", "share"):
            shutil.copytree(
                kit.REPO / part,
                self.folder / part,
                ignore=shutil.ignore_patterns("__pycache__"),
            )

    def run_release(self, *argv: str) -> tuple[int, dict[str, Any]]:
        """Run the copied release."""
        done = env.capture(sys.executable, str(self.folder / "bin/cabin1"), *argv)
        return done.returncode, jsoncheck.check(done.stdout, done.returncode)

    def add_module(self, name: str, text: str) -> None:
        """Add a module as a later unit would."""
        (self.folder / "lib/cabin1" / f"{name}.py").write_text(text, "utf-8")

    def test_a_new_module_is_found(self) -> None:
        """A later command needs no change of bin/cabin1."""
        self.add_module(
            "later",
            "from cabin1 import contract\n"
            "COMMANDS = (contract.Command(name='later', handler=lambda c: {'n': 1},\n"
            "    lock=contract.Lock.NONE, steps=('a',), options=(), example=()),)\n",
        )
        code, data = self.run_release("later")
        self.assertEqual((code, data["n"]), (0, 1))

    def test_a_broken_module_does_not_stop_the_others(self) -> None:
        """It is reported as a warning, and never hidden."""
        self.add_module("broken", "def (:\n")
        code, data = self.run_release("status", "--no-such-option")
        self.assertEqual(code, 2)
        self.assertIn("broken", " ".join(data["warnings"]))
        code, data = self.run_release("broken-command")
        self.assertEqual(code, 1)
        self.assertIn("broken", data["message"])

    def test_copy_does_not_shadow_the_standard_library(self) -> None:
        """lib/ is on the path, lib/cabin1/ is not."""
        script = (
            "import copy, runpy, sys\n"
            "sys.argv = [sys.argv[1], 'status', '--bad']\n"
            "try:\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "assert not [p for p in sys.path if p.rstrip('/').endswith('lib/cabin1')]\n"
            "del sys.modules['copy']\n"
            "import copy\n"
            "assert hasattr(copy, 'deepcopy'), copy.__file__\n"
        )
        done = env.capture(
            sys.executable, "-c", script, str(self.folder / "bin/cabin1")
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(hasattr(copy, "deepcopy"))


class InterfaceTest(unittest.TestCase):
    """Every Core module has its fixed, typed interface."""

    def test_names(self) -> None:
        """The names other units call exist."""
        for module, names in INTERFACES.items():
            with self.subTest(module=module):
                loaded = __import__(f"cabin1.{module}", fromlist=["x"])
                missing = [n for n in names.split() if not hasattr(loaded, n)]
                self.assertEqual(missing, [])
        sbx = __import__("cabin1.sbx", fromlist=["x"])
        missing = [n for n in SBX_METHODS.split() if not hasattr(sbx.Sbx, n)]
        self.assertEqual(missing, [])

    def test_typed(self) -> None:
        """Every public function and method has annotations."""
        for module in INTERFACES:
            loaded = __import__(f"cabin1.{module}", fromlist=["x"])
            found: list[Any] = []
            for name, value in vars(loaded).items():
                if name.startswith("_") or getattr(value, "__module__", "") != (
                    f"cabin1.{module}"
                ):
                    continue
                if inspect.isfunction(value):
                    found.append(value)
                elif inspect.isclass(value) and not dataclasses.is_dataclass(value):
                    found += [
                        v
                        for n, v in vars(value).items()
                        if inspect.isfunction(v) and not n.startswith("_")
                    ]
            for function in found:
                with self.subTest(function=f"{module}.{function.__qualname__}"):
                    signature = inspect.signature(function)
                    self.assertIsNot(
                        signature.return_annotation, inspect.Signature.empty
                    )
                    for param in signature.parameters.values():
                        if param.name != "self":
                            self.assertIsNot(param.annotation, inspect.Parameter.empty)


if __name__ == "__main__":
    unittest.main()
