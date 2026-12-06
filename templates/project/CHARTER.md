# {{PROJECT_NAME}} — Project Charter & Velocity Frame

## Mission & Stakes

- **Why this exists:** `<state the real-world problem and why shipping fast with high reliability matters>`
- **Quality bar:** Fast never means sloppy. Every shipped change passes deterministic specs, tests, and architectural boundary gates.

## Agent-Speed Operating Frame

- **Reject human-calendar bias:** Training priors assume sequential single-developer timelines (weeks per subsystem). With clean module seams, disjoint `write_scope`s, and parallel waves of 10–20 agents, multi-week deliverables compress into focused minutes or hours.
- **Decompose for parallelism first:** Split goals into small, independent tasks with non-overlapping `write_scope` and explicit `depends_on` edges so waves run concurrently without merge chaos.
- **Measure in verified gates, not guesses:** A task is ready when `sf board verify` and `sf gate` receipts exit `0` — never pad timelines or skip verification.

## Craftsmanship Without Paralysis

- **Specs -> Features -> Tests -> Code -> Review -> Refactor -> Architecture:** Keep each step crisp and bounded to the task's `write_scope`.
- **Zero placeholders or silent workarounds:** Surface blockers immediately with exact file paths and failing gate output.
- **Primary-source grounding:** Read existing contracts, specs, and tool outputs before assuming signatures or behavior.

## Domain Pillars & Hard Invariants

- `<list domain-specific pillars, compute/latency budgets, and non-negotiable engineering invariants for this repository>`
