# verifyctl: instructions for Claude sessions

`verifyctl` is a awkit layer 1 primitive: it runs the checks a repository declares and reports
the result. It must work fully standalone (no harness, bus, shared library or other awkit
tool).

**Naming.** Tools have no shared prefix; see design guide §1 naming rules.

## Read first

- `docs/interface.md` is the single normative source; `schemas/` describes the same JSON shapes.
  `docs/design.md` records decisions and `docs/plan.md` the order of work.
- `../awkit-docs/architecture.md` and `../awkit-docs/design-guide.md`: the shared rules.

## Verify

`make verify` (lint, format check, types, tests, markdown) must pass before every commit. CI runs
it on Python 3.12 and 3.13; `uv sync --python 3.12` switches the local environment.

## Layout

`src/verifyctl/`, as in `docs/design.md`, Implementation notes:

| Module | Holds |
|---|---|
| `gateway` | every child process, the clock and signal handlers |
| `cli`, `output`, `errors` | command line (`cli._config_from_environment`: `VERIFYCTL_CONFIG`, the only environment setting, #78), the JSON form of output, the error types |
| `config`, `duration`, `yamlio` | user config, durations, strict YAML (per-repo `log_max_bytes`, `kill_grace`, `extra_drop_env`, `max_parallel`, #79 and #76: use `Config.log_max_bytes_for`, `kill_grace_for`, `drop_env_for`, `max_parallel_for`, never the global fields, where a repository applies) |
| `tree`, `hardgit`, `changes` | working tree and repo id (`tree.identify`: a `clone` binds an entry, derived structurally, #69; a bare repository counts as a clone, #85), hardened git, changed files (`changes.shown_paths`: the bounded `changed_files` text of the result, D42; `Changes.entries`: the changed paths that stand for a directory, #77) |
| `globs`, `select` | `globs`: the `globs` dialect of a package (#77: checking a pattern, the prefix rule, the "could match below an entry" test; text only, never the file system). `select`: changed files to packages (`paths` and `globs`), run order, the dry run's `selection` details, the `units` (dependency cycles as one block, what each waits for) of parallel packages (#76) |
| `runner` | one step: environment, timeout, signals (`Interrupts`, which also counts `--deadline` as a first signal, #60), session, the `step_wrapper` prefix (#58); a hook (#72, `HookRun`, `hook_environment`): the same machinery in `/`, no wrapper, no inherited `VERIFYCTL_*`. A step is a generator (`StepRunner.task`, yielding `Wait`); `run` drives one, and `Loop` drives several from one thread (parallel packages, #76: never a thread per step, `PR_SET_PDEATHSIG` is safe only single-threaded) |
| `declaration`, `declschema` | opt-in and loading of `.verifyctl.yaml`, its shape |
| `describe` | `validate` and `show-declaration` |
| `probe` | `validate --probe` (#75): file-system lookups only (`lstat`, `readlink`, `access`), never open or execute; `PATH` by `runner.search_path`; findings are warnings with at most 100 shown |
| `schemadoc` | `schema`: the JSON Schemas shipped in the package |
| `statedir`, `logs` | private state directories, one step's cleaned and masked log |
| `logtail`, `summary` | `logtail.log_tail`: the bounded, cleaned and masked end of a text (the window is widened while cleaning leaves less than the 64 KiB margin; shared by `run --summary`, and by `decide` #55 and `show-run --log` #64); `summary`: the failure summary object built from it |
| `records`, `recordschema` | run directories, `record.json`, `log.jsonl`, `prune`, clean-pass lookup (`last`), `--output` |
| `showrun` | `show-run` #64: the run id form check, the step selector and the documents; reads through `records.find_run` and `records.read_stored_log` (open without following links), builds the record or the `show-run-log` document with `logtail` |
| `runlist` | `runs` #74: filters, order and the document (tree and label text cleaned as a changed path is); the bounded read-only scan is `records.scan_runs` (at most 2000 run directories, opened without following links, as `show-run`) |
| `labels` | `--label` (#73): the form (`parse`) and the stored, masked form (`masked`); `run` masks with the config's `mask_env`, and `decide` echoes the same form even when no run started |
| `run` | the `run` command: composes the modules above; `max_parallel` above 1 on a `parallel_packages` declaration (#76) runs `_Scheduler` over `Selection.schedule` (`concurrency` in the result only for an opted-in declaration; the serial loop is untouched otherwise); hooks (#72): `pre_run` after the first record, `post_run` as `Outcome.post`, called by `cli` after `--output` and `decide`'s counter, never changing the result |
| `counter`, `decide` | `counter`: the retry counter of `decide` (one file per tree and tier, one `flock` on `counters/`); `decide`: the mapping table and the command, composed on `run.execute` |
| `lock` | the per-tree `flock`, the step entry in the lock file (one entry in place; for a parallel run append-only lines read by `parse_entries`, torn-tolerant, #76), the stale-step check, `prune`'s in-progress question |

## Tests

- Test-first. `tests/conftest.py` gives every test a private `HOME`, XDG dirs and git config,
  and records every child started through the real gateway.
- At teardown the harness kills, and fails the test for, what still runs of: those children,
  what is left in the session of a `new_session` child, pids recorded with `tracker.track_pid`
  and, because pytest is a child subreaper, every other descendant (also after `setsid`).
- That last sweep is off, and the tests that need it are skipped, if at import pytest already
  has a child (`sh -c '... & exec pytest'`), is pid 1 or cannot scan `/proc`: it would kill
  processes no test started.
- Without `/proc` and `prctl` (macOS, #18) only direct children are detected, `track_pid`
  raises, and tests that need either are skipped.
- Start processes in tests through the gateway (or `tests/git_util.py`), so they are recorded.
- Fakes (`tests/fake_gateway.py`) are passed in; nothing patches `subprocess`.
- Golden output: `tests/golden.py`. Schema checks: `tests/schema_util.py`.
- Tests marked `live` need something real and are not part of `make verify` or CI. Run them
  with `make live`; see `docs/live-checklist.md`.

## Rules

- Open source: never add confidential information (company names, hostnames, ticket project
  keys, repo or org names, people's names, local paths, private skills). Check PR titles, bodies
  and comments with `guard text` where the private-content guard is installed.
- Never import sibling repos.
- No upward awareness: never behave differently for a particular caller.
- A change to behaviour changes `docs/interface.md` and `schemas/` in the same pull request, and
  `awkit-docs/interface-registry.md`.
- All process spawning and signalling goes through `src/verifyctl/gateway.py`.
- Never run destructive git commands. Never kill processes by name or pattern; signal only an
  exact pid or a process group this tool or its tests started.
- Minimize dependencies; justify each one in `docs/design.md`.

## Repository workflow

- Work in a git worktree on a branch `<type>/<short-slug>`, never in the main checkout.
- PR titles are Conventional Commit headers; they become the squash commit, the version bump and
  the changelog line. From 1.0 on a breaking change is a `!` title (`feat!:`), and the `!` sets the
  bump (`parse_squash_commits = false`, so a footer is not parsed); the `BREAKING CHANGE:` footer
  in the PR body explains the break. Decided by the schema evolution policy in `docs/interface.md`.
- Never use `--no-verify`. Never hand-edit `CHANGELOG.md` or the version.
- Merge only on the maintainer's instruction, with `awkit-ci`'s `scripts/pr-merge`.
