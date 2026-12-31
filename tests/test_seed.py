"""Tests of ``cabin1 seed`` (unit D2, design 10 "Seeding" and 11).

cabin1 and its worker run as real processes. The replaced sbx of these tests
also runs the Python scripts that are meant for the sandbox, in a folder of the
host that stands for the project.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tarfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from kit import common, env, guard, jsoncheck, processes
from test_repos import Source, register

from cabin1 import contract, manifest, seed, state

PROJECT = "t-1"
SEED = ("seed", "--project", PROJECT, "--repo", "demo")
STEPS = ("fetch", "copy", "verify", "move", "backup")
STAGE = ".cabin1-seed"
POINTER = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:" + b"a" * 64 + b"\nsize 123456\n"
)
# Not a real object: the commit of a submodule is never looked up.
MODULE_COMMIT = "1" * 40
SEEDED = {
    ".gitattributes": ("100644", b"notes.txt export-ignore\nv.txt export-subst\n"),
    "a.txt": ("100644", b"a\n"),
    "dir/b c.txt": ("100644", b"b\n"),
    "link": ("120000", b"a.txt"),
    "notes.txt": ("100644", b"notes\n"),
    "tool.sh": ("100755", b"#!/bin/sh\n"),
    "v.txt": ("100644", b"$Format:%H$\n"),
}
SKIPPED = [
    {"path": "model.bin", "reason": "lfs"},
    {"path": "node_modules/kept.js", "reason": "excluded"},
    {"path": "vendor/sub", "reason": "submodule"},
]
_BOXED = """#!{python} -BI
# {marker}
import contextlib, io, json, os, subprocess, sys
sys.path.insert(0, {tests!r})
from kit.fakesbx import main
argv = sys.argv[1:]
answer = io.StringIO()
with contextlib.redirect_stdout(answer):
    code = main({data!r}, argv)
if code != 0 or argv[:1] != ["exec"] or "python3" not in argv:
    sys.stdout.write(answer.getvalue())
else:  # the script runs for real and gives the output itself
    with open(os.path.join({data!r}, "calls.jsonl")) as log:
        mine = [c for c in map(json.loads, log) if c["pid"] == os.getpid()]
    given = mine[-1]["stdin_file"]
    with open(given or os.devnull, "rb") as stdin:
        inner = [sys.executable, *argv[argv.index("python3") + 1:]]
        code = subprocess.run(inner, cwd={box!r}, stdin=stdin).returncode
    arrived = os.path.join({box!r}, "..", {stage!r}, "a.txt")
    if os.path.exists({spoil!r}) and os.path.isfile(arrived):
        with open(arrived, "w") as changed:
            changed.write("spoiled")
        os.remove({spoil!r})
    # Fixed times, so that two runs give the same backup.
    for folder, folders, files in os.walk(os.path.dirname({box!r})):
        for name in ["."] + folders + files:
            os.utime(os.path.join(folder, name), (0, 0), follow_symlinks=False)
sys.exit(code)
"""


def fill(source: Source) -> str:
    """Commit the files of the tests; return the commit."""
    for name, (mode, content) in SEEDED.items():
        if mode != "120000":
            source.write(name, content, 0o755 if mode == "100755" else 0o644)
    os.symlink("a.txt", source.path / "link")
    source.write("node_modules/kept.js", b"1\n")
    source.write("model.bin", POINTER)
    source.git("add", "-A", "-f", ".")
    source.git(
        "update-index", "--add", "--cacheinfo", f"160000,{MODULE_COMMIT},vendor/sub"
    )
    return source.commit("one", everything=False)


def box_of(made: env.Env) -> Path:
    """The folder that stands for the project in the sandbox."""
    return made.root / "box" / "workspace"


def boxed(made: env.Env) -> None:
    """Let the replaced sbx run the sandbox scripts in a folder of the host."""
    box_of(made).mkdir(parents=True)
    made.fake.program.write_text(
        _BOXED.format(
            python=sys.executable,
            marker=guard.FAKE_MARKER,
            tests=str(Path(__file__).resolve().parent),
            data=str(made.fake.data),
            box=str(box_of(made)),
            stage=STAGE,
            spoil=str(made.root / "spoil"),
        ),
        "utf-8",
    )


def contents(folder: Path) -> dict[str, tuple[str, bytes]]:
    """Return every file and link below a folder with mode and content."""
    found = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink():
            found[name] = ("120000", os.readlink(path).encode())
        elif path.is_file():
            executable = path.stat().st_mode & stat.S_IXUSR
            found[name] = ("100755" if executable else "100644", path.read_bytes())
    return found


class SeedCase(unittest.TestCase):
    """A test host with an approved repository and a project."""

    def setUp(self) -> None:
        self.source = Source(self)
        self.commit = fill(self.source)
        self.env = self.make_env()

    def make_env(self, project: bool = True) -> env.Env:
        """Return a host with the repository approved, removed after the test."""
        made = env.Env()
        self.addCleanup(made.close)
        boxed(made)
        register(made, self.source)
        if project:
            common.make_project(made)
        made.clear_trace()
        return made

    def configure(self, **limits: int) -> None:
        """Write the owner configuration."""
        config = {"format": contract.FORMAT, "limits": limits}
        (self.env.state / "config.json").write_text(json.dumps(config), "utf-8")

    def seed(self, *extra: str, code: int = 0, **options: Any) -> dict[str, Any]:
        """Run ``seed``, check exit code and JSON, and return the object."""
        result = self.env.run(*SEED, *extra, **options)
        self.env.settle()
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data

    def run_cabin1(self, *argv: str, code: int = 0) -> dict[str, Any]:
        """Run another command."""
        result = self.env.run(*argv)
        self.env.settle()
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, code, f"{data}\n{result.stderr}")
        return data

    def box(self) -> dict[str, tuple[str, bytes]]:
        """Return the files of the project."""
        return contents(box_of(self.env))

    def put(self, name: str, content: bytes) -> None:
        """Write a file in the project, as an agent does."""
        (box_of(self.env) / name).write_bytes(content)

    def empty(self) -> None:
        """Remove every file of the project."""
        shutil.rmtree(box_of(self.env))
        box_of(self.env).mkdir()

    def stage_left(self) -> bool:
        """Tell whether the staging folder in the sandbox is still there."""
        return (box_of(self.env).parent / STAGE).exists()

    def folder(self, name: str) -> list[dict[str, Any]]:
        """Return the records of one folder of the project."""
        found = (self.env.state / "projects" / PROJECT / name).glob("*.json")
        return [json.loads(path.read_text("utf-8")) for path in sorted(found)]

    def recorded(self) -> Any:
        """Return the seed of the project record."""
        path = self.env.state / "projects" / PROJECT / "project.json"
        return json.loads(path.read_text("utf-8"))["seed"]

    def backups(self) -> list[str]:
        """Return the origin of each backup."""
        return [record["origin"] for record in self.folder("backups")]

    def info(self) -> dict[str, str]:
        """What a seed of the first commit records."""
        return {"repo": "demo", "ref": "main", "commit": self.commit}

    def assert_unfilled(self) -> None:
        """The project holds nothing and no seed is recorded."""
        self.assertEqual(self.box(), {})
        self.assertIsNone(self.recorded())
        self.assertFalse(self.stage_left())


class SeedTest(SeedCase):
    """A project that is filled."""

    def test_the_project_is_filled(self) -> None:
        """Files, modes and links arrive; the rest is listed; records are kept."""
        data = self.seed()
        self.assertEqual(self.box(), SEEDED)
        self.assertFalse(self.stage_left())
        self.assertEqual(
            (data["project"], data["repo"], data["ref"], data["commit"]),
            (PROJECT, "demo", "main", self.commit),
        )
        self.assertEqual((data["files"], data["changed"]), (len(SEEDED), "yes"))
        self.assertEqual(data["skipped"], SKIPPED)
        self.assertEqual(self.recorded(), self.info())
        self.assertEqual(self.folder("operations"), [])
        self.assertEqual(
            [(j["kind"], j["state"]) for j in self.folder("jobs")],
            [("seed", "succeeded")],
        )
        job = self.run_cabin1("job", "--project", PROJECT, "--id", data["job"])
        self.assertEqual(job["job"]["data"]["result"]["commit"], self.commit)
        self.assertEqual(
            list((self.env.state / "projects" / PROJECT).glob("seed-files")), []
        )

    def test_the_manifest_matches_the_project(self) -> None:
        """Export attributes change nothing: a submit would be empty (T-15)."""
        self.seed()
        with mock.patch.object(contract, "state_root", lambda: self.env.state):
            found = manifest.load(PROJECT, [])
        if found is None:
            self.fail("there is no seed manifest")
        self.assertEqual((found.commit, found.ref), (self.commit, "main"))
        current = {
            name: (mode, manifest.blob_hash(content, self.commit))
            for name, (mode, content) in self.box().items()
        }
        self.assertEqual(
            manifest.diff(found, current, manifest.DEFAULT_EXCLUDED),
            manifest.Changes(),
        )
        self.assertEqual(
            [{"path": i.path, "reason": i.skipped} for i in found.skipped()], SKIPPED
        )

    def test_the_seed_state_is_backed_up(self) -> None:
        """One backup of origin seed."""
        self.seed()
        self.assertEqual(self.backups(), ["seed"])

    def test_no_credential_or_git_folder_enters_the_sandbox(self) -> None:
        """Only the files of the commit; no variable of the host."""
        with mock.patch.dict(os.environ, dict.fromkeys(["CABIN1_TEST_TOKEN"], "x")):
            self.seed()
        self.assertNotIn(".git", [p.name for p in box_of(self.env).iterdir()])
        for call in self.env.fake.calls():
            self.assertNotIn("CABIN1_TEST_TOKEN", call["env"])

    def test_repeating_changes_nothing(self) -> None:
        """The same commit again, also after work in the project."""
        self.seed()
        self.put("work.txt", b"mine\n")
        before = self.box()
        data = self.seed()
        self.assertEqual(data["commit"], self.commit)
        self.seed("--ref", self.commit)
        self.assertEqual(self.box(), before)
        self.assertEqual(self.backups(), ["seed"])

    def test_an_emptied_project_is_filled_again(self) -> None:
        """Seeding fills an empty project."""
        self.seed()
        self.empty()
        self.seed()
        self.assertEqual(self.box(), SEEDED)

    def test_another_commit_is_refused(self) -> None:
        """A seeded project keeps its files (5)."""
        self.seed()
        self.source.write("a.txt", b"moved on\n")
        self.source.commit("two")
        data = self.seed(code=5)
        self.assertIsNone(data["active"])
        self.assertEqual(self.box(), SEEDED)
        self.assertEqual(self.recorded(), self.info())

    def test_a_ref(self) -> None:
        """``--ref`` names what is seeded."""
        self.source.git("tag", "v1")
        self.source.write("a.txt", b"moved on\n")
        self.source.commit("two")
        data = self.seed("--ref", "v1")
        self.assertEqual((data["ref"], data["commit"]), ("v1", self.commit))
        self.assertEqual(self.box(), SEEDED)


class RefusedTest(SeedCase):
    """What is refused leaves the project as it was."""

    def test_filled_before_the_move(self) -> None:
        """Nothing is overwritten and the project does not count as seeded."""
        running = self.env.start(*SEED, pause_at="move")
        running.wait_until_paused()
        self.put(".hidden", b"mine\n")
        running.release()
        done = running.finish()
        self.assertEqual(done.code, 5, done.stdout)
        record = self.env.state / "projects" / PROJECT / "project.json"
        self.assertIsNone(json.loads(record.read_text("utf-8"))["seed"])
        self.assertEqual(self.box(), {".hidden": ("100644", b"mine\n")})

    def test_not_empty(self) -> None:
        """Exit code 5; the next command shows the files."""
        self.put(".hidden", b"mine\n")
        result = self.env.run(*SEED)
        self.env.settle()
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 5, data)
        self.assertEqual(data["next"], "cabin1 exec --project t-1 -- ls -la")
        self.assertEqual(self.box(), {".hidden": ("100644", b"mine\n")})
        self.assertEqual((self.folder("operations"), self.recorded()), ([], None))
        jsoncheck.follow_next(self.env, result)
        job = self.run_cabin1("job", "--project", PROJECT, "--list")["jobs"][0]
        self.assertEqual(job["state"], "failed")

    def test_unknown_names(self) -> None:
        """An unknown project, repository or ref gives 4 and seeds nothing."""
        for argv in (
            ("seed", "--project", "t-none", "--repo", "demo"),
            ("seed", "--project", PROJECT, "--repo", "none"),
        ):
            data = self.run_cabin1(*argv, code=4)
            self.assertEqual(data["changed"], "no")
        self.seed("--ref", "nope", code=4)
        self.assert_unfilled()
        self.assertEqual(self.folder("operations"), [])

    def test_invalid_ref(self) -> None:
        """A ref is a name or a whole commit, never an option or a range."""
        for ref in ("-x", "a..b", "main~1", "HEAD^", "a b", "x:y", ""):
            with self.subTest(ref=ref):
                self.seed(f"--ref={ref}", code=2)

    def test_damaged_registry(self) -> None:
        """The registry is not guessed (T-53)."""
        (self.env.state / "repos.json").write_text("{broken", "utf-8")
        data = self.seed(code=3)
        self.assertEqual(data["next"], "ask_owner")
        self.assert_unfilled()

    def test_low_disk(self) -> None:
        """Exit code 3 before anything (T-51)."""
        self.configure(min_free_disk_gib=10**9)
        data = self.seed(code=3)
        self.assertEqual(data["changed"], "no")
        self.assertEqual(self.folder("jobs"), [])

    def test_blocked_host(self) -> None:
        """Exit code 8."""
        self.env.fake.add_rule(None, "example.com:443")
        self.seed(code=8)
        self.assert_unfilled()

    def refused_repository(self, expected: str) -> None:
        """Seed the changed repository, which must be refused."""
        data = self.seed(code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn(expected, json.dumps(data))
        self.assert_unfilled()
        self.assertEqual(self.folder("operations"), [])

    def test_link_that_leaves_the_project(self) -> None:
        """The publishing rules (design 12)."""
        os.symlink("../../outside", self.source.path / "escape")
        self.source.commit()
        self.refused_repository("escape")

    def test_names_that_differ_only_by_case(self) -> None:
        """The publishing rules (design 12)."""
        self.source.add_entry("100644", "A.TXT", b"other\n")
        self.source.commit(everything=False)
        # Of the two names, the later one of the tree is reported.
        self.refused_repository(
            '"path": "a.txt", "reason": "differs only by case or Unicode normalization"'
        )

    def test_control_character_in_a_name(self) -> None:
        """Such a name is not copied."""
        self.source.add_entry("100644", "a\nb", b"x\n")
        self.source.commit(everything=False)
        self.refused_repository("control")

    def test_too_many_files(self) -> None:
        """What could not be copied out again is not copied in."""
        self.configure(copy_out_max_entries=3)
        self.refused_repository("copy_out_max_entries")

    def test_too_many_bytes(self) -> None:
        """The size limit counts the files together."""
        self.configure(copy_out_max_bytes=10)
        self.refused_repository("copy_out_max_bytes")

    def test_cut_off_is_temporary(self) -> None:
        """Seed is not the user's command, so it is safe to repeat: 10, not 11."""
        self.env.fake.on(
            "exec",
            contains="../" + STAGE,
            exit=1,
            stderr="error: sandboxd connection lost\n",
            times=1,
        )
        data = self.seed(code=10)
        self.assertTrue(data["retryable"])
        self.run_cabin1("exec", "--project", PROJECT, "--", "true")
        self.assert_unfilled()

    def test_a_copy_that_differs(self) -> None:
        """It is read back before it is moved; the repeat succeeds."""
        (self.env.root / "spoil").touch()
        data = self.seed(code=10)
        self.assertTrue(data["retryable"])
        self.assertEqual(self.box(), {})
        self.assertIsNone(self.recorded())
        self.run_cabin1("exec", "--project", PROJECT, "--", "true")
        self.assert_unfilled()
        self.assertEqual(self.folder("operations"), [])


class InterruptedTest(SeedCase):
    """A seed that does not come to its end (design 11)."""

    def killed(self, step: str) -> None:
        """Run ``seed`` until its worker is killed at the step."""
        self.env.clear_trace()
        self.env.run(*SEED, stop_at=step)
        self.env.settle()
        self.assertTrue(self.env.killed.exists(), f"{step} was not reached")
        self.env.killed.unlink()

    def test_the_next_command_settles(self) -> None:
        """The job is lost, the staging folder cleared, the project empty."""
        for step in ("fetch", "copy", "verify", "move"):
            with self.subTest(step=step):
                self.env = self.make_env()
                self.killed(step)
                data = self.run_cabin1("exec", "--project", PROJECT, "--", "true")
                self.assertTrue(data["warnings"])
                self.assert_unfilled()
                self.assertEqual(self.folder("operations"), [])
                jobs = sorted((j["kind"], j["state"]) for j in self.folder("jobs"))
                # ``exec`` ends with a recovery point: there is no backup (D-15).
                self.assertEqual(jobs, [("backup", "succeeded"), ("seed", "lost")])

    def test_moved_files_are_kept(self) -> None:
        """Interrupted after the move, the seed is finished with its backup."""
        self.killed("backup")
        self.assertEqual(self.box(), SEEDED)
        self.run_cabin1("exec", "--project", PROJECT, "--", "true")
        self.assertEqual(self.recorded(), self.info())
        self.assertEqual(self.folder("operations"), [])
        self.assertEqual(self.backups(), ["seed"])

    def outcome(self) -> tuple[Any, ...]:
        """What an interrupted and an uninterrupted seed have in common."""
        return self.box(), self.stage_left(), self.recorded(), self.backups()

    def test_every_step(self) -> None:
        """Stop at every step, repeat, compare (T-43)."""
        self.env.clear_trace()
        self.seed()
        self.assertEqual(tuple(dict.fromkeys(self.env.steps_reached())), STEPS)
        expected = self.outcome()
        self.assertEqual(expected, (SEEDED, False, self.info(), ["seed"]))
        for step in STEPS:
            with self.subTest(step=step):
                self.env = self.make_env()
                self.killed(step)
                self.seed()
                self.assertEqual(self.outcome(), expected)
                self.assertEqual(self.folder("operations"), [])

    def test_stop_cancels(self) -> None:
        """A cancelled seed does not start the sandbox again."""
        running = self.env.start(*SEED, pause_at="copy")
        running.wait_until_paused()
        stopping = self.env.start("stop", "--project", PROJECT)
        sandbox = contract.sandbox_name(PROJECT)
        self.wait_for_status(sandbox, "stopped")
        running.release()
        result = running.finish()
        self.assertEqual(stopping.finish().code, 0)
        self.env.settle()
        data = jsoncheck.check(result.stdout, result.code)
        self.assertEqual((result.code, data["retryable"]), (10, True), data)
        self.assertEqual(self.env.fake.sandboxes()[sandbox]["status"], "stopped")
        self.assertEqual(self.box(), {})

    def wait_for_status(self, sandbox: str, status: str) -> None:
        """Wait until ``stop`` stopped the sandbox."""
        self.env.fake.wait_for_call("stop")
        end = contract.Deadline.after(30)
        while self.env.fake.sandboxes()[sandbox]["status"] != status:
            self.assertFalse(end.expired())
            contract.clock().sleep(0.02)


class CommonTest(SeedCase):
    """The common tests of every command, with an approved repository.

    The common tests of unit C0 do not approve one, which ``seed`` needs.
    """

    def command(self) -> contract.Command:
        """The description of ``seed``."""
        return seed.COMMANDS[0]

    def test_invalid_input_and_errors(self) -> None:
        """Common tests 1, 2 and 5."""
        common.check_invalid_input(self.env, self.command())
        common.check_unexpected_error(self.env, self.command())
        common.check_unknown_project(self.env, self.command())

    def test_missing_sbx(self) -> None:
        """Exit code 3."""
        common.check_missing_sbx(self.make_env(project=False), self.command())

    def test_unreachable_sbx(self) -> None:
        """Exit code 10."""
        common.check_unreachable_sbx(self.env, self.command())

    def test_blocked_and_old(self) -> None:
        """Exit codes 8 and 3."""
        common.check_blocked_host(self.env, self.command())
        other = self.make_env()
        other.fake.on("version", stdout="sbx version v0.56.0 abc (build 1)\n")
        result = other.run(*SEED)
        jsoncheck.check(result.stdout, result.code)
        self.assertEqual(result.code, 3, result.stdout)

    def test_interruption(self) -> None:
        """Common test 4, with the recovery stopped as well."""
        common.check_command_interruption(self.make_env, self.command())

    def test_beside_exec(self) -> None:
        """Seed takes the project alone."""
        run = ("exec", "--project", PROJECT, "--", "true")
        processes.check_excluded(self.env, run, "exec", (*SEED, "--wait", "0"))
        other = self.make_env()
        processes.check_excluded(other, SEED, "fetch", (*run, "--wait", "0"))


class ManifestTest(SeedCase):
    """The seed manifest on the host (design 10)."""

    def test_a_lost_manifest_is_rebuilt(self) -> None:
        """From the base commit in the mirror cache."""
        with mock.patch.object(contract, "state_root", lambda: self.env.state):
            ctx = contract.Context(seed.COMMANDS[0], {"project": PROJECT})
            with self.assertRaises(contract.CabinError) as caught:
                seed.load_manifest(ctx, PROJECT)
            self.assertEqual(caught.exception.code, contract.Exit.NOT_FOUND)
        self.put("x", b"x")
        self.seed(code=5)  # fetches the mirror
        with mock.patch.object(contract, "state_root", lambda: self.env.state):
            record = state.load_project(PROJECT, [])
            if record is None:
                self.fail("there is no project record")
            record["seed"] = contract.SeedInfo(
                repo="demo", ref="main", commit=self.commit
            )
            state.save_project(record)
            found = seed.load_manifest(ctx, PROJECT)
            self.assertEqual(found.commit, self.commit)
            self.assertEqual(
                sorted(item.path for item in found.seeded()), sorted(SEEDED)
            )
            self.assertEqual(manifest.load(PROJECT, []), found)
            self.assertTrue(ctx.warnings)


class LostManifestTest(SeedCase):
    """``backup`` and ``rm`` rebuild a lost or damaged seed manifest (design 10)."""

    def manifest_file(self) -> Path:
        """Return where the host keeps the seed manifest."""
        return self.env.state / "projects" / PROJECT / "seed-manifest.json"

    def seeded(self, how: str) -> None:
        """Seed, work on a tracked file of an excluded folder, lose the manifest."""
        self.env = self.make_env()
        self.seed()
        (box_of(self.env) / "node_modules").mkdir()
        self.put("node_modules/kept.js", b"work\n")
        for copy in self.manifest_file().parent.glob("seed-manifest.json*"):
            copy.unlink()
        if how == "damaged":
            self.manifest_file().write_text("{broken", "utf-8")

    def stored(self, item: str) -> tuple[Any, bytes]:
        """Return the seed manifest and the tracked file that a backup holds."""
        path = self.env.state / "projects" / PROJECT / "backups" / f"{item}.tar"
        with tarfile.open(path) as archive:
            held = {m.name: m for m in archive.getmembers()}
            seed_file = archive.extractfile(held["cabin1/seed.json"])
            kept = held.get("files/node_modules/kept.js")
            found = archive.extractfile(kept) if kept else None
            if seed_file is None:
                self.fail("the backup has no seed member")
            return json.loads(seed_file.read()), found.read() if found else b""

    def assert_complete(self, item: str) -> None:
        """The backup holds the tracked file and the rebuilt manifest."""
        value, kept = self.stored(item)
        self.assertEqual(kept, b"work\n")
        self.assertEqual((value or {}).get("commit"), self.commit)
        self.assertTrue(self.manifest_file().is_file())

    def test_backup(self) -> None:
        """The backup is complete and says what was rebuilt."""
        for how in ("lost", "damaged"):
            with self.subTest(how=how):
                self.seeded(how)
                data = self.run_cabin1("backup", "--project", PROJECT)
                self.assert_complete(data["backup"]["id"])
                self.assertIn("rebuilt", " ".join(data["warnings"]))

    def test_rm(self) -> None:
        """The seed backup is not taken for the current files."""
        for how in ("lost", "damaged"):
            with self.subTest(how=how):
                self.seeded(how)
                data = self.run_cabin1("rm", "--project", PROJECT)
                value, kept = self.stored(data["backup"])
                self.assertEqual(kept, b"work\n")
                self.assertEqual((value or {}).get("commit"), self.commit)
                self.assertIn("hold tracked files", " ".join(data["warnings"]))

    def test_no_backup_if_it_cannot_be_rebuilt(self) -> None:
        """What is tracked is not known then, so nothing is removed."""
        self.seeded("lost")
        shutil.rmtree(self.env.state / "mirrors")
        sandbox = contract.sandbox_name(PROJECT)
        self.run_cabin1("backup", "--project", PROJECT, code=8)
        data = self.run_cabin1("rm", "--project", PROJECT, code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("seed manifest", data["message"])
        self.assertIn(sandbox, self.env.fake.sandboxes())
        self.assertEqual(self.backups(), ["seed"])
        self.assertEqual(self.folder("operations"), [])


if __name__ == "__main__":
    unittest.main()
