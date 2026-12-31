"""Tests of publish candidates (unit P1, design 12 points 2 to 5 and 8).

The export of the sandbox is built here as a tar archive, the approved
repository is a real one in a temporary folder, and the mirror of it is read as
after a seed. No sandbox is used.
"""

# One file on purpose: unit P1 owns these tests only.
# pylint: disable=too-many-lines
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess  # nosec B404  # builds the repositories of the tests
import sys
import tarfile
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path

from cabin1 import candidate, contract, copy, manifest, repos, state

GIT = "/usr/bin/git"
PROJECT = "t-1"
POINTER = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:" + b"a" * 64 + b"\nsize 123456\n"
)
IGNORE = b".env\nbuild/\n*.log\n!keep.log\n"

# Path to (mode, content) of the base commit. A link's content is its target.
BASE: dict[str, tuple[str, bytes]] = {
    ".gitattributes": ("100644", b"hidden.txt export-ignore\nv.txt export-subst\n"),
    ".gitignore": ("100644", IGNORE),
    "README.md": ("100644", b"read me\n"),
    "hidden.txt": ("100644", b"not in an archive\n"),
    "v.txt": ("100644", b"$Format:%H$\n"),
    "bin/run.sh": ("100755", b"#!/bin/sh\necho run\n"),
    "src/app.py": ("100644", b"print('one')\nprint('two')\n"),
    "src/old.py": ("100644", b"old\n"),
    "sub/.gitignore": ("100644", b"local\n"),
    "sub/a.txt": ("100644", b"a\n"),
    "link": ("120000", b"src/app.py"),
    "model.bin": ("100644", POINTER),
    "node_modules/kept.js": ("100644", b"1\n"),
    "web/venv/lib.py": ("100644", b"2\n"),
}


@dataclass(frozen=True)
class Entry:
    """One member of an export."""

    name: str
    content: bytes = b""
    mode: int = 0o644
    kind: bytes = tarfile.REGTYPE
    link: str = ""


def symlink(name: str, target: str) -> Entry:
    """Return a symbolic link of an export."""
    return Entry(name, kind=tarfile.SYMTYPE, link=target)


def archive(entries: list[Entry], top: bool = True) -> BinaryIO:
    """Return a tar as the sandbox sends it: names below the entry "."."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as tar:
        if top:
            first = tarfile.TarInfo(".")
            first.type = tarfile.DIRTYPE
            tar.addfile(first)
        for entry in entries:
            info = tarfile.TarInfo(entry.name)
            info.type = entry.kind
            info.mode = entry.mode
            info.linkname = entry.link
            if entry.kind == tarfile.REGTYPE:
                info.size = len(entry.content)
                tar.addfile(info, io.BytesIO(entry.content))
            else:
                tar.addfile(info)
    data.seek(0)
    return data


class CandidateCase(unittest.TestCase):
    """An approved repository with a base commit, and its seed manifest."""

    base = BASE
    form = "sha1"

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.state = self.root / "state"
        patch = mock.patch.object(contract, "state_root", lambda: self.state)
        patch.start()
        self.addCleanup(patch.stop)
        self.source = self.root / "source"
        self.source.mkdir()
        form = f"--object-format={self.form}"
        self.git("init", "--quiet", "--initial-branch=main", "--template=", form)
        self.commit = self.make_commit()
        self.mirror()
        self.register(str(self.source))
        self.seeded = self.seed_manifest()
        self.warnings: list[str] = []

    # --- The repository ------------------------------------------------------

    def git(self, *args: str, folder: Path | None = None) -> bytes:
        """Run Git in a throwaway repository, without the owner's settings."""
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "a",
            "GIT_AUTHOR_EMAIL": "a@example.com",
            "GIT_COMMITTER_NAME": "a",
            "GIT_COMMITTER_EMAIL": "a@example.com",
        }
        done = subprocess.run(  # nosec B603  # fixed program, arguments of tests
            [GIT, *args],
            cwd=folder or self.source,
            env=env,
            capture_output=True,
            check=True,
            timeout=60,
        )
        return done.stdout

    def make_commit(self) -> str:
        """Commit the base files and a submodule entry."""
        for name, (mode, content) in self.base.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                os.symlink(os.fsdecode(content), path)
            else:
                path.write_bytes(content)
                path.chmod(0o755 if mode == "100755" else 0o644)
        self.git("add", "-A", "-f", ".")
        entry = f"160000,{self.module_commit()},vendor/sub"
        self.git("update-index", "--add", "--cacheinfo", entry)
        self.git("commit", "--quiet", "--no-verify", "-m", "one")
        return self.git("rev-parse", "HEAD").decode().strip()

    def module_commit(self) -> str:
        """Return the commit of the submodule, which is never looked up."""
        return "1" * (64 if self.form == "sha256" else 40)

    def mirror(self) -> None:
        """Make the mirror cache that a seed leaves."""
        target = repos.mirror("demo")
        target.parent.mkdir(parents=True)
        self.git("clone", "--quiet", "--mirror", "--template=", ".", str(target))

    def register(self, url: str) -> None:
        """Approve the repository."""
        entry = {"url": url, "branch": "main"}
        record = {"format": 1, "repos": {"demo": entry}}
        state.write_record(contract.paths().repos, record)

    def seed_manifest(self) -> manifest.Manifest:
        """Return the manifest that ``seed`` records."""
        info = contract.SeedInfo(repo="demo", ref="main", commit=self.commit)
        listing = repos.listing("demo", self.commit, 60)
        with repos.blobs("demo") as read:
            return manifest.from_tree(info, listing, read, manifest.excluded_names())

    def configure(self, **limits: int) -> None:
        """Write the owner configuration."""
        state.write_record(contract.paths().config, {"format": 1, "limits": limits})

    # --- The export ----------------------------------------------------------

    def files(self) -> dict[str, Entry]:
        """Return the export of a project that nobody has changed."""
        found = {}
        for item in self.seeded.seeded():
            mode, content = self.base[item.path]
            if mode == "120000":
                entry = symlink("./" + item.path, content.decode())
            else:
                bits = 0o755 if mode == "100755" else 0o644
                entry = Entry("./" + item.path, content, bits)
            found[item.path] = entry
        return found

    # pylint: disable-next=too-many-arguments
    def build(
        self,
        put: dict[str, bytes] | None = None,
        *,
        drop: tuple[str, ...] = (),
        extra: list[Entry] | None = None,
        proposal: candidate.Proposal | None = None,
        export: BinaryIO | None = None,
    ) -> candidate.Candidate:
        """Change the files as an agent does, and build the candidate."""
        if export is None:
            files = self.files()
            for name in drop:
                del files[name]
            for name, content in (put or {}).items():
                before = files.get(name, Entry("./" + name))
                files[name] = replace(before, content=content, kind=tarfile.REGTYPE)
            export = archive([*files.values(), *(extra or [])])
        return candidate.build(
            PROJECT, self.seeded, export, proposal or self.proposal(), self.warnings
        )

    def proposal(self, **changed: str) -> candidate.Proposal:
        """Return the commit message and pull request text."""
        made = candidate.Proposal("main", "Change it", "A title", "Some text")
        return replace(made, **changed)

    def refused(
        self,
        put: dict[str, bytes] | None = None,
        *,
        code: contract.Exit = contract.Exit.REFUSED,
        **options: Any,
    ) -> contract.CabinError:
        """Build and check that it is refused and leaves nothing behind."""
        with self.assertRaises(contract.CabinError) as caught:
            self.build(put, **options)
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        self.assertEqual(self.left(), [])
        return caught.exception

    def left(self) -> list[str]:
        """Return what there is in the candidate folder of the project."""
        folder = contract.paths().candidates / PROJECT
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def statuses(self, made: candidate.Candidate) -> dict[str, str]:
        """Return the changed paths."""
        return {change.path: change.status for change in made.changes}

    def tree(self, made: candidate.Candidate) -> dict[str, tuple[str, str]]:
        """List the candidate tree as Git sees it in the bare repository."""
        folder = contract.paths().candidates / PROJECT / made.digest / "repo.git"
        listed = self.git(
            f"--git-dir={folder}", "ls-tree", "-r", "-z", "--full-tree", made.tree
        )
        found = {}
        for record in listed.split(b"\0")[:-1]:
            meta, _, path = record.partition(b"\t")
            mode, _, oid = meta.decode().split()
            found[path.decode()] = (mode, oid)
        return found

    def base_tree(self) -> str:
        """Return the tree of the base commit."""
        return self.git("rev-parse", f"{self.commit}^{{tree}}").decode().strip()


class UnchangedTest(CandidateCase):
    """T-15: a seed followed by submit with no edits gives an empty diff."""

    def test_no_edits_give_an_empty_diff(self) -> None:
        """Also with export-ignore and export-subst in the repository."""
        made = self.build()
        self.assertEqual(made.changes, ())
        self.assertEqual(made.tree, self.base_tree())
        self.assertEqual(made.ignored, ())
        self.assertEqual(made.kept, ())
        self.assertEqual(candidate.diff(made), "")

    def test_names_without_a_leading_dot_folder(self) -> None:
        """The top entry and "./" may be left out."""
        entries = [replace(e, name=e.name[2:]) for e in self.files().values()]
        made = self.build(export=archive(entries, top=False))
        self.assertEqual(made.changes, ())

    def test_folder_entries_change_nothing(self) -> None:
        """Folders, also empty ones and that of a submodule, are not tracked."""
        extra = [
            Entry(name, kind=tarfile.DIRTYPE)
            for name in ("./src", "./empty", "./vendor", "./vendor/sub")
        ]
        self.assertEqual(self.build(extra=extra).changes, ())


class SandboxPackTest(CandidateCase):
    """The archive that the packing script of ``cp`` makes is an export."""

    def test_a_packed_folder_is_read(self) -> None:
        """The same files as the base commit give no change."""
        box = self.root / "box"
        for name, entry in self.files().items():
            (box / name).parent.mkdir(parents=True, exist_ok=True)
            if entry.kind == tarfile.SYMTYPE:
                os.symlink(entry.link, box / name)
            else:
                (box / name).write_bytes(entry.content)
                (box / name).chmod(entry.mode)
        packed = subprocess.run(  # nosec B603  # the script of the product
            # pylint: disable-next=protected-access
            [sys.executable, "-I", "-c", copy._PACK, str(box)],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
        self.assertEqual(self.build(export=io.BytesIO(packed)).changes, ())


class LongNamesTest(CandidateCase):
    """A repository with SHA-256 object names."""

    form = "sha256"

    def test_build_save_and_load(self) -> None:
        """Names of 64 characters are used throughout."""
        self.assertEqual(self.build().tree, self.base_tree())
        made = self.build({"README.md": b"new\n", "new": b"x\n"})
        self.assertEqual(len(made.tree), 64)
        candidate.save(made)
        loaded = candidate.load(PROJECT, made.digest, self.warnings)
        self.assertEqual(loaded, made)
        self.assertIn("+new", candidate.diff(loaded))
        files = {f.path: f.new_lines for f in candidate.changed_files(loaded)}
        self.assertEqual(files, {"README.md": (1,), "new": (1,)})


class ChangeTest(CandidateCase):
    """The difference to the seed (T-16)."""

    def test_added_modified_and_deleted(self) -> None:
        """Each kind of change is in the tree and in the diff."""
        made = self.build(
            {"src/app.py": b"print('three')\n", "src/new/deep.py": b"new\n"},
            drop=("src/old.py",),
        )
        self.assertEqual(
            self.statuses(made),
            {
                "src/app.py": "modified",
                "src/new/deep.py": "added",
                "src/old.py": "deleted",
            },
        )
        tree = self.tree(made)
        self.assertIn("src/new/deep.py", tree)
        self.assertNotIn("src/old.py", tree)
        text = candidate.diff(made)
        self.assertIn("deleted file mode 100644", text)
        self.assertIn("+print('three')", text)
        self.assertIn("-print('one')", text)
        self.assertIn("+new", text)

    def test_excluded_paths_are_never_deleted(self) -> None:
        """T-16: tracked files in excluded folders are not in the export."""
        made = self.build(drop=("src/old.py",))
        self.assertEqual(self.statuses(made), {"src/old.py": "deleted"})
        tree = self.tree(made)
        self.assertIn("node_modules/kept.js", tree)
        self.assertIn("web/venv/lib.py", tree)

    def test_the_mode_and_links_can_change(self) -> None:
        """An executable bit and a link target are changes."""
        files = self.files()
        files["README.md"] = replace(files["README.md"], mode=0o755)
        files["link"] = symlink("./link", "sub/a.txt")
        made = self.build(export=archive(list(files.values())))
        self.assertEqual(
            self.statuses(made), {"README.md": "modified", "link": "modified"}
        )
        self.assertEqual(self.tree(made)["README.md"][0], "100755")
        self.assertEqual(self.tree(made)["link"][0], "120000")

    def test_a_file_becomes_a_folder_and_back(self) -> None:
        """A deleted file makes room for a folder."""
        made = self.build({"src/old.py/x": b"x\n"}, drop=("src/old.py",))
        self.assertEqual(
            self.statuses(made), {"src/old.py": "deleted", "src/old.py/x": "added"}
        )
        self.assertIn("src/old.py/x", self.tree(made))

    def test_everything_can_be_deleted_but_what_was_not_seeded(self) -> None:
        """An empty export keeps what the sandbox never had."""
        made = self.build(export=archive([]))
        self.assertEqual(
            set(self.tree(made)),
            {"model.bin", "node_modules/kept.js", "web/venv/lib.py", "vendor/sub"},
        )

    def test_a_manifest_of_another_commit_is_refused(self) -> None:
        """The tree is built on the base commit and nothing else."""
        items = tuple(i for i in self.seeded.items if i.path != "README.md")
        self.seeded = replace(self.seeded, items=items)
        self.refused(export=archive([]), code=contract.Exit.ERROR)


class ExcludedTest(CandidateCase):
    """Generated folders are left out."""

    def test_what_is_sent_of_excluded_folders_is_ignored(self) -> None:
        """A venv with absolute links does not stop submit."""
        extra = [
            Entry("./.venv", kind=tarfile.DIRTYPE),
            symlink("./.venv/bin/python", "/usr/local/bin/python3"),
            Entry("./node_modules/new.js", b"new\n"),
            Entry("./node_modules/kept.js", b"changed\n"),
            Entry("./node_modules/pkg/.git/config", b"[core]\n"),
            Entry("./src/__pycache__/app.pyc", b"\0"),
        ]
        made = self.build(extra=extra)
        self.assertEqual(made.changes, ())
        self.assertEqual(made.tree, self.base_tree())

    def test_bad_names_are_refused_also_in_excluded_folders(self) -> None:
        """A name that leads elsewhere is never just skipped."""
        for name in ("node_modules/../../x", "/node_modules/x", "venv/./x"):
            with self.subTest(name=name):
                self.refused(extra=[Entry(name, b"x")])


class IgnoredTest(CandidateCase):
    """T-35: new files that the base commit ignores are listed, not added."""

    def test_a_new_env_file_is_listed_and_not_added(self) -> None:
        """The rules of the root and of subfolders, with a negation."""
        made = self.build(
            {
                ".env": b"SECRET=1\n",
                "build/out.o": b"x",
                "a.log": b"x",
                "keep.log": b"kept\n",
                "sub/local": b"x",
                "local": b"not ignored\n",
                "sub/build": b"a file, not a folder\n",
                ":odd": b"x\n",
            }
        )
        self.assertEqual(made.ignored, (".env", "a.log", "build/out.o", "sub/local"))
        self.assertEqual(
            self.statuses(made),
            dict.fromkeys((":odd", "keep.log", "local", "sub/build"), "added"),
        )
        for path in made.ignored:
            self.assertNotIn(path, self.tree(made))

    def test_the_rules_of_the_base_commit_apply(self) -> None:
        """What the sandbox writes into .gitignore hides nothing."""
        made = self.build({".gitignore": b"*.py\n", "new.py": b"x\n", ".env": b"x\n"})
        self.assertEqual(
            self.statuses(made), {".gitignore": "modified", "new.py": "added"}
        )
        self.assertEqual(made.ignored, (".env",))

    def test_a_tracked_file_that_is_ignored_can_change(self) -> None:
        """Only new files are ignored."""
        self.assertEqual(self.build({"README.md": b"x\n"}).ignored, ())


class SubmoduleAndSkippedTest(CandidateCase):
    """T-36: submodules and skipped files stay as in the base commit."""

    def test_they_are_unchanged_in_the_candidate(self) -> None:
        """Also when other files change."""
        made = self.build({"README.md": b"new\n"})
        tree = self.tree(made)
        self.assertEqual(tree["vendor/sub"], ("160000", self.module_commit()))
        for path in ("node_modules/kept.js", "web/venv/lib.py", "model.bin"):
            listed = self.git("rev-parse", f"{self.commit}:{path}").decode().strip()
            self.assertEqual(tree[path], ("100644", listed), path)
        reasons = {i.path: i.skipped for i in made.items if i.skipped}
        self.assertEqual(
            reasons,
            {
                "vendor/sub": "submodule",
                "node_modules/kept.js": "excluded",
                "web/venv/lib.py": "excluded",
                "model.bin": "lfs",
            },
        )

    def test_a_change_to_a_submodule_is_refused(self) -> None:
        """Files in it, or a file or link in its place."""
        cases: list[dict[str, Any]] = [
            {"put": {"vendor/sub/file": b"x"}},
            {"put": {"vendor/sub": b"x"}},
            {"extra": [symlink("./vendor/sub", "../src")]},
        ]
        for case in cases:
            with self.subTest(case=case):
                error = self.refused(**case)
                self.assertIn("submodule", error.message)

    def test_new_files_at_skipped_paths_keep_the_base(self) -> None:
        """A downloaded LFS file, or a file in place of a tracked folder."""
        made = self.build({"model.bin": b"the data", "web": b"a file"})
        self.assertEqual(made.changes, ())
        self.assertEqual(made.kept, (("model.bin", "lfs"), ("web", "excluded")))
        self.assertEqual(made.tree, self.base_tree())


class BlockedTest(CandidateCase):
    """T-18: blocked control paths are refused."""

    BLOCKED = (
        ".claude/settings.json",
        ".vscode/tasks.json",
        ".github/workflows/ci.yml",
        ".github/actions/x/action.yml",
        ".gitlab-ci.yml",
        ".circleci/config.yml",
        "Jenkinsfile",
        ".gitmodules",
        ".mcp.json",
        ".idea/workspace.xml",
        ".devcontainer/devcontainer.json",
        ".devcontainer.json",
        ".cursor/rules",
        ".husky/pre-commit",
        ".envrc",
        ".pre-commit-config.yaml",
        "sub/.claude/commands/x.md",
        "sub/.vscode/settings.json",
        ".Claude/settings.json",
        ".GITHUB/Workflows/ci.yml",
    )

    def test_an_added_file_is_refused(self) -> None:
        """At any depth and in any letter case."""
        for path in self.BLOCKED:
            with self.subTest(path=path):
                error = self.refused({path: b"x\n"})
                self.assertEqual(error.data["blocked"], [path])

    def test_a_link_in_their_place_is_refused(self) -> None:
        """A link could lead a tool anywhere."""
        for path in (".claude", ".github", ".github/workflows", ".vscode"):
            with self.subTest(path=path):
                self.refused(extra=[symlink("./" + path, "src")])

    def test_names_that_only_look_alike_pass(self) -> None:
        """A blocked name is a whole part of a path."""
        put = {
            "claude/a": b"x",
            ".claude-notes": b"x",
            ".github/ISSUE_TEMPLATE/a.md": b"x",
            "docs/workflows/a.yml": b"x",
        }
        self.assertEqual(len(self.build(put).changes), len(put))


class BlockedInBaseTest(CandidateCase):
    """Blocked files that the base commit has."""

    base = {
        **BASE,
        ".claude": ("120000", b"tools/agent"),
        ".github/workflows/ci.yml": ("100644", b"on: push\n"),
        "tools/agent/settings.json": ("100644", b"{}\n"),
    }

    def test_unchanged_they_pass(self) -> None:
        """Only changes are refused."""
        self.assertEqual(self.build().changes, ())

    def test_a_change_or_deletion_is_refused(self) -> None:
        """Every way of changing."""
        self.refused({".github/workflows/ci.yml": b"on: pull_request\n"})
        self.refused(drop=(".github/workflows/ci.yml",))
        self.refused(drop=(".claude",))

    def test_what_a_blocked_link_leads_to_is_blocked(self) -> None:
        """The tool that follows the link reads these files."""
        self.refused({"tools/agent/settings.json": b'{"hooks": 1}\n'})
        self.refused({"tools/agent/new.json": b"{}\n"})
        self.assertEqual(len(self.build({"tools/other": b"x"}).changes), 1)


class HighlightedTest(CandidateCase):
    """Files that the owner has to look at."""

    def test_highlighted_files_are_listed(self) -> None:
        """They are allowed, at any depth."""
        names = (
            "Makefile",
            "sub/Dockerfile",
            "api.dockerfile",
            "AGENTS.md",
            "CLAUDE.md",
            ".github/copilot-instructions.md",
            "sub/.gitattributes",
            "package.json",
            "setup.py",
        )
        made = self.build({**{name: b"x\n" for name in names}, "plain.py": b"x"})
        self.assertEqual(made.highlighted, tuple(sorted(names)))

    def test_a_deletion_is_highlighted_too(self) -> None:
        """Removing a driver list is a change."""
        made = self.build(drop=(".gitattributes",))
        self.assertEqual(made.highlighted, (".gitattributes",))


class UnsafeExportTest(CandidateCase):
    """T-19: what is not to be published is rejected."""

    def test_unsafe_entries_are_refused(self) -> None:
        """Paths, links, hardlinks and special files."""
        cases = {
            ".GIT folder": Entry("./.GIT/config", b"x"),
            ".git file": Entry("./sub/.Git", b"x"),
            "parent": Entry("../x", b"x"),
            "parent inside": Entry("./sub/../../x", b"x"),
            "absolute": Entry("/etc/x", b"x"),
            "absolute link": symlink("./l", "/etc/passwd"),
            "escaping link": symlink("./l", "../outside"),
            "escaping deep link": symlink("./sub/l", "../../outside"),
            "hardlink": Entry("./h", kind=tarfile.LNKTYPE, link="./README.md"),
            "fifo": Entry("./f", kind=tarfile.FIFOTYPE),
            "device": Entry("./d", kind=tarfile.CHRTYPE),
            "newline": Entry("./a\nb", b"x"),
            "empty part": Entry("./sub//x", b"x"),
            "twice": Entry("./README.md", b"x"),
            "case of a file": Entry("./readme.md", b"x"),
            "case of a folder": Entry("./SRC/x", b"x"),
            "normalization": Entry("./cafe\u0301", b"x"),
        }
        for what, entry in cases.items():
            with self.subTest(what=what):
                extra = [entry]
                if what == "normalization":
                    extra.append(Entry("./caf\u00e9", b"x"))
                self.refused(extra=extra)

    def test_a_case_clash_with_a_file_that_was_not_seeded(self) -> None:
        """The candidate tree would have both."""
        for name in ("Model.bin", "Node_Modules", "vendor/SUB"):
            with self.subTest(name=name):
                self.refused({name: b"x"})

    def test_a_chain_of_links_that_leaves_the_project(self) -> None:
        """Each link alone looks harmless."""
        self.assertEqual(len(self.build(extra=[symlink("./ok", "src")]).changes), 1)
        shutil.rmtree(contract.paths().candidates)
        self.refused(extra=[symlink("./l", "sub/x/../../.."), symlink("./m", "l")])

    def test_a_cut_off_or_odd_archive_is_refused(self) -> None:
        """What is not the archive that was asked for."""
        whole = archive(list(self.files().values())).read()
        for data in (whole[:700], b"not a tar" * 100, b""):
            with self.subTest(size=len(data)):
                self.refused(export=io.BytesIO(data), code=contract.Exit.COMMAND_FAILED)


class SkippedLinkTest(CandidateCase):
    """A tracked link in an excluded folder of the base commit."""

    base = {**BASE, "venv/out": ("120000", b"/etc")}

    def test_it_stays_as_it_is(self) -> None:
        """What the base commit already had does not stop submit."""
        self.assertEqual(len(self.build({"new": b"x"}).changes), 1)

    def test_a_new_link_through_it_is_refused(self) -> None:
        """The candidate would have a link that leads out of the project."""
        self.refused(extra=[symlink("./l", "venv/out/passwd")])


class LimitTest(CandidateCase):
    """Archive limits, file sizes and LFS pointers."""

    def test_more_entries_than_allowed(self) -> None:
        """Listed entries and folders that paths create both count."""
        self.configure(copy_out_max_entries=30)
        self.refused({f"many/{n}": b"x" for n in range(40)})
        self.refused({"/".join("abcdefghijklmnopqrstuvwxyz0123"): b"x"})

    def test_more_bytes_than_allowed(self) -> None:
        """The files together, and the archive itself."""
        self.configure(copy_out_max_bytes=100_000)
        self.refused({"big": b"x" * 100_001})
        self.refused({"a": b"x" * 60_000, "b": b"x" * 60_000})

    def test_a_sparse_file_counts_in_full(self) -> None:
        """Its declared size is what would be published."""
        self.configure(copy_out_max_bytes=100_000)
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo("./sparse")
            info.size = 512
            info.pax_headers = {
                "GNU.sparse.map": "0,512",
                "GNU.sparse.size": "200000",
            }
            tar.addfile(info, io.BytesIO(bytes(512)))
        data.seek(0)
        self.refused(export=data)

    def test_deeper_and_longer_paths_than_allowed(self) -> None:
        """Depth, and the length of paths and link targets."""
        self.configure(copy_out_max_depth=4, copy_out_max_path_bytes=40)
        self.refused({"a/b/c/d/e": b"x"})
        self.refused({"n" * 41: b"x"})
        self.refused(extra=[symlink("./l", "n" * 41)])

    def test_a_file_that_the_hosting_does_not_take(self) -> None:
        """The limit of GitHub is 100 MiB."""
        self.assertEqual(candidate.HOSTING_FILE_MAX, 100 * 1024**2)
        with mock.patch.object(candidate, "HOSTING_FILE_MAX", 1000):
            self.assertEqual(len(self.build({"fits": b"x" * 1000}).changes), 1)
            shutil.rmtree(contract.paths().candidates)
            error = self.refused({"big": b"x" * 1001})
        self.assertEqual(error.data["problems"][0]["path"], "big")

    def test_a_configured_limit_for_a_file(self) -> None:
        """The owner can lower the size of a single file (design 12.2)."""
        self.configure(publish_max_file_bytes=1000)
        self.assertEqual(len(self.build({"fits": b"x" * 1000}).changes), 1)
        shutil.rmtree(contract.paths().candidates)
        error = self.refused({"big": b"x" * 1001})
        self.assertIn("publish_max_file_bytes", error.message)

    def test_broken_lfs_pointers(self) -> None:
        """A damaged pointer, and a new one, which has no content behind it."""
        head = b"version https://git-lfs.github.com/spec/v1\n"
        for content in (head, head + b"oid sha256:12\nsize 1\n", POINTER):
            with self.subTest(content=content):
                error = self.refused({"new.bin": content})
                self.assertIn("LFS", error.message)

    def test_text_about_lfs_passes(self) -> None:
        """A pointer is a small file that starts with the version line."""
        head = b"version https://git-lfs.github.com/spec/v1\n"
        put = {"a.md": b"About:\n" + head, "b.md": head + b"x" * 2000}
        self.assertEqual(len(self.build(put).changes), 2)


class HostGitTest(CandidateCase):
    """T-20: nothing that the sandbox planted runs on the host."""

    def test_planted_hooks_and_settings_are_refused(self) -> None:
        """They are in .git, which is never taken."""
        hook = b"#!/bin/sh\ntouch " + str(self.root / "ran").encode() + b"\n"
        extra = [
            Entry("./.git/hooks/post-index-change", hook, 0o755),
            Entry("./.git/config", b"[core]\n\tfsmonitor = ./x\n"),
        ]
        self.refused(extra=extra)
        self.assertFalse((self.root / "ran").exists())

    # pylint: disable-next=too-many-locals
    def test_filters_and_the_owners_settings_do_not_apply(self) -> None:
        """Every Git call on the candidate is isolated; blobs stay as sent."""
        calls: list[tuple[list[str], dict[str, str]]] = []
        run, popen = subprocess.run, subprocess.Popen

        def note(args: Any, options: dict[str, Any]) -> None:
            calls.append((list(args), dict(options.get("env") or {})))

        def seen_run(args: Any, **options: Any) -> Any:
            note(args, options)
            return run(args, **options)  # pylint: disable=subprocess-run-check

        def seen_popen(args: Any, **options: Any) -> Any:
            note(args, options)
            return popen(args, **options)  # pylint: disable=consider-using-with

        put = {
            "sub/.gitattributes": b"*.txt filter=evil diff=evil text eol=lf\n",
            "sub/b.txt": b"one\r\ntwo\r\n",
        }
        with mock.patch("subprocess.run", seen_run):
            with mock.patch("subprocess.Popen", seen_popen):
                made = self.build(put)
                candidate.save(made)
                loaded = candidate.load(PROJECT, made.digest, self.warnings)
                candidate.diff(loaded)
                list(candidate.changed_files(loaded))
        with candidate.blobs(made) as read:
            self.assertEqual(read(self.tree(made)["sub/b.txt"][1]), b"one\r\ntwo\r\n")
        folder = str(contract.paths().candidates)
        ours = [c for c in calls if any(folder in word for word in c[0])]
        self.assertTrue(ours)
        for args, env in ours:
            self.assertIn("core.hooksPath=/dev/null", args)
            self.assertIn("core.fsmonitor=false", args)
            self.assertIn("filter.lfs.process=", args)
            self.assertEqual(env.get("GIT_CONFIG_GLOBAL"), "/dev/null", args)
            self.assertEqual(env.get("GIT_CONFIG_NOSYSTEM"), "1", args)
            if "hash-object" in args:
                self.assertIn("--no-filters", args)
            if "diff-tree" in args or "diff" in args:
                self.assertIn("--no-ext-diff", args)
                self.assertIn("--no-textconv", args)
        used = {word for args, _ in ours for word in args}
        self.assertTrue({"hash-object", "mktree", "diff-tree"} <= used)

    def test_no_file_of_the_sandbox_is_left_on_the_host(self) -> None:
        """Only the bare repository is kept, and the mirror is not written."""
        mirror = repos.mirror("demo")
        before = sorted(mirror.rglob("*"))
        made = self.build({"payload.sh": b"echo\n"})
        self.assertEqual(sorted(mirror.rglob("*")), before)
        self.assertEqual(self.left(), [made.digest])
        folder = contract.paths().candidates / PROJECT / made.digest
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["repo.git"])
        self.assertEqual(list(self.state.rglob("payload.sh")), [])


class HashTest(CandidateCase):
    """The candidate hash and what it covers (design 12, point 8)."""

    def test_the_same_content_gives_the_same_hash(self) -> None:
        """The order and times of the archive do not matter."""
        first = self.build({"new": b"x\n", "README.md": b"y\n"})
        files = self.files()
        files["new"] = Entry("./new", b"x\n")
        files["README.md"] = Entry("./README.md", b"y\n")
        second = self.build(export=archive(list(files.values())[::-1]))
        self.assertRegex(first.digest, "^[0-9a-f]{64}$")
        self.assertEqual(first.digest, second.digest)
        self.assertEqual(first.tree, second.tree)

    def test_each_covered_part_changes_the_hash(self) -> None:
        """Tree, branch, message, title and text."""
        found = [self.build().digest, self.build({"new": b"x"}).digest]
        for name in ("branch", "message", "title", "body"):
            found.append(self.build(proposal=self.proposal(**{name: "other"})).digest)
        self.assertEqual(len(set(found)), len(found))

    def test_repository_and_base_commit_change_the_hash(self) -> None:
        """The same tree on another commit is another candidate."""
        first = self.build()
        self.git("commit", "--quiet", "--allow-empty", "--no-verify", "-m", "two")
        self.commit = self.git("rev-parse", "HEAD").decode().strip()
        self.git(f"--git-dir={repos.mirror('demo')}", "fetch", "--quiet")
        self.seeded = self.seed_manifest()
        second = self.build()
        self.assertEqual(first.tree, second.tree)
        self.assertNotEqual(first.digest, second.digest)
        self.register(str(self.source) + "/")
        self.assertNotEqual(self.build().digest, second.digest)


class StoredTest(CandidateCase):
    """What approve and publish read back."""

    def made(self, findings: int | None = None) -> candidate.Candidate:
        """Return a saved candidate with every kind of entry."""
        made = self.build(
            {"new": b"x\n", ".env": b"x", "model.bin": b"data", "Makefile": b"a:\n"},
            drop=("src/old.py",),
        )
        made = replace(made, base_findings=findings)
        candidate.save(made)
        return made

    def record(self, digest: str) -> Path:
        """Return the file of the record."""
        return contract.paths().candidates / PROJECT / digest / "candidate.json"

    def assert_not_loaded(self, digest: str, code: contract.Exit) -> None:
        """Check that ``load`` refuses."""
        with self.assertRaises(contract.CabinError) as caught:
            candidate.load(PROJECT, digest, self.warnings)
        self.assertEqual(caught.exception.code, code, caught.exception.message)

    def test_it_is_loaded_as_it_was_saved(self) -> None:
        """Also after another submit of the same content."""
        made = self.made()
        self.assertEqual(candidate.load(PROJECT, made.digest, self.warnings), made)
        self.assertEqual(self.made(), made)
        self.assertEqual(candidate.load(PROJECT, made.digest, self.warnings), made)
        self.assertEqual(self.left(), [made.digest])

    def test_the_count_of_the_base_is_kept_and_not_hashed(self) -> None:
        """approve shows it; the candidate is the same without and with it."""
        first = self.made()
        self.assertIsNone(first.base_findings)
        for count in (0, 3):
            with self.subTest(count=count):
                made = self.made(count)
                self.assertEqual(made.digest, first.digest)
                loaded = candidate.load(PROJECT, made.digest, self.warnings)
                self.assertEqual(loaded.base_findings, count)

    def test_the_test_results_are_kept_and_not_hashed(self) -> None:
        """approve shows them; they do not change the candidate."""
        first = self.made()
        self.assertIsNone(first.tests)
        found = {"ran": True, "exit_code": 1}
        made = replace(first, tests=found)
        candidate.save(made)
        loaded = candidate.load(PROJECT, first.digest, self.warnings)
        self.assertEqual(loaded.tests, found)
        path = self.record(first.digest)
        record = json.loads(path.read_text("utf-8"))
        record["tests"] = ["passed"]
        path.write_text(json.dumps(record), "utf-8")
        self.assert_not_loaded(first.digest, contract.Exit.APPROVAL)

    def test_only_a_saved_candidate_is_found(self) -> None:
        """Unknown, unsaved, of another project, and not a hash."""
        made = self.build()
        self.assert_not_loaded(made.digest, contract.Exit.NOT_FOUND)
        candidate.save(made)
        with self.assertRaises(contract.CabinError) as caught:
            candidate.load("t-2", made.digest, self.warnings)
        self.assertEqual(caught.exception.code, contract.Exit.NOT_FOUND)
        self.assert_not_loaded("../x", contract.Exit.INVALID)
        self.assert_not_loaded(made.digest[:12], contract.Exit.INVALID)

    def test_a_changed_record_is_refused(self) -> None:
        """The hash is computed again from the tree and the text."""
        made = self.made()
        path = self.record(made.digest)
        saved = path.read_text("utf-8")
        for name, value in (
            ("message", "other"),
            ("title", "other"),
            ("body", "other"),
            ("branch", "other"),
            ("tree", self.base_tree()),
            ("changes", []),
            ("base_findings", "none"),
        ):
            with self.subTest(name=name):
                record = json.loads(saved)
                record[name] = value
                path.write_text(json.dumps(record), "utf-8")
                self.assert_not_loaded(made.digest, contract.Exit.APPROVAL)

    def test_a_record_cannot_pass_the_rules(self) -> None:
        """A blocked path written into the record is refused."""
        made = self.made()
        path = self.record(made.digest)
        record = json.loads(path.read_text("utf-8"))
        record["changes"].append([".claude/x", "100644", made.changes[0].blob])
        path.write_text(json.dumps(record), "utf-8")
        self.assert_not_loaded(made.digest, contract.Exit.REFUSED)

    def test_a_changed_blob_is_refused(self) -> None:
        """What would be uploaded has to be what was hashed."""
        made = self.made()
        new = next(c for c in made.changes if c.path == "new")
        folder = self.record(made.digest).parent / "repo.git/objects"
        target = folder / new.blob[:2] / new.blob[2:]
        other = next(c for c in made.changes if c.path == "Makefile")
        target.chmod(0o600)
        target.write_bytes((folder / other.blob[:2] / other.blob[2:]).read_bytes())
        self.assert_not_loaded(made.digest, contract.Exit.APPROVAL)

    def test_another_url_of_the_repository_is_refused(self) -> None:
        """The approval is for the repository that was submitted."""
        made = self.made()
        self.register("https://example.com/other/demo.git")
        self.assert_not_loaded(made.digest, contract.Exit.APPROVAL)

    def test_remove_and_sweep(self) -> None:
        """For a failed scan and for the recovery of submit."""
        saved = self.made()
        self.build({"unsaved": b"x"})
        folder = contract.paths().candidates / PROJECT
        (folder / ".draft-left").mkdir()
        (folder / ".DS_Store").write_bytes(b"")
        candidate.sweep(PROJECT)
        self.assertEqual(self.left(), [".DS_Store", saved.digest])
        (folder / ".DS_Store").unlink()
        candidate.remove(PROJECT, saved.digest)
        candidate.remove(PROJECT, saved.digest)
        self.assertEqual(self.left(), [])
        candidate.sweep("t-2")


class ScanInterfaceTest(CandidateCase):
    """What ``submit`` needs for its secret scan, without reading Git."""

    def changed(self, made: candidate.Candidate) -> dict[str, tuple[Any, ...]]:
        """Return status, content and new lines of each changed file."""
        return {
            f.path: (f.status, f.content, f.new_lines)
            for f in candidate.changed_files(made)
        }

    def test_new_and_changed_lines(self) -> None:
        """All lines of a new file; in others what the base does not have."""
        files = self.files()
        files["src/app.py"] = replace(
            files["src/app.py"], content=b"print('one')\nx = 1\nprint('two')\ny\n"
        )
        files["README.md"] = replace(files["README.md"], mode=0o755)
        files["sub/a.txt"] = replace(files["sub/a.txt"], content=b"")
        files["link"] = symlink("./link", "sub/a.txt")
        extra = [
            Entry("./new", b"a\n\nb"),
            Entry("./bin.dat", b"\0\n@@ -1 +1 @@\n"),
            symlink("./other", "new"),
        ]
        del files["src/old.py"]
        made = self.build(export=archive([*files.values(), *extra]))
        expected = {
            "README.md": ("modified", b"read me\n", ()),
            "bin.dat": ("added", b"\0\n@@ -1 +1 @@\n", (1, 2)),
            "link": ("modified", b"sub/a.txt", (1,)),
            "new": ("added", b"a\n\nb", (1, 2, 3)),
            "other": ("added", b"new", (1,)),
            "src/app.py": (
                "modified",
                b"print('one')\nx = 1\nprint('two')\ny\n",
                (2, 4),
            ),
            "sub/a.txt": ("modified", b"", ()),
        }
        self.assertEqual(self.changed(made), expected)
        candidate.save(made)
        loaded = candidate.load(PROJECT, made.digest, self.warnings)
        self.assertEqual(self.changed(loaded), expected)

    def test_a_moved_line_is_new_where_it_is(self) -> None:
        """As in the diff."""
        made = self.build({"src/app.py": b"print('two')\nprint('one')\n"})
        lines = self.changed(made)["src/app.py"][2]
        self.assertEqual(len(lines), 1)

    def test_no_changes_no_files(self) -> None:
        """Nothing to scan."""
        self.assertEqual(self.changed(self.build()), {})

    def test_every_file_of_the_base_commit(self) -> None:
        """Also those that are not seeded; a submodule has none."""
        found = dict(candidate.base_files("demo", self.commit))
        self.assertEqual(found, {name: content for name, (_, content) in BASE.items()})


class HiddenTest(CandidateCase):
    """Hidden or bidirectional Unicode characters in changed text."""

    def test_they_are_found_in_files_names_and_text(self) -> None:
        """With the line numbers."""
        made = self.build(
            {
                "src/app.py": "a\nb = '\u202e'\n\u200b\u200b\n".encode(),
                "n\u2066ame": b"x\n",
                "bin.dat": b"\0\n" + "\U000e0041".encode(),
            },
            proposal=self.proposal(title="a\u200dtitle", body="x\x1b[2J"),
        )
        found = {
            (h.where, h.codepoint): (h.count, h.lines)
            for h in candidate.hidden_characters(made)
        }
        self.assertEqual(
            found,
            {
                ("src/app.py", "U+202E"): (1, (2,)),
                ("src/app.py", "U+200B"): (2, (3,)),
                ("n\u2066ame", "U+2066"): (1, (0,)),
                ("bin.dat", "U+E0041"): (1, (2,)),
                ("pull request title", "U+200D"): (1, (1,)),
                ("pull request text", "U+001B"): (1, (1,)),
            },
        )

    def test_plain_text_has_none(self) -> None:
        """Tabs, Windows line ends and accented letters are not hidden."""
        made = self.build(
            {"new": "\tcaf\u00e9\r\n".encode()},
            proposal=self.proposal(body="one\r\ntwo\n\tthree"),
        )
        self.assertEqual(candidate.hidden_characters(made), ())


class HiddenInBaseTest(CandidateCase):
    """A hidden character that the base commit already has."""

    base = {**BASE, "src/app.py": ("100644", "a\u200b\nb\n".encode())}

    def test_only_new_and_changed_lines_are_looked_at(self) -> None:
        """A line that is kept is not listed again."""
        made = self.build({"src/app.py": "a\u200b\nb\nc\u200b\n".encode()})
        found = [(h.codepoint, h.lines) for h in candidate.hidden_characters(made)]
        self.assertEqual(found, [("U+200B", (3,))])


if __name__ == "__main__":
    unittest.main()
