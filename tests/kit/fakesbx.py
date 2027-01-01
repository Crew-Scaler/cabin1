"""The replaced sbx: an executable script and the object that controls it.

It answers with outputs built from the samples of sbx 0.57.0 in ``samples/``,
keeps sandboxes and rules in a small state file, records every call, and can
hang, fail or answer with anything on request.

Not taken from samples, so to be checked against the real sbx: the output of
``daemon logs``, the listing for ``policy ls --source kit``, and that ``rm``
needs ``--force`` as ``policy rm`` does.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import signal
import stat
import sys
import tarfile
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from kit.guard import FAKE_MARKER

SAMPLES = Path(__file__).resolve().parent / "samples"
_SWITCHES = set(
    "--no-input --cloud --json --force -f --all -i --interactive -t --tty "
    "-d --detach --digests".split()
)
_VALUES = set(
    "--name --template --pull --deny-network --allow-network --cpus --memory -m "
    "--skills --static-mcp --sandbox --method --resource --source --format -n "
    "-e --env -w --workdir -u --user --env-file --detach-keys --kit -p "
    "--publish".split()
)
# Commands that cabin1 never uses (design sections 3 and 6).
_NEVER = (
    ["login"],
    ["logout"],
    ["reset"],
    ["prune"],
    ["move"],
    ["port"],
    ["secret", "set"],
    ["policy", "reset"],
    ["daemon", "stop"],
    ["daemon", "restart"],
)


def _sample(name: str) -> str:
    return (SAMPLES / name).read_text(encoding="utf-8")


def _parse(argv: Sequence[str]) -> tuple[list[str], dict[str, str], list[str]]:
    """Split a command line into words, flags and the command inside."""
    words: list[str] = []
    flags: dict[str, str] = {}
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--":
            return words, flags, list(argv[index + 1 :])
        name, _, value = item.partition("=")
        # -t is --template for create and --tty for exec.
        takes_value = name in _VALUES or (name == "-t" and words[:1] == ["create"])
        if item.startswith("-") and takes_value:
            if not value:
                index += 1
                value = argv[index] if index < len(argv) else ""
            if name in ("-e", "--env"):  # repeatable, so every one is kept
                flags["--env"] = "\n".join(filter(None, [flags.get("--env"), value]))
            else:
                flags[name] = value
        elif item.startswith("-"):
            flags[name] = value
        else:
            words.append(item)
            if words[0] == "exec" and len(words) == 2:
                inner = list(argv[index + 1 :])
                return words, flags, inner[1:] if inner[:1] == ["--"] else inner
        index += 1
    return words, flags, []


def violations(argv: Sequence[str]) -> list[str]:
    """Say why cabin1 must never make this call."""
    words, flags, _ = _parse(argv)
    found = []
    if "--no-input" not in flags:
        found.append("without --no-input")
    if "--cloud" in flags:
        found.append("with --cloud")
    if words[:2] == ["policy", "approval"] and words[2:3] != ["ls"]:
        found.append("answers a policy approval")
    if any(words[: len(never)] == never for never in _NEVER):
        found.append("command that cabin1 never uses")
    if words[:1] == ["rm"] and "--all" in flags:
        found.append("removes all sandboxes")
    if words[:1] == ["create"] and ({"-p", "--publish"} & set(flags)):
        found.append("publishes a port")
    if any("=" not in item for item in flags.get("--env", "").splitlines()):
        found.append("takes a variable from the host environment")
    return found


@contextlib.contextmanager
def _state(data: Path) -> Iterator[dict[str, Any]]:
    """Read and write the state of the replaced sbx under a lock."""
    with open(data / "state.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = data / "state.json"
        state = json.loads(path.read_text("utf-8"))
        yield state
        draft = data / "state.tmp"
        draft.write_text(json.dumps(state), "utf-8")
        os.replace(draft, path)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_sandbox(status: str = "running", **fields: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "status": status,
        "created_at": _now(),
        "cpus": 2,
        "memory": "4g",
        "image_digest": json.loads(_sample("inspect-running.json"))["image_digest"],
        "ports": [],
        "host_mounts": [],
        "mcp_servers": [],
        "env": {},
        **fields,
    }


def _rule(
    sandbox: str | None,
    resource: str,
    decision: str,
    resource_type: str,
    methods: Sequence[str] = (),
) -> dict[str, Any]:
    ident = str(uuid.uuid4())
    scope = f"sandbox:{sandbox}" if sandbox else "global"
    rule = {
        "id": ident,
        "name": ident,
        "scope": scope,
        "applies_to": scope if sandbox else "all",
        "resource_type": resource_type,
        "decision": decision,
        "resources": [resource],
        "origin": "scoped" if sandbox else "local",
        "layer": "local",
        "status": "active",
        "editable": True,
        "provenance": {"created_via": "added"},
    }
    if sandbox:
        rule["sandbox_id"] = sandbox
    if resource_type == "network":
        rule["actions"] = ["net:connect:tcp", "net:connect:udp"]
    if methods:
        rule["actions"] = [f"http:request:{method.lower()}" for method in methods]
        rule["methods"] = list(methods)
        rule["http_targets"] = [{"host": resource, "path": "/**"}]
    return rule


class FakeSbx:
    """Controls the replaced sbx from a test."""

    def __init__(self, data: Path, bin_dir: Path) -> None:
        self.data = data
        data.mkdir(parents=True)
        bin_dir.mkdir(parents=True, exist_ok=True)
        rules = json.loads(_sample("policy-own-deny.json"))["rules"]
        state = {
            "sandboxes": {},
            "rules": [r for r in rules if r["scope"] == "global"],
            "settings": {
                "ssh.agentForwardingEnabled": _sample("settings-get.txt").strip()
            },
            "faults": [],
        }
        (data / "state.json").write_text(json.dumps(state), "utf-8")
        self.program = bin_dir / "sbx"
        tests = Path(__file__).resolve().parents[1]
        self.program.write_text(
            f"#!{sys.executable} -BI\n# {FAKE_MARKER}\nimport sys\n"
            f"sys.path.insert(0, {str(tests)!r})\n"
            "from kit.fakesbx import main\n"
            f"sys.exit(main({str(data)!r}, sys.argv[1:]))\n",
            "utf-8",
        )
        self.program.chmod(0o755)

    # pylint: disable-next=too-many-arguments  # the ways an answer can go wrong
    def on(
        self,
        *words: str,
        contains: str | None = None,
        exit: int | None = None,  # pylint: disable=redefined-builtin
        stdout: str | None = None,
        stderr: str | None = None,
        hang: bool = False,
        ignore_term: bool = False,
        delay: float = 0.0,
        apply: bool | None = None,
        times: int | None = None,
    ) -> None:
        """Script the answer to calls that start with these words (``*``: all).

        ``contains`` also asks for one argument. ``apply`` says whether the
        normal effect happens; by default it does unless the call fails or
        hangs. ``hang`` lasts as long as the test folder exists.
        """
        fault = {
            "words": list(words),
            "contains": contains,
            "exit": exit,
            "stdout": stdout,
            "stderr": stderr,
            "hang": hang,
            "ignore_term": ignore_term,
            "delay": delay,
            "apply": not hang and exit in (None, 0) if apply is None else apply,
            "times": times,
        }
        with _state(self.data) as state:
            state["faults"].insert(0, fault)

    def calls(self) -> list[dict[str, Any]]:
        """Return every call: argv, env, inherited descriptors and stdin."""
        path = self.data / "calls.jsonl"
        lines = path.read_text("utf-8").splitlines() if path.exists() else []
        calls = [json.loads(line) for line in lines]
        for call in calls:
            call["stdin"] = None
            if call["stdin_file"]:
                raw = Path(call["stdin_file"]).read_bytes()
                call["stdin"] = raw.decode("utf-8", "replace")
        return calls

    def wait_for_call(self, word: str, timeout: float = 20.0) -> None:
        """Wait until a call of this command was recorded."""
        end = time.monotonic() + timeout
        while not any(word in call["argv"] for call in self.calls()):
            if time.monotonic() > end:
                raise AssertionError(f"sbx {word} was not called")
            time.sleep(0.02)

    def assert_clean(self) -> None:
        """Fail for any call that cabin1 must never make."""
        bad = [
            f"sbx {' '.join(call['argv'])}: {', '.join(violations(call['argv']))}"
            for call in self.calls()
            if violations(call["argv"])
        ]
        if bad:
            raise AssertionError("forbidden sbx calls:\n" + "\n".join(bad))

    def assert_no_inherited(self, folder: Path) -> None:
        """Fail if a call got a descriptor of a file below ``folder``."""
        files = {}
        for path in folder.rglob("*"):
            info = path.lstat()
            files[info.st_dev, info.st_ino] = path
        for call in self.calls():
            for device, inode in call["inherited"]:
                if (device, inode) in files:
                    raise AssertionError(
                        f"sbx {' '.join(call['argv'])} inherited "
                        f"{files[device, inode].name}"
                    )

    def sandboxes(self) -> dict[str, dict[str, Any]]:
        """Return the sandboxes by name."""
        with _state(self.data) as state:
            return state["sandboxes"]

    def rules(self) -> list[dict[str, Any]]:
        """Return all policy rules."""
        with _state(self.data) as state:
            return state["rules"]

    def add_sandbox(self, name: str, status: str = "running", **fields: Any) -> str:
        """Add a sandbox that nobody created through sbx; return its ID."""
        with _state(self.data) as state:
            state["sandboxes"][name] = _new_sandbox(status, **fields)
            return str(state["sandboxes"][name]["id"])

    def set_sandbox(self, name: str, **fields: Any) -> None:
        """Change a sandbox, for example its status or ports."""
        with _state(self.data) as state:
            state["sandboxes"][name].update(fields)

    def remove_sandbox(self, name: str) -> None:
        """Remove a sandbox and its rules, as if done outside cabin1."""
        with _state(self.data) as state:
            _remove(state, name)

    def add_rule(
        self,
        sandbox: str | None,
        resource: str,
        decision: str = "allow",
        resource_type: str = "network",
    ) -> None:
        """Add a rule that cabin1 did not add; no sandbox means global."""
        with _state(self.data) as state:
            state["rules"].append(_rule(sandbox, resource, decision, resource_type))

    def set_setting(self, key: str, value: str) -> None:
        """Change a setting, for example SSH agent forwarding."""
        with _state(self.data) as state:
            state["settings"][key] = value


# --- The executable ---------------------------------------------------------

Answer = tuple[int, str, str]


def _remove(state: dict[str, Any], name: str) -> None:
    del state["sandboxes"][name]
    state["rules"] = [r for r in state["rules"] if r.get("sandbox_id") != name]


def _missing(name: str, sample: str, code: int) -> Answer:
    return code, "", _sample(sample).replace("trial-none", name)


def _ports(box: dict[str, Any]) -> list[Any]:
    """Return what sbx 0.57.0 shows: a stopped sandbox shows no published port."""
    return [] if box["status"] == "stopped" else list(box["ports"])


def _listed(name: str, box: dict[str, Any]) -> dict[str, Any]:
    entry = {
        "name": name,
        "id": box["id"],
        "agent": "shell",
        "status": box["status"],
        "last_used_at": box["created_at"],
        "cpus": box["cpus"],
        "memory": box["memory"],
        "memory_mib": int(box["memory"].rstrip("g")) * 1024,
        "created_at": box["created_at"],
        "effective_working_dir": "/home/agent/workspace",
    }
    if _ports(box):
        entry["ports"] = _ports(box)
    return entry


def _inspected(name: str, box: dict[str, Any]) -> dict[str, Any]:
    seen: dict[str, Any] = json.loads(_sample("inspect-running.json"))
    # No sample shows that ``inspect`` reports the environment, so it does not.
    hidden = ("status", "ports", "env", "cold", "unlisted")
    seen.update({k: v for k, v in box.items() if k not in hidden})
    seen.update(name=name, state=box["status"], network=name)
    # "unlisted": no list of MCP servers, as T-07 met it after a daemon restart.
    # A start brings the list back, unless the value is "stays".
    if box.get("unlisted"):
        del seen["mcp_servers"]
    # "cold": not started yet, so sbx has no MCP gateway for it.
    if box.get("cold") and box["status"] == "stopped":
        seen["mcp_gateway"] = False
        del seen["mcp_mode"], seen["mcp_servers"]
    if _ports(box):
        seen["ports"] = _ports(box)
    return seen


def _ls(state: dict[str, Any], _w: list[str], flags: dict[str, str]) -> Answer:
    entries = [_listed(n, b) for n, b in sorted(state["sandboxes"].items())]
    if "--json" in flags:
        return 0, json.dumps(entries, indent=2) + "\n", ""
    return 0, "".join(f"{e['name']} {e['status']}\n" for e in entries), ""


def _inspect(state: dict[str, Any], words: list[str], _f: dict[str, str]) -> Answer:
    name = words[1]
    if name not in state["sandboxes"]:
        return _missing(name, "err-inspect-missing.txt", 1)
    seen = _inspected(name, state["sandboxes"][name])
    return 0, json.dumps(seen, indent=2) + "\n", ""


def _create(state: dict[str, Any], _w: list[str], flags: dict[str, str]) -> Answer:
    name = flags.get("--name", "")
    if name in state["sandboxes"]:
        return 1, "", _sample("err-create-duplicate.txt").replace("trial-c-run", name)
    image = flags.get("-t") or flags.get("--template") or ""
    fields: dict[str, Any] = {}
    if "@" in image:
        fields["image_digest"] = image.split("@", 1)[1]
    if "--cpus" in flags:
        fields["cpus"] = int(flags["--cpus"])
    if "--memory" in flags:
        fields["memory"] = flags["--memory"]
    if "--env" in flags:
        pairs = flags["--env"].split("\n")
        fields["env"] = dict(pair.split("=", 1) for pair in pairs)
    state["sandboxes"][name] = _new_sandbox(**fields)
    if flags.get("--deny-network"):
        rule = _rule(name, flags["--deny-network"], "deny", "network")
        state["rules"].append(rule)
    return 0, "", ""


def _stop(state: dict[str, Any], words: list[str], flags: dict[str, str]) -> Answer:
    name = words[1]
    if name not in state["sandboxes"]:
        return _missing(name, "err-inspect-missing.txt", 1)
    state["sandboxes"][name]["status"] = "stopped"
    if "--json" in flags:
        return 0, _sample("stop.json").replace("trial-c-run", name), ""
    return 0, "", ""


def _rm(state: dict[str, Any], words: list[str], flags: dict[str, str]) -> Answer:
    name = words[1]
    if name not in state["sandboxes"]:
        return _missing(name, "err-inspect-missing.txt", 1)
    if not {"--force", "-f"} & set(flags):
        return 1, "", "error: prompts are disabled; use --force\n"
    _remove(state, name)
    return 0, "", ""


# pylint: disable-next=too-many-return-statements  # one for each subcommand
def _policy(state: dict[str, Any], words: list[str], flags: dict[str, str]) -> Answer:
    action = words[1] if len(words) > 1 else ""
    name = flags.get("--sandbox")
    if action == "ls":
        rules = state["rules"]
        if len(words) > 2:
            rules = [r for r in rules if r.get("sandbox_id") in (None, words[2])]
        if flags.get("--source"):
            rules = [
                r
                for r in rules
                if r.get("provenance", {}).get("created_via") == flags["--source"]
            ]
        return 0, json.dumps({"rules": rules}, indent=2) + "\n", ""
    if action == "log":
        return 0, json.dumps({"allowed": [], "blocked": []}) + "\n", ""
    if action == "approval":
        return 0, _sample("approval-ls-empty.txt"), ""
    if action == "init":
        return 0, "", ""
    if name is not None and name not in state["sandboxes"]:
        return _missing(name, "err-inspect-missing.txt", 1)
    if action in ("allow", "deny"):
        methods = [m for m in flags.get("--method", "").split(",") if m]
        kind = "http" if "--method" in flags else "network"
        state["rules"].append(_rule(name, words[3], action, kind, methods))
        return 0, "", ""
    if action == "rm":
        if "--force" not in flags:
            return 1, "", "error: prompts are disabled; use --force\n"
        state["rules"] = [
            r
            for r in state["rules"]
            if r.get("sandbox_id") != name
            or flags.get("--resource") not in r["resources"]
        ]
        return 0, "", ""
    return 2, "", "fake sbx: unknown policy command\n"


def _empty_backup() -> str:
    """The archive that cabin1's backup script gives for an empty project."""
    content = io.BytesIO()
    with tarfile.open(
        fileobj=content, mode="w", format=tarfile.USTAR_FORMAT
    ) as archive:
        top = tarfile.TarInfo("files")
        top.type = tarfile.DIRTYPE
        archive.addfile(top)
        end = tarfile.TarInfo("cabin1/skipped.json")
        end.size = 2
        archive.addfile(end, io.BytesIO(b"[]"))
    return content.getvalue().decode("ascii")


def _exec(
    state: dict[str, Any], words: list[str], inner: list[str]
) -> tuple[Answer, str]:
    """Return the answer and what sbx prints before the command starts."""
    name = words[1] if len(words) > 1 else ""
    if name not in state["sandboxes"]:
        return _missing(name, "err-exec-missing.txt", 125), ""
    before = ""
    if state["sandboxes"][name]["status"] != "running":
        state["sandboxes"][name]["status"] = "running"
        state["sandboxes"][name].pop("cold", None)
        if state["sandboxes"][name].get("unlisted") != "stays":
            state["sandboxes"][name].pop("unlisted", None)
        before = _sample("exec-started.stderr").replace("trial-c-run", name)
    if any("cabin1/skipped.json" in part for part in inner):
        # cabin1's backup script; a fake project has no files.
        nothing = hashlib.sha256(b"[]").hexdigest() + "\n"
        return (0, _empty_backup() if "pack" in inner else nothing, ""), before
    if "no-such-command" in inner:
        return (127, "", _sample("err-nocmd.txt")), before
    return (0, "", ""), before


def _settings(state: dict[str, Any], words: list[str], _f: dict[str, str]) -> Answer:
    if words[1] == "set":
        state["settings"][words[2]] = words[3]
        return 0, "", ""
    return 0, state["settings"].get(words[2], "") + "\n", ""


def _fixed(_s: dict[str, Any], words: list[str], flags: dict[str, str]) -> Answer:
    # Only with both does sbx list the base images and their digests.
    every = "--all" in flags and "--digests" in flags
    listing = "template-ls.txt" if every else "template-ls-plain.txt"
    texts = {
        "version": lambda: _sample("version.txt"),
        "secret ls": lambda: _sample("secret-ls-empty.txt"),
        "mcp ls": lambda: _sample("mcp-ls-empty.txt"),
        "template ls": lambda: _sample(listing),
        "df": lambda: _sample("df.json"),
        "daemon status": lambda: _sample("daemon-status.txt"),
        "daemon logs": lambda: "",
    }
    for count in (2, 1):
        text = texts.get(" ".join(words[:count]))
        if text:
            return 0, text(), ""
    return 2, "", "fake sbx: unknown command\n"


_COMMANDS: dict[str, Callable[[dict[str, Any], list[str], dict[str, str]], Answer]]
_COMMANDS = {
    "ls": _ls,
    "inspect": _inspect,
    "create": _create,
    "stop": _stop,
    "rm": _rm,
    "policy": _policy,
    "settings": _settings,
}


def _inherited() -> list[tuple[int, int]]:
    """Return the regular files this process got beyond its standard streams."""
    found = []
    for number in range(3, 256):
        try:
            info = os.fstat(number)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            found.append((info.st_dev, info.st_ino))
    return found


def _record(data: Path, argv: Sequence[str], flags: dict[str, str]) -> None:
    inherited = _inherited()
    stdin_file = None
    if {"-i", "--interactive"} & set(flags) and not sys.stdin.isatty():
        stdin_file = str(data / f"stdin-{uuid.uuid4().hex}")
        Path(stdin_file).write_bytes(sys.stdin.buffer.read())
    call = {
        "argv": list(argv),
        "env": dict(os.environ),
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "inherited": inherited,
        "stdin_file": stdin_file,
    }
    with open(data / "calls.jsonl", "a", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.write(json.dumps(call) + "\n")


def _take_fault(
    state: dict[str, Any], words: list[str], argv: Sequence[str]
) -> dict[str, Any] | None:
    for fault in state["faults"]:
        wanted = fault["words"]
        if wanted not in (["*"], words[: len(wanted)]):
            continue
        if fault["contains"] is not None and fault["contains"] not in argv:
            continue
        if fault["times"] == 0:
            continue
        if fault["times"] is not None:
            fault["times"] -= 1
        return dict(fault)
    return None


def _answer(
    state: dict[str, Any], words: list[str], flags: dict[str, str], inner: list[str]
) -> tuple[Answer, str]:
    if words[:1] == ["exec"]:
        return _exec(state, words, inner)
    handler = _COMMANDS.get(words[0] if words else "", _fixed)
    return handler(state, words, flags), ""


def main(folder: str, argv: Sequence[str]) -> int:
    """Run as sbx."""
    data = Path(folder)
    words, flags, inner = _parse(argv)
    with _state(data) as state:
        fault = _take_fault(state, words, argv)
    if fault and fault["ignore_term"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    _record(data, argv, flags)
    if violations(argv):
        print(f"fake sbx: refused: {violations(argv)}", file=sys.stderr)
        return 64
    (code, out, err), before = (0, "", ""), ""
    if fault is None or fault["apply"]:
        with _state(data) as state:
            (code, out, err), before = _answer(state, words, flags, inner)
    sys.stderr.write(before)
    if fault:
        time.sleep(fault["delay"])
        code = code if fault["exit"] is None else fault["exit"]
        out = out if fault["stdout"] is None else fault["stdout"]
        err = err if fault["stderr"] is None else fault["stderr"]
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.stdout.flush()
    sys.stderr.flush()
    if fault and fault["hang"]:
        while data.exists():
            time.sleep(0.05)
    return int(code)
