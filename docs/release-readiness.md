# verifyctl: release readiness (0.x)

The record for issue #20. Platform: Linux 5.15 (x86_64), git 2.34.1, Python 3.12 and 3.13. Every
probe ran the real command line (`verifyctl --json ...`) in scratch repositories under a scratch
`HOME`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME`, with the user's and the system's git config
replaced by `/dev/null`. No paths or names of private projects appear here.

## 1. Interface, schemas and behaviour agree

Method: for every command, flag, exit code, `reason` and JSON shape in
[`interface.md`](interface.md), run the real command and check the JSON against `schemas/`
(draft 2020-12, the same loader the tests use) and the exit code against the doc. About 90
invocations (counted roughly): every row of the outcome table (`pass`, `step_failed`, `interrupted`,
`no_declaration`, `not_enabled`, `no_changes`, `tier_missing`, `no_steps`), the dry run of each
(the exit code of the result the real run would give), every usage error (missing, repeated and
bad flag values, `--dry-run` with `--output`, `all` with a package, a bad `--base`, a `--wait`
in hours, `--verbose` with `--quiet`, `--version` with a command, an unknown command or
package, a missing `--config` or `--tree`), a repository outside any working tree, `invalid_config`,
`invalid_declaration` (from `run`, `validate` and `show-declaration`), an unreadable git config,
`busy` with `--wait 0` and `--wait 500ms`, the error envelope in `--output`, `last` (in a tree, with
`--any-branch`, with `--repo`, outside a tree, without a repo id, human form), `prune` (dry run,
real, while a run holds the lock), `log.jsonl` and `record.json` against their schemas, and the
modes of the state directory.

Result: every JSON document validated, and every exit code matched the doc.

| # | Discrepancy | Resolution |
|---|---|---|
| 1 | `show-declaration` prints `reason` (`no_declaration` or `not_enabled`; null with a declaration) and the schema requires it, but the interface did not say so. | Doc fixed ([show-declaration](interface.md#show-declaration)); test added. |
| 2 | The README described locking as not implemented: Status bullet, the exit-20 row, the `lock_wait` comment and the `--wait` row of the commands table. | README updated. |
| 3 | The command table had no mention of what `--wait 0` does. | Added to the commands table. |
| 4 | `plan.md` did not say where 0.x stands. | Updated (Status below). |

No code needed to change: where the behaviour differed from what a reader could assume, the
doc was the incomplete party (1) or out of date (2 to 4). The unreadable-git-config exit change
of #16 (`show-declaration` now exits 1, as `validate` and `run` do) was already in
[Working tree](interface.md#working-tree) and in `design.md`; the README needed no change for it,
as it does not describe that case.

Not exercised against the real command line here. `stale_step` (a step that outlives its
`verifyctl`) and SIGKILL of `verifyctl` are covered only by tests that start the real processes
(`tests/test_run_lock.py`, `tests/test_run_signals.py`). `tests/live/test_live.py` covers the git
hardening against a real git, not these. `untrusted_tree` (a tree owned by another user), macOS
and WSL need a second user or machine and were not exercised.

New tests: `tests/test_conformance.py` runs the outcome table and the exit code of each row
(and of each dry run) end to end, `last` without a repo id, the `show-declaration` reason, the
README's exit-code table against the interface's, and the monorepo example below.

## 2. Use on a single package and on a multi-package repository

### Single package: verifyctl on its own repository, and a smoke test on a second public repository

The declarations are user-config entries, not committed: put the YAML below under `repos:` in
`$XDG_CONFIG_HOME/verifyctl/config.yaml` (a scratch `XDG_CONFIG_HOME` is fine). The repository
needs an `origin` remote of `github.com/agent-workflow-kit/verifyctl` for its repo id, and the
steps need `uv sync` first (for `.venv/bin/...`) and `make`. A committed `.verifyctl.yaml` does
not run unless a user enables the repository ([opt-in model](interface.md#opt-in)), but it would
run for anyone who enables this repository, including on a pull request from someone else, so only
the [examples](../examples/) are committed.

The second repository (`awkit-ci`) is a smoke test with a trivial declaration
(`git ls-files | head -5`). It exercises enable, run, `no_changes`, `tier_missing` and `last`, not
that repository's own checks.

```yaml
repos:
  github.com/agent-workflow-kit/verifyctl:
    declaration:
      version: 1
      lite:
        - {name: ruff, run: [.venv/bin/ruff, check, .]}
        - {name: format, run: [.venv/bin/ruff, format, --check, .]}
        - {name: unit, run: [.venv/bin/pytest, -q, -x, tests/test_duration.py]}
      full:
        - {name: verify, run: [make, verify], timeout: 30m}
  github.com/agent-workflow-kit/awkit-ci:
    declaration:
      version: 1
      lite:
        - {name: tracked-files, run: [sh, -c, "git ls-files | head -5"]}
```

| Command | Exit | Observation |
|---|---|---|
| `run --tier lite --scope all` (own repository) | 12 | `fail`, `step_failed`: `ruff` and `format` failed on a new test file that was not formatted, `unit` passed. The tool caught a real fault of the change under test. |
| `last --tier lite` | 10 | no clean pass: the failed run is not reported. |
| `run --tier lite --scope all` after the fix | 0 | `pass`, coverage `all`. |
| `run --tier full --scope all` (own repository) | 0 | `pass`: `make verify` through `verifyctl` (1985 passed, 1 skipped), also the 3.12 verify of this change. |
| second public repository, `run --tier lite` | 22 | `no_changes` on a clean clone: not a pass, as documented. |
| second public repository, `run --tier lite --scope all` | 0 | `pass`; the log holds the first lines of `git ls-files`. |
| second public repository, `run --tier full --scope all` | 23 | `tier_missing`: the declaration has no `full`. |
| second public repository, `last --tier lite` | 0 | the commit, tier, finish time and run id of the pass. |

### Multi-package: `examples/monorepo`

A committed fixture ([`examples/monorepo/`](../examples/monorepo/)): packages `core`, `api` and
`web` (both depend on `core`) and `docs` (`lite: []`), one repo-wide step, and two environment
knobs (`FIXTURE_FAIL=<package>`, `FIXTURE_SLEEP=<seconds>` against a 1 s step timeout). Copied to
a scratch directory, `git init`, one commit, enabled in a scratch user config.

| Situation | Command | Exit | Observation |
|---|---|---|---|
| clean tree | `run --tier lite` | 22 | `no_changes`, no step ran. |
| change in `libs/core` | `run --tier lite` | 0 | packages `core`, `api`, `web` (dependents selected), `docs` not; repo-wide `config` step ran first; coverage `partial`. |
| change in `services/api` | `run --tier lite` | 0 | packages `api` only (dependents flow one way). |
| change in `docs` only | `run --tier lite` | 0 | `docs` selected; it has nothing to run, only the repo-wide step ran. |
| a file in no package | `run --tier lite --dry-run` | 0 | every package selected; `dry_run: true`, steps listed, nothing ran. |
| `--scope web` with `docs` changed | `run --tier lite --scope web` | 0 | exactly `web`; `scope.uncovered` is `["docs"]`, `uncovered_repo_wide` true, coverage `partial`. |
| committed change, default base | `run --tier lite` | 22 | `no_changes` after a commit: why the doc says to pass `--base`. |
| the same, `--base HEAD~1` | `run --tier lite --base HEAD~1` | 0 | `web` and the repo-wide step; `dirty` false. |
| everything, clean tree | `run --tier lite --scope all` | 0 | coverage `all`. |
| `last` | `last --tier lite` | 0 | the pass above (coverage `all`, clean). |
| `last`, tier never run | `last --tier full` | 10 | `not_found`. |
| tier nothing declares | `run --tier full --scope all` | 23 | `tier_missing`, `missing` lists every package, no step ran. |
| a failing step | `FIXTURE_FAIL=api run --tier lite --scope all` | 12 | `step_failed`; `api` is `fail`, the steps after it still ran and passed. |
| a timeout | `FIXTURE_SLEEP=5 run --tier lite --scope all` | 12 | `web` is `timeout` (1 s), the run is `step_failed`. |
| the lock, two runs | a first run holding the tree, then `run --wait 0` | 20 | `refused` (`busy`), message names the lock. |
| the lock, waiting | a first run holding the tree, then `run --wait 10s` | 0 | waited until the first run ended, then passed. |
| prune | `prune --dry-run`, then `prune --older-than 1s` | 0 | dry run removes nothing; the real prune removes the old runs and keeps the newest clean pass of the repository and tier. The counts depend on the run history. |

### README quick start

Run verbatim (the code block extracted from the README and run with `bash -x`) from a fresh
clone of the repository with the `verifyctl` of that clone on `PATH`: exits 10 (`not_enabled`),
then `validate`, `show-declaration`, the dry run, `run --scope all` (`pass`), `last` and
`prune --dry-run` (`would remove 0 runs, 1 kept`) all behaved as the README says.

### Bugs found

None in the tool. The one failure seen (own repository, row 1 above) was a real formatting fault
in a test file of this change.

## 3. What stays open

- Issue #17 is done on Linux, on git 2.34.1 and 2.56.1 (system package; git 2.54.0 itself was
  not tested). Its human gate, macOS and WSL, is tracked in #18.
- #18: macOS and WSL. On macOS the `stale_step` check is not implemented (an entry is always
  discarded), so it never fires there.
- The released version is recorded on #20 by the release job's coordinator after the merge; this
  document does not guess it.

## 4. What remains for 1.0 (#21)

- A caller used the interface end to end with no interface change:
  [`one-point-oh-readiness.md`](one-point-oh-readiness.md). The criterion is provisionally met
  by an example caller (no real tool caller existed), and the record lists eight open interface
  gaps (G1 to G8); the maintainer decides on them and on whether that is enough.
- #18: macOS and WSL results in [`live-checklist.md`](live-checklist.md), including the rows
  added by #17 and the macOS `stale_step` implementation.
- The maintainer's go-ahead.
- The release: a `feat!` commit and `major_on_zero = true`, neither done yet; the version stays
  0.x until then.
- awkit-docs#107: the interface registry for the frozen interface.
