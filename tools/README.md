# Tools

Pure Python 3.11+ stdlib tooling exposed through the unified `sf` CLI
(`python3 tools/sf.py`). Every gate runs in the selected project's root (or the
active worktree) and returns the underlying exit code unchanged.

`$PACK` is the pack root (the directory holding `config/` and `constitution.md`).
`$PROJECT` is the resolved `project_root` of the selected project. Scratch and
workbench state live under `<PACK>/tmp/`, and ephemeral worktrees live beside the
pack at `<PACK PARENT>/.wt-<wb-id>`, keeping the project checkout clean.

## Unified CLI (`tools/sf.py`)

```sh
python3 tools/sf.py doctor [--project <p>] [--json]
python3 tools/sf.py gate <name>... [-- <extra args>]
python3 tools/sf.py spec check [--project <p>]
python3 tools/sf.py arch <command...>
python3 tools/sf.py preflight [--project <p>] [--worktrees N] [--allow-fuse] [--no-fetch] [--json]
python3 tools/sf.py init-docs [--project <p>] [--target <dir>] [--only AGENTS.md|PROJECT.md] [--force] [--dry-run] [--json]
python3 tools/sf.py wb <command...>
python3 tools/sf.py brief <role> [--project <p>] [--wb <wb-id>] [--json]
python3 tools/sf.py capacity [--project <p>] [--json]
python3 tools/sf.py queue <init|load|add|claim|complete|land|requeue|fail|status|clean> ...
python3 tools/sf.py integrate <init|commit-wb|train|status|clean> ...
python3 tools/sf.py run [--project <p>] [--json]
python3 tools/sf.py native <check|audit|parse|abi|soak|run|arch> ...
python3 tools/sf.py remote <list|probe|exec> ...
python3 tools/sf.py export-contract [--project <p>] [--target <dir>] [--dry-run] [--include-standalone-gate] [--owner <handle>] [--json]
python3 tools/sf.py clean [--project <p>] [--all] [--force] [--dry-run]
python3 tools/sf.py install <inspect|apply> ...
python3 tools/sf.py vault <init|status|audit> ...
python3 tools/sf.py selftest [--gates] [--coverage]
```

`sf brief` takes exactly one role from `planner-lead`, `builder`, `verifier`,
`coder`, `test-reviewer`, `refactorer`, `architect`, and renders role rules plus
the resolved project paths, the available gates, and the commands to run. It
resolves no task: the planner passes the task in its dispatch message.

## Config & Project Selection

Resolution order is fixed:

1. `SWARM_CONFIG` environment variable,
2. `config/pack.local.json` (the live local wiring — edit this, never tracked
   legacy `config/pack.json`),
3. legacy `config/pack.json` (read-only fallback).

Project-root `.swarmforge.json` layers beneath `config/pack.local.json` (local
wins). Values may use `<PACK>`, `<PROJECT>`, and `<ARTIFACTS>`.

Project selection order, first tier that answers:

1. the selector variable — `PACK_PROJECT` unless `selector_env` names another
   one;
2. git identity — the `cwd`'s repository (`git rev-parse --path-format=absolute
   --git-common-dir`) must match a main checkout or a linked worktree of it;
   the project's subtree prefix, derived from `gates_cwd`, `class_root`,
   `lint_paths`, `source_roots`, and `test_paths`, then disambiguates projects
   that share one checkout;
3. the legacy path-prefix rule, which needs no git — the fallback for a plain
   checkout and for a `cwd` outside the repository;
4. `default_project`, only when `cwd` is outside every configured checkout;
5. otherwise `ConfigError` naming the candidate projects and the selector to
   set — never a silent default.

The two auto-detect tiers both report the reason `cwd`, which `sf arch env`
prints as `selected by:`. From a checkout that two projects share, `sf` therefore
requires an explicit `PACK_PROJECT` instead of quietly taking the default, and a
missing git binary degrades to tier 3. Verify with:

```sh
PACK_PROJECT=<project> python3 $PACK/tools/sf.py arch env
```

Keys that the parallel-work design added, all validated by
`config/pack.schema.json`:

| Key | Level | Meaning |
|---|---|---|
| `admission` | top | `max_fast_gates` (default `6`), `max_heavy_gates` (default `2`), `slot_wait_seconds` (default `300`), `weighted` (default `false`), `max_weight`, `memory_floor_mb` (default `1500`) |
| `concurrency` | top | `max_agents` (integer or `"auto"`), `pytest_workers_per_agent`, `max_worktrees` (default `32`), `agent_ram_mb` (default `350`), `hard_max_agents` (default `64`) |
| `supervisor` | top | `worker_command` / `reconciler_command` (string or argv array), `batch_size`, `task_timeout_seconds`, `merge_gate` |
| `gate_timeouts` | top | per-subprocess budget: `fast` (default `120`), `heavy` (default `600`) |
| `policy_file` | project | declarative dependency/layer policy JSON; defaults to `<design_root>/policy.json` |
| `worktree_mode` | project | `true` gives each workbench an ephemeral worktree under `<PACK PARENT>/.wt-<wb-id>` |
| `shared_venv` | project | read-only virtualenv shared by every worktree (supports `<PACK>`/`<PROJECT>`) |
| `sidecar_root` | project | private sidecar vault root outside the target repo (default `<PACK>/local/vault/<project>`); counts as opted into sidecar vault mode when set |
| `layer_rules` | project | `core_paths` / `shell_paths` replacing any hardcoded layer guess |
| `protected_paths` | project | paths a worker never edits (`design/`, `docs/specs/`, `tests/features/`, `CODEOWNERS`, `AGENTS.md`, `Makefile`, `.pre-commit-config.yaml` by default); the planner hands out scopes that exclude them and the verifier reports any edit as a finding |
| `cpp_roots` | project | C/C++ source and include roots for the native architecture gate |

`toolchains` and `thresholds` (`crap`, `dry`, `min_lines`, `min_nodes`) also
live in `config/pack.schema.json`.

## Worktrees, Admission Slots & Briefs

Two mechanisms carry parallel work; the operator carries the integration.

**Ephemeral worktrees isolate writes.**

```sh
python3 $PACK/tools/sf.py wb create <wb-id> [--project <p>] [--worktree] [--base-ref <ref>] [--evict-inactive]
python3 $PACK/tools/sf.py wb env <wb-id> [--json | --shell]
python3 $PACK/tools/sf.py wb status|clean [<wb-id> | --all]
```

`--worktree` creates `<PACK PARENT>/.wt-<wb-id>` with a detached checkout of
`--base-ref` (default `HEAD`) and records `worktree_path` + `base_head` in the
workbench `meta.json`. `wb env` exports `SWARM_WORKTREE`, `SWARM_WORKDIR`
(worktree when active, else `project_root`), `VIRTUAL_ENV`,
`UV_PROJECT_ENVIRONMENT`, `UV_CACHE_DIR`, `RUFF_CACHE_DIR`, and `CCACHE_DIR`
(`<PACK>/tmp/.cache/ccache`), so twenty trees share one environment and one
build cache. Mutating git calls are serialized by an `fcntl` lock under
`tmp/.wtlock/`. `wb clean` runs `git worktree remove --force` plus
`git worktree prune` before deleting the workbench folder, and tolerates a
worktree that is already gone. A workbench is *active* while one of its gates
holds an admission slot: `wb clean` / `sf clean` skip it (and say so) unless
`--force` is passed, and `wb status` just lists what exists.

**One tree identity, built once.** `PACK_PROJECT`, `SWARM_WORKTREE`, and
`SWARM_WORKDIR` come from one builder (`tools/shared/runtimeenv.py`) that both
`wb env` and the gate runner call, so the two cannot export different answers.
With an active worktree both tree variables name it; without one `SWARM_WORKDIR`
is the resolved `project_root` and `SWARM_WORKTREE` is absent, which keeps "no
worktree" distinguishable from "a worktree at the checkout path". Gate
subprocesses receive both variables, and that exported `SWARM_WORKDIR` is what
lets a project harness resolve its own checkout to the same tree the gate
re-anchored into. `sf wb env` prints exactly the keys and values it always did.

**Workbench layout: four buckets and one latest link.**

```
<PACK>/tmp/wb/<wb-id>/
  gates/    tool-owned: receipts/<gate>.json, coverage/, metrics/, acceptance/
            (exported as SWARM_GATES_DIR; SWARM_ARTIFACTS_DIR still points here)
  reports/  agent deliverables only: research.md, builder.md, review-r<N>.md
  logs/     <role>-<step>.log
  scratch/  throwaway probes, wiped on close
  meta.json, env.sh   tool-owned metadata (the documented root exception)
<PACK>/tmp/latest/<project> -> ../wb/<wb-id>   relative symlink to the newest
```

The root stays `tmp/wb/<wb-id>/` because the native and remote contracts spell
that prefix; only the subdirectories are buckets. A legacy workbench is migrated
on load or create (`artifacts/` -> `gates/`, `build/` -> `scratch/build/`) so
existing gate receipts survive. A round that is already closed is never
overwritten: `review-r<N>.md` names its round, so a redo of the *same* round is
the one case that replaces a review. `wb status` (and `sf clean`) warn about
stray entries — anything in a workbench root outside the four buckets plus
`meta.json`/`env.sh`.

**Caches live in the pack, never in a checkout.** Every cache resolves under
`<PACK>/tmp/.cache/`: a per-workbench test cache (through
`PYTEST_ADDOPTS -o cache_dir=...`), a shared package cache, a per-workbench
linter cache, and a shared compiler cache. `sf doctor` names each location and
warns when a legacy `.pytest_cache`, `.ruff_cache`, `.coverage`, `.metrics`,
`tmp/uvcache`, or `tmp/ccache` is still sitting in the workspace root.

**Admission slots cap expensive work.** `tools/slots.py` holds `fcntl` locks at
`tmp/.slots/<tier>-<idx>.lock`. Gates take `fast` (lint, format check, unit,
crap, dry) or `heavy` (coverage, lcov, acceptance, full, property, native); the
limits come from `config["admission"]`. A gate that cannot get a slot waits
`slot_wait_seconds` and then exits `75` with the active holders named (`pid`,
workbench, gate, `started_at`). `slot_status` inspects the pool. When
`admission.weighted` is true, `acquire_weighted_slot` caps the summed gate
weight at `max_weight` and refuses new holders while available memory is below
`memory_floor_mb`; `weighted_status` reports pressure and holders.

**Integration is the operator's final merge.** The OCC merge train
(`sf integrate`) commits accepted workbench trees and batches them onto the
staging branch `swarm/<goal-id>`, never touching `main`, and the operator merges
that staging branch with ordinary git once the train is green. The review that
authorizes the merge is the verifier's report plus the gate receipts: each
accepted task reports the worktree path, the files reviewed, and every command
with its exit status.

## High-Concurrency v4 (`capacity`, `queue`, `integrate`, `run`)

```sh
python3 $PACK/tools/sf.py capacity [--project <p>] [--json]
python3 $PACK/tools/sf.py queue init <goal-id> [--project <p>] [--base-ref <ref>]
python3 $PACK/tools/sf.py queue load <goal-id> <tasks.json|-> [--json]
python3 $PACK/tools/sf.py queue add <goal-id> --task-id <id> --title <t> --depends-on <id> [--write-scope <path>] [--test-scope <path>]
python3 $PACK/tools/sf.py queue claim <goal-id> [--worker <w>] [--json]
python3 $PACK/tools/sf.py queue complete <goal-id> <task-id> [--commit-sha <sha>] [--wb-id <wb>]
python3 $PACK/tools/sf.py queue land <goal-id> <task-id> [--landed-sha <sha>]
python3 $PACK/tools/sf.py queue requeue|fail <goal-id> <task-id> [--reason <text>]
python3 $PACK/tools/sf.py queue status <goal-id> [--json]
python3 $PACK/tools/sf.py integrate init <goal-id> [--project <p>] [--base-ref <ref>]
python3 $PACK/tools/sf.py integrate commit-wb <wb-id> [--message <m>] [--require-receipt <gate>] [--clean-wb]
python3 $PACK/tools/sf.py integrate train <goal-id> [--batch-size N] [--gate <g>] [--dry-run]
python3 $PACK/tools/sf.py integrate status|clean <goal-id>
python3 $PACK/tools/sf.py run [--project <p>] [--json]
```

**Adaptive pool (`capacity`).** `sf capacity` is read-only and pure stdlib. It
measures live available memory (cgroup-aware, falling back to
`/proc/meminfo` and `sysconf`), free disk for worktrees, and CPU count, then
reports the tightest ceiling with `limiting_factor`. It honors
`concurrency.max_agents` (integer or `"auto"`), `max_worktrees`,
`agent_ram_mb`, `hard_max_agents`, and `admission.memory_floor_mb`, and derives
`recommended_pytest_workers` for the pool. `--json` emits the full structured
result; text mode prints one `key: value` line per field.

**Split control plane and data plane (`queue`, `run`).**
`tools/task_queue.py` backs `sf queue` with a POSIX atomic work-stealing DAG
under `<PACK>/tmp/queue/<goal-id>/`. A worker claims a ready task by atomically
renaming `ready/<task-id>.json` to `active/<task-id>.json`; a lost race simply
tries the next ready task, and every state update is written to a sibling temp
file and installed with `os.replace`. Claims take the deepest critical-path task
first. Tasks move `pending -> ready -> active -> merge_queue -> landed` (or
`failed` / `requeue`), with optional `--commit-sha`, `--wb-id`, and attempts.
`tools/supervisor.py` backs `sf run`: a deterministic supervisor loop over a
goal DAG that dispatches the configured `supervisor.worker_command` /
`reconciler_command`, enforces `task_timeout_seconds`, and honors
`max_agents` / `batch_size`.

**OCC batched merge train (`integrate`).** `sf integrate init` creates the
staging branch `swarm/<goal-id>` and its isolated integration worktree
`<PACK PARENT>/.wt-int-<goal-id>`. `commit-wb` commits a workbench's changes
(optionally requiring a matching gate receipt via `--require-receipt`) and
`train` cherry-picks a batch onto the staging branch, running the configured
gate once per batch. When a batch fails only in combination (a semantic write
skew), binary-search bisect delta debugging isolates the first culprit in
`O(log K)` gate runs, records it as rejected, and re-applies the maximal green
subset. Cherry-pick conflicts are aborted, recorded, and skipped without
stopping the rest of the batch. `main` is never modified; the operator merges
`swarm/<goal-id>` once at the end.

**Tiered verification and swarm mode.** `sf gate verify-task` is the per-task
pre-commit tier: `lint` -> `format_check` -> smart-selected `unit` ->
`crap --changed` -> `dry --changed`, and with `--tag <tag>` it appends the
configured `acceptance` gate while exporting `SWARM_ACCEPTANCE_TAG=<tag>`. The
expensive `sf gate full` runs once per integrated batch on `swarm/<goal-id>`,
or standalone when verifying the final branch. With `SWARM_SWARM_MODE=1` and no
explicit `SWARM_WORKERS`, per-agent test workers flatten to one per gate so
parallelism is spent at the agent level. `tools/arch/cache.py` keeps a
content-addressed per-file AST cache under `<PACK>/tmp/.cache/arch/`
(`SWARM_ARCH_CACHE_DIR` overrides the location), so repeated `arch check` scans
across worktrees skip unchanged files while sharing one cache safely.

Workbenches (`tmp/wb/`) and worktrees (`<PACK PARENT>/.wt-<wb-id>`) are
ephemeral hot working state. When `SWARM_WB=<wb-id>` (or `SWARM_ARTIFACTS_DIR`)
is set, `sf gate` isolates coverage `.coverage` / `lcov.info`, metrics, and JSON
receipts (`gates/receipts/<gate>.json`) inside the workbench's tool-owned
`<PACK>/tmp/wb/<wb-id>/gates/` bucket (`SWARM_ARTIFACTS_DIR` still points
there), while the test, package, linter, and compiler caches all resolve under
`<PACK>/tmp/.cache/`.
`sf brief` reports `wb_status` (`ready` vs `NOT CREATED`), `available_gates`,
the four bucket paths, and optional `native_mode`. After sign-off, run
`sf wb clean <wb-id>` (or `sf clean --all`) so subsequent tasks start clean.

## Preflight (`preflight`)

```sh
python3 $PACK/tools/sf.py preflight [--project <p>] [--worktrees N] \
  [--allow-fuse] [--no-fetch] [--arch-timeout S] [--fetch-timeout S] [--json]
```

Sub-second pre-dispatch checks, one row each:

- **upstream** — drift against the remote; loud when `design/`, `docs/specs/`,
  or `tests/features/` moved upstream. `--no-fetch` compares local refs only.
- **base** — Dependency Rule violations and Tarjan cycles on the base tree.
- **storage** — FUSE/SSHFS on the project root when `worktree_mode` is on, free
  disk for `--worktrees N`, and the configured `shared_venv` exists.

Exit codes: `0` pass or warnings only, `1` a check failed, `2` usage error.
`--allow-fuse` downgrades the FUSE complaint to a loud warning.

## Quality Gates (`gate`)

```sh
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate fast
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate full
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate lint format_check
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate unit
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate acceptance
python3 $PACK/tools/sf.py gate unit -- -k test_example
python3 $PACK/tools/sf.py gate --list
```

Three composite gates exist so no agent has to guess the order:

- **`fast`** — lint → format check → smart-selected unit → `crap --changed` →
  `dry --changed`, under three seconds. The unit step maps git-changed paths to
  the tests that plausibly cover them and falls back to the full unit gate when
  nothing matches. A project that marker-filters its unit command
  (`-m "not real_timer and not soak"`) keeps those slow tests out of this loop;
  the marker flag sits before the trailing test path, so smart narrowing still
  works.
- **`full`** — lint → format check → coverage (one test run) → LCOV →
  `crap --strict-changed` → `dry` → acceptance (→ `property` when configured).
  When the coverage run is not narrowed — and its marker filter matches the
  unit gate's, or it has none — it also writes the `unit` receipt, so a
  downstream reviewer sees `unit` satisfied from that same single pass. A
  narrower coverage filter never certifies a broader unit run. The
  release gate also appends the configured timing tier when a git-changed path
  matches one of the project's `timing_trigger_paths` (exact file or directory
  prefix), or when `--with-timing` is passed.
- **`timing`** — `unit_timing` → `acceptance_timing`, the wall-clock tier.
  Only the leaves a project defines *and still enables* run; with no runnable
  leaf (unconfigured, or disabled by a project capability) the gate exits `1`
  with the failure header instead of running nothing. A trigger match with no
  runnable timing leaf makes `full` fail before any step starts. Triggers are
  written **relative to the project root** — the same base as `unit_paths` and
  `source_roots`, so a `gates_cwd` project writes the working-directory prefix
  too — and are matched against the **uncommitted** changes `git status`
  reports in the gate working tree. When `timing` is requested in the same
  invocation, `full` leaves the tier to that explicit gate so it runs once;
  `--dry-run` prints the appended (or deferred) steps; the `full` receipt
  records `timing_required` and `timing_ran`, and a standalone run writes
  `timing.json` whose `timing_ran` is true.

Gate contracts:

- `lint` / `format_check`: configured project linter and formatter checks.
- `unit` / `acceptance`: project unit and generated acceptance runners.
- `unit_timing` / `acceptance_timing`: the wall-clock subset (`real_timer` /
  `soak` markers, slow acceptance seams) — optional leaves of the `timing`
  composite, never part of the in-loop `fast` gate.
- `coverage` + `lcov`: coverage with `--branch`, exported as LCOV (`DA` +
  `BRDA`) into the active artifacts directory. Both steps carry a fail-closed
  guard. A `coverage` step that exits `0` fails when the run printed `No data
  was collected`, or when its data file holds no executed line — no non-zero
  `line_bits` byte and no positive `arc.fromno` (a branch run keeps no
  `line_bits` rows). An `lcov` step that exits `0` fails when the `lcov.info` it
  has just written records `DA:` hit counts that are all zero; that check reads
  the report only at the step that writes it, so a report left behind by an
  earlier run can never judge a healthy one. Either failure exits `2` with the
  three-line header and `exit_code: 2` on the step receipt, and the guards run
  inside `full` as well. An absent or unreadable artefact is "signal
  unavailable", never a failure on its own.
- `crap`: pure-Python AST analyzer (`tools/metrics/crap.py`) scoring **function
  bodies only** (excluding the `def` header, docstrings, and stubs) against
  `DA`+`BRDA` branch coverage. Passes at `<= 10.0` with zero headroom; exits `1`
  when `--use-existing-coverage` finds no LCOV file on disk (run `coverage lcov`
  first) and `2` when an unbaselined function exceeds the threshold. Supports
  `--baseline` ratcheting.
- `dry`: pure-Python AST similarity analyzer (`tools/metrics/dry.py`) that
  preserves Python operators (`is`, `is not`, `in`, `not in`, `//`, `@`, `**=`),
  strips docstrings, and gates at `--threshold 0.82 --min-lines 4 --min-nodes
  20`. Exits `2` when a non-baselined pair meets the threshold.
- Pass absolute paths when calling `--source-root` directly: a relative root
  matches nothing and exits `0`.

Safety rails on every gate:

- **Worktree cwd.** When `SWARM_WB` names a workbench whose `meta.json` records
  a `worktree_path`, the gate runs inside that worktree (plus `gates_cwd`),
  never in the main checkout.
- **Admission.** Every subprocess takes a pool slot; `--dry-run` prints the plan
  and acquires nothing.
- **Parallel safety.** A worker-count flag (`-n <budget>`) is injected only
  when the project asks for workers *and* the gate command itself names the
  interpreter that will run the suite, and that interpreter can import the
  `xdist` plugin. The probe is a subprocess (never this module's own
  `sys.path`), cached per interpreter path; a missing interpreter or one
  without the plugin degrades to serial instead of failing the gate, and a
  user-supplied `-n` (or `--numprocesses`) is never duplicated. **A wrapper
  command stays serial**: `uv run`, `poetry run`, or a virtualenv entry point
  names no interpreter, so probing the project toolchain would answer for an
  environment the suite never runs in — a plugin-less wrapper then dies on
  `unrecognized arguments` instead of degrading. A project that wants workers
  through a wrapper must name the interpreter in the gate command or add the
  plugin to the wrapper's environment. `SWARM_WORKERS=0` is an explicit serial
  request. The resolved budget is exported to every gate subprocess as
  `SWARM_WORKERS` — never silently replacing one a workbench already set — so a
  runner that starts its own test process (acceptance) forwards `-n` from the
  same number. A parallel native `coverage run` adds `--parallel-mode` and an
  automatic `coverage combine` before LCOV, so a large suite never corrupts the
  data file.
- **Coverage under workers.** A bare `coverage run … -n N` measures only the
  controller process: the workers are separate interpreters that never start
  coverage, so the suite can pass while the combined data reports 0% and the
  LCOV gate sees nothing but zero-hit lines. The route that works is the test
  runner's own `--cov` plugin: every worker starts coverage, the plugin writes
  the one data file itself, and the gate adds neither `--parallel-mode` nor a
  combine step for such a command. The gate pins the data file to
  `<ARTIFACTS>/.coverage` (unless the project sets `gate_env.COVERAGE_FILE`
  itself) so the LCOV gate cannot silently read a stale file from the working
  directory. The native parallel route stays supported for projects whose
  coverage tooling really does measure subprocesses.
- **Timeouts.** `gate_timeouts.fast` / `gate_timeouts.heavy` bound every
  subprocess.
- **Content-addressed receipts.** Each receipt records `tree_hash`, `narrowed`,
  `timed_out`, and `workdir` next to the exit code and timestamps, so a receipt
  from before a later edit is detectable and a narrowed run cannot pretend to
  certify the full suite. A `full` receipt also records `timing_required` and
  `timing_ran`; a standalone `timing` run writes `timing.json`. The verifier and
  the operator are the ones who check them.
- **Four exit codes are the runner's own:** `124` subprocess timeout (receipt
  carries `timed_out: true`), `75` admission-slot timeout (no receipt, nothing
  ran), `1` usage/config error, and `2` for a `coverage` or `lcov` step that
  exited `0` without recording an executed line (the guards above; the receipt
  records `exit_code: 2`). `crap` and `dry` also exit `2` on a threshold breach,
  but that is their own code passed through unchanged — the `CAUSE`/`NEXT`
  header says which one fired.
- **Three-line failure header.** A non-zero exit prints `ERROR`, `CAUSE`, `NEXT`
  to stderr instead of leaving the agent to scroll a log.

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
tests under `artifacts_root` — inside a workbench that is the tool-owned
`<PACK>/tmp/wb/<wb-id>/gates/` bucket, which `$SWARM_ARTIFACTS_DIR` still
names — and purge stale IR before regenerating.

## Search and Navigation

Locate code before reading it. If the workspace has a project code index, query
it first; otherwise use `glob` or path-scoped search on a named file or subtree.
Never open with a broad recursive sweep; widen only on a miss.

## Design Surface (`arch`)

```sh
PACK_PROJECT=<project> python3 $PACK/tools/sf.py arch env
python3 $PACK/tools/sf.py arch check [--strict] [--include-type-only] [--json] [--metrics]
python3 $PACK/tools/sf.py arch classes ls|show|deps|validate|render
python3 $PACK/tools/sf.py arch classes add|remove|annotate|diff
python3 $PACK/tools/sf.py arch runtime ls|show|validate|render
python3 $PACK/tools/sf.py arch docs validate
python3 $PACK/tools/sf.py arch render [classes|runtime|all]
python3 $PACK/tools/sf.py arch metrics [--group-by segment|package|subsystem|layer] [--json]
```

- `arch check` is the terminal gate: it parses the ASTs **once** and runs every
  deterministic Uncle Bob rule over that scan — the Dependency Rule across all
  edge kinds (`dependency`, `composition`, `aggregation`, `extends`,
  `implements`), Tarjan SCC cycles (ADP) over modules, packages, and classes,
  SDP and Main Sequence metrics, `forbid_foreign_in` / `strict_unranked` policy,
  plus runtime and docs validation. `check_cycles`, `sdp_check`, and
  `forbid_foreign_in` are on by default; `TYPE_CHECKING` forward references are
  exempt by default, and `--include-type-only` counts them as real dependencies
  (`--ignore-type-only` is accepted as the alias for the default). Exit `0`
  clean, `1` violations (or warnings under `--strict`), `2` no source roots.
- Policy comes from `<design_root>/policy.json` or the configured `policy_file`;
  when `SWARM_WORKDIR` names an active worktree, the source roots and class root
  are re-anchored inside it.
- `classes` scans ASTs live (including `__init__.py` re-exports, `async def`,
  qualified calls, generic type args, and `TYPE_CHECKING` separation).
  `classes validate` is the class-level slice of the same rules.
- `runtime validate` ensures every subsystem under `class_root` has a box in
  `<PROJECT>/<design_root>/runtime.json` and every edge resolves.
- `docs validate` checks structural `NN-*.md` specs (six sections present, every
  class described, no test/acceptance IDs, every named module exists).
- `metrics` computes Robert C. Martin package metrics (`Ca`, `Ce`, `I`, `Na`,
  `Nc`, `A`, `D`). An isolated module has `I = None` and is skipped by SDP
  instead of scoring a phantom `0.0`.

## Optional Native C/C++/GPU & Remote Target (`native`, `remote`)

```sh
python3 $PACK/tools/sf.py native check [--remote <name>]
python3 $PACK/tools/sf.py native audit <paths...> [--embedded] [--strict]
python3 $PACK/tools/sf.py native arch [--strict] [--json] [path ...]
python3 $PACK/tools/sf.py native abi <lib.so> [--remote <name>] [--require-symbol <sym>]
python3 $PACK/tools/sf.py native run <ptxas|sanitizer|gst-leaks|nsys|ncu|tegrastats> [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py native soak [--duration 120] [--remote <name>] -- <cmd...>
python3 $PACK/tools/sf.py remote list|probe|exec ...
```

`native arch` is the C/C++ parity gate: it parses `#include "..."` edges across
the configured `cpp_roots` (or explicit `--cpp-root` paths), reports Dependency
Rule violations and Tarjan SCC cycles, and scores CRAP per function at the same
`<= 10.0` threshold the Python side uses.

Only active when a task touches C/C++/GPU files (`native_mode` in `sf brief`; see
[protocol/native-plugin.md](../protocol/native-plugin.md)). Pure Python tasks
skip all native gates. Remotes marked `protected: true` block `sf remote exec`
unless `--allow-protected` is passed.

## Repo-Native Quality Contract (`export-contract`)

```sh
python3 $PACK/tools/sf.py export-contract [--project <p>] [--target <dir>] [--dry-run] [--include-standalone-gate] [--owner <handle>] [--json]
```

Writes the neutral contract into a project checkout: `AGENTS.md` (the
engineering standard every harness reads, plus a one-screen pointer file for
harnesses whose entry document has a fixed name), a `Makefile` with
`check-fast` / `check`, `.pre-commit-config.yaml`, `.githooks/pre-push`
(including the ratchet guard), `CODEOWNERS`, and — with
`--include-standalone-gate` — a dependency-free `scripts/quality_gate.py`.

Every generated file is branding-free and host-neutral, generated content never
contains an absolute host path, and no CI configuration is ever emitted:
enforcement is local, through hooks, pre-commit, `make check`, and `CODEOWNERS`
review. `--dry-run` lists the planned paths and writes nothing.

## Project Docs (`init-docs`)

```sh
python3 $PACK/tools/sf.py init-docs [--project <p>] [--target <dir>] \
  [--only AGENTS.md|PROJECT.md] [--force] [--dry-run] [--json]
```

Writes `AGENTS.md` (cold-start read order, gate commands, protected paths,
search rules) and `PROJECT.md` (environment and architecture record) into the
project repository, tracked by git. Both names are ones the wider world already
agrees on: agent harnesses read `AGENTS.md`, humans read `PROJECT.md`. Templates
live in `templates/project/`, placeholders render from the pack config, and an
existing file is never overwritten without `--force`.

## Install & Cleanup (`install`, `clean`)

- **Install:** `sf install inspect --root <path>` probes Python virtualenvs
  and native toolchains and writes `tmp/install-brief.md`; `sf install apply
  --answers <json> [--scaffold] [--dry-run]` writes untracked
  `config/pack.local.json` and `PROJECT.md` cleanly without clobbering existing
  files (see [INSTALL.md](../INSTALL.md)).
- **Cleanup:** `sf clean [--project <p>] [--all] [--force] [--dry-run]`.
  `--project <p>` removes the whole `tmp/<p>/` directory plus every workbench
  whose `meta.json` names that project (worktree released first, `tmp/latest/<p>`
  repointed or dropped). `--all` removes every workbench, `tmp/wb/`, `tmp/wt/`
  checkouts, `tmp/.slots`, and `tmp/latest`. A workbench whose gate holds an
  admission slot is skipped unless `--force`. Anything under `tmp/<project>/`
  outside the tool-owned allowlist is reported as a warning, never a failure.

## Sidecar Vault Mode (Zero-Leak / Team Repos)

Two first-class modes coexist cleanly in `config/pack.local.json`:

1. **In-repo mode** (default for personal repos): `design/`,
   `docs/specs/`, and feature files live inside the project checkout.
2. **Sidecar vault mode** (zero-leak underground mode for shared/team repos):
   `sidecar_root` (default `<PACK>/local/vault/<project>`, or any private
   folder) holds all `design/`, `docs/specs/`, `.feature` files, `policy.json`,
   `baseline.json`, and sidecar `acceptance/run_acceptance.py` outside the
   target repo.

Only clean production code and ordinary unit tests land in the target repo —
zero `AGENTS.md`, `PROJECT.md`, `.swarmforge.json`, `design/`, `docs/specs/`, or
`.feature` files leak into git.

```sh
python3 $PACK/tools/sf.py install apply --root <project> --name <p> --sidecar
python3 $PACK/tools/sf.py vault init <p> [--git]
python3 $PACK/tools/sf.py vault status
python3 $PACK/tools/sf.py vault audit
```

Guards: `sf init-docs` and `sf export-contract` refuse to write into a sidecar
repo without `--force`; `sf doctor`, `sf preflight`, and
`sf integrate commit-wb` mechanically fail on any leaked SwarmForge/feature file
in the app repo.

## Not Here

- **Per-role branches, background daemons, or per-host adapters.**
- **Mutation testing** (language and Gherkin) and external parser binaries.
- **CI configuration.** The exported contract runs on the developer's machine.
- **Note sections inside structural specs** (`Intent`/`Out Of Scope` belong in
  `.feature` files and in the task the planner hands to the worker).
