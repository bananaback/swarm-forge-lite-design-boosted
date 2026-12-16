#!/usr/bin/env python3
"""Stream formatter and usage summarizer for `dsh --profile headless --json`.

Streaming mode (pipe directly from `dsh ... --json`):
    python3 -u <PACK>/harnesses/scripts/format_dsh_stream.py WORKER_ID

Summary mode (aggregate token/cache stats across one or more `.jsonl` logs):
    python3 <PACK>/harnesses/scripts/format_dsh_stream.py --summary run1.jsonl run2.jsonl

Pure Python 3.11+ stdlib only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

DEFAULT_LIMIT = 200


def _truncate(text: str, limit: int = DEFAULT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def _cache_pct(usage: dict) -> str:
    total = usage.get("totalTokens") or 0
    cached = usage.get("cacheReadTokens") or 0
    if not isinstance(total, (int, float)) or total <= 0:
        return "-"
    return f"{(cached / total) * 100.0:.1f}%"


def _extract_text(ev: dict) -> str:
    for key in ("text", "delta", "reasoning_content", "content"):
        val = ev.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def format_event(ev: dict, worker: str) -> str | None:
    """Format one parsed NDJSON event for live terminal/log inspection.

    Thinking/reasoning and visible output blocks are always emitted in full
    so the coordinator never misses model reasoning.
    """
    kind = ev.get("type")
    if kind == "session":
        return f"[{worker}][session] {ev.get('sessionId')} cwd={ev.get('cwd')}"
    if kind in ("thinking", "reasoning", "thinking_delta", "reasoning_content"):
        body = _extract_text(ev)
        if kind.endswith("_delta"):
            return f"[{worker}][thinking] {body}"
        return (
            f"\n[{worker}] --- THINKING ---\n"
            f"{body}\n"
            f"[{worker}] --- END THINKING ---"
        )
    if kind == "tool_call":
        inp = _truncate(json.dumps(ev.get("input"), ensure_ascii=False))
        return f"[{worker}][tool_call] {ev.get('tool')}({inp})"
    if kind == "tool_result":
        res = _truncate((ev.get("result") or "").replace("\n", " "))
        return f"[{worker}][tool_result] status={ev.get('status')} {res}"
    if kind in ("text", "text_delta"):
        body = _extract_text(ev)
        if kind == "text_delta":
            return f"[{worker}][output] {body}"
        return (
            f"\n[{worker}] --- OUTPUT ---\n"
            f"{body}\n"
            f"[{worker}] --- END OUTPUT ---"
        )
    if kind == "status" and ev.get("phase") == "step_end" and ev.get("usage"):
        usage = dict(ev["usage"])
        return f"[{worker}][usage] cache={_cache_pct(usage)} {json.dumps(usage)}"
    if kind == "final":
        return (
            f"[{worker}][final] reason={json.dumps(ev.get('reason'))} "
            f"sessionId={ev.get('sessionId')}"
        )
    if kind == "error":
        return f"[{worker}][error] {ev.get('message')}"
    return None


def stream_stdin(worker: str) -> int:
    """Read raw NDJSON events from stdin and stream formatted output live."""
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            print(f"[{worker}][raw] {line}", flush=True)
            continue
        if not isinstance(ev, dict):
            print(f"[{worker}][raw] {line}", flush=True)
            continue
        rendered = format_event(ev, worker)
        if rendered is not None:
            print(rendered, flush=True)
    return 0


def summarize_file(path: Path) -> dict:
    """Aggregate step count, tool calls, and token/cache metrics from a `.jsonl` log."""
    steps = 0
    tools: list[str] = []
    in_tok = 0
    out_tok = 0
    cache_tok = 0
    total_tok = 0
    session_id = ""
    final_reason = None

    with path.open(encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            if kind == "session" and ev.get("sessionId"):
                session_id = str(ev["sessionId"])
            elif kind == "tool_call":
                tools.append(str(ev.get("tool") or "?"))
            elif kind == "status" and ev.get("phase") == "step_end" and ev.get("usage"):
                usage = ev["usage"]
                steps += 1
                in_tok += int(usage.get("inputTokens") or 0)
                out_tok += int(usage.get("outputTokens") or 0)
                cache_tok += int(usage.get("cacheReadTokens") or 0)
                total_tok += int(usage.get("totalTokens") or 0)
            elif kind == "final":
                final_reason = ev.get("reason")

    cache_rate = (cache_tok / total_tok * 100.0) if total_tok > 0 else 0.0
    return {
        "file": str(path),
        "session_id": session_id,
        "steps": steps,
        "tool_calls": len(tools),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_tok,
        "total_tokens": total_tok,
        "cache_hit_pct": round(cache_rate, 1),
        "final_reason": final_reason,
    }


def _run_summary(paths: list[str]) -> int:
    if not paths:
        print("usage: format_dsh_stream.py --summary <file.jsonl> [...]", file=sys.stderr)
        return 2
    code = 0
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            print(f"[error] missing log file: {path}", file=sys.stderr)
            code = 1
            continue
        row = summarize_file(path)
        print(
            f"{path.name}: steps={row['steps']} tools={row['tool_calls']} "
            f"in={row['input_tokens']} out={row['output_tokens']} "
            f"cacheRead={row['cache_read_tokens']} total={row['total_tokens']} "
            f"({row['cache_hit_pct']:.1f}%) final={json.dumps(row['final_reason'])}"
        )
    return code


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--summary":
        return _run_summary(args[1:])
    if args and args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    worker = args[0] if args else "DSH"
    return stream_stdin(worker)


if __name__ == "__main__":
    raise SystemExit(main())
