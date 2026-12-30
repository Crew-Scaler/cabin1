"""Checks of the hardened defaults (unit C3, design section 6).

Other modules add checks by declaring ``CHECKS``. A check blocks unless it is
listed as repaired or warning. Nothing here changes anything; the only command
run in a sandbox reads one environment variable, and only in a running one.

The names in ``Finding.check``, by effect:

Blocked: ``policy-deny-all``, ``global-allow-rules``, ``ssh-agent-forwarding``,
``stored-secrets``, ``mcp-registered``, ``sandbox-allow-rules``,
``install-rules``, ``host-mount``, ``published-port``, ``mcp-server``,
``resources``, ``image``, ``ssh-agent-socket``, ``sandbox-missing``,
``sandbox-id``, ``sandbox-stuck``.

Repaired: ``own-deny-rule``, ``kit-allow-rules``, ``leftover-install``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from cabin1 import contract, operations, sbx, state

# The only hosts an install sandbox may reach (design section 8).
REGISTRY_HOSTS = (
    "pypi.org:443",
    "files.pythonhosted.org:443",
    "registry.npmjs.org:443",
)
_METHODS = {"GET", "HEAD"}
_ACTIONS = {"http:request:get", "http:request:head"}
_FORWARDING = "ssh.agentForwardingEnabled"


def _client() -> sbx.Sbx:
    return sbx.Sbx(state.load_limits())


def _finding(
    check: str,
    message: str,
    name: str | None = None,
    effect: contract.Effect = contract.Effect.BLOCKED,
) -> contract.Finding:
    project = contract.project_of(name) if name else None
    return contract.Finding(check, effect, message, sandbox=name, project=project)


def _network(rule: Mapping[str, Any]) -> bool:
    """Tell whether a rule is about the network, of type network or http."""
    return not str(rule["resource_type"]).startswith("filesystem:")


def _global_allow(rule: Mapping[str, Any]) -> bool:
    scoped = rule.get("sandbox_id") or str(rule.get("scope")).startswith("sandbox:")
    return not scoped and rule["decision"] == "allow" and _network(rule)


def _forwarding(client: sbx.Sbx, name: str | None = None) -> list[contract.Finding]:
    if client.setting(_FORWARDING) == "false":
        return []
    return [_finding("ssh-agent-forwarding", "SSH agent forwarding is not off.", name)]


def _leftovers(ctx: contract.Context, client: sbx.Sbx) -> list[contract.Finding]:
    """Report install sandboxes that no running operation names."""
    names = [s.name for s in client.ls() if sbx.is_install_name(s.name)]
    if not names:
        return []
    live = [
        json.dumps([record["sandbox"], record["data"]])
        for record in operations.unfinished(None, ctx.warnings)
        if operations.is_live(record)
    ]
    return [
        _finding(
            "leftover-install",
            f"Install sandbox {name} was left over.",
            name,
            contract.Effect.REPAIRED,
        )
        for name in names
        if not any(json.dumps(name) in text for text in live)
    ]


def module_findings(ctx: contract.Context) -> list[contract.Finding]:
    """Run the ``CHECKS`` that other modules declare."""
    return [
        finding
        for checks in contract.declared("CHECKS")
        for check in checks
        for finding in check(ctx)
    ]


def global_findings(ctx: contract.Context) -> list[contract.Finding]:
    """Check global policy, settings, secrets and MCP servers. Changes nothing."""
    client = _client()
    rules = client.policy_rules(None)
    found = []
    if not any(sbx.is_default_deny(rule) for rule in rules):
        found.append(
            _finding("policy-deny-all", "The global network policy is not deny-all.")
        )
    if any(_global_allow(rule) for rule in rules):
        found.append(
            _finding("global-allow-rules", "The global policy has an allow rule.")
        )
    found += _forwarding(client)
    if client.secrets():
        found.append(_finding("stored-secrets", "sbx has stored secrets."))
    if client.mcp_servers():
        found.append(_finding("mcp-registered", "sbx has a registered MCP server."))
    return found + _leftovers(ctx, client)


def _surface(
    client: sbx.Sbx, name: str, seen: Mapping[str, Any]
) -> list[contract.Finding]:
    """Check mounts, ports and MCP servers. What cannot be seen fails."""
    found = []
    if seen.get("host_mounts") != [] or seen.get("runtime_mounts") != []:
        found.append(
            _finding("host-mount", f"Sandbox {name} may have a host mount.", name)
        )
    listed = [s.raw.get("ports") for s in client.ls() if s.name == name]
    if seen.get("ports") or any(listed):
        found.append(
            _finding("published-port", f"Sandbox {name} has a published port.", name)
        )
    if seen.get("mcp_servers") != []:
        found.append(
            _finding("mcp-server", f"Sandbox {name} may have an MCP server.", name)
        )
    return found


def _own_deny_missing(name: str, rules: list[dict[str, Any]]) -> list[contract.Finding]:
    if any(sbx.is_own_deny(rule, name) for rule in rules):
        return []
    return [
        _finding(
            "own-deny-rule",
            f"Sandbox {name} has no deny rule of its own.",
            name,
            contract.Effect.REPAIRED,
        )
    ]


def _added_by_cabin1(rule: Mapping[str, Any], kit: set[str]) -> bool:
    """Tell whether a rule of an install sandbox is one that cabin1 adds."""
    resources = set(rule["resources"])
    if rule["decision"] == "deny":
        return resources <= kit | {"**"}
    methods = set(rule.get("methods") or ())
    return (
        rule["resource_type"] == "http"
        and bool(methods)
        and methods <= _METHODS
        and set(rule.get("actions") or ()) <= _ACTIONS
        and bool(resources)
        and resources <= set(REGISTRY_HOSTS)
    )


def _rule_findings(client: sbx.Sbx, name: str, install: bool) -> list[contract.Finding]:
    rules = [r for r in client.policy_rules(name) if sbx.of_sandbox(r, name)]
    # Rules that cabin1 or sbx itself add are never taken for kit rules.
    kit = [
        rule
        for rule in client.policy_rules(name, source="kit")
        if rule["decision"] == "allow"
        and _network(rule)
        and (rule.get("provenance") or {}).get("created_via")
        not in ("added", "default")
    ]
    others = [r for r in rules if r not in kit and _network(r)]
    denied = {
        resource
        for rule in others
        if rule["decision"] == "deny" and "methods" not in rule
        for resource in rule["resources"]
    }
    found = []
    if "**" not in denied and any(not set(r["resources"]) <= denied for r in kit):
        found.append(
            _finding(
                "kit-allow-rules",
                f"A kit allow rule of sandbox {name} is not blocked.",
                name,
                contract.Effect.REPAIRED,
            )
        )
    if install:
        kit_resources = {resource for rule in kit for resource in rule["resources"]}
        if not all(_added_by_cabin1(rule, kit_resources) for rule in others):
            found.append(
                _finding(
                    "install-rules",
                    f"Install sandbox {name} has a rule that cabin1 did not add.",
                    name,
                )
            )
        return found
    if any(rule["decision"] != "deny" for rule in others):
        found.append(
            _finding("sandbox-allow-rules", f"Sandbox {name} has allow rules.", name)
        )
    return found + _own_deny_missing(name, rules)


def _gib(memory: Any) -> float | None:
    """Read a memory size such as ``4g``."""
    found = re.fullmatch(r"(\d+) ?([gm])(?:i?b)?", str(memory), re.IGNORECASE)
    if not found:
        return None
    return int(found.group(1)) / (1 if found.group(2).lower() == "g" else 1024)


def _fixed_at_creation(
    ctx: contract.Context, name: str, seen: Mapping[str, Any]
) -> list[contract.Finding]:
    """Check resource limits and image."""
    project = contract.project_of(name)
    record = None
    if project and name == contract.sandbox_name(project):
        record = state.load_project(project, ctx.warnings)
    if record:
        cpus, memory_gib = record["cpus"], record["memory_gib"]
    else:
        limits = state.load_limits()
        cpus, memory_gib = limits.cpus, limits.memory_gib
    found = []
    if seen.get("cpus") != cpus or _gib(seen.get("memory")) != memory_gib:
        found.append(
            _finding(
                "resources", f"Sandbox {name} has other CPU or memory limits.", name
            )
        )
    if seen.get("image_digest") != contract.image_pin().digest:
        found.append(
            _finding("image", f"Sandbox {name} does not use the pinned image.", name)
        )
    return found


def _socket(
    ctx: contract.Context, client: sbx.Sbx, name: str
) -> list[contract.Finding]:
    """Look for a forwarded SSH agent inside a running sandbox."""
    done = client.probe(name, ["printenv", "SSH_AUTH_SOCK"])
    if done is None:
        ctx.warn(f"Sandbox {name} did not answer; SSH_AUTH_SOCK was not checked.")
        return []
    if done.exit_code or not done.stdout.strip():
        return []
    return [
        _finding("ssh-agent-socket", f"Sandbox {name} has an SSH agent socket.", name)
    ]


def _missing(name: str) -> contract.Finding:
    return _finding(
        "sandbox-missing", f"Sandbox {name} is gone or cannot be loaded.", name
    )


def sandbox_findings(
    ctx: contract.Context, name: str, *, install: bool = False
) -> list[contract.Finding]:
    """Check one sandbox: rules, mounts, ports, MCP, resources, image."""
    client = _client()
    seen = client.inspect(name)
    if seen is None:
        return [_missing(name)]
    found = _surface(client, name, seen)
    found += _rule_findings(client, name, install)
    found += _fixed_at_creation(ctx, name, seen)
    if seen.get("state") == "running":
        found += _socket(ctx, client, name)
    return found


def exposed(
    ctx: contract.Context,  # pylint: disable=unused-argument  # as the other checks
    name: str,
    *,
    install: bool = False,
) -> list[contract.Finding]:
    """Return why running work in the sandbox has to stop at once."""
    client = _client()
    seen = client.inspect(name)
    if seen is None:
        return []
    found = _surface(client, name, seen) + _forwarding(client, name)
    if not install:
        found += _own_deny_missing(name, client.policy_rules(name))
    return found


def _project_findings(ctx: contract.Context, project: str) -> list[contract.Finding]:
    """Check the sandbox of a project, if its ID was recorded."""
    record = state.load_project(project, ctx.warnings)
    if record is None or record["sandbox_id"] is None:
        return []
    name = record["sandbox"]
    entry = next((s for s in _client().ls() if s.name == name), None)
    if entry is None:
        return [_missing(name)]
    if entry.id != record["sandbox_id"]:
        return [
            _finding(
                "sandbox-id", f"Sandbox {name} is not the one cabin1 created.", name
            )
        ]
    if record["stuck"] and entry.status != "stopped":
        return [_finding("sandbox-stuck", contract.stuck(name).message, name)]
    return sandbox_findings(ctx, name)


def require_ready(ctx: contract.Context, project: str | None) -> None:
    """Raise exit code 8 if a blocked check fails for this use.

    Findings that do not block are added to the warnings.
    """
    found = global_findings(ctx) + module_findings(ctx)
    if project is not None:
        found += _project_findings(ctx, project)
    blocking = []
    for finding in found:
        scope = finding.project or contract.project_of(finding.sandbox or "")
        if scope not in (None, project):
            continue
        if finding.effect is contract.Effect.BLOCKED:
            blocking.append(finding)
        else:
            ctx.warn(finding.message)
    if not blocking:
        return
    message = blocking[0].message
    if len(blocking) > 1:
        message = f"{message.rstrip('.')} (failed checks: {len(blocking)})."
    raise contract.CabinError(
        contract.Exit.REFUSED,
        message,
        next=contract.ASK_OWNER,
        data={
            "findings": [
                {"check": f.check, "message": f.message, "sandbox": f.sandbox}
                for f in blocking
            ]
        },
    )
