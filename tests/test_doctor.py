"""Tests of ``cabin1 doctor`` (C5, design sections 3, 6 and 7).

The command runs as a real process against the replaced sbx. Only what a test
host cannot show, such as another platform, is replaced in this process.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess  # nosec B404  # only its result type
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from kit import common, env, jsoncheck, snapshot

from cabin1 import contract, defaults, doctor, githubapp, locks, setup
from cabin1 import state as records

NAME = "cabin1-t-1"
INSTALL = "cabin1-t-1.install-ab12"
TOOLS = {
    "python3": "Python 3.14.0\n",
    "uv": "uv 0.14.0 (abc 2026-01-01)\n",
    "pip": "pip 25.0 from /usr/lib/python3 (python 3.14)\n",
    "node": "v24.1.0\n",
    "npm": "11.6.2\n",
    "git": "git version 2.47.0\n",
    "timeout": "timeout (GNU coreutils) 9.5\n",
    "setsid": "setsid from util-linux 2.41\n",
}
# Words of sbx calls that change something.
CHANGING = ("create", "stop", "rm", "init", "set", "deny", "allow")


def checks(data: dict[str, Any], effect: str | None = None) -> set[str]:
    """Return the names of the findings, of one effect or of all."""
    return {f["check"] for f in data["findings"] if effect in (None, f["effect"])}


class DoctorCase(unittest.TestCase):
    """One isolated host."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)
        self.fake = self.made.fake

    def doctor(self, code: int = 0, **options: Any) -> dict[str, Any]:
        """Run doctor and check exit code and JSON."""
        result = self.made.run("doctor", "--json", **options)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, data)
        return data

    def configure(self, **limits: int) -> None:
        """Write the owner configuration."""
        config = {"format": 1, "limits": limits}
        (self.made.state / "config.json").write_text(json.dumps(config), "utf-8")

    def add_project(self, status: str = "running", **fields: Any) -> None:
        """Add the hardened sandbox of project t-1 and its record."""
        ident = self.fake.add_sandbox(NAME, status, **fields)
        self.fake.add_rule(NAME, "**", "deny")
        record = common.project_record("t-1", ident, created_at="2026-12-30T00:00:00Z")
        folder = self.made.state / "projects" / "t-1"
        folder.mkdir(parents=True)
        (folder / "project.json").write_text(json.dumps(record), "utf-8")

    def edit_rules(self, **fields: Any) -> None:
        """Change the last rule of the replaced sbx."""
        path = self.fake.data / "state.json"
        state = json.loads(path.read_text("utf-8"))
        state["rules"][-1].update(fields)
        path.write_text(json.dumps(state), "utf-8")

    def set_up(self) -> None:
        """Prepare the host with ``setup``."""
        result = self.made.run("setup", "--json")
        self.assertEqual(result.code, 0, result.stdout)

    def installed(self) -> Path:
        """Return the folder of the installed release."""
        found = list((self.made.root / "share/cabin1/releases").iterdir())
        self.assertEqual(len(found), 1, found)
        return found[0]


class PreparedHostTest(DoctorCase):
    """A prepared host and what is only reported."""

    def test_prepared_host_is_ok(self) -> None:
        """T-01: ``ok: true`` after setup, with one JSON object."""
        self.set_up()
        data = self.doctor()
        self.assertTrue(data["ok"])
        self.assertEqual(data["changed"], "no")
        self.assertEqual(checks(data, "blocked"), set())
        self.assertNotIn("release-not-installed", checks(data))

    def test_without_an_installed_release_it_warns(self) -> None:
        """Not being installed is not a failed check."""
        data = self.doctor()
        self.assertIn("release-not-installed", checks(data, "warning"))
        self.assertTrue(data["warnings"])

    def test_it_changes_nothing(self) -> None:
        """No settings, rules or sandboxes are changed."""
        self.add_project()
        before = snapshot.Snapshot.take(self.fake)
        self.doctor()
        before.assert_same(snapshot.Snapshot.take(self.fake))
        for call in self.fake.calls():
            self.assertNotIn(call["argv"][0], CHANGING)
            if call["argv"][0] in ("policy", "settings"):
                self.assertNotIn(call["argv"][1], CHANGING)

    def test_skills_passthrough_is_unchecked(self) -> None:
        """``sbx inspect`` shows no skills setting, and doctor says so."""
        data = self.doctor()
        names = {item["check"] for item in data["unchecked"]}
        self.assertIn("skills-passthrough", names)
        self.assertIn("image-tools", names)

    def test_newer_sbx_is_a_warning(self) -> None:
        """A version newer than the tested one is reported only."""
        self.fake.on("version", stdout="sbx version v0.58.1 abc (build 1)\n")
        data = self.doctor()
        self.assertIn("sbx-newer", checks(data, "warning"))

    def test_sandbox_outside_cabin1_is_a_warning(self) -> None:
        """Foreign sandboxes are reported and left alone."""
        self.fake.add_sandbox("other-work")
        data = self.doctor()
        self.assertIn("foreign-sandbox", checks(data, "warning"))
        self.assertTrue(any("other-work" in w for w in data["warnings"]))
        self.assertEqual(self.fake.sandboxes()["other-work"]["status"], "running")

    def test_sandbox_without_a_record_blocks_its_project(self) -> None:
        """T-63: a cabin1 name that was never recorded is reported, not adopted."""
        self.fake.add_sandbox(NAME)
        data = self.doctor(8)
        found = [f for f in data["findings"] if f["effect"] == "blocked"]
        self.assertEqual({(f["sandbox"], f["project"]) for f in found}, {(NAME, "t-1")})
        self.assertFalse((self.made.state / "projects/t-1/project.json").exists())
        self.assertIn(NAME, self.fake.sandboxes())

    def test_image_not_cached_is_a_warning(self) -> None:
        """The first create pulls it."""
        header = "REPOSITORY  TAG  DIGEST  IMAGE ID  FLAVOR  CREATED\n"
        self.fake.on("template", "ls", stdout=header)
        data = self.doctor()
        self.assertIn("image-not-cached", checks(data, "warning"))
        self.assertFalse(data["image"]["cached"])

    def test_interrupted_operation_is_only_reported(self) -> None:
        """Doctor reports an open record and keeps it."""
        self.add_project()
        folder = self.made.state / "projects/t-1/operations"
        folder.mkdir()
        record = {
            "format": 1,
            "id": "20261230000000-0000abcd",
            "command": "install",
            "project": "t-1",
            "sandbox": NAME,
            "sandbox_id": None,
            "step": "copy",
            "started_at": "2026-12-30T00:00:00Z",
            "data": {},
        }
        path = folder / "20261230000000-0000abcd.json"
        path.write_text(json.dumps(record), "utf-8")
        data = self.doctor()
        self.assertIn("interrupted-operation", checks(data, "warning"))
        self.assertEqual(data["operations"][0]["command"], "install")
        self.assertFalse(data["operations"][0]["live"])
        self.assertTrue(path.exists())

    def test_leftover_install_sandbox(self) -> None:
        """An install sandbox that no running work names is repaired later."""
        self.fake.add_sandbox(INSTALL)
        with mock.patch.object(contract, "state_root", lambda: self.made.state):
            records.write_record(
                defaults.kept_file(INSTALL), {"format": contract.FORMAT}
            )
        data = self.doctor()
        self.assertIn("leftover-install", checks(data, "repaired"))

    def test_unrecorded_install_sandbox_is_left_alone(self) -> None:
        """An install sandbox in no record is only reported (design 9)."""
        self.add_project()
        self.fake.add_sandbox(INSTALL, cpus=4)  # it would fail the checks
        data = self.doctor()
        found = [f for f in data["findings"] if f["sandbox"] == INSTALL]
        self.assertEqual(
            [(f["check"], f["effect"]) for f in found],
            [("unrecorded-install", "warning")],
        )
        asked = [call["argv"] for call in self.fake.calls() if INSTALL in call["argv"]]
        self.assertEqual(asked, [])

    def test_running_install_sandbox_is_checked(self) -> None:
        """While an install runs, a rule that cabin1 did not add blocks."""
        self.add_project()
        self.fake.add_sandbox(INSTALL)
        self.fake.add_rule(INSTALL, "example.com:443")
        folder = self.made.state / "projects/t-1/operations"
        folder.mkdir()
        record = {
            "format": 1,
            "command": "install",
            "sandbox": NAME,
            "data": {"install_sandbox": INSTALL},
        }
        item = "20261230000000-0000abcd"
        (folder / f"{item}.json").write_text(json.dumps(record), "utf-8")
        with locks.file_lock(folder / f"{item}.lock") as held:
            self.assertTrue(held)
            data = self.doctor(8)
        self.assertEqual(checks(data, "blocked"), {"install-rules"})
        self.assertNotIn("leftover-install", checks(data))


class RequirementTest(DoctorCase):
    """Failed host requirements give exit code 3 (design section 3)."""

    def test_old_sbx(self) -> None:
        """T-04: sbx older than the minimum."""
        self.fake.on("version", stdout="sbx version v0.56.0 abc (build 1)\n")
        data = self.doctor(3)
        self.assertIn("sbx-version", checks(data, "blocked"))
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("0.57.0", data["message"])
        self.assertIn("hardened-defaults", {u["check"] for u in data["unchecked"]})

    def test_missing_sbx(self) -> None:
        """Without sbx the other requirements are still checked."""
        data = self.doctor(3, no_sbx=True)
        self.assertEqual(checks(data, "blocked"), {"sbx-missing"})
        self.assertIn("python", data["versions"])
        # The policy names the release for this host, so setup can install sbx.
        self.assertEqual(data["next"], "cabin1 setup --json")

    def test_signed_out(self) -> None:
        """Only the owner signs in."""
        self.fake.on("ls", exit=1, stderr="error: not signed in; run sbx login\n")
        data = self.doctor(3)
        self.assertIn("sbx-sign-in", checks(data, "blocked"))
        self.assertEqual(data["next"], "ask_owner")

    def test_disk_space(self) -> None:
        """T-51: free space below the threshold fails."""
        self.configure(min_free_disk_gib=10**8)
        data = self.doctor(3)
        self.assertIn("disk-space", checks(data, "blocked"))
        self.assertGreaterEqual(data["disk"]["host_free_gib"], 0)
        self.assertGreater(data["disk"]["sbx_bytes"], 0)

    def test_bad_owner_configuration_is_reported(self) -> None:
        """An invalid or damaged config.json does not stop the report."""
        for content in ('{"format": 1, "limits": {"cpus": 0}}', "not json"):
            with self.subTest(content=content):
                (self.made.state / "config.json").write_text(content, "utf-8")
                data = self.doctor(3)
                self.assertIn("owner-config", checks(data, "blocked"))
                self.assertIn("sbx", data["versions"])
                unchecked = {u["check"] for u in data["unchecked"]}
                self.assertIn("hardened-defaults", unchecked)

    def test_looser_limits_are_reported(self) -> None:
        """A looser value has no effect and is a warning; a tighter one is fine."""
        self.configure(cpus=64, memory_gib=2, min_free_disk_gib=0)
        data = self.doctor()
        loose = [f for f in data["findings"] if f["check"] == "looser-limit"]
        text = " ".join(f["message"] for f in loose)
        self.assertEqual(len(loose), 2, loose)
        self.assertIn("cpus", text)
        self.assertIn("min_free_disk_gib", text)


class DefaultsTest(DoctorCase):
    """T-07 and T-62: a failed default blocks; repaired ones do not."""

    def test_each_global_default(self) -> None:
        """Each gives exit code 8; setup is next only where it can help."""
        setup_next = "cabin1 setup --json"

        def forwarding() -> None:
            self.fake.set_setting("ssh.agentForwardingEnabled", "true")

        def secrets() -> None:
            self.fake.on("secret", "ls", stdout="NAME\nsomething\n")

        def mcp() -> None:
            self.fake.on("mcp", "ls", stdout="NAME\nserver\n")

        def allow() -> None:
            self.fake.add_rule(None, "example.com:443")

        for name, change, step in (
            ("global-allow-rules", allow, "ask_owner"),
            ("ssh-agent-forwarding", forwarding, setup_next),
            ("stored-secrets", secrets, "ask_owner"),
            ("mcp-registered", mcp, "ask_owner"),
        ):
            with self.subTest(check=name):
                made = env.Env()
                self.addCleanup(made.close)
                self.made, self.fake = made, made.fake
                change()
                data = self.doctor(8)
                self.assertEqual(checks(data, "blocked"), {name})
                self.assertEqual(data["next"], step)

    def test_policy_is_not_deny_all(self) -> None:
        """Without rules setup can initialize it; with others the owner has to."""
        path = self.fake.data / "state.json"
        state = json.loads(path.read_text("utf-8"))
        state["rules"] = []
        path.write_text(json.dumps(state), "utf-8")
        data = self.doctor(8)
        self.assertEqual(checks(data, "blocked"), {"policy-deny-all"})
        self.assertEqual(data["next"], "cabin1 setup --json")
        self.fake.add_rule(None, "example.com:443", "deny")
        self.assertEqual(self.doctor(8)["next"], "ask_owner")

    def test_missing_deny_rule_is_repaired_later(self) -> None:
        """Doctor reports it and stays ok."""
        self.add_project()
        path = self.fake.data / "state.json"
        state = json.loads(path.read_text("utf-8"))
        state["rules"] = [r for r in state["rules"] if r.get("sandbox_id") != NAME]
        path.write_text(json.dumps(state), "utf-8")
        data = self.doctor()
        self.assertIn("own-deny-rule", checks(data, "repaired"))
        self.assertTrue(data["warnings"])

    def test_kit_allow_rules_are_reported(self) -> None:
        """T-41: a kit allow rule that is not yet blocked is reported."""
        self.add_project()
        path = self.fake.data / "state.json"
        state = json.loads(path.read_text("utf-8"))
        state["rules"] = [r for r in state["rules"] if r.get("sandbox_id") != NAME]
        path.write_text(json.dumps(state), "utf-8")
        self.fake.add_rule(NAME, "kit.example:443")
        self.edit_rules(provenance={"created_via": "kit"})
        data = self.doctor()
        self.assertIn("kit-allow-rules", checks(data, "repaired"))

    def test_project_problems_name_the_project(self) -> None:
        """A published port blocks, and the finding says whose it is."""
        self.add_project(ports=[{"host_port": 8080}])
        data = self.doctor(8)
        found = [f for f in data["findings"] if f["check"] == "published-port"]
        self.assertEqual(found[0]["project"], "t-1")
        self.assertEqual(data["next"], "ask_owner")

    def test_damaged_project_record(self) -> None:
        """One damaged record is reported; everything else is still checked."""
        folder = self.made.state / "projects/t-1"
        folder.mkdir(parents=True)
        (folder / "project.json").write_text("{", "utf-8")
        self.fake.set_setting("ssh.agentForwardingEnabled", "true")
        data = self.doctor(8)
        self.assertEqual(
            checks(data, "blocked"), {"project-state", "ssh-agent-forwarding"}
        )


class ImageToolsTest(DoctorCase):
    """Design section 7: the tools and versions in the pinned template."""

    def answer(self, **other: str) -> None:
        """Let each tool in a sandbox report its version."""
        for tool, text in {**TOOLS, **other}.items():
            self.fake.on("exec", contains=tool, stdout=text)

    def test_right_versions(self) -> None:
        """Nothing to report, and nothing unchecked."""
        self.add_project()
        self.answer()
        data = self.doctor()
        self.assertNotIn("image-tools", checks(data))
        self.assertNotIn("image-tools", {u["check"] for u in data["unchecked"]})

    def test_other_versions_are_warnings(self) -> None:
        """A project may change its own VM, so nothing is blocked."""
        self.add_project()
        self.answer(node="v22.0.0\n", timeout="timeout (BusyBox) 1.36\n")
        data = self.doctor()
        found = [f for f in data["findings"] if f["check"] == "image-tools"]
        self.assertEqual({f["effect"] for f in found}, {"warning"})
        text = " ".join(f["message"] for f in found)
        self.assertIn("node", text)
        self.assertIn("timeout", text)
        self.assertNotIn("npm", text)

    def test_no_stopped_sandbox_is_started(self) -> None:
        """Without a running project sandbox the tools are unchecked."""
        self.add_project(status="stopped")
        data = self.doctor()
        self.assertIn("image-tools", {u["check"] for u in data["unchecked"]})
        self.assertNotIn("exec", [c["argv"][0] for c in self.fake.calls()])
        self.assertEqual(self.fake.sandboxes()[NAME]["status"], "stopped")


class UnansweringSandboxTest(DoctorCase):
    """One sandbox that cannot run a command does not end ``doctor``."""

    def unchecked(self, **fault: Any) -> set[str]:
        """Run ``doctor`` beside a fault of ``sbx exec``; return what is open."""
        self.add_project()
        self.fake.on("exec", **fault)
        data = self.doctor()
        self.assertIn("image", data)
        self.assertIn("disk", data)
        return {u["check"] for u in data["unchecked"]}

    def test_sbx_cannot_run_the_probe(self) -> None:
        """Status 125 from the sandbox."""
        found = self.unchecked(exit=125)
        self.assertLessEqual({"ssh-agent-socket", "image-tools"}, found)

    def test_the_sandbox_claims_that_sbx_failed(self) -> None:
        """The text of a lost daemon, printed by what is inside."""
        found = self.unchecked(exit=1, stderr="error: sbx daemon\n")
        self.assertIn("ssh-agent-socket", found)

    def test_the_sandbox_claims_that_sbx_is_signed_out(self) -> None:
        """A lying sandbox does not turn ``doctor`` into a sign-in failure."""
        found = self.unchecked(exit=125, stderr="error: not signed in\n")
        self.assertIn("ssh-agent-socket", found)

    def test_a_tool_that_cannot_be_asked(self) -> None:
        """Only the image tools stay unchecked."""
        found = self.unchecked(contains="--version", exit=125)
        self.assertIn("image-tools", found)
        self.assertNotIn("ssh-agent-socket", found)


class ReleaseTest(DoctorCase):
    """Design section 15: doctor reports changed files of the release."""

    def test_changed_added_and_removed_files(self) -> None:
        """Each blocks, and the message names the file."""
        for name, change in (
            ("lib/cabin1/state.py", lambda p: p.write_text("#\n", "utf-8")),
            ("lib/cabin1/planted.py", lambda p: p.write_text("#\n", "utf-8")),
            ("share/limits.json", lambda p: p.unlink()),
        ):
            with self.subTest(name=name):
                made = env.Env()
                self.addCleanup(made.close)
                self.made, self.fake = made, made.fake
                self.set_up()
                change(self.installed() / name)
                data = self.doctor(8)
                self.assertEqual(checks(data, "blocked"), {"release-files"})
                self.assertIn(name, data["message"])
                self.assertEqual(data["next"], "ask_owner")

    def test_record_changed_with_the_files(self) -> None:
        """The record alone is not believed: the repository is compared."""
        self.set_up()
        record_path = self.made.state / "install.json"
        record = json.loads(record_path.read_text("utf-8"))
        name = "lib/cabin1/state.py"
        changed = self.installed() / name
        changed.write_bytes(b"#\n")
        record["cabin1"]["files"][name] = setup.file_hash(b"#\n")
        record_path.write_text(json.dumps(record), "utf-8")
        data = self.doctor(8)
        self.assertEqual(checks(data, "blocked"), {"release-source"})

    def test_work_commands_run_the_check(self) -> None:
        """The check is declared, so that commands exit 8 as doctor does."""
        self.assertIn(setup.release_findings, setup.CHECKS)

    def test_damaged_install_record(self) -> None:
        """An unreadable record is a finding, not a crash."""
        (self.made.state / "install.json").write_text("{", "utf-8")
        data = self.doctor(8)
        self.assertIn("install-record", checks(data, "blocked"))


def publishing(data: dict[str, Any]) -> dict[str, str]:
    """Return the publishing findings: check and message."""
    names = ("approval-key-missing", "github-app-missing", "github-app-key")
    return {f["check"]: f["message"] for f in data["findings"] if f["check"] in names}


class PublishingTest(DoctorCase):
    """T-95: missing publishing setup is named, and never blocks (design 6)."""

    def approve(self) -> None:
        """Register a repository of a made-up account."""
        entry = {"url": "https://github.com/Example-Owner/demo", "branch": None}
        record = {"format": 1, "repos": {"demo": entry}}
        (self.made.state / "repos.json").write_text(json.dumps(record), "utf-8")

    def approval_key(self) -> None:
        """Put the two files of an approval key in place."""
        for name in ("approval-key", "approval-key.pub"):
            (self.made.state / name).write_text("stand-in\n", "utf-8")

    def app(self, mode: int = 0o600, label: str = "ENCRYPTED PRIVATE KEY") -> None:
        """Put the app of the account in place, with a stand-in for its key."""
        folder = self.made.state / "github-apps" / "example-owner"
        folder.mkdir(parents=True, exist_ok=True)
        record = {"format": 1, "app_id": 1}
        (folder / "app.json").write_text(json.dumps(record), "utf-8")
        dashes = "-" * 5
        lines = [f"{dashes}{word} {label}{dashes}" for word in ("BEGIN", "END")]
        key = folder / "key.pem"
        key.write_text("\nbm90IGEga2V5\n".join(lines) + "\n", "utf-8")
        key.chmod(mode)

    def found(self) -> dict[str, str]:
        """Run doctor on the prepared host; its publishing findings."""
        data = self.doctor()
        self.assertEqual(checks(data, "blocked"), set())
        for message in publishing(data).values():
            self.assertIn(message, data["warnings"])
        self.assertNotIn("branch-protection", json.dumps(data))
        return publishing(data)

    def test_nothing_is_set_up(self) -> None:
        """Both steps, each with its command."""
        self.set_up()
        for approved in (False, True):
            with self.subTest(approved=approved):
                if approved:
                    self.approve()
                found = self.found()
                self.assertEqual(
                    set(found), {"approval-key-missing", "github-app-missing"}
                )
                self.assertIn(
                    "`cabin1 setup approval-key`", found["approval-key-missing"]
                )
                self.assertIn("`cabin1 setup github-app`", found["github-app-missing"])
        self.assertIn("Example-Owner", found["github-app-missing"])

    def test_one_step_at_a_time(self) -> None:
        """Each warning goes away with its step."""
        self.set_up()
        self.approve()
        self.app()
        self.assertEqual(set(self.found()), {"approval-key-missing"})
        self.approval_key()
        self.assertEqual(self.found(), {})

    def test_half_an_approval_key(self) -> None:
        """One file is not a key."""
        self.set_up()
        self.approve()
        self.app()
        (self.made.state / "approval-key.pub").write_text("stand-in\n", "utf-8")
        self.assertEqual(set(self.found()), {"approval-key-missing"})

    def test_an_app_key_that_others_can_read_or_that_is_plain(self) -> None:
        """Both are warnings that name the command."""
        self.set_up()
        self.approve()
        self.approval_key()
        for mode, label in ((0o640, "ENCRYPTED PRIVATE KEY"), (0o600, "PRIVATE KEY")):
            with self.subTest(mode=oct(mode), label=label):
                self.app(mode, label)
                found = self.found()
                self.assertEqual(set(found), {"github-app-key"})
                self.assertIn("`cabin1 setup github-app`", found["github-app-key"])

    def test_an_app_without_its_key(self) -> None:
        """Not set up."""
        self.set_up()
        self.approve()
        self.approval_key()
        self.app()
        (self.made.state / "github-apps/example-owner/key.pem").unlink()
        self.assertEqual(set(self.found()), {"github-app-missing"})

    def test_create_and_exec_still_work(self) -> None:
        """Sandbox commands do not care about publishing."""
        self.set_up()
        self.approve()
        for argv in (
            ("create", "--project", "t-1"),
            ("exec", "--project", "t-1", "--", "true"),
        ):
            result = self.made.run(*argv)
            self.assertEqual(result.code, 0, result.stdout)
        self.made.settle()

    def test_no_key_and_no_passphrase(self) -> None:
        """doctor only looks at the files; it starts no program for them."""
        self.approve()
        self.approval_key()
        self.app()
        with (
            mock.patch.object(contract, "state_root", lambda: self.made.state),
            mock.patch.object(subprocess, "run") as run,
            mock.patch.object(subprocess, "Popen") as popen,
        ):
            self.assertEqual(githubapp.publishing_findings([]), [])
        run.assert_not_called()
        popen.assert_not_called()

    def test_damaged_registry_and_record(self) -> None:
        """What cannot be read is a warning, not a failed check."""
        self.approval_key()
        (self.made.state / "repos.json").write_text("{", "utf-8")
        with mock.patch.object(contract, "state_root", lambda: self.made.state):
            found = githubapp.publishing_findings([])
        self.assertTrue(found)
        self.assertEqual({f.effect for f in found}, {contract.Effect.WARNING})


class PlatformTest(unittest.TestCase):
    """Requirements that the test host cannot fail by itself."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)

    def run_here(self, answers: dict[str, tuple[int, str]]) -> dict[str, Any]:
        """Run doctor in this process with some programs replaced."""
        real = setup.run_tool

        def tool(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
            name = Path(argv[0]).name
            if name in answers:
                code, text = answers[name]
                return subprocess.CompletedProcess(list(argv), code, text, "")
            return real(argv)

        path = f"{self.made.fake.program.parent}:/usr/bin:/bin"
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"PATH": path}),
            mock.patch.object(contract, "state_root", lambda: self.made.state),
            mock.patch.object(setup, "run_tool", tool),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            registry = contract.Registry.of(doctor.COMMANDS)
            code = contract.main(["doctor"], registry=registry, out=out)
        return jsoncheck.check(out.getvalue(), code)

    def test_unsupported_platform(self) -> None:
        """Too old macOS, another processor or no macOS gives 3."""
        for answers in (
            {"sw_vers": (0, "13.6\n")},
            {"uname": (0, "x86_64\n")},
            {"sw_vers": (127, "")},
        ):
            with self.subTest(answers=answers):
                data = self.run_here(answers)
                self.assertEqual(data["exit_code"], 3, data)
                self.assertIn("platform", checks(data, "blocked"))

    def test_git_missing(self) -> None:
        """git is a host requirement."""
        data = self.run_here({"git": (1, "")})
        self.assertEqual(data["exit_code"], 3, data)
        self.assertIn("git-version", checks(data, "blocked"))

    def test_python_too_old(self) -> None:
        """Python 3.12 or later is a host requirement."""
        with mock.patch.object(doctor, "python_version", lambda: (3, 11, 9)):
            data = self.run_here({})
        self.assertEqual(data["exit_code"], 3, data)
        self.assertIn("python-version", checks(data, "blocked"))

    def test_findings_returns_them_without_raising(self) -> None:
        """The interface for other units."""
        command = doctor.COMMANDS[0]
        ctx = contract.Context(command, {})
        with (
            mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}),
            mock.patch.object(contract, "state_root", lambda: self.made.state),
        ):
            found = doctor.findings(ctx)
        self.assertIn("sbx-missing", {finding.check for finding in found})


if __name__ == "__main__":
    unittest.main()
