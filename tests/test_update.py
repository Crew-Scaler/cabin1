"""Tests of ``cabin1 setup --update-sbx`` (unit D4, owner only; T-57).

The installed sbx is the replaced one, placed as cabin1 installs it, in a
version that is too old. The new release is a local archive with another copy of
it. Run with a cabin1 command line, this file is that process: the download,
``codesign`` and ``spctl`` are replaced. The backups are those of unit D3, on
the host of ``test_remove``.
"""

# The test process wraps ``setup._link`` to look at the moment before the link.
# pylint: disable=protected-access
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess  # nosec B404  # only the type of a result of a tool
import sys
import tarfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import test_remove
from kit import env
from test_remove import (
    FILES,
    NAME,
    PROJECT,
    SEED,
    HostCase,
    backups,
    calls,
    held_in,
    host_cli,
    ident,
    lines,
    made_backups,
    make_project,
    prepare_host,
    project_file,
    run,
    saved,
)

from cabin1 import contract, setup

PROGRAM = Path(__file__).resolve()
UPDATE = ("setup", "--update-sbx")
OLD, NEW = "0.56.0", "0.57.0"
ARCHIVE = "DockerSandboxes-darwin.tar.gz"
SUMS = "DockerSandboxes-darwin-arm64.build.json"
FOREIGN = "other-1"
OTHER = "t-2"  # a project made while an update goes on


def cli(argv: list[str]) -> int:
    """Run one cabin1 command with a local release.

    A file ``old-is-supported`` lowers the minimum version to the old one, so
    that cabin1 works while there is an update. A file ``create-at-link`` makes
    the update try ``create`` when it is about to link the new sbx, and keeps
    the answer there.
    """
    prepare_host()
    root = contract.state_root().parent
    real, real_link, real_policy = setup.run_tool, setup._link, contract.load_policy
    real_local = test_remove.local_run

    def local_run(box: Path, name: str, *rest: Any, **options: Any) -> Any:
        if name == contract.sandbox_name(OTHER):
            name = NAME  # the test host runs scripts under one name only
        return real_local(box, name, *rest, **options)

    def load_policy() -> dict[str, Any]:
        policy = real_policy()
        if (root / "old-is-supported").exists():
            policy["sbx"]["minimum_version"] = OLD
        return policy

    def link(target: Path, path: Path) -> None:
        asked = root / "create-at-link"
        if asked.exists() and path.name == "sbx":
            command = [sys.executable, str(PROGRAM), "create", "--project", OTHER]
            done = subprocess.run(  # nosec B603  # cabin1 under test
                [*command, "--wait", "0"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            asked.write_text(done.stdout, "utf-8")
        real_link(target, path)

    def fetch(url: str, target: Path) -> None:
        with open(root / "fetch.log", "a", encoding="utf-8") as log:
            log.write(url + "\n")
        shutil.copyfile(root / "releases" / url.rsplit("/", 1)[-1], target)

    def run_tool(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).name not in ("codesign", "spctl"):
            return real(command)
        text = "accepted\nsource=Notarized Developer ID\n"
        return subprocess.CompletedProcess(list(command), 0, "", text)

    setattr(setup, "fetch", fetch)
    setattr(setup, "run_tool", run_tool)
    setattr(setup, "_link", link)
    setattr(contract, "load_policy", load_policy)
    setattr(test_remove, "local_run", local_run)
    return contract.main(argv)


def _script(made: env.Env, version: str) -> bytes:
    """Return the replaced sbx that reports this version."""
    text = (made.root / "sbx.template").read_text("utf-8")
    answer = (
        'if sys.argv[1:2] == ["version"]:\n'
        f'    print("sbx version v{version} abc (build 1)")\n'
        "    sys.exit(0)\n"
    )
    return text.replace("from kit.fakesbx", answer + "from kit.fakesbx").encode()


def app(made: env.Env, version: str) -> Path:
    """Where the program of an installed version is."""
    return made.root / "share/cabin1/sbx" / version / "Sbx.app/Contents/MacOS/sbx"


def install(made: env.Env, version: str = OLD) -> None:
    """Place sbx as cabin1 installs it, and offer the new release."""
    shutil.copyfile(made.fake.program, made.root / "sbx.template")
    target = app(made, version)
    target.parent.mkdir(parents=True)
    target.write_bytes(_script(made, version))
    target.chmod(0o755)
    releases = made.root / "releases"
    releases.mkdir()
    data = io.BytesIO()
    content = _script(made, NEW)
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        info = tarfile.TarInfo("Sbx.app/Contents/MacOS/sbx")
        info.size, info.mode = len(content), 0o755
        tar.addfile(info, io.BytesIO(content))
    (releases / ARCHIVE).write_bytes(data.getvalue())
    digest = hashlib.sha256(data.getvalue()).hexdigest()
    build = {
        "schema_version": 1,
        "os": "darwin",
        "arch": "arm64",
        "version": f"v{NEW}",
        "artifacts": [{"name": ARCHIVE, "sha256": digest}],
    }
    (releases / SUMS).write_text(json.dumps(build), "utf-8")
    made.fake.program.unlink()
    made.fake.program.symlink_to(target)


class UpdateCase(HostCase):
    """A host with an old sbx that cabin1 installed, and one project."""

    program = PROGRAM

    def setUp(self) -> None:
        super().setUp()
        make_project(self.made)
        install(self.made)

    def linked(self) -> Path:
        """Return what the sbx link points to."""
        return Path(os.readlink(self.made.root / "bin/sbx"))

    def not_replaced(self) -> None:
        """The old sbx is still the one, and nothing new is unpacked."""
        self.assertEqual(self.linked(), app(self.made, OLD))
        store = self.made.root / "share/cabin1/sbx"
        self.assertEqual([p.name for p in store.iterdir()], [OLD])

    def meanwhile(
        self, step: str, change: Callable[[], object], code: int
    ) -> dict[str, Any]:
        """Update, make a change while it waits at ``step``; return the result."""
        self.made.owner_present = True
        running = self.made.start(*UPDATE, pause_at=step)
        running.wait_until_paused()
        change()
        running.release()
        result = running.finish(timeout=120)
        self.assertEqual(result.code, code, result.stdout)
        return result.data


class UpdateTest(UpdateCase):
    """Design section 3, "Updating sbx"."""

    def test_agent(self) -> None:
        """T-57: ``setup`` gives 3; the owner command gives 9."""
        data = self.cli("setup", code=3)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        data = self.cli(*UPDATE, code=9)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.not_replaced()
        self.assertEqual(made_backups(self.made), [])

    def test_update(self) -> None:
        """T-57: backups first, the other sandbox listed, then the new sbx."""
        self.fake.add_sandbox(FOREIGN, "stopped")
        before = self.fake.sandboxes()[FOREIGN]
        sandbox_id = ident(self.made)
        data = self.owner(*UPDATE)
        self.assertEqual(
            (data["updated"], data["from"], data["to"]), (True, OLD, NEW), data
        )
        self.assertEqual(data["outside"], [FOREIGN])
        self.assertIn(FOREIGN, lines(self.made, "presence.log")[0])
        (made,) = backups(self.made)
        self.assertEqual(data["backups"], {PROJECT: made["id"]})
        self.assertEqual(made["origin"], "automatic")
        self.assertEqual(held_in(self.made, made["id"]), FILES)
        self.assertIn(f"check {made['id']}", lines(self.made, "backup.log"))
        self.assertEqual(self.linked(), app(self.made, NEW))
        record = json.loads((self.made.state / "install.json").read_text("utf-8"))
        self.assertEqual(record["sbx"]["version"], NEW)
        self.assertEqual(self.fake.sandboxes()[FOREIGN], before)
        self.assertEqual(data["checked_project"], PROJECT)
        self.assertEqual(self.fake.sandboxes()[NAME]["id"], sandbox_id)
        self.assertEqual(self.fake.sandboxes()[NAME]["status"], "stopped")
        self.assertEqual(calls(self.made, "rm"), [])
        audit = (self.made.state / "audit.jsonl").read_text("utf-8").splitlines()
        self.assertEqual(json.loads(audit[-1])["command"], "setup --update-sbx")

    def test_unchanged_backup_is_used(self) -> None:
        """The old sbx can compare the files with a backup: none is made."""
        made = self.make_env(owner=True)
        make_project(made)
        item = saved(made)
        install(made)
        data = run(made, *UPDATE)
        self.assertEqual(data["backups"], {PROJECT: item})
        self.assertEqual([found["id"] for found in backups(made)], [item])

    def test_running_sandbox(self) -> None:
        """Nothing happens while any sandbox runs."""
        self.fake.add_sandbox(FOREIGN, "running")
        data = self.owner(*UPDATE, code=5)
        self.assertIn(FOREIGN, data["message"])
        self.assertEqual(data["changed"], "no")
        self.not_replaced()
        self.assertEqual(made_backups(self.made), [])

    def test_project_cannot_be_backed_up(self) -> None:
        """No update without a verified backup of every project."""
        (self.made.root / "backup-fails").touch()
        self.owner(*UPDATE, code=6)
        self.not_replaced()

    def test_blocked_project(self) -> None:
        """A blocked sandbox is not started for a backup."""
        self.fake.set_sandbox(NAME, mcp_servers=["sample"])
        before = calls(self.made, "exec")
        data = self.owner(*UPDATE, code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.not_replaced()
        self.assertEqual(calls(self.made, "exec"), before)

    def test_unrecorded_project_sandbox(self) -> None:
        """It cannot be backed up as a project, so the owner removes it."""
        found = json.loads(project_file(self.made).read_text("utf-8"))
        found["sandbox_id"] = None
        project_file(self.made).write_text(json.dumps(found), "utf-8")
        self.owner(*UPDATE, code=8)
        self.not_replaced()

    def test_damaged_download(self) -> None:
        """A wrong checksum installs nothing."""
        with open(self.made.root / "releases" / ARCHIVE, "ab") as handle:
            handle.write(b"x")
        self.owner(*UPDATE, code=8)
        self.not_replaced()

    def test_sbx_of_another_installer(self) -> None:
        """cabin1 updates only an sbx that it installed."""
        link = self.made.root / "bin/sbx"
        other = self.made.root / "elsewhere"
        other.write_bytes(app(self.made, OLD).read_bytes())
        other.chmod(0o755)
        link.unlink()
        link.symlink_to(other)
        data = self.owner(*UPDATE, code=3)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(self.linked(), other)
        self.assertEqual(lines(self.made, "fetch.log"), [])

    def test_current_version(self) -> None:
        """Nothing to do, and never a downgrade."""
        self.owner(*UPDATE)
        fetched = lines(self.made, "fetch.log")
        data = self.owner(*UPDATE)
        self.assertEqual((data["updated"], data["changed"]), (False, "no"))
        app(self.made, NEW).write_bytes(_script(self.made, "0.58.0"))
        data = self.owner(*UPDATE)
        self.assertEqual((data["updated"], data["changed"]), (False, "no"))
        self.assertEqual(lines(self.made, "fetch.log"), fetched)

    def test_folder_left_before_the_link(self) -> None:
        """A new version that was never linked is made again, leaving nothing."""
        store = self.made.root / "share/cabin1/sbx"
        (store / NEW).mkdir()
        (store / NEW / "partial").write_text("x", "utf-8")
        self.owner(*UPDATE)
        self.assertEqual(sorted(p.name for p in store.iterdir()), [OLD, NEW])
        self.assertFalse((store / NEW / "partial").exists())

    def test_project_created_during_download(self) -> None:
        """Design 3: a project without a backup stops the update."""
        (self.made.root / "old-is-supported").touch()

        def create() -> None:
            made = self.made.run("create", "--project", OTHER)
            self.assertEqual(made.code, 0, made.stdout)

        data = self.meanwhile("replace", create, code=5)
        self.assertEqual((data["changed"], data["next"]), ("yes", "ask_owner"))
        self.assertIn(OTHER, data["message"])
        self.not_replaced()
        data = self.owner(*UPDATE)
        self.assertEqual(sorted(data["backups"]), [PROJECT, OTHER])
        self.assertEqual(self.linked(), app(self.made, NEW))

    def test_newer_version_installed_before(self) -> None:
        """Design 3: never a downgrade, whatever the link runs now."""
        for place in ("store", "record"):
            with self.subTest(place=place):
                made = self.make_env(owner=True)
                make_project(made)
                install(made)
                if place == "store":
                    (made.root / "share/cabin1/sbx/0.58.0").mkdir()
                else:
                    found = {"format": 1, "sbx": {"version": "0.58.0", "sha256": None}}
                    path = made.state / "install.json"
                    path.write_text(json.dumps(found), "utf-8")
                data = run(made, *UPDATE, code=3)
                self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
                self.assertIn("never installs an older", data["message"])
                self.assertEqual(
                    Path(os.readlink(made.root / "bin/sbx")), app(made, OLD)
                )
                self.assertEqual(lines(made, "fetch.log"), [])

    def test_doctor_after_the_update(self) -> None:
        """Design 3: what ``doctor`` blocks is reported; no project is started."""
        before: list[list[str]] = []

        def turn_forwarding_on() -> None:
            self.fake.set_setting("ssh.agentForwardingEnabled", "true")
            before.extend(calls(self.made, "exec"))

        data = self.meanwhile("verify", turn_forwarding_on, code=8)
        self.assertEqual((data["changed"], data["next"]), ("yes", "ask_owner"))
        self.assertIn("sbx was updated, but doctor reports", data["message"])
        self.assertTrue(data["findings"])
        self.assertEqual(calls(self.made, "exec"), before)
        self.assertEqual(self.linked(), app(self.made, NEW))

    def test_sandbox_started_during_download(self) -> None:
        """Design 3: sbx is not replaced while a sandbox runs."""
        self.fake.add_sandbox(FOREIGN, "stopped")

        def start() -> None:
            self.fake.set_sandbox(FOREIGN, status="running")
            self.made.clock.advance(3600)  # no time is left to wait for it

        data = self.meanwhile("replace", start, code=5)
        self.assertIn("while a sandbox runs", data["message"])
        self.not_replaced()

    def test_no_sandbox_starts_during_the_replacement(self) -> None:
        """Design 3: no sandbox is started while sbx is replaced."""
        (self.made.root / "old-is-supported").touch()
        (self.made.root / "create-at-link").touch()
        self.owner(*UPDATE)
        answer = (self.made.root / "create-at-link").read_text("utf-8")
        self.assertEqual(json.loads(answer)["exit_code"], 5, answer)
        self.assertNotIn(contract.sandbox_name(OTHER), self.fake.sandboxes())

    def test_sandbox_appears_during_download(self) -> None:
        """Design 3: the owner did not confirm a sandbox that appeared since."""
        data = self.meanwhile(
            "replace", lambda: self.fake.add_sandbox(FOREIGN, "stopped"), code=5
        )
        self.assertIn(f"not confirmed: {FOREIGN}", data["message"])
        self.not_replaced()

    def test_interrupted(self) -> None:
        """The owner runs it again after a stop at any step."""
        for step in ("check", "backup", "replace", "verify"):
            with self.subTest(step=step):
                made = self.make_env(owner=True)
                make_project(made)
                install(made)
                made.run(*UPDATE, stop_at=step)
                made.settle()
                self.assertTrue(made.killed.exists(), f"{step} was not reached")
                result = made.run(*UPDATE)
                self.assertEqual(result.code, 0, result.stdout)
                self.assertEqual(
                    Path(os.readlink(made.root / "bin/sbx")), app(made, NEW)
                )
                store = made.root / "share/cabin1/sbx"
                left = [p.name for p in store.glob(".staging-*")]
                self.assertEqual(left, [], "left over")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("create", "setup"):
        sys.exit(cli(sys.argv[1:]))
    if len(sys.argv) > 1 and sys.argv[1] == SEED:
        sys.exit(host_cli(sys.argv[1:]))
    unittest.main()
