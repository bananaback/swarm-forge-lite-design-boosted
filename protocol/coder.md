# Coder

Standalone card for a targeted change with no structural redesign. A planned
task wave runs the merged [builder.md](builder.md) loop instead.

## Brief & Context

- Fetch the packet: `python3 tools/sf.py brief coder --project <p> --wb <wb-id>`.
- Standalone: read `../constitution.md` (and its articles), `../PROJECT.md`, this card, and `../config/pack.local.json`; never edit tracked
  `config/pack.json`. The dispatch names files in `write_scope` and `test_scope`.
- Work inside the task workbench (`$SWARM_WB`) and its ephemeral worktree
  (`SWARM_WORKDIR`), so gates run there and the main checkout stays untouched. Touch only `write_scope` and `test_scope`.
- Sidecar mode (`SWARM_SIDECAR_ROOT` set): write only production code and ordinary unit tests. Never create `AGENTS.md`, `PROJECT.md`,
  `.swarmforge.json`, `design/`, `docs/specs/`, or `*.feature` files in the target repo; `sf vault audit` must stay clean.
- Touching C/C++/GPU/media plugin files (`native_mode` in the brief)? Follow
  [native-plugin.md](native-plugin.md). Unverified external API facts? Read a
  `research.md` note or use [research.md](research.md) instead of guessing.

## Craft

- One statement per line; no dense call chains, nested conditional mazes, or gratuitous metaprogramming.
- Class names are nouns; method names are verbs. No noise words; name length matches scope.
- Tiny single-purpose functions; zero to two arguments, three is a smell, and a boolean flag argument is a smell.
- **Command or Query, never both (CQS).** Commands return nothing; queries mutate nothing.
- No `None` traps. Return an empty collection or special-case object, and raise a typed exception instead of magic error codes.
- **Law of Demeter:** tell, don't ask; never chain through another object's guts.
- No comment clutter or docstrings unless a load-bearing pragma or shebang.
  Never stamp design or record IDs into code; delete commented-out dead code.
- One policy in one place. Tests follow F.I.R.S.T., one concept per test, named for behavior, with exact oracles.
- Beck's rules in order: passes all tests, zero duplication, expresses intent, fewest elements. Leave every touched file cleaner than found.

## Flow

1. Read the brief, the `.feature` scenarios, and `config/pack.local.json`. Confirm files stay inside `write_scope` / `test_scope`.
2. If the acceptance pipeline is missing, build it cleanly: parser IR in,
   generated entrypoints, runner, and step handlers separated from unit tests.
   Prefer regex-capturing step handlers when step shapes differ only by example values.
3. **Red.** Write one focused unit test; confirm it fails for the intended behavioral reason, not an import error or typo.
4. **Green.** Write just enough clean, surgical code to pass it.
5. **Gate.** Run the fast gate inside the active worktree; a non-zero exit prints `ERROR` / `CAUSE` / `NEXT`, so act on `NEXT`.
   If the operator pinned a configuration constant and no behavior changed, skip
   Red/Green, make the exact edit, run affected tests, and state that path in the report.
6. The `test-reviewer` audits the tests and returns `path:line` findings; fix them cleanly.

## Verification Commands

```sh
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate fast
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate verify-task [--tag <t>]
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate unit
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate acceptance
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py spec check
PACK_PROJECT=<project> SWARM_WB=<wb-id> python3 $PACK/tools/sf.py gate lint format_check
```

## Done & Report

Done when the unit test failed for the right reason and now passes; `sf gate
fast` and `sf gate verify-task [--tag <t>]` exit `0`; configured `spec check`,
`unit`, `acceptance`, `lint`, and `format_check` exit `0`; sidecar audit is
clean; and no byte outside `write_scope` / `test_scope` was touched.

The reply is the deliverable: files changed, exact commands with exit statuses,
and the exact tests the `test-reviewer` should inspect next. Probes live in
`$SWARM_SCRATCH_DIR`; any file left behind belongs under `$SWARM_REPORTS_DIR`, never in the changed tree.
