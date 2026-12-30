"""The stop runner and the two-process runner."""

from __future__ import annotations

import signal
import subprocess  # nosec B404  # runs cabin1 under test
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kit.env import Env, Result


class Running:
    """A cabin1 process that may wait at a step."""

    def __init__(
        self, args: list[str], env: dict[str, str], cwd: Path, folder: Path
    ) -> None:
        self.folder = folder
        # pylint: disable-next=consider-using-with  # ended by finish or kill
        self.popen = subprocess.Popen(  # nosec B603  # cabin1 under test
            args,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_until_paused(self, timeout: float = 30.0) -> None:
        """Wait until the process is at its pause step."""
        end = time.monotonic() + timeout
        while not (self.folder / "paused").exists():
            if self.popen.poll() is not None or time.monotonic() > end:
                raise AssertionError("the command did not reach the step to pause at")
            time.sleep(0.02)

    def release(self) -> None:
        """Let the process go on."""
        (self.folder / "release").touch()

    def finish(self, timeout: float = 60.0) -> Result:
        """Wait for the end."""
        from kit.env import Result  # pylint: disable=import-outside-toplevel

        out, err = self.popen.communicate(timeout=timeout)
        return Result(self.popen.returncode, out, err)

    def kill(self) -> None:
        """End the process, if this test left it running."""
        if self.popen.poll() is None:
            self.popen.kill()
            self.popen.communicate(timeout=30)


def _steps(env: Env) -> list[str]:
    return list(dict.fromkeys(env.steps_reached()))


def _stop(env: Env, argv: Sequence[str], step: str) -> None:
    """Run until ``kill -9`` at the step."""
    env.clear_trace()
    result = env.run(*argv, stop_at=step)
    env.settle()
    if not env.killed.exists() or env.killed.read_text("utf-8") != step:
        raise AssertionError(
            f"step {step!r} was not reached; exit {result.code}: {result.stdout}"
        )


def _repeat(env: Env, argv: Sequence[str], expected: object, where: str) -> None:
    env.clear_trace()
    result = env.run(*argv)
    env.settle()
    if result.code != 0:
        raise AssertionError(f"after {where} the repeat failed: {result.stdout}")
    if env.fingerprint() != expected:
        raise AssertionError(
            f"after {where} the result differs from an uninterrupted run:\n"
            f"{env.fingerprint()}\nexpected:\n{expected}"
        )


def check_interruption(
    make_env: Callable[[], Env],
    argv: Sequence[str] | Callable[[Env], Sequence[str]],
    steps: Sequence[str],
    *,
    recovery_steps: Sequence[str] = (),
    unrepeatable: Sequence[str] = (),
) -> None:
    """Stop at every step, repeat, compare; stop the recovery as well.

    ``make_env`` returns a fresh environment with the preconditions met.
    """

    def command(env: Env) -> Sequence[str]:
        return argv(env) if callable(argv) else argv

    reference = make_env()
    reference.clear_trace()
    result = reference.run(*command(reference))
    reference.settle()
    if result.code != 0:
        raise AssertionError(f"the uninterrupted run failed: {result.stdout}")
    if _steps(reference) != list(steps):
        raise AssertionError(
            f"the step sequence {_steps(reference)} is not the declared {list(steps)}"
        )
    expected = reference.fingerprint()
    for step in steps:
        env = make_env()
        _stop(env, command(env), step)
        if step in unrepeatable:
            env.clear_trace()
            again = env.run(*command(env))
            if again.code == 0 or again.data["next"] != "ask_owner":
                raise AssertionError(f"after {step!r} the owner was not asked")
            continue
        _repeat(env, command(env), expected, f"a stop at {step!r}")
        for recovery in [s for s in _steps(env) if s in recovery_steps]:
            other = make_env()
            _stop(other, command(other), step)
            _stop(other, command(other), recovery)
            _repeat(other, command(other), expected, f"stops at {step!r}, {recovery!r}")


def _pair(
    env: Env, first: Sequence[str], step: str, second: Sequence[str]
) -> tuple[Result, Result]:
    """Run ``second`` while ``first`` waits at ``step``."""
    running = env.start(*first, pause_at=step)
    running.wait_until_paused()
    result = env.run(*second)
    running.release()
    return running.finish(), result


def check_excluded(
    env: Env, first: Sequence[str], step: str, second: Sequence[str]
) -> None:
    """The second command is refused with exit code 5 and ``active``."""
    done, result = _pair(env, first, step, second)
    if result.code != 5 or not result.data.get("active"):
        raise AssertionError(
            f"{list(second)} was not excluded by {list(first)}: {result.stdout}"
        )
    if done.code not in (0, -signal.SIGKILL):
        raise AssertionError(f"the first command failed: {done.stdout}")


def check_alongside(
    env: Env, first: Sequence[str], step: str, second: Sequence[str]
) -> None:
    """The second command runs while the first one is still working."""
    done, result = _pair(env, first, step, second)
    if result.code in (1, 5):
        raise AssertionError(
            f"{list(second)} could not run beside {list(first)}: {result.stdout}"
        )
    if done.code != 0:
        raise AssertionError(f"the first command failed: {done.stdout}")
