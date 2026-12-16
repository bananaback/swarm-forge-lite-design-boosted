# Protocol

Three active roles drive a planned change; standalone specialist cards cover
smaller changes. The operator owns the request and git history; the pack owns the discipline between them.
Cold start anchors at `<PACK>/README.md` and `constitution.md`, not at a
target-repo `AGENTS.md`; in collaborative repositories `AGENTS.md` belongs to
the team.

```text
operator
  -> planner-lead            Wave 0 design lock, specs, features, scopes, DAG
     -> Wave 0 / DAG         sf preflight -> sf capacity --json -> sf vault sync --diff
                             -> sf queue init / load -> sf integrate init
  -> builder / verifier      per task in MVCC worktrees (or standalone cards)
  -> sf integrate            commit-wb -> train: batched sf gate full + bisect
  -> swarm/<goal-id>         staging branch
  -> operator                single final merge to main with ordinary git
```

## Role Routing

- **New or changed behavior:** `planner-lead` locks design, specs, and features
  -> operator `"go"` -> per task `builder` then `verifier` (or `sf run`
  supervisor) -> `sf integrate` onto `swarm/<goal-id>` -> operator final merge to `main`.
- **Structure only, behavior unchanged:** standalone `refactorer` -> `architect`,
  or `builder` -> `verifier` when the change deserves the full loop.
- **Local fix, no behavior change:** standalone `coder` -> `test-reviewer` -> `architect` (one-line fixes skip spec/feature).
- **Design view or proposal only:** `planner-lead` alone.
- **Close-out cleanup:** workbenches, worktrees, and scratch are ephemeral hot
  state; on operator *"clean"*, `planner-lead` runs `sf clean --all`.

## Roles

| Role | Owns | Writes |
|---|---|---|
| [planner-lead](planner-lead.md) | preflight, Wave 0 design lock, specs, features, disjoint scopes, DAG dispatch | `NN-*.md`, `design/*.json`, `*.feature`, project entries in `config/pack.local.json` |
| [builder](builder.md) | red -> minimal green -> sculpt, CRAP/DRY, property tests in one context | scoped `write_scope` + `test_scope`; `$SWARM_REPORTS_DIR/builder.md` |
| [verifier](verifier.md) | fresh-context read-only audit: oracles, boundaries, tiered gates, verdict | findings in `$SWARM_REPORTS_DIR/review-r<N>.md`; no source edits |
| [coder](coder.md) | standalone tests-first implementation | scoped `write_scope` + `test_scope`; report in dispatch reply |
| [test-reviewer](test-reviewer.md) | standalone test verdict and mutation-honesty audit | findings in `$SWARM_REPORTS_DIR/review-r<N>.md` |
| [refactorer](refactorer.md) | standalone complexity, duplication, property tests | scoped `write_scope` + `test_scope`; report in dispatch reply |
| [architect](architect.md) | standalone Uncle Bob boundaries and terminal gate | scoped `write_scope` + `test_scope`; report in dispatch reply |
| [native-plugin](native-plugin.md) | optional C/C++/GPU plugin and soak playbook (`native_mode` only) | scoped native `write_scope` + `test_scope` |
| [research](research.md) | optional research-first playbook for external grounding | `$SWARM_REPORTS_DIR/research.md` in the task workbench |

## Dual-Mode Behavior

| Mode | Specs, design, features | Guard |
|---|---|---|
| **In-Repo Mode** (default) | live under `<PROJECT>`: `design/`, `docs/specs/`, `tests/features/` | `sf preflight`, `sf spec check`, `sf arch check` |
| **Sidecar Vault Mode** (`sidecar_root` set; `SWARM_SIDECAR_ROOT`) | strictly inside `sidecar_root`: `design/`, `docs/specs/`, `features/`, `policy.json`, `baseline.json`, sidecar `acceptance/` | `sf vault audit` proves zero leaks; `sf vault sync --diff` reports `code_drift`, `history_diverged`, `upstream_doc_changes`, and `new_baseline_forbidden`; `--mark --verify --ack "<summary>"` records the reconciled watermark; `sf doctor`, `sf preflight`, `sf integrate commit-wb` fail mechanically on leaks |

In Sidecar Vault Mode, zero `AGENTS.md`, `PROJECT.md`, `.swarmforge.json`,
`design/`, `docs/specs/`, or `*.feature` files may land in the target repo.
`sf init-docs` and `sf export-contract` refuse to write into the repo without
`--force`. Run `sf vault status`, `sf vault audit`, and `sf vault sync --diff`
before dispatch; reconcile every hunk and record it with
`sf vault sync --mark --verify --ack "<summary>"`. `sf preflight` fails closed
(`FAIL`) when an initialized watermark is behind or diverged from `HEAD`.

## Gate Ownership

| Gate | Owner | Pass condition |
|---|---|---|
| `sf doctor` | planner-lead | exit `0`: install health |
| `sf preflight` | planner-lead | exit `0`: upstream drift, base health, storage |
| `sf spec check` | planner-lead | exit `0`: specs, features, IR DRY (advisory) |
| `sf arch check` | planner-lead / verifier | exit `0`: Dependency Rule, cycles, SDP/SAP, policy, runtime, docs |
| `sf gate fast` | builder | exit `0`: lint, format_check, smart-selected unit, `crap --changed`, `dry --changed` |
| `sf gate verify-task [--tag <t>]` | builder / verifier | exit `0` per task; `--tag` adds acceptance |
| `sf gate full` | verifier / `sf integrate train` | exit `0` per integrated batch or standalone final branch; adds `timing` tier when `timing_trigger_paths` match |
| `sf vault audit` | planner-lead / verifier | exit `0`: zero-leak audit of the target repo |
| `sf vault sync` | planner-lead | exit `0`: `--diff` reports `code_drift` / `history_diverged` cleanly; `--mark --verify --ack` records a reconciled watermark before planning |

## Workbench Layout & Environment

One workbench per task lives at `<PACK>/tmp/wb/<wb-id>/` and holds exactly four buckets:

| Bucket | Owner | Holds |
|---|---|---|
| `gates/` | tools only | `receipts/<gate>.json`, `coverage/`, `metrics/`, `acceptance/`; `SWARM_ARTIFACTS_DIR` is an alias |
| `reports/` | agents only | deliverables: `research.md`, `builder.md`, `review-r<N>.md` |
| `logs/` | agents only | step logs named `<role>-<step>.log` |
| `scratch/` | throwaway | probes and one-off runs; wiped with the workbench |

`meta.json` and `env.sh` at the root belong to the tools; no role edits them. A
file anywhere else under the root is stray, and `sf clean` names it before
sweeping. `<PACK>/tmp/latest/<project>` links to the newest workbench.

The workbench exports addresses through `sf wb env <wb-id>`:

| Variable | Meaning |
|---|---|
| `SWARM_WORKDIR` | active worktree tree to edit; gates and native checks run here |
| `SWARM_WORKTREE` | worktree path when one exists, distinct from a plain checkout |
| `SWARM_SIDECAR_ROOT` | active sidecar vault root when the project uses Sidecar Vault Mode |
| `SWARM_WB`, `PACK_PROJECT` | workbench id and selected project key |
| `SWARM_GATES_DIR`, `SWARM_ARTIFACTS_DIR` | the tool-owned `gates/` bucket |
| `SWARM_REPORTS_DIR` | the `reports/` bucket |
| `SWARM_LOGS_DIR` | the `logs/` bucket |
| `SWARM_SCRATCH_DIR` | the `scratch/` bucket |
| `SWARM_WORKERS`, `SWARM_SWARM_MODE` | test-worker budget; `=1` flattens per-agent workers |
| `UV_CACHE_DIR`, `CCACHE_DIR` | pack-local shared build caches |

The workbench exports these variables so no card hard-codes a path. `reports/research.md`
holds verified truth, `reports/builder.md` the builder loop report, and
`reports/review-r<N>.md` review round `N` (`review-r1.md`, then `review-r2.md` after a fix round; a closed round is never overwritten).

## Deliberately Absent

- **Per-role branches, tmux panes, and background daemons.** Coordination is
  `sf queue`/`sf run`, the merge train, the operator, and the role reports; the operator owns thread history.
- **Mutation testing.** Language and feature mutation cost outweighed signal;
  `mutation-honest` means naming the wrong implementation each test rejects.
- **Project CI configuration.** The exported contract is enforced locally by hooks, pre-commit, `make check`, and `CODEOWNERS` review.
- **Note sections (`Intent` / `Out Of Scope`) inside structural specs.**
  Behavioral intent lives in `*.feature` files and in the task dispatch.
- **Coverage-chasing tests.** A green suite without exact oracles is not evidence.
