"""Tests of the seed manifest and excluded paths (unit D1, design 10 and 12)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404  # builds the repository that is listed
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path

from cabin1 import contract, manifest, state

GIT = "/usr/bin/git"
# Not a real object: the commit of a submodule is never looked up.
MODULE_COMMIT = "1" * 40
POINTER = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:" + b"a" * 64 + b"\nsize 123456\n"
)
SEED = contract.SeedInfo(repo="demo", ref="main", commit="c" * 40)


def git(folder: Path, *args: str) -> bytes:
    """Run Git in a throwaway repository, without the owner's settings."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(folder),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@example.com",
    }
    done = subprocess.run(  # nosec B603  # fixed program, arguments of the test
        [GIT, *args], cwd=folder, env=env, capture_output=True, check=True, timeout=60
    )
    return done.stdout


class StateFolder(unittest.TestCase):
    """Base class: a state folder of the test's own."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        patch = mock.patch.object(contract, "state_root", lambda: self.root / "state")
        patch.start()
        self.addCleanup(patch.stop)

    def configure(self, **values: object) -> None:
        """Write the owner configuration."""
        state.write_record(contract.paths().config, {"format": 1, **values})


class ExcludedTest(StateFolder):
    """Generated folders are skipped."""

    def test_the_shipped_list(self) -> None:
        """The folders that the design names."""
        names = manifest.excluded_names()
        for name in ".venv venv node_modules __pycache__ .cache .npm".split():
            self.assertIn(name, names)

    def test_only_folders_are_excluded(self) -> None:
        """A name is excluded as a folder, at any depth, spelled exactly."""
        names = manifest.excluded_names()
        for path in ("venv/a", "a/node_modules/b/c", "x/__pycache__/y.pyc"):
            self.assertTrue(manifest.is_excluded(path, names), path)
        for path in ("venv", "a/node_modules", "venvs/a", "Venv/a", "a.cache/b", "a"):
            self.assertFalse(manifest.is_excluded(path, names), path)
        self.assertTrue(manifest.is_excluded("a/node_modules", names, folder=True))

    def test_the_owner_can_change_the_list(self) -> None:
        """The list in the owner configuration replaces the shipped one."""
        self.configure(excluded=["target", "dist"])
        self.assertEqual(set(manifest.excluded_names()), {"target", "dist"})
        self.configure(limits={})
        self.assertIn("venv", manifest.excluded_names())

    def test_a_wrong_list_is_refused(self) -> None:
        """Only plain folder names."""
        for value in ("venv", [1], [""], ["a/b"], ["."], [".."], None):
            with self.subTest(value=value):
                self.configure(excluded=value)
                with self.assertRaises(contract.CabinError) as caught:
                    manifest.excluded_names()
                self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)


class HashTest(unittest.TestCase):
    """Object names as Git makes them."""

    def test_blob_hash_matches_git(self) -> None:
        """For both object formats."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        for algorithm in ("sha1", "sha256"):
            repo = folder / algorithm
            repo.mkdir()
            git(repo, "init", "-q", f"--object-format={algorithm}")
            content = b"one\ntwo\0\xff"
            (repo / "f").write_bytes(content)
            want = git(repo, "hash-object", "--no-filters", "f").decode().strip()
            self.assertEqual(manifest.blob_hash(content, want), want)

    def test_lfs_pointers(self) -> None:
        """Only a whole pointer file is one."""
        self.assertTrue(manifest.is_lfs_pointer(POINTER))
        for content in (
            b"",
            b"text\n",
            POINTER.split(b"\n", 1)[0] + b"\n",
            b"x\n" + POINTER,
            POINTER + b"y" * 2000,
        ):
            self.assertFalse(manifest.is_lfs_pointer(content), content[:40])


class TreeTest(StateFolder):
    """The manifest of a real commit."""

    def setUp(self) -> None:
        super().setUp()
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        files = {
            "a.txt": b"a\n",
            "tool.sh": b"#!/bin/sh\n",
            "dir/b c.txt": b"b\n",
            "model.bin": POINTER,
            "big.dat": b"x" * 5000,
            "node_modules/kept/index.js": b"1\n",
        }
        for name, content in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_bytes(content)
        (repo / "tool.sh").chmod(0o755)
        os.symlink("a.txt", repo / "link")
        git(repo, "add", "-f", ".")
        git(
            repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{MODULE_COMMIT},vendor/sub",
        )
        git(repo, "commit", "-qm", "one")
        self.repo = repo
        self.commit = git(repo, "rev-parse", "HEAD").decode().strip()
        self.listing = git(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", "HEAD")
        self.read: list[str] = []

    def read_blob(self, blob: str) -> bytes:
        """What the mirror gives."""
        self.read.append(blob)
        return git(self.repo, "cat-file", "blob", blob)

    def build(self) -> manifest.Manifest:
        """The manifest of the commit."""
        seed = contract.SeedInfo(repo="demo", ref="main", commit=self.commit)
        return manifest.from_tree(
            seed, self.listing, self.read_blob, manifest.excluded_names()
        )

    def test_every_tracked_path_is_recorded(self) -> None:
        """Seeded files with mode and hash; the rest with the reason."""
        found = self.build()
        self.assertEqual(
            (found.repo, found.ref, found.commit), ("demo", "main", self.commit)
        )
        seeded = {item.path: item.mode for item in found.seeded()}
        self.assertEqual(
            seeded,
            {
                "a.txt": "100644",
                "big.dat": "100644",
                "dir/b c.txt": "100644",
                "link": "120000",
                "tool.sh": "100755",
            },
        )
        for item in found.seeded():
            content = self.read_blob(item.blob)
            self.assertEqual(manifest.blob_hash(content, item.blob), item.blob)
        skipped = {item.path: item.skipped for item in found.skipped()}
        self.assertEqual(
            skipped,
            {
                "model.bin": "lfs",
                "node_modules/kept/index.js": "excluded",
                "vendor/sub": "submodule",
            },
        )
        module = next(i for i in found.items if i.path == "vendor/sub")
        self.assertEqual((module.mode, module.blob), ("160000", MODULE_COMMIT))

    def test_large_files_are_not_read(self) -> None:
        """Only a file small enough to be a pointer is read."""
        found = self.build()
        big = next(i for i in found.items if i.path == "big.dat")
        self.assertNotIn(big.blob, self.read)
        self.assertTrue(self.read)

    def test_a_listing_of_another_form_is_refused(self) -> None:
        """Without sizes, or cut off."""
        for listing in (b"nonsense\0", b"100644 blob " + b"a" * 40 + b"\tf\0"):
            with self.assertRaises(contract.CabinError):
                manifest.from_tree(SEED, listing, self.read_blob, ())

    def test_no_edit_gives_no_change(self) -> None:
        """A seed followed by submit with no edits (design 12, point 3)."""
        found = self.build()
        current = {item.path: (item.mode, item.blob) for item in found.seeded()}
        changes = manifest.diff(found, current, manifest.excluded_names())
        self.assertEqual(changes, manifest.Changes())


def sample() -> manifest.Manifest:
    """A manifest with one item of each kind."""
    item = manifest.Item
    return manifest.Manifest(
        "demo",
        "main",
        "c" * 40,
        (
            item("a", "100644", "a" * 40),
            item("d/b", "100664", "b" * 40),
            item("d/tool", "100755", "e" * 40),
            item("lfs/model", "100644", "1" * 40, "lfs"),
            item("node_modules/x", "100644", "2" * 40, "excluded"),
            item("vendor/sub", "160000", "3" * 40, "submodule"),
        ),
    )


def unchanged() -> dict[str, tuple[str, str]]:
    """The files in the sandbox right after seeding."""
    return {
        "a": ("100644", "a" * 40),
        "d/b": ("100644", "b" * 40),
        "d/tool": ("100755", "e" * 40),
    }


class DiffTest(unittest.TestCase):
    """What publishing needs (design 12, point 3)."""

    def changes(self, current: dict[str, tuple[str, str]]) -> manifest.Changes:
        """Compare with the sample."""
        return manifest.diff(sample(), current, manifest.DEFAULT_EXCLUDED)

    def test_added_modified_deleted(self) -> None:
        """Also a change of the mode or of the kind alone."""
        current = unchanged()
        del current["a"]
        current["d/b"] = ("100755", "b" * 40)
        current["d/tool"] = ("120000", "e" * 40)
        current["z"] = ("100644", "f" * 40)
        current["a/inner"] = ("100644", "f" * 40)
        self.assertEqual(
            self.changes(current),
            manifest.Changes(
                added=("a/inner", "z"), modified=("d/b", "d/tool"), deleted=("a",)
            ),
        )

    def test_excluded_paths_are_never_added_or_deleted(self) -> None:
        """Also for a seeded file that the list now excludes."""
        current = unchanged()
        current["node_modules/new"] = ("100644", "f" * 40)
        current["node_modules/x"] = ("100644", "f" * 40)
        current["sub/.venv/lib"] = ("100644", "f" * 40)
        self.assertEqual(self.changes(current), manifest.Changes())
        later = manifest.diff(sample(), {"a": ("100644", "a" * 40)}, ("d",))
        self.assertEqual(later, manifest.Changes())
        # A seeded file that is still there is compared all the same.
        edited = {**unchanged(), "d/b": ("100644", "f" * 40)}
        self.assertEqual(
            manifest.diff(sample(), edited, ("d",)),
            manifest.Changes(modified=("d/b",)),
        )

    def test_only_seeded_paths_can_be_deleted(self) -> None:
        """Skipped paths and submodules are not there and not deleted."""
        self.assertEqual(self.changes({}).deleted, ("a", "d/b", "d/tool"))

    def test_changes_to_kept_paths_are_conflicts(self) -> None:
        """At, below or in place of a skipped path or submodule."""
        for path, kept in (
            ("vendor/sub/file", "vendor/sub"),
            ("vendor/sub", "vendor/sub"),
            ("vendor", "vendor/sub"),
            ("lfs/model", "lfs/model"),
            ("lfs", "lfs/model"),
        ):
            with self.subTest(path=path):
                changes = self.changes({**unchanged(), path: ("100644", "f" * 40)})
                self.assertEqual(changes.added, ())
                self.assertEqual(changes.modified, ())
                self.assertEqual(
                    [(where, item.path) for where, item in changes.conflicts],
                    [(path, kept)],
                )
        beside = self.changes({**unchanged(), "vendor/other": ("100644", "f" * 40)})
        self.assertEqual((beside.added, beside.conflicts), (("vendor/other",), ()))


class StoreTest(StateFolder):
    """The record on the host and in every backup."""

    def test_save_and_load(self) -> None:
        """Also a path that is not UTF-8, and through a plain record."""
        odd = manifest.Item("odd\udcff", "100644", "a" * 40)
        whole = manifest.Manifest("demo", "main", "c" * 40, sample().items + (odd,))
        manifest.save("t-1", whole)
        path = contract.paths().seed_manifest("t-1")
        self.assertEqual(json.loads(path.read_text("utf-8"))["format"], 1)
        warnings: list[str] = []
        self.assertEqual(manifest.load("t-1", warnings), whole)
        self.assertEqual(warnings, [])
        copied = json.loads(json.dumps(manifest.as_record(whole)))
        self.assertEqual(manifest.from_record(copied), whole)

    def test_a_missing_manifest(self) -> None:
        """None, so that it is rebuilt from the base commit."""
        self.assertIsNone(manifest.load("t-1", []))

    def test_an_unusable_manifest_is_reported(self) -> None:
        """None with a warning."""
        path = contract.paths().seed_manifest("t-1")
        path.parent.mkdir(parents=True)
        good = manifest.as_record(sample())
        bad = [
            b"{",
            json.dumps({"format": 1}).encode(),
            json.dumps({**good, "items": [["a", "100644"]]}).encode(),
            json.dumps({**good, "items": [["a", "100644", "a", "why"]]}).encode(),
            json.dumps({**good, "commit": 4}).encode(),
        ]
        for content in bad:
            with self.subTest(content=content[:60]):
                for old in path.parent.iterdir():
                    old.unlink()
                path.write_bytes(content)
                warnings: list[str] = []
                self.assertIsNone(manifest.load("t-1", warnings))
                self.assertEqual(len(warnings), 1)

    def test_a_newer_manifest_is_left_alone(self) -> None:
        """Exit code 3, as for every state file."""
        path = contract.paths().seed_manifest("t-1")
        path.parent.mkdir(parents=True)
        path.write_text('{"format": 2}', "utf-8")
        with self.assertRaises(contract.CabinError) as caught:
            manifest.load("t-1", [])
        self.assertEqual(caught.exception.code, contract.Exit.PREREQUISITE)
        self.assertEqual(path.read_text("utf-8"), '{"format": 2}')


if __name__ == "__main__":
    unittest.main()
