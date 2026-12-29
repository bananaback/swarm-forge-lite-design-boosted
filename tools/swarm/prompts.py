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
        "BOARD COMMUNICATION RULES:",
        "- Your final response for this turn is posted automatically to the shared task board under your name.",
        "- Address recipients with @mentions:",
        "  * @coordinator [done] <concise summary>   — when your assigned task is finished (include files changed and test output).",
        "  * @coordinator [blocked] <reason>         — if you are blocked or need a decision.",
        "  * @<peer-name> <message>                  — to hand off directly to another worker. Do NOT CC @coordinator on peer handoffs.",
        "  * @all <message>                          — broadcast only for shared decisions affecting every worker.",
        "  * @#<channel> <message>                   — address a whole channel (never @#main).",
        "- Refer to earlier board messages by sequence number (e.g., #4) instead of repeating them verbatim.",
        "- Never post empty \"standing by\" / \"ack\" replies that @mention peers or @#channel — omit @mentions when no action is needed so you do not trigger wake loops.",
        "- Stay strictly within your owned files/scope.",
        "- Never merge into main or push to remotes unless explicitly instructed by the operator.",
        "</swarm_worker_protocol>",
    ]
)


def build_worker_initial_prompt(
    *,
    worker_name: str,
    brief: str,
    workspace_path: str,
    workspace_mode: str,
    role: str = "",
    branch: str | None = None,
    channels: Iterable[str] = ("main",),
    fork_context: str | None = None,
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
    if workspace_mode in {"share", "branch"} and branch:
        lines.append(
            f'Git isolation: you are in an isolated git worktree on branch "{branch}". '
            "Commit your changes in this worktree before posting [done]."
        )
    lines.append("</worker_identity>")

    if fork_context:
        lines.extend(["", "<fork_context>", fork_context, "</fork_context>"])

    lines.extend(["", "ASSIGNMENT:", brief])
    return "\n".join(lines)


def build_worker_wake_prompt(
    *,
    worker_name: str,
    unread_posts: Iterable[Mapping[str, Any]],
) -> str:
    formatted = "\n".join(format_post_line(p) for p in unread_posts)
    return "\n".join(
        [
            "<swarm_wake>",
            f'Worker "{worker_name}", new board messages arrived since your last turn:',
            "",
            formatted,
            "",
            "Respond to the request above and continue your work. Your final message will be posted to the board automatically.",
            "Remember: start with @coordinator [done] <summary> when complete, @coordinator [blocked] <reason> if stuck, or @<peer> when handing off.",
            "</swarm_wake>",
        ]
    )
