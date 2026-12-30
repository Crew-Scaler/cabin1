"""Tests of the checks of the hardened defaults (C3, design section 6).

The modules of other units, state (C1) and operations (C2), are replaced by
small fakes.
"""

from __future__ import annotations

import dataclasses
import json
import os
import unittest
from collections.abc import Callable
from typing import Any
from unittest import mock

import test_sbx
from kit import common, env

from cabin1 import contract, defaults, operations, state

NAME = "cabin1-t-1"
INSTALL = "cabin1-t-1.install-ab12"
COMMAND = contract.Command(
    name="exec",
    handler=contract.Stub("C7"),
    lock=contract.Lock.SHARED,
    steps=("exec",),
    options=(),
    example=(),
)
Findings = list[contract.Finding]
BLOCKED = contract.Effect.BLOCKED
REPAIRED = contract.Effect.REPAIRED


def rule(
    sandbox: str, resource: str, decision: str = "allow", **fields: Any
) -> dict[str, Any]:
    """Return a rule in the form of sbx 0.57.0."""
    return {
        "id": f"{sandbox} {resource} {decision}",
        "scope": f"sandbox:{sandbox}",
        "sandbox_id": sandbox,
        "resource_type": "network",
        "decision": decision,
        "resources": [resource],
        "provenance": {"created_via": "added"},
        **fields,
    }


def registry_rule(sandbox: str, resource: str, *methods: str) -> dict[str, Any]:
    """Return a rule as ``policy allow --method`` makes it."""
    return rule(
        sandbox,
        resource,
        resource_type="http",
        methods=list(methods or ("GET", "HEAD")),
        actions=[f"http:request:{m.lower()}" for m in methods or ("GET", "HEAD")],
    )


class DefaultsCase(unittest.TestCase):
    """One replaced sbx, project records and operation records."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)
        self.fake = self.made.fake
        self.records: dict[str, dict[str, Any]] = {}
        self.operations: list[dict[str, Any]] = []
        self.checks: list[Callable[[contract.Context], Findings]] = []
        path = f"{self.fake.program.parent}:/usr/bin:/bin"
        limits = test_sbx.shipped_limits(probe_timeout_s=3)
        for patch in (
            mock.patch.dict(os.environ, {"PATH": path}),
            mock.patch.object(contract, "state_root", lambda: self.made.state),
            mock.patch.object(state, "load_limits", lambda: limits),
            mock.patch.object(state, "load_project", self.load_project),
            mock.patch.object(operations, "unfinished", self.unfinished),
            mock.patch.object(operations, "is_live", lambda r: r["data"]["live"]),
            mock.patch.object(contract, "declared", self.declared),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.ctx = contract.Context(COMMAND, {})

    def load_project(self, project: str, _: list[str]) -> dict[str, Any] | None:
        """Stand in for C1."""
        return self.records.get(project)

    def unfinished(self, *_: Any) -> list[dict[str, Any]]:
        """Stand in for C2."""
        return self.operations

    def declared(self, attribute: str) -> list[Any]:
        """Stand in for the declarations of other modules."""
        return [tuple(self.checks)] if attribute == "CHECKS" else []

    def project(self, project: str = "t-1", **sandbox: Any) -> str:
        """Add a hardened project sandbox with its record."""
        name = contract.sandbox_name(project)
        ident = self.fake.add_sandbox(name, **sandbox)
        self.fake.add_rule(name, "**", "deny")
        self.records[project] = {
            "project": project,
            "sandbox": name,
            "sandbox_id": ident,
            "image_digest": contract.image_pin().digest,
            "cpus": 2,
            "memory_gib": 4,
            "stuck": None,
        }
        return name

    def rules(self, *rules: dict[str, Any], kit: tuple[Any, ...] = ()) -> None:
        """Script what ``policy ls`` answers, and with ``--source kit``."""
        self.fake.on("policy", "ls", stdout=json.dumps({"rules": [*rules, *kit]}))
        test_sbx.ReadTest.script_source(self.fake, *kit)

    def effects(self, findings: Findings) -> list[tuple[str, contract.Effect]]:
        """Return check names and effects, sorted."""
        return sorted(((f.check, f.effect) for f in findings), key=str)

    def refused(self, project: str | None) -> contract.CabinError:
        """Expect exit code 8 from ``require_ready``."""
        with self.assertRaises(contract.CabinError) as caught:
            defaults.require_ready(self.ctx, project)
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        self.assertEqual(caught.exception.next, contract.ASK_OWNER)
        return caught.exception


class GlobalTest(DefaultsCase):
    """Policy, settings, secrets and MCP servers (T-62)."""

    def only(self, check: str) -> None:
        """Expect exactly this blocked check."""
        found = defaults.global_findings(self.ctx)
        self.assertEqual(self.effects(found), [(check, BLOCKED)])

    def test_hardened_host(self) -> None:
        """Nothing to report, and nothing is changed."""
        self.assertEqual(defaults.global_findings(self.ctx), [])
        for call in self.fake.calls():
            self.assertTrue({"ls", "get"} & set(call["argv"]), call["argv"])

    def test_global_allow_rules(self) -> None:
        """A rule of type network or http is drift."""
        hardened = self.fake.rules()
        for kind in ("network", "http"):
            with self.subTest(kind=kind):
                allow = {
                    "scope": "global",
                    "resource_type": kind,
                    "decision": "allow",
                    "resources": ["example.com:443"],
                }
                self.rules(*hardened, allow)
                self.only("global-allow-rules")

    def test_policy_is_not_deny_all(self) -> None:
        """Without the fallback deny rule the check fails."""
        kept = [r for r in self.fake.rules() if r["name"] != "default-deny-all"]
        self.rules(*kept)
        self.only("policy-deny-all")

    def test_ssh_agent_forwarding(self) -> None:
        """Turned on, or not readable as false."""
        for value in ("true", ""):
            with self.subTest(value=value):
                self.fake.set_setting("ssh.agentForwardingEnabled", value)
                self.only("ssh-agent-forwarding")

    def test_secrets(self) -> None:
        """A stored secret blocks; its line is not repeated."""
        self.fake.on("secret", "ls", stdout="NAME\nhidden-name\n")
        self.only("stored-secrets")
        (found,) = defaults.global_findings(self.ctx)
        self.assertNotIn("hidden-name", found.message)

    def test_mcp_servers(self) -> None:
        """A registered MCP server blocks."""
        self.fake.on("mcp", "ls", stdout="sample\n")
        self.only("mcp-registered")

    def leftover(self, check: str, effect: contract.Effect) -> None:
        """Expect exactly this finding of the install sandbox."""
        (found,) = defaults.global_findings(self.ctx)
        self.assertEqual((found.check, found.effect), (check, effect))
        self.assertEqual((found.sandbox, found.project), (INSTALL, "t-1"))

    def test_leftover_install_sandbox(self) -> None:
        """Repaired, unless a live operation names it."""
        self.fake.add_sandbox(INSTALL)
        record = {"sandbox": NAME, "data": {"live": False, "helpers": [INSTALL]}}
        self.operations.append(record)
        self.leftover("leftover-install", REPAIRED)
        record["data"] = {"live": True, "helpers": [INSTALL]}
        self.assertEqual(defaults.global_findings(self.ctx), [])

    def test_install_sandbox_in_no_record(self) -> None:
        """It is the owner's: a warning, not a repair (design 9)."""
        self.fake.add_sandbox(INSTALL)
        self.leftover("unrecorded-install", contract.Effect.WARNING)

    def test_install_sandbox_with_a_kept_name(self) -> None:
        """The name was recorded, though no operation record is left."""
        self.fake.add_sandbox(INSTALL)
        state.write_record(defaults.kept_file(INSTALL), {"format": contract.FORMAT})
        self.leftover("leftover-install", REPAIRED)


class McpListTest(DefaultsCase):
    """MCP servers, also where ``inspect`` gives no list of them (T-07)."""

    def fresh(self, **sandbox: Any) -> None:
        """Replace the project sandbox by one with these fields."""
        self.records.clear()
        for name in list(self.fake.sandboxes()):
            self.fake.remove_sandbox(name)
        self.project(**sandbox)

    def only_mcp(self) -> None:
        """Expect exactly the MCP finding, also from the repeated checks."""
        for look in (defaults.sandbox_findings, defaults.exposed):
            found = look(self.ctx, NAME)
            self.assertEqual(self.effects(found), [("mcp-server", BLOCKED)], look)

    def test_not_started_yet(self) -> None:
        """Stopped before a first start: no gateway, no mode, none registered."""
        self.project(status="stopped", cold=True)
        self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])

    def test_unreadable_mcp_state_blocks_otherwise(self) -> None:
        """A list that is there has to be an empty one."""
        changes: tuple[dict[str, Any], ...] = (
            {"mcp_servers": None},
            {"status": "stopped", "mcp_servers": None},
            {"mcp_gateway": False, "mcp_servers": None},
            {"status": "stopped", "mcp_gateway": False, "mcp_servers": ["sample"]},
        )
        for change in changes:
            with self.subTest(change=change):
                self.fresh(**change)
                self.only_mcp()

    def test_no_mcp_list_while_stopped(self) -> None:
        """T-07: inspect said state stopped, mcp_gateway True, no mcp_servers."""
        for mode in ("static", None):
            with self.subTest(mode=mode):
                self.fresh(status="stopped", mcp_mode=mode, unlisted=True)
                self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])
                self.assertEqual(defaults.exposed(self.ctx, NAME), [])

    def test_no_mcp_list_unless_stopped(self) -> None:
        """A sandbox that runs has to show its list, also with none registered."""
        for status in ("running", "paused"):
            with self.subTest(status=status):
                self.fresh(status=status, unlisted=True)
                self.only_mcp()

    def test_no_mcp_list_and_a_server_registered(self) -> None:
        """Then it may be loaded into the sandbox, so what is not seen fails."""
        self.fake.on("mcp", "ls", stdout="sample\n")
        for change in ({"unlisted": True}, {"cold": True}):
            with self.subTest(change=change):
                self.fresh(status="stopped", **change)
                self.only_mcp()

    def test_no_mcp_list_in_a_sandbox_that_is_not_static(self) -> None:
        """Code in such a sandbox may add servers itself."""
        for mode in ("dynamic", "something-new"):
            with self.subTest(mode=mode):
                self.fresh(status="stopped", mcp_mode=mode, unlisted=True)
                self.only_mcp()

    def test_a_registry_that_cannot_be_read(self) -> None:
        """A failing ``sbx mcp ls`` never counts as "no servers"."""
        self.project(status="stopped", unlisted=True)
        for fault in ({"exit": 1}, {"stdout": ""}):
            with self.subTest(fault=fault):
                self.fake.on("mcp", "ls", **fault)
                with self.assertRaises(contract.CabinError):
                    defaults.sandbox_findings(self.ctx, NAME)
                with self.assertRaises(contract.CabinError):
                    defaults.global_findings(self.ctx)
                found = defaults.exposed(self.ctx, NAME)  # running work has to stop
                self.assertEqual(self.effects(found), [("mcp-server", BLOCKED)])

    def test_the_mcp_finding_says_what_sbx_reported(self) -> None:
        """So that a refusal can be understood without the sandbox at hand."""
        self.project(status="stopped", mcp_servers=None)
        found = defaults.sandbox_findings(self.ctx, NAME)
        self.assertIn("state stopped", found[0].message)
        self.assertIn("mcp_gateway True", found[0].message)
        self.assertIn("mcp_mode static", found[0].message)
        self.assertIn("mcp_servers None", found[0].message)


class SandboxTest(DefaultsCase):
    """One sandbox (T-62)."""

    def only(self, check: str, effect: contract.Effect = BLOCKED) -> None:
        """Expect exactly this check of the project sandbox."""
        found = defaults.sandbox_findings(self.ctx, NAME)
        self.assertEqual(self.effects(found), [(check, effect)])
        self.assertEqual(found[0].sandbox, NAME)
        self.assertEqual(found[0].project, "t-1")

    def test_hardened_sandbox(self) -> None:
        """Nothing to report."""
        self.project()
        self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])

    def test_fixed_settings(self) -> None:
        """Mounts, ports, MCP, resources and image block."""
        cases: tuple[tuple[str, dict[str, Any]], ...] = (
            ("host-mount", {"host_mounts": ["/sample"]}),
            ("host-mount", {"runtime_mounts": ["/sample"]}),
            ("host-mount", {"host_mounts": None}),
            ("published-port", {"ports": [{"sandbox": 80}]}),
            ("mcp-server", {"mcp_servers": ["sample"]}),
            ("resources", {"cpus": 4}),
            ("resources", {"memory": "8g"}),
            ("image", {"image_digest": "sha256:" + "0" * 64}),
        )
        for check, change in cases:
            with self.subTest(check=check, change=change):
                self.records.clear()
                for name in list(self.fake.sandboxes()):
                    self.fake.remove_sandbox(name)
                self.project(**change)
                self.only(check)

    def test_without_a_record_the_limits_apply(self) -> None:
        """A test sandbox is compared with the configured limits."""
        name = "cabin1-t-1.test-ab12"
        self.fake.add_sandbox(name, cpus=4)
        self.fake.add_rule(name, "**", "deny")
        found = defaults.sandbox_findings(self.ctx, name)
        self.assertEqual(self.effects(found), [("resources", BLOCKED)])

    def test_earlier_images(self) -> None:
        """Accepted only if listed and the one recorded for the project."""
        current = contract.image_pin().digest
        old, withdrawn = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        release = self.made.tmp / "release-share"
        common.release_data(release, earlier=(old,))
        cases = (
            (old, old, True),
            (current, current, True),
            (old, current, False),
            (current, old, False),
            (withdrawn, withdrawn, False),
            (withdrawn, old, False),
        )
        with mock.patch.object(contract, "share_dir", lambda: release):
            for seen, recorded, accepted in cases:
                with self.subTest(seen=seen, recorded=recorded):
                    self.records.clear()
                    for name in list(self.fake.sandboxes()):
                        self.fake.remove_sandbox(name)
                    self.project(image_digest=seen)
                    self.records["t-1"]["image_digest"] = recorded
                    if accepted:
                        self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])
                    else:
                        self.only("image")

    def test_missing_deny_rule(self) -> None:
        """Repaired; a deny rule with methods does not count."""
        self.project()
        self.rules()
        self.only("own-deny-rule", REPAIRED)
        self.rules(rule(NAME, "**", "deny", resource_type="http", methods=["GET"]))
        self.only("own-deny-rule", REPAIRED)

    def test_allow_rules_of_both_types(self) -> None:
        """No project or test sandbox has allow rules."""
        self.project()
        own = rule(NAME, "**", "deny")
        for allow in (rule(NAME, "a.example:443"), registry_rule(NAME, "pypi.org:443")):
            with self.subTest(kind=allow["resource_type"]):
                self.rules(own, allow)
                self.only("sandbox-allow-rules")

    def test_kit_allow_rules(self) -> None:
        """Repaired; covered by a deny rule there is nothing left to do."""
        self.project()
        kit = rule(NAME, "a.example:443", provenance={"created_via": "kit"})
        self.rules(rule(NAME, "**", "deny"), kit=(kit,))
        self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])
        self.rules(kit=(kit,))
        found = defaults.sandbox_findings(self.ctx, NAME)
        self.assertEqual(
            self.effects(found),
            [("kit-allow-rules", REPAIRED), ("own-deny-rule", REPAIRED)],
        )

    def test_ssh_socket_in_a_running_sandbox(self) -> None:
        """A forwarded socket blocks; a stopped sandbox is not started."""
        self.project()
        self.fake.on("exec", contains="SSH_AUTH_SOCK", stdout="/sample/socket\n")
        self.only("ssh-agent-socket")
        self.fake.set_sandbox(NAME, status="stopped")
        calls = len(self.fake.calls())
        self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])
        self.assertNotIn("exec", [c["argv"][0] for c in self.fake.calls()[calls:]])

    def test_without_looking_inside(self) -> None:
        """For ``status``: no ``sbx exec``, which can start a sandbox."""
        self.project()
        self.fake.on("exec", contains="SSH_AUTH_SOCK", stdout="/sample/socket\n")
        found = defaults.sandbox_findings(self.ctx, NAME, inside=False)
        self.assertEqual(found, [])
        self.assertNotIn("exec", [c["argv"][0] for c in self.fake.calls()])

    def test_a_sandbox_that_does_not_answer(self) -> None:
        """The unchecked socket is reported as a warning of the command."""
        self.project()
        self.fake.on("exec", hang=True)
        self.assertEqual(defaults.sandbox_findings(self.ctx, NAME), [])
        self.assertIn("SSH_AUTH_SOCK", self.ctx.warnings[0])

    def test_an_expired_probe_leaves_a_pending_stop(self) -> None:
        """What did not end may still run (design section 11)."""
        self.project()
        self.fake.on("exec", hang=True)
        defaults.sandbox_findings(self.ctx, NAME)
        self.assertTrue(contract.paths().pending_stop("t-1").is_file())

    def test_a_helper_has_the_image_of_its_project(self) -> None:
        """Also an earlier one, as long as images.lock lists it (section 7)."""
        old = "sha256:" + "1" * 64
        release = self.made.root / "release"
        common.release_data(release, earlier=(old,))
        self.project()
        self.records["t-1"]["image_digest"] = old
        self.fake.add_sandbox(INSTALL, image_digest=old)
        with mock.patch.object(contract, "share_dir", lambda: release):
            found = defaults.sandbox_findings(self.ctx, INSTALL, install=True)
            self.assertEqual(found, [])
        found = defaults.sandbox_findings(self.ctx, INSTALL, install=True)
        self.assertEqual(self.effects(found), [("image", BLOCKED)])

    def test_missing_sandbox(self) -> None:
        """A sandbox that is gone is a blocked finding."""
        found = defaults.sandbox_findings(self.ctx, NAME)
        self.assertEqual(self.effects(found), [("sandbox-missing", BLOCKED)])

    def test_install_sandbox(self) -> None:
        """Read-only registry rules and no deny rule are right."""
        self.fake.add_sandbox(INSTALL)
        good = [registry_rule(INSTALL, host) for host in defaults.REGISTRY_HOSTS]
        for rules in ([], good, good + [rule(INSTALL, "**", "deny")]):
            self.rules(*rules)
            found = defaults.sandbox_findings(self.ctx, INSTALL, install=True)
            self.assertEqual(found, [])

    def test_foreign_rule_on_an_install_sandbox(self) -> None:
        """Any rule that cabin1 did not add blocks (T-87)."""
        self.fake.add_sandbox(INSTALL)
        foreign = (
            rule(INSTALL, "pypi.org:443"),
            rule(INSTALL, "a.example:443", "deny"),
            registry_rule(INSTALL, "a.example:443"),
            registry_rule(INSTALL, "pypi.org:443", "GET", "POST"),
            rule(INSTALL, "pypi.org:443", resource_type="http"),
        )
        for extra in foreign:
            with self.subTest(extra=extra):
                self.rules(registry_rule(INSTALL, "pypi.org:443"), extra)
                found = defaults.sandbox_findings(self.ctx, INSTALL, install=True)
                self.assertEqual(self.effects(found), [("install-rules", BLOCKED)])


class ExposedTest(DefaultsCase):
    """Why running work has to stop at once."""

    def names(self, name: str = NAME, **options: Any) -> list[str]:
        """Return the checks that expose the sandbox."""
        return [f.check for f in defaults.exposed(self.ctx, name, **options)]

    def test_not_exposed(self) -> None:
        """A global policy failure and other drift do not expose."""
        self.project(cpus=4)
        self.fake.add_rule(None, "example.com:443")
        self.assertEqual(self.names(), [])
        self.assertEqual(self.names("cabin1-t-2"), [])

    def test_each_reason(self) -> None:
        """Mount, port, MCP server, forwarding and a missing deny rule."""
        self.project(host_mounts=["/sample"], ports=[{"sandbox": 80}])
        self.fake.set_sandbox(NAME, mcp_servers=["sample"])
        self.fake.set_setting("ssh.agentForwardingEnabled", "true")
        self.rules()
        self.assertEqual(
            sorted(self.names()),
            ["host-mount", "mcp-server", "own-deny-rule"]
            + ["published-port", "ssh-agent-forwarding"],
        )
        self.assertNotIn("exec", [c["argv"][0] for c in self.fake.calls()])

    def test_install_sandbox_has_no_deny_rule(self) -> None:
        """Its missing deny rule does not expose it."""
        self.fake.add_sandbox(INSTALL)
        self.assertEqual(self.names(INSTALL, install=True), [])


class RequireReadyTest(DefaultsCase):
    """Exit code 8 for blocked checks only, and only where they apply."""

    def test_ready(self) -> None:
        """A hardened host and project; an unknown project has no sandbox."""
        self.project()
        for project in (None, "t-1", "t-2"):
            defaults.require_ready(self.ctx, project)
        self.assertEqual(self.ctx.warnings, [])

    def test_old_sbx(self) -> None:
        """An sbx below the minimum gives 3, before any check that gives 8."""
        self.project()
        self.fake.add_rule(None, "example.com:443")
        self.fake.on("version", stdout="sbx version v0.56.0 abc (build 1)\n")
        for project in (None, "t-1"):
            with self.assertRaises(contract.CabinError) as caught:
                defaults.require_ready(self.ctx, project)
            error = caught.exception
            self.assertEqual(error.code, contract.Exit.PREREQUISITE)
            self.assertEqual(error.next, contract.ASK_OWNER)
            self.assertIn("0.56.0", error.message)
            self.assertIn("0.57.0", error.message)

    def test_old_sbx_can_be_updated(self) -> None:
        """Only the update skips the version check; blocked checks still apply."""
        self.project()
        self.fake.on("version", stdout="sbx version v0.56.0 abc (build 1)\n")
        command = dataclasses.replace(COMMAND, name="setup", flag="--update-sbx")
        self.ctx = contract.Context(command, {})
        defaults.require_ready(self.ctx, "t-1")
        self.fake.add_rule(None, "example.com:443")
        self.refused("t-1")

    def test_newer_sbx_is_not_refused(self) -> None:
        """Versions compare as numbers; a newer sbx only gets a warning elsewhere."""
        self.project()
        self.fake.on("version", stdout="sbx version v0.100.0 abc (build 1)\n")
        defaults.require_ready(self.ctx, "t-1")

    def test_global_failure_blocks_every_project(self) -> None:
        """The message names the check."""
        self.project()
        self.fake.add_rule(None, "example.com:443")
        for project in (None, "t-1"):
            error = self.refused(project)
            self.assertEqual(error.data["findings"][0]["check"], "global-allow-rules")

    def test_project_failure_blocks_only_that_project(self) -> None:
        """Also when another project is healthy."""
        self.project(cpus=4)
        self.project("t-2")
        self.refused("t-1")
        defaults.require_ready(self.ctx, "t-2")
        defaults.require_ready(self.ctx, None)

    def test_repaired_does_not_block(self) -> None:
        """It is listed in the warnings."""
        self.project()
        self.rules(*[r for r in self.fake.rules() if "sandbox_id" not in r])
        defaults.require_ready(self.ctx, "t-1")
        self.assertEqual(len(self.ctx.warnings), 1)

    def test_stuck_sandbox(self) -> None:
        """Blocked until it has stopped; other projects go on (T-86)."""
        self.project()
        self.project("t-2")
        self.records["t-1"]["stuck"] = "2026-01-01T00:00:00Z"
        error = self.refused("t-1")
        self.assertIn("sbx daemon restart", error.message)
        defaults.require_ready(self.ctx, "t-2")
        self.fake.set_sandbox(NAME, status="stopped")
        defaults.require_ready(self.ctx, "t-1")

    def test_removed_or_replaced_sandbox(self) -> None:
        """Gone, or another ID than recorded."""
        self.project()
        self.records["t-1"]["sandbox_id"] = "another"
        self.assertEqual(self.refused("t-1").data["findings"][0]["check"], "sandbox-id")
        self.fake.remove_sandbox(NAME)
        self.assertEqual(
            self.refused("t-1").data["findings"][0]["check"], "sandbox-missing"
        )

    def test_record_without_id_is_left_to_its_owner(self) -> None:
        """An interrupted create is settled elsewhere."""
        self.project()
        self.records["t-1"]["sandbox_id"] = None
        defaults.require_ready(self.ctx, "t-1")

    def test_checks_of_other_modules(self) -> None:
        """A blocked one blocks where it applies; the others are reported."""
        self.checks.append(
            lambda ctx: [
                contract.Finding("extra", BLOCKED, "Extra check.", project="t-2"),
                contract.Finding("old", contract.Effect.WARNING, "Old backup."),
            ]
        )
        self.assertEqual(
            [f.check for f in defaults.module_findings(self.ctx)][0], "extra"
        )
        defaults.require_ready(self.ctx, "t-1")
        defaults.require_ready(self.ctx, None)
        self.assertIn("Old backup.", self.ctx.warnings)
        self.refused("t-2")


if __name__ == "__main__":
    unittest.main()
