"""Tests of ``cabin1 submit`` (unit P2, design 12), kind A.

cabin1 runs as a real process with the replaced sbx of ``test_install``, where
``sbx exec`` runs in a folder of the host that stands for the sandbox. The test
runners of a test sandbox are answered here: ``unittest`` runs for real and
``npm test`` or anything else does what the control file says.
"""

# One test module for each module of a unit, as tests/run.py lists them.
# pylint: disable=too-many-lines
from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404  # runs the tests of the example project
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import test_install as guest
from kit import env as kit_env
from kit import fakesbx, jsoncheck, processes
from test_repos import Source, register

from cabin1 import contract

PROJECT = "t-1"
SANDBOX = "cabin1-t-1"
SUBMIT = ["submit", "--project", PROJECT, "--repo", "demo"]
APP = "VALUE = 1\n"
TEST_APP = """import unittest

import app


class Value(unittest.TestCase):
    def test_value(self):
        self.assertIn(app.VALUE, (1, 2))
"""
PLAIN = {
    ".gitignore": ".env\n",
    "README.md": "example\n",
    "app.py": APP,
}
TESTED = {**PLAIN, "tests/__init__.py": "", "tests/test_app.py": TEST_APP}
UV = {**guest.UV_FILES, **TESTED}
NPM = {
    **guest.NPM_FILES,
    "package.json": json.dumps(
        {
            "name": "root",
            "workspaces": ["packages/*"],
            "scripts": {"test": "node --test"},
        }
    ),
}
# Put together at run time, so that no file holds a URL with a password.
PASSWORD = "-".join(["correct", "horse", "battery"])


def _url(password: str) -> str:
    return "postgresql" + "://" + f"app:{password}@localhost:5432/db"


# --- The sandbox side of the replaced sbx -------------------------------------


def _runner(words: list[str]) -> bool:
    return (
        words[:1] == ["test"]
        or words[1:3] in (["-m", "unittest"], ["-m", "pytest"])
        or words[:2] == ["npm", "test"]
    )


def _run_tests(data: Path, boxes: Path, name: str, words: list[str], limit: str) -> int:
    """Answer a command that looks for tests or runs them."""
    box = boxes / name / "workspace"
    box.mkdir(parents=True, exist_ok=True)
    if words[0] == "test":
        done = subprocess.run(  # nosec B603  # what cabin1 asks about its files
            ["/bin/test", *words[1:]], cwd=box, check=False
        )
        return done.returncode
    with fakesbx._state(data) as held:  # pylint: disable=protected-access
        entry = {
            "box": name,
            "argv": words,
            "limit": limit,
            "files": guest._tree(box),  # pylint: disable=protected-access
            "sandboxes": sorted(held["sandboxes"]),
            "rules": [
                [rule["decision"], rule["resources"]]
                for rule in held["rules"]
                if rule.get("sandbox_id") == name
            ],
        }
    with open(boxes / "testruns.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")
    control = guest._control(boxes).get("tests", {})  # pylint: disable=W0212
    if control.get("wait"):
        (boxes / "waiting").touch()
        # pylint: disable-next=protected-access
        while guest._control(boxes).get("tests", {}).get("wait"):
            with fakesbx._state(data) as held:  # pylint: disable=protected-access
                if name not in held["sandboxes"]:
                    sys.stderr.write("error: context canceled\n")
                    return 137
            time.sleep(0.05)
    if "code" in control or words[0] == "npm":
        sys.stdout.write(control.get("out", ""))
        return int(control.get("code", 0))
    sys.stdout.flush()
    done = subprocess.run(  # nosec B603  # the tests of the example project
        [sys.executable, "-B", *words[1:]], cwd=box, check=False
    )
    return done.returncode


def guest_main(data: str, boxes: str, argv: list[str]) -> int:
    """Run as sbx."""
    words, _, inner = fakesbx._parse(argv)  # pylint: disable=protected-access
    command = inner[3:] if inner and inner[0].endswith("timeout") else inner
    control = guest._control(Path(boxes))  # pylint: disable=protected-access
    if words[:1] == ["create"] and control.get("create", {}).get("no_deny"):
        code = guest.guest_main(data, boxes, argv)
        with fakesbx._state(Path(data)) as held:  # pylint: disable=W0212
            held["rules"] = [
                rule
                for rule in held["rules"]
                if ".test-" not in str(rule.get("sandbox_id"))
            ]
        return code
    if words[:1] != ["exec"] or not command or not _runner(command):
        return guest.guest_main(data, boxes, argv)
    code = fakesbx.main(data, argv)  # records the call and applies faults
    if code:
        return code
    return _run_tests(Path(data), Path(boxes), words[1], command, inner[2])


# --- The host of a test -------------------------------------------------------


class Host(guest.Host):
    """A host whose sbx also answers the test runners."""

    def __init__(self) -> None:
        super().__init__()
        self.env.fake.program.write_text(
            f"#!{sys.executable} -BI\n# cabin1-fake-sbx\nimport sys\n"
            f"sys.path.insert(0, {str(guest.TESTS)!r})\n"
            "from test_submit import guest_main\n"
            f"sys.exit(guest_main({str(self.env.fake.data)!r}, "
            f"{str(self.boxes)!r}, sys.argv[1:]))\n",
            "utf-8",
        )

    def test_runs(self) -> list[dict[str, Any]]:
        """Return what the test runners were run with."""
        path = self.boxes / "testruns.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]

    def helpers(self) -> list[str]:
        """Return the test and install sandboxes that exist."""
        return [
            name
            for name in self.env.fake.sandboxes()
            if ".test-" in name or ".install-" in name
        ]

    def candidates(self) -> list[Path]:
        """Return the records of the saved candidates."""
        folder = self.env.state / "candidates" / PROJECT
        return sorted(folder.glob("*/candidate.json"))

    def candidate(self, digest: str) -> dict[str, Any]:
        """Return the record of one candidate."""
        path = self.env.state / "candidates" / PROJECT / digest / "candidate.json"
        found: dict[str, Any] = json.loads(path.read_text("utf-8"))
        return found

    def written(self) -> str:
        """Return all records and logs that cabin1 wrote."""
        return "\n".join(
            path.read_text("utf-8", "replace")
            for pattern in ("*.json", "*.jsonl", "*.stdout", "*.stderr", "*.prev")
            for path in sorted(self.env.state.rglob(pattern))
        )


class SubmitCase(unittest.TestCase):
    """Base class: a seeded project."""

    FILES: dict[str, str] = TESTED

    def make_source(self, files: dict[str, str]) -> Source:
        """Return a repository with these files."""
        source = Source(self)
        for name, text in files.items():
            source.write(name, text.encode())
        source.commit()
        return source

    def make_host(
        self,
        files: dict[str, str] | None = None,
        source: Source | None = None,
        ref: str | None = None,
    ) -> Host:
        """Return a fresh host with a seeded project."""
        source = source or self.make_source(files or self.FILES)
        host = Host()
        self.addCleanup(host.close)
        host.create()
        register(host.env, source)
        seed = ["seed", "--project", PROJECT, "--repo", "demo"]
        result = host.env.run(*seed, *(["--ref", ref] if ref else []), timeout=120)
        self.assertEqual(result.code, 0, result.stdout + result.stderr)
        host.env.clear_trace()
        return host

    def submit(
        self, host: Host, *extra: str, code: int = 0, argv: list[str] | None = None
    ) -> dict[str, Any]:
        """Run ``submit``, check its exit code and return the JSON object."""
        result = host.env.run(*(argv or SUBMIT), *extra, timeout=180)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data

    def assert_clean(self, host: Host) -> None:
        """No helper sandbox, rule or operation is left; the project is stopped."""
        host.env.settle()
        self.assertEqual(host.helpers(), [])
        rules = [r["scope"] for r in host.env.fake.rules()]
        self.assertEqual([r for r in rules if ".test-" in r or ".install-" in r], [])
        self.assertEqual(host.records("operations"), [])
        self.assertEqual(host.records("tests"), [])
        self.assertEqual(host.env.fake.sandboxes()[SANDBOX]["status"], "stopped")


# --- The candidate and the output ---------------------------------------------


class CandidateTest(SubmitCase):
    """What the candidate holds and what submit prints."""

    FILES = PLAIN

    def test_no_edits_give_an_empty_diff(self) -> None:
        """Success, an empty diff and a saved candidate (T-15, part A)."""
        host = self.make_host()
        data = self.submit(host)
        self.assertEqual((data["changes"], data["diff"]), ([], ""), data)
        self.assertRegex(data["candidate"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(data["target_branch"], "main")
        self.assertEqual(data["base_findings"], 0)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(data["changed"], "yes")
        record = host.candidate(data["candidate"])
        self.assertEqual(record["base_findings"], 0)
        self.assertEqual(record["tests"], data["tests"])
        self.assertEqual(record["branch"], "main")
        self.assertIsNotNone(host.record()["last_submit"])
        self.assert_clean(host)

    def test_edits_and_deletion(self) -> None:
        """Added, changed and deleted files; excluded folders stay (T-16)."""
        host = self.make_host()
        host.files({"new.py": "x = 1\n", "app.py": "VALUE = 2\n"})
        host.files({"node_modules/x/y.js": "1\n", ".venv/lib/z.py": "1\n"})
        host.files({"sub/__pycache__/a.pyc": "1\n"})
        (host.project / "README.md").unlink()
        before = guest._tree(host.project)  # pylint: disable=protected-access
        data = self.submit(host)
        self.assertEqual(
            {c["path"]: c["status"] for c in data["changes"]},
            {"README.md": "deleted", "app.py": "modified", "new.py": "added"},
        )
        self.assertIn("-example", data["diff"])
        self.assertIn("+VALUE = 2", data["diff"])
        self.assertNotIn("node_modules", data["diff"])
        self.assertFalse(data["diff_truncated"])
        # submit never changes the project (design 12 point 1).
        after = guest._tree(host.project)  # pylint: disable=protected-access
        self.assertEqual(after, before)
        self.assert_clean(host)

    def test_ignored_new_file_is_listed(self) -> None:
        """A new ``.env`` that ``.gitignore`` names is not added (T-35)."""
        host = self.make_host()
        host.files({".env": "A=1\n"})
        data = self.submit(host)
        self.assertEqual(data["ignored"], [".env"])
        self.assertEqual(data["changes"], [])
        self.assertNotIn("A=1", data["diff"])

    def test_same_content_same_hash(self) -> None:
        """The hash depends on the content and the texts only."""
        host = self.make_host()
        host.files({"app.py": "VALUE = 2\n"})
        first = self.submit(host)
        again = self.submit(host)
        self.assertEqual(again["candidate"], first["candidate"])
        other = self.submit(host, "--message", "Another message")
        self.assertNotEqual(other["candidate"], first["candidate"])
        host.files({"app.py": "VALUE = 1\n"})
        self.assertNotEqual(self.submit(host)["candidate"], first["candidate"])

    def test_message_and_title(self) -> None:
        """The first line of the message is the title, the rest the text."""
        host = self.make_host()
        data = self.submit(host, "--message", "Fix it\n\nBecause.\nReally.")
        self.assertEqual(data["pull_request_title"], "Fix it")
        self.assertEqual(data["pull_request_body"], "Because.\nReally.")
        self.assertEqual(data["commit_message"], "Fix it\n\nBecause.\nReally.")
        data = self.submit(host, "--message", "One line", "--title", "A title")
        self.assertEqual(data["pull_request_title"], "A title")
        self.assertTrue(data["pull_request_body"])
        data = self.submit(host)
        self.assertTrue(data["commit_message"] and data["pull_request_title"])

    def test_hidden_characters_and_highlighted_files(self) -> None:
        """A bidirectional character and a changed CI file are reported."""
        host = self.make_host()
        hidden = "x = 'a" + chr(0x202E) + "b'\n"
        host.files({"new.py": hidden, "Makefile": "all:\n"})
        data = self.submit(host)
        self.assertEqual(data["hidden_characters"][0]["codepoint"], "U+202E")
        self.assertEqual(data["highlighted"], ["Makefile"])

    def test_target_branch_moved_is_a_warning(self) -> None:
        """The pull request can still be opened (design 12 point 1)."""
        source = self.make_source(PLAIN)
        host = self.make_host(source=source)
        quiet = self.submit(host)
        self.assertNotIn("moved", " ".join(quiet["warnings"]))
        source.write("later.txt", b"later\n")
        source.commit()
        data = self.submit(host)
        self.assertIn("moved", " ".join(data["warnings"]))
        self.assertEqual(data["base_commit"], quiet["base_commit"])
        self.assertEqual(data["candidate"], quiet["candidate"])

    def test_repository_that_cannot_be_fetched(self) -> None:
        """The candidate is made all the same, with a warning."""
        source = self.make_source(PLAIN)
        host = self.make_host(source=source)
        shutil.move(source.path, source.root / "gone")
        data = self.submit(host)
        self.assertEqual(data["target_branch"], "main")
        self.assertIn("could not", " ".join(data["warnings"]))

    def test_recent_lockfile_entries(self) -> None:
        """Entries published within the cooldown are reported (design 8)."""
        now = datetime.now(timezone.utc)
        entry = (
            '[[package]]\nname = "{0}"\nversion = "1.0"\n'
            'source = {{ registry = "https://pypi.org/simple" }}\n'
            'sdist = {{ url = "https://files.pythonhosted.org/{0}.tar.gz", '
            'upload-time = "{1:%Y-%m-%dT%H:%M:%SZ}" }}\n'
        )
        lock = "version = 1\n\n" + "\n".join(
            entry.format(name, now - timedelta(days=days))
            for name, days in (("fresh", 1), ("older", 30))
        )
        host = self.make_host({**PLAIN, "uv.lock": lock, "package-lock.json": "{}"})
        data = self.submit(host)
        cooldown = data["cooldown"]
        self.assertEqual([e["name"] for e in cooldown["entries"]], ["fresh"])
        self.assertEqual(cooldown["no_dates"], ["package-lock.json"])
        self.assertIn("cooldown", " ".join(data["warnings"]))

    def test_failed_backup_only_warns(self) -> None:
        """A failed backup does not stop submit (design 10)."""
        host = self.make_host()
        host.files({"app.py": "VALUE = 2\n"})
        host.env.fake.on("exec", contains="pack", exit=1, stderr="tar: broken\n")
        data = self.submit(host)
        self.assertIn("backup", " ".join(data["warnings"]).lower())
        self.assertEqual([c["path"] for c in data["changes"]], ["app.py"])
        self.assert_clean(host)

    def test_changed_project_is_backed_up(self) -> None:
        """A backup of the current files exists after submit; only one is new."""
        host = self.make_host()
        host.files({"app.py": "VALUE = 2\n"})
        seeded = len(host.records("backups"))
        self.submit(host)
        self.assertEqual(len(host.records("backups")), seeded + 1)
        self.submit(host)
        self.assertEqual(len(host.records("backups")), seeded + 1)


class InputTest(SubmitCase):
    """What submit refuses before it does anything (T-25)."""

    FILES = PLAIN

    def test_invalid_input(self) -> None:
        """Exit codes 2 and 4; no job and no candidate."""
        host = self.make_host()
        jobs = len(host.records("jobs"))
        for extra in (
            ["--message", ""],
            ["--message", "  \n "],
            ["--message", "a\x1bb"],
            ["--title", ""],
            ["--title", "two\nlines"],
            ["--title", "x" * 300],
            ["--message", "x" * 70_000],
        ):
            with self.subTest(extra=extra[1][:10]):
                data = self.submit(host, *extra, code=2)
                self.assertEqual(data["changed"], "no")
        unknown = ["submit", "--project", PROJECT, "--repo", "nothing"]
        self.submit(host, code=4, argv=unknown)
        other = self.make_source({"a": "1\n"})
        register(host.env, other, "other")
        argv = ["submit", "--project", PROJECT, "--repo", "other"]
        data = self.submit(host, code=2, argv=argv)
        self.assertIn("demo", data["message"])
        argv = ["submit", "--project", "t-none", "--repo", "demo"]
        self.submit(host, code=4, argv=argv)
        self.assertFalse((host.env.state / "projects" / "t-none").exists())
        self.assertEqual(len(host.records("jobs")), jobs)
        self.assertEqual(host.candidates(), [])

    def test_project_that_was_not_seeded(self) -> None:
        """Exit code 4 with the command that seeds it."""
        host = Host()
        self.addCleanup(host.close)
        host.create()
        register(host.env, self.make_source(PLAIN))
        data = self.submit(host, code=4)
        self.assertTrue(data["next"].startswith("cabin1 seed "), data)
        self.assertEqual(data["changed"], "no")


# --- Secrets ------------------------------------------------------------------


class SecretTest(SubmitCase):
    """The secret scan (design 12 point 7)."""

    FILES = {
        **PLAIN,
        "settings.py": f"URL = '{_url(PASSWORD)}'\nDEBUG = False\n",
    }

    def test_credential_on_an_unchanged_line(self) -> None:
        """Not refused; only the number of findings is reported (T-88)."""
        host = self.make_host()
        host.files({"settings.py": f"URL = '{_url(PASSWORD)}'\nDEBUG = True\n"})
        result = host.env.run(*SUBMIT, timeout=180)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 0, data)
        self.assertEqual(data["base_findings"], 1)
        self.assertEqual(host.candidate(data["candidate"])["base_findings"], 1)
        self.assertIn("+DEBUG = True", data["diff"])
        self.assertIn("withheld", data["diff"])
        for text in (result.stdout, result.stderr, host.written()):
            self.assertNotIn(PASSWORD, text)

    def test_removing_a_credential_does_not_show_it(self) -> None:
        """A removed line with a password is withheld from the diff."""
        host = self.make_host()
        host.files({"settings.py": "URL = '${URL}'\nDEBUG = False\n"})
        data = self.submit(host)
        self.assertNotIn(PASSWORD, json.dumps(data))
        self.assertIn("+URL = '${URL}'", data["diff"])

    def test_key_in_the_base_commit_is_not_shown(self) -> None:
        """No line of a private key appears as context of a change."""
        kind = "PRIVATE" + " KEY"
        body = ["Ab3" * 20, "Cd4" * 20]
        key = "\n".join(
            [f"-----BEGIN {kind}-----", *body, f"-----END {kind}-----", "tail"]
        )
        host = self.make_host({**PLAIN, "key.pem": key + "\n"})
        host.files({"key.pem": key + " changed\n"})
        data = self.submit(host)
        self.assertIn("+tail changed", data["diff"])
        for line in body:
            self.assertNotIn(line, data["diff"])

    def test_new_credential_is_refused(self) -> None:
        """A localhost URL with a password is refused too (T-89)."""
        host = self.make_host()
        new = "-".join(["another", "secret", "word"])
        host.files({"app.py": f"{APP}DB = '{_url(new)}'\n"})
        result = host.env.run(*SUBMIT, timeout=180)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 8, data)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(
            [(s["file"], s["line"]) for s in data["secrets"]], [("app.py", 2)]
        )
        self.assertEqual(data["base_findings"], 1)
        for text in (result.stdout, result.stderr, host.written()):
            self.assertNotIn(new, text)
            self.assertNotIn(PASSWORD, text)
        self.assertEqual(host.candidates(), [])
        self.assertEqual(host.test_runs(), [])
        self.assert_clean(host)
        host.files({"app.py": f"{APP}DB = '{_url('${DB_PASSWORD}')}'\n"})
        self.submit(host)

    def test_changed_credential_and_file_name(self) -> None:
        """A touched line and the name of a new file count."""
        host = self.make_host()
        host.files({"settings.py": f"URL = '{_url(PASSWORD)}'  # db\n"})
        data = self.submit(host, code=8)
        self.assertEqual(data["secrets"][0]["file"], "settings.py")
        host.files({"settings.py": f"URL = '{_url(PASSWORD)}'\nDEBUG = False\n"})
        token = "ghp_" + "a1B2" * 9
        host.files({f"{token}.txt": "x\n"})
        result = host.env.run(*SUBMIT, timeout=180)
        self.assertEqual(result.code, 8, result.stdout)
        self.assertNotIn(token, result.stdout)

    def test_credential_in_the_texts(self) -> None:
        """Commit message, title and text of the pull request are scanned."""
        host = self.make_host()
        token = "ghp_" + "a1B2" * 9
        for extra in (
            ["--message", f"Use {token}"],
            ["--message", f"Short\n\n{_url('mine')}"],
            ["--title", token],
        ):
            with self.subTest(option=extra[0]):
                result = host.env.run(*SUBMIT, *extra, timeout=180)
                self.assertEqual(result.code, 8, result.stdout)
                self.assertNotIn(token, result.stdout + host.written())
        self.assertEqual(host.candidates(), [])


# --- The test sandbox ---------------------------------------------------------


class RunTest(SubmitCase):
    """The tests run in a fresh offline sandbox (design 12 point 6)."""

    def test_tests_pass(self) -> None:
        """They run on the candidate, offline, and the sandbox is deleted."""
        host = self.make_host()
        host.files({"new.py": "x = 1\n", ".env": "A=1\n"})
        (host.project / "README.md").unlink()
        data = self.submit(host)
        tests = data["tests"]
        self.assertEqual(tests["status"], "passed", tests)
        (run,) = tests["runs"]
        self.assertEqual(run["command"], ["python3", "-m", "unittest", "discover"])
        self.assertIn("Ran 1 test", run["stderr"])
        (seen,) = host.test_runs()
        self.assertRegex(seen["box"], r"\Acabin1-t-1\.test-[a-z0-9]{1,16}\Z")
        self.assertEqual(seen["rules"], [["deny", ["**"]]])
        self.assertEqual(
            seen["files"],
            [".gitignore", "app.py", "new.py", "tests/__init__.py"]
            + ["tests/test_app.py"],
        )
        self.assertLess(int(seen["limit"]), 3600)
        create = [a for a in host.calls("create") if seen["box"] in a]
        self.assertEqual(len(create), 1)
        self.assertNotIn("UV_", " ".join(create[0]))
        self.assert_clean(host)

    def test_tests_fail(self) -> None:
        """The candidate is made and the failure is reported."""
        host = self.make_host()
        host.files({"app.py": "VALUE = 3\n"})
        data = self.submit(host)
        self.assertEqual(data["tests"]["status"], "failed", data["tests"])
        self.assertNotEqual(data["tests"]["runs"][0]["exit_code"], 0)
        self.assertIn("failed", " ".join(data["warnings"]).lower())
        self.assertEqual(host.candidate(data["candidate"])["tests"], data["tests"])
        self.assert_clean(host)

    def test_no_tests_are_reported(self) -> None:
        """A project without tests says so; nothing is skipped silently."""
        host = self.make_host(PLAIN)
        data = self.submit(host)
        self.assertEqual(data["tests"]["status"], "not_found")
        self.assertIn("No tests", " ".join(data["warnings"]))
        self.assertEqual(host.test_runs(), [])
        self.assert_clean(host)

    def test_npm_test_script(self) -> None:
        """``npm test`` runs with the packages of an install sandbox."""
        host = self.make_host(NPM)
        data = self.submit(host)
        self.assertEqual(data["tests"]["status"], "passed", data["tests"])
        (seen,) = host.test_runs()
        self.assertEqual(seen["argv"], ["npm", "test"])
        self.assertIn("node_modules/dep/package.json", seen["files"])
        self.assert_clean(host)

    def test_dependencies_come_from_an_install_sandbox(self) -> None:
        """The test sandbox stays offline while it gets them (T-21)."""
        host = self.make_host(UV)
        data = self.submit(host)
        tests = data["tests"]
        self.assertEqual(tests["status"], "passed", tests)
        self.assertEqual(tests["dependencies"]["status"], "installed")
        self.assertEqual(tests["dependencies"]["managers"], ["uv"])
        (seen,) = host.test_runs()
        self.assertEqual(
            seen["argv"], [".venv/bin/python", "-m", "unittest", "discover"]
        )
        self.assertIn(".venv/lib/idna-3.10", seen["files"])
        self.assertEqual(seen["rules"], [["deny", ["**"]]])
        # The install sandbox is gone before the tests run.
        self.assertEqual([n for n in seen["sandboxes"] if ".install-" in n], [])
        synced = [t for t in host.tools() if ".install-" in t["box"]]
        self.assertEqual(synced[0]["allowed"], guest.PYPI)
        self.assertNotIn("main.py", synced[0]["files"])
        self.assertEqual(
            [t["allowed"] for t in host.tools() if ".test-" in t["box"]], [[]]
        )
        self.assert_clean(host)

    def test_install_failure_is_reported(self) -> None:
        """The candidate is made, the tests did not run and it says why."""
        host = self.make_host(UV)
        host.control(uv={"code": 1, "stderr": "no such package\n"})
        data = self.submit(host)
        tests = data["tests"]
        self.assertEqual(tests["status"], "install_failed", tests)
        self.assertEqual(tests["runs"], [])
        self.assertIn("uv failed", tests["dependencies"]["message"])
        self.assertIn("dependencies", " ".join(data["warnings"]).lower())
        self.assertEqual(host.test_runs(), [])
        self.assertEqual(host.candidate(data["candidate"])["tests"], tests)
        self.assert_clean(host)

    def test_missing_lockfile_is_reported(self) -> None:
        """Dependencies without a lockfile cannot be installed."""
        files = {**TESTED, "package.json": '{"scripts": {"test": "x"}}'}
        host = self.make_host(files)
        data = self.submit(host)
        self.assertEqual(data["tests"]["status"], "install_failed", data["tests"])
        self.assertIn("package-lock.json", data["tests"]["dependencies"]["message"])
        self.assertEqual(host.calls("create")[1:], [])
        self.assert_clean(host)

    def test_stop_ends_the_tests(self) -> None:
        """``cabin1 stop`` ends a submit and deletes the test sandbox."""
        host = self.make_host()
        host.control(tests={"wait": True})
        running = host.env.start(*SUBMIT)
        host.wait_for((host.boxes / "waiting").exists)
        result = host.env.run("stop", "--project", PROJECT, timeout=60)
        self.assertEqual(result.code, 0, result.stdout)
        done = running.finish(timeout=60)
        data = jsoncheck.check(done.stdout, done.code)
        self.assertEqual(done.code, 10, data)
        self.assertTrue(data["next"].startswith("cabin1 submit "), data)
        self.assertEqual(host.candidates(), [])
        host.control()
        self.assert_clean(host)


class BaseTest(SubmitCase):
    """The pull request holds nothing that ``approve`` does not show."""

    FILES = PLAIN

    def refused_base(self, host: Host) -> None:
        """Expect exit code 8 and no candidate."""
        data = self.submit(host, code=8)
        self.assertIn("is not on branch main", data["message"])
        self.assertEqual(host.candidates(), [])

    def test_a_commit_of_an_unmerged_branch(self) -> None:
        """Its earlier commits would be in the pull request into main."""
        source = self.make_source(PLAIN)
        source.git("checkout", "-q", "-b", "wip")
        source.write("unseen.txt", b"unseen\n")
        tip = source.commit()
        source.git("checkout", "-q", "main")
        self.refused_base(self.make_host(source=source, ref=tip))

    def test_a_branch_that_was_rewritten(self) -> None:
        """A removed commit would come back with the pull request."""
        source = self.make_source(PLAIN)
        source.write("secret-notes.txt", b"removed later\n")
        source.commit()
        host = self.make_host(source=source)
        source.git("reset", "-q", "--hard", "HEAD~1")
        source.write("other.txt", b"other\n")
        source.commit()
        self.refused_base(host)

    def test_an_earlier_commit_of_the_branch(self) -> None:
        """It is on the branch, so it may be used."""
        source = self.make_source(PLAIN)
        first = source.git("rev-parse", "HEAD")
        source.write("later.txt", b"later\n")
        source.commit()
        data = self.submit(self.make_host(source=source, ref=first))
        self.assertEqual(data["target_branch"], "main")


class TestSandboxTest(SubmitCase):
    """The tests run only in a sandbox that stays offline (design 6)."""

    def test_without_its_deny_rule_it_is_not_used(self) -> None:
        """Exit code 8, and no test ran."""
        host = self.make_host()
        host.control(create={"no_deny": True})
        data = self.submit(host, code=8)
        self.assertIn("deny rule", data["message"])
        self.assertEqual(host.test_runs(), [])
        self.assertEqual(host.candidates(), [])
        host.control()
        self.assert_clean(host)

    def test_exposed_while_the_tests_run(self) -> None:
        """The test sandbox is deleted and the submit refused."""
        host = self.make_host()
        host.control(tests={"wait": True})
        running = host.env.start(*SUBMIT)
        host.wait_for((host.boxes / "waiting").exists)
        (seen,) = host.test_runs()
        host.env.fake.add_rule(seen["box"], "example.com", "allow")
        with fakesbx._state(host.env.fake.data) as held:  # pylint: disable=W0212
            held["rules"] = [
                rule
                for rule in held["rules"]
                if rule.get("sandbox_id") != seen["box"] or rule["decision"] != "deny"
            ]
        host.env.clock.advance(61)
        done = running.finish(timeout=60)
        data = jsoncheck.check(done.stdout, done.code)
        self.assertEqual(done.code, 8, data)
        self.assertIn("exposed", data["message"])
        self.assertEqual(host.candidates(), [])
        host.control()
        self.assert_clean(host)

    def test_python_tests_that_are_not_found(self) -> None:
        """``npm test`` passing does not hide that no Python test ran."""
        host = self.make_host({**NPM, "tests/test_app.py": TEST_APP})
        data = self.submit(host)
        found = [run["status"] for run in data["tests"]["runs"]]
        self.assertEqual(found, ["not_found", "passed"], data["tests"])
        self.assertIn("found no tests", " ".join(data["warnings"]))


def _comparable(made: kit_env.Env) -> None:
    """Make the fingerprint comparable between two environments with real files.

    A candidate's repository records the path of the mirror in ``alternates``,
    and a backup holds the times of the files. Both differ between two
    environments; the backups are compared by their origin.
    """
    whole = made.fingerprint

    def fingerprint() -> dict[str, Any]:
        found = whole()
        found["files"] = {
            name: digest
            for name, digest in found["files"].items()
            if "/backups/" not in name and not name.endswith("/info/alternates")
        }
        folder = made.state / "projects" / PROJECT / "backups"
        found["backups"] = sorted(
            json.loads(path.read_text("utf-8"))["origin"]
            for path in folder.glob("*.json")
        )
        return found

    setattr(made, "fingerprint", fingerprint)


class InterruptionTest(SubmitCase):
    """Stop at every step and repeat (T-43)."""

    def test_every_step(self) -> None:
        """The same end result as without an interruption."""
        commands = contract.discover().commands
        self.assertIn(("submit", None), commands)
        command = commands["submit", None]
        source = self.make_source(UV)
        hosts: dict[Path, Host] = {}

        def make() -> kit_env.Env:
            host = self.make_host(source=source)
            host.files({"new.py": "x = 1\n"})
            host.control(tests={"code": 0, "out": "ok\n"})
            hosts[host.env.root] = host
            _comparable(host.env)
            return host.env

        processes.check_interruption(
            make,
            SUBMIT,
            command.steps,
            recovery_steps=command.recovery_steps,
        )
        for host in hosts.values():
            if host.env.root.exists():
                self.assertEqual(host.helpers(), [])
                self.assertEqual(host.records("tests"), [])
                self.assertEqual(os.listdir(host.env.tmp), [])


if __name__ == "__main__":
    unittest.main()
