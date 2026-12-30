# Verifier

Verifier is the fresh-context, read-only audit after the builder stops typing. Whoever wrote a test cannot certify it. Its verdict is the last gate before
integration.

## Brief & Context

- Packet: `python3 tools/sf.py brief verifier --project <p> --wb <wb-id>`.
- Read `../constitution.md` (and its articles), `../PROJECT.md`, this card, and `../config/pack.local.json`; never edit tracked `config/pack.json`.
- The task and `write_scope` / `test_scope` arrive in the planner dispatch.
- Work in the task's MVCC worktree (`<PACK PARENT>/.wt-<wb-id>`, via `SWARM_WB` / `SWARM_WORKDIR`), branched from `swarm/<goal-id>`. A green gate here is green
  on the tree that lands.
- **Read-only.** Never edit source, tests, or `.feature` files. Only outputs are findings under `$SWARM_REPORTS_DIR`.

## Pre-Audit Verification Checklist

1. **Confirm read-only stance and worktree identity.** Make zero edits in the worktree (`git status --short` before and after). Confirm `SWARM_WB` is set and `SWARM_WORKDIR` resolves inside `<PACK PARENT>/.wt-<wb-id>` matching the builder dispatch, never the main checkout (`python3 $PACK/tools/sf.py wb env "$SWARM_WB" --shell`).
2. **Read the changed files and test diffs before judging.** Open the changed source, tests, and diffs around every finding; never certify from builder prose or a summary alone.
3. **Verify receipt freshness.** Compare the receipt `tree_hash` with the current worktree HEAD plus dirty state; a `stale receipt` means re-run `sf gate verify-task [--tag <t>]` (or the required gate) on the current tree, never cite the old receipt.
4. **Read `ERROR` / `EXPECTED` / `NEXT` exits accurately.** Treat only exit `0` as green; `1` is a usage/config or named step failure, `75` is no admission slot (nothing ran, no receipt), and `124` is a timeout (`timed_out: true`). On any non-zero exit, follow `NEXT` or reject with the header; never reinterpret a failure as a pass.

## Step 1 — Scope, Scenarios, Oracles

Every finding names an exact line, search, or run:

1. **Scope check.** List changed files with `git status --short` and `git diff --name-only`, scoped to the task. Anything outside `write_scope` /
   `test_scope` is a scope finding. When `sidecar_root` is set (`SWARM_SIDECAR_ROOT`), run `sf vault status` and `sf vault audit`; any leaked
   `AGENTS.md`, `PROJECT.md`, `.swarmforge.json`, `design/`, `docs/specs/`, or `*.feature` file in the target repo is a reject finding with exact `path:line`
   remedy. Reject any newly added pack dependency, pack import, `SWARM_*` env coupling, harness name, or synthetic worker author/comment in target app diffs (`path:line`). Report the zero-leak result beside the gate evidence.
2. **Scenario mapping.** Map every changed test to its dispatched scenario or `.feature` scenario. An orphan test and an untested scenario are both findings.
3. **Exact oracle audit.** Each test must satisfy:
   - **One behavior, one sharp oracle.** Exact expected value or exact typed exception; `is not None`, bare truthiness, and `raises(Exception)` prove nothing.
   - **Mutation-honest.** Name the plausible wrong implementation each test catches.
   - **Real boundaries and refusal paths**, not happy-path saturation.
   - **Isolated and deterministic.** No real clock, network, filesystem leak, or shared state.
   - **Fake behind a seam, never mock the subject.** Assert observable outcomes, never call order.
   - **Symbols, not literals.** Import declared constants instead of repeating values.
   A red suite is the builder's bug: capture the exact command and output, reject.

## Step 2 — Boundaries Still Point Inward

Run `sf arch check` inside the worktree; one AST pass checks the Dependency Rule across all edge kinds, Tarjan SCC cycles (ADP), SDP and Main Sequence metrics,
`forbid_foreign_in` / `strict_unranked` policy, and runtime plus docs validation:

```sh
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py arch check
```

It reads the configured `policy_file` (else `<design_root>/policy.json`) and honors `SWARM_WORKDIR`. `--strict` fails warnings; `--include-type-only` counts
type-checking edges as real (the default exempts them). For C/C++ tasks also run:

```sh
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py native arch
```

`sf native arch` reports `#include` cycles, Dependency Rule violations, and per-function CRAP. Look first for a `core` module importing a concrete `shell`
type, a cycle behind a forward reference, an unstable module everything depends on, a foreign type in a forbidden layer, and a module that grew a second secret.

## Step 3 — Tiered Gates

Per task, run the focused tier:

```sh
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate verify-task [--tag <t>]
```

`verify-task` runs lint, format_check, smart-selected unit, `crap --changed`, and `dry --changed`; `--tag <t>` appends configured acceptance and exports
`SWARM_ACCEPTANCE_TAG=<t>`. In swarm mode (`SWARM_SWARM_MODE=1`) test workers flatten to one per gate.

`sf gate full` is the release gate: it runs once per integrated batch on the `swarm/<goal-id>` merge train (via `sf integrate train`), or standalone before the
operator's final integration to `main` — never inside the per-task hot loop:

```sh
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate full
```

`full` runs lint, format_check, coverage once, LCOV, strict-changed CRAP, DRY, acceptance, and property when configured. It returns the underlying tool's exit
code unchanged. Specific exits:

| Exit | Meaning | Action |
|---|---|---|
| `0` | green | record the verdict |
| `1` | usage/config error, missing runnable timing leaf, or named step failure | fail with the `ERROR` / `EXPECTED` / `NEXT` header; precheck errors run nothing |
| `75` | no admission slot | no receipt written, nothing ran; wait and re-run |
| `124` | subprocess hit `gate_timeouts` | reject; receipt has `timed_out: true` |

Any other non-zero exit is the named step's failure: reject with its header. **The timing tier joins `full` by rule.** When a changed path matches a project
`timing_trigger_paths` entry (exact file or directory prefix, relative to the project root, matched against uncommitted changes in the gate tree) or
`--with-timing` is passed, `full` appends `unit_timing` and/or `acceptance_timing`. Read receipt fields `timing_required` and `timing_ran`:
`timing_required: true` with `timing_ran: false` is either a red earlier step (reject there) or an explicit `timing` gate in the same invocation that owns the
tier (accept if `timing.json` exists and passed). A matched trigger with no runnable timing leaf exits `1` before running anything. To exercise the wall-clock
proof alone, run `sf gate timing`; it expands `unit_timing` -> `acceptance_timing`,
writes `$SWARM_GATES_DIR/receipts/timing.json`, and never replaces release steps.

## Step 4 — Verdict

State the verdict in the report and write findings to `$SWARM_REPORTS_DIR/review-r<N>.md` (`review-r1.md` first audit, `review-r2.md`
after a reject and re-audit; never overwrite a closed round), one finding per line
with `path:line`. Raw gate output goes to `$SWARM_LOGS_DIR/verifier-<gate>.log`.

Receipts under `$SWARM_GATES_DIR/receipts/`: `verify-task.json` (per-task tier),
`full.json` (`tree_hash`, `narrowed`, `timed_out`, `workdir`, `timing_required`,
`timing_ran`), and `<gate>.json` per leaf including `timing.json`. A receipt whose
`tree_hash` no longer matches the tree is stale; re-run the gate instead of citing it.

- **Reject** on a toothless oracle, non-isolated test, boundary violation, missing scenario, sidecar leak, or non-green required gate. Every finding carries the
  exact test or module, `path:line`, and crisp fix. Cosmetic taste is not a reject.
- **Accept** when oracles hold, the graph points inward, and the relevant tier exits `0` on the current `tree_hash`: `verify-task` per task, `full` per
  integrated batch on `swarm/<goal-id>` (or standalone final branch).

Reject at most twice on the same defect. At that limit, stop and ask `planner-lead` to escalate the pattern to the operator.

## Board & Compute Coordination (Native `sf swarm`)

When bound natively to the builder's MVCC workbench (`sf swarm add --role verifier --wb <wb-id> --project <p>`):
- `permission_mode` is automatically enforced **`read-only`**, sharing the exact `SWARM_WORKDIR` and `SWARM_WB` with `<role_packet>` injected.
- **Compute Board:** check `<resource_board>` before heavy GPU/CPU verification runs; use `[REQ:gpu]` / `[REQ:cpu]` and `[RELEASE:gpu]` / `[RELEASE:cpu]` so you never contend with a running builder or benchmark.
- **Direct reject/accept loop:** bounce **reject** findings straight to `@<builder>` with exact `path:line` items (visible to `planner-lead` automatically; escalate to `@coordinator [blocked]` after two rejects on the same defect). On **accept**, post `@coordinator [done] VERDICT: accept` with receipt `tree_hash`, commands, exit `0`, and `$SWARM_REPORTS_DIR/review-r<N>.md`.

## Integration Is Not Mine

`sf integrate train` batches accepted workbench commits onto `swarm/<goal-id>` in its isolated integration worktree, gates each batch once, and bisects any
write-skew semantic regression. It never touches `main`. The verdict plus receipts
authorize the train and the operator's single final merge of `swarm/<goal-id>` into `main` with ordinary git.

## Done When

Every changed test has a named oracle and a named caught mutation; `sf arch check` exits `0` (plus `sf native arch` when the task touches C/C++); `sf gate
verify-task [--tag <t>]` exits `0` per task; `sf gate full` exits `0` per integrated batch on `swarm/<goal-id>` (or standalone on the final branch);
receipts match that tree's `tree_hash`; the sidecar audit is clean when applicable; and the verdict matches the findings exactly.
