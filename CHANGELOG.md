# Changelog

## 0.5.0 — 2026-12-16

### Added
- Adaptive agent pool sizing (`tools/capacity.py`, `sf capacity`): measures live RAM/cgroup, free disk, and CPU to recommend `max_agents`, `max_worktrees`, and test workers; `concurrency.max_agents: "auto"` adapts the pool to the machine.
- POSIX atomic work-stealing DAG queue (`tools/task_queue.py`, `sf queue`) and deterministic supervisor loop (`tools/supervisor.py`, `sf run`) as the split control plane over stateless data-plane workers in MVCC worktrees branched from `swarm/<goal-id>`.
- OCC batched merge train (`tools/integrate.py`, `sf integrate`) with binary-search bisect delta debugging on semantic write-skew regressions onto the staging branch `swarm/<goal-id>`; `main` stays strictly operator-gated for one final merge.
- Tiered verification (`sf gate verify-task [--tag <t>]` per task, `sf gate full` once per integrated batch), weighted memory-aware admission (`admission.weighted`, `max_weight`, `memory_floor_mb`), flattened test workers in swarm mode (`SWARM_SWARM_MODE=1`), and a content-addressed per-file AST cache (`tools/arch/cache.py`).
- Schema support for `"auto"` `concurrency.max_agents`, `max_worktrees`, `agent_ram_mb`, `hard_max_agents`, weighted admission keys, and the top-level `supervisor` block, with updated `config/pack.example.json`, `sf` CLI help/tmp entries, role briefs, and v4 protocol/README guidance.
- Sidecar Vault Mode (`tools/vault.py`, `sf vault init|status|audit`) for zero-leak team repos: `sidecar_root` auto-resolution keeps `design/`, `docs/specs/`, `.feature` files, `policy.json`, `baseline.json`, and sidecar acceptance outside the target repo; `sf install apply --sidecar` opts a project into the mode; zero-leak guards in `sf init-docs`, `sf export-contract`, `sf integrate commit-wb`, `sf doctor`, and `sf preflight` mechanically fail on leaked SwarmForge/feature files in the app repo.

## 0.4.0 — 2026-12-02

### Added
- `tools/remote.py` (`sf remote list|probe|exec`): pure stdlib SSH + container runner with `ControlMaster` reuse, read-only tool probing, `$SWARM_WB` receipts, and `protected: true` safety guard.
- `tools/native/` (`sf native check|audit|parse|abi|soak|run`): optional pure stdlib C++/CUDA/GStreamer verification toolkit — offline anti-pattern auditor, parsed output analyzers (`ptxas`, `sanitizer` ASan/LSan/UBSan/TSan/`compute-sanitizer`, `gst-leaks`, `abi`, `nsys`, `ncu`, `tegrastats`), and RSS/FD/swap/FPS/stall soak runner.
- `protocol/native-plugin.md` and automatic `native_mode` brief activation in `tools/brief.py` when task scopes include `.c/.cpp/.cu/.hpp` sources (zero noise on pure-Python tasks).
- `protocol/research.md`: optional Research-First strategy playbook (epistemic-gap classification, local version/error grounding, pearl-growing keyword bootstrapping, breadth-vs-depth control with reframe & stopping rules, and source triangulation/conflict precedence), wired into free-form `--research "<focus>"` task metadata in `tools/board.py` and zero-noise `research`/`research_brief` propagation in `tools/brief.py`.
- Autonomous one-file `@INSTALL.md` onboarding & `sf install` (`tools/install.py`, `tools/sf.py`): probes Python virtualenvs, missing dev packages, and native C/C++/CUDA toolchains, merges optional `toolchains`/`remotes` into untracked `config/pack.local.json`, renders `PROJECT.md` placeholders cleanly without clobbering existing files, and modernizes `PROJECT.md.example`.
- Selective bi-directional upstream sync (`tools/update.py`): fixes `trial()` relative `project_root` resolution via resolved `.trial-config.json`, adds read-only `sf update diff` (`--risk`/`--path`), backup-safe selective `sf update pick` (writes backups under `local/backups/<timestamp>/` and refuses dirty conflicts unless `--force`), and push-back audit `sf update upstream`.
- Schema support in `config/pack.schema.json` for optional `remotes`, `projects.*.remote`, and native `toolchains.*` keys (`clang_tidy`, `clang_format`, `cppcheck`, `nvcc`, `cuda_arch`), plus non-network remote info rows in `tools/doctor.py`.

### Fixed
- `tools/design/arch.py`: apply `overlay.json` layer overrides across `class_root`-relative module keys during `sf arch audit`.
- `tools/native/parsers.py`: handle GCC TSan/ASan `FATAL:` diagnostics, GStreamer 1.24 `GST_TRACER:7` schema-registration lines, and CUDA 13.2 tall `ncu --csv` layouts.
- Workflow docs alignment across `README.md`, `constitution/articles/workflow.md`, `protocol/*.md`, and `tools/README.md` (`<wb-id>` / `<goal-id>-<task-id>` consistency, `sf board receipt` / `verify`, `format_check`, CRAP LCOV prerequisite, and `install`/`update`/`clean` CLI coverage).

## 0.3.1 — 2026-12-02

### Fixed & Improved
- `tools/metrics/crap.py`: refuse to score when `--use-existing-coverage` finds no LCOV report on disk (exits `1` with actionable error instead of scoring phantom `0%` CRAP breaches).
- `tools/board.py`: add `sf board update-task <goal-id> <task-id>` to update task titles, dependencies (`--depends-on` / `--clear-depends`), scopes, scenarios, gates, toolchain, status, and notes atomically under the board lock.
- `tools/workbench.py`: add `wb create --evict-inactive` to automatically evict the oldest inactive workbench when hitting `max_agents` while protecting `in_progress` board workbenches, and set `PYTHONDONTWRITEBYTECODE=1`.
- `tools/brief.py`: check and display `wb_status` (`ready` vs `NOT CREATED`) and `available_gates`, and include configured `property` / `acceptance` gates in `test-reviewer` and `architect` commands.
- `tools/sf.py`: guard `sf clean --all` / `--boards` against deleting unfinished boards under `local/boards/` unless `--force` is passed.
- `tools/gate.py`: isolate linter caches (`RUFF_CACHE_DIR`) inside active workbench artifacts and set `PYTHONDONTWRITEBYTECODE=1` to eliminate parallel filesystem cache contention.

## 0.3.0 — 2026-12-02

### Added
- `tools/sf.py`: unified `sf` CLI dispatching `doctor`, `gate`, `spec check`,
  `arch`, `uml`, `board`, `wb`, `brief`, `clean`, `update`, and `selftest`.
- `tools/aps/`: pure Python 3.11+ stdlib Gherkin parser and IR DRY checker
  (zero Babashka required), wired through `tools/shared/gherkin-parser` and
  `sf spec check`.
- `tools/metrics/`: pure Python 3.11+ stdlib AST `crap.py` (body-only,
  `DA`+`BRDA` branch coverage, `--baseline` ratchet), `dry.py` (Python operator
  preservation, docstring stripping, `--baseline` ratchet), and `baseline.py`
  (zero `tree_sitter_language_pack` required).
- `tools/arch/`: unified AST architecture scanner and Uncle Bob validator
  enforcing the Dependency Rule across all edge kinds, Tarjan SCC cycle
  detection (**ADP**), **SDP** (`Ca`, `Ce`, `I`), **SAP** (`Na`, `Nc`, `A`,
  `D`), `strict_unranked`, and `forbid_foreign_in`.
- `tools/umlview/`: upgraded zero-build interactive HTML viewer with
  layer-banded Sugiyama layout, Main Sequence (`A` vs `I`) plot, violation/cycle
  drawers, and cursor zoom.
- `tools/board.py`, `tools/workbench.py`, `tools/brief.py`: plain-folder Swarm
  Board (`local/boards/<goal-id>/`), worktree-free per-task `$SWARM_WB`
  workbenches (`tmp/wb/<task-id>/`), and compact role briefs.
- `protocol/planner-lead.md` and `protocol/consultant.md`: 5-role pipeline with
  optional manual Frontier Consultant handoff and preserved orchestrator
  warm-up trigger.
- Config layering (`.swarmforge.json` beneath `config/pack.local.json`),
  `toolchains`, `concurrency`, `thresholds`, `SWARM_WB` isolation, `--branch`
  coverage, and `gate.py` JSON receipts.

### Changed
- Consolidated 7 roles (`orchestrator`, `designer`, `specifier`, `coder`,
  `test-reviewer`, `refactorer`, `architect`) into 5 active roles
  (`planner-lead`, `coder`, `test-reviewer`, `refactorer`, `architect`) plus
  optional `consultant`.
- Eliminated the spec-vs-note chasm: structural `NN-*.md` specs stay strictly
  structural (6 sections); behavioral intent lives on the Swarm Board and in
  `*.feature`.
- Fixed `tools/update.py` merge-before-migrate ordering, added tag awareness,
  `BREAKING CHANGE` guard, and `rollback`.
- Updated `.github/workflows/harness.yml` to run `python3 tools/selftest.py
  --coverage` with zero third-party parser dependencies.
- Tightened `tests/contract/test_instruction_hygiene.py` to cover
  `tools/README.md` and `tools/design/README.md` and guard against host leaks,
  `rm -f`, git worktree advocacy, and primary `config/pack.json` edits.

### Removed
- Runtime requirements on Babashka (`bb`) and `tree_sitter_language_pack`, plus
  non-Python analyzer dead weight.

### Deprecated
- `protocol/orchestrator.md`, `protocol/designer.md`, and
  `protocol/specifier.md` replaced by redirect notices pointing to
  `protocol/planner-lead.md` for one release.

## 0.2.0 — 2026-11-01

### Added
- `tools/install.py inspect|apply` and `INSTALL.md`: an agent-driven install
  with a brief, one round of questions, and a human-only path.
- `tools/doctor.py`: one-line health checks, exit 1 on a blocking failure.
- `tools/gate.py` and a `gates` map: the protocol names gates, the project owns
  the commands, so a non-Python project changes config and nothing else.
- `tools/update.py check|trial|apply`: reviewed upgrades, a disposable trial
  worktree, and additive migrations.
- `tools/migrate.py`: copies authored design data from the pack into the
  project, never overwriting.
- `config/pack.schema.json`, `config/pack.example.json`, `examples/design/*`.
- `tests/` contract suite (155 tests) with a **90% coverage gate**, and a
  harness CI workflow.

### Changed
- Authored design data lives in `<project>/<design_root>/` as `runtime.json`,
  `overlay.json` and `policy.json`; the pack's `architecture/` is a read-only
  legacy fallback.
- Config resolution is `SWARM_CONFIG` → `config/pack.local.json` →
  `config/pack.json`, with the `<PACK>` token for paths.
- The protocol names gates, not tools; host-neutral wording throughout.

### Removed
- The `gherkin-mutator` task and its tests. The source and spec stay for
  provenance, but nothing in the harness runs or declares them.

### Deprecated
- `config/pack.json` and `architecture/<project>/` remain readable for one
  major release. Nothing is deleted.
