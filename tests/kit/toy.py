"""Small correct and broken commands, to show that the kit fails when it must."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess  # nosec B404  # calls the replaced sbx
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parents[1]))

from kit import guard  # noqa: E402  pylint: disable=wrong-import-position

from cabin1 import contract  # noqa: E402  pylint: disable=wrong-import-position

PROGRAM = Path(__file__).resolve()


def _state() -> Path:
    return contract.paths().root


@contextlib.contextmanager
def _lock(ctx: contract.Context, mode: int = fcntl.LOCK_EX) -> Iterator[int]:
    """A project lock as locks.py will offer it."""
    number = os.open(_state() / "toy.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        wait = ctx.args.get("wait")
        end = contract.Deadline.after(1 if wait is None else wait)
        while True:
            try:
                fcntl.flock(number, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if end.expired():
                    active: contract.Active = {
                        "id": "toy",
                        "command": "good",
                        "deadline": None,
                    }
                    raise contract.CabinError(
                        contract.Exit.CONFLICT,
                        "The toy project is busy.",
                        next=contract.ASK_OWNER,
                        active=active,
                    ) from None
                contract.clock().sleep(0.02)
        yield number
    finally:
        os.close(number)


def _sbx(*flags: str, close_fds: bool = True) -> None:
    try:
        subprocess.run(  # nosec B603 B607  # the replaced sbx, found on PATH
            ["sbx", "ls", "--json", *flags],
            env={"PATH": os.environ["PATH"]},
            capture_output=True,
            check=True,
            close_fds=close_fds,
        )
    except FileNotFoundError:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE, "sbx is missing.", next=contract.ASK_OWNER
        ) from None


def _write(name: str, value: Any) -> None:
    draft = _state() / "draft.tmp"
    draft.write_text(json.dumps(value), "utf-8")
    os.replace(draft, _state() / name)


def _work(
    ctx: contract.Context,
    flags: tuple[str, ...] = ("--no-input",),
    second: str = "second",
    mode: int = fcntl.LOCK_EX,
) -> None:
    with _lock(ctx, mode):
        ctx.step("first")
        _sbx(*flags)
        _write("out.json", {"done": True})
        if second:
            ctx.step(second)
    (_state() / "draft.tmp").unlink(missing_ok=True)


def _no_lock(ctx: contract.Context) -> None:
    ctx.step("first")
    _sbx("--no-input")
    _write("out.json", {"done": True})
    ctx.step("second")


def _inherit(ctx: contract.Context) -> None:
    with _lock(ctx) as number:
        os.set_inheritable(number, True)
        _sbx("--no-input", close_fds=False)


def _twice(ctx: contract.Context) -> None:
    with _lock(ctx):
        ctx.step("first")
        with open(_state() / "log.txt", "a", encoding="utf-8") as log:
            log.write("done\n")
        ctx.step("second")


def _recovering(good: bool) -> Callable[[contract.Context], None]:
    """Two writes with a marker; the recovery undoes a half done run."""

    def handler(ctx: contract.Context) -> None:
        marker, data = _state() / "open", _state() / "data.txt"
        with _lock(ctx):
            if marker.exists():
                if not good:
                    marker.unlink()
                ctx.step("undo")
                data.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
            ctx.step("first")
            marker.touch()
            with open(data, "a", encoding="utf-8") as handle:
                handle.write("line\n")
            ctx.step("second")
            marker.unlink()

    return handler


def _asks(*argv: str) -> Any:
    """Read from sbx with a time limit, as sbx.py will."""
    done = subprocess.run(  # nosec B603 B607  # the replaced sbx, found on PATH
        ["sbx", *argv, "--json", "--no-input"],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        check=True,
        timeout=2,
    )
    return json.loads(done.stdout)


def _guarded(_ctx: contract.Context) -> None:
    rules = _asks("policy", "ls")["rules"]
    if any(
        r["scope"] == "global"
        and r["resource_type"] == "network"
        and r["decision"] == "allow"
        for r in rules
    ):
        raise contract.CabinError(
            contract.Exit.REFUSED, "Global allow rule.", next=contract.ASK_OWNER
        )


def _waits(_ctx: contract.Context) -> None:
    try:
        _asks("ls")
    except subprocess.TimeoutExpired:
        raise contract.CabinError(
            contract.Exit.TEMPORARY,
            "sbx did not answer.",
            next=contract.ASK_OWNER,
            retryable=True,
            retry_after_s=5,
        ) from None


def _live_state(_ctx: contract.Context) -> dict[str, str]:
    try:
        _asks("ls")
    except subprocess.TimeoutExpired:
        return {"live": contract.LIVE_UNKNOWN}
    return {"live": "ok"}


def _background(_ctx: contract.Context) -> None:
    """Leave a process behind, as a command with a worker does."""
    script = "import sys, time; time.sleep(1); open(sys.argv[1], 'w').close()"
    # pylint: disable-next=consider-using-with  # left behind on purpose
    subprocess.Popen(  # nosec B603  # fixed command line
        [sys.executable, "-c", script, str(_state() / "late.txt")],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _refuse(code: contract.Exit, next_step: str) -> Callable[[Any], None]:
    def handler(ctx: contract.Context) -> None:
        raise contract.CabinError(code, "Refused by the toy.", next=next_step)

    return handler


def _project(strict: bool) -> Callable[[Any], None]:
    def handler(ctx: contract.Context) -> None:
        if strict and ctx.args["project"] != "t-1":
            raise contract.CabinError(
                contract.Exit.NOT_FOUND, "No project.", next=contract.ASK_OWNER
            )

    return handler


def _toy(name: str, handler: Any, **changes: Any) -> contract.Command:
    values: dict[str, Any] = {
        "name": name,
        "handler": handler,
        "lock": contract.Lock.EXCLUSIVE,
        "steps": ("first", "second"),
        "options": (),
        "example": (),
    }
    values.update(changes)
    return contract.Command(**values)


def _plain(name: str, handler: Any, **changes: Any) -> contract.Command:
    return _toy(name, handler, lock=contract.Lock.NONE, **changes)


_PROJECT = {
    "options": (contract.Option("--project", contract.Kind.PROJECT, required=True),),
    "example": ("--project", "t-1"),
}

REGISTRY = contract.Registry.of(
    [
        _toy("good", _work),
        _toy(
            "shared",
            lambda c: _work(c, mode=fcntl.LOCK_SH),
            lock=contract.Lock.SHARED,
        ),
        _toy("no-lock", _no_lock),
        _toy("no-input", lambda c: _work(c, flags=())),
        _toy("cloud", lambda c: _work(c, flags=("--no-input", "--cloud"))),
        _toy("inherit", _inherit),
        _toy("skip-step", lambda c: _work(c, second="")),
        _toy("renamed-step", lambda c: _work(c, second="secnod")),
        _toy("twice", _twice),
        _toy("recovers", _recovering(True), recovery_steps=("undo",)),
        _toy("bad-recovery", _recovering(False), recovery_steps=("undo",)),
        _plain(
            "time",
            lambda c: {
                "now": contract.clock().now(),
                "awake": contract.clock().awake(),
            },
        ),
        _plain("where", lambda c: {"state": str(_state())}),
        _plain(
            "peek-real",
            lambda c: (guard.real_state_root() / "config.json").read_text("utf-8"),
        ),
        _plain("real-sbx", lambda c: _sbx("--no-input")),
        _plain("quiet", lambda c: {}),
        _plain("ends-at-owner", _refuse(contract.Exit.REFUSED, contract.ASK_OWNER)),
        _plain("points-on", _refuse(contract.Exit.TEMPORARY, "cabin1 good")),
        _plain("loop-a", _refuse(contract.Exit.TEMPORARY, "cabin1 loop-b")),
        _plain("loop-b", _refuse(contract.Exit.TEMPORARY, "cabin1 loop-a")),
        _plain("strict", _project(True), needs_project=True, **_PROJECT),
        _plain("lax", _project(False), needs_project=True, **_PROJECT),
        _plain("owner", _refuse(contract.Exit.APPROVAL, contract.ASK_OWNER)),
        _plain("open-door", lambda c: {}),
        _plain("guarded", _guarded, uses_sandbox=True),
        _plain("unguarded", lambda c: {}, uses_sandbox=True),
        _plain("waits", _waits),
        _plain("status", _live_state, needs_sbx=False),
        _plain("background", _background),
    ]
)

if __name__ == "__main__":
    sys.exit(contract.main(sys.argv[1:], registry=REGISTRY))
