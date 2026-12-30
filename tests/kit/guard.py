"""Keep tests away from the real sbx, the real state folder and the network.

An audit hook sees every program start, file access and connection of the
process, also of code that catches errors. Child processes of cabin1 under test
install it through ``kit/hook/sitecustomize.py``. It guards against mistakes,
not against code that sets out to get around it.
"""

from __future__ import annotations

import os
import pwd
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

FAKE_MARKER = "cabin1-fake-sbx"
_LOCAL = ("127.0.0.1", "::1", "localhost", b"127.0.0.1", b"::1", b"localhost")
_FILE_EVENTS = (
    "open os.mkdir os.rename os.remove os.rmdir os.listdir os.scandir os.chmod"
).split()
_STATE = {"installed": False, "live": False, "root": ""}


class Refused(RuntimeError):
    """A test tried to reach something it must not reach."""


def real_state_root() -> Path:
    """The state folder that no test may touch (independent of the product)."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "cabin1"


def allow_live_sbx() -> None:
    """For a live test that the runner was asked to run."""
    _STATE["live"] = True


def installed() -> bool:
    """Tell whether the guard is active in this process."""
    return bool(_STATE["installed"])


def _check_path(path: Any) -> None:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return
    full = os.path.abspath(os.fsdecode(path))
    root = str(_STATE["root"])
    if full == root or full.startswith(root + os.sep):
        raise Refused(f"test kit: the real state folder must not be used: {full}")


def _check_program(program: Any, env: Mapping[Any, Any] | None) -> None:
    """Refuse a program called sbx that is not the replaced one."""
    if _STATE["live"]:
        return
    name = os.fsdecode(program)
    if os.sep not in name:
        if name != "sbx":
            return
        table = {
            os.fsdecode(k): os.fsdecode(v)
            for k, v in (os.environ if env is None else env).items()
        }
        found = shutil.which(name, path=table.get("PATH", os.defpath))
        if found is None:
            return
        name = found
    if "sbx" not in (os.path.basename(name), os.path.basename(os.path.realpath(name))):
        return
    try:
        with open(name, "rb") as handle:
            head = handle.read(512)
    except OSError:
        return
    if FAKE_MARKER.encode() not in head:
        raise Refused(f"test kit: the real sbx must not be reached: {name}")


def _check_shell(command: Any) -> None:
    text = os.fsdecode(command)
    if not _STATE["live"] and re.search(r"(^|[\s;&|(/])sbx([\s;&|)]|$)", text):
        raise Refused("test kit: a shell command must not run sbx")


def _check_popen(args: tuple[Any, ...]) -> None:
    program, argv, env = args[0], args[1], args[3]
    _check_program(program, env)
    words = [argv] if isinstance(argv, (str, bytes)) else list(argv)
    shell = os.path.basename(os.fsdecode(program)) in ("sh", "bash", "zsh")
    if shell and len(words) > 2 and os.fsdecode(words[1]) == "-c":
        _check_shell(words[2])


def _check_network(host: Any) -> None:
    if host not in (None, "", *_LOCAL) and not _STATE["live"]:
        raise Refused(f"test kit: no network: {host}")


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if event in _FILE_EVENTS:
        for value in args[:2] if event == "os.rename" else args[:1]:
            _check_path(value)
    elif event == "subprocess.Popen":
        _check_popen(args)
    elif event in ("os.exec", "os.posix_spawn"):
        _check_program(args[0], args[2])
    elif event == "os.spawn":
        _check_program(args[1], args[3])
    elif event == "os.system":
        _check_shell(args[0])
    elif event == "socket.connect" and isinstance(args[1], tuple):
        _check_network(args[1][0])
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        _check_network(args[0])


def install() -> None:
    """Install the guard once; it cannot be removed."""
    if not _STATE["installed"]:
        _STATE["root"] = str(real_state_root())
        sys.addaudithook(_hook)
        _STATE["installed"] = True
