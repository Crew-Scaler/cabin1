"""Owner presence check (unit D1, design 13, decision D-2).

The approval key is a Secure Enclave key with Touch ID. macOS's own
``ssh-keygen`` signs with it through ``ssh-keychain.dylib``. The owner keeps
two files in the state folder: the key handle ``approval-key`` and the public
key ``approval-key.pub``, as ``ssh-keygen -K`` writes them.

``require`` is what an owner-only command calls before it changes anything: it
has the owner sign a new random text and checks that signature. ``sign`` and
``verify`` do the same for approvals. Anything that does not end with a right
signature raises exit code 9. No option, file or environment variable skips the
check; tests replace names of this module in their own process.

A public key does not say what protects its private key, so before the key is
used for anything, macOS has to list it as a Secure Enclave identity that asks
for Touch ID (``sc_auth list-ctk-identities``). Without that, it is refused.

This is not a boundary against a program of the same host user (design 13): it
can replace the pinned public key, or cabin1 itself.
"""

from __future__ import annotations

import base64
import contextlib
import getpass
import hashlib
import os
import pwd
import re
import secrets
import subprocess  # nosec B404  # runs ssh-keygen of macOS only
import sys
import warnings
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from cabin1 import contract

# The namespace of a signature says what it was made for.
PRESENCE = "cabin1-presence"
APPROVAL = "cabin1-approval"
TOOL = "/usr/bin/ssh-keygen"
# macOS's list of the identities it keeps, with what protects each of them.
LISTER = "/usr/sbin/sc_auth"
PROVIDER = "/usr/lib/ssh-keychain.dylib"
# Only such a key is held by hardware; others sign without asking anybody.
KEY_TYPE = "-".join(("sk", "ecdsa-sha2-nistp256")) + "@openssh.com"  # for privacy check
# How long the owner has to answer.
TIMEOUT_S = 120

_SIGNER = "owner"
# As the list says it: a key that cannot leave the Secure Enclave, and Touch ID.
_PROTECTED = ("p-256-ne", "bio")
_BEGIN = b"-----BEGIN SSH SIGNATURE-----\n"
# Also small enough to be written into a pipe in one piece.
_MOST = 4096


def key_file() -> Path:
    """Return the key handle of the approval key."""
    return contract.paths().approval_key


def terminal() -> bool:
    """Tell whether input and messages are a terminal, where a person can be."""
    try:
        return os.isatty(0) and os.isatty(2)
    except OSError:
        return False


def _refused(why: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.APPROVAL,
        f"The owner's presence was not shown: {why}.",
        next=contract.ASK_OWNER,
    )


def environment() -> dict[str, str]:
    """Return the whole environment of a program; nothing is taken over.

    A caller's variables could otherwise choose another provider or helper.
    """
    user = pwd.getpwuid(os.getuid())
    return {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "SSH_SK_PROVIDER": PROVIDER,
    }


def _fingerprint(data: str) -> str:
    """Return the fingerprint of a public key as ``ssh-keygen -l`` writes it."""
    digest = hashlib.sha256(base64.b64decode(data, validate=True)).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _identities(by: str) -> str:
    """Return macOS's list of identities, with the public keys' hashes as ``by``."""
    done = subprocess.run(  # nosec B603  # fixed program, fixed arguments
        [LISTER, "list-ctk-identities", "-t", by],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=environment(),
        timeout=TIMEOUT_S,
        check=True,
    )
    return done.stdout.decode("utf-8", "replace")


def _require_touch_id(data: str, public: Path) -> None:
    """Raise unless macOS lists the key as one that asks for Touch ID.

    The type in the file proves nothing: a key made with ``-t none`` signs without
    asking, and so can a software key that calls itself ``sk-ecdsa``.
    """
    refusal = (
        f"macOS does not list {public.name} as a Secure Enclave key that asks "
        "for Touch ID"
    )
    try:
        wanted = _fingerprint(data)
        listed, by_sha1 = _identities("ssh"), _identities("sha1")
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as error:
        raise _refused(f"{refusal} ({type(error).__name__})") from error
    # Columns: key type, hash, protection, then names, which are free text. Such a
    # name could look like a row. It would be in the list by SHA-1 as well, where
    # no row of a key has this fingerprint.
    rows = [line.split() for line in listed.split("\n")]
    found = {(row[0], row[2]) for row in rows if len(row) > 2 and row[1] == wanted}
    if found != {_PROTECTED} or wanted in by_sha1:
        raise _refused(refusal)


def _pinned() -> str:
    """Return type and data of the approval key; a key has to be set up.

    Everything that uses the key comes through here.
    """
    handle = key_file()
    public = handle.with_name(handle.name + ".pub")
    missing = (
        f"no approval key is set up at {handle} and {public.name} (the owner runs "
        "`cabin1 setup approval-key`)"
    )
    if not handle.is_file() or not public.is_file():
        raise _refused(missing)
    try:
        with open(public, "rb") as content:
            data = content.read(_MOST + 1)
        lines = data.decode("utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise _refused(f"{public} cannot be read") from error
    fields = lines[0].split() if len(lines) == 1 and len(data) <= _MOST else []
    if (
        len(fields) < 2
        or fields[0] != KEY_TYPE
        or not re.fullmatch(r"[A-Za-z0-9+/]+={0,3}", fields[1])
    ):
        raise _refused(f"{public} is not one public key of type {KEY_TYPE}")
    _require_touch_id(fields[1], public)
    return f"{fields[0]} {fields[1]}"


def _run(
    args: Sequence[str],
    message: bytes,
    *,
    stderr: int | None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(  # nosec B603  # fixed program, arguments of this module
            [TOOL, *args],
            input=message,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=environment(),
            pass_fds=pass_fds,
            timeout=TIMEOUT_S,
            check=False,
        )
    # An interrupt at the prompt is the owner saying no.
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        name = type(error).__name__
        raise _refused(f"{TOOL} did not run to its end ({name})") from error


def read_hidden(prompt: str) -> str | None:
    """Read what is not shown at the terminal; None if the owner ends the input."""
    try:
        with warnings.catch_warnings():
            # Without this getpass would go on and show what is typed.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    except getpass.GetPassWarning as error:
        raise contract.CabinError(
            contract.Exit.APPROVAL,
            "It cannot be typed hidden here; nothing was read.",
            next=contract.ASK_OWNER,
        ) from error
    except (EOFError, KeyboardInterrupt):
        return None


def _no_pipe() -> contract.CabinError:
    return _refused("the signature could not be handed on")


@contextlib.contextmanager
def pipe(data: bytes, failed: Callable[[], contract.CabinError]) -> Iterator[int]:
    """Give data as an open pipe, which no other process can change.

    What is checked is then what is read. ``failed`` gives the error if the
    data does not fit into the pipe.
    """
    reading, writing = os.pipe()
    try:
        try:
            os.set_blocking(writing, False)
            if os.write(writing, data) != len(data):
                raise failed()
        finally:
            os.close(writing)
        yield reading
    finally:
        os.close(reading)


def sign(message: bytes, namespace: str) -> bytes:
    """Sign with the approval key; macOS asks for Touch ID.

    ``namespace`` is ``PRESENCE`` or ``APPROVAL``. Messages of ssh-keygen, such
    as a question, go to the terminal.
    """
    if not terminal():
        raise _refused("this has to be typed by the owner at a terminal")
    _pinned()  # a key of another type never signs
    done = _run(
        ["-q", "-Y", "sign", "-w", PROVIDER, "-f", str(key_file()), "-n", namespace],
        message,
        stderr=None,
    )
    if done.returncode != 0 or not done.stdout.startswith(_BEGIN):
        raise _refused("the approval key did not sign")
    return done.stdout


def verify(message: bytes, signature: bytes, namespace: str) -> None:
    """Raise unless the approval key signed exactly this for this purpose.

    It needs no terminal. Whether a signature was used before is for the caller.
    """
    allowed = f'{_SIGNER} namespaces="{namespace}" {_pinned()}\n'.encode()
    wrong = "the signature is not one of the approval key for this"
    if not signature or len(signature) > _MOST:
        raise _refused(wrong)
    with pipe(allowed, _no_pipe) as keys, pipe(signature, _no_pipe) as signed:
        args = ["-Y", "verify", "-f", f"/dev/fd/{keys}", "-I", _SIGNER]
        done = _run(
            [*args, "-n", namespace, "-s", f"/dev/fd/{signed}"],
            message,
            stderr=subprocess.DEVNULL,
            pass_fds=(keys, signed),
        )
    if done.returncode != 0:
        raise _refused(wrong)


def require(action: str) -> None:
    """Return only if the owner is present; otherwise raise exit code 9.

    ``action`` says in a few words what the owner is about to allow, for example
    "remove project t-1". It is shown before macOS asks. Call this before the
    first change.
    """
    if not terminal():
        raise _refused("this has to be typed by the owner at a terminal")
    _pinned()
    shown = " ".join(action.split())
    shown = "".join(letter for letter in shown if letter.isprintable())
    print(f"cabin1: confirm with Touch ID: {shown}", file=sys.stderr, flush=True)
    challenge = f"{PRESENCE}\n{secrets.token_hex(32)}\n{shown}\n".encode()
    verify(challenge, sign(challenge, PRESENCE), PRESENCE)
