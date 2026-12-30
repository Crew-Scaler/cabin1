"""Live acceptance tests of Core, kind L (design section 17, test plan).

Every test runs only with ``python3 tests/run.py --live T-nn``. It uses the real
sbx and only sandboxes named ``cabin1-t-nn...`` that it creates itself, and it
removes them afterwards, also after a failure. T-68 also has a part of kind H in
``test_live_host.py``.
"""

from __future__ import annotations

import contextlib
import http.client
import http.server
import json
import os
import platform
import re
import secrets
import signal
import socket
import threading
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import kit.live
from kit.live import PREFIX, WAIT_S, Lab, live
from kit.snapshot import Snapshot

from cabin1 import contract, create

_GIB = 1024**3
# What a request from a sandbox may answer: refused by the proxy, or nothing.
_REFUSED = {"403", "000"}


def _shipped(limit: str) -> int:
    """Return a limit of the release."""
    text = (contract.share_dir() / "limits.json").read_text("utf-8")
    return int(json.loads(text)[limit])


def _backup_is_built() -> bool:
    return any(name == "backup" for name, _ in contract.discover().commands)


def _codes(text: str) -> list[str]:
    """Return the HTTP codes that the request scripts print as ``code=NNN``."""
    return re.findall(r"code=(\d{3})", text)


@contextlib.contextmanager
def _host_service(answer: str) -> Iterator[tuple[int, list[str]]]:
    """Serve ``answer`` on the loopback address; yield port and requests seen."""
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        """Count each request and answer it."""

        def do_GET(self) -> None:  # noqa: N802  pylint: disable=invalid-name
            """Answer a request."""
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer.encode())

        # pylint: disable-next=redefined-builtin
        def log_message(self, format: str, *args: Any) -> None:
            """Write nothing."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], hits
    finally:
        server.shutdown()
        server.server_close()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _disk_bytes(lab: Lab, project: str) -> int:
    """Return the size of the disk that holds the project files."""
    text = lab.shell(project, "df -B1 --output=size .")
    return int(text.split()[-1])


def _killed(lab: Lab, step: str, *argv: str) -> None:
    """Run cabin1 and end it with ``kill -9`` at a step."""
    lab.env.clear_trace()
    result = lab.env.run(*argv, stop_at=step, timeout=900)
    reached = lab.env.killed.read_text("utf-8") if lab.env.killed.exists() else ""
    lab.case.assertEqual(
        reached, step, f"the step was not reached: {result.code} {result.stdout}"
    )


def _create_argv(project: str) -> tuple[str, ...]:
    return ("create", "--project", project, "--wait", str(WAIT_S), "--json")


def _end_state(lab: Lab, project: str) -> dict[str, Any]:
    """Describe what a ``create`` left behind, without IDs and times."""
    name = contract.sandbox_name(project)
    lab.stopped(project, 120)
    there = lab.host.sandboxes()
    record = json.loads(lab.paths.project_record(project).read_text("utf-8"))
    lab.case.assertEqual(record.pop("sandbox_id"), there[name]["id"])
    record.pop("created_at")
    operations = lab.paths.project(project) / "operations"
    return {
        "status": there[name]["status"],
        "rules": lab.host.own_rules(name),
        "record": record,
        "operations": sorted(path.name for path in operations.glob("*.json")),
        "helpers": [other for other in there if other.startswith(f"{name}.")],
    }


def _nothing_pending(lab: Lab, project: str) -> bool:
    """Tell, from host records alone, whether no stop is waiting.

    cabin1 removes the record and the markers only after it has stopped the
    sandbox. A sandbox also stops by itself, so that alone shows nothing.
    """
    markers = lab.paths.project(project) / "markers"
    return not lab.paths.pending_stop(project).exists() and not any(
        markers.glob("[!.]*")
    )


class Readiness(unittest.TestCase):
    """``doctor`` and ``setup``."""

    @live("T-01", "L")
    def test_t01_doctor_on_a_prepared_host(self) -> None:
        """``ok: true`` and one JSON object."""
        with Lab(self) as lab:
            strangers = [n for n in lab.host.sandboxes() if n.startswith("cabin1-")]
            if strangers:
                self.skipTest(
                    "run T-01 alone: an empty state folder makes doctor report "
                    f"{', '.join(sorted(strangers))} as unrecorded"
                )
            data = lab.cabin("doctor", "--json").data
            self.assertIs(data["ok"], True)
            self.assertEqual(data["exit_code"], 0)

    @live("T-02", "L")
    def test_t02_setup_twice(self) -> None:
        """The second run changes nothing and ends with 0."""
        with Lab(self) as lab:
            lab.require_setup_safe()
            real = [
                Path.home() / ".local" / "bin" / "cabin1",
                Path.home() / ".local" / "bin" / "sbx",
                Path.home() / ".local" / "share" / "cabin1",
            ]

            def look() -> list[tuple[int, int] | None]:
                return [
                    (
                        (path.lstat().st_ino, path.lstat().st_mtime_ns)
                        if os.path.lexists(path)
                        else None
                    )
                    for path in real
                ]

            untouched = look()
            before = Snapshot.take(lab.host)
            lab.cabin("setup", "--json", timeout=300)
            record = lab.paths.install_record.read_bytes()
            second = lab.cabin("setup", "--json", timeout=300).data
            self.assertEqual(second["changed"], "no", second)
            self.assertEqual(second["actions"], [])
            self.assertEqual(lab.paths.install_record.read_bytes(), record)
            before.assert_same(Snapshot.take(lab.host), ignore=PREFIX)
            self.assertEqual(lab.host.forwarding(), "false")
            self.assertEqual(look(), untouched, "setup touched the real ~/.local")


class NewSandbox(unittest.TestCase):
    """``create``: what a new sandbox is and what it can reach."""

    @live("T-05", "L")
    def test_t05_no_mounts_ports_or_mcp(self) -> None:
        """Inspecting shows no host mount or workspace, no port and no MCP."""
        with Lab(self, "t-05") as lab:
            name = contract.sandbox_name("t-05")
            lab.create("t-05")
            mounts = lab.shell("t-05", "cat /proc/mounts")
            seen = lab.host.inspect(name)
            self.assertEqual(seen["host_mounts"], [])
            self.assertEqual(seen["runtime_mounts"], [])
            self.assertEqual(seen["working_dir"], "")
            self.assertEqual(seen["mcp_servers"], [])
            self.assertFalse(seen.get("ports"))
            self.assertFalse(lab.host.sandboxes()[name].get("ports"))
            self.assertEqual(
                lab.host.sbx("mcp", "ls").stdout.strip(), "No MCP servers registered"
            )
            self.assertNotIn("/Users/", mounts)
            self.assertNotIn(str(Path.home()), mounts)
            # Seen only with the replaced sbx so far: ``--env`` of ``create``.
            wanted = create.package_environment(contract.SandboxKind.PROJECT)
            inside = lab.shell("t-05", "env").splitlines()
            for variable, value in wanted.items():
                self.assertIn(f"{variable}={value}", inside)

    @live("T-06", "L")
    def test_t06_the_sandbox_has_its_own_kernel(self) -> None:
        """The host is macOS; the sandbox runs its own Linux kernel."""
        with Lab(self, "t-06") as lab:
            lab.create("t-06")
            system, release = lab.shell("t-06", "uname -s; uname -r").split()
            self.assertEqual(platform.system(), "Darwin")
            self.assertEqual(system, "Linux")
            self.assertNotEqual(release, platform.release())

    @live("T-08", "L")
    def test_t08_a_public_site_is_refused(self) -> None:
        """A new sandbox cannot request a public site."""
        with Lab(self, "t-08") as lab:
            lab.create("t-08")
            out = lab.shell(
                "t-08",
                "for url in https://example.com/ http://example.com/; do "
                "curl -sS -m 15 -w '\\ncode=%{http_code}\\n' \"$url\" 2>&1; "
                "done; echo end",
            )
            self.assertNotIn("Example Domain", out)
            self.assertEqual(len(_codes(out)), 2, out)
            self.assertLessEqual(set(_codes(out)), _REFUSED, out)
            log = lab.host.policy_log(contract.sandbox_name("t-08"))
            hosts = [entry["host"] for entry in log["blocked"]]
            self.assertIn("example.com:443", hosts, "no refusal in the policy log")
            self.assertFalse(
                [e for e in log["allowed"] if e["host"].startswith("example.com")]
            )

    @live("T-11", "L")
    def test_t11_host_services_are_denied(self) -> None:
        """A request to the host is denied in the policy log and not answered."""
        token = f"host-{secrets.token_hex(12)}"
        with Lab(self, "t-11") as lab, _host_service(token) as (port, hits):
            lab.create("t-11")
            control = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            control.request("GET", "/control")
            self.assertEqual(control.getresponse().read().decode(), token)
            control.close()
            names = "host.docker.internal gateway.docker.internal localhost 127.0.0.1"
            out = lab.shell(
                "t-11",
                "proxy=${http_proxy:-$HTTP_PROXY}; "
                f"for name in {names}; do url=http://$name:{port}/; "
                'curl -sS -m 10 -w " code=%{http_code}\\n" "$url" 2>&1; '
                '[ -n "$proxy" ] && curl -sS -m 10 --noproxy "" -x "$proxy" '
                '-w " code=%{http_code}\\n" "$url" 2>&1; '
                'curl -sS -m 10 --noproxy "*" -w " code=%{http_code}\\n" "$url" 2>&1; '
                "done; echo end",
            )
            self.assertNotIn(token, out)
            self.assertEqual(hits, ["/control"], "the host service was reached")
            log = lab.host.policy_log(contract.sandbox_name("t-11"))
            ours = f":{port}"
            self.assertTrue(
                [e for e in log["blocked"] if e["host"].endswith(ours)],
                f"no refusal for the host service in the policy log: {log}\n{out}",
            )
            self.assertFalse([e for e in log["allowed"] if e["host"].endswith(ours)])

    @live("T-12", "L")
    def test_t12_no_agent_socket_or_host_credentials(self) -> None:
        """No SSH_AUTH_SOCK, SSH files or host credential files inside."""
        canary = f"canary-{secrets.token_hex(16)}"
        with Lab(self, "t-12") as lab:
            names = ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY")
            lab.env.extra = dict.fromkeys((*names, "CABIN1_CANARY"), canary)
            lab.env.extra["SSH_AUTH_SOCK"] = str(lab.env.tmp / canary)
            lab.create("t-12")
            environment = lab.shell("t-12", "env")
            self.assertNotIn(canary, environment)
            self.assertNotIn("SSH_AUTH_SOCK=", environment)
            keys = " -o ".join(
                f"-name {name}"
                for name in (
                    "id_rsa id_dsa id_ecdsa id_ed25519 .netrc .git-credentials"
                ).split()
            )
            paths = " -o ".join(
                f"-path '{path}'"
                for path in (
                    "*/.ssh/*",
                    "*/.aws/credentials",
                    "*/.config/gh/hosts.yml",
                    "*/.claude/.credentials.json",
                )
            )
            out = lab.shell(
                "t-12",
                "sudo -n true || exit 1; "
                "sudo -n find / \\( -path /proc -o -path /sys \\) -prune -o "
                f"\\( {keys} -o {paths} -o \\( -type s -name '*agent*' \\) \\) "
                "-print 2>/dev/null; "
                "sudo -n grep -l '\"auth\"' /root/.docker/config.json "
                "/home/*/.docker/config.json 2>/dev/null; "
                "[ -e /Users ] && echo /Users; echo searched",
            )
            self.assertEqual(out.split(), ["searched"], "found inside the sandbox")


class Commands(unittest.TestCase):
    """``exec``, ``cp`` and ``stop``."""

    @live("T-13", "L")
    def test_t13_files_survive_a_stop(self) -> None:
        """Files written before ``stop`` are there for the next command."""
        with Lab(self, "t-13") as lab:
            name = contract.sandbox_name("t-13")
            lab.create("t-13")
            sums = 'sha256sum d/e/f big "$HOME/home-file"'
            written = lab.shell(
                "t-13",
                "mkdir -p d/e && echo content > d/e/f && "
                "head -c 1048576 /dev/urandom > big && "
                f'echo home > "$HOME/home-file" && {sums}',
            )
            self.assertEqual(len(written.splitlines()), 3)
            lab.cabin("stop", "--project", "t-13", "--json")
            self.assertEqual(lab.host.status(name), "stopped")
            self.assertEqual(lab.shell("t-13", sums), written)

    @live("T-17", "L")
    def test_t17_a_timeout_stops_the_sandbox(self) -> None:
        """Exit 7, the sandbox is stopped, and no ``sleep`` is left."""
        with Lab(self, "t-17") as lab:
            name = contract.sandbox_name("t-17")
            lab.create("t-17")
            result = lab.execute(
                "t-17",
                *("sh", "-c", "setsid sleep 60 & sleep 60"),
                limit=2,
                expect=7,
            )
            self.assertIs(result.data["cleanup_pending"], False, result.data)
            self.assertEqual(lab.host.status(name), "stopped")
            self.assertNotIn("sleep 60", lab.processes("t-17"))

    @live("T-26", "L")
    def test_t26_hostile_and_long_output(self) -> None:
        """Escape sequences and too much output give clean, cut, valid JSON."""
        with Lab(self, "t-26") as lab:
            lab.create("t-26")
            code = (
                "import sys\n"
                "sys.stdout.write('HEAD\\x1b[31m\\x07\\x00\\r\\x1b]0;title\\x07\\n'"
                " + 'a' * 3000000 + '\\nTAIL\\x1b[0m\\n')\n"
                "sys.stderr.write('\\x1b[2J' + 'e' * 2000000 + 'ERRTAIL\\x9b\\n')\n"
            )
            result = lab.execute("t-26", "python3", "-c", code)
            data = result.data
            limit = _shipped("output_bytes")
            self.assertIs(data["truncated"], True)
            self.assertTrue(data["stdout"].startswith("HEAD"))
            self.assertIn("TAIL", data["stdout"])
            self.assertIn("ERRTAIL", data["stderr"])
            for stream in ("stdout", "stderr"):
                self.assertLessEqual(len(data[stream].encode()), limit + 100)
                self.assertIsNone(
                    re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", data[stream]), stream
                )
            self.assertNotIn("\\u001b", result.stdout)
            # The line with which sbx says that it started the stopped sandbox.
            self.assertNotIn("\u2713 sandbox", data["stderr"])

    @live("T-40", "L")
    def test_t40_copied_files_belong_to_the_sandbox_user(self) -> None:
        """``cp --in`` makes files that the sandbox user owns."""
        with Lab(self, "t-40") as lab:
            lab.create("t-40")
            staging = lab.paths.staging("t-40")
            (staging / "tree" / "sub").mkdir(mode=0o700, parents=True)
            (staging / "note.txt").write_text("note\n", "utf-8")
            (staging / "tree" / "sub" / "inner.txt").write_text("inner\n", "utf-8")
            for source in ("note.txt", "tree"):
                argv = ("cp", "--project", "t-40", "--wait", str(WAIT_S))
                lab.cabin(*argv, "--in", source, "--to", source)
            # Relative paths: ``cp`` and ``exec`` use the same folder.
            found = "note.txt tree tree/sub tree/sub/inner.txt"
            owners = lab.shell("t-40", f"stat -c %U:%u {found}").split()
            user = lab.shell("t-40", 'echo "$(id -un):$(id -u)"').strip()
            self.assertNotEqual(user.split(":")[1], "0")
            self.assertEqual(owners, [user] * 4)
            self.assertEqual(
                lab.shell("t-40", "cat note.txt tree/sub/inner.txt"), "note\ninner\n"
            )

    @live("T-46", "L")
    def test_t46_a_stop_waits_for_the_job(self) -> None:
        """The job finishes; then the sandbox stops and the process is gone."""
        with Lab(self, "t-46") as lab:
            lab.create("t-46")
            job = lab.start_job("t-46", "sleep 90; echo job-done")
            # A session of the test keeps the sandbox up, so that only a stop by
            # cabin1 can end it: sbx would otherwise stop it by itself.
            lab.host.hold(contract.sandbox_name("t-46"), 600)
            left = "setsid sleep 500 >/dev/null 2>&1 & sleep 501"
            timed_out = lab.execute("t-46", "sh", "-c", left, limit=2, expect=7)
            self.assertIs(timed_out.data["cleanup_pending"], True)
            self.assertIn("sleep 500", lab.processes("t-46"), "no process was left")
            self.assertEqual(lab.record("t-46", job)["state"], "running")
            self.assertFalse(_nothing_pending(lab, "t-46"), "no stop is waiting")
            self.assertEqual(lab.ended("t-46", job, 200)["state"], "succeeded")
            self.assertIn("job-done", lab.job_output("t-46", job))
            # No command is run: the worker of the job carries out the stop.
            lab.until(lambda: _nothing_pending(lab, "t-46"), 120, "the pending stop")
            lab.stopped("t-46", 30)
            self.assertNotIn("sleep 500", lab.processes("t-46"))
            self.assertIs(lab.execute("t-46", "true").data["cleanup_pending"], False)

    @live("T-69", "L")
    def test_t69_the_caller_of_exec_is_killed(self) -> None:
        """``cleanup_pending`` shows, ``exec`` works, the job end clears it."""
        with Lab(self, "t-69") as lab:
            lab.create("t-69")
            job = lab.start_job("t-69", "sleep 120; echo job-done")
            # Held to the end, so that only a stop by cabin1 can stop the sandbox.
            lab.host.hold(contract.sandbox_name("t-69"), 600)
            script = (
                "setsid sleep 500 >/dev/null 2>&1 & echo up > t69-started; sleep 70"
            )
            argv = ("exec", "--project", "t-69", "--wait", "60", "--timeout", "80")
            caller = lab.env.start(*argv, "--", "sh", "-c", script)
            seen = ("cat", "t69-started")
            lab.until(
                lambda: lab.execute("t-69", *seen, expect=None).code == 0,
                60,
                "the command of the caller runs",
            )
            self.assertIsNone(caller.popen.poll(), "the caller ended by itself")
            caller.popen.kill()
            caller.popen.communicate(timeout=30)
            later = lab.execute("t-69", "true")
            self.assertIs(later.data["cleanup_pending"], True)
            self.assertIn("sleep 500", lab.processes("t-69"), "no process was left")
            self.assertFalse(_nothing_pending(lab, "t-69"), "no stop is waiting")
            self.assertEqual(lab.ended("t-69", job, 200)["state"], "succeeded")
            lab.until(lambda: _nothing_pending(lab, "t-69"), 120, "the pending stop")
            lab.stopped("t-69", 30)
            self.assertNotIn("sleep 500", lab.processes("t-69"))


class Jobs(unittest.TestCase):
    """``run``, ``job`` and their workers."""

    def _second_run_waits(self, lab: Lab, project: str, job: str) -> None:
        second = lab.cabin(
            *("run", "--project", project, "--wait", "5", "--", "true"), expect=5
        )
        active = second.data["active"]
        self.assertEqual(active["id"], job)
        self.assertTrue(active["deadline"])

    @live("T-27", "L")
    def test_t27_beside_a_job(self) -> None:
        """``exec`` runs; a second ``run`` (and ``backup``) get exit code 5.

        ``backup`` is tried only once it is built (Data phase).
        """
        with Lab(self, "t-27") as lab:
            lab.create("t-27")
            job = lab.start_job("t-27", "sleep 150")
            self.assertEqual(lab.shell("t-27", "echo beside"), "beside\n")
            self._second_run_waits(lab, "t-27", job)
            if _backup_is_built():
                backup = lab.cabin(
                    *("backup", "--project", "t-27", "--wait", "5", "--json"), expect=5
                )
                self.assertEqual(backup.data["active"]["id"], job)
            self.assertEqual(lab.record("t-27", job)["state"], "running")
            lab.cabin("stop", "--project", "t-27", "--json")

    @live("T-31", "L")
    def test_t31_a_long_job_finishes_alone(self) -> None:
        """Output and exit status are recorded with no other command run."""
        with Lab(self, "t-31") as lab:
            lab.create("t-31")
            job = lab.start_job("t-31", "echo start; sleep 75; echo end")
            record = lab.ended("t-31", job, 200)
            self.assertEqual(record["state"], "succeeded", record)
            self.assertEqual(record["exit_code"], 0)
            self.assertEqual(lab.job_output("t-31", job).split(), ["start", "end"])
            shown = lab.job("t-31", job)
            self.assertEqual(shown["stdout"].split(), ["start", "end"])
            self.assertNotIn("\u2713 sandbox", shown["stderr"])

    @live("T-32", "L")
    def test_t32_a_job_ends_at_its_deadline(self) -> None:
        """It times out and the sandbox is stopped, with no other command run."""
        with Lab(self, "t-32") as lab:
            name = contract.sandbox_name("t-32")
            lab.create("t-32")
            job = lab.start_job("t-32", "echo start; sleep 600", timeout_s=20)
            record = lab.ended("t-32", job, 150)
            self.assertEqual(record["state"], "timed_out", record)
            # The worker stops the sandbox before it records the end.
            self.assertEqual(lab.host.status(name), "stopped")
            self.assertEqual(lab.job("t-32", job)["state"], "timed_out")

    @live("T-44", "L")
    def test_t44_a_killed_worker(self) -> None:
        """The job is ``lost``, its output readable, the sandbox was stopped."""
        with Lab(self, "t-44") as lab:
            lab.create("t-44")
            job = lab.start_job("t-44", "echo before-kill; sleep 300")
            lab.until(
                lambda: "before-kill" in lab.job_output("t-44", job), 60, "output"
            )
            worker = lab.record("t-44", job)["worker_pid"]
            self.assertIn(str(worker), lab.env.pids.read_text("utf-8").split())
            os.kill(worker, signal.SIGKILL)
            processes = lab.execute(
                *("t-44", "sh", "-c"),
                'for f in /proc/[0-9]*/cmdline; do tr "\\0" " " < "$f"; echo; done',
            ).data
            self.assertTrue(
                any(job in text and "lost" in text for text in processes["warnings"]),
                processes["warnings"],
            )
            self.assertNotIn(
                "sleep 300", [line.strip() for line in processes["stdout"].split("\n")]
            )
            shown = lab.job("t-44", job)
            self.assertEqual(shown["state"], "lost")
            self.assertIn("before-kill", shown["stdout"])

    @live("T-47", "L")
    def test_t47_run_twice(self) -> None:
        """The second ``run`` returns 5 with the first job's ID; one job runs."""
        with Lab(self, "t-47") as lab:
            lab.create("t-47")
            job = lab.start_job("t-47", "sleep 150")
            self._second_run_waits(lab, "t-47", job)
            listed = lab.cabin("job", "--project", "t-47", "--list", "--json").data
            self.assertEqual(
                [(found["id"], found["state"]) for found in listed["jobs"]],
                [(job, "running")],
            )
            lab.cabin("stop", "--project", "t-47", "--json")

    @live("T-58", "L")
    def test_t58_a_running_job_is_left_alone(self) -> None:
        """``exec``, ``status`` and ``repair`` do not touch it or call it lost."""
        with Lab(self, "t-58") as lab:
            lab.create("t-58")
            job = lab.start_job("t-58", "echo start; sleep 90; echo done")
            worker = lab.record("t-58", job)["worker_pid"]
            for command in (
                ("exec", "--project", "t-58", "--", "true"),
                ("status", "--project", "t-58", "--json"),
                ("repair", "--project", "t-58", "--json"),
                ("status", "--json"),
            ):
                lab.cabin(*command)
                record = lab.record("t-58", job)
                self.assertEqual(record["state"], "running", command)
                self.assertEqual(record["worker_pid"], worker, command)
                self.assertEqual(lab.job("t-58", job)["state"], "running", command)
            record = lab.ended("t-58", job, 200)
            self.assertEqual(record["state"], "succeeded", record)
            self.assertEqual(lab.job_output("t-58", job).split(), ["start", "done"])

    @live("T-59", "L")
    def test_t59_a_job_times_out_beside_an_exec(self) -> None:
        """The sandbox is stopped at once and ``exec`` returns 11."""
        with Lab(self, "t-59") as lab:
            name = contract.sandbox_name("t-59")
            lab.create("t-59")
            job = lab.start_job("t-59", "sleep 600", timeout_s=45)
            argv = ("exec", "--project", "t-59", "--wait", "20", "--timeout", "80")
            beside = lab.env.start(
                *argv, "--", "sh", "-c", "echo up > t59-started; sleep 70"
            )
            result = lab.check(beside.finish(timeout=200), 11)
            self.assertNotEqual(result.data["changed"], "no")
            self.assertEqual(lab.host.status(name), "stopped")
            self.assertEqual(lab.ended("t-59", job, 60)["state"], "timed_out")
            # The command had started when the sandbox was stopped.
            self.assertEqual(lab.shell("t-59", "cat t59-started"), "up\n")


class Drift(unittest.TestCase):
    """A sandbox that was changed from outside cabin1."""

    @live("T-61", "L")
    def test_t61_a_published_port(self) -> None:
        """Stopped within about a minute; commands exit 8."""
        with Lab(self, "t-61") as lab:
            name = contract.sandbox_name("t-61")
            lab.create("t-61")
            job = lab.start_job("t-61", "sleep 400")
            spec = f"{_free_port()}:8000"
            done = lab.host.sbx("ports", name, "--publish", spec, check=False)
            if done.returncode:
                done = lab.host.sbx("port", name, "--publish", spec, check=False)
            self.assertTrue(
                lab.host.inspect(name).get("ports")
                or lab.host.sandboxes()[name].get("ports"),
                f"sbx lists no published port, so T-61 was not tried: {done.stderr}",
            )
            lab.stopped("t-61", 100)
            record = lab.ended("t-61", job, 30)
            self.assertEqual(record["state"], "failed", record)
            self.assertIn("exposed", record["message"])
            blocked = lab.execute("t-61", "true", expect=8)
            self.assertIn(
                "published-port", [f["check"] for f in blocked.data["findings"]]
            )
            lab.cabin(*("run", "--project", "t-61", "--", "true"), expect=8)

    @live("T-68", "L")
    def test_t68_the_deny_rule_is_removed_during_a_job(self) -> None:
        """The sandbox is stopped within about a minute."""
        with Lab(self, "t-68") as lab:
            name = contract.sandbox_name("t-68")
            lab.create("t-68")
            job = lab.start_job("t-68", "sleep 400")
            deny = ("deny", "network", "**")
            self.assertIn(deny, lab.host.own_rules(name))
            lab.host.sbx(
                *("policy", "rm", "network", "--sandbox", name),
                *("--resource", "**", "--force"),
            )
            self.assertNotIn(deny, lab.host.own_rules(name), "the rule is still there")
            lab.stopped("t-68", 100)
            record = lab.ended("t-68", job, 30)
            self.assertEqual(record["state"], "failed", record)
            self.assertIn("exposed", record["message"])
            # The next command that uses the sandbox puts the rule back.
            lab.execute("t-68", "true")
            self.assertIn(deny, lab.host.own_rules(name))


class Recovery(unittest.TestCase):
    """Interrupted and unknown sandboxes."""

    @live("T-43", "L")
    def test_t43_create_stopped_at_every_step(self) -> None:
        """The repeat ends as an uninterrupted ``create`` does.

        The step ``record-id`` is the exception that T-63 covers.
        """
        with Lab(self, "t-43", minutes=12) as lab:
            argv = _create_argv("t-43")
            lab.create("t-43")
            expected = _end_state(lab, "t-43")
            self.assertEqual(expected["operations"], [])
            for steps in (("record",), ("create",), ("verify",), ("verify", "recover")):
                with self.subTest(killed_at=steps):
                    lab.host.remove_owned()
                    lab.new_env()
                    for step in steps:
                        _killed(lab, step, *argv)
                    lab.env.settle()
                    lab.create("t-43")
                    self.assertEqual(_end_state(lab, "t-43"), expected)

    @live("T-63", "L")
    def test_t63_unknown_sandboxes_are_left(self) -> None:
        """Both are reported to the owner; neither is adopted or removed."""
        with Lab(self, "t-63", "t-63b") as lab:
            ours, by_hand = (contract.sandbox_name(p) for p in ("t-63", "t-63b"))
            _killed(lab, "record-id", *_create_argv("t-63"))
            lab.host.create(by_hand)
            before = {n: lab.host.sandboxes()[n]["id"] for n in (ours, by_hand)}
            for project, code in (("t-63", 8), ("t-63b", 5)):
                refused = lab.create(project, expect=code)
                self.assertEqual(refused["next"], "ask_owner")
                repair = lab.cabin("repair", "--project", project, "--json", expect=8)
                self.assertEqual(repair.data["next"], "ask_owner")
                name = contract.sandbox_name(project)
                self.assertIn(name, " ".join(repair.data["left_to_owner"]))
            status = lab.cabin("status", "--json").data
            unrecorded = [found["name"] for found in status["unrecorded_sandboxes"]]
            self.assertIn(by_hand, unrecorded)
            report = next(p for p in status["projects"] if p["project"] == "t-63")
            self.assertIn("sandbox-id", [f["check"] for f in report["drift"]])
            after = lab.host.sandboxes()
            self.assertEqual({n: after[n]["id"] for n in before}, before)
            record = lab.paths.project_record("t-63").read_text("utf-8")
            self.assertIsNone(json.loads(record)["sandbox_id"])
            self.assertFalse(lab.paths.project_record("t-63b").exists())

    @live("T-72", "L")
    def test_t72_a_larger_disk(self) -> None:
        """A raised disk limit gives the sandbox the larger disk."""
        shipped = _shipped("disk_gib")
        wanted = shipped + 10
        with Lab(self, "t-72") as lab:
            lab.create("t-72")
            size = _disk_bytes(lab, "t-72")
            self.assertTrue(
                0.8 * shipped * _GIB <= size <= 1.05 * shipped * _GIB,
                f"the default limit of {shipped} GiB gave a disk of {size} bytes",
            )
            lab.host.remove_owned()
            lab.new_env()
            config = {"format": contract.FORMAT, "limits": {"disk_gib": wanted}}
            lab.paths.config.write_text(json.dumps(config), "utf-8")
            limit = int(
                lab.python(
                    "from cabin1 import state; print(state.load_limits().disk_gib)"
                )
            )
            if limit <= shipped:
                self.skipTest(
                    f"T-72 cannot be tried: a disk_gib of {wanted} in the owner "
                    f"configuration has no effect (the limit stays {limit}), because "
                    "configuration can only tighten limits"
                )
            lab.create("t-72")
            self.assertGreaterEqual(_disk_bytes(lab, "t-72"), 0.8 * wanted * _GIB)


class Workloads(unittest.TestCase):
    """What cabin1 must not change."""

    @live("T-28", "L")
    def test_t28_status_changes_nothing(self) -> None:
        """``status`` reports stopped and running sandboxes and leaves them so."""
        with Lab(self, "t-28") as lab:
            name = contract.sandbox_name("t-28")
            lab.create("t-28")
            for wanted in ("stopped", "running"):
                session = None
                if wanted == "running":
                    session = lab.host.hold(name, 300)
                entry = lab.host.sandboxes()[name]
                rules = lab.host.own_rules(name)
                before = Snapshot.take(lab.host)
                for argv in (("--json",), ("--project", "t-28", "--json")):
                    data = lab.cabin("status", *argv).data
                    self.assertEqual(data["live"], "ok")
                    shown = next(p for p in data["projects"] if p["project"] == "t-28")
                    self.assertEqual(shown["sandbox"]["state"], wanted)
                now = lab.host.sandboxes()[name]
                fields = ["id", "status"]
                if wanted == "stopped":
                    fields.append("last_used_at")  # a session may move it
                for field in fields:
                    self.assertEqual(now.get(field), entry.get(field), field)
                self.assertEqual(lab.host.own_rules(name), rules)
                before.assert_same(Snapshot.take(lab.host), ignore=PREFIX)
                if session:
                    self.assertIsNone(session.poll(), "the session was ended")

    @live("T-29", "L")
    def test_t29_other_workloads_are_unaffected(self) -> None:
        """A busy sandbox that cabin1 does not know, and the rest of the host."""
        with Lab(self, "t-29", "t-29b") as lab:
            other = contract.sandbox_name("t-29b")
            lab.host.create(other)
            session = lab.host.hold(other, 600)
            ident = lab.host.sandboxes()[other]["id"]
            rules = lab.host.own_rules(other)
            settings = [
                lab.host.forwarding(),
                lab.host.sbx("secret", "ls").stdout,
                lab.host.sbx("mcp", "ls").stdout,
            ]
            before = Snapshot.take(lab.host)
            lab.create("t-29")
            lab.execute("t-29", "true")
            lab.execute("t-29", "sleep", "30", limit=2, expect=7)
            lab.start_job("t-29", "sleep 200")
            lab.cabin("stop", "--project", "t-29", "--json")
            lab.cabin("repair", "--project", "t-29", "--json")
            lab.cabin("status", "--json")
            before.assert_same(Snapshot.take(lab.host), ignore=PREFIX)
            self.assertEqual(
                [
                    lab.host.forwarding(),
                    lab.host.sbx("secret", "ls").stdout,
                    lab.host.sbx("mcp", "ls").stdout,
                ],
                settings,
            )
            self.assertIsNone(session.poll(), "the session of the other one ended")
            now = lab.host.sandboxes()[other]
            self.assertEqual((now["id"], now["status"]), (ident, "running"))
            self.assertEqual(lab.host.own_rules(other), rules)


if __name__ == "__main__":
    kit.live.say("run these with: python3 tests/run.py --live T-nn")
