"""``repo add``, ``repo remove``, the mirror cache and host Git (unit D2).

Design 10 "Seeding" and 13. The approved repository registry ``repos.json`` is
``{"format": 1, "repos": {NAME: {"url": ..., "branch": ...}}}``. It is never
guessed: what cannot be read or is not valid stops the command.

Host Git runs with hooks, the fsmonitor, filters and LFS filters disabled, with
an environment of its own and the owner's Git configuration, which holds the
credentials. Nothing is ever checked out. ``fetch`` mirrors the branches and tags
of an approved repository, and ``listing`` and ``blobs`` read from that mirror.

The mirror outlives ``repo remove``, so that the seed manifest of a project can
still be rebuilt.
"""

from __future__ import annotations

import contextlib
import os
import pwd
import re
import shutil
import subprocess  # nosec B404  # Git with fixed arguments, never a shell
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cabin1 import contract, locks, presence, scan, state

GIT = "/usr/bin/git"
# Given with every call, so that no configuration can turn them on again.
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "filter.lfs.smudge=",
    "filter.lfs.clean=",
    "filter.lfs.process=",
    "filter.lfs.required=false",
    "protocol.ext.allow=never",
    "protocol.fd.allow=never",
    "gc.auto=0",
    "maintenance.auto=false",
    "fetch.writeCommitGraph=false",
)
# Not pull request refs: anybody can put a commit there.
_REFSPECS = ("+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")
_HASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# What Git says when the repository wants other credentials.
_NO_ACCESS = re.compile(
    rb"Authentication failed|could not read (?:Username|Password)"
    rb"|Permission denied|terminal prompts disabled"
)
_SSH_HOST = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_USER = r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*@)?"
_URLS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"(?:https|ssh)://{_USER}[A-Za-z0-9\[][A-Za-z0-9.:\[\]-]*(?:/.*)?",
        rf"{_USER}{_SSH_HOST}:(?!//)[^:].*",  # as scp names it
        r"(?:file://)?/.*",
    )
)
_URL_MOST = 2048
_BAD_REF = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|^[-./]|[./]$|\.lock$")
_REF_MOST = 255
_STATUS = "cabin1 status --json"
_LOCK_WAIT_S = 10


@dataclass(frozen=True)
class Repo:
    """One approved repository."""

    name: str
    url: str
    branch: str | None  # the default ref; without it that of the remote


# --- Values ------------------------------------------------------------------


def url_problem(url: str) -> str | None:
    """Say what is wrong with a repository URL, without showing it."""
    if not url or len(url) > _URL_MOST or url.startswith("-"):
        return "is empty, too long or starts with a hyphen"
    if any(not letter.isprintable() or letter.isspace() for letter in url):
        return "holds a space or a control character"
    if scan.scan("url", url):
        return "holds a password or token; Git gets it from the host's credentials"
    if not any(pattern.fullmatch(url) for pattern in _URLS):
        return "is not an https, ssh or file URL or an absolute path"
    return None


def ref_problem(ref: str) -> str | None:
    """Say what is wrong with a branch, tag or commit name."""
    if not ref or len(ref) > _REF_MOST or _BAD_REF.search(ref):
        return "is not the name of a branch or tag, or a whole commit"
    return None


# --- The registry ------------------------------------------------------------


def _failure(
    code: contract.Exit, message: str, next_step: str = contract.ASK_OWNER
) -> contract.CabinError:
    return contract.CabinError(code, message, next=next_step)


def _valid(name: object, entry: object) -> bool:
    if not (isinstance(name, str) and contract.valid_id(name)):
        return False
    if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
        return False
    branch = entry.get("branch")
    if branch is not None and (not isinstance(branch, str) or ref_problem(branch)):
        return False
    return url_problem(entry["url"]) is None


def _entries(warnings: list[str]) -> dict[str, dict[str, Any]]:
    """Return the entries of the registry, checked."""
    path = contract.paths().repos
    record = state.read_record(path, warnings)
    if record is None:
        return {}
    entries = record.get("repos")
    if not isinstance(entries, dict) or not all(
        _valid(name, entry) for name, entry in entries.items()
    ):
        raise _failure(
            contract.Exit.PREREQUISITE,
            f"The repository registry {path} is not valid; it is never guessed, "
            "and the owner has to restore it.",
        )
    return entries


def lookup(name: str, warnings: list[str]) -> Repo:
    """Return an approved repository; exit code 4 for an unknown name."""
    entry = _entries(warnings).get(name)
    if entry is None:
        raise _failure(
            contract.Exit.NOT_FOUND,
            f"There is no approved repository {name}; the owner adds one with "
            "`cabin1 repo add`.",
        )
    return Repo(name, entry["url"], entry.get("branch"))


def approved(warnings: list[str]) -> list[Repo]:
    """Return every approved repository, in the order of the names."""
    return [
        Repo(name, entry["url"], entry.get("branch"))
        for name, entry in sorted(_entries(warnings).items())
    ]


# --- Git ---------------------------------------------------------------------


def _environment() -> dict[str, str]:
    """Return the whole environment of Git; of the caller only the SSH agent."""
    user = pwd.getpwuid(os.getuid())
    found = {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    if "SSH_AUTH_SOCK" in os.environ:
        found["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    return found


def _command(args: tuple[str, ...]) -> list[str]:
    return [GIT, *(word for item in _SETTINGS for word in ("-c", item)), *args]


def _git(*args: str, timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(  # nosec B603  # fixed program; values are checked
            _command(args),
            env=_environment(),
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise contract.CabinError(
            contract.Exit.TEMPORARY,
            "Git did not finish in time.",
            next=_STATUS,
            retryable=True,
        ) from error
    except OSError as error:
        raise _failure(
            contract.Exit.PREREQUISITE, f"{GIT} cannot be run: {error.strerror}."
        ) from error


def _said(done: subprocess.CompletedProcess[bytes]) -> dict[str, str]:
    """Return what Git wrote to stderr, unless it holds a credential."""
    text = done.stderr.decode("utf-8", "replace")[-2000:]
    return {} if scan.scan("git", text) else {"stderr": contract.clean_text(text)}


def _local(*args: str, timeout_s: float) -> bytes:
    """Run Git on the mirror; a failure is unexpected."""
    done = _git(*args, timeout_s=timeout_s)
    if done.returncode:
        raise contract.CabinError(
            contract.Exit.ERROR,
            f"Git failed on the mirror cache: git {args[1]}.",
            next=contract.ASK_OWNER,
            data=_said(done),
        )
    return done.stdout


def _remote(name: str, *args: str, timeout_s: float) -> bytes:
    """Run Git against the repository itself."""
    done = _git(*args, timeout_s=timeout_s)
    if not done.returncode:
        return done.stdout
    if _NO_ACCESS.search(done.stderr):
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"Git on the host has no access to repository {name}.",
            next=contract.ASK_OWNER,
            data=_said(done),
        )
    raise contract.CabinError(
        contract.Exit.TEMPORARY,
        f"Repository {name} could not be fetched.",
        next=_STATUS,
        retryable=True,
        data=_said(done),
    )


# --- The mirror cache --------------------------------------------------------


def mirror(name: str) -> Path:
    """Return the bare repository that caches an approved one."""
    if not contract.valid_id(name):
        raise ValueError("unsafe or invalid repository name")
    return contract.paths().mirrors / f"{name}.git"


def _git_dir(name: str) -> str:
    return f"--git-dir={mirror(name)}"


def _prepare_mirror(name: str, form: str, timeout_s: float) -> None:
    """Make the mirror, complete or not at all, and drop what a kill left."""
    target = mirror(name)
    folder = target.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for left in folder.glob(f".{name}.tmp-*"):
        shutil.rmtree(left)
    if not target.is_dir():
        draft = folder / f".{name}.tmp-{contract.new_id()}"
        _local(
            "init",
            "--quiet",
            "--bare",
            "--template=",
            f"--object-format={form}",
            str(draft),
            timeout_s=timeout_s,
        )
        os.rename(draft, target)
    for lock in target.rglob("*.lock"):  # of a Git that was killed
        lock.unlink(missing_ok=True)
    args = (_git_dir(name), "rev-parse", "--show-object-format")
    if _local(*args, timeout_s=timeout_s).decode().strip() != form:
        raise _failure(
            contract.Exit.REFUSED,
            f"The repository now has another object format than its mirror {target}; "
            "the owner has to move the mirror away.",
        )


def _update(repo: Repo, timeout_s: float) -> str | None:
    """Make the mirror hold the branches and tags; return the remote's branch."""
    listed = _remote(
        repo.name, "ls-remote", "--symref", "--", repo.url, timeout_s=timeout_s
    ).decode("utf-8", "replace")
    head = None
    form = None
    for line in listed.splitlines():
        value, _, name = line.partition("\t")
        if name == "HEAD" and value.startswith("ref: refs/heads/"):
            head = value.removeprefix("ref: refs/heads/")
        elif _HASH.fullmatch(value):
            form = "sha256" if len(value) == 64 else "sha1"
    if form is None:
        raise _failure(
            contract.Exit.NOT_FOUND, f"Repository {repo.name} has no commit."
        )
    _prepare_mirror(repo.name, form, timeout_s)
    _remote(
        repo.name,
        _git_dir(repo.name),
        "fetch",
        "--quiet",
        "--prune",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-recurse-submodules",
        "--",
        repo.url,
        *_REFSPECS,
        timeout_s=timeout_s,
    )
    return head


def _commit_of(name: str, ref: str, timeout_s: float) -> str | None:
    """Return the commit that a ref of the repository names, or None."""
    by_hash = _HASH.fullmatch(ref) is not None
    if by_hash:
        wanted = [ref]
    elif ref.startswith(("refs/heads/", "refs/tags/")):
        wanted = [ref]
    else:
        wanted = [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    for item in wanted:
        peeled = f"{item}^{{commit}}"
        args = ("rev-parse", "--verify", "--quiet", peeled)
        done = _git(_git_dir(name), *args, timeout_s=timeout_s)
        if done.returncode:
            continue
        commit = done.stdout.decode("ascii").strip()
        if by_hash:
            # The mirror can still hold what the repository no longer has.
            holding = ("for-each-ref", "--count=1", f"--contains={commit}")
            if commit != ref or not _local(
                _git_dir(name), *holding, timeout_s=timeout_s
            ):
                continue
        return commit
    return None


def on_branch(name: str, commit: str, branch: str, timeout_s: float) -> bool:
    """Tell whether, in the mirror, a branch holds a commit."""
    head = _commit_of(name, f"refs/heads/{branch}", timeout_s)
    if head is None:
        return False
    args = ("merge-base", "--is-ancestor", commit, head)
    return _git(_git_dir(name), *args, timeout_s=timeout_s).returncode == 0


def fetch(repo: Repo, ref: str | None, timeout_s: float) -> contract.SeedInfo:
    """Fetch a repository into its mirror and say which commit ``ref`` is."""
    lock = contract.paths().locks / f"mirror-{repo.name}.lock"
    with locks.file_lock(lock, timeout_s) as got:
        if not got:
            raise contract.CabinError(
                contract.Exit.CONFLICT,
                f"The mirror of repository {repo.name} is in use.",
                next=_STATUS,
                retryable=True,
            )
        head = _update(repo, timeout_s)
        wanted = repo.branch or head if ref in (None, "HEAD") else ref
        if wanted is None:
            raise _failure(
                contract.Exit.NOT_FOUND,
                f"Repository {repo.name} has no default branch; give --ref.",
            )
        commit = _commit_of(repo.name, wanted, timeout_s)
    if commit is None:
        raise _failure(
            contract.Exit.NOT_FOUND,
            f"Repository {repo.name} has no branch, tag or commit {wanted}.",
        )
    return {"repo": repo.name, "ref": wanted, "commit": commit}


def listing(name: str, commit: str, timeout_s: float) -> bytes:
    """Return ``git ls-tree -r -z -l --full-tree`` of a commit in the mirror."""
    if not _HASH.fullmatch(commit) or not mirror(name).is_dir():
        done = None
    else:
        args = ("ls-tree", "-r", "-z", "-l", "--full-tree", commit)
        done = _git(_git_dir(name), *args, timeout_s=timeout_s)
    if done is None or done.returncode:
        raise _failure(
            contract.Exit.NOT_FOUND,
            f"The mirror cache does not hold that commit of repository {name}.",
        )
    return done.stdout


def _lost(blob: str) -> contract.CabinError:
    return _failure(
        contract.Exit.ERROR, f"The mirror cache cannot give the object {blob}."
    )


@contextlib.contextmanager
def cat_file(
    command: Sequence[str],
    env: Mapping[str, str],
    wanted: str | re.Pattern[str],
    lost: Callable[[str], contract.CabinError],
) -> Iterator[Callable[[str], bytes]]:
    """Run ``git cat-file --batch`` and yield a function that reads a blob.

    ``wanted`` is the form of an object name; ``lost`` gives the error for one
    that cannot be read.
    """
    with subprocess.Popen(  # nosec B603  # fixed program and arguments
        command,
        env=env,
        cwd="/",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        asked, answers = process.stdin, process.stdout
        if asked is None or answers is None:
            raise RuntimeError("git cat-file has no pipes")

        def read(blob: str) -> bytes:
            if not re.fullmatch(wanted, blob):
                raise lost(blob)
            asked.write(f"{blob}\n".encode())
            asked.flush()
            header = answers.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise lost(blob)
            data = answers.read(int(header[2]) + 1)
            if len(data) != int(header[2]) + 1:
                raise lost(blob)
            return data[:-1]

        yield read


@contextlib.contextmanager
def blobs(name: str) -> Iterator[Callable[[str], bytes]]:
    """Yield a function that returns the content of a blob of the mirror."""
    command = _command((_git_dir(name), "cat-file", "--batch"))
    with cat_file(command, _environment(), _HASH, _lost) as read:
        yield read


# --- The commands ------------------------------------------------------------


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """Keep two changes of the registry apart."""
    with locks.file_lock(contract.paths().locks / "repos.lock", _LOCK_WAIT_S) as got:
        if not got:
            raise contract.CabinError(
                contract.Exit.CONFLICT,
                "Another command is changing the repository registry.",
                next=_STATUS,
                retryable=True,
            )
        yield


def _save(
    ctx: contract.Context,
    entries: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> None:
    ctx.changing()
    record = {"format": contract.FORMAT, "repos": dict(entries)}
    state.write_record(contract.paths().repos, record)
    ctx.did_change()
    state.audit(ctx.command.label, None, contract.Exit.OK, ctx.changed, detail)


def _add(ctx: contract.Context) -> dict[str, Any]:
    name: str = ctx.args["repo"]
    url: str = ctx.args["url"]
    branch: str | None = ctx.args["branch"]
    shown = f"approve repository {name} at {url}"
    presence.require(f"{shown}, branch {branch}" if branch else shown)
    result = {"repo": name, "url": url, "branch": branch}
    with _locked():
        entries = _entries(ctx.warnings)
        ctx.step("save")
        old = entries.get(name)
        if old is None:
            entry = {"url": url, "branch": branch, "added_at": contract.timestamp()}
            _save(ctx, {**entries, name: entry}, result)
        elif (old["url"], old.get("branch")) != (url, branch):
            raise _failure(
                contract.Exit.CONFLICT,
                f"Repository {name} is approved with another URL or branch; remove "
                "it first.",
            )
    return result


def _remove(ctx: contract.Context) -> dict[str, Any]:
    name: str = ctx.args["repo"]
    presence.require(f"remove repository {name} from the approved repositories")
    with _locked():
        entries = _entries(ctx.warnings)
        ctx.step("save")
        if name not in entries:
            raise _failure(
                contract.Exit.NOT_FOUND, f"There is no approved repository {name}."
            )
        kept = {other: entry for other, entry in entries.items() if other != name}
        _save(ctx, kept, {"repo": name})
    return {"repo": name}


def _check_add(args: Mapping[str, Any]) -> str | None:
    problem = url_problem(args["url"])
    if problem:
        return f"Invalid input: the URL {problem}."
    if args["branch"] is not None and ref_problem(args["branch"]):
        return "Invalid input: --branch is not the name of a branch."
    return None


_NAME = contract.Option("--repo", contract.Kind.ID, required=True)

COMMANDS = (
    contract.Command(
        name="repo add",
        handler=_add,
        lock=contract.Lock.NONE,
        steps=("save",),
        options=(
            _NAME,
            contract.Option("--url", required=True),
            contract.Option("--branch"),
        ),
        example=("--repo", "demo", "--url", "https://example.com/owner/demo.git"),
        owner_only=True,
        needs_sbx=False,
        check=_check_add,
    ),
    contract.Command(
        name="repo remove",
        handler=_remove,
        lock=contract.Lock.NONE,
        steps=("save",),
        options=(_NAME,),
        example=("--repo", "demo"),
        owner_only=True,
        needs_sbx=False,
    ),
)
