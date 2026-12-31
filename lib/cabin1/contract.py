"""Shared contracts and command dispatch of cabin1 (unit C0).

Every other module builds on what is fixed here: exit codes and error fields,
the description of a command, names, clock, state folder layout, record formats
and data files.

A module offers commands by declaring ``COMMANDS``, a tuple of ``Command``.
Nothing has to be registered anywhere else. Other module level declarations that
are collected with ``declared``:

``CHECKS``   callables ``(Context) -> list[Finding]``, run by defaults and doctor
``REPAIRS``  callables ``(Context, project or None) -> list[str]``, run by recovery
``REPORTS``  callables ``(Context, project) -> dict``, merged by status
``TASKS``    ``{name: (Context, JobRecord) -> exit code}``, run by the worker

Owner configuration is ``config.json`` in the state folder:
``{"format": 1, "limits": {name: value}, "keep_awake": bool}``. Both keys may
be left out. The limits can only tighten the shipped ones. ``keep_awake`` is
true by default; false means that a worker does not start ``caffeinate``.
``"excluded": [folder names]`` replaces the shipped excluded folders (D1).
"""

# One file on purpose: unit C0 owns this module only, and every unit reads it.
# pylint: disable=too-many-lines
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import importlib
import json
import os
import pkgutil
import pwd
import re
import secrets
import sys
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, NoReturn, NotRequired, TextIO, TypedDict

FORMAT = 1
ASK_OWNER = "ask_owner"
# The value of "live" in the status result when sbx does not answer.
LIVE_UNKNOWN = "unknown"


class Exit(IntEnum):
    """Exit codes (design section 9)."""

    OK = 0
    ERROR = 1
    INVALID = 2
    PREREQUISITE = 3
    NOT_FOUND = 4
    CONFLICT = 5
    COMMAND_FAILED = 6
    TIMEOUT = 7
    REFUSED = 8
    APPROVAL = 9
    TEMPORARY = 10
    CUT_OFF = 11


class Changed(Enum):
    """Whether anything was changed."""

    NO = "no"
    UNKNOWN = "unknown"
    YES = "yes"


_CHANGE_ORDER = list(Changed)


class Active(TypedDict):
    """What is using a project (error field ``active``)."""

    id: str
    command: str
    deadline: str | None


# pylint: disable-next=too-many-instance-attributes  # the error fields of design 9
class CabinError(Exception):
    """An expected failure. ``message`` is one sentence.

    ``next`` is ``ask_owner`` or a command line that starts with ``cabin1``.
    ``changed`` can raise, never lower, what the context knows. ``data`` is
    added to the JSON result, for example the output of a failed command.
    """

    # pylint: disable-next=too-many-arguments  # one for each error field
    def __init__(
        self,
        code: Exit,
        message: str,
        *,
        next: str,  # pylint: disable=redefined-builtin
        retryable: bool = False,
        retry_after_s: int | None = None,
        changed: Changed | None = None,
        active: Active | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.next = next
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.changed = changed
        self.active = active
        self.data = dict(data or {})


class NotBuilt(CabinError):
    """Something a later unit builds was called."""

    def __init__(self, unit: str) -> None:
        super().__init__(
            Exit.ERROR, f"cabin1 unit {unit} is not built yet.", next=ASK_OWNER
        )


# pylint: disable-next=too-few-public-methods  # a marked handler
class Stub:
    """The handler of a command that its unit has not built yet.

    The common tests skip behavior tests for commands with such a handler.
    """

    def __init__(self, unit: str) -> None:
        self.unit = unit

    def __call__(self, ctx: Context) -> NoReturn:
        raise NotBuilt(self.unit)


def stuck(sandbox: str) -> CabinError:
    """The error for a sandbox that ``sbx stop`` cannot stop (design 11)."""
    return CabinError(
        Exit.REFUSED,
        f"Sandbox {sandbox} is stuck; the owner has to run `sbx daemon restart`.",
        next=ASK_OWNER,
    )


# --- Untrusted text ---------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def clean_text(text: str) -> str:
    """Remove control characters except newline and tab."""
    return _SURROGATE.sub("\ufffd", _CONTROL.sub("", text))


def _clean(value: Any) -> Any:
    """Clean every string in a JSON value."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, Mapping):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def cap_output(data: bytes, limit: int) -> tuple[str, bool]:
    """Return clean text and whether it was cut.

    When output is longer than ``limit`` bytes, its beginning and end are kept.
    """
    if len(data) <= limit:
        return clean_text(data.decode("utf-8", "replace")), False
    head = data[: limit // 2].decode("utf-8", "replace")
    tail = data[len(data) - (limit - limit // 2) :].decode("utf-8", "replace")
    note = f"\n[... {len(data) - limit} bytes cut ...]\n"
    return clean_text(head + note + tail), True


def inside(argv: Sequence[str], timeout_s: int, kill_after_s: int) -> list[str]:
    """Wrap a command that runs inside a sandbox in ``timeout`` (design 11)."""
    return ["timeout", f"--kill-after={kill_after_s}s", str(timeout_s), *argv]


# --- Names ------------------------------------------------------------------

_PROJECT = r"[a-z0-9](?:[a-z0-9-]{0,29}[a-z0-9])?"
_ID = r"[a-z0-9][a-z0-9-]{0,63}"
PREFIX = "cabin1-"


class SandboxKind(Enum):
    """Project sandboxes and the two short lived helper sandboxes."""

    PROJECT = "project"
    INSTALL = "install"
    TEST = "test"


def valid_project(text: str) -> bool:
    """Check a project name (design section 9)."""
    return re.fullmatch(_PROJECT, text) is not None


def valid_id(text: str) -> bool:
    """Check an ID of a job, operation, marker or backup."""
    return re.fullmatch(_ID, text) is not None


def new_id() -> str:
    """Return a new ID that sorts by time and is safe as a file name."""
    moment = datetime.fromtimestamp(clock().now(), timezone.utc)
    return f"{moment:%Y%m%d%H%M%S}-{secrets.token_hex(4)}"


def _require(good: bool, what: str) -> None:
    if not good:
        raise ValueError(f"unsafe or invalid {what}")


def sandbox_name(project: str) -> str:
    """Return the sandbox name of a project."""
    _require(valid_project(project), "project name")
    return PREFIX + project


def helper_name(project: str, kind: SandboxKind, random: str) -> str:
    """Return the name of an install or test sandbox."""
    _require(kind is not SandboxKind.PROJECT, "sandbox kind")
    _require(re.fullmatch(r"[a-z0-9]{1,16}", random) is not None, "random part")
    return f"{sandbox_name(project)}.{kind.value}-{random}"


def project_of(name: str) -> str | None:
    """Return the project of a cabin1 sandbox name, or None for other names."""
    found = re.fullmatch(
        rf"{PREFIX}({_PROJECT})(?:\.(?:install|test)-[a-z0-9]{{1,16}})?", name
    )
    return found.group(1) if found else None


# --- Time -------------------------------------------------------------------


class Clock:
    """The only source of time. The test kit replaces ``CLOCK``."""

    def now(self) -> float:
        """Return the normal clock time, for records and approval expiry."""
        return time.time()

    def awake(self) -> float:
        """Return seconds that do not advance while the host sleeps."""
        uptime = getattr(time, "CLOCK_UPTIME_RAW", None)
        if uptime is None:
            return time.monotonic()
        return time.clock_gettime(uptime)

    def sleep(self, seconds: float) -> None:
        """Wait."""
        time.sleep(seconds)


CLOCK = Clock()


def clock() -> Clock:
    """Return the clock in use."""
    return CLOCK


def timestamp() -> str:
    """Return the current UTC time as it is written into records."""
    moment = datetime.fromtimestamp(clock().now(), timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Deadline:
    """A deadline that counts only the time the host is awake.

    ``at`` is a value of ``Clock.awake``; it means nothing after a host restart.
    """

    at: float

    @classmethod
    def after(cls, seconds: float) -> Deadline:
        """Return the deadline that many seconds from now."""
        return cls(clock().awake() + seconds)

    def remaining(self) -> float:
        """Return the seconds left, never less than zero."""
        return max(0.0, self.at - clock().awake())

    def expired(self) -> bool:
        """Tell whether the deadline has passed."""
        return clock().awake() >= self.at


# --- State folder -----------------------------------------------------------


def state_root() -> Path:
    """Return the cabin1 state folder.

    No environment variable moves it, so that an agent cannot point cabin1 at a
    state folder of its own. The test kit replaces this function.
    """
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "cabin1"


@dataclass(frozen=True)
# pylint: disable-next=too-many-public-methods  # one for each file of the layout
class StatePaths:
    """The layout of the state folder."""

    root: Path

    @property
    def config(self) -> Path:
        """Owner configuration."""
        return self.root / "config.json"

    @property
    def approval_key(self) -> Path:
        """Handle of the owner's approval key, ``.pub`` beside it (D1)."""
        return self.root / "approval-key"

    @property
    def install_record(self) -> Path:
        """Installed sbx and cabin1 release (C5)."""
        return self.root / "install.json"

    @property
    def repos(self) -> Path:
        """Approved repository registry (D2)."""
        return self.root / "repos.json"

    @property
    def audit_log(self) -> Path:
        """Append-only audit log, one JSON object per line."""
        return self.root / "audit.jsonl"

    @property
    def locks(self) -> Path:
        """Locks that belong to no project, such as for setup."""
        return self.root / "locks"

    @property
    def places(self) -> Path:
        """Reserved places for running sandboxes."""
        return self.root / "places"

    @property
    def projects(self) -> Path:
        """One folder per project."""
        return self.root / "projects"

    @property
    def mirrors(self) -> Path:
        """Mirror cache of approved repositories."""
        return self.root / "mirrors"

    @property
    def candidates(self) -> Path:
        """Publish candidates."""
        return self.root / "candidates"

    @property
    def approvals(self) -> Path:
        """Owner approvals."""
        return self.root / "approvals"

    @property
    def github_apps(self) -> Path:
        """The GitHub Apps of the owner, one folder per account."""
        return self.root / "github-apps"

    def project(self, project: str) -> Path:
        """Folder of one project."""
        _require(valid_project(project), "project name")
        return self.projects / project

    def project_record(self, project: str) -> Path:
        """``ProjectRecord``."""
        return self.project(project) / "project.json"

    def project_lock(self, project: str) -> Path:
        """The shared or exclusive project lock."""
        return self.project(project) / "lock"

    def job_lock(self, project: str) -> Path:
        """Held beside the project lock by the one job of a project."""
        return self.project(project) / "job.lock"

    def pending_stop(self, project: str) -> Path:
        """``PendingStop``."""
        return self.project(project) / "stop-pending.json"

    def install_name(self, project: str, name: str) -> Path:
        """Keeps the name of an install sandbox until that sandbox is gone (C9)."""
        start = f"{sandbox_name(project)}.{SandboxKind.INSTALL.value}-"
        _require(
            name.startswith(start) and project_of(name) == project,
            "install sandbox name",
        )
        return self.project(project) / "installs" / f"{name}.json"

    def seed_manifest(self, project: str) -> Path:
        """Seed manifest (D1)."""
        return self.project(project) / "seed-manifest.json"

    def staging(self, project: str) -> Path:
        """Host staging folder of a project."""
        return self.project(project) / "staging"

    def _item(self, project: str, folder: str, item: str, suffix: str) -> Path:
        _require(valid_id(item), "ID")
        return self.project(project) / folder / (item + suffix)

    def operation(self, project: str, item: str) -> Path:
        """``OperationRecord``."""
        return self._item(project, "operations", item, ".json")

    def job(self, project: str, item: str) -> Path:
        """``JobRecord``."""
        return self._item(project, "jobs", item, ".json")

    def job_output(self, project: str, item: str, stream: str) -> Path:
        """Output of a job; ``stream`` is stdout or stderr."""
        _require(stream in ("stdout", "stderr"), "stream")
        return self._item(project, "jobs", item, "." + stream)

    def marker(self, project: str, item: str) -> Path:
        """Marker of a running ``exec`` or ``cp``."""
        return self._item(project, "markers", item, "")

    def backup(self, project: str, item: str) -> Path:
        """Tar file of a backup."""
        return self._item(project, "backups", item, ".tar")

    def backup_record(self, project: str, item: str) -> Path:
        """``BackupRecord``."""
        return self._item(project, "backups", item, ".json")


def paths() -> StatePaths:
    """Return the layout of the state folder in use."""
    return StatePaths(state_root())


# --- Shared records ---------------------------------------------------------
# Each is one JSON file (AuditEntry: one line). "format" is FORMAT. Times are
# strings from timestamp(). C1 writes them atomically and keeps a previous copy.


class SeedInfo(TypedDict):
    """Where the files of a project came from."""

    repo: str
    ref: str
    commit: str


class ProjectRecord(TypedDict):
    """One project and its sandbox."""

    format: int
    project: str
    sandbox: str
    sandbox_id: str | None  # None until recorded after the create
    created_at: str
    image_digest: str
    cpus: int
    memory_gib: int
    disk_gib: int
    stuck: str | None  # when sbx stop first failed; cleared once it stopped
    seed: SeedInfo | None
    last_install: str | None
    last_submit: str | None


class JobState(str, Enum):
    """The six job states (design section 11)."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    LOST = "lost"


class JobKind(str, Enum):
    """What a worker carries out."""

    RUN = "run"
    SEED = "seed"
    INSTALL = "install"
    BACKUP = "backup"
    SUBMIT = "submit"


class JobRecord(TypedDict):
    """A job or a long operation that a worker carries out."""

    format: int
    id: str
    project: str
    sandbox_id: str | None
    kind: str  # a JobKind value
    state: str  # a JobState value
    argv: list[str]  # for run
    task: str | None  # name in TASKS, for the other kinds
    data: dict[str, Any]
    created_at: str
    ended_at: str | None
    timeout_s: int
    started_awake: float | None
    deadline_at: str | None  # for display; the worker counts time awake
    worker_pid: int | None
    exit_code: int | None
    truncated: bool
    message: str | None
    stopped: NotRequired[bool]  # its worker stops the sandbox for it


class OperationRecord(TypedDict):
    """A command with several steps, written before it changes anything."""

    format: int
    id: str
    command: str
    project: str
    sandbox: str
    sandbox_id: str | None
    step: str
    started_at: str
    data: dict[str, Any]  # names of helper sandboxes and temporary files


class PendingStop(TypedDict):
    """A sandbox that has to be stopped once other work has ended."""

    format: int
    project: str
    sandbox_id: str | None
    reason: str
    created_at: str


class BackupRecord(TypedDict):
    """A complete backup."""

    format: int
    id: str
    project: str
    sandbox_id: str
    created_at: str
    origin: str  # agent, automatic, seed or published
    size: int
    sha256: str
    skipped: list[str]
    settings: dict[str, Any]
    seed: SeedInfo | None


class AuditEntry(TypedDict):
    """One line of the audit log."""

    format: int
    ts: str
    command: str
    project: str | None
    exit_code: int
    changed: str
    detail: dict[str, Any]


class Effect(Enum):
    """What a failed check of the hardened defaults does (design section 6)."""

    REPAIRED = "repaired"
    BLOCKED = "blocked"
    WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    """A failed check."""

    check: str
    effect: Effect
    message: str
    sandbox: str | None = None
    project: str | None = None

    def as_json(self) -> dict[str, Any]:
        """Return the finding as results show it; ``project`` is left out."""
        return {
            "check": self.check,
            "effect": self.effect.value,
            "message": self.message,
            "sandbox": self.sandbox,
        }


# --- Data files of the release ----------------------------------------------


def share_dir() -> Path:
    """Return the data folder of the installed release."""
    return Path(__file__).resolve().parents[2] / "share"


@dataclass(frozen=True)
# pylint: disable-next=too-many-instance-attributes  # one for each limit
class Limits:
    """``share/limits.json``. C1 loads it with the owner configuration."""

    cpus: int
    memory_gib: int
    disk_gib: int
    max_running: int
    lock_wait_s: int
    exec_timeout_s: int
    job_timeout_s: int
    job_wait_max_s: int
    output_bytes: int
    job_output_max_bytes: int
    copy_out_max_bytes: int
    copy_out_max_entries: int
    copy_out_max_depth: int
    copy_out_max_path_bytes: int
    publish_max_file_bytes: int
    approval_start_s: int
    approval_finish_s: int
    sbx_timeout_s: int
    sbx_kill_after_s: int
    sbx_attempts: int
    sbx_retry_wait_s: int
    create_timeout_s: int
    probe_timeout_s: int
    stop_timeout_s: int
    inner_kill_after_s: int
    job_inner_grace_s: int
    check_interval_s: int
    min_free_disk_gib: int
    idle_stop_s: int

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Limits:
        """Read the content of the file; refuse unknown or wrong values."""
        names = {field.name for field in dataclasses.fields(cls)}
        _require(data.get("format") == FORMAT, "limits format")
        _require(set(data) == names | {"format"}, "set of limits")
        for name in names:
            value = data[name]
            _require(isinstance(value, int) and value >= 0, f"limit {name}")
            _require(not isinstance(value, bool), f"limit {name}")
        return cls(**{name: data[name] for name in names})


@dataclass(frozen=True)
class ImagePin:
    """A pinned image of ``share/images.lock``.

    ``digest`` is for new sandboxes; existing project sandboxes may still use
    one of ``earlier``.
    """

    reference: str
    digest: str
    earlier: tuple[str, ...] = ()

    @property
    def ref(self) -> str:
        """The value for ``sbx create -t``."""
        return f"{self.reference}@{self.digest}"

    def lists(self, digest: object) -> bool:
        """Tell whether a sandbox may have this image at all."""
        return digest == self.digest or digest in self.earlier


_DIGEST = r"sha256:[0-9a-f]{64}"
_REFERENCE = r"[^\s@]+"


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _image(name: str, entry: Any) -> ImagePin:
    what = f"images.lock entry {name}"
    needed = {"reference", "digest"}
    _require(isinstance(entry, dict), what)
    _require(needed <= set(entry) <= needed | {"earlier"}, what)
    reference, digest = entry["reference"], entry["digest"]
    earlier = entry.get("earlier", [])
    _require(_matches(reference, _REFERENCE), what)
    _require(isinstance(earlier, list), what)
    listed = [digest, *earlier]
    _require(all(_matches(item, _DIGEST) for item in listed), what)
    _require(len(set(listed)) == len(listed), what)
    return ImagePin(reference, digest, tuple(earlier))


def parse_images(data: Any) -> dict[str, ImagePin]:
    """Read the content of ``images.lock``; refuse anything it cannot hold."""
    keys = {"format", "images"}
    _require(isinstance(data, dict) and set(data) == keys, "images.lock")
    _require(data["format"] == FORMAT, "images.lock format")
    _require(isinstance(data["images"], dict), "images.lock images")
    return {name: _image(name, entry) for name, entry in data["images"].items()}


def image_pin(name: str = "shell") -> ImagePin:
    """Return a pinned image."""
    text = (share_dir() / "images.lock").read_text(encoding="utf-8")
    return parse_images(json.loads(text))[name]


def load_policy() -> dict[str, Any]:
    """Return ``share/policy.json``."""
    path = share_dir() / "policy.json"
    policy: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if policy.get("format") != FORMAT:
        raise ValueError("unknown format of policy.json")
    return policy


def version_tuple(version: str) -> tuple[int, ...]:
    """Return a version such as 0.57.0 as numbers that compare."""
    return tuple(int(part) for part in version.split("."))


# --- Command interface ------------------------------------------------------


class Lock(Enum):
    """How a command uses its project (design 11, "What can run together")."""

    NONE = "none"  # never waits
    SHARED = "shared"  # exec, cp
    JOB = "job"  # shared, and only one job per project
    EXCLUSIVE = "exclusive"  # alone
    AS_NEEDED = "as_needed"  # repair: alone only where a recovery needs it


def can_run_together(held: Lock, wanted: Lock) -> bool:
    """Tell whether a command may start while another one is running."""
    if Lock.NONE in (held, wanted):
        return True
    shared = (Lock.SHARED, Lock.JOB)
    return held in shared and wanted in shared and (held, wanted) != (Lock.JOB,) * 2


class Kind(Enum):
    """Kind of an option value."""

    TEXT = "text"
    PROJECT = "project"
    ID = "id"
    INT = "int"
    SWITCH = "switch"  # no value


@dataclass(frozen=True)
class Option:
    """One option of a command."""

    flag: str
    kind: Kind = Kind.TEXT
    required: bool = False
    minimum: int = 0  # for INT

    @property
    def dest(self) -> str:
        """Key of the value in ``Context.args``."""
        return self.flag.lstrip("-").replace("-", "_")


Handler = Callable[["Context"], "Mapping[str, Any] | None"]
Recovery = Callable[["Context", OperationRecord], "list[str]"]


@dataclass(frozen=True)
# pylint: disable-next=too-many-instance-attributes  # the whole description
class Command:
    """The description of one command.

    ``handler`` returns the data of the success result or raises ``CabinError``.
    ``steps`` are the points, in order, at which an uninterrupted run of
    ``example`` can be interrupted; the handler or its worker calls
    ``ctx.step`` there. It holds its lock at the first step, and reaches that
    step also when there is nothing to do. ``recovery_steps`` are reached only
    when interrupted work is settled. ``example`` is a valid command line after
    the name, for project t-1; ``{tmp}`` is a folder that holds ``in.txt``.

    ``needs_sbx``: exit code 3 without sbx. ``needs_project``: exit code 4 for
    an unknown ``--project``. ``uses_sandbox``: exit code 8 on a blocked host.
    ``unrepeatable``: after an interruption at these steps, repeating the command
    reports to the owner. ``check`` returns a message for invalid combinations.
    """

    name: str
    handler: Handler
    lock: Lock
    steps: tuple[str, ...]
    options: tuple[Option, ...]
    example: tuple[str, ...]
    flag: str | None = None  # selects a variant, such as rm --without-backup
    argv: bool = False  # takes a command line after --
    owner_only: bool = False
    needs_sbx: bool = True
    needs_project: bool = False
    uses_sandbox: bool = False
    check: Callable[[Mapping[str, Any]], str | None] | None = None
    recover: Recovery | None = None
    recovery_steps: tuple[str, ...] = ()
    unrepeatable: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        word = r"[a-z][a-z-]*"
        _require(re.fullmatch(f"{word}(?: {word})?", self.name) is not None, "name")
        _require(callable(self.handler), f"handler of {self.name}")
        _require(isinstance(self.lock, Lock), f"lock of {self.name}")
        _require(
            isinstance(self.options, tuple)
            and all(isinstance(o, Option) for o in self.options),
            f"options of {self.name}",
        )
        flags = [o.flag for o in self.options] + ["--json"]
        flags += ["--wait"] if self.waits else []
        _require(len(flags) == len(set(flags)), f"options of {self.name}")
        steps = self.steps + self.recovery_steps
        _require(
            isinstance(self.steps, tuple)
            and bool(self.steps)
            and len(steps) == len(set(steps)),
            f"steps of {self.name}",
        )

    @property
    def waits(self) -> bool:
        """Whether the command has the shared ``--wait`` option."""
        return self.lock is not Lock.NONE

    @property
    def label(self) -> str:
        """Name with the variant flag."""
        return f"{self.name} {self.flag}" if self.flag else self.name


class Context:
    """What a handler gets: the parsed options and the record of the run.

    Call ``changing`` before the first change and ``did_change`` after it, so
    that the error field ``changed`` stays correct.
    """

    def __init__(
        self,
        command: Command,
        args: Mapping[str, Any],
        warnings: list[str] | None = None,
    ) -> None:
        self.command = command
        self.args = args
        self.warnings: list[str] = [] if warnings is None else warnings
        self.changed = Changed.NO

    def step(self, name: str) -> None:
        """Mark a point at which the command can be interrupted."""
        if name not in self.command.steps + self.command.recovery_steps:
            raise RuntimeError(f"step {name!r} of {self.command.name} is not declared")

    def changing(self) -> None:
        """A change is about to be tried."""
        if self.changed is Changed.NO:
            self.changed = Changed.UNKNOWN

    def did_change(self) -> None:
        """A change was made."""
        self.changed = Changed.YES

    def warn(self, message: str) -> None:
        """Report a problem that does not stop the command."""
        self.warnings.append(message)


# Design section 9: every command with its lock and whether only the owner may.
DESIGN_COMMANDS: dict[tuple[str, str | None], tuple[Lock, bool]] = {
    ("doctor", None): (Lock.NONE, False),
    ("setup", None): (Lock.NONE, False),
    ("create", None): (Lock.EXCLUSIVE, False),
    ("seed", None): (Lock.EXCLUSIVE, False),
    ("exec", None): (Lock.SHARED, False),
    ("run", None): (Lock.JOB, False),
    ("job", None): (Lock.NONE, False),
    ("install", None): (Lock.EXCLUSIVE, False),
    ("cp", None): (Lock.SHARED, False),
    ("backup", None): (Lock.EXCLUSIVE, False),
    ("submit", None): (Lock.EXCLUSIVE, False),
    ("stop", None): (Lock.NONE, False),
    ("repair", None): (Lock.AS_NEEDED, False),
    ("status", None): (Lock.NONE, False),
    ("rm", None): (Lock.EXCLUSIVE, False),
    ("approve", None): (Lock.NONE, True),
    ("publish", None): (Lock.NONE, True),
    ("restore", None): (Lock.EXCLUSIVE, True),
    ("repo add", None): (Lock.NONE, True),
    ("repo remove", None): (Lock.NONE, True),
    ("backup prune", None): (Lock.EXCLUSIVE, True),
    ("rm", "--without-backup"): (Lock.EXCLUSIVE, True),
    ("setup", "--update-sbx"): (Lock.NONE, True),
    ("setup approval-key", None): (Lock.NONE, True),
    ("setup github-app", None): (Lock.NONE, True),
    ("setup branch-protection", None): (Lock.NONE, True),
}


# --- Finding commands -------------------------------------------------------


class Registry:
    """The commands that were found, and the modules that failed to load."""

    def __init__(self) -> None:
        self.commands: dict[tuple[str, str | None], Command] = {}
        self.errors: list[str] = []

    @classmethod
    def of(cls, commands: Iterable[Command]) -> Registry:
        """Return a registry of the given commands."""
        registry = cls()
        for command in commands:
            registry.add(command)
        return registry

    def add(self, command: Command) -> None:
        """Add a command; a second one with the same name is an error."""
        key = (command.name, command.flag)
        if key in self.commands:
            raise ValueError(f"command {command.label} is defined twice")
        self.commands[key] = command

    def get(self, name: str, flag: str | None = None) -> Command:
        """Return one command."""
        return self.commands[name, flag]


def _modules() -> Iterator[tuple[str, Any, str | None]]:
    """Import every module of the package: name, module or None, error."""
    package = importlib.import_module(__package__ or "cabin1")
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda i: i.name):
        name = f"{package.__name__}.{info.name}"
        try:
            yield name, importlib.import_module(name), None
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Reported by the caller: one broken module must not stop the rest.
            yield name, None, f"{name}: {type(error).__name__}: {error}"


def discover() -> Registry:
    """Find the commands that the modules declare."""
    registry = Registry()
    for name, module, error in _modules():
        if error is None:
            try:
                for command in getattr(module, "COMMANDS", ()):
                    registry.add(command)
            except (TypeError, ValueError) as problem:
                error = f"{name}: {problem}"
        if error is not None:
            registry.errors.append(error)
    return registry


def declared(attribute: str) -> list[Any]:
    """Return a declaration, such as ``CHECKS``, of every module that has it.

    A module that does not load stops the caller: a check must not be skipped.
    """
    found = []
    for _, module, error in _modules():
        if error is not None:
            raise CabinError(Exit.ERROR, error, next=ASK_OWNER)
        if hasattr(module, attribute):
            found.append(getattr(module, attribute))
    return found


# --- Parsing ----------------------------------------------------------------


def _invalid(message: str) -> CabinError:
    return CabinError(Exit.INVALID, message, next=ASK_OWNER)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _invalid(f"Invalid input: {message}.")


def _converter(option: Option) -> Callable[[str], Any]:
    def convert(text: str) -> Any:
        if option.kind is Kind.INT:
            if re.fullmatch(r"[0-9]{1,9}", text) and int(text) >= option.minimum:
                return int(text)
        elif option.kind is Kind.PROJECT:
            if valid_project(text):
                return text
        elif option.kind is Kind.ID:
            if valid_id(text):
                return text
        else:
            return text
        raise argparse.ArgumentTypeError(f"not a valid value: {text!r}")

    return convert


def _find(words: Sequence[str], registry: Registry) -> tuple[Command, list[str]]:
    """Return the command that the first words name, and the other words."""
    for count in (2, 1):
        name = " ".join(words[:count])
        found = {f: c for (n, f), c in registry.commands.items() if n == name}
        if len(words) >= count and found:
            rest = list(words[count:])
            for flag, command in found.items():
                if flag is not None and flag in rest:
                    return command, rest
            if None in found:
                return found[None], rest
    names = ", ".join(sorted({name for name, _ in registry.commands}))
    raise _invalid(f"Unknown or missing command; the commands are: {names}.")


def parse(argv: Sequence[str], registry: Registry) -> tuple[Command, dict[str, Any]]:
    """Find the command of a command line and read its options."""
    argv = list(argv)
    separator = argv.index("--") if "--" in argv else None
    head, tail = argv[:separator], [] if separator is None else argv[separator + 1 :]
    command, rest = _find(head, registry)
    parser = _Parser(prog=f"cabin1 {command.name}", add_help=False, allow_abbrev=False)
    parser.add_argument("--json", action="store_true")
    if command.flag:
        parser.add_argument(command.flag, action="store_true", dest="_variant")
    options = command.options
    if command.waits:
        options += (Option("--wait", Kind.INT),)
    for option in options:
        if option.kind is Kind.SWITCH:
            parser.add_argument(option.flag, action="store_true", dest=option.dest)
        else:
            parser.add_argument(
                option.flag,
                dest=option.dest,
                required=option.required,
                type=_converter(option),
            )
    args = vars(parser.parse_args(rest))
    args.pop("_variant", None)
    if command.argv:
        if not tail:
            raise _invalid("Invalid input: give the command to run after --.")
        args["argv"] = tail
    elif separator is not None:
        raise _invalid(f"Invalid input: {command.name} takes nothing after --.")
    problem = command.check(args) if command.check else None
    if problem:
        raise _invalid(problem)
    return command, args


# --- Running a command ------------------------------------------------------


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _render(
    label: str | None,
    code: Exit,
    changed: Changed,
    warnings: Sequence[str],
    fields: Mapping[str, Any],
    data: Mapping[str, Any],
) -> str:
    """Build the one JSON object."""
    result: dict[str, Any] = {
        "ok": code is Exit.OK,
        "command": label,
        "exit_code": int(code),
        "changed": changed.value,
        "warnings": list(warnings),
        **fields,
    }
    clash = sorted(set(result) & set(data))
    if clash:
        raise RuntimeError(f"result data replaces the fields {clash}")
    return json.dumps(_clean({**result, **data}), allow_nan=False)


def _error_fields(error: CabinError) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "message": error.message,
        "retryable": error.retryable,
        "retry_after_s": error.retry_after_s,
        "next": error.next,
    }
    if error.code is Exit.CONFLICT:
        fields["active"] = error.active
    return fields


def _unexpected(error: BaseException, ctx: Context | None) -> CabinError:
    """Turn any other exception into exit code 1 (design section 9)."""
    traceback.print_exc(file=sys.stderr)
    step = "cabin1 repair --json"
    if ctx is not None:
        if ctx.command.name == "repair":
            step = ASK_OWNER
        elif ctx.args.get("project"):
            step = f"cabin1 repair --project {ctx.args['project']} --json"
    text = f"{type(error).__name__}: {error}"[:500]
    return CabinError(Exit.ERROR, f"Unexpected cabin1 error: {text}", next=step)


def _execute(argv: Sequence[str], registry: Registry) -> tuple[Exit, str]:
    """Run one command line and return exit code and JSON text."""
    warnings = [f"A module did not load: {text}" for text in registry.errors]
    ctx: Context | None = None
    label: str | None = None
    try:
        try:
            command, args = parse(argv, registry)
        except CabinError as error:
            if error.code is Exit.INVALID and registry.errors:
                if argv and not any(name == argv[0] for name, _ in registry.commands):
                    raise CabinError(
                        Exit.ERROR,
                        f"Not available, a module did not load: {registry.errors[0]}",
                        next=ASK_OWNER,
                    ) from error
            raise
        label = command.label
        ctx = Context(command, args, warnings)
        data = command.handler(ctx) or {}
        return Exit.OK, _render(label, Exit.OK, ctx.changed, ctx.warnings, {}, data)
    except BaseException as error:  # pylint: disable=broad-exception-caught
        # Every outcome, also an interrupt, has to give one JSON object.
        changed = ctx.changed if ctx else Changed.NO
        if isinstance(error, CabinError):
            failure = error
        else:
            failure = _unexpected(error, ctx)
        if failure.changed is not None:
            changed = max(changed, failure.changed, key=_CHANGE_ORDER.index)
        fields = _error_fields(failure)
        try:
            text = _render(label, failure.code, changed, warnings, fields, failure.data)
        except Exception as broken:  # pylint: disable=broad-exception-caught
            failure = _unexpected(broken, ctx)
            fields = _error_fields(failure)
            text = _render(label, failure.code, changed, warnings, fields, {})
        return failure.code, text


@contextlib.contextmanager
def _only_result(out: TextIO | None) -> Iterator[TextIO]:
    """Yield the stream for the result; everything else goes to stderr."""
    if out is not None:
        with contextlib.redirect_stdout(sys.stderr):
            yield out
        return
    sys.stdout.flush()
    saved = os.dup(1)
    with os.fdopen(saved, "w", encoding="utf-8") as result:
        os.dup2(2, 1)
        try:
            with contextlib.redirect_stdout(sys.stderr):
                yield result
        finally:
            os.dup2(result.fileno(), 1)


def main(
    argv: Sequence[str],
    registry: Registry | None = None,
    out: TextIO | None = None,
) -> int:
    """Run cabin1: print exactly one JSON object and return the exit code."""
    with _only_result(out) as stream:
        code, text = _execute(argv, discover() if registry is None else registry)
        stream.write(text + "\n")
    return int(code)
