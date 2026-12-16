# SwarmForge Lite

SwarmForge Lite `0.5.0` is a pure Python 3.11+ stdlib deterministic engineering
harness. No daemons, no third-party parser binaries, no per-host adapters. It
ships Markdown role cards and a `sf` CLI that isolates writes in ephemeral git
worktrees, caps expensive work with a real lock pool, and leaves the final merge
to the operator.

The pack supports two first-class project modes: **In-Repo Mode** for personal
or mature repositories, and **Sidecar Vault Mode** for zero-leak work in shared
team repositories.

```text
operator
  -> planner-lead           preflight, Wave 0 design lock, disjoint scopes, dispatch
  -> builder                red test -> minimal green -> sculpt -> sf gate fast
  -> verifier               fresh context, read-only: sf arch check + sf gate full
  -> sf integrate           batched merge train onto swarm/<goal-id>
  -> operator               one ordinary git merge from swarm/<goal-id> to main
```

## Architecture & Dual Modes

| Concern | In-Repo Mode | Sidecar Vault Mode |
|---|---|---|
| Target | Personal or mature repositories | Shared or team repositories |
| Config | No `sidecar_root` | `sidecar_root` set, e.g. `<PACK>/local/vault/<project>` |
| Design, specs, features | Inside the project checkout (`design/`, `docs/specs/`, `*.feature`) | Outside the target repo under `sidecar_root` |
| Policy, baseline, acceptance runner | In the project repo | In the vault (`policy.json`, `baseline.json`, `acceptance/run_acceptance.py`) |
| Git footprint | Cases and specs are project knowledge | Only clean production code and ordinary unit tests |
| Vault CLI | Not required | `sf vault init\|status\|audit\|sync --mark` |
| Export path | `sf export-contract` writes the neutral contract into the repo | `sf init-docs` and `sf export-contract` refuse without `--force` |

Entry points:

```sh
# In-Repo Mode
python3 tools/sf.py install apply --root <project> --name <p>

# Sidecar Vault Mode
python3 tools/sf.py install apply --root <project> --name <p> --sidecar
python3 tools/sf.py vault init <p> [--git]
python3 tools/sf.py vault status
python3 tools/sf.py vault audit
python3 tools/sf.py vault sync --mark
```

Zero-leak guards are mechanical, not advisory. `sf doctor`, `sf preflight`, and
`sf integrate commit-wb` fail on any leaked SwarmForge or feature file in the
target repository. `sf vault audit` checks the working tree and tracked files;
`sf vault sync --mark` records a git watermark so later drift is detectable and
only intended files move between the vault and the repo. Teammate baseline
resilience means another developer cloning the app repo never needs the pack and
never sees vault metadata: the exported contract and ordinary unit tests remain
the only shared interface.

## High-Concurrency Engine (v0.5.0)

The v4/0.5.0 engine splits coordination from execution. The control plane owns
capacity, queueing, supervision, and integration; stateless data-plane workers
edit their own worktrees and never coordinate through a mutable shared file.

| Mechanism | Job | Command |
|---|---|---|
| Adaptive pool | Size parallel agents from live RAM/cgroup, disk, and CPU | `sf capacity` |
| Ephemeral MVCC worktree | Isolate one worker's writes on local disk | `sf wb create <wb-id> --worktree [--base-ref <ref>]` |
| Atomic DAG queue | Claim ready tasks race-free, critical-path first | `sf queue` |
| Deterministic supervisor | Drive the worker/reconciler loop over the DAG | `sf run` |
| Weighted admission | Cap gate weight while preserving a free-memory floor | automatic per gate |
| OCC merge train | Batch accepted commits onto `swarm/<goal-id>` and bisect regressions | `sf integrate` |
| Final merge | Land the staging branch on `main` | operator, ordinary git, once |

`sf capacity` measures cgroup-aware available RAM, free worktree disk, and CPU
count, then reports `max_agents`, `available_slots`, `limiting_factor`,
`max_worktrees`, and a recommended test-worker count. With
`concurrency.max_agents: "auto"` the pool adapts to the live machine instead of
thrashing past its memory or disk ceiling.

`sf queue` stores a goal DAG under `<PACK>/tmp/queue/<goal-id>/` and claims
ready tasks with an atomic POSIX `os.rename()`. A lost race simply tries the
next ready task. `sf run` is the deterministic supervisor loop that dispatches
workers and reconcilers over that DAG with timeouts and batch sizing.

`sf integrate` checks out `swarm/<goal-id>` in an isolated integration worktree,
cherry-picks a batch of accepted workbench commits, gates once per batch, and on
a semantic regression binary-searches the culprit in `O(log K)` gate runs. A
conflicting cherry-pick is aborted, recorded, and skipped. `main` is never
touched by the train.

Weighted memory-aware admission caps summed gate weight at `max_weight` and
refuses new holders below `admission.memory_floor_mb`. In swarm mode
(`SWARM_SWARM_MODE=1`) per-agent test workers flatten to one per gate so
parallelism lives at the agent level. The content-addressed per-file AST cache
under `<PACK>/tmp/.cache/arch/` keeps repeated architecture scans cheap across
worktrees.

Verification is tiered. `sf gate verify-task [--tag <t>]` is the per-task tier:
`lint`, `format_check`, smart-selected `unit`, `crap --changed`,
`dry --changed`, and optional `acceptance`. `sf gate full` runs once per
integrated batch on `swarm/<goal-id>` or standalone for a final branch, with
`timing` as the additive wall-clock tier.

## Quick Start

### In-Repo Mode

```sh
python3 tools/sf.py install inspect --root ../myproject
python3 tools/sf.py install apply --answers tmp/install-answers.json
python3 tools/sf.py doctor
python3 tools/sf.py preflight
python3 tools/sf.py capacity
python3 tools/sf.py queue init <goal-id>
python3 tools/sf.py wb create <wb-id> --worktree --base-ref swarm/<goal-id>
python3 tools/sf.py gate verify-task
python3 tools/sf.py arch check
python3 tools/sf.py integrate commit-wb <wb-id>
python3 tools/sf.py integrate train <goal-id>
```

### Sidecar Vault Mode

```sh
python3 tools/sf.py install apply --root ../myproject --name <p> --sidecar
python3 tools/sf.py vault init <p> --git
python3 tools/sf.py vault status
python3 tools/sf.py vault audit
python3 tools/sf.py doctor
```

### Cold Start Reading Order

If you are an agent opening this pack for the first time:

1. Run `python3 tools/sf.py doctor`. Exit `0` means the install is sound; exit
   `1` names the blocking item and its remedy.
2. Read [constitution.md](constitution.md), then `constitution/articles/` in
   order: [engineering.md](constitution/articles/engineering.md),
   [workflow.md](constitution/articles/workflow.md), and
   [communication.md](constitution/articles/communication.md).
3. Read `PROJECT.md`, the environment and architecture record.
4. Read [protocol/README.md](protocol/README.md) for the role pipeline, order
   rules, and gates, then your role card under `protocol/` (or generate a packet
   with `python3 tools/sf.py brief <role> --project <p> --wb <wb-id>`).
5. Resolve project config from `config/pack.local.json` with `SWARM_CONFIG`,
   project-root `.swarmforge.json` layering, and a read-only legacy
   `config/pack.json` fallback. Never edit the tracked legacy file.

### Planner-Lead Warm-Up Sentence

> `"Hello orchestrator, read in order to warm up your context and tell me when you are ready."`

Send this once to wake the planner-lead, wait for its ready reply, then give the
task directly.

## Changelog — 0.5.0 Innovations & Engineering Foundations

- **Adaptive capacity (`sf capacity`).** Bounds parallelism by the real machine
  envelope, following Gunther's Universal Scalability Law and its crosstalk
  (`beta`) term: throughput degrades past the point where contention and
  coherence traffic outweigh added workers.
- **Tiered verification and content-addressed AST cache.** Cheap per-task
  checks precede batched full gates; the cache keys each file's AST by content
  hash. This is the Data Processing Inequality applied to analysis plus Locality
  of Reference: unchanged inputs carry no new information and must not be
  recomputed.
- **Frozen seams and disjoint scopes.** Wave 0 locks protected design paths and
  typed interfaces before workers start. Parnas Modularity is the rule:
  information hiding is what makes independent evolution possible.
- **MVCC worktrees and OCC batched merge train.** Each worker edits an isolated
  snapshot; integration validates acceptance order optimistically and aborts or
  rejects only on real conflict. MVCC removes write contention and Optimistic
  Concurrency Control avoids lock-held serialization.
- **Bors/Zuul batched merge trains plus Zeller's Delta Debugging.** One gate run
  certifies a batch; a combination-only regression is isolated by binary search
  in `O(log K)` gate runs, preserving the maximal green subset.
- **POSIX atomic DAG queue and supervisor.** `os.rename()` on the filesystem is
  the lock-free Maildir queue primitive; claims race atomically and work steals
  along the critical path with Coffman-Graham-style priority.
- **Weighted admission and flattened workers.** Little's Law bounds work in the
  system; `/proc/meminfo` and cgroup headroom provide backpressure, and
  flattening per-agent test workers to one per gate keeps parallelism at the
  agent level instead of oversubscribing cores.
- **Uncle Bob Clean Architecture checks.** The Dependency Rule, ADP, SDP, and
  SAP are enforced deterministically by `sf arch check` over a single cached AST
  scan.
- **Out-of-Tree Sidecar Isolation with Git Watermark Drift Sync.** Design
  artifacts exercise no information flow into the target repository; `sf vault
  audit` proves the zero-leak boundary and `sf vault sync --mark` records a git
  watermark so external drift is detected before it can contaminate work.

## Soft Local, Hard Boundary (In-Repo Mode)

`sf export-contract` writes a neutral, repo-native quality contract: `AGENTS.md`,
a `Makefile`, pre-commit config, `.githooks/pre-push`, `CODEOWNERS`, and
optionally a dependency-free `scripts/quality_gate.py`. Never CI configuration.
A teammate or human runs `make check` without installing this pack. Soft local
means nothing to adopt; hard boundary means exported files and
`--strict-changed --baseline` ratchets are the contract; zero ego means failures
name the file, number, and next action, never the person or agent. In Sidecar
Vault Mode this export is refused unless `--force` is passed.

## Layout

```text
constitution.md              entry point
constitution/articles/       engineering, workflow, communication
protocol/                    role pipeline and role cards
config/pack.example.json     config template (live wiring: config/pack.local.json)
tools/sf.py                  unified CLI
tools/capacity.py            adaptive pool sizing
tools/task_queue.py          POSIX atomic DAG queue
tools/integrate.py           OCC batched merge train
tools/supervisor.py          deterministic supervisor loop
tools/vault.py               sidecar vault and zero-leak audits
tools/arch/                  Clean Architecture scanner, metrics, AST cache
tools/metrics/               pure-Python AST complexity and duplication analyzers
tools/aps/                   pure-Python Gherkin parser and IR checker
```
