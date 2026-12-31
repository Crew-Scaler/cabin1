"""``submit``: make a publish candidate of a project (unit P2, design 12).

A job of its own. It backs the project up, copies it out as a tar stream, has
``candidate`` build the candidate, scans it for credentials and runs its tests
in a fresh test sandbox, which gets its dependencies from an install sandbox
and is never online. It never changes the project. It prints the candidate hash,
which the owner approves.

Tests are those of ``python -m pytest``, or of ``unittest`` where pytest is not
installed, for a project with Python test files, and ``npm test`` for one with
such a script. Their result is part of the candidate; failing tests do not stop
it.

The secret scan reports of the base commit only the number of findings. The
lines that it found there are withheld from the diff and from test output.

The random name of a test sandbox is recorded in ``tests/NAME.json`` of the
project before it is created, so that a later submit deletes one that is left.
"""

# The job with its recovery; what they share is not worth two modules.
# pylint: disable=too-many-lines
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import posixpath
import re
import secrets
import shlex
import tarfile
import tempfile
import threading
import tomllib
from collections.abc import Collection, Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, cast

from cabin1 import (
    candidate,
    contract,
    create,
    defaults,
    execute,
    install,
    jobrecords,
    jobs,
    lockfile,
    locks,
    manifest,
    operations,
    packages,
    recovery,
    remove,
    repos,
    sbx,
    scan,
    seed,
    state,
    watchdog,
    worker,
)

_TASK = "submit"
STEPS = (
    "backup",
    "export",
    "check",
    "sandbox",
    "dependencies",
    "tests",
    "delete",
    "save",
)
_MESSAGE_MOST = 65_536
_TITLE_MOST = 256
# The end of each stream of a test run that the candidate keeps.
_OUTPUT_KEPT = 20_000
# How long the fetch for the target branch may take.
_FETCH_S = 120
_WITHHELD = "[withheld: it holds a credential]"
_KEY = "PRIVATE KEY"
_KEY_END = "-----END "
_HUNK = re.compile(r"\A(@@[^@]*@@) (.*)\Z")
_TEST_FILE = re.compile(r"(?:\A|/)(?:test_[^/]*|[^/]*_test)\.py\Z")
_NO_DATES = ("package-lock.json", "npm-shrinkwrap.json", "requirements.txt")
_GITLINK = "160000"
_LINK = "120000"

# Pack the project folder without the excluded folders. What they hold of the
# base commit stays as it is there (design 10).
_EXPORT = """
import json, sys, tarfile

excluded = set(json.loads(sys.argv[2]))


def keep(member):
    if member.isdir() and member.name.rsplit("/", 1)[-1] in excluded:
        return None
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


with tarfile.open(
    fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT
) as archive:
    archive.add(".", filter=keep)
"""
# Write the files of the candidate into the empty test sandbox, links last.
_UNPACK = """
import os, shutil, sys, tarfile

links = []
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
    for member in archive:
        parent = os.path.dirname(member.name)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if member.issym():
            links.append((member.linkname, member.name))
            continue
        with open(member.name, "xb") as handle:
            shutil.copyfileobj(archive.extractfile(member), handle)
        os.chmod(member.name, member.mode)
for target, name in links:
    os.symlink(target, name)
while sys.stdin.buffer.read(1 << 20):
    pass
"""
# Move the package folders into place; a file of the candidate stays.
_MERGE = """
import json, os, sys

spec = json.loads(sys.argv[1])


def move(source, target):
    if not os.path.lexists(target):
        os.rename(source, target)
    elif all(os.path.isdir(p) and not os.path.islink(p) for p in (source, target)):
        for name in os.listdir(source):
            move(os.path.join(source, name), os.path.join(target, name))


for folder in spec["folders"]:
    source = os.path.join(spec["stage"], folder)
    if os.path.isdir(source):
        os.makedirs(os.path.dirname(folder) or ".", exist_ok=True)
        move(source, folder)
"""


def _again(args: Mapping[str, Any]) -> str:
    """Return the command that repeats this submit."""
    words = ["cabin1", "submit", "--project", args["project"], "--repo", args["repo"]]
    for flag, name in (("--message", "message"), ("--title", "title")):
        text = args.get(name)
        # A text with a credential is not written out again.
        if text is not None and not scan.scan(name, text):
            words += [flag, text]
    return shlex.join([*words, "--json"])


def _temporary(message: str, args: Mapping[str, Any]) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.TEMPORARY, message, next=_again(args), retryable=True
    )


def _timeout(args: Mapping[str, Any]) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.TIMEOUT, "The submit reached its deadline.", next=_again(args)
    )


class _Ended(contract.CabinError):
    """The job has to end; no part of the candidate says why."""


# --- What is never shown -------------------------------------------------------


def _hit_lines(lines: list[str], number: int) -> range:
    """Return the line numbers of a finding: all lines of a private key."""
    end = number
    if _KEY in lines[number - 1]:
        # pylint: disable-next=protected-access  # where the scan ends a key
        end = scan._block_end(lines, number)
    return range(number, end + 1)


def _secret_lines(content: bytes, hits: Sequence[scan.Hit]) -> set[str]:
    """Return the lines of a file of the base commit that must not be shown."""
    lines = content.decode("utf-8", "replace").split("\n")
    found = {
        lines[number - 1].rstrip("\r")
        for hit in hits
        if 0 < hit.line <= len(lines)  # 0 is the name of the file
        for number in _hit_lines(lines, hit.line)
    }
    return {line for line in found if line.strip()}


def _masked(text: str, withheld: Collection[str], prefix: int = 0) -> str:
    """Withhold the lines of a text that hold a credential.

    ``withheld`` are lines that must not appear, and ``prefix`` is 1 for a diff,
    whose lines begin with a mark.
    """
    lines = text.split("\n")
    bodies = [line[prefix:] for line in lines]
    found: set[int] = set()
    for hit in scan.scan("output", "\n".join(bodies)):
        found.update(_hit_lines(bodies, hit.line))
    for number, line in enumerate(lines, 1):
        hidden = number in found or bodies[number - 1].rstrip("\r") in withheld
        # Git repeats an earlier line of the file in a hunk header, cut short.
        hunk = _HUNK.match(line) if prefix else None
        if hunk:
            context = hunk[2].strip()
            if hidden or any(context in one for one in withheld):
                lines[number - 1] = f"{hunk[1]} {_WITHHELD}"
        elif hidden:
            lines[number - 1] = line[:prefix] + _WITHHELD
    return "\n".join(lines)


def _shown(path: str) -> str:
    """Return a file name without a credential that it holds."""
    hits = scan.scan(path, "")
    return hits[0].file if hits else path


# --- The cooldown --------------------------------------------------------------


def _upload_times(package: Mapping[str, Any]) -> Iterator[datetime]:
    wheels = package.get("wheels")
    files = [package.get("sdist"), *(wheels if isinstance(wheels, list) else [])]
    for one in files:
        value = one.get("upload-time") if isinstance(one, dict) else None
        with contextlib.suppress(ValueError):
            if isinstance(value, str):
                value = datetime.fromisoformat(value)
            if isinstance(value, datetime):
                yield value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cooldown(found: candidate.Candidate, warnings: list[str]) -> dict[str, Any]:
    """Return the lockfile entries published within the cooldown (design 8).

    Only ``uv.lock`` names publish dates; the other files are listed.
    """
    files = [item for item in found.items if item.mode.startswith("100")]
    now = datetime.fromtimestamp(contract.clock().now(), timezone.utc)
    cutoff = now - timedelta(days=lockfile.COOLDOWN_DAYS)
    entries: list[dict[str, str]] = []
    with candidate.blobs(found) as read:
        for item in files:
            if posixpath.basename(item.path) != "uv.lock":
                continue
            try:
                packaged = tomllib.loads(read(item.blob).decode("utf-8")).get("package")
            except (ValueError, RecursionError):
                warnings.append(f"{_shown(item.path)} could not be read for dates.")
                continue
            for package in packaged if isinstance(packaged, list) else []:
                if not isinstance(package, dict):
                    continue
                newest = max(_upload_times(package), default=None)
                if newest is not None and newest > cutoff:
                    entries.append(
                        {
                            "lockfile": _shown(item.path),
                            "name": str(package.get("name")),
                            "version": str(package.get("version")),
                            "published": newest.isoformat(),
                        }
                    )
    if entries:
        warnings.append(
            f"Lockfile entries published within the cooldown of "
            f"{lockfile.COOLDOWN_DAYS} days: {len(entries)}."
        )
    return {
        "days": lockfile.COOLDOWN_DAYS,
        "entries": entries,
        "no_dates": [
            _shown(item.path)
            for item in files
            if posixpath.basename(item.path) in _NO_DATES
        ],
    }


# --- The candidate -------------------------------------------------------------


def _target(ctx: contract.Context, seeded: manifest.Manifest, timeout_s: int) -> str:
    """Return the branch that the pull request targets (design 12 point 1).

    It is the seeded branch, or the default branch if the project was seeded
    from a tag or commit.
    """
    repo = repos.lookup(seeded.repo, ctx.warnings)
    name = seeded.ref.removeprefix("refs/heads/")
    default = repo.branch
    fetched = True
    try:
        default = repos.fetch(repo, None, timeout_s)["ref"]
    except contract.CabinError as error:
        if error.code is not contract.Exit.NOT_FOUND:  # no default branch
            fetched = False
            ctx.warn(
                "cabin1 could not check whether the target branch moved: "
                f"{error.message}"
            )
    # pylint: disable-next=protected-access  # looks only in the mirror
    now = repos._commit_of(repo.name, f"refs/heads/{name}", timeout_s)
    if now is not None:
        if fetched and now != seeded.commit:
            ctx.warn(
                f"The target branch {name} has moved on since seeding; the pull "
                "request is still made from the seeded commit."
            )
        _require_base(seeded, name, timeout_s)
        return name
    if default is None:
        raise contract.CabinError(
            contract.Exit.NOT_FOUND,
            f"There is no branch {seeded.ref}, and repository {repo.name} has no "
            "default branch to target.",
            next=contract.ASK_OWNER,
        )
    default = default.removeprefix("refs/heads/")
    ctx.warn(
        f"There is no branch {seeded.ref} to target; the pull request targets the "
        f"default branch {default}."
    )
    _require_base(seeded, default, timeout_s)
    return default


def _require_base(seeded: manifest.Manifest, branch: str, timeout_s: int) -> None:
    """Refuse a base commit that the target branch does not hold.

    A pull request brings every commit that its target lacks, and ``approve``
    shows only what changed since the base commit (design 13).
    """
    if repos.on_branch(seeded.repo, seeded.commit, branch, timeout_s):
        return
    raise contract.CabinError(
        contract.Exit.REFUSED,
        f"The base commit {seeded.commit[:12]} is not on branch {branch}, so the "
        "pull request would also hold commits that `approve` does not show. Seed "
        f"the project from {branch}, or have those commits merged first.",
        next=contract.ASK_OWNER,
    )


def _proposal(args: Mapping[str, Any], commit: str, branch: str) -> candidate.Proposal:
    """Return the texts of the commit and pull request."""
    project = args["project"]
    given = args.get("message")
    if given is None:
        given = f"Changes from cabin1 project {project}"
    message = given.replace("\r\n", "\n").strip()
    first, _, rest = message.partition("\n")
    title = (args.get("title") or first).strip()[:_TITLE_MOST]
    body = rest.strip() or f"Made with cabin1 in project {project}, from {commit}."
    return candidate.Proposal(branch, message, title, body)


def _refuse_credentials(found: candidate.Candidate) -> None:
    """Refuse a credential in what the change adds or in its texts."""
    hits: list[scan.Hit] = []
    for one in candidate.changed_files(found):
        hits += scan.new_hits(
            one.path, one.content, one.new_lines, new_name=one.status == "added"
        )
    proposal = found.proposal
    for name, text in (
        ("commit message", proposal.message),
        ("pull request title", proposal.title),
        ("pull request text", proposal.body),
    ):
        hits += scan.scan(name, text)
    if hits:
        candidate.remove(found.project, found.digest)
        scan.refuse(hits)


def _report(
    ctx: contract.Context,
    found: candidate.Candidate,
    withheld: Collection[str],
    limit: int,
) -> dict[str, Any]:
    """Return what submit prints of a candidate (design 12 point 8)."""
    diff = _masked(candidate.diff(found), withheld, prefix=1)
    cut = len(diff.encode("utf-8", "replace")) > limit
    if cut:
        diff, _ = contract.cap_output(diff.encode("utf-8", "replace"), limit)
        ctx.warn("The diff is cut here; approve shows all of it to the owner.")
    proposal = found.proposal
    return {
        "candidate": found.digest,
        "repo": found.repo,
        "base_commit": found.commit,
        "target_branch": proposal.branch,
        "commit_message": proposal.message,
        "pull_request_title": proposal.title,
        "pull_request_body": proposal.body,
        "changes": [
            {"path": _shown(one.path), "status": one.status} for one in found.changes
        ],
        "diff": diff,
        "diff_truncated": cut,
        "ignored": [_shown(path) for path in found.ignored],
        "skipped": [
            {"path": _shown(item.path), "reason": item.skipped}
            for item in found.items
            if item.skipped
        ],
        "left_out": [{"path": _shown(path), "reason": why} for path, why in found.kept],
        "highlighted": [_shown(path) for path in found.highlighted],
        "hidden_characters": [
            {**dataclasses.asdict(one), "where": _shown(one.where)}
            for one in candidate.hidden_characters(found)
        ],
        "cooldown": _cooldown(found, ctx.warnings),
        "next": contract.ASK_OWNER,
    }


# --- The dependencies of the test sandbox --------------------------------------


# It reuses the steps of install; its state is that of one install.
# pylint: disable-next=protected-access,too-many-public-methods
class _Dependencies(install._Install):
    """The install sandbox of one test sandbox.

    ``sandbox`` is the test sandbox, which holds the candidate, where those of
    ``install`` is the project sandbox.
    """

    def check(self) -> None:
        try:
            super().check()
        except contract.CabinError as error:
            raise _Ended(
                error.code,
                error.message.replace("The install ", "The submit "),
                next=_again(self.ctx.args),
                retryable=error.retryable,
            ) from error

    def make_install_sandbox(self, operation: operations.Operation) -> None:
        """Start the watchdog, create the install sandbox and set its rules."""
        operation.note(install=self.name)
        operations.keep_name(self.ctx, self.name)
        self.guard = watchdog.start(
            self.project, self.name, self.record["id"], self.deadline
        )
        self.check()  # the watchdog has looked at the policy
        self.guard.creating()
        self.unconfirmed = True
        create.create_sandbox(
            self.ctx, self.name, self.project, contract.SandboxKind.INSTALL
        )
        self.guard.created()
        self.unconfirmed = False

    def provide(self, operation: operations.Operation) -> dict[str, Any]:
        """Put the dependencies of the candidate into the test sandbox.

        Return ``status`` (installed, none or failed), the package managers and
        why it failed. What keeps the sandboxes from being made is raised.
        """
        found: dict[str, Any] = {"status": "none", "managers": []}
        try:
            files = self.export()
            scan.require_clean(sorted(files.items()))
            # pylint: disable-next=protected-access
            plan = install._plan(files, {"project": self.project}, self.ctx)
        except _Ended:
            raise
        except contract.CabinError as error:
            if error.code in (contract.Exit.TEMPORARY, contract.Exit.CUT_OFF):
                raise  # sbx failed; the candidate is not at fault
            return {**found, "status": "failed", "message": error.message}
        if not plan.managers:
            return found
        found["managers"] = list(plan.managers)
        try:
            self.make_install_sandbox(operation)
            self.add_rules(plan)
            try:
                self.fill(operation, plan, files)
            except _Ended:
                raise
            except contract.CabinError as error:
                return {**found, "status": "failed", "message": error.message}
        finally:
            self.delete_sandbox()
        return {**found, "status": "installed"}

    def fill(
        self,
        operation: operations.Operation,
        plan: Any,
        files: Mapping[str, bytes],
    ) -> None:
        """Install in the install sandbox and move the packages over."""
        self.send(self.name, files)
        self.install_packages(plan, files)
        folders = self.folders(plan, files)
        self.stage = f"../.cabin1-install-{operation.id}"
        self.stream(folders, self.limits.disk_gib)
        spec = json.dumps({"stage": self.stage, "folders": folders})
        done = self.run(self.sandbox, ["python3", "-I", "-c", _MERGE, spec])
        execute.require_success(done, _again(self.ctx.args), _again(self.ctx.args))


# --- The job -------------------------------------------------------------------


def _test_names(project: str) -> re.Pattern[str]:
    return re.compile(rf"cabin1-{re.escape(project)}\.test-[a-z0-9]{{1,16}}")


def _leftover(project: str, name: str) -> Path:
    return contract.paths().project(project) / "tests" / f"{name}.json"


def _remove_test(
    ctx: contract.Context, client: sbx.Sbx, project: str, name: str, made: bool = True
) -> str | None:
    """Delete a test sandbox and its record; say why if it is still there.

    Without ``made`` its create was not confirmed: the record stays if nothing
    is listed, as the sandbox may still appear.
    """
    if operations.sandbox_entry(client, name) is None:
        if made:
            state.delete_record(_leftover(project, name))
        return None
    ctx.changing()
    try:
        client.remove(name)
    except contract.CabinError as error:
        problem = f"Test sandbox {name} could not be deleted: {error.message}"
        try:
            operations.stop_sandbox(ctx, name)
        except contract.CabinError as stopping:
            problem = f"{problem} {stopping.message}"
        return f"{problem} A later submit tries again."
    ctx.did_change()
    state.delete_record(_leftover(project, name))
    return None


def _sweep_tests(ctx: contract.Context, client: sbx.Sbx, project: str) -> list[str]:
    """Delete the test sandboxes that an earlier submit left."""
    done = []
    names = _test_names(project)
    for path in sorted((contract.paths().project(project) / "tests").glob("*.json")):
        if not names.fullmatch(path.stem):
            continue
        there = operations.sandbox_entry(client, path.stem) is not None
        problem = _remove_test(ctx, client, project, path.stem)
        if problem:
            done.append(problem)
        elif there:
            done.append(f"Leftover test sandbox {path.stem} was deleted.")
    return done


# The state and the steps of one submit.
# pylint: disable-next=too-many-instance-attributes,too-many-public-methods
class _Submit:
    """One submit, as the worker carries it out."""

    def __init__(self, ctx: contract.Context, record: contract.JobRecord) -> None:
        self.ctx = ctx
        self.record = record
        self.project = record["project"]
        self.sandbox = contract.sandbox_name(self.project)
        self.box = contract.helper_name(
            self.project, contract.SandboxKind.TEST, secrets.token_hex(4)
        )
        self.limits = state.load_limits()
        self.client = sbx.Sbx(self.limits)
        started = record["started_awake"] or contract.clock().awake()
        self.deadline = contract.Deadline(started + record["timeout_s"])
        self.base_findings = 0
        self.withheld: set[str] = set()
        self.unconfirmed = False  # ``sbx create`` may still make the sandbox
        self.exposed = ""  # why the test sandbox was found exposed
        self.next_look = contract.Deadline.after(self.limits.check_interval_s)

    # --- What ends it from outside -----------------------------------------

    def ended(self) -> bool:
        """Tell whether the job was asked or made to end."""
        path = contract.paths().job(self.project, self.record["id"])
        return bool(self.record.get("stopped")) or any(
            jobrecords.side_file(path, suffix).exists()
            for suffix in (".cancel", ".lost")
        )

    def check(self) -> None:
        """Raise if the submit has to end now."""
        if self.deadline.expired():
            raise _timeout(self.ctx.args)
        if self.ended():
            raise _temporary(
                "The submit was ended before it was finished.", self.ctx.args
            )

    def left(self) -> int:
        """Return the time limit for one command.

        It leaves time to delete the sandboxes before the job's deadline.
        """
        return max(1, int(self.deadline.remaining()) - self.limits.stop_timeout_s)

    @contextlib.contextmanager
    def watched(self) -> Iterator[None]:
        """Delete the test sandbox at once if the job ends or it is exposed."""
        over = threading.Event()

        def watch() -> None:
            while not over.wait(jobrecords.POLL_S):
                if self.next_look.expired():
                    interval = self.limits.check_interval_s
                    self.next_look = contract.Deadline.after(interval)
                    self.exposed = self.exposure()
                if self.exposed or self.ended():
                    with contextlib.suppress(contract.CabinError):
                        self.client.remove(self.box)
                    return

        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        try:
            yield
        finally:
            over.set()
            thread.join()

    def exposure(self) -> str:
        """Repeat the exposure check of design 6 on the test sandbox."""
        try:
            findings = defaults.exposed(self.ctx, self.box)
        except contract.CabinError as error:
            return f"it could not be checked: {error.message}"
        return " ".join(finding.message for finding in findings)

    def require_unexposed(self) -> None:
        """Refuse what an exposed test sandbox did."""
        if self.exposed:
            raise contract.CabinError(
                contract.Exit.REFUSED,
                f"The test sandbox was exposed: {self.exposed}",
                next=contract.ASK_OWNER,
            )

    def run_inside(
        self, argv: Sequence[str], stdin: BinaryIO | None = None
    ) -> sbx.Completed:
        """Run a command in the test sandbox, unless the job ended."""
        self.check()
        try:
            with self.watched():
                done = execute.run_inside(
                    self.ctx, self.box, argv, self.left(), stdin=stdin
                )
        except contract.CabinError:
            self.check()  # a deleted sandbox explains it
            self.require_unexposed()
            raise
        self.check()
        self.require_unexposed()
        return done

    def succeed(self, done: sbx.Completed) -> None:
        """Raise if a step of cabin1 in the test sandbox failed."""
        again = _again(self.ctx.args)
        execute.require_success(done, again, again)

    # --- The project --------------------------------------------------------

    def running(self) -> list[str]:
        """Return the sandboxes that take a place, stuck ones included."""
        return [box.name for box in self.client.ls() if box.status != "stopped"]

    @contextlib.contextmanager
    def places(self, names: Sequence[str]) -> Iterator[None]:
        """Reserve a place for each of these sandboxes."""
        wait = self.ctx.args.get("wait")
        with locks.places(
            names,
            self.limits.max_running,
            self.running,
            self.limits.lock_wait_s if wait is None else wait,
        ):
            yield

    def count(self, seeded: manifest.Manifest) -> None:
        """Count the credentials of the base commit; keep only where they are."""
        for path, content in candidate.base_files(seeded.repo, seeded.commit):
            hits = scan.scan(path, content)
            if hits:
                self.base_findings += len(hits)
                self.withheld |= _secret_lines(content, hits)
        if self.base_findings:
            self.ctx.warn(
                f"The base commit holds {self.base_findings} credential findings; "
                "their values are not shown."
            )

    def backup(self) -> None:
        """Back the project up; a failure only warns (design 10)."""
        try:
            remove.verified_backup(self.ctx, self.project, "automatic")
        except contract.CabinError as error:
            self.check()
            self.ctx.warn(
                "The backup before submit failed, and submit goes on, as it does "
                f"not change the project: {error.message}"
            )

    def export(self, into: BinaryIO) -> None:
        """Copy the project out as a tar stream."""
        recovery.start_checked(self.ctx, self.project, False)
        before = self.ctx.changed
        argv = ["python3", "-I", "-c", _EXPORT, "cabin1-submit-export"]
        argv.append(json.dumps(manifest.excluded_names()))
        held = cast(BinaryIO, sbx.Capped(into, self.limits.copy_out_max_bytes))
        try:
            done = execute.run_inside(
                self.ctx, self.sandbox, argv, self.left(), stdout=held
            )
        except sbx.TooMuch as error:
            raise contract.CabinError(
                contract.Exit.REFUSED,
                "The project is larger than what cabin1 copies out of a sandbox.",
                next=contract.ASK_OWNER,
            ) from error
        look = execute.look(self.project)
        execute.require_success(done, look, look)
        self.ctx.changed = before  # the project was only read
        into.seek(0)

    def stop_project(self) -> None:
        """Leave the project sandbox stopped."""
        try:
            if not recovery.stop_sandbox(self.ctx, self.sandbox):
                self.ctx.warn(contract.stuck(self.sandbox).message)
        except contract.CabinError as error:
            self.ctx.warn(error.message)

    def build(
        self, operation: operations.Operation, seeded: manifest.Manifest
    ) -> candidate.Candidate:
        """Back up, copy the project out and build the candidate from it."""
        operation.step("backup")
        self.check()
        self.backup()
        operation.step("export")
        self.check()
        with tempfile.TemporaryFile() as held:
            with self.places([self.sandbox]):
                try:
                    self.export(held)
                finally:
                    self.stop_project()
            operation.step("check")
            self.check()
            branch = _target(self.ctx, seeded, min(_FETCH_S, self.left()))
            proposal = _proposal(self.ctx.args, seeded.commit, branch)
            built = candidate.build(
                self.project, seeded, held, proposal, self.ctx.warnings
            )
        _refuse_credentials(built)
        return built

    # --- The test sandbox ---------------------------------------------------

    def fill_test(self, built: candidate.Candidate) -> None:
        """Write the files of the candidate into the test sandbox."""
        with tempfile.TemporaryFile() as data:
            with tarfile.open(fileobj=data, mode="w") as archive:
                with candidate.blobs(built) as read:
                    for item in built.items:
                        if item.mode == _GITLINK:
                            continue
                        member = tarfile.TarInfo(item.path)
                        content = read(item.blob)
                        if item.mode == _LINK:
                            member.type = tarfile.SYMTYPE
                            member.linkname = content.decode("utf-8", "surrogateescape")
                            archive.addfile(member)
                            continue
                        member.size = len(content)
                        member.mode = 0o755 if int(item.mode, 8) & 0o111 else 0o644
                        archive.addfile(member, io.BytesIO(content))
            data.seek(0)
            self.succeed(self.run_inside(["python3", "-I", "-c", _UNPACK], stdin=data))

    def make_test(
        self, operation: operations.Operation, built: candidate.Candidate
    ) -> None:
        """Create the test sandbox, check it and fill it."""
        operation.note(test=self.box)
        state.write_record(
            _leftover(self.project, self.box),
            {"format": contract.FORMAT, "sandbox": self.box, "job": self.record["id"]},
        )
        self.check()
        self.unconfirmed = True
        create.create_sandbox(
            self.ctx, self.box, self.project, contract.SandboxKind.TEST
        )
        self.unconfirmed = False
        for finding in defaults.sandbox_findings(self.ctx, self.box):
            # Also what could be repaired: it is new, and untrusted code runs in it.
            if finding.effect is not contract.Effect.WARNING:
                raise contract.CabinError(
                    contract.Exit.REFUSED, finding.message, next=contract.ASK_OWNER
                )
        self.fill_test(built)

    def delete_test(self) -> None:
        """Delete the test sandbox, if one was recorded."""
        if not _leftover(self.project, self.box).exists():
            return
        try:
            problem = _remove_test(
                self.ctx,
                self.client,
                self.project,
                self.box,
                made=not self.unconfirmed,
            )
        except contract.CabinError as error:
            problem = f"Test sandbox {self.box} was not deleted: {error.message}"
        if problem:
            self.ctx.warn(problem)

    def commands(
        self, python: bool, npm: bool, managers: Collection[str]
    ) -> list[list[str]]:
        """Return the test commands of the candidate."""
        found = []
        if python and {"uv", "pip"} & set(managers):
            probe = self.run_inside(["test", "-x", ".venv/bin/pytest"])
            runner = ["pytest"] if probe.exit_code == 0 else ["unittest", "discover"]
            found.append([".venv/bin/python", "-m", *runner])
        elif python:
            found.append(["python3", "-m", "unittest", "discover"])
        if npm:
            found.append(["npm", "test"])
        return found

    def run_test(self, argv: Sequence[str]) -> dict[str, Any]:
        """Run one test command and return what it said."""
        done = self.run_inside(argv)
        if done.timed_out:
            status = "timed_out"
        elif done.exit_code == 0:
            status = "passed"
        elif done.exit_code == 5 and argv[0] != "npm":  # pytest and unittest
            status = "not_found"
        else:
            status = "failed"
        result = {
            "command": list(argv),
            "exit_code": done.exit_code,
            "status": status,
            "truncated": done.truncated,
        }
        for stream, data in (("stdout", done.stdout), ("stderr", done.stderr)):
            text = _masked(data.decode("utf-8", "replace"), self.withheld)
            result["truncated"] = result["truncated"] or len(text) > _OUTPUT_KEPT
            result[stream] = contract.clean_text(text[-_OUTPUT_KEPT:])
        return result

    def wanted(self, built: candidate.Candidate) -> tuple[bool, bool]:
        """Tell whether the candidate has Python tests and an npm test script."""
        excluded = manifest.excluded_names()
        python = any(
            _TEST_FILE.search(item.path)
            and item.mode.startswith("100")
            and not manifest.is_excluded(item.path, excluded)
            for item in built.items
        )
        script = None
        with candidate.blobs(built) as read:
            for item in built.items:
                if item.path == "package.json" and item.mode.startswith("100"):
                    with contextlib.suppress(ValueError, RecursionError):
                        data = json.loads(read(item.blob))
                        scripts = data.get("scripts") if isinstance(data, dict) else {}
                        if isinstance(scripts, dict):
                            script = scripts.get("test")
        npm = isinstance(script, str) and bool(script.strip())
        return python, npm and "no test specified" not in str(script)

    def run_tests(
        self, operation: operations.Operation, built: candidate.Candidate
    ) -> dict[str, Any]:
        """Run the tests of the candidate (design 12 point 6)."""
        python, npm = self.wanted(built)
        if not (python or npm):
            for step in ("sandbox", "dependencies", "tests", "delete"):
                operation.step(step)  # each step is reached also here
            self.ctx.warn("No tests were found in the candidate; none were run.")
            return {"status": "not_found", "dependencies": None, "runs": []}
        dependencies = _Dependencies(self.ctx, self.record)
        dependencies.sandbox = self.box
        runs: list[dict[str, Any]] = []
        # Both are reserved before either starts (design 11).
        with self.places([self.box, dependencies.name]):
            try:
                operation.step("sandbox")
                self.make_test(operation, built)
                operation.step("dependencies")
                found = dependencies.provide(operation)
                failed = found["status"] == "failed"
                if not failed and "uv" in found["managers"]:
                    self.build_local()
                operation.step("tests")
                if not failed:
                    commands = self.commands(python, npm, found["managers"])
                    runs = [self.run_test(argv) for argv in commands]
                operation.step("delete")
            finally:
                self.delete_test()
        status = _status(failed, runs)
        for run in runs:
            if run["status"] == "not_found" and status != "not_found":
                self.ctx.warn(f"`{' '.join(run['command'])}` found no tests.")
        if status == "install_failed":
            self.ctx.warn(
                "The dependencies could not be installed, so the tests did not run: "
                f"{found['message']}"
            )
        elif status != "passed":
            self.ctx.warn(f"The tests did not pass: {status.replace('_', ' ')}.")
        return {"status": status, "dependencies": found, "runs": runs}

    def build_local(self) -> None:
        """Build the project's own packages offline, as install does."""
        # pylint: disable-next=protected-access  # the same command
        done = self.run_inside(list(packages._BUILD))
        if done.exit_code or done.timed_out:
            self.ctx.warn(
                "The project's own packages could not be built in the test sandbox."
            )

    # --- The whole ----------------------------------------------------------

    def submit(
        self, operation: operations.Operation, seeded: manifest.Manifest
    ) -> dict[str, Any]:
        """Everything from the backup to the saved candidate."""
        built = self.build(operation, seeded)
        result = _report(self.ctx, built, self.withheld, self.limits.output_bytes)
        tests = self.run_tests(operation, built)
        operation.step("save")
        self.check()
        candidate.save(
            dataclasses.replace(built, base_findings=self.base_findings, tests=tests)
        )
        self.ctx.did_change()
        found = state.load_project(self.project, self.ctx.warnings)
        if found:
            found["last_submit"] = contract.timestamp()
            state.save_project(found)
        return {**result, "tests": tests, "base_findings": self.base_findings}

    def clean_up(self) -> None:
        """Remove the unfinished candidate and what is left of a test sandbox."""
        self.delete_test()
        try:
            candidate.sweep(self.project)
        except OSError as error:
            self.ctx.warn(f"An unfinished candidate stays: {error}")

    def with_record(self, seeded: manifest.Manifest) -> dict[str, Any]:
        """Submit under an operation record, which stays if the worker dies."""
        record = state.load_project(self.project, self.ctx.warnings)
        sandbox_id = record["sandbox_id"] if record else None
        failure = None
        result: dict[str, Any] = {}
        with operations.operation(
            self.ctx, self.project, self.sandbox, sandbox_id
        ) as operation:
            operation.note(job=self.record["id"])
            try:
                for said in _sweep_tests(self.ctx, self.client, self.project):
                    self.ctx.warn(said)
                candidate.sweep(self.project)
                result = self.submit(operation, seeded)
            except contract.CabinError as error:
                self.clean_up()
                failure = error
        if failure:
            raise failure
        return result

    def audit(self, code: contract.Exit, detail: Mapping[str, Any]) -> None:
        """Write the line of the audit log."""
        state.audit("submit", self.project, code, self.ctx.changed, detail)

    def carry_out(self) -> dict[str, Any]:
        """Count the base commit, then submit."""
        seeded = seed.load_manifest(self.ctx, self.project)
        self.count(seeded)
        try:
            result = self.with_record(seeded)
        except contract.CabinError as error:
            error.data["base_findings"] = self.base_findings
            self.audit(error.code, {"message": error.message})
            raise
        self.audit(
            contract.Exit.OK,
            {"candidate": result["candidate"], "tests": result["tests"]["status"]},
        )
        return result


def _status(failed: bool, runs: Sequence[Mapping[str, Any]]) -> str:
    """Return the status of all test runs: the worst one."""
    if failed:
        return "install_failed"
    seen = {run["status"] for run in runs}
    for status in ("failed", "timed_out", "passed"):
        if status in seen:
            return status
    return "not_found"


def _task(ctx: contract.Context, record: contract.JobRecord) -> int:
    record["data"]["result"] = _Submit(ctx, record).carry_out()
    return 0


# --- The command ---------------------------------------------------------------


def _ended(ctx: contract.Context, record: contract.JobRecord) -> dict[str, Any]:
    """Return the result of the job, or raise why there is none."""
    project, job_id = record["project"], record["id"]
    data = record["data"]
    ctx.warnings.extend(data.get("warnings", []))
    watchdog.forget_verdict(project, job_id)
    found = record["state"]
    if found == contract.JobState.SUCCEEDED.value:
        return {"project": project, "job": job_id, **data["result"]}
    if found == contract.JobState.RUNNING.value:
        raise contract.CabinError(
            contract.Exit.TIMEOUT,
            "The submit is still running.",
            next=f"cabin1 job --project {project} --id {job_id} --wait 90 --json",
        )
    if found == contract.JobState.TIMED_OUT.value:
        raise _timeout(ctx.args)
    failed = found == contract.JobState.FAILED.value
    if failed and record.get("stopped"):  # the exposure check ended it
        raise contract.CabinError(
            contract.Exit.REFUSED,
            record["message"] or "The submit was stopped.",
            next=contract.ASK_OWNER,
        )
    if found == contract.JobState.CANCELLED.value:
        raise _temporary("The submit was cancelled.", ctx.args)
    if found == contract.JobState.LOST.value:
        raise _temporary(f"The submit was lost. {record['message']}", ctx.args)
    if data.get("error"):
        # The error as the worker recorded it, as for every other job.
        # pylint: disable-next=protected-access
        raise worker._from_data(data["error"])
    raise contract.CabinError(
        contract.Exit.ERROR,
        f"The submit failed. {record['message']}",
        next=f"cabin1 repair --project {project} --json",
    )


def _command(ctx: contract.Context) -> dict[str, Any]:
    project: str = ctx.args["project"]
    # Before the worker, which would make files for an unknown project.
    if project not in state.list_projects():
        raise contract.CabinError(
            contract.Exit.NOT_FOUND,
            f"There is no project {project}.",
            next="cabin1 status --json",
        )
    wanted = repos.lookup(ctx.args["repo"], ctx.warnings).name
    record = state.load_project(project, ctx.warnings)
    seeded = record["seed"] if record else None
    if seeded is None:
        raise contract.CabinError(
            contract.Exit.NOT_FOUND,
            f"Project {project} has not been seeded.",
            next=f"cabin1 seed --project {project} --repo {wanted} --json",
        )
    if seeded["repo"] != wanted:
        raise contract.CabinError(
            contract.Exit.INVALID,
            f"Project {project} was seeded from repository {seeded['repo']}, not "
            f"{wanted}.",
            next=_again({**ctx.args, "repo": seeded["repo"]}),
        )
    limits = state.load_limits()
    # The same test as before a sandbox is created (design section 10).
    # pylint: disable-next=protected-access
    create._check_disk(limits)
    started = worker.start(
        ctx,
        project,
        contract.JobKind.SUBMIT,
        timeout_s=limits.job_timeout_s,
        task=_TASK,
    )
    # The worker ends the job at its deadline and then needs a while to stop.
    margin = limits.job_timeout_s + 3 * limits.stop_timeout_s
    record_of_job = worker.wait(project, started["id"], margin, ctx.warnings)
    return _ended(ctx, record_of_job)


def _recover(ctx: contract.Context, operation: contract.OperationRecord) -> list[str]:
    """Delete what an interrupted submit left (design 11)."""
    ctx.step("recover")
    project = operation["project"]
    client = sbx.Sbx(state.load_limits())
    done = []
    name = operation["data"].get("install")
    if (
        isinstance(name, str)
        and sbx.is_install_name(name)
        and contract.project_of(name) == project
    ):
        there = operations.sandbox_entry(client, name) is not None
        problem = watchdog.discard(ctx, client, name)
        if problem:
            done.append(problem)
        elif there:
            done.append(f"Leftover install sandbox {name} was deleted.")
    done += _sweep_tests(ctx, client, project)
    candidate.sweep(project)
    job_id = operation["data"].get("job")
    if isinstance(job_id, str) and contract.valid_id(job_id):
        # pylint: disable-next=protected-access  # as backup does for its jobs
        jobs._write_lost(ctx, project, job_id)
    return done


def _text_problem(flag: str, text: str, most: int) -> str | None:
    """Say what is wrong with the text of ``--message`` or ``--title``."""
    if not text.strip():
        return f"Invalid input: {flag} is empty."
    if len(text) > most:
        return f"Invalid input: {flag} is longer than {most} characters."
    if text != contract.clean_text(text):
        return f"Invalid input: {flag} holds a control character."
    return None


def _check_args(args: Mapping[str, Any]) -> str | None:
    message, title = args.get("message"), args.get("title")
    problem = None
    if message is not None:
        text = message.replace("\r\n", "\n")
        problem = _text_problem("--message", text, _MESSAGE_MOST)
    if problem is None and title is not None:
        problem = _text_problem("--title", title, _TITLE_MOST)
        if problem is None and ("\n" in title or "\t" in title):
            problem = "Invalid input: --title is not one line of text."
    return problem


TASKS = {_TASK: _task}

COMMANDS = (
    contract.Command(
        name="submit",
        handler=_command,
        lock=contract.Lock.EXCLUSIVE,
        steps=STEPS,
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--repo", contract.Kind.ID, required=True),
            contract.Option("--message"),
            contract.Option("--title"),
        ),
        example=("--project", "t-1", "--repo", "demo"),
        needs_project=True,
        uses_sandbox=True,
        check=_check_args,
        recover=_recover,
        recovery_steps=("recover",),
    ),
)
