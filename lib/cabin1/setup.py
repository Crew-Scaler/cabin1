"""``cabin1 setup``, sbx download, release install, image pins (unit C5).

``setup`` installs a missing sbx from its release, applies the hardened
defaults that may be applied without the owner, looks for the pinned image and
installs cabin1 itself as one release unit. It never replaces an installed sbx,
never removes a rule and never restarts the daemon.

Agents run it, so it never asks anybody: in ``publishing`` its result, also that
of a refusal, names each step that publishing still needs with the command that
the owner types, and branch protection as optional (design 13).

The releases of sbx are named in ``share/policy.json``, per platform
such as ``darwin-arm64``: ``version``, ``archive`` and ``checksums`` (addresses
below ``RELEASES``), ``app`` (the signed app in the archive) and ``binary``
(sbx inside the app). Without an entry, cabin1 installs nothing.

The checksum file of a release is the build record of its platform: JSON with
``schema_version``, ``version`` (with a leading ``v``), ``os``, ``arch`` and
``artifacts``, each with ``name`` and ``sha256``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import pwd
import re
import shutil
import subprocess  # nosec B404  # fixed programs, never a shell
import sys
import tarfile
import tempfile
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cabin1 import contract, defaults, githubapp, locks, sbx, state

# The signing identity and the release location (design section 3).
TEAM_ID = "9BNSXJN65R"
RELEASES = "https://github.com/docker/sbx-releases/releases/download/"
_REQUIREMENT = f'anchor apple generic and certificate leaf[subject.OU] = "{TEAM_ID}"'
_NOTARIZED = "source=Notarized Developer ID"
# Where an sbx may be installed without being on PATH.
OTHER_SBX = (Path("/opt/homebrew/bin/sbx"), Path("/usr/local/bin/sbx"))
_MAX_DOWNLOAD = 2 * 1024**3
_TOOL_TIMEOUT_S = 120
_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_FORWARDING = "ssh.agentForwardingEnabled"
_RELEASE_PATTERNS = ("bin/cabin1", "lib/cabin1/*.py", "share/*")
# Checks of the release, which the release step settles.
_RELEASE_CHECKS = frozenset({"install-record", "release-files", "release-source"})

# Shared with the check of ``defaults``, so they are below both.
load_policy = contract.load_policy
version_tuple = contract.version_tuple


@dataclass(frozen=True)
class SbxRelease:
    """One release of sbx for one platform."""

    version: str
    archive: str
    checksums: str
    app: str
    binary: str


# --- The host ---------------------------------------------------------------


def user_folder() -> Path:
    """Return the folder that holds state, data and programs: ``~/.local``.

    It follows the state folder, so that no environment variable moves it and
    the state, the installed release and the links always belong together.
    """
    parent = contract.state_root().parent
    return parent.parent if parent.name == "state" else parent


def data_dir() -> Path:
    """Return the folder of the installed releases of sbx and cabin1."""
    return user_folder() / "share" / "cabin1"


def bin_dir() -> Path:
    """Return the folder of the links to sbx and cabin1."""
    return user_folder() / "bin"


def _path_folders() -> list[str]:
    folders = os.environ.get("PATH", "").split(os.pathsep)
    return [folder for folder in folders if os.path.isabs(folder)]


def which(name: str) -> str | None:
    """Find a program in the absolute folders of PATH."""
    return shutil.which(name, path=os.pathsep.join(_path_folders()))


def run_tool(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run a program of the host with a minimal environment.

    A program that cannot be run or does not end has exit code 127.
    """
    home = pwd.getpwuid(os.getuid()).pw_dir
    try:
        return subprocess.run(  # nosec B603  # fixed programs and arguments
            list(argv),
            env={"PATH": _SYSTEM_PATH, "HOME": home, "LANG": "en_US.UTF-8"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_TOOL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(list(argv), 127, "", str(error))


def finding_json(finding: contract.Finding) -> dict[str, Any]:
    """Return a finding as it appears in a result."""
    return {**finding.as_json(), "project": finding.project}


def image_state(client: sbx.Sbx) -> dict[str, Any]:
    """Tell whether the pinned image is cached.

    It is found by its digest alone: pulled by digest it has no tag, and sbx can
    list the same image under another repository name as well.
    """
    pin = contract.image_pin()
    cached = any(row.get("digest") == pin.digest for row in client.templates())
    return {"reference": pin.reference, "digest": pin.digest, "cached": cached}


def install_record(warnings: list[str]) -> dict[str, Any] | None:
    """Return the record of the installed sbx and cabin1 release."""
    return state.read_record(contract.paths().install_record, warnings)


def _refused(message: str) -> contract.CabinError:
    return contract.CabinError(contract.Exit.REFUSED, message, next=contract.ASK_OWNER)


def _needs_owner(message: str) -> contract.CabinError:
    return contract.CabinError(
        contract.Exit.PREREQUISITE, message, next=contract.ASK_OWNER
    )


def _inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


def _link(target: Path, link: Path) -> None:
    """Point a link at a file in one step."""
    link.parent.mkdir(parents=True, exist_ok=True)
    draft = link.with_name(f".{link.name}.{contract.new_id()}")
    os.symlink(target, draft)
    os.replace(draft, link)


# --- sbx from its release ---------------------------------------------------


def release_for_host(policy: dict[str, Any]) -> SbxRelease | None:
    """Return the sbx release for this platform, if the policy names one."""
    host = f"{sys.platform}-{platform.machine()}"
    entry = policy["sbx"]["releases"].get(host)
    if entry is None:
        return None
    release = SbxRelease(**entry)
    app, binary = Path(release.app), Path(release.binary)
    trusted = (
        re.fullmatch(r"\d+\.\d+\.\d+", release.version) is not None
        and all(
            address.startswith(RELEASES) and ".." not in address
            for address in (release.archive, release.checksums)
        )
        and len(app.parts) == 1
        and app.suffix == ".app"  # one name: the app at the top of the archive
        and not binary.is_absolute()
        and ".." not in binary.parts
    )
    if not trusted:
        raise _refused("The sbx release named in policy.json is not one to trust.")
    return release


def fetch(url: str, target: Path) -> None:
    """Download a file over HTTPS into a new file. An early end is an error."""
    if not url.startswith("https://"):
        raise ValueError(f"not an https address: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "cabin1"})
    total = 0
    with urllib.request.urlopen(request, timeout=60) as answer:  # nosec B310
        if not answer.geturl().startswith("https://"):
            raise OSError("the download left https")
        announced = answer.headers.get("Content-Length")
        with open(target, "xb") as out:
            while chunk := answer.read(1024 * 1024):
                total += len(chunk)
                if total > _MAX_DOWNLOAD:
                    raise OSError("the download is too large")
                out.write(chunk)
    if announced is not None and total != int(announced):
        raise OSError("the download ended early")


def codesign_command(app: Path) -> list[str]:
    """Return the check of signature and signer of an app (design section 3)."""
    return [
        "/usr/bin/codesign",
        "--verify",
        "--deep",
        "--strict",
        f"-R={_REQUIREMENT}",
        str(app),
    ]


def verify_signature(app: Path) -> None:
    """Require Docker's signature and Apple's notarization."""
    if run_tool(codesign_command(app)).returncode != 0:
        raise _refused(
            f"The signature of {app.name} is not valid or not that of Docker; "
            "nothing was installed."
        )
    done = run_tool(
        ["/usr/sbin/spctl", "--assess", "--type", "execute", "--verbose=4", str(app)]
    )
    if done.returncode != 0 or _NOTARIZED not in done.stdout + done.stderr:
        raise _refused(
            f"{app.name} is not accepted as notarized by Apple; nothing was installed."
        )


def _published(record: bytes, version: str, name: str) -> str:
    """Return the checksum of ``name`` from the build record of this platform."""
    try:
        build = json.loads(record)
        made_for = tuple(
            build[key] for key in ("schema_version", "version", "os", "arch")
        )
        sums = [a["sha256"] for a in build["artifacts"] if a["name"] == name]
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        raise _refused(
            "The build record of the sbx release cannot be read; nothing was installed."
        ) from error
    if made_for != (1, f"v{version}", sys.platform, platform.machine()):
        raise _refused(
            "The build record is not that of this sbx version and platform; "
            "nothing was installed."
        )
    if len(sums) != 1:
        raise _refused(
            "The build record does not list the sbx archive exactly once; nothing "
            "was installed."
        )
    return str(sums[0])


def _download(release: SbxRelease, staging: Path) -> str:
    """Download the archive into ``staging``, check it and return its checksum."""
    archive, record = staging / "archive", staging / "checksums"
    try:
        fetch(release.archive, archive)
        fetch(release.checksums, record)
    except (OSError, http.client.HTTPException) as error:
        raise contract.CabinError(
            contract.Exit.TEMPORARY,
            f"The sbx release could not be downloaded: {error}.",
            next="cabin1 status --json",
            retryable=True,
            retry_after_s=60,
        ) from error
    with open(archive, "rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    name = release.archive.rsplit("/", 1)[-1]
    if _published(record.read_bytes(), release.version, name) != digest:
        raise _refused(
            "The checksum of the sbx archive is not that of the release; nothing "
            "was installed."
        )
    return digest


def _unpack(release: SbxRelease, staging: Path) -> Path:
    """Unpack the checked archive and return its verified app."""
    unpacked = staging / "unpacked"
    try:
        with tarfile.open(staging / "archive") as tar:
            # The filter refuses paths and links that leave the folder.
            tar.extractall(unpacked, filter="data")
    except tarfile.TarError as error:
        raise _refused(f"The sbx archive cannot be unpacked: {error}.") from error
    app = unpacked / release.app
    binary = app / release.binary
    if app.is_symlink() or not binary.is_file() or not _inside(binary, app):
        raise _refused("The sbx archive does not hold the expected app and program.")
    verify_signature(app)
    return app


def _refuse_second_sbx(release: SbxRelease, warnings: list[str]) -> None:
    """Never install beside, over or below a version that is there."""
    link, store = bin_dir() / "sbx", data_dir() / "sbx"
    if os.path.lexists(link):
        ours = link.is_symlink() and _inside(link, store)
        if ours and link.exists():
            raise _needs_owner(
                f"sbx is installed as {link}; the owner has to add {link.parent} "
                "to PATH."
            )
        if not ours:
            raise _needs_owner(
                f"{link} is not an sbx that cabin1 installed; the owner has to "
                "check it and PATH."
            )
    for other in OTHER_SBX:
        if other.exists():
            raise _needs_owner(
                f"sbx is installed at {other}; the owner has to add its folder to PATH."
            )
    known = [p.name for p in store.glob("*") if re.fullmatch(r"[\d.]+", p.name)]
    record = install_record(warnings) or {}
    known.append(str(record.get("sbx", {}).get("version", "0")))
    newest = max(known, key=version_tuple)
    if version_tuple(newest) > version_tuple(release.version):
        raise _needs_owner(
            f"sbx {newest} was installed before; cabin1 never installs an older "
            "version."
        )


def _install_sbx(ctx: contract.Context, release: SbxRelease) -> None:
    """Download, check, unpack, record and link sbx. Nothing partial is linked."""
    _refuse_second_sbx(release, ctx.warnings)
    store = data_dir() / "sbx"
    store.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=store))
    try:
        digest = _download(release, staging)
        app = _unpack(release, staging)
        folder = store / release.version
        ready = staging / "ready"
        ready.mkdir()
        os.rename(app, ready / release.app)
        ctx.changing()  # until here only the staging folder was touched
        if folder.exists():  # left by an install that was cut off before the link
            os.rename(folder, store / f".replaced-{contract.new_id()}")
        os.rename(ready, folder)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    record = install_record(ctx.warnings) or {"format": contract.FORMAT}
    record["sbx"] = {"version": release.version, "sha256": digest}
    state.write_record(contract.paths().install_record, record)
    _link(folder / release.app / release.binary, bin_dir() / "sbx")
    ctx.did_change()


# --- The cabin1 release -----------------------------------------------------


def running_release() -> Path:
    """Return the folder of the release that is running."""
    return Path(__file__).resolve().parents[2]


def file_hash(data: bytes) -> str:
    """Return the hash of a file of a release."""
    return hashlib.sha256(data).hexdigest()


def _release_files(source: Path) -> dict[str, bytes]:
    """Return the files that belong to a release, by their relative names."""
    return {
        path.relative_to(source).as_posix(): path.read_bytes()
        for pattern in _RELEASE_PATTERNS
        for path in sorted(source.glob(pattern))
        if path.is_file() and not path.name.startswith(".")
    }


def _installed_hashes(folder: Path) -> dict[str, str]:
    """Return the hash of everything in an installed release, but bytecode."""
    found = {}
    for current, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if name != "__pycache__"]
        links = [n for n in folders if os.path.islink(os.path.join(current, n))]
        for name in files + links:
            path = Path(current, name)
            key = path.relative_to(folder).as_posix()
            found[key] = "link" if path.is_symlink() else file_hash(path.read_bytes())
    return found


def _points_to(link: Path, target: Path) -> bool:
    return link.is_symlink() and os.readlink(link) == str(target)


def _write_release(
    ctx: contract.Context, contents: dict[str, bytes], target: Path
) -> None:
    """Put a complete release folder in place; a changed one is kept beside it."""
    ctx.changing()
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=target.parent))
    try:
        for name, data in contents.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if name == "bin/cabin1" else 0o644)
        if os.path.lexists(target):
            aside = target.with_name(f"{target.name}.changed-{contract.new_id()}")
            os.rename(target, aside)
            ctx.warn(f"The installed release had changed; it was kept as {aside}.")
        os.rename(staging, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    ctx.did_change()


def _install_release(
    ctx: contract.Context, actions: list[str]
) -> tuple[dict[str, Any] | None, list[contract.Finding]]:
    """Install the running release; return its record part and what hinders it.

    Run from the installed release there is nothing to copy: the part is None.
    """
    source = running_release().resolve()
    releases = data_dir() / "releases"
    if source.parent == releases.resolve():
        return None, []
    link = bin_dir() / "cabin1"
    ours = link.is_symlink() and os.readlink(link).startswith(f"{releases}{os.sep}")
    if os.path.lexists(link) and not ours:
        message = f"{link} is not a link that cabin1 made; it is not replaced."
        blocked = contract.Effect.BLOCKED
        return None, [contract.Finding("command-link", blocked, message)]
    contents = _release_files(source)
    if "bin/cabin1" not in contents:
        raise _needs_owner(f"{source} does not hold a cabin1 release.")
    files = {name: file_hash(data) for name, data in contents.items()}
    ident = file_hash(json.dumps(files, sort_keys=True).encode())[:16]
    target = releases / ident
    if not target.is_dir() or _installed_hashes(target) != files:
        _write_release(ctx, contents, target)
        actions.append(f"installed cabin1 release {ident}")
    if not _points_to(link, target / "bin" / "cabin1"):
        ctx.changing()
        _link(target / "bin" / "cabin1", link)
        ctx.did_change()
        actions.append(f"linked {link}")
    return {"release": ident, "files": files, "source": str(source)}, []


def _valid_part(part: Any) -> bool:
    return (
        isinstance(part, dict)
        and re.fullmatch(r"[0-9a-f]{16}", str(part.get("release"))) is not None
        and isinstance(part.get("files"), dict)
        and isinstance(part.get("source"), str)
    )


def _blocked(check: str, message: str) -> contract.Finding:
    return contract.Finding(check, contract.Effect.BLOCKED, message)


def _changed_files(part: dict[str, Any]) -> contract.Finding | None:
    """Compare the installed release and its link with the record."""
    folder = data_dir() / "releases" / part["release"]
    files = part["files"]
    actual = _installed_hashes(folder) if folder.is_dir() else {}
    changed = sorted(
        name for name in {*files, *actual} if files.get(name) != actual.get(name)
    )
    if not changed and not _points_to(bin_dir() / "cabin1", folder / "bin/cabin1"):
        changed = [str(bin_dir() / "cabin1")]
    if not changed:
        return None
    names = ", ".join(changed[:3]) + (", ..." if len(changed) > 3 else "")
    return _blocked(
        "release-files",
        f"Installed cabin1 files differ from the install record: {names}.",
    )


def _other_than_source(
    ctx: contract.Context, part: dict[str, Any]
) -> contract.Finding | None:
    """Compare the record with the repository, which the record cannot change.

    That is the running checkout, or, for the installed release, the checkout
    that it was installed from.
    """
    source = running_release().resolve()
    if source.parent == (data_dir() / "releases").resolve():
        source = Path(part["source"])
    if not (source / "bin" / "cabin1").is_file():
        ctx.warn("The installed release could not be compared with a checkout.")
        return None
    hashes = {name: file_hash(data) for name, data in _release_files(source).items()}
    if hashes == part["files"]:
        return None
    return _blocked(
        "release-source",
        f"The installed cabin1 release differs from the one in {source}; run "
        "`python3 bin/cabin1 setup` there.",
    )


def release_findings(ctx: contract.Context) -> list[contract.Finding]:
    """Check the installed release against its record and the repository.

    Changes nothing.
    """
    try:
        record = install_record(ctx.warnings)
    except contract.CabinError as error:
        return [_blocked("install-record", error.message)]
    if record is None or "cabin1" not in record:
        return []
    part = record["cabin1"]
    if not _valid_part(part):
        return [_blocked("install-record", "The install record is not valid.")]
    problem = _changed_files(part) or _other_than_source(ctx, part)
    return [problem] if problem else []


# --- setup ------------------------------------------------------------------


def _ensure_sbx(
    ctx: contract.Context, client: sbx.Sbx, actions: list[str]
) -> tuple[str, bool]:
    """Install a missing sbx, then require the minimum version and a sign-in."""
    policy = load_policy()
    minimum = policy["sbx"]["minimum_version"]
    installed = False
    if which("sbx") is None:
        release = release_for_host(policy)
        if release is None:
            raise _needs_owner(
                "sbx is not installed, and this cabin1 does not name the release "
                f"files for this host; the owner has to install sbx {minimum} or later."
            )
        _install_sbx(ctx, release)
        installed = True
        actions.append(f"installed sbx {release.version}")
        if which("sbx") is None:
            raise _needs_owner(
                f"sbx was installed as {bin_dir() / 'sbx'}; the owner has to add "
                f"{bin_dir()} to PATH."
            )
    try:
        version = client.version()
        if version_tuple(version) < version_tuple(minimum):
            raise _needs_owner(
                f"sbx {version} is older than {minimum}; only the owner updates it, "
                "with `cabin1 setup --update-sbx`."
            )
        client.ls()  # succeeds only when signed in
    except contract.CabinError as error:
        if error.next.startswith("cabin1 setup"):
            error.next = contract.ASK_OWNER  # setup is what just failed
        raise
    if version_tuple(version) > version_tuple(policy["sbx"]["tested_version"]):
        ctx.warn(f"sbx {version} is newer than the tested version.")
    return version, installed


def _apply_defaults(
    ctx: contract.Context, client: sbx.Sbx, actions: list[str]
) -> tuple[bool, list[contract.Finding]]:
    """Apply what needs no owner; return restart needed and what is left."""
    if not client.policy_rules(None):  # not initialized: nothing decides
        ctx.changing()
        client.init_policy()
        ctx.did_change()
        actions.append("initialized the global policy to deny-all")
    restart = client.setting(_FORWARDING) != "false"
    problems = []
    if restart:
        ctx.changing()
        client.set_setting(_FORWARDING, "false")
        ctx.did_change()
        actions.append("turned SSH agent forwarding off")
        problems.append(
            contract.Finding(
                "daemon-restart-needed",
                contract.Effect.BLOCKED,
                "SSH agent forwarding was turned off; the owner has to run "
                "`sbx daemon restart` when no sandbox is running.",
            )
        )
    for finding in defaults.global_findings(ctx) + defaults.module_findings(ctx):
        if finding.check in _RELEASE_CHECKS:
            continue
        host_wide = finding.project is None and finding.sandbox is None
        if finding.effect is contract.Effect.BLOCKED and host_wide:
            problems.append(finding)
        else:
            ctx.warn(finding.message)
    return restart, problems


def _save_record(
    ctx: contract.Context, version: str, part: dict[str, Any] | None
) -> dict[str, Any]:
    """Record sbx and cabin1; write only what differs."""
    old = install_record(ctx.warnings) or {}
    known = old.get("sbx")
    if not isinstance(known, dict) or known.get("version") != version:
        known = {"version": version, "sha256": None}  # not installed by cabin1
    new = {**old, "format": contract.FORMAT, "sbx": known}
    if part is not None:
        new["cabin1"] = part
    if new != old:
        ctx.changing()
        state.write_record(contract.paths().install_record, new)
        ctx.did_change()
    return new


def _steps(
    ctx: contract.Context, limits: contract.Limits, actions: list[str]
) -> dict[str, Any]:
    client = sbx.Sbx(limits)
    ctx.step("sbx")
    version, installed = _ensure_sbx(ctx, client, actions)
    ctx.step("defaults")
    restart, problems = _apply_defaults(ctx, client, actions)
    running = []
    if restart:
        running = [s.name for s in client.ls() if s.status == "running"]
    ctx.step("image")
    image = image_state(client)
    if not image["cached"]:
        ctx.warn("The pinned image is not cached; the first create pulls it.")
    ctx.step("release")
    part, hindrances = _install_release(ctx, actions)
    record = _save_record(ctx, version, part)
    problems += hindrances or release_findings(ctx)
    if str(bin_dir()) not in _path_folders():
        ctx.warn(f"Add {bin_dir()} to PATH to run cabin1 by its name.")
    data = {
        "actions": actions,
        "sbx": {"version": version, "installed_now": installed},
        "image": image,
        "release": {"id": record.get("cabin1", {}).get("release")},
        "restart_needed": restart,
        "running_sandboxes": running,
    }
    if not problems:
        return data
    message = problems[0].message
    if len(problems) > 1:
        message = f"{message.rstrip('.')} (open problems: {len(problems)})."
    raise contract.CabinError(
        contract.Exit.REFUSED,
        message,
        next=contract.ASK_OWNER,
        data={**data, "findings": [finding_json(f) for f in problems]},
    )


def _publishing(ctx: contract.Context) -> dict[str, Any]:
    """Name what publishing still needs; a warning, never a failed setup."""
    missing = []
    for finding in githubapp.publishing_findings(ctx.warnings):
        ctx.warn(finding.message)
        command = githubapp.STEP_COMMANDS.get(finding.check)
        if command:
            step = {"check": finding.check, "command": command}
            missing.append({**step, "message": finding.message})
    optional = {
        "optional": True,
        "command": "cabin1 setup branch-protection --repo NAME",
    }
    return {"missing": missing, "branch_protection": optional}


def _setup(ctx: contract.Context) -> dict[str, Any]:
    """Run ``setup``; only one at a time."""
    limits = state.load_limits()
    path = contract.paths().locks / "setup.lock"
    with locks.file_lock(path, limits.lock_wait_s) as held:
        if not held:
            raise contract.CabinError(
                contract.Exit.CONFLICT,
                "Another cabin1 setup is running.",
                next="cabin1 doctor --json",
                retryable=True,
                retry_after_s=limits.lock_wait_s,
            )
        actions: list[str] = []
        code = contract.Exit.ERROR
        publishing = _publishing(ctx)
        try:
            data = _steps(ctx, limits, actions)
            code = contract.Exit.OK
            return {**data, "publishing": publishing}
        except contract.CabinError as error:
            code = error.code
            error.data["publishing"] = publishing
            raise
        finally:
            if ctx.changed is not contract.Changed.NO:
                state.audit("setup", None, code, ctx.changed, {"actions": actions})


CHECKS = (release_findings,)
COMMANDS = (
    contract.Command(
        name="setup",
        handler=_setup,
        lock=contract.Lock.NONE,
        steps=("sbx", "defaults", "image", "release"),
        options=(),
        example=(),
        needs_sbx=False,  # it installs a missing sbx
    ),
)
