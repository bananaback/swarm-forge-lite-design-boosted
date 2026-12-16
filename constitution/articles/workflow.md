# Workflow
Isolate writes, cap expensive work, and leave git integration to the operator.

## Adaptive Capacity
- Run `sf capacity` before sizing a wave. It measures live RAM/cgroup headroom,
  free worktree disk, and CPU, then reports `max_agents`, `max_worktrees`,
  `limiting_factor`, and a recommended test-worker count. With
  `concurrency.max_agents: "auto"`, the pool adapts to the live machine instead
  of thrashing past its memory or disk ceiling.
- `sf preflight` checks upstream drift, base health, storage, and zero-leak state.

## MVCC Worktrees and Merge Train
- Each task works in its own ephemeral worktree at `<PACK PARENT>/.wt-<wb-id>`,
  created from `swarm/<goal-id>`:
  `sf wb create <wb-id> --worktree --base-ref swarm/<goal-id>`.
- `SWARM_WORKDIR` names the tree to edit. Every gate, spec check, and design
  command reads it so work never leaks into another worker's tree or the main
  checkout.
- Worktrees share one environment (`VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`,
  `UV_CACHE_DIR`, `CCACHE_DIR`). Mutating git calls are serialized by an `fcntl`
  lock under `tmp/.wtlock/`.
- Accepted workbench trees are committed by `sf integrate commit-wb` and batched
  by `sf integrate train` onto the staging branch `swarm/<goal-id>` in an
  isolated integration worktree. The train gates once per batch, isolates
  combination-only regressions by binary-search bisect in `O(log K)` runs, and
  records or skips conflicting cherry-picks without stopping the batch.
- `sf run` drives the deterministic supervisor loop over the goal DAG,
  dispatching configured workers and reconcilers with timeouts and batch sizes.
- **The operator performs the single final merge** from `swarm/<goal-id>` to
  `main` with ordinary git. Roles never merge into `main`, commit, or push
  unless the operator explicitly asks in the current request.

## POSIX Atomic DAG Queue
- `sf queue` stores the goal DAG under `<PACK>/tmp/queue/<goal-id>/`. Workers
  claim ready tasks by atomically renaming a task file from `ready/` to
  `active/`; a lost race tries the next ready task, and claims take the deepest
  critical-path task first.
- Tasks move through `pending -> ready -> active -> merge_queue -> landed`, with
  `failed` and `requeue` paths. Every state update is written to a sibling temp
  file and installed atomically. Workers never share a checkout and never
  coordinate through a mutable shared file.

## Admission Slots
- Every gate subprocess takes a slot from the `fcntl` pool: `fast` for lint,
  format check, unit, complexity, and duplication; `heavy` for coverage, LCOV,
  acceptance, property, full, timing, and native builds.
- When weighted admission is enabled, summed gate weight is capped and new
  holders are refused below `memory_floor_mb`.
- A gate that cannot get a slot exits `75`; a timeout exits `124`. Both are fixed
  at the cause, never by bypassing the pool or raising thresholds.

## Sidecar Vault Mode
- In Sidecar Vault Mode, `sidecar_root` (default
  `<PACK>/local/vault/<project>`) holds `design/`, `docs/specs/`, `.feature`
  files, `policy.json`, `baseline.json`, and the sidecar acceptance runner
  outside the target repository. Only production code and ordinary unit tests
  land in the target repo; zero harness, spec, or feature files leak into git.
- `sf vault audit` checks the target repo for leaks; `sf vault sync --mark`
  records a git watermark for drift tracking. `sf doctor`, `sf preflight`, and
  `sf integrate commit-wb` fail on leaked files.
- `sf init-docs` and `sf export-contract` refuse to write into a sidecar repo
  without `--force`. In-repo projects keep design knowledge in the repository
  and may export the neutral quality contract.

## Protected Paths and Scope
- Wave 0 locks protected paths (`design/`, `docs/specs/`, `tests/features/`,
  `CODEOWNERS`, `AGENTS.md`, `Makefile`, `.pre-commit-config.yaml`) before
  workers start; the planner assigns scopes that exclude them.
- Touch only files inside your assigned `write_scope` / `test_scope`. A missing
  project directory, or unexpected edits outside scope in a file you are about
  to change, is a stop-and-report condition.

## Commits (Operator Owns Git History)
- The operator owns every commit. Roles do not commit, merge, or push unless
  explicitly asked in the current request.
- When asked to commit, use a clean Angular message:
  `<type>(<scope>): <subject>`, with a body explaining why when needed.
- Types: `feat`, `fix`, `refactor`, `perf`, `docs`, `test`, `build`, `ci`,
  `chore`, `revert`. Subject: imperative, lowercase, no trailing period, 72
  characters or fewer. Add `BREAKING CHANGE: <what breaks>` as the last
  paragraph when applicable.
- One focused commit per task. Zero role attribution; no bylines.

## Ephemeral Hot State and Failure Handling
- Workbenches (`tmp/wb/<wb-id>/`), worktrees (`<PACK PARENT>/.wt-<wb-id>/`),
  coverage data, receipts, and scratch reports are ephemeral hot state. After
  sign-off, clean with `sf wb clean <wb-id>` or `sf clean --all`; keep scratch
  out of system temp and out of tracked project directories.
- On a spec/test disagreement, a gate failure outside ownership, or a required
  operator decision, stop and report exact proof. Never paper over a failure.
