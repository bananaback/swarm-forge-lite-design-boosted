# Changelog

## 0.5.0 — 2026-12-16

### Added

- **Adaptive agent pool** (`tools/capacity.py`, `sf capacity`): measures live
  RAM/cgroup headroom, free disk, and CPU to derive `max_agents`,
  `max_worktrees`, `limiting_factor`, and a recommended test-worker budget;
  `concurrency.max_agents: "auto"` adapts the pool to the machine.
- **POSIX atomic DAG queue and deterministic supervisor** (`tools/task_queue.py`,
  `sf queue`; `tools/supervisor.py`, `sf run`): race-free task claims via
  `os.rename()` with critical-path priority, plus a supervisor loop over the goal
  DAG with timeouts and batch sizing.
- **OCC batched merge train** (`tools/integrate.py`, `sf integrate`): batches
  accepted workbench commits onto `swarm/<goal-id>`, gates once per batch, and
  binary-searches combination-only semantic regressions in `O(log K)` runs;
  conflicting cherry-picks are aborted, recorded, and skipped; `main` stays
  operator-gated for one final merge.
- **Tiered verification and weighted admission**: `sf gate verify-task
  [--tag <t>]` per task, `sf gate full` once per integrated batch,
  `admission.weighted` with `max_weight` and `memory_floor_mb`, flattened test
  workers in swarm mode (`SWARM_SWARM_MODE=1`), and a content-addressed per-file
  AST cache (`tools/arch/cache.py`) shared across worktrees.
- **Sidecar Vault Mode** (`tools/vault.py`, `sf vault init|status|audit|sync
  --mark`; `--sidecar` on `sf install apply`): `sidecar_root` keeps `design/`,
  `docs/specs/`, `.feature` files, `policy.json`, `baseline.json`, and the
  acceptance runner outside the target repository. Zero-leak guards in
  `sf init-docs`, `sf export-contract`, `sf integrate commit-wb`, `sf doctor`,
  and `sf preflight` fail on leaked harness or feature files in the app repo.
- **Guarded sidecar drift reconciliation**: `sf vault sync --diff` reports
  `code_drift`, `history_diverged`, `upstream_doc_changes`, and
  `new_baseline_forbidden`; drift is classified Adopt / Defect / Ambiguous before
  a non-rubber-stamp `sf vault sync --mark --verify --ack "<summary>"` records
  the verified watermark, and `sf preflight` fails closed on an initialized
  watermark behind or diverged from `HEAD`.
- **Zero-`AGENTS.md` self-contained cold start**: cold start anchors at
  `<PACK>/README.md` and `constitution.md` with mode-aware `PROJECT.md`
  resolution, and the canonical `planner-lead` role name and warm-up prompt are
  standardized across docs and role cards.
- **Config schema and CLI alignment**: `"auto"` `concurrency.max_agents`,
  `max_worktrees`, `agent_ram_mb`, `hard_max_agents`, weighted admission keys,
  the top-level `supervisor` block, and the `vault` command across briefs,
  protocol, and CLI help.

### Engineering Foundations

- **Gunther's Universal Scalability Law** with crosstalk (`beta`) bounds the
  adaptive pool: more agents stop helping once contention and coherence traffic
  dominate.
- **Data Processing Inequality and Locality of Reference** justify tiered gates
  and content-addressed AST caching: unchanged inputs yield no new information.
- **Parnas Modularity** freezes Wave 0 seams and disjoint scopes before workers
  start, so independent tasks stay independently evolvable.
- **MVCC and Optimistic Concurrency Control** isolate worker writes and validate
  batches without holding global locks.
- **Bors/Zuul batched merge trains and Zeller's Delta Debugging** certify whole
  batches once and bisect guilty combinations in `O(log K)`.
- **Coffman-Graham critical-path scheduling and POSIX `rename(2)` Maildir
  queues** give race-free, critical-path-first task claims.
- **Little's Law, `/proc/meminfo` backpressure, and flattened parallelism** keep
  admission within the memory floor and avoid core oversubscription.
- **Uncle Bob Clean Architecture plus AST caching** enforce the Dependency Rule,
  ADP, SDP, and SAP from one cached scan.
- **Out-of-Tree Sidecar Isolation and Git Watermark Drift Sync** keep design
  artifacts out of shared repositories while making external drift detectable.
