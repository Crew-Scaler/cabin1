"""Tests of the path and link checks (unit C7, design 12 point 2, T-19)."""

from __future__ import annotations

import functools
import os
import shutil
import tempfile
import tracemalloc
import unicodedata
import unittest
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path

from cabin1 import contract, paths


def file(path: str) -> paths.Entry:
    """A regular file."""
    return paths.Entry(path, "file")


def folder(path: str) -> paths.Entry:
    """A folder."""
    return paths.Entry(path, "dir")


def link(path: str, target: str) -> paths.Entry:
    """A symbolic link."""
    return paths.Entry(path, "symlink", target)


class Refusing(unittest.TestCase):
    """Base class: expect exit code 2."""

    def refused(self, call: Callable[[], object]) -> contract.CabinError:
        """Return the error of a call that must be refused."""
        with self.assertRaises(contract.CabinError) as caught:
            call()
        self.assertEqual(caught.exception.code, contract.Exit.INVALID)
        return caught.exception


class SafeRelativeTest(Refusing):
    """A path inside the project."""

    def test_relative_paths_pass(self) -> None:
        """Plain relative paths are returned."""
        for text, want in (("a", "a"), ("a/b.txt", "a/b.txt"), ("./a//b", "a/b")):
            self.assertEqual(paths.safe_relative(text), PurePosixPath(want))
        self.assertEqual(paths.safe_relative("."), PurePosixPath("."))

    def test_unsafe_paths_are_refused(self) -> None:
        """Empty, absolute, ``..`` and control characters."""
        for text in ("", "/etc/passwd", "..", "../x", "a/../b", "a/..", "a\0b", "a\nb"):
            with self.subTest(text=text):
                self.refused(functools.partial(paths.safe_relative, text))


class ProblemsTest(unittest.TestCase):
    """The checks of an export (T-19)."""

    def bad(self, *entries: paths.Entry) -> list[str]:
        """Return the refused paths."""
        return [problem.path for problem in paths.problems(entries)]

    def test_a_plain_tree_passes(self) -> None:
        """Files, folders and links that stay inside."""
        self.assertEqual(
            paths.problems(
                [
                    folder("src"),
                    file("src/a.py"),
                    link("src/b.py", "a.py"),
                    link("top", "src/../src/a.py"),
                    link("src/up", "../src"),
                    file(".gitignore"),
                    file("a.git/x"),
                ]
            ),
            [],
        )

    def test_git_paths_in_any_case(self) -> None:
        """``.git`` as a component, in any letter case."""
        for name in (".git", ".GIT/config", "a/.Git/hooks/x", "a/b/.gIt"):
            with self.subTest(name=name):
                self.assertEqual(self.bad(file(name)), [name])

    def test_case_only_collisions(self) -> None:
        """Files and folders that differ only by case."""
        self.assertEqual(self.bad(file("README"), file("readme")), ["readme"])
        self.assertEqual(self.bad(file("Src/a"), file("src/b")), ["src/b"])

    def test_unicode_normalization_collisions(self) -> None:
        """The same letters written in two ways."""
        composed = unicodedata.normalize("NFC", "caf\u00e9")
        split = unicodedata.normalize("NFD", composed)
        self.assertNotEqual(composed, split)
        self.assertEqual(self.bad(file(composed), file(split)), [split])

    def test_dot_dot_and_absolute_paths(self) -> None:
        """Names that leave the tree."""
        for name in ("../x", "a/../../x", "a/..", "/etc/passwd", ""):
            with self.subTest(name=name):
                self.assertEqual(self.bad(file(name)), [name])

    def test_links_that_leave_the_project(self) -> None:
        """Absolute targets and targets above the top."""
        for path, target in (
            ("l", "/etc/passwd"),
            ("l", ".."),
            ("l", "../x"),
            ("a/l", "../../x"),
            ("a/l", "b/../../../x"),
            ("l", ""),
        ):
            with self.subTest(target=target):
                self.assertEqual(self.bad(link(path, target)), [path])

    def test_a_chain_of_links_that_leaves(self) -> None:
        """``b -> a/..`` leaves the project when ``a`` points to the top."""
        self.assertEqual(self.bad(link("a", "."), link("b", "a/..")), ["b"])
        self.assertEqual(self.bad(link("b", "A/.."), link("a", ".")), ["b"])

    def test_a_loop_of_links(self) -> None:
        """Links that cannot be followed are refused."""
        self.assertIn("a", self.bad(link("a", "b/x"), link("b", "a/x")))

    def test_hardlinks_and_special_files(self) -> None:
        """All hardlinks, devices, FIFOs and sockets."""
        self.assertEqual(self.bad(paths.Entry("h", "hardlink", "a")), ["h"])
        self.assertEqual(self.bad(paths.Entry("dev", "other")), ["dev"])

    def test_nothing_below_a_link_or_a_file(self) -> None:
        """An entry cannot be written through another one."""
        self.assertEqual(self.bad(link("d", "."), file("d/x")), ["d/x"])
        self.assertEqual(self.bad(file("D/x"), link("d", ".")), ["d"])
        self.assertEqual(self.bad(file("f"), file("f/x")), ["f/x"])

    def test_the_same_path_twice(self) -> None:
        """Only a folder may be listed again."""
        self.assertEqual(self.bad(file("a"), link("a", "b")), ["a"])
        self.assertEqual(self.bad(folder("a"), folder("a")), [])


class CostTest(unittest.TestCase):
    """What one name may cost and hold (review B3 and M2)."""

    def peak(self, call: Callable[[], object]) -> int:
        """Return the most memory that a call holds."""
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        call()
        most = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        return most

    def test_a_deep_path(self) -> None:
        """Memory grows with the depth, not with its square."""
        deep = "a/" * 2000
        for entries in ([file(deep + "f")], [link(deep + "l", "x")]):
            for check in (paths.problems, paths.link_problems):
                with self.subTest(kind=entries[0].kind, check=check.__name__):
                    cost = self.peak(functools.partial(check, entries))
                    self.assertLess(cost, 4_000_000)

    def test_a_link_that_takes_very_many_steps(self) -> None:
        """Following a link ends, however long the targets are."""
        entries = [link("a", "./" * 5000 + "x"), link("b", "a")]
        self.assertEqual([p.path for p in paths.problems(entries)], ["a", "b"])

    def test_names_that_no_host_holds(self) -> None:
        """Not UTF-8, more than 255 bytes, or a NUL in a link target."""
        odd = b"\xff".decode("utf-8", "surrogateescape")
        for entry in (
            file(odd),
            file(f"a/{odd}/b"),
            link("l", odd),
            link("l", "a\0b"),
            file("n" * 256),
            file("\u00e9" * 128),
        ):
            with self.subTest(entry=ascii(entry.path + entry.target)[:40]):
                self.assertTrue(paths.problems([entry]))
                self.assertTrue(paths.link_problems([entry]))
        self.assertEqual(paths.problems([file("n" * 255)]), [])

    def test_tree_size(self) -> None:
        """The files and folders that names would create, up to a limit."""
        names = ["a/b/c", "./a/b/d", "a", "."]
        self.assertEqual(paths.tree_size(names, 10), 4)
        self.assertEqual(paths.tree_size(names, 4), 4)
        self.assertEqual(paths.tree_size(names, 1), 2)


class CheckLocalTest(Refusing):
    """Host paths of a copy."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.inside = self.root / "tree"
        self.inside.mkdir()
        (self.inside / "a").write_text("a", "utf-8")
        (self.root / "outside").write_text("o", "utf-8")

    def test_plain_paths_pass(self) -> None:
        """A file, a folder and a name that does not exist yet."""
        for path in (self.inside / "a", self.inside, self.inside / "new"):
            self.assertEqual(paths.check_local(path), path)
        self.assertEqual(
            paths.check_local(self.inside / "a", self.inside), self.inside / "a"
        )

    def test_a_link_alone_is_refused(self) -> None:
        """Without a folder to judge by, no link passes."""
        (self.inside / "l").symlink_to("a")
        self.refused(lambda: paths.check_local(self.inside / "l"))

    def test_links_below_a_folder(self) -> None:
        """A relative link that stays inside passes, others do not."""
        good = self.inside / "good"
        good.symlink_to("a")
        self.assertEqual(paths.check_local(good, self.inside), good)
        for name, target in (("up", "../outside"), ("abs", str(self.inside / "a"))):
            with self.subTest(name=name):
                path = self.inside / name
                path.symlink_to(target)
                self.refused(functools.partial(paths.check_local, path, self.inside))

    def test_outside_the_folder(self) -> None:
        """A path that is not below the folder, also through a linked folder."""
        self.refused(lambda: paths.check_local(self.root / "outside", self.inside))
        (self.inside / "d").symlink_to("..")
        self.refused(
            lambda: paths.check_local(self.inside / "d" / "outside", self.inside)
        )

    def test_hardlinks(self) -> None:
        """A file with a second name may be anything."""
        os.link(self.root / "outside", self.inside / "h")
        self.refused(lambda: paths.check_local(self.inside / "h", self.inside))
        self.refused(lambda: paths.check_local(self.inside / "h"))

    def test_special_files(self) -> None:
        """A FIFO is not copied."""
        os.mkfifo(self.inside / "p")
        self.refused(lambda: paths.check_local(self.inside / "p"))


class StagingTest(unittest.TestCase):
    """The host staging folder, the only host place of ``cp``."""

    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.work)
        (self.work / "state" / "projects" / "p").mkdir(parents=True)
        (self.work / "alias").symlink_to("state")
        self.root = self.work / "alias"
        patch = mock.patch.object(contract, "state_root", lambda: self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.folder = self.root / "projects" / "p" / "staging"

    def test_parts_inside(self) -> None:
        """Relative paths, and absolute ones by either name of the folder."""
        real = self.work / "state" / "projects" / "p" / "staging"
        for text, want in (
            ("a", ("a",)),
            ("./a//b/", ("a", "b")),
            (".", ()),
            (str(self.folder), ()),
            (f"{self.folder}/a", ("a",)),
            (f"{real}/a/b", ("a", "b")),
        ):
            with self.subTest(text=text):
                self.assertEqual(paths.staged_parts(text, "p"), want)

    def test_parts_outside(self) -> None:
        """Exit code 8, and the folder is named."""
        for text in (
            "",
            "..",
            "a/../b",
            "../x",
            "a\nb",
            "a\0b",
            "/etc/passwd",
            f"/{self.folder}/a",
            f"{self.folder}/../x",
            f"{self.folder}x",
            str(self.folder.parent),
            str(self.folder).replace("/projects/", "/Projects/"),
        ):
            with self.subTest(text=text):
                with self.assertRaises(contract.CabinError) as caught:
                    paths.staged_parts(text, "p")
                self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
                self.assertIn(str(self.folder), caught.exception.message)
                self.assertEqual(caught.exception.data["staging"], str(self.folder))

    def test_created_for_the_owner_only(self) -> None:
        """When it is opened, not before."""
        self.assertFalse(self.folder.exists())
        for _ in range(2):
            with paths.staging("p") as number:
                self.assertTrue(os.path.samestat(os.fstat(number), self.folder.stat()))
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)

    def test_no_link_is_opened(self) -> None:
        """Not the folder, not one below it, and nothing above the start."""
        self.folder.symlink_to(self.work)
        with self.assertRaises(OSError):
            with paths.staging("p"):
                pass
        self.folder.unlink()
        with paths.staging("p") as number:
            (self.folder / "l").symlink_to(self.work)
            for parts in (("l",), ("..",), ("a/b",), ("none",)):
                with self.subTest(parts=parts):
                    with self.assertRaises(OSError):
                        with paths.opened(number, parts):
                            pass
            with paths.opened(number, ("new", "deeper"), create=True) as below:
                self.assertEqual(os.listdir(below), [])
        self.assertTrue((self.folder / "new" / "deeper").is_dir())

    def test_reading(self) -> None:
        """Only a regular file that has one name."""
        (self.work / "secret").write_text("s", "utf-8")
        with paths.staging("p") as number:
            (self.folder / "a").write_text("a", "utf-8")
            with paths.reading(number, "a") as (content, info):
                self.assertEqual((content.read(), info.st_size), (b"a", 1))
            (self.folder / "soft").symlink_to(self.work / "secret")
            os.link(self.work / "secret", self.folder / "hard")
            os.mkfifo(self.folder / "fifo")
            (self.folder / "dir").mkdir()
            for name in ("soft", "hard", "fifo", "dir", "none"):
                with self.subTest(name=name):
                    with self.assertRaises(OSError):
                        with paths.reading(number, name):
                            pass


if __name__ == "__main__":
    unittest.main()
