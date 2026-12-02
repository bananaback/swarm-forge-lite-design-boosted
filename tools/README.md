# Tools

Pure Python 3.11+ stdlib tooling exposed through the unified `sf` CLI
(`python3 tools/sf.py`). Every gate runs in the selected project's root (or
active `$SWARM_WB` sandbox) and returns the underlying exit code unchanged.

`$PACK` is the pack root (the directory holding `config/` and `constitution.md`).
`$PROJECT` is the resolved `project_root` of the selected project. Scratch and
workbench state live under `<PACK>/tmp/`, keeping the project checkout clean.

## Unified CLI (`tools/sf.py`)

```sh
python3 tools/sf.py doctor [--project <p>] [--json]
python3 tools/sf.py gate <name>... [-- <extra args>]
python3 tools/sf.py spec check [--project <p>]
python3 tools/sf.py arch <command...>
python3 tools/sf.py uml <command...>
python3 tools/sf.py board <command...>
python3 tools/sf.py wb <command...>
python3 tools/sf.py brief <role> --board <goal-id> --task <task-id>
python3 tools/sf.py clean [--project <p>] [--boards] [--all] [--dry-run]
python3 tools/sf.py update <check|trial|apply|rollback>
python3 tools/sf.py selftest [--gates] [--coverage]
```

## Config & Project Selection

Resolution order is fixed:

1. `SWARM_CONFIG` environment variable,
2. `config/pack.local.json` (the live local wiring — edit this, never tracked
   legacy `config/pack.json`),
3. legacy `config/pack.json` (read-only fallback).

Project-root `.swarmforge.json` layers beneath `config/pack.local.json` (local
wins). Values may use `<PACK>`, `<PROJECT>`, and `<ARTIFACTS>`.

Project selection order: `PACK_PROJECT` env var → `cwd` auto-detection →
`default_project`. Always verify with:

```sh
PACK_PROJECT=<project> python3 $PACK/tools/sf.py arch env
```

`toolchains` and `thresholds` (`crap`, `dry`, `min_lines`, `min_nodes`) plus
`concurrency` (`max_agents`, `pytest_workers_per_agent`) live in
`config/pack.schema.json`.

## Workbenches (`wb`), Swarm Board (`board`), & Briefs (`brief`)

Git worktrees are **intentionally absent**. Concurrent tasks in a wave share
one checkout with strictly disjoint `write_scope` locks and isolated
workbenches under `<PACK>/tmp/wb/<task-id>/`:

```sh
python3 $PACK/tools/sf.py board init <goal-id> [--mode frontier-consultant]
python3 $PACK/tools/sf.py board add-task <goal-id> <task-id> --title <t> ...
python3 $PACK/tools/sf.py board validate <goal-id>
python3 $PACK/tools/sf.py board next <goal-id>
python3 $PACK/tools/sf.py board claim|complete|verify|block|approve|status ...
python3 $PACK/tools/sf.py board clean [<goal-id> | --all] [--force] [--dry-run]
python3 $PACK/tools/sf.py wb create <wb-id> [--project <p>] [--toolchain <t>]
python3 $PACK/tools/sf.py wb env <wb-id> [--json | --shell]
python3 $PACK/tools/sf.py wb status|clean [<wb-id> | --all]
python3 $PACK/tools/sf.py brief <role> --board <goal-id> --task <task-id>
```

Boards (`local/boards/`) and workbenches (`tmp/wb/`) are ephemeral hot working
state. When `SWARM_WB=<task-id>` (or `SWARM_ARTIFACTS_DIR`) is set, `sf gate`
isolates artifacts, coverage `.coverage` / `lcov.info`, test caches, and JSON
receipts (`artifacts/receipts/<gate>.json`) inside
`<PACK>/tmp/wb/<task-id>/artifacts/` automatically. On task sign-off, run
`sf board clean <goal-id>` and `sf clean --all` so subsequent tasks start clean.

## Quality Gates (`gate`)

```sh
PACK_PROJECT=<project> SWARM_WB=<task-id> python3 $PACK/tools/sf.py gate lint format_check
PACK_PROJECT=<project> SWARM_WB=<task-id> python3 $PACK/tools/sf.py gate unit
PACK_PROJECT=<project> SWARM_WB=<task-id> python3 $PACK/tools/sf.py gate acceptance
PACK_PROJECT=<project> SWARM_WB=<task-id> python3 $PACK/tools/sf.py gate coverage lcov crap dry
python3 $PACK/tools/sf.py gate unit -- -k test_example
python3 $PACK/tools/sf.py gate --list
```

Gate contracts:
- `lint` / `format_check`: configured project linter and formatter checks.
- `unit` / `acceptance`: project unit and generated acceptance runners. A
  `test-reviewer` verdict requires two agreeing runs of each.
- `coverage` + `lcov`: runs coverage with `--branch` and exports LCOV (`DA` +
  `BRDA`) into the active artifacts directory.
- `crap`: pure-Python AST analyzer (`tools/metrics/crap.py`, invoked via `sf
  gate crap` or `python3 -m metrics.crap`). Scores **function bodies only**
  (excluding `def` header, docstrings, and stubs) using `DA`+`BRDA` branch
  coverage. Passes at `<= 10.0` (zero headroom); exits `2` when an unbaselined
  function exceeds the threshold. Supports `--baseline` ratcheting.
- `dry`: pure-Python AST similarity analyzer (`tools/metrics/dry.py`, invoked
  via `sf gate dry` or `python3 -m metrics.dry`). Preserves Python operators
  (`is`, `is not`, `in`, `not in`, `//`, `@`, `**=`), strips docstrings, and
  gates at `--threshold 0.82 --min-lines 4 --min-nodes 20`. Exits `2` when a
  non-baselined pair meets or exceeds the threshold.
- Pass absolute paths when calling `--source-root` directly: a relative root
  matches nothing and exits `0`.

## Specs & Acceptance Pipeline (`spec check`)

```sh
PACK_PROJECT=<project> python3 $PACK/tools/sf.py spec check
```

Runs `arch docs validate` plus the pure-Python stdlib APS pipeline (`tools/aps/`:
Gherkin parser → JSON IR → IR DRY checker). Zero external parser binaries are
required. IR DRY findings are advisory: report counts, never rewrite features
solely to silence them.

Project acceptance runners resolve config via `PACK_PROJECT` (refusing to fall
back silently when multiple projects exist), write IR/dry reports/generated
tests under `artifacts_root` (or `$SWARM_ARTIFACTS_DIR` when `$SWARM_WB` is
active), and purge stale IR before regenerating.

## Search and Navigation

Locate code before reading it. If the workspace has a project code index, query
it first; otherwise use `glob` or path-scoped search on a named file or subtree.
Never open with a broad recursive sweep; widen only on a miss.

## Design Surface (`arch`)

```sh
PACK_PROJECT=<project> python3 $PACK/tools/sf.py arch env
python3 $PACK/tools/sf.py arch classes ls|show|deps|validate|render
python3 $PACK/tools/sf.py arch classes add|remove|annotate|diff
python3 $PACK/tools/sf.py arch runtime ls|show|validate|render
python3 $PACK/tools/sf.py arch docs validate
python3 $PACK/tools/sf.py arch render [classes|runtime|all]
python3 $PACK/tools/sf.py arch metrics [--group-by segment|package|subsystem|layer] [--json]
python3 $PACK/tools/sf.py arch audit [--strict] [--json]
```

- `classes` scans ASTs live (including `__init__.py` re-exports, `async def`,
  qualified calls, generic type args, and `TYPE_CHECKING` separation).
- `classes validate` enforces the Dependency Rule (`core` never depends on
  `shell`) across **all edge kinds** (`dependency`, `composition`,
  `aggregation`, `extends`, `implements`).
- `runtime validate` ensures every subsystem under `class_root` has a box in
  `<PROJECT>/<design_root>/runtime.json` and every edge resolves.
- `docs validate` checks structural `NN-*.md` specs (six sections present, every
  class described, no test/acceptance IDs, every named module exists).
- `metrics` and `audit` compute Uncle Bob package metrics (`Ca`, `Ce`, `I`,
  `Na`, `Nc`, `A`, `D`), Tarjan SCC cycle detection (**ADP** across modules,
  packages, and classes), **SDP** (`I`) checks, `strict_unranked`, and
  `forbid_foreign_in`.

## Module-Grade UML Viewer (`uml`)

```sh
python3 $PACK/tools/sf.py uml init          # derive initial policy.json from source
python3 $PACK/tools/sf.py uml scan          # source + policy -> model.json
python3 $PACK/tools/sf.py uml validate [--strict] [--policy-cycles] [--strict-unranked] [--proposal NAME]
python3 $PACK/tools/sf.py uml metrics [--group-by segment|package|layer] [--json]
python3 $PACK/tools/sf.py uml render        # self-contained viewer.html (Sugiyama + Main Sequence)
python3 $PACK/tools/sf.py uml ls [--at PATH] [--violations] [--proposal NAME]
python3 $PACK/tools/sf.py uml show ID
python3 $PACK/tools/sf.py uml policy show|order|level|foreign|omit|edge-kind|propose ...
```

- **Agents never read `model.json` or `viewer.html` directly.** Use `uml ls`,
  `uml show`, `uml metrics`, and `uml policy`.
- `uml validate` enforces the Dependency Rule across all edge kinds (source
  rank strictly smaller than target rank violates). `--strict` enables
  `strict_unranked`, Tarjan SCC cycle detection, and SDP checks.
- Proposals test what-if groupings without touching source:
  ```sh
  python3 $PACK/tools/sf.py uml policy propose flow "ingest,parse" "core,rules" "emit,sink"
  python3 $PACK/tools/sf.py uml validate --proposal flow
  ```

## Not Here

- **No git worktrees**, background daemons, or per-host adapters.
- **Mutation testing** (language and Gherkin) and external parser binaries.
- **Note sections inside structural specs** (`Intent`/`Out Of Scope` belong on
  the Swarm Board and in `.feature` files).
