# Tools

Pure Python 3.11+ stdlib tooling exposed through the unified `sf` CLI
(`python3 tools/sf.py`). Every command runs against the selected project
checkout (or active workbench worktree) and passes the underlying exit code
through unchanged. `$PACK` is the pack root (`config/`, `constitution.md`);
`$PROJECT` is the resolved `project_root`. Scratch and workbench state live
under `<PACK>/tmp/`; ephemeral worktrees live beside the pack under
`<PACK PARENT>/.wt-<wb-id>`.
Cold start anchors at `<PACK>/README.md` and `constitution.md` with zero
reliance on a target repository's `AGENTS.md`.

## Config resolution and layering

Resolution order: `SWARM_CONFIG` > `config/pack.local.json` (machine-local wiring;
edit this one) > legacy read-only fallback `config/pack.json` (never edit the
tracked legacy file). A project-root `.swarmforge.json` layers beneath
`config/pack.local.json` (including top-level `thresholds`, `toolchains`, and
`concurrency`); local values win. Values may use `<PACK>`, `<PROJECT>`, and
`<ARTIFACTS>`. `SWARM_WB` or `SWARM_ARTIFACTS_DIR` redirects `artifacts_root`
into `<PACK>/tmp/wb/<wb-id>/gates`.

Project selection order, first tier that answers: (1) the selector environment
variable, `PACK_PROJECT` unless `selector_env` names another; (2) git identity —
the `cwd` repository common dir matches a configured checkout or linked
worktree, with the project subtree prefix (`gates_cwd`, `class_root`,
`lint_paths`, `source_roots`, `test_paths`) disambiguating shared checkouts;
(3) the path-prefix rule for plain checkouts or outside git; (4)
`default_project`, only outside every configured checkout; (5) otherwise
`ConfigError` naming the candidates and selector — never a silent default.
Verify with `PACK_PROJECT=<project> python3 $PACK/tools/sf.py arch env`.

**Sidecar defaults.** Setting `sidecar_root` opts a project into Sidecar Vault
Mode; unset paths default inside the vault (`docs_root` -> `<vault>/docs`,
`design_root` -> `<vault>/design`, `policy_file` -> `<vault>/design/policy.json`,
`features` -> `<vault>/features`, `baseline_file` -> `<vault>/baseline.json`).
`sf install apply --sidecar` defaults the vault to `<PACK>/local/vault/<project>`
and wires the sidecar acceptance runner. `sidecar_forbidden_paths` defaults to
`design/`, `docs/specs/`, `tests/features/`, `AGENTS.md`, `PROJECT.md`,
`.swarmforge.json`, `.swarmforge/`; any `*.feature` file is also a leak.

## Unified CLI (`tools/sf.py`)

```sh
python3 tools/sf.py <command> [args...]
```
A top-level `--project <p>` or `--project=<p>` sets `PACK_PROJECT`; arguments
after `--` are forwarded literally. Unknown top-level options/commands exit `2`.

## Prerequisites, Expected Inputs & Common Errors

Every tool validates its prerequisites before doing work. When a command is
called out of order or with bad arguments it prints a three-line `ERROR` /
`EXPECTED` / `NEXT` diagnostic on stderr; `EXPECTED` names what the tool
requires and `NEXT` is the exact command to run. Never hand-edit tool state to
get past a prerequisite failure.

| Tool | Prerequisite before running | Expected inputs / state | Common error and exact fix (`NEXT`) |
|---|---|---|---|
| `sf doctor` | Config loads (`config/pack.local.json` or `SWARM_CONFIG`); a project is selected by `--project <p>`, `PACK_PROJECT`, or `default_project`. | `--project <p>`, `--json`; prints `ok` / `warn` / `fail` rows and exits `1` on any failure; warnings never fail. | Missing/invalid config or unknown project -> run `sf install apply --root <repo> --name <p>` or pass a configured `--project`; read the `ERROR / EXPECTED / NEXT` lines. |
| `sf preflight` | `sf doctor` exits `0`; the project has a git checkout; in Sidecar Vault Mode the watermark is initialized and matches `HEAD`. | `--project <p>`, `--worktrees N`, `--allow-fuse`, `--no-fetch`, `--json`; checks drift, base health, storage, and sidecar zero-leak state; fails closed on sidecar drift. | Sidecar watermark behind or diverged -> `sf vault sync --diff`, reconcile every hunk, then `sf vault sync --mark --verify --ack "<summary>"`; FUSE/SSHFS mount -> use local disk or `--allow-fuse`. |
| `sf install inspect` | No project config required; `--root` must point at the target path or its future location. The probe is shallow O(1) over known paths. | `--root <path> [--name <p>] [--sidecar [<path>]] [--json]`; writes `tmp/install-brief.md`; reports `recommended_mode` (`in-repo` / `hybrid` / `sidecar`). | Missing/unreadable `--root` or bad option -> pass a valid root and re-run; apply wiring with `sf install apply` into `config/pack.local.json`, never by hand. |
| `sf capacity` | Config loads and a project is selected; run after `doctor` and `preflight`. | `--project <p> [--json] [--agent-ram-mb N] [--memory-floor-mb N] [--hard-cap N]`; read-only; reports `max_agents`, `active_agents`, `available_slots`, `limiting_factor`, `max_worktrees`, test-worker, and gate-weight budgets. | Unknown project or bad numeric option -> fix `--project` or the option value; size the wave from `max_agents` and `limiting_factor`, never raise caps blindly. |
| `sf wb` | Selected project config; `create` needs a unique `<wb-id>` and a local filesystem when `--worktree` is used; `--base-ref swarm/<goal-id>` requires `sf integrate init <goal-id>` first. | `create <wb-id> ... [--worktree] [--base-ref <ref>] [--isolated-venv] [--json]`; `env <wb-id> [--json|--shell]`; `status [--json]`; `clean [<wb-id>|--all|--project <p>] [--force]`. | Workbench not found or missing `--worktree` -> `sf brief <role> --wb <wb-id>` prints `NOT CREATED` and the exact `wb create` command; FUSE/SSHFS worktree -> use local disk; `clean` without selector -> pass `<wb-id>`, `--project`, or `--all`. |
| `sf brief` | Config loads and `<role>` is one of `planner-lead`, `builder`, `verifier`, `coder`, `test-reviewer`, `refactorer`, `architect`; pass `--wb <wb-id>` or set `SWARM_WB` for an active workbench. | `<role> [--project <p>] [--wb <wb-id>] [--json]`; prints paths, four buckets, `available_gates`, and `wb_status` (`ready` or `NOT CREATED`). | Unknown role exits `2`; missing config/unknown project exits `1`; `wb_status: NOT CREATED` -> run the `wb create <wb-id> ...` command printed in the brief before dispatch. |
| `sf queue` | `sf queue init <goal-id> --project <p>` must run before `load`, `claim`, `complete`, `land`, `requeue`, `fail`, `status`, or `clean`; the dependency graph must be acyclic. | `init <goal-id> [--project <p>] [--base-ref <ref>] [--branch <b>]`; `load <goal-id> <file|->` accepts a JSON list or `{"tasks": [...]}`; plus `add`, `claim`, `complete`, `land`, `requeue`, `fail`, `status`, `clean`. | Out-of-order call -> `ERROR / EXPECTED / NEXT`; run `sf queue init <goal-id> --project <p>` first, then `sf queue load <goal-id> <tasks.json>`; duplicate task id or dependency cycle -> fix the DAG before reloading. |
| `sf integrate` | `sf integrate init <goal-id> --project <p>` must run before `commit-wb` or `train`; `commit-wb` needs a workbench created with `--worktree` and, with `--require-receipt <gate>`, a passing receipt whose `tree_hash` matches the current worktree. | `init <goal-id> --project <p>`; `commit-wb <wb-id> [--message <m>] [--require-receipt <gate>] [--clean-wb]`; `train <goal-id> --project <p> [--batch-size N] [--gate <g>] [--dry-run]`; `status`; `clean`. | Out-of-order call -> run `sf integrate init <goal-id> --project <p>` first; stale or missing receipt -> re-run the gate in `SWARM_WORKDIR` then retry; protected or sidecar-leaked path -> remove it before retry; workbench lacks a worktree -> recreate with `sf wb create <wb-id> --worktree --base-ref swarm/<goal-id>`. |
| `sf gate` | Config loads and a project is selected; run inside the task workbench with `PACK_PROJECT=<p> SWARM_WB=<wb-id>` (or `SWARM_WORKDIR`) set to the intended `.wt-<wb-id>` tree. | `gate <name>... [--project <p>] [--list] [--dry-run] [--receipt] [--receipt-file <path>] [--with-timing] [--tag <tag>]`; composites `fast`, `verify-task`, `full`, `timing`; plain leaves from the project `gates` map. | Missing/unknown gate or bad `--` passthrough -> pass only one plain gate before `--`; `ERROR / EXPECTED / NEXT` names the failing step; exit `75` wait and re-run; exit `124` timed out; stale receipt `tree_hash` -> re-run the gate; never bypass admission slots or weaken thresholds. |
| `sf arch` | Config loads and a project is selected; design models and policy exist (`design/policy.json` or configured `policy_file`); run after Wave 0 lock and during the verifier audit inside the task tree. | `arch env`; `arch check [--strict] [--include-type-only] [--json] [--metrics]`; `arch classes ls|show|deps|validate|render|diff`; `arch runtime ...`; `arch docs validate`; `arch metrics ...`; honors `SWARM_WORKDIR`. | Missing design/policy or unknown project -> fix config/design files; a `check` violation names the module and policy rule (Dependency Rule, SCC cycle, SDP/SAP, foreign type, docs); fix the code or design, never mute the policy. |
| `sf spec` | Config loads and a project is selected; Wave 0 specs under `docs_root/specs/` and features under `features` (or sidecar equivalents) exist. | `spec check [--project <p>]`; runs `arch docs validate` plus feature parsing and advisory IR DRY reporting. | Missing specs/feature or invalid feature syntax -> fix the named file; IR DRY output is advisory, report counts honestly and never contort features to silence it. |
| `sf vault` | Sidecar mode configured (`sidecar_root` set) for `status`, `audit`, and `sync`; `sf vault init <project>` (or `sf install apply --sidecar`) scaffolds the vault first; `sync` expects a git project checkout with a resolvable `--base-ref`. | `init <project> [--path <dir>] [--git] [--dry-run] [--json]`; `status`; `audit`; `sync [--base-ref <ref>] [--fetch] [--diff] [--mark] [--verify] [--ack <summary>] [--strict] [--json]`. | Project not in sidecar mode -> configure `sidecar_root` or use the in-repo flow; uninitialized watermark -> `sf vault sync --diff`, reconcile, then `sf vault sync --mark --verify --ack "<summary>"`; active leak -> remove it from the target repo before marking; `--mark` without `--ack` or `--force` to silence drift -> inspect `--diff` and reconcile, never blind-mark. |

### `sf queue load` task JSON

`sf queue load <goal-id> <file|->` accepts a JSON array (or an object with a
`tasks` array). Use these exact keys; the loader normalizes the identifier to
the stored `task_id`:

```json
[
  {
    "id": "T01",
    "title": "...",
    "write_scope": ["src/..."],
    "test_scope": ["tests/..."],
    "depends_on": []
  }
]
```

`id` is the task identifier (`task_id` is accepted in payloads that already use
that key), `title` is free text, `write_scope` and `test_scope` are lists of
repository-relative paths, and `depends_on` is a list of task identifiers.
Optional keys are `description`, `priority`, `tag`, `attempts`, and
`max_attempts`.

### `doctor`, `spec`, `arch`, `preflight`

```sh
sf doctor [--project <p>] [--json]
sf spec check [--project <p>]
sf arch env
sf arch check [--strict] [--include-type-only|--ignore-type-only] [--json] [--metrics]
sf arch audit [--strict] [--json]
sf arch classes ls [--kind K] [--layer core|shell] [--group G] [--subsystem S]
sf arch classes show <id> | deps <id> [--transitive] | validate | render
sf arch classes add|remove|annotate|diff ...
sf arch runtime ls|show <id>|validate|render
sf arch docs validate
sf arch render [classes|runtime|all]
sf arch metrics [--group-by segment|package|subsystem|layer] [--json]
sf preflight [--project <p>] [--worktrees N] [--allow-fuse] [--no-fetch] [--arch-timeout S] [--fetch-timeout S] [--json]
```

`doctor` prints `ok`/`warn`/`fail` rows and exits `1` on any failure; warnings
never fail. `spec check` runs `arch docs validate` plus the stdlib APS pipeline
(Gherkin parser -> JSON IR -> advisory IR DRY report). `arch check` parses ASTs
once and runs Dependency Rule (all edge kinds), Tarjan SCC cycles, SDP, Main
Sequence metrics, `forbid_foreign_in`/`strict_unranked` policy, and runtime/docs
validation; `--include-type-only` counts conditional type-only edges. `preflight`
reports upstream drift, base architecture health, storage/worktree capacity,
shared virtualenv presence, and (in sidecar mode) zero-leak isolation;
`--allow-fuse` downgrades FUSE to a loud warning. In Sidecar Vault Mode
`preflight` fails closed (`FAIL`) when an initialized watermark is behind or
diverged from `HEAD`.
### `init-docs`, `export-contract`, `clean`

```sh
sf init-docs [--project <p>] [--target <dir>] [--only AGENTS.md|PROJECT.md] [--force] [--dry-run] [--json]
sf export-contract [--project <p>] [--target <dir>] [--dry-run] [--force] [--include-standalone-gate] [--owner <handle>] [--json]
sf clean [--project <p>] [--all] [--force] [--dry-run]
```

`init-docs` writes tracked `AGENTS.md` and `PROJECT.md` from
`templates/project/`; existing files are never overwritten without `--force`.
`export-contract` writes the neutral local contract: `AGENTS.md`, a one-screen
pointer file for harnesses with a fixed entry name, `Makefile` (`check-fast` /
`check`), `.pre-commit-config.yaml`, `.githooks/pre-push` (with the ratchet
guard), `CODEOWNERS`, and with `--include-standalone-gate` a dependency-free
`scripts/quality_gate.py`; output is branding-free, host-neutral, has no absolute
host paths, and never emits CI configuration. `clean --project <p>` removes the
whole `tmp/<p>/` directory plus every workbench whose `meta.json` names that
project (releasing its worktree first); `--all` removes every workbench,
`tmp/wt/`, `tmp/.slots`, and `tmp/latest`. Busy workbenches are skipped unless
`--force`. `init-docs` and `export-contract` refuse to write into a sidecar-mode
repo unless `--force` is passed.
### `wb`, `brief`, `capacity`, `install`

```sh
sf wb create <wb-id> [--project <p>] [--toolchain <t>] [--force] [--evict-inactive] [--worktree] [--base-ref <ref>] [--isolated-venv] [--json]
sf wb env <wb-id> [--json | --shell]
sf wb status [--json]
sf wb clean [<wb-id> | --all | --project <p>] [--force] [--json]
sf brief <role> [--project <p>] [--wb <wb-id>] [--json]
sf capacity [--project <p>] [--json] [--agent-ram-mb N] [--memory-floor-mb N] [--hard-cap N]
sf install inspect --root <path> [--name <p>] [--sidecar [<path>]] [--json]
sf install apply [--answers <json>] [--root <path>] [--name <p>] [--scaffold] [--dry-run] [--sidecar [<path>]]
```

`sf brief` takes exactly one role from `planner-lead`, `builder`, `verifier`,
`coder`, `test-reviewer`, `refactorer`, `architect`, and reports paths,
`available_gates`, `wb_status` (`ready` vs `NOT CREATED`), the four workbench
buckets, and optional `native_mode`/`sidecar_root`. `sf capacity` is read-only:
it measures live available memory (cgroup-aware), free disk, and CPU, reporting
`max_agents`, `active_agents`, `available_slots`, `limiting_factor`,
`max_worktrees`, derived test workers, and `max_gate_weight`. `install inspect`
writes `tmp/install-brief.md`; `install apply` writes untracked
`config/pack.local.json` and `PROJECT.md` and, with `--sidecar`, prepares the
sidecar vault without writing into the target repository.
### `gate`

```sh
sf gate <name>... [--project <p>] [--list] [--dry-run] [--receipt] [--receipt-file <path>] [--with-timing] [--tag <tag>] [-- <extra args>]
```

Plain gates come from the project's `gates` map (`lint`, `format_check`,
`unit`, `acceptance`, `coverage`, `lcov`, `crap`, `dry`, `property`, and
optional `unit_timing`/`acceptance_timing` leaves). Built-in composites:

- **`fast`** — `lint` -> `format_check` -> smart-selected `unit` ->
  `crap --changed` -> `dry --changed`.
- **`verify-task`** — the per-task pre-commit tier (`lint` -> `format_check` ->
  `unit` -> `crap --changed` -> `dry --changed`). With `--tag <tag>` it appends
  the configured `acceptance` gate, exports `SWARM_ACCEPTANCE_TAG=<tag>`, and
  gives test-runner commands the marker filter `-m <tag>`; other runners read
  the environment variable.
- **`full`** — `lint` -> `format_check` -> `coverage` (one test run) -> `lcov`
  -> `crap --strict-changed` -> `dry` -> `acceptance` (-> `property` when
  configured); an unnarrowed coverage pass also writes the `unit` receipt. It
  appends the configured timing tier when a changed path matches
  `timing_trigger_paths` or `--with-timing` is passed; explicit `timing` in the
  same invocation is left to that gate so it runs once. A trigger with no
  runnable timing leaf fails before any step starts. The receipt records
  `timing_required` and `timing_ran`.
- **`timing`** — `unit_timing` -> `acceptance_timing`, the wall-clock tier;
  with no runnable leaf it exits `1` instead of running nothing.

Gates run inside the workbench worktree when `SWARM_WB` names one; every
subprocess takes an admission slot (fast vs heavy, optional weighted pool);
`--dry-run` prints the plan and acquires nothing. Receipts record `tree_hash`,
`narrowed`, `timed_out`, and `workdir` under `gates/receipts/<gate>.json`. A
`coverage`/`lcov` step that exits `0` with no executed line fails closed with
exit `2`. With `SWARM_SWARM_MODE=1` and no explicit `SWARM_WORKERS`, per-agent
test workers flatten to one per gate; `SWARM_WORKERS=0` is explicit serial.
Pass `--` passthrough only to a single plain gate.
### `queue`, `integrate`, `run`

```sh
sf queue init <goal-id> [--project <p>] [--base-ref <ref>] [--branch <b>]
sf queue load <goal-id> [<file|->] [--file <file>]
sf queue add <goal-id> [<task JSON|file|->] [--task <task>] [--task-id <id>] [--title <t>] [--description <d>] [--depends-on <id>]... [--priority N] [--write-scope <path>]... [--test-scope <path>]... [--tag <tag>] [--attempts N] [--max-attempts N]
sf queue claim <goal-id> [--worker <w>]
sf queue complete <goal-id> <task-id> [<commit-sha>] [--commit-sha <sha>] [--wb-id <wb>] [--report-path <path>]
sf queue land <goal-id> <task-id> [<landed-sha>] [--landed-sha <sha>]
sf queue requeue <goal-id> <task-id> [--reason <text>] [--from-state <state>]
sf queue fail <goal-id> <task-id> [--reason <text>]
sf queue status <goal-id> [--stale-seconds N]
sf queue clean <goal-id> [--force]
sf integrate init <goal-id> [--project <p>] [--base-ref <ref>] [--json]
sf integrate commit-wb <wb-id> [--message <m>] [--require-receipt <gate>] [--clean-wb] [--no-check-protected] [--json]
sf integrate train <goal-id> [--project <p>] [--batch-size N] [--gate <g>] [--dry-run] [--json]
sf integrate status <goal-id> [--project <p>] [--base-ref <ref>] [--json]
sf integrate clean <goal-id> [--project <p>] [--delete-branch] [--json]
sf run <goal-id> [--worker-cmd <cmd>] [--reconciler-cmd <cmd>] [--project <p>] [--workers auto|N] [--batch-size N] [--task-timeout S] [--gate <g>] [--base-ref <ref>] [--pack <dir>] [--json]
```

`sf queue` (global `--pack DIR`/`--json` accepted anywhere) backs a POSIX atomic
work-stealing DAG under `<PACK>/tmp/queue/<goal-id>/`. Tasks move
`pending -> ready -> active -> merge_queue -> landed` (or `failed`/`requeue`);
claims take the deepest critical-path ready task first. `sf run` claims ready
tasks, dispatches the configured `supervisor.worker_command` in isolated
worktrees, enforces timeouts and worker caps, commits outcomes, drains the merge
train, and optionally invokes `reconciler_command` on conflicts. `sf integrate`
creates staging branch `swarm/<goal-id>` in `<PACK PARENT>/.wt-int-<goal-id>`;
`commit-wb` enforces protected-path and sidecar zero-leak guards (unless
`--no-check-protected`) and verifies `--require-receipt` against the tree hash;
`train` cherry-picks batches, runs the configured gate once per batch, and
binary-search delta-debugs write-skew culprits in `O(log K)` gate runs. `main`
is never modified; the operator merges `swarm/<goal-id>` once.
### `vault`, `native`, `remote`, `selftest`

```sh
sf vault init <project> [--path <dir>] [--git] [--dry-run] [--json]
sf vault status [--project <p>] [--json]
sf vault audit [--project <p>] [--json]
sf vault sync [--project <p>] [--base-ref <ref>] [--fetch] [--diff] [--mark] [--verify] [--ack <summary>] [--force] [--strict] [--json]
sf native check [--remote <name>] [--strict] [--json]
sf native audit <paths...> [--embedded] [--arch <arch>] [--strict] [--json]
sf native parse <ptxas|sanitizer|gst-leaks|abi|nsys|ncu|tegrastats> [file|-] [--max-regs N] [--require-symbol <sym>]... [--json]
sf native abi <lib.so> [--remote <name>] [--host-only] [--require-symbol <sym>]... [--json]
sf native soak [--duration S] [--interval S] [--stall-timeout S] [--max-rss-slope F] [--max-fd-growth N] [--max-fps-drop F] [--warmup-frac F] [--analyze <jsonl>] [--remote <name>] [--host-only] [--json] [-- <cmd...>]
sf native run <ptxas|sanitizer|gst-leaks|nsys|ncu|tegrastats> [--remote <name>] [--host-only] [--cwd <dir>] [--allow-protected] [--receipt <name|path>] [--max-regs N] [--json] [-- <cmd...>]
sf native arch [paths...] [--cpp-root <dir>]... [--policy <file>] [--lcov <file>] [--threshold F] [--no-lizard] [--strict] [--strict-unranked] [--json]
sf remote list [--json]
sf remote probe [name] [--project <p>] [--host-only] [--timeout S] [--json]
sf remote exec [name] [--project <p>] [--host-only] [--cwd <dir>] [--timeout S] [--allow-protected] [--receipt <name>] [--dry-run] [--json] -- <cmd...>
sf selftest [--gates] [--coverage]
```

`vault init` scaffolds `design/`, `docs/specs/`, `features/`, and
`acceptance/run_acceptance.py` under the sidecar vault; `--git` initializes a
repository there. `vault status` reports mode, vault location, counts, and
`zero_leak`; `vault audit` scans tracked plus dirty/untracked repo paths, exits
`1` on any leak and `0` when clean. `vault sync` compares the recorded watermark
with `--base-ref` (default `HEAD`) and reports `code_drift`, `history_diverged`,
`upstream_doc_changes`, and `new_baseline_forbidden`. `--diff` prints the drift
hunks, `--fetch` refreshes upstream refs first, and `--mark` records the reviewed
state; `--mark --verify --ack "<summary>"` requires an explicit reconciliation
summary and post-reconciliation verification instead of a rubber-stamp watermark.
`--force` is an explicit override and is never a substitute for reconciling
drift; `--strict` treats unmarked drift as a failure. `native arch` is the C/C++ parity gate: `#include`
dependency-rule/cycle checks, CRAP scoring, and optional LCOV report; it exits
`2` on a CRAP breach and `1` on other violations. `native`/`remote` are optional
and activate only when configured; remotes marked `protected: true` refuse
`exec` without `--allow-protected`. `selftest` runs the pack contract suite plus
doctor/design checks; `--gates` adds lint/format/unit per project and
`--coverage` runs the suite under coverage.
## Config schema v0.5.0

Top-level keys validated by `config/pack.schema.json`: `selector_env`,
`default_project`, `thresholds` (`crap`, `dry`, `min_lines`, `min_nodes`),
`toolchains`, `remotes`, `concurrency`, `supervisor`, `projects`, `admission`,
and `gate_timeouts` (`fast` default `120`, `heavy` default `600`).

```json
{
  "concurrency": {"max_agents": "auto", "max_worktrees": 32, "agent_ram_mb": 350, "hard_max_agents": 64},
  "admission": {"max_fast_gates": 6, "max_heavy_gates": 2, "slot_wait_seconds": 300, "weighted": false, "max_weight": 8, "memory_floor_mb": 1500},
  "supervisor": {"worker_command": ["python3", "tools/worker_entry.py"], "reconciler_command": ["python3", "tools/reconcile.py"], "batch_size": 5, "task_timeout_seconds": 600, "merge_gate": "full"},
  "projects": {"<project>": {"sidecar_root": "<PACK>/local/vault/<project>", "sidecar_forbidden_paths": ["design/", "docs/specs/", "tests/features/", "AGENTS.md", "PROJECT.md", ".swarmforge.json", ".swarmforge/"]}}
}
```

- **`concurrency`** — `max_agents` is a positive integer or `"auto"`;
  `max_worktrees` defaults to `32` (when `concurrency` is present), `agent_ram_mb`
  to `350`, and `hard_max_agents` to `64`. An explicit positive `max_agents`
  caps workbench creation; an absent section keeps the historical small-pool defaults.
- **`admission`** — `max_fast_gates` defaults to `6`, `max_heavy_gates` to `2`,
  `slot_wait_seconds` to `300`. With `weighted: true`, gate weights are capped at
  `max_weight` (default `max(4, cpu_count)`) and new holders are refused while
  available memory is below `memory_floor_mb` (default `1500`). A slot wait
  timeout exits `75` without writing a receipt.
- **`supervisor`** — `worker_command`/`reconciler_command` are a string or argv
  array; `batch_size`, `task_timeout_seconds`, and `merge_gate` configure the
  `sf run` loop (CLI defaults: workers `auto`, batch `5`, timeout `600` s, gate
  `full`).
- **Project `sidecar_root` / `sidecar_forbidden_paths`** — a non-empty
  `sidecar_root` enables Sidecar Vault Mode and auto-defaults the project's
  docs/design/policy/features/baseline paths as described above.
  `sidecar_forbidden_paths` overrides the default leak patterns (plain paths,
  directory prefixes, globs); `*.feature` is always forbidden.

Project entries also accept `project_root` and `source_roots` (required) plus
`class_root`, `test_paths`, `unit_paths`, `property_paths`, `lint_paths`,
`features`, `docs_root`, `design_root`, `specs`, `subsystems`,
`acceptance_command`, `artifacts_root`, `gates`, `gates_cwd`, `gate_env`,
`capabilities`, `layer`, `toolchain`, `remote`, `baseline_file`, `crap_args`,
`dry_args`, `policy_file`, `worktree_mode`, `shared_venv`, `layer_rules`,
`protected_paths`, `timing_trigger_paths`, `cpp_roots`, and the sidecar keys.
## Worktrees, admission, and receipts

`wb create --worktree` creates `<PACK PARENT>/.wt-<wb-id>` as a detached checkout
of `--base-ref` (default `HEAD`) and records `worktree_path` and `base_head` in
`meta.json`; `worktree_mode: true` implies it. A workbench has four buckets under
`<PACK>/tmp/wb/<wb-id>/`: `gates/` (tool-owned receipts, coverage, metrics,
acceptance), `reports/` (agent deliverables), `logs/`, and `scratch/`, plus
tool-owned `meta.json` and `env.sh`. `wb env` exports the resolved worktree/cwd,
`SWARM_WB`, bucket paths, `VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`,
`UV_CACHE_DIR`, compiler cache, and linter cache; `--isolated-venv` gives one
workbench its own `<wb>/venv` instead of a shared read-only virtualenv. `wb
clean` releases the worktree and skips a workbench whose gate holds an admission
slot unless `--force` is passed.

Admission slots are `fcntl` locks at `<PACK>/tmp/.slots/<tier>-<idx>.lock`
with `fast` and `heavy` tiers; weighted admission adds gate weights and the
memory floor. Caches resolve under `<PACK>/tmp/.cache/`, never inside a project
checkout.
## Exit codes

| Code | Meaning |
|---|---|
| `0` | success / healthy / clean |
| `1` | failed check, policy violation, operation error, or usage/config error on `doctor`, `preflight`, `gate`, `queue`, `integrate`, `run`, `vault`, `install`, `init-docs`, `export-contract` |
| `2` | usage error (unknown `sf` option/command, argparse rejection, invalid project id); gate's fail-closed coverage guard; job-finding exit from `crap`, `dry`, `native parse|abi|audit|soak|run`, or `native arch` |
| `75` | admission-slot timeout (no receipt, nothing ran) |
| `124` | gate subprocess timeout (receipt carries `timed_out: true`) |
| `126` | gate command exists but is not executable |
| `127` | gate command not found |

A plain gate returns its subprocess's exit code unchanged. A composite gate
stops at the first failing step and returns that step's code. Non-zero gate
exits print a three-line `ERROR` / `EXPECTED` / `NEXT` header on stderr.
## Sidecar Vault Mode (zero-leak)

Two modes coexist in `config/pack.local.json`: in-repo mode keeps `design/`,
`docs/specs/`, and features inside the project checkout; Sidecar Vault Mode keeps
all design/spec/feature/acceptance state under `sidecar_root` outside the target
repo. Only clean production code and ordinary tests land in the app repository —
no `AGENTS.md`, `PROJECT.md`, `.swarmforge.json`, `design/`, `docs/specs/`, or
`*.feature` files leak into git.

```sh
sf install apply --root <repo> --name <p> --sidecar
sf vault init <p> --git
sf vault sync --diff [--fetch] [--base-ref <ref>] [--strict]
sf vault sync --mark --verify --ack "<concise reconciliation summary>"
sf vault audit
sf doctor
```

`sf doctor`, `sf preflight`, and `sf integrate commit-wb` mechanically fail on
any leaked sidecar/feature file in the app repo; `sf init-docs` and
`sf export-contract` refuse to write into a sidecar-mode repo without `--force`.
Sidecar drift is fail-closed: `sf vault sync --diff` reports `code_drift`,
`history_diverged`, `upstream_doc_changes`, and `new_baseline_forbidden`;
reconcile every hunk before `sf vault sync --mark --verify --ack "<summary>"`,
never use `--mark` or `--force` merely to silence drift, and expect
`sf preflight` to fail closed (`FAIL`) when an initialized watermark is behind or
diverged from `HEAD`.
