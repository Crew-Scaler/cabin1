"""Tests of ``cabin1 create`` and the package manager defaults (unit C6).

``prepare`` and ``stop_sandbox`` (unit C9) are replaced by small fakes. Run by
the test kit, this file is also cabin1 with those fakes, so that ``create`` can
be killed at a step and run beside another one. The common tests run ``create``
with the real modules.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from kit import common, env, fakesbx, jsoncheck, processes

from cabin1 import contract, create, defaults, locks, operations, recovery, sbx, state

PROGRAM = Path(__file__).resolve()
PROJECT = "t-1"
NAME = "cabin1-t-1"
INSTALL = "cabin1-t-1.install-ab12"
TEST = "cabin1-t-1.test-ab12"
ARGV = ("create", "--project", PROJECT)
STEPS = ("record", "create", "record-id", "verify")
RECOVERY_STEPS = ("recover", "recreate")
# An image that images.lock no longer pins, or never did.
OTHER_DIGEST = "sha256:" + "0" * 64
HUGE = 10**9
# In the state folder: the data files of a release that a test changed.
RELEASE = "release-share"
# The rows of the table in design section 8.
NPM = {
    f"npm_config_{name}": value
    for name, value in (
        ("ignore_scripts", "true"),
        ("audit", "false"),
        ("min_release_age", "3"),
    )
}
UV = {"UV_PYTHON_DOWNLOADS": "never"}
PIP = {"PIP_ONLY_BINARY": ":all:", "PIP_UPLOADED_PRIOR_TO": "P3D"}
PROJECT_ENV = {**NPM, **UV, **PIP}
INSTALL_ENV = {**NPM, **UV, "UV_NO_BUILD": "1", **PIP}
# The command of another unit that uses ensure_project.
SEED = contract.Command(
    name="seed",
    handler=contract.Stub("D2"),
    lock=contract.Lock.EXCLUSIVE,
    steps=("seed",),
    options=(),
    example=(),
)


def stop_sandbox(ctx: contract.Context, name: str) -> bool:
    """Stand in for C9."""
    del ctx  # the parameters are those of C9
    return sbx.Sbx(state.load_limits()).stop(name)


def prepare(ctx: contract.Context, project: str, wait_s: float) -> list[str]:
    """Stand in for C9."""
    del ctx, project, wait_s
    return []


class CreateCase(unittest.TestCase):
    """One isolated host that runs this file as cabin1."""

    def setUp(self) -> None:
        self.made = self.make_env()
        self.fake = self.made.fake

    def make_env(self) -> env.Env:
        """Return a fresh host that is removed after the test."""
        made = env.Env(program=PROGRAM)
        self.addCleanup(made.close)
        return made

    def configure(self, **limits: int) -> None:
        """Write the owner configuration."""
        config = {"format": 1, "limits": limits}
        (self.made.state / "config.json").write_text(json.dumps(config), "utf-8")

    def create(
        self, *extra: str, code: int = 0, project: str = PROJECT, stop_at: str = ""
    ) -> dict[str, Any]:
        """Run ``create``, check its exit code and return the JSON object."""
        result = self.made.run("create", "--project", project, *extra, stop_at=stop_at)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, data)
        return data

    def killed(self, step: str) -> None:
        """Run ``create`` until ``kill -9`` at the step."""
        self.made.clear_trace()
        self.made.run(*ARGV, stop_at=step)
        self.assertTrue(self.made.killed.exists(), f"{step} was not reached")

    def pinned(self) -> str:
        """Return the image digest of the shipped release."""
        return contract.image_pin().digest

    def record_path(self, project: str = PROJECT) -> Path:
        """Where the project record is."""
        return self.made.state / "projects" / project / "project.json"

    def record(self, project: str = PROJECT) -> dict[str, Any]:
        """Read the project record."""
        found: dict[str, Any] = json.loads(self.record_path(project).read_text("utf-8"))
        return found

    def edit_record(self, **fields: Any) -> None:
        """Change the project record."""
        record = {**self.record(), **fields}
        self.record_path().write_text(json.dumps(record), "utf-8")

    def open_records(self) -> list[str]:
        """Return the commands of the unfinished operation records."""
        folder = self.made.state / "projects" / PROJECT / "operations"
        return [
            json.loads(path.read_text("utf-8"))["command"]
            for path in folder.glob("*.json")
        ]

    def calls(self, command: str) -> list[list[str]]:
        """Return the sbx calls of one command."""
        return [c["argv"] for c in self.fake.calls() if c["argv"][0] == command]

    def box(self, name: str = NAME) -> dict[str, Any]:
        """Return one sandbox of the replaced sbx."""
        return self.fake.sandboxes()[name]


class NewProjectTest(CreateCase):
    """A project that does not exist yet."""

    def test_hardened_sandbox(self) -> None:
        """No workspace, limits, skills and MCP off, own deny rule, pinned image."""
        data = self.create()
        ident = self.box()["id"]
        self.assertEqual(
            (data["project"], data["sandbox"], data["sandbox_id"]),
            (PROJECT, NAME, ident),
        )
        self.assertEqual((data["created"], data["stale"]), (True, False))
        self.assertEqual((data["changed"], data["warnings"]), ("yes", []))
        pin = contract.image_pin()
        (argv,) = self.calls("create")
        pairs = [f"{key}={value}" for key, value in PROJECT_ENV.items()]
        self.assertEqual(
            argv,
            ["create", "shell", "--name", NAME, "-t", pin.ref, "--pull", "missing"]
            + ["--deny-network", "**", "--cpus", "2", "--memory", "4g"]
            + ["--skills", "off", "--static-mcp", "none"]
            + [word for pair in pairs for word in ("--env", pair)]
            + ["--no-input"],
        )
        self.assertEqual(self.box()["env"], PROJECT_ENV)
        call = next(c for c in self.fake.calls() if c["argv"] == argv)
        self.assertEqual(call["env"]["DOCKER_SANDBOXES_ROOT_SIZE"], "20g")
        self.assertTrue(any(sbx.is_own_deny(r, NAME) for r in self.fake.rules()))
        self.assertEqual(self.box()["status"], "stopped")

    def test_record_and_audit(self) -> None:
        """The record holds the ID and the settings; no operation stays open."""
        self.create()
        record = self.record()
        self.assertEqual(record["sandbox_id"], self.box()["id"])
        self.assertEqual(record["image_digest"], contract.image_pin().digest)
        self.assertEqual(
            (record["sandbox"], record["cpus"], record["memory_gib"]), (NAME, 2, 4)
        )
        self.assertEqual((record["disk_gib"], record["seed"]), (20, None))
        self.assertEqual(self.open_records(), [])
        lines = (self.made.state / "audit.jsonl").read_text("utf-8").splitlines()
        entry = json.loads(lines[-1])
        self.assertEqual(
            (entry["command"], entry["project"], entry["changed"]),
            ("create", PROJECT, "yes"),
        )

    def test_blocked_host(self) -> None:
        """Exit code 8 before anything is made."""
        self.fake.add_rule(None, "example.com:443")
        data = self.create(code=8)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.assertEqual(self.calls("create"), [])
        self.assertFalse(self.record_path().exists())

    def test_low_disk(self) -> None:
        """Exit code 3 before anything is made (T-51)."""
        self.configure(min_free_disk_gib=HUGE)
        data = self.create(code=3)
        self.assertEqual(data["changed"], "no")
        self.assertIn("disk", data["message"])
        self.assertEqual(self.calls("create"), [])
        self.assertFalse(self.record_path().exists())

    def test_another_image_is_refused(self) -> None:
        """The digest that sbx reports must be that of images.lock (section 7)."""
        seen = json.loads((fakesbx.SAMPLES / "inspect-running.json").read_text("utf-8"))
        seen.update(name=NAME, image_digest=OTHER_DIGEST)
        self.fake.on("inspect", stdout=json.dumps(seen))
        data = self.create(code=8)
        self.assertEqual(data["findings"][0]["check"], "image")
        self.assertEqual(data["changed"], "yes")
        # It is recorded, so it is not an unknown sandbox, and it is kept.
        self.assertEqual(self.record()["sandbox_id"], self.box()["id"])
        self.assertEqual(self.open_records(), [])
        self.create(code=8)
        self.assertEqual((len(self.calls("create")), self.calls("rm")), (1, []))


class PlaceTest(CreateCase):
    """A new sandbox takes a running place (D-5)."""

    def fill(self, status: str = "running") -> None:
        """Add three sandboxes of the owner."""
        for name in ("other-1", "other-2", "other-3"):
            self.fake.add_sandbox(name, status)

    def test_no_place(self) -> None:
        """Exit code 5, and nothing is left behind."""
        self.fill()
        data = self.create("--wait", "0", code=5)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.calls("create"), [])
        self.assertEqual(self.open_records(), [])
        self.assertFalse(self.record_path().exists())

    def test_stopped_sandboxes_take_no_place(self) -> None:
        """Only running ones count."""
        self.fill("stopped")
        self.create("--wait", "0")

    def test_waits_for_a_place(self) -> None:
        """It goes on when a place becomes free."""
        self.fill()
        running = self.made.start(*ARGV, "--wait", "40")
        self.fake.wait_for_call("ls")
        self.fake.set_sandbox("other-1", status="stopped")
        result = running.finish()
        self.assertEqual(result.code, 0, result.stdout)


class ExistingTest(CreateCase):
    """``create`` of a project that has its sandbox."""

    def test_returns_the_sandbox(self) -> None:
        """Nothing changes."""
        first = self.create()
        second = self.create()
        self.assertEqual(second["sandbox_id"], first["sandbox_id"])
        self.assertEqual((second["created"], second["stale"]), (False, False))
        self.assertEqual((second["changed"], second["warnings"]), ("no", []))
        self.assertEqual(len(self.calls("create")), 1)

    def test_stale_settings(self) -> None:
        """Other limits than a new sandbox would get."""
        self.create()
        for limits in ({"cpus": 1}, {"memory_gib": 2}, {"disk_gib": 10}):
            with self.subTest(limits=limits):
                self.configure(**limits)
                data = self.create()
                self.assertTrue(data["stale"])
                self.assertIn("stale", data["warnings"][0])
        self.assertEqual((len(self.calls("create")), self.calls("rm")), (1, []))

    def test_stale_image(self) -> None:
        """Made from an earlier pin, and still the image that was recorded."""
        self.create()
        self.edit_record(image_digest=OTHER_DIGEST)
        self.fake.set_sandbox(NAME, image_digest=OTHER_DIGEST)
        data = self.create()
        self.assertTrue(data["stale"])
        self.assertIn("image", data["warnings"][0])
        self.assertEqual(self.calls("rm"), [])

    def test_listed_earlier_image(self) -> None:
        """An existing project keeps its listed image and is reported stale."""
        self.create()
        common.release_data(
            self.made.state / RELEASE, "sha256:" + "3" * 64, (self.pinned(),)
        )
        data = self.create()
        self.assertEqual((data["stale"], data["created"]), (True, False), data)
        self.assertIn("image", data["warnings"][0])
        self.assertEqual((len(self.calls("create")), self.calls("rm")), (1, []))

    def test_replaced_image_is_refused(self) -> None:
        """Not the image that was recorded: exit code 8, not stale."""
        self.create()
        self.fake.set_sandbox(NAME, image_digest=OTHER_DIGEST)
        self.create(code=8)

    def test_other_failed_check(self) -> None:
        """A sandbox that fails a blocked check is not returned."""
        self.create()
        self.fake.set_sandbox(NAME, mcp_servers=["sample"])
        self.edit_record(image_digest=OTHER_DIGEST)
        self.fake.set_sandbox(NAME, image_digest=OTHER_DIGEST)
        self.create(code=8)

    def test_removed_outside_cabin1(self) -> None:
        """Files may be lost: the owner restores it, create does not replace it."""
        self.create()
        self.fake.remove_sandbox(NAME)
        data = self.create(code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(len(self.calls("create")), 1)


class ClashTest(CreateCase):
    """A sandbox with the name that cabin1 did not record (T-63)."""

    def untouched(self, ident: str) -> None:
        """Neither adopted, stopped nor removed."""
        self.assertEqual((self.box()["id"], self.box()["status"]), (ident, "running"))
        self.assertEqual((self.calls("rm"), self.calls("stop")), ([], []))

    def test_made_by_hand(self) -> None:
        """Exit code 5 and the owner; nothing is recorded."""
        ident = self.fake.add_sandbox(NAME)
        data = self.create(code=5)
        self.assertEqual((data["next"], data["changed"]), ("ask_owner", "no"))
        self.assertFalse(self.record_path().exists())
        self.assertEqual(self.calls("create"), [])
        self.untouched(ident)

    def test_another_id_than_recorded(self) -> None:
        """The recorded sandbox was replaced."""
        self.create()
        self.fake.remove_sandbox(NAME)
        ident = self.fake.add_sandbox(NAME)
        stops = len(self.calls("stop"))
        data = self.create(code=5)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(self.box()["id"], ident)
        self.assertEqual(self.calls("rm"), [])
        self.assertGreaterEqual(len(self.calls("stop")), stops)


class InterruptionTest(CreateCase):
    """Stop ``create`` and repeat it (T-43, T-63)."""

    def test_declaration(self) -> None:
        """Steps, the one that cannot be repeated, and the recovery."""
        command = create.COMMANDS[0]
        self.assertEqual(command.steps, STEPS)
        self.assertEqual(command.recovery_steps, RECOVERY_STEPS)
        self.assertEqual(command.unrepeatable, ("record-id",))
        self.assertIsNotNone(command.recover)

    def test_every_step(self) -> None:
        """Repeating gives the result of an uninterrupted run."""
        processes.check_interruption(
            self.make_env,
            ARGV,
            STEPS,
            recovery_steps=RECOVERY_STEPS,
            unrepeatable=("record-id",),
        )

    def test_id_not_recorded(self) -> None:
        """Neither adopted nor removed, also by later runs."""
        self.killed("record-id")
        ident = self.box()["id"]
        self.assertIsNone(self.record()["sandbox_id"])
        for _ in range(2):
            data = self.create(code=8)  # the project name is blocked
            self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(self.box()["id"], ident)
        self.assertIsNone(self.record()["sandbox_id"])
        self.assertEqual((len(self.calls("create")), self.calls("rm")), (1, []))
        # The record is settled, so that rm (unit D4) can go on.
        self.assertEqual(self.open_records(), [])
        self.create(project="t-2")

    def test_incomplete_sandbox_is_made_again(self) -> None:
        """The ID was recorded, but the settings do not match."""
        self.killed("verify")
        first = self.box()["id"]
        self.fake.set_sandbox(NAME, cpus=4)
        data = self.create()
        self.assertEqual(len(self.calls("rm")), 1)
        self.assertNotEqual(data["sandbox_id"], first)
        self.assertEqual(data["sandbox_id"], self.box()["id"])
        self.assertEqual(self.box()["cpus"], 2)
        self.assertEqual(self.box()["env"], PROJECT_ENV)
        self.assertEqual(self.record()["sandbox_id"], self.box()["id"])
        self.assertEqual(self.open_records(), [])

    def test_stopped_while_making_it_again(self) -> None:
        """The recovery can be interrupted after the removal."""
        self.killed("verify")
        self.fake.set_sandbox(NAME, cpus=4)
        self.killed("recreate")
        self.assertEqual(self.fake.sandboxes(), {})
        self.assertEqual(self.open_records(), ["create"])
        data = self.create()
        self.assertEqual(data["sandbox_id"], self.box()["id"])
        self.assertEqual(self.open_records(), [])

    def test_sandbox_gone_after_recording(self) -> None:
        """It held no files, so it is made again."""
        self.killed("verify")
        self.fake.remove_sandbox(NAME)
        data = self.create()
        self.assertEqual(data["sandbox_id"], self.box()["id"])
        self.assertEqual(self.calls("rm"), [])

    def test_a_sandbox_being_made_gets_the_current_image(self) -> None:
        """A listed earlier image does not complete an interrupted create."""
        self.killed("verify")
        first = self.box()["id"]
        current = "sha256:" + "3" * 64
        common.release_data(self.made.state / RELEASE, current, (self.pinned(),))
        data = self.create()
        self.assertNotEqual(data["sandbox_id"], first)
        self.assertIs(data["stale"], False, data)
        self.assertEqual(self.box()["image_digest"], current)
        self.assertEqual(self.record()["image_digest"], current)
        self.assertEqual(len(self.calls("rm")), 1)

    def test_replaced_sandbox_is_not_removed(self) -> None:
        """Only the recorded ID may be removed."""
        self.killed("verify")
        self.fake.remove_sandbox(NAME)
        ident = self.fake.add_sandbox(NAME, cpus=4)
        self.create(code=5)
        self.assertEqual(self.box()["id"], ident)
        self.assertEqual(self.calls("rm"), [])

    def test_nothing_is_removed_on_a_blocked_host(self) -> None:
        """The record stays until the sandbox can be made again."""
        self.killed("verify")
        self.fake.set_sandbox(NAME, cpus=4)
        self.fake.add_rule(None, "example.com:443")
        self.create(code=8)
        self.assertEqual(self.calls("rm"), [])
        self.assertEqual(self.open_records(), ["create"])

    def test_beside_another_create(self) -> None:
        """A second ``create`` of the project waits, then exits with 5."""
        processes.check_excluded(self.made, ARGV, "record", (*ARGV, "--wait", "0"))
        self.assertEqual(len(self.calls("create")), 1)


class HostCase(CreateCase):
    """Call the functions of the module in this process."""

    def setUp(self) -> None:
        super().setUp()
        for patch in (
            mock.patch.object(contract, "state_root", lambda: self.made.state),
            mock.patch.dict(
                os.environ,
                {"PATH": f"{self.fake.program.parent}:{env.SYSTEM_PATH}"},
            ),
            mock.patch.object(recovery, "stop_sandbox", stop_sandbox),
            mock.patch.object(operations, "stop_sandbox", stop_sandbox),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.configure(sbx_retry_wait_s=0)
        self.ctx = contract.Context(SEED, {"project": PROJECT, "wait": None})

    def alone(self) -> Any:
        """Hold the project as the calling command does."""
        holder: contract.Active = {
            "id": contract.new_id(),
            "command": "seed",
            "deadline": None,
        }
        return locks.project_lock(PROJECT, contract.Lock.EXCLUSIVE, 1, holder)


class CreateSandboxTest(HostCase):
    """``create_sandbox``, also for install and test sandboxes."""

    def make(self, name: str, kind: contract.SandboxKind) -> str:
        """Call it for project t-1."""
        return create.create_sandbox(self.ctx, name, PROJECT, kind)

    def failing(self, name: str, kind: contract.SandboxKind) -> contract.Exit:
        """Expect an error without a create call and return its code."""
        with self.assertRaises(contract.CabinError) as caught:
            self.make(name, kind)
        self.assertEqual(self.calls("create"), [])
        return caught.exception.code

    def test_install_sandbox(self) -> None:
        """No deny rule, which would beat its allow rules."""
        ident = self.make(INSTALL, contract.SandboxKind.INSTALL)
        self.assertEqual(ident, self.box(INSTALL)["id"])
        self.assertEqual(self.box(INSTALL)["env"], INSTALL_ENV)
        self.assertNotIn("--deny-network", self.calls("create")[0])
        self.assertIs(self.ctx.changed, contract.Changed.YES)

    def test_test_sandbox(self) -> None:
        """It has its own deny rule."""
        ident = self.make(TEST, contract.SandboxKind.TEST)
        self.assertEqual(ident, self.box(TEST)["id"])
        self.assertIn("--deny-network", self.calls("create")[0])
        self.assertNotIn("--env", self.calls("create")[0])

    def test_name_must_fit_the_kind(self) -> None:
        """A project sandbox cannot be made as a helper, or the reverse."""
        for name, kind in (
            (NAME, contract.SandboxKind.INSTALL),
            (INSTALL, contract.SandboxKind.PROJECT),
            (INSTALL, contract.SandboxKind.TEST),
            ("cabin1-t-2.install-ab12", contract.SandboxKind.INSTALL),
        ):
            with self.subTest(name=name, kind=kind):
                with self.assertRaises(ValueError):
                    self.make(name, kind)
        self.assertEqual(self.fake.calls(), [])

    def test_taken_name(self) -> None:
        """An existing sandbox is never taken over."""
        self.fake.add_sandbox(NAME)
        code = self.failing(NAME, contract.SandboxKind.PROJECT)
        self.assertEqual(code, contract.Exit.CONFLICT)

    def test_low_disk(self) -> None:
        """Also for the helpers of other commands."""
        self.configure(min_free_disk_gib=HUGE)
        code = self.failing(INSTALL, contract.SandboxKind.INSTALL)
        self.assertEqual(code, contract.Exit.PREREQUISITE)

    def test_helper_for_an_earlier_image(self) -> None:
        """A helper has the project's recorded image, as long as it is listed."""
        with self.alone():
            create.ensure_project(self.ctx, PROJECT)
        self.edit_record(image_digest=OTHER_DIGEST)
        release = self.made.root / "release"
        common.release_data(release, earlier=(OTHER_DIGEST,))
        with mock.patch.object(contract, "share_dir", lambda: release):
            pin = contract.image_pin()
            self.make(INSTALL, contract.SandboxKind.INSTALL)
        argv = self.calls("create")[-1]
        self.assertEqual(argv[argv.index("-t") + 1], f"{pin.reference}@{OTHER_DIGEST}")
        self.assertEqual(self.box(INSTALL)["image_digest"], OTHER_DIGEST)

    def test_helper_for_a_withdrawn_image(self) -> None:
        """An image that images.lock does not list is refused."""
        with self.alone():
            create.ensure_project(self.ctx, PROJECT)
        self.edit_record(image_digest=OTHER_DIGEST)
        made = len(self.calls("create"))
        with self.assertRaises(contract.CabinError) as caught:
            self.make(INSTALL, contract.SandboxKind.INSTALL)
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        self.assertEqual(len(self.calls("create")), made)


class EnsureProjectTest(HostCase):
    """``ensure_project``, called by a command that holds the project."""

    def test_creates_once(self) -> None:
        """The second call returns the same record."""
        with self.alone():
            first = create.ensure_project(self.ctx, PROJECT)
            second = create.ensure_project(self.ctx, PROJECT)
        self.assertEqual(first, second)
        self.assertEqual(first["sandbox_id"], self.box()["id"])
        self.assertEqual(len(self.calls("create")), 1)
        self.assertIs(self.ctx.changed, contract.Changed.YES)
        self.assertEqual(self.open_records(), [])

    def test_interrupted_inside_another_command(self) -> None:
        """The record is one of ``create``, so that its recovery settles it."""
        self.fake.on("create", exit=1)
        with self.alone(), self.assertRaises(contract.CabinError) as caught:
            create.ensure_project(self.ctx, PROJECT)
        self.assertEqual(caught.exception.code, contract.Exit.TEMPORARY)
        self.assertEqual(self.open_records(), ["create"])
        self.assertIsNot(self.ctx.changed, contract.Changed.NO)

    def test_unknown_sandbox(self) -> None:
        """Never adopted."""
        self.fake.add_sandbox(NAME)
        with self.alone(), self.assertRaises(contract.CabinError) as caught:
            create.ensure_project(self.ctx, PROJECT)
        self.assertEqual(caught.exception.code, contract.Exit.CONFLICT)
        self.assertEqual(self.calls("create"), [])


class BlockedProjectTest(HostCase):
    """An unrecorded sandbox blocks its project name (design section 11)."""

    def checks(self, project: str) -> list[str]:
        """Return the failed checks that block a project, as other commands see."""
        try:
            defaults.require_ready(self.ctx, project)
        except contract.CabinError as error:
            self.assertEqual(error.code, contract.Exit.REFUSED)
            return [f["check"] for f in error.data["findings"]]
        return []

    def test_id_not_recorded(self) -> None:
        """Blocked until the owner decides; other projects go on."""
        self.killed("record-id")
        operations.settle(self.ctx, PROJECT, 1)
        self.assertEqual(self.checks(PROJECT), ["sandbox-unrecorded"])
        self.assertEqual(self.checks("t-2"), [])
        self.assertEqual(self.calls("rm"), [])

    def test_made_by_hand(self) -> None:
        """Reported without any record."""
        self.fake.add_sandbox(NAME)
        self.assertEqual(self.checks(PROJECT), ["sandbox-unrecorded"])

    def test_live_create_is_not_reported(self) -> None:
        """The ID is about to be recorded."""
        running = self.made.start(*ARGV, pause_at="record-id")
        running.wait_until_paused()
        self.assertEqual(self.checks(PROJECT), [])
        running.release()
        self.assertEqual(running.finish().code, 0)
        self.assertEqual(self.checks(PROJECT), [])


class PackageEnvironmentTest(unittest.TestCase):
    """The defaults of design section 8."""

    def test_project(self) -> None:
        """``UV_NO_BUILD`` would block local packages; no uv cutoff date."""
        found = create.package_environment(contract.SandboxKind.PROJECT)
        self.assertEqual(found, PROJECT_ENV)

    def test_install(self) -> None:
        """An install sandbox does not build either."""
        found = create.package_environment(contract.SandboxKind.INSTALL)
        self.assertEqual(found, INSTALL_ENV)

    def test_test_sandbox(self) -> None:
        """The design sets defaults in install and project sandboxes only."""
        self.assertEqual(create.package_environment(contract.SandboxKind.TEST), {})


if __name__ == "__main__":
    recovery.stop_sandbox = stop_sandbox
    operations.stop_sandbox = stop_sandbox
    recovery.prepare = prepare
    changed_release = contract.state_root() / RELEASE
    if changed_release.is_dir():
        contract.share_dir = lambda: changed_release
    sys.exit(contract.main(sys.argv[1:]))
