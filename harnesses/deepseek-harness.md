# DeepSeek Harness (`dsh`) Coordinator Guide

Read this **optional** guide **only if you are an external coordinator running
outside `dsh`** and dispatching DeepSeek headless worker processes. (If you are
already running inside `dsh` itself, skip this file.) Core SwarmForge gates and
tests never depend on `harnesses/`.

This captures the exact profile, cache plugin, model ID, effort overlays, and
streaming conventions so a fresh external session can orchestrate a `dsh` team
cleanly with full reasoning/output visibility and zero quota waste.

## 0. Running `planner-lead` Inside `dsh web` (Board-Driven `sf swarm` Workflow)

When you are working directly inside normal interactive **`dsh web`** with a
DeepSeek `planner-lead`, you do **not** need an external coordinator or MCP
server to run a parallel multi-agent team. Use the built-in pure-Python
`sf swarm` CLI and Markdown rules in [protocol/swarm-board.md](../protocol/swarm-board.md):

```sh
# 1. Launch the live SSE Task Board Web UI in a terminal (prints http://127.0.0.1:4177)
python3 tools/sf.py swarm watch

# 2. Check configured providers/models (secrets are redacted)
python3 tools/sf.py swarm models

# 3. Create a swarm, add isolated headless workers, and wait for results
python3 tools/sf.py swarm reset --title "my-goal" --cwd /path/to/repo
python3 tools/sf.py swarm add w1 --model opencode-go/deepseek-v4.1-flash:low --workspace share --brief "Own src/a/*. Implement A, test, commit, post @coordinator [done]."
python3 tools/sf.py swarm add w2 --model opencode-go/deepseek-v4.1-flash:low --workspace share --brief "Own src/b/*. Implement B, test, commit, post @coordinator [done]."
python3 tools/sf.py swarm wait --since 0 --timeout 110
python3 tools/sf.py swarm status

# 4. Follow up, schedule GPU/CPU slots, switch models, inspect raw JSONL stream, or clean up
python3 tools/sf.py swarm post "@w1 Fix edge case noted in #3."
python3 tools/sf.py swarm resource grant gpu --worker w1 --task "nsys profile" --wake
python3 tools/sf.py swarm resource release gpu --worker w1 --handoff
python3 tools/sf.py swarm model w1 opencode-go/deepseek-v4.1-flash:high --resume
python3 tools/sf.py swarm logs w1 --tail 40
python3 tools/sf.py swarm kill all
```

`sf swarm` uses **strict `@tag` delivery** (only tagged workers receive and
wake on a board post; `planner-lead` sees every post), injects a live
`<swarm_roster>` and `<resource_board>` into worker prompts so peers can
brainstorm freely without hiding questions in thinking, and ships a persistent
GPU/CPU **Compute Board** (`sf swarm resource ...` + worker
`[REQ:gpu]`/`[RELEASE:gpu]` tags).

`sf swarm` reuses `$DSH_HOME/profiles/{web,headless}/cordis.patch.yml` to
discover all configured providers (for example `opencode-go`, `marin`,
`deepseek-official`), generates per-worker `--patch` overlays preserving all
providers for mid-session switching, and spawns detached
`dsh --profile headless --json` worker processes that auto-post final replies
to the shared task board and wake `@mentioned` peers.

## 1. Hard Model, Profile & Quota Rules

- **Provider & exact model ID:** `opencode-go` / `deepseek-v4.1-flash`
  (`DeepSeek V4.1 Flash 1214`, `1,000,000` context / `384,000` output,
  `compat.thinkingFormat: openai`). When additional providers are configured in
  `$DSH_HOME/profiles/{web,headless}/cordis.patch.yml` (such as `marin` or
  `deepseek-official`), inspect the exact `provider/model[:effort]` strings with
  `python3 tools/sf.py swarm models`.
- **NEVER use `-fast` or `-ultra-fast` variants:** those burn higher-cost/lower-efficiency
  quota rapidly. Only use exact `deepseek-v4.1-flash`.
- **Always use `--profile headless`:** the interactive `web` profile cannot run
  headlessly in subprocess dispatch.
- **Never probe model HTTP endpoints manually:** do not craft raw `curl` / Python
  POST requests to model endpoints to test credentials — verify via `dsh` itself.
- **Keep prompt prefixes identical across team workers:** `dsh-opencode-wire`
  relies on prefix continuity for KV-cache hits (80–98%+ `cacheReadTokens`). Keep
  shared system/protocol context static at the top and put task specifics at the
  end.
- **Zero-trace hygiene on target app repos:** never instruct workers to set
  fake `git config user.name` / `user.email` (for example `Worker M2 <worker-m2@local>`),
  and never add harness names, `SWARM_*` env coupling, or pack imports into
  target application code, tests, comments, or commit messages. Target app repos
  must stay clean, standalone, and indistinguishable from normal engineering work.

## 2. Pre-Dispatch Check: Headless Profile & `dsh-opencode-wire`

Before dispatching workers on a machine (or after `dsh` upgrades), run one fast
check to prove `headless` uses the exact model and has `dsh-opencode-wire` enabled:

```sh
cat ~/.dsh/profiles/headless/package.json
cat ~/.dsh/profiles/headless/cordis.patch.yml
dsh --profile headless --dump-config | grep -E "opencode-wire|deepseek-v4\.1-flash|reasoningEffort|thinkingFormat"
```

### Expected `~/.dsh/profiles/headless/package.json`

Verify `dsh-opencode-wire` appears in BOTH `dependencies` (linked to the local
plugin) AND `dsh.profile.bundles`:

```json
{
  "name": "dsh-profile-headless",
  "private": true,
  "dependencies": {
    "dsh-opencode-wire": "link:~/.dsh/local-plugins/opencode-wire"
  },
  "dsh": {
    "profile": {
      "bundles": [
        "@deepseek-ai/dsh-base",
        "@deepseek-ai/dsh-headless",
        "dsh-opencode-wire"
      ]
    }
  }
}
```

*(In JSON on disk, `dependencies["dsh-opencode-wire"]` uses the user's real
`$HOME/.dsh/local-plugins/opencode-wire` absolute path.)* If `dsh-opencode-wire`
is missing or unlinked, install/enable it before running a multi-turn wave or
every turn will miss prompt cache.

### Expected `~/.dsh/profiles/headless/cordis.patch.yml`

Verify:
- `credentials`: `disabled: false`
- `session-log-deepseek`: `enabled: false`
- `agent-default-model`: `provider: opencode-go`, `model: deepseek-v4.1-flash`, default `reasoningEffort: low`
- `llm-pi-ai`: `opencode-go` with `apiKeyEnv: OPENCODE_API_KEY`, single model `deepseek-v4.1-flash` (`DeepSeek V4.1 Flash 1214`, `contextWindow: 1000000`, `maxTokens: 384000`, `compat.thinkingFormat: openai`)

```yaml
- id: credentials
  disabled: false
- id: session-log-deepseek
  name: "@deepseek-ai/dsh-session-log-deepseek"
  config:
    enabled: false
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: opencode-go
    model: deepseek-v4.1-flash
    reasoningEffort: low
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      opencode-go:
        apiKeyEnv: OPENCODE_API_KEY
        models:
          - id: deepseek-v4.1-flash
            name: DeepSeek V4.1 Flash 1214
            contextWindow: 1000000
            maxTokens: 384000
            input:
              - text
              - image
            reasoningEfforts:
              off: null
              low: low
              high: high
              max: max
            compat:
              thinkingFormat: openai
```

## 3. Effort Overlays (`low` vs `high`)

Keep `~/.dsh/profiles/headless/cordis.patch.yml` at `low` by default, and select
effort per dispatch with `--patch`. **All DeepSeek variants support full
reasoning visibility** — any missing reasoning output comes purely from tooling
or stream configuration (`--json`, `python3 -u`, `compat.thinkingFormat: openai`),
never from a model-level cap. Every dispatch MUST stream full thinking plus
visible output with zero truncation so the coordinator can see everything:

| Task type | Overlay flag | Behavior |
|---|---|---|
| Trivial lookup / health check / simple format check | `--patch <PACK>/harnesses/patches/dsh-low-effort.patch.yml` (or omit `--patch`) | Lower reasoning token budget; full thinking + visible output events are still emitted via `--json` + `compat.thinkingFormat: openai`. |
| Coding, refactoring, bug investigation, deployments, docs/test authoring | `--patch <PACK>/harnesses/patches/dsh-high-effort.patch.yml` | Full high-effort reasoning trace before tool calls and final answers; higher correctness on multi-step work. |

## 4. Live Streaming Commands (Thinking + Visible Output + Usage)

Always pass `--json` and pipe through `<PACK>/harnesses/scripts/format_dsh_stream.py`
with unbuffered Python (`python3 -u`) so **all** thinking/reasoning blocks, tool
calls/results, visible output, and token/cache usage print in full in real time
on terminal and `.log` (while saving the raw `.jsonl` event stream). Nothing
about model thinking or visible output should be hidden or truncated.

### Single Worker (High Effort — Coding / Deploy)

Write the prompt cleanly to a file (never pass huge prompts or mix bash heredocs
with stdin pipes), then launch from the target working directory or worktree:

```sh
cd <WORKDIR> && \
dsh --profile headless \
  --patch <PACK>/harnesses/patches/dsh-high-effort.patch.yml \
  --json \
  --permission-mode danger-full-access \
  --approval-policy never \
  - < <SCRATCH>/w1-prompt.txt \
  | tee <SCRATCH>/w1.jsonl \
  | python3 -u <PACK>/harnesses/scripts/format_dsh_stream.py W1 \
  | tee <SCRATCH>/w1.log
```

### Single Worker (Low Effort — Fast Check)

```sh
cd <WORKDIR> && \
dsh --profile headless \
  --patch <PACK>/harnesses/patches/dsh-low-effort.patch.yml \
  --json \
  --permission-mode workspace-write \
  --approval-policy never \
  - < <SCRATCH>/check-prompt.txt \
  | tee <SCRATCH>/check.jsonl \
  | python3 -u <PACK>/harnesses/scripts/format_dsh_stream.py CHK \
  | tee <SCRATCH>/check.log
```

### Resuming an Existing Session (Preserves Prefix Cache)

Grab `sessionId` from `[W1][session]` or `[W1][final]` and continue on the same
session:

```sh
dsh --profile headless \
  --patch <PACK>/harnesses/patches/dsh-high-effort.patch.yml \
  --json \
  --session-id <session-id> \
  --permission-mode danger-full-access \
  --approval-policy never \
  - < <SCRATCH>/w1-followup.txt \
  | tee -a <SCRATCH>/w1.jsonl \
  | python3 -u <PACK>/harnesses/scripts/format_dsh_stream.py W1 \
  | tee -a <SCRATCH>/w1.log
```

### Permission Modes & Git Metadata

| Preset | When to use |
|---|---|
| `read-only` | Pure audits / scouting (no edits or writes). |
| `workspace-write` + `--add-dir <REPO>/.git` | Editing inside a git worktree (commits need `.git` writable when running headless in a worktree). |
| `danger-full-access` (`--approval-policy never`) | Full autonomous coding, git commit/push, SSH deploys, or cross-repo read checks where operator authorized the scope. |

## 5. Parallel Team Wave Recipe (High-Concurrency Pattern)

When splitting independent tasks across `N` DeepSeek workers:

1. **Check profile + capacity:** verify `headless` (`dsh-opencode-wire` +
   `deepseek-v4.1-flash`) and run `python3 tools/sf.py capacity --json`.
2. **Create isolated git worktrees** with soft file ownership (separate primary modules; small shared-file overlaps reconcile cleanly during integration):
   ```sh
   git worktree add -b wt/w1 ../.wt-w1 main
   git worktree add -b wt/w2 ../.wt-w2 main
   ```
3. **Dispatch workers concurrently** using the high-effort command above in each
   worker's `.wt-<id>` folder. Tell each worker:
   - its exact owned file paths (modify nothing else),
   - tests to run inside its `.wt-<id>`,
   - to finish by staging and committing ONLY its owned files on `wt/<id>`.
4. **Verify cache hits & summarize logs** after completion:
   ```sh
   python3 <PACK>/harnesses/scripts/format_dsh_stream.py --summary <SCRATCH>/*.jsonl
   ```
   Confirm `cache_hit_pct` is healthy (typically 80–98%+ on multi-step tasks) and
   `final_reason` is `{"kind": "completed"}`.
5. **Integrate sequentially & gate once:**
   ```sh
   git cherry-pick wt/w1 wt/w2
   git worktree remove ../.wt-w1 && git worktree remove ../.wt-w2
   git branch -D wt/w1 wt/w2
   python3 tools/selftest.py
   ```
6. **Surface observability to the operator:** summarize each worker's key
   thinking decisions, visible output, token/cache totals, and clickable links to
   the `.log` / `.jsonl` files.

## 6. Known Pitfalls (Do Not Repeat)

- **Bash heredoc + piped formatter = `EPIPE` (exit 141):** NEVER pipe `dsh ... | python3 -u - <<'PY'` (the heredoc steals `python3`'s stdin, closing the pipe and crashing `tee`/`dsh`). Always invoke `<PACK>/harnesses/scripts/format_dsh_stream.py` as a file path.
- **Buffered pipe hides live thinking:** ALWAYS pass `-u` to `python3 -u ...format_dsh_stream.py` so `thinking` and `text` chunks appear immediately instead of buffering until exit.
- **Hidden reasoning is a tooling/config bug, never "normal":** all DeepSeek variants support reasoning visibility. If thinking blocks disappear, check that `--json` is passed, `compat.thinkingFormat: openai` is set in `cordis.patch.yml`, and `python3 -u ...format_dsh_stream.py` is unbuffered.
- **`web` profile hangs/fails headlessly:** always pass `--profile headless`.
- **`dsh-opencode-wire` missing in `bundles` vs `dependencies`:** both entries in `~/.dsh/profiles/headless/package.json` are required for the plugin to mount.
