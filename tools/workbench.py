#!/usr/bin/env python3
"""Manage per-agent folder sandboxes and ephemeral git worktrees.

    python3 tools/workbench.py create <wb-id> [--project <p>] [--toolchain <t>]
                                      [--worktree] [--base-ref <ref>]
    python3 tools/workbench.py env <wb-id> [--json | --shell]
    python3 tools/workbench.py status [--json]
    python3 tools/workbench.py clean [<wb-id> | --all]

A workbench isolates ``artifacts``, ``build``, and ``scratch`` under
``<PACK>/tmp/wb/<wb-id>`` and resolves toolchain and concurrency environment
variables from ``packconfig``. With ``--worktree`` (or a project configured
``worktree_mode: true``) it also gets a detached checkout at
``<PACK PARENT>/.wt-<wb-id>``, so an agent edits real files without touching the
main checkout or another agent's tree. Twenty worktrees share one virtualenv
and one build cache through the exported ``VIRTUAL_ENV``, ``UV_CACHE_DIR``, and
``CCACHE_DIR``.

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

import packconfig

DEFAULT_MAX_AGENTS = 3
DEFAULT_PYTEST_WORKERS = 3
GIT = "git"
DEFAULT_BASE_REF = "HEAD"
# git's own per-repo bookkeeping (.git/worktrees/) is not concurrency-safe, so
# every mutating worktree call is serialized through this lock file.
GIT_LOCK_NAME = ".git-worktree.lock"
GIT_LOCK_WAIT_SECONDS = 120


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


def wb_root(pack: Path) -> Path:
    """Return the root folder containing all workbenches."""
    return (pack / "tmp" / "wb").resolve()


def wb_dir(pack: Path, wb_id: str) -> Path:
    """Return the directory for one validated workbench."""
    return wb_root(pack) / validate_wb_id(wb_id)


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


def _concurrency_settings(config: dict) -> tuple[int, int]:
    conc = config.get("concurrency") or {}
    max_agents = max(1, int(conc.get("max_agents", DEFAULT_MAX_AGENTS)))
    workers = max(1, int(conc.get("pytest_workers_per_agent", DEFAULT_PYTEST_WORKERS)))
    return max_agents, workers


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
    """Build resolved environment variables and extra PATH entries for a workbench."""
    wb_id = validate_wb_id(str(meta["wb_id"]))
    wdir = wb_dir(pack, wb_id)
    artifacts = (wdir / "artifacts").resolve()
    scratch = (wdir / "scratch").resolve()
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
    raw_root = entry.get("project_root")
    project_root = (pack / str(raw_root)).resolve() if raw_root else pack.resolve()
    toolchains = cfg.get("toolchains") or {}
    tc = toolchains.get(tc_name)
    tc = dict(tc) if isinstance(tc, dict) else {}

    env: dict[str, str] = {
        "SWARM_WB": wb_id,
        "SWARM_ARTIFACTS_DIR": str(artifacts),
    }
    if project_name:
        env["PACK_PROJECT"] = project_name

    worktree_path = _active_worktree_path(pack, meta)
    if worktree_path is not None:
        env["SWARM_WORKTREE"] = str(worktree_path)
        # Gates and agents read SWARM_WORKDIR: the tree to edit and run in.
        env["SWARM_WORKDIR"] = str(worktree_path)
    else:
        env["SWARM_WORKDIR"] = str(project_root)

    shared_venv = _shared_venv(entry, pack, project_root, artifacts)
    if shared_venv is not None:
        env["VIRTUAL_ENV"] = str(shared_venv)
        env["UV_PROJECT_ENVIRONMENT"] = str(shared_venv)

    uv_cache = tc.get("uv_cache") or (entry.get("gate_env") or {}).get("UV_CACHE_DIR")
    env["UV_CACHE_DIR"] = (
        _expand_token(str(uv_cache), pack, project_root, artifacts)
        if uv_cache
        else str((pack / "tmp" / "uvcache").resolve())
    )
    env["CCACHE_DIR"] = str((pack / "tmp" / "ccache").resolve())
    env["RUFF_CACHE_DIR"] = str((scratch / ".ruff_cache").resolve())

    raw_extra = tc.get("extra_path") or []
    extra_items = [raw_extra] if isinstance(raw_extra, str) else list(raw_extra)
    extra_paths = [
        _expand_token(str(item), pack, project_root, artifacts)
        for item in extra_items
        if str(item).strip()
    ]
    if extra_paths:
        current_path = (base_env if base_env is not None else os.environ).get(
            "PATH", ""
        )
        env["PATH"] = (
            os.pathsep.join([*extra_paths, current_path])
            if current_path
            else os.pathsep.join(extra_paths)
        )
    if tc.get("cxx"):
        env["CXX"] = _expand_token(str(tc["cxx"]), pack, project_root, artifacts)
    if tc.get("cmake"):
        env["CMAKE"] = _expand_token(str(tc["cmake"]), pack, project_root, artifacts)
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
    if len(candidates) < needed:
        raise WorkbenchError(
            f"all {len(existing)} workbenches are in use; "
            "clean one or pass --force"
        )
    evicted: list[str] = []
    for _, _, name in candidates[:needed]:
        # Eviction must release the git worktree too, or repo admin entries pile up.
        try:
            meta = load_meta(pack, name)
        except WorkbenchError:
            meta = {}
        _remove_recorded_worktree(pack, meta)
        shutil.rmtree(root / name, ignore_errors=True)
        evicted.append(name)
    return evicted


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
) -> dict:
    """Create a workbench directory (and optionally a git worktree) with ``meta.json``.

    ``worktree`` requests a detached checkout under ``<PACK PARENT>/.wt-<wb-id>``;
    a project configured ``worktree_mode: true`` implies it. ``base_ref`` is the
    commit-ish to check out and defaults to ``HEAD``.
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
    for sub in ("artifacts/receipts", "build", "scratch"):
        (wdir / sub).mkdir(parents=True, exist_ok=True)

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
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    env, extra_paths = resolve_env_map(pack, meta, config=config)
    env_sh = "#!/usr/bin/env bash\n" + format_env_shell(env, extra_paths)
    env_sh_path = wdir / "env.sh"
    env_sh_path.write_text(env_sh, encoding="utf-8")
    env_sh_path.chmod(0o755)
    return {**meta, "path": str(wdir), "env": env, "evicted": evicted}


def load_meta(pack: Path, wb_id: str) -> dict:
    """Load ``meta.json`` for an existing workbench."""
    wdir = wb_dir(pack, wb_id)
    meta_path = wdir / "meta.json"
    if not wdir.is_dir() or not meta_path.is_file():
        raise WorkbenchError(f"workbench not found: {wb_id}")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise WorkbenchError(f"cannot read {meta_path}: {error}") from error
    if not isinstance(data, dict):
        raise WorkbenchError(f"{meta_path}: invalid metadata")
    return data


def list_workbenches(pack: Path) -> list[dict]:
    """Return status rows for every workbench under ``tmp/wb/``."""
    root = wb_root(pack)
    if not root.is_dir():
        return []
    rows: list[dict] = []
    for name in _existing_wb_names(pack):
        wdir = root / name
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
        receipts_dir = wdir / "artifacts" / "receipts"
        receipt_count = (
            len(list(receipts_dir.glob("*.json"))) if receipts_dir.is_dir() else 0
        )
        rows.append(
            {
                "wb_id": str(meta.get("wb_id") or name),
                "project": str(meta.get("project") or ""),
                "toolchain": str(meta.get("toolchain") or ""),
                "created_at": str(meta.get("created_at") or ""),
                "disk_bytes": disk_bytes,
                "receipt_count": receipt_count,
                "worktree": bool(str(meta.get("worktree_path") or "").strip()),
                "worktree_path": str(meta.get("worktree_path") or ""),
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
) -> list[str]:
    """Remove a specific workbench or all inactive workbenches.

    A recorded git worktree is released first (``worktree remove --force`` then
    ``worktree prune``) so removing the folder never orphans a checkout. Every
    git step is best-effort: a vanished worktree or a project that is no longer
    a repository must not make cleanup fail.
    """
    active: set[str] = set()
    if wb_id:
        clean_id = validate_wb_id(wb_id)
        wdir = wb_dir(pack, clean_id)
        if not wdir.is_dir():
            raise WorkbenchError(f"workbench not found: {clean_id}")
        if clean_id in active:
            raise WorkbenchError(
                f"workbench {clean_id!r} is in use; pass --force to remove"
            )
        _remove_recorded_worktree(pack, load_meta(pack, clean_id))
        shutil.rmtree(wdir, ignore_errors=True)
        return [clean_id]
    if clean_all:
        root = wb_root(pack)
        if not root.is_dir():
            return []
        removed: list[str] = []
        for name in _existing_wb_names(pack):
            if name in active:
                continue
            try:
                meta = load_meta(pack, name)
            except WorkbenchError:
                meta = {}
            _remove_recorded_worktree(pack, meta)
            shutil.rmtree(root / name, ignore_errors=True)
            removed.append(name)
        return removed
    raise WorkbenchError("specify <wb-id> or --all")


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
        "clean", help="remove one workbench or all inactive workbenches"
    )
    p_clean.add_argument("wb_id", nargs="?", default="", help="workbench identifier")
    p_clean.add_argument(
        "--all", action="store_true", help="remove all inactive workbenches"
    )
    p_clean.add_argument(
        "--force", action="store_true", help="remove even if the workbench is still in use"
    )
    p_clean.add_argument("--json", action="store_true", help="output JSON")
    return parser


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
            if args.json:
                print(json.dumps(env, indent=2))
            else:
                print(format_env_shell(env, extra_paths), end="")
            return 0

        if args.command == "status":
            rows = list_workbenches(PACK)
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            if not rows:
                print("No workbenches.")
                return 0
            print("| WB | Project | Toolchain | Size | Receipts | Worktree |")
            print("|---|---|---|---|---|---|---|")
            for row in rows:
                wt = f"`{row['worktree_path']}`" if row.get("worktree_path") else "-"
                print(
                    f"| {row['wb_id']} | {row['project'] or '-'} | "
                    f"{row['toolchain'] or '-'} | {_human_size(row['disk_bytes'])} | "
                    f"{row['receipt_count']} | "
                    f"{wt} |"
                )
            return 0

        if args.command == "clean":
            removed = clean_workbenches(
                PACK,
                args.wb_id or None,
                clean_all=args.all,
                force=args.force,
            )
            if args.json:
                print(json.dumps({"removed": removed}, indent=2))
            elif removed:
                print(f"removed: {', '.join(removed)}")
            else:
                print("clean: no inactive workbenches to remove")
            return 0
    except WorkbenchError as error:
        print(f"workbench: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
