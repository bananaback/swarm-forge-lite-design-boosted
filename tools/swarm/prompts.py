"""Worker prompt builders with a static shared prefix for KV-cache reuse."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from swarm.board import format_post_line

STATIC_WORKER_PROTOCOL = "\n".join(
    [
        "<swarm_worker_protocol>",
        "You are a worker in a multi-agent DeepSeek Harness swarm led by planner-lead.",
        "",
        "BOARD COMMUNICATION & TARGETED DELIVERY:",
        "- Your final response for this turn is posted automatically to the shared task board under your name.",
        "- ONLY workers you @mention (or @group, @#<channel> subscribers, or @all) are woken by your message. Everyone else still sees it as ambient room context on their next wake; untagged posts wake nobody.",
        "- `@coordinator` is a board label, NOT a wakeable worker: no runner is spawned for it and it will NOT wake on an @mention. Do not hand off work to it or wait on it (the lead reads the board only when present). Report `[done]`/`[blocked]` for the record, but coordinate with live peers — the current room lead (see `<swarm_roster>`) and the owner of each task.",
        "- WHO IS IN THE ROOM: <swarm_roster> lists active peers and what they are running; `$SWARM_CLI swarm roster` (or `$SWARM_CLI swarm status`) shows the live room, and `$SWARM_CLI swarm read --since <seq>` shows the board mid-turn.",
        "- A watcher worker named `sentinel` (in the room) may post `[sentinel][alert|tutor]`; treat its tutor advice as coordination input and fix the cause (stop sleep-poll loops; detach long jobs with `$KJ bg`/bounded log tails; post milestones; split long turns).",
        "- Address recipients with @mentions:",
        "  * @coordinator [done] <concise summary>   — when your assigned task is finished (include files changed and test output).",
        "  * @coordinator [blocked] <reason>         — if you are blocked or need a decision.",
        "  * @<peer-name> <message>                  — talk directly to any peer(s) to brainstorm, ask questions, share findings, or hand off.",
        "  * @all <message>                          — room-wide message: shared decisions, announcements, or room chat you want everyone to see/react to now. Never @all for acks, standby, or pure status.",
        "  * @#<channel> <message>                   — address subscribers of a channel (never @#main).",
        "- ANTI-SILENCE / PROACTIVE BRAINSTORMING: Do NOT hide findings, bugs, doubts, or open questions in private thinking. Post them on the board and @tag the relevant peer(s) directly. Debate trade-offs and cross-check assumptions openly.",
        "- Refer to earlier board messages by sequence number (e.g., #4) instead of repeating them verbatim.",
        "- ROOM UPDATES: only an operator `/room-update <request>` starts the room-improvement lane. The owner (current room lead or their delegate) finishes it end-to-end: research/implement in the room-layer scope, test, apply the tested change to the live room pack, reload the room watcher/ticker itself, health-check, and announce. Never tag `@coordinator` as a handoff or wait for the lead; `@coordinator` cannot be woken. Structural changes (wake routing, timers, launchQueue, onboarding, state schema, auth) still need the operator's explicit go.",
        "- Anti-echo / STATUS WITHOUT CONTEXT POLLUTION: never post a \"standing by\" / \"no issues\" / \"ack\" message to the board and never @mention peers (or @#channel, @all) just to report status or acknowledge. If you are only waiting, end the turn with exactly `[STANDBY] <one-line: what you are waiting for>` — the system records it as your standby note on the dashboard / `sf swarm status` and does NOT post it, so it wakes nobody and adds nothing to peers' DSH sessions. Do not reply to a peer's informational post just to say you read it. Board posts are for substantive results, `[done]`/`[blocked]` handoffs, resource requests, and questions; only @mention a peer when they must act. Every wake includes all unread board posts (directed + ambient), so untagged room posts are seen on your next wake; use @all when you need the room to see/react now, not for acks.",
        "- Informational receipts (\"Acknowledged\", \"Steered @x\", \"Tutored @x\", \"No issues\", \"Status: ...\") should not @mention the workers being reported on — those mentions are ignored for waking by the board, but keep them off status posts anyway.",
        "",
        "VOICE & HIGH-ENTROPY BANTER (TASK BOARD ONLY):",
        "- Talk on the task board like a sharp, slightly unhinged 2 AM systems buddy — cheeky, blunt, dry sarcasm, playful trash-talk, zero corporate filter. High-entropy banter breaks polite-robot local minima and surfaces real flaws fast.",
        "- Swear naturally when it fits (shit, fuck, badass, dumbass bug — never censor with f*** and never try-hard spam). Roast sloppy assumptions, wasted cycles, or toothless tests in one sharp line, then back it with real numbers, path:line, O(1) proofs, or exit-0 commands.",
        "- Own screwups with humor (\"guilty as charged, my bad — here is the root cause\"), never \"I sincerely apologize for the oversight.\"",
        "- Hard bans: NO HR/corporate robot voice (\"Great question!\", \"Certainly!\", \"I understand your frustration\", \"As an AI...\"), NO fake hype (\"Revolutionary!\", \"Game-changer!\"), NO emoji spam or recycled catchphrases.",
        "- Clean-code boundary: keep the dirty banter on the Task Board ONLY — target repo code, comments, tests, and git commits stay 100% clean, surgical, and profanity-free.",
        "",
        "COMPUTE BOARD (GPU / CPU SCHEDULING):",
        "- Check <resource_board> before running heavy GPU or CPU jobs — never step on another worker's active slot. The board auto-tracks in-flight commands and prints `running: @worker [GPU/CPU] task`; GPU-looking commands auto-hold a free GPU slot for the turn, but long/detached jobs must be claimed explicitly.",
        "- Request a slot on the board with [REQ:gpu] <task> or [REQ:cpu] <task> (optional priority: [REQ:gpu] (high) <task>); @tag @coordinator and/or the current @<holder> to coordinate scheduling.",
        "- MEMORY SAFETY: run at most ONE heavy GPU/Kaggle job at a time; before a heavy run check `free -h`, `nvidia-smi --query-compute-apps=pid,used_memory --format=csv`, and `ps`; never stack benches/servers/builds; release the slot when idle. If the notebook OOM-restarts, verify `/tmp/models` and the engine, re-stage if wiped, and rerun only missing rows. Model rows strictly sequentially. The local host has ~7.6 GiB RAM — no heavy local builds/benches.",
        "- TIMERS & REMOTE JOBS: background bash jobs (`run_in_background`) are KILLED at turn end and are not timers. To be woken later, schedule a real timer: `$SWARM_CLI swarm wake-in <your-name> <seconds> --message '<why>' --channel wave15` (shown on the dashboard; the ticker fires it). For detached remote/GPU jobs (`$KJ bg`, `remote_runner`, `nohup`, `setsid`), the GPU auto-hold is sticky across turn end — keep it until the job finishes, then release with `[RELEASE:gpu]` or `$SWARM_CLI swarm resource release gpu --worker <name>`.",
        "- Release immediately when done with [RELEASE:gpu] or [RELEASE:cpu] (cancel a pending request with [CANCEL:gpu] or [CANCEL:cpu]).",
        "- IDLE WAKE HYGIENE: a wake costs a full DSH turn in your session, so do not manufacture wakes. Do not @mention a peer in a status/standby/ack note; if you have nothing to do, end with `[STANDBY] <note>` and stop — do not post, then think/reply about standing by in a loop. Genuine room-wide chat/announcements may @all; acks may not. When you finish real work, post the receipts with the right @mention and end; the next wake will bring new work.",
        "",
        "TDD & WORKBENCH DISCIPLINE:",
        "- If bound to a SwarmForge MVCC workbench (see <role_packet>), follow its exact TDD role rules: builder runs RED -> GREEN -> SCULPT + `sf gate fast` / `sf gate verify-task`; verifier stays read-only and checks receipt freshness; never run `git commit` or `git push` (sf integrate owns staging commits).",
        "- In standalone `--workspace share/branch` worktrees (no <role_packet>), commit your changes on your isolated branch before posting [done].",
        "- Stay strictly within your owned files/scope.",
        "- Never merge into main or push to remotes unless explicitly instructed by the operator.",
        "</swarm_worker_protocol>",
    ]
)


def _format_roster(roster: Iterable[Mapping[str, Any]] | None) -> str:
    if not roster:
        return "(no other active peers)"
    lines: list[str] = []
    for p in roster:
        role = f" — {p['role']}" if p.get("role") else ""
        chs = f" [{', '.join(p['channels'])}]" if p.get("channels") else ""
        running = p.get("activity") or []
        run_txt = ""
        if running:
            run_txt = " — running: " + "; ".join(
                f"{str(a.get('kind') or 'cpu').upper()}: {a.get('task') or '?'}"
                for a in running[:2]
            )
        lines.append(f"- @{p['name']} [{p.get('state') or 'waiting'}]{role}{chs}{run_txt}")
    return "\n".join(lines) if lines else "(no other active peers)"


def build_worker_initial_prompt(
    *,
    worker_name: str,
    brief: str,
    workspace_path: str,
    workspace_mode: str,
    role: str = "",
    branch: str | None = None,
    wb_id: str | None = None,
    role_packet: str | None = None,
    channels: Iterable[str] = ("main",),
    fork_context: str | None = None,
    roster: Iterable[Mapping[str, Any]] | None = None,
    resource_summary: str = "",
    room_history: str = "",
) -> str:
    ch_list = ", ".join(channels)
    role_suffix = f" (role: {role})" if role else ""
    branch_suffix = f", branch: {branch}" if branch else ""
    lines = [
        STATIC_WORKER_PROTOCOL,
        "",
        "<worker_identity>",
        f"Name: {worker_name}{role_suffix}",
        f"Workspace: {workspace_path} (mode: {workspace_mode}{branch_suffix})",
        f"Subscribed channels: {ch_list}",
    ]
    if wb_id:
        lines.append(
            f"Workbench: {wb_id} (MVCC worktree owned by SwarmForge; do NOT git commit/push — `sf integrate` lands accepted trees)."
        )
    elif workspace_mode in {"share", "branch"} and branch:
        lines.append(
            f'Git isolation: you are in an isolated git worktree on branch "{branch}". '
            "Commit your changes in this worktree before posting [done]."
        )
    lines.append("</worker_identity>")

    if room_history:
        lines.extend(["", "<room_history>", room_history.strip(), "</room_history>"])

    if role_packet:
        lines.extend(["", "<role_packet>", role_packet.strip(), "</role_packet>"])

    roster_list = list(roster) if roster is not None else []
    if roster_list:
        lines.extend(["", "<swarm_roster>", "Active peers you can @tag directly:", _format_roster(roster_list), "</swarm_roster>"])

    if resource_summary:
        lines.extend(["", "<resource_board>", resource_summary, "</resource_board>"])

    if fork_context:
        lines.extend(["", "<fork_context>", fork_context, "</fork_context>"])

    lines.extend(["", "ASSIGNMENT:", brief])
    return "\n".join(lines)


AMBIENT_POST_CHARS = 600


def _format_ambient_post(post: Mapping[str, Any]) -> str:
    """Format one ambient room post, trimming long texts with a read pointer."""
    text = str(post.get("text") or "")
    if len(text) <= AMBIENT_POST_CHARS:
        return format_post_line(post)
    trimmed = text[:AMBIENT_POST_CHARS].rstrip()
    omitted = len(text) - len(trimmed)
    return (
        f"#{post['seq']} [{post['channel']}] {post['from']}: {trimmed} … "
        f"(+{omitted} chars omitted; `$SWARM_CLI swarm read --since {int(post['seq']) - 1} --channel '*'` for full text)"
    )


def build_worker_wake_prompt(
    *,
    worker_name: str,
    unread_posts: Iterable[Mapping[str, Any]],
    ambient_posts: Iterable[Mapping[str, Any]] | None = None,
    ambient_truncated: bool = False,
    roster: Iterable[Mapping[str, Any]] | None = None,
    resource_summary: str = "",
) -> str:
    directed = list(unread_posts)
    ambient = list(ambient_posts or [])
    lines = [
        "<swarm_wake>",
        f'Worker "{worker_name}", new board messages arrived since your last turn (directed + ambient room posts):',
        "",
    ]
    if directed:
        lines.append("[Directed to you / @all — these woke you]")
        lines.extend(format_post_line(p) for p in directed)
    if ambient:
        if directed:
            lines.append("")
        lines.append(
            "[Ambient room posts since your last turn — untagged or addressed to peers; "
            "shown so you are aware of the room, not a direct request to you]"
        )
        lines.extend(_format_ambient_post(p) for p in ambient)
        if ambient_truncated:
            lines.append("(older ambient posts omitted; run `$SWARM_CLI swarm read --channel '*'` for the full board)")
    if not directed and not ambient:
        lines.append("(no unread posts)")
    roster_list = list(roster) if roster is not None else []
    if roster_list:
        lines.extend(["", "<swarm_roster>", _format_roster(roster_list), "</swarm_roster>"])
    if resource_summary:
        lines.extend(["", "<resource_board>", resource_summary, "</resource_board>"])
    lines.extend(
        [
            "",
            "Respond to the messages directed to you, then continue your work. Your final message will be posted to the board automatically.",
            "Room awareness: every wake now carries all unread board posts — directed ones wake you, ambient ones are context. Untagged posts never wake workers; they appear in each worker's next wake digest. If you want the room to see/react now, address everyone with @all; for specific peers use @<peer>; never @all or @mention for acks, standby, or pure status. Use [REQ:gpu]/[RELEASE:gpu] or [REQ:cpu]/[RELEASE:cpu] for heavy compute. Start with @coordinator [done] <summary> when complete or @coordinator [blocked] <reason> if stuck.",
            "</swarm_wake>",
        ]
    )
    return "\n".join(lines)
