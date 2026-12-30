"""Tests for DSH session-stats compatible metrics (no invented timing)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.dshstats import (
    compute_session_stats,
    first_token_time,
    load_session_stats,
    stats_from_log_path,
)


def _events() -> list[dict]:
    return [
        {"type": "turn/start", "time": 1000, "data": {"turn": 1}},
        {"type": "step/start", "time": 1000, "data": {"turn": 1, "step": 1}},
        {
            "type": "assistant/message",
            "time": 2000,
            "data": {
                "turn": 1,
                "step": 1,
                "usage": {"inputTokens": 100, "outputTokens": 300, "cacheReadTokens": 80},
                # first token at 1400 (dt[0]=50 after time0=1350) -> TTFT 400, decode 600
                "stream": [
                    {"type": "chunk", "time": 1300, "chunk": {"type": "block-start", "index": 0}},
                    {"type": "reasoning-chunks", "time0": 1350, "dt": [50, 10], "texts": ["", "hi", "!"]},
                ],
            },
        },
        {"type": "tool/call", "time": 2005, "data": {"turn": 1, "step": 1, "callId": "c1"}},
        {
            "type": "tool/result",
            "time": 2505,
            "data": {
                "turn": 1,
                "step": 1,
                "message": {"toolCallId": "c1", "source": {"kind": "tool", "callId": "c1"}},
            },
        },
        {"type": "step/end", "time": 2510, "data": {"turn": 1, "step": 1}},
        # Step with no first-token stream: counts llmMs only, no TTFT/decode sample.
        {"type": "step/start", "time": 3000, "data": {"turn": 1, "step": 2}},
        {
            "type": "assistant/message",
            "time": 4000,
            "data": {"turn": 1, "step": 2, "usage": {"outputTokens": 100}, "stream": []},
        },
        {"type": "step/end", "time": 4010, "data": {"turn": 1, "step": 2}},
        {"type": "turn/end", "time": 4010, "data": {"turn": 1}},
    ]


def test_first_token_time_variants() -> None:
    assert first_token_time([{"type": "chunk", "time": 10, "chunk": {"type": "text-delta", "text": "x"}}]) == 10
    assert first_token_time([{"type": "chunk", "time": 10, "chunk": {"type": "text-delta", "text": ""}}]) is None
    # tool-call-chunks with a name starts at time0; without a name it starts at the first non-empty arg.
    assert first_token_time([{"type": "tool-call-chunks", "time0": 20, "name": "bash", "args": ["", "{}"], "dt": [5]}]) == 20
    assert first_token_time([{"type": "tool-call-chunks", "time0": 20, "args": ["", "{}"], "dt": [5]}]) == 25
    assert first_token_time([{"type": "text-chunks", "time0": 30, "texts": ["", "", "z"], "dt": [1, 2]}]) == 33


def test_compute_session_stats_matches_dsh_formulas() -> None:
    stats = compute_session_stats(_events())
    assert stats is not None
    assert stats["source"] == "dsh-session"
    assert stats["turn"] == 1
    assert stats["steps"] == 2
    # llm: step1 1000ms + step2 1000ms; tool: 500ms
    assert stats["llmMs"] == 2000
    assert stats["toolMs"] == 500
    # only step 1 has a first-token sample: TTFT 1400-1000=400, decode 2000-1400=600, tokens 300
    assert stats["ttftMs"] == 400 and stats["ttftSteps"] == 1
    assert stats["decodeMs"] == 600 and stats["decodeTokens"] == 300
    assert stats["tokPerSec"] == 500.0  # DSH: decodeTokens / (decodeMs / 1000)
    assert stats["session"]["turns"] == 1 and stats["session"]["steps"] == 2


def test_stats_from_plain_log_and_missing(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    log_dir = dsh_home / "sessions" / "--some-cwd--" / "session-abc"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "session.v4.jsonl"
    log_file.write_text("\n".join(json.dumps(e) for e in _events()) + "\n", encoding="utf-8")
    stats = load_session_stats(dsh_home, "session-abc")
    assert stats is not None and stats["tokPerSec"] == 500.0
    assert stats["logPath"] == str(log_file)
    assert stats_from_log_path(log_file)["tokPerSec"] == 500.0
    # Missing session log -> None (never a fabricated metric).
    assert load_session_stats(dsh_home, "session-missing") is None
    assert load_session_stats(dsh_home, None) is None
