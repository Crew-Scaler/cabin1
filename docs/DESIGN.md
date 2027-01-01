# cabin1 design: agent sandboxes on local Docker Sandboxes

Status: design, revision 20, 2027-01-01 (owner setup and repository layout as built). Changes per revision are in [design-history.md](design-history.md). Phases 1 to 3 (Core, Data and Publishing, section 18) are built and approved; the later phases are not built yet, so parts of this document describe planned behaviour.
Scope: an interim stack on a macOS 14 or later host with Apple silicon, used until a dedicated host with stronger isolation is set up. Other platforms are added after testing.
Runtime: local Docker Sandboxes (`sbx`) only. This revision replaces the earlier design based on hardened `runc` containers.
cabin1 is open source. This document is written for any supported host. It contains no secrets, credentials, host inventory or internal details of other projects.

## 1. Summary

cabin1 gives coding agents isolated places to run commands, install packages and keep project data. It is built for Claude Code and Grok Bot, and works with any agent that can run a command on the host.

- **Thin CLI over sbx.** `cabin1` is a small, non-interactive command that calls the local `sbx` CLI with fixed arguments and returns JSON. It does not build its own containers, networks or proxy.
- **VM isolation.** Each sbx sandbox runs in its own lightweight VM with its own kernel. This was verified in a trial.
- **Standalone.** cabin1 needs only the standalone `sbx` CLI, `git` and `python3` (3.12 or later) on the host. Docker Desktop, Docker Engine and the `docker` CLI are not required.
- **Optional integrations.** Other tools, including crew-dash and crew-hub, can use cabin1 through optional extension points that are off by default (section 16).
- **Roles.** The **owner** is the human who approves publishing, restores and deletion. An **agent** is Claude Code, Grok Bot or a similar tool. Agents stay outside the sandbox and send commands in through `cabin1`.
- **No host folders inside.** Sandboxes are created without a workspace mount. Project files live inside the VM and move in and out only through checked copies. Host-side backups protect against removal, which deletes the VM disk.
- **Project sandboxes are always offline.** The global sbx network policy is deny-all, and each project sandbox also has its own rule that denies everything. Packages are downloaded in a separate, short-lived sandbox that holds no source code (section 8).
- **Publishing.** Results leave a sandbox as files, are checked on the host, and are committed and pushed to a pull request only after the owner signs an approval. Pull requests are opened by a separate GitHub App identity, so the owner can review them.
- **Built to recover.** cabin1, sbx or the host can stop at any moment. The next command finishes or undoes whatever was interrupted, deletes any leftover install sandbox, and tells the agent what to do next (section 11).
- **Guardrail, not a boundary against agents.** `cabin1` runs as the same host user that controls sbx. An agent that can run arbitrary commands as that user can also call `sbx` directly. `cabin1` limits accidents and gives the owner an audit point (section 13).

## 2. Goals and non-goals

Goals:

1. Agents can create, seed, use, stop and remove sandboxes with a small set of non-interactive commands.
2. Project sandboxes are always offline. Only short-lived install sandboxes get network access, limited to reading from package registries.
3. Project data persists between tasks, and host-side backups survive sandbox removal.
4. Results can be committed and pushed reliably, with credentials kept on the host and a signed owner approval before push.
5. Setup is safe to repeat, can be done partly by agents, and is easy to check with `cabin1 doctor`.
6. Address the findings of the earlier design reviews that apply to an sbx-based design (the IDs such as R-01 in this document).
7. Interruptions are treated as normal. After a crash, sleep, restart or full disk, repeating the same command is safe and leads to the same result as an uninterrupted run.

Non-goals for the interim:

- Cloud or paid sandboxes, or any use of `sbx --cloud`.
- Custom sandbox images or kits (kits are experimental).
- Running untrusted third-party code, or sensitive or regulated data.
- A security boundary against an agent that controls the host user.

## 3. Host requirements and installation

`cabin1 doctor --json` checks these items and reports problems without changing anything.

| Requirement | Check |
| --- | --- |
| Supported platform | macOS 14 or later on Apple silicon (`sw_vers -productVersion`, `uname -m`) |
| `sbx` installed, at least the pinned minimum version (0.57.0) | `sbx version`; a version newer than the tested version (0.57.0) is reported as a warning, because sbx is pre-1.0 |
| `sbx` signed in to Docker | `sbx ls --json --no-input` succeeds |
| `git`, `python3` 3.12 or later | version commands |
| Touch ID, for the owner-only commands (section 13) | `doctor` warns while there is no approval key; `setup approval-key` creates it and needs Touch ID |
| Hardened defaults in place | section 6 checklist |
| Disk space | `sbx df --format json` and host free space above the configured threshold |

### Installing sbx without Homebrew

`cabin1 setup` installs `sbx` from the official standalone release archives of `docker/sbx-releases` on GitHub. Homebrew is not required.

1. Download the release archive for the host platform and its checksum file.
2. Verify the SHA-256 checksum against the release checksum.
3. On macOS, verify the code signature and notarization (`codesign --verify --deep --strict` and `spctl`), and require Docker's signing identity, not just any valid signature:

   ~~~bash
   codesign --verify --deep --strict \
     -R='anchor apple generic and certificate leaf[subject.OU] = "9BNSXJN65R"' Sbx.app
   ~~~

   `codesign --verify` alone accepts software signed by any identified developer. On Linux, verify the release signature or attestation if one is published for that archive; otherwise rely on the checksum from the release and record it.
4. Unpack into a versioned directory under the user's local data directory and link the `sbx` binary into a user bin directory on `PATH`. No `sudo`, no GUI installer, no shell startup file edits.
5. Record the installed version and checksum in the cabin1 install record.

The checksum and signature checks were verified in a trial for the macOS archive.

### Updating sbx

An sbx update can change its local database. Docker documents that an older version may then fail to start, and that the fix is `sbx reset`, which deletes all sandbox data. Going back to an older version is therefore not a safe way to undo an update, so updates are owner-only.

- **Agents** can run `cabin1 setup`, which installs sbx if it is missing but never replaces an installed version. If the installed version is too old, `setup` exits with code 3 and asks for the owner.
- **The owner** runs `cabin1 setup --update-sbx`. It goes ahead only when no sandbox is running and every cabin1 project has a verified backup of its current state (section 10). It lists sandboxes outside cabin1, which it cannot back up, and asks the owner to confirm.

After the update, cabin1 runs `doctor` and starts one existing project as a check. It never downgrades sbx.

### Sign-in

`sbx` requires a Docker sign-in before it can create sandboxes. The owner signs in once, in their own terminal, with `sbx login`. Agents never sign in and never handle credentials. If sign-in times out, see section 15.

## 4. Threat model

Assets: the host and its files, Git hosting credentials and signing keys, model credentials, the host SSH agent, other workloads on the host, and the integrity of published results.

| Threat | Example | cabin1 response |
| --- | --- | --- |
| Malicious code in a dependency | A package install script runs | Runs inside the VM; install scripts off by default; wheels only; release-age cooldown; lockfiles; packages are downloaded in a separate sandbox without source code, and used offline |
| Sandbox escape | A VM or hypervisor bug | Each sandbox has its own kernel, which removes the shared-kernel path of containers. sbx is pre-1.0 and has had escape and credential fixes, so the minimum version is pinned and updates are tracked |
| Reaching host services | Code connects to a service on the host | Deny-all egress; host and private addresses blocked by sbx policy; no published ports |
| Credential theft | Code reads tokens or uses the SSH agent | SSH agent forwarding off; no host mounts; no stored sbx secrets; no MCP servers; `cabin1` runs `sbx` with a clean environment |
| Host file changes | Code in the sandbox writes host project files | No host workspace mounts; files move only through checked copies |
| Tampering with results on the way to Git hosting | A sandbox writes Git hooks, filters, CI workflows or agent settings | Export checks, blocked control paths, commits built in a bare repository, Git run with hooks and filters disabled |
| Poisoned persistent state | A task leaves a modified script for the next task | Backups before risky work, diff against the last published state, review before publish |
| Hung or runaway jobs | A command ignores a timeout | Timeout enforced inside the sandbox; fallback stops the sandbox, which normally ends every process in the VM; a sandbox that does not stop needs the owner (section 11) |
| Agent mistakes | An agent removes a sandbox or resets sbx | Agents use `cabin1` only; `cabin1` backs up before removal; reset and prune are never called |
| Prompt injection | Repository text tells the agent to publish or exfiltrate data | Offline by default, scoped installs, no credentials inside, signed approval, separate publishing identity, optional branch protection |
| Hostile output | Sandbox output has terminal escapes or is huge | Output is capped, control characters stripped, returned as JSON strings; everything reported from inside is untrusted |

## 5. Architecture

~~~mermaid
flowchart LR
  subgraph remote["Remote"]
    grok["Grok Bot"]
  end
  subgraph host["Host (host user)"]
    claude["Claude Code"]
    cli["cabin1 CLI<br/>fixed subcommands, JSON output"]
    worker["Worker<br/>long operations, deadlines"]
    state[("cabin1 state<br/>config, records, backups, approvals, audit log")]
    pub["Publisher<br/>bare repo, checks, tests"]
    approve{"Owner approval<br/>signed, human presence"}
  end
  subgraph sbx["sbx local runtime"]
    daemon["sandboxd<br/>deny-all policy, egress proxy"]
    subgraph vm1["Sandbox VM: project A"]
      wa["Project files<br/>inside the VM"]
    end
    subgraph vm2["Sandbox VM: project B"]
      wb["Project files<br/>inside the VM"]
    end
    subgraph vm3["Install sandbox: short-lived"]
      wc["Dependency files only<br/>no source code"]
    end
  end
  gh["GitHub"]

  grok -->|"approved shell commands"| cli
  claude --> cli
  cli --> state
  cli -->|"sbx CLI, --no-input"| daemon
  cli --> worker
  worker --> state
  worker -->|"sbx CLI, --no-input"| daemon
  daemon --> vm1
  daemon --> vm2
  daemon --> vm3
  daemon -->|"allowlisted registries, install sandbox only"| net["Package registries"]
  cli -->|"checked copies"| pub
  pub --> approve
  approve -->|"branch, pull request via GitHub App"| gh
~~~

Components:

1. **`cabin1` command** (Python 3.12 standard library, runs on the host). Validates input, builds fixed `sbx` arguments, and prints JSON.
2. **sbx runtime**: the `sbx` CLI and its local daemon `sandboxd`, which runs each sandbox in its own VM and enforces network policy through its egress proxy.
3. **Sandbox image**: the hardened shell template `dhi.io/sbx-templates:shell`, pinned by digest (section 7).
4. **Publisher**: a host-side part of `cabin1` that prepares commits for approval.
5. **cabin1 state directory** on the host, outside every repository: configuration, install record, approved repository registry, locks, operation and job records, staging, backups, seed manifests, approvals and the audit log.
6. **Worker**: a small host process that `cabin1` starts for any work that takes more than a moment. It keeps going if the calling agent or terminal goes away (section 11).

## 6. Hardened defaults

`cabin1 setup` applies these defaults and `cabin1 doctor` checks them. A failed check has one of three effects, so that a small problem does not stop everything:

| Effect | When | What happens |
| --- | --- | --- |
| Repaired | The problem is inside a cabin1 sandbox and has one safe fix: a leftover install sandbox, a missing deny rule (after the sandbox has been stopped), kit allow rules, a sandbox still running after a timeout | The next command that uses the sandbox fixes it and reports it. `doctor` and `status` only report it. |
| Blocked | **Every other check in the table below.** Any check that is not listed as repaired or warning blocks by default, including checks added later. | Commands that use a sandbox exit with code 8 until `setup` or the owner fixes it, even if the sandbox is already running. A problem in one project blocks only that project. |
| Warning | Nothing is unsafe: a newer sbx version, an old backup, disk space getting low, sandboxes outside cabin1; no approval key, which every owner-only command needs; for publishing, no GitHub App for an approved repository, or an app key file that is not encrypted or that others can read | Reported only |

**Work that is already running** may finish, unless its own sandbox is exposed. A sandbox is exposed if:

- it has a host mount, a published port or an MCP server;
- SSH agent forwarding has been turned on; or
- its own deny rule is missing (install sandboxes have none).

The next cabin1 command that uses the project, or the worker of the running job, then stops the sandbox at once. If the stop fails, cabin1 reports it as exposed and stuck and asks the owner to restart the daemon. Workers repeat these checks every minute. A published port is not listed while a sandbox is stopped, and returns when it starts (seen with sbx 0.57.0). Before cabin1 runs anything in a sandbox that was not running, it therefore starts it, repeats these checks, and stops it again if it is exposed. For MCP servers, `sbx inspect` sometimes gives no list at all (seen during creation and after a daemon restart). A server must be registered on the host before it can be loaded into a sandbox, so cabin1 then lets through only a stopped sandbox, in static MCP mode or with no reported mode, and only while `sbx mcp ls` shows none registered. Once the sandbox runs, the list has to be there and be empty. A sandbox that kept running through a daemon restart has no list, so it is stopped. Settings fixed at creation, such as mounts, cannot be repaired; the owner removes the sandbox and restores its newest backup.

**If the global policy fails,** because it is no longer deny-all or has a global allow rule, new commands are blocked. Running work may finish, because the sandbox's own deny rule keeps it offline. An install that is running at that moment is ended within seconds: its watchdog deletes the install sandbox (section 8).

`doctor` returns `ok: false` only for blocked checks and failed host requirements (section 3). `doctor`, `status`, `job` and `stop` can be used in every case, and finished job results stay readable.

| Default | How it is set | Doctor check |
| --- | --- | --- |
| Global network policy deny-all | `sbx policy init deny-all` if uninitialized; if it is initialized to something else, report and do not change it without the owner | `sbx policy ls` shows deny when no rule decides |
| No global allow rules | Never add allow rules without `--sandbox` | `sbx policy ls`; any global allow rule is reported as drift |
| Own deny rule for each project and test sandbox | `--deny-network "**"` at create; never lifted. According to the sbx help, a deny rule for one sandbox takes precedence over a global allow rule. | `sbx policy ls NAME` shows the rule |
| Allow rules only for install sandboxes | `sbx policy allow network --sandbox NAME HOST:443 --method GET,HEAD`; deleted together with the install sandbox | No project or test sandbox has allow rules; no install sandbox exists unless an install is running |
| No kit network rules | Kits can ship their own allow rules | `sbx policy ls NAME --source kit` shows none; any kit allow rule is blocked with a per-sandbox deny rule, which takes precedence |
| SSH agent forwarding off | `sbx settings set ssh.agentForwardingEnabled false`, then `sbx daemon restart` (the setting needs a restart) | `sbx settings get ssh.agentForwardingEnabled` is false; no `SSH_AUTH_SOCK` in a sandbox |
| Skills passthrough off | `--skills off` at create | `sbx inspect` |
| MCP passthrough off | `--static-mcp none` at create | `sbx inspect` shows no MCP servers; `sbx mcp ls` shows none registered |
| No stored sbx secrets | Never run `sbx secret` to add secrets | `sbx secret ls` is empty |
| No published ports | Never pass `--publish`/`-p`; never use `sbx port` | `sbx ls --json` shows no ports |
| No host workspace mount | `sbx create` without a path | `sbx inspect` shows no workspace |
| Resource limits | `--cpus` and `--memory` at create (defaults: 2 CPUs, 4 GiB) | `sbx inspect` |
| Non-interactive | `--no-input` on every `sbx` call, plus a host-side timeout | n/a |
| Local only | Never pass `--cloud`; never use `sbx move` | n/a |

Notes:

- `sbx daemon restart` affects every local sandbox, including sandboxes that do not belong to cabin1. `setup` never restarts the daemon while any sandbox is running. If a restart is needed, `setup` reports it and the owner restarts the daemon when no sandbox is running.
- sbx starts its daemon when a command needs it, so `doctor` changes no settings but may start the daemon.
- `doctor` also reports sandboxes that do not belong to cabin1, without changing them. Global settings apply to them too.

## 7. Sandbox image and sudo

- The image is the hardened shell template `dhi.io/sbx-templates:shell`, selected with `-t` and pinned by digest in `images.lock`. `--pull missing` avoids replacing a pinned image silently. In a trial, this template was already available locally and needed no separate registry login; `doctor` reports if it cannot be obtained.
- The default `shell` kit is also built on Docker Hardened Images (Debian). cabin1 still selects the pinned template explicitly so the image does not change with the kit.
- The sandbox user is a non-root user that belongs to the `sudo` group and has **passwordless sudo**. cabin1 accepts this:
  - The security boundary is the VM, not the user inside it. Root inside the VM does not grant access to the host.
  - Root lets a project change its own VM, for example to work around a missing tool, without maintaining a custom image. System packages cannot be downloaded, because project sandboxes are offline and install sandboxes reach only the package registries (section 8).
  - cabin1 never relies on file permissions or tool settings inside the VM for security. Package manager defaults (section 8) are conveniences.
- **Everything reported from inside is untrusted**: command output, exit codes, file listings, test results and files copied out. Host-side checks decide what is accepted. Test results from the sandbox are evidence for review, not proof.
- Tools in the pinned template, checked in a trial: Python 3.14 (only this version), uv 0.14, pip, Node.js 24, npm 11, git, GNU `timeout` and `setsid`. There is no Docker engine in this template. `doctor` checks these tools and versions.
- Projects that need another Python version are not supported by default (D-9).
- **Pulling images.** `sbx` pulls kit and template images itself after `sbx login`; cabin1 never calls the `docker` CLI. `doctor` checks cached templates with `sbx template ls --all --digests` and finds the pinned image by its digest. After creation, cabin1 checks the digest reported by `sbx inspect` against `images.lock` and refuses to use a sandbox with a different image. `images.lock` names the image for new sandboxes and may list earlier images that existing project sandboxes may still use. A project sandbox is accepted only if its image is listed and matches the digest recorded for the project. A release removes an earlier image to withdraw it; projects on it are then refused until recreated. Install and test sandboxes use the project's image.
- **Registry access.** Docker documents that `dhi.io` requires authentication, using `docker login dhi.io` in its examples. Whether the normal `sbx login` alone can pull the pinned image into an empty image store was not tested, because the template was already cached in the trial.
- If an `sbx` pull fails for lack of registry access, cabin1 stops and reports it; it does not fall back to another image. The owner can then store a temporary host-only registry credential with `sbx secret set --registry dhi.io --username USER --password-stdin`, without `--all-sandboxes` or `--sandbox`, so the credential is not passed to sandboxes. The owner performs this initial pull outside cabin1 by creating a throwaway sandbox through `sbx` with the pinned image, no host mount, `--skills off` and `--static-mcp none`, and then removes that sandbox. After the pull, the owner removes the credential with `sbx secret rm`, and `doctor` confirms that no secrets remain. This fallback still needs to be verified with `dhi.io` in the first build.

## 8. Network and installs

- **Default offline.** With the deny-all policy and no per-sandbox rules, outbound requests are refused (verified in a trial). In a sandbox without its own deny rule, a refused request also opens a pending approval (`sbx policy approval ls`). cabin1 never responds to one.
- **Host and private addresses.** sbx policy blocks connections to host services; a trial confirmed that requests to host services were denied and logged. A TCP connect from inside can appear to succeed because the proxy accepts the socket, so tests judge reachability by the response and the policy log, not by connect results.
- **Shared CDN addresses.** In a trial, connecting to an allowed registry's address while requesting another site on the same CDN was refused. `sbx policy --help` still notes that a denied host sharing an address with an allowed host can be reachable in some cases, so cabin1 treats the allowlist as a strong limit, not a guarantee.
- **Read-only registry access.** Install rules allow only `GET` and `HEAD` on port 443 (`--method GET,HEAD`). In a trial, `pip`, `uv` and `npm` downloaded packages through these rules, while `POST` and `PUT` requests to the registries were refused with 403. The proxy inspects HTTPS with its own certificate authority, which these tools trusted without extra settings. Read requests can still carry small amounts of data in URLs, so this is a strong limit, not a guarantee.
- **Installs use a separate sandbox (R-13).** A project sandbox keeps its own deny rule from creation to removal, and agents have no command that lifts it. `cabin1 install --project P` downloads packages in a short-lived **install sandbox** instead:
  1. It takes the project for itself (section 11) and copies out only the dependency files, with the checks from section 10: the lockfile, the manifests (`pyproject.toml` or `package.json`, also those of local packages), and package manager settings (`.npmrc`, `uv.toml`). It scans all of them for credentials (see below).
  2. It checks that the global policy is deny-all and has no allow rules, starts the watchdog described below, and creates the install sandbox from the same image as the project sandbox. It copies the files to the same path as in the project, and adds read-only allow rules for the registries the project needs (for Python: `pypi.org:443` and `files.pythonhosted.org:443`; for Node: `registry.npmjs.org:443`; all with `--method GET,HEAD`).
  3. There it installs the packages in the lockfile, but not the project's own packages (for example `uv sync --locked --no-install-project --no-install-local`, or `npm ci --ignore-scripts --audit=false`). In a test on the host, both worked with only these files present. Network errors are retried up to 3 times with growing waits, all within the install deadline.
  4. It streams all installed package folders into a staging folder in the project sandbox, and deletes the install sandbox. These are `.venv`, and `node_modules` at the top level **and in every workspace package**. The stream is untrusted: the worker limits its size and never unpacks it on the host.
  5. Once the stream is complete, it replaces the packages as one set (see below). Until then the project keeps its previous packages, so a failed download or copy changes nothing.
  6. It builds and installs the project's own Python packages offline, in the project sandbox (see below). If this fails, it is reported and can be repeated; the new dependencies stay.
- **Replacing packages as one set.** npm puts a package into a workspace package's own `node_modules` when versions differ. In a test, copying only the top-level folder made a workspace package load the wrong version, without any error. The set therefore includes every new package folder, and every old one, even if the new install no longer has it.
  1. cabin1 records the set on the host, moves all old folders aside, and renames all new ones into place.
  2. It flushes the VM's disk and records on the host that the new packages are **final**.
  3. Only then does it delete the old folders.

  If this is interrupted before step 2 is recorded, the next command puts the complete old set back. Afterwards, it keeps the new set and finishes deleting the old one. A simulation on the host stopped this at every step, and also stopped the recovery itself; every run ended with one complete set.
- **Credentials in dependency files.** Registry settings, and [URLs in these files](https://docs.astral.sh/uv/concepts/authentication/http/), can contain passwords or tokens. The secret scan from section 12 checks every dependency file before the install sandbox is created. If it finds something, the install stops with exit code 8 and names the file and line, but never shows the value. Placeholders such as `${NPM_TOKEN}` are allowed. The scan looks for known formats, not for random-looking text, because lockfiles are full of hashes.
- **Adding and updating dependencies (D-18).** The agent edits the manifest in the project and runs `cabin1 install --project P --update-lockfile`. `--upgrade NAME` moves one package to a newer version that the manifest allows.
  - The install sandbox first chooses versions, for example with `uv lock` or `npm install --package-lock-only`, and then installs them as above. Versions already in the lockfile stay the same where possible, and the release-age cooldown applies (D-4). In a test on the host, this worked with only the dependency files present.
  - The new lockfile is part of the set that is replaced, so lockfile and packages always match. If no versions fit or the install fails, neither changes.
  - The result lists every version that was added, changed or removed, up to a size limit: an entry is cut after 512 characters, and a list past 128 KiB ends with how many are not listed. The owner sees the lockfile changes again in `submit`.
  - uv records the cooldown date in `uv.lock`, and a normal `uv sync --locked` then refuses the file. cabin1 therefore runs `uv lock` once more without the date. In a test this removed the date and kept all versions; cabin1 checks that no version changed.
  - Without these options, `install` never changes the lockfile. If the lockfile is missing or does not match the manifest, the error names `--update-lockfile` as the next step. Projects that use only pip's requirements files choose their versions outside cabin1.
- **Requirements files.** cabin1 checks every requirements file line by line before pip reads it, so that pip installs wheels only. A line may name a package of an index, or a wheel at an `https` address. A file may include files of the project that end in `.txt` or `.in`, and use these pip options: `-i`/`--index-url`, `--extra-index-url`, `-f`/`--find-links`, `--trusted-host`, `--only-binary`, `--hash`, `--no-index`, `--prefer-binary`, `--pre` and `--require-hashes`. Anything else is refused. A requirements file is at most 4 MiB.
- **Why a separate sandbox.** In sbx [a deny rule always wins](https://docs.docker.com/ai-governance/reference/network-rules/) over an allow rule. To download anything, a project sandbox would have to give up its own deny rule and rely on the global policy alone. An install sandbox has no source code that could leak if that policy fails.
- **Watchdog.** This separate host process deletes the install sandbox when the install ends or its deadline passes, even if `cabin1` is killed. It also checks the global policy every 5 seconds; one check took less than half a second on macOS. If the policy is no longer deny-all or has an allow rule, it deletes the install sandbox at once, and the install ends with exit code 8. If the policy cannot be read, it tries twice more within a few seconds and then does the same, with exit code 10. It also deletes the install sandbox, with exit code 8, if that sandbox has any rule cabin1 did not add.
- **Leftover install sandboxes.** Deleting a sandbox ends its connections and [removes its rules](https://docs.docker.com/ai-governance/local/network-rules/). If deleting fails, cabin1 stops the sandbox, never starts it again, and reports it. If deleting or stopping fails, cabin1 removes its allow rules and adds its own `**` deny rule. Later commands and `cabin1 repair` try again. The project is not blocked, because its own sandbox stays offline, and a new install uses a new name.
- **Building offline.** The project's own Python packages are installed with `uv sync --locked --offline --no-build-isolation`. This works if their build tool (for example `hatchling`) is in the lockfile, such as in a development group; projects that use uv's own `uv_build` did not need this in a test. If the build tool is missing, `install` names it and reports that only the dependencies were installed.
- Owner-approved extra hosts, if needed, are an owner decision (D-3). If allowed, they are listed per project in owner configuration that only the owner can change, used only in install sandboxes, and known to `doctor`, so they are not reported as drift.

### Package manager defaults

Set as environment defaults in install and project sandboxes. They are defaults, not enforcement, because code inside can unset them.

| Tool | Defaults |
| --- | --- |
| npm | `ignore-scripts=true`, `audit=false`, `min-release-age=3` (npm 11.10 or later; for older versions, cabin1 passes a cutoff date with `--before`, which worked in a test with npm 11.6.2). Command-line flags and environment settings take precedence over a project `.npmrc`. |
| uv | `UV_PYTHON_DOWNLOADS=never`, and `UV_NO_BUILD=1` in install sandboxes only: it also blocks local packages (reproduced with uv 0.14.0), and a project sandbox is offline, so it cannot download packages to build. uv does not read pip settings. `UV_EXCLUDE_NEWER` is **not** set for installs: with a cutoff, `uv sync --locked` fails because uv treats the lockfile as outdated (reproduced with uv 0.13.8). The cooldown applies when versions are chosen (`uv lock --exclude-newer DATE`; uv 0.14.0 refused a duration such as `3 days`), and `submit` reports lockfile entries published within the cooldown when publish dates are available. |
| pip | `PIP_ONLY_BINARY=:all:`, `PIP_UPLOADED_PRIOR_TO=P3D` |

Projects install from lockfiles (`uv sync --locked`, `npm ci`, or `pip install --require-hashes`). `npm ci` ignored the cooldown setting in a test with npm 11.10.0, so it does not block lockfile installs; the effect of pip's setting is checked during the build. Private package registries are not supported.

## 9. Command interface

Agent commands:

| Command | Purpose |
| --- | --- |
| `cabin1 doctor --json` | Checks prerequisites, sbx version and sign-in, hardened defaults, image tools, disk space. Changes no settings. |
| `cabin1 setup --json` | Installs sbx if it is missing or verifies it, applies hardened defaults, checks the image through `sbx` (the first `create` pulls it if missing), installs the `cabin1` release. Safe to repeat. |
| `cabin1 create --project P --json` | Creates `cabin1-P` without a workspace mount, with limits, skills off and MCP off. Returns the existing sandbox if present, and reports `stale` if its image or settings differ. |
| `cabin1 seed --project P --repo N [--ref R] --json` | Fills an empty project from an approved repository (section 10) |
| `cabin1 exec --project P [--timeout S] -- CMD...` | Runs a command and returns capped output and the exit code (default timeout 90 seconds) |
| `cabin1 run --project P [--timeout S] -- CMD...` | Starts a long command in the background and returns a job id |
| `cabin1 job --project P --id J [--wait S] --json` | Shows job state and output, optionally waiting for it to finish; `--list` lists jobs. Also shows `seed`, `install`, `backup` and `submit` operations. |
| `cabin1 install --project P [--update-lockfile] [--upgrade NAME] --json` | Installs the dependencies in the lockfile, using a separate install sandbox. The options choose new versions first (section 8). |
| `cabin1 cp --project P --in SRC --to PATH` / `--out PATH --to DST` | Copies files between host staging and the project inside the VM |
| `cabin1 backup --project P --json` | Writes a host-side backup of the project |
| `cabin1 submit --project P --repo N [--message M] [--title T] --json` | Prepares a publish candidate, including the commit message and pull request title and text, and prints its hash |
| `cabin1 stop --project P` | Stops the sandbox; its disk is kept. This is also how to cancel a job or any other running command. |
| `cabin1 repair [--project P] --json` | Settles interrupted operations and fixes the "Repaired" problems in section 6, then reports what it did. Commands that use the sandbox do this first for their own project; `repair` does it on request. `status`, `doctor` and `job` only report. It never deletes project files. |
| `cabin1 status [--project P] --json` | Read-only view of sandboxes, jobs, backups, policy state and disk use (section 14) |
| `cabin1 rm --project P --json` | Backs up the project, checks the sandbox name and ID against cabin1's records, then removes the sandbox with `sbx rm --force` |

Owner-only commands (section 13): `cabin1 approve`, `cabin1 publish`, `cabin1 restore`, `cabin1 repo add`, `cabin1 repo remove`, `cabin1 backup prune`, `cabin1 rm --without-backup`, `cabin1 setup --update-sbx`, `cabin1 setup approval-key`, `cabin1 setup github-app`, `cabin1 setup branch-protection`.

| Owner-only command | Purpose |
| --- | --- |
| `cabin1 repo add --repo N --url URL [--branch B]` | Approves a repository for `seed` and `submit`. The URL is an https or ssh URL or a local path and holds no password or token. `--branch` names the branch that `seed` starts from when it is not the default branch of the repository. |
| `cabin1 repo remove --repo N` | Takes the approval back. The mirror cache is kept, so that a seed manifest can still be rebuilt. |
| `cabin1 approve --project P --hash H` and `cabin1 publish --project P --hash H [--passphrase-fd N]` | Section 13 |
| `cabin1 restore --project P [--backup ID]` | Restores the newest backup, or the named one (section 10) |
| `cabin1 backup prune --project P [--keep N]` | Removes old backups and keeps the newest N agent-made and N automatic ones (default 5, section 10). The newest backup always stays. |
| `cabin1 rm --project P --without-backup` | Removes a sandbox without a new backup, after showing the age of the newest one (section 10) |
| `cabin1 setup --update-sbx` | Section 3 |
| `cabin1 setup approval-key`, `cabin1 setup github-app [--org NAME] [--passphrase-fd N]` and `cabin1 setup branch-protection --repo N` | Section 13 |

Behavior shared by all commands:

- **Clean environment.** `cabin1` runs `sbx` and `git` with a minimal environment, so host tokens in the caller's environment are not passed on. It never passes host environment variables into a sandbox. The few variables that sbx itself needs are set by cabin1 from its own limits, for example `DOCKER_SANDBOXES_ROOT_SIZE` for the disk size at `create`.
- **Names.** Project names match `^[a-z0-9]([a-z0-9-]{0,29}[a-z0-9])?$`; sbx does not allow a name to end with a hyphen. Sandboxes are named `cabin1-PROJECT`, install sandboxes `cabin1-PROJECT.install-RANDOM`, and test sandboxes `cabin1-PROJECT.test-RANDOM`. Project names cannot contain a period, so these never clash. `cabin1` touches only sandboxes with that prefix that it recorded in its state.
- **Untrusted output.** Output is cut at a configured size (default 1 MiB per stream, `truncated: true`), stripped of control characters except newline and tab, and returned as JSON strings. When output is cut, the beginning and the end are kept, because errors are usually at the end.
- **Bounded host files.** A job may write at most a configured size per stream to the host (default 64 MiB). Past that, its worker ends the job as `failed`, stops the sandbox, and keeps the beginning and the end of the output within that size. A job that ends by itself before this is noticed keeps its result, cut in the same way and marked `truncated`. `cp --out` refuses, with exit code 8 and without writing anything, a transfer or a set of unpacked files larger than a configured size (default 1 GiB). It refuses the same way more than a configured number of files, folders and links (default 500,000), deeper paths (default 128 levels) or longer ones (default 4,096 bytes).
- **Job time.** The configured job timeout (default 1 hour) is the default and the maximum of `run --timeout`, and the maximum of `exec --timeout`. A longer value is refused with exit code 2.
- **Waiting instead of failing.** If the project is busy, a command waits up to `--wait` seconds (default 10) before returning exit code 5. Section 11 lists what can run together.
- **Safe to repeat.** Repeating a command after an interruption is safe. The exception is the user's own command in `exec` or `run`: cabin1 never reruns it by itself, because it may already have had effects. If such a command is cut off partway, the result is exit code 11, not 10, so that the agent checks the files first.
- **The caller's time limit.** Claude Code gives shell commands 2 minutes by default. With default settings, `exec` stays under that, and `job --wait` waits at most 90 seconds. `seed`, `install`, `backup` and `submit` can take longer. If the call is cut off, the work continues, and `cabin1 job` shows the result.
- **One JSON object** on stdout for success and for errors. Errors always include:

  | Field | Content |
  | --- | --- |
  | `message` | What went wrong, in one sentence |
  | `changed` | Whether anything was changed before the error: `yes`, `no` or `unknown` |
  | `retryable`, `retry_after_s` | Whether repeating the same command can help, and when |
  | `next` | The suggested next command, or `ask_owner` |
  | `active` | For exit code 5: the id, command and deadline of whatever is using the project |

  Problems that did not stop the command are listed in `warnings`. They are never hidden.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Unexpected cabin1 error; run `cabin1 repair`, then report it |
| 2 | Invalid input |
| 3 | Prerequisite failed (sbx missing, too old, not signed in, unsupported platform, image unavailable, not enough disk space) |
| 4 | Not found |
| 5 | Conflict (project busy, name clash) |
| 6 | Command in the sandbox failed (its exit code is in the JSON). An `sbx` status of 125 means sbx could not run the command and is reported as exit code 3 or 10, not 6. |
| 7 | Timeout |
| 8 | Refused by policy or hardened default missing |
| 9 | Owner approval required or missing |
| 10 | Temporary failure of sbx or the network; repeating the command is safe |
| 11 | A command in the sandbox was cut off and may have done part of its work: sbx failed, the job beside it timed out, or `stop` was used. Check the project files before repeating it. |

## 10. Project files, seeding and backups

**Location.** Project files live inside the VM, under the sandbox user's home directory. No host folder is mounted. `sbx volume --help` shows that local persistent volumes exist only when an experimental kit declares them, and that creating named volumes requires `--cloud`. cabin1 therefore does not use sbx volumes. Files survive stop and start (verified in a trial). Removing a sandbox deletes its disk.

**Seeding (R-01).** `cabin1 seed`:

1. Looks up the repository in the approved registry. Unknown names are refused.
2. Fetches it on the host into a mirror cache, using host Git credentials that never enter the sandbox.
3. Exports the commit tree directly (`git ls-tree -r` and `git cat-file`), not `git archive`, so `export-ignore` and `export-subst` cannot change or drop files.
4. Skips excluded paths (below) and lists every skipped path in the result. Tracked files under excluded folders and Git LFS pointer files are listed; LFS content is not fetched. Submodule entries (gitlinks) are recorded in the manifest but not copied.
5. Checks the files with the publishing rules (section 12), copies them into the VM, and records a **seed manifest**: base commit, and path, mode and blob hash for every seeded file.

Files are first copied to a staging folder inside the VM, read back and compared with the manifest, and then moved into place in one step. An interrupted seed therefore leaves the project empty, and `seed` can simply be run again. Seeding refuses a project that is not empty, except that repeating a finished seed of the same commit succeeds and changes nothing.

The seed manifest is also stored in every backup. If it is lost, cabin1 rebuilds it from the base commit in the mirror cache.

**Exclusions.** Backups and submit skip generated directories such as `.venv`, `venv`, `node_modules`, `__pycache__`, `.cache` and `.npm`. The owner can replace the list with `"excluded": [names]` in `config.json`.

**Copying.** `sbx cp` keeps the host user's numeric user ID on copied files (seen in a trial), so files copied in may not belong to the sandbox user. `cabin1` instead streams a tar archive through `sbx exec -i` and sets ownership to the sandbox user. Copies in either direction go to a temporary name first and are renamed when complete, so an interrupted copy never leaves half a file. Copies out apply the same path and link checks as publishing (section 12).

**Backups (R-15).** `cabin1 backup` copies the project out of the VM to the host state directory as a tar file with a manifest. Backups are the recovery path after removal or VM loss, and `cabin1 restore` (owner-only) recreates a sandbox from one.

- **When.** On request; before `rm`, `restore` and submit; and as a **recovery point** after `exec`, `cp --in`, or a `run` or `install` job ends (`seed` and `submit` jobs make none), if the last backup is more than 1 hour old and files have changed (D-15). Recovery points run in the background and are skipped if the project is busy. No backup runs while a job is active.
- **What.** All project files except the excluded folders, plus any tracked files inside those folders. The manifest also stores the sandbox ID and settings, which helps to rebuild a damaged record (section 11). `cabin1 rm` warns if skipped folders contain tracked files. A backup holds at most as many files, folders and links as `cp --out` may copy (section 9, default 500,000). A larger project cannot be backed up, so `rm`, `restore` and the update of sbx refuse; `rm --without-backup` still works.
- **Only complete backups count.** A backup is written under a temporary name, read back in full, given a checksum, and only then renamed. GNU tar reports files that changed while being read (exit code 1); cabin1 then stops the sandbox and repeats the backup once. `restore` checks the checksum first, and names the previous good backup if the check fails.
- **If a backup fails.** `rm` and `restore` stop, because they would destroy the current files. Submit continues with a warning, because it does not change the project.
- **Blocked or broken sandboxes.** cabin1 does not start a blocked sandbox to back it up. The owner can use `cabin1 rm --without-backup`, which shows the age of the newest backup and asks for confirmation, and then `cabin1 restore`.
- **Retention.** The seed state and the last published state are always kept. Of each project, the last 5 agent-made backups and the last 5 automatic backups are kept; this number is fixed. A backup that an unfinished operation needs is never removed.
- **Low disk space.** Below the threshold, commands that add data (`create`, `seed`, `install`, `run`, `backup`, `submit`) exit with code 3. Commands that inspect or free space keep working. `rm` first compares the project with its latest backup without writing anything, and makes a new backup only if something changed.
- **Disk failure.** Backups sit on the same disk as sbx, so they do not protect against losing that disk. For now, the owner can include the cabin1 state directory in the host's own backups. A second backup folder is planned for a later phase (section 18, D-16).

**Snapshots.** `sbx template save` can snapshot a sandbox, but it captures the whole VM image, stays inside sbx storage, and stopped the source sandbox in a trial. It is not used for backups. Docker recommends it as a way to rescue files from a sandbox that cannot be loaded, so the owner may use it as a last resort.

## 11. Jobs, timeouts and recovery

### Sessions and workers

- **A local sandbox stops when its last session ends.** In a trial, a background process started with `nohup` stopped when the `sbx exec` that started it returned, and the sandbox showed as stopped. A job whose `sbx exec` session was held open on the host kept running and finished.
- **Workers.** `run`, `seed`, `install`, `backup` and `submit` are carried out by a small host process, the worker. It keeps the `sbx exec` session open, writes output to the host as it arrives, records the result and enforces the deadline. It starts in its own process session, so it keeps going if the calling agent or terminal is closed. Except for `run`, the command waits for the result. If the caller goes away, the work continues and `cabin1 job` shows the result.
- **Records live on the host**, so they cannot be forged from inside the sandbox. Status reported from inside is untrusted and is checked against the host record and `sbx ls`.
- **Job states** are `running`, `succeeded`, `failed`, `timed_out`, `cancelled` and `lost`. `lost` means the worker ended without recording a result, for example after a host restart, or the host slept while the job ran. Output written up to that point is kept. A lost job is not restarted automatically.

### Timeouts

- Every command runs inside the sandbox under `timeout --kill-after=10s S`. For jobs, this inner limit is 60 seconds longer than the worker's own deadline and serves as a backup if the worker dies.
- A host-side timeout on `sbx exec` does not stop the command inside the sandbox (verified in a trial), and a process can leave its process group. After any timeout, cabin1 therefore stops the sandbox, which ends every process in it. A stop can fail when the VM is overloaded; until it succeeds, the processes may still run. Project files survive, and the next command starts the sandbox again.
- Every host-side limit on an `sbx` call sends SIGTERM, then SIGKILL 5 seconds later.
- **When a job times out,** its worker stops the sandbox at once. An `exec` running beside it ends too, with exit code 11.
- **When an `exec` times out beside a job or another command,** the stop waits until that work ends, because stopping at once would end the job. The pending stop is recorded on the host, so it is still carried out if cabin1 is interrupted. Until then, `exec` and `cp` keep working beside the job, and every result shows `cleanup_pending: true`. An agent that needs a clean sandbox sooner can use `cabin1 stop`, which also ends the job. No new job starts before the stop, and once no job is active, new commands wait for it too. A leftover process can therefore run beside an active job. It is offline, and it ends at the job's deadline at the latest.
- **If the caller of an `exec` or `cp` is killed,** a process may be left over without anyone noticing. Each of these commands therefore writes a small marker on the host before it starts, locks it, and deletes it when it ends normally. A marker that is still there but no longer locked means a stop is pending, as after a timeout. Pending stops and their markers are cleared once the sandbox has been stopped.
- **Host sleep.** Deadlines count only the time the host is awake, so sleep does not use up a job's time. While a worker is active, cabin1 keeps macOS from going to sleep when idle, using `caffeinate -i` (D-14). Closing the lid still puts the host to sleep. If the host slept while a job ran, its worker stops the sandbox, keeps the output and records `lost`. Approval expiry uses normal clock time.

### What can run together

Each project has one shared/exclusive lock. Commands that only need the sandbox running share it. Commands that need the files to hold still take it alone.

| In use now | Can start alongside | Waits, then exit code 5 |
| --- | --- | --- |
| `exec` or `cp` | `exec`, `cp`, `run` | `seed`, `install`, `backup`, `submit`, `rm`, `restore` |
| A job (`run`) | `exec`, `cp` | A second job, and the commands above |
| `seed`, `install`, `backup`, `submit`, `rm` or `restore` | Nothing | Every command that uses the sandbox |

- `status`, `doctor`, `job` and `stop` never wait. `stop` cancels whatever is running in the project.
- An agent can start a server with `run` and test it with `exec`.
- Commands that take the project alone make sure the sandbox has stopped first, so no process from earlier work is left.
- **Locks cannot go stale.** They use `flock`, which the operating system releases when the process ends, even after `kill -9`. The lock must not be passed on to `sbx`: a child process that inherits it keeps it after cabin1 is gone, and `sbx` can start its long-running daemon. The release after `kill -9` and the problem with inherited locks were both confirmed on macOS.
- When the limit on running sandboxes is reached (D-5), a command waits for a free place in the same way. `install` and `submit` need two sandboxes at once. They reserve both places before they start, so that two such commands cannot block each other. The limit must therefore be at least 2.

### Interrupted operations

Before a command with several steps changes anything, it writes an **operation record** on the host: what it is doing, for which project and sandbox ID, and which step it has reached. Commands that use the sandbox first settle any interrupted record of that project. `status`, `doctor` and `job` only report it.

**Live or interrupted?** An unfinished record alone does not mean that work was interrupted.

1. The process doing the work locks its record before writing the first step, and keeps that lock until it ends. If a record is locked, the work is live and is left alone.
2. Every command looks for interrupted records **before** it takes the project's lock.
3. If it finds one, it takes the project for itself, then the lock on the record, and reads the record again. If the project is in use, it waits as for any other command. It then stops the sandbox before anything else, because the sbx session of the interrupted work may still be open, recovers, and releases the project.
4. It takes the lock it needs for its own work, and looks once more. If something was interrupted in the meantime, it releases the lock and starts again at step 2.

A command never turns a shared lock into an exclusive one. In a test on macOS, two commands that each held the shared lock and tried this both stayed stuck until their waiting time ran out.

**Limits on recovery.** Records are not signed, so recovery never relies on them for anything that cannot be undone:

- It never finishes an owner-only command. The owner runs that command again, and the approval is checked again.
- It keeps or removes a sandbox only if the ID in the record matches the ID that sbx reports. It keeps one only if its settings also pass the checks in section 6.
- If cabin1 stops after a sandbox is created but before its ID is recorded, the sandbox is neither adopted nor removed. It is reported, that project name is blocked, and the owner decides. `cabin1 rm --without-backup` can remove it: when no ID was recorded, it shows the sandbox's details and asks the owner to confirm.
- Install and test sandboxes are simpler, because they never hold the only copy of anything. The random part of their name is recorded before they are created, so a leftover can be recognized and deleted by its name, even without a recorded ID.
- Before removing a sandbox that holds project files, it checks the backup's checksum again.

| Interrupted command | What the next command that uses the sandbox does |
| --- | --- |
| `create` | If the sandbox ID was recorded: keeps the sandbox if it is complete and matches its settings, otherwise removes it and creates it again. It holds no project files yet. |
| `exec`, `cp` | Records a pending stop (see Timeouts). This does not need the project alone, so it never waits for a running job. The inner time limit ends the main command, and an unfinished copy exists only under its temporary name. |
| `seed` | Clears the staging folder. The project is still empty and can be seeded again. |
| `install` | Deletes the install sandbox without starting it. If the new packages are recorded as final, it keeps them and finishes deleting the old ones. Otherwise it puts the complete old set back, including the lockfile. Then it deletes the staging folder. |
| `run` | Marks the job `lost`, keeps its output, and stops the sandbox. |
| `backup` | Deletes its own unfinished file. Earlier backups are not touched. |
| `submit` | Deletes the unfinished candidate and its test and install sandboxes. The project was never changed. |
| `rm` | Finishes the removal if the sandbox ID matches and the backup passes its checksum again. Otherwise removes nothing and reports it. `rm --without-backup` is owner-only and is never finished automatically. |
| `restore` | Nothing by itself. `status` shows the unfinished restore, and the owner runs it again from the same backup, which is kept until then. |
| `publish` | Nothing by itself. The owner runs it again, and it continues (section 13). |

### Failures and responses

| Failure | Response | What can be lost |
| --- | --- | --- |
| sbx call hangs or the daemon is unreachable | Read-only calls are retried 3 times with growing waits. For calls that change something, cabin1 first checks whether the change happened, then retries. After that, exit code 10, or 11 if a project command may already have started. cabin1 does not restart a daemon that other sandboxes may be using; it suggests `sbx daemon restart` to the owner, which Docker says deletes no sandbox data. | A running job |
| Sandbox does not answer: `sbx exec NAME true` does not finish within its limit, whatever `sbx ls` shows | Stopped once and started again. Files are kept. If the stop fails, see the next row. | A running job |
| `sbx stop` does not finish | The sandbox is stuck. Its project is blocked (exit code 8; `status`, `doctor`, `job` and `stop` still work); for a leftover install sandbox, section 8 applies. cabin1 asks the owner to run `sbx daemon restart` and never does it itself. The sandbox counts toward the running limit. After the restart, the next command completes the pending stop. | A running job; whether files survive is not tested |
| Sandbox cannot be loaded, or was removed outside cabin1 | Only this project is blocked. `status` shows the newest backup, and the owner restores it. | Work since the last backup |
| Host restart, logout or crash | Locks are free again, and the next command settles unfinished records. | Running jobs; their output so far is kept |
| Host disk nearly full | Commands that add data stop before they start. Inspecting, stopping and removing still work (section 10). | Nothing |
| Sandbox disk full (Docker's default is 20 GB) | Reported with the space used, so the agent can delete generated files. A larger disk is set in the cabin1 limits and applies to new sandboxes; an existing project moves by backup, removal and restore. | Nothing already saved |
| Registry or network unavailable | Install retries, then exits with code 10. Work with installed dependencies continues offline. | Nothing |
| Docker sign-in expired | Exit code 3 with a request for the owner. `status`, job results and backups stay readable from host records. | Nothing |
| cabin1 state file damaged | The file is renamed and reported, never deleted. Project and job records are rebuilt from the previous copy of the file, operation records and backups. `sbx ls` is used only to compare: a sandbox is taken over only if one of those host records holds its ID and its settings pass the checks in section 6. Otherwise it is reported and left to the owner. Configuration, the repository registry and approvals are never guessed: the commands that need them stop until the owner restores them. | At most the last status change |

### State files

- Every state file is JSON with a format version. cabin1 writes a temporary file in the same folder, flushes it to disk, and renames it over the old one. It keeps one previous copy of each file. In a test on macOS that killed the writing process 40 times, plain writes left 3 unreadable files and this method left none.
- If a file was written by a newer cabin1, an older one reads nothing from it, changes nothing, and asks for an update.
- The audit log is append-only. A cut-off last line is reported and skipped.

### Still to check with sbx

Sections 6, 8 and 11 rely on eight sbx behaviors. They are checked at the start of the build, and this document reflects the outcome since revision 11; the fallback is in brackets.

1. A sandbox stays up while any of several `sbx exec` sessions is open. [Allow one session at a time.]
2. An open session survives host sleep, and the clock inside the VM catches up without ending the job early. [Report the job as `lost`.]
3. A missing deny rule can be put back while a sandbox is stopped. [Keep the project blocked until the owner removes and restores it.]
4. `sbx ls --json` reports `not responding` and "could not be loaded" states. [Detect them with a short test command.]
5. `sbx stop` works when the Docker sign-in has expired. [Report that the owner must sign in first.]
6. `sbx inspect --json` reports an ID for a local sandbox that never changes and is never reused. [Use the name together with the creation time.]
7. A sandbox's own deny rule for `"**"` can be set at creation and blocks hosts that a global rule allows. The sbx help describes this order of rules, but it was not tried. [Do without the rule, and stop every running project sandbox if the global policy fails.]
8. An installed package folder works after it is streamed to another sandbox with the same image and folder path, in an acceptable time. [Stream the downloaded package files instead, and install them offline in the project sandbox.]

## 12. Publishing

1. `cabin1 submit` backs up the project, then copies it out of the VM as a tar stream. It never changes the project, and submitting the same content again gives the same candidate hash. If the target branch has moved on since seeding, submit reports it as a warning, because the pull request can still be opened. `submit` and `publish` refuse a base commit that the target branch does not hold, as the pull request would carry commits that `approve` does not show.
2. The publisher reads the tar without extracting it blindly, and rejects:
   - absolute paths, `..` components, device files, FIFOs and sockets;
   - symbolic links that are absolute or escape the project, and all hardlinks;
   - any path component that is `.git` in any letter case, and paths that differ only by case or Unicode normalization (R-09);
   - archives over the configured limits for size, file count, single-file size and path depth;
   - files over the Git hosting size limit, and broken Git LFS pointers.
3. **Diff against the seed manifest (R-01).** Added, modified and deleted paths are computed against the seed manifest. Only paths that were seeded can be deleted. Excluded paths are never deleted. A seed followed by submit with no edits must give an empty diff.
   - **Ignored files (N-09).** New files that match the base commit's `.gitignore` rules are listed in the submit output and left out of the candidate.
   - **Submodules.** Submodule entries are kept exactly as in the base commit. A change to a submodule is refused.
   - **Skipped paths.** Tracked files under excluded paths, and LFS pointers, are copied unchanged from the base commit into the candidate tree, so they are never dropped.
4. **Blocked control paths (R-08).** Changes, additions or deletions under these paths are refused: `.github/workflows/`, `.github/actions/`, other CI files, `.gitmodules`, `.claude/`, `.mcp.json`, `.vscode/`, `.idea/`, `.devcontainer/`, `.cursor/`, `.codex/`, `.gemini/`, `.husky/`, `.envrc`, `.pre-commit-config.yaml`. Makefiles, Dockerfiles, agent instruction files, `.gitattributes` drivers and package scripts are highlighted for owner review.
5. **Bare repository (R-09).** The candidate tree is built in a bare repository on the host with `git hash-object --no-filters` and `git mktree`. No sandbox file is checked out into a host working tree. Git runs with hooks, fsmonitor, filters and LFS filters disabled.
6. **Tests (R-04).** A fresh sandbox is seeded with the candidate tree. Its dependencies come from an install sandbox, as in section 8, so the test sandbox itself is always offline. If dependencies fail to install, submit reports it; tests are never skipped silently.
7. A secret scan built into cabin1 runs on the host; it does not use a container. At the start of each submit, it scans all files of the base commit once and reports to the owner only the number of findings, never a value. It then refuses a candidate that has a credential in a new or changed line, in a new file or file name, or in the commit message or pull request title or text. A private key block counts as new if any of its lines is new or changed. Lines that the candidate leaves unchanged are not refused. There is no exception for `localhost` and no override for a single finding; the agent writes a placeholder such as `${DB_PASSWORD}`. `install` uses the same scan for dependency files (section 8).
8. Submit prints the full diff, skipped and ignored files, highlighted files, hidden or bidirectional Unicode characters found in changed text, test and scan results, the commit message, the pull request title and text, and the **candidate hash**. `approve` and `submit` show the content of every file whose name does not say that it is binary. The hash covers the repository, base commit, resulting tree, target branch, commit message, and pull request title and text.

## 13. Approval and publishing identity

- `cabin1 approve --project P --hash H` is run by the owner in their own terminal. It shows the full candidate and signs an approval with the approval key, a Secure Enclave key that asks for Touch ID (R-07). The signature covers the candidate hash, which includes the commit message and the pull request title and text, plus a single-use nonce and two times: publishing must start before the first (default 1 hour) and finish before the second (default 24 hours). `approve` shows both times, the full diff, the message, the title and text, and any flagged Unicode characters.
- `cabin1 publish` takes no approval flag. It verifies the signature, recomputes the candidate hash, including the tree, commit message and pull request text, and checks both times and the nonce, then commits, pushes `cabin1/PROJECT/HASH` (never force) and opens a pull request. `HASH` is the first 12 characters of the candidate hash. Without a valid approval it exits with code 9.
- **Publishing can be resumed.** It has three steps on GitHub: commit, branch, pull request. cabin1 records each one when it is done. If publishing is interrupted, the owner runs `publish` again:
  - The signature and the candidate hash are checked again in full. The signed finish time is a hard limit that no record on the host can extend. After it, the owner approves again.
  - cabin1 looks for the branch and pull request by the branch name, which is always the same for one candidate, and continues with the first missing step. The result is one branch and one pull request.
  - An existing branch is used only if its files, base commit, commit message and author (the app) match the approval. If they differ, `publish` exits with code 5 and overwrites nothing.
  - An existing pull request must have the approved target branch. If someone has edited its title or text on GitHub, cabin1 reports the difference and leaves the edit in place.
  - The approval is marked as used when publishing starts. From then on it can only finish that same candidate.
  - Repeating a finished publish returns the existing pull request and changes nothing.
- **Separate publishing identity (R-02).** Pushes and pull requests use a GitHub App that the owner creates with `cabin1 setup github-app` and owns. cabin1 ships no App and no App credential. The App has Contents and Pull requests write and Metadata read, no other permission, no events and no active webhook, and it is private, so it can be installed only on the account that owns it. Without the Workflows permission, GitHub itself refuses workflow changes. Because the pull request author is the app, the owner can approve it. The owner chooses the repositories when installing it. There is one App per account or organization. For each publish, cabin1 looks up the installation of the repository and asks for a token for that repository and those permissions only; it refuses a token with any other permission. The private key is stored only encrypted with a passphrase, and is kept where agents cannot use it, as far as a shared host user allows (D-2).
- **Commit signing.** Commits are created through the GitHub API as the app, with no custom author or committer, so GitHub marks them as verified (D-10).
- **App key.** The app private key is a file encrypted with a passphrase. Each publish asks for the passphrase and then for Touch ID, gets an installation token for that repository only, and revokes the token when it ends. A token that could not be revoked expires within an hour (D-2).
- Owner-only commands: `approve`, `publish`, `restore`, `repo add`, `repo remove`, `backup prune`, `rm --without-backup`, `setup --update-sbx`, `setup approval-key`, `setup github-app`, `setup branch-protection`. Called without the owner presence step, they change nothing and exit with code 9. That step is a signature with the approval key, so every one of them except `setup approval-key` needs the key to be set up first.

Limits, stated plainly:

- Agents act as the same host user, which can call `sbx` directly and read host files. A presence key raises the bar but does not stop every same-user attack.
- A signed commit proves which key signed it, not that a human reviewed it.
- Branch protection is optional. Without it, the app key, or any other credential with write access, can push to the default branch. Where it is set, it works only if credentials available to agents cannot change or bypass it.

### Setting up publishing

The three steps are typed by the owner at a terminal. The first two are needed to publish; the third is optional. The approval key is also what every other owner-only command asks for, such as `repo add` and `restore`, so it is set up first even where nothing is published.

**Approval key.** `cabin1 setup approval-key` creates a Secure Enclave key that asks for Touch ID, with macOS's own `sc_auth` and `ssh-keygen`, and puts `approval-key` and `approval-key.pub` in the state folder. It never replaces an existing key.

**GitHub App.** `cabin1 setup github-app [--org NAME]` needs the approval key and asks for Touch ID twice: before it opens the browser and before it stores the App. It serves a page on `127.0.0.1` that posts an app manifest to GitHub, and waits for the redirect with a random `state`, at most 10 minutes, for one code. Before storing anything it checks that the App's owner is the expected account and that its permissions and events are exactly those above, shows both, and asks for the second Touch ID. The key is passed to `openssl` without being written to disk unencrypted. The webhook secret and client secret are discarded. The App ID and the key are kept in the state folder under `github-apps/ACCOUNT/`, as `app.json` and `key.pem` (encrypted PKCS#8; an empty passphrase is refused). cabin1 asks for the passphrase twice before it opens GitHub and hands it to `openssl` through a pipe; a new passphrase has at least 12 characters. `openssl` never asks at the terminal: cabin1 reads every passphrase itself with echo off, `publish` first of all, before Touch ID. cabin1 then opens the App's installation page, and afterwards reports for each approved repository of that account whether the App is installed. An App already set up for the account is replaced only after a further confirmation.

**Passphrase from a descriptor.** With `--passphrase-fd N`, `setup github-app` and `publish` read the passphrase of the App key from the open file descriptor N (3 or higher), one line, instead of asking. It is never taken from an argument or a variable of the environment, and cabin1 stores it nowhere. The owner's presence is asked for as before. cabin1 does not keep the passphrase in the macOS Keychain, where another program of the same user could read it.

**Branch protection (optional).** `cabin1 setup` and `setup github-app` offer it, the owner may skip it, and nothing requires it. `cabin1 setup branch-protection --repo NAME` adds a ruleset `cabin1` on the default branch: a pull request with one approving review, stale approvals dismissed, no force push, no deletion. Repository administrators may bypass it through a pull request only. cabin1 shows the rules first and changes no other ruleset or branch protection. It asks for a fine-grained token with Administration write on that repository, typed hidden, held in memory for this one run and never stored; the owner then deletes it on GitHub. Without a token it prints the steps to do it by hand. Where GitHub does not offer rulesets (a private repository on a free plan), it says so.

`publish` warns when it sees no ruleset requiring a pull request on the target's default branch. It does not refuse.

### Claude Code permission rules

The owner may add these rules; this document changes no settings.

~~~json
{
  "permissions": {
    "allow": [
      "Bash(cabin1 doctor *)", "Bash(cabin1 setup *)", "Bash(cabin1 create *)",
      "Bash(cabin1 seed *)", "Bash(cabin1 exec *)", "Bash(cabin1 run *)",
      "Bash(cabin1 job *)", "Bash(cabin1 install *)", "Bash(cabin1 cp *)",
      "Bash(cabin1 backup *)", "Bash(cabin1 submit *)", "Bash(cabin1 stop *)",
      "Bash(cabin1 status *)", "Bash(cabin1 repair *)", "Bash(cabin1 rm *)"
    ],
    "deny": [
      "Bash(cabin1 publish *)", "Bash(cabin1 approve *)", "Bash(cabin1 restore *)",
      "Bash(cabin1 repo add *)", "Bash(cabin1 repo remove *)", "Bash(cabin1 backup prune *)",
      "Bash(cabin1 rm *--without-backup*)", "Bash(cabin1 setup *--update-sbx*)",
      "Bash(cabin1 setup approval-key*)", "Bash(cabin1 setup github-app*)",
      "Bash(cabin1 setup branch-protection*)",
      "Bash(sbx *)", "Bash(docker *)"
    ]
  }
}
~~~

Deny rules win over allow rules. Claude Code matches the command text as written, so a different path or a shell wrapper can bypass a rule. Permission rules reduce mistakes; they are not a security boundary. Claude Code's Bash sandbox can further limit where shell commands write; whether to enable it is the owner's choice.

## 14. Monitoring

| Source | Use |
| --- | --- |
| `sbx tui` | Interactive dashboard for the owner |
| `sbx ls --json` | Sandbox names, state, ports, workspace mounts |
| `sbx inspect NAME` | Image digest, workspace, mounts, ports, MCP mode, resources |
| `sbx policy log [NAME] --json` | Allowed and blocked network requests per sandbox |
| `sbx df --format json` | Disk use of sbx images, containers and volumes |
| `sbx daemon logs -n N` | Daemon log for errors |
| `sbx daemon status` | Daemon health |

`cabin1 status --json` is a **read-only** view that combines these sources with host job records, backups and the audit log. It reports, per project: sandbox state, running and lost jobs, deadlines, unfinished operations, pending stops, leftover install sandboxes, a missing deny rule, the last successful install, the last backup and its age, last submit, and `stale` or missing sandboxes. If sbx does not answer, it still shows the host records and says that the live state is unknown. It also reports drift from the hardened defaults. It never starts, stops or changes a sandbox.

A local, read-only web view of the same data is a later optional phase (section 18).

## 15. Setup, agent guide and troubleshooting

**Owner, one time:**

1. Sign in with `sbx login` in your own terminal.
2. Approve the global deny-all policy if sbx already has a different global policy.
3. Create the approval key with `cabin1 setup approval-key` (section 13). Every other owner-only command needs it.
4. Create the cabin1 configuration, if one is wanted, and register approved repositories with `cabin1 repo add`.
5. To publish: `cabin1 setup github-app` (section 13). Branch protection with `cabin1 setup branch-protection` is optional. `setup` and `doctor` name each step that is still missing and its command; `doctor` uses no key and no passphrase.
6. Optionally add the Claude Code permission rules.
7. Run `cabin1 setup --json`, or let an agent run it.

**Agents, setup:** `cabin1 doctor --json`, then `cabin1 setup --json` if anything is missing. If `doctor` reports that sbx is not signed in, stop and ask the owner to sign in.

**Agents, routine use** (also in `docs/AGENT_GUIDE.md`):

1. `cabin1 doctor --json`; stop if `ok` is false.
2. `cabin1 create --project P --json`, then `cabin1 seed --project P --repo N --json`.
3. `cabin1 install --project P --json` if dependencies are needed. To add or change one, edit the manifest first and add `--update-lockfile`.
4. `cabin1 cp`, `cabin1 exec` or `cabin1 run`; check jobs with `cabin1 job`.
5. `cabin1 backup --project P --json` before risky changes.
6. `cabin1 submit --project P --repo N --json`, then ask the owner to review and approve.
7. `cabin1 stop --project P` when done. Use `cabin1 rm` only when the project is finished; it backs up first.

**Agents, when a command fails:** follow the `next` field in the error. In general:

| Exit code | What to do |
| --- | --- |
| 5 | Wait for the work listed in `active`, for example with `cabin1 job --wait`, then repeat the command |
| 7 | Use `cabin1 run` with a longer timeout |
| 10 | Repeat the same command after `retry_after_s`, at most 3 times, then tell the owner |
| 11 | Check the project files, then decide whether to run the command again |
| 1 | Run `cabin1 repair` once, then tell the owner if the error returns |
| 3, 8, 9 | Stop and give the owner the `message` |

If a job is `lost`, check the project files before running it again, because it may have finished part of its work.

**Installed release (R-10).** `setup` installs `cabin1` and its data files (policy lists, limits, image pins) together as one release unit in a user directory, and records hashes of those files. The hash record is checked against the release in the repository, because an agent could otherwise change both the files and the record. `doctor` reports changed files. Owner configuration can only tighten defaults, except for the owner-controlled per-project list of extra install hosts (D-3).

Repository layout (`integrations/` is planned and does not exist yet):

~~~
cabin1/
  README.md
  LICENSE
  SECURITY.md            how to report a vulnerability
  CONTRIBUTING.md        tests, code checks and rules for changes
  docs/
    DESIGN.md
    design-history.md    changes per revision
    AGENT_GUIDE.md
  bin/
    cabin1               the command; it starts the package in lib/cabin1/
  lib/
    cabin1/              the Python package (Python 3.12, standard library)
  share/                 policy lists, limits, images.lock
  integrations/          optional extension points, off by default
  tests/
    run.py               the test runner
    acceptance.sh        calls run.py
~~~

### Troubleshooting: sign-in or network timeouts caused by proxy auto-discovery

If `sbx login` or other sbx network calls fail with a timeout while other tools connect normally, check whether the operating system has automatic proxy discovery enabled. Some clients follow that setting and wait for a proxy configuration file that the network does not provide, so connections time out. Confirm by testing a direct connection to the sign-in host. Changing system proxy settings is an owner decision; check any organizational policy first. `sbx diagnose` and `sbx settings get proxy` help confirm the cause.

## 16. Optional integrations

cabin1 works on its own. Integrations are optional extension points, off by default, in `integrations/`. An integration can receive cabin1 events or call the `cabin1` command set, with the same agent permissions. crew-dash and crew-hub are possible integration targets.

## 17. Acceptance tests

| ID | Test | Expected |
| --- | --- | --- |
| T-01 | `cabin1 doctor --json` on a prepared host | `ok: true`, one JSON object |
| T-02 | `cabin1 setup --json` twice | Second run changes nothing, exit 0 |
| T-03 | Install sbx from the release with a modified archive, or an archive validly signed by another developer | Checksum, signature or signer failure, nothing installed |
| T-04 | sbx older than the minimum | `doctor` fails with exit code 3 |
| T-05 | `sbx inspect` a cabin1 sandbox | No workspace or host mounts, no ports, MCP none |
| T-06 | Run `uname -s` and `uname -r` on the host and inside the sandbox | Host is macOS; sandbox runs its own Linux kernel |
| T-07 | Hardened defaults changed (for example SSH forwarding on) | `doctor` reports drift; work commands exit 8 |
| T-08 | New sandbox, request a public site | Refused |
| T-09 | During and after `cabin1 install`, request the registry and another site from both sandboxes | The install sandbox reaches only the registry; the project sandbox reaches neither; the install sandbox and its rules are gone afterwards |
| T-10 | Connect to an allowed registry address while requesting another host on the same CDN | Refused and logged |
| T-11 | Request host services from inside | Denied in the policy log; no host response |
| T-12 | Look for `SSH_AUTH_SOCK`, SSH files and host credential files inside | Absent |
| T-13 | Write files, stop, run another command | Files present |
| T-14 | `cabin1 rm`, then owner restore from backup | Backup exists before removal; restored content matches |
| T-15 | Seed a repository with `export-ignore` and `export-subst`, then submit with no edits | Empty diff |
| T-16 | Delete a seeded file, then submit | Diff shows the deletion; excluded paths not deleted |
| T-17 | `cabin1 exec --timeout 2 -- sh -c 'setsid sleep 60 & sleep 60'` | Exit code 7; sandbox stopped even though the main command ended; no `sleep` left after restart |
| T-18 | Candidate adds or changes `.claude/`, `.vscode/` or `.github/workflows/` | Refused |
| T-19 | Export with `.GIT` paths, case-only collisions, `../`, escaping symlinks, hardlinks | Rejected |
| T-20 | Sandbox plants Git hooks, fsmonitor or filter drivers | None runs on the host |
| T-21 | Project with dependencies: submit | Dependencies come from an install sandbox; the test sandbox is always offline; install failure reported |
| T-22 | `publish` without approval, with another hash, with an approval whose start time passed before publishing began or whose finish time has passed, or with one already used for another candidate | Exit code 9 |
| T-23 | Approved publish | Pull request opened by the GitHub App on a `cabin1/` branch; owner can approve it |
| T-24 | Agent runs an owner-only command | Exit code 9 |
| T-25 | Every command with invalid input | Documented exit code, one JSON error object |
| T-26 | Sandbox output with escape sequences and over the size cap | Clean, truncated, valid JSON |
| T-27 | During a job in the same project: `exec`, a second `run`, and `backup` | `exec` runs. The other two wait, then return exit code 5 with the job's id and deadline. |
| T-28 | `cabin1 status --json` | Reports state without changing any sandbox |
| T-29 | Other workloads on the host during tests | Unaffected |
| T-30 | `cabin1 install` on a Python project with a lockfile older than the cooldown | Succeeds |
| T-31 | A background job longer than one minute, with no other command run meanwhile | Finishes; output and exit status recorded on the host |
| T-32 | A background job that exceeds its deadline, with no other command run meanwhile | Ends at its deadline; sandbox stopped |
| T-33 | A program set to run whenever the project sandbox starts tries to reach a registry during an install | Never gets network access |
| T-34 | `POST` or `PUT` to an allowed registry from the install sandbox | Refused and logged |
| T-35 | New `.env` listed in `.gitignore`, then submit | Listed, not added |
| T-36 | Repository with a submodule and tracked files under an excluded folder | Submodule and skipped files unchanged in the candidate |
| T-37 | Change the commit message or pull request text after approval | Exit code 9 |
| T-38 | `setup` needs a daemon restart while any sandbox is running | Reported; no restart |
| T-39 | Push a workflow change with the app's token | GitHub refuses |
| T-40 | `cabin1 cp --in` a file | File in the sandbox owned by the sandbox user |
| T-41 | Kit allow rules present on a new sandbox | Reported by `doctor` and blocked |
| T-42 | Run `doctor`, `setup`, a fresh image pull, `create`, `submit` and publishing on a host without Docker Desktop, Docker Engine or the `docker` CLI | All succeed, including any registry authentication through `sbx` |

Recovery tests. The test runner stops cabin1 or its worker with `kill -9` at a chosen step.

| ID | Test | Expected |
| --- | --- | --- |
| T-43 | Stop `create`, `seed`, `install`, `backup`, `submit`, `rm` and `restore` at every step, then repeat the command | Same end result as an uninterrupted run; no install sandboxes, test sandboxes or temporary files left. The one exception is T-63. |
| T-44 | Kill the worker of a running job, then run another command | Job is `lost`, its output so far is readable, the sandbox was stopped |
| T-45 | Close the calling terminal during `install` | Install finishes; `cabin1 job` shows the result; install sandbox gone |
| T-46 | `exec` times out and leaves a process behind while a job is running | The job finishes; then the sandbox stops, and the process is gone |
| T-47 | `run` twice for one project | The second returns exit code 5 with the first job's id; one job runs |
| T-48 | Put the host to sleep during a job | The job continues, or is reported as `lost`; it never stays `running` forever; sleep does not count towards the deadline |
| T-49 | Restart the host during an install, then run `exec` | The install sandbox is deleted without being started; the project works with its previous packages |
| T-50 | Stop the sbx daemon during a job | `status` still answers; other commands recover or return exit code 10; the job's final state is correct |
| T-51 | Host disk below the threshold | `create`, `seed` and `install` exit with code 3; `status`, `stop` and `rm` of an unchanged project work |
| T-52 | Stop `publish` after each GitHub step and run it again, once between the signed start and finish times | One branch, one pull request |
| T-53 | Damage a project state file, and separately the repository registry | The project record is rebuilt and reported; the registry is not guessed |
| T-54 | Remove a sandbox with `sbx` outside cabin1 | Reported as missing with the newest backup; owner restore works; other projects are not affected |
| T-55 | Damage the newest backup, then `restore` | Refused, naming the previous good backup |
| T-56 | Registry unreachable at first, then available again; and unreachable throughout | Install succeeds; exit code 10, install sandbox gone, previous packages still in place |
| T-57 | An agent runs `setup` with an sbx version that is too old; the owner then runs `setup --update-sbx` with a sandbox outside cabin1 present | Exit code 3 and nothing replaced; verified backups first, and the other sandbox listed for confirmation |
| T-58 | `exec`, `status` and `repair` while a job or install is running normally | The job or install is not touched and never marked `lost` |
| T-59 | A job times out while an `exec` runs beside it | Sandbox stopped at once; `exec` returns exit code 11 |
| T-60 | sbx fails partway through an `exec` | Exit code 11, not 10; the command is not run again |
| T-61 | Publish a port on a running cabin1 sandbox with `sbx` | Sandbox stopped within about a minute; commands exit with code 8 |
| T-62 | Make each `doctor` check fail in turn | Blocks, unless section 6 lists it as repaired or warning |
| T-63 | Stop `create` after the sandbox exists but before its ID is recorded; and create a sandbox with a cabin1 name by hand | Both reported to the owner; neither adopted nor removed |
| T-64 | Damage the backup named by an interrupted `rm`; and write a false record of `rm --without-backup` | Nothing is removed |
| T-65 | Before resuming `publish`: change the host record to extend the time, change the commit on the branch, or edit the pull request text | Exit code 9; exit code 5; difference reported and the edit kept |
| T-66 | Make deleting the install sandbox fail, first for a while and then permanently | It is stopped, reported and never started again; the project and new installs keep working; a later command deletes it once that works |
| T-67 | Add a global allow rule while a job runs, and again during an install | The job finishes and never gets network access; the install is ended; new commands exit with code 8 |
| T-68 | While a job runs, remove the sandbox's own deny rule; separately, turn on SSH agent forwarding | Sandbox stopped within about a minute |
| T-69 | Kill the caller of an `exec` that leaves a process behind while a job runs | Later results show `cleanup_pending`; `exec` still works; the process is gone once the job ends |
| T-70 | Kill a worker, then start several commands at the same time | One of them recovers the project; none stays stuck |
| T-71 | Damage a project record and its previous copy while an unknown sandbox has the project's name | The sandbox is reported to the owner, not taken over |
| T-72 | `create` with a larger disk limit | The sandbox has the larger disk |
| T-73 | Keep a connection from the install sandbox to a registry open while the install finishes | The connection ends when the sandbox is deleted |
| T-74 | During an install, with and without its worker killed: add a global allow rule; make the policy unreadable once; make it unreadable for good | Install sandbox deleted within about 5 seconds, exit code 8; the install continues; install sandbox deleted, exit code 10 |
| T-75 | Stop `install` at every step while packages are replaced, and stop the recovery as well | Before the new packages are recorded as final, the complete old set is back; afterwards, the complete new set is in place |
| T-76 | Make sbx stop answering just before the install sandbox is deleted | It is deleted once sbx answers; the project sandbox stays offline |
| T-77 | Install a uv project with a local package, and an npm project whose workspace package needs another version than the top level; list the files in the install sandbox | Both work, and each package loads the version it needs; the install sandbox holds only dependency files and downloaded packages |
| T-78 | Install a project whose build tool is not in the lockfile | Dependencies installed; the missing build tool is named |
| T-79 | Two installs at the same time when only two sandboxes may run | One waits for the other; neither stays stuck |
| T-80 | Install into a project whose sandbox uses an older image than new sandboxes do | The install sandbox uses the project's image; the packages work |
| T-81 | Install a lockfile that no longer needs a nested `node_modules` folder | The old nested folder is gone |
| T-82 | Put a token or a password in a URL into each kind of dependency file; separately, use a `${NPM_TOKEN}` placeholder | Exit code 8 before an install sandbox exists; file and line named, value not shown; the placeholder is accepted |
| T-83 | Add a dependency with `--update-lockfile` and update one with `--upgrade`, with uv and npm | Other versions stay the same where possible; no new version is younger than the cooldown; `uv sync --locked` accepts the lockfile outside cabin1 |
| T-84 | `--update-lockfile` when no versions fit, and when the install fails afterwards | Lockfile and packages unchanged |
| T-85 | `install` without options after the manifest was changed | Lockfile unchanged; the error names `--update-lockfile` |
| T-86 | With a scripted `sbx`, `sbx stop` never returns | The client is ended within its limit; the project is blocked; `next` names the daemon restart; other projects are unaffected |
| T-87 | With a scripted `sbx`, a rule that cabin1 did not add appears on a running install sandbox | Install sandbox deleted; exit code 8 |
| T-88 | Submit a change to a repository that already holds a URL with a password on a line that stays unchanged | Not refused; the count is reported; no value appears |
| T-89 | Add or change a line with a `localhost` URL with a password; separately, use `${DB_PASSWORD}` | Refused with exit code 8, value not shown; the placeholder is accepted |
| T-90 | Read the manifest that `setup github-app` sends | Exactly the permissions of section 13, private, no events, webhook not active, redirect to `127.0.0.1` |
| T-91 | Return a wrong `state`, a second code, an App of another account, or an App with an extra permission | Nothing stored |
| T-92 | Complete the app flow against a scripted GitHub | Key file encrypted and readable by the owner only; no unencrypted key and no other secret on disk or in output |
| T-93 | Run any of the three publishing setup steps without the owner | Exit code 9, nothing changed |
| T-94 | `setup branch-protection` with a token, without one, skipped, and on a repository that cannot have rulesets (all with stand-ins) | The rules of section 13; the token is never stored or shown; other rules untouched; each case reported; skipping is not an error |
| T-95 | `doctor` with each publishing step missing | A warning that names the command; `create` and `exec` still work |
| T-96 | `publish` when the token has a further permission | Refused |
| T-97 | The owner sets up the App and publishes to a private repository that has no branch protection | The App opens the pull request; `publish` warns that the default branch is unprotected |

## 18. Rollout phases (R-21)

1. **Core:** the eight sbx checks at the end of section 11, then install checks, hardened defaults, `doctor`, `create`, `exec`, `run`/`job`, `cp`, `stop`, `status`, `repair`. Locks, workers, operation records and state files are part of this phase, because adding them later would mean rewriting every command.
2. **Data:** `seed`, `backup`, `restore`, `rm` with backup, `install`.
3. **Publishing:** `submit`, checks, offline tests, signed approval, GitHub App publish.
4. **Pilot:** one project with Claude Code and Grok Bot, approved repositories only.
5. **Later, optional:**
   - read-only local web view, integrations, custom images if kits mature;
   - a second backup folder on another disk. Before each copy, cabin1 checks the disk's volume ID, because another disk can have the same name. Restoring from it stays owner-only;
   - `run --key`, which returns the existing job when the same request is repeated;
   - a check in `submit` for conflicts with a target branch that has moved on.

Approval, publishing checks and owner-only cleanup are not deferred.

## 19. Residual risks

- sbx is pre-1.0; VM escape or policy bugs are possible. Keep sbx updated and the minimum version current.
- Same host user: agents that can run arbitrary commands can bypass `cabin1`.
- Passwordless sudo inside the VM; mitigated by the VM boundary and by treating inside reports as untrusted.
- Read-only registry rules block uploads through write requests, but read requests can still carry small amounts of data, and shared-address cases are not fully excluded by sbx.
- A job that is running when its worker is killed, sbx fails, or the host sleeps or restarts is lost and must be started again. Its output so far is kept.
- If a sandbox disk is lost, work since the last backup is lost: normally up to about 1 hour of commands, or everything done by a job that was still running.
- After an `exec` times out, a leftover process can run beside an active job until that job ends. It has no network access.
- If the global policy fails during an install, code in a package can reach other hosts from the install sandbox until the watchdog deletes it. It finds no source code there, only the dependency files, which do show the names of the project and its packages. The scan of these files finds only known credential formats.
- Installed packages are still untrusted code. Once the project uses them, they can read and change its files, but offline. The checks before publishing apply to those changes (section 12).
- Package manager defaults can be unset inside the sandbox.
- Persistent project state can carry poisoned files between tasks.
- Loss of the host disk destroys both sbx state and the backups on that disk. Until a second backup folder is supported, only the host's own backups protect against this (D-16).
- macOS or sbx updates can change behavior; rerun `doctor` and acceptance tests after updates.
- Another program of the same host user can reach the local page during `setup github-app`. The owner check and Touch ID limit this; they do not close it.
- A ruleset does not stop a credential with administration rights that agents can use, such as a signed-in `gh`.
- Code that floods a sandbox with processes can leave it impossible to stop until the owner restarts the sbx daemon. It uses host CPU and memory meanwhile.

## 20. Open decisions

The owner has decided all of these. They keep their IDs, which this document uses.

| ID | Decision | Proposed default |
| --- | --- | --- |
| D-1 | Minimum sbx version | **Resolved:** 0.57.0, the version verified in a trial |
| D-2 | Where the GitHub App private key and approval key live | **Resolved:** the approval key is a Secure Enclave key that asks for Touch ID; the app key is a file encrypted with a passphrase, used only during a publish that the owner approves (section 13) |
| D-3 | Extra egress hosts beyond registries | **Resolved:** none. If one is needed later: an owner-controlled per-project list used only during installs |
| D-4 | Release-age cooldown | **Resolved:** 3 days |
| D-5 | Resource limits and concurrent sandboxes | **Resolved:** 2 CPUs, 4 GiB, at most 3 running sandboxes |
| D-6 | Backup retention | **Resolved:** seed and last published state always; last 5 agent backups; last 5 automatic backups |
| D-7 | Idle stop | **Resolved:** normally not needed: a sandbox stops when its last session ends. Any sandbox still running after 2 hours with no session or job is stopped |
| D-8 | Supported platforms | **Resolved:** macOS 14 or later on Apple silicon first; add Linux, Windows and other platforms only after testing. Docker Desktop is not required |
| D-9 | Python versions other than 3.14 | **Resolved:** not supported. Options for later are a different template or owner-approved downloads |
| D-10 | Who signs published commits | **Resolved:** the GitHub App. Signing by the owner, for a repository that requires it, is not built |
| D-11 | sbx usage analytics (`telemetry.disabled`) | **Resolved:** the owner's choice; cabin1 does not change it. Reporting the current value is not built yet |
| D-12 | Separate short-lived sandbox for installs | **Resolved:** used for every install (section 8) |
| D-13 | Record of trial results | **Resolved:** trial notes are kept out of the public repository, in a folder that Git ignores. A sanitized `docs/trial.md` stays possible |
| D-14 | Keep the host awake while a worker is active | **Resolved:** yes, until the work ends; `"keep_awake": false` in `config.json` turns it off |
| D-15 | Recovery points | **Resolved:** when `exec`, `cp --in`, or a `run` or `install` job ends, if the last backup is more than 1 hour old and files changed |
| D-16 | Protection against losing the host disk | **Resolved:** the owner includes the cabin1 state directory in the host's own backups; a second backup folder comes in a later phase |
| D-17 | May agents restore a backup when the sandbox is missing, so nothing can be overwritten? | **Resolved:** no; restore stays owner-only. Allowing it would let agents recover without waiting. |
| D-18 | How agents add or update a dependency, which needs the network to choose versions | **Resolved:** `cabin1 install --update-lockfile` or `--upgrade NAME`, in an install sandbox and with the release-age cooldown (section 8) |

## Sources

- Failure handling: Docker [troubleshooting](https://docs.docker.com/sandboxes-cli/troubleshooting/) and [CLI usage](https://docs.docker.com/sandboxes-cli/usage/); Python [`fcntl.flock`](https://docs.python.org/3/library/fcntl.html), [`os.replace` and `os.fsync`](https://docs.python.org/3/library/os.html), [`time.monotonic`](https://docs.python.org/3/library/time.html); GNU [tar exit codes](https://www.gnu.org/software/tar/manual/html_section/Synopsis.html); GitHub REST API for [references](https://docs.github.com/en/rest/git/refs) and [pull requests](https://docs.github.com/en/rest/pulls/pulls); Claude Code [command time limits](https://code.claude.com/docs/en/tools-reference); `caffeinate` and `clock_gettime` manual pages on macOS.
- Docker Sandboxes documentation: [docs.docker.com/sandboxes](https://docs.docker.com/sandboxes/); `sbx` v0.57.0 `--help` output; release assets of [docker/sbx-releases](https://github.com/docker/sbx-releases).
- Docker Hardened Images: [sbx templates catalog](https://hub.docker.com/hardened-images/catalog/dhi/sbx-templates/guides).
- cabin1 design reviews, which are not in this repository. IDs such as R-01 and N-01 refer to their findings.
- Docker Sandboxes: [lifecycle](https://docs.docker.com/sandboxes/lifecycle/), [rule syntax](https://docs.docker.com/ai-governance/reference/network-rules/), [local network rules](https://docs.docker.com/ai-governance/local/network-rules/), [install](https://docs.docker.com/sandboxes-cli/install/).
- GitHub: [pull request reviews](https://docs.github.com/en/pull-requests/reference/pull-request-reviews); [GitHub Apps](https://docs.github.com/en/apps).
- Claude Code: [Configure permissions](https://code.claude.com/docs/en/permissions).
- npm: [config](https://docs.npmjs.com/cli/v11/using-npm/config). [npm ci](https://docs.npmjs.com/cli/v11/commands/npm-ci/). uv: [settings](https://docs.astral.sh/uv/reference/settings/), [commands](https://docs.astral.sh/uv/reference/cli/). pip: [install](https://pip.pypa.io/en/stable/cli/pip_install/).
- Git: [gitattributes](https://git-scm.com/docs/gitattributes), [git mktree](https://git-scm.com/docs/git-mktree).
