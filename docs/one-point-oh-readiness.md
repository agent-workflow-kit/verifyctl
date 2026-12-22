# verifyctl: 1.0 readiness (#21)

The record for the first acceptance criterion of #21: **a caller has used it end to end without
interface changes.** No real tool caller exists yet, so the exercise acts as one: a small script,
[`examples/caller/caller.py`](../examples/caller/caller.py), calls `verifyctl` strictly through
its public interface (exit codes, `--json`, `--output FILE`, `schemas/cli/*.json`, the README
section "Calling verifyctl from a tool") and imports nothing from the package.

## Method

- Version under test: `verifyctl` 0.12.4, built from a clean checkout of `origin/main` and
  installed into a private virtual environment (Python 3.12); git 2.56.1; Linux.
- Private `HOME`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME`; git config of user and system replaced
  by `/dev/null`; a user config that enables the two scratch repositories (their `origin` remotes
  are made-up URLs, nothing is fetched).
- Repositories: a single-package one (a committed declaration with a `lite` and a `full` step that
  call a small shell script) and a copy of [`examples/monorepo`](../examples/monorepo/).
- Every result document received was validated against `schemas/cli/` (`run`, `run-dry-run`,
  `last`, `prune`, `validate`, `show-declaration`, `error`) with the `jsonschema` package; every
  `--output` file was compared with the same call's stdout. The caller reads each exit code as the
  README table says and records a discrepancy if the exit code, the `reason`, the schema or the
  agreement of exit code and `result` differs from what is documented.
- The script ran twice from an empty scratch directory (47 calls each): both runs ended with
  **0 discrepancies**. The lines below are from the first run unless stated.

## Observations

Exit code in the table; the caller's reading is the README's.

### (a) Single package and multi-package repository

| Step | Exit | Observation |
|---|---|---|
| `run --tier lite`, repo not enabled in user config | 10 | `not_declared`, `not_enabled`: verified nothing |
| `validate`, `show-declaration` after enabling | 0 | documents match their schemas |
| `run --tier lite --dry-run`, clean tree | 22 | the dry run gives the exit code of the real run |
| `run --tier lite`, clean tree, default base | 22 | `no_changes`: verified nothing |
| `run --tier lite --scope all` | 0 | `pass`, coverage `all` |
| `run --tier lite --base nope` | 2 | error envelope `bad_base` |
| `last --tier lite` / `last --tier full` (never run) | 0 / 10 | the pass; `not_found` envelope |
| monorepo, clean tree | 22 | `no_changes` |
| monorepo, committed change in `libs/core`, `--base main` | 0 | packages `api`, `core`, `web` (dependents selected), coverage `partial` |
| `last --tier lite` after that partial run | 10 | a partial run is never reported |
| monorepo `--scope all`, then `last --tier lite` | 0, 0 | now found |
| monorepo `--tier full --scope all --base main` | 23 | `tier_missing`: no package declares `full`; not a pass |
| monorepo, `FIXTURE_FAIL=api` | 12 | `step_failed` |
| monorepo, `--scope web`, step outlasting its 1 s timeout | 12 | `step_failed` (the step is `timeout`) |
| monorepo, `--scope nope` | 2 | `usage` envelope |

### (b) Several workers in linked worktrees

Three linked worktrees of one repository, each with one committed change, run
`run --tier lite --base <ref> --wait 0 --json --output FILE` at the same time (each check sleeps
2 s).

| Step | Exit | Observation |
|---|---|---|
| a committed worker without `--base` | 22 | `no_changes`: the README warns about exactly this |
| three workers in three trees together | 0, 0, 0 | all three finished in 2.4 s wall time; recorded times overlap: different trees do not block each other |
| a second run in a tree whose run is in progress, `--wait 0` | 20 | `refused`, `busy`: read as "try again later" |
| the same with `--wait 30s` | 0 | waited for the holder (2.3 s), then passed |
| the holding run | 0 | unaffected by the refused and the waiting run |

### (c) A worker breaks a check and fixes it

| Step | Exit | Observation |
|---|---|---|
| commit that makes the check fail | 12 | `fail`, `step_failed`; the log named in `steps[].log` holds the check's message |
| `last --tier lite` on the same branch | 0 | reports the earlier clean pass at an ancestor commit, not the failure: as documented |
| fix committed, run again | 0 | `pass` |

### (d) The lead merges and runs `full`

The lead merges the three branches (real `git merge`), then:

| Step | Exit | Observation |
|---|---|---|
| `last --tier full` before any full run | 10 | no pass: run `full` |
| `run --tier full --scope all --base <ref>` | 0 | `pass`, coverage `all` |
| `last --tier full --json` | 0 | `commit` equals `git rev-parse HEAD`, tree clean: the lead skips a full run |
| after one more commit, `last --tier full --json` | 0 | `commit` differs from `HEAD`: the lead runs `full` again |
| `run --tier full --scope all --base <ref>` | 0 | `pass` |

### (e) A hung step

A step that sleeps 120 s (declared timeout 5 minutes) runs under a caller timeout of 3 s. The
caller sends SIGTERM to the `verifyctl` it started (never SIGKILL) and waits.

| Step | Exit | Observation |
|---|---|---|
| after the caller's timeout and SIGTERM | 12 | `fail`, `interrupted`; the step is `interrupted`, signal 15; the `--output` file exists and equals stdout; the step's process (its pid was written by the step to a file) is gone |
| the next run in that tree | 0 | no `stale_step`, no `busy`: the lock and the step entry were cleaned up |

### (f) JSON and `--output`

All 47 documents of each run validated against their schema, including the error envelopes and
dry runs. Each `--output` file was equal to the stdout of its call, also for error exits (the
envelope). Not exercised here: `--output` after SIGKILL (documented to leave no file).

### (g) Prune after many runs

After 8 more runs (about 24 records in all): `prune --older-than 1s --dry-run` and the real
`prune --older-than 1s` agreed (21 removed, 3 kept: the newest clean pass of each of the three
repo and tier pairs); `last --tier lite` and `last --tier full` still found their passes.

## Not exercised

- `stale_step` and `untrusted_tree` (they need a surviving step or a second user), SIGKILL of
  `verifyctl`, macOS and WSL (#18), a clone with no `origin`, a tree that changes during a run.
  All are covered by the test suite or by other records ([`release-readiness.md`](release-readiness.md)).
- A real tool as the caller: the script is a stand-in. It follows the recommended convention
  literally, so a tool that follows the README should see the same. The maintainer decides whether
  that satisfies the criterion.

## Interface changes needed: none

No discrepancy between the documented interface and the observed behaviour, no code or schema
change, and nothing in the README convention that the caller could not do. Notes that are not
gaps, for whoever writes the first real caller:

- `validate`, `show-declaration`, `last` and `prune` results have no `result` field: read their
  exit code (0, or 10 for no declaration or no pass).
- `last` after a failed run still reports the earlier pass; compare its `commit` with `HEAD`
  before trusting it, as the README says.
- On `pass`, `reason` is `null` (so print it with care).

## Re-running

```sh
python3 examples/caller/caller.py --work /path/to/empty/scratch \
    --verifyctl /path/to/verifyctl --schemas schemas
```

See [`examples/caller/README.md`](../examples/caller/README.md).
