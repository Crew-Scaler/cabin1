"""``setup approval-key`` (unit P5, design 13, decision D-2).

    cabin1 setup approval-key --json

It makes the approval key with macOS's own programs: ``sc_auth`` creates a
Secure Enclave identity that asks for Touch ID, and ``ssh-keygen -K`` writes the
key handle and the public key of the identities it finds, into an empty folder.
Of these, the one of the new identity is put into the state folder, whatever its
file is called, and the owner then signs with it, which shows the presence that
``presence`` asks for from then on. A key that is there is never replaced.

The programs are those that ``presence`` names (``LISTER``, ``TOOL``,
``PROVIDER``). Run again after an interruption, the identity that was made is
used again.
"""

from __future__ import annotations

import base64
import hashlib
import os
import pwd
import shutil
import subprocess  # nosec B404  # sc_auth and ssh-keygen of macOS
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cabin1 import contract, presence, state

LABEL = "cabin1-approval"
# As the list of identities says it: kept in the Secure Enclave, with Touch ID.
_KIND = "p-256-ne"
_PROTECTION = "bio"
_MOST = 4096


def _missing(message: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.PREREQUISITE, message, next=contract.ASK_OWNER
    )


def _run(argv: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
    """Run a program of macOS; the owner sees what it says and can answer."""
    user = pwd.getpwuid(os.getuid())
    env = {
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "SSH_SK_PROVIDER": presence.PROVIDER,
    }
    try:
        return subprocess.run(  # nosec B603  # fixed programs and arguments
            list(argv), env=env, timeout=presence.TIMEOUT_S, check=False, **options
        )
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        raise _missing(
            f"{argv[0]} did not run to its end ({type(error).__name__})."
        ) from error


def _identities() -> set[str]:
    """Return the fingerprints of the identities that cabin1 made."""
    done = _run(
        [presence.LISTER, "list-ctk-identities", "-t", "ssh"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )
    if done.returncode != 0:
        raise _missing("macOS did not list its identities.")
    # Columns: key type, hash, protection, label, then free text.
    rows = [line.split() for line in done.stdout.decode("utf-8", "replace").split("\n")]
    return {
        row[1]
        for row in rows
        if len(row) > 3 and (row[0], row[2], row[3]) == (_KIND, _PROTECTION, LABEL)
    }


def _identity(ctx: contract.Context) -> set[str]:
    """Return the identity to use: one of an earlier run, or a new one."""
    there = _identities()
    if there:
        return there
    ctx.changing()
    done = _run(
        [
            presence.LISTER,
            "create-ctk-identity",
            "-l",
            LABEL,
            "-k",
            _KIND,
            "-t",
            _PROTECTION,
        ],
        stdout=2,
    )
    if done.returncode != 0:
        raise _missing("sc_auth did not create the Secure Enclave key.")
    ctx.did_change()
    made = _identities()
    if not made:
        raise _missing("sc_auth created a key that macOS does not list.")
    return made


def _fingerprint(data: bytes) -> str:
    """Return the fingerprint of the data of a public key, or an empty text."""
    try:
        digest = hashlib.sha256(base64.b64decode(data, validate=True)).digest()
    except ValueError:
        return ""
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _exported(folder: Path, wanted: set[str]) -> tuple[bytes, bytes, str] | None:
    """Return handle, public key and fingerprint of one of the wanted identities."""
    for public in sorted(folder.glob("*.pub")):
        handle = public.with_suffix("")
        data = public.read_bytes()[:_MOST]
        fields = data.split()
        if len(fields) < 2 or fields[0] != presence.KEY_TYPE.encode("ascii"):
            continue
        found = _fingerprint(fields[1])
        if found in wanted and handle.is_file():
            return handle.read_bytes(), data, found
    return None


def _export(wanted: set[str]) -> tuple[bytes, bytes, str]:
    """Let ssh-keygen write its keys into an empty folder and take ours."""
    root = contract.paths().root
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=".approval-key-", dir=root))
    try:
        print(
            "cabin1: if ssh-keygen asks for a PIN, press Return",
            file=sys.stderr,
            flush=True,
        )
        _run(
            [presence.TOOL, "-w", presence.PROVIDER, "-K", "-N", ""],
            cwd=folder,
            stdout=2,
        )
        found = _exported(folder, wanted)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if found is None:
        raise _missing(
            "ssh-keygen did not write the key that was created; run "
            "`cabin1 setup approval-key` again."
        )
    return found


def _install(handle: bytes, public: bytes) -> None:
    """Put the two files where the key is kept, and have the owner sign with it.

    Nothing is overwritten, and without the signature nothing stays.
    """
    target = presence.key_file()
    written: list[Path] = []
    try:
        for path, data in (
            (target.with_name(f"{target.name}.pub"), public),
            (target, handle),
        ):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            written.append(path)
            with os.fdopen(descriptor, "wb") as out:
                out.write(data)
        presence.require("use the new approval key")
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise


def _create(ctx: contract.Context) -> dict[str, Any]:
    wanted = _identity(ctx)
    handle, public, fingerprint = _export(wanted)
    ctx.changing()
    try:
        _install(handle, public)
    except contract.CabinError:
        ctx.warn(
            "The new key stays in the keychain of macOS; "
            "`cabin1 setup approval-key` uses it again."
        )
        raise
    ctx.did_change()
    return {
        "created": True,
        "key": str(presence.key_file()),
        "fingerprint": fingerprint,
    }


def _setup(ctx: contract.Context) -> dict[str, Any]:
    """Run ``setup approval-key``."""
    if not presence.terminal():
        raise contract.CabinError(
            contract.Exit.APPROVAL,
            "This has to be typed by the owner at a terminal.",
            next=contract.ASK_OWNER,
        )
    handle = presence.key_file()
    public = handle.with_name(f"{handle.name}.pub")
    there = [path for path in (handle, public) if os.path.lexists(path)]
    if len(there) == 2:
        presence.require("keep the approval key that is set up")
        ctx.step("key")
        return {"created": False, "key": str(handle)}
    if there:
        raise contract.CabinError(
            contract.Exit.REFUSED,
            f"Only {there[0]} of the approval key is there; cabin1 replaces no "
            "key, so the owner has to move it away.",
            next=contract.ASK_OWNER,
        )
    ctx.step("key")
    code = contract.Exit.ERROR
    try:
        data = _create(ctx)
        code = contract.Exit.OK
    except contract.CabinError as error:
        code = error.code
        raise
    finally:
        if ctx.changed is not contract.Changed.NO:
            state.audit(ctx.command.label, None, code, ctx.changed, {})
    return data


COMMANDS = (
    contract.Command(
        name="setup approval-key",
        handler=_setup,
        lock=contract.Lock.NONE,
        steps=("key",),
        options=(),
        example=(),
        owner_only=True,
        needs_sbx=False,
    ),
)
