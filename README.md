# SwarmForge Lite

A pure-Python 3.11+ stdlib, role-based engineering pipeline you drop into any
project. Zero daemons, **default worktree-free** (with opt-in managed worktrees),
zero third-party parser binaries, and resource-gated execution for 10–20+
parallel agents.

```text
operator
  <-> consultant (optional) -> Swarm Board (local/boards/<goal-id>/)
  -> planner-lead           plan, specs, .feature, wave dispatch
  -> coder                  red/green unit + acceptance + implementation
  -> test-reviewer          test verdict + mutation-honesty audit
  -> refactorer             coverage, property tests, CRAP <= 10, DRY < 0.82
  -> architect              Uncle Bob boundaries + terminal gate
  -> operator
```

## Warm-Up Sentences

Both modes use a single warm-up sentence — wake the agent, let it reply ready,
and give your request directly:

- **Planner-Lead:**
  > `"Hello orchestrator, read in order to warm up your context and tell me when you are ready."`
- **Optional Frontier Consultant** (manual, ToS-safe handoff via Swarm Board):
  > `"Hello consultant, read swarm-forge-lite/protocol/consultant.md to warm up your context and tell me when you are ready."`

## Cold Start

If you are an agent opening this pack for the first time:

1. Run `python3 tools/sf.py doctor`. Exit `0` means the install is sound; exit `1`
   names the blocking item and its remedy.
2. Read [constitution.md](constitution.md), then the three articles under
   `constitution/articles/`: [engineering.md](constitution/articles/engineering.md),
   [workflow.md](constitution/articles/workflow.md), and
   [communication.md](constitution/articles/communication.md).
3. Read repo-level `AGENTS.md` and `PROJECT.md` (tracked in the project repo via
   `sf init-docs`, or fall back to pack `PROJECT.md` created from
   [PROJECT.md.example](PROJECT.md.example)). Also read `CHARTER.md`,
   `MILESTONES.md`, `TASKBOARD.md` if present in the project repo.
4. Read [protocol/README.md](protocol/README.md) for the 5-role pipeline, order
   rules, and gates.
5. Read [protocol/planner-lead.md](protocol/planner-lead.md) to coordinate,
   [protocol/consultant.md](protocol/consultant.md) for optional frontier
   planning, or generate a task packet with `python3 tools/sf.py brief <role>
   --board <goal-id> --task <task-id>`.
6. Resolve project config from `config/pack.local.json` (with `SWARM_CONFIG`,
   project-root `.swarmforge.json` layering, and legacy `config/pack.json`
   fallback). Never edit tracked `config/pack.json`. Run `python3 tools/sf.py
   arch env` to verify selection.
7. Read [tools/README.md](tools/README.md) before running any command, and
   [tools/design/README.md](tools/design/README.md) when touching design specs or
   views.

## Install

Clone this pack beside or inside a project, then point an agent at `@INSTALL.md`
for autonomous one-file onboarding (inspects tree + tooling, asks once,
installs approved dev packages, writes untracked `config/pack.local.json` and
`PROJECT.md`, proves `sf doctor` exits `0`). Manual CLI path:

```sh
python3 tools/sf.py install inspect --root ../myproject
python3 tools/sf.py install apply --answers tmp/install-answers.json --dry-run
python3 tools/sf.py install apply --answers tmp/install-answers.json
```

`inspect` writes `tmp/install-brief.md` tagged `fact`, `guess`, or `missing`
alongside detected Python/native tooling; [INSTALL.md](INSTALL.md) covers both
the autonomous agent flow and the human-only path. `python3 tools/sf.py doctor`
proves the result.

## Update

Never a blind overwrite:

```sh
python3 tools/sf.py update check                  # read-only upstream + local state by risk
python3 tools/sf.py update diff [--risk <r>]      # unified diff against upstream
python3 tools/sf.py update trial                  # disposable upstream test against live config
python3 tools/sf.py update pick <paths...> --yes  # selective pull (auto-backup in local/backups/)
python3 tools/sf.py update apply --yes            # clean fast-forward, migrations, gates
python3 tools/sf.py update upstream               # audit local changes ready to push upstream
python3 tools/sf.py update rollback               # restore prior commit and harness state
```

See [MIGRATIONS.md](MIGRATIONS.md) (`@MIGRATIONS.md`) for an autonomous guide to
upgrading an existing `main`-branch install to opt-in managed worktrees,
resource-gated gate execution, and tracked per-repo project docs.

## The Boundary

A pack holds separate layers of state and never mixes them:

| Kind | Home | Versioned | Lost if pack wiped |
|---|---|---|---|
| harness: constitution, protocol, tools, guides | the pack | yes | re-clone |
| workspace wiring: `config/pack.local.json`, optional `PROJECT.md` | the pack | no (gitignored) | cheap to recreate |
| Swarm Boards: `local/boards/<goal-id>/` | the pack | no (gitignored) | ephemeral hot plans (cleaned on sign-off) |
| project knowledge: `AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`, `WISHLIST.md`, `TASKBOARD.md`, `NN-*.md`, `.feature`, `design/` | the project repo | yes, by project | no |
| workbench & scratch: `tmp/wb/<wb-id>/`, `tmp/<project>/` | pack scratch | no (gitignored) | re-run gates |

Authored design data (`design/runtime.json`, `design/overlay.json`,
`design/policy.json`) belongs in the project repo; `architecture/` in the pack
is a read-only legacy fallback.

## Working With It

| You say | Flow |
|---|---|
| Warm up Planner-Lead | `planner-lead` checks `sf doctor`, asks whether to use **Frontier Consultant** or **direct planning**, and listens |
| "Use Frontier Consultant" | `planner-lead` prints the single consultant warm-up sentence and waits; consultant creates the hot board and hands back *"The plan is ready, execute."* |
| "Plan and execute directly" | `planner-lead` updates `NN-*.md` + `overlay.json` + `.feature` + hot board, pauses once for `"go"`, executes waves |
| Task finished → `"clean"` | `planner-lead` asks if further changes are needed or ready to clean up; on `"clean"`, runs `sf board clean <goal-id>` and `sf clean --all` |
| "Fix this one thing" | `coder` → `test-reviewer` → `architect` |
| "Clean this up" | `refactorer` → `architect` |
| "Show the design another way" | `planner-lead` (`sf arch` / `sf uml`) |
| "Commit" / "push" | operator owns git; roles never commit |

## Design Rules

1. **Default shared checkout + opt-in managed worktrees.** By default
   (`isolation_mode: "shared"`), wave parallelism runs on one checkout via
   strictly disjoint `write_scope` locks plus per-task `$SWARM_WB` sandboxes
   (`<PACK>/tmp/wb/<wb-id>/`). When `isolation_mode: "worktree"` is enabled in
   `config/pack.local.json`, `sf board claim --wb` creates managed worktrees
   with dependency symlinks and `sf wb land <wb-id>` applies verified work back
   to base cleanly without committing.
2. **Resource-gated parallel execution.** `sf gate` enforces host-tuned heavy
   and light execution slots (`tmp/.gate_slots/`) plus native thread and Node
   heap caps so 10–20 concurrent agents never thrash CPU or RAM.
3. **Tracked per-repo docs & cross-harness coordination.** `sf init-docs`
   bootstraps `AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`,
   `WISHLIST.md`, and `TASKBOARD.md` inside each project repo so every harness
   boots in order and avoids stepping on active claims.
2. **Pure stdlib Python 3.11+ core.** Gherkin APS, CRAP, DRY, Clean
   Architecture scanning, Swarm Board, workbenches, and `sf` CLI run with zero
   external parser binaries.
3. **Structural vs behavioral separation.** Structural `NN-*.md` specs hold the
   six structural sections only; behavioral intent lives in Swarm Board
   `PLAN.md` + `tasks/*.json` + `*.feature`.
4. **Quality gated by names, not tools.** Roles invoke `sf gate <name>`
   (`lint`, `format_check`, `unit`, `acceptance`, `coverage`, `lcov`, `dry`,
   `crap`); projects configure commands and toolchains in `config/pack.local.json`
   or `.swarmforge.json`.
5. **Match ceremony to change.** One-line fixes skip planning/specs; test edits
   always pass through `test-reviewer`.

## Layout

```text
constitution.md              entry point
constitution/articles/       engineering, workflow, communication
PROJECT.md.example           template for local gitignored PROJECT.md
protocol/README.md           5-role pipeline, consultant path, gates
protocol/planner-lead.md     merged orchestrator + designer + specifier
protocol/consultant.md       optional Frontier Consultant planning card
protocol/native-plugin.md    optional C/C++/GPU plugin & soak playbook
protocol/research.md         optional research-first playbook (epistemic grounding & primary verification)
protocol/<role>.md           coder, test-reviewer, refactorer, architect
templates/project/           tracked per-repo doc templates (AGENTS, PROJECT, CHARTER, MILESTONES, WISHLIST, TASKBOARD)
MIGRATIONS.md                autonomous upgrade guide from main-branch installs
config/pack.example.json     config template (live wiring: config/pack.local.json)
config/pack.schema.json      config schema
INSTALL.md                   agent and human install paths
CONTRIBUTING.md              invariants and release process
examples/design/             skeletons for a project's design folder
tools/sf.py                  unified CLI (doctor, gate, spec, arch, uml, board, wb, brief, native, remote, clean, install, init-docs, update, selftest)
tools/init_docs.py           bootstrap tracked per-repo project docs
tools/shared/gatepool.py     host-tuned heavy/light gate slot pool and thread/heap caps
tools/README.md              exact CLI commands and threshold contracts
tools/design/README.md       spec shape and design surface
tools/native/                optional C/C++/GPU static audit, parsers, ABI, soak
tools/remote.py              optional SSH/container remote probe & exec with protected guard
tools/aps/                   pure-Python Gherkin parser and IR DRY checker
tools/arch/                  Uncle Bob scanner, metrics (Ca/Ce/I/A/D), Tarjan SCC, validator
tools/metrics/               pure-Python AST CRAP and DRY analyzers
tools/umlview/               zero-build interactive HTML UML viewer
```

## Hosts

There are no per-host adapters. The pack is Markdown plus stdlib Python tools:
any execution harness that reads files and runs commands uses
[protocol/planner-lead.md](protocol/planner-lead.md), and any optional frontier
harness can draft boards via [protocol/consultant.md](protocol/consultant.md)
with zero inter-harness calls.

## Troubleshooting

- `sf doctor` fails: the row names the path and config key; fix it in
  `config/pack.local.json` and re-run.
- `sf arch env` reports missing config: run `python3 tools/sf.py install inspect --root <project>` (or point an agent at `@INSTALL.md`), or set `SWARM_CONFIG`.
- Stale scratch or workbench state: run `python3 tools/sf.py clean` or
  `python3 tools/sf.py wb clean <wb-id>`.
- `sf update` refuses: dirty harness or diverged branch; `sf update check`
  lists the files.
