# SwarmForge Lite Constitution

Read and obey `constitution/articles/` in this order:

1. `constitution/articles/engineering.md` — design, tests, tooling, verification.
2. `constitution/articles/workflow.md` — shared checkout, workbenches, commits, scratch files, failure.
3. `constitution/articles/communication.md` — dispatch, evidence, handoffs, operator gates.

Then read your role in `protocol/` (or load the task packet from
`python3 tools/sf.py brief <role> --board <goal-id> --task <task-id>`). A role
prompt may narrow these articles for its own ownership; it never widens them.

`$PACK` is the directory containing this file. Tool commands are in
`tools/README.md`; project paths resolve from `config/pack.local.json` (with
`SWARM_CONFIG`, project-root `.swarmforge.json`, and legacy `config/pack.json`
fallback).
