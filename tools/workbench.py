#!/usr/bin/env python3
"""Manage per-agent folder sandboxes and ephemeral git worktrees.

    python3 tools/workbench.py create <wb-id> [--project <p>] [--toolchain <t>]
                                      [--worktree] [--base-ref <ref>]
    python3 tools/workbench.py env <wb-id> [--json | --shell]
    python3 tools/workbench.py status [--json]
    python3 tools/workbench.py clean [<wb-id> | --all]

One workbench is one directory at ``<PACK>/tmp/wb/<wb-id>`` holding exactly four
buckets, plus two tool-owned files at its root::

    gates/    tool-owned: receipts/<gate>.json, coverage/, metrics/, acceptance/
              (also exported as SWARM_ARTIFACTS_DIR for compatibility)
    reports/  agent deliverables only: research.md, builder.md, review-r<N>.md
    logs/     <role>-<step>.log
    scratch/  throwaway probes, wiped on close
    meta.json, env.sh   tool-owned metadata — the documented root exception

The root stays ``tmp/wb/<wb-id>/`` because the native/remote contracts and
their tests spell that prefix; only the subdirectories are the four buckets.
``tmp/latest/<project>`` is a relative symlink to the newest workbench of that
project, so a role addresses "my project's current workbench" without knowing
its id. Legacy workbenches that still carry ``artifacts/`` or ``build/`` are
migrated on load or create (``artifacts/`` -> ``gates/``, ``build/`` ->
``scratch/build/``) so existing receipts survive.

Caches never live in a checkout: pytest, uv, ruff, and ccache all point into
``<PACK>/tmp/.cache/`` (``pytest/<wb-id>``, ``uv``, ``ruff/<wb-id>``,
``ccache``). With ``--worktree`` (or a project configured ``worktree_mode:
true``) a workbench also gets a detached checkout at ``<PACK PARENT>/.wt-<wb-id>``,
so an agent edits real files without touching the main checkout or another
agent's tree; every worktree shares one virtualenv and one build cache through
the exported ``VIRTUAL_ENV``, ``UV_CACHE_DIR``, and ``CCACHE_DIR``.

Git is driven through this module only: every failure surfaces as
``WorkbenchError`` with an actionable message, never as a raw traceback.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:  # POSIX only, like the rest of the pack's locking.
    import fcntl
except ImportError:  # pragma: no cover - platform guard
    fcntl = None  # type: ignore[assignment]

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))
if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import packconfig
import runtimeenv
import slots as slots_tool

DEFAULT_MAX_AGENTS = 3
DEFAULT_MAX_WORKTREES = 32
DEFAULT_PYTEST_WORKERS = 3
GIT = "git"
DEFAULT_BASE_REF = "HEAD"
# git's own per-repo bookkeeping (.git/worktrees/) is not concurrency-safe, so
# every mutating worktree call is serialized through this lock file.
GIT_LOCK_NAME = ".git-worktree.lock"
GIT_LOCK_WAIT_SECONDS = 120

# --- workbench layout ------------------------------------------------------
#: The four buckets every workbench root holds, and nothing else.
GATES = "gates"
REPORTS = "reports"
LOGS = "logs"
SCRATCH = "scratch"
BUCKETS = (GATES, REPORTS, LOGS, SCRATCH)
#: Tool-owned subdirectory of ``gates/`` that must exist before the first gate.
RECEIPTS = "receipts"
#: The only workbench-root entries that are not strays. ``venv`` is only present
#: for an explicitly isolated workbench (``--isolated-venv``).
TOOL_OWNED_ROOT = frozenset(
    {GATES, REPORTS, LOGS, SCRATCH, "venv", "meta.json", "env.sh"}
)
#: Retired layout -> bucket it now belongs to; migrated on load or create.
LEGACY_DIRS = (("artifacts", GATES), ("build", f"{SCRATCH}/build"))
#: Files a project's ``tmp/<project>/`` directory may hold without a warning.
PROJECT_ALLOWLIST = frozenset(
    {
        "receipts",
        "acceptance",
        "target",
        "coverage",
        "metrics",
        ".metrics",
        ".coverage",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
    }
)
#: ``tmp/`` entries that are tool state, never projects.
TMP_TOOL_ENTRIES = frozenset(
    {"wb", "wt", ".slots", ".cache", "latest", ".wtlock", "uvcache", "queue"}
)
CACHE_DIR = ".cache"
LATEST_DIR = "latest"
CACHE_NAMES = ("pytest", "uv", "ruff", "ccache")
#: A real workspace can accumulate hundreds of stray scratch files; a command
#: prints this many and then one "and N more" line instead of drowning the user.
MAX_STRAY_WARNINGS = 20


class WorkbenchError(RuntimeError):
    """Raised when a workbench operation fails validation or preconditions."""


def validate_wb_id(wb_id: str) -> str:
    """Validate a workbench identifier so it cannot escape ``tmp/wb/``."""
    text = wb_id.strip()
    if (
        not text
        or text != wb_id
        or text in {".", ".."}
        or text.startswith(".")
        or "/" in text
        or "\\" in text
        or any(ch.isspace() for ch in text)
    ):
        raise WorkbenchError(f"invalid workbench id {wb_id!r}")
    return text


def validate_project_name(project: str) -> str:
    """Validate a project name used as one ``tmp/latest/`` symlink component."""
    text = project.strip()
    if (
        not text
        or text != project
        or text in {".", ".."}
        or text.startswith(".")
        or "/" in text
        or "\\" in text
        or any(ch.isspace() for ch in text)
    ):
        raise WorkbenchError(f"invalid project name {project!r}")
    return text


def wb_root(pack: Path) -> Path:
    """Return the root folder containing all workbenches."""
    return (pack / "tmp" / "wb").resolve()


def wb_dir(pack: Path, wb_id: str) -> Path:
    """Return the directory for one validated workbench."""
    return wb_root(pack) / validate_wb_id(wb_id)


def bucket_dir(pack: Path, wb_id: str, bucket: str) -> Path:
    """Return one of the four workbench buckets (``gates``/``reports``/...)."""
    if bucket not in BUCKETS:
        raise WorkbenchError(f"unknown workbench bucket {bucket!r}")
    return wb_dir(pack, wb_id) / bucket


def gates_dir(pack: Path, wb_id: str) -> Path:
    """Return ``<wb>/gates``: the tool-owned bucket (``SWARM_ARTIFACTS_DIR``)."""
    return bucket_dir(pack, wb_id, GATES)


def reports_dir(pack: Path, wb_id: str) -> Path:
    """Return ``<wb>/reports``: agent deliverables only."""
    return bucket_dir(pack, wb_id, REPORTS)


def logs_dir(pack: Path, wb_id: str) -> Path:
    """Return ``<wb>/logs``: ``<role>-<step>.log`` captures."""
    return bucket_dir(pack, wb_id, LOGS)


def scratch_dir(pack: Path, wb_id: str) -> Path:
    """Return ``<wb>/scratch``: throwaway probes, wiped on close."""
    return bucket_dir(pack, wb_id, SCRATCH)


def cache_root(pack: Path) -> Path:
    """Return ``<PACK>/tmp/.cache``, the one home for every tool cache."""
    return (pack / "tmp" / CACHE_DIR).resolve()


def pytest_cache_dir(pack: Path, wb_id: str) -> Path:
    """Return the per-workbench pytest cache under ``tmp/.cache/pytest``."""
    return (cache_root(pack) / "pytest" / validate_wb_id(wb_id)).resolve()


def ruff_cache_dir(pack: Path, wb_id: str) -> Path:
    """Return the per-workbench ruff cache under ``tmp/.cache/ruff``."""
    return (cache_root(pack) / "ruff" / validate_wb_id(wb_id)).resolve()


def uv_cache_dir(pack: Path) -> Path:
    """Return the shared uv cache at ``tmp/.cache/uv``."""
    return (cache_root(pack) / "uv").resolve()


def ccache_dir(pack: Path) -> Path:
    """Return the shared compiler cache at ``tmp/.cache/ccache``."""
    return (cache_root(pack) / "ccache").resolve()


def latest_root(pack: Path) -> Path:
    """Return ``<PACK>/tmp/latest``: one relative symlink per project."""
    return (pack / "tmp" / LATEST_DIR).resolve()


def latest_link(pack: Path, project: str) -> Path:
    """Return the ``tmp/latest/<project>`` symlink path for a project."""
    return latest_root(pack) / validate_project_name(project)


def wt_root(pack: Path) -> Path:
    """Return the root folder holding every ephemeral git worktree.

    Worktrees live **beside** the pack, not inside it, and that placement is
    load-bearing rather than cosmetic. A project test harness commonly locates
    the pack by walking a fixed number of parents up from its own test file
    (``parents[3] / "<pack-dir>"``). Nesting a worktree inside ``<PACK>/tmp/``
    shifts that ancestor chain by two levels, so the harness resolves a pack
    directory that does not exist and every test that reads the pack config
    fails in the worktree while passing in the main checkout.

    Placing each worktree as a direct sibling of the project root keeps the
    ancestor depth identical to the main checkout, so a project's own path
    discovery keeps working whether it runs in a worktree or not.
    """
    return pack.parent.resolve()


def wt_dir(pack: Path, wb_id: str) -> Path:
    """Return the worktree checkout path for one validated workbench.

    The directory is a **direct child** of the pack's parent (dot-prefixed so a
    plain listing stays clean), which is what keeps the ancestor depth identical
    to the main checkout. See :func:`wt_root` for why that matters.
    """
    return wt_root(pack) / f".wt-{validate_wb_id(wb_id)}"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run one git command, capturing output and never raising for a bad exit."""
    try:
        return subprocess.run(
            [GIT, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        raise WorkbenchError(
            f"cannot run git ({error}); install git or drop --worktree"
        ) from error


def _git_failure(result: subprocess.CompletedProcess[str]) -> str:
    """Return the most useful one-line explanation of a failed git run."""
    for stream in (result.stderr, result.stdout):
        for line in (stream or "").splitlines():
            text = line.strip()
            if text and not text.startswith(("hint:", "Preparing worktree")):
                return text
    return f"git exited {result.returncode}"


@contextlib.contextmanager
def _git_lock(pack: Path):
    """Serialize mutating git worktree calls across concurrent agents.

    ``git worktree add`` writes into ``.git/worktrees/`` without locking that
    bookkeeping, so twenty agents creating worktrees at once can read a
    half-written ``commondir`` and fail. One flock around the mutation is cheap
    next to the git process itself and removes the race entirely.
    """
    if fcntl is None:  # pragma: no cover - platform guard
        yield
        return
    lock_dir = (pack / "tmp" / ".wtlock").resolve()
    lock_dir.mkdir(parents=True, exist_ok=True)
    handle = (lock_dir / GIT_LOCK_NAME).open("a+", encoding="utf-8")
    try:
        deadline = (
            datetime.datetime.now(datetime.UTC).timestamp() + GIT_LOCK_WAIT_SECONDS
        )
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if datetime.datetime.now(datetime.UTC).timestamp() >= deadline:
                    raise WorkbenchError(
                        f"timed out after {GIT_LOCK_WAIT_SECONDS}s waiting for the "
                        f"git worktree lock at {lock_dir}; another agent is stuck "
                        "creating a worktree — check `git worktree list`"
                    ) from None
                time.sleep(0.02)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def find_git_root(project_root: Path) -> Path:
    """Return the enclosing git worktree root of *project_root*, or raise.

    Walking up from the project root rather than assuming the root *is* the
    repository keeps a project configured as a subdirectory of a monorepo
    working.
    """
    here = project_root.resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists():
            return candidate
    raise WorkbenchError(
        f"cannot create a worktree: {here} is not inside a git repository "
        "(no .git found in it or any parent) — run `git init` there, point "
        "project_root at a checkout, or create the workbench without --worktree"
    )


def resolve_base_ref(git_root: Path, base_ref: str = "") -> str:
    """Resolve *base_ref* to a commit SHA, defaulting to ``HEAD``."""
    wanted = base_ref.strip() or DEFAULT_BASE_REF
    result = _git(["rev-parse", "--verify", f"{wanted}^{{commit}}"], git_root)
    if result.returncode != 0:
        raise WorkbenchError(
            f"cannot resolve base ref {wanted!r} in {git_root}: "
            f"{_git_failure(result)} — pass --base-ref with a ref that exists "
            "there (try `git -C <project> rev-parse --verify HEAD`)"
        )
    return result.stdout.strip()


def _create_worktree(pack: Path, git_root: Path, wt_path: Path, base_ref: str) -> str:
    """Create (or reuse) a detached worktree at *wt_path*; return its commit SHA.

    Re-running ``create`` for the same workbench is idempotent: an existing
    checkout already at the requested commit is reused untouched, so an agent's
    uncommitted work is never thrown away by a repeated ``create``.
    """
    with _git_lock(pack):
        return _create_worktree_locked(git_root, wt_path, base_ref)


def _create_worktree_locked(git_root: Path, wt_path: Path, base_ref: str) -> str:
    """The body of :func:`_create_worktree`; caller holds the git lock."""
    commit = resolve_base_ref(git_root, base_ref)
    if wt_path.exists() and wt_path.is_dir():
        current = _git(["rev-parse", "HEAD"], wt_path)
        if current.returncode == 0 and current.stdout.strip() == commit:
            return commit
        # Stale, moved, or foreign checkout: reclaim the path.
        _git(["worktree", "remove", "--force", str(wt_path)], git_root)
        shutil.rmtree(wt_path, ignore_errors=True)
        _git(["worktree", "prune"], git_root)
    elif wt_path.exists():
        # A file, or a directory without a usable checkout, sits in the way.
        _git(["worktree", "remove", "--force", str(wt_path)], git_root)
        _git(["worktree", "prune"], git_root)
        if wt_path.is_dir():
            shutil.rmtree(wt_path, ignore_errors=True)
        else:
            wt_path.unlink(missing_ok=True)
    try:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise WorkbenchError(
            f"cannot create the worktree root {wt_path.parent}: {error} — "
            "remove whatever file is in the way of <PACK PARENT>/.wt-<wb-id> or pass a "
            "different pack root"
        ) from error
    result = _git(["worktree", "add", "--detach", str(wt_path), commit], git_root)
    if result.returncode != 0:
        # Never leave a partially created checkout behind.
        shutil.rmtree(wt_path, ignore_errors=True)
        _git(["worktree", "prune"], git_root)
        raise WorkbenchError(
            f"git worktree add failed for {wt_path}: {_git_failure(result)}"
        )
    head = _git(["rev-parse", "HEAD"], wt_path)
    if head.returncode != 0:
        shutil.rmtree(wt_path, ignore_errors=True)
        _git(["worktree", "prune"], git_root)
        raise WorkbenchError(
            f"worktree {wt_path} created but `git rev-parse HEAD` failed: "
            f"{_git_failure(head)}"
        )
    return head.stdout.strip()


def _remove_worktree(pack: Path, project_root: Path, wt_path: Path) -> bool:
    """Best-effort removal of one worktree; never raises, never crashes clean."""
    if not project_root.is_dir():
        shutil.rmtree(wt_path, ignore_errors=True)
        return False
    try:
        git_root = find_git_root(project_root)
    except WorkbenchError:
        shutil.rmtree(wt_path, ignore_errors=True)
        return False
    try:
        with _git_lock(pack):
            return _remove_worktree_locked(git_root, wt_path)
    except WorkbenchError:
        # Lock contention or a wedged repo must never block cleanup.
        shutil.rmtree(wt_path, ignore_errors=True)
        return False


def _remove_worktree_locked(git_root: Path, wt_path: Path) -> bool:
    """The body of :func:`_remove_worktree`; caller holds the git lock."""
    removed = False
    if wt_path.exists():
        result = _git(["worktree", "remove", "--force", str(wt_path)], git_root)
        removed = result.returncode == 0
        if not removed:
            # A vanished or broken checkout is still ours to delete.
            shutil.rmtree(wt_path, ignore_errors=True)
    _git(["worktree", "prune"], git_root)
    return removed


def _remove_recorded_worktree(pack: Path, meta: dict) -> bool:
    """Remove the worktree ``meta`` records, tolerating every failure mode."""
    raw = str(meta.get("worktree_path") or "").strip()
    if not raw:
        return False
    wt_path = Path(raw).expanduser()
    if not wt_path.is_absolute():
        wb_id = str(meta.get("wb_id") or "").strip()
        if not wb_id:
            return False
        wt_path = (wt_dir(pack, wb_id) / wt_path).resolve()
    project_name = str(meta.get("project") or "")
    try:
        project_root = _select_project(pack, project_name)[3]
    except WorkbenchError:
        shutil.rmtree(wt_path, ignore_errors=True)
        return False
    return _remove_worktree(pack, project_root, wt_path)


def _expand_token(text: str, pack: Path, project_root: Path, artifacts: Path) -> str:
    return (
        text.replace("<PACK>", str(pack))
        .replace("<PROJECT>", str(project_root))
        .replace("<ARTIFACTS>", str(artifacts))
    )


def _resolve_sidecar_root(
    entry: dict, pack: Path, project_root: Path, gates: Path
) -> Path | None:
    raw = str(entry.get("sidecar_root") or "").strip()
    if not raw:
        return None
    path = Path(_expand_token(raw, pack, project_root, gates)).expanduser()
    if not path.is_absolute():
        path = pack / path
    return path.resolve()


def _concurrency_settings(config: dict) -> tuple[int, int]:
    """Resolve ``(disk workbench cap, pytest workers per agent)``.

    v4 scales to many concurrent agents, so an omitted/``"auto"``
    ``max_agents`` no longer means the historical three-workbench demo cap:
    it opens the disk cap to :data:`DEFAULT_MAX_WORKTREES` (32) and flattens
    pytest parallelism to one worker per agent when the cap is above two
    (avoiding twenty agents × three xdist workers).  An explicit
    ``max_worktrees`` or positive integer ``max_agents`` still wins, which is
    how a small wave pins ``concurrency.max_agents: 2``.  A config with no
    ``concurrency`` section at all keeps the historical 3/3 defaults, so
    legacy fixtures that never configured concurrency stay backward
    compatible.
    """
    if "concurrency" not in config:
        return DEFAULT_MAX_AGENTS, DEFAULT_PYTEST_WORKERS
    conc = config.get("concurrency") or {}
    if not isinstance(conc, dict):
        conc = {}

    def _positive_int(value) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if value > 0 else None

    max_worktrees = _positive_int(conc.get("max_worktrees"))
    if max_worktrees is None:
        max_worktrees = _positive_int(conc.get("max_agents"))
    if max_worktrees is None:
        max_worktrees = DEFAULT_MAX_WORKTREES

    workers = _positive_int(conc.get("pytest_workers_per_agent"))
    if workers is None:
        workers = 1 if max_worktrees > 2 else DEFAULT_PYTEST_WORKERS
    return max_worktrees, workers


def _select_project(pack: Path, project: str = "") -> tuple[dict, str, dict, Path]:
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise WorkbenchError(str(error)) from error
    projects = config.get("projects") or {}
    if project:
        if project not in projects:
            known = ", ".join(sorted(projects)) or "<none>"
            raise WorkbenchError(f"unknown project {project!r}; known: {known}")
        name = project
    else:
        prior = os.environ.get(config.get("selector_env", "PACK_PROJECT"))
        try:
            name, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError as error:
            raise WorkbenchError(str(error)) from error
        finally:
            if prior is None:
                os.environ.pop(config.get("selector_env", "PACK_PROJECT"), None)
    entry = projects[name]
    project_root = (pack / str(entry["project_root"])).resolve()
    return config, name, entry, project_root


def _resolve_toolchain(
    config: dict, entry: dict, requested: str = ""
) -> tuple[str, dict]:
    toolchains = config.get("toolchains") or {}
    if requested:
        tc = toolchains.get(requested)
        if not isinstance(tc, dict):
            known = ", ".join(sorted(toolchains)) or "<none>"
            raise WorkbenchError(f"unknown toolchain {requested!r}; known: {known}")
        return requested, dict(tc)
    configured = str(entry.get("toolchain") or "").strip()
    if configured:
        tc = toolchains.get(configured)
        return configured, dict(tc) if isinstance(tc, dict) else {}
    if isinstance(toolchains.get("default"), dict):
        return "default", dict(toolchains["default"])
    return "default", {}


def _existing_wb_names(pack: Path) -> list[str]:
    root = wb_root(pack)
    if not root.is_dir():
        return []
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


# --- layout: buckets, migration, cache homes ------------------------------


def _free_name(directory: Path, name: str) -> Path:
    """Return a non-existent path in *directory* derived from *name*."""
    candidate = directory / f"{name}.legacy"
    index = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = directory / f"{name}.legacy{index}"
        index += 1
    return candidate


def _merge_tree(source: Path, destination: Path) -> None:
    """Move every entry of *source* into *destination*, never overwriting.

    A destination entry wins (the tool-owned copy is newer by construction);
    the legacy one is parked beside it as ``<name>.legacy`` so no receipt
    content is silently lost.
    """
    destination.mkdir(parents=True, exist_ok=True)
    for child in sorted(source.iterdir()):
        target = destination / child.name
        if not target.exists() and not target.is_symlink():
            shutil.move(str(child), str(target))
            continue
        if child.is_dir() and not child.is_symlink() and target.is_dir():
            _merge_tree(child, target)
            continue
        shutil.move(str(child), str(_free_name(destination, child.name)))


def migrate_workbench(pack: Path, wb_id: str) -> list[str]:
    """Move a legacy ``artifacts/`` into ``gates/`` and ``build/`` into scratch.

    Runs on load and on create, is idempotent, and returns the one-line moves it
    performed so a caller can report them. Older workbenches keep their gate
    receipts: ``artifacts/receipts/<gate>.json`` becomes
    ``gates/receipts/<gate>.json``.
    """
    wdir = wb_dir(pack, wb_id)
    if not wdir.is_dir():
        return []
    moved: list[str] = []
    for legacy_name, bucket in LEGACY_DIRS:
        legacy = wdir / legacy_name
        if not legacy.is_dir() or legacy.is_symlink():
            continue
        _merge_tree(legacy, wdir / bucket)
        shutil.rmtree(legacy, ignore_errors=True)
        moved.append(f"{legacy_name} -> {bucket}")
    return moved


def ensure_buckets(pack: Path, wb_id: str) -> Path:
    """Create the four buckets (and ``gates/receipts``) for a workbench."""
    wdir = wb_dir(pack, wb_id)
    for bucket in BUCKETS:
        (wdir / bucket).mkdir(parents=True, exist_ok=True)
    (wdir / GATES / RECEIPTS).mkdir(parents=True, exist_ok=True)
    return wdir


# --- active workbenches: a held admission slot means "in use" -------------


def active_workbenches(pack: Path) -> set[str]:
    """Workbench ids whose gate currently holds an admission slot.

    ``slots.slot_status`` reads the ``tmp/.slots/<tier>-<n>.lock`` holders, so a
    running gate no longer needs a separate marker file: the flock that keeps it
    off the CPU is also what keeps ``sf clean`` from deleting its sandbox.
    Reading the pool is best-effort — a broken slot directory must never block a
    cleanup — so any failure degrades to "nothing is active".
    """
    try:
        rows = slots_tool.slot_status(pack)
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    return {
        str(row.get("wb_id") or "")
        for row in rows
        if row.get("held") and row.get("wb_id")
    }


def _busy_names(pack: Path, *, force: bool) -> set[str]:
    """The workbench ids to skip because a gate is running in them."""
    return set() if force else active_workbenches(pack)


# --- tmp/latest/<project>: the newest workbench, addressed by project ------


def _read_wb_meta(wdir: Path) -> dict:
    """Read ``<wb>/meta.json`` without raising; ``{}`` when absent or broken."""
    try:
        loaded = json.loads((wdir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def project_workbenches(pack: Path, project: str) -> list[str]:
    """Return the workbench directory names whose ``meta.project`` matches."""
    wanted = project.strip()
    names: list[str] = []
    for name in _existing_wb_names(pack):
        meta = _read_wb_meta(wb_root(pack) / name)
        if str(meta.get("project") or "") == wanted:
            names.append(name)
    return names


def newest_workbench(
    pack: Path, project: str, *, names: list[str] | None = None
) -> str:
    """Return the newest workbench directory name for *project* (``""`` if none)."""
    wanted = project.strip()
    if not wanted:
        return ""
    candidates: list[tuple[str, float, str]] = []
    for name in _existing_wb_names(pack) if names is None else names:
        wdir = wb_root(pack) / name
        meta = _read_wb_meta(wdir)
        if str(meta.get("project") or "") != wanted:
            continue
        mtime = wdir.stat().st_mtime if wdir.exists() else 0.0
        candidates.append((str(meta.get("created_at") or ""), mtime, name))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0] == "", item[0], item[1], item[2]))
    return candidates[-1][2]


def _atomic_symlink(link: Path, target: str) -> None:
    """Create *link* -> *target* atomically (symlink + ``os.replace``)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    staged = link.parent / f".{link.name}.{os.getpid()}.tmp"
    if staged.is_symlink() or staged.exists():
        staged.unlink()
    os.symlink(target, staged)
    try:
        os.replace(staged, link)
    except OSError as error:
        staged.unlink(missing_ok=True)
        raise WorkbenchError(
            f"cannot update the latest-workbench symlink {link}: {error} — "
            "remove whatever is in the way under <PACK>/tmp/latest/"
        ) from error


def point_latest(
    pack: Path, project: str, *, names: list[str] | None = None
) -> str:
    """Point ``tmp/latest/<project>`` at the newest workbench for *project*.

    The target is **relative** (``../wb/<wb-id>``) so ``tmp/`` stays
    relocatable, and the swap is atomic. With no workbench left the stale link
    is removed. Returns the target, or ``""`` when the project has none.
    """
    if not project.strip():
        return ""
    link = latest_link(pack, project.strip())
    wb_id = newest_workbench(pack, project, names=names)
    if not wb_id:
        if link.is_symlink():
            link.unlink()
        return ""
    target = os.path.relpath(wb_root(pack) / wb_id, link.parent)
    _atomic_symlink(link, target)
    return target


# --- stray entries: advisory only, never a failure ------------------------


def _configured_project_artifacts(pack: Path) -> list[tuple[str, Path]] | None:
    """``(project, artifacts dir)`` pairs from the config, or ``None`` unreadable."""
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError:
        return None
    rows: list[tuple[str, Path]] = []
    for name, entry in sorted((config.get("projects") or {}).items()):
        if not isinstance(entry, dict) or not entry.get("project_root"):
            continue
        raw = str(entry.get("artifacts_root") or "tmp")
        path = Path(raw).expanduser()
        rows.append(
            (str(name), (path if path.is_absolute() else (pack / path)).resolve())
        )
    return rows


def project_artifact_dirs(pack: Path) -> list[tuple[str, Path]]:
    """Return the ``(project, dir)`` pairs that hold project gate scratch."""
    tmp_root = (pack / "tmp").resolve()
    configured = _configured_project_artifacts(pack)
    if configured is None:
        # No readable config: still name the obvious project scratch dirs.
        if not tmp_root.is_dir():
            return []
        return [
            (entry.name, entry.resolve())
            for entry in sorted(tmp_root.iterdir())
            if entry.is_dir()
            and not entry.is_symlink()
            and entry.name not in TMP_TOOL_ENTRIES
        ]
    rows: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for name, path in configured:
        if path in seen:
            continue
        try:
            path.relative_to(tmp_root)
        except ValueError:
            continue
        seen.add(path)
        rows.append((name, path))
    return rows


def stray_entries(pack: Path, project: str = "") -> list[str]:
    """Advisory list of entries outside the tool-owned allowlists.

    A workbench root may hold only the four buckets plus ``meta.json`` and
    ``env.sh``; a project's ``tmp/<project>/`` may hold only tool-owned gate
    state. *project* scopes both scans, so ``sf clean --project <p>`` names only
    that project's scratch. Never raises: this is a warning surface, not a gate.
    """
    rows: list[str] = []
    for name, path in project_artifact_dirs(pack):
        if project and name != project:
            continue
        if not path.is_dir():
            continue
        for entry in sorted(path.iterdir()):
            if entry.name in PROJECT_ALLOWLIST:
                continue
            rows.append(
                f"stray entry {entry} (not tool-owned under tmp/{project}/; "
                "keep project scratch inside a workbench scratch/ bucket)"
            )
    if wb_root(pack).is_dir():
        for name in _existing_wb_names(pack):
            if project:
                try:
                    meta = load_meta(pack, name)
                except WorkbenchError:
                    meta = {}
                if str(meta.get("project") or "") != project:
                    continue
            for entry in sorted((wb_root(pack) / name).iterdir()):
                if entry.name in TOOL_OWNED_ROOT:
                    continue
                rows.append(
                    f"stray entry {entry} (not tool-owned in workbench {name}; "
                    "only gates/, reports/, logs/, scratch/, meta.json, env.sh "
                    "belong there)"
                )
    return rows


def stray_warning_lines(
    entries: list[str], limit: int = MAX_STRAY_WARNINGS
) -> list[str]:
    """Format stray entries for a CLI, capped per scope to stay readable.

    Project scratch and workbench-root strays are capped separately: a workspace
    with hundreds of leftover project files must never hide the one workbench
    root entry that matters.
    """
    project = [entry for entry in entries if " in workbench " not in entry]
    workbench = [entry for entry in entries if " in workbench " in entry]
    lines: list[str] = []
    for group in (project, workbench):
        lines.extend(f"warning: {entry}" for entry in group[:limit])
        remaining = len(group) - limit
        if remaining > 0:
            lines.append(
                f"warning: ... and {remaining} more stray entries in this scope "
                "(run `sf clean --project <p>` to remove the project's scratch)"
            )
    return lines


def _active_worktree_path(pack: Path, meta: dict) -> Path | None:
    """Return the recorded worktree path of a workbench, if it still exists.

    A workbench whose checkout was deleted out from under it degrades to a
    plain sandbox: exporting a vanished ``SWARM_WORKDIR`` would send every gate
    to a directory that is not there.
    """
    raw = str(meta.get("worktree_path") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (wb_dir(pack, str(meta["wb_id"])) / path).resolve()
    return path if path.is_dir() else None


def _shared_venv(
    entry: dict, pack: Path, project_root: Path, artifacts: Path
) -> Path | None:
    """Return the one virtualenv every worktree of a project must share.

    A configured ``shared_venv`` wins (``<PACK>``/``<PROJECT>``/``<ARTIFACTS>``
    expand); otherwise an existing ``<PROJECT>/.venv`` is used. Neither present
    means the caller omits ``VIRTUAL_ENV`` rather than inventing a path.
    """
    raw = str(entry.get("shared_venv") or "").strip()
    if raw:
        return Path(_expand_token(raw, pack, project_root, artifacts)).expanduser()
    detected = project_root / ".venv"
    return detected if detected.is_dir() else None


def resolve_env_map(
    pack: Path,
    meta: dict,
    *,
    config: dict | None = None,
    base_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Build resolved environment variables and extra PATH entries for a workbench.

    The four buckets are exported as ``SWARM_GATES_DIR``, ``SWARM_REPORTS_DIR``,
    ``SWARM_LOGS_DIR``, and ``SWARM_SCRATCH_DIR``; ``SWARM_ARTIFACTS_DIR`` stays
    an alias for ``gates/`` so every existing gate keeps writing receipts there.
    The tree identity (``PACK_PROJECT``, ``SWARM_WORKTREE``, ``SWARM_WORKDIR``)
    comes from :func:`runtimeenv.runtime_env`, the same builder ``gate.py``
    calls, so a subprocess cannot inherit a different idea of which tree it
    runs in.
    Every cache points into ``<PACK>/tmp/.cache`` (pytest per workbench through
    ``PYTEST_ADDOPTS``, uv/ccache shared, ruff per workbench), so no gate ever
    leaves ``.pytest_cache``/``.ruff_cache``/``.coverage`` in a checkout.
    """
    wb_id = validate_wb_id(str(meta["wb_id"]))
    wdir = wb_dir(pack, wb_id)
    gates = (wdir / GATES).resolve()
    scratch = (wdir / SCRATCH).resolve()
    project_name = str(meta.get("project") or "")
    tc_name = str(meta.get("toolchain") or "")
    workers = str(meta.get("pytest_workers_per_agent", DEFAULT_PYTEST_WORKERS))

    cfg = config
    if cfg is None:
        try:
            cfg = packconfig.load(pack)
        except packconfig.ConfigError:
            cfg = {}
    projects = cfg.get("projects") or {}
    entry = projects.get(project_name, {}) if project_name else {}
    project_root = runtimeenv.resolve_project_root(pack, entry)
    toolchains = cfg.get("toolchains") or {}
    tc = toolchains.get(tc_name)
    tc = dict(tc) if isinstance(tc, dict) else {}

    env: dict[str, str] = {
        "SWARM_WB": wb_id,
        "SWARM_ARTIFACTS_DIR": str(gates),
        "SWARM_GATES_DIR": str(gates),
        "SWARM_REPORTS_DIR": str((wdir / REPORTS).resolve()),
        "SWARM_LOGS_DIR": str((wdir / LOGS).resolve()),
        "SWARM_SCRATCH_DIR": str(scratch),
    }
    # One builder for the tree identity, shared with `gate.py`: a vanished
    # worktree degrades to the checkout rather than exporting a dead path.
    worktree_path = _active_worktree_path(pack, meta)
    env.update(
        runtimeenv.runtime_env(pack, project_name, entry, worktree=worktree_path)
    )
    sidecar_path = _resolve_sidecar_root(entry, pack, project_root, gates)
    if sidecar_path is not None:
        env["SWARM_SIDECAR_ROOT"] = str(sidecar_path)

    isolated_venv = bool(meta.get("isolated_venv"))
    shared_venv: Path | None = None
    if isolated_venv:
        venv_dir = (wdir / "venv").resolve()
        env["VIRTUAL_ENV"] = str(venv_dir)
        env["UV_PROJECT_ENVIRONMENT"] = env["VIRTUAL_ENV"]
        env["SWARM_VENV_MODE"] = "isolated"
    else:
        shared_venv = _shared_venv(entry, pack, project_root, gates)
        if shared_venv is not None:
            env["VIRTUAL_ENV"] = str(shared_venv)
            env["UV_PROJECT_ENVIRONMENT"] = str(shared_venv)
            env["SWARM_VENV_MODE"] = "readonly"

    uv_cache = tc.get("uv_cache") or (entry.get("gate_env") or {}).get("UV_CACHE_DIR")
    env["UV_CACHE_DIR"] = (
        _expand_token(str(uv_cache), pack, project_root, gates)
        if uv_cache
        else str(uv_cache_dir(pack))
    )
    env["CCACHE_DIR"] = str(ccache_dir(pack))
    env["RUFF_CACHE_DIR"] = str(ruff_cache_dir(pack, wb_id))

    pytest_cache = pytest_cache_dir(pack, wb_id)
    cache_arg = f"-o cache_dir={pytest_cache}"
    if " " in str(pytest_cache):
        cache_arg = f'-o "cache_dir={pytest_cache}"'
    source = base_env if base_env is not None else os.environ
    inherited = str(source.get("PYTEST_ADDOPTS", "")).strip()
    env["PYTEST_ADDOPTS"] = f"{inherited} {cache_arg}".strip()

    raw_extra = tc.get("extra_path") or []
    extra_items = [raw_extra] if isinstance(raw_extra, str) else list(raw_extra)
    extra_paths = [
        _expand_token(str(item), pack, project_root, gates)
        for item in extra_items
        if str(item).strip()
    ]
    if isolated_venv:
        venv_bin = str((wdir / "venv").resolve() / "bin")
        if venv_bin not in extra_paths:
            extra_paths = [venv_bin, *extra_paths]
    if extra_paths:
        current_path = (base_env if base_env is not None else os.environ).get(
            "PATH", ""
        )
        env["PATH"] = (
            os.pathsep.join([*extra_paths, current_path])
            if current_path
            else os.pathsep.join(extra_paths)
        )

    # Prevent editable-install poisoning of a shared/isolated venv: when a venv
    # or explicit PYTHONPATH or swarm mode is active, prepend SWARM_WORKDIR so
    # worktrees never silently import the main checkout via an editable .pth.
    project_gate_env = entry.get("gate_env") or {}
    project_py = (
        str(project_gate_env.get("PYTHONPATH") or "")
        if isinstance(project_gate_env, dict)
        else ""
    )
    source_py = str(source.get("PYTHONPATH", "") or "")
    swarm_mode = str(source.get("SWARM_SWARM_MODE", "")).strip() == "1"
    if (
        isolated_venv
        or shared_venv is not None
        or project_py
        or source_py
        or swarm_mode
    ):
        py_entries: list[str] = []

        def _add_pythonpath(raw_value: object) -> None:
            for part in str(raw_value or "").split(os.pathsep):
                if part and part not in py_entries:
                    py_entries.append(part)

        _add_pythonpath(env.get("SWARM_WORKDIR", ""))
        if project_py:
            _add_pythonpath(_expand_token(project_py, pack, project_root, gates))
        _add_pythonpath(source_py)
        if py_entries:
            env["PYTHONPATH"] = os.pathsep.join(py_entries)
    if tc.get("cxx"):
        env["CXX"] = _expand_token(str(tc["cxx"]), pack, project_root, gates)
    if tc.get("cmake"):
        env["CMAKE"] = _expand_token(str(tc["cmake"]), pack, project_root, gates)
    env["SWARM_WORKERS"] = workers
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env, extra_paths


def format_env_shell(env: dict[str, str], extra_paths: list[str]) -> str:
    """Format workbench environment variables as POSIX shell exports."""
    lines: list[str] = []
    for key, value in env.items():
        if key == "PATH" and extra_paths:
            prefix = shlex.quote(os.pathsep.join(extra_paths))
            lines.append(f'export PATH={prefix}:"${{PATH:-}}"')
        else:
            lines.append(f"export {key}={shlex.quote(value)}")
    return "\n".join(lines) + "\n"


def _evict_oldest_inactive(
    pack: Path, existing: list[str], *, needed: int
) -> list[str]:
    """Remove up to *needed* oldest inactive workbenches; raise if blocked."""
    root = wb_root(pack)
    candidates: list[tuple[str, float, str]] = []
    for name in existing:
        wdir = root / name
        created = ""
        meta_path = wdir / "meta.json"
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    created = str(loaded.get("created_at") or "")
            except (OSError, ValueError):
                created = ""
        mtime = wdir.stat().st_mtime if wdir.exists() else 0.0
        candidates.append((created, mtime, name))
    candidates.sort(key=lambda item: (item[0] == "", item[0], item[1], item[2]))
    busy = active_workbenches(pack)
    candidates = [item for item in candidates if item[2] not in busy]
    if len(candidates) < needed:
        raise WorkbenchError(
            f"all {len(existing)} workbenches are in use; "
            "clean one or pass --force"
        )
    evicted: list[str] = []
    projects: set[str] = set()
    for _, _, name in candidates[:needed]:
        # Eviction must release the git worktree too, or repo admin entries pile up.
        try:
            meta = load_meta(pack, name)
        except WorkbenchError:
            meta = {}
        project = str(meta.get("project") or "")
        if project:
            projects.add(project)
        _remove_recorded_worktree(pack, meta)
        shutil.rmtree(root / name, ignore_errors=True)
        evicted.append(name)
    for project in projects:
        point_latest(pack, project)
    return evicted


def _create_isolated_venv(venv_dir: Path) -> None:
    """Create one workbench-local virtualenv (idempotent).

    Prefer ``uv venv`` when uv is installed because it is dramatically faster
    for high-concurrency waves; fall back to the stdlib ``venv`` module when
    uv is absent.  An existing usable environment is left untouched so a
    repeated ``create`` never wipes an agent's installed packages.
    """
    if venv_dir.is_dir() and (
        (venv_dir / "bin" / "python").exists()
        or (venv_dir / "Scripts" / "python.exe").exists()
    ):
        return
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv")
    attempts: list[list[str]] = []
    if uv:
        attempts.append([uv, "venv", str(venv_dir)])
    attempts.append([sys.executable, "-m", "venv", str(venv_dir)])
    last_reason = ""
    for command in attempts:
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, check=False
            )
        except OSError as error:
            last_reason = str(error)
            continue
        if result.returncode == 0:
            return
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        last_reason = detail[-1] if detail else f"exited {result.returncode}"
    raise WorkbenchError(
        f"cannot create isolated virtualenv {venv_dir}: {last_reason}"
    )


def create_workbench(
    pack: Path,
    wb_id: str,
    *,
    project: str = "",
    toolchain: str = "",
    force: bool = False,
    evict_inactive: bool = False,
    worktree: bool = False,
    base_ref: str = "",
    isolated_venv: bool = False,
) -> dict:
    """Create a workbench directory (and optionally a git worktree) with ``meta.json``.

    ``worktree`` requests a detached checkout under ``<PACK PARENT>/.wt-<wb-id>``;
    a project configured ``worktree_mode: true`` implies it. ``base_ref`` is the
    commit-ish to check out and defaults to ``HEAD``.  ``isolated_venv`` creates
    a per-workbench virtualenv at ``<wb>/venv`` instead of sharing the
    project's venv read-only.
    """
    clean_id = validate_wb_id(wb_id)
    config, project_name, entry, project_root = _select_project(pack, project)
    max_agents, workers = _concurrency_settings(config)
    existing = _existing_wb_names(pack)
    evicted: list[str] = []
    if clean_id not in existing and len(existing) >= max_agents and not force:
        if evict_inactive:
            evicted = _evict_oldest_inactive(
                pack, existing, needed=len(existing) - max_agents + 1
            )
        else:
            raise WorkbenchError(
                f"concurrency cap reached ({len(existing)}/{max_agents} workbenches); "
                "clean one or pass --evict-inactive"
            )
    tc_name, _ = _resolve_toolchain(config, entry, toolchain)
    use_worktree = bool(worktree or entry.get("worktree_mode"))

    # Build the worktree first: a git failure must not leave a half-written
    # workbench (nor disturb an existing one) behind.
    worktree_path: Path | None = None
    base_head = ""
    if use_worktree:
        git_root = find_git_root(project_root)
        wt_path = wt_dir(pack, clean_id)
        base_head = _create_worktree(pack, git_root, wt_path, base_ref)
        worktree_path = wt_path

    wdir = wb_dir(pack, clean_id)
    migrated = migrate_workbench(pack, clean_id)
    ensure_buckets(pack, clean_id)
    if isolated_venv:
        _create_isolated_venv((wdir / "venv").resolve())

    meta_path = wdir / "meta.json"
    created_at = _utc_now()
    if meta_path.is_file():
        try:
            old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(old_meta, dict) and old_meta.get("created_at"):
                created_at = str(old_meta["created_at"])
        except (OSError, ValueError):
            pass

    meta = {
        "wb_id": clean_id,
        "project": project_name,
        "toolchain": tc_name,
        "created_at": created_at,
        "max_agents": max_agents,
        "pytest_workers_per_agent": workers,
    }
    if worktree_path is not None:
        meta["worktree_path"] = str(worktree_path)
        meta["base_head"] = base_head
    if isolated_venv:
        meta["isolated_venv"] = True
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    env, extra_paths = resolve_env_map(pack, meta, config=config)
    env_sh = "#!/usr/bin/env bash\n" + format_env_shell(env, extra_paths)
    env_sh_path = wdir / "env.sh"
    env_sh_path.write_text(env_sh, encoding="utf-8")
    env_sh_path.chmod(0o755)
    latest = point_latest(pack, project_name)
    return {
        **meta,
        "path": str(wdir),
        "env": env,
        "evicted": evicted,
        "migrated": migrated,
        "latest": latest,
    }


def load_meta(pack: Path, wb_id: str) -> dict:
    """Load ``meta.json`` for an existing workbench (migrating a legacy layout)."""
    wdir = wb_dir(pack, wb_id)
    meta_path = wdir / "meta.json"
    if not wdir.is_dir() or not meta_path.is_file():
        raise WorkbenchError(f"workbench not found: {wb_id}")
    migrate_workbench(pack, wb_id)
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise WorkbenchError(f"cannot read {meta_path}: {error}") from error
    if not isinstance(data, dict):
        raise WorkbenchError(f"{meta_path}: invalid metadata")
    return data


def list_workbenches(pack: Path) -> list[dict]:
    """Return status rows for every workbench under ``tmp/wb/``.

    A row also reports the bucket ``stray`` entries (advisory) so ``wb status``
    names anything that does not belong inside a workbench root.
    """
    root = wb_root(pack)
    if not root.is_dir():
        return []
    rows: list[dict] = []
    for name in _existing_wb_names(pack):
        wdir = root / name
        migrate_workbench(pack, name)
        meta_path = wdir / "meta.json"
        meta: dict = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}
        disk_bytes = sum(
            item.stat().st_size
            for item in wdir.rglob("*")
            if item.is_file() and not item.is_symlink()
        )
        receipts_dir = wdir / GATES / RECEIPTS
        receipt_count = (
            len(list(receipts_dir.glob("*.json"))) if receipts_dir.is_dir() else 0
        )
        stray = sorted(
            entry.name for entry in wdir.iterdir() if entry.name not in TOOL_OWNED_ROOT
        )
        rows.append(
            {
                "wb_id": str(meta.get("wb_id") or name),
                "name": name,
                "project": str(meta.get("project") or ""),
                "toolchain": str(meta.get("toolchain") or ""),
                "created_at": str(meta.get("created_at") or ""),
                "disk_bytes": disk_bytes,
                "receipt_count": receipt_count,
                "worktree": bool(str(meta.get("worktree_path") or "").strip()),
                "worktree_path": str(meta.get("worktree_path") or ""),
                "stray": stray,
                "path": str(wdir),
            }
        )
    return rows


def clean_workbenches(
    pack: Path,
    wb_id: str | None = None,
    *,
    clean_all: bool = False,
    force: bool = False,
    project: str = "",
) -> list[str]:
    """Remove a specific workbench, one project's workbenches, or all of them.

    A workbench whose gate currently holds an admission slot is *active*: it is
    skipped unless ``force``. A recorded git worktree is released first
    (``worktree remove --force`` then ``worktree prune``) so removing the folder
    never orphans a checkout. Every git step is best-effort: a vanished worktree
    or a project that is no longer a repository must not make cleanup fail.
    ``project`` selects every inactive workbench whose ``meta.json`` names that
    project, which is what ``sf clean --project`` needs;
    ``tmp/latest/<project>`` is repointed (or dropped) afterwards so it can
    never dangle.
    """
    busy = _busy_names(pack, force=force)
    if wb_id:
        clean_id = validate_wb_id(wb_id)
        wdir = wb_dir(pack, clean_id)
        if not wdir.is_dir():
            raise WorkbenchError(f"workbench not found: {clean_id}")
        if clean_id in busy:
            raise WorkbenchError(
                f"workbench {clean_id!r} is in use: a gate holds an admission "
                "slot for it; pass --force to remove"
            )
        meta = load_meta(pack, clean_id)
        _remove_recorded_worktree(pack, meta)
        shutil.rmtree(wdir, ignore_errors=True)
        point_latest(pack, str(meta.get("project") or ""))
        return [clean_id]
    if clean_all or project.strip():
        root = wb_root(pack)
        if not root.is_dir():
            return []
        if project.strip():
            names = project_workbenches(pack, project)
        else:
            names = _existing_wb_names(pack)
        names = [name for name in names if name not in busy]
        removed: list[str] = []
        touched: set[str] = set()
        for name in names:
            try:
                meta = load_meta(pack, name)
            except WorkbenchError:
                meta = {}
            touched_project = str(meta.get("project") or project or "")
            if touched_project:
                touched.add(touched_project)
            _remove_recorded_worktree(pack, meta)
            shutil.rmtree(root / name, ignore_errors=True)
            removed.append(name)
        for touched_project in touched:
            point_latest(pack, touched_project)
        return removed
    raise WorkbenchError("specify <wb-id>, --project <p>, or --all")


def _human_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workbench.py",
        description=(
            "Manage per-agent folder sandboxes under tmp/wb/ and optional "
            "ephemeral git worktrees beside the pack."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="create an isolated workbench folder")
    p_create.add_argument("wb_id", help="workbench identifier (e.g. T01 or goal-T01)")
    p_create.add_argument(
        "--project", default="", help="project name; default: selected"
    )
    p_create.add_argument("--toolchain", default="", help="toolchain name override")
    p_create.add_argument(
        "--force", action="store_true", help="bypass concurrency cap check"
    )
    p_create.add_argument(
        "--evict-inactive",
        action="store_true",
        help="evict oldest inactive workbench when at concurrency cap",
    )
    p_create.add_argument(
        "--worktree",
        action="store_true",
        help="also create a detached git worktree at <PACK PARENT>/.wt-<wb-id>",
    )
    p_create.add_argument(
        "--base-ref",
        default="",
        help="commit-ish the worktree checks out (default: HEAD)",
    )
    p_create.add_argument(
        "--isolated-venv",
        action="store_true",
        help="create a per-workbench virtualenv at <wb>/venv",
    )
    p_create.add_argument("--json", action="store_true", help="output JSON")

    p_env = sub.add_parser("env", help="print resolved workbench environment")
    p_env.add_argument("wb_id", help="workbench identifier")
    mode = p_env.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="print environment as JSON")
    mode.add_argument(
        "--shell", action="store_true", help="print POSIX shell exports (default)"
    )

    p_status = sub.add_parser("status", help="list existing workbenches")
    p_status.add_argument("--json", action="store_true", help="output JSON")

    p_clean = sub.add_parser(
        "clean", help="remove one workbench, one project's workbenches, or all"
    )
    p_clean.add_argument("wb_id", nargs="?", default="", help="workbench identifier")
    p_clean.add_argument(
        "--all", action="store_true", help="remove all inactive workbenches"
    )
    p_clean.add_argument(
        "--project",
        default="",
        help="remove every workbench whose meta.json names this project",
    )
    p_clean.add_argument(
        "--force", action="store_true", help="remove even if the workbench is still in use"
    )
    p_clean.add_argument("--json", action="store_true", help="output JSON")
    return parser


def _format_workbench_error(error: WorkbenchError) -> str:
    """Wrap a WorkbenchError with expectation and next-command guidance."""
    text = str(error)
    lower = text.lower()
    if "workbench not found" in lower or "unknown workbench" in lower or "not found" in lower:
        names = _existing_wb_names(PACK)
        listed = ", ".join(names) if names else "none"
        return packconfig.format_cli_error(
            "workbench",
            f"{text} (existing workbenches: {listed})",
            expected="existing workbench created via sf wb create",
            next_cmd=(
                "python3 tools/sf.py wb create <wb-id> --project <p> --worktree"
            ),
        )
    if "concurrency cap reached" in lower or "workbenches are in use" in lower:
        return packconfig.format_cli_error(
            "workbench",
            text,
            expected="available concurrency slot for a new workbench",
            next_cmd=(
                "python3 tools/sf.py wb status --project <p> "
                "(or: python3 tools/sf.py capacity --json)"
            ),
        )
    if "exists" in lower and "workbench" in lower:
        return packconfig.format_cli_error(
            "workbench",
            text,
            expected="existing workbench inspected or cleaned instead of recreated",
            next_cmd=(
                "python3 tools/sf.py wb status --project <p> "
                "(or: python3 tools/sf.py wb clean <wb-id>)"
            ),
        )
    return packconfig.format_cli_error("workbench", text)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create_workbench(
                PACK,
                args.wb_id,
                project=args.project,
                toolchain=args.toolchain,
                force=args.force,
                evict_inactive=args.evict_inactive,
                worktree=args.worktree,
                base_ref=args.base_ref,
                isolated_venv=args.isolated_venv,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                where = (
                    f", worktree={result['worktree_path']}"
                    if result.get("worktree_path")
                    else ""
                )
                print(
                    f"workbench {result['wb_id']} ready: {result['path']} "
                    f"(project={result['project']}, toolchain={result['toolchain']}, "
                    f"workers={result['pytest_workers_per_agent']}{where})"
                )
            return 0

        if args.command == "env":
            meta = load_meta(PACK, args.wb_id)
            env, extra_paths = resolve_env_map(PACK, meta)
            point_latest(PACK, str(meta.get("project") or ""))
            if args.json:
                print(json.dumps(env, indent=2))
            else:
                print(format_env_shell(env, extra_paths), end="")
            return 0

        if args.command == "status":
            rows = list_workbenches(PACK)
            warnings = stray_entries(PACK)
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            for line in stray_warning_lines(warnings):
                print(line)
            if not rows:
                print("No workbenches.")
                return 0
            print("| WB | Project | Toolchain | Size | Receipts | Worktree |")
            print("|---|---|---|---|---|---|---|")
            for row in rows:
                wt = f"`{row['worktree_path']}`" if row.get("worktree_path") else "-"
                marker = " *" if row.get("stray") else ""
                print(
                    f"| {row['wb_id']}{marker} | {row['project'] or '-'} | "
                    f"{row['toolchain'] or '-'} | {_human_size(row['disk_bytes'])} | "
                    f"{row['receipt_count']} | "
                    f"{wt} |"
                )
            if any(row.get("stray") for row in rows):
                print("\n* stray entries in the workbench root (see warnings above)")
            return 0

        if args.command == "clean":
            warnings = stray_entries(PACK)
            if args.wb_id:
                requested = [args.wb_id]
            elif args.project:
                requested = project_workbenches(PACK, args.project)
            elif args.all:
                requested = _existing_wb_names(PACK)
            else:
                requested = []
            busy = set() if args.force else active_workbenches(PACK)
            removed = clean_workbenches(
                PACK,
                args.wb_id or None,
                clean_all=args.all,
                force=args.force,
                project=args.project,
            )
            for line in stray_warning_lines(warnings):
                print(line, file=sys.stderr)
            for name in requested:
                if name in busy and name not in removed:
                    print(
                        f"active: {name} skipped (a gate holds an admission slot; "
                        "pass --force)",
                        file=sys.stderr,
                    )
            if args.json:
                print(json.dumps({"removed": removed}, indent=2))
            elif removed:
                print(f"removed: {', '.join(removed)}")
            else:
                print("clean: no inactive workbenches to remove")
            return 0
    except WorkbenchError as error:
        print(_format_workbench_error(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
