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
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr.reset(title="File Browser Markup", cwd=str(ws))
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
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
        # Nested lazy tree markup + JS hooks (lyra): tree roles, breadcrumb, twisty, expand state.
        assert 'id="filesList"' in html and 'role="tree"' in html and 'aria-label="File tree"' in html
        assert 'id="filesBreadcrumb"' in html and 'id="filesTreeMsg"' in html
        assert 'id="filesFilter"' in html and 'id="filesUp"' in html and 'id="filesAutoBtn"' in html
        for dom_id in ("filesPath", "filesRoots", "filesMasterBtn", "filesRendered", "filesRawBtn",
                       "filesRefresh", "filesCopy", "filesViewName", "filesMeta", "filesBody"):
            assert f'id="{dom_id}"' in html, f"missing DOM id {dom_id}"
        assert "Filter loaded tree…" in html and ".files-root-btn.active" in html
        assert ".files-row" in html and ".twisty" in html and ".files-root-btn" in html
        assert "expanded: new Set()" in html and "function fTreeNode(" in html
        assert "role=\"treeitem\"" in html and "aria-expanded" in html and "twisty" in html
        assert "filesLoadChildren" in html and "filesRevealPath" in html and "filesClickDir" in html
        assert "filesClickFile" in html and "filesSetAuto" in html and "filesRefreshTree" in html
        assert "filesAutoTick" in html and "rawPref" in html and "preserveRendered" in html
        assert "execCommand" in html  # clipboard fallback for non-secure HTTP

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
