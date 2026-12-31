"""``setup branch-protection`` (unit P5, design 13).

    cabin1 setup branch-protection --repo NAME --json

Branch protection is optional: nothing requires it. The command adds one ruleset
``cabin1`` for the default branch of an approved repository and changes no other
ruleset or branch protection, also not one that is named ``cabin1`` already.

It needs a fine-grained token of the owner with Administration write on that
repository. The token is typed hidden, kept in memory for this run and put only
into the requests to GitHub: never into an argument, a variable of the
environment, a file, a log or a message. Without a token the steps to do it by
hand are printed, and ending the input skips it.
"""

from __future__ import annotations

import getpass
import re
import sys
import warnings
from typing import Any

from cabin1 import contract, github, presence, repos, state

NAME = "cabin1"
TOKENS = "https://github.com/settings/personal-access-tokens"
# The built-in role of repository administrators.
_ADMIN_ROLE = 5
RULESET: dict[str, Any] = {
    "name": NAME,
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "bypass_actors": [
        {
            "actor_id": _ADMIN_ROLE,
            "actor_type": "RepositoryRole",
            "bypass_mode": "pull_request",
        }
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
# The same, as the owner reads it.
RULES = (
    "a change needs a pull request with one approving review",
    "new commits dismiss earlier approvals",
    "no force push and no deletion of the branch",
    "repository administrators may bypass it, through a pull request only",
)
_TOKEN = r"[!-~]{1,255}"  # nosec B105  # the form of a token


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def read_token(prompt: str) -> str | None:
    """Read a token that is not shown; None if the owner ends the input."""
    try:
        with warnings.catch_warnings():
            # Without this getpass would go on and show what is typed.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    except getpass.GetPassWarning as error:
        raise contract.CabinError(
            contract.Exit.APPROVAL,
            "The token cannot be typed hidden here; nothing was read.",
            next=contract.ASK_OWNER,
        ) from error
    except (EOFError, KeyboardInterrupt):
        return None


def _explained(repository: str) -> str:
    rules = "".join(f"\n  - {rule}" for rule in RULES)
    return (
        f"cabin1: branch protection is optional. It adds a ruleset {NAME} for the "
        f"default branch of {repository}:{rules}\n"
        "No other ruleset or branch protection is changed.\n"
        "It needs a fine-grained token with Administration (read and write) on "
        f"{repository} only: {TOKENS}/new\n"
        "cabin1 holds it for this run only and never stores it; delete it on "
        "GitHub afterwards."
    )


def _by_hand(repository: str) -> list[str]:
    return [
        f"1. Open https://github.com/{repository}/settings/rules and add a new "
        "branch ruleset.",
        f"2. Name it {NAME}, set it to Active and target the default branch.",
        "3. Turn on: restrict deletions, block force pushes, and require a pull "
        "request before merging, with 1 approval and stale approvals dismissed.",
        "4. In the bypass list add the role Repository admin, for pull requests "
        "only.",
        "A private repository needs a paid GitHub plan for rulesets.",
    ]


def _unavailable(ctx: contract.Context, repository: str) -> str:
    ctx.warn(
        f"GitHub offers no rulesets for {repository} on the plan of its account "
        "(a private repository on a free plan); it stays unprotected."
    )
    return "unavailable"


def _audit(code: contract.Exit, changed: contract.Changed, repository: str) -> None:
    detail = {"repository": repository, "ruleset": NAME}
    state.audit("setup branch-protection", None, code, changed, detail)


def _add(ctx: contract.Context, hub: github.Repository, repository: str) -> str:
    """Add the ruleset unless one of that name is there; say what happened."""
    found = hub.rulesets()
    if found is None:
        return _unavailable(ctx, repository)
    own = [one for one in found if one.get("name") == NAME]
    if own:
        ctx.warn(
            f"A ruleset {NAME} is there already (enforcement: "
            f"{own[0].get('enforcement')}); it is left as it is. Check it on GitHub."
        )
        return "exists"
    ctx.changing()
    try:
        added = hub.create_ruleset(RULESET)
    except contract.CabinError as error:
        # Also a request without an answer may have added it.
        _audit(error.code, contract.Changed.UNKNOWN, repository)
        raise
    if not added:
        return _unavailable(ctx, repository)
    ctx.did_change()
    _audit(contract.Exit.OK, contract.Changed.YES, repository)
    return "added"


def protect(ctx: contract.Context, name: str) -> dict[str, Any]:
    """Offer the ruleset for an approved repository; the owner has been shown.

    ``status`` is ``added``, ``exists``, ``manual``, ``skipped`` or
    ``unavailable``; none of them is an error.
    """
    owner, repository = github.repository(repos.lookup(name, ctx.warnings).url)
    full = f"{owner}/{repository}"
    result: dict[str, Any] = {"repo": name, "repository": full, "rules": list(RULES)}
    _say(_explained(full))
    typed = read_token(
        "cabin1: paste the token (hidden; Return alone prints the steps, Ctrl-D "
        "skips): "
    )
    if typed is None:
        return {**result, "status": "skipped"}
    token = typed.strip()
    if not token:
        steps = _by_hand(full)
        _say("\n".join(steps))
        return {**result, "status": "manual", "steps": steps}
    if not re.fullmatch(_TOKEN, token):
        raise contract.CabinError(
            contract.Exit.INVALID,
            "That is not a token; it was not sent.",
            next=contract.ASK_OWNER,
        )
    ctx.warn(f"Delete the token on GitHub now: {TOKENS}")
    try:
        status = _add(ctx, github.Repository(owner, repository, token), full)
    except contract.CabinError as error:
        # An answer of GitHub could repeat what it was sent.
        error.message = error.message.replace(token, "[token]")
        raise
    return {**result, "status": status}


def _protect(ctx: contract.Context) -> dict[str, Any]:
    name: str = ctx.args["repo"]
    presence.require(f"protect the default branch of repository {name}")
    ctx.step("ruleset")
    return protect(ctx, name)


COMMANDS = (
    contract.Command(
        name="setup branch-protection",
        handler=_protect,
        lock=contract.Lock.NONE,
        steps=("ruleset",),
        options=(contract.Option("--repo", contract.Kind.ID, required=True),),
        example=("--repo", "demo"),
        owner_only=True,
        needs_sbx=False,
    ),
)
