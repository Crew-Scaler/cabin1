"""``setup github-app`` and the publishing warnings (unit P5, design 13).

    cabin1 setup github-app [--org NAME] --json

It makes a GitHub App of the owner with GitHub's manifest flow. A page on
``127.0.0.1`` posts the manifest to GitHub, and GitHub sends the browser back
there with one code, which gives the app. Before anything is stored, the account,
the permissions and the events of the app are checked and shown, and the owner
confirms with Touch ID. The private key is stored only encrypted, as
``github.load_app`` reads it; the webhook secret and the client secret are not
kept.

``publishing_findings`` is what ``setup`` and ``doctor`` say about publishing. It
only looks at files: it uses no key and no passphrase and starts no program.
"""

from __future__ import annotations

import contextlib
import dataclasses
import html
import http.server
import json
import os
import re
import secrets
import subprocess  # nosec B404  # opens a page in the browser
import sys
import threading
import urllib.parse
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from cabin1 import contract, github, presence, protection, repos, state

# How long the redirect of GitHub is waited for.
WAIT_S = 600
GITHUB = "https://github.com"
_OPEN = "/usr/bin/open"
# All that the app may do, and all that it has to be able to do (design 13).
PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
# The manifest wants an address for a webhook; the webhook is not active.
_NO_HOOK = "https://example.com/cabin1-has-no-webhook"
_ACCOUNT = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
_SLUG = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
# GitHub allows 34 characters for the name of an app.
_NAME_MOST = 29
# The command of each publishing step that can be missing.
STEP_COMMANDS = {
    "approval-key-missing": "cabin1 setup approval-key",
    "github-app-missing": "cabin1 setup github-app",
    "github-app-key": "cabin1 setup github-app",
}
_KEY_READ = 8193


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def open_browser(url: str) -> None:
    """Open a page in the browser of the owner, and say its address."""
    _say(f"cabin1: opening {url}")
    try:
        subprocess.run(  # nosec B603  # fixed program; an address of this module
            [_OPEN, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        _say("cabin1: no browser was started; open the address yourself.")


def ask(prompt: str) -> str:
    """Ask the owner for a line at the terminal; no answer is an empty one."""
    print(prompt, end="", file=sys.stderr, flush=True)
    try:
        return sys.stdin.readline().strip()
    except KeyboardInterrupt:
        return ""


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


def _not_done(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.APPROVAL, message, next=contract.ASK_OWNER)


# --- What publishing still needs ---------------------------------------------


def _approval_key_there() -> bool:
    key = presence.key_file()
    return key.is_file() and key.with_name(f"{key.name}.pub").is_file()


def _approved(warnings: list[str]) -> list[tuple[str, str, str]]:
    """Return name, owner and repository of each approved one on github.com."""
    found = []
    for repo in repos.approved(warnings):
        # Another host: cabin1 does not publish there.
        with contextlib.suppress(contract.CabinError):
            found.append((repo.name, *github.repository(repo.url)))
    return found


def _app_state(folder: Path, warnings: list[str]) -> str:
    """Return ``missing``, ``key`` for a key that is not safe, or ``ready``."""
    key = folder / "key.pem"
    record = state.read_record(folder / "app.json", warnings)
    app_id = None if record is None else record.get("app_id")
    if not isinstance(app_id, int) or isinstance(app_id, bool) or app_id < 1:
        return "missing"
    if not key.is_file():
        return "missing"
    with open(key, "rb") as handle:
        content = handle.read(_KEY_READ)
    if key.stat().st_mode & 0o077 or not github.encrypted(content):
        return "key"
    return "ready"


def _app_findings(warnings: list[str]) -> list[tuple[str, str]]:
    """Return check and message for what the apps still need."""
    accounts = {owner.lower(): owner for _, owner, _ in _approved(warnings)}
    folder = contract.paths().github_apps
    known = [p.name for p in folder.iterdir() if p.is_dir()] if folder.is_dir() else []
    found = []
    states = []
    for lower in sorted({*accounts, *known}):
        account = accounts.get(lower, lower)
        condition = _app_state(folder / lower, warnings)
        states.append(condition)
        if condition == "missing" and lower in accounts:
            found.append(
                (
                    "github-app-missing",
                    f"Publishing needs the GitHub App of account {account}: the "
                    "owner runs `cabin1 setup github-app` (with `--org "
                    f"{account}` for an organization).",
                )
            )
        elif condition == "key":
            found.append(
                (
                    "github-app-key",
                    f"The app key {folder / lower / 'key.pem'} is not encrypted or "
                    "can be read by others; the owner sets the app up again with "
                    "`cabin1 setup github-app`.",
                )
            )
    if not accounts and all(condition == "missing" for condition in states):
        found.append(
            (
                "github-app-missing",
                "Publishing needs a GitHub App: the owner runs "
                "`cabin1 setup github-app`.",
            )
        )
    return found


def publishing_findings(warnings: list[str]) -> list[contract.Finding]:
    """Return what is missing or unsafe for publishing, only as warnings."""
    found = []
    try:
        if not _approval_key_there():
            found.append(
                (
                    "approval-key-missing",
                    "Publishing needs an approval key: the owner runs "
                    "`cabin1 setup approval-key`.",
                )
            )
        found += _app_findings(warnings)
    except (contract.CabinError, OSError) as error:
        why = error.message if isinstance(error, contract.CabinError) else str(error)
        found.append(
            ("publishing-unchecked", f"The publishing setup cannot be checked: {why}")
        )
    return [
        contract.Finding(check, contract.Effect.WARNING, message)
        for check, message in found
    ]


# --- The page on this host ---------------------------------------------------


# pylint: disable-next=too-many-instance-attributes  # one run of the flow
class _Flow:
    """What the pages of one run know, and what came back."""

    def __init__(self) -> None:
        self.state = secrets.token_urlsafe(32)
        self.page = f"/{secrets.token_urlsafe(16)}"
        self.host = ""
        self.html = b""
        self.code = ""
        self.problem = ""
        self.came = threading.Event()
        self._lock = threading.Lock()

    def received(self, query: str) -> bool:
        """Take the code of a redirect; a wrong one spoils the run."""
        values = urllib.parse.parse_qs(query)
        given, codes = values.get("state", []), values.get("code", [])
        with self._lock:
            if len(given) != 1 or not secrets.compare_digest(
                given[0].encode(), self.state.encode()
            ):
                self.problem = "a redirect with a wrong state came"
            elif len(codes) != 1:
                self.problem = "a redirect without one code came"
            elif self.code and codes[0] != self.code:
                self.problem = "a second code came"
            else:
                self.code = codes[0]
            self.came.set()
            return not self.problem

    def check(self) -> None:
        """Raise if anything came that should not have."""
        if self.problem:
            raise _refused(f"Nothing was stored: {self.problem}.")

    def wait(self) -> str:
        """Return the code of the redirect."""
        deadline = contract.Deadline.after(WAIT_S)
        try:
            while not self.came.wait(0.05):
                if deadline.expired():
                    raise contract.CabinError(
                        contract.Exit.TIMEOUT,
                        "GitHub did not send the browser back in time; nothing was "
                        "stored.",
                        next=contract.ASK_OWNER,
                    )
        except KeyboardInterrupt as error:
            raise _not_done("The setup was stopped; nothing was stored.") from error
        self.check()
        return self.code


def _handler(flow: _Flow) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        """The start page and the redirect of GitHub."""

        timeout = 10

        def do_GET(self) -> None:  # pylint: disable=invalid-name
            """Answer only under the address of this host."""
            parts = urllib.parse.urlsplit(self.path)
            if self.headers.get("Host") != flow.host:
                self._answer(400, b"Not this server.")
            elif parts.path == flow.page:
                self._answer(200, flow.html)
            elif parts.path != "/redirect":
                self._answer(404, b"Not found.")
            elif flow.received(parts.query):
                self._answer(200, b"cabin1 has the answer. Return to the terminal.")
            else:
                self._answer(400, b"cabin1 refuses this. Return to the terminal.")

        def _answer(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:  # pylint: disable=W0221
            """Say nothing: the request line holds the code."""

    return Handler


def _app_name(account: str) -> str:
    """Return a name for the app that is likely free; the owner can change it."""
    return f"cabin1-{account}"[:_NAME_MOST].rstrip("-") + f"-{secrets.token_hex(2)}"


def manifest(account: str, redirect: str) -> dict[str, Any]:
    """Return the app manifest: private, three permissions and nothing else."""
    return {
        "name": _app_name(account),
        "url": f"{GITHUB}/{account}",
        "redirect_url": redirect,
        "public": False,
        "default_permissions": dict(PERMISSIONS),
        "default_events": [],
        "hook_attributes": {"url": _NO_HOOK, "active": False},
    }


def _start_page(action: str, sent: Mapping[str, Any]) -> bytes:
    value = html.escape(json.dumps(sent), quote=True)
    return (
        '<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
        "<title>cabin1: create a GitHub App</title></head><body>"
        f'<form action="{html.escape(action, quote=True)}" method="post">'
        f'<input type="hidden" name="manifest" value="{value}">'
        '<button type="submit">Create the GitHub App on GitHub</button>'
        "</form><script>document.forms[0].submit()</script></body></html>\n"
    ).encode()


@contextlib.contextmanager
def _receiver(account: str, organization: bool) -> Iterator[tuple[str, _Flow]]:
    """Serve the start page on 127.0.0.1; yield its address and the flow."""
    flow = _Flow()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(flow))
    try:
        flow.host = f"127.0.0.1:{server.server_address[1]}"
        base = f"http://{flow.host}"
        where = f"organizations/{account}/" if organization else ""
        flow.html = _start_page(
            f"{GITHUB}/{where}settings/apps/new?state={flow.state}",
            manifest(account, f"{base}/redirect"),
        )
        thread = threading.Thread(
            target=server.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()
        try:
            yield base + flow.page, flow
        finally:
            server.shutdown()
    finally:
        server.server_close()


# --- The app that GitHub made ------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Made:
    """The app, without the secrets that cabin1 does not keep."""

    ident: int
    slug: str
    account: str
    kind: str
    key: bytes = dataclasses.field(repr=False)  # not encrypted


def _checked(found: Mapping[str, Any], account: str, organization: bool) -> _Made:
    """Return the app if it is exactly the one that was asked for."""
    owner = found.get("owner")
    login = owner.get("login") if isinstance(owner, dict) else None
    kind = owner.get("type") if isinstance(owner, dict) else None
    wanted = "Organization" if organization else "User"
    ident, slug, key = (found.get(name) for name in ("id", "slug", "pem"))
    if not (isinstance(login, str) and re.fullmatch(_ACCOUNT, login)):
        raise _refused("GitHub did not say whose app it is; nothing was stored.")
    if login.lower() != account.lower() or kind != wanted:
        other = "an organization" if kind == "Organization" else "a user"
        raise _refused(
            f"The app belongs to {login}, {other}, and not to the {wanted.lower()} "
            f"{account}; nothing was stored."
        )
    if found.get("permissions") != PERMISSIONS or found.get("events") != []:
        raise _refused(
            "The app does not have exactly the permissions contents and pull "
            "requests write and metadata read, without events; nothing was stored."
        )
    if not (
        isinstance(ident, int)
        and not isinstance(ident, bool)
        and ident > 0
        and isinstance(slug, str)
        and re.fullmatch(_SLUG, slug)
        and isinstance(key, str)
        and key.isascii()
    ):
        raise _refused("GitHub's answer about the app cannot be read.")
    return _Made(ident, slug, login, wanted, key.encode("ascii"))


def _shown(made: _Made) -> None:
    rights = ", ".join(f"{name}: {level}" for name, level in PERMISSIONS.items())
    _say(
        f"cabin1: GitHub made the app {made.slug}\n"
        f"  account: {made.account} ({made.kind})\n"
        f"  permissions: {rights}\n"
        "  events: none; webhook: not active"
    )


def _confirm_replacement(folder: Path, account: str) -> None:
    """An app that is set up is replaced only on a further confirmation."""
    if not any((folder / name).exists() for name in ("app.json", "key.pem")):
        return
    answer = ask(
        f"cabin1: account {account} has a GitHub App set up already. To replace "
        "it, type the name of the account: "
    )
    if answer.lower() != account.lower():
        raise _not_done(f"The app set up for account {account} was not replaced.")


def _write_private(path: Path, data: bytes) -> None:
    """Replace a file in one step; only the owner can read it."""
    draft = path.with_name(f".{path.name}.{contract.new_id()}")
    handle = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)


def _store(folder: Path, ident: int, key: bytes) -> None:
    """Write ``key.pem`` and ``app.json``; never an old record beside a new key."""
    for one in (folder.parent.parent, folder.parent, folder):
        one.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    record = folder / "app.json"
    state.delete_record(record)
    _write_private(folder / "key.pem", key)
    state.write_record(record, {"format": contract.FORMAT, "app_id": ident})


def _keep(ctx: contract.Context, made: _Made, flow: _Flow, passphrase: bytes) -> None:
    """Confirm, encrypt and store the app."""
    folder = github.app_folder(made.account)
    _shown(made)
    flow.check()
    _confirm_replacement(folder, made.account)
    presence.require(f"store the GitHub App {made.slug} of account {made.account}")
    key = github.encrypt_key(made.key, passphrase)
    if not github.usable_key(key):
        raise _refused("The app key is not encrypted with a passphrase.")
    flow.check()
    code = contract.Exit.ERROR
    try:
        _store(folder, made.ident, key)
        code = contract.Exit.OK
    finally:
        detail = {"account": made.account, "app_id": made.ident}
        state.audit(ctx.command.label, None, code, contract.Changed.YES, detail)


def _create(
    ctx: contract.Context, account: str, organization: bool, passphrase: bytes
) -> _Made:
    """Run the manifest flow; return the app that was stored."""
    with _receiver(account, organization) as (start, flow):
        ctx.changing()  # from here GitHub may have an app
        open_browser(start)
        try:
            found = github.convert_manifest(flow.wait())
        except BaseException:
            ctx.warn(
                "If GitHub made an app, it is not used; delete it in the developer "
                f"settings of {account} on GitHub."
            )
            raise
        ctx.did_change()
        try:
            made = _checked(found, account, organization)
            _keep(ctx, made, flow, passphrase)
            return made
        except BaseException:
            slug = found.get("slug")
            name = slug if isinstance(slug, str) and re.fullmatch(_SLUG, slug) else ""
            ctx.warn(
                f"The app {name} that GitHub made is not used; delete it in the "
                "developer settings of its account on GitHub."
            )
            raise


# --- After it is stored ------------------------------------------------------


def _installations(ctx: contract.Context, made: _Made) -> list[dict[str, Any]]:
    """Say for each approved repository of the account whether the app is there.

    ``installed`` is None where GitHub could not be asked.
    """
    try:
        approved = [
            one
            for one in _approved(ctx.warnings)
            if one[1].lower() == made.account.lower()
        ]
    except contract.CabinError as error:
        ctx.warn(error.message)
        return []
    if not approved:
        return []
    ask(
        "cabin1: install the app on GitHub for the repositories you choose, then "
        "press Return: "
    )
    # The key is still in memory, so the passphrase is not asked for again.
    app = github.App(made.ident, made.key)
    try:
        jwt = github.app_jwt(app)
    except contract.CabinError as error:
        ctx.warn(f"The installations could not be checked: {error.message}")
        return [{"repo": name, "installed": None} for name, _, _ in approved]
    found: list[dict[str, Any]] = []
    for name, owner, repository in approved:
        installed: bool | None = True
        try:
            github.installation(app, jwt, owner, repository)
        except contract.CabinError as error:
            missing = error.code is contract.Exit.PREREQUISITE
            installed = False if missing else None
            ctx.warn(error.message)
        found.append({"repo": name, "installed": installed})
    return found


def _offer(
    ctx: contract.Context, repositories: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Offer branch protection where the app is installed; it may be skipped."""
    done = []
    for name in [one["repo"] for one in repositories if one["installed"]]:
        status = "skipped"
        answer = ask(
            f"cabin1: add branch protection to repository {name} now? It is "
            "optional. [y/N] "
        )
        if answer.lower() in ("y", "yes"):
            try:
                status = protection.protect(ctx, name)["status"]
            except contract.CabinError as error:
                ctx.warn(error.message)
                status = "failed"
        done.append({"repo": name, "status": status})
    return done


def _setup(ctx: contract.Context) -> dict[str, Any]:
    """Run ``setup github-app``."""
    if not presence.terminal():
        raise _not_done("This has to be typed by the owner at a terminal.")
    if not _approval_key_there():
        raise contract.CabinError(
            contract.Exit.APPROVAL,
            "Setting up the app needs the approval key; the owner runs "
            "`cabin1 setup approval-key` first.",
            next="cabin1 setup approval-key --json",
        )
    descriptor = ctx.args["passphrase_fd"]
    given = None if descriptor is None else github.read_passphrase(descriptor)
    problem = None if given is None else github.passphrase_problem(given)
    if problem:
        raise contract.CabinError(
            contract.Exit.INVALID,
            f"The passphrase cannot be used: {problem}.",
            next=contract.ASK_OWNER,
        )
    organization = ctx.args["org"] is not None
    account = ctx.args["org"] or ask("cabin1: the name of your GitHub account: ")
    if not re.fullmatch(_ACCOUNT, account):
        raise contract.CabinError(
            contract.Exit.INVALID,
            "That is not the name of a GitHub account.",
            next=contract.ASK_OWNER,
        )
    presence.require(f"create a GitHub App for account {account}")
    # Before GitHub makes the app: nothing is left behind if none is set.
    passphrase = github.choose_passphrase() if given is None else given
    ctx.step("app")
    made = _create(ctx, account, organization, passphrase)
    open_browser(f"{GITHUB}/apps/{made.slug}/installations/new")
    repositories = _installations(ctx, made)
    return {
        "account": made.account,
        "app": {"id": made.ident, "slug": made.slug},
        "permissions": dict(PERMISSIONS),
        "repositories": repositories,
        "branch_protection": _offer(ctx, repositories),
        "branch_protection_command": "cabin1 setup branch-protection --repo NAME",
    }


def _check(args: Mapping[str, Any]) -> str | None:
    if args["org"] is not None and not re.fullmatch(_ACCOUNT, args["org"]):
        return "Invalid input: --org is not the name of an organization."
    return None


COMMANDS = (
    contract.Command(
        name="setup github-app",
        handler=_setup,
        lock=contract.Lock.NONE,
        steps=("app",),
        options=(contract.Option("--org"), github.PASSPHRASE_FD),
        example=(),
        owner_only=True,
        needs_sbx=False,
        check=_check,
    ),
)
