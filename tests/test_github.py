"""Tests of the GitHub side of publishing (unit P4, design 13).

No network and no real app key: GitHub is scripted, over a throwaway bare
repository so that trees and commits are those of Git, and test keys are made by
``openssl`` when the tests run. All names of accounts and repositories are made
up.
"""

# One file on purpose: unit P4 owns these tests only.
# pylint: disable=too-many-lines
from __future__ import annotations

import base64
import contextlib
import http.server
import json
import os
import pty
import select
import shutil
import subprocess  # nosec B404  # openssl and git with arguments of the tests
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from unittest import mock

from kit import REPO, gitrepo

from cabin1 import contract, github, presence, state

GIT = "/usr/bin/git"
OPENSSL = "/usr/bin/openssl"
OWNER = "example-owner"
NAME = "demo"
APP_ID = 4242
BOT = "example-app[bot]"
PASSPHRASE = "-".join(("made", "up", "for", "a", "test"))
# Put together here, so that no file holds what looks like a key.
DASHES = "-" * 5
GOOD_PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
# Also put together here: what reads like an address is in no file.
AT = chr(64)


def pem(label: str, *lines: str) -> bytes:
    """Return a block in the form of a PEM file."""
    begin, end = (f"{DASHES}{word} {label}{DASHES}" for word in ("BEGIN", "END"))
    return "\n".join((begin, *lines, end, "")).encode()


def fake_key() -> bytes:
    """Return what looks like an encrypted key and is none."""
    return pem("ENCRYPTED PRIVATE KEY", "bm90IGEga2V5")


def openssl(*args: str) -> bytes:
    """Run the openssl of macOS."""
    done = subprocess.run(  # nosec B603  # fixed program, arguments of the test
        [OPENSSL, *args], capture_output=True, check=True, timeout=60
    )
    return done.stdout


def configure(owner: str = OWNER, key: bytes = b"", app_id: object = APP_ID) -> None:
    """Put an app configuration where the owner puts it."""
    folder = contract.paths().root / "github-apps" / owner.lower()
    folder.mkdir(parents=True, exist_ok=True)
    record = {"format": 1, "app_id": app_id}
    (folder / "app.json").write_text(json.dumps(record), "utf-8")
    (folder / "key.pem").write_bytes(key or fake_key())


class Killed(BaseException):
    """The process ends here, as with ``kill -9``."""


# pylint: disable-next=too-many-instance-attributes  # the parts of one GitHub
class ScriptedGitHub:
    """What GitHub answers, with its objects and branches in a bare repository."""

    def __init__(self, folder: Path, source: Path | None = None) -> None:
        self.repo = folder / "github.git"
        self.index = folder / "github.index"
        if source is not None:
            args = ("clone", "--quiet", "--mirror", "--template=", str(source))
            self.git(*args, str(self.repo), bare=False)
        self.calls: list[tuple[str, str, str, Any]] = []
        self.pulls: list[dict[str, Any]] = []
        self.authors: dict[str, tuple[str, str, bool]] = {}
        self.permissions: Any = dict(GOOD_PERMISSIONS)
        self.repositories: Any = [{"full_name": f"{OWNER}/{NAME}"}]
        self.app_id = APP_ID
        self.installed = True
        self.tokens: list[str] = []
        self.revoked: list[str] = []
        self.stop_after = ""  # the write after which the process is killed
        self.answers: dict[str, github.Reply] = {}  # instead of doing a write
        self.wrong_tree = False
        self.sign_commits = True
        self.default_branch = "main"
        # The rules that rulesets set on the default branch.
        self.rules: list[dict[str, Any]] = [{"type": "pull_request"}]
        self.rules_status = 200  # 403 for a private repository on a free plan
        self._made = 0

    # --- Git -----------------------------------------------------------------

    def git(
        self,
        *args: str,
        stdin: bytes = b"",
        bare: bool = True,
        env: Mapping[str, str] | None = None,
    ) -> bytes:
        """Run Git for the pretended GitHub."""
        where = [f"--git-dir={self.repo}"] if bare else []
        environment = gitrepo.environment(**(env or {}))
        return gitrepo.run(*where, *args, env=environment, stdin=stdin)

    def branches(self) -> dict[str, str]:
        """Return the branches and their commits."""
        said = self.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/")
        pairs = (line.split() for line in said.decode().splitlines())
        return {ref.removeprefix("refs/heads/"): sha for ref, sha in pairs}

    def commit_object(
        self, message: str, tree: str, parents: list[str], login: str, signed: bool
    ) -> str:
        """Store a commit and note who GitHub says made it."""
        self._made += 1
        date = f"@{1_700_000_000 + self._made} +0000"
        env = {f"GIT_{who}_NAME": login for who in ("AUTHOR", "COMMITTER")}
        env |= {f"GIT_{who}_EMAIL": login for who in ("AUTHOR", "COMMITTER")}
        env |= {f"GIT_{who}_DATE": date for who in ("AUTHOR", "COMMITTER")}
        words = [word for parent in parents for word in ("-p", parent)]
        args = ("commit-tree", tree, *words)
        sha = self.git(*args, stdin=message.encode(), env=env).decode().strip()
        kind = "Bot" if login.endswith("[bot]") else "User"
        self.authors[sha] = (login, kind, signed)
        return sha

    def read_commit(self, sha: str) -> tuple[str, list[str], str]:
        """Return tree, parents and message of a commit."""
        text = self.git("cat-file", "commit", sha).decode()
        head, _, message = text.partition("\n\n")
        fields = [line.split(" ", 1) for line in head.splitlines()]
        tree = next(value for key, value in fields if key == "tree")
        return tree, [v for k, v in fields if k == "parent"], message

    def make_tree(self, base: str, entries: list[dict[str, Any]]) -> str:
        """Apply entries to a tree, as GitHub does with ``base_tree``."""
        env = {"GIT_INDEX_FILE": str(self.index)}
        self.git("read-tree", base, env=env)
        lines = []
        for entry in entries:
            sha, mode = entry["sha"], entry["mode"]
            if sha is None:
                sha, mode = "0" * 40, "0"
            lines.append(f"{mode} {sha}\t{entry['path']}\0")
        given = "".join(lines).encode()
        self.git("update-index", "-z", "--index-info", stdin=given, env=env)
        return self.git("write-tree", env=env).decode().strip()

    # --- The API -------------------------------------------------------------

    def writes(self) -> list[str]:
        """Return the paths of the writes to the repository."""
        prefix = f"/repos/{OWNER}/{NAME}/"
        return [
            path.removeprefix(prefix)
            for method, path, _, _ in self.calls
            if method == "POST" and path.startswith(prefix)
        ]

    # pylint: disable-next=too-many-return-statements  # one for each path
    def send(
        self, method: str, path: str, token: str, body: bytes | None
    ) -> github.Reply:
        """Answer one request."""
        sent = None if body is None else json.loads(body)
        self.calls.append((method, path, token, sent))
        parts = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if parts.path == "/installation/token" and method == "DELETE":
            self.revoked.append(token)
            return self.reply(204)
        if parts.path.startswith("/app/installations/"):
            return self._token()
        prefix = f"/repos/{OWNER}/{NAME}/"
        if parts.path == prefix.rstrip("/") and token in self.tokens:
            return self.reply(200, default_branch=self.default_branch)
        if not parts.path.startswith(prefix):
            return self.reply(404, message="Not Found")
        rest = parts.path.removeprefix(prefix)
        if rest == "installation":
            return self._installation(token)
        if token not in self.tokens or token in self.revoked:
            return self.reply(401, message="Bad credentials")
        if method == "GET":
            return self._read(rest, query)
        return self._write(rest, sent)

    @staticmethod
    def reply(status: int, data: Any = None, **fields: Any) -> github.Reply:
        """Return an answer."""
        content = fields if data is None else data
        return github.Reply(status, {}, json.dumps(content).encode())

    def _installation(self, token: str) -> github.Reply:
        if not self.installed or token.count(".") != 2:
            return self.reply(404, message="Not Found")
        slug = BOT.removesuffix("[bot]")
        return self.reply(200, id=99, app_id=self.app_id, app_slug=slug)

    def _token(self) -> github.Reply:
        self.tokens.append("-".join(("installation", "token", str(len(self.tokens)))))
        found: dict[str, Any] = {
            "token": self.tokens[-1],
            "permissions": self.permissions,
        }
        if self.repositories is not None:
            found["repositories"] = self.repositories
        return self.reply(201, found)

    def _compare(self, basehead: str) -> github.Reply:
        """Say how the second commit stands to the first, as GitHub does."""
        base, head = basehead.split("...")
        try:
            base, head = (
                self.git("rev-parse", "--verify", f"{one}^{{commit}}").decode().strip()
                for one in (base, head)
            )
        except subprocess.CalledProcessError:
            return self.reply(404, message="Not Found")
        try:
            both = self.git("merge-base", "--all", base, head).decode().split()
        except subprocess.CalledProcessError:  # no common commit
            both = []
        status = "diverged"
        if base == head:
            status = "identical"
        elif head in both:
            status = "behind"
        elif base in both:
            status = "ahead"
        return self.reply(200, {"status": status})

    # pylint: disable-next=too-many-return-statements  # one for each path
    def _read(self, rest: str, query: dict[str, str]) -> github.Reply:
        if rest.startswith("rules/branches/"):
            if rest != f"rules/branches/{self.default_branch}":
                return self.reply(200, [])
            if self.rules_status != 200:
                return self.reply(self.rules_status, message="Upgrade the plan")
            return self.reply(200, self.rules)
        if rest.startswith("compare/"):
            return self._compare(urllib.parse.unquote(rest.removeprefix("compare/")))
        if rest.startswith("git/ref/heads/"):
            sha = self.branches().get(rest.removeprefix("git/ref/heads/"))
            if sha is None:
                return self.reply(404, message="Not Found")
            return self.reply(200, object={"type": "commit", "sha": sha})
        if rest.startswith(("commits/", "git/commits/")):
            sha = rest.rsplit("/", 1)[1]
            try:
                tree, parents, message = self.read_commit(sha)
            except subprocess.CalledProcessError:
                return self.reply(422, message="No commit found")
            if rest.startswith("git/"):
                return self.reply(200, sha=sha, tree={"sha": tree})
            login, kind, signed = self.authors.get(sha, ("someone", "User", False))
            commit = {
                "tree": {"sha": tree},
                "message": message,
                "verification": {"verified": signed},
            }
            return self.reply(
                200,
                sha=sha,
                commit=commit,
                author={"login": login, "type": kind},
                parents=[{"sha": parent} for parent in parents],
            )
        if rest == "pulls":
            branch = query["head"].removeprefix(f"{OWNER}:")
            return self.reply(
                200, [p for p in self.pulls if p["head"]["ref"] == branch]
            )
        return self.reply(404, message="Not Found")

    def _write(self, rest: str, sent: Any) -> github.Reply:
        kind = {"git/refs": "branch", "pulls": "pull"}.get(
            rest, rest.removeprefix("git/").removesuffix("s")
        )
        if kind in self.answers:
            return self.answers[kind]
        answer = getattr(self, f"_new_{kind}")(sent)
        if self.stop_after == kind:
            self.stop_after = ""
            raise Killed()
        reply: github.Reply = answer
        return reply

    def _new_blob(self, sent: Any) -> github.Reply:
        content = base64.b64decode(sent["content"], validate=True)
        sha = self.git("hash-object", "-w", "--stdin", stdin=content)
        return self.reply(201, sha=sha.decode().strip())

    def _new_tree(self, sent: Any) -> github.Reply:
        sha = self.make_tree(sent["base_tree"], sent["tree"])
        return self.reply(201, sha="f" * 40 if self.wrong_tree else sha)

    def _new_commit(self, sent: Any) -> github.Reply:
        sha = self.commit_object(
            sent["message"], sent["tree"], sent["parents"], BOT, self.sign_commits
        )
        return self.reply(201, sha=sha)

    def _new_branch(self, sent: Any) -> github.Reply:
        name = sent["ref"].removeprefix("refs/heads/")
        if name in self.branches():
            return self.reply(422, message="Reference already exists")
        self.git("update-ref", sent["ref"], sent["sha"])
        return self.reply(201, ref=sent["ref"])

    def _new_pull(self, sent: Any) -> github.Reply:
        if any(
            p["head"]["ref"] == sent["head"]
            and p["base"]["ref"] == sent["base"]
            and p["state"] == "open"
            for p in self.pulls
        ):
            return self.reply(422, message="A pull request already exists")
        self.open_pull(sent["head"], sent["base"], sent["title"], sent["body"])
        return self.reply(201, self.pulls[-1])

    def open_pull(
        self, head: str, base: str, title: str, body: str, login: str = BOT
    ) -> None:
        """Record a pull request."""
        number = len(self.pulls) + 1
        self.pulls.append(
            {
                "number": number,
                "html_url": f"https://github.com/{OWNER}/{NAME}/pull/{number}",
                "state": "open",
                "merged_at": None,
                "head": {"ref": head},
                "base": {"ref": base},
                "title": title,
                "body": body,
                "user": {"login": login},
            }
        )


# --- Tests -------------------------------------------------------------------


class StateCase(unittest.TestCase):
    """A state folder of its own and a scripted GitHub."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.patch(contract, "state_root", lambda: self.root / "state")
        self.hub = ScriptedGitHub(self.root)
        self.patch(github, "send", self.hub.send)
        self.warnings: list[str] = []

    def patch(self, target: object, name: str, value: object) -> None:
        """Replace a name for this test."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    @contextlib.contextmanager
    def fails(self, code: contract.Exit) -> Iterator[list[contract.CabinError]]:
        """Expect an error with this exit code."""
        found: list[contract.CabinError] = []
        with self.assertRaises(contract.CabinError) as caught:
            yield found
        found.append(caught.exception)
        self.assertEqual(caught.exception.code, code, caught.exception.message)


class Urls(StateCase):
    """Which repository a URL names."""

    def test_forms(self) -> None:
        """https, ssh and the form of scp are understood."""
        for url in (
            "https://github.com/example-owner/demo",
            "https://github.com/example-owner/demo.git",
            f"https://user{AT}GitHub.com/example-owner/demo.git/",
            f"ssh://git{AT}github.com/example-owner/demo.git",
            f"ssh://git{AT}github.com:22/example-owner/demo",
            f"git{AT}github.com:example-owner/demo.git",
        ):
            with self.subTest(url=url):
                self.assertEqual(github.repository(url), (OWNER, NAME))

    def test_other_places_are_refused(self) -> None:
        """Only github.com, and only owner and name."""
        for url in (
            "/srv/git/demo",
            "file:///srv/git/demo",
            "https://example.com/example-owner/demo",
            "https://github.com.example.com/example-owner/demo",
            "https://github.com/example-owner",
            "https://github.com/example-owner/demo/tree",
            "https://github.com/example-owner/..",
            "https://github.com/../demo",
            "https://github.com/example-owner/demo?x=1",
        ):
            with self.subTest(url=url), self.fails(contract.Exit.PREREQUISITE):
                github.repository(url)


class AppConfiguration(StateCase):
    """The app of an owner account, under the state folder."""

    def test_per_owner_account(self) -> None:
        """Each account has its own app; the letter case does not count."""
        configure(OWNER, fake_key(), 1)
        other = pem("ENCRYPTED PRIVATE KEY", "b3RoZXI=")
        configure("other-owner", other, 2)
        found = github.load_app("Example-Owner", self.warnings)
        self.assertEqual((found.app_id, found.key), (1, fake_key()))
        found = github.load_app("other-owner", self.warnings)
        self.assertEqual((found.app_id, found.key), (2, other))
        folder = contract.paths().root / "github-apps" / OWNER
        self.assertEqual(github.app_folder("EXAMPLE-owner"), folder)

    def test_missing(self) -> None:
        """Without either file the owner is told where it belongs."""
        with self.fails(contract.Exit.PREREQUISITE) as error:
            github.load_app(OWNER, self.warnings)
        self.assertIn(str(github.app_folder(OWNER) / "app.json"), error[0].message)
        configure()
        (github.app_folder(OWNER) / "key.pem").unlink()
        with self.fails(contract.Exit.PREREQUISITE) as error:
            github.load_app(OWNER, self.warnings)
        self.assertIn(str(github.app_folder(OWNER) / "key.pem"), error[0].message)

    def test_no_name_leaves_the_folder(self) -> None:
        """An owner name is never a path."""
        for owner in ("..", "a/b", "", "a.b"):
            with self.subTest(owner=owner), self.assertRaises(ValueError):
                github.app_folder(owner)

    def test_wrong_app_id(self) -> None:
        """The app ID is a positive whole number."""
        for value in (0, -1, "12", True, None):
            with self.subTest(value=value):
                configure(app_id=value)
                with self.fails(contract.Exit.PREREQUISITE):
                    github.load_app(OWNER, self.warnings)

    def test_unencrypted_key_is_refused(self) -> None:
        """Only an encrypted key is taken, and nothing beside it."""
        plain = pem("PRIVATE KEY", "bm90IGEga2V5")
        for key in (
            plain,
            pem("RSA PRIVATE KEY", "bm90IGEga2V5"),
            pem("RSA PRIVATE KEY", "Proc-Type: 4,ENCRYPTED", "bm90IGEga2V5"),
            fake_key() + plain,
            plain + fake_key(),
            b"text\n" + fake_key(),
            b"not a key",
            b"\xff\xfe",
            fake_key() + b"x" * 20000,
        ):
            with self.subTest(key=key[:60]):
                configure(key=key)
                with self.fails(contract.Exit.PREREQUISITE):
                    github.load_app(OWNER, self.warnings)

    def test_keys_of_openssl(self) -> None:
        """An encrypted PKCS#8 key is taken, the older form and the plain not."""
        plain = self.root / "plain.pem"
        openssl("genrsa", "-out", str(plain), "2048")
        forms = {
            "pkcs8": ("pkcs8", "-topk8", "-v2", "aes-256-cbc"),
            "older": ("rsa", "-aes256"),
        }
        for form, args in forms.items():
            out = self.root / f"{form}.pem"
            files = ("-in", str(plain), "-out", str(out))
            openssl(*args, *files, "-passout", f"pass:{PASSPHRASE}")
        configure(key=(self.root / "pkcs8.pem").read_bytes())
        found = github.load_app(OWNER, self.warnings)
        self.assertEqual(found.key, (self.root / "pkcs8.pem").read_bytes())
        for name in ("older.pem", "plain.pem"):
            with self.subTest(name=name):
                configure(key=(self.root / name).read_bytes())
                with self.fails(contract.Exit.PREREQUISITE):
                    github.load_app(OWNER, self.warnings)

    def test_empty_passphrase_is_refused(self) -> None:
        """A key that opens with nothing is as good as unencrypted (D-2)."""
        plain = self.root / "plain.pem"
        openssl("genrsa", "-out", str(plain), "2048")
        out = self.root / "empty.pem"
        args = ("pkcs8", "-topk8", "-v2", "aes-256-cbc", "-passout", "pass:")
        openssl(*args, "-in", str(plain), "-out", str(out))
        self.assertIn(b"ENCRYPTED", out.read_bytes())
        configure(key=out.read_bytes())
        with self.fails(contract.Exit.PREREQUISITE):
            github.load_app(OWNER, self.warnings)

    def test_a_damaged_app_record_is_not_taken_from_the_copy(self) -> None:
        """Like the approvals: the owner restores it (design 11)."""
        configure()
        record = contract.paths().github_apps / OWNER.lower() / "app.json"
        for app_id in (APP_ID, APP_ID + 1):
            state.write_record(record, {"format": 1, "app_id": app_id})
        record.write_text("damaged", "utf-8")
        with self.fails(contract.Exit.PREREQUISITE):
            github.load_app(OWNER, self.warnings)


_SIGNING = """
import base64, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cabin1 import contract, github
key, message, out = (Path(name) for name in sys.argv[2:5])
try:
    found = github.sign(key.read_bytes(), message.read_bytes())
except contract.CabinError as error:
    out.write_text(f"exit {int(error.code)}")
else:
    out.write_bytes(base64.b64encode(found))
"""


class Signing(StateCase):
    """RS256 with the openssl of macOS; the passphrase is typed at a terminal."""

    def setUp(self) -> None:
        super().setUp()
        plain = self.root / "plain.pem"
        self.key = self.root / "key.pem"
        self.public = self.root / "public.pem"
        openssl("genrsa", "-out", str(plain), "2048")
        openssl("rsa", "-in", str(plain), "-pubout", "-out", str(self.public))
        openssl(
            "pkcs8",
            "-topk8",
            "-v2",
            "aes-256-cbc",
            "-in",
            str(plain),
            "-out",
            str(self.key),
            "-passout",
            f"pass:{PASSPHRASE}",
        )
        plain.unlink()
        self.message = self.root / "message"
        self.message.write_bytes(b"header.payload")

    def at_terminal(self, typed: str) -> str:
        """Sign in a process with a terminal of its own and type at it."""
        out = self.root / "out"
        files = (str(self.key), str(self.message), str(out))
        argv = [sys.executable, "-B", "-c", _SIGNING, str(REPO / "lib"), *files]
        child, master = pty.fork()
        if child == 0:
            os.execv(sys.executable, argv)  # nosec B606  # this test's script
        said, sent, end = b"", False, time.monotonic() + 30
        try:
            while time.monotonic() < end:
                if not select.select([master], [], [], 0.2)[0]:
                    continue
                try:
                    said += os.read(master, 1024)
                except OSError:
                    break
                if not sent and b"pass phrase" in said.lower():
                    time.sleep(0.2)  # until echo is off
                    os.write(master, typed.encode() + b"\n")
                    sent = True
        finally:
            os.close(master)
            os.waitpid(child, 0)
        self.assertTrue(sent, said)
        self.assertNotIn(typed.encode(), said)
        return out.read_text("utf-8")

    def test_signature(self) -> None:
        """The public key accepts the signature of the typed passphrase."""
        signature = self.root / "signature"
        signature.write_bytes(base64.b64decode(self.at_terminal(PASSPHRASE)))
        said = openssl(
            "dgst",
            "-sha256",
            "-verify",
            str(self.public),
            "-signature",
            str(signature),
            str(self.message),
        )
        self.assertIn(b"Verified OK", said)

    def test_wrong_passphrase(self) -> None:
        """A wrong passphrase gives exit code 9."""
        self.assertEqual(self.at_terminal("another-one"), "exit 9")

    def test_a_passphrase_that_is_given(self) -> None:
        """No terminal is needed, and it is not in an argument."""
        self.patch(presence, "terminal", lambda: False)
        key, message = self.key.read_bytes(), self.message.read_bytes()
        real = subprocess.run
        with mock.patch.object(subprocess, "run", wraps=real) as run:
            found = github.sign(key, message, PASSPHRASE.encode())
        self.assertNotIn(PASSPHRASE, " ".join(run.call_args.args[0]))
        self.assertEqual(len(found), 256)
        with self.fails(contract.Exit.APPROVAL):
            github.sign(key, message, b"not the passphrase")

    def test_no_terminal(self) -> None:
        """Without a terminal openssl is not even started."""
        self.patch(presence, "terminal", lambda: False)
        with mock.patch.object(subprocess, "run") as run:
            with self.fails(contract.Exit.APPROVAL):
                github.sign(self.key.read_bytes(), b"x")
        run.assert_not_called()

    def test_no_passphrase_is_passed(self) -> None:
        """Nothing of the caller and no passphrase reaches openssl."""
        self.patch(presence, "terminal", lambda: True)
        done = subprocess.CompletedProcess([], 0, stdout=b"signature")
        with mock.patch.dict(os.environ, {"OPENSSL_CONF": "x", "OTHER": "y"}):
            with mock.patch.object(subprocess, "run", return_value=done) as run:
                self.assertEqual(github.sign(self.key.read_bytes(), b"x"), b"signature")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], [OPENSSL, "dgst", "-sha256", "-sign"])
        self.assertEqual(len(argv), 6)
        self.assertTrue(all(word.startswith("/dev/fd/") for word in argv[4:]))
        self.assertLessEqual(set(run.call_args.kwargs["env"]), {"PATH", "LANG"})
        self.assertIsNone(run.call_args.kwargs.get("stdin"))
        self.assertNotIn("input", run.call_args.kwargs)


class Jwt(StateCase):
    """The token of the app."""

    def test_claims(self) -> None:
        """RS256, the app as issuer, valid for no more than ten minutes."""
        signed: list[tuple[bytes, bytes]] = []

        def sign(key: bytes, message: bytes, given: bytes | None) -> bytes:
            self.assertIsNone(given)
            signed.append((key, message))
            return b"\xfb\xff signature"

        self.patch(github, "sign", sign)
        token = github.app_jwt(github.App(APP_ID, b"the key"))
        head, claims, signature = token.split(".")
        self.assertNotIn("=", token)

        def decode(part: str) -> bytes:
            return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

        self.assertEqual(json.loads(decode(head)), {"alg": "RS256", "typ": "JWT"})
        found = json.loads(decode(claims))
        now = int(contract.CLOCK.now())
        self.assertEqual(found["iss"], str(APP_ID))
        self.assertLess(found["iat"], now)
        self.assertLessEqual(found["exp"] - found["iat"], 600)
        self.assertGreater(found["exp"], now + 60)
        self.assertEqual(decode(signature), b"\xfb\xff signature")
        self.assertEqual(signed, [(b"the key", f"{head}.{claims}".encode())])


class Tokens(StateCase):
    """The installation and its token."""

    app = github.App(APP_ID, b"")
    jwt = "a.b.c"

    def where(self) -> github.Installation:
        """Look up the installation."""
        return github.installation(self.app, self.jwt, OWNER, NAME)

    def token(self) -> str:
        """Ask for a token."""
        where = github.Installation(99, BOT)
        return github.access_token(where, self.jwt, OWNER, NAME, self.warnings)

    def test_looked_up_with_the_app_token(self) -> None:
        """The installation is found for the repository; nobody configures it."""
        self.assertEqual(self.where(), github.Installation(99, BOT))
        self.assertEqual(
            self.hub.calls,
            [("GET", f"/repos/{OWNER}/{NAME}/installation", self.jwt, None)],
        )

    def test_not_installed(self) -> None:
        """Exit code 3 if the app is not on the repository."""
        self.hub.installed = False
        with self.fails(contract.Exit.PREREQUISITE):
            self.where()

    def test_another_app(self) -> None:
        """The answer has to be for the configured app."""
        self.hub.app_id = APP_ID + 1
        with self.fails(contract.Exit.PREREQUISITE):
            self.where()

    def test_one_repository_and_two_permissions(self) -> None:
        """The token is asked for this repository and what publishing needs."""
        self.assertEqual(self.token(), self.hub.tokens[0])
        method, path, token, sent = self.hub.calls[0]
        self.assertEqual((method, token), ("POST", self.jwt))
        self.assertEqual(path, "/app/installations/99/access_tokens")
        self.assertEqual(
            sent,
            {
                "repositories": [NAME],
                "permissions": {"contents": "write", "pull_requests": "write"},
            },
        )

    def refused(self) -> None:
        """Check that the token is refused, revoked and not shown."""
        with self.fails(contract.Exit.REFUSED) as error:
            self.token()
        self.assertEqual(self.hub.revoked, self.hub.tokens)
        self.assertNotIn(self.hub.tokens[0], error[0].message)

    def test_more_permissions_are_refused(self) -> None:
        """Nothing beyond contents, pull requests and reading metadata."""
        more: list[Any] = [
            {**GOOD_PERMISSIONS, "workflows": "write"},
            {**GOOD_PERMISSIONS, "administration": "read"},
            {**GOOD_PERMISSIONS, "metadata": "write"},
            {**GOOD_PERMISSIONS, "contents": "admin"},
            None,
            [],
        ]
        for permissions in more:
            with self.subTest(permissions=permissions):
                self.hub.permissions = permissions
                self.hub.tokens.clear()
                self.hub.revoked.clear()
                self.refused()

    def test_more_repositories_are_refused(self) -> None:
        """The answer has to name this repository and no other."""
        this = {"full_name": f"{OWNER}/{NAME}"}
        other = {"full_name": f"{OWNER}/other"}
        cases: list[Any] = [None, [], [other], [this, other], [{}], ["x"], {}]
        for repositories in cases:
            with self.subTest(repositories=repositories):
                self.hub.repositories = repositories
                self.hub.tokens.clear()
                self.hub.revoked.clear()
                self.refused()

    def test_token_of_an_odd_form(self) -> None:
        """A token that no header can hold is not used or shown."""
        broken = "\n".join(("two", "lines"))
        reply = ScriptedGitHub.reply(201, token=broken, permissions=GOOD_PERMISSIONS)
        self.patch(github, "send", lambda *_: reply)
        with self.fails(contract.Exit.ERROR) as error:
            self.token()
        self.assertNotIn("lines", error[0].message)

    def test_revoke(self) -> None:
        """A token is revoked; a failure to do so is only said."""
        token = self.token()
        github.revoke(token, self.warnings)
        self.assertEqual(self.hub.revoked, [token])
        self.assertEqual(self.warnings, [])
        self.patch(github, "send", lambda *_: github.Reply(500, {}, b""))
        github.revoke(token, self.warnings)
        self.assertEqual(len(self.warnings), 1)


class Failures(StateCase):
    """What the answers of GitHub become."""

    def answer(
        self,
        status: int,
        body: bytes = b"{}",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Let GitHub answer everything like this."""
        named = dict(headers or {})
        self.patch(github, "send", lambda *_: github.Reply(status, named, body))

    def ask(self) -> object:
        """Make any call."""
        return github.Repository(OWNER, NAME, "t").branch("cabin1/t-1/abc")

    def test_codes(self) -> None:
        """Wrong key 3, limits and server errors 10, other refusals 8."""
        cases: list[tuple[int, dict[str, str], contract.Exit]] = [
            (401, {}, contract.Exit.PREREQUISITE),
            (403, {}, contract.Exit.REFUSED),
            (422, {}, contract.Exit.REFUSED),
            (301, {}, contract.Exit.REFUSED),
            (429, {}, contract.Exit.TEMPORARY),
            (403, {"x-ratelimit-remaining": "0"}, contract.Exit.TEMPORARY),
            (403, {"retry-after": "30"}, contract.Exit.TEMPORARY),
            (500, {}, contract.Exit.TEMPORARY),
            (503, {}, contract.Exit.TEMPORARY),
        ]
        for status, headers, code in cases:
            with self.subTest(status=status, headers=headers):
                self.answer(status, headers=headers)
                with self.fails(code) as error:
                    self.ask()
                self.assertEqual(error[0].retryable, code is contract.Exit.TEMPORARY)
        self.answer(403, headers={"retry-after": "30"})
        with self.fails(contract.Exit.TEMPORARY) as error:
            self.ask()
        self.assertEqual(error[0].retry_after_s, 30)

    def test_what_github_said(self) -> None:
        """Its message is passed on, but never a credential."""
        self.answer(422, json.dumps({"message": "refusing the workflow"}).encode())
        with self.fails(contract.Exit.REFUSED) as error:
            self.ask()
        self.assertIn("refusing the workflow", error[0].message)
        token = "gh" + "s_" + "a1" * 18
        self.answer(422, json.dumps({"message": f"no: {token}"}).encode())
        with self.fails(contract.Exit.REFUSED) as error:
            self.ask()
        self.assertNotIn(token, error[0].message + str(error[0].data))

    def test_unexpected_answer(self) -> None:
        """An answer of another form is an error, never a guess."""
        for body in (b"", b"[]", b"{}", b"not json", b'{"object": {"sha": 1}}'):
            with self.subTest(body=body):
                self.answer(200, body)
                with self.fails(contract.Exit.ERROR):
                    self.ask()


_CHOOSING = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cabin1 import contract, github
key, out = (Path(name) for name in sys.argv[2:4])
try:
    found = github.encrypt_key(key.read_bytes(), github.choose_passphrase())
except contract.CabinError as error:
    out.write_text(f"exit {int(error.code)}")
else:
    out.write_bytes(found)
"""


class Encrypting(StateCase):
    """A new app key gets its passphrase at the terminal (design 13)."""

    def setUp(self) -> None:
        super().setUp()
        self.plain = self.root / "plain.pem"
        openssl("genrsa", "-out", str(self.plain), "2048")

    def at_terminal(self, *typed: str) -> bytes:
        """Encrypt in a process with a terminal and type at each question."""
        out = self.root / "out"
        files = (str(self.plain), str(out))
        argv = [sys.executable, "-B", "-c", _CHOOSING, str(REPO / "lib"), *files]
        child, master = pty.fork()
        if child == 0:
            os.execv(sys.executable, argv)  # nosec B606  # this test's script
        said, sent, end = b"", 0, time.monotonic() + 30
        try:
            while time.monotonic() < end:
                if not select.select([master], [], [], 0.2)[0]:
                    continue
                try:
                    said += os.read(master, 1024)
                except OSError:
                    break
                asked = said.count(b"passphrase: ") + said.count(b"same again: ")
                if sent < len(typed) and asked > sent:
                    time.sleep(0.2)  # until echo is off
                    os.write(master, typed[sent].encode() + b"\n")
                    sent += 1
        finally:
            os.close(master)
            os.waitpid(child, 0)
        self.assertEqual(sent, len(typed), said)
        for one in typed:
            if len(one) > 3:
                self.assertNotIn(one.encode(), said)
        return out.read_bytes()

    def assert_usable(self, key: bytes) -> None:
        """Encrypted, and the typed passphrase opens it."""
        self.assertIn(b"ENCRYPTED PRIVATE KEY", key.splitlines()[0])
        self.assertTrue(github.usable_key(key))
        path = self.root / "made.pem"
        path.write_bytes(key)
        args = ("-passin", f"pass:{PASSPHRASE}", "-pubout")
        self.assertEqual(
            openssl("rsa", "-in", str(path), *args),
            openssl("rsa", "-in", str(self.plain), "-pubout"),
        )

    def test_the_passphrase_is_typed_twice(self) -> None:
        """It is hidden, and openssl gets it through a pipe."""
        self.assert_usable(self.at_terminal(PASSPHRASE, PASSPHRASE))

    def test_two_that_differ_are_asked_again(self) -> None:
        """The key is not lost by a typing mistake."""
        key = self.at_terminal(PASSPHRASE, "another-one", PASSPHRASE, PASSPHRASE)
        self.assert_usable(key)

    def test_a_short_one_is_asked_again(self) -> None:
        """openssl no longer asks, so cabin1 refuses what it would."""
        short = "elevenchars"
        self.assert_usable(self.at_terminal(short, short, PASSPHRASE, PASSPHRASE))

    def test_no_terminal(self) -> None:
        """Without a terminal nothing is asked."""
        self.patch(presence, "terminal", lambda: False)
        with mock.patch.object(presence, "read_hidden") as asked:
            with self.fails(contract.Exit.APPROVAL):
                github.choose_passphrase()
        asked.assert_not_called()


class Waiting(StateCase):
    """The owner takes as long as needed to type a passphrase."""

    def test_publish_sets_no_time_limit(self) -> None:
        """openssl waits for the passphrase."""
        self.patch(presence, "terminal", lambda: True)
        done = subprocess.CompletedProcess([], 0, b"signature", b"")
        with mock.patch.object(subprocess, "run", return_value=done) as run:
            github.sign(fake_key(), b"header.payload")
        self.assertIsNone(run.call_args.kwargs.get("timeout"))


class Conversion(StateCase):
    """The code of an app manifest is turned into the app, without a token."""

    def test_the_app_is_returned(self) -> None:
        """One request, with no token."""
        reply = github.Reply(201, {}, json.dumps({"id": 1, "pem": "x"}).encode())
        with mock.patch.object(github, "send", return_value=reply) as sent:
            self.assertEqual(github.convert_manifest("abc.123")["id"], 1)
        sent.assert_called_once_with(
            "POST", "/app-manifests/abc.123/conversions", "", None
        )

    def test_a_code_that_is_none(self) -> None:
        """It never becomes part of a path."""
        with mock.patch.object(github, "send") as sent:
            for code in ("", "..", "a/b", "a?b", "a b", "a" * 201):
                with self.subTest(code=code):
                    with self.fails(contract.Exit.REFUSED):
                        github.convert_manifest(code)
        sent.assert_not_called()


class _Handler(http.server.BaseHTTPRequestHandler):
    """A pretended API on this host."""

    seen: list[tuple[str, str, dict[str, str]]] = []

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        """Answer by path."""
        headers = {key.lower(): value for key, value in self.headers.items()}
        self.seen.append((self.command, self.path, headers))
        status = {"/moved": 302, "/missing": 404}.get(self.path, 200)
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/elsewhere")
        self.send_header("Retry-After", "5")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *args: object) -> None:  # pylint: disable=arguments-differ
        """Stay quiet."""


class Transport(unittest.TestCase):
    """``send`` against a server on this host."""

    def setUp(self) -> None:
        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        _Handler.seen.clear()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        for patcher in (
            mock.patch.object(github, "API", url),
            mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_request_and_reply(self) -> None:
        """The token is sent as GitHub wants it, with the API version."""
        reply = github.send("GET", "/x", "the-token", None)
        self.assertEqual((reply.status, reply.body), (200, b'{"ok": true}'))
        self.assertEqual(reply.headers["retry-after"], "5")
        headers = _Handler.seen[0][2]
        self.assertEqual(headers["authorization"], "Bearer the-token")
        self.assertEqual(headers["accept"], "application/vnd.github+json")
        self.assertEqual(headers["user-agent"], "cabin1")
        self.assertIn("x-github-api-version", headers)
        self.assertEqual(github.send("GET", "/missing", "t", None).status, 404)

    def test_no_token(self) -> None:
        """Without one, no authorization is sent."""
        github.send("GET", "/x", "", None)
        self.assertNotIn("authorization", _Handler.seen[0][2])

    def test_no_redirect(self) -> None:
        """The token never goes anywhere that GitHub points to."""
        self.assertEqual(github.send("GET", "/moved", "t", None).status, 302)
        self.assertEqual([path for _, path, _ in _Handler.seen], ["/moved"])

    def test_no_network(self) -> None:
        """No answer is exit code 10."""
        with mock.patch.object(github, "API", "http://127.0.0.1:1"):
            with self.assertRaises(contract.CabinError) as caught:
                github.send("GET", "/x", "t", None)
        self.assertEqual(caught.exception.code, contract.Exit.TEMPORARY)
        self.assertTrue(caught.exception.retryable)


if __name__ == "__main__":
    unittest.main()
