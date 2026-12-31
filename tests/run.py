#!/usr/bin/env python3
"""Run the cabin1 tests (test plan, "Kinds of tests").

    python3 tests/run.py              every test of kind A
    python3 tests/run.py --only C7    the tests of one unit
    python3 tests/run.py --live T-13  one live test; its result is recorded
    ... --live T-68 --kind L          only that kind of it

Exit codes: 0 passed, 1 a test failed or none ran, 2 wrong use.
"""

from __future__ import annotations

import argparse
import json
import subprocess  # nosec B404  # git rev-parse and sbx version only
import sys
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TextIO

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import kit  # noqa: E402  pylint: disable=wrong-import-position
import kit.live  # noqa: E402  pylint: disable=wrong-import-position

from cabin1 import contract  # noqa: E402  pylint: disable=wrong-import-position

RESULTS = kit.REPO / ".cabin1-local" / "test-results.jsonl"
# The test modules of each unit: tests/test_NAME.py (workflow/units.md).
UNITS = {
    "C0": ("contract", "kit", "commands", "run"),
    "C1": ("state",),
    "C2": ("locks", "operations"),
    "C3": ("sbx", "defaults"),
    "C4": ("worker",),
    "C5": ("doctor", "setup"),
    "C6": ("create",),
    "C7": ("execute", "copy", "paths"),
    "C8": ("jobs",),
    "C9": ("recovery",),
    "C10": ("status",),
    "D1": ("manifest", "scan", "presence"),
    "D2": ("seed", "repos"),
    "D3": ("backup",),
    "D4": ("remove", "restore", "update"),
    "D5": ("install", "watchdog"),
    "D6": ("packages", "lockfile"),
    "P1": ("candidate",),
    "P2": ("submit",),
    "P3": ("approve", "approvals"),
    "P4": ("publish", "github", "approve_publish"),
    "P5": ("approvalkey", "githubapp", "protection", "setup", "doctor"),
}


def _describe() -> tuple[str, str]:
    """Return the commit under test and the sbx version (live runs only)."""

    def first_line(argv: list[str]) -> str:
        done = subprocess.run(  # nosec B603  # fixed command lines
            argv, cwd=kit.REPO, capture_output=True, text=True, timeout=60, check=True
        )
        return (done.stdout.splitlines() or [""])[0]

    commit = first_line(["git", "rev-parse", "--short", "HEAD"])
    return commit, first_line(["sbx", "version"])


def _cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _cases(item)
        else:
            yield item


def _live_mark(case: unittest.TestCase) -> tuple[str, str] | None:
    method = getattr(case, case.id().rsplit(".", 1)[-1], None)
    return getattr(method, "cabin1_live", None)


def _discover(folder: Path, modules: Sequence[str] | None) -> unittest.TestSuite:
    patterns = ["test_*.py"] if modules is None else [f"test_{m}.py" for m in modules]
    suite = unittest.TestSuite()
    for pattern in patterns:
        loader = unittest.TestLoader()
        suite.addTests(
            loader.discover(str(folder), pattern=pattern, top_level_dir=str(folder))
        )
    return suite


# pylint: disable-next=too-many-locals
def _run_live(
    test_id: str,
    cases: list[unittest.TestCase],
    results: Path,
    describe: Callable[[], tuple[str, str]],
    stream: TextIO,
) -> int:
    """Run one live test and add one line per kind to the results file."""
    kit.live.SELECTED.add(test_id)
    try:
        kit.guard.allow_live_sbx()
        commit, version = describe()
        kinds: dict[str, list[unittest.TestCase]] = {}
        for case in cases:
            mark = _live_mark(case)
            if mark:
                kinds.setdefault(mark[1], []).append(case)
        code = 0
        for kind, selected in sorted(kinds.items()):
            runner = unittest.TextTestRunner(stream=stream, verbosity=2)
            done = runner.run(unittest.TestSuite(selected))
            if not done.wasSuccessful():
                result, code = "failed", 1
            elif done.skipped:
                result, code = "not run", 1
            else:
                result = "passed"
            line = {
                "ts": contract.timestamp(),
                "test": test_id,
                "kind": kind,
                "result": result,
                "commit": commit,
                "sbx": version,
            }
            results.parent.mkdir(parents=True, exist_ok=True)
            with open(results, "a", encoding="utf-8") as log:
                log.write(json.dumps(line) + "\n")
        return code
    finally:
        kit.live.SELECTED.discard(test_id)


# pylint: disable-next=too-many-arguments  # everything a test has to replace
def main(
    argv: Sequence[str] | None = None,
    *,
    test_dir: Path = TESTS,
    results: Path = RESULTS,
    describe: Callable[[], tuple[str, str]] = _describe,
    stream: TextIO | None = None,
    units: Mapping[str, Sequence[str]] | None = None,
) -> int:
    """Run the tests that the arguments ask for."""
    out = sys.stdout if stream is None else stream
    units = UNITS if units is None else units
    parser = argparse.ArgumentParser(description="Run the cabin1 tests.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--only", metavar="UNIT", help="the tests of one unit")
    group.add_argument("--live", metavar="TEST", help="one live test, such as T-13")
    parser.add_argument(
        "--kind", choices=("L", "O", "H"), help="only this kind of the live test"
    )
    args = parser.parse_args(argv)
    if args.only is not None and args.only not in units:
        print(f"unit {args.only} does not exist", file=out)
        return 2
    suite = _discover(test_dir, units[args.only] if args.only else None)
    if args.live:
        cases = [
            c
            for c in _cases(suite)
            if (mark := _live_mark(c))
            and mark[0] == args.live
            and args.kind in (None, mark[1])
        ]
        if not cases:
            print(f"there is no live test {args.live}; not run", file=out)
            return 1
        owner = any((_live_mark(c) or ("", ""))[1] in ("O", "H") for c in cases)
        if owner and not sys.stdin.isatty():
            print(f"{args.live} starts only when typed at a terminal", file=out)
            return 2
        return _run_live(args.live, cases, results, describe, out)
    if not suite.countTestCases():
        print(f"there are no tests for {args.only}; not run", file=out)
        return 1
    done = unittest.TextTestRunner(stream=out, verbosity=1).run(suite)
    return 0 if done.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
