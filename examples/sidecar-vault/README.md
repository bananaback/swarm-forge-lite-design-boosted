# Sidecar Vault Canonical Template (`examples/sidecar-vault/`)

This tracked folder shows the exact structure and file formats expected inside a
gitignored sidecar vault at `<PACK>/local/vault/<project>/`. Agents MUST create
private project specs, designs, features, and local config at these paths — never
inside a shared/team application repository and never with invented filenames.

## Directory Map & Ownership

| Path inside `<PACK>/local/vault/<project>/` | Owner | Notes |
|---|---|---|
| `design/policy.json`, `overlay.json`, `runtime.json` | Tool scaffold (`sf vault init`) + `planner-lead` | Initialized from `examples/design/*.json` |
| `docs/specs/NN-<slug>.md` | `planner-lead` | Structural subsystem specs (`NN` = 2-digit subsystem number, e.g. `01-example-subsystem.md`) |
| `features/<topic>.feature` | `planner-lead` | Gherkin behaviors with `@<tag>` filters for `sf gate verify-task --tag <t>` |
| `acceptance/run_acceptance.py` | Tool scaffold (`sf vault init`) | Stdlib runner honoring `SWARM_WORKDIR`, `SWARM_SIDECAR_ROOT`, `SWARM_ACCEPTANCE_TAG`, `SWARM_WORKERS` |
| `PROJECT.md` | Operator / `planner-lead` | Optional private environment record when `<PROJECT>/PROJECT.md` belongs to the team (example: `PROJECT.example.md`) |
| `baseline.json` | Optional CRAP/DRY ratchet baseline | Referenced by `baseline_file` in `config/pack.local.json`; example: `baseline.example.json` |
| `sync.json` | **Tool-managed ONLY** (`sf vault sync --mark`) | Never hand-edit; tracks `last_synced_sha`, `repo_baseline_forbidden`, `last_ack`, `verified_checks` (see `sync.example.json`) |
| `.git/` | Private vault history | Created by `sf vault init <project> --git` so private specs stay versioned outside the app repo |

## Gitignored vs Tracked Boundary

- **Tracked in `<PACK>`:** `examples/pack.sidecar.example.json`, `examples/sidecar-vault/`, `examples/design/`, `config/pack.example.json`, `PROJECT.md.example`.
- **Gitignored in `<PACK>`:** `config/pack.local.json`, `PROJECT.md`, `local/`, `tmp/`.
- **App repo footprint (zero leak):** production code and ordinary unit tests only. Never create `design/`, `docs/specs/`, `tests/features/`, `AGENTS.md`, `PROJECT.md`, `.swarmforge.json`, or `*.feature` inside a sidecar-mode app checkout.
