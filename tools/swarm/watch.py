"""Dead-simple real-time SSE Task Board + Live Worker Stream Web UI (pure stdlib)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from swarm.board import DEFAULT_CHANNEL
from swarm.diagnostics import diagnose_swarm
from swarm.manager import SwarmManager
from swarm.resources import create_resource_state, list_activity, list_resources
from swarm.store import SwarmStore, is_safe_id, normalize_stale_workers

STATE_RANK = {"working": 0, "waiting": 1, "stopped": 2, "error": 2, "killed": 3}

PROMPT_PASSWORD_ITERATIONS = 200_000
PROMPT_PASSWORD_FILE = Path.home() / ".config" / "swarmforge" / "prompt_password"


def hash_prompt_password(password: str, iterations: int = PROMPT_PASSWORD_ITERATIONS) -> str:
    """Return a self-describing PBKDF2-SHA256 hash spec for the operator password."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, int(iterations))
    return f"pbkdf2_sha256${int(iterations)}${salt.hex()}${digest.hex()}"


def load_prompt_password_spec() -> str:
    """Operator password hash spec: env override or local untracked config file."""
    spec = (os.environ.get("SWARM_PROMPT_PASSWORD_HASH") or "").strip()
    if spec:
        return spec
    try:
        if PROMPT_PASSWORD_FILE.is_file():
            return PROMPT_PASSWORD_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def verify_prompt_password(password: str, spec: str) -> bool:
    parts = (spec or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations <= 0 or not password:
        return False
    got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(got, expected)


def _as_list(val: Any) -> list[Any]:
    if not val:
        return []
    return list(val) if isinstance(val, list) else list(val.values())


def _parse_iso_ms(ts: Any) -> int | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        normalized = ts.replace("Z", "+00:00")
        return int(datetime.fromisoformat(normalized).timestamp() * 1000)
    except ValueError:
        return None


def _timers_view(raw: Any) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    for timer in raw or []:
        if not isinstance(timer, dict):
            continue
        due_raw = timer.get("dueAt")
        remaining = 0
        if isinstance(due_raw, str):
            try:
                due = datetime.fromisoformat(due_raw.replace("Z", "+00:00"))
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                remaining = max(0, int((due - now).total_seconds()))
            except ValueError:
                remaining = 0
        out.append({**timer, "remainingSec": remaining})
    out.sort(key=lambda t: str(t.get("dueAt") or ""))
    return out


class _WatchState:
    def __init__(
        self,
        store: SwarmStore,
        default_worker: str | None = None,
        *,
        operator_name: str | None = None,
        operator_role: str | None = None,
    ) -> None:
        self.store = store
        self.default_worker = default_worker
        self.operator_name = (operator_name or os.environ.get("SWARM_OPERATOR_NAME") or "operator").strip() or "operator"
        self.operator_role = (operator_role or os.environ.get("SWARM_OPERATOR_ROLE") or "Operator").strip() or "Operator"

    def operator(self) -> dict[str, str]:
        return {"name": self.operator_name, "role": self.operator_role, "color": "#34d399"}

    def get_active_swarm_id(self) -> str | None:
        active = self.store.read_state().get("activeSwarmId")
        return active if isinstance(active, str) and active else None

    def list_swarms(self) -> dict[str, Any]:
        active_id = self.get_active_swarm_id()
        items: list[dict[str, Any]] = []
        for sid in self.store.list_swarms():
            s = self.store.load_swarm(sid, normalize=True)
            if not s:
                continue
            workers = _as_list(s.get("workers"))
            items.append(
                {
                    "id": s.get("id", sid),
                    "title": s.get("title") or s.get("id", sid),
                    "updatedAt": s.get("updatedAt") or s.get("createdAt") or "",
                    "headSeq": int((s.get("board") or {}).get("headSeq", 0)),
                    "workingCount": sum(1 for w in workers if w.get("state") == "working"),
                    "totalWorkers": len(workers),
                }
            )
        items.sort(key=lambda x: x["updatedAt"], reverse=True)
        return {"activeSwarmId": active_id, "swarms": items}

    def map_workers(self, swarm_id: str, raw_workers: Any) -> list[dict[str, Any]]:
        mapped: list[dict[str, Any]] = []
        for w in _as_list(raw_workers):
            if not isinstance(w, dict):
                continue
            name = str(w.get("name") or "")
            working = w.get("state") == "working"
            ttft_ms = w.get("ttftMs") if working else None
            tok_per_sec = w.get("tokPerSec") if working else None
            mapped.append(
                {
                    "name": name,
                    "role": w.get("role") or "",
                    "wbId": w.get("wbId") or None,
                    "state": w.get("state") or "unknown",
                    "model": w.get("model") or "default",
                    "branch": w.get("branch"),
                    "workspaceMode": w.get("workspaceMode") or "",
                    "turnCount": int(w.get("turnCount") or 0),
                    "stepCount": int(w.get("stepCount") or 0),
                    "lastTool": w.get("lastTool"),
                    "lastError": w.get("lastError"),
                    "lastSeenSeq": int(w.get("lastSeenSeq") or 0),
                    "usage": w.get("usage"),
                    "ttftMs": ttft_ms,
                    "tokPerSec": tok_per_sec,
                    "dshStats": w.get("dshStats") if working else None,
                    "currentRunStartedAt": w.get("currentRunStartedAt"),
                    "standby": w.get("standby") if isinstance(w.get("standby"), dict) else None,
                    "createdAt": w.get("createdAt"),
                }
            )
        mapped.sort(key=lambda x: (STATE_RANK.get(x["state"], 4), x["name"]))
        return mapped

    def get_swarm(self, swarm_id: str | None = None) -> dict[str, Any] | None:
        sid = swarm_id if (swarm_id and is_safe_id(swarm_id)) else self.get_active_swarm_id()
        if not sid or not is_safe_id(sid):
            return None
        s = self.store.load_swarm(sid, normalize=False)
        if not s:
            return None
        normalize_stale_workers(s)
        board = s.get("board") or {}
        raw_res = s.get("resources") if isinstance(s.get("resources"), dict) else create_resource_state()
        return {
            "id": s.get("id", sid),
            "title": s.get("title") or s.get("id", sid),
            "cwd": s.get("cwd") or "",
            "updatedAt": s.get("updatedAt") or s.get("createdAt") or "",
            "headSeq": int(board.get("headSeq", 0)),
            "channels": _as_list(board.get("channels")),
            "resources": list_resources(raw_res),
            "activity": list_activity(raw_res),
            "timers": _timers_view(s.get("timers")),
            "posts": _as_list(board.get("posts")),
            "workers": self.map_workers(sid, s.get("workers")),
            "operator": self.operator(),
        }

    def read_jsonl_tail(self, log_file: Path, limit: int = 180) -> tuple[list[dict[str, Any]], int]:
        try:
            st = log_file.stat()
        except OSError:
            return [], 0
        if st.st_size == 0:
            return [], 0
        max_bytes = min(st.st_size, 4 * 1024 * 1024)
        start = max(0, st.st_size - max_bytes)
        try:
            with open(log_file, "rb") as fh:
                fh.seek(start)
                raw = fh.read(max_bytes)
        except OSError:
            return [], 0
        text = raw.decode("utf-8", errors="replace")
        if start > 0:
            nl = text.find("\n")
            if nl >= 0:
                text = text[nl + 1 :]
        events: list[dict[str, Any]] = []
        for line in [ln for ln in text.splitlines() if ln][-limit:]:
            try:
                parsed = json.loads(line)
                events.append(parsed if isinstance(parsed, dict) else {"type": "raw", "text": line})
            except json.JSONDecodeError:
                events.append({"type": "raw", "text": line})
        return events, st.st_size

    def read_jsonl_delta(
        self, log_file: Path, prev_offset: int
    ) -> tuple[bool, list[dict[str, Any]], int]:
        try:
            st = log_file.stat()
        except OSError:
            return False, [], prev_offset
        if st.st_size < prev_offset:
            events, offset = self.read_jsonl_tail(log_file, 180)
            return True, events, offset
        if st.st_size == prev_offset:
            return False, [], prev_offset
        try:
            with open(log_file, "rb") as fh:
                fh.seek(prev_offset)
                raw = fh.read(st.st_size - prev_offset)
        except OSError:
            return False, [], prev_offset
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return False, [], prev_offset
        complete = raw[:last_nl]
        new_offset = prev_offset + last_nl + 1
        events: list[dict[str, Any]] = []
        for line in complete.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
                events.append(parsed if isinstance(parsed, dict) else {"type": "raw", "text": line})
            except json.JSONDecodeError:
                events.append({"type": "raw", "text": line})
        return False, events, new_offset


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>SwarmForge Taskboard</title>
<style>
  :root {
    --side-bg: #09090b;
    --board-bg: #0c0d10;
    --surface: #121318;
    --surface-hover: #181a22;
    --inset: #090a0d;
    --border: #1e2028;
    --border-hi: #2e313d;
    --text: #ededf0;
    --text-2: #a1a1aa;
    --text-3: #6a6d78;
    --done-green: #22c55e;
    --err-red: #fb7185;
  }
  * { box-sizing: border-box; scrollbar-width: thin; scrollbar-color: #27272d transparent; }
  *::-webkit-scrollbar { width: 6px; height: 6px; }
  *::-webkit-scrollbar-track { background: transparent; }
  *::-webkit-scrollbar-thumb { background: #27272d; border-radius: 999px; }
  *::-webkit-scrollbar-thumb:hover { background: #3f3f48; }
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: var(--side-bg); color: var(--text);
    font: 13px/1.5 -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased; color-scheme: dark;
  }
  code, pre, .mono {
    font-family: "JetBrains Mono", "Geist Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  /* Channels | GPU | CPU | Workers | Taskboard | Live Stream */
  .app { display: grid; grid-template-columns: 200px 190px 190px 220px minmax(0, 1fr) 340px; height: 100vh; overflow: hidden; }
  @media (max-width: 1500px) { .app { grid-template-columns: 180px 170px 170px 200px minmax(0, 1fr) 320px; } }
  @media (max-width: 1220px) { .app { grid-template-columns: 160px 150px 150px 180px minmax(0, 1fr) 280px; } }
  @media (max-width: 980px) { .app { grid-template-columns: 1fr; grid-template-rows: auto auto auto auto 1fr 42vh; } }
  /* Channels column collapses to a slim rail with a right-edge toggle (default collapsed). */
  .app.channels-collapsed { grid-template-columns: 24px 190px 190px 220px minmax(0, 1fr) 340px; }
  @media (max-width: 1500px) { .app.channels-collapsed { grid-template-columns: 24px 170px 170px 200px minmax(0, 1fr) 320px; } }
  @media (max-width: 1220px) { .app.channels-collapsed { grid-template-columns: 24px 150px 150px 180px minmax(0, 1fr) 280px; } }
  @media (max-width: 980px) { .app.channels-collapsed { grid-template-columns: 1fr; grid-template-rows: 26px auto auto auto 1fr 42vh; } }
  .app.channels-collapsed .left-pane .pane-head,
  .app.channels-collapsed .left-pane .pane-scroll { display: none; }
  .app.channels-collapsed .left-pane { background: var(--inset); }
  .pane { display: flex; flex-direction: column; min-height: 0; overflow: hidden; background: var(--side-bg); position: relative; }
  .left-pane { border-right: 1px solid var(--border); overflow: visible; }
  .col-toggle { position: absolute; right: -9px; top: 50%; transform: translateY(-50%); width: 18px; height: 46px; z-index: 30; background: var(--surface); color: var(--text-2); border: 1px solid var(--border-hi); border-radius: 6px; cursor: pointer; font-size: 14px; line-height: 1; display: flex; align-items: center; justify-content: center; padding: 0; }
  .col-toggle:hover { color: var(--text); border-color: var(--text-3); background: var(--surface-hover); }
  .gpu-pane, .cpu-pane, .workers-pane { border-right: 1px solid var(--border); }
  .gpu-pane .pane-scroll, .cpu-pane .pane-scroll, .workers-pane .pane-scroll { padding: 8px; }
  .right-pane { border-left: 1px solid var(--border); }
  .board-pane { background: var(--board-bg); }
  .pane-head {
    height: 46px; padding: 0 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-shrink: 0;
  }
  .pane-scroll { flex: 1; overflow-y: auto; padding: 12px; }
  .brand { font-size: 13px; font-weight: 600; letter-spacing: -0.015em; }
  .live-badge {
    display: inline-flex; align-items: center; gap: 6px; font-size: 11px; color: var(--text-2);
    padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); background: var(--surface);
  }
  .live-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--done-green); transition: transform 0.16s ease; }
  .live-dot.pulse { transform: scale(1.7); }
  .live-badge.off .live-dot { background: var(--err-red); }
  .live-badge.off { color: var(--err-red); border-color: rgba(251,113,133,0.35); }
  select {
    width: 100%; background: var(--surface); color: var(--text);
    border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px;
    font: inherit; font-size: 12px; outline: none;
  }
  .sec-label {
    font-size: 10px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em;
    color: var(--text-3); margin: 14px 4px 6px; display: flex; align-items: center; justify-content: space-between;
  }
  .sec-label:first-child { margin-top: 2px; }
  .chan-btn {
    display: flex; align-items: center; justify-content: space-between; width: 100%;
    padding: 5px 9px; margin-bottom: 1px; border: none; border-radius: 6px;
    background: transparent; color: var(--text-2); cursor: pointer; font: inherit; font-size: 12.5px; text-align: left;
  }
  .chan-btn:hover { background: var(--surface); color: var(--text); }
  .chan-btn.active { background: var(--surface-hover); color: var(--text); font-weight: 500; }
  .muted-num { font-size: 11px; color: var(--text-3); font-variant-numeric: tabular-nums; }
  .link-btn { background: none; border: none; color: var(--text-3); font-size: 10.5px; cursor: pointer; padding: 0; }
  .link-btn:hover { color: var(--text); }
  .res-card { padding: 7px 9px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface); margin-bottom: 5px; }
  .act-head { font-size: 9.5px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase; color: var(--text-3); margin: 8px 4px 4px; }
  .act-row { padding: 5px 6px; border-radius: 6px; cursor: pointer; font-size: 11px; }
  .act-row:hover { background: var(--surface-hover); }
  .act-top { display: flex; align-items: center; gap: 6px; }
  .act-kind { font-size: 9px; font-weight: 700; padding: 1px 4px; border-radius: 4px; border: 1px solid var(--border-hi); color: var(--text-2); flex-shrink: 0; }
  .act-kind.gpu { color: #f59e0b; border-color: rgba(245,158,11,0.35); background: rgba(245,158,11,0.08); }
  .act-worker { font-weight: 700; flex-shrink: 0; }
  .act-task { color: var(--text-2); margin-top: 2px; overflow-wrap: anywhere; }
  .act-cmd { color: var(--text-3); font-size: 10px; margin-top: 2px; white-space: pre-wrap; word-break: break-all; max-height: 48px; overflow: hidden; }
  .act-elapsed { color: var(--text-3); font-variant-numeric: tabular-nums; flex-shrink: 0; margin-left: auto; }
  .res-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .res-name { font-size: 11px; font-weight: 700; letter-spacing: 0.04em; color: var(--text-2); display: flex; align-items: center; gap: 5px; }
  .res-kind { font-size: 9px; font-weight: 700; padding: 1px 4px; border-radius: 4px; border: 1px solid var(--border-hi); color: var(--text-3); }
  .res-free { font-size: 9.5px; font-weight: 700; color: var(--done-green); background: rgba(34,197,94,0.1); border: 1px solid rgba(34,197,94,0.28); border-radius: 999px; padding: 0 6px; }
  .res-held { font-size: 10px; font-weight: 600; color: #f59e0b; background: rgba(245,158,11,0.12); border: 1px solid rgba(245,158,11,0.3); border-radius: 999px; padding: 0 6px; font-variant-numeric: tabular-nums; }
  .res-holder { margin-top: 4px; font-size: 11.5px; font-weight: 600; display: flex; align-items: center; gap: 5px; cursor: pointer; }
  .res-holder:hover { text-decoration: underline; }
  .res-task { margin-top: 2px; font-size: 10.4px; color: var(--text-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .res-queue { margin-top: 4px; font-size: 10.2px; color: var(--text-3); display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .res-qchip { cursor: pointer; padding: 0 5px; border-radius: 4px; background: rgba(255,255,255,0.04); border: 1px solid var(--border); }
  .res-qchip:hover { border-color: var(--border-hi); }
  .worker-card {
    padding: 9px 10px; border: 1px solid transparent; border-left: 3px solid var(--border-hi);
    border-radius: 7px; background: transparent; margin-bottom: 4px; cursor: pointer;
    transition: background 0.12s ease, border-color 0.12s ease;
  }
  .worker-card:hover { background: var(--surface); }
  .worker-card.selected { background: var(--surface-hover); border-color: var(--border-hi); }
  .worker-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .worker-name { font-weight: 600; font-size: 12.5px; display: flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .agent-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
  .state-chip { font-size: 10px; font-weight: 600; padding: 1px 6px; border-radius: 999px; flex-shrink: 0; }
  .state-chip.working { color: #38bdf8; background: rgba(56,189,248,0.12); }
  .state-chip.waiting { color: var(--text-3); background: rgba(255,255,255,0.04); }
  .state-chip.stopped, .state-chip.error { color: var(--err-red); background: rgba(251,113,133,0.12); }
  .state-chip.killed { color: #52525b; background: rgba(255,255,255,0.03); }
  .timer-chip { font-size: 9.5px; font-weight: 600; color: #38bdf8; background: rgba(56,189,248,0.1); border: 1px solid rgba(56,189,248,0.3); border-radius: 999px; padding: 1px 6px; flex-shrink: 0; }
  .worker-model { font-size: 10.5px; color: var(--text-2); margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .wb-pill { display: inline-block; font-size: 9.8px; color: var(--text-2); background: rgba(255,255,255,0.05); border: 1px solid var(--border-hi); border-radius: 4px; padding: 0 5px; margin-top: 3px; }
  .standby-note { font-size: 10px; color: var(--text-3, var(--text-2)); margin-top: 4px; font-style: italic; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; opacity: 0.9; }
  .worker-metrics { font-size: 10.3px; color: var(--text-3); margin-top: 3px; display: flex; flex-wrap: wrap; gap: 7px; font-variant-numeric: tabular-nums; }
  .board-head {
    height: 46px; padding: 0 20px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-shrink: 0; background: var(--board-bg);
  }
  .board-title-wrap { display: flex; align-items: baseline; gap: 10px; min-width: 0; flex: 1; }
  .board-label { font-size: 10.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-3); flex-shrink: 0; }
  .board-title { font-size: 14px; font-weight: 600; letter-spacing: -0.015em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .board-stats { font-size: 11.5px; color: var(--text-3); white-space: nowrap; flex-shrink: 0; font-variant-numeric: tabular-nums; }
  .board-scroll { padding: 16px 20px 44px; }
  .board-pane .jump-btn { bottom: calc(var(--compose-h, 76px) + 12px); }
  .compose-wrap { position: relative; border-top: 1px solid var(--border); background: var(--board-bg); padding: 8px 14px 9px; flex-shrink: 0; }
  .compose-row { display: flex; align-items: flex-end; gap: 6px; max-width: 820px; margin: 0 auto; }
  .compose-channel { background: var(--surface); color: var(--text-2); border: 1px solid var(--border-hi); border-radius: 6px; padding: 6px 5px; font-size: 11px; max-width: 88px; outline: none; height: 36px; flex-shrink: 0; }
  .compose-input { flex: 1; min-width: 0; display: block; background: var(--surface); color: var(--text); border: 1px solid var(--border-hi); border-radius: 7px; padding: 8px 10px; font: inherit; font-size: 12.5px; line-height: 1.45; outline: none; resize: none; min-height: 36px; max-height: 200px; overflow-y: hidden; }
  .compose-input:focus { border-color: var(--text-3); }
  .compose-input::placeholder { color: var(--text-3); }
  .compose-send { background: var(--text); color: #09090b; border: none; border-radius: 7px; padding: 0 13px; height: 36px; font: inherit; font-size: 12px; font-weight: 600; cursor: pointer; flex-shrink: 0; }
  .compose-send:hover { opacity: 0.9; }
  .compose-send:disabled { opacity: 0.45; cursor: default; }
  .compose-emoji { background: var(--surface); color: var(--text); border: 1px solid var(--border-hi); border-radius: 7px; width: 36px; height: 36px; padding: 0; font: inherit; font-size: 16px; line-height: 1; cursor: pointer; flex-shrink: 0; }
  .compose-emoji:hover, .compose-emoji[aria-expanded="true"] { background: var(--surface-hover); }
  .emoji-menu { position: absolute; right: max(14px, calc(50% - 410px)); bottom: calc(100% + 6px); display: none; grid-template-columns: repeat(8, 32px); gap: 2px; padding: 8px; width: 300px; max-width: calc(100vw - 28px); max-height: 240px; overflow-y: auto; overscroll-behavior: contain; align-content: start; background: var(--surface); border: 1px solid var(--border-hi); border-radius: 9px; box-shadow: 0 12px 34px rgba(0,0,0,0.6); z-index: 61; }
  .emoji-menu.open { display: grid; }
  .emoji-label { grid-column: 1 / -1; font-size: 9.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--text-3); padding: 6px 2px 0; text-align: left; }
  .emoji-label:first-child { padding-top: 0; }
  .emoji-item { width: 32px; height: 32px; padding: 0; display: flex; align-items: center; justify-content: center; background: transparent; border: none; border-radius: 6px; font: inherit; font-size: 17px; line-height: 1; cursor: pointer; }
  .emoji-item:hover, .emoji-item:focus { background: var(--surface-hover); outline: none; }
  .compose-hint { max-width: 820px; margin: 5px auto 0; font-size: 10px; color: var(--text-3); min-height: 12px; }
  .compose-hint.err { color: var(--err-red); }
  .mention-menu { position: absolute; left: 50%; transform: translateX(-50%); bottom: calc(100% + 6px); width: min(820px, calc(100% - 28px)); max-height: 250px; overflow-y: auto; background: var(--surface); border: 1px solid var(--border-hi); border-radius: 9px; padding: 4px; box-shadow: 0 12px 34px rgba(0,0,0,0.6); z-index: 60; display: none; }
  .mention-menu.open { display: block; }
  .mention-item { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 6px 9px; border-radius: 6px; cursor: pointer; font-size: 12px; }
  .mention-item.active { background: var(--surface-hover); }
  .mention-name { color: var(--text); font-weight: 600; white-space: nowrap; }
  .mention-hint { color: var(--text-3); font-size: 10.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .mention-empty { color: var(--text-3); font-size: 11px; padding: 6px 9px; }
  .post {
    max-width: 820px; margin: 0 auto 12px; border: 1px solid var(--border); border-left: 3px solid var(--border-hi);
    border-radius: 8px; background: var(--surface); padding: 13px 16px;
  }
  .post.enter { animation: slideIn 0.2s cubic-bezier(0.16, 1, 0.3, 1); }
  .post.welcome { background: linear-gradient(90deg, rgba(52,211,153,0.09), var(--surface) 58%); border-color: rgba(52,211,153,0.32); }
  .prompt-toggle { display: inline-block; margin-top: 8px; background: transparent; border: 1px solid var(--border-hi); color: var(--text-2); border-radius: 5px; padding: 3px 7px; font-size: 10px; cursor: pointer; }
  .prompt-toggle:hover { color: var(--text); background: var(--surface-hover); }
  .prompt-toggle:disabled { opacity: 0.6; cursor: default; }
  .prompt-body { margin: 6px 0 0; padding: 8px 10px; max-height: 340px; overflow: auto; background: var(--inset); border: 1px solid var(--border); border-radius: 6px; font: inherit; font-size: 10.5px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; color: var(--text-2); }
  .roomupd-badge { font-size: 10px; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase; background: rgba(167,139,250,0.15); color: #c4b5fd; border: 1px solid rgba(167,139,250,0.35); border-radius: 4px; padding: 1px 6px; }
  .prompt-unlock-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
  .prompt-key { background: var(--surface); color: var(--text); border: 1px solid var(--border-hi); border-radius: 5px; padding: 4px 7px; font-size: 11px; width: 150px; outline: none; }
  .prompt-key:focus { border-color: var(--text-3); }
  .prompt-unlock { background: var(--text); color: #09090b; border: none; border-radius: 5px; padding: 4px 9px; font-size: 10.5px; font-weight: 600; cursor: pointer; }
  .prompt-unlock:disabled { opacity: 0.5; cursor: default; }
  .prompt-error { color: var(--err-red); font-size: 10px; }
  @keyframes slideIn { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }
  .post-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; font-size: 11.5px; color: var(--text-3); }
  .seq { color: var(--text-2); font-weight: 600; font-variant-numeric: tabular-nums; }
  .author { font-weight: 700; font-size: 12.2px; }
  .author-role { font-size: 9.5px; font-weight: 600; color: var(--text-2); background: rgba(255,255,255,0.05); border: 1px solid var(--border-hi); border-radius: 4px; padding: 0 5px; white-space: nowrap; }
  .ch-tag { font-size: 11px; color: var(--text-3); }
  .done-badge {
    font-size: 10px; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase;
    padding: 1px 6px; border-radius: 4px; color: var(--done-green);
    background: rgba(34,197,94,0.12); border: 1px solid rgba(34,197,94,0.32);
  }
  .err-badge {
    font-size: 10px; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase;
    padding: 1px 6px; border-radius: 4px; color: var(--err-red);
    background: rgba(251,113,133,0.12); border: 1px solid rgba(251,113,133,0.32);
  }
  .post-body { color: #d8d8de; font-size: 13.2px; line-height: 1.58; word-break: break-word; }
  .post-body p { margin: 0 0 6px; }
  .post-body p:last-child { margin-bottom: 0; }
  .post-body strong { color: #f4f4f5; font-weight: 600; }
  .post-body code { font-size: 12px; background: rgba(255,255,255,0.06); padding: 1px 4px; border-radius: 4px; color: #e4e4e7; }
  .post-body pre {
    margin: 7px 0; padding: 9px 11px; background: var(--inset); border: 1px solid var(--border);
    border-radius: 6px; overflow-x: auto; font-size: 11.6px; line-height: 1.48; white-space: pre;
  }
  .mention { font-weight: 600; }
  .stream-head { padding: 9px 14px; border-bottom: 1px solid var(--border); flex-shrink: 0; display: flex; flex-direction: column; gap: 3px; }
  .stream-title-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-width: 0; }
  .stream-title { font-size: 13px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .stream-model { font-size: 10.8px; color: var(--text-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .stream-metrics { font-size: 10.5px; color: var(--text-3); font-variant-numeric: tabular-nums; display: flex; flex-wrap: wrap; gap: 8px; }
  .ev { border: 1px solid var(--border); border-left: 2px solid var(--border-hi); border-radius: 7px; background: var(--surface); padding: 8px 10px; margin-bottom: 8px; font-size: 11.6px; }
  .ev.enter { animation: slideIn 0.18s cubic-bezier(0.16, 1, 0.3, 1); }
  .ev-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 5px; font-size: 10.5px; color: var(--text-3); }
  .ev-kind { font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase; color: var(--text-2); }
  .ev.thinking { background: var(--inset); }
  .ev.tool_call .ev-kind { color: #38bdf8; }
  .ev.tool_result { background: #0a100c; border-color: rgba(34,197,94,0.2); }
  .ev.tool_result .ev-kind { color: var(--done-green); }
  .ev.error { border-color: rgba(251,113,133,0.35); background: rgba(251,113,133,0.04); }
  .ev.error .ev-kind { color: var(--err-red); }
  .ev.final { border-color: rgba(34,197,94,0.3); }
  .ev.final .ev-kind { color: var(--done-green); }
  .ev pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 11.2px; line-height: 1.48; color: #d4d4d8; }
  .empty { color: var(--text-3); text-align: center; padding: 36px 16px; font-size: 12.5px; }
  .jump-btn {
    position: absolute; bottom: 14px; left: 50%; transform: translateX(-50%);
    background: var(--text); color: #09090b; border: none; border-radius: 999px;
    padding: 5px 14px; font: inherit; font-size: 11.5px; font-weight: 600; cursor: pointer;
    box-shadow: 0 6px 24px rgba(0,0,0,0.6); display: none; z-index: 10;
  }
  .jump-btn.show { display: inline-flex; align-items: center; gap: 4px; }
  .files-open-btn { background: var(--surface); color: var(--text-2); border: 1px solid var(--border-hi); border-radius: 6px; padding: 4px 10px; font: inherit; font-size: 11.5px; cursor: pointer; flex-shrink: 0; }
  .files-open-btn:hover { color: var(--text); background: var(--surface-hover); border-color: var(--text-3); }
  .files-overlay { position: fixed; inset: 0; z-index: 200; background: rgba(0,0,0,0.68); display: none; align-items: center; justify-content: center; padding: 18px; }
  .files-overlay.open { display: flex; }
  .files-dialog { width: min(1480px, 100%); height: min(920px, 100%); background: var(--board-bg); border: 1px solid var(--border-hi); border-radius: 10px; box-shadow: 0 24px 70px rgba(0,0,0,0.75); display: flex; flex-direction: column; overflow: hidden; }
  .files-head { display: flex; align-items: center; gap: 8px; padding: 9px 12px; border-bottom: 1px solid var(--border); background: var(--side-bg); flex-wrap: wrap; }
  .files-head .files-title { font-size: 12.5px; font-weight: 600; letter-spacing: -0.01em; margin-right: 4px; }
  .files-roots { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
  .files-root-btn, .files-tool-btn { background: var(--surface); color: var(--text-2); border: 1px solid var(--border-hi); border-radius: 5px; padding: 3px 8px; font: inherit; font-size: 11px; cursor: pointer; }
  .files-root-btn:hover, .files-tool-btn:hover { color: var(--text); background: var(--surface-hover); border-color: var(--text-3); }
  .files-tool-btn.active { color: #09090b; background: var(--text); border-color: var(--text); }
  .files-path { flex: 1 1 220px; min-width: 160px; background: var(--surface); color: var(--text-2); border: 1px solid var(--border-hi); border-radius: 5px; padding: 3px 8px; font: inherit; font-size: 11px; outline: none; }
  .files-path:focus { border-color: var(--text-3); color: var(--text); }
  .files-close { background: transparent; border: 1px solid var(--border-hi); color: var(--text-2); border-radius: 5px; width: 26px; height: 26px; cursor: pointer; font-size: 14px; line-height: 1; }
  .files-close:hover { color: var(--text); background: var(--surface-hover); }
  .files-body { display: grid; grid-template-columns: 290px minmax(0, 1fr); flex: 1; min-height: 0; }
  .files-tree { border-right: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0; background: var(--side-bg); }
  .files-tree-head { padding: 7px 9px; border-bottom: 1px solid var(--border); display: flex; gap: 6px; align-items: center; }
  .files-filter { flex: 1; min-width: 0; background: var(--surface); color: var(--text); border: 1px solid var(--border-hi); border-radius: 5px; padding: 4px 7px; font: inherit; font-size: 11px; outline: none; }
  .files-list { flex: 1; overflow-y: auto; padding: 5px; }
  .files-row { display: flex; align-items: center; gap: 6px; padding: 4px 7px; border-radius: 5px; cursor: pointer; font-size: 11.5px; color: var(--text-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .files-row:hover { background: var(--surface-hover); color: var(--text); }
  .files-row.active { background: var(--surface-hover); color: var(--text); }
  .files-row .ic { flex-shrink: 0; font-size: 11px; }
  .files-row .nm { overflow: hidden; text-overflow: ellipsis; }
  .files-row .sz { margin-left: auto; color: var(--text-3); font-size: 10px; flex-shrink: 0; }
  .files-view { display: flex; flex-direction: column; min-width: 0; min-height: 0; background: var(--board-bg); }
  .files-view-head { display: flex; align-items: center; gap: 8px; padding: 7px 10px; border-bottom: 1px solid var(--border); background: var(--side-bg); flex-wrap: wrap; }
  .files-view-name { font-size: 12px; font-weight: 600; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 46%; }
  .files-meta { font-size: 10.5px; color: var(--text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .files-spacer { flex: 1; }
  .files-view-body { flex: 1; overflow: auto; padding: 14px 18px; min-height: 0; }
  .files-raw { margin: 0; padding: 0; background: transparent; color: var(--text); font-size: 11.5px; line-height: 1.65; white-space: pre; tab-size: 2; }
  .files-raw .ln { color: var(--text-3); user-select: none; display: inline-block; width: 44px; text-align: right; padding-right: 12px; }
  .files-md { font-size: 12.5px; line-height: 1.65; color: var(--text); max-width: 1180px; }
  .files-md h1, .files-md h2, .files-md h3, .files-md h4 { margin: 18px 0 8px; line-height: 1.3; font-weight: 650; }
  .files-md h1 { font-size: 21px; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
  .files-md h2 { font-size: 16px; border-bottom: 1px solid var(--border); padding-bottom: 4px; }
  .files-md h3 { font-size: 13.5px; color: var(--text); }
  .files-md p { margin: 7px 0; }
  .files-md ul, .files-md ol { margin: 6px 0; padding-left: 22px; }
  .files-md li { margin: 2px 0; }
  .files-md code { background: var(--inset); border: 1px solid var(--border); border-radius: 4px; padding: 0 4px; font-size: 11.5px; }
  .files-md pre { background: var(--inset); border: 1px solid var(--border); border-radius: 6px; padding: 10px; overflow-x: auto; margin: 9px 0; }
  .files-md pre code { border: none; padding: 0; background: transparent; }
  .files-md blockquote { margin: 8px 0; padding: 2px 0 2px 10px; border-left: 3px solid var(--border-hi); color: var(--text-2); }
  .files-md a { color: #60a5fa; }
  .files-md table { border-collapse: collapse; margin: 9px 0; font-size: 11px; width: 100%; display: block; overflow-x: auto; }
  .files-md th, .files-md td { border: 1px solid var(--border-hi); padding: 4px 7px; text-align: left; vertical-align: top; }
  .files-md th { background: var(--surface); color: var(--text); font-weight: 600; white-space: nowrap; }
  .files-md tr:nth-child(even) td { background: rgba(255,255,255,0.018); }
  .files-md hr { border: none; border-top: 1px solid var(--border); margin: 14px 0; }
  .files-empty { color: var(--text-3); font-size: 12px; padding: 16px 4px; }
  .files-binary { color: var(--text-2); font-size: 12.5px; padding: 20px 6px; }
  @media (max-width: 860px) { .files-body { grid-template-columns: 1fr; grid-template-rows: 220px minmax(0,1fr); } .files-tree { border-right: none; border-bottom: 1px solid var(--border); } }
</style>
</head>
<body>
<div class="app">
  <aside class="pane left-pane">
    <div class="pane-head">
      <div class="brand">swarm-forge</div>
      <span id="liveBadge" class="live-badge"><span id="liveDot" class="live-dot"></span><span id="liveLabel">Live</span></span>
    </div>
    <div class="pane-scroll">
      <div class="sec-label">Swarm</div>
      <select id="swarmSelect"></select>
      <div class="sec-label">Channels</div>
      <div id="channelList"></div>
    </div>
    <button id="channelToggle" class="col-toggle" type="button" title="Show channels" aria-expanded="false">›</button>
  </aside>
  <aside class="pane gpu-pane">
    <div class="pane-head">
      <div class="brand">GPU</div>
      <span id="gpuHead" class="muted-num mono"></span>
    </div>
    <div class="pane-scroll">
      <div id="gpuResource"></div>
      <div id="gpuActivity"></div>
    </div>
  </aside>
  <aside class="pane cpu-pane">
    <div class="pane-head">
      <div class="brand">CPU</div>
      <span id="cpuHead" class="muted-num mono"></span>
    </div>
    <div class="pane-scroll">
      <div id="cpuResource"></div>
      <div id="cpuActivity"></div>
    </div>
  </aside>
  <aside class="pane workers-pane">
    <div class="pane-head">
      <div class="brand">Workers</div>
      <div style="display:flex;align-items:center;gap:8px">
        <span id="workerLiveCount" class="muted-num mono"></span>
        <button id="toggleKilled" class="link-btn"></button>
      </div>
    </div>
    <div class="pane-scroll">
      <div id="workerList"></div>
    </div>
  </aside>
  <main class="pane board-pane">
    <div class="board-head">
      <div class="board-title-wrap">
        <span class="board-label">Taskboard</span>
        <span id="swarmTitle" class="board-title">Connecting…</span>
      </div>
      <span id="boardStats" class="board-stats mono"></span>
      <button id="filesBtn" class="files-open-btn" type="button" title="Browse and watch files (read-only)">📁 Files</button>
    </div>
    <div id="boardScroll" class="pane-scroll board-scroll"><div id="boardList"></div></div>
    <button id="boardJumpBtn" class="jump-btn">↓ Latest</button>
    <div class="compose-wrap" id="composeWrap">
      <form id="compose" class="compose-row" autocomplete="off">
        <select id="composeChannel" class="compose-channel mono" title="Channel to post in"></select>
        <textarea id="composeInput" class="compose-input" rows="1" maxlength="4000" placeholder="Message the team…" aria-label="Message the team"></textarea>
        <button id="composeEmoji" class="compose-emoji" type="button" title="Insert emoji" aria-label="Insert emoji" aria-haspopup="true" aria-expanded="false">😊</button>
        <button id="composeSend" class="compose-send" type="submit">Send</button>
      </form>
      <div id="composeHint" class="compose-hint mono">Enter to send · Shift+Enter newline · @ to mention (↑↓ choose, Tab complete) · @all wakes everyone · /room-update <task> starts a room-improvement task</div>
      <div id="mentionMenu" class="mention-menu" role="listbox" aria-label="Mention suggestions"></div>
      <div id="emojiMenu" class="emoji-menu" role="group" aria-label="Emoji picker"></div>
    </div>
  </main>
  <aside class="pane right-pane">
    <div class="stream-head">
      <div class="stream-title-row">
        <div id="inspectorTitle" class="stream-title">Live Stream</div>
        <span id="inspectorState" class="state-chip waiting">idle</span>
      </div>
      <div id="inspectorModel" class="stream-model mono">—</div>
      <div id="inspectorMetrics" class="stream-metrics mono"></div>
    </div>
    <div id="streamScroll" class="pane-scroll"><div id="streamList"><div class="empty">Select a worker to stream live blocks.</div></div></div>
    <button id="streamJumpBtn" class="jump-btn">↓ Latest</button>
  </aside>
</div>
<div id="filesOverlay" class="files-overlay" role="dialog" aria-modal="true" aria-label="File browser">
  <div class="files-dialog">
    <div class="files-head">
      <span class="files-title">📁 Files</span>
      <div id="filesRoots" class="files-roots"></div>
      <button id="filesMasterBtn" class="files-root-btn" type="button" title="Open docs/DSH_FEATURE_MASTER_LIST.md from dsh-lite repo">📄 Master List</button>
      <input id="filesPath" class="files-path mono" type="text" spellcheck="false" autocomplete="off" aria-label="Current path" />
      <button id="filesClose" class="files-close" type="button" title="Close (Esc)">✕</button>
    </div>
    <div class="files-body">
      <div class="files-tree">
        <div class="files-tree-head">
          <input id="filesFilter" class="files-filter" type="text" placeholder="Filter this folder…" spellcheck="false" autocomplete="off" />
          <button id="filesUp" class="files-tool-btn" type="button" title="Parent directory">↑ Up</button>
        </div>
        <div id="filesList" class="files-list"><div class="files-empty">Loading…</div></div>
      </div>
      <div class="files-view">
        <div class="files-view-head">
          <span id="filesViewName" class="files-view-name">Select a file</span>
          <span id="filesMeta" class="files-meta mono"></span>
          <span class="files-spacer"></span>
          <button id="filesRendered" class="files-tool-btn" type="button" title="Markdown rendered view">Rendered</button>
          <button id="filesRawBtn" class="files-tool-btn" type="button" title="Raw text view">Raw</button>
          <button id="filesRefresh" class="files-tool-btn" type="button" title="Reload file">↻ Refresh</button>
          <button id="filesAutoBtn" class="files-tool-btn" type="button" title="Auto-reload when file changes (2s)">Auto: off</button>
          <button id="filesCopy" class="files-tool-btn" type="button" title="Copy file content">Copy</button>
        </div>
        <div id="filesBody" class="files-view-body"><div class="files-empty">Pick a file from the tree or a root shortcut above.</div></div>
      </div>
    </div>
  </div>
</div>
<script>
const DEFAULT_WORKER = __DEFAULT_WORKER__;
const AGENT_PALETTE = ['#22d3ee','#fbbf24','#a78bfa','#fb923c','#60a5fa','#f472b6','#818cf8','#facc15','#c084fc','#f87171'];
function agentColor(name) {
  if (!name) return '#a1a1aa';
  if (state.swarm?.operator && name === state.swarm.operator.name) return state.swarm.operator.color || '#34d399';
  if (name === 'coordinator') return '#e4e4e7';
  if (name === 'sentinel') return '#f59e0b';
  if (name === 'system') return '#71717a';
  let h = 2166136261;
  for (let i = 0; i < name.length; i++) { h ^= name.charCodeAt(i); h = Math.imul(h, 16777619); }
  return AGENT_PALETTE[(h >>> 0) % AGENT_PALETTE.length];
}
function stateDotColor(state) {
  switch (state) {
    case 'working': return '#22c55e';
    case 'error': return '#fb7185';
    case 'stopped': return '#a1a1aa';
    case 'killed': return '#3f3f46';
    default: return '#52525b'; // waiting / idle: deliberately grey, not an identity color
  }
}
const state = { swarmId: null, swarm: null, channel: '*', showKilled: false, selectedWorker: DEFAULT_WORKER || null, boardAutoScroll: true, streamAutoScroll: true, workerEvents: [], es: null, lastSidebarKey: '', lastSwarmListKey: '', composeChannel: '', promptKey: '', channelsCollapsed: (() => { try { const v = localStorage.getItem('swarm-channels-collapsed'); return v === null ? true : v === 'true'; } catch (e) { return true; } })() };
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtTime = (iso) => { if (!iso) return ''; const d = new Date(iso); return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' }); };
const fmtTok = (n) => !n ? '0' : n >= 1e6 ? (n/1e6).toFixed(1)+'M' : n >= 1e3 ? (n/1e3).toFixed(1)+'k' : String(n);
const fmtTtft = (ms) => ms == null ? '' : ms >= 1000 ? (ms/1000).toFixed(1)+'s' : ms+'ms';
const fmtCountdown = (iso) => { if (!iso) return 'timer'; const ms = new Date(iso).getTime() - Date.now(); if (Number.isNaN(ms)) return 'timer'; const sec = Math.max(0, Math.ceil(ms/1000)); return sec < 60 ? 'in '+sec+'s' : 'in '+Math.floor(sec/60)+'m '+String(sec%60).padStart(2,'0')+'s'; };
const fmtElapsed = (iso) => { if (!iso) return ''; const sec = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime())/1000)); return sec < 60 ? sec+'s' : Math.floor(sec/60)+'m '+String(sec%60).padStart(2,'0')+'s'; };
const fmtCacheHit = (u) => { if (!u) return ''; const d = (u.inputTokens||0)+(u.cacheReadTokens||0); return d > 0 ? Math.round(((u.cacheReadTokens||0)/d)*100)+'%' : ''; };
const isNearBottom = (el) => (el.scrollHeight - el.scrollTop - el.clientHeight) <= 44;
let pulseTimer = null;
const pulseDot = () => { const d = $('liveDot'); d.classList.add('pulse'); clearTimeout(pulseTimer); pulseTimer = setTimeout(() => d.classList.remove('pulse'), 190); };
function inlineMd(s) {
  const codes = [];
  let t = esc(s).replace(/`([^`]+)`/g, (_, c) => { const i = codes.push('<code>'+c+'</code>')-1; return '\\x00C'+i+'\\x00'; });
  t = t.replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>');
  t = t.replace(/(^|[\\s(\\[])(@#?[a-zA-Z0-9_-]+)/g, (_, pre, tok) => { const c = tok.startsWith('@#') ? '#a1a1aa' : agentColor(tok.slice(1).toLowerCase()); return pre + '<span class="mention" style="color:'+c+'">'+tok+'</span>'; });
  return t.replace(/\\x00C(\\d+)\\x00/g, (_, i) => codes[Number(i)]);
}
function renderMd(raw) {
  const lines = String(raw || '').split('\\n'); let html = ''; let i = 0;
  while (i < lines.length) {
    if (lines[i].trim().startsWith('```')) { i++; const buf = []; while (i < lines.length && !lines[i].trim().startsWith('```')) buf.push(lines[i++]); i++; html += '<pre><code>'+esc(buf.join('\\n'))+'</code></pre>'; continue; }
    if (lines[i].trim() === '') { i++; continue; }
    html += '<p>'+inlineMd(lines[i++])+'</p>';
  }
  return html;
}
function authorRole(name) {
  if (!name) return '';
  if (state.swarm?.operator && name === state.swarm.operator.name) return state.swarm.operator.role || 'Operator';
  if (name === 'coordinator') return 'Coordinator';
  if (name === 'system') return 'System';
  const w = (state.swarm?.workers || []).find((x) => x.name === name);
  return w?.role || '';
}
function isOperatorPost(p) { return Boolean(state.swarm?.operator && p.from === state.swarm.operator.name); }
function isRoomUpdatePost(p) { return /^@[A-Za-z0-9_-]+ \\[room-update\\]/i.test(String(p.text || '').trim()); }
function isDonePost(p) { if (p.from === 'coordinator' || isOperatorPost(p)) return false; const l = (p.text||'').slice(0,140); return l.includes('[done]') || l.includes('[VERIFIED]'); }
function isErrPost(p) { if (p.from === 'coordinator' || isOperatorPost(p)) return false; const l = (p.text||'').slice(0,140); return l.includes('[error]') || l.includes('[blocked]'); }
function buildPostEl(p, animate) {
  const isWelcome = p.kind === 'welcome';
  const color = isWelcome ? '#34d399' : agentColor(p.from);
  const el = document.createElement('article');
  el.id = 'post-'+p.seq; el.className = 'post'+(isWelcome?' welcome':'')+(animate?' enter':''); el.style.borderLeftColor = color;
  const role = authorRole(p.from);
  const roleHtml = role ? '<span class="author-role mono">'+esc(role)+'</span>' : '';
  let promptUi = '';
  if (isWelcome && p.welcome && p.welcome.worker) {
    promptUi = '<button class="prompt-toggle mono" type="button" data-prompt-worker="'+esc(p.welcome.worker)+'" data-prompt-seq="'+p.seq+'">▸ initial prompt (only you can see this)</button><pre class="prompt-body" data-prompt-body="'+p.seq+'" hidden></pre>';
  }
  el.innerHTML = '<div class="post-head"><span class="seq mono">#'+p.seq+'</span><span class="author" style="color:'+color+'">'+esc(p.from)+'</span>'+roleHtml+'<span class="ch-tag">#'+esc(p.channel)+'</span>'+(isRoomUpdatePost(p)?'<span class="roomupd-badge">room update</span>':'')+(isDonePost(p)?'<span class="done-badge">done</span>':'')+(isErrPost(p)?'<span class="err-badge">blocked/err</span>':'')+'<span style="margin-left:auto" class="mono">'+fmtTime(p.timestamp)+'</span></div><div class="post-body">'+renderMd(p.text)+'</div>'+promptUi;
  return el;
}
function updateInspectorHeader() {
  const w = state.swarm?.workers.find((x) => x.name === state.selectedWorker);
  $('inspectorTitle').textContent = state.selectedWorker || 'Live Stream';
  $('inspectorTitle').style.color = state.selectedWorker ? agentColor(state.selectedWorker) : 'var(--text)';
  const st = $('inspectorState');
  if (!w) { st.className='state-chip waiting'; st.textContent='idle'; $('inspectorModel').textContent='—'; $('inspectorMetrics').textContent=''; return; }
  const isW = w.state === 'working' && w.currentRunStartedAt;
  st.className = 'state-chip '+esc(w.state); st.textContent = isW ? fmtElapsed(w.currentRunStartedAt) : w.state;
  $('inspectorModel').textContent = w.model || 'default';
  const parts = [];
  if (isW && w.tokPerSec != null) parts.push(w.tokPerSec+' tok/s');
  if (isW && w.ttftMs != null) parts.push('TTFT '+fmtTtft(w.ttftMs));
  const hit = fmtCacheHit(w.usage); if (hit) parts.push(hit+' cache');
  if (w.usage?.totalTokens) parts.push(fmtTok(w.usage.totalTokens)+' tok');
  parts.push('t'+w.turnCount+'/s'+w.stepCount);
  if (w.lastTool) parts.push(w.lastTool);
  $('inspectorMetrics').textContent = parts.join(' · ');
}
function renderSidebar(force=false) {
  const s = state.swarm; if (!s) return;
  const wc = s.workers.filter((w) => w.state === 'working').length;
  $('swarmTitle').textContent = s.title; $('boardStats').textContent = wc+' live · '+s.posts.length+' posts';
  const wLive = $('workerLiveCount'); if (wLive) wLive.textContent = wc+' live';
  updateInspectorHeader();
  const key = JSON.stringify({ ch: state.channel, sk: state.showKilled, sel: state.selectedWorker, pc: s.posts.length, chans: s.channels.map((c)=>c.name), res: (s.resources||[]).map((r)=>[r.id,r.holder,r.task,r.acquiredAt,r.autoHeld,(r.queue||[]).map((q)=>[q.worker,q.priority])]), act: (s.activity||[]).map((a)=>[a.worker,a.kind,a.task,a.command,a.since]), tm: (s.timers||[]).map((t)=>[t.id,t.worker,t.dueAt,t.message]), ws: s.workers.map((w)=>[w.name,w.role,w.wbId,w.state,w.model,w.turnCount,w.stepCount,w.lastTool,w.tokPerSec,w.ttftMs,w.usage?.cacheReadTokens||0]) });
  if (!force && key === state.lastSidebarKey) return; state.lastSidebarKey = key;
  const counts = {'*': s.posts.length}; for (const p of s.posts) counts[p.channel] = (counts[p.channel]||0)+1;
  const chans = ['*', ...s.channels.map((c)=>c.name)];
  $('channelList').innerHTML = chans.map((name)=>'<button class="chan-btn '+(state.channel===name?'active':'')+'" data-ch="'+esc(name)+'"><span>'+esc(name==='*'?'All':'#'+name)+'</span><span class="muted-num">'+(counts[name]||0)+'</span></button>').join('');
  for (const btn of $('channelList').querySelectorAll('button')) btn.onclick = () => { state.channel = btn.dataset.ch; if (state.channel !== '*') state.composeChannel = state.channel; syncCompose(); renderSidebar(true); renderBoardFull(); };
  const resList = s.resources || [];
  const acts = s.activity || [];
  const cpuActs = acts.filter((a)=> (a.kind || 'cpu') !== 'gpu');
  const gpuActs = acts.filter((a)=> (a.kind || 'cpu') === 'gpu');
  const gpuSlots = resList.filter((r)=> r.id === 'gpu' || r.kind === 'gpu');
  const cpuSlots = resList.filter((r)=> !(r.id === 'gpu' || r.kind === 'gpu'));
  const cmdLine = (a) => {
    const cmd = String(a.command || '').replace(/\\s+/g, ' ').trim();
    return cmd ? '<div class="act-cmd mono" title="'+esc(String(a.command||''))+'">$ '+esc(cmd)+'</div>' : '';
  };
  const slotCard = (r) => {
    const held = Boolean(r.holder); const hc = held ? agentColor(r.holder) : ''; const q = Array.isArray(r.queue) ? r.queue : [];
    const isGpu = r.id === 'gpu' || r.kind === 'gpu';
    const kindActs = isGpu ? gpuActs : cpuActs;
    const gAct = isGpu ? (gpuActs.find((a)=>a.worker === r.holder) || (r.autoHeld ? gpuActs[0] : null)) : null;
    const shownSince = (r.autoHeld && gAct) ? gAct.since : (r.acquiredAt || (gAct ? gAct.since : null));
    const shownTask = gAct ? gAct.task : r.task;
    const busy = !held && kindActs.length > 0;
    const qHtml = q.length ? '<div class="res-queue"><span>Queue:</span>'+q.map((item)=>{ const qc=agentColor(item.worker); const pr=item.priority&&item.priority!=='normal'?' ('+esc(item.priority)+')':''; return '<span class="res-qchip mono" data-pick-w="'+esc(item.worker)+'" style="color:'+qc+'">@'+esc(item.worker)+pr+'</span>'; }).join('')+'</div>' : '';
    const heldHtml = held ? '<div class="res-holder" data-pick-w="'+esc(r.holder)+'" style="color:'+hc+'"><span class="agent-dot" style="background:'+hc+'"></span>@'+esc(r.holder)+(r.autoHeld?' <span class="muted-num">auto</span>':'')+'</div>'+(shownTask?'<div class="res-task" title="'+esc(shownTask)+'">'+esc(shownTask)+'</div>':'')+(gAct?cmdLine(gAct):'') : '';
    const pill = held ? '<span class="res-held mono"'+(shownSince?' data-elapsed-since="'+esc(shownSince)+'"':'')+'>'+(shownSince?fmtElapsed(shownSince):'held')+'</span>' : (busy ? '<span class="res-held mono">'+kindActs.length+' RUNNING</span>' : '<span class="res-free mono">FREE</span>');
    return '<div class="res-card"><div class="res-top"><span class="res-name"><span class="res-kind mono">'+esc((r.kind||'other').toUpperCase())+'</span>'+esc(r.label||r.id.toUpperCase())+'</span>'+pill+'</div>'+heldHtml+qHtml+'</div>';
  };
  const actRows = (items) => items.length ? '<div class="act-head">Running ('+items.length+')</div>'+items.map((a)=>{
    const c = agentColor(a.worker); const k = a.kind || 'cpu';
    return '<div class="act-row" data-pick-w="'+esc(a.worker)+'"><div class="act-top"><span class="act-kind mono '+esc(k)+'">'+esc(k.toUpperCase())+'</span><span class="act-worker" style="color:'+c+'">@'+esc(a.worker)+'</span><span class="act-elapsed mono" data-elapsed-since="'+esc(a.since||'')+'">'+(a.since?fmtElapsed(a.since):'')+'</span></div><div class="act-task" title="'+esc(a.task||'')+'">'+esc(a.task||'(command)')+'</div>'+cmdLine(a)+'</div>';
  }).join('') : '';
  $('gpuResource').innerHTML = gpuSlots.map(slotCard).join('') || '<div class="muted-num" style="padding:2px 4px">No GPU slot</div>';
  $('gpuActivity').innerHTML = actRows(gpuActs);
  $('cpuResource').innerHTML = cpuSlots.map(slotCard).join('') || '<div class="muted-num" style="padding:2px 4px">No CPU slot</div>';
  $('cpuActivity').innerHTML = actRows(cpuActs);
  const gpuHead = $('gpuHead'); if (gpuHead) gpuHead.textContent = gpuActs.length ? gpuActs.length+' running' : (gpuSlots.some((r)=>r.holder) ? 'held' : 'free');
  const cpuHead = $('cpuHead'); if (cpuHead) cpuHead.textContent = cpuActs.length ? cpuActs.length+' running' : (cpuSlots.some((r)=>r.holder) ? 'held' : 'free');
  for (const pick of document.querySelectorAll('#gpuResource [data-pick-w], #cpuResource [data-pick-w], #gpuActivity [data-pick-w], #cpuActivity [data-pick-w]')) pick.onclick = () => { const t=pick.dataset.pickW; if (!t) return; if (state.selectedWorker!==t) { state.selectedWorker=t; state.streamAutoScroll=true; $('streamJumpBtn').classList.remove('show'); connectStream(); } renderSidebar(true); };
  const killed = s.workers.filter((w)=>w.state==='killed');
  const shown = state.showKilled ? s.workers : s.workers.filter((w)=>w.state!=='killed');
  $('toggleKilled').textContent = killed.length ? (state.showKilled ? 'Hide killed' : 'Killed ('+killed.length+')') : '';
  $('workerList').innerHTML = shown.map((w)=>{
    const color = agentColor(w.name); const dot = stateDotColor(w.state); const hit = fmtCacheHit(w.usage); const isW = w.state==='working'&&w.currentRunStartedAt;
    const mp = [];
    if (isW && w.tokPerSec!=null) mp.push('<span title="DSH session-stats decode throughput: decodeTokens / decodeMs">'+esc(w.tokPerSec)+' t/s</span>');
    if (isW && w.ttftMs!=null) mp.push('<span title="DSH session-stats TTFT: step start → first token delta chunk">TTFT '+esc(fmtTtft(w.ttftMs))+'</span>');
    if (hit) mp.push('<span title="cacheReadTokens / (inputTokens + cacheReadTokens)">'+esc(hit)+' hit</span>'); mp.push('<span>t'+esc(w.turnCount)+'/s'+esc(w.stepCount)+'</span>');
    const wbTag = [w.wbId, w.role].filter(Boolean).join(' · ');
    const standbyNote = (w.standby && w.standby.note) ? '<div class="standby-note" title="Out-of-band standby status (not posted to the board; wakes nobody)">💤 standby: '+esc(w.standby.note)+'</div>' : '';
    const wTimers = (s.timers || []).filter((t)=>t.worker===w.name).sort((a,b)=>String(a.dueAt).localeCompare(String(b.dueAt)));
    const nextT = wTimers[0];
    const timerChip = nextT ? '<span class="timer-chip mono" data-countdown-until="'+esc(nextT.dueAt)+'" title="'+esc(nextT.message||'scheduled wake')+'">⏱ '+fmtCountdown(nextT.dueAt)+'</span>' : '';
    return '<div class="worker-card '+(state.selectedWorker===w.name?'selected':'')+'" data-w="'+esc(w.name)+'" style="border-left-color:'+color+'"><div class="worker-top"><div class="worker-name" style="color:'+color+'"><span class="agent-dot" style="background:'+dot+';opacity:'+(w.state==='working'?1:0.55)+'"></span>'+esc(w.name)+'</div>'+timerChip+'<span class="state-chip '+esc(w.state)+' mono"'+(isW?' data-elapsed-since="'+esc(w.currentRunStartedAt)+'"':'')+'>'+(isW?fmtElapsed(w.currentRunStartedAt):esc(w.state))+'</span></div>'+(wbTag?'<div class="wb-pill mono">'+esc(wbTag)+'</div>':'')+'<div class="worker-model mono">'+esc(w.model)+'</div>'+standbyNote+'<div class="worker-metrics mono">'+mp.join('')+'</div></div>';
  }).join('');
  for (const el of $('workerList').querySelectorAll('.worker-card')) el.onclick = () => { if (state.selectedWorker !== el.dataset.w) { state.selectedWorker = el.dataset.w; state.streamAutoScroll = true; $('streamJumpBtn').classList.remove('show'); connectStream(); } renderSidebar(true); };
}
function renderBoardFull() {
  const s = state.swarm; if (!s) return; const sc = $('boardScroll'); const list = $('boardList');
  const posts = state.channel === '*' ? s.posts : s.posts.filter((p)=>p.channel===state.channel);
  const frag = document.createDocumentFragment();
  if (!posts.length) { const e = document.createElement('div'); e.className='empty'; e.textContent='No posts yet.'; frag.appendChild(e); }
  else { for (const p of posts) frag.appendChild(buildPostEl(p, false)); }
  list.replaceChildren(frag);
  if (state.boardAutoScroll) { sc.scrollTop = sc.scrollHeight; $('boardJumpBtn').classList.remove('show'); }
}
function appendPostsLive(newPosts) {
  const sc = $('boardScroll'); const list = $('boardList'); const empty = list.querySelector('.empty'); if (empty) empty.remove();
  let added = false; for (const p of newPosts) { if ($('post-'+p.seq)) continue; if (state.channel !== '*' && p.channel !== state.channel) continue; list.appendChild(buildPostEl(p, true)); added = true; }
  if (!added) return;
  if (state.boardAutoScroll) { requestAnimationFrame(() => { sc.scrollTop = sc.scrollHeight; }); $('boardJumpBtn').classList.remove('show'); } else { $('boardJumpBtn').classList.add('show'); }
}
function extractResultText(e) { const r = e.result ?? e.output ?? e.content ?? e.stdout ?? e.stderr ?? ''; return typeof r === 'string' ? r : JSON.stringify(r, null, 2); }
function buildEventEl(e, animate) {
  const div = document.createElement('div'); const color = agentColor(state.selectedWorker);
  div.className = 'ev '+(e.type||'')+(animate?' enter':'');
  div.style.borderLeftColor = (e.type==='final'||e.type==='tool_result') ? 'var(--done-green)' : (e.type==='error' ? 'var(--err-red)' : color);
  let kind = e.type || 'event'; let txt = '';
  if (e.type === 'thinking') { kind = 'thinking'; txt = e.text || ''; }
  else if (e.type === 'tool_call') { kind = 'tool → '+(e.tool||''); txt = e.input?.command || e.input?.description || e.input?.file_path || JSON.stringify(e.input||{}, null, 2); }
  else if (e.type === 'tool_result') { kind = 'tool ← '+(e.status||'done'); txt = extractResultText(e); }
  else if (e.type === 'text' || e.type === 'final') { kind = e.type; txt = e.text || ''; }
  else if (e.type === 'error') { kind = 'error'; txt = e.error || e.message || e.text || JSON.stringify(e, null, 2); }
  else { txt = e.text || e.message || JSON.stringify(e, null, 2); }
  div.innerHTML = '<div class="ev-head"><span class="ev-kind">'+esc(kind)+'</span><span class="mono">'+esc(e.turn ? ('t'+e.turn+'s'+(e.step||0)) : fmtTime(e.ts))+'</span></div>' + (txt ? '<pre>'+esc(txt)+'</pre>' : '');
  return div;
}
function shouldShowEvent(e) { return Boolean(e && e.type !== 'status' && e.type !== 'session' && e.type !== 'usage'); }
function renderStreamFull() {
  const list = $('streamList'); const sc = $('streamScroll'); const vis = state.workerEvents.filter(shouldShowEvent);
  const frag = document.createDocumentFragment();
  if (!vis.length) { const e = document.createElement('div'); e.className='empty'; e.textContent='No events yet for '+(state.selectedWorker||'worker')+'.'; frag.appendChild(e); }
  else { for (const e of vis) frag.appendChild(buildEventEl(e, false)); }
  list.replaceChildren(frag);
  if (state.streamAutoScroll) { sc.scrollTop = sc.scrollHeight; $('streamJumpBtn').classList.remove('show'); }
}
function appendStreamLive(events) {
  const sc = $('streamScroll'); const list = $('streamList'); let added = false;
  for (const e of events) { state.workerEvents.push(e); if (!shouldShowEvent(e)) continue; const empty = list.querySelector('.empty'); if (empty) empty.remove(); list.appendChild(buildEventEl(e, true)); added = true; }
  while (list.children.length > 260) list.removeChild(list.firstChild);
  if (!added) return;
  if (state.streamAutoScroll) { requestAnimationFrame(() => { sc.scrollTop = sc.scrollHeight; }); $('streamJumpBtn').classList.remove('show'); } else { $('streamJumpBtn').classList.add('show'); }
}
function setLive(ok, label) { $('liveBadge').classList.toggle('off', !ok); $('liveLabel').textContent = label; }
function connectStream() {
  if (state.es) { state.es.close(); state.es = null; }
  if (!state.swarmId) return;
  const qs = new URLSearchParams({ swarm: state.swarmId, limit: '180' });
  if (state.selectedWorker) qs.set('worker', state.selectedWorker);
  const es = new EventSource('/api/stream?'+qs.toString()); state.es = es;
  es.onopen = () => setLive(true, 'Live'); es.onerror = () => setLive(false, 'Retry');
  es.addEventListener('snapshot', (ev) => {
    const s = JSON.parse(ev.data); state.swarm = s; syncCompose();
    if (!state.selectedWorker) {
      const first = s.workers.find((w)=>w.state==='working') || s.workers.find((w)=>w.state!=='killed') || s.workers[0];
      if (first) { state.selectedWorker = first.name; renderSidebar(true); renderBoardFull(); connectStream(); return; }
    }
    renderSidebar(true); renderBoardFull(); pulseDot();
  });
  es.addEventListener('posts', (ev) => {
    const { headSeq, posts } = JSON.parse(ev.data); if (!state.swarm) return; state.swarm.headSeq = headSeq;
    const seen = new Set(state.swarm.posts.map((p)=>p.seq)); const fresh = posts.filter((p)=>!seen.has(p.seq));
    if (fresh.length) { state.swarm.posts.push(...fresh); renderSidebar(); appendPostsLive(fresh); pulseDot(); }
  });
  es.addEventListener('meta', (ev) => {
    const meta = JSON.parse(ev.data); if (!state.swarm) return;
    state.swarm.workers = meta.workers; state.swarm.channels = meta.channels; if (meta.resources) state.swarm.resources = meta.resources; if (meta.activity) state.swarm.activity = meta.activity; if (meta.timers) state.swarm.timers = meta.timers; state.swarm.title = meta.title; state.swarm.headSeq = meta.headSeq;
    syncCompose(); renderSidebar(); pulseDot();
  });
  es.addEventListener('worker_init', (ev) => { state.workerEvents = JSON.parse(ev.data).events || []; renderStreamFull(); pulseDot(); });
  es.addEventListener('worker_events', (ev) => { const d = JSON.parse(ev.data); if (d.events?.length) { appendStreamLive(d.events); pulseDot(); } });
}
async function loadSwarms() {
  const res = await fetch('/api/swarms'); const data = await res.json();
  if (!state.swarmId) state.swarmId = data.activeSwarmId || data.swarms[0]?.id;
  const key = state.swarmId+'|'+data.swarms.map((x)=>x.id+':'+x.workingCount).join(',');
  if (key === state.lastSwarmListKey) return; state.lastSwarmListKey = key;
  $('swarmSelect').innerHTML = data.swarms.map((x)=>'<option value="'+esc(x.id)+'" '+(x.id===state.swarmId?'selected':'')+'>'+esc(x.id)+' · '+x.workingCount+' live</option>').join('');
}
function roomDefaultChannel(s) {
  const names = (s.channels || []).map((c) => c.name);
  if (state.channel !== '*' && names.includes(state.channel)) return state.channel;
  const posts = s.posts || [];
  for (let i = posts.length - 1; i >= 0; i--) { if (names.includes(posts[i].channel)) return posts[i].channel; }
  return names[0] || 'main';
}
const COMPOSE_HELP = 'Enter to send · Shift+Enter newline · @ to mention (↑↓ choose, Tab complete) · @all wakes everyone · /room-update <task> starts a room-improvement task';
let composeHintTimer = null;
let composeMentionQuery = null;
let composeMentionIndex = 0;
let composeMentionItems = [];
let composeMenuMode = 'mention';

function syncCompose() {
  const s = state.swarm; if (!s) return;
  const op = s.operator || { name: 'operator', role: 'Operator' };
  const sel = $('composeChannel'); if (!sel) return;
  const names = (s.channels || []).map((c) => c.name);
  const prev = state.composeChannel || sel.value || '';
  sel.innerHTML = names.map((n) => '<option value="'+esc(n)+'">#'+esc(n)+'</option>').join('');
  const want = names.includes(prev) ? prev : roomDefaultChannel(s);
  sel.value = want; state.composeChannel = want;
  const input = $('composeInput');
  if (input) input.placeholder = 'Message the team as ' + op.name + ' — @ to mention (Tab completes), or /room-update <task>';
  const hint = $('composeHint');
  if (hint && !hint.textContent.trim()) hint.textContent = COMPOSE_HELP;
}
function autoGrowCompose() {
  const el = $('composeInput'); if (!el) return;
  el.style.height = 'auto';
  const full = el.scrollHeight;
  el.style.height = Math.min(Math.max(full, 36), 200) + 'px';
  el.style.overflowY = full > 200 ? 'auto' : 'hidden';
  updateComposeHeight();
}
function updateComposeHeight() {
  const wrap = $('composeWrap'); const pane = document.querySelector('.board-pane');
  if (wrap && pane) pane.style.setProperty('--compose-h', wrap.offsetHeight + 'px');
}
function setComposeHint(text, isErr, holdMs) {
  const el = $('composeHint'); if (!el) return;
  el.textContent = text || ''; el.classList.toggle('err', !!isErr);
  if (composeHintTimer) { clearTimeout(composeHintTimer); composeHintTimer = null; }
  if (holdMs !== 0) {
    composeHintTimer = setTimeout(() => {
      el.textContent = COMPOSE_HELP; el.classList.remove('err'); composeHintTimer = null; updateComposeHeight();
    }, holdMs || 8000);
  }
  updateComposeHeight();
}
function mentionCandidates() {
  const s = state.swarm; if (!s) return [];
  const out = [];
  const workers = (s.workers || []).filter((w) => w.state !== 'killed');
  for (const w of workers) out.push({ value: w.name, kind: 'worker', hint: w.role || w.state || 'worker' });
  const groups = {};
  for (const w of workers) { const m = /^(.+)-(\\d+)$/.exec(w.name || ''); if (m) (groups[m[1]] = groups[m[1]] || []).push(w.name); }
  for (const [g, members] of Object.entries(groups)) {
    if (members.length >= 2 && !workers.some((w) => w.name === g)) out.push({ value: g, kind: 'group', hint: 'group · ' + members.join(', ') });
  }
  out.push({ value: 'all', kind: 'all', hint: 'wake every worker' });
  return out;
}
function fuzzyScore(query, text) {
  const q = String(query || '').toLowerCase(); const t = String(text || '').toLowerCase();
  if (!q) return 0;
  if (t.startsWith(q)) return 1000 - t.length;
  const idx = t.indexOf(q);
  if (idx >= 0) return 600 - idx * 10 - t.length;
  let ti = 0, gaps = 0, first = -1;
  for (let qi = 0; qi < q.length; qi++) {
    const next = t.indexOf(q[qi], ti);
    if (next < 0) return -1;
    if (first < 0) first = next;
    gaps += next - ti; ti = next + 1;
  }
  return 300 - gaps * 5 - first * 2 - t.length;
}
function filteredMentions(query) {
  const scored = mentionCandidates().map((c, i) => ({ c, i, score: fuzzyScore(query, c.value) })).filter((x) => x.score >= 0);
  scored.sort((a, b) => b.score - a.score || a.i - b.i || a.c.value.localeCompare(b.c.value));
  return scored.map((x) => x.c);
}
function mentionContext() {
  const el = $('composeInput'); if (!el) return null;
  const caret = typeof el.selectionStart === 'number' ? el.selectionStart : el.value.length;
  const before = el.value.slice(0, caret);
  const m = /(^|[\\s(])@([A-Za-z0-9_-]*)$/.exec(before);
  if (!m) return null;
  return { start: before.length - m[2].length - 1, end: caret, query: m[2] };
}
function commandContext() {
  const el = $('composeInput'); if (!el) return null;
  const caret = typeof el.selectionStart === 'number' ? el.selectionStart : el.value.length;
  const before = el.value.slice(0, caret);
  const m = /^\\s*\\/([A-Za-z-]*)$/.exec(before);
  if (!m) return null;
  return { start: before.lastIndexOf('/'), end: caret, query: m[1] };
}
function commandCandidates() {
  return [{ value: 'room-update', kind: 'command', hint: 'start a room-improvement task (pings @atlas)' }];
}
function filteredCommands(query) {
  const scored = commandCandidates().map((c, i) => ({ c, i, score: fuzzyScore(query, c.value) })).filter((x) => x.score >= 0);
  scored.sort((a, b) => b.score - a.score || a.i - b.i);
  return scored.map((x) => x.c);
}
function closeMentionMenu() {
  composeMentionItems = []; composeMentionQuery = null; composeMenuMode = 'mention';
  const menu = $('mentionMenu'); if (menu) { menu.classList.remove('open'); menu.innerHTML = ''; }
}
function moveMention(delta) {
  if (!composeMentionItems.length) return;
  composeMentionIndex = (composeMentionIndex + delta + composeMentionItems.length) % composeMentionItems.length;
  const menu = $('mentionMenu'); if (!menu) return;
  menu.querySelectorAll('.mention-item').forEach((el, i) => { el.classList.toggle('active', i === composeMentionIndex); el.setAttribute('aria-selected', String(i === composeMentionIndex)); });
  const active = menu.querySelector('.mention-item.active'); if (active) active.scrollIntoView({ block: 'nearest' });
}
function updateMentionMenu() {
  const el = $('composeInput'); const menu = $('mentionMenu'); if (!el || !menu) return;
  const cmd = commandContext();
  const ctx = cmd || mentionContext();
  if (!ctx) { closeMentionMenu(); return; }
  composeMenuMode = cmd ? 'command' : 'mention';
  if (ctx.query !== composeMentionQuery) { composeMentionIndex = 0; composeMentionQuery = ctx.query; }
  const items = cmd ? filteredCommands(ctx.query) : filteredMentions(ctx.query);
  if (!items.length) {
    composeMentionItems = [];
    menu.innerHTML = '<div class="mention-empty">' + (cmd ? 'No matching command' : 'No matching agent') + '</div>';
    menu.classList.add('open');
    return;
  }
  composeMentionItems = items.slice(0, 30);
  if (composeMentionIndex >= composeMentionItems.length) composeMentionIndex = 0;
  menu.innerHTML = composeMentionItems.map((c, i) => '<div class="mention-item'+(i === composeMentionIndex ? ' active' : '')+'" data-i="'+i+'" role="option" aria-selected="'+(i === composeMentionIndex)+'"><span class="mention-name mono">'+(cmd ? '/' : '@')+esc(c.value)+'</span><span class="mention-hint">'+esc(c.hint || (c.kind === 'all' ? 'everyone' : 'agent'))+'</span></div>').join('');
  menu.classList.add('open');
  for (const item of menu.querySelectorAll('.mention-item')) item.addEventListener('mousedown', (ev) => { ev.preventDefault(); acceptMention(Number(item.dataset.i)); });
  const active = menu.querySelector('.mention-item.active'); if (active) active.scrollIntoView({ block: 'nearest' });
}
function acceptMention(i) {
  const el = $('composeInput'); if (!el) return;
  const item = composeMentionItems[i];
  const isCmd = composeMenuMode === 'command';
  const ctx = isCmd ? commandContext() : mentionContext();
  if (!item || !ctx) { closeMentionMenu(); return; }
  const before = el.value.slice(0, ctx.start);
  const after = el.value.slice(ctx.end);
  const insertion = (isCmd ? '/' : '@') + item.value + ' ';
  el.value = before + insertion + after;
  const pos = (before + insertion).length;
  el.setSelectionRange(pos, pos);
  closeMentionMenu();
  el.focus(); autoGrowCompose();
}
async function sendCompose() {
  const s = state.swarm; if (!s) return;
  const input = $('composeInput'); const txt = (input?.value || '').trim();
  if (!txt) { input?.focus(); return; }
  const ch = $('composeChannel')?.value || roomDefaultChannel(s);
  const btn = $('composeSend'); if (btn) btn.disabled = true;
  setComposeHint('sending…', false, 0);
  try {
    const res = await fetch('/api/post', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ swarm: state.swarmId, channel: ch, text: txt }) });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok || !data.post) { setComposeHint(data.error || ('send failed (' + res.status + ')'), true); return; }
    const p = data.post;
    if (input) input.value = '';
    closeMentionMenu(); autoGrowCompose();
    state.boardAutoScroll = true;
    const seen = new Set((state.swarm.posts || []).map((x) => x.seq));
    if (!seen.has(p.seq)) { state.swarm.posts.push(p); state.swarm.headSeq = Math.max(state.swarm.headSeq || 0, p.seq); renderSidebar(); appendPostsLive([p]); pulseDot(); }
    const woke = data.woken || []; const queued = data.queued || [];
    const wokeTxt = woke.length ? ' — woke ' + woke.map((n) => '@' + n).join(', ') : '';
    const queuedTxt = queued.length ? ' — queued for ' + queued.map((n) => '@' + n).join(', ') : '';
    setComposeHint('#' + p.seq + ' posted to #' + p.channel + (wokeTxt || queuedTxt || ' — no @mentions; workers see it on their next wake (use @all to wake now)'));
    input?.focus();
  } catch (e) {
    setComposeHint('send failed: ' + String(e?.message || e), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}
$('compose').onsubmit = (e) => { e.preventDefault(); sendCompose(); };
$('composeChannel').onchange = (e) => { state.composeChannel = e.target.value; };
const EMOJI_GROUPS = [
  { label: "Favorites", emojis: ['😀','😂','😅','😊','😎','🤔','😭','😡','🥳','🤝','👍','👎','👏','🙏','🔥','✅','❌','⚠️','❤️','🕯️','🚀','🎉','💡','👀','🤖','🧠','🛠️','📌','🐛','💩','☕','🍕','🎯','⚡','🧪','📈','📉','🧹','🫡','😴'] },
  { label: "Faces", emojis: ['😃','😄','😁','😆','😉','😋','😍','🥰','😘','😗','😙','😚','🙂','🙃','😐','😑','😶','😏','😒','🙄','😬','😮','😯','😲','😳','🥺','😦','😧','😨','😰','😥','😢','😱','😖','😣'] },
  { label: "People & Gestures", emojis: ['👋','🤚','🖐️','✋','🖖','👌','🤌','🤏','✌️','🤞','🤟','🤘','🤙','👈','👉','👆','👇','☝️','✊','👊','🤛','🤜','💪','🦾','🦵','🦶','👂','👃','🧑‍💻','👨‍💻'] },
  { label: "Work & Dev", emojis: ['💻','🖥️','⌨️','🖱️','🖨️','📱','📟','☎️','📞','📠','📡','🔋','🔌','🔍','🔎','🔧','🔨','⚙️','🧰','🧲','⚗️','🔬','🔭','🩺','📊','📋','📝','📖','📚','📁','📂','🗂️','🗃️','🗄️','📦','📫','📬','📭','📮','🏷️','💬','💭','🗯️','🗨️'] },
  { label: "Nature & Weather", emojis: ['✨','🌟','⭐','🌙','🌛','🌜','☀️','🌤️','⛅','🌥️','☁️','🌦️','🌧️','⛈️','🌩️','🌨️','❄️','☃️','⛄','🌬️','💨','🌪️','🌫️','🌈','☔','☂️','💧','💦','🌊','🌋','🌍'] },
  { label: "Food & Drink", emojis: ['🍎','🍏','🍊','🍋','🍌','🍉','🍇','🍓','🫐','🍈','🍒','🍑','🥭','🍍','🥥','🥝','🍅','🍆','🥑','🥦'] },
  { label: "Animals", emojis: ['🐶','🐱','🐭','🐹','🐰','🦊','🐻','🐼','🐨','🐯','🦁','🐮','🐷','🐸','🐵','🙈','🙉','🙊','🐒','🐔'] }
];
const EMOJIS = EMOJI_GROUPS.flatMap((g) => g.emojis);
function closeEmojiMenu() {
  const menu = $('emojiMenu'); const btn = $('composeEmoji');
  if (menu) menu.classList.remove('open');
  if (btn) btn.setAttribute('aria-expanded', 'false');
}
function insertEmoji(ch) {
  const el = $('composeInput'); if (!el || !ch) return;
  const start = typeof el.selectionStart === 'number' ? el.selectionStart : el.value.length;
  const end = typeof el.selectionEnd === 'number' ? el.selectionEnd : el.value.length;
  el.value = el.value.slice(0, start) + ch + el.value.slice(end);
  const pos = start + ch.length;
  el.focus();
  try { el.setSelectionRange(pos, pos); } catch (e) {}
  autoGrowCompose();
}
const composeEmojiBtn = $('composeEmoji');
const composeEmojiMenu = $('emojiMenu');
if (composeEmojiMenu) {
  composeEmojiMenu.innerHTML = EMOJI_GROUPS.map((g) => '<div class="emoji-label">'+g.label+'</div>' + g.emojis.map((e) => '<button class="emoji-item" type="button" data-emoji="'+e+'" aria-label="Insert '+e+'">'+e+'</button>').join('')).join('');
}
if (composeEmojiBtn && composeEmojiMenu) {
  composeEmojiBtn.addEventListener('mousedown', (e) => { e.preventDefault(); });
  composeEmojiMenu.addEventListener('mousedown', (e) => {
    const item = e.target && e.target.closest ? e.target.closest('.emoji-item') : null;
    if (item) e.preventDefault();
  });
  composeEmojiBtn.addEventListener('click', (e) => {
    e.preventDefault(); e.stopPropagation();
    const open = composeEmojiMenu.classList.contains('open');
    closeMentionMenu();
    if (open) { closeEmojiMenu(); return; }
    composeEmojiMenu.classList.add('open');
    composeEmojiBtn.setAttribute('aria-expanded', 'true');
  });
  composeEmojiMenu.addEventListener('click', (e) => {
    const item = e.target && e.target.closest ? e.target.closest('.emoji-item') : null;
    if (!item) return;
    e.preventDefault(); insertEmoji(item.dataset.emoji || '');
  });
  composeEmojiMenu.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); closeEmojiMenu(); $('composeInput')?.focus(); }
  });
  document.addEventListener('click', (e) => {
    if (!composeEmojiMenu.classList.contains('open')) return;
    const t = e.target;
    if (t && (composeEmojiMenu.contains(t) || composeEmojiBtn.contains(t))) return;
    closeEmojiMenu();
  });
}
const composeInput = $('composeInput');
composeInput.addEventListener('input', () => { closeEmojiMenu(); autoGrowCompose(); updateMentionMenu(); const hint = $('composeHint'); if (hint && hint.classList.contains('err')) setComposeHint(COMPOSE_HELP, false, 0); });
composeInput.addEventListener('click', updateMentionMenu);
composeInput.addEventListener('keyup', (e) => { if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) updateMentionMenu(); });
composeInput.addEventListener('blur', () => setTimeout(closeMentionMenu, 120));
composeInput.addEventListener('keydown', (e) => {
  if (e.isComposing) return;
  if (e.key === 'Escape' && composeEmojiMenu && composeEmojiMenu.classList.contains('open')) { e.preventDefault(); closeEmojiMenu(); return; }
  const menu = $('mentionMenu'); const open = menu && menu.classList.contains('open');
  if (open) {
    if (e.key === 'ArrowDown') { e.preventDefault(); moveMention(1); return; }
    if (e.key === 'ArrowUp') { e.preventDefault(); moveMention(-1); return; }
    if (e.key === 'Tab') { if (composeMentionItems.length) { e.preventDefault(); acceptMention(composeMentionIndex); } else { closeMentionMenu(); } return; }
    if (e.key === 'Enter' && !e.shiftKey) { if (composeMentionItems.length) { e.preventDefault(); acceptMention(composeMentionIndex); return; } }
    if (e.key === 'Escape') { e.preventDefault(); closeMentionMenu(); return; }
  }
  if (e.key === 'Enter' && !e.shiftKey && !e.altKey) { e.preventDefault(); sendCompose(); }
});
window.addEventListener('resize', autoGrowCompose);
autoGrowCompose();
async function requestPrompt(btn, body, worker, key) {
  btn.disabled = true; btn.textContent = 'unlocking…';
  try {
    const res = await fetch('/api/prompt?swarm='+encodeURIComponent(state.swarmId || '')+'&worker='+encodeURIComponent(worker), { headers: { 'X-Swarm-Prompt-Password': key } });
    const data = await res.json().catch(() => ({}));
    if (res.status === 403) { btn.textContent = '▸ initial prompt (only you can see this)'; return 'auth'; }
    if (!res.ok || !data.prompt) { btn.textContent = '▸ initial prompt unavailable'; return 'missing'; }
    body.textContent = data.prompt; body.dataset.loaded = '1'; body.hidden = false; btn.textContent = '▾ initial prompt (only you can see this)'; return 'ok';
  } catch (e) {
    btn.textContent = '▸ initial prompt unavailable'; return 'error';
  } finally { btn.disabled = false; }
}
function openPromptUnlock(btn, body, worker) {
  const post = btn.closest('.post'); if (!post) return;
  let row = post.querySelector('.prompt-unlock-row');
  if (!row) {
    row = document.createElement('div'); row.className = 'prompt-unlock-row';
    row.innerHTML = '<input class="prompt-key mono" type="password" placeholder="operator password" autocomplete="off" spellcheck="false" /><button class="prompt-unlock mono" type="button">Unlock</button><span class="prompt-error mono"></span>';
    body.parentNode.insertBefore(row, body);
    const input = row.querySelector('.prompt-key'); const go = row.querySelector('.prompt-unlock'); const err = row.querySelector('.prompt-error');
    const attempt = async () => {
      const key = input.value; if (!key) { input.focus(); return; }
      go.disabled = true; err.textContent = '';
      const status = await requestPrompt(btn, body, worker, key);
      go.disabled = false;
      if (status === 'ok') { state.promptKey = key; row.remove(); }
      else if (status === 'auth') { err.textContent = 'wrong password'; input.select(); }
      else { err.textContent = status === 'missing' ? 'no prompt stored' : 'unavailable'; }
    };
    go.onclick = attempt;
    input.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); attempt(); } };
    input.focus();
  } else { row.querySelector('.prompt-key').focus(); }
}
document.addEventListener('click', async (ev) => {
  const btn = ev.target && ev.target.closest ? ev.target.closest('.prompt-toggle') : null;
  if (!btn) return;
  const seq = btn.dataset.promptSeq; const worker = btn.dataset.promptWorker || '';
  const post = btn.closest('.post'); if (!post) return;
  const body = post.querySelector('[data-prompt-body="'+seq+'"]'); if (!body) return;
  if (!body.hidden) { body.hidden = true; btn.textContent = '▸ initial prompt (only you can see this)'; return; }
  if (body.dataset.loaded === '1') { body.hidden = false; btn.textContent = '▾ initial prompt (only you can see this)'; return; }
  if (!state.promptKey) { openPromptUnlock(btn, body, worker); return; }
  const status = await requestPrompt(btn, body, worker, state.promptKey);
  if (status === 'auth') { state.promptKey = ''; openPromptUnlock(btn, body, worker); }
});
function wireAutoScroll(scrollId, btnId, key) {
  const sc = $(scrollId); const btn = $(btnId);
  sc.addEventListener('scroll', () => { if (isNearBottom(sc)) { state[key]=true; btn.classList.remove('show'); } else { state[key]=false; btn.classList.add('show'); } });
  btn.onclick = () => { state[key]=true; sc.scrollTop = sc.scrollHeight; btn.classList.remove('show'); };
}

const fstate = { open: false, path: '', parent: null, roots: [], entries: [], selected: null, file: null, rendered: true, auto: false, timer: null, filter: '' };
const fEsc = (s) => esc(s);
const fmtBytes = (n) => { if (n == null) return ''; if (n < 1024) return n + ' B'; if (n < 1024*1024) return (n/1024).toFixed(1) + ' KB'; return (n/1024/1024).toFixed(1) + ' MB'; };
const fBase = (p) => String(p || '').split('/').pop() || p;
function fInlineMd(raw) {
  const codes = [];
  let t = fEsc(String(raw || ''));
  t = t.replace(/`([^`]+)`/g, (_, c) => { const i = codes.push('<code>' + c + '</code>') - 1; return '\\u0000C' + i + '\\u0000'; });
  t = t.replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>');
  t = t.replace(/\\[([^\\]]+)\\]\\((https?:[^)\\s]+)\\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return t.replace(/\\u0000C(\\d+)\\u0000/g, (_, i) => codes[Number(i)]);
}
function fTableRow(line) { return line.trim().replace(/^\\|/, '').replace(/\\|$/, '').split('|').map((c) => c.trim()); }
function fRenderMd(text) {
  const lines = String(text || '').split('\\n'); const out = []; let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^\\s*```/.test(line)) {
      const buf = []; i++;
      while (i < lines.length && !/^\\s*```/.test(lines[i])) buf.push(lines[i++]);
      i++; out.push('<pre><code>' + fEsc(buf.join('\\n')) + '</code></pre>'); continue;
    }
    if (line.includes('|') && i + 1 < lines.length && /^\\s*\\|?\\s*:?-{2,}:?\\s*(\\|\\s*:?-{2,}:?\\s*)+\\|?\\s*$/.test(lines[i + 1])) {
      const head = fTableRow(line); i += 2; const rows = [];
      while (i < lines.length && lines[i].includes('|') && lines[i].trim() !== '') { rows.push(fTableRow(lines[i])); i++; }
      let html = '<table><thead><tr>' + head.map((c) => '<th>' + fInlineMd(c) + '</th>').join('') + '</tr></thead><tbody>';
      for (const row of rows) html += '<tr>' + row.map((c) => '<td>' + fInlineMd(c) + '</td>').join('') + '</tr>';
      out.push(html + '</tbody></table>'); continue;
    }
    const hm = /^(#{1,6})\\s+(.*)$/.exec(line);
    if (hm) { const lv = hm[1].length; out.push('<h' + lv + '>' + fInlineMd(hm[2]) + '</h' + lv + '>'); i++; continue; }
    if (/^\\s*([-*_])(\\s*\\1){2,}\\s*$/.test(line)) { out.push('<hr />'); i++; continue; }
    if (/^\\s*>\\s?/.test(line)) { const buf = []; while (i < lines.length && /^\\s*>\\s?/.test(lines[i])) buf.push(lines[i++].replace(/^\\s*>\\s?/, '')); out.push('<blockquote>' + fInlineMd(buf.join(' ')) + '</blockquote>'); continue; }
    if (/^\\s*[-*+]\\s+/.test(line)) { const items = []; while (i < lines.length && /^\\s*[-*+]\\s+/.test(lines[i])) items.push(lines[i++].replace(/^\\s*[-*+]\\s+/, '')); out.push('<ul>' + items.map((x) => '<li>' + fInlineMd(x) + '</li>').join('') + '</ul>'); continue; }
    if (/^\\s*\\d+[.)]\\s+/.test(line)) { const items = []; while (i < lines.length && /^\\s*\\d+[.)]\\s+/.test(lines[i])) items.push(lines[i++].replace(/^\\s*\\d+[.)]\\s+/, '')); out.push('<ol>' + items.map((x) => '<li>' + fInlineMd(x) + '</li>').join('') + '</ol>'); continue; }
    if (line.trim() === '') { i++; continue; }
    const buf = [];
    while (i < lines.length && lines[i].trim() !== '' && !/^(#{1,6}\\s|\\s*```|\\s*>|\\s*[-*+]\\s+|\\s*\\d+[.)]\\s+)/.test(lines[i]) && !(lines[i].includes('|') && i + 1 < lines.length && /^\\s*\\|?\\s*:?-{2,}:?/.test(lines[i + 1]))) buf.push(lines[i++]);
    out.push('<p>' + fInlineMd(buf.join(' ')) + '</p>');
  }
  return out.join('\\n');
}
function fMarkdownFile(name) { const l = String(name || '').toLowerCase(); return l.endsWith('.md') || l.endsWith('.markdown'); }
function fRenderRaw(content) {
  const lines = String(content || '').split('\\n'); const capped = lines.slice(0, 5000);
  let html = '<pre class="files-raw">';
  for (let i = 0; i < capped.length; i++) html += '<span class="ln">' + (i + 1) + '</span>' + fEsc(capped[i]) + (i < capped.length - 1 ? '\\n' : '');
  html += '</pre>';
  if (lines.length > 5000) html += '<div class="files-empty">… ' + (lines.length - 5000) + ' more lines (use Copy or Raw for full content)</div>';
  return html;
}
function fRenderRoots() {
  const el = $('filesRoots'); if (!el) return;
  el.innerHTML = fstate.roots.map((r) => '<button class="files-root-btn" type="button" data-root="' + fEsc(r.path) + '" title="' + fEsc(r.path) + '">' + fEsc(r.name) + '</button>').join('');
  el.querySelectorAll('[data-root]').forEach((b) => { b.onclick = () => void filesLoad(b.dataset.root); });
}
function fRenderList() {
  const el = $('filesList'); if (!el) return;
  const q = (fstate.filter || '').toLowerCase();
  const rows = fstate.entries.filter((e) => !q || e.name.toLowerCase().includes(q));
  if (!rows.length) { el.innerHTML = '<div class="files-empty">' + (fstate.entries.length ? 'No matches.' : 'Empty folder.') + '</div>'; return; }
  el.innerHTML = rows.map((e) => '<div class="files-row' + (fstate.selected === e.path ? ' active' : '') + '" data-path="' + fEsc(e.path) + '" data-type="' + e.type + '" title="' + fEsc(e.path) + '"><span class="ic">' + (e.type === 'dir' ? '📁' : '📄') + '</span><span class="nm">' + fEsc(e.name) + '</span><span class="sz">' + (e.type === 'dir' ? '' : fmtBytes(e.size)) + '</span></div>').join('');
  el.querySelectorAll('.files-row').forEach((row) => {
    row.onclick = () => { const p = row.dataset.path; if (row.dataset.type === 'dir') void filesLoad(p); else void filesOpenFile(p); };
  });
}
function fRenderView() {
  const nameEl = $('filesViewName'); const metaEl = $('filesMeta'); const body = $('filesBody');
  const f = fstate.file;
  if (!f) { nameEl.textContent = 'Select a file'; metaEl.textContent = ''; body.innerHTML = '<div class="files-empty">Pick a file from the tree or a root shortcut above.</div>'; return; }
  nameEl.textContent = f.name || fBase(f.path);
  nameEl.title = f.path;
  metaEl.textContent = fmtBytes(f.size) + ' · ' + (f.mtime ? new Date(f.mtime).toLocaleString() : '') + (f.truncated ? ' · truncated at 2 MB' : '') + (f.binary ? ' · binary' : '');
  $('filesRendered').classList.toggle('active', !!f.markdown && fstate.rendered);
  $('filesRawBtn').classList.toggle('active', !f.markdown || !fstate.rendered);
  $('filesRendered').disabled = !f.markdown;
  if (f.binary) { body.innerHTML = '<div class="files-binary">Binary file (' + fmtBytes(f.size) + ') — cannot display as text.</div>'; return; }
  if (f.markdown && fstate.rendered) { body.innerHTML = '<div class="files-md">' + fRenderMd(f.content) + '</div>'; }
  else { body.innerHTML = fRenderRaw(f.content); }
  if (f.truncated) body.insertAdjacentHTML('beforeend', '<div class="files-empty">File larger than 2 MB: only the first 2 MB is shown.</div>');
}
async function filesLoad(path) {
  try {
    const res = await fetch('/api/files' + (path ? '?path=' + encodeURIComponent(path) : ''));
    const data = await res.json();
    if (!res.ok) { $('filesList').innerHTML = '<div class="files-empty">' + fEsc(data.error || 'Cannot list directory') + '</div>'; return; }
    fstate.path = data.path; fstate.parent = data.parent; fstate.roots = data.roots || []; fstate.entries = data.entries || []; fstate.filter = '';
    const filter = $('filesFilter'); if (filter) filter.value = '';
    const pinput = $('filesPath'); if (pinput) pinput.value = fstate.path;
    fRenderRoots(); fRenderList();
    if (!fstate.file) fRenderView();
  } catch (e) { $('filesList').innerHTML = '<div class="files-empty">Error: ' + fEsc(e && e.message ? e.message : e) + '</div>'; }
}
async function filesOpenFile(path, silent) {
  try {
    const res = await fetch('/api/file?path=' + encodeURIComponent(path));
    const data = await res.json();
    if (!res.ok) { if (!silent) { fstate.file = null; fRenderView(); $('filesBody').innerHTML = '<div class="files-empty">' + fEsc(data.error || 'Cannot read file') + '</div>'; } return; }
    if (silent && fstate.file && fstate.file.path === data.path && fstate.file.mtimeMs === data.mtimeMs) return;
    fstate.selected = path; fstate.file = data; fstate.rendered = !!data.markdown;
    fRenderList(); fRenderView();
    if (silent) $('filesMeta').textContent += ' · updated';
  } catch (e) { if (!silent) $('filesBody').innerHTML = '<div class="files-empty">Error: ' + fEsc(e && e.message ? e.message : e) + '</div>'; }
}
async function filesRefreshCurrent() { if (fstate.selected) await filesOpenFile(fstate.selected); }
function filesSetAuto(on) {
  fstate.auto = on;
  const btn = $('filesAutoBtn'); if (btn) { btn.textContent = 'Auto: ' + (on ? 'on' : 'off'); btn.classList.toggle('active', on); }
  if (fstate.timer) { clearInterval(fstate.timer); fstate.timer = null; }
  if (on) fstate.timer = setInterval(() => { if (fstate.open && fstate.selected && fstate.auto) void filesOpenFile(fstate.selected, true); }, 2000);
}
function filesOpenOverlay() {
  fstate.open = true; $('filesOverlay').classList.add('open');
  if (!fstate.roots.length) void filesLoad(fstate.selected ? fstate.path : ''); else fRenderRoots();
  if (!fstate.file && fstate.selected) void filesOpenFile(fstate.selected);
  const pinput = $('filesPath'); if (pinput) pinput.focus();
}
function filesCloseOverlay() {
  fstate.open = false; $('filesOverlay').classList.remove('open');
  if (fstate.timer) { clearInterval(fstate.timer); fstate.timer = null; }
}
wireAutoScroll('boardScroll', 'boardJumpBtn', 'boardAutoScroll');
$('filesBtn').onclick = () => filesOpenOverlay();
$('filesMasterBtn').onclick = async () => {
  fstate.open = true; $('filesOverlay').classList.add('open');
  await filesLoad('');
  const root = (fstate.roots || []).find((r) => r.name === 'dsh-lite repo');
  if (root) { await filesLoad(root.path + '/docs'); await filesOpenFile(root.path + '/docs/DSH_FEATURE_MASTER_LIST.md'); }
};
$('filesClose').onclick = () => filesCloseOverlay();
$('filesOverlay').addEventListener('click', (e) => { if (e.target === $('filesOverlay')) filesCloseOverlay(); });
$('filesPath').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); void filesLoad(e.target.value.trim()); } });
$('filesFilter').addEventListener('input', (e) => { fstate.filter = e.target.value || ''; fRenderList(); });
$('filesUp').onclick = () => { if (fstate.parent) void filesLoad(fstate.parent); };
$('filesRendered').onclick = () => { if (fstate.file && fstate.file.markdown) { fstate.rendered = true; fRenderView(); } };
$('filesRawBtn').onclick = () => { if (fstate.file) { fstate.rendered = false; fRenderView(); } };
$('filesRefresh').onclick = () => void filesRefreshCurrent();
$('filesAutoBtn').onclick = () => filesSetAuto(!fstate.auto);
$('filesCopy').onclick = async () => { if (!fstate.file) return; const b = $('filesCopy'); const old = b.textContent; try { await navigator.clipboard.writeText(fstate.file.content || ''); b.textContent = 'Copied ✓'; } catch (e) { b.textContent = 'Copy failed'; } setTimeout(() => { b.textContent = old; }, 1200); };
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && fstate.open) { e.preventDefault(); e.stopPropagation(); filesCloseOverlay(); } }, true);

wireAutoScroll('streamScroll', 'streamJumpBtn', 'streamAutoScroll');
$('swarmSelect').onchange = (e) => { state.swarmId = e.target.value; state.selectedWorker = null; state.workerEvents = []; state.boardAutoScroll = true; state.streamAutoScroll = true; state.composeChannel = ''; connectStream(); };
$('toggleKilled').onclick = () => { state.showKilled = !state.showKilled; renderSidebar(true); };
function applyChannelCollapse() {
  const app = document.querySelector('.app'); if (!app) return;
  app.classList.toggle('channels-collapsed', !!state.channelsCollapsed);
  const btn = $('channelToggle'); if (btn) { btn.textContent = state.channelsCollapsed ? '›' : '‹'; btn.title = state.channelsCollapsed ? 'Show channels' : 'Hide channels'; btn.setAttribute('aria-expanded', String(!state.channelsCollapsed)); }
}
applyChannelCollapse();
$('channelToggle').onclick = () => { state.channelsCollapsed = !state.channelsCollapsed; try { localStorage.setItem('swarm-channels-collapsed', String(state.channelsCollapsed)); } catch (e) {} applyChannelCollapse(); };
setInterval(() => { for (const el of document.querySelectorAll('[data-elapsed-since]')) el.textContent = fmtElapsed(el.dataset.elapsedSince); for (const el of document.querySelectorAll('[data-countdown-until]')) el.textContent = '⏱ '+fmtCountdown(el.dataset.countdownUntil); updateInspectorHeader(); }, 1000);
setInterval(loadSwarms, 10000);
loadSwarms().then(connectStream);
</script>
</body>
</html>
"""


_FILE_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".ssh", ".gnupg", ".aws", ".kube", ".dsh", ".dsh-lite",
}
_FILE_DENY_NAMES = {
    ".git-credentials", ".credentials.yaml", ".credentials.yml", "credentials.json",
    "id_rsa", "id_ed25519", ".env",
}
_FILE_MAX_BYTES = 2 * 1024 * 1024


def _file_roots(store: SwarmStore, watch_state: _WatchState) -> list[dict[str, str]]:
    """Allowed roots + quick links for the read-only file browser."""
    home = Path.home().resolve()
    candidates: list[tuple[str, Path]] = []
    try:
        swarm = watch_state.get_swarm()
        cwd = (swarm or {}).get("cwd")
        if cwd:
            candidates.append(("Swarm workspace", Path(str(cwd))))
    except Exception:
        pass
    candidates.extend(
        [
            ("dsh-lite repo", home / "repos" / "dsh-lite"),
            ("DSH source", Path("/tmp/deepseek-harness")),
            ("Home", home),
            ("/tmp", Path("/tmp")),
        ]
    )
    extra = (os.environ.get("SWARM_FILES_ROOTS") or "").strip()
    if extra:
        for raw in extra.split(os.pathsep):
            if raw.strip():
                candidates.append((Path(raw).name or raw, Path(raw.strip())))
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, path in candidates:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            continue
        if not resolved.is_dir() or str(resolved) in seen:
            continue
        seen.add(str(resolved))
        out.append({"name": name, "path": str(resolved)})
    return out


def _file_denied(path: Path, store: SwarmStore) -> bool:
    if any(part in _FILE_SKIP_DIRS for part in path.parts):
        return True
    if path.name in _FILE_DENY_NAMES:
        return True
    deny_prefixes = [
        store.home_dir / "prompts",
        Path.home() / ".config" / "swarmforge",
        Path.home() / ".dsh",
        Path.home() / ".dsh-lite",
    ]
    for prefix in deny_prefixes:
        try:
            path.relative_to(prefix.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def _resolve_file_path(raw: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[Path | None, str | None]:
    text = (raw or "").strip()
    if not text:
        return None, "path required"
    try:
        candidate = Path(text).expanduser().resolve()
    except OSError as exc:
        return None, f"invalid path: {exc}"
    allowed = False
    for root in roots:
        try:
            candidate.relative_to(Path(root["path"]).resolve())
            allowed = True
            break
        except (ValueError, OSError):
            continue
    if not allowed:
        return None, "path outside allowed roots"
    if _file_denied(candidate, store):
        return None, "path is restricted"
    return candidate, None


def _iso_mtime(st: os.stat_result) -> tuple[str, int]:
    ms = int(st.st_mtime * 1000)
    dt = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dt, ms


def _file_browser_list(raw_path: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[int, dict[str, Any]]:
    target_raw = raw_path.strip()
    if not target_raw:
        target = Path(roots[0]["path"]) if roots else Path.home()
        target = target.resolve()
    else:
        target, err = _resolve_file_path(target_raw, roots, store)
        if err:
            return 403 if "outside" in err or "restricted" in err else 400, {"error": err}
    if not target.is_dir():
        return 400, {"error": "not a directory"}
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return 403, {"error": f"cannot list directory: {exc}"}
    for child in children:
        if child.name in _FILE_SKIP_DIRS or child.name in _FILE_DENY_NAMES:
            continue
        if _file_denied(child.resolve() if child.exists() else child, store):
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        is_dir = child.is_dir()
        mtime, _ = _iso_mtime(st)
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "type": "dir" if is_dir else "file",
                "size": None if is_dir else int(st.st_size),
                "mtime": mtime,
            }
        )
        if len(entries) >= 1000:
            truncated = True
            break
    parent = None
    if target.parent != target:
        parent_resolved = target.parent.resolve()
        for root in roots:
            try:
                parent_resolved.relative_to(Path(root["path"]).resolve())
                parent = str(parent_resolved)
                break
            except (ValueError, OSError):
                continue
    return 200, {
        "path": str(target),
        "parent": parent,
        "roots": roots,
        "entries": entries,
        "truncated": truncated,
    }


def _file_browser_read(raw_path: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[int, dict[str, Any]]:
    target, err = _resolve_file_path(raw_path, roots, store)
    if err:
        return 403 if "outside" in err or "restricted" in err else 400, {"error": err}
    assert target is not None
    if target.is_dir():
        return 400, {"error": "path is a directory"}
    if not target.is_file():
        return 404, {"error": "file not found"}
    try:
        st = target.stat()
        size = int(st.st_size)
        with open(target, "rb") as fh:
            raw = fh.read(_FILE_MAX_BYTES)
    except OSError as exc:
        return 403, {"error": f"cannot read file: {exc}"}
    mtime, mtime_ms = _iso_mtime(st)
    truncated = size > len(raw)
    binary = b"\x00" in raw[:8192]
    if not binary:
        sample = raw[:8192]
        if sample:
            bad = sum(1 for b in sample if b < 9 or (13 < b < 32))
            binary = bad / len(sample) > 0.10
    lower = target.name.lower()
    if binary:
        return 200, {
            "path": str(target), "name": target.name, "binary": True, "content": "",
            "size": size, "mtime": mtime, "mtimeMs": mtime_ms, "truncated": truncated,
            "markdown": False, "language": "",
        }
    content = raw.decode("utf-8", errors="replace")
    ext = target.suffix.lower().lstrip(".")
    return 200, {
        "path": str(target), "name": target.name, "binary": False, "content": content,
        "size": size, "mtime": mtime, "mtimeMs": mtime_ms, "truncated": truncated,
        "markdown": lower.endswith((".md", ".markdown")), "language": ext,
    }


def _render_html(default_worker: str | None) -> bytes:
    return _HTML_TEMPLATE.replace(
        "__DEFAULT_WORKER__", json.dumps(default_worker)
    ).encode("utf-8")


def create_watch_server(
    store: SwarmStore,
    *,
    host: str = "127.0.0.1",
    port: int = 4177,
    default_worker: str | None = None,
    operator_name: str | None = None,
    operator_role: str | None = None,
    manager: SwarmManager | None = None,
    prompt_password_hash: str | None = None,
) -> ThreadingHTTPServer:
    prompt_password_spec = prompt_password_hash if prompt_password_hash is not None else load_prompt_password_spec()
    watch_state = _WatchState(
        store,
        default_worker=default_worker,
        operator_name=operator_name,
        operator_role=operator_role,
    )
    html_bytes = _render_html(default_worker)
    post_manager = manager

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, data: Any) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _sse_write(self, event: str, data: Any) -> bool:
            chunk = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8")
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def _handle_stream(self, qs: dict[str, list[str]]) -> None:
            swarm_id = (qs.get("swarm") or qs.get("id") or [None])[0] or watch_state.get_active_swarm_id() or ""
            worker = (qs.get("worker") or [""])[0]
            try:
                limit = max(20, min(300, int((qs.get("limit") or ["180"])[0])))
            except ValueError:
                limit = 180

            if not swarm_id:
                swarm_id = "empty"
            elif not is_safe_id(swarm_id):
                self._send_json(400, {"error": "Invalid swarm id"})
                return

            has_worker = bool(worker and is_safe_id(worker))
            swarm_file = store.swarm_path(swarm_id)
            log_file = (store.logs_dir / swarm_id / f"{worker}.jsonl") if has_worker else None

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            last_sig: tuple[int, int] = (0, 0)
            last_head_seq = 0
            last_meta_json = ""
            last_log_offset = 0

            initial = watch_state.get_swarm(swarm_id)
            if initial:
                try:
                    st = swarm_file.stat()
                    last_sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    pass
                last_head_seq = int(initial["headSeq"])
                last_meta_json = json.dumps(
                    {
                        "workers": initial["workers"],
                        "channels": initial["channels"],
                        "resources": initial["resources"],
                        "activity": initial.get("activity") or [],
                        "timers": initial.get("timers") or [],
                        "title": initial["title"],
                        "headSeq": initial["headSeq"],
                    },
                    sort_keys=True,
                )
                if not self._sse_write("snapshot", initial):
                    return
            else:
                empty_snap = {
                    "id": swarm_id,
                    "title": swarm_id,
                    "headSeq": 0,
                    "channels": [],
                    "resources": list_resources(create_resource_state()),
                    "activity": [],
                    "timers": [],
                    "posts": [],
                    "workers": [],
                }
                if not self._sse_write("snapshot", empty_snap):
                    return

            if log_file is not None:
                init_events, last_log_offset = watch_state.read_jsonl_tail(log_file, limit)
                if not self._sse_write("worker_init", {"worker": worker, "events": init_events}):
                    return

            last_ping = time.monotonic()
            while True:
                time.sleep(0.25)
                # Check swarm JSON updates
                try:
                    st = swarm_file.stat()
                    cur_sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    cur_sig = (0, 0)
                if cur_sig != last_sig:
                    last_sig = cur_sig
                    snap = watch_state.get_swarm(swarm_id)
                    if snap:
                        new_posts = [p for p in snap["posts"] if int(p.get("seq", 0)) > last_head_seq]
                        if new_posts:
                            last_head_seq = int(snap["headSeq"])
                            if not self._sse_write(
                                "posts", {"headSeq": snap["headSeq"], "posts": new_posts}
                            ):
                                return
                        meta_obj = {
                            "workers": snap["workers"],
                            "channels": snap["channels"],
                            "resources": snap["resources"],
                            "activity": snap.get("activity") or [],
                            "timers": snap.get("timers") or [],
                            "title": snap["title"],
                            "headSeq": snap["headSeq"],
                        }
                        meta_json = json.dumps(meta_obj, sort_keys=True)
                        if meta_json != last_meta_json:
                            last_meta_json = meta_json
                            if not self._sse_write("meta", meta_obj):
                                return

                # Check worker JSONL updates
                if log_file is not None:
                    reset, events, new_offset = watch_state.read_jsonl_delta(log_file, last_log_offset)
                    last_log_offset = new_offset
                    if reset:
                        if not self._sse_write("worker_init", {"worker": worker, "events": events}):
                            return
                    elif events:
                        if not self._sse_write("worker_events", {"worker": worker, "events": events}):
                            return

                if time.monotonic() - last_ping >= 15.0:
                    last_ping = time.monotonic()
                    try:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path or "/")
            if parsed.path not in {"/api/post", "/api/say"}:
                self._send_json(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0 or length > 64_000:
                self._send_json(400, {"error": "Invalid request body"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON object expected"})
                return
            text = str(payload.get("text") or "").strip()
            if not text:
                self._send_json(400, {"error": "Message text is required"})
                return
            if len(text) > 4000:
                self._send_json(400, {"error": "Message too long (max 4000 chars)"})
                return
            # Explicit room-improvement trigger: only a message that starts with
            # the operator command `/room-update <request>` becomes a room-update
            # task. It posts as `@<current room lead> [room-update] <request>`
            # (operator author) so the room lead is woken and the crew can
            # collaborate visibly. Normal chat, @mentions, or the word
            # "room-update" mid-sentence never trigger.
            room_update = re.match(r"^/room-update(?:\s+(.*))?$", text, flags=re.IGNORECASE | re.DOTALL)
            room_update_request: str | None = None
            if room_update:
                request = (room_update.group(1) or "").strip()
                if not request:
                    self._send_json(400, {"error": "Usage: /room-update <request>"})
                    return
                room_update_request = request
            channel = str(payload.get("channel") or "").strip() or DEFAULT_CHANNEL
            sid = str(payload.get("swarm") or payload.get("swarmId") or "").strip()
            if sid and not is_safe_id(sid):
                self._send_json(400, {"error": "Invalid swarm id"})
                return
            try:
                mgr = post_manager
                if mgr is None:
                    mgr = SwarmManager(store, swarm_id=sid or None, create_if_missing=False)
                if room_update_request is not None:
                    # Target the current room lead by role so swapping the
                    # coordinator does not break the operator's trigger.
                    lead_name = None
                    for member in mgr.status().get("members", []):
                        role = str(member.get("role") or "").lower()
                        if member.get("state") != "killed" and (
                            "room lead" in role or "co-coordinator" in role or "coordinator" in role
                        ):
                            lead_name = member.get("name")
                            break
                    target = lead_name or "orion"
                    text = f"@{target} [room-update] {room_update_request}"
                res = mgr.post_message(
                    text=text,
                    from_name=watch_state.operator_name,
                    channel=channel,
                    hop=0,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "from": watch_state.operator_name,
                    "operator": watch_state.operator(),
                    "post": res.get("post"),
                    "woken": res.get("woken") or [],
                    "queued": res.get("queued") or [],
                },
            )

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path or "/")
            qs = parse_qs(parsed.query)
            route = parsed.path

            if route in {"/", "/index.html"}:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if route == "/api/health":
                self._send_json(200, {"ok": True, "home": str(store.home_dir)})
                return

            if route == "/api/swarms":
                self._send_json(200, watch_state.list_swarms())
                return

            if route == "/api/swarm":
                sid = (qs.get("id") or qs.get("swarm") or [None])[0]
                data = watch_state.get_swarm(sid)
                if data is None:
                    self._send_json(404, {"error": "Swarm not found"})
                else:
                    self._send_json(200, data)
                return

            if route == "/api/prompt":
                sid = (qs.get("swarm") or qs.get("id") or [None])[0] or watch_state.get_active_swarm_id() or ""
                worker = (qs.get("worker") or [""])[0]
                if not is_safe_id(sid) or not is_safe_id(worker):
                    self._send_json(400, {"error": "Invalid params"})
                    return
                provided = self.headers.get("X-Swarm-Prompt-Password") or ""
                if not prompt_password_spec or not verify_prompt_password(provided, prompt_password_spec):
                    self._send_json(403, {"error": "Operator password required"})
                    return
                prompt_path = store.initial_prompt_path(sid, worker)
                text = ""
                try:
                    if prompt_path.is_file():
                        text = prompt_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if not text:
                    self._send_json(404, {"error": "No stored initial prompt for this worker"})
                    return
                # Operator-only surface: never embedded in board posts, wake
                # packets, or ambient digests. Requires the operator password
                # (sent in X-Swarm-Prompt-Password) before any prompt text is
                # returned; the password hash lives outside the repo.
                self._send_json(200, {"swarm": sid, "worker": worker, "prompt": text, "operatorOnly": True})
                return

            if route == "/api/worker-log":
                swarm = (qs.get("swarm") or [""])[0]
                worker = (qs.get("worker") or [""])[0]
                try:
                    limit = max(10, min(300, int((qs.get("limit") or ["180"])[0])))
                except ValueError:
                    limit = 180
                if not is_safe_id(swarm) or not is_safe_id(worker):
                    self._send_json(400, {"error": "Invalid params"})
                    return
                events, _ = watch_state.read_jsonl_tail(
                    store.logs_dir / swarm / f"{worker}.jsonl", limit
                )
                self._send_json(200, {"swarm": swarm, "worker": worker, "events": events})
                return

            if route == "/api/runner-log":
                swarm = (qs.get("swarm") or [""])[0]
                worker = (qs.get("worker") or [""])[0]
                try:
                    limit = max(10, min(400, int((qs.get("limit") or ["120"])[0])))
                except ValueError:
                    limit = 120
                if not is_safe_id(swarm) or not is_safe_id(worker):
                    self._send_json(400, {"error": "Invalid params"})
                    return
                runner_file = store.logs_dir / swarm / f"{worker}.runner.log"
                text = ""
                try:
                    if runner_file.is_file():
                        lines = runner_file.read_text(encoding="utf-8", errors="replace").splitlines()
                        text = "\n".join(lines[-limit:])
                except OSError:
                    text = ""
                self._send_json(
                    200,
                    {"swarm": swarm, "worker": worker, "path": str(runner_file), "text": text},
                )
                return

            if route == "/api/diagnose":
                sid = (qs.get("swarm") or qs.get("id") or [None])[0]
                try:
                    report = diagnose_swarm(store, sid)
                except ValueError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self._send_json(200, report)
                return

            if route == "/api/files":
                roots = _file_roots(store, watch_state)
                status, data = _file_browser_list((qs.get("path") or [""])[0], roots, store)
                self._send_json(status, data)
                return

            if route == "/api/file":
                roots = _file_roots(store, watch_state)
                status, data = _file_browser_read((qs.get("path") or [""])[0], roots, store)
                self._send_json(status, data)
                return

            if route == "/api/stream":
                self._handle_stream(qs)
                return

            self._send_json(404, {"error": "Not found"})

    class _ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _ReusableServer((host, int(port)), _Handler)


def serve_watch(
    store: SwarmStore,
    *,
    host: str = "127.0.0.1",
    port: int = 4177,
    default_worker: str | None = None,
    operator_name: str | None = None,
    operator_role: str | None = None,
) -> None:
    server = create_watch_server(
        store,
        host=host,
        port=port,
        default_worker=default_worker,
        operator_name=operator_name,
        operator_role=operator_role,
    )
    bound_host, bound_port = server.server_address[:2]
    display_host = "127.0.0.1" if bound_host in {"0.0.0.0", ""} else str(bound_host)
    print(
        f"SwarmForge Taskboard Web UI: http://{display_host}:{bound_port} "
        f"(listening on {bound_host}:{bound_port}, home={store.home_dir})",
        flush=True,
    )

    def _reload(*_args: Any) -> None:
        """Hot-reload after a room-update: re-exec in place, same PID/scope.

        A worker's detached child dies when its DSH turn scope is disposed, so
        the owner reloads the already-running persistent watcher with SIGHUP
        instead of starting a new one from the worker turn.
        """
        print("[watch] SIGHUP — re-exec reload", flush=True)
        os.execv(sys.executable, [sys.executable, *sys.argv])

    signal.signal(signal.SIGHUP, _reload)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
