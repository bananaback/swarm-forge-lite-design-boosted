"""Native telemetry sidecar reader tests for tools/swarm/dshstats.py."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.dshstats import (
    _sanitize_session_id,
    compute_session_stats,
    find_stats_sidecar,
    load_session_stats,
    stats_from_sidecar_path,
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
        {"type": "step/start", "time": 3000, "data": {"turn": 1, "step": 2}},
        {
            "type": "assistant/message",
            "time": 4000,
            "data": {"turn": 1, "step": 2, "usage": {"outputTokens": 100}, "stream": []},
        },
        {"type": "step/end", "time": 4010, "data": {"turn": 1, "step": 2}},
        {"type": "turn/end", "time": 4010, "data": {"turn": 1}},
    ]


def _sidecar_payload() -> dict:
    stats = compute_session_stats(_events())
    assert stats is not None
    stats = dict(stats)
    stats["source"] = "native-session"
    return {
        "schema": 1,
        "kind": "native-telemetry-sidecar",
        "sessionId": "session-native",
        "writtenAt": "2026-01-01T00:00:00.000Z",
        **stats,
        "turnUsage": {
            "inputTokens": 100,
            "outputTokens": 400,
            "totalTokens": 580,
            "cacheReadTokens": 80,
        },
        "stepMetrics": [],
    }


def _write(path: Path, payload: dict | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_sidecar_roundtrip_matches_dshstats_shape(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    payload = _sidecar_payload()
    sidecar = _write(dsh_home / "native-stats" / "session-native.json", payload)
    assert find_stats_sidecar(dsh_home, "session-native") == sidecar
    assert stats_from_sidecar_path(sidecar) is not None
    stats = load_session_stats(dsh_home, "session-native")
    assert stats is not None
    assert stats["source"] == "native-session"
    assert stats["turn"] == 1
    assert stats["steps"] == 2
    assert stats["llmMs"] == 2000
    assert stats["toolMs"] == 500
    assert stats["ttftMs"] == 400
    assert stats["decodeMs"] == 600
    assert stats["decodeTokens"] == 300
    assert stats["tokPerSec"] == 500.0
    assert stats["session"]["turns"] == 1
    assert stats["sidecarPath"] == str(sidecar)
    # Requested turn must match the sidecar's latest turn.
    assert stats_from_sidecar_path(sidecar, turn=1) is not None
    assert stats_from_sidecar_path(sidecar, turn=2) is None
    assert load_session_stats(dsh_home, "session-native", turn=2) is None


def test_sidecar_missing_corrupt_and_shape_rejected(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    assert load_session_stats(dsh_home, "session-none") is None
    assert find_stats_sidecar(dsh_home, None) is None
    corrupt = _write(dsh_home / "native-stats" / "session-corrupt.json", "{bad json")
    assert stats_from_sidecar_path(corrupt) is None
    assert load_session_stats(dsh_home, "session-corrupt") is None
    missing_keys = _write(
        dsh_home / "native-stats" / "session-shape.json", {"session": {"steps": 1}}
    )
    assert stats_from_sidecar_path(missing_keys) is None
    not_object = _write(dsh_home / "native-stats" / "session-list.json", "[]")
    assert stats_from_sidecar_path(not_object) is None


def test_sidecar_env_override_and_sanitized_session_id(tmp_path: Path, monkeypatch) -> None:
    dsh_home = tmp_path / "dsh"
    env_dir = tmp_path / "env-stats"
    payload = _sidecar_payload()
    session_id = "session abc/x"
    safe = _sanitize_session_id(session_id)
    assert safe == "session_abc_x"
    sidecar = _write(env_dir / f"{safe}.json", payload)
    monkeypatch.setenv("DSH_RUNNER_STATS_DIR", str(env_dir))
    assert find_stats_sidecar(dsh_home, session_id) == sidecar
    stats = load_session_stats(dsh_home, session_id)
    assert stats is not None and stats["sidecarPath"] == str(sidecar)
    # Explicit env dir wins over <dsh_home>/native-stats.
    home_sidecar = _write(
        dsh_home / "native-stats" / f"{safe}.json",
        {**_sidecar_payload(), "source": "home-sidecar"},
    )
    monkeypatch.delenv("DSH_RUNNER_STATS_DIR")
    assert find_stats_sidecar(dsh_home, session_id) == home_sidecar
    monkeypatch.setenv("DSH_RUNNER_STATS_DIR", str(env_dir))
    assert find_stats_sidecar(dsh_home, session_id) == sidecar


def test_newer_sidecar_wins_and_falls_back_to_log(tmp_path: Path, monkeypatch) -> None:
    for key in ("DSH_RUNNER_STATS_DIR", "SWARM_NATIVE_STATS_DIR", "DSH_NATIVE_STATS_DIR"):
        monkeypatch.delenv(key, raising=False)
    dsh_home = tmp_path / "dsh"
    session_id = "session-both"
    log = _write(
        dsh_home / "sessions" / "--cwd--" / session_id / "session.v4.jsonl",
        "\n".join(json.dumps(e) for e in _events()) + "\n",
    )
    sidecar = _write(dsh_home / "native-stats" / f"{session_id}.json", _sidecar_payload())
    os.utime(log, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    os.utime(sidecar, ns=(1_700_000_001_000_000_000, 1_700_000_001_000_000_000))
    stats = load_session_stats(dsh_home, session_id)
    assert stats is not None
    assert stats["source"] == "native-session"
    assert stats["sidecarPath"] == str(sidecar)
    # Newer DSH log wins over the older sidecar.
    os.utime(log, ns=(1_700_000_002_000_000_000, 1_700_000_002_000_000_000))
    stats = load_session_stats(dsh_home, session_id)
    assert stats is not None
    assert stats["source"] == "dsh-session"
    assert stats["logPath"] == str(log)
    # A newer corrupt sidecar falls back to the valid log instead of None.
    _write(sidecar, "{corrupt")
    os.utime(sidecar, ns=(1_700_000_003_000_000_000, 1_700_000_003_000_000_000))
    stats = load_session_stats(dsh_home, session_id)
    assert stats is not None
    assert stats["source"] == "dsh-session"
