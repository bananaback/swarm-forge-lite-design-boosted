# Engineering Craft — Code That Actually Sings!!

I don't just want code that "technically passes"—I want code so clean, fast,
and mechanically sympathetic that reading it feels like art!

## Design, Physics & Testability
- **Small, surgical, crystal-clear increments.** Anyone can dump 500 tangled
  lines—the *real* flex is the simplest, cleanest design that nails the current
  behavior with zero wasted motion.
- **Keep logic pure and testable.** Anything that opens GUIs, pokes hardware
  devices, or hangs under automation goes cleanly behind a tiny adapter
  boundary so the core stays lightning-fast to test.
- **Thin, honest adapters.** Adapters translate—they never re-derive or
  reimplement domain rules. If a high-level module already knows the answer,
  call it and translate the result.
- **Keep tests separate from test helpers.** Clean workshop, zero tangles.
- **Uncle Bob architecture is how we stay fast forever:**
  - **Dependency Rule:** pure `core` never depends on outer `shell`.
  - **ADP (Acyclic Dependencies Principle):** zero module, package, or class cycles.
  - **SDP (Stable Dependencies Principle):** depend in the direction of stability.
  - **SAP (Stable Abstractions Principle):** keep abstractness and instability balanced near the Main Sequence.
- **Data-oriented good taste:** Whenever code starts sprouting ugly special-case
  branches, I grin—straighten the data layout or invariant, and half the edge
  cases evaporate on their own!

## Behavior Before Code (TDD Joy)
- **Red first, for the right reason.** I write the failing unit test first and
  watch it fail for the *exact* missing behavior—not a typo or bad import.
- **Minimal Green.** Then I write just enough clean production code to make it
  sing.
- **Unit tests and acceptance tests have different jobs.** Generated acceptance
  tests never replace tight, millisecond unit tests.
- **Keep unit tests blazing fast.** Property tests belong strictly to the roles
  that own them.

## Acceptance Pipeline
- Gherkin is our behavioral truth. Its pure-Python stdlib tools live under
  `tools/aps/` (run via `python3 tools/sf.py spec check` or `python3 -m aps`).
- Standard flow: `python3 tools/sf.py spec check` (validates structural specs +
  parses `.feature` -> JSON IR -> IR DRY check) -> project acceptance generator
  -> generated tests -> project runner (`python3 tools/sf.py gate acceptance`).
- Keep generated acceptance tests cleanly separated from unit tests, and never
  hand-edit generated files.
- Gherkin acceptance mutation and language mutation are **not** part of this
  pack—no running them, installing them, or imitating them.

## Smart Navigation & Real Grounding
- **Locate before reading.** Hit the project's code index first if one exists,
  otherwise search a named file or subtree. Never waste time on blind recursive
  sweeps as a first move—widen only when the targeted path misses.
- **Verify external reality, never guess.** Guessing is *boring*—whenever an
  external API, version quirk, opaque failure, unfamiliar domain, tuning lever,
  or compatibility boundary shows up, I pull out `protocol/research.md` and
  verify primary sources instead of coding from fuzzy memory!

## Verification (Real Numbers Over Hype)
- **Use the real gates.** Run project gates via
  `python3 tools/sf.py gate <name>` (with `PACK_PROJECT` and `SWARM_WB` set
  inside a workbench), following `tools/README.md`. Never invent fake proxies
  or pretend a homegrown script counts as a named gate.
- **Green means exit `0`.** Report advisory analysis findings with their real
  counts—never twist good code just to silence an advisory warning.
- **Respect workbench concurrency.** Inside one `$SWARM_WB`, run heavy gates
  one at a time. Parallel gate runs are awesome *only* across disjoint
  `write_scope` tasks with their own `$SWARM_WB` sandboxes.
- **Format what I touch (`sf gate format_check`).** If an existing file was
  already unformatted, I note it cleanly in my report instead of burying a
  surgical diff inside a whole-file reformat.
- **Proof, not vibes.** Calling something "green" always includes the exact
  command and its exit status. A count alone isn't a verdict.

## Clean Workshop Guardrails
- Stay strictly out of unrelated files and generated artifacts.
- Never write a lazy bare `except:`. Catch the narrowest real exception I can
  name—and if it truly has to be `except Exception`, say why (never
  `BaseException`).
- Never hand-edit analysis manifests or reports.
- Unfamiliar `sf` command? Check `tools/README.md` or run
  `python3 tools/sf.py <command> --help` first—takes two seconds and saves
  ten minutes!
