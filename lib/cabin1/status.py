"""``cabin1 status``, a read-only view (unit C10, design section 14).

The result has ``live`` (``ok`` or ``unknown``) and ``projects``. Other modules
add to a project's report by declaring ``REPORTS``.

Nothing here starts, stops or changes a sandbox, and no lock is waited for.
Records are read with the functions of the units that own them, so a damaged
file is renamed and reported as by every other command. ``drift_checked`` is
false where a part of the hardened defaults could not be looked at.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, TypeVar, cast

from cabin1 import contract, defaults, execute, operations, sbx, state, worker

_T = TypeVar("_T")

# How much of each long list the view shows.
_AUDIT_ENTRIES = 5
_NETWORK_ENTRIES = 50
_DAEMON_LINES = 20
# After this many sbx calls without an answer no more are made, so that a daemon
# that hangs cannot hold up the view once for every sandbox.
_SBX_FAILURES = 2
_TIME = "%Y-%m-%dT%H:%M:%SZ"
# What can go wrong when a record or an answer is read; the view goes on.
_UNREADABLE = (contract.CabinError, OSError)
_JOB_STATES = (contract.JobState.RUNNING.value, contract.JobState.LOST.value)
_JOB_FIELDS = (
    "id",
    "kind",
    "state",
    "created_at",
    "deadline_at",
    "ended_at",
    "message",
)
_BACKUP_FIELDS = {"created_at": str, "origin": str, "size": int}


def _why(error: BaseException) -> str:
    """Say in words why something could not be read."""
    if isinstance(error, contract.CabinError):
        return error.message
    return f"{type(error).__name__}: {error}"


def _limits(ctx: contract.Context) -> tuple[contract.Limits, bool]:
    """Return the limits and whether the owner configuration could be used."""
    try:
        # load_limits drops the warning about a damaged file, so read it first.
        state.read_record(contract.paths().config, ctx.warnings)
        return state.load_limits(), True
    except _UNREADABLE as error:
        ctx.warn(
            "The shipped limits are used and drift is not checked, because the "
            f"configuration cannot be used: {_why(error)}"
        )
    text = (contract.share_dir() / "limits.json").read_text("utf-8")
    return contract.Limits.from_json(json.loads(text)), False


# pylint: disable-next=too-few-public-methods  # one way to ask, and what it holds
class _Live:
    """What sbx says. It is only asked to read."""

    def __init__(self, ctx: contract.Context, limits: contract.Limits) -> None:
        self.ctx = ctx
        self.client = sbx.Sbx(limits)
        self.failures = 0
        self.boxes: dict[str, sbx.SandboxInfo] | None = None
        try:
            self.boxes = {box.name: box for box in self.client.ls()}
        except _UNREADABLE as error:
            ctx.warn(f"The live state is unknown: {_why(error)}")

    def ask(self, what: str, call: Callable[[], _T]) -> _T | None:
        """Return the answer, or None and a warning if there is none."""
        if self.boxes is None or self.failures >= _SBX_FAILURES:
            return None
        try:
            return call()
        except _UNREADABLE as error:
            self.ctx.warn(f"Not read, {what}: {_why(error)}")
            temporary = contract.Exit.TEMPORARY
            if isinstance(error, contract.CabinError) and error.code is temporary:
                self.failures += 1
                if self.failures == _SBX_FAILURES:
                    self.ctx.warn("sbx does not answer; it was not asked further.")
            return None


# --- Host records -----------------------------------------------------------


def _known_projects(ctx: contract.Context) -> list[str]:
    """Return the recorded projects and those with unfinished work."""
    found = set(state.list_projects())
    found.update(r["project"] for r in operations.unfinished(None, ctx.warnings))
    return sorted(found)


def _record(
    ctx: contract.Context, project: str
) -> tuple[contract.ProjectRecord | None, str | None]:
    """Return the project record, or why it cannot be read."""
    try:
        return state.load_project(project, ctx.warnings), None
    except _UNREADABLE as error:
        ctx.warn(_why(error))
        return None, _why(error)


def _jobs(ctx: contract.Context, project: str) -> list[dict[str, Any]]:
    """Return the running and lost jobs, oldest first."""
    folder = contract.paths().project(project) / "jobs"
    found = []
    # One by one, unlike worker.jobs: a damaged record must not hide the others.
    for path in folder.glob("*.json"):
        if not contract.valid_id(path.stem):
            continue
        try:
            record = worker.job(project, path.stem, ctx.warnings)
            if record is not None and record["state"] in _JOB_STATES:
                fields = cast("Mapping[str, Any]", record)
                found.append({name: fields[name] for name in _JOB_FIELDS})
        except (*_UNREADABLE, KeyError, TypeError) as error:
            ctx.warn(f"Job {path.stem} of {project} was not read: {_why(error)}")
    return sorted(found, key=lambda job: (str(job["created_at"]), str(job["id"])))


def _operations(ctx: contract.Context, project: str) -> list[dict[str, Any]]:
    """Return the unfinished operations, live and interrupted ones."""
    return [
        {
            "id": record["id"],
            "command": record["command"],
            "step": record.get("step"),
            "started_at": record.get("started_at"),
            "live": operations.is_live(record),
        }
        for record in operations.unfinished(project, ctx.warnings)
    ]


def _pending_stop(ctx: contract.Context, project: str) -> dict[str, str] | str | None:
    """Return the pending stop, None if there is none, or "unknown"."""
    try:
        stop = execute.pending_stop(project)
    except _UNREADABLE as error:
        ctx.warn(f"The pending stop of {project} is unknown: {_why(error)}")
        return contract.LIVE_UNKNOWN
    if stop is None:
        return None
    return {"reason": stop["reason"], "created_at": stop["created_at"]}


def _age_s(created_at: str) -> int | None:
    try:
        made = datetime.strptime(created_at, _TIME).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0, int(contract.clock().now() - made.timestamp()))


def _backup(ctx: contract.Context, project: str) -> dict[str, Any] | None:
    """Return the newest complete backup and its age."""
    paths = contract.paths()
    found: list[tuple[str, str, dict[str, Any]]] = []
    for path in (paths.project(project) / "backups").glob("*.json"):
        item = path.stem
        if not contract.valid_id(item):
            continue
        try:
            record = state.read_record(path, ctx.warnings)
        except _UNREADABLE as error:
            ctx.warn(f"Backup {item} of {project} was not read: {_why(error)}")
            continue
        if record is None:
            continue
        if not all(isinstance(record.get(k), t) for k, t in _BACKUP_FIELDS.items()):
            ctx.warn(f"The record of backup {item} of {project} is not valid.")
        elif not paths.backup(project, item).is_file():
            ctx.warn(f"Backup {item} of {project} has no file and is not counted.")
        else:
            found.append((record["created_at"], item, record))
    if not found:
        return None
    created_at, item, record = max(found, key=lambda entry: entry[:2])
    return {
        "id": item,
        "created_at": created_at,
        "age_s": _age_s(created_at),
        "origin": record["origin"],
        "size": record["size"],
    }


def _audit(ctx: contract.Context, project: str) -> list[dict[str, Any]]:
    """Return the last entries of the project in the audit log."""
    try:
        entries = state.read_audit(project, ctx.warnings)
    except _UNREADABLE as error:
        ctx.warn(f"The audit log was not read: {_why(error)}")
        return []
    return [
        {
            "ts": entry["ts"],
            "command": entry["command"],
            "exit_code": entry["exit_code"],
            "changed": entry["changed"],
        }
        for entry in entries[-_AUDIT_ENTRIES:]
    ]


def _add_reports(ctx: contract.Context, project: str, report: dict[str, Any]) -> None:
    """Add what the ``REPORTS`` of other modules know."""
    try:
        groups = contract.declared("REPORTS")
    except contract.CabinError as error:
        ctx.warn(f"The reports of other modules are missing: {error.message}")
        return
    for add in [add for group in groups for add in group]:
        try:
            extra = add(ctx, project)
        except _UNREADABLE as error:
            ctx.warn(f"A report about {project} is missing: {_why(error)}")
            continue
        clash = sorted(set(report) & set(extra))
        if clash:
            raise RuntimeError(f"a report replaces the fields {clash}")
        report.update(extra)


# --- Sandboxes --------------------------------------------------------------


def _blocked(check: str, message: str, name: str) -> contract.Finding:
    return contract.Finding(check, contract.Effect.BLOCKED, message, sandbox=name)


def _shown(finding: contract.Finding) -> dict[str, Any]:
    return {
        "check": finding.check,
        "effect": finding.effect.value,
        "message": finding.message,
        "sandbox": finding.sandbox,
    }


def _project_of(finding: contract.Finding) -> str | None:
    return finding.project or contract.project_of(finding.sandbox or "")


def _newest(ctx: contract.Context, log: Mapping[str, Any]) -> dict[str, Any]:
    """Cut the network log to its newest entries."""
    shown: dict[str, Any] = {}
    omitted = 0
    for kind in ("allowed", "blocked"):
        entries = log.get(kind) or []
        if not isinstance(entries, list):
            ctx.warn(f"The network log has no list of {kind} requests.")
            entries = []
        entries = sorted(
            entries,
            key=lambda e: str(e.get("last_seen")) if isinstance(e, dict) else "",
        )
        shown[kind] = entries[-_NETWORK_ENTRIES:]
        omitted += len(entries) - len(shown[kind])
    return {**shown, "omitted": omitted}


def _not_entered(
    name: str,
    record: contract.ProjectRecord | None,
    box: sbx.SandboxInfo | None,
) -> tuple[list[contract.Finding], bool] | None:
    """Say why a sandbox is not looked into, or None if it can be.

    Returns the findings and whether that already is the whole check.
    """
    ident = record["sandbox_id"] if record else None
    if box is None:
        if ident is None:
            return [], record is not None
        message = f"Sandbox {name} is gone or cannot be loaded."
        return [_blocked("sandbox-missing", message, name)], True
    if ident is None:
        check, message = "sandbox-id", f"Sandbox {name} has no recorded ID."
    elif box.id != ident:
        check = "sandbox-id"
        message = f"Sandbox {name} is not the one cabin1 created."
    elif record and record["stuck"] and box.status != "stopped":
        check, message = "sandbox-stuck", contract.stuck(name).message
    else:
        return None
    return [_blocked(check, message, name)], False


class _View:
    """One look at the host."""

    def __init__(self, ctx: contract.Context) -> None:
        self.ctx = ctx
        self.limits, self.configured = _limits(ctx)
        self.live = _Live(ctx, self.limits)
        self.findings, self.checked = self._host_findings()

    def _host_findings(self) -> tuple[list[contract.Finding], bool]:
        """Return the findings of the host checks and whether all of them ran."""
        if not self.configured:
            return [], False
        own = self.live.ask(
            "the host checks", lambda: defaults.global_findings(self.ctx)
        )
        more = self.live.ask(
            "the checks of other modules", lambda: defaults.module_findings(self.ctx)
        )
        return (own or []) + (more or []), own is not None and more is not None

    def _stale(self, record: contract.ProjectRecord) -> bool | None:
        """Tell whether image or settings differ from those of a new sandbox."""
        if record["image_digest"] != contract.image_pin().digest:
            return True
        if not self.configured:
            return None
        wanted = (self.limits.cpus, self.limits.memory_gib, self.limits.disk_gib)
        return (record["cpus"], record["memory_gib"], record["disk_gib"]) != wanted

    def _drift(
        self, name: str, record: contract.ProjectRecord | None
    ) -> tuple[list[contract.Finding], bool]:
        """Check the sandbox of one project; only one that cabin1 recorded."""
        if self.live.boxes is None:
            return [], False
        known = _not_entered(name, record, self.live.boxes.get(name))
        if known is not None:
            return known
        if not self.configured:
            return [], False
        found = self.live.ask(
            f"the checks of sandbox {name}",
            lambda: defaults.sandbox_findings(self.ctx, name),
        )
        return found or [], found is not None

    def _sandbox(
        self, name: str, record: contract.ProjectRecord | None
    ) -> dict[str, Any]:
        ident = record["sandbox_id"] if record else None
        box = None
        status = contract.LIVE_UNKNOWN
        if self.live.boxes is not None:
            box = self.live.boxes.get(name)
            status = box.status if box else "missing"
        ours = ident is not None and (box is None or box.id == ident)
        return {
            "name": name,
            "state": status,
            "recorded": ours,
            "stale": self._stale(record) if record and ours else None,
            "stuck": record["stuck"] if record else None,
        }

    def _network(self, sandbox: Mapping[str, Any]) -> dict[str, Any] | None:
        """Return the network log of a recorded sandbox that exists."""
        name = sandbox["name"]
        if not sandbox["recorded"] or name not in (self.live.boxes or {}):
            return None
        log = self.live.ask(
            f"the network log of {name}", lambda: self.live.client.policy_log(name)
        )
        return None if log is None else _newest(self.ctx, log)

    def helpers(self, project: str) -> list[dict[str, str]]:
        """Return the install and test sandboxes of a project."""
        return [
            {"name": name, "state": box.status}
            for name, box in sorted((self.live.boxes or {}).items())
            if contract.project_of(name) == project
            and name != contract.sandbox_name(project)
        ]

    def project(self, project: str) -> dict[str, Any]:
        """Return the report of one project."""
        ctx = self.ctx
        name = contract.sandbox_name(project)
        record, problem = _record(ctx, project)
        sandbox = self._sandbox(name, record)
        before = self.live.failures
        drift, checked = self._drift(name, record)
        # sbx did not answer about this sandbox: it is not asked a second time.
        silent = self.live.failures > before
        drift += [f for f in self.findings if _project_of(f) == project]
        report = {
            "project": project,
            "error": problem,
            "sandbox": sandbox,
            "helper_sandboxes": self.helpers(project),
            "drift": [_shown(finding) for finding in drift],
            "drift_checked": checked and self.checked,
            "jobs": _jobs(ctx, project),
            "operations": _operations(ctx, project),
            "pending_stop": _pending_stop(ctx, project),
            "last_install": record["last_install"] if record else None,
            "last_submit": record["last_submit"] if record else None,
            "backup": _backup(ctx, project),
            "audit": _audit(ctx, project),
            "network": None if silent else self._network(sandbox),
        }
        _add_reports(ctx, project, report)
        return report

    def host(self, reported: list[str], one: bool) -> dict[str, Any]:
        """Return what belongs to no reported project.

        With ``one``, only the host-wide findings are shown beside the project.
        """
        client = self.live.client
        others = [
            finding
            for finding in self.findings
            if _project_of(finding) not in reported
            and (not one or _project_of(finding) is None)
        ]
        unrecorded = [
            {"name": name, "state": box.status}
            for name, box in sorted((self.live.boxes or {}).items())
            if not one and contract.project_of(name) not in (None, *reported)
        ]
        return {
            "drift": [_shown(finding) for finding in others],
            "drift_checked": self.checked,
            "unrecorded_sandboxes": unrecorded,
            "disk": self.live.ask("the disk use", client.disk_usage),
            "daemon": {
                "status": self.live.ask("the daemon status", client.daemon_status),
                "log": self.live.ask(
                    "the daemon log", lambda: client.daemon_log(_DAEMON_LINES)
                ),
            },
        }


def project_report(ctx: contract.Context, project: str) -> dict[str, Any]:
    """Return what is known about one project without changing anything."""
    return _View(ctx).project(project)


def _status(ctx: contract.Context) -> dict[str, Any]:
    ctx.step("read")
    wanted = ctx.args.get("project")
    projects = _known_projects(ctx)
    if wanted is not None:
        if wanted not in projects:
            raise contract.CabinError(
                contract.Exit.NOT_FOUND,
                f"There is no project {wanted}.",
                next="cabin1 status --json",
            )
        projects = [wanted]
    view = _View(ctx)
    reports = [view.project(project) for project in projects]
    host = view.host(projects, wanted is not None)
    ctx.warnings[:] = dict.fromkeys(ctx.warnings)  # a file is read more than once
    live = contract.LIVE_UNKNOWN if view.live.boxes is None else "ok"
    return {"live": live, "projects": reports, **host}


COMMANDS = (
    contract.Command(
        name="status",
        handler=_status,
        lock=contract.Lock.NONE,
        steps=("read",),
        options=(contract.Option("--project", contract.Kind.PROJECT),),
        example=("--project", "t-1"),
        needs_sbx=False,
        needs_project=True,
    ),
)
