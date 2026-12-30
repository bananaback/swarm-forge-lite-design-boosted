"""Tests for the SSE Task Board Web UI (watch.py), sf.py delegation, and swarm_cli.py."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.store import SwarmStore, now_iso
from swarm.watch import create_watch_server, hash_prompt_password

WATCH_UI = PACK / "watch_ui"
WATCH_UI_SRC = WATCH_UI / "src"
WATCH_UI_DIST = WATCH_UI / "dist"


def _ui_source_text() -> str:
    """Combined watch_ui TS/TSX/CSS source text for feature-artifact assertions."""
    files = sorted(
        p for p in WATCH_UI_SRC.rglob("*")
        if p.is_file() and p.suffix in {".ts", ".tsx", ".css"}
    )
    assert files, "watch_ui source files missing"
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)


def _ui_get_index(base: str):
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            return (
                resp.status,
                resp.headers.get("Content-Type", ""),
                resp.headers.get("Cache-Control", ""),
                resp.read().decode("utf-8"),
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            exc.headers.get("Content-Type", ""),
            exc.headers.get("Cache-Control", ""),
            exc.read().decode("utf-8"),
        )


def _assert_ui_shell(base: str) -> str:
    """Assert served index matches built dist (or 503 build hint) and return UI source text."""
    status, ctype, cache, body = _ui_get_index(base)
    if (WATCH_UI_DIST / "index.html").is_file():
        assert status == 200 and ctype.startswith("text/html") and cache == "no-store"
        assert body == (WATCH_UI_DIST / "index.html").read_text(encoding="utf-8")
        assert '<div id="root">' in body and "/assets/" in body
    else:
        assert status == 503 and "watch_ui not built" in body
    src = _ui_source_text()
    assert "EventSource" in src and "Taskboard" in src
    return src


def _load_sf():
    spec = importlib.util.spec_from_file_location("sf_swarm_test", TOOLS / "sf.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_sf_delegates_swarm_command():
    sf = _load_sf()
    assert "swarm" in sf.DELEGATED
    assert sf.DELEGATED["swarm"][0] == TOOLS / "swarm_cli.py"
    assert "swarm" in sf.TOOL_TMP_ENTRIES
    assert "swarm" in sf.VALID_COMMANDS
    assert "swarm" in sf.TOP_HELP


def test_swarm_cli_end_to_end_and_error_guidance(tmp_path: Path):
    home = tmp_path / "swarm-home"
    dsh_home = tmp_path / "no-dsh"
    env = {"SWARM_BOARD_HOME": str(home), "DSH_HOME": str(dsh_home)}

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TOOLS / "sf.py"), "swarm", *args],
            cwd=PACK,
            capture_output=True,
            text=True,
            env={**__import__("os").environ, **env},
            check=False,
        )

    bad = run_cli("boguscmd")
    assert bad.returncode == 2
    assert "ERROR [swarm]:" in bad.stderr
    assert "EXPECTED:" in bad.stderr
    assert "NEXT:" in bad.stderr

    r_reset = run_cli("reset", "--title", "CLI Test", "--json")
    assert r_reset.returncode == 0, r_reset.stderr
    assert json.loads(r_reset.stdout)["title"] == "CLI Test"

    r_ch = run_cli("channel", "create", "ops", "--topic", "Ops work", "--json")
    assert r_ch.returncode == 0, r_ch.stderr

    r_post = run_cli("post", "Hello board from CLI", "--channel", "ops", "--json")
    assert r_post.returncode == 0, r_post.stderr
    seq = json.loads(r_post.stdout)["post"]["seq"]
    assert seq == 1

    r_read = run_cli("read", "--since", "0", "--channel", "*", "--json")
    assert r_read.returncode == 0, r_read.stderr
    posts = json.loads(r_read.stdout)["posts"]
    assert len(posts) == 1
    assert posts[0]["text"] == "Hello board from CLI"

    r_status = run_cli("status", "--json")
    assert r_status.returncode == 0, r_status.stderr
    assert json.loads(r_status.stdout)["title"] == "CLI Test"

    r_roster = run_cli("roster", "--json")
    assert r_roster.returncode == 0, r_roster.stderr
    roster_data = json.loads(r_roster.stdout)
    assert roster_data["roster"] == []
    assert roster_data["swarmId"]


def test_worker_cli_post_defaults_from_swarm_worker(tmp_path: Path):
    home = tmp_path / "swarm-home"
    env = {
        **__import__("os").environ,
        "SWARM_BOARD_HOME": str(home),
        "SWARM_WORKER": "vera",
        "SWARM_HOP": "3",
    }
    res = subprocess.run(
        [sys.executable, str(TOOLS / "sf.py"), "swarm", "post", "hello from vera", "--json"],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    post = json.loads(res.stdout)["post"]
    assert post["from"] == "vera"
    assert post["hop"] == 3


def test_watch_http_endpoints_derived_metrics_and_sse_live_push(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(
        store,
        dsh_home=tmp_path / "no-dsh",
        launcher=lambda sid, w, p, pay: os.getpid(),  # alive PID: worker stays working
    )
    mgr.set_title("Live Watch Board")
    mgr.add(name="w1", brief="initial task", model="marin/deepseek-v4.1-flash-1214:low")
    # An in-flight GPU command must show up as activity + an auto-held GPU slot.
    mgr.record_worker_progress(
        swarm_id=mgr.active_swarm_id,
        worker_name="w1",
        telemetry={
            "activeTools": {
                "c1": {
                    "tool": "bash",
                    "task": "Run baseline",
                    "command": "bash run_baseline.sh --all",
                    "gpu": True,
                    "startedAt": now_iso(),
                }
            }
        },
    )

    mgr.schedule_wake("w1", 120, message="check baseline", channel="main")

    # JSONL stream log (for the raw stream view; it must NOT be used to invent tok/s).
    log_file = store.worker_log_path(mgr.active_swarm_id, "w1")
    events = [
        {"type": "status", "phase": "turn_start", "ts": "2026-12-29T10:00:00.000Z"},
        {"type": "thinking", "text": "thinking now", "ts": "2026-12-29T10:00:00.500Z"},
        {
            "type": "status",
            "phase": "step_end",
            "ts": "2026-12-29T10:00:02.500Z",
            "usage": {"inputTokens": 100, "outputTokens": 200, "totalTokens": 300, "cacheReadTokens": 80},
        },
        {"type": "final", "text": "done", "ts": now_iso()},
    ]
    log_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    runner_log = store.logs_dir / mgr.active_swarm_id / "w1.runner.log"
    runner_log.write_text("[runner] start worker=w1\nTraceback (most recent call last):\n", encoding="utf-8")

    server = create_watch_server(store, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        src = _assert_ui_shell(base)
        assert "↓ Latest" in src
        assert "GPU" in src and "CPU" in src and "workers-pane" in src
        assert "timer-chip" in src and "standby-note" in src and "author-role" in src
        assert "content-visibility: auto" in src and "contain-intrinsic-size" in src
        assert "channels-collapsed" in src or "Sidebar" in src

        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True

        with urllib.request.urlopen(f"{base}/api/swarms", timeout=5) as resp:
            data = json.loads(resp.read())
            assert data["activeSwarmId"] == mgr.active_swarm_id
            assert len(data["swarms"]) == 1

        with urllib.request.urlopen(f"{base}/api/swarm", timeout=5) as resp:
            snap = json.loads(resp.read())
            w1 = snap["workers"][0]
            assert w1["model"] == "marin/deepseek-v4.1-flash-1214:low"
            # JSONL alone must not fabricate telemetry: no DSH stats yet -> None.
            assert w1["ttftMs"] is None
            assert w1["tokPerSec"] is None
            act = next(a for a in snap["activity"] if a["worker"] == "w1")
            assert act["task"] == "Run baseline"
            assert act["command"] == "bash run_baseline.sh --all"
            assert snap["timers"] and snap["timers"][0]["worker"] == "w1"
            assert snap["timers"][0]["remainingSec"] > 0
            gpu = next(r for r in snap["resources"] if r["id"] == "gpu")
            assert gpu["holder"] == "w1" and gpu["autoHeld"] is True

        # Now record DSH session-stats figures; they must surface verbatim.
        dsh_stats = {
            "source": "dsh-session",
            "turn": 2,
            "steps": 1,
            "llmMs": 1200,
            "toolMs": 300,
            "ttftMs": 450,
            "ttftSumMs": 450,
            "ttftSteps": 1,
            "decodeMs": 750,
            "decodeTokens": 240,
            "tokPerSec": 320.0,
        }
        mgr.record_worker_progress(
            swarm_id=mgr.active_swarm_id,
            worker_name="w1",
            telemetry={"dshStats": dsh_stats, "ttftMs": 450, "tokPerSec": 320.0},
        )
        with urllib.request.urlopen(f"{base}/api/swarm", timeout=5) as resp:
            snap = json.loads(resp.read())
            w1 = snap["workers"][0]
            assert w1["ttftMs"] == 450
            assert w1["tokPerSec"] == 320.0
            assert w1["dshStats"]["decodeTokens"] == 240

        with urllib.request.urlopen(
            f"{base}/api/worker-log?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as resp:
            log_data = json.loads(resp.read())
            assert len(log_data["events"]) == 4

        with urllib.request.urlopen(
            f"{base}/api/runner-log?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as resp:
            runner_data = json.loads(resp.read())
            assert "Traceback" in runner_data["text"]

        with urllib.request.urlopen(
            f"{base}/api/diagnose?swarm={mgr.active_swarm_id}", timeout=5
        ) as resp:
            diag = json.loads(resp.read())
            assert diag["swarmId"] == mgr.active_swarm_id
            assert isinstance(diag["issues"], list)
            assert "w1" in diag["workers"]

        # Open SSE stream, verify initial snapshot, then post a new message and verify live push!
        with urllib.request.urlopen(
            f"{base}/api/stream?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as sse:
            assert sse.status == 200
            assert "text/event-stream" in sse.headers.get("Content-Type", "")
            first_ev = sse.readline().decode("utf-8").strip()
            first_data = sse.readline().decode("utf-8").strip()
            _ = sse.readline()  # blank line
            assert first_ev == "event: snapshot"
            assert "Live Watch Board" in first_data

            # Read worker_init
            wi_ev = sse.readline().decode("utf-8").strip()
            _ = sse.readline()
            _ = sse.readline()
            assert wi_ev == "event: worker_init"

            # Push a brand new board post and confirm SSE delivers `event: posts`
            mgr.post_message(text="Live SSE update check")
            saw_posts = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                line = sse.readline().decode("utf-8").strip()
                if line == "event: posts":
                    payload = sse.readline().decode("utf-8").strip()
                    assert "Live SSE update check" in payload
                    saw_posts = True
                    break
            assert saw_posts is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_operator_chat_posts_to_board_and_routes_mentions(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.set_title("Operator Chat")
    mgr.add(name="w1", brief="task one")
    mgr.add(name="w2", brief="task two")
    for name in ("w1", "w2"):
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name=name,
            result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
            incoming_hop=0,
        )
    launched.clear()

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def post(payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{base}/api/post",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        src = _assert_ui_shell(base)
        assert "Composer" in src and "MentionMenu" in src
        # Operator #1801: long static compose hint removed to free vertical space.
        assert "Shift+Enter newline" not in src and "@all wakes everyone" not in src
        assert "COMPOSE_HELP" not in src
        assert "filteredMentions" in src and "filteredCommands" in src
        assert "fuzzyScore" in src and "acceptMention" in src and "mention-item" in src
        # #1816: Tab-only mention accept, paste guard, confirmed-tag pills, boundary-safe chat pills.
        assert 'e.key === "Tab"' in src and 'e.key === "Enter" && !e.shiftKey' in src
        assert "onPaste" in src
        # #1878 P1: paste/drop close the menu but must not clear already-confirmed tags.
        for attr in ("onPaste={() => {", "onDrop={() => {"):
            i = src.index(attr)
            assert "confirmedTags" not in src[i:i + 160]
        # #1846: click/arrow keyup must only close an already-open menu, never reopen it.
        assert "onDrop" in src and "insertFromPaste" in src and "isBulkInput" in src
        assert "if (mentionOpen) closeMention();" in src
        assert "neutralizeUnconfirmedMentions" in src and "filterConfirmedTags" in src
        assert "\\u200b" in src
        # #1906: inline composer highlight via same-metrics backdrop mirror.
        assert "compose-input-shell" in src and "compose-mirror" in src
        assert "compose-inline-tag" in src and "highlightMentionSegments" in src
        assert "buildKnownMentionNames" in src and "WORD_BOUNDARY_BEFORE" in src
        assert ".mention {" in src and "background: rgba(96, 165, 250" in src
        # #1843/#1856: operator own posts + posts addressed to operator are highlighted.
        assert "operator-own" in src and "addressed-to-operator" in src
        assert "you-badge" in src and "to-you-badge" in src
        # #1951/#1954: "to you" only for line-start mentions; code/URL quotes ignored.
        assert "operatorPostHighlight" in src and "stripCodeAndUrls" in src and "LINE_PREFIX" in src
        # #1980/#1984: leading mention runs + green addressed highlight (#1962).
        assert "LEADING_MENTION" in src and "LEADING_SEPARATOR" in src
        assert "#4ade80" in src and "rgba(74, 222, 128" in src
        # #1985/#2016: operator rename alias family keeps "Tin" <-> "Vo Trong Tin".
        assert "operatorNameAliases" in src and '"Vo Trong Tin"' in src and '"Tin"' in src
        assert "sendPost" in src and "/api/post" in src

        with urllib.request.urlopen(f"{base}/api/swarm?id={sid}", timeout=5) as resp:
            snap = json.loads(resp.read())
            assert snap["operator"]["name"] == "operator"
            assert snap["operator"]["role"] == "Operator"

        # A normal announcement: posts as the operator, stays on the board, and
        # @all/@worker wake the usual targets (same post_message path as CLI).
        status, data = post({"swarm": sid, "channel": "main", "text": "@all @w2 team announcement"})
        assert status == 200 and data["ok"] is True
        assert data["post"]["from"] == "operator"
        assert data["post"]["text"] == "@all @w2 team announcement"
        assert set(data["woken"]) == {"w1", "w2"} and set(launched) == {"w1", "w2"}
        swarm = store.load_swarm(sid, normalize=False)
        assert swarm["board"]["posts"][-1]["from"] == "operator"
        assert store.load_swarm(sid, normalize=False)["board"]["posts"][-1]["channel"] == "main"

        # Channel switch: directed @mention wakes only that worker.
        for name in ("w1", "w2"):
            mgr.finish_worker_turn(
                swarm_id=sid,
                worker_name=name,
                result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
                incoming_hop=0,
            )
        launched.clear()
        status, data = post({"swarm": sid, "channel": "main", "text": "@w2 direct ping from operator"})
        assert status == 200 and data["woken"] == ["w2"] and launched == ["w2"]

        # Validation errors are JSON, not a traceback.
        status, data = post({"swarm": sid, "channel": "main", "text": "   "})
        assert status == 400 and "error" in data
        status, data = post({"swarm": sid, "channel": "nope", "text": "hello"})
        assert status == 400 and "Unknown channel" in data["error"]

        # Operator identity is configurable (name + role pill on the board).
        from swarm.watch import _WatchState

        custom = _WatchState(store, operator_name="Vo Trong Tin", operator_role="Operator (you)").get_swarm(sid)
        assert custom["operator"]["name"] == "Vo Trong Tin"
        assert custom["operator"]["role"] == "Operator (you)"
    finally:
        server.shutdown()
        server.server_close()


def test_watch_operator_prompt_endpoint_and_welcome_toggle_markup(tmp_path: Path):
    """The dashboard can fetch the initial prompt (password-gated); the board feed never carries it."""
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    sid = mgr.active_swarm_id
    mgr.add(
        name="guest",
        brief="TOP-SECRET WELCOME PROMPT BODY",
        role="The Monster",
        model="tarka/deepseek-v4.1-flash:low",
    )
    server = create_watch_server(
        store,
        host="127.0.0.1",
        port=0,
        manager=mgr,
        prompt_password_hash=hash_prompt_password("test-pass-123", iterations=1000),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def get_prompt(worker: str, password: str | None) -> tuple[int, dict]:
        headers = {}
        if password is not None:
            headers["X-Swarm-Prompt-Password"] = password
        req = urllib.request.Request(
            f"{base}/api/prompt?swarm={sid}&worker={worker}", headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        src = _assert_ui_shell(base)
        assert "initial prompt (only you can see this)" in src
        assert "prompt-toggle" in src and "prompt-body" in src
        assert "prompt-key" in src and "prompt-unlock" in src
        assert "/api/prompt" in src and "X-Swarm-Prompt-Password" in src

        with urllib.request.urlopen(f"{base}/api/swarm?id={sid}", timeout=5) as resp:
            snap = json.loads(resp.read())
            welcomes = [p for p in snap["posts"] if p.get("kind") == "welcome"]
            assert len(welcomes) == 1
            assert welcomes[0]["from"] == "system" and welcomes[0]["welcome"]["worker"] == "guest"
            # Prompt text is not in the dashboard's board snapshot either.
            assert "TOP-SECRET WELCOME PROMPT BODY" not in json.dumps(snap)

        # No password / wrong password: 403 and no prompt text leaked.
        status, data = get_prompt("guest", None)
        assert status == 403 and "prompt" not in data
        status, data = get_prompt("guest", "wrong-password")
        assert status == 403 and "prompt" not in data

        # Correct operator password: prompt is returned.
        status, data = get_prompt("guest", "test-pass-123")
        assert status == 200
        assert data["operatorOnly"] is True
        assert data["worker"] == "guest"
        assert "TOP-SECRET WELCOME PROMPT BODY" in data["prompt"]
        assert "<swarm_worker_protocol>" in data["prompt"]

        status, _ = get_prompt("nobody", "test-pass-123")
        assert status == 404
    finally:
        server.shutdown()
        server.server_close()


def test_room_update_command_triggers_room_lead_only_on_explicit_prefix(tmp_path: Path):
    """Only `/room-update <request>` at the start triggers the room-update lane."""
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="orion", brief="Room coordinator", role="Co-Coordinator (Room Lead)")
    mgr.add(name="w1", brief="Other lane")
    for name in ("orion", "w1"):
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name=name,
            result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
            incoming_hop=0,
        )
    launched.clear()
    server = create_watch_server(
        store, host="127.0.0.1", port=0, manager=mgr, operator_name="Vo Trong Tin", operator_role="Operator"
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def post(text: str) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{base}/api/post",
            data=json.dumps({"swarm": sid, "channel": "main", "text": text}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        src = _assert_ui_shell(base)
        assert "/room-update <task>" in src
        assert "roomupd-badge" in src and "isRoomUpdate" in src
        assert "filteredCommands" in src and "mentionContextAt" in src

        status, data = post("/room-update add a research lane")
        assert status == 200 and data["ok"] is True
        post_obj = data["post"]
        assert post_obj["from"] == "Vo Trong Tin"
        assert post_obj["text"] == "@orion [room-update] add a research lane"
        assert data["woken"] == ["orion"] and data["queued"] == []
        assert launched == ["orion"]
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name="orion",
            result={"ok": True, "telemetry": {"sessionId": "s-orion", "finalText": "done"}},
            incoming_hop=0,
        )

        # Normal chat — even mentioning the phrase — must NOT trigger the lane.
        launched.clear()
        status, data = post("just chatting about the room-update idea, no command")
        assert status == 200 and data["woken"] == []
        assert data["post"]["text"] == "just chatting about the room-update idea, no command"
        assert launched == []

        # @<room lead> alone is normal coordination, not a room-update task.
        launched.clear()
        status, data = post("@orion status check")
        assert status == 200 and data["post"]["text"] == "@orion status check"
        assert data["woken"] == ["orion"] and launched == ["orion"]

        # Empty command is rejected with usage, nothing posted.
        head_before = mgr.read_board(since=0, channel="*")["headSeq"]
        status, data = post("/room-update   ")
        assert status == 400 and "Usage: /room-update" in data["error"]
        assert mgr.read_board(since=0, channel="*")["headSeq"] == head_before
    finally:
        server.shutdown()
        server.server_close()


def test_watch_compose_emoji_picker_markup(tmp_path: Path):
    """Composer exposes an emoji picker button next to Send that inserts at the caret."""
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        src = _assert_ui_shell(f"http://127.0.0.1:{port}")
        assert "EmojiPicker" in src and "EMOJI_GROUPS" in src
        assert "emoji-menu" in src and "emoji-item" in src and "emoji-label" in src and "emoji-scroll" in src
        assert "Emoji picker" in src and "Insert ${emoji}" in src
        assert "onMouseDown" in src and "mousedown" in src and "Escape" in src
        assert ".emoji-grid" in src and "grid-template-columns: repeat(8, 1fr)" in src
        assert ".emoji-scroll" in src and "max-height: 240px" in src and "overflow-y: auto" in src
        # Emoji button sits between textarea and Send and is a non-submit button.
        i_input = src.index('className="compose-input"')
        i_emoji = src.index('className="emoji-btn"')
        i_send = src.index('className="compose-send"')
        assert i_input < i_emoji < i_send
        assert 'type="button"' in src
        assert "insertEmoji" in src and "selectionStart" in src and "setSelectionRange" in src
    finally:
        server.shutdown()
        server.server_close()


def test_watch_emoji_picker_expanded_groups(tmp_path: Path):
    """Emoji picker carries a larger, deduped, grouped set and a scrollable menu."""
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        src = _ui_source_text()
        emoji_src = (WATCH_UI_SRC / "lib" / "emoji.ts").read_text(encoding="utf-8")
        for label in ("Favorites", "Faces", "People & Gestures", "Work & Dev", "Nature & Weather", "Food & Drink", "Animals"):
            assert f'label: "{label}"' in emoji_src, f"missing emoji group {label}"
        for marker in ("EMOJI_GROUPS", "EMOJI_GROUP_LABELS", "EMOJIS", "EMOJI_COUNT"):
            assert marker in emoji_src
        for emoji in ("😀", "😴", "🕯️", "✅", "🤝", "🚀"):
            assert f'"{emoji}"' in emoji_src
        assert "emoji-grid" in src and "emoji-label" in src and "emoji-item" in src
        assert "EMOJI_GROUPS.map" in src and "onPick" in src
        assert "max-height: 240px" in src and "overflow-y: auto" in src
        # Keep-open multi-pick: clicking an item does not close; Escape/outside click close.
        assert "onMouseDown" in src and "e.preventDefault()" in src
        assert "Escape" in src and "onClose" in src
    finally:
        server.shutdown()
        server.server_close()


def test_watch_file_browser_api_and_ui_markup(tmp_path: Path):
    """Read-only file browser: list/read endpoints, root + sensitive-path guards, UI entry."""
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr.reset(title="File Browser Markup", cwd=str(ws))
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    md = ws / "notes.md"
    md.write_text("# Title\n\n| A | B |\n|---|---|\n| 1 | 2 |\n", encoding="utf-8")
    blob = ws / "blob.bin"
    blob.write_bytes(b"\x00\x01\x02binary\xff")
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    prompt_dir = store.home_dir / "prompts" / "sw-test"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    (prompt_dir / "w1.initial.txt").write_text("private prompt", encoding="utf-8")

    def get(path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        src = _assert_ui_shell(f"http://127.0.0.1:{port}")
        assert "RightPane" in src and "FilesPanel" in src and "FileTree" in src and "FileViewer" in src
        assert "filesList" in src and 'role="tree"' in src
        assert "filesBreadcrumb" in src and "filesTreeMsg" in src and "filesFilter" in src and "filesUp" in src
        for marker in ("filesPath", "filesRoots", "filesMasterBtn", "filesRendered", "filesRawBtn",
                       "filesRefresh", "filesCopy", "filesViewName", "filesMeta", "filesBody",
                       "filesAutoBtn"):
            assert marker in src, f"missing UI marker {marker}"
        assert "Filter loaded tree" in src and "Master List" in src
        assert "aria-expanded" in src and "twisty" in src and "files-row" in src
        assert "fetchFileStat" in src and "/api/file/stat" in src and "visibilityState" in src
        assert "renderDocMarkdown" in src and "files-removed" in src
        assert "execCommand" in src or "clipboard" in src

        status, data = get(f"/api/files?path={ws}")
        assert status == 200
        names = {e["name"] for e in data["entries"]}
        assert "notes.md" in names
        assert ".env" not in names  # sensitive file hidden/denied
        assert any(r["path"] == str(ws.resolve()) for r in data["roots"])
        # Broad Home and /tmp roots are dropped; explicit roots only.
        assert not any(r["name"] in {"Home", "/tmp"} for r in data["roots"])
        assert data["path"] == str(ws.resolve())

        status, data = get("/api/file?path=" + str(md))
        assert status == 200 and data["markdown"] is True
        assert "# Title" in data["content"] and data["binary"] is False
        # FileReadResponse extends FileStat: exists is required on text + binary reads.
        for key in ("path", "name", "size", "mtime", "mtimeMs", "exists",
                    "binary", "content", "truncated", "markdown", "language"):
            assert key in data, f"text /api/file missing {key}"
        assert data["exists"] is True and data["truncated"] is False

        status, data = get("/api/file?path=" + str(blob))
        assert status == 200 and data["binary"] is True
        for key in ("path", "name", "size", "mtime", "mtimeMs", "exists",
                    "binary", "content", "truncated", "markdown", "language"):
            assert key in data, f"binary /api/file missing {key}"
        assert data["exists"] is True and data["content"] == ""
        assert data["markdown"] is False and data["language"] == ""

        status, _ = get("/api/file?path=/etc/passwd")
        assert status == 403
        status, _ = get("/api/file?path=" + str(ws / ".env"))
        assert status == 403
        status, _ = get("/api/file?path=" + str(prompt_dir / "w1.initial.txt"))
        assert status == 403
        status, data = get("/api/files?path=" + str(ws / "missing"))
        assert status == 400 and "error" in data
    finally:
        server.shutdown()
        server.server_close()



def _file_browser_get(port: int, path: str, headers: dict[str, str] | None = None):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_watch_file_browser_denies_sensitive_paths_and_allows_roots(tmp_path: Path, monkeypatch):
    """Read-only file browser: deny names/dirs, store.home_dir wholesale, allowed roots readable."""
    import urllib.parse
    from swarm.watch import _file_browser_list

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    # Keep both the board home and fake HOME inside the allowed Swarm-workspace root
    # so these tests still exercise the deny rules after broad Home//tmp roots are dropped.
    store = SwarmStore(ws / "swarm")
    fake_home = ws / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    (ws / "notes.md").write_text("# Allowed\n", encoding="utf-8")
    (ws / ".kaggle2").write_text("not a kaggle dir\n", encoding="utf-8")
    (ws / "src").mkdir()
    (ws / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="File Browser Security", cwd=str(ws))
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    denied_names = [
        ".git-credentials", ".credentials.yaml", ".credentials.yml", "credentials.json",
        ".credentials.json", "credentials.yaml", ".yarnrc", ".yarnrc.yml", ".viminfo",
        ".lesshst", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".env", ".env.local",
        ".env.production", ".ENV", ".netrc", ".npmrc", ".pypirc", ".bash_history",
        ".zsh_history", ".python_history", ".node_repl_history", ".psql_history",
        ".rediscli_history", ".sqlite_history", ".mysql_history", "custom_history",
    ]
    skip_dirs = [
        ".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache",
        ".ruff_cache", ".ssh", ".gnupg", ".aws", ".kube", ".dsh", ".dsh-lite",
        ".kaggle", ".docker",
    ]
    for name in denied_names:
        (ws / name).write_text("secret\n", encoding="utf-8")
    for name in skip_dirs:
        d = ws / name
        d.mkdir()
        (d / "secret.txt").write_text("secret\n", encoding="utf-8")
    (ws / ".kaggle" / "jupyter_url").write_text("bearer-token\n", encoding="utf-8")

    # Fake home contains credential/config/history paths that must stay hidden/403.
    home_denied_files = [
        ".netrc", ".npmrc", ".pypirc", ".bash_history", ".zsh_history",
        ".python_history", ".node_repl_history", ".env", ".credentials.yaml",
        ".yarnrc", ".psql_history",
    ]
    for name in home_denied_files:
        (fake_home / name).write_text("home-secret\n", encoding="utf-8")
    for rel in (
        ".kaggle/jupyter_url",
        ".docker/config.json",
        ".config/gh/hosts.yml",
        ".config/gcloud/creds.json",
        ".config/swarmforge/config.json",
        ".config/opencode/config.json",
        ".config/fish/fish_history",
        ".dsh/profile.txt",
        ".dsh-lite/credentials.json",
        ".nuget/NuGet/NuGet.Config",
        ".azure/token",
        ".local/share/keyrings/a",
    ):
        p = fake_home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("denied-home\n", encoding="utf-8")
    # Allowed files under the workspace / explicit dsh-lite repo root.
    (fake_home / "allowed-home.txt").write_text("home-ok\n", encoding="utf-8")
    (fake_home / "repos" / "dsh-lite").mkdir(parents=True)
    (fake_home / "repos" / "dsh-lite" / "README.md").write_text("# dsh-lite ok\n", encoding="utf-8")

    # Whole board home (swarms/logs/prompts/patches/runs/room_updates/backups/worktrees/state).
    store_paths = [
        store.home_dir / "swarms" / "s1.json",
        store.home_dir / "logs" / "s1" / "w1.jsonl",
        store.home_dir / "logs" / "s1" / "w1.prompts.jsonl",
        store.home_dir / "prompts" / "s1" / "w1.initial.txt",
        store.home_dir / "patches" / "p.patch",
        store.home_dir / "runs" / "r1.jsonl",
        store.home_dir / "room_updates" / "backups" / "watch-file-browser" / "watch.py.bak",
        store.home_dir / "backups" / "b.json",
        store.home_dir / "worktrees" / "wt" / "file.txt",
    ]
    for p in store_paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("board-secret\n", encoding="utf-8")
    state_path = store.home_dir / "state.json"
    assert state_path.is_file()

    def get(path: str, headers: dict[str, str] | None = None):
        return _file_browser_get(port, path, headers)

    def file_url(p: Path | str) -> str:
        return "/api/file?path=" + urllib.parse.quote(str(p), safe="")

    def files_url(p: Path | str) -> str:
        return "/api/files?path=" + urllib.parse.quote(str(p), safe="")

    try:
        # Allowed explicit roots present and allowed reads still work.
        status, data = get("/api/files")
        assert status == 200
        assert data["path"] == str(ws.resolve())
        roots_by_name = {r["name"]: r["path"] for r in data["roots"]}
        assert roots_by_name.get("Swarm workspace") == str(ws.resolve())
        assert roots_by_name.get("dsh-lite repo") == str((fake_home / "repos" / "dsh-lite").resolve())
        assert "Home" not in roots_by_name and "/tmp" not in roots_by_name

        status, data = get(file_url(ws / "notes.md"))
        assert status == 200 and data["content"] == "# Allowed\n"
        status, data = get(file_url(ws / ".kaggle2"))
        assert status == 200 and "not a kaggle dir" in data["content"]
        status, data = get(files_url(ws / "src"))
        assert status == 200 and {e["name"] for e in data["entries"]} == {"app.py"}
        status, data = get(file_url(fake_home / "allowed-home.txt"))
        assert status == 200 and data["content"] == "home-ok\n"
        status, data = get(file_url(fake_home / "repos" / "dsh-lite" / "README.md"))
        assert status == 200 and "dsh-lite ok" in data["content"]
        status, data = get(files_url(fake_home / "repos" / "dsh-lite"))
        assert status == 200 and {e["name"] for e in data["entries"]} == {"README.md"}

        # Workspace listing hides all denied names, skip dirs and the board home.
        status, data = get(files_url(ws))
        assert status == 200
        listed = {e["name"] for e in data["entries"]}
        assert "notes.md" in listed and "src" in listed and ".kaggle2" in listed
        assert listed.isdisjoint(set(denied_names) | set(skip_dirs))
        assert store.home_dir.name not in listed

        # Every denied file name is 403 on read.
        for name in denied_names:
            status, data = get(file_url(ws / name))
            assert status == 403, f"{name}: {status} {data}"
            assert "restricted" in data.get("error", "") or "outside" in data.get("error", "")

        # Every skip dir and file inside it is 403 on list/read; .kaggle token is 403.
        for name in skip_dirs:
            d = ws / name
            status, data = get(files_url(d))
            assert status == 403, f"{name}: {status} {data}"
            status, data = get(file_url(d / "secret.txt"))
            assert status == 403, f"{name}/secret.txt: {status} {data}"
        status, data = get(file_url(ws / ".kaggle" / "jupyter_url"))
        assert status == 403

        # Home-root deny names, sensitive dirs and credential prefixes are 403 and hidden.
        for name in home_denied_files:
            status, data = get(file_url(fake_home / name))
            assert status == 403, f"home/{name}: {status} {data}"
        for rel in (
            ".kaggle/jupyter_url",
            ".docker/config.json",
            ".config/gh/hosts.yml",
            ".config/gcloud/creds.json",
            ".config/swarmforge/config.json",
            ".config/opencode/config.json",
            ".config/fish/fish_history",
            ".dsh/profile.txt",
            ".dsh-lite/credentials.json",
            ".nuget/NuGet/NuGet.Config",
            ".azure/token",
            ".local/share/keyrings/a",
        ):
            p = fake_home / rel
            status, data = get(file_url(p))
            assert status == 403, f"home/{rel}: {status} {data}"
            status, data = get(files_url(p.parent))
            assert status == 403, f"home/{rel} parent list: {status} {data}"

        status, data = get(files_url(fake_home))
        assert status == 200
        home_listed = {e["name"] for e in data["entries"]}
        assert "allowed-home.txt" in home_listed and "repos" in home_listed
        for hidden in (".kaggle", ".docker", ".ssh", ".gnupg", ".aws", ".kube", ".dsh", ".dsh-lite", ".azure", ".nuget"):
            assert hidden not in home_listed, f"{hidden} leaked in Home listing"
        for hidden_file in home_denied_files:
            assert hidden_file not in home_listed, f"{hidden_file} leaked in Home listing"
        # .config itself may be listed, but denied child config dirs are hidden inside it.
        status, data = get(files_url(fake_home / ".config"))
        assert status == 200
        cfg_listed = {e["name"] for e in data["entries"]}
        assert cfg_listed.isdisjoint({"gh", "gcloud", "swarmforge", "opencode", "fish"})

        # Whole store.home_dir is denied: direct list/read 403, hidden from workspace listing.
        status, data = get(files_url(store.home_dir))
        assert status == 403
        status, data = get(files_url(store.home_dir / "swarms"))
        assert status == 403
        status, data = get(files_url(store.home_dir / "logs"))
        assert status == 403
        status, data = get(file_url(state_path))
        assert status == 403, f"state.json: {status} {data}"
        for p in store_paths:
            status, data = get(file_url(p))
            assert status == 403, f"store path {p}: {status} {data}"

        # Default listing target must itself pass deny checks.
        status, data = _file_browser_list("", [{"name": "denied-root", "path": str(store.home_dir)}], store)
        assert status == 403 and "restricted" in data.get("error", "")
        # Empty roots must never fall back to listing Home (sentinel #1646).
        status, data = _file_browser_list("", [], store)
        assert status == 403 and data.get("error") == "no allowed roots"
        assert "entries" not in data and "path" not in data

        # SWARM_FILES_ROOTS pointing at denied dirs is filtered from roots and unreadable.
        monkeypatch.setenv(
            "SWARM_FILES_ROOTS",
            os.pathsep.join([str(fake_home / ".kaggle"), str(store.home_dir)]),
        )
        status, data = get("/api/files")
        assert status == 200
        root_paths = {Path(r["path"]).resolve() for r in data["roots"]}
        assert (fake_home / ".kaggle").resolve() not in root_paths
        assert store.home_dir.resolve() not in root_paths
        status, data = get(file_url(fake_home / ".kaggle" / "jupyter_url"))
        assert status == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_file_browser_blocks_traversal_and_symlink_escapes(tmp_path: Path, monkeypatch):
    """Traversal, URL-encoded escapes, symlinks to outside roots or board home all return 403."""
    import urllib.parse

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    fake_home = ws / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    (ws / "allowed.txt").write_text("allowed\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws / "credentials.yaml").mkdir()
    (ws / "credentials.yaml" / "child.txt").write_text("denied child\n", encoding="utf-8")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="File Browser Escapes", cwd=str(ws))
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str):
        return _file_browser_get(port, path)

    def file_url(p: Path | str) -> str:
        return "/api/file?path=" + urllib.parse.quote(str(p), safe="")

    def files_url(p: Path | str) -> str:
        return "/api/files?path=" + urllib.parse.quote(str(p), safe="")

    # Symlinks escaping allowed roots, chains, sensitive targets, board home, denied home prefix.
    (ws / "link_etc").symlink_to("/etc/passwd")
    (ws / "link_chain").symlink_to(ws / "link_etc")
    (ws / "link_env").symlink_to(ws / ".env")
    (ws / "link_chain_env").symlink_to(ws / "link_env")
    (ws / "link_store").symlink_to(store.home_dir)
    (store.home_dir / "logs").mkdir(parents=True, exist_ok=True)
    (store.home_dir / "logs" / "secret.jsonl").write_text("board-secret\n", encoding="utf-8")
    (ws / "link_home_denied").symlink_to(fake_home / ".kaggle")
    (fake_home / ".kaggle").mkdir()
    (fake_home / ".kaggle" / "jupyter_url").write_text("bearer-token\n", encoding="utf-8")
    (ws / "link_chain_home").symlink_to(ws / "link_home_denied" / "jupyter_url")

    try:
        # Direct and lexical traversal outside all allowed roots.
        status, _ = get("/api/file?path=/etc/passwd")
        assert status == 403
        traversal = str(ws) + "/../../../../../etc/passwd"
        status, data = get(file_url(traversal))
        assert status == 403 and "outside" in data.get("error", "")
        encoded = urllib.parse.quote(traversal, safe="")
        status, _ = get("/api/file?path=" + encoded)
        assert status == 403

        # Crash hardening: NUL bytes and bad ~user return 400 JSON, not a dropped connection.
        status, data = get(file_url(str(ws / "a\x00b")))
        assert status == 400 and "invalid path" in data.get("error", "")
        status, data = get(files_url(str(ws / "a\x00b")))
        assert status == 400 and "invalid path" in data.get("error", "")
        status, data = get(file_url("~nosuchuser_xyz/file.txt"))
        assert status == 400 and "invalid path" in data.get("error", "")

        # Deny-named directory component: children under credentials.yaml/ are restricted too.
        status, data = get(file_url(ws / "credentials.yaml" / "child.txt"))
        assert status == 403 and "restricted" in data.get("error", "")
        status, data = get(files_url(ws / "credentials.yaml"))
        assert status == 403 and "restricted" in data.get("error", "")

        # Symlink to outside root, chain, sensitive target, board home, denied home prefix.
        for link in ("link_etc", "link_chain", "link_env", "link_chain_env", "link_store", "link_home_denied", "link_chain_home"):
            status, data = get(file_url(ws / link))
            assert status == 403, f"{link}: {status} {data}"
        status, data = get(file_url(ws / "link_store" / "logs" / "secret.jsonl"))
        assert status == 403
        status, data = get(files_url(ws / "link_store"))
        assert status == 403
        status, data = get(files_url(ws / "link_home_denied"))
        assert status == 403

        # Allowed file still readable, and symlink inside the allowed root is fine.
        status, data = get(file_url(ws / "allowed.txt"))
        assert status == 200 and data["content"] == "allowed\n"
        (ws / "link_ok").symlink_to(ws / "allowed.txt")
        status, data = get(file_url(ws / "link_ok"))
        assert status == 200 and data["content"] == "allowed\n"

        # SWARM_FILES_ROOTS opt-in root is listed and readable.
        extra_root = tmp_path / "extra-root"
        extra_root.mkdir()
        (extra_root / "extra.txt").write_text("extra-ok\n", encoding="utf-8")
        monkeypatch.setenv("SWARM_FILES_ROOTS", str(extra_root))
        status, data = get("/api/files")
        assert status == 200
        assert any(Path(r["path"]).resolve() == extra_root.resolve() for r in data["roots"])
        status, data = get(file_url(extra_root / "extra.txt"))
        assert status == 200 and data["content"] == "extra-ok\n"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_file_browser_host_and_origin_guard(tmp_path: Path, monkeypatch):
    """Loopback Host allowlist (DNS-rebinding fence) + cross-origin mutation rejection."""
    import urllib.parse

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    (ws / "allowed.txt").write_text("ok\n", encoding="utf-8")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Host Guard", cwd=str(ws))
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str, headers: dict[str, str] | None = None):
        return _file_browser_get(port, path, headers)

    def post(path: str, body: dict, headers: dict[str, str] | None = None):
        data = json.dumps(body).encode("utf-8")
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    file_path = "/api/file?path=" + urllib.parse.quote(str(ws / "allowed.txt"), safe="")
    try:
        # Loopback Host forms pass.
        for host_hdr in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"):
            status, data = get(file_path, {"Host": host_hdr})
            assert status == 200 and data["content"] == "ok\n", f"Host {host_hdr}: {status} {data}"
            status, data = get("/api/health", {"Host": host_hdr})
            assert status == 200 and data["ok"] is True

        # Non-loopback / malformed / wrong-port Host rejected on GET and POST.
        for host_hdr in ("evil.example", f"evil.example:{port}", f"127.0.0.1:{port + 1}", "0.0.0.0", "127.0.0.1:abc"):
            status, data = get(file_path, {"Host": host_hdr})
            assert status == 403 and "host" in data.get("error", ""), f"Host {host_hdr}: {status} {data}"
            status, data = get("/api/files", {"Host": host_hdr})
            assert status == 403 and "host" in data.get("error", "")
            status, data = post("/api/post", {"text": "blocked"}, {"Host": host_hdr})
            assert status == 403 and "host" in data.get("error", "")

        # Cross-origin mutations rejected; same-origin and no-Origin CLI pass.
        bad_origin = post("/api/post", {"text": "cross"}, {"Origin": "http://evil.example"})
        assert bad_origin[0] == 403 and "origin" in bad_origin[1].get("error", "")
        bad_site = post("/api/post", {"text": "cross"}, {"Sec-Fetch-Site": "cross-site"})
        assert bad_site[0] == 403 and "origin" in bad_site[1].get("error", "")
        bad_port = post("/api/post", {"text": "cross"}, {"Origin": f"http://127.0.0.1:{port + 1}"})
        assert bad_port[0] == 403 and "origin" in bad_port[1].get("error", "")

        good_origin = post(
            "/api/post", {"text": "same-origin ok"},
            {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"},
        )
        assert good_origin[0] == 200 and good_origin[1].get("ok") is True
        # Safe GET with a cross-site Origin is still served (mutation guard only).
        status, data = get("/api/health", {"Origin": "http://evil.example"})
        assert status == 200 and data["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_file_browser_dropped_home_tmp_roots_and_opt_in(tmp_path: Path, monkeypatch):
    """Home and broad /tmp roots are gone; paths need explicit opt-in, and opt-in still applies denies."""
    import urllib.parse

    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    home = tmp_path / "outside-home"
    home.mkdir()
    (home / "plain.txt").write_text("plain\n", encoding="utf-8")
    (home / ".kaggle").mkdir()
    (home / ".kaggle" / "jupyter_url").write_text("token\n", encoding="utf-8")
    (home / "repos" / "dsh-lite").mkdir(parents=True)
    (home / "repos" / "dsh-lite" / "README.md").write_text("# repo\n", encoding="utf-8")
    outside_tmp = tmp_path / "outside-tmp.txt"
    outside_tmp.write_text("tmp\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Root Policy", cwd=str(ws))
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str):
        return _file_browser_get(port, path)

    def file_url(p: Path | str) -> str:
        return "/api/file?path=" + urllib.parse.quote(str(p), safe="")

    try:
        status, data = get("/api/files")
        assert status == 200
        names = {r["name"] for r in data["roots"]}
        assert "Swarm workspace" in names and "dsh-lite repo" in names
        assert "Home" not in names and "/tmp" not in names

        # Home / broad /tmp paths are outside allowed roots until explicitly opted in.
        for p in (home / "plain.txt", outside_tmp, home / ".kaggle" / "jupyter_url"):
            status, data = get(file_url(p))
            assert status == 403 and "outside" in data.get("error", ""), f"{p}: {status} {data}"
        status, data = get("/api/files?path=" + urllib.parse.quote(str(home), safe=""))
        assert status == 403 and "outside" in data.get("error", "")

        # Opt-in root is listed/readable, but deny rules still apply inside it.
        monkeypatch.setenv("SWARM_FILES_ROOTS", str(home))
        status, data = get("/api/files")
        assert status == 200
        root_paths = {Path(r["path"]).resolve() for r in data["roots"]}
        assert home.resolve() in root_paths
        status, data = get(file_url(home / "plain.txt"))
        assert status == 200 and data["content"] == "plain\n"
        status, data = get(file_url(home / ".kaggle" / "jupyter_url"))
        assert status == 403 and "restricted" in data.get("error", "")

        # /tmp path becomes readable only when its directory is explicitly opted in.
        monkeypatch.setenv("SWARM_FILES_ROOTS", str(tmp_path))
        status, data = get(file_url(outside_tmp))
        assert status == 200 and data["content"] == "tmp\n"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_boot_and_file_stat_api(tmp_path: Path, monkeypatch):
    """/api/boot + /api/file/stat frozen v2 shapes, guards, mtime change and removed file."""
    import time
    import urllib.parse

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    home = ws / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    f = ws / "notes.txt"
    f.write_text("hello", encoding="utf-8")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Boot & Stat", cwd=str(ws))
    server = create_watch_server(
        store, host="127.0.0.1", port=0, default_worker="w1",
        operator_name="Op", operator_role="Operator", manager=mgr,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str, headers: dict[str, str] | None = None):
        return _file_browser_get(port, path, headers)

    def stat_url(p: Path | str) -> str:
        return "/api/file/stat?path=" + urllib.parse.quote(str(p), safe="")

    try:
        status, data = get("/api/boot")
        assert status == 200
        assert data["defaultWorker"] == "w1"
        assert data["version"] == "2.0"
        assert data["operator"]["name"] == "Op" and data["operator"]["role"] == "Operator"
        assert "color" in data["operator"]
        status, hdrs = 200, {}
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/boot")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.headers.get("Cache-Control") == "no-store"
            assert "application/json" in (resp.headers.get("Content-Type") or "")
        status, data = get("/api/boot", {"Host": "evil.example"})
        assert status == 403 and "host" in data.get("error", "")

        # Existing file stat shape (no content field).
        status, data = get(stat_url(f))
        assert status == 200
        assert data["path"] == str(f.resolve())
        assert data["name"] == "notes.txt"
        assert data["size"] == 5
        assert data["exists"] is True
        assert isinstance(data["mtimeMs"], int) and data["mtimeMs"] > 0
        assert isinstance(data["mtime"], str) and data["mtime"]
        assert "content" not in data
        old_mtime = data["mtimeMs"]

        # Content change -> mtimeMs/size change.
        time.sleep(0.02)
        f.write_text("hello world", encoding="utf-8")
        future = time.time() + 2
        os.utime(f, (future, future))
        status, data = get(stat_url(f))
        assert status == 200 and data["size"] == 11 and data["mtimeMs"] > old_mtime

        # Missing/deleted file inside allowed root: 200 exists:false, poll-friendly no error spam.
        missing = ws / "missing.txt"
        status, data = get(stat_url(missing))
        assert status == 200
        assert data["exists"] is False
        assert data["size"] == 0 and data["mtime"] == "" and data["mtimeMs"] == 0
        assert data["path"] == str(missing.resolve()) and data["name"] == "missing.txt"
        assert "error" not in data

        deleted = ws / "deleted.txt"
        deleted.write_text("x", encoding="utf-8")
        assert get(stat_url(deleted))[1]["exists"] is True
        deleted.unlink()
        status, data = get(stat_url(deleted))
        assert status == 200 and data["exists"] is False

        # Directory -> 400 path is a directory.
        status, data = get(stat_url(ws))
        assert status == 400 and "directory" in data.get("error", "")

        # Denied/outside/NUL/bad ~user guards match read/list endpoints.
        status, data = get(stat_url(ws / ".env"))
        assert status == 403 and "restricted" in data.get("error", "")
        status, data = get(stat_url(store.home_dir / "state.json"))
        assert status == 403 and "restricted" in data.get("error", "")
        status, data = get(stat_url("/etc/passwd"))
        assert status == 403 and "outside" in data.get("error", "")
        status, data = get(stat_url(str(ws / "a\x00b")))
        assert status == 400 and "invalid path" in data.get("error", "")
        status, data = get(stat_url("~nosuchuser_xyz/file"))
        assert status == 400 and "invalid path" in data.get("error", "")
        status, data = get(stat_url(f), {"Host": "evil.example"})
        assert status == 403 and "host" in data.get("error", "")

        # /api/health keeps ok+home (+ optional version).
        status, data = get("/api/health")
        assert status == 200 and data["ok"] is True and data["home"] == str(store.home_dir)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_static_serving_assets_gzip_traversal_and_guards(tmp_path: Path, monkeypatch):
    """watch_ui dist serving: index no-store, assets MIME/immutable/gzip, traversal, Host guard."""
    import gzip
    import http.client
    import shutil

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Static Serving", cwd=str(ws))
    dist = PACK / "watch_ui" / "dist"
    built = (dist / "index.html").is_file()
    if not built:
        # Test the missing-dist fallback hint, and fabricate a tiny dist via env override
        # to exercise static asset serving without requiring a full Node build.
        fake_dist = tmp_path / "fake-dist"
        (fake_dist / "assets").mkdir(parents=True)
        (fake_dist / "index.html").write_text("<!doctype html><html><head><link rel=\"stylesheet\" href=\"/assets/app.css\"></head><body><div id=\"root\"></div><script type=\"module\" src=\"/assets/app.js\"></script></body></html>", encoding="utf-8")
        js_bytes = b"console.log('watch ui test');\n" * 200
        (fake_dist / "assets" / "app.js").write_bytes(js_bytes)
        (fake_dist / "assets" / "app.css").write_text("body{color:#fff}\n", encoding="utf-8")
        monkeypatch.setenv("SWARM_WATCH_UI_DIST", str(fake_dist))
        dist = fake_dist

    # Discover the actual hashed asset filenames from dist/index.html (per #1383):
    # Vite emits content-hashed assets such as /assets/index-<hash>.js and
    # /assets/style-<hash>.css, so tests must not hardcode /assets/app.js.
    index_text = (dist / "index.html").read_text(encoding="utf-8")
    asset_refs = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index_text)
    js_refs = [ref for ref in asset_refs if ref.endswith(".js")]
    css_refs = [ref for ref in asset_refs if ref.endswith(".css")]
    assert js_refs and css_refs, f"dist index.html must reference /assets JS+CSS: {asset_refs}"
    js_asset = js_refs[0]
    css_asset = css_refs[0]
    expected_js = (dist / js_asset.lstrip("/")).read_bytes()
    expected_css = (dist / css_asset.lstrip("/")).read_bytes()

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str, headers: dict[str, str] | None = None):
        return _file_browser_get(port, path, headers)

    def raw(method: str, path: str, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, hdrs, body

    try:
        # Index: 200 text/html no-store; exact dist/index.html bytes; contains root + asset refs.
        for idx_path in ("/", "/index.html"):
            status, hdrs, body = raw("GET", idx_path, {"Host": f"127.0.0.1:{port}"})
            assert status == 200, f"{idx_path}: {status} {body[:200]}"
            assert hdrs.get("content-type", "").startswith("text/html")
            assert hdrs.get("cache-control") == "no-store"
            assert body == (dist / "index.html").read_bytes()
            text = body.decode("utf-8")
            assert 'id="root"' in text and "/assets/" in text

        # Assets: MIME, immutable cache, content-length, identity bytes.
        status, hdrs, body = raw("GET", js_asset)
        assert status == 200 and body == expected_js
        assert hdrs.get("content-type") == "application/javascript; charset=utf-8"
        assert hdrs.get("cache-control") == "public, max-age=31536000, immutable"
        assert hdrs.get("content-length") == str(len(expected_js))
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("vary") == "Accept-Encoding"

        status, hdrs, body = raw("GET", css_asset)
        assert status == 200 and body == expected_css
        assert hdrs.get("content-type") == "text/css; charset=utf-8"
        assert hdrs.get("cache-control") == "public, max-age=31536000, immutable"

        # Gzip when accepted: Content-Encoding gzip + Vary + decompress equals identity bytes.
        status, hdrs, body = raw("GET", js_asset, {"Accept-Encoding": "gzip"})
        assert status == 200 and hdrs.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in hdrs.get("vary", "")
        assert gzip.decompress(body) == expected_js
        status, hdrs, body = raw("GET", css_asset, {"Accept-Encoding": "gzip, deflate"})
        assert status == 200 and hdrs.get("content-encoding") == "gzip"
        assert gzip.decompress(body) == expected_css

        # Unknown asset -> 404; traversal/encoded traversal never escapes assets dir.
        status, _, _ = raw("GET", "/assets/does-not-exist.js")
        assert status == 404
        for bad_path in (
            "/assets/../index.html",
            "/assets/%2e%2e/index.html",
            "/assets/..%2f..%2fpackage.json",
            "/assets/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
            "/assets/../../../../etc/passwd",
        ):
            status, _, body = raw("GET", bad_path)
            assert status in (403, 404), f"{bad_path}: {status}"
            assert b"root:x:" not in body and b'"name": "dsh-lite"' not in body

        # Host/Origin guard still first for static + APIs.
        status, data = get("/", {"Host": "evil.example"})
        assert status == 403 and "host" in data.get("error", "")
        status, data = get(js_asset, {"Host": f"evil.example:{port}"})
        assert status == 403 and "host" in data.get("error", "")
        status, hdrs, body = raw("GET", js_asset, {"Host": f"localhost:{port}"})
        assert status == 200 and body == expected_js
        status, data = get("/api/boot", {"Host": "evil.example"})
        assert status == 403 and "host" in data.get("error", "")
        status, data = get("/api/boot", {"Host": f"127.0.0.1:{port}"})
        assert status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_gzip_json_sse_snapshot_zero_and_head(tmp_path: Path, monkeypatch):
    """Perf follow-up: gzip JSON/SSE, snapshot=0 stream, HEAD static, q=0 negotiation."""
    import gzip
    import http.client
    import urllib.parse
    import zlib

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Gzip SSE Head Test", cwd=str(ws))
    mgr.add(name="w1", brief="perf task")
    sid = mgr.active_swarm_id
    log_file = store.worker_log_path(sid, "w1")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        json.dumps({"type": "status", "phase": "turn_start", "ts": now_iso()}) + "\n",
        encoding="utf-8",
    )
    big = ws / "big.txt"
    big.write_text(("line of text for gzip response testing\n" * 120), encoding="utf-8")

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def raw(method: str, path: str, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, hdrs, body

    try:
        # --- gzip JSON: large responses compressed + Vary; identity without header ---
        status, hdrs, gz = raw("GET", f"/api/swarm?id={sid}", {"Accept-Encoding": "gzip"})
        assert status == 200
        assert hdrs.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in hdrs.get("vary", "")
        assert gz[:2] == b"\x1f\x8b"
        assert int(hdrs.get("content-length", "0")) == len(gz)
        gz_snap = json.loads(gzip.decompress(gz))

        status, hdrs_plain, plain = raw("GET", f"/api/swarm?id={sid}")
        assert status == 200 and "content-encoding" not in hdrs_plain
        assert gz_snap == json.loads(plain)
        assert len(gz) < len(plain)

        status, hdrs, gz = raw(
            "GET",
            "/api/file?path=" + urllib.parse.quote(str(big), safe=""),
            {"Accept-Encoding": "gzip"},
        )
        assert status == 200 and hdrs.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in hdrs.get("vary", "")
        gz_file = json.loads(gzip.decompress(gz))
        assert gz_file["exists"] is True
        assert "line of text for gzip response testing" in gz_file["content"]
        status, _, plain = raw("GET", "/api/file?path=" + urllib.parse.quote(str(big), safe=""))
        assert gz_file == json.loads(plain)
        assert len(gz) < len(plain)

        # Small JSON stays identity (threshold ~1KB); q=0 disables gzip.
        status, hdrs, body = raw("GET", "/api/boot", {"Accept-Encoding": "gzip"})
        assert status == 200 and "content-encoding" not in hdrs
        assert json.loads(body)["version"] == "2.0"
        for enc in ("gzip;q=0", "gzip;q=0.0, *;q=0", "*;q=0"):
            status, hdrs, body = raw("GET", f"/api/swarm?id={sid}", {"Accept-Encoding": enc})
            assert status == 200 and "content-encoding" not in hdrs, f"q=0 failed for {enc}"
            assert json.loads(body)["id"] == sid

        # --- HEAD static: 200 headers, Content-Length, no body ---
        status, hdrs, idx_body = raw("GET", "/")
        assert status == 200
        idx_len = int(hdrs.get("content-length", "0"))
        assert idx_len == len(idx_body)
        for path in ("/", "/index.html"):
            status, hdrs, body = raw("HEAD", path)
            assert status == 200, f"HEAD {path}: {status}"
            assert body == b""
            assert hdrs.get("content-type", "").startswith("text/html")
            assert hdrs.get("cache-control") == "no-store"
            assert int(hdrs.get("content-length", "0")) == idx_len

        refs = re.findall(r'(?:src|href)="(/assets/[^"]+)"', idx_body.decode("utf-8"))
        js_ref = next(ref for ref in refs if ref.endswith(".js"))
        status, hdrs, js_plain = raw("GET", js_ref)
        assert status == 200
        status, hdrs, js_gz = raw("GET", js_ref, {"Accept-Encoding": "gzip"})
        assert status == 200 and hdrs.get("content-encoding") == "gzip"

        status, hdrs, body = raw("HEAD", js_ref)
        assert status == 200 and body == b""
        assert hdrs.get("content-type") == "application/javascript; charset=utf-8"
        assert hdrs.get("cache-control") == "public, max-age=31536000, immutable"
        assert "Accept-Encoding" in hdrs.get("vary", "")
        assert int(hdrs.get("content-length", "0")) == len(js_plain)

        status, hdrs, body = raw("HEAD", js_ref, {"Accept-Encoding": "gzip"})
        assert status == 200 and body == b""
        assert hdrs.get("content-encoding") == "gzip"
        assert int(hdrs.get("content-length", "0")) == len(js_gz)

        status, hdrs, body = raw("HEAD", "/assets/does-not-exist.js")
        assert status == 404 and body == b""
        for bad in ("/assets/../index.html", "/assets/%2e%2e/index.html"):
            status, hdrs, body = raw("HEAD", bad)
            assert status in (403, 404) and body == b""
        status, _, _ = raw("HEAD", "/", {"Host": "evil.example"})
        assert status == 403

        # --- gzip SSE: gzip Content-Encoding + incremental frames with Z_SYNC_FLUSH ---
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "GET",
            f"/api/stream?swarm={sid}&worker=w1",
            headers={"Accept-Encoding": "gzip"},
        )
        resp = conn.getresponse()
        try:
            assert resp.status == 200
            assert "text/event-stream" in resp.getheader("Content-Type", "")
            assert resp.getheader("Content-Encoding") == "gzip"
            assert "Accept-Encoding" in resp.getheader("Vary", "")
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw_seen = b""
            text = b""
            deadline = time.monotonic() + 8.0

            def pump_until(marker: bytes) -> None:
                nonlocal raw_seen, text
                while marker not in text:
                    assert time.monotonic() < deadline, f"timed out waiting for {marker!r}"
                    chunk = resp.read1(4096)
                    assert chunk, f"SSE gzip stream closed waiting for {marker!r}"
                    raw_seen += chunk
                    text += dec.decompress(chunk)

            pump_until(b"event: snapshot")
            pump_until(b"event: worker_init")
            assert raw_seen[:2] == b"\x1f\x8b"
            body_text = text.decode("utf-8", errors="replace")
            m = re.search(r"event: snapshot\ndata: (.*)\n", body_text)
            assert m, "decompressed SSE missing snapshot frame"
            snap = json.loads(m.group(1))
            assert snap["title"] == "Gzip SSE Head Test"
            assert "event: worker_init" in body_text

            mgr.post_message(text="SSE gzip live push")
            pump_until(b"SSE gzip live push")
            body_text = text.decode("utf-8", errors="replace")
            assert "event: posts" in body_text
            assert "SSE gzip live push" in body_text
        finally:
            conn.close()

        # --- snapshot=0: skip initial full snapshot; worker_init + posts deltas still flow ---
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/stream?swarm={sid}&worker=w1&snapshot=0",
            timeout=5,
        ) as sse:
            assert sse.status == 200
            assert "text/event-stream" in sse.headers.get("Content-Type", "")
            assert sse.headers.get("Content-Encoding") is None
            first_ev = sse.readline().decode("utf-8").strip()
            first_data = sse.readline().decode("utf-8").strip()
            _ = sse.readline()
            assert first_ev == "event: worker_init", f"snapshot=0 first event was {first_ev!r}"
            assert first_data.startswith("data: ")
            wi = json.loads(first_data[len("data: "):])
            assert wi["worker"] == "w1" and isinstance(wi["events"], list)

            mgr.post_message(text="snapshot=0 live push")
            saw_posts = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                line = sse.readline().decode("utf-8").strip()
                assert line != "event: snapshot", "snapshot=0 must not send initial snapshot"
                if line == "event: posts":
                    payload = sse.readline().decode("utf-8").strip()
                    assert "snapshot=0 live push" in payload
                    saw_posts = True
                    break
            assert saw_posts is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_file_roots_cache_refreshes_on_swarm_and_cwd_change(tmp_path: Path, monkeypatch):
    """Perf #1484: cached file roots must refresh on cwd change + swarm switch; Nagle off."""
    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws3 = tmp_path / "ws3"
    for d in (ws1, ws2, ws3):
        d.mkdir()
    (ws1 / "one.txt").write_text("one", encoding="utf-8")
    (ws2 / "two.txt").write_text("two", encoding="utf-8")
    (ws3 / "three.txt").write_text("three", encoding="utf-8")

    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Roots Cache One", cwd=str(ws1))
    sid1 = mgr.active_swarm_id
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str):
        return _file_browser_get(port, path)

    def roots() -> dict[str, str]:
        status, data = get("/api/files")
        assert status == 200, data
        return {r["name"]: r["path"] for r in data["roots"]}

    try:
        assert server.RequestHandlerClass.disable_nagle_algorithm is True
        assert roots().get("Swarm workspace") == str(ws1.resolve())
        status, _ = get("/api/file?path=" + str(ws2 / "two.txt"))
        assert status == 403

        # Same active swarm, cwd changed -> swarm file signature changes cache key.
        swarm = store.load_swarm(sid1)
        assert swarm is not None
        swarm["cwd"] = str(ws2)
        swarm["title"] = "Roots Cache Cwd Changed"
        store.save_swarm(swarm)
        assert roots().get("Swarm workspace") == str(ws2.resolve())
        status, _ = get("/api/file?path=" + str(ws1 / "one.txt"))
        assert status == 403

        # Swarm switch -> active id changes cache key; old root must no longer be allowed.
        mgr.reset(title="Roots Cache Three", cwd=str(ws3))
        assert mgr.active_swarm_id != sid1
        assert roots().get("Swarm workspace") == str(ws3.resolve())
        status, _ = get("/api/file?path=" + str(ws2 / "two.txt"))
        assert status == 403
        status, data = get("/api/file/stat?path=" + str(ws3 / "three.txt"))
        assert status == 200 and data["exists"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_snapshot_zero_worker_init_tail_limit(tmp_path: Path, monkeypatch):
    """#1551: snapshot=0 defaults worker_init tail to 50; full stays 180; explicit limit wins."""
    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Tail Limit Test", cwd=str(ws))
    mgr.add(name="w1", brief="tail limit task")
    sid = mgr.active_swarm_id
    log_file = store.worker_log_path(sid, "w1")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "\n".join(
            json.dumps({"type": "status", "phase": "step_start", "seq": i, "ts": now_iso()})
            for i in range(1, 71)
        )
        + "\n",
        encoding="utf-8",
    )

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def worker_init_events(path: str) -> list[dict]:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as sse:
            assert sse.status == 200
            ev = sse.readline().decode("utf-8").strip()
            data = sse.readline().decode("utf-8").strip()
            _ = sse.readline()
            if ev == "event: snapshot":
                assert data.startswith("data: ")
                ev = sse.readline().decode("utf-8").strip()
                data = sse.readline().decode("utf-8").strip()
                _ = sse.readline()
            assert ev == "event: worker_init", f"unexpected first event {ev!r}"
            assert data.startswith("data: ")
            payload = json.loads(data[len("data: "):])
            assert payload["worker"] == "w1"
            return payload["events"]

    try:
        # Full-snapshot stream: default 180 cap -> all 70 events.
        events = worker_init_events(f"/api/stream?swarm={sid}&worker=w1")
        assert len(events) == 70
        assert [e["seq"] for e in events] == list(range(1, 71))

        # snapshot=0 default: compact 50-event tail (seq 21..70).
        events = worker_init_events(f"/api/stream?swarm={sid}&worker=w1&snapshot=0")
        assert len(events) == 50
        assert [e["seq"] for e in events] == list(range(21, 71))

        # Explicit ?limit= overrides both defaults, clamped to 20..300.
        events = worker_init_events(f"/api/stream?swarm={sid}&worker=w1&snapshot=0&limit=60")
        assert len(events) == 60
        assert [e["seq"] for e in events] == list(range(11, 71))
        events = worker_init_events(f"/api/stream?swarm={sid}&worker=w1&snapshot=0&limit=300")
        assert len(events) == 70
        assert [e["seq"] for e in events] == list(range(1, 71))
        events = worker_init_events(f"/api/stream?swarm={sid}&worker=w1&limit=20")
        assert len(events) == 20
        assert [e["seq"] for e in events] == list(range(51, 71))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_events_only_worker_stream(tmp_path: Path, monkeypatch):
    """#1597: events_only=1 (alias worker_only=1) streams only worker_init/worker_events."""
    import http.client
    import select
    import zlib

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Events Only Test", cwd=str(ws))
    mgr.add(name="w1", brief="events only task")
    sid = mgr.active_swarm_id
    log_file = store.worker_log_path(sid, "w1")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "\n".join(
            json.dumps({"type": "status", "phase": "step_start", "seq": i, "ts": now_iso()})
            for i in range(1, 71)
        )
        + "\n",
        encoding="utf-8",
    )

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def read_event(resp):
        ev = resp.readline().decode("utf-8").strip()
        data = resp.readline().decode("utf-8").strip()
        _ = resp.readline()
        return ev, data

    try:
        # events_only=1: no snapshot, default 50-event worker_init, no board frames.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", f"/api/stream?swarm={sid}&worker=w1&events_only=1")
        resp = conn.getresponse()
        try:
            assert resp.status == 200
            assert "text/event-stream" in (resp.getheader("Content-Type") or "")
            ev, data = read_event(resp)
            assert ev == "event: worker_init", f"unexpected first event {ev!r}"
            payload = json.loads(data[len("data: "):])
            assert payload["worker"] == "w1"
            assert len(payload["events"]) == 50
            assert [e["seq"] for e in payload["events"]] == list(range(21, 71))

            # Board post must NOT produce posts/meta/snapshot frames on events_only.
            mgr.post_message(text="events-only ignores board post")
            sock = getattr(getattr(resp.fp, "raw", None), "_sock", None) or conn.sock
            assert sock is not None
            unexpected: list[str] = []
            deadline = time.monotonic() + 0.8
            while time.monotonic() < deadline:
                ready, _, _ = select.select([sock], [], [], max(0.0, deadline - time.monotonic()))
                if not ready:
                    break
                line = resp.readline().decode("utf-8").strip()
                if not line:
                    break
                if line in ("event: posts", "event: meta", "event: snapshot"):
                    unexpected.append(line)
            assert unexpected == [], f"events_only leaked board frames: {unexpected}"

            # Worker log append still arrives as worker_events.
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({"type": "final", "seq": 71, "text": "events only live", "ts": now_iso()}) + "\n"
                )
            saw_worker_events = False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                line = resp.readline().decode("utf-8").strip()
                if line == "event: worker_events":
                    data = resp.readline().decode("utf-8").strip()
                    _ = resp.readline()
                    we = json.loads(data[len("data: "):])
                    assert we["worker"] == "w1"
                    assert any(e.get("text") == "events only live" for e in we["events"])
                    saw_worker_events = True
                    break
                assert line not in ("event: posts", "event: meta", "event: snapshot")
            assert saw_worker_events is True
        finally:
            conn.close()

        # Alias worker_only=1 + explicit limit=20.
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/stream?swarm={sid}&worker=w1&worker_only=1&limit=20",
            timeout=5,
        ) as sse:
            assert sse.status == 200
            ev = sse.readline().decode("utf-8").strip()
            data = sse.readline().decode("utf-8").strip()
            _ = sse.readline()
            assert ev == "event: worker_init"
            payload = json.loads(data[len("data: "):])
            assert [e["seq"] for e in payload["events"]] == list(range(52, 72))

        # events_only=1 + gzip: compressed stream, first decoded frame is worker_init only.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "GET",
            f"/api/stream?swarm={sid}&worker=w1&events_only=1",
            headers={"Accept-Encoding": "gzip"},
        )
        resp = conn.getresponse()
        try:
            assert resp.status == 200
            assert resp.getheader("Content-Encoding") == "gzip"
            assert "Accept-Encoding" in (resp.getheader("Vary") or "")
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            text = b""
            deadline = time.monotonic() + 5.0
            while b"event: worker_init" not in text:
                assert time.monotonic() < deadline
                chunk = resp.read1(4096)
                assert chunk
                text += dec.decompress(chunk)
            assert b"event: snapshot" not in text
            assert b"event: worker_init" in text
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_sse_client_close_releases_handler_thread(tmp_path: Path, monkeypatch):
    """#1633: closing an SSE client releases the handler thread promptly (no 15s linger)."""
    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="SSE Close Test", cwd=str(ws))
    mgr.add(name="w1", brief="sse close task")
    sid = mgr.active_swarm_id
    log_file = store.worker_log_path(sid, "w1")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        json.dumps({"type": "status", "phase": "turn_start", "ts": now_iso()}) + "\n",
        encoding="utf-8",
    )

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def handler_threads() -> list[threading.Thread]:
        # Count only this server's request-handler threads (not unrelated threads
        # from other tests that may be exiting concurrently).
        return [
            t
            for t in threading.enumerate()
            if getattr(getattr(t, "_target", None), "__self__", None) is server
        ]

    def wait_for_threads(target: int, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(handler_threads()) <= target:
                return True
            time.sleep(0.05)
        return len(handler_threads()) <= target

    try:
        baseline = len(handler_threads())
        for path in (
            f"/api/stream?swarm={sid}&worker=w1",
            f"/api/stream?swarm={sid}&worker=w1&snapshot=0",
            f"/api/stream?swarm={sid}&worker=w1&events_only=1",
        ):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as sse:
                assert sse.status == 200
                first_ev = sse.readline().decode("utf-8").strip()
                assert first_ev.startswith("event: ")
                assert len(handler_threads()) > baseline
            assert wait_for_threads(baseline), f"SSE handler thread lingered after closing {path}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_watch_meta_signature_quiet_during_holds_and_timers(tmp_path: Path, monkeypatch):
    """#1706 P1-5: post-only updates while GPU held/timer armed emit posts but no meta."""
    import http.client
    import select
    import socket

    monkeypatch.delenv("SWARM_FILES_ROOTS", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = SwarmStore(ws / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Meta Signature Test", cwd=str(ws))
    mgr.add(name="w1", brief="meta signature task")
    sid = mgr.active_swarm_id
    mgr.resource("grant", slot="gpu", name="w1", task="hold during post")
    mgr.schedule_wake("w1", 120, message="timer during post", channel="main")

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", f"/api/stream?swarm={sid}&worker=w1")
    resp = conn.getresponse()
    sock = getattr(getattr(resp.fp, "raw", None), "_sock", None) or conn.sock
    assert sock is not None

    # Drain the buffered response on a reader thread so frames already pulled
    # into http.client's BufferedReader are never missed by select() on the
    # raw socket (which caused an intermittent miss of worker_init/meta).
    import queue as _queue

    frame_queue: "_queue.Queue[tuple[str, str]]" = _queue.Queue()

    def _reader() -> None:
        try:
            while True:
                ev = resp.readline().decode("utf-8").strip()
                if not ev:
                    return
                data = resp.readline().decode("utf-8").strip()
                _ = resp.readline()
                frame_queue.put((ev, data))
        except Exception:
            return

    threading.Thread(target=_reader, daemon=True).start()

    def read_frame(timeout: float):
        try:
            return frame_queue.get(timeout=timeout)
        except _queue.Empty:
            return None

    def collect_frames(seconds: float) -> list[tuple[str, str]]:
        frames: list[tuple[str, str]] = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            frame = read_frame(max(0.0, min(0.5, deadline - time.monotonic())))
            if frame is not None:
                frames.append(frame)
        return frames

    try:
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        assert read_frame(5.0)[0] == "event: snapshot"
        assert read_frame(5.0)[0] == "event: worker_init"

        # Post-only write while GPU is held + timer armed: posts delta, NO meta frame.
        mgr.post_message(text="post while resources held")
        frames = collect_frames(1.2)
        posts = [d for e, d in frames if e == "event: posts"]
        assert posts, f"expected posts frame, got {[e for e, _ in frames]}"
        assert "post while resources held" in posts[-1]
        assert all(e != "event: meta" for e, _ in frames), f"volatile meta leaked: {[e for e, _ in frames]}"

        # A real metadata change (title) still emits meta with unchanged payload shape.
        mgr.set_title("Meta Signature Title Changed")
        frames = collect_frames(1.5)
        metas = [d for e, d in frames if e == "event: meta"]
        assert metas, f"expected meta frame on title change, got {[e for e, _ in frames]}"
        meta = json.loads(metas[-1][len("data: "):])
        assert meta["title"] == "Meta Signature Title Changed"
        for key in ("workers", "channels", "resources", "activity", "timers", "title", "headSeq"):
            assert key in meta, f"meta payload missing {key}"
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
