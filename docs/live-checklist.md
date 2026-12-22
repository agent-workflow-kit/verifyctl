# Live checklist

The `live` tests (`tests/live/test_live.py`) run the real command line (`python -m verifyctl
--json ...`) against real git and real processes. They are not part of `make verify` or CI.
Run them with `make live` (`uv run pytest -m live tests/live -rs`). Each test uses a private
`HOME`, XDG directories and git config under pytest's temporary directory; the harness of
`tests/conftest.py` kills and fails a test that leaves a process behind. A test whose
prerequisite is missing is skipped with the reason (`-rs`).

## What the tests check

| Behaviour | Test |
|---|---|
| Nothing a repository names runs (hooks, `core.hooksPath`, fsmonitor, textconv, external diff, filters, pager, ssh and so on) and the index is untouched, through `validate`, `show-declaration`, `run`, `run --dry-run` and `last` | `test_nothing_the_repository_names_runs` |
| The same with git 2.54+ config-based hooks (`hook.<name>.event` and `.command`) | `test_nothing_runs_for_config_based_hooks` (needs git 2.54) |
| A reftable repository: unborn it passes with a null `commit`; with a commit it passes | `test_a_reftable_repository_works` (needs git 2.45) |
| The hardened git commands write no index and no refs: no persistent file in `.git` changes (every file's bytes and mtime, every directory are equal before and after every command `hardgit.py` can run and after `validate` and `run`, on the files and the reftable backend, with stat-dirty files; a file git creates and removes within one command is not seen); control: a plain `git status` does change it | `test_the_hardened_git_commands_write_no_index_or_refs` |
| A deliberately broken ref gives the same `internal` error on the files and the reftable backend (a garbled loose ref; garbled tables) | `test_a_broken_ref_is_reported_the_same_on_every_ref_backend` |
| A hung step, its children, a child that ignores SIGTERM (and its sleep) are gone after the timeout; a child that handles SIGTERM was sent it (and was then gone) | `test_a_hung_step_and_its_children_are_gone_after_the_timeout` |
| A step process in another process group of the same session is gone after the timeout | `test_a_step_process_in_another_process_group_is_gone_after_the_timeout` |
| The same as the hung step after SIGTERM or SIGINT to `verifyctl`, which records `interrupted` | `test_a_signal_leaves_no_step_process_behind` |
| After SIGKILL of `verifyctl` alone, only the step's own process dies (parent-death SIGTERM); what it started stays running, orphaned; the next run is refused `stale_step` without signalling it, and goes ahead once the orphans are gone | `test_a_killed_verifyctl_leaves_what_its_step_started_running_until_it_is_killed` |
| A real linked worktree has its main checkout's id and runs in its own directory | `test_a_linked_worktree_runs_and_shares_the_id_of_its_checkout` |
| A repository with no remote is refused until a `local/` entry names it | `test_a_repository_without_a_remote_is_refused_until_a_local_entry_names_it` |
| `last` finds a clean full pass, follows ancestry and `--any-branch` | `test_a_clean_full_pass_is_found_by_last` |
| A real secret in step output (named in `mask_env`, a token, a URL password) is masked in the log, the record and the output | `test_a_secret_in_step_output_is_masked_everywhere_it_is_written` |

## Results

| Date | Platform | git | Python | Result |
|---|---|---|---|---|
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.12.8 | 8 passed, 2 skipped (git 2.54 hooks, reftable) |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.13.6 | 8 passed, 2 skipped (git 2.54 hooks, reftable) |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.12.8 | 10 passed, 2 skipped (git 2.54 hooks, reftable), after review round 1 |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.56.1 (scratch build from source, not a release package; git 2.54.0 itself not tested) | 3.12.8 | `test_nothing_runs_for_config_based_hooks` and `test_a_reftable_repository_works` passed (reviewers' run) |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.12.8 | 10 passed, 2 skipped (git 2.54 hooks, reftable), after merging main |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.13.6 | 10 passed, 2 skipped (git 2.54 hooks, reftable), after merging main |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.56.1 (system package, `/usr/bin/git`) | 3.12.8 | `make verify` 2119 passed, 1 skipped; `make live` 12 passed, 0 skipped (config-hooks and reftable tests ran); before any change |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.56.1 (system package) | 3.13.6 | `make verify` 2124 passed, 1 skipped; `make live` 16 passed, 0 skipped, with the reftable fix (D30) and the two new live tests |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.56.1 (system package) | 3.12.8 | `make verify` 2153 passed, 1 skipped; `make live` 16 passed, 0 skipped, final, after review round 2 (including the garbled-ref-name validation) |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.56.1 (system package) | 3.13.6 | `make verify` 2153 passed, 1 skipped; `make live` 16 passed, 0 skipped, final, after review round 2 (including the garbled-ref-name validation) |

### Findings of the git 2.56.1 run

- The config-based hooks test passes, and its control fires (`git hook run pre-commit` runs the
  `hook.<name>` command under the test's config). The hardening that matters is
  `GIT_OPTIONAL_LOCKS=0`: with it set to 1, a `status` refreshes the stat-dirty index, git fires the
  `post-index-change` config hook and both `test_nothing_runs_for_config_based_hooks` and
  `test_nothing_the_repository_names_runs` fail (checked once by mutation, then restored). Nothing
  else in `hardgit.py` needs to know of config-based hooks: no listed command writes the index or a
  ref, so no hook event is expected (confirmed by the `.git` comparison above).
- **A broken reftable was read as an unborn branch** (fixed, design D30). The `HEAD` file of a
  reftable repository is always `ref: refs/heads/.invalid`, so `RepoGit.head` found neither a loose
  nor a packed ref and `run` passed with a null commit. git is silent about a garbled, truncated,
  empty or missing table (`rev-parse` exits 1, no output, and `status` lists every file as new), so
  git cannot tell it apart from an unborn branch except through `symbolic-ref HEAD`, which fails
  for a broken table. The unborn check now asks it (unit tests in `tests/test_changes.py`).
- Corruption cases: whole-table damage (garbage, truncation, empty file, deleted file) is produced
  reliably and is reported as `internal`. A table that is damaged in part while `HEAD` stays
  readable (one of several tables, or a corrupt record inside a valid table) was not produced, and
  git itself reports it as it likes; the live test does not cover it.

### What the hostile-repository test can detect

A marker fires only if a `verifyctl` command reaches its vector. `verifyctl` runs read-only git
commands, so removing most hardening flags goes unnoticed by `test_nothing_the_repository_names_runs`.
Checked by mutation (one hardening entry removed at a time in a scratch copy of the source):
only removing `core.fsmonitor=` and the filter blanking (`filter.<name>.clean`, `.smudge`,
`.process`, `.required`) is detected, through the `fsmonitor`, `clean` and `process` markers.
Removing any other entry (`core.hooksPath`, `core.sshCommand`, `credential.helper`,
`core.askPass`, `core.pager`, `diff.external`, `core.attributesFile`, `log.showSignature`, the
submodule, gc and maintenance settings, `core.useReplaceRefs`, `core.commitGraph`,
`http.followRedirects`, `core.alternateRefsCommand`, the `gpg.*` programs, the editors, the
`*.gpgsign` settings, `interactive.diffFilter`, `diff.submodule`) is not detected: no command
of `verifyctl` runs a textconv, smudge or external diff, a hook, an editor, a pager, ssh or gpg.
The test also asserts the exact exit code of every command (`validate`, `show-declaration`,
`run --dry-run` and `run` exit 0, `last` exits 10), that `run` passes and sees the changed
files, and that the index is untouched. Exhaustive per-flag coverage of every hardened git
command is in `tests/test_hardgit.py`, not here.

## Still to run by a person

The Linux checklist is run and recorded (git 2.34.1 and 2.56.1, Python 3.12 and 3.13). What is
left needs another machine (#18).

- [ ] **macOS** (#18): `make live`, with and without `/proc`-less behaviour in mind. Expect the
  signal and timeout tests to skip (they need `/proc`); the hostile-repository, worktree,
  no-remote, `last` and masking tests should pass. By hand, run a step that starts a
  background process and confirm what `docs/interface.md` says about the first process
  group only.
- [ ] **WSL** (#18): `make live` on a repository in the Linux file system and, once, on one under
  `/mnt` (permissions and ownership checks of the working tree and the state directory).
- [ ] The Python versions CI uses (3.12 and 3.13) on each of the two platforms above.
