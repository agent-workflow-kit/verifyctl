# verifyctl: 1.0 readiness (#21)

**Outcome: the interface is frozen at 1.0 (status stable).** Evidence: the exercise below (55
calls, 0 discrepancies after #48, #49 and #50), live checks on Linux only (git 2.56.1, Python 3.12
and 3.13). macOS and WSL are not verified (#18 is open; the maintainer chose to release without
them). Interface ideas for 1.x, including G4, are on #23. The first criterion was provisional
until the gaps below were settled; the sections below keep the record as written, with the outcomes added.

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
  agreement of exit code and `result` differs from what is documented. The expected exit codes
  and reasons are written into the script by its author from the README table; the "reading" text
  it prints beside each call is informational and asserts nothing. Beyond that, the script asserts
  the specific claims made below (coverage `all`, step statuses, signal 15, prune counts, a
  `last` pass that is an ancestor of `HEAD`, both processes of the hung step gone). Without the
  `jsonschema` package or `--schemas` the script refuses to run unless `--no-schema-check` is
  given, and then says so on its last line.
- The script ran from an empty scratch directory (47 calls): **0 discrepancies**. Two earlier
  independent runs of the first version of the script also gave 47 calls and 0 discrepancies. A
  deliberate mutation (a wrapper that turns exit 12 into 1) was reported as discrepancies.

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
| three workers in three trees together | 0, 0, 0 | all three finished in about 2.5 s wall time; recorded times overlap: different trees do not block each other |
| a second run in a tree whose run is in progress, `--wait 0` | 20 | `refused`, `busy`: read as "try again later" |
| the same with `--wait 30s` | 0 | waited for the holder (about 3 s), then passed |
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
| after the caller's timeout and SIGTERM | 12 | `fail`, `interrupted`; the step is `interrupted`, signal 15; the `--output` file exists and equals stdout; the step's `sh` and its `sleep` child (both pids written by the step to files) are gone |
| the next run in that tree | 0 | no `stale_step`, no `busy`: the lock and the step entry were cleaned up |

### (f) JSON and `--output`

All 47 documents of the run validated against their schema, including the error envelopes and
dry runs. Each `--output` file was equal to the stdout of its call, also for error exits (the
envelope). Not exercised here: `--output` after SIGKILL (documented to leave no file).

### (g) Prune after many runs

After 8 more runs (about 24 records in all): `prune --older-than 1s --dry-run` and the real
`prune --older-than 1s` agreed (21 removed, 3 kept: the newest clean pass of each of the three
repo and tier pairs; the script asserts some removed and exactly 3 kept); `last --tier lite` and `last --tier full` still found their passes.

## Not exercised

- Exit 1 (internal error), `stale_step` and `untrusted_tree` (they need a surviving step or a
  second user), the `interrupted` error envelope (SIGTERM before the first step started, for
  instance while waiting for the lock), SIGKILL of `verifyctl`, macOS and WSL (#18), a clone with
  no `origin`, a tree that changes during a run. Some are covered by the test suite or by other
  records ([`release-readiness.md`](release-readiness.md)).
- A real tool as the caller: the script is a stand-in. It follows the recommended convention
  literally, so a tool that follows the README should see the same. The maintainer decides whether
  that satisfies the criterion.

## Interface gaps found

The first criterion was **provisionally met** when this record was written: no call of the
exercise needed a code or schema change. Reading the interface as a caller and reproducing edge
cases afterwards found the gaps below. None was fixed in the exercise itself: each would add a
field or change behaviour that the schemas and other tools rely on, so each was an **open decision
for the maintainer before the 1.0 freeze**. The Status column gives the outcome (details under
each gap); with it the criterion is met and the maintainer froze the interface. The
README gained clarifications of existing behaviour for G1 (advice), G2, G3, G5 and G8; they change
no behaviour.

| # | Gap | Severity | Status at 1.0 |
|---|---|---|---|
| G1 | `last` does not notice a change of the declaration | high | resolved in #48 |
| G2 | `busy` and `stale_step` carry no structured run id or session | medium | resolved in #50 |
| G3 | exit 12 is also the `interrupted` error envelope, which the README did not describe | medium | documented only |
| G4 | no command reads a record or log by run id | medium | deferred to #23 |
| G5 | `step_failed` covers fail, timeout, error and could-not-stop | low | resolved in #50 |
| G6 | the no-result outcomes differ per command | low | resolved in #50 (decided not to align) |
| G7 | schemas forbid extra properties, with no stated additive-change policy | medium | resolved in #49 |
| G8 | no machine-readable total of the step timeouts | low | resolved in #50 |

**G1.** Reproduced on v0.12.4: record a clean pass, then change the `full` step of the user
config declaration to `exit 1`, or remove the declaration. `last --tier full` still exits 0 with
the old pass, while `run --tier full` reports `not_declared`. The record holds no digest of the
declaration, `last` does not compare one, and `differs_from_base` is null for a user-config
declaration. The caller's rule (`commit` equals `HEAD`, clean tree) cannot see it. Options: a
digest in the record, in `last` and in the schemas, or a documented rule that a declaration edit
invalidates `last` (the README now gives that as advice to callers).

*Resolved in #48:* every record holds `declaration.digest`, and `last` in a tree skips passes
recorded under another declaration (interface.md, Declaration digest). The example caller gained
scenario (d2); its run is 52 calls, 0 discrepancies. #50 added the holder check on `busy`, a step that cannot start (`cause`) and the sizing of timeouts from `time_bound`: 55 calls, 0 discrepancies.

**G2.** The `busy` and `stale_step` envelopes carry only free text (`x-untrusted`), no run id or
session. The README exit-20 row grouped three different cases; it now says to read `error.reason`.

*Resolved in #50:* both envelopes carry `error.details.holder` (`run_id`, `session_id`, `alive`;
design D33).

**G3.** Exit 12 is `fail`, or the error envelope `interrupted` (no result). The README did not
mention the envelope; it now does.

**G4.** A caller that loses a result (SIGKILL of the caller, lost stdout) cannot get it back: no
command reads a record or log by run id. Deferred decision.

**G5.** `step_failed` covers `fail`, `timeout`, `error` and a step that could not be stopped. The
README now says to read `steps[].status`.

*Resolved in #50:* a step has `cause` (`not_started`, `not_stopped` or null); with `status` it is
the whole account (design D34, interface.md, Why a step did not pass).

**G6.** "Nothing to report" differs per command: `last` exits 10 with a `not_found` envelope,
`show-declaration` exits 10 with a result whose source is none, `run` gives a `not_declared`
result. All are documented; a caller must handle each form.

*Resolved in #50 as a decision not to align:* one table in interface.md, No-result outcomes
(design D36).

**G7.** The schemas have `additionalProperties: false` and no policy says whether a 1.x release
may add fields. Any new field would break a strict caller. A policy is needed before the freeze.

*Resolved in #49:* the schema evolution policy in interface.md (Schema evolution), with a
`schema_version` in the error envelope.

**G8.** "Set the caller timeout above the step timeouts" is not a number the caller can read: the
bound is the sum of the step timeouts, plus the lock wait, plus `kill_grace` per stopped step. The
README now spells that out; there is still no machine-readable total.

*Resolved in #50:* `run --dry-run` has `time_bound` with `total_s` (design D35).

Notes that are not gaps, for whoever writes the first real caller:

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
