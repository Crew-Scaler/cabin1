"""The output files of a ``run`` job, never longer than the limit (unit C4).

``sbx`` writes into pipes and the worker writes what arrives into the files, so a
file is within ``job_output_max_bytes`` at every moment, however the job or its
worker ends. Once a stream passes the limit, its file holds the beginning, a note
and the end, and a mark beside the job record says that something was cut. The
end is written again when the streams pause, and every second while they do not,
so that a killed worker leaves a recent one.
"""

from __future__ import annotations

import os
import selectors
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO

_CHUNK = 64 * 1024
_POLL_S = 0.05
# How old the end of a cut file may get while its stream does not pause.
_FLUSH_S = 1.0
# How long what is in the pipes is still read after the session ended.
_DRAIN_S = 0.5
# How long ``started`` waits at most for what was written to arrive.
_SETTLE_S = 1.0
_NOTE = "\n[... {} bytes cut ...]\n"
# The room of the note, for any number of bytes.
_NOTE_BYTES = len(_NOTE.format(10**20))


def _write_at(number: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        done = os.pwrite(number, view, offset)
        view, offset = view[done:], offset + done


def _read_at(number: int, size: int, offset: int) -> bytes:
    found = bytearray()
    while len(found) < size:
        data = os.pread(number, size - len(found), offset + len(found))
        if not data:
            raise OSError(f"an output file ends after {offset + len(found)} bytes")
        found += data
    return bytes(found)


# pylint: disable-next=too-many-instance-attributes  # one stream and its layout
class _File:
    """One output file that keeps the beginning and the end of its stream."""

    def __init__(self, path: Path, limit: int, mark: Path) -> None:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
        self.number = os.open(path, flags, 0o600)
        self.name = path.suffix.lstrip(".")
        self.limit = limit
        self.mark = mark
        self.total = 0
        noted = limit > 2 * _NOTE_BYTES
        self.head = limit // 2
        self.kept = limit - self.head - (_NOTE_BYTES if noted else 0)
        self.noted = noted
        self.tail: bytearray | None = None  # the end, once the limit is passed
        self.stale = False  # the file does not have the latest end yet

    def add(self, data: bytes) -> None:
        """Take what arrived."""
        before = self.total
        self.total += len(data)
        if self.tail is not None:
            self.tail += data
            del self.tail[: max(0, len(self.tail) - self.kept)]
            self.stale = True
        elif self.total <= self.limit:
            _write_at(self.number, data, before)
        else:
            self.mark.touch(mode=0o600)  # first, in case the worker is killed
            if before < self.head:
                _write_at(self.number, data[: self.head - before], before)
            earlier = max(0, self.kept - len(data))
            old = _read_at(self.number, earlier, before - earlier)
            self.tail = bytearray((old + data)[-self.kept :])
            self._write_end()

    def _write_end(self) -> None:
        """Put the note and the end behind the beginning."""
        tail = bytes(self.tail or b"")
        note = b""
        if self.noted:
            note = _NOTE.format(self.total - self.head - len(tail)).encode()
        _write_at(self.number, note + tail, self.head)
        os.ftruncate(self.number, self.head + len(note) + len(tail))
        self.stale = False

    def flush(self) -> None:
        """Bring the end of a cut file up to date."""
        if self.stale:
            self._write_end()

    def close(self) -> None:
        """Write the final end of a cut stream and close the file."""
        try:
            self.flush()
        finally:
            os.close(self.number)


# pylint: disable-next=too-many-instance-attributes  # pipes, thread and state
class Output:
    """The output files of one job and the pipes that feed them.

    ``writers`` are what ``sbx`` gets as stdout and stderr. ``error`` is why a
    file could not be written, if it could not.
    """

    def __init__(self, paths: Sequence[Path], limit: int, mark: Path) -> None:
        self.error: BaseException | None = None
        self.limit = limit
        self._files = [_File(path, limit, mark) for path in paths]
        ends = [os.pipe() for _ in self._files]
        self._readers = [reader for reader, _ in ends]
        self.writers: list[BinaryIO] = [os.fdopen(writer, "wb") for _, writer in ends]
        self._closing = threading.Event()
        self._quiet = 0  # turns in which nothing had arrived
        self._open = True
        self._thread = threading.Thread(target=self._copy, daemon=True)
        self._thread.start()

    @property
    def cut(self) -> str | None:
        """The name of a stream that passed the limit, if one did."""
        return next((f.name for f in self._files if f.tail is not None), None)

    def started(self) -> None:
        """Keep only the writers of ``sbx``; take what is in the pipes already."""
        for writer in self.writers:
            writer.close()
        quiet = self._quiet
        end = time.monotonic() + _SETTLE_S
        # The second quiet turn started after the first, so after this call.
        while (
            self._thread.is_alive()
            and self._quiet < quiet + 2
            and time.monotonic() < end
        ):
            time.sleep(0.01)

    def _copy(self) -> None:
        """Move what arrives to the files until the pipes end."""
        try:
            with selectors.DefaultSelector() as ready:
                for number, file in zip(self._readers, self._files):
                    ready.register(number, selectors.EVENT_READ, file)
                end: float | None = None
                due = time.monotonic() + _FLUSH_S
                while ready.get_map():
                    events = ready.select(_POLL_S)
                    for key, _ in events:
                        data = os.read(key.fd, _CHUNK)
                        if data:
                            key.data.add(data)
                        else:
                            ready.unregister(key.fd)
                    if not events or time.monotonic() >= due:
                        for file in self._files:
                            file.flush()
                        due = time.monotonic() + _FLUSH_S
                    if not events:
                        self._quiet += 1  # only after the files are up to date
                    if self._closing.is_set():
                        end = end or time.monotonic() + _DRAIN_S
                        if not events or time.monotonic() > end:
                            break
                for file in self._files:  # the pipes ended without a pause
                    file.flush()
        except BaseException as error:  # pylint: disable=broad-exception-caught
            self.error = error  # the worker ends the job and records why

    def close(self) -> str | None:
        """Finish the files; return the name of a stream that was cut.

        Call this after the session ended. It can be called again.
        """
        if self._open:
            self._open = False
            for writer in self.writers:
                writer.close()
            self._closing.set()
            self._thread.join()
            for number in self._readers:
                os.close(number)
            for file in self._files:
                try:
                    file.close()
                except OSError as error:
                    self.error = self.error or error
        return self.cut
