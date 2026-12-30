"""Pure-stdlib multi-agent task board and worker orchestration engine for SwarmForge Lite.

Provides shared channels, @mention routing, isolated git worktrees, detached
`dsh --profile headless --json` worker execution with session resumption and
model switching, live TTFT/tok/s telemetry, and a real-time SSE Web UI.
"""

from __future__ import annotations

__all__ = [
    "archive",
    "board",
    "diagnostics",
    "dshstats",
    "manager",
    "models",
    "prompts",
    "runner",
    "store",
    "watch",
    "workspace",
]
