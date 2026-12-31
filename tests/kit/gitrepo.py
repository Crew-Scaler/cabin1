"""Git for the repositories that tests make, without anybody's settings."""

from __future__ import annotations

import subprocess  # nosec B404  # git of macOS
from collections.abc import Mapping
from pathlib import Path

GIT = "/usr/bin/git"


def environment(home: Path | str = "/var/empty", **more: str) -> dict[str, str]:
    """Return the whole environment of Git: no settings and no credentials."""
    return {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "LANG": "C",
        **{f"GIT_{who}_NAME": "a" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "a@example.com" for who in ("AUTHOR", "COMMITTER")},
        **more,
    }


def run(
    *args: str,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bytes = b"",
) -> bytes:
    """Run Git and return what it wrote; a failure raises."""
    done = subprocess.run(  # nosec B603  # fixed program, arguments of tests
        [GIT, *args],
        cwd=cwd,
        env=environment() if env is None else env,
        input=stdin,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return done.stdout
