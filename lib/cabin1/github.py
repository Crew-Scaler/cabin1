"""The GitHub API as the publishing app uses it (unit P4, design 13, D-2, D-10).

Each repository owner account has its own GitHub App, configured in the state
folder by two files in ``github-apps/OWNER`` (OWNER in lower case):

``app.json``  ``{"format": 1, "app_id": 123456}``
``key.pem``   the private key of the app, encrypted with a passphrase

``setup github-app`` writes them and ``load_app`` reads them for publishing.
The installation is not configured: it is looked up for the repository with the
app's own token. The token that writes is for that one repository, with write
access to contents and pull requests; a token that can do more is revoked and not
used.

The private key is on disk only encrypted, and ``openssl`` asks for its
passphrase in the terminal of the owner. No passphrase is taken from anywhere
else. No answer of GitHub is redirected, and no token is in a message or a
result.

``setup branch-protection`` uses ``Repository`` with a token of the owner.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import re
import subprocess  # nosec B404  # openssl of macOS with fixed arguments
import sys
import termios
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cabin1 import contract, presence, scan, state

API = "https://api.github.com"
OPENSSL = "/usr/bin/openssl"
_TIMEOUT_S = 60
# The most bytes of one answer that are read.
_REPLY_MOST = 16 * 1024**2
# A key of 4096 bits is about 3.5 KiB; this also fits into a pipe.
_KEY_MOST = 8192
_SAID_MOST = 300
_DASHES = "-" * 5  # put together, so that the secret scan sees no key here
_ACCOUNT = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
_REPOSITORY = r"[A-Za-z0-9._-]{1,100}"
_HOST = r"(?i:github\.com)"
_URL = re.compile(
    rf"(?:https://(?:[^/@]*@)?{_HOST}/|ssh://(?:git@)?{_HOST}(?::22)?/|git@{_HOST}:)"
    rf"(?P<owner>{_ACCOUNT})/(?P<name>{_REPOSITORY})/?"
)
_SHA = r"[0-9a-f]{40}|[0-9a-f]{64}"
# The code of an app manifest; it becomes a part of a path.
_CODE = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}"
# How a new app key is encrypted.
_ENCRYPT = ("pkcs8", "-topk8", "-v2", "aes-256-cbc")
# How often the owner is asked again for a passphrase that cannot be used.
_PASSPHRASE_TRIES = 3
# The length of a new one: at least 12 characters (decided by the owner, GD-5),
# and no more bytes than openssl's own prompt reads again for certain.
_PASSPHRASE_SHORTEST, _PASSPHRASE_LONGEST = 12, 256
_ENCRYPT_S = 60
# What the token is asked for, and all that it may come back with.
_WANTED = {"contents": "write", "pull_requests": "write"}
_ALLOWED = {
    "contents": ("read", "write"),
    "pull_requests": ("read", "write"),
    "metadata": ("read",),
}


@dataclass(frozen=True)
class Reply:
    """An answer of GitHub; header names are lower case."""

    status: int
    headers: Mapping[str, str]
    body: bytes


@dataclass(frozen=True)
class App:
    """The app of one repository owner account."""

    app_id: int
    key: bytes  # encrypted; in setup, not yet
    passphrase: bytes | None = field(default=None, repr=False)  # --passphrase-fd


@dataclass(frozen=True)
class Installation:
    """Where the app is installed; ``bot`` is the login it acts as."""

    ident: int
    bot: str


@dataclass(frozen=True)
class Commit:
    """What GitHub says about one commit."""

    tree: str
    parents: tuple[str, ...]
    message: str
    author: str  # the login, "" if GitHub knows none
    author_type: str
    verified: bool


@dataclass(frozen=True)
# pylint: disable-next=too-many-instance-attributes  # what publish compares
class Pull:
    """A pull request."""

    number: int
    url: str
    state: str  # open, closed or merged
    base: str
    head: str
    title: str
    body: str
    author: str


# --- Errors ------------------------------------------------------------------


def _error(
    code: contract.Exit, message: str, retry_after_s: int | None = None, **data: Any
) -> contract.CabinError:
    return contract.CabinError(
        code,
        message,
        next=contract.ASK_OWNER,
        retryable=code is contract.Exit.TEMPORARY,
        retry_after_s=retry_after_s,
        data=data,
    )


def _unexpected() -> contract.CabinError:
    return _error(contract.Exit.ERROR, "GitHub answered in a form cabin1 cannot read.")


def _said(reply: Reply) -> str:
    """Return the messages of a refusal, unless they hold a credential."""
    try:
        data = json.loads(reply.body.decode("utf-8"))
    except (ValueError, RecursionError):
        return ""
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    found = [data, *errors] if isinstance(errors, list) else [data]
    texts = [one.get("message") for one in found if isinstance(one, dict)]
    text = "; ".join(one for one in texts if isinstance(one, str))
    if scan.scan("github", text):
        return ""
    return " ".join(contract.clean_text(text).split())[:_SAID_MOST]


def _refusal(reply: Reply, what: str) -> contract.CabinError:
    status, said = reply.status, _said(reply)
    tail = f": {said}" if said else ""
    wait = reply.headers.get("retry-after", "")
    used_up = reply.headers.get("x-ratelimit-remaining") == "0"
    limited = status == 429 or (status == 403 and bool(wait or used_up))
    if limited or status >= 500:
        return _error(
            contract.Exit.TEMPORARY,
            f"GitHub cannot {what} now (HTTP {status}){tail}.",
            int(wait) if re.fullmatch(r"[0-9]{1,6}", wait) else None,
        )
    if status == 401:
        return _error(
            contract.Exit.PREREQUISITE,
            f"GitHub does not accept the app's key or token (HTTP 401){tail}.",
        )
    return _error(
        contract.Exit.REFUSED, f"GitHub refused to {what} (HTTP {status}){tail}."
    )


# --- The connection ----------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A token goes to the API and nowhere that an answer points to."""

    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


def send(method: str, path: str, token: str, body: bytes | None) -> Reply:
    """Send one request to GitHub; no answer at all is exit code 10.

    Only the request that turns a manifest code into an app has no token.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "cabin1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        API + path, data=body, headers=headers, method=method
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        answer: Any
        try:
            answer = opener.open(request, timeout=_TIMEOUT_S)
        except urllib.error.HTTPError as error:
            answer = error  # a reply like any other
        with answer:
            found = {key.lower(): value for key, value in answer.headers.items()}
            return Reply(answer.getcode(), found, answer.read(_REPLY_MOST))
    except (OSError, http.client.HTTPException) as error:
        raise _error(
            contract.Exit.TEMPORARY,
            f"GitHub did not answer ({type(error).__name__}).",
        ) from error


# pylint: disable-next=too-many-arguments  # one request and how to read it
def _call(
    method: str,
    path: str,
    token: str,
    payload: Mapping[str, Any] | None = None,
    *,
    what: str,
    absent: tuple[int, ...] = (),
) -> Any:
    """Return what GitHub answers, or None for a status in ``absent``."""
    body = None if payload is None else json.dumps(payload).encode("ascii")
    reply = send(method, path, token, body)
    if reply.status in absent or reply.status == 204:
        return None
    if reply.status not in (200, 201):
        raise _refusal(reply, what)
    try:
        return json.loads(reply.body.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise _unexpected() from error


def _field(data: Any, kind: type, *path: str) -> Any:
    """Return a value of an answer that has to be there with its type."""
    for name in path:
        data = data.get(name) if isinstance(data, dict) else None
    if not isinstance(data, kind):
        raise _unexpected()
    return data


# --- The app -----------------------------------------------------------------


def repository(url: str) -> tuple[str, str]:
    """Return owner and name of a repository on github.com, or exit code 3."""
    found = _URL.fullmatch(url)
    name = found["name"].removesuffix(".git") if found else ""
    if found is None or name in ("", ".", ".."):
        raise _error(
            contract.Exit.PREREQUISITE,
            "The approved URL is not of a repository on github.com; cabin1 "
            "publishes only there.",
        )
    return found["owner"], name


def app_folder(owner: str) -> Path:
    """Return where the app of an owner account is configured."""
    if not re.fullmatch(_ACCOUNT, owner):
        raise ValueError("unsafe or invalid account name")
    return contract.paths().github_apps / owner.lower()


def encrypted(key: bytes) -> bool:
    """Tell whether this is, by its form, one encrypted private key.

    Only its header is looked at; no program runs and nothing is decrypted.
    """
    if len(key) > _KEY_MOST or not key.isascii():
        return False
    lines = [line.rstrip("\r") for line in key.decode("ascii").strip().split("\n")]
    if sum(line.startswith(_DASHES) for line in lines) != 2:
        return False

    # PKCS#8 only: its empty passphrase can be tried without a person.
    ends = (lines[0], lines[-1])
    return ends == tuple(
        f"{_DASHES}{word} ENCRYPTED PRIVATE KEY{_DASHES}" for word in ("BEGIN", "END")
    )


def _opens_without_passphrase(key: bytes) -> bool:
    """Tell whether an empty passphrase decrypts the key."""
    with _pipe(key) as key_fd:
        done = subprocess.run(  # nosec B603  # fixed program and arguments
            [OPENSSL, "pkcs8", "-in", f"/dev/fd/{key_fd}", "-passin", "pass:"],
            stdin=subprocess.DEVNULL,
            # What it would print is the key.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            pass_fds=(key_fd,),
            # Without a terminal of its own it cannot stop to ask.
            start_new_session=True,
            timeout=presence.TIMEOUT_S,
            check=False,
        )
    return done.returncode == 0


def usable_key(key: bytes) -> bool:
    """Tell whether this is one private key that needs a passphrase."""
    return encrypted(key) and not _opens_without_passphrase(key)


def load_app(owner: str, warnings: list[str]) -> App:
    """Return the app of an owner account; exit code 3 if it is not set up.

    A key file that is not encrypted, or only with an empty passphrase, is
    refused.
    """
    folder = app_folder(owner)
    record_file, key_file = folder / "app.json", folder / "key.pem"
    missing = (
        f"The GitHub App of account {owner} is not set up (the owner runs "
        "`cabin1 setup github-app`)"
    )
    record = state.read_record(record_file, warnings)
    app_id = None if record is None else record.get("app_id")
    if not isinstance(app_id, int) or isinstance(app_id, bool) or app_id < 1:
        raise _error(
            contract.Exit.PREREQUISITE,
            f'{missing}: {record_file} has to hold {{"format": 1, "app_id": N}}.',
        )
    try:
        with open(key_file, "rb") as handle:
            key = handle.read(_KEY_MOST + 1)
    except OSError as error:
        raise _error(
            contract.Exit.PREREQUISITE,
            f"{missing}: its private key {key_file} cannot be read.",
        ) from error
    if not usable_key(key):
        raise _error(
            contract.Exit.PREREQUISITE,
            f"Refused: {key_file} is not one private key that is encrypted with a "
            "passphrase.",
        )
    return App(app_id, key)


# --- The signature -----------------------------------------------------------


def _no_signature(why: str) -> contract.CabinError:
    return _error(contract.Exit.APPROVAL, f"The app key did not sign: {why}.")


def _pipe(data: bytes) -> contextlib.AbstractContextManager[int]:
    return presence.pipe(data, lambda: _no_signature("its input was not handed on"))


@contextlib.contextmanager
def _terminal_kept() -> Iterator[None]:
    """Restore the terminal, also if openssl was killed while it hid the input."""
    try:
        before: Any = termios.tcgetattr(0)
    except (termios.error, OSError):
        before = None
    try:
        yield
    finally:
        if before is not None:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(0, termios.TCSADRAIN, before)


def _given(passphrase: bytes | None) -> contextlib.AbstractContextManager[Any]:
    """Give the pipe of a passphrase of ``--passphrase-fd``, or nothing."""
    if passphrase is None:
        return contextlib.nullcontext()
    return _pipe(passphrase + b"\n")


def sign(key: bytes, message: bytes, passphrase: bytes | None = None) -> bytes:
    """Make an RS256 signature.

    Without a passphrase openssl asks for that of the key at the terminal. A
    passphrase of ``--passphrase-fd`` goes to it through a pipe, and it then
    cannot ask.
    """
    asks = passphrase is None and encrypted(key)  # setup: the key is not stored yet
    if passphrase is None and not presence.terminal():
        raise _no_signature("the passphrase has to be typed at a terminal")
    if asks:
        print(
            "cabin1: type the passphrase of the GitHub App key",
            file=sys.stderr,
            flush=True,
        )
    with _pipe(key) as key_fd, _pipe(message) as data_fd, _terminal_kept():
        with _given(passphrase) as word_fd:
            options: dict[str, Any] = {"pass_fds": (key_fd, data_fd)}
            source: list[str] = []
            if word_fd is not None:
                source = ["-passin", f"fd:{word_fd}"]
                options = {
                    "pass_fds": (key_fd, data_fd, word_fd),
                    "stdin": subprocess.DEVNULL,
                    "start_new_session": True,  # no terminal to ask at
                    "timeout": _ENCRYPT_S,
                }
            # Otherwise standard input stays the terminal and there is no time
            # limit: the owner may first have to look the passphrase up.
            try:
                done = subprocess.run(  # nosec B603  # fixed program and arguments
                    [OPENSSL, "dgst", "-sha256", *source, "-sign"]
                    + [f"/dev/fd/{key_fd}", f"/dev/fd/{data_fd}"],
                    stdout=subprocess.PIPE,
                    env={"PATH": "/usr/bin:/bin", "LANG": "C"},
                    check=False,
                    **options,
                )
            except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
                why = f"openssl did not run to its end ({type(error).__name__})"
                raise _no_signature(why) from error
    if done.returncode != 0 or not done.stdout:
        raise _no_signature("openssl refused; was the passphrase right?")
    return done.stdout


def passphrase_problem(typed: bytes) -> str | None:
    """Say why a passphrase cannot be that of a new app key."""
    characters = len(typed.decode("utf-8", "replace"))
    if characters < _PASSPHRASE_SHORTEST or len(typed) > _PASSPHRASE_LONGEST:
        return (
            f"it needs at least {_PASSPHRASE_SHORTEST} characters and at most "
            f"{_PASSPHRASE_LONGEST} bytes"
        )
    return None


def read_passphrase(descriptor: int) -> bytes:
    """Read the one line of ``--passphrase-fd``; it is stored nowhere."""
    line = bytearray()
    try:
        while len(line) <= _PASSPHRASE_LONGEST + 1:
            one = os.read(descriptor, 1)
            if one in (b"", b"\n"):
                break
            line += one
        os.close(descriptor)
    except OSError as error:
        raise _error(
            contract.Exit.INVALID,
            f"No passphrase can be read from descriptor {descriptor}.",
        ) from error
    except KeyboardInterrupt as error:
        raise _error(contract.Exit.APPROVAL, "No passphrase was given.") from error
    typed = bytes(line).removesuffix(b"\r")
    # openssl would stop at a zero byte and use less than what was checked.
    if not typed or len(typed) > _PASSPHRASE_LONGEST or b"\0" in typed:
        raise _error(
            contract.Exit.INVALID,
            f"Descriptor {descriptor} holds no line of 1 to {_PASSPHRASE_LONGEST} "
            "bytes without a zero byte.",
        )
    return typed


# Descriptors 0 to 2 are what cabin1 itself reads and writes.
PASSPHRASE_FD = contract.Option("--passphrase-fd", contract.Kind.INT, minimum=3)


def choose_passphrase() -> bytes:
    """Ask the owner twice for the passphrase of a new app key.

    It is asked for before GitHub makes the app, so that a passphrase that is
    not set leaves no unused app behind.
    """
    none = _error(contract.Exit.APPROVAL, "No passphrase was set for the app key.")
    if not presence.terminal():
        raise _error(
            contract.Exit.APPROVAL,
            "The passphrase of the app key has to be typed at a terminal.",
        )
    print(
        "cabin1: choose a passphrase for the GitHub App key. Use a long, generated "
        "one; publish asks for it.",
        file=sys.stderr,
        flush=True,
    )
    for _ in range(_PASSPHRASE_TRIES):
        first = presence.read_hidden("cabin1: passphrase: ")
        again = None if first is None else presence.read_hidden("cabin1: same again: ")
        if first is None or again is None:
            raise none
        typed = first.encode("utf-8", "surrogateescape")
        if first != again:
            problem: str | None = "the two are not the same"
        else:
            problem = passphrase_problem(typed)
        if problem is None:
            return typed
        print(f"cabin1: {problem}.", file=sys.stderr, flush=True)
    raise none


def encrypt_key(key: bytes, passphrase: bytes) -> bytes:
    """Encrypt a private key with a passphrase of the owner.

    Key and passphrase go to openssl through pipes, and the result comes out
    through one, so that the key is never on disk unencrypted and the passphrase
    never in an argument, a variable of the environment or a file.
    """
    failed = _error(contract.Exit.ERROR, "openssl did not encrypt the app key.")
    with _pipe(key) as key_fd, _pipe(passphrase + b"\n") as word_fd:
        try:
            done = subprocess.run(  # nosec B603  # fixed program and arguments
                [OPENSSL, *_ENCRYPT, "-in", f"/dev/fd/{key_fd}"]
                + ["-passout", f"fd:{word_fd}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
                pass_fds=(key_fd, word_fd),
                timeout=_ENCRYPT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise failed from error
    if done.returncode != 0 or not usable_key(done.stdout):
        raise failed
    return done.stdout


def _segment(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def app_jwt(app: App) -> str:
    """Return the token that shows GitHub which app asks (RS256)."""
    now = int(contract.CLOCK.now())
    parts = (
        {"alg": "RS256", "typ": "JWT"},
        # Started a minute ago for clocks that differ; GitHub allows ten.
        {"iat": now - 60, "exp": now + 540, "iss": str(app.app_id)},
    )
    head = ".".join(
        _segment(json.dumps(part, separators=(",", ":")).encode("ascii"))
        for part in parts
    )
    return f"{head}.{_segment(sign(app.key, head.encode('ascii'), app.passphrase))}"


# --- A new app ---------------------------------------------------------------


def convert_manifest(code: str) -> Mapping[str, Any]:
    """Return the app that GitHub made for the code of a manifest.

    The answer holds secrets; nothing of it is logged or put into an error.
    """
    if not re.fullmatch(_CODE, code):
        raise _error(
            contract.Exit.REFUSED, "GitHub sent a code in a form cabin1 refuses."
        )
    path = f"/app-manifests/{code}/conversions"
    found = _call("POST", path, "", what="create the app")
    if not isinstance(found, dict):
        raise _unexpected()
    return found


# --- Installation and token --------------------------------------------------


def installation(app: App, jwt: str, owner: str, name: str) -> Installation:
    """Look up where the app is installed for a repository."""
    found = _call(
        "GET",
        f"/repos/{owner}/{name}/installation",
        jwt,
        what="look up the installation of the app",
        absent=(404,),
    )
    if found is None:
        raise _error(
            contract.Exit.PREREQUISITE,
            f"The GitHub App of account {owner} is not installed on repository "
            f"{owner}/{name}.",
        )
    if _field(found, int, "app_id") != app.app_id:
        raise _error(
            contract.Exit.PREREQUISITE,
            f"The key and the app ID configured for {owner} are of another app.",
        )
    bot = f"{_field(found, str, 'app_slug')}[bot]"
    return Installation(_field(found, int, "id"), bot)


def _limited(found: Mapping[str, Any], repository_name: str) -> bool:
    """Tell whether a token is for this repository and publishing only.

    It never raises, so that a token that fails is always revoked.
    """
    permissions = found.get("permissions")
    repositories = found.get("repositories")
    if not isinstance(permissions, dict) or not all(
        level in _ALLOWED.get(name, ()) for name, level in permissions.items()
    ):
        return False
    if not isinstance(repositories, list) or len(repositories) != 1:
        return False
    one = repositories[0]
    full = one.get("full_name") if isinstance(one, dict) else None
    return isinstance(full, str) and full.lower() == repository_name.lower()


def access_token(
    where: Installation, jwt: str, owner: str, name: str, warnings: list[str]
) -> str:
    """Return a new token for this one repository.

    A token with any other right than the wanted ones is revoked: exit code 8.
    """
    found = _call(
        "POST",
        f"/app/installations/{where.ident}/access_tokens",
        jwt,
        {"repositories": [name], "permissions": _WANTED},
        what="give a token for the repository",
    )
    token: str = _field(found, str, "token")
    # Anything else could end up in the message of an error about a header.
    if not re.fullmatch(r"[!-~]+", token):
        raise _unexpected()
    if not _limited(found, f"{owner}/{name}"):
        revoke(token, warnings)
        raise _error(
            contract.Exit.REFUSED,
            "GitHub gave a token that is not limited to contents and pull requests "
            f"of {owner}/{name}; nothing was done with it.",
        )
    return token


def revoke(token: str, warnings: list[str]) -> None:
    """Make a token useless; a failure is only said."""
    try:
        _call("DELETE", "/installation/token", token, what="revoke the token")
    except contract.CabinError as error:
        warnings.append(
            "The installation token was not revoked; it expires within an hour. "
            f"{error.message}"
        )


# --- The repository ----------------------------------------------------------


def _pull(data: Any) -> Pull:
    body = data.get("body") if isinstance(data, dict) else None
    state_ = _field(data, str, "state")
    return Pull(
        number=_field(data, int, "number"),
        url=_field(data, str, "html_url"),
        state="merged" if data.get("merged_at") else state_,
        base=_field(data, str, "base", "ref"),
        head=_field(data, str, "head", "ref"),
        title=_field(data, str, "title"),
        body=body if isinstance(body, str) else "",
        author=_field(data, str, "user", "login"),
    )


def _no_rulesets(reply: Reply) -> bool:
    """Tell whether the plan of the account offers no rulesets for a repository."""
    return reply.status == 403 and "upgrade to github" in _said(reply).lower()


class Repository:
    """One repository, used with an installation token or one of the owner."""

    def __init__(self, owner: str, name: str, token: str) -> None:
        self._owner = owner
        self._root = f"/repos/{owner}/{name}"
        self._token = token

    def _get(self, path: str, what: str, absent: tuple[int, ...] = ()) -> Any:
        full = f"{self._root}/{path}"
        return _call("GET", full, self._token, what=what, absent=absent)

    def _post(self, path: str, payload: Mapping[str, Any], what: str) -> Any:
        full = f"{self._root}/{path}"
        return _call("POST", full, self._token, payload, what=what)

    def _ruleset_call(
        self, method: str, query: str, payload: Mapping[str, Any] | None, what: str
    ) -> Any:
        """Return the answer, or None where GitHub offers no rulesets."""
        body = None if payload is None else json.dumps(payload).encode("ascii")
        reply = send(method, f"{self._root}/rulesets{query}", self._token, body)
        if _no_rulesets(reply):
            return None
        if reply.status not in (200, 201):
            raise _refusal(reply, what)
        try:
            return json.loads(reply.body.decode("utf-8"))
        except (ValueError, RecursionError) as error:
            raise _unexpected() from error

    def rulesets(self) -> list[Mapping[str, Any]] | None:
        """Return the rulesets of the repository itself, or None if it has none
        to offer.
        """
        query = "?includes_parents=false&per_page=100"
        found = self._ruleset_call("GET", query, None, "list the rulesets")
        if found is None:
            return None
        if not isinstance(found, list) or not all(
            isinstance(one, dict) for one in found
        ):
            raise _unexpected()
        return found

    def create_ruleset(self, ruleset: Mapping[str, Any]) -> bool:
        """Add a ruleset; False where GitHub offers none."""
        return self._ruleset_call("POST", "", ruleset, "add the ruleset") is not None

    def default_branch(self) -> str:
        """Return the name of the default branch."""
        found = _call("GET", self._root, self._token, what="read the repository")
        name: str = _field(found, str, "default_branch")
        return name

    def requires_pull_request(self, branch: str) -> bool:
        """Tell whether a ruleset is seen to require one on a branch.

        False also where the rules cannot be read, as for a private repository
        on a free plan. A branch protection rule of the older kind is not seen.
        """
        path = f"rules/branches/{urllib.parse.quote(branch)}"
        try:
            found = self._get(path, "read the branch rules")
        except contract.CabinError:
            return False
        return isinstance(found, list) and any(
            isinstance(rule, dict) and rule.get("type") == "pull_request"
            for rule in found
        )

    def on_branch(self, commit: str, branch: str) -> bool:
        """Tell whether a branch, which is there, holds a commit."""
        basehead = f"{urllib.parse.quote(branch)}...{commit}"
        path = f"compare/{basehead}?per_page=1"
        found = self._get(path, "compare the base commit")
        return _field(found, str, "status") in ("identical", "behind")

    def tree_of(self, commit: str) -> str:
        """Return the tree of a commit."""
        found = self._get(f"git/commits/{commit}", "read the base commit")
        sha: str = _field(found, str, "tree", "sha")
        return sha

    def commit(self, sha: str) -> Commit | None:
        """Return a commit, or None if there is none of that name."""
        if not re.fullmatch(_SHA, sha):
            return None
        # One file a page: the list of changed files is not needed.
        found = self._get(f"commits/{sha}?per_page=1", "read a commit", (404, 422))
        if found is None:
            return None
        parents = _field(found, list, "parents")
        author = found.get("author")
        login, kind = (
            author.get(name) if isinstance(author, dict) else None
            for name in ("login", "type")
        )
        return Commit(
            tree=_field(found, str, "commit", "tree", "sha"),
            parents=tuple(_field(parent, str, "sha") for parent in parents),
            message=_field(found, str, "commit", "message"),
            author=login if isinstance(login, str) else "",
            author_type=kind if isinstance(kind, str) else "",
            verified=_field(found, bool, "commit", "verification", "verified"),
        )

    def create_blob(self, content: bytes) -> str:
        """Store a blob."""
        payload = {
            "content": base64.b64encode(content).decode("ascii"),
            "encoding": "base64",
        }
        found = self._post("git/blobs", payload, "store a file")
        sha: str = _field(found, str, "sha")
        return sha

    def create_tree(
        self, base: str, entries: Sequence[tuple[str, str, str | None]]
    ) -> str:
        """Store a tree: ``base`` with these paths, modes and blobs.

        An entry without a blob is deleted.
        """
        tree = [
            {"path": path, "mode": mode, "type": "blob", "sha": sha}
            for path, mode, sha in entries
        ]
        payload = {"base_tree": base, "tree": tree}
        found = self._post("git/trees", payload, "store the tree")
        made: str = _field(found, str, "sha")
        return made

    def create_commit(self, message: str, tree: str, parent: str) -> str:
        """Store a commit; with no author or committer it is the app's (D-10)."""
        payload = {"message": message, "tree": tree, "parents": [parent]}
        found = self._post("git/commits", payload, "create the commit")
        sha: str = _field(found, str, "sha")
        return sha

    def branch(self, name: str) -> str | None:
        """Return the commit of a branch, or None."""
        found = self._get(f"git/ref/heads/{name}", "read the branch", (404,))
        if found is None:
            return None
        sha: str = _field(found, str, "object", "sha")
        return sha

    def create_branch(self, name: str, sha: str) -> None:
        """Create a branch; an existing one is never moved."""
        payload = {"ref": f"refs/heads/{name}", "sha": sha}
        self._post("git/refs", payload, "create the branch")

    def pulls(self, branch: str) -> list[Pull]:
        """Return the pull requests from a branch, open or not."""
        query = urllib.parse.urlencode(
            {"state": "all", "head": f"{self._owner}:{branch}", "per_page": 100}
        )
        found = self._get(f"pulls?{query}", "list the pull requests")
        if not isinstance(found, list):
            raise _unexpected()
        return [_pull(one) for one in found]

    def create_pull(self, branch: str, base: str, title: str, body: str) -> Pull:
        """Open a pull request."""
        payload = {"title": title, "head": branch, "base": base, "body": body}
        return _pull(self._post("pulls", payload, "open the pull request"))
