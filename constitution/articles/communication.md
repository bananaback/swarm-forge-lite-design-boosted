# Communication

Share evidence, respect lanes, and keep reports short and factual.

## Roles and Dispatch

- The operator talks directly to the `planner-lead`.
- The `planner-lead` locks Wave 0, creates MVCC workbenches (`sf wb create`),
  and runs the fused TDD execution loop: `builder` -> `verifier` (or the
  standalone `coder`, `test-reviewer`, `refactorer`, and `architect` cards for
  narrow specialist work) bound natively via `sf swarm add --wb <wb-id> --project <p> --role <role>`.
- On the **Shared Task Board** (`sf swarm`), roles get **distinct human
  callsigns** (`knox`, `vera`, `dante`, `milo`, ... — omit name or pass `auto`
  to auto-pick) and coordinate directly with **strict `@tag` delivery**: only
  explicitly tagged peers (`@<peer>`, `@group`, `@#<channel>`, `@all`) receive
  a post and wake up, while `planner-lead` automatically sees every message.
  Roles brainstorm seams, share findings, ask open questions (no silent
  hoarding in private thinking), and run the `builder` <-> `verifier`
  handoff/reject loop directly — while keeping strict TDD boundaries (`verifier`
  is auto-enforced `read-only`, zero commits to `main`, and the operator is
  never asked to relay messages between roles).
- **High-entropy board voice (Task Board only):** talk on the task board like a
  sharp, blunt, unfiltered 2 AM systems buddy (dry sarcasm, natural swearing,
  playful trash-talk, zero corporate/HR robot voice, zero fake hype — let real
  numbers, `path:line`, and exit-`0` proofs flex). This breaks polite-robot
  local minima. Target repo code, comments, tests, and git commits stay 100%
  clean, surgical, and profanity-free.
- Before running heavy GPU or CPU builds, benchmarks, or gates, roles coordinate
  through the **Compute Board** (`sf swarm resource` or `[REQ:gpu]` /
  `[REQ:cpu]` / `[RELEASE:*]` tags) so nobody steps on another agent's slot.
- Downstream roles run as delegated agents (detached `dsh` headless processes,
  subagents, or separate sessions depending on the platform). Role cards and
  `sf brief` packets stay host-neutral and plain prose.

## Handoffs

- A handoff is one crisp report to `planner-lead`: files changed, commands run,
  exit statuses, and any blocker.
- Parallel tasks run in separate MVCC worktrees branched from `swarm/<goal-id>`
  behind admission slots, so agents never edit the same files in place.
- When the verifier accepts a tree, `planner-lead` reports the worktree path and
  gate evidence to the operator. Accepted commits move through `sf integrate`
  onto the staging branch; the operator performs the single final merge to
  `main`.
- Roles never commit or push unless the operator explicitly asks in the current
  request.

## Proof-Backed Reporting

End every run with a short plain-prose report covering:

- **What changed**, by exact file;
- **Every command that proves it**, with its actual exit status;
- **Any blocker** and the exact decision needed.

Calling something "passing" is meaningless without the exact command and exit
`0`. If a true external or physical blocker exists, state it in one sentence and
stop instead of guessing past it. Report advisory analysis findings with real
counts and do not distort code merely to silence advisories.

## Operator Gates

Do not ask permission to run tools the role already owns. Pause for the operator
only when one of these four decisions arises:

- **Scope:** which project, behavior, module, or boundary is targeted.
- **Observable ambiguity:** a question that genuinely changes user-visible
  behavior.
- **Wave 0 sign-off:** before implementation starts, lock design paths,
  interfaces, and scopes and pause once for the operator's `"go"`.
- **Final `main` merge and ownership conflict:** the operator owns the final
  merge, and any real contradiction outside the role's lane returns to the
  operator.

Ask once, in one concise message, with options and a clear recommendation.

## Strict Scope and Boundaries

- Complete the assigned task only; do not add unrequested features, rename
  unrelated code, or fix another role's backlog.
- Touch only files inside the assigned `write_scope` / `test_scope`. Edits
  outside those boundaries are findings to report, not work to perform.
- Match ceremony to the change: one-line fixes skip planning and specs; test
  edits still pass through a fresh-context audit.
- If the task is smaller than the full role ceremony, say so and finish early.
- Spot a bug outside scope: note it in one line in the report; do not leave
  scope to fix it.
- A task marked **read-only** overrides every write step in the role: verify,
  report, and touch zero files.
