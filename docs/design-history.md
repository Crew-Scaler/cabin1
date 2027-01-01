---
created: 2026-12-30T05:24:44Z
updated: 2027-01-01T14:03:58Z
---
# Design history

Changes to [DESIGN.md](DESIGN.md) per revision. This file starts with revision 11. Notes on earlier revisions are not in this repository.

## Revision 20, 2027-01-01

Asked for by the owner after a check of the documents against the code. The code already did all of this; no behaviour changed.

| Change | Reason | Sections |
| --- | --- | --- |
| The approval key is named as a Secure Enclave key with Touch ID. Every owner-only command needs it, so it comes before `repo add` in the owner's steps, and Touch ID is a host requirement | The text still offered a FIDO2 key and listed the key as a step of publishing only | 3, 6, 13, 15 |
| The app key is described as built: a file encrypted with a passphrase, and a token that is revoked when the publish ends | The text said that each use of the key needs the owner's presence, and that the token expires | 13 |
| A table of the owner-only commands with their options, among them `repo add --branch` and `backup prune --keep`; the `excluded` key of `config.json` | These were in the code and in no document | 9, 10 |
| The repository layout is the built one, with `lib/cabin1/`, `tests/run.py`, `SECURITY.md` and `CONTRIBUTING.md` | It still said that `AGENT_GUIDE.md` and `tests/acceptance.sh` do not exist | 15 |
| The decisions taken at gate G0 are marked as resolved; D-11 says that reporting the analytics setting is not built | They still read as proposals | 20 |
| Two addresses in the sources follow their redirects | Docker and GitHub moved the pages | Sources |

No new acceptance tests.

## Revision 19, 2027-01-01

Approved by the owner at gate G3, which also accepted revision 18. The code already did this: these points came from the reviews and the build of the Publishing units.

| Change | Reason | Sections |
| --- | --- | --- |
| `submit` and `publish` refuse a base commit that the target branch does not hold | The pull request would carry commits that `approve` does not show | 12 |
| `.codex/` and `.gemini/` are blocked paths | They hold settings of coding agents, as `.claude/` does | 12 |
| `approve` and `submit` show the content of every file whose name does not say it is binary | A NUL byte must not hide a script | 12 |
| `setup github-app` asks for Touch ID twice | Once before it opens the browser, once before it stores the App | 13 |

## Revision 18, 2026-12-31

From the owner's bug report: a passphrase typed before `openssl` had turned echo off was shown.

| Change | Reason | Sections |
| --- | --- | --- |
| cabin1 reads the passphrase itself with echo off and gives it to `openssl` by a descriptor; `publish` asks for it before Touch ID | `openssl` gets no terminal, so nothing can be typed ahead of its prompt | 13 |
| `doctor` lists images with `--all --digests` and finds the pinned one by its digest | Without both, `sbx` shows no digest and no pulled base image | 7 |

## Revision 17, 2026-12-31

Approved by the owner at gate GD-5, with a minimum length of 12 characters.

| Change | Reason | Sections |
| --- | --- | --- |
| `--passphrase-fd N` on `setup github-app` and `publish`; no Keychain storage | A password manager can give a long passphrase; a Keychain item would be readable without the owner | 13 |
| cabin1 asks for a new passphrase before it opens GitHub; it has at least 12 characters; no time limit while it is typed | A time limit ran out after GitHub had made the App, which was then left unused | 13 |

## Revision 16, 2026-12-31

Approved by the owner at gate GD-4, with one change: branch protection is optional.

| Change | Reason | Sections |
| --- | --- | --- |
| The owner creates the GitHub App with `cabin1 setup github-app` and the approval key with `cabin1 setup approval-key` | cabin1 is open source, so publishing cannot depend on an App or on steps of one project | 9, 13, 15 |
| `cabin1 setup branch-protection` is offered and may be skipped; `publish` only warns | Owner decision; a private repository on a free plan cannot have rulesets | 4, 13 |
| Missing publishing setup is a warning | Sandbox commands do not need it | 6 |
| Where the App ID and key are kept, the 12 characters in the branch name, and PKCS#8 keys with a passphrase that is not empty | Found while building `publish` | 13 |

New acceptance tests: T-90 to T-97.

## Revision 15, 2026-12-31

Approved by the owner: the secret scan at gate GD-3, the recovery points at gate G2.

| Change | Reason | Sections |
| --- | --- | --- |
| `submit` refuses a credential only in new or changed lines, new files and file names, and the commit and pull request text. It counts the findings in the base commit and reports only that number | Scanning whole files refused every submit of a repository that already held a line such as a `localhost` URL with a password | 12 |
| `seed` and `submit` jobs make no recovery point | The text said "a command or job"; the build makes none for these two | 10, 20 |

New acceptance tests: T-88 and T-89. The packet of GD-3 calls them T-86 and T-87; those numbers were already taken.

## Revision 14, 2026-12-31

Approved by the owner at gate G2. The text describes what was built in Phase 2.

| Change | Reason | Sections |
| --- | --- | --- |
| Requirements files may hold only listed lines and pip options, at most 4 MiB | Security review: an option could turn off "wheels only", an include could name any file, and a large file could hang the install | 8 |
| The list of changed versions that `install` returns is cut at a size limit | Security review: a lockfile from a sandbox could fill the result and the audit log | 8 |
| The retention of 5 backups is fixed | Design review: it could not be set | 10 |
| A backup holds at most `copy_out_max_entries` entries | Design review: the limit was not in the design | 10 |

No new acceptance tests; unit tests cover the changes.

## Revision 13, 2026-12-30

Asked for by the user after gate G1.

| Change | Reason | Sections |
| --- | --- | --- |
| The data files are in `share/`, no longer in `share/cabin1/` | The repeated folder name added nothing. `lib/cabin1/` stays, as it is the Python package name | 15 |

## Revision 12, 2026-12-30

Approved by the owner's delegate: the first change at gate GD-2. The size limits and the `run --timeout` bound were asked for when S1.6 was resumed. That a running sandbox has to show its MCP server list was asked for after an independent review. The rest, including the bound for `exec --timeout`, came from reviews and tests and was approved at gate G1.

| Change | Reason | Sections |
| --- | --- | --- |
| `images.lock` may list earlier images that existing project sandboxes may still use | With only the current pin, a release with a new image would refuse every existing project, and T-80 could not hold | 7 |
| Job output and copied-out files have a size limit on the host | Both could fill the host disk | 9 |
| `run --timeout` and `exec --timeout` cannot exceed the configured job timeout | Configuration can only tighten limits, but a caller could exceed this one | 9 |
| Exposure is checked again after a sandbox starts | Live test T-61: a published port is hidden while the sandbox is stopped and returns at the next start | 6 |
| Where `sbx inspect` gives no list of MCP servers, only a stopped sandbox is let through, by `sbx mcp ls` and its MCP mode; a running one has to show the list | Host test T-07: after a daemon restart cabin1 refused a stopped sandbox, and so would never start it. An independent review found the first fix wider than needed | 6 |
| `cp --out` limits the number, depth and length of paths, and refuses hostile archive forms | Security review of the Core: a small archive could hang cabin1 or use all host memory | 9 |

No new acceptance tests; unit tests cover the changes.

## Revision 11, 2026-12-30

Changes from the live checks of section 11, run on sbx 0.57.0. Approved by the owner before the build of the Core units.

| Change | Reason | Sections |
| --- | --- | --- |
| A sandbox that does not answer is found with a test command, and host limits on `sbx` calls end with SIGKILL | Check 4 failed: an unresponsive sandbox was still listed as `running`, and a client outlived its time limit | 11 |
| A sandbox that cannot be stopped blocks its project and needs the owner | A flooded sandbox could be neither stopped nor removed until the daemon was restarted | 4, 6, 8, 11, 19 |
| A job that was running while the host slept is `lost` | Check 2 was not run, so its fallback applies. It may be revisited if the check passes later | 11, 19 |
| cabin1 never answers pending network approvals, and deletes an install sandbox that gains a rule | A refused request in a sandbox without its own deny rule opens an approval that can be granted | 8 |

New acceptance tests: T-86 and T-87. New residual risk: a stuck sandbox.
