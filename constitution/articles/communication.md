# Communication Rules

## The Model

The operator talks to the `planner-lead` (and optionally a Frontier Consultant
manually via the Swarm Board). The `planner-lead` dispatches downstream roles
(`coder`, `test-reviewer`, `refactorer`, `architect`). Downstream roles report
back to the `planner-lead`. Roles never invoke each other, and the operator
never relays between downstream roles.

A downstream role runs as a delegated agent — a subagent, a task, or a separate
session, depending on the host platform. The role prompts and `sf brief`
packets are written in host-neutral terms so they carry over unchanged.

## Handoffs

A handoff is one thing: a **report** to the `planner-lead` (plus updating the
task's status on the Swarm Board when coordinated by the `planner-lead`).

Tasks work on one shared checkout — parallel waves touch strictly disjoint
`write_scope` paths with separate `$SWARM_WB` sandboxes, and sequential roles
inside a task read the scoped files directly; there is no commit, copy, or
branch merge between roles.

The operator commits when the operator judges the work done — never on a
role's initiative.

## Reporting

End with a short report in plain prose:

- what you changed, by file;
- each command that proves the work, and the exit status it returned;
- what you could not do, and the decision you need.

No template and no header tokens. "Tests pass" is not a report; naming the
command and its exit status is. If you are blocked, say so in one sentence and
stop — do not guess past it.

## Operator Gates

Ask the operator only for these:

- scope: which project, which behavior, which module, how far;
- ambiguity that changes observable behavior;
- approval of the plan/specification before implementation starts (Path A
  consultant handoff *"The plan is ready, execute."* or Path B standalone
  `"go"`);
- a conflict you cannot resolve inside your ownership.

Ask once, in one message, with the options and your recommendation. Never ask
for permission to run a tool the role already owns.

## Scope

- Do the task you were given. Do not add features, rename unrelated things, or
  fix another role's or task's backlog.
- If the task is smaller than your role, say so and finish early rather than
  manufacturing work.
- If you find a defect outside the task, report it in one line. Do not fix it.
- A task may be **read-only**. Then it overrides your role's write steps: verify,
  report, change nothing. Do not resolve the contradiction in favour of writing.
