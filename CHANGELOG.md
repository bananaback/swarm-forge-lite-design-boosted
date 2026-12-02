# Changelog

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
