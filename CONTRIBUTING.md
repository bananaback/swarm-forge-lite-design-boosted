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
| I3 | **Host neutrality & stdlib core.** No host API, no daemon, no per-host adapter; default worktree-free (with opt-in managed worktrees via `sf wb`); tools use Python stdlib only. Entry point is `protocol/planner-lead.md` (with optional `protocol/consultant.md`). | `tests/contract/test_portability.py` |
| I4 | **Compatibility.** A migration only adds or copies. A tracked state path is never deleted or renamed; deprecate for one release. | review + `test_update.py` |
| I5 | **Config hygiene.** `<PACK>` instead of a folder name, no absolute paths, schema-validated (`config/pack.local.json` + `.swarmforge.json`). | `pack.schema.json`, `test_config.py`, `test_schema.py` |
| I6 | **A contract test per behavior.** Every rule has a test that fails without the behavior. | review |
| I7 | **Records move together.** `VERSION`, `CHANGELOG.md`, and migrations move together. | `tests/contract/test_release_consistency.py` |
| I8 | **Installability.** Every local file ships as `*.example`, and `install.py` can create it. | install fixture |
| I9 | **Determinism.** The same input renders byte-identically. | `tests/contract/test_design_surface.py` |
| I10 | **One gate to push.** `python3 tools/selftest.py --coverage` is green (90%+). | CI |

### 2. Classify the change first

| Class | Examples | Version | Same commit must carry |
|---|---|---|---|
| docs | wording, a paragraph in a role prompt | patch | nothing |
| capability | a new gate, a new config key with a default | minor | contract test, changelog, `*.example` update |
| layout | a path moves, a new local file, a rename | minor + migration | migration, deprecation warning, changelog; both layouts green |
| breaking | removing an option, changing an exit code | major + operator approval | migration, one release of deprecation, changelog `BREAKING CHANGE:` |

An agent never declares a change breaking on its own: it proposes it in the
report and the operator decides.

### 3. Procedure

1. Read this file and the contract rules for the area you touch.
2. Classify the change **before** writing code. Stop for the operator if it is
   layout or breaking.
3. Write the test first; name the wrong implementation it rejects.
4. Make the change (never edit tracked legacy `config/pack.json` for local
   wiring, and never introduce git worktrees).
5. Run `python3 tools/selftest.py --coverage`. Red is not done.
6. Update `VERSION`, `CHANGELOG.md`, and migrations as required.
7. Report: what changed, the class, each command and its exit status. Never run
   `git commit` or `git push` unless the operator explicitly asks.

### 4. When a change cannot avoid an invariant

Never relax a check to make a change fit. Instead:

1. add a migration that moves state additively, with an `is_needed()` guard;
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
- `VERSION`, `CHANGELOG.md`, and any migration agree;
- `python3 tools/selftest.py --coverage` is green;
- no project data, language tool leak, or host product appears in the diff.

### Release

1. bump `VERSION`;
2. add the `CHANGELOG.md` section under `## <VERSION> — YYYY-MM-DD`;
3. commit, tag `v<VERSION>`, push;
4. consumers pull via `python3 tools/sf.py update check|trial|apply --yes`.

### Rollback

Consumers never lose project data to an upgrade, so a rollback restores only
the harness (`python3 tools/sf.py update rollback`, or checking out the previous
tag and running `sf doctor`). The project's `design/` folder and specs stay
untouched.

### Selective Sync (Pulling & Pushing Improvements)

Never overwrite local harness work blindly or skip review when syncing across
project installs:

- **Pulling selectively from upstream:**
  1. `python3 tools/sf.py update check` (lists incoming commits + dirty/ahead state).
  2. `python3 tools/sf.py update diff [--risk <docs|tests|behavior|migration>] [--path <p>]` (read exact incoming changes).
  3. `python3 tools/sf.py update trial` (runs upstream `doctor` + `arch validate` in a disposable isolated trial checkout against live config).
  4. If the branch is clean and fast-forwardable: `python3 tools/sf.py update apply --yes` (reversible via `rollback`).
  5. If local commits or edits exist and you want only specific improvements:
     - `python3 tools/sf.py update pick <paths...> --dry-run` (inspects `add`/`update`/`conflict-dirty` cleanly),
     - review or merge any conflicting local edits manually, then run `python3 tools/sf.py update pick <paths...> --yes` (every overwritten file is backed up automatically under `local/backups/<timestamp>/`).
- **Pushing improvements back upstream:**
  1. `python3 tools/sf.py update upstream` (groups local ahead/dirty/untracked harness changes by risk and flags missing `VERSION` / `CHANGELOG.md` bumps).
  2. Run `python3 tools/sf.py selftest --coverage` (exits `0`, `>= 90%`, zero project/host leaks).
  3. Selectively stage tracked harness files only (never `config/pack.local.json`, `PROJECT.md`, `local/`, or `tmp/`) and commit/push on operator approval.
