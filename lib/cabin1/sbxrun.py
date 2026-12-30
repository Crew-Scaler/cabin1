"""How one ``sbx`` process is run (unit C3); ``cabin1.sbx`` decides what to run.

The process gets a clean environment, no inherited descriptor other than its
standard streams, and a time limit that sends SIGTERM and then SIGKILL. What it
writes is kept up to a size.
"""

from __future__ import annotations

import contextlib
import os
import pwd
import selectors
import shutil
import subprocess  # nosec B404  # sbx with fixed arguments, never a shell
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Any, BinaryIO

from cabin1 import contract

_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_CHUNK = 64 * 1024
_POLL_S = 0.02
# How long output is still read after sbx ended: a daemon that it started may
# keep the pipes open.
_DRAIN_S = 0.5


class Keep:
    """The beginning and the end of a stream of any length."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, data: bytes) -> None:
        """Add what was read."""
        self.total += len(data)
        room = max(0, self.limit // 2 - len(self.head))
        self.head += data[:room]
        self.tail += data[room:]
        excess = len(self.tail) - (self.limit - self.limit // 2)
        if excess > 0:
            del self.tail[:excess]

    @property
    def cut(self) -> bool:
        """Whether something was left out."""
        return self.total > self.limit

    def value(self) -> bytes:
        """Return what was kept, with a note in place of what was cut."""
        note = b""
        if self.cut:
            note = f"\n[... {self.total - self.limit} bytes cut ...]\n".encode()
        return bytes(self.head) + note + bytes(self.tail)


@dataclass(frozen=True)
class Outcome:
    """The end of one ``sbx`` process."""

    code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool
    truncated: bool

    @property
    def ok(self) -> bool:
        """Whether it ended well and in time."""
        return self.code == 0 and not self.timed_out

    @property
    def errors(self) -> str:
        """What was written to stderr."""
        return self.stderr.decode("utf-8", "replace")

    def missing(self, name: str) -> bool:
        """Whether sbx said that this sandbox does not exist."""
        return self.code != 0 and f"sandbox '{name}' not found" in self.errors


class TooMuch(contract.CabinError):
    """sbx wrote more than a ``Capped`` file takes; the call was ended."""

    def __init__(self, limit: int) -> None:
        super().__init__(
            contract.Exit.REFUSED,
            f"sbx sent more than {limit} bytes.",
            next=contract.ASK_OWNER,
        )


class Capped:
    """A file that takes at most ``limit`` bytes of what sbx writes.

    sbx writes into a pipe, so the count is made here and the file never holds
    more. ``fileno`` is that of the file, for a runner that writes to it
    directly, as the tests do; what it writes is not counted.
    """

    def __init__(self, file: BinaryIO, limit: int) -> None:
        self.file = file
        self.limit = limit
        self.total = 0

    def write(self, data: bytes) -> int:
        """Write what still fits; raise ``TooMuch`` for more."""
        self.total += len(data)
        if self.total > self.limit:
            raise TooMuch(self.limit)
        return self.file.write(data)

    def fileno(self) -> int:
        """Return the descriptor of the file."""
        return self.file.fileno()


def _descriptor(stream: IO[bytes]) -> int | None:
    try:
        return stream.fileno()
    except (AttributeError, OSError):
        return None


def feed(stdin: bytes | BinaryIO | None) -> tuple[int, Iterator[bytes]]:
    """Return what the process gets as stdin and what has to be written to it."""
    if stdin is None:
        return subprocess.DEVNULL, iter(())
    if isinstance(stdin, bytes):
        return subprocess.PIPE, iter((stdin,))
    number = _descriptor(stdin)
    if number is None:
        return subprocess.PIPE, iter(lambda: stdin.read(_CHUNK), b"")
    with contextlib.suppress(OSError):
        if stdin.seekable():
            # A buffered file may have read ahead of its position.
            os.lseek(number, stdin.tell(), os.SEEK_SET)
    return number, iter(())


class _Pipes:
    """Feed and read the pipes of a process without blocking."""

    def __init__(self, ready: selectors.BaseSelector, source: Iterator[bytes]) -> None:
        self.ready = ready
        self.source = source
        self.pending = memoryview(b"")

    def read_from(self, pipe: IO[bytes], sink: Callable[[bytes], object]) -> None:
        """Pass what arrives on a pipe to ``sink``."""
        os.set_blocking(pipe.fileno(), False)
        self.ready.register(pipe, selectors.EVENT_READ, sink)

    def write_to(self, pipe: IO[bytes]) -> None:
        """Write the source to a pipe, then close it."""
        os.set_blocking(pipe.fileno(), False)
        self.ready.register(pipe, selectors.EVENT_WRITE, None)

    def turn(self) -> None:
        """Wait a moment and move what can be moved."""
        if not self.ready.get_map():
            time.sleep(_POLL_S)
            return
        for key, _ in self.ready.select(_POLL_S):
            pipe: Any = key.fileobj
            if key.data is None:
                self._write(pipe)
                continue
            data = os.read(key.fd, _CHUNK)
            if data:
                key.data(data)
            else:
                self.ready.unregister(pipe)

    def _write(self, pipe: IO[bytes]) -> None:
        if not self.pending:
            self.pending = memoryview(next(self.source, b""))
        if self.pending:
            try:
                sent = os.write(pipe.fileno(), self.pending[:_CHUNK])
            except BlockingIOError:
                return
            except BrokenPipeError:
                pass  # the command did not read all of it
            else:
                self.pending = self.pending[sent:]
                return
        self.ready.unregister(pipe)
        pipe.close()


def _follow(
    process: subprocess.Popen[bytes], pipes: _Pipes, limit_s: float, kill_after_s: int
) -> bool:
    """Run a process to its end within the limit; True if the limit ended it."""
    deadline = contract.Deadline.after(limit_s)
    kill_at: contract.Deadline | None = None
    drained: contract.Deadline | None = None
    while True:
        if process.poll() is None:
            if kill_at is None:
                if deadline.expired():
                    process.terminate()
                    kill_at = contract.Deadline.after(kill_after_s)
            elif kill_at.expired():
                process.kill()
        elif drained is None:
            drained = contract.Deadline.after(_DRAIN_S)
        if drained and (not pipes.ready.get_map() or drained.expired()):
            return kill_at is not None
        pipes.turn()


def _end(process: subprocess.Popen[bytes], kill_after_s: int) -> None:
    """Send SIGTERM; the caller sends SIGKILL if that did not end it in time."""
    process.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(kill_after_s)


def communicate(
    process: subprocess.Popen[bytes],
    source: Iterator[bytes],
    sinks: Sequence[Callable[[bytes], object]],
    limit_s: float,
    kill_after_s: int,
) -> bool:
    """Feed and read a process to its end; True if the limit ended it.

    ``sinks`` take what arrives on the pipes of stdout and stderr.
    """
    with process, selectors.DefaultSelector() as ready:
        pipes = _Pipes(ready, source)
        try:
            if process.stdin:
                pipes.write_to(process.stdin)
            for pipe, sink in zip((process.stdout, process.stderr), sinks):
                if pipe:
                    pipes.read_from(pipe, sink)
            return _follow(process, pipes, limit_s, kill_after_s)
        except TooMuch:
            _end(process, kill_after_s)
            raise
        finally:
            if process.poll() is None:
                process.kill()


def _program() -> str:
    """Find sbx in the absolute folders of PATH."""
    folders = os.environ.get("PATH", "").split(os.pathsep)
    path = os.pathsep.join(f for f in folders if os.path.isabs(f))
    found = shutil.which("sbx", path=path)
    if found is None:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            "sbx is not installed or not on PATH.",
            next="cabin1 setup --json",
        )
    return found


def _environment(program: str, extra: Mapping[str, str]) -> dict[str, str]:
    """Return the minimal environment of an sbx call (design section 9)."""
    user = pwd.getpwuid(os.getuid())
    environment = {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": f"{os.path.dirname(program)}:{_SYSTEM_PATH}",
        "LANG": "en_US.UTF-8",
        **extra,
    }
    if "TMPDIR" in os.environ:
        environment["TMPDIR"] = os.environ["TMPDIR"]
    return environment


def popen(
    args: Sequence[str],
    stdin: int,
    stdout: int,
    stderr: int,
    extra: Mapping[str, str],
) -> subprocess.Popen[bytes]:
    """Start sbx with these descriptors, or pipes, and nothing else open."""
    program = _program()
    try:
        return subprocess.Popen(  # nosec B603  # sbx, checked arguments
            [program, *args],
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=_environment(program, extra),
            cwd="/",
        )
    except OSError as error:
        raise contract.CabinError(
            contract.Exit.PREREQUISITE,
            f"sbx could not be started: {error.strerror}.",
            next="cabin1 setup --json",
        ) from error


def output(
    stream: BinaryIO | None, keep: Keep
) -> tuple[int, Callable[[bytes], object]]:
    """Return what the process gets as stdout and what takes what a pipe gives."""
    if stream is None:
        return subprocess.PIPE, keep.add
    if isinstance(stream, Capped):
        return subprocess.PIPE, stream.write
    number = _descriptor(stream)
    if number is None:
        return subprocess.PIPE, stream.write
    stream.flush()
    return number, keep.add  # there is no pipe, so nothing arrives
