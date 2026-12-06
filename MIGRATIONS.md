# Migrations — Upgrading `main`-Branch Installs to Managed Worktree Mode

Point an agent at `@MIGRATIONS.md` inside an existing `main`-branch SwarmForge Lite workspace to upgrade cleanly to **opt-in managed worktree isolation** (`isolation_mode: "worktree"`), **resource-gated gate execution**, **cross-board `TASKBOARD.md` scope locks**, and **tracked per-repo workflow docs** (`AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`, `WISHLIST.md`, `TASKBOARD.md`).

---

## Hard Safety Guardrails (Read First)

- **Never touch read-only or protected mounts.** Any project pointing at a live/stage tree, remote mount without local git ownership, or protected target stays in `isolation_mode: "shared"` and is never modified by migration.
- **Never edit tracked legacy `config/pack.json`.** All live config edits go strictly to untracked `config/pack.local.json` (or project `.swarmforge.json`).
- **Never switch, overwrite, or push the pack's `main` branch** unless the operator explicitly instructs a branch switch/pull.
- **Never run ad-hoc manual worktree commands or `git commit` / `git push`** — managed worktrees belong exclusively to `sf wb` and `sf board claim --wb`, and the operator owns git history.
- **Ask once before mutating:** Complete Step 1 (read-only audit) and pause **once** at Step 2 for operator confirmation before running Step 3.

---

## Part 1 — Autonomous Agent Migration (One-File Entrypoint)

### Step 1 — Read-Only Audit & Inventory

Inspect the current workspace without modifying any file:

1. **Pack state & baseline health:**
   ```sh
   git status --short && git branch --show-current
   python3 tools/sf.py doctor --json
   ```
   Record the `gate pool:` row (`logical_cpus`, `total_ram_gib`, default heavy/light slots) and any failing or warning checks.
2. **Project classification:** Read `config/pack.local.json` (or legacy fallback `config/pack.json` read-only) and inspect each configured `project_root`:
   - Is `project_root` a local writable git repository (`.git` present)? → candidate for opt-in `isolation_mode: "worktree"`.
   - Is it a non-git folder, SSH/remote mount, or read-only/live stage? → keep `isolation_mode: "shared"`.
   - Note any dependency directories to symlink instead of copying in opt-in worktree mode (`node_modules`, `.venv`, `venv`, `<gates_cwd>/node_modules`).
3. **Legacy workspace & repo doc inventory:**
   - Check for an untracked workspace-root `AGENTS.md` or untracked `<PACK>/PROJECT.md` holding project rules, frozen contracts, search rules, or environment facts that need to be migrated into each repo's tracked docs.
   - Check each project repo for existing `AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`, `WISHLIST.md`, `TASKBOARD.md`, as well as stale ad-hoc files (`TASK_BOARD.md`, `LEAD_PROMPT.md`, `LEAD_NOTES.md`, legacy `ops/` folders, or old boards under `local/boards/` and `tmp/wb/`).

### Step 2 — Single Confirmation Checkpoint

Present **one** concise migration plan table to the operator and wait for confirmation before editing anything:

1. **Per-project isolation & symlinks table:**
   - Project key, `project_root`, proposed `isolation_mode` (`"worktree"` opt-in for local git repos vs `"shared"` for non-git/remote/protected paths), and `worktree_symlinks` (if any).
2. **Concurrency & gate pool limits:**
   - Proposed `concurrency.max_agents` (e.g., `10`–`12` for parallel waves) and whether to keep host auto-tuned `gatepool` limits (`max_concurrent_heavy_gates`, `max_concurrent_light_gates`, `threads_per_gate`, `node_max_old_space_mb`, `nice_increment`).
3. **Per-repo tracked docs (`sf init-docs`):**
   - Which repos will receive `AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`, `WISHLIST.md`, `TASKBOARD.md` (existing files preserved; rules/contracts migrated from legacy root `AGENTS.md` and `<PACK>/PROJECT.md`).
4. **Cleanup list (explicit opt-in):**
   - Whether to delete any legacy workspace-root `AGENTS.md` *after* its rules are migrated, remove stale ad-hoc prompt/board files, and run `sf board clean` / `sf clean --all` on finished old boards.

### Step 3 — Apply Migration (After Operator Confirms)

1. **Update `config/pack.local.json`** (validate schema after editing):
   - Set `"isolation_mode": "worktree"` (and `"worktree_symlinks"` if needed) on each approved git-backed project; keep `"shared"` on non-git/remote/protected entries.
   - Set `"concurrency": { "max_agents": 10, "pytest_workers_per_agent": 2 }` (plus explicit `max_concurrent_heavy_gates` / `max_concurrent_light_gates` only if overriding host auto-tuning).
2. **Bootstrap & migrate per-repo tracked docs:**
   - Preview and bootstrap missing canonical docs per project:
     ```sh
     python3 tools/sf.py init-docs --project <project> --dry-run
     python3 tools/sf.py init-docs --project <project>
     ```
   - Migrate each project's architecture map, frozen contracts, gate commands, search rules, and code-index rules from any legacy workspace-root `AGENTS.md` and `<PACK>/PROJECT.md` into that repo's tracked `AGENTS.md` and `PROJECT.md` (following `templates/project/`).
   - Migrate any active ideas into `<PROJECT>/WISHLIST.md` (tagged `[raw]`) and roadmap status into `<PROJECT>/MILESTONES.md`.
   - Run `PACK_PROJECT=<project> python3 tools/sf.py board sync` to populate `<PROJECT>/TASKBOARD.md`.
3. **Prune approved legacy clutter:**
   - Only after verifying all rules/contracts are preserved in per-repo docs, delete the approved legacy workspace-root `AGENTS.md` and stale ad-hoc scratch/prompt files.
   - Clean finished legacy boards/workbenches via `python3 tools/sf.py board clean <goal-id>` and `python3 tools/sf.py clean --all` (never delete unfinished active boards unless explicitly confirmed with `--force`).

### Step 4 — Prove Health & Smoke-Test Opt-In Worktree Lifecycle

Run and verify every check exits `0` (report any documented deferred-spec warnings honestly without hiding them):

```sh
python3 tools/sf.py doctor --project <project>
PACK_PROJECT=<project> python3 tools/sf.py arch env
PACK_PROJECT=<project> python3 tools/sf.py spec check
PACK_PROJECT=<project> python3 tools/sf.py arch classes validate
```

For one opt-in `isolation_mode: "worktree"` project, run a non-destructive end-to-end workbench smoke test:

```sh
python3 tools/sf.py wb create migrate-smoke --project <project>
SWARM_WB=migrate-smoke PACK_PROJECT=<project> python3 tools/sf.py gate lint
python3 tools/sf.py wb land migrate-smoke --dry-run
python3 tools/sf.py wb clean migrate-smoke
```

Confirm `python3 tools/sf.py wb status` is clean and the pack's `git status --short` stays clean (only tracked harness files if updating the pack itself). Remind the operator to review and commit the new tracked docs inside each project repo.

---

## Part 2 — Human Quick Reference & Instant Rollback

### Manual 4-Command Upgrade (Single Repo)

```sh
python3 tools/sf.py init-docs --project <name> --dry-run
python3 tools/sf.py init-docs --project <name>
# Set "isolation_mode": "worktree" on <name> in config/pack.local.json
PACK_PROJECT=<name> python3 tools/sf.py board sync
python3 tools/sf.py doctor --project <name>
```

### Instant Rollback to Shared Checkout Mode

If you ever need to revert a project back to single-checkout mode:

1. Remove or change `"isolation_mode": "shared"` for that project in `config/pack.local.json`.
2. Land any finished managed worktree diffs first with `python3 tools/sf.py wb land <wb-id>`, then clean all workbenches with:
   ```sh
   python3 tools/sf.py wb clean --all
   ```
3. Verify `python3 tools/sf.py doctor --project <name>` exits `0`.
