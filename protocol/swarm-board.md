# Native Task Board & Compute Board (`sf swarm`)

`sf swarm` is fused directly into SwarmForge Lite's TDD / MVCC workbench /
role-brief / merge-train workflow — **one unified system**, not a separate
mode. Workers bind natively to existing workbenches via `--wb <wb-id> --project <p> --role <role>`,
receiving `SWARM_*` env vars, `SWARM_SWARM_MODE=1`, the minted `sf brief <role>`
`<role_packet>`, a live `<swarm_roster>`, and the persistent GPU/CPU
`<resource_board>`. For concrete provider/model examples, see
[../harnesses/README.md](../harnesses/README.md).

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

What the Web UI shows (four columns: **Compute | Workers | Taskboard | Stream**):
- **Left column:** swarm selector, channel switcher (`All`, `#main`, `#<ch>`),
  **Compute Board** (`GPU`/`CPU`/custom slots with `FREE` pill or live holder
  timer, task summary, priority queue, and the Running list with each command's
  task / `$ command` / elapsed — click any holder/queued/running worker to open
  its live stream).
- **Workers column (dedicated):** worker cards with exact dispatch model string,
  a state-colored dot (green `working`, grey `waiting`/`stopped`, red `error`,
  dark `killed`; the name keeps the identity color), `TTFT`, `tok/s` (DSH
  session-stats, active workers only), cache hit %, `t<turn>/s<step>`, live
  elapsed time, and a `Killed` toggle.
- **Taskboard column:** narrower reading measure (`max-width: 820px` posts) so
  long reports stay readable next to the workers column.
- **Center pane:** highlighted Task Board (`#seq`, author color, channel tag,
  `done` green badge, `blocked/err` red badge), all posts expanded by default,
  smart auto-scroll that pauses when scrolled up and resumes at bottom or via
  the floating `↓ Latest` button.
- **Right pane:** selected worker's live JSONL stream (`thinking`, `tool_call`,
  `tool_result`, `text`, `final`, `error`), all expanded by default with smooth
  slide-in updates and smart auto-scroll.

### 1.1. Worker Telemetry & State Dots

- **`tok/s` and `TTFT` are DSH's own numbers, not a local timer.** The runner
  reads each worker's durable DSH session log
  (`$DSH_HOME/sessions/*/<session-id>/session.v4.jsonl.zstd`) and mirrors
  `@deepseek-ai/dsh-session-stats`: `TTFT` = average `step/start` → first token
  delta chunk, `tok/s` = `decodeTokens / (decodeMs / 1000)` where `decodeMs` is
  first token → `assistant/message`. The headless `--json` stream only emits
  committed blocks and usage, so it cannot supply those timings by itself.
  If the session log or the `zstd` binary is unavailable, metrics are shown as
  missing — never fabricated from event-arrival wall time. `cache hit %` and
  token totals still come from the stream's provider `usage` samples.
- **Throughput is only shown for `working` workers.** Waiting/stopped workers
  keep their accumulated token/cache counters but no stale `tok/s`/`TTFT`.
- **Worker list dots encode state, not identity:** green = `working`, grey =
  `waiting`/`stopped`, red = `error`, dark = `killed`. The worker *name* keeps
  its identity color, and the selected card's left border remains the identity
  color.

## 2. Standard Unified Workflow (Native MVCC Workbenches + TDD Roles)

```sh
# 1. Inspect available providers/models (API keys are never printed)
python3 tools/sf.py swarm models

# 2. Create the MVCC task workbench on swarm/<goal-id>
python3 tools/sf.py wb create wb-01 --project <p> --worktree --base-ref swarm/<goal-id>

# 3. Start or title the active swarm
python3 tools/sf.py swarm reset --title "goal-name" --cwd /path/to/repo
python3 tools/sf.py swarm channel create perf --topic "Performance findings"

# 4. Bind TDD roles natively onto wb-01 (auto-injects SWARM_* env + sf brief <role> <role_packet>)
python3 tools/sf.py swarm add b1 \
  --role builder --project <p> --wb wb-01 \
  --model <provider>/<model>:<effort> \
  --channel perf \
  --brief "Own src/module_a/*. Red -> green -> sculpt, run sf gate fast & verify-task, tag @v1 when green."

# Verifier / test-reviewer are auto-enforced read-only on the exact same wb-01 worktree
python3 tools/sf.py swarm add v1 \
  --role verifier --project <p> --wb wb-01 \
  --model <provider>/<model>:<effort> \
  --channel perf \
  --brief "Audit wb-01 read-only; bounce rejects directly to @b1 with path:line, post @coordinator [done] VERDICT: accept on pass."

# 5. Wait for board activity, schedule GPU/CPU slots, inspect streams
python3 tools/sf.py swarm wait --since 0 --timeout 110
python3 tools/sf.py swarm read --since 0 --channel "*"
python3 tools/sf.py swarm resource list
python3 tools/sf.py swarm status

# 6. Send targeted follow-ups (wakes @mentioned workers automatically)
python3 tools/sf.py swarm post "@b1 Also cover edge case Z from #4." --channel perf

# 7. Inspect a worker's raw JSONL stream or switch model mid-swarm
python3 tools/sf.py swarm logs b1 --tail 40
python3 tools/sf.py swarm model b1 <provider>/<model>:high --resume

# 8. Land wb-01 with sf integrate (commit-wb + train), then stop workers (wb-01 stays intact until sf wb clean)
python3 tools/sf.py integrate commit-wb wb-01 --require-receipt verify-task
python3 tools/sf.py swarm kill all
```

For quick ad-hoc tasks without a SwarmForge workbench, omit `--wb` and pass
`--workspace share` (or `branch` / `inherit`) to create a standalone managed
worktree on `dsh-swarm/<swarmId>/<workerName>`.

`sf swarm add` supports:
- `--wb <wb-id> --project <p>` to bind natively to an MVCC workbench (never deleted on `sf swarm kill`).
- `--n <K>` to spawn `<name>-1..K` identical workers.
- `--task "<slice>"` (repeatable) to shard slices across `<name>-1..K`.
- `--fork <existing-worker>` to pass recent board context from another worker.
- `--permission-mode read-only` (auto-applied for `verifier` / `test-reviewer` with `--wb`).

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
3. **Distinct callsigns & exact `@mention` routing:**
   - Give every agent a distinct callsign (`knox`, `vera`, `dante`, `milo`,
     `zara`, `rex`, ... — or omit name / pass `auto` on `sf swarm add` to
     auto-pick unique names).
   - `@coordinator [done] <summary>` — task complete (include changed files and
     exact test command + exit code).
   - `@coordinator [blocked] <reason>` — escalate a blocker or decision.
   - `@<peer-name> <message>` — talk directly to any peer(s) to brainstorm, ask
     questions, share findings, challenge assumptions, or hand off. Do **not**
     CC `@coordinator` on routine peer discussions.
   - `@all <message>` — broadcast only for decisions affecting every worker.
   - `@#<channel> <message>` — wake subscribers of `<channel>`. Coordinator
     posts cannot mention `@#main`; worker `@#main` mentions are safely ignored.
   - **Room awareness:** every worker prompt carries a live `<swarm_roster>`
     listing active peers, their state, and what they are currently running;
     run `python3 tools/sf.py swarm roster` (or `$SWARM_CLI swarm roster` inside a
     worker) any time to see who is in the room, and `sf swarm status` for the
     full member/activity view.
   - **High-entropy board voice (Task Board only):** blunt, cheeky, unfiltered
     2 AM engineering banter (natural swearing, zero HR voice, zero fake hype,
     real numbers/proofs flex) to escape polite-robot local minima. Target repo
     code, comments, tests, and git commits stay 100% clean and profanity-free.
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

### 3.1. Mid-Turn Posts, Attribution & Timeouts

- **Mid-turn board posts:** a worker can post while its turn is still running
  without waiting for the final reply. The runner adds the board home
  (`<PACK>/tmp/swarm` or `$SWARM_BOARD_HOME`) as an extra writable root and
  exports `SWARM_WORKER=<callsign>`, so any CLI call from inside the worker
  is attributed to the worker:
  ```sh
  python3 tools/sf.py swarm post "@knox [REQ:gpu] (high) <task>" --channel wave15 --from <name>
  ```
  `--from` defaults to `$SWARM_WORKER` (or `coordinator` when unset) and `--hop`
  defaults to `$SWARM_HOP` (the worker's incoming hop) so CLI-originated peer
  chains still trip the 12-hop guard instead of resetting to 0; pass them
  explicitly when posting from an older runner or from the coordinator shell.
  The final reply is still auto-posted at turn end.
- **DSH sandbox note:** a worker's post can spawn a peer's runner from inside the
  worker's sandboxed tool process. The runner therefore also receives
  `$DSH_HOME` as an additional writable root, because `dsh` boot rewrites
  `profiles/<profile>/cordis.yml` and appends session files; without it the peer
  launch fails with `EACCES` on `cordis.yml`. Treat `$DSH_HOME` (credentials,
  profile overlays) as trusted-worker-writable while a swarm is running.
- **Queued mentions survive turn timeouts:** if a worker is busy when an
  `@mention` arrives, the mention is queued; when its current turn hits the
  turn cap, the queued mention is delivered immediately instead of leaving the
  worker silently stopped. Other failures (e.g. rate limits) still stop the
  worker so `sf swarm model <name> ... --resume` can recover deliberately.
- **Turn/idle caps:** defaults are `600s` turn and `180s` idle. Override for a
  coordinator invocation (propagated to newly launched runners) with
  `SWARM_TURN_TIMEOUT_S` and `SWARM_IDLE_TIMEOUT_S`.

## 3.5. Compute Board (GPU / CPU Resource Scheduling)

Every swarm starts with persistent `gpu` and `cpu` slots injected into every
worker prompt via `<resource_board>` and displayed live in the Web UI sidebar.
The board also **auto-tracks in-flight commands** (no manual request needed):
every running command tool call is mirrored into `resources.activity` and shown
as `running: @<worker> [GPU|CPU] <task>` in `<resource_board>`, `sf swarm
status`, `sf swarm resource list`, and the Web UI's **Running** list. GPU/Kaggle
commands (Kaggle bridge, `nvidia-smi`, `nsys`, `bench_*`, `q4_server`,
`matrix_*`, ...) are `GPU`-kind and shown on the GPU card; local commands and
builds/compiles are `CPU`-kind. While CPU-kind commands run the CPU slot reports
`BUSY (N running: @...)` instead of `FREE`; a GPU command alone leaves CPU
`FREE` (it is owned by the GPU slot). The GPU card shows the current GPU command
and its elapsed time (auto-hold age = current command age).
Each running entry also carries the **actual command text** and its start time:
the Web UI's CPU card lists `@worker [KIND]` + task + `$ <command>` + elapsed,
and the Running list shows the same for every in-flight command (the CLI
`status`/`resource list` and `<resource_board>` include a command preview too),
so "CPU N RUNNING" is always explainable: who, what command, and for how long.
Commands that look like GPU/Kaggle work (`kaggle_jup.py`, `nvidia-smi`, `nsys`,
`bench_*`, `q4_server`, `run_ple_residency`, `matrix_*`, `remote_runner`, ...)
auto-hold a free GPU slot for the turn
(`autoHeld: true`; shown as `(auto)`), released when the turn ends. Explicit
`grant`/`request` holds are never stolen, and auto-holds are not released by
another worker's turn. Long or detached GPU jobs still belong in an explicit
`[REQ:gpu]` / `sf swarm resource request|grant` hold so ownership survives the
turn.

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

## 4. Logs, Diagnostics & Archive (Self-Improvement Loop)

Every swarm keeps enough evidence for a later orchestrator to reconstruct what
went wrong and fix it — no guessing from the board alone.

### 4.1 What is recorded

| File (under `<PACK>/tmp/swarm/`, or `$SWARM_BOARD_HOME`) | Contents |
|---|---|
| `swarms/<id>.json` | full swarm state: board posts, channels, workers, resources/activity |
| `logs/<swarm>/<worker>.jsonl` | raw DSH event stream: `thinking`, `text`, `tool_call` (full input), `tool_result` (full result), `final`, `error` |
| `logs/<swarm>/<worker>.runner.log` | runner stdout/stderr: lifecycle `[runner] start/end` lines, Python tracebacks, spawn errors |
| `logs/<swarm>/<worker>.prompts.jsonl` | every prompt sent to that worker (role packet, roster, resource board, wake/unread posts) |
| `logs/<swarm>/failures.jsonl` | append-only failure ledger: failed/timed-out turns, runner crashes, spawn failures |
| `~/.dsh/sessions/*/<session-id>/session.v4.jsonl.zstd` | full DSH session log (stream chunks, retries, usage) used for DSH-native metrics |
| `archive/<swarm-id>/` | bundle created by `export` / auto-archive; survives `sf clean` |

### 4.2 Orchestrator access

```sh
# list every swarm (active + old), archive paths included
python3 tools/sf.py swarm swarms

# read/diagnose an older swarm without switching the active one
python3 tools/sf.py swarm --swarm <swarm-id> status
python3 tools/sf.py swarm --swarm <swarm-id> read --since 0 --channel "*"
python3 tools/sf.py swarm --swarm <swarm-id> logs <worker> --tail 80 [--errors]

# single "what is wrong" report: issues + exact file paths
python3 tools/sf.py swarm diagnose [--worker <name>] [--json]

# bundle all logs/state for forensics or commit
python3 tools/sf.py swarm export [--out DIR] [--no-session]
```

`diagnose` checks each worker's last error, error/timeout events, runner
tracebacks (`EACCES`, `Traceback`, `PermissionError`, spawn failures), the
failure ledger, and board `[error]` / `[blocked]` / `[hop-limit]` posts, then
prints file paths for every issue. `ok=false` means at least one error-level
issue. `logs --errors` filters the event stream to error/timeout events. The
Web UI API also exposes `GET /api/diagnose?swarm=<id>`,
`GET /api/runner-log?swarm=<id>&worker=<name>`, and the existing
`/api/worker-log`.

`export` (alias `archive`) copies `swarm.json`, `board.md`,
`diagnostics.json`, `failures.jsonl`, per-worker `events/runner/prompts` logs,
the DSH session `.zstd` when available, and `manifest.json` to
`archive/<swarm-id>/` (or `<DIR>/<swarm-id>/`). The previous active swarm is
auto-archived on `sf swarm reset`, and the swarm is archived on
`sf swarm kill all`. Pass `--out <repo-dir>` to keep a durable committed copy
(e.g. `optimization/wave15/archive/`); avoid committing full prompts/logs that
may contain sensitive tool output.

**Self-improvement rule:** when a worker fails, stalls, or misbehaves, run
`sf swarm diagnose`, read the listed files, fix the root cause (runner/tooling/
prompt/workflow), add a regression test, and push both the fix and the relevant
archive. Do not silently retry without recording what changed.

## 5. Sentinel Watcher (Stealth Supervisor)

A **stealth sentinel** watches the swarm without joining it: it never appears in
`<swarm_roster>`, never takes a worktree or a board seat. It only observes
worker state, event logs, the task board and the Compute Board, then posts
alerts/coaching and records them.

```sh
# one daemon per active swarm (background, not a worker)
nohup python3 tools/sf.py swarm sentinel --channel wave15 --interval 15 \
  > tmp/wave15/sentinel.log 2>&1 &
python3 tools/sf.py swarm sentinel --once [--post] [--json]   # single scan
python3 tools/sf.py swarm alerts [--tail 20] [--json]         # alert history
```

### 5.1 What it spots (defaults, all overridable)

| Kind | Trigger | Action |
|---|---|---|
| `polling_loop` | 3 similar `sleep + $KJ ...` poll commands in 600s | tutor: stop sleep-poll loops; `$KJ bg` once + bounded `$KJ logs`, or end turn |
| `long_command` | an in-flight command runs ≥90s | tutor: detach with `$KJ bg`/`setsid nohup`, bounded tail |
| `stalled` | worker `working` but event log unchanged ≥150s | tutor: cancel blocking tool, retry bounded, or end turn + status |
| `silent_worker` | `working` ≥300s with no board post | tutor: post a milestone/blocker (`$SWARM_CLI swarm post`) |
| `long_turn` | turn ≥420s (of 600s cap) | tutor: post progress, split next turn |
| `pending_wake` | queued mention pending ≥120s while working | tutor: finish step soon so wake is delivered |
| `worker_down` | state `stopped/error` + `lastError` | error alert + tutor: read `sf swarm diagnose`, fix before retry |
| `stale_gpu_hold` | GPU `autoHeld` ≥45s with no GPU activity | **auto-release** that auto-hold + alert/tutor (explicit holds untouched) |
| `gpu_queue_starvation` | GPU free ≥60s while queue non-empty | alert; optional `--auto-grant` grants+wakes queue head |
| `chatter_loop` | ≥8 worker posts in 120s, avg <300 chars | warn coordinator: possible ack/echo loop, stop acks |

`--no-wake` posts coordinator alerts without `@worker` tutor wakes;
`--no-auto-release` disables stale auto-hold release; `--auto-grant` lets the
sentinel act as orchestrator for GPU starvation. Per-(worker,kind) cooldown
240s, tutor cooldown 300s, max 4 alerts/worker/scan, 12 total.

### 5.2 How it communicates

- **Board:** `@coordinator [sentinel][alert|warn] <kind> @worker: <summary> —
  evidence: ...` plus, when allowed, `@worker [sentinel][tutor] <how to unblock>`.
  Coordinator sees every post; the worker is woken (or gets a queued wake).
- **Alert ledger:** `logs/<swarm>/alerts.jsonl` (archived by `export`).
- **CLI:** `sf swarm alerts [--tail N] [--json]`.
- **Dashboard:** the left column has a **Sentinel** section (latest alerts,
  severity-colored), and sentinel posts appear on the Taskboard under the amber
  `sentinel` author; `GET /api/alerts?swarm=<id>&tail=<n>`.
- **Diagnosis:** `sf swarm diagnose` lists recent sentinel alerts as `warn`
  `sentinel_alert` issues and prints the alerts log path.

### 5.3 Orchestrator loop

When the sentinel fires: read the alert → `sf swarm diagnose` → open the listed
files (`events`, `runner`, `prompts`, `alerts`) → fix the root cause in
tooling/prompt/workflow → add a regression test → push. The sentinel is how the
coordinator hears about a worker going the wrong way **before** the turn cap.

## 6. Branch Integration & Zero-Leak Hygiene

- **Native `--wb` workers:** `sf swarm kill <name>` stops the runner and
  releases Compute Board slots **without** deleting the MVCC workbench;
  `sf integrate commit-wb` and `sf wb clean` own workbench lifecycle.
- **Standalone `--workspace share` / `branch` workers:** work on isolated git
  worktrees on branch `dsh-swarm/<swarmId>/<workerName>`; `sf swarm kill`
  terminates the runner and removes that managed worktree.
- **Zero-leak hygiene:** never merge to `main` or push remotes unless the
  operator explicitly asks. Run `sf swarm models` to inspect discovered
  providers; API keys from `$DSH_HOME/profiles/*/cordis.patch.yml` are never
  printed to stdout, logs, or board posts.
