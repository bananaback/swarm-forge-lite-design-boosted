"""Durable per-swarm log archive for later orchestrator forensics.

An archive bundles everything needed to reconstruct what happened in a swarm:

- ``swarm.json``      board posts, workers, resources/activity (full state)
- ``board.md``        human-readable board transcript
- ``diagnostics.json`` current diagnosis (issues + file paths)
- ``failures.jsonl``  append-only failure ledger (if any)
- ``workers/<name>.jsonl``        raw DSH event stream
- ``workers/<name>.runner.log``   runner stdout/stderr + tracebacks + lifecycle
- ``workers/<name>.prompts.jsonl`` every prompt sent to the worker
- ``dsh-sessions/<name>/...``     the DSH session log (zstd) when available
- ``manifest.json``   archive metadata + file list

Default destination is ``<swarm-home>/archive/<swarm-id>/`` (``$SWARM_BOARD_HOME``
or ``<PACK>/tmp/swarm``), which ``sf clean`` preserves with the rest of the
swarm state.  Pass ``--out DIR`` to copy the bundle somewhere durable (e.g. a
repo ``optimization/.../logs/`` directory) and commit it.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from swarm.board import format_post_line
from swarm.diagnostics import (
    diagnose_swarm,
    failure_log_path,
    prompt_log_path,
    runner_log_path,
)
from swarm.dshstats import find_session_log
from swarm.store import SwarmStore, now_iso


def default_archive_home(store: SwarmStore | None = None) -> Path:
    env = os.environ.get("SWARM_ARCHIVE_HOME")
    if env:
        return Path(env).expanduser()
    if store is not None:
        return Path(store.home_dir) / "archive"
    return Path(__file__).resolve().parents[2] / "local" / "swarm-archive"


def _board_markdown(swarm: dict[str, Any]) -> str:
    board = swarm.get("board") or {}
    posts = board.get("posts") or []
    channels = board.get("channels") or {}
    lines = [
        f"# {swarm.get('title') or swarm.get('id')} ({swarm.get('id')})",
        "",
        f"- cwd: `{swarm.get('cwd') or ''}`",
        f"- headSeq: {board.get('headSeq', 0)}",
        f"- channels: {', '.join(f'#{name}' for name in channels) or '-'}",
        f"- workers: {', '.join(swarm.get('workers', {}).keys()) or '-'}",
        "",
        "## Posts",
        "",
    ]
    for post in posts:
        lines.append(format_post_line(post))
        lines.append("")
    return "\n".join(lines) + "\n"


def _copy(src: Path, dest: Path, files: list[dict[str, Any]], base: Path) -> bool:
    if not src.is_file():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    try:
        size = dest.stat().st_size
    except OSError:
        size = 0
    files.append({"path": str(dest.relative_to(base)), "bytes": size})
    return True


def archive_swarm(
    store: SwarmStore,
    swarm_id: str | None = None,
    *,
    out_dir: str | Path | None = None,
    dsh_home: str | Path | None = None,
    include_session: bool = True,
) -> dict[str, Any]:
    """Copy all logs/state for one swarm into a durable bundle."""
    sid = swarm_id or store.read_state().get("activeSwarmId")
    if not sid or not isinstance(sid, str):
        raise ValueError("No active swarm id")
    swarm = store.load_swarm(sid, normalize=False)
    if swarm is None:
        raise ValueError(f'Unknown swarm "{sid}"')

    root = Path(out_dir).expanduser() if out_dir else default_archive_home(store)
    dest = root / sid
    dest.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, Any]] = []
    archived_at = now_iso()

    # Board state + human transcript + diagnostics.
    (dest / "swarm.json").write_text(
        json.dumps(swarm, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    files.append({"path": "swarm.json", "bytes": (dest / "swarm.json").stat().st_size})
    board_md = _board_markdown(swarm)
    (dest / "board.md").write_text(board_md, encoding="utf-8")
    files.append({"path": "board.md", "bytes": len(board_md.encode("utf-8"))})
    report = diagnose_swarm(store, sid, dsh_home=dsh_home)
    (dest / "diagnostics.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    files.append(
        {"path": "diagnostics.json", "bytes": (dest / "diagnostics.json").stat().st_size}
    )

    # Failure ledger + sentinel alerts.
    _copy(failure_log_path(store, sid), dest / "failures.jsonl", files, dest)
    _copy(store.logs_dir / sid / "alerts.jsonl", dest / "alerts.jsonl", files, dest)

    # Per-worker logs.
    dsh_home_path = Path(dsh_home).expanduser() if dsh_home else Path(
        os.environ.get("DSH_HOME") or (Path.home() / ".dsh")
    )
    worker_names: list[str] = []
    for name, worker in (swarm.get("workers") or {}).items():
        if not isinstance(worker, dict):
            continue
        worker_names.append(str(name))
        events = store.logs_dir / sid / f"{name}.jsonl"
        _copy(events, dest / "workers" / f"{name}.jsonl", files, dest)
        _copy(runner_log_path(store, sid, str(name)), dest / "workers" / f"{name}.runner.log", files, dest)
        _copy(prompt_log_path(store, sid, str(name)), dest / "workers" / f"{name}.prompts.jsonl", files, dest)
        if include_session:
            session_id = worker.get("sessionId")
            session_log = find_session_log(dsh_home_path, str(session_id)) if session_id else None
            if session_log is not None:
                _copy(session_log, dest / "dsh-sessions" / str(name) / session_log.name, files, dest)

    manifest = {
        "archiveVersion": 1,
        "archivedAt": archived_at,
        "swarmId": sid,
        "title": swarm.get("title") or "",
        "cwd": swarm.get("cwd") or "",
        "headSeq": int((swarm.get("board") or {}).get("headSeq", 0)),
        "workers": worker_names,
        "files": files,
        "diagnosisOk": report.get("ok"),
        "issueCount": len(report.get("issues") or []),
        "includeSession": bool(include_session),
    }
    (dest / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return {
        "swarmId": sid,
        "archivePath": str(dest),
        "archivedAt": archived_at,
        "fileCount": len(files) + 1,
        "bytes": sum(item["bytes"] for item in files),
        "diagnosisOk": report.get("ok"),
        "issueCount": len(report.get("issues") or []),
    }
