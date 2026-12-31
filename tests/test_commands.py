"""The tests for every command (test plan). They find the commands themselves.

A command whose handler is still a stub is skipped, visibly, in the tests of
behavior that only a built command has. Nothing marks a module as built: the
tests apply as soon as the unit replaces the Stub handler.
"""

from __future__ import annotations

import itertools
import json
import unittest
from collections.abc import Callable

from kit import common, env, jsoncheck
from test_execute import recent_backup

from cabin1 import contract

REGISTRY = contract.discover()
CORE = "doctor setup create exec cp run job stop repair status".split()
# These make a recovery point when they end, if the newest backup is old.
BACKS_UP = ("exec", "cp", "run", "install")


def label(command: contract.Command) -> str:
    """Return the name of a command for a subtest."""
    return f"{command.name} {command.flag or ''}".strip()


class CommandCase(unittest.TestCase):
    """Base class for tests over all commands."""

    def make_env(self) -> env.Env:
        """Return a fresh environment that is removed after the test."""
        made = env.Env()
        self.addCleanup(made.close)
        return made

    def need_built(self, *commands: contract.Command) -> None:
        """Skip while one of the commands is a stub."""
        for command in commands:
            if isinstance(command.handler, contract.Stub):
                self.skipTest(f"{command.handler.unit} is not built")

    def without_recovery_point(
        self, made: env.Env, *commands: contract.Command
    ) -> None:
        """Keep a recovery point out of a test that is about the commands."""
        if any(command.name in BACKS_UP for command in commands):
            recent_backup(made)

    def prepare(self, made: env.Env, command: contract.Command) -> None:
        """Give the command the project it needs, or skip."""
        if command.needs_project:
            create = REGISTRY.get("create")
            self.need_built(create)
            common.make_project(made)
        if command.name == "submit":
            common.seed_example_project(made)

    def each(self, check: Callable[[contract.Command], None]) -> None:
        """Run a check for every command, each in a subtest of its own.

        A skip or failure ends only the subtest, so no command hides another.
        """
        for command in REGISTRY.commands.values():
            with self.subTest(command=label(command)):
                check(command)


class DescriptionTest(CommandCase):
    """Every command module describes its commands."""

    def test_modules_load(self) -> None:
        """No module fails to load and no command is defined twice."""
        self.assertEqual(REGISTRY.errors, [])

    def test_core_commands_exist(self) -> None:
        """The commands of the Core units are found."""
        names = {command.name for command in REGISTRY.commands.values()}
        self.assertEqual(set(CORE) - names, set())

    def test_command_modules_declare_commands(self) -> None:
        """A module that owns a command has a COMMANDS tuple."""
        for module in ("doctor setup create execute copy jobs recovery status").split():
            with self.subTest(module=module):
                loaded = __import__(f"cabin1.{module}", fromlist=["x"])
                self.assertTrue(loaded.COMMANDS)

    def test_options_lock_and_steps(self) -> None:
        """Lock and owner rights are those of the design; examples parse."""

        def check(command: contract.Command) -> None:
            key = (command.name, command.flag)
            self.assertIn(key, contract.DESIGN_COMMANDS)
            lock, owner_only = contract.DESIGN_COMMANDS[key]
            self.assertEqual(command.lock, lock)
            self.assertEqual(command.owner_only, owner_only)
            self.assertTrue(command.steps)
            self.assertIsInstance(command.options, tuple)
            made = self.make_env()
            argv = common.example_argv(made, command)
            parsed_command, args = contract.parse(argv, REGISTRY)
            self.assertIs(parsed_command, command)
            if any(o.flag == "--project" for o in command.options):
                self.assertEqual(args["project"], common.PROJECT)

        self.each(check)


class ExitCodeTest(CommandCase):
    """Common tests 1, 2 and 5: exit codes, JSON and next."""

    def test_invalid_input(self) -> None:
        """Invalid input gives 2 and changes nothing (T-25)."""

        def check(command: contract.Command) -> None:
            made = self.make_env()
            common.check_invalid_input(made, command)
            self.assertEqual(made.fake.calls(), [])

        self.each(check)

    def test_unexpected_error(self) -> None:
        """An unexpected error gives 1 and one object."""
        self.each(lambda c: common.check_unexpected_error(self.make_env(), c))

    def test_stubs_say_that_they_are_not_built(self) -> None:
        """A stub is never a success and never touches sbx."""

        def check(command: contract.Command) -> None:
            if not isinstance(command.handler, contract.Stub):
                return
            made = self.make_env()
            result = made.run(*common.example_argv(made, command))
            data = jsoncheck.check(result.stdout, result.code)
            self.assertEqual((result.code, data["next"]), (1, "ask_owner"))
            self.assertIn("not built", data["message"])
            self.assertEqual(data["changed"], "no")
            self.assertEqual(made.fake.calls(), [])

        self.each(check)

    def test_owner_only(self) -> None:
        """An agent gets 9 for an owner-only command (T-24)."""

        def check(command: contract.Command) -> None:
            if command.owner_only:
                self.need_built(command)
                common.check_owner_only(self.make_env(), command)

        self.each(check)

    def test_missing_prerequisite(self) -> None:
        """Without sbx a command that needs it gives 3."""

        def check(command: contract.Command) -> None:
            if command.needs_sbx:
                self.need_built(command)
                common.check_missing_sbx(self.make_env(), command)

        self.each(check)

    def test_unknown_project(self) -> None:
        """An unknown project gives 4."""

        def check(command: contract.Command) -> None:
            if command.needs_project:
                self.need_built(command)
                common.check_unknown_project(self.make_env(), command)

        self.each(check)

    def test_blocked_host(self) -> None:
        """A blocked host gives 8; doctor, status, job and stop still work."""

        def check(command: contract.Command) -> None:
            if not (command.uses_sandbox or command.name in common.ALWAYS_WORK):
                return
            self.need_built(command)
            made = self.make_env()
            self.prepare(made, command)
            common.check_blocked_host(made, command)

        self.each(check)

    def test_old_sbx(self) -> None:
        """An sbx below the minimum gives 3; status, job and stop still work."""

        def check(command: contract.Command) -> None:
            if not (command.uses_sandbox or command.name in common.ALWAYS_WORK):
                return
            self.need_built(command)
            made = self.make_env()
            self.prepare(made, command)
            made.fake.on("version", stdout="sbx version v0.56.0 abc (build 1)\n")
            result = made.run(*common.example_argv(made, command))
            jsoncheck.check(result.stdout, result.code, made.registry)
            # doctor reports the old version itself, with the same exit code.
            refused = command.uses_sandbox or command.name == "doctor"
            expected = contract.Exit.PREREQUISITE if refused else contract.Exit.OK
            self.assertEqual(result.code, expected, result.stdout)

        self.each(check)

    def test_unreachable_sbx(self) -> None:
        """An sbx that does not answer gives 10; status says unknown."""

        def check(command: contract.Command) -> None:
            if not command.needs_sbx and command.name != "status":
                return
            self.need_built(command)
            made = self.make_env()
            self.prepare(made, command)
            common.check_unreachable_sbx(made, command)

        self.each(check)


class LockingTest(CommandCase):
    """Common test 3: every pair in the table "What can run together"."""

    def test_every_pair(self) -> None:
        """The second command is refused or runs, as the table says."""
        commands = [
            c
            for c in REGISTRY.commands.values()
            if c.lock
            in (contract.Lock.SHARED, contract.Lock.JOB, contract.Lock.EXCLUSIVE)
            and not c.owner_only
        ]
        self.assertTrue(commands)
        for first, second in itertools.product(commands, repeat=2):
            with self.subTest(first=label(first), second=label(second)):
                self.need_built(first, second)
                made = self.make_env()
                self.prepare(made, first if first.needs_project else second)
                self.without_recovery_point(made, first, second)
                common.check_pair(made, first, second)


class InterruptionTest(CommandCase):
    """Common test 4: stop at every step, repeat, compare."""

    def test_every_step(self) -> None:
        """The result is that of an uninterrupted run."""

        def check(command: contract.Command) -> None:
            self.need_built(command)
            if command.owner_only:
                return

            def make() -> env.Env:
                made = self.make_env()
                self.prepare(made, command)
                self.without_recovery_point(made, command)
                return made

            common.check_command_interruption(make, command)

        self.each(check)


class LimitsFileTest(unittest.TestCase):
    """The owner configuration that the common tests write."""

    def test_short_limits_are_tighter(self) -> None:
        """The tests only shorten limits."""
        shipped = json.loads((common.REPO / "share/limits.json").read_text("utf-8"))
        for name, value in common.SHORT_LIMITS.items():
            self.assertLessEqual(value, shipped[name], name)


if __name__ == "__main__":
    unittest.main()
