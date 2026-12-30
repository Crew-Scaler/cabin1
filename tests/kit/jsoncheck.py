"""Exactly one JSON object, all error fields, documented codes, a real next."""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Protocol

from cabin1 import contract

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


# pylint: disable-next=too-few-public-methods
class Runner(Protocol):
    """What ``follow_next`` needs of ``kit.env.Env``."""

    registry: contract.Registry | None

    def run(self, *argv: str) -> Any:
        """Run one command."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _fail(message: str, output: str) -> AssertionError:
    return AssertionError(f"{message}: {output[:600]!r}")


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return _strings(list(value)) + _strings(list(value.values()))
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def check_next(value: Any, registry: contract.Registry) -> None:
    """``ask_owner``, or a command line of a command that exists."""
    if value == contract.ASK_OWNER:
        return
    words = shlex.split(value) if isinstance(value, str) else []
    if words[:1] != ["cabin1"] or len(words) < 2:
        raise AssertionError(f"next is not a command: {value!r}")
    names = {name for name, _ in registry.commands}
    if words[1] in names or " ".join(words[1:3]) in names:
        try:
            contract.parse(words[1:], registry)
        except contract.CabinError as error:
            raise AssertionError(f"next does not parse: {value!r}") from error
        return
    # A command of a later unit.
    known = {name for name, _ in contract.DESIGN_COMMANDS}
    if words[1] not in known and " ".join(words[1:3]) not in known:
        raise AssertionError(f"next is not a real command: {value!r}")


def check(
    stdout: str, exit_code: int, registry: contract.Registry | None = None
) -> dict[str, Any]:
    """Check the output of one command and return the object."""
    if not stdout.startswith("{"):
        raise _fail("stdout is not one JSON object", stdout)

    def reject(text: str) -> None:
        raise ValueError(text)

    try:
        data, end = json.JSONDecoder(parse_constant=reject).raw_decode(stdout)
    except ValueError as error:
        raise _fail("stdout is not valid JSON", stdout) from error
    if stdout[end:].strip():
        raise _fail("stdout has more than one JSON object", stdout)

    def need(name: str, good: Any) -> None:
        if name not in data or not good(data[name]):
            raise _fail(f"field {name} is missing or wrong", stdout)

    codes = {int(code) for code in contract.Exit}
    need("exit_code", lambda v: _is_int(v) and v == exit_code and v in codes)
    need("ok", lambda v: v is (exit_code == 0))
    need("command", lambda v: v is None or isinstance(v, str))
    need("changed", lambda v: v in ("yes", "no", "unknown"))
    need(
        "warnings",
        lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
    )
    if exit_code != 0:
        need("message", lambda v: isinstance(v, str) and bool(v.strip()))
        need("retryable", lambda v: isinstance(v, bool))
        need("retry_after_s", lambda v: v is None or (_is_int(v) and v >= 0))
        need("next", lambda v: isinstance(v, str))
        check_next(data["next"], registry or contract.discover())
    if exit_code == contract.Exit.CONFLICT:
        need(
            "active",
            lambda v: v is None or set(v) >= {"id", "command", "deadline"},
        )
    if any(_CONTROL.search(text) for text in _strings(data)):
        raise _fail("a string has control characters", stdout)
    return dict(data)


def follow_next(env: Runner, result: Any, limit: int = 8) -> None:
    """Follow ``next``: it ends at success or the owner, never in a circle."""
    seen: set[tuple[Any, ...]] = set()
    registry = env.registry or contract.discover()
    for _ in range(limit):
        data = check(result.stdout, result.code, registry)
        if data["ok"] or data["next"] == contract.ASK_OWNER:
            return
        key = (data["command"], data["exit_code"], data["message"])
        if key in seen:
            break
        seen.add(key)
        result = env.run(*shlex.split(data["next"])[1:])
    raise AssertionError(f"next leads in a circle: {result.stdout[:600]}")
