# Install

Drop this pack inside or alongside any workspace, then point an agent at `@INSTALL.md`. The pack ships **project-neutral** with **zero pre-configured projects** (never edit tracked legacy `config/pack.json`); everything it writes is gitignored local wiring (`config/pack.local.json`, `PROJECT.md`) plus optional project design/starter files. Part 2 covers manual CLI setup.

---

## Part 1 — Autonomous Agent Setup (One-File Entrypoint)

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

4. **Dry-Run & Apply Untracked Local Wiring (and Optional Starter Scaffold).** Write confirmed answers to gitignored `tmp/install-answers.json` (include `toolchains` / `remotes` when configured; pass `--scaffold` or `"scaffold": true` only for greenfield setups — it never overwrites existing files), preview, and apply:

   ```sh
   python3 tools/sf.py install apply --answers tmp/install-answers.json [--scaffold] --dry-run
   python3 tools/sf.py install apply --answers tmp/install-answers.json [--scaffold]
   ```

   `apply` creates/updates untracked `config/pack.local.json`, renders missing `design/{runtime,overlay,policy}.json` files, creates `tmp/<name>`, renders `PROJECT.md` from `PROJECT.md.example` (if missing), verifies `.gitignore`, and (with `--scaffold`) creates starter source, smoke test, and structural spec files.

5. **Populate `PROJECT.md` & Optional Workspace Pointer.** Fill any remaining environment facts in untracked `PROJECT.md` (host OS/arch, virtualenvs, source/doc/test trees, constraints, remotes) so zero template placeholders remain. For the tracked pair that belongs inside the project repository, run `python3 tools/sf.py init-docs` — it writes `AGENTS.md` and `PROJECT.md` there from `templates/project/` and never overwrites an existing file without `--force`. If the workspace root has an agent instruction file without a Cold Start pointer yet, offer to add a short pointer referencing `<pack>/README.md` → `constitution.md` → `PROJECT.md` → `config/pack.local.json`.

6. **Prove Health & Hand Over.** Run and verify all pass cleanly:

   ```sh
   python3 tools/sf.py doctor --project <name>
   python3 tools/sf.py arch env
   python3 tools/sf.py arch classes validate
   python3 tools/sf.py arch runtime validate
   python3 tools/sf.py arch docs validate
   git status --short
   ```

   Inside the pack, `git status --short` must stay empty after a clean install. Report what was created/installed and any non-blocking warnings, then hand over with the standard warm-up sentence:

   - Planner-Lead: `"Hello orchestrator, read in order to warm up your context and tell me when you are ready."`

Never guess paths, never edit tracked legacy `config/pack.json`, and never overwrite an existing `design/` or `PROJECT.md` file. Parallel work runs in ephemeral worktrees under `<PACK PARENT>/.wt-<wb-id>`, so the checkout you install into is never the tree an agent edits.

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

Fill in untracked `PROJECT.md` with your host, toolchain, and constraint notes. If `sf doctor` reports a `fail` row, fix the named key in `config/pack.local.json` and re-run — it is safe to repeat.

---

## Part 3 — Selective Sync & Updates

The pack is a plain git checkout, so syncing is git plus the gates. There is no separate updater to trust or to learn:

```sh
git fetch origin
git log --oneline --stat HEAD..@{u}    # what is incoming, and which files it touches
git diff HEAD..@{u}                    # read the exact change before taking it
git merge --ff-only @{u}               # clean fast-forward when the tree is clean
python3 tools/sf.py doctor             # must exit 0
python3 tools/sf.py gate full          # must exit 0
```

When local harness edits are worth keeping, commit them on a branch, rebase onto `@{u}`, and resolve the conflicts by hand — save a patch under `local/backups/<timestamp>/` first so the step is reversible. To push an improvement back upstream, `git status --short` and `git log @{u}..HEAD` list what you have, `python3 tools/sf.py selftest --coverage` must be green, and only tracked harness files are staged (never `config/pack.local.json`, `PROJECT.md`, `local/`, or `tmp/`).

See [CONTRIBUTING.md](CONTRIBUTING.md) for the invariants and the release procedure.
