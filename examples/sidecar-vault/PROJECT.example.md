# <project> — Sidecar Project Record

> Store this file inside `<PACK>/local/vault/<project>/PROJECT.md` (or `<PACK>/PROJECT.md`),
> never inside a shared target repository whose `PROJECT.md` / `AGENTS.md` belong to the team.

## Target Application

- Repository path: `<PROJECT>` (`../<project-dir>`)
- Detected mode (`sf install inspect --root <PROJECT> --json`): `sidecar`
- Primary language / runtime: `<python / native / versions>`
- Protected branches & remotes: `<branch names, promotion order, remote host if any>`

## Teammate Baseline & Drift Notes

- Files already tracked by teammates that match `sidecar_forbidden_paths` (captured in `sync.json -> repo_baseline_forbidden` on `sf vault sync --mark`): `<none or list>`
- Upstream doc/SDD paths watched via `sf vault sync --diff`: `<e.g., docs/, openapi.yaml>`
- Test & toolchain commands wired in `config/pack.local.json`: `<lint, format_check, unit, acceptance>`
