"""Compute / resource board state (GPU, CPU, custom slots) with priority queues."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

SLOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
VALID_KINDS = frozenset({"gpu", "cpu", "other"})
VALID_PRIORITIES = frozenset({"high", "normal", "low"})
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
KIND_RANK = {"gpu": 0, "cpu": 1, "other": 2}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _default_slot(slot_id: str, kind: str, label: str = "") -> dict[str, Any]:
    return {
        "id": slot_id,
        "kind": kind,
        "label": label or slot_id.upper(),
        "holder": None,
        "task": "",
        "acquiredAt": None,
        "etaSec": None,
        "autoHeld": False,
        "queue": [],
    }


def create_resource_state() -> dict[str, Any]:
    return {
        "slots": {
            "gpu": _default_slot("gpu", "gpu", "GPU"),
            "cpu": _default_slot("cpu", "cpu", "CPU"),
        },
        "activity": [],
    }


def ensure_resource_state(swarm: dict[str, Any]) -> dict[str, Any]:
    res = swarm.get("resources")
    if not isinstance(res, dict) or not isinstance(res.get("slots"), dict):
        res = create_resource_state()
        swarm["resources"] = res
    return res


def _normalize_slot_id(slot: Any) -> str:
    sid = str(slot or "").strip().lower()
    if not SLOT_ID_RE.match(sid):
        raise ValueError(f'Invalid slot id "{slot}". Use lowercase a-z, 0-9, -, _ (1-24 chars).')
    return sid


def _infer_kind(slot_id: str) -> str:
    if slot_id.startswith("gpu"):
        return "gpu"
    if slot_id.startswith("cpu"):
        return "cpu"
    return "other"


def _normalize_priority(priority: Any) -> str:
    p = str(priority or "normal").strip().lower()
    return p if p in VALID_PRIORITIES else "normal"


def _normalize_eta(eta_sec: Any) -> int | None:
    if eta_sec is None or eta_sec == "":
        return None
    try:
        n = float(eta_sec)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return int(round(n))


def _ensure_slot(
    resources: dict[str, Any],
    slot: Any,
    *,
    kind: str | None = None,
    label: str = "",
) -> dict[str, Any]:
    sid = _normalize_slot_id(slot)
    slots = resources.setdefault("slots", {})
    if sid not in slots or not isinstance(slots[sid], dict):
        resolved_kind = kind if kind in VALID_KINDS else _infer_kind(sid)
        slots[sid] = _default_slot(sid, resolved_kind, str(label or "").strip())
    return slots[sid]


def _sort_queue(queue: list[dict[str, Any]]) -> None:
    queue.sort(
        key=lambda q: (
            PRIORITY_RANK.get(str(q.get("priority") or "normal"), 1),
            str(q.get("requestedAt") or ""),
        )
    )


def _snapshot_slot(s: Mapping[str, Any], now_ts: float | None = None) -> dict[str, Any]:
    ts = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    holder = s.get("holder") or None
    acq = s.get("acquiredAt") or None
    acq_ts = _parse_iso_ts(acq) if (holder and acq) else None
    held_sec = max(0, int(ts - acq_ts)) if acq_ts is not None else None
    sid = str(s.get("id") or "")
    raw_q = s.get("queue")
    return {
        "id": sid,
        "kind": str(s.get("kind") or _infer_kind(sid)),
        "label": str(s.get("label") or sid.upper()),
        "holder": holder,
        "task": str(s.get("task") or ""),
        "acquiredAt": acq,
        "etaSec": s.get("etaSec"),
        "heldSec": held_sec,
        "autoHeld": bool(s.get("autoHeld", False)),
        "queue": [dict(q) for q in raw_q] if isinstance(raw_q, list) else [],
    }


def define_slot(
    resources: dict[str, Any],
    *,
    slot: Any,
    kind: str = "gpu",
    label: str = "",
) -> dict[str, Any]:
    sid = _normalize_slot_id(slot)
    resolved_kind = str(kind or "gpu").strip().lower()
    if resolved_kind not in VALID_KINDS:
        raise ValueError(f'Invalid slot kind "{kind}". Expected gpu, cpu, or other.')
    slots = resources.setdefault("slots", {})
    existing = slots.get(sid)
    if isinstance(existing, dict):
        existing["kind"] = resolved_kind
        if label:
            existing["label"] = str(label).strip()
        return _snapshot_slot(existing)
    slots[sid] = _default_slot(sid, resolved_kind, str(label or "").strip())
    return _snapshot_slot(slots[sid])


def remove_slot(resources: dict[str, Any], *, slot: Any, force: bool = False) -> dict[str, Any]:
    sid = _normalize_slot_id(slot)
    slots = resources.get("slots") or {}
    existing = slots.get(sid)
    if not isinstance(existing, dict):
        raise ValueError(f'Unknown slot "{sid}"')
    if existing.get("holder") and not force:
        raise ValueError(
            f'Slot "{sid}" is currently held by "{existing["holder"]}". Release it first or pass force=True.'
        )
    del slots[sid]
    return {"removed": sid}


def request_slot(
    resources: dict[str, Any],
    *,
    slot: Any,
    worker: str,
    task: str = "",
    priority: str = "normal",
    eta_sec: Any = None,
) -> dict[str, Any]:
    if not worker or not isinstance(worker, str):
        raise ValueError("worker name is required")
    s = _ensure_slot(resources, slot)
    clean_task = str(task or "").strip()
    clean_priority = _normalize_priority(priority)
    clean_eta = _normalize_eta(eta_sec)

    if s.get("holder") == worker:
        if clean_task:
            s["task"] = clean_task
        if clean_eta is not None:
            s["etaSec"] = clean_eta
        return {"status": "already-holding", "slot": _snapshot_slot(s)}

    queue = s.setdefault("queue", [])
    existing = next((q for q in queue if q.get("worker") == worker), None)
    if existing is not None:
        if clean_task:
            existing["task"] = clean_task
        existing["priority"] = clean_priority
        if clean_eta is not None:
            existing["etaSec"] = clean_eta
    else:
        queue.append(
            {
                "worker": worker,
                "task": clean_task,
                "priority": clean_priority,
                "etaSec": clean_eta,
                "requestedAt": _now_iso(),
            }
        )
    _sort_queue(queue)
    position = next(i for i, q in enumerate(queue, start=1) if q.get("worker") == worker)
    return {"status": "queued", "position": position, "slot": _snapshot_slot(s)}


def grant_slot(
    resources: dict[str, Any],
    *,
    slot: Any,
    worker: str,
    task: str = "",
    eta_sec: Any = None,
    force: bool = False,
) -> dict[str, Any]:
    if not worker or not isinstance(worker, str):
        raise ValueError("worker name is required")
    s = _ensure_slot(resources, slot)
    current = s.get("holder")
    if current and current != worker and not force:
        raise ValueError(
            f'Slot "{s["id"]}" is currently held by "{current}". Release it first or pass force=True.'
        )

    queue = s.setdefault("queue", [])
    queued: dict[str, Any] | None = None
    for i, q in enumerate(queue):
        if q.get("worker") == worker:
            queued = queue.pop(i)
            break

    clean_task = str(task or "").strip()
    clean_eta = _normalize_eta(eta_sec)
    s["holder"] = worker
    s["task"] = clean_task or str((queued or {}).get("task") or "")
    s["etaSec"] = clean_eta if clean_eta is not None else (queued or {}).get("etaSec")
    s["acquiredAt"] = _now_iso()
    s["autoHeld"] = False
    return {"granted": True, "previousHolder": current or None, "slot": _snapshot_slot(s)}


def release_slot(
    resources: dict[str, Any],
    *,
    slot: Any,
    worker: str | None = None,
    force: bool = False,
    handoff: bool = False,
) -> dict[str, Any]:
    sid = _normalize_slot_id(slot)
    s = (resources.get("slots") or {}).get(sid)
    if not isinstance(s, dict):
        raise ValueError(f'Unknown slot "{sid}"')
    current = s.get("holder")
    queue = s.setdefault("queue", [])
    if not current:
        return {
            "released": False,
            "previousHolder": None,
            "nextQueued": queue[0]["worker"] if queue else None,
            "slot": _snapshot_slot(s),
        }
    if worker and current != worker and not force:
        raise ValueError(f'Slot "{sid}" is held by "{current}", not "{worker}".')

    s["holder"] = None
    s["task"] = ""
    s["acquiredAt"] = None
    s["etaSec"] = None
    s["autoHeld"] = False

    if handoff and queue:
        nxt = queue.pop(0)
        s["holder"] = nxt["worker"]
        s["task"] = str(nxt.get("task") or "")
        s["etaSec"] = nxt.get("etaSec")
        s["acquiredAt"] = _now_iso()
        s["autoHeld"] = False
        return {
            "released": True,
            "previousHolder": current,
            "nextGranted": nxt["worker"],
            "nextTask": s["task"],
            "slot": _snapshot_slot(s),
        }

    return {
        "released": True,
        "previousHolder": current,
        "nextQueued": queue[0]["worker"] if queue else None,
        "slot": _snapshot_slot(s),
    }


def cancel_request(
    resources: dict[str, Any],
    *,
    slot: Any = "*",
    worker: str,
) -> dict[str, Any]:
    if not worker or not isinstance(worker, str):
        raise ValueError("worker name is required")
    cancelled: list[str] = []
    slots = resources.get("slots") or {}
    if not slot or slot == "*":
        for sid, s in slots.items():
            q = s.get("queue")
            if not isinstance(q, list):
                continue
            kept = [item for item in q if item.get("worker") != worker]
            if len(kept) != len(q):
                s["queue"] = kept
                cancelled.append(sid)
        return {"cancelledSlots": cancelled}

    sid = _normalize_slot_id(slot)
    s = slots.get(sid)
    if not isinstance(s, dict):
        raise ValueError(f'Unknown slot "{sid}"')
    q = s.get("queue") if isinstance(s.get("queue"), list) else []
    kept = [item for item in q if item.get("worker") != worker]
    if len(kept) != len(q):
        s["queue"] = kept
        cancelled.append(sid)
    return {"cancelledSlots": cancelled, "slot": _snapshot_slot(s)}


def release_all_for_worker(resources: Mapping[str, Any] | None, worker: str) -> dict[str, list[str]]:
    released: list[str] = []
    cancelled: list[str] = []
    slots = (resources or {}).get("slots") if isinstance(resources, Mapping) else None
    if not isinstance(slots, dict) or not worker:
        return {"releasedSlots": released, "cancelledSlots": cancelled}

    for sid, s in slots.items():
        if not isinstance(s, dict):
            continue
        if s.get("holder") == worker:
            s["holder"] = None
            s["task"] = ""
            s["acquiredAt"] = None
            s["etaSec"] = None
            s["autoHeld"] = False
            released.append(sid)
        q = s.get("queue")
        if isinstance(q, list):
            kept = [item for item in q if item.get("worker") != worker]
            if len(kept) != len(q):
                s["queue"] = kept
                cancelled.append(sid)
    return {"releasedSlots": released, "cancelledSlots": cancelled}


def list_resources(resources: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    slots = (resources or {}).get("slots") if isinstance(resources, Mapping) else None
    if not isinstance(slots, dict):
        return []
    now_ts = datetime.now(timezone.utc).timestamp()
    views = [_snapshot_slot(s, now_ts) for s in slots.values() if isinstance(s, Mapping)]
    views.sort(key=lambda s: (KIND_RANK.get(s["kind"], 2), s["id"]))
    return views


def set_worker_activity(
    resources: dict[str, Any], worker: str, entries: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Replace one worker's in-flight command entries on the activity feed."""
    feed = resources.setdefault("activity", [])
    if not isinstance(feed, list):
        feed = []
        resources["activity"] = feed
    feed[:] = [a for a in feed if not (isinstance(a, dict) and a.get("worker") == worker)]
    for entry in entries:
        if isinstance(entry, dict) and entry.get("worker") == worker:
            feed.append(dict(entry))
    feed.sort(key=lambda a: (str(a.get("since") or ""), str(a.get("worker") or "")))
    return [dict(a) for a in feed]


def clear_worker_activity(resources: dict[str, Any], worker: str) -> list[dict[str, Any]]:
    return set_worker_activity(resources, worker, [])


def list_activity(resources: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(resources, Mapping):
        return []
    feed = resources.get("activity")
    if not isinstance(feed, list):
        return []
    return [dict(a) for a in feed if isinstance(a, dict)]


def auto_hold_slot(
    resources: dict[str, Any],
    *,
    slot: str,
    worker: str,
    task: str = "",
    since: str | None = None,
) -> bool:
    """Auto-claim a free slot for in-flight work; never steal an explicit hold.

    ``since`` is the current command's start time; an auto hold tracks the
    current command's age instead of the whole turn's first-command age.
    Returns True when the slot ends up auto-held by ``worker``.
    """
    if not worker:
        return False
    s = _ensure_slot(resources, slot)
    clean_task = str(task or "").strip()[:160]
    current = s.get("holder")
    if current and current != worker:
        return False
    if current == worker and not s.get("autoHeld"):
        if clean_task and not s.get("task"):
            s["task"] = clean_task
        return False  # explicit hold stays explicit
    if not current:
        s["holder"] = worker
        s["task"] = clean_task
        s["acquiredAt"] = since or _now_iso()
        s["etaSec"] = None
    else:
        if clean_task:
            s["task"] = clean_task
        if since:
            s["acquiredAt"] = since
    s["autoHeld"] = True
    return True


def release_auto_slot(resources: dict[str, Any], *, slot: str, worker: str) -> bool:
    """Release a slot only if it is auto-held by ``worker``."""
    s = (resources.get("slots") or {}).get(slot)
    if not isinstance(s, dict) or s.get("holder") != worker or not s.get("autoHeld"):
        return False
    s["holder"] = None
    s["task"] = ""
    s["acquiredAt"] = None
    s["etaSec"] = None
    s["autoHeld"] = False
    return True


def format_resource_board(resources: Mapping[str, Any] | None) -> str:
    slots = list_resources(resources)
    activity = list_activity(resources)
    if not slots:
        return "(no compute slots defined)"
    # GPU/Kaggle commands are shown on the GPU card; CPU counts CPU-kind commands.
    cpu_running = [a for a in activity if a.get("kind") != "gpu"]
    lines: list[str] = []
    for s in slots:
        if s["holder"]:
            held = f" ({s['heldSec']}s)" if s["heldSec"] is not None else ""
            task = f" — {s['task']}" if s["task"] else ""
            auto = " (auto)" if s.get("autoHeld") else ""
            holder_part = f"HELD by @{s['holder']}{held}{task}{auto}"
        elif s["id"] == "cpu" and cpu_running:
            names = ", ".join(f"@{a['worker']}" for a in cpu_running[:4])
            holder_part = f"BUSY ({len(cpu_running)} running: {names})"
        else:
            holder_part = "FREE"
        if s["queue"]:
            q_items = [
                f"@{q['worker']}({q['priority']})"
                if q.get("priority") and q.get("priority") != "normal"
                else f"@{q['worker']}"
                for q in s["queue"]
            ]
            q_part = " | queue: " + ", ".join(q_items)
        else:
            q_part = ""
        lines.append(f"- {s['id']} [{s['kind'].upper()}]: {holder_part}{q_part}")
    if activity:
        lines.append("running:")
        for a in activity:
            kind = str(a.get("kind") or "cpu").upper()
            cmd = " ".join(str(a.get("command") or "").split())[:140]
            suffix = f" — $ {cmd}" if cmd else ""
            lines.append(f"- @{a['worker']} [{kind}] {a.get('task') or '(command)'}{suffix}")
    return "\n".join(lines)
