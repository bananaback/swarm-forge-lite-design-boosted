"""Content-addressed per-file cache for the architecture AST scanner.

Cache entries are keyed by the SHA-256 digest of a source file (plus a schema
version), and stored as JSON in a single flat directory.  Writes use a unique
temporary file followed by ``os.replace`` so many concurrent worktrees can
safely share one cache directory without torn reads.  Every cache operation is
best-effort: a missing, corrupt, or unreadable entry simply behaves like a
cache miss and never fails ``arch check``.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path

CACHE_SCHEMA_VERSION = 1


def default_cache_dir(pack: Path | None = None) -> Path:
    """Return the architecture cache directory.

    ``SWARM_ARCH_CACHE_DIR`` takes precedence when set to a non-empty value;
    otherwise the cache lives under the pack's ``tmp/.cache/arch`` directory.
    """
    env_dir = os.environ.get("SWARM_ARCH_CACHE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    base = pack if pack is not None else Path(__file__).resolve().parents[2]
    return base / "tmp" / ".cache" / "arch"


def file_sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of the bytes of *path*."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def cache_key(digest: str, *, schema_version: int = CACHE_SCHEMA_VERSION) -> str:
    """Return the cache key/file stem for *digest* at *schema_version*."""
    return f"v{schema_version}-{digest}"


def read_entry(cache_dir: Path, digest: str) -> dict | None:
    """Return the cached payload for *digest*, or ``None`` on any cache miss.

    Missing files, invalid JSON, unreadable paths, wrong schema versions, and
    malformed envelopes all degrade to ``None`` and never raise.
    """
    target = Path(cache_dir) / f"{cache_key(digest)}.json"
    try:
        raw = target.read_text(encoding="utf-8")
        envelope = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(envelope, dict):
        return None
    if envelope.get("schema_version") != CACHE_SCHEMA_VERSION:
        return None
    data = envelope.get("data")
    if not isinstance(data, dict):
        return None
    return data


def write_entry(cache_dir: Path, digest: str, payload: dict) -> None:
    """Atomically store *payload* for *digest* under *cache_dir*.

    Best-effort: creates the directory if needed, writes a unique temporary
    file, and ``os.replace``s it into place.  Any transient error is swallowed
    after cleaning up the temporary file so caching can never break a scan.
    """
    cache_path = Path(cache_dir)
    key = cache_key(digest)
    target = cache_path / f"{key}.json"
    tmp = cache_path / f".{key}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        cache_path.mkdir(parents=True, exist_ok=True)
        envelope = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "sha256": digest,
            "data": payload,
        }
        tmp.write_text(
            json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, target)
    except (OSError, TypeError, ValueError):
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
