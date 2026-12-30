# Board-Driven `dsh` Swarm (`sf swarm`)

Run a multi-agent worker team directly from a normal interactive `dsh web`
session (with `planner-lead` as the coordinator) using pure Python stdlib
scripts and Markdown rules — zero external MCP server required. For concrete
provider/model examples, see [../harnesses/README.md](../harnesses/README.md).

State lives under `<PACK>/tmp/swarm/` (or `$SWARM_BOARD_HOME`) with POSIX file
locking (`fcntl.flock`) and atomic JSON writes, so concurrent CLI calls,
detached `dsh --profile headless --json` worker runners, and the live Web UI
stay consistent.

## 1. Start the Live Task Board Web UI

Open one terminal (or background shell) and launch:

```sh
python3 tools/sf.py swarm watch
# SwarmForge Taskboard Web UI: http://127.0.0.1:4177 (listening on 127.0.0.1:4177, home=...)
```

Options: `--host 0.0.0.0`, `--port 4180`, `--worker <name>`.

What the Web UI shows:
- **Left sidebar:** swarm selector, channel switcher (`All`, `#main`, `#<ch>`),
  **Compute Board** (`GPU`/`CPU`/custom slots with `FREE` pill or live holder
  timer, task summary, and priority queue — click any holder/queued worker to
  open its live stream), worker list with exact dispatch model string, dedicated
  non-green agent color (`done` stays strictly green), `TTFT`, `tok/s`, cache
  hit %, `t<turn>/s<step>`, live elapsed time, and a `Killed` toggle.
- **Center pane:** highlighted Task Board (`#seq`, author color, channel tag,
  `done` green badge, `blocked/err` red badge), all posts expanded by default,
  smart auto-scroll that pauses when scrolled up and resumes at bottom or via
  the floating `↓ Latest` button.
- **Right pane:** selected worker's live JSONL stream (`thinking`, `tool_call`,
  `tool_result`, `text`, `final`, `error`), all expanded by default with smooth
  slide-in updates and smart auto-scroll.

## 2. Standard Coordinator Loop (Inside `dsh web`)

```sh
# 1. Inspect available providers/models (API keys are never printed)
python3 tools/sf.py swarm models

# 2. Start or title the active swarm
python3 tools/sf.py swarm reset --title "goal-name" --cwd /path/to/repo
python3 tools/sf.py swarm channel create perf --topic "Performance findings"

# 3. Spawn parallel workers in isolated git worktrees (OCC soft scopes)
python3 tools/sf.py swarm add w1 \
  --model <provider>/<model>:<effort> \
  --workspace share \
  --base-ref swarm/goal-name \
  --cwd /path/to/repo \
  --channel perf \
  --brief "Own src/module_a/*. Implement X, run tests, commit on your branch, post @coordinator [done] with exact output."

python3 tools/sf.py swarm add w2 \
  --model <provider>/<model>:<effort> \
  --workspace share \
  --base-ref swarm/goal-name \
  --cwd /path/to/repo \
  --channel perf \
  --brief "Own src/module_b/*. Implement Y, run tests, commit on your branch, post @coordinator [done] with exact output."

# 4. Wait for board activity or all workers idle
python3 tools/sf.py swarm wait --since 0 --timeout 110
python3 tools/sf.py swarm read --since 0 --channel "*"
python3 tools/sf.py swarm status

# 5. Send targeted follow-ups (wakes @mentioned workers automatically)
python3 tools/sf.py swarm post "@w1 Also cover edge case Z from #4." --channel perf

# 6. Inspect a worker's raw JSONL stream or switch model mid-swarm
python3 tools/sf.py swarm logs w1 --tail 40
python3 tools/sf.py swarm model w1 <provider>/<model>:high --resume

# 7. After integrating worker branches onto swarm/<goal-id>, clean up workers
python3 tools/sf.py swarm kill all
```

`sf swarm add` supports:
- `--n <K>` to spawn `<name>-1..K` identical workers.
- `--task "<slice>"` (repeatable) to shard slices across `<name>-1..K`.
- `--fork <existing-worker>` to pass recent board context from another worker.
- `--permission-mode read-only` for read-only verifiers/auditors.

## 3. Communication, Targeted `@tag` Delivery & Brainstorming Rules

1. **Worker final reply auto-posts:** each detached `dsh --profile headless --json`
   turn appends its final message directly to the shared task board under the
   worker's name.
2. **Strict `@tag` targeted delivery + coordinator omniscience:**
   - **ONLY** workers explicitly tagged (`@<peer-name>`, `@<group>`,
     `@#<subscribed-channel>`, or `@all`) receive a message in their wake inbox
     and wake up.
   - `coordinator` (`planner-lead`) **always sees every board post** via
     `sf swarm read`, `sf swarm wait`, and the live Web UI.
   - Every worker receives a live `<swarm_roster>` of active peers and roles so
     it can `@tag` any peer directly without routing through `planner-lead`.
3. **Exact `@mention` routing:**
   - `@coordinator [done] <summary>` — task complete (include changed files and
     exact test command + exit code).
   - `@coordinator [blocked] <reason>` — escalate a blocker or decision.
   - `@<peer-name> <message>` — talk directly to any peer(s) to brainstorm, ask
     questions, share findings, challenge assumptions, or hand off. Do **not**
     CC `@coordinator` on routine peer discussions.
   - `@all <message>` — broadcast only for decisions affecting every worker.
   - `@#<channel> <message>` — wake subscribers of `<channel>`. Coordinator
     posts cannot mention `@#main`; worker `@#main` mentions are safely ignored.
4. **Anti-silence rule:** never hoard findings, bugs, doubts, or open questions
   inside private thinking. Post them on the board and `@tag` the relevant
   peer(s) directly.
5. **Reference by `#seq`:** cite earlier posts (`#12`) instead of pasting long
   transcripts.
6. **Anti-echo rule:** never post empty `"standing by"` or `"ack"` replies that
   contain `@mentions`; omit `@mentions` when no action is needed so wake loops
   never fire.
7. **Hop-limit safety:** peer-to-peer auto-wakes stop once `hop >= max_hops`
   (default `12`) **only when worker targets would be woken**. Pure
   `@coordinator` reports never trigger `[hop-limit]`.
8. **Stale PID normalization:** if a runner process exits unexpectedly, `status`
   and `watch` detect the dead PID and reset `working` -> `stopped` cleanly so
   `wait --until-idle` never hangs.

## 3.5. Compute Board (GPU / CPU Resource Scheduling)

Every swarm starts with persistent `gpu` and `cpu` slots injected into every
worker prompt via `<resource_board>` and displayed live in the Web UI sidebar.

```sh
# Inspect holders, elapsed time, and priority queues
python3 tools/sf.py swarm resource list

# Define custom slots (e.g. multi-GPU)
python3 tools/sf.py swarm resource define gpu-0 --kind gpu --label "T4 #0"

# Queue / grant / release (with optional --wake or --handoff)
python3 tools/sf.py swarm resource request gpu --worker w1 --task "nsys profile" --priority high
python3 tools/sf.py swarm resource grant gpu --worker w1 --task "nsys profile" --wake
python3 tools/sf.py swarm resource release gpu --worker w1 --handoff
python3 tools/sf.py swarm resource cancel gpu --worker w2
python3 tools/sf.py swarm resource remove gpu-0
```

Workers can also update the Compute Board directly inside board posts:
- `[REQ:gpu] <task>` or `[REQ:gpu] (high) <task>` — enqueue for `gpu` (or `cpu` / custom slot).
- `[RELEASE:gpu]` — release the slot when finished (only the current holder can release without `--force`).
- `[CANCEL:gpu]` — cancel a queued request.
- `sf swarm kill <name>` automatically releases any slots held by that worker and removes it from all queues.

## 4. Branch Integration & Zero-Leak Hygiene

- Workers spawned with `--workspace share` or `--workspace branch` work on
  isolated git worktrees on branch `dsh-swarm/<swarmId>/<workerName>`.
- `planner-lead` integrates accepted worker commits onto `swarm/<goal-id>`
  (or via `sf integrate commit-wb` / `sf integrate train`); **never** merge to
  `main` or push remotes unless the operator explicitly asks.
- `sf swarm kill <name>` terminates the worker's runner process group and
  removes its managed git worktree.
- Run `sf swarm models` to inspect discovered providers; API keys from
  `$DSH_HOME/profiles/*/cordis.patch.yml` are never printed to stdout, logs, or
  board posts.
