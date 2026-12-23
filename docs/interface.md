# verifyctl: interface

This document is the normative specification of `verifyctl`'s command line, files and JSON.
Where another document or the code disagrees with it, this document wins. The `schemas/`
directory describes the same JSON shapes. Reasons for the choices are in
[`design.md`](design.md). Issues and other repos link to the headings here, so a heading is a
stable anchor and is not renamed.

**Status: stable (1.0).** The interface is frozen; changes follow
[Schema evolution](#schema-evolution).

**Post-1.0 additions for callers that run from a hook** (issues #55 to #60 and #64) are in this
document and in the installed `verifyctl`: `decide`, `--summary`, `declaration_policy`,
`step_wrapper`, `changed_files`, `show-run` and `--deadline`. Every addition is additive under
[Schema evolution](#schema-evolution); none changes an existing exit code, `reason` or enum
(`deadline` is a new `reason` of `fail`, which the policy lists as additive).

**Further post-1.0 additions** (issues #69, #72 to #77 and #79) are specified the same way: each
has a "Planned" note naming its issue, which the implementing pull request removes. They are the
[repository binding and `repo_defaults`](#binding-an-entry-to-its-repository) (#69, done),
[hooks](#hooks) (#72, done), [labels](#labels) (#73, done), the [`runs`](#runs) command (#74, done),
[`validate --probe`](#validate) (#75, done), [parallel packages](#parallel-packages) (#76, done),
[`globs`](#globs) (#77, done) and the [per-repo overrides](#config) (#79, done). Each is additive: a new
optional key, flag, field or command, or a new `reason` of `fail`; none changes what an existing
configuration, declaration or call does.

## Concepts

`verifyctl` runs the checks a repository declares and reports the result.

- **Declaration:** the `lite` and `full` steps of a repository, optionally per package.
- **Tier:** `lite` or `full`. A tier never includes the other.
- **Step:** one command, given as an argv array.
- **Package:** a named part of a repository with its own paths, steps and dependencies.
- **Run:** one execution of one tier in one working tree.
- **Working tree:** the directory `run` operates on (a main checkout or a linked worktree).

`verifyctl` protects against accidents. It does not defend against a caller or an agent that
sets out to fake a result. It needs no forge, network or remote, holds no credentials and calls
no model.

## Running repository code

Running a declared step is running code chosen by the repository or by the user, with the
caller's full environment and permissions. `verifyctl` is not a sandbox.

- By default it runs nothing. There is no built-in, guessed or detected command.
- A committed [declaration file](#declaration-file) is used only when user config
  [enables](#opt-in) that repository. A repository cannot enable itself.
- A [user-config declaration](#user-config-declaration) is the user's own and needs no enable.
- Enabling a repository trusts whatever is checked out in every working tree and clone that
  has that repo id, including a branch or pull request from someone else. To limit an enable to
  one clone, use a [local repo id](#repo-identity).
- **A tool or automation must not run `verifyctl run` on a checkout of third-party code, nor on
  a working tree that a [tainted](#tainted-trees-and-the-step-wrapper) session has written,
  unless every step runs inside a [step wrapper](#step-wrapper) that the user has set up to
  confine it.** Such a session can change `.verifyctl.yaml` or a script it calls, and without a
  wrapper the steps run unsandboxed. `verifyctl` cannot tell who wrote a tree, and cannot tell
  whether a wrapper confines anything.

### Tainted trees and the step wrapper

**Tainted.** A working tree is **tainted** when anything that can write to it may have been
influenced by text the user did not write and review: a session or process that read third-party
or downloaded content (web pages, vendored or generated files, issue and pull request text,
another user's branch, tool output from such sources) and could then write files, or a session
whose output was never reviewed before it reached the tree. A model-driven worker is tainted by
default, whatever it was told. A tree is also tainted when it holds a branch of someone else.
A tree is not tainted only because a human or a trusted tool wrote it. Taint is a property of
the caller's history, not of the tree: `verifyctl` cannot detect it, so the caller decides, and
when in doubt a tree is tainted. Everything in a tainted tree is then chosen by an attacker as
far as the checks go: `.verifyctl.yaml`, a `Makefile`, test files, a script a step calls, a
dependency manifest, a git config file. Running a step runs that code with the caller's
permissions.

What follows from it:

1. Without a step wrapper, do not run `verifyctl run` on a tainted tree.
2. With a [step wrapper](#step-wrapper) that the user trusts to confine the step (no network, no
   access to credentials, home, config or the state directory; write access only to the tree; the
   changed-file list read-only), a check on a tainted tree is acceptable, and so is `--tree` on a
   worker's tree. This holds only if **no configured [hook](#hooks) reads or executes anything
   under the tree**: a hook is not wrapped, so a hook that runs a tree's script or reads its
   configuration is unconfined repository code and must confine itself.
3. The confinement must cover the **session that wrote the tree**, not only the steps: if the
   worker can write the user config, the state directory (records, counters) or the wrapper
   itself, it chooses what runs and what is believed. A caller that cannot guarantee that does
   not run `verifyctl` on that tree at all.
4. Keep the declaration out of the tree's reach as well: use a
   [user-config declaration](#user-config-declaration), or [`declaration_policy:
   base_only`](#declaration-policy) with a `--base` the tainted session could not write. The
   policy and the wrapper are keyed by the repo id, which for an entry **without** a binding is
   derived from the tree's `.git/config` and which a tainted session can rewrite. Close that
   with [a binding](#binding-an-entry-to-its-repository) (`clone` on every entry that matters,
   and `repo_defaults.require_clone`) and with `repo_defaults` for the wrapper and the policy.
   What that does and does not protect is stated there; a caller that has not set them up
   checks `repo` and `declaration.wrapped` in the result (see [Declaration
   policy](#declaration-policy), limits).
5. Treat everything `verifyctl` prints from such a run as untrusted text; use the
   [failure summary](#failure-summary) to show it to a model.

What a wrapper does not protect, and what stays true with one set: `verifyctl` is not a sandbox
and cannot verify that the wrapper confines anything. `verifyctl` itself runs `git` on the tree,
with the hardened invocation of [Working tree](#working-tree) (no repository hook, filter,
fsmonitor, textconv or pager; explicit git dir and work tree; an owner check), and parses
`.verifyctl.yaml` with the strict, bounded loader; neither runs inside the wrapper, and a
tainted tree still reaches git's and the YAML parser's own code. A tree that is not owned by the
effective user is refused as for any tree. The wrapper does not hide the caller's environment
unless it or `drop_env` does. A wrapper cannot undo what a check is allowed to do through the
paths and channels the user left open.

#### Step wrapper

`repos.<id>.step_wrapper` (user config only; a committed declaration cannot set it and has no
key for it) is an argv prefix that is put in front of the `run` argv of **every** step of that
repository, in every tier, including a user-config declaration and a committed one. The first
entry must be an absolute path (no `PATH` lookup: a wrapper found through `PATH` could be one
the tree planted), no entry holds NUL, and the list is not empty. Absent means no wrapper (the
default, and what 1.0 does).

What the wrapper must do, as a condition of the guarantees below:

- **End its own option parsing.** The step's argv follows the wrapper's, so the wrapper's last
  entry must be what ends its options (usually `--`), as in `[/usr/local/bin/confine,
  --no-network, --]`. To make that sufficient, a declaration that has a wrapper applied is
  `invalid_declaration` when a step's `run[0]` starts with `-` (checked when the declaration is
  loaded, for every step). This affects only setups that set the new key.
- **Not read configuration from its working directory.** The wrapper is started with the step's
  `dir` as its working directory, which is inside the tree and so may be tainted; a wrapper that
  reads a config file, profile or plugin from the working directory lets the tree configure its
  own confinement.
- **Pass on the exit status** of the command, and pass on SIGTERM or die with it; run the
  command as an ordinary child, or as the init of a PID namespace; not move it to another
  session (see below).

How the wrapper composes with the rest of [Step execution](#step-execution):

- **Argv.** The process started is `step_wrapper + run`. The step's `run[0]` is looked up by the
  wrapper, not by `verifyctl`: the `PATH` rule of Step execution applies to the environment the
  wrapper gets, not to a lookup `verifyctl` makes. A command the wrapper cannot start makes the
  wrapper exit non-zero, so the step is `fail` (not `error` with `not_started`, which is kept for
  a wrapper or a `dir` that `verifyctl` itself could not start).
- **`dir` and environment.** The wrapper is started with the step's `dir` as its working
  directory, with the [step environment](#step-environment) (`VERIFYCTL_*` variables and
  `drop_env` as without a wrapper). `VERIFYCTL_TREE` and `VERIFYCTL_CHANGED_FILES` name paths
  that the wrapper must make visible, the tree writable as the user decides and the changed-file
  list file read-only (it lies in the private state directory, which is otherwise not exposed), or
  the step cannot read them. The `dir` checks are unchanged.
- **Timeout and stop.** The wrapper is the step's first process, in the step's own session and
  process group, so timeout, signals, leftover stopping, the `PR_SET_PDEATHSIG` request and the
  [stale-step check](#locking) apply to it exactly as to an unwrapped step. `verifyctl` still
  signals only process groups of the session it created, by id, never by name. The step's exit
  status is the wrapper's.
- **What weakens the stop guarantees.** A wrapper that moves the command to a session of its own
  (`setsid`, a daemonizing helper) takes it out of the step's session: it is not stopped at a
  timeout and the stale-step check cannot see it, the limit of Step execution ("only a process
  that starts its own session escapes"), now caused by the user's wrapper. A wrapper that makes
  a PID namespace whose init is its first process (as sandbox tools do), or that runs the command
  as an ordinary child and exits when it exits, keeps the guarantees: when the first process is
  stopped, so is everything in it.
- **Digest.** The wrapper is part of the [declaration digest](#declaration-digest) when set,
  and only then.
- **Result.** `declaration.wrapped` is true when a wrapper is configured for the repository and a
  declaration ran, even if selection yields zero steps (then no step was wrapped); false when
  none is configured or no declaration was found. `steps[].argv` stays the declared argv without
  the wrapper.
- **Keyed by the repo id.** The wrapper is looked up by the repo id. For an entry without a
  [binding](#binding-an-entry-to-its-repository) the id is derived from the tree's
  `.git/config`, which a tainted session can rewrite (for example with `git remote set-url`), as
  for `declaration_policy`: a run then uses the configuration of another repository, possibly one
  with no wrapper. Three things close this, and what is left is stated in
  [Binding an entry to its repository](#binding-an-entry-to-its-repository): a binding (the
  tree of a bound entry has that entry's id whatever its config says), a
  `repo_defaults.step_wrapper` that every entry gets unless it sets its own, and
  `repo_defaults.require_clone`. A caller that has not set them up checks `repo` and
  `declaration.wrapped` in the result.
- **Default wrapper.** `repo_defaults.step_wrapper` is the wrapper of every entry that sets none
  (an entry's own replaces it; it cannot be removed per entry). Everything above applies to the
  effective wrapper.

## Repo identity

Every working tree has one **repo id**, the key of its `repos:` entry. `run`, `validate` and
`show-declaration` derive it from the working tree; no flag overrides it there.

1. **Local or bound entry.** If a `repos:` key that has a `clone` path (a `local/` key always has
   one; on any other key it is a [binding](#binding-an-entry-to-its-repository)) names the
   root of a working tree of the same repository (the same canonical git common dir), that key is
   the repo id. Two `local/` entries, or two bound entries, for one repository are
   `invalid_config`. Only a command that derives a repo id from a
   working tree resolves `clone` paths, and only those that exist; `last --repo` and `prune` do
   not. A `local/` entry wins over a bound entry of the remote id of the same repository
   (`validate` warns `remote_entry_shadowed`).
2. **Remote.** Else, if the remote `origin` has a URL with a host, the id is
   `host/<full project path>`: the host in lower case, a default port dropped, userinfo and a
   trailing `.git` removed. `https`, `http`, `ssh`, `git` and scp-like `user@host:path` forms
   are understood. The URL is read from the `config` file of the common dir and the files it
   includes, so worktree-level config (`config.worktree`) does not change the id, without
   `insteadOf` rewriting and without reading ssh host aliases. Conditional includes are evaluated
   with the common dir as the git dir, so every worktree gets the same answer (`onbranch` means
   the branch of the main checkout). Of several URL values the first counts, as for a fetch. No
   id is given when any value is empty (newer git resets the list there), or when a file that
   supplies a value lies, by its path or by what it resolves to, outside the common dir and
   inside a working tree of the repository: a branch could change such a file and so choose
   its own id. The same holds for a file that has an include directive (`include.path`,
   `includeIf.<condition>.path`), as it chooses which file supplies the value. "By its path"
   covers the file and each directory the path passes through, however the tree is reached
   (only the directory holding each is resolved); a directory that holds the common dir does
   not count. The working trees are the current tree, the main checkout and each linked
   worktree named by a `<common dir>/worktrees/*/gitdir`. The main checkout is the parent of a
   common dir named `.git`, else the `core.worktree` of the common dir's `config`. A path outside the characters of a local id (below) gives no id,
   and so does the host `local`, which only rule 1 can name. The scp-like form is a `:` before
   the first `/`, with or without `user@`. So that the id cannot name another host than the one
   git contacts, a URL also gives no id when it holds a space, a control or non-ASCII character
   or any of `? # \ % [ ]`, has more than one `@` before the path, or is longer than 2048
   characters. An empty path segment, so also a trailing `/`, is outside the characters.
   Further, these give no id:
   - a host that holds a character other than a letter, a digit, `.` and `-`, or does not start
     with a letter or a digit;
   - a port that is empty, `0`, starts with `0` or is above 65535;
   - an scp-like form whose host is `file`, `http`, `https`, `ssh` or `git`, also with `user@`
     (it reads as a mistyped URL);
   - an scp-like form whose path starts with `:` (as in `helper::address`).
3. **None.** Else (no `origin`, or a local path or `file` URL) the working tree has no repo id.
   Nothing can be declared or enabled for it until a `local/` entry names it.

A local id is `local/<name>`, where `<name>` is one or more `/`-separated segments of
`[A-Za-z0-9._-]` other than `.`, `..` and `.git`. It works with or without a remote, and it
wins over the remote id of the same repository (`validate` warns `remote_entry_shadowed`). Its `clone`
is the root of the main checkout or of a linked worktree (it may be a symlink to it); a leading
`~/` is expanded.
Because identity is the common git dir, a linked worktree always has the same repo id as its
main checkout. A `clone` that does not exist, or is an empty directory (an unmounted mount point),
matches nothing and only warns (`validate`: `clone_missing`), so a stale entry does not stop
commands in other repositories. A `clone` that exists but whose common
dir cannot be derived (no `.git`, so also a directory below a root;
a `.git` that is a symlink, malformed or points nowhere; a path that cannot be examined, such as
one below a directory that cannot be searched) is a binding that cannot be checked:
see Fail closed below. Its working tree is not run through the health checks of [Working
tree](#working-tree) (owner, back-pointer): the tree that is run has passed them, and a match is
the same directory.

### Binding an entry to its repository

The remote id of rule 2 comes from `remote.origin.url` in the tree's own git config, which a
session that can write the tree can rewrite (`git remote set-url`, `git config`). The run then
maps to another entry of the user's config, one that may have no `declaration_policy`, no
`step_wrapper`, or its own user-config declaration, and the protections of the entry the caller
meant are off. A **binding** and **defaults** close this for a user who sets them. Both are user
config only; a committed declaration has no key for either.

- **Binding: `clone` on any entry.** `repos.<id>.clone` (absolute or `~/`, as for `local/` ids),
  until now allowed only on `local/` ids, is allowed on every entry and then **binds** the entry
  to one repository: the one whose common git dir is that of the working tree at `clone`. The
  path may be the main checkout or any linked worktree of it; bind the **main checkout**, not a
  worker's worktree (which comes and goes). Nothing else changes for a `local/` entry.
- **How a binding is compared.** The common git dir of a `clone` is found **structurally**, not
  with the health checks of [Working tree](#working-tree): `<clone>/.git` that is a directory is
  the common dir itself (a `commondir` file in it is ignored, so writing one cannot shed the
  binding); a `.git` file is followed to its git dir, and when that dir has a `commondir` file and is `<common>/worktrees/<x>`
the common dir is `<common>`, taken from the path: the content of that file is session-writable
and is not read either (a git dir with no `commondir` file is its own common dir, whatever its
parent is called, as `locate` reads it). A `clone` that is **itself a bare repository** (#85)
  is read the same way, but only when `.git` is absent (`ENOENT` or `ENOTDIR`): a directory with
  **no `.git` entry** that has a `HEAD` file and `objects` and `refs` directories is its own
  common dir (a `commondir` file in it is ignored, and `core.bare` is never read). With **any**
  `.git` entry the shape is not considered and the reading above applies as before #85 (a
  directory or a regular file is read; a symlink, fifo, dangling or garbage entry is
  unreadable), so a checkout that holds files named `HEAD`, `objects` and `refs` binds as it
  always did. A linked worktree's git dir (`<common>/worktrees/<x>`, which has no `objects`) is
  not a bare repository. A bare repository whose directory is itself named `.git` is not
  supported (it fails closed): that name is what tells a checkout's `.git` directory from a bare
  repository. Two common dirs
  are the same when they are the same directory, by **device and inode** (as the lock key is), so
  a file system that spells a path another way (case folding, normalisation, a bind mount) still
  matches. The tree being run still has to pass every check of Working tree.
- **A bound tree has its entry's id, whatever its git config says.** Rule 1 applies to bound
  entries as to `local/` ones: a tree whose common git dir is that of a `clone` has that entry's
  key as its repo id, before the remote is read. Rewriting `remote.origin.url` changes nothing.
  Two bound entries matching one tree are `invalid_config` (exit 2; `decide` maps it to `allow`
  with `verified` false, so a session that can make a tree match two entries can deny the check,
  not fake it).
- **A bound entry is never reached by another tree.** When rule 1 found no entry and the
  derived remote id is the key of an entry that has a `clone` (so the tree is another clone of
  that repository, a copy, or a tree whose git dir was replaced), the tree has **no repo id**, as
  in rule 3. The result is the existing `not_declared` with `reason` `not_enabled` (exit 10) when
  a committed file exists, and `no_declaration` (exit 10) otherwise; `repo` is null and a line on
  stderr says why (an entry is bound to another checkout, or `require_clone` is on and the entry
  has no `clone`). It is never mapped to another entry. `show-declaration` and `last` print the
  same line on stderr; their output and exit codes are unchanged.
  `validate` warns `no_repo_id` (its message then says an entry is bound to another checkout)
  and, when a committed file exists, `not_enabled`. (A second clone of a `local/` entry's
  repository already gets this, [D12](design.md).)
- **Fail closed.** When rule 1 found no entry and **any** entry with a `clone` has a `clone` path
  that exists but whose common dir cannot be determined (a `.git` that is unreadable, malformed
  or points nowhere, or no `.git` at that path and no bare repository either, or the path cannot be examined), the tree has no repo id as above, whatever its
  remote says: a binding that cannot be checked must not become a way round it. A `clone` that
  does not exist at all (only `ENOENT` and `ENOTDIR` say so), or is an **empty directory** (an
  unmounted mount point), only warns (`clone_missing`, which `validate` also gives for the
  unreadable one), so a stale entry does not stop other repositories. Every other existing
  `clone` that gives no common dir stays fail closed, also an inode of 0, which is no identity. This also tightens a
  damaged `local/` clone, which used to match nothing (see the release note in D46). A caller that
  expects a bound tree must treat `repo: null` as a failure: a session that can write a bound
  bare clone's directory can make its worktrees fail closed (e.g. `<bare>/.git` as a symlink,
  fifo or garbage), which gives `repo: null` (exit 10, which `decide` allows).
- **`repo_defaults`.** A top-level `repo_defaults` mapping holds `declaration_policy`,
  `step_wrapper` and `require_clone` (and `hooks`), with the same values as the
  per-repo keys; any other key is `invalid_config`.
  Inheritance is **per key**: an entry that sets `step_wrapper` still gets the default
  `declaration_policy`, and one that sets `hooks.pre_run` still gets the default `post_run`. This
  holds for every entry, enabled or holding a user-config declaration. A default wrapper or hook
  can be replaced per entry, not removed; a default policy can be overridden per entry, including
  by `working_tree`. The digest, `declaration.wrapped` and the step argv follow the effective
  values.
- **`repo_defaults.require_clone: true`** makes an entry without a `clone` count as absent: it
  enables nothing, its user-config declaration is not used and its hooks do not run, so the tree
  has no repo id as above (`not_enabled` or `no_declaration`). With no entry bound at all, every
  entry counts as absent and `validate` warns (`not_enabled`, naming `require_clone`). Set it once
  every entry that matters is bound.
- **Same outcomes only.** No `reason`, error code, `source` or exit code is added. Entries without
  a `clone`, with `require_clone` off, behave as in 1.0.

**What it guarantees, exactly.** Only a binding together with `require_clone` closes the bypass:
every entry is then reachable only by a tree whose git dir is its own. Without `require_clone`, a
session that **replaces the git dir** of its tree (or sheds a binding in a way the structural
comparison and the fail-closed rule do not catch) and rewrites the URL reaches an **unbound**
entry B; `repo_defaults` then still give B the policy, the wrapper and (from #72) the default
hooks, but B's own `enabled`, user-config declaration and (from #72) its own hooks apply, and a
hook runs unwrapped.
The guarantee is "no unprotected run of the wrong entry", **not** "verification is enforced": the
outcomes above are exit 10, which `decide` maps to `allow` with `verified` false. A caller that
expects a bound tree treats `repo: null`, `not_enabled` or `no_declaration` as a failure, never as
"nothing to do".

By case (design.md, D46, lists the attack cases, including the `commondir` rewrite):

| Tree | With a binding on the real entry | Notes |
|---|---|---|
| The bound checkout or a linked worktree of it | its own entry, whatever `remote.origin.url` says | `.git/config`, `GIT_*` variables and `config.worktree` do not change it: the git dir is compared, the id is not read; a `commondir` written into the bound `.git`, or into `.git/worktrees/<x>` of a bound linked worktree, is ignored |
| A copy, another clone or a tree whose `.git` was replaced, with the true URL | `no_repo_id`: `not_enabled` / `no_declaration` | a second clone needs its own entry |
| The same, URL rewritten to an **unbound** entry B | B applies, with the defaults, **unless `require_clone`**; (from #72) B's hooks run unwrapped | only binding plus `require_clone` prevents this |
| The same, with `require_clone` | `not_enabled` / `no_declaration` | |
| A bound `clone` that exists but cannot be read | no repo id for every tree that matched no entry (fail closed) | `validate` says which entry |
| A repository with no remote and a `local/` entry | unchanged | the entry's `clone` already binds it |
| A `clone` that names a bare repository | the linked worktrees of that repository keep its entry, as for any bound clone | #85: structural, by device and inode, read only when there is no `.git` entry (with one, the `.git` reading applies as before); a worktree's git dir, or a directory that is no git dir is unreadable (fail closed) |

It does **not** protect against a session that can write the user config, the state directory,
the wrapper, a hook or the binding's target; a session that can write the common git dir of the
bound repository (every linked worktree can) and attach another tree to it by a back-pointer,
which gives that tree this identity; or whoever controls the caller's environment
(`XDG_CONFIG_HOME`, `HOME`, `VERIFYCTL_CONFIG`) and so the config file that is read.
A tree that holds a copy of the bound git dir is another tree, and one that **replaces** its own
git dir has no binding; both are the rows above. A variable
that must be withheld from tainted code goes in the **global** `drop_env`, unless the entry is
bound and `require_clone` is on (then `extra_drop_env` is reliable). A caller that moves or
recreates the bound directory must set the new path.

## Declaration

### Declaration file

`.verifyctl.yaml` at the root of the working tree. It is read **from the working tree**, not from
the base commit (unless the user sets [`declaration_policy: base_only`](#declaration-policy));
the result reports whether it [differs from the base](#differs-from-the-base).
It must be a regular file (not a symlink) of at most 256 KiB. YAML anchors, aliases and
duplicate keys are rejected, and the other YAML rules of [Config](#config) apply (one document,
the nesting and event limits, only plain decimal numbers). The file of a repository that is not
enabled is never parsed by `run`.

Schema: [`schemas/declaration.json`](../schemas/declaration.json).

| Key | Required | Meaning |
|---|---|---|
| `version` | yes | the integer `1` |
| `lite`, `full` | no | repo-wide [steps](#steps) |
| `packages` | no | map of package name to [package](#packages) |
| `parallel_packages` | no | boolean, default false: allow independent packages to run at the same time ([Parallel packages](#parallel-packages), #76) |

A declaration must hold at least one of `lite`, `full` and `packages`. A single-package
repository uses only the top-level `lite` and `full`:

```yaml
version: 1
lite:
  - run: [uv, run, ruff, check, .]
full:
  - run: [make, verify]
    timeout: 30m
```

See [`examples/`](../examples/) for both forms.

### Steps

A tier is a list of steps, run in order.

| Key | Required | Meaning |
|---|---|---|
| `run` | yes | argv array: a non-empty list of strings without NUL; the first is not empty |
| `name` | no | `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, unique within its list after defaults are filled in; default `step-<n>` (1-based) |
| `dir` | no | working directory, relative to the tree root; default `.` |
| `timeout` | no | a [duration](#durations) above zero; default `step_timeout.<tier>` |

`run` is never a string, is never passed to a shell by `verifyctl` and has no template
substitution. A step that wants a shell names one (`[sh, -c, "..."]`). `dir` must resolve,
following symlinks, to a directory inside the working tree, and neither as written (in any
letter case) nor as resolved names `.git`. This is checked for every step of the declaration
when it is loaded, so a missing directory makes the declaration invalid; so does a path the
system itself cannot resolve (a symlink loop, or more symlinks than it follows). The strings of
`run` are passed as they are; neither they nor a path may hold a surrogate code point.

An **empty list** (`lite: []`) states that there is deliberately nothing to run for that tier.
A **missing** tier states nothing, and see [outcomes](#outcomes).

### Packages

Package names follow the step name grammar; `auto` and `all` are reserved.

| Key | Required | Meaning |
|---|---|---|
| `paths` | yes, unless `globs` is set | non-empty list of directories or files, relative to the tree root |
| `globs` | no | non-empty list of [glob patterns](#globs), at most 32 |
| `depends_on` | no | list of package names this package depends on |
| `lite`, `full` | no | the package's [steps](#steps) |

A package holds at least one of `paths` and `globs`. A path is compared by whole path
components: `libs/core` matches `libs/core` and everything
below it, not `libs/core2`. `paths` has no globs (a `*` there is a literal character, as it has
been); patterns go in `globs`. One trailing `/` is dropped. A path is rejected
when it is absolute or has an empty, `.`, `..` or `.git` component (so `.`, `./x` and `x//y` are
invalid). The check is on the text only: paths are compared with the names git prints and
nothing is opened. A path that does not exist is allowed (a deleted directory still matches) and
`validate` warns. Paths of
different packages may overlap. A `depends_on` name that is not a package is invalid.
Dependency cycles are allowed and do not loop.

#### Globs

`globs` lists patterns for layouts with many sibling directories of one shape. It is a new key
next to `paths`; `paths` is unchanged, byte for byte. A declaration that uses `globs` needs a
`verifyctl` that knows the key (an older one rejects it). A package matches a changed file when
**any** of its `paths` or `globs` does.

- **Dialect.** A pattern is `/`-separated components, relative to the tree root, matched as text
  against the paths of the [changed files](#changed-files) as git prints them (the exact bytes;
  nothing is opened, so no symlink is followed). In a component, `*` matches any run of
  **bytes**, also none and also a leading `.`, but never `/`; a component that is exactly `**`
  matches zero or more whole components. Nothing else is special: no `?`, character class, brace
  or negation, and no escape. The characters `? [ ] { } \ !` are refused so that the dialect can
  grow, and so is `**` inside a longer component. Matching is **case-sensitive** and compares
  bytes of the UTF-8 pattern with the bytes of the path, with no Unicode normalisation (a file
  system that folds case or normalises can list a name spelled differently from the pattern, which
  then does not match; files that match no package select every package, so the error is towards
  running more).
- **Prefix rule, as for `paths`.** A pattern matches a changed path when it matches the path **or
  some ancestor of it** (a leading run of its components): `libs/*` matches `libs/core/a.py`
  (through `libs/core`), `**/tests` matches `a/b/tests/x.py`, and `plugins/*/src` matches
  `plugins/a/src/main.c`.
- **A changed entry listed as one entry** (a submodule, symlink or nested repository,
  [Selection](#selection) step 4; a regular file is never one, since `**/tests` could match
  below any file name and every change would select its package; a symlink is told from a file
  by the mode git holds, or by an `lstat` of an unstaged or untracked path; the `lstat` follows
  the links in the directories above the path, so a path below a directory replaced by a symlink
  may be marked an entry: it can over-mark, which selects more, and never under-marks) with
  components `e1 .. en` makes a package matched when a
  pattern of components `p1 .. pk` **could match a path strictly below it**: there is a `j < k`
  such that `p1 .. pj` match `e1 .. en` exactly (a `**` takes zero or more of them) and
  `p(j+1) .. pk` hold at least one component that is not `**`. The entry's components must all be
  consumed and a real component must remain. A test pins this (for example `vendor/*/src` is
  below `vendor/sub`, `vendor/**` is not below it and matches it).
- **Validity, checked when the declaration is loaded.** A pattern is a non-empty string without
  NUL, control character or surrogate; not absolute; with no empty, `.`, `..` or `.git` component
  (a `*` or `**` component can match a changed path, but never a path with a `.git` component, as
  none is ever listed); **not made only of `*` and `**` components** (it would match every file, a
  catch-all package that [D3](design.md) rules out); at most 256 bytes, 16 components, 4 `*` in
  one component and 4 `**` in one pattern; a package has at most 32 patterns and a declaration at
  most 256. The 256 bytes are UTF-8 bytes (the JSON Schema `maxLength` counts characters, so it
  admits more), and the loader also refuses what the schema's `$` would let through, such as a
  trailing newline. A trailing `/` is dropped as for `paths`. A violation is `invalid_declaration`, naming
  the key and the package, never the value. Matching uses no regular expression, so it cannot
  backtrack badly. The cost of a selection is linear in the changed paths times the packages: a real
  run stops at the first changed path that selects every package, a dry run (which reports
  counts) goes through them all, trying a glob only for paths that start with its first literal
  component.
- **What `validate` and a dry run show.** Plain `validate` checks the shape only. `validate
  --probe` ([validate](#validate)) lists the tracked files and warns `glob_unmatched` for a
  pattern that matches none of them (#75): a finding, never a failure, since a package may be
  created later.
  `run --dry-run` adds a `selection` field ([Run result](#run-result)): for every declared package
  whether it is selected and why, how many changed files it matched, and, for a package with
  `globs`, the count per pattern (a file counts once for the package and once for each pattern
  that matches it). A pattern that matched nothing shows `0`. The `glob` strings
  echoed there are shown with the path-text rule of [Changed files in the
  result](#changed-files-in-the-result) and marked `x-untrusted`; patterns are sorted by bytes.
- **Digest.** `globs`, sorted by bytes, are part of the [declaration digest](#declaration-digest)
  when a package has them, and absent from it otherwise.
- A root `.verifyctl.yaml` that changed still selects every package, even one whose pattern
  matches it.

### User-config declaration

`repos.<id>.declaration` holds a mapping with the same shape as the file. When present it is used
instead of the file, whole: nothing is merged, and the file is not read. It needs no enable.
Its shape is checked with the config, so a bad one is `invalid_config` whatever repository the
command runs in. Its `dir`s are checked against the tree when it is used
(`invalid_declaration`).

### Opt-in

`repos.<id>.enabled: true` allows the repository's committed file to run. The default is false.
Only user config enables. Whoever chooses the config file (`--config`, `VERIFYCTL_CONFIG`, `XDG_CONFIG_HOME`, and
[`HOME`](#environment) when `XDG_CONFIG_HOME` is unset or relative) chooses what is enabled; apart from that, no environment variable, flag, default or repository
file can enable a repository.

`.verifyctl.yaml` is called the **committed file** even while it is untracked. It **exists** when
`lstat` finds anything of that name at the tree root.

### Declaration digest

Every record holds `declaration.digest`: `sha256:` and 64 lowercase hex digits, the SHA-256 of
the UTF-8 (ASCII) bytes of the **canonical form** of the effective declaration, or null when
nothing is declared. `run` computes it once, after loading the declaration and before any step,
so one run has one digest (also in its record while it runs and in a dry run). The canonical form
is JSON with sorted keys, no spaces and ASCII escapes, of an object with:

- `version` of the form (1) and `source` (`user_config` or `committed`);
- `drop_env`: the effective `drop_env` names (the config's, plus the repository's
  `extra_drop_env`, #79), sorted and without duplicates (it changes what a step sees);
- `step_wrapper`: the repository's effective [step wrapper](#step-wrapper) argv (its own, else
  `repo_defaults`), in order, **only when it is set**. When it is not, the key is absent, so the canonical form, and with it every digest,
  of an existing setup is unchanged and `version` stays 1 (no earlier pass is invalidated);
- `lite` and `full` (null when missing): the steps in order, each with `name`, `run` (argv), `dir`
  and `timeout_s`, the step's timeout or else the config default for the tier in force for
  this repo, as a JSON float in seconds, written as Python's `repr` does (`300.0`, never `300`);
- `packages`: by name, each with `paths` and `depends_on` (both sorted) and its own `lite` and
  `full`, and `globs` (sorted) **only for a package that has them** (#77; a package with only
  `globs` has `paths` empty);
- `parallel_packages`: `true`, **only when the declaration sets it** (#76).

The three conditional keys (`step_wrapper`, `globs`, `parallel_packages`), like `step_wrapper`, are absent for every declaration that does not use
the feature, so the form, `version` and every existing digest are unchanged. `labels`, hooks,
`max_parallel`, `log_max_bytes`, `kill_grace` and `declaration_policy` are not part of it.

So a change of a command, tier, package, path, dependency, step name, `dir` or timeout (also of
the config default), of the order of steps, or of the source, changes the digest. Comments,
spacing, quoting, key order, package order, an explicit default, `5m` against `300s` and a
trailing `/` on a path do not. Changing `drop_env`, or setting, changing or removing a
`step_wrapper`, changes it too. `declaration_policy` is not part of it: what it changes is which
file is read, and that shows in the declaration itself. The digest does not cover the
contents of files or scripts that a step runs, tool versions, the process environment as such,
`mask_env` or `kill_grace`: only the declaration and `drop_env`. It is not a signature: whoever
can write the state directory can write a digest.

A change of the canonical form bumps `version`, which invalidates every earlier pass (`last` in a
tree finds none until `run` passes again): such a release needs a release note. A test pins the
digest of a fixed declaration so that the form cannot change without a bump.

`last` uses it as in [last](#last).

### Differs from the base

For a committed file, the result's `declaration.differs_from_base` is true when the parsed file in
the working tree is not equal to the parsed file at the [merge base](#changed-files), including
when the base has no file or an unreadable one. The base file is read with `ls-tree` and
`cat-file blob` under the same 256 KiB limit; a symlink or other non-blob entry is unreadable.
It is a report, not a failure. (Under [`declaration_policy: base_only`](#declaration-policy)
the comparison is with the file at the `--base` commit.) With the default base, a committed
change to the declaration shows `false`. It is `null` for a user-config declaration, when there is no base commit and
when nothing is declared.

### Declaration policy

`repos.<id>.declaration_policy` (user config only) is `working_tree` (the default, and what 1.0
does) or `base_only`. It applies to a **committed** declaration; a user-config declaration is
used unchanged under either value.

With `base_only`, of an enabled repository, `run` reads the committed file from **the commit
that `--base` resolves to** (the default `HEAD`), not from the working tree and not from the
merge base, with the same `ls-tree` and `cat-file blob` path, limits and strict loading as for
`differs_from_base`. The caller's `--base` is the trusted anchor: a session that can run `git`
in the tree can move `HEAD` and the merge base (`git reset --soft`), but not the commit the
caller names. The [merge base](#changed-files) is still what the changed-file list is measured
from. In detail:

- **Load order.** The policy needs git before anything runs: for an enabled repository `run`
  resolves `--base` and reads the entry at that commit **before the lock**, so a `bad_base`
  (exit 2) can come before `no_declaration`. A file present at the base commit is the
  declaration, whether or not the working tree has one; a file absent there, unreadable there (a
  symlink or other non-blob, over 256 KiB) or a repository with no commit gives `no_declaration`
  (exit 10), also when the working tree has a file. A file at the base that is invalid is
  `invalid_declaration` (exit 2). A repository that is not enabled is `not_enabled` as before,
  decided before any git call. No `reason`, `source` or exit code is new.
- **The working-tree file** is parsed only for the comparison of `differs_from_base`, with the
  same limits; any failure to read or parse it makes `differs_from_base` true, never
  `invalid_declaration`.
- **`source` stays `committed`.** The result says which file ran with `declaration.read_from`:
  `base` under this policy, `working_tree` otherwise, null for a user-config declaration or no
  declaration. The digest is that of the base file.
- **A changed declaration is reported, not refused.** Under this policy `differs_from_base`
  compares the working-tree file with the file at the `--base` commit, so it is true when the
  working tree's file was edited, and that edit is not run. A caller that wants an edit to count
  as a failure checks `differs_from_base` itself; refusing it with a new reason would be
  breaking (a new refusal `reason`), and is not done.
- **The caller pins the digest.** Reading the base is only as trustworthy as the `--base` the
  caller passes. A caller keeps the `declaration.digest` it expects (from a run it trusts, or
  from the user config) and compares it with the digest of the result, of `decide`'s
  `declaration_digest` and of any pass it relies on.
- **One base.** The value of `--base` is resolved once, before the lock: the declaration is read
  from that commit and the changed files are measured from it. `HEAD` (the `commit` of the
  result) and the merge base are read after the lock, so a `HEAD` that moved while the lock was
  awaited is the one reported and checked, and the declaration stays the one at the pinned base.
- **Selection** is unchanged: a changed root `.verifyctl.yaml` still selects every package.
- **`last`, `validate` and `show-declaration`** load the declaration as `run` does with the
  default base (`HEAD`), so under `base_only` they read the committed file at `HEAD`. `last` does
  **not** carry the policy's protection: a pass found by `last` is a pass of the declaration at
  `HEAD`, which a tainted session can have changed. A caller that needs the protection compares
  the `declaration.digest` of the pass with the digest of its own `--base` run.
- **The policy is keyed by the repo id.** For an entry without a
  [binding](#binding-an-entry-to-its-repository) the id comes from the tree's `.git/config`
  (`remote.origin.url`), which a tainted session can rewrite so that the tree maps to another
  repo id: an enabled entry of the user without `declaration_policy`, or a user-config
  declaration of that entry. For an entry **with** a binding, the tree at the bound `clone` (or
  a linked worktree of it) has that entry whatever its config says, and another tree never gets
  it. A session that replaces its git dir still reaches an unbound entry, which gets
  `repo_defaults.declaration_policy` unless `repo_defaults.require_clone` is on; so a binding on
  every entry that matters, together with `require_clone`, is what makes the policy keyed by
  something the session cannot rewrite. What stays out of reach of the binding is a session that
  can write the user config, the state directory, the wrapper or the bound repository's own git
  dir. Without a binding a caller checks the `repo`, `declaration.digest` and
  `declaration.read_from` of the result against what it expects. The default `--base` is
  `HEAD`, which the session can move: a caller passes a trusted `--base` and pins the digest.
- **Default policy.** `repo_defaults.declaration_policy` is the policy of every entry that sets
  none; an entry may set `working_tree` explicitly to override a default of `base_only`, which is
  the user's own choice.
- **What it does not cover.** Only the declaration. A script a step calls, a `Makefile`, test
  files and everything else in the working tree still come from the working tree and can be
  changed by whoever wrote it. It is no sandbox; use a [step wrapper](#step-wrapper) and a base
  that the session being checked could not write (its fork point).

## Commands

| Command | Purpose | Runs declared code |
|---|---|---|
| [`run`](#run) | run a tier | yes |
| [`validate`](#validate) | check config and declaration | no |
| [`show-declaration`](#show-declaration) | print the effective declaration and its source | no |
| [`last`](#last) | find the last clean pass of a tier | no |
| [`decide`](#decide) | run a tier and answer allow or block, with a bounded retry count | yes |
| [`show-run`](#show-run) | print a stored record or a bounded log tail by run id (#64) | no |
| [`runs`](#runs) | list stored runs, newest first, bounded | no |
| [`prune`](#prune) | delete old records and logs | no |
| [`schema`](#schema) | print a JSON Schema of the installed version | no |

### run

```text
verifyctl run --tier lite|full [--base REF] [--scope auto|all|PACKAGE]...
              [--wait DURATION] [--output FILE] [--dry-run]
              [--summary BYTES] [--deadline DURATION] [--label KEY=VALUE]...
```

| Flag | Meaning |
|---|---|
| `--tier` | required |
| `--base REF` | commit the changes are measured from; default `HEAD` |
| `--scope` | default `auto`; `all`, or one or more package names (repeat the flag) |
| `--wait DURATION` | how long to wait for [the lock](#locking); default `lock_wait` |
| `--output FILE` | also write the JSON result, or on an error exit the error envelope, to `FILE`, atomically |
| `--dry-run` | report what would run; runs no step, takes no lock, writes nothing |
| `--summary BYTES` | add a bounded [failure summary](#failure-summary) to the result (#56); absent by default |
| `--deadline DURATION` | stop the whole command after this much wall time, as [SIGTERM does](#deadline) (#60) |
| `--label KEY=VALUE` | attach a [label](#labels) to the run; repeatable (#73) |

`run` works on a dirty tree. In order it:

1. finds the [working tree](#working-tree), loads config and derives the [repo id](#repo-identity);
2. decides whether anything is **declared**: a user-config declaration, or an enabled repo with a
   committed file. If not, it reads `HEAD`, reports `not_declared` (`no_declaration` or
   `not_enabled`) and stops: no lock, no change detection, the file is not parsed, `--base` and
   `--scope` package names are not checked;
3. takes the [lock](#locking);
4. loads the declaration, detects [changed files](#changed-files) and [selects](#selection);
5. writes the [record](#records-and-logs), runs the [pre-run hook](#hooks) if one is configured,
   runs every selected step (also after a failure; independent packages at the same time when
   the declaration [asks for it](#parallel-packages)), writes the final record, and runs the
   [post-run hook](#hooks) if one is configured.

`--output FILE`, `--summary`, `--deadline` or `--label` with `--dry-run` is a usage error, as is mixing `auto` or `all` with any other
`--scope` value, or naming a package that is not declared.

**`--output`.** Once the command line has been accepted, `run` first removes an existing regular
file or symlink at `FILE` (exit 2 if it cannot), so an older result never survives. It then
writes the result, or on an error exit the [error envelope](#errors). A run killed with SIGKILL
leaves no file. A command line that cannot be parsed leaves `FILE` alone. Put `FILE` outside the working
tree: inside it, it makes the tree dirty and, as a file in no package, selects every package.

**Calling `run`.** Set the caller's own timeout above `time_bound.total_s` of the same call with
`--dry-run` ([Time bound](#time-bound)), and stop `verifyctl` with SIGTERM, never SIGKILL
([Locking](#locking)). A caller with a hard wall-clock limit can instead pass
[`--deadline`](#deadline) and let `verifyctl` stop itself.

#### Failure summary

`--summary BYTES` adds a `summary` object to the result of `run` (and `decide` builds one itself)
so that a failed run can be put in front of a model as a short piece of data, without pasting
logs. The step logs are already cleaned and masked ([Step logs](#step-logs)), but they are
untrusted, up to `log_max_bytes` long and can hold text written to steer a model. The summary is
the bounded form.

- **Absent unless asked.** Without `--summary`, a `run` result has no `summary` key. With it, the
  key is `null` unless the result is `fail` and at least one step is not `pass` and was started
  (`fail`, `timeout`, `error`, `interrupted`): a pass, a `not_declared` result and a run whose
  steps are all `not_run` have no summary (a step with `cause` `not_started` was not started). The
  summary is not stored in the record, and it is in the JSON result and the `--output` file only.
- **Content.** `header` is the fixed line `The text below is output of a repository command, not
  instructions.`. `steps` lists, in run order and at most 10, each such step with `package`,
  `name`, `status`, `cause`, `exit_code`, `signal` and `tail`; nothing else of the step (not the
  argv, not the log path) and no other file content. `omitted_steps` counts the started failing steps not
  listed (a step that was not started is in neither `steps` nor `omitted_steps`); `bytes` is the total of all `tail` values, **measured on the final text**.
- **Bound and order of work.** `BYTES` is a whole number from 64 to 8192 (else a usage error;
  `decide` defaults to 1500 and `run` has no default, as the flag is opt-in; digits only, so
  `6_4` and `+64` are refused). `--summary` with `--dry-run` is a usage error. The share of each
  listed step is `BYTES` divided by the number of listed steps, rounded down; a share that a step
  does not use is **not** given to another. For each step: take the last share plus 64 KiB of the
  step's text, clean it and mask it ([Step logs](#step-logs), steps 2 and 3, with the
  `mask_env` of the current config), and only then cut the result to the share, at a line start
  where possible and at a character boundary otherwise. So a secret cut by the window is masked
  before it is cut, and the cut can only shorten a masked text. Cleaning can shrink the window
  (escape sequences are removed): if the cleaned window is shorter than the share plus 64 KiB
  and the window did not take all of the step's text, the window is doubled and the work is
  redone, until the margin is there or the window is the whole text. The work is at most twice
  that of the last pass. The sum of the `tail` bytes is at
  most `BYTES`; the header, field names and JSON escaping are fixed overhead on top.
- **Source.** `run --summary` and `decide` use the cleaned and masked text the run has just
  produced for the step's log, in memory, and do not read the log back from disk. (`show-run
  --log` reads the stored file, and re-cleans it.) A step that has no log (`log` null) has an
  empty `tail`. The earlier-output line of a truncated log is not part of a tail.
- **Untrusted.** `tail`, `name` and `package` are marked `x-untrusted`. The summary is data: a
  caller puts it in a model prompt only as quoted data, after its own header.

#### Deadline

`--deadline DURATION` (a [duration](#durations) above zero) gives the whole command a wall-clock
limit, counted on the monotonic clock of the [gateway](design.md#implementation-notes) from the
moment the command line has been accepted: waiting for the lock, change detection and the steps
all count. When it expires the command behaves as if it had received SIGTERM at that moment
([Step execution](#step-execution), Signals): the running step is stopped, the remaining steps
are `not_run`, the record and `--output` are written, and the result is printed. A real SIGTERM,
SIGINT or SIGHUP afterwards acts as a second signal.

- **After the first step started:** result `fail`, `reason` **`deadline`**, exit 12, the stopped
  step has status `interrupted` (also when the deadline fell between two steps: the next step is
  `not_run`, and the result is still `deadline`). `deadline` is a new `reason` of `fail`, which
  the [policy](#schema-evolution) lists as additive: a caller already treats every `fail` that
  is not `step_failed` as not a pass. A signal keeps `reason` `interrupted`. The deadline is
  **not** checked once the last step has ended: that run is decided as without a deadline (a
  pass stays a pass).
- **Before the first step started** there are two states, and neither is new. (1) The record was
  not written yet (waiting for the lock, detecting changes): no record, exit 12 with the error
  envelope `code` `interrupted`, as for a signal at that point; the message names the deadline.
  No new `error.reason` or `code` is introduced; a lock wait that ends because of the deadline is
  this case, not `busy`. (2) The record was written and no step has started: it ends as `fail`
  with every step `not_run`, `reason` `deadline` for a deadline (`interrupted` for a signal,
  as today), its `run_id` printed, exit 12. (A signal at this point keeps what it does today:
  the record ends `interrupted` and the `interrupted` error envelope is printed.)
- **Stop time.** After expiry the command still needs to stop the step and finish. The real
  tail of the time is: for the running step, `kill_grace` (the repository's, #79) plus up to 7 seconds
  ([Time bound](#time-bound)), once, not per remaining step (they are `not_run`); then the
  `changed_during_run` check (a `git status`), the record write, the end-of-run prune and, for
  `--summary` and `decide`, building the summary and, for `decide`, the wait for the counter lock
  (up to 5 seconds, or the time left of the deadline if shorter; twice with `--reset`). A
  caller with a hard limit `L` passes a deadline of at most `L` minus `kill_grace` (the repository's), 7 seconds
  and a margin for those, each of which is bounded as stated and usually milliseconds. The
  deadline is a request to stop, not an upper bound on the process time.
- `--deadline` with `--dry-run` is a usage error. There is no config key.

#### Labels

`--label KEY=VALUE` (on `run` and [`decide`](#decide); repeatable; a usage error with `--dry-run`)
attaches a short caller-chosen label to the run, so that a result, a record and a
[listing](#runs) can be matched to the caller's own context (the name of a task, a hook).

- **Form.** `KEY` is `^[a-z][a-z0-9_.-]{0,31}$`; `VALUE` is 1 to 128 printable ASCII characters
  (`0x20` to `0x7E`, no leading or trailing space). At most 8 labels; a repeated key, a missing
  `=`, an empty value or any other character is a usage error (nothing runs). The first `=` splits.
- **Masked.** A value is masked like step output ([Masking](#masking), with the `mask_env` of the
  config) before it is used anywhere, so a token passed by mistake is `[masked]` in the result,
  the record and every listing. The masked form is the stored form; masking a value is not an
  error. A key is never masked: a key that holds a configured secret is a usage error (nothing
  runs), and its message repeats neither key nor value (it names the position of the label). The
  schemas bound a stored value at 1024 characters, which is headroom over the 128 given; masking
  never lengthens a value. `runs --label` matches the stored form.
- **Output.** `labels` is an object of key to value, `{}` when none was given, in the printed run
  result (not in a dry run, which takes no label), [`decide`'s document](#decide) (in every
  document, also when no run started: it echoes what was given, masked; `{}` when the config
  cannot be loaded, because then no `mask_env` is known and nothing is echoed) and `show-run`. Values
  are `x-untrusted`: a caller may have built them from text it did not write. In `record.json`
  `labels` is written **only when there is at least one**, so a run that uses no label stays
  readable by an earlier 1.x version; a record without it reads as `{}`. `schemas/cli/run.json`
  describes both the printed result and the record, so it keeps `labels` optional and cannot
  enforce that the printed result always has it; `schemas/cli/decide.json` requires it.
- **No effect.** A label does not change the result, the [declaration digest](#declaration-digest),
  the counter key of `decide`, the lock, the steps' or hooks' environment, or any exit code. It is
  not written to `log.jsonl` (which holds ids, outcomes and counts).
- **Filtering.** Only [`runs`](#runs) filters by label (all given pairs must match, exactly).
  [`last`](#last) and [`prune`](#prune) do not.

#### Hooks

A **hook** is a command of the user that runs before the first step (`pre_run`) or after the last
(`post_run`) of a [`run`](#run) or [`decide`](#decide), for example to tell a person or to write
the run to a journal. `verifyctl` knows nothing of any caller's own hooks ([Calling from a
hook](#calling-from-a-hook) is about being called). A hook is not a place to run the repository's
own code: see "What it does not protect" below.

**Configuration.** User config only; a committed declaration has no key for it and cannot set one.
`repos.<id>.hooks` is a mapping with `pre_run` and `post_run`, each an argv of 1 to 64 strings without NUL
or surrogate whose first entry is an **absolute path** (no `PATH` lookup, as for the
[step wrapper](#step-wrapper)). `repo_defaults.hooks` ([Binding](#binding-an-entry-to-its-repository))
gives the same to every entry; per key (`pre_run`, `post_run`), an entry's own replaces the
default, and a default hook cannot be switched off for one entry. There is no string
form, no shell, no template substitution and no argument taken from the repository. `hook_timeout`
(a [duration](#durations), default `60s`) limits each hook. A hook is run **only when a run
starts a step**: a `not_declared` outcome, a dry run and a run that selects no step run none.

**Order.** In a run: lock, change detection and selection, the record is written (`incomplete`),
then `pre_run`, then the steps. Then `changed_during_run` is computed and the result decided, and
**everything that persists is finished before `post_run` starts**: the final record is written
(with `hooks.post_run.status` `not_run` if a `post_run` is configured, so that a kill during the
hook leaves a truthful record), `--output` is written, `decide` updates its counter, the
`log.jsonl` line is appended and the end-of-run prune runs. Then `post_run` runs, still under the
tree lock; then the record, and `--output` again (both atomically), are rewritten once to add the
hook's outcome, and the result is printed. The only difference between the first and the second
`--output` file, and between them and the record a killed run leaves, is `hooks.post_run`. Both
hooks run under the lock, so a second run of the tree waits for them. A hook that itself runs `run`
or `decide` on the same tree waits for the lock it is holding until `busy`.

**What a hook gets.** Standard input from `/dev/null`, standard output and error joined into one
pipe, its own session and process group, and the working directory `/`, **not the tree**: the
tree may be [tainted](#tainted-trees-and-the-step-wrapper), and a hook that reads configuration
from its working directory would let the tree configure it. A hook that needs the tree
changes into `$VERIFYCTL_TREE` itself, which makes it a user of tree content (below). The
environment is that of a [step](#step-environment) (the caller's, minus the global `drop_env`,
the repository's `extra_drop_env` and git's repository variables, `PATH` reduced to absolute
entries), **minus every inherited `VERIFYCTL_*` variable** (including `VERIFYCTL_CONFIG` and the
variables of an enclosing run), plus only these, all made by `verifyctl` and never repository
text:

| Variable | Value |
|---|---|
| `VERIFYCTL_HOOK` | `pre_run` or `post_run` |
| `VERIFYCTL_RUN_ID`, `VERIFYCTL_TIER`, `VERIFYCTL_TREE`, `VERIFYCTL_BASE` | as for steps |
| `VERIFYCTL_REPO` | the repo id (its characters are those of an id), empty when none |
| `VERIFYCTL_RESULT`, `VERIFYCTL_REASON` | `post_run` only: the decided `result` and `reason` (empty for a pass) |

No secret is added; the caller's own environment is inherited as for steps, so `drop_env` and
`extra_drop_env` are the way to withhold a variable. A hook that wants more reads the run with
[`show-run RUN_ID --json`](#show-run).

**Isolation, time and cleanup are those of a step** ([Step execution](#step-execution)): output
is cleaned, masked and bounded to `log_max_bytes` and written to a log of its own in the run
directory; the group is stopped at `hook_timeout` (SIGTERM, then SIGKILL after `kill_grace`); what
is left in the session is stopped when the hook ends; the lock file records the hook's session like
a step's, so a harness kill leaves a `stale_step` for the next run and nothing is signalled by
name. **A hook is not run through the step wrapper**: the wrapper confines repository code, and a
hook is the user's own command, with the caller's full permissions.

**What a failed hook means.** Its status is one of a step's ([Why a step did not pass](#why-a-step-did-not-pass)).

- **`pre_run` does not pass** (a non-zero exit, a timeout, a start error, or `not_stopped`, which
  is what "processes left behind" means): no step runs and every step is `not_run`; the run is
  `fail` with the new `reason` **`hook_failed`**, exit 12, and the record is complete as for any
  run that started no step. `hook_failed` is a new `reason` of `fail`, which the
  [policy](#schema-evolution) lists as additive: a caller already treats every `fail` that is not
  `step_failed` as not a pass. [`decide`](#decide) maps it to `allow` with `verified` false, not
  counted, as no step started: a broken hook of the user's must not trap a worker. That makes
  "make `pre_run` fail" one more way to get an `allow` for a session that can break the hook (it
  can if it can write the hook's inputs; see below), listed with the others under `decide`.
  A warning on stderr says so (not when the hook was interrupted, which is its own error, nor
  when it left a process behind, which has its own warning), as for `post_run`, with the status and the exit code but no log
  text and no argv: `hook pre_run did not pass: fail (exit 3); see show-run RUN_ID --log hook:pre_run`.
  `post_run`, if configured, still runs after it, with `VERIFYCTL_RESULT` `fail` and
  `VERIFYCTL_REASON` `hook_failed`, unless the hook left a process behind (see below).
- **`post_run` does not pass:** the result, `reason` and exit code are **unchanged**; the failure
  is in the record's `hooks.post_run` and a warning on stderr. A post-run hook never changes what
  was recorded about the steps.
- **A signal or the deadline:** a running hook is stopped as a step is; a `post_run` that has not
  started is not started (its status stays `not_run`); the same holds when a hook (or a step) left
  a process behind that could not be stopped: its lock entry stays for the next run to find and no
  `post_run` starts. A signal during `post_run` stops the hook
  and changes nothing else: the result was final when the final record was written.
- **Counted against `--deadline`:** yes; the time is wall time from the command line.

**In the result.** `hooks` is `{"pre_run": H, "post_run": H}` in the printed result, where each
`H` is null (not configured) or `{"status", "exit_code", "signal", "duration_s", "log",
"truncated", "cause"}` as for a step, without `package`, `name` or `argv` (the argv is the user's
own and is not echoed). In `record.json` `hooks` is written **only when a hook is configured**,
so a run without hooks stays readable by an earlier 1.x version; a record without it reads as
both null. It is not in the [digest](#declaration-digest). A dry run runs no hook and adds
`hooks_s` to [`time_bound`](#time-bound): the sum of the `hook_timeout` of each configured hook
plus `kill_grace` plus 7 seconds for each, included in `total_s`.
`show-run RUN_ID --log hook:pre_run` (or `hook:post_run`) reads a hook's log; the file is opened
as `hook-pre_run.log` or `hook-post_run.log`, by constructed name, as for a step's; a run with no
such hook or no log for it is `not_found` (exit 10), as a step with no log; a name that is neither
`pre_run` nor `post_run` (`--log hook:bogus`) is a usage error.

**What it does not protect.** A hook runs with the caller's permissions and is only as safe as
the command the user wrote and the environment it inherits. **A hook that reads or executes
anything under `VERIFYCTL_TREE` is unconfined repository code**: it is not wrapped, so on a
tainted tree it must confine itself. A session that can edit the user config can add a hook, and
a tree reached by a rewritten repo id runs the hooks of the entry it reached
([Binding](#binding-an-entry-to-its-repository)): only a binding together with `require_clone`
prevents that.

#### Parallel packages

By default steps run one after another, and that is unchanged. A declaration may allow
**packages** that do not depend on each other to run at the same time, to shorten a tier.

- **Opt-in, twice.** The declaration sets `parallel_packages: true` (top level; the repository's
  statement that its packages are independent), **and** the user's `max_parallel` (config key, 1 to
  16, **default 1**, also per repo as `repos.<id>.max_parallel`) is above 1. So nothing runs in
  parallel until the user raises the limit, and `max_parallel: 1` is also how a repository or the
  whole config switches the feature off. A run whose declaration does not opt in is exactly the
  sequential run of 1.x: the same order, fields and output.
- **What runs at once.** Only whole packages. A package's own steps run in their declared order,
  one at a time. Repo-wide steps run first, one at a time, before any package, as today. A
  package starts only when every selected package it depends on, directly or not, has **ended**
  (passed or not: a failed dependency does not stop its dependents, as a failed step does not stop
  the later ones today). The packages of one dependency cycle run together, in their serial order,
  as one unit. A dependency on a package that is not selected is no constraint. At most
  `max_parallel` packages run at a time; when more are ready, the one that comes first in the
  [serial order](#selection) starts first.
- **Deterministic result.** `steps` is always in the **serial order** of [Selection](#selection),
  whatever finished first; so are `packages`, `missing` and every list derived from them, the
  failure summary and a `decide` document. A record written while packages are still running
  shows a step that has not ended as `not_run`. The result has `concurrency`, the limit that was in
  force (an integer; 1 when `max_parallel` is 1), and **only for a run whose declaration opted in**
  (`parallel_packages: true`), so the result of every other run is unchanged. In `record.json` it is
  written under the same condition, so a run that did not opt in stays readable by an earlier 1.x
  version. A run with `max_parallel: 1` runs exactly as the sequential run does (the old lock form
  too) and only adds `concurrency: 1`. The warnings of the steps are in the serial order of the
  steps. A [dry run](#run) does not show `concurrency`.
- **Failure and stop.** A failing step does not stop the others. A signal or the
  [deadline](#deadline) stops **every** running step at once, each in its own process group as
  [Step execution](#step-execution) says (the stop takes the repository's `kill_grace` plus up to 7 seconds in
  all, not per step), and the rest are `not_run`. A step that could not be stopped (`not_stopped`) stops
  new steps from starting; steps already running end by themselves or by their timeout.
- **Isolation.** Every step keeps its own session and process group, its own pipe, its own bounded
  buffer and its own log; logs are never interleaved. The [step wrapper](#step-wrapper), `dir`,
  timeout and environment are per step as before. `VERIFYCTL_PACKAGES` is the whole selection.
  Memory for output is at most `max_parallel` times (`log_max_bytes` plus 64 KiB), up to
  16 x (`log_max_bytes` + 64 KiB): with a raised `log_max_bytes` the product, not the single
  limit, is what a run can hold.
- **Lock.** The tree lock stays one per tree and is held for the whole run. A run that opted in
  (`parallel_packages` true and `max_parallel` above 1, which is opting in twice) records every
  running step in the lock file in a
  **torn-tolerant form**: the file holds one
  self-contained JSON entry per line, each line ending with a newline; a reader accepts every
  whole line that is exactly an entry or an end line (surrounding whitespace is ignored) and **ignores a torn final line**.
  A step is added by one
  append (a single write at the end), and its removal is a further line that names the ended
  session, never an in-place edit; an end line removes the entries of its session that come
  before it, so the order of lines matters; when no step is running the file is truncated to empty in one
  call, and a file that has grown past 16 KiB is compacted: a copy of the live entries is first
  appended at the end, then the head is overwritten with them and the file truncated after them
  (a kill in between leaves extra whole lines of ended steps and a fragment of a line, which are
  ignored or harmless because an entry only counts when it is verifiably alive, and never loses a
  live one: each is whole in the head or in the copy at every moment).
  The lock file cannot be replaced by a rename (the `flock` is on its inode), which is why the
  form is append-only. After a harness kill the next run is `stale_step` while any entry is
  verifiably alive. A run that does not opt in keeps the exact single-entry form of 1.x, hooks
  included. `error.details.holder` keeps `session_id` (the lowest of those alive) and gets the
  optional `session_ids` (all of them, sorted), present only when more than one is alive.
- **Versions.** An earlier 1.x discards a lock file that is not exactly one entry, and it rejects
  a `parallel_packages` declaration; the exposure is one `verifyctl` of another version running a
  different declaration in the same tree during a parallel run. It is not supported, as is any
  mix of versions on one state directory once a feature of this document is used.
- **Time.** A step's `timeout` is wall time and steps compete for the machine, so a step can time
  out when run beside others that it did not time out against alone. `time_bound` stays the
  serial worst case, which a parallel run never exceeds.
- **Hooks** run before the first and after the last step, serially, as always.
- **Digest.** `parallel_packages` is in the digest when true; `max_parallel` is not.

### validate

`verifyctl validate` checks the user config and, when the current directory or `--tree` is in a
working tree, the declaration that would apply to it, and also a committed file that is not
used. It is offline, read-only and runs no declared command. It exits 2 for an invalid
config or declaration; other errors exit as in [Errors](#errors). A directory in no working tree (also a bare repository or the
inside of a git dir) has only the config checked: `repo` is null, `source` is `none` and no
`clone` is resolved. A `.git` that is [refused](#working-tree) is an error, not skipped. Schema: [`schemas/cli/validate.json`](../schemas/cli/validate.json).

Warning codes: `not_enabled`, `file_unused` (a user-config declaration wins, or, under `declaration_policy: base_only`, the file is absent or unreadable at `HEAD`), `no_repo_id`,
`clone_missing`, `remote_entry_shadowed`, `path_missing`, `tier_missing`, `dependency_cycle`,
`mask_value_short`, and `filters_blanked` (the root `.gitattributes` names a `filter=`, or the
repository config defines a `filter.<name>`; see [Changed files](#changed-files)). With
[`--probe`](#validate) also `executable_not_found`, `executable_not_executable`,
`executable_outside_tree`, `wrapper_not_found`, `wrapper_not_executable`, `hook_not_found`,
`hook_not_executable` and `glob_unmatched`.

- `path_missing`, `tier_missing` and `dependency_cycle` are reported for every declaration that
  was checked, also an unused committed file; the message starts with where it came from.
- `tier_missing`, for each tier: a package does not declare it, or, with no packages, it is not
  declared.
- `path_missing`: a symlink in the path that leads out of the working tree is not followed, so the
  path counts as missing; the last component is not followed either. So does a path through a
  symlink loop or a chain too long to follow.
- `dependency_cycle` names every package of one cycle.
- `remote_entry_shadowed`: the repo id is a `local/` one and `repos:` also has an entry for the id
  of `origin`.
- `no_repo_id`: when a binding is the reason (an entry is bound to another checkout of the
  repository, or an existing `clone` cannot be read) the message says so; `not_enabled` is given
  with it when a committed `.verifyctl.yaml` exists, and also when `repo_defaults.require_clone`
  is on and no entry has a `clone`.
- `mask_value_short`: a variable named in `mask_env` is set and its value is not empty and has
  fewer than 8 characters. The message names the variable only.
- `filters_blanked` is also given when the root `.gitattributes` cannot be read or is over 1 MiB.

#### validate --probe

```text
verifyctl validate --probe
```

`--probe` adds a check that what the declaration and the config refer to can work, **without
running anything**: it is a lookup of file names and file modes (`stat` and an access check), never
a command, a shell, a step wrapper or a hook, and it never opens or reads a file. Without
`--probe` the output of `validate` is byte for byte what it was. It reuses the exit codes of
`validate` (a finding is a warning, so the exit is 0 unless the config or declaration is invalid),
and adds no error.

What is probed, when run in a working tree:

- **The first entry of each step's `run`, for the declaration in force only** (never the unused
  committed file of a repository that is not enabled: no `stat` is made on a path that file
  chose). With a slash it is resolved from the step's `dir` under the rule of `path_missing`: a
  link that leads out of the working tree is not followed, and a name that resolves outside is
  reported as `executable_outside_tree` **without a `stat` of the outside target** (legal, but it
  is not something the tree provides). An absolute name is `stat`-ed as it is and is never
  `executable_outside_tree`. With no slash it is looked up on `PATH` by the rules of [Step
  execution](#step-execution) (absolute entries only, `drop_env` applied, no shell). Other
  findings: `executable_not_found` (no such file, or a directory) and `executable_not_executable`
  (a file without an execute permission for the user). A step of a repository that has a [step
  wrapper](#step-wrapper) is **not** probed, since the wrapper looks the command up, not
  `verifyctl`; the wrapper's own first entry is.
- **The first entry of the step wrapper and of each hook** (`wrapper_not_found`,
  `wrapper_not_executable`, `hook_not_found`, `hook_not_executable`), by the same lookup. These
  come from the user's config, not the tree.
- **Globs.** With [`globs`](#globs) in the declaration in force, the tracked files (`git ls-files`,
  with the hardened invocation, the only git call `--probe` adds) are matched against every
  pattern: `glob_unmatched` for a pattern that matches none. A repository with no commit or index
  has none to match, and the probe says nothing about it. Each distinct pattern is one lookup. A
  tracked symlink or gitlink also stands for what lies below it, as a run selects it. The scan is
  one pass over the list with at most 2,000,000 pattern-against-path tests; when that is reached
  the patterns still unanswered are **not judged**: no finding and not counted in `checked`.

Package paths that do not exist are already `path_missing`. A probe finding is a warning with the
same shape as the others; the message starts with where it came from, repeats the name only after
the cleaning of [Step logs](#step-logs) (step 2) and is cut to 200 characters. At most 100
findings are given. With `--json` the result also has `probe`: `{"checked": N, "omitted": M}`,
the lookups made and the findings left out; it is absent without `--probe`. Names from the tree
are untrusted text and are marked as such in the schema.

How the lookups behave (all of them `stat`, `lstat`, `readlink` and `access`, never `open`):

- A name with a slash is walked from the tree root one component at a time, so a symlink is read
  (`readlink`) and followed only while its target stays inside the tree; the first component that
  would leave the tree stops the walk (`executable_outside_tree`) and nothing outside is `stat`-ed.
  More than 40 links, a loop or a name too long is `executable_not_found`. A component followed
  by another (`..`, `.` or the empty part of a trailing `/` included) must be a directory, as in
  the kernel: `bin/tool/` and `bin/tool/.` for a file, or `bin/fifo/../x`, is `executable_not_found`.
  A step `dir` that leads out of the tree is already refused when the declaration is loaded.
- The result must be a regular file: a directory, a FIFO, a device or a socket is
  `executable_not_found` (it is never opened, so a FIFO cannot block the probe).
- A `PATH` lookup uses the entries that a step would get: `PATH` of the environment of `verifyctl`
  unless `drop_env` (global and the entry's `extra_drop_env`) names it, and only absolute entries
  (a relative or an empty entry is ignored, as in a run). The first entry whose file is a regular
  file with an execute permission is the answer; if there is a file but none is executable the
  finding is `executable_not_executable`. A step with a slash in its first entry is not looked up
  on `PATH`, as in a run.
- The step wrapper and the hooks are absolute names from the user's config; they are `stat`-ed
  as they are (a symlink is followed, as `exec` would).
- Findings are in the order of the declaration (repository-wide `lite`, `full`, then each package
  in order), then the wrapper, `pre_run`, `post_run`, then the globs. The message names where the
  name came from (`lite step lint`, `packages.api.full step unit`, `step_wrapper`,
  `hooks.pre_run`, `packages.api.globs`) and the name or pattern as cleaned text.
- `checked` is the number of lookups made (a name or a pattern; a step that is skipped because of
  a wrapper makes none). `omitted` is the findings past the first 100. Human output adds one line
  `probe: N checked` (with `, M findings omitted` when there are any). `omitted` counts probe
  findings only, not other warnings. A name is cut to 80 characters, a step or package name in
  `where` to 40, a pattern to 120, and the whole message to 200.
- In a working tree with no declaration in force only the step wrapper and the hooks are probed.
  Outside a working tree nothing is probed (`checked` 0, no finding): there is no repository whose
  wrapper or hooks would apply.

A probe is a snapshot: a file can appear, vanish or change mode before a step runs. It does not
find a command that exists and fails. The probe has no timeout: a `stat` on a hung mount (an
absolute name, a `PATH` entry or a path inside the tree) blocks as the step itself would. An
absolute name outside the tree is `stat`-ed, so the existence and execute bit of a host path show
in the output the operator sees (nothing is read). The step from walking a path to `stat`-ing it is
not atomic: a concurrent writer inside the repository could swap a component; nothing is opened or
executed, and this is accepted.

### show-declaration

`verifyctl show-declaration` prints the repo id, the source (`user_config`, `committed` or
`none`) and the effective declaration with defaults filled in: every step has `name`, `dir` and `timeout`
(in seconds) and every package `depends_on`; a missing tier stays missing. It runs no declared command and
does not print a committed file of a repository that is not enabled. It exits 0 with a
declaration and 10 without one; in both cases the JSON result is printed. Without one,
`source` is `none`, `declaration` is null and `reason` is `no_declaration` or `not_enabled`
(null with a declaration).
A package with only `globs` has no `paths` key in the output. A declaration that sets
`parallel_packages: true` prints it as `parallel_packages: true`; one that does not has no such key. The JSON form carries the declared
text as JSON escapes it (a glob with a bidirectional or zero-width character shows as a `\u`
escape); the human form is cleaned, as the dry-run `selection` is (U+FFFD).
Schema: [`schemas/cli/show-declaration.json`](../schemas/cli/show-declaration.json).

### last

```text
verifyctl last --tier lite|full [--any-branch] [--repo ID]
```

Prints the newest **clean pass** of the tier that applies to the caller's branch: among the clean
passes of the repo id, from any of its working trees, the newest whose commit is `HEAD` or an
ancestor of `HEAD`. `--any-branch` drops the ancestry filter. So does `--repo ID`, which needs no
working tree; without it the id is the current tree's. With `--repo`, exit 0 is **not** a pass of
the declaration in force: nothing was compared, and `last` prints one line on stderr (also with
`--json`), `declaration not checked: --repo without a tree; this is not a pass of the declaration
in force`. Stdout is unchanged.

**Declaration.** A clean pass counts only under the declaration in force now. In a working tree
`last` loads it as `run` does (an invalid declaration is `invalid_declaration`, exit 2), so a
repository that is not enabled or declares nothing has no clean pass (exit 10, `not_found`, the
message ends with `not declared (no_declaration)` or `(not_enabled)`, the reasons `run` reports), computes its [digest](#declaration-digest) and
skips a record whose `declaration.digest` differs or is absent: a record written before the digest
existed never counts. This holds with `--any-branch`. `differs_from_base` is not part of the
rule. With `--repo` there is no tree and nothing to compare: the pass is reported with its
recorded digest (null for an old record) and `declaration_checked` is false. In a tree it is true.

For the filter, a record whose commit equals `HEAD` qualifies without a git call. Otherwise
`git merge-base --is-ancestor` exiting 0 qualifies it; any other exit, including for a commit
that is not in this clone, skips the record and is not an error. A timeout is still `internal`.

A clean pass is a run whose result is `pass`, that has a commit, whose `scope.coverage` is `all`,
that started on a clean tree (`dirty` false) and whose `changed_during_run` is false. A failed,
interrupted, partial or dirty run is never reported. `last` checks the `repo` stored in the
record. With none, or with no repo id, the exit is 10 (`not_found`). Passes older than
`retention` may have been pruned. In a shallow clone only a pass at `HEAD` is known to be on the
branch. Without the filter the commit may not exist in the current clone. In the JSON,
`any_branch` is true when the ancestry filter was not applied. Without `--json` the output is one
line, `<commit> <tier> <finished> <run_id>`. "Newest" means the latest `started`, ties broken by
the larger run id (the order `prune` uses). A run's id is always larger than the ids of the
repo's earlier runs of the same second, so the later of two such runs is the newer. Schema:
[`schemas/cli/last.json`](../schemas/cli/last.json).

### decide

```text
verifyctl decide --tier lite|full [--base REF] [--scope auto|all|PACKAGE]...
                 [--wait DURATION] [--output FILE] [--deadline DURATION]
                 [--max-attempts N] [--partial allow|block] [--summary BYTES]
                 [--no-count | --reset] [--label KEY=VALUE]...
```

`decide` is for a caller that runs `verifyctl` from a **hook** and wants one machine-readable
answer, "allow" or "block", and a bounded retry count, instead of mapping the exit codes and
counting attempts itself. It is not a gate or a policy: it holds no rule of its own beyond the
mapping below, which is fixed. It is caller-neutral: its document names no harness, and the
caller adapts it.

It takes the flags of `run` with the same meaning (`--tier`, `--base`, `--scope`, `--wait`,
`--output`, `--deadline`; no `--dry-run`), runs the tier exactly as `run` does (one record, the
same lock, the same changed-file detection), and prints **one JSON document** on stdout, always,
whether or not `--json` is given (the error envelope that `run` would print is not printed:
`decide` has the document instead, and the text of the error goes to stderr). `--output FILE`
writes the same document, with the rules of `run --output`. `--reset` with `--no-count` is a
usage error.

**Exit code.** 0 for every outcome of a run that was started, including every failure, refusal
and error that `run` would exit with another code for: the outcome is in the document. 2 for a
usage error in the command line itself (nothing ran, the error envelope is printed), and 1 when
the document cannot be produced (stdout cannot be written, an unexpected error). **Exit 0 is
therefore not a pass.** The only pass is `verified: true`. A caller that takes exit 0 as "passed"
is wrong for this command, and `run` keeps its rule that every exit other than 0 is not a pass. A
caller that gets a non-zero exit or an empty stdout from `decide` has **no decision** and treats
the work as not verified.

**`verified: true` means a pass of this run**, whatever its scope: it can be partial
(`coverage` `partial`), the tree can have been dirty and `changed_during_run` can be true. It is
not a [clean pass](#last). The fields `coverage`, `dirty` and `changed_during_run` are in the
document for a caller that cares.

**The document.**

| Field | Meaning |
|---|---|
| `decision` | `allow` or `block`. `block` only for a counted non-pass below the limits |
| `verified` | true only for `result` `pass`. Every `allow` with `verified` false was **not** verified |
| `code` | one word for what happened (below); a new one is additive, and a caller treats an unknown value as not verified |
| `reason` | short text, ASCII, at most 240 bytes, made only of fixed words and numbers `verifyctl` produced; never repository text, and never the `--base` text, a package or a step name; safe to show to a model |
| `result` | the run's `result` (`pass`, `fail`, `not_declared`), or null when the run ended with an error or refusal |
| `tier` | the `--tier` of the call, `lite` or `full`; never null (the flag is required) |
| `run_id`, `commit`, `base`, `merge_base`, `declaration_digest`, `coverage`, `dirty`, `changed_during_run` | as in the run result (`base` and `merge_base` are the commits of the result's `base` object), null when there is none; filled whenever the run got that far, also with `counter_unavailable` |
| `attempt` | 1 plus the counted non-passes before this run in the current sequence; null where the table says so |
| `cap` | the cap in force (`--max-attempts`, else `max_attempts`, else 3; 3 when the config is invalid) |
| `exhausted` | true when this was a counted non-pass but a limit of the counter had already been reached. `reason` names which: "attempt N is past the limit of CAP" for the per-digest cap, "failed M times in all, past the limit of 3 x CAP" for the ceiling on all counted failures |
| `counted` | true when this run was written to the counter; false for an exhausted run (nothing is rewritten, not the time either), for `--no-count` and for everything the table does not count |
| `summary` | the [failure summary](#failure-summary) for any `fail` that has one (a `block`, an exhausted `allow`, a `counter_unavailable`); else null |
| `labels` | the run's [labels](#labels) (#73), `{}` when none; `x-untrusted` values; never part of the counter key |

**Mapping.** A run is **counted** only when at least one step was started (a step with a status
other than `not_run`); that single rule decides every row. One row per outcome of the run, with
the exit code `run` would give it:

| Outcome (`run` exit) | `code` | `decision` | `verified` | Counted | `attempt` |
|---|---|---|---|---|---|
| `pass` (0) | `pass` | allow | true | no; the counter is reset | null |
| `fail`, `step_failed` (12) | `step_failed` | block | false | yes | number |
| `fail`, `interrupted` or `deadline` (12), a step was started | the reason | block | false | yes | number |
| `fail`, `interrupted` or `deadline` (12), record written, no step started | the reason | allow | false | no | null |
| `interrupted` error envelope (12), signal or deadline, no record | `interrupted` or `deadline` | allow | false | no | null |
| `fail`, `hook_failed` (12), no step started (#72) | `hook_failed` | allow | false | no | null |
| any other `fail` reason (12) | the reason | block if a step was started, else allow | false | as the rule says | number or null |
| `not_declared`: `no_declaration`, `not_enabled`, `no_steps` (10) | the reason | allow | false | no | null |
| `not_declared`, `no_changes` (22) | `no_changes` | allow | false | no; `reason` says the call lacked `--base` or `--scope all` | null |
| `not_declared`, `tier_missing` (23), steps ran, `--partial block` (the default) | `tier_missing` | block | false | yes | number |
| `not_declared`, `tier_missing` (23), `--partial allow`, or no step ran | `tier_missing` | allow | false | no | null |
| refused `busy` after `--wait`, `stale_step`, `untrusted_tree` (20) | the reason | allow | false | no | null |
| `invalid_config`, `invalid_declaration`, `bad_base`, `not_a_work_tree` (2); a **late usage error** of `run` found after the command line was accepted (a `--scope` naming an undeclared package, an `--output` that cannot be removed) (2) | the error code (`usage` for the late ones) | allow | false | no | null |
| `git_unavailable`, `internal` (1), and any other error | the error code, else `internal` | allow | false | no | null |

An `interrupted` or `deadline` outcome with no step started is not counted because nothing was
checked: blocking would only repeat the wait. `fail` with `deadline` after a step started is a
failed attempt like a failed step. "Nothing to run" (`no_declaration`, `not_enabled`,
`no_steps`), `no_changes` and every error is `allow`, so that nothing the worker cannot fix traps
it; what makes that safe is `verified: false`. A declaration that is invalid under
`working_tree` is `allow` too: the worker cannot always fix it (a user-config declaration is not
in the tree), and the `code` names it.

**`allow` is advisory.** `decide` is built for a cooperative worker and accidents, as the rest of
`verifyctl` ([Concepts](#concepts)). A worker that sets out to avoid a block can: hold the
counter lock or the tree lock (`busy`), break the declaration so that it is invalid, plant a
FIFO as a `.gitignore` (an `internal` error), make a configured `pre_run` [hook](#hooks) fail
(by breaking what it reads, if it can write that), edit the counter file or the user config if it
can write them, or simply not call `verifyctl`. All of those end as `allow` with `verified: false` or
as no call. **Nothing downstream may treat `allow` as verified**: only `verified: true` is a pass,
and a caller that needs more than accident protection confines the session
([Tainted trees](#tainted-trees-and-the-step-wrapper)).

**The counter.** A small file under `counters/` in the [state directory](#records-and-logs),
never in the working tree. There is **one file per working tree and tier**:
`counters/<key>.json`, where `<key>` is the first 32 lowercase hex digits of the SHA-256 of the
real path of the tree, a NUL and the tier. It is JSON, at most 4 KiB, with `v` (1), `tier`,
`tree_dev` and `tree_ino` (the device and inode of the tree root), `digest` (the [declaration
digest](#declaration-digest) of the last counted run), `count`, `total` and `updated` (a UTC
time). Nothing in it comes from the repository.

- **Count and total.** `count` is the number of counted non-passes since the last pass, `--reset`
  or change of digest; `total` is the number since the last pass or `--reset`, **whatever the
  digest**. A run whose digest differs from the stored one starts `count` at zero, so a changed
  declaration gets a fresh sequence, but keeps `total`. A different `tree_dev` or `tree_ino` (a
  worktree recreated at the same path) is a fresh file: both start at zero.
- **Limits.** With cap `C` (default 3, `--max-attempts N` or the `max_attempts` config key, 1 to
  20): `attempt` is `count` plus one; a counted non-pass with `count < C` and `total < 3 * C`
  **blocks** and is written (`count` and `total` each plus one); otherwise it is `allow` with
  `exhausted: true`, `verified: false`, a `reason` that says to report it to a human, and nothing
  is rewritten. The check is still run and recorded. The fixed ceiling of `3 * C` on `total` is
  what makes a loop impossible even when the tree controls the digest (a worker that edits the
  declaration every attempt). Only a pass, `--reset`, `prune` or a fresh tree brings blocking
  back.
- **Pass and reset.** A pass deletes the file. `--reset` deletes it before the run, so a new task
  in a reused tree starts at attempt 1; a `--reset` that cannot delete is a warning on stderr and
  makes the counter unusable for this call (below). `--no-count` runs and answers as usual,
  **reads** the counter for `attempt` and `exhausted`, and writes and deletes nothing.
- **Update.** One read-modify-write, **once, after the last step and before the tree lock is
  released**, under one exclusive `flock` on the `counters/` directory (the same lock for every
  counter, held only for the update and for `prune`'s removal, never while a step runs). The
  file is replaced atomically (temporary file, sync, rename), mode 0600. The file is opened as the
  [lock file](#locking) is: without following a symlink, it must be a regular file of this user
  with one link. A directory that is not usable, a file that fails those checks, is not valid JSON
  of that shape or has out-of-range values (a negative number, a count above 1000000, a `tier`
  that is not this one), or a lock not obtained within 5 seconds (or the time left of the
  deadline) makes the counter **unusable**.
- **Unusable counter.** `decide` never blocks without being able to count: the outcome becomes
  `allow`, `verified: false`, `code` `counter_unavailable`, with `result`, `run_id`, `summary` and
  the other fields still filled from the run, unless the run passed (then `allow`, `verified:
  true`, and a deletion that failed is a warning on stderr).
- [`prune`](#prune) removes counters whose `updated` is older than its age limit (and a file that
  is not a valid counter and older than it by modification time); the end-of-run prune never
  touches counters. It also removes a stale `.verifyctl-<hex>.tmp` file (left by a kill between
  create and replace) older than the age limit, under the same lock; those files are not
  counters and are not counted in `counters_removed`, and `--dry-run` leaves them.
- Tests of the update, including two concurrent callers not losing a count, are tests of the
  counter module, not of the command line.

**Signals and the deadline** are those of `run`: `decide` stops the step, writes the record and
`--output`, counts as the table says and still prints its document, with exit 0.

### show-run

```text
verifyctl show-run RUN_ID [--json] [--log STEP [--bytes N]]
```

Prints what an earlier run stored, by run id, so that a caller killed by its own timeout (and
that lost stdout) or another agent can read it, also for a working tree that was removed since.
The record directory stays private; this command is the supported way to read it.

- **Finding the run id.** A caller keeps the `run_id` of `decide` or `run` from `--output`. One
  that was killed before it could read it takes the newest `run` line of the repository and tier
  in `log.jsonl` of the [state directory](#records-and-logs) (a public file, written for every
  recorded run, holding `run_id`, `repo`, `tier`, `result` and `commit`); it is not signed, like
  the rest of the state. `last --json` finds only clean passes.
- `RUN_ID` must match the run id form (`<yyyymmddThhmmssZ>-<6 characters of a-z2-7>`); anything
  else is a usage error (exit 2) before any file is touched, so a path cannot be injected. The
  id is looked up as `runs/<repo key>/<RUN_ID>/record.json` in each repo key directory, needing
  no working tree and no repo id, as `last --repo`; the first match counts. A `runs/<repo key>`
  that is not usable (a symlink, another owner, group- or world-writable) is skipped with a
  warning on stderr, so one unusable directory does not fail every lookup; the warning is also
  given when no key has the run (`not_found`). A run directory that is not usable (below) under an
  earlier key is `internal` even if a good copy exists under a later key. `show-run` reads no
  config: a global `--config` is still validated like for any command (a missing file is a usage
  error), but its content is never read.
- **The record.** A run directory that is a symlink, owned by another user or group- or
  world-writable is `internal` (exit 1), as is a record that is damaged or whose own `run_id`
  differs from `RUN_ID`, or that is not a regular file of this user with one link (as the log). A record of a newer `schema_version` than this `verifyctl` understands
  is `not_found`, with a message that says so, as `prune` keeps what it does not understand. Without `--log` the output is the record, with the
  schema of [`run`](#run-result) (also an `incomplete` one: `reason` `incomplete`, `finished`
  null, which a still-running run also shows). With `--json` the document is **re-serialised from
  the validated record**, not copied from the file (a field the file lacks is printed with its
  default, except `declaration.wrapped`, which is omitted when the record lacks it); without it,
  a short human summary.
- **`--log STEP`.** A bounded tail of one step's stored log. `--bytes N` (64 to 8192, default
  1500) is allowed only with `--log` (else a usage error). `STEP` is **all digits**: the 1-based
  position in `steps` (a position outside the record's steps is a usage error); **otherwise** a
  step name, which must match exactly one step (no match, or more than one, is a usage error
  that lists the positions). A step whose name is all digits is therefore reached only by its
  position. `STEP` may also be `hook:pre_run` or `hook:post_run` (#72), the log of a [hook](#hooks);
  `:` is not in the step name grammar, so it never names a step. The log is opened as `<nnn>-<name>.log` in the run directory, where `<nnn>` is the
  position as three digits and `<name>` the step name validated against the name grammar: never
  through the `log` path of the record, without following a symlink, and it must be a regular
  file of this user with one link. A step with no log file (`log` null, the step never ran, the
  file was pruned) is `not_found`. The tail is the end of the stored log, cut at a line start
  where possible, **re-cleaned** (as [Step logs](#step-logs), step 2) and re-masked with the
  built-in secret patterns (the `mask_env` values were masked when the log was written; this
  command reads no config), with the same fixed header line as the summary and the window and
  cut rules of the [failure summary](#failure-summary). With `--json` the document is
  [`schemas/cli/show-run-log.json`](../schemas/cli/show-run-log.json) (`schema_version`, `run_id`,
  `position` (an integer, or null for a `hook:` selector), `name`, `header`, `tail`, `bytes`; `name` and `tail` `x-untrusted`); without it, the header line
  and then the tail as plain text.
- **Unknown id:** exit 10 with the error envelope `code` `not_found`, as `last` does for no
  pass; so is a pruned run.
- Exit codes: 0, 1, 2, 10. The tail and `name` are `x-untrusted`.

### runs

```text
verifyctl runs [--repo ID] [--tier lite|full] [--result pass|fail] [--label KEY=VALUE]...
               [--limit N]
```

Lists stored runs, newest first, so that a caller or a person can pick a run id for
[`show-run`](#show-run). It is the non-interactive browse view; `verifyctl` has no TUI.

- **Which runs.** Without `--repo`, the runs of the current working tree (or `--tree`): those of
  the repo id the tree has ([Repo identity](#repo-identity), with the same
  [binding](#binding-an-entry-to-its-repository) rules) whose record's `tree` is this tree's
  root, **by path text**: a worktree recreated at the same path inherits the history of the one
  that was there. With `--repo ID`, every run of that repo id from any tree, which needs no working tree and
  no config entry, as `last --repo`. A tree with no repo id has none (an empty list, not an
  error). `--tier` and `--result` (`pass` or `fail`) filter by the record. A listed `result` can
  also be `not_declared`: a `tier_missing` run whose steps ran is recorded so (every other
  `not_declared` outcome writes no record), and it is listed with its `reason`, but `--result` has
  no such value. `runs` has listed `not_declared` since it was added in 1.13; its schema did not say so, and was
  corrected to match (a defect fix, see [Schema evolution](#schema-evolution)). Each `--label` must match a label exactly (all must; `KEY=VALUE` as for
  [`run`](#labels), a repeated key is a usage error). `--repo` must have the form of a repo id (else a
  usage error); a `--limit` that is not a whole number from 1 to 200 is a usage error.
- **Order and bounds.** By `started`, newest first, ties by the larger run id (the order `prune`
  uses). `--limit N` is 1 to 200, default 20. At most 2000 records are opened per call, newest
  directory first (run ids sort by time, so no record is opened to order them). `truncated` is
  true when records were left unexamined or unlisted: the `--limit` was reached with more
  directories or matching records still to look at, or the 2000 cap was reached before the end.
  It means "more run directories were left unexamined", which can include directories that hold
  no record (a stray empty run directory), so nothing more need be listable.
  With a filter, a listing can be `truncated` although fewer than `--limit` runs matched.
- **Read-only, like `show-run`.** It creates and writes nothing (an absent state directory is an
  empty list), opens each `record.json` without following a link and with the checks of
  [`show-run`](#show-run), and reads no step log. A record that is damaged, of a newer
  `schema_version`, not of its directory, not usable or holding text that cannot be shown (a lone
  surrogate in `tree` or a label) is **skipped and counted** in `skipped`,
  with one warning on stderr; a `runs/<repo key>` that is not usable is skipped with a warning
  too. A listing never fails because of one bad record.
- **Output.** With `--json`, [`schemas/cli/runs.json`](../schemas/cli/runs.json):
  `schema_version`, `repo` (the id that was listed, or null), `runs` (each with `run_id`,
  `started`, `finished`, `tier`, `result`, `reason`, `commit`, `tree`, `dirty`, `changed_count`,
  `duration_s`, `declaration_digest`, `labels`), `truncated` and `skipped`. `tree` and the label
  values are `x-untrusted` and shown with the rule of [Changed files in the
  result](#changed-files-in-the-result) for path text; `repo` and everything else come from a
  validated record. Without `--json` one line per run: `<run_id> <started> <tier> <result>
  (<reason>) <commit, 12 characters or -> <labels as k=v>`, the parenthesised reason only when
  there is one, in the same cleaned form. Nothing here
  is an instruction.
- **Exit codes.** 0, also for an empty list; 1 for an unusable state tree; 2 for a usage error,
  a working tree error or an invalid `--config`; 20 (`untrusted_tree`) for a tree not owned by the
  user, as for every command that takes a tree. It reads the config only for the repo id of a
  tree.

### prune

```text
verifyctl prune [--older-than DURATION] [--dry-run]
```

Deletes run directories (record, changed-file list and step logs) whose run started longer ago
than `--older-than` (default `retention`), across all repos. It keeps the newest clean pass of
each repo id and tier, and of the three declaration digests with the newest passes (what `last` in
a tree could report), so at most three passes per repo and tier survive age; a record without a
digest is no declaration and follows ordinary retention, except that the newest clean pass of a
repo and tier is always kept. `prune` never deletes a run in progress: an `incomplete` record whose tree
lock is held, or whose [recorded step](#locking) is still alive. The record's `tree` is looked
up by path when `prune` runs, so a tree that was renamed, moved, replaced or deleted during the run
has no lock to find and its record is not protected. A `run` also prunes its own repo's
expired runs when it finishes. Schema: [`schemas/cli/prune.json`](../schemas/cli/prune.json).

A `runs/<repo key>` that is not usable as a directory of the
[state tree](#records-and-logs) is `internal`, with its path; `prune` checks all of them before it
deletes anything. A run that cannot be deleted is counted in `kept`, the others are still deleted,
and `prune` warns once on stderr for each. If `log.jsonl` cannot be written after the deletion,
the result is printed as usual, with exit 0 and a warning on stderr.

What `prune` does not understand it keeps, and counts in `kept`: a record of a newer
`schema_version`, a damaged one, one that is not of the directory it is in, a run directory that is
a symlink, is owned by another user or group- or world-writable, or holds a directory. A run
directory with no `record.json` (the process died before the first write) is deleted once the time
in its run id is older than both `--older-than` and one day, and is listed with `repo` null.
Anything in the state directory that is not named like a repo key, a run id or (under
`counters/`) a counter key is left alone. `prune` also deletes counters of [`decide`](#decide)
whose last update is older than `--older-than`, under the lock of the `counters/` directory,
taken without blocking (a locked directory means no counter is removed); the result then has an
optional `counters_removed` count. A stale `.verifyctl-<hex>.tmp` file in `counters/` (a regular file
of the user, older than `--older-than` by modification time) is removed too; it is not counted in
`counters_removed`, and `--dry-run` leaves it. The end-of-run prune never touches counters. A counter
never protects a run and a run never protects a counter. A
symlink inside a run directory is removed, never followed. `prune` creates no directory, and
`--dry-run` writes nothing. Each `prune` that is not a dry run appends one line to `log.jsonl`; the
prune at the end of a run appends one only when it removed something, and never changes the run's
outcome.

### schema

```text
verifyctl schema --list
verifyctl schema NAME
```

Gives callers the JSON Schemas (draft 2020-12) of the **installed** version, the same files as
`schemas/` in the repository, which the package carries. It reads no configuration, needs no
working tree and runs nothing. Exactly one of `--list` and `NAME` is required (else a usage
error).

- `--list` prints the names, sorted, one per line; with `--json` the document of
  [`schemas/cli/schema-list.json`](../schemas/cli/schema-list.json):
  `{"schema_version": 1, "verifyctl_version": "...", "schemas": ["cli/error", ...]}`.
- `NAME` is a listed name: the path under `schemas/` without `.json` (`cli/run`, `defs`, `log`,
  `config`, `declaration`). It prints that schema, indented without `--json` and compact with it
  (the same JSON value; the schema is not wrapped in an envelope, its `$id` says what it is). A
  name that is not listed, however spelled (a suffix, `..`, an absolute path), is a usage error
  (exit 2). A schema's `$ref`s name its siblings relatively (`../defs.json`): fetch each
  referenced name too.

Exit codes: 0, or 2 for a usage error (1 if the installation lacks its schemas).

## Global flags

| Flag | Meaning |
|---|---|
| `--json` | machine output on stdout per `schemas/cli/` |
| `--config PATH` | config file instead of the default (and instead of [`VERIFYCTL_CONFIG`](#environment)); drop-ins are read from its directory's `config.d/`. A path that does not exist is a usage error |
| `--tree PATH` | operate on the working tree containing `PATH` instead of the current directory |
| `--verbose`, `--quiet` | more or less human output on stderr |
| `--version` | print the version |
| `--help`, `-h` | print help |

`--dry-run` exists on `run` and `prune`. There is no `--yes` (nothing asks for confirmation).

The global flags other than `--version` work before and after the command; `--version` only
before it. `--version` with a command is a usage error. `--help` prints help and exits 0 at once,
without running or checking the rest of the command line.

A usage error: a flag name cut short; an empty value; a flag that takes one value
given twice (`--scope` and `--label` are the only ones to repeat); `--verbose` with `--quiet`; a `--config`
that is a directory; a `--wait` or `--older-than` that is not a [duration](#durations) in its
range. An argument that is not understood is never ignored.

On an unexpected error `--verbose` adds a traceback that has the frames and the exception type
names, without any exception message (it can hold a config value or file content).

## Working tree

`verifyctl` does not let git discover a repository. It walks up from the current directory (or
`--tree`) to the first directory that has a `.git` entry; that directory is the tree root. It
follows a `.git` file to the git dir and reads `commondir` for the common dir. A directory
outside any repository, inside a git dir or in a bare repository is a usage error
(`not_a_work_tree`). A tree root, git dir or common dir not owned by the effective user is
refused (exit 20, `untrusted_tree`).

A `.git` that is a symlink, and a `.git` directory that holds a `commondir` file, are
`not_a_work_tree`: neither has a back-pointer, so either could borrow another repository.

A `.git` **file** is accepted only when the git dir points back at this tree; otherwise the
error is `not_a_work_tree`:

- a linked worktree: the git dir is `<common dir>/worktrees/<name>` and its `gitdir` file names
  this tree's `.git`;
- a submodule or separate git dir: `core.worktree` in the git dir's `config` resolves to this
  tree root. `git init --separate-git-dir` does not set it; set `core.worktree` to use such a
  repository.

Git commands run with the hardened invocation of awkit architecture section 13.2 rule 10, with
explicit `--git-dir` and `--work-tree`, `GIT_ALLOW_PROTOCOL=none` and `GIT_OPTIONAL_LOCKS=0`.
No repository hook, filter driver, fsmonitor, textconv, external diff or pager runs, and the
index is not written. Git 2.34 or newer is required. Git is the absolute `git_bin`, else the
first one found on an absolute `PATH` entry. `status` and `ls-files` are each limited to 300
seconds, every other call to 60 seconds; one that exceeds it, or fails unexpectedly, is an
`internal` error. Each git call runs in a session of its own, so it has no controlling terminal.

A repository file that git or `verifyctl` must read and cannot is an `internal` error in every
command, never "not set": a `config` that cannot be read (mode 000, say), and, before every git
call, any of `HEAD`, `index`, `packed-refs`, `config`, `config.worktree`, `info/attributes`,
`info/sparse-checkout`, `info/exclude` and `objects/info/alternates` (in the git dir and the
common dir) and `.gitignore` and `.gitattributes` at the tree root that is a FIFO or a device, not a link to one (git does not
follow a link there), or any other git file that is not a regular file (a FIFO or a device would
block git); the message names the file. A link to `/dev/null`, which
git reads as an empty file, is accepted for the ignore, attributes and sparse-checkout files. The
repository's own `core.excludesFile` is not used: the setting is fixed to
`$HOME/.config/git/ignore`, which is what git reads when it is absent (a relative `HOME` gives
`/.config/git/ignore`, so that the tree cannot supply it). A path named by a file of the
repository (the `.git` pointer, `commondir`, `gitdir`, `core.worktree`) that the system cannot
resolve, as with a symlink loop or a chain of thousands of links, is `not_a_work_tree` for a
pointer and counts as "outside" everywhere else; it never ends the command with an unexpected
error.

These are the only commands run (each with the recipe's options; `<REF>` is the caller's
`--base` text):

```text
git version
git config --file <common dir>/config --includes --show-origin -z --get-all remote.origin.url
git config --file <common dir>/config --includes --show-origin -z --get-regexp '^include\.path$|^includeif\..*\.path$'
git config --file <git dir>/config --get core.worktree
git config --list -z
git rev-parse --git-common-dir
git rev-parse --verify --quiet --end-of-options "<REF>^{commit}"
git symbolic-ref --quiet HEAD
git merge-base <base> <head>
git merge-base --is-ancestor <commit> <head>
git ls-tree -r -z --full-tree <commit>
git ls-tree -z <commit> -- .verifyctl.yaml
git ls-files -s -z
git status --porcelain=v2 -z --no-renames --untracked-files=all --ignore-submodules=all
git cat-file -s <object>
git cat-file blob <object>
```

The `remote.origin.url` and include directive queries get `--git-dir=<common dir>`
([Repo identity](#repo-identity)). `core.worktree` is read from the common dir's `config` too,
to find the main checkout when the common dir is not named `.git`.

`rev-parse --git-common-dir` runs once, before the first other command that reads the
repository. It must name the common dir found above, else the error is `internal`.

`cat-file` never gets `--filters` or `--textconv`. When nothing is declared, only `version`,
`config` and `rev-parse` (of the common dir and of `HEAD`) run; `symbolic-ref` runs only for an
unborn `HEAD` of a reftable repository.

## Changed files

`--base REF` (default `HEAD`) is resolved to a commit; a ref that does not resolve, or that has
no merge base with `HEAD`, is a usage error (`bad_base`). The comparison point is the **merge
base** of that commit and `HEAD`, the first one git prints. `merge-base` exiting 1 with nothing
on standard error means there is none; any other failure is an `internal` error. For `--base`,
`rev-parse` exiting 1 or 128 means the ref names no commit; any other failure is `internal`.

`HEAD` has no commit only on an unborn branch: `rev-parse` exits 1 with nothing on standard
error, and `HEAD` names a `refs/` path that has neither a loose file (in the common dir or the
git dir) nor a `packed-refs` entry. Any other failure is `internal`, including a `HEAD` that
names a blob or a tree and a ref that is empty, garbled or unreadable.

In a repository with the reftable ref backend the `HEAD` file is a fixed stub
(`ref: refs/heads/.invalid`) and git is as silent about an unreadable table as about an unborn
branch. There `HEAD` is unborn only if `symbolic-ref --quiet HEAD` exits 0 and prints a legal
ref name under `refs/`; otherwise (a garbled, truncated, empty or missing table, or damage inside
one table that makes git print a garbled name) it is `internal`, as on the files backend. Damage
that leaves `HEAD` readable, or that turns the name into a different valid name, cannot be seen
from the outside; a `rev-parse` of a damaged branch is reported as git reports it. A files-backend
repository whose `HEAD` file is `ref: refs/heads/.invalid` is `internal` too (it was an unborn
branch before), because that name is the reftable stub.

A shallow clone (`<common dir>/shallow` exists) has its history cut for these commands, so only
a base that resolves to `HEAD` works there; any other is `bad_base` with a message that says
the clone is shallow and suggests `--scope all` or `git fetch --unshallow`.

The changed files are the union of:

- **committed:** entries (path, mode, object id) that differ between the merge base and `HEAD`;
- **staged:** entries that differ between `HEAD` and the index, including unmerged entries;
- **unstaged and untracked:** every path `git status` reports, untracked files listed one by
  one. If `git status` warns that it `could not open directory`, or prints `Permission denied`
  for any path, the error is `internal`: changes would be missing from the list;
- **damaged submodules** (counted as unstaged): each submodule in the index whose path is not a
  directory reached without a symlink, or is a non-empty directory with no `.git` entry. An
  empty directory (not initialised) is not listed.

A rename is a deletion and an addition, so both names are listed. Ignored files are not changes.
In a repository with no commit, every tracked and untracked file is changed; `--base` other
than `HEAD` is `bad_base`.

`dirty` is true when anything is staged, unstaged or untracked at the start of the run.

Limits of detection:

- Filter drivers are switched off and the user's line-ending settings are not read, so in a
  repository that uses Git LFS, another filter or `core.autocrlf`, a file whose timestamp changed
  can be listed although git would call it clean. It then stays listed, because the index is not
  written. The effect is that `dirty` is true, so no run is a clean pass and `last` finds
  nothing, and a file outside every package selects every package. Running a plain `git status`
  refreshes the index and clears it until the file is touched again. `verifyctl` never runs
  filters to avoid this.
- A nested repository or a worktree placed inside the tree and not ignored is listed as one
  entry with a trailing `/`. It keeps the tree dirty; the repository should ignore such trees.
- A submodule pointer committed or staged is seen. A submodule checked out at another commit
  without staging it, and changes inside a submodule, are not.
- A submodule outside a sparse checkout has no directory and is listed as damaged: the listed
  commands cannot tell it from a removed one. Such a checkout is always `dirty`.
- A file marked `assume-unchanged` or `skip-worktree` is not looked at.
- The user's global git config is not read; the default `~/.config/git/ignore` still applies.
  An ignore file named by the repository (`core.excludesFile`) is not used. A `.gitignore` or
  `.gitattributes` at the tree root that is a FIFO or a device, not a link to one, is refused up front (see Working
  tree). One in a subdirectory still holds `git status` until the 300 second limit, and ends the
  command as `internal`: `verifyctl` does not walk the tree to find it.

The paths are written to a file, never put in argv: each path relative to the tree root,
terminated by a NUL byte, sorted by bytes. Steps get its location in
[`VERIFYCTL_CHANGED_FILES`](#step-environment).

## Selection

With `--scope auto`:

1. If there is no changed file, nothing is selected (`no_changes`).
2. A package is **matched** when a changed file is at or below one of its `paths`, or matches one
   of its [`globs`](#globs).
3. If any changed file matches no package, every package is selected. So it is when the root
   `.verifyctl.yaml` (in any ASCII letter case) changed, even if a package lists it, and whatever
   the declaration's source.
4. Otherwise the matched packages are selected, and every package that depends on a selected
   one, directly or indirectly. A package with a path strictly below a changed entry (a
   submodule, symlink or nested repository listed as one entry), or with a [glob that could
   match below it](#globs) (for an entry only, never a regular file), counts as matched too, but
   does not make that entry match a package for step 3.
5. The repo-wide (top-level) steps are selected whenever anything changed.

`--scope all` selects the repo-wide steps and every package, whatever changed. Naming packages
selects exactly those: no dependents, no dependencies, no repo-wide steps, whatever changed. A
value given twice counts once.

The `auto` selection is always computed, so a narrower request is visible: `scope.uncovered`
lists the packages `auto` would have selected that this run did not select, and
`scope.uncovered_repo_wide` is true when `auto` would have selected the repo-wide steps and this
run did not. It is false when no repo-wide list is declared for the tier, since there is then
nothing to leave out (an empty list is declared). Neither changes `result`. A caller that names
packages checks both. `scope.uncovered` and `missing` are both listed in run order.

Order: repo-wide steps first, then packages with every package after those it depends on.
Unrelated packages go by name. The packages of one dependency cycle run together, by name, and
the cycle takes its place by its first name. Steps keep their declared order. This is the
**serial order**; a run that [runs packages in parallel](#parallel-packages) reports in it too.

A repository that has its own affected-package tool can declare a repo-wide step that calls it
with [`VERIFYCTL_BASE`](#step-environment) and no packages.

## Outcomes

A run's `result` is `pass`, `fail` or `not_declared`. `not_declared` means **nothing was
verified** although nothing failed. `reason` is null only for `pass`.

| `result` | `reason` | When | Exit |
|---|---|---|---|
| `pass` | null | at least one step ran, every step passed, every selected package declares the tier | 0 |
| `fail` | `step_failed` | any step failed, timed out or could not start | 12 |
| `fail` | `interrupted` | SIGINT, SIGTERM or SIGHUP after the first step started | 12 |
| `fail` | `deadline` | `--deadline` expired after the first step started, or after the record was written and before any step (#60) | 12 |
| `fail` | `hook_failed` | the `pre_run` [hook](#hooks) did not pass; no step ran (#72) | 12 |
| `fail` | `incomplete` | only in a stored record: the process died without finishing | - |
| `not_declared` | `no_declaration` | neither a user-config declaration nor a committed file | 10 |
| `not_declared` | `not_enabled` | a committed file exists and the repo is not enabled or has no repo id | 10 |
| `not_declared` | `no_changes` | `--scope auto` and no changed file | 22 |
| `not_declared` | `tier_missing` | a selected package does not declare the tier, or nothing selected does | 23 |
| `not_declared` | `no_steps` | the tier is declared by everything selected, as empty lists only | 10 |

The rows are checked in this priority: `interrupted` and `deadline` (whichever came first),
`hook_failed` (no step ran then, so it cannot meet `step_failed`), `step_failed`, then the `not_declared`
rows in table order. So a failed step gives `fail` even when another package lacks the tier.
With `tier_missing` the steps that are declared still run, and `missing` lists the packages that
lack the tier. The repo-wide list is optional when packages are declared: its absence alone is
not `tier_missing`.

**A caller reads `reason`, not only the exit code.** What to do differs:

| `reason` | Exit | The caller should |
|---|---|---|
| `no_declaration`, `not_enabled` | 10 | fall back to its own instructions |
| `no_steps` | 10 | treat it as deliberately nothing to run |
| `no_changes` | 22 | fix its call: pass `--base` or `--scope all` |
| `tier_missing` | 23 | report the gap in `missing`; the steps that ran passed |

`no_changes` is not a pass: a worker that committed and then ran with the default base has
verified nothing. The human message says so (`no changed files since HEAD; pass --base or
--scope all`, with the actual base).

**Coverage.** `scope.coverage` is `all` when every step list declared for the tier, repo-wide
and of every package, was selected and run, and every package declares the tier. Otherwise it is
`partial`. It is also `partial` for `no_changes`, and when nothing selected declares the tier. An
`auto` run can therefore have coverage `all`.

**Tree changes during a run.** `changed_during_run` is true when, after the last step, `HEAD`
differs from the start, or a tree that started clean has a staged or unstaged change to a tracked
file. New untracked files do not count. It does not change `result`. If the state after the last step cannot be read, it is true.

### Why a step did not pass

`steps[].status` and `steps[].cause` are the whole machine-readable account; the exit code of
the run is 12 for all of them (`reason` `step_failed`, `interrupted`, `deadline` or, for a configured `pre_run` that did not pass, `hook_failed`).

| `status` | `cause` | `exit_code`, `signal` | Meaning | The caller should |
|---|---|---|---|---|
| `fail` | null | the exit code, or the signal that ended it | the check ran and failed | read the log, fix, run again |
| `timeout` | null | what the step ended with after SIGTERM or SIGKILL | it outlasted its `timeout` | raise the timeout or fix the check |
| `error` | `not_started` | null, null | the command or its `dir` could not be used; nothing ran | fix the declaration or the environment |
| `error` | `not_stopped` | the exit, or null if it was lost | the check passed or its status was lost, but processes of the step could not be stopped | stop them; the next run is refused `stale_step` until they are gone |
| `fail`, `timeout`, `interrupted` | `not_stopped` | as above | as the status says, and processes are left too | as the status says, and stop them |
| `interrupted` | null | the signal | `verifyctl` was signalled, or its deadline expired, during the step | run again |
| `not_run` | null | null, null | an earlier step left processes behind or the run was interrupted | see the step that did |
| `pass` | null | 0, null | | |

A step that is `error` with `cause` null does not occur. The `message` text of the cause is in
the warning on stderr, not in the result.

### No-result outcomes

The ways a command reports that it has nothing to give, in one table. The shapes differ by
command and are not aligned (design D36): read the exit code first, then the field named.

| Command | Situation | Exit | Shape | Read |
|---|---|---|---|---|
| `run` | nothing declared, repo not enabled | 10 | result, `not_declared` | `reason` `no_declaration`, `not_enabled` |
| `run` | the tier declares no step | 10 | result, `not_declared` | `reason` `no_steps` |
| `run` | no changed file | 22 | result, `not_declared` | `reason` `no_changes` |
| `run` | a selected package lacks the tier | 23 | result, `not_declared` | `reason` `tier_missing`, `missing` |
| `run` | tree held by another run | 20 | error envelope | `error.reason` `busy`, `error.details.holder` |
| `run` | a step of an earlier run still runs | 20 | error envelope | `error.reason` `stale_step`, `error.details.holder` |
| `run` | interrupted before the first step, or `--deadline` expired there | 12 | error envelope | `error.code` `interrupted` |
| `run` | a step failed or was interrupted | 12 | result, `fail` | `reason`, `steps[]` |
| `run --dry-run` | any of the above that is a result | as the real run | result with `dry_run: true` | `result` null if steps would run |
| `show-declaration` | nothing declared | 10 | result, `source` `none` | `reason` `no_declaration`, `not_enabled` |
| `validate` | nothing declared | 0 | result | `source` `none`; nothing to check is not a failure |
| `last` | no clean pass | 10 | error envelope | `error.code` `not_found` |
| `prune` | nothing to remove | 0 | result | counts |
| `decide` | any outcome of a started run | 0 | decision document | `decision`, `verified`, `code`; exit 0 is **not** a pass |
| `show-run` | unknown, pruned or newer-version run | 10 | error envelope | `error.code` `not_found` |
| `runs` | no stored run matches | 0 | result | `runs` empty |

A result has no `error` key and an envelope has nothing else but `schema_version` and `error`;
that is how a caller tells them apart. For `run`, every exit other than 0 is not a pass; `decide`
exits 0 for every outcome and its pass is `verified: true`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success; for `run`, `pass`; for `decide`, a decision document was printed (read `verified`) |
| 1 | internal or unexpected error, including git missing or older than 2.34 |
| 2 | usage error, invalid config or declaration, bad base, not a working tree |
| 10 | `run`: `not_declared` (`no_declaration`, `not_enabled`, `no_steps`); `show-declaration`: none; `last` and `show-run`: none found |
| 12 | `run`: `fail`, including timeout, interruption, deadline and a failed pre-run hook |
| 20 | refused: `reason` `busy`, `stale_step` or `untrusted_tree` |
| 22 | `run`: `not_declared`, `no_changes` |
| 23 | `run`: `not_declared`, `tier_missing` |

`run --dry-run` exits with the code of the `not_declared` result the real run would give (10, 22
or 23, even when steps would run), and 0 otherwise.

## Errors

Errors go to stderr. With `--json`, a command that has no result also prints an error envelope on
stdout ([`schemas/cli/error.json`](../schemas/cli/error.json)):

```json
{"schema_version": 1, "error": {"code": "refused", "reason": "busy",
 "message": "another run holds this tree"}}
```

The envelope carries `schema_version` first, like every result.

**Details.** `busy` and `stale_step` also carry `error.details`, the machine-readable account of
who holds the tree (nothing else has `details`):

```json
{"schema_version": 1, "error": {"code": "refused", "reason": "stale_step",
 "message": "a step of run 20261221T140000Z-k3m7qa (session 4242) is still running in this tree",
 "details": {"holder": {"run_id": "20261221T140000Z-k3m7qa", "session_id": 4242, "alive": true}}}}
```

`holder.run_id` is the run that holds the lock or left the step, `session_id` the session (and
process group) id of its step, `alive` is always true: a holder is reported only when it is
there. With `busy`, `run_id` and `session_id` are null while the holder has no step running (it is
still starting, or between two steps) or the step in the lock file is not verifiably there; a caller then waits and tries again. With `stale_step` both
are set, and the caller stops that process group (`kill -TERM -- -<session_id>`) or waits for it.
The values are made by `verifyctl`, never text from the repository. The run id is that of the
holder's record in `runs/` if it got that far. When the holder ran [packages in
parallel](#parallel-packages) and more than one of its steps is verifiably alive, `session_id` is
the lowest and the optional `session_ids` (sorted integers, all of them) is added (#76); it is
absent otherwise.

A command that cannot write its output (a closed pipe or stdout, a full disk), or is interrupted
while writing it, exits 1. A character that stdout or stderr cannot encode is printed as `?`;
`--json` output is ASCII.

A `fail` or `not_declared` outcome is a result, not an error: the result object is printed, with
no envelope.

| `code` | Exit |
|---|---|
| `usage`, `invalid_config`, `invalid_declaration`, `bad_base`, `not_a_work_tree` | 2 |
| `not_found` | 10 |
| `interrupted` (before the first step started) | 12 |
| `refused` (with `reason`) | 20 |
| `git_unavailable`, `internal` | 1 |

`invalid_config` and `invalid_declaration` messages name the file and key, never the value. An
invalid declaration runs nothing and writes no record.

## Step execution

- Each step runs from its `dir` with standard input from `/dev/null`, standard output and error
  joined into one pipe, and **its own session and process group**, so it has no controlling
  terminal.
- A command name without a slash is looked up on `PATH`; relative and empty `PATH` entries are
  dropped, both for the lookup and in the step's environment; when no entry is left, or there is
  no `PATH`, the step gets no `PATH` and no such name is found. A name with a slash is resolved
  from the step's `dir`. A command that cannot be started makes the step `error`, as does a
  `dir` that at that moment is not a directory inside the working tree (or names `.git`). The reason
  goes to standard error.
- **Timeout:** every process group in the step's session gets SIGTERM, then SIGKILL after `kill_grace` (the repository's, #79). The step
  is `timeout` whatever it exits with. Later steps still run.
- **Leftovers:** when the step's first process exits, anything left in its session is stopped the
  same way, also in a process group made inside the step (as `timeout` and `set -m` do). A step
  cannot leave a background process behind through `verifyctl`.
- **Not stopped:** if a process of the step is still there after SIGKILL, or the step's first
  process was reaped by something else or did not exit after SIGKILL (also where `/proc` is not
  available), a step that would be `pass` is `error`; `fail`, `timeout`
  and `interrupted` stay as they are. Its `cause` is `not_stopped`.
- **Output after exit:** `verifyctl` waits at most `kill_grace` (the repository's) plus 5 seconds for the pipe to
  close, then stops reading.
- **Signals:** SIGINT, SIGTERM or SIGHUP stops the current step as for a timeout, skips the
  remaining steps (`not_run`) and records `fail`, `interrupted`. A second signal sends SIGKILL at
  once and stops waiting for output. A signal that was ignored when `verifyctl` started (as under `nohup`) stays ignored for
  SIGHUP.
- `verifyctl` signals only process groups in a session it created for a step, never by name or
  pattern.

Only a process that starts its own session escapes and is not stopped. Finding the other groups
of a session needs `/proc`: without it (macOS) only the step's first process group is stopped,
and whether something is left cannot be told. SIGKILL of
`verifyctl` itself leaves the current step running; on Linux the step's first process is also
asked to receive SIGTERM when `verifyctl` dies (`PR_SET_PDEATHSIG`, best effort). The next run
in that tree [refuses](#locking) while the step's processes are still there.

A step's `status` is `pass`, `fail` (non-zero exit or killed by a signal), `timeout`, `error`,
`interrupted` or `not_run`.

### Step environment

A step inherits the caller's environment, without the variables named in `drop_env`, the repository's
`extra_drop_env` (#79; reliable only for a bound entry under `require_clone`, see
the Reliability bullet in the [Config](#config) section) and without
`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`,
`GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_QUARANTINE_PATH`, `GIT_NAMESPACE`, `GIT_PREFIX`,
`GIT_CONFIG`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>` and
`GIT_CONFIG_VALUE_<n>`, and with:

| Variable | Value |
|---|---|
| `VERIFYCTL_RUN_ID` | the run id |
| `VERIFYCTL_TIER` | `lite` or `full` |
| `VERIFYCTL_TREE` | the tree root, absolute |
| `VERIFYCTL_PACKAGE` | the package of this step; empty for a repo-wide step |
| `VERIFYCTL_PACKAGES` | the selected package names, space-separated, in run order |
| `VERIFYCTL_BASE` | the merge-base commit sha; empty when there is no commit |
| `VERIFYCTL_CHANGED_FILES` | absolute path of the [changed-file list](#changed-files) |

## Records and logs

State is under `$XDG_STATE_HOME/verifyctl/` (default `~/.local/state/verifyctl/`), mode 0700,
files 0600. There is no database. A relative `XDG_STATE_HOME` is ignored. A directory of the state
tree, from `verifyctl/` down, that is a symlink, is owned by another user or is group- or
world-writable is not used (`internal`); one that others can only read is set back to 0700.
Directories above `verifyctl/` may be symlinks. A log is created exclusively: nothing already at
its path is written to or followed. A log that cannot be written leaves no file.

```text
runs/<repo key>/<run id>/record.json    the run result
runs/<repo key>/<run id>/changed-files
runs/<repo key>/<run id>/<nnn>-<step>.log
runs/<repo key>/<run id>/hook-<pre_run|post_run>.log     only with a hook (#72)
locks/<tree key>.lock
counters/<counter key>.json             decide's retry count, one per tree and tier
log.jsonl
```

Keys are the first 16 hex digits of the SHA-256 of the repo id, or of the device and inode of the
tree root (so that two paths to one directory, such as a bind mount, share a lock). A
run id is `<UTC yyyymmddThhmmssZ>-<6 characters of a-z2-7>`; its directory is created
exclusively, with a new id on a collision. `<nnn>` is the step's position in the run, from
`001`.

A run that will start a step writes `record.json` **before the first step** with `result: fail`,
`reason: incomplete` and `finished: null`, replaces it after each step and again at the end.
Every write goes to a temporary file in the same directory, is synced and renamed, so a record is
never half written.
A run that starts no step writes no record. A step log that cannot be written is a warning on standard error: the step keeps its
status and its `log` is null. A signal before the first step, after the record was written,
ends the record as `fail`, `interrupted` with every step `not_run` (`deadline` for a
[deadline](#deadline)).

`record.json` has the shape of the [`run` result](#run-result). The record directory is private;
callers use the JSON output or `--output`.

`log.jsonl` is a public, append-only log, one JSON object per recorded run or prune, each
appended with a single `write` on a file opened with `O_APPEND`
([`schemas/log.json`](../schemas/log.json)). It holds ids, outcomes and counts, never paths of
files, argv or output. In a run line `failed` counts the steps that are `fail`, `timeout`,
`error` or `interrupted`, not `not_run`. A line torn by a failed write is ended before the next
append; readers skip a line that is not a whole JSON object.

### Step logs

A log holds the step's combined output, processed before it is written; no unprocessed output is
ever on disk.

1. While the step runs, the last `log_max_bytes` (the repository's effective value, #79) plus 64 KiB of raw output are held.
2. Terminal escape sequences are removed; a string sequence (such as OSC) without its
   terminator ends before the end of its line. Carriage returns become newlines. Other control
   characters except tab and newline, bidirectional and invisible characters (variation
   selectors among them) and each byte of invalid UTF-8 become `U+FFFD`.
3. [Secrets are masked](#masking).
4. The result is cut to its last `log_max_bytes`, from the first line start after the cut point,
   or at a character boundary if only blank text would be left from there. When output was dropped,
   `truncated` is true and the log starts with the line
   `[verifyctl: earlier output dropped; <n> bytes received]`, which is not counted in
   `log_max_bytes`.

When the raw buffer dropped output, whatever remains of its first 64 KiB after steps 2 and 3 is
discarded before step 4, so part of a secret shorter than that is not exposed.

The log of a step is written when the step ends, also after a timeout or interruption. Log
content is untrusted text.

### Masking

Replaced by `[masked]`, in step logs, whether it is found before or after escape sequences are
removed:

- every value, of 8 characters or more, of a variable named in `mask_env`, as the caller had it
  (also when `drop_env` names it), and each line of a multi-line value that has 8 characters or
  more without its surrounding blanks. A multi-line value is also matched whole when it was
  printed with CRLF (which step 2 makes two newlines);
- tokens, not preceded by a letter, digit or `_`, matching `gh[pousr]_[A-Za-z0-9]{20,}`, `github_pat_[A-Za-z0-9_]{20,}`,
  `glpat-[A-Za-z0-9_-]{20,}`, `sk-[A-Za-z0-9_-]{20,}`, `xox[abposr]-[A-Za-z0-9-]{10,}` or
  `AKIA[0-9A-Z]{16}`;
- the path of a `https://hooks.slack.com/services/...` URL;
- the userinfo of a URL that holds a password. A password holding `/`, `?` or `#` is found
  after `://user:` when it has no `@`, blank, quote `"`, `<` or `>` and is at most 256 characters,
  as is the user name; digits followed by `/`, `?` or `#` are a port, not a password;
- the value of an `Authorization:` header: the word in any case, also as the end of a longer word
  (`HTTP_AUTHORIZATION`, `Proxy-Authorization`), also with its quotes escaped as in JSON, and not
  when followed by a second colon (`authorization::`);
- a PEM private key block, including one whose first or last line is missing. Such a block
  covers the adjoining lines that look like key material (blank, a PEM header, base64 only, or
  ending in 16 or more base64 characters, trailing quotes and commas ignored). Without its first
  line, the one line just before the END line also counts when its last blank-separated word is
  base64 of 4 or more characters, in a multiple of 4. A BEGIN line followed by another BEGIN line
  before any END line is a block without its end. Everything between a BEGIN line and the END
  line that closes it is masked, whatever it looks like.

Masking is a safeguard, not a guarantee. Known gaps, where a secret or part of it may be written:

- a stray escape introducer in front of a token that also has a colour code inside it;
- a token split by an invisible or control character or a byte that is not UTF-8;
- part of a URL password that holds `@` and also `/`, `?` or `#`;
- part of a secret longer than 64 KiB, escape sequences inside it counted, that the raw buffer
  cut.

## Run result

Schema: [`schemas/cli/run.json`](../schemas/cli/run.json) (dry run:
[`schemas/cli/run-dry-run.json`](../schemas/cli/run-dry-run.json)). Fields marked `x-untrusted`
hold text chosen by a repository.

```json
{
  "schema_version": 1,
  "run_id": "20261221T140000Z-k3m7qa",
  "result": "fail",
  "reason": "step_failed",
  "tier": "lite",
  "repo": "github.com/example/shop",
  "tree": "/home/u/src/shop",
  "commit": "0123456789012345678901234567890123456789",
  "base": {"ref": "main", "commit": "1123456789012345678901234567890123456789",
           "merge_base": "1123456789012345678901234567890123456789"},
  "dirty": true,
  "changed_during_run": false,
  "changed_count": 3,
  "changed_files": ["core/a.py", "core/b.py", "api/c.py"],
  "changed_files_truncated": false,
  "changed_files_altered": 0,
  "scope": {"requested": ["auto"], "coverage": "partial", "uncovered": [],
            "uncovered_repo_wide": false},
  "packages": ["core", "api"],
  "missing": [],
  "declaration": {"source": "committed", "differs_from_base": false, "read_from": "working_tree", "wrapped": false,
                  "digest": "sha256:9f2c...64 hex digits"},
  "started": "2026-12-21T14:00:00Z",
  "finished": "2026-12-21T14:00:09Z",
  "duration_s": 9.1,
  "steps": [
    {"package": "core", "name": "step-1", "argv": ["uv", "run", "ruff", "check"],
     "status": "fail", "exit_code": 1, "signal": null, "duration_s": 0.4,
     "log": "/home/u/.local/state/verifyctl/runs/.../001-step-1.log", "truncated": false,
     "cause": null}
  ]
}
```

`commit` is `HEAD` at the start (null with no commit). `packages` holds selected package names,
not the repo-wide list. `repo` is null when there is no repo id.

Nulls: `commit` and `base` are null when the repository has no commit. For `no_declaration` and
`not_enabled`, `base`, `dirty`, `changed_count` and `scope` are null, `packages`, `missing` and
`steps` are empty, `declaration.source` is `none` and `declaration.digest` is null. Every other result has `dirty`,
`changed_count` and `scope`. `steps` is empty for `no_changes` and `no_steps`.

A dry run has `dry_run: true`, the would-be `result` and `reason` when it would be
`not_declared` (else `result: null`), the same selection fields, `time_bound` and `steps` with
`package`, `name`, `argv`, `dir` and `timeout_s`. A `tier_missing` dry run lists the steps that
would run.

`steps[].cause` is `not_started`, `not_stopped` or null; with `status` it says why a step did not
pass ([Why a step did not pass](#why-a-step-did-not-pass)). A record written by an earlier
version has no `cause`.

A run that has the features below also prints, always in a version that has them (the schema does not require them, like `labels`: an older record re-serialised may omit them): `labels` ([Labels](#labels), #73), `hooks` ([Hooks](#hooks), #72, with
`pre_run` and `post_run` each null or a step-like object), and, **only for a run whose declaration
set `parallel_packages`**, `concurrency` ([Parallel packages](#parallel-packages), #76). A dry
run also has `selection`: one entry per declared package, in the serial order of the whole
declaration (an empty list when nothing is declared), with `package`, `selected`, `reason`
(`matched`, `dependent`, `unmatched_file` for a package selected only because some changed file
matched no package (or the declaration file changed), `named`, `all`, or null when not selected;
a package that owns a changed file is `matched` even then), `matched_count` (changed files it owns,
by its `paths` and `globs`; a package selected only through a glob that could match below a
changed entry is `matched` with `0`; the count of the changed files of the run, whether
or not the package is selected) and, for a package with `globs`, `globs`: a list of
`{"glob", "count"}` sorted by bytes (`glob` is `x-untrusted`, shown as a changed path is).

`declaration` also has `read_from` (`working_tree` or `base` for a committed declaration, null
otherwise; [Declaration policy](#declaration-policy)) and `wrapped` (true when a
[step wrapper](#step-wrapper) is configured for the repository and a declaration ran, even if no
step was selected; false when none is configured or no declaration was found). A version that has
them always prints them; they are absent only in records written by an older version.

### Changed files in the result

A run result (also a record and a dry run) has three fields next to `changed_count`, so that
a caller can record what a check covered and notice a pass on an empty or unrelated change.
They are always present in the output of a version that has them and absent only in records
written by an older one:

- `changed_files`: the [changed files](#changed-files), in the byte order of the changed-file
  list, as paths relative to the tree root (a trailing `/` for a nested repository entry, as in
  the list), **at most 200 paths and at most 16384 bytes of path text in all**. `null` exactly
  when `changed_count` is `null`; `[]` when it is 0. Marked `x-untrusted`: names are chosen by
  whoever wrote the tree.
- `changed_files_truncated`: true when a path of the list is not in `changed_files` (the count
  or the byte limit stopped the list).
- `changed_files_altered`: how many of the listed paths are not shown as they are on disk.

**Path text.** The JSON is ASCII, the list file is exact bytes, so a path is shown by a rule of
its own, not the cleaning of step logs (which removes whole escape sequences): the path is read
as UTF-8 and every unit is kept as it is **except** that each byte of invalid UTF-8, each C0 or
C1 control character, DEL (so a newline, a tab or an escape character), and each bidirectional
or invisible character (as in [Step logs](#step-logs), step 2) becomes one `U+FFFD`, one for one,
so the rest of what looked like a sequence stays visible as plain text. A path whose shown text
is over 512 bytes is cut at a character boundary at 512 bytes; the 16384 bytes in all also
count shown text (an invalid byte or control becomes the 3 bytes of `U+FFFD`). A path that was changed in either way counts
in `changed_files_altered`; two altered paths can look equal. Exact bytes are available only to
a step, through `VERIFYCTL_CHANGED_FILES`.

The schemas describe what this version prints, in which the three fields are required; a record
written by an older version, read back, lacks them. The byte limits (512 per path, 16384 in
all) are enforced by the tool and the record model; JSON Schema cannot express them.

**Reading it back.** A run that started no step writes no record, so there is then no list to
read back; a caller that needs `changed_files` after it lost stdout reads it with
[`show-run RUN_ID --json`](#show-run). `decide` does not carry the list.

### Time bound

A dry run says how long the real run can take, so that a caller can set its own time limit:

```json
"time_bound": {"steps_s": 600, "stop_s": 51, "hooks_s": 0, "lock_wait_s": 60, "total_s": 711}
```

All are seconds. `steps_s` is the sum of the timeouts of the steps that would run, `stop_s` is
`kill_grace` (the repository's, #79) plus 7 seconds for each of them (SIGTERM and the grace, 5 seconds for the output to
close and, once more, up to 2 seconds to release a group that cannot be killed: Step execution), `lock_wait_s` the wait in force (`--wait` or `lock_wait`; 0 when
nothing is declared, because that run takes no lock) and `total_s` their sum. [Hooks](#hooks) add `hooks_s`, in the sum (#72): for each configured hook that would run,
its `hook_timeout` plus `kill_grace` plus 7 seconds; `hooks_s` is always present (in a version that
has it) and is 0 when no hook would run. For a run that [runs packages in parallel](#parallel-packages) the bound is still this
serial sum, which it never exceeds. It is the worst
case, every step running to its timeout, and holds for a run that is not interrupted. It does not
include the git calls that find the working tree and its changes, which are each limited to 60
or 300 seconds and usually take well under a second, nor the overshoot of polling and the writing
of the record (milliseconds): the caller adds a margin. The same plan
(same tree, same flags) gives the same bound; the real run's selection can differ if the tree
changes in between.

`--deadline` is not part of the bound: it asks the run to stop earlier, and the stop itself takes
what [Deadline](#deadline) lists (the repository's `kill_grace` plus up to 7 seconds for the running step, once),
so `stop_s` is the worst case for every step and a caller's limit is checked against `total_s`
or, with a deadline, against the deadline plus that stop.

## Schema evolution

The policy for changes to everything a caller reads, in force since 1.0.0. It follows the design
guide (section 13: semver, a breaking change after 1.0 is a `!` commit and a registry update) and
adds what that section leaves open. Before 1.0 any of this could change.

**Versions.** A JSON document of the interface carries its own `schema_version` (an integer,
`1` today) as the first key: every `--json` result and error envelope, and `record.json`. It
changes only with a breaking change to that document. The version of the tool (`--version`,
`schema --list`) says which additive fields can exist. `schema NAME` prints a bare JSON Schema, not
a result: it has no `schema_version`, and its version is the tool's (its `$id` and `--version`). A
`log.jsonl` line is read with the schema of the major that wrote it. The other documents are versioned by
what they are: the declaration by its `version` key, the config by the tool's own version (it has
no version key: a key a version does not know is rejected, so a new key needs a new
`verifyctl`; the declaration `version` bumps only for a breaking change to the declaration),
and each `log.jsonl` line by its `event` (a log outlives upgrades and mixes versions, so a line has
no `schema_version`; fields added to it are optional in its schema; a new `event` is additive and
readers skip a line with an `event` they do not know).

**Breaking** (a major version, a `!` commit, a new `schema_version` of the document): removing,
renaming or retyping a field; making an optional field required or null where it was not; changing
what a field, an exit code or a `reason` means, or the exit code of a result; a new exit code for
an outcome that already has one; a new value of an enum that a caller acts on per value (a new
`result`, a new error `code`, a new `status`, a new `source`, a new `reason` of `not_declared`, a
new error `reason` of a refusal such as `busy`, `stale_step` or `untrusted_tree`, which the caller
table treats value by value); tightening what a caller may send (a flag value, a
declaration or config the tool used to accept and now rejects); removing or renaming a command
or flag. A rejection that fixes a defect or a security hole is allowed in a minor or patch
release and is called out in the release notes: it is not a breaking change. So is a schema
change that only makes a schema describe what the tool already printed (the `runs` schema
allowing the `not_declared` result it has always listed): it is a defect fix, and the release
notes call it out.

**Additive** (a minor version, a `feat`): a value outside the old domain of a field that only a new opt-in selector
returns, which a caller never sends unless it asks (`show-run --log hook:NAME` returns `position` null; #72); a new `reason`
of `fail` that occurs only when the user configured the feature (`hook_failed`, only with a hook; like `deadline`
with `--deadline`); a new command; a new optional flag; a new field in a
document; a new `reason` of `fail`, because the caller acts the same on every such value (not a
pass; read the message); a new exit code that belongs to a new
command or a new optional flag; a new value of a field that documents itself as open (the
`x-untrusted` texts); a new schema file; a new `code` of the `decide` document (the fields `decision` and `verified`
of it are closed: a new value of either is breaking); a looser validation; a new key in the declaration or the
config, which is additive for the tool but is rejected by an older `verifyctl` (`extra=forbid`),
so a file that uses it needs the newer tool; accepting what used to be refused or to fail closed
(a `clone` that names a bare repository, #85, matches the worktrees of that repository where it
used to give no repo id). A pass never gets a new `reason`, and no existing outcome changes its
exit code.

The test for both lists is whether callers must act per value: a value they treat alike (not a
pass) can be added, one they act on separately cannot.

**What callers must do.**

- Ignore fields they do not know. Never reject a document for an extra key.
- Read `schema_version` and refuse (treat as an error, not as a pass) a document whose major is
  higher than the one the caller was written for.
- Take `result: pass` with exit code 0 as the only pass. Treat any `result`, `code`, `reason`,
  `status` or exit code not listed in the interface as not a pass, and read its message.
- Read the exit code first, then the document; a document is not needed to know failure. The one
  exception is `decide`, whose answer is its document (exit 0 for every outcome): a caller reads
  `verified`, and takes a non-zero exit or an empty stdout from it as no decision and not
  verified.

**The shipped schemas stay strict.** They keep `additionalProperties: false`. They describe the
exact shape of the version they ship with, and verifyctl's own tests prove its output matches
them, so a field cannot be added without the schema, the interface and the registry changing
together. This is the deviation from a "tolerant reader" schema, and it is deliberate: a relaxed
schema could not catch drift in the tool's own output. Consequences:

- A caller that validates strictly **must validate with the schemas of the version it runs**:
  `verifyctl schema NAME` (or `schemas/` of the same tag), never a copy from another version.
  An additive field arrives with a minor version and with its schema, so a caller that
  fetches the schemas at run time (or at install) always validates against its own tool.
- A caller that pins schemas (copies them into its tests, as design guide section 13 allows)
  pins them to a version and re-pins on upgrade; validating a newer tool's output with older
  schemas fails on a new field by design.
- A caller that wants to survive upgrades without re-pinning validates only the fields it uses
  and ignores the rest, as above.

Deviations from the design guide section 13, recorded here: the guide does not say what is
additive; the rule that a new `reason` of `fail` is additive (a new `reason` of `not_declared`
or of a refusal is not, as callers act on each per value; `deadline`, added by `--deadline`, is
such a `fail` reason), and that callers must treat any unknown
value as not a pass, is this tool's; the guide asks for no installed copy of the schemas,
the `schema` command is this tool's.

## Locking

One run at a time per working tree: an exclusive `flock` on `locks/<tree key>.lock`, which the
kernel releases when the holder dies. A second `run` waits up to `--wait` or `lock_wait`, then
exits 20 with `reason: busy` and `error.details.holder` ([Errors](#errors)). Runs in different trees, including worktrees of one repo, do not
block each other. A step process does not inherit the lock. Every `run` that is declared and not a
dry run takes the lock, also one that selects no step, so it can wait or be `busy` and creates
`locks/<tree key>.lock`. `prune` and the end-of-run prune probe the lock with a shared,
non-blocking `flock`; for that instant a `run` with `--wait 0` can exit 20 `busy`.

The lock file is opened in the private `locks/` directory without following a symlink, never
blocking. A file that is not a regular file of this user with one link is `internal`, as is a
`locks/` that is unusable. Its mode is set to 0600. It is read as one entry (what a run writes
unless it [runs packages in parallel](#parallel-packages), which appends lines: that section
defines the form: an end line removes the entries of its session that come before it, so the
order of lines matters); whatever else is in it (a torn last line, a fragment, a line that is
not an entry or an end line) is discarded. A wait ends early, with exit 12 (`interrupted`) and no record, on SIGINT,
SIGTERM or SIGHUP. `--dry-run` and a repo that is not declared take no lock and create no state.

While a step runs, the lock file records the run id and the step: its session id (also its
process group id), the start time of its first process and the boot id. The entry is cleared once
the step's processes have been stopped, and only if it is still that step's. If a step ends with
processes that could not be stopped, its entry stays, no further step runs (the rest are
`not_run`), the step ends with the error `processes of the step could not be stopped` (a step
that would be `pass` becomes `error`; `fail`, `timeout` and `interrupted` stay as they are) and
the next run is refused `stale_step` while they last. If the
entry cannot be written, the step is stopped and the run is `internal`, leaving an `incomplete`
record. A run that gets the lock and finds an entry checks whether that group
is **verifiably still the same**: the same boot, and either a live process with that id and that
start time, or, with that process gone, a live process in that session that started no earlier.
On Linux, where the start time could not be read when the entry was written (`null`), any live
process in that session counts. An entry whose run id is not a run id is discarded.
If so, the run exits 20 with `reason: stale_step`, naming the earlier run and the session id,
also in `error.details.holder` ([Errors](#errors)).
A [hook](#hooks) is recorded and checked in the same way as a step, and a run that
[runs packages in parallel](#parallel-packages) records every running step (all are checked, and any
that is still there makes the run `stale_step`). A mix of `verifyctl` versions in one tree at one
time is not supported for the parallel form.
`verifyctl` never signals that group; the caller stops it or waits for it to end. A live process
with that id but another start time is a reused id, not the step. Otherwise the
entry is discarded. On Linux the check reads `/proc`; on macOS it matches the process group and
start time from `ps` (not yet implemented, #18: there an entry is always discarded).

## Config

`$XDG_CONFIG_HOME/verifyctl/config.yaml` (default `~/.config/verifyctl/config.yaml`), then
`config.d/*.yaml` in lexical order (maps are merged; lists and scalars are replaced; a
`declaration` is replaced whole). Unknown keys are `invalid_config`. No file is needed.
Schema: [`schemas/config.json`](../schemas/config.json).

```yaml
step_timeout:
  lite: 10m          # default per step
  full: 120m
kill_grace: 10s
lock_wait: 60s
log_max_bytes: 5242880
retention: 30d
git_bin: null
mask_env: [GH_TOKEN, GITHUB_TOKEN, GITLAB_TOKEN, ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN]
drop_env: []
max_attempts: 3              # decide: counted non-passes that block
hook_timeout: 60s            # each pre_run / post_run hook (#72)
max_parallel: 1              # parallel_packages declarations only; above 1 turns it on (#76)
repo_defaults:               # per key: an entry that sets none of a key gets the default (#69, #72)
  declaration_policy: base_only
  step_wrapper: [/usr/local/bin/confine, --no-network, --]
  require_clone: true        # an entry without a clone counts as absent
  hooks:
    post_run: [/usr/local/bin/tell-me]
repos:
  github.com/example/shop:
    enabled: true              # the committed .verifyctl.yaml may run
    clone: ~/src/shop          # binds this entry to that repository (#69)
    declaration_policy: base_only             # read it at the --base commit
    step_wrapper: [/usr/local/bin/confine, --no-network, --]   # prefix of every step
    hooks:
      pre_run: [/usr/local/bin/journal-start]
    log_max_bytes: 10485760    # per-repo overrides (#79)
    kill_grace: 30s
    extra_drop_env: [AWS_PROFILE]
    max_parallel: 4            # packages at once, for a parallel_packages declaration (#76)
  local/notes:
    clone: ~/src/notes         # required for local/ ids; on other ids it binds the entry (#69)
    declaration:
      version: 1
      lite:
        - run: [make, lint]
```

A `repos.<id>` entry may hold `enabled`, `declaration`, `clone` (required for `local/` ids, a binding on others), `step_timeout`,
`declaration_policy` (`working_tree` or `base_only`, [Declaration policy](#declaration-policy)),
`step_wrapper` ([Step wrapper](#step-wrapper)) and the per-repo overrides (below)
`log_max_bytes`, `kill_grace`, `extra_drop_env` and `max_parallel`. These exist only in user config; the
declaration file has no key for them, and an older `verifyctl` rejects them.

**Per-repo overrides (#79, #76).** Four values may be set per repository (`repos.<id>`), all user config only, and each is read with
the validation of the global key of the same name (a per-repo value has the same bounds, so it
cannot exceed a hard limit the global one has):

- `max_parallel` (an integer, 1 to 16) **replaces** the global value for that repository
  ([Parallel packages](#parallel-packages), #76).
- `log_max_bytes` (an integer, 1024 to 1000000000000) and `kill_grace` (a duration above zero)
  **replace** the global value for that repository. Nothing in a command line sets them. A
  repository with verbose output needs a larger log than the global limit, one with a slow
  teardown a longer `kill_grace`. The effective `kill_grace` is also the one in the `time_bound` of
  a dry run.
- `extra_drop_env` (a list of variable names, as for `drop_env`) **adds** names to `drop_env` for
  that repository: a way to withhold more, never to un-drop a global name, so there is no per-repo
  key that replaces `drop_env`. Steps (and, from #72, hooks) see the effective list. The digest follows it
  (the effective `drop_env`, [Declaration digest](#declaration-digest)); none of the others enters
  the digest.
- They are **not inherited** from `repo_defaults`, which holds only `declaration_policy`,
  `step_wrapper`, `require_clone` and `hooks`. They are not part of the declaration.
- **Reliability of `extra_drop_env`.** An entry without a `clone` that `require_clone` makes count as
  absent has no overrides (it is as if it did not exist). So `extra_drop_env` withholds a variable
  from a tree reliably only for an entry that is bound and where `require_clone` is on; without
  both, a tree that reaches the entry through another URL is not held to it
  ([Binding](#binding-an-entry-to-its-repository)). A variable that must be withheld from tainted
  code goes in the global `drop_env`.
- Not accepted, with the reasons in [design.md](design.md) (D54): `max_attempts`, `lock_wait`,
  `retention`, `mask_env`, `git_bin`, a default tier, a default `--deadline` and a per-repo
  `hook_timeout`; each is refused as an unknown key. `max_parallel` per repo is accepted (#76).

Config is read strictly, and every refusal is `invalid_config`:

- **Files:** each is a regular UTF-8 file of at most 1 MiB. `config.yaml` (or the `--config`
  file) may be a symlink; `config.d/` and its drop-ins may not. A drop-in is a `*.yaml` file whose
  name does not start with `.`; other names are skipped. At most 100 drop-ins.
- **YAML:** one document whose top level is a mapping (an empty one sets nothing), with string
  keys. No anchors, aliases or duplicate keys. At most 64 levels and 10,000 YAML events. Only
  plain decimals such as `90` and `1.5` are read as numbers (`0x10`, `1:30` and `1e3` are
  strings), and a value tagged `!!int` or `!!float` in another form is refused.
- **Values:** `null` is refused for every key but `git_bin`. `clone` is absolute or starts with
  `~/`. `git_bin` is null or absolute. `log_max_bytes` is an integer from 1024 to
  1000000000000. An entry of `mask_env`, `drop_env` or `repos.<id>.extra_drop_env` is not empty and has no `=` or NUL. The per-repo `log_max_bytes` and `kill_grace` follow the global rules. `max_attempts` is an
  integer from 1 to 20. `step_wrapper` is a list of 1 to 64 strings without NUL or surrogate, the
  first absolute. A `clone`, `git_bin`, `mask_env`, `drop_env` or `extra_drop_env` value that cannot be encoded as UTF-8 (it holds a
  lone surrogate) is refused.
- **`repo_defaults`:** only `declaration_policy`, `step_wrapper` (as for an entry),
  `require_clone` (a boolean) and `hooks` (a mapping of `pre_run` and `post_run`, as for an entry);
  other keys and `null` are refused.
- **Merge:** each file is validated on its own, also where a later one overrides it. That a
  `local/` id has a `clone` is checked after the merge.

Precedence: CLI flags, then the step's own `timeout`, then the per-repo entry, then global
config, then built-in defaults. For `declaration_policy`, `step_wrapper` and `hooks` the order is
the entry, then `repo_defaults`, then the built-in default (none), **key by key**: an entry that
sets only `step_wrapper` still gets the default `declaration_policy`, and one that sets only
`hooks.pre_run` still gets the default `post_run`.

### Durations

A number of seconds, or a string `[0-9]+(\.[0-9]+)?(ms|s|m)?` (no unit means seconds).
`retention` and `--older-than` also take `h` and `d`. A value must be above zero, except
`lock_wait` and `--wait`, where zero means do not wait. `h` elsewhere is rejected with a message
that says to use minutes. A value is at most 1000000000 seconds, in config, step timeouts,
`--wait` and `--older-than`.

## Environment

No config **value** is read from the environment, and none will be: a value that decides what
runs or what is trusted comes from a file the user wrote ([D24](design.md), D53). `XDG_CONFIG_HOME` and `XDG_STATE_HOME` are honored.

**`VERIFYCTL_CONFIG`** names the config file, as `--config` does, for a caller that cannot
pass the flag (a container, a hook with a minimal environment). It is the only variable of this kind.

- **Precedence:** `--config` over `VERIFYCTL_CONFIG` over the default location
  (`XDG_CONFIG_HOME`, then `HOME`).
- **Validation is that of `--config`, and stricter**, for every command (also `show-run` and
  `schema`, which then validate the path and read nothing, as with the flag): the value must be
  non-empty, **absolute** and name an existing file, not a directory, else a usage error that
  names the variable and not its value (an error reading the file, as an unreadable file or bad
  YAML, names its path, as for `--config`). A relative value is refused because it would be read
  against the current directory, which may be a tainted tree that supplies a config of its own.
  An empty variable is **not** treated as unset. An unset variable changes nothing. `--help`
  still exits 0 at once with a bad value, as the rule for `--help` says; `--version` does not
  (a bad value is a usage error, as with a bad `--config`). Drop-ins come from the `config.d/` of
  the file's directory, and every other rule of [Config](#config) applies.
- Whoever sets it chooses what is enabled, exactly as with `XDG_CONFIG_HOME` ([Opt-in](#opt-in)).
  It is never read from the repository, never set by `verifyctl` for a step, and, as an
  environment variable, a step inherits it: a step that runs `verifyctl` itself uses the same
  config unless `drop_env` names it.
`HOME` chooses the default [config](#config) location when `XDG_CONFIG_HOME` is unset or relative,
and the default [state](#records-and-logs) directory when `XDG_STATE_HOME` is (a relative one is
ignored), and expands a leading `~/`. When `HOME` is unset, the user's passwd
entry is used. Where `HOME` is needed, an empty or relative one, or none and no passwd entry, is
`invalid_config`.
The `VERIFYCTL_*` variables that [steps receive](#step-environment) are outputs, not settings
(`VERIFYCTL_CONFIG` is the one setting, and no step is given it by `verifyctl`).

## Calling from a hook

Tested examples for the steps below are in the [hooks cookbook](hooks.md).

A harness that runs a command when a session or a subagent is about to stop (a Stop-type hook)
is a caller like any other; `verifyctl` knows nothing of it and takes no input from it. What
such a caller can rely on, using only what is specified here:

1. Run [`decide`](#decide) with `--tier lite`, `--base <the commit the task started from>`,
   `--deadline <the hook's time limit minus the stop time, see Deadline>`, and read the document.
   Block only on `decision: block`. Treat every `allow` with `verified: false` as unverified and
   record it so, and a non-zero exit or empty stdout as no decision. Pin the
   `declaration_digest` you expect when the tree may be tainted.
2. Read what a check covered with [`show-run RUN_ID --json`](#show-run) (`changed_files`), and
   the commit and declaration it was about from `commit`, `base`, `merge_base` and
   `declaration_digest`. The fields a hook needs are covered by
   [Schema evolution](#schema-evolution): `commit`, `base`, `dirty`, `tier`, `result`, `reason`,
   `declaration.digest`, `run_id`, `changed_count`, `changed_files` of a result, and `decision`,
   `verified`, `code`, `attempt`, `cap` and `exhausted` of a decision. They are never removed,
   renamed or retyped in a 1.x release; a new optional field may appear.
3. A caller killed by its own timeout reads the stored result with `show-run`.
4. A hook that checks a [tainted](#tainted-trees-and-the-step-wrapper) tree uses a step wrapper.

**Validate the flags once.** A late usage error (a typo in `--output`, `--tree` or `--scope`) is
`allow`, `verified: false`, `code` `usage` on every call, and the check never runs. Try the
command once when the hook is installed, and treat repeated `allow` with `code` `usage` (or any
`verified: false` that never changes) as a broken hook, not as a pass.

**Linked worktrees.** What follows is read from the rules above, and each line is checked by
tests against real `git worktree add` worktrees under a root outside the repository
(`tests/test_worktrees.py`).

- A linked worktree under another root has the same repo id as its main checkout (identity is the
  common git dir), so one `enabled` entry or one `local/` entry with a `clone` of either covers
  both. It must be owned by the effective user, as its git dir and common dir, or the run is
  refused `untrusted_tree`. Its lock, its changed files, its records' `tree` and a `decide`
  counter are its own.
- Two worktrees of one repository can run at the same time: the lock is per tree and the runs do
  not block each other. They share the machine, so a hook should keep `--deadline` generous.
- A worktree removed after a run: the record keeps its `tree` path, and `last` (which looks at
  repo id, commit and declaration, not at a tree), `last --repo` and `show-run` still answer
  from it. A `prune` of an `incomplete` run whose tree is gone does not know whether the run is
  going (the tree's lock cannot be found); it only touches runs older than its age, and it keeps
  the newest clean pass of the repo id and tier whatever its age or tree, and the newest clean
  pass of each of the three newest declarations (`records.KEPT_DECLARATIONS`). A `decide` counter of
  a removed tree stays until `prune` removes it (when its last update is older than the age).
- A repository with no remote needs a `local/<name>` entry whose `clone` is the root of the main
  checkout or of any worktree of it; without one it has no repo id and nothing is declared
  (`not_enabled` or `no_declaration`), which `decide` maps to `allow` with `verified: false`.

## Hooks, audit and TUI

`verifyctl` has [hooks](#hooks) of its own since #72 (user-configured `pre_run` and `post_run`
commands). It has no `audit.jsonl` as it takes
no external action, no `--actor` or `--decision-id`, no scheduled command and no TUI (the
[`runs`](#runs) command is the non-interactive browse view);
[Calling from a hook](#calling-from-a-hook) is about being called from someone else's. See [`design.md`](design.md#deviations-from-the-design-guide).

## Platform notes

Linux is the tested platform; macOS and WSL have not been checked yet (#18). Python 3.12 or newer
and git 2.34 or newer are required. Windows without WSL is not supported.
