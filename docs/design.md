# verifyctl: design

[`interface.md`](interface.md) says what `verifyctl` does. This document says why.

## Problem

Lint and test failures surface late, and a full suite is too slow to run on every change.
Callers need one way to ask a repository for its quick or full checks on what changed, and an
answer they can act on without reading the output.

## Settled inputs

- A small separate tool, not only a gate policy or a naming convention.
- Checks protect against accidents, not against a cheating agent. There is no forgery protection.
- A repo declares `lite` and `full` commands, optionally per package with dependencies. Workers
  run `lite` on what changed; a lead's end run covers the packages the item touched; the full
  suite is never an automatic gate.
- The declaration is a committed file or a user-config entry (user config wins); a committed
  file is used only when user config enables the repo.
- The result is `pass`, `fail` or `not_declared`, with commit and dirty state; nothing declared
  has its own non-zero exit.
- Left out: merge gating, a gate policy, any dependency on `wtctl`, a harness adapter. (Retry
  counting was left out in 1.0 and is now in, in `decide` only: D37.)
- Local only: no forge, network or remote.

## Decisions

| # | Decision | Reason |
|---|---|---|
| D1 | `verifyctl` is a layer 1 primitive with no dependency on another awkit tool. | It only runs `git` and the declared commands. |
| D2 | A tier is a list of named steps, each an object with a `run` argv; there is no string form. | One form to validate; a shell is used only when a step names one. |
| D3 | A single-package repo uses top-level `lite` and `full`; in a multi-package repo they are repo-wide steps. A package cannot name the tree root. | A catch-all package would match every file and so defeat "an unmatched file selects everything". |
| D4 | Package `paths` are component-wise prefixes, without globs, checked as text only. | Enough for directory-shaped packages; a wrong glob silently selects too little. Nothing is opened through them. Globs can be added later. |
| D5 | The committed file is read from the working tree, not from the base; a difference from the base is reported. | Enabling a repo already trusts its working tree: a declared `make verify` reads the working tree's `Makefile`, so reading only the declaration from the base protects nothing. A branch that adds a package must run that package's checks. |
| D6 | No changed file gives `not_declared` with reason `no_changes` and its own exit code, 22. | A worker that commits and then runs with the default base has checked nothing. An exit 0 would be read as a pass, and sharing 10 with "this repo declares nothing" would let a caller carry on the same way. |
| D7 | A selected package without the tier makes the run `not_declared` (`tier_missing`, exit 23) after the declared steps have run; `[]` states "nothing to run" explicitly and keeps exit 10. | A partly checked change must not be a pass or look like an undeclared repo, and a docs package still needs a way to say it has no checks. |
| D8 | A file in no package selects every package. | Lockfiles and root config affect everything; the error is towards running more. |
| D9 | An interrupted run is `fail` with reason `interrupted`, exit 12. | Only three results exist, and a caller that branches on exit codes must see "not passed". Shell-style 128+n codes are outside the reserved set. |
| D10 | Committed and staged changes come from comparing `ls-tree` and `ls-files` listings; only unstaged and untracked changes use `git status`. | The hardened recipe requires `--ignore-submodules=all` on `diff` and `status`, which hides a committed submodule pointer (spike G4). Listings need no diff machinery and run nothing. |
| D11 | The tool finds the git dir by reading `.git` and `commondir` itself, and refuses a tree owned by another user. | Git is then only run with explicit `--git-dir`, so a planted `core.worktree` has no effect (spike G5). The ownership check replaces git's `safe.directory`, which explicit paths skip. |
| D12 | A no-remote repo is `local/<name>` with a configured `clone`; matching is by canonical git common dir, a `local/` entry wins over the remote id, and a remote whose host is `local` gives no id. | The same id form as `wtctl` local mode, so `last --repo` takes the same string in both; each tool has its own config, so the entry is written in each. The common dir is shared by linked worktrees. A `local/` entry also lets a user enable one clone only. |
| D13 | `--repo` exists only on `last`. | `--repo` on `run` would apply one repo's enable to another tree. |
| D14 | Steps run in their own session; what is left in the session is stopped when the step ends, whatever its process group. | A step then cannot block on a terminal prompt, and a forgotten server does not survive the run (spikes P1 to P4). |
| D15 | Output goes through a pipe into a bounded buffer and is cleaned and masked before anything is written. | No unmasked output reaches disk, and disk use is bounded. The cost: a log appears when its step ends, and is lost if `verifyctl` is killed with SIGKILL. |
| D16 | A clean pass for `last` requires a commit, coverage `all`, a clean tree at the start and no tracked change or `HEAD` move during the run; in a tree, `last` only returns passes on `HEAD`'s own history unless `--any-branch`. | A commit made while a long suite ran was not the thing tested, and the newest pass of another worktree's branch neither helps to narrow a failure nor says this branch passed. |
| D17 | `--output FILE`, not `--result-file`. | The design guide gives `--result-file` a different meaning (a TUI's selection file). |
| D18 | `--tree PATH` selects the working tree. | A lead checks a worker's worktree without changing directory. |
| D19 | Caller environment is inherited by steps, minus `drop_env` and git's repository variables. | Development tools need the user's `PATH`, caches and service settings. An allowlist would make most declarations fail; a user can drop secrets by name. |
| D20 | Whether anything is declared is decided before the lock and before change detection. | In a repo the user never enabled, possibly someone else's code, only the origin URL and `HEAD` are read: the full git detection runs only where the user opted in. |
| D21 | The lock file records the running step's session id, start time and boot id; a later run refuses (`stale_step`) while that group is verifiably the same, and never signals it. | A harness timeout that kills `verifyctl` leaves the step running (spike P7). A second suite in the same tree gives flaky results and load. Refusing cannot stop the wrong process. |
| D22 | Every run reports what `auto` would have selected and it did not (`scope.uncovered`). | A pass with `--scope PACKAGE` otherwise cannot be told from a pass that covered the change. |
| D23 | `run --output` removes the file before anything that can fail, and writes the error envelope on an error exit. | A reused result path must not keep an old `pass` after a busy, invalid or killed run. |
| D24 | No config from the environment, and only `step_timeout` is overridable per repo. | The design guide makes the environment layer optional; nothing needs these yet, and each is another precedence rule. |
| D25 | The hardened recipe is kept in shallow clones, so only `--base HEAD` works there and other bases fail with a message that says why. | Following `GIT_SHALLOW_FILE=/dev/null` costs a rare case here; the alternative is a departure from a normative safety rule. |
| D26 | A `.git` file is accepted only with a back-pointer to the tree. | An unpacked archive could otherwise point a directory at an enabled repo and supply its own declaration. |
| D27 | `--config` is accepted by every command. | It is the guide's rule; restricting it would add nothing while `XDG_CONFIG_HOME` chooses the file too. |
| D28 | Config is read strictly, and more narrowly than the types alone need: YAML as for the declaration file (no anchors, aliases or duplicate keys), one document, 1 MiB; only plain decimal numbers, also when tagged; no `null` but for `git_bin`; `clone` absolute or `~/`; `mask_env` and `drop_env` hold variable names; drop-ins and `config.d/` are not symlinks; a duration is at most 1e9 seconds and `log_max_bytes` at most 1e12; values that cannot be encoded as a file or variable name are refused; each file is checked on its own, also where a later one overrides it. | Config is the opt-in. A relative `clone` would name whatever repository the command runs in, a duplicate key would silently decide `enabled`, and `1:30` is 90 in YAML 1.1. |
| D29 | A change to the root `.verifyctl.yaml`, in any ASCII letter case, selects every package, even one that lists it in `paths`. | The declaration says what every package runs, so no one package covers a change to it. A case-insensitive file system can list another spelling than the one read; selecting more is safe. |
| D30 | In a reftable repository, an unborn `HEAD` is confirmed with `git symbolic-ref --quiet HEAD`; the files-backend check of loose and packed refs is not enough there. | The reftable `HEAD` file is always `ref: refs/heads/.invalid`, which no file names, so a garbled, truncated or missing table looked like an unborn branch and `run` passed with a null commit (found by the live checklist on git 2.56). git is silent about the table (`rev-parse` exits 1, no output), but `symbolic-ref` fails for it, or prints a garbled name when the damage is inside one table, which is rejected unless it is a legal ref name under `refs/` (a damaged table can still read as a valid but different name: undetectable); a files-backend `HEAD` of `ref: refs/heads/.invalid` is now `internal` (it was an unborn branch). |
| D31 | Every run record holds `declaration.digest`, the SHA-256 of the canonical form of the effective declaration, computed once after loading and before any step. In a tree `last` loads the declaration in force with the loader `run` uses, computes the digest and skips passes whose digest differs or is absent; with `--repo` it cannot compare, reports the recorded digest and `declaration_checked: false`. | A pass is evidence about a declaration, not about a commit: a user-config step changed to `exit 1`, a removed declaration or a changed committed file left the caller's rule (`commit` equals `HEAD`, clean tree) unable to see that the pass was for other checks (gap G1 of #21). Whole-declaration, not per tier, so the rule is the same for every tier and a change anywhere invalidates (conservative). The form uses the source, step order, name, argv, dir and the timeout in force (the config default resolved, so changing the default invalidates), sorted package paths and dependencies and no package order; so comments, spacing, key order and `5m` against `300s` do not invalidate, and a user-config declaration never matches an identical committed one. The form also holds the sorted `config.drop_env`, which changes what steps see. The digest does not cover the content of files or scripts a step runs (the commit and clean-tree rule), tool versions, the process environment as such, `mask_env` or `kill_grace`. `timeout_s` is hashed as a float (`300.0`) and a golden-digest test pins the form; a change of the form bumps the version, which invalidates every earlier pass and needs a release note. `last --repo` prints a not-checked warning on stderr so that exit 0 is not mistaken for a pass of the current declaration. SHA-256 and canonical JSON (sorted keys, no spaces, ASCII) are what the project already uses for state keys, with no new dependency. |
| D32 | `prune` keeps, per repo and tier, the newest clean pass of each of the 3 declarations (digests) with the newest passes, and always the newest clean pass overall. A record without a digest is no group and follows ordinary retention. | `last` in a tree skips passes of another declaration, so keeping only the newest pass of a tier could delete the only pass `last` would report. The cost is at most three retained runs per repo and tier plus the newest: bounded, where one per digest grew with every declaration edit and kept digest-less records forever. An older declaration's pass can age out, and then `last` finds none and the caller runs again. |
| D33 | The refusals `busy` and `stale_step` carry an optional `error.details.holder` with `run_id`, `session_id` and `alive`. `run_id` and `session_id` come from the step entry of the lock file and are null while the holder has no step running (only `busy` can say that); `alive` is always true. No other error has `details`. | G2 of #21: a caller had to parse the message to learn which run to wait for or stop. Only values the tool made (a run id that matches the run id pattern, an integer), so the field holds nothing a repository chose and needs no `x-untrusted`. `alive` is constant so that a caller can read both refusals alike and a later version can say `false` for a holder it cannot confirm, without a new field; today a holder is reported only when it is there (the lock is held, or the step is verifiably running). A nested `holder` object, not flat fields, leaves room for more about the holder; the whole `details` is additive (a new optional field). The lock file is read again after the lock was refused, so the entry can have changed in between; a holder that is between two steps reads as no step, and so does an entry whose step is not verifiably there (a dead earlier run's entry can be in the file between the holder's flock and its truncate), so `busy` never names a run that is not the holder. |
| D34 | A step in a result and a record has `cause`: `not_started` (the command or its `dir` could not be used), `not_stopped` (processes of the step could not be stopped, or its exit status was lost: the next run in the tree is `stale_step`) or null. `steps[].status` and `cause` together are the machine-readable account of why a step did not pass. `status` keeps its values. | G5 of #21: `error` meant two different things for the caller (nothing ran; something may still be running) and the text was only in a warning on stderr. `not_stopped` goes with any status (`fail`, `timeout` and `interrupted` stay as they are), because the caller's action differs: it must stop the leftovers before another run. A third value for a lost exit status was dropped: a lost status is never known to be stopped, so it is always `not_stopped`. A cause is not a new `status`, so no per-status caller changes. Optional in the record model (records written before it have none), required in the schema of what `run` prints. |
| D35 | `run --dry-run` carries `time_bound` (`steps_s`, `stop_s`, `lock_wait_s`, `total_s`, seconds): the sum of the timeouts of the steps that would run, `kill_grace` plus 7 s for each of them, and the lock wait in force (0 when nothing is declared, as the real run takes no lock). `show-declaration` gets nothing. | G8 of #21. It must be the plan, not the declaration: the steps that run depend on the selection, the tier and the config. The bound is deliberately the worst case (every step to its timeout and then stopped); the 7 s are the output wait of Step execution (5 s, which contains the 2 s SIGKILL wait) and the 2 s that releasing a group that cannot be killed can wait again after it. Not in it: the git calls that find the tree and its changes (each is limited to 60 s or 300 s), poll overshoot and the writing of the record, and the schema says so. A caller adds its own margin. The fields are separate so a caller that wants only the step part, or that waits with a different `--wait`, can compute its own total. |
| D36 | The no-result outcomes are not aligned. They are documented as one table in interface.md, No-result outcomes. | G6 of #21. Making `last` print a result with a reason, or `run` an envelope, changes a shape and an exit code callers already branch on: a breaking change for no gain, since each form is already stable and the caller reads the exit code first, then `reason` or `error.code`. The table puts the whole matrix in one place instead. |
| D37 | Retry counting and the allow or block decision live in `verifyctl`, in a separate command, `decide`. This revises the 1.0 "left out" line (retry counting, not a gate or policy). | The caller that runs `verifyctl` from a hook that stops a worker must not loop forever, and the counter has to know the declaration digest, which only `verifyctl` computes. The maintainer of that caller decided it. What stays true of "not a gate": `decide` holds no policy; its decision is a fixed mapping of the outcomes of one table, nothing is configured per repository except the cap, and nothing in it merges, labels or forbids anything. If the decision is reversed, the fallback is the same mapping and counter as an example script under `examples/hooks/`; this design does not take it. A separate command, not a flag of `run`, so that `run` keeps the rule "every exit other than 0 is not a pass" and `decide` can honestly exit 0 for a non-pass. The name says what it returns and names no harness (no upward awareness). `allow` is advisory under the accident threat model (interface.md lists the bypasses: a held lock, a broken declaration, a FIFO `.gitignore`, an edited counter or config, not calling at all); only `verified: true` is a pass, and a caller that needs more confines the session. |
| D38 | `decide` exits 0 with one document for every outcome of a started run, including refusals and errors that `run` reports with exit 1, 2 or 20 (and late usage errors of `run`, which it prints as a document, not as the envelope); 2 only for a bad command line, 1 only when no document can be produced. One rule decides counting: a run is counted only if a step was started. Counted outcomes block until the limits; everything else, including every `interrupted` or `deadline` that stopped before a step and every error, is `allow` with `verified: false`. The counter is one file per tree and tier holding the digest, a `count` and a `total`; a changed digest restarts `count` but not `total`, and `total` has a fixed ceiling of 3 times the cap. `--no-count` reads the counter and writes nothing; there is no `--dry-run`; `--reset` with `--no-count` is a usage error. | A hook must branch on one field; a document that exits non-zero for an environmental problem would make a caller handle three shapes. The cost, that exit 0 is not a pass, is stated once, and a non-zero exit or empty stdout from `decide` is "no decision". The first design counted per declaration digest and said a caller never loops forever; the review found that false, since the tree controls the digest (a worker edits the declaration each attempt and gets a fresh counter). The ceiling on `total` makes it true: with an unchanged digest the cap is reached first, with a digest changed every time the ceiling is. Before-the-first-step was not one state (a signal during the lock wait, one after the record was written, a deadline in either), so the single "a step started" rule replaces per-case rules and also removes the need for `decide` to load the declaration itself: the digest comes from the result, and an outcome with no result is never counted. Not blocking on errors the worker cannot fix (`busy`, `invalid_config`, an invalid user-config declaration) is the point of "nothing to run must not trap the caller". `interrupted` and `deadline` after a step started count as failed attempts because the check did not finish. After a limit is reached the check still runs and is recorded so that a worker that fixed the check is a verified pass, which resets; nothing is rewritten while exhausted. The counter file stores the tree root's device and inode, so a recreated worktree at the same path starts fresh; the key is the SHA-256 of the real path and the tier. One `flock` on the `counters/` directory (no per-counter lock files) is held only for the single read-modify-write, done once after the steps and before the tree lock is released, which serialises two callers of one tree anyway and keeps the counter correct for callers that share nothing else. A counter that cannot be used gives `counter_unavailable` (an allow) because a block that cannot be capped could loop. `reason` is ASCII, built from fixed words and numbers, never repository, `--base`, package or step text, so a caller may put it in a prompt as is. `code` is open (a new one is additive) while `decision` and `verified` are closed. `verified: true` is any pass of the run, not a clean pass, and the document carries `coverage`, `dirty`, `changed_during_run`, `base` and `merge_base` so a caller can see that. |
| D39 | The failure summary is a separate bounded object, opt-in on `run` (`--summary BYTES`, a usage error with `--dry-run`) and built into `decide`, not part of the record. Total tail bytes are bounded by `BYTES` (64 to 8192, ASCII digits only, default 1500 for `decide`), shared equally among at most 10 failed steps with unused shares not redistributed; each tail is made from a window (the share plus 64 KiB, doubled while cleaning leaves less than that margin and the window is not the whole text) that is cleaned and masked first and cut to the share afterwards; a fixed header line says it is repository output and not instructions; it holds only `package`, `name`, `status`, `cause`, `exit_code`, `signal` and the tail, never argv, a path or other files; a pass or a run with no started failing step has none (null when asked for). `run --summary` and `decide` use the text the run has just produced; only `show-run --log` reads a stored file, and re-cleans it. | A caller must not paste a log into a model prompt (untrusted, up to 5 MiB, may hold text written to steer a model). Opt-in keeps the default result and record small and unchanged. Cleaning the window before cutting means a secret cut by the window or by the share is masked first and a cut can only shorten a masked text; measuring `bytes` on the result keeps the bound true. Not redistributing shares keeps the size predictable and the rule short. Using the in-memory text (not reading the log back) avoids a second path that follows the disk; the stored-file path exists only where a stored file is the input. The header is a `const` in the schema so a caller can check it. A step with no log has an empty tail so the failure is still named. |
| D40 | `repos.<id>.declaration_policy: base_only` (user config) reads the committed declaration from the commit that `--base` resolves to, not the merge base; the merge base still anchors the changed-file list. No new `reason`, `source` or exit code: absent or unreadable at the base is `no_declaration` (10); the source stays `committed`; `declaration.read_from` says which file ran; an edit of the working-tree file is shown by `differs_from_base` (compared with the file at the `--base` commit under this policy), not refused. The base is resolved and read before the lock, so `bad_base` can precede `no_declaration`; the working-tree file is parsed only for that comparison and a failure there is `true`. The caller pins the digest it expects. `last`, `validate` and `show-declaration` read the file at `HEAD` and do **not** carry the protection. Scripts a step calls are not covered. | The first idea, exit 20 with a new reason `declaration_changed`, is a new refusal reason, which the evolution policy lists as breaking, and a new `source` value is breaking too. The conservative reading gets the protection with no break: the edit is not run, and a caller that wants it as a failure reads `differs_from_base` or declares in user config. A `fail`-class reason was rejected: nothing failed. The merge base is not an anchor a worker respects: it can move `HEAD` with `git reset --soft` and so move the merge base, while the commit the caller names with `--base` stays; reading that commit is the caller's trusted anchor, and the caller keeps the expected digest, since the policy is only as good as the base. The first text said `last` fails safe under the policy; that is wrong: `last` compares against the file at `HEAD`, which a tainted session may have changed, so a pass `last` finds is not protected, and a caller compares the pass's digest with its own `--base` run's. D5 stays the default: reading the base protects the declaration only, not a `Makefile` or test the declaration calls, so it is an opt-in with that limit stated. A package added on a branch does not run under the policy; that is the intent. The policy is keyed by the repo id from the tree's `.git/config`, which a tainted session can rewrite to map the tree to another enabled entry without the policy (or with its own declaration); this keying is older than the policy and is not closed here, so a caller checks `repo`, `declaration.digest` and `read_from` of the result or gives every enabled repo the policy, and passes a trusted `--base` (the default `HEAD` can be moved). `--base` is resolved once; `HEAD` and the merge base are read after the lock. |
| D41 | "Tainted" is defined in interface.md (anything that can write the tree may have been influenced by text the user did not write and review; taint is the caller's history, not detectable by `verifyctl`; a model-driven worker is tainted by default). `repos.<id>.step_wrapper` is a user-config argv prefix, absolute first entry, applied to every step of that repository; it is in the digest only when set (key absent otherwise), so no existing digest changes and `version` stays 1. With a wrapper set, a step whose `run[0]` starts with `-` is `invalid_declaration`, and the wrapper must end its own option parsing and read no configuration from its working directory. `--tree` on a tainted tree is acceptable only with a wrapper the user trusts, and only if the worker session itself cannot write the config, the state directory or the wrapper; the git and YAML parsing of `verifyctl` stay outside the wrapper. | The 1.0 rule left a caller that runs a confined local-model worker unable to tell whether it may run its quick check at all; the maintainer of that caller decided a wrapper is the answer. A committed declaration cannot set it, because a tainted tree would choose its own. The first entry is absolute so that no `PATH` lookup picks the wrapper. Because the step argv follows the wrapper's, a declared `run[0]` such as `--bind` could be read as a wrapper option; rejecting a leading `-` when a wrapper is set (which affects only the new key) plus a wrapper that ends its options closes that. The wrapper starts in the step's `dir`, inside the tree, so a wrapper that reads configuration from its working directory lets the tree configure its confinement. Confinement of the steps alone is not enough: a worker that can write the config, the counters or the wrapper decides what runs and what is believed. Folding the wrapper into the digest only when set follows D31's rule that a form change bumps the version: appending a key only when present is no form change for anyone without a wrapper, so earlier passes stay valid. The wrapper is the step's first process in the step's own session, so timeout, group stop, stale-step detection and `PR_SET_PDEATHSIG` apply unchanged; what weakens them is a wrapper that moves the command to another session (the existing "own session escapes" limit, A1, now in the user's hands). `verifyctl` signals by session id only. A wrapped step that cannot start the command is `fail`, not `error`/`not_started`, because only the wrapper can know. The wrapper needs the changed-file list file readable, which lies in the private state directory; that is the one exposure the doc names. `verifyctl` cannot verify that a wrapper confines anything, and says so. The wrapper is keyed by the repo id like `declaration_policy`, which a tainted session can rewrite through `.git/config`, so a caller checks `repo` and `declaration.wrapped` in the result or gives every enabled repository a wrapper; `wrapped` is true when a wrapper is configured and a declaration ran, even with zero selected steps. |
| D42 | The result gets `changed_files` (at most 200 paths and 16384 bytes of path text, byte order, relative, `x-untrusted`), `changed_files_truncated` and `changed_files_altered`, in the record and the dry run too, always present in a version that has them. Paths are shown by a rule of their own: each invalid byte, C0 or C1 control, DEL and bidirectional or invisible character becomes one `U+FFFD`, one for one, with no sequence removal; a path whose shown text is over 512 bytes is cut at a character boundary (the 16384 bytes in all also count shown text); either change counts as altered. Exact bytes remain only in the private list that steps read. A hook reads the list after the fact with `show-run RUN_ID --json`; a run that started no step has no record and so no list. | A caller needs to see what a quick check covered. The cleaning of step logs removes whole escape sequences, which is wrong for a name (it would hide characters of the name and make two different names look alike in a different way); a one-for-one mapping is simple, bounded and tells the caller that a path was altered. JSON strings cannot carry arbitrary bytes, and a lossless escape form would be a second encoding callers must learn. The byte cap, folded into `truncated`, bounds the size even when 200 paths are very long. It is in the record so `show-run` shows the same fields. |
| D43 | `--deadline DURATION` on `run` and `decide` acts as the first SIGTERM at that moment on the gateway's monotonic clock from the accepted command line, lock wait included. After the first step started it ends the run as `fail` with the new `reason` `deadline` (exit 12; the step is `interrupted`; a deadline between steps leaves the next steps `not_run`); a record written before any step ends with `reason` `deadline` and every step `not_run`; before the record it is the existing `interrupted` envelope (exit 12, no record) naming the deadline. No `error.reason`, step status or exit code is added; no config key; it is not checked after the last step ends. | The evolution policy lists a new `reason` of `fail` as additive, and a new error `reason`, `status` or exit code for an existing outcome as breaking; each state above reuses an existing shape. Counting from the accepted command line including the lock wait is what a hook with a wall-clock limit needs. The stop is not free: `kill_grace` plus up to 7 seconds for the running step (once, not per `not_run` step), then the `changed_during_run` `git status`, the record write, the end-of-run prune and, for `decide`, the summary and the counter lock wait (bounded by 5 seconds and by the remaining deadline); so a deadline is a request to stop, not an upper bound on the process time, and the doc lists the parts. A finished run is decided as it would be without a deadline. A flag, not a config key, because the limit belongs to the calling hook. |
| D44 | `show-run RUN_ID [--json] [--log STEP [--bytes N]]` reads a stored record (the `run` schema, re-serialised from the validated record) or a bounded, re-cleaned log tail. The id is validated against the run id form first (usage error) and looked up without a tree, the first match winning, skipping an unusable `runs/<repo key>` with a warning; unknown, pruned and newer-version runs are exit 10 `not_found`. `STEP` is a position when all digits, else a unique name; the log file is opened as `<nnn>-<name>.log` in the run directory, never through the record's path; the record's own `run_id` must equal the id. It reads no config. | The record directory is private on purpose and `--output` is lost if the caller is SIGKILLed; a hook with a time limit makes that likely (G4 of #21). Exit 10 `not_found` is the existing outcome for "nothing found" (D36), so no code is added. A malformed id is a usage error, so a path cannot be injected. Opening the log by constructed name, without following links and with owner checks, matches the lock-file rules; one bad repo-key directory must not break every lookup, and an id found twice is a one-in-a-billion collision not worth a rule. A step named like a number is reachable only by position, one rule instead of a flag. The run id is found, if the caller did not keep it, in the newest `run` line of `log.jsonl`. No config is read: the log was masked when written, the tail is cleaned again and masked with the built-in patterns. |
| D45 | The new and changed schemas are specified in interface.md and listed under Schema changes to land with the code; **none is added to `schemas/` by the design**, including the new `cli/decide` and `cli/show-run-log` and the `summary` definition. Each lands with the pull request that implements it. | Tests compare `run.json` (and the others) with the models the code generates, so editing them first would fail `make verify`. A new schema file would be listed by `verifyctl schema --list` and shipped in the package while the command it describes does not exist, which advertises a feature that is not there. The implementing pull request removes the "Planned" note of its section and makes the schemas, models and tests agree. |

## Deviations from the design guide

| Guide | Deviation | Reason |
|---|---|---|
| §3, §6 state | No `state.db`. Each run is a JSON record in its own directory, written atomically; `log.jsonl` is kept. | The only queries are "the newest clean pass of this repo" and "what is old". Files need no migrations, and `prune` removes a record with its logs in one step. |
| §4.3 concurrency | The per-tree lock is a kernel `flock`, not a lease in `state.db`, and a caller that cannot get it exits 20 (`busy`) after a bounded wait instead of 0 "already running". | The kernel releases the lock when the holder dies. `run` is not a periodic command, and a caller must not read "someone else is running" as a result for its own change. |
| §5 repo ids | A repo with no usable remote is `local/<name>` with a `clone` path; a `local/` entry also wins over the remote id. `run`, `validate` and `show-declaration` take no `--repo`. | D12, D13. |
| §6 audit | No `audit.jsonl`, `--actor`, `--decision-id` or `export`. | `verifyctl` takes no external action. |
| §8 hooks | No hooks in 1.0. | No consumer. Pre-run and post-run hooks are a 1.x idea; adding them is additive. `decide` (D37) is for being called from another tool's hook; it is not a hook of `verifyctl`. |

A file in the repository choosing the commands to run is not in this table: the shared rule that
repo files never choose commands is being changed for `verifyctl` and `wtctl` together, under
awkit-docs issue #110. Until then [Running repository code](#running-repository-code) is this
tool's account of the exception.

Not used, so no section applies: credentials (§7), confirmations, pending store and `--yes`
(§4.4), scheduling (`cron`), a model step or skill (§11), a TUI (§10), `reconcile` (nothing
outside the state directory is mirrored).

`verifyctl` reads config under `XDG_CONFIG_HOME` like most tools, although its config selects
commands. The stricter home-only rule of §5 guards against a caller rewriting the config, which
is outside this tool's accident-only threat model.

## Running repository code

The design guide says a tool must never execute untrusted code by default, and architecture
section 13.2 rule 6 says code from other people's pull requests is run only when the user's own
config says so, with the command never taken from the repository. `verifyctl` fits this as
follows.

- Default: nothing runs. Without a user-config entry, any repository is `not_declared`.
- The user, not the repository, makes the decision to run, per repo id.
- With `enabled: true` the user delegates the **choice of command** to the committed file. This
  departs from "never from the repository" and is limited to repos the user names.
- The enable covers whatever is checked out under that id. It is meant for the user's own
  repos and branches. A tool or automation must not run `verifyctl run` on a checkout of
  third-party code, nor on a working tree that a third-party-reading or tainted session has
  written: such a session can change the declaration or a script it calls. `verifyctl` cannot
  tell who wrote a tree.
- Loading, validating and showing a declaration never run anything, and neither does the git
  detection (spikes G1 to G3), which runs only where something is declared (D20).

This is an accident guard. An agent allowed to run commands can run them without `verifyctl`,
and can edit its config.

## Overlap with other tools that run repository code

| Tool | What it runs | Difference |
|---|---|---|
| `wtctl` bootstrap and per-repo setup scripts | setup and teardown when a worktree is made or removed | prepares a tree; says nothing about whether the code passes. The same opt-in model: a committed file for enabled repos, user config wins. |
| `gatectl` script checks | a configured command that answers allow, deny or escalate | a policy decision on an input document. A later policy could read a `verifyctl` result. |
| `jobsctl` | queued argv jobs | scheduling and supervision; a job can call `verifyctl run`. |
| git hooks, pre-commit managers, CI | checks at commit or push time | tied to git events or a forge. A declaration can call them. |
| A harness's own hooks (for example a Stop-type hook) | commands around a session's events | harness-specific, with no result record. `decide` is what such a hook can call; the caller adapts its document, and `verifyctl` depends on nothing of the harness. |

## Rejected alternatives

| Alternative | Why not |
|---|---|
| `gatectl` script checks only | Checks live in one user's config, not with the repo; there is no changed-file or package selection, no per-step result or log and no record of the last pass; and it ties running tests to a policy decision. |
| A naming convention only (`make verify-lite`) | Needs every repo to use Make and add targets; cannot select packages or follow dependencies; gives no structured result, log capture, timeout or clean stop; a missing target looks like a failure. |
| Read the declaration from the base commit | See D5. |
| `pass` with an empty package list when nothing changed | See D6. |
| A fourth result value for "nothing to do" | The three results are settled; `reason` carries the distinction. |
| `git diff` for detection | Needs the flag that hides submodule pointers and the diff options the recipe has to guard. |
| Hashing the worktree in Python instead of `git status` | Runs no git code on file content, but re-implements ignore rules and the index cache and is slow on large trees. |
| SQLite state | See the state deviation. |
| Writing step output straight to the log file | Unmasked secrets on disk and no size bound. |
| Globs in package paths | See D4. |
| Command strings run by a shell | Quoting mistakes, and no argv to show or record. |

## Schema changes to land with the code

Specified in interface.md now (D45); the #56 rows landed with that issue, the others are not
yet in `schemas/`: tests tie the existing schemas to the models, and a new file would be listed by `schema --list` for a command that does
not exist. Each is additive (a new field, a new `fail` reason or a new file) and its pull request
changes the schema, the model and the golden tests together:

| Issue | File | Change |
|---|---|---|
| #56 (done) | `defs.json` | new `summary` definition (fixed `header`, at most 10 `steps` with `package`, `name`, `status`, `cause`, `exit_code`, `signal`, `tail`; `omitted_steps`; `bytes`; `x-untrusted` on `package`, `name`, `tail`) |
| #56 (done) | `cli/run.json` | optional `summary`: `{"anyOf": [{"$ref": "../defs.json#/$defs/summary"}, {"type": "null"}]}`, not in `record.json` (the record schema is the same file, so the model marks it excluded from storage) |
| #57 (done), #58 (done) | `defs.json` `declaration_info` | `read_from` (`working_tree`, `base`, null) and `wrapped` (boolean); optional in the schema because older records lack them, always printed by a version that has them |
| #59 (done) | `defs.json`, `cli/run.json`, `cli/run-dry-run.json` | `changed_files` (array of at most 200 `x-untrusted` strings, each of at most 512 bytes of shown text and the total of at most 16384, limits the tool and the record model enforce and JSON Schema cannot express, so `maxLength` 512 is a looser bound; or null), `changed_files_truncated` (boolean), `changed_files_altered` (integer); required in the output schemas, optional with a default in the record model because older records lack them |
| #60 (done) | `defs.json` `reason` | add `deadline`; `log.json` follows, as it refers to the same definition |
| #58 (done), #57 (done), #55 (done) | `config.json` | per repo `step_wrapper` (array of 1 to 64 strings, the first matching `^/`) and `declaration_policy` (`working_tree`, `base_only`); top level `max_attempts` (integer 1 to 20) |
| #55 (done) | `cli/decide.json` (new) | the decision document of interface.md; `code` an open string with the documented list; `verified: true` implies `decision` `allow` and `result` `pass`; `block` implies `verified` false and `exhausted` false |
| #55 (done) | `cli/prune.json` | optional `counters_removed` (integer) |
| #64 (done) | `cli/show-run-log.json` (new) | the `--log --json` document; the record itself has the `cli/run` schema |

## Spikes

Run on 2026-12-21 on Linux 5.15, git 2.34.1 (Ubuntu build) and Python 3.13, in scratch
directories with a private `HOME` and `XDG_CONFIG_HOME` and no global or system git config.
macOS, WSL, other git versions and Python 3.12 were not tried.

### Git changed-file detection

A repo was given marker programs as a clean and smudge filter, a process filter,
`core.fsmonitor`, a textconv, an external diff, a pager and hooks in `core.hooksPath` and
`.git/hooks`.

| # | Probe | Result |
|---|---|---|
| G1 | control: plain `git status` and `git diff HEAD` | the clean filter, process filter and fsmonitor ran; in a second repo plain `status` ran `post-index-change` |
| G2 | recipe overrides **without** blanking filters | `status` still ran the clean and process filters, and exited 128 |
| G3 | full recipe with filters blanked and `GIT_OPTIONAL_LOCKS=0`: `status`, `ls-files`, `ls-tree`, `rev-parse`, `merge-base`, `config`, `cat-file` | no marker ran; the index was byte-identical afterwards |
| G4 | a committed gitlink | listed by the `ls-tree` comparison and by plain `diff-tree`; **hidden** by `diff-tree --ignore-submodules=all` |
| G5 | `core.worktree` planted to another directory | explicit `--work-tree` won |
| G6 | a real submodule with a hostile filter inside it | `status --ignore-submodules=all` ran neither its filter nor any hook; plain `status` ran both |
| G7 | deleted, renamed (two entries with `--no-renames`), same-size edit, newline, non-UTF-8 and leading-dash names, ignored file, stat-only change, unborn `HEAD` | all as specified in [Changed files](interface.md#changed-files) |
| G8 | `assume-unchanged` file with new content | not reported (a stated limit) |
| G9 | `~/.config/git/ignore` with the global config disabled | still applied |
| G10 | linked worktree with its own `remote.origin.url` in `config.worktree` | the worktree saw the other URL; `config --file <common dir>/config` saw the shared one |
| G11 | back-pointers of a `.git` file | linked worktree: `gitdir` names the tree; submodule: `core.worktree` set; `--separate-git-dir`: not set |
| G12 | `--depth 2` clone with `GIT_SHALLOW_FILE=/dev/null` | `merge-base` exits 1 with `Could not read` on standard error; unrelated histories exit 1 with nothing |

### Process groups, timeout and signals

A small runner started each step with `start_new_session`, read one pipe into a bounded tail,
watched for the step's exit with `waitid(..., WNOWAIT)` so the group could be signalled before
the pid was reaped, and signalled only that group.

| # | Probe | Result |
|---|---|---|
| P1 | timeout with children and a grandchild | group SIGTERM; no survivor |
| P2 | step and child ignoring SIGTERM | SIGKILL after the grace; no survivor |
| P3 | step exits, leaving a background child on the pipe | the leftover was stopped; end of output seen at once |
| P4 | 3 MB of output | 4 KiB tail kept, the end intact |
| P5 | SIGINT, SIGTERM, SIGHUP to the runner; a second SIGINT with SIGTERM ignored | group stopped; the second signal killed at once |
| P6 | a child that calls `setsid` | **survived**, and held the pipe until the bounded drain gave up |
| P7 | SIGKILL of the runner | the step **survived** |
| P8 | the step's session after the runner was SIGKILLed, with the first process alive and then gone | the members kept the session id and had start times no earlier than the recorded one (the basis of D21) |

The implementation stops the step's session, not only its first group: `timeout` and shell job
control make further groups in it. The session is read from `/proc`, and every group with a member
in it is signalled.

P6 is a limit that is documented and not worked around; P7 is detected by the next run (D21).
The survivors of P6 to P8 were stopped by their recorded pids after checking their command lines.

`os.waitid` is not available on macOS before Python 3.13. There the implementation may reap the
step first and then signal the group, accepting a theoretical pid reuse; the macOS check
(issue #18) decides.

## Residual risks

- An enabled repo runs whatever its working tree declares, including on a foreign branch.
- A process that starts its own session, or a SIGKILL of `verifyctl`, leaves processes behind.
  Without `/proc` (macOS, #18) so does any process that leaves the step's first group.
- `PR_SET_PDEATHSIG` reaches only the step's first process; the rest is caught by the next run,
  not stopped.
- With Git LFS, other filters or `core.autocrlf`, a tree can stay `dirty` until `git status`
  refreshes the index, so `last` finds nothing.
- Detection can miss changes hidden by `assume-unchanged`, `skip-worktree` or an unstaged
  submodule checkout.
- Masking covers known names and patterns only; a log can still hold a secret.
- A throwaway or second clone of an enabled remote repo is enabled too. A `local/` entry
  narrows an enable to one clone.
- `log.jsonl` and records can be edited by any process of the same user.

## Security pass

Issue #16. An end-to-end read of how input that a repository, a file name, a ref, a symlink, step
output or the environment controls reaches argv, environment, paths, logs, JSON and terminal
output, with probes that used real git and real processes in scratch directories with a private
`HOME`. The threat model is unchanged: accidents, not a cheating agent (Settled inputs). Severity
is for that model. Regression tests are in `tests/test_security.py` unless a row names another.

### Fixed

| # | Finding | Severity | Fix |
|---|---|---|---|
| S1 | A `.git/config` that git cannot read (mode 000) made `git config --file` exit 1, which was read as "not set": `show-declaration` gave exit 10 with `repo` null and `reason` `not_enabled`, where `validate` and `run` gave exit 1 (issue #16, from #8). | Low: failed closed, but the answer looked like "not enabled". | Every `config --file` read opens the file first: an unreadable one is `internal` (exit 1) in every command, a missing one is "not set". The exit code of `show-declaration` for this case changes from 10 to 1; the two others are unchanged. |
| S2 | A symlink chain of a few thousand links, in a path a repository supplies (the `.git` pointer, `commondir`, `gitdir`, `core.worktree`, a declared package path), made Python's `realpath` recurse until `RecursionError`: any command, also in a repository that is not enabled, ended with an unexpected-error exit. | Low: availability only. | `tree.real_path` lets the kernel resolve the path first (`ELOOP`) and turns a `RecursionError` into an `OSError`. A pointer that cannot be resolved is `not_a_work_tree`; a linked worktree or main checkout that cannot be resolved names no checkout (no error); a declared path that cannot be resolved is `path_missing`. A chain in an include path never gets that far: git itself stops at it (exit 128, `internal`). |
| S3 | `core.excludesFile` in the repository's config, or a file git opens by name (`info/exclude`, `info/attributes` and others), naming or being a FIFO or a device, blocked `git status` and other calls until the time limit, on every call. | Medium: a hang, in any repository, enabled or not. | `core.excludesFile` is set to `$HOME/.config/git/ignore` on every call (git's own default, so the user's ignore file still applies). Before every git call, each of `HEAD`, `index`, `packed-refs`, `config`, `config.worktree`, `info/attributes`, `info/sparse-checkout`, `info/exclude`, `objects/info/alternates` (in the git dir and the common dir where both apply) that exists and is not a regular file is `internal`, naming the file; `.gitignore` and `.gitattributes` at the tree root are `internal` only when the entry itself is a FIFO or a device, not a link to one (git opens them without following a link, so a link or a directory cannot block it). A link to `/dev/null` is accepted for the ignore and attributes files (git reads it as empty). |
| S5 | git was started in the caller's session, so a repository could make it read the terminal (`include.path` naming `/dev/tty`). | Medium: a prompt-like hang on the user's terminal. | Every git child is started in a session of its own (`new_session`), so it has no controlling terminal and the open fails at once. The gateway kills a timed-out child by its pid as before. |
| S6 | A FIFO that the pre-check cannot see (a loose ref, a file an `include.path` names) held any git call for 300 seconds. | Low: availability. | `status` and `ls-files` keep the 300 second limit; every other call (`config`, `rev-parse`, `version`, `merge-base`, `cat-file`, `ls-tree`) has `QUICK_GIT_TIMEOUT`, 60 seconds, and is `internal` when it passes. |
| S4 | A relative `HOME` made git's default ignore file a path below the tree root, a file the repository supplies. | Low: `HOME` is the caller's. | A `HOME` that is not absolute is read as `/` for git. |

### Confirmed with tests, no change

| Area | Result |
|---|---|
| Opt-in, end to end | In a repository that is not enabled, `run`, `run --dry-run`, `show-declaration`, `last` and `prune` read nothing of the committed file but its name and run no declared step; no hook, filter, fsmonitor, pager or textconv of an armed repository ran in any command, also with a FIFO named `.verifyctl.yaml`. |
| File names | Newline, leading dash, non-UTF-8, escape sequences, bidirectional controls, shell metacharacters and 250-byte names reach a step only as exact bytes in the NUL-separated changed-files file, never in argv or the environment; JSON stays ASCII and valid; no human output (stdout or stderr) holds an escape or a bidirectional control. A declared path that starts with `-` selects its package. |
| `dir` confinement | `..`, absolute paths, `.git` in any case, a symlink out of the tree, a symlink to `.git`, a file, a missing directory and a symlink loop are `invalid_declaration`; a step that replaces a later step's `dir` by a symlink out of the tree makes that step `error`, and nothing runs outside. |
| Argument and environment passing | git gets an environment built from scratch and `-c` overrides on every call; steps get argv exactly as declared (no shell, no substitution), the caller's environment minus `drop_env` and git's repository variables, and `PATH` reduced to absolute entries. `--base` is passed after `--end-of-options`. |
| State directory | Created and checked one level at a time with `O_NOFOLLOW`, owner and mode checks; logs, records and the lock file are 0600 and created with `O_EXCL` or `O_NOFOLLOW`; a pre-planted symlink, FIFO, directory or hard link is refused (`test_statedir.py`, `test_lock.py`). |
| Config includes, worktree config, attributes | `include.path`, `includeIf`, `config.worktree`, `core.attributesFile`, `.gitattributes` and `info/attributes` filters, a planted `core.worktree` and a hostile submodule run nothing (`test_hardgit.py`); a filter named in `.gitattributes` is reported by `validate` (`filters_blanked`). |
| Refs and remotes | A `--base` that starts with a dash, holds a newline or a revision search is `bad_base` and nothing else (`--end-of-options`); an `origin` that names a transport helper (`ext::`) gives no repo id and nothing runs. An unreadable `HEAD`, `refs` or `objects` is `internal` for `run` and `last` (never a pass), and an unreadable index or `objects/pack` for `run` (`last` reads neither); `validate` and `show-declaration` need none of them and do not run git beyond the config. |
| Shallow and partial clones | Only `--base HEAD` works in a shallow clone (D25); a partial clone runs no promisor remote (`test_hardgit.py`). |
| Decide, load, run | The decision is made before the lock and the file is read after it, with `O_NOFOLLOW` and a regular-file check, so the file that is read is never one that was not decided on: a file that vanishes or is swapped for a link or FIFO in between is `invalid_declaration`. The declaration is parsed once and steps run from memory, so a step that edits it changes nothing of this run. A step's `dir` is resolved again when the step starts. |
| Log content | Output is cleaned and masked in memory before anything is written; the buffer is bounded; the log name holds only the position and the validated step name. The gaps in Masking stay as documented. |

### Accepted, with the reason

| # | Finding | Severity | Reason |
|---|---|---|---|
| A1 | A step that calls `setsid` leaves the session and so escapes the group stop and the stale-step check (from #14). A second suite can start beside it. | Low | Closing it would take something every descendant inherits. Keeping the lock file descriptor open in steps would make any daemon a permanent holder of the tree's lock, and `busy` forever is worse than the accident this guards (a harness timeout that kills `verifyctl` and leaves the session). Spike P6. |
| A2 | A process of the same user can rewrite or clear the lock entry (from #14). | Low | An entry is parsed strictly and discarded when malformed; it is only ever compared with `/proc` and never makes `verifyctl` signal anything. A crafted valid entry for a live session can only make a run refuse (`stale_step`) and one that clears it removes the refusal. Anyone who can write the state directory can run commands as the user anyway. |
| A3 | A nested `.gitignore` or `.gitattributes` (below the tree root) that is a FIFO holds `git status` until the 300 second limit, then ends the command as `internal`. | Low | A FIFO can come with an archive or be made by another process, but finding every such file needs a walk of the tree. The ones at the root and in the git dir are checked. It fails closed and a second signal ends the wait. Documented in Changed files. |
| A4 | `validate` parses the committed file of a repository that is not enabled (to warn about it). | Low | Documented behaviour: it is read with the strict loader and its size, depth and event limits, as a regular file without following a link, and only checked, never run; `run`, `show-declaration`, `last` and `prune` do not read it. |
| A5 | User config is not checked for owner or mode. | Info | It selects commands, so a user who lets others write it has the same exposure as with a shell startup file. A mode check would also refuse the common group-writable umask. The config is outside the repository, so a repository cannot touch it. |
| A6 | `signal_group` reads the session's groups from `/proc` and signals them a moment later; a group that empties in that gap and whose number is reused by an unrelated process could be signalled. | Info | The step's first process is unreaped, so the session id cannot be reused, and a process group lies within one session: only a group of that session can be named, and it is looked up just before the signal. The window is the time between two system calls. |
| A7 | A hostile `.gitignore` can hide an untracked file from change detection. | Info | Ignored files are not changes by specification, and a tracked file cannot be hidden this way (only `assume-unchanged` can, a stated limit). |

The residual risks listed above were each confirmed as stated.

## Implementation notes

- Dependencies: `pyyaml` (config and declarations) and `pydantic` (validation), as the design
  guide lists them. Nothing else at run time.
- One gateway module for `git`, step processes, the clock and signals.
- `PR_SET_PDEATHSIG` is set with `ctypes` between fork and exec (`preexec_fn`), which is safe
  only while `verifyctl` starts steps from a single thread.
- Which groups of a step's session still run is read from `/proc`; a zombie does not count,
  unless only its main thread has exited. Without `/proc` (macOS, #18) it cannot be told, so
  every stop takes the whole grace and reaches the first group only.
- Modules: `tree` (locate the working tree and repo id), `hardgit`, `changes`, `declaration`
  (opt-in, loading), `describe` (`validate` and `show-declaration`), `select`, `runner`, `logs`,
  `logtail` (`log_tail`: window, clean and mask, then cut; reused by `decide` and `show-run --log`),
  `summary` (the failure summary of D39), `showrun` (D44: the lookup of a run by id and the log tail), `records`, `lock`, `config`, `cli`, with `declschema`
  (the shape of a declaration), `recordschema` (the shape of a record), `schemadoc` (the shipped
  schemas), `duration` and `yamlio` (strict YAML) as helpers of `config` and `declaration`, and `statedir` (private state
  directories) for those that keep files.
- A step's log is processed after the step, from the buffer: the sink only appends, so the loop
  that watches the timeout never waits. A 5 MiB log takes a few seconds; pathological output of
  that size can take ten to fifteen.
- Masking looks before and after escape removal, because removal can take the first character of
  a secret with it (`ESC [` in front of a token) and can also join a secret a colour code split.
- A key block without its end is not masked to the end of the output: the end is what a log is
  kept for.
- Masking has gaps that are documented, not closed (interface.md, Masking): a stray escape
  introducer with a colour code inside a token, a token split by an invisible or control
  character or a bad byte, a URL password holding both `@` and `/`, `?` or `#`, and a secret
  longer than 64 KiB cut by the buffer. Closing them would take more guessing about what was
  meant, or holding more raw output.
- A record is checked against its shape both before it is written and after it is read, so
  `prune` and `last` never act on a document they only half understand.
- `lock.py`: the lock key is the device and inode of the tree root, not its path, so a bind
  mount shares one lock. `run` holds the lock until the result is delivered (`Outcome.release`);
  a waiting run polls `flock(LOCK_NB)` every 50 ms so that a signal ends the wait. `prune` asks
  whether a run is going by a shared, non-blocking `flock` on the lock file (held means going)
  and by the recorded step; what it cannot read safely counts as going. The tree of a record is
  looked up by path at prune time: one that was renamed, moved, replaced or deleted has no lock
  to find, so its record is not protected.
- The hardened recipe needs a `live` regression test with marker programs, as in G1 to G3.
- `run` (`run.py`) composes the modules and decides only order and outcome. A result is
  decided in one place, after the steps: `pass` needs a step that ran, every step `pass`, no
  signal and no selected package without the tier. A signal is counted for the whole command
  (before the first step too, with a second one aborting at once until the first step starts);
  SIGTERM and SIGHUP end any command as SIGINT does. A signal that arrives after a step started
  gives `fail`, `interrupted`, also when the last step passed. One before the first step is an
  `interrupted` error; if the run directory exists by then, its record ends as `fail`,
  `interrupted` with every step `not_run`. After the run directory exists a second signal never
  aborts: the record always ends as `fail`, `interrupted`, not `incomplete`.
- The result is final once its record is written. Signals are read after the tree check and
  just before that write; a later one is counted but changes nothing. `run` keeps its handlers
  until stdout and `--output` have been written (`Outcome.release`), so stdout, `--output`, the
  record and the exit code always agree. A failed progress write of the record between steps is
  a warning: every step still runs, and only the final write decides (its failure is exit 1,
  never `pass`). `--output` is checked before any step runs: a parent directory that is missing
  or not a directory is a `usage` error.
- A step log that cannot be written is a warning on stderr: the step keeps its status and its
  `log` is null. A tree whose state after the last step cannot be read counts as
  `changed_during_run`, so a clean pass never rests on a check that could not be made. A step
  whose `dir` no longer resolves inside the tree when it starts is `error` and is not run.
  Why a step is `error` goes to stderr, as the result has no field for it.
