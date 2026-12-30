"""Tests of ``repo add``, ``repo remove`` and the mirror cache (unit D2).

Design 10 "Seeding" and 13. Repositories are throwaway local ones with fixed
dates, so that two of them with the same files have the same commits.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404  # builds the repositories of the tests
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

from kit import common, env, jsoncheck

from cabin1 import contract, presence, repos, state

GIT = "/usr/bin/git"
URL = "https://example.com/owner/demo.git"
ADD = ("repo", "add", "--repo", "demo", "--url")
REMOVE = ("repo", "remove", "--repo", "demo")
DATE = "2026-01-01T00:00:00Z"
TIMEOUT_S = 60


class Source:
    """A repository in a folder of its own."""

    def __init__(self, case: unittest.TestCase, *init: str) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        case.addCleanup(shutil.rmtree, self.root)
        self.path = self.root / "source"
        self.path.mkdir()
        self.git("init", "-q", "-b", "main", *init)

    @property
    def url(self) -> str:
        """What ``repo add`` gets."""
        return str(self.path)

    def git(self, *args: str, stdin: bytes | None = None) -> str:
        """Run Git in the repository, without the owner's settings."""
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "a",
            "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_AUTHOR_DATE": DATE,
            "GIT_COMMITTER_NAME": "a",
            "GIT_COMMITTER_EMAIL": "a@example.com",
            "GIT_COMMITTER_DATE": DATE,
        }
        done = subprocess.run(  # nosec B603  # fixed program, arguments of the test
            [GIT, *args],
            cwd=self.path,
            env=environment,
            input=stdin,
            capture_output=True,
            check=True,
            timeout=TIMEOUT_S,
        )
        return done.stdout.decode("utf-8").strip()

    def write(self, name: str, content: bytes, mode: int = 0o644) -> None:
        """Write a file of the work tree."""
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def add_entry(self, mode: str, name: str, content: bytes) -> None:
        """Add an entry to the index only, such as one macOS cannot hold."""
        blob = self.git("hash-object", "-w", "--stdin", stdin=content)
        self.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}")

    def commit(self, message: str = "change", *, everything: bool = True) -> str:
        """Commit and return the commit."""
        if everything:
            self.git("add", "-A", "-f", ".")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


def register(made: env.Env, source: Source, name: str = "demo") -> None:
    """Approve a repository, as the owner does."""
    before, made.owner_present = made.owner_present, True
    result = made.run("repo", "add", "--repo", name, "--url", source.url)
    made.owner_present = before
    if result.code != 0:
        raise AssertionError(f"repo add failed: {result.stdout}{result.stderr}")


class Commands(unittest.TestCase):
    """``repo add`` and ``repo remove`` as processes."""

    def setUp(self) -> None:
        self.env = env.Env()
        self.addCleanup(self.env.close)

    def run_cabin1(self, *argv: str, code: int = 0) -> dict[str, Any]:
        """Run a command and check its JSON and exit code."""
        result = self.env.run(*argv)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data

    def registry(self) -> dict[str, Any]:
        """Return the entries of the registry."""
        path = self.env.state / "repos.json"
        if not path.exists():
            return {}
        found: dict[str, Any] = json.loads(path.read_text("utf-8"))["repos"]
        return found

    def audit(self) -> list[tuple[str, str]]:
        """Return command and changed of each audit line."""
        path = self.env.state / "audit.jsonl"
        lines = path.read_text("utf-8").splitlines() if path.exists() else []
        return [(e["command"], e["changed"]) for e in map(json.loads, lines)]

    def test_owner_only(self) -> None:
        """Without the owner nothing is added or removed (T-24)."""
        data = self.run_cabin1(*ADD, URL, code=9)
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.assertEqual(list(self.env.state.iterdir()), [])
        self.env.owner_present = True
        self.run_cabin1(*ADD, URL)
        self.env.owner_present = False
        data = self.run_cabin1(*REMOVE, code=9)
        self.assertEqual(data["changed"], "no")
        self.assertIn("demo", self.registry())

    def test_common_owner_check(self) -> None:
        """The common test for every owner-only command."""
        for command in repos.COMMANDS:
            with self.subTest(command=command.name):
                self.assertTrue(command.owner_only)
                common.check_owner_only(self.env, command)

    def test_add_and_remove(self) -> None:
        """The entry is written, shown, audited and removed again."""
        self.env.owner_present = True
        data = self.run_cabin1(*ADD, URL, "--branch", "release/1.0")
        self.assertEqual(
            (data["repo"], data["url"], data["branch"], data["changed"]),
            ("demo", URL, "release/1.0", "yes"),
        )
        entry = self.registry()["demo"]
        self.assertEqual((entry["url"], entry["branch"]), (URL, "release/1.0"))
        data = self.run_cabin1(*REMOVE)
        self.assertEqual((data["repo"], data["changed"]), ("demo", "yes"))
        self.assertEqual(self.registry(), {})
        self.assertEqual(self.audit(), [("repo add", "yes"), ("repo remove", "yes")])
        self.assertEqual(self.env.fake.calls(), [])

    def test_repeat_and_clash(self) -> None:
        """The same again changes nothing; another URL is a conflict."""
        self.env.owner_present = True
        self.run_cabin1(*ADD, URL)
        data = self.run_cabin1(*ADD, URL)
        self.assertEqual(data["changed"], "no")
        for argv in ((URL + "x",), (URL, "--branch", "other")):
            data = self.run_cabin1(*ADD, *argv, code=5)
            self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        self.assertEqual(self.registry()["demo"]["url"], URL)
        data = self.run_cabin1("repo", "remove", "--repo", "other", code=4)
        self.assertEqual(data["changed"], "no")

    def test_accepted_urls(self) -> None:
        """The forms that Git fetches safely."""
        self.env.owner_present = True
        for number, url in enumerate(
            (
                URL,
                "ssh://git@example.com/owner/demo.git",
                "git@example.com:owner/demo.git",
                "file:///srv/git/demo.git",
                "/srv/git/demo.git",
            )
        ):
            with self.subTest(url=url):
                self.run_cabin1("repo", "add", "--repo", f"r{number}", "--url", url)

    def test_refused_values(self) -> None:
        """Invalid input gives 2; a password in a URL is never repeated (T-25)."""
        self.env.owner_present = True
        secret = "hunter" + "2hunter2"  # put together for the privacy check
        for url in (
            "relative/path",
            "-oProxyCommand=x",
            "ext::sh -c x",
            "fd::3",
            "http://example.com/demo.git",
            "git://example.com/demo.git",
            f"https://user:{secret}@example.com/demo.git",
            "https://token@example.com/demo.git",
            "https://example.com/a\nb",
            "-host:path",
            "ssh://-oProxyCommand=x/demo",
            "",
        ):
            with self.subTest(url=url):
                result = self.env.run(*ADD[:-1], f"--url={url}")
                data = jsoncheck.check(result.stdout, result.code)
                self.assertEqual((result.code, data["changed"]), (2, "no"), data)
                self.assertNotIn(secret, result.stdout + result.stderr)
        for branch in ("-x", "a..b", "a b", "a~1", "a^", "a:b", "@{1}", ""):
            with self.subTest(branch=branch):
                self.run_cabin1(*ADD, URL, f"--branch={branch}", code=2)
        self.run_cabin1("repo", "add", "--repo", "../x", "--url", URL, code=2)
        self.assertEqual(self.registry(), {})

    def test_damaged_registry_is_not_guessed(self) -> None:
        """Also not from the previous copy, and it is not replaced (T-53)."""
        self.env.owner_present = True
        self.run_cabin1(*ADD, URL)
        self.run_cabin1("repo", "add", "--repo", "other", "--url", URL)
        path = self.env.state / "repos.json"
        path.write_text("{broken", "utf-8")
        for argv in ((*ADD, URL), REMOVE):
            data = self.run_cabin1(*argv, code=3)
            self.assertEqual(data["next"], "ask_owner")
            self.assertFalse(path.exists())
        self.assertEqual(len(list(self.env.state.glob("repos.json.damaged-*"))), 1)

    def test_invalid_entry_is_not_guessed(self) -> None:
        """A readable file with a wrong entry is left as it is."""
        self.env.owner_present = True
        path = self.env.state / "repos.json"
        wrong = {"format": 1, "repos": {"demo": {"url": "ext::x", "branch": None}}}
        path.write_text(json.dumps(wrong), "utf-8")
        data = self.run_cabin1("repo", "add", "--repo", "b", "--url", URL, code=3)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(json.loads(path.read_text("utf-8")), wrong)


class Host(unittest.TestCase):
    """The mirror cache, called in this process with a state folder of its own."""

    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        self.state = root / "state"
        patch = mock.patch.object(contract, "state_root", lambda: self.state)
        patch.start()
        self.addCleanup(patch.stop)
        self.source = Source(self)
        self.source.write("a.txt", b"a\n")
        self.first = self.source.commit()

    def repo(self, url: str = "", branch: str | None = None) -> repos.Repo:
        """Return the approved repository."""
        return repos.Repo("demo", url or self.source.url, branch)

    def fetch(self, ref: str | None = None, **repo: Any) -> contract.SeedInfo:
        """Fetch and resolve."""
        return repos.fetch(self.repo(**repo), ref, TIMEOUT_S)

    def refused(self, ref: str | None, code: contract.Exit, **repo: Any) -> None:
        """Check the exit code of a fetch that fails."""
        with self.assertRaises(contract.CabinError) as caught:
            self.fetch(ref, **repo)
        self.assertEqual(caught.exception.code, code, caught.exception.message)

    def test_default_branch(self) -> None:
        """Without ``--ref`` the registered branch, else that of the remote."""
        self.assertEqual(
            self.fetch(), {"repo": "demo", "ref": "main", "commit": self.first}
        )
        self.source.git("switch", "-q", "-c", "work")
        second = self.source.commit("two")
        self.assertEqual(
            (self.fetch()["ref"], self.fetch()["commit"]), ("work", second)
        )
        self.assertEqual(
            (self.fetch(branch="main")["ref"], self.fetch(branch="main")["commit"]),
            ("main", self.first),
        )

    def test_branch_tag_and_commit(self) -> None:
        """Each names a commit; an annotated tag gives the commit."""
        self.source.git("tag", "-a", "-m", "v", "v1")
        second = self.source.commit("two")
        for ref, commit in (
            ("main", second),
            ("refs/heads/main", second),
            ("v1", self.first),
            ("refs/tags/v1", self.first),
            (self.first, self.first),
        ):
            with self.subTest(ref=ref):
                self.assertEqual(
                    self.fetch(ref), {"repo": "demo", "ref": ref, "commit": commit}
                )
        self.refused("nope", contract.Exit.NOT_FOUND)
        self.refused("0" * 40, contract.Exit.NOT_FOUND)

    def test_only_what_the_repository_has_now(self) -> None:
        """A commit of a removed branch or a pull request ref is not seeded."""
        self.source.git("switch", "-q", "-c", "gone")
        self.source.write("b.txt", b"b\n")
        second = self.source.commit("two")
        self.assertEqual(self.fetch(second)["commit"], second)
        self.source.git("switch", "-q", "main")
        self.source.git("update-ref", "refs/pull/1/head", second)
        self.source.git("branch", "-q", "-D", "gone")
        self.refused(second, contract.Exit.NOT_FOUND)
        self.refused("refs/pull/1/head", contract.Exit.NOT_FOUND)

    def test_another_url_under_the_same_name(self) -> None:
        """What the mirror holds of an earlier URL cannot be seeded."""
        self.fetch()
        other = Source(self)
        other.write("z.txt", b"z\n")
        theirs = other.commit()
        self.assertEqual(self.fetch(url=other.url)["commit"], theirs)
        self.refused(self.first, contract.Exit.NOT_FOUND, url=other.url)

    def test_sha256_repository(self) -> None:
        """Both object formats."""
        other = Source(self, "--object-format=sha256")
        other.write("a.txt", b"a\n")
        commit = other.commit()
        self.assertEqual(self.fetch(url=other.url)["commit"], commit)
        self.assertEqual(len(commit), 64)

    def test_empty_and_unreachable(self) -> None:
        """Nothing to seed is 4; a repository that cannot be fetched is 10."""
        self.refused(None, contract.Exit.NOT_FOUND, url=Source(self).url)
        missing = str(self.source.root / "missing")
        self.refused(None, contract.Exit.TEMPORARY, url=missing)

    def test_tree_and_blobs(self) -> None:
        """The listing and the content come from the mirror as they are."""
        self.source.write(".gitattributes", b"a.txt export-ignore\n")
        commit = self.source.commit("two")
        self.fetch()
        listing = repos.listing("demo", commit, TIMEOUT_S)
        self.assertIn(b"\ta.txt\0", listing)
        blob = self.source.git("rev-parse", "HEAD:a.txt")
        with repos.blobs("demo") as read:
            self.assertEqual(read(blob), b"a\n")
            self.assertEqual(read(blob), b"a\n")
            with self.assertRaises(contract.CabinError):
                read("0" * 40)

    @contextmanager
    def calls(self) -> Iterator[list[tuple[list[str], dict[str, str]]]]:
        """Record the Git processes that are started."""
        found: list[tuple[list[str], dict[str, str]]] = []
        started = subprocess.Popen.__init__

        def init(process: Any, args: Any, *rest: Any, **options: Any) -> None:
            found.append((list(args), dict(options["env"])))
            started(process, args, *rest, **options)

        with mock.patch.object(subprocess.Popen, "__init__", init):
            yield found

    def test_git_is_hardened(self) -> None:
        """No hooks, monitor or filters, and no variable of the caller."""
        names = ("GITHUB_TOKEN", "GIT_DIR", "HOME")
        token = dict.fromkeys(names, "/nowhere")
        with mock.patch.dict(os.environ, token):
            with self.calls() as started:
                self.fetch()
                repos.listing("demo", self.first, TIMEOUT_S)
        self.assertTrue(started)
        for argv, environment in started:
            text = " ".join(argv)
            self.assertEqual(argv[0], GIT)
            for setting in (
                "core.hooksPath=/dev/null core.fsmonitor=false filter.lfs.smudge= "
                "filter.lfs.clean= filter.lfs.process= filter.lfs.required=false "
                "protocol.ext.allow=never"
            ).split():
                self.assertIn(setting, argv, text)
            self.assertNotIn("GITHUB_TOKEN", environment)
            self.assertNotIn("GIT_DIR", environment)
            self.assertNotEqual(environment["HOME"], "/nowhere")
            self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")

    def test_the_mirror_has_no_hooks(self) -> None:
        """Nothing in the cache can run."""
        self.fetch()
        hooks = repos.mirror("demo") / "hooks"
        self.assertEqual(list(hooks.glob("*")), [])

    def test_leftovers_of_an_interrupted_fetch(self) -> None:
        """A half made mirror and stale lock files do not stop the next fetch."""
        folder = contract.paths().mirrors
        folder.mkdir(parents=True)
        (folder / ".demo.tmp-old").mkdir()
        self.fetch()
        self.assertEqual([p.name for p in folder.iterdir()], ["demo.git"])
        (repos.mirror("demo") / "refs" / "heads" / "main.lock").write_text("", "utf-8")
        second = self.source.commit("two")
        self.assertEqual(self.fetch()["commit"], second)

    def test_presence_comes_first(self) -> None:
        """The owner sees name and URL before anything is read or written."""
        shown: list[str] = []

        def refuse(action: str) -> None:
            shown.append(action)
            raise contract.CabinError(contract.Exit.APPROVAL, "no.", next="ask_owner")

        state.write_record(contract.paths().config, {"format": 1})
        add, remove = repos.COMMANDS
        args = {"repo": "demo", "url": URL, "branch": None}
        with mock.patch.object(presence, "require", refuse):
            for command in (add, remove):
                ctx = contract.Context(command, args)
                with self.assertRaises(contract.CabinError):
                    command.handler(ctx)
                self.assertEqual(ctx.changed, contract.Changed.NO)
        self.assertIn("demo", shown[0])
        self.assertIn(URL, shown[0])
        self.assertFalse(contract.paths().repos.exists())


if __name__ == "__main__":
    unittest.main()
