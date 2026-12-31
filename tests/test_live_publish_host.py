"""Live acceptance tests of phase Publishing that need the owner: kinds O and H.

Only the owner runs them, typed at a terminal, one at a time, and no other live
test beside them (``workflow/gates.md``, "Owner-present sessions"):

    python3 tests/run.py --live T-23

Each needs the approval key and the GitHub App that the owner made with
``cabin1 setup``, and a private repository of the owner on github.com with at
least one commit, on which the App is installed; the test asks for its URL. It
says what it will create and asks before it starts.

The owner copies the files of the key and the App into the state folder of the
test and the test removes the copies at its end. The key of the App stays
encrypted. cabin1 asks for Touch ID and for the passphrase as it always does.

A test cannot remove a pull request: GitHub keeps it. It offers to delete the
branches it made, with the owner's own Git access, which closes their pull
requests.
"""

# The owner tests of the phase in one module, as for the earlier phases.
# pylint: disable=too-many-lines,too-many-locals
from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess  # nosec B404  # cabin1 at the terminal and Git
import sys
import time
import unittest
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import kit.live
from kit import guard
from kit.env import SYSTEM_PATH, Result
from kit.live import Lab, live, say
from test_live_data import run_install, write_files
from test_live_publish import (
    NPM_PROJECT,
    approve_repository,
    example_repository,
    seed,
    submit,
)

from cabin1 import contract, github, repos

GIT = "/usr/bin/git"
# The name under which a test approves the owner's repository.
_REPO = "scratch"
_KEY_FILES = ("approval-key", "approval-key.pub")
_APP_FILES = ("app.json", "key.pem")
# Where a test writes its change in the repository.
_FOLDER = "cabin1-live-test"
# What the owner types into the title and text of a pull request (T-65).
_MARK = "edited-by-the-owner"
# T-52: publishing has to start within this, and goes on after it.
_START_S = 240
# A workflow that starts only by hand, so that it never runs.
_WORKFLOW = (
    "name: cabin1-t-39\non: workflow_dispatch\njobs:\n  none:\n"
    '    runs-on: ubuntu-latest\n    steps:\n      - run: "true"\n'
)


@dataclass(frozen=True)
class Target:
    """The owner's repository."""

    url: str  # as the owner gave it
    owner: str
    name: str

    @property
    def web(self) -> str:
        """Its page."""
        return f"https://github.com/{self.owner}/{self.name}"

    @property
    def https(self) -> str:
        """Its address for Git with a token."""
        return f"{self.web}.git"


# --- The owner at the terminal ------------------------------------------------


def _ask(lab: Lab, prompt: str) -> str:
    """Ask the owner; the time limit of the test waits meanwhile."""
    signal.alarm(0)
    sys.stderr.write(f"\n{prompt}")
    sys.stderr.flush()
    try:
        return input().strip()
    except EOFError:
        return ""
    finally:
        lab.restart_clock()


def _yes(lab: Lab, question: str) -> bool:
    return _ask(lab, f"{question}\nType yes or no: ") == "yes"


def _agreed(lab: Lab, on_github: str, on_host: str) -> None:
    """Say what the test makes and go on only if the owner agrees."""
    if not _yes(
        lab,
        f"This test creates on GitHub: {on_github}\n"
        f"On this Mac it creates: {on_host}\nStart it?",
    ):
        lab.case.skipTest("the owner did not agree")


def _named(lab: Lab) -> Target:
    """Ask for the repository and require that it is a private one."""
    if "SSH_AUTH_SOCK" in os.environ:  # for Git on the host only
        lab.env.extra["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    url = _ask(
        lab,
        "URL of a private test repository of yours on github.com, with your App "
        "installed, as you would give it to `cabin1 repo add`: ",
    )
    problem = repos.url_problem(url)
    if problem:  # the URL is not shown: it may hold a password
        raise AssertionError(f"the URL {problem}")
    owner, name = github.repository(url)
    target = Target(url, owner, name)
    _refs(target)  # the owner's Git has access
    anonymous = _git(_no_settings(), "ls-remote", "--", target.https)
    lab.case.assertNotEqual(
        anonymous.returncode,
        0,
        f"{target.web} can be read without signing in; give a private repository",
    )
    return target


@contextlib.contextmanager
def _copied(lab: Lab, files: list[tuple[str, tuple[str, ...]]]) -> Iterator[None]:
    """Have files of the owner's state folder in the test state for a while.

    ``files`` are pairs of a folder, "" for the state folder itself, and names.
    The kit keeps this process away from the real state folder, so the owner
    makes the copies. They are removed at the end.
    """
    real = guard.real_state_root()
    commands, copies = [], []
    for folder, names in files:
        target = lab.env.state / folder
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        sources = " ".join(shlex.quote(str(real / folder / name)) for name in names)
        commands.append(f"  cp -p {sources} {shlex.quote(str(target))}/")
        copies += [target / name for name in names]
    try:
        _ask(
            lab,
            "This test needs files of your state folder. In a second terminal, "
            "run:\n" + "\n".join(commands) + "\nThen press Enter here. The copies "
            f"are removed at the end; if the test is killed, remove {lab.env.root}.",
        )
        missing = [path.name for path in copies if not path.is_file()]
        if missing:
            raise AssertionError(f"not copied: {', '.join(missing)}")
        yield
    finally:
        for path in copies:
            path.unlink(missing_ok=True)
        say("The copies of your key files are removed.")


def _app_folder(target: Target) -> str:
    return f"github-apps/{target.owner.lower()}"


def _setup_files(target: Target) -> list[tuple[str, tuple[str, ...]]]:
    """What publishing to the repository needs of the owner's state folder."""
    return [("", _KEY_FILES), (_app_folder(target), _APP_FILES)]


def _at_terminal(lab: Lab, *argv: str, stop_at: str = "") -> Result:
    """Run cabin1 at the owner's terminal; with ``stop_at``, kill it there."""
    signal.alarm(0)  # reading a candidate may take long
    lab.env.clear_trace()
    say(f"Running: cabin1 {' '.join(argv)}")
    done = subprocess.run(  # nosec B603  # cabin1 under test
        lab.env.command_line(argv),
        env=lab.env.environ(stop_at=stop_at),
        cwd=lab.env.root,
        stdout=subprocess.PIPE,  # input and messages stay the terminal
        text=True,
        timeout=1800,
        check=False,
    )
    lab.env.settle(180)
    lab.restart_clock()
    return Result(done.returncode, done.stdout, "")


def _approve(lab: Lab, project: str, digest: str) -> None:
    say(
        "Next: cabin1 shows the candidate. Read it, type yes, then use Touch ID. "
        "It adds only the small text files that this test wrote."
    )
    argv = ("approve", "--project", project, "--hash", digest, "--json")
    lab.check(_at_terminal(lab, *argv), 0)


def _publish_argv(project: str, digest: str) -> tuple[str, ...]:
    return ("publish", "--project", project, "--hash", digest, "--json")


def _publish(lab: Lab, project: str, digest: str, expect: int = 0) -> dict[str, Any]:
    """Run ``publish`` to its end."""
    say("Next: publish. Use Touch ID and, if asked, type the App key's passphrase.")
    argv = _publish_argv(project, digest)
    data = lab.check(_at_terminal(lab, *argv), expect).data
    for warning in data.get("warnings", []):
        say(f"cabin1 warns: {warning}")
    return data


def _publish_killed(lab: Lab, project: str, digest: str, step: str) -> None:
    """Run ``publish`` and end it with ``kill -9`` after a GitHub step."""
    say(
        f"Next: publish, which the test kills at its step {step}. Use Touch ID and "
        "the passphrase as usual."
    )
    argv = _publish_argv(project, digest)
    done = _at_terminal(lab, *argv, stop_at=step)
    reached = lab.env.killed.read_text("utf-8") if lab.env.killed.exists() else ""
    lab.case.assertEqual(
        (done.code, reached), (-signal.SIGKILL, step), f"not killed: {done.stdout}"
    )


# --- Git ----------------------------------------------------------------------


def _no_settings(**more: str) -> dict[str, str]:
    """Return an environment of Git without anybody's settings or credentials."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": "/var/empty",
        "LANG": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        **{f"GIT_{who}_NAME": "a" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "a" for who in ("AUTHOR", "COMMITTER")},
        **more,
    }


def _git(
    environment: dict[str, str], *args: str, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603  # fixed program, arguments of the test
        [GIT, "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=", *args],
        env=environment,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _parse_refs(listed: str) -> dict[str, str]:
    pairs = (line.split("\t") for line in listed.splitlines())
    return {pair[1]: pair[0] for pair in pairs if len(pair) == 2}


def _refs(target: Target) -> dict[str, str]:
    """Return the refs of the repository, read with the owner's Git access.

    It names every branch and, as ``refs/pull/N/head``, every pull request.
    """
    # pylint: disable-next=protected-access  # Git as cabin1 runs it on the host
    done = repos._git("ls-remote", "--", target.url, timeout_s=180)
    if done.returncode:
        raise AssertionError(f"Git on this Mac cannot read {target.web}")
    return _parse_refs(done.stdout.decode("utf-8", "replace"))


def _branches(refs: dict[str, str], project: str) -> set[str]:
    """Return the branches that publishing this project made."""
    prefix = f"refs/heads/cabin1/{project}/"
    return {ref.removeprefix("refs/heads/") for ref in refs if ref.startswith(prefix)}


def _pulls(refs: dict[str, str]) -> dict[int, str]:
    """Return the commit of every pull request by its number."""
    return {
        int(ref.split("/")[2]): sha
        for ref, sha in refs.items()
        if ref.startswith("refs/pull/") and ref.endswith("/head")
    }


def _one_of_each(
    lab: Lab,
    target: Target,
    before: dict[str, str],
    project: str,
    data: dict[str, Any],
) -> None:
    """Require one new branch and one new pull request, those of the result."""
    number = data["pull_request"]["number"]
    lab.until(lambda: number in _pulls(_refs(target)), 60, "the pull request", 3)
    refs = _refs(target)
    new = _branches(refs, project) - _branches(before, project)
    lab.case.assertEqual(new, {data["branch"]}, "not one branch")
    lab.case.assertEqual(refs[f"refs/heads/{data['branch']}"], data["commit"])
    opened = set(_pulls(refs)) - set(_pulls(before))
    lab.case.assertEqual(opened, {number}, "not one pull request")
    lab.case.assertEqual(_pulls(refs)[number], data["commit"])


def _delete_branches(lab: Lab, target: Target, branches: list[str]) -> None:
    """Delete branches with the owner's Git access; say what stays."""
    empty = lab.env.root / "delete.git"
    by_hand = f"delete them at {target.web}/branches: {', '.join(branches)}"
    try:
        # pylint: disable=protected-access  # Git as cabin1 runs it on the host
        repos._git("init", "--quiet", "--bare", str(empty), timeout_s=60)
        specs = [f":refs/heads/{branch}" for branch in branches]
        push = ("push", "--quiet", "--", target.url, *specs)
        done = repos._git(f"--git-dir={empty}", *push, timeout_s=180)
        left = [b for b in branches if f"refs/heads/{b}" in _refs(target)]
    except (AssertionError, contract.CabinError, OSError) as error:
        say(f"The branches could not be deleted ({error}); {by_hand}")
        return
    if done.returncode or left:
        say(f"Git could not delete the branches; {by_hand}")
    else:
        say(f"Deleted on GitHub: {', '.join(branches)}")


@contextlib.contextmanager
def _on_github(lab: Lab, target: Target, project: str) -> Iterator[dict[str, str]]:
    """Yield the refs from before; offer to remove what the test made."""
    before = _refs(target)
    try:
        yield before
    finally:
        try:
            made = sorted(
                _branches(_refs(target), project) - _branches(before, project)
            )
        except (AssertionError, contract.CabinError) as error:
            say(f"{target.web} could not be read ({error}); look for branches")
            made = []
        if made:
            say(
                f"The test made these branches: {', '.join(made)}\nIts pull requests "
                f"cannot be deleted; see {target.web}/pulls?q=is%3Apr+head%3Acabin1"
            )
            if _yes(
                lab,
                "Delete the branches now? This closes their pull requests. Keep "
                "them if you still need a link to one, for example for the gate.",
            ):
                _delete_branches(lab, target, made)
            else:
                say(
                    "Kept. To remove them: close each pull request, then delete "
                    f"its branch at {target.web}/branches"
                )


# --- A candidate of the owner's repository ------------------------------------


def _seeded(lab: Lab, project: str, target: Target) -> None:
    """Approve the repository, create the project and seed it."""
    approve_repository(lab, _REPO, target.url)
    lab.create(project)
    seed(lab, project, _REPO)


def _candidate(lab: Lab, project: str) -> str:
    """Change one small file, submit and return the candidate hash."""
    lab.restart_clock()
    token = secrets.token_hex(4)
    path = f"{_FOLDER}/{project}-{token}.txt"
    write_files(lab, project, {path: f"A cabin1 live test {token}; safe to remove.\n"})
    message = f"cabin1 live test {project} {token}"
    data = submit(lab, project, "--message", message, repo=_REPO)
    changed = [change["path"] for change in data["changes"]]
    lab.case.assertIn(path, changed, "the new file is not in it; is it ignored?")
    lab.case.assertTrue(
        all(name.startswith(f"{_FOLDER}/") for name in changed),
        f"the candidate changes more than the files of this test: {changed}",
    )
    say(f"The tests of the candidate: {data['tests']['status']}")
    return str(data["candidate"])


def _without_docker(lab: Lab) -> Path:
    """Put a ``docker`` that fails in front of cabin1 and of its sbx.

    cabin1 gives sbx a PATH that begins with the folder of sbx, so a wrapper of
    sbx in the same folder brings ``docker`` there as well. A daemon that runs
    already keeps its own PATH. Returns the file that names each call.
    """
    folder = lab.env.root / "no-docker"
    folder.mkdir()
    calls = folder / "calls"
    programs = {
        "docker": f'echo "$*" >> {shlex.quote(str(calls))}\nexit 97',
        "sbx": f'exec {shlex.quote(lab.host.program)} "$@"',
    }
    for name, body in programs.items():
        (folder / name).write_text(f"#!/bin/sh\n{body}\n", "utf-8")
        (folder / name).chmod(0o700)
    lab.env.extra["PATH"] = f"{folder}:{lab.env.environ()['PATH']}"
    return calls


def _say_docker() -> None:
    """Say what of Docker is on this host: a limit to record for the gate."""
    path = os.environ.get("PATH", SYSTEM_PATH)
    say(
        "For the gate packet: docker on your PATH: "
        f"{'yes' if shutil.which('docker', path=path) else 'no'}; Docker Desktop in "
        f"/Applications: {'yes' if Path('/Applications/Docker.app').exists() else 'no'}"
        "; cabin1 and sbx ran with a failing docker first on their PATH."
    )


# --- T-23 and T-97 ------------------------------------------------------------


_ONE_PULL = (
    "in the repository you named, one branch cabin1/{project}/..., one commit and "
    "one pull request by your App, which adds one small text file"
)


class Publish(unittest.TestCase):
    """An approved publish to the owner's repository."""

    @live("T-23", "O")
    def test_t23_the_app_opens_a_pull_request(self) -> None:
        """A branch under ``cabin1/`` and a pull request that the owner can approve."""
        with Lab(self, "t-23", minutes=25) as lab:
            target = _named(lab)
            _agreed(
                lab,
                _ONE_PULL.format(project="t-23"),
                "the sandbox cabin1-t-23, removed at the end",
            )
            with _on_github(lab, target, "t-23") as before:
                with _copied(lab, _setup_files(target)):
                    _seeded(lab, "t-23", target)
                    digest = _candidate(lab, "t-23")
                    _approve(lab, "t-23", digest)
                    data = _publish(lab, "t-23", digest)
                    self.assertEqual(data["branch"], f"cabin1/t-23/{digest[:12]}")
                    _one_of_each(lab, target, before, "t-23", data)

                    # cabin1 accepts an existing one only if the App made it.
                    again = _publish(lab, "t-23", digest)
                    self.assertEqual(again["pull_request"], data["pull_request"])
                    self.assertEqual(again["changed"], "no", again)
                    _one_of_each(lab, target, before, "t-23", again)

                    url = data["pull_request"]["url"]
                    say(f"Look at the pull request: {url}")
                    for question in (
                        "Was it opened by your App (a name with [bot]), not by you?",
                        "Does its commit show the mark Verified?",
                        "Under Files changed, Review changes: can you choose "
                        "Approve? (You need not send the review.)",
                    ):
                        self.assertTrue(_yes(lab, question), question)

    @live("T-97", "O")
    def test_t97_a_repository_without_branch_protection(self) -> None:
        """The App opens the pull request and ``publish`` warns."""
        with Lab(self, "t-97", minutes=25) as lab:
            target = _named(lab)
            self.assertTrue(
                _yes(
                    lab,
                    "This test needs a repository whose default branch has no "
                    f"ruleset and no branch protection; see {target.web}/settings/"
                    "rules and /settings/branches. Is that so for this one?",
                ),
                "give a repository without branch protection",
            )
            _agreed(
                lab,
                _ONE_PULL.format(project="t-97"),
                "the sandbox cabin1-t-97, removed at the end",
            )
            with _on_github(lab, target, "t-97") as before:
                with _copied(lab, _setup_files(target)):
                    _seeded(lab, "t-97", target)
                    digest = _candidate(lab, "t-97")
                    _approve(lab, "t-97", digest)
                    data = _publish(lab, "t-97", digest)
                    _one_of_each(lab, target, before, "t-97", data)
                    warned = [
                        warning
                        for warning in data["warnings"]
                        if "requires a pull request on the default branch" in warning
                    ]
                    self.assertEqual(len(warned), 1, data["warnings"])


# --- T-52 and T-65 ------------------------------------------------------------


class Resumed(unittest.TestCase):
    """``publish`` interrupted and run again."""

    @live("T-52", "O")
    def test_t52_stopped_after_each_github_step(self) -> None:
        """One branch and one pull request.

        One candidate is stopped after the commit, the branch and the pull
        request in turn. The first run after a stop is after the signed start
        time, which is set short for this test.
        """
        with Lab(self, "t-52", minutes=30) as lab:
            target = _named(lab)
            _agreed(
                lab,
                _ONE_PULL.format(project="t-52") + ". You use Touch ID and the "
                f"passphrase for four publish runs, and wait {_START_S} seconds",
                "the sandbox cabin1-t-52, removed at the end",
            )
            limits = {"approval_start_s": _START_S}
            config = {"format": contract.FORMAT, "limits": limits}
            lab.paths.config.write_text(json.dumps(config), "utf-8")
            with _on_github(lab, target, "t-52") as before:
                with _copied(lab, _setup_files(target)):
                    _seeded(lab, "t-52", target)
                    digest = _candidate(lab, "t-52")
                    branch = f"cabin1/t-52/{digest[:12]}"
                    _approve(lab, "t-52", digest)
                    record = lab.paths.approvals / "t-52" / f"{digest}.json"
                    start = json.loads(record.read_text("utf-8"))["start_s"]
                    say("Publish right away: it has to start within a few minutes.")

                    _publish_killed(lab, "t-52", digest, "commit")
                    refs = _refs(target)
                    self.assertNotIn(f"refs/heads/{branch}", refs)
                    self.assertEqual(set(_pulls(refs)), set(_pulls(before)))
                    operations = lab.paths.project("t-52") / "operations"
                    noted = [
                        json.loads(path.read_text("utf-8"))["data"].get("commit")
                        for path in operations.glob("*.json")
                    ]
                    self.assertEqual(len(noted), 1, "no record of the commit")

                    say("Waiting until the signed start time has passed...")
                    lab.restart_clock()
                    lab.until(lambda: time.time() > start + 2, _START_S + 60, "start")
                    _publish_killed(lab, "t-52", digest, "branch")
                    self.assertEqual(_refs(target)[f"refs/heads/{branch}"], noted[0])
                    _publish_killed(lab, "t-52", digest, "pull")
                    data = _publish(lab, "t-52", digest)

                    self.assertEqual(data["branch"], branch)
                    self.assertEqual(data["commit"], noted[0], "a second commit")
                    self.assertEqual(data["differences"], [])
                    _one_of_each(lab, target, before, "t-52", data)

    @live("T-65", "O")
    def test_t65_what_was_changed_before_resuming(self) -> None:
        """A longer time, another commit on the branch and an edited text.

        The first candidate has its approval record changed, then its branch.
        The second has its pull request edited after ``publish`` was stopped.
        """
        with Lab(self, "t-65", minutes=45) as lab:
            target = _named(lab)
            _agreed(
                lab,
                "in the repository you named, two branches cabin1/t-65/... and one "
                "pull request by your App. You change a file on the first branch "
                "and the title and text of the pull request in your browser",
                "the sandbox cabin1-t-65, removed at the end",
            )
            with _on_github(lab, target, "t-65") as before:
                with _copied(lab, _setup_files(target)):
                    _seeded(lab, "t-65", target)
                    self._record_and_branch(lab, target)
                    self._edited_text(lab, target, before)

    def _record_and_branch(self, lab: Lab, target: Target) -> None:
        digest = _candidate(lab, "t-65")
        branch = f"cabin1/t-65/{digest[:12]}"
        _approve(lab, "t-65", digest)
        _publish_killed(lab, "t-65", digest, "commit")

        record = lab.paths.approvals / "t-65" / f"{digest}.json"
        kept = record.read_bytes()
        changed = json.loads(kept)
        for name in ("start_s", "finish_s"):
            changed[name] += 7 * 86400
        record.write_text(json.dumps(changed), "utf-8")
        refused = _publish(lab, "t-65", digest, expect=int(contract.Exit.APPROVAL))
        # Not a Touch ID that was cancelled, which is exit code 9 as well.
        self.assertIn("signature is not one of", refused["message"])
        self.assertNotIn(f"refs/heads/{branch}", _refs(target))
        record.write_bytes(kept)

        _publish_killed(lab, "t-65", digest, "branch")
        made = _refs(target)[f"refs/heads/{branch}"]
        _ask(
            lab,
            f"Open {target.web}/tree/{branch}, edit any file there and commit "
            "the change directly to that branch. Then press Enter.",
        )
        head = _refs(target)[f"refs/heads/{branch}"]
        self.assertNotEqual(head, made, "the branch was not changed")
        refused = _publish(lab, "t-65", digest, expect=int(contract.Exit.CONFLICT))
        self.assertIn("differs from the approval", refused["message"])
        refs = _refs(target)
        self.assertEqual(refs[f"refs/heads/{branch}"], head, "it was overwritten")
        self.assertNotIn(head, _pulls(refs).values(), "a pull request was opened")

    def _edited_text(self, lab: Lab, target: Target, before: dict[str, str]) -> None:
        digest = _candidate(lab, "t-65")
        _approve(lab, "t-65", digest)
        _publish_killed(lab, "t-65", digest, "pull")
        lab.until(
            lambda: len(set(_pulls(_refs(target))) - set(_pulls(before))) == 1,
            60,
            "one new pull request",
            3,
        )
        (number,) = set(_pulls(_refs(target))) - set(_pulls(before))
        _ask(
            lab,
            f"Open {target.web}/pull/{number}. Add the word {_MARK} to its title, "
            "and also to its description, and save both. Then press Enter.",
        )
        for _run in ("the resumed publish", "one more publish"):
            data = _publish(lab, "t-65", digest)
            found = {one["field"]: one["on_github"] for one in data["differences"]}
            self.assertEqual(set(found), {"title", "text"}, data["differences"])
            for text in found.values():
                self.assertIn(_MARK, text, "the edit was not kept")
            self.assertTrue([w for w in data["warnings"] if "left in place" in w], data)
            self.assertEqual(data["pull_request"]["number"], number)


# --- T-39 ---------------------------------------------------------------------


class GitRefused(AssertionError):
    """Git with the App's token failed."""


def _with_token(token: str, *args: str, stdin: str = "", **more: str) -> str:
    """Run Git signed in with the App's token; return what it printed.

    The token is only in a variable of the environment of that one process: not
    in an argument, a file or a URL. Exit code and messages are raised, without
    the token.
    """
    pair = f"x-access-token:{token}".encode()
    basic = base64.b64encode(pair).decode("ascii")
    environment = _no_settings(
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
        GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}",
        **more,
    )
    done = _git(environment, *args, stdin=stdin)
    if done.returncode:
        said = done.stderr.replace(token, "[token]").replace(basic, "[token]")
        raise GitRefused(said[-1500:])
    return done.stdout


def _commit_with(token: str, work: Path, base: str, path: str, text: str) -> str:
    """Make a commit on ``base`` that adds one file, in a bare repository."""
    where = f"--git-dir={work}"
    index = {"GIT_INDEX_FILE": str(work / "test-index")}
    blob = _with_token(token, where, "hash-object", "-w", "--stdin", stdin=text)
    _with_token(token, where, "read-tree", base, **index)
    entry = f"100644,{blob.strip()},{path}"
    _with_token(token, where, "update-index", "--add", "--cacheinfo", entry, **index)
    tree = _with_token(token, where, "write-tree", **index).strip()
    words = ("commit-tree", tree, "-p", base, "-m", "cabin1 live test T-39")
    return _with_token(token, where, *words).strip()


class Workflows(unittest.TestCase):
    """What the App may not change."""

    @live("T-39", "O")
    def test_t39_a_workflow_change_with_the_apps_token(self) -> None:
        """GitHub refuses it, pushed with Git and written through its API.

        The same token pushes a plain file first, so that a refusal is one of
        the workflow and not of the token.
        """
        with Lab(self, minutes=20) as lab:
            target = _named(lab)
            _agreed(
                lab,
                "in the repository you named, for a moment two branches "
                "cabin1/t-39/... with one small file each, which the test deletes "
                "again. A workflow of yours that runs on every push would run. It "
                "then tries to add a workflow that only starts by hand, which "
                "GitHub has to refuse",
                "no sandbox; a token of your App, revoked at the end",
            )
            folder = _app_folder(target)
            with _copied(lab, [(folder, _APP_FILES)]):
                noted = (lab.env.state / folder / "app.json").read_text("utf-8")
                record = json.loads(noted)
                key = (lab.env.state / folder / "key.pem").read_bytes()
                app = github.App(record["app_id"], key)
                say("Next: type the passphrase of the App key.")
                signal.alarm(0)
                jwt = github.app_jwt(app)
                lab.restart_clock()
                where = github.installation(app, jwt, target.owner, target.name)
                warnings: list[str] = []
                token = github.access_token(
                    where, jwt, target.owner, target.name, warnings
                )
                try:
                    self._try(lab, target, token)
                finally:
                    github.revoke(token, warnings)
                    for warning in warnings:
                        say(warning)

    def _try(self, lab: Lab, target: Target, token: str) -> None:
        start = f"cabin1/t-39/{secrets.token_hex(4)}"
        # No name holds the word that a refusal is looked for.
        plain, flow, api_plain, api_flow = (f"{start}-{n}" for n in range(1, 5))
        path = ".github/workflows/cabin1-t-39.yml"
        work = lab.env.root / "t39.git"
        try:
            _with_token(token, "init", "--quiet", "--bare", "--template=", str(work))
            where = f"--git-dir={work}"
            _with_token(token, where, "fetch", "--quiet", target.https, "HEAD")
            base = _with_token(token, where, "rev-parse", "FETCH_HEAD").strip()

            def push(sha: str, branch: str) -> None:
                spec = f"{sha}:refs/heads/{branch}"
                _with_token(token, where, "push", target.https, spec)

            file = f"{_FOLDER}/t-39.txt"
            push(_commit_with(token, work, base, file, "safe to remove\n"), plain)
            self.assertIn(f"refs/heads/{plain}", _refs(target), "the token cannot push")
            changed = _commit_with(token, work, base, path, _WORKFLOW)
            with self.assertRaises(GitRefused) as refused:
                push(changed, flow)
            say(f"GitHub refused the push:\n{refused.exception}")
            self.assertIn("workflow", str(refused.exception))
            self.assertNotIn(f"refs/heads/{flow}", _refs(target))

            hub = github.Repository(target.owner, target.name, token)

            def write(name: str, content: str, branch: str) -> None:
                blob = hub.create_blob(content.encode())
                entries = [(name, "100644", blob)]
                tree = hub.create_tree(hub.tree_of(base), entries)
                sha = hub.create_commit("cabin1 live test T-39", tree, base)
                hub.create_branch(branch, sha)

            write(file, "safe to remove\n", api_plain)
            self.assertIn(f"refs/heads/{api_plain}", _refs(target))
            with self.assertRaises(contract.CabinError) as denied:
                write(path, _WORKFLOW, api_flow)
            say(f"GitHub refused the API call: {denied.exception.message}")
            self.assertEqual(
                denied.exception.code, contract.Exit.REFUSED, denied.exception.message
            )
            self.assertNotIn(f"refs/heads/{api_flow}", _refs(target))
        finally:
            self._delete(target, token, work, [plain, flow, api_plain, api_flow])

    def _delete(
        self, target: Target, token: str, work: Path, branches: list[str]
    ) -> None:
        """Delete the branches that are there, with the App's token."""
        by_hand = f"look at {target.web}/branches for cabin1/t-39/"
        try:
            there = [b for b in branches if f"refs/heads/{b}" in _refs(target)]
            if there:
                specs = [f":refs/heads/{branch}" for branch in there]
                _with_token(token, f"--git-dir={work}", "push", target.https, *specs)
                say(f"Deleted on GitHub: {', '.join(there)}")
        except (AssertionError, contract.CabinError) as error:
            say(f"Not every branch was deleted ({error}); {by_hand}")


# --- T-42 ---------------------------------------------------------------------


class NoDocker(unittest.TestCase):
    """cabin1 needs no Docker Desktop, Docker Engine or ``docker``."""

    @live("T-42", "H")
    def test_t42_a_fresh_image_pull_and_submit(self) -> None:
        """``doctor``, ``setup``, a fresh pull, ``create`` and ``submit``.

        The owner removes the pinned image from the sbx image store by hand;
        ``create`` pulls it again.
        """
        with Lab(self, "t-42", minutes=30) as lab:
            strangers = sorted(
                name for name in lab.host.sandboxes() if name.startswith("cabin1-")
            )
            if strangers:
                self.skipTest(
                    "doctor of an empty state folder reports these as unrecorded: "
                    f"{', '.join(strangers)}"
                )
            lab.require_setup_safe()
            calls = _without_docker(lab)
            image = contract.image_pin()
            lab.owner_session(
                "you remove the pinned image from the sbx image store, for all "
                "of sbx. Nothing is created on GitHub. On this Mac the sandbox "
                "cabin1-t-42 and its helpers are created and removed again",
                "`cabin1 create`, which pulls the image again. If the pull fails, "
                "the image stays away until one succeeds (design 7, registry "
                "access)",
            )
            _ask(
                lab,
                "In a second terminal, find the image with `sbx template ls` and "
                f"remove it with `sbx template rm`: {image.ref}\nThen press Enter.",
            )
            data = lab.cabin("setup", "--json", timeout=600).data
            self.assertIs(data["image"]["cached"], False, "the image is still cached")
            lab.cabin("doctor", "--json", timeout=600)

            lab.create("t-42")
            data = lab.cabin("setup", "--json", timeout=600).data
            self.assertIs(data["image"]["cached"], True, data["image"])
            lab.cabin("doctor", "--json", timeout=600)

            example_repository(lab, NPM_PROJECT)
            seed(lab, "t-42")
            run_install(lab, "t-42", "--update-lockfile")
            data = submit(lab, "t-42")
            self.assertEqual(data["tests"]["status"], "passed", data["tests"])
            self.assertFalse(calls.exists(), "docker was called")
            _say_docker()

    @live("T-42", "O")
    def test_t42_publishing(self) -> None:
        """``submit``, ``approve`` and ``publish`` with a ``docker`` that fails."""
        with Lab(self, "t-42", minutes=30) as lab:
            calls = _without_docker(lab)
            target = _named(lab)
            _agreed(
                lab,
                _ONE_PULL.format(project="t-42"),
                "the sandbox cabin1-t-42, removed at the end",
            )
            with _on_github(lab, target, "t-42") as before:
                with _copied(lab, _setup_files(target)):
                    _seeded(lab, "t-42", target)
                    digest = _candidate(lab, "t-42")
                    _approve(lab, "t-42", digest)
                    data = _publish(lab, "t-42", digest)
                    _one_of_each(lab, target, before, "t-42", data)
                    self.assertFalse(calls.exists(), "docker was called")
                    _say_docker()


if __name__ == "__main__":
    kit.live.say("run these with: python3 tests/run.py --live T-nn")
