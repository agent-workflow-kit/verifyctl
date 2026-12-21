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
| A reftable repository, unborn and with a commit, is not an `internal` error | `test_a_reftable_repository_works` (needs git 2.45) |
| A hung step, and a child that ignores SIGTERM, are gone after the timeout | `test_a_hung_step_and_its_children_are_gone_after_the_timeout` |
| The same after SIGTERM or SIGINT to `verifyctl`, which records `interrupted` | `test_a_signal_leaves_no_step_process_behind` |
| A real linked worktree has its main checkout's id and runs in its own directory | `test_a_linked_worktree_runs_and_shares_the_id_of_its_checkout` |
| A repository with no remote is refused until a `local/` entry names it | `test_a_repository_without_a_remote_is_refused_until_a_local_entry_names_it` |
| `last` finds a clean full pass, follows ancestry and `--any-branch` | `test_a_clean_full_pass_is_found_by_last` |
| A real secret in step output (named in `mask_env`, a token, a URL password) is masked in the log, the record and the output | `test_a_secret_in_step_output_is_masked_everywhere_it_is_written` |

## Results

| Date | Platform | git | Python | Result |
|---|---|---|---|---|
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.12.8 | 8 passed, 2 skipped (git 2.54 hooks, reftable) |
| 2026-12-21 | Linux 5.15 (x86_64) | 2.34.1 | 3.13.6 | 8 passed, 2 skipped (git 2.54 hooks, reftable) |

## Still to run by a person

Everything that needs a different machine or a newer git. The criterion "checklist run and
results recorded" is not met for Linux until the first two are done.

- [ ] **git 2.54 or later** (Linux): `make live`, so that `test_nothing_runs_for_config_based_hooks`
  runs. It was not run: only git 2.34.1 was available when this was written. The test sets
  marker commands as config-based hooks for `pre-commit`, `post-checkout`, `post-index-change`
  and `reference-transaction` and expects none to run. Also confirm that the commands in
  `hardgit.py` write no index or refs, which is why no hook event is expected.
- [ ] **git 2.45 or later with reftable** (Linux): `make live`, so that
  `test_a_reftable_repository_works` runs. Not run for the same reason. Also confirm that
  `RepoGit.head` still tells an unborn branch from a broken ref (it looks for loose refs and
  `packed-refs`), and that a deliberately broken reftable ref is reported as the same error as
  for the files backend.
- [ ] **macOS** (#18): `make live`, with and without `/proc`-less behaviour in mind. Expect the
  signal and timeout tests to skip (they need `/proc`); the hostile-repository, worktree,
  no-remote, `last` and masking tests should pass. By hand, run a step that starts a
  background process and confirm what `docs/interface.md` says about the first process
  group only.
- [ ] **WSL** (#18): `make live` on a repository in the Linux file system and, once, on one under
  `/mnt` (permissions and ownership checks of the working tree and the state directory).
- [ ] The Python versions CI uses (3.12 and 3.13) on each platform above.
