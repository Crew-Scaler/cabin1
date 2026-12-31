"""The tests for every command, as functions of its ``Command`` description."""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import functools
import io
import json
import shutil
import subprocess  # nosec B404  # git, for the example repository
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kit import REPO, jsoncheck, processes, snapshot
from kit.env import TEST_STATE, Env, Result

from cabin1 import contract

__all__ = ["ALWAYS_WORK", "PROJECT", "REPO", "SHORT_LIMITS"]

PROJECT = "t-1"
ALWAYS_WORK = ("doctor", "status", "job", "stop")
# Owner configuration for an sbx that does not answer: shorter limits only.
SHORT_LIMITS = {
    "lock_wait_s": 1,
    "sbx_timeout_s": 2,
    "sbx_kill_after_s": 1,
    "sbx_retry_wait_s": 0,
    "create_timeout_s": 2,
    "probe_timeout_s": 2,
    "stop_timeout_s": 2,
}
_BAD = {
    contract.Kind.PROJECT: "Bad.Name",
    contract.Kind.ID: "../x",
    contract.Kind.INT: "x",
}


def project_record(
    name: str, ident: str | None, /, **changes: Any
) -> contract.ProjectRecord:
    """Return a complete record of a sandbox with the default limits."""
    record = contract.ProjectRecord(
        format=contract.FORMAT,
        project=name,
        sandbox=contract.sandbox_name(name),
        sandbox_id=ident,
        created_at=contract.timestamp(),
        image_digest=contract.image_pin().digest,
        cpus=2,
        memory_gib=4,
        disk_gib=20,
        stuck=None,
        seed=None,
        last_install=None,
        last_submit=None,
    )
    record.update(changes)  # type: ignore[typeddict-item]
    return record


def release_data(folder: Path, digest: str = "", earlier: tuple[str, ...] = ()) -> None:
    """Copy the data files of the release, with another ``images.lock``."""
    shutil.copytree(REPO / "share", folder, dirs_exist_ok=True)
    path = folder / "images.lock"
    data = json.loads(path.read_text("utf-8"))
    image = data["images"]["shell"]
    image["digest"] = digest or image["digest"]
    image["earlier"] = list(earlier)
    path.write_text(json.dumps(data), "utf-8")


@functools.cache
def _example_repository() -> Path:
    """Return a small repository, one for each test process.

    Its path is in ``repos.json`` and so in the fingerprint; two runs that are
    compared have to see the same one.
    """
    TEST_STATE.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=TEST_STATE))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    (folder / "README.md").write_text("example\n", "utf-8")
    fixed = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(folder),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
    }
    for words in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "one"]):
        subprocess.run(  # nosec B603 B607  # git of macOS, fixed arguments
            ["git", *words], cwd=folder, env=fixed, check=True, timeout=60
        )
    return folder


def _approve_example_repository(env: Env) -> None:
    """Approve the repository ``demo`` that the example of ``seed`` names."""
    env.owner_present = True
    try:
        url = str(_example_repository())
        result = env.run("repo", "add", "--repo", "demo", "--url", url)
    finally:
        env.owner_present = False
    # 5: a test approved its own ``demo`` already, which then stands.
    if result.code not in (0, 5):
        raise AssertionError(f"repo add failed: {result.stdout}{result.stderr}")
    env.clear_trace()


def seed_example_project(env: Env) -> None:
    """Seed the project that the example of ``submit`` names, once."""
    record = env.state / "projects" / PROJECT / "project.json"
    if not record.exists() or json.loads(record.read_text("utf-8"))["seed"]:
        return
    _approve_example_repository(env)
    result = env.run("seed", "--project", PROJECT, "--repo", "demo")
    if result.code != 0:
        raise AssertionError(f"seed failed: {result.stdout}{result.stderr}")
    # The replaced sbx has no files: the export of submit gets an empty archive.
    env.fake.on("exec", contains="cabin1-submit-export", stdout="\0" * 10240)
    env.clear_trace()


def example_argv(env: Env, command: contract.Command) -> list[str]:
    """Return the example command line of a command."""
    (env.tmp / "in.txt").write_text("in\n", "utf-8")
    if command.name == "cp":
        # cp reads only what is in the host staging folder of the project.
        staging = contract.StatePaths(env.state).staging(PROJECT)
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        (staging / "in.txt").write_text("in\n", "utf-8")
    if command.name == "seed":
        _approve_example_repository(env)
    if command.name == "submit":
        seed_example_project(env)
    words = command.name.split() + ([command.flag] if command.flag else [])
    return words + [a.replace("{tmp}", str(env.tmp)) for a in command.example]


def _split(argv: list[str]) -> tuple[list[str], list[str]]:
    at = argv.index("--") if "--" in argv else len(argv)
    return argv[:at], argv[at:]


def _without(head: list[str], option: contract.Option) -> list[str]:
    at = head.index(option.flag)
    size = 1 if option.kind is contract.Kind.SWITCH else 2
    return head[:at] + head[at + size :]


def invalid_cases(command: contract.Command, env: Env | None = None) -> list[list[str]]:
    """Return command lines that must give exit code 2."""
    words = command.name.split() + ([command.flag] if command.flag else [])
    tmp = str(env.tmp) if env else "tmp"
    example = words + [a.replace("{tmp}", tmp) for a in command.example]
    head, tail = _split(example)
    cases = [head + ["--no-such-option"] + tail]
    for option in command.options:
        if option.required:
            cases.append(_without(head, option) + tail)
        if option.kind in _BAD:
            cases.append(head + [option.flag, _BAD[option.kind]] + tail)
    if command.argv:
        cases += [head, head + ["--"]]
    else:
        cases.append(head + ["--", "x"])
    return cases


def _object(env: Env, result: Result, code: int) -> None:
    data = jsoncheck.check(result.stdout, result.code, env.registry)
    if result.code != code:
        raise AssertionError(f"expected exit code {code}: {data}")


def _expect(env: Env, result: Result, code: int) -> None:
    """Check exit code and JSON, then follow ``next``."""
    _object(env, result, code)
    jsoncheck.follow_next(env, result)


def check_invalid_input(env: Env, command: contract.Command) -> None:
    """Every invalid command line gives 2 and changes nothing (T-25)."""
    for argv in invalid_cases(command, env):
        result = env.run(*argv)
        _expect(env, result, contract.Exit.INVALID)
        if result.data["changed"] != "no":
            raise AssertionError(f"{argv}: invalid input changed something")


def check_unexpected_error(env: Env, command: contract.Command) -> None:
    """An exception in the handler gives 1 and one object."""

    def boom(ctx: contract.Context) -> None:
        raise RuntimeError("boom")

    broken = dataclasses.replace(command, handler=boom)
    registry = contract.Registry.of([broken])
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()):
        code = contract.main(example_argv(env, command), registry=registry, out=out)
    data = jsoncheck.check(out.getvalue(), code)
    if (code, data["changed"]) != (contract.Exit.ERROR, "no"):
        raise AssertionError(f"expected exit code 1: {data}")


def make_project(env: Env) -> None:
    """Create the project that the examples use."""
    result = env.run("create", "--project", PROJECT)
    if result.code != 0:
        raise AssertionError(f"create failed: {result.stdout}")


def check_owner_only(env: Env, command: contract.Command) -> None:
    """An agent, without a terminal, gets 9 and nothing changes (T-24)."""
    before = snapshot.Snapshot.take(env.fake)
    result = env.run(*example_argv(env, command))
    _expect(env, result, contract.Exit.APPROVAL)
    if result.data["changed"] != "no":
        raise AssertionError("a refused owner command changed something")
    before.assert_same(snapshot.Snapshot.take(env.fake))


def check_missing_sbx(env: Env, command: contract.Command) -> None:
    """Without sbx the command gives 3."""
    if command.needs_project:
        make_project(env)
    result = env.run(*example_argv(env, command), no_sbx=True)
    _object(env, result, contract.Exit.PREREQUISITE)


def check_unknown_project(env: Env, command: contract.Command) -> None:
    """A project that does not exist gives 4."""
    argv = ["t-none" if a == PROJECT else a for a in example_argv(env, command)]
    if "t-none" not in argv:
        raise AssertionError(f"the example of {command.label} names no project")
    _expect(env, env.run(*argv), contract.Exit.NOT_FOUND)


def check_blocked_host(env: Env, command: contract.Command) -> None:
    """With a global allow rule, sandbox use gives 8; the rest still works."""
    env.fake.add_rule(None, "example.com:443")
    result = env.run(*example_argv(env, command))
    if command.uses_sandbox:
        _expect(env, result, contract.Exit.REFUSED)
    elif command.name == "doctor":
        if result.code not in (0, contract.Exit.REFUSED):
            raise AssertionError(f"doctor does not report: {result.stdout}")
        _object(env, result, result.code)
    else:
        _expect(env, result, contract.Exit.OK)


def check_unreachable_sbx(env: Env, command: contract.Command) -> None:
    """An sbx that hangs gives 10; status says the live state is unknown."""
    config = {"format": contract.FORMAT, "limits": SHORT_LIMITS}
    (env.state / "config.json").write_text(json.dumps(config), "utf-8")
    env.fake.on("*", hang=True)
    result = env.run(*example_argv(env, command), timeout=120)
    if command.name == "status":
        _object(env, result, contract.Exit.OK)
        if result.data["live"] != contract.LIVE_UNKNOWN:
            raise AssertionError(f"status hides that sbx does not answer: {result}")
    elif command.name == "stop" and result.code == contract.Exit.REFUSED:
        # sbx stop did not finish: the sandbox is stuck (design section 11).
        _object(env, result, contract.Exit.REFUSED)
    else:
        _object(env, result, contract.Exit.TEMPORARY)


def check_pair(env: Env, first: contract.Command, second: contract.Command) -> None:
    """Run two commands at once and compare with the table of section 11."""
    one, two = example_argv(env, first), example_argv(env, second)
    if second.waits:
        head, tail = _split(two)
        two = head + ["--wait", "0"] + tail
    if contract.can_run_together(first.lock, second.lock):
        processes.check_alongside(env, one, first.steps[0], two)
    else:
        processes.check_excluded(env, one, first.steps[0], two)


def check_command_interruption(
    make_env: Callable[[], Env], command: contract.Command
) -> None:
    """Common test 4 for one command."""
    processes.check_interruption(
        make_env,
        lambda env: example_argv(env, command),
        command.steps,
        recovery_steps=command.recovery_steps,
        unrepeatable=command.unrepeatable,
    )
