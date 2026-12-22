# verifyctl: plan

The order of work and the versions it leads to. Behaviour is specified in
[`interface.md`](interface.md); each issue links the sections it implements.

## Rules

- One issue per pull request, test-first. `make verify` passes before every commit.
- A change to behaviour changes `interface.md` and `schemas/` in the same pull request.
- Versions are cut by the release job from pull request titles; nobody edits the version or the
  changelog by hand. The tool stays on 0.x until usable and stable.

## Stages

| Stage | Issues | Delivers | Order within the stage |
|---|---|---|---|
| Design | #1, #2 | repository, interface, schemas, design, this plan | in order |
| 0: Foundations | #3, #4, #5, #6 | skeleton and test harness, CLI basics, config, safe git and changed files | #3; then #4 and #6 in parallel; #5 after #4 |
| 1: Declarations | #7, #8 | loading, repo id and opt-in; `validate`, `show-declaration` | in order |
| 2: Execution | #9, #10, #11, #12, #13 | selection, step runner, logs, records, `run` | #9 and #10 in parallel; #11 then #12; #13 last |
| 3: Coordination | #14, #15 | tree lock, `last` | in parallel |
| 4: Release readiness | #16, #17, #18, #19, #20 | security pass, live tests, platform checks, README, first usable release | #16, #17 and #19 in parallel; #18 after #17; #20 last |
| 1.0 | #21 | frozen interface | after a caller has used it unchanged |

The release on #20 also waits for awkit-docs issue #110, which brings the shared rules in line
with repo-declared commands.

Tracking issues: #22 (follow-ups in other tools) and #23 (1.x ideas).

## Status

Stages 0 to 3 and the code of stage 4 are done: `run`, `validate`, `show-declaration`, `last`,
`prune`, the tree lock, the security pass (#16), the live tests of #17 (except its human gate,
below) and the README (#19).
Interface, schemas and behaviour were checked against each other and the tool was used on a
single-package and a multi-package repository; the record is
[`release-readiness.md`](release-readiness.md). Still open, none of it blocking the first usable
0.x: the human gate of #17 (`make live` on git 2.54 or newer), macOS and WSL (#18) and the
interface registry row (awkit-docs). The version is the one the release job cuts after the pull
request of #20 merges; the coordinator records it on #20.

## Version roadmap

| Version | Content | Usable for |
|---|---|---|
| 0.0.x | scaffold and design | nothing yet |
| early 0.x | stages 0 and 1 | checking a declaration (`validate`, `show-declaration`) |
| next 0.x | stage 2 | `run --tier lite` and `full` with records and logs |
| next 0.x | stage 3 | safe concurrent use and `last` |
| first usable 0.x | stage 4; the number is recorded on #20 and in the interface registry | workers and leads |
| 1.0.0 | #21: a `feat!` commit with `major_on_zero = true` | a stable interface |
| 1.x | only when needed (#23): pre- and post-run hooks, result labels, a browse view, `validate --probe`, parallel steps or packages, globs in package paths | |

Version numbers follow from the pull request titles, so the table names content and not numbers.
