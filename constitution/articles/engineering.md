# Engineering Rules

## Design And Testability

- Work in small, reviewable increments. Prefer the simplest design that
  supports the current behavior.
- Keep new behavior in testable modules. Put code that opens GUIs, touches
  devices, or hangs under automation behind small adapter boundaries.
- Adapters must not reimplement a domain question. If a high-level module
  already answers it, call that module and translate the result.
- Keep tests separate from test helpers.
- Preserve Uncle Bob boundaries: Dependency Rule (`core` never depends on
  `shell`), Acyclic Dependencies Principle (zero module/package/class cycles),
  Stable Dependencies Principle, and Stable Abstractions Principle.

## Behavior Before Code

- Write the failing test first, and make it fail for the intended reason.
- Then write only enough production code to pass it.
- Do not treat generated acceptance tests as a substitute for unit tests.
- Keep unit tests fast. Use property tests only where the role owns them.

## Acceptance Pipeline

- Gherkin is the behavioral specification. Its pure-Python stdlib tools live
  under `tools/aps/` (via `python3 tools/sf.py spec check` or `python3 -m aps`).
- Normal run: `python3 tools/sf.py spec check` (validates structural specs +
  parses `.feature` → JSON IR → IR DRY check) → project acceptance generator →
  generated tests → project runner (`python3 tools/sf.py gate acceptance`).
- Keep generated acceptance tests separate from unit tests, and never edit
  generated files by hand.
- Gherkin acceptance mutation and language mutation are **not part of this
  pack**. Do not run them, install them, or imitate them.

## Navigation

- Locate code before reading it: query the project's code index if one covers
  the tree, otherwise search a named file or subtree. A broad recursive sweep
  is never the first move.
- Widen only on a miss on the named path.
- For any external epistemic gap (unverified APIs, version differences,
  opaque upstream failures, unfamiliar domains, tuning levers, or compatibility
  boundaries), follow `protocol/research.md` to verify primary sources before
  acting on memory.

## Verification

- Run project gates via `python3 tools/sf.py gate <name>` (with `PACK_PROJECT`
  and `SWARM_WB` set when inside a workbench), following `tools/README.md`. Do
  not invent proxies or treat a homegrown script as one of the named gates.
- Clean means the command exits `0`. Advisory analysis findings are reported
  with their counts; do not edit code merely to silence advisory warnings.
- Inside a single workbench, run heavy gates one at a time. Concurrent gate runs
  are safe only across disjoint `write_scope` tasks with separate `$SWARM_WB`
  workbenches.
- Format the files you touch (`sf gate format_check`). If an existing file was
  unformatted, note it in your report rather than burying a small functional
  change inside a whole-file reformat.
- A claim of green requires the exact command and its exit status. A count is
  not a verdict.

## Guardrails

- Do not touch unrelated files or generated artifacts.
- Replace a bare `except:` with the narrowest exception you can name. If you
  cannot name one, use `except Exception` and say why; never `BaseException`.
- Do not edit analysis manifests or reports by hand.
- Before relying on an unfamiliar command, read `tools/README.md` or run
  `python3 tools/sf.py <command> --help`.
