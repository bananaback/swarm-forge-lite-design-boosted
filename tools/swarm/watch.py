"""Dead-simple real-time SSE Task Board + Live Worker Stream Web UI (pure stdlib)."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import select
import signal
import socket
import sys
import threading
import time
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from swarm.board import DEFAULT_CHANNEL
from swarm.diagnostics import diagnose_swarm
from swarm.manager import SwarmManager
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

        def _send_json(self, status: int, data: Any, *, head: bool = False) -> None:
            raw_body = json.dumps(data).encode("utf-8")
            use_gzip = len(raw_body) >= 1024 and _accepts_gzip(self.headers.get("Accept-Encoding"))
            body = gzip.compress(raw_body, compresslevel=6, mtime=0) if use_gzip else raw_body
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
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
            while True:
                time.sleep(0.25)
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

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard_request(mutation=True):
                return
            parsed = urlparse(self.path or "/")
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
