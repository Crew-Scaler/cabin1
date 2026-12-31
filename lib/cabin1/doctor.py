"""``cabin1 doctor`` (unit C5): checks, changes no settings.

Exit code 3 for a failed host requirement (design section 3), else 8 for a
blocked check (section 6). Repaired and warning findings are reported only.
What cannot be checked is listed in ``unchecked``, never passed in silence.

Missing publishing setup is a warning that names its command (design 13); it is
found from the files alone, without a key or a passphrase.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from cabin1 import contract, defaults, githubapp, operations, sbx, setup, state

# Checks whose failure is a missing prerequisite (exit code 3).
REQUIREMENTS = frozenset(
    "platform python-version git-version sbx-missing sbx-version sbx-sign-in "
    "owner-config disk-space".split()
)
_MACOS = 14
_PYTHON = (3, 12)
_GIB = 1024**3


@dataclass
class _Report:
    """What the checks found."""

    findings: list[contract.Finding] = field(default_factory=list)
    unchecked: list[dict[str, str]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=lambda: {"versions": {}})

    def add(
        self,
        check: str,
        message: str,
        effect: contract.Effect = contract.Effect.BLOCKED,
        name: str | None = None,
    ) -> None:
        """Add a finding, for a sandbox if ``name`` is given."""
        project = contract.project_of(name) if name else None
        self.findings.append(
            contract.Finding(check, effect, message, sandbox=name, project=project)
        )

    def warning(self, check: str, message: str, name: str | None = None) -> None:
        """Add a finding that is only reported."""
        self.add(check, message, contract.Effect.WARNING, name)

    def skip(self, check: str, reason: str) -> None:
        """Say that something was not checked."""
        self.unchecked.append({"check": check, "reason": reason})


def python_version() -> tuple[int, int, int]:
    """Return the version of the running Python."""
    return sys.version_info[:3]


def _host(report: _Report) -> None:
    """Check platform, Python and git."""
    versions = report.data["versions"]
    product = setup.run_tool(["/usr/bin/sw_vers", "-productVersion"])
    machine = setup.run_tool(["/usr/bin/uname", "-m"]).stdout.strip()
    release = product.stdout.strip() if product.returncode == 0 else ""
    major = re.match(r"\d+", release)
    versions.update(macos=release or None, machine=machine)
    if not major or int(major.group()) < _MACOS or machine != "arm64":
        report.add("platform", "cabin1 needs macOS 14 or later on Apple silicon.")
    python = python_version()
    versions["python"] = ".".join(map(str, python))
    if python[:2] < _PYTHON:
        report.add("python-version", "cabin1 needs Python 3.12 or later.")
    git = setup.which("git")
    done = setup.run_tool([git, "--version"]) if git else None
    if done is None or done.returncode != 0:
        report.add("git-version", "git is not installed or does not run.")
    else:
        versions["git"] = done.stdout.strip().removeprefix("git version ")


def _limits(ctx: contract.Context, report: _Report) -> tuple[contract.Limits, bool]:
    """Return the limits and whether the owner configuration can be used."""
    path = contract.share_dir() / "limits.json"
    shipped = contract.Limits.from_json(json.loads(path.read_text("utf-8")))
    try:
        limits = state.load_limits()
        config = state.read_record(contract.paths().config, ctx.warnings) or {}
    except contract.CabinError as error:
        report.add("owner-config", error.message)
        return shipped, False
    except OSError as error:
        report.add("owner-config", f"config.json cannot be read: {error.strerror}.")
        return shipped, False
    for name, value in config.get("limits", {}).items():
        base = getattr(shipped, name)
        looser = value < base if name == "min_free_disk_gib" else value > base
        if looser:
            report.warning(
                "looser-limit",
                f"The owner limit {name} is looser than the shipped {base} and has "
                "no effect.",
            )
    return limits, True


def _sbx(report: _Report, client: sbx.Sbx, policy: Mapping[str, Any]) -> bool:
    """Check that sbx is there, new enough and signed in."""
    if setup.which("sbx") is None:
        report.add("sbx-missing", "sbx is not installed or not on PATH.")
        return False
    minimum = policy["sbx"]["minimum_version"]
    tested = policy["sbx"]["tested_version"]
    try:
        version = client.version()
        report.data["versions"]["sbx"] = version
        if setup.version_tuple(version) < setup.version_tuple(minimum):
            report.add(
                "sbx-version",
                f"sbx {version} is older than the minimum {minimum}; only the owner "
                "updates it.",
            )
            return False
        if setup.version_tuple(version) > setup.version_tuple(tested):
            report.warning(
                "sbx-newer", f"sbx {version} is newer than the tested {tested}."
            )
        client.ls()  # succeeds only when signed in
    except contract.CabinError as error:
        if error.code is not contract.Exit.PREREQUISITE:
            raise
        report.add("sbx-sign-in", error.message)
        return False
    return True


def _look(
    ctx: contract.Context, report: _Report, name: str, install: bool = False
) -> list[contract.Finding]:
    """Check one sandbox; one that cannot be asked is listed as unchecked."""
    return defaults.sandbox_findings(
        ctx,
        name,
        install=install,
        unanswered=lambda reason: report.skip(
            "ssh-agent-socket", f"Sandbox {name} could not be asked: {reason}"
        ),
    )


def _project(ctx: contract.Context, report: _Report, project: str) -> None:
    """Check one recorded project; its problems block only that project."""
    try:
        # The checks of a work command for this project, without the global ones.
        record = state.load_project(project, ctx.warnings)
        report.findings += defaults.project_findings(
            ctx, record, look=lambda name: _look(ctx, report, name)
        )
    except contract.CabinError as error:
        if error.code is contract.Exit.TEMPORARY:
            raise
        report.add("project-state", error.message, name=contract.sandbox_name(project))


def _sandboxes(
    ctx: contract.Context, report: _Report, entries: list[sbx.SandboxInfo]
) -> None:
    """Check projects and helper sandboxes; report foreign ones.

    A project sandbox that was never recorded is for the check of ``create``. An
    install sandbox that no running work names is only what ``defaults`` said of
    it: one in no record is not cabin1's to probe (design 9).
    """
    spare = ("leftover-install", "unrecorded-install")
    leftovers = {f.sandbox for f in report.findings if f.check in spare}
    for project in state.list_projects():
        _project(ctx, report, project)
    for entry in entries:
        name = entry.name
        owner = contract.project_of(name)
        if owner is None:
            report.warning(
                "foreign-sandbox",
                f"Sandbox {name} is not one of cabin1; global settings apply to it.",
            )
        elif name != contract.sandbox_name(owner) and name not in leftovers:
            found = _look(ctx, report, name, sbx.is_install_name(name))
            # A helper sandbox may be deleted while it is being checked.
            report.findings += [f for f in found if f.check != "sandbox-missing"]


def _tool_problem(tool: str, wanted: Mapping[str, str], code: int, line: str) -> str:
    """Return what is wrong with the answer of a tool, or an empty text."""
    if code != 0:
        return f"{tool} is missing or does not run"
    if "contains" in wanted and wanted["contains"] not in line:
        return f"{tool} is not the {wanted['contains']} version"
    if "version" not in wanted:
        return ""
    found = re.search(r"\d+(?:\.\d+)+", line)
    if found is None:
        return f"{tool} reported no version"
    parts = wanted["version"].split(".")
    if found.group().split(".")[: len(parts)] != parts:
        return f"{tool} is {found.group()} and not {wanted['version']}"
    return ""


def _image_tools(
    report: _Report,
    client: sbx.Sbx,
    entries: list[sbx.SandboxInfo],
    wanted: Mapping[str, Mapping[str, str]],
) -> None:
    """Ask a running project sandbox for the versions of its tools.

    A project may change its own VM (design section 7), so a difference is a
    warning. No sandbox is started or created for this.
    """
    blocked = {
        f.sandbox for f in report.findings if f.effect is contract.Effect.BLOCKED
    }
    recorded = {contract.sandbox_name(p) for p in state.list_projects()}
    name = next(
        (
            e.name
            for e in entries
            if e.status == "running" and e.name in recorded - blocked
        ),
        None,
    )
    if name is None:
        report.skip("image-tools", "No project sandbox runs, and doctor starts none.")
        return
    for tool, expected in wanted.items():
        try:
            done = client.probe(name, [tool, "--version"])
        except contract.CabinError as error:
            report.skip("image-tools", f"Sandbox {name}: {error.message}")
            return
        if done is None:
            report.skip("image-tools", f"Sandbox {name} did not answer.")
            defaults.expired_probe(name)
            return
        line = done.stdout.decode("utf-8", "replace").split("\n", 1)[0]
        problem = _tool_problem(tool, expected, done.exit_code, line)
        if problem:
            report.warning("image-tools", f"In sandbox {name}, {problem}.", name)


def _disk(report: _Report, limits: contract.Limits) -> None:
    """Check the free space of the host."""
    folder = setup.user_folder()
    while not folder.exists():
        folder = folder.parent
    free = shutil.disk_usage(folder).free // _GIB
    report.data["disk"] = {"host_free_gib": free}
    least = limits.min_free_disk_gib
    if free < least:
        report.add(
            "disk-space", f"The host has {free} GiB free and needs at least {least}."
        )
    elif free < 2 * least:
        report.warning("disk-low", f"Disk space is getting low: {free} GiB free.")


def _runtime(
    ctx: contract.Context,
    report: _Report,
    client: sbx.Sbx,
    policy: Mapping[str, Any],
) -> None:
    """Check defaults, sandboxes and image; needs a usable sbx and config."""
    report.findings += defaults.global_findings(ctx)
    try:
        report.findings += defaults.module_findings(ctx)
    except contract.CabinError as error:
        if error.code is contract.Exit.TEMPORARY:
            raise
        report.add("check-failed", error.message)
    entries = client.ls()
    _sandboxes(ctx, report, entries)
    _image_tools(report, client, entries, policy["image_tools"])


def _records(ctx: contract.Context, report: _Report) -> None:
    """Report open operation records; nothing is settled."""
    listed = []
    for record in operations.unfinished(None, ctx.warnings):
        live = operations.is_live(record)
        project = record["project"]
        listed.append(
            {
                "project": project,
                "command": record["command"],
                "id": record["id"],
                "step": record.get("step"),
                "live": live,
            }
        )
        if not live:
            report.warning(
                "interrupted-operation",
                f"An interrupted {record['command']} of project {project} is open; "
                f"`cabin1 repair --project {project}` settles it.",
                contract.sandbox_name(project),
            )
    report.data["operations"] = listed


def _installed(ctx: contract.Context, report: _Report) -> None:
    """Warn if no cabin1 release is installed."""
    try:
        record = setup.install_record(ctx.warnings)
    except contract.CabinError:
        return  # the release check reports the record
    if record is None or "cabin1" not in record:
        report.warning(
            "release-not-installed",
            "cabin1 is not installed; `cabin1 setup` installs it.",
        )


def _examine(ctx: contract.Context) -> _Report:
    report = _Report()
    policy = setup.load_policy()
    _host(report)
    limits, config_usable = _limits(ctx, report)
    client = sbx.Sbx(limits)
    sbx_usable = _sbx(report, client, policy)
    if sbx_usable and config_usable:
        _runtime(ctx, report, client, policy)
    else:
        report.skip(
            "hardened-defaults",
            "Needs a usable sbx and owner configuration; see the findings.",
        )
        report.findings += setup.release_findings(ctx)
    report.skip(
        "skills-passthrough",
        "`sbx inspect` shows no skills setting; cabin1 creates sandboxes with "
        "`--skills off`.",
    )
    if sbx_usable:
        image = setup.image_state(client)
        report.data["image"] = image
        if not image["cached"]:
            report.warning(
                "image-not-cached",
                "The pinned image is not cached; the first create pulls it.",
            )
    _disk(report, limits)
    if sbx_usable:
        summaries = client.disk_usage().get("summaries") or []
        report.data["disk"]["sbx_bytes"] = sum(s.get("size", 0) for s in summaries)
    _records(ctx, report)
    _installed(ctx, report)
    report.findings += githubapp.publishing_findings(ctx.warnings)
    return report


def findings(ctx: contract.Context) -> list[contract.Finding]:
    """Run every check. ``ok`` is false only for blocked ones."""
    return _examine(ctx).findings


def _setup_helps(finding: contract.Finding) -> bool:
    """Tell whether ``setup`` can do something about a blocked check."""
    if finding.check == "ssh-agent-forwarding":
        return finding.sandbox is None
    if finding.check == "sbx-missing":
        return setup.release_for_host(setup.load_policy()) is not None
    if finding.check == "policy-deny-all":  # only an uninitialized policy
        return not sbx.Sbx(state.load_limits()).policy_rules(None)
    return False


def _doctor(ctx: contract.Context) -> dict[str, Any]:
    """Run the checks and say whether the host is ready."""
    ctx.step("check")
    report = _examine(ctx)
    blocked = []
    for finding in report.findings:
        if finding.effect is contract.Effect.BLOCKED:
            blocked.append(finding)
        else:
            ctx.warn(finding.message)
    data = {
        **report.data,
        "findings": [setup.finding_json(f) for f in report.findings],
        "unchecked": report.unchecked,
    }
    if not blocked:
        return data
    required = [f for f in blocked if f.check in REQUIREMENTS]
    message = (required or blocked)[0].message
    if len(blocked) > 1:
        message = f"{message.rstrip('.')} (failed checks: {len(blocked)})."
    fixable = all(_setup_helps(f) for f in blocked)
    raise contract.CabinError(
        contract.Exit.PREREQUISITE if required else contract.Exit.REFUSED,
        message,
        next="cabin1 setup --json" if fixable else contract.ASK_OWNER,
        data=data,
    )


COMMANDS = (
    contract.Command(
        name="doctor",
        handler=_doctor,
        lock=contract.Lock.NONE,
        steps=("check",),
        options=(),
        example=(),
    ),
)
