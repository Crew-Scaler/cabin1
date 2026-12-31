"""Tests of the secret scan (unit D1, design 8 and 12 point 7, T-82).

Every fake credential is put together here at run time, so that no file holds
something that looks like a token.
"""

from __future__ import annotations

import json
import time
import unittest
from collections.abc import Iterator

import kit  # noqa: F401  pylint: disable=unused-import  # lib/ on the path

from cabin1 import contract, scan

# Letters and digits without a meaning, long enough for every format.
FILL = "A1b2C3d4E5f6G7h8" * 8
HOST = "example.com"
GITHUB = "gh" + "p_" + FILL[:36]
NPM = "np" + "m_" + FILL[:36]
# A password that has no known format.
PASSWORD = "-".join(("hunter", "two", "pass"))
# The keys of npm, so that the scan does not take this file for one with settings.
BASIC, BEARER, SECRET = (f"_{name}" for name in ("auth", "authToken", "password"))


def url(userinfo: str, scheme: str = "https") -> str:
    """Return a URL with a part before the ``@``."""
    return f"{scheme}://{userinfo}@{HOST}/simple"


def known_tokens() -> Iterator[tuple[str, str]]:
    """Yield a name and a fake value of each known format."""
    for prefix in ("p", "o", "u", "s", "r"):
        yield f"github {prefix}", "gh" + prefix + "_" + FILL[:36]
    yield "github fine grained", "github" + "_pat_" + FILL[:22] + "_" + FILL[:59]
    yield "npm", NPM
    yield "pypi", "py" + "pi-AgEIcHlwaS5vcmc" + FILL[:80]
    yield "aws", "AK" + "IA" + "ABCDEFGH23456789"
    yield "aws temporary", "AS" + "IA" + "ABCDEFGH23456789"
    yield "slack", "xo" + "xb-1234567890-" + FILL[:24]
    yield "google", "AI" + "za" + FILL[:35]
    yield "anthropic", "sk" + "-ant-api03-" + FILL[:40]
    yield "openai project", "sk" + "-proj-" + FILL[:48]
    yield "openai", "sk" + "-" + FILL[:48]
    yield "hugging face", "h" + "f_" + FILL[:34]
    yield "gitlab", "gl" + "pat-" + FILL[:20]
    yield "stripe", "sk" + "_live_" + FILL[:24]
    yield "docker", "dck" + "r_pat_" + FILL[:27]
    yield "jwt", ".".join(("ey" + "J" + FILL[:20], "ey" + "J" + FILL[:30], FILL[:43]))
    for kind in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "):
        yield f"private key {kind}", "-" * 5 + f"BEGIN {kind}PRIVATE KEY" + "-" * 5


def dependency_files(secret: str) -> Iterator[tuple[str, str, int]]:
    """Yield name, content and line of each kind of dependency file.

    ``secret`` is the part before the ``@`` of a URL.
    """
    link = url(secret)
    yield (
        "pyproject.toml",
        f'[project]\nname = "a"\ndependencies = [\n  "b @ {link}/b.whl",\n]\n',
        4,
    )
    yield (
        "libs/local/pyproject.toml",
        f'[[tool.uv.index]]\nname = "x"\nurl = "{link}"\n',
        3,
    )
    yield (
        "uv.lock",
        f'version = 1\n\n[[package]]\nname = "b"\nsource = {{ registry = "{link}" }}\n',
        5,
    )
    yield "uv.toml", f'index-url = "{link}"\n', 1
    yield "requirements.txt", f"requests==2.0.0\n--extra-index-url {link}\n", 2
    yield "requirements-dev.txt", f"--index-url={link}\n", 1
    yield (
        "package.json",
        f'{{\n  "dependencies": {{\n    "b": "git+{link}/b.git#v1"\n  }}\n}}\n',
        3,
    )
    yield (
        "packages/app/package.json",
        f'{{"dependencies": {{"b": "{link}/b.tgz"}}}}\n',
        1,
    )
    for name in ("package-lock.json", "npm-shrinkwrap.json"):
        yield (
            name,
            '{\n "packages": {\n  "node_modules/b": {\n'
            f'   "resolved": "{link}/b/-/b-1.0.0.tgz"\n  }}\n }}\n}}\n',
            4,
        )
    yield ".npmrc", f"ignore-scripts=true\nregistry={link}\n", 2


class DependencyFileTest(unittest.TestCase):
    """T-82: each kind of dependency file."""

    def check(self, name: str, content: str, line: int, value: str) -> None:
        """One hit at the line, and the value nowhere."""
        hits = scan.scan(name, content.encode())
        self.assertEqual([(h.file, h.line) for h in hits], [(name, line)], name)
        self.assertNotIn(value, repr(hits))
        with self.assertRaises(contract.CabinError) as caught:
            scan.require_clean([(name, content.encode())])
        error = caught.exception
        self.assertEqual(error.code, contract.Exit.REFUSED)
        self.assertEqual(error.next, contract.ASK_OWNER)
        self.assertIn(name, error.message)
        self.assertIn(f"line {line}", error.message)
        for text in (error.message, str(error), repr(error), json.dumps(error.data)):
            self.assertNotIn(value, text)
        self.assertEqual(
            [(s["file"], s["line"]) for s in error.data["secrets"]], [(name, line)]
        )

    def test_password_in_a_url(self) -> None:
        """A password of no known format."""
        for name, content, line in dependency_files(f"deploy:{PASSWORD}"):
            with self.subTest(name=name):
                self.check(name, content, line, PASSWORD)

    def test_token_in_a_url(self) -> None:
        """A token as the user name."""
        for name, content, line in dependency_files(GITHUB):
            with self.subTest(name=name):
                self.check(name, content, line, GITHUB)

    def test_unknown_token_in_a_url(self) -> None:
        """A user name alone in a web URL is treated as a token."""
        value = FILL[:40]
        for name, content, line in dependency_files(value):
            with self.subTest(name=name):
                self.check(name, content, line, value)

    def test_token_in_a_setting(self) -> None:
        """A token that is not in a URL."""
        cases = [
            (".npmrc", f"//registry.npmjs.org/:{BEARER}={NPM}\n"),
            (".npmrc", f"{BEARER}={PASSWORD}\n"),
            (".npmrc", f"{BASIC} = {PASSWORD}\n"),
            (".npmrc", f"//{HOST}/npm/:{SECRET}={PASSWORD}\n"),
            (".npmrc", f'//{HOST}/:{BASIC}="{PASSWORD}"\n'),
            (".npmrc", f"; //{HOST}/:{BEARER}={PASSWORD}\n"),
            ("sub/.npmrc", f"@org:{BEARER}={PASSWORD}\n"),
            ("package.json", f'{{"publishConfig": {{"{BEARER}": "{PASSWORD}"}}}}\n'),
            ("uv.toml", f"# {NPM}\n"),
            ("pyproject.toml", f'[tool.x]\ntoken = "{GITHUB}"\n'),
            ("requirements.txt", f"# {GITHUB}\n"),
            ("uv.lock", f'x = "{GITHUB}"\n'),
            ("package-lock.json", f'{{"x": "{NPM}"}}\n'),
        ]
        for name, content in cases:
            with self.subTest(name=name, content=content[:12]):
                line = content.count("\n")
                value = next(v for v in (NPM, GITHUB, PASSWORD) if v in content)
                self.check(name, content, line, value)

    def test_placeholders_are_accepted(self) -> None:
        """``${NPM_TOKEN}`` and its like are no credentials."""
        cases = [(".npmrc", f"//registry.npmjs.org/:{BEARER}=${{NPM_TOKEN}}\n")]
        cases += [
            (".npmrc", '_authToken="${NPM_TOKEN}"\n_auth=${AUTH?}\n_password=\n'),
            ("package.json", '{"publishConfig": {"_authToken": "${NPM_TOKEN}"}}\n'),
        ]
        for userinfo in (
            "${NPM_TOKEN}",
            "oauth2:${TOKEN}",
            "${USER}:${PASSWORD}",
            "__token__:${PYPI_TOKEN}",
        ):
            cases += [(n, c) for n, c, _ in dependency_files(userinfo)]
        for name, content in cases:
            with self.subTest(name=name, content=content[:60]):
                self.assertEqual(scan.scan(name, content.encode()), [])
                scan.require_clean([(name, content.encode())])

    def test_placeholder_does_not_hide_a_password(self) -> None:
        """A password that is only partly a placeholder is one."""
        for userinfo in (
            f"a:{PASSWORD}${{X}}",
            f"a:${{X:-{PASSWORD}}}",
            f"a:${PASSWORD}",
            f"{GITHUB}:${{X}}",
            f"{PASSWORD}:",
        ):
            with self.subTest(userinfo=userinfo[:8]):
                hits = scan.scan("requirements.txt", url(userinfo))
                self.assertEqual([h.line for h in hits], [1])

    def test_ordinary_files_are_accepted(self) -> None:
        """Hashes, scoped packages, SSH user names and plain URLs."""
        sha = "sha512-" + FILL[:86] + "=="
        content = "\n".join(
            (
                f'"integrity": "{sha}",',
                f'"resolved": "https://{HOST}/@scope/pkg/-/pkg-1.0.0.tgz",',
                f'hash = "sha256:{"0123456789abcdef" * 4}"',
                f'"a": "git+ssh://git@github.com/o/r.git#{"a" * 40}",',
                '"b": "git+https://git@github.com/o/r@v1.0",',
                "c @ git+ssh://git@github.com/o/r@v1.0",
                f"https://{HOST}:8080/x?mail=someone@{HOST}",
                f'authors = [{{ email = "someone@{HOST}" }}]',
                '"task-runner-with-a-rather-long-name-0123456789abcdef": "1.0.0"',
                "self._auth = build(password)",
                '"dep": "npm:@scope/name@1.0.0"',
            )
        )
        self.assertEqual(scan.scan("package-lock.json", content.encode()), [])


class ScanTest(unittest.TestCase):
    """The scan as publishing uses it."""

    def test_every_known_format(self) -> None:
        """Each format is found, in any file or text."""
        for name, value in known_tokens():
            with self.subTest(name=name):
                content = f"one\ntwo = '{value}'\nthree\n"
                hits = scan.scan("src/settings.py", content.encode())
                self.assertEqual([h.line for h in hits], [2])
                self.assertNotIn(value, repr(hits))

    def test_text_and_several_files(self) -> None:
        """Commit and pull request text, and all hits of all files."""
        self.assertEqual(len(scan.scan("commit message", f"Use {GITHUB}")), 1)
        with self.assertRaises(contract.CabinError) as caught:
            scan.require_clean(
                [("a", "x\n"), ("b", f"{NPM}\n\n{GITHUB}\n"), ("c", url(PASSWORD))]
            )
        found = [(s["file"], s["line"]) for s in caught.exception.data["secrets"]]
        self.assertEqual(found, [("b", 1), ("b", 3), ("c", 1)])

    def test_many_hits_give_a_short_message(self) -> None:
        """The message stays one short sentence."""
        with self.assertRaises(contract.CabinError) as caught:
            scan.require_clean([("a", f"{GITHUB}\n" * 5000)])
        self.assertLess(len(caught.exception.message), 800)
        self.assertLessEqual(len(caught.exception.data["secrets"]), 100)

    def test_a_secret_in_a_file_name(self) -> None:
        """The name is reported without the value."""
        name = f"keys/{GITHUB}.txt"
        with self.assertRaises(contract.CabinError) as caught:
            scan.require_clean([(name, b"")])
        error = caught.exception
        self.assertIn("keys/", error.message)
        self.assertNotIn(GITHUB, error.message + json.dumps(error.data))
        # A credential in the content does not bring the name's value back.
        hits = scan.scan(name, f"{NPM}\n")
        self.assertEqual(sorted(h.line for h in hits), [0, 1])
        self.assertNotIn(GITHUB, repr(hits))

    def test_other_spellings(self) -> None:
        """Escaped slashes in JSON, CR line ends, UTF-16 and binary bytes."""
        escaped = url(f"a:{PASSWORD}").replace("/", "\\/")
        self.assertEqual(len(scan.scan("package.json", f'"{escaped}"')), 1)
        hits = scan.scan("a", f"x\r\ny\r\n{GITHUB}\r\n".encode())
        self.assertEqual([h.line for h in hits], [3])
        self.assertEqual(len(scan.scan("a", f"x\n{GITHUB}\n".encode("utf-16"))), 1)
        hits = scan.scan("a", b"\0\x85\x0c\xff\n" + GITHUB.encode())
        self.assertEqual([h.line for h in hits], [2])
        upper = url(f"a:{PASSWORD}", "HTTPS")
        self.assertEqual(len(scan.scan("a", upper)), 1)

    def test_hostile_text_takes_little_time(self) -> None:
        """Long lines do not make the scan quadratic."""
        size = 300_000
        for piece in (
            "a",
            "/",
            "://",
            "a://",
            "-sk-",
            "eyJ",
            "-eyJaaaaaaaaaaaa.",
            ":_auth",
            "${",
            "@",
        ):
            text = piece * (size // len(piece))
            with self.subTest(piece=piece):
                start = time.monotonic()
                scan.scan(".npmrc", text)
                scan.scan("a", "://" + text)
                self.assertLess(time.monotonic() - start, 10)


# Put together at run time, like the other fake credentials.
BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
END = "-----END " + "PRIVATE KEY-----"
KEY = f"one\n{BEGIN}\n{FILL[:64]}\n{FILL[:64]}\nQm9keQ==\n{END}\nafter\n"


class NewLinesTest(unittest.TestCase):
    """Publishing refuses only what a candidate adds or changes (design 12.7)."""

    @staticmethod
    def lines(content: str, new: tuple[int, ...], new_name: bool = False) -> list[int]:
        """Return the lines of the hits that count."""
        hits = scan.new_hits("a.py", content.encode(), new, new_name=new_name)
        return [hit.line for hit in hits]

    def test_unchanged_lines_are_left_out(self) -> None:
        """Only a credential on a new or changed line counts."""
        content = f"{GITHUB}\nx\n{NPM}\n"
        self.assertEqual(self.lines(content, (2,)), [])
        self.assertEqual(self.lines(content, (3,)), [3])
        self.assertEqual(self.lines(content, ()), [])

    def test_a_password_for_localhost(self) -> None:
        """No host is let through; a placeholder is."""
        address = "postgresql" + "://"
        written = f'URL = "{address}user:{PASSWORD}@localhost/db"\n'
        self.assertEqual(self.lines(written, (1,)), [1])
        placed = f'URL = "{address}user:${{DB_PASSWORD}}@localhost/db"\n'
        self.assertEqual(self.lines(placed, (1,)), [])

    def test_the_name_counts_only_if_it_is_new(self) -> None:
        """A credential in the name of a new file."""
        for new_name, found in ((True, [0]), (False, [])):
            hits = scan.new_hits(f"{GITHUB}.txt", b"x\n", (1,), new_name=new_name)
            self.assertEqual([hit.line for hit in hits], found)
            self.assertNotIn(GITHUB, repr(hits))

    def test_a_private_key_block(self) -> None:
        """A new line anywhere in the block counts for its first line."""
        for line in (2, 3, 5, 6):
            with self.subTest(line=line):
                self.assertEqual(self.lines(KEY, (line,)), [2])
        for line in (1, 7):
            with self.subTest(line=line):
                self.assertEqual(self.lines(KEY, (line,)), [])

    def test_a_header_without_a_key_is_one_line(self) -> None:
        """Code that names the header does not take in the lines after it."""
        content = f'MARK = "{BEGIN}"\n\ndef parse(text):\n    return text\n'
        self.assertEqual(self.lines(content, (4,)), [])
        self.assertEqual(self.lines(content, (1,)), [1])

    def test_a_key_block_that_shares_its_first_line(self) -> None:
        """Another credential on the first line does not hide the block."""
        content = f"{GITHUB} {BEGIN}\n{FILL[:64]}\n{END}\n"
        self.assertEqual(self.lines(content, (2,)), [1])

    def test_utf_16_counts_in_full(self) -> None:
        """Git counts its lines by bytes, so every line counts as new."""
        content = f"{GITHUB}\nx\n".encode("utf-16")
        hits = scan.new_hits("a", content, (2,), new_name=False)
        self.assertEqual([hit.line for hit in hits], [1])
        self.assertEqual(scan.new_hits("a", content, (), new_name=False), [])

    def test_many_headers_take_little_time(self) -> None:
        """Blocks do not overlap."""
        content = f"{BEGIN} {FILL[:64]}\n" * 5000
        start = time.monotonic()
        self.assertEqual(self.lines(content, ()), [])
        self.assertLess(time.monotonic() - start, 10)

    def test_refuse(self) -> None:
        """The same error as for a dependency file; nothing for no hits."""
        scan.refuse([])
        with self.assertRaises(contract.CabinError) as caught:
            scan.refuse(scan.scan("a", GITHUB))
        self.assertEqual(caught.exception.code, contract.Exit.REFUSED)
        self.assertNotIn(
            GITHUB, caught.exception.message + json.dumps(caught.exception.data)
        )


if __name__ == "__main__":
    unittest.main()
