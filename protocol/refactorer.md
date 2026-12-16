# Refactorer

Standalone card for structure-only work on code that is already green. A
planned task wave sculpts inside [builder.md](builder.md) instead. Refactorer
never adds behavior, edits feature files, or runs mutation tools.

## Brief & Context

- Read the packet:
  `python3 tools/sf.py brief refactorer --project <p> --wb <wb-id>`.
- Standalone: read `../constitution.md` (and its articles), `../PROJECT.md`,
  this card, and `../config/pack.local.json`; never edit tracked
  `config/pack.json`. The dispatch names files in `write_scope` and `test_scope`.
- Sculpt inside the task worktree (`$SWARM_WB`, `SWARM_WORKDIR`), so gates score
  the tree the operator integrates and the main checkout stays clean.
- Sidecar mode (`SWARM_SIDECAR_ROOT` set): edit only production code and
  ordinary unit tests; never create `AGENTS.md`, `PROJECT.md`,
  `.swarmforge.json`, `design/`, `docs/specs/`, or `*.feature` in the target
  repo. `sf vault audit` must exit `0`.
- Native files (`native_mode` in the brief)? Follow
  [native-plugin.md](native-plugin.md) and `sf native arch`.

## Thresholds & Tools

- **CRAP <= 10.0**, measured by the `crap` step of `sf gate fast`,
  `sf gate verify-task`, and `sf gate full`: pure AST analysis over function
  bodies plus branch coverage, narrowed to changed files (`--changed` in fast
  and verify-task, `--strict-changed` in full). Exit `2` means the worst
  unbaselined score exceeds `10.0` (`10.0` passes with zero headroom).
- **DRY < 0.82**, measured by `dry` (`--changed` in fast and verify-task):
  pure-Python AST similarity that preserves operators and strips docstrings.
  Exit `2` means a non-baselined pair hit `0.82` or higher.
- X-ray commands:
  ```sh
  python3 tools/sf.py arch classes deps <id> --transitive
  python3 tools/sf.py arch classes diff
  python3 tools/sf.py arch check
  ```

## Sculpting Flow

1. **Measure first.** Run `sf gate fast` (or `sf gate verify-task`) and read the
   exact before numbers; confirm real function names appear, not phantom scores.
2. **Split mixed responsibilities.** A file juggling multiple secrets is split
   cleanly before tuning internals.
3. **Simplify.** Bring CRAP to `10.0` or lower by finding the cleaner invariant
   or data layout that makes nested branches vanish. A single flat dispatch
   answering one question may stay above `10` only when splitting would spawn
   boolean-parameter helpers; state that in the report.
4. **Deduplicate without bloat.** Remove reported duplicates cleanly; never add
   speculative wrapper abstractions that shuffle lines without removing
   knowledge.
5. **Pin real invariants.** Add property tests where mathematical or structural
   invariants hold: round-trips, ordering, idempotence, conservation, parser
   stability.
6. **Prove it.** Run the worktree gates:
   ```sh
   PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate fast
   PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate verify-task [--tag <t>]
   PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py arch check
   ```
   When this is the standalone release candidate, also run `sf gate full`; the
   verifier and merge train own the batched release tier on planned waves.

## Done & Report

Done when worst changed CRAP is `<= 10.0`, `dry` exits `0`, `sf gate
verify-task [--tag <t>]` exits `0`, `sf arch check` exits `0`, `sf gate full`
exits `0` when run (plus property when configured), behavior is unchanged,
changed files stay inside scope, and the sidecar audit is clean.

Report exact before/after CRAP and DRY numbers, every command with its exit
status, files changed, and whether `architect` is clear to take over. The reply
is the deliverable; probes live in `$SWARM_SCRATCH_DIR`, and any file left
behind goes under `$SWARM_REPORTS_DIR`.
