# Security policy

cabin1 runs code for coding agents in sandboxes and publishes their work only with the
owner's approval. A way around one of its checks is a security problem, and a report
of one is welcome.

## Supported versions

cabin1 is in early development and has no releases yet. Only the newest commit on the
`main` branch is supported. Before you report a problem, please check that it is still
there on `main`.

## How to report a vulnerability

Please do not open a public issue or pull request that describes a vulnerability.

Report it in private on GitHub: open the repository's **Security** tab and choose
**Report a vulnerability**, or go straight to
<https://github.com/Crew-Scaler/cabin1/security/advisories/new>. If GitHub shows no
such form, open an issue that says only that you have a security report, with no
details, and a maintainer will arrange a private channel.

A good report has:

- the commit of cabin1, the versions of `sbx` and macOS, and the model of the Mac;
- the commands that were run and their JSON results;
- what you expected, what happened instead, and what someone could gain from it;
- whether anyone else knows about it.

Leave out real credentials, tokens, keys, user names and host names. Placeholders are
enough.

## What happens next

cabin1 has one main maintainer, so there is no fixed time for an answer. You are told
when the report has been read, whether it is accepted, and when a fix is on `main`.
Please keep the problem private until then. If you wish, the fix names you as the
reporter.

## What counts

These are examples of problems to report in private:

- code in a sandbox reaches host files, host credentials, the SSH agent or the
  network;
- an agent that uses only `cabin1` commands gets an owner-only command to work, or
  gets something approved, published, restored or deleted without the owner's
  Touch ID;
- what `publish` sends to GitHub differs from what `approve` showed;
- `submit` accepts a change to a blocked path, or a credential in a known format;
- output from a sandbox breaks the JSON result, or reaches the terminal as control
  characters;
- `setup` installs an `sbx` archive whose checksum or signer is wrong.

These are known limits, not vulnerabilities. The design lists them under
[Residual risks](docs/DESIGN.md#19-residual-risks) and in
[section 13](docs/DESIGN.md#13-approval-and-publishing-identity):

- cabin1 is a guardrail, not a boundary against an agent that controls the host user.
  Such an agent can call `sbx` directly, read host files or replace cabin1 itself.
- The sandbox user has passwordless `sudo` inside its own VM.
- Read requests to the package registries can carry small amounts of data.
- Claude Code permission rules reduce mistakes; they are not a security boundary.

An idea that makes one of these limits smaller is welcome as a normal issue.

A vulnerability in Docker Sandboxes (`sbx`) or in GitHub itself belongs to Docker or
to GitHub. Please report it to them, and tell the maintainer if cabin1 should work
around it.
