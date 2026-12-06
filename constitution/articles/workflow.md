# Workflow Rules

## Single Checkout & Workbenches

- Every role works in the one project directory resolved from
  `config/pack.local.json` → `project_root` (legacy `config/pack.json` fallback
  is read-only).
- **Default mode (`isolation_mode: "shared"`):** No git worktrees, no per-role
  branches, and no code copies. Parallel waves run on the single shared checkout.
- **Opt-in worktree mode (`isolation_mode: "worktree"` in `config/pack.local.json`):**
  Managed strictly by `sf board claim --wb` / `sf wb create` under
  `<PACK>/tmp/wb/<wb-id>/repo/` on branch `swarm/<wb-id>` (never run manual
  ad-hoc worktree commands; managed worktrees land verified changes via
  `sf wb land <wb-id>` without committing, and clean via `sf wb clean`).
- **Cross-board & multi-harness scope locks:** `sf board claim` locks
  `write_scope` across all active boards for the same project and syncs live
  claims into the project's `TASKBOARD.md`. Never claim or edit an overlapping
  `write_scope` held by another active task.
- Parallel waves run on the single shared checkout using strictly disjoint
  `write_scope` locks on the Swarm Board (`local/boards/<goal-id>/`) plus
  isolated per-task `$SWARM_WB` folder sandboxes (`<PACK>/tmp/wb/<wb-id>/`,
  `<goal-id>-<task-id>` on a board, created via `sf board claim --wb` or
  `python3 tools/sf.py wb create <wb-id>`).
- Within one task, roles run sequentially (`coder` → `test-reviewer` →
  `refactorer` → `architect`); the files one role edits are the files the next
  role reads.
- Work only on files in your task's `write_scope` / `test_scope`. Another task
  or owner's change is not yours to fix, revert, or reformat.
- If the project directory is missing, stop and report. If a file you are about
  to write holds unexpected edits outside this task's scope, stop and report
  that file. Unrelated changes elsewhere do not block you, and a read-only task
  never blocks on them.

## Commits

- **The operator owns commits.** A role never runs `git commit` or `git push`
  unless the operator's current request explicitly asks for one.
- Handoff is not a commit and not a copy. The next role reads the scoped files
  directly on the shared checkout; there is nothing to merge.
- When the operator does ask for a commit, follow the Angular commit convention:

  ```text
  <type>(<scope>): <subject>

  <why this change was needed>
  ```

  | type | use for |
  |---|---|
  | `feat` | new behavior |
  | `fix` | corrected behavior |
  | `refactor` | structure changed, behavior unchanged |
  | `perf` | a measured speed or resource win |
  | `docs` | specs, design views, comments |
  | `test` | tests or the acceptance pipeline |
  | `build`, `ci` | dependencies, tooling, pipeline |
  | `chore` | housekeeping with no behavior change |
  | `revert` | undoing an earlier commit |

  - **Subject**: imperative, lower case, no trailing period, 72 characters or fewer.
  - **Scope**: the subsystem or area, lower case — `auth`, `docs`, `tools`,
    `parser`.
  - **Body**: why, not what. Wrap at 72. Omit it when the subject says enough.
  - **Breaking change**: add `BREAKING CHANGE: <what breaks>` as the last
    paragraph.
  - **No role attribution.** The commit is the operator's. The message names the
    change, not the agent that produced it, and keeps no byline.

- One commit per task. Do not mix unrelated changes into it.
- To undo a role's work before it is committed, revert only the files that role
  reported. Never discard another role's changes.

## Scratch Files & Ephemeral Hot State

- Swarm Boards (`<PACK>/local/boards/<goal-id>/`), `$SWARM_WB` workbenches
  (`<PACK>/tmp/wb/<wb-id>/`), coverage data, receipts, and scratch reports are
  ephemeral hot state — **not** permanent history.
- Clean finished boards, workbenches, and scratch on operator sign-off with
  `python3 tools/sf.py board clean <goal-id>` and
  `python3 tools/sf.py clean --all` (`sf clean --all` refuses to delete
  unfinished boards unless `--force` is passed; use `sf wb clean <wb-id>` for
  single workbenches) instead of accumulating stale state or deleting ad-hoc
  paths.
- Do not use the system temporary directory, and do not leave scratch files in
  the project's tracked directories.

## Failure

- Stop and report when the spec and the tests disagree, when a gate fails for a
  reason outside your ownership, or when the task needs a decision only the
  operator can make.
- Never silence a failure to make a gate pass.
