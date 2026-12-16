#!/usr/bin/env python3
"""Self-contained sidecar vault CLI for SwarmForge Lite.

    python3 tools/vault.py init <project> [--path <dir>] [--git] [--dry-run] [--json]
    python3 tools/vault.py status [--project <p>] [--json]
    python3 tools/vault.py audit [--project <p>] [--json]
    python3 tools/vault.py sync [--project <p>] [--base-ref HEAD] [--fetch]
                                [--mark] [--ack <summary>] [--verify] [--force]
                                [--diff] [--strict] [--json]

A sidecar vault is the project's design, specs, features, and acceptance runner
living *outside* the target application repository, under
``<pack>/local/vault/<project>`` (or an explicit ``sidecar_root``).  The target
checkout stays a pure application repo: no ``design/``, ``docs/specs/``,
``AGENTS.md``, or ``.swarmforge.json`` could ever leak into it because every
scaffold write is rooted at the vault directory.

``audit_repo_zero_leak`` proves that invariant against both tracked files and
working-tree dirty/untracked files, so a stray sidecar artifact in the app repo
fails loudly before it gets committed.

Pure Python 3.11+ stdlib only.
"""

from __future__ import annotations

import argparse
import fnmatch
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

DESIGN_FILES = ("overlay.json", "runtime.json", "policy.json")
DEFAULT_SIDECAR_FORBIDDEN_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "AGENTS.md",
    "PROJECT.md",
    ".swarmforge.json",
    ".swarmforge/",
)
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

_DESIGN_STUBS = {
    "overlay.json": {
        "nodes": [],
        "edges": [],
        "annotations": {},
    },
    "runtime.json": {
        "title": "<project> — runtime architecture",
        "canvas": [1200, 700],
        "zones": [],
        "nodes": [],
        "edges": [],
    },
    "policy.json": {
        "title": "<project>",
        "root": "app",
        "prefix": "",
        "order": [],
        "levels": [],
        "foreign": [],
        "edge_kinds": {},
        "omit": [],
        "proposals": [],
    },
}

_ACCEPTANCE_TEMPLATE = '''#!/usr/bin/env python3
"""Standalone sidecar acceptance runner (stdlib only).

Run inside a sidecar vault or with ``SWARM_SIDECAR_ROOT`` pointing at it:

- prepends ``SWARM_WORKDIR`` (an active worktree) to ``sys.path`` so tests
  exercise the worktree rather than the main checkout;
- discovers ``*.feature`` files under ``<sidecar>/features``;
- writes its report under ``SWARM_ARTIFACTS_DIR`` (default: ``<sidecar>/tmp``),
  never into the target application repository.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _prepend(path: str) -> None:
    if path and path not in sys.path:
        sys.path.insert(0, path)


WORKDIR = os.environ.get("SWARM_WORKDIR", "").strip()
WORKDIR_PATH = str(Path(WORKDIR).expanduser().resolve()) if WORKDIR else ""
if WORKDIR_PATH:
    _prepend(WORKDIR_PATH)

HERE = Path(__file__).resolve().parent
SIDECAR_ROOT = Path(
    os.environ.get("SWARM_SIDECAR_ROOT", "").strip() or HERE.parent
).expanduser().resolve()
FEATURES_DIR = SIDECAR_ROOT / "features"
ARTIFACTS_DIR = Path(
    os.environ.get("SWARM_ARTIFACTS_DIR", "").strip() or (HERE.parent / "tmp")
).expanduser().resolve()


def discover_features() -> list[Path]:
    if not FEATURES_DIR.is_dir():
        return []
    return sorted(FEATURES_DIR.rglob("*.feature"))


def select_features(features: list[Path], tag: str) -> list[Path]:
    if not tag:
        return list(features)
    needle = tag if tag.startswith("@") else "@" + tag
    selected: list[Path] = []
    for item in features:
        try:
            text = item.read_text(encoding="utf-8")
        except OSError:
            continue
        if needle in text:
            selected.append(item)
    return selected


def main() -> int:
    tag = os.environ.get("SWARM_ACCEPTANCE_TAG", "").strip()
    raw_workers = os.environ.get("SWARM_WORKERS", "").strip()
    try:
        workers = max(1, int(raw_workers)) if raw_workers else 1
    except ValueError:
        workers = 1

    features = discover_features()
    selected = select_features(features, tag)
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "ok": True,
        "workdir": WORKDIR_PATH,
        "workdir_prepended": bool(WORKDIR_PATH and WORKDIR_PATH in sys.path),
        "sidecar_root": str(SIDECAR_ROOT),
        "artifacts_dir": str(ARTIFACTS_DIR),
        "workers": workers,
        "acceptance_tag": tag,
        "features_dir": str(FEATURES_DIR),
        "features": [
            path.relative_to(FEATURES_DIR).as_posix() for path in features
        ],
        "selected_features": [
            path.relative_to(FEATURES_DIR).as_posix() for path in selected
        ],
    }
    report_path = ARTIFACTS_DIR / "acceptance_report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\\n", encoding="utf-8")
    print(
        f"acceptance: {len(features)} feature file(s) discovered, "
        f"{len(selected)} selected (workers={workers}, tag={tag or '-'}) "
        f"-> {report_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


class VaultError(RuntimeError):
    """Raised when a sidecar vault path or scaffold is invalid."""


def _validate_project_name(project_name: str) -> str:
    name = project_name if isinstance(project_name, str) else ""
    if not name:
        raise VaultError("project name must be non-empty")
    if any(ch.isspace() for ch in name):
        raise VaultError(f"project name {project_name!r} must not contain whitespace")
    if "/" in name or "\\" in name:
        raise VaultError(f"project name {project_name!r} must not contain path separators")
    if ".." in name:
        raise VaultError(f"project name {project_name!r} must not contain '..'")
    if name.startswith("."):
        raise VaultError(f"project name {project_name!r} must not start with '.'")
    return name


def default_vault_path(pack: Path, project_name: str) -> Path:
    """Return the canonical sidecar vault path for one project."""
    name = _validate_project_name(project_name)
    return (Path(pack) / "local" / "vault" / name).resolve()


def _render_design_template(filename: str, raw: str, project_name: str) -> str:
    rendered = raw.replace("<project>", project_name)
    try:
        data = json.loads(rendered)
    except ValueError as error:
        raise VaultError(f"invalid design template {filename}: {error}") from error
    return json.dumps(data, indent=2) + "\n"


def _design_body(pack: Path, filename: str, project_name: str) -> str:
    source = Path(pack) / "examples" / "design" / filename
    if source.is_file():
        raw = source.read_text(encoding="utf-8")
        return _render_design_template(filename, raw, project_name)
    stub = json.loads(json.dumps(_DESIGN_STUBS[filename]))
    if "title" in stub:
        stub["title"] = str(stub["title"]).replace("<project>", project_name)
    return json.dumps(stub, indent=2) + "\n"


def init_vault(
    pack: Path,
    project_name: str,
    *,
    vault_path: Path | None = None,
    init_git: bool = False,
    dry_run: bool = False,
) -> dict:
    """Scaffold a self-contained sidecar vault outside every target repo."""
    name = _validate_project_name(project_name)
    pack = Path(pack).resolve()
    if vault_path is not None:
        vault = Path(vault_path).expanduser().resolve()
    else:
        vault = default_vault_path(pack, name)

    if vault.exists() and not vault.is_dir():
        raise VaultError(f"vault path is not a directory: {vault}")

    created: list[str] = []
    kept: list[str] = []

    def _plan(rel: str, is_dir: bool) -> bool:
        target = vault / rel
        exists = target.is_dir() if is_dir else target.is_file()
        (kept if exists else created).append(rel)
        return not exists

    def _mkdir(rel: str) -> None:
        if dry_run:
            return
        target = vault / rel
        target.mkdir(parents=True, exist_ok=True)

    def _write(rel: str, body: str) -> None:
        if dry_run:
            return
        target = vault / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    if not dry_run:
        vault.mkdir(parents=True, exist_ok=True)

    for filename in DESIGN_FILES:
        rel = f"design/{filename}"
        if _plan(rel, is_dir=False):
            _write(rel, _design_body(pack, filename, name))

    for rel in ("docs/specs", "features"):
        if _plan(rel, is_dir=True):
            _mkdir(rel)

    acceptance_rel = "acceptance/run_acceptance.py"
    if _plan(acceptance_rel, is_dir=False):
        _write(acceptance_rel, _ACCEPTANCE_TEMPLATE)

    git_initialized = (vault / ".git").exists()
    if init_git and not dry_run and not git_initialized:
        try:
            result = subprocess.run(
                ["git", "-C", str(vault), "init", "-q"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise VaultError(f"git init failed in {vault}: {error}") from error
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise VaultError(f"git init failed in {vault}: {detail}")
        git_initialized = (vault / ".git").exists()

    return {
        "project": name,
        "vault": str(vault),
        "created": created,
        "kept": kept,
        "git_initialized": bool(git_initialized),
        "dry_run": bool(dry_run),
    }


def _local_find_sidecar_leaks(paths, entry: dict) -> list[str]:
    """Fallback leak detector matching the S1 ``packconfig`` helper contract."""
    import fnmatch

    forbidden = entry.get("sidecar_forbidden_paths") or DEFAULT_SIDECAR_FORBIDDEN_PATHS
    if isinstance(forbidden, str):
        forbidden = (forbidden,)
    rules: list[str] = []
    for item in forbidden:
        if isinstance(item, str) and item.strip():
            rules.append(item.strip().replace("\\", "/"))
    leaks: set[str] = set()
    for raw in paths or []:
        path = str(raw).replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if path.endswith(".feature"):
            leaks.add(path)
        for rule in rules:
            if any(token in rule for token in "*?["):
                if fnmatch.fnmatch(path, rule) or fnmatch.fnmatch(path, rule.rstrip("/") + "/*"):
                    leaks.add(path)
            elif rule.endswith("/"):
                bare = rule.rstrip("/")
                if path == bare or path.startswith(rule):
                    leaks.add(path)
            elif path == rule or path.startswith(rule + "/"):
                leaks.add(path)
    return sorted(leaks)


def _local_sidecar_dir(pack: Path, project_name: str, entry: dict) -> Path | None:
    raw = str(entry.get("sidecar_root") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(pack) / path
    return path.resolve()


def _invoke_sidecar_dir(helper, pack: Path, project_name: str, entry: dict):
    """Call S1's ``sidecar_dir`` regardless of its parameter order."""
    calls: list[tuple[list, dict]] = []
    try:
        signature = inspect.signature(helper)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        args: list = []
        kwargs: dict = {}
        for param in signature.parameters.values():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            lname = param.name.lower()
            if "pack" in lname or lname == "root":
                value = pack
            elif "entry" in lname or "config" in lname:
                value = entry
            elif "project" in lname or lname in {"name", "project_name"}:
                value = project_name
            else:
                continue
            if param.kind == param.KEYWORD_ONLY:
                kwargs[param.name] = value
            else:
                args.append(value)
        if args or kwargs:
            calls.append((args, kwargs))
    for argtuple in (
        (pack, project_name, entry),
        (pack, entry, project_name),
        (pack, project_name),
        (pack, entry),
    ):
        calls.append((list(argtuple), {}))
    for args, kwargs in calls:
        try:
            result = helper(*args, **kwargs)
        except Exception:
            continue
        if result is not None:
            return result
    return None


def _resolve_sidecar_root(pack: Path, project_name: str, entry: dict) -> Path | None:
    helper = getattr(packconfig, "sidecar_dir", None)
    if callable(helper):
        result = _invoke_sidecar_dir(helper, pack, project_name, entry)
        if result is not None:
            return Path(result).expanduser().resolve()
    return _local_sidecar_dir(pack, project_name, entry)


def _git(cwd: Path, *args: str, timeout: float = 30):
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _normalize_rel_path(path: str) -> str:
    cleaned = str(path).replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def sync_state_path(vault: Path) -> Path:
    """Return the watermark file location inside a sidecar vault."""
    return Path(vault) / "sync.json"


def read_sync_state(vault: Path) -> dict | None:
    """Read ``<vault>/sync.json``; return None when absent or malformed."""
    path = sync_state_path(vault)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("schema_version")
    if isinstance(version, bool) or version != 1:
        return None
    for key in ("last_synced_sha", "synced_at", "base_ref"):
        if not isinstance(data.get(key), str):
            return None
    baseline = data.get("repo_baseline_forbidden")
    if not isinstance(baseline, list) or not all(
        isinstance(item, str) for item in baseline
    ):
        return None
    return data


def write_sync_state(vault: Path, state: dict) -> Path:
    """Atomically write ``<vault>/sync.json`` through a temp file + replace."""
    vault_path = Path(vault)
    vault_path.mkdir(parents=True, exist_ok=True)
    target = sync_state_path(vault_path)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(vault_path),
            prefix=".sync.",
            suffix=".json.tmp",
            delete=False,
        ) as handle:
            temporary = handle.name
            handle.write(json.dumps(state, indent=2, sort_keys=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return target


def _git_tracked_and_dirty(
    project_root: Path,
) -> tuple[set[str], set[str]] | None:
    """Return project-root-relative hidden tracked and working-tree dirty sets."""
    project_root = Path(project_root).resolve()
    top_result = _git(project_root, "rev-parse", "--show-toplevel")
    if top_result is None or top_result.returncode != 0 or not top_result.stdout.strip():
        return None
    top = Path(top_result.stdout.strip().splitlines()[0]).resolve()

    def rel_path(raw: str) -> str | None:
        if not raw:
            return None
        candidate = top / raw
        try:
            rel = candidate.relative_to(project_root)
        except ValueError:
            try:
                rel = candidate.resolve().relative_to(project_root)
            except (OSError, ValueError):
                return None
        return rel.as_posix() if rel.parts else None

    tracked: set[str] = set()
    ls_result = _git(top, "ls-files", "-z")
    if ls_result is not None and ls_result.returncode == 0:
        for raw in ls_result.stdout.split("\0"):
            rel = rel_path(raw)
            if rel:
                tracked.add(rel)

    dirty: set[str] = set()
    status_result = _git(
        top, "status", "--porcelain", "-z", "--untracked-files=all"
    )
    if status_result is not None and status_result.returncode == 0:
        chunks = status_result.stdout.split("\0")
        index = 0
        while index < len(chunks):
            entry_row = chunks[index]
            index += 1
            if not entry_row or len(entry_row) < 4:
                continue
            code = entry_row[:2]
            raw_path = entry_row[3:]
            rel = rel_path(raw_path)
            if rel:
                dirty.add(rel)
            if "R" in code or "C" in code:
                if index < len(chunks):
                    rel_old = rel_path(chunks[index])
                    index += 1
                    if rel_old:
                        dirty.add(rel_old)
    return tracked, dirty


def _find_leaks(paths, entry: dict) -> list[str]:
    """Find forbidden sidecar paths, tolerating either packconfig helper shape."""
    leak_finder = getattr(packconfig, "find_sidecar_leaks", None)
    if not callable(leak_finder):
        leak_finder = _local_find_sidecar_leaks
    try:
        raw_leaks = leak_finder(paths, entry)
    except TypeError:
        raw_leaks = _local_find_sidecar_leaks(paths, entry)
    leaks = list(raw_leaks or [])
    if all(isinstance(item, str) for item in leaks):
        leaks = sorted(set(leaks))
    return leaks


def _collect_repo_paths(project_root: Path) -> list[str]:
    """List tracked + dirty/untracked repo paths, or walk a plain directory."""
    top_result = _git(project_root, "rev-parse", "--show-toplevel")
    if top_result is not None and top_result.returncode == 0 and top_result.stdout.strip():
        top = Path(top_result.stdout.strip().splitlines()[0]).resolve()
        candidates: set[str] = set()

        def add_repo_path(raw: str) -> None:
            if not raw:
                return
            candidate = (top / raw)
            try:
                rel = candidate.relative_to(project_root)
            except ValueError:
                try:
                    rel = candidate.resolve().relative_to(project_root)
                except (OSError, ValueError):
                    return
            if rel.parts:
                candidates.add(rel.as_posix())

        tracked = _git(top, "ls-files")
        if tracked is not None and tracked.returncode == 0:
            for line in tracked.stdout.splitlines():
                add_repo_path(line)

        status = _git(top, "status", "--porcelain", "-z", "--untracked-files=all")
        if status is not None and status.returncode == 0:
            chunks = status.stdout.split("\0")
            index = 0
            while index < len(chunks):
                entry = chunks[index]
                index += 1
                if not entry:
                    continue
                if len(entry) < 4:
                    continue
                code = entry[:2]
                raw_path = entry[3:]
                add_repo_path(raw_path)
                if "R" in code or "C" in code:
                    if index < len(chunks):
                        add_repo_path(chunks[index])
                        index += 1
        return sorted(candidates)

    if not project_root.is_dir():
        return []
    paths: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(project_root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _WALK_SKIP_DIRS
        )
        base = Path(dirpath)
        for filename in sorted(filenames):
            rel = (base / filename).relative_to(project_root)
            paths.add(rel.as_posix())
    return sorted(paths)


def _stem_tokens(name: str) -> set[str]:
    """Derive deterministic lowercase tokens from a filename or path component."""
    raw = str(name).strip()
    if not raw:
        return set()
    path = Path(raw)
    stem = path.stem if "." in path.name else raw
    lowered = stem.casefold()
    if not lowered:
        return set()
    tokens: set[str] = set()
    trimmed = re.sub(r"^\d+[-_.\s]+", "", lowered)
    for candidate in (lowered, trimmed):
        if not candidate:
            continue
        tokens.add(candidate)
        for part in re.split(r"[-_.\s]+", candidate):
            if len(part) >= 2:
                tokens.add(part)
    return tokens


def _path_tokens(path: str) -> set[str]:
    tokens: set[str] = set()
    normalized = _normalize_rel_path(path)
    for part in normalized.split("/"):
        if not part or part == ".":
            continue
        tokens.add(part.casefold())
        tokens.update(_stem_tokens(part))
    return tokens


def _token_matches_path(token: str, path: str) -> bool:
    needle = _normalize_rel_path(token).casefold().strip("/")
    if not needle:
        return False
    normalized = _normalize_rel_path(path).casefold()
    if "/" in needle:
        return (
            normalized == needle
            or normalized.startswith(needle + "/")
            or f"/{needle}/" in f"/{normalized}/"
            or normalized.endswith("/" + needle)
        )
    for part in normalized.split("/"):
        if not part:
            continue
        if part == needle:
            return True
        if "." in part and Path(part).stem.casefold() == needle:
            return True
    return False


def _spec_tokens(entry: dict, vault: Path) -> dict[str, set[str]]:
    """Map every declared/discovered spec name to its matching tokens."""
    specs: dict[str, set[str]] = {}
    labels: dict[str, str] = {}
    raw_specs = entry.get("specs")
    if isinstance(raw_specs, dict):
        for filename, label in raw_specs.items():
            name = str(filename)
            tokens = specs.setdefault(name, set())
            tokens.update(_stem_tokens(Path(name).name))
            tokens.add(name.casefold())
            if isinstance(label, str) and label.strip():
                labels[name] = label.strip()
                tokens.update(_stem_tokens(label))
                tokens.add(label.strip().casefold())

    specs_dir = Path(vault) / "docs" / "specs"
    if specs_dir.is_dir():
        for path in sorted(specs_dir.glob("*.md")):
            if not path.is_file():
                continue
            tokens = specs.setdefault(path.name, set())
            tokens.update(_stem_tokens(path.name))
            tokens.add(path.name.casefold())

    subsystems = entry.get("subsystems")
    if isinstance(subsystems, list):
        for subsystem in subsystems:
            if not isinstance(subsystem, dict):
                continue
            label = str(subsystem.get("label") or "").strip()
            number = str(subsystem.get("number") or "").strip()
            raw_packages = subsystem.get("packages") or []
            if isinstance(raw_packages, str):
                raw_packages = [raw_packages]
            label_tokens = _stem_tokens(label) if label else set()
            package_tokens = {
                _normalize_rel_path(str(pkg)).casefold().strip("/")
                for pkg in raw_packages
                if str(pkg).strip()
            }
            for spec_name, tokens in specs.items():
                stem = Path(spec_name).stem.casefold()
                matched = False
                if label:
                    if labels.get(spec_name, "").casefold() == label.casefold():
                        matched = True
                    if label.casefold() in tokens:
                        matched = True
                    if _stem_tokens(label) & _stem_tokens(spec_name):
                        matched = True
                if number and stem.startswith(number.casefold()):
                    matched = True
                if matched:
                    tokens.update(label_tokens)
                    tokens.update(package_tokens)
    return specs


def _affected_specs(paths: list[str], entry: dict, vault: Path) -> list[str]:
    mapped = _spec_tokens(entry, vault)
    affected: set[str] = set()
    for spec_name, tokens in mapped.items():
        basename = Path(spec_name).name.casefold()
        for path in paths:
            normalized = _normalize_rel_path(path)
            if normalized.casefold().rsplit("/", 1)[-1] == basename:
                affected.add(spec_name)
                break
            if any(_token_matches_path(token, normalized) for token in tokens):
                affected.add(spec_name)
                break
    return sorted(affected)


def _feature_roots(vault: Path, entry: dict) -> list[Path]:
    roots: list[Path] = []
    default = Path(vault) / "features"
    if default.is_dir():
        roots.append(default)
    raw = entry.get("features")
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = Path(vault) / raw
        if candidate.is_dir():
            resolved = candidate.resolve()
            if all(resolved != existing.resolve() for existing in roots):
                roots.append(resolved)
    return roots


_GENERIC_FEATURE_TOKENS = frozenset(
    {
        "app",
        "src",
        "lib",
        "libs",
        "tests",
        "test",
        "unit",
        "units",
        "spec",
        "specs",
        "py",
        "python",
        "feature",
        "features",
        "__init__",
        "index",
    }
)


def _affected_features(paths: list[str], entry: dict, vault: Path) -> list[str]:
    roots = _feature_roots(vault, entry)
    if not roots:
        return []
    changed_tokens: set[str] = set()
    for path in paths:
        changed_tokens.update(_path_tokens(path))
    changed_tokens = {token for token in changed_tokens if len(token) >= 2}
    if not changed_tokens:
        return []
    affected: set[str] = set()
    for root in roots:
        for feature in sorted(root.rglob("*.feature")):
            if not feature.is_file():
                continue
            name_tokens = _stem_tokens(feature.name)
            name_tokens.add(feature.name.casefold())
            matched = bool(name_tokens & changed_tokens)
            if not matched:
                try:
                    text = feature.read_text(encoding="utf-8", errors="ignore").casefold()
                except OSError:
                    text = ""
                if text:
                    for token in changed_tokens - _GENERIC_FEATURE_TOKENS:
                        if token in text:
                            matched = True
                            break
            if matched:
                try:
                    rel = feature.relative_to(root).as_posix()
                except ValueError:
                    rel = feature.name
                affected.add(rel)
    return sorted(affected)


def _configured_prefix(raw: str, project_root: Path) -> str:
    text = str(raw).strip()
    if not text:
        return ""
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        try:
            return (
                candidate.resolve()
                .relative_to(Path(project_root).resolve())
                .as_posix()
                .rstrip("/")
            )
        except (OSError, ValueError):
            return ""
    return _normalize_rel_path(text).rstrip("/")


def _is_test_path(path: str, entry: dict, project_root: Path) -> bool:
    normalized = _normalize_rel_path(path)
    prefixes: list[str] = []
    unit = entry.get("unit_paths")
    if isinstance(unit, str) and unit.strip():
        prefixes.append(unit)
    elif isinstance(unit, list):
        prefixes.extend(str(item) for item in unit if str(item).strip())
    test_paths = entry.get("test_paths")
    if isinstance(test_paths, str) and test_paths.strip():
        prefixes.append(test_paths)
    elif isinstance(test_paths, list):
        prefixes.extend(str(item) for item in test_paths if str(item).strip())
    for raw in prefixes:
        prefix = _configured_prefix(raw, project_root)
        if not prefix:
            continue
        if prefix == ".":
            return True
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    base = normalized.rsplit("/", 1)[-1]
    return fnmatch.fnmatchcase(base, "test_*.py") or fnmatch.fnmatchcase(
        base, "*_test.py"
    )


_MANIFEST_BASENAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "CMakeLists.txt",
        "Makefile",
        "package.json",
        "Cargo.toml",
    }
)


def _is_manifest_path(path: str) -> bool:
    base = _normalize_rel_path(path).rsplit("/", 1)[-1]
    if base in _MANIFEST_BASENAMES:
        return True
    return fnmatch.fnmatchcase(base, "requirements*.txt")


def _parse_name_status(output: str) -> tuple[list[dict], list[str]]:
    """Parse ``git diff --name-status -z`` into rows plus all touched paths."""
    rows: list[dict] = []
    paths: list[str] = []
    if not output:
        return rows, paths
    tokens = output.split("\0")
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if not status:
            continue
        if status[0] in ("R", "C"):
            if index + 1 >= len(tokens):
                break
            old_path = tokens[index]
            new_path = tokens[index + 1]
            index += 2
            if not new_path:
                continue
            rows.append({"status": status, "path": new_path})
            if old_path:
                paths.append(old_path)
            paths.append(new_path)
        else:
            if index >= len(tokens):
                break
            path = tokens[index]
            index += 1
            if not path:
                continue
            rows.append({"status": status, "path": path})
            paths.append(path)
    return rows, paths


def _upstream_doc_changes(paths, entry: dict) -> list[str]:
    """Return changed paths that look like docs/specs/API contracts."""
    normalized = sorted(
        {
            _normalize_rel_path(str(path))
            for path in (paths or [])
            if _normalize_rel_path(str(path))
        }
    )
    if not normalized:
        return []
    try:
        leaked = {
            _normalize_rel_path(str(path))
            for path in _find_leaks(normalized, entry)
        }
    except Exception:
        leaked = set()
    extensions = {".md", ".feature", ".rst", ".adoc"}
    segments = {"docs", "specs", "adr", "rfc"}
    changes: set[str] = set()
    for path in normalized:
        candidate = Path(path)
        base_lower = candidate.name.casefold()
        suffix = candidate.suffix.casefold()
        dir_parts = {part.casefold() for part in path.split("/")[:-1] if part}
        if suffix in extensions:
            changes.add(path)
        elif (
            base_lower.startswith("openapi")
            or base_lower.startswith("swagger")
        ) and suffix in {".yml", ".yaml", ".json"}:
            changes.add(path)
        elif dir_parts & segments:
            changes.add(path)
        elif path in leaked:
            changes.add(path)
    return sorted(changes)


def _truncate_diff_text(
    text: str, *, max_lines: int = 240, max_bytes: int = 16384
) -> str:
    """Bound a diff blob by line count and UTF-8 byte count."""
    if not text:
        return ""
    truncated = False
    lines = text.splitlines(keepends=True)
    if len(lines) > max_lines:
        text = "".join(lines[:max_lines])
        truncated = True
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        text = encoded[:max_bytes].decode("utf-8", errors="ignore")
        truncated = True
    if truncated:
        text = text.rstrip("\n") + "\n... [truncated]"
    return text


@contextmanager
def _project_subprocess_env(project_name: str, config: dict | None):
    """Build a subprocess env, materializing an in-memory config if needed."""
    env = dict(os.environ)
    tempdir: tempfile.TemporaryDirectory | None = None
    try:
        if (
            config is not None
            and not str(os.environ.get("SWARM_CONFIG") or "").strip()
        ):
            tempdir = tempfile.TemporaryDirectory(prefix="sf-vault-config-")
            config_file = Path(tempdir.name) / "pack.json"
            config_file.write_text(
                json.dumps(config, indent=2) + "\n", encoding="utf-8"
            )
            env["SWARM_CONFIG"] = str(config_file)
        if project_name:
            env["PACK_PROJECT"] = project_name
        yield env
    finally:
        if tempdir is not None:
            tempdir.cleanup()


def _concise_output(text: str, *, max_lines: int = 12, max_bytes: int = 1200) -> str:
    lines = text.strip().splitlines()
    detail = "\n".join(lines[:max_lines])
    if len(detail) > max_bytes:
        detail = detail[:max_bytes].rstrip() + "..."
    return detail


def _verify_arch_and_spec(
    pack: Path, project_name: str, config: dict | None
) -> list[str]:
    """Run ``arch check`` and ``spec check``; raise on the first failure."""
    sf_script = PACK / "tools" / "sf.py"
    if not sf_script.is_file():
        sf_script = Path(pack) / "tools" / "sf.py"
    if not sf_script.is_file():
        raise VaultError("--verify requires tools/sf.py, which was not found")
    passed: list[str] = []
    checks = (
        ("arch check", ("arch", "check")),
        ("spec check", ("spec", "check")),
    )
    with _project_subprocess_env(project_name, config) as env:
        for label, command in checks:
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(sf_script),
                        *command,
                        "--project",
                        project_name,
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                    timeout=120,
                )
            except (OSError, subprocess.SubprocessError) as error:
                raise VaultError(f"{label} failed: {error}") from error
            if proc.returncode != 0:
                raw = "\n".join(
                    part
                    for part in (
                        (proc.stderr or "").strip(),
                        (proc.stdout or "").strip(),
                    )
                    if part
                )
                detail = _concise_output(raw)
                suffix = f": {detail}" if detail else ""
                raise VaultError(
                    f"{label} failed (exit {proc.returncode}){suffix}"
                )
            passed.append(label)
    return passed


def _arch_classes_diff(
    pack: Path,
    project_name: str,
    vault: Path,
    config: dict | None,
) -> str:
    """Best-effort ``sf arch classes diff`` for vaults that have an overlay."""
    try:
        if not (Path(vault) / "design" / "overlay.json").is_file():
            return ""
        sf_script = PACK / "tools" / "sf.py"
        if not sf_script.is_file():
            sf_script = Path(pack) / "tools" / "sf.py"
        if not sf_script.is_file():
            return ""
        with _project_subprocess_env(project_name, config) as env:
            proc = subprocess.run(
                [sys.executable, str(sf_script), "arch", "classes", "diff"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=30,
            )
        if proc.returncode != 0:
            return ""
        return proc.stdout.strip()
    except Exception:
        return ""


def _resolve_sync_diff_base(
    project_root: Path, last_synced: str, target_sha: str
) -> tuple[str | None, bool]:
    """Return ``(diff_base, history_diverged)`` for a watermark comparison."""
    if not last_synced:
        return None, False
    if last_synced == target_sha:
        return last_synced, False
    verified = _git(
        project_root, "rev-parse", "--verify", f"{last_synced}^{{commit}}"
    )
    if (
        verified is not None
        and verified.returncode == 0
        and verified.stdout.strip()
    ):
        ancestor = _git(
            project_root,
            "merge-base",
            "--is-ancestor",
            last_synced,
            target_sha,
        )
        if ancestor is not None and ancestor.returncode == 0:
            return last_synced, False
    merge_base_proc = _git(project_root, "merge-base", last_synced, target_sha)
    if (
        merge_base_proc is not None
        and merge_base_proc.returncode == 0
        and merge_base_proc.stdout.strip()
    ):
        merge_base = merge_base_proc.stdout.strip().splitlines()[0].strip()
        return merge_base, True
    return None, True


def _collect_sync_range(
    project_root: Path, diff_base: str | None, target_sha: str
) -> tuple[int, list[str], list[dict], list[str]]:
    """Collect commit count, log lines, changed files, and touched paths."""
    if not diff_base:
        return 0, [], [], []

    commits_behind = 0
    count_proc = _git(
        project_root, "rev-list", "--count", f"{diff_base}..{target_sha}"
    )
    if count_proc is not None and count_proc.returncode == 0:
        try:
            commits_behind = int(count_proc.stdout.strip() or "0")
        except ValueError:
            commits_behind = 0

    commits: list[str] = []
    log_proc = _git(
        project_root,
        "log",
        "--oneline",
        "-n",
        "25",
        f"{diff_base}..{target_sha}",
    )
    if log_proc is not None and log_proc.returncode == 0:
        commits = [line.strip() for line in log_proc.stdout.splitlines() if line.strip()]

    changed_files: list[dict] = []
    diff_paths: list[str] = []
    diff_proc = _git(
        project_root,
        "diff",
        "--name-status",
        "-z",
        f"{diff_base}..{target_sha}",
    )
    if diff_proc is not None and diff_proc.returncode == 0:
        changed_files, diff_paths = _parse_name_status(diff_proc.stdout)
    return commits_behind, commits, changed_files, diff_paths


def _compute_diff_fields(
    pack: Path,
    project_name: str,
    project_root: Path,
    vault: Path,
    entry: dict,
    diff_base: str | None,
    target_sha: str,
    include_diff: bool,
    config: dict | None,
) -> dict:
    """Compute optional bounded diff outputs for ``vault sync --diff``."""
    empty = {"diff_stat": "", "diff_excerpt": "", "arch_diff": ""}
    if not include_diff or not diff_base:
        return empty
    diff_stat = ""
    diff_excerpt = ""
    try:
        stat_proc = _git(
            project_root,
            "diff",
            "--no-color",
            "--stat",
            f"{diff_base}..{target_sha}",
        )
        raw_stat = (
            stat_proc.stdout.strip()
            if stat_proc is not None and stat_proc.returncode == 0
            else ""
        )
        if raw_stat:
            diff_stat = _truncate_diff_text(
                raw_stat, max_lines=200, max_bytes=16384
            )
        excerpt_proc = _git(
            project_root,
            "diff",
            "--no-color",
            "--unified=2",
            f"{diff_base}..{target_sha}",
        )
        raw_excerpt = (
            excerpt_proc.stdout
            if excerpt_proc is not None and excerpt_proc.returncode == 0
            else ""
        )
        diff_excerpt = _truncate_diff_text(
            raw_excerpt, max_lines=240, max_bytes=16384
        )
    except Exception:
        diff_stat = ""
        diff_excerpt = ""
    arch_diff = _arch_classes_diff(pack, project_name, vault, config)
    return {
        "diff_stat": diff_stat,
        "diff_excerpt": diff_excerpt,
        "arch_diff": arch_diff,
    }


def sync_vault(
    pack: Path,
    *,
    project: str = "",
    base_ref: str = "HEAD",
    fetch: bool = False,
    mark: bool = False,
    ack: str = "",
    verify: bool = False,
    force: bool = False,
    include_diff: bool = False,
    config: dict | None = None,
) -> dict:
    """Compare a sidecar vault's watermark with a project's git base ref."""
    pack = Path(pack).resolve()
    data = config if config is not None else packconfig.load(pack)
    projects = data.get("projects") or {}
    if project:
        if project not in projects:
            known = ", ".join(sorted(projects)) or "<none configured>"
            raise VaultError(f"unknown project {project!r}; known: {known}")
        proj_name = project
    else:
        proj_name, _ = packconfig.select(data, pack=pack)
    entry = projects.get(proj_name)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        raise VaultError(f"project {proj_name!r} has no project_root in the config")

    vault = _resolve_sidecar_root(pack, proj_name, entry)
    if vault is None:
        raise VaultError(
            f"project {proj_name!r} is not in sidecar mode (sidecar_root is unset)"
        )
    raw_root = Path(str(entry["project_root"]))
    project_root = (
        raw_root.resolve()
        if raw_root.is_absolute()
        else (pack / raw_root).resolve()
    )
    git_check = _git(project_root, "rev-parse", "--show-toplevel")
    if (
        git_check is None
        or git_check.returncode != 0
        or not git_check.stdout.strip()
    ):
        raise VaultError(f"project_root {project_root} is not a git repository")

    if fetch:
        # Bounded best-effort refresh: offline or remote-less checkouts continue
        # against whatever refs exist locally.
        _git(
            project_root,
            "fetch",
            "--quiet",
            "--no-tags",
            "origin",
            timeout=5,
        )

    target_proc = _git(
        project_root, "rev-parse", "--verify", f"{base_ref}^{{commit}}"
    )
    if target_proc is None or target_proc.returncode != 0 or not target_proc.stdout.strip():
        detail = ""
        if target_proc is not None:
            detail = (target_proc.stderr or target_proc.stdout or "").strip()
        raise VaultError(
            f"cannot resolve base_ref {base_ref!r} in {project_root}"
            + (f": {detail}" if detail else "")
        )
    target_sha = target_proc.stdout.strip().splitlines()[0].strip()

    prior_state = read_sync_state(vault)
    prior_synced_sha = (
        str(prior_state.get("last_synced_sha") or "").strip()
        if prior_state is not None
        else ""
    )
    raw_prior_baseline = (
        prior_state.get("repo_baseline_forbidden")
        if prior_state is not None
        else None
    )
    prior_baseline = (
        sorted(
            _normalize_rel_path(str(item))
            for item in raw_prior_baseline
            if isinstance(item, str) and item.strip()
        )
        if isinstance(raw_prior_baseline, list)
        else []
    )

    tracked_dirty = _git_tracked_and_dirty(project_root)
    tracked, dirty = tracked_dirty if tracked_dirty is not None else (set(), set())
    current_baseline = sorted(
        path
        for path in _find_leaks(sorted(tracked), entry)
        if path not in dirty
    )
    new_baseline_forbidden = sorted(
        set(current_baseline) - set(prior_baseline)
    )
    removed_baseline_forbidden = (
        sorted(set(prior_baseline) - set(current_baseline))
        if prior_state is not None
        else []
    )

    prior_diff_base: str | None = None
    prior_history_diverged = False
    prior_behind = 0
    prior_commits: list[str] = []
    prior_changed: list[dict] = []
    prior_diff_paths: list[str] = []
    if prior_synced_sha:
        prior_diff_base, prior_history_diverged = _resolve_sync_diff_base(
            project_root, prior_synced_sha, target_sha
        )
        (
            prior_behind,
            prior_commits,
            prior_changed,
            prior_diff_paths,
        ) = _collect_sync_range(project_root, prior_diff_base, target_sha)
        if prior_history_diverged:
            prior_status = "history_diverged"
        elif prior_behind == 0 and not prior_changed:
            prior_status = "synced"
        else:
            prior_status = "code_drift"
    else:
        prior_status = "uninitialized"

    if mark:
        repo_leaks = _find_leaks(_collect_repo_paths(project_root), entry)
        clean_baseline = set(current_baseline)
        active_leaks = sorted(
            {
                _normalize_rel_path(str(path))
                for path in repo_leaks
                if _normalize_rel_path(str(path)) not in clean_baseline
            }
        )
        if active_leaks and not force:
            shown = ", ".join(active_leaks[:8]) + (
                " …" if len(active_leaks) > 8 else ""
            )
            raise VaultError(
                "refusing to mark sync.json with active sidecar leak(s) in repo: "
                f"{shown}; remove them from the app repository before marking"
            )

        if (
            prior_status in ("code_drift", "history_diverged")
            and not force
            and not ack.strip()
        ):
            raise VaultError(
                f"refusing to rubber-stamp sync.json over unresolved {prior_status}; "
                "inspect `sf vault sync --diff` (plus `sf arch classes diff`), "
                "reconcile the vault, and pass --ack \"<summary>\" "
                "(or --force to override)"
            )

        verified_checks: list[str] = []
        if verify and not force:
            verified_checks = _verify_arch_and_spec(pack, proj_name, config)

        diff_fields = _compute_diff_fields(
            pack,
            proj_name,
            project_root,
            vault,
            entry,
            prior_diff_base,
            target_sha,
            include_diff,
            config,
        )

        state = {
            "schema_version": 1,
            "last_synced_sha": target_sha,
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "base_ref": str(base_ref),
            "repo_baseline_forbidden": current_baseline,
            "prev_synced_sha": prior_synced_sha,
            "last_ack": ack.strip(),
            "verified_checks": verified_checks,
            "forced": bool(force),
        }
        write_sync_state(vault, state)
        return {
            "status": "marked",
            "project": proj_name,
            "sidecar_root": str(vault),
            "last_synced_sha": target_sha,
            "head_sha": target_sha,
            "commits_behind": 0,
            "history_diverged": False,
            "repo_baseline_forbidden": current_baseline,
            "new_baseline_forbidden": new_baseline_forbidden,
            "removed_baseline_forbidden": removed_baseline_forbidden,
            "upstream_doc_changes": [],
            "changed_files": [],
            "affected_specs": [],
            "affected_features": [],
            "affected_tests": [],
            "manifest_changes": [],
            "commits": [],
            "next": [],
            "prev_synced_sha": prior_synced_sha,
            "last_ack": ack.strip(),
            "verified_checks": verified_checks,
            "forced": bool(force),
            **diff_fields,
        }

    if not prior_synced_sha:
        return {
            "status": "uninitialized",
            "project": proj_name,
            "sidecar_root": str(vault),
            "last_synced_sha": "",
            "head_sha": target_sha,
            "commits_behind": 0,
            "history_diverged": False,
            "repo_baseline_forbidden": [],
            "new_baseline_forbidden": new_baseline_forbidden,
            "removed_baseline_forbidden": removed_baseline_forbidden,
            "upstream_doc_changes": [],
            "changed_files": [],
            "affected_specs": [],
            "affected_features": [],
            "affected_tests": [],
            "manifest_changes": [],
            "commits": [],
            "next": ["run `sf vault sync --mark` to anchor the watermark at HEAD"],
            "diff_stat": "",
            "diff_excerpt": "",
            "arch_diff": "",
        }

    upstream_doc_changes = _upstream_doc_changes(prior_diff_paths, entry)
    affected_specs = _affected_specs(prior_diff_paths, entry, vault)
    affected_features = _affected_features(prior_diff_paths, entry, vault)
    affected_tests = sorted(
        {
            _normalize_rel_path(path)
            for path in prior_diff_paths
            if _is_test_path(path, entry, project_root)
        }
    )
    manifest_changes = sorted(
        {
            _normalize_rel_path(path)
            for path in prior_diff_paths
            if _is_manifest_path(path)
        }
    )

    if prior_status == "synced":
        next_steps: list[str] = []
    else:
        next_steps = [
            "sf vault sync --diff",
            "sf arch classes diff",
            "sf arch check",
            "sf spec check",
            'sf vault sync --mark --verify --ack "<summary>"',
        ]

    diff_fields = _compute_diff_fields(
        pack,
        proj_name,
        project_root,
        vault,
        entry,
        prior_diff_base,
        target_sha,
        include_diff,
        config,
    )

    return {
        "status": prior_status,
        "project": proj_name,
        "sidecar_root": str(vault),
        "last_synced_sha": prior_synced_sha,
        "head_sha": target_sha,
        "commits_behind": prior_behind,
        "history_diverged": prior_history_diverged,
        "repo_baseline_forbidden": prior_baseline,
        "new_baseline_forbidden": new_baseline_forbidden,
        "removed_baseline_forbidden": removed_baseline_forbidden,
        "upstream_doc_changes": upstream_doc_changes,
        "changed_files": prior_changed,
        "affected_specs": affected_specs,
        "affected_features": affected_features,
        "affected_tests": affected_tests,
        "manifest_changes": manifest_changes,
        "commits": prior_commits,
        "next": next_steps,
        **diff_fields,
    }


def audit_repo_zero_leak(
    pack: Path, *, project: str = "", config: dict | None = None
) -> dict:
    """Verify no sidecar artifact lives inside the target application repo."""
    pack = Path(pack).resolve()
    data = config if config is not None else packconfig.load(pack)
    projects = data.get("projects") or {}
    if project:
        if project not in projects:
            known = ", ".join(sorted(projects)) or "<none configured>"
            raise VaultError(f"unknown project {project!r}; known: {known}")
        proj_name = project
    else:
        proj_name, _ = packconfig.select(data, pack=pack)
    entry = projects.get(proj_name)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        raise VaultError(f"project {proj_name!r} has no project_root in the config")
    raw_root = Path(str(entry["project_root"]))
    project_root = (
        raw_root.resolve()
        if raw_root.is_absolute()
        else (pack / raw_root).resolve()
    )

    paths = _collect_repo_paths(project_root)
    leaks = _find_leaks(paths, entry)

    sidecar_root = _resolve_sidecar_root(pack, proj_name, entry)
    if sidecar_root is not None:
        state = read_sync_state(sidecar_root)
        if state is not None:
            baseline = {
                _normalize_rel_path(item)
                for item in state.get("repo_baseline_forbidden", [])
                if isinstance(item, str) and item.strip()
            }
            if baseline:
                tracked_dirty = _git_tracked_and_dirty(project_root)
                if tracked_dirty is not None:
                    tracked, dirty = tracked_dirty
                    filtered: list = []
                    for leak in leaks:
                        if isinstance(leak, str):
                            normalized = _normalize_rel_path(leak)
                            if (
                                normalized in baseline
                                and normalized in tracked
                                and normalized not in dirty
                            ):
                                continue
                        filtered.append(leak)
                    leaks = filtered
    return {
        "ok": len(leaks) == 0,
        "project": proj_name,
        "sidecar": bool(str(entry.get("sidecar_root") or "").strip()),
        "sidecar_root": str(sidecar_root) if sidecar_root else "",
        "project_root": str(project_root),
        "leaks": leaks,
    }


def vault_status(
    pack: Path, *, project: str = "", config: dict | None = None
) -> dict:
    """Report sidecar layout facts and the zero-leak audit for one project."""
    audit = audit_repo_zero_leak(pack, project=project, config=config)
    sidecar_root_text = audit.get("sidecar_root", "")
    vault = Path(sidecar_root_text) if sidecar_root_text else None
    exists = bool(vault is not None and vault.is_dir())

    specs = 0
    features = 0
    design_files: list[str] = []
    has_git = False
    if exists and vault is not None:
        specs_dir = vault / "docs" / "specs"
        if specs_dir.is_dir():
            specs = len(list(specs_dir.glob("*.md")))
        features_dir = vault / "features"
        if features_dir.is_dir():
            features = len(list(features_dir.rglob("*.feature")))
        design_dir = vault / "design"
        if design_dir.is_dir():
            design_files = sorted(
                path.name for path in design_dir.glob("*.json") if path.is_file()
            )
        has_git = (vault / ".git").exists()

    sync_status = ""
    last_synced_sha = ""
    if audit.get("sidecar") and audit.get("sidecar_root"):
        project_root = Path(audit["project_root"])
        git_check = _git(project_root, "rev-parse", "--show-toplevel")
        if (
            git_check is not None
            and git_check.returncode == 0
            and git_check.stdout.strip()
        ):
            try:
                sync_result = sync_vault(
                    pack, project=audit["project"], mark=False, config=config
                )
            except (VaultError, packconfig.ConfigError):
                sync_result = None
            if isinstance(sync_result, dict):
                sync_status = str(sync_result.get("status") or "")
                last_synced_sha = str(sync_result.get("last_synced_sha") or "")

    return {
        "project": audit["project"],
        "mode": "sidecar" if audit["sidecar"] else "in-repo",
        "sidecar_root": sidecar_root_text,
        "exists": exists,
        "specs": specs,
        "features": features,
        "design_files": design_files,
        "has_git": has_git,
        "zero_leak": audit["ok"],
        "leaks": audit["leaks"],
        "sync_status": sync_status,
        "last_synced_sha": last_synced_sha,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vault",
        description="Manage a self-contained sidecar vault and audit app repos for leaks.",
    )
    sub = parser.add_subparsers(dest="command")

    init_parser = sub.add_parser("init", help="scaffold a sidecar vault")
    init_parser.add_argument("project", help="project name")
    init_parser.add_argument("--path", default="", help="explicit vault directory")
    init_parser.add_argument("--git", action="store_true", help="run git init in the vault")
    init_parser.add_argument(
        "--dry-run", action="store_true", help="print the plan, write nothing"
    )
    init_parser.add_argument("--json", action="store_true", help="machine-readable output")

    status_parser = sub.add_parser("status", help="show sidecar vault status")
    status_parser.add_argument("--project", default="", help="project name; default: selected")
    status_parser.add_argument("--json", action="store_true", help="machine-readable output")

    audit_parser = sub.add_parser("audit", help="audit the app repo for sidecar leaks")
    audit_parser.add_argument("--project", default="", help="project name; default: selected")
    audit_parser.add_argument("--json", action="store_true", help="machine-readable output")

    sync_parser = sub.add_parser(
        "sync", help="compare the sidecar watermark with the project repository"
    )
    sync_parser.add_argument("--project", default="", help="project name; default: selected")
    sync_parser.add_argument(
        "--base-ref", default="HEAD", help="git ref to compare against (default: HEAD)"
    )
    sync_parser.add_argument(
        "--fetch", action="store_true", help="refresh origin with a bounded fetch first"
    )
    sync_parser.add_argument(
        "--mark", action="store_true", help="anchor sync.json at the resolved base ref"
    )
    sync_parser.add_argument(
        "--ack",
        default="",
        help="concise summary of how drift was reconciled before advancing the watermark",
    )
    sync_parser.add_argument(
        "--verify",
        action="store_true",
        help="verify arch check and spec check pass before marking",
    )
    sync_parser.add_argument(
        "--force",
        action="store_true",
        help="override drift/leak mark guards (explicit escape hatch)",
    )
    sync_parser.add_argument(
        "--diff",
        action="store_true",
        help="include bounded diff stat, diff excerpt, and arch classes diff",
    )
    sync_parser.add_argument(
        "--strict", action="store_true", help="exit 1 unless the result is synced/marked"
    )
    sync_parser.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def _format_vault_error(command: str, error: BaseException) -> str:
    text = str(error)
    lower = text.lower()
    if "sidecar_root is unset" in lower or "not in sidecar mode" in lower:
        expected = "project configured with sidecar_root (--sidecar)"
        next_cmd = (
            "python3 tools/sf.py install apply --root <project> "
            "--name <p> --sidecar"
        )
    elif (
        "--ack" in text
        or "rubber-stamp" in lower
        or "unresolved code_drift" in lower
        or "unresolved history_diverged" in lower
    ):
        expected = "inspected drift and reconciled vault before marking"
        next_cmd = (
            "python3 tools/sf.py vault sync --diff && "
            "python3 tools/sf.py vault sync --mark --verify --ack \"<summary>\""
        )
    elif "leak" in lower:
        expected = (
            "clean target repo with zero sidecar/feature leaks "
            "(remove leaked files from the app repo)"
        )
        next_cmd = "python3 tools/sf.py vault audit"
    elif (
        "arch check failed" in lower
        or "spec check failed" in lower
        or "requires tools/sf.py" in lower
    ):
        expected = "green sf arch check and sf spec check on HEAD"
        next_cmd = (
            "python3 tools/sf.py arch check && "
            "python3 tools/sf.py spec check"
        )
    elif command == "init" or "project name" in lower or "vault path" in lower or "git init" in lower:
        expected = (
            "valid project name and writable vault directory for vault: "
            "non-empty, no whitespace, no path separators, no '..', no leading '.'"
        )
        next_cmd = "python3 tools/sf.py vault init <project>"
    elif "unknown project" in lower:
        expected = (
            "project configured for vault: pass --project <p> matching "
            "config/pack.local.json"
        )
        next_cmd = "python3 tools/sf.py install inspect --root <project>"
    elif "not a git repository" in lower:
        expected = "project_root inside a git repository for vault"
        next_cmd = "python3 tools/sf.py install inspect --root <project>"
    elif "base_ref" in lower:
        expected = "valid git base_ref for vault (default HEAD)"
        next_cmd = "git -C <project> rev-parse --verify HEAD"
    elif command == "sync" or "pack config" in lower or "cannot read" in lower:
        expected = (
            "readable pack config and sidecar project for vault: "
            "config/pack.local.json or config/pack.json"
        )
        next_cmd = (
            "python3 tools/sf.py install apply --root <project> "
            "--name <p> --sidecar"
        )
    else:
        expected = ""
        next_cmd = "python3 tools/sf.py vault --help"
    return packconfig.format_cli_error(
        "vault", text, expected=expected, next_cmd=next_cmd
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    if args.command == "init":
        try:
            result = init_vault(
                PACK,
                args.project,
                vault_path=Path(args.path) if args.path else None,
                init_git=args.git,
                dry_run=args.dry_run,
            )
        except VaultError as error:
            print(_format_vault_error("init", error), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            action = "would initialize" if result["dry_run"] else "initialized"
            print(f"{action} vault: {result['vault']}")
            print(f"created: {len(result['created'])}, kept: {len(result['kept'])}")
            for rel in result["created"]:
                print(f"  + {rel}")
            for rel in result["kept"]:
                print(f"  = {rel}")
            if result["git_initialized"]:
                print("git: initialized")
        return 0

    if args.command == "sync":
        try:
            result = sync_vault(
                PACK,
                project=args.project,
                base_ref=args.base_ref,
                fetch=args.fetch,
                mark=args.mark,
                ack=args.ack,
                verify=args.verify,
                force=args.force,
                include_diff=args.diff,
            )
        except (VaultError, packconfig.ConfigError) as error:
            print(_format_vault_error("sync", error), file=sys.stderr)
            return 1
        synced = result["status"] == "synced" or (
            args.mark and result["status"] == "marked"
        )
        code = 0 if (synced or not args.strict) else 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"project: {result['project']}")
            print(f"status: {result['status']}")
            print(f"sidecar_root: {result['sidecar_root']}")
            print(f"last_synced_sha: {result['last_synced_sha'] or '-'}")
            print(f"head_sha: {result['head_sha'] or '-'}")
            print(f"commits_behind: {result['commits_behind']}")
            baseline = result.get("repo_baseline_forbidden") or []
            if baseline:
                print("repo_baseline_forbidden: " + ", ".join(baseline))
            new_baseline = result.get("new_baseline_forbidden") or []
            if new_baseline:
                print(
                    "WARNING new_baseline_forbidden: "
                    + ", ".join(str(item) for item in new_baseline)
                )
            removed_baseline = result.get("removed_baseline_forbidden") or []
            if removed_baseline:
                print(
                    "WARNING removed_baseline_forbidden: "
                    + ", ".join(str(item) for item in removed_baseline)
                )
            if result.get("history_diverged"):
                print("history_diverged: true")
            for key, label in (
                ("upstream_doc_changes", "upstream_doc_changes"),
                ("affected_specs", "affected_specs"),
                ("affected_features", "affected_features"),
                ("affected_tests", "affected_tests"),
                ("manifest_changes", "manifest_changes"),
            ):
                values = result.get(key) or []
                if values:
                    print(f"{label}: {', '.join(str(value) for value in values)}")
            for step in result.get("next") or []:
                print(f"next: {step}")
            if getattr(args, "diff", False):
                diff_stat = result.get("diff_stat") or ""
                arch_diff = result.get("arch_diff") or ""
                diff_excerpt = result.get("diff_excerpt") or ""
                print("diff_stat:")
                print(diff_stat or "(none)")
                print("arch_diff:")
                print(arch_diff or "(none)")
                print("diff_excerpt:")
                print(diff_excerpt or "(none)")
        return code

    try:
        if args.command == "status":
            result = vault_status(PACK, project=args.project)
            code = 0
        else:
            result = audit_repo_zero_leak(PACK, project=args.project)
            code = 0 if result["ok"] else 1
            if not result["ok"]:
                leaks = ", ".join(str(item) for item in result.get("leaks") or [])
                print(
                    packconfig.format_cli_error(
                        "vault",
                        f"sidecar leak(s) found in target repo: {leaks or '(unknown)'}",
                        expected=(
                            "clean target repo with zero sidecar/feature leaks "
                            "(remove leaked files from the app repo)"
                        ),
                        next_cmd="python3 tools/sf.py vault audit",
                    ),
                    file=sys.stderr,
                )
    except (VaultError, packconfig.ConfigError) as error:
        print(_format_vault_error(args.command, error), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    elif args.command == "status":
        print(f"project: {result['project']}")
        print(f"mode: {result['mode']}")
        print(f"sidecar_root: {result['sidecar_root'] or '-'}")
        print(f"exists: {result['exists']}")
        print(f"specs: {result['specs']}, features: {result['features']}")
        print(f"design: {', '.join(result['design_files']) or '-'}")
        print(f"git: {'yes' if result['has_git'] else 'no'}")
        print(f"zero_leak: {result['zero_leak']}")
        print(f"sync_status: {result.get('sync_status') or '-'}")
        if result.get("last_synced_sha"):
            print(f"last_synced_sha: {result['last_synced_sha']}")
        for leak in result["leaks"]:
            print(f"  leak: {leak}")
    else:
        print(f"project: {result['project']}")
        print(f"zero_leak: {result['ok']}")
        for leak in result["leaks"]:
            print(f"  leak: {leak}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
