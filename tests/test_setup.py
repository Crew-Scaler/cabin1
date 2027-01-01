"""Tests of ``cabin1 setup`` (C5, design sections 3, 6, 7 and 15).

On a host with sbx the command runs as a real process against the replaced sbx.
The download of sbx runs in this process: the release comes from a local test
archive, and ``codesign`` and ``spctl`` are replaced. No network is used, and
every checksum here is computed from the test data.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess  # nosec B404  # codesign on a system app
import sys
import tarfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from kit import env, jsoncheck, snapshot

from cabin1 import contract, locks, setup

BASE = "https://github.com/docker/sbx-releases/releases/download/test/"
ARCHIVE_NAME = "DockerSandboxes-darwin.tar.gz"
ARCHIVE = BASE + ARCHIVE_NAME
# The checksum file of a release is the build record of the platform.
SUMS = BASE + "DockerSandboxes-darwin-arm64.build.json"
# As released, the archive is flat and links to the program in the app.
LINKS = {"bin/sbx": "../Sbx.app/Contents/MacOS/sbx"}
FORWARDING = "ssh.agentForwardingEnabled"
# Any app of another developer than Docker that every macOS has.
OTHER_APP = Path("/System/Applications/Calculator.app")
RELEASE = {
    "version": "0.57.0",
    "archive": ARCHIVE,
    "checksums": SUMS,
    "app": "Sbx.app",
    "binary": "Contents/MacOS/sbx",
}


def policy(releases: dict[str, Any]) -> dict[str, Any]:
    """Return a policy file with test releases."""
    return {
        "format": 1,
        "sbx": {
            "minimum_version": "0.57.0",
            "tested_version": "0.57.0",
            "releases": releases,
        },
        "image_tools": {},
    }


def archive(members: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    """Return a tar.gz of the members and symbolic links."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(content))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return data.getvalue()


def listed(name: str, content: bytes) -> dict[str, Any]:
    """Return the entry of a file in a build record."""
    digest = hashlib.sha256(content).hexdigest()
    return {"name": name, "size": len(content), "sha256": digest}


def build_record(content: bytes, **changes: Any) -> bytes:
    """Return a build record that lists ``content`` as the archive."""
    record = {
        "schema_version": 1,
        "os": "darwin",
        "arch": "arm64",
        "version": "v0.57.0",
        "revision": "0" * 40,
        "build_id": "1.1",
        "artifacts": [
            listed("DockerSandboxes-darwin.dmg", b"disk image"),
            listed(ARCHIVE_NAME, content),
        ],
        **changes,
    }
    return json.dumps(record).encode()


class SetupCase(unittest.TestCase):
    """One isolated host."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)
        self.fake = self.made.fake
        self.local = self.made.root  # where share/ and bin/ of cabin1 are

    def setup_host(self, code: int = 0, **options: Any) -> dict[str, Any]:
        """Run setup as a process and check exit code and JSON."""
        result = self.made.run("setup", "--json", **options)
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, data)
        return data

    def words(self) -> list[str]:
        """Return the first two words of every sbx call."""
        return [" ".join(call["argv"][:2]) for call in self.fake.calls()]

    def rules(self, rules: list[dict[str, Any]]) -> None:
        """Replace the rules of the replaced sbx."""
        path = self.fake.data / "state.json"
        state = json.loads(path.read_text("utf-8"))
        state["rules"] = rules
        path.write_text(json.dumps(state), "utf-8")

    def record(self) -> dict[str, Any]:
        """Return the install record."""
        text = (self.made.state / "install.json").read_text("utf-8")
        found: dict[str, Any] = json.loads(text)
        return found


class PreparedHostTest(SetupCase):
    """A host that has sbx."""

    def test_twice(self) -> None:
        """T-02: the second run changes nothing and exits 0."""
        first = self.setup_host()
        self.assertEqual(first["changed"], "yes")
        before = self.made.fingerprint()
        record = (self.made.state / "install.json").read_bytes()
        second = self.setup_host()
        self.assertEqual(second["changed"], "no")
        self.assertEqual(second["actions"], [])
        self.assertEqual(self.made.fingerprint(), before)
        self.assertEqual((self.made.state / "install.json").read_bytes(), record)

    def test_release_is_installed_and_works(self) -> None:
        """Command and data files are one unit with a hash record."""
        data = self.setup_host()
        link = self.local / "bin/cabin1"
        self.assertTrue(link.is_symlink())
        folder = link.resolve().parents[1]
        self.assertEqual(
            folder.parent, (self.local / "share/cabin1/releases").resolve()
        )
        files = self.record()["cabin1"]["files"]
        for name in (
            "bin/cabin1",
            "lib/cabin1/contract.py",
            "share/limits.json",
            "share/policy.json",
            "share/images.lock",
        ):
            self.assertEqual(
                files[name],
                hashlib.sha256((folder / name).read_bytes()).hexdigest(),
                name,
            )
        self.assertEqual(data["release"]["id"], folder.name)
        self.assertEqual(self.record()["sbx"], {"version": "0.57.0", "sha256": None})
        # It starts by itself. An unknown command reaches no state folder.
        done = subprocess.run(  # nosec B603  # the installed release under test
            [sys.executable, "-I", "-B", str(link), "no-such-command"],
            env={"PATH": "/usr/bin:/bin"},
            cwd=self.made.root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        jsoncheck.check(done.stdout, done.returncode)
        self.assertEqual(done.returncode, 2, done.stdout)

    def test_changed_release_is_replaced_and_kept(self) -> None:
        """A changed file is set aside, not deleted."""
        self.setup_host()
        changed = (self.local / "bin/cabin1").resolve().parents[1]
        (changed / "lib/cabin1/state.py").write_text("# other\n", "utf-8")
        data = self.setup_host()
        self.assertEqual(data["changed"], "yes")
        self.assertNotEqual(
            (changed / "lib/cabin1/state.py").read_text("utf-8"), "# other\n"
        )
        aside = [p for p in changed.parent.iterdir() if ".changed-" in p.name]
        self.assertEqual(
            (aside[0] / "lib/cabin1/state.py").read_text("utf-8"), "# other\n"
        )
        self.assertTrue(data["warnings"])

    def test_foreign_command_file_is_not_replaced(self) -> None:
        """Something else at bin/cabin1 is reported and left alone."""
        (self.local / "bin/cabin1").write_text("mine\n", "utf-8")
        data = self.setup_host(8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual((self.local / "bin/cabin1").read_text("utf-8"), "mine\n")

    def test_image_is_checked(self) -> None:
        """The pinned image; a missing one is pulled by the first create."""
        self.assertTrue(self.setup_host()["image"]["cached"])
        self.fake.on("template", "ls", stdout="REPOSITORY  TAG  DIGEST\n")
        data = self.setup_host()
        self.assertFalse(data["image"]["cached"])
        self.assertTrue(data["warnings"])

    def test_image_is_found_by_its_digest(self) -> None:
        """Whatever sbx calls it: pulled by digest, it has no tag."""
        pin = contract.image_pin()
        other = "sha256:" + "0" * 64
        assembled = "docker.io/library/sandbox-kit-assembled"
        cases = ((assembled, pin.digest, True), ("dhi.io/sbx-templates", other, False))
        for repository, digest, cached in cases:
            with self.subTest(repository=repository, cached=cached):
                rows = (("REPOSITORY", "TAG", "DIGEST"), (repository, "-", digest))
                listing = "".join(f"{a:44}{b:8}{c}\n" for a, b, c in rows)
                self.fake.on("template", "ls", stdout=listing)
                self.assertIs(self.setup_host()["image"]["cached"], cached)

    def test_one_setup_at_a_time(self) -> None:
        """A second setup waits and then gives 5."""
        config = {"format": 1, "limits": {"lock_wait_s": 0}}
        (self.made.state / "config.json").write_text(json.dumps(config), "utf-8")
        with locks.file_lock(self.made.state / "locks/setup.lock") as held:
            self.assertTrue(held)
            data = self.setup_host(5)
        self.assertEqual(data["changed"], "no")
        self.assertFalse((self.local / "share").exists())

    def test_old_sbx_is_not_replaced(self) -> None:
        """Exit code 3, the owner is asked and nothing is touched."""
        self.fake.on("version", stdout="sbx version v0.56.0 abc (build 1)\n")
        data = self.setup_host(3)
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("--update-sbx", data["message"])
        self.assertEqual(data["changed"], "no")
        self.assertFalse((self.local / "share").exists())
        self.assertEqual(set(self.words()), {"version --no-input"})

    def test_signed_out(self) -> None:
        """Only the owner signs in."""
        self.fake.on("ls", exit=1, stderr="error: not signed in; run sbx login\n")
        data = self.setup_host(3)
        self.assertEqual(data["next"], "ask_owner")
        self.assertNotIn("settings set", self.words())


class DefaultsTest(SetupCase):
    """Design section 6: what setup applies and what it only reports."""

    def test_uninitialized_policy(self) -> None:
        """It is initialized to deny-all."""
        path = self.fake.data / "state.json"
        default = [
            r
            for r in json.loads(path.read_text("utf-8"))["rules"]
            if r["scope"] == "global"
        ]
        self.rules([])
        # The replaced sbx does not add the default rule itself: the first
        # listing is empty, later ones show the rule. The last fault wins.
        self.fake.on("policy", "ls", stdout=json.dumps({"rules": default}))
        self.fake.on("policy", "ls", stdout=json.dumps({"rules": []}), times=1)
        data = self.setup_host()
        self.assertIn("policy init", self.words())
        self.assertEqual(data["changed"], "yes")

    def test_other_policy_is_not_changed(self) -> None:
        """A policy that is initialized to something else is reported."""
        self.fake.add_rule(None, "**", "allow")
        rules = [r for r in self.fake.rules() if r["decision"] == "allow"]
        self.rules(rules)
        data = self.setup_host(8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("policy-deny-all", {f["check"] for f in data["findings"]})
        self.assertNotIn("policy init", self.words())
        self.assertEqual(self.fake.rules(), rules)

    def test_global_allow_rule_is_kept(self) -> None:
        """Rules of the owner are never removed; the rest is still done."""
        self.fake.add_rule(None, "example.com:443")
        before = snapshot.Snapshot.take(self.fake)
        data = self.setup_host(8)
        before.assert_same(snapshot.Snapshot.take(self.fake))
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("global-allow-rules", {f["check"] for f in data["findings"]})
        self.assertTrue((self.local / "bin/cabin1").is_symlink())

    def test_restart_needed_while_a_sandbox_runs(self) -> None:
        """T-38: reported; the daemon is never restarted."""
        self.fake.set_setting(FORWARDING, "true")
        self.fake.add_sandbox("other-work")
        data = self.setup_host(8)
        self.assertEqual(data["changed"], "yes")
        self.assertEqual(data["next"], "ask_owner")
        self.assertTrue(data["restart_needed"])
        self.assertEqual(data["running_sandboxes"], ["other-work"])
        self.assertIn("sbx daemon restart", data["message"])
        self.assertIn("settings set", self.words())
        self.assertNotIn("daemon restart", self.words())
        self.assertNotIn("daemon stop", self.words())
        second = self.setup_host()
        self.assertEqual(second["changed"], "no")

    def test_restart_is_the_owners_also_when_nothing_runs(self) -> None:
        """cabin1 never restarts the daemon."""
        self.fake.set_setting(FORWARDING, "true")
        data = self.setup_host(8)
        self.assertEqual(data["running_sandboxes"], [])
        self.assertNotIn("daemon restart", self.words())


# pylint: disable-next=too-few-public-methods  # a callable stand-in
class Tools:
    """``codesign`` and ``spctl`` of a test; other programs run."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.codesign = 0
        self.spctl = (0, "Sbx.app: accepted\nsource=Notarized Developer ID\n")
        self.real = setup.run_tool

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        name = Path(argv[0]).name
        if name not in ("codesign", "spctl"):
            return self.real(argv)
        self.calls.append(list(argv))
        code, text = self.spctl if name == "spctl" else (self.codesign, "")
        return subprocess.CompletedProcess(list(argv), code, "", text)


# pylint: disable-next=too-many-instance-attributes  # the parts of one install
class InstallCase(SetupCase):
    """A host without sbx and a release that is offered to it."""

    def setUp(self) -> None:
        super().setUp()
        script = self.fake.program.read_bytes()
        self.fake.program.unlink()  # sbx is missing now
        self.members = {
            "Sbx.app/Contents/MacOS/sbx": script,
            "Sbx.app/Contents/Info.plist": b"<plist/>\n",
            "bin/llmman": b"llmman\n",
            "LICENSE": b"license\n",
            "THIRD-PARTY-NOTICES": b"notices\n",
        }
        self.files: dict[str, bytes] = {}
        self.publish(self.members, LINKS)
        self.tools = Tools()
        self.releases = {"darwin-arm64": dict(RELEASE)}
        self.fetched: list[str] = []
        self.others: tuple[Path, ...] = ()
        self.path = f"{self.local / 'bin'}:/usr/bin:/bin"
        source = self.local / "source"
        for name in ("bin/cabin1", "lib/cabin1/one.py", "share/x.json"):
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(f"# {name}\n", "utf-8")
        self.source = source

    def publish(
        self, members: dict[str, bytes], links: dict[str, str] | None = None
    ) -> None:
        """Offer a release archive with its build record."""
        data = archive(members, links)
        self.files = {ARCHIVE: data, SUMS: build_record(data)}

    def fetch(self, url: str, target: Path) -> None:
        """Stand in for the download."""
        self.fetched.append(url)
        target.write_bytes(self.files[url])

    def here(self, code: int = 0) -> dict[str, Any]:
        """Run setup in this process."""
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"PATH": self.path}),
            mock.patch.object(contract, "state_root", lambda: self.made.state),
            mock.patch.object(setup, "load_policy", lambda: policy(self.releases)),
            mock.patch.object(setup, "fetch", self.fetch),
            mock.patch.object(setup, "run_tool", self.tools),
            mock.patch.object(setup, "running_release", lambda: self.source),
            mock.patch.object(setup, "OTHER_SBX", self.others),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            registry = contract.Registry.of(setup.COMMANDS)
            result = contract.main(["setup"], registry=registry, out=out)
        data = jsoncheck.check(out.getvalue(), result)
        self.assertEqual(result, code, data)
        return data

    def nothing_installed(self) -> None:
        """No link and no unpacked version."""
        self.assertFalse(os.path.lexists(self.local / "bin/sbx"))
        folder = self.local / "share/cabin1/sbx"
        left = list(folder.iterdir()) if folder.exists() else []
        self.assertEqual(left, [])


class InstallTest(InstallCase):
    """Design section 3: installing a missing sbx from the release."""

    def test_install(self) -> None:
        """Checked, unpacked into a versioned folder, linked and recorded."""
        data = self.here()
        link = self.local / "bin/sbx"
        app = self.local / "share/cabin1/sbx/0.57.0/Sbx.app"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), (app / "Contents/MacOS/sbx").resolve())
        digest = hashlib.sha256(self.files[ARCHIVE]).hexdigest()
        self.assertEqual(self.record()["sbx"], {"version": "0.57.0", "sha256": digest})
        self.assertEqual(data["sbx"], {"version": "0.57.0", "installed_now": True})
        self.assertEqual(self.fetched, [ARCHIVE, SUMS])
        self.assertEqual(len(self.tools.calls), 2)
        codesign, spctl = self.tools.calls[0], self.tools.calls[1]
        self.assertEqual(codesign[:4], [codesign[0], "--verify", "--deep", "--strict"])
        self.assertEqual(
            codesign[4],
            "-R=anchor apple generic and certificate leaf[subject.OU] = "
            '"9BNSXJN65R"',
        )
        self.assertTrue(codesign[5].endswith("/Sbx.app"))
        self.assertIn("--assess", spctl)
        self.fetched.clear()
        second = self.here()
        self.assertEqual((second["changed"], self.fetched), ("no", []))
        self.assertEqual(self.record()["sbx"]["sha256"], digest)

    def test_run_from_the_installed_release(self) -> None:
        """Nothing is copied; differences are left to the owner."""
        self.here()
        checkout = self.source
        self.source = (self.local / "bin/cabin1").resolve().parents[1]
        self.assertEqual(self.here()["changed"], "no")
        (checkout / "lib/cabin1/one.py").write_text("# newer\n", "utf-8")
        data = self.here(8)
        self.assertEqual({f["check"] for f in data["findings"]}, {"release-source"})
        self.assertEqual((data["changed"], data["next"]), ("no", "ask_owner"))
        (self.source / "lib/cabin1/one.py").write_text("# other\n", "utf-8")
        data = self.here(8)
        self.assertEqual({f["check"] for f in data["findings"]}, {"release-files"})

    def test_modified_archive(self) -> None:
        """T-03: the checksum fails and nothing is installed."""
        self.files[ARCHIVE] += b"x"
        data = self.here(8)
        self.assertIn("checksum", data["message"])
        self.assertEqual((data["next"], data["changed"]), ("ask_owner", "no"))
        self.nothing_installed()
        self.assertEqual(self.tools.calls, [])

    def test_other_signer(self) -> None:
        """T-03: a signature of another developer installs nothing."""
        self.tools.codesign = 3
        data = self.here(8)
        self.assertIn("sign", data["message"])
        self.nothing_installed()

    def test_not_notarized(self) -> None:
        """A rejection, or an assessment that accepts anything, installs nothing."""
        for answer in (
            (3, "Sbx.app: rejected\n"),
            (0, "Sbx.app: accepted\noverride=security disabled\n"),
        ):
            with self.subTest(answer=answer):
                self.tools.spctl = answer
                self.assertIn("notariz", self.here(8)["message"])
                self.nothing_installed()

    def test_failed_download(self) -> None:
        """A partial download is never linked, and repeating can help."""

        def broken(url: str, target: Path) -> None:
            target.write_bytes(b"part")
            raise OSError(f"connection reset: {url}")

        with mock.patch.object(self, "fetch", broken):
            data = self.here(10)
        self.assertTrue(data["retryable"])
        self.nothing_installed()

    def test_bad_archives(self) -> None:
        """Paths that leave the folder, and a program outside the signed app."""
        for members, binary in (
            ({**self.members, "../escape": b"x"}, "Contents/MacOS/sbx"),
            (self.members, "../sbx"),
            ({"Other.app/x": b"x"}, "Contents/MacOS/sbx"),
        ):
            with self.subTest(members=sorted(members), binary=binary):
                self.publish(members)
                self.releases["darwin-arm64"]["binary"] = binary
                self.here(8)
                self.nothing_installed()
        self.assertEqual(list(self.local.rglob("escape")), [])

    def test_release_location_is_that_of_the_design(self) -> None:
        """Another place for the archive is refused before any download."""
        self.releases["darwin-arm64"]["archive"] = "https://example.com/sbx.tar.gz"
        self.here(8)
        self.assertEqual(self.fetched, [])

    def test_unknown_release(self) -> None:
        """Without file names for the platform the owner installs sbx."""
        self.releases = {}
        data = self.here(3)
        self.assertEqual(data["next"], "ask_owner")
        self.assertEqual(self.fetched, [])
        self.nothing_installed()

    def test_bin_folder_not_on_path(self) -> None:
        """Installed once; the owner adds the folder, nothing is edited."""
        self.path = "/usr/bin:/bin"
        data = self.here(3)
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("PATH", data["message"])
        self.assertTrue((self.local / "bin/sbx").is_symlink())
        self.fetched.clear()
        again = self.here(3)
        self.assertEqual((again["changed"], self.fetched), ("no", []))

    def test_installed_elsewhere(self) -> None:
        """An installed version that is not on PATH is never doubled."""
        other = self.local / "elsewhere-sbx"
        other.write_text("x", "utf-8")
        self.others = (other,)
        data = self.here(3)
        self.assertIn("PATH", data["message"])
        self.assertEqual(self.fetched, [])
        self.nothing_installed()

    def test_something_else_at_the_link(self) -> None:
        """A file that cabin1 did not make is not replaced."""
        (self.local / "bin/sbx").write_text("mine\n", "utf-8")
        self.here(3)
        self.assertEqual((self.local / "bin/sbx").read_text("utf-8"), "mine\n")
        self.assertEqual(self.fetched, [])

    def test_never_downgrades(self) -> None:
        """A newer version was installed before: the owner decides."""
        self.here()
        path = self.made.state / "install.json"
        record = self.record()
        record["sbx"]["version"] = "0.58.0"
        path.write_text(json.dumps(record), "utf-8")
        (self.local / "bin/sbx").unlink()
        self.fetched.clear()
        data = self.here(3)
        self.assertIn("0.58.0", data["message"])
        self.assertEqual(self.fetched, [])


class BuildRecordTest(InstallCase):
    """The checksum file of a release is the build record of its platform."""

    def refuses_record(self, record: bytes, words: str) -> None:
        """Setup with this build record installs nothing and says why."""
        self.files[SUMS] = record
        data = self.here(8)
        self.assertIn(words, data["message"])
        self.assertEqual((data["next"], data["changed"]), ("ask_owner", "no"))
        self.nothing_installed()
        self.assertEqual(self.tools.calls, [])

    def test_record_without_the_archive(self) -> None:
        """A checksum of another file does not count."""
        other = [listed("other.tar.gz", self.files[ARCHIVE])]
        record = build_record(self.files[ARCHIVE], artifacts=other)
        self.refuses_record(record, "exactly once")

    def test_archive_listed_twice(self) -> None:
        """Also when both entries, or one of them, name the right checksum."""
        data = self.files[ARCHIVE]
        for second in (data, b"other"):
            with self.subTest(same=second == data):
                twice = [listed(ARCHIVE_NAME, data), listed(ARCHIVE_NAME, second)]
                self.refuses_record(build_record(data, artifacts=twice), "exactly once")

    def test_record_of_another_build(self) -> None:
        """Format, version, operating system and processor have to match."""
        for changes in (
            {"schema_version": 2},
            {"version": "v0.56.0"},
            {"version": "0.57.0"},
            {"os": "linux"},
            {"arch": "amd64"},
        ):
            with self.subTest(changes=changes):
                record = build_record(self.files[ARCHIVE], **changes)
                self.refuses_record(record, "version and platform")

    def test_record_that_does_not_parse(self) -> None:
        """Anything but a complete build record is refused."""
        data = self.files[ARCHIVE]
        digest = hashlib.sha256(data).hexdigest()
        for record in (
            b"",
            f"{digest}  {ARCHIVE_NAME}\n".encode(),  # a text checksum file
            b"\xff\xfe\x00",
            b"[" * 100_000,
            b"[]",
            b'{"version": "v0.57.0"}',
            build_record(data, artifacts=7),
            build_record(data, artifacts=[ARCHIVE_NAME]),
            build_record(data, artifacts=[{"name": ARCHIVE_NAME}]),
        ):
            with self.subTest(record=record[:60]):
                self.refuses_record(record, "cannot be read")


class PublishingTest(SetupCase):
    """T-95: what publishing still needs (design 13 and 15); it never blocks."""

    def test_each_missing_step_is_named(self) -> None:
        """With its command; branch protection as optional. No prompt, exit 0."""
        data = self.setup_host()
        publishing = data["publishing"]
        self.assertEqual(
            [(step["check"], step["command"]) for step in publishing["missing"]],
            [
                ("approval-key-missing", "cabin1 setup approval-key"),
                ("github-app-missing", "cabin1 setup github-app"),
            ],
        )
        for step in publishing["missing"]:
            self.assertIn(step["message"], data["warnings"])
        self.assertEqual(
            publishing["branch_protection"],
            {
                "optional": True,
                "command": "cabin1 setup branch-protection --repo NAME",
            },
        )
        self.assertEqual(self.setup_host()["changed"], "no")

    def test_steps_that_are_done(self) -> None:
        """Nothing is named that is there."""
        for name in ("approval-key", "approval-key.pub"):
            (self.made.state / name).write_text("stand-in\n", "utf-8")
        data = self.setup_host()
        self.assertEqual(
            [step["check"] for step in data["publishing"]["missing"]],
            ["github-app-missing"],
        )

    def test_it_is_named_also_when_setup_is_refused(self) -> None:
        """A failed setup still says what publishing needs."""
        (self.local / "bin/cabin1").write_text("mine\n", "utf-8")
        data = self.setup_host(8)
        self.assertEqual(len(data["publishing"]["missing"]), 2)


class SeamTest(unittest.TestCase):
    """The real download and the real signature check, without a network."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)

    @unittest.skipUnless(OTHER_APP.exists(), "needs macOS")
    def test_real_codesign_refuses_another_developer(self) -> None:
        """T-03: a valid signature of another developer is not enough."""
        valid = subprocess.run(  # nosec B603  # codesign on a system app
            ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(OTHER_APP)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)
        with self.assertRaises(contract.CabinError) as refused:
            setup.verify_signature(OTHER_APP)
        self.assertEqual(refused.exception.code, contract.Exit.REFUSED)
        # 3 is the requirement; a requirement that cannot be read gives 2.
        done = setup.run_tool(setup.codesign_command(OTHER_APP))
        self.assertEqual(done.returncode, 3, done.stderr)

    def test_download_is_https_only(self) -> None:
        """Another scheme is refused before anything is opened."""
        target = self.made.root / "file"
        for url in ("http://github.com/x", "file:///etc/hosts"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    setup.fetch(url, target)
        self.assertFalse(target.exists())

    def test_download_that_ends_early(self) -> None:
        """Fewer bytes than announced is a failure."""

        class Answer(io.BytesIO):
            """A response that announces more than it gives."""

            headers = {"Content-Length": "10"}

            def geturl(self) -> str:
                """Return the address."""
                return ARCHIVE

        with mock.patch("urllib.request.urlopen", lambda *a, **k: Answer(b"part")):
            with self.assertRaises(OSError):
                setup.fetch(ARCHIVE, self.made.root / "file")

    def test_shipped_policy(self) -> None:
        """The versions of the design and the confirmed release files only."""
        shipped = setup.load_policy()
        self.assertEqual(shipped["sbx"]["minimum_version"], "0.57.0")
        self.assertEqual(shipped["sbx"]["tested_version"], "0.57.0")
        download = setup.RELEASES + "v0.57.0/"
        self.assertEqual(
            shipped["sbx"]["releases"],
            {
                "darwin-arm64": {
                    "version": "0.57.0",
                    "archive": download + "DockerSandboxes-darwin.tar.gz",
                    "checksums": download + "DockerSandboxes-darwin-arm64.build.json",
                    "app": "Sbx.app",
                    "binary": "Contents/MacOS/sbx",
                }
            },
        )
        self.assertEqual(shipped["image_tools"]["python3"], {"version": "3.14"})

    def test_release_is_for_apple_silicon_only(self) -> None:
        """The key of this host is darwin-arm64; other hosts have no release."""
        shipped = setup.load_policy()
        for system, machine, named in (
            ("darwin", "arm64", True),
            ("darwin", "x86_64", False),
            ("linux", "arm64", False),
            ("linux", "aarch64", False),
        ):
            with (
                self.subTest(system=system, machine=machine),
                mock.patch.object(sys, "platform", system),
                mock.patch("platform.machine", return_value=machine),
            ):
                release = setup.release_for_host(shipped)
                self.assertEqual(release is not None, named)


if __name__ == "__main__":
    unittest.main()
