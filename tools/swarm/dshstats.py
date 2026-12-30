"""DSH session-stats compatible metrics for swarm workers.

The headless ``dsh --json`` stream emits committed blocks, usage and timestamps,
but it does not expose the per-chunk timestamps needed for a real TTFT or decode
throughput.  DeepSeek Harness itself computes those in ``dsh-session-stats``:

- ``llmMs``     = sum of ``step/start`` -> ``assistant/message``
- ``ttftMs``    = sum of ``step/start`` -> first token delta chunk
- ``decodeMs``  = sum of first token delta chunk -> ``assistant/message``
- ``decodeTokens`` = provider ``outputTokens`` over the same steps
- ``tps``       = ``decodeTokens / (decodeMs / 1000)`` when ``decodeMs > 0``

Those exact inputs live in the worker's durable DSH session log under
``$DSH_HOME/sessions/<cwd-slug>/<session-id>/session.v4.jsonl.zstd`` (the
``assistant/message`` event carries a compact ``stream`` of timestamped delta
runs).  This module mirrors that projection for the latest turn of a worker so
the board can show DSH's own numbers instead of an invented timer.

If the session log or the ``zstd`` binary is unavailable, callers get ``None``
and should display no throughput/TTFT rather than a fabricated value.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Iterable

_TURN_KEYS = ("steps", "llmMs", "toolMs", "ttftMs", "ttftSteps", "decodeMs", "decodeTokens")
_CACHE: dict[tuple[str, int, int, int | None], dict[str, Any] | None] = {}
_CACHE_LIMIT = 64


def _empty_turn() -> dict[str, int]:
    return {key: 0 for key in _TURN_KEYS}


def first_token_time(stream: Any) -> int | None:
    """Mirror ``assistantStreamFirstTokenTime`` from ``@deepseek-ai/dsh-llm``."""
    if not isinstance(stream, list):
        return None
    for record in stream:
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        if kind == "chunk":
            chunk = record.get("chunk")
            if not isinstance(chunk, dict):
                continue
            ctype = chunk.get("type")
            if ctype in {"text-delta", "reasoning-delta"} and chunk.get("text") != "":
                t = record.get("time")
                if isinstance(t, (int, float)):
                    return int(t)
            elif ctype == "tool-call-delta" and (
                chunk.get("argumentsDelta") != "" or chunk.get("name") is not None
            ):
                t = record.get("time")
                if isinstance(t, (int, float)):
                    return int(t)
            continue
        # Packed delta run: tool-call-chunks / text-chunks / reasoning-chunks.
        if kind == "tool-call-chunks" and record.get("name") is not None:
            t0 = record.get("time0")
            if isinstance(t0, (int, float)):
                return int(t0)
        fragments = record.get("args") if kind == "tool-call-chunks" else record.get("texts")
        if not isinstance(fragments, list):
            continue
        t = record.get("time0")
        if not isinstance(t, (int, float)):
            continue
        t = int(t)
        deltas = record.get("dt") if isinstance(record.get("dt"), list) else []
        for index, fragment in enumerate(fragments):
            if index > 0 and index - 1 < len(deltas) and isinstance(deltas[index - 1], (int, float)):
                t += int(deltas[index - 1])
            if fragment != "":
                return t
    return None


def _finalize(fields: dict[str, int]) -> dict[str, Any]:
    tps = (
        round(fields["decodeTokens"] / (fields["decodeMs"] / 1000.0), 1)
        if fields["decodeMs"] > 0
        else None
    )
    ttft_avg = (
        round(fields["ttftMs"] / fields["ttftSteps"])
        if fields["ttftSteps"] > 0
        else None
    )
    return {
        "steps": fields["steps"],
        "llmMs": fields["llmMs"],
        "toolMs": fields["toolMs"],
        "ttftMs": ttft_avg,
        "ttftSumMs": fields["ttftMs"],
        "ttftSteps": fields["ttftSteps"],
        "decodeMs": fields["decodeMs"],
        "decodeTokens": fields["decodeTokens"],
        "tokPerSec": tps,
    }


def compute_session_stats(events: Iterable[dict[str, Any]], turn: int | None = None) -> dict[str, Any] | None:
    """Compute DSH ``sessionStats``-equivalent figures from session-log events.

    Returns latest-turn (or ``turn``) figures plus whole-session totals.
    """
    per_turn: dict[int, dict[str, int]] = {}
    session = _empty_turn()
    session_turns = 0
    last_turn: int | None = None
    open_step: dict[str, Any] | None = None
    pending: dict[str, tuple[Any, Any]] = {}

    def acc(t: Any) -> dict[str, int]:
        key = int(t) if isinstance(t, (int, float)) else -1
        return per_turn.setdefault(key, _empty_turn())

    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        ts = event.get("time")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if kind == "step/start":
            open_step = {
                "turn": data.get("turn"),
                "step": data.get("step"),
                "start": ts,
                "first": None,
            }
        elif kind == "assistant/attempt":
            if (
                open_step is not None
                and data.get("turn") == open_step["turn"]
                and data.get("step") == open_step["step"]
                and open_step["first"] is None
            ):
                ft = first_token_time(data.get("stream"))
                if ft is not None:
                    open_step["first"] = ft
        elif kind == "assistant/message":
            t = data.get("turn")
            a = acc(t)
            matches = (
                open_step is not None
                and open_step["turn"] == t
                and open_step["step"] == data.get("step")
            )
            start = open_step["start"] if matches else ts
            if isinstance(ts, (int, float)) and isinstance(start, (int, float)):
                llm = max(0, int(ts - start))
                a["llmMs"] += llm
                session["llmMs"] += llm
            first = open_step["first"] if matches else None
            if first is None:
                first = first_token_time(data.get("stream"))
            if first is not None and isinstance(ts, (int, float)) and isinstance(start, (int, float)):
                ttft = max(0, int(first - start))
                a["ttftMs"] += ttft
                a["ttftSteps"] += 1
                session["ttftMs"] += ttft
                session["ttftSteps"] += 1
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                output = usage.get("outputTokens")
                if isinstance(output, (int, float)) and not isinstance(output, bool) and output >= 0:
                    decode = max(0, int(ts - first))
                    a["decodeMs"] += decode
                    a["decodeTokens"] += int(output)
                    session["decodeMs"] += decode
                    session["decodeTokens"] += int(output)
            open_step = None
        elif kind == "tool/call":
            if data.get("callId") is not None:
                pending[str(data["callId"])] = (ts, data.get("turn"))
        elif kind == "tool/result":
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            source = message.get("source") if isinstance(message.get("source"), dict) else {}
            call_id = message.get("toolCallId") or source.get("callId")
            if call_id is not None and str(call_id) in pending:
                call_ts, call_turn = pending.pop(str(call_id))
                t = data.get("turn") if data.get("turn") is not None else call_turn
                a = acc(t)
                if isinstance(ts, (int, float)) and isinstance(call_ts, (int, float)):
                    dur = max(0, int(ts - call_ts))
                    a["toolMs"] += dur
                    session["toolMs"] += dur
        elif kind == "step/end":
            t = data.get("turn")
            a = acc(t)
            a["steps"] += 1
            session["steps"] += 1
            if last_turn != t:
                session_turns += 1
                last_turn = t
            open_step = None
        elif kind == "turn/end":
            pending.clear()

    if not per_turn:
        return None
    chosen = turn if (turn is not None and turn in per_turn) else max(per_turn)
    turn_figures = _finalize(per_turn[chosen])
    session_figures = _finalize(session)
    session_figures["turns"] = session_turns
    return {
        "source": "dsh-session",
        "turn": chosen,
        **turn_figures,
        "session": session_figures,
    }


def find_session_log(dsh_home: str | Path, session_id: str | None) -> Path | None:
    if not session_id or not isinstance(session_id, str):
        return None
    base = Path(dsh_home).expanduser() / "sessions"
    try:
        matches = sorted(base.glob(f"*/{session_id}/session.v*.jsonl*"))
    except OSError:
        return None
    for candidate in matches:
        if candidate.is_file():
            return candidate
    return None


def iter_session_events(log_path: str | Path) -> Iterable[dict[str, Any]]:
    """Yield parsed session events (supports plain ``.jsonl`` and ``.zstd``)."""
    path = Path(log_path)
    if path.suffix == ".zstd":
        try:
            proc = subprocess.run(
                ["zstd", "-dc", str(path)],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except (OSError, ValueError):
            return
        # A live append can leave a truncated final frame; earlier frames still parse.
        text = proc.stdout or ""
    else:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def stats_from_log_path(log_path: str | Path, turn: int | None = None) -> dict[str, Any] | None:
    stats = compute_session_stats(iter_session_events(log_path), turn=turn)
    if stats is not None:
        stats["logPath"] = str(log_path)
    return stats


def load_session_stats(
    dsh_home: str | Path, session_id: str | None, turn: int | None = None
) -> dict[str, Any] | None:
    """Read DSH session stats for ``session_id`` (cached by file mtime/size)."""
    path = find_session_log(dsh_home, session_id)
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size, turn)
    if key in _CACHE:
        return _CACHE[key]
    result = stats_from_log_path(path, turn=turn)
    if len(_CACHE) >= _CACHE_LIMIT:
        _CACHE.clear()
    _CACHE[key] = result
    return result
