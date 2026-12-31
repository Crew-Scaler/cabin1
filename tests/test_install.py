"""Tests of ``cabin1 install`` (unit D5, design 8 and 11), kind A.

cabin1 runs as a real process. The replaced sbx of the kit is extended here:
``sbx exec`` runs in a folder of the host that stands for the sandbox, so the
scripts of cabin1 really move files. ``uv``, ``npm`` and pip are simulated; a
control file makes them fail or wait. The same file also serves as cabin1 and
as its worker, where a test needs another release or a smaller size limit.

Tests that end a successful install need unit D6 (``cabin1.packages`` and
``cabin1.lockfile``); they say so.
"""

# One test module for each module of a unit, as tests/run.py lists them.
# pylint: disable=too-many-lines
from __future__ import annotations

import base64
import io
import json
import os
import signal
import subprocess  # nosec B404  # runs the sandbox side scripts
import sys
import tarfile
import time
import tomllib
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from kit import common
from kit import env as kit_env
from kit import fakesbx, jsoncheck, processes
from kit.clock import OffsetClock

from cabin1 import contract, state

PROGRAM = Path(__file__).resolve()
TESTS = PROGRAM.parent
PROJECT = "t-1"
SANDBOX = "cabin1-t-1"
INSTALL = ["install", "--project", PROJECT]
PYPI = ["files.pythonhosted.org:443", "pypi.org:443"]
NPM = ["registry.npmjs.org:443"]
EARLIER = "sha256:" + "1" * 64
NEWER = "sha256:" + "2" * 64
# A worker that is killed during a create leaves its watchdog waiting this long for
# the sandbox. The kit's kill at a step is not always immediate, so it can happen.
SHORT = {
    "sbx_retry_wait_s": 0,
    "sbx_kill_after_s": 1,
    "inner_kill_after_s": 1,
    "create_timeout_s": 20,
}
# The steps before the packages are replaced; no unit D6 is needed to stop there.
EARLY_STEPS = ("export", "create", "rules", "copy", "install", "stream", "delete")

# --- Fixtures ----------------------------------------------------------------

UV_PROJECT = """[project]
name = "demo"
version = "0.1.0"
requires-python = ">=3.14"
dependencies = ["idna", "lib"]

[tool.uv.sources]
lib = { path = "libs/lib" }
"""
UV_LIB = '[project]\nname = "lib"\nversion = "0.1.0"\n'
UV_LOCK = """version = 1

[[package]]
name = "demo"
version = "0.1.0"
source = { virtual = "." }

[[package]]
name = "idna"
version = "3.10"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "lib"
version = "0.1.0"
source = { directory = "libs/lib" }
"""
UV_FILES = {
    "pyproject.toml": UV_PROJECT,
    "uv.lock": UV_LOCK,
    "libs/lib/pyproject.toml": UV_LIB,
    "main.py": "print('source code')\n",
    "libs/lib/lib.py": "VALUE = 1\n",
    "fixtures/package.json": '{"name": "not-a-local-package"}\n',
}
NPM_PACKAGES = {
    "": {"name": "root", "workspaces": ["packages/*"]},
    "packages/a": {"name": "a", "version": "1.0.0"},
    "node_modules/a": {"resolved": "packages/a", "link": True},
    "node_modules/dep": {"version": "2.0.0"},
    "packages/a/node_modules/dep": {"version": "1.0.0"},
}
NPM_FILES = {
    "package.json": '{"name": "root", "workspaces": ["packages/*"]}\n',
    "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": NPM_PACKAGES}),
    "packages/a/package.json": '{"name": "a", "version": "1.0.0"}\n',
    "packages/a/index.js": "console.log('source code')\n",
}
PIP_FILES = {
    "requirements.txt": "-r requirements/base.txt\n",
    "requirements/base.txt": "idna==3.10 --hash=sha256:" + "0" * 64 + "\n",
    "app.py": "print('source code')\n",
}


# --- The sandbox side of the replaced sbx -------------------------------------


def _say(out: str = "", err: str = "", code: int = 0) -> int:
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


def _control(boxes: Path) -> dict[str, Any]:
    path = boxes / "control.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def _set_control(boxes: Path, control: dict[str, Any]) -> None:
    draft = boxes / "control.tmp"
    draft.write_text(json.dumps(control), "utf-8")
    os.replace(draft, boxes / "control.json")


def _tree(folder: Path) -> list[str]:
    """Return the files and links below a folder."""
    found = []
    for path, folders, files in os.walk(folder):
        links = [n for n in folders if os.path.islink(os.path.join(path, n))]
        for name in files + links:
            found.append(os.path.relpath(os.path.join(path, name), folder))
    return sorted(found)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")


def _uv_sync(box: Path) -> None:
    """Install what ``uv.lock`` names, but not the local packages."""
    lock = tomllib.loads((box / "uv.lock").read_text("utf-8"))
    for package in lock.get("package", []):
        if "registry" in package.get("source", {}):
            name = f"{package['name']}-{package['version']}"
            _write(box / ".venv" / "lib" / name, package["version"])
    (box / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    python = box / ".venv" / "bin" / "python"
    if not python.is_symlink():  # the offline build runs after an install
        python.symlink_to(sys.executable)


def _npm_lock(box: Path, words: list[str]) -> None:
    """Do what ``npm install`` and ``npm update`` do to the lockfile only."""
    path = box / "package-lock.json"
    if not path.exists():
        path.write_text(NPM_FILES["package-lock.json"], "utf-8")
    if words[1] == "update":
        lock = json.loads(path.read_text("utf-8"))
        lock["packages"][f"node_modules/{words[2]}"]["version"] = "2.1.0"
        path.write_text(json.dumps(lock), "utf-8")


def _npm_ci(box: Path) -> None:
    """Build the ``node_modules`` that ``package-lock.json`` describes."""
    lock = json.loads((box / "package-lock.json").read_text("utf-8"))
    for key, entry in lock["packages"].items():
        if "node_modules/" not in key:
            continue
        target = box / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry.get("link"):
            target.symlink_to(os.path.relpath(box / entry["resolved"], target.parent))
        else:
            _write(target / "package.json", json.dumps({"version": entry["version"]}))


def _tool(data: Path, boxes: Path, name: str, box: Path, words: list[str]) -> int:
    """Run one simulated package tool as the control file says."""
    tool = {"uv": "uv", "npm": "npm", ".venv/bin/python": "pip"}[words[0]]
    with fakesbx._state(data) as held:  # pylint: disable=protected-access
        image = held["sandboxes"][name]["image_digest"]
        rules = [r for r in held["rules"] if r.get("sandbox_id") == name]
    entry = {
        "box": name,
        "argv": words,
        "files": _tree(box),
        "at": time.monotonic(),
        "image": image,
        "allowed": sorted(
            resource
            for rule in rules
            if rule["decision"] == "allow" and rule.get("methods") == ["GET", "HEAD"]
            for resource in rule["resources"]
        ),
    }
    with open(boxes / "tools.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")
    control = _control(boxes)
    wanted = control.get(tool, {})
    if wanted.get("wait"):
        (boxes / "waiting").touch()
        while _control(boxes).get(tool, {}).get("wait"):
            with fakesbx._state(data) as held:  # pylint: disable=protected-access
                if name not in held["sandboxes"]:
                    return _say(err="error: context canceled\n", code=137)
            time.sleep(0.05)
        wanted = _control(boxes).get(tool, {})
    if wanted.get("code") and wanted.get("times", 1) > 0:
        if "times" in wanted:
            wanted["times"] -= 1
            _set_control(boxes, {**control, tool: wanted})
        return _say(err=wanted.get("stderr", "tool failed\n"), code=wanted["code"])
    if words[:2] == ["uv", "lock"]:
        _write(box / "uv.lock", UV_LOCK)
    elif tool == "uv":
        _uv_sync(box)
    elif words[:2] == ["npm", "--version"]:
        return _say("11.12.0\n")
    elif tool == "npm" and words[1] == "ci":
        _npm_ci(box)
    elif tool == "npm":
        _npm_lock(box, words)
    else:
        _write(box / ".venv" / "lib" / "idna-3.10", "3.10")
    return 0


def _script(boxes: Path, box: Path, words: list[str], stdin: str | None) -> int:
    """Run one of the Python scripts of cabin1 in the folder of the sandbox."""
    control = _control(boxes)
    if "tarfile" in words[3] and "stdout.buffer" in words[3] and "pack" in control:
        sys.stdout.buffer.write(base64.b64decode(control["pack"]))
        return 0
    if "globs" in words[-1] and "export" in control:
        return _say(control["export"])
    sys.stdout.flush()
    with open(stdin or os.devnull, "rb") as source:
        done = subprocess.run(  # nosec B603  # the scripts of cabin1
            [sys.executable, *words[1:]], cwd=box, stdin=source, check=False
        )
    return done.returncode


def _guest(
    data: Path, boxes: Path, name: str, inner: list[str], stdin: str | None
) -> int:
    """Run a command of ``sbx exec`` in the folder of its sandbox."""
    words = inner[3:] if inner[0].endswith("timeout") else inner
    box = boxes / name / "workspace"
    box.mkdir(parents=True, exist_ok=True)
    if words[0] == "printenv":
        return 1
    if words[:2] == ["python3", "-I"]:
        return _script(boxes, box, words, stdin)
    if words[:3] == ["python3", "-m", "venv"]:
        (box / words[3] / "bin").mkdir(parents=True, exist_ok=True)
        (box / words[3] / "bin" / "python").symlink_to(sys.executable)
        return 0
    if words[0] in ("rm", "cat", "sh"):
        sys.stdout.flush()
        done = subprocess.run(  # nosec B603  # what cabin1 runs on its files
            [f"/bin/{words[0]}", *words[1:]], cwd=box, check=False
        )
        return done.returncode
    if words[0] in ("uv", "npm", ".venv/bin/python"):
        return _tool(data, boxes, name, box, words)
    return 0


def _add_kit_rules(data: Path, boxes: Path, name: str) -> None:
    """Add the allow rules that a kit ships with the sandbox, if told to."""
    with fakesbx._state(data) as held:  # pylint: disable=protected-access
        for resource in _control(boxes).get("kit", []):
            rule = fakesbx._rule(  # pylint: disable=protected-access
                name, resource, "allow", "network"
            )
            rule["provenance"] = {"created_via": "kit"}
            if not any(
                r.get("sandbox_id") == name and r["provenance"] == rule["provenance"]
                for r in held["rules"]
                if r["resources"] == [resource]
            ):
                held["rules"].append(rule)


def guest_main(data: str, boxes: str, argv: list[str]) -> int:
    """Run as sbx."""
    # pylint: disable=protected-access  # the parts of the replaced sbx
    words, flags, inner = fakesbx._parse(argv)
    if words[:2] == ["policy", "allow"]:
        _add_kit_rules(Path(data), Path(boxes), flags["--sandbox"])
    if words[:1] != ["exec"] or fakesbx.violations(argv):
        return fakesbx.main(data, argv)
    folder = Path(data)
    with fakesbx._state(folder) as held:
        fault = fakesbx._take_fault(held, words, argv)
    before = set(folder.glob("stdin-*"))
    fakesbx._record(folder, argv, flags)
    stdin = None
    if "-i" in flags:
        stdin = str(max(set(folder.glob("stdin-*")) - before, key=os.path.getmtime))
    if fault and not fault["apply"]:
        sys.stderr.write(fault["stderr"] or "")
        while fault["hang"] and folder.exists():
            time.sleep(0.05)
        return int(fault["exit"] or 0)
    with fakesbx._state(folder) as held:
        (code, out, err), started = fakesbx._exec(held, words, inner)
    sys.stderr.write(started)
    if code:
        return _say(out, err, code)
    return _guest(folder, Path(boxes), words[1], inner, stdin)


# --- cabin1 as this file, for patches that the worker needs -------------------


def _patched() -> None:
    """Apply what the test wrote into ``patch.json`` of the state folder."""
    # pylint: disable-next=import-outside-toplevel
    from cabin1 import install

    path = contract.state_root() / "patch.json"
    patch = json.loads(path.read_text("utf-8")) if path.exists() else {}
    if "share" in patch:
        contract.share_dir = lambda: Path(patch["share"])
    if "gib" in patch:
        setattr(install, "GIB", patch["gib"])


def as_cabin1(argv: list[str]) -> int:
    """Run as cabin1 or, with ``--worker``, as its worker."""
    # pylint: disable-next=import-outside-toplevel
    from cabin1 import worker

    if argv[:1] == ["--worker"]:
        _patched()
        return worker.main([sys.stdin.read()])
    setattr(
        worker,
        "_command_line",
        lambda: [sys.executable, str(PROGRAM), "--worker"],
    )
    _patched()
    return contract.main(argv)


# --- The host of a test -------------------------------------------------------


class Host:
    """One isolated host with a project and dependency files in its sandbox."""

    def __init__(self, program: Path | None = None) -> None:
        options: dict[str, Any] = {} if program is None else {"program": program}
        self.env = kit_env.Env(**options)
        self.boxes = self.env.root / "boxes"
        self.boxes.mkdir()
        self.project = self.boxes / SANDBOX / "workspace"
        self.project.mkdir(parents=True)
        self.env.fake.program.write_text(
            f"#!{sys.executable} -BI\n# cabin1-fake-sbx\nimport sys\n"
            f"sys.path.insert(0, {str(TESTS)!r})\n"
            "from test_install import guest_main\n"
            f"sys.exit(guest_main({str(self.env.fake.data)!r}, "
            f"{str(self.boxes)!r}, sys.argv[1:]))\n",
            "utf-8",
        )

    def close(self) -> None:
        """Release what still waits and remove the host."""
        _set_control(self.boxes, {})
        self.env.close()

    def configure(self, **limits: int) -> None:
        """Write the owner configuration."""
        config = {"format": contract.FORMAT, "limits": {**SHORT, **limits}}
        (self.env.state / "config.json").write_text(json.dumps(config), "utf-8")

    def files(self, files: dict[str, str]) -> None:
        """Put files into the project."""
        for name, text in files.items():
            _write(self.project / name, text)

    def control(self, **tools: Any) -> None:
        """Say how the tools behave."""
        _set_control(self.boxes, tools)

    def create(self) -> None:
        """Add a project and its stopped sandbox, as ``create`` leaves them."""
        digest = contract.image_pin().digest
        sandbox_id = self.env.fake.add_sandbox(
            SANDBOX, status="stopped", image_digest=digest
        )
        self.env.fake.add_rule(SANDBOX, "**", "deny")
        record = common.project_record(PROJECT, sandbox_id, image_digest=digest)
        with mock.patch.object(contract, "state_root", lambda: self.env.state):
            state.save_project(record)
        self.configure()

    def tools(self) -> list[dict[str, Any]]:
        """Return what the simulated tools were run with."""
        path = self.boxes / "tools.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]

    def installs(self) -> list[str]:
        """Return the install sandboxes that exist."""
        return [n for n in self.env.fake.sandboxes() if ".install-" in n]

    def install_rules(self) -> list[dict[str, Any]]:
        """Return the rules of install sandboxes."""
        return [r for r in self.env.fake.rules() if ".install-" in r["scope"]]

    def calls(self, command: str) -> list[list[str]]:
        """Return the sbx calls of one command."""
        return [c["argv"] for c in self.env.fake.calls() if c["argv"][0] == command]

    def stages(self) -> list[Path]:
        """Return the staging folders in the project sandbox."""
        return list((self.boxes / SANDBOX).glob(".cabin1-install-*"))

    def records(self, folder: str) -> list[dict[str, Any]]:
        """Return the records of one folder of the project."""
        found = self.env.state / "projects" / PROJECT / folder
        return [
            json.loads(path.read_text("utf-8")) for path in sorted(found.glob("*.json"))
        ]

    def record(self) -> dict[str, Any]:
        """Return the project record."""
        path = self.env.state / "projects" / PROJECT / "project.json"
        found: dict[str, Any] = json.loads(path.read_text("utf-8"))
        return found

    def wait_for(self, what: Callable[[], object], timeout: float = 30.0) -> None:
        """Wait until something holds."""
        end = time.monotonic() + timeout
        while not what():
            if time.monotonic() > end:
                raise AssertionError("it did not happen in time")
            time.sleep(0.05)


class InstallCase(unittest.TestCase):
    """Base class: a host with a project."""

    PROGRAM: Path | None = None

    def setUp(self) -> None:
        self.host = self.make_host()
        self.fake = self.host.env.fake

    def make_host(self) -> Host:
        """Return a fresh host that is removed after the test."""
        host = Host(self.PROGRAM)
        self.addCleanup(host.close)
        host.create()
        return host

    def install(self, *extra: str, code: int = 0) -> dict[str, Any]:
        """Run ``install``, check its exit code and return the JSON object."""
        result = self.host.env.run(*INSTALL, *extra, timeout=120)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data

    def assert_gone(self) -> None:
        """No install sandbox and no rule of one is left."""
        self.host.env.settle()
        self.assertEqual(self.host.installs(), [])
        self.assertEqual(self.host.install_rules(), [])

    def assert_clean(self) -> None:
        """Nothing of the install is left and the project sandbox is stopped."""
        self.assert_gone()
        self.assertEqual(self.host.stages(), [])
        self.assertEqual(self.host.records("operations"), [])
        self.assertEqual(self.fake.sandboxes()[SANDBOX]["status"], "stopped")

    def old_packages(self) -> None:
        """Give the project packages of an earlier install."""
        self.host.files({".venv/old": "old", "node_modules/old": "old"})

    def assert_old_packages(self) -> None:
        """The packages of the earlier install are still in place, alone."""
        self.assertEqual(_tree(self.host.project / ".venv"), ["old"])
        self.assertEqual(_tree(self.host.project / "node_modules"), ["old"])


# --- Requirements files ---------------------------------------------------------

HASH = " --hash=sha256:" + "0" * 64


def _named(text: str | bytes) -> Any:
    """Read a requirements file as the export does."""
    # pylint: disable-next=import-outside-toplevel
    from cabin1 import install

    data = text.encode() if isinstance(text, str) else text
    # pylint: disable-next=protected-access
    return install._named_by("requirements.txt", "requirements", data, PROJECT)


class RequirementsTest(unittest.TestCase):
    """A requirements file cannot hang cabin1 or make pip build (design 4, 8)."""

    def refused(self, text: str | bytes, line: int | None = None) -> str:
        """Expect exit code 8 and return the message."""
        with self.assertRaises(contract.CabinError) as caught:
            _named(text)
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        message = caught.exception.message
        self.assertIn("requirements.txt", message)
        if line:
            self.assertIn(f"Line {line} ", message)
        return message

    def test_blank_lines_take_little_time(self) -> None:
        """Many empty lines or spaces are read at once."""
        for text in ("\n" * 100_000, " \n" * 60_000, " " * 200_000, "\t\n" * 60_000):
            with self.subTest(start=text[:2]):
                started = time.monotonic()
                self.assertEqual(_named(text).files, {})
                self.assertLess(time.monotonic() - started, 3)

    def test_size_limit(self) -> None:
        """A file of many megabytes is not read line by line."""
        self.assertIn("larger", self.refused("# x\n" * (2 * 1024 * 1024)))

    def test_options_that_let_pip_build(self) -> None:
        """``--no-binary`` in every spelling that pip takes, and its like."""
        cases = (
            "--no-binary :all:",
            "--no-binary=:all:",
            "--no-binary=idna",
            "--no-bin :all:",
            "--pre --no-binary :all:",
            "--pre\t--no-binary=:all:",
            '--pre "--no-binary=:all:"',
            "--no-bin\\\nary :all:",
            f"idna==3.10{HASH} --no-binary :all:",
            "--only-binary :none:",
            "--only-binary=:all:,:none:",
            "--${PIP_UPLOADED_PRIOR_TO} x",
            "-e .",
            "--editable=./libs/lib",
            "--global-option=x",
            "--use-feature=fast-deps",
        )
        for case in cases:
            with self.subTest(case=case):
                self.refused(f"idna==3.10{HASH}\n{case}\n", line=2)

    def test_another_encoding(self) -> None:
        """pip would read another text than cabin1 checks."""
        hidden = "+AC0ALQ-no-binary :all:\n"
        self.refused(f"# -*- coding: utf-7 -*-\n{hidden}")
        self.refused("--pre\n".encode("utf-16"))
        self.refused(b"idna==3.10 # \xff\n")

    def test_sources_given_directly(self) -> None:
        """A source archive, folder or repository is built; only wheels pass."""
        url = "https://files.pythonhosted.org/packages/ab/idna-3.10"
        cases = (
            f"{url}.tar.gz{HASH}",
            f"{url}.zip",
            f"idna @ {url}.tar.gz{HASH}",
            f"idna@{url}.tar.bz2",
            f"{url}.tar.gz#egg=idna",
            f"{url}.tar.gz?name=x.whl",
            f"{url}.tar.gz#x.whl",
            f"idna @ {url}.tar.gz ; python_version > '3'",
            "git+https://github.com/x/y@main",
            "idna @ git+https://github.com/x/y",
            ".",
            "./libs/lib",
            "libs/lib",
            "idna-3.10.tar.gz",
            "idna-3.10.tar.gz[extra]",
            "file:///home/agent/x.whl",
            "idna @ file:///home/agent/x.tar.gz",
            "idna==3.10 ${HOME}",
            "${HOME}",
        )
        for case in cases:
            with self.subTest(case=case):
                self.refused(f"{case}\n", line=1)

    def test_only_requirements_files_are_included(self) -> None:
        """``-r`` and ``-c`` cannot name other files of the project."""
        cases = (
            "-r src/private.py",
            "-rapp.py",
            "-c .env",
            "--requirement=.venv/pip.conf",
            "--constraint settings.toml",
            "-r https://files.pythonhosted.org/base.txt",
            "-r file:///etc/base.txt",
            "-r ${HOME}/base.txt",
        )
        for case in cases:
            with self.subTest(case=case):
                self.refused(f"{case}\n", line=1)

    def test_what_is_usual(self) -> None:
        """Hashes over several lines, markers, extras, wheels and includes."""
        wheel = "https://files.pythonhosted.org/packages/ab/idna-3.10-py3-none-any.whl"
        text = (
            "#\n# This file is autogenerated by pip-compile\n#\n"
            "--index-url https://pypi.org/simple\n"
            "--extra-index-url=https://pypi.org/simple\n"
            "--trusted-host pypi.org\n"
            "--require-hashes\n--only-binary :all:\n--prefer-binary\n"
            "-r requirements/base.txt  # the base\n"
            "-cconstraints.in\n"
            "idna==3.10 \\\n    --hash=sha256:" + "0" * 64 + " \\\n"
            f"   {HASH}\n    # via\n"
            f'requests[socks, security] >= 2.0, < 3 ; python_version >= "3.9"{HASH}\n'
            f"zope.interface==7.0;sys_platform != 'win32'{HASH}\n"
            f"{wheel}{HASH}\n"
            f"idna @ {wheel}#sha256=00{HASH}\n"
            "local==1.0+cpu\nepoch==1!2.0\nbare\n"
        )
        self.assertEqual(
            _named(text).files,
            {"requirements/base.txt": "requirements", "constraints.in": "requirements"},
        )


# --- What needs no dependency ---------------------------------------------------


class NothingTest(InstallCase):
    """A project without dependency files, and what stops an install early."""

    def test_nothing_to_install(self) -> None:
        """Success without an install sandbox."""
        self.host.files({"main.py": "x = 1\n"})
        data = self.install()
        self.assertEqual(data["managers"], [])
        self.assertEqual(data["folders"], [])
        self.assertTrue(data["warnings"])
        self.assertEqual(self.host.calls("create"), [])
        self.assert_clean()

    def test_low_disk(self) -> None:
        """Exit code 3 before anything is made (T-51)."""
        self.host.files(UV_FILES)
        self.host.configure(min_free_disk_gib=10**9)
        data = self.install(code=3)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.host.calls("create"), [])
        self.assertEqual(self.host.records("jobs"), [])

    def test_unknown_project(self) -> None:
        """Exit code 4 and no folder for it."""
        result = self.host.env.run("install", "--project", "t-none")
        self.assertEqual(jsoncheck.check(result.stdout, result.code)["exit_code"], 4)
        self.assertFalse((self.host.env.state / "projects" / "t-none").exists())

    def test_package_names(self) -> None:
        """``--upgrade`` takes a package name and nothing else."""
        self.host.files(UV_FILES)
        for name in ("-x", "a b", "../a", "a;b", "a" * 300, "idna==1"):
            with self.subTest(name=name):
                result = self.host.env.run(*INSTALL, f"--upgrade={name}")
                data = jsoncheck.check(result.stdout, result.code)
                self.assertEqual((result.code, data["changed"]), (2, "no"), data)

    def test_pip_chooses_no_versions(self) -> None:
        """Requirements files get their versions outside cabin1."""
        self.host.files(PIP_FILES)
        for extra in (["--update-lockfile"], ["--upgrade", "idna"]):
            with self.subTest(extra=extra):
                data = self.install(*extra, code=2)
                self.assertIn("requirements", data["message"])
        self.assertEqual(self.host.calls("create"), [])
        self.assert_clean()

    def test_missing_lockfile(self) -> None:
        """The error names ``--update-lockfile`` (design 8)."""
        for files in ({"pyproject.toml": UV_PROJECT}, {"package.json": "{}"}):
            with self.subTest(files=list(files)):
                host = self.make_host()
                host.files(files)
                result = host.env.run(*INSTALL)
                data = jsoncheck.check(result.stdout, result.code)
                self.assertEqual(result.code, 4, data)
                self.assertEqual(
                    data["next"],
                    "cabin1 install --project t-1 --update-lockfile --json",
                )
                self.assertEqual(host.calls("create"), [])


class DependencyFileTest(InstallCase):
    """What is copied out of the project, and what is refused (T-82)."""

    def refused(self, code: int = 8) -> dict[str, Any]:
        """Run an install that must stop before an install sandbox exists."""
        data = self.install(code=code)
        self.assertEqual(self.host.calls("create"), [], data)
        self.assertEqual(data["next"], "ask_owner")
        self.assert_clean()
        return data

    def test_credentials_in_each_kind_of_file(self) -> None:
        """Exit code 8, file and line named, the value not shown."""
        secret = "s3cr3t" + "value"
        url = f"https://user:{secret}@pypi.org/simple"
        token = "gh" + "p_" + "a1" * 18
        lock = json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {"": {}, "node_modules/x": {"resolved": url}},
            },
            indent=1,
        )
        cases = [
            (UV_FILES, "pyproject.toml", UV_PROJECT + f"# {url}\n"),
            (UV_FILES, "uv.lock", UV_LOCK + f"# {url}\n"),
            (UV_FILES, "uv.toml", f'[pip]\nindex-url = "{url}"\n'),
            (UV_FILES, "libs/lib/pyproject.toml", UV_LIB + f"# {token}\n"),
            (PIP_FILES, "requirements.txt", f"--index-url {url}\nidna\n"),
            (PIP_FILES, "requirements/base.txt", f"# {token}\n"),
            (NPM_FILES, "package.json", json.dumps({"name": token})),
            (NPM_FILES, "package-lock.json", lock),
            (NPM_FILES, "packages/a/package.json", json.dumps({"x": url})),
            (NPM_FILES, ".npmrc", f"//registry.npmjs.org/:_authToken={secret}\n"),
        ]
        for base, name, text in cases:
            with self.subTest(file=name):
                self.host = self.make_host()
                self.fake = self.host.env.fake
                self.host.files({**base, name: text})
                data = self.refused()
                out = json.dumps(data)
                self.assertNotIn(secret, out)
                self.assertNotIn(token, out)
                named = [(s["file"], s["line"] > 0) for s in data["secrets"]]
                self.assertIn((name, True), named)

    def test_placeholder_is_accepted(self) -> None:
        """``${NPM_TOKEN}`` stands for a value that is not in the file."""
        line = "//registry.npmjs.org/:_authToken=${NPM_TOKEN}\n"
        self.host.files({**NPM_FILES, ".npmrc": line})
        self.host.control(npm={"code": 1, "stderr": "boom\n"})
        self.install(code=6)
        (tool,) = self.host.tools()
        self.assertIn(".npmrc", tool["files"])

    def test_symbolic_link(self) -> None:
        """A dependency file that is a link is not copied."""
        for name in (".npmrc", "packages/a/package.json"):
            with self.subTest(name=name):
                self.host = self.make_host()
                self.fake = self.host.env.fake
                self.host.files(NPM_FILES)
                (self.host.project / name).unlink(missing_ok=True)
                (self.host.project / name).symlink_to("/etc/hosts")
                self.assertIn(name, self.refused()["message"])

    def test_local_package_outside_the_project(self) -> None:
        """Only files of the project go into the install sandbox."""
        outside = UV_PROJECT.replace('"libs/lib"', '"../../other"')
        self.host.files({**UV_FILES, "pyproject.toml": outside})
        self.assertIn("outside", self.refused()["message"])

    def test_hostile_answer(self) -> None:
        """A sandbox cannot add files or name paths of its choice."""
        sent = base64.b64encode(b"x").decode()
        for path in (
            "../evil",
            "/etc/evil",
            "main.py",
            "a/.git/pyproject.toml",
            "pyproject.toml\x1b",
        ):
            with self.subTest(path=path):
                self.host = self.make_host()
                self.fake = self.host.env.fake
                line = json.dumps({"path": path, "data": sent})
                self.host.control(export=line + "\n")
                self.refused(code=6)
        self.host = self.make_host()
        self.host.control(export="not json\n")
        self.refused(code=6)


class RequirementsFileTest(InstallCase):
    """What a requirements file asks for, on the way to the install sandbox."""

    def test_source_builds_are_refused(self) -> None:
        """Exit code 8 before an install sandbox exists."""
        line = "idna==3.10 --hash=sha256:" + "0" * 64 + "\n"
        for files in (
            {"requirements.txt": "--no-binary :all:\n" + line},
            {**PIP_FILES, "requirements/base.txt": "--no-binary :all:\n" + line},
            {**PIP_FILES, "requirements.txt": "-r app.py\n"},
        ):
            with self.subTest(files=files["requirements.txt"]):
                host = self.make_host()
                host.files(files)
                result = host.env.run(*INSTALL)
                data = jsoncheck.check(result.stdout, result.code)
                self.assertEqual(result.code, 8, data)
                self.assertEqual(data["next"], "ask_owner")
                self.assertEqual(host.calls("create"), [])

    def test_uv_does_not_read_them(self) -> None:
        """A uv project installs; nothing that requirements.txt names is copied."""
        text = "-e .\n-r main.py\n"
        self.host.files({**UV_FILES, "requirements.txt": text})
        self.host.control(uv={"code": 1, "stderr": "boom\n"})
        self.install(code=6)
        (tool,) = self.host.tools()
        self.assertNotIn("main.py", tool["files"])
        self.assert_clean()


class RuleTest(InstallCase):
    """The rules of the install sandbox are those of cabin1 (design 8)."""

    def test_kit_rule_is_denied(self) -> None:
        """A kit allow rule is blocked with a deny rule before the download."""
        self.host.files(NPM_FILES)
        self.host.control(
            kit=["kit.example.com:443"], npm={"code": 1, "stderr": "boom\n"}
        )
        self.install(code=6)
        denied = [
            argv
            for argv in self.host.calls("policy")
            if argv[1] == "deny" and "kit.example.com:443" in argv
        ]
        self.assertEqual(len(denied), 1)
        self.assert_clean()

    def test_kit_rule_for_a_registry(self) -> None:
        """It would allow more than reading; nothing is downloaded."""
        self.host.files(NPM_FILES)
        self.host.control(
            kit=["registry.npmjs.org:443"], npm={"code": 1, "stderr": "boom\n"}
        )
        data = self.install(code=8)
        self.assertIn("kit", data["message"])
        self.assertEqual(self.host.tools(), [])
        self.assert_clean()

    def test_rules_are_checked_before_the_download(self) -> None:
        """A rule that cabin1 did not add stops the install itself (T-87).

        The step is run alone: in a whole install the watchdog sees it too.
        """
        # pylint: disable-next=import-outside-toplevel
        from cabin1 import install

        name = f"{SANDBOX}.install-abc123"
        clock = OffsetClock(self.host.env.clock.path)
        for patch in (
            mock.patch.dict(os.environ, self.host.env.environ(), clear=True),
            mock.patch.object(contract, "state_root", lambda: self.host.env.state),
            mock.patch.object(contract, "CLOCK", clock),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.fake.add_sandbox(name, image_digest=contract.image_pin().digest)
        ctx = contract.Context(contract.discover().get("install"), {})
        record: Any = {
            "project": PROJECT,
            "id": "20261230000000-0000abcd",
            "started_awake": None,
            "timeout_s": 600,
        }
        # pylint: disable-next=protected-access
        run = install._Install(ctx, record)
        run.name = name
        plan = install._Plan(("npm",), (), None)  # pylint: disable=protected-access
        run.add_rules(plan)  # as cabin1 makes it, it passes
        self.fake.add_rule(name, "example.com:443")
        with self.assertRaises(contract.CabinError) as caught:
            run.add_rules(plan)
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        self.assertIn("rule that cabin1 did not add", caught.exception.message)


class FailureTest(InstallCase):
    """An install that fails leaves the previous packages and no sandbox."""

    def test_registry_unreachable(self) -> None:
        """Retried 3 times, then exit code 10 (T-56)."""
        self.host.files(NPM_FILES)
        self.old_packages()
        error = "npm error code ENOTFOUND\nnpm error network getaddrinfo ENOTFOUND\n"
        self.host.control(npm={"code": 1, "stderr": error})
        data = self.install(code=10)
        self.assertEqual(len(self.host.tools()), 4)
        self.assertTrue(data["retryable"])
        self.assertEqual(data["next"], "cabin1 install --project t-1 --json")
        self.assert_old_packages()
        self.assert_clean()
        self.assertIsNone(self.host.record()["last_install"])

    def test_waits_between_the_tries_grow(self) -> None:
        """Each wait after a network error is longer than the last (design 8)."""
        self.host.configure(sbx_retry_wait_s=1)
        self.host.files(NPM_FILES)
        self.host.control(npm={"code": 1, "stderr": "npm error code ETIMEDOUT\n"})
        self.install(code=10)
        times = [tool["at"] for tool in self.host.tools()]
        waits = [later - earlier for earlier, later in zip(times, times[1:])]
        self.assertEqual(len(waits), 3)
        for wait, least in zip(waits, (1, 2, 4)):
            self.assertGreaterEqual(wait, least, waits)

    def test_create_that_is_not_confirmed(self) -> None:
        """A sandbox that appears after the install ended is deleted (design 11)."""
        self.host.files(NPM_FILES)
        self.fake.on("create", exit=1, stderr="error: boom\n")
        self.install(code=10)
        first = self.host.calls("create")[0]
        name = first[first.index("--name") + 1]
        kept = self.host.env.state / "projects" / PROJECT / "installs" / f"{name}.json"
        self.host.wait_for(kept.is_file, 10)
        self.fake.add_sandbox(name)  # the daemon was still working
        self.host.wait_for(lambda: not self.host.installs(), 15)
        self.assert_clean()

    def test_lockfile_does_not_match(self) -> None:
        """The error names ``--update-lockfile``."""
        self.host.files(UV_FILES)
        error = (
            "error: The lockfile at `uv.lock` needs to be updated, but `--locked` "
            "was provided.\n"
        )
        self.host.control(uv={"code": 2, "stderr": error})
        data = self.install(code=6)
        self.assertEqual(
            data["next"], "cabin1 install --project t-1 --update-lockfile --json"
        )
        self.assertEqual(len(self.host.tools()), 1)  # not a network error
        self.assert_clean()

    def test_another_failure(self) -> None:
        """The output is returned, cleaned; nothing is retried."""
        self.host.files(NPM_FILES)
        self.host.control(npm={"code": 1, "stderr": "no \x1b[31mluck\n"})
        data = self.install(code=6)
        self.assertEqual(data["stderr"], "no [31mluck\n")
        self.assertEqual(data["command_exit_code"], 1)
        self.assertEqual(len(self.host.tools()), 1)
        self.assert_clean()

    def test_hostile_stream(self) -> None:
        """What the install sandbox sends cannot leave the stage."""

        def stream(*members: tuple[str, bytes, str]) -> str:
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode="w") as archive:
                for name, kind, target in members:
                    info = tarfile.TarInfo(name)
                    info.type, info.linkname = kind, target
                    info.size = 1 if kind == tarfile.REGTYPE else 0
                    archive.addfile(info, io.BytesIO(b"x"))
            return base64.b64encode(out.getvalue()).decode()

        folder, link, file = tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.REGTYPE
        top = ("node_modules", folder, "")
        cases = {
            "parent": [top, ("node_modules/../evil", file, "")],
            "other folder": [top, ("evil", file, "")],
            "absolute": [top, ("/evil", file, "")],
            "through a link": [
                top,
                ("node_modules/x", link, "../../workspace"),
                ("node_modules/x/evil", file, ""),
            ],
            "below a link": [
                top,
                ("node_modules/x", link, "../../workspace"),
                ("node_modules/x/evil", link, "y"),
            ],
            "hard link": [top, ("node_modules/h", tarfile.LNKTYPE, "../main.py")],
            "device": [top, ("node_modules/d", tarfile.CHRTYPE, "")],
        }
        for what, members in cases.items():
            with self.subTest(what=what):
                self.host = self.make_host()
                self.fake = self.host.env.fake
                self.host.files({**NPM_FILES, "main.py": "keep"})
                self.old_packages()
                self.host.control(pack=stream(*members))
                before = _tree(self.host.project)
                self.install(code=6)
                self.assertEqual(_tree(self.host.project), before)
                self.assertEqual(
                    (self.host.project / "main.py").read_text("utf-8"), "keep"
                )
                self.assert_clean()

    def test_image_of_the_project(self) -> None:
        """A project on an earlier image gets an install sandbox of it (T-80)."""
        host = Host(PROGRAM)
        self.addCleanup(host.close)
        host.create()
        self.host, self.fake = host, host.env.fake
        shipped = contract.image_pin().digest
        common.release_data(host.env.root / "share", NEWER, (shipped,))
        patch = {"share": str(host.env.root / "share")}
        (host.env.state / "patch.json").write_text(json.dumps(patch), "utf-8")
        host.files(NPM_FILES)
        host.control(npm={"code": 1, "stderr": "boom\n"})
        self.install(code=6)
        self.assertEqual([t["image"] for t in host.tools()], [shipped])
        self.assert_clean()

    def test_stream_too_large(self) -> None:
        """The size of the stream is limited."""
        host = Host(PROGRAM)
        self.addCleanup(host.close)
        host.create()
        self.host, self.fake = host, host.env.fake
        (host.env.state / "patch.json").write_text('{"gib": 100}', "utf-8")
        host.files(NPM_FILES)
        self.old_packages()
        data = self.install(code=8)
        self.assertIn("larger", data["message"])
        self.assert_old_packages()
        self.assert_clean()


class SandboxTest(InstallCase):
    """The install sandbox: hardened, its rules, and its files (T-77)."""

    def test_install_sandbox(self) -> None:
        """No deny rule of its own, registry rules only, dependency files only."""
        self.host.files({**UV_FILES, **NPM_FILES, "uv.toml": "[pip]\n"})
        self.host.control(npm={"code": 1, "stderr": "boom\n"})
        self.install(code=6)
        create = self.host.calls("create")[-1]
        self.assertNotIn("--deny-network", create)
        self.assertIn(contract.image_pin().ref, create)
        self.assertIn("UV_NO_BUILD=1", create)
        uv, npm = self.host.tools()
        self.assertEqual(
            uv["argv"],
            ["uv", "sync", "--locked", "--no-install-project", "--no-install-local"],
        )
        self.assertEqual(
            npm["argv"], ["npm", "ci", "--ignore-scripts", "--audit=false"]
        )
        self.assertEqual(npm["allowed"], sorted(PYPI + NPM))
        self.assertEqual(
            uv["files"],
            [
                "libs/lib/pyproject.toml",
                "package-lock.json",
                "package.json",
                "packages/a/package.json",
                "pyproject.toml",
                "uv.lock",
                "uv.toml",
            ],
        )
        self.assert_clean()

    def test_registries_of_each_manager(self) -> None:
        """Python gets the two hosts of PyPI, Node only the npm registry."""
        for files, hosts in ((PIP_FILES, PYPI), (NPM_FILES, NPM)):
            with self.subTest(hosts=hosts):
                host = self.make_host()
                host.files(files)
                fail = {"code": 1, "stderr": "boom\n"}
                host.control(npm=fail, pip=fail)
                result = host.env.run(*INSTALL)
                self.assertEqual(result.code, 6, result.stdout)
                self.assertEqual(host.tools()[0]["allowed"], hosts)

    def test_pip_command(self) -> None:
        """Hashes are required; nested requirements files are copied."""
        self.host.files(PIP_FILES)
        self.host.control(pip={"code": 1, "stderr": "boom\n"})
        self.install(code=6)
        (tool,) = self.host.tools()
        self.assertEqual(
            tool["argv"],
            [".venv/bin/python", "-m", "pip", "install"]
            + ["--require-hashes", "-r", "requirements.txt"],
        )
        self.assertEqual(
            [f for f in tool["files"] if not f.startswith(".venv")],
            ["requirements.txt", "requirements/base.txt"],
        )

    def test_blocked_host(self) -> None:
        """A global allow rule gives 8 before anything is made (T-67)."""
        self.host.files(UV_FILES)
        self.fake.add_rule(None, "example.com:443")
        data = self.install(code=8)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.host.calls("create"), [])

    def test_create_fails(self) -> None:
        """An sbx that cannot create gives 10 and leaves nothing."""
        self.host.files(NPM_FILES)
        self.fake.on("create", exit=1, stderr="error: boom\n")
        self.install(code=10)
        self.assert_clean()

    def test_rule_cannot_be_added(self) -> None:
        """Without its rules nothing is downloaded."""
        self.host.files(NPM_FILES)
        self.fake.on("policy", "allow", exit=1, stderr="error: boom\n")
        self.install(code=10)
        self.assertEqual(self.host.tools(), [])
        self.assert_clean()


class Waiting(InstallCase):
    """An install that waits in its package tool."""

    def start(self, **control: Any) -> processes.Running:
        """Start an install and wait until ``npm`` runs."""
        self.host.files(NPM_FILES)
        self.old_packages()
        self.host.control(npm={"wait": True, "code": 1, "stderr": "boom\n", **control})
        running = self.host.env.start(*INSTALL)
        self.host.wait_for((self.host.boxes / "waiting").exists)
        return running

    def release(self) -> None:
        """Let the tool end; it then fails."""
        self.host.control(npm={"code": 1, "stderr": "boom\n"})

    def ends(self, running: processes.Running, code: int) -> dict[str, Any]:
        """Return the result of the install."""
        result = running.finish(timeout=60)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data


class WatchedTest(Waiting):
    """What ends a running install (T-67, T-74, T-87)."""

    def test_global_allow_rule(self) -> None:
        """The install sandbox is deleted within seconds; exit code 8."""
        running = self.start()
        started = time.monotonic()
        self.fake.add_rule(None, "example.com:443")
        self.host.wait_for(lambda: not self.host.installs())
        self.assertLess(time.monotonic() - started, 8)
        data = self.ends(running, 8)
        self.assertIn("global", data["message"])
        self.assert_old_packages()
        self.assert_clean()

    def test_rule_that_cabin1_did_not_add(self) -> None:
        """Exit code 8 and the sandbox is deleted (T-87)."""
        running = self.start()
        (name,) = self.host.installs()
        self.fake.add_rule(name, "example.com:443")
        data = self.ends(running, 8)
        self.assertIn("rule", data["message"])
        self.assert_clean()

    def test_policy_unreadable_once(self) -> None:
        """The install goes on."""
        running = self.start()
        self.fake.on("policy", "ls", exit=1, times=1)
        time.sleep(7)
        self.assertEqual(len(self.host.installs()), 1)
        self.release()
        self.ends(running, 6)
        self.assert_clean()

    def test_policy_unreadable_for_good(self) -> None:
        """The sandbox is deleted; exit code 10."""
        running = self.start()
        self.fake.on("policy", "ls", exit=1)
        data = self.ends(running, 10)
        self.assertTrue(data["retryable"])
        self.host.env.settle()
        self.assertEqual(self.host.installs(), [])

    def test_stop_cancels(self) -> None:
        """``cabin1 stop`` ends the install and deletes the sandbox."""
        running = self.start()
        result = self.host.env.run("stop", "--project", PROJECT, timeout=60)
        self.assertEqual(result.code, 0, result.stdout)
        data = self.ends(running, 10)
        self.assertEqual(data["next"], "cabin1 install --project t-1 --json")
        self.assert_old_packages()
        self.assert_gone()
        self.assertEqual(self.host.records("jobs")[-1]["state"], "cancelled")

    def test_deadline(self) -> None:
        """Past its deadline the install ends with exit code 7."""
        running = self.start()
        self.host.env.clock.advance(3601)
        self.ends(running, 7)
        self.assert_gone()
        # The backup of the recovery point is a job as well, and a later one.
        jobs = [j for j in self.host.records("jobs") if j["kind"] == "install"]
        self.assertEqual(jobs[-1]["state"], "timed_out")

    def test_worker_killed(self) -> None:
        """The watchdog deletes the sandbox; the next command recovers."""
        running = self.start()
        pid = self.host.records("jobs")[-1]["worker_pid"]
        os.kill(pid, signal.SIGKILL)  # the worker that this test started
        data = self.ends(running, 10)
        self.assertIn("lost", data["message"])
        self.host.wait_for(lambda: not self.host.installs())
        self.release()
        result = self.host.env.run("repair", "--project", PROJECT)
        self.assertEqual(result.code, 0, result.stdout)
        self.assert_old_packages()
        self.assert_clean()
        job = self.host.records("jobs")[-1]
        self.assertEqual(job["state"], "lost")
        self.assertIsNotNone(job["ended_at"])

    def test_other_commands_leave_it_alone(self) -> None:
        """``repair`` and ``status`` do not touch a running install (T-58)."""
        running = self.start()
        for argv in (["repair"], ["status"]):
            result = self.host.env.run(*argv, "--json")
            self.assertEqual(result.code, 0, result.stdout)
        self.assertEqual(len(self.host.installs()), 1)
        result = self.host.env.run(
            "exec", "--project", PROJECT, "--wait", "0", "--", "true"
        )
        self.assertEqual(result.code, 5, result.stdout)
        self.assertEqual(json.loads(result.stdout)["active"]["command"], "install")
        self.release()
        self.ends(running, 6)
        self.assert_clean()


class LeftoverTest(Waiting):
    """An install sandbox that cannot be deleted (T-66, T-76)."""

    def test_delete_fails_for_a_while(self) -> None:
        """It is deleted once that works."""
        self.host.files(NPM_FILES)
        self.host.control(npm={"code": 1, "stderr": "boom\n"})
        self.fake.on("rm", exit=1, stderr="error: boom\n", times=4)
        data = self.install(code=6)
        self.assertTrue(any("install" in w for w in data["warnings"]), data)
        self.assert_clean()

    def test_delete_fails_for_good(self) -> None:
        """Stopped, its rules removed, reported; a later command deletes it."""
        self.host.configure(stop_timeout_s=3)
        self.host.files(NPM_FILES)
        self.host.control(npm={"code": 1, "stderr": "boom\n"})
        self.fake.on("rm", exit=1, stderr="error: boom\n")
        data = self.install(code=6)
        self.assertTrue(any("never started" in w for w in data["warnings"]), data)
        self.host.env.settle()
        (name,) = self.host.installs()
        self.assertEqual(self.fake.sandboxes()[name]["status"], "stopped")
        rules = self.host.install_rules()
        self.assertEqual([r["decision"] for r in rules], ["deny"])
        calls = self.fake.calls()
        first = next(i for i, c in enumerate(calls) if c["argv"][0] == "rm")
        later = [c["argv"] for c in calls[first:] if c["argv"][0] == "exec"]
        self.assertEqual([a for a in later if name in a], [])
        # The project and new installs keep working.
        result = self.host.env.run("exec", "--project", PROJECT, "--", "true")
        self.assertEqual(result.code, 0, result.stdout)
        again = self.install(code=6)
        self.assertEqual(len(self.host.calls("create")), 2, again)
        self.host.env.settle()
        self.fake.on("rm")  # works again
        result = self.host.env.run("repair", "--project", PROJECT)
        self.assertEqual(result.code, 0, result.stdout)
        self.assert_clean()

    def test_sbx_stops_answering_before_the_delete(self) -> None:
        """It is deleted once sbx answers (T-76)."""
        self.host.configure(sbx_timeout_s=2, stop_timeout_s=3, sbx_attempts=1)
        self.host.files(NPM_FILES)
        self.host.control(npm={"code": 1, "stderr": "boom\n"})
        self.fake.on("rm", hang=True, times=1)
        self.install(code=6)
        self.host.env.settle()
        self.assertEqual(self.host.installs(), [])
        self.assertEqual(self.fake.sandboxes()[SANDBOX]["status"], "stopped")


class EarlyInterruptionTest(InstallCase):
    """Killed before the packages are replaced, then repaired (T-43)."""

    def test_every_early_step(self) -> None:
        """No sandbox, stage or record is left; the old packages stay."""
        for step in EARLY_STEPS + ("replace",):
            with self.subTest(step=step):
                self.host = self.make_host()
                self.fake = self.host.env.fake
                self.host.files(NPM_FILES)
                self.old_packages()
                result = self.host.env.run(*INSTALL, stop_at=step)
                self.host.env.settle()
                self.assertTrue(self.host.env.killed.exists(), result.stdout)
                self.assertEqual(result.code, 10, result.stdout)
                self.assertEqual(self.host.installs(), [])  # the watchdog
                repaired = self.host.env.run("repair", "--project", PROJECT)
                self.assertEqual(repaired.code, 0, repaired.stdout)
                self.assert_old_packages()
                self.assert_clean()
                self.assertEqual(self.host.records("jobs")[-1]["state"], "lost")

    def test_recovery_is_stopped_too(self) -> None:
        """A killed recovery is done by the next command."""
        self.host.files(NPM_FILES)
        self.old_packages()
        for step in ("delete", "recover", "restore"):
            argv = INSTALL if step == "delete" else ["repair", "--project", PROJECT]
            self.host.env.clear_trace()
            self.host.env.run(*argv, stop_at=step)
            self.host.env.settle()
            self.assertTrue(self.host.env.killed.exists(), step)
        result = self.host.env.run("repair", "--project", PROJECT)
        self.assertEqual(result.code, 0, result.stdout)
        self.assert_old_packages()
        self.assert_clean()


# --- What needs unit D6 ----------------------------------------------------------


class SuccessTest(InstallCase):
    """A complete install; needs unit D6."""

    def test_uv_project(self) -> None:
        """The packages of the lockfile are put in place."""
        self.host.files(UV_FILES)
        self.host.files({".venv/old": "old"})
        data = self.install()
        self.assertEqual(data["managers"], ["uv"])
        self.assertEqual(data["folders"], [".venv"])
        venv = self.host.project / ".venv"
        self.assertEqual(_tree(venv), ["bin/python", "lib/idna-3.10"])
        self.assertEqual(os.readlink(venv / "bin" / "python"), sys.executable)
        self.assertIsNotNone(self.host.record()["last_install"])
        self.assert_clean()

    def test_npm_workspace(self) -> None:
        """Each package keeps the version it needs (T-77)."""
        self.host.files(NPM_FILES)
        self.host.files({"packages/a/node_modules/stale/x": "old"})
        data = self.install()
        self.assertEqual(data["folders"], ["node_modules", "packages/a/node_modules"])
        project = self.host.project
        for folder, version in (("", "2.0.0"), ("packages/a/", "1.0.0")):
            found = project / f"{folder}node_modules/dep/package.json"
            self.assertEqual(json.loads(found.read_text("utf-8"))["version"], version)
        self.assertEqual(os.readlink(project / "node_modules/a"), "../packages/a")
        self.assertFalse((project / "packages/a/node_modules/stale").exists())
        self.assert_clean()

    def test_update_lockfile(self) -> None:
        """Versions are chosen first; the new lockfile is part of the set."""
        self.host.files({k: v for k, v in UV_FILES.items() if k != "uv.lock"})
        data = self.install("--update-lockfile")
        self.assertEqual(data["lockfiles"], ["uv.lock"])
        self.assertEqual(data["versions"]["uv"]["added"], ["idna 3.10"])
        self.assertEqual((self.host.project / "uv.lock").read_text("utf-8"), UV_LOCK)
        ran = [t["argv"][:2] for t in self.host.tools() if t["box"] != SANDBOX]
        self.assertEqual(ran, [["uv", "lock"], ["uv", "lock"], ["uv", "sync"]])
        self.assert_clean()

    def test_upgrade(self) -> None:
        """One package moves; the result names it."""
        self.host.files(NPM_FILES)
        data = self.install("--upgrade", "dep")
        self.assertEqual(data["lockfiles"], ["package-lock.json"])
        self.assertEqual(
            data["versions"]["npm"]["changed"],
            ["dep 1.0.0, 2.0.0 -> 1.0.0, 2.1.0"],
        )
        found = self.host.project / "node_modules/dep/package.json"
        self.assertEqual(json.loads(found.read_text("utf-8"))["version"], "2.1.0")
        self.assert_clean()

    def test_recovery_point(self) -> None:
        """An install is a job: a backup is made when it ends (design 10, D-15)."""
        self.host.files({k: v for k, v in UV_FILES.items() if k != "uv.lock"})
        self.install("--update-lockfile")
        self.host.env.settle()
        kinds = [job["kind"] for job in self.host.records("jobs")]
        self.assertEqual(sorted(kinds), ["backup", "install"])
        self.assertEqual(self.fake.sandboxes()[SANDBOX]["status"], "stopped")

    def test_upgrade_finds_a_package_of_a_long_lockfile(self) -> None:
        """What is listed is capped; what is looked up is not."""
        # pylint: disable-next=import-outside-toplevel
        from cabin1 import install

        packages = {
            f"node_modules/package-{n:06}": {"version": "1.0.0"} for n in range(20_000)
        }
        lock = json.dumps({"lockfileVersion": 3, "packages": packages}).encode()
        files = {"package-lock.json": lock}
        # pylint: disable-next=protected-access
        found = install._upgraded(["uv", "npm"], "package-019999", files)
        self.assertEqual(found, ["npm"])

    def test_upgrade_of_an_unknown_package(self) -> None:
        """With two package managers, one of them has to have the package."""
        self.host.files({**UV_FILES, **NPM_FILES})
        data = self.install("--upgrade", "nowhere", code=2)
        self.assertIn("nowhere", data["message"])
        self.assert_clean()

    def test_network_comes_back(self) -> None:
        """A registry that is unreachable at first (T-56)."""
        self.host.files(NPM_FILES)
        error = "npm error code ETIMEDOUT\n"
        self.host.control(npm={"code": 1, "stderr": error, "times": 2})
        self.install()
        self.assertEqual(len(self.host.tools()), 3)
        self.assert_clean()

    def test_delete_fails(self) -> None:
        """The install succeeds and says what is left (T-66)."""
        self.host.configure(stop_timeout_s=3)
        self.host.files(NPM_FILES)
        self.fake.on("rm", exit=1, stderr="error: boom\n")
        data = self.install()
        self.assertTrue(any("never started" in w for w in data["warnings"]), data)


class InterruptionTest(InstallCase):
    """Stop at every step and repeat (T-43); needs unit D6."""

    def test_every_step(self) -> None:
        """The same end result as without an interruption."""
        # pylint: disable-next=import-outside-toplevel
        from test_execute import recent_backup

        # pylint: disable-next=import-outside-toplevel
        from cabin1 import install

        (command,) = install.COMMANDS
        hosts: dict[Path, Host] = {}

        def make() -> kit_env.Env:
            host = self.make_host()
            host.files(NPM_FILES)
            recent_backup(host.env)  # the steps of a recovery point are not these
            hosts[host.env.root] = host
            return host.env

        processes.check_interruption(
            make,
            INSTALL,
            command.steps,
            recovery_steps=command.recovery_steps,
        )
        for host in hosts.values():
            if host.env.root.exists():
                self.assertEqual(host.installs(), [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--unittest"]:
        unittest.main(argv=[sys.argv[0], *sys.argv[2:]])
    sys.exit(as_cabin1(sys.argv[1:]))
