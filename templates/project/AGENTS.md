# Our Workshop Map & Cold Start

Build work in this workspace runs on our slick role-based pack at `{{PACK_REL}}/`!

First thing I do is jump into `{{PACK_REL}}/README.md` → Cold Start and follow the read order: `CHARTER.md` → `PROJECT.md` → `MILESTONES.md` → `TASKBOARD.md` → constitution → my role → config → tools.

`PROJECT.md` (tracked in this repo) is the ground-truth environment and architecture record for `{{PROJECT_NAME}}`; `{{PACK_REL}}/config/pack.local.json` holds machine-local wiring.

## Where the Live Code Lives

- **Project key:** `{{PROJECT_NAME}}` (run `PACK_PROJECT={{PROJECT_NAME}} python3 {{PACK_REL}}/tools/sf.py doctor` to verify readiness).
- **Specs & design first:** Structural specs live in `docs/specs/NN-*.md`; design models live in `design/`; behavioral specs live in `*.feature`.
- **Frozen contracts:** Read-only during feature work (see `PROJECT.md` for exact frozen paths).
- **Linting & gates:** Run quality checks through `PACK_PROJECT={{PROJECT_NAME}} SWARM_WB=<wb-id> python3 {{PACK_REL}}/tools/sf.py gate <gate...>` — the slot pool throttles heavy builds/tests to host capacity automatically.
- **Parallel isolation & claims:** Check `TASKBOARD.md` and `sf board status` before claiming work (`sf board claim <goal-id> <task-id> --owner <agent> --wb`). Default `isolation_mode` is `shared` (disjoint `write_scope` + `$SWARM_WB`); opt-in `isolation_mode: "worktree"` is managed strictly by `sf wb` and landed via `sf wb land <wb-id>` (never run ad-hoc manual worktree commands).
- **Operator owns git history:** Never run commits, amends, stashes, or pushes unless explicitly asked.
- **Wishlist scratchpad:** `WISHLIST.md` holds raw ideas only — never build from it until promoted to a Swarm Board task.

## Laser-Fast Searching (Probe First, Never Blind-Sweep!)

Blind recursive sweeps over giant trees are slow — real speed wizards aim before firing!

Always name the target path first using codegraph explore, glob, or grep with an explicit path, and widen only on a miss.
Skip noise, caches, and generated trees automatically: `node_modules`, `.git`, `.pytest_cache`, `.ruff_cache`, `.hypothesis`, `.codegraph`, `dist/`, `build/`, `tmp/wb/`, `__pycache__/`.

<!-- CODEGRAPH_START -->

CodeGraph (My Built-In X-Ray Vision!)

Whenever a repo has a `.codegraph/` directory at its root, I grab CodeGraph FIRST—before grep, find, or opening files by hand—to map symbols and call paths in one lightning shot:

MCP tool (when available): `codegraph_explore` answers most code questions in a single call—handing back the relevant symbols' verbatim source plus the exact call paths between them, including dynamic-dispatch hops that grep misses! Name a file or symbol in the query to pull its current line-numbered source. If it's listed as deferred, load it by name via tool search.
Shell (always works): `codegraph explore "<symbol names or question>"` gives the exact same X-ray output.

If there's no `.codegraph/` directory, I skip CodeGraph cleanly—indexing is always my friend's call!
<!-- CODEGRAPH_END -->
