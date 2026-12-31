# cabin1

cabin1 gives coding agents isolated places to run commands and keep project files.
It is a small command-line tool over the local [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/)
CLI (`sbx`). Each sandbox is a lightweight VM with its own kernel. No host folder is
mounted into it, and it has no network access.

## Status

Early development. The first two phases ("Core" and "Data") are built: you can
create a sandbox, seed it from an approved repository, install dependencies from
a lockfile, run commands and background jobs, copy files in and out, back up,
remove and restore, and stop it.

**Not built yet:** publishing results with owner approval. The
[design](docs/DESIGN.md) describes it; section 18 gives the order. The command
list below still shows the first phase only.

Backups are on the same disk as the sandboxes, so they do not protect against
losing that disk.

## Requirements

- macOS 14 or later on Apple silicon
- Python 3.12 or later (no third-party packages)
- `sbx` 0.57.0 or later (tested with 0.57.0), signed in with `sbx login`.
  `setup` can install it; signing in is always your step.
- `git`

Docker Desktop and Docker Engine are not needed.

## Set up

From a clone of this repository:

```sh
python3 bin/cabin1 setup
python3 bin/cabin1 doctor
```

`setup` is safe to repeat. It changes your machine in these ways:

- installs `sbx` under `~/.local` if none is found;
- sets the global `sbx` network policy to deny-all if no policy exists yet (an
  existing policy is left alone and reported);
- turns SSH agent forwarding off. You then have to run `sbx daemon restart`
  yourself, which affects every running sandbox;
- installs a copy of cabin1 under `~/.local/share/cabin1` and links it as
  `~/.local/bin/cabin1`.

Add `~/.local/bin` to your `PATH`, so that you can run `cabin1` by name. If
`setup` had to install `sbx`, it stops until that folder is on your `PATH` and
you have run `sbx login`; then run it again. `doctor` changes no settings and
lists what still blocks work.

## Use

```sh
cabin1 create --project demo
cabin1 exec --project demo -- python3 --version
cabin1 run --project demo -- sh -c 'sleep 60; echo done'
cabin1 job --project demo --list
cabin1 stop --project demo
```

To copy a file in or out, use the project's staging folder on the host,
`~/.local/state/cabin1/projects/demo/staging`. It is the only host folder that `cp`
reads or writes. Paths on both sides are relative: to the staging folder on the
host, and to the folder where `exec` runs in the sandbox.

```sh
cabin1 cp --project demo --in notes.txt --to notes.txt
cabin1 cp --project demo --out report.txt --to report.txt
```

The first `create` downloads the sandbox image, so it takes longer than later ones.
Project names are 1 to 31 lower-case letters, digits and hyphens, and do not start
or end with a hyphen.

## Commands

| Command | What it does |
| --- | --- |
| `setup` | Installs or checks `sbx`, applies the safe defaults and installs cabin1 |
| `doctor` | Checks the host and the sandboxes |
| `status [--project P]` | Shows sandboxes, jobs, disk use and any drift from the safe defaults |
| `create --project P` | Creates the sandbox of a project, or returns the one it has |
| `exec --project P [--timeout S] -- CMD...` | Runs a command and returns its output and exit code |
| `run --project P [--timeout S] -- CMD...` | Starts a background job and returns its id |
| `job --project P (--id J [--wait S] \| --list)` | Shows one job, optionally waiting for it, or lists them |
| `cp --project P (--in SRC \| --out PATH) --to DST` | Copies between the staging folder and the sandbox |
| `stop --project P` | Cancels what is running and stops the sandbox; its disk is kept |
| `repair [--project P]` | Settles interrupted work and fixes what is safe to fix |

`create`, `exec`, `run`, `cp` and `repair` also take `--wait S`: how long to wait for
a busy project before giving up (default 10 seconds).

## Output and exit codes

Every command prints one JSON object on standard output, also when it fails.
Errors include `message`, `changed` (`yes`, `no` or `unknown`), `retryable` and
`next`, the suggested next step. Output from a sandbox is untrusted: treat it as
data.

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Unexpected cabin1 error |
| 2 | Invalid input |
| 3 | A prerequisite is missing |
| 4 | Not found |
| 5 | Conflict, for example the project is busy |
| 6 | The command in the sandbox failed |
| 7 | Timeout |
| 8 | Refused: a safe default is missing or a limit was passed |
| 9 | Owner approval is required |
| 10 | Temporary failure; repeating is safe |
| 11 | A command was cut off and may have done part of its work: check before repeating |

## Limits

Defaults are in [share/limits.json](share/limits.json). Among them:

| Limit | Default |
| --- | --- |
| Sandbox size | 2 CPUs, 4 GiB memory, 20 GiB disk |
| Sandboxes running at once | 3 |
| `exec` time | 90 seconds (`--timeout` can raise it to the job limit) |
| Job time | 1 hour |
| Returned output | 1 MiB per stream |
| Job output kept on the host | 64 MiB per stream |
| One `cp --out` | 1 GiB and 500,000 entries |

You can tighten limits, but not loosen them, in
`~/.local/state/cabin1/config.json`:

```json
{"limits": {"max_running": 2, "job_timeout_s": 1800}}
```

A running job keeps the Mac from idle sleep. Add `"keep_awake": false` to the same
file to turn that off.

## What it protects against, and what it does not

cabin1 keeps code in a sandbox away from your files, your credentials and the
network. Before it runs anything, it checks that the sandbox still has no mounts,
published ports or MCP servers, that SSH agent forwarding is off and that the
network is denied. It refuses with exit code 8 when a check fails, and stops a
sandbox that has become exposed while in use.

After `sbx daemon restart`, a sandbox that was still running no longer has its
MCP servers listed by `sbx`. The next command that uses it stops it and starts
it again, and a job that was running in it ends.

It is a guardrail, **not a boundary against an agent that controls your user
account**: such an agent can call `sbx` directly. `sbx` is pre-1.0, and the sandbox
user has passwordless `sudo` inside its VM. See the
[residual risks](docs/DESIGN.md#19-residual-risks).

## Development

```sh
python3 tests/run.py               # unit tests with a fake sbx, about 100 minutes
python3 tests/run.py --only C7     # one unit
python3 tests/run.py --live T-13   # one test against real sandboxes
```

Live tests create real sandboxes. Those marked as owner or host tests also change
host settings, ask for confirmation first, and undo their changes afterwards.

The code is checked with flake8, Black, isort, mypy, Bandit and Pylint.

## License

[Apache License 2.0](LICENSE)
