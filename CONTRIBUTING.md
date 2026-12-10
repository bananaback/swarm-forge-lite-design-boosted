# Contributing

How to change this harness without breaking the installs that run it.

---

## Part 1 — for an agent changing the harness

An improvement made in one install is an upgrade for every install, so a change
here is a compatibility change, not a local edit.

### 1. The invariants

Each one has a test. If a change violates one, the suite fails — that is the
point, not an obstacle.

| # | Invariant | Enforced by |
|---|---|---|
| I1 | **Tier boundary.** Authored knowledge → project repo; workspace wiring → pack, untracked; generated output → pack scratch. | `tests/contract/test_tier_boundary.py` |
| I2 | **No project, host, or tool leaks** in the general tier (`README.md`, `constitution/`, `protocol/`, `INSTALL.md`, `CONTRIBUTING.md`, `tools/README.md`, `tools/design/README.md`). | `tests/contract/test_instruction_hygiene.py` |
| I3 | **Host neutrality & stdlib core.** No host API, no daemon, no per-host adapter; tools use Python stdlib only. Parallelism is local: ephemeral git worktrees under `<PACK PARENT>/.wt-<wb-id>` and `fcntl` admission slots, with integration left to the operator's git. Entry point is `protocol/planner-lead.md`. | `tests/contract/test_portability.py` |
| I4 | **Compatibility.** A change only adds or copies. A tracked state path is never deleted or renamed; deprecate for one release and keep the old key readable, so a pre-existing install still installs cleanly. | review + `tests/contract/test_packschema.py` |
| I5 | **Config hygiene.** `<PACK>` instead of a folder name, no absolute paths, schema-validated (`config/pack.local.json` + `.swarmforge.json`). | `pack.schema.json`, `test_config.py`, `test_schema.py` |
| I6 | **A contract test per behavior.** Every rule has a test that fails without the behavior. | review |
| I7 | **Records move together.** `VERSION` and `CHANGELOG.md` move together. | `tests/contract/test_release_consistency.py` |
| I8 | **Installability.** Every local file ships as `*.example`, and `install.py` can create it. | install fixture |
| I9 | **Determinism.** The same input renders byte-identically. | `tests/contract/test_design_surface.py` |
| I10 | **One gate to push.** `python3 tools/selftest.py --coverage` is green (90%+). | CI |

### 2. Classify the change first

| Class | Examples | Version | Same commit must carry |
|---|---|---|---|
| docs | wording, a paragraph in a role prompt | patch | nothing |
| capability | a new gate, a new config key with a default | minor | contract test, changelog, `*.example` update |
| layout | a path moves, a new local file, a rename | minor + deprecation | deprecation warning, changelog, both layouts green |
| breaking | removing an option, changing an exit code | major + operator approval | one release of deprecation, changelog `BREAKING CHANGE:` |

An agent never declares a change breaking on its own: it proposes it in the
report and the operator decides.

### 3. Procedure

1. Read this file and the contract rules for the area you touch.
2. Classify the change **before** writing code. Stop for the operator if it is
   layout or breaking.
3. Write the test first; name the wrong implementation it rejects.
4. Make the change in your own ephemeral worktree (`<PACK PARENT>/.wt-<wb-id>`,
   admitted by an `fcntl` slot); never edit tracked legacy `config/pack.json`
   for local wiring, and report the worktree to the operator instead of writing
   the main checkout or committing directly.
5. Run `python3 tools/selftest.py --coverage`. Red is not done.
6. Update `VERSION` and `CHANGELOG.md` as required.
7. Report: what changed, the class, each command and its exit status. Never run
   `git commit` or `git push` unless the operator explicitly asks.

### 4. When a change cannot avoid an invariant

Never relax a check to make a change fit. Instead:

1. keep the old key or path readable as a fallback, and teach `tools/install.py`
   to render the new one so a fresh install never sees the old shape;
2. keep the old path working for one release, with a deprecation note;
3. record it under **Deprecated** in `CHANGELOG.md`;
4. change the check in the same commit as the behavior, and say why the old
   check was wrong.

---

## Part 2 — for the operator

### Review checklist

- the change class is stated and matches the diff;
- no tracked state path is deleted or renamed;
- a new required file ships as `*.example`;
- the test fails without the change and names what it rejects;
- `VERSION` and `CHANGELOG.md` agree, and any deprecated key still reads;
- `python3 tools/selftest.py --coverage` is green;
- no project data, language tool leak, or host product appears in the diff.

### Release

1. bump `VERSION`;
2. add the `CHANGELOG.md` section under `## <VERSION> — YYYY-MM-DD`;
3. commit, tag `v<VERSION>`, push;
4. consumers sync with `git fetch origin` + `git merge --ff-only @{u}`, then
   run `sf doctor` and `sf gate full`.

### Rollback

Consumers never lose project data to an upgrade, so a rollback restores only the
harness: check out the previous tag (`git checkout v<previous>`) and run
`sf doctor`. The project's `design/` folder and specs stay untouched, because
they live in the project repo, not the harness.

### Selective Sync (Pulling & Pushing Improvements)

Never overwrite local harness work blindly or skip review when syncing across
project installs. There is no bespoke updater: the pack is a git checkout, and
the gates are the acceptance test for anything coming in.

- **Pulling selectively from upstream:**
  1. `git fetch origin`, then `git log --oneline --stat HEAD..@{u}` — read what is
     incoming and which of docs, tests, or behavior it touches.
  2. `git diff HEAD..@{u} -- <path>` — read the exact lines before taking them.
  3. Clean tree and fast-forwardable: `git merge --ff-only @{u}`. That is the
     whole upgrade, and every conflict is one git shows you plainly.
  4. Local harness edits worth keeping: commit them on a branch, rebase onto
     `@{u}`, and resolve conflicts by hand. Save a patch under
     `local/backups/<timestamp>/` before you replace anything, so the step is
     reversible.
  5. After any sync: `python3 tools/sf.py doctor` and
     `python3 tools/sf.py gate full` must both exit `0`.
- **Pushing improvements back upstream:**
  1. `git status --short` and `git log @{u}..HEAD` group your harness changes;
     confirm `VERSION` and `CHANGELOG.md` carry the bump.
  2. Run `python3 tools/selftest.py --coverage` (exits `0`, `>= 90%`, zero
     project/host leaks).
  3. Selectively stage tracked harness files only (never `config/pack.local.json`, `PROJECT.md`, `local/`, or `tmp/`) and commit/push on operator approval.
