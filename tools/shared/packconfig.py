"""Locate and load the pack config, once, for every tool in the pack.

Two rules live here, and nothing else does:

- a tool never invents a config path: ``SWARM_CONFIG`` wins, then
  ``config/pack.local.json``, then the tracked legacy ``config/pack.json``;
- a value may point at the pack with the ``<PACK>`` token, so no config spells
  the pack's directory name and a renamed clone still resolves.

Optional project-root ``.swarmforge.json`` layers between base defaults and
the machine-local config (``local`` wins). ``SWARM_WB`` or
``SWARM_ARTIFACTS_DIR`` redirects ``artifacts_root`` into an isolated
workbench directory.

Stdlib only: this module is imported before anything else in the pack.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Sequence

LOCAL_NAME = "pack.local.json"
LEGACY_NAME = "pack.json"
EXAMPLE_NAME = "pack.example.json"
PROJECT_CONFIG_NAME = ".swarmforge.json"
TOKEN = "<PACK>"
INSTALL_HINT = (
    "run python3 tools/sf.py install inspect --root <project> "
    "(or python3 tools/install.py / @INSTALL.md)"
)
_TOP_LAYER_KEYS = ("thresholds", "toolchains", "concurrency")
DEFAULT_SIDECAR_FORBIDDEN_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "AGENTS.md",
    "PROJECT.md",
    ".swarmforge.json",
    ".swarmforge/",
)
DEFAULT_SIDECAR_FORBIDDEN_SUFFIXES = (".feature",)


class ConfigError(RuntimeError):
    """The config is missing, unreadable, or does not name a usable project."""


def format_cli_error(
    tool: str,
    error: str,
    *,
    expected: str = "",
    next_cmd: str = "",
) -> str:
    """Format a self-correcting CLI error with optional expectation and next step."""
    lines = [f"ERROR [{tool}]: {error}"]
    if expected:
        lines.append(f"EXPECTED: {expected}")
    if next_cmd:
        lines.append(f"NEXT: {next_cmd}")
    return "\n".join(lines)


def config_path(pack: Path, override: str | None = None) -> Path:
    """Return the config file this run must use, in precedence order."""
    requested = (override or os.environ.get("SWARM_CONFIG", "")).strip()
    if requested:
        return Path(requested).expanduser().resolve()
    local = pack / "config" / LOCAL_NAME
    if local.is_file():
        return local
    legacy = pack / "config" / LEGACY_NAME
    if legacy.is_file():
        return legacy
    raise ConfigError(f"no pack config: expected {local} or {legacy} — {INSTALL_HINT}")


def expand(value, pack: Path):
    """Replace ``<PACK>`` in every string, recursively, with the pack root."""
    if isinstance(value, str):
        return value.replace(TOKEN, str(pack))
    if isinstance(value, list):
        return [expand(item, pack) for item in value]
    if isinstance(value, dict):
        return {key: expand(item, pack) for key, item in value.items()}
    return value


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge two mappings with ``override`` winning on conflicts."""
    merged = dict(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _replace_text(value, old: str, new: str):
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [_replace_text(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _replace_text(item, old, new) for key, item in value.items()}
    return value


def artifacts_dir(pack: Path, entry: dict, project: Path | None = None) -> Path:
    """Resolve the artifacts directory, honoring ``SWARM_ARTIFACTS_DIR`` / ``SWARM_WB``.

    A workbench keeps its tool-owned output in its ``gates/`` bucket, so
    ``SWARM_WB=<id>`` resolves to ``<PACK>/tmp/wb/<id>/gates`` — the same
    directory ``workbench.py`` exports as ``SWARM_ARTIFACTS_DIR``. An explicit
    ``SWARM_ARTIFACTS_DIR`` still wins unchanged, and a plain run keeps the
    project's ``artifacts_root``.
    """
    explicit = os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    wb_id = os.environ.get("SWARM_WB", "").strip()
    if wb_id:
        if "/" in wb_id or "\\" in wb_id or wb_id in {".", ".."}:
            raise ConfigError(f"invalid SWARM_WB workbench id {wb_id!r}")
        return (pack / "tmp" / "wb" / wb_id / "gates").resolve()
    if project is None:
        project = (pack / entry["project_root"]).resolve()
    return (project / entry.get("artifacts_root", "tmp")).resolve()


def _read_json_object(path: Path, hint: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {path}: {error}{hint}") from error
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be an object")
    return data


def _layer_configs(pack: Path, data: dict) -> dict:
    """Layer base defaults -> project-root ``.swarmforge.json`` -> local config."""
    example_path = pack / "config" / EXAMPLE_NAME
    if example_path.is_file():
        example = _read_json_object(example_path, "")
        if isinstance(example.get("thresholds"), dict):
            base_thresholds = example["thresholds"]
            data["thresholds"] = _deep_merge(
                base_thresholds, data.get("thresholds") or {}
            )

    projects = data.get("projects")
    if not isinstance(projects, dict):
        return data

    for proj_name, entry in list(projects.items()):
        if not isinstance(entry, dict) or "project_root" not in entry:
            continue
        proj_root = (pack / str(entry["project_root"])).resolve()
        sf_path = proj_root / PROJECT_CONFIG_NAME
        if not sf_path.is_file():
            continue
        sf_data = expand(_read_json_object(sf_path, ""), pack)
        if isinstance(sf_data.get("projects"), dict):
            for key in _TOP_LAYER_KEYS:
                if isinstance(sf_data.get(key), dict):
                    data[key] = _deep_merge(sf_data[key], data.get(key) or {})
            proj_base = sf_data["projects"].get(proj_name)
            if isinstance(proj_base, dict):
                projects[proj_name] = _deep_merge(proj_base, entry)
        else:
            for key in _TOP_LAYER_KEYS:
                if isinstance(sf_data.get(key), dict):
                    data[key] = _deep_merge(sf_data[key], data.get(key) or {})
            proj_base = {
                key: value
                for key, value in sf_data.items()
                if key not in _TOP_LAYER_KEYS
                and key not in {"selector_env", "default_project"}
            }
            projects[proj_name] = _deep_merge(proj_base, entry)
    return data


def _redirect_wb_artifacts(pack: Path, data: dict) -> dict:
    if not (
        os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
        or os.environ.get("SWARM_WB", "").strip()
    ):
        return data
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return data
    for entry in projects.values():
        if not isinstance(entry, dict) or "project_root" not in entry:
            continue
        project = (pack / str(entry["project_root"])).resolve()
        old_art = str((project / entry.get("artifacts_root", "tmp")).resolve())
        new_art = str(artifacts_dir(pack, entry, project))
        if old_art != new_art:
            for key in ("gates", "gate_env"):
                if key in entry:
                    entry[key] = _replace_text(entry[key], old_art, new_art)
        entry["artifacts_root"] = new_art
    return data


def is_sidecar(entry: dict) -> bool:
    """True when the entry points at a sidecar vault through ``sidecar_root``."""
    return bool(str(entry.get("sidecar_root") or "").strip())


def sidecar_dir(pack: Path, entry: dict) -> Path | None:
    """Resolve ``sidecar_root`` to an absolute path, or None when unset."""
    raw = str(entry.get("sidecar_root") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path.resolve()
    return (pack / path).resolve()


def sidecar_forbidden_paths(entry: dict) -> list[str]:
    """The entry's forbidden sidecar paths, falling back to the pack defaults."""
    configured = entry.get("sidecar_forbidden_paths")
    if isinstance(configured, list):
        return [str(p) for p in configured if str(p).strip()]
    return list(DEFAULT_SIDECAR_FORBIDDEN_PATHS)


def _normalize_path(value: str) -> str:
    normalized = value.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def find_sidecar_leaks(paths: Sequence[str], entry: dict) -> list[str]:
    """Return sorted unique paths that leak into the sidecar's forbidden areas."""
    forbidden = []
    for raw in sidecar_forbidden_paths(entry):
        rule = _normalize_path(raw).rstrip("/")
        if rule:
            forbidden.append(rule)
    suffixes = tuple(s.lower() for s in DEFAULT_SIDECAR_FORBIDDEN_SUFFIXES)
    leaks: set[str] = set()
    for raw in paths:
        normalized = _normalize_path(str(raw))
        if not normalized:
            continue
        lower = normalized.lower()
        if lower.endswith(suffixes) or any(
            normalized == rule or normalized.startswith(rule + "/")
            for rule in forbidden
        ):
            leaks.add(normalized)
    return sorted(leaks)


def _apply_sidecar_defaults(pack: Path, data: dict) -> dict:
    """Point a sidecar's unset paths at its vault; leave other entries untouched."""
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return data
    for entry in projects.values():
        if not isinstance(entry, dict) or not is_sidecar(entry):
            continue
        vault = sidecar_dir(pack, entry)
        if vault is None:
            continue
        entry["sidecar_root"] = str(vault)
        defaults = {
            "docs_root": str(vault / "docs"),
            "design_root": str(vault / "design"),
            "policy_file": str(vault / "design" / "policy.json"),
            "features": str(vault / "features"),
            "baseline_file": str(vault / "baseline.json"),
        }
        for key, default in defaults.items():
            current = entry.get(key)
            if key not in entry or (
                isinstance(current, str) and not current.strip()
            ):
                entry[key] = default
    return data


def load(pack: Path, override: str | None = None) -> dict:
    """Read, layer, validate the shape, and expand one config file."""
    path = config_path(pack, override)
    data = _read_json_object(path, f" — {INSTALL_HINT}")
    data = expand(data, pack)
    data = _layer_configs(pack, data)
    data = expand(data, pack)
    data = _apply_sidecar_defaults(pack, data)
    return _redirect_wb_artifacts(pack, data)


def _cwd_candidates(
    proj_root: Path, proj_name: str, entry: dict
) -> list[tuple[Path, int]]:
    candidates: list[tuple[Path, int]] = [(proj_root, 0)]
    named_sub = (proj_root / proj_name).resolve()
    if named_sub.is_dir():
        candidates.append((named_sub, 1))
    for key in (
        "gates_cwd",
        "class_root",
        "unit_paths",
        "lint_paths",
        "docs_root",
        "design_root",
        "features",
    ):
        value = entry.get(key)
        if value and value != "." and not Path(str(value)).is_absolute():
            candidates.append(((proj_root / str(value)).resolve(), 2))
    for key in ("source_roots", "test_paths"):
        for value in entry.get(key) or []:
            if value and value != ".":
                candidates.append(((proj_root / str(value)).resolve(), 2))
    return candidates


def _resolve_root(entry: dict, pack: Path | None) -> Path:
    """Resolve one entry's ``project_root``: absolute as is, else beside the pack."""
    base_pack = pack if pack is not None else Path(__file__).resolve().parents[2]
    raw_root = Path(str(entry["project_root"]))
    return (
        raw_root.resolve()
        if raw_root.is_absolute()
        else (base_pack / raw_root).resolve()
    )


def _match_cwd(projects: dict, pack: Path | None, cwd: Path | None) -> str | None:
    """Tier 3: the legacy rule — an absolute path prefix of a candidate path.

    It needs no git, so it still serves a plain checkout, but it cannot see a
    linked worktree: that path is under no configured ``project_root``.
    """
    resolved_cwd = (cwd or Path.cwd()).resolve()
    scored: list[tuple[tuple[int, int], str]] = []
    for proj_name, entry in projects.items():
        if not isinstance(entry, dict) or not entry.get("project_root"):
            continue
        proj_root = _resolve_root(entry, pack)
        best: tuple[int, int] | None = None
        for cand, tier in _cwd_candidates(proj_root, proj_name, entry):
            if resolved_cwd == cand or cand in resolved_cwd.parents:
                score = (len(cand.parts), tier)
                if best is None or score > best:
                    best = score
        if best is not None:
            scored.append((best, proj_name))
    if not scored:
        return None
    top_score = max(score for score, _ in scored)
    winners = [name for score, name in scored if score == top_score]
    return winners[0] if len(winners) == 1 else None


_SUBTREE_KEYS = ("gates_cwd", "class_root", "lint_paths", "source_roots", "test_paths")


def _git_query(path: Path, *args: str) -> str | None:
    """Run one read-only git query; None when git is missing or path is no repo."""
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = result.stdout.strip()
    return output if result.returncode == 0 and output else None


def _git_repository(path: Path) -> tuple[Path, Path] | None:
    """Return (common git dir, worktree root) for ``path``, or None outside git.

    The *common* dir is the one fact a checkout shares with every linked
    worktree of it — ``sf wb create --worktree`` puts one under the pack's
    parent, outside every configured ``project_root``, which is why the path
    rule could not see it. ``--path-format=absolute`` matters: the plain form
    is relative to ``path`` and would differ between a worktree and its main
    checkout.
    """
    common = _git_query(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    top = _git_query(path, "rev-parse", "--show-toplevel")
    if common is None or top is None:
        return None
    return Path(common).resolve(), Path(top).resolve()


def _subtree_prefix(entry: dict) -> Path | None:
    """The one leading directory an entry's own paths share under its root.

    Two projects can share a checkout (``deepstream`` and ``control-server``
    both name the product repo), so their repository cannot tell them apart;
    their paths do — every path lives under ``deepstream/`` or
    ``control-server/``, and that component is the subtree each owns. None
    means the entry's paths disagree, so it claims the whole checkout.
    """
    leads: set[str] = set()
    for key in _SUBTREE_KEYS:
        value = entry.get(key)
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, str) or item in ("", "."):
                continue
            parts = Path(item).parts
            if parts and parts[0] not in ("/", ".."):
                leads.add(parts[0])
    if len(leads) != 1:
        return None
    return Path(leads.pop())


def _match_git(
    projects: dict, pack: Path | None, cwd: Path
) -> tuple[str | None, list[str]]:
    """Tier 2: resolve ``cwd``'s repository, then the entry owning its subtree.

    Returns ``(match, claimants)``: ``match`` names the project only when
    exactly one entry claims the subtree ``cwd`` lives in, while ``claimants``
    lists every entry whose repository contains ``cwd``. The caller needs both
    to tell "outside every checkout" (no claimants: fall through) from "inside
    a shared checkout that cannot be decided" (claimants but no match: fail).
    """
    repo = _git_repository(cwd)
    if repo is None:
        return None, []
    common, top = repo
    try:
        relative = cwd.resolve().relative_to(top)
    except ValueError:
        return None, []
    claimants: list[str] = []
    matches: list[str] = []
    for proj_name, entry in projects.items():
        if not isinstance(entry, dict) or not entry.get("project_root"):
            continue
        proj_root = _resolve_root(entry, pack)
        proj_repo = _git_repository(proj_root)
        if proj_repo is None or proj_repo[0] != common:
            continue
        claimants.append(proj_name)
        prefix = _subtree_prefix(entry)
        if prefix is None:
            matches.append(proj_name)
            continue
        try:
            claimed = (proj_root / prefix).resolve().relative_to(proj_repo[1])
        except ValueError:
            continue
        if relative == claimed or claimed in relative.parents:
            matches.append(proj_name)
    return (matches[0] if len(matches) == 1 else None), claimants


def _checkout_claimants(projects: dict, pack: Path | None, cwd: Path) -> list[str]:
    """Every project whose configured checkout path contains ``cwd``, git or not."""
    resolved = cwd.resolve()
    claimants: list[str] = []
    for proj_name, entry in projects.items():
        if not isinstance(entry, dict) or not entry.get("project_root"):
            continue
        proj_root = _resolve_root(entry, pack)
        if resolved == proj_root or proj_root in resolved.parents:
            claimants.append(proj_name)
    return claimants


def _undetermined(cwd: Path, claimants: list[str], selector: str) -> ConfigError:
    """The fail-loud sentence: name the candidates and the way out.

    Falling back to ``default_project`` here is what silently resolved a
    control-server worktree as deepstream and broke its acceptance self-test,
    so an undecidable cwd is an error, not a guess.
    """
    known = ", ".join(sorted(claimants))
    return ConfigError(
        f"cannot tell which project {cwd} belongs to: {known} all claim that "
        f"checkout; set {selector} to one of: {known}"
    )


def select(
    data: dict, pack: Path | None = None, cwd: Path | None = None
) -> tuple[str, str]:
    """Return (project name, where the selection came from).

    Tiers, in order: the configured selector env; git identity (a linked
    worktree shares its main checkout's repository, and the entry's own subtree
    names the project); the legacy path-prefix rule for checkout without git;
    then ``default_project``. Inside a configured checkout the answer must be
    provable — an undecidable cwd raises instead of silently becoming the
    default, and the reason stays ``"cwd"`` for both detection tiers because
    the CLI prints it as "selected by" and both are cwd auto-detection.
    """
    selector = data.get("selector_env", "PACK_PROJECT")
    projects = data.get("projects") or {}
    known = ", ".join(sorted(projects)) or "<none configured>"
    requested = os.environ.get(selector, "").strip()
    if requested:
        if requested not in projects:
            raise ConfigError(
                f"unknown project {requested!r} in {selector}; known: {known}"
            )
        return requested, selector
    resolved_cwd = (cwd or Path.cwd()).resolve()
    detected, claimants = _match_git(projects, pack, resolved_cwd)
    if detected:
        return detected, "cwd"
    if claimants:
        raise _undetermined(resolved_cwd, claimants, selector)
    detected = _match_cwd(projects, pack, resolved_cwd)
    if detected:
        return detected, "cwd"
    claimants = _checkout_claimants(projects, pack, resolved_cwd)
    if claimants:
        raise _undetermined(resolved_cwd, claimants, selector)
    default = data.get("default_project")
    if not default:
        raise ConfigError(f"no project selected: set {selector} to one of {known}")
    if default not in projects:
        raise ConfigError(
            f"default_project {default!r} is not configured; known: {known}"
        )
    return default, "default_project"
