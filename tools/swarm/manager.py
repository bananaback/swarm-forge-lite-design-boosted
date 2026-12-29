"""Swarm manager coordinating board posts, @mention wakes, worktrees, and models."""

from __future__ import annotations

import json
import os
import re
import signal
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from swarm.board import (
    DEFAULT_CHANNEL,
    append_post,
    archive_channel,
    create_board_state,
    create_channel,
    list_channels,
    read_board,
    resolve_mention_targets,
    subscribe_channel,
    unsubscribe_channel,
)
from swarm.models import (
    default_dsh_home,
    discover_models,
    parse_model_spec,
    public_models_view,
    write_model_patch,
)
from swarm.prompts import build_worker_initial_prompt, build_worker_wake_prompt
from swarm.runner import (
    DEFAULT_IDLE_TIMEOUT_S,
    DEFAULT_TURN_TIMEOUT_S,
    spawn_detached_runner,
)
from swarm.store import SwarmStore, is_pid_alive, normalize_stale_workers, now_iso
from swarm.workspace import cleanup_workspace, prepare_workspace

WORKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
RESERVED_NAMES = frozenset({"all", "coordinator"})
DEFAULT_MAX_HOPS = 6


LauncherFn = Callable[[str, str, str, dict[str, Any]], int | None]


def _default_launcher(
    store: SwarmStore, swarm_id: str, worker_name: str, payload: dict[str, Any]
) -> int:
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    store.write_run_payload(run_id, payload)
    return spawn_detached_runner(store.home_dir, swarm_id, worker_name, run_id)


def _terminate_pid(pid: int | None) -> None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return
    if not is_pid_alive(pid):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + 1.5
    while is_pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if is_pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


class SwarmManager:
    """High-level coordinator over a :class:`SwarmStore`."""

    def __init__(
        self,
        store: SwarmStore,
        *,
        swarm_id: str | None = None,
        dsh_home: str | Path | None = None,
        max_hops: int = DEFAULT_MAX_HOPS,
        launcher: LauncherFn | None = None,
        turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
    ) -> None:
        self.store = store
        self.dsh_home = Path(dsh_home) if dsh_home is not None else default_dsh_home()
        self.max_hops = int(max_hops)
        self.turn_timeout_s = float(turn_timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)
        self._custom_launcher = launcher
        self.active_swarm_id: str | None = None
        self._init(swarm_id=swarm_id)

    def _init(self, *, swarm_id: str | None = None) -> None:
        with self.store.locked():
            if swarm_id:
                loaded = self.store.load_swarm(swarm_id, normalize=False)
                if loaded is not None:
                    if normalize_stale_workers(loaded):
                        self.store.save_swarm(loaded)
                    self.active_swarm_id = swarm_id
                    return
            state = self.store.read_state()
            active = state.get("activeSwarmId")
            if isinstance(active, str) and active:
                loaded = self.store.load_swarm(active, normalize=False)
                if loaded is not None:
                    if normalize_stale_workers(loaded):
                        self.store.save_swarm(loaded)
                    self.active_swarm_id = active
                    return
            self._create_swarm_locked(title="", cwd=str(Path.cwd()))

    def _create_swarm_locked(self, *, title: str = "", cwd: str | None = None) -> dict[str, Any]:
        sid = f"sw-{uuid.uuid4().hex[:8]}"
        swarm: dict[str, Any] = {
            "id": sid,
            "title": str(title or "").strip(),
            "cwd": str(cwd or Path.cwd()),
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
            "board": create_board_state(),
            "workers": {},
        }
        self.store.save_swarm(swarm)
        self.store.write_state({"activeSwarmId": sid})
        self.active_swarm_id = sid
        return swarm

    def _load_locked(self, swarm_id: str | None = None) -> dict[str, Any]:
        sid = swarm_id or self.active_swarm_id
        if not sid:
            return self._create_swarm_locked()
        swarm = self.store.load_swarm(sid, normalize=False)
        if swarm is None:
            return self._create_swarm_locked()
        if normalize_stale_workers(swarm):
            self.store.save_swarm(swarm)
        return swarm

    def _launch(self, swarm_id: str, worker_name: str, payload: dict[str, Any]) -> int | None:
        if self._custom_launcher is not None:
            return self._custom_launcher(swarm_id, worker_name, str(payload.get("prompt") or ""), payload)
        return _default_launcher(self.store, swarm_id, worker_name, payload)

    def _validate_worker_name(self, name: str) -> str:
        n = str(name or "").strip().lower()
        if not WORKER_NAME_RE.match(n) or n in RESERVED_NAMES or n.startswith("coordinator-"):
            raise ValueError(
                f'Invalid worker name "{name}". Use lowercase a-z, 0-9, -, _ (1-24 chars), '
                'starting with a-z/0-9; not "all", "coordinator", or "coordinator-*".'
            )
        return n

    def _resolve_selector(self, swarm: dict[str, Any], name: str) -> list[dict[str, Any]]:
        workers = swarm.get("workers", {})
        if not name or name == "all":
            return [w for w in workers.values() if w.get("state") != "killed"]
        if name in workers:
            return [workers[name]]
        prefix = f"{name}-"
        group = [
            w
            for w in workers.values()
            if str(w["name"]).startswith(prefix) and str(w["name"])[len(prefix) :].isdigit()
        ]
        if group:
            return group
        raise ValueError(f'Unknown worker or group "{name}"')

    def _worker_channels(self, swarm: dict[str, Any], worker_name: str) -> list[str]:
        chs = [DEFAULT_CHANNEL]
        for ch_name, meta in swarm.get("board", {}).get("channels", {}).items():
            if ch_name != DEFAULT_CHANNEL and worker_name in (meta.get("subscribers") or []):
                chs.append(ch_name)
        return chs

    def _build_fork_context(self, swarm: dict[str, Any], source_name: str) -> str | None:
        posts = swarm.get("board", {}).get("posts", [])
        authored = [p for p in posts if p.get("from") == source_name]
        relevant = authored[-5:] if authored else posts[-5:]
        if not relevant:
            return None
        lines = [f'Forked from "{source_name}". Recent board context:']
        for p in relevant:
            lines.append(f"#{p['seq']} [{p['channel']}] {p['from']}: {str(p['text'])[:1000]}")
        return "\n".join(lines)

    def _unread_for_worker(self, swarm: dict[str, Any], worker: dict[str, Any]) -> list[dict[str, Any]]:
        last_seen = int(worker.get("lastSeenSeq") or 0)
        visible = set(self._worker_channels(swarm, worker["name"]))
        return [
            p
            for p in swarm.get("board", {}).get("posts", [])
            if int(p.get("seq", 0)) > last_seen
            and p.get("channel") in visible
            and p.get("from") != worker["name"]
        ]

    def _build_launch_payload(
        self,
        *,
        prompt: str,
        incoming_hop: int,
        post_channel: str | None = None,
    ) -> dict[str, Any]:
        return {
            "prompt": prompt,
            "incomingHop": int(incoming_hop),
            "postChannel": post_channel or DEFAULT_CHANNEL,
            "dshBin": os.environ.get("DSH_BIN") or "dsh",
            "turnTimeoutS": self.turn_timeout_s,
            "idleTimeoutS": self.idle_timeout_s,
        }

    def _wake_worker_locked(
        self,
        swarm: dict[str, Any],
        worker: dict[str, Any],
        *,
        prompt: str,
        incoming_hop: int,
        post_channel: str | None = None,
    ) -> None:
        worker["lastSeenSeq"] = int(swarm["board"].get("headSeq", 0))
        worker["pendingWake"] = None
        worker["state"] = "working"
        worker["currentRunStartedAt"] = now_iso()
        worker["lastActivityAt"] = worker["currentRunStartedAt"]
        payload = self._build_launch_payload(
            prompt=prompt,
            incoming_hop=incoming_hop,
            post_channel=post_channel,
        )
        pid = self._launch(swarm["id"], worker["name"], payload)
        worker["runnerPid"] = pid

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def reset(self, *, title: str = "", cwd: str | None = None) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._create_swarm_locked(title=title, cwd=cwd)
            return {"swarmId": swarm["id"], "title": swarm["title"], "cwd": swarm["cwd"]}

    def set_title(self, title: str) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            swarm["title"] = str(title or "").strip()
            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "title": swarm["title"]}

    def list_models(self, *, all_models: bool = False) -> dict[str, Any]:
        catalog = public_models_view(discover_models(self.dsh_home))
        if not all_models and catalog.get("defaultModel"):
            # Still return all discovered models for clarity, tagged with defaultModel.
            return catalog
        return catalog

    def channel(
        self,
        op: str,
        *,
        channel: str | None = None,
        topic: str = "",
        name: str | None = None,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            board = swarm["board"]
            if op == "create":
                if not channel:
                    raise ValueError("channel name is required for create")
                ch = create_channel(board, name=channel, topic=topic, creator="coordinator")
                self.store.save_swarm(swarm)
                return {"op": op, "channel": ch}
            if op == "list":
                return {"op": op, "channels": list_channels(board)}
            if op == "subscribe":
                if not channel or not name:
                    raise ValueError("channel and worker name are required for subscribe")
                targets = [w for w in self._resolve_selector(swarm, name) if w.get("state") != "killed"]
                for w in targets:
                    subscribe_channel(board, channel, w["name"])
                self.store.save_swarm(swarm)
                return {"op": op, "channel": channel, "subscribed": [w["name"] for w in targets]}
            if op == "unsubscribe":
                if not channel or not name:
                    raise ValueError("channel and worker name are required for unsubscribe")
                targets = self._resolve_selector(swarm, name)
                for w in targets:
                    unsubscribe_channel(board, channel, w["name"])
                self.store.save_swarm(swarm)
                return {"op": op, "channel": channel, "unsubscribed": [w["name"] for w in targets]}
            if op == "archive":
                if not channel:
                    raise ValueError("channel name is required for archive")
                ch = archive_channel(board, channel)
                self.store.save_swarm(swarm)
                return {"op": op, "channel": ch}
            raise ValueError(
                f'Unknown channel op "{op}". Expected create, list, subscribe, unsubscribe, or archive.'
            )

    def add(
        self,
        *,
        name: str,
        brief: str,
        role: str = "",
        model: str | None = None,
        profile: str = "headless",
        workspace: str = "inherit",
        cwd: str | None = None,
        base_ref: str = "HEAD",
        permission_mode: str = "workspace-write",
        channels: list[str] | None = None,
        n: int = 1,
        tasks: list[str] | None = None,
        fork: str | None = None,
    ) -> dict[str, Any]:
        base_name = self._validate_worker_name(name)
        clean_brief = (brief or "").strip()
        if not clean_brief:
            raise ValueError("brief is required when adding a worker")

        catalog = discover_models(self.dsh_home)
        default_provider = (catalog.get("defaultModel") or {}).get("provider") or "opencode-go"
        normalized_model = model.strip() if model else (catalog.get("defaultModel") or {}).get("spec")

        specs: list[tuple[str, str]] = []
        if tasks:
            for i, slice_text in enumerate(tasks, start=1):
                specs.append(
                    (
                        self._validate_worker_name(f"{base_name}-{i}"),
                        f"{clean_brief}\n\nYOUR SLICE:\n{str(slice_text).strip()}",
                    )
                )
        elif n and int(n) > 1:
            for i in range(1, int(n) + 1):
                specs.append((self._validate_worker_name(f"{base_name}-{i}"), clean_brief))
        else:
            specs.append((base_name, clean_brief))

        target_channels = (
            list(dict.fromkeys(str(c).strip().lower() for c in channels if str(c).strip()))
            if channels
            else [DEFAULT_CHANNEL]
        )

        with self.store.locked():
            swarm = self._load_locked()
            base_cwd = cwd or swarm.get("cwd") or str(Path.cwd())
            if not swarm.get("cwd"):
                swarm["cwd"] = base_cwd

            for wname, _ in specs:
                if wname in swarm["workers"]:
                    raise ValueError(
                        f'Worker "{wname}" already exists (killed names cannot be reused).'
                    )

            for ch in target_channels:
                ch_meta = swarm["board"]["channels"].get(ch)
                if not ch_meta:
                    raise ValueError(f'Unknown channel "{ch}". Create it first with sf swarm channel create.')
                if ch_meta.get("archived"):
                    raise ValueError(f'Channel "{ch}" is archived.')

            post_channel = target_channels[0]
            fork_context = self._build_fork_context(swarm, fork) if fork else None
            added: list[dict[str, Any]] = []

            for wname, wbrief in specs:
                ws = prepare_workspace(
                    mode=workspace,
                    cwd=base_cwd,
                    swarm_id=swarm["id"],
                    worker_name=wname,
                    worktrees_dir=self.store.worktrees_dir,
                    base_ref=base_ref,
                )
                patch_path = None
                if model:
                    written = write_model_patch(
                        self.store.patches_dir,
                        swarm["id"],
                        wname,
                        model,
                        default_provider=default_provider,
                        dsh_home=self.dsh_home,
                    )
                    patch_path = written["patchPath"] if written else None

                worker: dict[str, Any] = {
                    "name": wname,
                    "role": str(role or ""),
                    "state": "waiting",
                    "model": normalized_model or "default",
                    "patchPath": patch_path,
                    "profile": profile,
                    "permissionMode": permission_mode,
                    "workspaceMode": ws["mode"],
                    "workspacePath": ws["cwd"],
                    "repoRoot": ws["repoRoot"],
                    "gitCommonDir": ws["gitCommonDir"],
                    "branch": ws["branch"],
                    "managedWorktree": ws["managedWorktree"],
                    "sessionId": None,
                    "initialized": False,
                    "initialBrief": wbrief,
                    "forkContext": fork_context,
                    "postChannel": post_channel,
                    "turnCount": 0,
                    "stepCount": 0,
                    "baseStepCount": 0,
                    "lastTool": None,
                    "lastError": None,
                    "lastSeenSeq": int(swarm["board"].get("headSeq", 0)),
                    "usage": None,
                    "ttftMs": None,
                    "tokPerSec": None,
                    "recentEvents": [],
                    "lastStderr": "",
                    "runnerPid": None,
                    "pendingWake": None,
                    "currentRunStartedAt": None,
                    "lastActivityAt": now_iso(),
                    "createdAt": now_iso(),
                }
                swarm["workers"][wname] = worker
                for ch in target_channels:
                    if ch != DEFAULT_CHANNEL:
                        subscribe_channel(swarm["board"], ch, wname)

                mention_prefix = f"@{wname} "
                post = append_post(
                    swarm["board"],
                    from_name="coordinator",
                    channel=post_channel,
                    text=f"{mention_prefix}{wbrief}",
                    worker_names=list(swarm["workers"].keys()),
                    hop=0,
                )
                prompt = build_worker_initial_prompt(
                    worker_name=wname,
                    role=worker["role"],
                    brief=wbrief,
                    workspace_path=ws["cwd"],
                    workspace_mode=ws["mode"],
                    branch=ws["branch"],
                    channels=self._worker_channels(swarm, wname),
                    fork_context=fork_context,
                )
                self._wake_worker_locked(
                    swarm,
                    worker,
                    prompt=prompt,
                    incoming_hop=0,
                    post_channel=post_channel,
                )
                added.append(
                    {
                        "name": wname,
                        "state": worker["state"],
                        "model": worker["model"],
                        "workspace": ws["mode"],
                        "workspacePath": ws["cwd"],
                        **({"branch": ws["branch"]} if ws["branch"] else {}),
                        "briefSeq": post["seq"],
                        "channels": self._worker_channels(swarm, wname),
                    }
                )

            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "added": added}

    def post_message(
        self,
        *,
        text: str,
        from_name: str = "coordinator",
        channel: str = DEFAULT_CHANNEL,
        hop: int = 0,
    ) -> dict[str, Any]:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("post text is required")
        with self.store.locked():
            swarm = self._load_locked()
            post = append_post(
                swarm["board"],
                from_name=from_name,
                channel=channel,
                text=clean,
                worker_names=list(swarm["workers"].keys()),
                hop=hop,
            )
            targets = [
                t
                for t in resolve_mention_targets(
                    post["mentions"], swarm["workers"], swarm["board"]["channels"]
                )
                if t != from_name
            ]
            result: dict[str, Any] = {
                "swarmId": swarm["id"],
                "post": post,
                "woken": [],
                "queued": [],
            }
            if targets and int(hop) >= self.max_hops:
                result["hopLimitReached"] = True
                append_post(
                    swarm["board"],
                    from_name="system",
                    channel=post["channel"],
                    text=(
                        f"[hop-limit] Stopped auto-wake after {self.max_hops} hops "
                        f"(targets: {', '.join(targets)}; ref #{post['seq']})."
                    ),
                    worker_names=list(swarm["workers"].keys()),
                    hop=int(hop),
                )
                self.store.save_swarm(swarm)
                return result

            next_hop = int(hop) + 1
            for target_name in targets:
                worker = swarm["workers"].get(target_name)
                if not worker or worker.get("state") == "killed":
                    continue
                if worker.get("state") == "working":
                    worker["pendingWake"] = {"hop": next_hop, "reason": f"#{post['seq']}"}
                    result["queued"].append(target_name)
                    continue
                if not worker.get("initialized"):
                    prompt = build_worker_initial_prompt(
                        worker_name=worker["name"],
                        role=worker.get("role") or "",
                        brief=worker.get("initialBrief") or clean,
                        workspace_path=worker.get("workspacePath") or swarm.get("cwd") or "",
                        workspace_mode=worker.get("workspaceMode") or "inherit",
                        branch=worker.get("branch"),
                        channels=self._worker_channels(swarm, worker["name"]),
                        fork_context=worker.get("forkContext"),
                    )
                else:
                    unread = self._unread_for_worker(swarm, worker)
                    if not unread:
                        unread = [post]
                    prompt = build_worker_wake_prompt(
                        worker_name=worker["name"],
                        unread_posts=unread,
                    )
                self._wake_worker_locked(
                    swarm,
                    worker,
                    prompt=prompt,
                    incoming_hop=next_hop,
                    post_channel=post["channel"],
                )
                result["woken"].append(target_name)

            self.store.save_swarm(swarm)
            return result

    def record_worker_progress(
        self,
        *,
        swarm_id: str,
        worker_name: str,
        telemetry: dict[str, Any],
    ) -> None:
        with self.store.locked():
            swarm = self.store.load_swarm(swarm_id, normalize=False)
            if not swarm:
                return
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker or worker.get("state") == "killed":
                return
            if telemetry.get("sessionId"):
                worker["sessionId"] = telemetry["sessionId"]
            if telemetry.get("step"):
                base_steps = int(worker.get("baseStepCount") or 0)
                worker["stepCount"] = max(
                    int(worker.get("stepCount") or 0),
                    base_steps + int(telemetry["step"]),
                )
            if telemetry.get("lastTool"):
                worker["lastTool"] = telemetry["lastTool"]
            if telemetry.get("usage"):
                worker["usage"] = telemetry["usage"]
            if telemetry.get("ttftMs") is not None:
                worker["ttftMs"] = telemetry["ttftMs"]
            if telemetry.get("tokPerSec") is not None:
                worker["tokPerSec"] = telemetry["tokPerSec"]
            if telemetry.get("events"):
                worker["recentEvents"] = list(telemetry["events"])[-50:]
            worker["lastActivityAt"] = now_iso()
            self.store.save_swarm(swarm)

    def finish_worker_turn(
        self,
        *,
        swarm_id: str,
        worker_name: str,
        result: dict[str, Any],
        incoming_hop: int = 0,
        post_channel: str | None = None,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self.store.load_swarm(swarm_id, normalize=False)
            if not swarm:
                return {"ok": False, "selfNextRunId": None}
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker:
                return {"ok": False, "selfNextRunId": None}

            tel = result.get("telemetry") or {}
            if tel.get("sessionId"):
                worker["sessionId"] = tel["sessionId"]
            if result.get("ok") or tel.get("sessionId"):
                worker["initialized"] = True
            worker["turnCount"] = int(worker.get("turnCount") or 0) + 1
            if tel.get("step"):
                base_steps = int(worker.get("baseStepCount") or 0)
                worker["stepCount"] = base_steps + int(tel["step"])
            worker["baseStepCount"] = int(worker.get("stepCount") or 0)
            if tel.get("lastTool"):
                worker["lastTool"] = tel["lastTool"]
            if tel.get("usage"):
                worker["usage"] = tel["usage"]
            if tel.get("ttftMs") is not None:
                worker["ttftMs"] = tel["ttftMs"]
            if tel.get("tokPerSec") is not None:
                worker["tokPerSec"] = tel["tokPerSec"]
            if tel.get("events"):
                worker["recentEvents"] = list(tel["events"])[-50:]
            if tel.get("stderr"):
                worker["lastStderr"] = tel["stderr"]
            worker["lastError"] = result.get("error")
            worker["lastActivityAt"] = now_iso()
            worker["runnerPid"] = None
            worker["currentRunStartedAt"] = None

            if worker.get("state") == "killed":
                self.store.save_swarm(swarm)
                return {"ok": False, "killed": True, "selfNextRunId": None}

            worker["state"] = "waiting" if result.get("ok") else "stopped"
            target_ch = post_channel or worker.get("postChannel") or DEFAULT_CHANNEL
            if target_ch not in swarm["board"]["channels"] or swarm["board"]["channels"][target_ch].get("archived"):
                target_ch = DEFAULT_CHANNEL

            final_text = (tel.get("finalText") or "").strip()
            if not final_text:
                if result.get("ok"):
                    final_text = (tel.get("lastText") or "").strip() or "(completed with no text output)"
                else:
                    err = result.get("error") or "turn failed"
                    final_text = f"@coordinator [error] {err}"

            post = append_post(
                swarm["board"],
                from_name=worker_name,
                channel=target_ch,
                text=final_text,
                worker_names=list(swarm["workers"].keys()),
                hop=incoming_hop,
            )
            worker["lastSeenSeq"] = int(swarm["board"].get("headSeq", 0))

            targets = [
                t
                for t in resolve_mention_targets(
                    post["mentions"], swarm["workers"], swarm["board"]["channels"]
                )
                if t != worker_name
            ]
            woken: list[str] = []
            hop_limit_hit = False
            if targets and int(incoming_hop) >= self.max_hops:
                hop_limit_hit = True
                append_post(
                    swarm["board"],
                    from_name="system",
                    channel=target_ch,
                    text=(
                        f"[hop-limit] Stopped auto-wake after {self.max_hops} hops "
                        f"(targets: {', '.join(targets)}; ref #{post['seq']})."
                    ),
                    worker_names=list(swarm["workers"].keys()),
                    hop=int(incoming_hop),
                )
            elif targets:
                next_hop = int(incoming_hop) + 1
                for tname in targets:
                    peer = swarm["workers"].get(tname)
                    if not peer or peer.get("state") == "killed":
                        continue
                    if peer.get("state") == "working":
                        peer["pendingWake"] = {"hop": next_hop, "reason": f"#{post['seq']}"}
                        continue
                    if not peer.get("initialized"):
                        prompt = build_worker_initial_prompt(
                            worker_name=peer["name"],
                            role=peer.get("role") or "",
                            brief=peer.get("initialBrief") or "",
                            workspace_path=peer.get("workspacePath") or swarm.get("cwd") or "",
                            workspace_mode=peer.get("workspaceMode") or "inherit",
                            branch=peer.get("branch"),
                            channels=self._worker_channels(swarm, peer["name"]),
                            fork_context=peer.get("forkContext"),
                        )
                    else:
                        unread = self._unread_for_worker(swarm, peer) or [post]
                        prompt = build_worker_wake_prompt(
                            worker_name=peer["name"],
                            unread_posts=unread,
                        )
                    self._wake_worker_locked(
                        swarm,
                        peer,
                        prompt=prompt,
                        incoming_hop=next_hop,
                        post_channel=post["channel"],
                    )
                    woken.append(tname)

            self_next_run_id: str | None = None
            pending = worker.get("pendingWake")
            if isinstance(pending, dict) and worker.get("state") != "killed":
                worker["pendingWake"] = None
                unread = self._unread_for_worker(swarm, worker)
                if unread:
                    next_prompt = build_worker_wake_prompt(
                        worker_name=worker_name,
                        unread_posts=unread,
                    )
                    worker["lastSeenSeq"] = int(swarm["board"].get("headSeq", 0))
                    worker["state"] = "working"
                    worker["currentRunStartedAt"] = now_iso()
                    worker["runnerPid"] = os.getpid()
                    if self._custom_launcher is None:
                        self_next_run_id = f"run-{uuid.uuid4().hex[:12]}"
                        self.store.write_run_payload(
                            self_next_run_id,
                            self._build_launch_payload(
                                prompt=next_prompt,
                                incoming_hop=int(pending.get("hop") or incoming_hop + 1),
                                post_channel=target_ch,
                            ),
                        )
                    else:
                        pid = self._launch(
                            swarm["id"],
                            worker_name,
                            self._build_launch_payload(
                                prompt=next_prompt,
                                incoming_hop=int(pending.get("hop") or incoming_hop + 1),
                                post_channel=target_ch,
                            ),
                        )
                        worker["runnerPid"] = pid

            self.store.save_swarm(swarm)
            return {
                "ok": bool(result.get("ok")),
                "post": post,
                "woken": woken,
                "hopLimitReached": hop_limit_hit,
                "selfNextRunId": self_next_run_id,
            }

    def read_board(
        self,
        *,
        since: int = 0,
        channel: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            return read_board(swarm["board"], since=since, channel=channel, limit=limit)

    def wait(
        self,
        *,
        since: int = 0,
        timeout_s: float = 110.0,
        until_idle: bool = False,
        channel: str = "*",
        poll_interval_s: float = 0.2,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self.store.locked():
                swarm = self._load_locked()
                head = int(swarm["board"].get("headSeq", 0))
                working = [
                    w["name"]
                    for w in swarm.get("workers", {}).values()
                    if w.get("state") == "working"
                ]
                has_new = head > int(since)
                if until_idle and not working:
                    return {
                        "reason": "idle",
                        "headSeq": head,
                        "working": working,
                        "posts": read_board(
                            swarm["board"], since=since, channel=channel
                        )["posts"],
                    }
                if not until_idle and has_new:
                    return {
                        "reason": "new_posts",
                        "headSeq": head,
                        "working": working,
                        "posts": read_board(
                            swarm["board"], since=since, channel=channel
                        )["posts"],
                    }
            if time.monotonic() >= deadline:
                with self.store.locked():
                    swarm = self._load_locked()
                    head = int(swarm["board"].get("headSeq", 0))
                    working = [
                        w["name"]
                        for w in swarm.get("workers", {}).values()
                        if w.get("state") == "working"
                    ]
                    return {
                        "reason": "timeout",
                        "headSeq": head,
                        "working": working,
                        "posts": read_board(
                            swarm["board"], since=since, channel=channel
                        )["posts"],
                    }
            time.sleep(max(0.02, float(poll_interval_s)))

    def status(self) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            members: list[dict[str, Any]] = []
            for w in swarm.get("workers", {}).values():
                members.append(
                    {
                        "name": w["name"],
                        "role": w.get("role") or "",
                        "state": w.get("state") or "unknown",
                        "model": w.get("model") or "default",
                        "profile": w.get("profile") or "headless",
                        "workspace": w.get("workspaceMode") or "inherit",
                        "workspacePath": w.get("workspacePath") or "",
                        **({"branch": w["branch"]} if w.get("branch") else {}),
                        "channels": self._worker_channels(swarm, w["name"]),
                        "sessionId": w.get("sessionId"),
                        "turnCount": int(w.get("turnCount") or 0),
                        "stepCount": int(w.get("stepCount") or 0),
                        "lastTool": w.get("lastTool"),
                        "ttftMs": w.get("ttftMs"),
                        "tokPerSec": w.get("tokPerSec"),
                        "usage": w.get("usage"),
                        "lastSeenSeq": int(w.get("lastSeenSeq") or 0),
                        "lastError": w.get("lastError"),
                        "currentRunStartedAt": w.get("currentRunStartedAt"),
                        "lastActivityAt": w.get("lastActivityAt"),
                    }
                )
            return {
                "swarmId": swarm["id"],
                "title": swarm.get("title") or "",
                "cwd": swarm.get("cwd") or "",
                "headSeq": int(swarm["board"].get("headSeq", 0)),
                "homeDir": str(self.store.home_dir),
                "watchCommand": "python3 tools/sf.py swarm watch",
                "channels": list_channels(swarm["board"]),
                "members": members,
            }

    def logs(self, worker_name: str, *, tail: int = 50) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker:
                raise ValueError(f'Unknown worker "{worker_name}"')
            log_file = self.store.logs_dir / swarm["id"] / f"{worker_name}.jsonl"
            file_events: list[dict[str, Any]] = []
            if log_file.is_file():
                try:
                    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    for line in lines[-max(1, int(tail)) :]:
                        if not line.strip():
                            continue
                        try:
                            file_events.append(json.loads(line))
                        except json.JSONDecodeError:
                            file_events.append({"type": "raw", "text": line})
                except OSError:
                    pass
            return {
                "name": worker["name"],
                "state": worker.get("state"),
                "model": worker.get("model"),
                "sessionId": worker.get("sessionId"),
                "lastTool": worker.get("lastTool"),
                "lastError": worker.get("lastError"),
                "logPath": str(log_file),
                "events": file_events if file_events else list(worker.get("recentEvents") or [])[-tail:],
                "stderr": worker.get("lastStderr") or "",
            }

    def switch_model(
        self,
        *,
        name: str,
        model: str,
        resume: bool = False,
    ) -> dict[str, Any]:
        clean_model = (model or "").strip()
        parsed = parse_model_spec(clean_model)
        if not parsed:
            raise ValueError("model spec is required (provider/model[:effort])")

        with self.store.locked():
            swarm = self._load_locked()
            targets = [w for w in self._resolve_selector(swarm, name) if w.get("state") != "killed"]
            catalog = discover_models(self.dsh_home)
            default_provider = (catalog.get("defaultModel") or {}).get("provider") or "opencode-go"

            switched: list[dict[str, Any]] = []
            resumed: list[str] = []
            for worker in targets:
                written = write_model_patch(
                    self.store.patches_dir,
                    swarm["id"],
                    worker["name"],
                    clean_model,
                    default_provider=default_provider,
                    dsh_home=self.dsh_home,
                )
                worker["model"] = clean_model
                worker["patchPath"] = written["patchPath"] if written else None
                switched.append({"name": worker["name"], "model": clean_model})

                if resume and worker.get("state") != "working":
                    if not worker.get("initialized"):
                        prompt = build_worker_initial_prompt(
                            worker_name=worker["name"],
                            role=worker.get("role") or "",
                            brief=worker.get("initialBrief") or "",
                            workspace_path=worker.get("workspacePath") or swarm.get("cwd") or "",
                            workspace_mode=worker.get("workspaceMode") or "inherit",
                            branch=worker.get("branch"),
                            channels=self._worker_channels(swarm, worker["name"]),
                            fork_context=worker.get("forkContext"),
                        )
                    else:
                        unread = self._unread_for_worker(swarm, worker)
                        if unread:
                            prompt = build_worker_wake_prompt(
                                worker_name=worker["name"],
                                unread_posts=unread,
                            )
                        else:
                            prompt = (
                                f"Model switched to {clean_model}. Resume any unfinished work "
                                "and post @coordinator [done] <summary> or @coordinator [blocked] <reason>."
                            )
                    self._wake_worker_locked(
                        swarm,
                        worker,
                        prompt=prompt,
                        incoming_hop=0,
                        post_channel=worker.get("postChannel") or DEFAULT_CHANNEL,
                    )
                    resumed.append(worker["name"])

            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "switched": switched, "resumed": resumed}

    def kill(self, name: str) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            targets = self._resolve_selector(swarm, name)
            killed: list[dict[str, Any]] = []
            for worker in targets:
                if worker.get("state") == "killed":
                    continue
                _terminate_pid(worker.get("runnerPid"))
                worker["runnerPid"] = None
                worker["currentRunStartedAt"] = None
                worker["pendingWake"] = None
                worker["state"] = "killed"
                cleanup = cleanup_workspace(worker)
                killed.append(
                    {
                        "name": worker["name"],
                        "worktreeRemoved": bool(cleanup.get("removed")),
                        **({"branch": worker["branch"]} if worker.get("branch") else {}),
                    }
                )
            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "killed": killed}
