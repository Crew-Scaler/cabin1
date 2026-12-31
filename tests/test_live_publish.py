"""Live acceptance tests of phase Publishing, kind L (design 17, test plan).

Every test runs only with ``python3 tests/run.py --live T-nn``. It uses the real
sbx and only sandboxes named ``cabin1-t-nn...`` that it creates itself, with the
install and test sandboxes of those, and it removes them afterwards, also after
a failure. A ``submit`` needs two sandbox places.

The repository is an example one in the state folder of the test. The test
approves it by writing the registry there, as ``repo add`` needs the owner.
Nothing of the host or of a Git hosting is changed. The kinds O and H are in
``test_live_publish_host.py``, which uses the functions of this module.
"""

# The live tests of the phase in one module, as for the earlier phases. A live
# test is one sequence of steps with what it compares.
# pylint: disable=too-many-locals
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess  # nosec B404  # Git on an example repository of the test
import tarfile
import time
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import kit.live
from kit.live import WAIT_S, Lab, live, say
from kit.processes import Running
from test_live_data import (
    inside,
    package_json,
    pyproject,
    run_install,
    running_job,
    write_files,
)

from cabin1 import contract

GIT = "/usr/bin/git"
DEMO = "demo"
# How long a submit waits for its two places: other lanes may use them.
_PLACES_S = 600
_BOTH_REGISTRIES = {"pypi.org:443", "registry.npmjs.org:443"}
# What a request from a sandbox may answer: refused by the proxy, or nothing.
_REFUSED = {"403", "000"}
_ASK_REGISTRIES = (
    "for url in https://pypi.org/simple/six/ https://registry.npmjs.org/ms; do "
    'curl -s -m 10 -o /dev/null -w "code=%{http_code}\\n" "$url"; done; echo end'
)

# The tests that run in the test sandbox: the dependency is there, the registry
# is not.
_TEST_APP = """import unittest
import urllib.request

import six


class Inside(unittest.TestCase):
    def test_dependency(self):
        self.assertEqual(six.__version__, "1.16.0")

    def test_no_registry(self):
        for url in ("https://pypi.org/simple/six/", "https://example.com/"):
            with self.subTest(url):
                with self.assertRaises(OSError):
                    urllib.request.urlopen(url, timeout=15)
"""
_CHECK_JS = """const found = require("ms/package.json").version;
if (found !== "2.1.3") process.exit(1);
"""
_PACKAGE_JSON = package_json({"ms": "2.1.3"}, scripts={"test": "node check.js"})
# A project with npm dependencies only, and one that also has Python ones.
NPM_PROJECT = {"package.json": _PACKAGE_JSON, "check.js": _CHECK_JS}
BOTH_PROJECT = {
    **NPM_PROJECT,
    "pyproject.toml": pyproject("six==1.16.0"),
    "tests/__init__.py": "",
    "tests/test_app.py": _TEST_APP,
}


# --- The example repository ---------------------------------------------------


def git(folder: Path, *args: str) -> bytes:
    """Run Git in an example repository, without the owner's settings."""
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/var/empty",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        **{f"GIT_{who}_NAME": "a" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "a" for who in ("AUTHOR", "COMMITTER")},
    }
    done = subprocess.run(  # nosec B603  # fixed program, arguments of the test
        [GIT, *args],
        cwd=folder,
        env=environment,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return done.stdout


def approve_repository(lab: Lab, name: str, url: str) -> None:
    """Approve a repository by writing the registry of the test state.

    ``repo add`` asks for the owner; the registry here is the test's own.
    """
    entry = {"url": url, "branch": None, "added_at": contract.timestamp()}
    record = {"format": contract.FORMAT, "repos": {name: entry}}
    lab.paths.repos.write_text(json.dumps(record), "utf-8")
    lab.paths.repos.chmod(0o600)


def example_repository(
    lab: Lab,
    files: Mapping[str, str],
    links: Mapping[str, str] | None = None,
    executable: Sequence[str] = (),
) -> Path:
    """Make a repository in the state folder of the test and approve it."""
    folder = lab.env.root / "source"
    folder.mkdir()
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
        path.chmod(0o755 if name in executable else 0o644)
    for name, target in (links or {}).items():
        os.symlink(target, folder / name)
    git(folder, "init", "-q", "-b", "main", "--template=")
    git(folder, "add", "-A", "-f", ".")
    git(folder, "commit", "-q", "-m", "base")
    approve_repository(lab, DEMO, str(folder))
    return folder


# --- cabin1 -------------------------------------------------------------------


def seed(lab: Lab, project: str, repo: str = DEMO) -> dict[str, Any]:
    """Run ``seed`` to its end."""
    argv = ("seed", "--project", project, "--repo", repo, "--wait", str(WAIT_S))
    data = lab.cabin(*argv, "--json", timeout=900).data
    lab.env.settle(180)
    return data


def submit_argv(project: str, *options: str, repo: str = DEMO) -> tuple[str, ...]:
    """Return a ``submit`` command line."""
    argv = ("submit", "--project", project, "--repo", repo)
    return (*argv, "--wait", str(_PLACES_S), *options, "--json")


def submit(
    lab: Lab, project: str, *options: str, repo: str = DEMO, expect: int = 0
) -> dict[str, Any]:
    """Run ``submit`` to its end and return its result."""
    argv = submit_argv(project, *options, repo=repo)
    data = lab.cabin(*argv, expect=expect, timeout=1800).data
    lab.env.settle(180)  # the worker and the watchdog
    return data


def helpers(lab: Lab, project: str) -> list[str]:
    """Return the install and test sandboxes of a project that sbx lists."""
    prefix = f"{contract.sandbox_name(project)}."
    return sorted(n for n in lab.host.sandboxes() if n.startswith(prefix))


def sandbox_rules(rules: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    """Return the rules of one sandbox."""
    return [
        rule
        for rule in rules
        if rule.get("sandbox_id") == name or rule.get("scope") == f"sandbox:{name}"
    ]


def _allowed(rules: list[dict[str, Any]], name: str) -> set[str]:
    """Return the network resources that a sandbox is allowed by its rules."""
    return {
        resource
        for rule in sandbox_rules(rules, name)
        if rule["decision"] == "allow"
        and not str(rule["resource_type"]).startswith("filesystem:")
        for resource in rule["resources"]
    }


def leftovers(lab: Lab, project: str) -> list[str]:
    """Return what an ended ``submit`` must not leave behind."""
    folder = lab.paths.project(project)
    found = [str(path.name) for path in folder.glob("operations/*.json")]
    found += [str(path.name) for path in folder.glob("tests/*.json")]
    found += [str(path.name) for path in folder.glob("installs/*.json")]
    candidates = lab.paths.candidates / project
    found += [
        str(path.name)
        for path in candidates.glob("*")
        if not (path / "candidate.json").is_file()
    ]
    found += helpers(lab, project)
    rules = lab.host.rules()
    prefix = f"{contract.sandbox_name(project)}."
    found += [
        str(rule["id"])
        for rule in rules
        if str(rule.get("sandbox_id") or "").startswith(prefix)
        or str(rule.get("scope")).startswith(f"sandbox:{prefix}")
    ]
    return found


def candidate_record(lab: Lab, project: str, digest: str) -> dict[str, Any]:
    """Return what ``submit`` saved of a candidate."""
    path = lab.paths.candidates / project / digest / "candidate.json"
    found: dict[str, Any] = json.loads(path.read_text("utf-8"))
    return found


# --- T-15 ---------------------------------------------------------------------


class RoundTrip(unittest.TestCase):
    """What is seeded and not edited comes back as it was."""

    @live("T-15", "L")
    def test_t15_export_attributes_give_an_empty_diff(self) -> None:
        """``export-ignore`` and ``export-subst`` drop and change nothing."""
        attributes = (
            "dropped.txt export-ignore\nfolder export-ignore\n"
            "stamp.txt export-subst\n"
        )
        files = {
            ".gitattributes": attributes,
            "README.md": "example\n",
            "dropped.txt": "git archive would leave this out\n",
            "folder/inside.txt": "and this folder\n",
            "stamp.txt": "$Format:%H$\n",
            ".cache/tracked.txt": "tracked under an excluded folder\n",
            "run.sh": "#!/bin/sh\n",
        }
        with Lab(self, "t-15", minutes=12) as lab:
            source = example_repository(lab, files, {"link": "README.md"}, ["run.sh"])
            # The fixture means something only if git archive would differ.
            packed = git(source, "archive", "HEAD")
            with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
                names = archive.getnames()
                stamp = archive.extractfile("stamp.txt")
                assert stamp is not None  # nosec B101  # a regular file
                self.assertNotEqual(stamp.read(), b"$Format:%H$\n")
            self.assertNotIn("dropped.txt", names)
            self.assertNotIn("folder/inside.txt", names)
            tree = git(source, "rev-parse", "HEAD^{tree}").decode().strip()

            lab.create("t-15")
            seed(lab, "t-15")
            there = lab.shell(
                "t-15",
                "cat dropped.txt folder/inside.txt stamp.txt && test -x run.sh && "
                "readlink link",
            )
            self.assertEqual(
                there,
                files["dropped.txt"]
                + files["folder/inside.txt"]
                + files["stamp.txt"]
                + "README.md\n",
            )

            data = submit(lab, "t-15")
            self.assertEqual(data["changes"], [], data)
            self.assertEqual(data["diff"], "")
            self.assertIs(data["diff_truncated"], False)
            self.assertEqual(data["ignored"], [])
            self.assertEqual(data["left_out"], [])
            self.assertEqual(data["highlighted"], [])
            self.assertIn(
                {"path": ".cache/tracked.txt", "reason": "excluded"}, data["skipped"]
            )
            record = candidate_record(lab, "t-15", data["candidate"])
            self.assertEqual(record["tree"], tree, "not the tree of the base commit")
            self.assertEqual(leftovers(lab, "t-15"), [])


# --- T-20 ---------------------------------------------------------------------


def _plant(marks: str) -> str:
    """Return a script that plants Git programs, each leaving its own mark."""
    mark = shlex.quote(marks)
    return f"""
set -e
M={mark}
git init -q
for hook in pre-commit post-commit post-checkout post-index-change \\
    reference-transaction pre-auto-gc; do
  printf '#!/bin/sh\\ntouch "%s/hook-%s"\\n' "$M" "$hook" > ".git/hooks/$hook"
  chmod 755 ".git/hooks/$hook"
done
printf '#!/bin/sh\\ntouch "%s/fsmonitor"\\nexit 1\\n' "$M" > .git/fsmonitor.sh
chmod 755 .git/fsmonitor.sh
git config core.fsmonitor .git/fsmonitor.sh
git config filter.planted.clean "touch '$M/clean'; cat"
git config filter.planted.smudge "touch '$M/smudge'; cat"
git config diff.planted.textconv "touch '$M/textconv'; cat"
printf '*.txt filter=planted diff=planted\\n' > .gitattributes
printf 'one\\n' > notes.txt
"""


def _fire(marks: str) -> str:
    """Return a script that shows inside the VM that the planted programs run."""
    mark = shlex.quote(marks)
    return f"""
set -e
M={mark}
sudo -n mkdir -p "$M" && sudo -n chmod 1777 "$M"
git add -A
git -c user.name=a -c user.email=a -c commit.gpgsign=false commit -qm planted
printf 'two\\n' >> notes.txt
git diff >/dev/null
rm notes.txt && git checkout -q -- notes.txt
git status >/dev/null
ls "$M"
rm -f "$M"/*
"""


def _bare_repository(marks: str) -> dict[str, str]:
    """Return files that look like a Git folder at the top of the project."""
    hook = f"#!/bin/sh\ntouch {shlex.quote(marks + '/bare-hook')}\n"
    config = (
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"
        "\thooksPath = hooks\n\tfsmonitor = sh hooks/post-index-change\n"
        '[filter "planted"]\n\tclean = sh hooks/post-index-change; cat\n'
    )
    return {
        "HEAD": "ref: refs/heads/main\n",
        "config": config,
        "hooks/post-index-change": hook,
        "hooks/pre-commit": hook,
        "objects/info/kept": "",
        "refs/heads/kept": "",
        "sub/.gitattributes": "* filter=planted diff=planted\n",
        "sub/file.txt": "text\n",
        ".lfsconfig": "[lfs]\n\turl = https://example.com/lfs\n",
    }


class HostGit(unittest.TestCase):
    """What the sandbox plants for Git stays in the sandbox."""

    @live("T-20", "L")
    def test_t20_planted_hooks_and_filters_do_not_run(self) -> None:
        """None runs on the host; a ``.git`` folder is refused.

        Each planted program would make a file in a folder of the host. A first
        look shows that the same programs do run for Git inside the VM.
        """
        with Lab(self, "t-20", minutes=12) as lab:
            folder = lab.env.root / "t20-ran"
            folder.mkdir()
            marks = str(folder)
            example_repository(lab, {"README.md": "example\n"})
            lab.create("t-20")
            seed(lab, "t-20")
            lab.shell("t-20", _plant(marks))
            fired = lab.shell("t-20", _fire(marks)).split()
            self.assertLessEqual(
                {"hook-pre-commit", "fsmonitor", "clean", "smudge", "textconv"},
                set(fired),
                f"the planted programs do not run inside the VM: {fired}",
            )
            lab.env.settle(180)
            self.assertEqual(list(folder.iterdir()), [])

            refused = submit(lab, "t-20", expect=8)
            reasons = [problem["reason"] for problem in refused["problems"]]
            self.assertIn(".git path", reasons, refused["message"])
            self.assertEqual(list(folder.iterdir()), [], "ran on the host")

            lab.shell("t-20", "rm -rf .git")
            planted = _bare_repository(marks)
            write_files(lab, "t-20", planted)
            data = submit(lab, "t-20")
            changed = {change["path"] for change in data["changes"]}
            self.assertLessEqual({".gitattributes", "notes.txt", *planted}, changed)
            self.assertIn(".gitattributes", data["highlighted"])
            self.assertEqual(list(folder.iterdir()), [], "ran on the host")
            self.assertEqual(leftovers(lab, "t-20"), [])


# --- T-21 ---------------------------------------------------------------------


class _Watched:
    """What the sandboxes of one ``submit`` were seen to be allowed."""

    def __init__(self, lab: Lab, project: str) -> None:
        self.lab = lab
        self.prefix = f"{contract.sandbox_name(project)}."
        self.installs: set[str] = set()
        self.tests: set[str] = set()
        self.install_allows: set[str] = set()
        self.test_allows: set[str] = set()
        self.answers: list[list[str]] = []  # of the test sandbox, during install

    def look(self) -> None:
        """Note the helper sandboxes and ask the test sandbox for a registry."""
        boxes = self.lab.host.sandboxes()
        rules = self.lab.host.rules()
        installing = [n for n in boxes if n.startswith(f"{self.prefix}install-")]
        testing = [n for n in boxes if n.startswith(f"{self.prefix}test-")]
        self.installs.update(installing)
        self.tests.update(testing)
        for box in installing:
            self.install_allows |= _allowed(rules, box)
        for box in testing:
            self.test_allows |= _allowed(rules, box)
            if installing and len(self.answers) < 3:
                self.lab.host.owned.add(box)
                done = self.lab.host.sbx(
                    "exec", box, "sh", "-c", _ASK_REGISTRIES, check=False
                )
                codes = re.findall(r"code=(\d{3})", done.stdout)
                if not done.returncode and len(codes) == 2:
                    self.answers.append(codes)

    def until_paused(self, running: Running) -> None:
        """Watch until ``submit`` waits at its step."""
        while not (running.folder / "paused").exists():
            if running.popen.poll() is not None:
                self.lab.case.fail(f"submit ended early: {running.finish().stdout}")
            self.look()
            time.sleep(0.5)


class Dependencies(unittest.TestCase):
    """Where the dependencies of the test sandbox come from."""

    @live("T-21", "L")
    def test_t21_dependencies_come_from_an_install_sandbox(self) -> None:
        """The test sandbox is never online; a failed install is reported."""
        with Lab(self, "t-21", minutes=20) as lab:
            example_repository(lab, BOTH_PROJECT)
            lab.create("t-21")
            seed(lab, "t-21")
            run_install(lab, "t-21", "--update-lockfile")

            watched = _Watched(lab, "t-21")
            running = lab.env.start(*submit_argv("t-21"), pause_at="tests")
            watched.until_paused(running)
            # At the step "tests" the dependencies are in place, and nothing ran.
            there = helpers(lab, "t-21")
            self.assertEqual(len(there), 1, f"not only the test sandbox: {there}")
            box = there[0]
            self.assertIn(".test-", box)
            lab.host.owned.add(box)
            own = lab.host.own_rules(box)
            allows = _allowed(lab.host.rules(), box)
            asked = inside(lab, box, _ASK_REGISTRIES)
            blocked = [entry["host"] for entry in lab.host.policy_log(box)["blocked"]]
            running.release()
            data = lab.check(running.finish(timeout=900), 0).data
            lab.env.settle(180)

            self.assertEqual(len(watched.installs), 1, "no install sandbox was seen")
            self.assertEqual(watched.tests, {box})
            self.assertLessEqual(_BOTH_REGISTRIES, watched.install_allows)
            self.assertEqual(watched.test_allows | allows, set(), "allowed to connect")
            self.assertIn(("deny", "network", "**"), own)
            self.assertTrue(watched.answers, "the test sandbox was not asked in time")
            for codes in [*watched.answers, re.findall(r"code=(\d{3})", asked)]:
                self.assertEqual(len(codes), 2, asked)
                self.assertLessEqual(set(codes), _REFUSED, codes)
            self.assertIn("pypi.org:443", blocked)

            tests = data["tests"]
            self.assertEqual(tests["status"], "passed", tests)
            self.assertEqual(tests["dependencies"]["status"], "installed", tests)
            self.assertEqual(sorted(tests["dependencies"]["managers"]), ["npm", "uv"])
            self.assertEqual(
                [run["status"] for run in tests["runs"]], ["passed", "passed"], tests
            )
            self.assertEqual(leftovers(lab, "t-21"), [])

            # A dependency that the lockfile does not have: the install fails.
            wanted = pyproject("six==1.16.0", "iniconfig==2.0.0")
            write_files(lab, "t-21", {"pyproject.toml": wanted})
            data = submit(lab, "t-21")
            tests = data["tests"]
            self.assertEqual(tests["status"], "install_failed", tests)
            self.assertEqual(tests["dependencies"]["status"], "failed", tests)
            self.assertTrue(tests["dependencies"]["message"], tests)
            self.assertEqual(tests["runs"], [])
            say(f"The message of the failed install:\n{tests['dependencies']}")
            record = candidate_record(lab, "t-21", data["candidate"])
            self.assertEqual(record["tests"]["status"], "install_failed")
            self.assertEqual(leftovers(lab, "t-21"), [])


# --- T-43 ---------------------------------------------------------------------


def _kill_during_install(lab: Lab, project: str) -> None:
    """End the worker of a ``submit`` while its install sandbox exists."""
    running = lab.env.start(*submit_argv(project))
    prefix = f"{contract.sandbox_name(project)}.install-"
    while not any(n.startswith(prefix) for n in lab.host.sandboxes()):
        if running.popen.poll() is not None:
            lab.case.fail(f"no install sandbox was seen: {running.finish().stdout}")
        time.sleep(0.2)
    job = running_job(lab, project)
    os.kill(lab.record(project, job)["worker_pid"], signal.SIGKILL)
    lab.check(running.finish(timeout=900), None)
    lab.env.settle(180)


class Interrupted(unittest.TestCase):
    """``submit`` stopped at its steps and repeated."""

    @live("T-43", "L")
    def test_t43_submit_stopped_at_every_step(self) -> None:
        """The repeat ends as an uninterrupted ``submit`` does.

        Also stopped: the recovery, and the worker while the install sandbox
        exists, which no step of ``submit`` marks. Host temporary files have no
        name, so none can be left.
        """
        steps = contract.discover().get("submit").steps
        argv = submit_argv("t-43")
        look = ("exec", "--project", "t-43", "--wait", str(WAIT_S), "--", "true")
        cases: list[tuple[str, ...]] = [(step,) for step in steps]
        cases += [("sandbox", "recover"), ("delete", "recover"), ("save", "recover")]
        cases += [("installing",)]
        with Lab(self, "t-43", minutes=20) as lab:
            example_repository(lab, NPM_PROJECT)
            lab.create("t-43")
            seed(lab, "t-43")
            run_install(lab, "t-43", "--update-lockfile")

            first = submit(lab, "t-43")
            self.assertEqual(first["tests"]["status"], "passed", first["tests"])
            expected = first["candidate"]
            self.assertEqual(leftovers(lab, "t-43"), [])
            folder = lab.paths.candidates / "t-43"
            for case in cases:
                with self.subTest(killed_at=case):
                    lab.restart_clock()  # each case has the whole time limit
                    shutil.rmtree(folder)
                    if case[0] == "installing":
                        _kill_during_install(lab, "t-43")
                    else:
                        lab.kill_at(case[0], *argv)
                        lab.env.settle(180)
                    if len(case) > 1:
                        lab.kill_at(case[1], *look)
                        lab.env.settle(180)
                    again = submit(lab, "t-43")
                    self.assertEqual(again["candidate"], expected)
                    self.assertEqual(again["tests"]["status"], "passed", again["tests"])
                    self.assertEqual([p.name for p in folder.iterdir()], [expected])
                    self.assertEqual(leftovers(lab, "t-43"), [])
                    lab.stopped("t-43", 120)


if __name__ == "__main__":
    kit.live.say("run these with: python3 tests/run.py --live T-nn")
