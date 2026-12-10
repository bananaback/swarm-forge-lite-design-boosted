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
from pathlib import Path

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


class ConfigError(RuntimeError):
    """The config is missing, unreadable, or does not name a usable project."""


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


def load(pack: Path, override: str | None = None) -> dict:
    """Read, layer, validate the shape, and expand one config file."""
    path = config_path(pack, override)
    data = _read_json_object(path, f" — {INSTALL_HINT}")
    data = expand(data, pack)
    data = _layer_configs(pack, data)
    data = expand(data, pack)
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
        if value and value != ".":
            candidates.append(((proj_root / str(value)).resolve(), 2))
    for key in ("source_roots", "test_paths"):
        for value in entry.get(key) or []:
            if value and value != ".":
                candidates.append(((proj_root / str(value)).resolve(), 2))
    return candidates


def _match_cwd(projects: dict, pack: Path | None, cwd: Path | None) -> str | None:
    resolved_cwd = (cwd or Path.cwd()).resolve()
    base_pack = pack if pack is not None else Path(__file__).resolve().parents[2]
    scored: list[tuple[tuple[int, int], str]] = []
    for proj_name, entry in projects.items():
        if not isinstance(entry, dict) or not entry.get("project_root"):
            continue
        raw_root = Path(str(entry["project_root"]))
        proj_root = (
            raw_root.resolve()
            if raw_root.is_absolute()
            else (base_pack / raw_root).resolve()
        )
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


def select(
    data: dict, pack: Path | None = None, cwd: Path | None = None
) -> tuple[str, str]:
    """Return (project name, where the selection came from)."""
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
    detected = _match_cwd(projects, pack, cwd)
    if detected:
        return detected, "cwd"
    default = data.get("default_project")
    if not default:
        raise ConfigError(f"no project selected: set {selector} to one of {known}")
    if default not in projects:
        raise ConfigError(
            f"default_project {default!r} is not configured; known: {known}"
        )
    return default, "default_project"
