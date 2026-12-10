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
  the next task starts with zero stale artifacts.

## Gates

| Gate | Owner | Pass condition |
|---|---|---|
| doctor | planner-lead | `sf doctor` exits 0 |
| preflight | planner-lead | `sf preflight` exits 0 (upstream drift, base health, storage) |
| spec & design | planner-lead | `sf spec check` and `sf arch check` exit 0 (`arch docs validate` + pure-Python `tools/aps/`) |
| implementation | builder | red test first, then green; `sf gate fast` exits 0 in under three seconds |
| structure | builder | `sf gate crap --changed` ≤ 10.0; `sf gate dry --changed` < 0.82 |
| audit & terminal | verifier | `sf gate full` exits 0; `sf arch check` exits 0 (plus `sf native arch` when the task touches C/C++) |
| verdict | verifier | the accept or reject is stated in the report and in the review; gate receipts stay under the workbench artifacts |
| integration | operator | the accepted tree is committed and merged with ordinary git |

## Roles

| Role | Owns | Writes |
|---|---|---|
| [planner-lead](planner-lead.md) | preflight, Wave 0 design lock, specs, `.feature`, disjoint scopes, dispatch | `NN-*.md`, `design/*.json`, `*.feature`, project entries in `config/pack.local.json` |
| [builder](builder.md) | red/green tests, implementation, CRAP/DRY, property tests — one hot loop | scoped `write_scope` + `test_scope` |
| [verifier](verifier.md) | read-only audit: oracles, mutation honesty, boundaries, terminal gate, verdict | findings and gate receipts only inside `$SWARM_WB` artifacts |
| [coder](coder.md) | standalone unit tests, acceptance handlers, implementation | scoped `write_scope` + `test_scope` |
| [test-reviewer](test-reviewer.md) | standalone test verdict and mutation-honesty audit | findings only in `$SWARM_WB` artifacts |
| [refactorer](refactorer.md) | standalone complexity, duplication, property tests | scoped `write_scope` + `test_scope` |
| [architect](architect.md) | standalone Uncle Bob boundaries and terminal gate | scoped `write_scope` + `test_scope` |
| [native-plugin](native-plugin.md) | optional C/C++/GPU plugin & soak playbook (`native_mode` only) | scoped native `write_scope` + `test_scope` |
| [research](research.md) | optional research-first playbook for external epistemic grounding and primary-source verification | `RESEARCH.md` in pack scratch or the task's workbench artifacts |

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

**Verdict economics.** The merged loop runs the suite two or three times per
task instead of roughly a dozen, because the builder's `sf gate fast` is the
only in-loop run and the verifier's `sf gate full` is the only full one. It also
halves cold starts: one builder context and one verifier context instead of four
relay hops.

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
