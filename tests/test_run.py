"""Tests of the test runner (C0)."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import kit
import run
from kit import env

SAMPLE = """
import unittest
import kit.live


class Sample(unittest.TestCase):
    def test_plain(self):
        pass

    @kit.live.live("T-13", "L")
    def test_live(self):
        pass

    @kit.live.live("T-14", "L")
    def test_live_failing(self):
        self.fail("no")

    @kit.live.live("T-42", "O")
    def test_owner(self):
        pass

    @kit.live.live("T-68", "L")
    def test_live_part(self):
        pass

    @kit.live.live("T-68", "H")
    def test_host_part(self):
        pass
"""


class RunnerTest(unittest.TestCase):
    """python3 tests/run.py."""

    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.results = self.folder / "results.jsonl"
        # A module name of its own, so that no earlier import is reused.
        self.name = f"test_status_{self.folder.name.replace('-', '_')}"
        (self.folder / f"{self.name}.py").write_text(SAMPLE, "utf-8")

    def main(self, *argv: str, tty: bool = False) -> tuple[int, str]:
        """Run the runner on the sample folder."""
        out = io.StringIO()
        stdin = mock.Mock()
        stdin.isatty.return_value = tty
        with mock.patch("sys.stdin", stdin):
            code = run.main(
                list(argv),
                test_dir=self.folder,
                results=self.results,
                describe=lambda: ("abc1234", "v0.57.0"),
                stream=out,
                units={"C10": (self.name.removeprefix("test_"),), "C7": ("nothing",)},
            )
        return code, out.getvalue()

    def lines(self) -> list[dict[str, Any]]:
        """Return the recorded results."""
        if not self.results.exists():
            return []
        return [json.loads(x) for x in self.results.read_text("utf-8").splitlines()]

    def test_kind_a_skips_live_tests(self) -> None:
        """Without --live, live tests do not run and nothing is recorded."""
        code, out = self.main()
        self.assertEqual(code, 0, out)
        self.assertIn("skipped=5", out)
        self.assertEqual(self.lines(), [])

    def test_live_test_is_recorded(self) -> None:
        """A live test adds one line with its result."""
        self.assertEqual(self.main("--live", "T-13")[0], 0)
        self.assertEqual(self.main("--live", "T-14")[0], 1)
        first, second = self.lines()
        self.assertEqual(
            (first["test"], first["kind"], first["result"], first["commit"]),
            ("T-13", "L", "passed", "abc1234"),
        )
        self.assertEqual(first["sbx"], "v0.57.0")
        self.assertRegex(first["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((second["test"], second["result"]), ("T-14", "failed"))

    def test_missing_live_test_is_not_a_pass(self) -> None:
        """A test that does not exist was not run."""
        self.assertEqual(self.main("--live", "T-99")[0], 1)
        self.assertEqual(self.lines(), [])

    def test_owner_tests_need_a_terminal(self) -> None:
        """Kind O and H start only when typed at a terminal."""
        self.assertEqual(self.main("--live", "T-42")[0], 2)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.main("--live", "T-42", tty=True)[0], 0)
        self.assertEqual(self.lines()[0]["kind"], "O")

    def test_one_kind_of_a_test(self) -> None:
        """--kind runs one part, so its live part needs no terminal."""
        self.assertEqual(self.main("--live", "T-68")[0], 2)
        self.assertEqual(self.main("--live", "T-68", "--kind", "L")[0], 0)
        self.assertEqual([x["kind"] for x in self.lines()], ["L"])
        self.assertEqual(self.main("--live", "T-68", "--kind", "H")[0], 2)
        self.assertEqual(self.main("--live", "T-13", "--kind", "H")[0], 1)
        self.assertEqual(len(self.lines()), 1)

    def test_only_one_unit(self) -> None:
        """--only runs the tests of one unit."""
        self.assertEqual(self.main("--only", "C10")[0], 0)
        self.assertEqual(self.main("--only", "C7")[0], 1)
        self.assertEqual(self.main("--only", "C99")[0], 2)

    def test_units_of_the_table(self) -> None:
        """Each unit of the work plan has its test modules."""
        self.assertEqual(run.UNITS["C7"], ("execute", "copy", "paths"))
        for unit in "C0 C1 C2 C3 C4 C5 C6 C7 C8 C9 C10 D1 D6 P1 P4".split():
            self.assertIn(unit, run.UNITS)

    def test_acceptance_script_calls_the_runner(self) -> None:
        """tests/acceptance.sh only calls this runner."""
        script = str(kit.REPO / "tests/acceptance.sh")
        done = env.capture(script, "--only", "C99")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("C99", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
