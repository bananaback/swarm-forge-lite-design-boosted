# Install

SwarmForge Lite ships project-neutral. Place the pack inside or alongside a
workspace and drive setup through `sf` (`python3 tools/sf.py`). Install writes
only gitignored local wiring (`config/pack.local.json`, `PROJECT.md`, `tmp/`)
plus optional project or sidecar files; never edit the tracked legacy
`config/pack.json` (read-only fallback).
## Track A — In-Repo Mode (personal or harness-adopted repos)

Use this when `design/`, `docs/specs/`, and features may live inside the
project repository.

```sh
python3 tools/sf.py install inspect --root ../myproject --json
python3 tools/sf.py install apply --root ../myproject --name myproject --dry-run
python3 tools/sf.py install apply --root ../myproject --name myproject
python3 tools/sf.py init-docs --project myproject
python3 tools/sf.py doctor --project myproject
```
`inspect` writes `tmp/install-brief.md` with `workspace_mode` (`existing`,
`multi_project`, or `greenfield`), tooling, and missing fields. `apply` writes
untracked `config/pack.local.json` and `PROJECT.md`; add `--scaffold` only for a
greenfield folder. `init-docs` writes tracked `AGENTS.md` and `PROJECT.md`
(existing files are never overwritten without `--force`). If `doctor` reports a
`fail` row, fix the named key in `config/pack.local.json` and rerun.
## Track B — Sidecar Vault Mode (Zero-Leak)

Use this for shared or team repositories where zero SwarmForge files may ever
land in the application repo. The vault lives at `sidecar_root` (default
`<PACK>/local/vault/<project>`) and holds `design/`, `docs/specs/`, features,
policy, baseline, and sidecar acceptance state. **Zero files are written into
the target repo.**

```sh
python3 tools/sf.py install apply --root <repo> --name <p> --sidecar
python3 tools/sf.py vault init <p> --git
python3 tools/sf.py vault sync --mark
python3 tools/sf.py vault audit
python3 tools/sf.py doctor
```
`sf init-docs` and `sf export-contract` refuse to write into a sidecar-mode
repository without `--force`. `sf doctor`, `sf preflight`, and
`sf integrate commit-wb` mechanically fail on any leaked sidecar or feature
file in the app repo.
## Updating a sidecar vault from upstream changes

When teammates push upstream changes, sync the vault before dispatching work:

```sh
python3 tools/sf.py vault sync --fetch
```

Inspect the affected specs, features, and tests that `vault sync` reports,
update the vault files, then record the reviewed state and re-check:

```sh
python3 tools/sf.py vault sync --mark
python3 tools/sf.py vault audit
python3 tools/sf.py doctor
```
Pass `--strict` to treat unmarked drift as a failure. `vault audit` exits `1` on
any leak in tracked or untracked repo paths and `0` when clean.
## Adaptive concurrency

For large waves, let the pool size follow live machine capacity instead of a
fixed integer. In `config/pack.local.json`:

```json
{"concurrency": {"max_agents": "auto", "max_worktrees": 32},
 "admission": {"weighted": true, "memory_floor_mb": 1500}}
```
`sf capacity --json` reports the resulting `max_agents`, available slots, and
`limiting_factor`. With `weighted: true`, gates reserve weighted admission slots
and pause new holders when free memory drops below the floor.
