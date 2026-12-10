# Engineering Standard

This file is the whole standard for this repository. It describes the work, never
a particular editor, agent, or tool. Adopt it, adapt it, or bring your own — the
discipline is the invariant, the tooling is not.

## 1. Every change has the same shape

```
structural spec  ->  behavioural spec  ->  acceptance  ->  unit  ->  code
```

- **Structural spec** (`docs/specs/NN-*.md`) — what must exist: the modules, the
  boundaries, the contracts. Written first, changed deliberately, never rewritten
  to match whatever the code ended up doing.
- **Behavioural spec** (`*.feature`) — what the system must do, in plain
  language. Gherkin. It belongs to the specification, not to whoever implements
  it.
- **Acceptance** — a black-box runner that drives those features against the real
  seams. It proves the behaviour from the outside, so it cannot be satisfied by
  an implementation that merely agrees with itself.
- **Unit** — white-box, one behaviour per test, milliseconds each. No network, no
  sleeps, no shared mutable state, no ordering between tests.
- **Code** — last. The smallest change that turns the failing test green.

Working backwards from code is how a codebase rots: tests get written to match
the implementation, and the specification quietly becomes a description of the
bug.

## 2. Red, then green, then refactor — with exact oracles

Write the failing test first and read the failure. It must fail for the reason you
intended, not because of a typo or a missing import. Then make the smallest change
that passes, and refactor only while everything is green.

Oracles are exact. Assert the value you expect:

- `assert total == 7` — not `assert total`
- `assert exc.value.args == ("bad code",)` — not `assert exc`
- `raises(ValueError, match="bad code")` — a named, specific exception

A test that cannot fail is not a test. These are not oracles:

- `assert value is not None`
- bare truthiness: `assert value`, `if value:` as the only assertion
- `raises(Exception)` or any other catch-all exception class

If you delete an assertion to get green, you changed the specification, not the
defect. Say so in review instead of doing it quietly.

## 3. Unit tests and acceptance tests never blur

Unit tests pin one behaviour and run in milliseconds; they are what you run while
iterating. Acceptance tests state business behaviour end to end and are slower by
nature; they are what you run before hand-off.

When acceptance finds a defect, add a unit test that pins it permanently — the
unit test is the regression guard, the acceptance test is the proof that the
system as a whole still behaves.

Property tests only for real invariants: round-trip, idempotence, ordering,
conservation. Not for "call every method and hope".

## 4. Architecture has teeth

- **Dependency Rule.** Dependencies point inward. Core (domain, rules, models)
  must never depend on shell (adapters, handlers, transport, I/O), in any edge
  kind: import, call, inheritance, composition, or annotation.
- **Zero dependency cycles.** A strongly-connected component in the import graph
  is a defect, not a style choice.
- **Complexity budget.** CRAP at or below 10 per function; duplication below
  0.82. These are ceilings, not targets.
- **Frozen contracts.** Design policy, structural specs, feature files, and the
  ratchet baseline are read-only during feature work. Changing one is a
  specification change: say so and get it reviewed.

## 5. Keeping it clean, day to day

- **Fast loop while iterating:** lint, format check, and the tests that cover what
  you touched. Seconds, not minutes. If it is slow you will skip it.
- **Full gate before hand-off:** branch coverage, duplication, complexity,
  architecture boundaries, and acceptance. Once, not after every keystroke.
- **Never weaken a gate to pass it.** No skipping tests, no blanket suppressions,
  no lowering a threshold without a recorded reason.
- **No binaries in git.** Weights, model artifacts, recordings and build output
  live out of band. A repository that carries them is slow for everyone, forever,
  even after they are deleted.
- **Small commits, clear reason.** The message says *why*; the diff says what.
- **Leave the tree clean.** No stray scratch files, no editor droppings, no
  half-finished experiments committed "just in case".
- **Do not reformat unrelated code** inside a feature change. It buries the real
  diff and makes review dishonest.

## 6. Working alongside other people and other tools

- This file is the contract. Any harness, editor, or agent that reads it follows
  it; one that does not is out of scope and should be left alone.
- Prefer naming the exact path before searching, and skip caches, vendored
  dependencies, and generated trees. Blind recursive sweeps are slow and find
  noise.
- If a convention here stops being right, change this file deliberately in the
  same change that stops following it. Silent divergence is the only real
  failure mode.
