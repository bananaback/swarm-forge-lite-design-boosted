# Install

Drop this pack inside or alongside any workspace, then point an agent at `@INSTALL.md`. The pack ships **project-neutral** with **zero pre-configured projects** (never edit tracked legacy `config/pack.json`); everything it writes is gitignored local wiring (`config/pack.local.json`, `PROJECT.md`) plus optional project design/starter files. Part 2 covers manual CLI setup.

---

## Part 1 — Autonomous Agent Onboarding (One-File Entrypoint)

Never assume or search for any external project name outside this workspace. Inspect **only** the operator's target directory (default `..` when this pack was cloned inside a new or existing workspace folder), pause **once** at Step 2 for confirmation, then install, configure, and prove `sf doctor` exits `0`.

1. **Locate & Inspect Workspace.** Choose the target directory to wire (the parent workspace `..` when cloned inside a project folder, or a named project path), and run:

   ```sh
   python3 tools/sf.py install inspect --root <target-path> --json
   ```

   `inspect` skips the pack folder itself and classifies `workspace_mode` cleanly:
   - **`greenfield`** (brand-new / empty directory with no code yet): Do **not** stall saying "there is no project yet." Read `recommended_scaffold` from the inspect JSON / `tmp/install-brief.md` so you can offer concrete starter scaffolding (Step 2) alongside pointing at an existing repository instead.
   - **`multi_project`** (parent directory holds `sibling_projects` repos): List those detected `sibling_projects` and ask which project(s) to wire (or whether to scaffold a new sibling).
   - **`existing`** (source/manifest already present): Summarize detected `fact`, `guess`, and `missing` fields, `venvs`, `missing_python_tools`, and `has_native`. If `has_native` is true, also run `python3 tools/sf.py native check` to probe local C/C++/CUDA compilers and analyzers.

2. **Ask Once (Single Confirmation Checkpoint).** Send **one** concise confirmation message tailored to `workspace_mode`:
   - For **`greenfield`**: propose the detected project name, confirm creating the minimal starter structure (`src/`, `tests/unit/`, `tests/features/`, `docs/specs/01-core.md`, `pyproject.toml`, `design/`), whether to initialize git + a local `.venv` and install core dev packages (`missing_python_tools`), or ask if they want to wire an existing repository path instead.
   - For **`multi_project` / `existing`**: confirm project name(s) and `missing` keys, whether `design_root` (`design/`) lives inside the project repository (recommended), any missing Python dev packages or missing native C/C++/CUDA tools paired with exact install commands targeting the selected virtualenv or OS package manager, optional remote hosts/containers (`remotes`), and project constraints.

3. **Prepare Environment & Approved Tooling.** Once the operator confirms:
   - On greenfield, initialize `.venv` (and git repo if requested) before installing approved Python dev packages; on existing repos, install only approved packages into the chosen environment.
   - Re-run `python3 tools/sf.py install inspect --root <target-path>` (and `sf native check` if native) to confirm zero unintended missing requirements.

4. **Dry-Run & Apply Untracked Local Wiring (and Optional Starter Scaffold / Project Docs).** Write confirmed answers to gitignored `tmp/install-answers.json` (include `toolchains` / `remotes` when configured; pass `--scaffold` or `"scaffold": true` only for greenfield setups — it never overwrites existing files, and pass `--init-docs` to bootstrap tracked per-repo workflow docs), preview, and apply:

   ```sh
   python3 tools/sf.py install apply --answers tmp/install-answers.json [--scaffold] [--init-docs] --dry-run
   python3 tools/sf.py install apply --answers tmp/install-answers.json [--scaffold] [--init-docs]
   ```

   `apply` creates/updates untracked `config/pack.local.json`, renders missing `design/{runtime,overlay,policy}.json` files, creates `tmp/<name>`, renders `PROJECT.md` from `PROJECT.md.example` (if missing), verifies `.gitignore`, and (with `--scaffold` or `--init-docs`) creates tracked per-repo `AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`, `WISHLIST.md`, and `TASKBOARD.md` inside the project repo.

5. **Populate Tracked Project Docs (`AGENTS.md`, `PROJECT.md`).** Fill any remaining environment facts in `<PROJECT>/PROJECT.md` (or untracked `<PACK>/PROJECT.md` if read-only) so zero template placeholders remain — keeping `AGENTS.md` and `PROJECT.md` inside each repository rather than in an untracked workspace root. For existing `main`-branch installs upgrading to opt-in managed worktrees and per-repo docs, see [MIGRATIONS.md](MIGRATIONS.md).

6. **Prove Health & Hand Over.** Run and verify all pass cleanly:

   ```sh
   python3 tools/sf.py doctor --project <name>
   python3 tools/sf.py arch env
   python3 tools/sf.py arch classes validate
   python3 tools/sf.py arch runtime validate
   python3 tools/sf.py arch docs validate
   git status --short
   ```

   Inside the pack, `git status --short` must stay empty after a clean install. Report what was created/installed, any non-blocking warnings, and finish with the standard warm-up sentences:

   - Planner-Lead: `"Hello orchestrator, read in order to warm up your context and tell me when you are ready."`
   - Optional Consultant: `"Hello consultant, read <pack>/protocol/consultant.md to warm up your context and tell me when you are ready."`

Never guess paths, never edit tracked legacy `config/pack.json`, never overwrite existing `design/` or `PROJECT.md` files, and never run ad-hoc manual worktrees (use default `shared` or opt-in managed `isolation_mode: "worktree"` via `sf wb`).

---

## Part 2 — for a human

```sh
git clone <remote> swarm-forge-lite
cd swarm-forge-lite
python3 tools/sf.py install inspect --root ../myproject
```

Read `tmp/install-brief.md`, save edited answers to `tmp/install-answers.json`, and install any missing packages shown under `## Tooling & Environment`. Then:

```sh
python3 tools/sf.py install apply --answers tmp/install-answers.json --dry-run   # add --scaffold for an empty folder
python3 tools/sf.py install apply --answers tmp/install-answers.json [--scaffold]
python3 tools/sf.py doctor --project <name>
```

Then run `python3 tools/sf.py init-docs --project <name>` to bootstrap tracked per-repo `AGENTS.md`, `PROJECT.md`, `CHARTER.md`, `MILESTONES.md`, `WISHLIST.md`, and `TASKBOARD.md` (or fill in untracked `<PACK>/PROJECT.md` for read-only targets). If `sf doctor` reports a `fail` row, fix the named key in `config/pack.local.json` and re-run — it is safe to repeat.

---

## Part 3 — Selective Sync & Updates

To pull upstream improvements safely (or prepare local harness improvements to push back) without overwriting local changes blindly, use `sf update`:

```sh
python3 tools/sf.py update check                  # fetch + list upstream commits by risk
python3 tools/sf.py update diff                   # inspect exact unified upstream diff
python3 tools/sf.py update trial                  # disposable test against live project config
python3 tools/sf.py update apply --yes            # clean fast-forward + rollback snapshot
python3 tools/sf.py update pick <paths...> --yes  # selective pull with backup under local/backups/
python3 tools/sf.py update upstream               # audit local ahead/dirty improvements to push back
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full selective-merge and upstream contribution workflow.
