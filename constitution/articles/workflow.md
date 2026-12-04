# Workflow — Keeping the Workshop Fast & Collision-Free!!

One checkout, zero merge nightmares, crystal-clear lanes. When everyone keeps
their bench spotless, the whole swarm flies at 10x speed!

## Single Checkout & Isolated Workbenches
- Every role works directly inside the single project directory resolved from
  `config/pack.local.json` -> `project_root` (legacy `config/pack.json`
  fallback is strictly read-only).
- **Zero git worktrees, zero per-role branches, zero code copies.** Git
  worktrees are intentionally absent—simplicity is speed!
- **Safe parallel waves:** Concurrent tasks share the one checkout cleanly via
  strictly disjoint `write_scope` locks on the Swarm Board
  (`local/boards/<goal-id>/`) plus isolated per-task `$SWARM_WB` folder
  sandboxes (`<PACK>/tmp/wb/<wb-id>/`, defaulting to `<goal-id>-<task-id>` on a
  board, created via `sf board claim --wb` or
  `python3 tools/sf.py wb create <wb-id>`).
- **Smooth sequential relay:** Inside a single task, roles pass the baton in
  order (`coder` -> `test-reviewer` -> `refactorer` -> `architect`)—the exact
  files one role polishes are the exact files the next role reads.
- **Respect your teammate's bench:** Touch only files inside my assigned
  `write_scope` / `test_scope`. Another task's or owner's changes aren't mine
  to fix, revert, or reformat.
- **Spot real-world surprises fast:** If the project directory is missing, or a
  file I'm about to edit already has unexpected edits outside this task's
  scope, I stop right there and report it cleanly! Unrelated edits elsewhere
  don't slow me down, and read-only tasks never block on them.

## Commits (Operator Owns Git History)
- **The operator owns every commit.** I never run `git commit` or `git push`
  unless the operator explicitly asks for it in the current request.
- Handoffs are pure—no commits, no copies, no branch merges. The next role
  simply reads the scoped files right on the shared checkout.
- When the operator *does* ask for a commit, I craft a razor-clean Angular
  commit message:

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

  - **Subject:** imperative, lowercase, no trailing period, 72 chars or fewer.
  - **Scope:** lowercase subsystem or area — `auth`, `docs`, `tools`, `parser`.
  - **Body:** explain *why*, not *what*, wrapped at 72 chars (skip if the subject already says it all).
  - **Breaking change:** add `BREAKING CHANGE: <what breaks>` as the last paragraph.
  - **Zero role attribution:** This commit belongs to the operator—name the change, never the agent, no bylines.

- One focused commit per task—never mix unrelated changes.
- Undoing a role's uncommitted work means reverting *only* the files that role
  reported, never touching another role's work.

## Ephemeral Hot State & Clean Teardown
- Swarm Boards (`<PACK>/local/boards/<goal-id>/`), `$SWARM_WB` workbenches
  (`<PACK>/tmp/wb/<wb-id>/`), coverage data, receipts, and scratch reports are
  **ephemeral hot working state**, never permanent history.
- Once the operator signs off, we sweep the bench clean with
  `python3 tools/sf.py board clean <goal-id>` and
  `python3 tools/sf.py clean --all` (`sf clean --all` protects unfinished
  boards unless `--force` is passed; use `sf wb clean <wb-id>` for individual
  workbenches)—never piling up stale state or deleting random ad-hoc paths.
- Keep scratch out of the system temp directory and completely out of tracked
  project directories.

## Honest Failure Handling
- When the spec and tests genuinely disagree, when a gate fails outside my
  ownership, or when a real operator decision is needed, I stop cleanly and
  surface the exact proof.
- **Never paper over a failure** to fake a green gate—real truth is way cooler
  than fake green!
