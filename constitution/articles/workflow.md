# Workflow — Keeping the Workshop Fast & Collision-Free!!

Isolated worktrees and capped expensive work, with git integration left to the
operator. When everyone keeps their bench spotless, the whole swarm flies at 10x
speed!

## Isolated Worktrees
- Every role works on the project directory resolved from
  `config/pack.local.json` -> `project_root` (legacy `config/pack.json` fallback
  is strictly read-only). In `worktree_mode` projects, a task's real working
  tree is its own ephemeral git worktree at `<PACK PARENT>/.wt-<wb-id>`, created
  from a base ref with `sf wb create <wb-id> --worktree [--base-ref <ref>]`.
- **`SWARM_WORKDIR` names the tree I edit.** Every gate, spec check, and design
  command reads that variable, so my work never leaks into another worker's
  tree or into the main checkout.
- **One environment, many trees.** Worktrees are thin: the workbench exports
  `VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`, `UV_CACHE_DIR`, and `CCACHE_DIR`, so
  a wave of ten to twenty workers shares one virtualenv and one build cache
  instead of duplicating them. Git metadata operations are serialized by an
  `fcntl` lock under `tmp/.wtlock/`, so concurrent creates and removals cannot
  corrupt the repository.
- **Expensive work is capped, not scheduled by hand.** Every gate subprocess
  takes a slot from the `fcntl` admission pool: `fast` (default cap `6`) for
  lint, format check, unit, CRAP, and DRY; `heavy` (default cap `2`) for
  coverage, LCOV, acceptance, property, and native builds. Twenty workers may be
  live while six cheap gates and two expensive ones actually run.
- **Integration belongs to the operator.** The pack never merges. A worktree is
  a detached checkout, so an accepted task is still a tree on disk until the
  operator commits it and integrates it with ordinary git — a branch, a patch, a
  cherry-pick, or a fast-forward. Roles never commit, merge, or push.
- **Design is locked before the wave.** Protected paths (`design/`,
  `docs/specs/`, `tests/features/`, `CODEOWNERS`, `AGENTS.md`, `Makefile`,
  `.pre-commit-config.yaml`) are authored in Wave 0 and never by a worker; the
  planner hands out `write_scope`s that exclude them.
- **Why the single-checkout rule went away.** It kept every worker in one tree
  and paid for it in token cost and wall clock: one gate run at a time,
  half-finished edits shared between workers, and collisions prevented in
  advance by hand-written scopes. Isolating the writes per worker and capping
  the expensive work with a real lock pool removes the collision; the merge is
  the operator's ordinary git step.
- **Smooth sequential relay:** Inside a single task, roles pass the baton in
  order (`builder` -> `verifier`, or the standalone `coder` -> `test-reviewer`
  -> `refactorer` -> `architect` cards)—the exact files and the exact worktree
  one role polishes are the exact files the next role reads.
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
- Handoffs are pure—no commits, no copies, no manual branch juggling. The next
  role reads the scoped files in the same worktree. The operator is the only one
  who turns an accepted tree into history.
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
- `$SWARM_WB` workbenches (`<PACK>/tmp/wb/<wb-id>/`), worktrees
  (`<PACK PARENT>/.wt-<wb-id>/`), coverage data, gate receipts, and scratch
  reports are **ephemeral hot working state**, never permanent history.
- Once the operator signs off, we sweep the bench clean with
  `python3 tools/sf.py clean --all` (use `sf wb clean <wb-id>` for individual
  workbenches and worktrees)—never piling up stale state or deleting random
  ad-hoc paths.
- Keep scratch out of the system temp directory and completely out of tracked
  project directories.

## Honest Failure Handling
- When the spec and tests genuinely disagree, when a gate fails outside my
  ownership, or when a real operator decision is needed, I stop cleanly and
  surface the exact proof.
- A `75` means I never got an admission slot and nothing ran; a `124` means the
  subprocess hit `gate_timeouts` and the receipt says `timed_out: true`. Both
  are fixed at the cause—never by raising the ceiling or bypassing the pool.
- **Never paper over a failure** to fake a green gate—real truth is way cooler
  than fake green!
