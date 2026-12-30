"""Tests of ``cabin1 status`` (C10, design section 14), against the replaced sbx.

Host records are written with the functions of the units that own them. Most
tests run the command in this process, so that the pending stops of unit C7 can
be given to it; the others run cabin1 as a real process.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import unittest
from typing import Any
from unittest import mock

from kit import common, env, jsoncheck, snapshot

from cabin1 import contract, defaults, execute, locks, operations, state, status

READ_ONLY = {
    ("ls",),
    ("inspect",),
    ("df",),
    ("version",),
    ("policy", "ls"),
    ("policy", "log"),
    ("settings", "get"),
    ("secret", "ls"),
    ("mcp", "ls"),
    ("daemon", "status"),
    ("daemon", "logs"),
}
WORK = contract.Command(
    name="seed",
    handler=contract.Stub("D2"),
    lock=contract.Lock.EXCLUSIVE,
    steps=("one",),
    options=(),
    example=(),
)


def name_of(project: str) -> str:
    """Return the sandbox name of a project."""
    return contract.sandbox_name(project)


class StatusCase(unittest.TestCase):
    """One host with a replaced sbx; this process writes its records."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)
        self.fake = self.made.fake
        self.stops: dict[str, contract.PendingStop] = {}
        path = f"{self.fake.program.parent}:/usr/bin:/bin"
        for patch in (
            mock.patch.object(contract, "state_root", lambda: self.made.state),
            mock.patch.dict(os.environ, {"PATH": path}),
            mock.patch.object(execute, "pending_stop", self.stops.get),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def project(
        self, project: str = "t-1", box: str | None = "stopped", **changes: Any
    ) -> contract.ProjectRecord:
        """Record a project; ``box`` is the status of its sandbox, None: none."""
        sandbox = name_of(project)
        ident = "gone-id"
        if box:
            ident = self.fake.add_sandbox(sandbox, box)
            self.fake.add_rule(sandbox, "**", "deny")
        record = contract.ProjectRecord(
            format=contract.FORMAT,
            project=project,
            sandbox=sandbox,
            sandbox_id=ident,
            created_at=contract.timestamp(),
            image_digest=contract.image_pin().digest,
            cpus=2,
            memory_gib=4,
            disk_gib=20,
            stuck=None,
            seed=None,
            last_install=None,
            last_submit=None,
        )
        record.update(changes)  # type: ignore[typeddict-item]
        state.save_project(record)
        return record

    def config(self, **limits: int) -> None:
        """Write an owner configuration with these limits."""
        state.write_record(
            contract.paths().config, {"format": contract.FORMAT, "limits": limits}
        )

    def status(self, *argv: str, code: int = 0) -> dict[str, Any]:
        """Run ``cabin1 status`` in this process and check its output."""
        out = io.StringIO()
        registry = contract.Registry.of(status.COMMANDS)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            found = contract.main(
                ["status", *argv, "--json"], registry=registry, out=out
            )
        data = jsoncheck.check(out.getvalue(), found)
        self.assertEqual(found, code, f"{data}\n{errors.getvalue()}")
        return data

    def real(self, *argv: str, no_sbx: bool = False) -> dict[str, Any]:
        """Run ``cabin1 status`` as a real process; it has to succeed."""
        result = self.made.run("status", *argv, "--json", no_sbx=no_sbx)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 0, f"{data}\n{result.stderr}")
        return data

    def one(self, project: str = "t-1") -> dict[str, Any]:
        """Return the report of one project."""
        found: dict[str, Any] = self.status("--project", project)["projects"][0]
        return found

    def words(self) -> list[str]:
        """Return the first word of every sbx call."""
        return [call["argv"][0] for call in self.fake.calls()]

    def check_read_only(self) -> list[list[str]]:
        """Fail for a changing sbx call; return the exec calls."""
        inside = []
        for call in self.fake.calls():
            argv = call["argv"]
            if argv[0] == "exec":
                inside.append(argv)
            else:
                known = tuple(argv[:2]) in READ_ONLY or tuple(argv[:1]) in READ_ONLY
                self.assertTrue(known, f"not a read-only call: {argv}")
        return inside

    def files(self) -> dict[str, bytes]:
        """Return the content of every state file."""
        return {
            path.relative_to(self.made.state).as_posix(): path.read_bytes()
            for path in self.made.state.rglob("*")
            if path.is_file()
        }


def checks(entries: list[dict[str, Any]]) -> set[str]:
    """Return the names of the failed checks."""
    return {entry["check"] for entry in entries}


class ViewTest(StatusCase):
    """What the view shows of a healthy host and of its records."""

    def test_healthy_project(self) -> None:
        """Every part of the report is there and nothing is wrong."""
        self.project(
            last_install="2026-01-02T03:04:05Z", last_submit="2026-02-03T04:05:06Z"
        )
        data = self.status()
        self.assertEqual((data["live"], data["changed"]), ("ok", "no"))
        self.assertEqual(data["warnings"], [])
        self.assertEqual((data["drift"], data["drift_checked"]), ([], True))
        self.assertEqual(data["unrecorded_sandboxes"], [])
        self.assertEqual(data["disk"]["summaries"][0]["type"], "Images")
        self.assertIn("running", data["daemon"]["status"])
        self.assertEqual(data["daemon"]["log"], "")
        report = data["projects"][0]
        self.assertEqual(report["project"], "t-1")
        self.assertEqual(
            report["sandbox"],
            {
                "name": "cabin1-t-1",
                "state": "stopped",
                "recorded": True,
                "stale": False,
                "stuck": None,
            },
        )
        self.assertEqual((report["drift"], report["drift_checked"]), ([], True))
        for empty in ("jobs", "operations", "helper_sandboxes", "audit"):
            self.assertEqual(report[empty], [], empty)
        self.assertIsNone(report["pending_stop"])
        self.assertIsNone(report["backup"])
        self.assertIsNone(report["error"])
        self.assertEqual(report["last_install"], "2026-01-02T03:04:05Z")
        self.assertEqual(report["last_submit"], "2026-02-03T04:05:06Z")
        self.assertEqual(
            report["network"], {"allowed": [], "blocked": [], "omitted": 0}
        )

    def test_no_projects(self) -> None:
        """An empty host gives an empty list."""
        data = self.status()
        self.assertEqual((data["live"], data["projects"]), ("ok", []))

    def test_project_filter(self) -> None:
        """``--project`` shows that project only."""
        self.project("t-1")
        self.project("t-2")
        self.assertEqual(
            [r["project"] for r in self.status()["projects"]], ["t-1", "t-2"]
        )
        before = len(self.fake.calls())
        data = self.status("--project", "t-2")
        self.assertEqual([r["project"] for r in data["projects"]], ["t-2"])
        asked = [word for c in self.fake.calls()[before:] for word in c["argv"]]
        self.assertNotIn("cabin1-t-1", asked)

    def test_unknown_project(self) -> None:
        """An unknown project gives 4 and points to the list."""
        data = self.status("--project", "t-none", code=4)
        self.assertEqual(data["next"], "cabin1 status --json")
        self.assertEqual(data["changed"], "no")

    def test_running_and_lost_jobs(self) -> None:
        """A live job is running, one without a worker is lost (T-58)."""
        self.project(box="running")
        for ident, ended in (("j-1", "succeeded"), ("j-2", "running")):
            self.job(ident, ended)
        self.job("j-3", "running")
        lock = contract.paths().job("t-1", "j-3").with_suffix(".lock")
        with locks.file_lock(lock) as held:
            self.assertTrue(held)
            jobs = self.one()["jobs"]
        found = [(job["id"], job["state"]) for job in jobs]
        self.assertEqual(found, [("j-2", "lost"), ("j-3", "running")])
        self.assertEqual(jobs[1]["deadline_at"], "2026-03-04T05:06:07Z")
        self.assertEqual(jobs[1]["kind"], "run")
        stored = state.read_record(contract.paths().job("t-1", "j-2"), [])
        self.assertEqual((stored or {})["state"], "running")

    def job(self, ident: str, current: str) -> None:
        """Write a job record."""
        record = contract.JobRecord(
            format=contract.FORMAT,
            id=ident,
            project="t-1",
            sandbox_id="x",
            kind="run",
            state=current,
            argv=["true"],
            task=None,
            data={},
            created_at=f"2026-03-04T05:00:0{ident[-1]}Z",
            ended_at=None,
            timeout_s=60,
            started_awake=1.0,
            deadline_at="2026-03-04T05:06:07Z",
            worker_pid=1,
            exit_code=None,
            truncated=False,
            message=None,
        )
        state.write_record(contract.paths().job("t-1", ident), record)

    def test_damaged_job_does_not_hide_others(self) -> None:
        """An unreadable job record is reported; the other jobs are shown."""
        self.project()
        self.job("j-2", "running")
        contract.paths().job("t-1", "j-1").write_bytes(b"{")
        data = self.status("--project", "t-1")
        self.assertEqual([j["id"] for j in data["projects"][0]["jobs"]], ["j-2"])
        self.assertIn("j-1", " ".join(data["warnings"]))

    def test_unfinished_operations(self) -> None:
        """Live and interrupted work is reported and left as it is."""
        record = self.project()
        ctx = contract.Context(WORK, {})
        with contextlib.suppress(RuntimeError):
            with operations.operation(ctx, "t-1", record["sandbox"], None):
                raise RuntimeError("interrupted")
        with operations.operation(ctx, "t-1", record["sandbox"], None):
            before = self.files()
            found = self.one()["operations"]
            self.assertEqual(self.files(), before)
        self.assertEqual(sorted(o["live"] for o in found), [False, True])
        self.assertEqual({o["command"] for o in found}, {"seed"})
        for entry in found:
            self.assertEqual(
                set(entry), {"id", "command", "step", "started_at", "live"}
            )

    def test_project_with_only_an_operation(self) -> None:
        """A create that stopped before its record is still shown."""
        ctx = contract.Context(WORK, {})
        with contextlib.suppress(RuntimeError):
            with operations.operation(ctx, "t-9", name_of("t-9"), None):
                raise RuntimeError("interrupted")
        self.fake.add_sandbox(name_of("t-9"), "stopped")
        report = self.status()["projects"][0]
        self.assertEqual(report["project"], "t-9")
        self.assertEqual(report["sandbox"]["state"], "stopped")
        self.assertFalse(report["sandbox"]["recorded"])
        self.assertIsNone(report["sandbox"]["stale"])
        self.assertEqual(len(self.one("t-9")["operations"]), 1)
        self.assertEqual(self.check_read_only(), [])

    def test_pending_stop(self) -> None:
        """A pending stop is reported."""
        self.project()
        self.stops["t-1"] = contract.PendingStop(
            format=contract.FORMAT,
            project="t-1",
            sandbox_id="x",
            reason="A command timed out.",
            created_at="2026-03-04T05:06:07Z",
        )
        self.assertEqual(
            self.one()["pending_stop"],
            {"reason": "A command timed out.", "created_at": "2026-03-04T05:06:07Z"},
        )

    def test_pending_stop_that_cannot_be_read(self) -> None:
        """It is unknown then, not absent, and the reason is given."""
        self.project()
        broken = contract.CabinError(
            contract.Exit.ERROR, "Markers cannot be read.", next=contract.ASK_OWNER
        )
        with mock.patch.object(execute, "pending_stop", side_effect=broken):
            data = self.status()
        self.assertEqual(data["projects"][0]["pending_stop"], "unknown")
        self.assertIn("Markers cannot be read.", " ".join(data["warnings"]))

    def backup(self, ident: str, created_at: str, complete: bool = True) -> None:
        """Write a backup record, with or without its tar file."""
        record = contract.BackupRecord(
            format=contract.FORMAT,
            id=ident,
            project="t-1",
            sandbox_id="x",
            created_at=created_at,
            origin="agent",
            size=3,
            sha256="0" * 64,
            skipped=[],
            settings={},
            seed=None,
        )
        state.write_record(contract.paths().backup_record("t-1", ident), record)
        if complete:
            contract.paths().backup("t-1", ident).write_bytes(b"tar")

    def test_last_backup_and_its_age(self) -> None:
        """The newest complete backup is shown with its age."""
        self.project()
        self.backup("b-1", "2026-01-01T00:00:00Z")
        self.backup("b-2", contract.timestamp())
        self.backup("b-3", "2999-01-01T00:00:00Z", complete=False)
        data = self.status()
        found = data["projects"][0]["backup"]
        self.assertEqual(
            (found["id"], found["origin"], found["size"]), ("b-2", "agent", 3)
        )
        self.assertLess(found["age_s"], 60)
        self.assertIn("b-3", " ".join(data["warnings"]))

    def test_age_uses_the_clock(self) -> None:
        """The age is measured with cabin1's clock."""
        self.project()
        self.backup("b-1", contract.timestamp())
        self.made.clock.advance(7200)
        age = self.real()["projects"][0]["backup"]["age_s"]
        self.assertGreaterEqual(age, 7199)
        self.assertLess(age, 7300)

    def test_audit_entries(self) -> None:
        """The last entries of the project in the audit log are shown."""
        self.project()
        for number in range(7):
            state.audit("create", "t-1", number, contract.Changed.YES, {"a": 1})
        state.audit("create", "t-2", 0, contract.Changed.YES)
        with open(contract.paths().audit_log, "ab") as log:
            log.write(b'{"format": 1, "ts"')
        data = self.status()
        entries = data["projects"][0]["audit"]
        self.assertEqual([e["exit_code"] for e in entries], [2, 3, 4, 5, 6])
        self.assertEqual(set(entries[0]), {"ts", "command", "exit_code", "changed"})
        self.assertIn("audit log", " ".join(data["warnings"]))

    def test_network_log(self) -> None:
        """Allowed and blocked requests of the sandbox are shown, newest kept."""
        self.project()
        blocked = [
            {"host": f"h{n}.example:443", "last_seen": f"2026-01-01T00:00:{n:02}Z"}
            for n in range(59, -1, -1)
        ]
        self.fake.on(
            "policy", "log", stdout=json.dumps({"allowed": [], "blocked": blocked})
        )
        network = self.one()["network"]
        self.assertEqual((len(network["blocked"]), network["omitted"]), (50, 10))
        self.assertEqual(network["blocked"][-1]["host"], "h59.example:443")
        self.assertEqual(network["blocked"][0]["host"], "h10.example:443")

    def test_reports_of_other_modules(self) -> None:
        """``REPORTS`` add to a project; a failing one is a warning."""
        self.project()

        def extra(_ctx: contract.Context, project: str) -> dict[str, Any]:
            return {"watchdog": project}

        def broken(_ctx: contract.Context, _project: str) -> dict[str, Any]:
            raise contract.CabinError(
                contract.Exit.ERROR, "No watchdog data.", next=contract.ASK_OWNER
            )

        with mock.patch.object(execute, "REPORTS", (broken, extra), create=True):
            data = self.status()
        self.assertEqual(data["projects"][0]["watchdog"], "t-1")
        self.assertIn("No watchdog data.", " ".join(data["warnings"]))

    def test_report_cannot_replace_a_field(self) -> None:
        """A report that would hide a field is an error."""
        self.project()

        def clash(_ctx: contract.Context, _project: str) -> dict[str, Any]:
            return {"jobs": []}

        with mock.patch.object(execute, "REPORTS", (clash,), create=True):
            self.assertIn("jobs", self.status(code=1)["message"])

    def test_project_report(self) -> None:
        """The public function gives the same report."""
        self.project()
        command = status.COMMANDS[0]
        ctx = contract.Context(command, {})
        found = status.project_report(ctx, "t-1")
        self.assertEqual(found, self.one())
        self.assertEqual(ctx.changed, contract.Changed.NO)


class DriftTest(StatusCase):
    """Sandbox states and drift from the hardened defaults."""

    def test_changes_no_sandbox(self) -> None:
        """Status only reads, also when much is wrong (T-28)."""
        self.project("t-1", "stopped")
        self.project("t-2", "running")
        self.fake.add_sandbox("cabin1-t-1.install-ab12", "running")
        self.fake.add_sandbox("cabin1-t-3", "stopped")
        self.fake.add_rule(None, "example.com:443")
        before = snapshot.Snapshot.take(self.fake)
        states = {n: b["status"] for n, b in self.fake.sandboxes().items()}
        data = self.real()
        before.assert_same(snapshot.Snapshot.take(self.fake))
        self.assertEqual(
            {n: b["status"] for n, b in self.fake.sandboxes().items()}, states
        )
        self.assertEqual(self.check_read_only(), [])
        self.assertEqual(data["changed"], "no")

    def test_runs_nothing_in_a_sandbox(self) -> None:
        """``sbx exec`` can start a sandbox that is just stopping (design 14)."""
        self.project("t-1", "running")
        self.project("t-2", "stopped")
        for helper in ("install-ab12", "test-ab12"):
            self.fake.add_sandbox(f"cabin1-t-1.{helper}", "running")
        for argv in ((), ("--project", "t-1")):
            self.status(*argv)
        self.assertNotIn("exec", self.words())
        first, second = self.status()["projects"]
        # The SSH agent socket of a running sandbox was not looked for.
        self.assertFalse(first["drift_checked"])
        self.assertTrue(second["drift_checked"])

    def test_pending_stops_of_unit_c7(self) -> None:
        """A recorded stop and a left-over marker are shown, not "unknown"."""
        self.project("t-1", "running")
        self.project("t-2", "running")
        self.project("t-3")
        execute.record_pending_stop("t-1", "A command reached its time limit.")
        marker = contract.paths().marker("t-2", "m-1")
        marker.parent.mkdir(parents=True)
        marker.touch()
        found = [r["pending_stop"] for r in self.real()["projects"]]
        self.assertEqual(found[0]["reason"], "A command reached its time limit.")
        self.assertIn("without cleaning up", found[1]["reason"])
        self.assertIsNone(found[2])
        self.assertTrue(marker.exists())

    def test_host_wide_and_project_findings(self) -> None:
        """Each finding is shown where it belongs."""
        self.project("t-1", None, sandbox_id=None)
        self.fake.add_sandbox("cabin1-t-1", "stopped")
        self.project("t-2")
        self.fake.add_sandbox("cabin1-t-2.install-ab12", "stopped")
        kept = defaults.kept_file("cabin1-t-2.install-ab12")
        state.write_record(kept, {"format": contract.FORMAT})
        self.fake.add_rule(None, "example.com:443")
        data = self.status()
        self.assertEqual(checks(data["drift"]), {"global-allow-rules"})
        second = data["projects"][1]
        self.assertEqual(checks(second["drift"]), {"leftover-install"})
        self.assertEqual(
            second["helper_sandboxes"],
            [{"name": "cabin1-t-2.install-ab12", "state": "stopped"}],
        )
        self.assertEqual(second["drift"][0]["effect"], "repaired")

    def test_missing_deny_rule(self) -> None:
        """A missing deny rule of a project sandbox is reported."""
        self.project(box=None)
        ident = self.fake.add_sandbox("cabin1-t-1", "stopped")
        record = state.load_project("t-1", [])
        if record is None:
            self.fail("the project was not recorded")
        state.save_project({**record, "sandbox_id": ident})
        self.assertEqual(checks(self.one()["drift"]), {"own-deny-rule"})
        self.assertEqual(self.fake.rules()[-1]["scope"], "global")

    def test_missing_sandbox(self) -> None:
        """A sandbox that is gone is reported as missing."""
        self.project(box=None)
        report = self.one()
        self.assertEqual(report["sandbox"]["state"], "missing")
        self.assertEqual(checks(report["drift"]), {"sandbox-missing"})
        self.assertIsNone(report["network"])

    def test_other_sandbox_of_the_same_name(self) -> None:
        """A sandbox with another ID is not looked into."""
        self.project(box=None)
        self.fake.add_sandbox("cabin1-t-1", "running")
        report = self.one()
        self.assertFalse(report["sandbox"]["recorded"])
        self.assertEqual(checks(report["drift"]), {"sandbox-id"})
        self.assertEqual(self.check_read_only(), [])
        self.assertNotIn("inspect", self.words())

    def test_stale(self) -> None:
        """Another image or other settings make a sandbox stale."""
        self.project("t-1", image_digest="sha256:" + "1" * 64)
        self.project("t-2", disk_gib=10)
        self.project("t-3")
        found = [r["sandbox"]["stale"] for r in self.status()["projects"]]
        self.assertEqual(found, [True, True, False])

    def test_stuck_project(self) -> None:
        """A stuck sandbox is reported and not entered; others are fine (T-86)."""
        self.project("t-1", "running", stuck="2026-03-04T05:06:07Z")
        self.project("t-2")
        data = self.status()
        first, second = data["projects"]
        self.assertEqual(first["sandbox"]["stuck"], "2026-03-04T05:06:07Z")
        self.assertEqual(checks(first["drift"]), {"sandbox-stuck"})
        self.assertIn("sbx daemon restart", first["drift"][0]["message"])
        self.assertEqual((second["drift"], second["drift_checked"]), ([], True))
        self.assertEqual(self.check_read_only(), [])

    def test_sandboxes_without_a_record(self) -> None:
        """A cabin1 sandbox of no known project is listed and left alone."""
        self.fake.add_sandbox("cabin1-old", "running")
        self.fake.add_sandbox("foreign", "running")
        data = self.status()
        self.assertEqual(
            data["unrecorded_sandboxes"],
            [{"name": "cabin1-old", "state": "running"}],
        )
        self.assertEqual(self.check_read_only(), [])

    def test_one_broken_sandbox(self) -> None:
        """A sandbox that cannot be inspected does not hide the others."""
        self.config(sbx_retry_wait_s=0)
        self.project("t-1")
        self.project("t-2")
        self.fake.on("inspect", contains="cabin1-t-1", exit=1, stderr="error: load\n")
        data = self.status()
        first, second = data["projects"]
        self.assertFalse(first["drift_checked"])
        self.assertTrue(second["drift_checked"])
        self.assertEqual(data["live"], "ok")
        self.assertIn("cabin1-t-1", " ".join(data["warnings"]))


class TroubleTest(StatusCase):
    """It still answers when sbx or a state file is broken."""

    def records(self) -> None:
        """Two projects with something on record."""
        self.project("t-1", last_install="2026-01-02T03:04:05Z")
        self.project("t-2", stuck="2026-03-04T05:06:07Z")

    def check_unknown(self, data: dict[str, Any]) -> None:
        """The host records are shown and the live state is unknown."""
        self.assertEqual(data["live"], contract.LIVE_UNKNOWN)
        first, second = data["projects"]
        self.assertEqual(first["sandbox"]["state"], contract.LIVE_UNKNOWN)
        self.assertEqual(first["last_install"], "2026-01-02T03:04:05Z")
        self.assertEqual(second["sandbox"]["stuck"], "2026-03-04T05:06:07Z")
        self.assertFalse(first["drift_checked"])
        self.assertFalse(data["drift_checked"])
        self.assertIsNone(data["disk"])
        self.assertEqual(data["daemon"], {"status": None, "log": None})
        self.assertIsNone(first["network"])
        self.assertTrue(data["warnings"])

    def test_daemon_down(self) -> None:
        """A failing sbx is asked no further (T-50)."""
        self.config(sbx_retry_wait_s=0)
        self.records()
        self.fake.on("*", exit=1, stderr="error: cannot connect to sandboxd\n")
        self.check_unknown(self.status())
        self.assertEqual(set(self.words()), {"ls"})

    def test_daemon_hangs(self) -> None:
        """A hanging sbx gives an answer within the limit of one call (T-50)."""
        self.config(**common.SHORT_LIMITS)
        self.records()
        self.fake.on("*", hang=True)
        self.check_unknown(self.real())
        self.assertEqual(set(self.words()), {"ls"})

    def test_daemon_stops_answering_later(self) -> None:
        """After two failed calls no more are made."""
        self.config(**common.SHORT_LIMITS)
        for number in range(1, 5):
            self.project(f"t-{number}")
        for word in ("inspect", "policy", "settings", "df", "daemon"):
            self.fake.on(word, exit=1, stderr="error: cannot connect\n")
        data = self.status()
        self.assertEqual(len(data["projects"]), 4)
        calls = [word for word in self.words() if word != "ls"]
        self.assertEqual(len(calls), 6)  # two calls of three attempts

    def test_sbx_not_installed(self) -> None:
        """Without sbx the records are still shown."""
        self.records()
        self.check_unknown(self.real(no_sbx=True))

    def test_signed_out(self) -> None:
        """An expired sign-in is named; records stay readable."""
        self.records()
        self.fake.on("ls", exit=1, stderr="error: not signed in\n  try: sbx login\n")
        data = self.status()
        self.check_unknown(data)
        self.assertIn("sbx login", " ".join(data["warnings"]))

    def test_damaged_config(self) -> None:
        """A damaged configuration is reported, renamed and not guessed."""
        self.project()
        contract.paths().config.write_bytes(b"{")
        data = self.real()
        self.assertEqual(data["live"], "ok")
        report = data["projects"][0]
        self.assertEqual(report["sandbox"]["state"], "stopped")
        self.assertIsNone(report["sandbox"]["stale"])
        self.assertFalse(report["drift_checked"])
        self.assertIn("damaged", " ".join(data["warnings"]))
        self.assertEqual(len(list(self.made.state.glob("config.json.damaged-*"))), 1)
        again = self.real()
        self.assertIn("damaged", " ".join(again["warnings"]))

    def test_wrong_config_value(self) -> None:
        """A configuration with an unknown limit is reported."""
        self.project()
        self.config(no_such_limit=1)
        data = self.status()
        self.assertEqual(data["live"], "ok")
        self.assertIn("no_such_limit", " ".join(data["warnings"]))

    def test_damaged_project_record(self) -> None:
        """A project with an unreadable record is listed with the problem."""
        self.project("t-1")
        self.project("t-2")
        contract.paths().project_record("t-1").write_bytes(b"{")
        data = self.status()
        first, second = data["projects"]
        self.assertIn("damaged", first["error"])
        self.assertFalse(first["sandbox"]["recorded"])
        self.assertIsNone(first["last_install"])
        self.assertIsNone(second["error"])
        self.assertIn("damaged", " ".join(data["warnings"]))
        self.assertIn("damaged", self.one()["error"])

    def test_record_of_a_newer_cabin1(self) -> None:
        """It is left unchanged and the others are shown."""
        self.project("t-1")
        self.project("t-2")
        path = contract.paths().project_record("t-1")
        path.write_text(json.dumps({"format": contract.FORMAT + 1}), "utf-8")
        before = path.read_bytes()
        first, second = self.status()["projects"]
        self.assertIn("newer", first["error"])
        self.assertIsNone(second["error"])
        self.assertEqual(path.read_bytes(), before)

    def test_changes_no_state_file(self) -> None:
        """With readable records, no state file is written or removed."""
        self.records()
        before = self.files()
        self.real()
        self.assertEqual(self.files(), before)

    def test_step_is_reached(self) -> None:
        """The declared step is reached, also with nothing to do."""
        self.real()
        self.assertEqual(self.made.steps_reached(), ["read"])


if __name__ == "__main__":
    unittest.main()
