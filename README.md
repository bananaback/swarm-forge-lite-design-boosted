# SwarmForge Lite

A pure-Python 3.11+ stdlib, role-based engineering pipeline you drop into any
project. Zero daemons, zero third-party parser binaries. Ephemeral git
worktrees, a hard cap on expensive work, and integration by ordinary git.

The v4 high-concurrency upgrade adds an adaptive agent pool sized from live
RAM/cgroup, disk, and CPU; a split control plane (`sf capacity`, `sf queue`,
`sf run`, `sf integrate`) over stateless data-plane workers in MVCC worktrees
branched from `swarm/<goal-id>`; an OCC batched merge train with binary-search
bisect on semantic regressions; and tiered verification. `main` stays strictly
operator-gated for one final merge.

```text
operator
  -> planner-lead           preflight, Wave 0 design lock, disjoint scopes, dispatch
  -> builder                red test -> minimal green -> sculpt -> sf gate fast
  -> verifier               fresh context, read-only: sf arch check + sf gate full
  -> operator               integrates the reviewed worktree with git
```

## Warm-Up Sentence

One role uses a single warm-up sentence — wake the agent, let it reply ready, and
give your request directly:

- **Planner-Lead:**
  > `"Hello orchestrator, read in order to warm up your context and tell me when you are ready."`

## Cold Start

If you are an agent opening this pack for the first time:

1. Run `python3 tools/sf.py doctor`. Exit `0` means the install is sound; exit `1`
   names the blocking item and its remedy.
2. Read [constitution.md](constitution.md), then the three articles under
   `constitution/articles/`: [engineering.md](constitution/articles/engineering.md),
   [workflow.md](constitution/articles/workflow.md), and
   [communication.md](constitution/articles/communication.md).
3. Read `PROJECT.md`: the environment record. `sf install` renders an untracked
   copy at the pack root; `sf init-docs` writes the tracked pair (`AGENTS.md` and
   `PROJECT.md`) into the project repo from
   [templates/project/](templates/project/).
4. Read [protocol/README.md](protocol/README.md) for the role pipeline, order
   rules, and gates.
5. Read [protocol/planner-lead.md](protocol/planner-lead.md) to plan and
   dispatch, or generate a role packet with `python3 tools/sf.py brief <role>
   --project <p> --wb <wb-id>`.
6. Resolve project config from `config/pack.local.json` (with `SWARM_CONFIG`,
   project-root `.swarmforge.json` layering, and a legacy `config/pack.json`
   fallback). Never edit tracked `config/pack.json`. Run `python3 tools/sf.py
   arch env` to verify selection.
7. Read [tools/README.md](tools/README.md) before running any command, and
   [tools/design/README.md](tools/design/README.md) when touching design specs or
   views.

## Parallel Waves

The control plane sizes and schedules work; stateless data-plane workers write
in MVCC worktrees; the merge train lands accepted commits on a staging branch,
and one ordinary git step lands it on `main`.

| Mechanism | Job | Command |
|---|---|---|
| Adaptive pool | size parallel agents from live RAM/cgroup, disk, and CPU | `sf capacity` |
| Ephemeral worktree | isolate one worker's writes on local disk | `sf wb create <wb-id> --worktree [--base-ref <ref>]` |
| Atomic DAG queue | claim DAG tasks without races, critical-path first | `sf queue` |
| Supervisor | drive the deterministic worker/reconciler loop | `sf run` |
| Admission slot | cap expensive work; weighted by memory when enabled | automatic: every gate subprocess takes a pool slot |
| OCC merge train | batch accepted commits onto `swarm/<goal-id>`; bisect regressions | `sf integrate` |
| Final merge | land the staging branch on `main` | yours: ordinary git, once at the end |

**Adaptive agent pool.** `sf capacity` measures live available RAM
(cgroup-aware), free disk for worktrees, and CPU count, then reports the
tightest bound together with `max_agents`, `active_agents`,
`available_slots`, `limiting_factor`, `max_worktrees`, and
`recommended_pytest_workers`. It honors `concurrency.agent_ram_mb` (default
`350`), `concurrency.hard_max_agents` (default `64`),
`concurrency.max_worktrees` (default `32`), and `admission.memory_floor_mb`
(default `1500`). With `concurrency.max_agents: "auto"` the pool adapts to the
live machine instead of thrashing past its memory or disk ceiling.

**Split control plane and data plane.** The control plane owns coordination:
`sf queue` stores a goal DAG under `<PACK>/tmp/queue/<goal-id>/` and lets
workers race to claim ready tasks with an atomic POSIX `rename` (work
stealing, critical-path priority), while `sf run` is the deterministic
supervisor loop that dispatches workers and reconcilers over that DAG. The data
plane is stateless workers, each in its own MVCC worktree branched from
`swarm/<goal-id>`. Workers never share a checkout and never coordinate through
a mutable file.

**OCC batched merge train.** `sf integrate` checks out the staging branch
`swarm/<goal-id>` in an isolated integration worktree beside the pack. It
cherry-picks a batch of accepted workbench commits, runs the gate once for the
whole batch, and on failure uses binary-search bisect delta debugging to isolate
the culprit in `O(log K)` gate runs instead of re-running per commit. A semantic
regression that appears only when two individually-green commits are combined
(a write skew) is rejected and the maximal green subset stays on the staging
branch. A conflicting cherry-pick is aborted, recorded, and skipped without
stopping the batch. `main` is never touched by the train.

**Tiered verification.** Each task is verified with `sf gate verify-task`
(`lint`, `format_check`, smart-selected `unit`, `crap --changed`,
`dry --changed`, plus `acceptance` with `--tag <t>`) and `sf arch check`.
`sf gate full` runs once per integrated batch on `swarm/<goal-id>`, or
standalone when verifying the final branch. Weighted memory-aware admission
(`admission.weighted`, `max_weight`, `memory_floor_mb`) caps concurrent gate
weight while preserving a free-memory floor. In swarm mode
(`SWARM_SWARM_MODE=1`) per-agent test workers are flattened to one per gate so
parallelism lives at the agent level, and the content-addressed per-file AST
cache under `<PACK>/tmp/.cache/arch/` keeps repeated architecture scans cheap
across worktrees.

**Worktrees.** Each worker gets `<PACK PARENT>/.wt-<wb-id>`, a detached checkout created
from a base ref and removed on cleanup. The workbench exports one environment in
front of it: `SWARM_WORKTREE` and `SWARM_WORKDIR` point at the worktree, and
`VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`, `UV_CACHE_DIR`, and `CCACHE_DIR` point
at the project's shared virtualenv and the pack's shared caches. Twenty
worktrees therefore cost twenty thin trees and exactly one environment, not
twenty copies. Mutating git calls are serialized by an `fcntl` lock under
`tmp/.wtlock/`, so concurrent creates and removals cannot corrupt git metadata.

**Admission.** `tools/slots.py` holds `fcntl` slots in two tiers: `fast`
(default cap `6`, for `lint`, `format_check`, `unit`, `crap`, `dry`, `fast`) and
`heavy` (default cap `2`, for `coverage`, `lcov`, `acceptance`, `full`,
`property`, `timing`, `unit_timing`, `acceptance_timing`, native builds). A gate
that cannot get a slot waits
`slot_wait_seconds` (default `300`) and then exits `75` with the holder set
named. Twenty workers may be live; at most six cheap and two expensive gates
actually burn CPU.

**Worker budget.** `concurrency.pytest_workers_per_agent` is how many test
workers one agent may use; a workbench exports the same number as
`SWARM_WORKERS`, and that value wins if you changed it after creation. `sf gate`
injects `-n <budget>` into the `unit`, `coverage`, `property`, and
`unit_timing` gates only when the gate command itself names the interpreter
that will run the suite and that interpreter can import the `xdist` plugin; a
toolchain without the plugin stays serial instead of failing, and a wrapper such
as `uv run` — which names no interpreter — stays serial too, because probing the
toolchain would answer for an environment the suite never runs in. The budget is
also exported to every gate
subprocess, so `run_acceptance.py` forwards `-n` from the same number. Coverage
under workers uses the test runner's own `--cov` plugin — a bare
`coverage run -n` measures only the controller and reports 0% — with its data
file pinned to `<ARTIFACTS>/.coverage`; the native parallel route still gets
`--parallel-mode` plus an automatic `coverage combine` before `lcov` for
projects that need it.

**Integration is yours, once.** The pack's merge train lands accepted tasks on
the staging branch `swarm/<goal-id>`, and it never merges that branch into
`main` or pushes anywhere. When the train is green, the operator lands the
staging branch on `main` with ordinary git — fast-forward, merge, or patch —
whichever fits the repository. That is the whole integration story: one
operator-gated merge, on your terms.

**Why worktrees.** Keeping every worker on one checkout means one gate run at a
time, half-finished edits sitting in the tree the next worker gates, and
collisions prevented in advance by hand-written disjoint scopes. The answer here
is to isolate the writes per worker and cap the expensive work with a real lock
pool. Run `sf preflight` before a wave: it fails a plan that would put worktrees
on FUSE/SSHFS or starve the disk.

## Sidecar Vault Mode (Zero-Leak / Team Repos)

Two first-class modes coexist cleanly in `config/pack.local.json`:

1. **In-repo mode** (default for personal repos): `design/`, `docs/specs/`, and
   feature files live inside the project checkout.
2. **Sidecar vault mode** (zero-leak underground mode for shared/team repos):
   `sidecar_root` (default `<PACK>/local/vault/<project>`, or any private
   folder) holds all `design/`, `docs/specs/`, `.feature` files, `policy.json`,
   `baseline.json`, and sidecar `acceptance/run_acceptance.py` outside the
   target repo.

Only clean production code and ordinary unit tests land in the target repo —
zero `AGENTS.md`, `PROJECT.md`, `.swarmforge.json`, `design/`, `docs/specs/`, or
`.feature` files leak into git.

```sh
python3 tools/sf.py install apply --root <project> --name <p> --sidecar
python3 tools/sf.py vault init <p> [--git]
python3 tools/sf.py vault status
python3 tools/sf.py vault audit
```

Guards: `sf init-docs` and `sf export-contract` refuse to write into a sidecar
repo without `--force`; `sf doctor`, `sf preflight`, and
`sf integrate commit-wb` mechanically fail on any leaked SwarmForge/feature file
in the app repo.

## Install

Clone this pack beside or inside a project, then point an agent at `@INSTALL.md`
for autonomous one-file setup (inspects tree + tooling, asks once, installs
approved dev packages, writes untracked `config/pack.local.json`, proves
`sf doctor` exits `0`). Manual CLI path:

```sh
python3 tools/sf.py install inspect --root ../myproject
python3 tools/sf.py install apply --answers tmp/install-answers.json --dry-run
python3 tools/sf.py install apply --answers tmp/install-answers.json
```

`inspect` writes `tmp/install-brief.md` tagged `fact`, `guess`, or `missing`
alongside detected Python/native tooling; [INSTALL.md](INSTALL.md) covers both
the autonomous agent flow and the human-only path. `python3 tools/sf.py doctor`
proves the result.

## The Boundary

A pack holds separate layers of state and never mixes them:

| Kind | Home | Versioned | Lost if pack wiped |
|---|---|---|---|
| harness: constitution, protocol, tools, guides | the pack | yes | re-clone |
| workspace wiring: `config/pack.local.json`, the untracked copy of `PROJECT.md` | the pack | no (gitignored) | cheap to recreate |
| project knowledge: `AGENTS.md`, tracked `PROJECT.md`, `NN-*.md`, `.feature`, `design/` | the project repo | yes, by project | no |
| workbenches, worktrees & scratch: `tmp/wb/<wb-id>/`, `<PACK PARENT>/.wt-<wb-id>`, `tmp/<project>/` | pack scratch | no (gitignored) | re-run gates |

Authored design data (`design/runtime.json`, `design/overlay.json`,
`design/policy.json`) belongs in the project repo; `architecture/` in the pack
is a read-only legacy fallback. In `worktree_mode` projects the worktree is the
working tree: the main checkout is never edited by a role, and the operator
integrates the worktree's own commits with ordinary git.

## Working With It

| You say | Flow |
|---|---|
| Warm up Planner-Lead | `planner-lead` checks `sf doctor`, reads the project, and listens |
| "Plan this" | `planner-lead` runs `sf preflight`, locks Wave 0 (`design/`, specs, `.feature`, typed interfaces), and hands back the plan |
| "go" | `planner-lead` sizes the pool (`sf capacity`), locks Wave 0 seams and the DAG, and dispatches via `sf queue` / `sf run` onto `swarm/<goal-id>` |
| Wave running | `builder` per task in an MVCC worktree from `swarm/<goal-id>`, `verifier` runs `sf gate verify-task` per task; `sf integrate` batches commits onto the staging branch and `sf gate full` runs per batch |
| Task finished | the operator reviews the staging branch and merges `swarm/<goal-id>` into `main` once |
| Task finished → `"clean"` | `planner-lead` asks if further changes are needed or ready to clean up; on `"clean"`, runs `sf clean --all` |
| "Fix this one thing" | `builder` (or the standalone `coder` → `test-reviewer` card), then `verifier` |
| "Clean this up" | standalone `refactorer` → `architect` cards, or `builder` → `verifier` |
| "Show the design" | `planner-lead` runs `sf arch check`, `sf arch metrics`, or `sf arch render` |
| "Commit" / "push" | operator owns git; roles never commit |

## Design Rules

1. **Isolate writes and cap work.** One ephemeral MVCC worktree per worker
   under `<PACK PARENT>/.wt-<wb-id>`, an adaptive pool sized by `sf capacity`,
   and an `fcntl` admission pool for gate subprocesses. The OCC merge train
   lands accepted commits on `swarm/<goal-id>`; the operator performs the single
   final merge into `main`.
2. **Pure stdlib Python 3.11+ core.** Gherkin APS, CRAP, DRY, Clean
   Architecture scanning, workbenches, and the `sf` CLI run with zero external
   parser binaries.
3. **Structural vs behavioral separation.** Structural `NN-*.md` specs hold the
   six structural sections only; behavioral intent lives in `*.feature` files
   and in the task the planner hands to each worker.
4. **Quality gated by names, not tools.** Roles invoke `sf gate <name>`
   (`lint`, `format_check`, `unit`, `acceptance`, `coverage`, `lcov`, `dry`,
   `crap`, `property`, the wall-clock leaves `unit_timing` / `acceptance_timing`,
   and the composites `fast` / `full` / `timing`); projects configure commands
   and toolchains in `config/pack.local.json` or `.swarmforge.json`.
   `sf gate fast` is the in-loop gate — when the project configures the marker
   filter, its unit step excludes intentionally slow `real_timer` / `soak`
   tests from the hot loop; `sf gate full` is the release gate, and it appends
   the configured timing leaves whenever an uncommitted git-changed path
   matches the project's `timing_trigger_paths` (project-root-relative, exact
   file or directory prefix). `--with-timing`
   forces that append, and a matching trigger with no timing leaf configured
   fails before anything runs. `sf gate timing` runs the wall-clock tier on its
   own and writes `timing.json`; naming `timing` alongside `full` lets the
   explicit run own the tier so it never runs twice. The `full` receipt records
   `timing_required` and `timing_ran`. The timing tier is additive proof, never
   a replacement for a release step.
5. **Match ceremony to change.** One-line fixes skip planning/specs; test edits
   always pass through a fresh-context audit.
6. **Two loops, one truth.** The merged `builder` → `verifier` loop runs the
   suite two or three times per task instead of a dozen, and the verifier's
   read-only audit is the only place a verdict is minted.

## Layout

```text
constitution.md              entry point
constitution/articles/       engineering, workflow, communication
templates/project/           AGENTS.md and PROJECT.md templates
protocol/README.md           role pipeline, order rules, and gates
protocol/planner-lead.md     plan, Wave 0 design lock, waves, dispatch
protocol/builder.md          merged coder + refactorer fast loop
protocol/verifier.md         merged fresh-context audit and terminal gate
protocol/native-plugin.md    optional C/C++/GPU plugin & soak playbook
protocol/research.md         optional research-first playbook (epistemic grounding & primary verification)
protocol/<role>.md           standalone coder, test-reviewer, refactorer, architect cards
config/pack.example.json     config template (live wiring: config/pack.local.json)
config/pack.schema.json      config schema
INSTALL.md                   agent and human install paths
CONTRIBUTING.md              invariants and release process
examples/design/             skeletons for a project's design folder
tools/sf.py                  unified CLI (doctor, gate, spec, arch, preflight, init-docs, wb, brief, capacity, queue, integrate, run, native, remote, clean, install, vault, selftest, export-contract)
tools/README.md              exact CLI commands and threshold contracts
tools/design/README.md       spec shape and design surface
tools/workbench.py           per-worker workbenches and ephemeral worktrees
tools/slots.py               fcntl admission slots for gate subprocesses
tools/capacity.py            adaptive agent-pool sizing from live RAM, disk, and CPU
tools/task_queue.py          POSIX atomic work-stealing DAG queue (sf queue)
tools/integrate.py           OCC batched merge train onto swarm/<goal-id> (sf integrate)
tools/supervisor.py          deterministic supervisor loop over a goal DAG (sf run)
tools/preflight.py           pre-dispatch drift, base health, and storage guard
tools/export_contract.py     neutral repo-native quality contract exporter
tools/init_docs.py           tracked AGENTS.md and PROJECT.md writer
tools/vault.py               self-contained sidecar vaults and zero-leak repo audits (sf vault)
tools/native/                optional C/C++/GPU static audit, parsers, ABI, soak
tools/remote.py              optional SSH/container remote probe & exec with protected guard
tools/aps/                   pure-Python Gherkin parser and IR DRY checker
tools/arch/                  Uncle Bob scanner, metrics (Ca/Ce/I/A/D), Tarjan SCC, validator
tools/metrics/               pure-Python AST CRAP and DRY analyzers
```

## Soft Local, Hard Boundary, Zero-Ego

The pack is a local quality contract, not a club. A teammate on any execution
harness — or a human editing by hand — never installs this pack. They work
against the neutral contract `sf export-contract` writes into the project repo:
`AGENTS.md` (the one standard every harness reads, plus a one-screen pointer file
for harnesses whose entry document has a fixed name), a `Makefile`, a
pre-commit config, `.githooks/pre-push`, `CODEOWNERS`, and optionally a
dependency-free `scripts/quality_gate.py`. Never CI config: enforcement is local.

- **Soft local:** nothing to adopt, install, or learn. Clone, run `make check`,
  and the threshold is the threshold.
- **Hard boundary:** the exported files are the contract. `--strict-changed`
  with `--baseline` ratcheting means a touched function may never regress and a
  new one may never be born above the threshold. Baseline files live in the
  repo, so the ratchet is reviewable.
- **Zero ego:** no name-calling in the failure text. Every non-zero exit prints
  three lines — `ERROR`, `CAUSE`, `NEXT` — exactly like a compiler. The message
  names the file, the number, and the next action, never the person or the
  agent.

## Hosts

There are no per-host adapters. The pack is Markdown plus stdlib Python tools:
any agent harness that reads files and runs commands uses
[protocol/planner-lead.md](protocol/planner-lead.md), and the role reports are
plain prose, so nothing depends on how the harness delegates work.

## Troubleshooting

- `sf doctor` fails: the row names the path and config key; fix it in
  `config/pack.local.json` and re-run.
- `sf preflight` fails: the row names the check (`upstream`, `base`, `storage`)
  and its fix. An upstream move under `design/`, `docs/specs/`, or
  `tests/features/` invalidates the specs the wave was written against, so re-read
  them before dispatching.
- A gate exits `75`: no admission slot came free inside `slot_wait_seconds`. The
  diagnostic names the holders; wait, or lower the wave size.
- A gate exits `124`: the subprocess hit `gate_timeouts`. The receipt carries
  `timed_out: true`; fix the hang instead of raising the ceiling.
- `sf arch env` reports missing config: run `python3 tools/sf.py install inspect --root <project>` (or point an agent at `@INSTALL.md`), or set `SWARM_CONFIG`.
- Stale scratch or workbench state: run `python3 tools/sf.py clean` or
  `python3 tools/sf.py wb clean <wb-id>`.
