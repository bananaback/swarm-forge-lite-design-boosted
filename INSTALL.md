# Install

Drop this pack alongside (or inside) any project, then point an agent at this
single file (`@INSTALL.md`) to inspect the workspace, install missing dev tools,
create untracked local wiring (`config/pack.local.json`, `PROJECT.md`), and
prove `sf doctor` exits `0`. Part 2 covers human-only installs.

---

## Part 1 — Autonomous Agent Onboarding (One-File Entrypoint)

When the operator points you at this file to set up a project, execute Steps
1–6 end-to-end automatically. Pause **only once** at Step 2 to confirm decisions
and package installs before mutating the system or writing local wiring.

1. **Locate & Inspect.** Identify the target project root(s) in the workspace
   (ask once if multiple exist and the request did not name one), then run:

   ```sh
   python3 tools/sf.py install inspect --root <project-path>
   ```

   It scans the project layout, virtual environments, Python dev packages
   (`missing_python_tools`), and optional native C/C++/CUDA files (`has_native`)
   without writing any project or tracked pack file. If `has_native` is true,
   also run `python3 tools/sf.py native check` to inspect local compilers and
   analyzers.

2. **Ask Once (Single Confirmation Checkpoint).** Send **one** structured
   message containing:
   - the detected project root(s), `guess` defaults, and only `missing` keys (with
     your concrete recommendation for each);
   - whether `design_root` (`design/`) should live in the project repository or
     as a pack-relative fallback;
   - any missing Python dev packages (`missing_python_tools`) or missing native
     packages (`missing_native_tools`), paired with the exact install command
     targeting the project's virtual environment or OS package manager;
   - optional remote targets (host, user, container name, protected flag) if
     builds or profiling run on a remote machine;
   - any project constraints (protected branches, read-only mounts, test runner
     commands, linter configs).

3. **Install Approved Tooling.** Once the operator confirms, install only the
   approved missing dev packages into the selected virtual environment (and
   approved native tools on the host), then re-run `sf install inspect` (and
   `sf native check` if native) to confirm zero missing requirements.

4. **Dry-Run & Apply Untracked Local Wiring.** Write answers to gitignored
   `tmp/install-answers.json` (include `toolchains` / `remotes` if needed —
   never edit tracked `config/pack.json` and never clobber existing `design/`
   files), preview, and apply:

   ```sh
   python3 tools/sf.py install apply --answers tmp/install-answers.json --dry-run
   python3 tools/sf.py install apply --answers tmp/install-answers.json
   ```

   `apply` creates/updates untracked `config/pack.local.json`, seeds missing
   `design/{runtime,overlay,policy}.json` files, creates `tmp/<name>`, renders
   `PROJECT.md` from `PROJECT.md.example` (if missing), and verifies gitignore
   entries cover all local state.

5. **Populate `PROJECT.md` & Optional Workspace Pointer.** Complete untracked
   `PROJECT.md` with observed facts (host OS/arch, virtualenvs, source/doc/test
   trees, constraints, remotes) leaving zero template placeholders. If the
   workspace has a root agent instruction file and lacks a pointer yet, offer to
   add a short Cold Start pointer referencing `<pack>/README.md` → `constitution.md`
   → `PROJECT.md` → `config/pack.local.json`.

6. **Prove Health & Hand Over.** Run and verify all exit `0`:

   ```sh
   python3 tools/sf.py doctor --project <name>
   python3 tools/sf.py arch env
   git status --short
   ```

   Inside the pack, `git status --short` must stay empty after a clean install.
   Report what was installed and created, any non-blocking warnings, and finish
   with the standard warm-up sentences for Planner-Lead (and optional Frontier
   Consultant):

   - Planner-Lead: `"Hello orchestrator, read in order to warm up your context and tell me when you are ready."`
   - Optional Consultant: `"Hello consultant, read <pack>/protocol/consultant.md to warm up your context and tell me when you are ready."`

Never guess paths, never edit tracked `config/pack.json`, never overwrite
existing `design/` or `PROJECT.md` files, and never use git worktrees.

---

## Part 2 — for a human

```sh
git clone <remote> swarm-forge-lite
cd swarm-forge-lite
python3 tools/sf.py install inspect --root ../myproject
```

Read `tmp/install-brief.md`, save edited answers to `tmp/install-answers.json`,
and install any missing packages shown under `## Tooling & Environment`. Then:

```sh
python3 tools/sf.py install apply --answers tmp/install-answers.json --dry-run
python3 tools/sf.py install apply --answers tmp/install-answers.json
python3 tools/sf.py doctor --project <name>
```

Fill in untracked `PROJECT.md` with your host, toolchain, and constraint notes.
If `sf doctor` reports a `fail` row, fix the named key in
`config/pack.local.json` and re-run — it is safe to repeat.

---

## Part 3 — Selective Sync & Updates

To pull upstream improvements safely (or prepare local harness improvements to
push back) without overwriting local changes blindly, use `sf update`:

```sh
python3 tools/sf.py update check                  # fetch + list upstream commits by risk
python3 tools/sf.py update diff                   # inspect exact unified upstream diff
python3 tools/sf.py update trial                  # disposable test against live project config
python3 tools/sf.py update apply --yes            # clean fast-forward + rollback snapshot
python3 tools/sf.py update pick <paths...> --yes  # selective pull with backup under local/backups/
python3 tools/sf.py update upstream               # audit local ahead/dirty improvements to push back
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full selective-merge and
upstream contribution workflow.
