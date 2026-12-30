"""Tests of the sbx client (C3), against the replaced sbx. No live sandbox."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import sys
import time
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import kit
from kit import env
from kit.fakesbx import SAMPLES, FakeSbx
from kit.guard import FAKE_MARKER

from cabin1 import contract, sbx

NAME = "cabin1-t-1"
INSTALL = "cabin1-t-1.install-ab12"
# What an sbx that lost its daemon prints (samples of a cancelled stop).
TRANSPORT = 'error: cannot exec: Post "http://socket/sandbox/x": context canceled\n'
SIGNED_OUT = "error: not signed in\n  try: sbx login\n"


def shipped_limits(**changes: int) -> contract.Limits:
    """Return the shipped limits with shorter waits."""
    data = json.loads((kit.REPO / "share" / "cabin1" / "limits.json").read_text())
    values = {"sbx_retry_wait_s": 0, "sbx_kill_after_s": 1, **changes}
    return dataclasses.replace(contract.Limits.from_json(data), **values)


# A limit that a hanging call reaches soon.
SHORT = {"sbx_timeout_s": 2, "create_timeout_s": 2, "probe_timeout_s": 2}


class SbxCase(unittest.TestCase):
    """One replaced sbx on the PATH of this process."""

    def setUp(self) -> None:
        self.made = env.Env()
        self.addCleanup(self.made.close)
        self.fake = self.made.fake
        self.use_path(self.fake.program.parent)

    def use_path(self, folder: Path) -> None:
        """Make ``folder`` the first place where sbx is looked for."""
        patch = mock.patch.dict(os.environ, {"PATH": f"{folder}:/usr/bin:/bin"})
        patch.start()
        self.addCleanup(patch.stop)

    def client(self, **limits: int) -> sbx.Sbx:
        """Return a client with shipped, or shorter, limits."""
        return sbx.Sbx(shipped_limits(**limits))

    def script(self, body: str) -> None:
        """Use a tiny sbx of this test instead of the replaced one."""
        folder = self.made.root / "script"
        folder.mkdir()
        program = folder / "sbx"
        program.write_text(f"#!{sys.executable} -BI\n# {FAKE_MARKER}\n{body}")
        program.chmod(0o755)
        self.use_path(folder)

    def argvs(self, word: str | None = None) -> list[list[str]]:
        """Return the calls, or those of one command."""
        found = [call["argv"] for call in self.fake.calls()]
        return [a for a in found if word is None or a[0] == word]

    def create(self, client: sbx.Sbx, name: str = NAME, **options: Any) -> None:
        """Create a sandbox with the pinned image."""
        client.create(
            name,
            image=contract.image_pin().ref,
            cpus=2,
            memory_gib=4,
            disk_gib=20,
            **options,
        )

    def own_rules(self, name: str = NAME) -> list[dict[str, Any]]:
        """Return the rules of one sandbox in the replaced sbx."""
        return [r for r in self.fake.rules() if r.get("sandbox_id") == name]

    @contextlib.contextmanager
    def fails(self, code: contract.Exit) -> Iterator[list[contract.CabinError]]:
        """Expect a ``CabinError`` with this exit code."""
        with self.assertRaises(contract.CabinError) as caught:
            found: list[contract.CabinError] = []
            yield found
        found.append(caught.exception)
        self.assertEqual(caught.exception.code, code, caught.exception.message)

    @contextlib.contextmanager
    def within(self, seconds: float) -> Iterator[None]:
        """Fail if the block takes longer."""
        start = time.monotonic()
        yield
        self.assertLess(time.monotonic() - start, seconds)


class CallTest(SbxCase):
    """What every call gets (design sections 6, 9 and 11)."""

    def test_clean_environment(self) -> None:
        """Host variables such as tokens are not passed on."""
        secret = "GH_" + "TOKEN"
        with mock.patch.dict(os.environ, {secret: "value", "SSH_AUTH_SOCK": "/x"}):
            self.client().ls()
        (call,) = self.fake.calls()
        allowed = {"HOME", "USER", "LOGNAME", "PATH", "LANG", "TMPDIR"}
        # Added by macOS and by the Python of the replaced sbx themselves.
        allowed |= {"__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
        self.assertEqual(set(call["env"]) - allowed, set())
        self.assertIn("--no-input", call["argv"])

    def test_no_descriptor_is_inherited(self) -> None:
        """A state file that is open, also inheritably, does not reach sbx."""
        path = self.made.state / "lock"
        path.touch()
        number = os.open(path, os.O_RDONLY)
        self.addCleanup(os.close, number)
        os.set_inheritable(number, True)
        self.client().ls()
        self.assertEqual(len(self.fake.calls()), 1)
        self.fake.assert_no_inherited(self.made.state)

    def test_missing_sbx_is_a_prerequisite(self) -> None:
        """Without sbx the exit code is 3 and next is setup."""
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            with self.fails(contract.Exit.PREREQUISITE) as error:
                self.client().ls()
        self.assertEqual(error[0].next, "cabin1 setup --json")

    def test_relative_path_entries_are_not_searched(self) -> None:
        """An sbx in the current folder, such as a repository, is not used."""
        folder = self.fake.program.parent
        relative = os.path.relpath(folder)
        with mock.patch.dict(os.environ, {"PATH": f"{relative}:/usr/bin"}):
            with self.fails(contract.Exit.PREREQUISITE):
                self.client().ls()
        self.assertEqual(self.fake.calls(), [])

    def test_signed_out_is_not_retried(self) -> None:
        """A signed out sbx gives 3 at once and asks the owner."""
        self.fake.on("ls", exit=1, stderr=SIGNED_OUT)
        with self.fails(contract.Exit.PREREQUISITE) as error:
            self.client().ls()
        self.assertEqual(error[0].next, contract.ASK_OWNER)
        self.assertEqual(len(self.argvs("ls")), 1)

    def test_a_read_is_retried(self) -> None:
        """Two failures, then the answer."""
        self.fake.add_sandbox(NAME)
        self.fake.on("ls", exit=1, stderr="error: daemon unreachable\n", times=2)
        self.assertEqual([s.name for s in self.client().ls()], [NAME])
        self.assertEqual(len(self.argvs("ls")), 3)

    def test_retries_wait_longer_then_give_up(self) -> None:
        """Three attempts with growing waits, then 10."""
        waits: list[float] = []

        class Recording(contract.Clock):
            """Keeps the waits instead of waiting."""

            def sleep(self, seconds: float) -> None:
                waits.append(seconds)

        self.fake.on("ls", exit=1, stderr="error: daemon unreachable\n")
        with mock.patch.object(contract, "CLOCK", Recording()):
            with self.fails(contract.Exit.TEMPORARY) as error:
                self.client(sbx_retry_wait_s=2).ls()
        self.assertEqual(waits, [2, 4])
        self.assertEqual(len(self.argvs("ls")), 3)
        self.assertTrue(error[0].retryable)
        self.assertEqual(error[0].next, "cabin1 status --json")

    def test_bad_answers_are_temporary(self) -> None:
        """Bad JSON, or JSON of another shape, gives 10."""
        for answer in ("{not json", '{"a": 1}', '[{"name": 1}]', '["x"]'):
            with self.subTest(answer=answer):
                self.fake.on("ls", stdout=answer)
                with self.fails(contract.Exit.TEMPORARY):
                    self.client().ls()

    def test_a_hanging_read_is_ended(self) -> None:
        """A call that hangs and ignores SIGTERM is killed (T-86)."""
        self.fake.on("ls", hang=True, ignore_term=True)
        with self.within(15), self.fails(contract.Exit.TEMPORARY):
            self.client(sbx_timeout_s=1).ls()

    def test_a_process_that_keeps_the_pipes(self) -> None:
        """A daemon that sbx starts keeps its output open; the call returns."""
        self.script(
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])\n"
            "print('[]')\n"
        )
        with self.within(5):
            self.assertEqual(self.client().ls(), [])


class ReadTest(SbxCase):
    """The calls that change nothing."""

    def test_ls_and_inspect(self) -> None:
        """``ls`` says status, ``inspect`` says state; missing gives None."""
        ident = self.fake.add_sandbox(NAME, "stopped")
        client = self.client()
        (entry,) = client.ls()
        self.assertEqual((entry.name, entry.id, entry.status), (NAME, ident, "stopped"))
        self.assertEqual(entry.raw["cpus"], 2)
        seen = client.inspect(NAME) or {}
        self.assertEqual(seen["state"], "stopped")
        self.assertIsNone(client.inspect("cabin1-t-2"))
        self.assertEqual(len(self.argvs("inspect")), 2)

    def test_version_settings_and_lists(self) -> None:
        """The values that doctor reads."""
        client = self.client()
        self.assertEqual(client.version(), "0.57.0")
        self.assertEqual(client.setting("ssh.agentForwardingEnabled"), "false")
        self.assertEqual(client.secrets(), [])
        self.assertEqual(client.mcp_servers(), [])
        self.assertEqual(
            client.disk_usage(), json.loads((SAMPLES / "df.json").read_text("utf-8"))
        )
        self.assertEqual(
            client.daemon_status(), (SAMPLES / "daemon-status.txt").read_text("utf-8")
        )
        self.assertEqual(client.daemon_log(20), "")
        self.assertIn(["daemon", "logs", "-n", "20", "--no-input"], self.argvs())
        (template,) = client.templates()
        self.assertEqual(template["repository"], "dhi.io/sbx-templates")
        self.assertEqual(template["tag"], "shell")
        self.assertEqual(template["digest"], contract.image_pin().digest)
        self.assertEqual(template["image_id"], contract.image_pin().digest)

    def test_stored_secrets_and_servers_are_returned(self) -> None:
        """Any line but the empty answer counts; blank output is not trusted."""
        self.fake.on("secret", "ls", stdout="NAME   SCOPE\nsample global\n")
        self.fake.on("mcp", "ls", stdout="sample\n")
        client = self.client()
        self.assertTrue(client.secrets())
        self.assertEqual(client.mcp_servers(), ["sample"])
        self.fake.on("secret", "ls", stdout="")
        with self.fails(contract.Exit.TEMPORARY):
            client.secrets()

    def test_daemon_log_is_untrusted(self) -> None:
        """Escape sequences are removed."""
        self.fake.on("daemon", "logs", stdout="a\x1b[31mb\n")
        self.assertEqual(self.client().daemon_log(1), "a[31mb\n")

    @staticmethod
    def script_source(fake: FakeSbx, *rules: dict[str, Any]) -> None:
        """Answer ``policy ls --source`` without the replaced sbx's handler."""
        fake.on(
            "policy",
            "ls",
            contains="--source",
            stdout=json.dumps({"rules": list(rules)}),
            apply=False,
        )

    def test_policy_rules_and_log(self) -> None:
        """Rules of both types, of one sandbox and by source."""
        self.fake.add_sandbox(INSTALL)
        self.fake.add_rule(INSTALL, "pypi.org:443", resource_type="http")
        client = self.client()
        kinds = {r["resource_type"] for r in client.policy_rules(INSTALL)}
        self.assertLessEqual({"http", "network"}, kinds)
        client.policy_rules(None)
        self.assertEqual(client.policy_rules(INSTALL, source="kit"), [])
        self.assertIn(
            ["policy", "ls", INSTALL, "--json", "--source", "kit", "--no-input"],
            self.argvs(),
        )
        self.assertEqual(client.policy_log(None), {"allowed": [], "blocked": []})
        client.policy_log(INSTALL)

    def test_responds(self) -> None:
        """``exec NAME true`` within its limit; a hang is False."""
        self.fake.add_sandbox(NAME)
        self.assertTrue(self.client().responds(NAME))
        self.fake.on("exec", hang=True)
        with self.within(15):
            self.assertFalse(self.client(**SHORT).responds(NAME))

    def test_a_probe_runs_under_the_inner_limit(self) -> None:
        """The command of a probe is wrapped in ``timeout`` as every other."""
        self.fake.add_sandbox(NAME)
        self.client().probe(NAME, ["true"])
        # By its full path, so that a probe is not taken for a command.
        inner = ["/usr/bin/timeout", "--kill-after=10s", "20", "true"]
        self.assertEqual(self.argvs(), [["exec", "--no-input", NAME, *inner]])

    def test_a_probe_that_its_inner_limit_ended(self) -> None:
        """124 at the limit is no answer; long before it, it is the command's."""
        self.fake.add_sandbox(NAME)
        self.fake.on("exec", exit=124, apply=True)
        done = self.client().probe(NAME, ["tool"])
        self.assertEqual(done.exit_code if done else None, 124)
        self.fake.on("exec", exit=124, delay=1.2, apply=True)
        self.assertIsNone(self.client(probe_timeout_s=1).probe(NAME, ["tool"]))

    def test_no_answer_names_the_daemon_restart(self) -> None:
        """The owner is told what to do; cabin1 does not do it (section 11)."""
        self.fake.on("ls", exit=1)
        with self.fails(contract.Exit.TEMPORARY) as error:
            self.client().ls()
        self.assertIn("`sbx daemon restart`", error[0].message)
        self.assertNotIn("daemon", [argv[0] for argv in self.argvs()])

    def test_a_probe_that_sbx_cannot_run(self) -> None:
        """A missing sandbox is not reported as not responding."""
        with self.fails(contract.Exit.TEMPORARY):
            self.client().responds(NAME)


class ExecTest(SbxCase):
    """``sbx exec``: output, exit codes and failures."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.add_sandbox(NAME)

    def test_result_and_command_line(self) -> None:
        """Flags come before the name, so that they are not the command's."""
        done = self.client().run(NAME, ["tool", "--cloud", "a b"], timeout_s=20)
        self.assertEqual((done.exit_code, done.timed_out, done.truncated), (0, 0, 0))
        self.assertEqual(
            self.argvs(), [["exec", "--no-input", NAME, "tool", "--cloud", "a b"]]
        )

    def test_exit_codes_of_the_command(self) -> None:
        """127 and a plain failure with an error line are the command's own."""
        client = self.client()
        done = client.run(NAME, ["no-such-command"], timeout_s=20)
        self.assertEqual(done.exit_code, 127)
        self.fake.on("exec", exit=1, stderr="error: tests failed\n")
        done = client.run(NAME, ["tool"], timeout_s=20)
        self.assertEqual((done.exit_code, done.stderr), (1, b"error: tests failed\n"))

    def test_started_message_is_removed(self) -> None:
        """The message of sbx on stderr is not part of the output."""
        self.fake.set_sandbox(NAME, status="stopped")
        done = self.client().run(NAME, ["tool"], timeout_s=20)
        self.assertEqual(done.stderr, b"")
        self.fake.set_sandbox(NAME, status="stopped")
        self.fake.on("exec", stderr="warn\n")
        done = self.client().run(NAME, ["tool"], timeout_s=20)
        self.assertEqual(done.stderr, b"warn\n")

    def test_input(self) -> None:
        """Bytes, a stream without descriptor and a file from its position."""
        path = self.made.tmp / "in.txt"
        path.write_bytes(b"skip-rest")
        client = self.client()
        client.run(NAME, ["cat"], timeout_s=20, stdin=b"x" * 300_000)
        client.run(NAME, ["cat"], timeout_s=20, stdin=io.BytesIO(b"from memory"))
        with open(path, "rb") as handle:
            handle.read(5)
            client.run(NAME, ["cat"], timeout_s=20, stdin=handle)
        calls = self.fake.calls()
        self.assertEqual(
            [c["stdin"] for c in calls], ["x" * 300_000, "from memory", "rest"]
        )
        self.assertEqual(calls[0]["argv"], ["exec", "--no-input", "-i", NAME, "cat"])

    def test_output_to_a_stream(self) -> None:
        """A file or memory stream gets everything, without the cap."""
        self.fake.on("exec", stdout="y" * 5000, stderr="note\n")
        client = self.client(output_bytes=100)
        path = self.made.tmp / "out"
        with open(path, "wb") as handle:
            done = client.run(NAME, ["tool"], timeout_s=20, stdout=handle)
        self.assertEqual(path.read_bytes(), b"y" * 5000)
        self.assertEqual((done.stdout, done.stderr), (b"", b"note\n"))
        memory = io.BytesIO()
        client.run(NAME, ["tool"], timeout_s=20, stdout=memory)
        self.assertEqual(memory.getvalue(), b"y" * 5000)

    def test_hostile_and_oversized_output(self) -> None:
        """Beginning and end are kept, the cut is stated, text is clean (T-26)."""
        answer = "BEGIN\x1b[2J\x00" + "x" * 3_000_000 + "\x07END"
        self.fake.on("exec", stdout=answer, stderr=answer)
        done = self.client(output_bytes=100).run(NAME, ["tool"], timeout_s=20)
        self.assertTrue(done.truncated)
        for data in (done.stdout, done.stderr):
            self.assertLess(len(data), 200)
            self.assertTrue(data.startswith(b"BEGIN"))
            self.assertTrue(data.endswith(b"END"))
            self.assertIn(f"{len(answer) - 100} bytes cut".encode(), data)
            text, cut = contract.cap_output(data, 100)
            self.assertTrue(cut)
            self.assertNotIn("\x1b", text)
            self.assertNotIn("\x00", text)

    def test_host_limit_ends_the_call_once(self) -> None:
        """A timed out command is reported and never run again."""
        self.fake.on("exec", hang=True, ignore_term=True, stdout="part")
        with self.within(15):
            done = self.client().run(NAME, ["tool"], timeout_s=1)
        self.assertEqual((done.exit_code, done.timed_out), (124, True))
        self.assertEqual(done.stdout, b"part")
        self.assertEqual(len(self.argvs("exec")), 1)

    def test_failure_partway_is_cut_off(self) -> None:
        """sbx loses its daemon: 11, not 10, and no second run (T-60)."""
        self.fake.on("exec", exit=1, stdout="half", stderr=TRANSPORT)
        with self.fails(contract.Exit.CUT_OFF) as error:
            self.client().run(NAME, ["tool"], timeout_s=20)
        self.assertEqual(len(self.argvs("exec")), 1)
        self.assertEqual(error[0].changed, contract.Changed.UNKNOWN)
        self.assertFalse(error[0].retryable)
        self.assertEqual(error[0].data["stdout"], "half")
        self.assertEqual(error[0].next, "cabin1 exec --project t-1 -- ls -la")

    def test_killed_sbx_is_cut_off(self) -> None:
        """sbx ends by a signal that cabin1 did not send."""
        self.script("import os\nos.kill(os.getpid(), 9)\n")
        with self.fails(contract.Exit.CUT_OFF):
            self.client().run(NAME, ["tool"], timeout_s=20)

    def test_status_125(self) -> None:
        """sbx could not run the command: 10, or 3 when signed out, never 6."""
        client = self.client()
        with self.fails(contract.Exit.TEMPORARY):
            client.run("cabin1-t-2", ["tool"], timeout_s=20)
        self.fake.on("exec", exit=125, stderr=SIGNED_OUT)
        with self.fails(contract.Exit.PREREQUISITE):
            client.run(NAME, ["tool"], timeout_s=20)
        self.assertEqual(len(self.argvs("exec")), 2)

    def test_refused_input(self) -> None:
        """Foreign sandboxes and a command that looks like a flag."""
        client = self.client()
        for name, argv in (
            ("other", ["tool"]),
            ("-x", ["tool"]),
            (NAME, []),
            (NAME, ["--cloud"]),
        ):
            with self.subTest(name=name, argv=argv), self.assertRaises(ValueError):
                client.run(name, argv, timeout_s=20)
        self.assertEqual(self.fake.calls(), [])


class SessionTest(SbxCase):
    """A session that a worker holds open."""

    def start(self, argv: list[str]) -> tuple[sbx.Session, Path, Path]:
        """Start a command with output files."""
        out, err = self.made.tmp / "out", self.made.tmp / "err"
        with open(out, "wb") as stdout, open(err, "wb") as stderr:
            session = self.client().start(
                NAME, argv, stdin=None, stdout=stdout, stderr=stderr
            )
        self.addCleanup(session.end)
        return session, out, err

    def test_output_and_exit_code(self) -> None:
        """Output goes to the files; the exit code is that of sbx."""
        self.fake.add_sandbox(NAME)
        self.fake.on("exec", exit=3, stdout="o", stderr="e")
        session, out, err = self.start(["tool"])
        self.assertEqual(session.wait(20), 3)
        self.assertEqual((out.read_bytes(), err.read_bytes()), (b"o", b"e"))

    def test_end_a_session_that_ignores_sigterm(self) -> None:
        """``wait`` returns None while it runs; ``end`` kills it."""
        self.fake.add_sandbox(NAME)
        self.fake.on("exec", hang=True, ignore_term=True)
        session, _, _ = self.start(["tool"])
        self.fake.wait_for_call("exec")
        self.assertIsNone(session.wait(0.1))
        with self.within(10):
            session.end()
        self.assertEqual(session.wait(0), -9)


class CreateTest(SbxCase):
    """``sbx create`` with the hardened flags."""

    def test_an_image_that_cannot_be_pulled(self) -> None:
        """Exit code 3 with the image and the cause, without a second try."""
        self.fake.on("create", exit=1, stderr="ERROR: failed to pull image\n")
        with self.fails(contract.Exit.PREREQUISITE) as error:
            self.create(self.client())
        self.assertIn(contract.image_pin().ref, error[0].message)
        self.assertIn("pull", error[0].message)
        self.assertEqual(error[0].next, contract.ASK_OWNER)
        self.assertFalse(error[0].retryable)
        self.assertEqual(len(self.argvs("create")), 1)

    def test_hardened_flags(self) -> None:
        """No workspace, limits, skills and MCP off, and the own deny rule."""
        self.create(self.client())
        (call,) = self.fake.calls()
        self.assertEqual(
            call["argv"],
            ["create", "shell", "--name", NAME, "-t", contract.image_pin().ref]
            + ["--pull", "missing", "--deny-network", "**", "--cpus", "2"]
            + ["--memory", "4g", "--skills", "off", "--static-mcp", "none"]
            + ["--no-input"],
        )
        self.assertEqual(call["env"]["DOCKER_SANDBOXES_ROOT_SIZE"], "20g")
        self.assertEqual([r["decision"] for r in self.own_rules()], ["deny"])

    def test_install_sandbox_without_deny_rule(self) -> None:
        """Only an install sandbox may leave the own deny rule off."""
        client = self.client()
        self.create(client, INSTALL, own_deny=False)
        self.assertEqual(self.own_rules(INSTALL), [])
        self.assertNotIn("--deny-network", self.fake.calls()[0]["argv"])
        for name in (NAME, "cabin1-t-1.test-ab12"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.create(client, name, own_deny=False)
        self.assertEqual(len(self.fake.calls()), 1)

    def test_environment(self) -> None:
        """Each variable is its own ``--env KEY=VALUE``, never a bare KEY."""
        wanted = {"B_2": "a=b c", "_a": ":all:"}
        with mock.patch.dict(os.environ, {"B_2": "host", "_a": "host"}):
            self.create(self.client(), environment=wanted)
        (call,) = self.fake.calls()
        self.assertEqual(
            call["argv"][-5:],
            ["--env", "B_2=a=b c", "--env", "_a=:all:", "--no-input"],
        )
        self.assertEqual(self.fake.sandboxes()[NAME]["env"], wanted)
        # They are for the sandbox, not for the sbx process on the host.
        self.assertEqual(set(wanted) & set(call["env"]), set())

    def test_environment_that_reads_as_something_else(self) -> None:
        """A bare KEY would take the value of the host, so nothing odd passes."""
        client = self.client()
        for name, value in (
            ("", "x"),
            ("A=B", "x"),
            ("-A", "x"),
            ("1A", "x"),
            ("A B", "x"),
            ("A\n", "x"),
            ("\u00c4", "x"),
            ("A", ""),
            ("A", "x\ny"),
            ("A", "x\n"),
            ("A", "x\x00"),
            ("A", "\x1b[2J"),
        ):
            with self.subTest(name=name, value=value):
                with self.assertRaises(ValueError):
                    self.create(client, environment={"OK": "1", name: value})
        self.assertEqual(self.fake.calls(), [])

    def test_name_clash(self) -> None:
        """An existing sandbox gives 5 and is not changed."""
        self.fake.add_sandbox(NAME)
        with self.fails(contract.Exit.CONFLICT) as error:
            self.create(self.client())
        self.assertEqual(error[0].next, contract.ASK_OWNER)
        self.assertEqual(len(self.argvs("create")), 1)

    def test_failed_call_that_did_create(self) -> None:
        """The change is checked before a second attempt."""
        self.fake.on("create", exit=1, stderr="error: context canceled\n", apply=True)
        self.create(self.client())
        self.assertEqual(len(self.argvs("create")), 1)

    def test_hanging_call_that_did_create(self) -> None:
        """A time limit is not the end if the sandbox is there."""
        self.fake.on("create", hang=True, apply=True)
        with self.within(20):
            self.create(self.client(**SHORT))
        self.assertEqual(len(self.argvs("create")), 1)

    def test_failed_create_is_retried_then_given_up(self) -> None:
        """Nothing was created: three attempts, then 10."""
        self.fake.on("create", exit=1, stderr="error: context canceled\n")
        with self.fails(contract.Exit.TEMPORARY) as error:
            self.create(self.client())
        self.assertEqual(len(self.argvs("create")), 3)
        self.assertEqual(error[0].changed, contract.Changed.UNKNOWN)

    def test_a_sandbox_without_its_deny_rule_is_not_accepted(self) -> None:
        """A half made sandbox is reported, not taken as done."""
        answer = json.dumps({"rules": []})
        self.fake.on("policy", "ls", stdout=answer)
        self.fake.on("create", exit=1, stderr="error: context canceled\n", apply=True)
        with self.fails(contract.Exit.TEMPORARY):
            self.create(self.client())


class StopAndRemoveTest(SbxCase):
    """``stop`` and ``rm``, which can hang forever (T-86)."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.add_sandbox(NAME)

    def status(self) -> str:
        """Return the status of the sandbox."""
        return str(self.fake.sandboxes()[NAME]["status"])

    def test_stop(self) -> None:
        """Success also if already stopped or missing."""
        client = self.client()
        self.assertTrue(client.stop(NAME))
        self.assertEqual(self.status(), "stopped")
        self.assertTrue(client.stop(NAME))
        self.assertTrue(client.stop("cabin1-t-2"))

    def test_stop_that_never_returns(self) -> None:
        """The client is ended within its limit and reports stuck."""
        self.fake.on("stop", hang=True, ignore_term=True)
        with self.within(15):
            self.assertFalse(self.client(stop_timeout_s=1).stop(NAME))
        self.assertEqual(len(self.argvs("stop")), 1)

    def test_stop_when_nothing_answers(self) -> None:
        """``ls`` hangs too: still a result, within the limits."""
        self.fake.on("*", hang=True)
        with self.within(30):
            self.assertFalse(self.client(stop_timeout_s=1, sbx_timeout_s=1).stop(NAME))

    def test_hanging_stop_that_did_stop(self) -> None:
        """``ls`` says stopped, so it is not stuck."""
        self.fake.on("stop", hang=True, apply=True)
        self.assertTrue(self.client(stop_timeout_s=2).stop(NAME))

    def test_stop_that_keeps_failing(self) -> None:
        """Still running after three attempts is stuck."""
        self.fake.on("stop", exit=1, stderr="error: context canceled\n")
        self.assertFalse(self.client().stop(NAME))
        self.assertEqual(len(self.argvs("stop")), 3)

    def test_remove(self) -> None:
        """``rm --force``; a missing sandbox is done."""
        client = self.client()
        client.remove(NAME)
        self.assertEqual(self.fake.sandboxes(), {})
        self.assertIn(["rm", NAME, "--force", "--no-input"], self.argvs())
        client.remove(NAME)

    def test_remove_that_never_returns(self) -> None:
        """The sandbox is stuck: exit code 8 and the owner."""
        self.fake.on("rm", hang=True)
        with self.within(15), self.fails(contract.Exit.REFUSED) as error:
            self.client(stop_timeout_s=1).remove(NAME)
        self.assertIn("sbx daemon restart", error[0].message)
        self.assertEqual(error[0].next, contract.ASK_OWNER)

    def test_remove_that_keeps_failing(self) -> None:
        """Still there after three attempts: 10."""
        self.fake.on("rm", exit=1, stderr="error: context canceled\n")
        with self.fails(contract.Exit.TEMPORARY):
            self.client().remove(NAME)
        self.assertEqual(len(self.argvs("rm")), 3)

    def test_foreign_sandboxes_are_not_touched(self) -> None:
        """Only names of cabin1 are stopped or removed."""
        client = self.client()
        actions: tuple[Callable[[str], object], ...] = (client.stop, client.remove)
        for action in actions:
            with self.assertRaises(ValueError):
                action("trial-a1")
        self.assertEqual(self.fake.calls(), [])


class ChangeTest(SbxCase):
    """Policy rules and settings."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.add_sandbox(NAME)
        self.fake.add_sandbox(INSTALL)

    def test_deny_rules(self) -> None:
        """The own rule, and one that blocks a kit rule."""
        client = self.client()
        client.deny_all(NAME)
        client.deny_rule(INSTALL, "example.com:443")
        self.assertEqual(self.own_rules()[0]["resources"], ["**"])
        self.assertEqual(self.own_rules(INSTALL)[0]["decision"], "deny")

    def test_allow_registry(self) -> None:
        """GET and HEAD on port 443, only for an install sandbox."""
        client = self.client()
        client.allow_registry(INSTALL, "pypi.org")
        self.assertIn(
            ["policy", "allow", "network", "--sandbox", INSTALL, "pypi.org:443"]
            + ["--method", "GET,HEAD", "--no-input"],
            self.argvs(),
        )
        for name, host in ((NAME, "pypi.org"), (INSTALL, "**"), (INSTALL, "a.b:80")):
            with self.subTest(name=name, host=host), self.assertRaises(ValueError):
                client.allow_registry(name, host)
        self.assertEqual(len(self.argvs("policy")), 1)

    def test_remove_rule(self) -> None:
        """With --force; the own deny rule is never removed."""
        client = self.client()
        client.allow_registry(INSTALL, "pypi.org")
        client.remove_rule(INSTALL, "pypi.org:443")
        self.assertEqual(self.own_rules(INSTALL), [])
        self.assertIn("--force", self.argvs("policy")[-1])
        for name in (NAME, INSTALL):
            with self.assertRaises(ValueError):
                client.remove_rule(name, "**")

    def test_change_is_checked_before_a_retry(self) -> None:
        """A failed call that did its work is not repeated."""
        self.fake.on("policy", "deny", exit=1, stderr="error: x\n", apply=True)
        self.client().deny_all(NAME)
        self.assertEqual(len([a for a in self.argvs() if a[1] == "deny"]), 1)

    def test_change_that_did_not_happen(self) -> None:
        """Three attempts, then 10 with an unknown change."""
        self.fake.on("policy", "deny", exit=1, stderr="error: x\n")
        with self.fails(contract.Exit.TEMPORARY) as error:
            self.client().deny_all(NAME)
        self.assertEqual(error[0].changed, contract.Changed.UNKNOWN)
        self.assertEqual(len([a for a in self.argvs() if a[1] == "deny"]), 3)

    def test_settings_and_init(self) -> None:
        """A setting is changed; the policy is only initialized to deny-all."""
        client = self.client()
        client.set_setting("ssh.agentForwardingEnabled", "true")
        self.assertEqual(client.setting("ssh.agentForwardingEnabled"), "true")
        client.init_policy()
        self.assertIn(["policy", "init", "deny-all", "--no-input"], self.argvs())
        with self.assertRaises(ValueError):
            client.set_setting("-x", "1")

    def test_never_restarts_the_daemon(self) -> None:
        """No method does, also when stop and rm hang (design section 11)."""
        client = self.client(stop_timeout_s=1)
        client.set_setting("ssh.agentForwardingEnabled", "false")
        client.daemon_status()
        client.daemon_log(5)
        client.init_policy()
        self.fake.on("stop", hang=True)
        self.fake.on("rm", hang=True)
        self.assertFalse(client.stop(NAME))
        with self.fails(contract.Exit.REFUSED):
            client.remove(NAME)
        for argv in self.argvs():
            self.assertNotIn("restart", argv)
            self.assertNotEqual(argv[:2], ["daemon", "stop"])


if __name__ == "__main__":
    unittest.main()
