"""Secret scan for dependency files and publish candidates (unit D1).

Design 8 and 12 point 7. ``install`` passes the dependency files to
``require_clean``, which raises exit code 8. ``submit`` counts what ``scan``
finds in the base commit, and hands ``refuse`` what ``new_hits`` finds in the
changed files and what ``scan`` finds in the commit and pull request text.
No result, message or error holds a value or a part of a line.

It looks for known formats only, not for random looking text, because lockfiles
are full of hashes: the prefixes of common tokens, private keys, a password or
token before the ``@`` of a URL, and the credential settings of npm. A value
that is encoded or split up is not found. ``${NAME}`` stands for a value that
is not in the file, and passes.
"""

from __future__ import annotations

import bisect
import codecs
import re
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass

from cabin1 import contract

# A token does not start in the middle of a word or of a base64 text.
_START = r"(?<![A-Za-z0-9])"
_KEY_HEADER = r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
_FORMATS = tuple(
    (what, re.compile(_START + pattern))
    for what, pattern in (
        ("GitHub token", r"gh[pousr]_[A-Za-z0-9]{36}"),
        ("GitHub token", r"github_pat_[A-Za-z0-9_]{22}"),
        ("npm token", r"npm_[A-Za-z0-9]{36}"),
        ("PyPI token", r"pypi-AgE[A-Za-z0-9_-]{50}"),
        ("AWS access key", r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
        ("Slack token", r"xox[abposr]-[A-Za-z0-9-]{10}"),
        ("Google API key", r"AIza[0-9A-Za-z_-]{35}"),
        ("Anthropic key", r"sk-ant-[A-Za-z0-9_-]{20}"),
        (
            "OpenAI key",
            r"sk-(?:(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20}|[A-Za-z0-9]{32})",
        ),
        ("Hugging Face token", r"hf_[A-Za-z0-9]{30}"),
        ("GitLab token", r"glpat-[A-Za-z0-9_-]{20}"),
        ("Stripe key", r"[sr]k_live_[A-Za-z0-9]{16}"),
        ("Docker token", r"dckr_pat_[A-Za-z0-9_-]{20}"),
        # The first part may not follow "_" or "-" either: a long run of them
        # would be read again from every such place.
        (
            "JSON web token",
            r"(?<![_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}"
            r"\.[A-Za-z0-9_-]{10}",
        ),
        ("private key", _KEY_HEADER),
    )
)

# The part of a URL before its "@". A password may hold "'", a user name not, so
# that code such as split('://') and split('@') is not taken for a URL.
_USERINFO = re.compile(
    r"://(?P<user>[^/?#\s\"'<>`:]*)(?::(?P<password>[^/?#\s\"<>`]*))?@"
)
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*\Z")
_SCHEME_MOST = 32
_PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\??\}")
# User names that are no secret by themselves.
_USERS = frozenset({"", "git", "__token__"})

_KEYS = r"(?:_authToken|_auth|_password)[\"']?[ \t]*[=:][ \t]*"
_VALUE = r"(?:\"(?P<double>[^\"\n]*)\"|'(?P<single>[^'\n]*)'|(?P<bare>\S*))"
# A key behind "//registry/:" means the same in every file. A key alone is also
# an ordinary name in source code, so it counts only in the files of npm.
_REGISTRY_SETTING = re.compile(":" + _KEYS + _VALUE)
_PLAIN_SETTING = re.compile(r"(?<![A-Za-z0-9_])" + _KEYS + _VALUE)
_NPM_FILES = frozenset({".npmrc", "npmrc", "package.json"})

_KEY_BEGIN = re.compile(_KEY_HEADER)
_KEY_END = "-----END "
# What may stand between the first and the last line of a key: base64, a
# "Name: value" header, nothing, or a line with a long run of base64 in it.
_KEY_BODY = re.compile(r"\A(?:[A-Za-z0-9+/=]*\Z|[A-Za-z][A-Za-z-]*: )")
_KEY_RUN = re.compile(r"[A-Za-z0-9+/]{40}")

_URL = "password or token in a URL"
_SETTING = "npm credential setting"
_HIDDEN = "***"
_SHOWN = 5
_LISTED = 100
_NAME_SHOWN = 100


@dataclass(frozen=True)
class Hit:
    """Where a credential is. ``line`` is 0 for one in the name of the file."""

    file: str
    line: int
    what: str


def _secret_userinfo(found: re.Match[str], scheme: str) -> bool:
    user, password = found["user"], found["password"]
    if password:
        return _PLACEHOLDER.fullmatch(password) is None
    if user in _USERS or _PLACEHOLDER.fullmatch(user):
        return False
    # A name alone is a token for the web, and a user for SSH and databases.
    return scheme.lower().endswith(("http", "https"))


def _urls(text: str) -> Iterator[re.Match[str]]:
    for found in _USERINFO.finditer(text):
        end = found.start()
        first = max(0, end - _SCHEME_MOST)
        scheme = _SCHEME.search(text[first:end])
        if _secret_userinfo(found, scheme.group() if scheme else ""):
            yield found


def _settings(text: str, npm: bool) -> Iterator[re.Match[str]]:
    for found in (_PLAIN_SETTING if npm else _REGISTRY_SETTING).finditer(text):
        value = found["double"] or found["single"] or found["bare"]
        if value and not _PLACEHOLDER.fullmatch(value):
            yield found


def _places(name: str, text: str) -> Iterator[tuple[int, str]]:
    """Yield the position and kind of every credential in a text."""
    for what, pattern in _FORMATS:
        for found in pattern.finditer(text):
            yield found.start(), what
    for found in _urls(text):
        yield found.start(), _URL
    npm = name.rsplit("/", 1)[-1].lower() in _NPM_FILES
    for found in _settings(text, npm):
        yield found.start(), _SETTING


def _without_values(name: str) -> tuple[str, str | None]:
    """Return a file name that can be shown, and what was hidden in it."""
    what = None
    for kind, pattern in _FORMATS:
        name, count = pattern.subn(_HIDDEN, name)
        what = kind if count else what
    for found in reversed(list(_urls(name))):
        start, end = found.span()
        name = name[:start] + "://" + _HIDDEN + "@" + name[end:]
        what = _URL
    return name, what


def _wide(content: bytes | str) -> bool:
    boms = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
    return isinstance(content, bytes) and content.startswith(boms)


def _text(content: bytes | str) -> str:
    if isinstance(content, bytes):
        content = content.decode("utf-16" if _wide(content) else "utf-8", "replace")
    return content.replace("\\/", "/")  # as JSON may write a URL


def scan(name: str, content: bytes | str) -> list[Hit]:
    """Return the places of credentials in one file or text, one for each line."""
    text = _text(content)
    shown, in_name = _without_values(name)
    ends = [found.start() for found in re.finditer("\n", text)]
    lines: dict[int, str] = {} if in_name is None else {0: in_name}
    for position, what in _places(name, text):
        lines.setdefault(bisect.bisect_left(ends, position) + 1, what)
    return [Hit(shown, line, what) for line, what in sorted(lines.items())]


def _block_end(lines: list[str], begin: int) -> int:
    """Return the last line of the private key that starts on line ``begin``."""
    if _KEY_END in lines[begin - 1]:
        return begin
    for number in range(begin + 1, len(lines) + 1):
        line = lines[number - 1].strip()
        if _KEY_END in line:
            return number
        # The next header ends a block, so that no line is read twice.
        if _KEY_BEGIN.search(line):
            return number - 1
        if not _KEY_BODY.match(line) and not _KEY_RUN.search(line):
            return number - 1
    return len(lines)


def new_hits(
    name: str, content: bytes, new_lines: Collection[int], *, new_name: bool
) -> list[Hit]:
    """Return the places that a change adds or touches (design 12 point 7).

    ``new_lines`` are the numbers of the added and changed lines, and
    ``new_name`` says that the file is new. A private key counts if any line of
    its block does. In UTF-16 every line counts once one does, because the
    numbers of Git are of bytes and need not be those of the text.
    """
    lines = _text(content).split("\n")
    wanted = set(new_lines)
    if wanted and _wide(content):
        wanted = set(range(1, len(lines) + 1))
    found = []
    for hit in scan(name, content):
        if not hit.line:
            counts = new_name
        elif _KEY_BEGIN.search(lines[hit.line - 1]):
            block = range(hit.line, _block_end(lines, hit.line) + 1)
            counts = not wanted.isdisjoint(block)
        else:
            counts = hit.line in wanted
        if counts:
            found.append(hit)
    return found


def _described(hit: Hit) -> str:
    name = " ".join(hit.file.split())
    if len(name) > _NAME_SHOWN:
        name = "..." + name[-_NAME_SHOWN:]
    where = f"line {hit.line}" if hit.line else "in its name"
    return f"{name} {where} ({hit.what})"


def require_clean(files: Iterable[tuple[str, bytes | str]]) -> None:
    """Raise exit code 8 if a file or text holds a credential.

    ``files`` are names with their content.
    """
    refuse([hit for name, content in files for hit in scan(name, content)])


def refuse(hits: Sequence[Hit]) -> None:
    """Raise exit code 8 if there is a hit.

    The error names files and lines, and lists them under ``secrets`` in the
    result.
    """
    if not hits:
        return
    named = ", ".join(_described(hit) for hit in hits[:_SHOWN])
    if len(hits) > _SHOWN:
        named += f" and {len(hits) - _SHOWN} more places"
    raise contract.CabinError(
        contract.Exit.REFUSED,
        f"Credentials found, their values are not shown: {named}.",
        next=contract.ASK_OWNER,
        data={
            "secrets": [
                {"file": hit.file, "line": hit.line, "kind": hit.what}
                for hit in hits[:_LISTED]
            ]
        },
    )
