# Example caller

`caller.py` acts as the tool that calls `verifyctl`: a lead and several workers on scratch
repositories. It uses only `subprocess`, exit codes, JSON and `--output` files; it imports nothing
from `verifyctl`. It is the script behind [`docs/one-point-oh-readiness.md`](../../docs/one-point-oh-readiness.md).
It is an example, not part of the package, and nothing runs it automatically.

```sh
python3 examples/caller/caller.py --work /path/to/empty/scratch \
    --verifyctl /path/to/venv/bin/verifyctl
```

- `--work` must be missing or empty. Everything is created under it: scratch repositories with
  real git, linked worktrees, a private `HOME`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME` (so your
  own config and state are never read or written), and the `--output` files, which live outside
  every working tree.
- `--verifyctl` is the executable to test (default: `verifyctl` on `PATH`).
- Every JSON document received is validated against the schemas of the installed version, read
  with `verifyctl schema` (`--schemas DIR` uses a directory instead). It needs the
  `jsonschema` and `referencing` packages. Without both the script refuses to run (exit 2), unless
  you pass `--no-schema-check`; the last line of the output then says schema validation was skipped.
- `--monorepo` is the fixture to copy (default: [`../monorepo`](../monorepo)).

What it does, each step checked against the documented exit code and `reason`:

1. Opt-in: no enabled repo gives 10 `not_enabled`; then enables the repos in the private config.
2. Single package and multi-package repositories: `no_changes` (22), `--base`, `--scope all`,
   `tier_missing` (23), step failure and timeout (12), bad base and unknown package (2), `last`.
3. Three workers in linked worktrees of one repository, each with a commit, run `lite` at the
   same time (different trees do not wait for each other); two runs in one tree give 20 `busy`
   with `--wait 0` and wait with `--wait 30s`. The `busy` envelope names the holding run in `error.details.holder`.
4. A worker breaks a check (12), reads the step log from the result, fixes it and passes.
5. The lead merges the branches, runs `full --scope all`, and uses `last --tier full` to decide
   whether another full run is needed (`commit` equals `HEAD` and a clean tree: skip).
6. A step that cannot start: status `error`, `cause` `not_started`. Callers size their own timeout
   from `time_bound.total_s` of a `--dry-run` of the same call (done for a normal run and before the
   hung step below).
7. A hung step: the caller's own timeout, then SIGTERM to the `verifyctl` it started; expects 12
   `interrupted`, the step `interrupted` by signal 15, and the step's `sh` and its `sleep` child gone.
8. `prune` after many runs: the dry run and the real run agree, the newest clean pass is kept.

It prints one line per call and ends with the discrepancies it found (none expected), and exits 1
if there were any. The expected exit codes and reasons are hard-coded in the script from the
README table; the "=>" text it prints beside each call is only informational. Only 0 is a pass.
If the script itself fails or is interrupted (SIGTERM, Ctrl-C), it sends SIGTERM to the
`verifyctl` processes it started that still run, and reports that as a discrepancy.
The scratch directory under `--work` is left in place; remove it yourself when done.
It needs `git` 2.34 or newer and `sh`.
