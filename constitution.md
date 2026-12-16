# SwarmForge Lite Constitution

SwarmForge Lite is a deterministic engineering harness: pure Python 3.11+
stdlib tooling, explicit role boundaries, isolated writes, capped expensive
work, and proof over assertion. Roles produce verified, surgical changes; the
operator owns git history and the final merge to `main`.

## Cold-Start Reading Order

Cold start anchors at `<PACK>/README.md` and this file (`constitution.md`) with
zero dependency on the target repository's `AGENTS.md`. Read in order before
acting:

1. `constitution/articles/` — `engineering.md`, then `workflow.md`, then
   `communication.md`.
2. `PROJECT.md` — optional target context: `<PROJECT>/PROJECT.md` in In-Repo
   Mode, or `<PACK>/PROJECT.md` / `<sidecar_root>/PROJECT.md` if present in
   Sidecar Vault Mode; never require it inside a collaborative target repo.
3. `protocol/` — `README.md` for the role pipeline, order rules, and gates, then
   the role card (or `python3 tools/sf.py brief <role> --wb <wb-id>`).
4. `config/pack.local.json` — the live project wiring. A tracked legacy
   `config/pack.json` exists only as a read-only fallback and is never edited.

## Path Resolution

`$PACK` is the directory containing this file. Project selection comes from
`PACK_PROJECT` or git identity, and config resolution follows `SWARM_CONFIG` ->
`config/pack.local.json` -> read-only legacy fallback, with project-root
`.swarmforge.json` layered beneath local config. Tool commands live in
`tools/README.md`.

## Core Stance

- Isolate writes per worker; never let two roles share a mutable checkout.
- Cap expensive work with a real admission pool; adapt pool size to the machine.
- Verify with named gates and real receipts, including exact commands and exit
  codes.
- Keep scope surgical: touch only assigned `write_scope` / `test_scope`.
- Prefer clean architecture and small pure increments over speculative rewrites.
