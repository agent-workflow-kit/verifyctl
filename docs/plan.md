# verifyctl: plan

The order of work and the versions it leads to. Behaviour is specified in
[`interface.md`](interface.md); each issue links the sections it implements.

## Rules

- One issue per pull request, test-first. `make verify` passes before every commit.
- A change to behaviour changes `interface.md` and `schemas/` in the same pull request.
- Versions are cut by the release job from pull request titles; nobody edits the version or the
  changelog by hand. The tool was on 0.x until usable and stable; 1.0 froze the interface.

## Stages

| Stage | Issues | Delivers | Order within the stage |
|---|---|---|---|
| Design | #1, #2 | repository, interface, schemas, design, this plan | in order |
| 0: Foundations | #3, #4, #5, #6 | skeleton and test harness, CLI basics, config, safe git and changed files | #3; then #4 and #6 in parallel; #5 after #4 |
| 1: Declarations | #7, #8 | loading, repo id and opt-in; `validate`, `show-declaration` | in order |
| 2: Execution | #9, #10, #11, #12, #13 | selection, step runner, logs, records, `run` | #9 and #10 in parallel; #11 then #12; #13 last |
| 3: Coordination | #14, #15 | tree lock, `last` | in parallel |
| 4: Release readiness | #16, #17, #18, #19, #20 | security pass, live tests, platform checks (#18 open, waived for 1.0), README, first usable release | #16, #17 and #19 in parallel; #18 after #17; #20 last |
| 1.0 | #21 | frozen interface | released with the interface frozen (see Status) |

The release on #20 also waits for awkit-docs issue #110, which brings the shared rules in line
with repo-declared commands.

Tracking issues: #22 (follow-ups in other tools) and #23 (1.x ideas).

## Post-1.0: hook support

For a caller that runs `verifyctl` from a hook of an agent harness (a Stop-type hook, say). The
design is in [`interface.md`](interface.md) (sections marked Planned) and `design.md` (D37 to
D45); every issue is a `feat` and additive. Dependencies decide the order:

| Order | Issue | Delivers | Depends on |
|---|---|---|---|
| 1 | #56 (done) | `run --summary`: the bounded failure summary and the shared log-tail cleaning | none |
| 2 | #55 (done) | `decide`: decision document, retry counter, `prune` knows `counters/` | #56 (summary); `--deadline` is added by #60 |
| 3 | #57 (done) | `declaration_policy: base_only` | none; touches `config` and `declaration` |
| 4 | #58 (done) | tainted definition, `step_wrapper`, digest key | after #57 (same config and digest code) |
| 5 | #59 | `changed_files` in the result | none |
| 6 | #64 | `show-run` | #56 (log-tail helper) |
| 7 | #60 (done) | `--deadline`, reason `deadline`, the hooks and worktree section | #55 for `decide`; verifies against a real second worktree |
| 8 | #61, #62, #63 | docs and examples only: a suggest-a-declaration guide (no detecting command), a cookbook, a feed for a policy tool; they live in `docs/hooks.md`, `docs/policy-feed.md`, `docs/declaration-skeletons.md` and `examples/` (`hooks/`, `policy/`, `skeletons/`) | the code above |

The three docs issues are delivered by one pull request: [`hooks.md`](hooks.md) (#62),
[`policy-feed.md`](policy-feed.md) (#63) and [`declaration-skeletons.md`](declaration-skeletons.md)
(#61: examples only, no command), with the files under `examples/hooks/`, `examples/policy/`
and `examples/skeletons/`.

Issues #55 to #58 form the first release group, then #59, #64, #60 and the docs; #57 and #58 share the
config and digest code, so they are not run in parallel. Each pull request removes the Planned
note of its sections and changes the schemas listed in `design.md` (Schema changes to land with
the code), so `make verify` stays green.

## Post-1.0: further additions

Collected in #23 and split out into issues #69 and #72 to #79 (#23 is closed). The design is in
[`interface.md`](interface.md) (sections marked Planned) and `design.md` (D46 to D54); every issue
is a `feat` and additive: none adds a refusal `reason`, an error code, a `source` or an exit code
(the one new `reason`, `hook_failed`, is of `fail`). The three parked ideas (a TUI, an audit log,
user git filters) are not part of it. Dependencies decide the order; each pull request removes
the Planned note of its sections and changes the schemas listed in `design.md` (Schema changes
to land with the code):

| Order | Issue | Delivers | Depends on |
|---|---|---|---|
| 1 | #69 (done) | `clone` as a binding on any entry (structural comparison, fail closed), `repo_defaults` per key, `require_clone` (D46) | none; security work, so first; `repo_defaults` is where #72 adds `hooks` |
| 2 | #78 | `VERIFYCTL_CONFIG` only, absolute path (D53) | none; touches `cli` and `config` |
| 3 | #79 (done) | per-repo `log_max_bytes`, `kill_grace`, `extra_drop_env` (D54); `max_parallel` landed with #76 | after #69 and #78 (same config code and schema) |
| 4 | #73 (done) | `--label`, `labels` | none |
| 5 | #74 (done) | `runs` | after #73 for `--label` filtering (done) |
| 6 | #77 (done) | `globs`, dry-run `selection` | none; changes `declaration`, `select` and the digest |
| 7 | #72 (done) | hooks, `hook_failed`, `hooks_s` | after #69 (`repo_defaults`); uses the runner and the lock entry; touches `run`, `decide`, `show-run` |
| 8 | #75 (done) | `validate --probe`, in one pull request | after #77 (`glob_unmatched`) and #72 (hook lookups): the whole feature is one change |
| 9 | #76 (done) | parallel packages: the append-only lock form first, then step tasks supervised by one `Loop` and the scheduler | last and the largest; after #72 and #79; built (single-thread supervision proved safe) |
| 10 | #85 (done) | a bare repository as a bound `clone` (D46, cases 16 to 19); `tree` only | after #69 |

Issues #69, #72 and #76 are the ones that touch behaviour of a run and need a live check; the
issues numbered 73, 74, 75 and 77 are small and independent of each other. #78 and #79 share config code and
the precedence rules, so they are not run in parallel; #69, #72 and #79 all add keys to the
config schema. Once any of these is used, mixing `verifyctl` versions on one state directory is
not supported (records written with a new feature carry fields an earlier 1.x rejects; the
optional ones are written only when a feature is in use).

## Compatibility policy after 1.0

Decided in #49, specified in [`interface.md`](interface.md#schema-evolution): removing, renaming
or retyping a field, changing an exit code or the meaning of a `reason`, a new value callers must
act on (a new refusal `reason` included) and tighter validation are breaking (a `!` commit, a
major version). A new optional field, command or flag, and a new `reason` of `fail`, are additive
(a `feat`). Callers ignore unknown fields, treat an unknown `reason` as not a pass and read
`schema_version`. The shipped schemas stay `additionalProperties: false`: they describe the exact
shape of the installed version, which `verifyctl schema` prints, so a strict caller validates with
the schemas of the version it runs. Every `--json` document and `record.json` carries
`schema_version` (the error envelope gained it in #49); `log.jsonl` lines are identified by
`event`, the declaration by `version`, and the config by the tool version.

## Status

Stages 0 to 4 are done and released on 0.x, except the human gate of #18 (macOS and WSL checks), which
is still open: `run`, `validate`,
`show-declaration`, `last`, `prune`, the tree lock, the security pass (#16), the live tests of #17
(run on Linux; its human gate, macOS and WSL, is #18) and the README (#19). Interface, schemas and behaviour were checked
against each other ([`release-readiness.md`](release-readiness.md)).

The first acceptance criterion of #21, "a caller has used it end to end without interface
changes", was exercised by an example caller that uses only the public interface:
[`one-point-oh-readiness.md`](one-point-oh-readiness.md) and
[`examples/caller/`](../examples/caller/). Result: met. No call needed a change,
and the record listed eight interface gaps (G1 to G8). #48 (G1), #49 (G7) and #50 (G2, G5, G6, G8)
settled six of them, G3 was only documented, and G4 is deferred to #23. No real tool caller exists
(the caller is a stand-in), and the maintainer froze the interface at 1.0 on that evidence.

The interface is **frozen at 1.0 (status stable)**. What was and was not verified:

- A caller exercise through the public interface only: 55 calls, 0 discrepancies, no interface
  change needed. The caller is a stand-in script, not a real tool.
- Live checks ran on Linux only (git 2.56.1, Python 3.12 and 3.13). macOS and WSL are **not
  verified** by the maintainer: #18 stays open, and the macOS `stale_step` check is not
  implemented (`TODO(#18)` in `gateway.py`). Both are documented as unverified platforms; a
  platform fix that changes no interface is a 1.x `fix`.
- 1.x ideas that are not part of the freeze were collected in #23 (now split into #69 and #72 to #79) (among them a read of a record or
  log by run id, G4).
- The 1.0 release is the squash commit `feat!: freeze the interface as 1.0`, with
  `major_on_zero = true`. The rule in `CLAUDE.md` states the post-1.0 policy.
- Still to do after the release: awkit-docs#107, the interface registry row for the frozen
  interface.

## Version roadmap

| Version | Content | Usable for |
|---|---|---|
| 0.0.x | scaffold and design | nothing yet |
| early 0.x | stages 0 and 1 | checking a declaration (`validate`, `show-declaration`) |
| next 0.x | stage 2 | `run --tier lite` and `full` with records and logs |
| next 0.x | stage 3 | safe concurrent use and `last` |
| first usable 0.x | stage 4; the number is recorded on #20 and in the interface registry | workers and leads |
| 1.0.0 | #21: a `feat!` commit with `major_on_zero = true` (done) | a stable interface |
| 1.x | hook support (#55 to #60, #64; see above), then further additions (#69, #72 to #79; see above): a repository binding, hooks, labels, `runs`, `validate --probe`, parallel packages, `globs`, `VERIFYCTL_CONFIG`, per-repo overrides | |

Version numbers follow from the pull request titles, so the table names content and not numbers.
