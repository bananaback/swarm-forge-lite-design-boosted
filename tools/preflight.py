#!/usr/bin/env python3
"""Pre-dispatch checks: ten agents should not discover the same landmine.

    python3 tools/preflight.py [--project <p>] [--worktrees N]
                               [--project <p>] [--json] [--no-fetch]

Every check answers one question a wave planner would otherwise learn the hard
way, mid-flight:

1. **Upstream drift** — has ``origin/main`` moved under our feet? Checked with a
   bounded ``git fetch``; offline is a warning, never an error. Files moved
   under ``design/``, ``docs/specs/``, or ``tests/features/`` are a **loud
   alert** because they invalidate the specs the wave is written against.
2. **Base health** — does the tree agents will branch from already carry
   Dependency Rule violations or Tarjan SCC cycles? A red base makes every
   worker green-but-wrong. Scans through :mod:`tools.arch` when importable and
   degrades to a warning when it is not.
3. **Storage & resources** — a git worktree on a FUSE/SSHFS mount is slow and
   can corrupt; the check blocks (or loudly warns) and reports free space for
   the requested number of worktrees, plus whether a configured ``shared_venv``
   exists.
Exit code is ``0`` when everything passes or only warns, and ``1`` when at
least one check *fails*. The whole run is time-boxed: it aims to finish well
under one second so it can gate a wave instead of delaying one.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
#: The directory *this tool* lives in. Resolved from ``__file__`` rather than
#: from ``PACK`` so a test pack (or any caller that repoints ``PACK``) still
#: finds the real ``tools/arch`` next to this file instead of a fixture tree.
TOOLS = Path(__file__).resolve().parent
if str(TOOLS / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))
if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import packconfig

DEFAULT_PROTECTED_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "CODEOWNERS",
    "AGENTS.md",
    "Makefile",
    ".pre-commit-config.yaml",
)
#: Files under these trees invalidate the specs a wave was written against.
SPEC_PATHS = ("design/", "docs/specs/", "tests/features/")
SIDECAR_FORBIDDEN_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "AGENTS.md",
    "PROJECT.md",
    ".swarmforge.json",
    ".swarmforge/",
)
FUSE_FSTYPES = ("fuse", "fuseblk", "fuse.sshfs", "sshfs", "fuse.rclone", "fuse.s3fs")
PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"
#: Wall-clock budget for the AST base-health scan (the only slow step).
DEFAULT_ARCH_TIMEOUT = 0.6
#: Wall-clock budget for the drift ``git fetch``.
DEFAULT_FETCH_TIMEOUT = 0.8
DEFAULT_MIN_FREE_GB = 2.0
DEFAULT_PER_WORKTREE_MB = 1500
#: Serialises the one-shot ``tools/arch`` import (checks run on threads now).
_ARCH_LOCK = threading.Lock()


class PreflightError(RuntimeError):
    """Raised when preflight cannot even describe the pack it was asked about."""


# --- shared helpers --------------------------------------------------------


def _result(
    check_id: str,
    title: str,
    status: str,
    detail: str,
    fix: str = "",
) -> dict:
    """Build one uniform check row."""
    return {
        "id": check_id,
        "title": title,
        "status": status,
        "detail": detail,
        "fix": fix,
    }


def _run_git(
    repo: Path, *args: str, timeout: float | None = None
) -> tuple[int, str, str]:
    """Run one git command, never raising; returns ``(code, stdout, stderr)``."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _git_root(path: Path) -> Path | None:
    """Return the git top-level for *path*, or ``None`` when it is not a repo."""
    if not path.is_dir():
        return None
    code, out, _ = _run_git(path, "rev-parse", "--show-toplevel")
    return Path(out).resolve() if code == 0 and out else None


def estimate_worktree_mb(repo: Path) -> int:
    """Estimate the disk cost of one worktree of *repo*, in MiB.

    Sums the on-disk size of every tracked regular file, multiplies by 1.5
    (git objects/overhead plus the worktree's own copies), and floors at 50 MB
    so a tiny repository still reserves meaningful headroom.  A non-git tree or
    a failed git call degrades to the historical 256 MB fallback rather than
    blocking preflight.
    """
    root = Path(repo)
    if not root.is_dir():
        return 256
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 256
    if completed.returncode != 0:
        return 256
    total_bytes = 0
    for raw_entry in completed.stdout.split(b"\0"):
        if not raw_entry:
            continue
        candidate = root / os.fsdecode(raw_entry)
        try:
            if candidate.is_file() and not candidate.is_symlink():
                total_bytes += candidate.stat().st_size
        except OSError:
            continue
    estimated_mb = int(total_bytes * 1.5 / (1024 * 1024))
    return max(50, estimated_mb)


def _load_project(pack: Path, requested: str = "") -> tuple[dict, str, dict, Path]:
    """Load the pack config and resolve ``(config, project_name, entry, root)``."""
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise PreflightError(str(error)) from error
    try:
        if requested:
            projects = config.get("projects") or {}
            if requested not in projects:
                raise packconfig.ConfigError(
                    f"unknown project {requested!r}; known: "
                    f"{', '.join(sorted(projects)) or '<none>'}"
                )
            name = requested
        else:
            name, _ = packconfig.select(config, pack=pack)
    except packconfig.ConfigError as error:
        raise PreflightError(str(error)) from error
    entry = (config.get("projects") or {}).get(name)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        raise PreflightError(f"project {name!r} has no project_root")
    root = (pack / str(entry["project_root"])).resolve()
    return config, name, entry, root


def _capacity_recommendation(
    pack: Path, project: str, config: dict
) -> dict | None:
    """Best-effort call into the optional :mod:`capacity` recommender.

    ``capacity.py`` is owned by a separate workstream and may not exist in
    every checkout, so preflight treats it as optional: any import or runtime
    failure simply means "no recommendation", never a failed preflight.
    """
    try:
        import capacity  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - capacity is optional for preflight
        return None
    recommender = getattr(capacity, "recommend_capacity", None)
    if not callable(recommender):
        return None
    try:
        result = recommender(pack, project=project, config=config)
    except Exception:  # noqa: BLE001 - a broken recommender must not block a wave
        return None
    return result if isinstance(result, dict) else None


def _protected_paths(entry: dict) -> list[str]:
    """Configured protected paths, else the documented defaults."""
    configured = entry.get("protected_paths")
    if isinstance(configured, list):
        return [str(item) for item in configured if str(item).strip()]
    return list(DEFAULT_PROTECTED_PATHS)


def _within(path: str, prefixes: tuple[str, ...] | list[str]) -> bool:
    """Return True if *path* sits under any of *prefixes* (POSIX, no imports)."""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    for prefix in prefixes:
        candidate = str(prefix).replace("\\", "/").strip()
        if candidate in {".", ""}:
            return True
        candidate = candidate.rstrip("/")
        if cleaned == candidate or cleaned.startswith(f"{candidate}/"):
            return True
    return False


def _run_with_timeout(function, seconds: float):
    """Run *function* in a daemon thread; return ``(finished, value, error)``.

    A preflight that blocks on a slow host is worse than one that reports "I
    could not finish in time": the wave waits for preflight. The daemon thread
    is abandoned (and killed at interpreter exit), so a slow sshfs walk can
    never hold the tool open.
    """
    box: dict = {}

    def _target() -> None:
        try:
            box["value"] = function()
        except BaseException as error:  # noqa: BLE001 - reported, never raised
            box["error"] = error

    worker = threading.Thread(target=_target, name="preflight-scan", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        return False, None, None
    return True, box.get("value"), box.get("error")


# --- (a) upstream drift ----------------------------------------------------


def check_upstream_drift(
    repo: Path,
    *,
    fetch: bool = True,
    fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
    base_ref: str = "origin/main",
    fallback_repo: Path | None = None,
) -> dict:
    """Compare local HEAD with the upstream base, loudly flagging spec drift.

    The *project* repository is the tree agents edit, so it is asked first; a
    project that is not a git repository (or has no remote) falls back to the
    pack repository, which is where harness files such as ``AGENTS.md`` and
    ``Makefile`` actually drift from. The detail line always names the
    repository that was checked, so a warning is never ambiguous.
    """
    check_id = "upstream-drift"
    title = "upstream drift (origin/main vs HEAD)"
    candidates = [repo]
    if fallback_repo is not None and Path(fallback_repo) != Path(repo):
        candidates.append(Path(fallback_repo))
    checked: Path | None = None
    reason = ""
    for candidate in candidates:
        git_root = _git_root(candidate)
        if git_root is None:
            reason = f"{candidate} is not a git repository"
            continue
        if not _run_git(git_root, "remote")[1].split():
            reason = f"{git_root} has no git remote"
            continue
        checked = git_root
        break
    if checked is None:
        return _result(
            check_id,
            title,
            WARN,
            f"no usable upstream: {reason or 'no git repository'}",
            fix="add the upstream remote (`git remote add origin <url>`) or "
            "run with --no-fetch for an explicitly offline project",
        )
    git_root = checked

    fetched = "not attempted"
    if fetch:
        code, _, err = _run_git(
            git_root, "fetch", "--quiet", "--no-tags", "origin", timeout=fetch_timeout
        )
        fetched = "ok" if code == 0 else f"offline ({err or f'git exited {code}'})"
    else:
        fetched = "disabled (--no-fetch)"

    resolved_ref = base_ref
    code, upstream, err = _run_git(
        git_root, "rev-parse", "--verify", f"{base_ref}^{{commit}}"
    )
    if code != 0:
        # Fall back to whatever upstream this checkout actually tracks, then to
        # the remote's own HEAD: a repo without ``origin/main`` is normal, not a
        # failure, and guessing wrong silently would be worse than saying so.
        for candidate in (
            "@{upstream}",
            "origin/HEAD",
            "origin/master",
            "origin/main",
        ):
            code, upstream, err = _run_git(
                git_root, "rev-parse", "--verify", f"{candidate}^{{commit}}"
            )
            if code == 0:
                resolved_ref = candidate
                break
    if code != 0:
        return _result(
            check_id,
            title,
            WARN,
            f"{git_root}: no comparable upstream ref exists locally "
            f"({base_ref} and its fallbacks are missing); fetch state: {fetched}",
            fix=f"`git -C {git_root} fetch origin` once, or pass a base ref that "
            "exists locally",
        )
    base_ref = resolved_ref
    code, head, err = _run_git(git_root, "rev-parse", "--verify", "HEAD")
    if code != 0:
        return _result(check_id, title, FAIL, f"HEAD is unreadable: {err}")

    if head == upstream:
        return _result(
            check_id,
            title,
            PASS,
            f"{git_root}: HEAD == {base_ref} ({head[:12]}); fetch: {fetched}",
        )

    behind = _run_git(git_root, "rev-list", "--count", f"HEAD..{base_ref}")[1] or "0"
    ahead = _run_git(git_root, "rev-list", "--count", f"{base_ref}..HEAD")[1] or "0"
    changed = _run_git(git_root, "diff", "--name-only", f"HEAD...{base_ref}")[
        1
    ].splitlines()
    spec_drift = sorted(path for path in changed if _within(path, SPEC_PATHS))

    counts = f"{behind} commit(s) behind, {ahead} ahead, {len(changed)} file(s) differ"
    if spec_drift:
        shown = ", ".join(spec_drift[:8]) + (" …" if len(spec_drift) > 8 else "")
        return _result(
            check_id,
            title,
            FAIL,
            f"UPSTREAM SPEC DRIFT in {git_root}: {base_ref} moved "
            f"{len(spec_drift)} protected file(s) — {shown}. {counts}; "
            f"fetch: {fetched}",
            fix="re-read/rebase onto " + base_ref + " before dispatching this "
            "wave; the tasks' specs no longer match the base "
            f"(`git -C {git_root} rebase {base_ref}`)",
        )
    if behind != "0":
        return _result(
            check_id,
            title,
            WARN,
            f"{git_root}: {base_ref} is ahead of HEAD ({counts}); no protected "
            f"files moved; fetch: {fetched}",
            fix=f"rebase onto {base_ref} to start the wave from the newest base",
        )
    return _result(check_id, title, PASS, f"{git_root}: local is ahead only ({counts})")


# --- (b) base health -------------------------------------------------------


def _arch_helpers():
    """Load ``tools/arch`` as a private package; return ``(scan, validate)``.

    The module is imported by file location under a private name so a bare
    checkout with a *module* called ``arch`` elsewhere cannot shadow it, and so
    a broken arch module never breaks preflight.
    """
    arch_dir = TOOLS / "arch"
    init = arch_dir / "__init__.py"
    if not init.is_file():
        return None
    key = "_sf_preflight_arch"
    with _ARCH_LOCK:
        if key in sys.modules:
            module = sys.modules[key]
        else:
            try:
                spec = importlib.util.spec_from_file_location(
                    key, init, submodule_search_locations=[str(arch_dir)]
                )
                if spec is None or spec.loader is None:
                    return None
                module = importlib.util.module_from_spec(spec)
                sys.modules[key] = module
                spec.loader.exec_module(module)
            except Exception:  # noqa: BLE001 - arch is optional for preflight
                sys.modules.pop(key, None)
                return None
    for name in ("scan_sources", "validate_architecture"):
        if not hasattr(module, name):
            return None
    return module


def _policy_levels(entry: dict, root: Path) -> tuple[list, str]:
    """Read ``levels``/``prefix`` from the project's policy file when present."""
    raw = str(entry.get("policy_file") or "").strip()
    if raw:
        candidate = Path(raw) if Path(raw).is_absolute() else (root / raw)
    else:
        design_root = str(entry.get("design_root") or "design")
        candidate = root / design_root / "policy.json"
    if not candidate.is_file():
        return [], ""
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ""
    if not isinstance(data, dict):
        return [], ""
    levels = data.get("levels")
    prefix = data.get("prefix")
    return (
        [list(group) for group in levels] if isinstance(levels, list) else [],
        str(prefix or ""),
    )


def _scan_base_health(entry: dict, root: Path) -> dict:
    """Scan the base tree once; return counts and the first few findings."""
    helpers = _arch_helpers()
    if helpers is None:
        return {
            "available": False,
            "reason": "tools/arch is missing, unimportable, or incomplete",
        }
    sources = [
        (root / str(src)).resolve()
        for src in (entry.get("source_roots") or [])
        if str(src).strip()
    ]
    sources = [path for path in sources if path.is_dir()]
    if not sources:
        return {"available": False, "reason": "no source_roots directory exists"}
    levels, prefix = _policy_levels(entry, root)
    result = helpers.scan_sources(sources)
    problems = helpers.validate_architecture(
        result,
        levels=levels,
        prefix=prefix,
        check_cycles=True,
        ignore_type_only=True,
    )
    dependency = [p for p in problems if p.startswith("dependency rule:")]
    cycles = [p for p in problems if "cycle:" in p]
    return {
        "available": True,
        "modules": len(result.modules),
        "levels": len(levels),
        "dependency_rule": dependency,
        "cycles": cycles,
    }


def check_base_health(
    entry: dict,
    root: Path,
    *,
    timeout: float = DEFAULT_ARCH_TIMEOUT,
) -> dict:
    """Fail on Dependency Rule or SCC-cycle violations already in the base.

    Scans the checkout every task in the wave will branch from — the working
    tree, so uncommitted base damage is caught too, not just committed damage.
    The scan is time-boxed because it is the one slow step: a tree that cannot
    be proven healthy within the budget is reported as ``warn`` ("unproven"),
    never as a silent pass and never as a false failure.
    """
    check_id = "base-health"
    title = "base health (Dependency Rule + Tarjan SCC)"
    if not root.is_dir():
        return _result(check_id, title, FAIL, f"project root not found: {root}")
    started = time.monotonic()
    finished, report, error = _run_with_timeout(
        lambda: _scan_base_health(entry, root), timeout
    )
    elapsed = time.monotonic() - started
    if not finished:
        return _result(
            check_id,
            title,
            WARN,
            f"scan exceeded the {timeout:.1f}s preflight budget "
            f"({elapsed:.2f}s); base health is unproven",
            fix="raise the budget (`sf preflight --arch-timeout 5`) or run "
            "`sf arch check`, which has no time limit",
        )
    if error is not None:
        return _result(
            check_id,
            title,
            WARN,
            f"arch scan failed: {error}",
            fix="run `sf arch check` directly; preflight treats a broken "
            "analyzer as unproven, not as a failing base",
        )
    if not report.get("available"):
        return _result(
            check_id,
            title,
            WARN,
            f"base health unproven: {report.get('reason')}",
            fix="install/repair tools/arch, then run `sf arch check`",
        )
    dependency = report["dependency_rule"]
    cycles = report["cycles"]
    if not dependency and not cycles:
        return _result(
            check_id,
            title,
            PASS,
            f"0 Dependency Rule violations, 0 SCC cycles across "
            f"{report['modules']} module(s) in {elapsed:.2f}s",
        )
    shown = "; ".join([*dependency[:3], *cycles[:3]])
    return _result(
        check_id,
        title,
        FAIL,
        f"base is already red: {len(dependency)} Dependency Rule violation(s), "
        f"{len(cycles)} cycle(s) — {shown}",
        fix="fix the base first (`sf arch check`), because every task in the "
        "wave inherits these violations",
    )


# --- (b') sidecar isolation ------------------------------------------------


def _sidecar_forbidden_paths(entry: dict) -> list[str]:
    configured = entry.get("sidecar_forbidden_paths")
    if isinstance(configured, (list, tuple)):
        return [str(item) for item in configured if str(item).strip()]
    return list(SIDECAR_FORBIDDEN_PATHS)


def _resolve_sidecar_root(
    entry: dict, root: Path, pack: Path
) -> Path | None:
    raw = str(entry.get("sidecar_root") or "").strip()
    if not raw:
        return None
    try:
        artifacts = packconfig.artifacts_dir(pack, entry, root)
    except packconfig.ConfigError:
        artifacts = pack / "tmp"
    expanded = (
        raw.replace("<PACK>", str(pack))
        .replace("<PROJECT>", str(root))
        .replace("<ARTIFACTS>", str(artifacts))
    )
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        path = pack / path
    return path.resolve()


def _is_sidecar_leak(path: str, patterns: list[str]) -> bool:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return False
    if cleaned.lower().endswith(".feature"):
        return True
    for pattern in patterns:
        candidate = str(pattern).replace("\\", "/").strip()
        if not candidate:
            continue
        if any(ch in candidate for ch in "*?["):
            if fnmatch.fnmatchcase(cleaned, candidate):
                return True
            if fnmatch.fnmatchcase(cleaned.rsplit("/", 1)[-1], candidate):
                return True
            continue
        base = candidate.rstrip("/")
        if not base:
            return True
        target = cleaned.rstrip("/")
        if target == base or target.startswith(base + "/"):
            return True
    return False


_WALK_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".venvs",
        "node_modules",
        "__pycache__",
        "build",
        "dist",
        "target",
        ".next",
        ".nuxt",
        ".cache",
        "vendor",
        ".tox",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)


def _repo_files(root: Path) -> list[str]:
    root = root.resolve()
    files: set[str] = set()
    git_root = _git_root(root)
    if git_root is not None:
        try:
            tracked = subprocess.run(
                ["git", "-C", str(root), "ls-files", "-z"],
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            tracked = None
        if tracked is not None and tracked.returncode == 0:
            for raw in tracked.stdout.split(b"\0"):
                if raw:
                    files.add(os.fsdecode(raw).replace("\\", "/"))
        try:
            status = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain", "-z", "-uall"],
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            status = None
        if status is not None and status.returncode == 0:
            fields = os.fsdecode(status.stdout).split("\0")
            index = 0
            while index < len(fields):
                entry = fields[index]
                index += 1
                if len(entry) < 4:
                    continue
                status, raw_path = entry[:2], entry[3:]
                if "R" in status or "C" in status:
                    index += 1
                if not raw_path:
                    continue
                absolute = git_root / raw_path
                try:
                    rel = absolute.relative_to(root).as_posix()
                except ValueError:
                    continue
                if rel and rel != ".":
                    files.add(rel)
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _WALK_SKIP_DIRS]
            for filename in filenames:
                path = Path(dirpath) / filename
                try:
                    rel = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                files.add(rel)
    return sorted(
        rel
        for rel in files
        if (root / rel).exists() or (root / rel).is_symlink()
    )


def _sidecar_leaks(root: Path, entry: dict) -> list[str]:
    patterns = _sidecar_forbidden_paths(entry)
    return [rel for rel in _repo_files(root) if _is_sidecar_leak(rel, patterns)]


def _read_sidecar_sync_state(sidecar_path: Path) -> dict:
    """Read ``<sidecar_root>/sync.json`` best-effort; malformed means empty."""
    path = sidecar_path / "sync.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_sidecar_rel(path: str) -> str:
    cleaned = str(path).replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _repo_tracked_dirty(root: Path) -> tuple[set[str], set[str]]:
    """Return tracked and dirty/untracked paths relative to *root*."""
    root = root.resolve()
    tracked_set: set[str] = set()
    dirty_set: set[str] = set()
    git_root = _git_root(root)
    if git_root is None:
        return tracked_set, dirty_set

    def add(raw: str, bucket: set[str]) -> None:
        if not raw:
            return
        absolute = git_root / raw
        try:
            rel = absolute.relative_to(root).as_posix()
        except ValueError:
            try:
                rel = absolute.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                return
        if rel and rel != ".":
            bucket.add(rel)

    try:
        tracked = subprocess.run(
            ["git", "-C", str(git_root), "ls-files", "-z"],
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        tracked = None
    if tracked is not None and tracked.returncode == 0:
        for raw in tracked.stdout.split(b"\0"):
            if raw:
                add(os.fsdecode(raw), tracked_set)
    try:
        status = subprocess.run(
            ["git", "-C", str(git_root), "status", "--porcelain", "-z", "-uall"],
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        status = None
    if status is not None and status.returncode == 0:
        fields = os.fsdecode(status.stdout).split("\0")
        index = 0
        while index < len(fields):
            row = fields[index]
            index += 1
            if len(row) < 4:
                continue
            code, raw_path = row[:2], row[3:]
            add(raw_path, dirty_set)
            if "R" in code or "C" in code:
                if index < len(fields):
                    add(fields[index], dirty_set)
                    index += 1
    return tracked_set, dirty_set


def check_sidecar_isolation(entry: dict, root: Path, pack: Path) -> dict:
    """Verify the sidecar vault exists and the app repo stays leak-free."""
    check_id = "sidecar-isolation"
    title = "sidecar isolation (zero-leak)"
    pack = Path(pack)
    root = Path(root).resolve()
    sidecar_path = _resolve_sidecar_root(entry, root, pack)
    if sidecar_path is None:
        return _result(
            check_id,
            title,
            FAIL,
            "sidecar_root is not configured for a sidecar-mode project",
            fix="set sidecar_root to the sidecar vault directory",
        )
    state = _read_sidecar_sync_state(sidecar_path)
    missing = not sidecar_path.is_dir()
    leaks = _sidecar_leaks(root, entry)
    if leaks:
        raw_baseline = state.get("repo_baseline_forbidden")
        baseline = (
            {
                _clean_sidecar_rel(item)
                for item in raw_baseline
                if isinstance(item, str) and item.strip()
            }
            if isinstance(raw_baseline, list)
            else set()
        )
        if baseline:
            tracked, dirty = _repo_tracked_dirty(root)
            leaks = [
                rel
                for rel in leaks
                if not (
                    _clean_sidecar_rel(rel) in baseline
                    and _clean_sidecar_rel(rel) in tracked
                    and _clean_sidecar_rel(rel) not in dirty
                )
            ]
    if leaks:
        shown = ", ".join(leaks[:8]) + (" …" if len(leaks) > 8 else "")
        detail = f"zero-leak: leaked files in repo: {shown}"
        if missing:
            detail = f"sidecar_root missing: {sidecar_path}; {detail}"
        return _result(
            check_id,
            title,
            FAIL,
            detail,
            fix=(
                f"remove leaked sidecar files from {root} and keep specs, "
                f"design, and features in sidecar_root ({sidecar_path})"
            ),
        )
    if missing:
        return _result(
            check_id,
            title,
            FAIL,
            f"sidecar_root missing: {sidecar_path}",
            fix=f"create the sidecar vault at {sidecar_path} or fix sidecar_root",
        )
    last_synced = str(state.get("last_synced_sha") or "").strip()
    if last_synced:
        code, _, _ = _run_git(
            root, "merge-base", "--is-ancestor", last_synced, "HEAD", timeout=5
        )
        if code != 0:
            return _result(
                check_id,
                title,
                FAIL,
                f"sidecar watermark {last_synced[:10]} is no longer an ancestor of HEAD "
                "(history_diverged)",
                fix="run `sf vault sync --diff` to inspect rebased changes, reconcile "
                "vault specs/features, then run `sf vault sync --mark --verify "
                '--ack "<summary>"`',
            )
        code, out, _ = _run_git(
            root, "rev-list", "--count", f"{last_synced}..HEAD", timeout=5
        )
        if code == 0 and out.strip().isdigit():
            count = int(out.strip())
            if count > 0:
                return _result(
                    check_id,
                    title,
                    FAIL,
                    f"sidecar watermark {last_synced[:10]} is {count} commit(s) behind HEAD",
                    fix="run `sf vault sync --diff` to reconcile affected "
                    "specs/features, then `sf vault sync --mark --verify "
                    '--ack "<summary>"`',
                )
    return _result(
        check_id,
        title,
        PASS,
        f"zero-leak: clean (sidecar_root={sidecar_path})",
    )


# --- (c) storage & resources -----------------------------------------------


def _mount_table(path: Path = Path("/proc/mounts")) -> list[tuple[str, str]]:
    """Return ``(mount_point, fstype)`` pairs from ``/proc/mounts`` (Linux)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    table: list[tuple[str, str]] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        table.append((fields[1], fields[2]))
    return table


def _fs_type(path: Path, table: list[tuple[str, str]] | None = None) -> str:
    """Return the filesystem type of *path* via the longest mount prefix."""
    resolved = str(path.resolve())
    best: tuple[int, str] = (-1, "")
    for mount_point, fstype in table if table is not None else _mount_table():
        normalized = mount_point.rstrip("/") or "/"
        matches = resolved == normalized or resolved.startswith(normalized + "/")
        if matches and len(normalized) > best[0]:
            best = (len(normalized), fstype)
    if best[1]:
        return best[1]
    # Portable fallback: `stat -f -c %T` exists on GNU coreutils.
    try:
        proc = subprocess.run(
            ["stat", "-f", "-c", "%T", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _free_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(path).free / (1024**3)
    except OSError:
        return -1.0


def check_storage(
    entry: dict,
    root: Path,
    pack: Path,
    *,
    worktrees: int,
    min_free_gb: float = DEFAULT_MIN_FREE_GB,
    per_worktree_mb: int | None = None,
    mounts: list[tuple[str, str]] | None = None,
    allow_fuse: bool = False,
) -> dict:
    """Guard against worktrees on FUSE/SSHFS, thin disks, and missing venvs."""
    check_id = "storage"
    title = "storage & resources"
    resolved_per_mb = (
        estimate_worktree_mb(root)
        if per_worktree_mb is None
        else max(1, int(per_worktree_mb))
    )
    details: list[str] = []
    fixes: list[str] = []
    status = PASS

    worktree_mode = bool(entry.get("worktree_mode"))
    if worktree_mode:
        fstype = _fs_type(root, mounts)
        details.append(f"worktree_mode=on, project fs={fstype or 'unknown'}")
        if any(fstype.startswith(prefix) for prefix in FUSE_FSTYPES):
            severity = WARN if allow_fuse else FAIL
            status = severity
            details.append(
                f"{root} is on a FUSE/SSHFS filesystem ({fstype}); git worktree "
                "metadata across sshfs is slow and fragile"
            )
            fixes.append(
                "set worktree_mode: false for this project, or move the "
                "checkout to a local disk/block-backed mount"
            )
    else:
        details.append("worktree_mode=off (no worktree storage needed)")

    free_at_pack = _free_gb(pack)
    need_gb = max(min_free_gb, worktrees * resolved_per_mb / 1024)
    if free_at_pack < 0:
        details.append("free space unknown")
    else:
        details.append(
            f"{free_at_pack:.1f} GiB free under {pack} for {worktrees} worktree(s) "
            f"(need ~{need_gb:.1f} GiB)"
        )
        if free_at_pack < need_gb:
            status = FAIL
            fixes.append(
                f"free at least {need_gb - free_at_pack:.1f} GiB under {pack} "
                "(clean tmp/, or reduce concurrency.max_agents)"
            )

    raw_venv = str(entry.get("shared_venv") or "").strip()
    if raw_venv:
        expanded = (
            raw_venv.replace("<PACK>", str(pack))
            .replace("<PROJECT>", str(root))
            .replace("<ARTIFACTS>", str(pack / "tmp"))
        )
        venv = Path(expanded).expanduser()
        if not venv.is_absolute():
            venv = (root / venv).resolve()
        if venv.is_dir():
            details.append(f"shared_venv ok: {venv}")
        else:
            status = FAIL
            details.append(f"configured shared_venv is missing: {venv}")
            fixes.append(
                f"create it (`python3 -m venv {venv}` or point shared_venv "
                "at the real environment) before dispatching worktrees"
            )
    else:
        details.append("shared_venv not configured")

    return _result(check_id, title, status, "; ".join(details), fix="; ".join(fixes))


def _run_checks(executed: list[tuple[str, str, Callable[[], dict]]]) -> list[dict]:
    """Run every check concurrently and return rows in the declared order.

    Ordering is part of the interface (agents diff the output), so results are
    reassembled by index rather than by completion. A check that raises becomes
    a ``warn`` row: preflight must never mask the other checks' findings with a
    traceback.
    """
    if not executed:
        return []
    if len(executed) == 1:
        check_id, title, function = executed[0]
        try:
            return [function()]
        except Exception as error:  # noqa: BLE001 - reported as a warning
            return [
                _result(
                    check_id,
                    title,
                    WARN,
                    f"check crashed: {error}",
                    "report this preflight bug; the wave is otherwise unaffected",
                )
            ]
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(executed), thread_name_prefix="preflight"
    ) as pool:
        futures = [pool.submit(function) for _check_id, _title, function in executed]
        for (check_id, title, _function), future in zip(executed, futures, strict=True):
            try:
                results.append(future.result())
            except Exception as error:  # noqa: BLE001 - reported as a warning
                results.append(
                    _result(
                        check_id,
                        title,
                        WARN,
                        f"check crashed: {error}",
                        "report this preflight bug; the wave is otherwise unaffected",
                    )
                )
    return results


def run_preflight(
    pack: Path | None = None,
    *,
    project: str = "",
    fetch: bool = True,
    worktrees: int = 0,
    mounts: list[tuple[str, str]] | None = None,
    allow_fuse: bool = False,
    arch_timeout: float = DEFAULT_ARCH_TIMEOUT,
    fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
) -> dict:
    """Run every preflight check and return a machine-readable report."""
    pack = Path(pack) if pack is not None else PACK
    started = time.monotonic()
    try:
        config, project_name, entry, root = _load_project(pack, project)
    except PreflightError as error:
        return {
            "ok": False,
            "error": str(error),
            "checks": [
                _result(
                    "config",
                    "pack configuration",
                    FAIL,
                    str(error),
                    "fix config/pack.local.json (or SWARM_CONFIG), then re-run",
                )
            ],
            "duration_seconds": round(time.monotonic() - started, 3),
        }
    capacity_summary = _capacity_recommendation(pack, project, config)
    if worktrees <= 0:
        concurrency = config.get("concurrency") or {}
        if not isinstance(concurrency, dict):
            concurrency = {}
        raw_agents = concurrency.get("max_agents")
        parsed: int | None = None
        if isinstance(raw_agents, int) and not isinstance(raw_agents, bool):
            parsed = max(1, raw_agents)
        elif isinstance(raw_agents, str):
            text = raw_agents.strip()
            if text.lstrip("+").isdigit():
                parsed = max(1, int(text))
        if parsed is not None:
            worktrees = parsed
        else:
            # ``"auto"`` or omitted: ask the optional capacity recommender,
            # otherwise keep the historical conservative fallback of four.
            recommended = (
                capacity_summary.get("max_agents")
                if isinstance(capacity_summary, dict)
                else None
            )
            if (
                isinstance(recommended, int)
                and not isinstance(recommended, bool)
                and recommended > 0
            ):
                worktrees = recommended
            else:
                worktrees = 4

    # The checks are independent, so run them together: preflight's budget is
    # the *slowest* check (a bounded scan or a bounded fetch), not their sum.
    executed: list[tuple[str, str, Callable[[], dict]]] = [
        (
            "upstream-drift",
            "upstream drift (origin/main vs HEAD)",
            lambda: check_upstream_drift(
                root, fetch=fetch, fetch_timeout=fetch_timeout, fallback_repo=pack
            ),
        ),
        (
            "base-health",
            "base health (Dependency Rule + Tarjan SCC)",
            lambda: check_base_health(entry, root, timeout=arch_timeout),
        ),
        (
            "storage",
            "storage & resources",
            lambda: check_storage(
                entry,
                root,
                pack,
                worktrees=worktrees,
                mounts=mounts,
                allow_fuse=allow_fuse,
            ),
        ),
    ]
    if str(entry.get("sidecar_root") or "").strip():
        executed.append(
            (
                "sidecar-isolation",
                "sidecar isolation (zero-leak)",
                lambda: check_sidecar_isolation(entry, root, pack),
            )
        )
    checks = _run_checks(executed)

    failed = [c for c in checks if c["status"] == FAIL]
    warned = [c for c in checks if c["status"] == WARN]
    report = {
        "ok": not failed,
        "project": project_name,
        "project_root": str(root),
        "worktrees": worktrees,
        "checks": checks,
        "passed": len([c for c in checks if c["status"] == PASS]),
        "warned": len(warned),
        "failed": len(failed),
        "duration_seconds": round(time.monotonic() - started, 3),
    }
    if capacity_summary is not None:
        report["capacity"] = capacity_summary
    return report


_MARKS = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL", SKIP: "SKIP"}


def format_report(report: dict) -> str:
    """Render a report as the crisp, fix-carrying text an agent can act on."""
    lines: list[str] = []
    if report.get("error"):
        lines.append(f"preflight: {report['error']}")
        return "\n".join(lines)
    header = (
        f"preflight {report['project']} "
        f"({report['failed']} fail, {report['warned']} warn, "
        f"{report['passed']} pass, {report['duration_seconds']:.2f}s)"
    )
    lines.append(header)
    for check in report["checks"]:
        mark = _MARKS.get(check["status"], check["status"].upper())
        lines.append(f"  [{mark}] {check['id']}: {check['detail']}")
        if check.get("fix") and check["status"] in {FAIL, WARN}:
            lines.append(f"         fix: {check['fix']}")
    if report["failed"]:
        lines.append(
            "preflight: BLOCKED — resolve the fixes above before dispatching a wave"
        )
    elif report["warned"]:
        lines.append("preflight: OK with warnings — read the WARN lines above")
    else:
        lines.append("preflight: OK — safe to dispatch")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preflight.py",
        description=(
            "Run sub-second pre-dispatch checks: upstream drift, base health, "
            "and storage."
        ),
        epilog=(
            "exit codes: 0 = pass or warnings only, 1 = a check failed, 2 = usage error"
        ),
    )
    parser.add_argument(
        "--project", default="", help="project name; default: the selected project"
    )
    parser.add_argument(
        "--worktrees",
        type=int,
        default=0,
        metavar="N",
        help="worktrees to reserve space for (default: concurrency.max_agents)",
    )
    parser.add_argument(
        "--allow-fuse",
        action="store_true",
        help="downgrade worktrees-on-FUSE from fail to a loud warning",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="skip the network fetch (offline runs); local refs are still compared",
    )
    parser.add_argument(
        "--arch-timeout",
        type=float,
        default=DEFAULT_ARCH_TIMEOUT,
        metavar="SECONDS",
        help=f"AST base-health scan budget (default: {DEFAULT_ARCH_TIMEOUT})",
    )
    parser.add_argument(
        "--fetch-timeout",
        type=float,
        default=DEFAULT_FETCH_TIMEOUT,
        metavar="SECONDS",
        help=f"git fetch budget (default: {DEFAULT_FETCH_TIMEOUT})",
    )
    parser.add_argument("--json", action="store_true", help="output JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_preflight(
            PACK,
            project=args.project,
            fetch=not args.no_fetch,
            worktrees=args.worktrees,
            allow_fuse=args.allow_fuse,
            arch_timeout=args.arch_timeout,
            fetch_timeout=args.fetch_timeout,
        )
    except PreflightError as error:
        print(f"preflight: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 - never traceback at a wave gate
        print(f"preflight: internal error: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
