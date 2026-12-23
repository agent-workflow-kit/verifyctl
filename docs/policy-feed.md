# Feeding a policy tool

How the result of `verifyctl run --json` (or `decide`) can feed a separate **policy tool**: a
local gate that decides, from facts, whether something may go on (a commit, a push, a handoff).
This page says what `verifyctl` offers such a tool, which fields to map and what it cannot tell
you. It is documentation of shipped behaviour; it adds nothing to `verifyctl`.

**Where this lives.** `verifyctl` stays standalone and unaware of any consumer (the rule "no
upward awareness"): it behaves the same for every caller and has no code, flag, field or
output for a policy tool. This page is therefore written from the consumer's side, in neutral
words, in the `verifyctl` repository, because everything it relies on is `verifyctl`'s own
interface and is kept correct by the same pull requests that change it. A policy tool's own
documentation links here, and may keep its own mapping from these fields to its input. The
interface registry of the awkit set lists known consumers; the entry belongs there, not in this
repository's code or interface.

## What a policy tool gets

| Command | Gives | Use it when |
|---|---|---|
| `verifyctl run --tier T --base REF --json` | one result document, and an exit code | the tool runs the check itself and wants the result of that run |
| `verifyctl decide ...` | one decision document, exit 0 for every started run | a hook wants allow or block; see the [hooks cookbook](hooks.md) |
| `verifyctl last --tier T --json` | the newest **clean pass** that is valid now, else exit 10 | the tool asks "is there already a pass for this commit?" without running |
| `verifyctl show-run RUN_ID --json` | a stored result by id, with `changed_files`; `--log STEP` gives a bounded log tail | the tool lost the output, or wants the files a run covered |
| `verifyctl runs --json` | stored runs of this tree or repo, newest first, with `--tier`, `--result`, `--label` filters | looking up a run by label or listing history |
| `verifyctl schema NAME` | the JSON Schema of the version you run | validating what you read |

## Read the exit code first

A policy tool must not read a pass out of a document alone. Only exit code 0 with `result:
pass` is a pass ([Exit codes](interface.md#exit-codes)):

| Exit | `result` | `reason` | What it is |
|---|---|---|---|
| 0 | `pass` | null | a pass **of that run**; it covers what `scope.coverage`, `dirty` and `changed_during_run` say, and the script below accepts it only for coverage `all`, a clean tree and no change during the run |
| 12 | `fail` | `step_failed`, `interrupted`, `deadline`, `hook_failed` (any new `fail` reason is additive) | not a pass |
| 10 | `not_declared` | `no_declaration`, `not_enabled`, `no_steps` | nothing was verified; not a failure and **not a pass** |
| 22 | `not_declared` | `no_changes` | the call was wrong (`--base` or `--scope all`); verified nothing |
| 23 | `not_declared` | `tier_missing` | the packages in `missing` were not verified |
| 20 | (error envelope) | `error.reason`: `busy`, `stale_step`, `untrusted_tree` | refused; nothing ran |
| 2 | (error envelope) | usage or invalid input | fix the call |
| 1 | (error envelope) | internal error | report it |

- An error envelope has the key `error` and no `result`; tell it from a result by that key.
- A `result`, `reason`, `code`, `status` or exit code the tool does not know is **not a pass**.
- `reason` is the one word that says why. It is machine text from `verifyctl`; the free text
  `error.message` is for people.
- For `decide` the answer is the document, and `verified: true` is the only pass; exit 0 is
  not (see [decide](interface.md#decide)). `allow` is advisory.

[`examples/policy/policy_input.py`](../examples/policy/policy_input.py) applies these rules and
the mapping below, in about a hundred lines of standard-library Python:

```sh
verifyctl run --tier lite --base <ref> --json > result.json; code=$?
python3 examples/policy/policy_input.py --exit-code "$code" \
    --expect-digest sha256:<the digest you reviewed> --head "$(git rev-parse HEAD)" < result.json
```

Real output for a passing run (one line, wrapped here):

```json
{"verdict": "pass", "why_not": null, "head_sha": "5e9f9a5e3079fa1d978d0e4fdc8bd2b4ed2bcdb7",
 "receipt_id": "20261223T175039Z-5os3al", "result": "pass", "reason": null, "tier": "lite",
 "declaration_digest": "sha256:760012ba64cbf339eeeda88c5d3ce8c43354f8c7ccfc2daf662f942d48ce21d9",
 "coverage": "all", "dirty": false, "changed_during_run": false,
 "base_sha": "5e9f9a5e3079fa1d978d0e4fdc8bd2b4ed2bcdb7", "labels": {},
 "changed_files": [], "changed_files_truncated": false, "matches_head": true}
```

and for a run that failed (exit 12, `verdict` `not_pass`, `why_not` `exit code 12`, `result`
`fail`, `reason` `step_failed`). The script's `verdict` is `pass` only for exit 0 with a pass (or
`verified: true`), a `schema_version` it knows (the integer 1, not `true` or `1.0`), `dirty` and
`changed_during_run` both `false`, coverage `all`, a non-null `commit` and `run_id` (for a
`run`), and, when you pass them, that exact declaration digest (`--expect-digest`) and a `commit`
equal to the head (`--head`). Everything else, including a missing or malformed document, is
`not_pass`, with the **first** reason in `why_not` (`matches_head` is also printed when `--head`
is given). The tests run it on real `run` and `decide` output and on each negative case.

The script is a reference mapping, not a gate. It checks what a document says, and a minimal
hand-written document with the right fields passes its schema-level checks: `--expect-digest` and
`--head` are what bind a document to the declaration you reviewed and to the commit the policy is
about, and the document must come from an invocation your tool made itself (see "What it cannot
prove").

## The mapping

Field names are those of the [run result](interface.md#run-result) (schema
[`cli/run.json`](../schemas/cli/run.json)) and of the [`decide` document](interface.md#decide)
([`cli/decide.json`](../schemas/cli/decide.json)). A policy tool names its own input fields; the
middle column is only an example name.

| Policy input (example name) | From `verifyctl` | Notes |
|---|---|---|
| head sha | `commit` | `HEAD` at the start of the run (null in a repository without a commit). Compare it to the commit the policy is about; a pass of another commit says nothing about this one |
| receipt id | `run_id` | the id of the stored record; stable, sortable by time. `show-run RUN_ID` returns the record. See "What it cannot prove" |
| verdict | exit code **and** `result`, `dirty`, `changed_during_run`, `scope.coverage` | the only pass is exit 0 with `pass` (`decide`: `verified: true`), `dirty: false`, `changed_during_run: false`, coverage `all`, and for a run a non-null `commit` and `run_id` |
| why not | `reason` (`decide`: `code` and `reason`) | for `fail`: `step_failed`, `interrupted`, `deadline`, `hook_failed`; `steps[].status` and `steps[].cause` say which step and how |
| tier | `tier` | `lite` or `full`; the policy decides which it requires |
| base | `base.commit` (also `base.ref`, `base.merge_base`) | what changes were measured from |
| declaration pin | `declaration.digest` | `sha256:` of the effective declaration. A tool that reviewed a declaration pins its digest and refuses any other. `decide` calls it `declaration_digest` |
| declaration source | `declaration.source`, `differs_from_base`, `read_from`, `wrapped` | `wrapped` is true when a step wrapper confined the steps |
| coverage | `scope.coverage` (`all` or `partial`), `scope.uncovered`, `missing` | a `partial` pass verified only some packages |
| tree state | `dirty`, `changed_during_run` | a clean pass is `dirty: false` and `changed_during_run: false` |
| files the check covered | `changed_files`, `changed_count`, `changed_files_truncated`, `changed_files_altered` | at most 200 paths and 16384 bytes, **untrusted text**; a pass on `changed_count: 0` verified nothing about a change |
| attempts | `decide`: `attempt`, `cap`, `exhausted` | the retry counter of `decide`, per tree and tier. `run` has none |
| labels | `labels` | the caller's own `--label KEY=VALUE` pairs, echoed (masked): a way to tie a run to an id the policy tool knows, such as a task id. **Untrusted text**, not part of any counter or digest |
| repo | `repo` | the repo id; null when there is none |
| when | `started`, `finished`, `duration_s` | times from the machine's clock |
| step detail | `steps[]`: `name`, `status`, `exit_code`, `log` | the log file path; `show-run RUN_ID --log STEP` gives a bounded, cleaned and masked tail |

Fields that are `x-untrusted` in the schemas (`changed_files`, `labels`, the `summary` tails,
step names and arguments) hold text chosen by whoever wrote the tree. A policy tool must treat
them as data: quote them, never execute or interpolate them.

## What `verifyctl` has no source for

- **Counts of added, modified or deleted tests.** `changed_files` lists paths, not whether each
  was added, modified or deleted, and `verifyctl` knows which files are tests only if a
  declaration says so by package. A tool that needs these computes them from git itself.
- **Test results of the steps.** A step is a command: its exit code, status and log are what
  there is. No count of tests run, skipped or failed.
- **An attempts counter for `run`.** Only `decide` counts, per tree and tier; it is the
  consumer-neutral retry bound, not a record of how many times a task was tried.
- **Who ran it, on which machine, under which account.** `verifyctl` records the tree path and
  the repo id, nothing about the caller.
- **A signature or any proof of origin** (next section).

## What it cannot prove

Records, `last` and `log.jsonl` live in the state directory of the user who ran `verifyctl`, and
any process of that user can edit them. There is no signature and nothing guards against a
forged record: **a clean pass is evidence of an honest run, not proof**
([Safety stance](../README.md#safety-stance)). A session that can run commands can also skip
`verifyctl`, edit its config or the declaration. So:

- Take the result from the invocation your policy tool made itself (standard output, or an
  `--output` file outside the tree that it created), not from a path a worker handed you.
- A `receipt id` identifies a record in the state directory; it is not a tamper-proof receipt.
  The policy tool can look it up (`show-run`) to compare the stored record with what it was
  given, which catches a mix-up, not a forgery by the same user.
- If the session that wrote the tree is not trusted, confine its steps with a step wrapper
  ([Tainted trees](interface.md#tainted-trees-and-the-step-wrapper)) and pin the declaration
  digest, or run the check somewhere the session cannot write.

## "Is there already a pass?": `last`

`verifyctl last --tier T --json` is for a policy tool that would rather not run a long tier twice.
Exit 0 prints the newest **clean pass** that applies to the current branch and the declaration
in force now. It never reports a failed, partial, interrupted or dirty run, and it does not
report a pass recorded under another declaration: each record holds the digest of the effective
declaration, and `last` skips records whose digest differs from the one it computes now (a
declaration edited, removed or no longer enabled; and a record from before digests existed). So
a stale pass is not reported as a current one.

Even then, the policy tool must do the final comparison:

- `commit` equals `git rev-parse HEAD`, and `git status --porcelain` is empty (the pass is for
  exactly this tree; a pass of an ancestor is not a pass of `HEAD`).
- `declaration_checked` is `true`. With `--repo ID` there is no tree to compare, a warning goes to
  standard error, and exit 0 is **not** a pass of the declaration in force.
- Exit 10 (`not_found`) means there is none: run the tier.

```text
$ verifyctl last --tier lite --json
{"schema_version":1,"repo":"github.com/example/demo","tier":"lite","run_id":"20261223T174952Z-pgzdoi","commit":"5e9f9a5e3079fa1d978d0e4fdc8bd2b4ed2bcdb7","started":"2026-12-23T17:49:52Z","finished":"2026-12-23T17:49:52Z","coverage":"all","dirty":false,"tree":"/path/to/demo","any_branch":false,"declaration":{"source":"committed","differs_from_base":false,"digest":"sha256:760012ba64cbf339eeeda88c5d3ce8c43354f8c7ccfc2daf662f942d48ce21d9","read_from":"working_tree","wrapped":false},"declaration_checked":true}
```

The same command printed `not_found` (exit 10) while the only passes on record were dirty ones:
a pass of a dirty tree is not a clean pass.

## Staying compatible

The policy for what may change is [Schema evolution](interface.md#schema-evolution), in force
since 1.0:

- The fields a caller most needs are **never removed, renamed or retyped in a 1.x release**:
  `commit`, `base`, `dirty`, `tier`, `result`, `reason`, `declaration.digest`, `run_id`,
  `changed_count` and `changed_files` of a result, and `decision`, `verified`, `code`, `attempt`,
  `cap` and `exhausted` of a decision. A new optional field may appear.
- Ignore fields you do not know. Read `schema_version`; refuse (as an error, not as a pass) a
  document whose major is higher than the one you were written for.
- A new `reason` of `fail` and a new `code` of `decide` are additive; an unknown value is **not a
  pass**. A new `result`, a new `status` of a step or a new `reason` of `not_declared` is a
  breaking change (the schema evolution policy in `docs/interface.md` is normative). A schema
  change that only makes a schema describe what the tool already printed is a defect fix, not a
  breaking change, and the release notes call it out.
- The shipped schemas are strict (`additionalProperties: false`) and describe the exact output of
  their version. Validate with `verifyctl schema cli/run` (or `cli/decide`, `cli/last`,
  `cli/show-run-log`, `cli/runs`) **of the version you run**, never a copy from another version,
  or validate only the fields you use. `verifyctl schema --list` lists them.
