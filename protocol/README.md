# Protocol

Three active roles drive a planned change, and four standalone specialist cards
cover smaller ones. The operator owns the request and the git history; the pack
owns the discipline between them.

```text
operator
  -> planner-lead           preflight, Wave 0 design lock, disjoint scopes, dispatch
  -> builder                red test -> minimal green -> sculpt -> sf gate fast
  -> verifier               fresh context, read-only: sf arch check + sf gate full
  -> operator               integrates the reviewed worktree with ordinary git
```

## Order

- **New or changed behavior:** `planner-lead` locks the design, specs, and
  features → operator `"go"` → per task `builder` → `verifier` → operator
  integrates with git.
- **Structure only, behavior unchanged:** standalone `refactorer` →
  `architect`, or `builder` → `verifier` when the change is big enough to
  deserve the two-card loop.
- **Local fix, no behavior change:** standalone `coder` → `test-reviewer` →
  `architect` (one-line fixes skip spec/feature).
- **Design view or proposal only:** `planner-lead`, alone.
- **Close-out cleanup:** workbenches, worktrees, and scratch are ephemeral hot
  state. When a task finishes, `planner-lead` asks whether more changes are
  needed or it is ready to clean up; on *"clean"*, it runs `sf clean --all` so
  the next task starts with zero stale run state.

## Gates

| Gate | Owner | Pass condition |
|---|---|---|
| doctor | planner-lead | `sf doctor` exits 0 |
| preflight | planner-lead | `sf preflight` exits 0 (upstream drift, base health, storage) |
| spec & design | planner-lead | `sf spec check` and `sf arch check` exit 0 (`arch docs validate` + pure-Python `tools/aps/`) |
| implementation | builder | red test first, then green; `sf gate fast` exits 0 in under three seconds |
| structure | builder | `sf gate crap --changed` ≤ 10.0; `sf gate dry --changed` < 0.82 |
| audit & terminal | verifier | `sf gate full` exits 0; `sf arch check` exits 0 (plus `sf native arch` when the task touches C/C++) |
| verdict | verifier | the accept or reject is stated in the report and in `reports/review-r<N>.md`; gate receipts stay in the workbench `gates/` bucket |
| integration | operator | the accepted tree is committed and merged with ordinary git |

## Roles

| Role | Owns | Writes |
|---|---|---|
| [planner-lead](planner-lead.md) | preflight, Wave 0 design lock, specs, `.feature`, disjoint scopes, dispatch | `NN-*.md`, `design/*.json`, `*.feature`, project entries in `config/pack.local.json` |
| [builder](builder.md) | red/green tests, implementation, CRAP/DRY, property tests — one hot loop | scoped `write_scope` + `test_scope`; `reports/builder.md` |
| [verifier](verifier.md) | read-only audit: oracles, mutation honesty, boundaries, terminal gate, verdict | findings in `$SWARM_REPORTS_DIR` (`reports/review-r<N>.md`); no source edits |
| [coder](coder.md) | standalone unit tests, acceptance handlers, implementation | scoped `write_scope` + `test_scope`; report in the dispatch reply |
| [test-reviewer](test-reviewer.md) | standalone test verdict and mutation-honesty audit | findings in `$SWARM_REPORTS_DIR` (`reports/review-r<N>.md`) |
| [refactorer](refactorer.md) | standalone complexity, duplication, property tests | scoped `write_scope` + `test_scope`; report in the dispatch reply |
| [architect](architect.md) | standalone Uncle Bob boundaries and terminal gate | scoped `write_scope` + `test_scope`; report in the dispatch reply |
| [native-plugin](native-plugin.md) | optional C/C++/GPU plugin & soak playbook (`native_mode` only) | scoped native `write_scope` + `test_scope` |
| [research](research.md) | optional research-first playbook for external epistemic grounding and primary-source verification | `reports/research.md` in the task's workbench |

## Parallelism & Reporting

Each worker gets an ephemeral worktree on local disk, so parallel writes never
collide in one tree:

- **One worktree per worker.** `sf wb create <wb-id> --worktree [--base-ref
  <ref>]` creates `<PACK PARENT>/.wt-<wb-id>` and exports `SWARM_WORKTREE` /
  `SWARM_WORKDIR` plus the shared `VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`,
  `UV_CACHE_DIR`, and `CCACHE_DIR`, so twenty trees share one environment and
  one build cache.
- **Admission slots cap the expensive work.** Every gate subprocess takes an
  `fcntl` slot: `fast` (default cap `6`) or `heavy` (default cap `2`), waiting
  up to `slot_wait_seconds` (default `300`) before exiting `75` with the holder
  set named. Twenty workers may be live while six cheap gates and two expensive
  gates actually run.
- **One worker budget.** `concurrency.pytest_workers_per_agent` is the test
  worker budget for `unit`, `coverage`, `property`, and `unit_timing`; the
  workbench exports it as `SWARM_WORKERS` and that value wins. Injection
  happens only when the gate command names the interpreter running the suite
  and that interpreter can import the `xdist` plugin; a wrapper command that
  names none stays serial. The same budget is handed to `run_acceptance.py` so
  acceptance parallelises from one knob instead of its own. Coverage under
  workers is
  measured by the test runner's own `--cov` plugin: a bare native
  `coverage run -n` sees only the controller process and reports 0%.
- **Integration is the operator's step.** The pack never merges. A worktree is a
  detached checkout, so nothing lands until the operator takes the accepted tree
  and integrates it with ordinary git — a commit on a branch, a patch, a
  cherry-pick, or a fast-forward, whichever fits the repository.
- Roles inside one task run sequentially (`builder` → `verifier`) and report
  changed files, exact commands with exit status, and next step.

**Why worktrees.** Keeping every worker on one checkout means one gate run at a
time, half-finished edits shared between workers, and collisions prevented in
advance by hand-written scopes. Ephemeral worktrees isolate the writes per
worker, `fcntl` slots cap the expensive work, and the merge stops being a shared
resource at all because the operator owns it.

**A worktree-mode gate measures that worktree.** The gate re-anchors its
commands and paths into the active worktree, and the exported `SWARM_WORKDIR`
tells everything downstream which tree that is. Each project's test harness
resolves its own checkout from its own location, treats the contract's
`source_roots`, `test_paths`, and `features` as checkout-relative, and runs a
`pytest_sessionstart` provenance guard: if `import app` resolves outside the
checkout under test, or `SWARM_WORKDIR` names a different tree, the session
fails with the runner's usage-error exit (`4`) instead of passing on code nobody
edited.

**Verdict economics.** The merged loop runs the suite two or three times per
task instead of roughly a dozen, because the builder's `sf gate fast` is the
only in-loop run and the verifier's `sf gate full` is the only full one. It also
halves cold starts: one builder context and one verifier context instead of four
relay hops.

## Artifacts & Environment

One workbench per task owns everything a worker produces, so a finished run is
inspectable without replaying a transcript. The root is `<PACK>/tmp/wb/<wb-id>/`,
and it holds exactly four buckets:

| Bucket | Owner | Holds |
|---|---|---|
| `gates/` | tools only | `receipts/<gate>.json`, `coverage/`, `metrics/`, `acceptance/` — `SWARM_ARTIFACTS_DIR` points here, so a script written against the old layout keeps working |
| `reports/` | agents only | deliverables: `research.md`, `builder.md`, `review-r<N>.md` |
| `logs/` | agents only | step logs named `logs/<role>-<step>.log` |
| `scratch/` | throwaway | probes and one-off runs; wiped with the workbench |

`meta.json` and `env.sh` sit at the root beside the buckets and belong to the
tools; no role edits them. A file anywhere else under the root is stray, and
`sf clean` names it before sweeping.

`sf wb env <wb-id>` exports the addresses, so no card hard-codes a path:

| Variable | Points at |
|---|---|
| `SWARM_GATES_DIR` | the `gates/` bucket |
| `SWARM_REPORTS_DIR` | the `reports/` bucket |
| `SWARM_LOGS_DIR` | the `logs/` bucket |
| `SWARM_SCRATCH_DIR` | the `scratch/` bucket |
| `SWARM_ARTIFACTS_DIR` | the same `gates/` bucket, kept for compatibility |
| `SWARM_WB`, `SWARM_WORKDIR` | the workbench id and the tree to edit |
| `UV_CACHE_DIR`, `RUFF_CACHE_DIR`, `CCACHE_DIR` | pack-local build caches |

Report names are fixed so the operator always knows where to look:

- `reports/research.md` — the research card's verified truth.
- `reports/builder.md` — the builder's loop report.
- `reports/review-r<N>.md` — review round `N`: the verifier's audit in a planned
  wave, the test reviewer's verdict on the standalone path. A reject and its
  re-audit write `review-r2.md`; a closed round is never overwritten.

`coder`, `refactorer`, and `architect` have no fixed report file: their
deliverable is the report in the dispatch reply, and a file they do leave behind
belongs under `$SWARM_REPORTS_DIR`, never inside the tree they changed.

`<PACK>/tmp/latest/<project>` is a symlink to the newest workbench for that
project, so inspection starts at one stable path. `sf clean --project <p>`
removes that project's artifact directory and every inactive workbench for it,
and warns about stray files outside the four buckets; `--all` sweeps every
workbench and `--force` includes the active ones.

Caches stay inside the pack: `UV_CACHE_DIR`, `RUFF_CACHE_DIR`, `CCACHE_DIR`, and
the suite runner's own `cache_dir` all live under `<PACK>/tmp/.cache/`, so the
workspace root never grows a dot-cache folder.

## Deliberately Absent

- **Per-role branches, tmux panes, and background daemons.** There is no
  coordination server to keep alive; the operator and the two role reports are
  the coordination.
- **Mutation testing** (language and Gherkin). Cost outweighed signal.
- **CI configuration.** The exported contract is enforced by local hooks,
  pre-commit, `make check`, and `CODEOWNERS` review.
- **Note sections (`Intent`/`Out Of Scope`) inside structural specs.**
  Behavioral intent lives in `*.feature` files and in the task the planner hands
  to each worker.
- **Coverage-chasing tests.** A green suite without oracles is not evidence.
