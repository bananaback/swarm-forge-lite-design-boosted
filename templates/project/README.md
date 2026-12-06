# Project Workflow Document Templates

Every project repository wired to SwarmForge Lite keeps these six tracked Markdown files at its root (or `project_docs_root`), bootstrapped via:

```sh
python3 tools/sf.py init-docs --project <project-name>
```

Never invent ad-hoc prompt/notes/board files (`LEAD_PROMPT.md`, `TASK_BOARD.md`, `ops/`, etc.). Use the canonical six files below:

| File | Role | Owner |
|---|---|---|
| `AGENTS.md` | Cold-start read order, repo layer rules, gate commands, code-index X-Ray, laser-fast search rules | Repo (tracked) |
| `PROJECT.md` | Ground-truth project/sub-project table, frozen contracts, architecture map, host/toolchain constraints | Repo (tracked) |
| `CHARTER.md` | Mission, agent-speed operating frame, craftsmanship rules, domain pillars & hard invariants | Repo (tracked) |
| `MILESTONES.md` | Milestone table (`M0`/`M1`/`M2`...) with status, scope, out-of-scope, and exit gates | Repo (tracked) |
| `WISHLIST.md` | Idea scratchpad (`[raw]` / `[promoted -> <goal-id>/<task-id>]` / `[dropped]`) — never built directly | Repo (tracked) |
| `TASKBOARD.md` | Cross-harness live registry auto-synced between `SWARMFORGE:TASKBOARD` markers by `sf board` | Auto-synced + Repo |
