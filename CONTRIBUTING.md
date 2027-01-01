# Contributing to cabin1

Thank you for your interest. cabin1 is in early development and has one main
maintainer, so please open an issue before you start a larger change. That saves you
work if the change does not fit the [design](docs/DESIGN.md).

For a vulnerability, do not open an issue. Follow [SECURITY.md](SECURITY.md).

## Ground rules

- **The design comes first.** [docs/DESIGN.md](docs/DESIGN.md) says what cabin1 does.
  A change in behaviour is a new revision of the design, approved by the maintainer,
  with an entry in [docs/design-history.md](docs/design-history.md). Where code and
  design differ, one of the two has a bug.
- **Standard library only.** cabin1 uses no third-party Python package. Tests use
  `unittest`.
- **Tests come before code.** Add or change the tests first. Never weaken a test to
  make it pass. If a test is wrong, say why in the commit message, and the reviewer
  confirms it.
- **The repository is public.** Put no user names, home paths, host names, network
  addresses, tokens or private notes into code, tests, documents or commit messages.
  Use made-up names, `example.com` and `/home/agent`.
- **Plain text.** Documents are plain ASCII, in short sentences.

## Set up

```sh
git clone https://github.com/Crew-Scaler/cabin1.git
cd cabin1
python3 -m venv .cabin1-local/venv
.cabin1-local/venv/bin/pip install -r tests/requirements-dev.txt
```

Git ignores `.cabin1-local/`. The packages are the code checks only; cabin1 itself
and its tests need none of them. Development happens on macOS 14 or later on Apple
silicon with Python 3.12 or later. The tests have not been tried on other platforms.

## Tests

| Kind | What it is | Who runs it |
| --- | --- | --- |
| A | Automated, with a replaced `sbx` and a replaced GitHub. No sandbox, no network | Everyone |
| L | Live, in real cabin1 test sandboxes | The maintainer |
| O | Needs an action of the owner, such as Touch ID | The maintainer |
| H | Changes settings of the whole host | The maintainer |

```sh
python3 tests/run.py --only C7     # the kind A tests of one unit
python3 tests/run.py               # every kind A test, 1.5 to 2.5 hours
python3 tests/run.py --live T-13   # one live test, in real sandboxes
```

The units and their test files are listed in `UNITS` at the top of
[tests/run.py](tests/run.py).

Before a pull request, run the tests of every unit that you changed, and the code
checks below. You do not have to run the whole suite:
[continuous integration](#continuous-integration) runs it for every pull request.
You are not asked to run live tests either. They create real
sandboxes. Those of kind H also change settings of the whole host: each says what it
changes and how that is undone, and waits until you type `yes`.

## Code checks

```sh
V=.cabin1-local/venv/bin
$V/black --check bin/cabin1 lib tests
$V/isort --check-only --profile black bin/cabin1 lib tests
$V/flake8 --max-line-length 88 --extend-ignore E203 bin/cabin1 lib tests
MYPYPATH=lib:tests $V/mypy --no-incremental --cache-dir=/dev/null lib/cabin1 tests
$V/bandit -q -r bin lib tests
PYTHONPATH=lib:tests $V/pylint lib/cabin1 tests/*.py tests/kit
```

On `main` every one of them passes: Black and isort have nothing to change, Flake8,
mypy and Bandit report nothing, and Pylint gives 10.00. A change has to keep it so.

- Flake8 runs without E203, which conflicts with how Black formats slices.
- Run the checks in a checkout folder named `cabin1`, which `git clone` gives you.
  isort takes `cabin1` for the project's own package only in a folder of that name,
  and reports wrongly sorted imports in any other.
- A comment that turns a check off names the check and gives the reason.

## Continuous integration

Every pull request, and every push to `main`, runs
[.github/workflows/ci.yml](.github/workflows/ci.yml) on GitHub Actions:

| Job | What it runs |
| --- | --- |
| `code checks` | The six checks above |
| `tests (UNIT)` | `python3 tests/run.py --only UNIT`, one job for each unit in `UNITS` |
| `ci` | Nothing of its own: it passes only if every other job passed |

The checks and the tests run on macOS on Apple silicon with Python 3.12. GitHub runs
only a few macOS jobs at once, so the unit jobs wait for each other. Wait for `ci` to
pass before you ask for a review. If a job fails, its log shows the command, and the
same command runs on your machine.

The workflow can only read the repository and uses no secret. Live tests never run
there: they need real sandboxes and the owner. A new unit in `UNITS` gets its job
without a change to the workflow.

## Commits and pull requests

- One change for each pull request, together with its tests.
- A commit message is one plain sentence that says what changed, for example
  "Add submit: scan, test and save what would be published". It has no co-author
  or tool lines.
- Say in the pull request which units you tested and which checks you ran.
- The files in `share/` (limits, image pin, registries, blocked paths) decide what
  cabin1 allows. If you change one, say why.
- `main` is protected. It takes no force push and cannot be deleted. A change from a
  contributor arrives as a pull request and needs one approving review from a
  maintainer; new commits dismiss an earlier approval.

## Where things are

| Path | Content |
| --- | --- |
| `bin/cabin1` | The command; it starts the package in `lib/cabin1/` |
| `lib/cabin1/` | The Python package, one module for each command or shared part |
| `share/` | Data files: limits, the pinned image and `sbx` release, registries and blocked paths |
| `tests/` | The test runner `run.py`, the test files and the test kit in `tests/kit/` |
| `docs/` | The design, its history and the agent guide |
| `.github/workflows/` | Continuous integration |

## License

cabin1 is under the [Apache License 2.0](LICENSE). As its section 5 says, what you
submit for inclusion is under the same license unless you state otherwise.
