"""Tests of ``cabin1 setup branch-protection`` (unit P5, design 13, T-93, T-94).

GitHub is a stand-in; the token is made up at run time.
"""

# The rules of the design are written out here again, on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

import contextlib
import getpass
import io
import os
import unittest
import warnings
from typing import Any
from unittest import mock

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path
from kit import jsoncheck
from test_githubapp import FakeGitHub, HostCase, refused_to_an_agent

from cabin1 import contract, presence, protection, state

OWNER = "example-owner"
# Put together at run time, so that no file holds what looks like a token.
TOKEN = "_".join(("github", "pat", "Z" * 22))
ROOT = f"/repos/{OWNER}/demo"
# The rules of design section 13.
PAYLOAD = {
    "name": "cabin1",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    # The role of repository administrators, through a pull request only.
    "bypass_actors": [
        {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}
    ],
    "rules": [
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 1,
                "dismiss_stale_reviews_on_push": True,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            },
        },
        {"type": "non_fast_forward"},
        {"type": "deletion"},
    ],
}


class Case(HostCase):
    """An approved repository and an owner."""

    def setUp(self) -> None:
        super().setUp()
        self.prompts: list[str] = []
        self.typed: str | None = TOKEN
        self.patch(protection, "read_token", self.read_token)
        entries = {
            "demo": {"url": f"https://github.com/{OWNER}/demo", "branch": None},
            "local": {"url": "/somewhere/else", "branch": None},
        }
        state.write_record(contract.paths().repos, {"format": 1, "repos": entries})

    def read_token(self, prompt: str) -> str | None:
        """Give what the owner types."""
        self.prompts.append(prompt)
        return self.typed

    def run_setup(self, repo: str = "demo", code: int = 0) -> dict[str, Any]:
        """Run the command in this process."""
        out = io.StringIO()
        registry = contract.Registry.of(protection.COMMANDS)
        argv = ["setup", "branch-protection", "--repo", repo]
        with contextlib.redirect_stderr(self.shown):
            found = contract.main(argv, registry=registry, out=out)
        data = jsoncheck.check(out.getvalue(), found)
        self.assertEqual(found, code, data)
        self.said = out.getvalue()
        return data

    def assert_token_nowhere(self) -> None:
        """The token is not stored and not shown."""
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN.encode(), path.read_bytes(), path.name)
        self.assertNotIn(TOKEN, self.said)
        self.assertNotIn(TOKEN, self.shown.getvalue())
        self.assertNotIn(TOKEN, " ".join(os.environ.values()))
        self.assertNotIn(TOKEN, " ".join(self.confirmed + self.prompts))


class WithAToken(Case):
    """T-94: the rules of section 13."""

    def test_the_ruleset_is_added(self) -> None:
        """One ruleset, and only it is written."""
        other = {"id": 3, "name": "theirs", "enforcement": "active"}
        self.hub.rulesets = [other]
        data = self.run_setup()
        self.assertEqual((data["status"], data["changed"]), ("added", "yes"))
        self.assertEqual(self.hub.made("POST"), [(f"{ROOT}/rulesets", PAYLOAD)])
        self.assertEqual({m for m, *_ in self.hub.calls}, {"GET", "POST"})
        self.assertEqual({token for _, _, token, _ in self.hub.calls}, {TOKEN})
        self.assertTrue(all(path.startswith(ROOT) for _, path, *_ in self.hub.calls))
        self.assertIn("delete the token", " ".join(data["warnings"]).lower())
        self.assert_token_nowhere()

    def test_the_rules_are_shown_first(self) -> None:
        """Before the owner is asked for the token."""
        seen: list[str] = []

        def read(_prompt: str) -> str:
            seen.append(self.shown.getvalue())
            return TOKEN

        self.patch(protection, "read_token", read)
        self.run_setup()
        for text in ("pull request", "approving review", "force push", "deletion"):
            self.assertIn(text, seen[0])
        self.assertIn("Administration", seen[0])
        self.assertIn(f"{OWNER}/demo", seen[0])

    def test_a_ruleset_cabin1_is_there(self) -> None:
        """It is not changed."""
        self.hub.rulesets = [{"id": 3, "name": "cabin1", "enforcement": "disabled"}]
        data = self.run_setup()
        self.assertEqual((data["status"], data["changed"]), ("exists", "no"))
        self.assertEqual(self.hub.made("POST"), [])
        self.assertIn("disabled", " ".join(data["warnings"]))

    def test_no_rulesets_on_this_plan(self) -> None:
        """A private repository on a free plan: said, and no error."""
        refusal = FakeGitHub.reply(
            403,
            {
                "message": "Upgrade to GitHub Pro or make this repository public "
                "to enable this feature."
            },
        )
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                self.hub.answers = {f"{method} {ROOT}/rulesets": refusal}
                data = self.run_setup()
                self.assertEqual(data["status"], "unavailable")
                self.assertIn("plan", " ".join(data["warnings"]))
                self.assert_token_nowhere()

    def test_a_token_without_the_permission(self) -> None:
        """Refused by GitHub: exit code 8, and the token is not repeated."""
        self.hub.answers = {
            f"GET {ROOT}/rulesets": FakeGitHub.reply(
                403, {"message": f"Resource not accessible to {TOKEN}"}
            )
        }
        data = self.run_setup(code=8)
        self.assertEqual(data["next"], "ask_owner")
        self.assertIn("delete the token", " ".join(data["warnings"]).lower())
        self.assert_token_nowhere()

    def test_an_answer_that_holds_the_token(self) -> None:
        """Also a form that the secret scan does not know is not passed on."""
        self.typed = "-".join(("odd", "form", "of", "a", "token"))
        self.hub.answers = {
            f"POST {ROOT}/rulesets": FakeGitHub.reply(
                422, {"message": f"Invalid for {self.typed}"}
            )
        }
        data = self.run_setup(code=8)
        self.assertNotIn(self.typed, self.said)
        self.assertEqual(data["changed"], "unknown")

    def test_what_is_no_token(self) -> None:
        """It is not sent and not repeated."""
        self.typed = "two words\n" + TOKEN
        data = self.run_setup(code=2)
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(data["changed"], "no")
        self.assert_token_nowhere()


class WithoutAToken(Case):
    """T-94: by hand, or not at all."""

    def test_the_steps_to_do_it_by_hand(self) -> None:
        """Nothing is sent; the steps are printed."""
        self.typed = "  "
        data = self.run_setup()
        self.assertEqual((data["status"], data["changed"]), ("manual", "no"))
        self.assertEqual(self.hub.calls, [])
        steps = "\n".join(data["steps"])
        for text in ("ruleset", "cabin1", "pull request", f"{OWNER}/demo"):
            self.assertIn(text, steps)
        self.assertIn(data["steps"][0], self.shown.getvalue())

    def test_skipped(self) -> None:
        """Ending the input skips the step, without an error."""
        self.typed = None
        data = self.run_setup()
        self.assertEqual((data["status"], data["changed"]), ("skipped", "no"))
        self.assertEqual(self.hub.calls, [])


class Refused(Case):
    """Owner only, and only for a repository that is approved."""

    def test_the_owner_is_asked_first(self) -> None:
        """T-93: exit code 9, nothing sent and nothing asked."""

        def no(_action: str) -> None:
            raise contract.CabinError(
                contract.Exit.APPROVAL, "Not the owner.", next="ask_owner"
            )

        self.patch(presence, "require", no)
        for repo in ("demo", "unknown"):
            data = self.run_setup(repo, code=9)
            self.assertEqual(data["changed"], "no")
        self.assertEqual((self.prompts, self.hub.calls), ([], []))

    def test_the_prompt_names_the_repository(self) -> None:
        """The owner sees what is confirmed."""
        self.run_setup()
        self.assertIn("demo", self.confirmed[0])

    def test_an_unknown_repository(self) -> None:
        """Exit code 4."""
        self.run_setup("unknown", code=4)
        self.assertEqual(self.prompts, [])

    def test_a_repository_that_is_not_on_github(self) -> None:
        """Exit code 3."""
        self.run_setup("local", code=3)
        self.assertEqual(self.prompts, [])


class Hidden(unittest.TestCase):
    """The token is typed hidden."""

    def test_getpass_reads_it(self) -> None:
        """Not input, which would show it."""
        with mock.patch.object(getpass, "getpass", return_value=TOKEN) as hidden:
            self.assertEqual(protection.read_token("token: "), TOKEN)
        hidden.assert_called_once_with("token: ")

    def test_it_is_never_read_shown(self) -> None:
        """If the input cannot be hidden, nothing is read."""

        def shown(_prompt: str) -> str:
            warnings.warn("Can not control echo", getpass.GetPassWarning)
            return "read all the same"

        with mock.patch.object(getpass, "getpass", shown):
            with self.assertRaises(contract.CabinError) as caught:
                protection.read_token("token: ")
        self.assertEqual(caught.exception.code, contract.Exit.APPROVAL)

    def test_the_end_of_input(self) -> None:
        """Ctrl-D or Ctrl-C means: skip it."""
        for stop in (EOFError, KeyboardInterrupt):
            with self.subTest(stop=stop.__name__):
                with mock.patch.object(getpass, "getpass", side_effect=stop):
                    self.assertIsNone(protection.read_token("token: "))


class AsProcess(unittest.TestCase):
    """The command as an agent would run it."""

    def test_an_agent_gets_9(self) -> None:
        """T-93: without a terminal nothing is changed."""
        refused_to_an_agent(self, "setup", "branch-protection", "--repo", "demo")


if __name__ == "__main__":
    unittest.main()
