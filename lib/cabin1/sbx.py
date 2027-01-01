"""All ``sbx`` calls (unit C3); ``cabin1.sbxrun`` runs each one.

Every call gets ``--no-input``, a clean environment, no inherited descriptor
other than its standard streams, and a time limit that sends SIGTERM and, after
``sbx_kill_after_s``, SIGKILL. ``--cloud`` is never passed, a pending policy
approval is never answered, and the daemon is never restarted or stopped.
Failures raise ``CabinError``: exit code 3 for a missing or signed-out sbx, 10
for a temporary failure.

Calls that only read are tried ``sbx_attempts`` times with growing waits. After
a failed call that changes something, cabin1 first checks whether the change
happened. A command of the user is never run a second time.
"""

from __future__ import annotations

import json
import re
import subprocess  # nosec B404  # only the type of a started sbx and its timeout
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol, TypeVar

from cabin1 import contract, sbxrun

_T = TypeVar("_T")

# A file for ``run`` that ends the command when it sends too much, and the error.
Capped = sbxrun.Capped
TooMuch = sbxrun.TooMuch

# The limit for answers that are parsed; output_bytes is for untrusted output.
_PARSE_BYTES = 8 * 1024 * 1024
_STATUS = "cabin1 status --json"
_SIGNED_OUT = re.compile(
    r"\bsbx login\b|\bnot (?:signed|logged) in\b|\bunauthorized\b"
    r"|\bsign-?in (?:is )?(?:required|expired)\b|\bauthentication required\b",
    re.IGNORECASE,
)
# A pull that failed. No sample of sbx shows one, so these words are a guess.
_NO_IMAGE = re.compile(
    r"\b(?:failed|unable) to pull\b|\bcould not pull\b|\berror pulling\b"
    r"|\bpull access denied\b|\bmanifest unknown\b",
    re.IGNORECASE,
)
# A probe is limited by ``timeout`` under its full path: the path tells it from a
# command of the user, which is wrapped in a plain ``timeout``.
_PROBE_TIMEOUT = "/usr/bin/timeout"
# How much longer than the limit inside the host waits for a probe.
_PROBE_SPARE_S = 5
# The last line that sbx prints when it loses its daemon.
_LOST = re.compile(
    r"error: (?:.*(?:context canceled|http://socket|sandboxd|sbx daemon"
    r"|connection reset by peer|unexpected EOF).*)"
)
_HOST = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+"
)
# The environment variables of a new sandbox; a value is printable ASCII.
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VALUE = re.compile(r"[ -~]+")


def is_install_name(name: str) -> bool:
    """Tell whether a name is that of a cabin1 install sandbox."""
    return (
        contract.project_of(name) is not None
        and re.search(r"\.install-[a-z0-9]+\Z", name) is not None
    )


def of_sandbox(rule: Mapping[str, Any], name: str) -> bool:
    """Tell whether a policy rule belongs to one sandbox."""
    return rule.get("sandbox_id") == name or rule.get("scope") == f"sandbox:{name}"


def is_own_deny(rule: Mapping[str, Any], name: str) -> bool:
    """Tell whether a rule is the ``**`` deny rule of a sandbox.

    A rule with methods denies only those, so it does not count.
    """
    return (
        of_sandbox(rule, name)
        and rule["decision"] == "deny"
        and rule["resource_type"] == "network"
        and "methods" not in rule
        and "**" in rule["resources"]
    )


def is_default_deny(rule: Mapping[str, Any]) -> bool:
    """Tell whether a rule is the fallback of a global deny-all policy."""
    names = (rule.get("id"), rule.get("name"), rule.get("policy_name"))
    return (
        rule.get("scope") == "global"
        and rule["decision"] == "deny"
        and "default-deny-all" in names
        and "**" in rule["resources"]
    )


@dataclass(frozen=True)
class Completed:
    """The end of a command in a sandbox. ``stdout`` is empty if redirected.

    Output that was cut holds its beginning, a line that says how much was cut,
    and its end. It is raw otherwise; decode and clean it before showing it.
    """

    exit_code: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False  # ended by the host-side limit
    truncated: bool = False  # output was cut to ``output_bytes``


@dataclass(frozen=True)
class SandboxInfo:
    """One entry of ``sbx ls --json``, which says ``status``, not ``state``."""

    name: str
    id: str
    status: str
    created_at: str
    raw: dict[str, Any] = field(default_factory=dict)


class Session(Protocol):
    """An ``sbx exec`` that is held open."""

    def wait(self, timeout_s: float | None) -> int | None:
        """Return the exit code, or None if it still runs."""

    def end(self) -> None:
        """SIGTERM, then SIGKILL; the command inside may go on."""


class _Session:
    """A started ``sbx exec``."""

    def __init__(self, process: subprocess.Popen[bytes], kill_after_s: int) -> None:
        self._process = process
        self._kill_after_s = kill_after_s

    def wait(self, timeout_s: float | None) -> int | None:
        """Return the exit code, or None if it still runs."""
        try:
            return self._process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            return None

    def end(self) -> None:
        """SIGTERM, then SIGKILL; the command inside may go on."""
        if self._process.poll() is None:
            self._process.terminate()
            if self.wait(self._kill_after_s) is None:
                self._process.kill()
                self._process.wait()


# --- Errors and checks ------------------------------------------------------


def _refuse_signed_out(outcome: sbxrun.Outcome) -> None:
    """Raise 3 if repeating cannot help because sbx is not signed in."""
    if outcome.code and not outcome.timed_out and _SIGNED_OUT.search(outcome.errors):
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            "sbx is not signed in or has no access; the owner has to run `sbx login`.",
            next=contract.ASK_OWNER,
        )


def lost(code: int, errors: bytes) -> bool:
    """Tell whether an exec ended because sbx failed, not the command."""
    if code < 0:
        return True
    lines = errors.decode("utf-8", "replace").strip().splitlines()
    return bool(code and lines and _LOST.fullmatch(lines[-1]))


def _without_started(errors: bytes, name: str) -> bytes:
    """Remove the message of sbx that it started the sandbox."""
    message = f"\\A[ \t]*\u2713 sandbox {re.escape(name)} \u2014 started\r?\n"
    return re.sub(message.encode(), b"", errors)


def _own(name: str) -> None:
    """Refuse to act on a sandbox that does not have a cabin1 name."""
    if contract.project_of(name) is None:
        raise ValueError(f"not a cabin1 sandbox: {name!r}")


def _word(value: str) -> None:
    """Refuse an argument that sbx would read as a flag."""
    if not value or value.startswith("-"):
        raise ValueError(f"unsafe argument: {value!r}")


def _env_words(environment: Mapping[str, str]) -> list[str]:
    """Return ``--env KEY=VALUE`` for each variable of a new sandbox.

    sbx takes the value of a bare KEY from the environment of the host, so every
    word has its own value; the name cannot hold the ``=`` that splits them.
    """
    words: list[str] = []
    for name, value in environment.items():
        if not _VARIABLE.fullmatch(name) or not _VALUE.fullmatch(value):
            raise ValueError(f"unsafe environment variable: {name!r}")
        words += ["--env", f"{name}={value}"]
    return words


def _exec_words(name: str, argv: Sequence[str], interactive: bool) -> list[str]:
    """Return ``sbx exec``; its flags come before the name, not in the command."""
    _own(name)
    if not argv:
        raise ValueError("no command to run")
    _word(argv[0])
    flags = ["--no-input", "-i"] if interactive else ["--no-input"]
    return ["exec", *flags, name, *argv]


# --- Parsing answers --------------------------------------------------------


def _text(data: bytes) -> str:
    return contract.clean_text(data.decode("utf-8", "replace"))


def _object(data: bytes) -> dict[str, Any]:
    found = json.loads(data.decode("utf-8"))
    if not isinstance(found, dict):
        raise ValueError("not an object")
    return found


def _sandboxes(data: bytes) -> list[SandboxInfo]:
    entries = json.loads(data.decode("utf-8"))
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ValueError("not a list")
    found = []
    for entry in entries:
        keys = ("name", "id", "status", "created_at")
        name, ident, status, created_at = (entry[key] for key in keys)
        if not all(isinstance(v, str) for v in (name, ident, status, created_at)):
            raise ValueError("unexpected sandbox entry")
        found.append(SandboxInfo(name, ident, status, created_at, raw=entry))
    return found


def _rules(data: bytes) -> list[dict[str, Any]]:
    rules = _object(data)["rules"] or []
    for rule in rules:
        words = [rule["decision"], rule["resource_type"], *rule["resources"]]
        if not all(isinstance(word, str) for word in words):
            raise ValueError("unexpected rule")
    return list(rules)


def _listing(empty: str) -> Callable[[bytes], list[str]]:
    """Parse a listing; only its message for "nothing" gives an empty list."""

    def parse(data: bytes) -> list[str]:
        lines = [line.strip() for line in _text(data).splitlines() if line.strip()]
        if not lines:
            raise ValueError("no answer")
        return [] if lines == [empty] else lines

    return parse


def _table(data: bytes) -> list[dict[str, str]]:
    """Parse the columns of ``template ls``; values start below their title."""
    lines = [line for line in _text(data).splitlines() if line.strip()]
    if not lines or not lines[0].startswith("REPOSITORY"):
        raise ValueError("unexpected table")
    titles = list(re.finditer(r"\S+(?: \S+)*", lines[0]))
    ends = [title.start() for title in titles[1:]] + [None]
    return [
        {
            title.group().lower().replace(" ", "_"): line[title.start() : end].strip()
            for title, end in zip(titles, ends)
        }
        for line in lines[1:]
    ]


def _version(data: bytes) -> str:
    found = re.search(r"^sbx version v?(\d+\.\d+\.\d+)", _text(data))
    if not found:
        raise ValueError("no version")
    return found.group(1)


# pylint: disable-next=too-many-public-methods  # one for each sbx operation
class Sbx:
    """The sbx client."""

    def __init__(self, limits: contract.Limits) -> None:
        self.limits = limits

    # pylint: disable-next=too-many-arguments  # the streams of one process
    def _call(
        self,
        args: Sequence[str],
        *,
        timeout_s: float,
        stdin: bytes | BinaryIO | None = None,
        stdout: BinaryIO | None = None,
        keep: int = _PARSE_BYTES,
        extra: Mapping[str, str] | None = None,
    ) -> sbxrun.Outcome:
        """Run sbx once."""
        child_in, source = sbxrun.feed(stdin)
        out, errors = sbxrun.Keep(keep), sbxrun.Keep(keep)
        child_out, sink = sbxrun.output(stdout, out)
        process = sbxrun.popen(args, child_in, child_out, subprocess.PIPE, extra or {})
        timed_out = sbxrun.communicate(
            process,
            source,
            (sink, errors.add),
            timeout_s,
            self.limits.sbx_kill_after_s,
        )
        return sbxrun.Outcome(
            process.returncode,
            out.value(),
            errors.value(),
            timed_out,
            out.cut or errors.cut,
        )

    def _pause(self, attempt: int) -> None:
        contract.clock().sleep(self.limits.sbx_retry_wait_s * attempt)

    def _temporary(
        self, what: str, changed: contract.Changed | None = None
    ) -> contract.CabinError:
        return contract.CabinError(
            contract.Exit.TEMPORARY,
            f"sbx {what} failed or did not answer in time; if this goes on, the "
            "owner can run `sbx daemon restart`, which cabin1 never does.",
            next=_STATUS,
            retryable=True,
            retry_after_s=self.limits.sbx_retry_wait_s,
            changed=changed,
        )

    # pylint: disable-next=too-many-arguments  # how one answer is read
    def _read(
        self,
        args: Sequence[str],
        parse: Callable[[bytes], _T],
        *,
        missing: str | None = None,
        absent: Callable[[], _T] | None = None,
        cut_to: int | None = None,
    ) -> _T:
        """Make a call that changes nothing, with retries.

        ``absent`` gives the result if sbx says that ``missing`` does not exist.
        With ``cut_to``, a longer answer is cut to that size; without it, an
        answer that had to be cut counts as unreadable.
        """
        what = " ".join(args[: 2 if args[0] in ("policy", "daemon") else 1])
        for attempt in range(1, self.limits.sbx_attempts + 1):
            outcome = self._call(
                [*args, "--no-input"],
                timeout_s=self.limits.sbx_timeout_s,
                keep=_PARSE_BYTES if cut_to is None else cut_to,
            )
            if outcome.ok and (cut_to is not None or not outcome.truncated):
                try:
                    return parse(outcome.stdout)
                except (ValueError, KeyError, TypeError, RecursionError):
                    pass  # an answer that cannot be read is tried again
            if missing and absent and outcome.missing(missing):
                return absent()
            _refuse_signed_out(outcome)
            if attempt < self.limits.sbx_attempts:
                self._pause(attempt)
        raise self._temporary(what)

    def _happened(self, done: Callable[[], bool]) -> bool:
        """Check for a change after a failed call."""
        try:
            return done()
        except contract.CabinError as error:
            error.changed = contract.Changed.UNKNOWN
            raise

    def _change(self, args: Sequence[str], done: Callable[[], bool]) -> None:
        """Make a change; check whether it happened before trying again."""
        for attempt in range(1, self.limits.sbx_attempts + 1):
            outcome = self._call(
                [*args, "--no-input"], timeout_s=self.limits.sbx_timeout_s
            )
            if outcome.ok:
                return
            _refuse_signed_out(outcome)
            if self._happened(done):
                return
            if attempt < self.limits.sbx_attempts:
                self._pause(attempt)
        raise self._temporary(" ".join(args[:2]), contract.Changed.UNKNOWN)

    def _find(self, name: str) -> SandboxInfo | None:
        return next((entry for entry in self.ls() if entry.name == name), None)

    # --- What only reads ------------------------------------------------------

    def version(self) -> str:
        """Return the version, such as 0.57.0."""
        return self._read(["version"], _version)

    def ls(self) -> list[SandboxInfo]:
        """List all sandboxes."""
        return self._read(["ls", "--json"], _sandboxes)

    def inspect(self, name: str) -> dict[str, Any] | None:
        """Return ``sbx inspect --json``, or None for a missing sandbox."""
        _word(name)
        answer: Callable[[bytes], dict[str, Any] | None] = _object
        return self._read(
            ["inspect", name, "--json"], answer, missing=name, absent=lambda: None
        )

    def probe(self, name: str, argv: Sequence[str]) -> Completed | None:
        """Run a command without effects; None if it did not finish in time.

        It starts a stopped sandbox. If sbx could not run the command, this
        raises 3 or 10, never 11. After None the command may still run inside,
        so the caller has the sandbox stopped (design 11).
        """
        limit = self.limits.probe_timeout_s
        inner = contract.inside(argv, limit, self.limits.inner_kill_after_s)
        inner[0] = _PROBE_TIMEOUT
        deadline = contract.Deadline.after(limit)
        outcome = self._call(
            _exec_words(name, inner, False),
            timeout_s=limit + _PROBE_SPARE_S,
            keep=self.limits.output_bytes,
        )
        if outcome.timed_out or (outcome.code in (124, 137) and deadline.expired()):
            return None
        errors = _without_started(outcome.stderr, name)
        if outcome.code == 125 or lost(outcome.code, errors):
            _refuse_signed_out(outcome)
            raise self._temporary("exec")
        return Completed(
            outcome.code, outcome.stdout, errors, truncated=outcome.truncated
        )

    def responds(self, name: str) -> bool:
        """Tell whether ``sbx exec NAME true`` finishes within its limit."""
        done = self.probe(name, ["true"])
        if done is None:
            return False
        if done.exit_code:
            raise self._temporary("exec")
        return True

    def policy_rules(
        self, name: str | None, *, source: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the rules; method rules have resource_type ``http``."""
        args = ["policy", "ls"]
        if name is not None:
            _word(name)
            args.append(name)
        args.append("--json")
        if source is not None:
            _word(source)
            args += ["--source", source]
        return self._read(args, _rules)

    def policy_log(self, name: str | None) -> dict[str, Any]:
        """Return allowed and blocked requests."""
        args = ["policy", "log"]
        if name is not None:
            _word(name)
            args.append(name)
        return self._read([*args, "--json"], _object)

    def setting(self, key: str) -> str:
        """Return one sbx setting."""
        _word(key)
        return self._read(["settings", "get", key], lambda out: _text(out).strip())

    def secrets(self) -> list[str]:
        """Return the lines that list stored secrets; expected to be empty."""
        return self._read(["secret", "ls"], _listing("No secrets found"))

    def mcp_servers(self) -> list[str]:
        """Return the lines that list MCP servers; expected to be empty."""
        return self._read(["mcp", "ls"], _listing("No MCP servers registered"))

    def templates(self) -> list[dict[str, str]]:
        """Return the cached templates, base images and digests included."""
        # Without both, sbx shows neither a digest nor the pulled base image.
        return self._read(["template", "ls", "--all", "--digests"], _table)

    def disk_usage(self) -> dict[str, Any]:
        """Return ``sbx df --format json``."""
        return self._read(["df", "--format", "json"], _object)

    def daemon_status(self) -> str:
        """Return ``sbx daemon status``."""
        return self._read(["daemon", "status"], _text)

    def daemon_log(self, lines: int) -> str:
        """Return the end of the daemon log."""
        return self._read(
            ["daemon", "logs", "-n", str(int(lines))],
            _text,
            cut_to=self.limits.output_bytes,
        )

    # --- Commands in a sandbox ------------------------------------------------

    # pylint: disable-next=too-many-arguments  # the streams of one command
    def run(
        self,
        name: str,
        argv: Sequence[str],
        *,
        timeout_s: float,
        stdin: bytes | BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> Completed:
        """Run a command with ``sbx exec``; it is never run a second time.

        Without ``stdout`` the output is returned, cut to ``output_bytes``. An
        sbx status of 125 raises exit code 3 or 10, and a failure after the
        command may have started raises 11. A command that the host-side limit
        ended has exit code 124 and ``timed_out``; it may still run inside.
        """
        outcome = self._call(
            _exec_words(name, argv, stdin is not None),
            timeout_s=timeout_s,
            stdin=stdin,
            stdout=stdout,
            keep=self.limits.output_bytes,
        )
        done = Completed(
            124 if outcome.timed_out else outcome.code,
            outcome.stdout,
            _without_started(outcome.stderr, name),
            outcome.timed_out,
            outcome.truncated,
        )
        if done.timed_out:
            return done
        if done.exit_code == 125:
            _refuse_signed_out(outcome)
            raise self._temporary("exec")
        if lost(done.exit_code, done.stderr):
            project = contract.project_of(name)
            look = _STATUS
            if project and name == contract.sandbox_name(project):
                look = f"cabin1 exec --project {project} -- ls -la"
            raise contract.CabinError(
                contract.Exit.CUT_OFF,
                "sbx failed while the command ran; check the project files before "
                "repeating it.",
                next=look,
                changed=contract.Changed.UNKNOWN,
                data={
                    "stdout": _text(done.stdout),
                    "stderr": _text(done.stderr),
                    "truncated": done.truncated,
                },
            )
        return done

    # pylint: disable-next=too-many-arguments  # the streams of one command
    def start(
        self,
        name: str,
        argv: Sequence[str],
        *,
        stdin: BinaryIO | None,
        stdout: BinaryIO,
        stderr: BinaryIO,
    ) -> Session:
        """Start a command for the worker and keep its session open.

        ``stderr`` also gets the message of sbx that it started the sandbox, and
        ``wait`` returns the status of sbx unchanged, 125 included.
        """
        process = sbxrun.popen(
            _exec_words(name, argv, stdin is not None),
            subprocess.DEVNULL if stdin is None else stdin.fileno(),
            stdout.fileno(),
            stderr.fileno(),
            {},
        )
        return _Session(process, self.limits.sbx_kill_after_s)

    # --- What changes something -----------------------------------------------

    def _created(self, name: str, own_deny: bool) -> bool:
        entry = self._find(name)
        if entry is None or entry.status not in ("running", "stopped"):
            return False
        return not own_deny or any(
            is_own_deny(rule, name) for rule in self.policy_rules(name)
        )

    # pylint: disable-next=too-many-arguments  # the settings fixed at creation
    def create(
        self,
        name: str,
        *,
        image: str,
        cpus: int,
        memory_gib: int,
        disk_gib: int,
        own_deny: bool = True,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        """Create a hardened sandbox without workspace and with its deny rule.

        Only an install sandbox may set ``own_deny`` to False, because a deny
        rule would beat its registry allow rules (design section 8). The caller
        has made sure that the name is free. ``environment`` is set inside the
        sandbox; none of it is read from the environment of the host.
        """
        _own(name)
        _word(image)
        if not own_deny and not is_install_name(name):
            raise ValueError(f"{name!r} needs its own deny rule")
        args = ["create", "shell", "--name", name, "-t", image, "--pull", "missing"]
        if own_deny:
            args += ["--deny-network", "**"]
        args += ["--cpus", str(int(cpus)), "--memory", f"{int(memory_gib)}g"]
        args += ["--skills", "off", "--static-mcp", "none"]
        args += [*_env_words(environment or {}), "--no-input"]
        size = {"DOCKER_SANDBOXES_ROOT_SIZE": f"{int(disk_gib)}g"}
        for attempt in range(1, self.limits.sbx_attempts + 1):
            outcome = self._call(
                args, timeout_s=self.limits.create_timeout_s, extra=size
            )
            if outcome.ok:
                return
            if not outcome.timed_out and _NO_IMAGE.search(outcome.errors):
                raise contract.CabinError(
                    contract.Exit.PREREQUISITE,
                    f"sbx could not pull the image {image}; the owner checks the "
                    "registry access and `sbx login`.",
                    next=contract.ASK_OWNER,
                )
            _refuse_signed_out(outcome)
            duplicate = "already exists" in outcome.errors and not outcome.timed_out
            if duplicate and attempt == 1:
                raise contract.CabinError(
                    contract.Exit.CONFLICT,
                    f"A sandbox named {name} already exists.",
                    next=contract.ASK_OWNER,
                )
            if self._happened(lambda: self._created(name, own_deny)):
                return
            if attempt < self.limits.sbx_attempts:
                self._pause(attempt)
        raise self._temporary("create", contract.Changed.UNKNOWN)

    def stop(self, name: str) -> bool:
        """Stop a sandbox. False: it did not stop and is stuck."""
        _own(name)

        def down() -> bool:
            entry = self._find(name)
            return entry is None or entry.status == "stopped"

        for attempt in range(1, self.limits.sbx_attempts + 1):
            outcome = self._call(
                ["stop", name, "--no-input"], timeout_s=self.limits.stop_timeout_s
            )
            if outcome.ok or outcome.missing(name):
                return True
            if outcome.timed_out:
                # A stop that hangs is not tried again (design section 11).
                try:
                    return down()
                except contract.CabinError as error:
                    if error.code is not contract.Exit.TEMPORARY:
                        raise
                    return False
            _refuse_signed_out(outcome)
            if self._happened(down):
                return True
            if attempt < self.limits.sbx_attempts:
                self._pause(attempt)
        return False

    def remove(self, name: str) -> None:
        """Run ``sbx rm --force``. The caller has checked name and ID."""
        _own(name)
        for attempt in range(1, self.limits.sbx_attempts + 1):
            outcome = self._call(
                ["rm", name, "--force", "--no-input"],
                timeout_s=self.limits.stop_timeout_s,
            )
            if outcome.ok or outcome.missing(name):
                return
            _refuse_signed_out(outcome)
            if self._happened(lambda: self._find(name) is None):
                return
            if outcome.timed_out:
                stuck = contract.stuck(name)
                stuck.changed = contract.Changed.UNKNOWN
                raise stuck
            if attempt < self.limits.sbx_attempts:
                self._pause(attempt)
        raise self._temporary("rm", contract.Changed.UNKNOWN)

    def _has_rule(self, name: str, resource: str, decision: str | None = None) -> bool:
        return any(
            of_sandbox(rule, name)
            and resource in rule["resources"]
            and decision in (None, rule["decision"])
            for rule in self.policy_rules(name)
        )

    def deny_rule(self, name: str, resource: str) -> None:
        """Add a deny rule of one sandbox, for example to block a kit rule."""
        _own(name)
        _word(resource)
        self._change(
            ["policy", "deny", "network", "--sandbox", name, resource],
            lambda: self._has_rule(name, resource, "deny"),
        )

    def deny_all(self, name: str) -> None:
        """Add the own ``**`` deny rule of a sandbox."""
        self.deny_rule(name, "**")

    def allow_registry(self, name: str, host: str) -> None:
        """Allow GET and HEAD to ``host:443`` for one install sandbox."""
        if not is_install_name(name) or not _HOST.fullmatch(host):
            raise ValueError(f"no allow rule for {host!r} in {name!r}")
        resource = f"{host}:443"
        self._change(
            ["policy", "allow", "network", "--sandbox", name, resource]
            + ["--method", "GET,HEAD"],
            lambda: self._has_rule(name, resource, "allow"),
        )

    def remove_rule(self, name: str, resource: str) -> None:
        """Remove a rule of one sandbox (``--force`` with ``--no-input``).

        ``**`` is refused: it would lift the own deny rule of the sandbox.
        """
        _own(name)
        _word(resource)
        if resource == "**":
            raise ValueError("the own deny rule of a sandbox is never removed")
        self._change(
            ["policy", "rm", "network", "--sandbox", name]
            + ["--resource", resource, "--force"],
            lambda: not self._has_rule(name, resource),
        )

    def init_policy(self) -> None:
        """Initialize an uninitialized global policy to deny-all."""
        self._change(
            ["policy", "init", "deny-all"],
            lambda: any(is_default_deny(rule) for rule in self.policy_rules(None)),
        )

    def set_setting(self, key: str, value: str) -> None:
        """Change one sbx setting. cabin1 never restarts the daemon."""
        _word(key)
        _word(value)
        self._change(
            ["settings", "set", key, value], lambda: self.setting(key) == value
        )
