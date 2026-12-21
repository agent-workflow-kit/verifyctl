# verifyctl: design

[`interface.md`](interface.md) says what `verifyctl` does. This document says why.

## Problem

Lint and test failures surface late, and a full suite is too slow to run on every change.
Callers need one way to ask a repository for its quick or full checks on what changed, and an
answer they can act on without reading the output.

## Settled inputs

- A small separate tool, not only a gate policy or a naming convention.
- Checks protect against accidents, not against a cheating agent. There is no forgery protection.
- A repo declares `lite` and `full` commands, optionally per package with dependencies. Workers
  run `lite` on what changed; a lead's end run covers the packages the item touched; the full
  suite is never an automatic gate.
- The declaration is a committed file or a user-config entry (user config wins); a committed
  file is used only when user config enables the repo.
- The result is `pass`, `fail` or `not_declared`, with commit and dirty state; nothing declared
  has its own non-zero exit.
- Left out: retry counting, merge gating, a gate policy, any dependency on `wtctl`, a harness
  adapter.
- Local only: no forge, network or remote.

## Decisions

| # | Decision | Reason |
|---|---|---|
| D1 | `verifyctl` is a layer 1 primitive with no dependency on another awkit tool. | It only runs `git` and the declared commands. |
| D2 | A tier is a list of named steps, each an object with a `run` argv; there is no string form. | One form to validate; a shell is used only when a step names one. |
| D3 | A single-package repo uses top-level `lite` and `full`; in a multi-package repo they are repo-wide steps. A package cannot name the tree root. | A catch-all package would match every file and so defeat "an unmatched file selects everything". |
| D4 | Package `paths` are component-wise prefixes, without globs. | Enough for directory-shaped packages; a wrong glob silently selects too little. Globs can be added later. |
| D5 | The committed file is read from the working tree, not from the base; a difference from the base is reported. | Enabling a repo already trusts its working tree: a declared `make verify` reads the working tree's `Makefile`, so reading only the declaration from the base protects nothing. A branch that adds a package must run that package's checks. |
| D6 | No changed file gives `not_declared` with reason `no_changes` (exit 10). | A worker that commits and then runs with the default base has checked nothing. An exit 0 would be read as a pass. |
| D7 | A selected package without the tier makes the run `not_declared` (`tier_missing`) after the declared steps have run; `[]` states "nothing to run" explicitly. | A partly checked change must not be a pass, and a docs package still needs a way to say it has no checks. |
| D8 | A file in no package selects every package. | Lockfiles and root config affect everything; the error is towards running more. |
| D9 | An interrupted run is `fail` with reason `interrupted`, exit 12. | Only three results exist, and a caller that branches on exit codes must see "not passed". Shell-style 128+n codes are outside the reserved set. |
| D10 | Committed and staged changes come from comparing `ls-tree` and `ls-files` listings; only unstaged and untracked changes use `git status`. | The hardened recipe requires `--ignore-submodules=all` on `diff` and `status`, which hides a committed submodule pointer (spike G4). Listings need no diff machinery and run nothing. |
| D11 | The tool finds the git dir by reading `.git` and `commondir` itself, and refuses a tree owned by another user. | Git is then only run with explicit `--git-dir`, so a planted `core.worktree` has no effect (spike G5). The ownership check replaces git's `safe.directory`, which explicit paths skip. |
| D12 | A no-remote repo is `local/<name>` with a configured `clone`; matching is by canonical git common dir, and a `local/` entry wins over the remote id. | The same id form as `wtctl` local mode, so one user writes one id for both. The common dir is shared by linked worktrees. A `local/` entry also lets a user enable one clone only. |
| D13 | `--repo` exists only on `last`. | `--repo` on `run` would apply one repo's enable to another tree. |
| D14 | Steps run in their own session; leftovers in the group are stopped when the step ends. | A step then cannot block on a terminal prompt, and a forgotten server does not survive the run (spikes P1 to P4). |
| D15 | Output goes through a pipe into a bounded buffer and is cleaned and masked before anything is written. | No unmasked output reaches disk, and disk use is bounded. The cost: a log appears when its step ends, and is lost if `verifyctl` is killed with SIGKILL. |
| D16 | A clean pass for `last` requires coverage `all`, a clean tree at the start and no tracked change or `HEAD` move during the run. | A commit made while a long suite ran was not the thing tested. |
| D17 | `--output FILE`, not `--result-file`. | The design guide gives `--result-file` a different meaning (a TUI's selection file). |
| D18 | `--tree PATH` selects the working tree. | A lead checks a worker's worktree without changing directory. |
| D19 | Caller environment is inherited by steps, minus `drop_env` and git's repository variables. | Development tools need the user's `PATH`, caches and service settings. An allowlist would make most declarations fail; a user can drop secrets by name. |

## Deviations from the design guide

| Guide | Deviation | Reason |
|---|---|---|
| §3, §6 state | No `state.db`. Each run is a JSON record in its own directory, written atomically; `log.jsonl` is kept. | The only queries are "the newest clean pass of this repo" and "what is old". Files need no migrations, and `prune` removes a record with its logs in one step. |
| §4.3 concurrency | The per-tree lock is a kernel `flock`, not a lease in `state.db`, and a caller that cannot get it exits 20 (`busy`) after a bounded wait instead of 0 "already running". | The kernel releases the lock when the holder dies. `run` is not a periodic command, and a caller must not read "someone else is running" as a result for its own change. |
| §5 repo ids | A repo with no usable remote is `local/<name>` with a `clone` path; a `local/` entry also wins over the remote id. `run`, `validate` and `show-declaration` take no `--repo`. | D12, D13. |
| §6 audit | No `audit.jsonl`, `--actor`, `--decision-id` or `export`. | `verifyctl` takes no external action. |
| §8 hooks | No hooks in 0.x. | No consumer. Pre-run and post-run hooks are a 1.x idea; adding them is additive. |
| §12 repo-controlled input | A file in the repository can choose commands that are run. | The point of the tool, and limited as in [Running repository code](#running-repository-code). |

Not used, so no section applies: credentials (§7), confirmations, pending store and `--yes`
(§4.4), scheduling (`cron`), a model step or skill (§11), a TUI (§10), `reconcile` (nothing
outside the state directory is mirrored).

`verifyctl` reads config under `XDG_CONFIG_HOME` like most tools, although its config selects
commands. The stricter home-only rule of §5 guards against a caller rewriting the config, which
is outside this tool's accident-only threat model.

## Running repository code

The design guide says a tool must never execute untrusted code by default, and architecture
section 13.2 rule 6 says code from other people's pull requests is run only when the user's own
config says so, with the command never taken from the repository. `verifyctl` fits this as
follows.

- Default: nothing runs. Without a user-config entry, any repository is `not_declared`.
- The user, not the repository, makes the decision to run, per repo id.
- With `enabled: true` the user delegates the **choice of command** to the committed file. This
  departs from "never from the repository" and is limited to repos the user names.
- The enable covers whatever is checked out under that id. It is meant for the user's own
  repos and branches. Callers that check out third-party code (review and response tools) must
  not call `verifyctl run` there. `verifyctl` cannot tell whose commit is checked out.
- Loading, validating and showing a declaration never run anything, and neither does the git
  detection (spikes G1 to G3).

This is an accident guard. An agent allowed to run commands can run them without `verifyctl`,
and can edit its config.

## Overlap with other tools that run repository code

| Tool | What it runs | Difference |
|---|---|---|
| `wtctl` bootstrap and per-repo setup scripts | setup and teardown when a worktree is made or removed | prepares a tree; says nothing about whether the code passes. The same opt-in model: a committed file for enabled repos, user config wins. |
| `gatectl` script checks | a configured command that answers allow, deny or escalate | a policy decision on an input document. A later policy could read a `verifyctl` result. |
| `jobsctl` | queued argv jobs | scheduling and supervision; a job can call `verifyctl run`. |
| git hooks, pre-commit managers, CI | checks at commit or push time | tied to git events or a forge. A declaration can call them. |
| Claude Code hooks | commands around a session's tool calls | harness-specific, with no result record. |

## Rejected alternatives

| Alternative | Why not |
|---|---|
| `gatectl` script checks only | Checks live in one user's config, not with the repo; there is no changed-file or package selection, no per-step result or log and no record of the last pass; and it ties running tests to a policy decision. |
| A naming convention only (`make verify-lite`) | Needs every repo to use Make and add targets; cannot select packages or follow dependencies; gives no structured result, log capture, timeout or clean stop; a missing target looks like a failure. |
| Read the declaration from the base commit | See D5. |
| `pass` with an empty package list when nothing changed | See D6. |
| A fourth result value for "nothing to do" | The three results are settled; `reason` carries the distinction. |
| `git diff` for detection | Needs the flag that hides submodule pointers and the diff options the recipe has to guard. |
| Hashing the worktree in Python instead of `git status` | Runs no git code on file content, but re-implements ignore rules and the index cache and is slow on large trees. |
| SQLite state | See the state deviation. |
| Writing step output straight to the log file | Unmasked secrets on disk and no size bound. |
| Globs in package paths | See D4. |
| Command strings run by a shell | Quoting mistakes, and no argv to show or record. |

## Spikes

Run on 2026-12-21 on Linux 5.15, git 2.34.1 (Ubuntu build) and Python 3.13, in scratch
directories with a private `HOME` and `XDG_CONFIG_HOME` and no global or system git config.
macOS, WSL, other git versions and Python 3.12 were not tried.

### Git changed-file detection

A repo was given marker programs as a clean and smudge filter, a process filter,
`core.fsmonitor`, a textconv, an external diff, a pager and hooks in `core.hooksPath` and
`.git/hooks`.

| # | Probe | Result |
|---|---|---|
| G1 | control: plain `git status` and `git diff HEAD` | the clean filter, process filter and fsmonitor ran; in a second repo plain `status` ran `post-index-change` |
| G2 | recipe overrides **without** blanking filters | `status` still ran the clean and process filters, and exited 128 |
| G3 | full recipe with filters blanked and `GIT_OPTIONAL_LOCKS=0`: `status`, `ls-files`, `ls-tree`, `rev-parse`, `merge-base`, `config`, `cat-file` | no marker ran; the index was byte-identical afterwards |
| G4 | a committed gitlink | listed by the `ls-tree` comparison and by plain `diff-tree`; **hidden** by `diff-tree --ignore-submodules=all` |
| G5 | `core.worktree` planted to another directory | explicit `--work-tree` won |
| G6 | a real submodule with a hostile filter inside it | `status --ignore-submodules=all` ran neither its filter nor any hook; plain `status` ran both |
| G7 | deleted, renamed (two entries with `--no-renames`), same-size edit, newline, non-UTF-8 and leading-dash names, ignored file, stat-only change, unborn `HEAD` | all as specified in [Changed files](interface.md#changed-files) |
| G8 | `assume-unchanged` file with new content | not reported (a stated limit) |
| G9 | `~/.config/git/ignore` with the global config disabled | still applied |

### Process groups, timeout and signals

A small runner started each step with `start_new_session`, read one pipe into a bounded tail,
watched for the step's exit with `waitid(..., WNOWAIT)` so the group could be signalled before
the pid was reaped, and signalled only that group.

| # | Probe | Result |
|---|---|---|
| P1 | timeout with children and a grandchild | group SIGTERM; no survivor |
| P2 | step and child ignoring SIGTERM | SIGKILL after the grace; no survivor |
| P3 | step exits, leaving a background child on the pipe | the leftover was stopped; end of output seen at once |
| P4 | 3 MB of output | 4 KiB tail kept, the end intact |
| P5 | SIGINT, SIGTERM, SIGHUP to the runner; a second SIGINT with SIGTERM ignored | group stopped; the second signal killed at once |
| P6 | a child that calls `setsid` | **survived**, and held the pipe until the bounded drain gave up |
| P7 | SIGKILL of the runner | the step **survived** |

P6 and P7 are limits that are documented and not worked around. The two survivors were
stopped by their recorded pids after checking their command lines.

`os.waitid` is not available on macOS before Python 3.13. There the implementation may reap the
step first and then signal the group, accepting a theoretical pid reuse; the macOS check
(issue #18) decides.

## Residual risks

- An enabled repo runs whatever its working tree declares, including on a foreign branch.
- A process that leaves the step's group, or a SIGKILL of `verifyctl`, leaves processes behind.
- Detection can miss changes hidden by `assume-unchanged`, `skip-worktree` or an unstaged
  submodule checkout.
- Masking covers known names and patterns only; a log can still hold a secret.
- A throwaway or second clone of an enabled remote repo is enabled too. A `local/` entry
  narrows an enable to one clone.
- `log.jsonl` and records can be edited by any process of the same user.

## Implementation notes

- Dependencies: `pyyaml` (config and declarations) and `pydantic` (validation), as the design
  guide lists them. Nothing else at run time.
- One gateway module for `git`, step processes, the clock and signals.
- Modules: `tree` (locate the working tree and repo id), `hardgit`, `changes`, `declaration`,
  `select`, `runner`, `logs`, `records`, `lock`, `config`, `cli`.
- The hardened recipe needs a `live` regression test with marker programs, as in G1 to G3.
