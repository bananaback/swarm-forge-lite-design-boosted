"""Dead-simple real-time SSE Task Board + Live Worker Stream Web UI (pure stdlib)."""

from __future__ import annotations

import difflib
import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import select
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlsplit, urlunsplit

from swarm.board import DEFAULT_CHANNEL
from swarm.diagnostics import diagnose_swarm
from swarm.manager import SwarmManager
from swarm.models import KNOWN_PROVIDER_APIS, provider_overlay_revision
from swarm.resources import create_resource_state, list_activity, list_resources
from swarm.store import SwarmStore, is_safe_id, normalize_stale_workers

STATE_RANK = {"working": 0, "waiting": 1, "stopped": 2, "error": 2, "killed": 3}

PROMPT_PASSWORD_ITERATIONS = 200_000
PROMPT_PASSWORD_FILE = Path.home() / ".config" / "swarmforge" / "prompt_password"


def hash_prompt_password(password: str, iterations: int = PROMPT_PASSWORD_ITERATIONS) -> str:
    """Return a self-describing PBKDF2-SHA256 hash spec for the operator password."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, int(iterations))
    return f"pbkdf2_sha256${int(iterations)}${salt.hex()}${digest.hex()}"


def load_prompt_password_spec() -> str:
    """Operator password hash spec: env override or local untracked config file."""
    spec = (os.environ.get("SWARM_PROMPT_PASSWORD_HASH") or "").strip()
    if spec:
        return spec
    try:
        if PROMPT_PASSWORD_FILE.is_file():
            return PROMPT_PASSWORD_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def verify_prompt_password(password: str, spec: str) -> bool:
    parts = (spec or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations <= 0 or not password:
        return False
    got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(got, expected)


def _as_list(val: Any) -> list[Any]:
    if not val:
        return []
    return list(val) if isinstance(val, list) else list(val.values())


def _metric_tokens(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _metric_field(usage: dict[str, Any], camel: str, snake: str) -> Any:
    return usage[camel] if camel in usage else usage.get(snake)


def _native_events_db_path() -> Path | None:
    home = os.environ.get("DSH_HOME")
    base = Path(home).expanduser() if home else (Path.home() / ".dsh")
    path = base / "native-runner" / "sessions.sqlite"
    return path if path.is_file() else None


def _metrics_usage_summary(worker: dict[str, Any], lifetime: dict[str, int] | None = None) -> dict[str, Any]:
    """Compact current/latest turn + context usage summary for the Metrics overlay."""
    stats = worker.get("dshStats") if isinstance(worker.get("dshStats"), dict) else {}
    turn_usage = stats.get("turnUsage") if isinstance(stats.get("turnUsage"), dict) else None
    usage = worker.get("usage") if isinstance(worker.get("usage"), dict) else (
        turn_usage if turn_usage is not None else {}
    )
    input_tok = _metric_tokens(usage.get("inputTokens"))
    cache_read = _metric_tokens(usage.get("cacheReadTokens"))
    cache_write = _metric_tokens(usage.get("cacheWriteTokens"))
    output_tok = _metric_tokens(usage.get("outputTokens"))
    total_tok = _metric_tokens(usage.get("totalTokens"))
    turn_input = input_tok + cache_read + cache_write
    if lifetime and lifetime.get("total", 0) > 0:
        total_tok = lifetime["total"]
        output_tok = lifetime.get("output", 0)
        cache_read = lifetime.get("cacheRead", 0)
    elif total_tok < turn_input + output_tok:
        total_tok = turn_input + output_tok
    live_context = worker.get("contextTokens")
    if isinstance(live_context, (int, float)) and not isinstance(live_context, bool) and live_context > 0:
        context_tok = int(live_context)
    else:
        context_tok = turn_input
        steps = stats.get("stepMetrics") if isinstance(stats.get("stepMetrics"), list) else []
        for step in reversed(steps):
            step_usage = step.get("usage") if isinstance(step, dict) and isinstance(step.get("usage"), dict) else None
            if step_usage is not None:
                context_tok = (
                    _metric_tokens(step_usage.get("inputTokens"))
                    + _metric_tokens(step_usage.get("cacheReadTokens"))
                    + _metric_tokens(step_usage.get("cacheWriteTokens"))
                )
                break
    turn_raw = stats.get("turn")
    if isinstance(turn_raw, bool) or not isinstance(turn_raw, (int, float)):
        turn_raw = worker.get("turnCount")
    turn_val = int(turn_raw) if isinstance(turn_raw, (int, float)) and not isinstance(turn_raw, bool) else 0
    return {
        "turn": turn_val,
        "totalTokens": total_tok,
        "outputTokens": output_tok,
        "cacheReadTokens": cache_read,
        "turnInputTokens": turn_input,
        "contextTokens": context_tok,
    }


def _parse_iso_ms(ts: Any) -> int | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        normalized = ts.replace("Z", "+00:00")
        return int(datetime.fromisoformat(normalized).timestamp() * 1000)
    except ValueError:
        return None


def _meta_signature(meta_obj: dict[str, Any]) -> str:
    """Stable meta change-detection signature.

    Excludes volatile fields (headSeq, heldSec, remainingSec) so post-only
    writes while a slot is held or a timer is armed do not re-send ~25 KB
    meta frames; the UI ticks held/remaining durations locally.  The wire
    payload shape itself is unchanged.
    """
    volatile = {"heldSec", "remainingSec"}

    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k not in volatile and k != "headSeq"}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    return json.dumps(strip(meta_obj), sort_keys=True)


def _timers_view(raw: Any) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    for timer in raw or []:
        if not isinstance(timer, dict):
            continue
        due_raw = timer.get("dueAt")
        remaining = 0
        if isinstance(due_raw, str):
            try:
                due = datetime.fromisoformat(due_raw.replace("Z", "+00:00"))
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                remaining = max(0, int((due - now).total_seconds()))
            except ValueError:
                remaining = 0
        out.append({**timer, "remainingSec": remaining})
    out.sort(key=lambda t: str(t.get("dueAt") or ""))
    return out


class _WatchState:
    def __init__(
        self,
        store: SwarmStore,
        default_worker: str | None = None,
        *,
        operator_name: str | None = None,
        operator_role: str | None = None,
    ) -> None:
        self.store = store
        self.default_worker = default_worker
        self.operator_name = (operator_name or os.environ.get("SWARM_OPERATOR_NAME") or "operator").strip() or "operator"
        self.operator_role = (operator_role or os.environ.get("SWARM_OPERATOR_ROLE") or "Operator").strip() or "Operator"
        self._roots_cache_lock = threading.Lock()
        self._roots_cache: tuple[tuple[Any, ...], list[dict[str, str]]] | None = None
        self._usage_cache_lock = threading.Lock()
        self._usage_cache: dict[str, tuple[int, dict[str, int]]] = {}

    def operator(self) -> dict[str, str]:
        return {"name": self.operator_name, "role": self.operator_role, "color": "#34d399"}

    def get_active_swarm_id(self) -> str | None:
        active = self.store.read_state().get("activeSwarmId")
        return active if isinstance(active, str) and active else None

    def list_swarms(self) -> dict[str, Any]:
        active_id = self.get_active_swarm_id()
        items: list[dict[str, Any]] = []
        for sid in self.store.list_swarms():
            s = self.store.load_swarm(sid, normalize=True)
            if not s:
                continue
            workers = _as_list(s.get("workers"))
            items.append(
                {
                    "id": s.get("id", sid),
                    "title": s.get("title") or s.get("id", sid),
                    "updatedAt": s.get("updatedAt") or s.get("createdAt") or "",
                    "headSeq": int((s.get("board") or {}).get("headSeq", 0)),
                    "workingCount": sum(1 for w in workers if w.get("state") == "working"),
                    "totalWorkers": len(workers),
                }
            )
        items.sort(key=lambda x: x["updatedAt"], reverse=True)
        return {"activeSwarmId": active_id, "swarms": items}

    def map_workers(self, swarm_id: str, raw_workers: Any) -> list[dict[str, Any]]:
        mapped: list[dict[str, Any]] = []
        for w in _as_list(raw_workers):
            if not isinstance(w, dict):
                continue
            name = str(w.get("name") or "")
            working = w.get("state") == "working"
            ttft_ms = w.get("ttftMs") if working else None
            tok_per_sec = w.get("tokPerSec") if working else None
            mapped.append(
                {
                    "name": name,
                    "role": w.get("role") or "",
                    "wbId": w.get("wbId") or None,
                    "state": w.get("state") or "unknown",
                    "model": w.get("model") or "default",
                    "branch": w.get("branch"),
                    "workspaceMode": w.get("workspaceMode") or "",
                    "turnCount": int(w.get("turnCount") or 0),
                    "stepCount": int(w.get("stepCount") or 0),
                    "lastTool": w.get("lastTool"),
                    "lastError": w.get("lastError"),
                    "lastSeenSeq": int(w.get("lastSeenSeq") or 0),
                    "usage": w.get("usage"),
                    "ttftMs": ttft_ms,
                    "tokPerSec": tok_per_sec,
                    "dshStats": w.get("dshStats") if working else None,
                    "currentRunStartedAt": w.get("currentRunStartedAt"),
                    "standby": w.get("standby") if isinstance(w.get("standby"), dict) else None,
                    "createdAt": w.get("createdAt"),
                }
            )
        mapped.sort(key=lambda x: (STATE_RANK.get(x["state"], 4), x["name"]))
        return mapped

    def get_swarm(self, swarm_id: str | None = None) -> dict[str, Any] | None:
        sid = swarm_id if (swarm_id and is_safe_id(swarm_id)) else self.get_active_swarm_id()
        if not sid or not is_safe_id(sid):
            return None
        s = self.store.load_swarm(sid, normalize=False)
        if not s:
            return None
        normalize_stale_workers(s)
        board = s.get("board") or {}
        raw_res = s.get("resources") if isinstance(s.get("resources"), dict) else create_resource_state()
        return {
            "id": s.get("id", sid),
            "title": s.get("title") or s.get("id", sid),
            "cwd": s.get("cwd") or "",
            "updatedAt": s.get("updatedAt") or s.get("createdAt") or "",
            "headSeq": int(board.get("headSeq", 0)),
            "channels": _as_list(board.get("channels")),
            "resources": list_resources(raw_res),
            "activity": list_activity(raw_res),
            "timers": _timers_view(s.get("timers")),
            "posts": _as_list(board.get("posts")),
            "workers": self.map_workers(sid, s.get("workers")),
            "operator": self.operator(),
        }

    def metrics_history(self, swarm_id: str | None = None) -> dict[str, Any] | None:
        """Read-only bounded per-worker metric history for the metrics overlay."""
        sid = swarm_id or self.get_active_swarm_id()
        if not sid or not is_safe_id(sid):
            return None
        swarm = self.store.load_swarm(sid, normalize=False)
        if swarm is None:
            return None
        workers: dict[str, list[list[Any]]] = {}
        summary: dict[str, dict[str, Any]] = {}
        for name, w in (swarm.get("workers") or {}).items():
            if not isinstance(w, dict):
                continue
            hist = w.get("metricsHistory")
            out: list[list[Any]] = []
            if isinstance(hist, list):
                for sample in hist[-120:]:
                    if isinstance(sample, list) and len(sample) >= 5:
                        out.append([sample[0], sample[2], sample[3], sample[4]])
            workers[str(name)] = out
            summary[str(name)] = _metrics_usage_summary(w, self._lifetime_usage(str(w.get("sessionId") or "")))
        return {"ok": True, "swarmId": sid, "workers": workers, "summary": summary}

    def _lifetime_usage(self, session_id: str) -> dict[str, int] | None:
        """Sum assistant_message usage over a worker's native session (cached, incremental)."""
        if not session_id or not is_safe_id(session_id):
            return None
        db = _native_events_db_path()
        if db is None:
            return None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.25)
            try:
                row = con.execute(
                    "select coalesce(max(seq),0) from events where session_id=?",
                    (session_id,),
                ).fetchone()
                max_seq = int(row[0] or 0) if row else 0
                if max_seq <= 0:
                    return None
                with self._usage_cache_lock:
                    cached = self._usage_cache.get(session_id)
                after = cached[0] if cached else 0
                totals = dict(cached[1]) if cached else {"total": 0, "output": 0, "cacheRead": 0}
                if cached is not None and max_seq < after:
                    after = 0
                    totals = {"total": 0, "output": 0, "cacheRead": 0}
                if cached is None or max_seq > after:
                    rows = con.execute(
                        "select data from events where session_id=? and type='assistant_message' and seq>? order by seq",
                        (session_id, after),
                    ).fetchall()
                    for (raw,) in rows:
                        try:
                            data = json.loads(raw)
                        except (TypeError, json.JSONDecodeError):
                            continue
                        usage = data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
                        inp = _metric_tokens(_metric_field(usage, "inputTokens", "input_tokens"))
                        cache_read = _metric_tokens(_metric_field(usage, "cacheReadTokens", "cache_read_tokens"))
                        cache_write = _metric_tokens(_metric_field(usage, "cacheWriteTokens", "cache_write_tokens"))
                        output = _metric_tokens(_metric_field(usage, "outputTokens", "output_tokens"))
                        totals["total"] += inp + cache_read + cache_write + output
                        totals["output"] += output
                        totals["cacheRead"] += cache_read
                    with self._usage_cache_lock:
                        self._usage_cache[session_id] = (max_seq, totals)
                return totals if totals.get("total", 0) > 0 else None
            finally:
                con.close()
        except sqlite3.Error:
            return None

    def read_jsonl_tail(self, log_file: Path, limit: int = 180) -> tuple[list[dict[str, Any]], int]:
        try:
            st = log_file.stat()
        except OSError:
            return [], 0
        if st.st_size == 0:
            return [], 0
        max_bytes = min(st.st_size, 4 * 1024 * 1024)
        start = max(0, st.st_size - max_bytes)
        try:
            with open(log_file, "rb") as fh:
                fh.seek(start)
                raw = fh.read(max_bytes)
        except OSError:
            return [], 0
        text = raw.decode("utf-8", errors="replace")
        if start > 0:
            nl = text.find("\n")
            if nl >= 0:
                text = text[nl + 1 :]
        events: list[dict[str, Any]] = []
        for line in [ln for ln in text.splitlines() if ln][-limit:]:
            try:
                parsed = json.loads(line)
                events.append(parsed if isinstance(parsed, dict) else {"type": "raw", "text": line})
            except json.JSONDecodeError:
                events.append({"type": "raw", "text": line})
        return events, st.st_size

    def read_jsonl_delta(
        self, log_file: Path, prev_offset: int
    ) -> tuple[bool, list[dict[str, Any]], int]:
        try:
            st = log_file.stat()
        except OSError:
            return False, [], prev_offset
        if st.st_size < prev_offset:
            events, offset = self.read_jsonl_tail(log_file, 180)
            return True, events, offset
        if st.st_size == prev_offset:
            return False, [], prev_offset
        try:
            with open(log_file, "rb") as fh:
                fh.seek(prev_offset)
                raw = fh.read(st.st_size - prev_offset)
        except OSError:
            return False, [], prev_offset
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return False, [], prev_offset
        complete = raw[:last_nl]
        new_offset = prev_offset + last_nl + 1
        events: list[dict[str, Any]] = []
        for line in complete.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
                events.append(parsed if isinstance(parsed, dict) else {"type": "raw", "text": line})
            except json.JSONDecodeError:
                events.append({"type": "raw", "text": line})
        return False, events, new_offset


# Legacy bare HTML/JS UI was replaced by the modular watch_ui React/Vite app
# (watch_ui/dist, built by `npm run build` in watch_ui).  The Python server
# only serves the built assets; a tiny 503 hint is shown if dist is missing.
WATCH_UI_VERSION = "2.0"
_WATCH_UI_DIR = Path(__file__).resolve().parents[2] / "watch_ui"

_BUILD_HINT_TEXT = "watch_ui not built: cd watch_ui && npm run build\n"

_ASSET_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
}
_GZIP_ASSET_EXTS = {".js", ".mjs", ".css", ".html", ".json", ".map", ".svg", ".txt"}
# (resolved path, mtime_ns, size) -> gzip bytes; bounded so hot reloads do not grow memory.
_ASSET_GZIP_CACHE: dict[tuple[str, int, int], bytes] = {}
_ASSET_GZIP_LOCK = threading.Lock()

# Image attachments: raster-only allowlist, magic-byte sniffed, stored 0600
# under the board home. IDs are random hex so serving never needs path input.
_ATTACHMENT_MIME_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
_ATTACHMENT_MAX_TOTAL_BYTES = 20 * 1024 * 1024
_ATTACHMENT_MAX_PER_POST = 4
_ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ATTACHMENT_DIR_NAME = "attachments"


def _sniff_image_mime(data: bytes) -> str | None:
    """Return the canonical image MIME only when bytes match a raster magic header."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return None
    raw = bytes(data)
    # Lightweight structural checks reject truncated magic-only payloads and
    # obvious polyglots without adding an image-decoder dependency.
    if (
        raw[:8] == b"\x89PNG\r\n\x1a\n"
        and len(raw) >= 33
        and raw[12:16] == b"IHDR"
        and int.from_bytes(raw[16:20], "big") > 0
        and int.from_bytes(raw[20:24], "big") > 0
    ):
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff" and len(raw) >= 16:
        return "image/jpeg"
    if raw[:6] in {b"GIF87a", b"GIF89a"} and len(raw) >= 14:
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" and len(raw) >= 16:
        return "image/webp"
    return None


def _attachment_dir(store: SwarmStore) -> Path:
    return store.home_dir / _ATTACHMENT_DIR_NAME


def _sanitize_attachment_filename(raw: Any, *, fallback_ext: str) -> str:
    name = str(raw or "").strip()
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f")
    name = name.strip(" .")
    if len(name) > 128:
        name = name[:128]
    if not name:
        name = f"image.{fallback_ext}"
    return name


def _attachment_public(att_id: str, *, mime: str, size: int, filename: Any = None) -> dict[str, Any]:
    ext = _ATTACHMENT_MIME_EXT.get(mime, "bin")
    return {
        "id": att_id,
        "filename": _sanitize_attachment_filename(filename, fallback_ext=ext),
        "mediaType": mime,
        "size": int(size),
        "url": f"/api/attachments/{att_id}",
    }


def _store_attachment(store: SwarmStore, data: bytes, mime: str, filename: Any = None) -> dict[str, Any]:
    att_id = secrets.token_hex(16)
    adir = _attachment_dir(store)
    adir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(adir, 0o700)
    except OSError:
        pass
    final_path = adir / att_id
    tmp_path = adir / f".{att_id}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, final_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return _attachment_public(att_id, mime=mime, size=len(data), filename=filename)


def _load_attachment_record(store: SwarmStore, att_id: str) -> tuple[dict[str, Any], Path, bytes] | None:
    if not isinstance(att_id, str) or not _ATTACHMENT_ID_RE.match(att_id):
        return None
    adir = _attachment_dir(store).resolve()
    try:
        path = (adir / att_id).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        path.relative_to(adir)
    except ValueError:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _ATTACHMENT_MAX_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    mime = _sniff_image_mime(data)
    if mime is None:
        return None
    return _attachment_public(att_id, mime=mime, size=len(data)), path, data


def _watch_ui_dist() -> Path:
    override = (os.environ.get("SWARM_WATCH_UI_DIST") or "").strip()
    if override:
        return Path(override).expanduser()
    return _WATCH_UI_DIR / "dist"


def _accepts_gzip(header: str | None) -> bool:
    """True when Accept-Encoding selects gzip (explicit q>0 or wildcard * q>0)."""
    if not header:
        return False
    gzip_q: float | None = None
    star_q: float | None = None
    for part in header.split(","):
        bits = [b.strip().lower() for b in part.split(";")]
        enc = bits[0]
        q = 1.0
        for param in bits[1:]:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        if enc == "gzip":
            gzip_q = q
        elif enc == "*":
            star_q = q
    if gzip_q is not None:
        return gzip_q > 0.0
    return star_q is not None and star_q > 0.0


def _asset_mime(path: Path) -> str:
    return _ASSET_MIME.get(path.suffix.lower(), "application/octet-stream")


def _gzip_cached(target: Path, data: bytes, st: os.stat_result) -> bytes:
    key = (str(target), int(st.st_mtime_ns), int(st.st_size))
    with _ASSET_GZIP_LOCK:
        cached = _ASSET_GZIP_CACHE.get(key)
        if cached is not None:
            return cached
    compressed = gzip.compress(data, compresslevel=6, mtime=0)
    with _ASSET_GZIP_LOCK:
        if len(_ASSET_GZIP_CACHE) >= 64:
            _ASSET_GZIP_CACHE.clear()
        _ASSET_GZIP_CACHE[key] = compressed
    return compressed


_FILE_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".ssh", ".gnupg", ".aws", ".kube", ".dsh", ".dsh-lite",
    ".kaggle", ".docker",
}
_FILE_DENY_NAMES = {
    ".git-credentials", ".credentials.yaml", ".credentials.yml", "credentials.json",
    ".credentials.json", "credentials.yaml", ".yarnrc", ".yarnrc.yml", ".viminfo",
    ".lesshst", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".env", ".netrc",
    ".npmrc", ".pypirc", ".bash_history", ".zsh_history", ".python_history",
    ".node_repl_history", ".psql_history", ".rediscli_history", ".sqlite_history",
    ".mysql_history",
}
_FILE_DENY_SUFFIXES = ("_history",)
_FILE_DENY_CONFIG_DIRS = {
    "swarmforge", "gh", "gcloud", "opencode", "op", "heroku", "hub",
    "containers", "fish", "code", "tincode", "google-chrome",
    "google-chrome-beta", "chromium", "brave", "bravesoftware",
}
_FILE_MAX_BYTES = 2 * 1024 * 1024


def _is_file_denied_name(name: str) -> bool:
    """Case-insensitive deny match for any path component (files or dirs)."""
    low = (name or "").lower()
    if low in _FILE_DENY_NAMES:
        return True
    if low == ".env" or low.startswith(".env."):
        return True
    if low.startswith(".yarnrc"):
        return True
    return any(low.endswith(suffix) for suffix in _FILE_DENY_SUFFIXES)


def _is_file_skip_dir(name: str) -> bool:
    return (name or "").lower() in _FILE_SKIP_DIRS


def _path_under_prefix(path: Path, prefix: Path) -> bool:
    """Case-insensitive resolved-prefix containment for deny prefixes."""
    try:
        resolved_path = str(path.resolve()).casefold()
    except (OSError, RuntimeError, ValueError):
        resolved_path = str(path).casefold()
    try:
        resolved_prefix = str(prefix.expanduser().resolve()).casefold()
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved_path == resolved_prefix or resolved_path.startswith(resolved_prefix + os.sep)


def _swarm_cwd_fast(store: SwarmStore, swarm_id: str) -> str:
    """Read only the swarm cwd (cheap) without loading/normalizing the board.

    cwd is written near the top of the swarm JSON; scan a small prefix with a
    JSON-aware regex and fall back to a full load only for unusual layouts.
    """
    if not swarm_id:
        return ""
    try:
        with open(store.swarm_path(swarm_id), "rb") as fh:
            chunk = fh.read(32768)
        match = re.search(rb'"cwd"\s*:\s*("(?:[^"\\]|\\.)*")', chunk)
        if match:
            try:
                return str(json.loads(match.group(1).decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
    except OSError:
        return ""
    try:
        raw = store.load_swarm(swarm_id, normalize=False)
        return str((raw or {}).get("cwd") or "")
    except Exception:
        return ""


def _file_roots(store: SwarmStore, watch_state: _WatchState) -> list[dict[str, str]]:
    """Allowed roots + quick links for the read-only file browser.

    Cached per watch server keyed by active swarm id, its cwd (read cheaply),
    SWARM_FILES_ROOTS and home, so polling /api/file/stat on an active board
    does not reload/normalize the full swarm JSON on every post.  A swarm
    switch or cwd change changes the key and refreshes the cache.
    """
    extra = (os.environ.get("SWARM_FILES_ROOTS") or "").strip()
    active_id = watch_state.get_active_swarm_id()
    cwd = _swarm_cwd_fast(store, active_id) if active_id else ""
    home_key = str(Path.home())
    key = (active_id, cwd, extra, home_key)
    with watch_state._roots_cache_lock:
        cached = watch_state._roots_cache
        if cached is not None and cached[0] == key:
            return [dict(item) for item in cached[1]]
    home = Path(home_key).resolve()
    candidates: list[tuple[str, Path]] = []
    if cwd:
        candidates.append(("Swarm workspace", Path(cwd)))
    candidates.extend(
        [
            ("dsh-lite repo", home / "repos" / "dsh-lite"),
            ("DSH source", Path("/tmp/deepseek-harness")),
        ]
    )
    if extra:
        for raw in extra.split(os.pathsep):
            if raw.strip():
                candidates.append((Path(raw).name or raw, Path(raw.strip())))
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, path in candidates:
        try:
            resolved = path.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if not resolved.is_dir() or str(resolved) in seen:
            continue
        if _file_denied(resolved, store):
            continue
        seen.add(str(resolved))
        out.append({"name": name, "path": str(resolved)})
    with watch_state._roots_cache_lock:
        watch_state._roots_cache = (key, out)
    return [dict(item) for item in out]


def _file_denied(path: Path, store: SwarmStore) -> bool:
    parts = path.parts
    if any(_is_file_skip_dir(part) for part in parts):
        return True
    # Deny names apply to every component: a directory named credentials.json/
    # or .netrc/ must not expose children through its basename check.
    if any(_is_file_denied_name(part) for part in parts):
        return True
    home = Path.home()
    config_root = home / ".config"
    if _path_under_prefix(path, config_root):
        try:
            rel_parts = path.resolve().relative_to(config_root.resolve()).parts
        except (OSError, RuntimeError, ValueError):
            rel_parts = ()
        if rel_parts:
            first = rel_parts[0].lower()
            if first in _FILE_DENY_CONFIG_DIRS or first.startswith("google-chrome"):
                return True
    deny_prefixes = [
        # The whole swarm board home: swarms/*.json, logs/*.prompts.jsonl,
        # prompts, patches, runs, room_updates/backups, worktrees — board
        # history/token pastes must never be browsable.
        store.home_dir,
        home / ".kaggle",        # jupyter_url / kaggle.json bearer creds
        home / ".docker",        # registry auth config
        home / ".dsh",
        home / ".dsh-lite",
        home / ".azure",
        home / ".m2",
        home / ".nuget",
        home / ".copilot",
        home / ".dsh-swarm-mcp",
        home / ".mozilla",
        home / ".local" / "share" / "keyrings",
        home / ".local" / "share" / "pki",
    ]
    for prefix in deny_prefixes:
        if _path_under_prefix(path, prefix):
            return True
    return False


def _resolve_file_path(raw: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[Path | None, str | None]:
    text = (raw or "").strip()
    if not text:
        return None, "path required"
    try:
        candidate = Path(text).expanduser().resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"invalid path: {exc}"
    allowed = False
    for root in roots:
        try:
            candidate.relative_to(Path(root["path"]).resolve())
            allowed = True
            break
        except (ValueError, OSError):
            continue
    if not allowed:
        return None, "path outside allowed roots"
    if _file_denied(candidate, store):
        return None, "path is restricted"
    return candidate, None


def _iso_mtime(st: os.stat_result) -> tuple[str, int]:
    ms = int(st.st_mtime * 1000)
    dt = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dt, ms


def _file_browser_list(raw_path: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[int, dict[str, Any]]:
    if not roots:
        return 403, {"error": "no allowed roots"}
    target_raw = raw_path.strip()
    if not target_raw:
        target = Path(roots[0]["path"])
        target = target.resolve()
        if _file_denied(target, store):
            return 403, {"error": "path is restricted"}
    else:
        target, err = _resolve_file_path(target_raw, roots, store)
        if err:
            return 403 if "outside" in err or "restricted" in err else 400, {"error": err}
    if not target.is_dir():
        return 400, {"error": "not a directory"}
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return 403, {"error": f"cannot list directory: {exc}"}
    for child in children:
        if _is_file_skip_dir(child.name) or _is_file_denied_name(child.name):
            continue
        if _file_denied(child.resolve() if child.exists() else child, store):
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        is_dir = child.is_dir()
        mtime, _ = _iso_mtime(st)
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "type": "dir" if is_dir else "file",
                "size": None if is_dir else int(st.st_size),
                "mtime": mtime,
            }
        )
        if len(entries) >= 1000:
            truncated = True
            break
    parent = None
    if target.parent != target:
        parent_resolved = target.parent.resolve()
        for root in roots:
            try:
                parent_resolved.relative_to(Path(root["path"]).resolve())
                parent = str(parent_resolved)
                break
            except (ValueError, OSError):
                continue
    return 200, {
        "path": str(target),
        "parent": parent,
        "roots": roots,
        "entries": entries,
        "truncated": truncated,
    }


def _file_browser_read(raw_path: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[int, dict[str, Any]]:
    target, err = _resolve_file_path(raw_path, roots, store)
    if err:
        return 403 if "outside" in err or "restricted" in err else 400, {"error": err}
    assert target is not None
    if target.is_dir():
        return 400, {"error": "path is a directory"}
    if not target.is_file():
        return 404, {"error": "file not found"}
    try:
        st = target.stat()
        size = int(st.st_size)
        with open(target, "rb") as fh:
            raw = fh.read(_FILE_MAX_BYTES)
    except OSError as exc:
        return 403, {"error": f"cannot read file: {exc}"}
    mtime, mtime_ms = _iso_mtime(st)
    truncated = size > len(raw)
    binary = b"\x00" in raw[:8192]
    if not binary:
        sample = raw[:8192]
        if sample:
            bad = sum(1 for b in sample if b < 9 or (13 < b < 32))
            binary = bad / len(sample) > 0.10
    lower = target.name.lower()
    if binary:
        return 200, {
            "path": str(target), "name": target.name, "binary": True, "content": "",
            "size": size, "mtime": mtime, "mtimeMs": mtime_ms, "exists": True, "truncated": truncated,
            "markdown": False, "language": "",
        }
    content = raw.decode("utf-8", errors="replace")
    ext = target.suffix.lower().lstrip(".")
    return 200, {
        "path": str(target), "name": target.name, "binary": False, "content": content,
        "size": size, "mtime": mtime, "mtimeMs": mtime_ms, "exists": True, "truncated": truncated,
        "markdown": lower.endswith((".md", ".markdown")), "language": ext,
    }


def _file_browser_stat(raw_path: str, roots: list[dict[str, str]], store: SwarmStore) -> tuple[int, dict[str, Any]]:
    """Lightweight file stat for auto-reload polling (same guards as read/list).

    Frozen v2 shapes: existing file 200 {exists:true,...}; missing/deleted path
    inside an allowed root 200 {exists:false,...} (poll-friendly, no error);
    directory 400 {"error":"path is a directory"}; denied/outside 403; bad
    path/NUL 400.
    """
    target, err = _resolve_file_path(raw_path, roots, store)
    if err:
        return 403 if "outside" in err or "restricted" in err else 400, {"error": err}
    assert target is not None
    try:
        if target.is_dir():
            return 400, {"error": "path is a directory"}
        st = target.stat()
    except OSError:
        return 200, {
            "path": str(target),
            "name": target.name,
            "size": 0,
            "mtime": "",
            "mtimeMs": 0,
            "exists": False,
        }
    mtime, mtime_ms = _iso_mtime(st)
    return 200, {
        "path": str(target),
        "name": target.name,
        "size": int(st.st_size),
        "mtime": mtime,
        "mtimeMs": mtime_ms,
        "exists": True,
    }


PROVIDER_MODELS_OVERLAY_FILENAME = "provider_models.json"
_PROVIDER_OVERLAY_VERSION = 1
_MODELS_BODY_LIMIT = 128 * 1024
_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MODEL_ID_RE = re.compile(r"^[^\s:\x00-\x1f\x7f]{1,128}$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_PROVIDER_ALLOWED_FIELDS = frozenset({"displayName", "api", "baseURL", "apiKeyEnv", "reasoning", "models"})
_MODEL_ALLOWED_FIELDS = frozenset({"id", "name", "contextWindow", "maxTokens", "efforts", "reasoningEfforts", "input"})
_SECRET_KEY_HINTS = (
    "apikey", "api_key", "api-key", "secret", "password", "passwd", "token",
    "authorization", "auth", "credential", "headers", "header", "private_key", "privatekey", "cookie",
)
_MODELS_LOGGER = logging.getLogger("swarm.watch.models")


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _provider_overlay_path(store: SwarmStore) -> Path:
    return store.home_dir / PROVIDER_MODELS_OVERLAY_FILENAME


def _load_overlay_document(store: SwarmStore) -> dict[str, Any]:
    """Load overlay doc (tolerant: missing/malformed => empty providers/defaultModel)."""
    path = _provider_overlay_path(store)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {"version": _PROVIDER_OVERLAY_VERSION, "defaultModel": None, "providers": {}}
    if not isinstance(raw, dict):
        return {"version": _PROVIDER_OVERLAY_VERSION, "defaultModel": None, "providers": {}}
    providers = raw.get("providers")
    default_model = raw.get("defaultModel")
    return {
        "version": _PROVIDER_OVERLAY_VERSION,
        "defaultModel": default_model if isinstance(default_model, dict) else None,
        "providers": dict(providers) if isinstance(providers, dict) else {},
    }


def _validate_url_field(value: Any, path: str, errors: list[dict[str, str]]) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 500 or _has_control(text):
        errors.append({"path": path, "message": "must be a single-line URL of at most 500 chars"})
        return ""
    parts = urlsplit(text)
    if parts.username is not None or parts.password is not None:
        errors.append({"path": path, "message": "must not embed credentials; use apiKeyEnv"})
        return ""
    if parts.query or text.endswith("?") or "#" in text:
        errors.append({"path": path, "message": "must not include query string or fragment"})
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        pass
    elif parts.scheme == "http" and host in {"localhost", "127.0.0.1"}:
        pass
    else:
        errors.append({"path": path, "message": "must use https:// (http://localhost or http://127.0.0.1 allowed for local mocks)"})
        return ""
    if parts.scheme == "https" or parts.scheme == "http":
        try:
            _ = parts.port  # validates numeric port range
        except ValueError:
            errors.append({"path": path, "message": "invalid port"})
            return ""
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    errors.append({"path": path, "message": "invalid URL"})
    return ""


def _validate_overlay_document(raw: Any) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate an overlay document via the shared models validator (HTTP=CLI parity)."""
    from swarm.models import validate_provider_overlay_document

    result = validate_provider_overlay_document(raw)
    normalized = result.get("normalized") or {}
    providers = normalized.get("providers") if isinstance(normalized.get("providers"), dict) else {}
    default_model = normalized.get("defaultModel") if isinstance(normalized.get("defaultModel"), dict) else None
    errors = [dict(e) for e in (result.get("fieldErrors") or []) if isinstance(e, dict)]
    return providers, default_model, errors

def _write_overlay_document(store: SwarmStore, providers: dict[str, Any], default_model: dict[str, Any] | None) -> Path:
    path = _provider_overlay_path(store)
    doc = {
        "version": _PROVIDER_OVERLAY_VERSION,
        "defaultModel": default_model,
        "providers": providers,
    }
    text = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".provider_models-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _public_overlay_provider(pid: str, cfg: dict[str, Any], *, base_exists: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": pid,
        "displayName": str(cfg.get("displayName") or pid),
        "api": str(cfg.get("api") or "") or "openai-completions",
        "baseURL": str(cfg.get("baseURL") or ""),
        "apiKeyEnv": str(cfg.get("apiKeyEnv") or ""),
        "reasoning": str(cfg.get("reasoning") or ""),
        "source": "overlay" if base_exists else "custom",
        "overridden": bool(base_exists),
        "models": [
            {
                **{k: m[k] for k in ("id", "name", "contextWindow", "maxTokens") if k in m},
                **({"input": [str(x) for x in m["input"]]} if isinstance(m.get("input"), list) else {}),
                "efforts": (
                    list(m["efforts"])
                    if isinstance(m.get("efforts"), list)
                    else (
                        [str(x) for x in m["reasoningEfforts"].keys()]
                        if isinstance(m.get("reasoningEfforts"), dict)
                        else (
                            [str(x) for x in m["reasoningEfforts"]]
                            if isinstance(m.get("reasoningEfforts"), list)
                            else []
                        )
                    )
                ),
            }
            for m in (cfg.get("models") or [])
            if isinstance(m, dict)
        ],
    }
    return out


def _public_base_provider(pid: str, cfg: dict[str, Any], flat_models: list[dict[str, Any]]) -> dict[str, Any]:
    """Whitelist projection of a profile provider config (never leaks headers/keys)."""
    def safe_str(key: str, limit: int) -> str:
        val = cfg.get(key)
        return str(val).strip()[:limit] if isinstance(val, (str, int, float)) else ""

    base_url = ""
    raw_url = cfg.get("baseURL")
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            parts = urlsplit(raw_url.strip())
            if parts.scheme in {"http", "https"} and parts.netloc and parts.username is None and parts.password is None:
                if not parts.query and "#" not in raw_url and not _has_control(raw_url):
                    base_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        except ValueError:
            base_url = ""
    models: list[dict[str, Any]] = []
    raw_models = cfg.get("models")
    if isinstance(raw_models, list):
        for m in raw_models:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            mid = str(m["id"])
            efforts_obj = m.get("reasoningEfforts")
            if isinstance(efforts_obj, dict):
                efforts = [str(k) for k in efforts_obj.keys()]
            elif isinstance(efforts_obj, list):
                efforts = [str(k) for k in efforts_obj]
            else:
                efforts = []
            models.append(
                {
                    "id": mid,
                    "name": str(m.get("name") or mid),
                    "contextWindow": m.get("contextWindow"),
                    "maxTokens": m.get("maxTokens"),
                    "efforts": efforts,
                    **({"input": [str(x) for x in m["input"]]} if isinstance(m.get("input"), list) else {}),
                }
            )
    if not models:
        models = [
            {
                "id": str(m.get("model") or m.get("id")),
                "name": str(m.get("name") or m.get("model") or m.get("id")),
                "contextWindow": m.get("contextWindow"),
                "maxTokens": m.get("maxTokens"),
                "efforts": list(m.get("efforts") or []),
                **({"input": [str(x) for x in m["input"]]} if isinstance(m.get("input"), list) else {}),
            }
            for m in flat_models
            if isinstance(m, dict) and m.get("provider") == pid
        ]
    return {
        "id": pid,
        "displayName": safe_str("displayName", 120) or pid,
        "api": safe_str("api", 64) or "openai-completions",
        "baseURL": base_url,
        "apiKeyEnv": safe_str("apiKeyEnv", 128),
        "reasoning": safe_str("reasoning", 32),
        "source": "profile",
        "overridden": False,
        "models": models,
    }


def _base_model_catalog(manager: Any | None) -> dict[str, Any]:
    from swarm.models import discover_models

    dsh_home = getattr(manager, "dsh_home", None)
    return discover_models(dsh_home)


def _build_models_payload(
    store: SwarmStore,
    watch_state: _WatchState,
    manager: Any | None,
    *,
    overlay_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build GET /api/models response (whitelist projection + merged overlay)."""
    overlay_doc = overlay_override if overlay_override is not None else _load_overlay_document(store)
    overlay_providers = overlay_doc.get("providers") if isinstance(overlay_doc.get("providers"), dict) else {}
    overlay_default = overlay_doc.get("defaultModel") if isinstance(overlay_doc.get("defaultModel"), dict) else None
    base = _base_model_catalog(manager)
    provider_configs = base.get("providerConfigs") if isinstance(base.get("providerConfigs"), dict) else {}
    flat_models = [m for m in (base.get("models") or []) if isinstance(m, dict)]
    providers_map: dict[str, dict[str, Any]] = {}
    # Build base provider views from providerConfigs (metadata) + flat models.
    for pid, entry in provider_configs.items():
        if not isinstance(entry, dict):
            continue
        cfg = entry.get("config") if isinstance(entry.get("config"), dict) else {}
        pid_s = str(cfg.get("provider") or pid)
        if pid_s in providers_map:
            continue
        providers_map[pid_s] = _public_base_provider(pid_s, cfg, flat_models)
    # Ensure every flat model provider exists (e.g. custom adapter entries).
    for m in flat_models:
        pid = str(m.get("provider") or "")
        if pid and pid not in providers_map:
            providers_map[pid] = _public_base_provider(pid, {}, flat_models)
    # Deep-copy base provider views so overlay can override/extend safely.
    final_providers: dict[str, dict[str, Any]] = {}
    for pid, prov in providers_map.items():
        final_providers[pid] = {
            **prov,
            "models": [dict(m) for m in prov.get("models") or [] if isinstance(m, dict)],
        }
    # Apply overlay: listed overlay providers override/extend fields and replace models list.
    for pid, cfg in overlay_providers.items():
        if not isinstance(cfg, dict):
            continue
        base_prov = providers_map.get(pid)
        view = _public_overlay_provider(pid, cfg, base_exists=base_prov is not None)
        if base_prov is not None:
            # Preserve existing base metadata where overlay doesn't override.
            for key in ("displayName", "api", "baseURL", "apiKeyEnv", "reasoning"):
                if not cfg.get(key) and base_prov.get(key):
                    view[key] = base_prov.get(key)
        final_providers[pid] = view
    # Flat models from final providers (overlay provider models already normalized).
    models: list[dict[str, Any]] = []
    forbidden_provider_ids = {pid for pid in final_providers}
    for pid, prov in final_providers.items():
        for m in prov.get("models") or []:
            mid = str(m.get("id") or "")
            if not mid:
                continue
            models.append(
                {
                    "id": f"{pid}/{mid}",
                    "provider": pid,
                    "model": mid,
                    "name": str(m.get("name") or mid),
                    "contextWindow": m.get("contextWindow"),
                    "maxTokens": m.get("maxTokens"),
                    "efforts": list(m.get("efforts") or []),
                    **({"input": [str(x) for x in m["input"]]} if isinstance(m.get("input"), list) else {}),
                    "sourceProfile": "overlay" if prov.get("source") in {"overlay", "custom"} else "profile",
                }
            )
    # Default model: overlay overrides base only when it resolves to a real
    # provider/model and (when listed) a supported reasoning effort.
    base_default = base.get("defaultModel")
    semantic_errors: list[dict[str, Any]] = []
    if isinstance(overlay_default, dict):
        op = str(overlay_default.get("provider") or "")
        om = str(overlay_default.get("model") or "")
        matched_dm = next(
            (
                m for m in models
                if m.get("provider") == op and m.get("model") == om
            ),
            None,
        )
        if matched_dm is None:
            semantic_errors.append({
                "path": "defaultModel.model",
                "code": "unknown_model",
                "message": f"unknown default model {op}/{om} in merged catalog",
                "hint": "Use a provider/model from GET /api/models or delete the overlay defaultModel.",
                "allowed": [str(m.get("id")) for m in models],
            })
        else:
            dm_effort = overlay_default.get("reasoningEffort")
            dm_efforts = [str(e) for e in (matched_dm.get("efforts") or [])]
            if dm_effort and dm_efforts and str(dm_effort) not in dm_efforts:
                semantic_errors.append({
                    "path": "defaultModel.reasoningEffort",
                    "code": "bad_effort",
                    "message": f"unsupported reasoning effort {dm_effort!r} for default model",
                    "hint": f"Use one of: {', '.join(dm_efforts)} or omit reasoningEffort.",
                    "allowed": dm_efforts,
                })
    dm = (overlay_default if not semantic_errors else None) or base_default
    default_model: dict[str, Any] | None = None
    if isinstance(dm, dict) and dm.get("provider") and dm.get("model"):
        provider = str(dm["provider"])
        model = str(dm["model"])
        effort = dm.get("reasoningEffort")
        dm_out: dict[str, Any] = {"provider": provider, "model": model}
        spec = f"{provider}/{model}"
        if effort:
            dm_out["reasoningEffort"] = str(effort)
            spec += f":{effort}"
        dm_out["spec"] = spec
        base_profile = base_default.get("profile") if isinstance(base_default, dict) else ""
        dm_out["profile"] = "overlay" if (overlay_default and not semantic_errors) else str(base_profile or "")
        default_model = dm_out
    inspected = _overlay_inspect(store) if overlay_override is None else {"valid": True, "errors": []}
    if semantic_errors:
        inspected = {
            "valid": False,
            "errors": list(inspected.get("errors") or []) + semantic_errors,
        }
    overlay_public = {
        "valid": bool(inspected.get("valid")),
        "providers": {
            pid: {
                **{
                    k: cfg[k]
                    for k in ("displayName", "api", "baseURL", "apiKeyEnv", "reasoning")
                    if k in cfg
                },
                "models": [
                    {k: m[k] for k in ("id", "name", "contextWindow", "maxTokens", "efforts", "input") if k in m}
                    for m in (cfg.get("models") or [])
                    if isinstance(m, dict)
                ],
            }
            for pid, cfg in overlay_providers.items()
            if isinstance(cfg, dict)
        }
    }
    if inspected.get("errors"):
        overlay_public["errors"] = [{"path": str(e.get("path", "")), "message": str(e.get("message", ""))} for e in inspected.get("errors") or [] if isinstance(e, dict)]
    if overlay_default and not semantic_errors:
        overlay_public["defaultModel"] = dict(overlay_default)
    workers: list[dict[str, Any]] = []
    try:
        swarm = watch_state.get_swarm()
        for w in (swarm or {}).get("workers") or []:
            if not isinstance(w, dict):
                continue
            entry: dict[str, Any] = {
                "name": w.get("name"),
                "model": w.get("model") or "",
                "state": w.get("state") or "unknown",
                "role": w.get("role") or "",
            }
            if manager is not None and hasattr(manager, "runner_backend"):
                try:
                    rb = manager.runner_backend(w.get("name"))
                    if isinstance(rb, dict) and rb.get("backend"):
                        entry["backend"] = rb["backend"]
                except Exception:
                    pass
            workers.append(entry)
    except Exception:
        workers = []
    return {
        "ok": True,
        "dshHome": str(base.get("dshHome") or ""),
        "profilesScanned": list(base.get("profilesScanned") or []),
        "defaultModel": default_model,
        "models": models,
        "providers": list(final_providers.values()),
        "workers": workers,
        "overlay": overlay_public,
    }


def _audit_models_event(action: str, *, provider_ids: list[str] | None = None, model_id: str | None = None, workers: list[str] | None = None, base_url_hosts: list[str] | None = None) -> None:
    try:
        meta = {
            "ts": now_iso(),
            "action": action,
            "providerId": (provider_ids or [None])[0] if provider_ids is not None else None,
            "modelId": model_id,
            "workers": workers or [],
            "baseURLHost": (base_url_hosts or [None])[0] if base_url_hosts is not None else None,
        }
        _MODELS_LOGGER.info(json.dumps(meta, sort_keys=True))
    except Exception:
        pass


_SECRET_FIELD_MESSAGE = (
    "Use apiKeyEnv with the NAME of an environment variable (e.g. OPENCODE_API_KEY); "
    "never store the key itself."
)
_MODELS_DOCS = "python3 tools/sf.py swarm models schema"
# Single source of truth for the provider protocol allow-list (see #2648).
_ALLOWED_PROVIDER_APIS = KNOWN_PROVIDER_APIS


def _overlay_revision(store: SwarmStore) -> str:
    """Stable content hash for optimistic concurrency (ETag / If-Match).

    Delegates to the shared models helper so HTTP and CLI emit identical tokens.
    """
    return provider_overlay_revision(board_home=store.home_dir)


def _revision_mismatch(self_headers: Any, current: str) -> str | None:
    raw = self_headers.get("If-Match") or self_headers.get("X-Overlay-Revision")
    if not raw:
        return None
    token = str(raw).strip()
    if token.startswith("W/"):
        token = token[2:].strip()
    token = token.strip('"').strip()
    if token.startswith("sha256:"):
        token = token[len("sha256:"):]
    if token == current:
        return None
    return current


def _closest(value: str, choices: Iterable[str], *, n: int = 1) -> list[str]:
    try:
        return difflib.get_close_matches(str(value), [str(c) for c in choices], n=n, cutoff=0.55)
    except Exception:
        return []


def _enrich_model_errors(
    errors: list[dict[str, Any]],
    *,
    providers: Iterable[str] = (),
    models: Iterable[str] = (),
    workers: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Attach machine codes, expected/allowed values, examples and hints."""
    out: list[dict[str, Any]] = []
    provider_list = list(providers)
    model_list = list(models)
    worker_list = list(workers)
    for raw in errors:
        item = dict(raw)
        path = str(item.get("path") or "")
        msg = str(item.get("message") or "")
        low = msg.lower()
        code = item.get("code")
        if not code:
            if "secret-bearing" in low or "literal keys/headers" in low:
                code = "secret_field_forbidden"
                item["message"] = _SECRET_FIELD_MESSAGE
                item["expected"] = "apiKeyEnv name only (no key material/headers)"
                item["example"] = {"apiKeyEnv": "PROVIDER_API_KEY"}
                item["suggestion"] = _SECRET_FIELD_MESSAGE
            elif "unsupported field" in low or "unsupported top-level field" in low or "unknown field" in low:
                code = "unknown_field"
                if ".models[" in path:
                    allowed_fields = sorted(_MODEL_ALLOWED_FIELDS)
                elif path and "." not in path:
                    allowed_fields = ["version", "defaultModel", "providers"]
                else:
                    allowed_fields = sorted(_PROVIDER_ALLOWED_FIELDS)
                item["allowed"] = allowed_fields
                field_name = path.rsplit(".", 1)[-1] if path else ""
                close = difflib.get_close_matches(field_name, allowed_fields, n=1, cutoff=0.45)
                if close:
                    item["suggestion"] = f"Did you mean {close[0]!r}? Remove unknown fields or use one of: {', '.join(allowed_fields)}."
                    item["candidate"] = close[0]
                else:
                    item["suggestion"] = "Remove unknown fields or use the allowed field list."
            elif ("baseurl" in path.lower() or path.lower().endswith(".url")) or "url" in low:
                if "credential" in low or "query" in low or "fragment" in low:
                    code = "url_credentials_or_query"
                    item["suggestion"] = "Use a clean base URL with no userinfo, query string, or fragment."
                else:
                    code = "url_scheme"
                    item["allowed"] = ["https://...", "http://localhost", "http://127.0.0.1"]
                    item["example"] = "https://api.example.com/v1"
                    item["suggestion"] = "Use https:// (or http://localhost / http://127.0.0.1 for local mocks)."
                item["expected"] = "https://<host>/<path> (or http://localhost|127.0.0.1)"
            elif "apikeyenv" in low or "environment variable name" in low:
                code = "invalid_api_key_env"
                item["expected"] = "^[A-Za-z_][A-Za-z0-9_]*$ (env var NAME, not a literal key)"
                item["example"] = "OPENCODE_API_KEY"
                item["suggestion"] = "Set apiKeyEnv to the NAME of an environment variable, e.g. OPENCODE_API_KEY."
            elif "duplicate model id" in low:
                code = "duplicate_model_id"
                item["suggestion"] = "Model ids must be unique within a provider."
            elif "invalid provider id" in low:
                code = "invalid_id"
                item["expected"] = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
                item["example"] = "my-provider"
            elif "model id" in low or "models[" in path and ".id" in path:
                code = "invalid_id"
                item["expected"] = "1-128 chars, no whitespace/control/NUL/':'"
                item["example"] = "deepseek-v4.1-flash"
            elif "too many" in low or "cap" in low:
                code = "cap_exceeded"
                item["allowed"] = {"providers": 64, "models": 128, "efforts": 32}
            elif "defaultmodel" in path and ("unknown" in low):
                code = "unknown_model"
                if model_list:
                    item["allowed"] = model_list
            elif "effort" in low:
                code = "bad_effort"
                item["suggestion"] = "Use one of the model's configured efforts (or omit effort)."
            elif "models must be a non-empty list" in low or "id is required" in low or "name must be" in low or "must be a" in low:
                code = "invalid_value"
            elif "unknown worker" in low or "killed" in low or "selector" in low:
                code = "unknown_worker"
                item.setdefault("allowed", worker_list)
            elif "unknown model" in low:
                code = "unknown_model"
                item.setdefault("allowed", model_list)
            elif "unknown provider" in low or "provider" in path and "invalid" in low:
                code = "unknown_provider"
                item.setdefault("allowed", provider_list)
            else:
                code = "invalid_value"
        # Add closest-match suggestion for unknown provider/model/worker names without leaking values.
        if code in {"unknown_provider", "unknown_model", "unknown_worker"}:
            candidate = ""
            if code == "unknown_model":
                # path/model message may hold provider/model; derive only when safe from path context
                candidate = str(item.get("candidate") or "")
                choices = model_list
            elif code == "unknown_provider":
                candidate = str(item.get("candidate") or "")
                choices = provider_list
            else:
                candidate = str(item.get("candidate") or "")
                choices = worker_list
            if candidate and choices:
                close = _closest(candidate, choices)
                if close:
                    item["suggestion"] = f"Did you mean {close[0]!r}?"
        item.setdefault("code", code)
        resolved = str(item.get("code") or "")
        if resolved == "secret_field_forbidden":
            item["message"] = _SECRET_FIELD_MESSAGE
            item.setdefault("expected", "apiKeyEnv name only (no key material/headers)")
            item.setdefault("example", {"apiKeyEnv": "PROVIDER_API_KEY"})
            item.setdefault("suggestion", _SECRET_FIELD_MESSAGE)
        if resolved == "api_unsupported" and not item.get("suggestion"):
            item["suggestion"] = "openai-completions"
        if resolved == "unknown_worker" and worker_list and not item.get("allowed"):
            item["allowed"] = worker_list
            candidate = str(item.get("candidate") or "")
            if candidate:
                close = difflib.get_close_matches(candidate, worker_list, n=1, cutoff=0.45)
                if close and not item.get("suggestion"):
                    item["suggestion"] = f"Did you mean {close[0]!r}?"
        if resolved == "unknown_model" and model_list and not item.get("allowed"):
            item["allowed"] = model_list
        if resolved == "unknown_provider" and provider_list and not item.get("allowed"):
            item["allowed"] = provider_list
        out.append(item)
    return out


def _models_errors_hint(errors: list[dict[str, Any]]) -> str:
    codes = {str(e.get("code")) for e in errors}
    if "secret_field_forbidden" in codes:
        return _SECRET_FIELD_MESSAGE
    if "invalid_api_key_env" in codes:
        return "Use apiKeyEnv = environment variable NAME (e.g. OPENCODE_API_KEY), never a literal key."
    if "url_scheme" in codes or "url_credentials_or_query" in codes:
        return "Use a clean https:// URL (http://localhost or http://127.0.0.1 allowed); no userinfo/query/fragment."
    if "bad_effort" in codes:
        return "Check the model's available efforts in GET /api/models or /api/models/schema."
    if "unknown_model" in codes or "unknown_provider" in codes:
        return "Fetch GET /api/models (or /api/models/schema) for valid providers/models/workers, then retry."
    if not errors:
        return "Request is valid."
    return "Fix the fieldErrors and retry; GET /api/models/schema lists allowed fields, caps, URLs and examples."


def _models_warnings(
    store: SwarmStore,
    manager: Any | None,
    overlay_doc: dict[str, Any],
    catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    """Non-fatal advisories to prevent silently ineffective provider configs."""
    warnings: list[dict[str, Any]] = []
    overlay_providers = overlay_doc.get("providers") if isinstance(overlay_doc.get("providers"), dict) else {}
    if not overlay_providers:
        return warnings
    try:
        base = _base_model_catalog(manager)
        base_cfgs = base.get("providerConfigs") if isinstance(base.get("providerConfigs"), dict) else {}
    except Exception:
        base_cfgs = {}
    env_map = os.environ
    worker_models = [str(w.get("model") or "") for w in catalog.get("workers") or [] if isinstance(w, dict)]
    default_model = catalog.get("defaultModel") or {}
    for pid, cfg in overlay_providers.items():
        if not isinstance(cfg, dict):
            continue
        env_name = str(cfg.get("apiKeyEnv") or "").strip()
        if env_name and env_name not in env_map:
            warnings.append({
                "code": "api_key_env_unset",
                "path": f"providers.{pid}.apiKeyEnv",
                "message": f"Environment variable {env_name} is not set in the watcher environment; set it before switching workers to this provider.",
                "suggestion": f"Export {env_name} in the watch service environment (or choose an existing apiKeyEnv name).",
            })
        if pid in base_cfgs:
            base_cfg = base_cfgs.get(pid, {}).get("config") if isinstance(base_cfgs.get(pid), dict) else {}
            changed = [
                key for key in ("displayName", "api", "baseURL", "apiKeyEnv", "reasoning", "models")
                if key in cfg and base_cfg.get(key) != cfg.get(key)
            ]
            warnings.append({
                "code": "overwrite_profile_provider",
                "path": f"providers.{pid}",
                "message": f"Overlay overrides profile provider {pid!r}" + (f" (changed: {', '.join(changed)})" if changed else "") + "; delete_provider reverts to profile base.",
                "fields": changed,
            })
        models = [m for m in (cfg.get("models") or []) if isinstance(m, dict)]
        used_by_worker = any(m.startswith(f"{pid}/") for m in worker_models)
        provider_is_default = isinstance(default_model, dict) and default_model.get("provider") == pid
        if not used_by_worker and not provider_is_default:
            warnings.append({
                "code": "unused_overlay_provider",
                "path": f"providers.{pid}",
                "message": f"Provider {pid!r} is not used by any worker or the defaultModel yet.",
                "suggestion": "Use POST /api/models/switch with selector+model to assign it to workers.",
            })
        for m in models:
            mid = str(m.get("id") or "")
            full_id = f"{pid}/{mid}"
            if not mid:
                continue
            if not any(wm == full_id or wm.startswith(full_id + ":") for wm in worker_models) and not (
                isinstance(default_model, dict)
                and default_model.get("provider") == pid
                and default_model.get("model") == mid
            ):
                if not any(wm.startswith(f"{pid}/") for wm in worker_models) and not provider_is_default:
                    continue
                warnings.append({
                    "code": "unused_overlay_model",
                    "path": f"providers.{pid}.models.{mid}",
                    "message": f"Model {full_id!r} is not assigned to any worker or the defaultModel yet.",
                })
    return warnings


def _overlay_diff(current: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    cur_p = current.get("providers") if isinstance(current.get("providers"), dict) else {}
    new_p = new.get("providers") if isinstance(new.get("providers"), dict) else {}
    return {
        "providersAdded": sorted(set(new_p) - set(cur_p)),
        "providersRemoved": sorted(set(cur_p) - set(new_p)),
        "providersUpdated": sorted(k for k in set(cur_p) & set(new_p) if cur_p.get(k) != new_p.get(k)),
        "defaultModelChanged": (current.get("defaultModel") or None) != (new.get("defaultModel") or None),
    }


def _overlay_inspect(store: SwarmStore) -> dict[str, Any]:
    """Current overlay validity/errors without mutating; uses models.inspect when available."""
    try:
        from swarm.models import inspect_provider_overlay

        inspected = inspect_provider_overlay(board_home=store.home_dir)
        return {
            "valid": bool(inspected.get("valid")),
            "errors": list(inspected.get("errors") or []),
            "overlay": inspected.get("overlay") or {"version": 1, "defaultModel": None, "providers": {}},
        }
    except Exception:
        path = _provider_overlay_path(store)
        if not path.is_file():
            return {"valid": True, "errors": [], "overlay": {"version": 1, "defaultModel": None, "providers": {}}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return {"valid": False, "errors": [{"path": "", "message": str(exc)}], "overlay": {"version": 1, "defaultModel": None, "providers": {}}}
        providers, dm, errors = _validate_overlay_document(raw)
        if errors:
            return {"valid": False, "errors": errors, "overlay": {"version": 1, "defaultModel": None, "providers": {}}}
        return {"valid": True, "errors": [], "overlay": {"version": 1, "defaultModel": dm, "providers": providers}}


def _save_replace_warnings(current: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    cur_p = current.get("providers") if isinstance(current.get("providers"), dict) else {}
    new_p = new.get("providers") if isinstance(new.get("providers"), dict) else {}
    removed = sorted(k for k in cur_p if k not in new_p)
    overwritten = sorted(k for k in cur_p if k in new_p and cur_p.get(k) != new_p.get(k))
    if removed or overwritten:
        parts = []
        if removed:
            parts.append("removed: " + ", ".join(removed))
        if overwritten:
            parts.append("overwritten: " + ", ".join(overwritten))
        warnings.append({
            "code": "providers_replaced",
            "path": "providers",
            "message": "save replaced existing overlay providers (" + "; ".join(parts) + ").",
            "removed": removed,
            "overwritten": overwritten,
            "hint": "use upsert_provider/set-provider to modify one provider without removing others",
        })
    if current.get("defaultModel") != new.get("defaultModel"):
        warnings.append({
            "code": "default_model_dropped",
            "path": "defaultModel",
            "message": "save cleared or changed the overlay defaultModel.",
            "hint": "use upsert_provider/set-provider to preserve the existing defaultModel",
        })
    return warnings


def _models_schema(store: SwarmStore, watch_state: _WatchState, manager: Any | None) -> dict[str, Any]:
    """Return the shared agent-facing schema plus live catalog/revision context.

    HTTP, CLI, and docs share ``swarm.models.model_config_schema()`` so every
    valid example validates and every documented field/limit matches runtime.
    """
    from swarm.models import model_config_schema
    catalog = _build_models_payload(store, watch_state, manager)
    revision = _overlay_revision(store)
    schema = dict(model_config_schema())
    schema.update(
        {
            "ok": True,
            "revision": revision,
            "catalog": {
                "providers": [p.get("id") for p in catalog.get("providers") or [] if isinstance(p, dict)],
                "models": [m.get("id") for m in catalog.get("models") or [] if isinstance(m, dict)],
                "workers": [w.get("name") for w in catalog.get("workers") or [] if isinstance(w, dict)],
                "defaultModel": catalog.get("defaultModel"),
                "revision": revision,
            },
        }
    )
    return schema

def _resolve_models_manager(store: SwarmStore, existing: Any | None) -> Any:
    if existing is not None:
        return existing
    return SwarmManager(store, create_if_missing=False)


def create_watch_server(
    store: SwarmStore,
    *,
    host: str = "127.0.0.1",
    port: int = 4177,
    default_worker: str | None = None,
    operator_name: str | None = None,
    operator_role: str | None = None,
    manager: SwarmManager | None = None,
    prompt_password_hash: str | None = None,
) -> ThreadingHTTPServer:
    prompt_password_spec = prompt_password_hash if prompt_password_hash is not None else load_prompt_password_spec()
    watch_state = _WatchState(
        store,
        default_worker=default_worker,
        operator_name=operator_name,
        operator_role=operator_role,
    )
    post_manager = manager

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _server_port(self) -> int:
            try:
                return int(self.server.server_address[1])
            except Exception:
                return 0

        @staticmethod
        def _parse_hostname_port(authority: str) -> tuple[str, int | None]:
            text = (authority or "").strip()
            if not text:
                return "", None
            port: int | None = None
            if text.startswith("["):
                close = text.find("]")
                if close < 0:
                    return "", None
                host = text[1:close]
                rest = text[close + 1 :]
                if rest.startswith(":"):
                    raw_port = rest[1:]
                    if not raw_port.isdigit():
                        return "", None
                    port = int(raw_port)
                elif rest:
                    return "", None
            elif text.count(":") == 1:
                host, raw_port = text.rsplit(":", 1)
                if not raw_port.isdigit():
                    return "", None
                port = int(raw_port)
            else:
                host = text
            return host.lower(), port

        def _guard_request(self, mutation: bool) -> bool:
            """Loopback Host allowlist (DNS-rebinding guard) + Origin check on mutations."""
            expected_port = self._server_port()
            host, host_port = self._parse_hostname_port(self.headers.get("Host") or "")
            loopback = host in {"127.0.0.1", "localhost", "::1"}
            if not loopback or (host_port is not None and expected_port and host_port != expected_port):
                self._send_json(403, {"error": "forbidden host"})
                return False
            if mutation:
                origin = self.headers.get("Origin")
                if origin is not None:
                    try:
                        origin_parsed = urlparse(origin)
                        origin_host = (origin_parsed.hostname or "").lower()
                        origin_port = origin_parsed.port
                    except ValueError:
                        self._send_json(403, {"error": "forbidden origin"})
                        return False
                    if origin_parsed.scheme not in {"http", "https"} or origin_host not in {"127.0.0.1", "localhost", "::1"} or (origin_port is not None and expected_port and origin_port != expected_port):
                        self._send_json(403, {"error": "forbidden origin"})
                        return False
                fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if fetch_site == "cross-site":
                    self._send_json(403, {"error": "forbidden origin"})
                    return False
            return True

        def _send_json(
            self, status: int, data: Any, *, head: bool = False, headers: dict[str, str] | None = None
        ) -> None:
            raw_body = json.dumps(data).encode("utf-8")
            use_gzip = len(raw_body) >= 1024 and _accepts_gzip(self.headers.get("Accept-Encoding"))
            body = gzip.compress(raw_body, compresslevel=6, mtime=0) if use_gzip else raw_body
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            for hname, hval in (headers or {}).items():
                self.send_header(str(hname), str(hval))
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if head:
                return
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_html(self, status: int, body: bytes, *, cache_control: str, head: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if head:
                return
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_text(self, status: int, body: bytes, *, cache_control: str, head: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if head:
                return
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _serve_index(self, *, head: bool = False) -> None:
            dist = _watch_ui_dist()
            index = dist / "index.html"
            try:
                if index.is_file():
                    body = index.read_bytes()
                    self._send_html(200, body, cache_control="no-store", head=head)
                    return
            except OSError:
                pass
            self._send_text(503, _BUILD_HINT_TEXT.encode("utf-8"), cache_control="no-store", head=head)

        def _serve_asset(self, route: str, *, head: bool = False) -> None:
            dist = _watch_ui_dist()
            assets_dir = (dist / "assets").resolve()
            rel = unquote(route[len("/assets/"):])
            if not rel or rel.endswith("/"):
                self._send_json(404, {"error": "Not found"}, head=head)
                return
            try:
                target = (assets_dir / rel).resolve()
            except (OSError, ValueError, RuntimeError):
                self._send_json(403, {"error": "forbidden path"}, head=head)
                return
            try:
                target.relative_to(assets_dir)
            except ValueError:
                self._send_json(403, {"error": "forbidden path"}, head=head)
                return
            try:
                if not target.is_file():
                    self._send_json(404, {"error": "Not found"}, head=head)
                    return
                st = target.stat()
            except OSError:
                self._send_json(404, {"error": "Not found"}, head=head)
                return
            mime = _asset_mime(target)
            compressible = target.suffix.lower() in _GZIP_ASSET_EXTS
            use_gzip = compressible and _accepts_gzip(self.headers.get("Accept-Encoding"))
            body: bytes | None = None
            if use_gzip:
                key = (str(target), int(st.st_mtime_ns), int(st.st_size))
                with _ASSET_GZIP_LOCK:
                    body = _ASSET_GZIP_CACHE.get(key)
            if body is None:
                try:
                    data = target.read_bytes()
                except OSError:
                    self._send_json(404, {"error": "Not found"}, head=head)
                    return
                body = _gzip_cached(target, data, st) if use_gzip else data
            try:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.send_header("X-Content-Type-Options", "nosniff")
                if compressible:
                    self.send_header("Vary", "Accept-Encoding")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if head:
                    return
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _serve_favicon(self, *, head: bool = False) -> None:
            fav = _watch_ui_dist() / "favicon.ico"
            if fav.is_file():
                try:
                    data = fav.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/x-icon")
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if not head:
                        self.wfile.write(data)
                    return
                except OSError:
                    pass
            self.send_response(204)
            self.end_headers()

        def _serve_attachment(self, att_id: str, *, head: bool = False) -> None:
            rec = _load_attachment_record(store, att_id)
            if rec is None:
                self._send_json(404, {"error": "Not found"}, head=head)
                return
            meta, _path, data = rec
            mime = str(meta.get("mediaType") or "application/octet-stream")
            ext = _ATTACHMENT_MIME_EXT.get(mime, "bin")
            try:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=31536000, immutable")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header(
                    "Content-Disposition",
                    f'inline; filename="attachment-{att_id}.{ext}"',
                )
                self.end_headers()
                if head:
                    return
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _handle_attachment_upload(self) -> None:
            raw_ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if raw_ctype not in _ATTACHMENT_MIME_EXT:
                self._send_json(
                    415,
                    {
                        "ok": False,
                        "error": "unsupported image media type",
                        "code": "unsupported_media_type",
                        "allowed": sorted(_ATTACHMENT_MIME_EXT),
                    },
                )
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                self._send_json(400, {"ok": False, "error": "image body required", "code": "invalid_request"})
                return
            if length > _ATTACHMENT_MAX_BYTES:
                self._send_json(
                    413,
                    {
                        "ok": False,
                        "error": f"image too large (max {_ATTACHMENT_MAX_BYTES} bytes)",
                        "code": "attachment_too_large",
                        "maxBytes": _ATTACHMENT_MAX_BYTES,
                    },
                )
                return
            try:
                data = self.rfile.read(length)
            except OSError:
                self._send_json(400, {"ok": False, "error": "could not read image body", "code": "invalid_request"})
                return
            if len(data) != length:
                self._send_json(400, {"ok": False, "error": "incomplete image body", "code": "invalid_request"})
                return
            detected = _sniff_image_mime(data)
            if detected is None:
                self._send_json(
                    415,
                    {
                        "ok": False,
                        "error": "body is not a valid PNG/JPEG/WebP/GIF image",
                        "code": "invalid_image",
                        "allowed": sorted(_ATTACHMENT_MIME_EXT),
                    },
                )
                return
            if detected != raw_ctype:
                self._send_json(
                    415,
                    {
                        "ok": False,
                        "error": "declared Content-Type does not match image bytes",
                        "code": "media_type_mismatch",
                        "declared": raw_ctype,
                        "detected": detected,
                    },
                )
                return
            qs = parse_qs(urlparse(self.path or "/").query)
            raw_header_name = self.headers.get("X-Attachment-Name") or self.headers.get("X-Filename")
            filename = (qs.get("filename") or [None])[0]
            if filename is None and raw_header_name:
                filename = unquote(raw_header_name)
            try:
                attachment = _store_attachment(store, data, detected, filename)
            except OSError:
                self._send_json(500, {"ok": False, "error": "could not store attachment", "code": "storage_error"})
                return
            self._send_json(
                200,
                {"ok": True, "attachment": attachment},
                headers={"Location": attachment["url"]},
            )

        def _sse_emit_bytes(self, chunk: bytes) -> bool:
            comp = getattr(self, "_sse_comp", None)
            if comp is not None:
                try:
                    chunk = comp.compress(chunk) + comp.flush(zlib.Z_SYNC_FLUSH)
                except zlib.error:
                    return False
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def _sse_write(self, event: str, data: Any) -> bool:
            chunk = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8")
            return self._sse_emit_bytes(chunk)

        def _sse_client_gone(self) -> bool:
            """Detect a closed SSE peer promptly instead of waiting for a ping."""
            try:
                readable, _, _ = select.select([self.connection], [], [], 0)
                if not readable:
                    return False
                data = self.connection.recv(1, socket.MSG_PEEK)
                return data == b""
            except (OSError, ValueError):
                return True

        def _handle_stream(self, qs: dict[str, list[str]]) -> None:
            swarm_id = (qs.get("swarm") or qs.get("id") or [None])[0] or watch_state.get_active_swarm_id() or ""
            worker = (qs.get("worker") or [""])[0]
            skip_snapshot = str((qs.get("snapshot") or [""])[0]).strip().lower() in {"0", "false", "no", "off"}
            events_only_raw = (qs.get("events_only") or qs.get("worker_only") or [""])[0]
            events_only = str(events_only_raw).strip().lower() in {"1", "true", "yes", "on"}
            if events_only:
                # Worker-only stream used by split-stream clients: never send
                # board snapshot/posts/meta and do not poll swarm JSON at all.
                skip_snapshot = True
            raw_limit = (qs.get("limit") or [""])[0]
            if raw_limit == "":
                # Worker-only snapshot=0 reconnects are frequent (worker clicks):
                # keep the initial event tail compact unless the client asks
                # for more via ?limit=N.  Full-snapshot streams keep 180.
                limit = 50 if skip_snapshot else 180
            else:
                try:
                    limit = max(20, min(300, int(raw_limit)))
                except ValueError:
                    limit = 180

            if not swarm_id:
                swarm_id = "empty"
            elif not is_safe_id(swarm_id):
                self._send_json(400, {"error": "Invalid swarm id"})
                return

            has_worker = bool(worker and is_safe_id(worker))
            swarm_file = store.swarm_path(swarm_id)
            log_file = (store.logs_dir / swarm_id / f"{worker}.jsonl") if has_worker else None

            sse_gzip = _accepts_gzip(self.headers.get("Accept-Encoding"))
            self._sse_comp = (
                zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if sse_gzip else None
            )
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            if sse_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()

            last_sig: tuple[int, int] = (0, 0)
            last_head_seq = 0
            last_meta_json = ""
            last_log_offset = 0

            # Stat before loading: if a write lands between load and the old
            # post-load stat, last_sig would point at the newer file while the
            # loaded snapshot/headSeq is older, permanently hiding that post.
            # Keeping the pre-load sig guarantees the next poll re-checks.
            initial = None
            if not events_only:
                try:
                    st = swarm_file.stat()
                    last_sig = (st.st_mtime_ns, st.st_size)
                except OSError:
                    pass
                initial = watch_state.get_swarm(swarm_id)
            if initial:
                last_head_seq = int(initial["headSeq"])
                last_meta_json = _meta_signature(
                    {
                        "workers": initial["workers"],
                        "channels": initial["channels"],
                        "resources": initial["resources"],
                        "activity": initial.get("activity") or [],
                        "timers": initial.get("timers") or [],
                        "title": initial["title"],
                        "headSeq": initial["headSeq"],
                    }
                )
                if not skip_snapshot:
                    if not self._sse_write("snapshot", initial):
                        return
            else:
                empty_snap = {
                    "id": swarm_id,
                    "title": swarm_id,
                    "headSeq": 0,
                    "channels": [],
                    "resources": list_resources(create_resource_state()),
                    "activity": [],
                    "timers": [],
                    "posts": [],
                    "workers": [],
                }
                if not skip_snapshot:
                    if not self._sse_write("snapshot", empty_snap):
                        return

            # Drop the parsed board payload as soon as it has been seeded/sent;
            # otherwise it stays alive in this generator frame for the whole
            # lifetime of every SSE connection (multi-MB RSS per idle stream).
            initial = None

            if log_file is not None:
                init_events, last_log_offset = watch_state.read_jsonl_tail(log_file, limit)
                sent_init = self._sse_write("worker_init", {"worker": worker, "events": init_events})
                init_events = []
                if not sent_init:
                    return

            last_ping = time.monotonic()
            poll_s = 0.12 if events_only else 0.25
            while True:
                time.sleep(poll_s)
                if self._sse_client_gone():
                    return
                # Check swarm JSON updates (skipped for events_only worker streams)
                if events_only:
                    cur_sig = last_sig
                else:
                    try:
                        st = swarm_file.stat()
                        cur_sig = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        cur_sig = (0, 0)
                if not events_only and cur_sig != last_sig:
                    last_sig = cur_sig
                    snap = watch_state.get_swarm(swarm_id)
                    if snap:
                        cur_head = int(snap["headSeq"])
                        meta_obj = {
                            "workers": snap["workers"],
                            "channels": snap["channels"],
                            "resources": snap["resources"],
                            "activity": snap.get("activity") or [],
                            "timers": snap.get("timers") or [],
                            "title": snap["title"],
                            "headSeq": cur_head,
                        }
                        meta_json = _meta_signature(meta_obj)
                        sent_reset_snapshot = False
                        if cur_head < last_head_seq:
                            # Board reset/rewind (headSeq regressed): reset the
                            # cursor and re-send full state so posts are never
                            # silently swallowed by a high watermark.
                            last_head_seq = 0
                            last_meta_json = ""
                            if skip_snapshot:
                                if not self._sse_write(
                                    "posts", {"headSeq": cur_head, "posts": snap["posts"]}
                                ):
                                    return
                            else:
                                if not self._sse_write("snapshot", snap):
                                    return
                                sent_reset_snapshot = True
                            last_head_seq = cur_head
                        else:
                            new_posts = [
                                p for p in snap["posts"] if int(p.get("seq", 0)) > last_head_seq
                            ]
                            if new_posts:
                                last_head_seq = cur_head
                                if not self._sse_write(
                                    "posts", {"headSeq": cur_head, "posts": new_posts}
                                ):
                                    return
                        if meta_json != last_meta_json:
                            last_meta_json = meta_json
                            # A reset snapshot already carries full meta state;
                            # only send a separate meta frame on delta paths.
                            if not sent_reset_snapshot:
                                if not self._sse_write("meta", meta_obj):
                                    return
                        # Release parsed snapshot/delta locals before sleeping so
                        # idle streams keep only their cursor bytes, not the board.
                        snap = None
                        meta_obj = None
                        new_posts = []

                # Check worker JSONL updates
                if log_file is not None:
                    reset, events, new_offset = watch_state.read_jsonl_delta(log_file, last_log_offset)
                    last_log_offset = new_offset
                    if reset:
                        sent_delta = self._sse_write("worker_init", {"worker": worker, "events": events})
                    elif events:
                        sent_delta = self._sse_write("worker_events", {"worker": worker, "events": events})
                    else:
                        sent_delta = True
                    events = []
                    if not sent_delta:
                        return

                if time.monotonic() - last_ping >= 15.0:
                    last_ping = time.monotonic()
                    if not self._sse_emit_bytes(b": ping\n\n"):
                        return

        def _read_json_body(self, *, max_bytes: int) -> dict[str, Any] | None:
            if self.headers.get("Transfer-Encoding"):
                self._send_json(400, {"error": "Transfer-Encoding is not supported; send Content-Length"})
                return None
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_json(400, {"error": "Content-Length required"})
                return None
            try:
                length = int(str(raw_len).strip())
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid Content-Length"})
                return None
            if length <= 0:
                self._send_json(400, {"error": "Invalid request body"})
                return None
            if length > max_bytes:
                self._send_json(400, {"error": f"Request body too large (max {max_bytes} bytes)"})
                return None
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Invalid JSON body"})
                return None
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON object expected"})
                return None
            return payload

        def _models_preflight(self) -> bool:
            ctype = str(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"error": "Content-Type application/json required"})
                return False
            if str(self.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
                self._send_json(403, {"error": "cross-site request forbidden"})
                return False
            return True

        def _models_errors(
            self,
            errors: list[dict[str, Any]],
            *,
            providers: Iterable[str] = (),
            models: Iterable[str] = (),
            workers: Iterable[str] = (),
        ) -> None:
            enriched = _enrich_model_errors(errors, providers=providers, models=models, workers=workers)
            try:
                from swarm.models import field_error_hint as _shared_hint, next_steps_for_error as _shared_next
            except Exception:
                _shared_hint = None
                _shared_next = None
            for item in enriched:
                if not item.get("hint"):
                    if _shared_hint is not None:
                        try:
                            item["hint"] = _shared_hint(str(item.get("path") or ""), str(item.get("message") or ""), str(item.get("code") or "") or None)
                        except Exception:
                            item["hint"] = str(item.get("suggestion") or item.get("message") or "Fix this field.")
                    else:
                        item["hint"] = str(item.get("suggestion") or item.get("message") or "Fix this field.")
            summary = "validation failed"
            if enriched:
                path0 = str(enriched[0].get("path") or "")
                summary = f"{path0}: {enriched[0].get('message')}" if path0 else str(enriched[0].get("message") or summary)
            next_steps = []
            if _shared_next is not None:
                try:
                    next_steps = _shared_next(str(enriched[0].get("code") or enriched[0].get("message") or ""))
                except Exception:
                    next_steps = []
            if not next_steps:
                next_steps = [f"Inspect schema/examples: `{_MODELS_DOCS}`."]
            self._send_json(400, {
                "ok": False,
                "error": summary,
                "hint": _models_errors_hint(enriched),
                "docs": _MODELS_DOCS,
                "fieldErrors": enriched,
                "nextSteps": next_steps,
            })

        def _handle_models_validate(self, payload: dict[str, Any], mgr: Any | None) -> None:
            """Dry-run validation; never mutates/touches the overlay file."""
            current_inspect = _overlay_inspect(store)
            current = current_inspect.get("overlay") or {"version": 1, "defaultModel": None, "providers": {}}
            errors: list[dict[str, Any]] = []
            warnings: list[dict[str, Any]] = []
            if "action" in payload:
                action = str(payload.get("action") or "").strip()
                if action != "validate":
                    self._models_errors([{"path": "action", "code": "bad_action", "message": "action must be validate for this endpoint", "allowed": ["validate"]}])
                    return
                allowed_keys = {"action", "providers", "defaultModel", "version"}
            else:
                allowed_keys = {"providers", "defaultModel", "version"}
            for key in payload:
                if key not in allowed_keys:
                    errors.append({"path": str(key), "code": "unknown_field", "message": "unsupported field"})
            if errors:
                self._models_errors(errors)
                return
            if "providers" not in payload:
                self._models_errors([{"path": "providers", "code": "missing_field", "message": "providers is required"}])
                return
            providers, default_model, errors = _validate_overlay_document({
                "version": payload.get("version", _PROVIDER_OVERLAY_VERSION),
                "providers": payload.get("providers"),
                "defaultModel": payload.get("defaultModel"),
            })
            if not errors and default_model is not None:
                overlay_doc = {"version": _PROVIDER_OVERLAY_VERSION, "defaultModel": default_model, "providers": providers}
                preview = _build_models_payload(store, watch_state, mgr, overlay_override=overlay_doc)
                matched = next((m for m in preview.get("models") or [] if isinstance(m, dict) and m.get("provider") == default_model.get("provider") and m.get("model") == default_model.get("model")), None)
                if matched is None:
                    errors.append({"path": "defaultModel.model", "code": "unknown_model", "message": "unknown default model in merged catalog"})
                else:
                    dm_effort = default_model.get("reasoningEffort")
                    dm_efforts = [str(e) for e in (matched.get("efforts") or [])]
                    if dm_effort and dm_efforts and dm_effort not in dm_efforts:
                        errors.append({"path": "defaultModel.reasoningEffort", "code": "bad_effort", "message": "unsupported reasoning effort for default model", "allowed": dm_efforts})
            if errors:
                enriched = _enrich_model_errors(errors)
                summary = "validation failed"
                if enriched:
                    path0 = str(enriched[0].get("path") or "")
                    summary = f"{path0}: {enriched[0].get('message')}" if path0 else str(enriched[0].get("message") or summary)
                for item in enriched:
                    if not item.get("hint"):
                        item["hint"] = str(item.get("suggestion") or item.get("message") or "Fix this field.")
                self._send_json(400, {
                    "ok": False,
                    "valid": False,
                    "error": summary,
                    "hint": _models_errors_hint(enriched),
                    "docs": _MODELS_DOCS,
                    "fieldErrors": enriched,
                    "warnings": warnings,
                    "nextSteps": [f"Inspect schema/examples: `{_MODELS_DOCS}`."],
                })
                return
            overlay_doc = {"version": _PROVIDER_OVERLAY_VERSION, "defaultModel": default_model, "providers": providers}
            catalog = _build_models_payload(store, watch_state, mgr, overlay_override=overlay_doc)
            warnings = _models_warnings(store, mgr, overlay_doc, catalog)
            model_count = sum(len(cfg.get("models") or []) for cfg in providers.values())
            self._send_json(200, {
                "ok": True,
                "valid": True,
                "normalized": overlay_doc,
                "providerCount": len(providers),
                "modelCount": model_count,
                "defaultModel": default_model,
                "fieldErrors": [],
                "warnings": warnings,
                "diff": _overlay_diff(current, overlay_doc),
                "hint": "Request is valid; POST /api/models/config with the same body (and optional If-Match) to apply.",
                "docs": _MODELS_DOCS,
            })

        def _handle_models_post(self, route: str) -> None:
            if not self._models_preflight():
                return
            payload = self._read_json_body(max_bytes=_MODELS_BODY_LIMIT)
            if payload is None:
                return
            try:
                mgr = _resolve_models_manager(store, post_manager)
            except Exception:
                mgr = None
            if route == "/api/models/validate":
                self._handle_models_validate(payload, mgr)
                return
            if route == "/api/models/config":
                action = str(payload.get("action") or "").strip()
                if action not in {"save", "delete_provider", "reset", "upsert_provider"}:
                    self._models_errors([{"path": "action", "code": "bad_action", "message": "action must be save, upsert_provider, delete_provider, or reset", "allowed": ["save", "upsert_provider", "delete_provider", "reset"]}])
                    return
                allowed_keys = {
                    "save": {"action", "providers", "defaultModel"},
                    "upsert_provider": {"action", "provider", "config"},
                    "delete_provider": {"action", "provider"},
                    "reset": {"action"},
                }[action]
                errors = [
                    {"path": str(k), "message": "unsupported field"}
                    for k in payload
                    if k not in allowed_keys
                ]
                if errors:
                    self._models_errors(errors)
                    return
                try:
                    if action == "save":
                        if "providers" not in payload:
                            self._models_errors([{"path": "providers", "message": "providers is required for save"}])
                            return
                        raw_doc = {
                            "version": _PROVIDER_OVERLAY_VERSION,
                            "providers": payload.get("providers"),
                            "defaultModel": payload.get("defaultModel"),
                        }
                        providers, default_model, errors = _validate_overlay_document(raw_doc)
                        if errors:
                            self._models_errors(errors)
                            return
                        overlay_doc = {
                            "version": _PROVIDER_OVERLAY_VERSION,
                            "defaultModel": default_model,
                            "providers": providers,
                        }
                        if default_model is not None:
                            preview = _build_models_payload(store, watch_state, mgr, overlay_override=overlay_doc)
                            matched_default = next(
                                (
                                    m for m in preview.get("models") or []
                                    if isinstance(m, dict)
                                    and m.get("provider") == default_model.get("provider")
                                    and m.get("model") == default_model.get("model")
                                ),
                                None,
                            )
                            if matched_default is None:
                                self._models_errors([
                                    {"path": "defaultModel.model", "message": "unknown default model in merged catalog"}
                                ])
                                return
                            dm_effort = default_model.get("reasoningEffort")
                            dm_efforts = [str(e) for e in (matched_default.get("efforts") or [])]
                            if dm_effort and dm_efforts and dm_effort not in dm_efforts:
                                self._models_errors([
                                    {"path": "defaultModel.reasoningEffort", "message": "unsupported reasoning effort for default model"}
                                ])
                                return
                        with store.locked():
                            cur_rev = _overlay_revision(store)
                            if _revision_mismatch(self.headers, cur_rev) is not None:
                                self._send_json(409, {"ok": False, "error": "overlay changed", "code": "revision_conflict", "revision": cur_rev, "hint": "Re-fetch GET /api/models and retry", "docs": _MODELS_DOCS, "fieldErrors": [{"path": "", "code": "revision_conflict", "message": "overlay changed", "hint": "Re-fetch GET /api/models and retry"}]})
                                return
                            prev_overlay = _load_overlay_document(store)
                            path = _write_overlay_document(store, providers, default_model)
                        hosts = []
                        for cfg in providers.values():
                            if isinstance(cfg, dict) and cfg.get("baseURL"):
                                try:
                                    hosts.append(urlsplit(str(cfg["baseURL"])).hostname or "")
                                except Exception:
                                    pass
                        _audit_models_event(
                            "save",
                            provider_ids=list(providers.keys()),
                            model_id=(default_model or {}).get("model"),
                            base_url_hosts=hosts,
                        )
                        catalog = _build_models_payload(store, watch_state, mgr)
                        revision = _overlay_revision(store)
                        catalog["revision"] = revision
                        model_count = sum(len(cfg.get("models") or []) for cfg in providers.values())
                        save_doc = {"version": 1, "defaultModel": default_model, "providers": providers}
                        warn = _save_replace_warnings(prev_overlay, save_doc) + _models_warnings(store, mgr, save_doc, catalog)
                        resp = {
                            "ok": True,
                            "action": "save",
                            "providerCount": len(providers),
                            "modelCount": model_count,
                            "catalog": catalog,
                            "revision": revision,
                        }
                        if warn:
                            resp["warnings"] = warn
                        self._send_json(200, resp, headers={"ETag": f'"{revision}"', "X-Overlay-Revision": revision})
                        return
                    if action == "upsert_provider":
                        provider = str(payload.get("provider") or "").strip()
                        cfg = payload.get("config")
                        if not _PROVIDER_NAME_RE.match(provider) or ".." in provider:
                            self._models_errors([{"path": "provider", "code": "invalid_id", "message": "invalid provider id"}])
                            return
                        if not isinstance(cfg, dict):
                            self._models_errors([{"path": "config", "code": "invalid_type", "message": "must be an object"}])
                            return
                        with store.locked():
                            cur_rev = _overlay_revision(store)
                            if _revision_mismatch(self.headers, cur_rev) is not None:
                                self._send_json(409, {"ok": False, "error": "overlay changed", "code": "revision_conflict", "revision": cur_rev, "hint": "Re-fetch GET /api/models and retry", "docs": _MODELS_DOCS, "fieldErrors": [{"path": "", "code": "revision_conflict", "message": "overlay changed", "hint": "Re-fetch GET /api/models and retry"}]})
                                return
                            inspected = _overlay_inspect(store)
                            if not inspected.get("valid"):
                                errs = inspected.get("errors") or []
                                self._send_json(400, {"ok": False, "error": "overlay invalid", "code": "overlay_invalid", "hint": "Existing overlay is invalid; repair with full save/apply or reset first", "docs": _MODELS_DOCS, "fieldErrors": [{"path": "overlay", "code": "overlay_invalid", "message": "existing overlay is invalid", "hint": "Existing overlay is invalid; repair with full save/apply or reset first"}], "overlay": {"valid": False, "errors": errs}})
                                return
                            doc = inspected.get("overlay") or _load_overlay_document(store)
                            providers = dict(doc.get("providers") or {})
                            default_model = doc.get("defaultModel")
                            providers[provider] = cfg
                            raw_doc = {"version": _PROVIDER_OVERLAY_VERSION, "providers": providers, "defaultModel": default_model}
                            providers, default_model, errors = _validate_overlay_document(raw_doc)
                            if errors:
                                self._models_errors(errors)
                                return
                            if default_model is not None:
                                preview = _build_models_payload(store, watch_state, mgr, overlay_override={"version": 1, "providers": providers, "defaultModel": default_model})
                                matched = next((m for m in preview.get("models") or [] if isinstance(m, dict) and m.get("provider") == default_model.get("provider") and m.get("model") == default_model.get("model")), None)
                                if matched is None:
                                    self._models_errors([{"path": "defaultModel.model", "code": "unknown_model", "message": "unknown default model in merged catalog"}])
                                    return
                            upsert_doc = {"version": 1, "providers": providers, "defaultModel": default_model}
                            path = _write_overlay_document(store, providers, default_model)
                        _audit_models_event("upsert_provider", provider_ids=[provider], base_url_hosts=[urlsplit(str(cfg.get("baseURL") or "")).hostname or ""] if cfg.get("baseURL") else [])
                        catalog = _build_models_payload(store, watch_state, mgr)
                        revision = _overlay_revision(store)
                        catalog["revision"] = revision
                        model_count = sum(len(c.get("models") or []) for c in providers.values())
                        warn = _models_warnings(store, mgr, upsert_doc, catalog)
                        resp = {"ok": True, "action": "upsert_provider", "providerCount": len(providers), "modelCount": model_count, "catalog": catalog, "revision": revision}
                        if warn:
                            resp["warnings"] = warn
                        self._send_json(200, resp, headers={"ETag": f'"{revision}"', "X-Overlay-Revision": revision})
                        return
                    if action == "delete_provider":
                        provider = str(payload.get("provider") or "").strip()
                        if not _PROVIDER_NAME_RE.match(provider) or ".." in provider:
                            self._models_errors([{"path": "provider", "message": "invalid provider id"}])
                            return
                        with store.locked():
                            cur_rev = _overlay_revision(store)
                            if _revision_mismatch(self.headers, cur_rev) is not None:
                                self._send_json(409, {"ok": False, "error": "overlay changed", "code": "revision_conflict", "revision": cur_rev, "hint": "Re-fetch GET /api/models and retry", "docs": _MODELS_DOCS, "fieldErrors": [{"path": "", "code": "revision_conflict", "message": "overlay changed", "hint": "Re-fetch GET /api/models and retry"}]})
                                return
                            inspected = _overlay_inspect(store)
                            if not inspected.get("valid"):
                                errs = inspected.get("errors") or []
                                self._send_json(400, {"ok": False, "error": "overlay invalid", "code": "overlay_invalid", "hint": "Existing overlay is invalid; repair with full save/apply or reset first", "docs": _MODELS_DOCS, "fieldErrors": [{"path": "overlay", "code": "overlay_invalid", "message": "existing overlay is invalid", "hint": "Existing overlay is invalid; repair with full save/apply or reset first"}], "overlay": {"valid": False, "errors": errs}})
                                return
                            doc = inspected.get("overlay") or _load_overlay_document(store)
                            providers = dict(doc.get("providers") or {})
                            default_model = doc.get("defaultModel")
                            providers.pop(provider, None)
                            if isinstance(default_model, dict) and default_model.get("provider") == provider:
                                default_model = None
                            _write_overlay_document(store, providers, default_model if isinstance(default_model, dict) else None)
                        _audit_models_event("delete_provider", provider_ids=[provider])
                        catalog = _build_models_payload(store, watch_state, mgr)
                        revision = _overlay_revision(store)
                        catalog["revision"] = revision
                        model_count = sum(len(cfg.get("models") or []) for cfg in providers.values())
                        warn = _models_warnings(store, mgr, {"version": 1, "defaultModel": default_model if isinstance(default_model, dict) else None, "providers": providers}, catalog)
                        resp = {
                            "ok": True,
                            "action": "delete_provider",
                            "providerCount": len(providers),
                            "modelCount": model_count,
                            "catalog": catalog,
                            "revision": revision,
                        }
                        if warn:
                            resp["warnings"] = warn
                        self._send_json(200, resp, headers={"ETag": f'"{revision}"', "X-Overlay-Revision": revision})
                        return
                    # reset: delete overlay file without creating a new one
                    with store.locked():
                        cur_rev = _overlay_revision(store)
                        if _revision_mismatch(self.headers, cur_rev) is not None:
                            self._send_json(409, {"ok": False, "error": "overlay changed", "code": "revision_conflict", "revision": cur_rev, "hint": "Re-fetch GET /api/models and retry", "docs": _MODELS_DOCS, "fieldErrors": [{"path": "", "code": "revision_conflict", "message": "overlay changed", "hint": "Re-fetch GET /api/models and retry"}]})
                            return
                        try:
                            _provider_overlay_path(store).unlink()
                        except FileNotFoundError:
                            pass
                    _audit_models_event("reset")
                    catalog = _build_models_payload(store, watch_state, mgr)
                    revision = _overlay_revision(store)
                    catalog["revision"] = revision
                    self._send_json(200, {
                        "ok": True,
                        "action": "reset",
                        "providerCount": 0,
                        "modelCount": 0,
                        "catalog": catalog,
                        "revision": revision,
                    }, headers={"ETag": f'"{revision}"', "X-Overlay-Revision": revision})
                    return
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"Could not save provider config: {type(exc).__name__}"})
                    return

            # /api/models/switch
            errors = [
                {"path": str(k), "message": "unsupported field"}
                for k in payload
                if k not in {"selector", "model"}
            ]
            if errors:
                self._models_errors(errors)
                return
            selector = payload.get("selector")
            spec = payload.get("model")
            if not isinstance(selector, str) or not selector.strip():
                self._models_errors([{"path": "selector", "message": "selector is required"}])
                return
            if not isinstance(spec, str) or not spec.strip():
                self._models_errors([{"path": "model", "message": "model is required"}])
                return
            selector = selector.strip()
            spec = spec.strip()
            try:
                from swarm.models import parse_model_spec, write_model_patch
            except Exception:
                self._send_json(500, {"error": "models module unavailable"})
                return
            try:
                parsed = parse_model_spec(spec)
            except ValueError:
                parsed = None
            if not parsed:
                self._models_errors([{"path": "model", "message": "invalid model spec (expected provider/model[:effort])"}])
                return
            try:
                catalog = _build_models_payload(store, watch_state, mgr)
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"Could not load model catalog: {type(exc).__name__}"})
                return
            match = next(
                (
                    m for m in catalog.get("models") or []
                    if isinstance(m, dict) and m.get("provider") == parsed.get("provider") and m.get("model") == parsed.get("model")
                ),
                None,
            )
            if match is None:
                self._models_errors([{
                    "path": "model", "code": "unknown_model",
                    "message": f"unknown model: {parsed.get('provider')}/{parsed.get('model')}",
                    "candidate": f"{parsed.get('provider')}/{parsed.get('model')}",
                }], providers=[p.get("id") for p in catalog.get("providers") or [] if isinstance(p, dict)], models=[m.get("id") for m in catalog.get("models") or [] if isinstance(m, dict)], workers=[w.get("name") for w in catalog.get("workers") or [] if isinstance(w, dict)])
                return
            effort = parsed.get("reasoningEffort")
            efforts = [str(e) for e in (match.get("efforts") or [])]
            if effort and efforts and effort not in efforts:
                self._models_errors([{"path": "model", "code": "bad_effort", "message": "unsupported reasoning effort for model", "allowed": efforts}])
                return
            workers_by_name = {w.get("name"): w for w in catalog.get("workers") or [] if isinstance(w, dict) and w.get("name")}
            if selector == "all" or selector == "*":
                targets = [str(w.get("name")) for w in catalog.get("workers") or [] if isinstance(w, dict) and w.get("state") != "killed"]
                if not targets:
                    self._models_errors([{"path": "selector", "message": "no eligible workers for selector all"}])
                    return
            else:
                targets = [x.strip() for x in selector.split(",") if x.strip()]
                if not targets:
                    self._models_errors([{"path": "selector", "message": "selector is required"}])
                    return
                seen: set[str] = set()
                targets = [x for x in targets if not (x in seen or seen.add(x))]
                for target in targets:
                    w = workers_by_name.get(target)
                    if w is None:
                        self._models_errors([{"path": "selector", "code": "unknown_worker", "message": f'Unknown worker "{target}"', "candidate": target}], workers=list(workers_by_name))
                        return
                    if w.get("state") == "killed":
                        self._models_errors([{"path": "selector", "code": "worker_killed", "message": f'Worker "{target}" is killed', "allowed": [n for n, ww in workers_by_name.items() if ww.get("state") != "killed"]}])
                        return
            if mgr is None:
                self._send_json(500, {"error": "swarm manager unavailable"})
                return
            swarm_id = mgr.active_swarm_id
            default_provider = (catalog.get("defaultModel") or {}).get("provider") or "opencode-go"
            dsh_home = getattr(mgr, "dsh_home", None)
            try:
                with tempfile.TemporaryDirectory(prefix="swarm-models-switch-") as tmp_dir:
                    # Provide the overlay providers to write_model_patch via a
                    # temp overlay path (providers-only projection keeps the
                    # patch builder compatible regardless of defaultModel merge).
                    staged_overlay = _load_overlay_document(store)
                    staged_overlay_path = Path(tmp_dir) / "provider_models.json"
                    staged_overlay_path.write_text(
                        json.dumps({"version": 1, "providers": staged_overlay.get("providers") or {}}),
                        encoding="utf-8",
                    )
                    staged: dict[str, tuple[bytes, dict[str, Any]]] = {}
                    for target in targets:
                        res = write_model_patch(
                            tmp_dir,
                            swarm_id,
                            target,
                            spec,
                            default_provider=default_provider,
                            dsh_home=dsh_home,
                            board_home=store.home_dir,
                            overlay_path=staged_overlay_path,
                        )
                        if not res or not res.get("patchPath"):
                            raise RuntimeError("model patch generation failed")
                        staged[target] = (Path(res["patchPath"]).read_bytes(), res.get("resolved") or parsed)
                    switched: list[dict[str, str]] = []
                    with store.locked():
                        swarm = store.load_swarm(swarm_id, normalize=False)
                        if not swarm:
                            raise RuntimeError("swarm unavailable")
                        workers = swarm.get("workers") or {}
                        for target in targets:
                            w = workers.get(target)
                            if not isinstance(w, dict) or w.get("state") == "killed":
                                raise ValueError(f'Worker "{target}" unavailable')
                        patches_dir = store.patches_dir
                        patches_dir.mkdir(parents=True, exist_ok=True)
                        backups: dict[Path, bytes | None] = {}
                        new_files: dict[str, tuple[Path, str]] = {}
                        replaced: list[Path] = []
                        try:
                            for target, (data, _resolved) in staged.items():
                                final_path = patches_dir / f"{swarm_id}-{target}.patch.yml"
                                backups[final_path] = final_path.read_bytes() if final_path.exists() else None
                                fd, tmp_name = tempfile.mkstemp(prefix=".model-patch-", suffix=".tmp", dir=str(patches_dir))
                                with os.fdopen(fd, "wb") as fh:
                                    fh.write(data)
                                    fh.flush()
                                    os.fsync(fh.fileno())
                                new_files[target] = (final_path, tmp_name)
                            for target, (final_path, tmp_name) in new_files.items():
                                os.replace(tmp_name, final_path)
                                replaced.append(final_path)
                            for target in targets:
                                w = workers[target]
                                w["model"] = spec
                                w["patchPath"] = str(new_files[target][0])
                            store.save_swarm(swarm)
                        except Exception:
                            for final_path in replaced:
                                old = backups.get(final_path)
                                try:
                                    if old is None:
                                        final_path.unlink()
                                    else:
                                        final_path.write_bytes(old)
                                except OSError:
                                    pass
                            for _final_path, tmp_name in new_files.values():
                                try:
                                    if os.path.exists(tmp_name):
                                        os.unlink(tmp_name)
                                except OSError:
                                    pass
                            raise
                        switched = [{"name": t, "model": spec} for t in targets]
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"Could not switch model: {type(exc).__name__}"})
                return
            _audit_models_event("switch", model_id=f"{parsed.get('provider')}/{parsed.get('model')}", workers=targets)
            resp = {"ok": True, "switched": switched, "resumed": []}
            working_targets = [
                t for t in targets
                if isinstance(workers_by_name.get(t), dict) and workers_by_name[t].get("state") == "working"
            ]
            if working_targets:
                resp["warnings"] = [{
                    "code": "worker_busy_next_turn",
                    "path": "selector",
                    "message": f"Worker(s) {', '.join(working_targets)} are currently working; the new model takes effect on their next turn.",
                }]
            self._send_json(200, resp)

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=True):
                return
            parsed = urlparse(self.path or "/")
            if parsed.path == "/api/attachments":
                self._handle_attachment_upload()
                return
            if parsed.path in {"/api/models/config", "/api/models/switch", "/api/models/validate"}:
                self._handle_models_post(parsed.path)
                return
            if parsed.path not in {"/api/post", "/api/say"}:
                self._send_json(404, {"error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0 or length > 64_000:
                self._send_json(400, {"error": "Invalid request body"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON object expected"})
                return
            raw_attachments = payload.get("attachments")
            attachments: list[dict[str, Any]] = []
            if raw_attachments is not None:
                if not isinstance(raw_attachments, list):
                    self._send_json(400, {"ok": False, "error": "attachments must be a list", "code": "invalid_request"})
                    return
                if len(raw_attachments) > _ATTACHMENT_MAX_PER_POST:
                    self._send_json(
                        400,
                        {
                            "ok": False,
                            "error": f"too many attachments (max {_ATTACHMENT_MAX_PER_POST})",
                            "code": "too_many_attachments",
                            "max": _ATTACHMENT_MAX_PER_POST,
                        },
                    )
                    return
                seen_att_ids: set[str] = set()
                total_att_bytes = 0
                for item in raw_attachments:
                    if isinstance(item, str):
                        raw_id = item
                        requested_filename = None
                    elif isinstance(item, dict):
                        raw_id = item.get("id")
                        requested_filename = item.get("filename")
                    else:
                        raw_id = None
                        requested_filename = None
                    att_id = str(raw_id or "").strip()
                    if not _ATTACHMENT_ID_RE.match(att_id):
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": "unknown attachment id",
                                "code": "unknown_attachment",
                                "id": att_id[:80],
                            },
                        )
                        return
                    if att_id in seen_att_ids:
                        continue
                    rec = _load_attachment_record(store, att_id)
                    if rec is None:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": "unknown attachment id",
                                "code": "unknown_attachment",
                                "id": att_id,
                            },
                        )
                        return
                    meta = dict(rec[0])
                    if requested_filename:
                        meta["filename"] = _sanitize_attachment_filename(
                            requested_filename,
                            fallback_ext=_ATTACHMENT_MIME_EXT.get(str(meta.get("mediaType") or ""), "bin"),
                        )
                    attachments.append(meta)
                    seen_att_ids.add(att_id)
                    total_att_bytes += int(meta.get("size") or 0)
                    if total_att_bytes > _ATTACHMENT_MAX_TOTAL_BYTES:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": (
                                    f"attachments exceed total size cap "
                                    f"({_ATTACHMENT_MAX_TOTAL_BYTES} bytes)"
                                ),
                                "code": "total_too_large",
                                "maxTotalBytes": _ATTACHMENT_MAX_TOTAL_BYTES,
                            },
                        )
                        return
            text = str(payload.get("text") or "").strip()
            if not text:
                self._send_json(400, {"error": "Message text is required"})
                return
            if len(text) > 4000:
                self._send_json(400, {"error": "Message too long (max 4000 chars)"})
                return
            # Explicit room-improvement trigger: only a message that starts with
            # the operator command `/room-update <request>` becomes a room-update
            # task. It posts as `@<current room lead> [room-update] <request>`
            # (operator author) so the room lead is woken and the crew can
            # collaborate visibly. Normal chat, @mentions, or the word
            # "room-update" mid-sentence never trigger.
            room_update = re.match(r"^/room-update(?:\s+(.*))?$", text, flags=re.IGNORECASE | re.DOTALL)
            room_update_request: str | None = None
            if room_update:
                request = (room_update.group(1) or "").strip()
                if not request:
                    self._send_json(400, {"error": "Usage: /room-update <request>"})
                    return
                room_update_request = request
            channel = str(payload.get("channel") or "").strip() or DEFAULT_CHANNEL
            sid = str(payload.get("swarm") or payload.get("swarmId") or "").strip()
            if sid and not is_safe_id(sid):
                self._send_json(400, {"error": "Invalid swarm id"})
                return
            try:
                mgr = post_manager
                if mgr is None:
                    mgr = SwarmManager(store, swarm_id=sid or None, create_if_missing=False)
                if room_update_request is not None:
                    # Target the current room lead by role so swapping the
                    # coordinator does not break the operator's trigger.
                    lead_name = None
                    for member in mgr.status().get("members", []):
                        role = str(member.get("role") or "").lower()
                        if member.get("state") != "killed" and (
                            "room lead" in role or "co-coordinator" in role or "coordinator" in role
                        ):
                            lead_name = member.get("name")
                            break
                    target = lead_name or "orion"
                    text = f"@{target} [room-update] {room_update_request}"
                res = mgr.post_message(
                    text=text,
                    from_name=watch_state.operator_name,
                    channel=channel,
                    hop=0,
                    attachments=attachments or None,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "from": watch_state.operator_name,
                    "operator": watch_state.operator(),
                    "post": res.get("post"),
                    "woken": res.get("woken") or [],
                    "queued": res.get("queued") or [],
                },
            )

        def do_PUT(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=True):
                return
            self._send_json(405, {"error": "Method not allowed"})

        def do_PATCH(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=True):
                return
            self._send_json(405, {"error": "Method not allowed"})

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=True):
                return
            self._send_json(405, {"error": "Method not allowed"})

        def do_HEAD(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=False):
                return
            parsed = urlparse(self.path or "/")
            route = parsed.path
            if route in {"/", "/index.html"}:
                self._serve_index(head=True)
                return
            if route == "/assets/" or route.startswith("/assets/"):
                self._serve_asset(route, head=True)
                return
            if route == "/favicon.ico":
                self._serve_favicon(head=True)
                return
            if route.startswith("/api/attachments/"):
                self._serve_attachment(unquote(route[len("/api/attachments/"):]), head=True)
                return
            if route == "/api/health":
                self._send_json(200, {"ok": True, "home": str(store.home_dir), "version": WATCH_UI_VERSION}, head=True)
                return
            if route == "/api/boot":
                self._send_json(200, {
                    "defaultWorker": watch_state.default_worker,
                    "operator": watch_state.operator(),
                    "version": WATCH_UI_VERSION,
                }, head=True)
                return
            self._send_json(404, {"error": "Not found"}, head=True)

        def do_GET(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=False):
                return
            parsed = urlparse(self.path or "/")
            qs = parse_qs(parsed.query)
            route = parsed.path

            if route in {"/", "/index.html"}:
                self._serve_index()
                return

            if route == "/assets/" or route.startswith("/assets/"):
                self._serve_asset(route)
                return

            if route == "/favicon.ico":
                self._serve_favicon()
                return

            if route.startswith("/api/attachments/"):
                self._serve_attachment(unquote(route[len("/api/attachments/"):]))
                return

            if route == "/api/health":
                self._send_json(200, {"ok": True, "home": str(store.home_dir), "version": WATCH_UI_VERSION})
                return

            if route == "/api/boot":
                self._send_json(
                    200,
                    {
                        "defaultWorker": watch_state.default_worker,
                        "operator": watch_state.operator(),
                        "version": WATCH_UI_VERSION,
                    },
                )
                return

            if route == "/api/models":
                try:
                    mgr = _resolve_models_manager(store, post_manager)
                except Exception:
                    mgr = None
                try:
                    data_models = _build_models_payload(store, watch_state, mgr)
                    revision = _overlay_revision(store)
                    data_models["revision"] = revision
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"models error: {type(exc).__name__}"})
                    return
                self._send_json(200, data_models, headers={"ETag": f'"{revision}"', "X-Overlay-Revision": revision})
                return

            if route == "/api/models/schema":
                try:
                    mgr = _resolve_models_manager(store, post_manager)
                except Exception:
                    mgr = None
                try:
                    schema = _models_schema(store, watch_state, mgr)
                    revision = schema.get("catalog", {}).get("revision", _overlay_revision(store))
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"models schema error: {type(exc).__name__}"})
                    return
                self._send_json(200, schema, headers={"ETag": f'"{revision}"', "X-Overlay-Revision": revision})
                return

            if route in {"/api/models/config", "/api/models/switch", "/api/models/validate"}:
                self._send_json(405, {"error": "Method not allowed"})
                return

            if route == "/api/metrics":
                sid = (qs.get("swarm") or qs.get("id") or [None])[0]
                data_metrics = watch_state.metrics_history(sid)
                if data_metrics is None:
                    self._send_json(404, {"error": "Swarm not found"})
                else:
                    self._send_json(200, data_metrics)
                return

            if route == "/api/swarms":
                self._send_json(200, watch_state.list_swarms())
                return

            if route == "/api/swarm":
                sid = (qs.get("id") or qs.get("swarm") or [None])[0]
                data = watch_state.get_swarm(sid)
                if data is None:
                    self._send_json(404, {"error": "Swarm not found"})
                else:
                    self._send_json(200, data)
                return

            if route == "/api/prompt":
                sid = (qs.get("swarm") or qs.get("id") or [None])[0] or watch_state.get_active_swarm_id() or ""
                worker = (qs.get("worker") or [""])[0]
                if not is_safe_id(sid) or not is_safe_id(worker):
                    self._send_json(400, {"error": "Invalid params"})
                    return
                provided = self.headers.get("X-Swarm-Prompt-Password") or ""
                if not prompt_password_spec or not verify_prompt_password(provided, prompt_password_spec):
                    self._send_json(403, {"error": "Operator password required"})
                    return
                prompt_path = store.initial_prompt_path(sid, worker)
                text = ""
                try:
                    if prompt_path.is_file():
                        text = prompt_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if not text:
                    self._send_json(404, {"error": "No stored initial prompt for this worker"})
                    return
                # Operator-only surface: never embedded in board posts, wake
                # packets, or ambient digests. Requires the operator password
                # (sent in X-Swarm-Prompt-Password) before any prompt text is
                # returned; the password hash lives outside the repo.
                self._send_json(200, {"swarm": sid, "worker": worker, "prompt": text, "operatorOnly": True})
                return

            if route == "/api/worker-log":
                swarm = (qs.get("swarm") or [""])[0]
                worker = (qs.get("worker") or [""])[0]
                try:
                    limit = max(10, min(300, int((qs.get("limit") or ["180"])[0])))
                except ValueError:
                    limit = 180
                if not is_safe_id(swarm) or not is_safe_id(worker):
                    self._send_json(400, {"error": "Invalid params"})
                    return
                events, _ = watch_state.read_jsonl_tail(
                    store.logs_dir / swarm / f"{worker}.jsonl", limit
                )
                self._send_json(200, {"swarm": swarm, "worker": worker, "events": events})
                return

            if route == "/api/runner-log":
                swarm = (qs.get("swarm") or [""])[0]
                worker = (qs.get("worker") or [""])[0]
                try:
                    limit = max(10, min(400, int((qs.get("limit") or ["120"])[0])))
                except ValueError:
                    limit = 120
                if not is_safe_id(swarm) or not is_safe_id(worker):
                    self._send_json(400, {"error": "Invalid params"})
                    return
                runner_file = store.logs_dir / swarm / f"{worker}.runner.log"
                text = ""
                try:
                    if runner_file.is_file():
                        lines = runner_file.read_text(encoding="utf-8", errors="replace").splitlines()
                        text = "\n".join(lines[-limit:])
                except OSError:
                    text = ""
                self._send_json(
                    200,
                    {"swarm": swarm, "worker": worker, "path": str(runner_file), "text": text},
                )
                return

            if route == "/api/diagnose":
                sid = (qs.get("swarm") or qs.get("id") or [None])[0]
                try:
                    report = diagnose_swarm(store, sid)
                except ValueError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self._send_json(200, report)
                return

            if route == "/api/files":
                try:
                    roots = _file_roots(store, watch_state)
                    status, data = _file_browser_list((qs.get("path") or [""])[0], roots, store)
                except Exception as exc:  # noqa: BLE001 - never drop the connection
                    status, data = 500, {"error": f"file browser error: {exc}"}
                self._send_json(status, data)
                return

            if route == "/api/file/stat":
                try:
                    roots = _file_roots(store, watch_state)
                    status, data = _file_browser_stat((qs.get("path") or [""])[0], roots, store)
                except Exception as exc:  # noqa: BLE001 - never drop the connection
                    status, data = 500, {"error": f"file browser error: {exc}"}
                self._send_json(status, data)
                return

            if route == "/api/file":
                try:
                    roots = _file_roots(store, watch_state)
                    status, data = _file_browser_read((qs.get("path") or [""])[0], roots, store)
                except Exception as exc:  # noqa: BLE001 - never drop the connection
                    status, data = 500, {"error": f"file browser error: {exc}"}
                self._send_json(status, data)
                return

            if route == "/api/stream":
                self._handle_stream(qs)
                return

            self._send_json(404, {"error": "Not found"})

    class _ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _ReusableServer((host, int(port)), _Handler)


def serve_watch(
    store: SwarmStore,
    *,
    host: str = "127.0.0.1",
    port: int = 4177,
    default_worker: str | None = None,
    operator_name: str | None = None,
    operator_role: str | None = None,
) -> None:
    server = create_watch_server(
        store,
        host=host,
        port=port,
        default_worker=default_worker,
        operator_name=operator_name,
        operator_role=operator_role,
    )
    bound_host, bound_port = server.server_address[:2]
    display_host = "127.0.0.1" if bound_host in {"0.0.0.0", ""} else str(bound_host)
    print(
        f"SwarmForge Taskboard Web UI: http://{display_host}:{bound_port} "
        f"(listening on {bound_host}:{bound_port}, home={store.home_dir})",
        flush=True,
    )

    def _reload(*_args: Any) -> None:
        """Hot-reload after a room-update: re-exec in place, same PID/scope.

        A worker's detached child dies when its DSH turn scope is disposed, so
        the owner reloads the already-running persistent watcher with SIGHUP
        instead of starting a new one from the worker turn.
        """
        print("[watch] SIGHUP — re-exec reload", flush=True)
        os.execv(sys.executable, [sys.executable, *sys.argv])

    signal.signal(signal.SIGHUP, _reload)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
