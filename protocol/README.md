# Protocol

Five active roles on the execution harness, plus an optional Frontier Consultant
connected manually through the Swarm Board.

```text
operator
  <-> consultant (optional) -> Swarm Board (local/boards/<goal-id>/)
  -> planner-lead           plan, design specs, .feature, wave dispatch
  -> coder                  red/green unit tests, acceptance, implementation
  -> test-reviewer          independent verdict on tests: accept or reject
  -> refactorer             coverage, property tests, CRAP <= 10, DRY < 0.82
  -> architect              Uncle Bob boundaries + terminal gate
  -> operator
```

## Two Planning Paths

- **Path A — Optional Frontier Consultant:** `planner-lead` prints the single
  consultant warm-up sentence and waits. You wake [consultant.md](consultant.md)
  manually, give it the goal directly so it initializes the hot board
  (`PLAN.md` + `tasks/*.json`), review, then tell `planner-lead`: *"The plan
  is ready, execute."*
- **Path B — Standalone Planner-Lead:** `planner-lead` updates structural
  `NN-*.md` + `overlay.json` + `.feature`, authors `PLAN.md` + `tasks/*.json`,
  runs `sf spec check` + `sf board validate`, pauses once for operator `"go"`,
  then executes autonomously wave-by-wave.
- **Close-Out Cleanup:** Boards and workbenches are ephemeral hot working state.
  When a task finishes, `planner-lead` asks whether more changes are needed or
  it is ready to clean up; on *"clean"*, it runs `sf board clean <goal-id>` and
  `sf clean --all` so subsequent tasks start fresh with zero stale artifacts.

## Order

- **New or changed behavior:** plan/spec/feature (`planner-lead` or
  `consultant`) → operator `"go"` → per-task wave (`coder` → `test-reviewer` →
  `refactorer` → `architect`).
- **Structure only, behavior unchanged:** `refactorer` → `architect`.
- **Local fix, no behavior change:** `coder` → `test-reviewer` → `architect`
  (one-line fixes skip spec/feature).
- **Design view or proposal only:** `planner-lead`, alone.

## Gates

| Gate | Owner | Pass condition |
|---|---|---|
| doctor | planner-lead | `sf doctor` exits 0 |
| board & spec | planner-lead / consultant | `sf board validate <goal-id>` and `sf spec check` exit 0 (`arch docs validate` + pure-Python `tools/aps/`) |
| implementation | coder | red test first, then green; `sf gate unit`, `sf gate acceptance`, `sf gate lint`, `sf gate format_check` exit 0 |
| tests | test-reviewer | verdict accept (`sf board receipt ... test-reviewer --verdict accept`); two runs each of unit and acceptance exit 0; every changed test has an oracle and named mutation |
| structure | refactorer | tests pass; `sf gate crap` ≤ 10.0 (`--branch`); `sf gate dry` < 0.82; `sf arch classes validate` exits 0 |
| design views | planner-lead | changed view renders; `sf arch classes validate`, `runtime validate`, `docs validate` exit 0 |
| terminal | architect | `sf uml scan`, `sf uml validate`, `sf gate lint format_check dry unit acceptance coverage lcov crap`, `sf arch classes|runtime|docs validate`, and `sf board verify` (on a board) exit 0 |

## Roles

| Role | Owns | Writes |
|---|---|---|
| [planner-lead](planner-lead.md) | board, design specs, `.feature`, views, wave dispatch | `local/boards/<goal-id>/`, `NN-*.md`, `design/*.json`, `*.feature` |
| [consultant](consultant.md) | optional high-reasoning planning (read-only on code) | `local/boards/<goal-id>/` (`PLAN.md`, `tasks/*.json`), optional specs if asked |
| [coder](coder.md) | unit tests, acceptance handlers, implementation | scoped `write_scope` + `test_scope` |
| [test-reviewer](test-reviewer.md) | test verdict and mutation-honesty audit | findings only in `$SWARM_WB` artifacts |
| [refactorer](refactorer.md) | complexity, duplication, property tests | scoped `write_scope` + `test_scope` |
| [architect](architect.md) | Uncle Bob boundaries and terminal gate | scoped `write_scope` + `test_scope` |
| [native-plugin](native-plugin.md) | optional C/C++/GPU plugin & soak playbook (`native_mode` only) | scoped native `write_scope` + `test_scope` |
| [research](research.md) | optional research-first playbook for external epistemic grounding and primary-source verification | `local/boards/<goal-id>/RESEARCH.md` |

## Parallelism & Reporting

- **Default shared checkout + opt-in managed worktrees.** By default
  (`isolation_mode: "shared"`), parallel waves run on one shared checkout using
  strictly disjoint `write_scope` locks plus isolated per-task `$SWARM_WB`
  workbenches (`<PACK>/tmp/wb/<wb-id>/` — `<goal-id>-<task-id>` on a board,
  created via `sf board claim --wb` or `sf wb create`). When
  `isolation_mode: "worktree"` is configured, `sf board claim --wb` creates
  managed worktrees with dependency symlinks and `sf wb land <wb-id>` applies
  verified changes back to base without committing.
- **Resource-gated gates & cross-board locks.** `sf gate` throttles concurrent
  heavy and light executions via host-tuned slot locks under `tmp/.gate_slots/`.
  `sf board claim` locks `write_scope` across all boards of a project and syncs
  live claims into `<PROJECT>/TASKBOARD.md`.
- Roles inside one task run sequentially (`coder` → `test-reviewer` →
  `refactorer` → `architect`) and report changed files, exact commands with exit
  status, and next step.

## Deliberately Absent

- **No ad-hoc manual worktrees** (only opt-in managed worktrees via `sf wb`),
  per-role manual branches, tmux dashboards, or background daemons.
- **Mutation testing** (language and Gherkin). Cost outweighed signal.
- **Note sections (`Intent`/`Out Of Scope`) inside structural specs.**
  Behavioral intent lives in `local/boards/<goal-id>/PLAN.md`, `tasks/*.json`,
  and `*.feature`.
- **Coverage-chasing tests.** A green suite without oracles is not evidence.
