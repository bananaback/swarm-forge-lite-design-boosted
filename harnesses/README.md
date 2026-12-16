# Coding Harnesses

This directory is an **optional** coordinator-side guide layer for an external
agent orchestrating workers inside another coding CLI. Core SwarmForge
(`constitution.md`, `protocol/`, `tools/`) stays strictly host-neutral, and
neither SwarmForge gates nor its test suite ever depend on files in `harnesses/`.
If you are already running inside a target harness itself, you do not need its
dispatch guide here — use this only when coordinating external worker processes.

## Available Harnesses

| Harness | Guide | Overlays & Scripts |
|---|---|---|
| DeepSeek Harness (`dsh`) | [deepseek-harness.md](deepseek-harness.md) | `patches/dsh-low-effort.patch.yml`, `patches/dsh-high-effort.patch.yml`, `scripts/format_dsh_stream.py` |

## Shared Orchestration Discipline

1. **Pre-flight the harness profile first.** Verify the headless profile, exact
   pinned model variant, and cache-affinity plugin before dispatching workers.
2. **Size waves conservatively.** Check `python3 tools/sf.py capacity --json` so
   parallel workers stay inside live memory, disk, and rate limits.
3. **Isolate writers in MVCC worktrees.** Give each writer its own `.wt-<id>` git
   worktree and keep primary `write_scope` / `test_scope` files separated (small
   shared wiring overlaps can still run optimistically and reconcile at merge
   time). Read-only reviewers/verifiers can share a clean checkout or verified
   worktree.
4. **Stream full live observability.** Always run external workers with structured
   JSON event streaming piped unbuffered through the harness formatter so every
   reasoning/thinking block, tool call, visible output block, and token/cache
   metric prints in full with zero truncation or hidden info.
5. **Integrate and re-verify once.** Cherry-pick accepted commits in order,
   remove temporary worktrees, and run `python3 tools/selftest.py` (or the
   project's tier gate).

## Adding Another Harness

Add `<harness-id>.md` alongside any needed `patches/` overlays and pure-stdlib
`scripts/` helpers, then register it in the table above. Keep `README.md`
(repository root), `constitution/`, and `protocol/` completely host-neutral.
