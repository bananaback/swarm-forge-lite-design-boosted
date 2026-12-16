# Engineering Craft
Write code that is small, explicit, testable, and mechanically sympathetic.
Prefer the simplest design that satisfies the current behavior.

## Design Rules (Uncle Bob Clean Architecture)
- **Dependency Rule:** pure `core` code never depends on outer `shell`,
  frameworks, or I/O.
- **ADP (Acyclic Dependencies Principle):** no module, package, or class cycles.
- **SDP (Stable Dependencies Principle):** depend in the direction of stability.
- **SAP (Stable Abstractions Principle):** keep abstractness and instability
  balanced near the Main Sequence.
- **Thin adapters:** adapters translate; they never re-derive domain rules.
  Keep pure logic behind tiny adapters so GUIs, hardware, and network stay out
  of the core. Separate tests from helpers and keep data-oriented so
  special-case branches do not multiply.

## TDD: Red, Green, Sculpt in One Context
- Write the failing test first and observe it fail for the exact missing
  behavior, not an import or typo. Then write the minimal clean production code
  that turns it green.
- Sculpt in the same context while the reasons are still hot: complexity and
  duplication checks, property tests, and cleanup belong to the author. Editing,
  sculpting, and verification stay in one role context for locality of
  reference.
- Keep unit tests fast. A gate that is slow is a gate nobody runs.

## Gherkin Acceptance Pipeline
- Gherkin is behavioral truth. Pure stdlib tools live under `tools/aps/` and run
  through `python3 tools/sf.py spec check` (or `PYTHONPATH=tools python3 -m aps`
  from the pack root).
- Flow: `sf spec check` validates structural specs and parses `.feature` files
  into JSON IR -> project acceptance generator -> generated tests -> the
  project's acceptance gate.
- Acceptance works in both modes: In-Repo Mode keeps specs and features in the
  project checkout; Sidecar Vault Mode keeps them under `sidecar_root` while the
  runner runs against the target worktree.
- Never hand-edit generated acceptance files. Gherkin and language mutation
  tooling are out of scope for this pack.

## Tiered Verification
- **`fast`:** in-loop gate for lint, format check, smart-selected unit tests,
  changed complexity, and changed duplication.
- **`verify-task [--tag <t>]`:** per-task pre-commit tier: `lint`,
  `format_check`, smart-selected `unit`, `crap --changed`, `dry --changed`, and
  configured `acceptance` when a tag is supplied.
- **`full`:** release tier run once per integrated batch on `swarm/<goal-id>` or
  standalone for a final branch; adds coverage, LCOV, strict-changed complexity,
  duplication, acceptance, and configured property tests.
- **`timing`:** additive wall-clock tier (`unit_timing`, `acceptance_timing`)
  that writes `timing.json`; it never replaces a release gate.
- Use configured gate names via `sf gate <name>`; never invent proxy scripts. A
  green result is exit `0` with a receipt; trust `tree_hash`, `narrowed`, and
  `timed_out` and re-run stale or narrowed results.

## Architecture Checks and Caching
- `sf arch check` parses ASTs once, reads the configured policy file, honours
  `SWARM_WORKDIR`, and enforces Dependency Rule, ADP, SDP, and SAP. A
  content-addressed per-file AST cache under `<PACK>/tmp/.cache/arch/` reuses
  hashed files across worktrees without stale reads; native C/C++ code uses the
  same discipline through `sf native arch`.

## Admission and Resources
- Gate subprocesses take weighted admission slots when enabled; summed gate
  weight is capped at `max_weight` and new holders are refused below
  `memory_floor_mb`.
- A gate that cannot get a slot exits `75` and is retried, never bypassed. A
  `124` means the configured timeout expired; fix the hang instead of raising
  the ceiling.
- `sf gate` respects per-agent test-worker budgets; under `SWARM_SWARM_MODE=1`
  per-agent test workers flatten to one per gate so parallelism lives at the
  agent level.

## Soft Local, Hard Boundary, Zero Ego (In-Repo Mode Only)
- `sf export-contract` writes the neutral repo-native contract: `AGENTS.md`,
  `Makefile`, pre-commit config, git hooks, `CODEOWNERS`, and optionally a
  dependency-free `scripts/quality_gate.py`. Never CI configuration.
- **Soft local:** a teammate runs `make check` without installing the pack.
  **Hard boundary:** `--strict-changed` with `--baseline` ratcheting means a
  touched function never regresses and a new one is never born above threshold.
  **Zero ego:** non-zero exits print `ERROR`, `CAUSE`, and `NEXT` naming the
  file, number, and next action, never the person or agent.
- In Sidecar Vault Mode this export is refused unless `--force` is passed.

## Guardrails
- Stay out of unrelated files and generated artifacts. Never hand-edit analysis
  manifests or reports. Format only what you touch and note pre-existing
  unformatted files.
- Catch the narrowest real exception; never use a bare `except:` or
  `BaseException`, and justify any broad `except Exception`.
- Check `tools/README.md` or `sf <command> --help` before an unfamiliar command.
