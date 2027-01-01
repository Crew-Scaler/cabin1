"""Tests of ``cabin1 setup github-app`` (unit P5, design 13, T-90 to T-93).

No network but this host: GitHub is scripted, and the browser of the owner is a
function that reads the page cabin1 serves on ``127.0.0.1`` and follows the
redirect that GitHub would send. The app key is made when the tests run, and the
``openssl`` of cabin1 is replaced by a script that gives the passphrase which
the owner would type. All names of accounts and repositories are made up.
"""

from __future__ import annotations

import contextlib
import functools
import html.parser
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess  # nosec B404  # openssl with arguments of the tests
import tempfile
import unittest
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path
from kit import env, jsoncheck

from cabin1 import contract, github, githubapp, presence, protection, state

OPENSSL = "/usr/bin/openssl"
OWNER = "example-owner"
ORG = "example-org"
APP_ID = 777
SLUG = "cabin1-example"
PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
# Put together at run time, so that no file holds what looks like a secret.
PASSPHRASE = "-".join(("made", "up", "for", "a", "test"))
HOOK_SECRET = "-".join(("hook", "value", "of", "this", "test"))
CLIENT_SECRET = "-".join(("client", "value", "of", "this", "test"))
CODE = "-".join(("one", "time", "code", "of", "this", "test"))

_OPENSSL = """#!/bin/sh
echo "$*" >> '{calls}'
case "$1" in
dgst)
    shift
    exec {tool} dgst -passin pass:{passphrase} "$@"
    ;;
esac
exec {tool} "$@"
"""


@functools.cache
def app_key() -> str:
    """Return an unencrypted private key as GitHub sends one."""
    done = subprocess.run(  # nosec B603  # fixed program, a key for tests only
        [OPENSSL, "genrsa", "2048"], capture_output=True, check=True, timeout=60
    )
    return done.stdout.decode("ascii")


def line(text: str) -> str:
    """Return the number of a descriptor that holds one line."""
    reading, writing = os.pipe()
    os.write(writing, f"{text}\n".encode())
    os.close(writing)
    return str(reading)


class FakeGitHub:
    """What GitHub answers to the setup of an app and of branch protection."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, Any]] = []
        self.account = {"login": "Example-Owner", "type": "User"}
        self.permissions: Any = dict(PERMISSIONS)
        self.events: Any = []
        self.installed: set[str] = set()
        self.rulesets: list[dict[str, Any]] = []
        self.answers: dict[str, github.Reply] = {}  # by "METHOD path"

    def conversion(self) -> dict[str, Any]:
        """Return the app that the code of the manifest gives."""
        return {
            "id": APP_ID,
            "slug": SLUG,
            "name": SLUG,
            "owner": self.account,
            "permissions": self.permissions,
            "events": self.events,
            "pem": app_key(),
            "webhook_secret": HOOK_SECRET,
            "client_secret": CLIENT_SECRET,
        }

    @staticmethod
    def reply(status: int, data: Any) -> github.Reply:
        """Return an answer."""
        return github.Reply(status, {}, json.dumps(data).encode())

    # pylint: disable-next=too-many-return-statements  # one for each path
    def send(
        self, method: str, path: str, token: str, body: bytes | None
    ) -> github.Reply:
        """Answer one request."""
        sent = None if body is None else json.loads(body)
        self.calls.append((method, path, token, sent))
        plain = path.partition("?")[0]
        if f"{method} {plain}" in self.answers:
            return self.answers[f"{method} {plain}"]
        if method == "POST" and plain == f"/app-manifests/{CODE}/conversions":
            return self.reply(201, self.conversion())
        found = re.fullmatch(r"/repos/([^/]+/[^/]+)(/installation|/rulesets)?", plain)
        if not found:
            return self.reply(404, {"message": "Not Found"})
        name, part = found.groups()
        if part == "/installation":
            if name not in self.installed:
                return self.reply(404, {"message": "Not Found"})
            where = {"id": 5, "app_id": APP_ID, "app_slug": SLUG}
            return self.reply(200, where)
        if part == "/rulesets":
            if method == "GET":
                return self.reply(200, self.rulesets)
            return self.reply(201, {"id": 9, **(sent or {})})
        return self.reply(404, {"message": "Not Found"})

    def made(self, method: str) -> list[tuple[str, Any]]:
        """Return path and body of the requests of one method."""
        return [(path, sent) for m, path, _, sent in self.calls if m == method]


class _Form(html.parser.HTMLParser):
    """Read the form of the start page."""

    def __init__(self) -> None:
        super().__init__()
        self.action = ""
        self.method = ""
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "form":
            self.action, self.method = values["action"], values["method"]
        elif tag == "input" and "name" in values:
            self.fields[values["name"]] = values.get("value", "")


def get(url: str, host: str | None = None) -> tuple[int, str]:
    """Ask a server on this host; no proxy and no redirect."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != "127.0.0.1" or parts.port is None:
        raise AssertionError(f"not a page of this host: {url}")
    connection = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=10)
    try:
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        connection.request("GET", target, headers={"Host": host} if host else {})
        answer = connection.getresponse()
        return answer.status, answer.read().decode("utf-8", "replace")
    finally:
        connection.close()


class Browser:
    """The browser of the owner, with GitHub behind it."""

    def __init__(self) -> None:
        self.opened: list[str] = []
        self.action = ""
        self.method = ""
        self.manifest: dict[str, Any] = {}
        self.redirect = ""
        self.state = ""
        # What GitHub and the owner do with the manifest.
        self.behave: Callable[[], object] = self.accept

    def back(self, code: str = CODE, value: str | None = None) -> int:
        """Follow the redirect that GitHub sends."""
        query = {"code": code, "state": self.state if value is None else value}
        return get(f"{self.redirect}?{urllib.parse.urlencode(query)}")[0]

    def accept(self) -> None:
        """The owner creates the app."""
        self.back()

    def open(self, url: str) -> None:
        """Stand in for opening a page."""
        self.opened.append(url)
        if not url.startswith("http://127.0.0.1:"):
            return
        status, page = get(url)
        if status != 200:
            raise AssertionError(f"the start page gave {status}")
        form = _Form()
        form.feed(page)
        self.action, self.method = form.action, form.method
        self.manifest = json.loads(form.fields["manifest"])
        self.redirect = self.manifest["redirect_url"]
        query = urllib.parse.urlsplit(form.action).query
        self.state = dict(urllib.parse.parse_qsl(query))["state"]
        self.behave()


class HostCase(unittest.TestCase):
    """A state folder and a scripted GitHub."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.hub = FakeGitHub()
        self.confirmed: list[str] = []
        self.shown = io.StringIO()
        self.said = ""
        self.patch(contract, "state_root", lambda: self.state)
        self.patch(presence, "require", self.confirmed.append)
        self.patch(github, "send", self.hub.send)

    def stores(self) -> list[str]:
        """Return the confirmations that stood before an app was stored."""
        return [action for action in self.confirmed if action.startswith("store")]

    def patch(self, target: Any, name: str, value: Any) -> None:
        """Replace an attribute for one test."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)


# pylint: disable-next=too-many-instance-attributes  # the parts of one setup
class Case(HostCase):
    """An owner at a terminal who sets an app up."""

    def setUp(self) -> None:
        super().setUp()
        (self.root / "tmp").mkdir()
        self.browser = Browser()
        self.asked: list[str] = []
        self.answers = {"account": OWNER, "replace": "", "protect": "n"}
        self.tokens: list[str | None] = []
        script = self.root / "openssl"
        self.openssl_calls = self.root / "openssl-calls"
        script.write_text(
            _OPENSSL.format(
                calls=self.openssl_calls, tool=OPENSSL, passphrase=PASSPHRASE
            ),
            "utf-8",
        )
        script.chmod(0o700)
        for name in ("approval-key", "approval-key.pub"):
            (self.state / name).write_text("stand-in\n", "utf-8")
        self.patch(tempfile, "tempdir", str(self.root / "tmp"))
        self.patch(presence, "terminal", lambda: True)
        self.patch(github, "OPENSSL", str(script))
        self.patch(githubapp, "open_browser", self.browser.open)
        self.patch(githubapp, "ask", self.ask)
        self.patch(protection, "read_token", self.read_token)
        self.typed: list[str | None] = []
        self.hidden: list[str] = []
        self.patch(presence, "read_hidden", self.read_hidden)

    def ask(self, prompt: str) -> str:
        """Answer what the owner is asked."""
        self.asked.append(prompt)
        if "your GitHub account" in prompt:
            return self.answers["account"]
        if "replace" in prompt:
            return self.answers["replace"]
        if "[y/N]" in prompt:
            return self.answers["protect"]
        return ""

    def read_hidden(self, prompt: str) -> str | None:
        """Give what the owner types without it being shown."""
        self.hidden.append(prompt)
        return self.typed.pop(0) if self.typed else PASSPHRASE

    def read_token(self, prompt: str) -> str | None:
        """Give the token that the owner pastes."""
        self.asked.append(prompt)
        return self.tokens.pop(0)

    def run_setup(self, *argv: str, code: int = 0) -> dict[str, Any]:
        """Run the command in this process."""
        out = io.StringIO()
        registry = contract.Registry.of(githubapp.COMMANDS)
        with contextlib.redirect_stderr(self.shown):
            found = contract.main(
                ["setup", "github-app", *argv], registry=registry, out=out
            )
        data = jsoncheck.check(out.getvalue(), found)
        self.assertEqual(found, code, data)
        self.said = out.getvalue()
        return data

    def app_folder(self, account: str = OWNER) -> Path:
        """Return where the app of an account is kept."""
        return self.state / "github-apps" / account

    def stored(self) -> list[str]:
        """Return the files of the stored apps."""
        folder = self.state / "github-apps"
        if not folder.exists():
            return []
        return sorted(
            path.relative_to(folder).as_posix()
            for path in folder.rglob("*")
            if path.is_file() and path.suffix != ".lock" and path.name != "lock"
        )

    def approve(self, **repositories: str) -> None:
        """Register approved repositories."""
        entries = {
            name: {"url": url, "branch": None} for name, url in repositories.items()
        }
        state.write_record(contract.paths().repos, {"format": 1, "repos": entries})


class Manifest(Case):
    """T-90: what GitHub is asked for."""

    def test_the_manifest(self) -> None:
        """The permissions of the design, private, no events, no webhook."""
        self.run_setup()
        sent = self.browser.manifest
        self.assertEqual(sent["default_permissions"], PERMISSIONS)
        self.assertIs(sent["public"], False)
        self.assertEqual(sent["default_events"], [])
        self.assertIs(sent["hook_attributes"]["active"], False)
        self.assertLessEqual(len(sent["name"]), 34)
        self.assertFalse(sent.get("request_oauth_on_install", False))
        redirect = urllib.parse.urlsplit(sent["redirect_url"])
        self.assertEqual((redirect.scheme, redirect.hostname), ("http", "127.0.0.1"))
        self.assertEqual(self.browser.method.lower(), "post")
        action = urllib.parse.urlsplit(self.browser.action)
        self.assertEqual(
            (action.scheme, action.netloc, action.path),
            ("https", "github.com", "/settings/apps/new"),
        )
        self.assertGreaterEqual(len(self.browser.state), 32)

    def test_an_organization(self) -> None:
        """The form of the organization, and nobody is asked for an account."""
        self.hub.account = {"login": ORG, "type": "Organization"}
        data = self.run_setup("--org", ORG)
        action = urllib.parse.urlsplit(self.browser.action)
        self.assertEqual(action.path, f"/organizations/{ORG}/settings/apps/new")
        self.assertEqual(data["account"], ORG)
        self.assertIn("app.json", " ".join(self.stored()))
        self.assertFalse([p for p in self.asked if "your GitHub account" in p])

    def test_a_name_that_is_no_account(self) -> None:
        """--org is checked before anything happens."""
        for name in ("../x", "a/b", "a b", "-x"):
            with self.subTest(name=name):
                self.run_setup(f"--org={name}", code=2)
        self.assertEqual(self.browser.opened, [])


# pylint: disable-next=too-many-public-methods  # one for each way it is refused
class Refused(Case):
    """T-91: what GitHub or anybody else sends is checked."""

    def refused(self, *argv: str, code: int = 8) -> dict[str, Any]:
        """Require a failure that stores nothing."""
        data = self.run_setup(*argv, code=code)
        self.assertEqual(self.stored(), [])
        self.assertEqual(data["next"], "ask_owner")
        return data

    def test_a_wrong_state(self) -> None:
        """Nothing is made of its code."""
        self.browser.behave = lambda: self.browser.back(value="x" * 43)
        self.refused()
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.stores(), [])

    def test_no_state_at_all(self) -> None:
        """A redirect without it is as wrong."""
        self.browser.behave = lambda: get(f"{self.browser.redirect}?code=x")
        self.refused()
        self.assertEqual(self.hub.calls, [])

    def test_a_second_code(self) -> None:
        """With two codes neither is believed."""

        def twice() -> None:
            self.browser.back()
            self.browser.back("another-code")

        self.browser.behave = twice
        self.refused()

    def test_a_second_code_while_the_owner_confirms(self) -> None:
        """Until the app is stored a second code spoils the run."""
        self.patch(
            presence,
            "require",
            lambda action: (
                action.startswith("store") and self.browser.back("another") and None
            ),
        )
        self.refused()

    def test_the_same_redirect_twice(self) -> None:
        """A reload of the page is no second code."""

        def reload() -> None:
            self.browser.back()
            self.browser.back()

        self.browser.behave = reload
        self.run_setup()
        converted = [p for p, _ in self.hub.made("POST") if "conversions" in p]
        self.assertEqual(len(converted), 1)

    def test_another_host_name(self) -> None:
        """A page that reaches this server by another name learns nothing."""

        def probe() -> None:
            start = self.browser.opened[0]
            self.assertNotEqual(get(start, host="example.com")[0], 200)
            query = urllib.parse.urlencode({"code": "x", "state": "y"})
            get(f"{self.browser.redirect}?{query}", host="example.com")
            self.assertEqual(get(start.rsplit("/", 1)[0] + "/")[0], 404)
            self.browser.back()

        self.browser.behave = probe
        self.run_setup()

    def test_nothing_comes(self) -> None:
        """After the time of the design it ends."""
        self.assertEqual(githubapp.WAIT_S, 600)
        self.patch(githubapp, "WAIT_S", 0.3)
        self.browser.behave = lambda: None
        self.refused(code=7)

    def test_another_account(self) -> None:
        """The app has to belong to the account that was named."""
        self.hub.account = {"login": "example-other", "type": "User"}
        data = self.refused()
        self.assertIn("example-other", data["message"])
        self.assertIn("delete", " ".join(data["warnings"]).lower())
        self.assertEqual(self.stores(), [])

    def test_an_organization_that_is_a_user(self) -> None:
        """--org means an organization of that name."""
        self.hub.account = {"login": ORG, "type": "User"}
        self.refused("--org", ORG)

    def test_a_user_that_is_an_organization(self) -> None:
        """Without --org it is the account of a person."""
        self.hub.account = {"login": OWNER, "type": "Organization"}
        self.refused()

    def test_other_permissions(self) -> None:
        """More, less or other than the design: refused."""
        for permissions in (
            {**PERMISSIONS, "workflows": "write"},
            {**PERMISSIONS, "administration": "read"},
            {**PERMISSIONS, "metadata": "write"},
            {**PERMISSIONS, "contents": "read"},
            {"contents": "write", "metadata": "read"},
            None,
        ):
            with self.subTest(permissions=permissions):
                self.hub.permissions = permissions
                self.refused()
        self.assertEqual(self.stores(), [])

    def test_events(self) -> None:
        """The app has none."""
        self.hub.events = ["push"]
        self.refused()

    def test_github_refuses_the_code(self) -> None:
        """Nothing is stored and nothing is shown of the answer."""
        self.hub.answers[f"POST /app-manifests/{CODE}/conversions"] = FakeGitHub.reply(
            404, {"message": "Not Found"}
        )
        self.refused()

    def test_the_owner_does_not_confirm(self) -> None:
        """Without Touch ID nothing is stored."""

        def no(_action: str) -> None:
            raise contract.CabinError(
                contract.Exit.APPROVAL, "Not confirmed.", next="ask_owner"
            )

        self.patch(presence, "require", no)
        self.refused(code=9)

    def test_presence_comes_before_the_browser(self) -> None:
        """T-93: without it nothing is opened and nothing changes."""

        def no(_action: str) -> None:
            raise contract.CabinError(
                contract.Exit.APPROVAL, "Not confirmed.", next="ask_owner"
            )

        self.patch(presence, "require", no)
        data = self.run_setup(code=9)
        self.assertEqual((data["changed"], self.browser.opened), ("no", []))

    def test_no_approval_key(self) -> None:
        """The app needs the key that confirms it: exit code 9 at the start."""
        (self.state / "approval-key").unlink()
        data = self.run_setup(code=9)
        self.assertEqual(data["next"], "cabin1 setup approval-key --json")
        self.assertIn("cabin1 setup approval-key", data["message"])
        self.assertEqual((data["changed"], self.browser.opened), ("no", []))

    def test_without_a_terminal(self) -> None:
        """T-93: exit code 9 and nothing happens."""
        self.patch(presence, "terminal", lambda: False)
        data = self.run_setup(code=9)
        self.assertEqual(data["changed"], "no")
        self.assertEqual((self.browser.opened, self.asked), ([], []))

    def test_no_passphrase_means_github_is_not_asked(self) -> None:
        """It is asked for first, so that no unused App is left behind."""
        short = ["elevenchars"] * 2
        for typed in ([None], [PASSPHRASE, None], short * 3, ["", ""] * 3):
            with self.subTest(typed=typed):
                self.typed = list(typed)
                data = self.run_setup(code=9)
                self.assertEqual((data["changed"], self.browser.opened), ("no", []))
                self.assertEqual(self.stored(), [])

    def test_an_empty_passphrase(self) -> None:
        """A key that opens with nothing is not stored."""
        self.patch(github, "encrypt_key", self.encrypt_with_nothing)
        self.refused()

    @staticmethod
    def encrypt_with_nothing(key: bytes, passphrase: bytes) -> bytes:
        """Encrypt as openssl does with an empty passphrase."""
        del passphrase
        done = subprocess.run(  # nosec B603  # fixed program, a test key
            [OPENSSL, "pkcs8", "-topk8", "-v2", "aes-256-cbc", "-passout", "pass:"],
            input=key,
            capture_output=True,
            check=True,
            timeout=60,
        )
        return done.stdout


class Stored(Case):
    """T-92: the complete flow."""

    def everything(self) -> bytes:
        """Return all that is on disk and all that was said."""
        found = [
            path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file() and path.name != "openssl"
        ]
        return b"\n".join([*found, self.said.encode(), self.shown.getvalue().encode()])

    def test_the_app_is_stored(self) -> None:
        """The key encrypted and private, the record as publish reads it."""
        data = self.run_setup()
        self.assertEqual(data["app"], {"id": APP_ID, "slug": SLUG})
        self.assertEqual((data["account"], data["changed"]), ("Example-Owner", "yes"))
        self.assertEqual(data["permissions"], PERMISSIONS)
        folder = self.app_folder()
        record = json.loads((folder / "app.json").read_text("utf-8"))
        self.assertEqual(record, {"format": 1, "app_id": APP_ID})
        key = (folder / "key.pem").read_bytes()
        self.assertIn(b"ENCRYPTED PRIVATE KEY", key.splitlines()[0])
        self.assertEqual(stat.S_IMODE((folder / "key.pem").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(github.load_app(OWNER, []).app_id, APP_ID)
        self.assertEqual(len(self.confirmed), 2)
        self.assertEqual(len(self.stores()), 1)
        shown = self.shown.getvalue()
        for text in ("Example-Owner", "contents", "pull_requests", "metadata"):
            self.assertIn(text, shown)
        install = f"https://github.com/apps/{SLUG}/installations/new"
        self.assertEqual(self.browser.opened[-1], install)

    def test_no_secret_is_anywhere(self) -> None:
        """No unencrypted key and no other secret on disk or in output."""
        self.approve(demo=f"https://github.com/{OWNER}/demo")
        self.run_setup()
        everything = self.everything()
        body = app_key().splitlines()[1:-1]
        for secret in (body[0], body[-2], HOOK_SECRET, CLIENT_SECRET, CODE):
            self.assertNotIn(secret.encode(), everything)
        self.assertNotIn(PASSPHRASE.encode(), self.said.encode())

    def test_the_key_is_not_an_argument(self) -> None:
        """openssl gets it through a pipe."""
        self.run_setup()
        calls = self.openssl_calls.read_text("utf-8").splitlines()
        encrypting = [line for line in calls if "-topk8" in line]
        self.assertEqual(len(encrypting), 1, calls)
        self.assertIn("-in /dev/fd/", encrypting[0])
        self.assertIn("-v2 aes-256-cbc", encrypting[0])

    def test_the_passphrase_is_asked_once(self) -> None:
        """Twice to type it; the installations are checked without it."""
        self.approve(one=f"https://github.com/{OWNER}/one.git")
        locked: list[bool] = []
        sign = github.sign

        def note(key: bytes, message: bytes, given: bytes | None = None) -> bytes:
            locked.append(github.encrypted(key))
            return sign(key, message, given)

        self.patch(github, "sign", note)
        self.run_setup()
        self.assertEqual(len(self.hidden), 2, self.hidden)
        self.assertEqual(locked, [False])
        calls = self.openssl_calls.read_text("utf-8")
        self.assertNotIn(PASSPHRASE, calls)

    def test_the_passphrase_of_a_descriptor(self) -> None:
        """Nothing is asked, and the key is stored encrypted with it."""
        self.run_setup("--passphrase-fd", line(PASSPHRASE))
        self.assertEqual(self.hidden, [])
        key = (self.app_folder() / "key.pem").read_bytes()
        self.assertTrue(github.usable_key(key))

    def test_a_short_passphrase_of_a_descriptor(self) -> None:
        """Refused before GitHub is asked for an app."""
        data = self.run_setup("--passphrase-fd", line("elevenchars"), code=2)
        self.assertEqual((data["changed"], self.browser.opened), ("no", []))
        self.assertEqual(self.stored(), [])

    def test_the_audit_log(self) -> None:
        """What was done is noted, without a secret."""
        self.run_setup()
        entry = state.read_audit(None, [])[-1]
        self.assertEqual(entry["command"], "setup github-app")
        self.assertEqual(entry["detail"]["app_id"], APP_ID)

    def test_the_installations_are_reported(self) -> None:
        """For each approved repository of that account, and no other."""
        self.approve(
            here=f"https://github.com/{OWNER}/here",
            missing=f"https://github.com/{OWNER}/missing.git",
            theirs="https://github.com/example-other/theirs",
            local="/somewhere/else",
        )
        self.hub.installed = {"Example-Owner/here", f"{OWNER}/here"}
        data = self.run_setup()
        self.assertEqual(
            data["repositories"],
            [
                {"repo": "here", "installed": True},
                {"repo": "missing", "installed": False},
            ],
        )
        self.assertTrue([p for p in self.asked if "press Return" in p])

    def test_the_installation_cannot_be_asked(self) -> None:
        """The app is stored; the report says unknown."""
        self.approve(here=f"https://github.com/{OWNER}/here")

        def fail(_key: bytes, _message: bytes, _given: bytes | None) -> bytes:
            raise contract.CabinError(
                contract.Exit.APPROVAL, "No signature.", next="ask_owner"
            )

        self.patch(github, "sign", fail)
        data = self.run_setup()
        self.assertEqual(data["repositories"], [{"repo": "here", "installed": None}])
        self.assertTrue(data["warnings"])

    def test_without_approved_repositories(self) -> None:
        """Nothing is asked of GitHub and no passphrase of the owner."""
        data = self.run_setup()
        self.assertEqual(data["repositories"], [])
        self.assertEqual(len(self.hub.calls), 1)


class Replaced(Case):
    """An app that is set up already."""

    def setUp(self) -> None:
        super().setUp()
        folder = self.app_folder()
        folder.mkdir(parents=True)
        state.write_record(folder / "app.json", {"format": 1, "app_id": 1})
        (folder / "key.pem").write_text("the old key\n", "utf-8")
        self.old = (folder / "app.json").read_bytes()

    def test_it_is_kept_without_the_further_confirmation(self) -> None:
        """Nothing changes."""
        for answer in ("", "n", "yes"):
            with self.subTest(answer=answer):
                self.answers["replace"] = answer
                data = self.run_setup(code=9)
                # An app was made on GitHub; here nothing changed.
                self.assertEqual(data["changed"], "yes")
                self.assertIn("delete", " ".join(data["warnings"]).lower())
                self.assertEqual(
                    (self.app_folder() / "app.json").read_bytes(), self.old
                )
                key = (self.app_folder() / "key.pem").read_text("utf-8")
                self.assertEqual(key, "the old key\n")

    def test_it_is_replaced_with_it(self) -> None:
        """The owner types the name of the account."""
        self.answers["replace"] = "Example-Owner"
        self.run_setup()
        self.assertEqual(github.load_app(OWNER, []).app_id, APP_ID)
        self.assertEqual(len(self.confirmed), 2)
        self.assertEqual(len(self.stores()), 1)

    def test_an_interrupted_replacement_leaves_no_wrong_pair(self) -> None:
        """A new key is never beside the record of the old app."""
        self.answers["replace"] = OWNER

        def stop(*_: Any) -> None:
            raise KeyboardInterrupt

        self.patch(state, "write_record", stop)
        self.run_setup(code=1)
        self.assertFalse((self.app_folder() / "app.json").exists())


class Offered(Case):
    """Branch protection at the end; it is optional (design 13)."""

    def setUp(self) -> None:
        super().setUp()
        self.approve(here=f"https://github.com/{OWNER}/here")
        self.hub.installed = {f"{OWNER}/here"}

    def test_skipped(self) -> None:
        """T-94: saying no is no error, and no token is asked for."""
        data = self.run_setup()
        self.assertEqual(
            data["branch_protection"], [{"repo": "here", "status": "skipped"}]
        )
        self.assertEqual([m for m, *_ in self.hub.calls], ["POST", "GET"])

    def test_taken(self) -> None:
        """The same steps as with setup branch-protection."""
        self.answers["protect"] = "y"
        self.tokens = ["-".join(("made", "up", "token"))]
        data = self.run_setup()
        self.assertEqual(
            data["branch_protection"], [{"repo": "here", "status": "added"}]
        )
        self.assertEqual(self.hub.made("POST")[-1][1]["name"], "cabin1")

    def test_a_failure_does_not_fail_the_app(self) -> None:
        """The app is stored; the failure is a warning."""
        self.answers["protect"] = "y"
        self.tokens = ["-".join(("made", "up", "token"))]
        self.hub.answers[f"GET /repos/{OWNER}/here/rulesets"] = FakeGitHub.reply(
            403, {"message": "Resource not accessible"}
        )
        data = self.run_setup()
        self.assertEqual(
            data["branch_protection"], [{"repo": "here", "status": "failed"}]
        )
        self.assertIn("403", " ".join(data["warnings"]))


def refused_to_an_agent(case: unittest.TestCase, *argv: str) -> None:
    """Run a command as a process without a terminal: exit code 9, no change."""
    made = env.Env()
    case.addCleanup(made.close)
    result = made.run(*argv, "--json")
    data = jsoncheck.check(result.stdout, result.code)
    case.assertEqual((result.code, data["changed"]), (9, "no"), data)
    case.assertEqual(list(made.state.iterdir()), [])


class AsProcess(unittest.TestCase):
    """The command as an agent would run it."""

    def test_an_agent_gets_9(self) -> None:
        """T-93: without a terminal nothing is changed."""
        refused_to_an_agent(self, "setup", "github-app")


if __name__ == "__main__":
    unittest.main()
