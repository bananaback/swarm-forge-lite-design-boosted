"""Stealth sentinel watcher: spot stuck/looping/off-track workers and coach them.

The sentinel is not a board worker (it never appears in ``<swarm_roster>``).  It
watches worker state, event-log activity, the board, and the Compute Board, then
posts:

- ``@coordinator [sentinel][alert|warn] <kind> @worker: <summary>`` so the
  orchestrator (and the dashboard) sees the problem with evidence.
- ``@worker [sentinel][tutor] <advice>`` (throttled per worker) telling the
  worker *how* to get unstuck: stop `sleep + poll` loops, use detached jobs and
  bounded log tails, post milestones, split long turns, read the real error, etc.

Alerts are appended to ``logs/<swarm>/alerts.jsonl`` and shown in the Web UI's
Sentinel section and `sf swarm alerts`.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from swarm.manager import SwarmManager
from swarm.resources import ensure_resource_state, list_activity, list_resources
from swarm.store import SwarmStore, normalize_stale_workers, now_iso

# Tutoring text per alert kind.  Kept concrete: the worker can act on it now.
TUTOR: dict[str, str] = {
    "polling_loop": (
        "Stop polling with `sleep N; $KJ sh ...` loops — each poll burns a turn and blocks the board. "
        "Launch the job once (`$KJ bg <name> '<cmd>'`), read it with a bounded `$KJ logs <name> -n 40`, "
        "or end your turn and let the wake deliver results. One bounded wait <=30s is fine."
    ),
    "long_command": (
        "Your command has been blocking for a long time. Detach long builds/benches/GPU jobs "
        "(`$KJ bg`, or `setsid nohup ... > log 2>&1 &`), poll once with a bounded timeout/tail, "
        "and post a milestone instead of sitting in one blocking call."
    ),
    "stalled": (
        "No event output for a while. If a tool is blocked (network/read/heredoc/stdin), cancel it and "
        "re-run with a bounded timeout; otherwise end the turn and post a short status/blocker so "
        "the coordinator knows what you are waiting on."
    ),
    "silent_worker": (
        "You have been working without a board milestone. Post a concise progress/blocker now via "
        "`$SWARM_CLI swarm post '@coordinator <status>' --from <name> --channel wave15` (or end the turn "
        "with a concise summary). No silent hoarding."
    ),
    "long_turn": (
        "This turn is approaching the 600s cap. Post what you have, split the remaining work into a "
        "short next turn, and avoid another long blocking command."
    ),
    "pending_wake": (
        "You have queued @mentions waiting. Finish the current step soon (or end the turn) so the "
        "queued messages are delivered; check `$SWARM_CLI swarm read --since <seq>`."
    ),
    "worker_down": (
        "Your last turn failed. Read the exact error (`$SWARM_CLI swarm diagnose --worker <name>`), "
        "fix the cause before retrying, and tell `@coordinator [blocked]` if it is environmental."
    ),
    "stale_gpu_hold": (
        "Your GPU auto-hold had no active GPU command and was released. Use `[REQ:gpu]` / "
        "`$SWARM_CLI swarm resource request gpu` when you actually start GPU work."
    ),
    "gpu_queue_starvation": (
        "The GPU is free while you are queued. Do not spin/wait; the sentinel/coordinator will grant "
        "it — if you no longer need it, cancel with `$SWARM_CLI swarm resource cancel gpu --worker <name>`."
    ),
    "chatter_loop": (
        "Possible ack/echo loop: too many short worker posts with no technical content. Stop replying "
        "to acknowledgements; only post substantive updates or handoffs, and omit @mentions when no "
        "action is needed."
    ),
}

_KIND_PRIORITY = {
    "stale_gpu_hold": 0,
    "worker_down": 1,
    "polling_loop": 2,
    "long_command": 3,
    "gpu_queue_starvation": 4,
    "stalled": 5,
    "silent_worker": 6,
    "long_turn": 7,
    "pending_wake": 8,
    "chatter_loop": 9,
}

_TRACKED_TOOL_KINDS = {"bash", "exec", "sh", "shell"}


def _parse_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def alerts_path(store: SwarmStore, swarm_id: str) -> Path:
    return store.logs_dir / swarm_id / "alerts.jsonl"


def _command_signature(task: Any, command: Any) -> str:
    text = f"{task or ''} {command or ''}".lower()
    if "sleep" in text and ("kaggle_jup" in text or "kaggle" in text or "$kj" in text or "kj=" in text):
        return "kaggle-poll"
    stripped = str(command or "").strip().lower()
    if stripped.startswith("sleep ") or stripped.startswith("timeout ") and "sleep" in stripped:
        return "sleep-wait"
    base = str(task or command or "").strip().lower()
    return "cmd:" + " ".join(base.split())[:80]


def _is_polling_signature(signature: str) -> bool:
    return signature in {"kaggle-poll", "sleep-wait"}


class Sentinel:
    """One watcher over a swarm (not a board worker)."""

    def __init__(
        self,
        store: SwarmStore,
        swarm_id: str | None = None,
        *,
        manager: SwarmManager | None = None,
        channel: str = "main",
        interval: float = 15.0,
        stall_seconds: float = 150.0,
        long_command_seconds: float = 90.0,
        poll_repeat: int = 3,
        poll_window_seconds: float = 600.0,
        silence_seconds: float = 300.0,
        long_turn_seconds: float = 420.0,
        pending_wake_seconds: float = 120.0,
        hold_grace_seconds: float = 45.0,
        queue_grace_seconds: float = 60.0,
        down_grace_seconds: float = 10.0,
        cooldown_seconds: float = 240.0,
        tutor_cooldown_seconds: float = 300.0,
        chatter_min_posts: int = 8,
        chatter_window_seconds: float = 120.0,
        chatter_max_avg_chars: int = 300,
        wake_workers: bool = True,
        auto_release_holds: bool = True,
        auto_grant: bool = False,
        post_alerts: bool = True,
        now_fn: Callable[[], float] | None = None,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.manager = manager or SwarmManager(
            store, swarm_id=swarm_id, create_if_missing=False
        )
        self.swarm_id = swarm_id or self.manager.active_swarm_id or store.read_state().get("activeSwarmId")
        self.channel = channel
        self.interval = float(interval)
        self.stall_seconds = float(stall_seconds)
        self.long_command_seconds = float(long_command_seconds)
        self.poll_repeat = int(poll_repeat)
        self.poll_window_seconds = float(poll_window_seconds)
        self.silence_seconds = float(silence_seconds)
        self.long_turn_seconds = float(long_turn_seconds)
        self.pending_wake_seconds = float(pending_wake_seconds)
        self.hold_grace_seconds = float(hold_grace_seconds)
        self.queue_grace_seconds = float(queue_grace_seconds)
        self.down_grace_seconds = float(down_grace_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self.tutor_cooldown_seconds = float(tutor_cooldown_seconds)
        self.chatter_min_posts = int(chatter_min_posts)
        self.chatter_window_seconds = float(chatter_window_seconds)
        self.chatter_max_avg_chars = int(chatter_max_avg_chars)
        self.wake_workers = bool(wake_workers)
        self.auto_release_holds = bool(auto_release_holds)
        self.auto_grant = bool(auto_grant)
        self.post_alerts = bool(post_alerts)
        self.now_fn = now_fn or time.time
        self.log_fn = log_fn or (lambda line: print(line, flush=True))
        self._seen: dict[str, dict[str, Any]] = {}
        self._pending_since: dict[str, float] = {}
        self._down_since: dict[str, float] = {}
        self._hold_since: dict[str, float] = {}
        self._queue_since: float | None = None
        self._cmd_calls: dict[str, dict[tuple[str, str], float]] = {}
        self._cmd_sigs: dict[str, list[tuple[str, float]]] = {}
        self._cooldown: dict[tuple[str, str], float] = {}
        self._tutor_cooldown: dict[str, float] = {}

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        sid = self.swarm_id
        if not sid:
            raise ValueError("No active swarm id")
        with self.store.locked():
            swarm = self.store.load_swarm(sid, normalize=False)
            if swarm is None:
                raise ValueError(f'Unknown swarm "{sid}"')
            if normalize_stale_workers(swarm):
                self.store.save_swarm(swarm)
            return swarm

    def _has_gpu_activity(self, resources: dict[str, Any], worker: str) -> bool:
        return any(
            a.get("worker") == worker and a.get("kind") == "gpu"
            for a in list_activity(resources)
        )

    # ------------------------------------------------------------------
    # Detection
    # ------------------------------------------------------------------
    def _detect(self, now: float) -> list[dict[str, Any]]:
        swarm = self._load()
        sid = str(swarm["id"])
        workers = swarm.get("workers") or {}
        resources = ensure_resource_state(swarm)
        activity = list_activity(resources)
        posts = (swarm.get("board") or {}).get("posts") or []

        last_post: dict[str, float] = {}
        for post in posts:
            ts = _parse_iso(post.get("timestamp"))
            if ts is not None and post.get("from"):
                last_post[str(post["from"])] = max(last_post.get(str(post["from"]), 0.0), ts)

        alerts: list[dict[str, Any]] = []

        for name, worker in workers.items():
            if not isinstance(worker, dict):
                continue
            state = worker.get("state")
            worker_alerts: list[dict[str, Any]] = []
            acts = [a for a in activity if a.get("worker") == name]

            # Track command calls -> signatures for repeated-poll detection.
            calls = self._cmd_calls.setdefault(name, {})
            sigs = self._cmd_sigs.setdefault(name, [])
            for entry in acts:
                sig = _command_signature(entry.get("task"), entry.get("command"))
                call_id = str(entry.get("callId") or sig)
                key = (call_id, sig)
                if key not in calls:
                    calls[key] = now
                    sigs.append((sig, now))
            for key, seen_at in list(calls.items()):
                if now - seen_at > self.poll_window_seconds:
                    calls.pop(key, None)
            sigs[:] = [(sig, at) for sig, at in sigs if now - at <= self.poll_window_seconds]
            if len(sigs) > 128:
                del sigs[:-128]

            if state == "working":
                started = _parse_iso(worker.get("currentRunStartedAt")) or now
                # Stalled: event log has not grown/moved for stall_seconds.
                event_path = self.store.logs_dir / sid / f"{name}.jsonl"
                try:
                    st = event_path.stat()
                    sig_state = (st.st_size, st.st_mtime_ns)
                except OSError:
                    sig_state = (0, 0)
                prev = self._seen.get(name)
                if prev is None or prev.get("sig") != sig_state:
                    self._seen[name] = {"sig": sig_state, "changed": now}
                changed = self._seen[name]["changed"]
                if now - changed >= self.stall_seconds:
                    worker_alerts.append(
                        {
                            "kind": "stalled",
                            "severity": "warn",
                            "worker": name,
                            "summary": f"no new events for {int(now - changed)}s while working",
                            "evidence": f"events log unchanged since {_iso(changed)}; stepCount={worker.get('stepCount')}",
                        }
                    )

                # Long blocking command / repeated polling loop.
                for entry in acts:
                    since = _parse_iso(entry.get("since"))
                    age = (now - since) if since else 0.0
                    cmd = str(entry.get("command") or "")
                    task = str(entry.get("task") or "")
                    sig = _command_signature(task, cmd)
                    repeats = sum(1 for s, _ in sigs if s == sig)
                    if _is_polling_signature(sig) and repeats >= self.poll_repeat:
                        worker_alerts.append(
                            {
                                "kind": "polling_loop",
                                "severity": "warn",
                                "worker": name,
                                "summary": (
                                    f"{repeats} similar '{sig}' commands in {int(self.poll_window_seconds)}s "
                                    f"— long polling with no reactive wake"
                                ),
                                "evidence": f"current `$ {cmd[:140]}` running {int(age)}s",
                            }
                        )
                        break
                    if age >= self.long_command_seconds:
                        worker_alerts.append(
                            {
                                "kind": "long_command",
                                "severity": "warn",
                                "worker": name,
                                "summary": f"command running {int(age)}s without returning",
                                "evidence": f"`$ {cmd[:160] or task[:160]}`",
                            }
                        )
                        break

                # Long turn approaching the 600s cap.
                if now - started >= self.long_turn_seconds:
                    worker_alerts.append(
                        {
                            "kind": "long_turn",
                            "severity": "warn",
                            "worker": name,
                            "summary": (
                                f"turn running {int(now - started)}s (cap 600s), "
                                f"stepCount={worker.get('stepCount')}"
                            ),
                            "evidence": f"started {worker.get('currentRunStartedAt')}",
                        }
                    )

                # Silent: no board post from this worker for silence_seconds.
                ref = max(last_post.get(name, 0.0), started)
                if now - ref >= self.silence_seconds:
                    worker_alerts.append(
                        {
                            "kind": "silent_worker",
                            "severity": "warn",
                            "worker": name,
                            "summary": f"no board post for {int(now - ref)}s while working",
                            "evidence": f"turn started {worker.get('currentRunStartedAt')}",
                        }
                    )

                # Queued mentions not yet delivered.
                if isinstance(worker.get("pendingWake"), dict):
                    pending = worker["pendingWake"]
                    since_pw = _parse_iso(pending.get("since")) or self._pending_since.setdefault(name, now)
                    if now - since_pw >= self.pending_wake_seconds:
                        worker_alerts.append(
                            {
                                "kind": "pending_wake",
                                "severity": "warn",
                                "worker": name,
                                "summary": f"queued mention pending for {int(now - since_pw)}s",
                                "evidence": f"pendingWake={worker.get('pendingWake')}",
                            }
                        )
                else:
                    self._pending_since.pop(name, None)
            else:
                self._pending_since.pop(name, None)
                self._seen.pop(name, None)

            # Worker down with a recorded error (failed/timed-out last turn).
            last_error = worker.get("lastError")
            if state in {"stopped", "error"} and last_error:
                since_down = self._down_since.setdefault(name, now)
                if now - since_down >= self.down_grace_seconds:
                    worker_alerts.append(
                        {
                            "kind": "worker_down",
                            "severity": "error",
                            "worker": name,
                            "summary": f"worker {state}: {str(last_error)[:200]}",
                            "evidence": "run `sf swarm diagnose --worker " + name + "` for file paths",
                        }
                    )
            else:
                self._down_since.pop(name, None)

            # Keep worker alerts bounded but informative; ordered by priority.
            worker_alerts.sort(key=lambda a: _KIND_PRIORITY.get(a["kind"], 20))
            alerts.extend(worker_alerts[:4])

        # Compute Board checks.
        slots = {s["id"]: s for s in list_resources(resources)}
        gpu = slots.get("gpu")
        if isinstance(gpu, dict):
            holder = gpu.get("holder")
            if holder and gpu.get("autoHeld"):
                if self._has_gpu_activity(resources, str(holder)):
                    self._hold_since.pop(str(holder), None)
                else:
                    since_hold = self._hold_since.setdefault(str(holder), now)
                    if now - since_hold >= self.hold_grace_seconds:
                        alerts.append(
                            {
                                "kind": "stale_gpu_hold",
                                "severity": "warn",
                                "worker": str(holder),
                                "summary": (
                                    f"GPU auto-held by @{holder} for {int(now - since_hold)}s "
                                    "with no active GPU command"
                                ),
                                "evidence": f"task={gpu.get('task')!r}",
                            }
                        )
            else:
                self._hold_since.clear()

            queue = gpu.get("queue") if isinstance(gpu.get("queue"), list) else []
            if not holder and queue:
                if self._queue_since is None:
                    self._queue_since = now
                if now - self._queue_since >= self.queue_grace_seconds:
                    head = queue[0] if isinstance(queue[0], dict) else {}
                    alerts.append(
                        {
                            "kind": "gpu_queue_starvation",
                            "severity": "warn",
                            "worker": str(head.get("worker") or ""),
                            "summary": (
                                f"GPU FREE while @{head.get('worker')} has been queued "
                                f"{int(now - self._queue_since)}s (priority {head.get('priority')})"
                            ),
                            "evidence": f"queue={[q.get('worker') for q in queue if isinstance(q, dict)]}",
                        }
                    )
            else:
                self._queue_since = None

        # Ack/echo loop: many short worker posts in a short window.
        recent = [
            p
            for p in posts
            if (p.get("from") not in {"coordinator", "sentinel", "system"})
            and (_parse_iso(p.get("timestamp")) or 0.0) >= now - self.chatter_window_seconds
        ]
        if len(recent) >= self.chatter_min_posts:
            avg_chars = sum(len(str(p.get("text") or "")) for p in recent) / max(1, len(recent))
            if avg_chars < self.chatter_max_avg_chars:
                alerts.append(
                    {
                        "kind": "chatter_loop",
                        "severity": "warn",
                        "worker": "*",
                        "summary": (
                            f"{len(recent)} short worker posts in {int(self.chatter_window_seconds)}s "
                            f"(avg {int(avg_chars)} chars) — possible ack/echo loop"
                        ),
                        "evidence": f"seqs {[p.get('seq') for p in recent[-8:]]}",
                    }
                )

        alerts.sort(key=lambda a: (0 if a.get("severity") == "error" else 1, _KIND_PRIORITY.get(a["kind"], 20)))
        return alerts[:12]

    # ------------------------------------------------------------------
    # Actions + emission
    # ------------------------------------------------------------------
    def _apply_action(self, alert: dict[str, Any]) -> None:
        kind = alert["kind"]
        worker = str(alert.get("worker") or "")
        try:
            if kind == "stale_gpu_hold" and self.auto_release_holds and worker:
                swarm = self._load()
                gpu = next(
                    (s for s in list_resources(ensure_resource_state(swarm)) if s["id"] == "gpu"),
                    None,
                )
                if gpu and gpu.get("holder") == worker and gpu.get("autoHeld"):
                    self.manager.resource("release", slot="gpu", name=worker)
                    alert["evidence"] = (
                        str(alert.get("evidence") or "") + "; auto-released stale auto-hold"
                    ).strip("; ")
            elif kind == "gpu_queue_starvation" and self.auto_grant:
                swarm = self._load()
                gpu = next(
                    (s for s in list_resources(ensure_resource_state(swarm)) if s["id"] == "gpu"),
                    None,
                )
                queue = gpu.get("queue") if gpu else None
                if gpu and not gpu.get("holder") and isinstance(queue, list) and queue:
                    head = queue[0] if isinstance(queue[0], dict) else {}
                    target = str(head.get("worker") or "")
                    if target:
                        self.manager.resource(
                            "grant",
                            slot="gpu",
                            name=target,
                            task=str(head.get("task") or ""),
                            wake=True,
                        )
                        alert["evidence"] = (
                            str(alert.get("evidence") or "") + f"; auto-granted to @{target}"
                        ).strip("; ")
        except Exception:  # noqa: BLE001 - sentinel must keep watching
            pass

    def _emit(self, alert: dict[str, Any], now: float, *, allow_tutor: bool) -> bool:
        kind = alert["kind"]
        worker = str(alert.get("worker") or "")
        severity = alert.get("severity") or "warn"
        tutor_text = TUTOR.get(kind)
        send_tutor = bool(
            tutor_text
            and worker
            and worker != "*"
            and allow_tutor
            and self.wake_workers
        )
        if send_tutor:
            last = self._tutor_cooldown.get(worker)
            if last is not None and now - last < self.tutor_cooldown_seconds:
                send_tutor = False

        tag = "alert" if severity == "error" else "warn"
        parts = [f"@coordinator [sentinel][{tag}] {kind}"]
        if worker and worker != "*":
            parts.append(f"@{worker}")
        parts.append(f": {alert.get('summary') or ''}")
        if alert.get("evidence"):
            parts.append(f" — evidence: {alert['evidence']}")
        if tutor_text:
            if send_tutor:
                parts.append(f" @{worker} [sentinel][tutor] {tutor_text}")
            elif not self.wake_workers:
                parts.append(f" (tutor, no wake): {tutor_text}")
        text = " ".join(parts)

        record = {
            "ts": now_iso(),
            "swarmId": self.swarm_id,
            "kind": kind,
            "severity": severity,
            "worker": worker,
            "summary": alert.get("summary") or "",
            "evidence": alert.get("evidence") or "",
            "tutorSent": send_tutor,
            "text": text,
        }
        try:
            path = alerts_path(self.store, str(self.swarm_id))
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError:
            pass

        if self.post_alerts:
            try:
                self.manager.post_message(
                    text=text, from_name="sentinel", channel=self.channel, hop=0
                )
            except Exception:  # noqa: BLE001 - channel may be gone; fall back to main
                try:
                    self.manager.post_message(
                        text=text, from_name="sentinel", channel="main", hop=0
                    )
                except Exception:  # noqa: BLE001
                    pass
        return send_tutor

    def step(self) -> list[dict[str, Any]]:
        """One scan: detect, act, emit (respecting cooldowns). Returns new alerts."""
        now = self.now_fn()
        alerts = self._detect(now)
        emitted: list[dict[str, Any]] = []
        tutored: set[str] = set()
        for alert in alerts:
            key = (str(alert.get("worker") or ""), str(alert.get("kind") or ""))
            if now - self._cooldown.get(key, -1e18) < self.cooldown_seconds:
                continue
            self._apply_action(alert)
            worker = str(alert.get("worker") or "")
            allow_tutor = worker not in tutored
            tutor_sent = self._emit(alert, now, allow_tutor=allow_tutor)
            if tutor_sent:
                tutored.add(worker)
                self._tutor_cooldown[worker] = now
            self._cooldown[key] = now
            emitted.append({**alert, "tutorSent": tutor_sent})
        return emitted

    def run_forever(self) -> None:
        self.log_fn(
            f"[sentinel] watching swarm={self.swarm_id} channel={self.channel} "
            f"interval={self.interval}s cooldown={int(self.cooldown_seconds)}s"
        )
        try:
            while True:
                try:
                    for alert in self.step():
                        self.log_fn(
                            f"[sentinel] {alert.get('severity')} {alert.get('kind')} "
                            f"@{alert.get('worker')}: {alert.get('summary')} "
                            f"(tutor={'yes' if alert.get('tutorSent') else 'no'})"
                        )
                except Exception as exc:  # noqa: BLE001 - never die on one bad scan
                    self.log_fn(f"[sentinel] scan error: {type(exc).__name__}: {exc}")
                time.sleep(self.interval)
        except KeyboardInterrupt:
            self.log_fn("[sentinel] stopped")


def format_alerts(alerts: list[dict[str, Any]]) -> str:
    if not alerts:
        return "sentinel: no alerts"
    lines = []
    for a in alerts:
        lines.append(
            f"[{a.get('severity')}] {a.get('kind')} @{a.get('worker')}: {a.get('summary')}"
        )
    return "\n".join(lines)
