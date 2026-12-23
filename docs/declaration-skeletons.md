# Declaration skeletons

Writing the `lite` and `full` step list of a repository by hand is friction. This page gives
starting points for three common setups, and the rule for turning one into something that runs.
It is documentation and example files only: `verifyctl` has no command that writes, suggests or
detects a declaration (the decision is D56 in [`design.md`](design.md)).

A skeleton is **a file you or an agent write and review**, not an output of `verifyctl`. Nothing
in it was detected from your repository, and `verifyctl` never will: it "has no built-in, guessed
or detected command" ([interface.md](interface.md#running-repository-code)).

## The skeletons

One file per ecosystem under [`examples/skeletons/`](../examples/skeletons/). Each is a complete
declaration (`version: 1`, argv steps, both tiers) with a "review before use" header, and each
is checked by the tests with `verifyctl validate` and a dry run.

| File | Assumes | `lite` | `full` |
|---|---|---|---|
| [`uv-pytest.verifyctl.yaml`](../examples/skeletons/uv-pytest.verifyctl.yaml) | `uv.lock`, `ruff`, `pytest` | ruff, pytest `-x` | ruff (2 min), pytest (20 min) |
| [`pnpm-vitest.verifyctl.yaml`](../examples/skeletons/pnpm-vitest.verifyctl.yaml) | `pnpm-lock.yaml`, `lint` and `typecheck` scripts, `vitest` | lint, `vitest run --changed BASE_REF` | lint (5 min), typecheck (5 min), vitest (15 min) |
| [`make.verifyctl.yaml`](../examples/skeletons/make.verifyctl.yaml) | a `Makefile` with `lint` and `verify` targets | `make lint` | `make verify` (25 min) |

**Timeouts and the lead hook.** The `full` timeouts are sized so that the lead hook of the
[hooks cookbook](hooks.md#3-the-lead-full-with-the-last-skip-rule-and---dry-run-sizing) starts
the tier at its default `--hook-limit 1800`. The rule: every `full` step needs an explicit
`timeout` (a step without one counts as 2 hours), and the sum of the timeouts + 17 seconds per
step + the `pre_run`/`post_run` hook timeouts (`hooks_s`, 0 when none are declared) + 60 seconds
of lock wait must be at most the hook limit minus 30 seconds. Otherwise the
lead hook refuses to start the tier and says the work is NOT verified. Check yours with
`verifyctl run --tier full --scope all --dry-run` (`time_bound.total_s`).

In the pnpm skeleton, replace `BASE_REF` with the commit or branch your tasks start from:
`vitest run --changed` without a reference looks only at uncommitted files and finds nothing for
a worker that has committed.

## Using one

1. Read the skeleton against your repository. Replace every command that is not yours: a step is
   an argv array, never a shell string (see the README, Declarations), and a script or target
   name that does not exist is a failing step, not a hint.
2. Run each command by hand once.
3. Choose where the declaration lives, then opt in. Either way the opt-in is yours:
   - **Committed** as `.verifyctl.yaml` at the tree root, and the repository enabled in your
     user config (`repos.<id>.enabled: true`). A repository cannot enable itself. A committed
     file is repository code: whoever can write the tree can change it, so on a tree you do not
     trust use `declaration_policy: base_only` or a user-config declaration
     ([Declaration policy](interface.md#declaration-policy)).
   - **In your user config** as `repos.<id>.declaration`, which needs no `enabled` and wins over any
     committed file (the same keys, indented under the repo id).
4. Check it, without running anything:

   ```sh
   verifyctl validate --probe
   verifyctl run --tier lite --scope all --dry-run
   ```

   `--probe` also checks that the first entry of each step can be found and run. The dry run
   shows which steps would run and the time bound.

An agent can draft the file for you from the lockfiles, `Makefile` and `package.json` it sees.
That is fine as long as the result is reviewed by a person (or by a check that person owns)
before it is enabled: a skeleton drafted by a session that read third-party content is
repository text like any other.

## What this does not do

- It does not enable a repository, write your config, or create a repo id. A file under
  `examples/` is not read by `verifyctl`.
- It does not know your commands. The skeletons are shaped like common setups, nothing more.
- It does not make a committed declaration safe on a tree you do not trust.
