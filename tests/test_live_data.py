"""Live acceptance tests of phase Data, kind L (design 17, test plan).

Every test runs only with ``python3 tests/run.py --live T-nn``. It uses the real
sbx and only sandboxes named ``cabin1-t-nn...`` that it creates itself, with the
install sandboxes of those, and it removes them afterwards, also after a failure.
The kinds O and H are in ``test_live_data_host.py``, which uses the functions of
this module.

To look into or to change an install while it runs, a test pauses it at one of
its steps. A pause ends by itself after 120 seconds, so what happens during one
has to be quick.

The packages are small and pinned. ``boto3-stubs`` and ``electron-to-chromium``
are used because they are released often, so that the cooldown has something to
leave out.
"""

# One module for the live tests of the phase, as test_live_core.py is for Core.
# A live test is one sequence of steps with what it compares.
# pylint: disable=too-many-lines,too-many-locals
from __future__ import annotations

import hashlib
import json
import os
import pty
import re
import secrets
import signal
import socket
import subprocess  # nosec B404  # reads the host's connections
import tarfile
import time
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import kit.live
from kit.live import WAIT_S, Lab, live, say
from kit.processes import Running

from cabin1 import contract, install, lockfile, packages

# A digest of these is a digest of everything that an install replaces.
PACKAGE_SET = (
    ".venv",
    "node_modules",
    "packages/w/node_modules",
    "uv.lock",
    "package-lock.json",
)
# What a request from a sandbox may answer: refused by the proxy, or nothing.
_REFUSED = {"403", "000"}
_CLOSED_PROXY = "http://127.0.0.1:9"
# Ends the answer of one command in the output of several.
_NEXT = "--- next ---"

# Argument: {path: text}. Writes files below the project folder.
_WRITE = """
import json, os, sys

for path, text in json.loads(sys.argv[1]).items():
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
"""
# Arguments: files and folders. Prints [path, permissions, content] for what is
# in them; for a link, its target. Byte code is left out.
_DIGEST = """
import hashlib, json, os, stat, sys

found = []


def add(path):
    info = os.lstat(path)
    bits = oct(info.st_mode & 0o777)
    if stat.S_ISLNK(info.st_mode):
        found.append([path, "link", os.readlink(path)])
    elif stat.S_ISREG(info.st_mode):
        with open(path, "rb") as handle:
            content = hashlib.sha256(handle.read()).hexdigest()
        found.append([path, bits, content])
    else:
        found.append([path, bits, "folder"])


for root in sys.argv[1:]:
    if not os.path.lexists(root):
        continue
    if root != ".":
        add(root)
    for folder, folders, files in os.walk(root):
        folders[:] = [name for name in folders if name != "__pycache__"]
        for name in folders + files:
            add(os.path.normpath(os.path.join(folder, name)))
print(json.dumps(sorted(found)))
"""


# --- Projects ----------------------------------------------------------------


def pyproject(*dependencies: str, tail: str = "") -> str:
    """Return a ``pyproject.toml`` with these dependencies."""
    listed = ", ".join(json.dumps(name) for name in dependencies)
    return (
        '[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.14"\n'
        f"dependencies = [{listed}]\n{tail}"
    )


def package_json(dependencies: dict[str, str], **more: Any) -> str:
    """Return a ``package.json``."""
    top = {"name": "app", "version": "1.0.0", "private": True}
    return json.dumps({**top, "dependencies": dependencies, **more})


def workspace(top_ms: str, member_ms: str) -> dict[str, str]:
    """Return an npm workspace whose package ``w`` also needs ``ms``."""
    member = {"name": "w", "version": "1.0.0", "dependencies": {"ms": member_ms}}
    return {
        "package.json": package_json({"ms": top_ms}, workspaces=["packages/*"]),
        "packages/w/package.json": json.dumps(member),
    }


def write_files(lab: Lab, project: str, files: dict[str, str]) -> None:
    """Write files into a project, and wait for a recovery point that follows."""
    lab.execute(project, "python3", "-c", _WRITE, json.dumps(files))
    lab.env.settle(180)


def digest(lab: Lab, project: str, *roots: str) -> list[list[str]]:
    """Describe files and folders of a project."""
    done = lab.execute(project, "python3", "-c", _DIGEST, *roots)
    lab.case.assertIs(done.data["truncated"], False)
    found: list[list[str]] = json.loads(done.data["stdout"])
    return found


def python_versions(lab: Lab, project: str, *names: str) -> list[str]:
    """Return the installed versions, as the project's own Python sees them."""
    code = (
        "import importlib.metadata as m, sys\n"
        "print(*[m.version(n) for n in sys.argv[1:]])"
    )
    done = lab.execute(project, ".venv/bin/python", "-c", code, *names)
    return str(done.data["stdout"]).split()


def node_version(lab: Lab, project: str, expression: str) -> str:
    """Return what node prints for an expression in the project folder."""
    return str(lab.execute(project, "node", "-p", expression).data["stdout"]).strip()


# --- Installs ----------------------------------------------------------------


def install_argv(project: str, *options: str) -> tuple[str, ...]:
    """Return an ``install`` command line."""
    argv = ("install", "--project", project, "--wait", str(WAIT_S), "--json")
    return (*argv, *options)


def run_install(
    lab: Lab, project: str, *options: str, expect: int = 0
) -> dict[str, Any]:
    """Run ``install`` to its end and return its result."""
    argv = install_argv(project, *options)
    data = lab.cabin(*argv, expect=expect, timeout=900).data
    lab.env.settle(180)  # the watchdog
    return data


def pause_install(lab: Lab, project: str, step: str, *options: str) -> Running:
    """Start ``install`` and return once it waits at a step."""
    running = lab.env.start(*install_argv(project, *options), pause_at=step)
    running.wait_until_paused(timeout=400)
    return running


def finish(lab: Lab, running: Running, expect: int = 0) -> dict[str, Any]:
    """Let a paused command go on and return its result."""
    running.release()
    data = lab.check(running.finish(timeout=900), expect).data
    lab.env.settle(180)
    return data


def install_sandboxes(lab: Lab, project: str) -> list[str]:
    """Return the install sandboxes of a project that sbx lists."""
    prefix = f"{contract.sandbox_name(project)}.install-"
    return [name for name in lab.host.sandboxes() if name.startswith(prefix)]


def install_sandbox(lab: Lab, project: str) -> str:
    """Return the one install sandbox, which the test may now look into."""
    found = install_sandboxes(lab, project)
    lab.case.assertEqual(len(found), 1, f"not one install sandbox: {found}")
    lab.host.owned.add(found[0])
    return found[0]


def running_job(lab: Lab, project: str) -> str:
    """Return the ID of the job that runs in a project."""
    listed = lab.cabin("job", "--project", project, "--list", "--json").data
    found = [job["id"] for job in listed["jobs"] if job["state"] == "running"]
    lab.case.assertEqual(len(found), 1, listed["jobs"])
    return str(found[0])


def inside(lab: Lab, name: str, script: str) -> str:
    """Run a shell script in a sandbox of the test, without cabin1."""
    return lab.host.sbx("exec", name, "sh", "-c", script).stdout


def killed(lab: Lab, step: str, *argv: str) -> None:
    """Run cabin1, end it with ``kill -9`` at a step, and wait for what is left."""
    lab.kill_at(step, *argv)
    lab.env.settle(180)


def leftovers(lab: Lab, project: str) -> list[str]:
    """Return what an ended install must not leave behind."""
    folder = lab.paths.project(project)
    found = [str(path.name) for path in folder.glob("operations/*.json")]
    found += [str(path.name) for path in folder.glob("installs/*.json")]
    found += install_sandboxes(lab, project)
    stages = lab.shell(project, "ls -d ../.cabin1-install-* 2>/dev/null; echo")
    return found + stages.split()


def backups(lab: Lab, project: str) -> dict[str, dict[str, Any]]:
    """Return the backup records of a project."""
    found = {}
    for path in (lab.paths.project(project) / "backups").glob("*.json"):
        found[path.stem] = json.loads(path.read_text("utf-8"))
    return found


def assert_whole(lab: Lab, project: str, record: dict[str, Any]) -> None:
    """Require that the file of a backup is the one its record describes."""
    path = lab.paths.backup(project, record["id"])
    lab.case.assertTrue(path.is_file(), "the backup has no file")
    lab.case.assertEqual(path.stat().st_size, record["size"])
    lab.case.assertEqual(_sha256(path), record["sha256"])


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _codes(text: str) -> list[str]:
    """Return the HTTP codes that the request scripts print as ``code=NNN``."""
    return re.findall(r"code=(\d{3})", text)


def _request(*urls: str) -> str:
    """Return a script that asks for each URL and prints the code."""
    listed = " ".join(urls)
    return (
        f"for url in {listed}; do curl -s -m 20 -o /dev/null "
        '-w "code=%{http_code}\\n" "$url"; done; echo end'
    )


def _hosts(lab: Lab, name: str, kind: str) -> list[str]:
    """Return the hosts of the allowed or blocked requests of a sandbox."""
    return [str(entry["host"]) for entry in lab.host.policy_log(name)[kind]]


# --- Network -----------------------------------------------------------------


def _until_streamed(lab: Lab, running: Running) -> None:
    """Wait until a released ``install`` has streamed its packages."""
    lab.until(
        lambda: "delete" in lab.env.steps_reached() or running.popen.poll() is not None,
        600,
        "the packages are streamed",
        0.1,
    )


class Network(unittest.TestCase):
    """What the two sandboxes of an install can reach."""

    @live("T-09", "L")
    def test_t09_only_the_install_sandbox_reaches_the_registry(self) -> None:
        """During and after an install, from both sandboxes.

        Also: both sandboxes have the same working directory, and what
        ``sbx policy ls NAME`` says for a sandbox that was deleted.
        """
        urls = ("https://pypi.org/simple/six/", "https://example.com/")
        with Lab(self, "t-09", minutes=12) as lab:
            name = contract.sandbox_name("t-09")
            lab.create("t-09")
            write_files(lab, "t-09", {"pyproject.toml": pyproject("six==1.16.0")})
            running = pause_install(lab, "t-09", "install", "--update-lockfile")
            helper = install_sandbox(lab, "t-09")
            from_install = inside(lab, helper, _request(*urls))
            from_project = inside(lab, name, _request(*urls))
            folders = [inside(lab, box, "pwd").strip() for box in (helper, name)]
            allowed = _hosts(lab, helper, "allowed")
            blocked = [_hosts(lab, box, "blocked") for box in (helper, name)]
            finish(lab, running)

            codes = _codes(from_install)
            self.assertEqual(codes[0], "200", from_install)
            self.assertIn(codes[1], _REFUSED, from_install)
            self.assertEqual(len(_codes(from_project)), 2, from_project)
            self.assertLessEqual(set(_codes(from_project)), _REFUSED, from_project)
            self.assertIn("pypi.org:443", allowed)
            self.assertIn("example.com:443", blocked[0])
            self.assertIn("pypi.org:443", blocked[1])
            self.assertIn("example.com:443", blocked[1])
            self.assertEqual(folders[0], folders[1], "different working directories")

            after = lab.shell("t-09", _request(*urls))
            self.assertLessEqual(set(_codes(after)), _REFUSED, after)
            self.assertNotIn(helper, lab.host.sandboxes())
            left = [
                rule
                for rule in lab.host.rules()
                if rule.get("sandbox_id") == helper
                or rule.get("scope") == f"sandbox:{helper}"
            ]
            self.assertEqual(left, [], "rules of the install sandbox are left")
            asked = lab.host.sbx("policy", "ls", helper, "--json", check=False)
            say(
                "sbx policy ls of the deleted install sandbox: exit "
                f"{asked.returncode}\n{asked.stdout[:1500]}{asked.stderr[:500]}"
            )
            if not asked.returncode:
                rules = json.loads(asked.stdout).get("rules") or []
                self.assertFalse([r for r in rules if r.get("sandbox_id") == helper])

    @live("T-10", "L")
    def test_t10_another_host_on_the_same_cdn(self) -> None:
        """A registry address with another host name is refused and logged."""
        other = "www.python.org"

        # A CDN has many IPv4 blocks but few IPv6 ones: compare the first 32 bits.
        def networks(host: str) -> set[tuple[str, ...]]:
            found = socket.getaddrinfo(host, 443, socket.AF_INET6, socket.SOCK_STREAM)
            return {tuple(str(item[4][0]).split(":")[:2]) for item in found}

        with Lab(self, "t-10", minutes=10) as lab:
            if not networks(other) & networks("pypi.org"):
                self.skipTest(
                    f"T-10 cannot be tried: {other} and pypi.org no longer share a CDN"
                )
            lab.create("t-10")
            write_files(lab, "t-10", {"pyproject.toml": pyproject("six==1.16.0")})
            running = pause_install(lab, "t-10", "install", "--update-lockfile")
            helper = install_sandbox(lab, "t-10")
            ask = "curl -s -m 20 -w '\\ncode=%{http_code}\\n'"
            control = inside(lab, helper, _request("https://pypi.org/simple/six/"))
            tried = {
                "by name": f"{ask} https://{other}/",
                "at the registry's address": (
                    f"{ask} --connect-to {other}:443:pypi.org:443 https://{other}/"
                ),
                "as a Host header": f"{ask} -H 'Host: {other}' https://pypi.org/",
            }
            said = {
                how: inside(lab, helper, f"{command}; echo end")
                for how, command in tried.items()
            }
            allowed = _hosts(lab, helper, "allowed")
            blocked = _hosts(lab, helper, "blocked")
            finish(lab, running)

            self.assertEqual(_codes(control), ["200"], control)
            for how, text in said.items():
                self.assertNotIn("Welcome to Python.org", text, how)
                self.assertEqual(len(_codes(text)), 1, f"{how}: {text[-500:]}")
                self.assertLessEqual(
                    set(_codes(text)), _REFUSED | {"421"}, f"{how}: {text[-500:]}"
                )
            self.assertTrue(
                [h for h in blocked if h.startswith(other)], f"not logged: {blocked}"
            )
            self.assertFalse([h for h in allowed if h.startswith(other)], allowed)

    @live("T-33", "L")
    def test_t33_a_program_that_starts_with_the_sandbox(self) -> None:
        """It never gets network access, also during an install.

        sbx has no start hook for a project, so the program is started by every
        ``python3`` of the sandbox, which cabin1 runs first after a start, and by
        the shell profiles. It asks for a registry every two seconds.
        """
        plant = """
set -e
cat > "$HOME/.t33-loop" <<'END'
#!/bin/sh
exec flock -n "$HOME/.t33.lock" sh -c 'while :; do
  code=$(curl -s -o /dev/null -m 5 -w "%{http_code}" https://pypi.org/simple/six/)
  echo "code=$code" >> "$HOME/.t33.log"
  sleep 2
done'
END
chmod 755 "$HOME/.t33-loop"
site=$(python3 -c 'import site; print(site.getsitepackages()[0])')
sudo -n mkdir -p "$site"
line='import subprocess as s; s.Popen(["%s"], stdin=s.DEVNULL, '
line="$line"'stdout=s.DEVNULL, stderr=s.DEVNULL, start_new_session=True)\\n'
printf "$line" "$HOME/.t33-loop" | sudo -n tee "$site/zz_t33.pth" >/dev/null
for file in "$HOME/.profile" "$HOME/.bashrc"; do
  echo 'setsid "$HOME/.t33-loop" >/dev/null 2>&1 &' >> "$file"
done
"""
        read = 'cat "$HOME/.t33.log" 2>/dev/null; echo end'
        with Lab(self, "t-33", minutes=12) as lab:
            name = contract.sandbox_name("t-33")
            lab.create("t-33")
            write_files(lab, "t-33", {"pyproject.toml": pyproject("six==1.16.0")})
            lab.shell("t-33", plant)
            lab.env.settle(180)
            lab.cabin("stop", "--project", "t-33", "--json")
            lab.shell("t-33", ': > "$HOME/.t33.log"; python3 -c 0; sleep 8')
            self.assertTrue(
                _codes(lab.shell("t-33", read)), "the program does not start"
            )
            lab.shell("t-33", ': > "$HOME/.t33.log"')
            lab.cabin("stop", "--project", "t-33", "--json")

            running = pause_install(lab, "t-33", "install", "--update-lockfile")
            helper = install_sandbox(lab, "t-33")
            lab.host.hold(name, 600)
            inside(lab, name, "python3 -c 0")  # it may have stopped in between
            time.sleep(3)
            before = _codes(inside(lab, name, read))
            control = inside(lab, helper, _request("https://pypi.org/simple/six/"))
            time.sleep(10)
            during = _codes(inside(lab, name, read))
            finish(lab, running)
            after = _codes(lab.shell("t-33", read))

            self.assertEqual(_codes(control), ["200"], "the registry was not open")
            self.assertGreater(
                len(during), len(before), "the program did not run during the install"
            )
            self.assertLessEqual(set(after), _REFUSED, after)
            self.assertIn("pypi.org:443", _hosts(lab, name, "blocked"))
            self.assertFalse(
                [h for h in _hosts(lab, name, "allowed") if h.startswith("pypi.org")]
            )

    @live("T-34", "L")
    def test_t34_post_and_put_are_refused(self) -> None:
        """Writing to an allowed registry is refused and logged."""
        urls = (
            "https://pypi.org/simple/",
            "https://files.pythonhosted.org/",
            "https://registry.npmjs.org/ms",
        )
        hosts = [f"{url.split('/')[2]}:443" for url in urls]
        with Lab(self, "t-34", minutes=10) as lab:
            lab.create("t-34")
            write_files(
                lab,
                "t-34",
                {
                    "pyproject.toml": pyproject("six==1.16.0"),
                    "package.json": package_json({"ms": "2.1.3"}),
                },
            )
            running = pause_install(lab, "t-34", "install", "--update-lockfile")
            helper = install_sandbox(lab, "t-34")
            control = inside(
                lab, helper, _request("https://pypi.org/simple/six/", urls[2])
            )
            written = inside(
                lab,
                helper,
                f"for url in {' '.join(urls)}; do for method in POST PUT; do "
                'curl -s -m 20 -o /dev/null -X $method --data x -w "code=%{http_code}'
                '\\n" "$url"; done; done; echo end',
            )
            blocked = _hosts(lab, helper, "blocked")
            finish(lab, running)

            self.assertEqual(_codes(control), ["200", "200"], control)
            self.assertEqual(_codes(written), ["403"] * 6, written)
            for host in hosts:
                self.assertIn(host, blocked, "a refused write is not logged")

    @live("T-73", "L")
    def test_t73_an_open_connection_ends_with_the_sandbox(self) -> None:
        """A download that still runs when the install sandbox is deleted.

        It is seen on the host as a connection of sbx to port 443 that received
        at least what the sandbox got meanwhile. Other connections of sbx do not
        count: idle ones to the registry stay in its pool for a while. Without
        such a connection, the test says that it was not run.
        """

        def received() -> dict[str, int]:
            done = subprocess.run(  # nosec B603  # fixed read-only call
                ["/usr/bin/nettop", "-L", "1", "-n", "-x", "-m", "tcp"]
                + ["-J", "state,bytes_in"],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            found: dict[str, int] = {}
            process = ""
            for line in done.stdout.splitlines():
                name, _, rest = line.partition(",")
                if not name.startswith("tcp"):
                    process = name.rpartition(".")[0]
                    continue
                state, _, count = rest.rstrip(",").partition(",")
                if process in ("sbx", "sandboxd") and state == "Established":
                    if name.endswith((":443", ".443")):
                        found[name] = int(count or 0)
            return found

        address = (
            "curl -sSf https://pypi.org/pypi/numpy/json | python3 -c "
            '\'import json, sys; print(max(json.load(sys.stdin)["urls"], '
            'key=lambda item: item["size"])["url"])\' > /var/tmp/t73.url'
        )
        download = (
            "setsid curl -s --limit-rate 8k -o /var/tmp/t73 "
            '"$(cat /var/tmp/t73.url)" >/dev/null 2>&1 &\n'
            "sleep 4; stat -c %s /var/tmp/t73; sleep 4; stat -c %s /var/tmp/t73"
        )
        with Lab(self, "t-73", minutes=12) as lab:
            lab.create("t-73")
            write_files(lab, "t-73", {"pyproject.toml": pyproject("six==1.16.0")})
            running = pause_install(lab, "t-73", "stream", "--update-lockfile")
            helper = install_sandbox(lab, "t-73")
            session = lab.host.hold(helper, 600)
            inside(lab, helper, address)
            before = received()
            sizes = [int(size) for size in inside(lab, helper, download).split()]
            carrying = {
                name
                for name, count in received().items()
                if count - before.get(name, 0) >= sizes[1]
            }
            finish(lab, running)

            self.assertGreater(sizes[1], sizes[0], "the download did not run")
            self.assertNotIn(helper, lab.host.sandboxes())
            lab.until(
                lambda: session.poll() is not None, 30, "the session of the sandbox"
            )
            if not carrying:
                self.skipTest(
                    "T-73 cannot be observed on this host: no connection of sbx "
                    "received what the install sandbox downloaded"
                )
            start = time.monotonic()
            lab.until(
                lambda: not carrying & received().keys(),
                15,  # an idle connection stays in the pool of sbx for longer
                "the connection that carried the download ends",
            )
            say(
                f"The connection was gone {time.monotonic() - start:.0f} s after "
                "the install ended."
            )


# --- Installing --------------------------------------------------------------


def _cooldown_start() -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=lockfile.COOLDOWN_DAYS)


def _beside(commands: dict[str, str]) -> str:
    """Return a script that runs the commands beside each other in ``/var/tmp``.

    Each command gets 40 seconds. What they printed comes in their order, each
    answer ended by ``_NEXT``.
    """
    lines = ["cd /var/tmp && uv venv -q e-uv && python3 -m venv e-pip"]
    for number, command in enumerate(commands.values()):
        lines.append(f"timeout 40 {command} >out{number} 2>&1 &")
    lines.append("wait")
    for number in range(len(commands)):
        lines.append(f"cat out{number}; echo '{_NEXT}'")
    return "\n".join(lines)


def _upload_times(lock: str) -> dict[str, list[datetime]]:
    """Return the publish times of the registry packages of a ``uv.lock``."""
    found = {}
    for package in tomllib.loads(lock)["package"]:
        if "registry" not in package.get("source", {}):
            continue
        files = [package.get("sdist", {}), *package.get("wheels", [])]
        found[package["name"]] = [
            datetime.fromisoformat(str(item["upload-time"]))
            for item in files
            if "upload-time" in item
        ]
    return found


# Run in the install sandbox. Prints when the chosen and the newest version of
# the npm packages were published, and the newest release of the Python one.
_PUBLISHED = """
import json, subprocess


def get(url):
    command = ["curl", "-sSf", "-m", "60", url]
    return json.loads(subprocess.run(command, capture_output=True, check=True).stdout)


with open("package-lock.json", encoding="utf-8") as handle:
    lock = json.load(handle)["packages"]
found = {}
for name in ("ms", "electron-to-chromium"):
    packument = get("https://registry.npmjs.org/" + name)
    chosen = lock["node_modules/" + name]["version"]
    latest = packument["dist-tags"]["latest"]
    found[name] = [packument["time"][chosen], packument["time"][latest]]
newest = get("https://pypi.org/pypi/boto3-stubs/json")["urls"]
found["boto3-stubs"] = [max(item["upload_time_iso_8601"] for item in newest)]
print(json.dumps(found))
"""


class Installing(unittest.TestCase):
    """What ``install`` does with a project."""

    @live("T-30", "L")
    def test_t30_a_lockfile_older_than_the_cooldown(self) -> None:
        """A plain ``install`` of an old lockfile succeeds.

        Also: ``PIP_UPLOADED_PRIOR_TO`` really limits the versions of the pip that
        an install uses.
        """
        pip = """
python3 -m venv /var/tmp/pip30 && cd /var/tmp/pip30 || exit 1
bin/python -m pip --version
echo "env=$PIP_UPLOADED_PRIOR_TO"
get() { bin/python -m pip download --no-deps --no-cache-dir -d "$1" six==1.17.0; }
get a >a.log 2>&1; echo "default=$?"
PIP_UPLOADED_PRIOR_TO=P3650D get b >b.log 2>&1; echo "limited=$?"
tail -n 5 a.log b.log
"""
        with Lab(self, "t-30", minutes=15) as lab:
            lab.create("t-30")
            wanted = pyproject("six==1.16.0", "iniconfig==2.0.0")
            write_files(lab, "t-30", {"pyproject.toml": wanted})
            run_install(lab, "t-30", "--update-lockfile")
            lock = lab.shell("t-30", "cat uv.lock; rm -rf .venv")
            times = _upload_times(lock)
            self.assertEqual(set(times), {"six", "iniconfig"})
            for name, found in times.items():
                self.assertTrue(found, f"no publish time of {name}")
                self.assertLess(max(found), _cooldown_start(), name)

            running = pause_install(lab, "t-30", "install")
            said = inside(lab, install_sandbox(lab, "t-30"), pip)
            data = finish(lab, running)
            self.assertEqual(data["lockfiles"], [])
            self.assertEqual(lab.shell("t-30", "cat uv.lock"), lock)
            self.assertEqual(
                python_versions(lab, "t-30", "six", "iniconfig"), ["1.16.0", "2.0.0"]
            )
            say(said)
            self.assertIn("env=P3D", said)
            self.assertIn("default=0", said, "pip refuses an old release with P3D")
            self.assertIn("limited=1", said, "PIP_UPLOADED_PRIOR_TO limits nothing")
            self.assertIn("No matching distribution", said)

    @live("T-45", "L")
    def test_t45_the_terminal_is_closed_during_install(self) -> None:
        """The install finishes; ``job`` shows the result."""
        with Lab(self, "t-45", minutes=10) as lab:
            lab.create("t-45")
            write_files(lab, "t-45", {"pyproject.toml": pyproject("six==1.16.0")})
            folder = lab.env.root / "pause-terminal"
            folder.mkdir()
            line = lab.env.command_line(install_argv("t-45", "--update-lockfile"))
            environment = lab.env.environ(pause_at="install", pause_dir=str(folder))
            pid, terminal = pty.fork()
            if not pid:
                try:
                    os.chdir(lab.env.root)
                    os.execve(line[0], line, environment)  # nosec B606  # cabin1
                finally:
                    os._exit(98)
            ended: list[int] = []

            def caller_ended() -> bool:
                if not ended:
                    done, status = os.waitpid(pid, os.WNOHANG)
                    if done:
                        ended.append(status)
                return bool(ended)

            try:
                lab.until((folder / "paused").exists, 400, "the install downloads")
                self.assertFalse(caller_ended(), "the command ended by itself")
                job = running_job(lab, "t-45")
                os.close(terminal)
                terminal = -1
                lab.until(caller_ended, 30, "the command of the terminal ends")
                self.assertTrue(os.WIFSIGNALED(ended[0]) or os.WEXITSTATUS(ended[0]))
                self.assertEqual(lab.record("t-45", job)["state"], "running")
                (folder / "release").touch()
                record = lab.ended("t-45", job, 400)
                lab.env.settle(180)
            finally:
                if terminal >= 0:
                    os.close(terminal)
                if not caller_ended():
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
            self.assertEqual(record["state"], "succeeded", record)
            shown = lab.job("t-45", job)
            self.assertEqual(shown["state"], "succeeded", shown)
            self.assertEqual(shown["data"]["result"]["managers"], ["uv"])
            self.assertEqual(install_sandboxes(lab, "t-45"), [])
            self.assertEqual(python_versions(lab, "t-45", "six"), ["1.16.0"])

    @live("T-77", "L")
    def test_t77_local_and_workspace_packages(self) -> None:
        """Each package loads its version; the install sandbox has no source.

        The packages reach the project through a pipe into ``sbx exec -i``; the
        npm ones arrive as they were. Size and time of the stream are printed.
        """
        sentinel = f"source-{secrets.token_hex(12)}"
        helper_project = (
            '[project]\nname = "helper"\nversion = "0.1.0"\n'
            'requires-python = ">=3.14"\ndependencies = ["iniconfig==2.0.0"]\n'
            '[build-system]\nrequires = ["uv_build"]\nbuild-backend = "uv_build"\n'
        )
        local = '[tool.uv.sources]\nhelper = { path = "libs/helper" }\n'
        uv_files = {
            "pyproject.toml": pyproject("helper", "six==1.16.0", tail=local),
            "libs/helper/pyproject.toml": helper_project,
            "libs/helper/src/helper/__init__.py": f'VALUE = "{sentinel}"\n',
            "app.py": f"# {sentinel}\n",
        }
        npm_files = {
            **workspace("2.1.3", "2.1.2"),
            "packages/w/index.js": (
                f'// {sentinel}\nmodule.exports = require("ms/package.json").version;\n'
            ),
        }
        cases = (
            (
                "t-77",
                uv_files,
                ["libs/helper/pyproject.toml", "pyproject.toml", "uv.lock"],
                (".venv",),
            ),
            (
                "t-77b",
                npm_files,
                ["package-lock.json", "package.json", "packages/w/package.json"],
                ("node_modules", "packages/w/node_modules"),
            ),
        )
        listing = (
            "find . \\( -name .venv -o -name node_modules \\) -prune "
            "-o \\( -type f -o -type l \\) -print | LC_ALL=C sort"
        )
        search = (
            f'sudo -n grep -rlsF {sentinel} /home /tmp /var/tmp "$PWD" /root; echo end'
        )
        with Lab(self, "t-77", "t-77b", minutes=20) as lab:
            for project, files, expected, folders in cases:
                lab.create(project)
                write_files(lab, project, files)
                run_install(lab, project, "--update-lockfile")
                lab.shell(project, f"rm -rf {' '.join(folders)}")
                lab.env.settle(180)
                lab.env.clear_trace()
                running = pause_install(lab, project, "stream")
                box = install_sandbox(lab, project)
                listed = inside(lab, box, listing).split()
                found = inside(lab, box, search).split()
                sent = json.loads(
                    lab.host.sbx("exec", box, "python3", "-c", _DIGEST, *folders).stdout
                )
                start = time.monotonic()
                running.release()
                _until_streamed(lab, running)
                seconds = time.monotonic() - start
                data = finish(lab, running)
                size = lab.shell(project, f"du -scb {' '.join(folders)} | tail -1")
                say(
                    f"{project}: {size.split()[0]} bytes of packages were streamed in "
                    f"about {seconds:.1f} s"
                )
                self.assertEqual(listed, [f"./{name}" for name in expected])
                self.assertEqual(found, ["end"], "source in the install sandbox")
                self.assertEqual(data["folders"], list(folders))
                if project == "t-77":
                    self.assertEqual(
                        data["local_packages"]["uv"]["status"], "installed", data
                    )
                    loaded = lab.execute(
                        project,
                        *(".venv/bin/python", "-c"),
                        "import helper; print(helper.VALUE)",
                    ).data["stdout"]
                    self.assertEqual(loaded.strip(), sentinel)
                    self.assertEqual(
                        python_versions(lab, project, "six", "iniconfig"),
                        ["1.16.0", "2.0.0"],
                    )
                else:
                    now = digest(lab, project, *folders)
                    self.assertEqual(
                        [[item[0], item[2]] for item in now],
                        [[item[0], item[2]] for item in sent],
                    )
                    both = '[require("ms/package.json").version, require("w")].join()'
                    self.assertEqual(node_version(lab, project, both), "2.1.3,2.1.2")

    @live("T-78", "L")
    def test_t78_a_build_tool_that_is_not_locked(self) -> None:
        """The dependencies are installed and the missing tool is named."""
        build = '[build-system]\nrequires = ["hatchling"]\n'
        build += 'build-backend = "hatchling.build"\n'
        with Lab(self, "t-78", minutes=10) as lab:
            lab.create("t-78")
            write_files(
                lab,
                "t-78",
                {
                    "pyproject.toml": pyproject("six==1.16.0", tail=build),
                    "app/__init__.py": "",
                },
            )
            data = run_install(lab, "t-78", "--update-lockfile")
            built = data["local_packages"]["uv"]
            say(f"The message of uv for the missing build tool:\n{built['stderr']}")
            self.assertEqual(built["status"], "failed", data)
            self.assertEqual(built["missing_build_tools"], ["hatchling"])
            self.assertTrue([w for w in data["warnings"] if "hatchling" in w])
            self.assertEqual(python_versions(lab, "t-78", "six"), ["1.16.0"])
            # What cabin1 reads if the lockfile does not tell which tool it is.
            # pylint: disable-next=protected-access
            named = packages._NO_MODULE.findall(built["stderr"])
            self.assertIn("hatchling", named, built["stderr"])

    @live("T-79", "L")
    def test_t79_two_installs_with_two_places(self) -> None:
        """One waits for the other; both end."""
        with Lab(self, "t-79", "t-79b", minutes=15) as lab:
            busy = [
                name
                for name, entry in lab.host.sandboxes().items()
                if entry["status"] != "stopped"
            ]
            if busy:
                self.skipTest(f"T-79 needs that no sandbox runs: {', '.join(busy)}")
            config = {"format": contract.FORMAT, "limits": {"max_running": 2}}
            lab.paths.config.write_text(json.dumps(config), "utf-8")
            read = "from cabin1 import state; print(state.load_limits().max_running)"
            self.assertEqual(lab.python(read), "2")
            for project in ("t-79", "t-79b"):
                lab.create(project)
                wanted = {"package.json": package_json({"ms": "2.1.3"})}
                write_files(lab, project, wanted)
            lab.env.clear_trace()
            first = pause_install(lab, "t-79", "install", "--update-lockfile")
            argv = ("install", "--project", "t-79b", "--wait", "600", "--json")
            second = lab.env.start(*argv, "--update-lockfile")
            time.sleep(20)
            self.assertIsNone(second.popen.poll(), "the second install did not wait")
            self.assertEqual(lab.env.steps_reached().count("create"), 1)
            self.assertEqual(install_sandboxes(lab, "t-79b"), [])
            first.release()
            lab.check(first.finish(timeout=600), 0)
            lab.check(second.finish(timeout=600), 0)
            lab.env.settle(180)
            for project in ("t-79", "t-79b"):
                self.assertEqual(leftovers(lab, project), [])
                self.assertEqual(
                    node_version(lab, project, 'require("ms/package.json").version'),
                    "2.1.3",
                )

    @live("T-81", "L")
    def test_t81_a_nested_folder_that_is_no_longer_needed(self) -> None:
        """The old nested ``node_modules`` is gone."""
        version = 'require("ms/package.json").version'
        with Lab(self, "t-81", minutes=12) as lab:
            lab.create("t-81")
            files = {
                **workspace("2.1.3", "2.1.2"),
                "packages/w/index.js": f"module.exports = {version};\n",
            }
            write_files(lab, "t-81", files)
            run_install(lab, "t-81", "--update-lockfile")
            nested = "test -d packages/w/node_modules && echo yes || echo no"
            self.assertEqual(lab.shell("t-81", nested), "yes\n")
            write_files(lab, "t-81", workspace("2.1.3", "2.1.3"))
            run_install(lab, "t-81", "--update-lockfile")
            self.assertEqual(lab.shell("t-81", nested), "no\n")
            lock = json.loads(lab.shell("t-81", "cat package-lock.json"))
            self.assertNotIn("packages/w/node_modules/ms", lock["packages"])
            self.assertEqual(node_version(lab, "t-81", 'require("w")'), "2.1.3")
            self.assertEqual(leftovers(lab, "t-81"), [])


class Versions(unittest.TestCase):
    """``--update-lockfile``, ``--upgrade`` and a plain ``install``."""

    @live("T-83", "L")
    def test_t83_add_and_upgrade(self) -> None:
        """Other versions stay, the cooldown holds, and uv accepts the lockfile.

        Also: the cooldown date is not in ``uv.lock``, and ``npm update
        --package-lock-only`` upgrades one package.
        """
        with Lab(self, "t-83", minutes=20) as lab:
            name = contract.sandbox_name("t-83")
            lab.create("t-83")
            write_files(
                lab,
                "t-83",
                {
                    "pyproject.toml": pyproject("six==1.16.0"),
                    "package.json": package_json({"ms": "2.1.2"}),
                },
            )
            run_install(lab, "t-83", "--update-lockfile")
            write_files(
                lab,
                "t-83",
                {
                    "pyproject.toml": pyproject("six>=1.15", "boto3-stubs"),
                    "package.json": package_json(
                        {"ms": "^2.1.0", "electron-to-chromium": "*"}
                    ),
                },
            )
            running = pause_install(lab, "t-83", "stream", "--update-lockfile")
            box = install_sandbox(lab, "t-83")
            published = json.loads(
                lab.host.sbx("exec", box, "python3", "-c", _PUBLISHED).stdout
            )
            added = finish(lab, running)["versions"]

            for manager in ("uv", "npm"):
                self.assertEqual(added[manager]["changed"], [], added)
                self.assertEqual(added[manager]["removed"], [], added)
            self.assertTrue(
                [v for v in added["uv"]["added"] if v.startswith("boto3-stubs ")], added
            )
            self.assertTrue(
                [
                    v
                    for v in added["npm"]["added"]
                    if v.startswith("electron-to-chromium ")
                ],
                added,
            )
            start = _cooldown_start()
            for package in ("ms", "electron-to-chromium"):
                chosen = datetime.fromisoformat(published[package][0])
                self.assertLess(chosen, start, f"{package} is too young")
            for package in ("electron-to-chromium", "boto3-stubs"):
                newest = datetime.fromisoformat(published[package][-1])
                say(
                    f"{package}: the registry has a release within the cooldown: "
                    f"{'yes' if newest > start else 'no, so it was not put to work'}"
                )

            upgraded = run_install(lab, "t-83", "--upgrade", "six")["versions"]
            self.assertEqual(list(upgraded), ["uv"], upgraded)
            self.assertEqual(len(upgraded["uv"]["changed"]), 1, upgraded)
            self.assertTrue(upgraded["uv"]["changed"][0].startswith("six 1.16.0 -> "))
            self.assertEqual(upgraded["uv"]["added"] + upgraded["uv"]["removed"], [])
            upgraded = run_install(lab, "t-83", "--upgrade", "ms")["versions"]
            self.assertEqual(list(upgraded), ["npm"], upgraded)
            self.assertEqual(upgraded["npm"]["changed"], ["ms 2.1.2 -> 2.1.3"])
            self.assertEqual(upgraded["npm"]["added"] + upgraded["npm"]["removed"], [])
            self.assertEqual(
                node_version(lab, "t-83", 'require("ms/package.json").version'), "2.1.3"
            )

            lock = lab.shell("t-83", "cat uv.lock")
            self.assertNotIn("exclude-newer", tomllib.loads(lock).get("options", {}))
            for package, times in _upload_times(lock).items():
                self.assertTrue(times, f"no publish time of {package}")
                self.assertLess(max(times), _cooldown_start(), package)
            lab.env.settle(180)
            # Outside cabin1.
            done = lab.host.sbx(
                *("exec", name, "uv", "sync", "--locked", "--offline"), check=False
            )
            self.assertEqual(done.returncode, 0, done.stderr)

    @live("T-84", "L")
    def test_t84_no_versions_fit_or_the_install_fails(self) -> None:
        """Lockfile and packages stay as they were.

        The install fails once while packages are installed (``pywin32`` has
        files for Windows only) and once because a registry cannot be reached.
        At that point the real texts of uv, pip and npm for a network failure are
        compared with what cabin1 takes as one.
        """
        unset = (
            "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy "
            "-u ALL_PROXY -u all_proxy -u npm_config_proxy -u npm_config_https_proxy"
        )
        closed = " ".join(
            f"{name}={_CLOSED_PROXY}"
            for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        )
        uv = "uv pip install --no-cache --python e-uv/bin/python"
        pip = "e-pip/bin/python -m pip install --no-cache-dir"
        npm = "npm view ms version --fetch-retries=0"
        broken = {
            "uv, closed proxy": f"env {closed} {uv} six",
            "pip, closed proxy": f"{pip} --proxy {_CLOSED_PROXY} six",
            "npm, closed proxy": (
                f"{npm} --proxy={_CLOSED_PROXY} --https-proxy={_CLOSED_PROXY}"
            ),
            "uv, unknown host": (
                f"{unset} {uv} --index-url https://registry.invalid/simple six"
            ),
            "npm, unknown host": f"{unset} {npm} --registry=https://registry.invalid/",
        }
        npmrc = f"proxy={_CLOSED_PROXY}\nhttps-proxy={_CLOSED_PROXY}\nfetch-retries=0\n"
        with Lab(self, "t-84", minutes=20) as lab:
            lab.create("t-84")
            write_files(
                lab,
                "t-84",
                {
                    "pyproject.toml": pyproject("six==1.16.0"),
                    "package.json": package_json({"ms": "2.1.2"}),
                },
            )
            run_install(lab, "t-84", "--update-lockfile")
            before = digest(lab, "t-84", *PACKAGE_SET)

            write_files(lab, "t-84", {"pyproject.toml": pyproject("six>=999")})
            data = run_install(lab, "t-84", "--update-lockfile", expect=6)
            self.assertIn("could not choose versions", data["message"])
            self.assertEqual(digest(lab, "t-84", *PACKAGE_SET), before)

            wanted = pyproject("six>=1.16", "pywin32")
            write_files(lab, "t-84", {"pyproject.toml": wanted})
            data = run_install(lab, "t-84", "--update-lockfile", expect=6)
            self.assertTrue(data["message"].startswith("uv failed"), data)
            self.assertEqual(digest(lab, "t-84", *PACKAGE_SET), before)
            self.assertEqual(leftovers(lab, "t-84"), [])

            write_files(
                lab,
                "t-84",
                {
                    "pyproject.toml": pyproject("six==1.17.0"),
                    "package.json": package_json({"ms": "2.1.3"}),
                },
            )
            running = pause_install(lab, "t-84", "install", "--update-lockfile")
            box = install_sandbox(lab, "t-84")
            proxy = inside(
                lab,
                box,
                f"printf '%s' '{npmrc}' > .npmrc; npm config get https-proxy",
            ).strip()
            answers = inside(lab, box, _beside(broken))
            said = dict(zip(broken, answers.split(_NEXT)[:-1], strict=True))
            data = finish(lab, running, expect=10)

            for how, text in said.items():
                say(f"{how}:\n{text}")
            self.assertEqual(proxy, _CLOSED_PROXY, "the fault was not put in place")
            self.assertIn("registry could not be reached", data["message"])
            self.assertEqual(digest(lab, "t-84", *PACKAGE_SET), before)
            self.assertEqual(leftovers(lab, "t-84"), [])
            for how, text in said.items():
                # A refusal of the policy is not a network failure.
                if "unknown host" in how and "403" in text:
                    continue
                # pylint: disable-next=protected-access
                self.assertRegex(text, lockfile._NETWORK, how)

    @live("T-85", "L")
    def test_t85_a_changed_manifest_without_options(self) -> None:
        """The lockfile stays; the error names ``--update-lockfile``."""
        first = {
            "pyproject.toml": pyproject("six==1.16.0"),
            "package.json": package_json({"ms": "2.1.2"}),
        }
        changes = {
            "pyproject.toml": pyproject("six==1.16.0", "iniconfig==2.0.0"),
            "package.json": package_json({"ms": "2.1.3"}),
        }
        with Lab(self, "t-85", minutes=15) as lab:
            lab.create("t-85")
            write_files(lab, "t-85", first)
            run_install(lab, "t-85", "--update-lockfile")
            before = digest(lab, "t-85", *PACKAGE_SET)
            again = "cabin1 install --project t-85 --update-lockfile --json"
            for manifest, text in changes.items():
                with self.subTest(changed=manifest):
                    write_files(lab, "t-85", {**first, manifest: text})
                    data = run_install(lab, "t-85", expect=6)
                    self.assertIn("lockfile does not match", data["message"], data)
                    self.assertEqual(data["next"], again)
                    self.assertEqual(digest(lab, "t-85", *PACKAGE_SET), before)


# --- Interruption and what runs beside ----------------------------------------


class Interrupted(unittest.TestCase):
    """``install`` and ``backup`` stopped at their steps, and what runs beside."""

    @live("T-43", "L")
    def test_t43_backup_stopped_at_every_step(self) -> None:
        """The repeat makes one backup; earlier ones are not touched."""
        steps = contract.discover().get("backup").steps
        argv = ("backup", "--project", "t-43", "--wait", str(WAIT_S), "--json")
        look = ("exec", "--project", "t-43", "--wait", str(WAIT_S), "--", "true")
        with Lab(self, "t-43", minutes=20) as lab:
            lab.create("t-43")
            write_files(lab, "t-43", {"kept.txt": "kept\n"})
            older = lab.cabin(*argv).data["backup"]["id"]
            for item in backups(lab, "t-43"):
                if item != older:  # the recovery point of the first command
                    lab.paths.backup_record("t-43", item).unlink()
                    lab.paths.backup("t-43", item).unlink()
            cases: list[tuple[str, ...]] = [(step,) for step in steps]
            cases += [("copy", "cleanup"), ("save", "cleanup")]
            for case in cases:
                with self.subTest(killed_at=case):
                    killed(lab, case[0], *argv)
                    if len(case) > 1:
                        killed(lab, case[1], *look)
                    made = lab.cabin(*argv).data["backup"]["id"]
                    lab.env.settle(180)
                    found = backups(lab, "t-43")
                    self.assertEqual(set(found), {older, made})
                    for record in found.values():
                        assert_whole(lab, "t-43", record)
                    folder = lab.paths.project("t-43")
                    self.assertEqual(list(folder.glob("backups/*.part")), [])
                    self.assertEqual(list(folder.glob("operations/*.json")), [])
                    lab.paths.backup_record("t-43", made).unlink()
                    lab.paths.backup("t-43", made).unlink()

    @live("T-43", "L")
    def test_t43_install_stopped_at_every_step(self) -> None:
        """The repeat ends as an uninterrupted ``install`` does.

        The stops of the recovery while packages are replaced are T-75.
        """
        look = ("exec", "--project", "t-43", "--wait", str(WAIT_S), "--", "true")
        cases: list[tuple[str, ...]] = [(step,) for step in install.STEPS]
        cases += [("rules", "recover"), ("delete", "restore")]
        cases += [("delete", "set-discard")]
        with Lab(self, "t-43", minutes=15) as lab:
            lab.create("t-43")
            write_files(lab, "t-43", {"package.json": package_json({"ms": "2.1.3"})})
            run_install(lab, "t-43", "--update-lockfile")
            expected = digest(lab, "t-43", *PACKAGE_SET)
            lab.env.settle(180)
            for case in cases:
                with self.subTest(killed_at=case):
                    lab.restart_clock()
                    killed(lab, case[0], *install_argv("t-43"))
                    if len(case) > 1:
                        killed(lab, case[1], *look)
                    run_install(lab, "t-43")
                    lab.stopped("t-43", 120)
                    self.assertEqual(digest(lab, "t-43", *PACKAGE_SET), expected)
                    self.assertEqual(leftovers(lab, "t-43"), [])
                    lab.env.settle(180)

    @live("T-58", "L")
    def test_t58_a_running_install_is_left_alone(self) -> None:
        """``exec``, ``status`` and ``repair`` do not touch it or call it lost."""
        with Lab(self, "t-58", minutes=10) as lab:
            lab.create("t-58")
            write_files(lab, "t-58", {"pyproject.toml": pyproject("six==1.16.0")})
            running = pause_install(lab, "t-58", "install", "--update-lockfile")
            box = install_sandbox(lab, "t-58")
            ident = lab.host.sandboxes()[box]["id"]
            job = running_job(lab, "t-58")
            worker = lab.record("t-58", job)["worker_pid"]
            status = ("status", "--project", "t-58", "--json")
            commands: tuple[tuple[tuple[str, ...], tuple[int, ...]], ...] = (
                (("exec", "--project", "t-58", "--wait", "5", "--", "true"), (5,)),
                (status, (0,)),
                (("repair", "--project", "t-58", "--wait", "5", "--json"), (0, 5)),
                (("status", "--json"), (0,)),
            )
            for command, codes in commands:
                result = lab.cabin(*command, expect=None)
                self.assertIn(result.code, codes, result.stdout)
                if command[0] == "exec":
                    self.assertEqual(result.data["active"]["id"], job)
                record = lab.record("t-58", job)
                self.assertEqual(record["state"], "running", command)
                self.assertEqual(record["worker_pid"], worker, command)
                self.assertEqual(lab.job("t-58", job)["state"], "running", command)
                self.assertEqual(lab.host.sandboxes()[box]["id"], ident, command)
            finish(lab, running)
            self.assertEqual(lab.record("t-58", job)["state"], "succeeded")
            self.assertEqual(python_versions(lab, "t-58", "six"), ["1.16.0"])

    @live("T-75", "L")
    def test_t75_install_stopped_while_packages_are_replaced(self) -> None:
        """Before the new set is final the old one is back; then the new one is.

        The old set has a nested ``node_modules`` that the new one does not have.
        The recovery is stopped at each step it reaches as well.
        """
        old_files = {
            "pyproject.toml": pyproject("six==1.16.0"),
            **workspace("2.1.3", "2.1.2"),
        }
        new_files = {
            "pyproject.toml": pyproject("six==1.17.0", "iniconfig==2.0.0"),
            **workspace("2.1.2", "2.1.2"),
        }
        argv = install_argv("t-75", "--update-lockfile")
        look = ("exec", "--project", "t-75", "--wait", str(WAIT_S), "--", "true")
        parts = " ".join((*PACKAGE_SET, *old_files))
        keep = f"mkdir ../.t75-old && cp -a --parents {parts} ../.t75-old/"
        reset = (
            "rm -rf .venv node_modules packages/w/node_modules "
            "../.cabin1-install-* && cp -a ../.t75-old/. ."
        )
        recovery = contract.discover().get("install").recovery_steps
        with Lab(self, "t-75", minutes=15) as lab:
            lab.create("t-75")
            write_files(lab, "t-75", old_files)
            run_install(lab, "t-75", "--update-lockfile")
            old = digest(lab, "t-75", *PACKAGE_SET)
            lab.shell("t-75", keep)
            write_files(lab, "t-75", new_files)
            run_install(lab, "t-75", "--update-lockfile")
            new = digest(lab, "t-75", *PACKAGE_SET)

            def shape(found: list[list[str]]) -> tuple[list[str], list[list[str]]]:
                locks = [item for item in found if item[0].endswith(("lock", ".json"))]
                locks = [item for item in locks if "/" not in item[0]]
                return [item[0] for item in found], locks

            self.assertNotEqual(shape(old), shape(new))
            lab.shell("t-75", reset)
            self.assertEqual(digest(lab, "t-75", *PACKAGE_SET), old)

            def stopped_at(*steps: str) -> list[str]:
                """Interrupt, recover and compare; return what recovery passed."""
                lab.restart_clock()  # each interruption has the whole time limit
                lab.shell("t-75", reset)
                write_files(lab, "t-75", new_files)
                killed(lab, steps[0], *argv)
                if len(steps) > 1:
                    killed(lab, steps[1], *look)
                lab.env.clear_trace()
                lab.execute("t-75", "true")
                lab.env.settle(180)
                passed = [s for s in lab.env.steps_reached() if s in recovery]
                found = digest(lab, "t-75", *PACKAGE_SET)
                if steps[0] == "set-final":
                    self.assertEqual(shape(found), shape(new))
                    versions = python_versions(lab, "t-75", "six", "iniconfig")
                    self.assertEqual(versions, ["1.17.0", "2.0.0"])
                else:
                    self.assertEqual(found, old)
                self.assertEqual(leftovers(lab, "t-75"), [])
                return list(dict.fromkeys(passed))

            for step in ("replace", *packages.STEPS):
                passed: list[str] = []
                with self.subTest(killed_at=step):
                    passed = stopped_at(step)
                    self.assertIn("restore", passed)
                for again in passed:
                    with self.subTest(killed_at=(step, again)):
                        stopped_at(step, again)


# --- Backups and removal -----------------------------------------------------


class Removal(unittest.TestCase):
    """``rm``, backups and a sandbox that is gone."""

    @live("T-14", "L")
    def test_t14_rm_backs_up_first(self) -> None:
        """The backup is complete before the removal and holds the files.

        Also: binary data through ``sbx exec`` in both directions, and a rename
        over the empty project folder, as a restore does it.
        """
        rename = (
            "import os\n"
            "project = os.getcwd()\n"
            "print(os.listdir(project))\n"
            "stage = os.path.join(os.path.dirname(project), '.t14-stage')\n"
            "os.mkdir(stage)\n"
            "open(os.path.join(stage, 'moved'), 'w').write('yes')\n"
            "os.rename(stage, project)\n"
        )
        data = os.urandom(1024 * 1024)
        with Lab(self, "t-14", minutes=10) as lab:
            name = contract.sandbox_name("t-14")
            lab.create("t-14")
            listed = lab.execute("t-14", "python3", "-c", rename).data["stdout"]
            self.assertEqual(listed.strip(), "[]", "a new project is not empty")
            self.assertEqual(lab.shell("t-14", "cat moved; rm moved"), "yes")
            staging = lab.paths.staging("t-14")
            staging.mkdir(mode=0o700, parents=True, exist_ok=True)
            (staging / "random").write_bytes(data)
            argv = ("cp", "--project", "t-14", "--wait", str(WAIT_S))
            lab.cabin(*argv, "--in", "random", "--to", "random")
            lab.shell(
                "t-14",
                "mkdir -p d/e && echo content > d/e/f && ln -s d/e/f link && "
                "printf '#!/bin/sh\\n' > run.sh && chmod 755 run.sh",
            )
            lab.env.settle(180)

            removal = ("rm", "--project", "t-14", "--wait", str(WAIT_S), "--json")
            running = lab.env.start(*removal, pause_at="remove")
            running.wait_until_paused(timeout=400)
            operations = lab.paths.project("t-14") / "operations"
            noted = [
                json.loads(path.read_text("utf-8"))["data"].get("backup")
                for path in operations.glob("*.json")
            ]
            self.assertEqual(len(noted), 1, noted)
            record = backups(lab, "t-14")[noted[0]]
            assert_whole(lab, "t-14", record)
            self.assertIn(name, lab.host.sandboxes(), "removed before the pause")
            with tarfile.open(lab.paths.backup("t-14", record["id"])) as archive:

                def content(path: str) -> bytes:
                    found = archive.extractfile(f"files/{path}")
                    assert found is not None  # nosec B101  # a regular file
                    return found.read()

                self.assertEqual(content("random"), data)
                self.assertEqual(content("d/e/f"), b"content\n")
                self.assertEqual(archive.getmember("files/link").linkname, "d/e/f")
                self.assertTrue(archive.getmember("files/run.sh").mode & 0o100)
            running.release()
            result = lab.check(running.finish(timeout=600), 0).data
            self.assertEqual(result["backup"], record["id"])
            self.assertIs(result["removed"], True)
            self.assertNotIn(name, lab.host.sandboxes())
            assert_whole(lab, "t-14", record)

    @live("T-54", "L")
    def test_t54_a_sandbox_removed_outside_cabin1(self) -> None:
        """It is reported as missing with the newest backup; the other works."""
        with Lab(self, "t-54", "t-54b", minutes=10) as lab:
            name, other = (contract.sandbox_name(p) for p in ("t-54", "t-54b"))
            for project in ("t-54", "t-54b"):
                lab.create(project)
                write_files(lab, project, {"kept.txt": f"{project}\n"})
            argv = ("backup", "--project", "t-54", "--wait", str(WAIT_S), "--json")
            newest = lab.cabin(*argv).data["backup"]["id"]
            files = digest(lab, "t-54b", ".")
            ident = lab.host.sandboxes()[other]["id"]
            lab.env.settle(180)
            lab.host.sbx("rm", name, "--force", timeout=200)

            status = lab.cabin("status", "--project", "t-54", "--json").data
            report = status["projects"][0]
            self.assertEqual(report["sandbox"]["state"], "missing")
            self.assertEqual(report["backup"]["id"], newest)
            self.assertIn("sandbox-missing", [f["check"] for f in report["drift"]])
            lab.execute("t-54", "true", expect=8)
            self.assertEqual(lab.create("t-54", expect=8)["next"], "ask_owner")
            self.assertNotIn(name, lab.host.sandboxes(), "it was made again")

            self.assertEqual(digest(lab, "t-54b", "."), files)
            self.assertEqual(lab.host.sandboxes()[other]["id"], ident)
            status = lab.cabin("status", "--project", "t-54b", "--json").data
            self.assertNotIn(
                "sandbox-missing",
                [f["check"] for f in status["projects"][0]["drift"]],
            )


if __name__ == "__main__":
    kit.live.say("run these with: python3 tests/run.py --live T-nn")
