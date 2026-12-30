"""Checks of the hardened defaults (unit C3, design section 6).

Other modules add checks by declaring ``CHECKS``. A check blocks unless it is
listed as repaired or warning. No setting is changed here; the only command run
in a sandbox reads one environment variable, and only in a running one. If that
does not finish in time, a stop of a project sandbox is left pending.

The names in ``Finding.check``, by effect:

Blocked: ``policy-deny-all``, ``global-allow-rules``, ``ssh-agent-forwarding``,
``stored-secrets``, ``mcp-registered``, ``sandbox-allow-rules``,
``install-rules``, ``host-mount``, ``published-port``, ``mcp-server``,
``resources``, ``image``, ``ssh-agent-socket``, ``sandbox-missing``,
``sandbox-id``, ``sandbox-stuck``.

Repaired: ``own-deny-rule``, ``kit-allow-rules``, ``leftover-install``.

Warning: ``unrecorded-install``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from cabin1 import contract, operations, pending, sbx, state

# The only hosts an install sandbox may reach (design section 8).
REGISTRY_HOSTS = (
    "pypi.org:443",
    "files.pythonhosted.org:443",
    "registry.npmjs.org:443",
)
_METHODS = {"GET", "HEAD"}
_ACTIONS = {"http:request:get", "http:request:head"}
_FORWARDING = "ssh.agentForwardingEnabled"

kept_file = operations.kept_file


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
    """Report install sandboxes that no running operation names.

    One whose name cabin1 recorded is repaired. Any other is not cabin1's to
    touch (design section 9) and is only reported.
    """
    names = [s.name for s in client.ls() if sbx.is_install_name(s.name)]
    if not names:
        return []
    records = [
        (operations.is_live(r), json.dumps([r["sandbox"], r["data"]]))
        for r in operations.unfinished(None, ctx.warnings)
    ]
    found = []
    for name in names:
        naming = [live for live, text in records if json.dumps(name) in text]
        if any(naming):
            continue  # a running operation names it
        if naming or kept_file(name).is_file():
            check, effect = "leftover-install", contract.Effect.REPAIRED
            message = f"Install sandbox {name} was left over."
        else:
            check, effect = "unrecorded-install", contract.Effect.WARNING
            message = (
                f"Install sandbox {name} is in no record of cabin1; it is neither "
                "started nor removed, and the owner decides."
            )
        found.append(_finding(check, message, name, effect))
    return found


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


def _mcp_server_possible(client: sbx.Sbx, seen: Mapping[str, Any]) -> bool:
    """Tell whether an MCP server may be attached to the sandbox.

    ``inspect`` leaves ``mcp_servers`` out when it has no list: T-07 met this in a
    stopped sandbox after a daemon restart, and it was seen during creation. Only a
    stopped sandbox is let through then, and only while ``sbx mcp ls`` shows no
    registered server: ``start_checked`` looks again once it runs, and then the
    list has to be there. So a sandbox that kept running through a restart has to
    be stopped. Code in a sandbox that is not static could add a server itself.
    """
    if "mcp_servers" in seen:
        return bool(seen["mcp_servers"] != [])
    if seen.get("state") != "stopped" or seen.get("mcp_mode") not in (None, "static"):
        return True
    return bool(client.mcp_servers())


def _surface(
    client: sbx.Sbx, name: str, seen: Mapping[str, Any], *, running_work: bool = False
) -> list[contract.Finding]:
    """Check mounts, ports and MCP servers. What cannot be seen fails.

    For ``running_work``, an MCP registry that cannot be read is a finding and
    raises nothing, so that the work is stopped and the other findings are kept.
    """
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
    try:
        possible, problem = _mcp_server_possible(client, seen), ""
    except contract.CabinError as error:
        if not running_work:
            raise
        possible, problem = True, f" {error.message}"
    if possible:
        servers = seen.get("mcp_servers", "not reported")
        if isinstance(servers, list):
            servers = f"{len(servers)} listed"
        reported = (
            f"state {seen.get('state')}, mcp_gateway {seen.get('mcp_gateway')}, "
            f"mcp_mode {seen.get('mcp_mode', 'not reported')}, mcp_servers {servers}"
        )
        message = f"Sandbox {name} may have an MCP server (sbx inspect: {reported})."
        message += problem
        found.append(_finding("mcp-server", message, name))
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
    record = state.load_project(project, ctx.warnings) if project else None
    # A helper has the image of its project and the limits of the moment.
    if record and name == record["sandbox"]:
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
    # A project keeps the image it was made with, as long as that one is listed.
    pin = contract.image_pin()
    wanted = record["image_digest"] if record else pin.digest
    digest = seen.get("image_digest")
    if digest != wanted or not pin.lists(digest):
        found.append(
            _finding("image", f"Sandbox {name} does not use the pinned image.", name)
        )
    return found


def expired_probe(name: str) -> None:
    """Leave a stop pending for a probe that did not finish: it may still run."""
    project = contract.project_of(name)
    if project and name == contract.sandbox_name(project):
        pending.record_pending_stop(project, "A probe did not finish.")


def _socket(
    ctx: contract.Context,
    client: sbx.Sbx,
    name: str,
    unanswered: Callable[[str], None] | None,
) -> list[contract.Finding]:
    """Look for a forwarded SSH agent inside a running sandbox."""
    try:
        done = client.probe(name, ["printenv", "SSH_AUTH_SOCK"])
    except contract.CabinError as error:
        if unanswered is None:
            raise
        unanswered(error.message)
        return []
    if done is None:
        message = f"Sandbox {name} did not answer; SSH_AUTH_SOCK was not checked."
        ctx.warn(message)
        expired_probe(name)
        if unanswered:
            unanswered(message)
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
    ctx: contract.Context,
    name: str,
    *,
    install: bool = False,
    inside: bool = True,
    unanswered: Callable[[str], None] | None = None,
) -> list[contract.Finding]:
    """Check one sandbox: rules, mounts, ports, MCP, resources, image.

    Without ``inside`` nothing is run in the sandbox, so its SSH agent socket is
    not looked for: ``sbx exec`` can start a sandbox that is just stopping.
    ``unanswered`` is told why the socket was not looked at; without it, a probe
    that sbx cannot run raises.
    """
    client = _client()
    seen = client.inspect(name)
    if seen is None:
        return [_missing(name)]
    found = _surface(client, name, seen)
    found += _rule_findings(client, name, install)
    found += _fixed_at_creation(ctx, name, seen)
    if inside and seen.get("state") == "running":
        found += _socket(ctx, client, name, unanswered)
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
    found = _surface(client, name, seen, running_work=True)
    found += _forwarding(client, name)
    if not install:
        found += _own_deny_missing(name, client.policy_rules(name))
    return found


def project_findings(
    ctx: contract.Context,
    record: contract.ProjectRecord | None,
    *,
    listed: Mapping[str, sbx.SandboxInfo] | None = None,
    look: Callable[[str], list[contract.Finding]] | None = None,
) -> list[contract.Finding]:
    """Check the sandbox of a project, if its ID was recorded.

    A sandbox that is gone, another one or stuck is not looked into. ``listed``
    is a listing by name that was read already; ``look`` takes the place of
    ``sandbox_findings`` for a sandbox that can be looked into.
    """
    if record is None or record["sandbox_id"] is None:
        return []
    name = record["sandbox"]
    if listed is None:
        listed = {entry.name: entry for entry in _client().ls()}
    entry = listed.get(name)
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
    return look(name) if look else sandbox_findings(ctx, name)


def _require_version() -> None:
    """Raise exit code 3 if sbx is older than the minimum (design section 3)."""
    minimum = contract.load_policy()["sbx"]["minimum_version"]
    version = _client().version()
    if contract.version_tuple(version) < contract.version_tuple(minimum):
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"sbx {version} is older than the minimum {minimum}; only the owner "
            "updates it.",
            next=contract.ASK_OWNER,
        )


def require_ready(ctx: contract.Context, project: str | None) -> None:
    """Raise exit code 3 for a too old sbx, 8 if a blocked check fails for this use.

    Findings that do not block are added to the warnings.
    """
    if ctx.command.flag != "--update-sbx":  # it has to run with a too old sbx
        _require_version()
    found = global_findings(ctx) + module_findings(ctx)
    if project is not None:
        found += project_findings(ctx, state.load_project(project, ctx.warnings))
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
