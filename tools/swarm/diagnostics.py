"""Failure ledger and orchestrator diagnostics for a swarm.

The swarm keeps every worker's raw event stream, but diagnosing a later problem
also needs the runner's stdout/stderr (tracebacks), the prompts sent, the board's
error/blocked posts, and a short list of what to look at.  This module produces
that single "what is going wrong" report and the append-only ``failures.jsonl``
ledger that later sessions can read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from swarm.dshstats import find_session_log
from swarm.store import SwarmStore, now_iso

_TAIL_BYTES = 512 * 1024
_EVENT_TAIL_BYTES = 2 * 1024 * 1024
_MARKERS = ("[error]", "[blocked]", "[hop-limit]", "[VERDICT: reject]")
_TRACEBACK_MARKERS = (
    "Traceback (most recent call last)",
    "PermissionError",
    "EACCES",
    "FileNotFoundError",
    "ModuleNotFoundError",
    "[runner] FATAL",
)


def _default_dsh_home() -> Path:
    import os

    env = os.environ.get("DSH_HOME")
    return Path(env).expanduser() if env else Path.home() / ".dsh"


def failure_log_path(store: SwarmStore, swarm_id: str) -> Path:
    return store.logs_dir / swarm_id / "failures.jsonl"


def runner_log_path(store: SwarmStore, swarm_id: str, worker_name: str) -> Path:
    return store.logs_dir / swarm_id / f"{worker_name}.runner.log"


def prompt_log_path(store: SwarmStore, swarm_id: str, worker_name: str) -> Path:
    return store.logs_dir / swarm_id / f"{worker_name}.prompts.jsonl"


def record_failure(
    store: SwarmStore,
    swarm_id: str,
    *,
    worker: str,
    kind: str,
    error: str,
    turn: int | None = None,
    incoming_hop: int | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Append one structured failure record (best-effort, never raises)."""
    path = failure_log_path(store, swarm_id)
    record: dict[str, Any] = {
        "ts": now_iso(),
        "swarmId": swarm_id,
        "worker": worker,
        "kind": kind,
        "error": str(error)[:2000],
        "turn": turn,
        "incomingHop": incoming_hop,
        "eventsLog": str(store.worker_log_path(swarm_id, worker)),
        "runnerLog": str(runner_log_path(store, swarm_id, worker)),
        "promptsLog": str(prompt_log_path(store, swarm_id, worker)),
    }
    if extra:
        for key, value in extra.items():
            record[key] = value
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
    except OSError:
        pass
    return path


def _tail_text(path: Path, max_bytes: int = _TAIL_BYTES) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read(max_bytes)
                text = raw.decode("utf-8", errors="replace")
                nl = text.find("\n")
                return text[nl + 1 :] if nl >= 0 else text
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _read_events_tail(path: Path) -> list[dict[str, Any]]:
    text = _tail_text(path, _EVENT_TAIL_BYTES)
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def alerts_log_path(store: SwarmStore, swarm_id: str) -> Path:
    return store.logs_dir / swarm_id / "alerts.jsonl"


def _read_alerts(store: SwarmStore, swarm_id: str) -> list[dict[str, Any]]:
    text = _tail_text(alerts_log_path(store, swarm_id), _TAIL_BYTES)
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _read_failures(store: SwarmStore, swarm_id: str) -> list[dict[str, Any]]:
    path = failure_log_path(store, swarm_id)
    text = _tail_text(path, _TAIL_BYTES)
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _worker_files(
    store: SwarmStore, swarm_id: str, worker: dict[str, Any], dsh_home: Path
) -> dict[str, Any]:
    name = str(worker.get("name") or "")
    session_id = worker.get("sessionId")
    dsh_session = find_session_log(dsh_home, str(session_id)) if session_id else None
    return {
        "events": str(store.logs_dir / swarm_id / f"{name}.jsonl"),
        "runner": str(runner_log_path(store, swarm_id, name)),
        "prompts": str(prompt_log_path(store, swarm_id, name)),
        "dshSession": str(dsh_session) if dsh_session else None,
    }


def diagnose_swarm(
    store: SwarmStore,
    swarm_id: str | None = None,
    worker: str | None = None,
    *,
    dsh_home: str | Path | None = None,
) -> dict[str, Any]:
    """Return a compact, file-linked diagnosis for a swarm (active or archived)."""
    sid = swarm_id or store.read_state().get("activeSwarmId")
    if not sid or not isinstance(sid, str):
        raise ValueError("No active swarm id")
    swarm = store.load_swarm(sid, normalize=False)
    if swarm is None:
        raise ValueError(f'Unknown swarm "{sid}"')
    dsh_home_path = Path(dsh_home).expanduser() if dsh_home else _default_dsh_home()
    active = store.read_state().get("activeSwarmId") == sid

    issues: list[dict[str, Any]] = []
    workers_report: dict[str, Any] = {}
    target_workers = [
        w
        for w in swarm.get("workers", {}).values()
        if isinstance(w, dict) and (worker is None or w.get("name") == worker)
    ]
    if worker is not None and not target_workers:
        raise ValueError(f'Unknown worker "{worker}" in swarm "{sid}"')

    for w in target_workers:
        name = str(w.get("name") or "")
        files = _worker_files(store, sid, w, dsh_home_path)
        events_path = Path(files["events"])
        runner_path = Path(files["runner"])
        events = _read_events_tail(events_path)

        error_events: list[str] = []
        last_event: dict[str, Any] | None = None
        last_turn_start = -1
        for index, event in enumerate(events):
            last_event = event
            if event.get("type") == "status" and event.get("phase") == "turn_start":
                last_turn_start = index
        # Only errors since the latest turn start describe the current situation;
        # older ones remain in the raw log for history.
        for event in events[max(0, last_turn_start):]:
            if event.get("type") == "error":
                msg = event.get("error") or event.get("message") or json.dumps(event)[:300]
                error_events.append(str(msg)[:500])

        runner_tail = _tail_text(runner_path)
        runner_lines = runner_tail.splitlines()
        last_runner_index = -1
        for index, line in enumerate(runner_lines):
            if "[runner]" in line:
                last_runner_index = index
        runner_hits: list[str] = []
        runner_segment = runner_tail
        if last_runner_index >= 0:
            last_runner_line = runner_lines[last_runner_index]
            if " start " in last_runner_line:
                # The latest launch has not logged an end: a traceback after it is current.
                runner_segment = "\n".join(runner_lines[last_runner_index:])
                runner_hits = [m for m in _TRACEBACK_MARKERS if m in runner_segment]
        else:
            # Legacy runner log without lifecycle lines: report any traceback.
            runner_hits = [m for m in _TRACEBACK_MARKERS if m in runner_segment]

        state = w.get("state") or "unknown"
        last_error = w.get("lastError")
        if last_error:
            issues.append(
                {
                    "severity": "error",
                    "kind": "worker_last_error",
                    "worker": name,
                    "summary": str(last_error)[:400],
                    "paths": [files["events"], files["runner"], files["prompts"]],
                }
            )
        if error_events:
            summary = error_events[-1]
            if "[error]" in summary or "timeout" in summary.lower() or "EACCES" in summary:
                kind = "timeout" if "timeout" in summary.lower() else "event_error"
            else:
                kind = "event_error"
            issues.append(
                {
                    "severity": "error",
                    "kind": kind,
                    "worker": name,
                    "summary": summary,
                    "count": len(error_events),
                    "paths": [files["events"], files["runner"]],
                }
            )
        if runner_hits:
            lines = [
                line.strip()
                for line in runner_segment.splitlines()
                if any(m in line for m in _TRACEBACK_MARKERS)
            ]
            issues.append(
                {
                    "severity": "error",
                    "kind": "runner_crash",
                    "worker": name,
                    "summary": lines[-1][:400] if lines else ", ".join(runner_hits),
                    "paths": [files["runner"], files["prompts"]],
                }
            )
        if state == "stopped" and not last_error and not error_events and not runner_hits:
            issues.append(
                {
                    "severity": "warn",
                    "kind": "worker_stopped",
                    "worker": name,
                    "summary": "worker is stopped with no recorded error",
                    "paths": [files["events"], files["runner"]],
                }
            )
        if state == "working" and not events_path.is_file():
            issues.append(
                {
                    "severity": "warn",
                    "kind": "missing_event_log",
                    "worker": name,
                    "summary": "worker is working but has no event log yet",
                    "paths": [files["events"]],
                }
            )

        workers_report[name] = {
            "state": state,
            "lastError": last_error,
            "errorEvents": len(error_events),
            "lastEvent": last_event,
            "files": files,
            "eventLogBytes": events_path.stat().st_size if events_path.is_file() else 0,
            "runnerLogTail": runner_tail[-4000:],
        }

    # Board-level failures: [error], [blocked], [hop-limit], reject verdicts.
    for post in swarm.get("board", {}).get("posts", []):
        text = str(post.get("text") or "")
        if not any(marker in text for marker in _MARKERS):
            continue
        if worker is not None and post.get("from") != worker:
            continue
        issues.append(
            {
                "severity": "warn",
                "kind": "board_post",
                "worker": str(post.get("from") or ""),
                "summary": f"#{post.get('seq')} {text[:300]}",
                "ts": post.get("timestamp"),
                "paths": [str(store.swarm_path(sid))],
            }
        )

    # Failure ledger entries not already represented.
    failures = _read_failures(store, sid)
    for rec in failures[-20:]:
        if worker is not None and rec.get("worker") != worker:
            continue
        issues.append(
            {
                "severity": "warn",
                "kind": f"failure_ledger:{rec.get('kind')}",
                "worker": str(rec.get("worker") or ""),
                "summary": str(rec.get("error") or "")[:400],
                "ts": rec.get("ts"),
                "paths": [str(failure_log_path(store, sid))],
            }
        )

    # Sentinel findings (historical/contextual, not current alarms by themselves).
    for rec in _read_alerts(store, sid)[-5:]:
        if worker is not None and rec.get("worker") not in {worker, "*", ""}:
            continue
        issues.append(
            {
                "severity": "warn",
                "kind": "sentinel_alert",
                "worker": str(rec.get("worker") or ""),
                "summary": f"{rec.get('kind')}: {str(rec.get('summary') or '')[:300]}",
                "ts": rec.get("ts"),
                "paths": [str(alerts_log_path(store, sid))],
            }
        )

    fatal = any(item.get("severity") == "error" for item in issues)
    return {
        "swarmId": sid,
        "title": swarm.get("title") or "",
        "active": active,
        "ok": not fatal,
        "generatedAt": now_iso(),
        "issues": issues,
        "workers": workers_report,
        "paths": {
            "swarmState": str(store.swarm_path(sid)),
            "logsDir": str(store.logs_dir / sid),
            "failureLog": str(failure_log_path(store, sid)),
            "alertsLog": str(alerts_log_path(store, sid)),
            "archiveDir": str(store.home_dir / "archive" / sid),
        },
    }


def format_diagnosis_text(report: dict[str, Any]) -> str:
    lines = [
        f"diagnose: swarm={report['swarmId']} title={report.get('title')!r} ok={report['ok']} "
        f"active={report.get('active')}",
        f"  state: {report['paths']['swarmState']}",
        f"  logs:  {report['paths']['logsDir']}",
        f"  failures: {report['paths']['failureLog']}",
        f"  alerts:   {report['paths'].get('alertsLog')}",
        f"  archive:  {report['paths']['archiveDir']}",
    ]
    issues = report.get("issues") or []
    if not issues:
        lines.append("issues: none")
    else:
        lines.append(f"issues ({len(issues)}):")
        for item in issues:
            worker = f"@{item['worker']}" if item.get("worker") else "*"
            lines.append(f"  - [{item.get('severity')}] {item.get('kind')} {worker}: {item.get('summary')}")
            for path in item.get("paths") or []:
                lines.append(f"      file: {path}")
    workers = report.get("workers") or {}
    if workers:
        lines.append("workers:")
        for name, info in workers.items():
            lines.append(f"  - {name} [{info.get('state')}] events={info.get('eventLogBytes')}b "
                         f"errors={info.get('errorEvents')} lastError={info.get('lastError')}")
            for key in ("events", "runner", "prompts", "dshSession"):
                if info["files"].get(key):
                    lines.append(f"      {key}: {info['files'][key]}")
    return "\n".join(lines)
