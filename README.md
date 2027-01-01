# cabin1

cabin1 gives coding agents isolated places to run commands and keep project files.
It is a small command-line tool over the local [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/)
CLI (`sbx`). Each sandbox is a lightweight VM with its own kernel. No host folder is
mounted into it, and it has no network access.

## Status

Early development. You can create a sandbox, seed it from an approved repository,
install dependencies from a lockfile, run commands and background jobs, copy files
in and out, back up, remove and restore, and stop it.

Publishing with the owner's approval is new. It has opened pull requests on a private
test repository on GitHub; `setup branch-protection` has only run against a stand-in.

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
  existing policy is left alone and reported; if it allows traffic, cabin1 refuses
  to work until you have changed it);
- turns SSH agent forwarding off. You then have to run `sbx daemon restart`
  yourself, which affects every running sandbox;
- installs a copy of cabin1 under `~/.local/share/cabin1` and links it as
  `~/.local/bin/cabin1`.

Add `~/.local/bin` to your `PATH`, so that you can run `cabin1` by name. If
`setup` had to install `sbx`, it stops until that folder is on your `PATH` and
you have run `sbx login`; then run it again. `doctor` changes no settings and
lists what still blocks work.

## Set up publishing

Skip this if you do not publish from cabin1. Type each command yourself, in a
terminal; they are not for agents. You need github.com, and `cabin1 setup` done.

1. **Approval key.** A key in the Mac's Secure Enclave that asks for Touch ID, so
   that only you can approve.

   ```sh
   cabin1 setup approval-key
   ```

2. **Your repository.** Register one that you already have. cabin1 never creates
   a repository. It needs at least one commit.

   ```sh
   cabin1 repo add --repo NAME --url https://github.com/ACCOUNT/REPOSITORY.git
   ```

3. **GitHub App.** Your own private App, with write access to Contents and Pull
   requests only. Your browser opens, you confirm on GitHub, and you install the
   App on the repositories you choose. For an organization add `--org ORG`.

   ```sh
   cabin1 setup github-app
   ```

   First you choose a passphrase of at least 12 characters for the App's key.
   Use a long, generated one: the macOS tool that encrypts the key protects it
   only lightly against guessing. To take it from a password manager instead of
   typing it, add `--passphrase-fd 3 3< <(YOUR-COMMAND)`; `publish` accepts the
   same.

4. **Branch protection, optional.** It requires a pull request for the default
   branch. It needs a short-lived token that cabin1 does not store, and GitHub
   offers it for private repositories only on paid plans.

   ```sh
   cabin1 setup branch-protection --repo NAME
   ```

`cabin1 setup` and `cabin1 doctor` name each step that is still missing.

## Publish

An agent runs `submit`, which checks the changes for credentials, runs the tests
and saves a *candidate*. You review it and publish it:

```sh
cabin1 approve --project P --hash HASH    # shows the diff; type yes, then Touch ID
cabin1 publish --project P --hash HASH    # the key's passphrase, then Touch ID
```

`publish` creates a new branch `cabin1/PROJECT/...` and a pull request into the
branch you seeded from, or the default branch. The commit you seeded from has to be
on that branch, so that the pull request holds nothing you were not shown. It never
writes to an existing branch and never merges. Without branch protection, only cabin1 itself keeps the
App from writing to your default branch.

**Your CI runs first.** Workflows that run on pushes or pull requests run the
published code, with the secrets they are given, before you review the pull
request.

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
| `seed --project P --repo NAME [--ref REF]` | Copies an approved repository into the sandbox |
| `install --project P [--update-lockfile] [--upgrade NAME]` | Installs dependencies from a lockfile |
| `exec --project P [--timeout S] -- CMD...` | Runs a command and returns its output and exit code |
| `run --project P [--timeout S] -- CMD...` | Starts a background job and returns its id |
| `job --project P (--id J [--wait S] \| --list)` | Shows one job, optionally waiting for it, or lists them |
| `cp --project P (--in SRC \| --out PATH) --to DST` | Copies between the staging folder and the sandbox |
| `backup --project P` | Saves the project's files on the host |
| `submit --project P --repo NAME [--message M] [--title T]` | Saves what would be published |
| `stop --project P` | Cancels what is running and stops the sandbox; its disk is kept |
| `rm --project P` | Backs up, then removes the sandbox |
| `repair [--project P]` | Settles interrupted work and fixes what is safe to fix |

Only you can run these, at a terminal:

| Command | What it does |
| --- | --- |
| `repo add`, `repo remove` | Approves a repository, or takes the approval back |
| `approve`, `publish` | Approves a candidate, and publishes it |
| `restore --project P [--backup ID]` | Restores a project from a backup |
| `backup prune --project P`, `rm --project P --without-backup` | Deletes data |
| `setup approval-key`, `setup github-app`, `setup branch-protection` | Sets up publishing |
| `setup --update-sbx` | Updates `sbx` |

Agents should read the [agent guide](docs/AGENT_GUIDE.md). If you use Claude Code,
you can add the [permission rules](docs/DESIGN.md#claude-code-permission-rules)
that deny your commands to it.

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
python3 tests/run.py               # unit tests with a fake sbx, 1.5 to 2.5 hours
python3 tests/run.py --only C7     # one unit
python3 tests/run.py --live T-13   # one test against real sandboxes
```

Live tests create real sandboxes. Those marked as owner or host tests also change
host settings, ask for confirmation first, and undo their changes afterwards.

The code is checked with flake8, Black, isort, mypy, Bandit and Pylint.

## Troubleshooting

**Sign-in or network timeouts while other tools connect normally.** Check whether
macOS has automatic proxy discovery turned on. Some clients follow that setting and
wait for a proxy configuration file that the network does not provide. A direct
connection to the sign-in host confirms it, and `sbx diagnose` and
`sbx settings get proxy` help to find the cause. Changing the proxy settings is your
decision; check your organization's policy first.

## License

[Apache License 2.0](LICENSE)
