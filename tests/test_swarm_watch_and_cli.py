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
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "Taskboard" in html
            assert "EventSource" in html
            assert "↓ Latest" in html
            # Six-column layout: Channels | GPU | CPU | Workers | narrower taskboard | Stream.
            assert "gpu-pane" in html and "cpu-pane" in html and "workers-pane" in html
            assert "compute-pane" not in html
            assert "grid-template-columns: 200px 190px 190px 220px" in html
            assert "max-width: 820px" in html
            assert "timer-chip" in html and "data-countdown-until" in html
            assert "author-role" in html and "authorRole" in html
            assert "channelToggle" in html and "col-toggle" in html
            assert "channels-collapsed" in html and "swarm-channels-collapsed" in html
            # Out-of-band standby status on worker cards.
            assert "standby-note" in html and "standbyNote" in html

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
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "composeInput" in html and "composeSend" in html and "composeChannel" in html
            assert "syncCompose" in html and "/api/post" in html
            # Multi-line composer + @ mention autocomplete (fuzzy, Tab completes).
            assert '<textarea id="composeInput"' in html
            assert "mentionMenu" in html and "mention-item" in html
            assert "fuzzyScore" in html and "acceptMention" in html
            assert "Shift+Enter" in html
            assert "@all wakes everyone" in html and "/room-update <task> starts a room-improvement task" in html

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
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "prompt-toggle" in html and "prompt-body" in html
            assert "/api/prompt" in html and "only you can see this" in html
            assert "prompt-key" in html and "prompt-unlock" in html
            assert "X-Swarm-Prompt-Password" in html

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
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "/room-update <task>" in html
            assert "roomupd-badge" in html and "isRoomUpdatePost" in html
            # Slash-command autocomplete in the same composer popup (Tab/Enter).
            assert "commandCandidates" in html and "commandContext" in html and "filteredCommands" in html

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
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        assert 'id="composeEmoji"' in html and 'id="emojiMenu"' in html
        assert 'class="compose-emoji"' in html and 'aria-label="Insert emoji"' in html
        # Button sits between the textarea and the Send button, and is not a submit control.
        i_input = html.index('id="composeInput"')
        i_emoji = html.index('id="composeEmoji"')
        i_send = html.index('id="composeSend"')
        assert i_input < i_emoji < i_send
        emoji_btn = html[html.rfind("<button", 0, i_emoji):html.index(">", i_emoji)]
        assert 'type="button"' in emoji_btn
        # Picker: grid of emoji buttons, caret insertion, Escape/outside-click close, mention-menu coop.
        assert "const EMOJIS" in html and "emoji-item" in html and "insertEmoji" in html
        assert "closeEmojiMenu" in html and "composeEmojiMenu.addEventListener('keydown'" in html
        assert "selectionStart" in html and "setSelectionRange" in html
        assert ".emoji-menu.open" in html and ".compose-emoji" in html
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
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        m = re.search(r"const EMOJI_GROUPS = \[(.*?)\n\];", html, re.S)
        assert m, "EMOJI_GROUPS array present"
        groups = re.findall(r'label: "([^"]+)", emojis: \[(.*?)\]', m.group(1))
        assert len(groups) == 7
        labels = [label for label, _ in groups]
        assert labels[0] == "Favorites"
        emojis: list[str] = []
        for _, arr in groups:
            emojis.extend(re.findall(r"'([^']+)'", arr))
        assert len(emojis) == 220
        assert len(set(emojis)) == len(emojis), "no duplicate emojis"
        # Original 40 emojis stay available in the first group.
        orig = ['😀','😂','😅','😊','😎','🤔','😭','😡','🥳','🤝','👍','👎','👏','🙏','🔥','✅','❌','⚠️','❤️','🕯️','🚀','🎉','💡','👀','🤖','🧠','🛠️','📌','🐛','💩','☕','🍕','🎯','⚡','🧪','📈','📉','🧹','🫡','😴']
        assert emojis[:40] == orig
        # Menu is scrollable with group headings; insertion/handlers remain intact.
        assert "max-height: 240px" in html and "overflow-y: auto" in html
        assert ".emoji-label" in html and 'class="emoji-label"' in html
        assert "EMOJI_GROUPS.map" in html and "insertEmoji" in html
        # Picking an emoji keeps the picker open for multi-select; Escape/typing/outside click still close.
        insert_fn = html[html.index("function insertEmoji(ch)"):html.index("const composeEmojiBtn")]
        assert "closeEmojiMenu" not in insert_fn
        assert "selectionStart" in insert_fn and "setSelectionRange" in insert_fn
        assert "composeEmojiMenu.addEventListener('keydown'" in html
        assert "composeEmojiMenu.addEventListener('mousedown'" in html
        assert "document.addEventListener('click'" in html
    finally:
        server.shutdown()
        server.server_close()


def test_watch_file_browser_api_and_ui_markup(tmp_path: Path):
    """Read-only file browser: list/read endpoints, root + sensitive-path guards, UI entry."""
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ws = tmp_path / "workspace"
    ws.mkdir()
    md = ws / "notes.md"
    md.write_text("# Title\n\n| A | B |\n|---|---|\n| 1 | 2 |\n", encoding="utf-8")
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
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        assert 'id="filesBtn"' in html and 'id="filesOverlay"' in html
        assert "filesOpenOverlay" in html and "fRenderMd" in html and "Auto: off" in html

        status, data = get(f"/api/files?path={ws}")
        assert status == 200
        names = {e["name"] for e in data["entries"]}
        assert "notes.md" in names
        assert ".env" not in names  # sensitive file hidden/denied
        assert any(r["path"] == str(Path("/tmp").resolve()) for r in data["roots"])
        assert data["path"] == str(ws.resolve())

        status, data = get("/api/file?path=" + str(md))
        assert status == 200 and data["markdown"] is True
        assert "# Title" in data["content"] and data["binary"] is False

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
